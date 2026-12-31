"""Private observations for a completed coding turn followed by an empty diff.

Only a closed projection crosses into prompts or nested gate receipts. Tool
output and the final message are untrusted and can describe different things.
"""
from __future__ import annotations

import json
import re
from collections import deque
from pathlib import Path
from typing import Any

from . import publication
from .coding_reports import report_path, verified_report
from .interfaces import CodingResult
from .prompt_artifacts import fingerprint, json_bytes, read_snapshot

CODE = "NO_CHANGE"
MAX_BYTES = 8 * 1024 * 1024
MAX_EVENTS = 20_000
MAX_FAILURES = 4
CODEX_TOOLS = {"command_execution": "COMMAND", "file_change": "FILE_CHANGE", "mcp_tool_call": "MCP"}
PI_TOOLS = {"bash": "COMMAND", "write": "FILE_CHANGE", "edit": "FILE_CHANGE", "read": "READ"}
SIGNALS = {
    "MISSING_DIRECTORY": ("directory does not exist", "directory is missing", "missing directory",
                          "directory doesn't exist"),
    "PATH_NOT_FOUND": ("no such file or directory", "filenotfounderror", "enoent", "does not exist"),
    "PERMISSION_DENIED": ("permission denied", "operation not permitted", "eacces"),
    "READ_ONLY": ("read-only file system", "erofs"),
    "COMMAND_NOT_FOUND": ("command not found",),
    "DISK_FULL": ("no space left on device", "enospc"),
    "TIMEOUT": ("timed out", "timeout"),
    "CONNECTION_REFUSED": ("connection refused",),
    "PATCH_FAILED": ("patch failed", "failed to apply patch"),
}


def _signal(value: object) -> str:
    text = str(value)[:65536].lower()
    if re.search(r"/[`'\"]? (?:does not exist|is missing)\b", text):
        return "MISSING_DIRECTORY"
    return next((label for label, terms in SIGNALS.items() if any(term in text for term in terms)), "UNKNOWN")


def _stream(artifacts: Path, result: CodingResult, revision: int) -> bytes:
    path = report_path(artifacts, phase=result.phase, fixup_number=revision,
                       attempt_id=result.attempt_id or "").with_suffix("").with_suffix(".stdout")
    if path.resolve() != path or result.stdout_path != str(path):
        raise ValueError("NO_CHANGE_STREAM_PATH_INVALID")
    return read_snapshot(path, limit=MAX_BYTES)


def pin(artifacts: Path, result: CodingResult, revision: int) -> dict:
    """Pin at CODE completion. Diagnostic loss must never change coding success."""
    if (result.adapter in ("codex", "pi") and type(result.failed_tools) is int
            and result.failed_tools > 0 and result.attempt_id):
        try:
            return {"failed_tool_stream": fingerprint(_stream(artifacts, result, revision))}
        except (OSError, ValueError, RuntimeError):
            pass
    return {}


def _unique(pairs: list[tuple[str, object]]) -> dict:
    value = dict(pairs)
    if len(pairs) != len(value):
        raise ValueError("NO_CHANGE_DUPLICATE_FIELD")
    return value


def _failed_tools(raw: bytes, result: CodingResult) -> list[dict]:
    """Match every start to one terminal. Keep the last failures in terminal order."""
    if (any(type(n) is not int for n in (result.tool_calls, result.failed_tools, result.event_count))
            or not 0 < result.failed_tools <= result.tool_calls <= result.event_count <= MAX_EVENTS
            or result.adapter not in ("codex", "pi")):
        raise ValueError("NO_CHANGE_COUNTERS_INVALID")
    pending: dict[str, str] = {}
    seen: set[str] = set()
    events = failures = 0
    recent: deque[dict] = deque(maxlen=MAX_FAILURES)
    for line in raw.splitlines():
        if not line.strip():
            continue
        events += 1
        if events > result.event_count:
            raise ValueError("NO_CHANGE_EVENT_COUNT_INVALID")
        event = json.loads(line.decode("utf-8"), object_pairs_hook=_unique)
        kind = event["type"]
        if result.adapter == "codex":
            if kind not in ("item.started", "item.completed", "item.failed"):
                continue
            item = event["item"]
            if item["type"] not in CODEX_TOOLS:
                continue
            key, tool = item["id"], item["type"]
            start = kind == "item.started"
            failed = kind == "item.failed" or item.get("status") == "failed"
            output = (item.get("error"), item.get("aggregated_output"), event.get("error"))
            exit_code = item.get("exit_code")
            category = CODEX_TOOLS[tool]
        else:
            if kind not in ("tool_execution_start", "tool_execution_end"):
                continue
            key, tool = event["toolCallId"], event["toolName"]
            start = kind == "tool_execution_start"
            failed = event.get("isError") is True
            output = event.get("result")
            structured = output.get("structuredContent") if isinstance(output, dict) else None
            exit_code = structured.get("exit_code") if isinstance(structured, dict) else None
            category = PI_TOOLS.get(tool, "OTHER")
        if not isinstance(key, str) or not key or not isinstance(tool, str) or not tool:
            raise ValueError("NO_CHANGE_TOOL_ID_INVALID")
        if start:
            if key in seen:
                raise ValueError("NO_CHANGE_DUPLICATE_TOOL")
            pending[key] = tool
            seen.add(key)
        elif pending.pop(key, None) != tool:
            raise ValueError("NO_CHANGE_UNMATCHED_TOOL")
        elif failed:
            failures += 1
            recent.append({"tool": category, "tool_signal": _signal(output),
                           "exit_code": exit_code if type(exit_code) is int and -128 <= exit_code <= 255 else None})
    if (pending or events != result.event_count or len(seen) != result.tool_calls
            or failures != result.failed_tools):
        raise ValueError("NO_CHANGE_TOOL_COUNTS_INVALID")
    return list(recent)


