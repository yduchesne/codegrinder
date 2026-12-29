"""Test-owned sanitized observation sidecars for native CLI qualification.

The production native probe remains unchanged except for a private,
inactive-by-default in-memory observer hook. This module installs that hook for
the six installed-CLI qualification cases, correlates each subcall's request
witness and independent forwarder ledger with a fresh invocation identity, and
persists only closed safe facts in a private bounded sidecar.
"""
from __future__ import annotations

import errno
import json
import os
import re
import secrets
import shlex
import stat
import sys
import uuid
from contextlib import ExitStack, contextmanager
from pathlib import Path
from unittest.mock import patch

from codegrinder.adapters import codex_coding as codex_coding_module
from codegrinder.adapters import pi as pi_module
from codegrinder.adapters.native_probe import (
    FixtureProbeFailure,
    _MAX_EVENTS,
    _MAX_LINE_BYTES,
    _MAX_STREAM_BYTES,
    _observe_probe,
    codex_command_is_controlled,
)
from codegrinder.interfaces import (
    FIXTURE_PROBE_COMMAND,
    FIXTURE_PROBE_MARKER_ENV,
    FIXTURE_PROBE_URL_ENV,
)

_SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from fixture_native_schema import (  # noqa: E402
    NATIVE_CASE_ID,
    NATIVE_OBSERVATION_MAX_BYTES,
    NATIVE_OBSERVATION_VERSION,
    NATIVE_SIDECAR_FAILURE_CODES,
    validate_native_observation,
)

OBSERVATION_DIR_ENV = "CODEGRINDER_NATIVE_OBSERVATION_DIR"
INVOCATION_ID_PATTERN = re.compile(r"[0-9a-f]{16}")
MAX_RECEIPT_BYTES = 8192
_ALLOWED_ERRNOS = {
    errno.EPERM: "EPERM",
    errno.EACCES: "EACCES",
    errno.ECONNREFUSED: "ECONNREFUSED",
    errno.ENETUNREACH: "ENETUNREACH",
    errno.EHOSTUNREACH: "EHOSTUNREACH",
    errno.ENETDOWN: "ENETDOWN",
    errno.ETIMEDOUT: "ETIMEDOUT",
}
_DENIAL_ERRNO_NAMES = frozenset({
    "EPERM", "EACCES", "ENETUNREACH", "EHOSTUNREACH", "ENETDOWN",
})
_EXPECTED_SUBCALLS = {
    "test_native_codex_positive_probe": (
        ("codex", "POSITIVE"),
    ),
    "test_native_codex_missing_marker_fails_while_host_ready": (
        ("codex", "MISSING_MARKER"),
    ),
    "test_native_codex_network_denial_fails_while_host_ready": (
        ("codex", "NETWORK_APPROVED"),
        ("codex", "NETWORK_DENIED"),
        ("codex", "NETWORK_APPROVED"),
    ),
    "test_native_pi_positive_probe": (
        ("pi", "POSITIVE"),
    ),
    "test_native_pi_missing_marker_fails_while_host_ready": (
        ("pi", "MISSING_MARKER"),
    ),
    "test_native_pi_closed_port_fails_while_host_ready": (
        ("pi", "CLOSED_PORT"),
    ),
}
_PHASE_ORDER = {
    "UNKNOWN": 0,
    "SPAWN": 1,
    "PUMP": 2,
    "PARSE": 3,
    "VALIDATE": 4,
    "TERMINAL": 5,
    "QUALIFIED": 6,
}


def new_invocation_id() -> str:
    return secrets.token_hex(8)


