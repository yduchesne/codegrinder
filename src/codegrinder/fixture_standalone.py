"""Standalone operator-owned fixture lifecycle (FIXTURE-05-B).

This module implements the separate, repo-wide standalone journal, strict
operation/instance decoders, operator lifecycle controller and safe
diagnostics. Public CLI execution remains gated until FIXTURE-06-C; the
controller here is the narrow internal seam used by deterministic tests and
that later admission.
"""
from __future__ import annotations

import fcntl
import hashlib
import math
import os
import secrets
import shlex
import stat
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TextIO

from . import runner_lock
from .fixture_attestation import (
    AttestationError,
    BindingRequest,
    TopologyRequest,
    canonical_digest,
    validate_binding_record,
    validate_topology_record,
)
from .fixture_coding import select_trusted_base
from .fixture_compose import RestrictedComposeCompiler, TrustedBindingAllocator
from .fixture_external import ExternalFixtureProvider
from .fixture_lifecycle import (
    STANDALONE_SCHEMA,
    FixtureLifecycleError,
    FixturePhase,
    FixtureRegistry,
    FixtureStore,
    _EXTERNAL_RELEASED,
    _OWNED_ABSENT,
    _OWNED_DESTROYED,
    _SAFE_ERROR_CODES,
    _SAFE_TOKEN,
    _INSTANCE_ID,
    _fixture_record_bytes,
    _future_envelope,
    _handle_record,
    _namespace_for,
    _owned_declaration_pins,
    _pinned_mapping,
    _provider_call,
    _provider_status,
    _recorded_error,
    _remove_private_directory,
    _restore_handle,
    _restore_spec,
    _scratch_state,
    _ScratchState,
    _selection_from_record,
    _selection_record,
    _sha256,
    _spec_snapshot,
    _validate_cleanup,
    _validate_error,
    _verify_snapshot,
    _private_path_present,
    _has_only_string_keys,
    _ambient_snapshot,
    _resolve_fixture_inputs,
)
from .fixture_podman import PodmanComposeFixtureProvider
from .fixture_provider import (
    FixtureConnection,
    FixtureContext,
    FixtureHandle,
    FixtureOwnership,
    FixtureResolvedInputs,
    FixtureSpec,
    FixtureStatus,
)
from .fixture_selection import FixtureSelectionError, normalize_cli_selection
from .fixture_source import (
    FixtureSourceError,
    TrustedSourceSelection,
    _path_line,
    _run_git,
    canonical_path,
    read_trusted_blob,
    validate_selection,
    validate_selection_record,
    validate_source_pin,
)
from .fixture_spec import FixtureSpecError, validate_fixture_id

PURPOSE_CHECK = "STANDALONE_CHECK"
PURPOSE_START = "STANDALONE_START"
PURPOSES = frozenset({PURPOSE_CHECK, PURPOSE_START})
_PROVIDER_NAMES = ("external", "podman-compose")


def _standalone_purpose(value: object) -> str | None:
    """Return a declared standalone purpose only for an exact string member."""
    if isinstance(value, str) and value in PURPOSES:
        return value
    return None


_STANDALONE_OPERATION_PHASES = frozenset({
    FixturePhase.INTENT.value,
    FixturePhase.READY.value,
    FixturePhase.CLEANUP_PENDING.value,
    FixturePhase.CLEANED.value,
    FixturePhase.UNCERTAIN.value,
})
_STANDALONE_INSTANCE_PHASES = frozenset({
    FixturePhase.INTENT.value,
    FixturePhase.PROVISIONING.value,
    FixturePhase.PROVISIONED.value,
    FixturePhase.READY.value,
    FixturePhase.CLEANUP_PENDING.value,
    FixturePhase.CLEANED.value,
    FixturePhase.UNCERTAIN.value,
})

_OPERATION_KEYS = frozenset({
    "schema", "operation_id", "purpose", "trusted_selection", "fixture_ids",
    "instance_ids", "phase", "error", "cleanup",
})
_INSTANCE_KEYS = frozenset({
    "schema", "operation_id", "sequence", "fixture_id", "provider", "instance_id",
    "ownership", "purpose", "spec", "spec_sha256", "trusted_selection",
    "source_pin", "snapshot", "topology", "topology_digest", "binding",
    "binding_digest", "isolation", "namespace", "context", "phase", "handle",
    "error", "cleanup",
})
_CONTEXT_KEYS = frozenset({
    "instance_id", "ownership", "trusted_root", "private_directory", "timeout_seconds",
})


def _fail(code: str, **fields: object) -> FixtureLifecycleError:
    return FixtureLifecycleError(code, **fields)  # type: ignore[arg-type]


def _record_error(reason: str = "record does not match the standalone schema") -> FixtureLifecycleError:
    return FixtureLifecycleError("FIXTURE_RECORD_INVALID: " + reason)


# ---------------------------------------------------------------------------
# Repo-wide standalone state root and private lease
# ---------------------------------------------------------------------------


def standalone_state_directory(repository: Path) -> Path:
    """Derive the repo-wide operator journal root from the canonical Git common dir."""
    if not isinstance(repository, Path):
        raise _fail("FIXTURE_SOURCE_INVALID")
    try:
        root = canonical_path(repository)
        if not root.is_dir():
            raise _fail("FIXTURE_SOURCE_UNAVAILABLE")
        raw = _path_line(_run_git(root, ["rev-parse", "--git-common-dir"]))
        common = Path(raw)
        if not common.is_absolute():
            common = root / common
        common = canonical_path(common)
    except FixtureSourceError as exc:
        raise _fail(f"{exc.code}: {exc.detail}") from None
    except FixtureLifecycleError:
        raise
    except (OSError, ValueError, UnicodeError):
        raise _fail("FIXTURE_SOURCE_UNAVAILABLE") from None
    home = Path(
        os.environ.get("XDG_STATE_HOME", str(Path.home() / ".local" / "state"))
    ).expanduser()
    key = hashlib.sha256(str(common).encode("utf-8")).hexdigest()[:20]
    return home / "codegrinder" / "standalone" / key


def _require_authority(store: FixtureStore) -> None:
    """Require a live standalone lease and a private, non-symlink root."""
    if getattr(store, "root_symlink", False):
        raise _fail("FIXTURE_LOCK_REQUIRED: standalone storage root is a symlink")
    try:
        FixtureStore._verify_directory(store.state_dir, create=False)
        for directory in (store.root, store.operations, store.instances, store.private):
            FixtureStore._verify_directory(directory, create=False)
    except FixtureLifecycleError:
        raise _fail("FIXTURE_LOCK_REQUIRED: standalone storage root is unsafe or unavailable") from None
    try:
        runner_lock.require(store.state_dir)
    except runner_lock.RunnerLockError as exc:
        raise _fail("FIXTURE_LOCK_REQUIRED: " + str(exc)) from None


@contextmanager
def standalone_runner(folder: Path):
    """Acquire the distinct standalone ``runner.lock`` lease for mutations."""
    if not isinstance(folder, Path):
        folder = Path(folder)
    target = Path(os.path.realpath(os.path.abspath(folder)))
    if Path(folder).is_symlink():
        raise _fail("FIXTURE_LOCK_REQUIRED: standalone state root is a symlink")
    try:
        FixtureStore._verify_directory(target, create=True)
    except FixtureLifecycleError:
        raise _fail("FIXTURE_LOCK_REQUIRED: standalone state root is unsafe") from None
    except OSError:
        raise _fail("FIXTURE_LOCK_REQUIRED: standalone state root is unavailable") from None
    lock_path = target / "runner.lock"
    try:
        metadata = lock_path.lstat()
    except FileNotFoundError:
        metadata = None
    except OSError:
        raise _fail("FIXTURE_LOCK_REQUIRED: standalone lock is unavailable") from None
    if metadata is not None:
        if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
            raise _fail("FIXTURE_LOCK_REQUIRED: standalone lock is not a regular file")
        if stat.S_IMODE(metadata.st_mode) & 0o077:
            raise _fail("FIXTURE_LOCK_REQUIRED: standalone lock is not private")
    try:
        descriptor = os.open(
            lock_path,
            os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
    except OSError:
        raise _fail("FIXTURE_LOCK_REQUIRED: standalone lock cannot be opened") from None
    authority = None
    try:
        try:
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode):
                raise _fail("FIXTURE_LOCK_REQUIRED: standalone lock is not a regular file")
            if stat.S_IMODE(info.st_mode) & 0o077:
                os.fchmod(descriptor, 0o600)
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise _fail("FIXTURE_LOCK_REQUIRED: another standalone operation is active") from None
        except FixtureLifecycleError:
            raise
        except OSError:
            raise _fail("FIXTURE_LOCK_REQUIRED: standalone lock could not be acquired") from None
        authority = runner_lock.acquire(target, descriptor)
        yield
    finally:
        if authority is not None:
            runner_lock.release(authority)
        try:
            os.close(descriptor)
        except OSError:
            pass


@contextmanager
def _mutation_lease(store: FixtureStore):
    """Reuse an already-held same-thread lease or acquire the standalone lease."""
    try:
        runner_lock.require(store.state_dir)
    except runner_lock.RunnerLockError:
        with standalone_runner(store.state_dir):
            yield
    else:
        yield


class StandaloneStore(FixtureStore):
    """Private journal store for standalone operation/instance records."""

    def __init__(self, state_dir: Path):
        self.root_symlink = Path(os.path.abspath(state_dir)).is_symlink()
        super().__init__(state_dir)

    def new_operation_id(self, reserved: set[str] | None = None) -> str:
        _require_authority(self)
        seen = reserved if reserved is not None else set()
        for _ in range(64):
            candidate = secrets.token_hex(16)
            if candidate in seen:
                continue
            if self.document_exists(self.operation_path(candidate)):
                continue
            return candidate
        raise _fail("FIXTURE_IDENTITY_MISMATCH")


def _candidate_operation_id(store: FixtureStore) -> str:
    for _ in range(64):
        candidate = secrets.token_hex(16)
        if not store.document_exists(store.operation_path(candidate)):
            return candidate
    raise _fail("FIXTURE_IDENTITY_MISMATCH")


def _candidate_instance_id(store: FixtureStore, reserved: set[str]) -> str:
    for _ in range(64):
        candidate = secrets.token_hex(16)
        if candidate in reserved:
            continue
        if store.document_exists(store.instance_path(candidate)):
            continue
        if store.document_exists(store.private / candidate):
            continue
        return candidate
    raise _fail("FIXTURE_IDENTITY_MISMATCH")


# ---------------------------------------------------------------------------
# Strict standalone decoders
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PinnedStandalone:
    record: dict
    spec: FixtureSpec
    context: FixtureContext
    ownership: FixtureOwnership
    handle: FixtureHandle | None


def _validate_operation_cleanup(instance_ids: Sequence[str], value: object) -> dict | None:
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) != {
        "cleaned_instance_ids", "retained_instance_ids"
    }:
        raise _record_error("operation cleanup disposition is malformed")
    cleaned = value["cleaned_instance_ids"]
    retained = value["retained_instance_ids"]
    for label, items in (("cleaned", cleaned), ("retained", retained)):
        if (
            not isinstance(items, list)
            or any(not isinstance(item, str) or not _INSTANCE_ID.fullmatch(item) for item in items)
            or len(set(items)) != len(items)
        ):
            raise _record_error(f"operation {label} cleanup identities are malformed")
    if set(cleaned) & set(retained):
        raise _record_error("operation cleanup identities overlap")
    if set(cleaned) | set(retained) != set(instance_ids):
        raise _record_error("operation cleanup disposition does not cover its instances")
    return {
        "cleaned_instance_ids": list(cleaned),
        "retained_instance_ids": list(retained),
    }


