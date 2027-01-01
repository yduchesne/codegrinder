"""Reconcile known terminal coding failures on a subsequent ordinary run.

A new invocation must earn its own report. A failed invocation can authorize
neither VERIFY nor a fresh implementation of an already edited worktree.
"""
from __future__ import annotations

from typing import Any

from . import config_history, protocol_retry, publication
from .provider_backoff import CREDIT_EXHAUSTED
from .prompt_artifacts import fingerprint, read_snapshot
from .coding_reports import report_path
from .operator_resume import _validate_publication, validate_prompt
from .recovery import worktree_snapshot

# Old journals record only the leading error code. Match the exact saved
# exception and history too, rather than allowing every PI_INCOMPLETE cause.
_STOPS = {
    "StepExecutionError: CODING_HOST_SETUP_FAILED": ("development", "CODING_HOST_SETUP_FAILED"),
    "PiCompletionError: PI_INCOMPLETE: RETRY_OR_RUN_PENDING": ("pi", "PI_INCOMPLETE"),
    "PiCompletionError: PI_INCOMPLETE: RETRY_FAILED": ("pi", "PI_INCOMPLETE"),
    "PiCompletionError: PI_INCOMPLETE: ASSISTANT_NOT_SUCCESSFUL": ("pi", "PI_INCOMPLETE"),
    "PiCompletionError: PROVIDER_CREDIT_EXHAUSTED: ASSISTANT_NOT_SUCCESSFUL": ("pi", CREDIT_EXHAUSTED),
    "PiCompletionError: PROVIDER_CREDIT_EXHAUSTED: RETRY_FAILED": ("pi", CREDIT_EXHAUSTED),
    "PiAdapterError: CODING_REPORT_EMPTY": ("pi", "CODING_REPORT_EMPTY"),
    "CodexCodingError: CODEX_CODING_REPORT_MISSING": ("codex", "CODEX_CODING_REPORT_MISSING"),
    "PiAdapterError: PI_TIMEOUT": ("pi", "PI_TIMEOUT"),
    "CodexCodingError: CODEX_CODING_TIMEOUT": ("codex", "CODEX_CODING_TIMEOUT"),
}


# Terminal turn failures are unclassified: they can include a provider policy
# rejection. They must NEVER enter ordinary retry/backoff or trigger failover.
# Only a new, operator-directed corrective planning handoff is supported.
_OPERATOR_STOPS = {
    "StepExecutionError: CODING_HOST_CHECK_STOPPED": ("development", "CODING_HOST_CHECK_STOPPED"),
    "CodexCodingError: CODEX_CODING_TURN_FAILED": ("codex", "CODEX_CODING_TURN_FAILED"),
}


_ASSISTANT_FAILURE = "PiCompletionError: PI_INCOMPLETE: ASSISTANT_NOT_SUCCESSFUL"


def _candidate(entry: dict, stops: dict, *, legacy_credit: bool = False) -> bool:
    record = entry.get("execution")
    pending = entry.get("pending_coding_recovery")
    reason = pending.get("reason") if isinstance(pending, dict) else entry.get("stopped_reason")
    return (isinstance(record, dict) and record.get("status") == "FAILED"
            and record.get("stage") in ("CODE", "CODE_FIXUP")
            and not entry.get("superseded_by") and record.get("recovery") is None
            and (entry.get("stage") == "STOPPED" or isinstance(pending, dict))
            and isinstance(reason, str) and reason in stops
            and record.get("reason_code") == stops[reason][1]
            # An orchestrator deadline is distinct from a provider outage or
            # terminal policy rejection. Do not reinterpret contradictory evidence.
            and (record.get("reason_code") not in ("PI_TIMEOUT", "CODEX_CODING_TIMEOUT")
                 or record.get("provider_failure") is None)
            and (record["reason_code"] != CREDIT_EXHAUSTED
                 or isinstance(record.get("provider_failure"), dict)
                 and record["provider_failure"].get("code") == CREDIT_EXHAUSTED
                 and record["provider_failure"].get("stop_reason") == reason)
            and (reason != _ASSISTANT_FAILURE
                 or legacy_credit and record.get("provider_failure") is None
                 or isinstance(record.get("provider_failure"), dict)
                 and record["provider_failure"].get("stop_reason") == reason
                 and record["provider_failure"].get("code") in (
                     "PROVIDER_UNAVAILABLE", "PROVIDER_RATE_LIMITED", "PROVIDER_TIMEOUT", "PROVIDER_CONNECTION_FAILED",
                     CREDIT_EXHAUSTED,
                 )))


