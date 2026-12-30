"""Private, bounded rootless Podman correlation evidence and comparison.

The collector observes only local rootless Podman metadata and relates it to
one already validated Linux process observation.  It returns in-memory,
JSON-compatible private evidence only: no files, signals, ownership,
cleanup, retry or workflow decisions are produced here.
"""
from __future__ import annotations

import copy
import hashlib
import inspect
import json
import os
import re
import shutil
import time
from collections.abc import Callable, Mapping
from typing import Any

from . import resource_audit
from .fixture_podman import (
    SubprocessPodmanRunner,
    _PODMAN_ENV_ALLOWLIST,
    _PodmanError,
    _PodmanOutputLimit,
    _PodmanPermissionDenied,
    _PodmanTimeout,
)

SCHEMA_VERSION = 1
VISIBILITY = "PRIVATE"

DEFAULT_MAX_ELAPSED_MS = 15_000
DEFAULT_MAX_RECORDS_PER_KIND = 128
DEFAULT_MAX_LINKS = 512
DEFAULT_MAX_INPUT_BYTES = 8 * 1024 * 1024
DEFAULT_MAX_COMMAND_BYTES = 1024 * 1024
DEFAULT_MAX_OUTPUT_BYTES = 1024 * 1024

_RUNTIME_VALUES = frozenset({
    "AVAILABLE",
    "ABSENT",
    "UNSUPPORTED",
    "NON_ROOTLESS",
    "FAILED",
    "INACCESSIBLE",
    "PARTIAL",
    "TRUNCATED",
})
_COVERAGE_VALUES = frozenset({
    "COMPLETE",
    "PARTIAL",
    "UNAVAILABLE",
    "NOT_APPLICABLE",
})
_LINUX_COVERAGE_VALUES = frozenset({"COMPLETE", "PARTIAL", "UNAVAILABLE"})
_PHASE_STATUS_VALUES = frozenset({
    "OK",
    "PARTIAL",
    "FAILED",
    "INACCESSIBLE",
    "TRUNCATED",
    "SKIPPED",
    "NOT_APPLICABLE",
    "UNAVAILABLE",
})
_LINK_STATUS_VALUES = frozenset({"LINKED", "AMBIGUOUS", "UNLINKED"})
_EVIDENCE_VALUES = frozenset({
    "RUNTIME_PID_CANDIDATE",
    "VERIFIED_PROCESS_RELATIONSHIP",
    "NETWORK_MEMBERSHIP",
    "VOLUME_MOUNT_WEAK",
})
_RELATION_VALUES = frozenset({
    "PID",
    "CONMON_PID",
    "HELPER",
    "NETWORK",
    "VOLUME",
})
_TARGET_KIND_VALUES = frozenset({"process", "network", "volume"})
_HELPER_EXECUTABLES = frozenset({
    "aardvark-dns",
    "conmon",
    "pasta",
    "rootlessport",
    "slirp4netns",
})
_PHASE_NAMES = (
    "version",
    "info",
    "containers",
    "container_inspect",
    "networks",
    "volumes",
)

_HEX_ID_RE = re.compile(r"^[0-9a-f]{64}$")
_SHA256_RE = _HEX_ID_RE
_REASON_CODE_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,79}$")
_BOOT_ID_RE = re.compile(r"^[A-Za-z0-9-]{1,128}$")
_MAX_MONOTONIC_NS = (1 << 63) - 1
_MAX_PID_VALUE = (1 << 31) - 1
_PODMAN_VERSION = b"podman version 4.9.3"
_MAX_OMISSION_CODES = 32
_MAX_REASON_CODE_LENGTH = 80
_MAX_IDENTITY_KEY_LENGTH = 200
_MIN_RECORD_BYTES = 32
_MIN_LINK_BYTES = 32
_MIN_OMISSION_RECORD_BYTES = 29
_OMISSION_PROBE_COUNT = 999_999_999_999_999_999

_OMISSION_REASONS = frozenset({
    "ELAPSED_LIMIT",
    "AGGREGATE_BYTE_LIMIT",
    "COMMAND_BYTE_LIMIT",
    "OUTPUT_BYTE_LIMIT",
    "COMMAND_LAUNCH_FAILED",
    "COMMAND_PERMISSION_DENIED",
    "COMMAND_TIMEOUT",
    "COMMAND_NONZERO",
    "COMMAND_FAILED",
    "MALFORMED_OUTPUT",
    "UNSUPPORTED_VERSION",
    "NON_ROOTLESS",
    "DUPLICATE_ID",
    "CONTRADICTORY_ID",
    "INVALID_ID",
    "MALFORMED_RECORD",
    "INVALID_PID",
    "MISSING_PID",
    "INVALID_CONTAINER_STATE",
    "MISSING_NETWORK_FIELDS",
    "NETWORK_MEMBERSHIP_MALFORMED",
    "NETWORK_UNRESOLVED",
    "STALE_NETWORK_ID",
    "NETWORK_CONTRADICTION",
    "DUPLICATE_NETWORK_NAME",
    "MISSING_MOUNT_FIELDS",
    "VOLUME_MOUNT_MALFORMED",
    "VOLUME_NOT_LISTED",
    "CONTAINER_RECORD_LIMIT",
    "NETWORK_RECORD_LIMIT",
    "VOLUME_RECORD_LIMIT",
    "HELPER_RECORD_LIMIT",
    "LINK_LIMIT",
    "INSPECT_FAILED",
    "INSPECT_INACCESSIBLE",
    "INSPECT_TRUNCATED",
    "INSPECT_MALFORMED",
    "PID_NOT_OBSERVED",
    "PID_AMBIGUOUS",
    "LINUX_RELATIONSHIPS_INCOMPLETE",
    "PROCESS_RELATIONSHIP_AMBIGUOUS",
    "VOLUME_WEAK_IDENTITY",
    "EXECUTABLE_RESOLVE_FAILED",
    "OTHER",
})

_COMPARISON_REASONS = frozenset({
    "BASELINE_INCOMPLETE",
    "FINAL_INCOMPLETE",
    "RUNTIME_CONTEXT_CHANGED",
    "BOOT_ID_CHANGED",
    "LINUX_COVERAGE_INCOMPLETE",
    "PID_REUSED",
    "PROCESS_IDENTITY_CHANGED",
    "ID_REPLACED",
    "NETWORK_NAME_CHANGED",
    "WEAK_VOLUME_IDENTITY",
})

_OBSERVATION_KEYS = frozenset({
    "version",
    "visibility",
    "started_monotonic_ns",
    "ended_monotonic_ns",
    "linux_coverage",
    "linux_boot_id",
    "runtime",
    "coverage",
    "runtime_context_digest",
    "limits",
    "omissions",
    "phases",
    "containers",
    "networks",
    "volumes",
    "helpers",
    "links",
})
_LIMIT_FIELDS = (
    "max_elapsed_ms",
    "max_records",
    "max_links",
    "max_input_bytes",
    "max_command_bytes",
    "max_output_bytes",
)
_LIMIT_DEFAULTS = {
    "max_elapsed_ms": DEFAULT_MAX_ELAPSED_MS,
    "max_records": DEFAULT_MAX_RECORDS_PER_KIND,
    "max_links": DEFAULT_MAX_LINKS,
    "max_input_bytes": DEFAULT_MAX_INPUT_BYTES,
    "max_command_bytes": DEFAULT_MAX_COMMAND_BYTES,
    "max_output_bytes": DEFAULT_MAX_OUTPUT_BYTES,
}
_LIMIT_KEY_SET = frozenset(_LIMIT_FIELDS)
_LIMIT_ALIASES = {
    "max_records_per_kind": "max_records",
    "max_aggregate_bytes": "max_input_bytes",
    "max_aggregate_input_bytes": "max_input_bytes",
    "max_total_bytes": "max_input_bytes",
}
_PHASE_KEYS = frozenset(_PHASE_NAMES)
_PHASE_ENTRY_KEYS = frozenset({"status", "reason_code"})
_OMISSION_KEYS = frozenset({"reason_code", "count"})
_CONTAINER_KEYS = frozenset({
    "id",
    "running",
    "pid",
    "conmon_pid",
    "publishes_ports",
    "networks",
    "volume_mounts",
    "relationships_complete",
})
_CONTAINER_NETWORK_KEYS = frozenset({"network_id", "name_digest"})
_VOLUME_MOUNT_KEYS = frozenset({"digest", "weak"})
_NETWORK_KEYS = frozenset({"id", "name_digest"})
_VOLUME_KEYS = frozenset({"digest", "weak"})
_IDENTITY_KEYS = frozenset({"pid", "boot_id", "start_ticks"})
_HELPER_KEYS = frozenset({
    "pid",
    "boot_id",
    "start_ticks",
    "executable",
    "parent",
    "group_leader",
    "relationships_complete",
})
_LINK_KEYS = frozenset({
    "container_id",
    "relation",
    "target_kind",
    "target",
    "target_key",
    "via_key",
    "evidence",
    "status",
    "reason_code",
    "weak",
})
_COMPARISON_KEYS = frozenset({
    "version",
    "visibility",
    "coverage",
    "pre_existing",
    "surviving",
    "newly_observed",
    "confirmed_removed",
    "uncertain",
})


class _PodmanOmissions:
    def __init__(self) -> None:
        self._counts: dict[str, int] = {}

    def add(self, reason_code: str, count: int = 1) -> None:
        if type(count) is not int or count <= 0:
            return
        code = reason_code if reason_code in _OMISSION_REASONS else "OTHER"
        if code in self._counts:
            self._counts[code] += count
            return
        if len(self._counts) < _MAX_OMISSION_CODES:
            self._counts[code] = count
            return
        if "OTHER" in self._counts:
            self._counts["OTHER"] += count
            return
        victim = max(self._counts)
        folded = self._counts.pop(victim) + count
        self._counts["OTHER"] = folded

    def as_list(self) -> list[dict]:
        return [
            {"reason_code": code, "count": self._counts[code]}
            for code in sorted(self._counts)
        ]

    def __bool__(self) -> bool:
        return bool(self._counts)

    def clone(self) -> _PodmanOmissions:
        duplicate = _PodmanOmissions()
        duplicate._counts = dict(self._counts)
        return duplicate


