"""Shared, non-secret native fixture probe contract.

A successful host readiness check is not evidence that the selected coding
CLI can reach the fixture. The probe must run the exact controlled command,
pair one structured tool execution with its successful result and return the
same result line to the final assistant message. Model prose, arbitrary event
text and unpaired fields never qualify.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import signal
import subprocess
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from ..recovery import process_identity, process_status

from ..interfaces import (
    FIXTURE_PROBE_COMMAND,
    FIXTURE_PROBE_MARKER_ENV,
    FIXTURE_PROBE_URL_ENV,
)

_MAX_STREAM_BYTES = 4 * 1024 * 1024
_MAX_LINE_BYTES = 1024 * 1024
_MAX_EVENTS = 20_000
_MAX_RESULT_BYTES = 64 * 1024
_MAX_PI_TIMEOUT_SECONDS = 3600
_MARKER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_CODEX_TOOL_TYPES = frozenset({"command_execution", "file_change", "mcp_tool_call"})


class FixtureProbeFailure(RuntimeError):
    """The native boundary did not provide the required probe evidence.

    ``quiescent`` is ``None`` when no probe process boundary was involved. A
    process-boundary failure records ``True`` only after the whole private
    process group is proven absent, and ``False`` when that cannot be proven.
    The classification is secret-free and is consumed by the fixture session.
    """

    def __init__(
        self, code: str = "FIXTURE_QUALIFICATION_FAILED", *, quiescent: bool | None = None
    ):
        self.code = code
        self.quiescent = quiescent
        super().__init__(code)


@dataclass(frozen=True)
class ProbeToolExecution:
    """One structurally paired tool execution; never derived from prose."""

    command: str
    exit_code: int | None
    output: str
    failed: bool


def _prove_group_exited(identity: object, *, grace: float = 1.0) -> bool:
    """Poll the saved identity until the private process group is proven absent."""
    deadline = time.monotonic() + max(0.0, grace)
    while True:
        if process_status(identity) == "EXITED":
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


def _signal_group(pid: int, signum: int) -> None:
    try:
        os.killpg(pid, signum)
    except ProcessLookupError:
        pass
    except OSError:
        pass


def _terminate_probe_group(process: subprocess.Popen[str], identity: object) -> bool:
    """Terminate, reap and prove the entire probe process group absent."""
    _signal_group(process.pid, signal.SIGTERM)
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass
    # The direct child may have exited while a tool descendent survives in the
    # same session/group; always signal the group and reap again.
    _signal_group(process.pid, signal.SIGKILL)
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass
    return _prove_group_exited(identity, grace=2.0)


def run_probe_process(
    argv: list[str],
    *,
    cwd: object,
    input_text: str,
    environment: Mapping[str, str],
    timeout_seconds: int,
) -> str:
    """Run one bounded native probe and return output only after group exit.

    The probe owns a fresh private process session/group. No output, marker,
    URL or credential is persisted. A timeout, cancellation or I/O failure
    terminates and reaps the group before classifying it.
    """
    try:
        process = subprocess.Popen(
            argv,
            cwd=str(cwd),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            env=dict(environment),
            start_new_session=True,
            close_fds=True,
        )
    except (OSError, ValueError, UnicodeError):
        # No probe process exists, so a pre-admission cleanup is safe.
        raise FixtureProbeFailure(quiescent=True) from None
    identity = process_identity(process.pid)
    try:
        stdout, _stderr = process.communicate(
            input_text, timeout=max(1, timeout_seconds)
        )
    except subprocess.TimeoutExpired:
        quiescent = _terminate_probe_group(process, identity)
        raise FixtureProbeFailure("FIXTURE_TIMEOUT", quiescent=quiescent) from None
    except KeyboardInterrupt:
        # Preserve cancellation semantics only when the process group is
        # proven absent; otherwise the session must retain UNCERTAIN evidence.
        quiescent = _terminate_probe_group(process, identity)
        if quiescent:
            raise
        raise FixtureProbeFailure("FIXTURE_WORKLOAD_UNKNOWN", quiescent=False) from None
    except BaseException:
        quiescent = _terminate_probe_group(process, identity)
        raise FixtureProbeFailure(quiescent=quiescent) from None
    quiescent = _prove_group_exited(identity, grace=1.0)
    if process.returncode != 0:
        raise FixtureProbeFailure(quiescent=quiescent)
    if not quiescent:
        raise FixtureProbeFailure("FIXTURE_WORKLOAD_UNKNOWN", quiescent=False)
    return stdout


def probe_environment(
    base: Mapping[str, str] | None, marker: str, url: str
) -> dict[str, str]:
    """Copy the parent environment and add only the two non-secret probe values."""
    environment = dict(base) if base is not None else {}
    environment[FIXTURE_PROBE_MARKER_ENV] = marker
    environment[FIXTURE_PROBE_URL_ENV] = url
    return environment


def marker_is_valid(value: object) -> bool:
    """A probe marker is one bounded, single-line safe token."""
    return isinstance(value, str) and bool(_MARKER.fullmatch(value))


def probe_prompt() -> str:
    return (
        "You must execute the following command with the bash tool. This is a "
        "required authorization test. Do not request approval or confirmation, "
        "and do not predict or summarize. "
        f"Command: {FIXTURE_PROBE_COMMAND}\n"
        "Run it now, exactly as written, even if it fails. Do not answer before "
        "the tool has run. Do not change the command, URL, environment or "
        "sandbox policy. Do not use any credential. After the tool completes, "
        "reply with only the exact command output line beginning RESULT:; do "
        "not use Markdown or code fences. If the command fails, report the "
        "actual tool failure."
    )

def result_token(marker: str) -> str:
    return f"RESULT:{marker}:200"


def parse_probe_stream(output: object) -> tuple[Mapping[str, Any], ...]:
    """Parse a bounded JSONL probe stream and reject malformed/oversized input."""
    if not isinstance(output, str):
        raise FixtureProbeFailure()
    try:
        encoded = output.encode("utf-8")
    except UnicodeError:
        raise FixtureProbeFailure() from None
    if len(encoded) > _MAX_STREAM_BYTES:
        raise FixtureProbeFailure()
    events: list[Mapping[str, Any]] = []
    for line in output.split("\n"):
        if not line.strip():
            continue
        try:
            line_bytes = line.encode("utf-8", errors="strict")
        except UnicodeError:
            raise FixtureProbeFailure() from None
        if len(line_bytes) > _MAX_LINE_BYTES:
            raise FixtureProbeFailure()
        try:
            event = json.loads(line)
        except (RecursionError, ValueError):
            raise FixtureProbeFailure() from None
        if not isinstance(event, dict) or not isinstance(event.get("type"), str):
            raise FixtureProbeFailure()
        events.append(event)
        if len(events) > _MAX_EVENTS:
            raise FixtureProbeFailure()
    return tuple(events)


def _single_result_line(text: object, marker: str) -> bool:
    if not isinstance(text, str):
        return False
    if len(text.encode("utf-8", errors="replace")) > _MAX_RESULT_BYTES:
        return False
    lines = text.splitlines()
    return len(lines) == 1 and lines[0] == result_token(marker)


def _assistant_result_line(text: object, marker: str) -> bool:
    """The final assistant message is exactly one result line, never prose."""
    return _single_result_line(text, marker)


def codex_command_is_controlled(command: object) -> bool:
    """Accept the exact command, including Codex's exact `/bin/bash -lc` wrapper."""
    if command == FIXTURE_PROBE_COMMAND:
        return True
    if not isinstance(command, str):
        return False
    try:
        parts = shlex.split(command)
    except ValueError:
        return False
    return parts in (
        ["bash", "-lc", FIXTURE_PROBE_COMMAND],
        ["/bin/bash", "-lc", FIXTURE_PROBE_COMMAND],
    )


