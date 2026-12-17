"""Internal fixture lifecycle orchestration (FIXTURE-02).

This module implements the provider-neutral registry, the private lifecycle
journal, preparation and workload-boundary coordination, owned cleanup and
crash reconciliation. It deliberately adds no CLI command, run/resume
selection, real provider, adapter environment injection or execution bypass:
``DefaultOrchestrator`` continues to refuse fixture-enabled execution.

Durable identity is split deliberately:

* ``operation_id`` is the journaled Step Attempt identity.
* ``fixture_id`` is the validated logical requirement.
* ``instance_id`` is the unpredictable resource allocation identity.

Only the private journal stores the pinned declaration and non-secret
context. Connection environments are transient and never written here.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from os import environ as _process_environment
import re
import secrets
import shutil
import stat
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import TypeGuard

from .atomic_store import _atomic_bytes, _json_bytes
from . import runner_lock
from .interfaces import CodingPreSpawnFailure
from .fixture_attestation import (
    AttestationError,
    BindingRequest,
    TopologyRequest,
    canonical_digest,
    validate_binding_record,
    validate_topology_record,
)
from .fixture_source import (
    FixtureSourceError,
    SourceBlob,
    TrustedSourceSelection,
    read_trusted_blob,
    validate_selection,
    validate_selection_record,
    validate_source_pin,
)
from .fixture_provider import (
    FixtureConnection,
    FixtureContext,
    FixtureHandle,
    FixtureOwnership,
    FixtureProvider,
    FixtureResolvedInputs,
    FixtureStatus,
)
from .fixture_spec import (
    ExternalIsolation,
    FixtureSpec,
    FixtureSpecError,
    parse_fixture_specs,
    validate_fixture_id,
)
from .recovery import process_identity, process_status

SCHEMA = "codegrinder.fixture.lifecycle/1"
SCHEMA_V1 = SCHEMA
SCHEMA_V2 = "codegrinder.fixture.lifecycle/2"
STANDALONE_SCHEMA = "codegrinder.fixture.standalone/1"
SCHEMAS = frozenset({SCHEMA_V1, SCHEMA_V2})
READ_SCHEMAS = SCHEMAS | frozenset({STANDALONE_SCHEMA})


def _declared_read_schema(value: object) -> bool:
    """Return True only for a declared schema string; malformed values are not members."""
    return isinstance(value, str) and value in READ_SCHEMAS
OPERATION_PURPOSE = "WORKFLOW"
PROVIDER_NAMES = ("external", "podman-compose")
WORKFLOW_STAGES = frozenset({"CODE", "CODE_FIXUP", "VERIFY"})
_NAMESPACE = re.compile(r"cg-[0-9a-f]{32}")
_ENV_REFERENCE = re.compile(r"\$\{env\.([A-Z_][A-Z0-9_]*)\}")
_NAMESPACE_REFERENCE = "${namespace}"
PROCESS_ACTIVE = "ACTIVE"
PROCESS_EXITED = "EXITED"
PROCESS_UNKNOWN = "UNKNOWN"

_INSTANCE_ID = re.compile(r"[0-9a-f]{32}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_SAFE_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,255}")
_BOOT_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_START_TICKS = re.compile(r"[0-9]{1,20}")
_MAX_RECORD_BYTES = 1 << 20
_MAX_RECORD_NESTING = 128
_SCRATCH_MARKER = ".codegrinder-owner"
_SCRATCH_MARKER_PENDING = ".codegrinder-owner.pending"
_MAX_MARKER_BYTES = 512
_DEFAULT_TIMEOUT_SECONDS = 120

# Only these lifecycle-owned codes may appear in durable error evidence. Caller
# text, provider exception text and unknown historical codes are malformed.
_SAFE_ERROR_CODES = frozenset({
    "FIXTURE_ADMISSION_FAILED",
    "FIXTURE_CLEANUP_FAILED",
    "FIXTURE_CLEANUP_INCOMPLETE",
    "FIXTURE_CLEANUP_UNCERTAIN",
    "FIXTURE_CONFIG_INVALID",
    "FIXTURE_EXECUTION_UNAVAILABLE",
    "FIXTURE_EXPORT_MISMATCH",
    "FIXTURE_IDENTITY_MISMATCH",
    "FIXTURE_INTERRUPTED",
    "FIXTURE_LOCK_REQUIRED",
    "FIXTURE_OPERATION_ABORTED",
    "FIXTURE_OPERATION_EXISTS",
    "FIXTURE_OPERATION_NOT_FOUND",
    "FIXTURE_OWNERSHIP_INVALID",
    "FIXTURE_PROCESS_IDENTITY_INVALID",
    "FIXTURE_PROVIDER_UNAVAILABLE",
    "FIXTURE_PROVISION_FAILED",
    "FIXTURE_QUALIFICATION_FAILED",
    "FIXTURE_QUIESCE_FAILED",
    "FIXTURE_READINESS_FAILED",
    "FIXTURE_RECORD_INVALID",
    "FIXTURE_RECOVERY_REQUIRED",
    "FIXTURE_SELECTION_INVALID",
    "FIXTURE_SESSION_STALE",
    "FIXTURE_SOURCE_INVALID",
    "FIXTURE_SOURCE_UNAVAILABLE",
    "FIXTURE_SPEC_INVALID",
    "FIXTURE_TIMEOUT",
    "FIXTURE_VALIDATION_FAILED",
    "FIXTURE_WORKLOAD_ACTIVE",
    "FIXTURE_WORKLOAD_LAUNCH_FAILED",
    "FIXTURE_WORKLOAD_UNKNOWN",
})


class FixturePhase(StrEnum):
    """Explicit durable lifecycle phases; an error is recorded separately."""

    INTENT = "INTENT"
    PROVISIONING = "PROVISIONING"
    PROVISIONED = "PROVISIONED"
    READY = "READY"
    LAUNCHING = "LAUNCHING"
    ACTIVE = "ACTIVE"
    QUIESCING = "QUIESCING"
    CLEANUP_PENDING = "CLEANUP_PENDING"
    CLEANED = "CLEANED"
    UNCERTAIN = "UNCERTAIN"


def _token(value: object) -> str:
    text = value if isinstance(value, str) else ""
    return text if _SAFE_TOKEN.fullmatch(text) else "<unavailable>"


class FixtureLifecycleError(RuntimeError):
    """A fixture operation failed closed; text never contains provider output."""

    def __init__(
        self,
        code: str,
        *,
        pr_id: str | None = None,
        stage: str | None = None,
        fixture_id: str | None = None,
        provider: str | None = None,
        phase: str | None = None,
        operation_id: str | None = None,
    ):
        stable, _, detail = code.partition(": ")
        self.code = stable
        self.detail = detail or None
        self.pr_id = pr_id
        self.stage = stage
        self.fixture_id = fixture_id
        self.provider = provider
        self.phase = phase
        self.operation_id = operation_id
        super().__init__(self.describe())

    def describe(self) -> str:
        fields = (
            ("operation", self.operation_id),
            ("PR", self.pr_id),
            ("stage", self.stage),
            ("fixture", self.fixture_id),
            ("provider", self.provider),
            ("phase", self.phase),
        )
        message = "; ".join([self.code] + [f"{label}: {_token(value)}" for label, value in fields if value])
        return message + (f"; detail: {self.detail}" if self.detail else "")


class FixturePreparationError(FixtureLifecycleError):
    """Preparation failed before any agent-admission authority was granted."""

    def __init__(self, code: str, **fields: object):
        evidence = fields.pop("evidence", None)
        super().__init__(code, **fields)  # type: ignore[arg-type]
        self.evidence: dict = dict(evidence) if isinstance(evidence, Mapping) else {}
        self.cleanup_phase: str | None = evidence.get("cleanup_phase") if isinstance(evidence, Mapping) else None


class FixtureExecutionError(FixtureLifecycleError):
    """A prepared workload boundary failed after qualification/admission."""


class FixtureCleanupError(FixtureLifecycleError):
    """Owned cleanup could not prove absence; the private evidence is retained."""


class FixtureRecordError(FixtureLifecycleError):
    """A durable record is missing, malformed, widened, or symlinked."""


class _FixtureDirectoryError(FixtureRecordError):
    """Journal directory evidence that must stop a complete scan."""


def _record_error(reason: str = "record does not match the lifecycle schema") -> FixtureRecordError:
    return FixtureRecordError("FIXTURE_RECORD_INVALID: " + reason)


def _reject_excessive_record_nesting(payload: bytes) -> None:
    """Bound JSON container depth before decoding can allocate unsafe trees.

    The byte scan only tracks container brackets outside JSON strings, with
    backslash escapes honored so string content cannot affect nesting. Syntax
    validation remains the decoder's responsibility.
    """
    depth = 0
    in_string = False
    escaped = False
    for byte in payload:
        if in_string:
            if escaped:
                escaped = False
            elif byte == 0x5C:  # backslash
                escaped = True
            elif byte == 0x22:  # double quote
                in_string = False
            continue
        if byte == 0x22:
            in_string = True
        elif byte in (0x7B, 0x5B):  # { or [
            depth += 1
            if depth > _MAX_RECORD_NESTING:
                raise _record_error("lifecycle record exceeds its nesting bound")
        elif byte in (0x7D, 0x5D) and depth:  # } or ]
            depth -= 1


def _directory_error(reason: str) -> _FixtureDirectoryError:
    return _FixtureDirectoryError("FIXTURE_RECORD_INVALID: " + reason)


def _process_identity(value: object) -> dict:
    """Return only the validated non-secret Linux process identity primitives."""
    if type(value) is not dict or set(value) != {"pid", "boot_id", "start_ticks"}:
        raise FixtureLifecycleError("FIXTURE_PROCESS_IDENTITY_INVALID")
    pid = value["pid"]
    boot_id = value["boot_id"]
    start_ticks = value["start_ticks"]
    if type(pid) is not int or pid <= 0:
        raise FixtureLifecycleError("FIXTURE_PROCESS_IDENTITY_INVALID")
    if not isinstance(boot_id, str) or not _BOOT_ID.fullmatch(boot_id):
        raise FixtureLifecycleError("FIXTURE_PROCESS_IDENTITY_INVALID")
    if not isinstance(start_ticks, str) or not _START_TICKS.fullmatch(start_ticks):
        raise FixtureLifecycleError("FIXTURE_PROCESS_IDENTITY_INVALID")
    if int(start_ticks) == 0:
        raise FixtureLifecycleError("FIXTURE_PROCESS_IDENTITY_INVALID")
    return {"pid": pid, "boot_id": boot_id, "start_ticks": start_ticks}


# ---------------------------------------------------------------------------
# Canonical serialization and pinned identity
# ---------------------------------------------------------------------------


def _primitives(value: object) -> object:
    if isinstance(value, Mapping):
        return {str(key): _primitives(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_primitives(item) for item in value]
    if value is None or isinstance(value, (str, bool, int)):
        return value
    raise FixtureLifecycleError("FIXTURE_SPEC_INVALID")


def _canonical_bytes(value: object) -> bytes:
    return json.dumps(
        _primitives(value), sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode("utf-8")


def _has_only_string_keys(value: object) -> bool:
    """Reject mapping keys that ``_primitives`` would silently stringify."""
    if isinstance(value, Mapping):
        return all(
            isinstance(key, str) and _has_only_string_keys(item)
            for key, item in value.items()
        )
    if isinstance(value, (list, tuple)):
        return all(_has_only_string_keys(item) for item in value)
    return True


def _sha256(value: object) -> str:
    return hashlib.sha256(_canonical_bytes(value)).hexdigest()


def _frozen(value: object) -> object:
    if isinstance(value, Mapping):
        return MappingProxyType({str(key): _frozen(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_frozen(item) for item in value)
    return value


def _pinned_mapping(value: object) -> Mapping[str, object] | None:
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise FixtureLifecycleError("FIXTURE_RECORD_INVALID")
    return MappingProxyType({str(key): _frozen(item) for key, item in value.items()})


def _owned_declaration_pins(
    record: Mapping[str, object],
) -> tuple[Mapping[str, object] | None, Mapping[str, object] | None]:
    """Return the frozen owned readiness/export declaration from a v2 record."""
    if record.get("schema") not in (SCHEMA_V2, STANDALONE_SCHEMA) or record.get("provider") != "podman-compose":
        return None, None
    snapshot = record.get("spec")
    if not isinstance(snapshot, Mapping):
        raise _record_error("pinned owned spec is missing")
    readiness = snapshot.get("readiness")
    exports = snapshot.get("exports")
    if not isinstance(readiness, Mapping) or not isinstance(exports, Mapping):
        raise _record_error("pinned owned declaration is missing")
    return _pinned_mapping(readiness), _pinned_mapping(exports)


def _selection_record(selection: TrustedSourceSelection) -> dict:
    return {
        "root": str(selection.repository_root),
        "common_directory": str(selection.common_directory),
        "commit": selection.commit,
    }


def _selection_from_record(value: dict) -> TrustedSourceSelection:
    return TrustedSourceSelection(Path(value["root"]), Path(value["common_directory"]), value["commit"])


def _isolation_copies_consistent(settings: object, snapshot: Mapping[str, object]) -> bool:
    """Require the settings and top-level isolation copies to agree exactly."""
    settings_present = isinstance(settings, Mapping) and "isolation" in settings
    snapshot_present = "isolation" in snapshot
    if settings_present != snapshot_present:
        return False
    if not settings_present:
        return True
    assert isinstance(settings, Mapping)
    settings_copy = settings["isolation"]
    snapshot_copy = snapshot["isolation"]
    if not isinstance(settings_copy, Mapping) or not isinstance(snapshot_copy, Mapping):
        return False
    return dict(settings_copy) == dict(snapshot_copy)


def _spec_snapshot(spec: FixtureSpec) -> dict:
    if not isinstance(spec, FixtureSpec):
        raise FixtureLifecycleError("FIXTURE_SPEC_INVALID")
    snapshot = {
        "fixture_id": spec.fixture_id,
        "provider": spec.provider,
        "startup_timeout_seconds": spec.startup_timeout_seconds,
        "settings": _primitives(spec.settings),
        "readiness": _primitives(spec.readiness),
        "exports": _primitives(spec.exports),
    }
    if spec.isolation is not None:
        if not isinstance(spec.isolation, ExternalIsolation):
            raise FixtureLifecycleError("FIXTURE_SPEC_INVALID")
        snapshot["isolation"] = spec.isolation.as_record()
    if not _isolation_copies_consistent(snapshot.get("settings"), snapshot):
        raise FixtureLifecycleError("FIXTURE_SPEC_INVALID")
    return snapshot


_SPEC_KEYS = frozenset({
    "fixture_id", "provider", "startup_timeout_seconds", "settings", "readiness", "exports",
    "isolation",
})
_SPEC_REQUIRED = frozenset({
    "fixture_id", "provider", "settings", "readiness", "exports",
})


def _restore_spec(snapshot: object) -> FixtureSpec:
    if (
        not isinstance(snapshot, dict)
        or not _SPEC_REQUIRED <= snapshot.keys()
        or not snapshot.keys() <= _SPEC_KEYS
    ):
        raise FixtureLifecycleError("FIXTURE_SPEC_INVALID")
    if not _isolation_copies_consistent(snapshot.get("settings"), snapshot):
        raise _record_error("spec isolation copies are inconsistent")
    fixture_id = snapshot.get("fixture_id")
    try:
        fixture_id = validate_fixture_id(fixture_id)
    except FixtureSpecError:
        raise FixtureLifecycleError("FIXTURE_SPEC_INVALID") from None
    raw = {key: snapshot.get(key) for key in ("provider", "settings", "readiness", "exports")}
    if "startup_timeout_seconds" in snapshot:
        raw["startup_timeout_seconds"] = snapshot["startup_timeout_seconds"]
    try:
        return parse_fixture_specs({fixture_id: raw})[fixture_id]
    except FixtureSpecError:
        raise FixtureLifecycleError("FIXTURE_SPEC_INVALID") from None


def _source_record(trusted_root: Path, revision: str) -> dict:
    body = {"root": str(trusted_root), "revision": revision}
    return {**body, "digest": _sha256(body)}


def _validate_source(source: object) -> dict:
    if not isinstance(source, dict) or set(source) != {"root", "revision", "digest"}:
        raise _record_error("trusted source provenance is missing or malformed")
    root, revision, digest = source["root"], source["revision"], source["digest"]
    if not isinstance(root, str) or not os.path.isabs(root):
        raise _record_error("trusted source root is not absolute")
    if not isinstance(revision, str) or not revision or not isinstance(digest, str):
        raise _record_error("trusted source revision or digest is invalid")
    if _sha256({"root": root, "revision": revision}) != digest:
        raise _record_error("trusted source provenance digest does not match")
    return source


def _ownership_for(spec: FixtureSpec) -> FixtureOwnership:
    if spec.provider == "external":
        return FixtureOwnership.EXTERNAL
    return FixtureOwnership.ATTEMPT


def _handle_record(handle: FixtureHandle) -> dict:
    return {
        "fixture_id": handle.fixture_id,
        "provider": handle.provider,
        "instance_id": handle.instance_id,
        "ownership": handle.ownership.value,
        "resource_ids": list(handle.resource_ids),
    }


def _restore_handle(value: object) -> FixtureHandle:
    if not isinstance(value, dict) or set(value) != {
        "fixture_id", "provider", "instance_id", "ownership", "resource_ids"
    }:
        raise _record_error("fixture handle identity is malformed")
    resource_ids = value["resource_ids"]
    if (
        not isinstance(value["fixture_id"], str)
        or not isinstance(value["provider"], str)
        or not isinstance(value["instance_id"], str)
        or not isinstance(resource_ids, list)
        or any(not isinstance(item, str) or not item for item in resource_ids)
    ):
        raise _record_error("fixture handle identity is malformed")
    try:
        ownership = FixtureOwnership(value["ownership"])
    except (TypeError, ValueError):
        raise _record_error("fixture handle ownership is invalid") from None
    return FixtureHandle(
        value["fixture_id"], value["provider"], value["instance_id"], ownership, tuple(resource_ids)
    )


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------


class FixtureRegistry:
    """Registry keyed only by the two declared provider names.

    Providers are injected. This class never discovers, instantiates or
    shells out to Podman, Compose or any external service.
    """

    def __init__(
        self,
        providers: Mapping[str, FixtureProvider],
        *,
        v2_only: Iterable[str] = (),
    ):
        if not isinstance(providers, Mapping):
            raise FixtureLifecycleError("FIXTURE_PROVIDER_UNAVAILABLE: provider map is invalid")
        unsupported = set(providers) - set(PROVIDER_NAMES)
        if unsupported:
            raise FixtureLifecycleError("FIXTURE_PROVIDER_UNAVAILABLE: unsupported provider registration")
        checked = set(v2_only)
        if checked - set(providers) or checked - set(PROVIDER_NAMES):
            raise FixtureLifecycleError("FIXTURE_PROVIDER_UNAVAILABLE: invalid concrete provider registration")
        self._providers = dict(providers)
        self._v2_only = frozenset(checked)

    def provider_for(self, name: object, *, schema: object = SCHEMA_V1) -> FixtureProvider:
        if not isinstance(name, str) or name not in PROVIDER_NAMES:
            raise FixtureLifecycleError("FIXTURE_PROVIDER_UNAVAILABLE: provider is not declared")
        if not _declared_read_schema(schema):
            raise FixtureLifecycleError("FIXTURE_PROVIDER_UNAVAILABLE: provider evidence schema is not declared")
        if schema == SCHEMA_V1 and name in self._v2_only:
            raise FixtureLifecycleError(
                "FIXTURE_PROVIDER_UNAVAILABLE: concrete provider requires v2 evidence"
            )
        provider = self._providers.get(name)
        if provider is None:
            raise FixtureLifecycleError("FIXTURE_PROVIDER_UNAVAILABLE: provider is not registered")
        return provider

    def v2_only(self) -> tuple[str, ...]:
        return tuple(sorted(self._v2_only))

    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self._providers))


# ---------------------------------------------------------------------------
# Durable record validation
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _PinnedFixture:
    record: dict
    spec: FixtureSpec
    context: FixtureContext
    ownership: FixtureOwnership
    handle: FixtureHandle | None


_PRELAUNCH_OPERATION_PHASES = frozenset({
    FixturePhase.INTENT,
    FixturePhase.READY,
    FixturePhase.LAUNCHING,
})
_BOUND_OPERATION_PHASES = frozenset({
    FixturePhase.ACTIVE,
    FixturePhase.QUIESCING,
})
_INSTANCE_ONLY_PHASES = frozenset({
    FixturePhase.PROVISIONING,
    FixturePhase.PROVISIONED,
})


def _validate_operation(record: object) -> dict:
    if not isinstance(record, dict):
        raise _record_error("operation record does not match the lifecycle schema")
    schema = record.get("schema")
    if schema == SCHEMA_V1:
        return _validate_operation_v1(record)
    if schema == SCHEMA_V2:
        return _validate_operation_v2(record)
    raise _record_error("operation record does not match the lifecycle schema")


def _validate_operation_v1(record: dict) -> dict:
    _validate_source(record.get("trusted_source"))
    return _validate_operation_common(record)


_V2_OPERATION_KEYS = frozenset({
    "schema", "operation_id", "pr_id", "stage", "purpose", "trusted_selection",
    "instance_ids", "phase", "workload", "error",
})


def _validate_operation_v2(record: dict) -> dict:
    if not _V2_OPERATION_KEYS <= set(record) <= _V2_OPERATION_KEYS | {"cleanup"}:
        raise _record_error("v2 operation record has an invalid field set")
    if record.get("purpose") != OPERATION_PURPOSE:
        raise _record_error("operation purpose is not executable")
    try:
        validate_selection_record(record.get("trusted_selection"))
    except FixtureSourceError:
        raise _record_error("operation trusted source selection is malformed") from None
    return _validate_operation_common(record)


def _validate_operation_common(record: dict) -> dict:
    operation_id, pr_id, stage = record.get("operation_id"), record.get("pr_id"), record.get("stage")
    if not isinstance(operation_id, str) or not operation_id or not _SAFE_TOKEN.fullmatch(operation_id):
        raise _record_error("operation identity is invalid")
    if not isinstance(pr_id, str) or not pr_id or not _SAFE_TOKEN.fullmatch(pr_id):
        raise _record_error("operation PR identity is invalid")
    if not isinstance(stage, str) or stage not in WORKFLOW_STAGES:
        raise _record_error("operation stage is invalid")
    instance_ids = record.get("instance_ids")
    if (
        not isinstance(instance_ids, list)
        or not instance_ids
        or any(not isinstance(item, str) or not _INSTANCE_ID.fullmatch(item) for item in instance_ids)
        or len(set(instance_ids)) != len(instance_ids)
    ):
        raise _record_error("operation instance identity list is invalid")
    phase_value = record.get("phase")
    if not isinstance(phase_value, str):
        raise _record_error("operation phase is not defined")
    try:
        phase = FixturePhase(phase_value)
    except ValueError:
        raise _record_error("operation phase is not defined") from None
    if phase in _INSTANCE_ONLY_PHASES:
        raise _record_error("operation phase is not valid for an operation")
    workload = record.get("workload")
    if not isinstance(workload, dict) or set(workload) != {"launched", "process"}:
        raise _record_error("operation workload evidence is malformed")
    launched = workload["launched"]
    if type(launched) is not bool:
        raise _record_error("operation workload launch evidence is malformed")
    process = workload["process"]
    if process is not None:
        try:
            _process_identity(process)
        except FixtureLifecycleError:
            raise _record_error("operation process identity is malformed") from None
    if launched != (process is not None):
        raise _record_error("operation workload launch evidence conflicts with its process identity")
    if phase in _PRELAUNCH_OPERATION_PHASES and (launched or process is not None):
        raise _record_error("operation phase cannot carry a launched workload")
    if phase in _BOUND_OPERATION_PHASES and (not launched or process is None):
        raise _record_error("operation phase requires a bound workload")
    # The remaining phases (CLEANUP_PENDING, CLEANED, UNCERTAIN) accept either
    # the consistent prelaunch false/null pair or a bound launched/process pair.
    error = record.get("error")
    if error is not None:
        _validate_error(error)
    return record


def _validate_error(error: object) -> dict:
    if (
        not isinstance(error, dict)
        or set(error) != {"code", "phase"}
        or not isinstance(error["code"], str)
        or error["code"] not in _SAFE_ERROR_CODES
        or not isinstance(error["phase"], str)
    ):
        raise _record_error("recorded error evidence is malformed")
    try:
        FixturePhase(error["phase"])
    except ValueError:
        raise _record_error("recorded error phase is malformed") from None
    return error


_OWNED_ABSENT = {"kind": "OWNED", "destroyed": False, "disposition": "ABSENT"}
_OWNED_DESTROYED = {"kind": "OWNED", "destroyed": True, "disposition": "DESTROYED"}
_EXTERNAL_RELEASED = {
    "kind": "EXTERNAL", "destroyed": False, "disposition": "BORROWED_RELEASED",
}


def _validate_cleanup(ownership: FixtureOwnership, cleanup: object) -> dict | None:
    """Return one finite ownership-specific cleanup outcome or ``None``.

    Persisted cleanup text is never free-form: only these exact combinations
    have any meaning, and a disposition can never be reused with another
    ownership, kind or destroyed flag.
    """
    if cleanup is None:
        return None
    if not isinstance(cleanup, dict) or set(cleanup) != {"kind", "destroyed", "disposition"}:
        raise _record_error("instance cleanup evidence is malformed")
    kind, destroyed, disposition = cleanup["kind"], cleanup["destroyed"], cleanup["disposition"]
    if type(destroyed) is not bool or not isinstance(kind, str) or not isinstance(disposition, str):
        raise _record_error("instance cleanup evidence is malformed")
    if ownership in (FixtureOwnership.ATTEMPT, FixtureOwnership.OPERATOR):
        allowed = {
            ("OWNED", False, "ABSENT"): _OWNED_ABSENT,
            ("OWNED", True, "DESTROYED"): _OWNED_DESTROYED,
        }
    elif ownership is FixtureOwnership.EXTERNAL:
        allowed = {("EXTERNAL", False, "BORROWED_RELEASED"): _EXTERNAL_RELEASED}
    else:
        raise _record_error("instance cleanup ownership is invalid")
    outcome = allowed.get((kind, destroyed, disposition))
    if outcome is None:
        raise _record_error("instance cleanup evidence is not a permitted outcome")
    return dict(outcome)


def _validate_instance(
    record: object,
    *,
    expected_operation_id: str | None = None,
    store: FixtureStore | None = None,
    operation: dict | None = None,
) -> _PinnedFixture:
    if not isinstance(record, dict):
        raise _record_error("instance record does not match the lifecycle schema")
    schema = record.get("schema")
    if schema == SCHEMA_V1:
        return _validate_instance_v1(
            record, expected_operation_id=expected_operation_id, store=store, operation=operation
        )
    if schema == SCHEMA_V2:
        return _validate_instance_v2(
            record, expected_operation_id=expected_operation_id, store=store, operation=operation
        )
    raise _record_error("instance record does not match the lifecycle schema")


def _validate_instance_v1(
    record: dict,
    *,
    expected_operation_id: str | None = None,
    store: FixtureStore | None = None,
    operation: dict | None = None,
) -> _PinnedFixture:
    if record.get("schema") != SCHEMA_V1:
        raise _record_error("instance record does not match the lifecycle schema")
    operation_id = record.get("operation_id")
    if not isinstance(operation_id, str) or not operation_id:
        raise _record_error("instance operation identity is invalid")
    if expected_operation_id is not None and operation_id != expected_operation_id:
        raise _record_error("instance operation identity does not match")
    pr_id, stage = record.get("pr_id"), record.get("stage")
    if (
        not isinstance(pr_id, str)
        or not pr_id
        or not isinstance(stage, str)
        or stage not in WORKFLOW_STAGES
    ):
        raise _record_error("instance workflow identity is invalid")
    fixture_id = record.get("fixture_id")
    try:
        fixture_id = validate_fixture_id(fixture_id)
    except FixtureSpecError:
        raise _record_error("instance fixture identity is invalid") from None
    provider_name = record.get("provider")
    if provider_name not in PROVIDER_NAMES:
        raise _record_error("instance provider is not declared")
    instance_id = record.get("instance_id")
    if not isinstance(instance_id, str) or not _INSTANCE_ID.fullmatch(instance_id):
        raise _record_error("instance allocation identity is invalid")
    sequence = record.get("sequence")
    if type(sequence) is not int or sequence < 0:
        raise _record_error("instance acquisition sequence is invalid")
    ownership_value = record.get("ownership")
    if not isinstance(ownership_value, str):
        raise _record_error("instance ownership is invalid")
    try:
        ownership = FixtureOwnership(ownership_value)
    except ValueError:
        raise _record_error("instance ownership is invalid") from None
    if ownership is FixtureOwnership.OPERATOR:
        raise FixtureLifecycleError("FIXTURE_OWNERSHIP_INVALID: workflow attempts cannot own OPERATOR fixtures")
    source = _validate_source(record.get("trusted_source"))
    snapshot = record.get("spec")
    spec = _restore_spec(snapshot)
    if spec.fixture_id != fixture_id or spec.provider != provider_name:
        raise _record_error("pinned spec identity does not match the instance")
    if record.get("spec_sha256") != _sha256(snapshot):
        raise _record_error("pinned spec digest does not match")
    if _ownership_for(spec) is not ownership:
        raise _record_error("instance ownership does not match its provider")
    context = record.get("context")
    if not isinstance(context, dict) or set(context) != {
        "instance_id", "ownership", "trusted_root", "private_directory", "timeout_seconds"
    }:
        raise _record_error("pinned fixture context is malformed")
    if context["instance_id"] != instance_id or context["ownership"] != ownership.value:
        raise _record_error("pinned fixture context identity does not match")
    if context["trusted_root"] != source["root"]:
        raise _record_error("pinned fixture context root does not match provenance")
    if not isinstance(context["private_directory"], str) or not os.path.isabs(context["private_directory"]):
        raise _record_error("pinned fixture private directory is invalid")
    timeout = context["timeout_seconds"]
    if type(timeout) is not int or not 1 <= timeout <= 3600:
        raise _record_error("pinned fixture timeout is invalid")
    if store is not None and context["private_directory"] != str(store.private / instance_id):
        raise _record_error("pinned fixture private directory escaped lifecycle storage")
    if operation is not None:
        if pr_id != operation.get("pr_id") or stage != operation.get("stage"):
            raise _record_error("instance workflow identity does not match its operation")
        if record.get("trusted_source") != operation.get("trusted_source"):
            raise _record_error("instance provenance does not match its operation")
        operation_instance_ids = operation.get("instance_ids")
        if not isinstance(operation_instance_ids, list):
            raise _record_error("operation instance identity list is invalid")
        if sequence >= len(operation_instance_ids):
            raise _record_error("instance sequence is outside its operation")
        # A sequence names this instance's own position; a swapped or foreign
        # sequence must never authorize effects or render completion.
        if operation_instance_ids[sequence] != instance_id:
            raise _record_error("instance sequence does not identify its operation instance")
    handle_value = record.get("handle")
    handle = None
    if handle_value is not None:
        handle = _restore_handle(handle_value)
        if (
            handle.fixture_id != fixture_id
            or handle.provider != provider_name
            or handle.instance_id != instance_id
            or handle.ownership is not ownership
        ):
            raise _record_error("fixture handle identity does not match the instance")
    phase_value = record.get("phase")
    if not isinstance(phase_value, str):
        raise _record_error("instance phase is not defined")
    try:
        phase = FixturePhase(phase_value)
    except ValueError:
        raise _record_error("instance phase is not defined") from None
    error = record.get("error")
    if error is not None:
        _validate_error(error)
    cleanup = _validate_cleanup(ownership, record.get("cleanup"))
    if phase is FixturePhase.CLEANED:
        if cleanup is None:
            raise _record_error("cleaned instance is missing its cleanup evidence")
    elif phase is not FixturePhase.CLEANUP_PENDING and cleanup is not None:
        raise _record_error("instance cleanup evidence is not valid in this phase")
    pinned_context = FixtureContext(
        instance_id=instance_id,
        ownership=ownership,
        trusted_root=Path(context["trusted_root"]),
        private_directory=Path(context["private_directory"]),
        timeout_seconds=timeout,
    )
    return _PinnedFixture(record, spec, pinned_context, ownership, handle)


_V2_INSTANCE_KEYS = frozenset({
    "schema", "operation_id", "pr_id", "stage", "sequence", "fixture_id", "provider",
    "instance_id", "ownership", "spec", "spec_sha256", "purpose", "trusted_selection",
    "source_pin", "snapshot", "isolation", "namespace", "topology", "topology_digest",
    "binding", "binding_digest", "context", "phase", "handle", "error", "cleanup",
})
_V2_CONTEXT_KEYS = frozenset({
    "instance_id", "ownership", "trusted_root", "private_directory", "timeout_seconds",
})


def _namespace_for(instance_id: str) -> str:
    return "cg-" + instance_id


def _ambient_snapshot(
    selected: Sequence[tuple[str, FixtureSpec, FixtureOwnership]],
    ambient: Mapping[str, str] | None,
) -> dict[str, str]:
    """Read each distinct declared external input exactly once."""
    names: set[str] = set()
    for _fixture_id, spec, _ownership in selected:
        if spec.provider != "external":
            continue
        declared = spec.settings.get("environment")
        if isinstance(declared, (str, bytes)) or not isinstance(declared, Sequence):
            raise FixtureLifecycleError("FIXTURE_CONFIG_INVALID: declared ambient inputs are invalid")
        names.update(declared)
    source: Mapping[str, str] = (
        _process_environment if ambient is None else ambient
    )
    if not isinstance(source, Mapping):
        raise FixtureLifecycleError("FIXTURE_CONFIG_INVALID: ambient inputs must be a mapping")
    snapshot: dict[str, str] = {}
    for name in sorted(names):
        try:
            value = source[name]
        except KeyboardInterrupt:
            raise
        except KeyError:
            raise FixtureLifecycleError(
                "FIXTURE_CONFIG_INVALID: a declared ambient input is missing"
            ) from None
        except BaseException:
            raise FixtureLifecycleError(
                "FIXTURE_CONFIG_INVALID: a declared ambient input is unavailable"
            ) from None
        if type(value) is not str or not value:
            raise FixtureLifecycleError(
                "FIXTURE_CONFIG_INVALID: every declared ambient input must be a nonempty string"
            )
        snapshot[name] = value
    return snapshot


def _resolve_input_value(
    value: object,
    snapshot: Mapping[str, str],
    namespace: str | None,
    *,
    allow_namespace: bool,
) -> str:
    if not isinstance(value, str) or not value:
        raise FixtureLifecycleError("FIXTURE_CONFIG_INVALID: an external input is not a string")
    if value.startswith("${"):
        reference = _ENV_REFERENCE.fullmatch(value)
        if reference is not None:
            name = reference.group(1)
            if name not in snapshot:
                raise FixtureLifecycleError(
                    "FIXTURE_CONFIG_INVALID: a declared ambient input is unresolved"
                )
            return snapshot[name]
        if allow_namespace and value == _NAMESPACE_REFERENCE and namespace is not None:
            return namespace
        raise FixtureLifecycleError("FIXTURE_CONFIG_INVALID: an external input is unresolved")
    if "$" in value:
        raise FixtureLifecycleError("FIXTURE_CONFIG_INVALID: an external input is unresolved")
    return value


def _resolve_fixture_inputs(
    spec: FixtureSpec,
    snapshot: Mapping[str, str],
    namespace: str | None,
) -> FixtureResolvedInputs:
    readiness = {
        name: _resolve_input_value(
            value, snapshot, namespace, allow_namespace=False
        )
        for name, value in spec.readiness.items()
    }
    exports = {
        name: _resolve_input_value(
            value, snapshot, namespace, allow_namespace=True
        )
        for name, value in spec.exports.items()
    }
    if spec.isolation is not None and spec.isolation.mode == "s3-bucket":
        export = spec.isolation.namespace_export
        if not isinstance(export, str) or namespace is None or exports.get(export) != namespace:
            raise FixtureLifecycleError(
                "FIXTURE_CONFIG_INVALID: the namespace export is unresolved or inconsistent"
            )
    return FixtureResolvedInputs(
        MappingProxyType(readiness), MappingProxyType(exports)
    )


def _validate_instance_v2(
    record: dict,
    *,
    expected_operation_id: str | None = None,
    store: FixtureStore | None = None,
    operation: dict | None = None,
) -> _PinnedFixture:
    if set(record) != _V2_INSTANCE_KEYS:
        raise _record_error("v2 instance record has an invalid field set")
    operation_id = record.get("operation_id")
    if not isinstance(operation_id, str) or not operation_id or not _SAFE_TOKEN.fullmatch(operation_id):
        raise _record_error("instance operation identity is invalid")
    if expected_operation_id is not None and operation_id != expected_operation_id:
        raise _record_error("instance operation identity does not match")
    pr_id, stage = record.get("pr_id"), record.get("stage")
    if not isinstance(pr_id, str) or not pr_id or not isinstance(stage, str) or stage not in WORKFLOW_STAGES:
        raise _record_error("instance workflow identity is invalid")
    fixture_id = record.get("fixture_id")
    try:
        fixture_id = validate_fixture_id(fixture_id)
    except FixtureSpecError:
        raise _record_error("instance fixture identity is invalid") from None
    provider_name = record.get("provider")
    if provider_name not in PROVIDER_NAMES:
        raise _record_error("instance provider is not declared")
    instance_id = record.get("instance_id")
    if not isinstance(instance_id, str) or not _INSTANCE_ID.fullmatch(instance_id):
        raise _record_error("instance allocation identity is invalid")
    sequence = record.get("sequence")
    if type(sequence) is not int or sequence < 0:
        raise _record_error("instance acquisition sequence is invalid")
    ownership_value = record.get("ownership")
    if not isinstance(ownership_value, str):
        raise _record_error("instance ownership is invalid")
    try:
        ownership = FixtureOwnership(ownership_value)
    except ValueError:
        raise _record_error("instance ownership is invalid") from None
    if ownership is FixtureOwnership.OPERATOR:
        raise FixtureLifecycleError("FIXTURE_OWNERSHIP_INVALID: workflow attempts cannot own OPERATOR fixtures")
    purpose = record.get("purpose")
    if purpose != OPERATION_PURPOSE:
        raise _record_error("instance purpose is not executable")
    try:
        selection = validate_selection_record(record.get("trusted_selection"))
    except FixtureSourceError:
        raise _record_error("instance trusted source selection is malformed") from None
    spec_snapshot = record.get("spec")
    spec = _restore_spec(spec_snapshot)
    if spec.fixture_id != fixture_id or spec.provider != provider_name:
        raise _record_error("pinned spec identity does not match the instance")
    if record.get("spec_sha256") != _sha256(spec_snapshot):
        raise _record_error("pinned spec digest does not match")
    if _ownership_for(spec) is not ownership:
        raise _record_error("instance ownership does not match its provider")
    context = record.get("context")
    if not isinstance(context, dict) or set(context) != _V2_CONTEXT_KEYS:
        raise _record_error("pinned fixture context is malformed")
    if context["instance_id"] != instance_id or context["ownership"] != ownership.value:
        raise _record_error("pinned fixture context identity does not match")
    if context["trusted_root"] != selection["root"]:
        raise _record_error("pinned fixture context root does not match provenance")
    if not isinstance(context["private_directory"], str) or not os.path.isabs(context["private_directory"]):
        raise _record_error("pinned fixture private directory is invalid")
    timeout = context["timeout_seconds"]
    if type(timeout) is not int or not 1 <= timeout <= 3600:
        raise _record_error("pinned fixture timeout is invalid")
    if timeout != spec.startup_timeout_seconds:
        raise _record_error("pinned fixture timeout does not match its declaration")
    if store is not None and context["private_directory"] != str(store.private / instance_id):
        raise _record_error("pinned fixture private directory escaped lifecycle storage")
    if operation is not None:
        _validate_operation(operation)
        if operation.get("schema") != SCHEMA_V2:
            raise _record_error("operation and instance schemas do not match")
        if pr_id != operation.get("pr_id") or stage != operation.get("stage"):
            raise _record_error("instance workflow identity does not match its operation")
        if selection != operation.get("trusted_selection") or purpose != operation.get("purpose"):
            raise _record_error("instance provenance does not match its operation")
        operation_instance_ids = operation.get("instance_ids")
        if not isinstance(operation_instance_ids, list):
            raise _record_error("operation instance identity list is invalid")
        if sequence >= len(operation_instance_ids):
            raise _record_error("instance sequence is outside its operation")
        if operation_instance_ids[sequence] != instance_id:
            raise _record_error("instance sequence does not identify its operation instance")
    source_pin = record.get("source_pin")
    snapshot = record.get("snapshot")
    topology = record.get("topology")
    topology_digest = record.get("topology_digest")
    binding = record.get("binding")
    binding_digest = record.get("binding_digest")
    isolation = record.get("isolation")
    namespace = record.get("namespace")
    if provider_name == "podman-compose":
        if isolation is not None or namespace is not None:
            raise _record_error("owned instance cannot carry external isolation evidence")
        try:
            source_pin = validate_source_pin(source_pin)
        except FixtureSourceError:
            raise _record_error("trusted source pin is malformed") from None
        if {
            "root": source_pin["root"], "common_directory": source_pin["common_directory"],
            "commit": source_pin["commit"],
        } != selection:
            raise _record_error("trusted source pin does not match the operation selection")
        if source_pin["path"] != spec.settings.get("compose_file"):
            raise _record_error("trusted source pin path does not match the declaration")
        if not isinstance(snapshot, dict) or set(snapshot) != {"name", "size", "content_sha256"}:
            raise _record_error("snapshot identity is malformed")
        if (
            snapshot["content_sha256"] != source_pin["content_sha256"]
            or snapshot["size"] != source_pin["size"]
            or snapshot["name"] != source_pin["content_sha256"] + ".blob"
        ):
            raise _record_error("snapshot identity does not match the trusted source pin")
        try:
            topology = validate_topology_record(topology, spec=spec)
            calculated_topology_digest = canonical_digest(topology)
        except AttestationError:
            raise _record_error("symbolic topology attestation is invalid") from None
        if topology["source_content_sha256"] != source_pin["content_sha256"]:
            raise _record_error("symbolic topology source does not match the trusted source pin")
        if topology_digest != calculated_topology_digest:
            raise _record_error("symbolic topology digest does not match its object")
        try:
            binding = validate_binding_record(
                binding, topology=topology, topology_digest=topology_digest,
                operation_id=operation_id, fixture_id=fixture_id, instance_id=instance_id,
            )
            calculated_binding_digest = canonical_digest(binding)
        except AttestationError:
            raise _record_error("instance binding attestation is invalid") from None
        if binding_digest != calculated_binding_digest:
            raise _record_error("instance binding digest does not match its object")
    else:
        if any(item is not None for item in (
            source_pin, snapshot, topology, topology_digest, binding, binding_digest
        )):
            raise _record_error("borrowed instance carries owned source or topology evidence")
        if spec.isolation is None:
            raise _record_error("v2 borrowed instance is missing its isolation policy")
        expected_isolation = spec.isolation.as_record()
        if isolation != expected_isolation:
            raise _record_error("borrowed isolation evidence does not match the declaration")
        if expected_isolation["mode"] == "s3-bucket":
            if not isinstance(namespace, str) or namespace != _namespace_for(instance_id):
                raise _record_error("allocated namespace does not match the instance identity")
        elif namespace is not None:
            raise _record_error("probe-only instance cannot carry a workload namespace")
    handle_value = record.get("handle")
    handle = None
    if handle_value is not None:
        handle = _restore_handle(handle_value)
        if (
            handle.fixture_id != fixture_id
            or handle.provider != provider_name
            or handle.instance_id != instance_id
            or handle.ownership is not ownership
        ):
            raise _record_error("fixture handle identity does not match the instance")
    phase_value = record.get("phase")
    if not isinstance(phase_value, str):
        raise _record_error("instance phase is not defined")
    try:
        phase = FixturePhase(phase_value)
    except ValueError:
        raise _record_error("instance phase is not defined") from None
    error = record.get("error")
    if error is not None:
        _validate_error(error)
    cleanup = _validate_cleanup(ownership, record.get("cleanup"))
    if phase is FixturePhase.CLEANED:
        if cleanup is None:
            raise _record_error("cleaned instance is missing its cleanup evidence")
    elif phase is not FixturePhase.CLEANUP_PENDING and cleanup is not None:
        raise _record_error("instance cleanup evidence is not valid in this phase")
    owned_readiness, owned_exports = _owned_declaration_pins(record)
    pinned_context = FixtureContext(
        instance_id=instance_id,
        ownership=ownership,
        trusted_root=Path(context["trusted_root"]),
        private_directory=Path(context["private_directory"]),
        timeout_seconds=timeout,
        purpose=purpose,
        selection=_selection_from_record(selection),
        source_pin=_pinned_mapping(source_pin),
        snapshot=_pinned_mapping(snapshot),
        topology=_pinned_mapping(topology),
        topology_digest=topology_digest,
        binding=_pinned_mapping(binding),
        binding_digest=binding_digest,
        namespace=namespace,
        owned_readiness=owned_readiness,
        owned_exports=owned_exports,
    )
    return _PinnedFixture(record, spec, pinned_context, ownership, handle)


# ---------------------------------------------------------------------------
# Private record store
# ---------------------------------------------------------------------------


class FixtureStore:
    """Private, fsynced lifecycle journal under one workflow state directory."""

    def __init__(self, state_dir: Path):
        self.state_dir = Path(os.path.realpath(os.path.abspath(state_dir)))
        self.root = self.state_dir / "fixtures"
        self.operations = self.root / "operations"
        self.instances = self.root / "instances"
        self.private = self.root / "private"

    # -- directories and lock ------------------------------------------------

    @staticmethod
    def _verify_directory(path: Path, *, create: bool) -> bool:
        if create:
            try:
                path.mkdir(parents=True, exist_ok=True, mode=0o700)
            except OSError:
                raise _directory_error("lifecycle storage directory could not be created") from None
        try:
            metadata = path.lstat()
        except FileNotFoundError:
            if not create:
                return False
            raise _directory_error("lifecycle storage directory is unavailable") from None
        except OSError:
            raise _directory_error("lifecycle storage directory is unavailable") from None
        if stat.S_ISLNK(metadata.st_mode):
            raise _directory_error("lifecycle storage directory is a symlink")
        if not stat.S_ISDIR(metadata.st_mode):
            raise _directory_error("lifecycle storage directory is unavailable")
        mode = stat.S_IMODE(metadata.st_mode)
        if mode & 0o077:
            raise _directory_error("lifecycle storage directory is not private")
        return True

    def _ensure_root(self) -> None:
        self._verify_directory(self.root, create=True)
        self._verify_directory(self.operations, create=True)
        self._verify_directory(self.instances, create=True)
        self._verify_directory(self.private, create=True)

    def require_runner_lock(self) -> None:
        """Require caller-owned authority for the live single-runner lock.

        The check never creates, replaces or nests the lock. Another process
        holding the file, an inherited descriptor, a copied context, a stale
        lease or a replaced lock path is not authority.
        """
        try:
            runner_lock.require(self.state_dir)
        except runner_lock.RunnerLockError as exc:
            raise FixtureLifecycleError("FIXTURE_LOCK_REQUIRED: " + str(exc)) from None

    def new_instance_id(self, reserved: set[str] | None = None) -> str:
        self.require_runner_lock()
        self._ensure_root()
        for _ in range(64):
            candidate = secrets.token_hex(16)
            self._checked_instance_id(candidate)
            if (candidate not in (reserved if reserved is not None else ())
                and not self.document_exists(self.instance_path(candidate))
                and not self.document_exists(self.private / candidate)):
                return candidate
        raise FixtureLifecycleError("FIXTURE_IDENTITY_MISMATCH")

    def private_directory(self, operation_id: str, instance_id: str) -> Path:
        self.require_runner_lock()
        self._ensure_root()
        self.operation_path(operation_id)
        path = self.private / self._checked_instance_id(instance_id)
        parent = os.open(self.private, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.mkdir(instance_id, mode=0o700, dir_fd=parent)
            child = os.open(instance_id, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            try:
                metadata = os.fstat(child)
                marker = {"version": 1, "operation_id": operation_id,
                          "instance_id": instance_id, "st_dev": metadata.st_dev,
                          "st_ino": metadata.st_ino}
                data = _canonical_bytes(marker)
                if len(data) > _MAX_MARKER_BYTES:
                    raise _record_error("scratch marker exceeds its size bound")
                descriptor = os.open(
                    _SCRATCH_MARKER_PENDING, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    0o600, dir_fd=child,
                )
                try:
                    with os.fdopen(descriptor, "wb", closefd=False) as stream:
                        stream.write(data)
                        stream.flush()
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
                published = False
                try:
                    # link is exclusive: even a marker placed after mkdir is
                    # never replaced or adopted.
                    os.link(_SCRATCH_MARKER_PENDING, _SCRATCH_MARKER,
                            src_dir_fd=child, dst_dir_fd=child, follow_symlinks=False)
                    published = True
                    os.unlink(_SCRATCH_MARKER_PENDING, dir_fd=child)
                    os.fsync(child)
                    os.fsync(parent)
                except OSError:
                    # A reported publication failure cannot leave proof of a
                    # successfully published marker in this live process.
                    if published:
                        os.unlink(_SCRATCH_MARKER, dir_fd=child)
                    raise
            finally:
                os.close(child)
        finally:
            os.close(parent)
        return path

    # -- paths ---------------------------------------------------------------

    @staticmethod
    def _checked_instance_id(instance_id: object) -> str:
        if not isinstance(instance_id, str) or not _INSTANCE_ID.fullmatch(instance_id):
            raise _record_error("instance allocation identity is invalid")
        return instance_id

    def operation_path(self, operation_id: object) -> Path:
        if not isinstance(operation_id, str) or not operation_id or not _SAFE_TOKEN.fullmatch(operation_id):
            raise _record_error("operation identity is invalid")
        return self.operations / (_sha256({"operation_id": operation_id}) + ".json")

    def instance_path(self, instance_id: object) -> Path:
        return self.instances / (self._checked_instance_id(instance_id) + ".json")

    def operation_paths(self) -> list[Path]:
        if not self._verify_directory(self.root, create=False):
            return []
        if not self._verify_directory(self.operations, create=False):
            return []
        try:
            return sorted(path for path in self.operations.iterdir() if path.suffix == ".json")
        except OSError:
            raise _directory_error("lifecycle journal could not be scanned") from None

    def instance_paths(self) -> list[Path]:
        if not self._verify_directory(self.root, create=False):
            return []
        if not self._verify_directory(self.instances, create=False):
            return []
        try:
            return sorted(path for path in self.instances.iterdir() if path.suffix == ".json")
        except OSError:
            raise _directory_error("lifecycle journal could not be scanned") from None

    def document_exists(self, path: Path) -> bool:
        try:
            path.lstat()
        except FileNotFoundError:
            return False
        except OSError:
            raise _record_error("lifecycle path could not be checked") from None
        return True

    # -- reads ---------------------------------------------------------------

    def _read_document(self, path: Path, *, require_directories: bool = False) -> dict | None:
        if not self._verify_directory(self.root, create=False):
            if require_directories:
                raise _directory_error("lifecycle storage directory is unavailable")
            return None
        if not self._verify_directory(path.parent, create=False):
            if require_directories:
                raise _directory_error("lifecycle storage directory is unavailable")
            return None
        try:
            metadata = path.lstat()
        except FileNotFoundError:
            return None
        except OSError:
            raise _record_error("lifecycle record is unreadable") from None
        if stat.S_ISLNK(metadata.st_mode):
            raise _record_error("lifecycle record is a symlink")
        try:
            descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        except OSError:
            raise _record_error("lifecycle record is unreadable") from None
        try:
            opened = os.fstat(descriptor)
            if not stat.S_ISREG(opened.st_mode):
                raise _record_error("lifecycle record is not a regular file")
            if stat.S_IMODE(opened.st_mode) & 0o077:
                raise _record_error("lifecycle record is not private")
            if opened.st_size > _MAX_RECORD_BYTES:
                raise _record_error("lifecycle record exceeds its size bound")
            blocks = []
            bytes_read = 0
            while True:
                block = os.read(descriptor, min(65536, _MAX_RECORD_BYTES + 1 - bytes_read))
                if not block:
                    break
                bytes_read += len(block)
                if bytes_read > _MAX_RECORD_BYTES:
                    raise _record_error("lifecycle record exceeds its size bound")
                blocks.append(block)
        except OSError:
            try:
                os.close(descriptor)
            except OSError:
                pass
            raise _record_error("lifecycle record is unreadable") from None
        except BaseException:
            try:
                os.close(descriptor)
            except OSError:
                pass
            raise
        try:
            os.close(descriptor)
        except OSError:
            raise _record_error("lifecycle record is unreadable") from None
        payload = b"".join(blocks)
        _reject_excessive_record_nesting(payload)
        try:
            value = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
            raise _record_error("lifecycle record is not valid JSON") from None
        if not isinstance(value, dict) or not _declared_read_schema(value.get("schema")):
            raise _record_error("lifecycle record does not match the lifecycle schema")
        return value

    def _scan_document(self, path: Path) -> dict | None:
        """Read a listed record while retaining required directory evidence."""
        def require_directories() -> None:
            for directory in (self.root, path.parent):
                if not self._verify_directory(directory, create=False):
                    raise _directory_error("lifecycle storage directory is unavailable")

        require_directories()
        try:
            record = self._read_document(path, require_directories=True)
        except FixtureRecordError:
            require_directories()
            raise
        require_directories()
        return record

    def read_operation(self, operation_id: object) -> dict | None:
        path = self.operation_path(operation_id)
        record = self._read_document(path)
        if record is None:
            return None
        if record.get("operation_id") != operation_id:
            raise _record_error("operation identity does not match its canonical storage path")
        return record

    def read_instance(self, instance_id: object) -> dict | None:
        path = self.instance_path(instance_id)
        record = self._read_document(path)
        if record is None:
            return None
        if record.get("instance_id") != instance_id:
            raise _record_error("instance identity does not match its canonical storage path")
        return record

    # -- writes --------------------------------------------------------------

    def write_operation(self, record: dict) -> None:
        self.require_runner_lock()
        payload = _fixture_record_bytes(record)
        path = self.operation_path(record.get("operation_id"))
        self._ensure_root()
        _atomic_bytes(path, payload)

    def write_instance(self, record: dict) -> None:
        self.require_runner_lock()
        payload = _fixture_record_bytes(record)
        path = self.instance_path(record.get("instance_id"))
        self._ensure_root()
        _atomic_bytes(path, payload)

    # -- redacted view -------------------------------------------------------

    def redacted_operation(self, operation_id: str) -> dict:
        operation = self.read_operation(operation_id)
        if operation is None:
            raise FixtureLifecycleError("FIXTURE_OPERATION_NOT_FOUND", operation_id=operation_id)
        _validate_operation(operation)
        scan = FixtureRecovery._scan_journal(self)
        identity_invalid = scan.operations.get(operation_id) != operation or operation_id in scan.affected
        if not identity_invalid:
            try:
                FixtureRecovery._ordered_instances(operation, scan.instances.get(operation_id, []))
            except FixtureRecordError:
                identity_invalid = True
        if not identity_invalid and operation["schema"] == SCHEMA_V2:
            try:
                records = []
                for instance_id in operation["instance_ids"]:
                    record = self.read_instance(instance_id)
                    if record is None:
                        raise _record_error("operation instance record is missing")
                    records.append(record)
                _validate_fixture_set(operation, records, store=self)
            except FixtureLifecycleError:
                identity_invalid = True
        fixtures = []
        views = []
        for instance_id in operation["instance_ids"]:
            fixture, view = self._redacted_instance(operation, instance_id)
            fixtures.append(fixture)
            views.append(view)
        error = operation.get("error") or {}
        phase, error_code = operation["phase"], error.get("code")
        if identity_invalid:
            phase, error_code = FixturePhase.UNCERTAIN.value, "FIXTURE_RECORD_INVALID"
            fixtures = [
                {**fixture, "phase": FixturePhase.UNCERTAIN.value,
                 "error_code": "FIXTURE_RECORD_INVALID"}
                for fixture in fixtures
            ]
        if any(view is _InstanceView.INVALID for view in views):
            phase, error_code = FixturePhase.UNCERTAIN.value, "FIXTURE_RECORD_INVALID"
        if phase == FixturePhase.CLEANED.value:
            # A read-only view never claims completion while a referenced
            # instance is invalid, unclean or still owns private scratch.
            # Classification uses validated record phase, never rendered text.
            invalid = (_InstanceView.MISSING, _InstanceView.INVALID, _InstanceView.UNCLEAN)
            if any(view in invalid for view in views):
                phase, error_code = FixturePhase.UNCERTAIN.value, "FIXTURE_RECORD_INVALID"
            elif any(view is _InstanceView.CLEANED_SCRATCH for view in views):
                phase, error_code = FixturePhase.UNCERTAIN.value, "FIXTURE_CLEANUP_INCOMPLETE"
        if operation["schema"] == SCHEMA_V2:
            provenance_sha256 = _sha256(operation["trusted_selection"])
            source_revision = operation["trusted_selection"]["commit"]
        else:
            provenance_sha256 = operation["trusted_source"]["digest"]
            source_revision = operation["trusted_source"]["revision"]
        return {
            "operation_id": operation["operation_id"],
            "pr_id": operation["pr_id"],
            "stage": operation["stage"],
            "phase": phase,
            "provenance_sha256": provenance_sha256,
            "source_revision": source_revision,
            "error_code": error_code,
            "fixtures": fixtures,
        }

    def _redacted_instance(self, operation: dict, instance_id: str) -> tuple[dict, _InstanceView]:
        try:
            record = self.read_instance(instance_id)
        except FixtureLifecycleError:
            return {"instance_id": instance_id, "phase": FixturePhase.UNCERTAIN.value,
                    "error_code": "FIXTURE_RECORD_INVALID"}, _InstanceView.MISSING
        if record is None:
            return {"instance_id": instance_id, "phase": FixturePhase.UNCERTAIN.value,
                    "error_code": "FIXTURE_RECORD_INVALID"}, _InstanceView.MISSING
        try:
            _validate_instance(
                record, expected_operation_id=operation["operation_id"], store=self, operation=operation
            )
        except FixtureLifecycleError as exc:
            return {"instance_id": instance_id, "phase": FixturePhase.UNCERTAIN.value,
                    "error_code": exc.code}, _InstanceView.INVALID
        if _scratch_state(self, record) is _ScratchState.UNPROVEN:
            return {"instance_id": instance_id, "phase": FixturePhase.UNCERTAIN.value,
                    "error_code": "FIXTURE_RECORD_INVALID"}, _InstanceView.INVALID
        error = record.get("error") or {}
        validated_cleanup = _validate_cleanup(
            FixtureOwnership(record["ownership"]), record.get("cleanup")
        )
        phase, error_code = record["phase"], error.get("code")
        view = _InstanceView.UNCLEAN
        if phase == FixturePhase.CLEANED.value:
            if _private_path_present(self, record):
                view = _InstanceView.CLEANED_SCRATCH
                phase, error_code = FixturePhase.UNCERTAIN.value, "FIXTURE_CLEANUP_INCOMPLETE"
            else:
                view = _InstanceView.CLEANED
        return {
            "fixture_id": record["fixture_id"],
            "provider": record["provider"],
            "instance_id": record["instance_id"],
            "ownership": record["ownership"],
            "phase": phase,
            "spec_sha256": record["spec_sha256"],
            "error_code": error_code,
            "cleanup": None if validated_cleanup is None else {
                "destroyed": validated_cleanup["destroyed"],
                "disposition": validated_cleanup["disposition"],
            },
        }, view


# ---------------------------------------------------------------------------
# Owned cleanup (shared by preparation failure, sessions and recovery)
# ---------------------------------------------------------------------------


@dataclass
class _CleanupReport:
    phase: str
    cleaned_instance_ids: list[str] = field(default_factory=list)
    retained_instance_ids: list[str] = field(default_factory=list)
    code: str | None = None

    @property
    def cleaned(self) -> bool:
        return self.phase == FixturePhase.CLEANED.value and not self.retained_instance_ids


def _recorded_error(code: str, phase: str) -> dict:
    return {"code": code, "phase": phase}


def _qualification_failure_code(exc: BaseException) -> str:
    """Preserve an existing safe lifecycle code; never persist caller text."""
    code: object
    if isinstance(exc, FixtureLifecycleError):
        code = exc.code
    else:
        code = getattr(exc, "code", None)
    if isinstance(code, str) and code in _SAFE_ERROR_CODES:
        return code
    return "FIXTURE_QUALIFICATION_FAILED"


_LARGEST_ERROR = _recorded_error(
    max(_SAFE_ERROR_CODES, key=len), max(FixturePhase, key=lambda phase: len(phase.value)).value
)


def _fixture_record_bytes(record: object) -> bytes:
    """Bound the exact bytes that the private journal will persist."""
    if type(record) is not dict:
        raise _record_error("lifecycle record is not serializable")
    try:
        payload = _json_bytes(record)
    except (TypeError, ValueError, OverflowError, RecursionError):
        raise _record_error("lifecycle record is not serializable") from None
    if len(payload) > _MAX_RECORD_BYTES:
        raise _record_error("lifecycle record exceeds its size bound")
    return payload


def _future_envelope(record: dict, *, instance_ids: Sequence[str] | None = None,
                     ownership: FixtureOwnership | None = None) -> dict:
    """Conservatively size every finite later phase, error and cleanup field."""
    future = dict(record)
    future["phase"] = max(FixturePhase, key=lambda phase: len(phase.value)).value
    future["error"] = dict(_LARGEST_ERROR)
    if instance_ids is not None:
        future["cleanup"] = {
            "cleaned_instance_ids": list(instance_ids),
            "retained_instance_ids": list(instance_ids),
        }
    else:
        outcomes = (_EXTERNAL_RELEASED,) if ownership is FixtureOwnership.EXTERNAL else (
            _OWNED_ABSENT, _OWNED_DESTROYED
        )
        future["cleanup"] = max(outcomes, key=lambda item: len(_json_bytes(item)))
    return future


def _observe_workload(observe: Callable[[object], object], identity: object) -> str:
    """Classify one observation without hiding process interruption as UNKNOWN."""
    try:
        status = observe(identity)
    except (KeyboardInterrupt, SystemExit):
        raise
    except Exception:
        return PROCESS_UNKNOWN
    return status if status in (PROCESS_ACTIVE, PROCESS_EXITED, PROCESS_UNKNOWN) else PROCESS_UNKNOWN


def _provider_call(function: Callable, *args: object, code: str) -> object:
    try:
        return function(*args)
    except KeyboardInterrupt:
        raise
    except FixtureLifecycleError as exc:
        # A concrete provider may detect the manager's absolute startup
        # deadline before returning. Preserve that fixed timeout classification
        # instead of relabeling it as an ordinary provider failure.
        if exc.code == "FIXTURE_TIMEOUT":
            raise
        raise FixtureLifecycleError(code) from None
    except BaseException:
        raise FixtureLifecycleError(code) from None


def _provider_status(provider: FixtureProvider, spec: FixtureSpec, context: FixtureContext) -> str:
    try:
        status = provider.inspect(spec, context)
    except KeyboardInterrupt:
        raise
    except BaseException:
        return FixtureStatus.UNKNOWN.value
    try:
        return FixtureStatus(status).value
    except (TypeError, ValueError):
        return FixtureStatus.UNKNOWN.value


class _InstanceView(StrEnum):
    """Internal classification of one referenced instance for the view."""

    MISSING = "MISSING"
    INVALID = "INVALID"
    UNCLEAN = "UNCLEAN"
    CLEANED_SCRATCH = "CLEANED_SCRATCH"
    CLEANED = "CLEANED"


def _private_path(store: FixtureStore, record: dict) -> Path | None:
    instance_id = record.get("instance_id")
    if not isinstance(instance_id, str) or not _INSTANCE_ID.fullmatch(instance_id):
        return None
    return store.private / instance_id


class _ScratchState(StrEnum):
    ABSENT = "ABSENT"
    OWNED = "OWNED"
    UNPROVEN = "UNPROVEN"


def _scratch_state(store: FixtureStore, record: dict) -> _ScratchState:
    """Classify pinned scratch without following either path or marker links."""
    path = _private_path(store, record)
    if path is None:
        return _ScratchState.UNPROVEN
    try:
        parent = os.open(store.private, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return _ScratchState.UNPROVEN
    try:
        try:
            child = os.open(path.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
        except FileNotFoundError:
            return _ScratchState.ABSENT
        except OSError:
            return _ScratchState.UNPROVEN
        try:
            directory = os.fstat(child)
            if stat.S_IMODE(directory.st_mode) != 0o700:
                return _ScratchState.UNPROVEN
            try:
                descriptor = os.open(_SCRATCH_MARKER, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=child)
            except OSError:
                return _ScratchState.UNPROVEN
            try:
                marker_stat = os.fstat(descriptor)
                if (not stat.S_ISREG(marker_stat.st_mode)
                    or stat.S_IMODE(marker_stat.st_mode) != 0o600
                    or marker_stat.st_size > _MAX_MARKER_BYTES):
                    return _ScratchState.UNPROVEN
                data = os.read(descriptor, _MAX_MARKER_BYTES + 1)
            finally:
                os.close(descriptor)
            try:
                marker = json.loads(data.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
                return _ScratchState.UNPROVEN
            if (type(marker) is not dict
                or set(marker) != {"version", "operation_id", "instance_id", "st_dev", "st_ino"}
                or type(marker["version"]) is not int or marker["version"] != 1
                or marker["operation_id"] != record.get("operation_id")
                or marker["instance_id"] != record.get("instance_id")
                or type(marker["st_dev"]) is not int or type(marker["st_ino"]) is not int
                or marker["st_dev"] != directory.st_dev or marker["st_ino"] != directory.st_ino
                or _canonical_bytes(marker) != data):
                return _ScratchState.UNPROVEN
            current = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
            if (current.st_dev, current.st_ino) != (directory.st_dev, directory.st_ino):
                return _ScratchState.UNPROVEN
            return _ScratchState.OWNED
        finally:
            os.close(child)
    except (OSError, FixtureLifecycleError):
        return _ScratchState.UNPROVEN
    finally:
        os.close(parent)


def _private_path_present(store: FixtureStore, record: dict) -> bool:
    return _scratch_state(store, record) is not _ScratchState.ABSENT


def _remove_private_directory(store: FixtureStore, record: dict) -> None:
    """Remove only a currently proven scratch directory under the runner lock."""
    store.require_runner_lock()
    path = _private_path(store, record)
    if path is None:
        raise FixtureLifecycleError("FIXTURE_CLEANUP_FAILED")
    state = _scratch_state(store, record)
    if state is _ScratchState.ABSENT:
        return
    if state is not _ScratchState.OWNED:
        raise FixtureLifecycleError("FIXTURE_CLEANUP_FAILED")
    try:
        parent = os.open(store.private, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            if _scratch_state(store, record) is not _ScratchState.OWNED:
                raise FixtureLifecycleError("FIXTURE_CLEANUP_FAILED")
            # fd-relative rmtree uses the platform's symlink-safe traversal.
            shutil.rmtree(path.name, dir_fd=parent)
        finally:
            os.close(parent)
    except FixtureLifecycleError:
        raise
    except OSError:
        raise FixtureLifecycleError("FIXTURE_CLEANUP_FAILED") from None
    if _scratch_state(store, record) is not _ScratchState.ABSENT:
            raise FixtureLifecycleError("FIXTURE_CLEANUP_FAILED")


def _v2_owned_record(record: Mapping[str, object]) -> bool:
    return record.get("schema") in (SCHEMA_V2, STANDALONE_SCHEMA) and record.get("provider") == "podman-compose"


def _validate_fixture_set(
    operation: object,
    records: Sequence[dict],
    *,
    store: FixtureStore | None = None,
) -> list[_PinnedFixture]:
    """Validate one complete operation and its cross-instance allocations.

    Per-instance validation remains authoritative for binding shape, ranges,
    topology association and within-binding uniqueness. This shared boundary
    additionally rejects a repeated owned host port or owned resource name
    anywhere in the operation's complete ordered fixture set.
    """
    operation = _validate_operation(operation)
    expected = operation["instance_ids"]
    by_id: dict[str, dict] = {}
    for record in records:
        instance_id = record.get("instance_id") if isinstance(record, dict) else None
        if not isinstance(instance_id, str) or instance_id in by_id:
            raise _record_error("instance record identity is missing or duplicated")
        by_id[instance_id] = record
    if set(by_id) != set(expected) or len(by_id) != len(expected):
        raise _record_error("operation references a missing or foreign instance record")
    pinned_records: list[_PinnedFixture] = []
    for sequence, instance_id in enumerate(expected):
        record = by_id[instance_id]
        pinned = _validate_instance(
            record,
            expected_operation_id=operation["operation_id"],
            store=store,
            operation=operation,
        )
        if record.get("sequence") != sequence:
            raise _record_error("instance acquisition order does not match its operation")
        pinned_records.append(pinned)
    if operation.get("schema") != SCHEMA_V2:
        return pinned_records
    ports: list[int] = []
    names: list[str] = []
    for pinned in pinned_records:
        record = pinned.record
        if not _v2_owned_record(record):
            continue
        binding = record.get("binding")
        if not isinstance(binding, Mapping):
            raise _record_error("instance binding attestation is invalid")
        binding_ports = binding.get("ports")
        if not isinstance(binding_ports, list):
            raise _record_error("instance binding attestation is invalid")
        for entry in binding_ports:
            if not isinstance(entry, Mapping) or type(entry.get("host_port")) is not int:
                raise _record_error("instance binding attestation is invalid")
            ports.append(entry["host_port"])
        for key in ("container_name", "network_name", "volume_name"):
            name = binding.get(key)
            if not isinstance(name, str):
                raise _record_error("instance binding attestation is invalid")
            names.append(name)
    if len(set(ports)) != len(ports):
        raise _record_error("owned host ports collide across the fixture set")
    if len(set(names)) != len(names):
        raise _record_error("owned resource names collide across the fixture set")
    return pinned_records


def _snapshot_identity(record: Mapping[str, object]) -> tuple[str, int, str]:
    snapshot = record.get("snapshot")
    if not isinstance(snapshot, Mapping) or set(snapshot) != {"name", "size", "content_sha256"}:
        raise FixtureLifecycleError("FIXTURE_RECORD_INVALID")
    name, size, digest = snapshot["name"], snapshot["size"], snapshot["content_sha256"]
    if not isinstance(name, str) or not isinstance(digest, str) or not _SHA256.fullmatch(digest):
        raise FixtureLifecycleError("FIXTURE_RECORD_INVALID")
    if name != digest + ".blob" or type(size) is not int or size < 0:
        raise FixtureLifecycleError("FIXTURE_RECORD_INVALID")
    return name, size, digest


def _git_blob_oid(content: bytes, object_id_length: int) -> str:
    header = f"blob {len(content)}\0".encode("ascii")
    if object_id_length == 40:
        return hashlib.sha1(header + content, usedforsecurity=False).hexdigest()
    if object_id_length == 64:
        return hashlib.sha256(header + content).hexdigest()
    raise FixtureLifecycleError("FIXTURE_RECORD_INVALID")


def _publish_snapshot(store: FixtureStore, record: dict, blob: SourceBlob) -> None:
    """Publish exact trusted bytes under the proven private scratch directory."""
    if not _v2_owned_record(record):
        raise FixtureLifecycleError("FIXTURE_RECORD_INVALID")
    name, size, digest = _snapshot_identity(record)
    pin = record.get("source_pin")
    if not isinstance(pin, Mapping):
        raise FixtureLifecycleError("FIXTURE_RECORD_INVALID")
    if (
        digest != blob.content_sha256
        or size != blob.size
        or pin.get("content_sha256") != digest
        or pin.get("size") != size
        or pin.get("blob_oid") != blob.blob_oid
    ):
        raise FixtureLifecycleError("FIXTURE_RECORD_INVALID")
    if _scratch_state(store, record) is not _ScratchState.OWNED:
        raise FixtureLifecycleError("FIXTURE_RECORD_INVALID")
    instance_id = record.get("instance_id")
    if not isinstance(instance_id, str) or not _INSTANCE_ID.fullmatch(instance_id):
        raise FixtureLifecycleError("FIXTURE_RECORD_INVALID")
    try:
        parent = os.open(store.private, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            child = os.open(instance_id, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            try:
                descriptor = os.open(
                    name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=child
                )
                try:
                    view = memoryview(blob.content)
                    offset = 0
                    while offset < len(view):
                        written = os.write(descriptor, view[offset:])
                        if written <= 0:
                            raise OSError("short snapshot write")
                        offset += written
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
                os.fsync(child)
            finally:
                os.close(child)
        finally:
            os.close(parent)
    except OSError:
        raise FixtureLifecycleError("FIXTURE_RECORD_INVALID") from None
    _verify_snapshot(store, record)


def _verify_snapshot(store: FixtureStore, record: Mapping[str, object]) -> bytes:
    """Reopen the immutable snapshot and verify type, mode, size and digest."""
    name, size, digest = _snapshot_identity(record)
    instance_id = record.get("instance_id")
    if not isinstance(instance_id, str) or not _INSTANCE_ID.fullmatch(instance_id):
        raise FixtureLifecycleError("FIXTURE_RECORD_INVALID")
    try:
        parent = os.open(store.private, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            child = os.open(instance_id, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            try:
                descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=child)
                try:
                    metadata = os.fstat(descriptor)
                    if (
                        not stat.S_ISREG(metadata.st_mode)
                        or stat.S_IMODE(metadata.st_mode) & 0o077
                        or metadata.st_size != size
                    ):
                        raise FixtureLifecycleError("FIXTURE_RECORD_INVALID")
                    blocks = []
                    total = 0
                    while total <= size:
                        block = os.read(descriptor, min(65536, size + 1 - total))
                        if not block:
                            break
                        total += len(block)
                        if total > size:
                            raise FixtureLifecycleError("FIXTURE_RECORD_INVALID")
                        blocks.append(block)
                finally:
                    os.close(descriptor)
            finally:
                os.close(child)
        finally:
            os.close(parent)
    except FixtureLifecycleError:
        raise
    except OSError:
        raise FixtureLifecycleError("FIXTURE_RECORD_INVALID") from None
    content = b"".join(blocks)
    if len(content) != size or hashlib.sha256(content).hexdigest() != digest:
        raise FixtureLifecycleError("FIXTURE_RECORD_INVALID")
    source_pin = record.get("source_pin")
    if not isinstance(source_pin, Mapping):
        raise FixtureLifecycleError("FIXTURE_RECORD_INVALID")
    blob_oid = source_pin.get("blob_oid")
    if (
        not isinstance(blob_oid, str)
        or len(blob_oid) not in (40, 64)
        or _git_blob_oid(content, len(blob_oid)) != blob_oid
    ):
        raise FixtureLifecycleError("FIXTURE_RECORD_INVALID")
    return content


def _verify_effect_pins(store: FixtureStore, records: Sequence[dict]) -> None:
    """Revalidate every owned v2 snapshot before a provider/workload boundary."""
    for record in records:
        if _v2_owned_record(record):
            _verify_snapshot(store, record)


def _mark_operation_uncertain(
    store: FixtureStore, operation: dict, instances: Sequence[dict], code: str, phase: str
) -> None:
    error = _recorded_error(code, phase)
    operation["phase"] = FixturePhase.UNCERTAIN.value
    operation["error"] = error
    store.write_operation(operation)
    for record in instances:
        if (record.get("phase") == FixturePhase.CLEANED.value
            or record.get("cleanup") is not None):
            continue
        record["phase"] = FixturePhase.UNCERTAIN.value
        # UNCERTAIN records may not carry a cleanup disposition; a provider
        # outcome is only meaningful while local cleanup is still pending.
        record["cleanup"] = None
        record["error"] = _recorded_error(code, phase)
        store.write_instance(record)


def _unproven_scratch(store: FixtureStore, records: Sequence[dict]) -> bool:
    return any(_scratch_state(store, record) is _ScratchState.UNPROVEN for record in records)


def _retain_pending(store: FixtureStore, record: dict, code: str) -> None:
    """Keep durable pending intent and any proven provider outcome."""
    record["phase"] = FixturePhase.CLEANUP_PENDING.value
    record["error"] = _recorded_error(code, FixturePhase.CLEANUP_PENDING.value)
    store.write_instance(record)


def _uncertain_pending(store: FixtureStore, record: dict, code: str) -> None:
    """Stop with no provider outcome; only valid when no disposition exists."""
    record["phase"] = FixturePhase.UNCERTAIN.value
    record["cleanup"] = None
    record["error"] = _recorded_error(code, FixturePhase.CLEANUP_PENDING.value)
    store.write_instance(record)


def _finalize_cleanup(store: FixtureStore, record: dict) -> bool:
    """Remove scratch, then durably record CLEANED only after absence."""
    try:
        _remove_private_directory(store, record)
    except FixtureLifecycleError:
        _retain_pending(store, record, "FIXTURE_CLEANUP_FAILED")
        return False
    record["phase"] = FixturePhase.CLEANED.value
    store.write_instance(record)
    return True


def _cleanup_operation(
    *,
    store: FixtureStore,
    registry: FixtureRegistry,
    operation: dict,
    instances: Sequence[dict],
    workload_cleared: bool,
    error: dict | None,
) -> _CleanupReport:
    def quarantine_if_unproven() -> _CleanupReport | None:
        if not _unproven_scratch(store, instances):
            return None
        _mark_operation_uncertain(store, operation, instances, "FIXTURE_RECORD_INVALID", operation["phase"])
        return _CleanupReport(
            FixturePhase.UNCERTAIN.value, cleaned_instance_ids=list(cleaned),
            retained_instance_ids=[record["instance_id"] for record in instances
                                   if record["instance_id"] not in cleaned],
            code="FIXTURE_RECORD_INVALID",
        )

    if isinstance(operation, dict) and operation.get("schema") == SCHEMA_V2:
        try:
            _validate_fixture_set(operation, instances, store=store)
        except FixtureLifecycleError as exc:
            retained_ids: list[str] = []
            for record in instances:
                value = record.get("instance_id") if isinstance(record, Mapping) else None
                retained_ids.append(value if isinstance(value, str) else "unavailable")
            return _CleanupReport(
                FixturePhase.UNCERTAIN.value,
                retained_instance_ids=retained_ids,
                code=exc.code,
            )
    cleaned: list[str] = []
    quarantine = quarantine_if_unproven()
    if quarantine is not None:
        return quarantine
    if not workload_cleared:
        code = "FIXTURE_WORKLOAD_ACTIVE"
        _mark_operation_uncertain(store, operation, instances, code, FixturePhase.QUIESCING.value)
        return _CleanupReport(
            FixturePhase.UNCERTAIN.value,
            retained_instance_ids=[str(record.get("instance_id", "unavailable")) for record in instances],
            code=code,
        )
    operation["phase"] = FixturePhase.CLEANUP_PENDING.value
    if operation.get("error") is None and error is not None:
        operation["error"] = dict(error)
    store.write_operation(operation)
    retained: list[str] = []
    failure_code: str | None = None
    for record in sorted(instances, key=lambda item: item.get("sequence", 0), reverse=True):
        quarantine = quarantine_if_unproven()
        if quarantine is not None:
            return quarantine
        instance_id = record.get("instance_id")
        if not isinstance(instance_id, str):
            retained.append("unavailable")
            continue
        phase = record.get("phase")
        if phase == FixturePhase.CLEANED.value:
            if not _private_path_present(store, record):
                cleaned.append(instance_id)
                continue
            # A historical CLEANED record still owns scratch. Reopen only the
            # local-removal step; the validated provider outcome is preserved.
            record["phase"] = FixturePhase.CLEANUP_PENDING.value
            store.write_instance(record)
        elif phase == FixturePhase.UNCERTAIN.value:
            retained.append(instance_id)
            continue
        else:
            record["phase"] = FixturePhase.CLEANUP_PENDING.value
            store.write_instance(record)
        try:
            pinned = _validate_instance(
                record, expected_operation_id=operation["operation_id"], store=store, operation=operation
            )
        except FixtureLifecycleError as exc:
            _uncertain_pending(store, record, exc.code)
            retained.append(instance_id)
            failure_code = failure_code or exc.code
            continue
        if record.get("cleanup") is not None and not _private_path_present(store, record):
            # A durable provider outcome plus an absent proven scratch path is
            # the only remaining local-cleanup evidence. A crash after scratch
            # removal but before the final CLEANED write must not require the
            # already-removed snapshot or provoke a second provider effect.
            if _finalize_cleanup(store, record):
                cleaned.append(instance_id)
            else:
                retained.append(instance_id)
                failure_code = failure_code or "FIXTURE_CLEANUP_FAILED"
            continue
        if (
            _v2_owned_record(record)
            and phase == FixturePhase.INTENT.value
            and record.get("handle") is None
            and record.get("cleanup") is None
        ):
            # No v2 provider callback can precede PROVISIONING. An INTENT-only
            # crash therefore authorizes proven local scratch removal, never a
            # provider inspection or destructive reconciliation.
            record["cleanup"] = dict(_OWNED_ABSENT)
            record["phase"] = FixturePhase.CLEANUP_PENDING.value
            store.write_instance(record)
            if _finalize_cleanup(store, record):
                cleaned.append(instance_id)
            else:
                retained.append(instance_id)
                failure_code = failure_code or "FIXTURE_CLEANUP_FAILED"
            continue
        if pinned.ownership is FixtureOwnership.EXTERNAL:
            if record.get("cleanup") is None:
                record["cleanup"] = dict(_EXTERNAL_RELEASED)
                record["phase"] = FixturePhase.CLEANUP_PENDING.value
                store.write_instance(record)
            if _finalize_cleanup(store, record):
                cleaned.append(instance_id)
            else:
                retained.append(instance_id)
                failure_code = failure_code or "FIXTURE_CLEANUP_FAILED"
            continue
        try:
            provider = registry.provider_for(
                pinned.record["provider"], schema=pinned.record.get("schema", SCHEMA_V1)
            )
        except FixtureLifecycleError as exc:
            if record.get("cleanup") is None:
                _uncertain_pending(store, record, exc.code)
            else:
                _retain_pending(store, record, exc.code)
            retained.append(instance_id)
            failure_code = failure_code or exc.code
            continue
        if not pinned.context.trusted_root.is_dir():
            if record.get("cleanup") is None:
                _uncertain_pending(store, record, "FIXTURE_SOURCE_UNAVAILABLE")
            else:
                _retain_pending(store, record, "FIXTURE_SOURCE_UNAVAILABLE")
            retained.append(instance_id)
            failure_code = failure_code or "FIXTURE_SOURCE_UNAVAILABLE"
            continue
        try:
            _verify_effect_pins(store, (record,))
        except FixtureLifecycleError as exc:
            if record.get("cleanup") is None:
                _uncertain_pending(store, record, exc.code)
            else:
                _retain_pending(store, record, exc.code)
            retained.append(instance_id)
            failure_code = failure_code or exc.code
            continue
        status = _provider_call(
            _provider_status, provider, pinned.spec, pinned.context, code="FIXTURE_CLEANUP_UNCERTAIN"
        )
        quarantine = quarantine_if_unproven()
        if quarantine is not None:
            return quarantine
        if record.get("cleanup") is not None:
            # A completed provider outcome is retried only for local removal.
            # A conflicting present/unknown resource is a hard stop, never a
            # second destroy and never a false completion.
            if status != FixtureStatus.ABSENT.value:
                _retain_pending(
                    store, record,
                    "FIXTURE_CLEANUP_UNCERTAIN" if status == FixtureStatus.UNKNOWN.value
                    else "FIXTURE_CLEANUP_INCOMPLETE",
                )
                retained.append(instance_id)
                failure_code = failure_code or (
                    "FIXTURE_CLEANUP_UNCERTAIN" if status == FixtureStatus.UNKNOWN.value
                    else "FIXTURE_CLEANUP_INCOMPLETE"
                )
                continue
            if _finalize_cleanup(store, record):
                cleaned.append(instance_id)
            else:
                retained.append(instance_id)
                failure_code = failure_code or "FIXTURE_CLEANUP_FAILED"
            continue
        if status == FixtureStatus.UNKNOWN.value:
            _uncertain_pending(store, record, "FIXTURE_CLEANUP_UNCERTAIN")
            retained.append(instance_id)
            failure_code = failure_code or "FIXTURE_CLEANUP_UNCERTAIN"
            continue
        if status == FixtureStatus.ABSENT.value:
            record["cleanup"] = dict(_OWNED_ABSENT)
            record["phase"] = FixturePhase.CLEANUP_PENDING.value
            store.write_instance(record)
            if _finalize_cleanup(store, record):
                cleaned.append(instance_id)
            else:
                retained.append(instance_id)
                failure_code = failure_code or "FIXTURE_CLEANUP_FAILED"
            continue
        try:
            _verify_effect_pins(store, (record,))
            _provider_call(
                provider.destroy, pinned.spec, pinned.context, code="FIXTURE_CLEANUP_FAILED"
            )
        except FixtureLifecycleError:
            _retain_pending(store, record, "FIXTURE_CLEANUP_FAILED")
            retained.append(instance_id)
            failure_code = failure_code or "FIXTURE_CLEANUP_FAILED"
            continue
        quarantine = quarantine_if_unproven()
        if quarantine is not None:
            return quarantine
        final_status = _provider_call(
            _provider_status, provider, pinned.spec, pinned.context, code="FIXTURE_CLEANUP_UNCERTAIN"
        )
        if final_status == FixtureStatus.ABSENT.value:
            record["cleanup"] = dict(_OWNED_DESTROYED)
            record["phase"] = FixturePhase.CLEANUP_PENDING.value
            store.write_instance(record)
            if _finalize_cleanup(store, record):
                cleaned.append(instance_id)
            else:
                retained.append(instance_id)
                failure_code = failure_code or "FIXTURE_CLEANUP_FAILED"
        elif final_status == FixtureStatus.UNKNOWN.value:
            _uncertain_pending(store, record, "FIXTURE_CLEANUP_UNCERTAIN")
            retained.append(instance_id)
            failure_code = failure_code or "FIXTURE_CLEANUP_UNCERTAIN"
        else:
            _retain_pending(store, record, "FIXTURE_CLEANUP_INCOMPLETE")
            retained.append(instance_id)
            failure_code = failure_code or "FIXTURE_CLEANUP_INCOMPLETE"
    all_cleaned = all(record.get("phase") == FixturePhase.CLEANED.value for record in instances)
    scratch_absent = all(not _private_path_present(store, record) for record in instances)
    if any(record.get("phase") == FixturePhase.UNCERTAIN.value for record in instances):
        final_phase = FixturePhase.UNCERTAIN.value
    elif not all_cleaned or not scratch_absent:
        final_phase = FixturePhase.CLEANUP_PENDING.value
    else:
        final_phase = FixturePhase.CLEANED.value
    operation["phase"] = final_phase
    operation["cleanup"] = {
        "cleaned_instance_ids": list(cleaned),
        "retained_instance_ids": list(retained),
    }
    store.write_operation(operation)
    report_code: str | None = None
    if retained:
        report_code = (
            failure_code
            or (error or {}).get("code")
            or (operation.get("error") or {}).get("code")
            or "FIXTURE_CLEANUP_INCOMPLETE"
        )
    return _CleanupReport(final_phase, cleaned, retained, report_code)


# ---------------------------------------------------------------------------
# Manager
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FixtureWorkloadOutcome:
    """A completed workload boundary; only redacted evidence is exposed."""

    process: object | None
    redacted: dict


@dataclass(frozen=True)
class FixtureCodingOutcome:
    """One completed blocking coding launch with secret-free lifecycle evidence."""

    result: object
    process: object | None
    redacted: dict


class FixtureSession:
    """One prepared fixture set plus its internal workload-boundary seam.

    ``launch`` is synchronous: it starts and supervises the workload and
    returns its process identity when the workload finishes or is handed off.
    A crash leaves the durable ``LAUNCHING``/``ACTIVE`` evidence, and no
    recovery path invokes ``launch`` again.
    """

    def __init__(
        self,
        *,
        store: FixtureStore,
        registry: FixtureRegistry,
        clock: Callable[[], float],
        operation: dict | None,
        records: Sequence[dict],
        connections: Sequence[FixtureConnection],
    ):
        self._store = store
        self._registry = registry
        self._clock = clock
        self._operation = operation
        self._records = list(records)
        self._connections = tuple(connections)
        self._last_join: list[str] = []
        self._used = False
        self._snapshot: tuple[bytes, tuple[bytes, ...]] | None = None
        if operation is not None:
            self._snapshot = (
                _canonical_bytes(operation),
                tuple(_canonical_bytes(record) for record in self._records),
            )

    @property
    def operation_id(self) -> str | None:
        return None if self._operation is None else self._operation["operation_id"]

    @property
    def pr_id(self) -> str | None:
        return None if self._operation is None else self._operation["pr_id"]

    @property
    def stage(self) -> str | None:
        return None if self._operation is None else self._operation["stage"]

    @property
    def connections(self) -> tuple[FixtureConnection, ...]:
        return self._connections

    def redacted(self) -> dict:
        if self._operation is None:
            return {"operation_id": None, "fixtures": []}
        return self._store.redacted_operation(self._operation["operation_id"])

    def _phase(self) -> str:
        return FixturePhase.READY.value if self._operation is None else self._operation["phase"]

    def _write_operation(self) -> None:
        if self._operation is not None:
            self._store.write_operation(self._operation)

    def _set_phase(self, phase: FixturePhase) -> None:
        if self._operation is not None:
            self._operation["phase"] = phase.value
            self._write_operation()

    def _record_error(self, code: str, phase: str) -> dict:
        error = _recorded_error(code, phase)
        if self._operation is not None:
            self._operation["error"] = error
            self._write_operation()
        return error

    def _workload_timeout(self) -> int:
        timeouts = [
            record.get("context", {}).get("timeout_seconds", _DEFAULT_TIMEOUT_SECONDS)
            for record in self._records
        ]
        values = [value for value in timeouts if type(value) is int and 1 <= value <= 3600]
        return max(values) if values else _DEFAULT_TIMEOUT_SECONDS

    def _stale(self) -> FixtureLifecycleError:
        fields = self._error_fields()
        fields.pop("phase", None)
        return FixtureLifecycleError(
            "FIXTURE_SESSION_STALE: prepared READY evidence is no longer admissible", **fields
        )

    def _verify_session_ready(self, *, after_callback: bool = False) -> None:
        """Reject a used or stale session before any callback or provider effect."""
        try:
            runner_lock.require(self._store.state_dir)
        except runner_lock.RunnerLockError as exc:
            raise FixtureLifecycleError("FIXTURE_LOCK_REQUIRED: " + str(exc)) from None
        if self._operation is None:
            return
        if self._used and not after_callback:
            raise self._stale()
        try:
            try:
                scan = FixtureRecovery._scan_journal(self._store)
            except KeyboardInterrupt:
                raise
            except BaseException:
                raise self._stale() from None
            fresh = self._store.read_operation(self._operation["operation_id"])
            if fresh is None:
                raise self._stale()
            _validate_operation(fresh)
            if (
                scan.operations.get(self._operation["operation_id"]) != fresh
                or self._operation["operation_id"] in scan.affected
            ):
                raise self._stale()
            try:
                FixtureRecovery._ordered_instances(
                    fresh, scan.instances.get(fresh["operation_id"], [])
                )
            except FixtureRecordError:
                raise self._stale() from None
            expected_ids = self._operation["instance_ids"]
            if (
                fresh.get("phase") != FixturePhase.READY.value
                or fresh.get("workload") != {"launched": False, "process": None}
                or fresh.get("instance_ids") != expected_ids
            ):
                raise self._stale()
            fresh_records: list[dict] = []
            for sequence, instance_id in enumerate(expected_ids):
                record = self._store.read_instance(instance_id)
                if record is None:
                    raise self._stale()
                pinned = _validate_instance(
                    record,
                    expected_operation_id=fresh["operation_id"],
                    store=self._store,
                    operation=fresh,
                )
                if (
                    record.get("sequence") != sequence
                    or record.get("phase") != FixturePhase.READY.value
                    or pinned.handle is None
                ):
                    raise self._stale()
                fresh_records.append(record)
            _validate_fixture_set(fresh, fresh_records, store=self._store)
            if self._snapshot is None:
                raise self._stale()
            operation_bytes, record_bytes = self._snapshot
            if _canonical_bytes(fresh) != operation_bytes:
                raise self._stale()
            if tuple(_canonical_bytes(record) for record in fresh_records) != record_bytes:
                raise self._stale()
            if _unproven_scratch(self._store, fresh_records) or any(
                _scratch_state(self._store, record) is not _ScratchState.OWNED
                for record in fresh_records
            ):
                raise self._stale()
            _verify_effect_pins(self._store, fresh_records)
        except FixtureLifecycleError as exc:
            if exc.code == "FIXTURE_SESSION_STALE":
                raise
            raise self._stale() from None

    def _probe(self, observe: Callable[[object], object], identity: object) -> str:
        return _observe_workload(observe, identity)

    def _verify_ready_after_callback(self) -> None:
        self._verify_session_ready(after_callback=True)

    def _verify_after_admission(self) -> None:
        try:
            self._verify_ready_after_callback()
        except FixtureLifecycleError as exc:
            if exc.code == "FIXTURE_SESSION_STALE":
                fields = self._error_fields()
                fields.pop("phase", None)
                raise FixtureExecutionError(exc.code, **fields) from None
            raise

    @staticmethod
    def _probe_only(record: Mapping[str, object]) -> bool:
        isolation = record.get("isolation")
        return (
            record.get("schema") == SCHEMA_V2
            and isinstance(isolation, Mapping)
            and isolation.get("mode") == "probe-only"
        )

    def _verify_connection_namespaces(self) -> None:
        for record, connection in zip(self._records, self._connections):
            isolation = record.get("isolation")
            if not isinstance(isolation, Mapping) or isolation.get("mode") != "s3-bucket":
                continue
            export, expected = isolation.get("namespace_export"), record.get("namespace")
            environment = connection.environment
            if (
                not isinstance(export, str)
                or not isinstance(environment, Mapping)
                or environment.get(export) != expected
            ):
                raise FixtureExecutionError("FIXTURE_EXPORT_MISMATCH", **self._error_fields())

    def _verify_admissible(self) -> None:
        """One guarded pre-admission check shared by both workload entry points."""
        if any(self._probe_only(record) for record in self._records):
            raise FixtureExecutionError("FIXTURE_ADMISSION_FAILED", **self._error_fields())
        self._verify_connection_namespaces()

    def _quiesce_and_clean(
        self,
        *,
        identity: object | None,
        quiesce: Callable[[object, int], object | None],
        observe: Callable[[object], object],
        error: dict | None,
    ) -> str:
        self._set_phase(FixturePhase.QUIESCING)
        try:
            try:
                # The callback may terminate the workload, but its return value is
                # never process evidence. Only the original saved identity counts.
                quiesce(identity, self._workload_timeout())
            except (KeyboardInterrupt, SystemExit):
                raise
            except BaseException:
                pass
            status = self._probe(observe, identity)
        except (KeyboardInterrupt, SystemExit):
            if self._operation is not None:
                _mark_operation_uncertain(
                    self._store, self._operation, self._records, "FIXTURE_INTERRUPTED",
                    FixturePhase.QUIESCING.value,
                )
            raise
        if status != PROCESS_EXITED:
            code = "FIXTURE_WORKLOAD_ACTIVE" if status == PROCESS_ACTIVE else "FIXTURE_WORKLOAD_UNKNOWN"
            if self._operation is not None:
                _mark_operation_uncertain(
                    self._store, self._operation, self._records, code, FixturePhase.QUIESCING.value
                )
            return status
        if self._operation is not None:
            report = _cleanup_operation(
                store=self._store,
                registry=self._registry,
                operation=self._operation,
                instances=self._records,
                workload_cleared=True,
                error=error,
            )
            self._last_join = report.retained_instance_ids
        return PROCESS_EXITED

    def _retain_launch_failure(self, code: str) -> dict:
        error = _recorded_error(code, FixturePhase.QUIESCING.value)
        if self._operation is not None:
            _mark_operation_uncertain(
                self._store, self._operation, self._records, code, FixturePhase.QUIESCING.value
            )
        return error

    def _qualification_failure(self, exc: BaseException) -> None:
        """Clean a proven-owned fresh READY session before any admission.

        A native probe may report a private process group that is not proven
        absent. In that case the existing UNCERTAIN retention path is used:
        no provider cleanup and no CLEANED retry evidence is emitted.
        """
        if self._operation is not None:
            self._verify_ready_after_callback()
        if getattr(exc, "quiescent", None) is False:
            error = _recorded_error("FIXTURE_WORKLOAD_UNKNOWN", self._phase())
            if self._operation is not None:
                _mark_operation_uncertain(
                    self._store, self._operation, self._records,
                    error["code"], error["phase"],
                )
            raise self._preparation_failure(error, None) from None
        error = self._record_error(_qualification_failure_code(exc), self._phase())
        report = None
        if self._operation is not None:
            report = _cleanup_operation(
                store=self._store, registry=self._registry, operation=self._operation,
                instances=self._records, workload_cleared=True, error=error,
            )
        if report is not None and not report.cleaned:
            raise FixtureCleanupError("FIXTURE_CLEANUP_INCOMPLETE", **self._error_fields()) from None
        raise self._preparation_failure(error, report) from None

    def _preparation_failure(
        self, error: dict, report: _CleanupReport | None
    ) -> FixturePreparationError:
        evidence = {
            "pr_id": self.pr_id,
            "stage": self.stage,
            "operation_id": self.operation_id,
            "fixture_id": None,
            "provider": None,
            "phase": FixturePhase.READY.value,
            "code": error["code"],
            "cleanup_phase": None if report is None else report.phase,
            "cleaned_instance_ids": [] if report is None else list(report.cleaned_instance_ids),
            "retained_instance_ids": [] if report is None else list(report.retained_instance_ids),
        }
        fields = self._error_fields()
        fields.pop("phase", None)
        return FixturePreparationError(error["code"], evidence=evidence, **fields)

    def run_workload(
        self,
        *,
        qualify: Callable[[tuple[FixtureConnection, ...]], None],
        admit: Callable[[], None],
        launch: Callable[[], object | None],
        quiesce: Callable[[object | None, int], object | None],
        observe: Callable[[object], object] = process_status,
    ) -> FixtureWorkloadOutcome:
        """Qualify, admit once and run one workload boundary, then clean up."""
        if self._operation is not None:
            self._verify_session_ready()
            self._used = True
        try:
            self._verify_admissible()
            qualify(self._connections)
        except KeyboardInterrupt:
            if self._operation is not None:
                self._verify_ready_after_callback()
                _cleanup_operation(
                    store=self._store, registry=self._registry, operation=self._operation,
                    instances=self._records, workload_cleared=True,
                    error=self._record_error("FIXTURE_INTERRUPTED", self._phase()),
                )
            raise
        except BaseException as exc:
            self._qualification_failure(exc)
        if self._operation is not None:
            self._verify_ready_after_callback()
        try:
            admit()
        except KeyboardInterrupt:
            if self._operation is not None:
                self._verify_after_admission()
                _cleanup_operation(
                    store=self._store, registry=self._registry, operation=self._operation,
                    instances=self._records, workload_cleared=True,
                    error=self._record_error("FIXTURE_INTERRUPTED", self._phase()),
                )
            raise
        except BaseException:
            if self._operation is not None:
                self._verify_after_admission()
            error = self._record_error("FIXTURE_ADMISSION_FAILED", self._phase())
            if self._operation is not None:
                _cleanup_operation(
                    store=self._store, registry=self._registry, operation=self._operation,
                    instances=self._records, workload_cleared=True, error=error,
                )
            raise FixtureExecutionError(error["code"], **self._error_fields()) from None
        if self._operation is not None:
            self._verify_after_admission()
        self._set_phase(FixturePhase.LAUNCHING)
        try:
            identity = launch()
        except KeyboardInterrupt:
            self._retain_launch_failure("FIXTURE_INTERRUPTED")
            raise
        except BaseException:
            error = self._retain_launch_failure("FIXTURE_WORKLOAD_LAUNCH_FAILED")
            raise FixtureExecutionError(error["code"], **self._error_fields()) from None
        if self._operation is not None:
            try:
                identity = _process_identity(identity)
                prospective = dict(
                    self._operation, workload={"launched": True, "process": identity}
                )
                _fixture_record_bytes(_future_envelope(
                    prospective, instance_ids=self._operation["instance_ids"]
                ))
            except (FixtureLifecycleError, FixtureRecordError):
                error = self._retain_launch_failure("FIXTURE_PROCESS_IDENTITY_INVALID")
                raise FixtureExecutionError(error["code"], **self._error_fields()) from None
            self._operation["workload"] = {"launched": True, "process": identity}
            self._set_phase(FixturePhase.ACTIVE)
        status = self._quiesce_and_clean(
            identity=identity, quiesce=quiesce, observe=observe, error=None
        )
        if status != PROCESS_EXITED:
            error = _recorded_error(
                "FIXTURE_WORKLOAD_ACTIVE" if status == PROCESS_ACTIVE else "FIXTURE_WORKLOAD_UNKNOWN",
                FixturePhase.QUIESCING.value,
            )
            raise FixtureExecutionError(error["code"], **self._error_fields()) from None
        if self._last_join:
            raise FixtureCleanupError("FIXTURE_CLEANUP_INCOMPLETE", **self._error_fields()) from None
        return FixtureWorkloadOutcome(process=identity, redacted=self.redacted())

    @staticmethod
    def _pre_spawn_launch_failure(exc: BaseException) -> bool:
        # Only the adapter's typed pre-spawn marker is proof. Exception text,
        # causes and arbitrary attributes are never phase evidence.
        return isinstance(exc, CodingPreSpawnFailure)

    def run_coding(
        self,
        *,
        qualify: Callable[[tuple[FixtureConnection, ...]], None],
        admit: Callable[[], None],
        execute: Callable[[Callable[[int], None]], object],
        on_process_started: Callable[[int], None] | None = None,
        quiesce: Callable[[object | None, int], object | None] = lambda identity, timeout: None,
        observe: Callable[[object], object] = process_status,
    ) -> FixtureCodingOutcome:
        """Qualify, admit and run one blocking coding child, then clean up.

        The adapter callback supplies the real child PID immediately after
        spawn. A typed launch failure before any callback may clean READY
        resources. An exception after the callback is cleaned only after a
        proven exited process group; unknown or surviving identity retains the
        operation as uncertain. The original coding exception is re-raised.
        """
        if self._operation is not None:
            self._verify_session_ready()
            self._used = True
        try:
            self._verify_admissible()
            qualify(self._connections)
        except KeyboardInterrupt:
            if self._operation is not None:
                self._verify_ready_after_callback()
                _cleanup_operation(
                    store=self._store, registry=self._registry, operation=self._operation,
                    instances=self._records, workload_cleared=True,
                    error=self._record_error("FIXTURE_INTERRUPTED", self._phase()),
                )
            raise
        except BaseException as exc:
            self._qualification_failure(exc)
        if self._operation is not None:
            self._verify_ready_after_callback()
        try:
            admit()
        except KeyboardInterrupt:
            if self._operation is not None:
                self._verify_after_admission()
                _cleanup_operation(
                    store=self._store, registry=self._registry, operation=self._operation,
                    instances=self._records, workload_cleared=True,
                    error=self._record_error("FIXTURE_INTERRUPTED", self._phase()),
                )
            raise
        except BaseException:
            if self._operation is not None:
                self._verify_after_admission()
            error = self._record_error("FIXTURE_ADMISSION_FAILED", self._phase())
            if self._operation is not None:
                _cleanup_operation(
                    store=self._store, registry=self._registry, operation=self._operation,
                    instances=self._records, workload_cleared=True, error=error,
                )
            raise FixtureExecutionError(error["code"], **self._error_fields()) from None
        if self._operation is not None:
            self._verify_after_admission()
        self._set_phase(FixturePhase.LAUNCHING)
        captured: dict[str, object] = {"spawned": False, "identity": None, "result": None}

        def started(child_pid: int) -> None:
            identity = _process_identity(process_identity(child_pid))
            captured["identity"] = identity
            captured["spawned"] = True
            if on_process_started is not None:
                on_process_started(child_pid)

        try:
            outcome = execute(started)
            captured["result"] = outcome
        except KeyboardInterrupt:
            identity = captured["identity"]
            if captured["spawned"] and identity is not None and self._operation is not None:
                self._operation["workload"] = {"launched": True, "process": identity}
                self._set_phase(FixturePhase.ACTIVE)
                self._quiesce_and_clean(
                    identity=identity, quiesce=quiesce, observe=observe,
                    error=self._record_error("FIXTURE_INTERRUPTED", FixturePhase.QUIESCING.value),
                )
            else:
                self._retain_launch_failure("FIXTURE_INTERRUPTED")
            raise
        except BaseException as exc:
            identity = captured["identity"]
            if not captured["spawned"]:
                if self._pre_spawn_launch_failure(exc) and self._operation is not None:
                    error = self._record_error(
                        "FIXTURE_WORKLOAD_LAUNCH_FAILED", self._phase()
                    )
                    report = _cleanup_operation(
                        store=self._store, registry=self._registry, operation=self._operation,
                        instances=self._records, workload_cleared=True, error=error,
                    )
                    self._last_join = report.retained_instance_ids
                    if not report.cleaned:
                        raise FixtureCleanupError(
                            "FIXTURE_CLEANUP_INCOMPLETE", **self._error_fields()
                        ) from exc
                else:
                    self._retain_launch_failure("FIXTURE_WORKLOAD_UNKNOWN")
                raise
            if identity is None or self._operation is None:
                self._retain_launch_failure("FIXTURE_WORKLOAD_UNKNOWN")
                raise
            self._operation["workload"] = {"launched": True, "process": identity}
            self._set_phase(FixturePhase.ACTIVE)
            status = self._quiesce_and_clean(
                identity=identity, quiesce=quiesce, observe=observe,
                error=_recorded_error(
                    "FIXTURE_WORKLOAD_LAUNCH_FAILED", FixturePhase.QUIESCING.value
                ),
            )
            if status != PROCESS_EXITED:
                code = "FIXTURE_WORKLOAD_ACTIVE" if status == PROCESS_ACTIVE else "FIXTURE_WORKLOAD_UNKNOWN"
                raise FixtureExecutionError(code, **self._error_fields()) from exc
            if self._last_join:
                raise FixtureCleanupError("FIXTURE_CLEANUP_INCOMPLETE", **self._error_fields()) from exc
            raise
        identity = captured["identity"]
        if identity is None:
            self._retain_launch_failure("FIXTURE_PROCESS_IDENTITY_INVALID")
            raise FixtureExecutionError(
                "FIXTURE_PROCESS_IDENTITY_INVALID", **self._error_fields()
            )
        if self._operation is not None:
            self._operation["workload"] = {"launched": True, "process": identity}
            self._set_phase(FixturePhase.ACTIVE)
            status = self._quiesce_and_clean(
                identity=identity, quiesce=quiesce, observe=observe, error=None
            )
            if status != PROCESS_EXITED:
                code = "FIXTURE_WORKLOAD_ACTIVE" if status == PROCESS_ACTIVE else "FIXTURE_WORKLOAD_UNKNOWN"
                raise FixtureExecutionError(code, **self._error_fields())
            if self._last_join:
                raise FixtureCleanupError("FIXTURE_CLEANUP_INCOMPLETE", **self._error_fields())
        return FixtureCodingOutcome(
            result=captured["result"], process=identity, redacted=self.redacted()
        )

    def abort(self) -> None:
        """Close a prepared session without launching a workload."""
        if self._operation is None:
            return
        self._verify_session_ready()
        self._used = True
        error = self._record_error("FIXTURE_OPERATION_ABORTED", self._phase())
        report = _cleanup_operation(
            store=self._store, registry=self._registry, operation=self._operation,
            instances=self._records, workload_cleared=True, error=error,
        )
        if not report.cleaned:
            raise FixtureCleanupError("FIXTURE_CLEANUP_INCOMPLETE", **self._error_fields()) from None

    def _error_fields(self) -> dict:
        if self._operation is None:
            return {}
        return {
            "operation_id": self._operation["operation_id"],
            "pr_id": self._operation["pr_id"],
            "stage": self._operation["stage"],
            "phase": self._operation["phase"],
        }


class FixtureManager:
    """Resolve, prepare and journal one internal fixture set per Step Attempt."""

    def __init__(
        self,
        *,
        state_dir: Path,
        registry: FixtureRegistry,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.store = FixtureStore(state_dir)
        self.registry = registry
        self.clock = clock

    # -- preparation ---------------------------------------------------------

    def _resolve(
        self,
        *,
        operation_id: str,
        pr_id: str,
        stage: str,
        fixture_ids: Sequence[str],
        specs: Mapping[str, FixtureSpec],
        trusted_root: Path,
        source_revision: str,
        schema: str = SCHEMA_V1,
    ) -> tuple[list[tuple[str, FixtureSpec, FixtureOwnership]], Path, str]:
        if not isinstance(operation_id, str) or not _SAFE_TOKEN.fullmatch(operation_id):
            raise FixtureLifecycleError("FIXTURE_CONFIG_INVALID: operation identity is invalid")
        if not isinstance(pr_id, str) or not _SAFE_TOKEN.fullmatch(pr_id):
            raise FixtureLifecycleError("FIXTURE_CONFIG_INVALID: PR identity is invalid", operation_id=operation_id)
        if not isinstance(stage, str) or stage not in WORKFLOW_STAGES:
            raise FixtureLifecycleError("FIXTURE_CONFIG_INVALID: stage is not executable", operation_id=operation_id)
        if not isinstance(trusted_root, Path) or not trusted_root.is_absolute() or not trusted_root.is_dir():
            raise FixtureLifecycleError(
                "FIXTURE_SOURCE_INVALID: trusted root is not an available absolute directory",
                pr_id=pr_id, stage=stage, operation_id=operation_id,
            )
        if not isinstance(source_revision, str) or not _SAFE_TOKEN.fullmatch(source_revision):
            raise FixtureLifecycleError(
                "FIXTURE_SOURCE_INVALID: trusted source revision is invalid",
                pr_id=pr_id, stage=stage, operation_id=operation_id,
            )
        if isinstance(fixture_ids, (str, bytes)) or not isinstance(fixture_ids, Sequence):
            raise FixtureLifecycleError(
                "FIXTURE_CONFIG_INVALID: fixture requirements must be an ordered list",
                pr_id=pr_id, stage=stage, operation_id=operation_id,
            )
        if not isinstance(specs, Mapping):
            raise FixtureLifecycleError(
                "FIXTURE_CONFIG_INVALID: fixture specs must be a mapping",
                pr_id=pr_id, stage=stage, operation_id=operation_id,
            )
        selected: list[tuple[str, FixtureSpec, FixtureOwnership]] = []
        seen: set[str] = set()
        declared: list[tuple[str, FixtureSpec]] = []
        for raw_id in fixture_ids:
            try:
                fixture_id = validate_fixture_id(raw_id)
            except FixtureSpecError:
                raise FixtureLifecycleError(
                    "FIXTURE_CONFIG_INVALID: fixture requirement identity is invalid",
                    pr_id=pr_id, stage=stage, operation_id=operation_id,
                ) from None
            if fixture_id in seen:
                raise FixtureLifecycleError(
                    "FIXTURE_CONFIG_INVALID: duplicate fixture requirement",
                    pr_id=pr_id, stage=stage, fixture_id=fixture_id, operation_id=operation_id,
                )
            seen.add(fixture_id)
            spec = specs.get(fixture_id)
            if not isinstance(spec, FixtureSpec) or spec.fixture_id != fixture_id:
                raise FixtureLifecycleError(
                    "FIXTURE_CONFIG_INVALID: fixture definition is missing",
                    pr_id=pr_id, stage=stage, fixture_id=fixture_id, operation_id=operation_id,
                )
            declared.append((fixture_id, spec))
        # Every selected constructed spec is round-tripped through the existing
        # declaration parser before allocation, reconciliation or journal writes.
        validated: list[tuple[str, FixtureSpec]] = []
        for fixture_id, spec in declared:
            invalid = FixtureLifecycleError(
                "FIXTURE_CONFIG_INVALID: fixture definition is invalid",
                pr_id=pr_id, stage=stage, fixture_id=fixture_id, operation_id=operation_id,
            )
            if not all(
                _has_only_string_keys(part) for part in (spec.settings, spec.readiness, spec.exports)
            ):
                raise invalid
            try:
                restored = _restore_spec(_spec_snapshot(spec))
            except FixtureLifecycleError:
                raise invalid from None
            if restored.fixture_id != fixture_id or restored.provider != spec.provider:
                raise invalid
            validated.append((fixture_id, restored))
        export_owner: dict[str, str] = {}
        for fixture_id, spec in validated:
            try:
                self.registry.provider_for(spec.provider, schema=schema)
            except FixtureLifecycleError:
                raise FixtureLifecycleError(
                    "FIXTURE_PROVIDER_UNAVAILABLE: fixture provider is not registered",
                    pr_id=pr_id, stage=stage, fixture_id=fixture_id,
                    provider=spec.provider, operation_id=operation_id,
                ) from None
            ownership = _ownership_for(spec)
            if ownership is FixtureOwnership.OPERATOR:
                raise FixtureLifecycleError(
                    "FIXTURE_OWNERSHIP_INVALID: workflow attempts cannot own OPERATOR fixtures",
                    pr_id=pr_id, stage=stage, fixture_id=fixture_id, operation_id=operation_id,
                )
            for export in spec.exports:
                if export in export_owner:
                    raise FixtureLifecycleError(
                        "FIXTURE_CONFIG_INVALID: fixture export names collide",
                        pr_id=pr_id, stage=stage, fixture_id=fixture_id, operation_id=operation_id,
                    )
                export_owner[export] = fixture_id
            selected.append((fixture_id, spec, ownership))
        return selected, trusted_root, source_revision

    def prepare(
        self,
        *,
        operation_id: str,
        pr_id: str,
        stage: str,
        fixture_ids: Sequence[str],
        specs: Mapping[str, FixtureSpec],
        trusted_root: Path,
        source_revision: str,
    ) -> FixtureSession:
        selected, trusted_root, source_revision = self._resolve(
            operation_id=operation_id, pr_id=pr_id, stage=stage, fixture_ids=fixture_ids,
            specs=specs, trusted_root=trusted_root, source_revision=source_revision,
        )
        trusted_root = Path(os.path.abspath(trusted_root))
        if not selected:
            return FixtureSession(
                store=self.store, registry=self.registry, clock=self.clock,
                operation=None, records=(), connections=(),
            )
        self.store.require_runner_lock()
        if self.store.read_operation(operation_id) is not None:
            raise FixtureLifecycleError(
                "FIXTURE_OPERATION_EXISTS: operation is already journaled",
                pr_id=pr_id, stage=stage, operation_id=operation_id,
            )
        outstanding = FixtureRecovery(
            store=self.store, registry=self.registry, clock=self.clock
        ).reconcile()
        retained = [result for result in outstanding if not result.cleaned]
        if retained:
            raise FixturePreparationError(
                "FIXTURE_RECOVERY_REQUIRED: an earlier fixture operation is not reconciled",
                pr_id=pr_id, stage=stage, operation_id=operation_id,
                phase=retained[0].phase,
                evidence={
                    "pr_id": pr_id, "stage": stage, "operation_id": operation_id,
                    "phase": retained[0].phase, "code": retained[0].code or "FIXTURE_RECOVERY_REQUIRED",
                    "fixture_id": None, "provider": None, "cleanup_phase": retained[0].phase,
                },
            )
        source = _source_record(trusted_root, source_revision)
        records: list[dict] = []
        reserved: set[str] = set()
        operation: dict = {
            "schema": SCHEMA,
            "operation_id": operation_id,
            "pr_id": pr_id,
            "stage": stage,
            "trusted_source": source,
            "instance_ids": [],
            "phase": FixturePhase.INTENT.value,
            "workload": {"launched": False, "process": None},
            "error": None,
        }
        for sequence, (fixture_id, spec, ownership) in enumerate(selected):
            instance_id = self.store.new_instance_id(reserved)
            reserved.add(instance_id)
            private_directory = self.store.private / instance_id
            snapshot = _spec_snapshot(spec)
            records.append({
                "schema": SCHEMA,
                "operation_id": operation_id,
                "pr_id": pr_id,
                "stage": stage,
                "sequence": sequence,
                "fixture_id": fixture_id,
                "provider": spec.provider,
                "instance_id": instance_id,
                "ownership": ownership.value,
                "spec": snapshot,
                "spec_sha256": _sha256(snapshot),
                "trusted_source": dict(source),
                "context": {
                    "instance_id": instance_id,
                    "ownership": ownership.value,
                    "trusted_root": str(trusted_root),
                    "private_directory": str(private_directory),
                    "timeout_seconds": spec.startup_timeout_seconds,
                },
                "phase": FixturePhase.INTENT.value,
                "handle": None,
                "error": None,
                "cleanup": None,
            })
            operation["instance_ids"].append(instance_id)
        # Admit the complete selection before the first intent. Later fixed
        # fields fit even when every ID appears in both cleanup lists.
        try:
            _fixture_record_bytes(operation)
            _fixture_record_bytes(_future_envelope(
                operation, instance_ids=operation["instance_ids"]
            ))
            for record in records:
                _fixture_record_bytes(record)
                _fixture_record_bytes(_future_envelope(
                    record, ownership=FixtureOwnership(record["ownership"])
                ))
        except FixtureRecordError:
            raise FixtureLifecycleError(
                "FIXTURE_CONFIG_INVALID", pr_id=pr_id, stage=stage,
                operation_id=operation_id,
            ) from None
        # All intents are durable before scratch creation or provider effects.
        self.store.write_operation(operation)
        for record in records:
            self.store.write_instance(record)
        for record in records:
            try:
                self.store.private_directory(operation_id, record["instance_id"])
            except (OSError, FixtureLifecycleError) as exc:
                # A failed creation never adopts a present path, even if its
                # bytes happen to resemble a valid marker.
                if (isinstance(exc, FileExistsError)
                    or _scratch_state(self.store, record) is not _ScratchState.ABSENT
                    or _unproven_scratch(self.store, records)):
                    try:
                        _mark_operation_uncertain(
                            self.store, operation, records, "FIXTURE_RECORD_INVALID", FixturePhase.INTENT.value
                        )
                    except OSError:
                        raise _record_error("lifecycle failure evidence could not be saved") from None
                    raise FixturePreparationError(
                        "FIXTURE_RECORD_INVALID", pr_id=pr_id, stage=stage,
                        operation_id=operation_id, fixture_id=record["fixture_id"],
                        provider=record["provider"], phase=FixturePhase.INTENT.value,
                        evidence={
                            "pr_id": pr_id, "stage": stage, "operation_id": operation_id,
                            "fixture_id": record["fixture_id"], "provider": record["provider"],
                            "phase": FixturePhase.INTENT.value, "code": "FIXTURE_RECORD_INVALID",
                            "cleanup_phase": FixturePhase.UNCERTAIN.value,
                            "cleaned_instance_ids": [], "retained_instance_ids": list(operation["instance_ids"]),
                        },
                    ) from None
                error = FixtureLifecycleError(
                    "FIXTURE_RECORD_INVALID", pr_id=pr_id, stage=stage,
                    operation_id=operation_id, fixture_id=record["fixture_id"],
                    provider=record["provider"], phase=FixturePhase.INTENT.value,
                )
                if not self._selected_scratch_owned(records):
                    raise self._quarantine_preparation(operation, records, record) from None
                try:
                    raise self._fail_preparation(operation, records, record, error) from None
                except OSError:
                    raise _record_error("lifecycle failure evidence could not be saved") from None
        connections: list[FixtureConnection] = []
        for record in records:
            try:
                connections.append(self._provision(operation, records, record))
            except KeyboardInterrupt:
                if not self._selected_scratch_owned(records):
                    raise self._quarantine_preparation(operation, records, record) from None
                error = FixtureLifecycleError(
                    "FIXTURE_INTERRUPTED", pr_id=pr_id, stage=stage,
                    fixture_id=record["fixture_id"], provider=record["provider"],
                    phase=record["phase"], operation_id=operation_id,
                )
                self._fail_preparation(operation, records, record, error)
                raise
            except FixtureLifecycleError as exc:
                if not self._selected_scratch_owned(records):
                    raise self._quarantine_preparation(operation, records, record) from None
                error = FixtureLifecycleError(
                    exc.code, pr_id=pr_id, stage=stage,
                    fixture_id=record["fixture_id"], provider=record["provider"],
                    phase=exc.phase or record["phase"], operation_id=operation_id,
                )
                raise self._fail_preparation(operation, records, record, error) from None
        if not self._selected_scratch_owned(records):
            raise self._quarantine_preparation(operation, records, records[-1]) from None
        operation["phase"] = FixturePhase.READY.value
        self.store.write_operation(operation)
        return FixtureSession(
            store=self.store, registry=self.registry, clock=self.clock,
            operation=operation, records=records, connections=connections,
        )

    def _existing_namespaces(self) -> set[str]:
        namespaces: set[str] = set()
        for path in self.store.instance_paths():
            record = self.store._read_document(path)
            if record is None or record.get("schema") != SCHEMA_V2:
                continue
            namespace = record.get("namespace")
            if isinstance(namespace, str):
                namespaces.add(namespace)
        return namespaces

    @staticmethod
    def _allocate_namespace(instance_id: str) -> str:
        if not isinstance(instance_id, str) or not _INSTANCE_ID.fullmatch(instance_id):
            raise FixtureLifecycleError("FIXTURE_IDENTITY_MISMATCH")
        return _namespace_for(instance_id)

    def _v2_attestation(
        self,
        *,
        attestor: object,
        allocator: object,
        selection: TrustedSourceSelection,
        blob: SourceBlob,
        spec: FixtureSpec,
        operation_id: str,
        fixture_id: str,
        instance_id: str,
        purpose: str,
    ) -> tuple[dict, dict, dict, str, dict, str]:
        source_pin = blob.pin()
        snapshot = {
            "name": blob.content_sha256 + ".blob",
            "size": blob.size,
            "content_sha256": blob.content_sha256,
        }
        try:
            topology = validate_topology_record(
                attestor.attest(TopologyRequest(  # type: ignore[attr-defined]
                    selection=selection, source_pin=source_pin, snapshot=snapshot, spec=spec,
                    operation_id=operation_id, fixture_id=fixture_id, instance_id=instance_id,
                    purpose=purpose,
                )),
                spec=spec,
            )
            topology_digest = canonical_digest(topology)
            binding = validate_binding_record(
                allocator.allocate(BindingRequest(  # type: ignore[attr-defined]
                    topology=topology, topology_digest=topology_digest, source_pin=source_pin,
                    spec=spec, operation_id=operation_id, fixture_id=fixture_id,
                    instance_id=instance_id, purpose=purpose,
                )),
                topology=topology, topology_digest=topology_digest,
                operation_id=operation_id, fixture_id=fixture_id, instance_id=instance_id,
            )
            binding_digest = canonical_digest(binding)
        except KeyboardInterrupt:
            raise
        except BaseException:
            raise FixtureLifecycleError(
                "FIXTURE_ADMISSION_FAILED: trusted topology or binding attestation is invalid",
                operation_id=operation_id, fixture_id=fixture_id, provider=spec.provider,
            ) from None
        return source_pin, snapshot, topology, topology_digest, binding, binding_digest

    def prepare_v2(
        self,
        *,
        operation_id: str,
        pr_id: str,
        stage: str,
        fixture_ids: Sequence[str],
        specs: Mapping[str, FixtureSpec],
        selection: TrustedSourceSelection,
        attestor: object | None = None,
        allocator: object | None = None,
        purpose: str = OPERATION_PURPOSE,
        ambient: Mapping[str, str] | None = None,
    ) -> FixtureSession:
        """Prepare concrete v2 evidence from an explicit trusted Git commit.

        ``ambient`` is an explicit snapshot used only by a concrete external
        provider; when omitted the current process environment is read once.
        This is an internal seam. It adds no public fixture execution path.
        """
        if purpose != OPERATION_PURPOSE:
            raise FixtureLifecycleError(
                "FIXTURE_CONFIG_INVALID: unsupported operation purpose",
                pr_id=pr_id, stage=stage, operation_id=operation_id,
            )
        try:
            selection = validate_selection(selection)
        except FixtureSourceError as exc:
            raise FixtureLifecycleError(
                f"{exc.code}: {exc.detail}", pr_id=pr_id, stage=stage, operation_id=operation_id,
            ) from None
        selected, _root, _revision = self._resolve(
            operation_id=operation_id, pr_id=pr_id, stage=stage, fixture_ids=fixture_ids,
            specs=specs, trusted_root=selection.repository_root,
            source_revision=selection.commit, schema=SCHEMA_V2,
        )
        if not selected:
            return FixtureSession(
                store=self.store, registry=self.registry, clock=self.clock,
                operation=None, records=(), connections=(),
            )
        owned = any(spec.provider == "podman-compose" for _fixture_id, spec, _ownership in selected)
        if owned and (
            not callable(getattr(attestor, "attest", None))
            or not callable(getattr(allocator, "allocate", None))
        ):
            raise FixtureLifecycleError(
                "FIXTURE_CONFIG_INVALID: a trusted topology attestor and binding allocator are required",
                pr_id=pr_id, stage=stage, operation_id=operation_id,
            )
        for fixture_id, spec, _ownership in selected:
            if spec.provider == "external":
                if spec.isolation is None:
                    raise FixtureLifecycleError(
                        "FIXTURE_CONFIG_INVALID: concrete external admission requires an explicit isolation policy",
                        pr_id=pr_id, stage=stage, fixture_id=fixture_id, operation_id=operation_id,
                    )
                if spec.isolation.mode != "s3-bucket":
                    raise FixtureLifecycleError(
                        "FIXTURE_CONFIG_INVALID: probe-only isolation is not eligible for workflow execution",
                        pr_id=pr_id, stage=stage, fixture_id=fixture_id, operation_id=operation_id,
                    )
        self.store.require_runner_lock()
        if self.store.read_operation(operation_id) is not None:
            raise FixtureLifecycleError(
                "FIXTURE_OPERATION_EXISTS: operation is already journaled",
                pr_id=pr_id, stage=stage, operation_id=operation_id,
            )
        outstanding = FixtureRecovery(
            store=self.store, registry=self.registry, clock=self.clock
        ).reconcile()
        retained = [result for result in outstanding if not result.cleaned]
        if retained:
            raise FixturePreparationError(
                "FIXTURE_RECOVERY_REQUIRED: an earlier fixture operation is not reconciled",
                pr_id=pr_id, stage=stage, operation_id=operation_id,
                phase=retained[0].phase,
                evidence={
                    "pr_id": pr_id, "stage": stage, "operation_id": operation_id,
                    "phase": retained[0].phase, "code": retained[0].code or "FIXTURE_RECOVERY_REQUIRED",
                    "fixture_id": None, "provider": None, "cleanup_phase": retained[0].phase,
                },
            )
        concrete_external = "external" in self.registry.v2_only() and any(
            spec.provider == "external" for _fixture_id, spec, _ownership in selected
        )
        ambient_snapshot: Mapping[str, str] | None = None
        if concrete_external:
            try:
                ambient_snapshot = _ambient_snapshot(selected, ambient)
            except FixtureLifecycleError as exc:
                raise FixtureLifecycleError(
                    exc.code, pr_id=pr_id, stage=stage, operation_id=operation_id
                ) from None
        blobs: dict[str, SourceBlob] = {}
        for _fixture_id, spec, _ownership in selected:
            if spec.provider != "podman-compose":
                continue
            try:
                blobs[spec.fixture_id] = read_trusted_blob(selection, spec.settings["compose_file"])
            except FixtureSourceError as exc:
                raise FixtureLifecycleError(
                    f"{exc.code}: {exc.detail}", pr_id=pr_id, stage=stage,
                    fixture_id=spec.fixture_id, provider=spec.provider,
                    operation_id=operation_id,
                ) from None
        operation: dict = {
            "schema": SCHEMA_V2,
            "operation_id": operation_id,
            "pr_id": pr_id,
            "stage": stage,
            "purpose": OPERATION_PURPOSE,
            "trusted_selection": _selection_record(selection),
            "instance_ids": [],
            "phase": FixturePhase.INTENT.value,
            "workload": {"launched": False, "process": None},
            "error": None,
        }
        records: list[dict] = []
        reserved: set[str] = set()
        existing_namespaces = self._existing_namespaces()
        allocated_namespaces: set[str] = set()
        resolved_views: dict[str, FixtureResolvedInputs] = {}
        for sequence, (fixture_id, spec, ownership) in enumerate(selected):
            instance_id = self.store.new_instance_id(reserved)
            reserved.add(instance_id)
            source_pin = snapshot = topology = None
            topology_digest = binding = binding_digest = None
            isolation_record = namespace = None
            if spec.provider == "podman-compose":
                assert attestor is not None and allocator is not None
                source_pin, snapshot, topology, topology_digest, binding, binding_digest = (
                    self._v2_attestation(
                        attestor=attestor, allocator=allocator, selection=selection,
                        blob=blobs[fixture_id], spec=spec, operation_id=operation_id,
                        fixture_id=fixture_id, instance_id=instance_id, purpose=OPERATION_PURPOSE,
                    )
                )
            else:
                assert spec.isolation is not None and spec.isolation.mode == "s3-bucket"
                isolation_record = spec.isolation.as_record()
                namespace = self._allocate_namespace(instance_id)
                if (
                    not _NAMESPACE.fullmatch(namespace)
                    or namespace != _namespace_for(instance_id)
                    or namespace in existing_namespaces
                    or namespace in allocated_namespaces
                ):
                    raise FixtureLifecycleError(
                        "FIXTURE_IDENTITY_MISMATCH: allocated namespace is not unique",
                        pr_id=pr_id, stage=stage, fixture_id=fixture_id, operation_id=operation_id,
                    )
                allocated_namespaces.add(namespace)
            if concrete_external and spec.provider == "external":
                assert ambient_snapshot is not None
                try:
                    resolved_views[instance_id] = _resolve_fixture_inputs(
                        spec, ambient_snapshot, namespace
                    )
                except FixtureLifecycleError as exc:
                    raise FixtureLifecycleError(
                        exc.code, pr_id=pr_id, stage=stage, fixture_id=fixture_id,
                        provider=spec.provider, operation_id=operation_id,
                    ) from None
            spec_snapshot = _spec_snapshot(spec)
            records.append({
                "schema": SCHEMA_V2,
                "operation_id": operation_id,
                "pr_id": pr_id,
                "stage": stage,
                "sequence": sequence,
                "fixture_id": fixture_id,
                "provider": spec.provider,
                "instance_id": instance_id,
                "ownership": ownership.value,
                "spec": spec_snapshot,
                "spec_sha256": _sha256(spec_snapshot),
                "purpose": OPERATION_PURPOSE,
                "trusted_selection": _selection_record(selection),
                "source_pin": source_pin,
                "snapshot": snapshot,
                "isolation": isolation_record,
                "namespace": namespace,
                "topology": topology,
                "topology_digest": topology_digest,
                "binding": binding,
                "binding_digest": binding_digest,
                "context": {
                    "instance_id": instance_id,
                    "ownership": ownership.value,
                    "trusted_root": str(selection.repository_root),
                    "private_directory": str(self.store.private / instance_id),
                    "timeout_seconds": spec.startup_timeout_seconds,
                },
                "phase": FixturePhase.INTENT.value,
                "handle": None,
                "error": None,
                "cleanup": None,
            })
            operation["instance_ids"].append(instance_id)
        try:
            _validate_fixture_set(operation, records, store=self.store)
        except FixtureLifecycleError:
            raise FixtureLifecycleError(
                "FIXTURE_ADMISSION_FAILED: owned fixture allocations are not unique",
                pr_id=pr_id, stage=stage, operation_id=operation_id,
            ) from None
        try:
            _fixture_record_bytes(operation)
            _fixture_record_bytes(_future_envelope(
                operation, instance_ids=operation["instance_ids"]
            ))
            for record in records:
                _fixture_record_bytes(record)
                _fixture_record_bytes(_future_envelope(
                    record, ownership=FixtureOwnership(record["ownership"])
                ))
        except FixtureRecordError:
            raise FixtureLifecycleError(
                "FIXTURE_CONFIG_INVALID", pr_id=pr_id, stage=stage, operation_id=operation_id,
            ) from None
        self.store.write_operation(operation)
        for record in records:
            self.store.write_instance(record)
        for record in records:
            try:
                self.store.private_directory(operation_id, record["instance_id"])
            except (OSError, FixtureLifecycleError) as exc:
                if (isinstance(exc, FileExistsError)
                    or _scratch_state(self.store, record) is not _ScratchState.ABSENT
                    or _unproven_scratch(self.store, records)):
                    try:
                        _mark_operation_uncertain(
                            self.store, operation, records, "FIXTURE_RECORD_INVALID", FixturePhase.INTENT.value
                        )
                    except OSError:
                        raise _record_error("lifecycle failure evidence could not be saved") from None
                    raise FixturePreparationError(
                        "FIXTURE_RECORD_INVALID", pr_id=pr_id, stage=stage,
                        operation_id=operation_id, fixture_id=record["fixture_id"],
                        provider=record["provider"], phase=FixturePhase.INTENT.value,
                        evidence={
                            "pr_id": pr_id, "stage": stage, "operation_id": operation_id,
                            "fixture_id": record["fixture_id"], "provider": record["provider"],
                            "phase": FixturePhase.INTENT.value, "code": "FIXTURE_RECORD_INVALID",
                            "cleanup_phase": FixturePhase.UNCERTAIN.value,
                            "cleaned_instance_ids": [], "retained_instance_ids": list(operation["instance_ids"]),
                        },
                    ) from None
                error = FixtureLifecycleError(
                    "FIXTURE_RECORD_INVALID", pr_id=pr_id, stage=stage,
                    operation_id=operation_id, fixture_id=record["fixture_id"],
                    provider=record["provider"], phase=FixturePhase.INTENT.value,
                )
                if not self._selected_scratch_owned(records):
                    raise self._quarantine_preparation(operation, records, record) from None
                try:
                    raise self._fail_preparation(operation, records, record, error) from None
                except OSError:
                    raise _record_error("lifecycle failure evidence could not be saved") from None
        for record in records:
            if not _v2_owned_record(record):
                continue
            try:
                _publish_snapshot(self.store, record, blobs[record["fixture_id"]])
            except (FixtureLifecycleError, OSError) as exc:
                if not self._selected_scratch_owned(records):
                    raise self._quarantine_preparation(operation, records, record) from None
                code = exc.code if isinstance(exc, FixtureLifecycleError) else "FIXTURE_RECORD_INVALID"
                error = FixtureLifecycleError(
                    code, pr_id=pr_id, stage=stage, fixture_id=record["fixture_id"],
                    provider=record["provider"], phase=FixturePhase.INTENT.value,
                    operation_id=operation_id,
                )
                raise self._fail_preparation(operation, records, record, error) from None
        try:
            _verify_effect_pins(self.store, records)
        except FixtureLifecycleError as exc:
            if not self._selected_scratch_owned(records):
                raise self._quarantine_preparation(operation, records, records[-1]) from None
            error = FixtureLifecycleError(
                exc.code, pr_id=pr_id, stage=stage, fixture_id=records[-1]["fixture_id"],
                provider=records[-1]["provider"], phase=FixturePhase.INTENT.value,
                operation_id=operation_id,
            )
            raise self._fail_preparation(operation, records, records[-1], error) from None
        connections: list[FixtureConnection] = []
        for record in records:
            try:
                connections.append(self._provision(
                    operation, records, record,
                    resolved_inputs=resolved_views.get(record["instance_id"]),
                ))
            except KeyboardInterrupt:
                if not self._selected_scratch_owned(records):
                    raise self._quarantine_preparation(operation, records, record) from None
                error = FixtureLifecycleError(
                    "FIXTURE_INTERRUPTED", pr_id=pr_id, stage=stage,
                    fixture_id=record["fixture_id"], provider=record["provider"],
                    phase=record["phase"], operation_id=operation_id,
                )
                self._fail_preparation(operation, records, record, error)
                raise
            except FixtureLifecycleError as exc:
                if not self._selected_scratch_owned(records):
                    raise self._quarantine_preparation(operation, records, record) from None
                error = FixtureLifecycleError(
                    exc.code, pr_id=pr_id, stage=stage, fixture_id=record["fixture_id"],
                    provider=record["provider"], phase=exc.phase or record["phase"],
                    operation_id=operation_id,
                )
                raise self._fail_preparation(operation, records, record, error) from None
        if not self._selected_scratch_owned(records):
            raise self._quarantine_preparation(operation, records, records[-1]) from None
        operation["phase"] = FixturePhase.READY.value
        self.store.write_operation(operation)
        return FixtureSession(
            store=self.store, registry=self.registry, clock=self.clock,
            operation=operation, records=records, connections=connections,
        )

    def _remaining(self, deadline: float) -> int:
        remaining = deadline - self.clock()
        if remaining <= 0:
            raise FixtureLifecycleError("FIXTURE_TIMEOUT")
        return max(1, int(math.ceil(remaining)))

    def _check_deadline(self, deadline: float) -> None:
        if self.clock() >= deadline:
            raise FixtureLifecycleError("FIXTURE_TIMEOUT")

    def _context(
        self,
        record: dict,
        timeout_seconds: int,
        *,
        resolved_inputs: FixtureResolvedInputs | None = None,
        startup_deadline: float | None = None,
    ) -> FixtureContext:
        if record.get("schema") != SCHEMA_V2:
            return FixtureContext(
                instance_id=record["instance_id"],
                ownership=FixtureOwnership(record["ownership"]),
                trusted_root=Path(record["context"]["trusted_root"]),
                private_directory=Path(record["context"]["private_directory"]),
                timeout_seconds=timeout_seconds,
            )
        owned_readiness, owned_exports = _owned_declaration_pins(record)
        return FixtureContext(
            instance_id=record["instance_id"],
            ownership=FixtureOwnership(record["ownership"]),
            trusted_root=Path(record["context"]["trusted_root"]),
            private_directory=Path(record["context"]["private_directory"]),
            timeout_seconds=timeout_seconds,
            purpose=record["purpose"],
            selection=_selection_from_record(record["trusted_selection"]),
            source_pin=_pinned_mapping(record["source_pin"]),
            snapshot=_pinned_mapping(record["snapshot"]),
            topology=_pinned_mapping(record["topology"]),
            topology_digest=record["topology_digest"],
            binding=_pinned_mapping(record["binding"]),
            binding_digest=record["binding_digest"],
            namespace=record["namespace"],
            resolved_inputs=resolved_inputs,
            owned_readiness=owned_readiness,
            owned_exports=owned_exports,
            startup_deadline=startup_deadline,
        )

    def _matches_handle(self, handle: object, record: dict) -> TypeGuard[FixtureHandle]:
        return (
            type(handle) is FixtureHandle
            and type(handle.fixture_id) is str
            and type(handle.provider) is str
            and type(handle.instance_id) is str
            and handle.fixture_id == record["fixture_id"]
            and handle.provider == record["provider"]
            and handle.instance_id == record["instance_id"]
            and handle.ownership is FixtureOwnership(record["ownership"])
            and type(handle.resource_ids) is tuple
            and all(type(item) is str and bool(item) for item in handle.resource_ids)
        )

    def _check_exports(
        self,
        connection: object,
        spec: FixtureSpec,
        resolved_inputs: FixtureResolvedInputs | None = None,
    ) -> FixtureConnection:
        try:
            if not isinstance(connection, FixtureConnection):
                raise FixtureLifecycleError("FIXTURE_EXPORT_MISMATCH")
            environment = connection.environment
            if not isinstance(environment, Mapping):
                raise FixtureLifecycleError("FIXTURE_EXPORT_MISMATCH")
            copied: dict[str, str] = {}
            for key in environment:
                if (type(key) is not str or key not in spec.exports
                    or key in copied or len(copied) >= len(spec.exports)):
                    raise FixtureLifecycleError("FIXTURE_EXPORT_MISMATCH")
                value = environment[key]
                if not isinstance(value, str):
                    raise FixtureLifecycleError("FIXTURE_EXPORT_MISMATCH")
                copied_value = str.__str__(value)
                if type(copied_value) is not str or not copied_value:
                    raise FixtureLifecycleError("FIXTURE_EXPORT_MISMATCH")
                copied[key] = copied_value
            if copied.keys() != spec.exports.keys():
                raise FixtureLifecycleError("FIXTURE_EXPORT_MISMATCH")
            if resolved_inputs is not None:
                expected = resolved_inputs.exports
                if set(copied) != set(expected) or any(
                    copied[name] != expected[name] for name in copied
                ):
                    raise FixtureLifecycleError("FIXTURE_EXPORT_MISMATCH")
            return FixtureConnection(MappingProxyType(copied))
        except KeyboardInterrupt:
            raise
        except BaseException:
            raise FixtureLifecycleError("FIXTURE_EXPORT_MISMATCH") from None

    @staticmethod
    def _check_namespace(connection: FixtureConnection, record: dict) -> None:
        isolation = record.get("isolation")
        if record.get("schema") != SCHEMA_V2 or not isinstance(isolation, Mapping):
            return
        if isolation.get("mode") != "s3-bucket":
            return
        export = isolation.get("namespace_export")
        if (
            not isinstance(export, str)
            or connection.environment.get(export) != record.get("namespace")
        ):
            raise FixtureLifecycleError("FIXTURE_EXPORT_MISMATCH")

    def _selected_scratch_owned(self, records: Sequence[dict]) -> bool:
        states = tuple(_scratch_state(self.store, record) for record in records)
        return all(state is _ScratchState.OWNED for state in states)

    def _quarantine_preparation(
        self, operation: dict, records: Sequence[dict], record: dict
    ) -> FixturePreparationError:
        phase = record["phase"]
        try:
            _mark_operation_uncertain(
                self.store, operation, records, "FIXTURE_RECORD_INVALID", phase
            )
        except OSError:
            raise _record_error("lifecycle failure evidence could not be saved") from None
        evidence = {
            "pr_id": operation["pr_id"], "stage": operation["stage"],
            "operation_id": operation["operation_id"],
            "fixture_id": record["fixture_id"], "provider": record["provider"],
            "phase": phase, "code": "FIXTURE_RECORD_INVALID",
            "cleanup_phase": FixturePhase.UNCERTAIN.value,
            "cleaned_instance_ids": [],
            "retained_instance_ids": list(operation["instance_ids"]),
        }
        return FixturePreparationError("FIXTURE_RECORD_INVALID", evidence=evidence, **{
            key: evidence[key] for key in (
                "pr_id", "stage", "operation_id", "fixture_id", "provider", "phase"
            )
        })

    def _guard_provider_call(
        self, records: Sequence[dict], function: Callable, *args: object, code: str
    ) -> object:
        if not self._selected_scratch_owned(records):
            raise FixtureLifecycleError("FIXTURE_RECORD_INVALID")
        try:
            _verify_effect_pins(self.store, records)
        except FixtureLifecycleError:
            raise FixtureLifecycleError("FIXTURE_RECORD_INVALID") from None
        try:
            return _provider_call(function, *args, code=code)
        finally:
            if not self._selected_scratch_owned(records):
                raise FixtureLifecycleError("FIXTURE_RECORD_INVALID") from None
            try:
                _verify_effect_pins(self.store, records)
            except FixtureLifecycleError:
                raise FixtureLifecycleError("FIXTURE_RECORD_INVALID") from None

    def _provision(
        self,
        operation: dict,
        records: Sequence[dict],
        record: dict,
        *,
        resolved_inputs: FixtureResolvedInputs | None = None,
    ) -> FixtureConnection:
        fixture_id, provider_name = record["fixture_id"], record["provider"]
        try:
            pinned = _validate_instance(
                record, expected_operation_id=operation["operation_id"], store=self.store, operation=operation
            )
        except FixtureLifecycleError as exc:
            raise FixtureLifecycleError(
                exc.code, fixture_id=fixture_id, provider=provider_name, phase=record["phase"]
            ) from None
        spec = pinned.spec
        provider = self.registry.provider_for(
            provider_name, schema=record.get("schema", SCHEMA_V1)
        )
        if _v2_owned_record(record):
            _verify_snapshot(self.store, record)
        deadline = self.clock() + spec.startup_timeout_seconds
        record["phase"] = FixturePhase.PROVISIONING.value
        record["error"] = None
        self.store.write_instance(record)
        try:
            self._guard_provider_call(records, provider.validate, spec, code="FIXTURE_VALIDATION_FAILED")
            self._check_deadline(deadline)
            context = self._context(
                record, self._remaining(deadline), resolved_inputs=resolved_inputs,
                startup_deadline=deadline,
            )
            handle = self._guard_provider_call(
                records,
                provider.provision, spec, context, code="FIXTURE_PROVISION_FAILED"
            )
            self._check_deadline(deadline)
            if not self._matches_handle(handle, record):
                raise FixtureLifecycleError("FIXTURE_IDENTITY_MISMATCH")
            handle_record = _handle_record(handle)
            prospective = dict(record, handle=handle_record)
            _fixture_record_bytes(_future_envelope(
                prospective, ownership=FixtureOwnership(record["ownership"])
            ))
            record["handle"] = handle_record
            record["phase"] = FixturePhase.PROVISIONED.value
            self.store.write_instance(record)
            context = self._context(
                record, self._remaining(deadline), resolved_inputs=resolved_inputs,
                startup_deadline=deadline,
            )
            connection = self._guard_provider_call(
                records,
                provider.await_ready, handle, context, code="FIXTURE_READINESS_FAILED"
            )
            self._check_deadline(deadline)
            connection = self._check_exports(connection, spec, resolved_inputs)
            self._check_namespace(connection, record)
            self._check_deadline(deadline)
        except FixtureLifecycleError as exc:
            raise FixtureLifecycleError(
                exc.code, fixture_id=fixture_id, provider=provider_name, phase=record["phase"]
            ) from None
        if not self._selected_scratch_owned(records):
            raise FixtureLifecycleError("FIXTURE_RECORD_INVALID")
        self._check_deadline(deadline)
        record["phase"] = FixturePhase.READY.value
        self.store.write_instance(record)
        self._check_deadline(deadline)
        return connection

    def _fail_preparation(
        self, operation: dict, records: Sequence[dict], record: dict, error: FixtureLifecycleError
    ) -> FixturePreparationError:
        recorded = _recorded_error(error.code, error.phase or record["phase"])
        record["error"] = recorded
        self.store.write_instance(record)
        operation["error"] = recorded
        self.store.write_operation(operation)
        report = _cleanup_operation(
            store=self.store, registry=self.registry, operation=operation,
            instances=records, workload_cleared=True, error=recorded,
        )
        evidence = {
            "pr_id": operation["pr_id"],
            "stage": operation["stage"],
            "operation_id": operation["operation_id"],
            "fixture_id": record["fixture_id"],
            "provider": record["provider"],
            "phase": recorded["phase"],
            "code": error.code,
            "cleanup_phase": report.phase,
            "cleaned_instance_ids": list(report.cleaned_instance_ids),
            "retained_instance_ids": list(report.retained_instance_ids),
        }
        return FixturePreparationError(error.code, evidence=evidence, **{
            key: evidence[key] for key in ("pr_id", "stage", "operation_id", "fixture_id", "provider", "phase")
        })


# ---------------------------------------------------------------------------
# Recovery
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FixtureRecoveryResult:
    """Redacted reconciliation evidence for one journaled operation."""

    operation_id: str | None
    phase: str
    code: str | None
    cleaned: bool
    cleaned_instance_ids: tuple[str, ...] = ()
    retained_instance_ids: tuple[str, ...] = ()


def _validated_instance_ids(operation: object) -> tuple[str, ...]:
    """Return displayable IDs only from a fully validated operation record."""
    if not isinstance(operation, dict):
        return ()
    try:
        _validate_operation(operation)
    except FixtureLifecycleError:
        return ()
    return tuple(operation["instance_ids"])


def _canonical_instance_ids(values: Iterable[object] | None) -> tuple[str, ...]:
    """Return only canonical instance identities from the given candidates."""
    if values is None or isinstance(values, (str, bytes)):
        return ()
    return tuple(item for item in values if isinstance(item, str) and _INSTANCE_ID.fullmatch(item))


@dataclass
class _RecoveryScan:
    """Read-only pre-scan of canonical and displaced journal records."""

    operations: dict[str, dict] = field(default_factory=dict)
    instances: dict[str, list[dict]] = field(default_factory=dict)
    affected: dict[str, set[str]] = field(default_factory=dict)
    path_embedded: dict[Path, str | None] = field(default_factory=dict)
    anomalies: list[FixtureRecoveryResult] = field(default_factory=list)

    def affect(self, operation_id: str, *instance_ids: str) -> None:
        retained = self.affected.setdefault(operation_id, set())
        retained.update(_canonical_instance_ids(instance_ids))


class FixtureRecovery:
    """Reconcile the private journal under the existing runner lock."""

    def __init__(
        self,
        *,
        store: FixtureStore,
        registry: FixtureRegistry,
        clock: Callable[[], float] = time.monotonic,
        observe: Callable[[object], object] = process_status,
    ):
        self.store = store
        self.registry = registry
        self.clock = clock
        self.observe = observe

    @staticmethod
    def _valid_operation_id(value: object) -> bool:
        return isinstance(value, str) and bool(value) and bool(_SAFE_TOKEN.fullmatch(value))

    @staticmethod
    def _scan_journal(store: FixtureStore) -> _RecoveryScan:
        """Read every record before deciding any effect.

        Embedded identities are bound to their canonical paths here. A
        displaced or duplicate claim quarantines every operation it can be
        associated with, including the operation that would have occupied the
        record's expected filename. No observer or provider is reachable from
        this method.
        """
        scan = _RecoveryScan()
        operation_docs: list[tuple[Path, dict | None, str | None]] = []
        instance_docs: list[tuple[Path, dict | None, str | None]] = []
        try:
            for path in store.operation_paths():
                try:
                    record = store._scan_document(path)
                except _FixtureDirectoryError:
                    raise
                except FixtureLifecycleError as exc:
                    operation_docs.append((path, None, exc.code))
                else:
                    operation_docs.append((path, record, None))
            for path in store.instance_paths():
                try:
                    record = store._scan_document(path)
                except _FixtureDirectoryError:
                    raise
                except FixtureLifecycleError as exc:
                    instance_docs.append((path, None, exc.code))
                else:
                    instance_docs.append((path, record, None))
        except OSError:
            raise _record_error("lifecycle journal could not be scanned") from None

        op_claims: dict[str, list[Path]] = {}
        canonical_operations: dict[str, dict] = {}
        operation_instance_ids: dict[str, set[str]] = {}
        for path, record, read_error in operation_docs:
            if record is None:
                scan.path_embedded[path] = None
                scan.anomalies.append(FixtureRecoveryResult(
                    None, FixturePhase.UNCERTAIN.value, read_error or "FIXTURE_RECORD_INVALID", False
                ))
                continue
            embedded = record.get("operation_id")
            if not FixtureRecovery._valid_operation_id(embedded):
                scan.path_embedded[path] = None
                scan.anomalies.append(FixtureRecoveryResult(
                    None, FixturePhase.UNCERTAIN.value, "FIXTURE_RECORD_INVALID", False
                ))
                continue
            assert isinstance(embedded, str)
            scan.path_embedded[path] = embedded
            try:
                canonical_path = store.operation_path(embedded)
            except FixtureLifecycleError:
                scan.anomalies.append(FixtureRecoveryResult(
                    None, FixturePhase.UNCERTAIN.value, "FIXTURE_RECORD_INVALID", False
                ))
                continue
            op_claims.setdefault(embedded, []).append(path)
            if canonical_path == path:
                canonical_operations[embedded] = record
                identifiers = record.get("instance_ids")
                if isinstance(identifiers, list):
                    operation_instance_ids[embedded] = {
                        item for item in identifiers if isinstance(item, str) and _INSTANCE_ID.fullmatch(item)
                    }
        for identifier, paths in op_claims.items():
            canonical_path = store.operation_path(identifier)
            if len(paths) > 1 or any(path != canonical_path for path in paths):
                # Quarantine the association even when the operation's list is
                # not valid enough to display any retained identity.
                scan.affect(identifier, *_validated_instance_ids(canonical_operations.get(identifier)))
        scan.operations = canonical_operations

        instance_claims: dict[str, list[Path]] = {}
        canonical_instances: dict[str, dict] = {}
        for path, record, read_error in instance_docs:
            filename_id = path.stem if _INSTANCE_ID.fullmatch(path.stem) else None
            if record is None:
                scan.anomalies.append(FixtureRecoveryResult(
                    None, FixturePhase.UNCERTAIN.value, read_error or "FIXTURE_RECORD_INVALID", False
                ))
                if filename_id is not None:
                    for operation_id, identifiers in operation_instance_ids.items():
                        if filename_id in identifiers:
                            scan.affect(operation_id, filename_id)
                continue
            embedded_id = record.get("instance_id")
            embedded_operation = record.get("operation_id")
            instance_canonical_path: Path | None = None
            if isinstance(embedded_id, str) and _INSTANCE_ID.fullmatch(embedded_id):
                instance_canonical_path = store.instance_path(embedded_id)
                instance_claims.setdefault(embedded_id, []).append(path)
            displaced = instance_canonical_path != path or filename_id != embedded_id
            if displaced:
                affected_operations: set[str] = set()
                if FixtureRecovery._valid_operation_id(embedded_operation):
                    assert isinstance(embedded_operation, str)
                    affected_operations.add(embedded_operation)
                for operation_id, identifiers in operation_instance_ids.items():
                    if (filename_id is not None and filename_id in identifiers) or (
                        isinstance(embedded_id, str) and embedded_id in identifiers
                    ):
                        affected_operations.add(operation_id)
                retained_ids = _canonical_instance_ids((filename_id, embedded_id))
                if affected_operations:
                    for operation_id in affected_operations:
                        scan.affect(operation_id, *retained_ids)
                else:
                    scan.anomalies.append(FixtureRecoveryResult(
                        None, FixturePhase.UNCERTAIN.value, "FIXTURE_RECORD_INVALID", False,
                        retained_instance_ids=retained_ids,
                    ))
                continue
            canonical_instances[str(embedded_id)] = record
        for identifier, paths in instance_claims.items():
            if len(paths) <= 1:
                continue
            for operation_id, identifiers in operation_instance_ids.items():
                if identifier in identifiers:
                    scan.affect(operation_id, identifier)
            for record in canonical_instances.values():
                if record.get("instance_id") == identifier and FixtureRecovery._valid_operation_id(
                    record.get("operation_id")
                ):
                    scan.affect(record["operation_id"], identifier)
            canonical_instances.pop(identifier, None)
        for record in canonical_instances.values():
            instance_operation_id = record.get("operation_id")
            if not FixtureRecovery._valid_operation_id(instance_operation_id):
                scan.anomalies.append(FixtureRecoveryResult(
                    None, FixturePhase.UNCERTAIN.value, "FIXTURE_RECORD_INVALID", False,
                    retained_instance_ids=_canonical_instance_ids((record.get("instance_id"),)),
                ))
                continue
            assert isinstance(instance_operation_id, str)
            scan.instances.setdefault(instance_operation_id, []).append(record)
        return scan

    def _affected_result(self, operation_id: str, scan: _RecoveryScan) -> FixtureRecoveryResult:
        retained = set(_canonical_instance_ids(scan.affected.get(operation_id, ())))
        # Association with a malformed record does not make an unvalidated
        # operation list displayable; only independently validated evidence is.
        retained.update(_validated_instance_ids(scan.operations.get(operation_id)))
        for record in scan.instances.get(operation_id, ()):
            retained.update(_canonical_instance_ids((record.get("instance_id"),)))
        return FixtureRecoveryResult(
            operation_id, FixturePhase.UNCERTAIN.value, "FIXTURE_RECORD_INVALID", False,
            retained_instance_ids=tuple(sorted(retained)),
        )

    def reconcile(
        self,
        *,
        operation_id: str | None = None,
        pr_id: str | None = None,
        stage: str | None = None,
        quiesce: Callable[[object | None, int], object | None] | None = None,
    ) -> tuple[FixtureRecoveryResult, ...]:
        self.store.require_runner_lock()
        scan = self._scan_journal(self.store)
        if operation_id is not None:
            if not self._valid_operation_id(operation_id):
                raise FixtureLifecycleError(
                    "FIXTURE_OPERATION_NOT_FOUND", operation_id=operation_id
                )
            target_path = self.store.operation_path(operation_id)
            if target_path in scan.path_embedded:
                embedded = scan.path_embedded[target_path]
                if embedded != operation_id:
                    scan.affect(operation_id)
                    if embedded is not None:
                        scan.affect(embedded)
            if operation_id in scan.affected:
                return (self._affected_result(operation_id, scan),)
            operation = scan.operations.get(operation_id)
            if operation is None:
                raise FixtureLifecycleError(
                    "FIXTURE_OPERATION_NOT_FOUND", operation_id=operation_id
                )
            return (self._reconcile_operation(
                operation, scan.instances.get(operation_id, []), quiesce
            ),)

        results: list[FixtureRecoveryResult] = list(scan.anomalies)
        for identifier in sorted(scan.affected):
            # Identity anomalies are global safety evidence; PR/stage filters
            # must not make a displaced record disappear.
            results.append(self._affected_result(identifier, scan))
        for identifier in sorted(scan.operations):
            if identifier in scan.affected:
                continue
            operation = scan.operations[identifier]
            if pr_id is not None and operation.get("pr_id") != pr_id:
                continue
            if stage is not None and operation.get("stage") != stage:
                continue
            results.append(self._reconcile_operation(
                operation, scan.instances.get(identifier, []), quiesce
            ))
        for identifier in sorted(set(scan.instances) - set(scan.operations) - set(scan.affected)):
            records = scan.instances[identifier]
            if pr_id is not None and any(record.get("pr_id") != pr_id for record in records):
                continue
            if stage is not None and any(record.get("stage") != stage for record in records):
                continue
            results.append(FixtureRecoveryResult(
                identifier, FixturePhase.UNCERTAIN.value, "FIXTURE_RECORD_INVALID", False,
                retained_instance_ids=_canonical_instance_ids(
                    tuple(record.get("instance_id") for record in records)
                ),
            ))
        return tuple(results)

    def _probe(self, identity: object) -> str:
        return _observe_workload(self.observe, identity)

    def _mark_uncertain(self, operation: dict, code: str) -> None:
        phase = str(operation.get("phase", FixturePhase.UNCERTAIN.value))
        operation["phase"] = FixturePhase.UNCERTAIN.value
        operation["error"] = _recorded_error(code, phase)
        self.store.write_operation(operation)

    def _retain_cleaned_repair(
        self, operation: dict, records: Sequence[dict], code: str
    ) -> None:
        """Downgrade historical CLEANED records without reporting completion.

        The provider outcome and scratch path stay intact so a later safe retry
        can finish local removal, but the operation is visibly pending rather
        than falsely completed.
        """
        error = _recorded_error(code, FixturePhase.CLEANED.value)
        operation["phase"] = FixturePhase.CLEANUP_PENDING.value
        if operation.get("error") is None:
            operation["error"] = error
        self.store.write_operation(operation)
        for record in records:
            if record.get("phase") != FixturePhase.CLEANED.value:
                continue
            record["phase"] = FixturePhase.CLEANUP_PENDING.value
            record["error"] = dict(error)
            self.store.write_instance(record)

    def _reconcile_operation(
        self,
        operation: dict,
        records: Sequence[dict],
        quiesce: Callable[[object | None, int], object | None] | None,
    ) -> FixtureRecoveryResult:
        identifier = operation.get("operation_id") if isinstance(operation.get("operation_id"), str) else None
        try:
            _validate_operation(operation)
        except FixtureLifecycleError as exc:
            return FixtureRecoveryResult(identifier, FixturePhase.UNCERTAIN.value, exc.code, False)
        phase = operation["phase"]
        try:
            pinned_records = _validate_fixture_set(operation, records, store=self.store)
            ordered = [pinned.record for pinned in pinned_records]
            for pinned in pinned_records:
                if pinned.ownership is FixtureOwnership.OPERATOR:
                    raise FixtureLifecycleError("FIXTURE_OWNERSHIP_INVALID")
        except FixtureLifecycleError as exc:
            # Invalid ordering/evidence is not rewritable. Retain the exact
            # operation and instance bytes and report fixed uncertain evidence;
            # only identities already validated in the operation are safe.
            return FixtureRecoveryResult(
                identifier, FixturePhase.UNCERTAIN.value, exc.code, False,
                retained_instance_ids=tuple(operation["instance_ids"]),
            )
        if operation.get("schema") == SCHEMA_V2:
            from .fixture_workflow import workflow_attempt_conflict

            conflict = workflow_attempt_conflict(self.store, operation, ordered)
            if conflict is not None:
                return FixtureRecoveryResult(
                    identifier, FixturePhase.UNCERTAIN.value, conflict, False,
                    retained_instance_ids=tuple(record["instance_id"] for record in ordered),
                )
        if _unproven_scratch(self.store, ordered):
            if (phase != FixturePhase.UNCERTAIN.value
                or (operation.get("error") or {}).get("code") != "FIXTURE_RECORD_INVALID"
                or any(record["phase"] not in (FixturePhase.UNCERTAIN.value, FixturePhase.CLEANED.value)
                       and record.get("cleanup") is None for record in ordered)):
                _mark_operation_uncertain(
                    self.store, operation, ordered, "FIXTURE_RECORD_INVALID", phase
                )
            return FixtureRecoveryResult(
                identifier, FixturePhase.UNCERTAIN.value, "FIXTURE_RECORD_INVALID", False,
                retained_instance_ids=tuple(record["instance_id"] for record in ordered),
            )
        launched = operation["workload"]["launched"]
        if phase == FixturePhase.UNCERTAIN.value:
            existing = (operation.get("error") or {}).get("code")
            return FixtureRecoveryResult(
                identifier, phase, existing, False,
                retained_instance_ids=tuple(record["instance_id"] for record in ordered),
            )
        if operation.get("schema") == SCHEMA_V2:
            from .fixture_workflow import (
                bindable_launch_identity,
                workflow_attempt_launched,
            )
            if phase == FixturePhase.READY.value:
                if workflow_attempt_launched(self.store, operation, ordered):
                    return FixtureRecoveryResult(
                        identifier, FixturePhase.UNCERTAIN.value, "FIXTURE_RECORD_INVALID", False,
                        retained_instance_ids=tuple(record["instance_id"] for record in ordered),
                    )
            if phase == FixturePhase.LAUNCHING.value:
                identity = bindable_launch_identity(self.store, operation, ordered)
                if identity is None:
                    # The launch callback may already have started a process
                    # before a matching durable binding existed. Never infer
                    # safe cleanup and never replay the launch; retain the
                    # durable pre-binding evidence.
                    return FixtureRecoveryResult(
                        identifier, phase, "FIXTURE_WORKLOAD_UNKNOWN", False,
                        retained_instance_ids=tuple(record["instance_id"] for record in ordered),
                    )
                # Persist the exact attempt-backed identity before any
                # inspection, quiescence or cleanup effect.
                operation["workload"] = {"launched": True, "process": identity}
                operation["phase"] = FixturePhase.ACTIVE.value
                self.store.write_operation(operation)
                phase = FixturePhase.ACTIVE.value
                launched = True
        elif phase == FixturePhase.LAUNCHING.value:
            return FixtureRecoveryResult(
                identifier, phase, "FIXTURE_WORKLOAD_UNKNOWN", False,
                retained_instance_ids=tuple(record["instance_id"] for record in ordered),
            )
        if phase == FixturePhase.CLEANED.value:
            retained = [record for record in ordered if record.get("phase") != FixturePhase.CLEANED.value]
            if retained:
                self._mark_uncertain(operation, "FIXTURE_RECORD_INVALID")
                return FixtureRecoveryResult(
                    identifier, FixturePhase.UNCERTAIN.value, "FIXTURE_RECORD_INVALID", False,
                    retained_instance_ids=tuple(record["instance_id"] for record in retained),
                )
            scratch = [record for record in ordered if _private_path_present(self.store, record)]
            if not scratch:
                return FixtureRecoveryResult(
                    identifier, phase, None, True,
                    cleaned_instance_ids=tuple(record["instance_id"] for record in ordered),
                )
            # Historical CLEANED evidence with residual scratch: never report
            # completion. Establish the original workload/provider outcome,
            # then retry only local removal without a second destroy.
            retained_scratch = tuple(record["instance_id"] for record in scratch)
            if launched:
                status = self._probe(operation["workload"]["process"])
                if status != PROCESS_EXITED:
                    code = "FIXTURE_WORKLOAD_ACTIVE" if status == PROCESS_ACTIVE else "FIXTURE_WORKLOAD_UNKNOWN"
                    self._retain_cleaned_repair(operation, scratch, code)
                    return FixtureRecoveryResult(
                        identifier, FixturePhase.CLEANUP_PENDING.value, code, False,
                        retained_instance_ids=retained_scratch,
                    )
            for record in scratch:
                if record.get("ownership") == FixtureOwnership.EXTERNAL.value:
                    continue
                try:
                    pinned = _validate_instance(
                        record, expected_operation_id=operation["operation_id"],
                        store=self.store, operation=operation,
                    )
                    provider = self.registry.provider_for(
                        pinned.record["provider"],
                        schema=pinned.record.get("schema", SCHEMA_V1),
                    )
                    _verify_effect_pins(self.store, (record,))
                except FixtureLifecycleError as exc:
                    self._retain_cleaned_repair(operation, scratch, exc.code)
                    return FixtureRecoveryResult(
                        identifier, FixturePhase.CLEANUP_PENDING.value, exc.code, False,
                        retained_instance_ids=retained_scratch,
                    )
                if not pinned.context.trusted_root.is_dir():
                    self._retain_cleaned_repair(operation, scratch, "FIXTURE_SOURCE_UNAVAILABLE")
                    return FixtureRecoveryResult(
                        identifier, FixturePhase.CLEANUP_PENDING.value, "FIXTURE_SOURCE_UNAVAILABLE", False,
                        retained_instance_ids=retained_scratch,
                    )
                scratch_status = _provider_call(
                    _provider_status, provider, pinned.spec, pinned.context,
                    code="FIXTURE_CLEANUP_UNCERTAIN",
                )
                if scratch_status != FixtureStatus.ABSENT.value:
                    code = (
                        "FIXTURE_CLEANUP_UNCERTAIN" if scratch_status == FixtureStatus.UNKNOWN.value
                        else "FIXTURE_CLEANUP_INCOMPLETE"
                    )
                    self._retain_cleaned_repair(operation, scratch, code)
                    return FixtureRecoveryResult(
                        identifier, FixturePhase.CLEANUP_PENDING.value, code, False,
                        retained_instance_ids=retained_scratch,
                    )
        if phase in (FixturePhase.ACTIVE.value, FixturePhase.QUIESCING.value, FixturePhase.CLEANUP_PENDING.value):
            identity = operation["workload"]["process"]
            needs_probe = phase != FixturePhase.CLEANUP_PENDING.value or launched or identity is not None
            if not needs_probe:
                status = PROCESS_EXITED
            else:
                if quiesce is not None and phase != FixturePhase.CLEANUP_PENDING.value and identity is not None:
                    try:
                        # Never substitute the callback return for the identity
                        # that was durably recorded before the workload ran.
                        quiesce(identity, self._timeout(ordered))
                    except (KeyboardInterrupt, SystemExit):
                        raise
                    except Exception:
                        return FixtureRecoveryResult(
                            identifier, phase, "FIXTURE_QUIESCE_FAILED", False,
                            retained_instance_ids=tuple(record["instance_id"] for record in ordered),
                        )
                status = self._probe(identity)
            if status != PROCESS_EXITED:
                code = "FIXTURE_WORKLOAD_ACTIVE" if status == PROCESS_ACTIVE else "FIXTURE_WORKLOAD_UNKNOWN"
                return FixtureRecoveryResult(
                    identifier, phase, code, False,
                    retained_instance_ids=tuple(record["instance_id"] for record in ordered),
                )
            if phase != FixturePhase.CLEANUP_PENDING.value:
                operation["phase"] = FixturePhase.QUIESCING.value
                self.store.write_operation(operation)
        report = _cleanup_operation(
            store=self.store,
            registry=self.registry,
            operation=operation,
            instances=ordered,
            workload_cleared=True,
            error=operation.get("error"),
        )
        result_code: str | None = None
        if report.phase != FixturePhase.CLEANED.value:
            result_code = report.code or (operation.get("error") or {}).get("code") or "FIXTURE_CLEANUP_INCOMPLETE"
        return FixtureRecoveryResult(
            identifier, report.phase, result_code, report.cleaned,
            tuple(report.cleaned_instance_ids), tuple(report.retained_instance_ids),
        )

    @staticmethod
    def _ordered_instances(operation: dict, records: Sequence[dict]) -> list[dict]:
        by_id: dict[str, dict] = {}
        for record in records:
            instance_id = record.get("instance_id") if isinstance(record, dict) else None
            if not isinstance(instance_id, str) or instance_id in by_id:
                raise _record_error("instance record identity is missing or duplicated")
            by_id[instance_id] = record
        expected = operation.get("instance_ids")
        if not isinstance(expected, list) or set(by_id) != set(expected) or len(by_id) != len(expected):
            raise _record_error("operation references a missing or foreign instance record")
        return [by_id[instance_id] for instance_id in expected]

    @staticmethod
    def _timeout(records: Sequence[dict]) -> int:
        values = [
            record.get("context", {}).get("timeout_seconds", _DEFAULT_TIMEOUT_SECONDS)
            for record in records
        ]
        checked = [value for value in values if type(value) is int and 1 <= value <= 3600]
        return max(checked) if checked else _DEFAULT_TIMEOUT_SECONDS