def receipt_environment(
    base: dict[str, str],
    directory: Path,
    receipt: Path,
    url: str,
    invocation_id: str,
) -> dict[str, str]:
    """Instrument the exact command's Python child with an invocation receipt."""
    if INVOCATION_ID_PATTERN.fullmatch(invocation_id) is None:
        raise ValueError("invocation ID is invalid")
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(directory, 0o700)
    receipt.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(receipt.parent, 0o700)
    sitecustomize = directory / "sitecustomize.py"
    sitecustomize.write_text(
        "import json, os, urllib.error, urllib.request\n"
        "_path = os.environ.get('CODEGRINDER_DENIAL_RECEIPT')\n"
        "_command = os.environ.get('CODEGRINDER_DENIAL_COMMAND')\n"
        "_url = os.environ.get('CODEGRINDER_DENIAL_URL')\n"
        "_invocation = os.environ.get('CODEGRINDER_DENIAL_INVOCATION_ID')\n"
        "def _exact():\n"
        "    try:\n"
        "        raw = open('/proc/self/cmdline', 'rb').read().split(b'\\0')\n"
        "        args = [part.decode('utf-8', 'replace') for part in raw if part]\n"
        "    except OSError:\n"
        "        return False\n"
        "    return args[1:] == ['-c', _command]\n"
        "def _write(record):\n"
        "    try:\n"
        "        if os.path.getsize(_path) > 8192:\n"
        "            return\n"
        "    except OSError:\n"
        "        pass\n"
        "    line = json.dumps(record, sort_keys=True, separators=(',', ':'))\n"
        "    fd = os.open(_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)\n"
        "    try:\n"
        "        os.write(fd, (line + '\\n').encode('utf-8'))\n"
        "    finally:\n"
        "        os.close(fd)\n"
        "if _path and _command and _url and _invocation and _exact():\n"
        "    _original_open = urllib.request.OpenerDirector.open\n"
        "    def _open(self, fullurl, data=None, *args, **kwargs):\n"
        "        if isinstance(fullurl, urllib.request.Request):\n"
        "            url = fullurl.full_url\n"
        "            method = fullurl.get_method()\n"
        "        else:\n"
        "            url = fullurl\n"
        "            method = 'GET'\n"
        "        _write({'event': 'attempt', 'id': _invocation, "
        "'url': url, 'method': method})\n"
        "        try:\n"
        "            response = _original_open(self, fullurl, data, *args, **kwargs)\n"
        "        except urllib.error.URLError as exc:\n"
        "            reason = exc.reason\n"
        "            if isinstance(reason, TimeoutError):\n"
        "                _write({'event': 'outcome', 'id': _invocation, 'timeout': True})\n"
        "            elif isinstance(reason, OSError):\n"
        "                _write({'event': 'outcome', 'id': _invocation, "
        "'errno': reason.errno})\n"
        "            else:\n"
        "                _write({'event': 'outcome', 'id': _invocation, "
        "'error': type(reason).__name__})\n"
        "            raise\n"
        "        except TimeoutError:\n"
        "            _write({'event': 'outcome', 'id': _invocation, 'timeout': True})\n"
        "            raise\n"
        "        except BaseException:\n"
        "            _write({'event': 'outcome', 'id': _invocation, "
        "'error': 'OTHER'})\n"
        "            raise\n"
        "        _write({'event': 'outcome', 'id': _invocation, "
        "'status': getattr(response, 'status', None)})\n"
        "        return response\n"
        "    urllib.request.OpenerDirector.open = _open\n",
        encoding="utf-8",
    )
    os.chmod(sitecustomize, 0o600)
    environment = dict(base)
    existing = environment.get("PYTHONPATH")
    environment["PYTHONPATH"] = str(directory) + (":" + existing if existing else "")
    environment["CODEGRINDER_DENIAL_RECEIPT"] = str(receipt)
    environment["CODEGRINDER_DENIAL_COMMAND"] = shlex.split(
        FIXTURE_PROBE_COMMAND
    )[2]
    environment["CODEGRINDER_DENIAL_URL"] = url
    environment["CODEGRINDER_DENIAL_INVOCATION_ID"] = invocation_id
    return environment


def _base_request() -> dict[str, object]:
    return {
        "completeness": "UNKNOWN",
        "identity": "UNAVAILABLE",
        "method": "UNAVAILABLE",
        "url_match": "UNAVAILABLE",
        "http_status": None,
        "errno": None,
    }


def classify_request_receipt(
    receipt: Path, url: str, invocation_id: str,
) -> dict[str, object]:
    """Classify one receipt without persisting or raising on malformed data."""
    result = _base_request()
    try:
        info = receipt.lstat()
    except FileNotFoundError:
        result["completeness"] = "ABSENT"
        return result
    except OSError:
        result["completeness"] = "INVALID"
        return result
    if (
        stat.S_ISLNK(info.st_mode)
        or not stat.S_ISREG(info.st_mode)
        or info.st_size > MAX_RECEIPT_BYTES
        or info.st_size == 0
    ):
        result["completeness"] = "INVALID" if info.st_size else "PARTIAL"
        return result
    try:
        raw = receipt.read_bytes()
        if len(raw) > MAX_RECEIPT_BYTES:
            raise ValueError("oversized")
        text = raw.decode("utf-8")
    except (OSError, UnicodeError, ValueError):
        result["completeness"] = "MALFORMED"
        return result
    records: list[dict[str, object]] = []
    for line in text.splitlines():
        if not line:
            result["completeness"] = "MALFORMED"
            return result
        try:
            record = json.loads(line)
        except (ValueError, RecursionError):
            result["completeness"] = "MALFORMED"
            return result
        if not isinstance(record, dict):
            result["completeness"] = "MALFORMED"
            return result
        records.append(record)
    if not records:
        result["completeness"] = "PARTIAL"
        return result
    if len(records) == 1:
        if records[0].get("event") == "attempt":
            result["completeness"] = "PARTIAL"
        else:
            result["completeness"] = "INVALID"
        return result
    if len(records) != 2:
        result["completeness"] = "INVALID"
        return result
    attempt, outcome = records
    if attempt.get("event") != "attempt" or outcome.get("event") != "outcome":
        result["completeness"] = "INVALID"
        return result
    attempt_url = attempt.get("url")
    method = attempt.get("method")
    if not isinstance(attempt_url, str) or not isinstance(method, str):
        result["completeness"] = "INVALID"
        return result
    result["completeness"] = "COMPLETE"
    result["identity"] = (
        "MATCH"
        if attempt.get("id") == invocation_id
        and outcome.get("id") == invocation_id
        else "MISMATCH"
    )
    result["method"] = "GET" if method == "GET" else "OTHER"
    result["url_match"] = "MATCH" if attempt_url == url else "MISMATCH"
    status = outcome.get("status")
    if type(status) is int and 100 <= status <= 599:
        result["http_status"] = status
    elif type(outcome.get("errno")) is int:
        result["errno"] = _ALLOWED_ERRNOS.get(outcome["errno"])
    return result


