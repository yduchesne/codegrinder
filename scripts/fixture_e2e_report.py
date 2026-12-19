"""Safe, testable reporting for the fixture-aware VERIFY end-to-end gate.

The gate writes a private JUnit file, a private pytest log and bounded failed-case
diagnostic records in a transient directory. This module maps exact JUnit
``classname``/``name`` pairs back to the required pytest node IDs, attaches the
allowlisted diagnostic for each failed required case, writes allowlisted per-case
receipts, and returns a nonzero gate result for any missing, duplicate, malformed
or non-passing case. An individual passing case remains a pass even when another
case makes the aggregate pytest process exit nonzero.
"""
from __future__ import annotations

import json
import math
import os
import re
import stat
import sys
import uuid
import xml.etree.ElementTree as ET
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from fixture_child_diagnostics import (
    ChildDiagnostic,
    ChildDiagnosticError,
    is_child_exit_reason,
    safe_child_summary,
    validate_embedded_child,
)
from fixture_e2e_schema import (
    DIAGNOSTIC_CAUSE_KEYS,
    DIAGNOSTIC_LOCATIONS,
    DIAGNOSTIC_PHASES,
    EXCEPTION_TYPES,
    FIXTURE_ERROR_CODES,
    FIXTURE_PHASES,
    HELPER_FAILURE_CODES,
    HELPER_FAILURE_ID_POSITIONS,
    MAX_DIAGNOSTIC_BYTES,
    MAX_FAILURE_IDS,
    MAX_FRAMES,
    MAX_GATE_SECONDS,
    MAX_REASON_CHARS,
    MAX_RECEIPT_SUMMARY_CHARS,
    MAX_SOURCE_LINE,
    NATIVE_EVIDENCE_COMPLETENESS,
    NATIVE_EVIDENCE_KEYS,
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
    native_witness_combination_valid,
    REPOSITORY_ROOTS,
)

MAX_DURATION_SECONDS = float(MAX_GATE_SECONDS)
MAX_JUNIT_BYTES = 16 * 1024 * 1024
MAX_CLASSIFICATION_BYTES = 4096
MAX_RESULT_BYTES = 16 * 1024
FINAL_OUTCOMES = ("PASS", "TEST_FAILURE", "ENVIRONMENT_FAILURE", "UNKNOWN")
FINAL_REASONS = {
    "PASS": frozenset({"ALL_REQUIRED_CASES_PASSED"}),
    "TEST_FAILURE": frozenset({"REQUIRED_CASE_ASSERTION_FAILED"}),
    "UNKNOWN": frozenset({"GATE_RESULT_UNCLASSIFIED"}),
    "ENVIRONMENT_FAILURE": frozenset({
        "GATE_REPORT_FAILED",
        "GATE_EVIDENCE_INVALID",
        "GATE_TIMEOUT",
        "GATE_SIGNALED",
        "GATE_PROCESS_FAILURE",
        "GATE_CLEANUP_FAILED",
        "GATE_PREREQUISITE_FAILED",
    }),
}
_REASON_TOKEN = re.compile(r"[A-Z][A-Z0-9_]{0,79}")
_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_STATUSES = frozenset({"pass", "fail", "error", "skip", "xfail", "duplicate", "not-run"})
_DIAGNOSTIC_STATUSES = frozenset({"fail", "error", "not-run", "duplicate"})
_ENVIRONMENT_DIAGNOSTIC_CODES = {
    "FIXTURE_PROVIDER_UNAVAILABLE": "GATE_PREREQUISITE_FAILED",
    "FIXTURE_SOURCE_UNAVAILABLE": "GATE_PREREQUISITE_FAILED",
    "FIXTURE_CONFIG_INVALID": "GATE_PREREQUISITE_FAILED",
    "FIXTURE_S3_TRANSPORT_FAILURE": "GATE_PREREQUISITE_FAILED",
    "FIXTURE_HOST_PERSISTENCE_FAILED": "GATE_REPORT_FAILED",
    "FIXTURE_WORKLOAD_LAUNCH_FAILED": "GATE_PROCESS_FAILURE",
    "FIXTURE_TIMEOUT": "GATE_TIMEOUT",
    "FIXTURE_INTERRUPTED": "GATE_SIGNALED",
}
_UNKNOWN_DIAGNOSTIC_CODES = frozenset({
    "FIXTURE_AGENT_RECEIPT_MISSING",
    "FIXTURE_NATIVE_EVIDENCE_MISSING",
    "FIXTURE_NATIVE_EVIDENCE_INCOMPLETE",
    "FIXTURE_NATIVE_EVIDENCE_AMBIGUOUS",
    "FIXTURE_NATIVE_WITNESS_INCOMPLETE",
})
_RECORD_KEYS = frozenset({
    "case_id", "node_id", "phase", "exception_type", "reason", "location",
    "file", "line", "frames", "fixture_phase", "error_code",
})
_OPTIONAL_RECORD_KEYS = frozenset({
    "process_form", "native_evidence", "cause", "child",
    "native_witness",
})
_SAFE_STDOUT = re.compile(r"[^A-Za-z0-9_ .(){}\[\],:;=+\-*/%<>!&|^~?@#\\]")


