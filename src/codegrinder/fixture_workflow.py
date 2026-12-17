"""Workflow-attempt correlation for private v2 fixture journals.

The fixture lifecycle journal remains authoritative for provider ownership,
original source/topology pins and cleanup.  This module only proves that a v2
workflow operation belongs to the exact existing Step Attempt before any
recovery, retry, correction or provider effect.  It never reads current TOML
or candidate Compose bytes and never writes provider evidence.
"""
from __future__ import annotations

import json
import os
import re
import stat
from pathlib import Path

from .fixture_lifecycle import (
    SCHEMA_V2,
    FixtureLifecycleError,
    FixturePhase,
    FixtureStore,
    _process_identity,
    _record_error,
    _scratch_state,
    _ScratchState,
    _validate_fixture_set,
    _validate_operation,
)

CLAIM_KEY = "fixture_operation_claim"
RECOVERY_KEY = "fixture_recovery"
_MARKER_KEYS = ("fixture_verify_admission", "fixture_pre_admission_failure")
_IMMUTABLE_EVIDENCE_KEYS = (CLAIM_KEY, *_MARKER_KEYS, "fixture_ids")
_VALID_PHASES = frozenset(phase.value for phase in FixturePhase)
_LAUNCH_ORDER = {"NOT_STARTED": 0, "LAUNCHING": 1, "LAUNCHED": 2}
_ATTEMPT_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,255}$")
_MAX_ATTEMPT_BYTES = 1024 * 1024


def _safe_attempt_path(state_dir: Path, pr_id: str, attempt_id: str) -> Path:
    if (
        not isinstance(pr_id, str)
        or not pr_id
        or not _ATTEMPT_ID.fullmatch(pr_id)
        or "/" in pr_id  # PR IDs are directory components, never nested paths.
    ):
        raise _record_error("workflow attempt PR identity is invalid")
    if not isinstance(attempt_id, str) or not _ATTEMPT_ID.fullmatch(attempt_id) or "/" in attempt_id:
        raise _record_error("workflow attempt identity is invalid")
    return Path(state_dir) / "attempts" / pr_id / (attempt_id + ".json")


def _read_json_object(path: Path, *, limit: int = _MAX_ATTEMPT_BYTES) -> dict | None:
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return None
    except OSError:
        raise _record_error("workflow attempt journal is unreadable") from None
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
        raise _record_error("workflow attempt journal is unsafe")
    if metadata.st_size > limit:
        raise _record_error("workflow attempt journal exceeds its size bound")
    try:
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        raise _record_error("workflow attempt journal is unreadable") from None
    try:
        opened = os.fstat(descriptor)
        if not stat.S_ISREG(opened.st_mode) or opened.st_size > limit:
            raise _record_error("workflow attempt journal is unsafe")
        data = os.read(descriptor, limit + 1)
    except OSError:
        raise _record_error("workflow attempt journal is unreadable") from None
    finally:
        os.close(descriptor)
    if len(data) > limit:
        raise _record_error("workflow attempt journal exceeds its size bound")
    try:
        value = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise _record_error("workflow attempt journal is malformed") from None
    if not isinstance(value, dict):
        raise _record_error("workflow attempt journal is malformed")
    return value


def read_workflow_state(state_dir: Path) -> dict | None:
    """Read state.json when present; malformed present state is invalid evidence."""
    path = Path(state_dir) / "state.json"
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return None
    except OSError:
        raise _record_error("workflow state is unreadable") from None
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
        raise _record_error("workflow state is unsafe")
    return _read_json_object(path, limit=64 * 1024 * 1024)


def _state_attempt(state: object, pr_id: str, attempt_id: str) -> dict | None:
    if not isinstance(state, dict):
        return None
    prs = state.get("prs")
    if not isinstance(prs, dict):
        return None
    entry = prs.get(pr_id)
    if not isinstance(entry, dict):
        return None
    record = entry.get("execution")
    if isinstance(record, dict) and record.get("id") == attempt_id:
        return record
    return None


