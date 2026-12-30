"""Explicit, journaled integration of a newer base into a published PR.

A three-way merge tree is prepared without moving the published branch. The
existing REPLAN/CODE_FIXUP/VERIFY pipeline earns a fresh two-parent candidate.
Only the orchestrator publishes it; the old review/CI evidence stays historical.
"""
from __future__ import annotations

import json
import os
import re
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any, NoReturn

from . import operator_resume, publication, runner_lock
from .prompt_artifacts import fingerprint, json_bytes, read_pinned, source_entry, write_once
from .recovery import process_status, worktree_snapshot
from .selection_override import selected_pr, selection_conflicts

STOP = "BASE_RECONCILIATION_REQUIRED"
KEY = "base_reconciliation"
_STAGES = frozenset({"REVIEW", "WAIT_CI", "WAIT_MERGE"})
_SIMPLE_PATH = re.compile(r"[A-Za-z0-9_./+@-]+")


def candidate(entry: dict) -> bool:
    return (entry.get("stage") == "STOPPED"
            and entry.get("stopped_reason") == STOP
            and isinstance(entry.get("execution"), dict)
            and entry["execution"].get("stage") == "WAIT_MERGE")


def blocked_replan(entry: dict) -> bool:
    """Hint only. Admission proves the planner and any deferred handler live."""
    if not operator_resume.planning_resume_candidate(entry) or not publication.sha_valid(entry.get("published_head")):
        return False
    context = entry.get("active_blocker")
    if context is None:
        return entry["execution"].get("stage") == "REPLAN"
    return isinstance(context, dict) and context.get("source_stage") == "REPLAN"


def eligible_stage(entry: dict) -> bool:
    return entry.get("stage") in _STAGES or candidate(entry) or blocked_replan(entry) or refresh_candidate(entry)


def _fail(code: str) -> NoReturn:
    from .engine import StopWorkflow
    raise StopWorkflow("BASE_RECONCILIATION_" + code)


def refresh_candidate(entry: dict) -> bool:
    """Only a completed, operator-correctable VERIFY on an unpublished merge."""
    from .verification_recovery import operator_candidate
    ref = entry.get(KEY)
    return (isinstance(ref, dict) and ref.get("phase") == "ACTIVE"
            and operator_candidate(entry) and entry.get("active_blocker") is None)


def require_new_admission(entry: dict) -> None:
    if KEY not in entry or refresh_candidate(entry):
        return
    ref = entry[KEY]
    if isinstance(ref, dict) and ref.get("phase") == "ACTIVE" and blocked_replan(entry):
        _fail("REPLAN_BLOCKED")
    _fail("ALREADY_ADMITTED_USE_RUN")


def _path(orch: Any, pid: str, aid: object) -> Path:
    if not isinstance(aid, str) or not re.fullmatch(re.escape(pid) + r"-[0-9]{8,}", aid):
        raise ValueError("BASE_RECONCILIATION_SOURCE_INVALID")
    path = orch.artifact(pid) / "base-reconciliations" / (aid + ".json")
    if path.resolve() != path:
        raise ValueError("BASE_RECONCILIATION_PATH_INVALID")
    return path


def _live_pr(orch: Any, pid: str, wt: Path, head: str) -> str:
    from .engine import git, run
    ent = orch.entry(pid)
    repository = publication.origin_repository(wt, git)
    branch, base = orch._branch(pid), orch.config["base_branch"]
    number, url = ent.get("pr_number"), ent.get("pr_url")
    if type(number) is not int or number < 1 or not isinstance(url, str):
        raise ValueError("BASE_RECONCILIATION_PR_INVALID")
    info = publication.lookup_pr(wt, branch, repository, run)
    if info is None or publication.remote_head(wt, branch, git) != head:
        raise ValueError("BASE_RECONCILIATION_REMOTE_CHANGED")
    publication.check_identity(info, sha=head, branch=branch, base=base, number=number, url=url)
    if info["headRefOid"] != head:
        raise ValueError("BASE_RECONCILIATION_REMOTE_CHANGED")
    # Do not prepare a new candidate while a prior merge request might still
    # execute. This is separate from the saved (possibly stale) merge flag.
    row = run(["gh", "pr", "view", str(number), "--repo", repository,
               "--json", "number,url,state,headRefName,headRefOid,baseRefName,isCrossRepository,autoMergeRequest"],
              wt, timeout=30, check=False)
    if row.returncode:
        raise ValueError("BASE_RECONCILIATION_PR_UNAVAILABLE")
    live = json.loads(row.stdout)
    if not isinstance(live, dict) or "autoMergeRequest" not in live:
        raise ValueError("BASE_RECONCILIATION_PR_INVALID")
    publication.check_identity(live, sha=head, branch=branch, base=base, number=number, url=url)
    if live.get("headRefOid") != head or live["autoMergeRequest"] is not None:
        raise ValueError("BASE_RECONCILIATION_MERGE_PENDING")
    return repository


def _require_worktree(orch: Any, pid: str, wt: Path) -> None:
    from .engine import git
    if (wt != orch.wt(pid) or wt.resolve() != wt or not (wt / ".git").exists()
            or git(wt, "branch", "--show-current") != orch._branch(pid)):
        _fail("WORKTREE_INVALID")
    # No real merge/rebase/cherry-pick is left open; the candidate is ordinary
    # staged content until the orchestrator commits it with two pinned parents.
    for name in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge",
                 "rebase-apply", "sequencer", "BISECT_START"):
        path = Path(git(wt, "rev-parse", "--git-path", name))
        if not path.is_absolute():
            path = wt / path
        if path.exists() or path.is_symlink():
            _fail("GIT_OPERATION_ACTIVE")
    if git(wt, "ls-files", "--unmerged"):
        _fail("UNMERGED_INDEX")


