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
import re
import sys
import xml.etree.ElementTree as ET
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from fixture_e2e_schema import (
    DIAGNOSTIC_LOCATIONS,
    DIAGNOSTIC_PHASES,
    EXCEPTION_TYPES,
    FIXTURE_ERROR_CODES,
    FIXTURE_PHASES,
    MAX_DIAGNOSTIC_BYTES,
    MAX_FRAMES,
    MAX_GATE_SECONDS,
    MAX_REASON_CHARS,
    MAX_RECEIPT_SUMMARY_CHARS,
    MAX_SOURCE_LINE,
    REPOSITORY_ROOTS,
)

MAX_DURATION_SECONDS = float(MAX_GATE_SECONDS)
MAX_JUNIT_BYTES = 16 * 1024 * 1024
_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_STATUSES = frozenset({"pass", "fail", "error", "skip", "xfail", "duplicate", "not-run"})
_DIAGNOSTIC_STATUSES = frozenset({"fail", "error", "not-run", "duplicate"})
_RECORD_KEYS = frozenset({
    "case_id", "node_id", "phase", "exception_type", "reason", "location",
    "file", "line", "frames", "fixture_phase", "error_code",
})
_SAFE_STDOUT = re.compile(r"[^A-Za-z0-9_ .(){}\[\],:;=+\-*/%<>!&|^~?@#\\]")


class ReportError(RuntimeError):
    """The gate report cannot be formed from the retained evidence."""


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


@dataclass(frozen=True)
class CaseReceipt:
    case_id: str
    status: str
    duration_seconds: float
    diagnostic: Diagnostic | None = None
    diagnostic_unavailable: bool = False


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


def _validate_record(data: object, required: Mapping[str, str]) -> Diagnostic:
    if not isinstance(data, dict) or set(data) != _RECORD_KEYS:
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


def _diagnostic_body(receipt: CaseReceipt) -> dict[str, object] | None:
    if receipt.diagnostic is None:
        if receipt.diagnostic_unavailable:
            return {"status": "DIAGNOSTIC_UNAVAILABLE"}
        return None
    diagnostic = receipt.diagnostic
    return {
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


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    try:
        args, diagnostics_value = _take_option(args, "--diagnostics")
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
    write_report(evidence, receipts, error=error)
    for index, receipt in enumerate(receipts, start=1):
        print(
            f"{receipt.status.upper()} {receipt.case_id} "
            f"receipt={evidence / f'case-{index:02d}.json'}"
            f"{_stdout_diagnostic(receipt)}"
        )
    print(f"EVIDENCE {evidence}")
    if error is not None or not gate_passed(receipts, aggregate_exit):
        return aggregate_exit if aggregate_exit != 0 else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
