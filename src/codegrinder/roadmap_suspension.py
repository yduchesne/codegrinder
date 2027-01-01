"""Admit a reviewed prerequisite insertion, then return to the preserved PR Cycle.

The roadmap declares scheduling intent. Only locked admission can park an
existing checkpoint. The original entry, journal and worktree remain available
while the prerequisites use their own independent branches and budgets.
"""
from __future__ import annotations

import copy
import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from . import (
    base_reconciliation as base, blocker_handler, coding_host_checks, coding_recovery, fixture_selection, hosted_ci,
    operator_resume, probe_cleanup, probe_recovery, publication, roadmap_amendment as amend, roadmap_decomposition, runner_lock,
    verification_recovery,
)
from .prompt_artifacts import fingerprint, json_bytes, read_pinned, read_snapshot, write_once
from .recovery import process_status, worktree_snapshot
from .roadmap import roadmap_definition_sha256
from .selection import HOLD_STATUSES, is_completed
from .step_results import StepResult

KEY = "roadmap_suspension"
RETURN = "suspension_return"
SOURCE = "roadmap_suspension"
INSTRUCTION = b"Reassess the stopped PR against its reviewed corrective prerequisites. Preserve all gates."


def _require(ok: object, code: str) -> None:
    if not ok:
        raise amend.RoadmapAmendmentError("ROADMAP_SUSPENSION_" + code)


@dataclass(frozen=True)
class Insertion:
    pid: str
    prefix: tuple[str, ...]
    prerequisites: tuple[str, ...]
    old: bytes
    new: bytes
    parent: str | None = None


def requested(config: dict, state: dict) -> list[str]:
    # A consumed annotation remains in Git. It can only request another
    # suspension if a new last prerequisite has been inserted.
    result = []
    for pr in config["prs"]:
        entry = state["prs"].get(pr["id"], {})
        if pr.get("status") != "SUSPENDED" or KEY in entry:
            continue
        history = entry.get("suspension_history")
        if (isinstance(history, list) and history and isinstance(history[-1], dict)
                and isinstance(history[-1].get("prerequisites"), list)
                and history[-1]["prerequisites"][-1:] == pr["depends_on"][-1:]):
            continue
        result.append(pr["id"])
    return result