def _paths(wt: Path, *args: str) -> set[str]:
    from .engine import git
    raw = git(wt, *args)
    names = set(filter(None, raw.split("\0")))
    if any(not _SIMPLE_PATH.fullmatch(name) or name.startswith("/")
           or ".." in Path(name).parts or any(part == ".git" for part in Path(name).parts)
           for name in names):
        _fail("UNSUPPORTED_PATH")
    return names


def _ancestor(wt: Path, old: str, new: str) -> bool:
    from .engine import run
    result = run(["git", "merge-base", "--is-ancestor", old, new], wt, timeout=120, check=False)
    if result.returncode not in (0, 1):
        _fail("ANCESTRY_UNAVAILABLE")
    return result.returncode == 0


def _source(orch: Any, pid: str, entry: dict) -> dict:
    from .engine import git
    from . import parallel_review, config_history
    record = entry.get("execution")
    stage = entry.get("stage")
    if isinstance(record, dict) and isinstance(record.get("recovery"), dict):
        if record["recovery"].get("decision") == "MANUAL_REQUIRED":
            _fail("CHECKPOINT_INVALID")
    if (not isinstance(record, dict) or stage not in _STAGES and not candidate(entry)
            or record.get("status") not in ("SUCCEEDED", "RECOVERED", "INTERRUPTED")
            or record.get("merge_intent") is not None
            or entry.get("merge_requested")
            or entry.get("superseded_by")
            or any(key in entry for key in ("active_blocker", "pending_coding_recovery",
                                            "decomposition_refresh", "provider_backoff"))
            or not record.get("finished_at")
            or record.get("pr_id") != pid
            or type(entry.get("attempt_counter")) is not int
            or record.get("id") != f"{pid}-{entry['attempt_counter']:08d}"
            or record.get("stage") not in ("PUBLISH", "REVIEW", "WAIT_CI", "WAIT_MERGE")
            or record.get("stage_after") != ("WAIT_MERGE" if candidate(entry) else stage)):
        _fail("CHECKPOINT_INVALID")
    if (record.get("process") is not None and process_status(record["process"]) != "EXITED"
            or record.get("process") is None and record.get("launch_state") != "NOT_STARTED"):
        _fail("WORKER_UNPROVEN")
    if (publication.read_audit(orch, pid, record["id"]) != record
            or not config_history.verify_live_admission(orch, pid, record)):
        _fail("AUDIT_MISMATCH")
    from .step_results import StepResult
    raw = record.get("step_result")
    result = StepResult(**raw) if isinstance(raw, dict) else None
    if (result is None or result.attempt_id != record["id"] or result.stage != record["stage"]
            or entry.get("last_step_result") != raw
            or [row for row in entry.get("step_results", []) if row.get("attempt_id") == record["id"]] != [raw]):
        _fail("SOURCE_RESULT_INVALID")
    head = entry.get("published_head")
    wt = orch.wt(pid)
    _require_worktree(orch, pid, wt)
    if not publication.sha_valid(head) or git(wt, "rev-parse", "HEAD") != head:
        _fail("HEAD_CHANGED")
    if candidate(entry) or stage == "WAIT_MERGE":
        parallel_review.require_merge_qualification(orch, pid)
    elif stage == "WAIT_CI":
        decision = parallel_review.current_decision(orch, pid, head)
        if decision is None or decision["verdict"] != "PASS":
            _fail("FINISH_REVIEW_CORRECTION_FIRST")
    elif entry.get("review_observation") is not None or entry.get("accepted_head") is not None:
        _fail("REVIEW_UNRECONCILED")
    name, _ = orch._active_plan(pid)
    fixups = entry.get("fixups")
    if type(fixups) is not int or fixups < 0 or name != ("plan.md" if fixups == 0 else f"plan-fixup-{fixups}.md"):
        _fail("PLAN_INVALID")
    orch._review_coding_report(pid)
    return record


def _require(ok: bool, code: str) -> None:
    if not ok:
        _fail(code)


def _blocked_source(orch: Any, pid: str, entry: dict, prepared: dict | None = None) -> tuple[dict, dict]:
    """Validate both the terminal execution and the planner that it stopped."""
    from .engine import git
    if (not blocked_replan(entry) or entry.get("merge_commit")
            or any(k in entry for k in ("pending_coding_recovery", "decomposition_refresh",
                                         "pending_verify_correction", "provider_backoff", "suspension_return"))):
        _fail("CHECKPOINT_INVALID")
    wt = orch.wt(pid)
    _require_worktree(orch, pid, wt)
    # The explicit flag authorizes only a fresh assessment against a newer
    # base. Only actual supplemental instructions go into the receipt.
    _, planner, stage, pending = operator_resume.validate_resume(
        orch, pid, reconcile_base=True, prepared=prepared,
    )
    record = entry["execution"]
    if (stage != "REPLAN" or pending or record.get("merge_intent") is not None
            or planner.get("merge_intent") is not None
            or git(wt, "rev-parse", "HEAD") != entry["published_head"]
            or planner["baseline"]["head"] != entry["published_head"]
            or planner.get("planning_blocker") != entry["stopped_reason"]):
        _fail("CHECKPOINT_INVALID")
    return record, {
        "planner": planner["id"], "planner_audit": fingerprint(json_bytes(planner)),
        "reason": entry["stopped_reason"], "feedback": entry["active_feedback"],
    }


def _receipt(orch: Any, pid: str) -> dict:
    ent = orch.entry(pid)
    return _read_receipt(orch, pid, ent.get(KEY))


