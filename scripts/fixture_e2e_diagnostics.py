"""Gate-only pytest diagnostics for failed mandatory fixture VERIFY cases.

The plugin retains a small, allowlisted failure record for each failed required
case phase. It never copies exception text, ``longrepr``, traceback locals or
captured streams. The raw pytest report is replaced with the same safe summary
before terminal and JUnit rendering so private values cannot leak through those
channels.
"""
from __future__ import annotations

import io
import json
import linecache
import os
import re
import sys
import tokenize
from pathlib import Path
from types import TracebackType

import pytest

from fixture_e2e_schema import (
    EXCEPTION_TYPES,
    FIXTURE_ERROR_CODES,
    FIXTURE_PHASES,
    HELPER_FAILURE_CODES,
    HELPER_FAILURE_ID_POSITIONS,
    MAX_DIAGNOSTIC_BYTES,
    MAX_FAILURE_IDS,
    MAX_FRAMES,
    MAX_REASON_CHARS,
    MAX_SOURCE_LINE,
    NATIVE_EVIDENCE_COMPLETENESS,
    NATIVE_EVIDENCE_KEYS,
    NATIVE_EVIDENCE_OPTIONAL_KEYS,
    NATIVE_EXIT_CODE_MAX,
    NATIVE_EXIT_CODE_MIN,
    NATIVE_HELPER_MATCH_COUNTS,
    NATIVE_PERSISTENCE_STATES,
    NATIVE_TERMINAL_OUTCOMES,
    NATIVE_WITNESS_KEYS,
    NATIVE_WITNESS_NAMESPACE_MODES,
    NATIVE_WITNESS_REASON_CODES,
    NATIVE_WITNESS_STATUSES,
    PROCESS_FORMS,
    PUBLIC_CHECK_OBSERVATION_INVALID,
    PUBLIC_INVOCATION_UNAVAILABLE,
    PUBLIC_WORKFLOW_FAILURE_INVALID,
    execution_failure_summary,
    no_change_summary,
    native_witness_combination_valid,
    normalize_r14_aggregate,
    normalize_r14_context,
    public_invocation_summary,
    validate_native_command_shape,
    validate_public_invocation,
    REPOSITORY_ROOTS,
    TEARDOWN_CAUSE_CODES,
    TEARDOWN_CONTEXTS,
    TEARDOWN_RESOURCE_KINDS,
    WORKFLOW_STAGE_UNCLASSIFIED,
    WORKFLOW_STAGES,
    normalize_workflow_observation,
    validate_public_check_observation,
    validate_public_workflow_failure,
    workflow_attempt_id_valid,
)
from fixture_child_diagnostics import (
    ChildDiagnostic,
    RUNTIME_CHILD_EXIT_ATTRIBUTE,
    WORKFLOW_CHILD_EXIT_ATTRIBUTE,
    child_diagnostic_for_exception,
    child_exit_marker,
    safe_child_summary,
    validate_embedded_child,
)

_ROOT = Path(__file__).resolve().parents[1]
_REQUIRED_OPTION = "--fixture-required-test"
_DIRECTORY_OPTION = "--fixture-diagnostic-dir"
_CASE_ID = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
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

_STATE: dict[str, object] = {"required": (), "errors": []}
_H14_CASE_ID = "test_h14_workflow_cancellation_before_and_after_launch"
_P25_CASE_ID = "test_p25_public_resume_retained_and_crash_continuation"
_P28_CASE_ID = "test_p28_public_cancellation_crash_reconciliation_refusals"
_WORKFLOW_CHILD_EXIT_CASES = frozenset({
    _H14_CASE_ID, _P25_CASE_ID, _P28_CASE_ID,
})
_MIN_RETURN_CODE = -255
_MAX_RETURN_CODE = 255
_UNSET = object()
_CHILD_DIAGNOSTIC_SNAPSHOT_ATTRIBUTE = "child_diagnostic_snapshot"
_PUBLIC_INVOCATION_SNAPSHOT_ATTRIBUTE = "public_invocation_snapshot"


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        _DIRECTORY_OPTION,
        action="store",
        default=None,
        metavar="DIR",
        help="Private directory for bounded failed-case diagnostic records.",
    )


def _required(config: pytest.Config) -> tuple[str, ...]:
    values = config.getoption(_REQUIRED_OPTION, default=[])
    if not isinstance(values, list):
        return ()
    return tuple(dict.fromkeys(value for value in values if isinstance(value, str) and value))