class ReportError(RuntimeError):
    """The gate report cannot be formed from the retained evidence."""


@dataclass(frozen=True)
class CauseDiagnostic:
    exception_type: str
    reason: str
    location: str
    file: str
    line: int
    frames: tuple[tuple[str, int], ...]


@dataclass(frozen=True)
class NativeEvidence:
    evidence_complete: str
    helper_match_count: str
    terminal_outcome: str
    terminal_exit_code: int | None
    helper_failure_code: str | None
    host_persistence: str
    failure_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class NativeWitness:
    status: str
    namespace_mode: str
    reason_code: str


@dataclass(frozen=True)
class Diagnostic:
    node_id: str
    case_id: str
    phase: str
    exception_type: str
    reason: str
    location: str
    file: str
    line: int
    frames: tuple[tuple[str, int], ...]
    fixture_phase: str | None
    error_code: str | None
    process_form: str | None = None
    native_evidence: NativeEvidence | None = None
    cause: CauseDiagnostic | None = None
    child: ChildDiagnostic | None = None
    native_witness: NativeWitness | None = None


@dataclass(frozen=True)
class CaseReceipt:
    case_id: str
    status: str
    duration_seconds: float
    diagnostic: Diagnostic | None = None
    diagnostic_unavailable: bool = False


@dataclass(frozen=True)
class GateClassification:
    outcome: str
    reason_code: str


def _expected_records(required: Sequence[str]) -> dict[tuple[str, str], str]:
    mapping: dict[tuple[str, str], str] = {}
    for nodeid in required:
        if not isinstance(nodeid, str) or nodeid.count("::") < 1:
            raise ReportError("required node ID is invalid")
        file_part, rest = nodeid.split("::", 1)
        symbols = rest.split("::")
        if not file_part.endswith(".py") or not symbols or any(not item for item in symbols):
            raise ReportError("required node ID is invalid")
        path = Path(file_part)
        if path.is_absolute() or ".." in path.parts:
            raise ReportError("required node ID is invalid")
        module_parts = list(path.with_suffix("").parts)
        if not module_parts or any(
            _IDENTIFIER.fullmatch(part) is None for part in module_parts
        ):
            raise ReportError("required node ID is invalid")
        if any(_IDENTIFIER.fullmatch(item) is None for item in symbols):
            raise ReportError("required node ID is invalid")
        classname = ".".join([*module_parts, *symbols[:-1]])
        key = (classname, symbols[-1])
        if key in mapping:
            raise ReportError("duplicate required node ID")
        mapping[key] = nodeid
    if not mapping:
        raise ReportError("no required cases")
    return mapping


def _case_state(case: ET.Element) -> str:
    if case.find("error") is not None:
        return "error"
    if case.find("failure") is not None:
        return "fail"
    skipped = case.find("skipped")
    if skipped is not None:
        kind = skipped.get("type", "")
        return "xfail" if "xfail" in kind.lower() else "skip"
    return "pass"


def _duration(case: ET.Element) -> float:
    raw = case.get("time", "0")
    try:
        seconds = float(raw)
    except (TypeError, ValueError):
        raise ReportError("junit duration is malformed") from None
    if not math.isfinite(seconds) or seconds < 0:
        raise ReportError("junit duration is malformed")
    return min(seconds, MAX_DURATION_SECONDS)


def read_outcomes(
    junit: Path, required: Sequence[str]
) -> tuple[dict[str, tuple[str, float]], set[str]]:
    """Return outcomes keyed by full required node ID and duplicate node IDs."""
    mapping = _expected_records(required)
    try:
        if junit.is_symlink() or not junit.is_file():
            raise ReportError("junit result is unavailable or malformed")
        if junit.stat().st_size > MAX_JUNIT_BYTES:
            raise ReportError("junit result exceeds its byte bound")
        body = junit.read_bytes()
    except ReportError:
        raise
    except OSError:
        raise ReportError("junit result is unavailable or malformed") from None
    try:
        # The document is written by the local pytest child into a private,
        # transient directory and is size-bounded above. This is not borrowed
        # service input; a defusedxml dependency is deliberately not added.
        root = ET.fromstring(body)  # nosec B314
    except (ET.ParseError, ValueError):
        raise ReportError("junit result is unavailable or malformed") from None
    outcomes: dict[str, tuple[str, float]] = {}
    duplicates: set[str] = set()
    seen = False
    for case in root.iter("testcase"):
        seen = True
        classname = case.get("classname")
        name = case.get("name")
        if not classname or not name:
            raise ReportError("junit test case record is malformed")
        nodeid = mapping.get((classname, name))
        if nodeid is None:
            continue
        if nodeid in outcomes:
            duplicates.add(nodeid)
            continue
        outcomes[nodeid] = (_case_state(case), _duration(case))
    if not seen:
        raise ReportError("junit result contains no test cases")
    return outcomes, duplicates


def _bounded_stdout(value: object) -> str:
    text = value if isinstance(value, str) else ""
    text = _SAFE_STDOUT.sub(" ", text)
    text = " ".join(text.split())
    return text[:MAX_RECEIPT_SUMMARY_CHARS]


