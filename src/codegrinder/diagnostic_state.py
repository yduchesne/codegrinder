"""Bounded, no-follow inspection of local workflow state and journals.

Diagnostic reads are not a replacement for locked recovery/verification.
Never open prompt, report, log, worktree, or other artifact payloads here.
"""
from __future__ import annotations

import json
import os
import re
import stat
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from .pr_identifiers import validate_pr_identifier

MAX_STATE_BYTES = 16 * 1024 * 1024
MAX_JOURNAL_BYTES = 1024 * 1024
MAX_DIRECTORY_ENTRIES = 500
MAX_INVENTORY_ENTRIES = 1000
# Root files have depth one; attempt journals have depth three. Worktree
# children and unknown directories are deliberately never traversed.
_MANAGED_DIRECTORIES = frozenset({
    "attempts", "artifacts", "inputs", "logs", "prompts", "guide-inputs", "overrides", "worktrees",
})
_EXPECTED = {
    "state.json": "file", "runner.lock": "file",
    **{name: "directory" for name in sorted(_MANAGED_DIRECTORIES)},
}
_ATTEMPT_STATUS = frozenset({"RUNNING", "SUCCEEDED", "FAILED", "INTERRUPTED", "RECOVERED", "SUPERSEDED"})
_STAGES = frozenset({"PLAN", "CODE", "VERIFY", "PUBLISH", "WAIT_CI", "REVIEW", "REPLAN",
                     "CODE_FIXUP", "FIXUP", "WAIT_MERGE", "DONE", "STOPPED", "BLOCKED", "BLOCKER"})
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_NONBLOCK


def safe_text(value: object, *, limit: int = 512) -> str:
    """Display bounded scalar metadata, never arbitrary nested payloads."""
    if value is None:
        return "N/A"
    if not isinstance(value, (str, int, bool, Path)):
        return "INVALID (not scalar)"
    text = str(value)
    return "".join(c if c.isprintable() else ascii(c)[1:-1] for c in text[:limit]) + (
        "..." if len(text) > limit else ""
    )


def _error_code(value: object) -> str:
    if isinstance(value, str):
        match = re.match(r"[A-Z][A-Z0-9_]{1,79}(?=:|\s|$)", value.removeprefix("StopWorkflow: ").removeprefix("StepExecutionError: "))
        if match:
            return match[0]
    return "N/A" if value is None else "REDACTED (unstructured reason)"


@contextmanager
def _open_root(directory: Path) -> Iterator[int]:
    fd = os.open(directory, _DIR_FLAGS)
    try:
        yield fd
    finally:
        os.close(fd)


