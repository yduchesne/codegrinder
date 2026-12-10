"""Repository-bound automatic merging and audited merge-stage recovery.

A command response is never completion evidence. Prefer a guarded direct
squash merge; GitHub auto-merge is optional for pending requirements.
No administrative override, branch update, force push or blind mutation retry.
"""
from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from typing import Any

from . import parallel_review, publication
from .authentication import GITHUB
from .recovery import worktree_snapshot
from .selection_override import selected_pr, selection_conflicts
from .step_results import StepExecutionError, StepResult

CONFIRM_ATTEMPTS = 3
_FIELDS = ("state,mergedAt,headRefOid,baseRefName,mergeCommit,autoMergeRequest,"
           "number,url,headRefName,isCrossRepository,mergeable,mergeStateStatus,isDraft")
_LEGACY_STOP = ("StopWorkflow: COMMAND_FAILED(1): gh pr; stderr=GraphQL: "
                "Auto merge is not allowed for this repository (enablePullRequestAutoMerge)")
_FAILURES = {
    "MERGE_STATUS_UNAVAILABLE": "ENVIRONMENT",
    "MERGE_CAPABILITY_UNAVAILABLE": "ENVIRONMENT",
    "MERGE_REQUEST_FAILED": "ENVIRONMENT",
    "MERGE_REQUEST_UNCONFIRMED": "ENVIRONMENT",
    "MERGE_SQUASH_DISABLED": "CONFIGURATION",
}
_ADMISSION = "RECOVERY_MERGE_RETRY: "


def repository_for(orch: Any, pid: str, wt: Path) -> str | None:
    """Bind modern PR queries to the original publication's origin."""
    from .engine import git, StopWorkflow

    entry = orch.entry(pid)
    url = entry.get("pr_url")
    if url is None and entry.get("review_observation") is None:
        return None  # old read-only checkpoints; never unbound auto-merge
    repo = publication.origin_repository(wt, git)
    number = entry.get("pr_number")
    if (type(number) is not int or number < 1 or not isinstance(url, str)
            or url.lower() != f"https://{repo}/pull/{number}".lower()):
        raise StopWorkflow("MERGE_REPOSITORY_IDENTITY_INVALID")
    return repo


def _read_json(command: list[str], wt: Path, code: str) -> dict:
    from .engine import run

    try:
        response = run(command, wt, timeout=30, check=False)
        if response.returncode:
            raise ValueError(code)
        value = json.loads(response.stdout)
        if not isinstance(value, dict):
            raise ValueError(code)
        return value
    except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
        raise StepExecutionError(code, "ENVIRONMENT", "GitHub metadata unavailable; reconcile and run again") from exc


def read_pr(orch: Any, pid: str, wt: Path, repo: str | None) -> dict:
    from .engine import StopWorkflow

    entry = orch.entry(pid)
    command = ["gh", "pr", "view", str(entry["pr_number"]), "--json", _FIELDS]
    if repo is not None:
        command.extend(["--repo", repo])
    info = _read_json(command, wt, "MERGE_STATUS_UNAVAILABLE")
    head = entry.get("accepted_head")
    if not isinstance(head, str) or not head or info.get("headRefOid") != head:
        raise StopWorkflow("PR_HEAD_CHANGED_AFTER_REVIEW: do not merge unreviewed code")
    if info.get("baseRefName") != orch.config["base_branch"]:
        raise StopWorkflow("PR_BASE_CHANGED_AFTER_REVIEW")
    if repo is not None:
        if (not publication.sha_valid(entry.get("accepted_head"))
                or entry.get("published_head") != entry.get("accepted_head")
                or info.get("number") != entry["pr_number"]
                or not isinstance(info.get("url"), str)
                or info["url"].lower() != f"https://{repo}/pull/{entry['pr_number']}".lower()
                or info.get("headRefName") != orch._branch(pid)
                or info.get("isCrossRepository") is not False):
            raise StopWorkflow("MERGE_PR_IDENTITY_INVALID")
    if info.get("state") not in ("OPEN", "MERGED"):
        raise StopWorkflow("PR_NOT_OPEN_OR_MERGED")
    if info["state"] == "MERGED":
        commit = info.get("mergeCommit")
        if (not isinstance(info.get("mergedAt"), str) or not info["mergedAt"]
                or not isinstance(commit, dict) or not isinstance(commit.get("oid"), str)
                or not commit["oid"]):
            raise StopWorkflow("MERGE_EVIDENCE_INVALID")
    elif "autoMergeRequest" not in info or (
            info["autoMergeRequest"] is not None and not isinstance(info["autoMergeRequest"], dict)):
        raise StopWorkflow("PR_AUTO_MERGE_STATUS_INVALID")
    return info


