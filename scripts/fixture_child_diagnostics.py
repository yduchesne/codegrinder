"""Shared stdlib-only safe diagnostics for fixture child processes.

The child writes a strictly allowlisted, private record for an unexpected
escaping exception. It never copies exception messages, arguments, source
literals, locals, stdout/stderr, Podman argv, environment or credentials. The
parent and the E2E diagnostics reporter validate the same record before it can
enter a per-case receipt or sanitized output.
"""
from __future__ import annotations

import io
import json
import linecache
import os
import re
import stat
import tokenize
import uuid
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType

from fixture_e2e_schema import (
    DIAGNOSTIC_LOCATIONS,
    EXCEPTION_TYPES,
    FIXTURE_ERROR_CODES,
    FIXTURE_PHASES,
    MAX_REASON_CHARS,
    MAX_SOURCE_LINE,
    REPOSITORY_ROOTS,
    WORKFLOW_STAGE_VALUES,
    public_invocation_summary,
    validate_public_invocation,
    workflow_attempt_id_valid,
    workflow_stop_code_valid,
)

_ROOT = Path(__file__).resolve().parents[1]
MAX_CHILD_FRAMES = 64
MAX_CHILD_CHAIN = 16
MAX_CHILD_DIAGNOSTIC_BYTES = 4096
_MIN_RETURN_CODE = -255
_MAX_RETURN_CODE = 255
_SAFE_TEXT = re.compile(r"[^A-Za-z0-9_ .(){}\[\],:;=+\-*/%<>!&|^~?@#\\]")
_SKIPPED_TOKENS = {
    tokenize.ENCODING,
    tokenize.ENDMARKER,
    tokenize.NEWLINE,
    tokenize.NL,
    tokenize.INDENT,
    tokenize.DEDENT,
    tokenize.COMMENT,
    tokenize.STRING,
    tokenize.NUMBER,
    getattr(tokenize, "FSTRING_START", -1),
    getattr(tokenize, "FSTRING_MIDDLE", -1),
    getattr(tokenize, "FSTRING_END", -1),
}

PROVIDER_STAGES = frozenset({
    "runtime_version",
    "runtime_info",
    "image_exists",
    "image_inspect",
    "volume_exists",
    "volume_inspect",
    "volume_create",
    "volume_remove",
    "network_exists",
    "network_inspect",
    "network_create",
    "network_remove",
    "container_exists",
    "container_inspect",
    "container_create",
    "container_start",
    "container_stop",
    "container_remove",
    "topology_ps",
    "other",
})

CHILD_STATUSES = frozenset({"AVAILABLE", "INCOMPLETE", "DIAGNOSTIC_UNAVAILABLE"})
CHILD_RELATIONS = frozenset({"exception", "cause", "context"})
WORKFLOW_CHILD_EXIT_ATTRIBUTE = "workflow_child_exit_code"
RUNTIME_CHILD_EXIT_ATTRIBUTE = "runtime_child_exit_code"
CHILD_DIAGNOSTIC_PATH_ATTRIBUTE = "child_diagnostic_path"
CHILD_EXIT_REASON_PREFIXES = ("WORKFLOW_CHILD_EXIT_", "RUNTIME_CHILD_EXIT_")


class ChildDiagnosticError(ValueError):
    """A child diagnostic destination or record is unsafe or malformed."""


@dataclass(frozen=True)
class ChildDiagnostic:
    status: str
    exception_type: str | None = None
    reason: str | None = None
    location: str | None = None
    file: str | None = None
    line: int | None = None
    frames: tuple[tuple[str, int], ...] = ()
    chain: tuple[dict[str, object], ...] = ()
    operation_phase: str | None = None
    error_code: str | None = None
    child_exit_code: int | None = None
    provider_stage: str | None = None
    provider_return_code: int | None = None
    record_type: str | None = None
    workflow_stage: str | None = None
    attempt_id: str | None = None
    stop_code: str | None = None
    public_invocation: dict[str, object] | None = None

    def payload(self) -> dict[str, object]:
        if self.status != "AVAILABLE":
            return {"status": self.status}
        if self.record_type == "return":
            body = {
                "record_type": "return",
                "status": "AVAILABLE",
                "child_exit_code": self.child_exit_code,
                "error_code": self.error_code,
                "workflow_stage": self.workflow_stage,
                "attempt_id": self.attempt_id,
                "stop_code": self.stop_code,
            }
            if self.public_invocation is not None:
                body["public_invocation"] = self.public_invocation
            return body
        body: dict[str, object] = {
            "status": "AVAILABLE",
            "exception_type": self.exception_type,
            "reason": self.reason,
            "location": self.location,
            "file": self.file,
            "line": self.line,
            "frames": [
                {"file": name, "line": number} for name, number in self.frames
            ],
            "chain": [
                {
                    **entry,
                    "frames": [
                        {"file": frame["file"], "line": frame["line"]}
                        for frame in entry["frames"]
                    ],
                }
                for entry in self.chain
            ],
            "operation_phase": self.operation_phase,
            "error_code": self.error_code,
            "child_exit_code": self.child_exit_code,
            "provider_stage": self.provider_stage,
            "provider_return_code": self.provider_return_code,
        }
        if self.workflow_stage is not None:
            body["workflow_stage"] = self.workflow_stage
        if self.attempt_id is not None:
            body["attempt_id"] = self.attempt_id
        if self.public_invocation is not None:
            body["public_invocation"] = self.public_invocation
        return body