def _shape(old: dict, new: dict, pid: str, parent: str | None = None) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Only insert a connected, ordered chain directly before the retained ID."""
    shared = ("version", "base_branch", "required_checks", "command_timeout_seconds", "merge_mode")
    _require(all(old[k] == new[k] for k in shared), "SHARED_CONTRACT_CHANGED")
    before, after = old["prs"], new["prs"]
    ids = [p["id"] for p in before]
    _require(pid in ids and len(after) > len(before), "INSERTION_REQUIRED")
    start = ids.index(pid)
    end = start + len(after) - len(before)
    added = after[start:end]
    kept = after[:start] + after[end:]
    _require([p["id"] for p in kept] == ids, "PR_ORDER_CHANGED")
    original = before[start]
    _require(original.get("status") in (None, "PENDING", "IN_PROGRESS", "SUSPENDED")
             and kept[start].get("status") == "SUSPENDED", "STATUS_INVALID")
    if parent is not None:
        _require(parent in ids[start + 1:] and original.get("status") != "SUSPENDED", "PARENT_INVALID")
    deps = original["depends_on"]
    previous = None
    for pr in [*added, kept[start]]:
        if pr["id"] != pid:
            _require(pr.get("status") in (None, "PENDING"), "PREREQUISITE_NOT_PENDING")
        expected = deps if previous is None else [previous]
        _require(pr["depends_on"] == expected or (previous is not None
                 and pr["depends_on"] == [*deps, previous]), "DEPENDENCIES_CHANGED")
        previous = pr["id"]
    for index, (prior, current) in enumerate(zip(before, kept, strict=True)):
        if index == start:
            current = dict(current, depends_on=deps)
        elif parent is not None:
            _require(prior == current and (current["id"] == parent) == (current.get("status") == "SUSPENDED"),
                     "NESTED_SCOPE_CHANGED")
        elif index < start:
            _require(current.get("status") not in HOLD_STATUSES
                     and current.get("status") in (prior.get("status"), "DONE"), "PREFIX_CHANGED")
        else:
            _require(current.get("status") == prior.get("status")
                     and current.get("status") not in ("DONE", "IN_PROGRESS", "SUSPENDED"), "SUFFIX_CHANGED")
        _require(amend._semantic_pr(prior) == amend._semantic_pr(current), "CONTRACT_CHANGED")
    return tuple(ids[:start]), tuple(p["id"] for p in added)


def prepare(orch: Any, raw: bytes) -> Insertion:
    pending = requested(orch.config, orch.state)
    _require(len(pending) == 1, "ONE_TARGET_REQUIRED")
    pid = pending[0]
    entries = orch.state["prs"]
    active = [key for key, entry in entries.items() if KEY in entry]
    _require(pid in entries and len(active) <= 1 and not any(RETURN in e for e in entries.values()),
             "CHECKPOINT_REQUIRED")
    parent = active[0] if active else None
    if parent is not None:
        outer = entries[parent][KEY]
        _require(isinstance(outer, dict) and "prepared" not in outer and "parent" not in outer
                 and isinstance(outer.get("prerequisites"), list)
                 and next((k for k in outer["prerequisites"] if not is_completed(
                     entries.get(k, {}).get("stage"))), None) == pid, "PREREQUISITE_REQUIRED")
    prior, old, proof = amend._prior_snapshot(orch, pid)
    _require(proof == "snapshot", "PRIOR_SNAPSHOT_REQUIRED")
    prefix, added = _shape(old, orch.config, pid, parent)
    expected = {*prefix, pid}
    if parent is not None:
        expected.add(parent)
    _require(set(entries) == expected and all(is_completed(entries[k].get("stage"))
             and entries[k].get("merge_commit") and entries[k].get("pr_number")
             and entries[k].get("pr_url") and entries[k].get("merged_at") for k in prefix),
             "COMPLETED_PREFIX_REQUIRED")
    _require(all(e.get("execution") is None or (isinstance(e["execution"], dict)
                 and (e["execution"].get("status") != "RUNNING"
                      or (parent and key == pid and _read_only_checkpoint(e))))
                 for key, e in entries.items()), "WORKER_UNRESOLVED")
    return Insertion(pid, prefix, added, prior, raw, parent)


def _read_only_checkpoint(entry: dict) -> bool:
    record = entry.get("execution")
    if not isinstance(record, dict) or entry.get("published_head") or entry.get("active_blocker"):
        return False
    stage = entry.get("stage")
    return (stage in ("VERIFY", "REPLAN") and stage == record.get("stage")
            and record.get("status") in ("RUNNING", "INTERRUPTED")
            or stage == "REPLAN" and record.get("stage") == "VERIFY" and record.get("status") == "SUCCEEDED")


def _validate_read_only(orch: Any, pid: str, entry: dict, record: dict) -> None:
    """Retain an unchanged pre-publication candidate. No partial verification earns credit."""
    from . import config_history
    from .engine import git, validate_plan
    from .prompt_artifacts import validate_prompt_input

    revision = entry["fixups"]
    plan_revision = revision - int(entry["stage"] == "REPLAN")
    wt = orch.wt(pid)
    _require(plan_revision >= 0 and record.get("worktree") == str(wt)
             and worktree_snapshot(wt, git) == record.get("baseline")
             and record.get("launch_state") == ("LAUNCHED" if record.get("process") else "NOT_STARTED")
             and record.get("result") is None and "verify_failure" not in record
             and config_history.verify_live_admission(orch, pid, record), "READ_ONLY_CHECKPOINT_INVALID")
    result = record.get("step_result")
    history = entry.get("step_results")
    _require(isinstance(history, list) and all(isinstance(item, dict) for item in history),
             "READ_ONLY_RESULT_INVALID")
    assert isinstance(history, list)
    matches = [item for item in history if item.get("attempt_id") == record["id"]]
    _require(matches == ([] if result is None else [result])
             and (result is None or history[-1] == entry.get("last_step_result") == result),
             "READ_ONLY_RESULT_INVALID")
    interrupted = asdict(StepResult(record["stage"], "verify" if record["stage"] == "VERIFY" else "plan",
                                    record["id"], "INTERRUPTED", failure_category="RECOVERY",
                                    error_code="SAFE_STEP_RETRY"))
    if record["status"] == "RUNNING":
        # A crash can separate the durable interruption result from attempt closure.
        _require(result in (None, interrupted) and record.get("recovery") is None
                 and "pending_replan" not in record, "READ_ONLY_RESULT_INVALID")
    else:
        _require(record.get("stage_after") == entry["stage"], "READ_ONLY_RESULT_INVALID")
        if record["status"] == "INTERRUPTED":
            _require(record.get("recovery") == {"decision": "SAFE_STEP_RETRY"}
                     and record.get("reason_code") == "SAFE_STEP_RETRY"
                     and result == interrupted, "READ_ONLY_RESULT_INVALID")
        else:
            _require(result == asdict(StepResult("VERIFY", "verify", record["id"], "SUCCEEDED",
                                                 "NEGATIVE", "CHECKS_FAILED")), "READ_ONLY_RESULT_INVALID")
    if entry["stage"] == "REPLAN":
        feedback = orch._load_feedback(pid, revision, role="current_feedback")
        _require(entry.get("active_feedback") == f"feedback-{revision}.json"
                 and feedback.get("source") == "deterministic_checks"
                 and feedback.get("previous_plan") == entry.get("active_plan"), "FEEDBACK_INVALID")
    name, plan = orch._active_plan(pid)
    _require(name == (f"plan-fixup-{plan_revision}.md" if plan_revision else "plan.md"), "PLAN_INVALID")
    validate_plan({"status": "READY", "plan_markdown": plan})
    admitted_plan = record["stage"] == "REPLAN" and "attempt_budget" in record
    if admitted_plan:
        operator_resume._validate_admissions(orch, pid, entry, record, require_remaining=False)
        if record.get("process") or "prompt_input" in record:
            validate_prompt_input(orch._input_dir(pid), attempt_id=record["id"], pr_id=pid,
                                  stage="REPLAN", raw=record.get("prompt_input"))
    coding_id = entry.get("latest_coding_attempt")
    _require(operator_resume._attempt_id(pid, coding_id) and coding_id < record["id"], "CODING_UNPROVEN")
    assert isinstance(coding_id, str)
    code = publication.read_audit(orch, pid, coding_id)
    _require(code.get("stage") == ("CODE_FIXUP" if plan_revision else "CODE")
             and code.get("status") in ("SUCCEEDED", "RECOVERED") and code.get("stage_after") == "VERIFY"
             and code.get("step_result") == asdict(StepResult(code["stage"], "code", coding_id, "SUCCEEDED",
                                                             "POSITIVE", "COMPLETED"))
             and [item for item in history if item.get("attempt_id") == coding_id] == [code["step_result"]]
             and config_history.verify_live_admission(orch, pid, code)
             and entry.get("coding_results") and code.get("result") == entry["coding_results"][-1],
             "CODING_UNPROVEN")
    if not admitted_plan:
        _require(record["stage"] == "VERIFY" or (record["launch_state"] == "NOT_STARTED"
                 and "prompt_input" not in record), "ADMISSION_UNPROVEN")
        operator_resume._validate_admissions(orch, pid, entry, code, source_step="code", require_remaining=False)
    coding_host_checks.validate_recovery(orch.artifact(pid), code, code)
    orch._review_coding_report(pid, revision=plan_revision)


def _validate_source(orch: Any, change: Insertion) -> tuple[dict, dict | None]:
    """Run the original live recovery proofs under the original contract."""
    from .engine import git, validate_paths

    pid = change.pid
    view = copy.copy(orch)
    view.config = amend._parse(change.old)
    view.definition_hash = roadmap_definition_sha256(view.config)
    entry = dict(orch.entry(pid))
    entry.pop(KEY, None)
    view.state = dict(orch.state, prs={**{k: orch.state["prs"][k] for k in change.prefix}, pid: entry})
    record = entry.get("execution")
    pr = view.config["prs"][len(change.prefix)]
    read_only = change.parent is not None and _read_only_checkpoint(entry)
    _require(isinstance(record, dict) and ((record.get("status") != "RUNNING" and record.get("finished_at"))
             or (read_only and record.get("status") == "RUNNING" and not record.get("finished_at")))
             and record.get("merge_intent") is None
             and not entry.get("merge_requested") and not entry.get("superseded_by")
             and not entry.get("merge_commit") and not fixture_selection.is_fixture_linked(pr, record)
             and not any(k in entry for k in (base.KEY, "pending_coding_recovery", "decomposition_refresh",
                                              verification_recovery.KEY, "provider_backoff", RETURN)),
             "UNSAFE_CHECKPOINT")
    assert isinstance(record, dict)
    _require(type(entry.get("attempt_counter")) is int and type(entry.get("fixups")) is int
             and entry["fixups"] >= 0 and record.get("id") == f"{pid}-{entry['attempt_counter']:08d}"
             and publication.read_audit(view, pid, record["id"]) == record
             and (record.get("process") is None and record.get("launch_state") == "NOT_STARTED"
                  or process_status(record.get("process")) == "EXITED"), "ATTEMPT_UNPROVEN")
    wt = view.wt(pid)
    base._require_worktree(view, pid, wt)
    probe = None
    if read_only:
        _validate_read_only(view, pid, entry, record)
    elif (probe_recovery.candidate(entry)
          and (probe_cleanup.legacy(record) or record["development_stop"] == coding_host_checks.GUEST_CLEANUP)):
        _require(not entry.get("published_head"), "PUBLICATION_CHANGED")
        probe = probe_recovery.evidence(view, pid, record)
        probe_recovery.validate_live(view, pid, record, entry["fixups"], probe, initial=True, retaining=True)
    elif blocker_handler.verify_deferred(entry):
        _, event = blocker_handler._finalized(view, pid)
        _require(event["verdict"] == "OPERATOR_REQUIRED", "DECISION_CHANGED")
    elif verification_recovery.operator_candidate(entry):
        verification_recovery.admit(view, pr, correction=INSTRUCTION, proof_only=True)
    elif operator_resume.planning_resume_candidate(entry):
        operator_resume.validate_resume(view, pid, INSTRUCTION)
    elif coding_recovery.candidate(entry):
        coding_recovery.admit(view, pr, proof_only=True)
    elif hosted_ci.resume_candidate(entry):
        hosted_ci.validate_resume(view, pid)
    elif base.eligible_stage(entry):
        base._source(view, pid, entry)
        _require(not worktree_snapshot(wt, git)["dirty"], "PUBLISHED_WORKTREE_CHANGED")
    else:
        raise amend.RoadmapAmendmentError("ROADMAP_SUSPENSION_CHECKPOINT_NOT_ELIGIBLE")
    for n in range(1, entry["fixups"] + 1):
        view._load_feedback(pid, n, role="feedback_history")
    validate_paths(base.modified_paths(view, pid, wt), pr["allowed_paths"])
    snapshot = worktree_snapshot(wt, git)
    if entry.get("published_head"):
        _require(entry["published_head"] == snapshot["head"], "PUBLICATION_CHANGED")
        base._live_pr(view, pid, wt, snapshot["head"])
    return snapshot, probe


def _directory(orch: Any, pid: str) -> Path:
    path = orch.artifact(pid) / "suspensions"
    _require(path.resolve() == path, "PATH_INVALID")
    return path


def _store(orch: Any, pid: str, value: dict) -> dict:
    raw = json_bytes(value)
    return write_once(_directory(orch, pid) / (fingerprint(raw)["sha256"] + ".json"), raw)


def _load(orch: Any, pid: str, pin: dict) -> dict:
    from .prompt_artifacts import valid_fingerprint
    _require(valid_fingerprint(pin), "PIN_INVALID")
    value = json.loads(read_pinned(_directory(orch, pid) / (pin["sha256"] + ".json"), pin))
    _require(isinstance(value, dict) and value.get("pr_id") == pid, "RECEIPT_INVALID")
    return value


def _current(orch: Any, raw: bytes, head: str) -> None:
    from .engine import git
    _require(publication.sha_valid(head) and read_snapshot(orch.roadmap) == raw
             and roadmap_decomposition._blob(orch, head) == raw
             and publication.remote_head(orch.repo, orch.config["base_branch"], git) == head,
             "PULL_REVIEWED_BASE_REQUIRED")


def admit(orch: Any, change: Insertion) -> None:
    from .engine import git, run, utcnow

    runner_lock.require(orch.state_dir)
    pid = change.pid
    _require(prepare(orch, change.new) == change and amend._parse(change.new) == orch.config, "INPUT_CHANGED")
    head = git(orch.repo, "rev-parse", "refs/remotes/origin/" + orch.config["base_branch"])
    _current(orch, change.new, head)
    amend.verify_completed(orch, change.prefix, head, "ROADMAP_SUSPENSION")
    if change.parent is not None:
        outer = suspended(orch, before=change)
        _require(outer is not None and outer[0].pid == change.parent, "PARENT_INVALID")
        assert outer is not None
        _check_parent(orch, outer, head)
    snapshot, probe = _validate_source(orch, change)
    entry = orch.entry(pid)
    if not entry.get("published_head"):
        operator_resume._validate_publication(orch, pid, entry, "REPLAN", snapshot["head"])
        _require(base._ancestor(orch.repo, snapshot["head"], head), "BASE_REWRITTEN")
    repository = publication.origin_repository(orch.repo, git)
    for added in change.prerequisites:
        branch = orch._branch(added)
        _require(not orch.wt(added).exists() and not orch.wt(added).is_symlink()
                 and not git(orch.repo, "branch", "--list", branch)
                 and publication.remote_head(orch.repo, branch, git) is None
                 and publication.lookup_pr(orch.repo, branch, repository, run) is None, "PREREQUISITE_EXISTS")
    _current(orch, change.new, head)
    _require(worktree_snapshot(orch.wt(pid), git) == snapshot, "WORKTREE_CHANGED")
    if entry["execution"]["status"] == "RUNNING":
        # The original read-only attempt has been proved idle. Use normal
        # interruption accounting. A crash here leaves a resumable old snapshot.
        from .recovery_runner import RecoveryCoordinator
        RecoveryCoordinator(orch).resolved(pid, "SAFE_STEP_RETRY", retry=True)
        _require(_validate_source(orch, change) == (snapshot, probe), "WORKTREE_CHANGED")
    if probe is not None:
        _require(probe_recovery.evidence(orch, pid, entry["execution"]) == probe, "PROBE_CHANGED")
    old_pin, new_pin = (amend.preserve_snapshot(orch.state_dir, raw) for raw in (change.old, change.new))
    event = {
        "kind": SOURCE, "pr_id": pid, "at": utcnow(), "base": head, "repository": repository,
        "from_sha256": old_pin, "to_sha256": new_pin, "prerequisites": list(change.prerequisites),
        "from_definition_sha256": orch.state["roadmap_definition_sha256"],
        "to_definition_sha256": orch.definition_hash, "source_attempt_id": entry["execution"]["id"],
        "source": _store(orch, pid, {"pr_id": pid, "checkpoint": entry, "snapshot": snapshot,
                                     **({"probe": probe} if probe is not None else {}),
                                     "index": git(orch.wt(pid), "write-tree")}),
    }
    if change.parent is not None:
        event.update(parent=change.parent, parent_pin=fingerprint(json_bytes(orch.entry(change.parent)[KEY])))
    orch.state.setdefault("roadmap_amendment_history", []).append(event)
    orch.state.setdefault("roadmap_input_history", []).append({
        "at": event["at"], "from_sha256": old_pin, "to_sha256": new_pin,
    })
    entry[KEY] = dict(event)
    orch.state.update(roadmap_sha256=new_pin, roadmap_definition_sha256=orch.definition_hash,
                      roadmap_revision=orch.config["revision"])
    orch.save()
    orch.logs.emit("ROADMAP_SUSPENSION_ACCEPTED", pr_id=pid, state="SUSPENDED", disposition="SUCCEEDED")


def _only_prerequisite(old: dict, new: dict, pid: str, prerequisites: list[str]) -> tuple[dict, dict]:
    """Only this corrective PR's checks and acceptance may differ."""
    before = {p["id"]: p for p in old["prs"]}
    after = {p["id"]: p for p in new["prs"]}
    _require(pid in prerequisites and pid in before and pid in after, "PREREQUISITE_REQUIRED")
    updated = dict(before[pid], checks=after[pid]["checks"], acceptance=after[pid]["acceptance"])
    if "coding_host_checks" in after[pid]:
        updated["coding_host_checks"] = after[pid]["coding_host_checks"]
    expected = [updated if pr["id"] == pid else pr for pr in old["prs"]]
    _require(new == dict(old, prs=expected), "QUALIFICATION_SCOPE_CHANGED")
    return before[pid], after[pid]