def pytest_configure(config: pytest.Config) -> None:
    _STATE["required"] = _required(config)
    _STATE["errors"] = []


def _diagnostic_directory(config: pytest.Config) -> Path | None:
    value = config.getoption(_DIRECTORY_OPTION, default=None)
    if not isinstance(value, str) or not value:
        return None
    return Path(value)


def _bounded_text(value: object, limit: int) -> str:
    text = value if isinstance(value, str) else ""
    text = _SAFE_TEXT.sub(" ", text)
    text = " ".join(text.split())
    return text[:limit]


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
    # Deepest first, then keep only the bounded nearest frames.
    frames.reverse()
    return frames[:MAX_FRAMES]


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


def _failure_category(exc: BaseException) -> str:
    if isinstance(exc, AssertionError):
        return "ASSERTION_FAILED"
    return "EXCEPTION_RAISED"


def _valid_child_code(code: object) -> int | None:
    if type(code) is not int or not _MIN_RETURN_CODE <= code <= _MAX_RETURN_CODE:
        return None
    return code


def _child_diagnostic_for_exit(
    exc: BaseException, kind: str, exit_code: int,
) -> ChildDiagnostic:
    diagnostic = child_diagnostic_for_exception(exc, kind, exit_code)
    try:
        snapshot = getattr(exc, _CHILD_DIAGNOSTIC_SNAPSHOT_ATTRIBUTE, _UNSET)
    except Exception:
        return ChildDiagnostic(status="DIAGNOSTIC_UNAVAILABLE")
    if snapshot is _UNSET:
        return diagnostic
    if not isinstance(snapshot, dict) or snapshot != diagnostic.payload():
        return ChildDiagnostic(status="DIAGNOSTIC_UNAVAILABLE")
    return diagnostic


def _child_exit_evidence(
    item: pytest.Item, phase: str, exc: BaseException,
) -> tuple[str | None, ChildDiagnostic | None]:
    """Retain only validated unexpected-child-exit markers and safe records."""
    if not isinstance(exc, AssertionError) or phase != "call":
        return None, None
    if item.nodeid.rsplit("::", 1)[-1] in _WORKFLOW_CHILD_EXIT_CASES:
        try:
            code = getattr(exc, WORKFLOW_CHILD_EXIT_ATTRIBUTE, _UNSET)
        except Exception:
            return "ASSERTION_FAILED", None
        valid = _valid_child_code(code)
        if valid is None:
            return "ASSERTION_FAILED", None
        return (
            child_exit_marker("workflow", valid),
            _child_diagnostic_for_exit(exc, "workflow", valid),
        )
    try:
        code = getattr(exc, RUNTIME_CHILD_EXIT_ATTRIBUTE, _UNSET)
    except Exception:
        return None, None
    if code is _UNSET:
        return None, None
    valid = _valid_child_code(code)
    if valid is None:
        return None, None
    return (
        child_exit_marker("runtime", valid),
        _child_diagnostic_for_exit(exc, "runtime", valid),
    )


def _exception_type(exc: BaseException) -> str:
    name = type(exc).__name__
    return name if name in EXCEPTION_TYPES else "OTHER_EXCEPTION"


def _fallback_location(item: pytest.Item) -> tuple[str, int]:
    path = Path(str(item.path))
    try:
        relative = path.resolve(strict=False).relative_to(_ROOT).as_posix()
    except (OSError, ValueError):
        relative = path.name
    raw_line = item.location[1] if len(item.location) > 1 else 0
    line = raw_line + 1 if isinstance(raw_line, int) and raw_line >= 0 else 1
    return _bounded_text(relative, 240) or "test-case.py", min(max(1, line), MAX_SOURCE_LINE)


def _reason_and_location(
    item: pytest.Item, exc: BaseException, tb: TracebackType | None,
) -> tuple[str, str, str, int, list[tuple[str, int]]]:
    frames = _traceback_frames(tb)
    if frames:
        relative, line = frames[0]
        reason = _sanitized_statement(relative, line) or _failure_category(exc)
        return reason, "repository", relative, line, frames
    relative, line = _fallback_location(item)
    return _failure_category(exc), "fallback", relative, line, [(relative, line)]


