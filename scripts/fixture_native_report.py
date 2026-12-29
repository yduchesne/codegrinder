"""Native-only evidence reporter and result-protocol helper.

The host-only native CLI gate runs six fixed installed-CLI cases. This helper
keeps raw pytest/JUnit output and request witnesses in transient private
scratch while writing sanitized, bounded per-case receipts and a version-1
result report. It reuses the existing generic JUnit mapping, sanitized pytest
diagnostic plugin and private result writer, but applies a separate closed
native observation schema and classification rather than the end-to-end
29-case rules.
"""
from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from fixture_e2e_report import (
    FINAL_OUTCOMES,
    FINAL_REASONS,
    GateClassification,
    ReportError,
    _open_private_directory,
    _write_private_json,
    parse_shell_exit_status,
    read_classification,
    read_diagnostics,
    read_outcomes,
    validate_final_result,
    write_classification,
    write_final_result,
)
from fixture_e2e_schema import FIXTURE_ERROR_CODES
from fixture_native_schema import (
    NATIVE_CASE_ID,
    NATIVE_CASE_RECEIPT_MAX_BYTES,
    NATIVE_FAILURE_CODES,
    NATIVE_OBSERVATION_MAX_BYTES,
    NATIVE_SIDECAR_FAILURE_CODES,
    NATIVE_SUMMARY_MAX_BYTES,
    validate_native_observation,
)

MAX_DIAGNOSTIC_BYTES = 8192
MAX_JUNIT_BYTES = 16 * 1024 * 1024
_ENVIRONMENT_CODES = {
    "FIXTURE_PROVIDER_UNAVAILABLE": "GATE_PREREQUISITE_FAILED",
    "FIXTURE_SOURCE_UNAVAILABLE": "GATE_PREREQUISITE_FAILED",
    "FIXTURE_CONFIG_INVALID": "GATE_PREREQUISITE_FAILED",
    "FIXTURE_S3_TRANSPORT_FAILURE": "GATE_PREREQUISITE_FAILED",
    "FIXTURE_HOST_PERSISTENCE_FAILED": "GATE_REPORT_FAILED",
    "FIXTURE_WORKLOAD_LAUNCH_FAILED": "GATE_PROCESS_FAILURE",
    "FIXTURE_WORKLOAD_UNKNOWN": "GATE_PROCESS_FAILURE",
    "FIXTURE_TIMEOUT": "GATE_TIMEOUT",
}
_FAILURE_CODES = (
    frozenset(FIXTURE_ERROR_CODES)
    | frozenset(NATIVE_FAILURE_CODES)
    | frozenset(NATIVE_SIDECAR_FAILURE_CODES)
)
_STATUSES = frozenset({"pass", "fail", "error", "skip", "xfail", "duplicate", "not-run"})
_DIAGNOSTIC_STATUSES = frozenset({"fail", "error"})
_ORDINARY_ERROR_STATUSES = frozenset({"fail", "error"})
_EVIDENCE_AVAILABLE = "AVAILABLE"


@dataclass(frozen=True)
class NativeFailure:
    file: str
    line: int
    code: str


@dataclass(frozen=True)
class NativeReceipt:
    case_id: str
    status: str
    duration_seconds: float
    failure: NativeFailure | None
    failure_unavailable: bool
    observation: dict[str, object] | None
    observation_unavailable: bool


def _case_id(nodeid: str) -> str:
    case_id = nodeid.rsplit("::", 1)[-1]
    if NATIVE_CASE_ID.fullmatch(case_id) is None:
        raise ReportError("required node ID has an invalid case identity")
    return case_id


