"""Bounded, no-follow inspection of local workflow state and journals.

Diagnostic reads are not a replacement for locked recovery/verification.
Never open prompt, coding report, log or worktree payloads here.
Detailed review diagnostics alone read a bounded, attempt-associated structured
response to display its verdict and summary; never display its corrective plan.
"""
from __future__ import annotations

import json
import os
import re
import stat
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Iterator

from .pr_identifiers import validate_pr_identifier
from .prompt_artifacts import MAX_INPUT_BYTES, fingerprint, valid_fingerprint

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


def _safe_pr_identifier(value: object) -> str | None:
    """Return an unchanged valid logical PR ID, or None without echoing input."""
    try:
        return validate_pr_identifier(value)
    except (TypeError, ValueError):
        return None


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


def _read_bytes(fd: int, name: str, limit: int) -> bytes:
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
    return data


def _read_json(fd: int, name: str, limit: int) -> object:
    return json.loads(_read_bytes(fd, name, limit).decode("utf-8"))


def _read_relative(directory: Path, parts: tuple[str, ...], limit: int) -> bytes:
    """Read a derived path without following any child symlink or special file."""
    if not parts or any(part in ("", ".", "..") or "/" in part or "\0" in part for part in parts):
        raise ValueError("unsafe diagnostic path")
    with ExitStack() as stack:
        fd = stack.enter_context(_open_root(directory))
        for part in parts[:-1]:
            fd = os.open(part, _DIR_FLAGS, dir_fd=fd)
            stack.callback(os.close, fd)
        return _read_bytes(fd, parts[-1], limit)


def _artifact_label(pid: str, entry: dict) -> str:
    validate_pr_identifier(pid)
    if not any(key in entry for key in ("branch", "worktree_name", "artifacts_name")):
        return pid
    label = entry.get("artifacts_name")
    if (not isinstance(label, str) or not re.fullmatch(re.escape(pid) + r"-force-[0-9]{8}", label)
            or entry.get("worktree_name") != label or entry.get("branch") != "prflow/" + label):
        raise ValueError("invalid artifact label")
    return label


def _latest_review(entry: dict) -> dict | None:
    rows = entry.get("step_results")
    if not isinstance(rows, list) or not rows:
        rows = [entry.get("last_step_result")]
    for row in reversed(rows):
        if (isinstance(row, dict) and row.get("stage") == "REVIEW"
                and row.get("step") == "review" and row.get("execution_status") == "SUCCEEDED"
                and (row.get("functional_outcome"), row.get("verdict")) in (
                    ("POSITIVE", "PASS"), ("NEGATIVE", "CHANGES_REQUIRED"), ("BLOCKED", "STOP"))):
            return row
    return None


def _legacy_review_phase(directory: Path, label: str, pid: str, aid: str, record: dict) -> str:
    """Derive the phase from the old journal's pinned prompt manifest, not mtime."""
    prompt = record.get("prompt_input")
    if not isinstance(prompt, dict):
        raise ValueError("legacy prompt manifest missing")
    parts = ("inputs", label, aid + ".manifest.json")
    pin = {"sha256": prompt.get("manifest_sha256"), "size_bytes": prompt.get("manifest_size_bytes")}
    if not valid_fingerprint(pin):
        raise ValueError("legacy prompt manifest pin invalid")
    raw = _read_relative(directory, parts, MAX_INPUT_BYTES)
    if fingerprint(raw) != pin:
        raise ValueError("legacy prompt manifest digest mismatch")
    manifest = json.loads(raw)
    if (not isinstance(manifest, dict) or manifest.get("pr_id") != pid or manifest.get("attempt_id") != aid
            or manifest.get("stage") != "REVIEW"):
        raise ValueError("legacy prompt manifest identity invalid")
    phase = manifest.get("phase")
    if not isinstance(phase, str) or not re.fullmatch(r"review-[0-9]+", phase):
        raise ValueError("legacy review phase invalid")
    return phase