def _read_receipt(orch: Any, pid: str, ref: object) -> dict:
    ent = orch.entry(pid)
    if not isinstance(ref, dict) or set(ref) != {"source_attempt_id", "pin", "phase"} or ref["phase"] not in ("PREPARED", "ACTIVE"):
        raise ValueError("BASE_RECONCILIATION_RECEIPT_INVALID")
    value = json.loads(read_pinned(_path(orch, pid, ref["source_attempt_id"]), ref["pin"]))
    if (not isinstance(value, dict) or value.get("source_attempt_id") != ref["source_attempt_id"]
            or value.get("pr_id") != pid or value.get("branch") != orch._branch(pid)
            or value.get("base") != orch.config["base_branch"]
            or value.get("roadmap") != orch.definition_hash
            or value.get("number") != ent.get("pr_number") or value.get("url") != ent.get("pr_url")
            or any(not publication.sha_valid(value.get(k)) for k in ("head", "target", "tree", "merge_base"))
            or type(value.get("revision")) is not int or value["revision"] < 1
            or not isinstance(value.get("conflicts"), list)
            or any(not isinstance(p, str) or not _SIMPLE_PATH.fullmatch(p) for p in value["conflicts"])):
        raise ValueError("BASE_RECONCILIATION_RECEIPT_INVALID")
    audit = publication.read_audit(orch, pid, ref["source_attempt_id"])
    if fingerprint(json_bytes(audit)) != value.get("source_audit"):
        raise ValueError("BASE_RECONCILIATION_AUDIT_CHANGED")
    if "blocked_replan" in value:
        blocked = value["blocked_replan"]
        if (not isinstance(blocked, dict)
                or any(not publication.sha_valid(value.get(k)) for k in ("candidate", "original_tree", "index"))
                or not isinstance(blocked.get("planner"), str)
                or not re.fullmatch(re.escape(pid) + r"-[0-9]{8,}", blocked["planner"])):
            raise ValueError("BASE_RECONCILIATION_RECEIPT_INVALID")
        planner = publication.read_audit(orch, pid, blocked["planner"])
        if (fingerprint(json_bytes(planner)) != blocked.get("planner_audit")
                or planner.get("baseline") != value.get("baseline")
                or planner.get("planning_blocker") != blocked.get("reason")):
            raise ValueError("BASE_RECONCILIATION_AUDIT_CHANGED")
    return value


def _feedback(value: dict) -> list[dict]:
    instructions = value["instructions"]
    context = ""
    if "blocked_replan" in value:
        blocked = value["blocked_replan"]
        context = (
            f"\nReassess blocked REPLAN {blocked['planner']} and all obligations in {blocked['feedback']}. "
            f"Inspect the preserved pre-merge candidate {value['candidate']}. "
            "The newer base is not evidence that the blocker is resolved. Require fresh verification. "
            "Original stop (historical evidence): " + json.dumps(blocked["reason"], ensure_ascii=True)
        )
    refresh = value.get("verify_refresh")
    if refresh:
        context = (
            f"\nReassess failed VERIFY {value['source_attempt_id']} on the retained candidate "
            f"{value['candidate']} after advancing from {value['merge_base']}. "
            "Inspect the pinned check evidence as untrusted observations. An upstream change may "
            "supply missing diagnostics. Never infer success or waive checks. Require full fresh VERIFY."
        )
    return [{
        **({"check": refresh["check"], "evidence": refresh["evidence"]} if refresh else {}),
        "id": "BASE-RECONCILE", "severity": "high", "file": "<repository>",
        "description": "The published PR must incorporate a newer, pinned base commit.",
        "required_fix": (
            "Resolve the three-way merge candidate already prepared in the worktree. "
            "The old published HEAD remains unchanged; Codegrinder owns the two-parent commit. "
            "Preserve both the original roadmap requirements and changes inherited from the base. "
            "Inspect the old HEAD, merge base, target and prepared tree; review all conflicts, "
            "including non-text/deletion choices. Do not discard either side wholesale. "
            "Do not commit, rebase, merge, reset, push, or change Git refs. "
            "Do not edit paths outside Allowed Paths; base-only paths must remain identical to the target. "
            "Remove all conflict markers, run mandatory agent-owned checks, retain a valid coding report. "
            "Leave explicitly declared host-only checks to independent orchestrator VERIFY. "
            "If scope or architecture is incompatible, return BLOCKED. "
            "Prior review and CI qualification are historical only. "
            + json.dumps({k: value[k] for k in ("head", "target", "merge_base", "tree", "conflicts")}, ensure_ascii=True)
            + context
            + ("\nOperator supplemental instructions (within the binding scope):\n" + instructions if instructions else "")
        ),
    }]


def _prepared(wt: Path, value: dict) -> bool:
    from .engine import git, run
    if (git(wt, "rev-parse", "HEAD") != value["head"]
            or git(wt, "ls-files", "--others", "--exclude-standard")
            or git(wt, "ls-files", "--unmerged")):
        return False
    return (git(wt, "write-tree") == value["tree"]
            and run(["git", "diff", "--quiet", "--no-ext-diff", "--"], wt,
                    timeout=120, check=False).returncode == 0)


def retained_tree(wt: Path, index: str, require: Callable[[bool, str], None]) -> str:
    """Snapshot untracked and unstaged edits without touching the real index."""
    from .engine import run
    staged = _paths(wt, "diff", "--cached", "--no-renames", "--name-only", "-z")
    unstaged = _paths(wt, "diff", "--no-renames", "--name-only", "-z")
    unstaged |= _paths(wt, "ls-files", "--others", "--exclude-standard", "-z")
    require(not staged.intersection(unstaged), "PARTIAL_STAGING")
    if not unstaged:
        return index
    with tempfile.TemporaryDirectory() as temp:
        env = dict(os.environ, GIT_INDEX_FILE=str(Path(temp) / "index"))
        run(["git", "read-tree", index], wt, env=env)
        run(["git", "add", "--all"], wt, env=env)
        return run(["git", "write-tree"], wt, env=env).stdout.strip()