def child_exit_marker(kind: str, code: int) -> str:
    token = "NEG_" + str(-code) if code < 0 else str(code)
    if kind == "workflow":
        return f"WORKFLOW_CHILD_EXIT_{token}"
    if kind == "runtime":
        return f"RUNTIME_CHILD_EXIT_{token}"
    raise ChildDiagnosticError("child exit marker kind is invalid")


def is_child_exit_reason(reason: object) -> bool:
    return isinstance(reason, str) and reason.startswith(CHILD_EXIT_REASON_PREFIXES)


def _bounded_text(value: object, limit: int) -> str:
    text = value if isinstance(value, str) else ""
    text = _SAFE_TEXT.sub(" ", text)
    text = " ".join(text.split())
    return text[:limit]


def _validate_line(value: object) -> int:
    if type(value) is not int or not 0 < value <= MAX_SOURCE_LINE:
        raise ChildDiagnosticError("diagnostic source line is invalid")
    return value


def _validate_reason(value: object) -> str:
    if not isinstance(value, str) or not value or len(value) > MAX_REASON_CHARS:
        raise ChildDiagnosticError("diagnostic reason is invalid")
    if any(ord(character) < 32 for character in value):
        raise ChildDiagnosticError("diagnostic reason contains control characters")
    return value


def _validate_relative_path(value: object, location: str) -> str:
    if not isinstance(value, str) or not value or len(value) > 240:
        raise ChildDiagnosticError("diagnostic source path is invalid")
    path = Path(value)
    if path.is_absolute() or path.suffix != ".py" or any(
        part in ("", ".", "..") for part in path.parts
    ):
        raise ChildDiagnosticError("diagnostic source path is invalid")
    if location == "repository":
        if path.parts[0] not in REPOSITORY_ROOTS:
            raise ChildDiagnosticError("diagnostic source path is outside repository roots")
    elif len(path.parts) > 1 and path.parts[0] not in REPOSITORY_ROOTS:
        raise ChildDiagnosticError("diagnostic fallback path is foreign")
    return path.as_posix()


def _validate_frames(
    value: object, location: str, *, limit: int,
) -> tuple[tuple[str, int], ...]:
    if not isinstance(value, list) or not 1 <= len(value) <= limit:
        raise ChildDiagnosticError("diagnostic frames are malformed")
    frames: list[tuple[str, int]] = []
    for frame in value:
        if not isinstance(frame, dict) or set(frame) != {"file", "line"}:
            raise ChildDiagnosticError("diagnostic frame is malformed")
        frames.append((
            _validate_relative_path(frame["file"], location),
            _validate_line(frame["line"]),
        ))
    return tuple(frames)