def _analyzer_result(
    *,
    stream: str,
    command: str = "NOT_INSPECTED",
    terminal: str = "NOT_INSPECTED",
    tool_exit: int | None = None,
) -> dict[str, object]:
    return {
        "stream": stream,
        "command": command,
        "terminal": terminal,
        "tool_exit": tool_exit,
    }


def analyze_native_stream(
    adapter: str, data: bytes, *, request_complete: bool,
) -> dict[str, object]:
    """Convert bounded in-memory native output into closed safe categories."""
    if len(data) > _MAX_STREAM_BYTES:
        return _analyzer_result(stream="OVERFLOW")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return _analyzer_result(stream="INVALID_UTF8")
    events: list[dict[str, object]] = []
    for line in text.split("\n"):
        if not line.strip():
            continue
        try:
            line_bytes = line.encode("utf-8", errors="strict")
        except UnicodeEncodeError:
            return _analyzer_result(stream="INVALID_UTF8")
        if len(line_bytes) > _MAX_LINE_BYTES:
            return _analyzer_result(stream="MALFORMED_EVENT")
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            return _analyzer_result(stream="INVALID_JSON")
        if not isinstance(event, dict) or not isinstance(event.get("type"), str):
            return _analyzer_result(stream="MALFORMED_EVENT")
        events.append(event)
        if len(events) > _MAX_EVENTS:
            return _analyzer_result(stream="MALFORMED_EVENT")
    if adapter == "codex":
        return _analyze_codex(events, request_complete=request_complete)
    if adapter == "pi":
        return _analyze_pi(events, request_complete=request_complete)
    return _analyzer_result(stream="COMPLETE")


def _analyze_codex(
    events: list[dict[str, object]], *, request_complete: bool,
) -> dict[str, object]:
    starts: dict[str, str] = {}
    ends: dict[str, dict[str, object]] = {}
    start_commands: dict[str, str] = {}
    unknown_tool = False
    unpaired = False
    ids_in_order: list[str] = []
    for event in events:
        kind = event.get("type")
        if not isinstance(kind, str) or not kind.startswith("item."):
            continue
        item = event.get("item")
        if not isinstance(item, dict) or not isinstance(item.get("type"), str):
            return _analyzer_result(
                stream="COMPLETE", command="UNKNOWN_TOOL_TELEMETRY",
                terminal="INVALID",
            )
        item_type = item["type"]
        if item_type in {"file_change", "mcp_tool_call"}:
            unknown_tool = True
            continue
        if item_type != "command_execution":
            continue
        item_id = item.get("id")
        if not isinstance(item_id, str) or not item_id:
            return _analyzer_result(
                stream="COMPLETE", command="UNPAIRED_COMMAND",
                terminal="INVALID",
            )
        if kind == "item.started":
            if item_id in starts or item_id in ends:
                unpaired = True
                continue
            command = item.get("command")
            if not isinstance(command, str):
                unpaired = True
                continue
            starts[item_id] = command
            start_commands[item_id] = command
            ids_in_order.append(item_id)
        elif kind in {"item.completed", "item.failed"}:
            if item_id not in starts or item_id in ends:
                unpaired = True
                continue
            start_command = starts.pop(item_id)
            completion_command = item.get("command")
            if completion_command is not None and completion_command != start_command:
                return _analyzer_result(
                    stream="COMPLETE", command="COMMAND_MISMATCH",
                    terminal="INVALID",
                )
            ends[item_id] = item
        else:
            unpaired = True
    if unknown_tool:
        command = "UNKNOWN_TOOL_TELEMETRY"
    elif unpaired or starts:
        command = "UNPAIRED_COMMAND"
    elif not ends:
        command = (
            "TOOL_TELEMETRY_UNAVAILABLE" if request_complete
            else "NO_TOOL_TELEMETRY"
        )
    elif len(ends) > 1:
        command = "MULTIPLE_COMMANDS"
    else:
        item_id = ids_in_order[0] if ids_in_order else next(iter(ends))
        command = (
            "EXACT_CONTROLLED"
            if codex_command_is_controlled(start_commands.get(item_id, ""))
            else "COMMAND_MISMATCH"
        )
    tool_exit: int | None = None
    for item_id in ids_in_order:
        item = ends.get(item_id)
        if item is not None and type(item.get("exit_code")) is int:
            tool_exit = item["exit_code"]
            break
    kinds = [event.get("type") for event in events]
    if any(kind in {"turn.failed", "error"} for kind in kinds):
        terminal = "FAILURE"
    elif kinds and kinds[-1] == "turn.completed":
        terminal = "SUCCESS"
    elif "turn.completed" in kinds:
        terminal = "INVALID"
    else:
        terminal = "INCOMPLETE"
    return _analyzer_result(
        stream="COMPLETE", command=command, terminal=terminal,
        tool_exit=tool_exit,
    )