def retained_commit(wt: Path, tree: str, head: str, record: dict) -> str:
    """Include unpublished edits in the merge input, never as a published parent."""
    from .engine import git, run
    if tree == git(wt, "rev-parse", head + "^{tree}"):
        return head
    # Recreating the private object after a crash between receipt creation
    # and the first state save must produce the same candidate and merge tree.
    timestamp = record["finished_at"]
    env = dict(os.environ, GIT_AUTHOR_DATE=timestamp, GIT_COMMITTER_DATE=timestamp)
    return run(["git", "commit-tree", tree, "-p", head, "-m", "Retained candidate " + record["id"]],
               wt, env=env, timeout=120).stdout.strip()


def stage_retained(wt: Path, value: dict, snapshot: dict, index: str, namespace: str,
                   require: Callable[[bool, str], None]) -> None:
    """Replay the original, fully staged or merged tree without moving HEAD."""
    from .engine import git
    head, before, after = value["head"], value["original_tree"], value["tree"]
    ref = f"refs/codegrinder/{namespace}/" + value["source_attempt_id"]
    saved = git(wt, "rev-parse", "--verify", "--quiet", ref, check=False)
    if not saved:
        git(wt, "update-ref", ref, value["candidate"], "")
    else:
        require(saved == value["candidate"], "CANDIDATE_CHANGED")
    current = worktree_snapshot(wt, git)
    if current == snapshot and git(wt, "write-tree") == index:
        require(retained_tree(wt, index, require) == before, "WORKTREE_CHANGED")
        git(wt, "add", "--all")
    if _prepared(wt, {"head": head, "tree": before}):
        # Two-tree checkout protects local edits and untracked files. Do not
        # replace ignored files either (including a directory/file collision).
        changed = _paths(wt, "diff", "--name-only", "--no-renames", "-z", before, after)
        ignored = git(wt, "ls-files", "-z", "--others", "--ignored", "--exclude-standard").split("\0")
        parents = {str(p) for path in changed for p in Path(path).parents}
        require(not any(p in changed or p in parents or any(str(d) in changed for d in Path(p).parents)
                         for p in ignored if p), "IGNORED_FILE_CONFLICT")
        git(wt, "read-tree", "-m", "-u", before, after)


def check_retained_worktree(wt: Path, record: dict, value: dict, pr: dict) -> None:
    """Check the exact baseline or a crash boundary of stage_retained."""
    from .engine import git, validate_paths
    if (record["stage"] != "REPLAN" or record["id"] != value["blocked_replan"]["planner"]
            or record["baseline"] != value["baseline"] or record["baseline"]["head"] != value["head"]):
        _fail("SOURCE_CHANGED")
    if not ((worktree_snapshot(wt, git) == value["baseline"] and git(wt, "write-tree") == value["index"])
            or _prepared(wt, {"head": value["head"], "tree": value["original_tree"]})
            or _prepared(wt, value)):
        _fail("WORKTREE_CHANGED")
    validate_paths(_paths(wt, "diff", "--no-renames", "--name-only", "-z",
                          value["head"], value["original_tree"]), pr["allowed_paths"])


def prepare_pending(orch: Any, pid: str) -> None:
    """Recover before or after the exact staged-tree application, never reset edits."""
    from .engine import git
    ent = orch.entry(pid)
    value = _receipt(orch, pid)
    ref = ent[KEY]
    if ref["phase"] != "PREPARED":
        _fail("PHASE_INVALID")
    runner_lock.require(orch.state_dir)
    pr = selected_pr(orch.config, orch.state, pid)
    if any(c["pr_id"] != pid for c in selection_conflicts(orch.config, orch.state, pid)):
        _fail("OTHER_PR_ACTIVE")
    if "blocked_replan" in value:
        record, blocked = _blocked_source(orch, pid, ent, value)
        if blocked != value["blocked_replan"]:
            _fail("SOURCE_CHANGED")
    else:
        record = _source(orch, pid, ent)
    if record["id"] != value["source_attempt_id"] or ent["fixups"] + 1 != value["revision"]:
        _fail("SOURCE_CHANGED")
    for step in ("plan", "code", "review"):
        orch._check_attempt_budget(pid, step)
    wt = orch.wt(pid)
    if _live_pr(orch, pid, wt, value["head"]) != value["repository"]:
        _fail("REMOTE_CHANGED")
    if "blocked_replan" in value:
        stage_retained(wt, value, value["baseline"], value["index"], "base-reconciliations", _require)
    elif worktree_snapshot(wt, git) == value["baseline"]:
        # Two-tree read-tree refuses local changes; it does not move HEAD,
        # start a Git merge, or overwrite unrelated untracked files.
        git(wt, "read-tree", "-m", "-u", value["head"], value["tree"])
    if not _prepared(wt, value):
        _fail("PREPARATION_UNCERTAIN")
    from .engine import validate_paths
    validate_paths(_candidate_paths(wt, value["target"]), pr["allowed_paths"])
    # The receipt and correction allocation are committed together. Old
    # qualification remains in the receipt and immutable attempt journals.
    ent[KEY] = {**ref, "phase": "ACTIVE"}
    if "blocked_replan" in value:
        ent.pop("active_blocker", None)
    for key in ("accepted_head", "hosted_ci", "review_observation", "merge_requested",
                "latest_verify_attempt", "stopped_reason"):
        ent.pop(key, None)
    orch._start_replan(pid, source="base_reconciliation", findings=_feedback(value),
                       summary="Reconcile published PR with pinned newer base", reviewed_head=value["head"])