def decode_standalone_operation(record: object) -> dict:
    """Strictly validate one standalone operation record."""
    if not isinstance(record, dict):
        raise _record_error("operation record is not a JSON object")
    if record.get("schema") != STANDALONE_SCHEMA:
        raise _record_error("operation record is not a standalone schema record")
    if set(record) != _OPERATION_KEYS:
        raise _record_error("operation record has an invalid field set")
    operation_id = record.get("operation_id")
    if (
        not isinstance(operation_id, str)
        or not _SAFE_TOKEN.fullmatch(operation_id)
    ):
        raise _record_error("operation identity is invalid")
    purpose = _standalone_purpose(record.get("purpose"))
    if purpose is None:
        raise _record_error("operation purpose is not executable")
    try:
        validate_selection_record(record.get("trusted_selection"))
    except FixtureSourceError:
        raise _record_error("operation trusted source selection is malformed") from None
    fixture_ids = record.get("fixture_ids")
    if not isinstance(fixture_ids, list) or not fixture_ids:
        raise _record_error("operation fixture identity list is invalid")
    checked_fixtures: list[str] = []
    for item in fixture_ids:
        try:
            checked_fixtures.append(validate_fixture_id(item))
        except FixtureSpecError:
            raise _record_error("operation fixture identity is invalid") from None
    if len(set(checked_fixtures)) != len(checked_fixtures):
        raise _record_error("operation fixture identities are duplicated")
    instance_ids = record.get("instance_ids")
    if (
        not isinstance(instance_ids, list)
        or not instance_ids
        or len(instance_ids) != len(checked_fixtures)
        or any(
            not isinstance(item, str) or not _INSTANCE_ID.fullmatch(item)
            for item in instance_ids
        )
        or len(set(instance_ids)) != len(instance_ids)
    ):
        raise _record_error("operation instance identity list is invalid")
    phase = record.get("phase")
    if not isinstance(phase, str) or phase not in _STANDALONE_OPERATION_PHASES:
        raise _record_error("operation phase is not valid for a standalone operation")
    error = record.get("error")
    if error is not None:
        _validate_error(error)
    _validate_operation_cleanup(instance_ids, record.get("cleanup"))
    return record


def decode_standalone_instance(
    record: object,
    *,
    expected_operation_id: str | None = None,
    store: FixtureStore | None = None,
    operation: dict | None = None,
) -> PinnedStandalone:
    """Strictly validate one standalone instance record and its pins."""
    if not isinstance(record, dict):
        raise _record_error("instance record is not a JSON object")
    if record.get("schema") != STANDALONE_SCHEMA:
        raise _record_error("instance record is not a standalone schema record")
    if set(record) != _INSTANCE_KEYS:
        raise _record_error("instance record has an invalid field set")
    operation_id = record.get("operation_id")
    if (
        not isinstance(operation_id, str)
        or not _SAFE_TOKEN.fullmatch(operation_id)
    ):
        raise _record_error("instance operation identity is invalid")
    if expected_operation_id is not None and operation_id != expected_operation_id:
        raise _record_error("instance operation identity does not match")
    sequence = record.get("sequence")
    if type(sequence) is not int or sequence < 0:
        raise _record_error("instance acquisition sequence is invalid")
    fixture_id = record.get("fixture_id")
    try:
        fixture_id = validate_fixture_id(fixture_id)
    except FixtureSpecError:
        raise _record_error("instance fixture identity is invalid") from None
    provider_name = record.get("provider")
    if provider_name not in _PROVIDER_NAMES:
        raise _record_error("instance provider is not declared")
    instance_id = record.get("instance_id")
    if not isinstance(instance_id, str) or not _INSTANCE_ID.fullmatch(instance_id):
        raise _record_error("instance allocation identity is invalid")
    ownership_value = record.get("ownership")
    if not isinstance(ownership_value, str):
        raise _record_error("instance ownership is invalid")
    try:
        ownership = FixtureOwnership(ownership_value)
    except ValueError:
        raise _record_error("instance ownership is invalid") from None
    expected_ownership = (
        FixtureOwnership.EXTERNAL
        if provider_name == "external"
        else FixtureOwnership.OPERATOR
    )
    if ownership is not expected_ownership:
        raise _record_error("instance ownership does not match its provider")
    purpose = _standalone_purpose(record.get("purpose"))
    if purpose is None:
        raise _record_error("instance purpose is not executable")
    if purpose == PURPOSE_START and provider_name != "podman-compose":
        raise _record_error("external fixtures cannot be started persistently")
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
    context = record.get("context")
    if not isinstance(context, dict) or set(context) != _CONTEXT_KEYS:
        raise _record_error("pinned fixture context is malformed")
    if context["instance_id"] != instance_id or context["ownership"] != ownership.value:
        raise _record_error("pinned fixture context identity does not match")
    if context["trusted_root"] != selection["root"]:
        raise _record_error("pinned fixture context root does not match provenance")
    if (
        not isinstance(context["private_directory"], str)
        or not os.path.isabs(context["private_directory"])
    ):
        raise _record_error("pinned fixture private directory is invalid")
    timeout = context["timeout_seconds"]
    if type(timeout) is not int or not 1 <= timeout <= 3600:
        raise _record_error("pinned fixture timeout is invalid")
    if timeout != spec.startup_timeout_seconds:
        raise _record_error("pinned fixture timeout does not match its declaration")
    if store is not None and context["private_directory"] != str(store.private / instance_id):
        raise _record_error("pinned fixture private directory escaped lifecycle storage")
    if operation is not None:
        decode_standalone_operation(operation)
        if operation["operation_id"] != operation_id:
            raise _record_error("instance operation identity does not match its operation")
        if purpose != operation["purpose"]:
            raise _record_error("instance purpose does not match its operation")
        if selection != operation["trusted_selection"]:
            raise _record_error("instance provenance does not match its operation")
        op_instance_ids = operation["instance_ids"]
        op_fixture_ids = operation["fixture_ids"]
        if sequence >= len(op_instance_ids):
            raise _record_error("instance sequence is outside its operation")
        if op_instance_ids[sequence] != instance_id:
            raise _record_error("instance sequence does not identify its operation instance")
        if op_fixture_ids[sequence] != fixture_id:
            raise _record_error("instance fixture does not match its operation order")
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
            "root": source_pin["root"],
            "common_directory": source_pin["common_directory"],
            "commit": source_pin["commit"],
        } != selection:
            raise _record_error("trusted source pin does not match the operation selection")
        if source_pin["path"] != spec.settings.get("compose_file"):
            raise _record_error("trusted source pin path does not match the declaration")
        if not isinstance(snapshot, dict) or set(snapshot) != {
            "name", "size", "content_sha256"
        }:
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
                binding,
                topology=topology,
                topology_digest=topology_digest,
                operation_id=operation_id,
                fixture_id=fixture_id,
                instance_id=instance_id,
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
            raise _record_error("borrowed instance is missing its isolation policy")
        if spec.isolation.mode not in ("s3-bucket", "probe-only"):
            raise _record_error("borrowed isolation policy is not admitted")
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
    if not isinstance(phase_value, str) or phase_value not in _STANDALONE_INSTANCE_PHASES:
        raise _record_error("instance phase is not defined for a standalone instance")
    error = record.get("error")
    if error is not None:
        _validate_error(error)
    cleanup = _validate_cleanup(ownership, record.get("cleanup"))
    if phase_value == FixturePhase.CLEANED.value:
        if cleanup is None:
            raise _record_error("cleaned instance is missing its cleanup evidence")
    elif phase_value != FixturePhase.CLEANUP_PENDING.value and cleanup is not None:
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
    return PinnedStandalone(record, spec, pinned_context, ownership, handle)


def validate_standalone_fixture_set(
    operation: object,
    records: Sequence[object],
    *,
    store: FixtureStore | None = None,
) -> tuple[dict, list[PinnedStandalone]]:
    """Validate one complete standalone operation and its ordered instance set."""
    operation = decode_standalone_operation(operation)
    expected = operation["instance_ids"]
    by_id: dict[str, dict] = {}
    for record in records:
        if not isinstance(record, dict):
            raise _record_error("instance record is not a JSON object")
        instance_id = record.get("instance_id")
        if not isinstance(instance_id, str) or instance_id in by_id:
            raise _record_error("instance record identity is missing or duplicated")
        by_id[instance_id] = record
    if set(by_id) != set(expected) or len(by_id) != len(expected):
        raise _record_error("operation references a missing or foreign instance record")
    pinned_records: list[PinnedStandalone] = []
    for sequence, instance_id in enumerate(expected):
        record = by_id[instance_id]
        pinned = decode_standalone_instance(
            record,
            expected_operation_id=operation["operation_id"],
            store=store,
            operation=operation,
        )
        if record.get("sequence") != sequence:
            raise _record_error("instance acquisition order does not match its operation")
        pinned_records.append(pinned)
    phase = operation["phase"]
    if operation["purpose"] == PURPOSE_START and phase == FixturePhase.READY.value:
        for pinned in pinned_records:
            if pinned.record["phase"] not in {
                FixturePhase.READY.value,
                FixturePhase.CLEANED.value,
                FixturePhase.CLEANUP_PENDING.value,
                FixturePhase.UNCERTAIN.value,
            }:
                raise _record_error("ready start operation contains a non-ready instance")
    if phase == FixturePhase.CLEANED.value:
        if any(pinned.record["phase"] != FixturePhase.CLEANED.value for pinned in pinned_records):
            raise _record_error("cleaned operation contains an uncleaned instance")
    ports: list[int] = []
    names: list[str] = []
    fixture_ids: list[str] = []
    for pinned in pinned_records:
        fixture_ids.append(pinned.record["fixture_id"])
        if pinned.record["provider"] != "podman-compose":
            continue
        binding = pinned.record.get("binding")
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
    if fixture_ids != operation["fixture_ids"]:
        raise _record_error("instance fixtures do not match the operation order")
    if len(set(ports)) != len(ports):
        raise _record_error("owned host ports collide across the fixture set")
    if len(set(names)) != len(names):
        raise _record_error("owned resource names collide across the fixture set")
    return operation, pinned_records


# ---------------------------------------------------------------------------
# Safe diagnostics and results
# ---------------------------------------------------------------------------


def _safe_token(value: object) -> str | None:
    return value if isinstance(value, str) and _SAFE_TOKEN.fullmatch(value) else None


def _safe_fixture_id(value: object) -> str | None:
    try:
        return validate_fixture_id(value)
    except FixtureSpecError:
        return None


def _safe_error_code(value: object) -> str | None:
    if isinstance(value, str) and value in _SAFE_ERROR_CODES:
        return value
    return None


@dataclass(frozen=True)
class StandaloneResult:
    command: str
    status: str
    operation_ids: tuple[str, ...] = ()
    fixture_ids: tuple[str, ...] = ()
    instance_ids: tuple[str, ...] = ()
    cleaned_instance_ids: tuple[str, ...] = ()
    retained_instance_ids: tuple[str, ...] = ()
    already_stopped_fixture_ids: tuple[str, ...] = ()
    error_code: str | None = None
    fixtures: tuple[dict, ...] = ()

    @property
    def operation_id(self) -> str | None:
        return self.operation_ids[0] if self.operation_ids else None

    def as_record(self) -> dict:
        return {
            "command": self.command,
            "status": self.status,
            "operation_id": self.operation_id,
            "operation_ids": list(self.operation_ids),
            "fixture_ids": list(self.fixture_ids),
            "instance_ids": list(self.instance_ids),
            "cleaned_instance_ids": list(self.cleaned_instance_ids),
            "retained_instance_ids": list(self.retained_instance_ids),
            "already_stopped_fixture_ids": list(self.already_stopped_fixture_ids),
            "error_code": self.error_code,
            "fixtures": [dict(item) for item in self.fixtures],
        }

    def __getitem__(self, key: str) -> Any:
        return self.as_record()[key]

    def get(self, key: str, default: Any = None) -> Any:
        return self.as_record().get(key, default)

    def keys(self):
        return self.as_record().keys()

    def items(self):
        return self.as_record().items()

    def __iter__(self):
        return iter(self.as_record())

    def __len__(self) -> int:
        return len(self.as_record())


def _safe_fixture_entries(
    operation: dict, pinned_records: Sequence[PinnedStandalone]
) -> tuple[dict, ...]:
    entries: list[dict] = []
    for pinned in pinned_records:
        record = pinned.record
        error = record.get("error") or {}
        cleanup = _validate_cleanup(pinned.ownership, record.get("cleanup"))
        entries.append({
            "fixture_id": record["fixture_id"],
            "provider": record["provider"],
            "operation_id": record["operation_id"],
            "instance_id": record["instance_id"],
            "ownership": record["ownership"],
            "purpose": record["purpose"],
            "phase": record["phase"],
            "saved_phase": record["phase"],
            "live_status": "UNKNOWN",
            "error_code": _safe_error_code(error.get("code")),
            "cleanup": None if cleanup is None else {
                "destroyed": cleanup["destroyed"],
                "disposition": cleanup["disposition"],
            },
        })
    return tuple(entries)


