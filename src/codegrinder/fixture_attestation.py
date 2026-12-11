"""Versioned symbolic-topology and per-instance binding attestations.

FIXTURE-03 defines the fixed non-secret objects that a future trusted compiler
and allocator must return and that the manager validates before any provider
callback. No production compiler or runtime allocator is registered here.
"""
from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Protocol, runtime_checkable

from .fixture_spec import FixtureSpec
from .fixture_source import TrustedSourceSelection

TOPOLOGY_VERSION = 1
BINDING_VERSION = 1
_SHA256 = re.compile(r"[0-9a-f]{64}")
_ENV = re.compile(r"[A-Z_][A-Z0-9_]*")
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_IMAGE = re.compile(r"[^\s@]+@sha256:[0-9a-f]{64}")
_SLOTS = frozenset({"access-key", "random-secret"})


class AttestationError(ValueError):
    """Effective topology or binding evidence is invalid."""

    def __init__(self, detail: str):
        self.code = "FIXTURE_ADMISSION_FAILED"
        self.detail = detail
        super().__init__(f"{self.code}: {detail}")


@dataclass(frozen=True)
class TopologyRequest:
    selection: TrustedSourceSelection
    source_pin: Mapping[str, object]
    snapshot: Mapping[str, object]
    spec: FixtureSpec
    operation_id: str
    fixture_id: str
    instance_id: str
    purpose: str


@dataclass(frozen=True)
class BindingRequest:
    topology: Mapping[str, object]
    topology_digest: str
    source_pin: Mapping[str, object]
    spec: FixtureSpec
    operation_id: str
    fixture_id: str
    instance_id: str
    purpose: str


@runtime_checkable
class TopologyAttestor(Protocol):
    """Trusted compiler/attestor boundary; never supplied by a provider."""

    def attest(self, request: TopologyRequest) -> Mapping[str, object]: ...


@runtime_checkable
class BindingAllocator(Protocol):
    """Trusted runtime-binding allocator boundary; never supplied by a provider."""

    def allocate(self, request: BindingRequest) -> Mapping[str, object]: ...


def _fail(detail: str) -> AttestationError:
    return AttestationError(detail)


def _plain(value: object) -> object:
    if isinstance(value, Mapping):
        result = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise _fail("attestation contains a non-string key")
            result[key] = _plain(item)
        return result
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    if isinstance(value, bool) or value is None or isinstance(value, (str, int)):
        return value
    raise _fail("attestation contains a non-primitive value")


def canonical_bytes(value: object) -> bytes:
    plain = _plain(value)
    try:
        return json.dumps(
            plain, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        ).encode("utf-8")
    except (TypeError, ValueError, RecursionError):
        raise _fail("attestation is not canonical JSON") from None


def canonical_digest(value: object) -> str:
    return hashlib.sha256(canonical_bytes(value)).hexdigest()


def _exact(value: object, keys: set[str], label: str) -> dict:
    if not isinstance(value, dict) or set(value) != keys:
        raise _fail(label + " has an invalid field set")
    return value


def _text(value: object, label: str, pattern: re.Pattern[str] | None = None) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise _fail(label + " is invalid")
    if pattern is not None and not pattern.fullmatch(value):
        raise _fail(label + " is invalid")
    try:
        value.encode("utf-8", "strict")
    except UnicodeEncodeError:
        raise _fail(label + " is invalid") from None
    return value


def _int(value: object, label: str, low: int, high: int) -> int:
    if type(value) is not int or not low <= value <= high:
        raise _fail(label + " is invalid")
    return value


def _sorted_unique_names(entries: list[dict], label: str) -> list[dict]:
    names = [str(entry["name"]) for entry in entries]
    if names != sorted(names) or len(set(names)) != len(names):
        raise _fail(label + " must be sorted with unique names")
    return entries


def _expected_slots(spec: FixtureSpec) -> list[dict]:
    generated = spec.settings.get("generated_env", {})
    if not isinstance(generated, Mapping):
        raise _fail("fixture generated slots are invalid")
    return [
        {"name": name, "slot": generated[name]}
        for name in sorted(generated)
    ]


