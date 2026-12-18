"""Bounded, read-only inspection of fixture declarations and workflow journals.

The fixture diagnostic view never acquires locks, creates directories, writes
records, reads ambient input or contacts a provider. Workflow lifecycle records
are validated with the existing strict lifecycle validators; the separate
repo-wide standalone journal is never inspected here.
"""
from __future__ import annotations

import json
import os
import re
import stat
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from . import fixture_selection, fixture_workflow
from .diagnostic_state import _safe_pr_identifier
from .recovery import RecoveryError, validate_attempt
from .fixture_lifecycle import (
    SCHEMA_V1,
    SCHEMA_V2,
    FixtureLifecycleError,
    FixtureOwnership,
    FixtureStore,
    _INSTANCE_ID,
    _PinnedFixture,
    _SAFE_ERROR_CODES,
    _SAFE_TOKEN,
    _declared_read_schema,
    _reject_excessive_record_nesting,
    _record_error,
    _sha256,
    _validate_cleanup,
    _validate_fixture_set,
    _validate_instance,
    _validate_operation,
)
from .fixture_spec import FixtureSpec, validate_fixture_id

MAX_FIXTURE_RECORD_BYTES = 1024 * 1024
MAX_FIXTURE_DIRECTORY_ENTRIES = 500
MAX_FIXTURE_RECORDS = 1000
MAX_PR_ROWS = 1000
_ATTEMPT_ABSENT = "ABSENT"
_ATTEMPT_INVALID = "INVALID"
_ATTEMPT_USABLE = "USABLE"
_ATTEMPT_STAGES = frozenset({
    "PLAN", "BLOCKER", "CODE", "VERIFY", "PUBLISH", "WAIT_CI",
    "REVIEW", "REPLAN", "CODE_FIXUP", "FIXUP", "WAIT_MERGE",
})
_ATTEMPT_NUMERIC_SUFFIX = re.compile(r"[0-9]{8,}")
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_NONBLOCK
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


@dataclass(frozen=True)
class FixtureDefinitionView:
    fixture_id: str
    provider: str
    startup_timeout_seconds: int
    readiness_type: str
    isolation_mode: str
    export_names: tuple[str, ...]
    environment_names: tuple[str, ...]


@dataclass(frozen=True)
class FixtureInstanceView:
    fixture_id: str | None
    provider: str | None
    instance_id: str | None
    ownership: str | None
    phase: str
    error_code: str | None
    cleanup_disposition: str | None
    cleanup_destroyed: bool | None
    schema: str | None
    provenance_sha256: str | None = None
    source_commit: str | None = None
    source_content_sha256: str | None = None
    blob_oid: str | None = None
    topology_digest: str | None = None
    binding_digest: str | None = None
    spec_sha256: str | None = None
    isolation_mode: str | None = None
    namespace_recorded: bool = False


@dataclass(frozen=True)
class FixtureOperationView:
    operation_id: str
    pr_id: str | None
    stage: str | None
    schema: str | None
    phase: str
    error_code: str | None
    ownerships: tuple[str, ...]
    workload_launched: bool | None
    cleanup_cleaned: int | None
    cleanup_retained: int | None
    source_commit: str | None
    provenance_sha256: str | None
    topology_recorded: bool
    instances: tuple[FixtureInstanceView, ...]
    uncertain: bool


@dataclass(frozen=True)
class FixturePRView:
    pr_id: str
    current_requirement: tuple[str, ...] | None
    current_status: str
    saved_selection_status: str
    saved_cli_additions: tuple[str, ...] = ()
    saved_effective: tuple[str, ...] = ()
    attempt_status: str = "N/A"
    attempt_fixture_ids: tuple[str, ...] = ()
    operation_status: str = "N/A"
    operation_phase: str | None = None
    operation_error_code: str | None = None


@dataclass(frozen=True)
class FixtureDiagnosticView:
    definitions: tuple[FixtureDefinitionView, ...]
    current_roadmap_status: str
    journal_status: str
    operations: tuple[FixtureOperationView, ...]
    instances: tuple[FixtureInstanceView, ...]
    prs: tuple[FixturePRView, ...]
    pr_rows_truncated: bool
    issues: int
    truncated: bool
    invalid: bool
    concurrent_change: bool
    operation_files: int
    instance_files: int
    saved_state_status: str
    invalid_pr_identifiers: int = 0
    missing_association: bool = False
    malformed_saved_attempt: bool = False

    @property
    def requires_reconciliation(self) -> bool:
        if (self.invalid or self.truncated or self.concurrent_change or self.issues
                or self.pr_rows_truncated or self.invalid_pr_identifiers
                or self.missing_association or self.malformed_saved_attempt
                or self.saved_state_status.startswith("INVALID")
                or self.journal_status.startswith(("INVALID", "TRUNCATED", "UNCERTAIN"))):
            return True
        if any(
            operation.uncertain
            or operation.phase in {"CLEANUP_PENDING", "UNCERTAIN"}
            or (operation.cleanup_retained or 0) > 0
            for operation in self.operations
        ):
            return True
        if any(
            instance.phase in {"CLEANUP_PENDING", "UNCERTAIN"}
            for instance in self.instances
        ):
            return True
        if any(
            pr.saved_selection_status.startswith("INVALID")
            or pr.attempt_status.startswith("INVALID")
            or pr.operation_status.startswith("UNCERTAIN")
            for pr in self.prs
        ):
            return True
        return False


@dataclass
class _ReadRecord:
    name: str
    record: dict
    raw: bytes
    identity: tuple[int, int, int, int, int]


@dataclass
class _DirectoryEntry:
    name: str
    info: os.stat_result | None


@dataclass(frozen=True)
class _DirectoryScanResult:
    status: str
    entries: tuple[_DirectoryEntry, ...] = ()


@dataclass(frozen=True)
class _ValidatedOperationEvidence:
    operation: dict
    pinned: tuple[_PinnedFixture, ...]
    fixture_ids: tuple[str, ...]


def _safe_fixture_id(value: object) -> str | None:
    try:
        return validate_fixture_id(value)
    except Exception:
        return None


def _safe_error_code(value: object) -> str | None:
    return value if isinstance(value, str) and value in _SAFE_ERROR_CODES else None


def _safe_token(value: object) -> str | None:
    return value if isinstance(value, str) and _SAFE_TOKEN.fullmatch(value) else None