def _analyze_pi(
    events: list[dict[str, object]], *, request_complete: bool,
) -> dict[str, object]:
    starts: dict[str, dict[str, object]] = {}
    ends: dict[str, dict[str, object]] = {}
    unknown_tool = False
    unpaired = False
    order: list[str] = []
    for event in events:
        kind = event.get("type")
        if not isinstance(kind, str) or not kind.startswith("tool_execution_"):
            continue
        if event.get("parentToolCallId") is not None:
            unknown_tool = True
            continue
        if event.get("toolName") != "bash":
            unknown_tool = True
            continue
        tool_id = event.get("toolCallId")
        if not isinstance(tool_id, str) or not tool_id:
            unpaired = True
            continue
        if kind == "tool_execution_start":
            args = event.get("args")
            if (
                not isinstance(args, dict)
                or not isinstance(args.get("command"), str)
                or tool_id in starts
                or tool_id in ends
            ):
                unpaired = True
                continue
            starts[tool_id] = event
            order.append(tool_id)
        elif kind == "tool_execution_update":
            if tool_id not in starts or tool_id in ends:
                unpaired = True
        elif kind == "tool_execution_end":
            if tool_id not in starts or tool_id in ends:
                unpaired = True
                continue
            ends[tool_id] = event
        else:
            unpaired = True
    if unknown_tool:
        command = "UNKNOWN_TOOL_TELEMETRY"
    elif unpaired or set(starts) != set(ends):
        command = "UNPAIRED_COMMAND"
    elif not ends:
        command = (
            "TOOL_TELEMETRY_UNAVAILABLE" if request_complete
            else "NO_TOOL_TELEMETRY"
        )
    elif len(ends) > 1:
        command = "MULTIPLE_COMMANDS"
    else:
        item_id = order[0] if order else next(iter(ends))
        start = starts.get(item_id)
        args = start.get("args") if isinstance(start, dict) else None
        command_value = args.get("command") if isinstance(args, dict) else ""
        command = (
            "EXACT_CONTROLLED"
            if command_value == FIXTURE_PROBE_COMMAND
            else "COMMAND_MISMATCH"
        )
    kinds = [event.get("type") for event in events]
    if kinds and kinds[-1] == "agent_settled":
        settled_event = events[-1]
        terminal = "FAILURE" if settled_event.get("aborted") is True else "SUCCESS"
    elif "agent_settled" in kinds:
        terminal = "INVALID"
    else:
        terminal = "INCOMPLETE"
    return _analyzer_result(
        stream="COMPLETE", command=command, terminal=terminal,
        tool_exit=None,
    )