def validate_topology(value: object, *, spec: FixtureSpec, source_sha256: str) -> dict:
    """Return a validated canonical topology object or raise a fixed error."""
    topology = _exact(_plain(value), {
        "version", "source_content_sha256", "service", "image", "ports", "volume",
        "network", "environment", "secret_slots", "healthcheck",
        "no_new_privileges", "restart_disabled",
    }, "symbolic topology")
    if _int(topology["version"], "topology version", 1, 1) != TOPOLOGY_VERSION:
        raise _fail("unsupported topology version")
    if topology["source_content_sha256"] != source_sha256 or not _SHA256.fullmatch(source_sha256):
        raise _fail("symbolic topology source digest does not match the trusted blob")
    service = _text(topology["service"], "selected service", re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*"))
    if service != spec.settings.get("service"):
        raise _fail("selected service does not match the fixture declaration")
    _text(topology["image"], "digest-pinned image", _IMAGE)
    ports = topology["ports"]
    if not isinstance(ports, list) or not ports:
        raise _fail("topology ports are invalid")
    checked_ports: list[dict[str, object]] = []
    for entry in ports:
        entry = _exact(entry, {"variable", "container_port", "host_ip", "protocol"}, "topology port")
        variable = _text(entry["variable"], "port variable", _ENV)
        container_port = _int(entry["container_port"], "container port", 1, 65535)
        if entry["host_ip"] != "127.0.0.1" or entry["protocol"] != "tcp":
            raise _fail("topology ports must be loopback TCP")
        checked_ports.append({
            "variable": variable, "container_port": container_port,
            "host_ip": "127.0.0.1", "protocol": "tcp",
        })
    variables = [str(entry["variable"]) for entry in checked_ports]
    if variables != sorted(variables) or len(set(variables)) != len(variables):
        raise _fail("topology ports must be sorted with unique variables")
    declared_ports = spec.settings.get("ports")
    if not isinstance(declared_ports, Mapping):
        raise _fail("fixture declared ports are invalid")
    if set(variables) != set(declared_ports) or any(
        entry["container_port"] != declared_ports[str(entry["variable"])]
        for entry in checked_ports
    ):
        raise _fail("topology ports do not match the declared variables and targets")
    volume = _exact(topology["volume"], {"source", "target"}, "topology volume")
    _text(volume["source"], "volume source", _NAME)
    volume_target = _text(volume["target"], "volume target")
    if not PurePosixPath(volume_target).is_absolute():
        raise _fail("volume target is not absolute")
    _text(topology["network"], "network name", _NAME)
    environment = topology["environment"]
    if not isinstance(environment, list):
        raise _fail("topology environment is invalid")
    checked_env = []
    for entry in environment:
        entry = _exact(entry, {"name", "value"}, "topology environment entry")
        checked_env.append({
            "name": _text(entry["name"], "environment name", _ENV),
            "value": _text(entry["value"], "environment value"),
        })
    _sorted_unique_names(checked_env, "topology environment")
    secret_slots = topology["secret_slots"]
    if not isinstance(secret_slots, list):
        raise _fail("topology secret slots are invalid")
    checked_slots = []
    for entry in secret_slots:
        entry = _exact(entry, {"name", "slot"}, "topology secret slot")
        slot = _text(entry["slot"], "secret slot")
        if slot not in _SLOTS:
            raise _fail("topology secret slot type is invalid")
        checked_slots.append({"name": _text(entry["name"], "secret slot name", _ENV), "slot": slot})
    _sorted_unique_names(checked_slots, "topology secret slots")
    if checked_slots != _expected_slots(spec):
        raise _fail("topology secret slots do not match the fixture declaration")
    if {entry["name"] for entry in checked_env} & {entry["name"] for entry in checked_slots}:
        raise _fail("non-secret and generated environment names collide")
    health = _exact(
        topology["healthcheck"],
        {"argv", "interval_seconds", "timeout_seconds", "retries", "start_period_seconds"},
        "healthcheck",
    )
    argv = health["argv"]
    if not isinstance(argv, list) or not argv:
        raise _fail("healthcheck argv is invalid")
    checked_argv = [_text(item, "healthcheck argument") for item in argv]
    checked_health = {
        "argv": checked_argv,
        "interval_seconds": _int(health["interval_seconds"], "health interval", 1, 3600),
        "timeout_seconds": _int(health["timeout_seconds"], "health timeout", 1, 300),
        "retries": _int(health["retries"], "health retries", 1, 100),
        "start_period_seconds": _int(health["start_period_seconds"], "health start period", 0, 3600),
    }
    if topology["no_new_privileges"] is not True or topology["restart_disabled"] is not True:
        raise _fail("topology security or restart policy is invalid")
    return {
        "version": TOPOLOGY_VERSION,
        "source_content_sha256": source_sha256,
        "service": service,
        "image": topology["image"],
        "ports": checked_ports,
        "volume": {"source": str(volume["source"]), "target": volume_target},
        "network": topology["network"],
        "environment": checked_env,
        "secret_slots": checked_slots,
        "healthcheck": checked_health,
        "no_new_privileges": True,
        "restart_disabled": True,
    }


def validate_binding(
    value: object,
    *,
    topology: Mapping[str, object],
    topology_digest: str,
    operation_id: str,
    fixture_id: str,
    instance_id: str,
) -> dict:
    """Validate the exact per-instance effective non-secret binding."""
    binding = _exact(_plain(value), {
        "version", "operation_id", "fixture_id", "instance_id", "topology_digest", "ports",
        "container_name", "network_name", "volume_name", "secret_slots",
    }, "instance binding")
    if _int(binding["version"], "binding version", 1, 1) != BINDING_VERSION:
        raise _fail("unsupported binding version")
    for key, expected_value in (
        ("operation_id", operation_id), ("fixture_id", fixture_id), ("instance_id", instance_id)
    ):
        if binding[key] != expected_value:
            raise _fail("binding identity does not match the allocated instance")
    if binding["topology_digest"] != topology_digest or not _SHA256.fullmatch(topology_digest):
        raise _fail("binding topology digest does not match")
    ports = binding["ports"]
    if not isinstance(ports, list) or not ports:
        raise _fail("binding ports are invalid")
    checked_ports: list[dict[str, object]] = []
    for entry in ports:
        entry = _exact(
            entry, {"variable", "host_port", "container_port", "host_ip", "protocol"},
            "binding port",
        )
        if entry["host_ip"] != "127.0.0.1" or entry["protocol"] != "tcp":
            raise _fail("binding ports must be loopback TCP")
        checked_ports.append({
            "variable": _text(entry["variable"], "port variable", _ENV),
            "host_port": _int(entry["host_port"], "host port", 1, 65535),
            "container_port": _int(entry["container_port"], "container port", 1, 65535),
            "host_ip": "127.0.0.1",
            "protocol": "tcp",
        })
    variables = [str(entry["variable"]) for entry in checked_ports]
    if variables != sorted(variables) or len(set(variables)) != len(variables):
        raise _fail("binding ports must be sorted with unique variables")
    declared = topology.get("ports")
    if not isinstance(declared, list):
        raise _fail("binding topology ports are invalid")
    expected: dict[str, int] = {}
    for entry in declared:
        if not isinstance(entry, dict) or not isinstance(entry.get("variable"), str):
            continue
        target = entry.get("container_port")
        if type(target) is int:
            expected[str(entry["variable"])] = target
    if set(variables) != set(expected) or any(
        entry["container_port"] != expected[str(entry["variable"])] for entry in checked_ports
    ):
        raise _fail("binding ports do not match the symbolic topology")
    host_ports = [entry["host_port"] for entry in checked_ports]
    if len(set(host_ports)) != len(host_ports):
        raise _fail("binding host ports are not unique")
    names = []
    for key in ("container_name", "network_name", "volume_name"):
        names.append(_text(binding[key], key, _NAME))
    if len(set(names)) != len(names):
        raise _fail("binding resource names are not unique")
    network = topology.get("network")
    if not isinstance(network, str) or names[1] != network:
        raise _fail("binding network name does not match the symbolic topology")
    volume = topology.get("volume")
    if not isinstance(volume, Mapping) or names[2] != volume.get("source"):
        raise _fail("binding volume name does not match the symbolic topology")
    slots = binding["secret_slots"]
    if slots != topology.get("secret_slots"):
        raise _fail("binding secret slots do not match the symbolic topology")
    return {
        "version": BINDING_VERSION,
        "operation_id": operation_id,
        "fixture_id": fixture_id,
        "instance_id": instance_id,
        "topology_digest": topology_digest,
        "ports": checked_ports,
        "container_name": names[0],
        "network_name": names[1],
        "volume_name": names[2],
        "secret_slots": _plain(slots),
    }


def validate_topology_record(value: object, *, spec: FixtureSpec) -> dict:
    if not isinstance(value, dict) or not isinstance(value.get("source_content_sha256"), str):
        raise _fail("symbolic topology record is malformed")
    return validate_topology(value, spec=spec, source_sha256=value["source_content_sha256"])


def validate_binding_record(
    value: object,
    *,
    topology: Mapping[str, object],
    topology_digest: str,
    operation_id: str,
    fixture_id: str,
    instance_id: str,
) -> dict:
    return validate_binding(
        value, topology=topology, topology_digest=topology_digest,
        operation_id=operation_id, fixture_id=fixture_id, instance_id=instance_id,
    )