def _validate_attempt_identity(record: object, operation: dict) -> dict:
    if not isinstance(record, dict):
        raise _record_error("workflow attempt journal is malformed")
    if (
        record.get("id") != operation.get("operation_id")
        or record.get("pr_id") != operation.get("pr_id")
        or record.get("stage") != operation.get("stage")
    ):
        raise _record_error("fixture operation identity does not match its workflow attempt")
    status = record.get("status")
    if not isinstance(status, str) or status not in {
        "RUNNING", "SUCCEEDED", "FAILED", "INTERRUPTED", "RECOVERED", "SUPERSEDED",
    }:
        raise _record_error("workflow attempt status is invalid")
    return record


def _audit_for_attempt(
    state_dir: Path, operation: dict, *, required: bool
) -> dict | None:
    path = _safe_attempt_path(
        state_dir, str(operation.get("pr_id")), str(operation.get("operation_id"))
    )
    audit = _read_json_object(path)
    if audit is None:
        if required:
            raise _record_error("workflow attempt audit journal is missing")
        return None
    return _validate_attempt_identity(audit, operation)


def locate_attempt(
    state_dir: Path,
    operation: dict,
    *,
    state: object | None = None,
    missing_ok: bool = False,
) -> tuple[dict | None, dict | None, bool]:
    """Return (authoritative attempt, audit if present, from_state).

    state.json is authoritative for the current attempt when its audit copy
    lags.  Otherwise the archived attempt journal must exist and agree.
    """
    pr_id = operation.get("pr_id")
    attempt_id = operation.get("operation_id")
    if not isinstance(pr_id, str) or not isinstance(attempt_id, str):
        raise _record_error("fixture operation identity is invalid")
    active_state = read_workflow_state(state_dir) if state is None else state
    current = _state_attempt(active_state, pr_id, attempt_id)
    audit = _audit_for_attempt(state_dir, operation, required=False)
    if current is not None:
        current = _validate_attempt_identity(current, operation)
        # A lagging audit is allowed; a conflicting identity is not.
        return current, audit, True
    if audit is not None:
        return audit, audit, False
    if missing_ok:
        return None, None, False
    raise _record_error("fixture operation has no matching workflow attempt")


def _validate_claim(claim: object, operation: dict, fixture_ids: list[str]) -> None:
    if not isinstance(claim, dict) or set(claim) != {
        "operation_id", "pr_id", "stage", "schema", "fixture_ids", "selection",
    }:
        raise _record_error("workflow fixture claim is malformed")
    if (
        claim.get("operation_id") != operation["operation_id"]
        or claim.get("pr_id") != operation["pr_id"]
        or claim.get("stage") != operation["stage"]
        or claim.get("schema") != SCHEMA_V2
        or claim.get("fixture_ids") != fixture_ids
        or claim.get("selection") != operation.get("trusted_selection")
    ):
        raise _record_error("workflow fixture claim conflicts with the fixture journal")


def _validate_redacted_operation(
    redacted: object, operation: dict, pinned_records: list
) -> None:
    if not isinstance(redacted, dict):
        raise _record_error("workflow fixture evidence is malformed")
    if (
        redacted.get("operation_id") != operation["operation_id"]
        or redacted.get("pr_id") != operation["pr_id"]
        or redacted.get("stage") != operation["stage"]
    ):
        raise _record_error("workflow fixture evidence conflicts with the fixture journal")
    phase = redacted.get("phase")
    if not isinstance(phase, str) or phase not in _VALID_PHASES:
        raise _record_error("workflow fixture evidence is malformed")
    if phase == "CLEANED" and operation.get("phase") != "CLEANED":
        raise _record_error("workflow fixture evidence claims cleanup without a cleaned journal")
    if "fixtures" not in redacted:
        raise _record_error("workflow fixture evidence is malformed")
    fixtures = redacted["fixtures"]
    if not isinstance(fixtures, list) or len(fixtures) != len(pinned_records):
        raise _record_error("workflow fixture evidence has the wrong fixture set")
    for entry, pinned in zip(fixtures, pinned_records):
        record = pinned.record
        if (
            not isinstance(entry, dict)
            or entry.get("fixture_id") != record.get("fixture_id")
            or entry.get("instance_id") != record.get("instance_id")
            or entry.get("spec_sha256") != record.get("spec_sha256")
        ):
            raise _record_error("workflow fixture evidence conflicts with its allocations")