def _validate_code(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or value not in FIXTURE_ERROR_CODES:
        raise ChildDiagnosticError("diagnostic error code is not allowlisted")
    return value


def _validate_stop_code(value: object) -> str | None:
    if value is None:
        return None
    if not workflow_stop_code_valid(value):
        raise ChildDiagnosticError("diagnostic stop code is not allowlisted")
    assert isinstance(value, str)
    return value


def _validate_phase(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or value not in FIXTURE_PHASES:
        raise ChildDiagnosticError("diagnostic operation phase is not allowlisted")
    return value


def _validate_workflow_stage(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or value not in WORKFLOW_STAGE_VALUES:
        raise ChildDiagnosticError("diagnostic workflow stage is not allowlisted")
    return value


def _validate_attempt_id(value: object) -> str | None:
    if value is None:
        return None
    if not workflow_attempt_id_valid(value):
        raise ChildDiagnosticError("diagnostic attempt identity is invalid")
    return value


def _validate_return_code(value: object) -> int | None:
    if value is None:
        return None
    if type(value) is not int or not _MIN_RETURN_CODE <= value <= _MAX_RETURN_CODE:
        raise ChildDiagnosticError("diagnostic child return code is invalid")
    return value


def _validate_provider_stage(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or value not in PROVIDER_STAGES:
        raise ChildDiagnosticError("diagnostic provider stage is not allowlisted")
    return value


def _validate_public_invocation(value: object) -> dict[str, object] | None:
    if value is None:
        return None
    normalized = validate_public_invocation(value)
    if normalized is None:
        raise ChildDiagnosticError("diagnostic public invocation is invalid")
    return normalized


def _compact_public_invocation(
    value: dict[str, object], *, drop_events: bool, drop_first: bool,
) -> dict[str, object]:
    compact = dict(value)
    if drop_events:
        compact["events"] = []
        compact["events_overflow"] = compact["event_count"]
    if drop_first:
        compact["first_refusal"] = None
    normalized = validate_public_invocation(compact)
    if normalized is None:
        raise ChildDiagnosticError("diagnostic public invocation is invalid")
    return normalized


def _exception_type(value: object) -> str:
    if not isinstance(value, str) or value not in EXCEPTION_TYPES:
        raise ChildDiagnosticError("diagnostic exception type is not allowlisted")
    return value


def _parse_available(value: dict[str, object]) -> ChildDiagnostic:
    exception_type = _exception_type(value.get("exception_type"))
    reason = _validate_reason(value.get("reason"))
    location = value.get("location")
    if location not in DIAGNOSTIC_LOCATIONS:
        raise ChildDiagnosticError("diagnostic location is invalid")
    assert isinstance(location, str)
    file = _validate_relative_path(value.get("file"), location)
    line = _validate_line(value.get("line"))
    frames = _validate_frames(value.get("frames"), location, limit=MAX_CHILD_FRAMES)
    if frames[0] != (file, line):
        raise ChildDiagnosticError("diagnostic deepest frame is inconsistent")
    raw_chain = value.get("chain")
    if not isinstance(raw_chain, list) or not 1 <= len(raw_chain) <= MAX_CHILD_CHAIN:
        raise ChildDiagnosticError("diagnostic exception chain is malformed")
    chain: list[dict[str, object]] = []
    for index, entry in enumerate(raw_chain):
        if not isinstance(entry, dict) or set(entry) != {
            "relation", "exception_type", "reason", "location", "file",
            "line", "frames",
        }:
            raise ChildDiagnosticError("diagnostic exception chain entry is malformed")
        relation = entry["relation"]
        if not isinstance(relation, str) or relation not in CHILD_RELATIONS:
            raise ChildDiagnosticError("diagnostic exception relation is invalid")
        if index == 0 and relation != "exception":
            raise ChildDiagnosticError("diagnostic exception chain must start with exception")
        entry_location = entry["location"]
        if entry_location not in DIAGNOSTIC_LOCATIONS:
            raise ChildDiagnosticError("diagnostic exception location is invalid")
        assert isinstance(entry_location, str)
        entry_file = _validate_relative_path(entry["file"], entry_location)
        entry_line = _validate_line(entry["line"])
        entry_frames = _validate_frames(
            entry["frames"], entry_location, limit=MAX_CHILD_FRAMES,
        )
        if entry_frames[0] != (entry_file, entry_line):
            raise ChildDiagnosticError("diagnostic exception frame is inconsistent")
        chain.append({
            "relation": relation,
            "exception_type": _exception_type(entry["exception_type"]),
            "reason": _validate_reason(entry["reason"]),
            "location": entry_location,
            "file": entry_file,
            "line": entry_line,
            "frames": [
                {"file": name, "line": number} for name, number in entry_frames
            ],
        })
    primary = chain[0]
    if (
        primary["exception_type"] != exception_type
        or primary["reason"] != reason
        or primary["location"] != location
        or primary["file"] != file
        or primary["line"] != line
        or primary["frames"] != [
            {"file": name, "line": number} for name, number in frames
        ]
    ):
        raise ChildDiagnosticError("diagnostic primary exception is inconsistent")
    operation_phase = _validate_phase(value.get("operation_phase"))
    error_code = _validate_code(value.get("error_code"))
    child_exit_code = value.get("child_exit_code")
    if (
        type(child_exit_code) is not int
        or not _MIN_RETURN_CODE <= child_exit_code <= _MAX_RETURN_CODE
    ):
        raise ChildDiagnosticError("diagnostic child exit code is invalid")
    provider_stage = _validate_provider_stage(value.get("provider_stage"))
    provider_return_code = _validate_return_code(value.get("provider_return_code"))
    if provider_return_code is not None and provider_stage is None:
        raise ChildDiagnosticError("diagnostic provider stage is missing")
    workflow_stage = _validate_workflow_stage(value.get("workflow_stage"))
    attempt_id = _validate_attempt_id(value.get("attempt_id"))
    public_invocation = _validate_public_invocation(value.get("public_invocation"))
    return ChildDiagnostic(
        status="AVAILABLE",
        exception_type=exception_type,
        reason=reason,
        location=location,
        file=file,
        line=line,
        frames=frames,
        chain=tuple(chain),
        operation_phase=operation_phase,
        error_code=error_code,
        child_exit_code=child_exit_code,
        provider_stage=provider_stage,
        provider_return_code=provider_return_code,
        workflow_stage=workflow_stage,
        attempt_id=attempt_id,
        public_invocation=public_invocation,
    )


_RETURN_KEYS = frozenset({
    "record_type", "status", "child_exit_code", "error_code",
    "workflow_stage", "attempt_id",
})
_RETURN_OPTIONAL_KEYS = frozenset({"stop_code", "public_invocation"})


def _parse_return(value: dict[str, object]) -> ChildDiagnostic:
    exit_code = value.get("child_exit_code")
    if (
        type(exit_code) is not int
        or not _MIN_RETURN_CODE <= exit_code <= _MAX_RETURN_CODE
    ):
        raise ChildDiagnosticError("return diagnostic child exit code is invalid")
    return ChildDiagnostic(
        status="AVAILABLE",
        record_type="return",
        child_exit_code=exit_code,
        error_code=_validate_code(value.get("error_code")),
        workflow_stage=_validate_workflow_stage(value.get("workflow_stage")),
        attempt_id=_validate_attempt_id(value.get("attempt_id")),
        stop_code=_validate_stop_code(value.get("stop_code")),
        public_invocation=_validate_public_invocation(value.get("public_invocation")),
    )


_AVAILABLE_KEYS = frozenset({
    "status", "exception_type", "reason", "location", "file", "line",
    "frames", "chain", "operation_phase", "error_code", "child_exit_code",
    "provider_stage", "provider_return_code",
})


def validate_child_payload(data: object) -> ChildDiagnostic:
    """Validate one child file record (with its exact version-1 envelope)."""
    if (
        not isinstance(data, dict)
        or type(data.get("version")) is not int
        or data.get("version") != 1
    ):
        raise ChildDiagnosticError("diagnostic envelope is malformed")
    status = data.get("status")
    if status == "INCOMPLETE":
        if set(data) != {"version", "status"}:
            raise ChildDiagnosticError("incomplete diagnostic is malformed")
        return ChildDiagnostic(status="INCOMPLETE")
    if status != "AVAILABLE":
        raise ChildDiagnosticError("diagnostic status is invalid")
    if data.get("record_type") == "return":
        keys = set(data)
        if not (_RETURN_KEYS | {"version"}) <= keys or keys - (
            _RETURN_KEYS | _RETURN_OPTIONAL_KEYS | {"version"}
        ):
            raise ChildDiagnosticError("return diagnostic record is malformed")
        return _parse_return(data)
    if "record_type" in data:
        raise ChildDiagnosticError("diagnostic record type is invalid")
    required = _AVAILABLE_KEYS | {"version"}
    if (
        not required <= set(data)
        or set(data) - (required | {"workflow_stage", "attempt_id", "public_invocation"})
    ):
        raise ChildDiagnosticError("diagnostic record is malformed")
    return _parse_available(data)


def validate_embedded_child(value: object) -> ChildDiagnostic:
    """Validate one child diagnostic embedded inside an E2E diagnostic record."""
    if not isinstance(value, dict):
        raise ChildDiagnosticError("embedded child diagnostic is malformed")
    status = value.get("status")
    if status == "AVAILABLE":
        if value.get("record_type") == "return":
            keys = set(value)
            if not _RETURN_KEYS <= keys or keys - (
                _RETURN_KEYS | _RETURN_OPTIONAL_KEYS
            ):
                raise ChildDiagnosticError("embedded return diagnostic is malformed")
            return _parse_return(value)
        if "record_type" in value:
            raise ChildDiagnosticError("embedded diagnostic record type is invalid")
        if (
            not _AVAILABLE_KEYS <= set(value)
            or set(value) - (_AVAILABLE_KEYS | {"workflow_stage", "attempt_id", "public_invocation"})
        ):
            raise ChildDiagnosticError("embedded child diagnostic is malformed")
        return _parse_available(value)
    if status in ("INCOMPLETE", "DIAGNOSTIC_UNAVAILABLE"):
        if set(value) != {"status"}:
            raise ChildDiagnosticError("embedded child diagnostic is malformed")
        return ChildDiagnostic(status=status)
    raise ChildDiagnosticError("embedded child diagnostic status is invalid")


def _repository_relative(filename: str) -> str | None:
    try:
        resolved = Path(filename).resolve(strict=False)
        relative = resolved.relative_to(_ROOT)
    except (OSError, ValueError):
        return None
    if not relative.parts or relative.parts[0] not in REPOSITORY_ROOTS:
        return None
    if relative.suffix != ".py":
        return None
    return relative.as_posix()


def _traceback_frames(tb: TracebackType | None) -> list[tuple[str, int]]:
    frames: list[tuple[str, int]] = []
    current = tb
    while current is not None:
        filename = current.tb_frame.f_code.co_filename
        line = current.tb_lineno
        relative = _repository_relative(filename)
        if relative is not None and isinstance(line, int) and 0 < line <= MAX_SOURCE_LINE:
            frames.append((relative, line))
        current = current.tb_next
    frames.reverse()
    return frames


def _sanitized_statement(relative: str, line: int) -> str | None:
    source = linecache.getline(str(_ROOT / relative), line)
    if not source:
        return None
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(source).readline))
    except (IndentationError, SyntaxError, tokenize.TokenError):
        return None
    parts = [
        token.string
        for token in tokens
        if token.type not in _SKIPPED_TOKENS
        and token.string not in ("", "\n")
    ]
    reason = _bounded_text(" ".join(parts), MAX_REASON_CHARS)
    return reason or None


def _safe_exception_type(exc: BaseException) -> str:
    name = type(exc).__name__
    return name if name in EXCEPTION_TYPES else "OTHER_EXCEPTION"


def _failure_category(exc: BaseException) -> str:
    if isinstance(exc, AssertionError):
        return "ASSERTION_FAILED"
    return "EXCEPTION_RAISED"


def _exception_entry(exc: BaseException, relation: str) -> dict[str, object]:
    frames = _traceback_frames(exc.__traceback__)
    if len(frames) > MAX_CHILD_FRAMES:
        raise ChildDiagnosticError("diagnostic frame bound exceeded")
    if frames:
        location = "repository"
        relative, line = frames[0]
        reason = _sanitized_statement(relative, line) or _failure_category(exc)
        frame_pairs = frames
    else:
        location = "fallback"
        relative, line = "child.py", 1
        reason = _failure_category(exc)
        frame_pairs = [(relative, line)]
    return {
        "relation": relation,
        "exception_type": _safe_exception_type(exc),
        "reason": reason,
        "location": location,
        "file": relative,
        "line": line,
        "frames": [{"file": name, "line": number} for name, number in frame_pairs],
    }


def _exception_chain(exc: BaseException) -> list[dict[str, object]]:
    entries: list[dict[str, object]] = []
    seen: set[int] = set()

    def visit(current: BaseException, relation: str) -> None:
        if id(current) in seen:
            return
        seen.add(id(current))
        if len(entries) >= MAX_CHILD_CHAIN:
            raise ChildDiagnosticError("diagnostic chain bound exceeded")
        entries.append(_exception_entry(current, relation))
        cause = getattr(current, "__cause__", None)
        if isinstance(cause, BaseException):
            visit(cause, "cause")
        context = getattr(current, "__context__", None)
        if isinstance(context, BaseException):
            visit(context, "context")

    visit(exc, "exception")
    return entries


def _safe_error_code(exc: BaseException) -> str | None:
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        for attribute in ("code", "error_code"):
            value = getattr(current, attribute, None)
            if isinstance(value, str) and value in FIXTURE_ERROR_CODES:
                return value
        current = getattr(current, "__cause__", None) or getattr(
            current, "__context__", None
        )
        if not isinstance(current, BaseException):
            return None
    return None


def operation_phase_from_state(state_dir: object, operation_id: object) -> str | None:
    """Read only an allowlisted phase from an existing journal operation file."""
    if not isinstance(operation_id, str) or not operation_id:
        return None
    if not isinstance(state_dir, (str, os.PathLike)):
        return None
    operations = Path(state_dir) / "operations"
    try:
        entries = sorted(os.listdir(operations))
    except OSError:
        return None
    for name in entries:
        if not name.endswith(".json") or len(name) > 128:
            continue
        path = operations / name
        try:
            info = os.lstat(path)
            if not stat.S_ISREG(info.st_mode) or info.st_size > 1024 * 1024:
                continue
            descriptor = os.open(
                path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
            )
            try:
                body = os.read(descriptor, 1024 * 1024 + 1)
            finally:
                os.close(descriptor)
            if len(body) > 1024 * 1024:
                continue
            document = json.loads(body.decode("utf-8"))
        except (OSError, UnicodeError, ValueError, RecursionError):
            continue
        if (
            isinstance(document, dict)
            and document.get("operation_id") == operation_id
        ):
            phase = document.get("phase")
            return phase if isinstance(phase, str) and phase in FIXTURE_PHASES else None
    return None


def provider_command_stage(argv: object) -> str:
    """Map one Podman argv to a fixed safe stage without retaining its values."""
    if isinstance(argv, (str, bytes)):
        return "other"
    try:
        command = tuple(argv)  # type: ignore[arg-type]
    except TypeError:
        return "other"
    if not command or any(not isinstance(item, str) for item in command):
        return "other"
    first = command[0]
    second = command[1] if len(command) > 1 else ""
    if first == "--version":
        return "runtime_version"
    if first == "info":
        return "runtime_info"
    if first == "image":
        if second == "exists":
            return "image_exists"
        if second == "inspect":
            return "image_inspect"
        return "other"
    if first in ("volume", "network", "container"):
        if second == "exists":
            return f"{first}_exists"
        if second == "inspect":
            return f"{first}_inspect"
        if second == "create":
            return f"{first}_create"
        if second == "rm":
            return f"{first}_remove"
        return "other"
    if first == "create":
        return "container_create"
    if first == "start":
        return "container_start"
    if first == "stop":
        return "container_stop"
    if first == "ps":
        return "topology_ps"
    return "other"


def build_child_record(
    exc: BaseException,
    *,
    state_dir: object = None,
    operation_id: object = None,
    child_exit_code: int = 1,
    provider_stage: str | None = None,
    provider_return_code: int | None = None,
    workflow_stage: str | None = None,
    attempt_id: str | None = None,
    public_invocation: dict[str, object] | None = None,
) -> dict[str, object]:
    """Build a validated complete record, or an explicit INCOMPLETE marker."""
    try:
        if type(child_exit_code) is not int or not (
            _MIN_RETURN_CODE <= child_exit_code <= _MAX_RETURN_CODE
        ):
            raise ChildDiagnosticError("child exit code is invalid")
        if provider_stage is None and provider_return_code is not None:
            raise ChildDiagnosticError("provider return code has no stage")
        workflow_stage = _validate_workflow_stage(workflow_stage)
        attempt_id = _validate_attempt_id(attempt_id)
        public_invocation = _validate_public_invocation(public_invocation)
        chain = _exception_chain(exc)
        primary = chain[0]
        record: dict[str, object] = {
            "version": 1,
            "status": "AVAILABLE",
            "exception_type": primary["exception_type"],
            "reason": primary["reason"],
            "location": primary["location"],
            "file": primary["file"],
            "line": primary["line"],
            "frames": primary["frames"],
            "chain": chain,
            "operation_phase": operation_phase_from_state(state_dir, operation_id),
            "error_code": _safe_error_code(exc),
            "child_exit_code": child_exit_code,
            "provider_stage": provider_stage,
            "provider_return_code": provider_return_code,
        }
        if workflow_stage is not None:
            record["workflow_stage"] = workflow_stage
        if attempt_id is not None:
            record["attempt_id"] = attempt_id
        if public_invocation is not None:
            record["public_invocation"] = public_invocation
        validate_child_payload(record)
        payload = json.dumps(record, sort_keys=True, separators=(",", ":"))
        if len(payload.encode("utf-8")) > MAX_CHILD_DIAGNOSTIC_BYTES:
            if public_invocation is None:
                raise ChildDiagnosticError("diagnostic byte bound exceeded")
            for drop_events, drop_first in ((True, False), (True, True)):
                record["public_invocation"] = _compact_public_invocation(
                    public_invocation, drop_events=drop_events, drop_first=drop_first,
                )
                payload = json.dumps(record, sort_keys=True, separators=(",", ":"))
                if len(payload.encode("utf-8")) <= MAX_CHILD_DIAGNOSTIC_BYTES:
                    break
            else:
                raise ChildDiagnosticError("diagnostic byte bound exceeded")
        return record
    except Exception:
        return {"version": 1, "status": "INCOMPLETE"}


def build_child_return_record(
    *,
    child_exit_code: int,
    error_code: str | None = None,
    workflow_stage: str | None = None,
    attempt_id: str | None = None,
    stop_code: str | None = None,
    public_invocation: dict[str, object] | None = None,
) -> dict[str, object]:
    """Build one bounded normal-return record, or an explicit INCOMPLETE marker."""
    try:
        if type(child_exit_code) is not int or not (
            _MIN_RETURN_CODE <= child_exit_code <= _MAX_RETURN_CODE
        ):
            raise ChildDiagnosticError("child exit code is invalid")
        record: dict[str, object] = {
            "version": 1,
            "status": "AVAILABLE",
            "record_type": "return",
            "child_exit_code": child_exit_code,
            "error_code": _validate_code(error_code),
            "workflow_stage": _validate_workflow_stage(workflow_stage),
            "attempt_id": _validate_attempt_id(attempt_id),
            "stop_code": _validate_stop_code(stop_code),
        }
        public_invocation = _validate_public_invocation(public_invocation)
        if public_invocation is not None:
            record["public_invocation"] = public_invocation
        validate_child_payload(record)
        payload = json.dumps(record, sort_keys=True, separators=(",", ":"))
        if len(payload.encode("utf-8")) > MAX_CHILD_DIAGNOSTIC_BYTES:
            if public_invocation is None:
                raise ChildDiagnosticError("return diagnostic byte bound exceeded")
            for drop_events, drop_first in ((True, False), (True, True)):
                record["public_invocation"] = _compact_public_invocation(
                    public_invocation, drop_events=drop_events, drop_first=drop_first,
                )
                payload = json.dumps(record, sort_keys=True, separators=(",", ":"))
                if len(payload.encode("utf-8")) <= MAX_CHILD_DIAGNOSTIC_BYTES:
                    break
            else:
                raise ChildDiagnosticError("return diagnostic byte bound exceeded")
        return record
    except Exception:
        return {"version": 1, "status": "INCOMPLETE"}


def _write_private_json(destination: Path, payload: bytes) -> None:
    if not isinstance(destination, Path):
        raise ChildDiagnosticError("diagnostic destination is invalid")
    raw = os.fspath(destination)
    if not raw or not os.path.isabs(raw) or "\0" in raw:
        raise ChildDiagnosticError("diagnostic destination is invalid")
    parent_path = destination.parent
    try:
        parent = os.open(
            os.fspath(parent_path),
            os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0),
        )
    except OSError:
        raise ChildDiagnosticError("diagnostic directory is unavailable or unsafe") from None
    try:
        info = os.fstat(parent)
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
        ):
            raise ChildDiagnosticError("diagnostic directory is not private")
        try:
            existing = os.stat(
                destination.name, dir_fd=parent, follow_symlinks=False,
            )
        except FileNotFoundError:
            existing = None
        except OSError:
            raise ChildDiagnosticError("diagnostic destination is unsafe") from None
        if existing is not None:
            raise ChildDiagnosticError("diagnostic destination already exists")
        temporary = f".{destination.name}.{uuid.uuid4().hex}.tmp"
        created = False
        try:
            descriptor = os.open(
                temporary,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                0o600,
                dir_fd=parent,
            )
            created = True
            try:
                os.fchmod(descriptor, 0o600)
                offset = 0
                while offset < len(payload):
                    offset += os.write(descriptor, payload[offset:])
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
            os.replace(
                temporary, destination.name, src_dir_fd=parent, dst_dir_fd=parent,
            )
            created = False
            os.fsync(parent)
        finally:
            if created:
                try:
                    os.unlink(temporary, dir_fd=parent)
                except OSError:
                    pass
    except ChildDiagnosticError:
        raise
    except OSError:
        raise ChildDiagnosticError("diagnostic record could not be written") from None
    finally:
        os.close(parent)