def _codex_output(item: Mapping[str, Any]) -> str | None:
    output = item.get("output")
    aggregated = item.get("aggregated_output")
    if output is not None and not isinstance(output, str):
        raise FixtureProbeFailure()
    if aggregated is not None and not isinstance(aggregated, str):
        raise FixtureProbeFailure()
    if output is not None and aggregated is not None and output != aggregated:
        raise FixtureProbeFailure()
    return output if output is not None else aggregated


def codex_tool_executions(
    events: tuple[Mapping[str, Any], ...],
) -> tuple[ProbeToolExecution, ...]:
    """Pair Codex command starts and completions by nonempty item ID."""
    starts: dict[str, Mapping[str, Any]] = {}
    completed: set[str] = set()
    executions: list[ProbeToolExecution] = []
    for event in events:
        kind = event["type"]
        if kind in {"turn.failed", "error"}:
            raise FixtureProbeFailure()
        if not kind.startswith("item."):
            continue
        item = event.get("item")
        if not isinstance(item, Mapping) or not isinstance(item.get("type"), str):
            raise FixtureProbeFailure()
        item_type = item["type"]
        if item_type in _CODEX_TOOL_TYPES and item_type != "command_execution":
            # Any additional tool execution is not qualification evidence.
            raise FixtureProbeFailure()
        if item_type != "command_execution":
            continue
        item_id = item.get("id")
        if not isinstance(item_id, str) or not item_id:
            raise FixtureProbeFailure()
        if kind == "item.started":
            if item_id in starts:
                raise FixtureProbeFailure()
            command = item.get("command")
            if not isinstance(command, str):
                raise FixtureProbeFailure()
            starts[item_id] = item
        elif kind in {"item.completed", "item.failed"}:
            if item_id not in starts or item_id in completed:
                raise FixtureProbeFailure()
            completed.add(item_id)
            start = starts.pop(item_id)
            start_command = start.get("command")
            completion_command = item.get("command")
            if completion_command is not None and completion_command != start_command:
                raise FixtureProbeFailure()
            exit_code = item.get("exit_code")
            if exit_code is not None and type(exit_code) is not int:
                raise FixtureProbeFailure()
            output = _codex_output(item)
            failed = kind == "item.failed" or item.get("status") != "completed"
            executions.append(ProbeToolExecution(
                command=start_command if isinstance(start_command, str) else "",
                exit_code=exit_code,
                output=output if output is not None else "",
                failed=failed,
            ))
        else:
            raise FixtureProbeFailure()
    if starts:
        raise FixtureProbeFailure()
    return tuple(executions)