def render_fixture_diagnostic(entry: Mapping[str, object]) -> str:
    """Render one safe allowlisted fixture diagnostic line."""
    fixture_id = _safe_fixture_id(entry.get("fixture_id")) or "<unavailable>"
    provider = entry.get("provider")
    provider = provider if provider in _PROVIDER_NAMES else "<unavailable>"
    operation_id = _safe_token(entry.get("operation_id")) or "<unavailable>"
    instance_id = entry.get("instance_id")
    instance_id = (
        instance_id if isinstance(instance_id, str) and _INSTANCE_ID.fullmatch(instance_id)
        else "<unavailable>"
    )
    ownership = entry.get("ownership")
    ownership = ownership if ownership in ("OPERATOR", "EXTERNAL", "ATTEMPT") else "<unavailable>"
    phase_values = {item.value for item in FixturePhase}
    phase = entry.get("saved_phase", entry.get("phase"))
    phase = phase if isinstance(phase, str) and phase in phase_values else "<unavailable>"
    purpose = entry.get("purpose")
    purpose = (
        purpose
        if isinstance(purpose, str) and purpose in {"WORKFLOW", PURPOSE_CHECK, PURPOSE_START}
        else "<unavailable>"
    )
    operation_phase = entry.get("operation_phase")
    operation_phase = (
        operation_phase
        if (
            isinstance(operation_phase, str)
            and operation_phase in phase_values
            and phase not in ("<unavailable>", FixturePhase.UNCERTAIN.value)
        )
        else "N/A"
    )
    live = entry.get("live_status")
    live = live if live in ("ABSENT", "READY", "UNKNOWN", "PROVISIONING", "FAILED") else "UNKNOWN"
    code = _safe_error_code(entry.get("error_code"))
    operation_code = _safe_error_code(entry.get("operation_error_code"))
    cleanup = entry.get("cleanup")
    cleanup_disposition = "N/A"
    if isinstance(cleanup, Mapping):
        disposition = cleanup.get("disposition")
        if (
            disposition in ("ABSENT", "DESTROYED", "BORROWED_RELEASED")
            and type(cleanup.get("destroyed")) is bool
        ):
            cleanup_disposition = str(disposition)
    fields = [
        f"fixture={fixture_id}",
        f"provider={provider}",
        f"operation={operation_id}",
        f"instance={instance_id}",
        f"ownership={ownership}",
        f"purpose={purpose}",
        f"phase={phase}",
        f"saved_phase={phase}",
        f"operation_phase={operation_phase}",
        f"live={live}",
        f"cleanup={cleanup_disposition}",
    ]
    if code is not None:
        fields.append(f"error_code={code}")
    if operation_code is not None:
        fields.append(f"operation_error_code={operation_code}")
    return " ".join(fields)


def render_status(status_record: Mapping[str, object]) -> str:
    lines = ["Fixture standalone status (read-only; saved and live status are distinct):"]
    fixtures = status_record.get("fixtures")
    if not isinstance(fixtures, Sequence) or isinstance(fixtures, (str, bytes)):
        fixtures = []
    if not fixtures:
        lines.append("  No standalone fixture records.")
    for item in fixtures:
        if isinstance(item, Mapping):
            lines.append("  " + render_fixture_diagnostic(item))
    return "\n".join(lines) + "\n"