def _validate_attempt_fixture_ids(record: dict, fixture_ids: list[str]) -> None:
    if "fixture_ids" not in record:
        return
    value = record["fixture_ids"]
    if (
        not isinstance(value, list)
        or any(not isinstance(item, str) or not item for item in value)
        or len(set(value)) != len(value)
        or value != fixture_ids
    ):
        raise _record_error("workflow attempt fixture identifiers conflict with the fixture operation")


def _validate_attempt_evidence(
    record: dict,
    operation: dict,
    fixture_ids: list[str],
    pinned_records: list,
) -> None:
    _validate_attempt_fixture_ids(record, fixture_ids)
    if CLAIM_KEY in record:
        _validate_claim(record[CLAIM_KEY], operation, fixture_ids)
    if "fixture_operation" in record:
        _validate_redacted_operation(record["fixture_operation"], operation, pinned_records)
    for key in _MARKER_KEYS:
        if key not in record:
            continue
        marker = record[key]
        if (
            not isinstance(marker, dict)
            or marker.get("operation_id") != operation["operation_id"]
        ):
            raise _record_error(f"workflow {key} conflicts with the fixture operation")


def _validate_audit_against_current(current: dict, audit: dict) -> None:
    for key in (*_IMMUTABLE_EVIDENCE_KEYS, "fixture_operation"):
        if key not in audit:
            continue
        if key not in current:
            raise _record_error(f"workflow archived {key} is absent from the current attempt")
        if key != "fixture_operation" and audit[key] != current[key]:
            raise _record_error(f"workflow archived {key} conflicts with the current attempt")


def _launch_record(record: dict) -> tuple[int, dict | None]:
    launch_state = record.get("launch_state")
    if not isinstance(launch_state, str) or launch_state not in _LAUNCH_ORDER:
        raise _record_error("workflow attempt launch state is invalid")
    process = record.get("process")
    normalized = None
    if process is not None:
        try:
            normalized = _process_identity(process)
        except Exception:
            raise _record_error("workflow attempt process identity is malformed") from None
        if launch_state != "LAUNCHED":
            raise _record_error("workflow attempt launch evidence is inconsistent")
    elif launch_state == "LAUNCHED":
        raise _record_error("workflow attempt launch evidence is inconsistent")
    return _LAUNCH_ORDER[launch_state], normalized


def _validate_audit_launch(audit: dict, attempt: dict) -> None:
    if (
        audit.get("id") != attempt.get("id")
        or audit.get("pr_id") != attempt.get("pr_id")
        or audit.get("stage") != attempt.get("stage")
    ):
        raise _record_error("workflow attempt audit identity conflicts with current state")
    attempt_rank, attempt_process = _launch_record(attempt)
    audit_rank, audit_process = _launch_record(audit)
    if audit_rank > attempt_rank:
        raise _record_error("workflow attempt audit launch phase is ahead of current state")
    if audit_process is not None and (
        attempt_process is None or audit_process != attempt_process
    ):
        raise _record_error("workflow attempt audit process conflicts with current state")