def _validate_supplied_evidence(value: str) -> Path:
    if not isinstance(value, str) or not value:
        raise ReportError("supplied check artifact directory must be nonempty")
    if "\0" in value or not value.startswith("/"):
        raise ReportError("supplied check artifact directory must be absolute")
    path = Path(value)
    try:
        info = path.lstat()
    except OSError:
        raise ReportError("supplied check artifact directory is unavailable") from None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise ReportError("supplied check artifact directory must be a real directory")
    if os.path.realpath(value) != value:
        raise ReportError("supplied check artifact directory must be canonical")
    if info.st_uid != os.getuid():
        raise ReportError("supplied check artifact directory is not owned by the runner")
    if stat.S_IMODE(info.st_mode) != 0o700:
        raise ReportError("supplied check artifact directory must have mode 0700")
    try:
        with os.scandir(value) as entries:
            if next(entries, None) is not None:
                raise ReportError("supplied check artifact directory must be empty")
    except OSError:
        raise ReportError("supplied check artifact directory is unreadable") from None
    if not os.access(value, os.W_OK, effective_ids=True):
        raise ReportError("supplied check artifact directory is not writable")
    return path


def _allocate_standalone_evidence(parent: str | None = None) -> Path:
    raw_parent = parent
    if raw_parent is None:
        raw_parent = os.environ.get("TMPDIR") or tempfile.gettempdir()
    if not isinstance(raw_parent, str) or not raw_parent.startswith("/"):
        raise ReportError("standalone evidence parent must be absolute")
    parent_path = Path(raw_parent)
    try:
        parent_info = parent_path.lstat()
    except OSError:
        raise ReportError("standalone evidence parent is unavailable") from None
    if (
        stat.S_ISLNK(parent_info.st_mode)
        or not stat.S_ISDIR(parent_info.st_mode)
        or not os.access(raw_parent, os.W_OK, effective_ids=True)
    ):
        raise ReportError("standalone evidence parent is unsafe")
    try:
        directory = Path(tempfile.mkdtemp(
            prefix="codegrinder-fixture-native-evidence.", dir=raw_parent,
        ))
    except OSError:
        raise ReportError("standalone evidence directory cannot be allocated") from None
    try:
        os.chmod(directory, 0o700)
        info = directory.lstat()
    except OSError:
        raise ReportError("standalone evidence directory is unsafe") from None
    if (
        stat.S_ISLNK(info.st_mode)
        or not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) != 0o700
    ):
        raise ReportError("standalone evidence directory is unsafe")
    return directory


def select_evidence_directory(
    supplied_set: int, supplied: str | None, *,
    standalone_parent: str | None = None,
) -> Path:
    if supplied_set not in (0, 1):
        raise ReportError("supplied check artifact directory flag is invalid")
    if supplied_set:
        if supplied is None:
            raise ReportError("supplied check artifact directory is unavailable")
        return _validate_supplied_evidence(supplied)
    return _allocate_standalone_evidence(standalone_parent)


def _validate_observations_directory(directory: Path) -> list[Path]:
    try:
        if directory.is_symlink() or not directory.is_dir():
            raise ReportError("observation directory is unavailable or unsafe")
        info = directory.stat()
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ReportError("observation directory is not private")
        return sorted(directory.iterdir(), key=lambda item: item.name)
    except ReportError:
        raise
    except OSError:
        raise ReportError("observation directory is unavailable or unsafe") from None


def read_native_observations(
    directory: Path, required: Sequence[str],
) -> dict[str, dict[str, object]]:
    """Read validated sidecars keyed by required node ID; missing is explicit."""
    expected = {_case_id(nodeid): nodeid for nodeid in required}
    result: dict[str, dict[str, object]] = {}
    for path in _validate_observations_directory(directory):
        try:
            if (
                path.is_symlink()
                or not path.is_file()
                or path.suffix != ".json"
            ):
                raise ReportError("observation record is unavailable or unsafe")
            info = path.lstat()
            if (
                info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) != 0o600
                or info.st_size > NATIVE_OBSERVATION_MAX_BYTES
            ):
                raise ReportError("observation record is unavailable or unsafe")
            payload = json.loads(path.read_text(encoding="utf-8"))
        except ReportError:
            raise
        except (OSError, UnicodeError, ValueError, RecursionError):
            raise ReportError("observation record is unavailable or malformed") from None
        case_id = path.stem
        if case_id not in expected or path.name != f"{case_id}.json":
            raise ReportError("observation record is foreign")
        observation = validate_native_observation(
            payload, expected_case_id=case_id,
        )
        if observation is None:
            raise ReportError("observation record is malformed")
        node_id = expected[case_id]
        if node_id in result:
            raise ReportError("duplicate observation record for a required case")
        result[node_id] = observation
    return result