def _review_response(directory: Path, label: str, pid: str, aid: str, record: dict) -> tuple[bytes, Path, str]:
    base = ("artifacts", label)
    response = record.get("structured_response")
    observation = record.get("review_observation")
    if response is not None:
        if (not isinstance(response, dict) or not isinstance(response.get("phase"), str)
                or not re.fullmatch(r"review-[0-9]+", response["phase"])
                or not valid_fingerprint(response.get("pin"))):
            raise ValueError("invalid structured response reference")
        parts = (*base, "review-attempts", aid, "response.json")
        raw = _read_relative(directory, parts, MAX_INPUT_BYTES)
        if fingerprint(raw) != response["pin"]:
            raise ValueError("structured response digest mismatch")
        return raw, directory.absolute().joinpath(*parts), "attempt-pinned"
    if observation is not None:
        if (not isinstance(observation, dict) or observation.get("attempt_id") != aid
                or not valid_fingerprint(observation.get("pin"))):
            raise ValueError("invalid review decision reference")
        decision_parts = (*base, "review-decisions", aid + ".json")
        raw = _read_relative(directory, decision_parts, MAX_INPUT_BYTES)
        if fingerprint(raw) != observation["pin"]:
            raise ValueError("review decision digest mismatch")
        return raw, directory.absolute().joinpath(*decision_parts), "attempt-pinned decision"
    phase = _legacy_review_phase(directory, label, pid, aid, record)
    attempt_parts = (*base, "review-attempts", aid, phase + ".json")
    try:
        raw = _read_relative(directory, attempt_parts, MAX_INPUT_BYTES)
    except FileNotFoundError:
        # Older versions wrote directly to the PR artifact directory. That
        # phase file may have been replaced by another attempt: label it.
        legacy_parts = (*base, phase + ".json")
        raw = _read_relative(directory, legacy_parts, MAX_INPUT_BYTES)
        return raw, directory.absolute().joinpath(*legacy_parts), "legacy phase file; unpinned, may have been replaced"
    return raw, directory.absolute().joinpath(*attempt_parts), "legacy attempt file; unpinned"


def review_response_details(directory: Path | None, pid: str, entry: dict) -> list[str]:
    """Display the last recorded reviewer verdict and safely located response.

    A later CI/plan/coding attempt must not hide the last review. Missing or
    inconsistent evidence is reported, not replaced by an older verdict/file.
    """
    lines: list[str] = []
    if directory is not None:
        try:
            root = directory.absolute() / "artifacts" / _artifact_label(pid, entry)
            lines.extend([f"  Artifact directory: {safe_text(root, limit=4096)}",
                          f"  Planning attempts directory: {safe_text(root / 'plan-attempts', limit=4096)}",
                          f"  Review attempts directory: {safe_text(root / 'review-attempts', limit=4096)}"])
        except ValueError:
            lines.append("  Artifact directory: INVALID (unsafe saved label)")
    row = _latest_review(entry)
    if row is None:
        return [*lines, "  Last review: N/A (no recorded reviewer verdict)"]
    aid, verdict = row.get("attempt_id"), row["verdict"]
    lines.extend([f"  Last review verdict: {verdict}", f"  Last review attempt: {safe_text(aid)}"])
    try:
        label = _artifact_label(pid, entry)
        if directory is None or not isinstance(aid, str) or not re.fullmatch(re.escape(pid) + r"-[0-9]{8,}", aid):
            raise ValueError("invalid or unavailable attempt identity")
        record = json.loads(_read_relative(directory, ("attempts", pid, aid + ".json"), MAX_JOURNAL_BYTES))
        if (not isinstance(record, dict) or record.get("pr_id") != pid or record.get("id") != aid
                or record.get("stage") != "REVIEW" or record.get("step_result") != row):
            raise ValueError("review journal mismatch")
        raw, path, provenance = _review_response(directory, label, pid, aid, record)
        data = json.loads(raw)
        legacy_fields = {"verdict", "summary", "plan_markdown"}
        if (not isinstance(data, dict) or set(data) not in (legacy_fields, legacy_fields | {"findings"})
                or data.get("verdict") != verdict or not isinstance(data.get("summary"), str)
                or not data["summary"].strip() or not isinstance(data.get("plan_markdown"), str)):
            raise ValueError("review response mismatch")
        if "findings" in data:
            # Reuse the live contract for the new response shape; legacy
            # diagnostic-only evidence retains its existing compatibility.
            from .engine import OutcomeBlocked, StopWorkflow, validate_review
            try:
                validate_review(data)
            except OutcomeBlocked:
                # STOP is a valid review response, not malformed evidence.
                pass
            except StopWorkflow as exc:
                raise ValueError("review response mismatch") from exc
        baseline = record.get("baseline")
        if isinstance(baseline, dict) and isinstance(baseline.get("head"), str):
            lines.append(f"  Last reviewed HEAD: {safe_text(baseline['head'])}")
        lines.extend([f"  Last review summary: {safe_text(data['summary'], limit=4096)}",
                      f"  Last review response: {safe_text(path, limit=4096)}",
                      f"  Last review response evidence: {provenance} (local diagnostic only)"])
    except (OSError, ValueError, TypeError, RecursionError):
        lines.extend(["  Last review summary: unavailable (missing, invalid or unsafe response evidence)",
                      "  Last review response: unavailable; inspect the private PR artifact directory"])
    return lines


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
            valid_pr_identifier = True
            if parts == ("attempts",):
                valid_pr_identifier = _safe_pr_identifier(name) is not None
            label = safe_text(name) if valid_pr_identifier else "INVALID (saved PR identifier)"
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
                       and valid_pr_identifier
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