def merge_tree(wt: Path, head: str, target: str, pr: dict) -> tuple[str, str, list[str], set[str]]:
    """Compute a three-way candidate without modifying the worktree or branch."""
    from .engine import git, run, validate_paths
    merge_base = git(wt, "merge-base", "--all", head, target)
    if not publication.sha_valid(merge_base):
        _fail("AMBIGUOUS_MERGE_BASE")
    result = run(["git", "merge-tree", "--write-tree", "--name-only", "--no-messages",
                  "-z", head, target], wt, timeout=120, check=False)
    fields = result.stdout.split("\0")
    if (result.returncode not in (0, 1) or len(fields) < 2 or fields[-1] != ""
            or not publication.sha_valid(fields[0])):
        _fail("MERGE_TREE_FAILED")
    merged, conflicts = fields[0], fields[1:-1]
    if (bool(conflicts) != (result.returncode == 1) or len(set(conflicts)) != len(conflicts)
            or any(not _SIMPLE_PATH.fullmatch(p) or p.startswith("/") or ".." in Path(p).parts
                   for p in conflicts)):
        _fail("MERGE_TREE_UNSUPPORTED")
    delta = _paths(wt, "diff", "--no-renames", "--name-only", "-z", target, merged, "--")
    validate_paths(delta | set(conflicts), pr["allowed_paths"])
    return merge_base, merged, conflicts, delta


def _fetch_base(wt: Path, base: str) -> str:
    from .engine import git
    previous = git(wt, "rev-parse", f"refs/remotes/origin/{base}")
    if not publication.sha_valid(previous):
        _fail("BASE_INVALID")
    git(wt, "fetch", "--no-tags", "origin", f"refs/heads/{base}:refs/remotes/origin/{base}")
    target = git(wt, "rev-parse", f"refs/remotes/origin/{base}")
    if (not publication.sha_valid(target) or publication.remote_head(wt, base, git) != target
            or not _ancestor(wt, previous, target)):
        _fail("BASE_CHANGED_OR_REWRITTEN")
    return target


def verify_tree(orch: Any, pr: dict, record: dict, *, refresh: dict | None = None) -> str:
    """A failed VERIFY must still own the exact staged, in-scope merge candidate."""
    from .engine import git, validate_paths
    pid = pr["id"]
    wt = orch.wt(pid)
    value = check_candidate(orch, pid, wt)
    if (value is None or value["head"] != record["baseline"]["head"]
            or (refresh is None and int(value["source_attempt_id"].rsplit("-", 1)[1])
                >= int(record["id"].rsplit("-", 1)[1]))
            or orch.entry(pid).get("merge_requested") or record.get("merge_intent") is not None
            or _live_pr(orch, pid, wt, value["head"]) != value["repository"]):
        _fail("VERIFY_IDENTITY_INVALID")
    index = git(wt, "write-tree")
    if not _prepared(wt, {"head": value["head"], "tree": index}):
        _fail("VERIFY_UNSTAGED")
    if refresh is not None:
        if (value != refresh or value["source_attempt_id"] != record["id"]
                or value["baseline"] != record["baseline"]
                or index not in (value["original_tree"], value["tree"])):
            _fail("VERIFY_REFRESH_CHANGED")
        if index == value["tree"]:
            validate_paths(_candidate_paths(wt, value["target"]), pr["allowed_paths"])
            return index
    target = value["merge_base"] if refresh is not None else value["target"]
    validate_paths(_candidate_paths(wt, target), pr["allowed_paths"])
    if not diff_valid(wt, target):
        _fail("UNRESOLVED_OR_INVALID_DIFF")
    return index


def prepare_verify_refresh(orch: Any, pr: dict, record: dict, meta: dict, evidence: dict,
                           instructions: str) -> tuple[dict, dict]:
    """Merge only the delta since the first pinned target. Keep the published parents separate."""
    from .engine import git
    pid = pr["id"]
    wt = orch.wt(pid)
    entry = orch.entry(pid)
    previous = active(orch, pid)
    if previous is None or not refresh_candidate(entry):
        _fail("CHECKPOINT_INVALID")
    tree = verify_tree(orch, pr, record)
    target = _fetch_base(wt, previous["base"])
    parent = previous["target"]
    if parent == target:
        _fail("UP_TO_DATE")
    if not _ancestor(wt, parent, target):
        _fail("BASE_CHANGED_OR_REWRITTEN")
    candidate = retained_commit(wt, tree, parent, record)
    common, merged, conflicts, delta = merge_tree(wt, candidate, target, pr)
    if common != parent or not delta:
        _fail("VERIFY_REFRESH_INVALID")
    if worktree_snapshot(wt, git) != record["baseline"] or git(wt, "write-tree") != tree:
        _fail("INPUT_CHANGED")
    value = {
        **{k: previous[k] for k in ("pr_id", "branch", "base", "repository", "number", "url",
                                     "roadmap", "head")},
        "previous_qualification": previous.get("previous_qualification", {}),
        "revision": entry["fixups"] + 1, "source_attempt_id": record["id"],
        "source_audit": fingerprint(json_bytes(record)), "baseline": record["baseline"],
        "original_tree": tree, "candidate": candidate, "target": target, "merge_base": common,
        "tree": merged, "conflicts": conflicts, "instructions": instructions,
        "verify_refresh": {"previous": entry[KEY], "check": meta, "evidence": evidence},
    }
    pin = write_once(_path(orch, pid, record["id"]), json_bytes(value))
    return {"phase": "ACTIVE", "source_attempt_id": record["id"], "pin": pin}, value


