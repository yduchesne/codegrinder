"""Shared, non-secret native fixture probe contract.

A successful host readiness check is not evidence that the selected coding
CLI can reach the fixture. The probe must run the exact controlled command,
pair one structured tool execution with its successful result and return the
same result line to the final assistant message. Model prose, arbitrary event
text and unpaired fields never qualify.
"""
from __future__ import annotations

import errno
import json
import os
import re
import selectors
import shlex
import signal
import subprocess
import time
from collections.abc import Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from enum import Enum, auto
from typing import IO, Any, Iterator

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
_PI_TOOL_EVENT_TYPES = frozenset({
    "tool_execution_start", "tool_execution_end", "tool_execution_update",
})
_PIPE_READ_BYTES = 64 * 1024


class ProbeFailureReason(Enum):
    """Only these fixed names can leave a failed native probe."""

    UNSPECIFIED = auto()
    LAUNCH_FAILED = auto()
    TIMEOUT = auto()
    OUTPUT_LIMIT = auto()
    CAPTURE_IO = auto()
    QUIESCENCE_UNPROVEN = auto()
    NONZERO_EXIT = auto()
    INVALID_UTF8 = auto()
    INVALID_STREAM = auto()
    INVALID_MARKER = auto()
    INVALID_TOOL_EVENTS = auto()
    NO_TOOL_EXECUTION = auto()
    MULTIPLE_TOOL_EXECUTIONS = auto()
    COMMAND_MISMATCH = auto()
    TOOL_FAILED = auto()
    INVALID_TOOL_RESULT = auto()
    INVALID_ASSISTANT_RESULT = auto()
    INVALID_TERMINAL = auto()


class FixtureProbeFailure(RuntimeError):
    """The native boundary did not provide the required probe evidence.

    ``quiescent`` is ``None`` when no probe process boundary was involved. A
    process-boundary failure records ``True`` only after the whole private
    process group is proven absent, and ``False`` when that cannot be proven.
    The classification is secret-free and is consumed by the fixture session.
    """

    def __init__(
        self, code: str = "FIXTURE_QUALIFICATION_FAILED", *, quiescent: bool | None = None,
        reason: ProbeFailureReason = ProbeFailureReason.UNSPECIFIED,
    ):
        self.code = code
        self.quiescent = quiescent
        self.reason = reason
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


def _terminate_probe_group(process: subprocess.Popen[bytes], identity: object) -> bool:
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


class _ProbeDeadline(Exception):
    """Internal pump signal: the deadline expired before all streams settled."""


class _ProbeStreamLimit(Exception):
    """Internal pump signal: one captured stream exceeded its fixed cap."""


class _ProbeCaptureIO(Exception):
    """Internal pump signal: a pipe failed outside normal EOF/EPIPE handling."""


class _ProbeObserverUnavailable(Exception):
    """Internal sentinel marking a disabled private observation callback."""


_PROBE_OBSERVER: ContextVar[object | None] = ContextVar(
    "codegrinder_fixture_probe_observer", default=None,
)
_PROBE_OBSERVER_DISABLED = object()


@contextmanager
def _observe_probe(observer: object | None) -> Iterator[None]:
    """Install a private, context-local observation callback for one probe.

    This hook is inactive unless a test explicitly installs it. Observer
    failures are swallowed and never alter argv, environment, process cleanup,
    return values or raised exceptions.
    """
    token = _PROBE_OBSERVER.set(observer)
    try:
        yield
    finally:
        _PROBE_OBSERVER.reset(token)


def _emit_probe(event: str, **fields: object) -> None:
    observer = _PROBE_OBSERVER.get()
    if observer is None or observer is _PROBE_OBSERVER_DISABLED:
        return
    try:
        callback = observer
        if not callable(callback):
            raise _ProbeObserverUnavailable()
        callback(event, fields)
    except BaseException:
        try:
            _PROBE_OBSERVER.set(_PROBE_OBSERVER_DISABLED)
        except BaseException:
            pass


def _close_pipe(pipe: IO[bytes] | None) -> None:
    if pipe is None:
        return
    try:
        pipe.close()
    except OSError:
        pass