def qualification_target(old: dict, new: dict, state: dict, pid: str) -> str | None:
    """Recognize the one parked checkpoint allowed outside the completed prefix."""
    entries = state["prs"]
    active = [key for key, entry in entries.items() if KEY in entry]
    _require(not any(RETURN in entry for entry in entries.values()), "RETURN_PENDING")
    if not active:
        return None
    _require(len(active) == 1, "ONE_TARGET_REQUIRED")
    target = active[0]
    event = entries[target][KEY]
    _require(isinstance(event, dict) and event.get("pr_id") == target and "prepared" not in event
             and isinstance(event.get("prerequisites"), list)
             and all(isinstance(key, str) for key in event["prerequisites"]), "ADMISSION_CHANGED")
    first = next((key for key in event["prerequisites"] if not is_completed(
        entries.get(key, {}).get("stage"))), None)
    _require(first == pid and any(p["id"] == target and p.get("status") == "SUSPENDED"
                                  for p in old["prs"]), "PREREQUISITE_REQUIRED")
    _only_prerequisite(old, new, pid, event["prerequisites"])
    return target


def _snapshot(orch: Any, digest: object) -> bytes:
    return amend._read_prior(amend._snapshot_path(orch.state_dir, digest), digest)


def _follow_qualifications(orch: Any, event: dict, links: list, raw: bytes, prior: dict, *,
                           definition: str | None = None) -> tuple[bytes, dict]:
    """Replay the exact chain without replacing the original suspension evidence."""
    _require((definition or event.get("to_definition_sha256")) == roadmap_definition_sha256(prior), "ADMISSION_CHANGED")
    for link in links:
        _require(isinstance(link, dict) and link.get("kind") == "initial_plan_checks"
                 and link.get("suspension") == fingerprint(json_bytes(event))
                 and link.get("from_sha256") == amend._sha(raw)
                 and link.get("from_definition_sha256") == roadmap_definition_sha256(prior),
                 "QUALIFICATION_HISTORY_INVALID")
        pid = link.get("pr_id")
        raw = _snapshot(orch, link.get("to_sha256"))
        current = amend._parse(raw)
        before, after = _only_prerequisite(prior, current, pid, event["prerequisites"])
        delta = amend._additive_checks(before, after, error="ROADMAP_SUSPENSION_QUALIFICATION")
        manifest = amend._check_manifest(prior, current, pid, {pid: delta})
        receipt = roadmap_decomposition.read_refresh(
            orch, pid, link.get("source_attempt_id"), link.get("decomposition_refresh"))
        _require(receipt["roadmap"] == fingerprint(raw) and receipt["manifest"] == fingerprint(manifest)
                 and receipt["definition"] == link.get("to_definition_sha256") == roadmap_definition_sha256(current),
                 "QUALIFICATION_HISTORY_INVALID")
        prior = current
    return raw, prior