def apply_verify_refresh(orch: Any, pr: dict, value: dict) -> None:
    """Called only after the refresh receipt and operator correction are durable."""
    from .engine import validate_paths
    wt = orch.wt(pr["id"])
    stage_retained(wt, value, value["baseline"], value["original_tree"], "base-reconciliations", _require)
    if not _prepared(wt, value):
        _fail("PREPARATION_UNCERTAIN")
    validate_paths(_candidate_paths(wt, value["target"]), pr["allowed_paths"])


def admit(orch: Any, pr: dict, instructions: bytes | None, *,
          on_admit: Any = None) -> None:
    from .engine import git, validate_paths, modified_paths
    pid = pr["id"]
    runner_lock.require(orch.state_dir)
    entry = orch.state["prs"].get(pid, {})
    if any(c["pr_id"] != pid for c in selection_conflicts(orch.config, orch.state, pid)):
        _fail("OTHER_PR_ACTIVE")
    require_new_admission(entry)
    if refresh_candidate(entry):
        from . import verification_recovery
        verification_recovery.admit(orch, pr, correction=(
            instructions if instructions is not None else b"Reassess the failed check against the newer base."
        ), on_admit=on_admit, refresh_base=True)
        return
    retained: dict = {}
    if blocked_replan(entry):
        record, blocked = _blocked_source(orch, pid, entry)
        retained["blocked_replan"] = blocked
    else:
        record = _source(orch, pid, entry)
    wt, head = orch.wt(pid), entry["published_head"]
    baseline = worktree_snapshot(wt, git)
    if retained:
        if baseline != record["baseline"]:
            _fail("WORKTREE_CHANGED")
        index = git(wt, "write-tree")
        tree = retained_tree(wt, index, _require)
        validate_paths(_paths(wt, "diff", "--no-renames", "--name-only", "-z", head, tree), pr["allowed_paths"])
        retained.update(index=index, original_tree=tree, candidate=retained_commit(wt, tree, head, record))
    elif baseline["dirty"]:
        _fail("DIRTY_WORKTREE")
    for step in ("plan", "code", "review"):
        orch._check_attempt_budget(pid, step)
    text = operator_resume.validate_prompt(instructions).decode("utf-8") if instructions is not None else ""
    repository = _live_pr(orch, pid, wt, head)
    base = orch.config["base_branch"]
    validate_paths(modified_paths(wt, base), pr["allowed_paths"])
    target = _fetch_base(wt, base)
    if _ancestor(wt, target, head):
        _fail("UP_TO_DATE")
    merge_base, merged, conflicts, delta = merge_tree(wt, retained.get("candidate", head), target, pr)
    if not delta:
        _fail("NO_PR_DELTA")
    if (worktree_snapshot(wt, git) != baseline or (retained and git(wt, "write-tree") != retained["index"])
            or _live_pr(orch, pid, wt, head) != repository):
        _fail("INPUT_CHANGED")
    if on_admit is not None:
        on_admit(record)
    value = {
        **retained,
        "pr_id": pid, "source_attempt_id": record["id"], "source_audit": fingerprint(json_bytes(record)),
        "revision": entry["fixups"] + 1, "head": head, "target": target, "tree": merged,
        "merge_base": merge_base,
        "conflicts": conflicts, "instructions": text, "baseline": baseline,
        "base": base, "branch": orch._branch(pid), "repository": repository,
        "number": entry["pr_number"], "url": entry["pr_url"], "roadmap": orch.definition_hash,
        "previous_qualification": {key: entry.get(key) for key in
                                   ("accepted_head", "hosted_ci", "review_observation", "latest_verify_attempt")},
    }
    pin = write_once(_path(orch, pid, record["id"]), json_bytes(value))
    entry[KEY] = {"source_attempt_id": record["id"], "pin": pin, "phase": "PREPARED"}
    orch.save()
    prepare_pending(orch, pid)


def active(orch: Any, pid: str) -> dict | None:
    ent = orch.entry(pid)
    if KEY not in ent:
        return None
    value = _receipt(orch, pid)
    if (ent[KEY]["phase"] != "ACTIVE" or ent.get("fixups", -1) < value["revision"]
            or ent.get("published_head") != value["head"]
            or ent.get("accepted_head") is not None or ent.get("review_observation") is not None):
        _fail("ACTIVE_IDENTITY_INVALID")
    if "verify_refresh" in value:
        previous_ref = value["verify_refresh"]["previous"]
        previous = _read_receipt(orch, pid, previous_ref)
        if (previous_ref["phase"] != "ACTIVE" or previous["target"] != value["merge_base"]
                or previous["head"] != value["head"] or previous["revision"] >= value["revision"]
                or previous["repository"] != value["repository"]):
            _fail("VERIFY_REFRESH_CHANGED")
    feedback = orch._load_feedback(pid, value["revision"], role="base_reconciliation")
    if (feedback.get("source") != "base_reconciliation" or feedback.get("reviewed_head") != value["head"]
            or feedback.get("findings") != _feedback(value)):
        _fail("FEEDBACK_CHANGED")
    return value


def starting_blocked_replan(orch: Any, pid: str) -> bool:
    """A new correction supersedes the old terminal verdict exactly once."""
    entry = orch.entry(pid)
    ref, record = entry.get(KEY), entry.get("execution")
    if (not isinstance(ref, dict) or not isinstance(record, dict)
            or entry.get("stage") != "REPLAN" or record.get("stage") not in ("REPLAN", "BLOCKER")
            or ref.get("source_attempt_id") != record.get("id")):
        return False
    value = active(orch, pid)
    wt = orch.wt(pid)
    if (value is None or "blocked_replan" not in value or entry["fixups"] != value["revision"]
            or entry.get("active_blocker") is not None or record != publication.read_audit(orch, pid, record["id"])
            or not _prepared(wt, value) or _live_pr(orch, pid, wt, value["head"]) != value["repository"]):
        _fail("CHECKPOINT_INVALID")
    return True


