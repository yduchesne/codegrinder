"""Operator-authorized continuation of a completed, blocked planning attempt.

This is not forced selection or crash recovery. Roadmap amendments require
separate compatibility proof and are committed with this admission.
The caller holds the workflow lock. Preserve the prior attempt and
validate its durable evidence before restoring its planning stage.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Callable, TypeGuard

from . import publication, config_history
from .config_identity import historical_budget_valid
from .prompt_artifacts import (
    fingerprint, read_pinned, read_snapshot, source_entry, utf8,
    valid_fingerprint, validate_prompt_input, write_once,
)
from .recovery import process_status, worktree_snapshot
from .selection_override import selected_pr, selection_conflicts
from .step_results import StepResult

MAX_RESUME_PROMPT_BYTES = 256 * 1024


class ResumeError(ValueError):
    """An operator continuation is not admissible."""


def prompt_bytes(*, prompt: str | None = None, prompt_file: Path | None = None) -> bytes:
    if (prompt is None) == (prompt_file is None):
        raise ResumeError("RESUME_PROMPT_REQUIRED: supply exactly one of --prompt or --prompt-file")
    if prompt_file is not None:
        data = read_snapshot(prompt_file.expanduser().absolute(), limit=MAX_RESUME_PROMPT_BYTES)
    else:
        try:
            assert prompt is not None
            data = prompt.encode("utf-8")
        except UnicodeError as exc:
            raise ResumeError("RESUME_PROMPT_ENCODING_INVALID") from exc
    return validate_prompt(data)


def validate_prompt(data: bytes) -> bytes:
    if not isinstance(data, bytes) or not 0 < len(data) <= MAX_RESUME_PROMPT_BYTES:
        raise ResumeError("RESUME_PROMPT_SIZE_INVALID")
    text = utf8(data)
    if not text.strip() or "\0" in text:
        raise ResumeError("RESUME_PROMPT_EMPTY_OR_INVALID")
    return data


def _attempt_id(pid: str, value: object) -> TypeGuard[str]:
    return isinstance(value, str) and re.fullmatch(re.escape(pid) + r"-[0-9]{8,}", value) is not None


def _blocked_planning(record: object) -> TypeGuard[dict]:
    if not isinstance(record, dict):
        return False
    result = record.get("step_result")
    return (
        record.get("stage") in ("PLAN", "REPLAN")
        and record.get("status") == "SUCCEEDED"
        and isinstance(result, dict)
        and result.get("functional_outcome") == "BLOCKED"
        and result.get("verdict") == "BLOCKED"
        and result.get("execution_status") == "SUCCEEDED"
    )


def _deferred_blocker(entry: dict) -> bool:
    record = entry.get("execution")
    context = entry.get("active_blocker")
    result = record.get("step_result") if isinstance(record, dict) else None
    return (
        isinstance(context, dict) and isinstance(record, dict)
        and record.get("stage") == "BLOCKER" and record.get("status") == "SUCCEEDED"
        and isinstance(result, dict) and result.get("execution_status") == "SUCCEEDED"
        and result.get("functional_outcome") == "BLOCKED" and result.get("verdict") == "OPERATOR_REQUIRED"
    )


def planning_resume_candidate(entry: dict) -> bool:
    """Offline hint only; live admission requires all the checks below."""
    reason = entry.get("stopped_reason")
    return (
        entry.get("stage") == "STOPPED"
        and isinstance(reason, str)
        and reason.startswith("PLANNING_BLOCKED:")
        and (_blocked_planning(entry.get("execution")) or _deferred_blocker(entry))
    )


def _events(orch: Any, pid: str, entry: dict) -> list[dict]:
    events = entry.get("resume_prompts", [])
    if not isinstance(events, list):
        raise ResumeError("RESUME_HISTORY_INVALID")
    if not events:
        return events
    history = entry.get("history")
    results = entry.get("step_results")
    if (not isinstance(history, list) or not isinstance(results, list)
            or any(not isinstance(item, dict) for item in history + results)):
        raise ResumeError("RESUME_HISTORY_INVALID")
    previous = 0
    for event in events:
        if not isinstance(event, dict) or set(event) != {"attempt_id", "stage", "pin"}:
            raise ResumeError("RESUME_HISTORY_INVALID")
        aid = event["attempt_id"]
        if (not _attempt_id(pid, aid) or event["stage"] not in ("PLAN", "REPLAN")
                or not valid_fingerprint(event["pin"])):
            raise ResumeError("RESUME_HISTORY_INVALID")
        number = int(aid.rsplit("-", 1)[1])
        if number <= previous:
            raise ResumeError("RESUME_HISTORY_INVALID")
        previous = number
        _historical_blocker(history, aid, event["stage"])
        matched = [item for item in results if item.get("attempt_id") == aid]
        if (len(matched) != 1 or matched[0].get("stage") != event["stage"]
                or matched[0].get("step") != "plan" or matched[0].get("execution_status") != "SUCCEEDED"
                or matched[0].get("functional_outcome") != "BLOCKED" or matched[0].get("verdict") != "BLOCKED"):
            raise ResumeError("RESUME_HISTORY_INVALID")
        validate_prompt(read_pinned(_prompt_path(orch, pid, aid), event["pin"]))
    return events


def _prompt_path(orch: Any, pid: str, aid: str) -> Path:
    if not _attempt_id(pid, aid):
        raise ResumeError("RESUME_ATTEMPT_INVALID")
    path = orch.artifact(pid) / "resume-prompts" / (aid + ".txt")
    if path.resolve() != path:
        raise ResumeError("RESUME_PROMPT_PATH_INVALID")
    return path


def _transition_reason(aid: str) -> str:
    return f"OPERATOR_RESUME: {aid}"


def _matching_stop(stop: dict, aid: str, stage: str) -> bool:
    return stop.get("to") == "STOPPED" and (
        stop.get("from") == stage or (
            stop.get("from") == "BLOCKER"
            and stop.get("source_attempt_id") == aid
            and stop.get("source_stage") == stage
        )
    )


def _historical_blocker(history: list[dict], aid: str, stage: str) -> str:
    matches = [i for i, item in enumerate(history) if item.get("reason") == _transition_reason(aid)]
    if len(matches) != 1 or matches[0] == 0:
        raise ResumeError("RESUME_HISTORY_INVALID")
    index = matches[0]
    event, stop = history[index], history[index - 1]
    reason = stop.get("reason")
    if (event.get("from") != "STOPPED" or event.get("to") != stage
            or not _matching_stop(stop, aid, stage)
            or not isinstance(reason, str) or not reason.startswith("PLANNING_BLOCKED:")):
        raise ResumeError("RESUME_HISTORY_INVALID")
    return reason


def _stop_event(entry: dict, stage: str, aid: str, *, pending: bool) -> dict:
    history = entry.get("history")
    if not isinstance(history, list) or not history or any(not isinstance(e, dict) for e in history):
        raise ResumeError("RESUME_STOP_UNPROVEN")
    if pending:
        last = history[-1]
        if (len(history) < 2 or last.get("from") != "STOPPED" or last.get("to") != stage
                or last.get("reason") != _transition_reason(aid)):
            raise ResumeError("RESUME_STOP_UNPROVEN")
        stop = history[-2]
    else:
        stop = history[-1]
    reason = stop.get("reason")
    if (not _matching_stop(stop, aid, stage)
            or not isinstance(reason, str) or not reason.startswith("PLANNING_BLOCKED:")
            or (not pending and reason != entry.get("stopped_reason"))):
        raise ResumeError("RESUME_STOP_UNPROVEN")
    return stop


def _validate_admissions(orch: Any, pid: str, entry: dict, record: dict, *, blocker_suffix: bool = False,
                         source_step: str = "plan", require_remaining: bool = True) -> None:
    steps = {"PLAN": "plan", "REPLAN": "plan", "CODE": "code", "CODE_FIXUP": "code",
             "REVIEW": "review", "BLOCKER": "blocker"}
    counts = entry.get("step_attempt_counts")
    admissions = entry.get("step_attempt_admissions")
    if not isinstance(counts, dict) or not isinstance(admissions, list):
        raise ResumeError("RESUME_ADMISSIONS_INVALID")
    actual = {step: 0 for step in orch.attempt_limits}
    seen: set[str] = set()
    matched = None
    for item in admissions:
        if not isinstance(item, dict):
            raise ResumeError("RESUME_ADMISSIONS_INVALID")
        aid, stage, step = item.get("attempt_id"), item.get("stage"), item.get("step")
        if (not isinstance(aid, str) or not _attempt_id(pid, aid) or aid in seen or not isinstance(stage, str)
                or not isinstance(step, str) or step not in actual or steps.get(stage) != step):
            raise ResumeError("RESUME_ADMISSIONS_INVALID")
        if matched is not None and (not blocker_suffix or step != "blocker"):
            raise ResumeError("RESUME_ADMISSIONS_INVALID")
        seen.add(aid)
        actual[step] += 1
        if type(item.get("number")) is not int or item["number"] != actual[step]:
            raise ResumeError("RESUME_ADMISSIONS_INVALID")
        if aid == record["id"]:
            matched = item
    if (set(counts) != set(actual) or any(type(n) is not int for n in counts.values())
            or counts != actual or matched is None
            or matched["stage"] != record["stage"] or matched["step"] != source_step
            or not historical_budget_valid(orch.state, orch.attempt_limits, record.get("attempt_budget"),
                                           source_step, matched["number"])):
        raise ResumeError("RESUME_ADMISSIONS_INVALID")
    if not config_history.admission_identity_valid(orch.state, record, matched):
        raise ResumeError("RESUME_ROUTING_EVIDENCE_INVALID")
    if require_remaining:
        for step in ("plan", "code", "review"):
            orch._check_attempt_budget(pid, step)


def _validate_publication(orch: Any, pid: str, entry: dict, stage: str, head: str) -> None:
    from .engine import git, run

    wt = orch.wt(pid)
    branch, base = orch._branch(pid), orch.config["base_branch"]
    remote = publication.remote_head(wt, branch, git)
    repository = publication.origin_repository(wt, git)
    info = publication.lookup_pr(wt, branch, repository, run)
    number, url, published = entry.get("pr_number"), entry.get("pr_url"), entry.get("published_head")
    if entry.get("accepted_head") is not None or entry.get("merge_requested"):
        raise ResumeError("RESUME_ALREADY_ACCEPTED")
    if number is None and url is None and published is None:
        if remote is not None or info is not None:
            raise ResumeError("RESUME_UNRECORDED_PUBLICATION")
        return
    if (stage != "REPLAN" or not publication.sha_valid(published) or published != head
            or remote != head or info is None or type(number) is not int or number < 1
            or not isinstance(url, str)):
        raise ResumeError("RESUME_PUBLICATION_MISMATCH")
    publication.check_identity(info, sha=head, branch=branch, base=base, number=number, url=url)
    if info["headRefOid"] != head:
        raise ResumeError("RESUME_PUBLICATION_MISMATCH")


def validate_blocked_source(orch: Any, pid: str, record: dict, *, blocker_suffix: bool = False,
                            prepared: dict | None = None) -> str:
    """Shared live admission for operator and automated planning continuation.

    The source remains the immutable planning attempt, not the handler's
    verdict. Later admissions may only be blocker attempts for this source.
    """
    from .engine import git, validate_paths
    from . import base_reconciliation

    pr = selected_pr(orch.config, orch.state, pid)
    if any(item["pr_id"] != pid for item in selection_conflicts(orch.config, orch.state, pid)):
        raise ResumeError("RESUME_OTHER_PR_ACTIVE")
    entry = orch.state["prs"].get(pid)
    if not isinstance(entry, dict) or entry.get("superseded_by"):
        raise ResumeError("RESUME_NOT_ELIGIBLE")
    if not _blocked_planning(record):
        raise ResumeError("RESUME_NOT_BLOCKED_PLANNING")
    stage, aid = record["stage"], record.get("id")
    counter = entry.get("attempt_counter")
    if (type(counter) is not int or counter < 1 or not isinstance(aid, str) or not _attempt_id(pid, aid)
            or int(aid.rsplit("-", 1)[1]) > counter
            or (not blocker_suffix and aid != f"{pid}-{counter:08d}")
            or record.get("pr_id") != pid or record.get("stage_after") != stage
            or not record.get("finished_at") or record.get("recovery") is not None):
        raise ResumeError("RESUME_ATTEMPT_INVALID")
    if record.get("launch_state") != "LAUNCHED" or process_status(record.get("process")) != "EXITED":
        raise ResumeError("RESUME_PROCESS_NOT_CONFIRMED_EXITED")
    if publication.read_audit(orch, pid, aid) != record:
        raise ResumeError("RESUME_AUDIT_MISMATCH")
    try:
        result = StepResult(**record["step_result"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ResumeError("RESUME_RESULT_INVALID") from exc
    results = entry.get("step_results")
    if (result.stage != stage or result.step != "plan" or result.attempt_id != aid
            or (not blocker_suffix and entry.get("last_step_result") != record["step_result"])
            or not isinstance(results, list) or any(not isinstance(item, dict) for item in results)
            or [item for item in results if item.get("attempt_id") == aid] != [record["step_result"]]):
        raise ResumeError("RESUME_RESULT_INVALID")
    _validate_admissions(orch, pid, entry, record, blocker_suffix=blocker_suffix)
    if record.get("prompt_provenance_version") != 1:
        raise ResumeError("RESUME_PROMPT_EVIDENCE_MISSING")
    validate_prompt_input(orch._input_dir(pid), attempt_id=aid, pr_id=pid,
                          stage=stage, raw=record.get("prompt_input"))
    from .roadmap_decomposition import snapshot_matches

    wt = orch.wt(pid)
    baseline = record.get("baseline")
    if (not isinstance(baseline, dict) or record.get("worktree") != str(wt)
            or wt.resolve() != wt or not (wt / ".git").exists()
            or git(wt, "branch", "--show-current") != orch._branch(pid)
            or not publication.sha_valid(baseline.get("head"))
            or (stage == "PLAN" and baseline.get("dirty") is not False)):
        raise ResumeError("RESUME_WORKTREE_CHANGED")
    if prepared is None:
        if not snapshot_matches(orch, pid, record, worktree_snapshot(wt, git)):
            raise ResumeError("RESUME_WORKTREE_CHANGED")
        validate_paths(base_reconciliation.modified_paths(orch, pid, wt), pr["allowed_paths"])
    else:
        # Only recovery of an admitted base reconciliation may have staged
        # a different tree. Bind each permissible state to the original proof.
        base_reconciliation.check_retained_worktree(wt, record, prepared, pr)
    if stage == "PLAN":
        if entry.get("fixups") != 0 or entry.get("active_plan") or entry.get("active_feedback"):
            raise ResumeError("RESUME_PLAN_STATE_INVALID")
    else:
        revision = entry.get("fixups")
        if type(revision) is not int or revision < 1 or entry.get("active_feedback") != f"feedback-{revision}.json":
            raise ResumeError("RESUME_FEEDBACK_INVALID")
        previous_name, _ = orch._active_plan(pid)
        feedback = orch._load_feedback(pid, revision, role="current_feedback")
        if (feedback.get("previous_plan") != previous_name
                or (feedback.get("source") in ("codex_review", "hosted_ci")
                    and (baseline.get("dirty") is not False or feedback.get("reviewed_head") != baseline["head"]))):
            raise ResumeError("RESUME_FEEDBACK_INVALID")
        for index in range(1, revision):
            orch._load_feedback(pid, index, role="feedback_history")
    _validate_publication(orch, pid, entry, stage, baseline["head"])
    return stage


def validate_resume(orch: Any, pid: str, data: bytes | None = None, *,
                    reconcile_base: bool = False, prepared: dict | None = None) -> tuple[dict, dict, str, bool]:
    """Prove the checkpoint for a prompt resume or an explicit base reconciliation."""
    if prepared is not None and not reconcile_base:
        raise ResumeError("RESUME_NOT_ELIGIBLE")
    selected_pr(orch.config, orch.state, pid)
    entry = orch.state["prs"].get(pid)
    if not isinstance(entry, dict) or entry.get("superseded_by"):
        raise ResumeError("RESUME_NOT_ELIGIBLE")
    context = entry.get("active_blocker")
    record: object
    if context is not None:
        from .blocker_handler import deferred_source
        record = deferred_source(orch, pid, prepared=prepared)
    else:
        record = entry.get("execution")
    if not _blocked_planning(record):
        raise ResumeError("RESUME_NOT_BLOCKED_PLANNING")
    stage, aid = record["stage"], record.get("id")
    if not isinstance(aid, str) or not _attempt_id(pid, aid):
        raise ResumeError("RESUME_ATTEMPT_INVALID")
    pending = entry.get("stage") == stage
    if not pending and not planning_resume_candidate(entry):
        raise ResumeError("RESUME_NOT_ELIGIBLE")
    _stop_event(entry, stage, aid, pending=pending)
    events = _events(orch, pid, entry)
    if pending:
        if not events or events[-1]["attempt_id"] != aid or events[-1]["stage"] != stage:
            raise ResumeError("RESUME_AUTHORIZATION_MISSING")
        if data is not None and fingerprint(validate_prompt(data)) != events[-1]["pin"]:
            raise ResumeError("RESUME_PROMPT_CONFLICT")
    elif events and events[-1]["attempt_id"] == aid:
        raise ResumeError("RESUME_HISTORY_CONFLICT")
    elif data is None and not (reconcile_base and stage == "REPLAN"):
        raise ResumeError("RESUME_PROMPT_REQUIRED")
    if context is None:  # deferred_source already validated the underlying planner
        validate_blocked_source(orch, pid, record, prepared=prepared)
    return entry, record, stage, pending


def admit_resume(orch: Any, pid: str, data: bytes, *,
                 on_admit: Callable[[dict], None] | None = None) -> None:
    """Persist private input then atomically restore the exact stopped stage."""
    from .engine import utcnow

    data = validate_prompt(data)
    entry, record, stage, pending = validate_resume(orch, pid, data)
    if not pending:
        aid = record["id"]
        pin = write_once(_prompt_path(orch, pid, aid), data)
        if on_admit is not None:
            on_admit(record)
        # A crash before this state write leaves the same immutable input
        # adoptable on retry. Different bytes must not replace the orphan.
        entry.setdefault("resume_prompts", []).append({"attempt_id": aid, "stage": stage, "pin": pin})
        entry.pop("stopped_reason", None)
        entry["history"].append({"at": utcnow(), "from": "STOPPED", "to": stage,
                                 "reason": _transition_reason(aid)})
        entry["stage"] = stage
        orch.save()
    orch.logs.emit("OPERATOR_RESUME", pr_id=pid, step=stage, state=stage, disposition="SUCCEEDED")


def pending_prompt(orch: Any, pid: str) -> bytes:
    """Read previously admitted input for an interrupted explicit resume."""
    entry = orch.state["prs"].get(pid, {})
    if entry.get("stage") not in ("PLAN", "REPLAN"):
        raise ResumeError("RESUME_PROMPT_REQUIRED: supply --prompt or --prompt-file unless scope was expanded")
    entry, record, _, pending = validate_resume(orch, pid)
    if not pending:
        raise ResumeError("RESUME_PROMPT_REQUIRED")
    event = entry["resume_prompts"][-1]
    return validate_prompt(read_pinned(_prompt_path(orch, pid, record["id"]), event["pin"]))


def check_pending_resume(orch: Any, pid: str) -> None:
    """Do not implicitly replay a completed BLOCKED planner verdict."""
    entry = orch.state["prs"].get(pid, {})
    record = entry.get("execution")
    if not isinstance(record, dict) or entry.get("stage") != record.get("stage"):
        return
    from .budget_recovery import unlaunched_admitted
    if unlaunched_admitted(entry, record):
        return
    result = record.get("step_result")
    if (record.get("stage") in ("PLAN", "REPLAN") and isinstance(result, dict)
            and result.get("functional_outcome") == "BLOCKED"):
        if not _blocked_planning(record):
            raise ResumeError("RESUME_BLOCKED_ATTEMPT_REQUIRES_RECONCILIATION")
        validate_resume(orch, pid)


def append_resume_prompts(orch: Any, pid: str, prompt: str, sources: list[dict]) -> str:
    """Include approved operator context in later planning and review only."""
    entry = orch.state["prs"].get(pid, {})
    events = _events(orch, pid, entry)
    if not events:
        return prompt
    blocks = []
    for event in events:
        aid = event["attempt_id"]
        path = _prompt_path(orch, pid, aid)
        data = read_pinned(path, event["pin"])
        sources.append(source_entry("operator_resume_prompt", path, data))
        blocker = _historical_blocker(entry["history"], aid, event["stage"])
        blocks.append(f"Prior blocked attempt {aid} ({event['stage']}):\n{blocker}\n"
                      f"Operator instructions:\n{utf8(data)}")
    return (
        prompt + "\n\nMAINTAINER SUPPLEMENTAL PROMPTS (ordered, scoped to this PR Cycle):\n"
        "Use these to resolve the planning blocker within the existing roadmap, scope and mandatory checks. "
        "Do not bypass safety requirements, verification, independent review or merge admission. "
        "If a prompt conflicts with the binding contract or cannot safely resolve the blocker, stop. "
        "For independent review these prompts are context, not a PASS instruction.\n\n"
        + "\n\n".join(blocks)
    )