def _cause_record(
    item: pytest.Item, exc: BaseException,
) -> dict[str, object] | None:
    cause = getattr(exc, "__cause__", None)
    if not isinstance(cause, BaseException) or cause is exc:
        return None
    reason, location, relative, line, frames = _reason_and_location(
        item, cause, cause.__traceback__,
    )
    return {
        "exception_type": _exception_type(cause),
        "reason": reason,
        "location": location,
        "file": relative,
        "line": line,
        "frames": [{"file": name, "line": number} for name, number in frames],
    }


def _valid_phase(value: object) -> str | None:
    return value if isinstance(value, str) and value in FIXTURE_PHASES else None


def _valid_code(value: object) -> str | None:
    return value if isinstance(value, str) and value in FIXTURE_ERROR_CODES else None


def _valid_process_form(value: object) -> str | None:
    return value if isinstance(value, str) and value in PROCESS_FORMS else None


def _teardown_evidence(exc: BaseException) -> dict[str, str] | None:
    if type(exc).__name__ != "TeardownError":
        return None
    try:
        raw = getattr(exc, "teardown_evidence", None)
    except Exception:
        return None
    if not isinstance(raw, tuple) or len(raw) != 3:
        return None
    context, resource_kind, cause_code = raw
    if type(context) is not str or context not in TEARDOWN_CONTEXTS:
        return None
    if type(resource_kind) is not str or resource_kind not in TEARDOWN_RESOURCE_KINDS:
        return None
    if type(cause_code) is not str or cause_code not in TEARDOWN_CAUSE_CODES:
        return None
    return {
        "context": context,
        "resource_kind": resource_kind,
        "cause_code": cause_code,
    }


def _workflow_stage(value: object) -> str:
    if isinstance(value, str) and value in WORKFLOW_STAGES:
        return value
    return WORKFLOW_STAGE_UNCLASSIFIED


def _workflow_attempt_id(value: object) -> str | None:
    return value if workflow_attempt_id_valid(value) else None


def _valid_failure_ids(value: object) -> list[str] | None:
    if not isinstance(value, list) or len(value) > MAX_FAILURE_IDS:
        return None
    previous = -1
    result: list[str] = []
    for item in value:
        if not isinstance(item, str):
            return None
        position = HELPER_FAILURE_ID_POSITIONS.get(item)
        if position is None or position <= previous:
            return None
        previous = position
        result.append(item)
    return result


def _valid_native_evidence(value: object) -> dict[str, object] | None:
    if not isinstance(value, dict) or not (
        NATIVE_EVIDENCE_KEYS <= set(value)
        <= NATIVE_EVIDENCE_KEYS | NATIVE_EVIDENCE_OPTIONAL_KEYS
    ):
        return None
    if not isinstance(value["evidence_complete"], str) or (
        value["evidence_complete"] not in NATIVE_EVIDENCE_COMPLETENESS
    ):
        return None
    if not isinstance(value["helper_match_count"], str) or (
        value["helper_match_count"] not in NATIVE_HELPER_MATCH_COUNTS
    ):
        return None
    if not isinstance(value["terminal_outcome"], str) or (
        value["terminal_outcome"] not in NATIVE_TERMINAL_OUTCOMES
    ):
        return None
    if not isinstance(value["host_persistence"], str) or (
        value["host_persistence"] not in NATIVE_PERSISTENCE_STATES
    ):
        return None
    exit_code = value["terminal_exit_code"]
    if exit_code is not None and (
        type(exit_code) is not int
        or not NATIVE_EXIT_CODE_MIN <= exit_code <= NATIVE_EXIT_CODE_MAX
    ):
        return None
    failure_code = value["helper_failure_code"]
    if failure_code is not None and (
        not isinstance(failure_code, str)
        or failure_code not in HELPER_FAILURE_CODES
    ):
        return None
    failure_ids = _valid_failure_ids(value["failure_ids"])
    if failure_ids is None:
        return None
    if failure_ids and (
        value["evidence_complete"] != "COMPLETE"
        or value["helper_match_count"] != "ONE"
        or value["terminal_outcome"] != "FAILURE"
        or failure_code is None
    ):
        return None
    result: dict[str, object] = {
        "evidence_complete": str(value["evidence_complete"]),
        "helper_match_count": str(value["helper_match_count"]),
        "terminal_outcome": str(value["terminal_outcome"]),
        "terminal_exit_code": exit_code,
        "helper_failure_code": failure_code,
        "host_persistence": str(value["host_persistence"]),
        "failure_ids": failure_ids,
    }
    if "command_shape" in value:
        shape = validate_native_command_shape(value["command_shape"])
        if shape is None or value["helper_match_count"] == "ONE":
            return None
        result["command_shape"] = shape
    return result