def _candidate_paths(wt: Path, target: str) -> set[str]:
    return (_paths(wt, "diff", "--no-renames", "--name-only", "-z", target, "--")
            | _paths(wt, "diff", "--cached", "--no-renames", "--name-only", "-z", target, "--")
            | _paths(wt, "ls-files", "-z", "--others", "--exclude-standard"))


def modified_paths(orch: Any, pid: str, wt: Path) -> set[str]:
    from .engine import modified_paths as normal
    value = check_candidate(orch, pid, wt)
    return normal(wt, orch.config["base_branch"]) if value is None else _candidate_paths(wt, value["target"])


def check_candidate(orch: Any, pid: str, wt: Path, *, resolved: bool = False) -> dict | None:
    from .engine import git, run
    value = active(orch, pid)
    if value is None:
        return None
    _require_worktree(orch, pid, wt)
    if git(wt, "rev-parse", "HEAD") != value["head"]:
        _fail("HEAD_CHANGED")
    if resolved:
        # Check the *working* candidate; the index may still contain the
        # original staged conflict markers until orchestrator publication.
        result = run(["git", "diff", "--check", "--no-ext-diff", value["target"], "--"],
                     wt, timeout=120, check=False)
        if result.returncode:
            _fail("UNRESOLVED_OR_INVALID_DIFF")
    return value


def stage_for_verify(orch: Any, pid: str, wt: Path) -> None:
    """Stage before the independent VERIFY baseline, never after qualification."""
    from .engine import git
    if check_candidate(orch, pid, wt) is not None:
        runner_lock.require(orch.state_dir)
        git(wt, "add", "--all")


def diff_valid(wt: Path, target: str) -> bool:
    from .engine import run
    return run(["git", "diff", "--check", "--no-ext-diff", target, "--"],
               wt, timeout=120, check=False).returncode == 0


def finish(orch: Any, pid: str, head: str) -> None:
    ent = orch.entry(pid)
    if KEY in ent:
        ref = ent.pop(KEY)
        ent.setdefault("base_reconciliation_history", []).append({**ref, "published_head": head})


def review_context(orch: Any, pid: str, wt: Path, sources: list[dict]) -> str:
    """Bind independent review to both original PR and concurrent base obligations."""
    ent = orch.entry(pid)
    history = ent.get("base_reconciliation_history")
    if history is None:
        return ""
    if not isinstance(history, list) or not history or not isinstance(history[-1], dict):
        _fail("HISTORY_INVALID")
    last = history[-1]
    if not publication.sha_valid(last.get("published_head")):
        _fail("HISTORY_INVALID")
    ref = {key: value for key, value in last.items() if key != "published_head"}
    value = _read_receipt(orch, pid, ref)
    head = ent.get("published_head")
    if (not publication.sha_valid(head) or not _ancestor(wt, last["published_head"], head)
            or not _ancestor(wt, value["target"], head)):
        _fail("HISTORY_HEAD_CHANGED")
    path = _path(orch, pid, value["source_attempt_id"])
    sources.append(source_entry("base_reconciliation", path, read_pinned(path, ref["pin"])))
    return (
        "BASE RECONCILIATION: independently inspect the original PR changes, concurrent base changes, "
        "and the reconciled candidate, including the listed conflicts. Verify no concurrent fix or "
        "original acceptance obligation was lost; compare against the pinned target, not merely "
        "the previous PR diff. Earlier review and CI do not qualify this HEAD. "
        + json.dumps({key: value[key] for key in ("head", "merge_base", "target", "conflicts")}, ensure_ascii=True)
    )


def publication_candidate(record: object) -> bool:
    return (isinstance(record, dict) and record.get("stage") == "PUBLISH"
            and isinstance(record.get("publication"), dict)
            and KEY in record["publication"])


def _commit_identity(wt: Path, intent: dict) -> None:
    from .engine import git
    sha, tree, parent, target = (intent.get(k) for k in ("head", "tree", "previous_head", "merge_parent"))
    if (not publication.sha_valid(sha) or not publication.sha_valid(tree)
            or not publication.sha_valid(parent) or not publication.sha_valid(target)
            or git(wt, "rev-parse", f"{sha}^{{tree}}") != tree
            or git(wt, "rev-list", "--parents", "-n", "1", sha).split() != [sha, parent, target]):
        _fail("COMMIT_IDENTITY_INVALID")