def _validate_relative_path(value: object, location: str) -> str:
    if not isinstance(value, str) or not value or len(value) > 240:
        raise ReportError("diagnostic source path is invalid")
    path = Path(value)
    if path.is_absolute() or path.suffix != ".py" or any(
        part in ("", ".", "..") for part in path.parts
    ):
        raise ReportError("diagnostic source path is invalid")
    if location == "repository":
        if path.parts[0] not in REPOSITORY_ROOTS:
            raise ReportError("diagnostic source path is outside the repository roots")
    elif len(path.parts) > 1 and path.parts[0] not in REPOSITORY_ROOTS:
        raise ReportError("diagnostic fallback path is foreign")
    return path.as_posix()


def _validate_line(value: object) -> int:
    if type(value) is not int or not 0 < value <= MAX_SOURCE_LINE:
        raise ReportError("diagnostic source line is invalid")
    return value


def _validate_reason(value: object) -> str:
    if not isinstance(value, str) or not value or len(value) > MAX_REASON_CHARS:
        raise ReportError("diagnostic reason is invalid")
    if any(ord(character) < 32 for character in value):
        raise ReportError("diagnostic reason contains control characters")
    return value


def _validate_cause(value: object) -> CauseDiagnostic | None:
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) != DIAGNOSTIC_CAUSE_KEYS:
        raise ReportError("diagnostic cause is malformed")
    exception_type = value["exception_type"]
    if not isinstance(exception_type, str) or exception_type not in EXCEPTION_TYPES:
        raise ReportError("diagnostic cause exception type is not allowlisted")
    reason = _validate_reason(value["reason"])
    location = value["location"]
    if location not in DIAGNOSTIC_LOCATIONS:
        raise ReportError("diagnostic cause location is invalid")
    file = _validate_relative_path(value["file"], location)
    line = _validate_line(value["line"])
    raw_frames = value["frames"]
    if not isinstance(raw_frames, list) or not 1 <= len(raw_frames) <= MAX_FRAMES:
        raise ReportError("diagnostic cause frames are malformed")
    frames: list[tuple[str, int]] = []
    for frame in raw_frames:
        if not isinstance(frame, dict) or set(frame) != {"file", "line"}:
            raise ReportError("diagnostic cause frame is malformed")
        frames.append((
            _validate_relative_path(frame["file"], location),
            _validate_line(frame["line"]),
        ))
    if frames[0] != (file, line):
        raise ReportError("diagnostic cause deepest frame is inconsistent")
    return CauseDiagnostic(exception_type, reason, location, file, line, tuple(frames))


def _validate_failure_ids(value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or len(value) > MAX_FAILURE_IDS:
        raise ReportError("diagnostic failure IDs are malformed")
    previous = -1
    result: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise ReportError("diagnostic failure IDs are malformed")
        position = HELPER_FAILURE_ID_POSITIONS.get(item)
        if position is None or position <= previous:
            raise ReportError("diagnostic failure IDs are invalid or out of order")
        previous = position
        result.append(item)
    return tuple(result)


def _validate_native_evidence(value: object) -> NativeEvidence | None:
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) != NATIVE_EVIDENCE_KEYS:
        raise ReportError("diagnostic native evidence is malformed")
    if not isinstance(value["evidence_complete"], str) or (
        value["evidence_complete"] not in NATIVE_EVIDENCE_COMPLETENESS
    ):
        raise ReportError("diagnostic native evidence completeness is invalid")
    if not isinstance(value["helper_match_count"], str) or (
        value["helper_match_count"] not in NATIVE_HELPER_MATCH_COUNTS
    ):
        raise ReportError("diagnostic helper match count is invalid")
    if not isinstance(value["terminal_outcome"], str) or (
        value["terminal_outcome"] not in NATIVE_TERMINAL_OUTCOMES
    ):
        raise ReportError("diagnostic terminal outcome is invalid")
    if not isinstance(value["host_persistence"], str) or (
        value["host_persistence"] not in NATIVE_PERSISTENCE_STATES
    ):
        raise ReportError("diagnostic host persistence is invalid")
    exit_code = value["terminal_exit_code"]
    if exit_code is not None and (
        type(exit_code) is not int
        or not NATIVE_EXIT_CODE_MIN <= exit_code <= NATIVE_EXIT_CODE_MAX
    ):
        raise ReportError("diagnostic terminal exit code is invalid")
    failure_code = value["helper_failure_code"]
    if failure_code is not None and (
        not isinstance(failure_code, str)
        or failure_code not in HELPER_FAILURE_CODES
    ):
        raise ReportError("diagnostic helper failure code is invalid")
    failure_ids = _validate_failure_ids(value["failure_ids"])
    if failure_ids and (
        value["evidence_complete"] != "COMPLETE"
        or value["helper_match_count"] != "ONE"
        or value["terminal_outcome"] != "FAILURE"
        or failure_code is None
    ):
        raise ReportError("diagnostic failure IDs contradict native evidence")
    return NativeEvidence(
        evidence_complete=value["evidence_complete"],
        helper_match_count=value["helper_match_count"],
        terminal_outcome=value["terminal_outcome"],
        terminal_exit_code=exit_code,
        helper_failure_code=failure_code,
        host_persistence=value["host_persistence"],
        failure_ids=failure_ids,
    )