def _failure_code(diagnostic: object) -> str:
    error_code = getattr(diagnostic, "error_code", None)
    if isinstance(error_code, str) and error_code in _FAILURE_CODES:
        return error_code
    exception_type = getattr(diagnostic, "exception_type", None)
    if exception_type == "AssertionError":
        return "ASSERTION_FAILED"
    return "EXCEPTION_RAISED"


def _selected_diagnostic(phases: Mapping[str, object], status: str) -> object | None:
    if status == "fail":
        return phases.get("call")
    if status == "error":
        return phases.get("setup") or phases.get("teardown")
    return None


def build_native_receipts(
    required: Sequence[str],
    outcomes: dict[str, tuple[str, float]],
    duplicates: set[str],
    diagnostics: Mapping[str, Mapping[str, object]] | None,
    observations: Mapping[str, Mapping[str, object]] | None,
) -> list[NativeReceipt]:
    receipts: list[NativeReceipt] = []
    available_diagnostics = diagnostics or {}
    available_observations = observations or {}
    for nodeid in required:
        case_id = _case_id(nodeid)
        if nodeid in duplicates:
            status, seconds = "duplicate", 0.0
        else:
            status, seconds = outcomes.get(nodeid, ("not-run", 0.0))
        if status not in _STATUSES:
            status = "fail"
        diagnostic = _selected_diagnostic(
            available_diagnostics.get(nodeid, {}), status,
        )
        failure = None
        failure_unavailable = False
        if status in _DIAGNOSTIC_STATUSES:
            if diagnostic is None:
                failure_unavailable = True
            else:
                file = getattr(diagnostic, "file", None)
                line = getattr(diagnostic, "line", None)
                if (
                    not isinstance(file, str)
                    or not file
                    or type(line) is not int
                    or line <= 0
                ):
                    failure_unavailable = True
                else:
                    failure = NativeFailure(
                        file=file, line=line, code=_failure_code(diagnostic),
                    )
        elif status != "pass":
            failure_unavailable = True
        raw_observation = available_observations.get(nodeid)
        if raw_observation is None or raw_observation.get("status") != _EVIDENCE_AVAILABLE:
            observation = None
            observation_unavailable = True
        else:
            observation = dict(raw_observation)
            observation_unavailable = False
        receipts.append(NativeReceipt(
            case_id=case_id,
            status=status,
            duration_seconds=round(seconds, 3),
            failure=failure,
            failure_unavailable=failure_unavailable,
            observation=observation,
            observation_unavailable=observation_unavailable,
        ))
    return receipts


def _failure_body(receipt: NativeReceipt) -> object | None:
    if receipt.failure is not None:
        return {
            "file": receipt.failure.file,
            "line": receipt.failure.line,
            "code": receipt.failure.code,
        }
    if receipt.failure_unavailable:
        return "DIAGNOSTIC_UNAVAILABLE"
    return None


def _observation_body(receipt: NativeReceipt) -> object:
    if receipt.observation is None:
        return "DIAGNOSTIC_UNAVAILABLE"
    return receipt.observation


def _case_body(receipt: NativeReceipt) -> dict[str, object]:
    return {
        "case_id": receipt.case_id,
        "status": receipt.status,
        "duration_seconds": receipt.duration_seconds,
        "failure": _failure_body(receipt),
        "observations": _observation_body(receipt),
    }


