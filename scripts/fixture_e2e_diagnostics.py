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
    MAX_DIAGNOSTIC_BYTES,
    MAX_FRAMES,
    MAX_REASON_CHARS,
    MAX_SOURCE_LINE,
    REPOSITORY_ROOTS,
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
_MIN_RETURN_CODE = -255
_MAX_RETURN_CODE = 255
_UNSET = object()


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


def _child_exit_evidence(
    item: pytest.Item, phase: str, exc: BaseException,
) -> tuple[str | None, ChildDiagnostic | None]:
    """Retain only validated unexpected-child-exit markers and safe records."""
    if not isinstance(exc, AssertionError) or phase != "call":
        return None, None
    if item.nodeid.rsplit("::", 1)[-1] == _H14_CASE_ID:
        try:
            code = getattr(exc, WORKFLOW_CHILD_EXIT_ATTRIBUTE, _UNSET)
        except Exception:
            return "ASSERTION_FAILED", None
        valid = _valid_child_code(code)
        if valid is None:
            return "ASSERTION_FAILED", None
        return (
            child_exit_marker("workflow", valid),
            child_diagnostic_for_exception(exc, "workflow", valid),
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
        child_diagnostic_for_exception(exc, "runtime", valid),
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
        "cause": _cause_record(item, exc),
    }
    if child is not None:
        record["child"] = child.payload()
    return record


def _write_record(directory: Path, record: dict[str, object]) -> None:
    directory.mkdir(mode=0o700, exist_ok=True)
    if directory.is_symlink() or not directory.is_dir():
        raise RuntimeError("diagnostic directory is unsafe")
    if directory.stat().st_mode & 0o077:
        raise RuntimeError("diagnostic directory is not private")
    payload = (json.dumps(record, sort_keys=True) + "\n").encode("utf-8")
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
    return _bounded_text("; ".join(parts), 1400)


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