class NativeSubcall:
    """One real native CLI invocation with bounded in-memory observation."""

    def __init__(
        self,
        case: "NativeCase",
        index: int,
        adapter: str,
        kind: str,
        expected_url: str,
        *,
        forwarder: object | None = None,
    ):
        self.case = case
        self.index = index
        self.adapter = adapter
        self.kind = kind
        self.expected_url = expected_url
        self.forwarder = forwarder
        self.invocation_id = new_invocation_id()
        self.receipt_path = (
            case.tmp_path
            / "receipts"
            / f"subcall-{index:02d}-{self.invocation_id}"
            / "receipt.jsonl"
        )
        self.receipt_tools = (
            case.tmp_path
            / "receipts"
            / f"subcall-{index:02d}-{self.invocation_id}"
            / "tools"
        )
        self.marker = "UNKNOWN"
        self.url_match = "UNKNOWN"
        self.launch = "UNKNOWN"
        self.phase = "UNKNOWN"
        self.stream = "UNKNOWN"
        self.command = "NOT_INSPECTED"
        self.terminal = "NOT_INSPECTED"
        self.quiescence = "UNKNOWN"
        self.process_exit: int | None = None
        self.tool_exit: int | None = None
        self.failure_code: str | None = None
        self.request = _base_request()
        self.forwarder_snapshot = {
            "health_requests": 0,
            "unexpected": False,
        }
        self.host_health = {"state": "NOT_CHECKED", "status": None}
        self.stdout = bytearray()
        self.raw_output_available = False
        self._pump_failure: str | None = None
        self._decode_failed = False
        self._nonquiescent = False
        self._spawned = False
        self._parse_seen = False
        self._validate_seen = False
        self._finished = False
        self._success = False
        self._failure: FixtureProbeFailure | None = None

    def _advance_phase(self, phase: str) -> None:
        if _PHASE_ORDER.get(phase, 0) >= _PHASE_ORDER.get(self.phase, 0):
            self.phase = phase

    def _on_probe(self, event: str, fields: dict[str, object]) -> None:
        try:
            self._apply_probe(event, fields)
        except BaseException:
            self.case.mark_diagnostic_unavailable()
            raise

    def _apply_probe(self, event: str, fields: dict[str, object]) -> None:
        if event == "spawn_success":
            self.launch = "LAUNCHED"
            self._spawned = True
            self._advance_phase("SPAWN")
        elif event == "spawn_failure":
            self.launch = "LAUNCH_FAILED"
            self._advance_phase("SPAWN")
        elif event == "stdout":
            data = fields.get("data")
            if isinstance(data, bytes):
                room = _MAX_STREAM_BYTES - len(self.stdout)
                if room > 0:
                    self.stdout.extend(data[:room])
                self.raw_output_available = True
                self._advance_phase("PUMP")
        elif event == "pump_failure":
            category = fields.get("category")
            mapping = {
                "TIMEOUT": "TIMEOUT",
                "OVERFLOW": "OVERFLOW",
                "CAPTURE_IO": "CAPTURE_IO",
                "INTERRUPTED": "SIGNALED",
            }
            self._pump_failure = mapping.get(
                category if isinstance(category, str) else "", "UNKNOWN",
            )
            self._advance_phase("PUMP")
        elif event == "pump_completed":
            self.raw_output_available = True
            self._advance_phase("PUMP")
        elif event == "child_returned":
            returncode = fields.get("returncode")
            if type(returncode) is int:
                self.process_exit = returncode
        elif event == "quiescence":
            proven = fields.get("proven")
            if proven is True:
                self.quiescence = "PROVEN"
            elif proven is False:
                self.quiescence = "UNPROVEN"
                self._nonquiescent = True
            else:
                self.quiescence = "UNKNOWN"
        elif event == "nonzero_exit":
            returncode = fields.get("returncode")
            if type(returncode) is int and self.process_exit is None:
                self.process_exit = returncode
            self._advance_phase("TERMINAL")
        elif event == "decode_failure":
            self._decode_failed = True

    def record_environment(self, environment: dict[str, str], url: str) -> None:
        self.marker = (
            "PRESENT" if FIXTURE_PROBE_MARKER_ENV in environment else "ABSENT"
        )
        self.url_match = (
            "MATCH"
            if environment.get(FIXTURE_PROBE_URL_ENV) == url
            else "MISMATCH"
        )

    def record_success(self) -> None:
        self._success = True
        self.failure_code = None
        self._advance_phase("QUALIFIED")

    def record_failure(self, exc: FixtureProbeFailure) -> None:
        self._failure = exc
        code = getattr(exc, "code", None)
        self.failure_code = (
            code if isinstance(code, str) and code in NATIVE_SIDECAR_FAILURE_CODES
            else "FIXTURE_QUALIFICATION_FAILED"
        )
        if self._validate_seen:
            self._advance_phase("TERMINAL")
        if not self._spawned and self.launch == "UNKNOWN":
            self.launch = "UNKNOWN"

    def record_direct_process(
        self, returncode: int, output: str | None = None,
    ) -> None:
        self.launch = "LAUNCHED"
        self._spawned = True
        self.process_exit = returncode
        if self.quiescence == "UNKNOWN":
            self.quiescence = "PROVEN"
        if output is not None:
            encoded = output.encode("utf-8", errors="replace")
            if len(encoded) > _MAX_STREAM_BYTES:
                self._pump_failure = "OVERFLOW"
            else:
                self.stdout.extend(encoded)
                self.raw_output_available = True
        self._advance_phase("TERMINAL")

    def record_launch_failure(self) -> None:
        self.launch = "LAUNCH_FAILED"
        self._advance_phase("SPAWN")

    @contextmanager
    def observe(
        self,
        *,
        probe_environment_override: object | None = None,
        install_adapter: bool = True,
    ):
        module = codex_coding_module if self.adapter == "codex" else pi_module
        original_probe_environment = module.probe_environment
        original_parse = module.parse_probe_stream
        validate_name = (
            "validate_codex_probe" if self.adapter == "codex" else "validate_pi_probe"
        )
        original_validate = getattr(module, validate_name)

        def observed_probe_environment(base, marker, url):
            if probe_environment_override is not None:
                environment = probe_environment_override(base, marker, url)
            else:
                environment = original_probe_environment(base, marker, url)
            self.record_environment(environment, self.expected_url)
            return environment

        def observed_parse(output):
            self._parse_seen = True
            self._advance_phase("PARSE")
            result = original_parse(output)
            return result

        def observed_validate(events, marker):
            self._validate_seen = True
            self._advance_phase("VALIDATE")
            return original_validate(events, marker)

        with ExitStack() as stack:
            if install_adapter:
                stack.enter_context(patch.object(
                    module, "probe_environment", observed_probe_environment,
                ))
                stack.enter_context(patch.object(
                    module, "parse_probe_stream", observed_parse,
                ))
                stack.enter_context(patch.object(
                    module, validate_name, observed_validate,
                ))
            stack.enter_context(_observe_probe(self._on_probe))
            try:
                yield self
            except FixtureProbeFailure as exc:
                if self._failure is None:
                    self.record_failure(exc)
                raise
            finally:
                self.finish()

    def finish(self) -> None:
        if self._finished:
            return
        self._finished = True
        if self.launch == "UNKNOWN" and self._spawned:
            self.launch = "LAUNCHED"
        self.request = classify_request_receipt(
            self.receipt_path, self.expected_url, self.invocation_id,
        )
        self.forwarder_snapshot = self.case.forwarder_snapshot(self.forwarder)
        if self.host_health["state"] == "NOT_CHECKED":
            pending = self.case.pending_host
            if pending is not None:
                self.host_health = {
                    "state": pending[0],
                    "status": pending[1],
                }
                self.case.pending_host = None
        if self._pump_failure is not None:
            self.stream = self._pump_failure
            self.command = "NOT_INSPECTED"
            self.terminal = "NOT_INSPECTED"
        elif self._decode_failed:
            self.stream = "INVALID_UTF8"
            self.command = "NOT_INSPECTED"
            self.terminal = "NOT_INSPECTED"
        elif self.process_exit is not None and self.process_exit < 0:
            self.stream = "SIGNALED"
            analysis = analyze_native_stream(
                self.adapter, bytes(self.stdout),
                request_complete=self.request["completeness"] == "COMPLETE",
            )
            self.command = str(analysis["command"])
            self.terminal = str(analysis["terminal"])
            self.tool_exit = analysis["tool_exit"]
        else:
            analysis = analyze_native_stream(
                self.adapter, bytes(self.stdout),
                request_complete=self.request["completeness"] == "COMPLETE",
            )
            self.stream = str(analysis["stream"])
            self.command = str(analysis["command"])
            self.terminal = str(analysis["terminal"])
            self.tool_exit = analysis["tool_exit"]
        if self.quiescence == "UNKNOWN" and self._spawned:
            self.quiescence = "PROVEN"
        if self.quiescence == "UNPROVEN":
            self._nonquiescent = True
        if self._success and self._failure is None:
            self.failure_code = None
        elif self._failure is not None:
            self.record_failure(self._failure)
        elif self._nonquiescent and self.failure_code is None:
            self.failure_code = "FIXTURE_WORKLOAD_UNKNOWN"

    def payload(self) -> dict[str, object]:
        self.finish()
        return {
            "subcall": self.index,
            "adapter": self.adapter,
            "kind": self.kind,
            "marker": self.marker,
            "url_match": self.url_match,
            "launch": self.launch,
            "phase": self.phase,
            "stream": self.stream,
            "command": self.command,
            "terminal": self.terminal,
            "quiescence": self.quiescence,
            "process_exit": self.process_exit,
            "tool_exit": self.tool_exit,
            "failure_code": self.failure_code,
            "request": dict(self.request),
            "forwarder": dict(self.forwarder_snapshot),
            "host_health": dict(self.host_health),
        }