def legacy_credit_candidate(entry: dict) -> bool:
    """Shape only: an older terminal failure needs private transcript proof."""
    record = entry.get("execution")
    return (isinstance(record, dict) and record.get("provider_failure") is None
            and _candidate(entry, {_ASSISTANT_FAILURE: _STOPS[_ASSISTANT_FAILURE]}, legacy_credit=True))


def credit_failure(entry: dict) -> bool:
    record = entry.get("execution")
    info = record.get("provider_failure") if isinstance(record, dict) else None
    return isinstance(info, dict) and info.get("code") == CREDIT_EXHAUSTED


def _credit_proof(orch: Any, pid: str, entry: dict, revision: int, reason: str) -> dict:
    """Reparse the exact attempt's root Pi events; never trust prose or a status alone."""
    from .adapters.pi import credit_failure_from_transcript

    record = entry["execution"]
    identity = config_history.historical_agent(orch.state, record, "code")
    info = record.get("provider_failure")
    if (identity.get("adapter") != "pi"
            or info is not None and info != {
                "code": CREDIT_EXHAUSTED, "identity": identity, "stop_reason": reason}):
        raise ValueError("CODING_CREDIT_IDENTITY_MISMATCH")
    phase = "fixup" if record["stage"] == "CODE_FIXUP" else "code"
    path = orch.artifact(pid) / f"{phase}-{revision}-{record['id']}.stdout"
    if path.resolve() != path:
        raise ValueError("CODING_CREDIT_TRANSCRIPT_INVALID")
    data = read_snapshot(path, limit=128 * 1024 * 1024)
    subtype = credit_failure_from_transcript(data, provider=identity["provider"], model=identity["model"])
    if (subtype is not None and (reason == f"PiCompletionError: {CREDIT_EXHAUSTED}: {subtype}"
                                or reason == _ASSISTANT_FAILURE and subtype == "ASSISTANT_NOT_SUCCESSFUL")):
        return {"code": CREDIT_EXHAUSTED, "transcript": fingerprint(data)}
    raise ValueError("CODING_CREDIT_EXHAUSTION_NOT_PROVEN")


def operator_candidate(entry: dict) -> bool:
    """An explicit correction is required; a normal run cannot admit this stop."""
    return (entry.get("stage") == "STOPPED"
            and "pending_coding_recovery" not in entry
            and _candidate(entry, _OPERATOR_STOPS))


def candidate(entry: dict) -> bool:
    """Offline hint only. A pending transition still requires live admission."""
    pending = entry.get("pending_coding_recovery")
    return (_candidate(entry, _STOPS)
            or isinstance(pending, dict) and "operator_correction" in pending
            and _candidate(entry, _OPERATOR_STOPS))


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
    from .engine import git, validate_paths
    from . import base_reconciliation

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
    paths = base_reconciliation.modified_paths(orch, pid, wt)
    # A staged rename can otherwise conceal a deletion outside Allowed Paths.
    if base_reconciliation.KEY not in entry:
        paths.update(filter(None, git(wt, "diff", "--cached", "--no-renames", "--name-only", "-z").split("\0")))
    validate_paths(paths, pr["allowed_paths"])
    _validate_publication(orch, pid, entry, "REPLAN" if record["stage"] == "CODE_FIXUP" else "PLAN",
                          current["head"])
    return current