def _validate_native_witness(value: object) -> NativeWitness | None:
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) != NATIVE_WITNESS_KEYS:
        raise ReportError("diagnostic native witness is malformed")
    status = value["status"]
    mode = value["namespace_mode"]
    reason = value["reason_code"]
    if not isinstance(status, str) or status not in NATIVE_WITNESS_STATUSES:
        raise ReportError("diagnostic native witness status is invalid")
    if not isinstance(mode, str) or mode not in NATIVE_WITNESS_NAMESPACE_MODES:
        raise ReportError("diagnostic native witness namespace mode is invalid")
    if not isinstance(reason, str) or reason not in NATIVE_WITNESS_REASON_CODES:
        raise ReportError("diagnostic native witness reason code is invalid")
    if not native_witness_combination_valid(status, mode, reason):
        raise ReportError("diagnostic native witness combination is invalid")
    return NativeWitness(status, mode, reason)


def _validate_record(data: object, required: Mapping[str, str]) -> Diagnostic:
    if (
        not isinstance(data, dict)
        or not _RECORD_KEYS <= set(data)
        or not set(data) <= _RECORD_KEYS | _OPTIONAL_RECORD_KEYS
    ):
        raise ReportError("diagnostic record is malformed")
    node_id = data["node_id"]
    if not isinstance(node_id, str) or node_id not in required:
        raise ReportError("diagnostic node ID is foreign")
    case_id = data["case_id"]
    if not isinstance(case_id, str) or case_id != required[node_id]:
        raise ReportError("diagnostic case ID does not match its node ID")
    phase = data["phase"]
    if phase not in DIAGNOSTIC_PHASES:
        raise ReportError("diagnostic phase is invalid")
    exception_type = data["exception_type"]
    if not isinstance(exception_type, str) or exception_type not in EXCEPTION_TYPES:
        raise ReportError("diagnostic exception type is not allowlisted")
    reason = _validate_reason(data["reason"])
    location = data["location"]
    if location not in DIAGNOSTIC_LOCATIONS:
        raise ReportError("diagnostic location is invalid")
    file = _validate_relative_path(data["file"], location)
    line = _validate_line(data["line"])
    raw_frames = data["frames"]
    if not isinstance(raw_frames, list) or not 1 <= len(raw_frames) <= MAX_FRAMES:
        raise ReportError("diagnostic frames are malformed")
    frames: list[tuple[str, int]] = []
    for frame in raw_frames:
        if not isinstance(frame, dict) or set(frame) != {"file", "line"}:
            raise ReportError("diagnostic frame is malformed")
        frames.append((
            _validate_relative_path(frame["file"], location),
            _validate_line(frame["line"]),
        ))
    if frames[0] != (file, line):
        raise ReportError("diagnostic deepest frame is inconsistent")
    fixture_phase = data["fixture_phase"]
    if fixture_phase is not None and (
        not isinstance(fixture_phase, str) or fixture_phase not in FIXTURE_PHASES
    ):
        raise ReportError("diagnostic fixture phase is not allowlisted")
    error_code = data["error_code"]
    if error_code is not None and (
        not isinstance(error_code, str) or error_code not in FIXTURE_ERROR_CODES
    ):
        raise ReportError("diagnostic fixture error code is not allowlisted")
    process_form = data.get("process_form")
    if process_form is not None and (
        not isinstance(process_form, str) or process_form not in PROCESS_FORMS
    ):
        raise ReportError("diagnostic process form is not allowlisted")
    native_evidence = _validate_native_evidence(data.get("native_evidence"))
    native_witness = _validate_native_witness(data.get("native_witness"))
    cause = _validate_cause(data.get("cause"))
    child: ChildDiagnostic | None = None
    if "child" in data:
        try:
            child = validate_embedded_child(data["child"])
        except ChildDiagnosticError:
            raise ReportError("diagnostic child record is malformed") from None
    if is_child_exit_reason(reason) and child is None:
        raise ReportError("diagnostic child record is missing")
    return Diagnostic(
        node_id=node_id,
        case_id=case_id,
        phase=phase,
        exception_type=exception_type,
        reason=reason,
        location=location,
        file=file,
        line=line,
        frames=tuple(frames),
        fixture_phase=fixture_phase,
        error_code=error_code,
        process_form=process_form,
        native_evidence=native_evidence,
        cause=cause,
        child=child,
        native_witness=native_witness,
    )