def _attempt_shape(entry: Mapping, pid: str) -> str:
    """Classify saved attempt evidence using only offline shape rules."""
    if "execution" not in entry or entry.get("execution") is None:
        return _ATTEMPT_ABSENT
    record = entry.get("execution")
    if not isinstance(record, dict):
        return _ATTEMPT_INVALID
    try:
        validate_attempt(record, pid)
    except (RecoveryError, TypeError):
        return _ATTEMPT_INVALID
    if record.get("stage") not in _ATTEMPT_STAGES:
        return _ATTEMPT_INVALID
    attempt_id = record.get("id")
    if not isinstance(attempt_id, str) or not attempt_id.startswith(pid + "-"):
        return _ATTEMPT_INVALID
    if _ATTEMPT_NUMERIC_SUFFIX.fullmatch(attempt_id[len(pid) + 1:]) is None:
        return _ATTEMPT_INVALID
    return _ATTEMPT_USABLE


def _safe_instance_id(value: object) -> str | None:
    return value if isinstance(value, str) and _INSTANCE_ID.fullmatch(value) else None


def _directory_info_ok(info: os.stat_result, *, private: bool) -> bool:
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        return False
    if private and stat.S_IMODE(info.st_mode) & 0o077:
        return False
    return True


def _open_named_directory(parent_fd: int, name: str, *, private: bool) -> tuple[int | None, str]:
    try:
        info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None, "MISSING"
    except OSError:
        return None, "INVALID"
    if not _directory_info_ok(info, private=private):
        return None, "INVALID"
    fd: int | None = None
    try:
        fd = os.open(name, _DIR_FLAGS, dir_fd=parent_fd)
        opened = os.fstat(fd)
        if (
            not _directory_info_ok(opened, private=private)
            or (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino)
        ):
            raise OSError("named directory validation failed")
    except OSError:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        return None, "INVALID"
    return fd, "PRESENT"


def _scan_directory_fd(fd: int) -> _DirectoryScanResult:
    entries: list[_DirectoryEntry] = []
    try:
        with os.scandir(fd) as iterator:
            for entry in iterator:
                if len(entries) >= MAX_FIXTURE_DIRECTORY_ENTRIES:
                    return _DirectoryScanResult("TRUNCATED")
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError:
                    info = None
                entries.append(_DirectoryEntry(entry.name, info))
    except OSError:
        return _DirectoryScanResult("ERROR")
    entries.sort(key=lambda item: item.name)
    return _DirectoryScanResult("OK", tuple(entries))


def _directory_identity(fd: int) -> tuple[int, int] | None:
    try:
        info = os.fstat(fd)
    except OSError:
        return None
    return info.st_dev, info.st_ino


def _named_directory_matches(
    parent_fd: int, name: str, identity: tuple[int, int] | None
) -> bool:
    if identity is None:
        return False
    try:
        info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except OSError:
        return False
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        return False
    return (info.st_dev, info.st_ino) == identity