def admit(orch: Any, pr: dict, *, correction: bytes | None = None,
          on_admit: Any = None, proof_only: bool = False) -> None:
    """Under the runner lock, retain the old journal and admit exactly one continuation."""
    pid = pr["id"]
    entry = orch.entry(pid)
    explicit = operator_candidate(entry)
    if explicit and correction is None:
        raise ValueError("RESUME_CODING_CORRECTION_REQUIRED: inspect the failure and supply revised instructions")
    if not (candidate(entry) or explicit or legacy_credit_candidate(entry)):
        raise ValueError("CODING_RECOVERY_STOP_INVALID")
    if correction is not None and not explicit:
        raise ValueError("RESUME_CODING_CORRECTION_UNEXPECTED")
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
    operator = reason in _OPERATOR_STOPS
    stops = _OPERATOR_STOPS if operator else _STOPS
    correction_text = ""
    if operator:
        if resumed:
            value = pending.get("operator_correction")
            if not isinstance(value, str):
                raise ValueError("CODING_RECOVERY_CORRECTION_INVALID")
            correction = value.encode("utf-8")
        if correction is None:
            raise ValueError("CODING_RECOVERY_CORRECTION_INVALID")
        correction_text = validate_prompt(correction).decode("utf-8")
    adapter = stops[reason][0]
    if record.get("development_policy") is not None or adapter == "development":
        from .coding_host_checks import validate_recovery
        validate_recovery(orch.artifact(pid), record, record)
        if adapter == "development":
            if record["reason_code"] == "CODING_HOST_SETUP_FAILED" and (
                    record.get("development_checks") != [] or record.get("development_vm") is not None
                    or record.get("development_image") is not None
                    or not isinstance(record.get("development_policy"), dict)
                    or record["development_policy"].get("managed") is not True):
                raise ValueError("HOST_CHECK_SETUP_RECOVERY_UNPROVEN")
            adapter = manifest["adapter"]["adapter"]
            if (adapter not in ("pi", "codex") or not record.get("development_stop")
                    or not record.get("development_policy")):
                raise ValueError("HOST_CHECK_RECOVERY_UNPROVEN")
    _check_inputs(orch, pid, entry, manifest, revision, adapter)
    credit = None
    if credit_failure(entry) or legacy_credit_candidate(entry):
        credit = _credit_proof(orch, pid, entry, revision, reason)
    current = _worktree(orch, pr, entry)
    changed = current != record["baseline"]
    replan = changed or operator
    target = "REPLAN" if replan else stage
    if replan:
        orch._check_attempt_budget(pid, "plan")
    orch._check_attempt_budget(pid, "review")
    admission = {"attempt_id": aid, "reason": reason, "snapshot": current, "target": target}
    if credit is not None:
        admission["credit_exhaustion"] = credit
    source = "interrupted_coding"
    summary = _summary(record)
    findings = _findings()
    if operator:
        admission["operator_correction"] = correction_text
        source = "operator_coding_recovery"
        summary = f"Terminal {stage} failure in {aid}; operator requests a corrected plan."
        findings = [{
            "id": "RECOVERY-002", "severity": "high", "file": "<worktree>",
            "description": "The prior coding turn terminated without a valid report.",
            "required_fix": (
                "Review the operator's correction as a proposal, preserve applicable in-scope edits, "
                "and independently validate a revised legitimate scope against the roadmap and provider "
                "restrictions. Never retry rejected work unchanged or route around a provider restriction. "
                "Return BLOCKED if the failure cannot be resolved within those boundaries. "
                "Operator correction:\n" + correction_text
            ),
        }]
    if resumed:
        if (pending != admission or entry["stage"] != target or history[-1].get("from") != "STOPPED"
                or history[-1].get("to") != target):
            raise ValueError("CODING_RECOVERY_ADMISSION_CHANGED")
        if replan:
            feedback = orch._load_feedback(pid, revision + 1, role="current_feedback")
            if (feedback.get("source") != source or feedback.get("previous_plan") != entry["active_plan"]
                    or feedback.get("revision") != revision + 1 or feedback.get("summary") != summary
                    or feedback.get("findings") != findings):
                raise ValueError("CODING_RECOVERY_REPLAN_CHANGED")
    if entry["fixups"] and entry.get("active_feedback") != f"feedback-{entry['fixups']}.json":
        raise ValueError("CODING_RECOVERY_FEEDBACK_MISMATCH")
    if proof_only:
        return
    if not resumed:
        if on_admit is not None:
            on_admit(record)
        # transition / _start_replan saves this receipt and stage together.
        entry["pending_coding_recovery"] = admission
        entry.pop("stopped_reason")
        if replan:
            orch._start_replan(pid, source=source, summary=summary, findings=findings)
        else:
            orch.transition(pid, stage, f"CODING_RETRY: {aid}")
        orch.logs.emit("CODING_RECOVERY", pr_id=pid, step="code", state=target,
                       disposition="STARTED", error_code=record["reason_code"])
        print(f"[{pid}] Preserved failed attempt {aid}. Continuing with {target}.")
    orch._failed_attempt_retries[pid] = aid


def _findings() -> list[dict]:
    return [{
        "id": "RECOVERY-001", "severity": "high", "file": "<worktree>",
        "description": "The coding attempt changed the worktree without a valid final report.",
        "required_fix": "Inspect and preserve applicable edits. Reconcile the previous plan and feedback, "
                        "complete remaining work, run all mandatory checks and return a nonempty final report.",
    }]


def _summary(record: dict) -> str:
    return f"Interrupted {record['stage']} attempt {record['id']} ({record['reason_code']}). Partial edits preserved."