def _valid_native_witness(value: object) -> dict[str, str] | None:
    if not isinstance(value, dict) or set(value) != NATIVE_WITNESS_KEYS:
        return None
    status = value["status"]
    mode = value["namespace_mode"]
    reason = value["reason_code"]
    if not isinstance(status, str) or status not in NATIVE_WITNESS_STATUSES:
        return None
    if not isinstance(mode, str) or mode not in NATIVE_WITNESS_NAMESPACE_MODES:
        return None
    if not isinstance(reason, str) or reason not in NATIVE_WITNESS_REASON_CODES:
        return None
    if not native_witness_combination_valid(status, mode, reason):
        return None
    return {
        "status": status,
        "namespace_mode": mode,
        "reason_code": reason,
    }


def _public_workflow_failure_evidence(exc: BaseException) -> dict[str, object] | None:
    try:
        raw = getattr(exc, "public_workflow_failure", _UNSET)
    except Exception:
        return None
    if raw is _UNSET:
        return None
    normalized = validate_public_workflow_failure(raw)
    if normalized is None:
        return dict(PUBLIC_WORKFLOW_FAILURE_INVALID)
    return normalized


def _public_check_observation_evidence(exc: BaseException) -> dict[str, object] | None:
    try:
        raw = getattr(exc, "public_check_observation", _UNSET)
    except Exception:
        return None
    if raw is _UNSET:
        return None
    normalized = validate_public_check_observation(raw)
    if normalized is None:
        return dict(PUBLIC_CHECK_OBSERVATION_INVALID)
    return normalized


def _public_invocation_evidence(exc: BaseException) -> dict[str, object] | None:
    try:
        raw = getattr(exc, "public_invocation", _UNSET)
    except Exception:
        return None
    if raw is _UNSET:
        return None
    if raw == PUBLIC_INVOCATION_UNAVAILABLE:
        return dict(PUBLIC_INVOCATION_UNAVAILABLE)
    normalized = validate_public_invocation(raw)
    if normalized is None:
        return dict(PUBLIC_INVOCATION_UNAVAILABLE)
    try:
        snapshot = getattr(exc, _PUBLIC_INVOCATION_SNAPSHOT_ATTRIBUTE, _UNSET)
    except Exception:
        return dict(PUBLIC_INVOCATION_UNAVAILABLE)
    if snapshot is not _UNSET:
        if snapshot == PUBLIC_INVOCATION_UNAVAILABLE:
            return dict(PUBLIC_INVOCATION_UNAVAILABLE)
        normalized_snapshot = validate_public_invocation(snapshot)
        if normalized_snapshot is None or normalized_snapshot != normalized:
            return dict(PUBLIC_INVOCATION_UNAVAILABLE)
    return normalized


def _r14_context_evidence(exc: BaseException) -> dict[str, object] | None:
    try:
        raw = getattr(exc, "r14_context", _UNSET)
    except Exception:
        return None
    if raw is _UNSET:
        return None
    try:
        return normalize_r14_context(raw)
    except Exception:
        return normalize_r14_context(None)


def _r14_aggregate_evidence(exc: BaseException) -> dict[str, object] | None:
    try:
        raw = getattr(exc, "r14_failure_aggregate", _UNSET)
    except Exception:
        return None
    if raw is _UNSET:
        return None
    try:
        return normalize_r14_aggregate(raw)
    except Exception:
        return normalize_r14_aggregate(None)


def _operation_evidence(item: pytest.Item) -> tuple[str | None, str | None]:
    case = item.funcargs.get("case")
    attempt_id = item.funcargs.get("attempt_id")
    if not isinstance(case, Path) or not isinstance(attempt_id, str) or not attempt_id:
        return None, None
    try:
        from codegrinder.fixture_lifecycle import FixtureStore

        operation = FixtureStore(case / "state").read_operation(attempt_id)
    except Exception:
        return None, None
    if not isinstance(operation, dict):
        return None, None
    error = operation.get("error")
    code = error.get("code") if isinstance(error, dict) else None
    return _valid_phase(operation.get("phase")), _valid_code(code)