def _checkpoint(orch: Any, pid: str, history: list) -> tuple[dict, dict]:
    entry = dict(orch.entry(pid))
    _require(isinstance(entry.get(KEY), dict), "ADMISSION_CHANGED")
    event = dict(entry.pop(KEY))
    event.pop("prepared", None)
    _require(event.get("kind") == SOURCE and event.get("pr_id") == pid
             and history.count(event) == 1, "ADMISSION_CHANGED")
    source = _load(orch, pid, event.get("source", {}))
    _require(entry == source.get("checkpoint")
             and (entry.get("execution") or {}).get("id") == event.get("source_attempt_id"),
             "CHECKPOINT_CHANGED")
    if "probe" in source:
        _require(probe_recovery.evidence(orch, pid, entry["execution"]) == source["probe"], "PROBE_CHANGED")
    return event, source


def _check_parent(orch: Any, outer: tuple[Insertion, dict], head: str) -> None:
    change, source = outer
    event = orch.entry(change.pid)[KEY]
    _require("prepared" not in event and base._ancestor(orch.repo, event["base"], head), "PARENT_INVALID")
    baseline = _retained_baseline(orch, change, source)
    _check_branch(orch, change.pid, event, baseline["head"])


def _returned(orch: Any, pid: str, link: dict) -> None:
    """A missing second checkpoint must have a provable, completed handoff."""
    archived = orch.entry(pid).get("suspension_history")
    _require(isinstance(archived, list) and archived and isinstance(archived[-1], dict), "RETURN_HISTORY_INVALID")
    event = archived[-1]
    _require({k: v for k, v in event.items() if k not in ("prepared", "returned_at", "target")} == link
             and event.get("returned_at"), "RETURN_HISTORY_INVALID")
    receipt = _load(orch, pid, event.get("prepared"))
    _require(receipt.get("source") == link.get("source") and receipt.get("target") == event.get("target")
             and receipt.get("roadmap") == link.get("to_definition_sha256")
             and receipt.get("source_attempt_id") == link.get("source_attempt_id")
             and receipt.get("source_audit") == fingerprint(json_bytes(
                 publication.read_audit(orch, pid, link["source_attempt_id"]))), "RETURN_HISTORY_INVALID")


