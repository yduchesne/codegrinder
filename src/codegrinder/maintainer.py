"""Explicit, scoped operator input for recurring review findings.

A disposition records a decision about missing *historical* evidence. It is
never an acceptance credential, a finding filter or a substitute for a plan.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from . import blocker_handler, convergence, parallel_review, publication, review_recurrence, runner_lock, profile_recovery
from .operator_resume import ResumeError, _attempt_id, validate_prompt
from .prompt_artifacts import fingerprint, json_bytes, read_pinned, source_entry, utf8, write_once
from .selection_override import selected_pr, selection_conflicts

POLICY = """CONDITIONAL MAINTAINER DISPOSITION — DEFER HISTORICAL CAUSE ONLY:
Apply only to the named historical observations in the specified original finding.
Independently check the identity and evidence for each observation. Retain each
failure, available evidence, precisely what is missing, and the UNKNOWN cause.
Do not label it fixed, flaky, pre-existing or environmental without proof.
Require tested diagnostics that discriminate a future recurrence, no outstanding
demonstrated defect and all mandatory gates passing afresh on the final candidate.
Require independent review and hosted CI as usual. A rerun cannot explain history.
If these conditions hold, do not demand reconstruction of unavailable historical
facts as the sole reason for another fixup. Record the disposition separately from
any factual classification. New evidence or recurrence reopens investigation and
requires independent classification. Never extend this decision by similarity,
to a new failure, another finding, a current defect or changed requirements.
Do not waive a gate, suppress a finding, grant PASS or change scope. If a binding
requirement conflicts or an indispensable decision is missing, escalate it.
"""
KEY = "maintainer_decisions"


def deferred(entry: dict) -> bool:
    context = entry.get("active_blocker")
    return (entry.get("stage") == "STOPPED" and entry.get("stopped_reason") == review_recurrence.REASON
            and isinstance(context, dict) and context.get("source_stage") == "WAIT_CI")


def _path(orch: Any, pid: str, digest: str) -> Path:
    if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
        raise ResumeError("MAINTAINER_DECISION_INVALID")
    path = orch.artifact(pid) / "maintainer-decisions" / (digest + ".json")
    if path.resolve() != path:
        raise ResumeError("MAINTAINER_DECISION_PATH_INVALID")
    return path


def _binding(orch: Any, pid: str, revision: object, finding: object, head: object) -> dict:
    entry = orch.entry(pid)
    if (type(revision) is not int or not 1 <= revision <= entry["fixups"]
            or not publication.sha_valid(head) or not isinstance(finding, str)):
        raise ResumeError("MAINTAINER_DISPOSITION_TARGET_INVALID")
    feedback = orch._load_feedback(pid, revision, role="disposition_feedback")
    matches = [f for f in feedback.get("review_findings", []) if f["id"] == finding]
    aid = feedback.get("ci_observation", {}).get("review_attempt")
    if (len(matches) != 1 or feedback.get("reviewed_head") != head
            or not _attempt_id(pid, aid) or not convergence.valid_correlation(matches[0])
            or matches[0]["relationship"] != "incomplete_prior_fix"):
        raise ResumeError("MAINTAINER_DISPOSITION_TARGET_MISMATCH: check revision, exact incomplete finding ID and reviewed HEAD")
    # Check the historical decision, even when a later HEAD has been published.
    review = parallel_review._decision(orch, pid, head, publication.read_audit(orch, pid, aid), terminal=True)
    if (review["verdict"] != "CHANGES_REQUIRED" or review.get("findings") != feedback["review_findings"]
            or review["summary"] != feedback["summary"] or review["plan_markdown"] + "\n" != feedback["plan_markdown"]):
        raise ResumeError("MAINTAINER_DISPOSITION_REVIEW_MISMATCH")
    return {"revision": revision, "finding": finding, "reviewed_head": head, "review_attempt": aid,
            "defect_class": matches[0]["defect_class"], "feedback": entry["handoff_artifacts"][f"feedback-{revision}.json"]}


def _read(orch: Any, pid: str, sources: list[dict]) -> list[dict]:
    entry = orch.entry(pid)
    events = entry.get(KEY, [])
    history = entry.get("history", [])
    if (not isinstance(events, list) or not isinstance(history, list)
            or [h.get("maintainer_decision") for h in history if isinstance(h, dict)
                and "maintainer_decision" in h] != events):
        raise ResumeError("MAINTAINER_DECISION_HISTORY_INVALID")
    decisions = []
    for event in events:
        if not isinstance(event, dict) or not isinstance(event.get("pin"), dict):
            raise ResumeError("MAINTAINER_DECISION_HISTORY_INVALID")
        path = _path(orch, pid, event["pin"].get("sha256"))
        raw = read_pinned(path, event["pin"])
        value = json.loads(utf8(raw))
        if (not isinstance(value, dict) or value.get("pr") != pid or value.get("version") != 1
                or not isinstance(value.get("scope"), str) or not value["scope"].strip()
                or not _attempt_id(pid, value.get("checkpoint"))
                or value.get("handler") != event.get("handler")
                or not any(h.get("maintainer_decision") == event and h.get("at") == event.get("at")
                           for h in entry["history"])):
            raise ResumeError("MAINTAINER_DECISION_HISTORY_INVALID")
        checkpoint = publication.read_audit(orch, pid, value["checkpoint"])
        if (checkpoint.get("pr_id") != pid or value.get("checkpoint_pin") != fingerprint(json_bytes(checkpoint))
                or value["handler"] is not None and value["handler"] != value["checkpoint"]):
            raise ResumeError("MAINTAINER_DECISION_CHECKPOINT_CHANGED")
        target = value.get("target")
        if target is not None:
            if (not isinstance(target, dict) or value.get("policy") != POLICY
                    or target != _binding(orch, pid, target.get("revision"), target.get("finding"),
                                          target.get("reviewed_head"))):
                raise ResumeError("MAINTAINER_DECISION_TARGET_CHANGED")
        elif not _attempt_id(pid, value.get("handler")) or value.get("policy") != "SUPPLEMENTAL_INSTRUCTIONS":
            raise ResumeError("MAINTAINER_DECISION_INVALID")
        sources.append(source_entry("maintainer_decision", path, raw))
        decisions.append(value)
    return decisions


def admit(orch: Any, pid: str, disposition: tuple[str, ...] | None, prompt: bytes | None,
          *, quarantine_profraw: bool = False) -> None:
    from .engine import utcnow

    runner_lock.require(orch.state_dir)
    pr = selected_pr(orch.config, orch.state, pid)
    entry = orch.state["prs"].get(pid, {})
    source = entry.get("execution", {})
    stopped = deferred(entry)
    if quarantine_profraw and (stopped or prompt is not None or entry.get("stage") != "STOPPED"
                               or entry.get("active_blocker") is not None):
        raise ResumeError("PROFILE_QUARANTINE_SELECTION_INVALID")
    statuses = ("FAILED",) if quarantine_profraw else ("INTERRUPTED", "SUCCEEDED", "RECOVERED")
    active = entry.get("stage") in ("REPLAN", "CODE_FIXUP", "VERIFY", "PUBLISH", "REVIEW", "WAIT_CI")
    if (not isinstance(source, dict) or source.get("status") not in statuses
            or entry.get("superseded_by") or entry.get("accepted_head") or entry.get("merge_requested")
            or entry.get("stage") == "WAIT_CI" and entry.get("review_observation", {}).get("verdict") == "PASS"
            or any(c["pr_id"] != pid for c in selection_conflicts(orch.config, orch.state, pid))
            or not stopped and not quarantine_profraw and (not active or entry.get("active_blocker") is not None)
            or not _attempt_id(pid, source.get("id")) or publication.read_audit(orch, pid, source["id"]) != source):
        raise ResumeError("MAINTAINER_DISPOSITION_CHECKPOINT_INVALID")
    handler = None
    if stopped:
        original, event = blocker_handler._finalized(orch, pid)
        if (not review_recurrence.rejected(original) or event["verdict"] != "OPERATOR_REQUIRED"
                or entry["history"][-1].get("handler_attempt_id") != event["attempt_id"]):
            raise ResumeError("RECURRING_REVIEW_STOP_INVALID")
        handler = event["attempt_id"]
        for step in ("plan", "code", "review"):
            orch._check_attempt_budget(pid, step)
    previous = _read(orch, pid, [])
    target = None
    scope = ""
    if disposition is not None:
        if (prompt is not None or len(disposition) != 4 or not re.fullmatch("[1-9][0-9]*", disposition[0])):
            raise ResumeError("MAINTAINER_DISPOSITION_INVALID")
        rev, finding, head, scope = disposition
        validate_prompt(scope.encode())
        target = _binding(orch, pid, int(rev), finding, head)
        if stopped and f"review-{rev}:{finding}" not in entry["active_blocker"]["recurring_findings"]:
            raise ResumeError("MAINTAINER_DISPOSITION_WRONG_BLOCKER")
        for old in previous:
            if old["target"] == target:
                if old["scope"] != scope or old["handler"] != handler:
                    raise ResumeError("MAINTAINER_DISPOSITION_CONFLICT")
                if not quarantine_profraw:
                    return
                scope = ""
                break
    elif stopped and prompt is not None:
        scope = utf8(validate_prompt(prompt))
    elif not quarantine_profraw:
        raise ResumeError("RECURRING_REVIEW_OPERATOR_INPUT_REQUIRED")
    stage = entry["stage"]
    transition: dict[str, Any] = {"at": utcnow(), "from": stage, "to": "REPLAN" if stopped else stage,
                                  "reason": "MAINTAINER_DECISION"}
    if quarantine_profraw:
        pending = profile_recovery.prepare(orch, pr, source)
        transition.update({"to": "PUBLISH", "reason": profile_recovery.REASON, profile_recovery.KEY: pending})
    if scope:
        decision = {"version": 1, "pr": pid, "checkpoint": source["id"], "handler": handler,
                    "checkpoint_pin": fingerprint(json_bytes(source)), "target": target, "scope": scope,
                    "policy": POLICY if target else "SUPPLEMENTAL_INSTRUCTIONS"}
        data = json_bytes(decision)
        pin = write_once(_path(orch, pid, fingerprint(data)["sha256"]), data)
        admission = {"at": transition["at"], "handler": handler, "pin": pin}
        entry.setdefault(KEY, []).append(admission)
        transition["maintainer_decision"] = admission
    if quarantine_profraw:
        entry[profile_recovery.KEY] = transition[profile_recovery.KEY]
    if stage == "STOPPED":
        entry.pop("stopped_reason")
    entry["stage"] = transition["to"]
    entry["history"].append(transition)
    orch.save()
    orch.logs.emit(transition["reason"], pr_id=pid, state=entry["stage"], disposition="RECORDED")


def validate_return(orch: Any, pid: str, event: dict) -> None:
    entry = orch.entry(pid)
    decisions = _read(orch, pid, [])
    if (entry["stage"] != "REPLAN" or not decisions or decisions[-1]["handler"] != event["attempt_id"]
            or entry["history"][-1].get("from") != "STOPPED"
            or entry["history"][-1].get("maintainer_decision") != entry[KEY][-1]):
        raise ResumeError("RECURRING_REVIEW_RETURN_INVALID")


def append_decisions(orch: Any, pid: str, prompt: str, sources: list[dict]) -> str:
    decisions = _read(orch, pid, sources)
    for item in decisions:
        prompt += "\n\nPINNED MAINTAINER DECISION (no change to required gates or allowed paths)\n"
        prompt += item["policy"] + "\n" + json.dumps({"target": item["target"], "scope": item["scope"]})
    return prompt