def emit_child_diagnostic(
    destination: object,
    exc: BaseException,
    *,
    state_dir: object = None,
    operation_id: object = None,
    child_exit_code: int = 1,
    provider_stage: str | None = None,
    provider_return_code: int | None = None,
    workflow_stage: str | None = None,
    attempt_id: str | None = None,
    public_invocation: dict[str, object] | None = None,
) -> bool:
    """Write one private diagnostic record; never replace the child failure."""
    if not isinstance(destination, (str, os.PathLike)) or not str(destination):
        return False
    path = Path(destination)
    try:
        record = build_child_record(
            exc,
            state_dir=state_dir,
            operation_id=operation_id,
            child_exit_code=child_exit_code,
            provider_stage=provider_stage,
            provider_return_code=provider_return_code,
            workflow_stage=workflow_stage,
            attempt_id=attempt_id,
            public_invocation=public_invocation,
        )
        data = (json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n").encode(
            "utf-8",
        )
        _write_private_json(path, data)
        return True
    except Exception:
        return False


def emit_child_return(
    destination: object,
    *,
    child_exit_code: int,
    error_code: str | None = None,
    workflow_stage: str | None = None,
    attempt_id: str | None = None,
    stop_code: str | None = None,
    public_invocation: dict[str, object] | None = None,
) -> bool:
    """Write one private normal-return record; never replace prior evidence."""
    if not isinstance(destination, (str, os.PathLike)) or not str(destination):
        return False
    path = Path(destination)
    try:
        record = build_child_return_record(
            child_exit_code=child_exit_code,
            error_code=error_code,
            workflow_stage=workflow_stage,
            attempt_id=attempt_id,
            stop_code=stop_code,
            public_invocation=public_invocation,
        )
        data = (json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n").encode(
            "utf-8",
        )
        _write_private_json(path, data)
        return True
    except Exception:
        return False