def _lifecycle_evidence(exc: BaseException, item: pytest.Item) -> tuple[str | None, str | None]:
    phase = _valid_phase(getattr(exc, "phase", None))
    if phase is None:
        phase = _valid_phase(getattr(exc, "cleanup_phase", None))
    code = _valid_code(getattr(exc, "code", None))
    operation_phase, operation_code = _operation_evidence(item)
    if phase is None:
        phase = operation_phase
    if code is None:
        code = operation_code
    return phase, code


def _build_record(
    item: pytest.Item, report: pytest.TestReport, excinfo: pytest.ExceptionInfo[BaseException],
) -> dict[str, object]:
    exc = excinfo.value
    if not isinstance(exc, BaseException):
        raise RuntimeError("exception information is unavailable")
    reason, location, relative, line, frames = _reason_and_location(
        item, exc, excinfo.tb,
    )
    override, child = _child_exit_evidence(item, report.when, exc)
    if override is not None:
        reason = override
    exception_type = _exception_type(exc)
    fixture_phase, error_code = _lifecycle_evidence(exc, item)
    process_form = _valid_process_form(getattr(exc, "process_form", None))
    teardown = _teardown_evidence(exc)
    native_evidence = _valid_native_evidence(getattr(exc, "native_evidence", None))
    native_witness = _valid_native_witness(getattr(exc, "native_witness", None))
    case_id = report.nodeid.rsplit("::", 1)[-1]
    if _CASE_ID.fullmatch(case_id) is None:
        raise RuntimeError("case identity is invalid")
    record = {
        "case_id": case_id,
        "node_id": report.nodeid,
        "phase": report.when,
        "exception_type": exception_type,
        "reason": reason,
        "location": location,
        "file": relative,
        "line": line,
        "frames": [{"file": name, "line": number} for name, number in frames],
        "fixture_phase": fixture_phase,
        "error_code": error_code,
        "process_form": process_form,
        "cause": _cause_record(item, exc),
    }
    if teardown is not None:
        record["teardown"] = teardown
    if native_evidence is not None:
        record["native_evidence"] = native_evidence
    if native_witness is not None:
        record["native_witness"] = native_witness
    raw_workflow_stage = getattr(exc, "workflow_stage", _UNSET)
    if raw_workflow_stage is not _UNSET:
        record["workflow_stage"] = _workflow_stage(raw_workflow_stage)
    raw_workflow_observation = getattr(exc, "workflow_observation", _UNSET)
    if raw_workflow_observation is not _UNSET:
        record["workflow_observation"] = normalize_workflow_observation(
            raw_workflow_observation,
        )
    raw_attempt_id = getattr(exc, "workflow_attempt_id", _UNSET)
    if raw_attempt_id is not _UNSET:
        try:
            attempt_id = _workflow_attempt_id(raw_attempt_id)
        except Exception:
            attempt_id = None
        if attempt_id is not None:
            record["workflow_attempt_id"] = attempt_id
    public_failure = _public_workflow_failure_evidence(exc)
    if public_failure is not None:
        record["public_workflow_failure"] = public_failure
    public_check = _public_check_observation_evidence(exc)
    if public_check is not None:
        record["public_check_observation"] = public_check
    public_invocation = _public_invocation_evidence(exc)
    if public_invocation is not None:
        record["public_invocation"] = public_invocation
    r14_context = _r14_context_evidence(exc)
    if r14_context is not None:
        record["r14_context"] = r14_context
    r14_aggregate = _r14_aggregate_evidence(exc)
    if r14_aggregate is not None:
        record["r14_aggregate"] = r14_aggregate
    if child is not None:
        record["child"] = child.payload()
    return record