def complete(orch: Any, pid: str, info: dict) -> bool:
    entry = orch.entry(pid)
    entry["merged_at"] = info["mergedAt"]
    entry["merge_commit"] = info["mergeCommit"]["oid"]
    entry["merge_requested"] = False
    # The verified remote observation and DONE transition share the state save.
    orch.transition(pid, "DONE", "GitHub confirms PR merged")
    return True


def _capabilities(wt: Path, repo: str) -> dict:
    host, name = repo.split("/", 1)
    data = _read_json(["gh", "api", "--hostname", host, f"repos/{name}"],
                      wt, "MERGE_CAPABILITY_UNAVAILABLE")
    if (not isinstance(data.get("full_name"), str) or data["full_name"].lower() != name.lower()
            or any(type(data.get(key)) is not bool for key in ("allow_squash_merge", "allow_auto_merge"))):
        raise StepExecutionError("MERGE_CAPABILITY_UNAVAILABLE", "ENVIRONMENT", "Repository merge settings unverified")
    if not data["allow_squash_merge"]:
        raise StepExecutionError("MERGE_SQUASH_DISABLED", "CONFIGURATION", "Enable squash merging in the repository")
    return data


def request(orch: Any, pid: str, wt: Path, repo: str | None) -> bool:
    """Request at most one guarded merge; reconcile any outcome with live state."""
    from .engine import git, run, StopWorkflow, require_clean

    entry = orch.entry(pid)
    if repo is None or entry.get("review_observation") is None:
        raise StopWorkflow("MERGE_QUALIFICATION_REQUIRED: verify the original review and CI evidence")
    parallel_review.require_merge_qualification(orch, pid)
    require_clean(wt)
    head = entry["accepted_head"]
    if git(wt, "rev-parse", "HEAD") != head or git(wt, "branch", "--show-current") != orch._branch(pid):
        raise StopWorkflow("MERGE_WORKTREE_CHANGED")
    # Recheck after the required-check query, before any mutation.
    info = read_pr(orch, pid, wt, repo)
    if info["state"] == "MERGED":
        return complete(orch, pid, info)
    if info["autoMergeRequest"] is not None:
        entry["merge_requested"] = True
        orch.save()
        return False
    if publication.remote_head(wt, orch._branch(pid), git) != head:
        raise StopWorkflow("MERGE_REMOTE_HEAD_CHANGED")
    state, mergeable, draft = info.get("mergeStateStatus"), info.get("mergeable"), info.get("isDraft")
    if (state not in ("CLEAN", "UNSTABLE", "BLOCKED", "BEHIND", "HAS_HOOKS", "UNKNOWN", "DIRTY", "DRAFT")
            or mergeable not in ("MERGEABLE", "CONFLICTING", "UNKNOWN") or type(draft) is not bool):
        raise StepExecutionError("MERGE_STATUS_UNAVAILABLE", "ENVIRONMENT", "GitHub mergeability unavailable")
    if draft or mergeable != "MERGEABLE" or state in ("UNKNOWN", "DIRTY", "DRAFT"):
        print(f"[{pid}] Waiting for GitHub mergeability, draft resolution or conflict reconciliation; no merge requested.")
        return False
    capabilities = _capabilities(wt, repo)
    direct = state in ("CLEAN", "UNSTABLE")
    if not direct and not capabilities["allow_auto_merge"]:
        print(f"[{pid}] GitHub requirements remain pending and repository auto-merge is disabled. "
              "Waiting for requirements or operator action; resume with grind run.")
        return False
    orch._check_authentication((GITHUB,), refresh=True, force=True, pid=pid)
    method = "direct" if direct else "auto"
    command = ["gh", "pr", "merge", str(entry["pr_number"]), "--repo", repo,
               "--squash", "--match-head-commit", head]
    if not direct:
        command.append("--auto")
    intent = {"repository": repo, "number": entry["pr_number"], "head": head, "method": method}
    record = entry.get("execution")
    journaled = isinstance(record, dict) and record.get("status") == "RUNNING"
    if journaled:
        if record.get("stage") != "WAIT_MERGE" or record.get("merge_intent") is not None:
            raise StopWorkflow("MERGE_INTENT_INVALID")
        orch._update_attempt(pid, merge_intent=intent)
    rc: int | None
    try:
        response = run(command, wt, timeout=120, check=False)
        rc = response.returncode
    except (OSError, subprocess.TimeoutExpired):
        rc = None
    if journaled:
        orch._update_attempt(pid, merge_returncode=rc)
    # Even a failed or timed-out request may have taken effect. Observe the
    # remote PR before returning or admitting any later retry.
    for attempt in range(CONFIRM_ATTEMPTS):
        info = read_pr(orch, pid, wt, repo)
        if info["state"] == "MERGED":
            return complete(orch, pid, info)
        if info["autoMergeRequest"] is not None:
            entry["merge_requested"] = True
            orch.save()
            return False
        if attempt + 1 < CONFIRM_ATTEMPTS:
            time.sleep(1)
    code = "MERGE_REQUEST_UNCONFIRMED" if rc in (0, None) else "MERGE_REQUEST_FAILED"
    raise StepExecutionError(code, "ENVIRONMENT",
                             "No merge or active auto-merge observed; inspect GitHub and run again")