def _read_json(fd: int, name: str, limit: int) -> object:
    child = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    with os.fdopen(child, "rb") as reader:
        info = os.fstat(reader.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("not a regular file")
        if info.st_size > limit:
            raise ValueError("file exceeds size limit")
        data = reader.read(limit + 1)
        if len(data) > limit:
            raise ValueError("file exceeds size limit")
        if not data:
            raise ValueError("empty file")
    return json.loads(data.decode("utf-8"))


def _read_state(directory: Path | None) -> tuple[dict | None, str]:
    if directory is None:
        return None, "N/A (no repository or roadmap)"
    try:
        with _open_root(directory) as fd:
            state = _read_json(fd, "state.json", MAX_STATE_BYTES)
    except FileNotFoundError:
        return None, "NOT_STARTED"
    except (OSError, UnicodeError, ValueError, RecursionError):
        return None, "INVALID (state unreadable, unsafe, malformed or oversized)"
    if not isinstance(state, dict) or not isinstance(state.get("prs"), dict):
        return None, "INVALID (state structure)"
    if any(not isinstance(k, str) or not isinstance(v, dict)
           for k, v in state["prs"].items()):
        return None, "INVALID (PR entries)"
    return state, "PRESENT"


def _kind(info: os.stat_result) -> str:
    if stat.S_ISLNK(info.st_mode):
        return "symlink"
    if stat.S_ISDIR(info.st_mode):
        return "directory"
    if stat.S_ISREG(info.st_mode):
        return "file"
    return "special file"


def _directory_items(fd: int) -> list[tuple[str, os.stat_result | None]] | None:
    """Omit an over-limit directory instead of showing a nondeterministic subset."""
    items: list[tuple[str, os.stat_result | None]] = []
    with os.scandir(fd) as entries:
        for entry in entries:
            if len(items) >= MAX_DIRECTORY_ENTRIES:
                return None
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError:
                info = None
            items.append((entry.name, info))
    return sorted(items, key=lambda item: item[0])


def _journal_summary(fd: int, name: str, pid: str) -> str:
    try:
        validate_pr_identifier(pid)
        record = _read_json(fd, name, MAX_JOURNAL_BYTES)
        if not isinstance(record, dict):
            raise ValueError("invalid journal")
        attempt = record.get("id")
        status = record.get("status")
        stage = record.get("stage")
        if (record.get("pr_id") != pid or not isinstance(attempt, str)
                or not re.fullmatch(re.escape(pid) + r"-[0-9]{8,}", attempt)
                or name != attempt + ".json" or status not in _ATTEMPT_STATUS
                or stage not in _STAGES):
            raise ValueError("invalid journal identity")
        recovery = record.get("recovery")
        decision = recovery.get("decision") if isinstance(recovery, dict) else None
        reason = recovery.get("reason") if isinstance(recovery, dict) else record.get("reason_code")
        return (f"Journal: stage={stage} status={status} recovery={safe_text(decision)} "
                f"reason={_error_code(reason)} (saved; not reverified)")
    except (OSError, UnicodeError, ValueError, TypeError, RecursionError):
        return "Journal: INVALID (unreadable, unsafe, malformed or oversized)"


def describe_state_inventory(directory: Path | None, *, details: bool) -> list[str]:
    """Report expected and observed paths, with a bounded managed-tree inventory."""
    lines = ["  State directory layout (expected and observed)"]
    if directory is None:
        return [*lines, "    N/A (no repository or roadmap)"]
    remaining = MAX_INVENTORY_ENTRIES

    def walk(fd: int, parts: tuple[str, ...], *, depth: int) -> None:
        nonlocal remaining
        items = _directory_items(fd)
        indent = "    " + "  " * depth
        if items is None:
            lines.append(f"{indent}TRUNCATED (directory exceeds {MAX_DIRECTORY_ENTRIES} entries)")
            return
        if not parts:
            observed = {name for name, _ in items}
            for name in sorted(_EXPECTED.keys() - observed):
                lines.append(f"{indent}{name}: MISSING (expected {_EXPECTED[name]})")
        for name, info in items:
            if remaining <= 0:
                return
            remaining -= 1
            label = safe_text(name)
            if info is None:
                lines.append(f"{indent}{label}: UNREADABLE (entry changed or inaccessible)")
                continue
            kind = _kind(info)
            expected = _EXPECTED.get(name) if not parts else None
            if kind == "symlink":
                suffix = "SYMLINK (not followed)"
            elif expected is not None and kind != expected:
                suffix = f"INVALID (expected {expected}, found {kind})"
            else:
                suffix = f"{kind.upper()} (present)"
            if details and kind == "file":
                suffix += f", {info.st_size} bytes"
            if not parts and expected is None:
                suffix += ", unexpected path"
            lines.append(f"{indent}{label}: {suffix}")
            if not details:
                continue
            if len(parts) == 2 and parts[0] == "attempts" and kind == "file" and name.endswith(".json"):
                lines.append(f"{indent}  {_journal_summary(fd, name, parts[1])}")
            # Only managed roots, with at most two more levels. In particular
            # do not enter a worktree or arbitrary directory in the state root.
            child_parts = (*parts, name)
            descend = (kind == "directory" and depth < 2
                       and child_parts[0] in _MANAGED_DIRECTORIES
                       and not (child_parts[0] == "worktrees" and depth >= 1))
            if descend:
                try:
                    child = os.open(name, _DIR_FLAGS, dir_fd=fd)
                    try:
                        walk(child, child_parts, depth=depth + 1)
                    finally:
                        os.close(child)
                except OSError:
                    lines.append(f"{indent}  UNREADABLE (directory changed or inaccessible)")
    try:
        with _open_root(directory) as fd:
            walk(fd, (), depth=0)
    except FileNotFoundError:
        lines.append("    Directory: MISSING (workflow not initialized)")
        lines.extend(f"    {name}: MISSING (expected {kind})" for name, kind in sorted(_EXPECTED.items()))
    except OSError:
        lines.append("    Directory: INVALID (unreadable or not a real directory)")
    if remaining <= 0:
        lines.append(f"    TRUNCATED (inventory limit {MAX_INVENTORY_ENTRIES} entries reached)")
    if details:
        lines.append("  Inventory scope: managed paths to depth 3; worktree source trees and symlinks not followed.")
        lines.append("  Artifact bodies, raw logs, manifests and transcripts are not read.")
    return lines