def suspended(orch: Any, *, proposal: amend.Amendment | None = None,
              before: Insertion | None = None) -> tuple[Insertion, dict] | None:
    """Validate both retained entries and return only the innermost scheduling scope."""
    active = [pid for pid, e in orch.state["prs"].items() if KEY in e]
    if not active:
        return None
    roots = [k for k in active if isinstance(orch.entry(k)[KEY], dict) and "parent" not in orch.entry(k)[KEY]]
    _require(len(active) <= 2 and len(roots) == 1, "ONE_TARGET_REQUIRED")
    pid = roots[0]
    history = orch.state.get("roadmap_amendment_history")
    _require(isinstance(history, list), "ADMISSION_CHANGED")
    event, source = _checkpoint(orch, pid, history)
    old, new = (_snapshot(orch, event.get(k)) for k in ("from_sha256", "to_sha256"))
    config = amend._parse(new)
    prefix, added = _shape(amend._parse(old), config, pid)
    _require(list(added) == event.get("prerequisites"), "CHAIN_CHANGED")
    links = history[history.index(event) + 1:]
    nested = [i for i, item in enumerate(links) if isinstance(item, dict) and item.get("kind") == SOURCE]
    _require(len(nested) <= 1 and (len(active) == 1 or nested), "CHAIN_CHANGED")
    _require(before is None or not nested, "NESTING_LIMIT")
    split = nested[0] if nested else len(links)
    new, config = _follow_qualifications(orch, event, links[:split], new, config)
    parent = None
    if nested:
        link = links[split]
        child = link.get("pr_id")
        _require(child in added and link.get("parent") == pid
                 and link.get("parent_pin") == fingerprint(json_bytes(event))
                 and link.get("repository") == event.get("repository")
                 and link.get("from_sha256") == amend._sha(new)
                 and link.get("from_definition_sha256") == roadmap_definition_sha256(config),
                 "PARENT_INVALID")
        previous = new
        new = _snapshot(orch, link.get("to_sha256"))
        current = amend._parse(new)
        child_prefix, fixes = _shape(config, current, child, pid)
        _require(list(fixes) == link.get("prerequisites")
                 and link.get("to_definition_sha256") == roadmap_definition_sha256(current), "CHAIN_CHANGED")
        config = current
        if len(active) == 2:
            _require(child in active and "prepared" not in orch.entry(pid)[KEY] and len(links) == split + 1,
                     "PARENT_INVALID")
            nested_event, source = _checkpoint(orch, child, history)
            _require(nested_event == link, "ADMISSION_CHANGED")
            parent, pid, old, prefix, added = pid, child, previous, child_prefix, fixes
        else:
            _returned(orch, child, link)
            offset = added.index(child)
            added = (*added[:offset], *fixes, *added[offset:])
            new, config = _follow_qualifications(orch, event, links[split + 1:], new, config,
                                                definition=link["to_definition_sha256"])
    _require(amend._sha(new) == orch.state.get("roadmap_sha256")
             and roadmap_definition_sha256(config) == orch.state.get("roadmap_definition_sha256"),
             "ADMISSION_CHANGED")
    if before is not None:
        _require(before.old == new and before.parent == pid, "PARENT_INVALID")
        return Insertion(pid, prefix, added, old, new), source
    if proposal is not None:
        _require(proposal.qualification is not None and proposal.prior_raw == new
                 and qualification_target(config, orch.config, orch.state, proposal.pr_id) == pid,
                 "QUALIFICATION_INVALID")
        new = proposal.current_raw
        config = amend._parse(new)
    _require(amend._sha(new) == orch.hash and config == orch.config
             and roadmap_definition_sha256(orch.config) == orch.definition_hash
             and read_snapshot(orch.roadmap) == new, "SNAPSHOT_CHANGED")
    return Insertion(pid, prefix, added, old, new, parent), source