def correlate_v2_operation(
    store: FixtureStore,
    operation: dict,
    instance_records: list[dict],
    *,
    state: object | None = None,
    missing_ok: bool = False,
) -> tuple[dict, dict] | None:
    """Validate one v2 operation against its exact Step Attempt and records.

    Returns a secret-free correlation plus internal loaded evidence.  A
    missing attempt returns None only for read-only lifecycle probes that pass
    ``missing_ok``; workflow recovery always requires an exact association.
    """
    if not isinstance(operation, dict) or operation.get("schema") != SCHEMA_V2:
        raise _record_error("workflow fixture correlation requires a v2 operation")
    _validate_operation(operation)
    pinned_records = _validate_fixture_set(operation, instance_records, store=store)
    ordered = [pinned.record for pinned in pinned_records]
    fixture_ids = [record["fixture_id"] for record in ordered]
    if len(set(fixture_ids)) != len(fixture_ids):
        raise _record_error("fixture operation repeats a fixture identity")
    attempt, audit, from_state = locate_attempt(
        store.state_dir, operation, state=state, missing_ok=missing_ok
    )
    if attempt is None:
        return None
    assert audit is not None or from_state

    _validate_attempt_evidence(attempt, operation, fixture_ids, pinned_records)
    if audit is not None and audit is not attempt:
        _validate_attempt_evidence(audit, operation, fixture_ids, pinned_records)
        if from_state:
            _validate_audit_against_current(attempt, audit)
    if CLAIM_KEY not in attempt:
        raise _record_error("workflow attempt fixture claim is missing")

    attempt_rank, attempt_process = _launch_record(attempt)
    if audit is not None and audit is not attempt:
        _validate_audit_launch(audit, attempt)

    workload = operation["workload"]
    launched, process = workload["launched"], workload["process"]
    attempt_launch = attempt.get("launch_state")
    if launched:
        if attempt_rank != _LAUNCH_ORDER["LAUNCHED"] or attempt_process is None:
            raise _record_error("workflow attempt launch evidence conflicts with the fixture workload")
        if process != attempt_process:
            raise _record_error("workflow attempt process conflicts with the fixture workload")
    else:
        bindable_launch_window = (
            operation["phase"] == "LAUNCHING"
            and attempt_launch == "LAUNCHED"
            and attempt_process is not None
        )
        if attempt_process is not None and not bindable_launch_window:
            raise _record_error("workflow attempt process conflicts with the fixture workload")

    correlation = {
        "operation_id": operation["operation_id"],
        "pr_id": operation["pr_id"],
        "stage": operation["stage"],
        "schema": SCHEMA_V2,
        "fixture_ids": fixture_ids,
        "instance_ids": list(operation["instance_ids"]),
        "source_commit": operation["trusted_selection"]["commit"],
        "provenance_sha256": _provenance_digest(operation["trusted_selection"]),
        "phase": operation["phase"],
        "attempt_status": attempt.get("status"),
    }
    loaded = {
        "attempt": attempt,
        "audit": audit,
        "from_state": from_state,
        "pinned": pinned_records,
        "ordered": ordered,
    }
    return correlation, loaded


def _provenance_digest(selection: object) -> str:
    # Reuse the lifecycle canonical hash without importing private names twice.
    from .fixture_lifecycle import _sha256

    return _sha256(selection)


def audit_is_lag_compatible(audit: dict, attempt: dict) -> bool:
    """An audit may lag state.json, but may never contradict launch identity."""
    try:
        _validate_audit_launch(audit, attempt)
    except FixtureLifecycleError:
        return False
    return True


def bindable_launch_identity(
    store: FixtureStore, operation: dict, instance_records: list[dict]
) -> dict | None:
    """Return exact attempt-backed identity for a LAUNCHING fixture operation.

    Only a current authoritative state record durably marked LAUNCHED with a
    lag-compatible audit and exact validated fixture pins can bind.  Every
    absent or conflicting case returns None so recovery retains UNKNOWN.
    """
    if operation.get("phase") != "LAUNCHING" or operation.get("workload") != {
        "launched": False, "process": None,
    }:
        return None
    try:
        correlated = correlate_v2_operation(
            store, operation, instance_records, state=None, missing_ok=True,
        )
    except Exception:
        return None
    if correlated is None:
        return None
    _public, loaded = correlated
    attempt, audit = loaded["attempt"], loaded["audit"]
    if not loaded["from_state"] or audit is None:
        return None
    if attempt.get("launch_state") != "LAUNCHED" or attempt.get("process") is None:
        return None
    if not audit_is_lag_compatible(audit, attempt):
        return None
    try:
        return _process_identity(attempt["process"])
    except Exception:
        return None