def read_diagnostics(
    directory: Path, required: Sequence[str],
) -> dict[str, dict[str, Diagnostic]]:
    """Read and validate one bounded diagnostic set per node ID and phase."""
    mapping = {nodeid: nodeid.rsplit("::", 1)[-1] for nodeid in required}
    try:
        if directory.is_symlink() or not directory.is_dir():
            raise ReportError("diagnostic directory is unavailable or unsafe")
        if directory.stat().st_mode & 0o077:
            raise ReportError("diagnostic directory is not private")
        paths = sorted(directory.iterdir())
    except ReportError:
        raise
    except OSError:
        raise ReportError("diagnostic directory is unavailable or unsafe") from None
    records: dict[str, dict[str, Diagnostic]] = {nodeid: {} for nodeid in required}
    for path in paths:
        try:
            if path.is_symlink() or not path.is_file() or path.suffix != ".json":
                raise ReportError("diagnostic record is unavailable or unsafe")
            if path.stat().st_size > MAX_DIAGNOSTIC_BYTES:
                raise ReportError("diagnostic record exceeds its byte bound")
            if path.stat().st_mode & 0o077:
                raise ReportError("diagnostic record is not private")
            payload = json.loads(path.read_text(encoding="utf-8"))
        except ReportError:
            raise
        except (OSError, UnicodeError, ValueError, RecursionError):
            raise ReportError("diagnostic record is unavailable or malformed") from None
        diagnostic = _validate_record(payload, mapping)
        if diagnostic.phase in records[diagnostic.node_id]:
            raise ReportError("duplicate diagnostic phase for a required case")
        records[diagnostic.node_id][diagnostic.phase] = diagnostic
    return records


def _selected_diagnostic(
    phases: Mapping[str, Diagnostic], status: str,
) -> Diagnostic | None:
    if status == "fail":
        return phases.get("call")
    if status == "error":
        return phases.get("setup") or phases.get("teardown")
    return None


def build_receipts(
    required: Sequence[str],
    outcomes: dict[str, tuple[str, float]],
    duplicates: set[str],
    aggregate_exit: int,
    diagnostics: Mapping[str, Mapping[str, Diagnostic]] | None = None,
) -> list[CaseReceipt]:
    receipts: list[CaseReceipt] = []
    available = diagnostics or {}
    for nodeid in required:
        case_id = nodeid.rsplit("::", 1)[-1]
        if nodeid in duplicates:
            status, seconds = "duplicate", 0.0
        else:
            status, seconds = outcomes.get(nodeid, ("not-run", 0.0))
        if status not in _STATUSES:
            status = "fail"
        diagnostic = None
        diagnostic_unavailable = False
        if status in _DIAGNOSTIC_STATUSES:
            diagnostic = _selected_diagnostic(available.get(nodeid, {}), status)
            diagnostic_unavailable = diagnostic is None
        receipts.append(CaseReceipt(
            case_id, status, round(seconds, 3), diagnostic, diagnostic_unavailable,
        ))
    return receipts


def gate_passed(receipts: Sequence[CaseReceipt], aggregate_exit: int) -> bool:
    return (
        aggregate_exit == 0
        and bool(receipts)
        and all(receipt.status == "pass" for receipt in receipts)
    )


def _verified_assertion_failure(receipts: Sequence[CaseReceipt]) -> bool:
    if not receipts:
        return False
    failed = False
    for receipt in receipts:
        if receipt.status == "pass":
            continue
        if receipt.status != "fail":
            return False
        diagnostic = receipt.diagnostic
        if (
            diagnostic is None
            or diagnostic.phase != "call"
            or diagnostic.exception_type != "AssertionError"
            or is_child_exit_reason(diagnostic.reason)
        ):
            return False
        failed = True
    return failed


def classify_gate(
    receipts: Sequence[CaseReceipt],
    aggregate_exit: int,
    *,
    report_error: str | None = None,
    reporting_ok: bool = True,
) -> GateClassification:
    """Classify the gate result from validated receipts and the process exit."""
    if not reporting_ok or report_error is not None:
        return GateClassification("ENVIRONMENT_FAILURE", "GATE_REPORT_FAILED")
    if aggregate_exit == 0:
        if receipts and all(receipt.status == "pass" for receipt in receipts):
            return GateClassification("PASS", "ALL_REQUIRED_CASES_PASSED")
        return GateClassification("ENVIRONMENT_FAILURE", "GATE_EVIDENCE_INVALID")
    if aggregate_exit == 124:
        return GateClassification("ENVIRONMENT_FAILURE", "GATE_TIMEOUT")
    if aggregate_exit in (125, 126, 127):
        return GateClassification("ENVIRONMENT_FAILURE", "GATE_PROCESS_FAILURE")
    if aggregate_exit < 0 or 128 <= aggregate_exit <= 255:
        return GateClassification("ENVIRONMENT_FAILURE", "GATE_SIGNALED")
    if 1 <= aggregate_exit <= 123:
        for receipt in receipts:
            diagnostic = receipt.diagnostic
            if (
                receipt.status in ("fail", "error")
                and diagnostic is not None
                and diagnostic.error_code in _ENVIRONMENT_DIAGNOSTIC_CODES
            ):
                return GateClassification(
                    "ENVIRONMENT_FAILURE",
                    _ENVIRONMENT_DIAGNOSTIC_CODES[diagnostic.error_code],
                )
        for receipt in receipts:
            diagnostic = receipt.diagnostic
            if (
                receipt.status in ("fail", "error")
                and diagnostic is not None
                and diagnostic.error_code in _UNKNOWN_DIAGNOSTIC_CODES
            ):
                return GateClassification("UNKNOWN", "GATE_RESULT_UNCLASSIFIED")
        for receipt in receipts:
            diagnostic = receipt.diagnostic
            if receipt.status not in ("fail", "error") or diagnostic is None:
                continue
            native = diagnostic.native_evidence
            if (
                native is not None
                and native.evidence_complete == "COMPLETE"
                and native.helper_match_count == "ONE"
                and native.terminal_outcome == "FAILURE"
            ):
                return GateClassification("UNKNOWN", "GATE_RESULT_UNCLASSIFIED")
        if _verified_assertion_failure(receipts):
            return GateClassification("TEST_FAILURE", "REQUIRED_CASE_ASSERTION_FAILED")
        return GateClassification("UNKNOWN", "GATE_RESULT_UNCLASSIFIED")
    return GateClassification("ENVIRONMENT_FAILURE", "GATE_PROCESS_FAILURE")