def read_child_diagnostic(
    path: object, *, expected_exit_code: int | None = None,
) -> ChildDiagnostic:
    """Strictly validate one child record file before attaching its evidence."""
    if not isinstance(path, (str, os.PathLike)):
        raise ChildDiagnosticError("diagnostic path is invalid")
    target = Path(path)
    raw = os.fspath(target)
    if not raw or not os.path.isabs(raw) or "\0" in raw:
        raise ChildDiagnosticError("diagnostic path is invalid")
    try:
        parent = os.open(
            os.fspath(target.parent),
            os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0),
        )
    except OSError:
        raise ChildDiagnosticError("diagnostic directory is unavailable or unsafe") from None
    try:
        parent_info = os.fstat(parent)
        if (
            not stat.S_ISDIR(parent_info.st_mode)
            or parent_info.st_uid != os.getuid()
            or parent_info.st_mode & 0o077
        ):
            raise ChildDiagnosticError("diagnostic directory is not private")
        try:
            descriptor = os.open(
                target.name,
                os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
                dir_fd=parent,
            )
        except OSError:
            raise ChildDiagnosticError("diagnostic record is unavailable or unsafe") from None
        try:
            info = os.fstat(descriptor)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or info.st_nlink != 1
                or info.st_mode & 0o077
                or info.st_size > MAX_CHILD_DIAGNOSTIC_BYTES
            ):
                raise ChildDiagnosticError("diagnostic record is unavailable or unsafe")
            body = os.read(descriptor, MAX_CHILD_DIAGNOSTIC_BYTES + 1)
        finally:
            os.close(descriptor)
    finally:
        os.close(parent)
    if len(body) > MAX_CHILD_DIAGNOSTIC_BYTES:
        raise ChildDiagnosticError("diagnostic record exceeds its byte bound")
    try:
        data = json.loads(body.decode("utf-8"))
    except (UnicodeError, ValueError, RecursionError):
        raise ChildDiagnosticError("diagnostic record is malformed") from None
    diagnostic = validate_child_payload(data)
    if (
        expected_exit_code is not None
        and diagnostic.status == "AVAILABLE"
        and diagnostic.child_exit_code != expected_exit_code
    ):
        raise ChildDiagnosticError("diagnostic child exit code does not match")
    return diagnostic