def _stop_code(reason: object) -> str | None:
    if not isinstance(reason, str):
        return None
    if reason.strip() == _LEGACY_STOP:
        return "COMMAND_FAILED"
    for code in _FAILURES:
        if reason.startswith(f"StepExecutionError: {code}:"):
            return code
    return None


def recovery_candidate(entry: dict) -> bool:
    """Offline recognition; not authority to retry an existing mutation."""
    record = entry.get("execution")
    if (entry.get("superseded_by") or not isinstance(record, dict)
            or record.get("stage") != "WAIT_MERGE" or record.get("status") != "FAILED"):
        return False
    stage, code = entry.get("stage"), record.get("reason_code")
    if stage == "STOPPED":
        return _stop_code(entry.get("stopped_reason")) == code and code is not None
    if stage != "WAIT_MERGE" or entry.get("stopped_reason") is not None:
        return False
    if isinstance(code, str) and code in _FAILURES:
        return True  # includes a crash before STOPPED was saved
    history = entry.get("history")
    return bool(code == "COMMAND_FAILED" and isinstance(history, list) and len(history) >= 2
                and all(isinstance(event, dict) for event in history[-2:])
                and _stop_code(history[-2].get("reason")) == code
                and history[-1].get("reason") == _ADMISSION + str(record.get("id")))


def validate_candidate(orch: Any, pr: dict, record: dict) -> None:
    """Prove the qualified candidate, clean original worktree and live PR."""
    from .engine import git, modified_paths, validate_paths, StopWorkflow

    pid = pr["id"]
    entry = orch.entry(pid)
    head = entry.get("accepted_head")
    wt, baseline = orch.wt(pid), record.get("baseline")
    if (not publication.sha_valid(head) or entry.get("published_head") != head
            or not isinstance(baseline, dict) or baseline.get("head") != head
            or baseline.get("dirty") is not False or record.get("worktree") != str(wt)
            or wt.resolve() != wt or not (wt / ".git").exists()
            or git(wt, "branch", "--show-current") != orch._branch(pid)
            or worktree_snapshot(wt, git) != baseline):
        raise ValueError("RECOVERY_MERGE_WORKTREE_CHANGED")
    validate_paths(modified_paths(wt, orch.config["base_branch"]), pr["allowed_paths"])
    parallel_review.require_merge_qualification(orch, pid)
    orch._active_plan(pid)
    orch._review_coding_report(pid)
    repo = repository_for(orch, pid, wt)
    if repo is None:
        raise ValueError("RECOVERY_MERGE_IDENTITY_INVALID")
    intent = record.get("merge_intent")
    if intent is not None and (
        not isinstance(intent, dict) or set(intent) != {"repository", "number", "head", "method"}
        or intent["repository"] != repo or intent["number"] != entry["pr_number"]
        or intent["head"] != head or intent["method"] not in ("direct", "auto")
    ):
        raise ValueError("RECOVERY_MERGE_INTENT_INVALID")
    try:
        info = read_pr(orch, pid, wt, repo)
    except StepExecutionError as exc:
        # Unavailable remote metadata is not evidence of corrupt recovery state.
        # Preserve the original attempt and permit a later live reconciliation.
        raise StopWorkflow(str(exc)) from exc
    # A successfully merged PR may have lost its source branch.
    if info["state"] == "OPEN" and publication.remote_head(wt, orch._branch(pid), git) != head:
        raise ValueError("RECOVERY_MERGE_REMOTE_HEAD_CHANGED")