def _atomic_private_install(
    directory_fd: int, name: str, payload: bytes,
) -> None:
    temporary = f".{name}.{uuid.uuid4().hex}.tmp"
    created = False
    try:
        descriptor = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
            0o600,
            dir_fd=directory_fd,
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
        os.replace(temporary, name, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
        created = False
        os.fsync(directory_fd)
    finally:
        if created:
            try:
                os.unlink(temporary, dir_fd=directory_fd)
            except OSError:
                pass


def _open_private_directory(directory: Path) -> int:
    raw = os.fspath(directory)
    if not isinstance(raw, str) or not raw or "\0" in raw or not os.path.isabs(raw):
        raise ReportError("protocol directory is invalid")
    if os.path.realpath(raw) != raw:
        raise ReportError("protocol directory is unsafe")
    try:
        descriptor = os.open(
            raw,
            os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0),
        )
    except OSError:
        raise ReportError("protocol directory is unavailable or unsafe") from None
    try:
        info = os.fstat(descriptor)
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
        ):
            raise ReportError("protocol directory is not private")
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


def _write_private_json(
    path: Path, payload: dict[str, object], *, limit: int, label: str,
) -> None:
    parent = os.fspath(path.parent)
    directory = _open_private_directory(Path(parent))
    try:
        data = (
            json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n"
        ).encode("utf-8")
        if len(data) > limit:
            raise ReportError(f"{label} exceeds its byte bound")
        _atomic_private_install(directory, path.name, data)
    except OSError:
        raise ReportError(f"{label} could not be written") from None
    finally:
        os.close(directory)


def write_classification(path: Path, classification: GateClassification) -> None:
    _write_private_json(
        path,
        {
            "version": 1,
            "outcome": classification.outcome,
            "reason_code": classification.reason_code,
        },
        limit=MAX_CLASSIFICATION_BYTES,
        label="classification",
    )


def read_classification(path: Path) -> GateClassification:
    parent = _open_private_directory(path.parent)
    try:
        try:
            descriptor = os.open(
                path.name,
                os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
                dir_fd=parent,
            )
        except OSError:
            raise ReportError("classification is unavailable or unsafe") from None
        try:
            info = os.fstat(descriptor)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or info.st_nlink != 1
                or info.st_mode & 0o077
                or info.st_size > MAX_CLASSIFICATION_BYTES
            ):
                raise ReportError("classification is unavailable or unsafe")
            raw = os.read(descriptor, MAX_CLASSIFICATION_BYTES + 1)
        finally:
            os.close(descriptor)
        if len(raw) > MAX_CLASSIFICATION_BYTES:
            raise ReportError("classification exceeds its byte bound")
        try:
            value = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            raise ReportError("classification is malformed") from None
    finally:
        os.close(parent)
    if (
        not isinstance(value, dict)
        or set(value) != {"version", "outcome", "reason_code"}
        or type(value["version"]) is not int
        or value["version"] != 1
        or value["outcome"] not in FINAL_OUTCOMES
        or not isinstance(value["reason_code"], str)
        or value["reason_code"] not in FINAL_REASONS[value["outcome"]]
    ):
        raise ReportError("classification is malformed")
    return GateClassification(value["outcome"], value["reason_code"])


def validate_final_result(outcome: str, reason_code: str, exit_code: int) -> dict[str, object]:
    if outcome not in FINAL_OUTCOMES:
        raise ReportError("result outcome is unsupported")
    if not isinstance(reason_code, str) or not _REASON_TOKEN.fullmatch(reason_code):
        raise ReportError("result reason code is invalid")
    if reason_code not in FINAL_REASONS[outcome]:
        raise ReportError("result reason code does not match its outcome")
    if type(exit_code) is not int or not 0 <= exit_code <= 255:
        raise ReportError("result exit code is invalid")
    if outcome == "PASS":
        if exit_code != 0:
            raise ReportError("PASS result requires exit code zero")
    elif outcome in ("TEST_FAILURE", "UNKNOWN"):
        if not 1 <= exit_code <= 123:
            raise ReportError("result outcome requires an eligible ordinary exit")
    elif exit_code == 0:
        raise ReportError("environment failure requires a nonzero exit")
    return {
        "version": 1,
        "outcome": outcome,
        "exit_code": exit_code,
        "reason_code": reason_code,
    }