def write_native_report(
    evidence: Path, receipts: Sequence[NativeReceipt], *, error: str | None = None,
) -> None:
    descriptor = _open_private_directory(evidence)
    os.close(descriptor)
    summary: list[dict[str, object]] = []
    for index, receipt in enumerate(receipts, start=1):
        name = f"case-{index:02d}.json"
        body = _case_body(receipt)
        _write_private_json(
            evidence / name, body,
            limit=NATIVE_CASE_RECEIPT_MAX_BYTES, label="case receipt",
        )
        summary.append({
            "case_id": receipt.case_id,
            "status": receipt.status,
            "receipt": name,
        })
    _write_private_json(
        evidence / "summary.json", {"cases": summary},
        limit=NATIVE_SUMMARY_MAX_BYTES, label="summary",
    )
    if error is not None:
        print(f"NATIVE GATE REPORT FAILED: {error}", file=sys.stderr)


def _observation_environment_reason(
    receipt: NativeReceipt,
) -> str | None:
    observation = receipt.observation
    if observation is not None:
        for raw in observation.get("subcalls", []):
            if not isinstance(raw, dict):
                continue
            if raw.get("launch") == "LAUNCH_FAILED":
                return "GATE_PROCESS_FAILURE"
            if raw.get("stream") == "TIMEOUT":
                return "GATE_TIMEOUT"
            if raw.get("stream") == "SIGNALED":
                return "GATE_SIGNALED"
            if raw.get("quiescence") == "UNPROVEN":
                return "GATE_PROCESS_FAILURE"
            process_exit = raw.get("process_exit")
            if type(process_exit) is int and process_exit < 0:
                return "GATE_SIGNALED"
            failure_code = raw.get("failure_code")
            if isinstance(failure_code, str):
                reason = _ENVIRONMENT_CODES.get(failure_code)
                if reason is not None:
                    return reason
    return None


def _diagnostic_environment_reason(
    receipts: Sequence[NativeReceipt],
) -> str | None:
    for receipt in receipts:
        if receipt.status not in _ORDINARY_ERROR_STATUSES:
            continue
        observation = receipt.observation
        if observation is not None:
            for raw in observation.get("subcalls", []):
                if isinstance(raw, dict):
                    code = raw.get("failure_code")
                    if isinstance(code, str):
                        reason = _ENVIRONMENT_CODES.get(code)
                        if reason is not None:
                            return reason
        # The validated diagnostic's error code is optional and allowlisted.
        # Look it up only from the persisted safe failure code.
        failure = receipt.failure
        if failure is not None:
            reason = _ENVIRONMENT_CODES.get(failure.code)
            if reason is not None:
                return reason
    return None


def _proven_harness_failure(receipt: NativeReceipt) -> bool:
    if receipt.status != "fail":
        return False
    if receipt.failure is None or receipt.failure.code != "ASSERTION_FAILED":
        return False
    observation = receipt.observation
    if observation is None:
        return False
    if observation.get("status") != _EVIDENCE_AVAILABLE:
        return False
    if observation.get("contract") != "SATISFIED":
        return False
    return True


def _pass_evidence_consistent(receipts: Sequence[NativeReceipt]) -> bool:
    for receipt in receipts:
        observation = receipt.observation
        if observation is None:
            continue
        if observation.get("contract") == "VIOLATED":
            return False
    return True


def classify_native_gate(
    receipts: Sequence[NativeReceipt],
    aggregate_exit: int,
    *,
    report_error: str | None = None,
    reporting_ok: bool = True,
) -> GateClassification:
    """Classify the native gate from validated receipts and actual exit."""
    if not reporting_ok or report_error is not None:
        return GateClassification("ENVIRONMENT_FAILURE", "GATE_REPORT_FAILED")
    if aggregate_exit == 0:
        if (
            receipts
            and all(receipt.status == "pass" for receipt in receipts)
            and _pass_evidence_consistent(receipts)
        ):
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
            if receipt.status not in _ORDINARY_ERROR_STATUSES:
                continue
            reason = _observation_environment_reason(receipt)
            if reason is not None:
                return GateClassification("ENVIRONMENT_FAILURE", reason)
        diagnostic_reason = _diagnostic_environment_reason(receipts)
        if diagnostic_reason is not None:
            return GateClassification("ENVIRONMENT_FAILURE", diagnostic_reason)
        non_passing = [receipt for receipt in receipts if receipt.status != "pass"]
        if non_passing and all(
            _proven_harness_failure(receipt) for receipt in non_passing
        ):
            return GateClassification(
                "TEST_FAILURE", "REQUIRED_CASE_ASSERTION_FAILED",
            )
        return GateClassification("UNKNOWN", "GATE_RESULT_UNCLASSIFIED")
    return GateClassification("ENVIRONMENT_FAILURE", "GATE_PROCESS_FAILURE")