def _pump_probe_pipes(
    process: subprocess.Popen[bytes], input_bytes: bytes, timeout_seconds: int
) -> bytes:
    """Deadline-bound concurrent pump retaining at most the fixed stdout cap.

    Both output pipes are drained in fixed-size reads and counted before any
    byte is kept. stdin is fed nonblocking and closed as soon as the controlled
    prompt is accepted. The caller owns process/group termination on failure.
    """
    selector = selectors.DefaultSelector()
    stdout = bytearray()
    stdout_bytes = 0
    stderr_bytes = 0
    pending = input_bytes
    offset = 0
    stdin_pipe = process.stdin
    stdout_pipe = process.stdout
    stderr_pipe = process.stderr
    if stdin_pipe is None or stdout_pipe is None or stderr_pipe is None:
        raise _ProbeCaptureIO()
    deadline = time.monotonic() + max(1, timeout_seconds)
    try:
        os.set_blocking(stdout_pipe.fileno(), False)
        os.set_blocking(stderr_pipe.fileno(), False)
        selector.register(stdout_pipe, selectors.EVENT_READ, "stdout")
        selector.register(stderr_pipe, selectors.EVENT_READ, "stderr")
        if pending:
            os.set_blocking(stdin_pipe.fileno(), False)
            selector.register(stdin_pipe, selectors.EVENT_WRITE, "stdin")
        else:
            _close_pipe(stdin_pipe)
            stdin_pipe = None
        while selector.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise _ProbeDeadline()
            ready = selector.select(remaining)
            if not ready:
                raise _ProbeDeadline()
            for key, _mask in ready:
                if key.data == "stdin":
                    try:
                        written = os.write(
                            key.fd, pending[offset:offset + _PIPE_READ_BYTES]
                        )
                    except BlockingIOError:
                        continue
                    except BrokenPipeError:
                        selector.unregister(key.fileobj)
                        _close_pipe(stdin_pipe)
                        stdin_pipe = None
                        continue
                    except OSError as exc:
                        if exc.errno != errno.EPIPE:
                            raise _ProbeCaptureIO() from None
                        selector.unregister(key.fileobj)
                        _close_pipe(stdin_pipe)
                        stdin_pipe = None
                        continue
                    offset += written
                    if offset >= len(pending):
                        selector.unregister(key.fileobj)
                        _close_pipe(stdin_pipe)
                        stdin_pipe = None
                    continue
                try:
                    chunk = os.read(key.fd, _PIPE_READ_BYTES)
                except BlockingIOError:
                    continue
                except OSError as exc:
                    if exc.errno != errno.EINTR:
                        raise _ProbeCaptureIO() from None
                    continue
                if not chunk:
                    selector.unregister(key.fileobj)
                    if key.data == "stdout":
                        _close_pipe(stdout_pipe)
                        stdout_pipe = None
                    else:
                        _close_pipe(stderr_pipe)
                        stderr_pipe = None
                    continue
                if key.data == "stdout":
                    if stdout_bytes + len(chunk) > _MAX_STREAM_BYTES:
                        raise _ProbeStreamLimit()
                    stdout.extend(chunk)
                    stdout_bytes += len(chunk)
                    _emit_probe("stdout", data=bytes(chunk))
                else:
                    if stderr_bytes + len(chunk) > _MAX_STREAM_BYTES:
                        raise _ProbeStreamLimit()
                    stderr_bytes += len(chunk)
        # All pipes reached EOF. The direct child must also have exited or the
        # deadline governs the remaining wait.
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise _ProbeDeadline()
        try:
            process.wait(timeout=remaining)
        except subprocess.TimeoutExpired:
            raise _ProbeDeadline() from None
        return bytes(stdout)
    finally:
        selector.close()
        _close_pipe(stdin_pipe)
        _close_pipe(stdout_pipe)
        _close_pipe(stderr_pipe)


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
    URL or credential is persisted. stdout and stderr are bounded while they
    are captured, never after an unbounded read. A timeout, cancellation, I/O
    failure or stream overflow terminates and reaps the group before
    classifying it.
    """
    try:
        input_bytes = input_text.encode("utf-8")
        process = subprocess.Popen(
            argv,
            cwd=str(cwd),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=dict(environment),
            start_new_session=True,
            close_fds=True,
        )
    except (OSError, ValueError, UnicodeError):
        # No probe process exists, so a pre-admission cleanup is safe.
        _emit_probe("spawn_failure", category="LAUNCH_FAILED")
        raise FixtureProbeFailure(quiescent=True, reason=ProbeFailureReason.LAUNCH_FAILED) from None
    _emit_probe("spawn_success")
    identity = process_identity(process.pid)
    try:
        stdout = _pump_probe_pipes(process, input_bytes, timeout_seconds)
    except _ProbeDeadline:
        _emit_probe("pump_failure", category="TIMEOUT")
        quiescent = _terminate_probe_group(process, identity)
        _emit_probe("quiescence", proven=quiescent)
        raise FixtureProbeFailure("FIXTURE_TIMEOUT", quiescent=quiescent, reason=ProbeFailureReason.TIMEOUT) from None
    except _ProbeStreamLimit:
        _emit_probe("pump_failure", category="OVERFLOW")
        quiescent = _terminate_probe_group(process, identity)
        _emit_probe("quiescence", proven=quiescent)
        raise FixtureProbeFailure(quiescent=quiescent, reason=ProbeFailureReason.OUTPUT_LIMIT) from None
    except _ProbeCaptureIO:
        _emit_probe("pump_failure", category="CAPTURE_IO")
        quiescent = _terminate_probe_group(process, identity)
        _emit_probe("quiescence", proven=quiescent)
        raise FixtureProbeFailure(quiescent=quiescent, reason=ProbeFailureReason.CAPTURE_IO) from None
    except KeyboardInterrupt:
        _emit_probe("pump_failure", category="INTERRUPTED")
        # Preserve cancellation semantics only when the process group is
        # proven absent; otherwise the session must retain UNCERTAIN evidence.
        quiescent = _terminate_probe_group(process, identity)
        _emit_probe("quiescence", proven=quiescent)
        if quiescent:
            raise
        raise FixtureProbeFailure("FIXTURE_WORKLOAD_UNKNOWN", quiescent=False, reason=ProbeFailureReason.QUIESCENCE_UNPROVEN) from None
    except BaseException:
        _emit_probe("pump_failure", category="CAPTURE_IO")
        quiescent = _terminate_probe_group(process, identity)
        _emit_probe("quiescence", proven=quiescent)
        raise FixtureProbeFailure(quiescent=quiescent, reason=ProbeFailureReason.CAPTURE_IO) from None
    _emit_probe("pump_completed", output_bytes=len(stdout))
    _emit_probe("child_returned", returncode=process.returncode)
    quiescent = _prove_group_exited(identity, grace=1.0)
    _emit_probe("quiescence", proven=quiescent)
    if process.returncode != 0:
        _emit_probe(
            "nonzero_exit", returncode=process.returncode,
            output_bytes=len(stdout),
        )
        raise FixtureProbeFailure(quiescent=quiescent, reason=ProbeFailureReason.NONZERO_EXIT)
    if not quiescent:
        raise FixtureProbeFailure("FIXTURE_WORKLOAD_UNKNOWN", quiescent=False, reason=ProbeFailureReason.QUIESCENCE_UNPROVEN)
    try:
        text = stdout.decode("utf-8")
    except UnicodeDecodeError:
        _emit_probe("decode_failure")
        raise FixtureProbeFailure(quiescent=quiescent, reason=ProbeFailureReason.INVALID_UTF8) from None
    _emit_probe("decode_success")
    return text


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
        raise FixtureProbeFailure(reason=ProbeFailureReason.INVALID_STREAM)
    try:
        encoded = output.encode("utf-8")
    except UnicodeError:
        raise FixtureProbeFailure(reason=ProbeFailureReason.INVALID_STREAM) from None
    if len(encoded) > _MAX_STREAM_BYTES:
        raise FixtureProbeFailure(reason=ProbeFailureReason.INVALID_STREAM)
    events: list[Mapping[str, Any]] = []
    for line in output.split("\n"):
        if not line.strip():
            continue
        try:
            line_bytes = line.encode("utf-8", errors="strict")
        except UnicodeError:
            raise FixtureProbeFailure(reason=ProbeFailureReason.INVALID_STREAM) from None
        if len(line_bytes) > _MAX_LINE_BYTES:
            raise FixtureProbeFailure(reason=ProbeFailureReason.INVALID_STREAM)
        try:
            event = json.loads(line)
        except (RecursionError, ValueError):
            raise FixtureProbeFailure(reason=ProbeFailureReason.INVALID_STREAM) from None
        if not isinstance(event, dict) or not isinstance(event.get("type"), str):
            raise FixtureProbeFailure(reason=ProbeFailureReason.INVALID_STREAM)
        events.append(event)
        if len(events) > _MAX_EVENTS:
            raise FixtureProbeFailure(reason=ProbeFailureReason.INVALID_STREAM)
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
        raise FixtureProbeFailure(reason=ProbeFailureReason.INVALID_TOOL_EVENTS)
    if aggregated is not None and not isinstance(aggregated, str):
        raise FixtureProbeFailure(reason=ProbeFailureReason.INVALID_TOOL_EVENTS)
    if output is not None and aggregated is not None and output != aggregated:
        raise FixtureProbeFailure(reason=ProbeFailureReason.INVALID_TOOL_EVENTS)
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
            raise FixtureProbeFailure(reason=ProbeFailureReason.INVALID_TERMINAL)
        if not kind.startswith("item."):
            continue
        item = event.get("item")
        if not isinstance(item, Mapping) or not isinstance(item.get("type"), str):
            raise FixtureProbeFailure(reason=ProbeFailureReason.INVALID_TOOL_EVENTS)
        item_type = item["type"]
        if item_type in _CODEX_TOOL_TYPES and item_type != "command_execution":
            # Any additional tool execution is not qualification evidence.
            raise FixtureProbeFailure(reason=ProbeFailureReason.INVALID_TOOL_EVENTS)
        if item_type != "command_execution":
            continue
        item_id = item.get("id")
        if not isinstance(item_id, str) or not item_id:
            raise FixtureProbeFailure(reason=ProbeFailureReason.INVALID_TOOL_EVENTS)
        if kind == "item.started":
            if item_id in starts:
                raise FixtureProbeFailure(reason=ProbeFailureReason.INVALID_TOOL_EVENTS)
            command = item.get("command")
            if not isinstance(command, str):
                raise FixtureProbeFailure(reason=ProbeFailureReason.INVALID_TOOL_EVENTS)
            starts[item_id] = item
        elif kind in {"item.completed", "item.failed"}:
            if item_id not in starts or item_id in completed:
                raise FixtureProbeFailure(reason=ProbeFailureReason.INVALID_TOOL_EVENTS)
            completed.add(item_id)
            start = starts.pop(item_id)
            start_command = start.get("command")
            completion_command = item.get("command")
            if completion_command is not None and completion_command != start_command:
                raise FixtureProbeFailure(reason=ProbeFailureReason.INVALID_TOOL_EVENTS)
            exit_code = item.get("exit_code")
            if exit_code is not None and type(exit_code) is not int:
                raise FixtureProbeFailure(reason=ProbeFailureReason.INVALID_TOOL_EVENTS)
            output = _codex_output(item)
            failed = kind == "item.failed" or item.get("status") != "completed"
            executions.append(ProbeToolExecution(
                command=start_command if isinstance(start_command, str) else "",
                exit_code=exit_code,
                output=output if output is not None else "",
                failed=failed,
            ))
        else:
            raise FixtureProbeFailure(reason=ProbeFailureReason.INVALID_TOOL_EVENTS)
    if starts:
        raise FixtureProbeFailure(reason=ProbeFailureReason.INVALID_TOOL_EVENTS)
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
                raise FixtureProbeFailure(reason=ProbeFailureReason.INVALID_ASSISTANT_RESULT)
            texts.append((index, text))
    return texts


def validate_codex_probe(events: tuple[Mapping[str, Any], ...], marker: str) -> None:
    """Require one exact Codex execution, its paired success and final turn."""
    if not marker_is_valid(marker):
        raise FixtureProbeFailure(reason=ProbeFailureReason.INVALID_MARKER)
    executions = codex_tool_executions(events)
    if not executions:
        raise FixtureProbeFailure(reason=ProbeFailureReason.NO_TOOL_EXECUTION)
    if len(executions) != 1:
        raise FixtureProbeFailure(reason=ProbeFailureReason.MULTIPLE_TOOL_EXECUTIONS)
    execution = executions[0]
    if not codex_command_is_controlled(execution.command):
        raise FixtureProbeFailure(reason=ProbeFailureReason.COMMAND_MISMATCH)
    if execution.failed or execution.exit_code != 0:
        raise FixtureProbeFailure(reason=ProbeFailureReason.TOOL_FAILED)
    if not _single_result_line(execution.output, marker):
        raise FixtureProbeFailure(reason=ProbeFailureReason.INVALID_TOOL_RESULT)
    completions = [
        index for index, event in enumerate(events)
        if event.get("type") in {"item.completed", "item.failed"}
        and isinstance(event.get("item"), Mapping)
        and event["item"].get("type") == "command_execution"
    ]
    if len(completions) != 1:
        raise FixtureProbeFailure(reason=ProbeFailureReason.INVALID_TOOL_EVENTS)
    texts = _codex_assistant_texts(events)
    if not texts:
        raise FixtureProbeFailure(reason=ProbeFailureReason.INVALID_ASSISTANT_RESULT)
    final_index, final_text = texts[-1]
    if final_index <= completions[0] or not _assistant_result_line(final_text, marker):
        raise FixtureProbeFailure(reason=ProbeFailureReason.INVALID_ASSISTANT_RESULT)
    token = result_token(marker)
    if any(token in text for _index, text in texts[:-1]):
        raise FixtureProbeFailure(reason=ProbeFailureReason.INVALID_ASSISTANT_RESULT)
    completed = [
        index for index, event in enumerate(events)
        if event.get("type") == "turn.completed"
    ]
    if len(completed) != 1 or completed[0] != len(events) - 1:
        raise FixtureProbeFailure(reason=ProbeFailureReason.INVALID_TERMINAL)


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


def _pi_tool_arguments(args: object) -> Mapping[str, Any]:
    """Validate the exact controlled bash arguments shared by Pi events.

    Pi includes the optional ``timeout`` tool argument even when the model
    omits it (``null``). An absent key and ``null`` mean the same omitted
    timeout; a present numeric timeout remains bounded. Any other shape or
    extra argument is not controlled evidence.
    """
    if not isinstance(args, Mapping) or "command" not in args:
        raise FixtureProbeFailure(reason=ProbeFailureReason.INVALID_TOOL_EVENTS)
    if set(args) - {"command", "timeout"}:
        raise FixtureProbeFailure(reason=ProbeFailureReason.INVALID_TOOL_EVENTS)
    if not isinstance(args.get("command"), str):
        raise FixtureProbeFailure(reason=ProbeFailureReason.INVALID_TOOL_EVENTS)
    timeout = args.get("timeout")
    if timeout is not None and (
        type(timeout) is not int
        or timeout <= 0
        or timeout > _MAX_PI_TIMEOUT_SECONDS
    ):
        raise FixtureProbeFailure(reason=ProbeFailureReason.INVALID_TOOL_EVENTS)
    return args


def _pi_timeout(args: Mapping[str, Any]) -> int | None:
    """Normalize an absent and an explicit ``null`` timeout to the same value."""
    return args.get("timeout")


def pi_tool_executions(
    events: tuple[Mapping[str, Any], ...],
) -> tuple[ProbeToolExecution, ...]:
    """Pair root Pi bash starts, updates and ends by nonempty toolCallId.

    Any tool execution event carrying ``parentToolCallId`` belongs to a
    subagent. Qualification requires exactly one controlled root execution, so
    such an event is rejected rather than silently discarded.

    ``tool_execution_start``, ``tool_execution_update`` and
    ``tool_execution_end`` form one ordered root-call state. A streaming update
    is admitted only while the single started call is still active and only
    when it repeats the start's exact identity, tool name and controlled
    arguments. Update payloads never supply success evidence.
    """
    starts: dict[str, Mapping[str, Any]] = {}
    ends: dict[str, Mapping[str, Any]] = {}
    for event in events:
        kind = event.get("type")
        if kind in _PI_TOOL_EVENT_TYPES and event.get("parentToolCallId") is not None:
            raise FixtureProbeFailure(reason=ProbeFailureReason.INVALID_TOOL_EVENTS)
        if event.get("parentToolCallId") is not None:
            continue
        if kind == "tool_execution_start":
            tool_id = event.get("toolCallId")
            if (
                not isinstance(tool_id, str)
                or not tool_id
                or tool_id in starts
                or tool_id in ends
                or event.get("toolName") != "bash"
            ):
                raise FixtureProbeFailure(reason=ProbeFailureReason.INVALID_TOOL_EVENTS)
            starts[tool_id] = event
            _pi_tool_arguments(event.get("args"))
        elif kind == "tool_execution_update":
            tool_id = event.get("toolCallId")
            if (
                not isinstance(tool_id, str)
                or not tool_id
                or tool_id not in starts
                or tool_id in ends
                or len(starts) != 1
                or event.get("toolName") != "bash"
            ):
                raise FixtureProbeFailure(reason=ProbeFailureReason.INVALID_TOOL_EVENTS)
            start = starts[tool_id]
            start_args = _pi_tool_arguments(start.get("args"))
            update_args = _pi_tool_arguments(event.get("args"))
            if (
                update_args.get("command") != start_args.get("command")
                or _pi_timeout(update_args) != _pi_timeout(start_args)
            ):
                raise FixtureProbeFailure(reason=ProbeFailureReason.INVALID_TOOL_EVENTS)
        elif kind == "tool_execution_end":
            tool_id = event.get("toolCallId")
            if (
                not isinstance(tool_id, str)
                or not tool_id
                or tool_id not in starts
                or tool_id in ends
                or event.get("toolName") != "bash"
            ):
                raise FixtureProbeFailure(reason=ProbeFailureReason.INVALID_TOOL_EVENTS)
            if type(event.get("isError")) is not bool:
                raise FixtureProbeFailure(reason=ProbeFailureReason.INVALID_TOOL_EVENTS)
            ends[tool_id] = event
    if set(starts) != set(ends):
        raise FixtureProbeFailure(reason=ProbeFailureReason.INVALID_TOOL_EVENTS)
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
        raise FixtureProbeFailure(reason=ProbeFailureReason.INVALID_MARKER)
    executions = pi_tool_executions(events)
    if not executions:
        raise FixtureProbeFailure(reason=ProbeFailureReason.NO_TOOL_EXECUTION)
    if len(executions) != 1:
        raise FixtureProbeFailure(reason=ProbeFailureReason.MULTIPLE_TOOL_EXECUTIONS)
    execution = executions[0]
    if execution.command != FIXTURE_PROBE_COMMAND:
        raise FixtureProbeFailure(reason=ProbeFailureReason.COMMAND_MISMATCH)
    if execution.failed:
        raise FixtureProbeFailure(reason=ProbeFailureReason.TOOL_FAILED)
    if not _single_result_line(execution.output, marker):
        raise FixtureProbeFailure(reason=ProbeFailureReason.INVALID_TOOL_RESULT)
    completions = [
        index for index, event in enumerate(events)
        if event.get("type") == "tool_execution_end"
        and event.get("parentToolCallId") is None
    ]
    if len(completions) != 1:
        raise FixtureProbeFailure(reason=ProbeFailureReason.INVALID_TOOL_EVENTS)
    texts = _pi_assistant_texts(events)
    if not texts:
        raise FixtureProbeFailure(reason=ProbeFailureReason.INVALID_ASSISTANT_RESULT)
    final_index, final_text = texts[-1]
    if final_index <= completions[0] or not _assistant_result_line(final_text, marker):
        raise FixtureProbeFailure(reason=ProbeFailureReason.INVALID_ASSISTANT_RESULT)
    token = result_token(marker)
    if any(token in text for _index, text in texts[:-1]):
        raise FixtureProbeFailure(reason=ProbeFailureReason.INVALID_ASSISTANT_RESULT)
    settled = [
        index for index, event in enumerate(events)
        if event.get("type") == "agent_settled"
    ]
    if len(settled) != 1 or settled[0] != len(events) - 1:
        raise FixtureProbeFailure(reason=ProbeFailureReason.INVALID_TERMINAL)
    if events[settled[0]].get("aborted") is True:
        raise FixtureProbeFailure(reason=ProbeFailureReason.INVALID_TERMINAL)