def write_final_result(
    directory: Path, outcome: str, reason_code: str, exit_code: int,
) -> None:
    report = validate_final_result(outcome, reason_code, exit_code)
    payload = (json.dumps(report, sort_keys=True, indent=2) + "\n").encode("utf-8")
    if len(payload) >= MAX_RESULT_BYTES:
        raise ReportError("result report exceeds its byte bound")
    descriptor = _open_private_directory(directory)
    try:
        try:
            info = os.stat("result.json", dir_fd=descriptor, follow_symlinks=False)
        except FileNotFoundError:
            info = None
        except OSError:
            raise ReportError("result path is unavailable or unsafe") from None
        if info is not None:
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                raise ReportError("result path is unavailable or unsafe")
        try:
            _atomic_private_install(descriptor, "result.json", payload)
        except OSError:
            raise ReportError("result report could not be written") from None
    finally:
        os.close(descriptor)


def _diagnostic_body(receipt: CaseReceipt) -> dict[str, object] | None:
    if receipt.diagnostic is None:
        if receipt.diagnostic_unavailable:
            return {"status": "DIAGNOSTIC_UNAVAILABLE"}
        return None
    diagnostic = receipt.diagnostic
    body: dict[str, object] = {
        "status": "AVAILABLE",
        "phase": diagnostic.phase,
        "exception_type": diagnostic.exception_type,
        "reason": diagnostic.reason,
        "location": diagnostic.location,
        "file": diagnostic.file,
        "line": diagnostic.line,
        "frames": [
            {"file": file, "line": line} for file, line in diagnostic.frames
        ],
        "fixture_phase": diagnostic.fixture_phase,
        "error_code": diagnostic.error_code,
    }
    if diagnostic.process_form is not None:
        body["process_form"] = diagnostic.process_form
    if diagnostic.native_evidence is not None:
        native = diagnostic.native_evidence
        body["native_evidence"] = {
            "evidence_complete": native.evidence_complete,
            "helper_match_count": native.helper_match_count,
            "terminal_outcome": native.terminal_outcome,
            "terminal_exit_code": native.terminal_exit_code,
            "helper_failure_code": native.helper_failure_code,
            "host_persistence": native.host_persistence,
            "failure_ids": list(native.failure_ids),
        }
    if diagnostic.native_witness is not None:
        witness = diagnostic.native_witness
        body["native_witness"] = {
            "status": witness.status,
            "namespace_mode": witness.namespace_mode,
            "reason_code": witness.reason_code,
        }
    if diagnostic.cause is not None:
        cause = diagnostic.cause
        body["cause"] = {
            "exception_type": cause.exception_type,
            "reason": cause.reason,
            "location": cause.location,
            "file": cause.file,
            "line": cause.line,
            "frames": [
                {"file": file, "line": line} for file, line in cause.frames
            ],
        }
    if diagnostic.child is not None:
        body["child"] = diagnostic.child.payload()
    return body


def write_report(
    evidence: Path, receipts: Sequence[CaseReceipt], *, error: str | None = None
) -> None:
    evidence.mkdir(parents=True, exist_ok=True)
    summary: list[dict[str, object]] = []
    for index, receipt in enumerate(receipts, start=1):
        path = evidence / f"case-{index:02d}.json"
        body: dict[str, object] = {
            "case_id": receipt.case_id,
            "status": receipt.status,
            "duration_seconds": receipt.duration_seconds,
        }
        diagnostic = _diagnostic_body(receipt)
        if diagnostic is not None:
            body["diagnostic"] = diagnostic
        path.write_text(json.dumps(body, sort_keys=True) + "\n", encoding="utf-8")
        path.chmod(0o600)
        summary.append({
            "case_id": receipt.case_id,
            "status": receipt.status,
            "receipt": str(path),
        })
    summary_path = evidence / "summary.json"
    summary_path.write_text(
        json.dumps(summary, sort_keys=True) + "\n", encoding="utf-8",
    )
    summary_path.chmod(0o600)
    if error is not None:
        print(f"GATE REPORT FAILED: {error}", file=sys.stderr)


def _stdout_diagnostic(receipt: CaseReceipt) -> str:
    diagnostic = receipt.diagnostic
    if diagnostic is None:
        return " diagnostic=DIAGNOSTIC_UNAVAILABLE" if receipt.diagnostic_unavailable else ""
    parts = [
        " diagnostic=phase=" + diagnostic.phase,
        "exception=" + diagnostic.exception_type,
        "reason=" + _bounded_stdout(diagnostic.reason),
        f"location={diagnostic.location}:{diagnostic.file}:{diagnostic.line}",
    ]
    if diagnostic.fixture_phase is not None:
        parts.append("fixture_phase=" + diagnostic.fixture_phase)
    if diagnostic.error_code is not None:
        parts.append("error_code=" + diagnostic.error_code)
    if diagnostic.process_form is not None:
        parts.append("process_form=" + diagnostic.process_form)
    if diagnostic.native_evidence is not None:
        native = diagnostic.native_evidence
        ids_text = ",".join(native.failure_ids) if native.failure_ids else "NONE"
        parts.append(
            "native_evidence="
            f"{native.evidence_complete},"
            f"{native.helper_match_count},"
            f"{native.terminal_outcome},"
            f"exit={native.terminal_exit_code},"
            f"helper={native.helper_failure_code},"
            f"persistence={native.host_persistence},"
            f"failure_ids={ids_text}"
        )
    if diagnostic.native_witness is not None:
        witness = diagnostic.native_witness
        parts.append(
            "native_witness="
            f"{witness.status},{witness.namespace_mode},{witness.reason_code}"
        )
    if diagnostic.cause is not None:
        cause = diagnostic.cause
        parts.extend([
            "cause_exception=" + cause.exception_type,
            "cause_reason=" + _bounded_stdout(cause.reason),
            f"cause_location={cause.location}:{cause.file}:{cause.line}",
        ])
    if diagnostic.child is not None:
        parts.append(safe_child_summary(diagnostic.child))
    return " ".join(parts)


