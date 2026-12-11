"""Reconcile known terminal coding failures on a subsequent ordinary run.

A new invocation must earn its own report. A failed invocation can authorize
neither VERIFY nor a fresh implementation of an already edited worktree.
"""
from __future__ import annotations

from typing import Any

from . import config_history, protocol_retry, publication
from .coding_reports import report_path
from .operator_resume import _validate_publication
from .recovery import worktree_snapshot

# Old journals record only the leading error code. Match the exact saved
# exception and history too, rather than allowing every PI_INCOMPLETE cause.
_STOPS = {
    "PiCompletionError: PI_INCOMPLETE: RETRY_OR_RUN_PENDING": ("pi", "PI_INCOMPLETE"),
    "PiCompletionError: PI_INCOMPLETE: RETRY_FAILED": ("pi", "PI_INCOMPLETE"),
    "PiCompletionError: PI_INCOMPLETE: ASSISTANT_NOT_SUCCESSFUL": ("pi", "PI_INCOMPLETE"),
    "PiAdapterError: CODING_REPORT_EMPTY": ("pi", "CODING_REPORT_EMPTY"),
    "CodexCodingError: CODEX_CODING_REPORT_MISSING": ("codex", "CODEX_CODING_REPORT_MISSING"),
}


def candidate(entry: dict) -> bool:
    """Offline hint only. A pending transition still requires live admission."""
    record = entry.get("execution")
    pending = entry.get("pending_coding_recovery")
    reason = pending.get("reason") if isinstance(pending, dict) else entry.get("stopped_reason")
    return (isinstance(record, dict) and record.get("status") == "FAILED"
            and record.get("stage") in ("CODE", "CODE_FIXUP")
            and not entry.get("superseded_by") and record.get("recovery") is None
            and (entry.get("stage") == "STOPPED" or isinstance(pending, dict))
            and isinstance(reason, str) and reason in _STOPS
            and record.get("reason_code") == _STOPS[reason][1]
            and (reason != "PiCompletionError: PI_INCOMPLETE: ASSISTANT_NOT_SUCCESSFUL"
                 or isinstance(record.get("provider_failure"), dict)
                 and record["provider_failure"].get("stop_reason") == reason
                 and record["provider_failure"].get("code") in (
                     "PROVIDER_UNAVAILABLE", "PROVIDER_RATE_LIMITED", "PROVIDER_TIMEOUT", "PROVIDER_CONNECTION_FAILED",
                 )))


def _check_inputs(orch: Any, pid: str, entry: dict, manifest: dict, revision: int, adapter: str) -> None:
    from .engine import validate_plan

    record = entry["execution"]
    aid = record["id"]
    phase = "fixup" if record["stage"] == "CODE_FIXUP" else "code"
    identity = config_history.historical_agent(orch.state, record, "code")
    if (identity.get("adapter") != adapter or manifest.get("adapter") != identity
            or manifest.get("phase") != phase or manifest.get("worktree_baseline") != record.get("baseline")
            or revision < 0 or (revision == 0) != (phase == "code")):
        raise ValueError("CODING_RECOVERY_MANIFEST_MISMATCH")

    sources: list[dict] = []
    name, plan = orch._active_plan(pid, sources)
    if name != (f"plan-fixup-{revision}.md" if revision else "plan.md"):
        raise ValueError("CODING_RECOVERY_PLAN_MISMATCH")
    validate_plan({"status": "READY", "plan_markdown": plan})
    if revision:
        feedback = orch._load_feedback(pid, revision, role="current_feedback", sources=sources)
        expected = "plan.md" if revision == 1 else f"plan-fixup-{revision - 1}.md"
        if feedback.get("revision") != revision or feedback.get("previous_plan") != expected:
            raise ValueError("CODING_RECOVERY_FEEDBACK_MISMATCH")
    # Review plans are referenced indirectly by the feedback. Only the plan
    # and current feedback themselves are direct coding prompt inputs.
    direct = [s for s in sources if s["role"] in ("active_plan", "current_feedback")]
    recorded = manifest.get("sources")
    if (not isinstance(recorded, list) or any(not isinstance(s, dict) for s in recorded)
            or [s for s in recorded if s.get("role") in ("active_plan", "current_feedback")] != direct):
        raise ValueError("CODING_RECOVERY_HANDOFF_MISMATCH")

    results = entry.get("coding_results", [])
    artifacts = orch.artifact(pid)
    report = report_path(artifacts, phase=phase, fixup_number=revision, attempt_id=aid)
    result = artifacts / f"{phase}-{revision}-{aid}.result.json"
    if (record.get("result") is not None or entry.get("latest_coding_attempt") == aid
            or not isinstance(results, list)
            or any(not isinstance(r, dict) or r.get("attempt_id") == aid for r in results)
            or any(path.exists() or path.is_symlink() for path in (report, result))):
        raise ValueError("CODING_RECOVERY_RESULT_CONFLICT")