class _PodmanAuditLimits:
    """Bounded collector limits; aliases preserve the documented vocabulary."""

    __slots__ = ("_values",)

    def __init__(
        self,
        max_elapsed_ms: int = DEFAULT_MAX_ELAPSED_MS,
        max_records: int = DEFAULT_MAX_RECORDS_PER_KIND,
        max_links: int = DEFAULT_MAX_LINKS,
        max_input_bytes: int = DEFAULT_MAX_INPUT_BYTES,
        max_command_bytes: int = DEFAULT_MAX_COMMAND_BYTES,
        max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
        *,
        max_records_per_kind: int | None = None,
        max_aggregate_bytes: int | None = None,
        max_aggregate_input_bytes: int | None = None,
        max_total_bytes: int | None = None,
    ) -> None:
        if max_records_per_kind is not None:
            max_records = max_records_per_kind
        for alias in (
            max_aggregate_bytes,
            max_aggregate_input_bytes,
            max_total_bytes,
        ):
            if alias is not None:
                max_input_bytes = alias
        self._values = {
            "max_elapsed_ms": max_elapsed_ms,
            "max_records": max_records,
            "max_links": max_links,
            "max_input_bytes": max_input_bytes,
            "max_command_bytes": max_command_bytes,
            "max_output_bytes": max_output_bytes,
        }

    def __getattr__(self, name: str) -> int:
        if name in _LIMIT_ALIASES:
            return self._values[_LIMIT_ALIASES[name]]
        values = object.__getattribute__(self, "_values")
        if name in values:
            return values[name]
        raise AttributeError(name)

    def as_dict(self) -> dict[str, int]:
        return dict(self._values)

    def __eq__(self, other: object) -> bool:
        return isinstance(other, _PodmanAuditLimits) and self._values == other._values

    def __repr__(self) -> str:
        return f"PodmanAuditLimits({self._values!r})"


PodmanAuditLimits = _PodmanAuditLimits
DEFAULT_LIMITS = PodmanAuditLimits()


def _normalize_limits(limits: object) -> PodmanAuditLimits:
    if limits is None:
        return PodmanAuditLimits()
    raw: dict[str, object]
    if isinstance(limits, _PodmanAuditLimits):
        raw = dict(limits.as_dict())
    elif isinstance(limits, Mapping):
        try:
            items = list(limits.items())
        except Exception:
            raise ValueError("INVALID_LIMIT") from None
        if len(items) > len(_LIMIT_KEY_SET) + len(_LIMIT_ALIASES):
            raise ValueError("INVALID_LIMIT")
        raw = dict(_LIMIT_DEFAULTS)
        seen: set[str] = set()
        for key, value in items:
            if type(key) is not str:
                raise ValueError("INVALID_LIMIT")
            if key in _LIMIT_KEY_SET:
                canonical = key
            elif key in _LIMIT_ALIASES:
                canonical = _LIMIT_ALIASES[key]
            else:
                raise ValueError("INVALID_LIMIT")
            if canonical in seen:
                raise ValueError("INVALID_LIMIT")
            seen.add(canonical)
            raw[canonical] = value
    else:
        raise ValueError("INVALID_LIMIT")
    result: dict[str, int] = {}
    for key in _LIMIT_FIELDS:
        value = raw.get(key)
        if type(value) is not int:
            raise ValueError("INVALID_LIMIT")
        maximum = _LIMIT_DEFAULTS[key]
        if value < 1 or value > maximum:
            raise ValueError("INVALID_LIMIT")
        result[key] = value
    return PodmanAuditLimits(**result)


def _compact_json_size(value: object) -> int:
    return len(
        json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    )


def _bounded_compact_json_size(value: object, max_bytes: int) -> int:
    try:
        return resource_audit._bounded_compact_json_size(value, max_bytes)
    except Exception:
        raise ValueError("INVALID_OBSERVATION") from None


def _read_monotonic_ns(monotonic: Callable[[], object]) -> int:
    try:
        raw = monotonic()
    except Exception:
        raise ValueError("INVALID_CLOCK_VALUE") from None
    if type(raw) is int:
        value = raw
    elif type(raw) is float and raw == raw and 0 <= raw <= (_MAX_MONOTONIC_NS / 1e9):
        value = int(raw * 1_000_000_000)
    else:
        raise ValueError("INVALID_CLOCK_VALUE")
    if value < 0 or value > _MAX_MONOTONIC_NS:
        raise ValueError("INVALID_CLOCK_VALUE")
    return value


def _make_clock_seconds(monotonic: Callable[[], object]) -> Callable[[], float]:
    return lambda: _read_monotonic_ns(monotonic) / 1_000_000_000.0


def _default_executable_resolver() -> str | None:
    try:
        found = shutil.which("podman")
    except Exception:
        raise ValueError("EXECUTABLE_RESOLVE_FAILED") from None
    if found is None:
        return None
    if type(found) is not str or not found or "\0" in found:
        raise ValueError("EXECUTABLE_RESOLVE_FAILED") from None
    return found


def _resolve_executable(resolver: object) -> str | None:
    if resolver is None:
        return _default_executable_resolver()
    if not callable(resolver):
        raise ValueError("INVALID_RESOLVER")
    try:
        signature = inspect.signature(resolver)
    except Exception:
        raise ValueError("EXECUTABLE_RESOLVE_FAILED") from None
    try:
        signature.bind("podman")
    except Exception:
        try:
            signature.bind()
        except Exception:
            raise ValueError("EXECUTABLE_RESOLVE_FAILED") from None
        arguments: tuple[object, ...] = ()
    else:
        arguments = ("podman",)
    try:
        value = resolver(*arguments)
    except Exception:
        raise ValueError("EXECUTABLE_RESOLVE_FAILED") from None
    if value is None:
        return None
    if isinstance(value, os.PathLike):
        try:
            value = os.fspath(value)
        except Exception:
            raise ValueError("EXECUTABLE_RESOLVE_FAILED") from None
    if type(value) is not str:
        raise ValueError("EXECUTABLE_RESOLVE_FAILED")
    if not value:
        return None
    if "\0" in value:
        raise ValueError("EXECUTABLE_RESOLVE_FAILED")
    return value