def _take_option(args: list[str], name: str) -> tuple[list[str], str | None]:
    remaining: list[str] = []
    value: str | None = None
    index = 0
    while index < len(args):
        item = args[index]
        if item == name:
            if index + 1 >= len(args) or value is not None:
                raise ReportError("diagnostic report option is malformed")
            value = args[index + 1]
            index += 2
            continue
        if item.startswith(name + "="):
            if value is not None:
                raise ReportError("diagnostic report option is malformed")
            value = item.partition("=")[2]
            index += 1
            continue
        remaining.append(item)
        index += 1
    return remaining, value


def _report_command(args: list[str]) -> int:
    try:
        args, diagnostics_value = _take_option(args, "--diagnostics")
        args, classification_value = _take_option(args, "--classification")
    except ReportError as exc:
        print(f"GATE REPORT FAILED: {exc}", file=sys.stderr)
        return 1
    if len(args) < 4:
        print("GATE REPORT FAILED: missing report arguments", file=sys.stderr)
        return 1
    evidence = Path(args[0])
    junit = Path(args[1])
    try:
        aggregate_exit = int(args[2])
    except ValueError:
        print("GATE REPORT FAILED: aggregate status is malformed", file=sys.stderr)
        return 1
    required = args[3:]
    error: str | None = None
    outcomes: dict[str, tuple[str, float]] = {}
    duplicates: set[str] = set()
    diagnostics: dict[str, dict[str, Diagnostic]] = {}
    try:
        outcomes, duplicates = read_outcomes(junit, required)
    except ReportError as exc:
        error = str(exc)
    try:
        if diagnostics_value is None or not diagnostics_value:
            raise ReportError("diagnostic directory is unavailable")
        diagnostics = read_diagnostics(Path(diagnostics_value), required)
    except ReportError as exc:
        error = error or str(exc)
    receipts = build_receipts(
        required, outcomes, duplicates, aggregate_exit, diagnostics,
    )
    reporting_ok = True
    try:
        write_report(evidence, receipts, error=error)
    except (OSError, ReportError):
        reporting_ok = False
        error = error or "evidence report could not be written"
    classification = classify_gate(
        receipts, aggregate_exit, report_error=error, reporting_ok=reporting_ok,
    )
    if classification_value is not None:
        try:
            if not classification_value:
                raise ReportError("classification path is unavailable")
            write_classification(Path(classification_value), classification)
        except ReportError as exc:
            print(f"GATE REPORT FAILED: {exc}", file=sys.stderr)
            return 1
    for index, receipt in enumerate(receipts, start=1):
        print(
            f"{receipt.status.upper()} {receipt.case_id} "
            f"receipt={evidence / f'case-{index:02d}.json'}"
            f"{_stdout_diagnostic(receipt)}"
        )
    print(f"EVIDENCE {evidence}")
    if not reporting_ok or error is not None or not gate_passed(receipts, aggregate_exit):
        return aggregate_exit if aggregate_exit != 0 else 1
    return 0


def _classification_read_command(args: list[str]) -> int:
    try:
        args, value = _take_option(args, "--file")
        if args or not value:
            raise ReportError("classification read arguments are malformed")
        classification = read_classification(Path(value))
    except ReportError as exc:
        print(f"GATE REPORT FAILED: {exc}", file=sys.stderr)
        return 1
    print(f"{classification.outcome} {classification.reason_code}")
    return 0


def _parse_final_result_args(args: list[str]) -> tuple[Path, str, str, int]:
    values: dict[str, str | None] = {
        "--directory": None,
        "--outcome": None,
        "--reason-code": None,
        "--exit-code": None,
    }
    remaining = list(args)
    for option in values:
        remaining, values[option] = _take_option(remaining, option)
    if remaining or any(value is None for value in values.values()):
        raise ReportError("final result arguments are malformed")
    assert values["--directory"] is not None
    assert values["--outcome"] is not None
    assert values["--reason-code"] is not None
    assert values["--exit-code"] is not None
    try:
        exit_code = int(values["--exit-code"])
    except ValueError:
        raise ReportError("result exit code is invalid") from None
    return (
        Path(values["--directory"]),
        values["--outcome"],
        values["--reason-code"],
        exit_code,
    )


def _final_result_command(args: list[str]) -> int:
    try:
        directory, outcome, reason_code, exit_code = _parse_final_result_args(args)
        write_final_result(directory, outcome, reason_code, exit_code)
    except ReportError as exc:
        print(f"GATE RESULT FAILED: {exc}", file=sys.stderr)
        return 1
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] == "final-result":
        return _final_result_command(args[1:])
    if args and args[0] == "classification-read":
        return _classification_read_command(args[1:])
    return _report_command(args)


if __name__ == "__main__":
    raise SystemExit(main())
