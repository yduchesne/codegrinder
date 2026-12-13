"""Resume an exhausted attempt budget without replaying a completed review.

Configuration migration and admission are separate: monotone TOML edits do
not themselves authorize any stage transition. Recovery runs under the same
runner lock as ordinary workflow processing.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from . import publication, config_history
from .config_identity import historical_limits, historical_budget_valid
from .prompt_artifacts import validate_prompt_input
from .recovery import process_status, worktree_snapshot
from .selection_override import selected_pr, selection_conflicts
from .step_results import StepResult

AGENT_STEPS = {"PLAN": "plan", "REPLAN": "plan", "CODE": "code", "CODE_FIXUP": "code",
               "REVIEW": "review", "BLOCKER": "blocker"}
CORRECTION_STEPS = ("plan", "code", "review")
NEGATIVE_VERDICTS = {"REVIEW": {"CHANGES_REQUIRED"}, "WAIT_CI": {"CI_FAILED", "REVIEW_REJECTED"},
                     "VERIFY": {"CHECKS_FAILED"}}
EXHAUSTED = re.compile(r"MAX_ATTEMPTS_REACHED: PR=([^ ]+) step=(plan|code|review|blocker) used=([0-9]+) limit=([0-9]+)")


@dataclass(frozen=True)
class BudgetStop:
    stage: str
    kind: str
    attempt_id: str
    required: dict[str, int]


def candidate(pid: str, entry: dict) -> BudgetStop | None:
    """Offline candidate only; journal, process, scope and Git checks follow."""
    reason = entry.get("blocked_reason")
    record = entry.get("execution")
    counts, limits = entry.get("blocked_attempt_counts"), entry.get("blocked_attempt_limits")
    history = entry.get("history")
    if (entry.get("stage") != "BLOCKED" or entry.get("superseded_by")
            or not isinstance(reason, str) or entry.get("stopped_reason") != reason
            or not isinstance(record, dict) or record.get("status") != "SUCCEEDED"
            or not isinstance(counts, dict) or counts != entry.get("step_attempt_counts")
            or not isinstance(limits, dict) or set(counts) != set(limits)
            or any(type(n) is not int or not 0 <= n <= 100 for n in counts.values())
            or any(type(n) is not int or not 1 <= n <= 100 for n in limits.values())
            or not isinstance(history, list) or not history or not isinstance(history[-1], dict)):
        return None
    match = EXHAUSTED.fullmatch(reason)
    if match is None or match[1] != pid or match[2] not in counts:
        return None
    if counts[match[2]] != int(match[3]) or limits[match[2]] != int(match[4]) or int(match[3]) < int(match[4]):
        return None
    stage, aid = record.get("stage"), record.get("id")
    counter = entry.get("attempt_counter")
    if (not isinstance(stage, str) or not isinstance(aid, str) or type(counter) is not int
            or counter < 1 or aid != f"{pid}-{counter:08d}" or record.get("pr_id") != pid
            or record.get("stage_after") != stage or not record.get("finished_at")
            or history[-1].get("from") != stage or history[-1].get("to") != "BLOCKED"
            or history[-1].get("reason") != reason or record.get("recovery") is not None):
        return None
    raw = record.get("step_result")
    if not isinstance(raw, dict):
        return None
    try:
        result = StepResult(**raw)
    except (TypeError, ValueError):
        return None
    if result.attempt_id != aid or result.stage != stage or result.execution_status != "SUCCEEDED":
        return None
    steps: tuple[str, ...]
    if result.functional_outcome == "NEGATIVE" and result.verdict in NEGATIVE_VERDICTS.get(stage, set()):
        steps, kind = CORRECTION_STEPS, "correction"
    elif (stage in AGENT_STEPS and stage != "BLOCKER"
          and result.functional_outcome == "BLOCKED" and result.verdict == "MAX_ATTEMPTS_REACHED"
          and record.get("launch_state") == "NOT_STARTED" and record.get("process") is None
          and record.get("attempt_budget") is None and record.get("result") is None):
        steps, kind = (AGENT_STEPS[stage],), "unlaunched"
    else:
        return None
    if match[2] not in steps or any(step not in counts for step in steps):
        return None
    return BudgetStop(stage, kind, aid, {step: counts[step] + 1 for step in steps})


def missing_limits(stop: BudgetStop, limits: dict) -> dict[str, int]:
    return {step: needed for step, needed in stop.required.items()
            if type(limits.get(step)) is not int or limits[step] < needed}


def _validate_counts(orch: Any, pid: str, entry: dict, stop: BudgetStop, record: dict) -> None:
    actual = {step: 0 for step in orch.attempt_limits}
    admissions, counts = entry.get("step_attempt_admissions"), entry.get("step_attempt_counts")
    if not isinstance(admissions, list) or not isinstance(counts, dict) or set(counts) != set(actual):
        raise ValueError("BUDGET_RECOVERY_ADMISSIONS_INVALID")
    seen: set[str] = set()
    matched = None
    for item in admissions:
        if not isinstance(item, dict):
            raise ValueError("BUDGET_RECOVERY_ADMISSIONS_INVALID")
        aid, stage, step = item.get("attempt_id"), item.get("stage"), item.get("step")
        if (not isinstance(aid, str) or not re.fullmatch(re.escape(pid) + r"-[0-9]{8,}", aid)
                or aid in seen or not isinstance(step, str) or step not in actual
                or not isinstance(stage, str) or AGENT_STEPS.get(stage) != step):
            raise ValueError("BUDGET_RECOVERY_ADMISSIONS_INVALID")
        seen.add(aid)
        actual[step] += 1
        if type(item.get("number")) is not int or item["number"] != actual[step]:
            raise ValueError("BUDGET_RECOVERY_ADMISSIONS_INVALID")
        if aid == stop.attempt_id:
            matched = item
    if counts != actual:
        raise ValueError("BUDGET_RECOVERY_ADMISSIONS_INVALID")
    if stop.kind == "correction" and stop.stage == "REVIEW":
        if (matched is None or matched.get("step") != "review"
                or not historical_budget_valid(orch.state, orch.attempt_limits, record.get("attempt_budget"),
                                               "review", matched.get("number"))
                or not config_history.admission_identity_valid(orch.state, record, matched)):
            raise ValueError("BUDGET_RECOVERY_ADMISSIONS_INVALID")
    elif matched is not None:
        raise ValueError("BUDGET_RECOVERY_ADMISSIONS_INVALID")


def _validate(orch: Any, pid: str, stop: BudgetStop, *, saved: dict | None = None) -> tuple[dict, dict, str]:
    from .engine import git, validate_paths
    from . import base_reconciliation
    from .operator_resume import _validate_publication

    pr = selected_pr(orch.config, orch.state, pid)
    if any(c["pr_id"] != pid for c in selection_conflicts(orch.config, orch.state, pid)):
        raise ValueError("BUDGET_RECOVERY_OTHER_PR_ACTIVE")
    entry = orch.entry(pid) if saved is None else saved
    record = entry["execution"]
    if entry["blocked_attempt_limits"] not in historical_limits(orch.state, orch.attempt_limits):
        raise ValueError("BUDGET_RECOVERY_LIMIT_HISTORY_INVALID")
    if publication.read_audit(orch, pid, stop.attempt_id) != record:
        raise ValueError("BUDGET_RECOVERY_AUDIT_MISMATCH")
    results = entry.get("step_results")
    if (not isinstance(results, list) or any(not isinstance(r, dict) for r in results)
            or entry.get("last_step_result") != record["step_result"]
            or [r for r in results if r.get("attempt_id") == stop.attempt_id] != [record["step_result"]]):
        raise ValueError("BUDGET_RECOVERY_RESULT_INVALID")
    _validate_counts(orch, pid, entry, stop, record)
    process = record.get("process")
    if (process is not None and process_status(process) != "EXITED"
            or process is None and record.get("launch_state") != "NOT_STARTED"):
        raise ValueError("BUDGET_RECOVERY_PROCESS_UNPROVEN")
    if stop.stage == "REVIEW" and stop.kind == "correction" and record.get("prompt_provenance_version") != 1:
        raise ValueError("BUDGET_RECOVERY_PROMPT_UNPROVEN")
    if "prompt_input" in record or "prompt_provenance_version" in record:
        if record.get("prompt_provenance_version") != 1:
            raise ValueError("BUDGET_RECOVERY_PROMPT_UNPROVEN")
        validate_prompt_input(orch._input_dir(pid), attempt_id=stop.attempt_id, pr_id=pid,
                              stage=stop.stage, raw=record.get("prompt_input"))
    wt = orch.wt(pid)
    baseline = record.get("baseline")
    if (not isinstance(baseline, dict) or not publication.sha_valid(baseline.get("head"))
            or record.get("worktree") != str(wt) or wt.resolve() != wt or not (wt / ".git").exists()
            or git(wt, "branch", "--show-current") != orch._branch(pid)
            or worktree_snapshot(wt, git) != baseline
            or (stop.stage in ("PLAN", "REVIEW", "WAIT_CI") and baseline.get("dirty") is not False)):
        raise ValueError("BUDGET_RECOVERY_WORKTREE_CHANGED")
    head = baseline["head"]
    validate_paths(base_reconciliation.modified_paths(orch, pid, wt), pr["allowed_paths"])
    # Existing published candidates must still be the same open PR and remote
    # HEAD; unpublished work must not have acquired a remote identity.
    _validate_publication(orch, pid, entry, "REPLAN" if entry.get("published_head") else "PLAN", head)
    if stop.stage != "PLAN":
        orch._active_plan(pid)
    if stop.stage in ("REPLAN", "CODE_FIXUP"):
        revision = entry.get("fixups")
        if type(revision) is not int or revision < 1 or entry.get("active_feedback") != f"feedback-{revision}.json":
            raise ValueError("BUDGET_RECOVERY_FEEDBACK_INVALID")
        orch._load_feedback(pid, revision, role="current_feedback")
    return entry, record, head


def _feedback(orch: Any, pid: str, entry: dict, record: dict, head: str) -> dict | None:
    """Use pinned new feedback; migrate the narrow, provable legacy cases."""
    revision = entry.get("fixups")
    if type(revision) is not int or revision < 0:
        raise ValueError("BUDGET_RECOVERY_FEEDBACK_INVALID")
    revision += 1
    source_stage = record["stage"]
    pending = record.get("pending_replan")
    if pending is not None:
        name = f"feedback-{revision}.json"
        pins = entry.get("handoff_artifacts")
        if (not isinstance(pending, dict) or not isinstance(pins, dict)
                or pending != {"name": name, "pin": pins.get(name), "revision": revision}):
            raise ValueError("BUDGET_RECOVERY_FEEDBACK_INVALID")
        data = orch._load_feedback(pid, revision, role="current_feedback")
        expected_source = {"REVIEW": "codex_review", "VERIFY": "deterministic_checks",
                           "WAIT_CI": "codex_review" if record["step_result"]["verdict"] == "REVIEW_REJECTED"
                           else "hosted_ci"}[source_stage]
        if (data.get("source") != expected_source or data.get("revision") != revision
                or data.get("previous_plan") != entry.get("active_plan", "plan.md")
                or (expected_source in ("codex_review", "hosted_ci") and data.get("reviewed_head") != head)):
            raise ValueError("BUDGET_RECOVERY_FEEDBACK_INVALID")
        if expected_source == "hosted_ci" and data.get("findings") != record.get("hosted_ci_findings"):
            raise ValueError("BUDGET_RECOVERY_FEEDBACK_INVALID")
        if source_stage == "WAIT_CI" and expected_source == "codex_review":
            from .parallel_review import current_decision, _feedback_context
            decision = current_decision(orch, pid, head)
            snapshot = record.get("rejected_ci")
            if (decision is None or decision["verdict"] != "CHANGES_REQUIRED" or not isinstance(snapshot, dict)
                    or data.get("plan_markdown") != decision["plan_markdown"] + "\n"
                    or data.get("findings") != snapshot.get("findings")
                    or data.get("review_findings") != decision.get("findings")
                    or data.get("ci_observation") != _feedback_context(snapshot)):
                raise ValueError("BUDGET_RECOVERY_FEEDBACK_INVALID")
        return data
    if source_stage == "REVIEW":
        # Versions before the parallel join already pinned the review plan
        # before checking correction budgets, but not the summary/feedback.
        # The complete pinned plan, not a possibly overwritten raw phase file,
        # is the authoritative recoverable review evidence.
        from .engine import validate_review
        name = f"review-plan-{revision}.md"
        markdown = orch._read_handoff(pid, name, role="review_plan").decode("utf-8")
        summary = f"Recovered rejected review {record['id']}; use its complete pinned review plan"
        validate_review({"verdict": "CHANGES_REQUIRED", "summary": summary, "plan_markdown": markdown},
                        allow_legacy=True)
        return {"source": "codex_review", "summary": summary, "findings": [], "revision": revision,
                "previous_plan": entry.get("active_plan", "plan.md"), "reviewed_head": head, "review_plan": name}
    if source_stage == "WAIT_CI" and record["step_result"]["verdict"] == "CI_FAILED":
        findings, evidence = record.get("hosted_ci_findings"), record.get("hosted_ci")
        if (not isinstance(findings, list) or not findings or any(not isinstance(f, dict) for f in findings)
                or not any(f.get("classification") == "NEGATIVE" for f in findings)
                or not isinstance(evidence, dict) or evidence.get("attempt_id") != record["id"]
                or evidence.get("head") != head):
            raise ValueError("BUDGET_RECOVERY_FEEDBACK_INVALID")
        return {"source": "hosted_ci", "summary": "Recovered required hosted CI failure", "findings": findings,
                "revision": revision, "previous_plan": entry.get("active_plan", "plan.md"), "reviewed_head": head}
    if source_stage == "VERIFY":
        # Legacy versions did not pin the entire negative local-check handoff.
        # Repeat the deterministic check on the exact unchanged worktree.
        return None
    raise ValueError("BUDGET_RECOVERY_FEEDBACK_UNAVAILABLE")


def admit(orch: Any, pid: str) -> bool:
    """Complete the blocked handoff or restore the never-launched stage."""
    from .engine import utcnow
    entry = orch.entry(pid)
    stop = candidate(pid, entry)
    if stop is None or missing_limits(stop, orch.attempt_limits):
        return False
    entry, record, head = _validate(orch, pid, stop)
    data = _feedback(orch, pid, entry, record, head) if stop.kind == "correction" else None
    if stop.kind == "correction" and data is not None:
        # The old review/check attempt and its terminal journal remain intact.
        # Only the pending feedback and correction-cycle allocation are new.
        from .engine import atomic_json
        from .prompt_artifacts import json_bytes
        revision = data["revision"]
        data.pop("plan_markdown", None)  # expanded in-memory by _load_feedback
        name = f"feedback-{revision}.json"
        orch._persist_handoff(pid, name, json_bytes(data))
        atomic_json(orch.artifact(pid) / "fixup.json", data)
        entry["fixups"] = revision
        entry["active_feedback"] = name
        target = "REPLAN"
    else:
        target = stop.stage
    old_reason = entry["blocked_reason"]
    event = {"at": utcnow(), "attempt_id": stop.attempt_id, "from_stage": stop.stage,
             "target_stage": target, "kind": stop.kind, "reason": old_reason,
             "old_limits": dict(entry["blocked_attempt_limits"]), "new_limits": dict(orch.attempt_limits),
             "counts": dict(entry["blocked_attempt_counts"])}
    events = entry.setdefault("budget_recovery_history", [])
    if not isinstance(events, list):
        raise ValueError("BUDGET_RECOVERY_HISTORY_INVALID")
    events.append(event)
    for key in ("blocked_reason", "blocked_attempt_limits", "blocked_attempt_counts", "stopped_reason"):
        entry.pop(key, None)
    orch.transition(pid, target, "ATTEMPT_BUDGET_RESUMED: " + stop.attempt_id)
    print(f"[{pid}] Increased attempt budgets admitted; continuing {target} without resetting counts.")
    return True


def unlaunched_admitted(entry: dict, record: dict) -> bool:
    """Identify only the just-admitted, never-launched budget denial."""
    events = entry.get("budget_recovery_history")
    history = entry.get("history")
    result = record.get("step_result")
    return bool(isinstance(events, list) and events and isinstance(events[-1], dict)
                and isinstance(history, list) and history and isinstance(history[-1], dict)
                and events[-1].get("kind") == "unlaunched"
                and events[-1].get("attempt_id") == record.get("id")
                and events[-1].get("target_stage") == entry.get("stage") == record.get("stage")
                and history[-1].get("from") == "BLOCKED" and history[-1].get("to") == entry.get("stage")
                and history[-1].get("reason") == "ATTEMPT_BUDGET_RESUMED: " + str(record.get("id"))
                and isinstance(result, dict) and result.get("verdict") == "MAX_ATTEMPTS_REACHED"
                and record.get("launch_state") == "NOT_STARTED" and record.get("process") is None
                and record.get("attempt_budget") is None)


def check_pending_unlaunched(orch: Any, pid: str) -> None:
    """Reprove an admitted pre-launch retry after interruption before launch."""
    entry = orch.entry(pid)
    record = entry.get("execution")
    if not isinstance(record, dict) or not unlaunched_admitted(entry, record):
        return
    event = entry["budget_recovery_history"][-1]
    reason = event.get("reason")
    saved = dict(entry, stage="BLOCKED", blocked_reason=reason, stopped_reason=reason,
                 blocked_attempt_limits=event.get("old_limits"), blocked_attempt_counts=event.get("counts"),
                 history=entry["history"][:-1])
    stop = candidate(pid, saved)
    if stop is None or missing_limits(stop, orch.attempt_limits):
        raise ValueError("BUDGET_RECOVERY_ADMISSION_INVALID")
    _validate(orch, pid, stop, saved=saved)