def _safe_observation_summary(observation: Mapping[str, object] | None) -> str:
    if observation is None:
        return "diagnostic=DIAGNOSTIC_UNAVAILABLE"
    contract = observation.get("contract")
    subcalls = observation.get("subcalls")
    if not isinstance(subcalls, list):
        return f"contract={contract} subcalls=0"
    parts = [f"contract={contract}", f"subcalls={len(subcalls)}"]
    codes: list[str] = []
    kinds: list[str] = []
    for raw in subcalls:
        if not isinstance(raw, Mapping):
            continue
        kind = raw.get("kind")
        if isinstance(kind, str):
            kinds.append(kind)
        for name in ("failure_code",):
            value = raw.get(name)
            if isinstance(value, str) and value not in codes:
                codes.append(value)
    parts.append("kinds=" + (",".join(kinds) if kinds else "NONE"))
    parts.append("codes=" + (",".join(codes) if codes else "NONE"))
    return " ".join(parts)


def _stdout_receipt(index: int, receipt: NativeReceipt, evidence: Path) -> str:
    parts = [
        f"{receipt.status.upper()} {receipt.case_id}",
        f"receipt={evidence / f'case-{index:02d}.json'}",
        _safe_observation_summary(receipt.observation),
    ]
    if receipt.failure is not None:
        parts.append(
            f"failure={receipt.failure.code}:{receipt.failure.file}:"
            f"{receipt.failure.line}"
        )
    elif receipt.failure_unavailable:
        parts.append("failure=DIAGNOSTIC_UNAVAILABLE")
    return " ".join(parts)


def _take_option(args: list[str], name: str) -> tuple[list[str], str | None]:
    value: str | None = None
    remaining: list[str] = []
    index = 0
    while index < len(args):
        item = args[index]
        if item == name:
            if index + 1 >= len(args) or value is not None:
                raise ReportError(f"{name} requires exactly one value")
            value = args[index + 1]
            index += 2
            continue
        if item.startswith(name + "="):
            if value is not None:
                raise ReportError(f"{name} requires exactly one value")
            value = item.split("=", 1)[1]
            index += 1
            continue
        remaining.append(item)
        index += 1
    return remaining, value


def _report_command(args: list[str]) -> int:
    try:
        args, diagnostics_value = _take_option(args, "--diagnostics")
        args, observations_value = _take_option(args, "--observations")
        args, classification_value = _take_option(args, "--classification")
    except ReportError as exc:
        print(f"NATIVE GATE REPORT FAILED: {exc}", file=sys.stderr)
        return 1
    if len(args) < 4:
        print("NATIVE GATE REPORT FAILED: missing report arguments", file=sys.stderr)
        return 1
    evidence = Path(args[0])
    junit = Path(args[1])
    try:
        aggregate_exit = parse_shell_exit_status(args[2])
    except ReportError:
        print("NATIVE GATE REPORT FAILED: aggregate status is malformed", file=sys.stderr)
        return 1
    required = args[3:]
    error: str | None = None
    outcomes: dict[str, tuple[str, float]] = {}
    duplicates: set[str] = set()
    diagnostics: dict[str, dict[str, object]] = {}
    observations: dict[str, dict[str, object]] = {}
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
    try:
        if observations_value is None or not observations_value:
            raise ReportError("observation directory is unavailable")
        observations = read_native_observations(Path(observations_value), required)
    except ReportError as exc:
        error = error or str(exc)
    receipts = build_native_receipts(
        required, outcomes, duplicates, diagnostics, observations,
    )
    reporting_ok = True
    try:
        write_native_report(evidence, receipts, error=error)
    except (OSError, ReportError):
        reporting_ok = False
        error = error or "evidence report could not be written"
    classification = classify_native_gate(
        receipts, aggregate_exit, report_error=error, reporting_ok=reporting_ok,
    )
    if classification_value is not None:
        try:
            if not classification_value:
                raise ReportError("classification path is unavailable")
            write_classification(Path(classification_value), classification)
        except ReportError as exc:
            print(f"NATIVE GATE REPORT FAILED: {exc}", file=sys.stderr)
            return 1
    for index, receipt in enumerate(receipts, start=1):
        print(_stdout_receipt(index, receipt, evidence))
    print(f"EVIDENCE {evidence}")
    if (
        not reporting_ok
        or error is not None
        or not receipts
        or any(receipt.status != "pass" for receipt in receipts)
        or classification.outcome != "PASS"
    ):
        return aggregate_exit if aggregate_exit != 0 else 1
    return 0


