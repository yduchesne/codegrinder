"""Private, durable attempt-scoped Linux and Podman observations.

This module persists bounded, identity-bound snapshots and comparisons for
covered native Step Attempts.  It is deliberately observation-only: no file or
function here grants process ownership, fixture cleanup, retry, publication or
public inspection authority.  The workflow attempt journal remains authoritative
for admission while fixture journals and check artifacts retain their existing
ownership and classification meaning.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import stat
import uuid
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from typing import Any

from . import podman_audit, resource_audit
from .pr_identifiers import validate_pr_identifier


def collect_linux_processes(targets: object) -> dict:
    """Delegate to the read-only Linux collector at call time."""
    return resource_audit.collect_linux_processes(targets)


def collect_podman_observation(linux_observation: object) -> dict:
    """Delegate to the read-only Podman collector at call time."""
    return podman_audit.collect_podman_observation(linux_observation)


def compare_process_observations(before: object, after: object) -> dict:
    return resource_audit.compare_process_observations(before, after)


def compare_podman_observations(before: object, after: object) -> dict:
    return podman_audit.compare_podman_observations(before, after)

SCHEMA_VERSION = 1
VISIBILITY = "PRIVATE"
ROOT_NAME = "attempt-observations"
MARKER_KEY = "attempt_observation"
COVERED_STAGES = frozenset({"CODE", "CODE_FIXUP", "VERIFY"})

MAX_SNAPSHOT_BYTES = 2 * 1024 * 1024 + 4096
MAX_COMPARISON_BYTES = 4 * 1024 * 1024
MAX_INCOMPLETE_BYTES = 4096
MAX_MARKER_BYTES = 64 * 1024
MAX_JOURNAL_BYTES = 1024 * 1024
MAX_MANIFEST_BYTES = 1024 * 1024
MAX_JSON_BYTES = MAX_COMPARISON_BYTES

ADMITTED = "ADMITTED"
LEGACY = "LEGACY"

PHASE_BASELINE = "BASELINE"
PHASE_FINAL = "FINAL"
PHASE_RECOVERY_FINAL = "RECOVERY_FINAL"
PHASE_COMPARISON = "COMPARISON"
PHASE_INCOMPLETE = "INCOMPLETE"
PHASES = frozenset({
    PHASE_BASELINE, PHASE_FINAL, PHASE_RECOVERY_FINAL,
    PHASE_COMPARISON, PHASE_INCOMPLETE,
})
SNAPSHOT_PHASES = frozenset({PHASE_BASELINE, PHASE_FINAL, PHASE_RECOVERY_FINAL})
FINAL_PHASES = frozenset({PHASE_FINAL, PHASE_RECOVERY_FINAL})
LAUNCH_STATES = frozenset({"PREPARED", "LAUNCHING", "LAUNCHED"})
_LAUNCH_RANK = {"PREPARED": 1, "LAUNCHING": 2, "LAUNCHED": 3}
PERSISTENCE_CODE = "ATTEMPT_OBSERVATION_BASELINE_FAILED"
LOCK_CODE = "RECOVERY_OBSERVATION_LOCK_REQUIRED"

REASON_CODES = frozenset({
    "BASELINE_MISSING",
    "BASELINE_PIN_MISSING",
    "BASELINE_PIN_INVALID",
    "BASELINE_INVALID",
    "BASELINE_IDENTITY_MISMATCH",
    "BASELINE_COLLECTION_FAILED",
    "BASELINE_PERSIST_FAILED",
    "FINAL_MISSING",
    "FINAL_PIN_INVALID",
    "FINAL_INVALID",
    "FINAL_IDENTITY_MISMATCH",
    "FINAL_COLLECTION_FAILED",
    "FINAL_PERSIST_FAILED",
    "RECOVERY_FINAL_INVALID",
    "RECOVERY_FINAL_PERSIST_FAILED",
    "RECOVERY_FINAL_COLLECTION_FAILED",
    "SNAPSHOT_TOO_LARGE",
    "COMPARISON_INVALID",
    "COMPARISON_PIN_MISMATCH",
    "COMPARISON_TOO_LARGE",
    "COMPARISON_PERSIST_FAILED",
    "LINUX_COMPARISON_REJECTED",
    "PODMAN_COMPARISON_REJECTED",
    "TARGET_SET_CHANGED",
    "TARGET_MISMATCH",
    "EVIDENCE_CONFLICT",
    "IDENTITY_INVALID",
    "MARKER_INVALID",
    "PATH_UNSAFE",
    "READ_FAILED",
    "CHECK_NOT_STARTED",
    "CHECK_LAUNCH_UNCERTAIN",
    "ATTEMPT_LAUNCH_UNCERTAIN",
    "PUBLICATION_FAILED",
    "EVIDENCE_INVALID",
    "SNAPSHOT_INVALID",
})

_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_NONCE = re.compile(r"^[0-9a-f]{32}$")
_ATTEMPT_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,255}$")
_REASON = re.compile(r"^[A-Z][A-Z0-9_]{0,79}$")
_FILENAME = re.compile(
    r"^(?:attempt|check-[0-9]{1,12})-"
    r"(?:baseline|final|recovery-final|comparison)"
    r"(?:-incomplete)?\.json$"
)
_DIGITS = re.compile(r"^(?:0|[1-9][0-9]{0,11})$")
_PIN_KEYS = frozenset({"sha256", "size_bytes"})
_IDENTITY_KEYS = (
    "version", "visibility", "workflow_digest", "nonce", "pr_id", "stage",
    "attempt_id", "check_index", "phase",
)
_SNAPSHOT_KEYS = frozenset((*_IDENTITY_KEYS, "linux", "podman"))
_COMPARISON_KEYS = frozenset((
    *_IDENTITY_KEYS, "baseline_pin", "final_pin",
    "linux_comparison", "podman_comparison",
))
_INCOMPLETE_KEYS = frozenset((*_IDENTITY_KEYS, "reason_code"))
_MARKER_KEYS = frozenset({
    "version", "workflow_digest", "nonce", "baseline", "baseline_pin",
    "final", "final_pin", "checks",
})
_CHECK_MARKER_KEYS = frozenset({
    "baseline", "baseline_pin", "final", "final_pin", "launched",
    "launch_state",
})
_MANIFEST_OBSERVATION_KEYS = frozenset({
    "version", "workflow_digest", "nonce", "pr_id", "stage", "attempt_id",
    "checks",
})
_MANIFEST_CHECK_KEYS = frozenset({
    "baseline", "launched", "final", "launch_state",
})


class ObservationError(ValueError):
    """One fixed non-secret observation failure classification."""

    def __init__(self, code: str) -> None:
        self.code = code if code in REASON_CODES else "EVIDENCE_INVALID"
        super().__init__(self.code)


def _fixed_code(code: object, default: str = "EVIDENCE_INVALID") -> str:
    if isinstance(code, str) and code in REASON_CODES:
        return code
    return default


def workflow_digest(state_dir: Path | str) -> str:
    """Bind evidence to the canonical workflow state directory path."""
    path = os.path.realpath(os.path.abspath(os.fspath(state_dir)))
    return hashlib.sha256(path.encode("utf-8")).hexdigest()


def canonical_state_dir(state_dir: Path | str) -> Path:
    return Path(os.path.realpath(os.path.abspath(os.fspath(state_dir))))


def new_nonce() -> str:
    """Return a non-secret random 128-bit identity component."""
    return secrets.token_hex(16)


def _pin(value: object, *, limit: int = MAX_SNAPSHOT_BYTES) -> dict[str, Any]:
    if (
        not isinstance(value, dict)
        or set(value) != _PIN_KEYS
        or not isinstance(value.get("sha256"), str)
        or _HEX64.fullmatch(value["sha256"]) is None
        or type(value.get("size_bytes")) is not int
        or value["size_bytes"] < 0
        or value["size_bytes"] > limit
    ):
        raise ObservationError("EVIDENCE_INVALID")
    return {"sha256": value["sha256"], "size_bytes": value["size_bytes"]}


def fingerprint(data: bytes) -> dict[str, int | str]:
    return {"sha256": hashlib.sha256(data).hexdigest(), "size_bytes": len(data)}


def _validate_identity_fields(identity: object) -> dict[str, Any]:
    if not isinstance(identity, Mapping):
        raise ObservationError("IDENTITY_INVALID")
    value = dict(identity)
    try:
        pr_id = validate_pr_identifier(value.get("pr_id"))
    except (TypeError, ValueError):
        raise ObservationError("IDENTITY_INVALID") from None
    stage = value.get("stage")
    if not isinstance(stage, str) or stage not in COVERED_STAGES:
        raise ObservationError("IDENTITY_INVALID")
    attempt_id = value.get("attempt_id")
    if (
        not isinstance(attempt_id, str)
        or _ATTEMPT_ID.fullmatch(attempt_id) is None
        or "/" in attempt_id
        or "\\" in attempt_id
        or attempt_id in (".", "..")
    ):
        raise ObservationError("IDENTITY_INVALID")
    workflow = value.get("workflow_digest")
    if not isinstance(workflow, str) or _HEX64.fullmatch(workflow) is None:
        raise ObservationError("IDENTITY_INVALID")
    nonce = value.get("nonce")
    if not isinstance(nonce, str) or _NONCE.fullmatch(nonce) is None:
        raise ObservationError("IDENTITY_INVALID")
    check_index = value.get("check_index")
    if check_index is not None and (
        type(check_index) is not int or check_index < 0 or check_index > 10**9
    ):
        raise ObservationError("IDENTITY_INVALID")
    return {
        "workflow_digest": workflow,
        "nonce": nonce,
        "pr_id": pr_id,
        "stage": stage,
        "attempt_id": attempt_id,
        "check_index": check_index,
    }


def _identity(identity: object, *, check_index: object = "__same__") -> dict[str, Any]:
    value = _validate_identity_fields(identity)
    if check_index != "__same__":
        if check_index is not None and (
            type(check_index) is not int or check_index < 0 or check_index > 10**9
        ):
            raise ObservationError("IDENTITY_INVALID")
        value["check_index"] = check_index
    return value


def identity_from_marker(
    state_dir: Path | str,
    marker: object,
    *,
    pr_id: str,
    stage: str,
    attempt_id: str,
    check_index: int | None = None,
) -> dict[str, Any]:
    validated = validate_marker(
        marker, state_dir=state_dir, pr_id=pr_id, stage=stage, attempt_id=attempt_id,
    )
    if check_index is not None and (
        type(check_index) is not int or check_index < 0 or check_index > 10**9
    ):
        raise ObservationError("IDENTITY_INVALID")
    return {
        "workflow_digest": validated["workflow_digest"],
        "nonce": validated["nonce"],
        "pr_id": pr_id,
        "stage": stage,
        "attempt_id": attempt_id,
        "check_index": check_index,
    }


def new_marker(state_dir: Path | str) -> dict[str, Any]:
    return {
        "version": SCHEMA_VERSION,
        "workflow_digest": workflow_digest(state_dir),
        "nonce": new_nonce(),
        "baseline": None,
        "baseline_pin": None,
        "final": None,
        "final_pin": None,
        "checks": {},
    }


def _launch_fields(
    value: Mapping[str, Any], error_code: str,
) -> tuple[bool, str | None]:
    launched = value.get("launched", False)
    if type(launched) is not bool:
        raise ObservationError(error_code)
    launch_state = value.get("launch_state")
    if launch_state is not None:
        if not isinstance(launch_state, str) or launch_state not in LAUNCH_STATES:
            raise ObservationError(error_code)
        expected = launch_state == "LAUNCHED"
        if launched != expected:
            raise ObservationError(error_code)
    return launched, launch_state


def _advance_launch_state(
    entry: dict[str, Any],
    launch_state: object,
    launched: object,
    error_code: str,
) -> None:
    existing_state = entry.get("launch_state")
    existing_launched = bool(entry.get("launched", False))
    new_state = existing_state
    if launch_state != "__same__":
        if not isinstance(launch_state, str) or launch_state not in LAUNCH_STATES:
            raise ObservationError(error_code)
        if existing_state is not None and _LAUNCH_RANK[launch_state] < _LAUNCH_RANK[existing_state]:
            raise ObservationError("EVIDENCE_CONFLICT")
        if existing_launched and launch_state != "LAUNCHED":
            raise ObservationError("EVIDENCE_CONFLICT")
        new_state = launch_state
    new_launched = existing_launched
    if launched != "__same__":
        if type(launched) is not bool:
            raise ObservationError("EVIDENCE_INVALID")
        new_launched = launched
    if new_state is not None:
        expected = new_state == "LAUNCHED"
        if launch_state == "__same__" and launched != "__same__" and new_launched != expected:
            raise ObservationError(error_code)
        if launch_state != "__same__":
            if launched != "__same__" and new_launched != expected:
                raise ObservationError(error_code)
            new_launched = expected
    entry["launched"] = new_launched
    entry["launch_state"] = new_state


def _check_marker(value: object) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ObservationError("MARKER_INVALID")
    if set(value) - _CHECK_MARKER_KEYS:
        raise ObservationError("MARKER_INVALID")
    baseline = value.get("baseline")
    baseline_pin = value.get("baseline_pin")
    final = value.get("final")
    final_pin = value.get("final_pin")
    if baseline is not None and baseline_pin is not None and baseline != baseline_pin:
        raise ObservationError("MARKER_INVALID")
    resolved_baseline = baseline if baseline is not None else baseline_pin
    resolved_final = final if final is not None else final_pin
    if resolved_baseline is not None:
        resolved_baseline = _pin(resolved_baseline)
    if resolved_final is not None:
        resolved_final = _pin(resolved_final)
    launched, launch_state = _launch_fields(value, "MARKER_INVALID")
    return {
        "baseline": resolved_baseline,
        "baseline_pin": resolved_baseline,
        "final": resolved_final,
        "final_pin": resolved_final,
        "launched": launched,
        "launch_state": launch_state,
    }


def _copy_check_marker_entry(entry: Mapping[str, Any]) -> dict[str, Any]:
    checked = _check_marker(entry)
    result = {
        "baseline": None if checked["baseline"] is None else dict(checked["baseline"]),
        "baseline_pin": None if checked["baseline_pin"] is None else dict(checked["baseline_pin"]),
        "final": None if checked["final"] is None else dict(checked["final"]),
        "final_pin": None if checked["final_pin"] is None else dict(checked["final_pin"]),
        "launched": checked["launched"],
    }
    if checked.get("launch_state") is not None:
        result["launch_state"] = checked["launch_state"]
    return result


def validate_marker(
    marker: object,
    *,
    state_dir: Path | str,
    pr_id: str,
    stage: str,
    attempt_id: str,
) -> dict[str, Any]:
    if not isinstance(marker, Mapping) or set(marker) - _MARKER_KEYS:
        raise ObservationError("MARKER_INVALID")
    if (
        type(marker.get("version")) is not int
        or marker.get("version") != SCHEMA_VERSION
        or marker.get("workflow_digest") != workflow_digest(state_dir)
        or not isinstance(marker.get("nonce"), str)
        or _NONCE.fullmatch(marker["nonce"]) is None
    ):
        raise ObservationError("MARKER_INVALID")
    if stage not in COVERED_STAGES:
        raise ObservationError("MARKER_INVALID")
    try:
        checked_pr = validate_pr_identifier(pr_id)
    except (TypeError, ValueError):
        raise ObservationError("MARKER_INVALID") from None
    if (
        checked_pr != pr_id
        or not isinstance(attempt_id, str)
        or _ATTEMPT_ID.fullmatch(attempt_id) is None
        or "/" in attempt_id
    ):
        raise ObservationError("MARKER_INVALID")
    baseline = marker.get("baseline")
    baseline_pin = marker.get("baseline_pin")
    if baseline is not None and baseline_pin is not None and baseline != baseline_pin:
        raise ObservationError("MARKER_INVALID")
    resolved_baseline = baseline if baseline is not None else baseline_pin
    if resolved_baseline is not None:
        resolved_baseline = _pin(resolved_baseline)
    final = marker.get("final")
    final_pin = marker.get("final_pin")
    if final is not None and final_pin is not None and final != final_pin:
        raise ObservationError("MARKER_INVALID")
    resolved_final = final if final is not None else final_pin
    if resolved_final is not None:
        resolved_final = _pin(resolved_final)
    checks_raw = marker.get("checks", {})
    if not isinstance(checks_raw, Mapping):
        raise ObservationError("MARKER_INVALID")
    checks: dict[str, dict[str, Any]] = {}
    for key, value in checks_raw.items():
        if not isinstance(key, str) or _DIGITS.fullmatch(key) is None:
            raise ObservationError("MARKER_INVALID")
        checks[key] = _check_marker(value)
    return {
        "version": SCHEMA_VERSION,
        "workflow_digest": marker["workflow_digest"],
        "nonce": marker["nonce"],
        "baseline": resolved_baseline,
        "baseline_pin": resolved_baseline,
        "final": resolved_final,
        "final_pin": resolved_final,
        "checks": checks,
    }


def _copy_marker(marker: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "version": SCHEMA_VERSION,
        "workflow_digest": marker["workflow_digest"],
        "nonce": marker["nonce"],
        "baseline": None if marker.get("baseline") is None else dict(marker["baseline"]),
        "baseline_pin": (
            None if marker.get("baseline_pin") is None else dict(marker["baseline_pin"])
        ),
        "final": None if marker.get("final") is None else dict(marker["final"]),
        "final_pin": None if marker.get("final_pin") is None else dict(marker["final_pin"]),
        "checks": {
            str(index): _copy_check_marker_entry(entry)
            for index, entry in (marker.get("checks") or {}).items()
        },
    }


def set_attempt_baseline_pin(marker: object, pin: object) -> dict[str, Any]:
    checked = _pin(pin)
    value = _copy_marker(validate_marker_lenient(marker))
    if value["baseline"] is not None and value["baseline"] != checked:
        raise ObservationError("EVIDENCE_CONFLICT")
    value["baseline"] = dict(checked)
    value["baseline_pin"] = dict(checked)
    return value


def set_attempt_final_pin(marker: object, pin: object) -> dict[str, Any]:
    checked = _pin(pin)
    value = _copy_marker(validate_marker_lenient(marker))
    if value["final"] is not None and value["final"] != checked:
        raise ObservationError("EVIDENCE_CONFLICT")
    value["final"] = dict(checked)
    value["final_pin"] = dict(checked)
    return value


def validate_marker_lenient(marker: object) -> dict[str, Any]:
    """Validate marker shape without re-deriving state-dir identity."""
    if not isinstance(marker, Mapping) or set(marker) - _MARKER_KEYS:
        raise ObservationError("MARKER_INVALID")
    if (
        type(marker.get("version")) is not int
        or marker.get("version") != SCHEMA_VERSION
        or not isinstance(marker.get("workflow_digest"), str)
        or _HEX64.fullmatch(marker["workflow_digest"]) is None
        or not isinstance(marker.get("nonce"), str)
        or _NONCE.fullmatch(marker["nonce"]) is None
    ):
        raise ObservationError("MARKER_INVALID")
    baseline = marker.get("baseline")
    baseline_pin = marker.get("baseline_pin")
    if baseline is not None and baseline_pin is not None and baseline != baseline_pin:
        raise ObservationError("MARKER_INVALID")
    resolved_baseline = baseline if baseline is not None else baseline_pin
    if resolved_baseline is not None:
        resolved_baseline = _pin(resolved_baseline)
    final = marker.get("final")
    final_pin = marker.get("final_pin")
    if final is not None and final_pin is not None and final != final_pin:
        raise ObservationError("MARKER_INVALID")
    resolved_final = final if final is not None else final_pin
    if resolved_final is not None:
        resolved_final = _pin(resolved_final)
    checks_raw = marker.get("checks", {})
    if not isinstance(checks_raw, Mapping):
        raise ObservationError("MARKER_INVALID")
    checks = {}
    for key, value in checks_raw.items():
        if not isinstance(key, str) or _DIGITS.fullmatch(key) is None:
            raise ObservationError("MARKER_INVALID")
        checks[key] = _check_marker(value)
    return {
        "version": SCHEMA_VERSION,
        "workflow_digest": marker["workflow_digest"],
        "nonce": marker["nonce"],
        "baseline": resolved_baseline,
        "baseline_pin": resolved_baseline,
        "final": resolved_final,
        "final_pin": resolved_final,
        "checks": checks,
    }


def _checked_attempt_context(pr_id: object, stage: object, attempt_id: object) -> None:
    try:
        checked_pr = validate_pr_identifier(pr_id)
    except (TypeError, ValueError):
        raise ObservationError("MARKER_INVALID") from None
    if checked_pr != pr_id:
        raise ObservationError("MARKER_INVALID")
    if not isinstance(stage, str) or stage not in COVERED_STAGES:
        raise ObservationError("MARKER_INVALID")
    if (
        not isinstance(attempt_id, str)
        or _ATTEMPT_ID.fullmatch(attempt_id) is None
        or "/" in attempt_id
        or "\\" in attempt_id
        or attempt_id in (".", "..")
    ):
        raise ObservationError("MARKER_INVALID")


def _validate_record_context(
    record: object, *, pr_id: str, stage: str, attempt_id: str,
) -> None:
    if not isinstance(record, Mapping):
        raise ObservationError("MARKER_INVALID")
    if (
        record.get("id") != attempt_id
        or record.get("pr_id") != pr_id
        or record.get("stage") != stage
    ):
        raise ObservationError("MARKER_INVALID")


def _read_bounded_nofollow_file(
    root_state: Path, parts: tuple[str, ...], *, limit: int,
) -> bytes | None:
    """Read a bounded regular leaf without following any path symlink."""
    if not parts or any(
        not isinstance(part, str)
        or part in ("", ".", "..")
        or "/" in part
        or "\\" in part
        or "\0" in part
        for part in parts
    ):
        raise ObservationError("PATH_UNSAFE")
    directory_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        current = os.open(root_state, directory_flags)
    except OSError:
        raise ObservationError("PATH_UNSAFE") from None
    descriptors = [current]
    try:
        for part in parts[:-1]:
            try:
                current = os.open(part, directory_flags, dir_fd=current)
            except FileNotFoundError:
                return None
            except OSError:
                raise ObservationError("PATH_UNSAFE") from None
            descriptors.append(current)
        try:
            descriptor = os.open(
                parts[-1],
                os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0),
                dir_fd=current,
            )
        except FileNotFoundError:
            return None
        except OSError:
            raise ObservationError("PATH_UNSAFE") from None
        try:
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
                raise ObservationError("EVIDENCE_INVALID")
            chunks = bytearray()
            while True:
                block = os.read(descriptor, min(65536, limit + 1 - len(chunks)))
                if not block:
                    break
                chunks.extend(block)
                if len(chunks) > limit:
                    raise ObservationError("EVIDENCE_INVALID")
            return bytes(chunks)
        except OSError:
            raise ObservationError("READ_FAILED") from None
        finally:
            try:
                os.close(descriptor)
            except OSError:
                pass
    finally:
        for descriptor in reversed(descriptors):
            try:
                os.close(descriptor)
            except OSError:
                pass


def _read_attempt_journal_record(
    state_dir: Path | str, *, pr_id: str, stage: str, attempt_id: str,
) -> dict[str, Any]:
    _checked_attempt_context(pr_id, stage, attempt_id)
    try:
        root = _validate_components(state_dir)
        raw = _read_bounded_nofollow_file(
            root, ("attempts", pr_id, attempt_id + ".json"),
            limit=MAX_JOURNAL_BYTES,
        )
    except ObservationError:
        raise ObservationError("MARKER_INVALID") from None
    if raw is None:
        raise ObservationError("MARKER_INVALID")
    try:
        journal = _decode_json(raw)
    except ObservationError:
        raise ObservationError("MARKER_INVALID") from None
    _validate_record_context(
        journal, pr_id=pr_id, stage=stage, attempt_id=attempt_id,
    )
    return journal


def _reject_marker_free_evidence(
    state_dir: Path | str, *,
    pr_id: str, attempt_id: str, artifacts_name: str | None,
) -> None:
    try:
        directory = evidence_directory(state_dir, pr_id, attempt_id, create=False)
        if directory.exists() or directory.is_symlink():
            raise ObservationError("MARKER_INVALID")
    except ObservationError:
        raise ObservationError("MARKER_INVALID") from None
    label = artifacts_name if artifacts_name is not None else pr_id
    if (
        not isinstance(label, str)
        or not label
        or label in (".", "..")
        or "/" in label
        or "\\" in label
        or "\0" in label
    ):
        raise ObservationError("MARKER_INVALID")
    try:
        root = _validate_components(state_dir)
        raw = _read_bounded_nofollow_file(
            root,
            ("artifacts", label, f"verify-{attempt_id}", "checks.json"),
            limit=MAX_MANIFEST_BYTES,
        )
    except ObservationError:
        raise ObservationError("MARKER_INVALID") from None
    if raw is None:
        return
    try:
        manifest = _decode_json(raw)
    except ObservationError:
        raise ObservationError("MARKER_INVALID") from None
    if "observation" in manifest:
        raise ObservationError("MARKER_INVALID")


def validate_admitted_marker(
    state_dir: Path | str,
    record: object,
    *,
    pr_id: str,
    stage: str,
    attempt_id: str,
    artifacts_name: str | None = None,
) -> tuple[str, dict[str, Any] | None]:
    """Validate one current covered attempt against its exact retained journal.

    Returns ``(ADMITTED, validated_state_marker)`` when both records carry the
    same immutable admission identity, or ``(LEGACY, None)`` only when the
    marker key is absent in both records and no observation evidence claims
    the attempt. Present-null, malformed, foreign, one-sided, missing or
    unreadable evidence is a fixed ``MARKER_INVALID`` refusal. Mutable pins,
    check entries and journal status may legitimately lag state and are not
    compared across records.
    """
    _checked_attempt_context(pr_id, stage, attempt_id)
    if not isinstance(record, Mapping):
        raise ObservationError("MARKER_INVALID")
    state_record = dict(record)
    _validate_record_context(
        state_record, pr_id=pr_id, stage=stage, attempt_id=attempt_id,
    )
    journal = _read_attempt_journal_record(
        state_dir, pr_id=pr_id, stage=stage, attempt_id=attempt_id,
    )
    state_has = MARKER_KEY in state_record
    journal_has = MARKER_KEY in journal
    if not state_has and not journal_has:
        _reject_marker_free_evidence(
            state_dir, pr_id=pr_id, attempt_id=attempt_id,
            artifacts_name=artifacts_name,
        )
        return LEGACY, None
    if state_has != journal_has:
        raise ObservationError("MARKER_INVALID")
    state_marker = validate_marker(
        state_record[MARKER_KEY], state_dir=state_dir, pr_id=pr_id,
        stage=stage, attempt_id=attempt_id,
    )
    journal_marker = validate_marker(
        journal[MARKER_KEY], state_dir=state_dir, pr_id=pr_id,
        stage=stage, attempt_id=attempt_id,
    )
    if (
        state_marker["version"] != journal_marker["version"]
        or state_marker["workflow_digest"] != journal_marker["workflow_digest"]
        or state_marker["nonce"] != journal_marker["nonce"]
    ):
        raise ObservationError("MARKER_INVALID")
    return ADMITTED, state_marker


def retained_journal_marker(
    state_dir: Path | str,
    *,
    pr_id: str,
    stage: str,
    attempt_id: str,
) -> dict[str, Any] | None:
    """Return the strictly validated retained journal marker, if trustworthy."""
    try:
        journal = _read_attempt_journal_record(
            state_dir, pr_id=pr_id, stage=stage, attempt_id=attempt_id,
        )
        if MARKER_KEY not in journal:
            return None
        return validate_marker(
            journal[MARKER_KEY], state_dir=state_dir, pr_id=pr_id,
            stage=stage, attempt_id=attempt_id,
        )
    except (ObservationError, TypeError, ValueError):
        return None


def set_check_entry(
    marker: object,
    index: int,
    *,
    baseline_pin: object = "__same__",
    final_pin: object = "__same__",
    launched: object = "__same__",
    launch_state: object = "__same__",
) -> dict[str, Any]:
    if type(index) is not int or index < 0 or index > 10**9:
        raise ObservationError("IDENTITY_INVALID")
    value = _copy_marker(validate_marker_lenient(marker))
    key = str(index)
    entry = value["checks"].setdefault(key, _check_marker({}))
    if baseline_pin != "__same__":
        checked = _pin(baseline_pin)
        if entry["baseline"] is not None and entry["baseline"] != checked:
            raise ObservationError("EVIDENCE_CONFLICT")
        entry["baseline"] = dict(checked)
        entry["baseline_pin"] = dict(checked)
    if final_pin != "__same__":
        checked = _pin(final_pin)
        if entry["final"] is not None and entry["final"] != checked:
            raise ObservationError("EVIDENCE_CONFLICT")
        entry["final"] = dict(checked)
        entry["final_pin"] = dict(checked)
    _advance_launch_state(entry, launch_state, launched, "MARKER_INVALID")
    value["checks"][key] = _copy_check_marker_entry(entry)
    return value


def _validate_components(state_dir: Path | str) -> Path:
    raw = os.fspath(state_dir)
    if not isinstance(raw, str) or not raw or "\0" in raw:
        raise ObservationError("PATH_UNSAFE")
    path = Path(os.path.abspath(raw))
    try:
        info = os.lstat(path)
    except OSError:
        raise ObservationError("PATH_UNSAFE") from None
    if (
        stat.S_ISLNK(info.st_mode)
        or not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
    ):
        raise ObservationError("PATH_UNSAFE")
    if os.path.realpath(path) != str(path):
        raise ObservationError("PATH_UNSAFE")
    return path


def _fsync_directory_path(path: Path) -> None:
    try:
        descriptor = os.open(
            path,
            os.O_RDONLY
            | getattr(os, "O_DIRECTORY", 0)
            | getattr(os, "O_NOFOLLOW", 0),
        )
    except OSError:
        raise ObservationError("PUBLICATION_FAILED") from None
    try:
        info = os.fstat(descriptor)
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.getuid()
        ):
            raise ObservationError("PATH_UNSAFE")
        os.fsync(descriptor)
    except ObservationError:
        raise
    except OSError:
        raise ObservationError("PUBLICATION_FAILED") from None
    finally:
        try:
            os.close(descriptor)
        except OSError:
            pass


def _private_directory(path: Path, *, create: bool) -> Path:
    if not path.is_absolute() or any(part in ("", ".", "..") for part in path.parts[1:]):
        raise ObservationError("PATH_UNSAFE")
    created = False
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        if not create:
            raise
        try:
            os.mkdir(path, 0o700)
            created = True
            os.chmod(path, 0o700)
            info = os.lstat(path)
        except OSError:
            raise ObservationError("PATH_UNSAFE") from None
    except OSError:
        raise ObservationError("PATH_UNSAFE") from None
    if (
        stat.S_ISLNK(info.st_mode)
        or not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) != 0o700
    ):
        raise ObservationError("PATH_UNSAFE")
    if created:
        _fsync_directory_path(path.parent)
    return path


def evidence_directory(
    state_dir: Path | str,
    pr_id: str,
    attempt_id: str,
    *,
    create: bool = False,
) -> Path:
    root_state = _validate_components(state_dir)
    try:
        pr = validate_pr_identifier(pr_id)
    except (TypeError, ValueError):
        raise ObservationError("IDENTITY_INVALID") from None
    if (
        not isinstance(attempt_id, str)
        or _ATTEMPT_ID.fullmatch(attempt_id) is None
        or "/" in attempt_id
        or "\\" in attempt_id
        or attempt_id in (".", "..")
    ):
        raise ObservationError("IDENTITY_INVALID")
    root = root_state / ROOT_NAME
    if not root.exists() and not root.is_symlink() and not create:
        return root / pr / attempt_id
    _private_directory(root, create=create)
    pr_dir = root / pr
    if not pr_dir.exists() and not pr_dir.is_symlink() and not create:
        return pr_dir / attempt_id
    _private_directory(pr_dir, create=create)
    attempt_dir = pr_dir / attempt_id
    if not attempt_dir.exists() and not attempt_dir.is_symlink() and not create:
        return attempt_dir
    return _private_directory(attempt_dir, create=create)


def _state_evidence_dir(state_dir: Path | str, identity: Mapping[str, Any], *, create: bool) -> Path:
    return evidence_directory(
        state_dir,
        identity["pr_id"],
        identity["attempt_id"],
        create=create,
    )


def _validate_filename(name: str) -> str:
    if not isinstance(name, str) or "/" in name or "\\" in name:
        raise ObservationError("PATH_UNSAFE")
    filename = name if name.endswith(".json") else name + ".json"
    if _FILENAME.fullmatch(filename) is None:
        raise ObservationError("PATH_UNSAFE")
    return filename


def _validate_slot(filename: str, identity: Mapping[str, Any]) -> None:
    checked = _validate_filename(filename)
    index = identity["check_index"]
    if checked.startswith("attempt-"):
        if index is not None:
            raise ObservationError("IDENTITY_INVALID")
        return
    match = re.match(r"^check-([0-9]{1,12})-", checked)
    if match is None or index is None or int(match.group(1)) != index:
        raise ObservationError("IDENTITY_INVALID")


def _open_directory_nofollow(path: Path) -> int:
    try:
        descriptor = os.open(
            path,
            os.O_RDONLY
            | getattr(os, "O_DIRECTORY", 0)
            | getattr(os, "O_NOFOLLOW", 0),
        )
    except OSError:
        raise ObservationError("PATH_UNSAFE") from None
    try:
        info = os.fstat(descriptor)
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o700
        ):
            raise ObservationError("PATH_UNSAFE")
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


def _read_private_file(
    state_dir: Path | str,
    identity: Mapping[str, Any],
    filename: str,
    *,
    limit: int,
) -> bytes | None:
    checked_name = _validate_filename(filename)
    _validate_slot(checked_name, identity)
    directory = _state_evidence_dir(state_dir, identity, create=False)
    if not directory.exists() and not directory.is_symlink():
        return None
    # Validate every component before opening the leaf.
    _validate_components(state_dir)
    root = Path(os.path.abspath(os.fspath(state_dir))) / ROOT_NAME
    _private_directory(root, create=False)
    _private_directory(root / identity["pr_id"], create=False)
    _private_directory(directory, create=False)
    descriptor = _open_directory_nofollow(directory)
    try:
        try:
            leaf = os.open(
                checked_name,
                os.O_RDONLY
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_NONBLOCK", 0),
                dir_fd=descriptor,
            )
        except FileNotFoundError:
            return None
        except OSError:
            raise ObservationError("EVIDENCE_INVALID") from None
        try:
            info = os.fstat(leaf)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) != 0o600
                or info.st_size > limit
            ):
                raise ObservationError("EVIDENCE_INVALID")
            chunks = bytearray()
            while True:
                block = os.read(leaf, min(65536, limit + 1 - len(chunks)))
                if not block:
                    break
                chunks.extend(block)
                if len(chunks) > limit:
                    raise ObservationError("EVIDENCE_INVALID")
            return bytes(chunks)
        except OSError:
            raise ObservationError("READ_FAILED") from None
        finally:
            os.close(leaf)
    finally:
        os.close(descriptor)


def _unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ObservationError("EVIDENCE_INVALID")
        result[key] = value
    return result


def _reject_constant(_value: str) -> None:
    raise ObservationError("EVIDENCE_INVALID")


def _decode_json(raw: bytes) -> dict[str, Any]:
    try:
        text = raw.decode("utf-8")
        value = json.loads(
            text,
            object_pairs_hook=_unique_pairs,
            parse_constant=_reject_constant,
        )
    except ObservationError:
        raise
    except (UnicodeError, ValueError, RecursionError):
        raise ObservationError("EVIDENCE_INVALID") from None
    if not isinstance(value, dict):
        raise ObservationError("EVIDENCE_INVALID")
    return value


def _json_bytes(value: object) -> bytes:
    try:
        return (
            json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n"
        ).encode("utf-8")
    except (TypeError, ValueError, OverflowError, RecursionError):
        raise ObservationError("EVIDENCE_INVALID") from None


def _validate_published_leaf(
    descriptor: int, filename: str, payload: bytes, limit: int,
) -> None:
    try:
        leaf = os.open(
            filename,
            os.O_RDONLY
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0),
            dir_fd=descriptor,
        )
    except OSError:
        raise ObservationError("PUBLICATION_FAILED") from None
    try:
        try:
            info = os.fstat(leaf)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) != 0o600
                or info.st_size != len(payload)
                or info.st_size > limit
            ):
                raise ObservationError("PUBLICATION_FAILED")
            chunks = bytearray()
            while True:
                block = os.read(leaf, min(65536, limit + 1 - len(chunks)))
                if not block:
                    break
                chunks.extend(block)
                if len(chunks) > limit:
                    raise ObservationError("PUBLICATION_FAILED")
            if bytes(chunks) != payload:
                raise ObservationError("PUBLICATION_FAILED")
        except ObservationError:
            raise
        except OSError:
            raise ObservationError("PUBLICATION_FAILED") from None
    finally:
        try:
            os.close(leaf)
        except OSError:
            pass


def _write_once_scoped(
    state_dir: Path | str,
    identity: Mapping[str, Any],
    filename: str,
    payload: bytes,
    *,
    limit: int,
    allow_existing_identical: bool = True,
) -> dict[str, Any]:
    if len(payload) > limit:
        raise ObservationError("SNAPSHOT_TOO_LARGE")
    checked = _validate_filename(filename)
    checked_identity = _identity(identity)
    _validate_slot(checked, checked_identity)
    try:
        existing_raw = _read_private_file(
            state_dir, checked_identity, checked, limit=limit,
        )
    except ObservationError:
        raise ObservationError("EVIDENCE_CONFLICT") from None
    if existing_raw is not None:
        if not (allow_existing_identical and existing_raw == payload):
            raise ObservationError("EVIDENCE_CONFLICT")
        directory = _state_evidence_dir(state_dir, checked_identity, create=False)
        descriptor = _open_directory_nofollow(directory)
        try:
            _validate_published_leaf(descriptor, checked, payload, limit)
            try:
                os.fsync(descriptor)
            except OSError:
                raise ObservationError("PUBLICATION_FAILED") from None
        finally:
            try:
                os.close(descriptor)
            except OSError:
                pass
        return fingerprint(payload)
    directory = _state_evidence_dir(state_dir, checked_identity, create=True)
    descriptor = _open_directory_nofollow(directory)
    temporary = f".{checked}.{uuid.uuid4().hex}.tmp"
    created = False
    removed = False
    try:
        try:
            fd = os.open(
                temporary,
                os.O_WRONLY
                | os.O_CREAT
                | os.O_EXCL
                | getattr(os, "O_NOFOLLOW", 0),
                0o600,
                dir_fd=descriptor,
            )
            created = True
            try:
                os.fchmod(fd, 0o600)
                offset = 0
                while offset < len(payload):
                    written = os.write(fd, payload[offset:])
                    if written <= 0:
                        raise OSError("short write")
                    offset += written
                os.fsync(fd)
            finally:
                os.close(fd)
            try:
                os.link(temporary, checked, src_dir_fd=descriptor, dst_dir_fd=descriptor)
            except FileExistsError:
                if not allow_existing_identical:
                    raise ObservationError("EVIDENCE_CONFLICT") from None
                try:
                    existing = _read_private_file(
                        state_dir, checked_identity, checked, limit=limit,
                    )
                except ObservationError:
                    raise ObservationError("EVIDENCE_CONFLICT") from None
                if existing != payload:
                    raise ObservationError("EVIDENCE_CONFLICT") from None
            except OSError:
                raise ObservationError("PUBLICATION_FAILED") from None
            try:
                os.unlink(temporary, dir_fd=descriptor)
                removed = True
            except OSError:
                raise ObservationError("PUBLICATION_FAILED") from None
            _validate_published_leaf(descriptor, checked, payload, limit)
            try:
                os.fsync(descriptor)
            except OSError:
                raise ObservationError("PUBLICATION_FAILED") from None
        except ObservationError:
            raise
        except OSError:
            raise ObservationError("PUBLICATION_FAILED") from None
    finally:
        if created and not removed:
            try:
                os.unlink(temporary, dir_fd=descriptor)
            except OSError:
                pass
        try:
            os.close(descriptor)
        except OSError:
            pass
    return fingerprint(payload)


def _validate_identity_envelope(value: Mapping[str, Any], expected: Mapping[str, Any]) -> None:
    if (
        type(value.get("version")) is not int
        or value.get("version") != SCHEMA_VERSION
        or value.get("visibility") != VISIBILITY
        or value.get("workflow_digest") != expected["workflow_digest"]
        or value.get("nonce") != expected["nonce"]
        or value.get("pr_id") != expected["pr_id"]
        or value.get("stage") != expected["stage"]
        or value.get("attempt_id") != expected["attempt_id"]
        or type(value.get("check_index")) is not type(expected["check_index"])
        or value.get("check_index") != expected["check_index"]
    ):
        raise ObservationError("EVIDENCE_INVALID")


def _validate_snapshot_envelope(
    value: object, expected_identity: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != _SNAPSHOT_KEYS:
        raise ObservationError("EVIDENCE_INVALID")
    expected = _identity(expected_identity) if expected_identity is not None else None
    if expected is not None:
        _validate_identity_envelope(value, expected)
    else:
        _identity(value)
    if value.get("phase") not in SNAPSHOT_PHASES:
        raise ObservationError("EVIDENCE_INVALID")
    linux = value.get("linux")
    podman = value.get("podman")
    try:
        resource_audit._validate_observation(linux)
        podman_audit._validate_podman_observation(podman)
    except (ValueError, TypeError):
        raise ObservationError("SNAPSHOT_INVALID") from None
    return value


def _validate_incomplete_envelope(
    value: object, expected_identity: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != _INCOMPLETE_KEYS:
        raise ObservationError("EVIDENCE_INVALID")
    expected = _identity(expected_identity) if expected_identity is not None else None
    if expected is not None:
        _validate_identity_envelope(value, expected)
    else:
        _identity(value)
    if value.get("phase") != PHASE_INCOMPLETE:
        raise ObservationError("EVIDENCE_INVALID")
    reason = value.get("reason_code")
    if not isinstance(reason, str) or reason not in REASON_CODES:
        raise ObservationError("EVIDENCE_INVALID")
    return value


def _snapshot_name(index: int | None, suffix: str) -> str:
    prefix = "attempt" if index is None else f"check-{index}"
    return f"{prefix}-{suffix}.json"


def attempt_name(suffix: str, check_index: int | None = None) -> str:
    """Return the canonical evidence filename for one attempt/check slot."""
    if check_index is not None and (
        type(check_index) is not int or check_index < 0 or check_index > 10**9
    ):
        raise ObservationError("IDENTITY_INVALID")
    if suffix not in {"baseline", "final", "recovery-final", "comparison"}:
        raise ObservationError("PATH_UNSAFE")
    return _snapshot_name(check_index, suffix)


def _incomplete_name(filename: str) -> str:
    validated = _validate_filename(filename)
    if validated.endswith("-incomplete.json"):
        return validated
    return validated[:-5] + "-incomplete.json"


def _phase_for_filename(filename: str) -> str:
    if filename.endswith("-baseline.json"):
        return PHASE_BASELINE
    if filename.endswith("-final.json") and not filename.endswith("-recovery-final.json"):
        return PHASE_FINAL
    if filename.endswith("-recovery-final.json"):
        return PHASE_RECOVERY_FINAL
    if filename.endswith("-comparison.json"):
        return PHASE_COMPARISON
    raise ObservationError("PATH_UNSAFE")


def build_snapshot_envelope(
    identity: object,
    phase: str,
    linux: object,
    podman: object,
) -> dict[str, Any]:
    checked = _identity(identity)
    if phase not in SNAPSHOT_PHASES:
        raise ObservationError("EVIDENCE_INVALID")
    try:
        resource_audit._validate_observation(linux)
        podman_audit._validate_podman_observation(podman)
    except (ValueError, TypeError):
        raise ObservationError("SNAPSHOT_INVALID") from None
    envelope = {
        "version": SCHEMA_VERSION,
        "visibility": VISIBILITY,
        **checked,
        "phase": phase,
        "linux": linux,
        "podman": podman,
    }
    _validate_snapshot_envelope(envelope, checked)
    return envelope


def collect_snapshot_observations(targets: Sequence[Mapping[str, str]]) -> tuple[dict, dict]:
    """Collect Linux first and derive Podman from that exact observation."""
    try:
        linux = collect_linux_processes(targets)
        resource_audit._validate_observation(linux)
        podman = collect_podman_observation(linux)
        podman_audit._validate_podman_observation(podman)
    except ObservationError:
        raise
    except Exception:
        raise ObservationError("BASELINE_COLLECTION_FAILED") from None
    return linux, podman


def write_incomplete(
    state_dir: Path | str,
    identity: object,
    filename: str,
    reason_code: str,
    *,
    create: bool = True,
) -> Path | None:
    checked = _identity(identity)
    code = _fixed_code(reason_code)
    target_name = _incomplete_name(filename)
    directory = _state_evidence_dir(state_dir, checked, create=create)
    if not directory.exists() and not directory.is_symlink():
        if not create:
            return None
        _state_evidence_dir(state_dir, checked, create=True)
    envelope = {
        "version": SCHEMA_VERSION,
        "visibility": VISIBILITY,
        **checked,
        "phase": PHASE_INCOMPLETE,
        "reason_code": code,
    }
    payload = _json_bytes(envelope)
    if len(payload) > MAX_INCOMPLETE_BYTES:
        raise ObservationError("EVIDENCE_INVALID")
    try:
        _write_once_scoped(
            state_dir, checked, target_name, payload,
            limit=MAX_INCOMPLETE_BYTES, allow_existing_identical=True,
        )
    except ObservationError:
        # An earlier fixed incomplete record is authoritative; never replace it.
        existing = _read_incomplete(state_dir, checked, target_name)
        if existing is not None:
            return directory / target_name
        return None
    return directory / target_name


def _read_incomplete(
    state_dir: Path | str,
    identity: Mapping[str, Any],
    filename: str,
    *,
    create_missing_parent: bool = False,
) -> dict[str, Any] | None:
    target_name = _incomplete_name(filename)
    try:
        raw = _read_private_file(
            state_dir, identity, target_name, limit=MAX_INCOMPLETE_BYTES,
        )
    except ObservationError:
        return None
    if raw is None:
        return None
    try:
        value = _decode_json(raw)
        _validate_incomplete_envelope(value, identity)
    except ObservationError:
        return None
    return value


def read_incomplete(
    state_dir: Path | str, identity: object, filename: str,
) -> dict[str, Any] | None:
    checked = _identity(identity)
    return _read_incomplete(state_dir, checked, filename)


def write_snapshot(
    state_dir: Path | str,
    identity: object,
    filename: str,
    envelope: object,
) -> dict[str, Any]:
    checked = _identity(identity)
    checked_name = _validate_filename(filename)
    expected_phase = _phase_for_filename(checked_name)
    try:
        validated = _validate_snapshot_envelope(envelope, checked)
    except ObservationError:
        raise
    if validated["phase"] != expected_phase:
        raise ObservationError("EVIDENCE_INVALID")
    payload = _json_bytes(validated)
    if len(payload) > MAX_SNAPSHOT_BYTES:
        write_incomplete(
            state_dir, checked, checked_name, "SNAPSHOT_TOO_LARGE",
        )
        raise ObservationError("SNAPSHOT_TOO_LARGE")
    try:
        return _write_once_scoped(
            state_dir, checked, checked_name, payload,
            limit=MAX_SNAPSHOT_BYTES, allow_existing_identical=True,
        )
    except ObservationError as exc:
        if exc.code == "EVIDENCE_CONFLICT":
            raise
        if exc.code == "PUBLICATION_FAILED":
            persistence = {
                PHASE_BASELINE: "BASELINE_PERSIST_FAILED",
                PHASE_FINAL: "FINAL_PERSIST_FAILED",
                PHASE_RECOVERY_FINAL: "RECOVERY_FINAL_PERSIST_FAILED",
            }.get(expected_phase, "SNAPSHOT_INVALID")
            try:
                write_incomplete(state_dir, checked, checked_name, persistence)
            except Exception:
                pass
            raise ObservationError("PUBLICATION_FAILED") from None
        try:
            write_incomplete(state_dir, checked, checked_name, "SNAPSHOT_INVALID")
        except Exception:
            pass
        raise ObservationError("SNAPSHOT_INVALID") from None


def capture_and_write_snapshot(
    state_dir: Path | str,
    identity: object,
    filename: str,
    phase: str,
    targets: object,
    *,
    linux_collector: Any = None,
    podman_collector: Any = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Collect, validate and durably publish one bounded snapshot.

    Returns ``(pin, envelope)``.  On an ordinary collection or publication
    failure an explicit incomplete record is written before raising.
    """
    checked = _identity(identity)
    checked_name = _validate_filename(filename)
    linux_fn = linux_collector or collect_linux_processes
    podman_fn = podman_collector or collect_podman_observation
    try:
        linux = linux_fn(targets)
        resource_audit._validate_observation(linux)
        podman = podman_fn(linux)
        podman_audit._validate_podman_observation(podman)
    except ObservationError:
        raise
    except Exception:
        failure = (
            "BASELINE_COLLECTION_FAILED"
            if phase == PHASE_BASELINE
            else "RECOVERY_FINAL_COLLECTION_FAILED"
            if phase == PHASE_RECOVERY_FINAL
            else "FINAL_COLLECTION_FAILED"
        )
        try:
            write_incomplete(state_dir, checked, checked_name, failure)
        except Exception:
            pass
        raise ObservationError(failure) from None
    try:
        envelope = build_snapshot_envelope(checked, phase, linux, podman)
    except ObservationError:
        try:
            write_incomplete(state_dir, checked, checked_name, "SNAPSHOT_INVALID")
        except Exception:
            pass
        raise
    try:
        pin = write_snapshot(state_dir, checked, checked_name, envelope)
    except ObservationError as exc:
        if exc.code == "SNAPSHOT_TOO_LARGE":
            raise
        try:
            write_incomplete(state_dir, checked, checked_name, "SNAPSHOT_INVALID")
        except Exception:
            pass
        raise
    return pin, envelope