def _worktree(orch: Any, pr: dict, entry: dict) -> dict:
    from .engine import git, modified_paths, validate_paths

    pid = pr["id"]
    record = entry["execution"]
    wt, baseline = orch.wt(pid), record.get("baseline")
    if (not isinstance(baseline, dict) or not publication.sha_valid(baseline.get("head"))
            or type(baseline.get("dirty")) is not bool or type(baseline.get("path_count")) is not int
            or baseline["path_count"] < 0 or not isinstance(baseline.get("fingerprint"), str)
            or len(baseline["fingerprint"]) != 64
            or record.get("worktree") != str(wt) or wt.resolve() != wt or not (wt / ".git").exists()
            or git(wt, "branch", "--show-current") != orch._branch(pid)
            or git(wt, "ls-files", "--unmerged")):
        raise ValueError("CODING_RECOVERY_WORKTREE_INVALID")
    current = worktree_snapshot(wt, git)
    if current["head"] != baseline["head"]:
        raise ValueError("CODING_RECOVERY_HEAD_CHANGED")
    paths = modified_paths(wt, orch.config["base_branch"])
    # A staged rename can otherwise conceal a deletion outside Allowed Paths.
    paths.update(filter(None, git(wt, "diff", "--cached", "--no-renames", "--name-only", "-z").split("\0")))
    validate_paths(paths, pr["allowed_paths"])
    _validate_publication(orch, pid, entry, "REPLAN" if record["stage"] == "CODE_FIXUP" else "PLAN",
                          current["head"])
    return current


def admit(orch: Any, pr: dict) -> None:
    """Under the runner lock, retain the old journal and admit exactly one continuation."""
    pid = pr["id"]
    entry = orch.entry(pid)
    if not candidate(entry):
        raise ValueError("CODING_RECOVERY_STOP_INVALID")
    record = entry["execution"]
    aid, stage = record["id"], record["stage"]
    manifest = protocol_retry.validate_failed_invocation(orch, pid, "code")
    pending = entry.get("pending_coding_recovery")
    history = entry["history"]
    resumed = pending is not None
    if (type(entry.get("fixups")) is not int or len(history) < (2 if resumed else 1)
            or resumed and not isinstance(pending, dict)):
        raise ValueError("CODING_RECOVERY_HISTORY_INVALID")
    stop = history[-2] if resumed else history[-1]
    reason = pending["reason"] if resumed else entry["stopped_reason"]
    if stop.get("from") != stage or stop.get("to") != "STOPPED" or stop.get("reason") != reason:
        raise ValueError("CODING_RECOVERY_STOP_INVALID")
    # A saved partial-work transition has already allocated one revision.
    revision = entry["fixups"]
    if resumed and entry["stage"] == "REPLAN":
        revision -= 1
    _check_inputs(orch, pid, entry, manifest, revision, _STOPS[reason][0])
    current = _worktree(orch, pr, entry)
    changed = current != record["baseline"]
    target = "REPLAN" if changed else stage
    if changed:
        orch._check_attempt_budget(pid, "plan")
    orch._check_attempt_budget(pid, "review")
    admission = {"attempt_id": aid, "reason": reason, "snapshot": current, "target": target}
    if resumed:
        if (pending != admission or entry["stage"] != target or history[-1].get("from") != "STOPPED"
                or history[-1].get("to") != target):
            raise ValueError("CODING_RECOVERY_ADMISSION_CHANGED")
        if changed:
            feedback = orch._load_feedback(pid, revision + 1, role="current_feedback")
            if (feedback.get("source") != "interrupted_coding" or feedback.get("previous_plan") != entry["active_plan"]
                    or feedback.get("revision") != revision + 1 or feedback.get("summary") != _summary(record)):
                raise ValueError("CODING_RECOVERY_REPLAN_CHANGED")
    if entry["fixups"] and entry.get("active_feedback") != f"feedback-{entry['fixups']}.json":
        raise ValueError("CODING_RECOVERY_FEEDBACK_MISMATCH")
    if not resumed:
        # transition / _start_replan saves this receipt and stage together.
        entry["pending_coding_recovery"] = admission
        entry.pop("stopped_reason")
        if changed:
            orch._start_replan(pid, source="interrupted_coding", summary=_summary(record), findings=[{
                "id": "RECOVERY-001", "severity": "high", "file": "<worktree>",
                "description": "The coding attempt changed the worktree without a valid final report.",
                "required_fix": "Inspect and preserve applicable edits. Reconcile the previous plan and feedback, "
                                "complete remaining work, run all mandatory checks and return a nonempty final report.",
            }])
        else:
            orch.transition(pid, stage, f"CODING_RETRY: {aid}")
        orch.logs.emit("CODING_RECOVERY", pr_id=pid, step="code", state=target,
                       disposition="STARTED", error_code=record["reason_code"])
        print(f"[{pid}] Preserved failed attempt {aid}. Continuing with {target}.")
    orch._failed_attempt_retries[pid] = aid


def _summary(record: dict) -> str:
    return f"Interrupted {record['stage']} attempt {record['id']} ({record['reason_code']}). Partial edits preserved."