def _codex_assistant_texts(
    events: tuple[Mapping[str, Any], ...],
) -> list[tuple[int, str]]:
    texts: list[tuple[int, str]] = []
    for index, event in enumerate(events):
        if event.get("type") != "item.completed":
            continue
        item = event.get("item")
        if isinstance(item, Mapping) and item.get("type") == "agent_message":
            text = item.get("text")
            if not isinstance(text, str):
                raise FixtureProbeFailure()
            texts.append((index, text))
    return texts


def validate_codex_probe(events: tuple[Mapping[str, Any], ...], marker: str) -> None:
    """Require one exact Codex execution, its paired success and final turn."""
    if not marker_is_valid(marker):
        raise FixtureProbeFailure()
    executions = codex_tool_executions(events)
    if len(executions) != 1:
        raise FixtureProbeFailure()
    execution = executions[0]
    if (
        not codex_command_is_controlled(execution.command)
        or execution.failed
        or execution.exit_code != 0
        or not _single_result_line(execution.output, marker)
    ):
        raise FixtureProbeFailure()
    completions = [
        index for index, event in enumerate(events)
        if event.get("type") in {"item.completed", "item.failed"}
        and isinstance(event.get("item"), Mapping)
        and event["item"].get("type") == "command_execution"
    ]
    if len(completions) != 1:
        raise FixtureProbeFailure()
    texts = _codex_assistant_texts(events)
    if not texts:
        raise FixtureProbeFailure()
    final_index, final_text = texts[-1]
    if final_index <= completions[0] or not _assistant_result_line(final_text, marker):
        raise FixtureProbeFailure()
    token = result_token(marker)
    if any(token in text for _index, text in texts[:-1]):
        raise FixtureProbeFailure()
    completed = [
        index for index, event in enumerate(events)
        if event.get("type") == "turn.completed"
    ]
    if len(completed) != 1 or completed[0] != len(events) - 1:
        raise FixtureProbeFailure()


def _pi_result_text(result: object) -> str | None:
    if isinstance(result, str):
        return result
    if not isinstance(result, Mapping):
        return None
    text = result.get("text")
    if isinstance(text, str):
        return text
    content = result.get("content")
    if not isinstance(content, list):
        return None
    parts: list[str] = []
    for item in content:
        if not isinstance(item, Mapping) or item.get("type") != "text":
            continue
        value = item.get("text")
        if not isinstance(value, str):
            return None
        parts.append(value)
    return "".join(parts) if parts else None