def from_audit(directory: Path, pid: str, verify: dict, revision: int, audit: dict) -> dict:
    """Use the immediately preceding attempt, never a directory search or older successful turn."""
    if type(revision) is not int or revision < 0:
        raise ValueError("NO_CHANGE_REVISION_INVALID")
    seq = int(verify["id"].rsplit("-", 1)[1])
    aid = f"{pid}-{seq - 1:08d}"
    result = CodingResult(**audit["result"])
    phase, stage = ("fixup", "CODE_FIXUP") if revision else ("code", "CODE")
    if (verify["id"] != f"{pid}-{seq:08d}" or verify["pr_id"] != pid or verify["stage"] != "VERIFY"
            or result.attempt_id != aid or result.phase != phase or result.pr_id != pid
            or audit["pr_id"] != pid or audit["id"] != aid
            or audit["stage"] != stage or audit["stage_after"] != "VERIFY" or audit["status"] != "SUCCEEDED"
            or audit["step_result"]["verdict"] != "COMPLETED" or audit["step_result"]["attempt_id"] != aid
            or audit["step_result"]["execution_status"] != "SUCCEEDED"
            or audit["step_result"]["stage"] != stage or audit["step_result"]["step"] != "code"
            or audit["step_result"]["functional_outcome"] != "POSITIVE"
            or audit["worktree"] != verify["worktree"]):
        raise ValueError("NO_CHANGE_SOURCE_INVALID")
    if directory.resolve() != directory:
        raise ValueError("NO_CHANGE_DIRECTORY_INVALID")
    raw = _stream(directory, result, revision)
    if json_bytes(fingerprint(raw)) != json_bytes(audit["failed_tool_stream"]):
        raise ValueError("NO_CHANGE_STREAM_CHANGED")
    report = verified_report(result, directory, pr_id=pid, phase=phase, fixup_number=revision, attempt_id=aid)
    summary = {"coding_attempt_id": aid, "adapter": result.adapter, "tool_calls": result.tool_calls,
               "failed_tools": result.failed_tools, "report_signal": _signal(report),
               "failures": _failed_tools(raw, result)}
    return {"revision": revision, "coding_pin": fingerprint(json_bytes(audit)), "summary": summary}


def _evidence(orch: Any, pid: str, verify: dict, revision: int) -> tuple[dict, dict]:
    seq = int(verify["id"].rsplit("-", 1)[1])
    audit = publication.read_audit(orch, pid, f"{pid}-{seq - 1:08d}")
    return from_audit(orch.artifact(pid), pid, verify, revision, audit), audit


def observe(orch: Any, pid: str) -> None:
    """Bind the sanitized observation to VERIFY before it records the original stop."""
    try:
        entry = orch.entry(pid)
        result = entry["coding_results"][-1]
        if entry["execution"]["status"] != "RUNNING" or not result.get("failed_tools"):
            return
        evidence, audit = _evidence(orch, pid, entry["execution"], entry["fixups"])
        if entry["latest_coding_attempt"] != audit["id"] or result != audit["result"]:
            return
    except (AttributeError, IndexError, KeyError, OSError, RuntimeError, TypeError, ValueError):
        return
    orch._update_attempt(pid, no_change=evidence)


def validated(orch: Any, pid: str, verify: dict) -> dict:
    try:
        evidence, _ = _evidence(orch, pid, verify, verify["no_change"]["revision"])
        if json_bytes(evidence) == json_bytes(verify["no_change"]):
            return evidence
    except (AttributeError, IndexError, KeyError, OSError, RuntimeError, TypeError, ValueError):
        pass
    raise ValueError("NO_CHANGE_EVIDENCE_INVALID")
