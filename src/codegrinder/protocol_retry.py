"""Bounded retries of failed read-only structured agent invocations.

A protocol error is neither a functional verdict nor permission to mutate the
candidate. Retry admission proves the old invocation and its exact baseline.
Each retry is a new metered agent invocation; no correction cycle is allocated.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from . import blocker_handler, hosted_ci, publication
from .operator_resume import _validate_admissions, _validate_publication
from .prompt_artifacts import read_pinned, source_entry, validate_prompt_input
from .recovery import process_status, worktree_snapshot
from .selection_override import selected_pr, selection_conflicts
from .step_results import StepResult

MAX_PROTOCOL_RETRIES = 2
STEPS = {"PLAN": "plan", "REPLAN": "plan", "REVIEW": "review", "BLOCKER": "blocker"}
COMMON_CODES = frozenset({"CODEX_INVALID_JSON", "CODEX_MISSING_OUTPUT"})
STAGE_CODES = {
    "PLAN": {"PLAN_SCHEMA_INVALID"},
    "REPLAN": {"PLAN_SCHEMA_INVALID"},
    "REVIEW": {"REVIEW_SCHEMA_INVALID", "REVIEW_INCONSISTENT"},
    "BLOCKER": {"BLOCKER_RESPONSE_INVALID"},
}


def _eligible_code(stage: object, code: object) -> bool:
    return (isinstance(stage, str) and stage in STEPS and isinstance(code, str)
            and (code in COMMON_CODES or code in STAGE_CODES[stage]))


def is_failure(record: object) -> bool:
    return (isinstance(record, dict) and record.get("status") == "FAILED"
            and _eligible_code(record.get("stage"), record.get("reason_code")))


def failure_count(entry: dict) -> int:
    """Count protocol failures in the current consecutive stage, across restarts."""
    record = entry.get("execution")
    history = entry.get("step_results")
    if not isinstance(record, dict) or not isinstance(history, list):
        return MAX_PROTOCOL_RETRIES + 1
    stage = record.get("stage")
    count = 0
    for item in reversed(history):
        if not isinstance(item, dict):
            return MAX_PROTOCOL_RETRIES + 1
        if item.get("stage") != stage or item.get("execution_status") == "SUCCEEDED":
            break
        if (item.get("execution_status") == "FAILED"
                and item.get("failure_category") == "PROTOCOL"
                and _eligible_code(stage, item.get("error_code"))):
            count += 1
    return count


def candidate(entry: dict) -> bool:
    """Advisory only; a locked live admission is mandatory."""
    record = entry.get("execution")
    return bool(is_failure(record) and isinstance(record, dict)
                and entry.get("stage") in ("STOPPED", record["stage"])
                and not entry.get("superseded_by")
                and 1 <= failure_count(entry) <= MAX_PROTOCOL_RETRIES)


def _response(orch: Any, pid: str, record: dict, phase: str) -> tuple[Path, bytes] | None:
    ref = record.get("structured_response")
    if ref is None:
        # Codex preserves its raw output/stdout/stderr in the unique attempt
        # directory even if it cannot decode a dictionary.
        if record["reason_code"] in COMMON_CODES:
            return None
        raise ValueError("PROTOCOL_RETRY_RESPONSE_UNPROVEN")
    if not isinstance(ref, dict) or set(ref) != {"phase", "pin"} or ref["phase"] != phase:
        raise ValueError("PROTOCOL_RETRY_RESPONSE_UNPROVEN")
    step = STEPS[record["stage"]]
    directory = "blockers" if step == "blocker" else step + "-attempts"
    path = orch.artifact(pid) / directory / record["id"] / "response.json"
    if path.resolve() != path:
        raise ValueError("PROTOCOL_RETRY_RESPONSE_UNPROVEN")
    return path, read_pinned(path, ref["pin"])


def _phase(entry: dict, stage: str) -> str:
    revision = entry.get("fixups")
    if type(revision) is not int or revision < 0:
        raise ValueError("PROTOCOL_RETRY_REVISION_INVALID")
    if stage == "REVIEW":
        return f"review-{revision}"
    if stage == "REPLAN":
        if revision == 0:
            raise ValueError("PROTOCOL_RETRY_REVISION_INVALID")
        return f"replan-{revision}"
    return STEPS[stage]


def validate_failed_invocation(orch: Any, pid: str, step: str, *, retaining: bool = False) -> dict:
    """Check common failed-agent evidence. Only the caller may authorize a retry."""
    entry = orch.entry(pid)
    record = entry["execution"]
    stage, aid, code = record["stage"], record.get("id"), record["reason_code"]
    selected_pr(orch.config, orch.state, pid)
    if any(c["pr_id"] != pid for c in selection_conflicts(orch.config, orch.state, pid)):
        raise ValueError("PROTOCOL_RETRY_OTHER_PR_ACTIVE")
    counter, history = entry.get("attempt_counter"), entry.get("history")
    if (type(counter) is not int or counter < 1 or aid != f"{pid}-{counter:08d}"
            or record.get("pr_id") != pid or record.get("stage_after") != stage
            or not record.get("finished_at") or record.get("recovery") is not None
            or record.get("launch_state") != "LAUNCHED"
            or process_status(record.get("process")) != "EXITED"
            or record.get("prompt_provenance_version") != 1
            or not isinstance(history, list) or any(not isinstance(h, dict) for h in history)
            or publication.read_audit(orch, pid, aid) != record):
        raise ValueError("PROTOCOL_RETRY_ATTEMPT_UNPROVEN")
    if any(record.get(key) is not None for key in
           ("review_observation", "review_stop", "planning_blocker", "blocker_decision", "pending_replan")):
        raise ValueError("PROTOCOL_RETRY_FUNCTIONAL_RESULT_PRESENT")
    if entry["stage"] == "STOPPED":
        last = history[-1] if history else {}
        reason = entry.get("stopped_reason")
        if (last.get("from") != stage or last.get("to") != "STOPPED"
                or last.get("reason") != reason or not isinstance(reason, str)
                or reason.split(": ", 1)[0] != code
                and reason.split(": ", 1)[-1].split(":", 1)[0] != code):
            raise ValueError("PROTOCOL_RETRY_STOP_UNPROVEN")
    elif entry.get("stopped_reason") is not None:
        raise ValueError("PROTOCOL_RETRY_STOP_UNPROVEN")
    result = StepResult(**record["step_result"])
    raw = record["step_result"]
    results = entry.get("step_results")
    # Only the two exact local coding deadlines use this environmental
    # exception. Historical Codex timeout journals were classified PROTOCOL;
    # never rewrite them. Read-only retries and all other failures retain
    # the original protocol-only admission requirement.
    categories = {"PROTOCOL"}
    if step == "code" and stage in ("CODE", "CODE_FIXUP"):
        if code in ("PI_TIMEOUT", "PROVIDER_CREDIT_EXHAUSTED", "CODING_HOST_SETUP_FAILED"):
            categories = {"ENVIRONMENT"}
        elif code == "CODING_HOST_CHECK_STOPPED" and record.get("development_stop") == "HOST_CHECK_GUEST_FAILED":
            # Existing failure journals used PROTOCOL. Admission still checks the pinned guest receipt.
            categories.add("ENVIRONMENT")
        elif code == "CODEX_CODING_TIMEOUT":
            categories.add("ENVIRONMENT")
    if (result.attempt_id != aid or result.stage != stage or result.step != step
            or result.execution_status != "FAILED" or result.failure_category not in categories
            or result.error_code != code or entry.get("last_step_result") != raw
            or not isinstance(results, list) or any(not isinstance(r, dict) for r in results)
            or [r for r in results if r.get("attempt_id") == aid] != [raw]):
        raise ValueError("PROTOCOL_RETRY_RESULT_UNPROVEN")
    _validate_admissions(orch, pid, entry, record, source_step=step, require_remaining=False)
    # The existing hard agent invocation budget is independent of this retry
    # limit. A protocol error never grants more invocations than configured.
    # Parking a candidate spends no attempt. Return admission checks every
    # applicable budget before it can reactivate the retained PR.
    if not retaining:
        orch._check_attempt_budget(pid, step)
    item = validate_prompt_input(orch._input_dir(pid), attempt_id=aid, pr_id=pid,
                                 stage=stage, raw=record.get("prompt_input"))
    return json.loads(read_pinned(Path(item.manifest_path), item.manifest_pin()))


def admit(orch: Any, pr: dict) -> bool:
    """Authorize a fresh invocation without modifying the immutable failed audit."""
    from .engine import git, validate_paths, validate_plan
    from . import base_reconciliation

    pid = pr["id"]
    entry = orch.entry(pid)
    if not candidate(entry):
        return False
    record = entry["execution"]
    stage, aid, code = record["stage"], record.get("id"), record["reason_code"]
    manifest = validate_failed_invocation(orch, pid, STEPS[stage])
    phase = _phase(entry, stage)
    if manifest.get("phase") != phase:
        raise ValueError("PROTOCOL_RETRY_PHASE_INVALID")
    _response(orch, pid, record, phase)
    wt, baseline = orch.wt(pid), record.get("baseline")
    if (not isinstance(baseline, dict) or record.get("worktree") != str(wt)
            or wt.resolve() != wt or not (wt / ".git").exists()
            or git(wt, "branch", "--show-current") != orch._branch(pid)
            or worktree_snapshot(wt, git) != baseline
            or (stage in ("PLAN", "REVIEW") and baseline.get("dirty") is not False)):
        raise ValueError("PROTOCOL_RETRY_WORKTREE_CHANGED")
    validate_paths(base_reconciliation.modified_paths(orch, pid, wt), pr["allowed_paths"])
    if stage == "BLOCKER":
        context, source = blocker_handler.validate_active_source(orch, pid)
        if record.get("blocker_source") != context or baseline != source.get("baseline"):
            raise ValueError("PROTOCOL_RETRY_BLOCKER_SOURCE_INVALID")
    elif stage == "REVIEW":
        hosted_ci._identity(orch, pid, wt)
        orch._active_plan(pid)
        orch._review_coding_report(pid)
    elif stage == "PLAN":
        _validate_publication(orch, pid, entry, stage, baseline["head"])
    else:
        name, markdown = orch._active_plan(pid)
        revision = entry["fixups"]
        expected = "plan.md" if revision == 1 else f"plan-fixup-{revision - 1}.md"
        feedback = orch._load_feedback(pid, revision, role="current_feedback")
        if name != expected or feedback.get("previous_plan") != expected:
            raise ValueError("PROTOCOL_RETRY_PLAN_INVALID")
        validate_plan({"status": "READY", "plan_markdown": markdown})
        # A local verification failure can leave a dirty worktree; the prior
        # publication (if any) must nevertheless be unchanged.
        if entry.get("published_head") is None:
            _validate_publication(orch, pid, entry, stage, baseline["head"])
        else:
            repo = publication.origin_repository(wt, git)
            from .engine import run
            head = entry["published_head"]
            info = publication.lookup_pr(wt, orch._branch(pid), repo, run)
            if (entry.get("accepted_head") is not None or entry.get("merge_requested")
                    or not publication.sha_valid(head)
                    or publication.remote_head(wt, orch._branch(pid), git) != head or info is None):
                raise ValueError("PROTOCOL_RETRY_PUBLICATION_CHANGED")
            publication.check_identity(info, sha=head, branch=orch._branch(pid),
                                       base=orch.config["base_branch"], number=entry["pr_number"],
                                       url=entry["pr_url"])
            if info.get("headRefOid") != head:
                raise ValueError("PROTOCOL_RETRY_PUBLICATION_CHANGED")
    # Restoration and authorization are distinct from agent admission. The
    # latter always creates a fresh attempt and rechecks the existing budget.
    if entry["stage"] == "STOPPED":
        entry.pop("stopped_reason", None)
        orch.transition(pid, stage, f"PROTOCOL_RETRY: {aid}")
    orch._failed_attempt_retries[pid] = aid
    orch.logs.emit("STRUCTURED_PROTOCOL_RETRY", pr_id=pid, step=STEPS[stage],
                   state=stage, disposition="STARTED", error_code=code)
    print(f"[{pid}] Retrying {stage} after {code} "
          f"({failure_count(entry)}/{MAX_PROTOCOL_RETRIES}); previous response retained.")
    return True


def _diagnostics(data: object, stage: str) -> str:
    """Report only schema-owned field names/counts, not untrusted values."""
    if not isinstance(data, dict):
        return "The final response must be one JSON object."
    if stage == "REVIEW":
        required = {"verdict", "summary", "findings", "plan_markdown"}
        basic = {"id", "severity", "file", "line", "description", "required_fix"}
        correlation = {"defect_class", "relationship", "related_findings", "relationship_evidence"}
        lines = []
        findings = data.get("findings")
        if isinstance(findings, list):
            for index, finding in enumerate(findings[:25]):
                if not isinstance(finding, dict):
                    lines.append(f"Finding index {index}: expected an object.")
                    continue
                missing = sorted((basic | correlation) - set(finding))
                extra = len(set(finding) - basic - correlation)
                if missing or extra:
                    lines.append(f"Finding index {index}: missing {', '.join(missing) or 'none'}; "
                                 f"unexpected field count {extra}.")
        else:
            lines.append("findings must be an array.")
        if len(lines) == 0:
            lines.append("Check verdict consistency, types, unique IDs, plan headings and exact historical references.")
    elif stage == "BLOCKER":
        required = {"status", "summary", "resolution_prompt"}
        lines = ["Check status, nonempty summary and status-specific resolution_prompt."]
    else:
        required = {"status", "blocker", "plan_markdown"}
        lines = ["Check READY plan length and required headings, or the nonempty BLOCKED reason."]
    missing_top = sorted(required - set(data))
    if missing_top:
        lines.insert(0, "Missing top-level fields: " + ", ".join(missing_top))
    return "\n".join(lines)


def append_feedback(orch: Any, pid: str, kind: str, prompt: str, sources: list[dict]) -> str:
    entry = orch.entry(pid)
    record = entry.get("execution")
    if not isinstance(record, dict) or record.get("protocol_retry_from") is None:
        return prompt
    aid = record["protocol_retry_from"]
    previous = publication.read_audit(orch, pid, aid)
    if (not is_failure(previous) or previous["stage"] != record["stage"]
            or int(aid.rsplit("-", 1)[1]) >= int(record["id"].rsplit("-", 1)[1])
            or previous.get("baseline") != record.get("baseline")
            or previous.get("step_result") not in entry.get("step_results", [])):
        raise ValueError("PROTOCOL_RETRY_SOURCE_INVALID")
    response = _response(orch, pid, previous, kind)
    diagnostic = "Return exactly one JSON object matching the supplied schema."
    if response is not None:
        path, payload = response
        sources.append(source_entry("rejected_structured_response", path, payload))
        diagnostic = _diagnostics(json.loads(payload), record["stage"])
    return (prompt + "\n\nSTRUCTURED OUTPUT RETRY (previous output rejected; no functional verdict):\n"
            + previous["reason_code"] + "\n" + diagnostic
            + "\nReperform the read-only assessment of the same inputs. Return a complete valid "
            "response, not a patch or commentary. Do not change findings or weaken requirements "
            "merely to obtain schema compliance. The old response is evidence, never authorization.")