def _runtime_context_digest(executable: str | None) -> str:
    environment = {
        name: os.environ[name]
        for name in _PODMAN_ENV_ALLOWLIST
        if name in os.environ
    }
    uid = os.geteuid()
    payload = json.dumps(
        {
            "uid": uid,
            "executable": executable,
            "environment": {name: environment[name] for name in sorted(environment)},
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("ascii")
    return hashlib.sha256(payload).hexdigest()


def _name_digest(kind: str, name: str) -> str:
    encoded = name.encode("utf-8", "surrogatepass")
    return hashlib.sha256(kind.encode("ascii") + b"\0" + encoded).hexdigest()


def _identity_key(identity: Mapping[str, object]) -> str:
    return (
        f"{identity['pid']}:{identity['boot_id']}:{identity['start_ticks']}"
    )


def _phase(status: str, reason_code: str | None = None) -> dict[str, object]:
    return {"status": status, "reason_code": reason_code}


def _empty_phases(status: str = "NOT_APPLICABLE") -> dict[str, dict[str, object]]:
    return {name: _phase(status) for name in _PHASE_NAMES}


def _validate_identity(value: object) -> dict[str, object]:
    if type(value) is not dict or set(value) != _IDENTITY_KEYS:
        raise ValueError("INVALID_OBSERVATION")
    pid = value["pid"]
    boot = value["boot_id"]
    start = value["start_ticks"]
    if type(pid) is not int or pid <= 0 or pid > _MAX_PID_VALUE:
        raise ValueError("INVALID_OBSERVATION")
    if (
        type(boot) is not str
        or not boot
        or len(boot) > 128
        or not boot.isascii()
        or not _BOOT_ID_RE.fullmatch(boot)
    ):
        raise ValueError("INVALID_OBSERVATION")
    if (
        type(start) is not str
        or not start
        or len(start) > 32
        or not start.isascii()
        or not start.isdigit()
        or (len(start) > 1 and start.startswith("0"))
    ):
        raise ValueError("INVALID_OBSERVATION")
    return value


def _validate_limits_payload(value: object) -> dict[str, int]:
    if type(value) is not dict or set(value) != _LIMIT_KEY_SET:
        raise ValueError("INVALID_OBSERVATION")
    result: dict[str, int] = {}
    for key in _LIMIT_FIELDS:
        item = value[key]
        if type(item) is not int or item < 1 or item > _LIMIT_DEFAULTS[key]:
            raise ValueError("INVALID_OBSERVATION")
        result[key] = item
    return result


def _validate_omissions(value: object, max_output_bytes: int) -> list[dict]:
    if type(value) is not list or len(value) > _MAX_OMISSION_CODES:
        raise ValueError("INVALID_OBSERVATION")
    codes: list[str] = []
    total = 0
    for entry in value:
        if type(entry) is not dict or set(entry) != _OMISSION_KEYS:
            raise ValueError("INVALID_OBSERVATION")
        code = entry["reason_code"]
        count = entry["count"]
        if (
            type(code) is not str
            or len(code) > _MAX_REASON_CODE_LENGTH
            or not code.isascii()
            or not _REASON_CODE_RE.fullmatch(code)
            or code not in _OMISSION_REASONS
        ):
            raise ValueError("INVALID_OBSERVATION")
        if type(count) is not int or count < 1:
            raise ValueError("INVALID_OBSERVATION")
        decimal_lower_bound = ((count.bit_length() - 1) * 30102) // 100000 + 1
        if decimal_lower_bound > max_output_bytes:
            raise ValueError("INVALID_OBSERVATION")
        total += _MIN_OMISSION_RECORD_BYTES
        if total > max_output_bytes:
            raise ValueError("INVALID_OBSERVATION")
        codes.append(code)
    if codes != sorted(set(codes)):
        raise ValueError("INVALID_OBSERVATION")
    return value


def _validate_phases(value: object) -> dict:
    if type(value) is not dict or set(value) != _PHASE_KEYS:
        raise ValueError("INVALID_OBSERVATION")
    for name in _PHASE_NAMES:
        entry = value[name]
        if type(entry) is not dict or set(entry) != _PHASE_ENTRY_KEYS:
            raise ValueError("INVALID_OBSERVATION")
        status = entry["status"]
        reason = entry["reason_code"]
        if type(status) is not str or status not in _PHASE_STATUS_VALUES:
            raise ValueError("INVALID_OBSERVATION")
        if reason is not None and (
            type(reason) is not str
            or len(reason) > _MAX_REASON_CODE_LENGTH
            or not reason.isascii()
            or not _REASON_CODE_RE.fullmatch(reason)
            or reason not in _OMISSION_REASONS
        ):
            raise ValueError("INVALID_OBSERVATION")
    return value


def _validate_container_record(
    value: object,
    max_output_bytes: int,
    charge: Callable[[int], None],
) -> None:
    if type(value) is not dict or set(value) != _CONTAINER_KEYS:
        raise ValueError("INVALID_OBSERVATION")
    charge(_MIN_RECORD_BYTES)
    identifier = value["id"]
    if (
        type(identifier) is not str
        or len(identifier) != 64
        or not identifier.isascii()
        or not _HEX_ID_RE.fullmatch(identifier)
    ):
        raise ValueError("INVALID_OBSERVATION")
    for flag in ("running", "publishes_ports", "relationships_complete"):
        if type(value[flag]) is not bool:
            raise ValueError("INVALID_OBSERVATION")
    for field in ("pid", "conmon_pid"):
        number = value[field]
        if number is not None and (
            type(number) is not int or number <= 0 or number > _MAX_PID_VALUE
        ):
            raise ValueError("INVALID_OBSERVATION")
    networks = value["networks"]
    if type(networks) is not list:
        raise ValueError("INVALID_OBSERVATION")
    ordered_networks: list[tuple[str, str]] = []
    for entry in networks:
        if type(entry) is not dict or set(entry) != _CONTAINER_NETWORK_KEYS:
            raise ValueError("INVALID_OBSERVATION")
        network_id = entry["network_id"]
        name_digest = entry["name_digest"]
        if network_id is not None and (
            type(network_id) is not str
            or len(network_id) != 64
            or not _HEX_ID_RE.fullmatch(network_id)
        ):
            raise ValueError("INVALID_OBSERVATION")
        if (
            type(name_digest) is not str
            or len(name_digest) != 64
            or not _SHA256_RE.fullmatch(name_digest)
        ):
            raise ValueError("INVALID_OBSERVATION")
        ordered_networks.append((network_id or "", name_digest))
    if ordered_networks != sorted(set(ordered_networks)):
        raise ValueError("INVALID_OBSERVATION")
    mounts = value["volume_mounts"]
    if type(mounts) is not list:
        raise ValueError("INVALID_OBSERVATION")
    digits: list[str] = []
    for entry in mounts:
        if type(entry) is not dict or set(entry) != _VOLUME_MOUNT_KEYS:
            raise ValueError("INVALID_OBSERVATION")
        if (
            type(entry["digest"]) is not str
            or len(entry["digest"]) != 64
            or not _SHA256_RE.fullmatch(entry["digest"])
            or entry["weak"] is not True
        ):
            raise ValueError("INVALID_OBSERVATION")
        digits.append(entry["digest"])
    if digits != sorted(set(digits)):
        raise ValueError("INVALID_OBSERVATION")
    if len(networks) + len(mounts) > max_output_bytes:
        raise ValueError("INVALID_OBSERVATION")


def _validate_network_record(value: object, charge: Callable[[int], None]) -> str:
    if type(value) is not dict or set(value) != _NETWORK_KEYS:
        raise ValueError("INVALID_OBSERVATION")
    charge(_MIN_RECORD_BYTES)
    identifier = value["id"]
    digest = value["name_digest"]
    if (
        type(identifier) is not str
        or len(identifier) != 64
        or not _HEX_ID_RE.fullmatch(identifier)
    ):
        raise ValueError("INVALID_OBSERVATION")
    if (
        type(digest) is not str
        or len(digest) != 64
        or not _SHA256_RE.fullmatch(digest)
    ):
        raise ValueError("INVALID_OBSERVATION")
    return identifier


def _validate_volume_record(value: object, charge: Callable[[int], None]) -> str:
    if type(value) is not dict or set(value) != _VOLUME_KEYS:
        raise ValueError("INVALID_OBSERVATION")
    charge(_MIN_RECORD_BYTES)
    if (
        type(value["digest"]) is not str
        or len(value["digest"]) != 64
        or not _SHA256_RE.fullmatch(value["digest"])
        or value["weak"] is not True
    ):
        raise ValueError("INVALID_OBSERVATION")
    return value["digest"]


def _validate_helper_record(value: object, charge: Callable[[int], None]) -> None:
    if type(value) is not dict or set(value) != _HELPER_KEYS:
        raise ValueError("INVALID_OBSERVATION")
    charge(_MIN_RECORD_BYTES)
    identity = {
        "pid": value["pid"],
        "boot_id": value["boot_id"],
        "start_ticks": value["start_ticks"],
    }
    _validate_identity(identity)
    executable = value["executable"]
    if type(executable) is not str or executable not in _HELPER_EXECUTABLES:
        raise ValueError("INVALID_OBSERVATION")
    for link in ("parent", "group_leader"):
        if value[link] is not None:
            _validate_identity(value[link])
    if type(value["relationships_complete"]) is not bool:
        raise ValueError("INVALID_OBSERVATION")


def _validate_link_record(
    value: object,
    container_ids: set[str],
    max_output_bytes: int,
    charge: Callable[[int], None],
) -> None:
    if type(value) is not dict or set(value) != _LINK_KEYS:
        raise ValueError("INVALID_OBSERVATION")
    charge(_MIN_LINK_BYTES)
    container_id = value["container_id"]
    if container_id is not None:
        if (
            type(container_id) is not str
            or not _HEX_ID_RE.fullmatch(container_id)
            or container_id not in container_ids
        ):
            raise ValueError("INVALID_OBSERVATION")
    if value["relation"] not in _RELATION_VALUES:
        raise ValueError("INVALID_OBSERVATION")
    target_kind = value["target_kind"]
    if target_kind not in _TARGET_KIND_VALUES:
        raise ValueError("INVALID_OBSERVATION")
    if value["evidence"] not in _EVIDENCE_VALUES:
        raise ValueError("INVALID_OBSERVATION")
    if value["status"] not in _LINK_STATUS_VALUES:
        raise ValueError("INVALID_OBSERVATION")
    if type(value["weak"]) is not bool:
        raise ValueError("INVALID_OBSERVATION")
    reason = value["reason_code"]
    if reason is not None and (
        type(reason) is not str
        or reason not in _OMISSION_REASONS
    ):
        raise ValueError("INVALID_OBSERVATION")
    target = value["target"]
    target_key = value["target_key"]
    via_key = value["via_key"]
    if target is None:
        if target_key is not None:
            raise ValueError("INVALID_OBSERVATION")
    elif target_kind == "process":
        identity = _validate_identity(target)
        expected_key = _identity_key(identity)
        if target_key != expected_key or len(expected_key) > _MAX_IDENTITY_KEY_LENGTH:
            raise ValueError("INVALID_OBSERVATION")
    elif target_kind == "network":
        if (
            type(target) is not str
            or len(target) != 64
            or not _HEX_ID_RE.fullmatch(target)
            or target_key != target
        ):
            raise ValueError("INVALID_OBSERVATION")
    else:
        if (
            type(target) is not str
            or len(target) != 64
            or not _SHA256_RE.fullmatch(target)
            or target_key != target
        ):
            raise ValueError("INVALID_OBSERVATION")
    if via_key is not None and (
        type(via_key) is not str
        or not via_key
        or len(via_key) > _MAX_IDENTITY_KEY_LENGTH
    ):
        raise ValueError("INVALID_OBSERVATION")


def _link_sort_key(record: Mapping[str, object]) -> tuple:
    return (
        record["container_id"] or "",
        record["relation"],
        record["target_kind"],
        record["target_key"] or "",
        record["via_key"] or "",
        record["evidence"],
        record["status"],
        record["reason_code"] or "",
    )


def _validate_podman_observation(observation: object) -> dict:
    if type(observation) is not dict or set(observation) != _OBSERVATION_KEYS:
        raise ValueError("INVALID_OBSERVATION")
    if observation["version"] != SCHEMA_VERSION or type(observation["version"]) is not int:
        raise ValueError("INVALID_OBSERVATION")
    if observation["visibility"] != VISIBILITY:
        raise ValueError("INVALID_OBSERVATION")
    started = observation["started_monotonic_ns"]
    ended = observation["ended_monotonic_ns"]
    for value in (started, ended):
        if type(value) is not int or value < 0 or value > _MAX_MONOTONIC_NS:
            raise ValueError("INVALID_OBSERVATION")
    if ended < started:
        raise ValueError("INVALID_OBSERVATION")
    linux_coverage = observation["linux_coverage"]
    if linux_coverage not in _LINUX_COVERAGE_VALUES:
        raise ValueError("INVALID_OBSERVATION")
    linux_boot_id = observation["linux_boot_id"]
    if linux_boot_id is not None:
        if (
            type(linux_boot_id) is not str
            or not linux_boot_id
            or len(linux_boot_id) > 128
            or not linux_boot_id.isascii()
            or not _BOOT_ID_RE.fullmatch(linux_boot_id)
        ):
            raise ValueError("INVALID_OBSERVATION")
    if linux_coverage != "UNAVAILABLE" and linux_boot_id is None:
        raise ValueError("INVALID_OBSERVATION")
    runtime = observation["runtime"]
    coverage = observation["coverage"]
    if runtime not in _RUNTIME_VALUES or coverage not in _COVERAGE_VALUES:
        raise ValueError("INVALID_OBSERVATION")
    digest = observation["runtime_context_digest"]
    if (
        type(digest) is not str
        or len(digest) != 64
        or not _SHA256_RE.fullmatch(digest)
    ):
        raise ValueError("INVALID_OBSERVATION")
    limits = _validate_limits_payload(observation["limits"])
    max_output_bytes = limits["max_output_bytes"]
    omissions = _validate_omissions(observation["omissions"], max_output_bytes)
    phases = _validate_phases(observation["phases"])

    containers = observation["containers"]
    networks = observation["networks"]
    volumes = observation["volumes"]
    helpers = observation["helpers"]
    links = observation["links"]
    for name, value in (
        ("containers", containers),
        ("networks", networks),
        ("volumes", volumes),
        ("helpers", helpers),
        ("links", links),
    ):
        if type(value) is not list:
            raise ValueError("INVALID_OBSERVATION")
    if (
        len(containers) > limits["max_records"]
        or len(networks) > limits["max_records"]
        or len(volumes) > limits["max_records"]
        or len(helpers) > limits["max_records"]
        or len(links) > limits["max_links"]
    ):
        raise ValueError("INVALID_OBSERVATION")
    minimum = 0

    def charge(amount: int) -> None:
        nonlocal minimum
        minimum += amount
        if minimum > max_output_bytes:
            raise ValueError("INVALID_OBSERVATION")

    for entry in omissions:
        charge(_MIN_OMISSION_RECORD_BYTES)
    container_ids: list[str] = []
    for record in containers:
        _validate_container_record(record, max_output_bytes, charge)
        container_ids.append(record["id"])
    if container_ids != sorted(set(container_ids)):
        raise ValueError("INVALID_OBSERVATION")
    network_ids: list[str] = []
    for record in networks:
        network_ids.append(_validate_network_record(record, charge))
    if network_ids != sorted(set(network_ids)):
        raise ValueError("INVALID_OBSERVATION")
    volume_ids: list[str] = []
    for record in volumes:
        volume_ids.append(_validate_volume_record(record, charge))
    if volume_ids != sorted(set(volume_ids)):
        raise ValueError("INVALID_OBSERVATION")
    helper_keys: list[tuple[int, str, str]] = []
    for record in helpers:
        _validate_helper_record(record, charge)
        helper_keys.append((record["pid"], record["boot_id"], record["start_ticks"]))
    if helper_keys != sorted(set(helper_keys)):
        raise ValueError("INVALID_OBSERVATION")
    link_order: list[tuple] = []
    for record in links:
        _validate_link_record(record, set(container_ids), max_output_bytes, charge)
        link_order.append(_link_sort_key(record))
    if link_order != sorted(set(link_order)):
        raise ValueError("INVALID_OBSERVATION")
    if coverage == "COMPLETE":
        if runtime != "AVAILABLE" or omissions:
            raise ValueError("INVALID_OBSERVATION")
        for name in _PHASE_NAMES:
            if phases[name]["status"] != "OK":
                raise ValueError("INVALID_OBSERVATION")
        if any(not record["relationships_complete"] for record in containers):
            raise ValueError("INVALID_OBSERVATION")
    if coverage == "NOT_APPLICABLE" and runtime != "ABSENT":
        raise ValueError("INVALID_OBSERVATION")
    if runtime == "ABSENT":
        if (
            coverage != "NOT_APPLICABLE"
            or containers
            or networks
            or volumes
            or helpers
            or links
            or omissions
        ):
            raise ValueError("INVALID_OBSERVATION")
    _bounded_compact_json_size(observation, max_output_bytes)
    return observation


class _QueryOutcome:
    def __init__(
        self,
        *,
        status: str,
        reason_code: str | None = None,
        stdout: bytes = b"",
    ) -> None:
        self.status = status
        self.reason_code = reason_code
        self.stdout = stdout


class _Collector:
    def __init__(
        self,
        linux: dict,
        limits: PodmanAuditLimits,
        runner: object,
        executable: str | None,
        monotonic: Callable[[], object],
        started_ns: int,
    ) -> None:
        self.linux = linux
        self.limits = limits
        self.runner = runner
        self.executable = executable
        self.monotonic = monotonic
        self.started_ns = started_ns
        self.deadline_seconds = (
            started_ns / 1_000_000_000.0 + limits.max_elapsed_ms / 1000.0
        )
        self.omissions = _PodmanOmissions()
        self.total_bytes = 0
        self.stopped = False
        self.stopped_reason: str | None = None
        self.phases = _empty_phases("SKIPPED")
        self.containers: list[dict] = []
        self.networks: list[dict] = []
        self.volumes: list[dict] = []
        self.helpers: list[dict] = []
        self.links: list[dict] = []
        self.runtime = "AVAILABLE"
        self.coverage = "UNAVAILABLE"
        self._network_inventory: dict[str, dict] = {}
        self._network_issue_reason: str | None = None
        self._volume_inventory: dict[str, dict] = {}
        self._volume_issue_reason: str | None = None
        self._referenced_network_ids: set[str] = set()
        self._referenced_network_name_digests: set[str] = set()
        self._referenced_volume_digests: set[str] = set()
        self._pending_projections: list[tuple[str, dict, dict]] = []

    def _elapsed(self) -> int:
        now = _read_monotonic_ns(self.monotonic)
        if now < self.started_ns:
            raise ValueError("INVALID_CLOCK_VALUE")
        return now - self.started_ns

    def _check_deadline(self) -> bool:
        if self.stopped:
            return False
        if self._elapsed() > self.limits.max_elapsed_ms * 1_000_000:
            self._stop("ELAPSED_LIMIT")
            return False
        return True

    def _stop(self, reason_code: str) -> None:
        if not self.stopped:
            self.stopped = True
            self.stopped_reason = reason_code
            self.omissions.add(reason_code)

    def _command(self, argv: tuple[str, ...]) -> _QueryOutcome:
        if not self._check_deadline():
            return _QueryOutcome(status="SKIPPED", reason_code=self.stopped_reason)
        try:
            result = self.runner.run(argv, deadline=self.deadline_seconds)  # type: ignore[attr-defined]
        except _PodmanTimeout:
            self.omissions.add("COMMAND_TIMEOUT")
            return _QueryOutcome(status="TRUNCATED", reason_code="COMMAND_TIMEOUT")
        except _PodmanPermissionDenied:
            self.omissions.add("COMMAND_PERMISSION_DENIED")
            return _QueryOutcome(
                status="INACCESSIBLE", reason_code="COMMAND_PERMISSION_DENIED"
            )
        except PermissionError:
            self.omissions.add("COMMAND_PERMISSION_DENIED")
            return _QueryOutcome(
                status="INACCESSIBLE", reason_code="COMMAND_PERMISSION_DENIED"
            )
        except _PodmanOutputLimit:
            self.omissions.add("COMMAND_BYTE_LIMIT")
            return _QueryOutcome(status="TRUNCATED", reason_code="COMMAND_BYTE_LIMIT")
        except _PodmanError:
            self.omissions.add("COMMAND_LAUNCH_FAILED")
            return _QueryOutcome(
                status="FAILED", reason_code="COMMAND_LAUNCH_FAILED"
            )
        except Exception:
            self.omissions.add("COMMAND_FAILED")
            return _QueryOutcome(status="FAILED", reason_code="COMMAND_FAILED")
        try:
            returncode = result.returncode
            stdout = result.stdout
            stderr = result.stderr
        except Exception:
            self.omissions.add("COMMAND_FAILED")
            return _QueryOutcome(status="FAILED", reason_code="COMMAND_FAILED")
        if type(returncode) is not int or type(stdout) is not bytes or type(stderr) is not bytes:
            self.omissions.add("COMMAND_FAILED")
            return _QueryOutcome(status="FAILED", reason_code="COMMAND_FAILED")
        if (
            len(stdout) > self.limits.max_command_bytes
            or len(stderr) > self.limits.max_command_bytes
        ):
            self.omissions.add("COMMAND_BYTE_LIMIT")
            return _QueryOutcome(status="TRUNCATED", reason_code="COMMAND_BYTE_LIMIT")
        self.total_bytes += len(stdout) + len(stderr)
        if self.total_bytes > self.limits.max_input_bytes:
            self._stop("AGGREGATE_BYTE_LIMIT")
            return _QueryOutcome(
                status="TRUNCATED", reason_code="AGGREGATE_BYTE_LIMIT"
            )
        if returncode != 0:
            self.omissions.add("COMMAND_NONZERO")
            return _QueryOutcome(status="FAILED", reason_code="COMMAND_NONZERO")
        if not self._check_deadline():
            return _QueryOutcome(status="TRUNCATED", reason_code="ELAPSED_LIMIT")
        return _QueryOutcome(status="OK", stdout=stdout)

    def _decode_array(
        self,
        outcome: _QueryOutcome,
    ) -> tuple[list[Any] | None, _QueryOutcome]:
        if outcome.status != "OK":
            return None, outcome
        try:
            decoded = json.loads(outcome.stdout.decode("utf-8", "strict"))
        except Exception:
            self.omissions.add("MALFORMED_OUTPUT")
            return None, _QueryOutcome(
                status="FAILED", reason_code="MALFORMED_OUTPUT"
            )
        if type(decoded) is not list:
            self.omissions.add("MALFORMED_OUTPUT")
            return None, _QueryOutcome(
                status="FAILED", reason_code="MALFORMED_OUTPUT"
            )
        return decoded, outcome

    def collect(self) -> dict:
        if self.executable is None:
            self.runtime = "ABSENT"
            self.coverage = "NOT_APPLICABLE"
            self.phases = _empty_phases("NOT_APPLICABLE")
            return self._finalize(_read_monotonic_ns(self.monotonic))

        version = self._command(("--version",))
        if version.status != "OK":
            self.phases["version"] = _phase(version.status, version.reason_code)
            self._set_runtime_from_failure(version)
            return self._finalize(self._elapsed_end())
        if version.stdout.rstrip(b" \t\r\n") != _PODMAN_VERSION:
            self.omissions.add("UNSUPPORTED_VERSION")
            self.phases["version"] = _phase("FAILED", "UNSUPPORTED_VERSION")
            self.runtime = "UNSUPPORTED"
            self.coverage = "UNAVAILABLE"
            return self._finalize(self._elapsed_end())
        self.phases["version"] = _phase("OK")

        info = self._command(
            ("info", "--format", "{{.Host.Security.Rootless}}")
        )
        if info.status != "OK":
            self.phases["info"] = _phase(info.status, info.reason_code)
            self._set_runtime_from_failure(info)
            return self._finalize(self._elapsed_end())
        if info.stdout.strip() != b"true":
            self.omissions.add("NON_ROOTLESS")
            self.phases["info"] = _phase("FAILED", "NON_ROOTLESS")
            self.runtime = "NON_ROOTLESS"
            self.coverage = "UNAVAILABLE"
            return self._finalize(self._elapsed_end())
        self.phases["info"] = _phase("OK")

        ps_array, ps_outcome = self._decode_array(
            self._command(("ps", "--all", "--no-trunc", "--format", "json"))
        )
        network_array, network_outcome = self._decode_array(
            self._command(
                ("network", "ls", "--no-trunc", "--format", "json")
            )
        )
        volume_array, volume_outcome = self._decode_array(
            self._command(("volume", "ls", "--format", "json"))
        )

        container_states: dict[str, bool] = {}
        if ps_array is not None:
            ps_status, ps_reason, container_ids, states = self._parse_container_list(
                ps_array
            )
            self.phases["containers"] = _phase(ps_status, ps_reason)
            container_states = states
        else:
            self.phases["containers"] = _phase(
                ps_outcome.status, ps_outcome.reason_code
            )
            container_ids = []
        self._container_list_ids = container_ids

        network_prepared = False
        if network_array is not None:
            self._validate_network_list(network_array)
            network_prepared = True
        else:
            self.phases["networks"] = _phase(
                network_outcome.status, network_outcome.reason_code
            )

        volume_prepared = False
        if volume_array is not None:
            self._validate_volume_list(volume_array)
            volume_prepared = True
        else:
            self.phases["volumes"] = _phase(
                volume_outcome.status, volume_outcome.reason_code
            )

        self._inspect_containers(container_states)
        if network_prepared:
            self._select_network_list()
        if volume_prepared:
            self._select_volume_list()
        self._project_containers()
        self._build_helpers_and_links()
        self._aggregate_runtime()
        ended = self._elapsed_end()
        return self._finalize(ended)

    def _elapsed_end(self) -> int:
        return _read_monotonic_ns(self.monotonic)

    def _set_runtime_from_failure(self, outcome: _QueryOutcome) -> None:
        if outcome.status == "INACCESSIBLE":
            self.runtime = "INACCESSIBLE"
        elif outcome.status == "TRUNCATED":
            self.runtime = "TRUNCATED"
        else:
            self.runtime = "FAILED"
        self.coverage = "UNAVAILABLE"

    def _parse_container_list(
        self, records: list[Any]
    ) -> tuple[str, str | None, list[str], dict[str, bool]]:
        valid: dict[str, bool] = {}
        duplicates: set[str] = set()
        malformed = 0
        invalid_ids = 0
        for record in records:
            if type(record) is not dict:
                malformed += 1
                continue
            identifier = record.get("Id")
            if (
                type(identifier) is not str
                or len(identifier) != 64
                or not identifier.isascii()
                or not _HEX_ID_RE.fullmatch(identifier)
            ):
                invalid_ids += 1
                continue
            state = record.get("State")
            running = state == "running" if type(state) is str else False
            if identifier in valid or identifier in duplicates:
                duplicates.add(identifier)
                valid.pop(identifier, None)
                continue
            valid[identifier] = running
        if malformed:
            self.omissions.add("MALFORMED_RECORD", malformed)
        if invalid_ids:
            self.omissions.add("INVALID_ID", invalid_ids)
        if duplicates:
            self.omissions.add("DUPLICATE_ID", len(duplicates))
        sorted_ids = sorted(valid)
        limit = self.limits.max_records
        retained = sorted_ids[:limit]
        omitted = len(sorted_ids) - len(retained)
        if omitted > 0:
            self.omissions.add("CONTAINER_RECORD_LIMIT", omitted)
        states = {identifier: valid[identifier] for identifier in retained}
        if omitted > 0:
            status, reason = "PARTIAL", "CONTAINER_RECORD_LIMIT"
        elif malformed or invalid_ids or duplicates:
            reason = (
                "DUPLICATE_ID"
                if duplicates
                else "INVALID_ID"
                if invalid_ids
                else "MALFORMED_RECORD"
            )
            status, reason = "PARTIAL", reason
        else:
            status, reason = "OK", None
        return status, reason, retained, states

    def _validate_network_list(self, records: list[Any]) -> None:
        valid: dict[str, dict] = {}
        duplicates: set[str] = set()
        malformed = 0
        invalid_ids = 0
        names: dict[str, set[str]] = {}
        for record in records:
            if type(record) is not dict:
                malformed += 1
                continue
            identifier = record.get("id")
            name = record.get("name")
            if (
                type(identifier) is not str
                or len(identifier) != 64
                or not identifier.isascii()
                or not _HEX_ID_RE.fullmatch(identifier)
            ):
                invalid_ids += 1
                continue
            if type(name) is not str or not name or "\0" in name:
                malformed += 1
                continue
            digest = _name_digest("network", name)
            if identifier in valid or identifier in duplicates:
                duplicates.add(identifier)
                valid.pop(identifier, None)
                continue
            valid[identifier] = {"id": identifier, "name_digest": digest}
            names.setdefault(digest, set()).add(identifier)
        duplicate_names = {
            digest for digest, ids in names.items() if len(ids) > 1
        }
        for digest in duplicate_names:
            for identifier in names[digest]:
                valid.pop(identifier, None)
        if malformed:
            self.omissions.add("MALFORMED_RECORD", malformed)
        if invalid_ids:
            self.omissions.add("INVALID_ID", invalid_ids)
        if duplicates:
            self.omissions.add("DUPLICATE_ID", len(duplicates))
        if duplicate_names:
            self.omissions.add("DUPLICATE_NETWORK_NAME", len(duplicate_names))
        self._network_inventory = valid
        self._network_issue_reason = (
            "DUPLICATE_NETWORK_NAME"
            if duplicate_names
            else "DUPLICATE_ID"
            if duplicates
            else "INVALID_ID"
            if invalid_ids
            else "MALFORMED_RECORD"
            if malformed
            else None
        )

    def _select_network_list(self) -> None:
        valid = self._network_inventory
        sorted_ids = sorted(valid)
        referenced = [
            identifier
            for identifier in sorted_ids
            if identifier in self._referenced_network_ids
            or valid[identifier]["name_digest"]
            in self._referenced_network_name_digests
        ]
        referenced_set = set(referenced)
        unreferenced = [
            identifier
            for identifier in sorted_ids
            if identifier not in referenced_set
        ]
        limit = self.limits.max_records
        retained = (referenced + unreferenced)[:limit]
        omitted = len(sorted_ids) - len(retained)
        if omitted > 0:
            self.omissions.add("NETWORK_RECORD_LIMIT", omitted)
        self.networks = sorted(
            (valid[identifier] for identifier in retained),
            key=lambda record: record["id"],
        )
        if omitted > 0:
            self.phases["networks"] = _phase("PARTIAL", "NETWORK_RECORD_LIMIT")
        elif self._network_issue_reason is not None:
            self.phases["networks"] = _phase(
                "PARTIAL", self._network_issue_reason
            )
        else:
            self.phases["networks"] = _phase("OK")

    def _validate_volume_list(self, records: list[Any]) -> None:
        valid: dict[str, dict] = {}
        duplicates: set[str] = set()
        malformed = 0
        for record in records:
            if type(record) is not dict:
                malformed += 1
                continue
            name = record.get("Name")
            if type(name) is not str or not name or "\0" in name:
                malformed += 1
                continue
            digest = _name_digest("volume", name)
            if digest in valid or digest in duplicates:
                duplicates.add(digest)
                valid.pop(digest, None)
                continue
            valid[digest] = {"digest": digest, "weak": True}
        if malformed:
            self.omissions.add("MALFORMED_RECORD", malformed)
        if duplicates:
            self.omissions.add("DUPLICATE_ID", len(duplicates))
        self._volume_inventory = valid
        self._volume_issue_reason = (
            "DUPLICATE_ID"
            if duplicates
            else "MALFORMED_RECORD"
            if malformed
            else None
        )

    def _select_volume_list(self) -> None:
        valid = self._volume_inventory
        sorted_digests = sorted(valid)
        referenced = [
            digest
            for digest in sorted_digests
            if digest in self._referenced_volume_digests
        ]
        referenced_set = set(referenced)
        unreferenced = [
            digest
            for digest in sorted_digests
            if digest not in referenced_set
        ]
        limit = self.limits.max_records
        retained = (referenced + unreferenced)[:limit]
        omitted = len(sorted_digests) - len(retained)
        if omitted > 0:
            self.omissions.add("VOLUME_RECORD_LIMIT", omitted)
        self.volumes = sorted(
            (valid[digest] for digest in retained),
            key=lambda record: record["digest"],
        )
        if omitted > 0:
            self.phases["volumes"] = _phase("PARTIAL", "VOLUME_RECORD_LIMIT")
        elif self._volume_issue_reason is not None:
            self.phases["volumes"] = _phase(
                "PARTIAL", self._volume_issue_reason
            )
        else:
            self.phases["volumes"] = _phase("OK")

    def _capture_container_references(self, observed: dict) -> None:
        network_settings = observed.get("NetworkSettings")
        networks_value = (
            network_settings.get("Networks")
            if type(network_settings) is dict
            else None
        )
        if type(networks_value) is dict:
            for raw_name, entry in networks_value.items():
                if (
                    type(raw_name) is not str
                    or not raw_name
                    or "\0" in raw_name
                    or type(entry) is not dict
                ):
                    continue
                key_digest = _name_digest("network", raw_name)
                self._referenced_network_name_digests.add(key_digest)
                raw_network_id = entry.get("NetworkID")
                if (
                    type(raw_network_id) is not str
                    or not raw_network_id
                    or "\0" in raw_network_id
                ):
                    continue
                if (
                    len(raw_network_id) == 64
                    and raw_network_id.isascii()
                    and _HEX_ID_RE.fullmatch(raw_network_id)
                ):
                    self._referenced_network_ids.add(raw_network_id)
                else:
                    value_digest = _name_digest("network", raw_network_id)
                    if value_digest != key_digest:
                        self._referenced_network_name_digests.add(value_digest)
        mounts_value = observed.get("Mounts")
        if type(mounts_value) is list:
            for entry in mounts_value:
                if type(entry) is not dict:
                    continue
                mount_type = entry.get("Type")
                if type(mount_type) is not str or mount_type != "volume":
                    continue
                raw_name = entry.get("Name")
                if (
                    type(raw_name) is not str
                    or not raw_name
                    or "\0" in raw_name
                ):
                    continue
                self._referenced_volume_digests.add(
                    _name_digest("volume", raw_name)
                )

    def _inspect_containers(self, states: dict[str, bool]) -> None:
        if not self._container_list_ids:
            list_phase = self.phases["containers"]
            if list_phase["status"] == "OK":
                self.phases["container_inspect"] = _phase("OK")
            else:
                reason = list_phase["reason_code"]
                self.phases["container_inspect"] = _phase(
                    "SKIPPED", reason if type(reason) is str else None
                )
            return
        inspect_status = "OK"
        inspect_reason: str | None = None
        for identifier in self._container_list_ids:
            base = {
                "id": identifier,
                "running": states.get(identifier, False),
                "pid": None,
                "conmon_pid": None,
                "publishes_ports": False,
                "networks": [],
                "volume_mounts": [],
                "relationships_complete": False,
            }
            if self.stopped:
                self.containers.append(base)
                if inspect_status == "OK":
                    inspect_status, inspect_reason = "TRUNCATED", self.stopped_reason
                continue
            outcome = self._command(
                ("container", "inspect", "--format", "json", identifier)
            )
            array, outcome = self._decode_array(outcome)
            if array is None:
                code = outcome.reason_code or "INSPECT_FAILED"
                if code in ("COMMAND_PERMISSION_DENIED",):
                    record_code = "INSPECT_INACCESSIBLE"
                    status = "INACCESSIBLE"
                elif code in (
                    "COMMAND_BYTE_LIMIT",
                    "AGGREGATE_BYTE_LIMIT",
                    "ELAPSED_LIMIT",
                    "COMMAND_TIMEOUT",
                ):
                    record_code = "INSPECT_TRUNCATED"
                    status = "TRUNCATED"
                elif code in ("MALFORMED_OUTPUT",):
                    record_code = "INSPECT_MALFORMED"
                    status = "FAILED"
                else:
                    record_code = "INSPECT_FAILED"
                    status = "FAILED"
                self.omissions.add(record_code)
                if inspect_status == "OK":
                    inspect_status, inspect_reason = status, record_code
                self.containers.append(base)
                continue
            if len(array) != 1 or type(array[0]) is not dict:
                self.omissions.add("INSPECT_MALFORMED")
                if inspect_status == "OK":
                    inspect_status, inspect_reason = "FAILED", "INSPECT_MALFORMED"
                self.containers.append(base)
                continue
            observed = array[0]
            observed_id = observed.get("Id")
            if (
                type(observed_id) is not str
                or len(observed_id) != 64
                or not _HEX_ID_RE.fullmatch(observed_id)
            ):
                self.omissions.add("INVALID_ID")
                if inspect_status == "OK":
                    inspect_status, inspect_reason = "FAILED", "INVALID_ID"
                self.containers.append(base)
                continue
            if observed_id != identifier:
                self.omissions.add("CONTRADICTORY_ID")
                if inspect_status == "OK":
                    inspect_status, inspect_reason = "PARTIAL", "CONTRADICTORY_ID"
                self.containers.append(base)
                continue
            self._capture_container_references(observed)
            self._pending_projections.append((identifier, observed, base))
        self.phases["container_inspect"] = _phase(inspect_status, inspect_reason)

    def _project_containers(self) -> None:
        pending = self._pending_projections
        self._pending_projections = []
        for identifier, observed, base in pending:
            self.containers.append(
                self._project_container(identifier, observed, base)
            )
        self.containers.sort(key=lambda record: record["id"])

    def _project_container(
        self, identifier: str, observed: dict, base: dict
    ) -> dict:
        complete = True
        state = observed.get("State")
        running = base["running"]
        pid: int | None = None
        conmon_pid: int | None = None
        if type(state) is dict:
            running_value = state.get("Running")
            if type(running_value) is bool:
                running = running_value
            else:
                complete = False
                self.omissions.add("INVALID_CONTAINER_STATE")
            raw_pid = state.get("Pid", 0)
            if raw_pid is None or raw_pid == 0:
                pid = None
                if running:
                    complete = False
                    self.omissions.add("MISSING_PID")
            elif (
                type(raw_pid) is int
                and 0 < raw_pid <= _MAX_PID_VALUE
            ):
                pid = raw_pid
            else:
                complete = False
                self.omissions.add("INVALID_PID")
            raw_conmon = state.get("ConmonPid", 0)
            if raw_conmon is None or raw_conmon == 0:
                conmon_pid = None
                if running:
                    complete = False
                    self.omissions.add("MISSING_PID")
            elif (
                type(raw_conmon) is int
                and 0 < raw_conmon <= _MAX_PID_VALUE
            ):
                conmon_pid = raw_conmon
            else:
                complete = False
                self.omissions.add("INVALID_PID")
        else:
            complete = False
            self.omissions.add("INVALID_CONTAINER_STATE")

        network_settings = observed.get("NetworkSettings")
        networks_value = (
            network_settings.get("Networks")
            if type(network_settings) is dict
            else None
        )
        networks: list[dict] = []
        membership_links: list[dict] = []
        if type(networks_value) is not dict:
            complete = False
            self.omissions.add("MISSING_NETWORK_FIELDS")
            membership_links.append(_link(
                identifier,
                "NETWORK",
                "network",
                None,
                None,
                None,
                "NETWORK_MEMBERSHIP",
                "UNLINKED",
                "MISSING_NETWORK_FIELDS",
                False,
            ))
        else:
            seen_networks: set[tuple[str, str]] = set()
            for raw_name in sorted(networks_value, key=lambda item: str(item)):
                entry = networks_value[raw_name]
                if type(raw_name) is not str or not raw_name or "\0" in raw_name or type(entry) is not dict:
                    complete = False
                    self.omissions.add("NETWORK_MEMBERSHIP_MALFORMED")
                    continue
                key_digest = _name_digest("network", raw_name)
                raw_network_id = entry.get("NetworkID")
                network_id: str | None = None
                name_digest = key_digest
                if type(raw_network_id) is not str or not raw_network_id or "\0" in raw_network_id:
                    complete = False
                    self.omissions.add("NETWORK_MEMBERSHIP_MALFORMED")
                elif (
                    len(raw_network_id) == 64
                    and raw_network_id.isascii()
                    and _HEX_ID_RE.fullmatch(raw_network_id)
                ):
                    network_id = raw_network_id
                else:
                    value_digest = _name_digest("network", raw_network_id)
                    if value_digest != key_digest:
                        name_digest = value_digest
                resolved, resolution = self._resolve_network(network_id, name_digest, key_digest)
                if resolved is not None:
                    network_id, matched_digest = resolved
                    name_digest = matched_digest
                    record = {
                        "network_id": network_id,
                        "name_digest": name_digest,
                    }
                    if (network_id or "", name_digest) in seen_networks:
                        complete = False
                        self.omissions.add("DUPLICATE_ID")
                    else:
                        seen_networks.add((network_id or "", name_digest))
                        networks.append(record)
                    membership_links.append(_link(
                        identifier,
                        "NETWORK",
                        "network",
                        network_id,
                        network_id,
                        None,
                        "NETWORK_MEMBERSHIP",
                        "LINKED",
                        None,
                        False,
                    ))
                else:
                    complete = False
                    self.omissions.add(resolution)
                    unresolved_record: dict[str, object] = {
                        "network_id": network_id,
                        "name_digest": name_digest,
                    }
                    if (network_id or "", name_digest) not in seen_networks:
                        seen_networks.add((network_id or "", name_digest))
                        networks.append(unresolved_record)
                    membership_links.append(_link(
                        identifier,
                        "NETWORK",
                        "network",
                        network_id,
                        network_id,
                        None,
                        "NETWORK_MEMBERSHIP",
                        "AMBIGUOUS"
                        if resolution == "NETWORK_CONTRADICTION"
                        else "UNLINKED",
                        resolution,
                        False,
                    ))
        networks.sort(key=lambda item: (item["network_id"] or "", item["name_digest"]))

        mounts_value = observed.get("Mounts")
        mounts: list[dict] = []
        mount_links: list[dict] = []
        if type(mounts_value) is not list:
            complete = False
            self.omissions.add("MISSING_MOUNT_FIELDS")
            mount_links.append(_link(
                identifier,
                "VOLUME",
                "volume",
                None,
                None,
                None,
                "VOLUME_MOUNT_WEAK",
                "UNLINKED",
                "MISSING_MOUNT_FIELDS",
                True,
            ))
        else:
            seen_digests: set[str] = set()
            listed_volumes = {record["digest"] for record in self.volumes}
            for entry in mounts_value:
                if type(entry) is not dict:
                    complete = False
                    self.omissions.add("VOLUME_MOUNT_MALFORMED")
                    continue
                mount_type = entry.get("Type")
                if type(mount_type) is not str:
                    complete = False
                    self.omissions.add("VOLUME_MOUNT_MALFORMED")
                    continue
                if mount_type != "volume":
                    continue
                raw_name = entry.get("Name")
                if type(raw_name) is not str or not raw_name or "\0" in raw_name:
                    complete = False
                    self.omissions.add("VOLUME_MOUNT_MALFORMED")
                    continue
                digest = _name_digest("volume", raw_name)
                if digest in seen_digests:
                    continue
                seen_digests.add(digest)
                mounts.append({"digest": digest, "weak": True})
                if digest in listed_volumes:
                    mount_links.append(_link(
                        identifier,
                        "VOLUME",
                        "volume",
                        digest,
                        digest,
                        None,
                        "VOLUME_MOUNT_WEAK",
                        "LINKED",
                        None,
                        True,
                    ))
                else:
                    complete = False
                    self.omissions.add("VOLUME_NOT_LISTED")
                    mount_links.append(_link(
                        identifier,
                        "VOLUME",
                        "volume",
                        digest,
                        digest,
                        None,
                        "VOLUME_MOUNT_WEAK",
                        "UNLINKED",
                        "VOLUME_NOT_LISTED",
                        True,
                    ))
        mounts.sort(key=lambda item: item["digest"])

        publishes_ports = False
        if type(network_settings) is dict:
            ports = network_settings.get("Ports")
            if type(ports) is dict and bool(ports):
                publishes_ports = True
        host_config = observed.get("HostConfig")
        if type(host_config) is dict:
            bindings = host_config.get("PortBindings")
            if type(bindings) is dict and bool(bindings):
                publishes_ports = True

        self.links.extend(membership_links)
        self.links.extend(mount_links)
        return {
            "id": identifier,
            "running": running,
            "pid": pid,
            "conmon_pid": conmon_pid,
            "publishes_ports": publishes_ports,
            "networks": networks,
            "volume_mounts": mounts,
            "relationships_complete": complete,
        }

    def _resolve_network(
        self,
        explicit_id: str | None,
        name_digest: str,
        key_digest: str,
    ) -> tuple[tuple[str, str] | None, str]:
        by_id = {record["id"]: record for record in self.networks}
        by_name: dict[str, list[dict]] = {}
        for record in self.networks:
            by_name.setdefault(record["name_digest"], []).append(record)
        id_match = by_id.get(explicit_id) if explicit_id is not None else None
        name_matches: list[dict] = []
        for digest in (key_digest, name_digest):
            for candidate in by_name.get(digest, ()):
                if candidate not in name_matches:
                    name_matches.append(candidate)
        if id_match is not None:
            if name_matches and any(
                candidate["id"] != id_match["id"] for candidate in name_matches
            ):
                return None, "NETWORK_CONTRADICTION"
            return (id_match["id"], id_match["name_digest"]), ""
        if explicit_id is not None:
            return None, "STALE_NETWORK_ID"
        if len(name_matches) == 1:
            match = name_matches[0]
            return (match["id"], match["name_digest"]), ""
        if len(name_matches) > 1:
            return None, "NETWORK_CONTRADICTION"
        return None, "NETWORK_UNRESOLVED"

    def _build_helpers_and_links(self) -> None:
        processes = self.linux["processes"]
        by_pid: dict[int, list[dict]] = {}
        by_identity: dict[str, dict] = {}
        for record in processes:
            by_pid.setdefault(record["pid"], []).append(record)
            by_identity[_identity_key(record)] = record

        process_links: list[dict] = []
        candidate_identities: dict[str, list[tuple[str, str]]] = {}
        for container in self.containers:
            identifier = container["id"]
            for field, relation in (("pid", "PID"), ("conmon_pid", "CONMON_PID")):
                candidate_pid = container[field]
                if candidate_pid is None:
                    if container["running"]:
                        process_links.append(_link(
                            identifier,
                            relation,
                            "process",
                            None,
                            None,
                            None,
                            "RUNTIME_PID_CANDIDATE",
                            "UNLINKED",
                            "MISSING_PID",
                            False,
                        ))
                    continue
                matches = by_pid.get(candidate_pid, [])
                if len(matches) == 1:
                    match = matches[0]
                    identity = {
                        "pid": match["pid"],
                        "boot_id": match["boot_id"],
                        "start_ticks": match["start_ticks"],
                    }
                    key = _identity_key(identity)
                    process_links.append(_link(
                        identifier,
                        relation,
                        "process",
                        identity,
                        key,
                        None,
                        "RUNTIME_PID_CANDIDATE",
                        "LINKED",
                        None,
                        False,
                    ))
                    candidate_identities.setdefault(key, []).append(
                        (identifier, relation)
                    )
                elif len(matches) > 1:
                    process_links.append(_link(
                        identifier,
                        relation,
                        "process",
                        None,
                        None,
                        None,
                        "RUNTIME_PID_CANDIDATE",
                        "AMBIGUOUS",
                        "PID_AMBIGUOUS",
                        False,
                    ))
                    container["relationships_complete"] = False
                    self.omissions.add("PID_AMBIGUOUS")
                else:
                    process_links.append(_link(
                        identifier,
                        relation,
                        "process",
                        None,
                        None,
                        None,
                        "RUNTIME_PID_CANDIDATE",
                        "UNLINKED",
                        "PID_NOT_OBSERVED",
                        False,
                    ))
                    container["relationships_complete"] = False
                    self.omissions.add("PID_NOT_OBSERVED")
        self.links.extend(process_links)

        helper_records: list[dict] = []
        for record in processes:
            if record["executable"] not in _HELPER_EXECUTABLES:
                continue
            helper_records.append({
                "pid": record["pid"],
                "boot_id": record["boot_id"],
                "start_ticks": record["start_ticks"],
                "executable": record["executable"],
                "parent": copy.deepcopy(record["parent"]),
                "group_leader": copy.deepcopy(record["group_leader"]),
                "relationships_complete": record["relationships_complete"],
            })
        helper_records.sort(
            key=lambda item: (item["pid"], item["boot_id"], item["start_ticks"])
        )
        limit = self.limits.max_records
        omitted = len(helper_records) - limit
        if omitted > 0:
            self.omissions.add("HELPER_RECORD_LIMIT", omitted)
            helper_records = helper_records[:limit]
        self.helpers = helper_records

        helper_links: list[dict] = []
        for helper in self.helpers:
            identity = {
                "pid": helper["pid"],
                "boot_id": helper["boot_id"],
                "start_ticks": helper["start_ticks"],
            }
            key = _identity_key(identity)
            chain = self._relationship_chain(helper, by_identity)
            helper_matches: list[tuple[str, str]] = []
            seen_matches: set[tuple[str, str]] = set()
            for ancestor_key in chain:
                for container_id, _relation in candidate_identities.get(
                    ancestor_key, ()
                ):
                    item = (container_id, ancestor_key)
                    if item not in seen_matches:
                        seen_matches.add(item)
                        helper_matches.append(item)
            if not helper["relationships_complete"]:
                linked_container_id = (
                    helper_matches[0][0] if len(helper_matches) == 1 else None
                )
                helper_links.append(_link(
                    linked_container_id,
                    "HELPER",
                    "process",
                    identity,
                    key,
                    helper_matches[0][1] if len(helper_matches) == 1 else None,
                    "VERIFIED_PROCESS_RELATIONSHIP",
                    "UNLINKED",
                    "LINUX_RELATIONSHIPS_INCOMPLETE",
                    False,
                ))
                self.omissions.add("LINUX_RELATIONSHIPS_INCOMPLETE")
                continue
            if len(helper_matches) == 1:
                container_id, via_key = helper_matches[0]
                helper_links.append(_link(
                    container_id,
                    "HELPER",
                    "process",
                    identity,
                    key,
                    via_key,
                    "VERIFIED_PROCESS_RELATIONSHIP",
                    "LINKED",
                    None,
                    False,
                ))
            elif len(helper_matches) > 1:
                helper_links.append(_link(
                    None,
                    "HELPER",
                    "process",
                    identity,
                    key,
                    None,
                    "VERIFIED_PROCESS_RELATIONSHIP",
                    "AMBIGUOUS",
                    "PROCESS_RELATIONSHIP_AMBIGUOUS",
                    False,
                ))
                self.omissions.add("PROCESS_RELATIONSHIP_AMBIGUOUS")
            else:
                helper_links.append(_link(
                    None,
                    "HELPER",
                    "process",
                    identity,
                    key,
                    None,
                    "VERIFIED_PROCESS_RELATIONSHIP",
                    "UNLINKED",
                    "PID_NOT_OBSERVED",
                    False,
                ))
        self.links.extend(helper_links)
        self._sort_and_trim_links()

    def _relationship_chain(
        self, helper: dict, by_identity: dict[str, dict]
    ) -> list[str]:
        start_record = by_identity.get(
            _identity_key({
                "pid": helper["pid"],
                "boot_id": helper["boot_id"],
                "start_ticks": helper["start_ticks"],
            })
        )
        if start_record is None:
            return []
        queue = [
            start_record["parent"],
            start_record["group_leader"],
        ]
        seen: set[str] = set()
        chain: list[str] = []
        while queue:
            identity = queue.pop(0)
            if identity is None:
                continue
            key = _identity_key(identity)
            if key in seen:
                continue
            seen.add(key)
            chain.append(key)
            record = by_identity.get(key)
            if record is not None:
                queue.append(record["parent"])
                queue.append(record["group_leader"])
        return chain

    def _sort_and_trim_links(self) -> None:
        unique: dict[tuple, dict] = {}
        for link in self.links:
            unique.setdefault(_link_sort_key(link), link)
        self.links = sorted(unique.values(), key=_link_sort_key)
        limit = self.limits.max_links
        omitted = len(self.links) - limit
        if omitted > 0:
            self.omissions.add("LINK_LIMIT", omitted)
            self.links = self.links[:limit]

    def _aggregate_runtime(self) -> None:
        statuses = [
            self.phases[name]["status"]
            for name in ("containers", "container_inspect", "networks", "volumes")
        ]
        if "INACCESSIBLE" in statuses:
            self.runtime = "INACCESSIBLE"
        elif "FAILED" in statuses:
            self.runtime = "FAILED"
        elif "TRUNCATED" in statuses:
            self.runtime = "TRUNCATED"
        elif "PARTIAL" in statuses or self.omissions:
            self.runtime = "PARTIAL"
        else:
            self.runtime = "AVAILABLE"
        if self.runtime == "AVAILABLE":
            self.coverage = "COMPLETE"
        elif any(status in ("OK", "PARTIAL") for status in statuses):
            self.coverage = "PARTIAL"
        else:
            self.coverage = "UNAVAILABLE"

    def _finalize(self, ended_ns: int) -> dict:
        if ended_ns < self.started_ns:
            raise ValueError("INVALID_CLOCK_VALUE")
        elapsed = ended_ns - self.started_ns
        if self.runtime != "ABSENT" and elapsed > self.limits.max_elapsed_ms * 1_000_000:
            if not self.stopped:
                self._stop("ELAPSED_LIMIT")
                if self.runtime in ("AVAILABLE", "PARTIAL", "TRUNCATED"):
                    self.runtime = "TRUNCATED"
                self.coverage = (
                    "PARTIAL" if self.coverage == "COMPLETE" else self.coverage
                )
        observation = {
            "version": SCHEMA_VERSION,
            "visibility": VISIBILITY,
            "started_monotonic_ns": self.started_ns,
            "ended_monotonic_ns": ended_ns,
            "linux_coverage": self.linux["coverage"],
            "linux_boot_id": copy.deepcopy(self.linux["boot_id"]),
            "runtime": self.runtime,
            "coverage": self.coverage,
            "runtime_context_digest": _runtime_context_digest(self.executable),
            "limits": self.limits.as_dict(),
            "omissions": self.omissions.as_list(),
            "phases": copy.deepcopy(self.phases),
            "containers": self.containers,
            "networks": self.networks,
            "volumes": self.volumes,
            "helpers": self.helpers,
            "links": self.links,
        }
        return _fit_podman_output(observation, self.omissions, self.limits)


def _link(
    container_id: str | None,
    relation: str,
    target_kind: str,
    target: object,
    target_key: str | None,
    via_key: str | None,
    evidence: str,
    status: str,
    reason_code: str | None,
    weak: bool,
) -> dict:
    return {
        "container_id": container_id,
        "relation": relation,
        "target_kind": target_kind,
        "target": target,
        "target_key": target_key,
        "via_key": via_key,
        "evidence": evidence,
        "status": status,
        "reason_code": reason_code,
        "weak": weak,
    }


def _fit_podman_output(
    observation: dict,
    omissions: _PodmanOmissions,
    limits: PodmanAuditLimits,
) -> dict:
    max_output = limits.max_output_bytes
    base_probe = dict(observation)
    base_probe["containers"] = []
    base_probe["networks"] = []
    base_probe["volumes"] = []
    base_probe["helpers"] = []
    base_probe["links"] = []
    base_probe["omissions"] = omissions.as_list()
    if _compact_json_size(base_probe) > max_output:
        raise ValueError("OUTPUT_LIMIT_BELOW_ENVELOPE")
    dropped = 0

    def trim_one() -> bool:
        nonlocal dropped
        for name in ("links", "helpers", "volumes", "networks", "containers"):
            if observation[name]:
                observation[name].pop()
                dropped += 1
                if name == "containers":
                    surviving_ids = {
                        record["id"] for record in observation["containers"]
                    }
                    kept_links = [
                        link for link in observation["links"]
                        if link["container_id"] is None
                        or link["container_id"] in surviving_ids
                    ]
                    dropped += len(observation["links"]) - len(kept_links)
                    observation["links"] = kept_links
                return True
        return False

    while _compact_json_size(observation) > max_output:
        if not trim_one():
            break
    if dropped:
        omissions.add("OUTPUT_BYTE_LIMIT", dropped)
        observation["omissions"] = omissions.as_list()
        if observation["coverage"] == "COMPLETE":
            observation["coverage"] = "PARTIAL"
        if observation["runtime"] == "AVAILABLE":
            observation["runtime"] = "PARTIAL"
    while _compact_json_size(observation) > max_output:
        if observation["omissions"]:
            # Omission growth can itself cross the bound: fall back to a
            # bounded empty-record observation with a fixed omission count.
            observation["containers"] = []
            observation["networks"] = []
            observation["volumes"] = []
            observation["helpers"] = []
            observation["links"] = []
            omissions.add("OUTPUT_BYTE_LIMIT", 1)
            observation["omissions"] = omissions.as_list()
            if observation["coverage"] == "COMPLETE":
                observation["coverage"] = "PARTIAL"
            if observation["runtime"] == "AVAILABLE":
                observation["runtime"] = "PARTIAL"
            if _compact_json_size(observation) <= max_output:
                break
        # If the fixed envelope including omissions cannot fit, fail closed.
        if _compact_json_size(observation) > max_output:
            raise ValueError("OUTPUT_LIMIT_BELOW_ENVELOPE")
    observation["containers"].sort(key=lambda record: record["id"])
    observation["networks"].sort(key=lambda record: record["id"])
    observation["volumes"].sort(key=lambda record: record["digest"])
    observation["helpers"].sort(
        key=lambda item: (item["pid"], item["boot_id"], item["start_ticks"])
    )
    observation["links"].sort(key=_link_sort_key)
    return _validate_podman_observation(observation)


def collect_podman_observation(
    process_observation: object,
    limits: object = None,
    *,
    runner: object = None,
    executable_resolver: object = None,
    monotonic: Callable[[], object] | None = None,
) -> dict:
    """Collect one bounded private rootless Podman observation.

    The Linux observation is validated strictly before any Podman call and is
    never modified or embedded in the result.  Missing Podman is an explicit
    ``ABSENT``/``NOT_APPLICABLE`` observation rather than a failed query.
    """
    normalized_limits = _normalize_limits(limits)
    try:
        linux = resource_audit._validate_observation(process_observation)
    except ValueError:
        raise
    except Exception:
        raise ValueError("INVALID_OBSERVATION") from None
    clock = monotonic if monotonic is not None else time.monotonic_ns
    if not callable(clock):
        raise ValueError("INVALID_CLOCK_VALUE")
    started_ns = _read_monotonic_ns(clock)
    try:
        executable = _resolve_executable(executable_resolver)
    except ValueError:
        raise
    if executable is None:
        collector = _Collector(
            linux, normalized_limits, runner, None, clock, started_ns
        )
        return collector.collect()
    selected_runner = runner
    if selected_runner is None:
        selected_runner = SubprocessPodmanRunner(
            executable=executable,
            clock=_make_clock_seconds(clock),
            max_output_bytes=normalized_limits.max_command_bytes,
        )
    collector = _Collector(
        linux,
        normalized_limits,
        selected_runner,
        executable,
        clock,
        started_ns,
    )
    return collector.collect()


def _observation_maps(
    observation: dict,
) -> tuple[dict[str, dict], dict[str, dict], dict[str, dict]]:
    containers: dict[str, dict] = {}
    for record in observation["containers"]:
        entry = copy.deepcopy(record)
        entry["kind"] = "container"
        containers["container:" + record["id"]] = entry
    networks: dict[str, dict] = {}
    for record in observation["networks"]:
        entry = copy.deepcopy(record)
        entry["kind"] = "network"
        networks["network:" + record["id"]] = entry
    volumes: dict[str, dict] = {}
    for record in observation["volumes"]:
        entry = copy.deepcopy(record)
        entry["kind"] = "volume"
        volumes["volume:" + record["digest"]] = entry
    return containers, networks, volumes


def _container_link_identities(observation: dict) -> dict[str, dict[str, dict]]:
    result: dict[str, dict[str, dict]] = {}
    for link in observation["links"]:
        if (
            link["relation"] not in ("PID", "CONMON_PID")
            or link["status"] != "LINKED"
            or link["container_id"] is None
            or type(link["target"]) is not dict
        ):
            continue
        result.setdefault(link["container_id"], {})[link["relation"]] = (
            copy.deepcopy(link["target"])
        )
    return result


def _kind_complete(observation: dict, kind: str) -> bool:
    if observation["coverage"] != "COMPLETE" or observation["runtime"] != "AVAILABLE":
        return False
    if kind == "container":
        return (
            observation["phases"]["containers"]["status"] == "OK"
            and observation["phases"]["container_inspect"]["status"] == "OK"
            and all(
                record["relationships_complete"]
                for record in observation["containers"]
            )
        )
    if kind == "network":
        return observation["phases"]["networks"]["status"] == "OK"
    return False


def _kind_list_complete(observation: dict, kind: str) -> bool:
    if observation["coverage"] != "COMPLETE" or observation["runtime"] != "AVAILABLE":
        return False
    if kind == "container":
        return observation["phases"]["containers"]["status"] == "OK"
    if kind == "network":
        return observation["phases"]["networks"]["status"] == "OK"
    return False


def compare_podman_observations(before: object, after: object) -> dict:
    """Compare two validated private Podman observations without side effects."""
    before_obs = _validate_podman_observation(before)
    after_obs = _validate_podman_observation(after)
    if (
        before_obs["ended_monotonic_ns"] > after_obs["started_monotonic_ns"]
    ):
        raise ValueError("INVALID_OBSERVATION")

    before_containers, before_networks, before_volumes = _observation_maps(before_obs)
    after_containers, after_networks, after_volumes = _observation_maps(after_obs)
    before_container_links = _container_link_identities(before_obs)
    after_container_links = _container_link_identities(after_obs)
    after_network_names = {
        record["name_digest"]: record["id"]
        for record in after_obs["networks"]
    }
    after_process_keys: dict[str, list[str]] = {}
    for container_id, relations in after_container_links.items():
        for identity in relations.values():
            after_process_keys.setdefault(_identity_key(identity), []).append(
                "container:" + container_id
            )

    context_matches = (
        before_obs["runtime_context_digest"]
        == after_obs["runtime_context_digest"]
    )
    boot_matches = (
        before_obs["linux_boot_id"] is not None
        and before_obs["linux_boot_id"] == after_obs["linux_boot_id"]
    )
    linux_complete = (
        before_obs["linux_coverage"] == "COMPLETE"
        and after_obs["linux_coverage"] == "COMPLETE"
    )

    pre_existing: dict[str, dict] = {}
    surviving: dict[str, dict] = {}
    newly_observed: dict[str, dict] = {}
    confirmed_removed: dict[str, dict] = {}
    uncertain: dict[str, dict] = {}

    for key in sorted(before_containers):
        before_record = before_containers[key]
        pre_existing[key] = copy.deepcopy(before_record)
        identifier = before_record["id"]
        if key in after_containers:
            after_record = after_containers[key]
            surviving[key] = copy.deepcopy(after_record)
            reasons: list[str] = []
            before_relations = before_container_links.get(identifier, {})
            after_relations = after_container_links.get(identifier, {})
            for relation in sorted(set(before_relations) | set(after_relations)):
                old = before_relations.get(relation)
                new = after_relations.get(relation)
                if old is None or new is None:
                    continue
                if old == new:
                    continue
                if old["pid"] == new["pid"]:
                    reasons.append("PID_REUSED")
                else:
                    reasons.append("PROCESS_IDENTITY_CHANGED")
            if reasons:
                uncertain[key] = {
                    "before": copy.deepcopy(before_record),
                    "after": copy.deepcopy(after_record),
                    "reason_codes": sorted(set(reasons)),
                }
            continue
        reasons = []
        if not _kind_complete(before_obs, "container"):
            reasons.append("BASELINE_INCOMPLETE")
        if not _kind_list_complete(after_obs, "container"):
            reasons.append("FINAL_INCOMPLETE")
        if not context_matches:
            reasons.append("RUNTIME_CONTEXT_CHANGED")
        if not boot_matches:
            reasons.append("BOOT_ID_CHANGED")
        if not linux_complete:
            reasons.append("LINUX_COVERAGE_INCOMPLETE")
        old_relations = before_container_links.get(identifier, {})
        old_keys = {
            _identity_key(identity) for identity in old_relations.values()
        }
        replaced = False
        for candidate_key in old_keys:
            for other_key in after_process_keys.get(candidate_key, ()):
                if other_key != key:
                    replaced = True
                    break
            if replaced:
                break
        if before_record["pid"] is not None:
            after_same_pid = [
                other for other_key, other in after_containers.items()
                if other_key != key and other["pid"] == before_record["pid"]
            ]
            if after_same_pid:
                reasons.append("PID_REUSED")
        if replaced:
            reasons.append("ID_REPLACED")
        if reasons:
            uncertain[key] = {
                "before": copy.deepcopy(before_record),
                "after": None,
                "reason_codes": sorted(set(reasons)),
            }
        else:
            confirmed_removed[key] = copy.deepcopy(before_record)

    for key in sorted(before_networks):
        before_record = before_networks[key]
        pre_existing[key] = copy.deepcopy(before_record)
        identifier = before_record["id"]
        if key in after_networks:
            after_record = after_networks[key]
            surviving[key] = copy.deepcopy(after_record)
            if after_record["name_digest"] != before_record["name_digest"]:
                uncertain[key] = {
                    "before": copy.deepcopy(before_record),
                    "after": copy.deepcopy(after_record),
                    "reason_codes": ["NETWORK_NAME_CHANGED"],
                }
            continue
        reasons = []
        if not _kind_complete(before_obs, "network"):
            reasons.append("BASELINE_INCOMPLETE")
        if not _kind_list_complete(after_obs, "network"):
            reasons.append("FINAL_INCOMPLETE")
        if not context_matches:
            reasons.append("RUNTIME_CONTEXT_CHANGED")
        if not boot_matches:
            reasons.append("BOOT_ID_CHANGED")
        if not linux_complete:
            reasons.append("LINUX_COVERAGE_INCOMPLETE")
        replacement_id = after_network_names.get(before_record["name_digest"])
        if replacement_id is not None and replacement_id != identifier:
            reasons.append("ID_REPLACED")
        if reasons:
            uncertain[key] = {
                "before": copy.deepcopy(before_record),
                "after": None,
                "reason_codes": sorted(set(reasons)),
            }
        else:
            confirmed_removed[key] = copy.deepcopy(before_record)

    for key in sorted(before_volumes):
        before_record = before_volumes[key]
        pre_existing[key] = copy.deepcopy(before_record)
        if key in after_volumes:
            after_record = after_volumes[key]
            uncertain[key] = {
                "before": copy.deepcopy(before_record),
                "after": copy.deepcopy(after_record),
                "reason_codes": ["WEAK_VOLUME_IDENTITY"],
            }
        else:
            reasons = ["WEAK_VOLUME_IDENTITY"]
            if not context_matches:
                reasons.append("RUNTIME_CONTEXT_CHANGED")
            if not boot_matches:
                reasons.append("BOOT_ID_CHANGED")
            if not linux_complete:
                reasons.append("LINUX_COVERAGE_INCOMPLETE")
            uncertain[key] = {
                "before": copy.deepcopy(before_record),
                "after": None,
                "reason_codes": sorted(set(reasons)),
            }

    for kind, before_map, after_map in (
        ("container", before_containers, after_containers),
        ("network", before_networks, after_networks),
        ("volume", before_volumes, after_volumes),
    ):
        for key in sorted(after_map):
            if key in before_map:
                continue
            after_record = after_map[key]
            newly_observed[key] = copy.deepcopy(after_record)
            reasons = []
            if not _kind_list_complete(before_obs, kind):
                reasons.append("BASELINE_INCOMPLETE")
            if kind == "volume":
                reasons.append("WEAK_VOLUME_IDENTITY")
            if kind == "container":
                before_keys = set(before_containers)
                after_relations = after_container_links.get(
                    after_record["id"], {}
                )
                replaced_from = False
                for identity in after_relations.values():
                    candidate = _identity_key(identity)
                    for old_id, relations in before_container_links.items():
                        if any(
                            _identity_key(item) == candidate
                            for item in relations.values()
                        ) and ("container:" + old_id) in before_keys:
                            replaced_from = True
                            break
                    if replaced_from:
                        break
                if replaced_from:
                    reasons.append("ID_REPLACED")
            if reasons:
                uncertain[key] = {
                    "before": None,
                    "after": copy.deepcopy(after_record),
                    "reason_codes": sorted(set(reasons)),
                }

    before_not_applicable = (
        before_obs["runtime"] == "ABSENT"
        or before_obs["coverage"] == "NOT_APPLICABLE"
    )
    after_not_applicable = (
        after_obs["runtime"] == "ABSENT"
        or after_obs["coverage"] == "NOT_APPLICABLE"
    )
    if before_not_applicable and after_not_applicable:
        overall_coverage = "NOT_APPLICABLE"
    elif before_not_applicable or after_not_applicable:
        overall_coverage = "PARTIAL"
    elif (
        before_obs["coverage"] == "UNAVAILABLE"
        or after_obs["coverage"] == "UNAVAILABLE"
    ):
        overall_coverage = "UNAVAILABLE"
    elif (
        before_obs["coverage"] == "COMPLETE"
        and after_obs["coverage"] == "COMPLETE"
        and context_matches
        and boot_matches
        and linux_complete
        and not uncertain
    ):
        overall_coverage = "COMPLETE"
    else:
        overall_coverage = "PARTIAL"

    result = {
        "version": SCHEMA_VERSION,
        "visibility": VISIBILITY,
        "coverage": overall_coverage,
        "pre_existing": {
            key: pre_existing[key] for key in sorted(pre_existing)
        },
        "surviving": {
            key: surviving[key] for key in sorted(surviving)
        },
        "newly_observed": {
            key: newly_observed[key] for key in sorted(newly_observed)
        },
        "confirmed_removed": {
            key: confirmed_removed[key] for key in sorted(confirmed_removed)
        },
        "uncertain": {
            key: uncertain[key] for key in sorted(uncertain)
        },
    }
    return result