def read_snapshot(
    state_dir: Path | str,
    identity: object,
    filename: str,
    *,
    expected_phases: Collection[str] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    checked = _identity(identity)
    checked_name = _validate_filename(filename)
    try:
        raw = _read_private_file(
            state_dir, checked, checked_name, limit=MAX_SNAPSHOT_BYTES,
        )
    except ObservationError:
        raise
    if raw is None:
        return None
    value = _decode_json(raw)
    _validate_snapshot_envelope(value, checked)
    allowed = SNAPSHOT_PHASES if expected_phases is None else frozenset(expected_phases)
    if value["phase"] not in allowed:
        raise ObservationError("EVIDENCE_INVALID")
    if value["phase"] != _phase_for_filename(checked_name):
        raise ObservationError("EVIDENCE_INVALID")
    return value, fingerprint(raw)


def _validate_comparison_links(
    baseline: Mapping[str, Any],
    final: Mapping[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    if baseline.get("linux", {}).get("targets") != final.get("linux", {}).get("targets"):
        raise ObservationError("TARGET_SET_CHANGED")
    try:
        linux_comparison = compare_process_observations(
            baseline["linux"], final["linux"],
        )
    except Exception:
        raise ObservationError("LINUX_COMPARISON_REJECTED") from None
    try:
        podman_comparison = compare_podman_observations(
            baseline["podman"], final["podman"],
        )
    except Exception:
        raise ObservationError("PODMAN_COMPARISON_REJECTED") from None
    return linux_comparison, podman_comparison


def _validate_comparison_envelope(
    value: object,
    identity: Mapping[str, Any],
    baseline: Mapping[str, Any],
    baseline_pin: Mapping[str, Any],
    final: Mapping[str, Any],
    final_pin: Mapping[str, Any],
) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != _COMPARISON_KEYS:
        raise ObservationError("COMPARISON_INVALID")
    _validate_identity_envelope(value, identity)
    if value.get("phase") != PHASE_COMPARISON:
        raise ObservationError("COMPARISON_INVALID")
    if value.get("baseline_pin") != baseline_pin or value.get("final_pin") != final_pin:
        raise ObservationError("COMPARISON_PIN_MISMATCH")
    linux_comparison, podman_comparison = _validate_comparison_links(baseline, final)
    if (
        value.get("linux_comparison") != linux_comparison
        or value.get("podman_comparison") != podman_comparison
    ):
        raise ObservationError("COMPARISON_INVALID")
    return value


def read_comparison(
    state_dir: Path | str,
    identity: object,
    filename: str,
    baseline: Mapping[str, Any] | None,
    baseline_pin: Mapping[str, Any] | None,
    final: Mapping[str, Any] | None,
    final_pin: Mapping[str, Any] | None,
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    checked = _identity(identity)
    checked_name = _validate_filename(filename)
    try:
        raw = _read_private_file(
            state_dir, checked, checked_name, limit=MAX_COMPARISON_BYTES,
        )
    except ObservationError:
        raise
    if raw is None:
        return None
    if baseline is None or final is None or baseline_pin is None or final_pin is None:
        raise ObservationError("COMPARISON_INVALID")
    value = _decode_json(raw)
    _validate_comparison_envelope(
        value, checked, baseline, _pin(baseline_pin), final, _pin(final_pin),
    )
    return value, fingerprint(raw)


def publish_comparison(
    state_dir: Path | str,
    identity: object,
    filename: str,
    baseline_name: str,
    final_name: str,
    *,
    baseline_pin: Mapping[str, Any] | None,
    final_pin: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute and write one comparison from validated saved snapshots."""
    checked = _identity(identity)
    comparison_name = _validate_filename(filename)
    if _phase_for_filename(comparison_name) != PHASE_COMPARISON:
        raise ObservationError("PATH_UNSAFE")
    baseline_result = None
    try:
        baseline_result = read_snapshot(
            state_dir, checked, baseline_name,
            expected_phases={PHASE_BASELINE},
        )
    except ObservationError as exc:
        write_incomplete(state_dir, checked, comparison_name, "BASELINE_INVALID")
        raise ObservationError("BASELINE_INVALID") from exc
    if baseline_result is None:
        write_incomplete(state_dir, checked, comparison_name, "BASELINE_MISSING")
        raise ObservationError("BASELINE_MISSING")
    baseline_value, actual_baseline_pin = baseline_result
    if baseline_pin is None:
        write_incomplete(state_dir, checked, comparison_name, "BASELINE_PIN_MISSING")
        raise ObservationError("BASELINE_PIN_MISSING")
    try:
        expected_baseline = _pin(baseline_pin)
    except ObservationError:
        write_incomplete(state_dir, checked, comparison_name, "BASELINE_PIN_INVALID")
        raise ObservationError("BASELINE_PIN_INVALID") from None
    if expected_baseline != actual_baseline_pin:
        write_incomplete(state_dir, checked, comparison_name, "BASELINE_PIN_INVALID")
        raise ObservationError("BASELINE_PIN_INVALID")
    final_result = None
    try:
        final_result = read_snapshot(
            state_dir, checked, final_name, expected_phases=FINAL_PHASES,
        )
    except ObservationError as exc:
        write_incomplete(state_dir, checked, comparison_name, "FINAL_INVALID")
        raise ObservationError("FINAL_INVALID") from exc
    if final_result is None:
        write_incomplete(state_dir, checked, comparison_name, "FINAL_MISSING")
        raise ObservationError("FINAL_MISSING")
    final_value, actual_final_pin = final_result
    if final_pin is not None:
        try:
            expected_final = _pin(final_pin)
        except ObservationError:
            write_incomplete(state_dir, checked, comparison_name, "FINAL_PIN_INVALID")
            raise ObservationError("FINAL_PIN_INVALID") from None
        if expected_final != actual_final_pin:
            write_incomplete(state_dir, checked, comparison_name, "FINAL_PIN_INVALID")
            raise ObservationError("FINAL_PIN_INVALID")
    try:
        linux_comparison, podman_comparison = _validate_comparison_links(
            baseline_value, final_value,
        )
    except ObservationError as exc:
        write_incomplete(state_dir, checked, comparison_name, exc.code)
        raise
    envelope = {
        "version": SCHEMA_VERSION,
        "visibility": VISIBILITY,
        **checked,
        "phase": PHASE_COMPARISON,
        "baseline_pin": actual_baseline_pin,
        "final_pin": actual_final_pin,
        "linux_comparison": linux_comparison,
        "podman_comparison": podman_comparison,
    }
    _validate_comparison_envelope(
        envelope, checked, baseline_value, actual_baseline_pin,
        final_value, actual_final_pin,
    )
    payload = _json_bytes(envelope)
    if len(payload) > MAX_COMPARISON_BYTES:
        write_incomplete(state_dir, checked, comparison_name, "COMPARISON_TOO_LARGE")
        raise ObservationError("COMPARISON_TOO_LARGE")
    try:
        return _write_once_scoped(
            state_dir, checked, comparison_name, payload,
            limit=MAX_COMPARISON_BYTES, allow_existing_identical=True,
        )
    except ObservationError as exc:
        if exc.code == "EVIDENCE_CONFLICT":
            # A different comparison at the same slot is never replaced.
            write_incomplete(state_dir, checked, comparison_name, "EVIDENCE_CONFLICT")
            raise
        write_incomplete(state_dir, checked, comparison_name, "COMPARISON_PERSIST_FAILED")
        raise ObservationError("COMPARISON_PERSIST_FAILED") from None


def manifest_observation_identity(
    state_dir: Path | str,
    marker: object,
    *,
    pr_id: str,
    stage: str,
    attempt_id: str,
) -> dict[str, Any]:
    validated = validate_marker(
        marker, state_dir=state_dir, pr_id=pr_id, stage=stage, attempt_id=attempt_id,
    )
    return {
        "version": SCHEMA_VERSION,
        "workflow_digest": validated["workflow_digest"],
        "nonce": validated["nonce"],
        "pr_id": pr_id,
        "stage": stage,
        "attempt_id": attempt_id,
        "checks": {},
    }


def derive_state_dir_from_manifest(
    manifest_path: Path,
    observation: object,
) -> tuple[Path, dict[str, Any]]:
    """Validate manifest observation identity and derive its state directory."""
    checked = _validate_manifest_observation(observation)
    path = Path(os.path.abspath(os.fspath(manifest_path)))
    try:
        if os.path.realpath(path) != str(path):
            raise ObservationError("PATH_UNSAFE")
    except OSError:
        raise ObservationError("PATH_UNSAFE") from None
    attempt_dir = path.parent
    artifact_dir = attempt_dir.parent
    artifacts_root = artifact_dir.parent
    state_dir = artifacts_root.parent
    if (
        path.name != "checks.json"
        or attempt_dir.name != f"verify-{checked['attempt_id']}"
        or artifacts_root.name != "artifacts"
    ):
        raise ObservationError("PATH_UNSAFE")
    try:
        _validate_components(state_dir)
    except ObservationError:
        raise
    if workflow_digest(state_dir) != checked["workflow_digest"]:
        raise ObservationError("IDENTITY_INVALID")
    return state_dir, checked


def _validate_manifest_observation(value: object) -> dict[str, Any]:
    if not isinstance(value, Mapping) or set(value) - _MANIFEST_OBSERVATION_KEYS:
        raise ObservationError("IDENTITY_INVALID")
    if (
        type(value.get("version")) is not int
        or value.get("version") != SCHEMA_VERSION
        or not isinstance(value.get("workflow_digest"), str)
        or _HEX64.fullmatch(value["workflow_digest"]) is None
        or not isinstance(value.get("nonce"), str)
        or _NONCE.fullmatch(value["nonce"]) is None
        or value.get("stage") != "VERIFY"
    ):
        raise ObservationError("IDENTITY_INVALID")
    try:
        pr_id = validate_pr_identifier(value.get("pr_id"))
    except (TypeError, ValueError):
        raise ObservationError("IDENTITY_INVALID") from None
    attempt_id = value.get("attempt_id")
    if (
        not isinstance(attempt_id, str)
        or _ATTEMPT_ID.fullmatch(attempt_id) is None
        or "/" in attempt_id
    ):
        raise ObservationError("IDENTITY_INVALID")
    checks_raw = value.get("checks", {})
    if not isinstance(checks_raw, Mapping):
        raise ObservationError("IDENTITY_INVALID")
    checks: dict[str, dict[str, Any]] = {}
    for key, entry in checks_raw.items():
        if not isinstance(key, str) or _DIGITS.fullmatch(key) is None:
            raise ObservationError("IDENTITY_INVALID")
        if not isinstance(entry, Mapping) or set(entry) - _MANIFEST_CHECK_KEYS:
            raise ObservationError("IDENTITY_INVALID")
        launched, launch_state = _launch_fields(entry, "IDENTITY_INVALID")
        baseline = entry.get("baseline")
        final = entry.get("final")
        checks[key] = {
            "baseline": None if baseline is None else _pin(baseline),
            "final": None if final is None else _pin(final),
            "launched": launched,
            "launch_state": launch_state,
        }
    return {
        "version": SCHEMA_VERSION,
        "workflow_digest": value["workflow_digest"],
        "nonce": value["nonce"],
        "pr_id": pr_id,
        "stage": "VERIFY",
        "attempt_id": attempt_id,
        "checks": checks,
    }


def validate_manifest_observation(
    manifest_path: Path, observation: object,
) -> tuple[Path, dict[str, Any]]:
    return derive_state_dir_from_manifest(manifest_path, observation)


def _bind_manifest_observation(
    manifest_path: Path | str,
    manifest: Mapping[str, Any],
    *,
    expected_identity: object | None = None,
) -> tuple[Path, dict[str, Any]] | None:
    """Validate a manifest observation and bind it to manifest identity.

    Returns ``None`` when the manifest carries no observation and no admitted
    identity was supplied.  An observation-bearing manifest must match its
    top-level PR/attempt and, when supplied, the five immutable fields of the
    admitted identity.  Mutable per-check entries are never compared here.
    """
    if not isinstance(manifest, Mapping):
        raise ObservationError("IDENTITY_INVALID")
    if expected_identity is not None:
        try:
            expected = _identity(expected_identity)
        except ObservationError:
            raise
    else:
        expected = None
    if "observation" not in manifest:
        if expected is not None:
            raise ObservationError("IDENTITY_INVALID")
        return None
    observation = manifest.get("observation")
    if observation is None:
        raise ObservationError("IDENTITY_INVALID")
    state_dir, checked = validate_manifest_observation(
        Path(manifest_path), observation,
    )
    top_pr = manifest.get("pr_id")
    top_attempt = manifest.get("attempt_id")
    if (
        not isinstance(top_pr, str)
        or not isinstance(top_attempt, str)
        or checked["pr_id"] != top_pr
        or checked["attempt_id"] != top_attempt
    ):
        raise ObservationError("IDENTITY_INVALID")
    if expected is not None:
        for field in (
            "workflow_digest", "nonce", "pr_id", "stage", "attempt_id",
        ):
            if checked[field] != expected[field]:
                raise ObservationError("IDENTITY_INVALID")
    return state_dir, checked


def update_manifest_observation_check(
    manifest_path: Path,
    observation: object,
    manifest: dict[str, Any],
    *,
    index: int,
    baseline_pin: object = "__same__",
    final_pin: object = "__same__",
    launched: object = "__same__",
    launch_state: object = "__same__",
) -> dict[str, Any]:
    state_dir, checked = derive_state_dir_from_manifest(manifest_path, observation)
    if type(index) is not int or index < 0 or index > 10**9:
        raise ObservationError("IDENTITY_INVALID")
    key = str(index)
    entry = dict(checked["checks"].get(key, {
        "baseline": None, "final": None, "launched": False, "launch_state": None,
    }))
    entry.setdefault("launch_state", None)
    if baseline_pin != "__same__":
        checked_pin = _pin(baseline_pin)
        if entry.get("baseline") is not None and entry["baseline"] != checked_pin:
            raise ObservationError("EVIDENCE_CONFLICT")
        entry["baseline"] = dict(checked_pin)
    if final_pin != "__same__":
        checked_pin = _pin(final_pin)
        if entry.get("final") is not None and entry["final"] != checked_pin:
            raise ObservationError("EVIDENCE_CONFLICT")
        entry["final"] = dict(checked_pin)
    _advance_launch_state(entry, launch_state, launched, "IDENTITY_INVALID")
    serialized = {
        "baseline": None if entry.get("baseline") is None else dict(entry["baseline"]),
        "final": None if entry.get("final") is None else dict(entry["final"]),
        "launched": bool(entry.get("launched", False)),
    }
    if entry.get("launch_state") is not None:
        serialized["launch_state"] = entry["launch_state"]
    updated = {
        "version": SCHEMA_VERSION,
        "workflow_digest": checked["workflow_digest"],
        "nonce": checked["nonce"],
        "pr_id": checked["pr_id"],
        "stage": "VERIFY",
        "attempt_id": checked["attempt_id"],
        "checks": {**checked["checks"], key: serialized},
    }
    manifest["observation"] = updated
    return updated


def check_identity(identity: object, index: int) -> dict[str, Any]:
    checked = _identity(identity)
    if type(index) is not int or index < 0 or index > 10**9:
        raise ObservationError("IDENTITY_INVALID")
    checked["check_index"] = index
    return checked


def marker_check_entry(marker: object, index: int) -> dict[str, Any] | None:
    value = validate_marker_lenient(marker)
    return dict(value["checks"].get(str(index)) or {}) or None


# Read-only convenience aliases kept small for callers/tests.
def attempt_baseline_path(state_dir: Path | str, pr_id: str, attempt_id: str) -> Path:
    return evidence_directory(state_dir, pr_id, attempt_id) / "attempt-baseline.json"


def attempt_final_path(state_dir: Path | str, pr_id: str, attempt_id: str) -> Path:
    return evidence_directory(state_dir, pr_id, attempt_id) / "attempt-final.json"


def attempt_recovery_final_path(state_dir: Path | str, pr_id: str, attempt_id: str) -> Path:
    return evidence_directory(state_dir, pr_id, attempt_id) / "attempt-recovery-final.json"


def attempt_comparison_path(state_dir: Path | str, pr_id: str, attempt_id: str) -> Path:
    return evidence_directory(state_dir, pr_id, attempt_id) / "attempt-comparison.json"

def expected_target_records(targets: Sequence[Mapping[str, str]]) -> list[dict[str, str]]:
    """Return canonical target records for a caller-supplied raw target set."""
    try:
        normalized, _paths = resource_audit._normalize_targets(
            list(targets), resource_audit.DEFAULT_MAX_OUTPUT_BYTES,
        )
    except Exception:
        raise ObservationError("TARGET_MISMATCH") from None
    return normalized


def snapshot_targets_match(envelope: Mapping[str, Any], targets: Sequence[Mapping[str, str]]) -> bool:
    try:
        expected = expected_target_records(targets)
    except ObservationError:
        return False
    return envelope.get("linux", {}).get("targets") == expected

# Compatible convenience names for callers that describe the same slots.
attempt_directory = evidence_directory
read_attempt_snapshot = read_snapshot
write_attempt_snapshot = write_snapshot
compare_attempt_snapshots = publish_comparison