def _write_record(directory: Path, record: dict[str, object]) -> None:
    directory.mkdir(mode=0o700, exist_ok=True)
    if directory.is_symlink() or not directory.is_dir():
        raise RuntimeError("diagnostic directory is unsafe")
    if directory.stat().st_mode & 0o077:
        raise RuntimeError("diagnostic directory is not private")
    def encode(value: dict[str, object]) -> bytes:
        return (
            json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n"
        ).encode("utf-8")

    payload = encode(record)
    if len(payload) > MAX_DIAGNOSTIC_BYTES:
        raw_invocation = record.get("public_invocation")
        normalized = validate_public_invocation(raw_invocation)
        if normalized is not None:
            for drop_first in (False, True):
                compact = dict(normalized)
                compact["events"] = []
                compact["events_overflow"] = compact["event_count"]
                if drop_first:
                    compact["first_refusal"] = None
                normalized_compact = validate_public_invocation(compact)
                if normalized_compact is None:
                    break
                record["public_invocation"] = normalized_compact
                payload = encode(record)
                if len(payload) <= MAX_DIAGNOSTIC_BYTES:
                    break
    if len(payload) > MAX_DIAGNOSTIC_BYTES:
        raise RuntimeError("diagnostic record exceeds its bound")
    path = directory / f"{record['case_id']}.{record['phase']}.json"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(payload)
    except BaseException:
        try:
            os.close(descriptor)
        except OSError:
            pass
        raise


def _r14_aggregate_summary(aggregate: dict[str, object]) -> str:
    preceding = aggregate.get("preceding")
    if isinstance(preceding, dict):
        preceding_text = (
            f"{preceding.get('stage')}/"
            f"{preceding.get('failure_kind')}/"
            f"{preceding.get('code') or 'NONE'}"
        )
    else:
        preceding_text = "NONE"
    failures = aggregate.get("cleanup_failures")
    failure_text = ",".join(
        f"{entry.get('harness')}:{entry.get('context')}/"
        f"{entry.get('resource_kind')}/{entry.get('cause_code')}"
        for entry in failures
        if isinstance(entry, dict)
    ) if isinstance(failures, list) else ""
    return (
        f"r14_aggregate=preceding={preceding_text},"
        f"cleanup={failure_text or 'NONE'}"
    )