def resolve_final_status(
    status: int,
    *,
    outcome: str,
    reason: str,
    read_failed: bool,
    artifact_dir_set: bool,
    pytest_started: bool,
    cleanup_failed: bool,
    interrupted_signal: bool,
) -> tuple[str, str, int]:
    """Resolve the shell gate's final outcome, reason and exact exit status."""
    if type(status) is not int or not 0 <= status <= 255:
        raise ReportError("exit status is invalid")
    final_status = status
    if cleanup_failed:
        if not artifact_dir_set:
            return "NONE", "NONE", 1 if final_status == 0 else final_status
        outcome = "ENVIRONMENT_FAILURE"
        reason = "GATE_CLEANUP_FAILED"
        if final_status == 0:
            final_status = 1
    elif interrupted_signal:
        if final_status == 0:
            final_status = 130
        if not artifact_dir_set:
            return "NONE", "NONE", final_status
        outcome = "ENVIRONMENT_FAILURE"
        reason = "GATE_SIGNALED"
    elif final_status == 124:
        if not artifact_dir_set:
            return "NONE", "NONE", final_status
        outcome = "ENVIRONMENT_FAILURE"
        reason = "GATE_TIMEOUT"
    elif 125 <= final_status <= 127:
        if not artifact_dir_set:
            return "NONE", "NONE", final_status
        outcome = "ENVIRONMENT_FAILURE"
        reason = "GATE_PROCESS_FAILURE"
    elif final_status >= 128:
        if not artifact_dir_set:
            return "NONE", "NONE", final_status
        outcome = "ENVIRONMENT_FAILURE"
        reason = "GATE_SIGNALED"
    elif artifact_dir_set:
        if read_failed:
            outcome = "ENVIRONMENT_FAILURE"
            reason = (
                "GATE_REPORT_FAILED" if pytest_started
                else "GATE_PREREQUISITE_FAILED"
            )
            if final_status == 0:
                final_status = 1
        elif outcome not in FINAL_OUTCOMES or reason not in FINAL_REASONS[outcome]:
            outcome = "ENVIRONMENT_FAILURE"
            reason = "GATE_REPORT_FAILED"
            if final_status == 0:
                final_status = 1
        elif outcome == "PASS":
            if final_status != 0:
                outcome = "ENVIRONMENT_FAILURE"
                reason = "GATE_REPORT_FAILED"
        elif outcome in ("TEST_FAILURE", "UNKNOWN"):
            if not 1 <= final_status <= 123:
                outcome = "ENVIRONMENT_FAILURE"
                if final_status == 0:
                    final_status = 1
                    reason = "GATE_REPORT_FAILED"
                elif final_status == 124:
                    reason = "GATE_TIMEOUT"
                elif final_status >= 128:
                    reason = "GATE_SIGNALED"
                else:
                    reason = "GATE_REPORT_FAILED"
        elif outcome == "ENVIRONMENT_FAILURE":
            if final_status == 0:
                final_status = 1
    else:
        return "NONE", "NONE", final_status
    validate_final_result(outcome, reason, final_status)
    return outcome, reason, final_status