def complete_publication(orch: Any, pr: dict, record: dict) -> tuple[dict, str]:
    """Resume only the exact pre-journaled merge commit, including a lost push.

    Unlike ordinary publication, the new commit is created as an unattached
    object and its identity is persisted BEFORE changing the branch ref.
    """
    from .engine import git, run, require_clean, validate_paths
    pid = pr["id"]
    ent = orch.entry(pid)
    wt = orch.wt(pid)
    runner_lock.require(orch.state_dir)
    _require_worktree(orch, pid, wt)
    if not publication_candidate(record):
        _fail("PUBLICATION_INTENT_MISSING")
    intent = record["publication"]
    ref = intent[KEY]
    value = _read_receipt(orch, pid, ref)
    sha = intent.get("head")
    if (not publication.sha_valid(sha) or intent.get("previous_head") != value["head"]
            or intent.get("merge_parent") != value["target"]
            or intent.get("repository") != value["repository"]
            or intent.get("branch") != value["branch"] or intent.get("base") != value["base"]
            or intent.get("pr_number") != value["number"] or intent.get("pr_url") != value["url"]
            or record.get("worktree") != str(wt)
            or intent.get("staged_snapshot") != record.get("baseline")):
        _fail("PUBLICATION_INTENT_INVALID")
    if ent.get(KEY) != ref:
        history = ent.get("base_reconciliation_history", [])
        if (ent.get("stage") != "REVIEW" or ent.get("published_head") != sha
                or not isinstance(history, list) or not history
                or history[-1] != {**ref, "published_head": sha}):
            _fail("PUBLICATION_RECEIPT_CHANGED")
    elif ent.get("published_head") != value["head"]:
        _fail("PUBLICATION_HEAD_CHANGED")
    verify_id, _ = publication.verified_baseline(orch, pr, record)
    if intent.get("verify_attempt") != verify_id:
        _fail("PUBLICATION_VERIFY_CHANGED")
    _commit_identity(wt, intent)
    validate_paths(_paths(wt, "diff", "--no-renames", "--name-only", "-z",
                          value["target"], sha, "--"), pr["allowed_paths"])
    current = worktree_snapshot(wt, git)
    remote = publication.remote_head(wt, value["branch"], git)
    if remote not in (value["head"], sha):
        _fail("REMOTE_CHANGED")
    if current["head"] == value["head"]:
        if (remote != value["head"] or current != intent.get("staged_snapshot")
                or git(wt, "write-tree") != intent["tree"]
                or run(["git", "diff", "--quiet", "--no-ext-diff", "--"], wt,
                       timeout=120, check=False).returncode):
            _fail("PUBLICATION_STAGED_CANDIDATE_CHANGED")
        if _live_pr(orch, pid, wt, value["head"]) != value["repository"]:
            _fail("REMOTE_CHANGED")
        git(wt, "update-ref", "refs/heads/" + value["branch"], sha, value["head"])
    elif current["head"] != sha:
        _fail("HEAD_CHANGED")
    require_clean(wt)
    if git(wt, "rev-parse", "HEAD^{tree}") != intent["tree"]:
        _fail("COMMIT_IDENTITY_INVALID")
    if remote == value["head"]:
        if _live_pr(orch, pid, wt, value["head"]) != value["repository"]:
            _fail("REMOTE_CHANGED")
        # The new commit descends directly from the old remote HEAD. Never
        # use force-push, and never create or adopt a different PR.
        git(wt, "push", "--set-upstream", "origin", value["branch"])
    info = publication.confirm(wt, sha=sha, branch=value["branch"], base=value["base"],
                               number=value["number"], url=value["url"], prior_head=value["head"],
                               git_fn=git, run_fn=run)
    require_clean(wt)
    return info, sha


def publish(orch: Any, pr: dict, wt: Path) -> None:
    from .engine import git, run, validate_paths
    pid = pr["id"]
    runner_lock.require(orch.state_dir)
    value = check_candidate(orch, pid, wt, resolved=True)
    if value is None:
        _fail("RECEIPT_MISSING")
    ent = orch.entry(pid)
    record = ent.get("execution")
    if (not isinstance(record, dict) or record.get("stage") != "PUBLISH"
            or record.get("status") != "RUNNING" or record.get("publication") is not None):
        _fail("PUBLICATION_ATTEMPT_INVALID")
    verify_id, baseline = publication.verified_baseline(orch, pr, record)
    if baseline != worktree_snapshot(wt, git):
        _fail("PUBLICATION_VERIFY_CHANGED")
    validate_paths(_candidate_paths(wt, value["target"]), pr["allowed_paths"])
    if _live_pr(orch, pid, wt, value["head"]) != value["repository"]:
        _fail("REMOTE_CHANGED")
    if baseline != worktree_snapshot(wt, git):
        _fail("PUBLICATION_VERIFY_CHANGED")
    # VERIFY qualified the staged candidate. Do not stage or alter it here.
    tree = git(wt, "write-tree")
    if (git(wt, "ls-files", "--others", "--exclude-standard")
            or not publication.sha_valid(tree) or not _paths(
            wt, "diff", "--no-renames", "--name-only", "-z", value["target"], tree, "--")
            or run(["git", "diff", "--quiet", "--no-ext-diff", "--"], wt,
                   timeout=120, check=False).returncode):
        _fail("PUBLICATION_TREE_INVALID")
    validate_paths(_candidate_paths(wt, value["target"]), pr["allowed_paths"])
    staged = worktree_snapshot(wt, git)
    if staged != baseline:
        _fail("PUBLICATION_VERIFY_CHANGED")
    sha = git(wt, "commit-tree", tree, "-p", value["head"],
              "-p", value["target"], "-m", f"{pid}: reconcile {value['base']} at {value['target'][:12]}")
    intent = {
        "head": sha, "tree": tree, "branch": value["branch"], "base": value["base"],
        "repository": value["repository"], "verify_attempt": verify_id,
        "previous_head": value["head"], "merge_parent": value["target"],
        "pr_number": value["number"], "pr_url": value["url"], "staged_snapshot": staged,
        KEY: ent[KEY],
    }
    _commit_identity(wt, intent)
    orch._update_attempt(pid, publication=intent)
    info, sha = complete_publication(orch, pr, record)
    ent.update(pr_number=info["number"], pr_url=info["url"], published_head=sha)
    finish(orch, pid, sha)
    orch.transition(pid, "REVIEW", "published reconciled head " + sha[:12])
    print(f"[{pid}] Reconciled candidate published; fresh independent review and CI required.")