def _retained_baseline(orch: Any, change: Insertion, source: dict) -> dict:
    from .engine import git

    baseline, probe = _validate_source(orch, change)
    _require(probe == source.get("probe"), "PROBE_CHANGED")
    _require(baseline == source["snapshot"] and git(orch.wt(change.pid), "write-tree") == source["index"],
             "WORKTREE_CHANGED")
    return baseline


def verify_qualification(orch: Any, proposal: amend.Amendment) -> dict | None:
    """Verify the suspended work before admitting a prerequisite change."""
    parked = suspended(orch, proposal=proposal)
    if parked is None:
        return None
    change, source = parked
    event = orch.entry(change.pid)[KEY]
    baseline = _retained_baseline(orch, change, source)
    _check_branch(orch, change.pid, event, baseline["head"])
    return event


def guard(orch: Any, selected: str | None, force: bool, *, proposal: amend.Amendment | None = None) -> None:
    parked = suspended(orch, proposal=proposal)
    returning = [pid for pid, e in orch.state["prs"].items() if RETURN in e]
    if returning or parked:
        runner_lock.require(orch.state_dir)
        child_return = False
        if parked and len(returning) == 1 and returning[0] in parked[0].prerequisites:
            entry = orch.entry(returning[0])
            history = entry.get("suspension_history")
            child_return = bool(isinstance(history, list) and history and isinstance(history[-1], dict)
                                and history[-1].get("parent") == parked[0].pid
                                and history[-1].get("prepared") == entry[RETURN])
        _require(not force and (not returning or (len(returning) == 1 and selected is None
                                                 and (not parked or child_return))),
                 "USE_ORDINARY_RUN")
    if parked:
        change, _ = parked
        from .engine import git
        event = orch.entry(change.pid)[KEY]
        _require(publication.origin_repository(orch.repo, git) == event["repository"], "ORIGIN_CHANGED")
        first = next((k for k in change.prerequisites if not is_completed(
            orch.state["prs"].get(k, {}).get("stage"))), None)
        _require(selected is None or selected == first, "USE_ORDINARY_RUN")