class NativeCase:
    """One required native qualification case and its private sidecar."""

    def __init__(
        self,
        tmp_path: Path,
        case_id: str,
        *,
        forwarder: object | None = None,
        observation_directory: Path | None = None,
    ):
        if NATIVE_CASE_ID.fullmatch(case_id) is None:
            raise ValueError("case ID is invalid")
        self.tmp_path = tmp_path
        self.case_id = case_id
        self.forwarder = forwarder
        self.observation_directory = observation_directory
        self.subcalls: list[NativeSubcall] = []
        self.pending_host: tuple[str, int | None] | None = None
        self.observer_available = True
        self._saved_env: str | None = None
        self._env_was_set = False
        self._written = False

    def __enter__(self) -> "NativeCase":
        raw = os.environ.pop(OBSERVATION_DIR_ENV, None)
        if raw is not None:
            self._env_was_set = True
            self._saved_env = raw
            if self.observation_directory is None:
                self.observation_directory = Path(raw)
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        try:
            self.write_sidecar()
        finally:
            if self._env_was_set:
                os.environ[OBSERVATION_DIR_ENV] = self._saved_env or ""
        return False

    def prepare_subcall(
        self,
        adapter: str,
        kind: str,
        expected_url: str,
        *,
        forwarder: object | None = None,
    ) -> NativeSubcall:
        subcall = NativeSubcall(
            self, len(self.subcalls) + 1, adapter, kind, expected_url,
            forwarder=self.forwarder if forwarder is None else forwarder,
        )
        self.subcalls.append(subcall)
        return subcall

    def record_host_health(self, status: int | None) -> None:
        if status is None:
            state = "ERROR"
            value = None
        else:
            state = "CHECKED"
            value = status
        if self.subcalls:
            self.subcalls[-1].host_health = {"state": state, "status": value}
        else:
            self.pending_host = (state, value)

    def forwarder_snapshot(self, forwarder: object | None) -> dict[str, object]:
        if forwarder is None:
            return {"health_requests": 0, "unexpected": False}
        snapshot = getattr(forwarder, "snapshot", None)
        if callable(snapshot):
            raw = snapshot()
        else:
            raw = getattr(forwarder, "requests", [])
        if isinstance(raw, dict):
            requests = raw.get("health_requests")
            unexpected = raw.get("unexpected")
            if type(requests) is int and type(unexpected) is bool:
                return {
                    "health_requests": max(0, min(64, requests)),
                    "unexpected": unexpected,
                }
        paths = list(raw) if isinstance(raw, list) else []
        return {
            "health_requests": min(64, sum(1 for item in paths if item == "/health")),
            "unexpected": any(item != "/health" for item in paths),
        }

    def mark_diagnostic_unavailable(self) -> None:
        self.observer_available = False

    def _payload(self) -> dict[str, object]:
        if not self.observer_available or not self.subcalls:
            return {
                "version": NATIVE_OBSERVATION_VERSION,
                "case_id": self.case_id,
                "status": "DIAGNOSTIC_UNAVAILABLE",
                "contract": "UNKNOWN",
                "subcalls": [],
            }
        subcalls = [subcall.payload() for subcall in self.subcalls]
        contract = _evaluate_contract(self.case_id, subcalls)
        payload = {
            "version": NATIVE_OBSERVATION_VERSION,
            "case_id": self.case_id,
            "status": "AVAILABLE",
            "contract": contract,
            "subcalls": subcalls,
        }
        if validate_native_observation(
            payload, expected_case_id=self.case_id,
        ) is None:
            return {
                "version": NATIVE_OBSERVATION_VERSION,
                "case_id": self.case_id,
                "status": "DIAGNOSTIC_UNAVAILABLE",
                "contract": "UNKNOWN",
                "subcalls": [],
            }
        return payload

    def write_sidecar(self) -> None:
        if self._written:
            return
        self._written = True
        directory = self.observation_directory
        if directory is None:
            return
        payload = self._payload()
        data = (
            json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n"
        ).encode("utf-8")
        if len(data) > NATIVE_OBSERVATION_MAX_BYTES:
            return
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = directory.lstat()
        if (
            stat.S_ISLNK(info.st_mode)
            or not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
        ):
            return
        os.chmod(directory, 0o700)
        target = directory / f"{self.case_id}.json"
        temporary = directory / f".{self.case_id}.{uuid.uuid4().hex}.tmp"
        descriptor = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        try:
            try:
                os.write(descriptor, data)
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
            os.replace(temporary, target)
        except BaseException:
            try:
                temporary.unlink()
            except OSError:
                pass
            raise