def child_diagnostic_for_exception(
    exc: AssertionError, marker_kind: str, exit_code: int,
) -> ChildDiagnostic:
    """Resolve one marker's safe child record, falling back to unavailable."""
    try:
        path = getattr(exc, CHILD_DIAGNOSTIC_PATH_ATTRIBUTE, None)
    except Exception:
        return ChildDiagnostic(status="DIAGNOSTIC_UNAVAILABLE")
    if not isinstance(path, str) or not path:
        return ChildDiagnostic(status="DIAGNOSTIC_UNAVAILABLE")
    try:
        diagnostic = read_child_diagnostic(path, expected_exit_code=exit_code)
    except ChildDiagnosticError:
        return ChildDiagnostic(status="DIAGNOSTIC_UNAVAILABLE")
    if diagnostic.status == "INCOMPLETE":
        return diagnostic
    return diagnostic


def safe_child_summary(diagnostic: ChildDiagnostic) -> str:
    if diagnostic.status == "INCOMPLETE":
        return "child=DIAGNOSTIC_INCOMPLETE"
    if diagnostic.status != "AVAILABLE":
        return "child=DIAGNOSTIC_UNAVAILABLE"
    if diagnostic.record_type == "return":
        parts = [
            "child_exit=" + str(diagnostic.child_exit_code),
            "child_record=return",
        ]
        if diagnostic.error_code is not None:
            parts.append("child_error_code=" + diagnostic.error_code)
        if diagnostic.workflow_stage is not None:
            parts.append("child_workflow_stage=" + diagnostic.workflow_stage)
        if diagnostic.attempt_id is not None:
            parts.append("child_attempt_id=" + diagnostic.attempt_id)
        if diagnostic.stop_code is not None:
            parts.append("child_stop_code=" + diagnostic.stop_code)
        if diagnostic.public_invocation is not None:
            parts.append(public_invocation_summary(diagnostic.public_invocation))
        return " ".join(parts)
    parts = [
        "child_exit=" + str(diagnostic.child_exit_code),
        "child_exception=" + str(diagnostic.exception_type),
        "child_reason=" + _bounded_text(diagnostic.reason, MAX_REASON_CHARS),
        f"child_location={diagnostic.location}:{diagnostic.file}:{diagnostic.line}",
    ]
    if diagnostic.operation_phase is not None:
        parts.append("child_operation_phase=" + diagnostic.operation_phase)
    if diagnostic.error_code is not None:
        parts.append("child_error_code=" + diagnostic.error_code)
    if diagnostic.provider_stage is not None:
        parts.append("child_provider_stage=" + diagnostic.provider_stage)
    if diagnostic.provider_return_code is not None:
        parts.append("child_provider_return_code=" + str(diagnostic.provider_return_code))
    if diagnostic.workflow_stage is not None:
        parts.append("child_workflow_stage=" + diagnostic.workflow_stage)
    if diagnostic.attempt_id is not None:
        parts.append("child_attempt_id=" + diagnostic.attempt_id)
    if diagnostic.public_invocation is not None:
        parts.append(public_invocation_summary(diagnostic.public_invocation))
    return " ".join(parts)