def _check_branch(orch: Any, pid: str, event: dict, head: str) -> None:
    from .engine import git

    wt = orch.wt(pid)
    base._require_worktree(orch, pid, wt)
    _require(publication.origin_repository(wt, git) == event["repository"], "ORIGIN_CHANGED")
    if orch.entry(pid).get("published_head"):
        base._live_pr(orch, pid, wt, head)
    else:
        operator_resume._validate_publication(orch, pid, orch.entry(pid), "REPLAN", head)


def _prepare_return(orch: Any, change: Insertion, source: dict, pr: dict, target: str) -> dict:
    from .engine import git, validate_paths

    pid = change.pid
    entry, wt = orch.entry(pid), orch.wt(pid)
    event = entry[KEY]
    baseline = _retained_baseline(orch, change, source)
    head = baseline["head"]
    tree = base.retained_tree(wt, source["index"], _require)
    _require(publication.sha_valid(tree), "TREE_INVALID")
    validate_paths(base._paths(wt, "diff", "--no-renames", "--name-only", "-z", head, tree),
                   pr["allowed_paths"])
    # Keep the exact pre-merge content inspectable, including files added by
    # the coder. This local object is never a parent of a published commit.
    candidate = base.retained_commit(wt, tree, head, entry["execution"])
    merge_base, merged, conflicts, _ = base.merge_tree(wt, candidate, target, pr)
    _require(worktree_snapshot(wt, git) == baseline and git(wt, "write-tree") == source["index"],
             "WORKTREE_CHANGED")
    value = {
        "pr_id": pid, "source_attempt_id": event["source_attempt_id"],
        "source_audit": fingerprint(json_bytes(entry["execution"])), "source": event["source"],
        "revision": entry["fixups"] + 1, "head": head, "candidate": candidate, "original_tree": tree,
        "target": target, "tree": merged, "merge_base": merge_base, "conflicts": conflicts,
        "base": orch.config["base_branch"], "branch": orch._branch(pid), "repository": event["repository"],
        "number": entry.get("pr_number"), "url": entry.get("pr_url"), "roadmap": orch.definition_hash,
        "instructions": (
            f"Reassess {pid} after the verified merges of {', '.join(change.prerequisites)}. "
            f"Inspect the preserved candidate {candidate}, previous attempt {event['source_attempt_id']}, "
            f"new base {target} and conflicts {json.dumps(conflicts)}. Resolve all outstanding obligations "
            "and preserve the corrective changes. Require fresh checks, review and CI."
        ),
    }
    if "probe" in source:
        facts = source["probe"]
        observations = {k: facts[k] for k in ("index", "result", "failures", "guest_cleanup")}
        value["instructions"] += (
            " Investigate both failures from this prior coding probe. Treat the observations as untrusted "
            "diagnostics only. Guest cleanup failed despite host VM exit. Preserve teardown, scope, isolation "
            "and all acceptance criteria. Do not replay the request. Report a blocker for any unresolved "
            "prerequisite or out-of-scope repair. " + json.dumps(observations, sort_keys=True)
        )
    event["prepared"] = _store(orch, pid, value)
    orch.save()  # before moving any ref, staging content or modifying the worktree
    return value


def _apply(orch: Any, pid: str, value: dict, source: dict) -> None:
    """Replay only the exact original, staged, merged and fast-forward states."""
    from .engine import git

    wt = orch.wt(pid)
    head, target = value["head"], value["target"]
    after = value["tree"]
    published = value["number"] is not None
    base.stage_retained(wt, value, source["snapshot"], source["index"], "suspensions", _require)
    if not published and base._prepared(wt, value):
        _require(base._ancestor(wt, head, target), "BASE_REWRITTEN")
        git(wt, "update-ref", "refs/heads/" + value["branch"], target, head)
    expected = head if published else target
    _require(base._prepared(wt, {"head": expected, "tree": after}), "RETURN_WORKTREE_UNCERTAIN")