def _request_complete(subcall: dict[str, object], url_expected: bool = True) -> bool:
    request = subcall.get("request")
    return (
        isinstance(request, dict)
        and request.get("completeness") == "COMPLETE"
        and request.get("identity") == "MATCH"
        and request.get("method") == "GET"
        and request.get("url_match") == ("MATCH" if url_expected else "MISMATCH")
    )


def _request_approved(subcall: dict[str, object]) -> bool:
    request = subcall.get("request")
    return (
        _request_complete(subcall)
        and isinstance(request, dict)
        and request.get("http_status") == 200
        and request.get("errno") is None
    )


def _request_errno(subcall: dict[str, object], expected: set[str]) -> bool:
    request = subcall.get("request")
    return (
        _request_complete(subcall)
        and isinstance(request, dict)
        and request.get("http_status") is None
        and request.get("errno") in expected
    )


def _host_ok(subcall: dict[str, object]) -> bool:
    host = subcall.get("host_health")
    return (
        isinstance(host, dict)
        and host.get("state") == "CHECKED"
        and host.get("status") == 200
    )


def _host_known_not_checked(subcall: dict[str, object]) -> bool:
    host = subcall.get("host_health")
    return (
        isinstance(host, dict)
        and host.get("state") == "NOT_CHECKED"
        and host.get("status") is None
    )


def _host_contradiction(subcall: dict[str, object]) -> bool:
    host = subcall.get("host_health")
    if not isinstance(host, dict):
        return True
    if host.get("state") == "CHECKED":
        return host.get("status") != 200
    if host.get("state") == "ERROR":
        return True
    return False