def _identity_from_stat(info: os.stat_result) -> tuple[int, int, int, int, int]:
    return (
        info.st_dev,
        info.st_ino,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def _read_strict_record(dir_fd: int, name: str) -> _ReadRecord:
    if not name.endswith(".json"):
        raise _record_error("fixture journal contains a non-record entry")
    try:
        before = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except OSError:
        raise _record_error("fixture record is unreadable") from None
    if stat.S_ISLNK(before.st_mode):
        raise _record_error("fixture record is a symlink")
    if not stat.S_ISREG(before.st_mode):
        raise _record_error("fixture record is not a regular file")
    if stat.S_IMODE(before.st_mode) & 0o077:
        raise _record_error("fixture record is not private")
    if before.st_size > MAX_FIXTURE_RECORD_BYTES:
        raise _record_error("fixture record exceeds its size bound")
    try:
        descriptor = os.open(name, _FILE_FLAGS, dir_fd=dir_fd)
    except OSError:
        raise _record_error("fixture record is unreadable") from None
    try:
        opened = os.fstat(descriptor)
        if stat.S_ISLNK(opened.st_mode) or not stat.S_ISREG(opened.st_mode):
            raise _record_error("fixture record is not a regular file")
        if stat.S_IMODE(opened.st_mode) & 0o077:
            raise _record_error("fixture record is not private")
        if opened.st_size > MAX_FIXTURE_RECORD_BYTES:
            raise _record_error("fixture record exceeds its size bound")
        blocks: list[bytes] = []
        total = 0
        while True:
            block = os.read(descriptor, min(65536, MAX_FIXTURE_RECORD_BYTES + 1 - total))
            if not block:
                break
            total += len(block)
            if total > MAX_FIXTURE_RECORD_BYTES:
                raise _record_error("fixture record exceeds its size bound")
            blocks.append(block)
    except OSError:
        raise _record_error("fixture record is unreadable") from None
    finally:
        try:
            os.close(descriptor)
        except OSError:
            pass
    payload = b"".join(blocks)
    if not payload:
        raise _record_error("fixture record is empty")
    _reject_excessive_record_nesting(payload)
    try:
        value = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
        raise _record_error("fixture record is not valid JSON") from None
    if not isinstance(value, dict) or not _declared_read_schema(value.get("schema")):
        raise _record_error("fixture record does not match the lifecycle schema")
    try:
        after = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except OSError:
        raise _record_error("fixture record is unreadable") from None
    if _identity_from_stat(before) != _identity_from_stat(opened) or (
        _identity_from_stat(after) != _identity_from_stat(before)
    ):
        raise _record_error("fixture record changed during read")
    return _ReadRecord(name, value, payload, _identity_from_stat(after))


def _verify_record_unchanged(dir_fd: int, record: _ReadRecord) -> bool:
    try:
        info = os.stat(record.name, dir_fd=dir_fd, follow_symlinks=False)
        if _identity_from_stat(info) != record.identity:
            return False
        descriptor = os.open(record.name, _FILE_FLAGS, dir_fd=dir_fd)
        try:
            opened = os.fstat(descriptor)
            if _identity_from_stat(opened) != record.identity:
                return False
            blocks: list[bytes] = []
            total = 0
            while True:
                block = os.read(descriptor, min(65536, MAX_FIXTURE_RECORD_BYTES + 1 - total))
                if not block:
                    break
                total += len(block)
                if total > MAX_FIXTURE_RECORD_BYTES:
                    return False
                blocks.append(block)
        finally:
            os.close(descriptor)
    except OSError:
        return False
    return b"".join(blocks) == record.raw


def _definition_view(spec: FixtureSpec) -> FixtureDefinitionView:
    fixture_id = validate_fixture_id(spec.fixture_id)
    provider = spec.provider if spec.provider in ("external", "podman-compose") else "INVALID"
    timeout = spec.startup_timeout_seconds if (
        type(spec.startup_timeout_seconds) is int and 1 <= spec.startup_timeout_seconds <= 3600
    ) else 0
    readiness_type = spec.readiness.get("type")
    if not isinstance(readiness_type, str) or readiness_type not in ("http", "s3"):
        readiness_type = "INVALID"
    isolation_mode = spec.isolation.mode if spec.isolation is not None and spec.isolation.mode in (
        "s3-bucket", "probe-only"
    ) else "N/A"
    export_names = tuple(sorted(name for name in spec.exports if isinstance(name, str)))
    settings = spec.settings
    if provider == "external":
        raw_environment = settings.get("environment", ())
        environment_names = tuple(
            name for name in raw_environment
            if isinstance(name, str)
        ) if isinstance(raw_environment, Sequence) and not isinstance(raw_environment, (str, bytes)) else ()
    else:
        generated = settings.get("generated_env", {})
        ports = settings.get("ports", {})
        names: set[str] = set()
        if isinstance(generated, Mapping):
            names.update(str(name) for name in generated)
        if isinstance(ports, Mapping):
            names.update(str(name) for name in ports)
        environment_names = tuple(sorted(names))
    return FixtureDefinitionView(
        fixture_id=fixture_id,
        provider=provider,
        startup_timeout_seconds=timeout,
        readiness_type=readiness_type,
        isolation_mode=isolation_mode,
        export_names=export_names,
        environment_names=environment_names,
    )


def _validate_operation_cleanup(operation: dict) -> dict | None:
    if "cleanup" not in operation or operation.get("cleanup") is None:
        return None
    value = operation["cleanup"]
    if not isinstance(value, dict) or set(value) != {
        "cleaned_instance_ids", "retained_instance_ids",
    }:
        raise _record_error("operation cleanup disposition is malformed")
    cleaned = value["cleaned_instance_ids"]
    retained = value["retained_instance_ids"]
    for items in (cleaned, retained):
        if (
            not isinstance(items, list)
            or any(_safe_instance_id(item) is None for item in items)
            or len(set(items)) != len(items)
        ):
            raise _record_error("operation cleanup identities are malformed")
    if set(cleaned) & set(retained):
        raise _record_error("operation cleanup identities overlap")
    if set(cleaned) | set(retained) != set(operation["instance_ids"]):
        raise _record_error("operation cleanup disposition does not cover its instances")
    return value


def _instance_view(
    record: dict | None,
    *,
    instance_id: str,
    override_uncertain: bool = False,
) -> FixtureInstanceView:
    if record is None:
        return FixtureInstanceView(
            fixture_id=None,
            provider=None,
            instance_id=_safe_instance_id(instance_id),
            ownership=None,
            phase="UNCERTAIN",
            error_code="FIXTURE_RECORD_INVALID",
            cleanup_disposition=None,
            cleanup_destroyed=None,
            schema=None,
        )
    fixture_id = _safe_fixture_id(record.get("fixture_id"))
    provider = record.get("provider") if record.get("provider") in ("external", "podman-compose") else None
    ownership = record.get("ownership") if record.get("ownership") in (
        "ATTEMPT", "EXTERNAL", "OPERATOR",
    ) else None
    schema = record.get("schema") if record.get("schema") in (SCHEMA_V1, SCHEMA_V2) else None
    error = record.get("error")
    error_code = _safe_error_code(error.get("code")) if isinstance(error, Mapping) else None
    cleanup_destroyed = None
    cleanup_disposition = None
    if ownership in ("ATTEMPT", "EXTERNAL") and not override_uncertain:
        try:
            cleanup = _validate_cleanup(FixtureOwnership(ownership), record.get("cleanup"))
        except FixtureLifecycleError:
            cleanup = None
        if cleanup is not None:
            cleanup_destroyed = cleanup["destroyed"]
            cleanup_disposition = cleanup["disposition"]
    phase = record.get("phase")
    if not isinstance(phase, str) or phase not in {
        "INTENT", "PROVISIONING", "PROVISIONED", "READY", "LAUNCHING", "ACTIVE",
        "QUIESCING", "CLEANUP_PENDING", "CLEANED", "UNCERTAIN",
    }:
        phase = "UNCERTAIN"
    provenance_sha = None
    source_commit = None
    source_content_sha = None
    blob_oid = None
    topology_digest = None
    binding_digest = None
    spec_sha256 = None
    isolation_mode = None
    namespace_recorded = False
    if schema == SCHEMA_V1:
        trusted = record.get("trusted_source")
        if isinstance(trusted, Mapping) and isinstance(trusted.get("digest"), str):
            provenance_sha = trusted["digest"]
    elif schema == SCHEMA_V2 and not override_uncertain:
        trusted_selection = record.get("trusted_selection")
        if isinstance(trusted_selection, Mapping) and isinstance(trusted_selection.get("commit"), str):
            source_commit = trusted_selection["commit"]
        spec_sha256 = record.get("spec_sha256") if isinstance(record.get("spec_sha256"), str) else None
        if provider == "podman-compose":
            source_pin = record.get("source_pin")
            if isinstance(source_pin, Mapping):
                source_content_sha = (
                    source_pin.get("content_sha256")
                    if isinstance(source_pin.get("content_sha256"), str) else None
                )
                blob_oid = source_pin.get("blob_oid") if isinstance(source_pin.get("blob_oid"), str) else None
                if isinstance(source_pin.get("commit"), str):
                    source_commit = source_pin["commit"]
            topology_digest = (
                record.get("topology_digest") if isinstance(record.get("topology_digest"), str) else None
            )
            binding_digest = (
                record.get("binding_digest") if isinstance(record.get("binding_digest"), str) else None
            )
        else:
            isolation = record.get("isolation")
            if isinstance(isolation, Mapping) and isolation.get("mode") in ("s3-bucket", "probe-only"):
                isolation_mode = isolation["mode"]
            namespace_recorded = record.get("namespace") is not None
    if override_uncertain:
        phase = "UNCERTAIN"
        error_code = "FIXTURE_RECORD_INVALID"
        cleanup_destroyed = None
        cleanup_disposition = None
    return FixtureInstanceView(
        fixture_id=fixture_id,
        provider=provider,
        instance_id=_safe_instance_id(record.get("instance_id")) or _safe_instance_id(instance_id),
        ownership=ownership,
        phase=phase,
        error_code=error_code,
        cleanup_disposition=cleanup_disposition,
        cleanup_destroyed=cleanup_destroyed,
        schema=schema,
        provenance_sha256=provenance_sha,
        source_commit=source_commit,
        source_content_sha256=source_content_sha,
        blob_oid=blob_oid,
        topology_digest=topology_digest,
        binding_digest=binding_digest,
        spec_sha256=spec_sha256,
        isolation_mode=isolation_mode,
        namespace_recorded=namespace_recorded,
    )


def _operation_metadata(record: dict) -> tuple[str | None, str | None, str | None, str | None, bool | None]:
    validated: dict | None = None
    try:
        validated = _validate_operation(record)
    except FixtureLifecycleError:
        validated = None
    if validated is None:
        return None, None, None, None, None
    pr_id = _safe_pr_identifier(validated.get("pr_id"))
    stage = validated.get("stage") if isinstance(validated.get("stage"), str) else None
    schema = validated.get("schema") if validated.get("schema") in (SCHEMA_V1, SCHEMA_V2) else None
    error = validated.get("error")
    error_code = _safe_error_code(error.get("code")) if isinstance(error, Mapping) else None
    workload = validated.get("workload")
    launched = workload.get("launched") if isinstance(workload, Mapping) and type(workload.get("launched")) is bool else None
    return pr_id, stage, schema, error_code, launched


def _uncertain_operation_view(
    operation_id: str,
    record: dict | None,
    records_by_instance: Mapping[str, dict | None],
) -> FixtureOperationView:
    pr_id = stage = schema = error_code = launched = None
    instance_ids: list[str] = []
    workload_launched = None
    if record is not None:
        pr_id, stage, schema, error_code, launched = _operation_metadata(record)
        workload_launched = launched
        raw_ids = record.get("instance_ids")
        if isinstance(raw_ids, list):
            instance_ids = [item for item in raw_ids if _safe_instance_id(item)]
    else:
        instance_ids = []
    nodes: list[FixtureInstanceView] = []
    for instance_id in instance_ids:
        node_record = records_by_instance.get(instance_id)
        validated_ok = False
        if record is not None and node_record is not None:
            try:
                validated_operation = _validate_operation(record)
                _validate_instance(
                    node_record,
                    expected_operation_id=validated_operation["operation_id"],
                    store=None,
                    operation=validated_operation,
                )
            except FixtureLifecycleError:
                validated_ok = False
            else:
                validated_ok = True
        if not validated_ok:
            node_record = None
        nodes.append(_instance_view(node_record, instance_id=instance_id, override_uncertain=True))
    return FixtureOperationView(
        operation_id=operation_id,
        pr_id=pr_id,
        stage=stage,
        schema=schema,
        phase="UNCERTAIN",
        error_code="FIXTURE_RECORD_INVALID",
        ownerships=tuple(sorted({node.ownership for node in nodes if node.ownership is not None})),
        workload_launched=workload_launched,
        cleanup_cleaned=None,
        cleanup_retained=None,
        source_commit=None,
        provenance_sha256=None,
        topology_recorded=False,
        instances=tuple(nodes),
        uncertain=True,
    )


def _valid_operation_view(
    operation: dict,
    pinned: Sequence,
) -> FixtureOperationView:
    schema = operation["schema"]
    instances = [item.record for item in pinned]
    ownerships = tuple(sorted({item["ownership"] for item in instances}))
    cleanup = _validate_operation_cleanup(operation)
    cleaned = len(cleanup["cleaned_instance_ids"]) if cleanup is not None else None
    retained = len(cleanup["retained_instance_ids"]) if cleanup is not None else None
    source_commit = None
    provenance_sha = None
    if schema == SCHEMA_V2:
        selection = operation["trusted_selection"]
        source_commit = selection["commit"]
        provenance_sha = _sha256(selection)
    else:
        provenance_sha = operation["trusted_source"]["digest"]
    nodes = tuple(_instance_view(record, instance_id=record["instance_id"]) for record in instances)
    topology_recorded = schema == SCHEMA_V2 and any(
        record.get("topology_digest") is not None for record in instances
    )
    error = operation.get("error")
    error_code = _safe_error_code(error.get("code")) if isinstance(error, Mapping) else None
    return FixtureOperationView(
        operation_id=operation["operation_id"],
        pr_id=operation["pr_id"],
        stage=operation["stage"],
        schema=schema,
        phase=operation["phase"],
        error_code=error_code,
        ownerships=ownerships,
        workload_launched=operation["workload"]["launched"],
        cleanup_cleaned=cleaned,
        cleanup_retained=retained,
        source_commit=source_commit,
        provenance_sha256=provenance_sha,
        topology_recorded=topology_recorded,
        instances=nodes,
        uncertain=False,
    )


def _scan_workflow_journal(
    state_dir: Path | None,
) -> tuple[
    str,
    list[FixtureOperationView],
    int,
    int,
    int,
    int,
    bool,
    bool,
    bool,
    dict[str, _ValidatedOperationEvidence],
]:
    """Return journal status, views, counts, flags and ephemeral correlation evidence."""
    if state_dir is None:
        return (
            "N/A (no workflow state directory)", [], 0, 0, 0, 0, False, False, False, {},
        )
    try:
        state_info = os.lstat(state_dir)
    except FileNotFoundError:
        return (
            "N/A (workflow state directory not initialized)", [], 0, 0, 0, 0, False, False, False, {},
        )
    except OSError:
        return (
            "INVALID (workflow state directory unreadable)", [], 0, 0, 0, 0, False, True, False, {},
        )
    if stat.S_ISLNK(state_info.st_mode) or not stat.S_ISDIR(state_info.st_mode):
        return ("INVALID (workflow state directory unsafe)", [], 0, 0, 0, 0, False, True, False, {})
    try:
        state_fd = os.open(state_dir, _DIR_FLAGS)
    except OSError:
        return (
            "INVALID (workflow state directory unreadable)", [], 0, 0, 0, 0, False, True, False, {},
        )
    fixtures_fd: int | None = None
    operations_fd: int | None = None
    instances_fd: int | None = None
    try:
        state_identity = _directory_identity(state_fd)
        if state_identity is None:
            return (
                "INVALID (workflow state directory unreadable)", [], 0, 0, 0, 0, False, True, False, {},
            )
        fixtures_fd, fixtures_status = _open_named_directory(
            state_fd, "fixtures", private=True,
        )
        if fixtures_status == "MISSING":
            return (
                "N/A (fixture journal not initialized)", [], 0, 0, 0, 0, False, False, False, {},
            )
        if fixtures_fd is None:
            return ("INVALID (fixture journal directory unsafe)", [], 0, 0, 0, 0, False, True, False, {})
        fixtures_identity = _directory_identity(fixtures_fd)
        if fixtures_identity is None:
            return (
                "INVALID (fixture journal directory unreadable)", [], 0, 0, 0, 0, False, True, False, {},
            )
        operations_fd, operations_status = _open_named_directory(
            fixtures_fd, "operations", private=True,
        )
        instances_fd, instances_status = _open_named_directory(
            fixtures_fd, "instances", private=True,
        )
        if operations_status == "INVALID" or instances_status == "INVALID":
            return (
                "INVALID (fixture journal subdirectory unsafe)", [], 0, 0, 0, 0, False, True, False, {},
            )
        if operations_status == "MISSING" and instances_status == "MISSING":
            return (
                "N/A (fixture journal not initialized)", [], 0, 0, 0, 0, False, False, False, {},
            )
        if operations_status == "MISSING" or instances_status == "MISSING":
            return (
                "INVALID (fixture journal subdirectory missing)", [], 0, 0, 0, 0, False, True, False, {},
            )
        if operations_fd is None or instances_fd is None:
            return (
                "INVALID (fixture journal subdirectory unsafe)", [], 0, 0, 0, 0, False, True, False, {},
            )
        operations_dir_identity = _directory_identity(operations_fd)
        instances_dir_identity = _directory_identity(instances_fd)
        if operations_dir_identity is None or instances_dir_identity is None:
            return (
                "INVALID (fixture journal directory unreadable)", [], 0, 0, 0, 0, False, True, False, {},
            )
        operations_scan = _scan_directory_fd(operations_fd)
        instances_scan = _scan_directory_fd(instances_fd)
        if operations_scan.status == "ERROR" or instances_scan.status == "ERROR":
            return (
                "INVALID (fixture journal directory unreadable)", [], 0, 0, 0, 0, False, True, False, {},
            )
        operations_entries = list(operations_scan.entries)
        instances_entries = list(instances_scan.entries)
        truncated = (
            operations_scan.status == "TRUNCATED"
            or instances_scan.status == "TRUNCATED"
        )

        issues = 0
        invalid = False
        store = FixtureStore(state_dir)

        operation_docs: list[tuple[str, _ReadRecord]] = []
        path_embedded: dict[str, str | None] = {}
        op_claims: dict[str, list[str]] = {}
        canonical_ops: dict[str, _ReadRecord] = {}
        operation_instance_ids: dict[str, set[str]] = {}
        affected_ops: set[str] = set()

        for entry in operations_entries:
            try:
                raw_record = _read_strict_record(operations_fd, entry.name)
            except FixtureLifecycleError:
                issues += 1
                continue
            operation_docs.append((entry.name, raw_record))
            embedded = raw_record.record.get("operation_id")
            if not isinstance(embedded, str) or not _SAFE_TOKEN.fullmatch(embedded):
                issues += 1
                path_embedded[entry.name] = None
                continue
            path_embedded[entry.name] = embedded
            try:
                canonical_name = store.operation_path(embedded).name
            except FixtureLifecycleError:
                issues += 1
                continue
            op_claims.setdefault(embedded, []).append(entry.name)
            if entry.name == canonical_name:
                canonical_ops[embedded] = raw_record
                identifiers = raw_record.record.get("instance_ids")
                if isinstance(identifiers, list):
                    operation_instance_ids[embedded] = {
                        item for item in identifiers if _safe_instance_id(item) is not None
                    }
            else:
                affected_ops.add(embedded)
                issues += 1
        for identifier, names in op_claims.items():
            try:
                canonical_name = store.operation_path(identifier).name
            except FixtureLifecycleError:
                canonical_name = ""
            if len(names) > 1 or any(name != canonical_name for name in names):
                affected_ops.add(identifier)
                if len(names) > 1:
                    issues += 1

        canonical_instances: dict[str, _ReadRecord] = {}
        instance_docs: list[tuple[str, _ReadRecord]] = []
        inst_claims: dict[str, list[str]] = {}
        instance_or_ops: dict[str, set[str]] = {}
        for entry in instances_entries:
            filename_id = _safe_instance_id(entry.name[:-5]) if entry.name.endswith(".json") else None
            try:
                raw_record = _read_strict_record(instances_fd, entry.name)
            except FixtureLifecycleError:
                issues += 1
                if filename_id is not None:
                    for op_id, ids in operation_instance_ids.items():
                        if filename_id in ids:
                            affected_ops.add(op_id)
                            instance_or_ops.setdefault(filename_id, set()).add(op_id)
                continue
            instance_docs.append((entry.name, raw_record))
            embedded_id = raw_record.record.get("instance_id")
            embedded_op = raw_record.record.get("operation_id")
            checked_instance_id = _safe_instance_id(embedded_id)
            if checked_instance_id is None:
                issues += 1
                if filename_id is not None:
                    for op_id, ids in operation_instance_ids.items():
                        if filename_id in ids:
                            affected_ops.add(op_id)
                continue
            embedded_id = checked_instance_id
            canonical_name = store.instance_path(embedded_id).name
            inst_claims.setdefault(embedded_id, []).append(entry.name)
            displaced = entry.name != canonical_name or filename_id != embedded_id
            if displaced:
                issues += 1
                displaced_affected: set[str] = set()
                if isinstance(embedded_op, str) and embedded_op in canonical_ops:
                    displaced_affected.add(embedded_op)
                for op_id, ids in operation_instance_ids.items():
                    if filename_id in ids or embedded_id in ids:
                        displaced_affected.add(op_id)
                affected_ops.update(displaced_affected)
                instance_or_ops.setdefault(embedded_id, set()).update(displaced_affected)
                continue
            canonical_instances[embedded_id] = raw_record
        for identifier, names in inst_claims.items():
            if len(names) <= 1:
                continue
            issues += 1
            affected: set[str] = set()
            for op_id, ids in operation_instance_ids.items():
                if identifier in ids:
                    affected.add(op_id)
            popped = canonical_instances.pop(identifier, None)
            if popped is not None:
                embedded_op = popped.record.get("operation_id")
                if isinstance(embedded_op, str) and embedded_op in canonical_ops:
                    affected.add(embedded_op)
            affected_ops.update(affected)
            instance_or_ops.setdefault(identifier, set()).update(affected)

        scan_instances: dict[str, list[_ReadRecord]] = {}
        records_by_instance_for_op: dict[str, dict[str, dict]] = {}
        for instance_id, raw_record in canonical_instances.items():
            record = raw_record.record
            embedded_op = record.get("operation_id")
            if not isinstance(embedded_op, str) or not _SAFE_TOKEN.fullmatch(embedded_op) or (
                embedded_op not in canonical_ops
            ):
                issues += 1
                for op_id, ids in operation_instance_ids.items():
                    if instance_id in ids:
                        affected_ops.add(op_id)
                        instance_or_ops.setdefault(instance_id, set()).add(op_id)
                continue
            scan_instances.setdefault(embedded_op, []).append(raw_record)
            records_by_instance_for_op.setdefault(embedded_op, {})[instance_id] = record
            instance_or_ops.setdefault(instance_id, set()).add(embedded_op)

        # Recheck every successfully read record before validating/building views.
        concurrent_change = False
        for _name, raw_record in operation_docs:
            if not _verify_record_unchanged(operations_fd, raw_record):
                concurrent_change = True
                issues += 1
                embedded = raw_record.record.get("operation_id")
                if isinstance(embedded, str) and _SAFE_TOKEN.fullmatch(embedded):
                    affected_ops.add(embedded)
        for _name, raw_record in instance_docs:
            if not _verify_record_unchanged(instances_fd, raw_record):
                concurrent_change = True
                issues += 1
                changed_instance_id = _safe_instance_id(raw_record.record.get("instance_id"))
                for op_id in instance_or_ops.get(changed_instance_id or "", set()):
                    affected_ops.add(op_id)

        # Recheck both directory identities, their opened names and the entry
        # lists before accepting any operation as an untainted historical fact.
        operations_final = _scan_directory_fd(operations_fd)
        if operations_final.status == "ERROR":
            concurrent_change = True
            issues += 1
            affected_ops.update(canonical_ops)
        elif operations_final.status == "TRUNCATED" or [
            item.name for item in operations_final.entries
        ] != [item.name for item in operations_entries]:
            concurrent_change = True
            issues += 1
            affected_ops.update(canonical_ops)
        if (
            _directory_identity(operations_fd) != operations_dir_identity
            or not _named_directory_matches(fixtures_fd, "operations", operations_dir_identity)
        ):
            concurrent_change = True
            issues += 1
            affected_ops.update(canonical_ops)

        instances_final = _scan_directory_fd(instances_fd)
        if instances_final.status == "ERROR":
            concurrent_change = True
            issues += 1
            affected_ops.update(canonical_ops)
        elif instances_final.status == "TRUNCATED" or [
            item.name for item in instances_final.entries
        ] != [item.name for item in instances_entries]:
            concurrent_change = True
            issues += 1
            affected_ops.update(canonical_ops)
        if (
            _directory_identity(instances_fd) != instances_dir_identity
            or not _named_directory_matches(fixtures_fd, "instances", instances_dir_identity)
        ):
            concurrent_change = True
            issues += 1
            affected_ops.update(canonical_ops)

        if not _named_directory_matches(state_fd, "fixtures", fixtures_identity):
            concurrent_change = True
            issues += 1
            affected_ops.update(canonical_ops)
        try:
            current_state_info = os.lstat(state_dir)
            state_name_matches = (
                (current_state_info.st_dev, current_state_info.st_ino) == state_identity
                and not stat.S_ISLNK(current_state_info.st_mode)
                and stat.S_ISDIR(current_state_info.st_mode)
            )
        except OSError:
            state_name_matches = False
        if not state_name_matches:
            concurrent_change = True
            issues += 1
            affected_ops.update(canonical_ops)

        operation_views: list[FixtureOperationView] = []
        validated_evidence: dict[str, _ValidatedOperationEvidence] = {}
        total_instance_views = 0
        for operation_id in sorted(canonical_ops):
            raw_record = canonical_ops[operation_id]
            operation = raw_record.record
            if operation_id in affected_ops:
                view = _uncertain_operation_view(
                    operation_id,
                    operation,
                    records_by_instance_for_op.get(operation_id, {}),
                )
                operation_views.append(view)
                total_instance_views += len(view.instances)
                continue
            try:
                validated_operation = _validate_operation(operation)
                if _safe_pr_identifier(validated_operation.get("pr_id")) is None:
                    raise _record_error("operation PR identity is invalid")
                records = [item.record for item in scan_instances.get(operation_id, ())]
                pinned = _validate_fixture_set(validated_operation, records, store=store)
                _validate_operation_cleanup(validated_operation)
                if validated_operation["phase"] == "CLEANED":
                    if any(item.record["phase"] != "CLEANED" for item in pinned):
                        raise _record_error("cleaned operation has an uncleaned instance")
                    op_cleanup = validated_operation.get("cleanup")
                    if isinstance(op_cleanup, Mapping) and op_cleanup.get("retained_instance_ids"):
                        raise _record_error("cleaned operation retains instances")
                fixture_ids = tuple(item.record["fixture_id"] for item in pinned)
            except FixtureLifecycleError:
                issues += 1
                view = _uncertain_operation_view(
                    operation_id,
                    operation,
                    records_by_instance_for_op.get(operation_id, {}),
                )
            else:
                view = _valid_operation_view(validated_operation, pinned)
                validated_evidence[operation_id] = _ValidatedOperationEvidence(
                    operation=validated_operation,
                    pinned=tuple(pinned),
                    fixture_ids=fixture_ids,
                )
            operation_views.append(view)
            total_instance_views += len(view.instances)
        if issues or truncated or invalid or concurrent_change:
            validated_evidence.clear()
            # Any anomalous journal record taints the complete observation:
            # never present a remaining operation as clean while an orphan,
            # duplicate, malformed or displaced record exists.
            repaired_views: list[FixtureOperationView] = []
            for view in operation_views:
                if view.uncertain or view.operation_id not in canonical_ops:
                    repaired_views.append(view)
                else:
                    repaired_views.append(_uncertain_operation_view(
                        view.operation_id,
                        canonical_ops[view.operation_id].record,
                        records_by_instance_for_op.get(view.operation_id, {}),
                    ))
            operation_views = repaired_views
        # An operation ID that only appears in a displaced record still has an
        # uncertain identity; report it rather than silently dropping it.
        for operation_id in sorted(affected_ops - set(canonical_ops)):
            if _safe_token(operation_id) is None:
                continue
            operation_views.append(FixtureOperationView(
                operation_id=operation_id,
                pr_id=None,
                stage=None,
                schema=None,
                phase="UNCERTAIN",
                error_code="FIXTURE_RECORD_INVALID",
                ownerships=(),
                workload_launched=None,
                cleanup_cleaned=None,
                cleanup_retained=None,
                source_commit=None,
                provenance_sha256=None,
                topology_recorded=False,
                instances=(),
                uncertain=True,
            ))

        operation_views.sort(key=lambda item: item.operation_id)
        instance_views = tuple(
            instance
            for operation in operation_views
            for instance in operation.instances
        )
        total_instance_views = len(instance_views)
        valid_ids = {view.operation_id for view in operation_views if not view.uncertain}
        validated_evidence = {
            key: value for key, value in validated_evidence.items()
            if key in valid_ids
        }
        if concurrent_change:
            journal_status = "UNCERTAIN (records changed during read)"
        elif truncated:
            journal_status = "TRUNCATED (directory exceeds entry limit)"
        elif issues or invalid:
            journal_status = "INVALID (unsafe or malformed fixture records)"
        elif not operations_entries and not instances_entries:
            journal_status = "PRESENT (empty)"
        else:
            journal_status = "PRESENT"
        return (
            journal_status,
            operation_views,
            total_instance_views,
            issues,
            len(operation_docs),
            len(instance_docs),
            truncated,
            bool(issues or invalid),
            concurrent_change,
            validated_evidence,
        )
    finally:
        for fd in (instances_fd, operations_fd, fixtures_fd, state_fd):
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass

def _roadmap_requirement_status(roadmap_status: str) -> str:
    if roadmap_status.startswith("INVALID"):
        return "UNAVAILABLE (roadmap parsing failed)"
    if roadmap_status == "MISSING":
        return "N/A (roadmap missing)"
    if roadmap_status.startswith("N/A"):
        return "N/A (roadmap not configured)"
    return "AVAILABLE"


def _current_requirements(roadmap_config: dict | None) -> dict[str, tuple[str, ...]] | None:
    if not isinstance(roadmap_config, dict):
        return None
    prs = roadmap_config.get("prs")
    if not isinstance(prs, list):
        return None
    result: dict[str, tuple[str, ...]] = {}
    for pr in prs:
        if not isinstance(pr, dict):
            continue
        pid = _safe_pr_identifier(pr.get("id"))
        if pid is None:
            continue
        raw = pr.get("fixtures")
        if raw is None:
            continue
        if not isinstance(raw, list) or any(_safe_fixture_id(item) is None for item in raw):
            continue
        result[pid] = tuple(item for item in raw)
    return result


def _attempt_has_fixture_linkage(
    record: Mapping,
    *,
    saved_selection_present: bool,
    saved_selection_valid: bool,
    saved_effective: tuple[str, ...],
) -> bool:
    if saved_selection_present and (not saved_selection_valid or saved_effective):
        return True
    try:
        return fixture_selection.is_fixture_linked({}, record)
    except fixture_selection.FixtureSelectionError:
        return True


def _operation_matches_attempt(
    *,
    pid: str,
    record: dict,
    admitted: tuple[str, ...] | None,
    saved_selection_present: bool,
    saved_selection_valid: bool,
    saved_effective: tuple[str, ...],
    evidence: _ValidatedOperationEvidence,
) -> bool:
    operation = evidence.operation
    if operation.get("pr_id") != pid or record.get("pr_id") != pid:
        return False
    if admitted is None or len(set(evidence.fixture_ids)) != len(evidence.fixture_ids):
        return False
    if tuple(admitted) != evidence.fixture_ids:
        return False
    if saved_selection_present and (
        not saved_selection_valid or saved_effective != tuple(admitted)
    ):
        return False
    try:
        fixture_workflow._validate_attempt_identity(record, operation)
        if operation.get("schema") == SCHEMA_V2:
            if fixture_workflow.CLAIM_KEY not in record:
                return False
            fixture_workflow._validate_claim(
                record.get(fixture_workflow.CLAIM_KEY),
                operation,
                list(evidence.fixture_ids),
            )
        fixture_workflow._validate_attempt_evidence(
            record,
            operation,
            list(evidence.fixture_ids),
            list(evidence.pinned),
        )
    except (FixtureLifecycleError, TypeError, KeyError):
        return False
    return True


def _missing_saved_attempt_prs(
    *,
    evidence: Mapping[str, _ValidatedOperationEvidence],
    state: dict | None,
    state_status: str,
) -> frozenset[str]:
    """Return validated operation PR IDs with absent or null saved attempt evidence.

    Only operations in the independently validated journal evidence mapping are
    considered. Invalid saved state and invalid journals retain their stronger
    dispositions and never enter this decision. Present malformed attempts are
    classified separately rather than converted to absence.
    """
    if not evidence or state_status.startswith("INVALID"):
        return frozenset()
    state_entries: dict | None = None
    if state_status == "PRESENT" and isinstance(state, dict) and isinstance(state.get("prs"), dict):
        state_entries = state["prs"]
    missing: set[str] = set()
    for operation_id in sorted(evidence):
        pid = evidence[operation_id].operation["pr_id"]
        if state_entries is None:
            missing.add(pid)
            continue
        entry = state_entries.get(pid)
        if not isinstance(entry, dict) or _attempt_shape(entry, pid) == _ATTEMPT_ABSENT:
            missing.add(pid)
    return frozenset(missing)


def _malformed_saved_attempt_prs(
    *,
    evidence: Mapping[str, _ValidatedOperationEvidence],
    state: dict | None,
    state_status: str,
) -> frozenset[str]:
    """Return validated operation PR IDs with present malformed attempt evidence.

    Only operations in the independently validated journal evidence mapping and
    readable saved PR entries participate. Invalid whole saved state, absent
    entries and absent/null executions belong to stronger or separate decisions.
    """
    if not evidence or state_status.startswith("INVALID"):
        return frozenset()
    if not (state_status == "PRESENT" and isinstance(state, dict)
            and isinstance(state.get("prs"), dict)):
        return frozenset()
    state_entries = state["prs"]
    malformed: set[str] = set()
    for operation_id in sorted(evidence):
        pid = evidence[operation_id].operation["pr_id"]
        entry = state_entries.get(pid)
        if isinstance(entry, dict) and _attempt_shape(entry, pid) == _ATTEMPT_INVALID:
            malformed.add(pid)
    return frozenset(malformed)


def _saved_pr_views(
    *,
    roadmap_config: dict | None,
    roadmap_status: str,
    state: dict | None,
    state_status: str,
    operations: Sequence[FixtureOperationView],
    evidence: Mapping[str, _ValidatedOperationEvidence],
    missing_association: frozenset[str] = frozenset(),
) -> tuple[tuple[FixturePRView, ...], bool, int]:
    current = _current_requirements(roadmap_config)
    current_status = _roadmap_requirement_status(roadmap_status)
    ordered_ids: list[str] = []
    if isinstance(roadmap_config, dict) and isinstance(roadmap_config.get("prs"), list):
        for pr in roadmap_config["prs"]:
            if isinstance(pr, dict):
                pid = _safe_pr_identifier(pr.get("id"))
                if pid is not None and pid not in ordered_ids:
                    ordered_ids.append(pid)
    state_entries: dict | None = None
    if state_status == "PRESENT" and isinstance(state, dict) and isinstance(state.get("prs"), dict):
        state_entries = state["prs"]
    invalid_saved_pr_keys = 0
    if state_entries is not None:
        for raw_pid in sorted(state_entries):
            pid = _safe_pr_identifier(raw_pid)
            if pid is None:
                invalid_saved_pr_keys += 1
                continue
            if pid not in ordered_ids:
                ordered_ids.append(pid)
    if not state_status.startswith("INVALID"):
        for operation_id in sorted(evidence):
            pid = evidence[operation_id].operation["pr_id"]
            if pid not in ordered_ids:
                ordered_ids.append(pid)
    truncated = len(ordered_ids) > MAX_PR_ROWS
    operation_by_id = {item.operation_id: item for item in operations}
    views: list[FixturePRView] = []
    for pid in ordered_ids[:MAX_PR_ROWS]:
        requirement: tuple[str, ...] | None = None
        requirement_status = "N/A"
        if current is not None and pid in current:
            requirement = current[pid]
            requirement_status = "RECORDED"
        elif current is not None and isinstance(roadmap_config, dict) and any(
            isinstance(pr, dict) and pr.get("id") == pid
            for pr in roadmap_config.get("prs", [])
        ):
            requirement_status = "N/A (no roadmap fixture requirement)"
        else:
            requirement_status = current_status
        saved_status = "N/A (no saved state)"
        cli_ids: tuple[str, ...] = ()
        effective: tuple[str, ...] = ()
        attempt_status = "N/A (no saved state)"
        attempt_ids: tuple[str, ...] = ()
        operation_status = "N/A (no saved state)"
        operation_phase = None
        operation_error = None
        if state_status == "PRESENT" and state_entries is not None:
            entry = state_entries.get(pid)
            if not isinstance(entry, dict):
                saved_status = "N/A (no saved PR entry)"
                attempt_status = "N/A (no saved PR entry)"
                operation_status = "N/A (no saved PR entry)"
            else:
                saved_selection_present = fixture_selection.KEY in entry
                saved_selection_valid = False
                if not saved_selection_present:
                    saved_status = "N/A (no saved fixture selection)"
                else:
                    sets = fixture_selection.saved_sets(entry)
                    if sets is None:
                        saved_status = "INVALID (malformed saved fixture selection)"
                    else:
                        cli_ids, effective = sets
                        saved_selection_valid = True
                        saved_status = "VALID"
                shape = _attempt_shape(entry, pid)
                if shape == _ATTEMPT_ABSENT:
                    attempt_status = "N/A (no saved attempt)"
                    operation_status = "N/A (no saved attempt)"
                elif shape == _ATTEMPT_INVALID:
                    attempt_status = "INVALID (malformed saved attempt)"
                    operation_status = "UNCERTAIN (invalid saved attempt evidence)"
                else:
                    record = entry["execution"]
                    try:
                        admitted = fixture_selection.attempt_or_claim_fixture_ids(entry, record)
                    except fixture_selection.FixtureSelectionError:
                        attempt_status = "INVALID (malformed attempt fixture evidence)"
                        admitted = None
                    else:
                        if admitted is None:
                            attempt_status = "N/A (no recorded fixture IDs)"
                        else:
                            attempt_ids = admitted
                            attempt_status = "VALID"
                    raw_attempt_id = record.get("id")
                    attempt_id = (
                        raw_attempt_id
                        if isinstance(raw_attempt_id, str) and _safe_token(raw_attempt_id) is not None
                        else None
                    )
                    matched = operation_by_id.get(attempt_id) if attempt_id is not None else None
                    if matched is not None:
                        operation_phase = matched.phase
                        operation_error = matched.error_code
                    linked = (
                        matched is not None
                        or _attempt_has_fixture_linkage(
                            record,
                            saved_selection_present=saved_selection_present,
                            saved_selection_valid=saved_selection_valid,
                            saved_effective=effective,
                        )
                    )
                    if attempt_id is None:
                        if linked:
                            operation_status = "UNCERTAIN (incomplete saved attempt fixture evidence)"
                        else:
                            operation_status = "N/A (no recorded attempt operation)"
                    elif matched is None:
                        if linked:
                            operation_status = "UNCERTAIN (no matching fixture operation record)"
                        else:
                            operation_status = "N/A (no matching fixture operation record)"
                    elif matched.uncertain or attempt_id not in evidence:
                        operation_status = "UNCERTAIN (matching fixture record invalid)"
                    elif _operation_matches_attempt(
                        pid=pid,
                        record=record,
                        admitted=admitted,
                        saved_selection_present=saved_selection_present,
                        saved_selection_valid=saved_selection_valid,
                        saved_effective=effective,
                        evidence=evidence[attempt_id],
                    ):
                        operation_status = "MATCH (recorded fixture operation)"
                    else:
                        operation_status = "UNCERTAIN (attempt and fixture operation evidence conflict)"
        elif state_status.startswith("INVALID"):
            saved_status = "INVALID (saved workflow state)"
            attempt_status = "INVALID (saved workflow state)"
            operation_status = "INVALID (saved workflow state)"
        else:
            saved_status = "N/A (no saved state)"
            attempt_status = "N/A (no saved state)"
            operation_status = "N/A (no saved state)"
        if pid in missing_association:
            operation_status = (
                "UNCERTAIN (recorded operation lacks saved attempt evidence)"
            )
        views.append(FixturePRView(
            pr_id=pid,
            current_requirement=requirement,
            current_status=requirement_status,
            saved_selection_status=saved_status,
            saved_cli_additions=cli_ids,
            saved_effective=effective,
            attempt_status=attempt_status,
            attempt_fixture_ids=attempt_ids,
            operation_status=operation_status,
            operation_phase=operation_phase,
            operation_error_code=operation_error,
        ))
    return tuple(views), truncated, invalid_saved_pr_keys

def collect_fixture_view(
    *,
    state_dir: Path | None,
    specs: Mapping[str, FixtureSpec],
    roadmap_config: dict | None,
    roadmap_status: str,
    state: dict | None,
    state_status: str,
) -> FixtureDiagnosticView:
    """Collect the complete safe fixture view from already-loaded local inputs."""
    definitions = tuple(
        _definition_view(specs[fixture_id])
        for fixture_id in sorted(specs)
        if isinstance(specs[fixture_id], FixtureSpec)
    )
    (
        journal_status,
        operations,
        _instance_count,
        issues,
        operation_files,
        instance_files,
        truncated,
        invalid,
        concurrent_change,
        evidence,
    ) = _scan_workflow_journal(state_dir)
    missing_association = _missing_saved_attempt_prs(
        evidence=evidence,
        state=state,
        state_status=state_status,
    )
    malformed_saved_attempt = _malformed_saved_attempt_prs(
        evidence=evidence,
        state=state,
        state_status=state_status,
    )
    prs, pr_rows_truncated, invalid_pr_identifiers = _saved_pr_views(
        roadmap_config=roadmap_config,
        roadmap_status=roadmap_status,
        state=state,
        state_status=state_status,
        operations=operations,
        evidence=evidence,
        missing_association=missing_association,
    )
    instances = tuple(
        instance
        for operation in operations
        for instance in operation.instances
    )
    current_status = _roadmap_requirement_status(roadmap_status)
    return FixtureDiagnosticView(
        definitions=definitions,
        current_roadmap_status=current_status,
        journal_status=journal_status,
        operations=tuple(operations),
        instances=instances,
        prs=prs,
        pr_rows_truncated=pr_rows_truncated,
        issues=issues,
        truncated=truncated,
        invalid=invalid,
        concurrent_change=concurrent_change,
        operation_files=operation_files,
        instance_files=instance_files,
        saved_state_status=state_status,
        invalid_pr_identifiers=invalid_pr_identifiers,
        missing_association=bool(missing_association),
        malformed_saved_attempt=bool(malformed_saved_attempt),
    )