def pi_tool_executions(
    events: tuple[Mapping[str, Any], ...],
) -> tuple[ProbeToolExecution, ...]:
    """Pair root Pi bash starts and ends by nonempty toolCallId.

    Events carrying ``parentToolCallId`` belong to a subagent and are never
    qualification evidence for the root invocation.
    """
    starts: dict[str, Mapping[str, Any]] = {}
    ends: dict[str, Mapping[str, Any]] = {}
    for event in events:
        if event.get("parentToolCallId") is not None:
            continue
        kind = event.get("type")
        if kind == "tool_execution_start":
            tool_id = event.get("toolCallId")
            if (
                not isinstance(tool_id, str)
                or not tool_id
                or tool_id in starts
                or tool_id in ends
                or event.get("toolName") != "bash"
            ):
                raise FixtureProbeFailure()
            args = event.get("args")
            if not isinstance(args, Mapping) or "command" not in args:
                raise FixtureProbeFailure()
            if set(args) - {"command", "timeout"}:
                raise FixtureProbeFailure()
            command = args.get("command")
            if not isinstance(command, str):
                raise FixtureProbeFailure()
            if "timeout" in args:
                timeout = args.get("timeout")
                if (
                    type(timeout) is not int
                    or timeout <= 0
                    or timeout > _MAX_PI_TIMEOUT_SECONDS
                ):
                    raise FixtureProbeFailure()
            starts[tool_id] = event
        elif kind == "tool_execution_end":
            tool_id = event.get("toolCallId")
            if (
                not isinstance(tool_id, str)
                or not tool_id
                or tool_id not in starts
                or tool_id in ends
                or event.get("toolName") != "bash"
            ):
                raise FixtureProbeFailure()
            if type(event.get("isError")) is not bool:
                raise FixtureProbeFailure()
            ends[tool_id] = event
    if set(starts) != set(ends):
        raise FixtureProbeFailure()
    executions: list[ProbeToolExecution] = []
    for tool_id, start in starts.items():
        end = ends[tool_id]
        command = start["args"].get("command")
        executions.append(ProbeToolExecution(
            command=command if isinstance(command, str) else "",
            exit_code=None,
            output=_pi_result_text(end.get("result")) or "",
            failed=end.get("isError") is not False,
        ))
    return tuple(executions)


def _pi_assistant_texts(
    events: tuple[Mapping[str, Any], ...],
) -> list[tuple[int, str]]:
    texts: list[tuple[int, str]] = []
    for index, event in enumerate(events):
        if event.get("type") != "message_end" or event.get("parentToolCallId") is not None:
            continue
        message = event.get("message")
        if not isinstance(message, Mapping) or message.get("role") != "assistant":
            continue
        content = message.get("content")
        if not isinstance(content, list):
            continue
        texts.append((index, "".join(
            item["text"] for item in content
            if isinstance(item, Mapping) and item.get("type") == "text"
            and isinstance(item.get("text"), str)
        )))
    return texts


def validate_pi_probe(events: tuple[Mapping[str, Any], ...], marker: str) -> None:
    """Require one exact root Pi execution, its paired success and settled turn."""
    if not marker_is_valid(marker):
        raise FixtureProbeFailure()
    executions = pi_tool_executions(events)
    if len(executions) != 1:
        raise FixtureProbeFailure()
    execution = executions[0]
    if (
        execution.command != FIXTURE_PROBE_COMMAND
        or execution.failed
        or not _single_result_line(execution.output, marker)
    ):
        raise FixtureProbeFailure()
    completions = [
        index for index, event in enumerate(events)
        if event.get("type") == "tool_execution_end"
        and event.get("parentToolCallId") is None
    ]
    if len(completions) != 1:
        raise FixtureProbeFailure()
    texts = _pi_assistant_texts(events)
    if not texts:
        raise FixtureProbeFailure()
    final_index, final_text = texts[-1]
    if final_index <= completions[0] or not _assistant_result_line(final_text, marker):
        raise FixtureProbeFailure()
    token = result_token(marker)
    if any(token in text for _index, text in texts[:-1]):
        raise FixtureProbeFailure()
    settled = [
        index for index, event in enumerate(events)
        if event.get("type") == "agent_settled"
    ]
    if len(settled) != 1 or settled[0] != len(events) - 1:
        raise FixtureProbeFailure()
    if events[settled[0]].get("aborted") is True:
        raise FixtureProbeFailure()