def _forwarder_content(subcall: dict[str, object]) -> dict[str, object] | None:
    forwarder = subcall.get("forwarder")
    return forwarder if isinstance(forwarder, dict) else None


def _evaluate_subcall(
    expected_adapter: str,
    expected_kind: str,
    subcall: dict[str, object],
    *,
    deny_host_required: bool = False,
) -> str:
    """Return SATISFIED, VIOLATED or UNKNOWN for one observed subcall."""
    if (
        subcall.get("adapter") != expected_adapter
        or subcall.get("kind") != expected_kind
    ):
        return "VIOLATED"
    marker = subcall.get("marker")
    url_match = subcall.get("url_match")
    launch = subcall.get("launch")
    failure = subcall.get("failure_code")
    request = subcall.get("request")
    forwarder = _forwarder_content(subcall)
    if not isinstance(request, dict) or forwarder is None:
        return "UNKNOWN"
    if url_match == "MISMATCH":
        return "VIOLATED"
    if launch == "LAUNCH_FAILED":
        return "VIOLATED"
    if _host_contradiction(subcall):
        return "VIOLATED"
    if forwarder.get("unexpected") is True:
        return "VIOLATED"
    if expected_kind in {"POSITIVE", "NETWORK_APPROVED"}:
        if marker != "PRESENT" or url_match != "MATCH":
            return "VIOLATED" if marker in {"PRESENT", "ABSENT"} else "UNKNOWN"
        if failure is not None:
            return "VIOLATED"
        if forwarder.get("health_requests") == 0 and _request_complete(subcall):
            return "VIOLATED"
        if not _request_approved(subcall):
            return "UNKNOWN"
        if forwarder.get("health_requests") != 1:
            return "VIOLATED"
        if not _host_ok(subcall):
            if expected_kind == "NETWORK_APPROVED" and _host_known_not_checked(subcall):
                return "SATISFIED"
            return "UNKNOWN"
        return "SATISFIED"
    if expected_kind == "MISSING_MARKER":
        if marker != "ABSENT":
            return "VIOLATED"
        if url_match != "MATCH":
            return "VIOLATED"
        if failure is None:
            return "VIOLATED"
        if failure != "FIXTURE_QUALIFICATION_FAILED":
            return "VIOLATED"
        if not _request_approved(subcall):
            return "UNKNOWN"
        if forwarder.get("health_requests") != 1:
            return "VIOLATED"
        if not _host_ok(subcall):
            return "UNKNOWN"
        return "SATISFIED"
    if expected_kind == "NETWORK_DENIED":
        if marker != "PRESENT" or url_match != "MATCH":
            return "VIOLATED"
        if failure is not None:
            return "VIOLATED"
        if forwarder.get("health_requests") != 0:
            return "VIOLATED"
        if not _request_errno(subcall, _DENIAL_ERRNO_NAMES):
            return "UNKNOWN"
        if _host_ok(subcall):
            return "SATISFIED"
        if _host_known_not_checked(subcall):
            return "SATISFIED"
        return "UNKNOWN"
    if expected_kind == "CLOSED_PORT":
        if marker != "PRESENT" or url_match != "MATCH":
            return "VIOLATED"
        if failure is None:
            return "VIOLATED"
        if failure != "FIXTURE_QUALIFICATION_FAILED":
            return "VIOLATED"
        if not _request_errno(subcall, {"ECONNREFUSED"}):
            return "UNKNOWN"
        if forwarder.get("health_requests") != 0:
            return "VIOLATED"
        if not _host_ok(subcall):
            return "UNKNOWN"
        return "SATISFIED"
    return "UNKNOWN"


def _evaluate_contract(case_id: str, subcalls: list[dict[str, object]]) -> str:
    expected = _EXPECTED_SUBCALLS.get(case_id)
    if expected is None or len(subcalls) != len(expected):
        return "UNKNOWN"
    results: list[str] = []
    for index, (adapter, kind) in enumerate(expected):
        results.append(_evaluate_subcall(
            adapter, kind, subcalls[index],
            deny_host_required=(case_id == "test_native_codex_network_denial_fails_while_host_ready"),
        ))
    if any(result == "VIOLATED" for result in results):
        return "VIOLATED"
    if all(result == "SATISFIED" for result in results):
        if case_id == "test_native_codex_network_denial_fails_while_host_ready":
            if not any(_host_ok(item) for item in subcalls):
                return "UNKNOWN"
        return "SATISFIED"
    return "UNKNOWN"


def _observed_host_health(case: NativeCase, checker) -> int:
    if not callable(checker):
        raise TypeError("host health checker is not callable")
    try:
        status = checker()
    except BaseException:
        case.record_host_health(None)
        raise
    case.record_host_health(status if type(status) is int else None)
    return status