def _select_evidence_command(args: list[str]) -> int:
    try:
        args, supplied_set_value = _take_option(args, "--supplied-set")
        args, supplied = _take_option(args, "--supplied")
        if args or supplied_set_value not in ("0", "1"):
            raise ReportError("evidence selection arguments are malformed")
        path = select_evidence_directory(
            int(supplied_set_value), supplied,
        )
    except ReportError as exc:
        print(f"NATIVE GATE FAILED: {exc}", file=sys.stderr)
        return 1
    print(str(path))
    return 0


def _resolve_final_command(args: list[str]) -> int:
    options = (
        "--status", "--outcome", "--reason", "--read-failed",
        "--artifact-dir-set", "--pytest-started", "--cleanup-failed",
        "--interrupted-signal",
    )
    values: dict[str, str | None] = {name: None for name in options}
    try:
        remaining = list(args)
        for name in options:
            remaining, values[name] = _take_option(remaining, name)
        if remaining or any(value is None for value in values.values()):
            raise ReportError("final status arguments are malformed")
        assert all(value is not None for value in values.values())
        status = int(values["--status"] or "")
        flags = {
            name: values[name] == "1"
            for name in (
                "--read-failed", "--artifact-dir-set", "--pytest-started",
                "--cleanup-failed", "--interrupted-signal",
            )
        }
        if any(
            values[name] not in ("0", "1")
            for name in flags
        ):
            raise ReportError("final status flags are malformed")
        outcome, reason, final_status = resolve_final_status(
            status,
            outcome=values["--outcome"] or "",
            reason=values["--reason"] or "",
            read_failed=flags["--read-failed"],
            artifact_dir_set=flags["--artifact-dir-set"],
            pytest_started=flags["--pytest-started"],
            cleanup_failed=flags["--cleanup-failed"],
            interrupted_signal=flags["--interrupted-signal"],
        )
    except (ReportError, ValueError) as exc:
        print(f"NATIVE GATE FAILED: {exc}", file=sys.stderr)
        return 1
    print(f"{outcome} {reason} {final_status}")
    return 0


def _classification_read_command(args: list[str]) -> int:
    try:
        args, value = _take_option(args, "--file")
        if args or not value:
            raise ReportError("classification read arguments are malformed")
        classification = read_classification(Path(value))
    except ReportError as exc:
        print(f"NATIVE GATE REPORT FAILED: {exc}", file=sys.stderr)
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
    assert all(value is not None for value in values.values())
    try:
        exit_code = int(values["--exit-code"] or "")
    except ValueError:
        raise ReportError("result exit code is invalid") from None
    return (
        Path(values["--directory"] or ""),
        values["--outcome"] or "",
        values["--reason-code"] or "",
        exit_code,
    )


def write_native_final_result(
    directory: Path, outcome: str, reason_code: str, exit_code: int,
) -> None:
    validate_final_result(outcome, reason_code, exit_code)
    descriptor = _open_private_directory(directory)
    try:
        try:
            os.stat("result.json", dir_fd=descriptor, follow_symlinks=False)
        except FileNotFoundError:
            pass
        except OSError:
            raise ReportError("result path is unavailable or unsafe") from None
        else:
            raise ReportError("existing result evidence is never overwritten")
    finally:
        os.close(descriptor)
    write_final_result(directory, outcome, reason_code, exit_code)


def _final_result_command(args: list[str]) -> int:
    try:
        directory, outcome, reason_code, exit_code = _parse_final_result_args(args)
        write_native_final_result(directory, outcome, reason_code, exit_code)
    except ReportError as exc:
        print(f"NATIVE GATE RESULT FAILED: {exc}", file=sys.stderr)
        return 1
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] == "select-evidence":
        return _select_evidence_command(args[1:])
    if args and args[0] == "resolve-final":
        return _resolve_final_command(args[1:])
    if args and args[0] == "final-result":
        return _final_result_command(args[1:])
    if args and args[0] == "classification-read":
        return _classification_read_command(args[1:])
    return _report_command(args)


if __name__ == "__main__":
    raise SystemExit(main())
