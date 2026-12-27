"""Deterministic, fail-closed recovery evidence for interrupted PR attempts.

Only metadata and cryptographic digests are persisted; no source content,
model prompts, environment variables or credentials are written here.
"""
from __future__ import annotations

import hashlib
import os
import re
import stat
from pathlib import Path
from typing import Callable


class RecoveryError(RuntimeError):
    """Recovery cannot safely infer the previous invocation's outcome."""


def file_digest(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as stream:
        while block := stream.read(1024 * 1024):
            h.update(block)
    return h.hexdigest()


def worktree_snapshot(worktree: Path, git_fn: Callable) -> dict:
    """Fingerprint tracked edits, staged files and untracked files, without following symlinks."""
    head = git_fn(worktree, "rev-parse", "HEAD")
    porcelain = git_fn(worktree, "status", "--porcelain", "--untracked-files=all")
    changed = git_fn(worktree, "ls-files", "-z", "--modified", "--others", "--exclude-standard")
    staged = git_fn(worktree, "diff", "--cached", "--name-only", "-z")
    paths = sorted(set(filter(None, changed.split("\0") + staged.split("\0"))))
    return changed_snapshot(worktree, head, porcelain, paths)


def changed_snapshot(worktree: Path, head: str, porcelain: str, paths: list[str]) -> dict:
    """The same byte-level fingerprint used by saved worktree baselines."""
    if len(paths) > 50000:
        raise RecoveryError("RECOVERY_TOO_MANY_CHANGED_FILES")
    digest = hashlib.sha256()
    for name in paths:
        if name.startswith("/") or ".." in Path(name).parts or "\0" in name:
            raise RecoveryError("RECOVERY_UNSAFE_PATH")
        path = worktree / name
        # Parent symlinks must never let a recovery fingerprint read outside
        # its worktree, even when the final path component is regular.
        try:
            path.resolve(strict=False).relative_to(worktree.resolve(strict=True))
        except (OSError, ValueError):
            raise RecoveryError("RECOVERY_PATH_ESCAPES_WORKTREE") from None
        digest.update(name.encode("utf-8", errors="surrogateescape") + b"\0")
        try:
            metadata = path.lstat()
        except FileNotFoundError:
            digest.update(b"DELETED")
            continue
        if stat.S_ISLNK(metadata.st_mode):
            digest.update(b"SYMLINK" + os.readlink(path).encode("utf-8", errors="surrogateescape"))
        elif stat.S_ISREG(metadata.st_mode):
            digest.update(b"FILE" + bytes.fromhex(file_digest(path)))
        else:
            raise RecoveryError("RECOVERY_UNSUPPORTED_FILE_TYPE")
    # Include porcelain for renames / mode changes not visible in content digest.
    digest.update(porcelain.encode("utf-8", errors="surrogateescape"))
    return {
        "head": head,
        "dirty": bool(porcelain.strip()),
        "fingerprint": digest.hexdigest(),
        "path_count": len(paths),
    }


def process_identity(pid: int) -> dict:
    """Bind a PID to one Linux boot/process start to avoid PID reuse confusion."""
    value: dict = {"pid": pid, "boot_id": None, "start_ticks": None}
    if type(pid) is not int or pid <= 0:
        return value
    try:
        value["boot_id"] = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        statline = Path(f"/proc/{pid}/stat").read_text()
        # comm may contain spaces and ')' characters.
        value["start_ticks"] = statline.rsplit(") ", 1)[1].split()[19]
    except (OSError, IndexError, ValueError):
        pass
    return value


def process_status(identity: object) -> str:
    """ACTIVE, EXITED, or UNKNOWN: UNKNOWN always requires a hard stop."""
    if not isinstance(identity, dict):
        return "UNKNOWN"
    pid = identity.get("pid")
    if type(pid) is not int or pid <= 0:
        return "UNKNOWN"
    if not identity.get("boot_id") or not identity.get("start_ticks"):
        return "UNKNOWN"
    try:
        stat_path = Path(f"/proc/{pid}/stat")
        if not stat_path.exists():
            # A child may outlive its session leader. Pi starts a new
            # process session/group; never resume while that group survives.
            try:
                os.killpg(pid, 0)
            except ProcessLookupError:
                return "EXITED"
            except (PermissionError, OSError):
                return "UNKNOWN"
            return "ACTIVE"
        current = process_identity(pid)
    except (OSError, ValueError):
        return "UNKNOWN"
    if current.get("boot_id") is None or current.get("start_ticks") is None:
        return "UNKNOWN"
    if (current["boot_id"], current["start_ticks"]) != (
        identity["boot_id"], identity["start_ticks"]
    ):
        return "EXITED"
    return "ACTIVE"


def validate_attempt(record: object, pid: str) -> dict:
    """Reject corrupt/foreign/malformed saved attempt evidence before recovery."""
    if not isinstance(record, dict) or record.get("pr_id") != pid:
        raise RecoveryError("RECOVERY_ATTEMPT_INVALID")
    if record.get("status") not in {"RUNNING", "SUCCEEDED", "FAILED", "INTERRUPTED", "RECOVERED", "SUPERSEDED"}:
        raise RecoveryError("RECOVERY_STATUS_INVALID")
    if not isinstance(record.get("stage"), str):
        raise RecoveryError("RECOVERY_STAGE_INVALID")
    attempt_id = record.get("id")
    if not isinstance(attempt_id, str) or not attempt_id.startswith(pid + "-"):
        raise RecoveryError("RECOVERY_ATTEMPT_ID_INVALID")
    return record


def preflight_retry_candidate(entry: dict) -> bool:
    """Offline hint only; never substitutes for the locked evidence checks."""
    record = entry.get("execution")
    return (
        isinstance(record, dict)
        and record.get("status") == "FAILED"
        and record.get("reason_code") == "ADAPTER_PREFLIGHT_FAILED"
        and record.get("stage") in ("PLAN", "REPLAN", "CODE", "CODE_FIXUP", "REVIEW", "BLOCKER")
        and entry.get("stage") in ("STOPPED", record.get("stage"))
    )


# Completed commands and incomplete checks have distinct evidence contracts.
VERIFY_RETRY_CODES = frozenset({"VERIFY_CHECK_UNCLASSIFIED", "VERIFY_ENVIRONMENT_FAILURE"})


def incomplete_check_index(entry: dict) -> int | None:
    """Offline hint only. A bare runner failure is never enough to retry."""
    record = entry.get("execution")
    if (not isinstance(record, dict) or record.get("stage") != "VERIFY"
            or record.get("status") != "FAILED" or entry.get("stage") not in ("STOPPED", "VERIFY")
            or record.get("fixture_ids") or record.get("fixture_operation") is not None
            or entry.get("superseded_by") or entry.get("base_reconciliation") is not None):
        return None
    reason = record.get("reason_code")
    if reason == "VERIFY_CHECK_TIMEOUT":
        failure = record.get("verify_failure")
        if (isinstance(failure, dict) and failure.get("reason") == reason
                and type(failure.get("index")) is int and failure["index"] >= 0
                and failure.get("exit_code", False) is None and "metadata" in failure
                and record.get("launch_state") == "LAUNCHED" and record.get("process")):
            return failure["index"]
    if reason == "VERIFY_RUNNER_FAILED" and "verify_failure" not in record:
        # Original runners only identified the failed check in the stop detail.
        history = entry.get("history")
        if not isinstance(history, list) or not history or not isinstance(history[-1], dict):
            return None
        if entry["stage"] == "VERIFY":
            if (len(history) < 2 or history[-1].get("from") != "STOPPED"
                    or history[-1].get("to") != "VERIFY"
                    or history[-1].get("reason") != f"RECOVERY_VERIFY_RETRY: {record.get('id')}"):
                return None
            history = history[:-1]
        stop = history[-1]
        if isinstance(stop, dict) and stop.get("from") == "VERIFY" and stop.get("to") == "STOPPED":
            match = re.match(r"(?:StepExecutionError: )?VERIFY_RUNNER_FAILED: CHECK-([0-9]{1,9}) "
                             r"\(roadmap Checks\[\1\]\) exit_code=N/A; ", str(stop.get("reason")))
            if match:
                return int(match[1])
    return None


def verification_retry_candidate(entry: dict) -> bool:
    """Offline candidate detection; locked recovery must verify the evidence."""
    record = entry.get("execution")
    return (
        isinstance(record, dict)
        and record.get("status") == "FAILED"
        and record.get("stage") == "VERIFY"
        and isinstance(record.get("reason_code"), str)
        and (record["reason_code"] in VERIFY_RETRY_CODES or incomplete_check_index(entry) is not None)
        and entry.get("stage") in ("STOPPED", "VERIFY")
    )


PUBLISH_RECOVERY_CODES = frozenset({
    "PUBLISHED_SHA_OR_BASE_MISMATCH", "PUBLISH_CONFIRMATION_TIMEOUT",
    "PUBLISH_CONFIRMATION_UNAVAILABLE", "PUBLISH_CREATE_UNCONFIRMED",
})


def initial_publication_retry_candidate(entry: dict) -> bool:
    """Only an unbound initial publication stopped before any commit/push intent."""
    record = entry.get("execution")
    return (
        isinstance(record, dict) and record.get("status") == "FAILED"
        and record.get("stage") == "PUBLISH"
        and record.get("reason_code") == "PUBLISH_PR_IDENTITY_MISMATCH"
        and "publication" not in record
        and all(entry.get(key) is None for key in ("pr_number", "pr_url", "published_head"))
        and entry.get("stage") in ("STOPPED", "PUBLISH")
    )


def publication_recovery_candidate(entry: dict) -> bool:
    if initial_publication_retry_candidate(entry):
        return True
    record = entry.get("execution")
    return (
        isinstance(record, dict) and record.get("status") == "FAILED"
        and record.get("stage") == "PUBLISH"
        and isinstance(record.get("reason_code"), str)
        and record["reason_code"] in PUBLISH_RECOVERY_CODES
        and entry.get("stage") in ("STOPPED", "PUBLISH")
    )