def _safe_summary(record: dict[str, object]) -> str:
    parts = [
        "FIXTURE DIAGNOSTIC",
        f"case={record.get('case_id')}",
        f"phase={record.get('phase')}",
        f"exception={record.get('exception_type')}",
        f"reason={record.get('reason')}",
        f"location={record.get('location')}:{record.get('file')}:{record.get('line')}",
    ]
    if record.get("fixture_phase") is not None:
        parts.append(f"fixture_phase={record.get('fixture_phase')}")
    if record.get("error_code") is not None:
        parts.append(f"error_code={record.get('error_code')}")
    if record.get("process_form") is not None:
        parts.append(f"process_form={record.get('process_form')}")
    teardown = record.get("teardown")
    if isinstance(teardown, dict):
        parts.append(
            "teardown="
            f"{teardown.get('context')},"
            f"{teardown.get('resource_kind')},"
            f"{teardown.get('cause_code')}"
        )
    native = record.get("native_evidence")
    if isinstance(native, dict):
        failure_ids = native.get("failure_ids")
        ids_text = (
            ",".join(failure_ids)
            if isinstance(failure_ids, list) and failure_ids else "NONE"
        )
        parts.append(
            "native_evidence="
            f"{native.get('evidence_complete')},"
            f"{native.get('helper_match_count')},"
            f"{native.get('terminal_outcome')},"
            f"exit={native.get('terminal_exit_code')},"
            f"helper={native.get('helper_failure_code')},"
            f"persistence={native.get('host_persistence')},"
            f"failure_ids={ids_text}"
        )
        shape = native.get("command_shape")
        if isinstance(shape, dict):
            parts.append(
                "command_shape="
                f"{shape.get('expected_path_references')},"
                f"interpreter={shape.get('interpreter_exact')},"
                f"nonce_literal={shape.get('nonce_literal_present')},"
                f"nonce_arg={shape.get('nonce_separate_argument')},"
                f"extra_syntax={shape.get('extra_shell_syntax')},"
                f"terminal={shape.get('terminal_seen')},"
                f"frame={shape.get('frame_parseable_completed')}"
            )
    witness = record.get("native_witness")
    if isinstance(witness, dict):
        parts.append(
            "native_witness="
            f"{witness.get('status')},"
            f"{witness.get('namespace_mode')},"
            f"{witness.get('reason_code')}"
        )
    cause = record.get("cause")
    if isinstance(cause, dict):
        parts.append(f"cause_exception={cause.get('exception_type')}")
        parts.append(f"cause_reason={cause.get('reason')}")
        parts.append(
            f"cause_location={cause.get('location')}:"
            f"{cause.get('file')}:{cause.get('line')}"
        )
    if "child" in record:
        try:
            child = validate_embedded_child(record["child"])
        except Exception:
            parts.append("child=DIAGNOSTIC_UNAVAILABLE")
        else:
            parts.append(safe_child_summary(child))
    if record.get("workflow_stage") is not None:
        parts.append(f"workflow_stage={record.get('workflow_stage')}")
    if record.get("workflow_observation") is not None:
        parts.append(
            f"workflow_observation={record.get('workflow_observation')}"
        )
    if record.get("workflow_attempt_id") is not None:
        parts.append(
            f"workflow_attempt_id={record.get('workflow_attempt_id')}"
        )
    public_failure = record.get("public_workflow_failure")
    if isinstance(public_failure, dict):
        parts.append(
            "public_failure="
            f"correlation_status={public_failure.get('correlation_status')},"
            f"workflow_stage={public_failure.get('workflow_stage')},"
            f"attempt_id={public_failure.get('attempt_id')},"
            f"stop_code={public_failure.get('stop_code')},"
            f"step_stage={public_failure.get('step_stage')},"
            f"step_verdict={public_failure.get('step_verdict')}"
            + execution_failure_summary(public_failure.get("execution_failure"))
            + no_change_summary(public_failure.get("no_change"))
        )
    public_check = record.get("public_check_observation")
    if isinstance(public_check, dict):
        parts.append(
            "public_check="
            f"status={public_check.get('status')},"
            f"index={public_check.get('index')},"
            f"exit_code={public_check.get('exit_code')},"
            f"classification={public_check.get('classification')},"
            f"reason={public_check.get('reason')},"
            f"report_outcome={public_check.get('report_outcome')},"
            f"report_reason_code={public_check.get('report_reason_code')}"
        )
    if "public_invocation" in record:
        if record.get("public_invocation") == PUBLIC_INVOCATION_UNAVAILABLE:
            parts.append("public_invocation=DIAGNOSTIC_UNAVAILABLE")
        else:
            parts.append(public_invocation_summary(record["public_invocation"]))
    r14_context = record.get("r14_context")
    if isinstance(r14_context, dict):
        omissions = r14_context.get("omissions")
        omission_text = ",".join(
            f"{entry.get('reason_code')}:{entry.get('count')}"
            for entry in omissions
            if isinstance(entry, dict)
        ) if isinstance(omissions, list) else ""
        parts.append(
            "r14="
            f"stage={r14_context.get('stage')},"
            f"runtime={r14_context.get('runtime')},"
            f"coverage={r14_context.get('coverage')},"
            f"phase={r14_context.get('phase') or 'NONE'},"
            f"phase_status={r14_context.get('phase_status') or 'NONE'},"
            f"reason={r14_context.get('reason_code') or 'NONE'},"
            f"target={r14_context.get('target_code') or 'NONE'},"
            f"omissions={omission_text or 'NONE'}"
        )
    r14_aggregate = record.get("r14_aggregate")
    if isinstance(r14_aggregate, dict):
        parts.append(_r14_aggregate_summary(r14_aggregate))
    return _bounded_text("; ".join(parts), 1800)


def _replace_failed_report(report: pytest.TestReport, text: str) -> None:
    report.longrepr = text
    report.sections = []


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo):
    outcome = yield
    report = outcome.get_result()
    required = _STATE.get("required", ())
    if not report.failed or report.nodeid not in required:
        return
    directory = _diagnostic_directory(item.config)
    if directory is None:
        _STATE["errors"].append("diagnostic directory is unavailable")
        _replace_failed_report(report, "FIXTURE DIAGNOSTIC: DIAGNOSTIC_PRODUCER_FAILED")
        return
    if call.excinfo is None:
        _STATE["errors"].append("diagnostic producer failed")
        _replace_failed_report(report, "FIXTURE DIAGNOSTIC: DIAGNOSTIC_PRODUCER_FAILED")
        return
    try:
        record = _build_record(item, report, call.excinfo)
        _write_record(directory, record)
    except Exception:
        _STATE["errors"].append("diagnostic producer failed")
        _replace_failed_report(report, "FIXTURE DIAGNOSTIC: DIAGNOSTIC_PRODUCER_FAILED")
        return
    _replace_failed_report(report, _safe_summary(record))


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    errors = _STATE.get("errors", [])
    if not errors:
        return
    session.exitstatus = 1
    print("FIXTURE DIAGNOSTICS: DIAGNOSTIC_PRODUCER_FAILED", file=sys.stderr)