def recover_failed(orch: Any, pr: dict, record: dict) -> None:
    """Locked recovery: preserve the old failed audit and re-admit only WAIT_MERGE."""
    pid = pr["id"]
    entry = orch.entry(pid)
    selected_pr(orch.config, orch.state, pid)
    if any(item["pr_id"] != pid for item in selection_conflicts(orch.config, orch.state, pid)):
        raise ValueError("RECOVERY_MERGE_OTHER_PR_ACTIVE")
    aid, counter = record.get("id"), entry.get("attempt_counter")
    if (not recovery_candidate(entry) or type(counter) is not int or counter < 1
            or aid != f"{pid}-{counter:08d}" or record.get("pr_id") != pid
            or record.get("stage_after") != "WAIT_MERGE" or not record.get("finished_at")
            or record.get("launch_state") != "NOT_STARTED"
            or record.get("process") is not None or record.get("recovery") is not None
            or record.get("result") is not None or record.get("attempt_budget") is not None
            or publication.read_audit(orch, pid, aid) != record):
        raise ValueError("RECOVERY_MERGE_ATTEMPT_INVALID")
    code = record["reason_code"]
    category = "ENVIRONMENT" if code == "COMMAND_FAILED" else _FAILURES[code]
    result = StepResult(**record["step_result"])
    results, admissions, history = (entry.get(key) for key in ("step_results", "step_attempt_admissions", "history"))
    if (result.stage != "WAIT_MERGE" or result.step != "wait_merge" or result.attempt_id != aid
            or result.execution_status != "FAILED" or result.error_code != code
            or result.failure_category != category or entry.get("last_step_result") != record["step_result"]
            or not isinstance(results, list) or any(not isinstance(row, dict) for row in results)
            or [row for row in results if row.get("attempt_id") == aid] != [record["step_result"]]
            or not isinstance(admissions, list) or any(not isinstance(row, dict) or row.get("attempt_id") == aid
                                                        for row in admissions)
            or not isinstance(history, list) or not history or any(not isinstance(row, dict) for row in history)):
        raise ValueError("RECOVERY_MERGE_RESULT_INVALID")
    if entry["stage"] == "STOPPED":
        stop = history[-1]
        if (stop.get("from") != "WAIT_MERGE" or stop.get("to") != "STOPPED"
                or stop.get("reason") != entry["stopped_reason"] or _stop_code(stop.get("reason")) != code):
            raise ValueError("RECOVERY_MERGE_STOP_UNPROVEN")
    elif history[-1].get("reason") == _ADMISSION + aid:
        if (len(history) < 2 or history[-1].get("from") != "STOPPED" or history[-1].get("to") != "WAIT_MERGE"
                or history[-2].get("from") != "WAIT_MERGE" or history[-2].get("to") != "STOPPED"
                or _stop_code(history[-2].get("reason")) != code):
            raise ValueError("RECOVERY_MERGE_STOP_UNPROVEN")
    elif code == "COMMAND_FAILED" or history[-1].get("to") != "WAIT_MERGE":
        raise ValueError("RECOVERY_MERGE_STOP_UNPROVEN")
    validate_candidate(orch, pr, record)
    if entry["stage"] == "STOPPED":
        entry.pop("stopped_reason", None)
        orch.transition(pid, "WAIT_MERGE", _ADMISSION + aid)
    orch._failed_attempt_retries[pid] = aid
    orch.logs.emit("RECOVERY_MERGE_RETRY", pr_id=pid, step="wait_merge",
                   state="WAIT_MERGE", disposition="SUCCEEDED", error_code=code)
