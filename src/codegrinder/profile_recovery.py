"""Explicitly preserve untracked LLVM profile output after a pre-staging scope stop."""
from __future__ import annotations

import fnmatch
import json
import os
import re
import stat
from pathlib import Path
from typing import Any

from . import base_reconciliation, publication, runner_lock
from .prompt_artifacts import fingerprint, json_bytes, read_pinned, write_once
from .recovery import file_digest, worktree_snapshot

KEY = "pending_profile_quarantine"
REASON = "PROFILE_QUARANTINE_ADMITTED"
_NAME = re.compile(r"(?:[A-Za-z0-9_.-]+/)*default_[0-9]+_[0-9]+_[0-9]+\.profraw")


def _require(ok: bool) -> None:
    if not ok:
        raise ValueError("PROFILE_QUARANTINE_REFUSED: preserve the files and inspect scope, PR and VERIFY evidence")


def paths(reason: object) -> list[str]:
    if not isinstance(reason, str):
        return []
    message = reason.removeprefix("StopWorkflow: ")
    if not message.startswith("SCOPE_VIOLATION: "):
        return []
    names = message.removeprefix("SCOPE_VIOLATION: ").split(", ")
    if (names != sorted(set(names)) or any(not _NAME.fullmatch(name) or ".." in Path(name).parts
                                            or str(Path(name)) != name for name in names)):
        return []
    return names


def _pin(path: Path) -> dict:
    info = path.lstat()
    _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and path.resolve() == path)
    return {"sha256": file_digest(path), "size_bytes": info.st_size}


def _prove(orch: Any, pr: dict, record: dict, names: list[str]) -> tuple[str, list[str]]:
    from .engine import git, modified_paths, run

    pid = pr["id"]
    entry = orch.entry(pid)
    wt = orch.wt(pid)
    _require(bool(names) and record.get("status") == "FAILED" and record.get("stage") == "PUBLISH"
             and record.get("reason_code") == "SCOPE_VIOLATION" and "publication" not in record
             and base_reconciliation.KEY not in entry and entry.get("latest_verify_attempt") is not None
             and not entry.get("merge_requested") and not entry.get("accepted_head"))
    base_reconciliation._require_worktree(orch, pid, wt)
    base = orch.config["base_branch"]
    head = git(wt, "rev-parse", "HEAD")
    _require(head == entry.get("published_head") and type(entry.get("pr_number")) is int
             and isinstance(entry.get("pr_url"), str))
    publication.confirm(wt, sha=head, branch=orch._branch(pid), base=base, number=entry["pr_number"],
                        url=entry["pr_url"], prior_head=None, git_fn=git, run_fn=run)
    untracked = set(git(wt, "ls-files", "-z", "--others", "--exclude-standard").split("\0"))
    remaining = [name for name in names if name in untracked]
    forbidden = sorted(name for name in modified_paths(wt, base)
                       if not any(fnmatch.fnmatchcase(name, glob) for glob in pr["allowed_paths"]))
    _require(forbidden == remaining)

    def excluding_profiles(cwd: Path, *args: str) -> str:
        if args[0] in ("status", "ls-files", "diff"):
            return git(cwd, *args, "--", *(":(exclude,literal)" + name for name in names))
        return git(cwd, *args)

    candidate = worktree_snapshot(wt, excluding_profiles)
    verify, _ = publication.match_verified_snapshot(orch, pr, record, candidate)
    return verify, remaining


def _directory(orch: Any, pid: str, record: dict) -> Path:
    path = orch.artifact(pid) / ("profiles-" + record["id"])
    _require(path.resolve() == path and not path.is_relative_to(orch.wt(pid)))
    return path


def prepare(orch: Any, pr: dict, record: dict) -> dict:
    """Prove both snapshots and persist a manifest before moving any bytes."""
    from .engine import git
    from .recovery_runner import RecoveryCoordinator

    runner_lock.require(orch.state_dir)
    pid = pr["id"]
    entry = orch.entry(pid)
    _require(entry.get("stage") == "STOPPED" and KEY not in entry)
    RecoveryCoordinator(orch).validate_failed_publication(pr, record)
    names = paths(entry["stopped_reason"])
    verify, remaining = _prove(orch, pr, record, names)
    wt = orch.wt(pid)
    _require(remaining == names and worktree_snapshot(wt, git) == record["baseline"])
    folder = _directory(orch, pid, record)
    files = {name: _pin(wt / name) for name in names}
    _require(worktree_snapshot(wt, git) == record["baseline"])
    manifest = {"attempt": record["id"], "audit": fingerprint(json_bytes(record)), "verify": verify, "files": files}
    pin = write_once(folder / "manifest.json", json_bytes(manifest))
    return {"attempt": record["id"], "manifest": pin}


def finish(orch: Any, pr: dict, record: dict) -> None:
    """An interrupted rename leaves the pinned file at exactly one location."""
    from .engine import git, modified_paths, validate_paths

    runner_lock.require(orch.state_dir)
    pid = pr["id"]
    entry = orch.entry(pid)
    pending = entry[KEY]
    _require(isinstance(pending, dict) and len(entry["history"]) >= 2)
    stop, admission = entry["history"][-2:]
    _require(isinstance(admission, dict) and isinstance(stop, dict) and entry["stage"] == "PUBLISH" and admission.get(KEY) == pending
             and admission.get("reason") == REASON and admission.get("from") == "STOPPED"
             and admission.get("to") == "PUBLISH" and stop.get("from") == "PUBLISH"
             and stop.get("to") == "STOPPED" and pending.get("attempt") == record["id"])
    folder = _directory(orch, pid, record)
    names = paths(stop["reason"])
    manifest = json.loads(read_pinned(folder / "manifest.json", pending["manifest"]))
    verify, remaining = _prove(orch, pr, record, names)
    _require(isinstance(manifest, dict) and isinstance(manifest.get("files"), dict)
             and manifest.get("attempt") == record["id"] and manifest.get("audit") == fingerprint(json_bytes(record))
             and manifest.get("verify") == verify and sorted(manifest["files"]) == names)
    wt = orch.wt(pid)
    moves = []
    for index, name in enumerate(names):
        src, dst = wt / name, folder / f"{index}-{Path(name).name}"
        _require(src.resolve() == src and dst.resolve() == dst)
        if name in remaining:
            _require(not os.path.lexists(dst) and _pin(src) == manifest["files"][name])
            moves.append((src, dst, name))
        else:
            _require(not os.path.lexists(src) and _pin(dst) == manifest["files"][name])
    if len(remaining) == len(names):
        _require(worktree_snapshot(wt, git) == record["baseline"])
    for src, dst, name in moves:
        _require(not os.path.lexists(dst) and _pin(src) == manifest["files"][name])
        src.rename(dst)
        _require(_pin(dst) == manifest["files"][name])
    validate_paths(modified_paths(wt, orch.config["base_branch"]), pr["allowed_paths"])
    publication.match_verified_snapshot(orch, pr, record, worktree_snapshot(wt, git))
    print(f"[{pid}] Preserved {len(names)} coverage profile(s) in {folder}. Verified candidate restored.")