def workflow_attempt_launched(
    store: FixtureStore, operation: dict, instance_records: list[dict]
) -> bool:
    """Return True when matching workflow attempt evidence contradicts an unlaunched phase."""
    try:
        correlated = correlate_v2_operation(
            store, operation, instance_records, state=None, missing_ok=True,
        )
    except Exception:
        # Present malformed/conflicting correlation is not proof of no launch.
        return True
    if correlated is None:
        return False
    _public, loaded = correlated
    attempt = loaded["attempt"]
    return attempt.get("launch_state") == "LAUNCHED" or attempt.get("process") is not None


def workflow_attempt_conflict(
    store: FixtureStore, operation: dict, instance_records: list[dict]
) -> str | None:
    """Return a fixed conflict code for direct lifecycle recovery, if any."""
    try:
        correlated = correlate_v2_operation(
            store, operation, instance_records, state=None, missing_ok=True,
        )
    except Exception:
        return "FIXTURE_RECORD_INVALID"
    if correlated is None:
        return None
    _public, loaded = correlated
    attempt, audit = loaded["attempt"], loaded["audit"]
    if audit is not None and not audit_is_lag_compatible(audit, attempt):
        return "FIXTURE_RECORD_INVALID"
    return None


def validate_cleaned_operation(store: FixtureStore, operation: dict) -> list[dict]:
    """Require a fully cleaned, scratch-free v2 operation and ordered records."""
    if not isinstance(operation, dict) or operation.get("schema") != SCHEMA_V2:
        raise _record_error("cleaned fixture correlation requires a v2 operation")
    _validate_operation(operation)
    records: list[dict] = []
    for instance_id in operation["instance_ids"]:
        record = store.read_instance(instance_id)
        if record is None:
            raise _record_error("fixture operation references a missing instance record")
        records.append(record)
    _validate_fixture_set(operation, records, store=store)
    if operation.get("phase") != "CLEANED":
        raise _record_error("fixture operation is not fully cleaned")
    cleanup = operation.get("cleanup")
    if cleanup is not None:
        if (
            not isinstance(cleanup, dict)
            or set(cleanup) != {"cleaned_instance_ids", "retained_instance_ids"}
            or cleanup.get("retained_instance_ids") != []
            or not isinstance(cleanup.get("cleaned_instance_ids"), list)
            or len(cleanup["cleaned_instance_ids"]) != len(operation["instance_ids"])
            or set(cleanup["cleaned_instance_ids"]) != set(operation["instance_ids"])
        ):
            raise _record_error("cleaned fixture operation has contradictory cleanup evidence")
    for record in records:
        if record.get("phase") != "CLEANED":
            raise _record_error("fixture operation has an uncleaned instance")
        if _scratch_state(store, record) is not _ScratchState.ABSENT:
            raise _record_error("cleaned fixture operation still owns private scratch")
    return records


def persist_launch_binding(
    store: FixtureStore, operation: dict, identity: object
) -> dict:
    """Persist one validated attempt-backed process binding before cleanup."""
    if not isinstance(operation, dict) or operation.get("phase") != "LAUNCHING" or operation.get("workload") != {
        "launched": False, "process": None,
    }:
        raise _record_error("fixture operation is not awaiting a launch binding")
    checked = _process_identity(identity)
    prospective = dict(operation)
    prospective["workload"] = {"launched": True, "process": checked}
    prospective["phase"] = "ACTIVE"
    _validate_operation(prospective)
    store.write_operation(prospective)
    return prospective