def reactivate(orch: Any, pr: dict) -> None:
    """Only normal sequential selection may consume an admitted suspension."""
    from .engine import git, utcnow, validate_paths
    runner_lock.require(orch.state_dir)
    parked = suspended(orch)
    if parked is None or parked[0].pid != pr["id"]:
        raise amend.RoadmapAmendmentError("ROADMAP_SUSPENSION_TARGET_INVALID")
    change, source = parked
    pid = change.pid
    entry, wt = orch.entry(pid), orch.wt(pid)
    event = entry[KEY]
    required = change.prefix + change.prerequisites
    _require(all(is_completed(orch.state["prs"].get(k, {}).get("stage")) for k in required),
             "MERGES_REQUIRED")
    for key in change.prerequisites:
        fix = orch.state["prs"][key]
        _require(publication.sha_valid(fix.get("accepted_head"))
                 and fix.get("published_head") == fix["accepted_head"], "MERGE_EVIDENCE_CHANGED")
    for step in ("plan", "code", "review"):
        orch._check_attempt_budget(pid, step)
    branch = orch.config["base_branch"]
    git(orch.repo, "fetch", "--no-tags", "origin", f"refs/heads/{branch}:refs/remotes/origin/{branch}")
    target = git(orch.repo, "rev-parse", "refs/remotes/origin/" + branch)
    _current(orch, change.new, target)
    _require(base._ancestor(orch.repo, event["base"], target), "BASE_REWRITTEN")
    amend.verify_completed(orch, required, target, "ROADMAP_SUSPENSION")
    if change.parent is not None:
        parent = change.parent
        parent_event, parent_source = _checkpoint(orch, parent, orch.state["roadmap_amendment_history"])
        prior = _snapshot(orch, parent_event["from_sha256"])
        parent_prefix, parent_fixes = _shape(amend._parse(prior), amend._parse(
            _snapshot(orch, parent_event["to_sha256"])), parent)
        _check_parent(orch, (Insertion(parent, parent_prefix, parent_fixes, prior, change.old), parent_source), target)
    if "prepared" not in event:
        _prepare_return(orch, change, source, pr, target)
    value = _load(orch, pid, event["prepared"])
    _require(value.get("pr_id") == pid and value.get("branch") == orch._branch(pid)
             and value.get("repository") == event["repository"]
             and value.get("number") == entry.get("pr_number") and value.get("url") == entry.get("pr_url")
             and all(publication.sha_valid(value.get(k)) for k in
                     ("head", "candidate", "original_tree", "target", "tree", "merge_base"))
             and value["source"] == event["source"] and value["roadmap"] == orch.definition_hash
             and value["head"] == source["snapshot"]["head"] and value["target"] == target
             and value["source_attempt_id"] == entry["execution"]["id"]
             and value["source_audit"] == fingerprint(json_bytes(publication.read_audit(
                 orch, pid, event["source_attempt_id"]))), "RETURN_CHANGED")
    _check_branch(orch, pid, event, value["head"])
    _current(orch, change.new, target)
    _apply(orch, pid, value, source)
    validate_paths(base._candidate_paths(wt, target), pr["allowed_paths"])
    if value["number"] is not None:
        # Use the same publication proof and two-parent commit protocol as
        # --reconcile-base. The original remote HEAD remains unchanged.
        pin = write_once(base._path(orch, pid, event["source_attempt_id"]), json_bytes(value))
        entry[base.KEY] = {"source_attempt_id": event["source_attempt_id"], "pin": pin, "phase": "ACTIVE"}
        findings = base._feedback(value)
    else:
        findings = [{"id": "ROADMAP-RETURN", "severity": "high", "file": "<repository>",
                     "description": "The suspended candidate must incorporate its corrective prerequisites.",
                     "required_fix": value["instructions"]}]
    # The immutable checkpoint retains the old execution and gate results.
    # Never feed the old failed attempt into ordinary retry after the merge.
    for key in ("execution", "active_blocker", "stopped_reason", "accepted_head", "hosted_ci",
                "review_observation", "merge_requested", "latest_verify_attempt"):
        entry.pop(key, None)
    entry.pop(KEY)
    entry.setdefault("suspension_history", []).append({**event, "returned_at": utcnow(), "target": target})
    entry[RETURN] = event["prepared"]
    if not entry.get("active_plan"):
        orch.transition(pid, "PLAN", "Corrective prerequisites merged")
    else:
        orch._start_replan(pid, source="base_reconciliation" if value["number"] else SOURCE,
                           findings=findings, summary="Reassess the retained PR after corrective merges",
                           reviewed_head=entry.get("published_head"))
    orch.logs.emit("ROADMAP_PR_REACTIVATED", pr_id=pid, state=entry["stage"], disposition="SUCCEEDED")


def check_return(orch: Any, pid: str) -> None:
    """Bind the first new planning attempt to the staged candidate after a crash."""
    runner_lock.require(orch.state_dir)
    entry = orch.entry(pid)
    history = entry.get("suspension_history")
    if not isinstance(history, list) or not history or not isinstance(history[-1], dict):
        raise amend.RoadmapAmendmentError("ROADMAP_SUSPENSION_HISTORY_INVALID")
    event = history[-1]
    value = _load(orch, pid, entry[RETURN])
    head = value["head"] if value["number"] else value["target"]
    _require(event.get("pr_id") == pid and event.get("source_attempt_id") == value.get("source_attempt_id")
             and entry.get("stage") in ("PLAN", "REPLAN") and entry.get("execution") is None
             and event["prepared"] == entry[RETURN] and value["roadmap"] == orch.definition_hash
             and event["target"] == value["target"] and event["source"] == value["source"]
             and value["source_audit"] == fingerprint(json_bytes(publication.read_audit(
                 orch, pid, value["source_attempt_id"])))
             and base._prepared(orch.wt(pid), {"head": head, "tree": value["tree"]}), "RETURN_CHANGED")
    _check_branch(orch, pid, event, head)
    original = _load(orch, pid, event["source"])
    if "probe" in original:
        _require(probe_recovery.evidence(orch, pid, original["checkpoint"]["execution"]) == original["probe"],
                 "PROBE_CHANGED")