def format_internal_failure(
    exc: BaseException,
    *,
    command: str,
    fixture_ids: Sequence[str] = (),
    config_argument: str | None = None,
) -> str:
    """Build a safe internal failure hint with a syntactically valid action."""
    code = _safe_error_code(getattr(exc, "code", None))
    if code is None:
        code = _safe_error_code(str(exc).split(":", 1)[0]) or "FIXTURE_VALIDATION_FAILED"
    fields = [f"STOP: {code}"]
    for label, attr in (
        ("fixture", "fixture_id"),
        ("provider", "provider"),
        ("operation", "operation_id"),
        ("phase", "phase"),
    ):
        value = getattr(exc, attr, None)
        if label == "fixture":
            safe = _safe_fixture_id(value)
        elif label == "provider":
            safe = value if value in _PROVIDER_NAMES else None
        elif label == "operation":
            safe = _safe_token(value)
        else:
            safe = value if isinstance(value, str) and value in {item.value for item in FixturePhase} else None
        if safe:
            fields.append(f"{label}: {safe}")
    # Never echo exception detail text: it may carry ambient values, provider
    # diagnostics or other untrusted content.
    lines = ["; ".join(fields)]
    action_ids = [
        checked for checked in (_safe_fixture_id(item) for item in fixture_ids)
        if checked is not None
    ]
    if command == "stop" and action_ids:
        action = "grind fixtures stop " + ",".join(action_ids)
    else:
        action = "grind fixtures status"
    if isinstance(config_argument, str) and config_argument and "\0" not in config_argument and "\n" not in config_argument:
        action += " --conf " + shlex.quote(config_argument)
    lines.append(f"  Recovery action (pending public admission until FIXTURE-06-C): {action}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Journal scanning and reconciliation helpers
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Issue:
    code: str
    operation_id: str | None = None
    instance_id: str | None = None
    fixture_id: str | None = None
    provider: str | None = None


@dataclass
class _StandaloneScan:
    operations: dict[str, dict] = field(default_factory=dict)
    instances: dict[str, list[dict]] = field(default_factory=dict)
    issues: list[_Issue] = field(default_factory=list)
    instance_records: list[dict] = field(default_factory=list)


@dataclass(frozen=True)
class _ReconcileResult:
    operation_id: str
    phase: str
    code: str | None
    cleaned_instance_ids: tuple[str, ...] = ()
    retained_instance_ids: tuple[str, ...] = ()
    active: bool = False

    @property
    def cleaned(self) -> bool:
        return self.phase == FixturePhase.CLEANED.value and not self.retained_instance_ids

    @property
    def blocks_new_work(self) -> bool:
        return bool(self.retained_instance_ids)


def _scan_journal(store: FixtureStore) -> _StandaloneScan:
    scan = _StandaloneScan()
    op_claims: dict[str, list[Path]] = {}
    canonical_ops: dict[str, dict] = {}
    try:
        for path in store.operation_paths():
            try:
                record = store._scan_document(path)
            except FixtureLifecycleError as exc:
                scan.issues.append(_Issue(_safe_error_code(exc.code) or "FIXTURE_RECORD_INVALID"))
                continue
            if not isinstance(record, dict) or record.get("schema") != STANDALONE_SCHEMA:
                scan.issues.append(_Issue("FIXTURE_RECORD_INVALID"))
                continue
            embedded = record.get("operation_id")
            if not isinstance(embedded, str) or not _SAFE_TOKEN.fullmatch(embedded):
                scan.issues.append(_Issue("FIXTURE_RECORD_INVALID"))
                continue
            try:
                canonical = store.operation_path(embedded)
            except FixtureLifecycleError:
                scan.issues.append(_Issue("FIXTURE_RECORD_INVALID"))
                continue
            op_claims.setdefault(embedded, []).append(path)
            if canonical == path:
                canonical_ops[embedded] = record
            else:
                scan.issues.append(_Issue("FIXTURE_RECORD_INVALID", operation_id=embedded))
        for identifier, paths in op_claims.items():
            if len(paths) > 1:
                canonical_ops.pop(identifier, None)
                scan.issues.append(_Issue("FIXTURE_RECORD_INVALID", operation_id=identifier))

        inst_claims: dict[str, list[Path]] = {}
        canonical_instances: dict[str, dict] = {}
        for path in store.instance_paths():
            filename_id = path.stem if _INSTANCE_ID.fullmatch(path.stem) else None
            try:
                record = store._scan_document(path)
            except FixtureLifecycleError as exc:
                scan.issues.append(_Issue(
                    _safe_error_code(exc.code) or "FIXTURE_RECORD_INVALID",
                    instance_id=filename_id,
                ))
                continue
            if not isinstance(record, dict) or record.get("schema") != STANDALONE_SCHEMA:
                # Never accept or reinterpret workflow/v1 evidence here.
                scan.issues.append(_Issue(
                    "FIXTURE_RECORD_INVALID",
                    instance_id=filename_id,
                    fixture_id=_safe_fixture_id(record.get("fixture_id")) if isinstance(record, dict) else None,
                    provider=record.get("provider") if isinstance(record, dict) and record.get("provider") in _PROVIDER_NAMES else None,
                ))
                continue
            embedded_id = record.get("instance_id")
            if not isinstance(embedded_id, str) or not _INSTANCE_ID.fullmatch(embedded_id):
                scan.issues.append(_Issue("FIXTURE_RECORD_INVALID", instance_id=filename_id))
                continue
            try:
                canonical = store.instance_path(embedded_id)
            except FixtureLifecycleError:
                scan.issues.append(_Issue("FIXTURE_RECORD_INVALID", instance_id=embedded_id))
                continue
            inst_claims.setdefault(embedded_id, []).append(path)
            if canonical == path and filename_id == embedded_id:
                canonical_instances[embedded_id] = record
            else:
                scan.issues.append(_Issue(
                    "FIXTURE_RECORD_INVALID",
                    operation_id=_safe_token(record.get("operation_id")),
                    instance_id=embedded_id,
                    fixture_id=_safe_fixture_id(record.get("fixture_id")),
                    provider=record.get("provider") if record.get("provider") in _PROVIDER_NAMES else None,
                ))
        for identifier, paths in inst_claims.items():
            if len(paths) > 1:
                canonical_instances.pop(identifier, None)
                record = None
                scan.issues.append(_Issue("FIXTURE_RECORD_INVALID", instance_id=identifier))
                del record
    except OSError:
        raise _record_error("standalone journal could not be scanned") from None

    scan.operations = canonical_ops
    for instance_id, record in canonical_instances.items():
        scan.instance_records.append(record)
        op_id = record.get("operation_id")
        if not isinstance(op_id, str) or op_id not in canonical_ops:
            scan.issues.append(_Issue(
                "FIXTURE_RECORD_INVALID",
                operation_id=_safe_token(op_id),
                instance_id=instance_id,
                fixture_id=_safe_fixture_id(record.get("fixture_id")),
                provider=record.get("provider") if record.get("provider") in _PROVIDER_NAMES else None,
            ))
            continue
        scan.instances.setdefault(op_id, []).append(record)
    return scan


def _validate_operation_scratch(
    store: FixtureStore,
    operation: dict,
    records: Sequence[dict],
) -> tuple[dict, list[PinnedStandalone], dict[str, _ScratchState]]:
    """Validate one operation and prove its pinned scratch/phase evidence."""
    checked_operation, pinned = validate_standalone_fixture_set(
        operation, records, store=store,
    )
    states: dict[str, _ScratchState] = {}
    for item in pinned:
        record = item.record
        state = _scratch_state(store, record)
        states[record["instance_id"]] = state
        if state is _ScratchState.UNPROVEN:
            raise _record_error("fixture scratch marker is not proven")
        if (
            record["phase"] == FixturePhase.CLEANED.value
            and state is not _ScratchState.ABSENT
        ):
            raise _record_error("cleaned instance retains scratch evidence")
        if (
            item.ownership is FixtureOwnership.OPERATOR
            and record["phase"] == FixturePhase.READY.value
            and state is not _ScratchState.OWNED
        ):
            raise _record_error("ready operator instance lacks owned scratch")
    return checked_operation, pinned, states


def _validate_scan_operation_sets(
    store: FixtureStore, scan: _StandaloneScan
) -> tuple[dict[str, tuple[dict, list[PinnedStandalone]]], list[_Issue]]:
    valid: dict[str, tuple[dict, list[PinnedStandalone]]] = {}
    issues: list[_Issue] = list(scan.issues)
    for operation_id, operation in sorted(scan.operations.items()):
        records = scan.instances.get(operation_id, [])
        try:
            checked_operation, pinned, _states = _validate_operation_scratch(
                store, operation, records,
            )
        except FixtureLifecycleError as exc:
            issues.append(_Issue(
                _safe_error_code(exc.code) or "FIXTURE_RECORD_INVALID",
                operation_id=operation_id,
            ))
            continue
        valid[operation_id] = (checked_operation, pinned)
    # Instances attached to unknown operations have already produced issues.
    return valid, issues


def _update_operation_after_cleanup(
    store: FixtureStore,
    operation: dict,
    all_records: Sequence[dict],
    *,
    failure_code: str | None,
    operation_error: dict | None,
) -> None:
    _require_authority(store)
    cleaned_ids = [
        record["instance_id"] for record in all_records
        if record.get("phase") == FixturePhase.CLEANED.value
    ]
    retained_ids = [
        record["instance_id"] for record in all_records
        if record.get("phase") != FixturePhase.CLEANED.value
    ]
    any_ready = any(record.get("phase") == FixturePhase.READY.value for record in all_records)
    any_uncertain = any(record.get("phase") == FixturePhase.UNCERTAIN.value for record in all_records)
    if operation["purpose"] == PURPOSE_START and any_ready:
        phase = FixturePhase.READY.value
    elif not retained_ids:
        phase = FixturePhase.CLEANED.value
    elif any_uncertain:
        phase = FixturePhase.UNCERTAIN.value
    else:
        phase = FixturePhase.CLEANUP_PENDING.value
    operation["phase"] = phase
    operation["cleanup"] = {
        "cleaned_instance_ids": cleaned_ids,
        "retained_instance_ids": retained_ids,
    }
    if operation.get("error") is None:
        code = failure_code or (operation_error or {}).get("code")
        if code in _SAFE_ERROR_CODES:
            operation["error"] = _recorded_error(code, phase)
    store.write_operation(operation)


def _finalize_standalone_cleanup(store: FixtureStore, record: dict) -> bool:
    try:
        _require_authority(store)
        _remove_private_directory(store, record)
    except FixtureLifecycleError:
        _require_authority(store)
        record["phase"] = FixturePhase.CLEANUP_PENDING.value
        record["error"] = _recorded_error("FIXTURE_CLEANUP_FAILED", FixturePhase.CLEANUP_PENDING.value)
        store.write_instance(record)
        return False
    _require_authority(store)
    record["phase"] = FixturePhase.CLEANED.value
    store.write_instance(record)
    return True


def _retain_cleanup_pending(
    store: FixtureStore, record: dict, code: str, *, phase: str = FixturePhase.CLEANUP_PENDING.value
) -> None:
    _require_authority(store)
    if phase == FixturePhase.UNCERTAIN.value:
        record["phase"] = FixturePhase.UNCERTAIN.value
        record["cleanup"] = None
        record["error"] = _recorded_error(code, FixturePhase.CLEANUP_PENDING.value)
    else:
        record["phase"] = FixturePhase.CLEANUP_PENDING.value
        record["error"] = _recorded_error(code, FixturePhase.CLEANUP_PENDING.value)
    store.write_instance(record)


def _runtime_context(
    record: Mapping[str, object],
    timeout_seconds: int,
    *,
    resolved_inputs: FixtureResolvedInputs | None = None,
    startup_deadline: float | None = None,
) -> FixtureContext:
    owned_readiness, owned_exports = _owned_declaration_pins(record)
    return FixtureContext(
        instance_id=str(record["instance_id"]),
        ownership=FixtureOwnership(str(record["ownership"])),
        trusted_root=Path(record["context"]["trusted_root"]),  # type: ignore[index]
        private_directory=Path(record["context"]["private_directory"]),  # type: ignore[index]
        timeout_seconds=timeout_seconds,
        purpose=str(record["purpose"]),
        selection=_selection_from_record(record["trusted_selection"]),  # type: ignore[arg-type]
        source_pin=_pinned_mapping(record.get("source_pin")),
        snapshot=_pinned_mapping(record.get("snapshot")),
        topology=_pinned_mapping(record.get("topology")),
        topology_digest=record.get("topology_digest"),  # type: ignore[arg-type]
        binding=_pinned_mapping(record.get("binding")),
        binding_digest=record.get("binding_digest"),  # type: ignore[arg-type]
        namespace=record.get("namespace"),  # type: ignore[arg-type]
        resolved_inputs=resolved_inputs,
        owned_readiness=owned_readiness,
        owned_exports=owned_exports,
        startup_deadline=startup_deadline,
    )


def _validate_connection(
    connection: object,
    spec: FixtureSpec,
    *,
    namespace: str | None,
    resolved_inputs: FixtureResolvedInputs | None = None,
) -> None:
    if not isinstance(connection, FixtureConnection):
        raise _fail("FIXTURE_EXPORT_MISMATCH")
    environment = connection.environment
    if not isinstance(environment, Mapping):
        raise _fail("FIXTURE_EXPORT_MISMATCH")
    if set(environment) != set(spec.exports):
        raise _fail("FIXTURE_EXPORT_MISMATCH")
    for key, value in environment.items():
        if not isinstance(key, str) or not isinstance(value, str) or not value:
            raise _fail("FIXTURE_EXPORT_MISMATCH")
    if resolved_inputs is not None:
        expected = resolved_inputs.exports
        if set(environment) != set(expected) or any(
            environment[name] != expected[name] for name in environment
        ):
            raise _fail("FIXTURE_EXPORT_MISMATCH")
    if spec.isolation is not None and spec.isolation.mode == "s3-bucket":
        export = spec.isolation.namespace_export
        if (
            not isinstance(export, str)
            or namespace is None
            or environment.get(export) != namespace
        ):
            raise _fail("FIXTURE_EXPORT_MISMATCH")


def _verify_owned_snapshot(store: FixtureStore, record: Mapping[str, object]) -> None:
    if record.get("provider") == "podman-compose":
        try:
            _verify_snapshot(store, record)
        except FixtureLifecycleError:
            raise _fail("FIXTURE_RECORD_INVALID") from None


def _cleanup_records(
    *,
    store: FixtureStore,
    registry: FixtureRegistry,
    operation: dict,
    all_records: Sequence[dict],
    target_ids: set[str],
    original_error: dict | None = None,
) -> tuple[list[str], list[str], str | None]:
    """Clean only proven-owned target instances in reverse acquisition order."""
    _require_authority(store)
    cleaned: list[str] = []
    retained: list[str] = []
    failure_code: str | None = None

    def retain(record: dict, code: str, *, uncertain: bool = False) -> None:
        nonlocal failure_code
        instance_id = record["instance_id"]
        if instance_id not in retained:
            retained.append(instance_id)
        failure_code = failure_code or code
        # Keep the original failure in operation.error when cleanup itself
        # fails, while the instance records its safe cleanup outcome.
        if original_error and operation.get("error") is None:
            operation["error"] = dict(original_error)
        _retain_cleanup_pending(
            store, record, code,
            phase=FixturePhase.UNCERTAIN.value if uncertain else FixturePhase.CLEANUP_PENDING.value,
        )

    for record in sorted(
        (item for item in all_records if item.get("instance_id") in target_ids),
        key=lambda item: item.get("sequence", 0),
        reverse=True,
    ):
        instance_id = record["instance_id"]
        _require_authority(store)
        scratch = _scratch_state(store, record)
        if scratch is _ScratchState.UNPROVEN:
            retain(record, "FIXTURE_RECORD_INVALID", uncertain=True)
            continue
        try:
            pinned = decode_standalone_instance(
                record,
                expected_operation_id=operation["operation_id"],
                store=store,
                operation=operation,
            )
        except FixtureLifecycleError as exc:
            retained.append(instance_id)
            failure_code = failure_code or _safe_error_code(exc.code) or "FIXTURE_RECORD_INVALID"
            continue
        prior_phase = record.get("phase")
        if prior_phase == FixturePhase.CLEANED.value:
            if not _private_path_present(store, record):
                cleaned.append(instance_id)
                continue
            # Historical CLEANED with residual local scratch: reopen only local
            # removal, preserving the proven provider outcome.
            record["phase"] = FixturePhase.CLEANUP_PENDING.value
            _require_authority(store)
            store.write_instance(record)
        if record.get("phase") == FixturePhase.UNCERTAIN.value:
            retained.append(instance_id)
            failure_code = failure_code or (
                (record.get("error") or {}).get("code") or "FIXTURE_CLEANUP_UNCERTAIN"
            )
            continue
        if record.get("phase") != FixturePhase.CLEANUP_PENDING.value:
            record["phase"] = FixturePhase.CLEANUP_PENDING.value
            _require_authority(store)
            store.write_instance(record)
        try:
            pinned = decode_standalone_instance(
                record,
                expected_operation_id=operation["operation_id"],
                store=store,
                operation=operation,
            )
        except FixtureLifecycleError as exc:
            retain(record, _safe_error_code(exc.code) or "FIXTURE_RECORD_INVALID")
            continue

        if record.get("cleanup") is not None and not _private_path_present(store, record):
            if _finalize_standalone_cleanup(store, record):
                cleaned.append(instance_id)
            else:
                retained.append(instance_id)
                failure_code = failure_code or "FIXTURE_CLEANUP_FAILED"
            continue

        if pinned.ownership is FixtureOwnership.EXTERNAL:
            if record.get("cleanup") is None:
                _require_authority(store)
                record["cleanup"] = dict(_EXTERNAL_RELEASED)
                store.write_instance(record)
            if _finalize_standalone_cleanup(store, record):
                cleaned.append(instance_id)
            else:
                retained.append(instance_id)
                failure_code = failure_code or "FIXTURE_CLEANUP_FAILED"
            continue

        # Owned OPERATOR resources.
        if (
            prior_phase == FixturePhase.INTENT.value
            and record.get("handle") is None
            and record.get("cleanup") is None
        ):
            # No provider callback can precede PROVISIONING.
            _require_authority(store)
            record["cleanup"] = dict(_OWNED_ABSENT)
            record["phase"] = FixturePhase.CLEANUP_PENDING.value
            store.write_instance(record)
            if _finalize_standalone_cleanup(store, record):
                cleaned.append(instance_id)
            else:
                retained.append(instance_id)
                failure_code = failure_code or "FIXTURE_CLEANUP_FAILED"
            continue
        try:
            provider = registry.provider_for(
                pinned.record["provider"], schema=STANDALONE_SCHEMA
            )
        except FixtureLifecycleError as exc:
            retain(record, _safe_error_code(exc.code) or "FIXTURE_PROVIDER_UNAVAILABLE")
            continue
        if not pinned.context.trusted_root.is_dir():
            retain(record, "FIXTURE_SOURCE_UNAVAILABLE")
            continue
        try:
            _verify_owned_snapshot(store, record)
        except FixtureLifecycleError as exc:
            retain(record, _safe_error_code(exc.code) or "FIXTURE_RECORD_INVALID")
            continue
        _require_authority(store)
        status = _provider_call(
            _provider_status, provider, pinned.spec, pinned.context,
            code="FIXTURE_CLEANUP_UNCERTAIN",
        )
        if record.get("cleanup") is not None:
            if status != FixtureStatus.ABSENT.value:
                code = (
                    "FIXTURE_CLEANUP_UNCERTAIN" if status == FixtureStatus.UNKNOWN.value
                    else "FIXTURE_CLEANUP_INCOMPLETE"
                )
                retain(record, code)
                continue
            if _finalize_standalone_cleanup(store, record):
                cleaned.append(instance_id)
            else:
                retained.append(instance_id)
                failure_code = failure_code or "FIXTURE_CLEANUP_FAILED"
            continue
        if status == FixtureStatus.UNKNOWN.value:
            retain(record, "FIXTURE_CLEANUP_UNCERTAIN", uncertain=True)
            continue
        if status == FixtureStatus.ABSENT.value:
            _require_authority(store)
            record["cleanup"] = dict(_OWNED_ABSENT)
            record["phase"] = FixturePhase.CLEANUP_PENDING.value
            store.write_instance(record)
            if _finalize_standalone_cleanup(store, record):
                cleaned.append(instance_id)
            else:
                retained.append(instance_id)
                failure_code = failure_code or "FIXTURE_CLEANUP_FAILED"
            continue
        try:
            _require_authority(store)
            _verify_owned_snapshot(store, record)
            _provider_call(
                provider.destroy, pinned.spec, pinned.context, code="FIXTURE_CLEANUP_FAILED"
            )
        except FixtureLifecycleError as exc:
            retain(record, _safe_error_code(exc.code) or "FIXTURE_CLEANUP_FAILED")
            continue
        _require_authority(store)
        final_status = _provider_call(
            _provider_status, provider, pinned.spec, pinned.context,
            code="FIXTURE_CLEANUP_UNCERTAIN",
        )
        if final_status == FixtureStatus.ABSENT.value:
            _require_authority(store)
            record["cleanup"] = dict(_OWNED_DESTROYED)
            record["phase"] = FixturePhase.CLEANUP_PENDING.value
            store.write_instance(record)
            if _finalize_standalone_cleanup(store, record):
                cleaned.append(instance_id)
            else:
                retained.append(instance_id)
                failure_code = failure_code or "FIXTURE_CLEANUP_FAILED"
        elif final_status == FixtureStatus.UNKNOWN.value:
            retain(record, "FIXTURE_CLEANUP_UNCERTAIN", uncertain=True)
        else:
            retain(record, "FIXTURE_CLEANUP_INCOMPLETE")

    _update_operation_after_cleanup(
        store, operation, all_records,
        failure_code=failure_code, operation_error=original_error,
    )
    return cleaned, retained, failure_code


# ---------------------------------------------------------------------------
# Controller
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _PreparedSelection:
    fixture_ids: tuple[str, ...]
    selected: tuple[tuple[str, FixtureSpec, FixtureOwnership], ...]
    selection: TrustedSourceSelection
    blobs: dict[str, Any]
    ambient_snapshot: Mapping[str, str] | None
    operation_id: str
    instance_ids: tuple[str, ...]
    operation: dict
    records: tuple[dict, ...]
    resolved_views: dict[str, FixtureResolvedInputs]


class StandaloneFixtureController:
    """Internal standalone fixture controller; public runtime remains gated."""

    def __init__(
        self,
        *,
        state_dir: Path | None = None,
        repository: Path | None = None,
        base_branch: str = "main",
        specs: Mapping[str, FixtureSpec] | None = None,
        registry: FixtureRegistry | None = None,
        attestor: object | None = None,
        allocator: object | None = None,
        source_selector: Callable[[Path, str], TrustedSourceSelection] | None = None,
        ambient: Callable[[], Mapping[str, str]] | Mapping[str, str] | None = None,
        clock: Callable[[], float] = time.monotonic,
        config_argument: str | None = None,
    ):
        self.repository = Path(repository) if repository is not None else None
        if state_dir is None:
            if self.repository is None:
                raise _fail("FIXTURE_CONFIG_INVALID: standalone state root is required")
            state_dir = standalone_state_directory(self.repository)
        self.store = StandaloneStore(Path(state_dir))
        self.base_branch = base_branch
        self.specs = dict(specs or {})
        if registry is None:
            registry = FixtureRegistry(
                {
                    "podman-compose": PodmanComposeFixtureProvider(clock=clock),
                    "external": ExternalFixtureProvider(clock=clock),
                },
                v2_only={"podman-compose"},
            )
        self.registry = registry
        self.attestor = attestor if attestor is not None else RestrictedComposeCompiler()
        self.allocator = allocator if allocator is not None else TrustedBindingAllocator()
        self.source_selector = source_selector or select_trusted_base
        self._ambient = ambient
        self.clock = clock
        self.config_argument = config_argument

    # -- selection validation -------------------------------------------------

    @staticmethod
    def _normalize_ids(value: object) -> tuple[str, ...]:
        if isinstance(value, str):
            try:
                return normalize_cli_selection(value)
            except FixtureSelectionError as exc:
                raise _fail(str(exc)) from None
        if isinstance(value, (bytes, bytearray)) or not isinstance(value, Sequence):
            raise _fail("FIXTURE_SELECTION_INVALID: expected a fixture identifier list")
        if len(value) == 0:
            raise _fail("FIXTURE_SELECTION_INVALID: selection must not be empty")
        result: list[str] = []
        seen: set[str] = set()
        for raw in value:
            if not isinstance(raw, str):
                raise _fail("FIXTURE_SELECTION_INVALID: fixture identifiers must be strings")
            element = raw.strip()
            if not element:
                raise _fail("FIXTURE_SELECTION_INVALID: selection contains an empty element")
            try:
                checked = validate_fixture_id(element)
            except FixtureSpecError:
                raise _fail("FIXTURE_SELECTION_INVALID: expected exact lowercase fixture identifiers") from None
            if checked not in seen:
                seen.add(checked)
                result.append(checked)
        if not result:
            raise _fail("FIXTURE_SELECTION_INVALID: selection must not be empty")
        return tuple(result)

    def _selected_specs(
        self, fixture_ids: Sequence[str], *, purpose: str
    ) -> tuple[tuple[tuple[str, FixtureSpec, FixtureOwnership], ...], dict[str, str]]:
        selected: list[tuple[str, FixtureSpec, FixtureOwnership]] = []
        export_owners: dict[str, str] = {}
        for fixture_id in fixture_ids:
            spec = self.specs.get(fixture_id)
            if not isinstance(spec, FixtureSpec) or spec.fixture_id != fixture_id:
                raise _fail(
                    "FIXTURE_CONFIG_INVALID: fixture definition is missing",
                    fixture_id=fixture_id,
                )
            if not all(_has_only_string_keys(part) for part in (spec.settings, spec.readiness, spec.exports)):
                raise _fail(
                    "FIXTURE_CONFIG_INVALID: fixture definition is invalid",
                    fixture_id=fixture_id, provider=spec.provider,
                )
            try:
                restored = _restore_spec(_spec_snapshot(spec))
            except FixtureLifecycleError:
                raise _fail(
                    "FIXTURE_CONFIG_INVALID: fixture definition is invalid",
                    fixture_id=fixture_id, provider=spec.provider,
                ) from None
            if restored.fixture_id != fixture_id or restored.provider != spec.provider:
                raise _fail(
                    "FIXTURE_CONFIG_INVALID: fixture definition is invalid",
                    fixture_id=fixture_id, provider=spec.provider,
                )
            ownership = (
                FixtureOwnership.EXTERNAL
                if spec.provider == "external"
                else FixtureOwnership.OPERATOR
            )
            if purpose == PURPOSE_START and ownership is not FixtureOwnership.OPERATOR:
                raise _fail(
                    "FIXTURE_CONFIG_INVALID: start requires owned definitions",
                    fixture_id=fixture_id, provider=spec.provider,
                )
            if spec.provider == "external":
                if spec.isolation is None:
                    raise _fail(
                        "FIXTURE_CONFIG_INVALID: external check requires an isolation policy",
                        fixture_id=fixture_id, provider=spec.provider,
                    )
                if spec.isolation.mode not in ("s3-bucket", "probe-only"):
                    raise _fail(
                        "FIXTURE_CONFIG_INVALID: external isolation policy is not admitted",
                        fixture_id=fixture_id, provider=spec.provider,
                    )
            try:
                self.registry.provider_for(spec.provider, schema=STANDALONE_SCHEMA)
            except FixtureLifecycleError:
                raise _fail(
                    "FIXTURE_PROVIDER_UNAVAILABLE: fixture provider is not registered",
                    fixture_id=fixture_id, provider=spec.provider,
                ) from None
            for export in spec.exports:
                if export in export_owners:
                    raise _fail(
                        "FIXTURE_CONFIG_INVALID: fixture export names collide",
                        fixture_id=fixture_id, provider=spec.provider,
                    )
                export_owners[export] = fixture_id
            selected.append((fixture_id, restored, ownership))
        return tuple(selected), export_owners

    def _select_source(self) -> TrustedSourceSelection:
        if self.repository is None:
            raise _fail("FIXTURE_SOURCE_INVALID: repository is required for check/start")
        try:
            selection = self.source_selector(Path(self.repository), self.base_branch)
        except FixtureLifecycleError:
            raise
        except FixtureSourceError as exc:
            raise _fail(f"{exc.code}: {exc.detail}") from None
        except Exception as exc:
            code = _safe_error_code(getattr(exc, "code", None))
            if code is not None:
                raise _fail(code) from None
            raise _fail("FIXTURE_SOURCE_UNAVAILABLE") from None
        try:
            return validate_selection(selection)
        except FixtureSourceError as exc:
            raise _fail(f"{exc.code}: {exc.detail}") from None

    def _prepare(
        self, fixture_ids: Sequence[str], purpose: str
    ) -> _PreparedSelection:
        ids = tuple(fixture_ids)
        if not ids:
            raise _fail("FIXTURE_SELECTION_INVALID: selection must not be empty")
        selected, _exports = self._selected_specs(ids, purpose=purpose)
        selection = self._select_source()
        blobs: dict[str, Any] = {}
        for fixture_id, spec, _ownership in selected:
            if spec.provider != "podman-compose":
                continue
            try:
                blobs[fixture_id] = read_trusted_blob(
                    selection, spec.settings["compose_file"]
                )
            except FixtureSourceError as exc:
                raise _fail(
                    f"{exc.code}: {exc.detail}",
                    fixture_id=fixture_id, provider=spec.provider,
                ) from None
        external_selected = tuple(
            item for item in selected if item[1].provider == "external"
        )
        ambient_snapshot: Mapping[str, str] | None = None
        if external_selected:
            source_ambient: Mapping[str, str] | None
            if callable(self._ambient):
                try:
                    source_ambient = self._ambient()
                except Exception:
                    raise _fail("FIXTURE_CONFIG_INVALID: ambient inputs are unavailable") from None
            elif isinstance(self._ambient, Mapping):
                source_ambient = self._ambient
            else:
                source_ambient = None
            try:
                ambient_snapshot = _ambient_snapshot(external_selected, source_ambient)
            except FixtureLifecycleError as exc:
                raise _fail(exc.code) from None
            if not all(isinstance(value, str) and value for value in ambient_snapshot.values()):
                raise _fail("FIXTURE_CONFIG_INVALID: ambient inputs must be nonempty strings")
        operation_id = _candidate_operation_id(self.store)
        reserved: set[str] = set()
        instance_ids: list[str] = []
        for _item in selected:
            candidate = _candidate_instance_id(self.store, reserved)
            reserved.add(candidate)
            instance_ids.append(candidate)
        operation: dict = {
            "schema": STANDALONE_SCHEMA,
            "operation_id": operation_id,
            "purpose": purpose,
            "trusted_selection": _selection_record(selection),
            "fixture_ids": [item[0] for item in selected],
            "instance_ids": list(instance_ids),
            "phase": FixturePhase.INTENT.value,
            "error": None,
            "cleanup": None,
        }
        records: list[dict] = []
        resolved_views: dict[str, FixtureResolvedInputs] = {}
        for sequence, ((fixture_id, spec, ownership), instance_id) in enumerate(
            zip(selected, instance_ids)
        ):
            source_pin = snapshot = topology = None
            topology_digest = binding = binding_digest = None
            isolation_record = namespace = None
            if spec.provider == "podman-compose":
                if not callable(getattr(self.attestor, "attest", None)) or not callable(
                    getattr(self.allocator, "allocate", None)
                ):
                    raise _fail(
                        "FIXTURE_CONFIG_INVALID: trusted topology attestor and allocator are required",
                        fixture_id=fixture_id, provider=spec.provider,
                    )
                blob = blobs[fixture_id]
                source_pin = blob.pin()
                snapshot = {
                    "name": blob.content_sha256 + ".blob",
                    "size": blob.size,
                    "content_sha256": blob.content_sha256,
                }
                try:
                    attestor = getattr(self.attestor, "attest")
                    allocator = getattr(self.allocator, "allocate")
                    topology = validate_topology_record(
                        attestor(TopologyRequest(
                            selection=selection,
                            source_pin=source_pin,
                            snapshot=snapshot,
                            spec=spec,
                            operation_id=operation_id,
                            fixture_id=fixture_id,
                            instance_id=instance_id,
                            purpose=purpose,
                        )),
                        spec=spec,
                    )
                    topology_digest = canonical_digest(topology)
                    binding = validate_binding_record(
                        allocator(BindingRequest(
                            topology=topology,
                            topology_digest=topology_digest,
                            source_pin=source_pin,
                            spec=spec,
                            operation_id=operation_id,
                            fixture_id=fixture_id,
                            instance_id=instance_id,
                            purpose=purpose,
                        )),
                        topology=topology,
                        topology_digest=topology_digest,
                        operation_id=operation_id,
                        fixture_id=fixture_id,
                        instance_id=instance_id,
                    )
                    binding_digest = canonical_digest(binding)
                except Exception:
                    raise _fail(
                        "FIXTURE_ADMISSION_FAILED: trusted topology or binding attestation is invalid",
                        fixture_id=fixture_id, provider=spec.provider,
                    ) from None
            else:
                assert spec.isolation is not None
                isolation_record = spec.isolation.as_record()
                if spec.isolation.mode == "s3-bucket":
                    namespace = _namespace_for(instance_id)
                assert ambient_snapshot is not None
                try:
                    resolved_views[instance_id] = _resolve_fixture_inputs(
                        spec, ambient_snapshot, namespace
                    )
                except FixtureLifecycleError as exc:
                    raise _fail(
                        exc.code,
                        fixture_id=fixture_id, provider=spec.provider,
                    ) from None
            spec_snapshot = _spec_snapshot(spec)
            records.append({
                "schema": STANDALONE_SCHEMA,
                "operation_id": operation_id,
                "sequence": sequence,
                "fixture_id": fixture_id,
                "provider": spec.provider,
                "instance_id": instance_id,
                "ownership": ownership.value,
                "purpose": purpose,
                "spec": spec_snapshot,
                "spec_sha256": _sha256(spec_snapshot),
                "trusted_selection": _selection_record(selection),
                "source_pin": source_pin,
                "snapshot": snapshot,
                "topology": topology,
                "topology_digest": topology_digest,
                "binding": binding,
                "binding_digest": binding_digest,
                "isolation": isolation_record,
                "namespace": namespace,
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
        try:
            validate_standalone_fixture_set(operation, records, store=self.store)
            _fixture_record_bytes(operation)
            _fixture_record_bytes(_future_envelope(
                operation, instance_ids=operation["instance_ids"]
            ))
            for record in records:
                _fixture_record_bytes(record)
                _fixture_record_bytes(_future_envelope(
                    record, ownership=FixtureOwnership(record["ownership"])
                ))
        except FixtureLifecycleError:
            raise _fail(
                "FIXTURE_CONFIG_INVALID: standalone declarations are invalid",
                operation_id=operation_id,
            ) from None
        return _PreparedSelection(
            fixture_ids=ids,
            selected=selected,
            selection=selection,
            blobs=blobs,
            ambient_snapshot=ambient_snapshot,
            operation_id=operation_id,
            instance_ids=tuple(instance_ids),
            operation=operation,
            records=tuple(records),
            resolved_views=resolved_views,
        )

    # -- reconciliation -------------------------------------------------------

    def _reconcile_locked(self) -> list[_ReconcileResult]:
        _require_authority(self.store)
        scan = _scan_journal(self.store)
        valid, issues = _validate_scan_operation_sets(self.store, scan)
        results: list[_ReconcileResult] = []
        for issue in issues:
            results.append(_ReconcileResult(
                issue.operation_id or "",
                FixturePhase.UNCERTAIN.value,
                issue.code,
                retained_instance_ids=(issue.instance_id,) if issue.instance_id else (),
            ))
        for operation_id, (operation, pinned) in sorted(valid.items()):
            records = [item.record for item in pinned]
            purpose = operation["purpose"]
            phase = operation["phase"]
            current_error = operation.get("error")
            if phase == FixturePhase.CLEANED.value:
                scratch_present = any(
                    _private_path_present(self.store, record) for record in records
                )
                if scratch_present:
                    results.append(_ReconcileResult(
                        operation_id, FixturePhase.UNCERTAIN.value,
                        "FIXTURE_RECORD_INVALID",
                        retained_instance_ids=tuple(operation["instance_ids"]),
                    ))
                else:
                    results.append(_ReconcileResult(
                        operation_id, FixturePhase.CLEANED.value, None,
                        cleaned_instance_ids=tuple(operation["instance_ids"]),
                    ))
                continue
            if phase == FixturePhase.UNCERTAIN.value:
                results.append(_ReconcileResult(
                    operation_id, FixturePhase.UNCERTAIN.value,
                    _safe_error_code((current_error or {}).get("code"))
                    or "FIXTURE_RECOVERY_REQUIRED",
                    retained_instance_ids=tuple(operation["instance_ids"]),
                ))
                continue
            if purpose == PURPOSE_CHECK:
                cleaned, retained, failure = _cleanup_records(
                    store=self.store, registry=self.registry,
                    operation=operation, all_records=records,
                    target_ids=set(operation["instance_ids"]),
                    original_error=current_error,
                )
                results.append(_ReconcileResult(
                    operation_id, operation["phase"], failure,
                    tuple(cleaned), tuple(retained),
                ))
                continue
            # Purpose START.
            if phase == FixturePhase.READY.value:
                targets = {
                    record["instance_id"] for record in records
                    if record["phase"] == FixturePhase.CLEANUP_PENDING.value
                }
                uncertain_ids = [
                    record["instance_id"] for record in records
                    if record["phase"] == FixturePhase.UNCERTAIN.value
                ]
                failure = None
                if targets:
                    _cleaned, _retained, failure = _cleanup_records(
                        store=self.store, registry=self.registry,
                        operation=operation, all_records=records,
                        target_ids=targets, original_error=current_error,
                    )
                cleaned_ids = [
                    record["instance_id"] for record in records
                    if record["phase"] == FixturePhase.CLEANED.value
                ]
                retained_ids = [
                    record["instance_id"] for record in records
                    if record["phase"] not in {
                        FixturePhase.CLEANED.value,
                        FixturePhase.READY.value,
                    }
                ]
                for item in uncertain_ids:
                    if item not in retained_ids:
                        retained_ids.append(item)
                active = any(
                    record["phase"] == FixturePhase.READY.value
                    for record in records
                )
                if (
                    cleaned_ids
                    or operation.get("cleanup") is not None
                    or (not active and not retained_ids)
                ):
                    _update_operation_after_cleanup(
                        self.store, operation, records,
                        failure_code=failure,
                        operation_error=current_error,
                    )
                    cleaned_ids = [
                        record["instance_id"] for record in records
                        if record["phase"] == FixturePhase.CLEANED.value
                    ]
                    retained_ids = [
                        record["instance_id"] for record in records
                        if record["phase"] not in {
                            FixturePhase.CLEANED.value,
                            FixturePhase.READY.value,
                        }
                    ]
                results.append(_ReconcileResult(
                    operation_id, operation["phase"], failure,
                    tuple(cleaned_ids), tuple(retained_ids),
                    active=active,
                ))
                continue
            # Incomplete start before the READY commit: clean all proven-owned
            # resources, never replay the start.
            cleaned, retained, failure = _cleanup_records(
                store=self.store, registry=self.registry,
                operation=operation, all_records=records,
                target_ids=set(operation["instance_ids"]),
                original_error=current_error,
            )
            results.append(_ReconcileResult(
                operation_id, operation["phase"], failure,
                tuple(cleaned), tuple(retained),
            ))
        return results

    def reconcile(self) -> tuple[_ReconcileResult, ...]:
        """Explicit reconciliation entry under the standalone lease."""
        with _mutation_lease(self.store):
            return tuple(self._reconcile_locked())

    # -- provisioning ---------------------------------------------------------

    def _provision_record(
        self,
        *,
        operation: dict,
        records: Sequence[dict],
        record: dict,
        resolved_inputs: FixtureResolvedInputs | None,
    ) -> FixtureConnection:
        _require_authority(self.store)
        fixture_id = record["fixture_id"]
        provider_name = record["provider"]
        try:
            pinned = decode_standalone_instance(
                record,
                expected_operation_id=operation["operation_id"],
                store=self.store,
                operation=operation,
            )
        except FixtureLifecycleError as exc:
            raise _fail(exc.code, fixture_id=fixture_id, provider=provider_name) from None
        spec = pinned.spec
        provider = self.registry.provider_for(provider_name, schema=STANDALONE_SCHEMA)
        if provider_name == "podman-compose":
            _verify_owned_snapshot(self.store, record)
        deadline = self.clock() + spec.startup_timeout_seconds

        def remaining() -> int:
            left = deadline - self.clock()
            if left <= 0:
                raise _fail("FIXTURE_TIMEOUT", fixture_id=fixture_id, provider=provider_name)
            return max(1, int(math.ceil(left)))

        _require_authority(self.store)
        record["phase"] = FixturePhase.PROVISIONING.value
        record["error"] = None
        self.store.write_instance(record)
        try:
            _require_authority(self.store)
            _provider_call(provider.validate, spec, code="FIXTURE_VALIDATION_FAILED")
            timeout = remaining()
            context = _runtime_context(
                record, timeout, resolved_inputs=resolved_inputs,
                startup_deadline=deadline,
            )
            _require_authority(self.store)
            handle = _provider_call(
                provider.provision, spec, context, code="FIXTURE_PROVISION_FAILED"
            )
            remaining()
            if (
                not isinstance(handle, FixtureHandle)
                or handle.fixture_id != fixture_id
                or handle.provider != provider_name
                or handle.instance_id != record["instance_id"]
                or handle.ownership is not pinned.ownership
                or not isinstance(handle.resource_ids, tuple)
                or any(not isinstance(item, str) or not item for item in handle.resource_ids)
            ):
                raise _fail("FIXTURE_IDENTITY_MISMATCH")
            _require_authority(self.store)
            record["handle"] = _handle_record(handle)
            record["phase"] = FixturePhase.PROVISIONED.value
            self.store.write_instance(record)
            timeout = remaining()
            context = _runtime_context(
                record, timeout, resolved_inputs=resolved_inputs,
                startup_deadline=deadline,
            )
            _require_authority(self.store)
            connection = _provider_call(
                provider.await_ready, handle, context, code="FIXTURE_READINESS_FAILED"
            )
            remaining()
            _validate_connection(
                connection, spec,
                namespace=record.get("namespace"),
                resolved_inputs=resolved_inputs,
            )
            remaining()
        except FixtureLifecycleError as exc:
            raise _fail(
                exc.code, fixture_id=fixture_id, provider=provider_name,
                phase=record.get("phase"),
            ) from None
        _require_authority(self.store)
        record["phase"] = FixturePhase.READY.value
        self.store.write_instance(record)
        return connection  # type: ignore[return-value]

    def _execute_check_or_start(
        self,
        *,
        command: str,
        fixture_ids: Sequence[str],
        prepared: _PreparedSelection,
    ) -> StandaloneResult:
        operation = prepared.operation
        records = [dict(record) for record in prepared.records]
        purpose = operation["purpose"]
        with _mutation_lease(self.store):
            _require_authority(self.store)
            reconciled = self._reconcile_locked()
            blocking = [
                result for result in reconciled if result.blocks_new_work
            ]
            if blocking:
                first = blocking[0]
                raise _fail(
                    "FIXTURE_RECOVERY_REQUIRED: an earlier standalone operation is not reconciled",
                    operation_id=first.operation_id or None,
                    phase=first.phase,
                )
            scan = _scan_journal(self.store)
            valid, issues = _validate_scan_operation_sets(self.store, scan)
            if issues:
                raise _fail("FIXTURE_RECORD_INVALID: standalone journal is unsafe")
            if purpose == PURPOSE_START:
                selected_ids = set(prepared.fixture_ids)
                for operation_id, (saved_operation, pinned_saved) in valid.items():
                    if saved_operation["purpose"] != PURPOSE_START:
                        continue
                    for pinned_item in pinned_saved:
                        record = pinned_item.record
                        if (
                            record["fixture_id"] in selected_ids
                            and record["phase"] != FixturePhase.CLEANED.value
                        ):
                            raise _fail(
                                "FIXTURE_OPERATION_EXISTS: fixture already has an active or unresolved start",
                                operation_id=operation_id,
                                fixture_id=record["fixture_id"],
                                provider=record["provider"],
                                phase=record["phase"],
                            )
            existing_namespaces: set[str] = set()
            for record in scan.instance_records:
                namespace = record.get("namespace")
                if isinstance(namespace, str):
                    existing_namespaces.add(namespace)
            for record in records:
                namespace = record.get("namespace")
                if namespace is not None and namespace in existing_namespaces:
                    raise _fail(
                        "FIXTURE_IDENTITY_MISMATCH: allocated namespace is not unique",
                        fixture_id=record["fixture_id"], provider=record["provider"],
                    )
            if self.store.document_exists(self.store.operation_path(prepared.operation_id)):
                raise _fail("FIXTURE_OPERATION_EXISTS", operation_id=prepared.operation_id)
            for record in records:
                if self.store.document_exists(self.store.instance_path(record["instance_id"])):
                    raise _fail("FIXTURE_IDENTITY_MISMATCH")
            _require_authority(self.store)
            self.store.write_operation(operation)
            for record in records:
                _require_authority(self.store)
                self.store.write_instance(record)
            # Create scratch directories only after every intent is durable.
            for record in records:
                _require_authority(self.store)
                try:
                    self.store.private_directory(
                        operation["operation_id"], record["instance_id"]
                    )
                except (OSError, FixtureLifecycleError) as exc:
                    unproven = any(
                        _scratch_state(self.store, item) is _ScratchState.UNPROVEN
                        for item in records
                    )
                    if unproven or (
                        isinstance(exc, FileExistsError)
                        or not all(
                            _scratch_state(self.store, item) in {
                                _ScratchState.ABSENT, _ScratchState.OWNED
                            }
                            for item in records
                        )
                    ):
                        operation["phase"] = FixturePhase.UNCERTAIN.value
                        operation["error"] = _recorded_error(
                            "FIXTURE_RECORD_INVALID", FixturePhase.INTENT.value
                        )
                        operation["cleanup"] = {
                            "cleaned_instance_ids": [],
                            "retained_instance_ids": list(operation["instance_ids"]),
                        }
                        _require_authority(self.store)
                        self.store.write_operation(operation)
                        for item in records:
                            if item["phase"] != FixturePhase.CLEANED.value:
                                item["phase"] = FixturePhase.UNCERTAIN.value
                                item["cleanup"] = None
                                item["error"] = _recorded_error(
                                    "FIXTURE_RECORD_INVALID", FixturePhase.INTENT.value
                                )
                                _require_authority(self.store)
                                self.store.write_instance(item)
                        raise _fail(
                            "FIXTURE_RECORD_INVALID: fixture scratch could not be proven",
                            operation_id=operation["operation_id"],
                            fixture_id=record["fixture_id"], provider=record["provider"],
                        ) from None
                    raise _fail(
                        "FIXTURE_RECORD_INVALID: fixture scratch could not be created",
                        operation_id=operation["operation_id"],
                        fixture_id=record["fixture_id"], provider=record["provider"],
                    ) from None
                if _scratch_state(self.store, record) is not _ScratchState.OWNED:
                    operation["phase"] = FixturePhase.UNCERTAIN.value
                    operation["error"] = _recorded_error(
                        "FIXTURE_RECORD_INVALID", FixturePhase.INTENT.value
                    )
                    operation["cleanup"] = {
                        "cleaned_instance_ids": [],
                        "retained_instance_ids": list(operation["instance_ids"]),
                    }
                    _require_authority(self.store)
                    self.store.write_operation(operation)
                    for item in records:
                        if item["phase"] != FixturePhase.CLEANED.value:
                            item["phase"] = FixturePhase.UNCERTAIN.value
                            item["cleanup"] = None
                            item["error"] = _recorded_error(
                                "FIXTURE_RECORD_INVALID", FixturePhase.INTENT.value
                            )
                            _require_authority(self.store)
                            self.store.write_instance(item)
                    raise _fail(
                        "FIXTURE_RECORD_INVALID: fixture scratch marker is not proven",
                        operation_id=operation["operation_id"],
                        fixture_id=record["fixture_id"], provider=record["provider"],
                    )
            # Publish trusted snapshots before the first provider effect.
            for record in records:
                if record["provider"] != "podman-compose":
                    continue
                _require_authority(self.store)
                blob = prepared.blobs[record["fixture_id"]]
                try:
                    from .fixture_lifecycle import _publish_snapshot

                    _publish_snapshot(self.store, record, blob)
                except FixtureLifecycleError:
                    operation["error"] = _recorded_error(
                        "FIXTURE_RECORD_INVALID", FixturePhase.INTENT.value
                    )
                    _require_authority(self.store)
                    self.store.write_operation(operation)
                    cleaned, retained, _code = _cleanup_records(
                        store=self.store, registry=self.registry,
                        operation=operation, all_records=records,
                        target_ids=set(operation["instance_ids"]),
                        original_error=operation.get("error"),
                    )
                    raise _fail(
                        "FIXTURE_RECORD_INVALID: trusted snapshot could not be published",
                        operation_id=operation["operation_id"],
                        fixture_id=record["fixture_id"], provider=record["provider"],
                    ) from None
            # Provision in requested order; failures clean only this new batch.
            for record in records:
                try:
                    self._provision_record(
                        operation=operation,
                        records=records,
                        record=record,
                        resolved_inputs=prepared.resolved_views.get(record["instance_id"]),
                    )
                except KeyboardInterrupt:
                    operation["error"] = _recorded_error(
                        "FIXTURE_INTERRUPTED", record.get("phase") or FixturePhase.INTENT.value
                    )
                    _require_authority(self.store)
                    self.store.write_operation(operation)
                    _cleanup_records(
                        store=self.store, registry=self.registry,
                        operation=operation, all_records=records,
                        target_ids=set(operation["instance_ids"]),
                        original_error=operation["error"],
                    )
                    raise
                except FixtureLifecycleError as exc:
                    code = _safe_error_code(exc.code) or "FIXTURE_PROVISION_FAILED"
                    recorded = _recorded_error(code, record.get("phase") or FixturePhase.INTENT.value)
                    record["error"] = recorded
                    operation["error"] = recorded
                    _require_authority(self.store)
                    self.store.write_instance(record)
                    self.store.write_operation(operation)
                    cleaned, retained, _failure = _cleanup_records(
                        store=self.store, registry=self.registry,
                        operation=operation, all_records=records,
                        target_ids=set(operation["instance_ids"]),
                        original_error=recorded,
                    )
                    raise _fail(
                        code,
                        operation_id=operation["operation_id"],
                        fixture_id=record["fixture_id"],
                        provider=record["provider"],
                        phase=operation["phase"],
                    ) from None
            if purpose == PURPOSE_START:
                _require_authority(self.store)
                operation["phase"] = FixturePhase.READY.value
                operation["error"] = None
                operation["cleanup"] = None
                self.store.write_operation(operation)
                fixtures = _safe_fixture_entries(operation, [
                    decode_standalone_instance(
                        record,
                        expected_operation_id=operation["operation_id"],
                        store=self.store, operation=operation,
                    ) for record in records
                ])
                return StandaloneResult(
                    command=command,
                    status="STARTED",
                    operation_ids=(operation["operation_id"],),
                    fixture_ids=prepared.fixture_ids,
                    instance_ids=prepared.instance_ids,
                    fixtures=fixtures,
                )
            # Check always transitions to cleanup before returning success.
            _require_authority(self.store)
            operation["phase"] = FixturePhase.CLEANUP_PENDING.value
            self.store.write_operation(operation)
            cleaned, retained, failure = _cleanup_records(
                store=self.store, registry=self.registry,
                operation=operation, all_records=records,
                target_ids=set(operation["instance_ids"]),
                original_error=None,
            )
            if retained:
                raise _fail(
                    failure or "FIXTURE_CLEANUP_INCOMPLETE",
                    operation_id=operation["operation_id"],
                    phase=operation["phase"],
                )
            fixtures = _safe_fixture_entries(operation, [
                decode_standalone_instance(
                    record,
                    expected_operation_id=operation["operation_id"],
                    store=self.store, operation=operation,
                ) for record in records
            ])
            return StandaloneResult(
                command=command,
                status="CHECKED",
                operation_ids=(operation["operation_id"],),
                fixture_ids=prepared.fixture_ids,
                instance_ids=prepared.instance_ids,
                cleaned_instance_ids=tuple(cleaned),
                fixtures=fixtures,
            )

    @classmethod
    def from_configuration(
        cls,
        configuration: object,
        *,
        repository: Path,
        roadmap_path: Path | None = None,
        **kwargs: object,
    ) -> "StandaloneFixtureController":
        """Build a controller from loaded configuration and roadmap metadata."""
        from .roadmap import RoadmapFormatError, parse_roadmap

        specs = getattr(configuration, "fixtures", None)
        if not isinstance(specs, Mapping):
            raise _fail("FIXTURE_CONFIG_INVALID: configuration fixtures are invalid")
        configured_roadmap = roadmap_path
        if configured_roadmap is None:
            configured_roadmap = getattr(configuration, "roadmap_path", None)
        if not isinstance(configured_roadmap, Path):
            raise _fail("FIXTURE_CONFIG_INVALID: roadmap path is required")
        try:
            text = configured_roadmap.read_bytes().decode("utf-8")
            parsed = parse_roadmap(
                text.replace("\r\n", "\n").replace("\r", "\n")
            )
        except (OSError, UnicodeError, RoadmapFormatError) as exc:
            raise _fail("FIXTURE_CONFIG_INVALID: roadmap cannot be confirmed") from exc
        base_branch = parsed.get("base_branch")
        if not isinstance(base_branch, str) or not base_branch:
            raise _fail("FIXTURE_CONFIG_INVALID: roadmap base branch is invalid")
        kwargs.setdefault("repository", repository)
        kwargs.setdefault("base_branch", base_branch)
        kwargs.setdefault("specs", dict(specs))
        return cls(**kwargs)  # type: ignore[arg-type]

    def check(self, fixture_ids: object) -> StandaloneResult:
        ids = self._normalize_ids(fixture_ids)
        prepared = self._prepare(ids, PURPOSE_CHECK)
        return self._execute_check_or_start(
            command="check", fixture_ids=ids, prepared=prepared,
        )

    def start(self, fixture_ids: object) -> StandaloneResult:
        ids = self._normalize_ids(fixture_ids)
        prepared = self._prepare(ids, PURPOSE_START)
        return self._execute_check_or_start(
            command="start", fixture_ids=ids, prepared=prepared,
        )

    # -- stop -----------------------------------------------------------------

    def _resolve_stop_targets(
        self, ids: Sequence[str]
    ) -> tuple[list[tuple[str, dict, dict, list[dict]]], list[str]]:
        """Read-only resolution of every requested fixture before any effect."""
        scan = _scan_journal(self.store)
        valid, issues = _validate_scan_operation_sets(self.store, scan)
        if issues:
            raise _fail("FIXTURE_RECORD_INVALID: standalone journal is unsafe")
        by_fixture: dict[str, list[tuple[dict, dict, PinnedStandalone]]] = {}
        for operation_id, (operation, pinned_records) in valid.items():
            for pinned in pinned_records:
                by_fixture.setdefault(pinned.record["fixture_id"], []).append(
                    (operation, pinned.record, pinned)
                )
        targets: list[tuple[str, dict, dict, list[dict]]] = []
        already_stopped: list[str] = []
        for fixture_id in ids:
            records = by_fixture.get(fixture_id, [])
            if not records:
                raise _fail(
                    "FIXTURE_OPERATION_NOT_FOUND: standalone fixture record is missing",
                    fixture_id=fixture_id,
                )
            start_records = [
                item for item in records if item[1]["purpose"] == PURPOSE_START
            ]
            check_records = [
                item for item in records if item[1]["purpose"] == PURPOSE_CHECK
            ]
            active = [
                item for item in start_records
                if item[1]["phase"] != FixturePhase.CLEANED.value
            ]
            if not active:
                if check_records and not start_records:
                    raise _fail(
                        "FIXTURE_OWNERSHIP_INVALID: check-only fixture cannot be stopped",
                        fixture_id=fixture_id,
                        provider=check_records[0][1]["provider"],
                        phase=check_records[0][1]["phase"],
                    )
                if any(
                    item[0]["phase"] == FixturePhase.UNCERTAIN.value
                    for item in start_records
                ):
                    raise _fail(
                        "FIXTURE_CLEANUP_UNCERTAIN: stopped fixture evidence is uncertain",
                        fixture_id=fixture_id,
                        provider=start_records[0][1]["provider"],
                        phase=FixturePhase.UNCERTAIN.value,
                    )
                if start_records:
                    already_stopped.append(fixture_id)
                    continue
                if check_records:
                    raise _fail(
                        "FIXTURE_OWNERSHIP_INVALID: check-only fixture cannot be stopped",
                        fixture_id=fixture_id,
                        provider=check_records[0][1]["provider"],
                    )
                raise _fail(
                    "FIXTURE_OPERATION_NOT_FOUND: standalone fixture record is missing",
                    fixture_id=fixture_id,
                )
            if len(active) != 1:
                raise _fail(
                    "FIXTURE_RECORD_INVALID: fixture has ambiguous active standalone starts",
                    fixture_id=fixture_id,
                )
            operation, record, pinned = active[0]
            if (
                record["provider"] != "podman-compose"
                or record["ownership"] != FixtureOwnership.OPERATOR.value
                or operation["purpose"] != PURPOSE_START
            ):
                raise _fail(
                    "FIXTURE_OWNERSHIP_INVALID: only operator-owned starts can be stopped",
                    fixture_id=fixture_id, provider=record["provider"],
                )
            sibling_records = [
                item.record for item in valid[operation["operation_id"]][1]
            ]
            if (
                record["phase"] == FixturePhase.UNCERTAIN.value
                or operation["phase"] == FixturePhase.UNCERTAIN.value
                or any(
                    sibling["phase"] == FixturePhase.UNCERTAIN.value
                    for sibling in sibling_records
                )
            ):
                raise _fail(
                    "FIXTURE_CLEANUP_UNCERTAIN: uncertain start requires operator reconciliation",
                    fixture_id=fixture_id,
                    operation_id=operation["operation_id"],
                    provider=record["provider"],
                    phase=FixturePhase.UNCERTAIN.value,
                )
            # Reject a foreign or mismatched saved handle before any effect.
            if pinned.handle is not None and (
                pinned.handle.ownership is not FixtureOwnership.OPERATOR
            ):
                raise _fail(
                    "FIXTURE_OWNERSHIP_INVALID",
                    fixture_id=fixture_id, provider=record["provider"],
                )
            all_records = [
                item.record for item in valid[operation["operation_id"]][1]
            ]
            targets.append((fixture_id, operation, record, all_records))
        return targets, already_stopped

    def stop(self, fixture_ids: object) -> StandaloneResult:
        ids = self._normalize_ids(fixture_ids)
        targets, already_stopped = self._resolve_stop_targets(ids)
        if not targets:
            return StandaloneResult(
                command="stop",
                status="ALREADY_STOPPED",
                fixture_ids=ids,
                already_stopped_fixture_ids=tuple(already_stopped),
            )
        with _mutation_lease(self.store):
            _require_authority(self.store)
            # Re-resolve under the lease to reject a concurrent replacement.
            targets, already_stopped = self._resolve_stop_targets(ids)
            if not targets:
                return StandaloneResult(
                    command="stop",
                    status="ALREADY_STOPPED",
                    fixture_ids=ids,
                    already_stopped_fixture_ids=tuple(already_stopped),
                )
            cleanup_by_operation: dict[str, tuple[dict, list[dict], set[str]]] = {}
            for _fixture_id, operation, record, all_records in targets:
                operation_id = operation["operation_id"]
                if operation_id not in cleanup_by_operation:
                    cleanup_by_operation[operation_id] = (
                        operation, all_records, set(),
                    )
                entry = cleanup_by_operation[operation_id]
                if operation["phase"] != FixturePhase.READY.value:
                    # Incomplete starts clean the whole uncommitted batch.
                    entry[2].update(operation["instance_ids"])
                else:
                    entry[2].add(record["instance_id"])
            all_cleaned: list[str] = []
            all_retained: list[str] = []
            cleaned_fixture_ids: list[str] = []
            failure: str | None = None
            for operation_id, (operation, all_records, target_ids) in cleanup_by_operation.items():
                cleaned, retained, code = _cleanup_records(
                    store=self.store, registry=self.registry,
                    operation=operation, all_records=all_records,
                    target_ids=target_ids,
                    original_error=operation.get("error"),
                )
                all_cleaned.extend(cleaned)
                all_retained.extend(retained)
                failure = failure or code
                for _fixture_id, target_operation, target_record, _records in targets:
                    if target_operation["operation_id"] != operation_id:
                        continue
                    if target_record["instance_id"] in cleaned:
                        if _fixture_id not in cleaned_fixture_ids:
                            cleaned_fixture_ids.append(_fixture_id)
            if all_retained:
                raise _fail(
                    failure or "FIXTURE_CLEANUP_INCOMPLETE",
                    operation_id=next(iter(cleanup_by_operation)),
                    phase=FixturePhase.CLEANUP_PENDING.value,
                )
            fixture_entries: list[dict] = []
            for operation_id, (_operation, all_records, _targets) in cleanup_by_operation.items():
                saved = self.store.read_operation(operation_id)
                if saved is None:
                    continue
                records = []
                for instance_id in saved["instance_ids"]:
                    instance_record = self.store.read_instance(instance_id)
                    if instance_record is not None:
                        records.append(instance_record)
                pinned_items = [
                    decode_standalone_instance(
                        item, expected_operation_id=operation_id,
                        store=self.store, operation=saved,
                    ) for item in records
                ]
                fixture_entries.extend(_safe_fixture_entries(saved, pinned_items))
            return StandaloneResult(
                command="stop",
                status="STOPPED",
                operation_ids=tuple(cleanup_by_operation),
                fixture_ids=ids,
                cleaned_instance_ids=tuple(all_cleaned),
                already_stopped_fixture_ids=tuple(already_stopped),
                fixtures=tuple(fixture_entries),
            )

    # -- status ---------------------------------------------------------------

    def status(self) -> dict:
        """Read-only journal and provider inspection; never creates a lock."""
        if getattr(self.store, "root_symlink", False):
            return {
                "fixtures": [{
                    "fixture_id": None,
                    "provider": None,
                    "operation_id": None,
                    "instance_id": None,
                    "ownership": None,
                    "purpose": None,
                    "phase": FixturePhase.UNCERTAIN.value,
                    "saved_phase": FixturePhase.UNCERTAIN.value,
                    "live_status": "UNKNOWN",
                    "error_code": "FIXTURE_RECORD_INVALID",
                    "cleanup": None,
                }],
                "issues": [{"code": "FIXTURE_RECORD_INVALID", "operation_id": None,
                            "instance_id": None, "fixture_id": None}],
            }
        try:
            scan = _scan_journal(self.store)
        except FixtureLifecycleError:
            return {
                "fixtures": [{
                    "fixture_id": None,
                    "provider": None,
                    "operation_id": None,
                    "instance_id": None,
                    "ownership": None,
                    "purpose": None,
                    "phase": FixturePhase.UNCERTAIN.value,
                    "saved_phase": FixturePhase.UNCERTAIN.value,
                    "live_status": "UNKNOWN",
                    "error_code": "FIXTURE_RECORD_INVALID",
                    "cleanup": None,
                }],
                "issues": [{"code": "FIXTURE_RECORD_INVALID", "operation_id": None,
                            "instance_id": None, "fixture_id": None}],
            }
        issues = list(scan.issues)
        entries: list[dict] = []
        for issue in issues:
            entries.append({
                "fixture_id": issue.fixture_id,
                "provider": issue.provider,
                "operation_id": issue.operation_id,
                "instance_id": issue.instance_id,
                "ownership": None,
                "purpose": None,
                "phase": FixturePhase.UNCERTAIN.value,
                "saved_phase": FixturePhase.UNCERTAIN.value,
                "live_status": "UNKNOWN",
                "error_code": issue.code,
                "operation_phase": None,
                "operation_error_code": None,
                "cleanup": None,
            })
        for operation_id, operation in sorted(scan.operations.items()):
            records = scan.instances.get(operation_id, [])
            try:
                checked, pinned_records, _states = _validate_operation_scratch(
                    self.store, operation, records,
                )
            except FixtureLifecycleError as exc:
                code = _safe_error_code(exc.code) or "FIXTURE_RECORD_INVALID"
                safe_records = records or [
                    {"fixture_id": None, "provider": None, "operation_id": operation_id,
                     "instance_id": None, "ownership": None, "purpose": None,
                     "phase": FixturePhase.UNCERTAIN.value, "error": None,
                     "cleanup": None}
                ]
                raw_operation_phase = operation.get("phase")
                safe_operation_phase = (
                    raw_operation_phase
                    if isinstance(raw_operation_phase, str)
                    and raw_operation_phase in _STANDALONE_OPERATION_PHASES
                    else None
                )
                raw_operation_error = operation.get("error")
                safe_operation_error_code = (
                    _safe_error_code(raw_operation_error.get("code"))
                    if isinstance(raw_operation_error, Mapping)
                    else None
                )
                for record in safe_records:
                    entries.append({
                        "fixture_id": _safe_fixture_id(record.get("fixture_id")),
                        "provider": record.get("provider") if record.get("provider") in _PROVIDER_NAMES else None,
                        "operation_id": operation_id,
                        "instance_id": record.get("instance_id") if isinstance(record.get("instance_id"), str) and _INSTANCE_ID.fullmatch(record["instance_id"]) else None,
                        "ownership": record.get("ownership") if record.get("ownership") in ("OPERATOR", "EXTERNAL") else None,
                        "purpose": _standalone_purpose(record.get("purpose")),
                        "phase": FixturePhase.UNCERTAIN.value,
                        "saved_phase": FixturePhase.UNCERTAIN.value,
                        "live_status": "UNKNOWN",
                        "error_code": code,
                        "operation_phase": safe_operation_phase,
                        "operation_error_code": safe_operation_error_code,
                        "cleanup": None,
                    })
                continue
            for pinned in pinned_records:
                record = pinned.record
                error = record.get("error") or {}
                cleanup = _validate_cleanup(pinned.ownership, record.get("cleanup"))
                if pinned.ownership is FixtureOwnership.OPERATOR:
                    try:
                        provider = self.registry.provider_for(
                            record["provider"], schema=STANDALONE_SCHEMA
                        )
                        live = _provider_status(provider, pinned.spec, pinned.context)
                    except Exception:
                        live = FixtureStatus.UNKNOWN.value
                    if live not in {
                        FixtureStatus.ABSENT.value,
                        FixtureStatus.READY.value,
                        FixtureStatus.UNKNOWN.value,
                    }:
                        live = FixtureStatus.UNKNOWN.value
                else:
                    live = FixtureStatus.UNKNOWN.value
                entries.append({
                    "fixture_id": record["fixture_id"],
                    "provider": record["provider"],
                    "operation_id": record["operation_id"],
                    "instance_id": record["instance_id"],
                    "ownership": record["ownership"],
                    "purpose": record["purpose"],
                    "phase": record["phase"],
                    "saved_phase": record["phase"],
                    "live_status": live,
                    "error_code": _safe_error_code(error.get("code")),
                    "operation_phase": checked["phase"],
                    "operation_error_code": _safe_error_code(
                        (checked.get("error") or {}).get("code")
                    ),
                    "cleanup": None if cleanup is None else {
                        "destroyed": cleanup["destroyed"],
                        "disposition": cleanup["disposition"],
                    },
                })
        entries.sort(key=lambda item: (
            item.get("fixture_id") or "",
            item.get("operation_id") or "",
            item.get("instance_id") or "",
        ))
        return {
            "fixtures": entries,
            "issues": [
                {
                    "code": issue.code,
                    "operation_id": issue.operation_id,
                    "instance_id": issue.instance_id,
                    "fixture_id": issue.fixture_id,
                }
                for issue in issues
            ],
        }

    def render_status(self) -> str:
        return render_status(self.status())


FixtureStandaloneController = StandaloneFixtureController
StandaloneManager = StandaloneFixtureController
FixtureStandaloneManager = StandaloneFixtureController
standalone_state_root = standalone_state_directory
decode_operation = decode_standalone_operation
decode_instance = decode_standalone_instance
validate_operation = decode_standalone_operation
validate_instance = decode_standalone_instance


def render_fixture_list(specs: Mapping[str, FixtureSpec]) -> str:
    """Render sorted validated fixture declarations without runtime access."""
    lines = []
    for fixture_id in sorted(specs):
        spec = specs[fixture_id]
        if not isinstance(spec, FixtureSpec) or spec.fixture_id != fixture_id:
            raise _fail("FIXTURE_CONFIG_INVALID: fixture definition is missing",
                        fixture_id=fixture_id)
        lines.append(f"{fixture_id}\t{spec.provider}")
    return "".join(line + "\n" for line in lines)


def dispatch_standalone_command(
    command: str,
    *,
    controller: StandaloneFixtureController,
    selection: object = None,
) -> StandaloneResult | dict:
    """Narrow internal dispatcher for tests and later FIXTURE-06-C admission.

    There is deliberately no environment-variable public bypass. The public
    CLI never calls this entry before final qualification.
    """
    if not isinstance(controller, StandaloneFixtureController):
        raise _fail("FIXTURE_CONFIG_INVALID: standalone controller is required")
    if command == "check":
        return controller.check(selection)
    if command == "start":
        return controller.start(selection)
    if command == "stop":
        return controller.stop(selection)
    if command == "status":
        return controller.status()
    raise _fail("FIXTURE_CONFIG_INVALID: unsupported standalone command")


StandaloneController = StandaloneFixtureController


def run_internal_fixtures(
    argv: Sequence[str],
    *,
    controller: StandaloneFixtureController,
    config_argument: str | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    """Narrow internal CLI dispatch for tests and later FIXTURE-06-C admission.

    This is never reachable from the public ``main`` dispatcher before final
    qualification and has no environment-variable bypass authority.
    """
    from .cli import parser

    out = sys.stdout if stdout is None else stdout
    err = sys.stderr if stderr is None else stderr
    try:
        args = parser().parse_args(list(argv))
    except SystemExit as exc:
        code = exc.code
        return code if isinstance(code, int) else 2
    if getattr(args, "command", None) != "fixtures":
        print("Use grind fixtures --help for valid options.", file=err)
        return 2
    if not isinstance(controller, StandaloneFixtureController):
        raise _fail("FIXTURE_CONFIG_INVALID: standalone controller is required")
    subcommand = args.fixtures_command
    selected_config = (
        str(args.fixtures_conf) if getattr(args, "fixtures_conf", None) is not None
        else config_argument
    )
    if subcommand == "list":
        print(render_fixture_list(controller.specs), end="", file=out)
        return 0
    selection: tuple[str, ...] = ()
    try:
        if subcommand in ("check", "start", "stop"):
            try:
                selection = normalize_cli_selection(args.selection)
            except FixtureSelectionError as exc:
                raise _fail(str(exc)) from None
        if subcommand == "status":
            print(render_status(controller.status()), end="", file=out)
            return 0
        result = dispatch_standalone_command(
            subcommand, controller=controller, selection=selection,
        )
        if isinstance(result, Mapping):
            print(render_status(result), end="", file=out)
        else:
            for entry in result.fixtures:
                print(render_fixture_diagnostic(entry), file=out)
            print(f"STATUS: {result.status}", file=out)
        return 0
    except (FixtureLifecycleError, ValueError) as exc:
        print(format_internal_failure(
            exc, command=subcommand, fixture_ids=selection,
            config_argument=selected_config,
        ), file=err)
        return 2
