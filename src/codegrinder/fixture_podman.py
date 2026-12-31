"""Rootless owned Podman provider for the restricted RustFS topology.

The provider accepts only manager-validated v2 intent. It never executes
``podman-compose``, never interprets a mutable Compose file and never infers
ownership from a name or label. Credentials live in one private env file;
resource identity lives in a separate secret-free receipt that is made
durable after every created resource. Missing or ambiguous evidence is a
fail-closed ``UNKNOWN``, never permission to delete.
"""
from __future__ import annotations

import json
import os
import platform
import re
import secrets
import selectors
import signal
import stat
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType

from .fixture_attestation import (
    AttestationError,
    TopologyRequest,
    canonical_digest,
    validate_binding,
)
from .fixture_compose import (
    RestrictedComposeCompiler,
    _validate_declaration,
)
from .fixture_lifecycle import FixtureLifecycleError
from .fixture_probes import (
    FixtureProbeError,
    parse_endpoint,
    probe_health,
    probe_s3_head_absent,
    probe_s3_list,
)
from .fixture_provider import (
    FixtureConnection,
    FixtureContext,
    FixtureHandle,
    FixtureOwnership,
    FixtureSpec,
    FixtureStatus,
)
from .fixture_source import TrustedSourceSelection

_PROVIDER = "podman-compose"
_SUPPORTED_PODMAN_VERSION = b"podman version 4.9.3"
_PURPOSE = "WORKFLOW"
_PURPOSES = frozenset({_PURPOSE, "STANDALONE_CHECK", "STANDALONE_START"})
_NAMESPACE_PREFIX = "cg-"
_INSTANCE = re.compile(r"[0-9a-f]{32}")
_SHA256 = re.compile(r"sha256:[0-9a-f]{64}")
_IMAGE_ID = re.compile(r"[0-9a-f]{64}")
_ACCESS_KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_SAFE_ENV = re.compile(r"[A-Z_][A-Z0-9_]*")
_REFERENCE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_.]*)\}")
_HEX_ID = re.compile(r"[0-9a-f]{16,64}")

_ENV_FILE = "fixture-env"
_RECEIPT_FILE = "fixture-receipt.json"
_RECEIPT_VERSION_V1 = 1
_RECEIPT_VERSION_V2 = 2
_RECEIPT_VERSION_V3 = 3
_RECEIPT_VERSION = _RECEIPT_VERSION_V2
_MAX_RECEIPT_BYTES = 65536
_MAX_CREDENTIAL_BYTES = 4096
_MAX_COMMAND_OUTPUT = 1 << 20
_MAX_COMMAND_SECONDS = 300.0
_MAX_STOP_SECONDS = 30

_KINDS = ("container", "network", "volume")
_CREATION_ORDER = ("volume", "network", "container")
_TOKEN = re.compile(r"[0-9a-f]{32}")
_LABEL_PREFIX = "codegrinder.fixture."
_LABEL_KEYS = (
    "codegrinder.fixture.operation",
    "codegrinder.fixture.fixture",
    "codegrinder.fixture.instance",
    "codegrinder.fixture.topology",
    "codegrinder.fixture.binding",
    "codegrinder.fixture.kind",
)
_TOKEN_LABEL = "codegrinder.fixture.token"
_PURPOSE_LABEL = "codegrinder.fixture.purpose"
_OWNERSHIP_LABEL = "codegrinder.fixture.ownership"
_PLACEHOLDER_ACCESS = "quervant-test-access"
_PLACEHOLDER_SECRET = "quervant-test-secret"
_CREDENTIAL_NAMES = ("RUSTFS_ACCESS_KEY", "RUSTFS_SECRET_KEY")

# Values are always passed as one argv element; shell evaluation is never used.
_PODMAN_ENV_ALLOWLIST = frozenset({
    "PATH", "HOME", "XDG_RUNTIME_DIR", "XDG_DATA_HOME", "XDG_CONFIG_HOME",
    "XDG_CACHE_HOME", "DBUS_SESSION_BUS_ADDRESS", "TMPDIR", "TMP", "TEMP",
    "USER", "LOGNAME", "LANG", "LC_ALL",
})


class _PodmanError(RuntimeError):
    """A command could not be executed or its output exceeded its bound."""


class _PodmanTimeout(_PodmanError):
    """A command exceeded the shared absolute deadline."""


class _PodmanOutputLimit(_PodmanError):
    """A command completed but its output exceeded the configured bound."""


class _PodmanPermissionDenied(_PodmanError):
    """The operating system denied permission to launch the command."""


class _EvidenceError(RuntimeError):
    """Private receipt or credential evidence is missing, malformed or unsafe."""


class _VerificationError(RuntimeError):
    """Effective runtime state disagrees with the pinned topology."""


def _fail(code: str) -> FixtureLifecycleError:
    return FixtureLifecycleError(code)


# ---------------------------------------------------------------------------
# Structured command execution
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PodmanResult:
    """Bounded command outcome; stdout/stderr never enter diagnostics."""

    returncode: int
    stdout: bytes = field(repr=False, default=b"")
    stderr: bytes = field(repr=False, default=b"")


class SubprocessPodmanRunner:
    """Run Podman with structured argv, a minimal environment and a deadline."""

    _READ_CHUNK = 64 * 1024

    def __init__(
        self,
        *,
        executable: str = "podman",
        clock: Callable[[], float] = time.monotonic,
        max_output_bytes: int = _MAX_COMMAND_OUTPUT,
        max_total_output_bytes: int | None = None,
    ):
        self._executable = executable
        self._clock = clock
        self._max_output = max_output_bytes
        self._max_total_output = max_total_output_bytes

    def run(self, argv: Sequence[str], *, deadline: float) -> PodmanResult:
        if not argv or any(type(item) is not str or not item for item in argv):
            raise _PodmanError("invalid command vector")
        max_total = self._max_total_output
        if max_total is not None and (
            type(max_total) is not int or max_total <= 0
        ):
            raise _PodmanError("invalid total output bound")
        try:
            started = float(self._clock())
            deadline_value = float(deadline)
        except (TypeError, ValueError):
            raise _PodmanError("invalid deadline") from None
        remaining = deadline_value - started
        if not remaining > 0:
            raise _PodmanTimeout("deadline exceeded")
        remaining = min(remaining, _MAX_COMMAND_SECONDS)
        injected_deadline = started + remaining
        real_deadline = time.monotonic() + remaining
        environment = {
            name: os.environ[name]
            for name in _PODMAN_ENV_ALLOWLIST
            if name in os.environ
        }
        try:
            process = subprocess.Popen(
                [self._executable, *argv],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=environment,
                cwd="/",
                close_fds=True,
                start_new_session=True,
            )
        except PermissionError:
            raise _PodmanPermissionDenied(
                "command permission was denied"
            ) from None
        except (OSError, ValueError):
            raise _PodmanError("command could not be started") from None
        selector = None
        try:
            stdout = process.stdout
            stderr = process.stderr
            if stdout is None or stderr is None:
                raise _PodmanError("command output could not be read")
            stdout_fd = stdout.fileno()
            stderr_fd = stderr.fileno()
            states = {
                stdout_fd: bytearray(),
                stderr_fd: bytearray(),
            }
            selector = selectors.DefaultSelector()
            try:
                for fd in states:
                    os.set_blocking(fd, False)
                    selector.register(fd, selectors.EVENT_READ)
            except (OSError, ValueError):
                raise _PodmanError("command output could not be read") from None
            open_streams = len(states)
            while open_streams:
                remaining = self._deadline_remaining(
                    injected_deadline, real_deadline
                )
                if remaining <= 0:
                    raise _PodmanTimeout("command exceeded its deadline")
                try:
                    events = selector.select(timeout=remaining)
                except OSError:
                    raise _PodmanError("command output could not be read") from None
                for key, _ in events:
                    buffer = states[key.fd]
                    other = states[stderr_fd if key.fd == stdout_fd else stdout_fd]
                    stream_allowance = self._max_output - len(buffer) + 1
                    request = max(1, min(self._READ_CHUNK, stream_allowance))
                    if max_total is not None:
                        combined = len(buffer) + len(other)
                        combined_allowance = max_total - combined + 1
                        request = max(1, min(request, combined_allowance))
                    try:
                        chunk = os.read(key.fd, request)
                    except BlockingIOError:
                        continue
                    except OSError:
                        raise _PodmanError(
                            "command output could not be read"
                        ) from None
                    if not chunk:
                        try:
                            selector.unregister(key.fd)
                        except (KeyError, ValueError):
                            pass
                        open_streams -= 1
                        continue
                    if len(buffer) + len(chunk) > self._max_output:
                        raise _PodmanOutputLimit(
                            "command output exceeded its bound"
                        )
                    if (
                        max_total is not None
                        and len(buffer) + len(chunk) + len(other) > max_total
                    ):
                        raise _PodmanOutputLimit(
                            "command output exceeded its bound"
                        )
                    buffer.extend(chunk)
            remaining = self._deadline_remaining(injected_deadline, real_deadline)
            if remaining <= 0:
                raise _PodmanTimeout("command exceeded its deadline")
            try:
                returncode = process.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                raise _PodmanTimeout("command exceeded its deadline") from None
            return PodmanResult(
                returncode,
                bytes(states[stdout_fd]),
                bytes(states[stderr_fd]),
            )
        except BaseException:
            self._kill_and_reap(process)
            raise
        finally:
            if selector is not None:
                try:
                    selector.close()
                except OSError:
                    pass
            self._close_pipes(process)

    def _deadline_remaining(
        self, injected_deadline: float, real_deadline: float
    ) -> float:
        try:
            now = float(self._clock())
        except (TypeError, ValueError):
            raise _PodmanError("invalid deadline") from None
        remaining = min(injected_deadline - now, real_deadline - time.monotonic())
        if not remaining > 0:
            return 0.0
        return remaining

    @staticmethod
    def _kill_and_reap(process: subprocess.Popen[bytes]) -> None:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except OSError:
            try:
                process.kill()
            except OSError:
                pass
        try:
            process.wait(timeout=5)
        except BaseException:
            pass

    @staticmethod
    def _close_pipes(process: subprocess.Popen[bytes]) -> None:
        for stream in (process.stdout, process.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass


# ---------------------------------------------------------------------------
# Private resolved values
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Credentials:
    access_key: str = field(repr=False)
    secret_key: str = field(repr=False)

    def values(self) -> dict[str, str]:
        return {
            "RUSTFS_ACCESS_KEY": self.access_key,
            "RUSTFS_SECRET_KEY": self.secret_key,
        }


@dataclass(frozen=True)
class _Reference:
    """Secret-free description of one declared readiness/export value."""

    kind: str
    value: str = ""
    name: str = ""


@dataclass(frozen=True)
class _ImageIdentity:
    reference: str
    digest: str
    image_id: str


@dataclass(frozen=True)
class _Resource:
    kind: str
    name: str
    id: str
    token: str = ""


@dataclass(frozen=True)
class _Pending:
    """Durable intent written before one exact Podman creation effect."""

    kind: str
    name: str
    token: str


@dataclass(frozen=True)
class _ReadinessPlan:
    kind: str
    endpoint: _Reference
    region: _Reference
    access_key: _Reference
    secret_key: _Reference
    health_path: str | None = None


@dataclass(frozen=True)
class _ExportPlan:
    name: str
    reference: _Reference


@dataclass(frozen=True)
class _Receipt:
    operation_id: str
    fixture_id: str
    instance_id: str
    topology_digest: str
    binding_digest: str
    namespace: str
    image: _ImageIdentity
    readiness: _ReadinessPlan
    exports: tuple[_ExportPlan, ...]
    resources: tuple[_Resource, ...] = ()
    version: int = _RECEIPT_VERSION_V1
    pending: _Pending | None = None
    purpose: str = _PURPOSE
    ownership: FixtureOwnership = FixtureOwnership.ATTEMPT

    def resource(self, kind: str) -> _Resource | None:
        for entry in self.resources:
            if entry.kind == kind:
                return entry
        return None

    def with_pending(self, pending: _Pending) -> _Receipt:
        return _Receipt(
            self.operation_id, self.fixture_id, self.instance_id,
            self.topology_digest, self.binding_digest, self.namespace,
            self.image, self.readiness, self.exports, self.resources,
            self.version, pending, self.purpose, self.ownership,
        )

    def with_resource(self, resource: _Resource) -> _Receipt:
        kept = tuple(entry for entry in self.resources if entry.kind != resource.kind)
        pending = self.pending
        if pending is not None and pending.kind == resource.kind:
            pending = None
        return _Receipt(
            self.operation_id, self.fixture_id, self.instance_id,
            self.topology_digest, self.binding_digest, self.namespace,
            self.image, self.readiness, self.exports,
            kept + (resource,), self.version, pending, self.purpose, self.ownership,
        )

    def without_pending(self) -> _Receipt:
        return _Receipt(
            self.operation_id, self.fixture_id, self.instance_id,
            self.topology_digest, self.binding_digest, self.namespace,
            self.image, self.readiness, self.exports, self.resources,
            self.version, None, self.purpose, self.ownership,
        )

    def as_record(self) -> dict:
        readiness = {
            "type": self.readiness.kind,
            "endpoint": _reference_record(self.readiness.endpoint),
            "region": _reference_record(self.readiness.region),
            "access_key": _reference_record(self.readiness.access_key),
            "secret_key": _reference_record(self.readiness.secret_key),
        }
        if self.readiness.health_path is not None:
            readiness["health_path"] = self.readiness.health_path
        base: dict[str, object] = {
            "operation_id": self.operation_id,
            "fixture_id": self.fixture_id,
            "instance_id": self.instance_id,
            "topology_digest": self.topology_digest,
            "binding_digest": self.binding_digest,
            "namespace": self.namespace,
            "image": {
                "reference": self.image.reference,
                "digest": self.image.digest,
                "id": self.image.image_id,
            },
            "readiness": readiness,
            "exports": [
                {"name": entry.name, "reference": _reference_record(entry.reference)}
                for entry in self.exports
            ],
        }
        if self.version == _RECEIPT_VERSION_V1:
            base["version"] = _RECEIPT_VERSION_V1
            base["resources"] = [
                {"kind": entry.kind, "name": entry.name, "id": entry.id}
                for entry in self.resources
            ]
            return base
        if self.version not in (_RECEIPT_VERSION_V2, _RECEIPT_VERSION_V3):
            raise _EvidenceError("receipt version is unsupported")
        base["version"] = self.version
        base["resources"] = [
            {
                "kind": entry.kind, "name": entry.name, "id": entry.id,
                "token": entry.token,
            }
            for entry in self.resources
        ]
        base["pending"] = None if self.pending is None else {
            "kind": self.pending.kind,
            "name": self.pending.name,
            "token": self.pending.token,
        }
        if self.version == _RECEIPT_VERSION_V3:
            base["purpose"] = self.purpose
            base["ownership"] = self.ownership.value
        return base


def _reference_record(reference: _Reference) -> dict[str, str]:
    body = {"kind": reference.kind}
    if reference.kind == "literal":
        body["value"] = reference.value
    elif reference.kind in ("endpoint", "generated"):
        body["name"] = reference.name
    elif reference.kind != "namespace":
        raise _EvidenceError("unsupported receipt reference")
    return body


def _reference_from_record(value: object) -> _Reference:
    if not isinstance(value, dict) or not isinstance(value.get("kind"), str):
        raise _EvidenceError("receipt reference is malformed")
    kind = value["kind"]
    if kind == "literal":
        if set(value) != {"kind", "value"}:
            raise _EvidenceError("receipt reference is malformed")
        text = value["value"]
        if type(text) is not str or not text or "$" in text:
            raise _EvidenceError("receipt reference is malformed")
        return _Reference("literal", value=text)
    if kind in ("endpoint", "generated"):
        if set(value) != {"kind", "name"}:
            raise _EvidenceError("receipt reference is malformed")
        name = value["name"]
        if type(name) is not str or not _SAFE_ENV.fullmatch(name):
            raise _EvidenceError("receipt reference is malformed")
        return _Reference(kind, name=name)
    if kind == "namespace":
        if set(value) != {"kind"}:
            raise _EvidenceError("receipt reference is malformed")
        return _Reference("namespace")
    raise _EvidenceError("receipt reference is malformed")


@dataclass(frozen=True)
class _Authority:
    operation_id: str
    fixture_id: str
    instance_id: str
    namespace: str
    selection: TrustedSourceSelection
    source_pin: Mapping[str, object]
    snapshot: Mapping[str, object]
    topology: Mapping[str, object]
    topology_digest: str
    binding: Mapping[str, object]
    binding_digest: str
    image_reference: str
    image_digest: str
    non_secret_environment: tuple[tuple[str, str], ...]
    health_argv: tuple[str, ...]
    health_interval: int
    health_timeout: int
    health_retries: int
    health_start_period: int
    volume_name: str
    network_name: str
    container_name: str
    volume_target: str
    ports: tuple[tuple[str, int, int], ...]
    generated_slots: tuple[tuple[str, str], ...]
    purpose: str = _PURPOSE
    ownership: FixtureOwnership = FixtureOwnership.ATTEMPT

    def labels(self, kind: str) -> dict[str, str]:
        if kind not in _KINDS:
            raise _EvidenceError("resource kind is invalid")
        labels = {
            "codegrinder.fixture.operation": self.operation_id,
            "codegrinder.fixture.fixture": self.fixture_id,
            "codegrinder.fixture.instance": self.instance_id,
            "codegrinder.fixture.topology": self.topology_digest,
            "codegrinder.fixture.binding": self.binding_digest,
            "codegrinder.fixture.kind": kind,
        }
        if self.ownership is FixtureOwnership.OPERATOR:
            if self.purpose not in ("STANDALONE_CHECK", "STANDALONE_START"):
                raise _EvidenceError("operator purpose is invalid")
            labels[_PURPOSE_LABEL] = self.purpose
            labels[_OWNERSHIP_LABEL] = self.ownership.value
        return labels


# ---------------------------------------------------------------------------
# Authority resolution
# ---------------------------------------------------------------------------


def _mapping(value: object, label: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise _EvidenceError(label + " is missing")
    return value


def _pinned_digest(image_reference: str) -> str:
    _name, separator, digest = image_reference.partition("@")
    if not separator or not _SHA256.fullmatch(digest):
        raise _EvidenceError("pinned image reference is invalid")
    return digest


def _platform_architecture() -> str:
    machine = platform.machine().lower()
    mapping = {
        "x86_64": "amd64",
        "amd64": "amd64",
        "aarch64": "arm64",
        "arm64": "arm64",
    }
    if machine not in mapping:
        raise _EvidenceError("host architecture is not qualified")
    return mapping[machine]


def _binding_authority(context: FixtureContext) -> _Authority:
    """Validate manager-pinned non-secret identity without rereading Git."""
    if not isinstance(context, FixtureContext):
        raise _EvidenceError("fixture context is invalid")
    if context.ownership is FixtureOwnership.ATTEMPT:
        if context.purpose != _PURPOSE:
            raise _fail("FIXTURE_ADMISSION_FAILED")
    elif context.ownership is FixtureOwnership.OPERATOR:
        if context.purpose not in ("STANDALONE_CHECK", "STANDALONE_START"):
            raise _fail("FIXTURE_ADMISSION_FAILED")
    else:
        raise _fail("FIXTURE_OWNERSHIP_INVALID")
    if not isinstance(context.instance_id, str) or not _INSTANCE.fullmatch(context.instance_id):
        raise _fail("FIXTURE_IDENTITY_MISMATCH")
    if not isinstance(context.selection, TrustedSourceSelection):
        raise _fail("FIXTURE_ADMISSION_FAILED")
    selection = context.selection
    try:
        topology = _thaw(_mapping(context.topology, "symbolic topology"))
        binding = _thaw(_mapping(context.binding, "instance binding"))
        if not isinstance(topology, dict) or not isinstance(binding, dict):
            raise _fail("FIXTURE_ADMISSION_FAILED")
        topology_digest = context.topology_digest
        binding_digest = context.binding_digest
        if not isinstance(topology_digest, str) or canonical_digest(topology) != topology_digest:
            raise _fail("FIXTURE_ADMISSION_FAILED")
        if not isinstance(binding_digest, str):
            raise _fail("FIXTURE_ADMISSION_FAILED")
        operation_id = binding.get("operation_id")
        if not isinstance(operation_id, str) or not operation_id:
            raise _fail("FIXTURE_ADMISSION_FAILED")
        try:
            checked_binding = validate_binding(
                binding,
                topology=topology,
                topology_digest=topology_digest,
                operation_id=operation_id,
                fixture_id=binding.get("fixture_id"),  # type: ignore[arg-type]
                instance_id=context.instance_id,
            )
        except AttestationError:
            raise _fail("FIXTURE_ADMISSION_FAILED") from None
        if canonical_digest(checked_binding) != binding_digest:
            raise _fail("FIXTURE_ADMISSION_FAILED")
        fixture_id = checked_binding["fixture_id"]
        if not isinstance(fixture_id, str) or not fixture_id:
            raise _fail("FIXTURE_IDENTITY_MISMATCH")
        return _authority_from_pins(
            context, selection, operation_id, fixture_id, topology, topology_digest,
            checked_binding, binding_digest,
        )
    except _EvidenceError:
        raise _fail("FIXTURE_ADMISSION_FAILED") from None


def _authority_from_pins(
    context: FixtureContext,
    selection: TrustedSourceSelection,
    operation_id: str,
    fixture_id: str,
    topology: Mapping[str, object],
    topology_digest: str,
    binding: Mapping[str, object],
    binding_digest: str,
) -> _Authority:
    namespace = _NAMESPACE_PREFIX + context.instance_id
    image_reference = topology.get("image")
    if not isinstance(image_reference, str):
        raise _fail("FIXTURE_ADMISSION_FAILED")
    digest = _pinned_digest(image_reference)
    volume = _mapping(topology.get("volume"), "volume")
    health = _mapping(topology.get("healthcheck"), "healthcheck")
    health_argv = health.get("argv")
    if (
        not isinstance(health_argv, list)
        or not health_argv
        or any(type(item) is not str or not item or any(c.isspace() for c in item) for item in health_argv)
    ):
        raise _fail("FIXTURE_ADMISSION_FAILED")
    environment = topology.get("environment")
    if not isinstance(environment, list):
        raise _fail("FIXTURE_ADMISSION_FAILED")
    non_secret: list[tuple[str, str]] = []
    for entry in environment:
        if not isinstance(entry, Mapping):
            raise _fail("FIXTURE_ADMISSION_FAILED")
        name, value = entry.get("name"), entry.get("value")
        if type(name) is not str or type(value) is not str:
            raise _fail("FIXTURE_ADMISSION_FAILED")
        non_secret.append((name, value))
    slots = topology.get("secret_slots")
    if not isinstance(slots, list):
        raise _fail("FIXTURE_ADMISSION_FAILED")
    generated: list[tuple[str, str]] = []
    for entry in slots:
        if not isinstance(entry, Mapping):
            raise _fail("FIXTURE_ADMISSION_FAILED")
        name, slot = entry.get("name"), entry.get("slot")
        if type(name) is not str or type(slot) is not str:
            raise _fail("FIXTURE_ADMISSION_FAILED")
        generated.append((name, slot))
    if tuple(name for name, _slot in generated) != _CREDENTIAL_NAMES:
        raise _fail("FIXTURE_ADMISSION_FAILED")
    ports: list[tuple[str, int, int]] = []
    binding_ports = binding.get("ports")
    if not isinstance(binding_ports, list):
        raise _fail("FIXTURE_ADMISSION_FAILED")
    for entry in binding_ports:
        if not isinstance(entry, Mapping):
            raise _fail("FIXTURE_ADMISSION_FAILED")
        variable = entry.get("variable")
        host_port = entry.get("host_port")
        container_port = entry.get("container_port")
        if (
            type(variable) is not str
            or type(host_port) is not int
            or type(container_port) is not int
            or entry.get("host_ip") != "127.0.0.1"
            or entry.get("protocol") != "tcp"
        ):
            raise _fail("FIXTURE_ADMISSION_FAILED")
        ports.append((variable, host_port, container_port))
    if len({port[0] for port in ports}) != len(ports):
        raise _fail("FIXTURE_ADMISSION_FAILED")
    container_name = binding.get("container_name")
    network_name = binding.get("network_name")
    volume_name = binding.get("volume_name")
    target = volume.get("target")
    if not isinstance(container_name, str) or not container_name:
        raise _fail("FIXTURE_ADMISSION_FAILED")
    if not isinstance(network_name, str) or not network_name:
        raise _fail("FIXTURE_ADMISSION_FAILED")
    if not isinstance(volume_name, str) or not volume_name:
        raise _fail("FIXTURE_ADMISSION_FAILED")
    if not isinstance(target, str) or not target:
        raise _fail("FIXTURE_ADMISSION_FAILED")
    intervals = []
    for label in ("interval_seconds", "timeout_seconds", "retries", "start_period_seconds"):
        value = health.get(label)
        if type(value) is not int or value < 0:
            raise _fail("FIXTURE_ADMISSION_FAILED")
        intervals.append(value)
    return _Authority(
        operation_id=operation_id,
        fixture_id=fixture_id,
        instance_id=context.instance_id,
        namespace=namespace,
        selection=selection,
        source_pin=_mapping(context.source_pin, "source pin"),
        snapshot=_mapping(context.snapshot, "snapshot"),
        topology=topology,
        topology_digest=topology_digest,
        binding=binding,
        binding_digest=binding_digest,
        image_reference=image_reference,
        image_digest=digest,
        non_secret_environment=tuple(sorted(non_secret)),
        health_argv=tuple(health_argv),
        health_interval=intervals[0],
        health_timeout=intervals[1],
        health_retries=intervals[2],
        health_start_period=intervals[3],
        volume_name=volume_name,
        network_name=network_name,
        container_name=container_name,
        volume_target=target,
        ports=tuple(ports),
        generated_slots=tuple(generated),
        purpose=context.purpose,
        ownership=context.ownership,
    )


def _thaw(value: object) -> object:
    """Convert manager-frozen mappings/sequences back to plain JSON structures."""
    if isinstance(value, Mapping):
        return {str(key): _thaw(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_thaw(item) for item in value]
    return value


def _attested_authority(spec: FixtureSpec, context: FixtureContext) -> _Authority:
    """Recompile the pinned source and require the exact pinned topology."""
    if not isinstance(spec, FixtureSpec) or spec.provider != _PROVIDER:
        raise _fail("FIXTURE_SPEC_INVALID")
    preliminary = _binding_authority(context)
    if preliminary.fixture_id != spec.fixture_id:
        raise _fail("FIXTURE_IDENTITY_MISMATCH")
    if not isinstance(context.source_pin, Mapping) or not isinstance(context.snapshot, Mapping):
        raise _fail("FIXTURE_ADMISSION_FAILED")
    if context.topology_digest is None:
        raise _fail("FIXTURE_ADMISSION_FAILED")
    try:
        pinned_topology = _thaw(_mapping(context.topology, "symbolic topology"))
    except _EvidenceError:
        raise _fail("FIXTURE_ADMISSION_FAILED") from None
    if not isinstance(pinned_topology, dict):
        raise _fail("FIXTURE_ADMISSION_FAILED")
    compiler = RestrictedComposeCompiler()
    try:
        attested = compiler.attest(TopologyRequest(
            selection=context.selection,  # type: ignore[arg-type]
            source_pin=context.source_pin,
            snapshot=context.snapshot,
            spec=spec,
            operation_id=preliminary.operation_id,
            fixture_id=spec.fixture_id,
            instance_id=context.instance_id,
            purpose=context.purpose,
        ))
    except AttestationError:
        raise _fail("FIXTURE_ADMISSION_FAILED") from None
    try:
        if dict(attested) != pinned_topology:
            raise _fail("FIXTURE_ADMISSION_FAILED")
        if canonical_digest(attested) != context.topology_digest:
            raise _fail("FIXTURE_ADMISSION_FAILED")
    except AttestationError:
        raise _fail("FIXTURE_ADMISSION_FAILED") from None
    return preliminary


def _has_workspace_placeholder(value: str) -> bool:
    return value in (_PLACEHOLDER_ACCESS, _PLACEHOLDER_SECRET)


# ---------------------------------------------------------------------------
# Value resolution
# ---------------------------------------------------------------------------


def _resolve_reference(
    value: object,
    *,
    authority: _Authority,
    credentials: _Credentials | None,
    label: str,
) -> tuple[_Reference, str | None]:
    if not isinstance(value, str) or not value:
        raise _fail("FIXTURE_CONFIG_INVALID")
    if value.startswith("${"):
        match = _REFERENCE.fullmatch(value)
        if match is None:
            raise _fail("FIXTURE_CONFIG_INVALID")
        reference = match.group(1)
        if reference == "namespace":
            return _Reference("namespace"), authority.namespace
        prefix, _, name = reference.partition(".")
        if prefix == "endpoint" and name:
            for variable, host_port, _container_port in authority.ports:
                if variable == name:
                    return (
                        _Reference("endpoint", name=name),
                        f"http://127.0.0.1:{host_port}",
                    )
            raise _fail("FIXTURE_CONFIG_INVALID")
        if prefix == "generated" and name:
            if name not in dict(authority.generated_slots):
                raise _fail("FIXTURE_CONFIG_INVALID")
            return (
                _Reference("generated", name=name),
                None if credentials is None else credentials.values()[name],
            )
        raise _fail("FIXTURE_CONFIG_INVALID")
    if "$" in value:
        raise _fail("FIXTURE_CONFIG_INVALID")
    if _has_workspace_placeholder(value):
        raise _fail("FIXTURE_CONFIG_INVALID")
    return _Reference("literal", value=value), value


def _declared_reference(value: object, *, label: str) -> _Reference:
    """Parse one whole-value reference without resolving an instance value."""
    if not isinstance(value, str) or not value:
        raise _EvidenceError(label + " reference is malformed")
    if value.startswith("${"):
        match = _REFERENCE.fullmatch(value)
        if match is None:
            raise _EvidenceError(label + " reference is malformed")
        reference = match.group(1)
        if reference == "namespace":
            return _Reference("namespace")
        prefix, _separator, name = reference.partition(".")
        if prefix in ("endpoint", "generated") and name:
            return _Reference(prefix, name=name)
        raise _EvidenceError(label + " reference is malformed")
    if "$" in value or _has_workspace_placeholder(value):
        raise _EvidenceError(label + " reference is malformed")
    return _Reference("literal", value=value)


def _declared_readiness_plan(readiness: object) -> _ReadinessPlan:
    if not isinstance(readiness, Mapping):
        raise _EvidenceError("readiness is malformed")
    allowed = {"type", "endpoint", "region", "access_key", "secret_key", "health_path"}
    if (
        not set(readiness) <= allowed
        or not {"type", "endpoint", "region", "access_key", "secret_key"} <= set(readiness)
        or readiness.get("type") != "s3"
    ):
        raise _EvidenceError("readiness is malformed")
    health_path = readiness.get("health_path")
    if health_path is not None and (
        type(health_path) is not str
        or not health_path.startswith("/")
        or "$" in health_path
    ):
        raise _EvidenceError("readiness path is malformed")
    return _ReadinessPlan(
        kind="s3",
        endpoint=_declared_reference(readiness["endpoint"], label="endpoint"),
        region=_declared_reference(readiness["region"], label="region"),
        access_key=_declared_reference(readiness["access_key"], label="access_key"),
        secret_key=_declared_reference(readiness["secret_key"], label="secret_key"),
        health_path=health_path,
    )


def _declared_export_plans(exports: object) -> tuple[_ExportPlan, ...]:
    if not isinstance(exports, Mapping) or not exports:
        raise _EvidenceError("exports are malformed")
    plans: list[_ExportPlan] = []
    for name, value in exports.items():
        if type(name) is not str or not _SAFE_ENV.fullmatch(name):
            raise _EvidenceError("export name is malformed")
        plans.append(_ExportPlan(name, _declared_reference(value, label=name)))
    return tuple(plans)


def _validate_owned_export_binding(
    readiness: _ReadinessPlan, exports: Sequence[_ExportPlan]
) -> None:
    """Require exactly the four readiness values plus the unique namespace."""
    if (
        readiness.endpoint != _Reference("endpoint", name="RUSTFS_PORT")
        or readiness.region.kind != "literal"
        or readiness.access_key != _Reference("generated", name="RUSTFS_ACCESS_KEY")
        or readiness.secret_key != _Reference("generated", name="RUSTFS_SECRET_KEY")
    ):
        raise _EvidenceError("readiness is not the owned RustFS binding")
    if len(exports) != 5:
        raise _EvidenceError("owned exports must contain exactly five entries")
    names = [entry.name for entry in exports]
    if len(set(names)) != len(names):
        raise _EvidenceError("owned export names are not distinct")
    expected = {
        readiness.endpoint,
        readiness.region,
        readiness.access_key,
        readiness.secret_key,
        _Reference("namespace"),
    }
    references = [entry.reference for entry in exports]
    if len(set(references)) != len(references) or set(references) != expected:
        raise _EvidenceError("owned exports do not match the readiness binding")


def _export_binding(plans: Sequence[_ExportPlan]) -> dict[str, _Reference]:
    return {entry.name: entry.reference for entry in plans}


def _pinned_owned_declaration(
    context: FixtureContext,
) -> tuple[_ReadinessPlan, tuple[_ExportPlan, ...]]:
    """Parse the independent frozen owned declaration carried by the context."""
    readiness = context.owned_readiness
    exports = context.owned_exports
    if readiness is None or exports is None:
        raise _EvidenceError("owned declaration pin is missing")
    plan = _declared_readiness_plan(readiness)
    plans = _declared_export_plans(exports)
    _validate_owned_export_binding(plan, plans)
    return plan, plans


def _require_supplied_spec_matches_pin(spec: FixtureSpec, context: FixtureContext) -> None:
    """Reject a supplied declaration that differs from the durable owned pin."""
    try:
        pinned_plan, pinned_exports = _pinned_owned_declaration(context)
    except _EvidenceError:
        raise _fail("FIXTURE_ADMISSION_FAILED") from None
    try:
        supplied_plan = _declared_readiness_plan(spec.readiness)
        supplied_exports = _declared_export_plans(spec.exports)
        _validate_owned_export_binding(supplied_plan, supplied_exports)
    except _EvidenceError:
        raise _fail("FIXTURE_CONFIG_INVALID") from None
    if (
        supplied_plan != pinned_plan
        or _export_binding(supplied_exports) != _export_binding(pinned_exports)
    ):
        raise _fail("FIXTURE_CONFIG_INVALID")


def _readiness_plan(
    spec: FixtureSpec, authority: _Authority, credentials: _Credentials | None
) -> tuple[_ReadinessPlan, dict[str, str]]:
    readiness = spec.readiness
    if not isinstance(readiness, Mapping):
        raise _fail("FIXTURE_CONFIG_INVALID")
    allowed = {"type", "endpoint", "region", "access_key", "secret_key", "health_path"}
    if not set(readiness) <= allowed or not {"type", "endpoint", "region", "access_key", "secret_key"} <= set(readiness):
        raise _fail("FIXTURE_CONFIG_INVALID")
    if readiness.get("type") != "s3":
        raise _fail("FIXTURE_CONFIG_INVALID")
    endpoint_ref, endpoint = _resolve_reference(
        readiness["endpoint"], authority=authority, credentials=credentials, label="endpoint"
    )
    if endpoint_ref.kind != "endpoint" or endpoint is None:
        raise _fail("FIXTURE_CONFIG_INVALID")
    try:
        parse_endpoint(endpoint)
    except FixtureProbeError:
        raise _fail("FIXTURE_CONFIG_INVALID") from None
    region_ref, region = _resolve_reference(
        readiness["region"], authority=authority, credentials=credentials, label="region"
    )
    access_ref, access = _resolve_reference(
        readiness["access_key"], authority=authority, credentials=credentials, label="access_key"
    )
    secret_ref, secret = _resolve_reference(
        readiness["secret_key"], authority=authority, credentials=credentials, label="secret_key"
    )
    if region is None or access is None or secret is None:
        raise _fail("FIXTURE_CONFIG_INVALID")
    health_path = readiness.get("health_path")
    if health_path is not None:
        if (
            type(health_path) is not str
            or not health_path.startswith("/")
            or health_path.startswith("//")
            or "$" in health_path
            or "?" in health_path
            or "#" in health_path
            or any(character.isspace() for character in health_path)
        ):
            raise _fail("FIXTURE_CONFIG_INVALID")
    plan = _ReadinessPlan(
        kind="s3", endpoint=endpoint_ref, region=region_ref,
        access_key=access_ref, secret_key=secret_ref, health_path=health_path,
    )
    return plan, {
        "endpoint": endpoint, "region": region,
        "access_key": access, "secret_key": secret,
    }


def _export_plans(
    spec: FixtureSpec, authority: _Authority, credentials: _Credentials | None
) -> tuple[tuple[_ExportPlan, ...], dict[str, str]]:
    if not isinstance(spec.exports, Mapping) or not spec.exports:
        raise _fail("FIXTURE_CONFIG_INVALID")
    plans: list[_ExportPlan] = []
    resolved: dict[str, str] = {}
    namespace_exports = 0
    endpoint_seen: set[str] = set()
    for name, value in spec.exports.items():
        if type(name) is not str or not _SAFE_ENV.fullmatch(name):
            raise _fail("FIXTURE_CONFIG_INVALID")
        reference, resolved_value = _resolve_reference(
            value, authority=authority, credentials=credentials, label=name
        )
        if resolved_value is None:
            raise _fail("FIXTURE_CONFIG_INVALID")
        if reference.kind == "namespace":
            namespace_exports += 1
        if reference.kind == "endpoint":
            if reference.name in endpoint_seen:
                raise _fail("FIXTURE_CONFIG_INVALID")
            endpoint_seen.add(reference.name)
        plans.append(_ExportPlan(name, reference))
        resolved[name] = resolved_value
    if namespace_exports != 1:
        raise _fail("FIXTURE_CONFIG_INVALID")
    try:
        _validate_owned_export_binding(_declared_readiness_plan(spec.readiness), plans)
    except _EvidenceError:
        raise _fail("FIXTURE_CONFIG_INVALID") from None
    return tuple(plans), resolved


# ---------------------------------------------------------------------------
# Private credential and receipt storage
# ---------------------------------------------------------------------------


def _scratch_directory(context: FixtureContext) -> Path:
    path = context.private_directory
    if not isinstance(path, Path) or not path.is_absolute():
        raise _EvidenceError("private directory is invalid")
    if os.path.normpath(str(path)) != str(path):
        raise _EvidenceError("private directory is not canonical")
    return path


def _scratch_present(context: FixtureContext) -> bool:
    path = _scratch_directory(context)
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return False
    except OSError:
        raise _EvidenceError("private directory is unavailable") from None
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISDIR(metadata.st_mode):
        raise _EvidenceError("private directory is not a real directory")
    if stat.S_IMODE(metadata.st_mode) & 0o077:
        raise _EvidenceError("private directory is not private")
    if metadata.st_uid != os.geteuid():
        raise _EvidenceError("private directory is not owned by the runner")
    return True


def _create_credentials(context: FixtureContext, credentials: _Credentials) -> None:
    _scratch_present(context)
    path = _scratch_directory(context) / _ENV_FILE
    payload = (
        f"{_CREDENTIAL_NAMES[0]}={credentials.access_key}\n"
        f"{_CREDENTIAL_NAMES[1]}={credentials.secret_key}\n"
    ).encode("utf-8")
    if len(payload) > _MAX_CREDENTIAL_BYTES:
        raise _EvidenceError("credential payload exceeds its bound")
    try:
        descriptor = os.open(
            path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
        )
    except FileExistsError:
        raise _EvidenceError("credential file already exists") from None
    except OSError:
        raise _EvidenceError("credential file could not be created") from None
    try:
        with os.fdopen(descriptor, "wb", closefd=False) as stream:
            stream.write(payload)
            stream.flush()
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    try:
        os.chmod(path, 0o600, follow_symlinks=False)
        parent = os.open(
            _scratch_directory(context), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        )
        try:
            os.fsync(parent)
        finally:
            os.close(parent)
    except OSError:
        raise _EvidenceError("credential file could not be secured") from None


def _read_credentials(context: FixtureContext) -> _Credentials:
    if not _scratch_present(context):
        raise _EvidenceError("private directory is unavailable")
    path = _scratch_directory(context) / _ENV_FILE
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        raise _EvidenceError("credential file is unavailable") from None
    try:
        try:
            metadata = os.fstat(descriptor)
        except OSError:
            raise _EvidenceError("credential file is unavailable") from None
        if not stat.S_ISREG(metadata.st_mode):
            raise _EvidenceError("credential file is not a regular file")
        if stat.S_IMODE(metadata.st_mode) & 0o077:
            raise _EvidenceError("credential file is not private")
        if metadata.st_uid != os.geteuid():
            raise _EvidenceError("credential file is not owned by the runner")
        if metadata.st_size > _MAX_CREDENTIAL_BYTES:
            raise _EvidenceError("credential file exceeds its bound")
        try:
            payload = os.read(descriptor, _MAX_CREDENTIAL_BYTES + 1)
        except OSError:
            raise _EvidenceError("credential file is unreadable") from None
    finally:
        try:
            os.close(descriptor)
        except OSError:
            pass
    if len(payload) > _MAX_CREDENTIAL_BYTES:
        raise _EvidenceError("credential file exceeds its bound")
    try:
        text = payload.decode("utf-8", "strict")
    except UnicodeDecodeError:
        raise _EvidenceError("credential file is malformed") from None
    lines = text.splitlines()
    if len(lines) != len(_CREDENTIAL_NAMES):
        raise _EvidenceError("credential file is malformed")
    values: dict[str, str] = {}
    for line in lines:
        name, separator, value = line.partition("=")
        if not separator or name not in _CREDENTIAL_NAMES or name in values:
            raise _EvidenceError("credential file is malformed")
        values[name] = value
    if set(values) != set(_CREDENTIAL_NAMES):
        raise _EvidenceError("credential file is malformed")
    access, secret = values[_CREDENTIAL_NAMES[0]], values[_CREDENTIAL_NAMES[1]]
    if not _ACCESS_KEY.fullmatch(access) or not secret:
        raise _EvidenceError("credential file is malformed")
    if _has_workspace_placeholder(access) or _has_workspace_placeholder(secret):
        raise _EvidenceError("credential file uses a placeholder value")
    return _Credentials(access, secret)


def _remove_credentials(context: FixtureContext) -> None:
    try:
        if not _scratch_present(context):
            return
    except _EvidenceError:
        raise
    path = _scratch_directory(context) / _ENV_FILE
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return
    except OSError:
        raise _EvidenceError("credential file is unavailable") from None
    if stat.S_ISDIR(metadata.st_mode):
        raise _EvidenceError("credential path is a directory")
    try:
        os.unlink(path)
    except OSError:
        raise _EvidenceError("credential file could not be removed") from None


def _write_receipt(context: FixtureContext, receipt: _Receipt) -> None:
    if not _scratch_present(context):
        raise _EvidenceError("private directory is unavailable")
    directory = _scratch_directory(context)
    payload = json.dumps(
        receipt.as_record(), sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode("utf-8")
    if len(payload) > _MAX_RECEIPT_BYTES:
        raise _EvidenceError("receipt exceeds its bound")
    destination = directory / _RECEIPT_FILE
    temporary = directory / ("." + secrets.token_hex(16) + ".receipt")
    descriptor = None
    try:
        descriptor = os.open(
            temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
        )
        with os.fdopen(descriptor, "wb", closefd=False) as stream:
            stream.write(payload)
            stream.flush()
        os.fsync(descriptor)
        os.close(descriptor)
        descriptor = None
        os.replace(temporary, destination)
        try:
            parent = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(parent)
            finally:
                os.close(parent)
        except OSError:
            raise _EvidenceError("receipt directory could not be synced") from None
    except OSError:
        raise _EvidenceError("receipt could not be saved") from None
    finally:
        if descriptor is not None:
            try:
                os.close(descriptor)
            except OSError:
                pass
        try:
            if temporary.exists():
                os.unlink(temporary)
        except OSError:
            pass


def _read_receipt(context: FixtureContext, authority: _Authority) -> _Receipt | None:
    pinned_plan, pinned_exports = _pinned_owned_declaration(context)
    if not _scratch_present(context):
        return None
    path = _scratch_directory(context) / _RECEIPT_FILE
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    except OSError:
        raise _EvidenceError("receipt is unavailable") from None
    try:
        try:
            metadata = os.fstat(descriptor)
        except OSError:
            raise _EvidenceError("receipt is unavailable") from None
        if not stat.S_ISREG(metadata.st_mode):
            raise _EvidenceError("receipt is not a regular file")
        if stat.S_IMODE(metadata.st_mode) & 0o077:
            raise _EvidenceError("receipt is not private")
        if metadata.st_uid != os.geteuid():
            raise _EvidenceError("receipt is not owned by the runner")
        if metadata.st_size > _MAX_RECEIPT_BYTES:
            raise _EvidenceError("receipt exceeds its bound")
        try:
            payload = os.read(descriptor, _MAX_RECEIPT_BYTES + 1)
        except OSError:
            raise _EvidenceError("receipt is unreadable") from None
    finally:
        try:
            os.close(descriptor)
        except OSError:
            pass
    if len(payload) > _MAX_RECEIPT_BYTES:
        raise _EvidenceError("receipt exceeds its bound")
    try:
        record = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
        raise _EvidenceError("receipt is not valid JSON") from None
    return _validate_receipt(record, authority, pinned_plan, pinned_exports)


def _validate_receipt(
    value: object,
    authority: _Authority,
    pinned_plan: _ReadinessPlan,
    pinned_exports: Sequence[_ExportPlan],
) -> _Receipt:
    if not isinstance(value, dict):
        raise _EvidenceError("receipt has an invalid field set")
    version = value.get("version")
    # ``True``, ``1.0`` and ``2.0`` compare equal to the integer versions but
    # are not durable receipt versions. Require the exact JSON integer before
    # dispatch so a non-integral value cannot select a decoder.
    if type(version) is not int:
        raise _EvidenceError("receipt version is unsupported")
    if authority.ownership is FixtureOwnership.ATTEMPT:
        if version == _RECEIPT_VERSION_V1:
            return _validate_receipt_v1(value, authority, pinned_plan, pinned_exports)
        if version == _RECEIPT_VERSION_V2:
            return _validate_receipt_v2(value, authority, pinned_plan, pinned_exports)
        raise _EvidenceError("receipt version is unsupported")
    if authority.ownership is FixtureOwnership.OPERATOR:
        if version == _RECEIPT_VERSION_V3:
            return _validate_receipt_v3(value, authority, pinned_plan, pinned_exports)
        raise _EvidenceError("receipt version is unsupported")
    raise _EvidenceError("receipt ownership is unsupported")


_RECEIPT_FIELDS = {
    "version", "operation_id", "fixture_id", "instance_id", "topology_digest",
    "binding_digest", "namespace", "image", "readiness", "exports", "resources",
}


def _validate_receipt_common(
    value: dict,
    authority: _Authority,
    pinned_plan: _ReadinessPlan,
    pinned_exports: Sequence[_ExportPlan],
    *,
    expected_fields: set[str],
) -> tuple[dict, _ReadinessPlan, tuple[_ExportPlan, ...]]:
    if set(value) != expected_fields:
        raise _EvidenceError("receipt has an invalid field set")
    for key, expected in (
        ("operation_id", authority.operation_id),
        ("fixture_id", authority.fixture_id),
        ("instance_id", authority.instance_id),
        ("topology_digest", authority.topology_digest),
        ("binding_digest", authority.binding_digest),
        ("namespace", authority.namespace),
    ):
        if value[key] != expected:
            raise _EvidenceError("receipt identity does not match the admitted instance")
    image = value["image"]
    if not isinstance(image, dict) or set(image) != {"reference", "digest", "id"}:
        raise _EvidenceError("receipt image evidence is malformed")
    if (
        image["reference"] != authority.image_reference
        or image["digest"] != authority.image_digest
        or not isinstance(image["id"], str)
        or not _IMAGE_ID.fullmatch(image["id"])
    ):
        raise _EvidenceError("receipt image identity does not match the pin")
    readiness = value["readiness"]
    if not isinstance(readiness, dict):
        raise _EvidenceError("receipt readiness evidence is malformed")
    allowed = {"type", "endpoint", "region", "access_key", "secret_key", "health_path"}
    if not {"type", "endpoint", "region", "access_key", "secret_key"} <= set(readiness) <= allowed:
        raise _EvidenceError("receipt readiness evidence is malformed")
    if readiness["type"] != "s3":
        raise _EvidenceError("receipt readiness type is unsupported")
    health_path = readiness.get("health_path")
    if health_path is not None and (
        type(health_path) is not str or not health_path.startswith("/") or "$" in health_path
    ):
        raise _EvidenceError("receipt readiness path is malformed")
    plan = _ReadinessPlan(
        kind="s3",
        endpoint=_reference_from_record(readiness["endpoint"]),
        region=_reference_from_record(readiness["region"]),
        access_key=_reference_from_record(readiness["access_key"]),
        secret_key=_reference_from_record(readiness["secret_key"]),
        health_path=health_path,
    )
    if plan.endpoint.kind != "endpoint":
        raise _EvidenceError("receipt readiness endpoint is malformed")
    exports = value["exports"]
    if not isinstance(exports, list) or not exports:
        raise _EvidenceError("receipt exports are malformed")
    plans: list[_ExportPlan] = []
    names: set[str] = set()
    for entry in exports:
        if not isinstance(entry, dict) or set(entry) != {"name", "reference"}:
            raise _EvidenceError("receipt exports are malformed")
        name = entry["name"]
        if type(name) is not str or not _SAFE_ENV.fullmatch(name) or name in names:
            raise _EvidenceError("receipt exports are malformed")
        names.add(name)
        plans.append(_ExportPlan(name, _reference_from_record(entry["reference"])))
    _validate_owned_export_binding(plan, plans)
    if plan != pinned_plan:
        raise _EvidenceError("receipt readiness does not match the pinned declaration")
    if _export_binding(plans) != _export_binding(pinned_exports):
        raise _EvidenceError("receipt exports do not match the pinned declaration")
    return image, plan, tuple(plans)


def _resource_names(authority: _Authority) -> dict[str, str]:
    return {
        "container": authority.container_name,
        "network": authority.network_name,
        "volume": authority.volume_name,
    }


def _validate_receipt_v1(
    value: dict,
    authority: _Authority,
    pinned_plan: _ReadinessPlan,
    pinned_exports: Sequence[_ExportPlan],
) -> _Receipt:
    if value.get("version") != _RECEIPT_VERSION_V1:
        raise _EvidenceError("receipt version is unsupported")
    image, plan, plans = _validate_receipt_common(
        value, authority, pinned_plan, pinned_exports,
        expected_fields=_RECEIPT_FIELDS,
    )
    resources = value["resources"]
    if not isinstance(resources, list):
        raise _EvidenceError("receipt resources are malformed")
    checked: list[_Resource] = []
    expected_names = _resource_names(authority)
    seen: set[str] = set()
    for entry in resources:
        if not isinstance(entry, dict) or set(entry) != {"kind", "name", "id"}:
            raise _EvidenceError("receipt resources are malformed")
        kind, name, identifier = entry["kind"], entry["name"], entry["id"]
        if kind not in _KINDS or kind in seen or name != expected_names[kind]:
            raise _EvidenceError("receipt resource identity is malformed")
        if type(identifier) is not str or not identifier:
            raise _EvidenceError("receipt resource identity is malformed")
        if kind == "volume":
            if identifier != name:
                raise _EvidenceError("receipt volume identity is malformed")
        elif not _IMAGE_ID.fullmatch(identifier):
            raise _EvidenceError("receipt resource identity is malformed")
        seen.add(kind)
        checked.append(_Resource(kind, name, identifier))
    return _Receipt(
        operation_id=authority.operation_id,
        fixture_id=authority.fixture_id,
        instance_id=authority.instance_id,
        topology_digest=authority.topology_digest,
        binding_digest=authority.binding_digest,
        namespace=authority.namespace,
        image=_ImageIdentity(
            authority.image_reference, authority.image_digest, image["id"]
        ),
        readiness=plan,
        exports=plans,
        resources=tuple(checked),
        version=_RECEIPT_VERSION_V1,
    )


def _validate_receipt_v2(
    value: dict,
    authority: _Authority,
    pinned_plan: _ReadinessPlan,
    pinned_exports: Sequence[_ExportPlan],
) -> _Receipt:
    if value.get("version") != _RECEIPT_VERSION_V2:
        raise _EvidenceError("receipt version is unsupported")
    image, plan, plans = _validate_receipt_common(
        value, authority, pinned_plan, pinned_exports,
        expected_fields=_RECEIPT_FIELDS | {"pending"},
    )
    resources = value["resources"]
    if not isinstance(resources, list):
        raise _EvidenceError("receipt resources are malformed")
    # The creation order has a fixed finite length. Bound the list before any
    # indexed lookup so an oversized private receipt is refused as invalid
    # evidence rather than raising an uncaught IndexError.
    if len(resources) > len(_CREATION_ORDER):
        raise _EvidenceError("receipt resource order is malformed")
    expected_names = _resource_names(authority)
    checked: list[_Resource] = []
    tokens: set[str] = set()
    for index, entry in enumerate(resources):
        if not isinstance(entry, dict) or set(entry) != {"kind", "name", "id", "token"}:
            raise _EvidenceError("receipt resources are malformed")
        kind, name, identifier = entry["kind"], entry["name"], entry["id"]
        token = entry["token"]
        if kind not in _KINDS or kind != _CREATION_ORDER[index] or name != expected_names[kind]:
            raise _EvidenceError("receipt resource identity or order is malformed")
        if type(identifier) is not str or not identifier:
            raise _EvidenceError("receipt resource identity is malformed")
        if kind == "volume":
            if identifier != name:
                raise _EvidenceError("receipt volume identity is malformed")
        elif not _IMAGE_ID.fullmatch(identifier):
            raise _EvidenceError("receipt resource identity is malformed")
        if type(token) is not str or not _TOKEN.fullmatch(token) or token in tokens:
            raise _EvidenceError("receipt resource correlation token is malformed")
        tokens.add(token)
        checked.append(_Resource(kind, name, identifier, token))
    pending_value = value["pending"]
    pending: _Pending | None = None
    if pending_value is not None:
        if not isinstance(pending_value, dict) or set(pending_value) != {"kind", "name", "token"}:
            raise _EvidenceError("receipt pending creation is malformed")
        kind, name, token = pending_value["kind"], pending_value["name"], pending_value["token"]
        next_kind = _CREATION_ORDER[len(checked)] if len(checked) < len(_CREATION_ORDER) else None
        if (
            kind not in _KINDS
            or kind != next_kind
            or name != expected_names[kind]
            or type(token) is not str
            or not _TOKEN.fullmatch(token)
            or token in tokens
        ):
            raise _EvidenceError("receipt pending creation is malformed")
        pending = _Pending(kind, name, token)
    elif len(checked) > len(_CREATION_ORDER):
        raise _EvidenceError("receipt resource order is malformed")
    return _Receipt(
        operation_id=authority.operation_id,
        fixture_id=authority.fixture_id,
        instance_id=authority.instance_id,
        topology_digest=authority.topology_digest,
        binding_digest=authority.binding_digest,
        namespace=authority.namespace,
        image=_ImageIdentity(
            authority.image_reference, authority.image_digest, image["id"]
        ),
        readiness=plan,
        exports=plans,
        resources=tuple(checked),
        version=_RECEIPT_VERSION_V2,
        pending=pending,
    )


def _validate_receipt_v3(
    value: dict,
    authority: _Authority,
    pinned_plan: _ReadinessPlan,
    pinned_exports: Sequence[_ExportPlan],
) -> _Receipt:
    if value.get("version") != _RECEIPT_VERSION_V3:
        raise _EvidenceError("receipt version is unsupported")
    if authority.ownership is not FixtureOwnership.OPERATOR:
        raise _EvidenceError("receipt ownership is unsupported")
    if authority.purpose not in ("STANDALONE_CHECK", "STANDALONE_START"):
        raise _EvidenceError("receipt purpose is unsupported")
    image, plan, plans = _validate_receipt_common(
        value, authority, pinned_plan, pinned_exports,
        expected_fields=_RECEIPT_FIELDS | {"pending", "purpose", "ownership"},
    )
    if value["purpose"] != authority.purpose or value["ownership"] != authority.ownership.value:
        raise _EvidenceError("receipt purpose or ownership does not match the admitted instance")
    resources = value["resources"]
    if not isinstance(resources, list):
        raise _EvidenceError("receipt resources are malformed")
    if len(resources) > len(_CREATION_ORDER):
        raise _EvidenceError("receipt resource order is malformed")
    expected_names = _resource_names(authority)
    checked: list[_Resource] = []
    tokens: set[str] = set()
    for index, entry in enumerate(resources):
        if not isinstance(entry, dict) or set(entry) != {"kind", "name", "id", "token"}:
            raise _EvidenceError("receipt resources are malformed")
        kind, name, identifier = entry["kind"], entry["name"], entry["id"]
        token = entry["token"]
        if kind not in _KINDS or kind != _CREATION_ORDER[index] or name != expected_names[kind]:
            raise _EvidenceError("receipt resource identity or order is malformed")
        if type(identifier) is not str or not identifier:
            raise _EvidenceError("receipt resource identity is malformed")
        if kind == "volume":
            if identifier != name:
                raise _EvidenceError("receipt volume identity is malformed")
        elif not _IMAGE_ID.fullmatch(identifier):
            raise _EvidenceError("receipt resource identity is malformed")
        if type(token) is not str or not _TOKEN.fullmatch(token) or token in tokens:
            raise _EvidenceError("receipt resource correlation token is malformed")
        tokens.add(token)
        checked.append(_Resource(kind, name, identifier, token))
    pending_value = value["pending"]
    pending: _Pending | None = None
    if pending_value is not None:
        if not isinstance(pending_value, dict) or set(pending_value) != {"kind", "name", "token"}:
            raise _EvidenceError("receipt pending creation is malformed")
        kind, name, token = pending_value["kind"], pending_value["name"], pending_value["token"]
        next_kind = _CREATION_ORDER[len(checked)] if len(checked) < len(_CREATION_ORDER) else None
        if (
            kind not in _KINDS
            or kind != next_kind
            or name != expected_names[kind]
            or type(token) is not str
            or not _TOKEN.fullmatch(token)
            or token in tokens
        ):
            raise _EvidenceError("receipt pending creation is malformed")
        pending = _Pending(kind, name, token)
    elif len(checked) > len(_CREATION_ORDER):
        raise _EvidenceError("receipt resource order is malformed")
    return _Receipt(
        operation_id=authority.operation_id,
        fixture_id=authority.fixture_id,
        instance_id=authority.instance_id,
        topology_digest=authority.topology_digest,
        binding_digest=authority.binding_digest,
        namespace=authority.namespace,
        image=_ImageIdentity(
            authority.image_reference, authority.image_digest, image["id"]
        ),
        readiness=plan,
        exports=plans,
        resources=tuple(checked),
        version=_RECEIPT_VERSION_V3,
        pending=pending,
        purpose=authority.purpose,
        ownership=authority.ownership,
    )


# ---------------------------------------------------------------------------
# Inspection helpers
# ---------------------------------------------------------------------------


def _json_list(payload: bytes, label: str) -> list[object]:
    try:
        value = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
        raise _VerificationError(label + " output is not valid JSON") from None
    if not isinstance(value, list):
        raise _VerificationError(label + " output is not a JSON list")
    return value


def _create_acknowledgement(payload: bytes, expected: str) -> None:
    """Require one exact identity line, tolerating only its terminal newline."""
    try:
        text = payload.decode("ascii")
    except UnicodeDecodeError:
        raise _VerificationError("create acknowledgement is not ASCII") from None
    if text.endswith("\n"):
        text = text[:-1]
    if not text or "\n" in text or "\r" in text or text != expected:
        raise _VerificationError("create acknowledgement does not match the resource")




def _labels(value: object) -> dict[str, str]:
    if not isinstance(value, Mapping):
        raise _VerificationError("labels are missing")
    labels: dict[str, str] = {}
    for key, item in value.items():
        if type(key) is not str or type(item) is not str:
            raise _VerificationError("labels are malformed")
        labels[key] = item
    return labels


def _fixture_labels(value: object) -> dict[str, str]:
    labels = _labels(value)
    observed = {key: item for key, item in labels.items() if key.startswith(_LABEL_PREFIX)}
    return observed


def _expected_fixture_labels(
    authority: _Authority, kind: str, token: str | None = None
) -> dict[str, str]:
    expected = authority.labels(kind)
    allowed_keys = set(_LABEL_KEYS)
    if authority.ownership is FixtureOwnership.OPERATOR:
        allowed_keys |= {_PURPOSE_LABEL, _OWNERSHIP_LABEL}
    if set(expected) != allowed_keys:
        raise _VerificationError("expected labels are malformed")
    if token is not None:
        if type(token) is not str or not _TOKEN.fullmatch(token):
            raise _VerificationError("expected correlation token is malformed")
        expected[_TOKEN_LABEL] = token
    return expected


def _admit_unset_or_enum(
    value: object, allowed: frozenset[str], message: str
) -> None:
    """Admit only Podman 4.9.3's unset representation or a reviewed value."""
    if value is None:
        return
    if type(value) is not str:
        raise _VerificationError(message)
    if value == "" or value in allowed:
        return
    raise _VerificationError(message)


def _verify_volume_options(value: object) -> None:
    if value is None:
        return
    if type(value) is dict and not value:
        return
    raise _VerificationError("volume backing options are not admitted")


def _verify_volume(
    observed: object, authority: _Authority, *, resource_id: str | None,
    token: str | None = None,
) -> str:
    if not isinstance(observed, Mapping):
        raise _VerificationError("volume inspection is malformed")
    if observed.get("Name") != authority.volume_name:
        raise _VerificationError("volume name does not match")
    if resource_id is not None and observed.get("Name") != resource_id:
        raise _VerificationError("volume identity does not match")
    if observed.get("Driver") != "local" or observed.get("Scope") != "local":
        raise _VerificationError("volume driver or scope is not admitted")
    anonymous = observed.get("Anonymous")
    if anonymous is not None and anonymous is not False:
        raise _VerificationError("anonymous volume is not an owned resource")
    _verify_volume_options(observed.get("Options"))
    if _fixture_labels(observed.get("Labels")) != _expected_fixture_labels(
        authority, "volume", token
    ):
        raise _VerificationError("volume labels do not match")
    mountpoint = observed.get("Mountpoint")
    if type(mountpoint) is not str or not mountpoint.startswith("/"):
        raise _VerificationError("volume mountpoint is not verifiable")
    return authority.volume_name


def _verify_network(
    observed: object, authority: _Authority, *, resource_id: str | None,
    token: str | None = None,
) -> str:
    if not isinstance(observed, Mapping):
        raise _VerificationError("network inspection is malformed")
    if observed.get("name") != authority.network_name:
        raise _VerificationError("network name does not match")
    identifier = observed.get("id")
    if type(identifier) is not str or not _IMAGE_ID.fullmatch(identifier):
        raise _VerificationError("network identity is malformed")
    if resource_id is not None and identifier != resource_id:
        raise _VerificationError("network identity does not match the receipt")
    if observed.get("driver") != "bridge" or observed.get("internal") is not False:
        raise _VerificationError("network driver or isolation is not admitted")
    if _fixture_labels(observed.get("labels")) != _expected_fixture_labels(
        authority, "network", token
    ):
        raise _VerificationError("network labels do not match")
    interface = observed.get("network_interface")
    if type(interface) is not str or not interface:
        raise _VerificationError("network interface is not verifiable")
    subnets = observed.get("subnets")
    if not isinstance(subnets, list) or not subnets:
        raise _VerificationError("network subnet is not verifiable")
    for subnet in subnets:
        if not isinstance(subnet, Mapping) or type(subnet.get("subnet")) is not str:
            raise _VerificationError("network subnet is malformed")
    return identifier


def _verify_effective_ports(
    settings: Mapping[str, object], expected: Mapping[str, tuple[str, str]], *,
    required: bool,
) -> None:
    ports = settings.get("Ports")
    if ports is None or ports == {}:
        if required:
            raise _VerificationError("container effective port mappings are missing")
        return
    if not isinstance(ports, Mapping) or set(ports) != set(expected):
        raise _VerificationError("container effective port mappings do not match")
    for key, value in ports.items():
        if not isinstance(value, list) or len(value) != 1 or not isinstance(value[0], Mapping):
            raise _VerificationError("container effective port mapping is malformed")
        host_port, host_ip = expected[key]
        if (
            value[0].get("HostPort") != host_port
            or value[0].get("HostIp") != host_ip
        ):
            raise _VerificationError("container effective port mapping does not match")


def _expected_ports(binding: Mapping[str, object]) -> dict[str, tuple[str, str]]:
    ports = binding.get("ports")
    if not isinstance(ports, list):
        raise _VerificationError("binding ports are malformed")
    expected: dict[str, tuple[str, str]] = {}
    for entry in ports:
        if not isinstance(entry, Mapping):
            raise _VerificationError("binding ports are malformed")
        variable = entry.get("variable")
        host_port = entry.get("host_port")
        container_port = entry.get("container_port")
        host_ip = entry.get("host_ip")
        protocol = entry.get("protocol")
        if (
            type(variable) is not str
            or type(host_port) is not int
            or type(container_port) is not int
            or host_ip != "127.0.0.1"
            or protocol != "tcp"
        ):
            raise _VerificationError("binding ports are malformed")
        key = f"{container_port}/{protocol}"
        if key in expected:
            raise _VerificationError("binding ports are not unique")
        expected[key] = (str(host_port), "127.0.0.1")
    return expected


def _verify_environment(config: Mapping[str, object], authority: _Authority,
                        credentials: _Credentials | None) -> None:
    environment = config.get("Env")
    if not isinstance(environment, list):
        raise _VerificationError("container environment is missing")
    parsed: dict[str, str] = {}
    for item in environment:
        if type(item) is not str or "=" not in item:
            raise _VerificationError("container environment is malformed")
        name, value = item.split("=", 1)
        if name in parsed:
            raise _VerificationError("container environment is duplicated")
        parsed[name] = value
    for name, value in authority.non_secret_environment:
        if parsed.get(name) != value:
            raise _VerificationError("container environment does not match the topology")
    if credentials is None:
        return
    expected_credentials = credentials.values()
    for name, value in expected_credentials.items():
        if parsed.get(name) != value:
            raise _VerificationError("container credential binding does not match")
    secret_values = set(expected_credentials.values())
    for name, value in parsed.items():
        if name not in expected_credentials and value in secret_values:
            raise _VerificationError("container environment leaks a credential")


def _verify_container(
    observed: object,
    authority: _Authority,
    image: _ImageIdentity,
    *,
    credentials: _Credentials | None,
    resource_id: str | None,
    token: str | None = None,
) -> tuple[str, bool, str | None]:
    if not isinstance(observed, Mapping):
        raise _VerificationError("container inspection is malformed")
    identifier = observed.get("Id")
    if type(identifier) is not str or not _IMAGE_ID.fullmatch(identifier):
        raise _VerificationError("container identity is malformed")
    if resource_id is not None and identifier != resource_id:
        raise _VerificationError("container identity does not match the receipt")
    name = observed.get("Name")
    if not isinstance(name, str) or name.lstrip("/") != authority.container_name:
        raise _VerificationError("container name does not match")
    if observed.get("Image") != image.image_id:
        raise _VerificationError("container image ID does not match")
    if observed.get("ImageDigest") != image.digest:
        raise _VerificationError("container image digest does not match")
    config = observed.get("Config")
    host = observed.get("HostConfig")
    state = observed.get("State")
    settings = observed.get("NetworkSettings")
    if not all(isinstance(item, Mapping) for item in (config, host, state, settings)):
        raise _VerificationError("container inspection is incomplete")
    assert isinstance(config, Mapping) and isinstance(host, Mapping)
    assert isinstance(state, Mapping) and isinstance(settings, Mapping)
    if _fixture_labels(config.get("Labels")) != _expected_fixture_labels(
        authority, "container", token
    ):
        raise _VerificationError("container labels do not match")
    _verify_environment(config, authority, credentials)
    expected_ports = _expected_ports(authority.binding)
    bindings = host.get("PortBindings")
    if not isinstance(bindings, Mapping) or set(bindings) != set(expected_ports):
        raise _VerificationError("container port bindings do not match")
    for key, value in bindings.items():
        if not isinstance(value, list) or len(value) != 1 or not isinstance(value[0], Mapping):
            raise _VerificationError("container port binding is malformed")
        host_port, host_ip = expected_ports[key]
        if (
            value[0].get("HostPort") != host_port
            or value[0].get("HostIp") != host_ip
        ):
            raise _VerificationError("container port binding does not match the allocation")
    _verify_effective_ports(
        settings, expected_ports, required=state.get("Running") is True
    )
    if host.get("Privileged") is not False:
        raise _VerificationError("privileged container mode is not admitted")
    publish_all = host.get("PublishAllPorts")
    if publish_all is not None and publish_all is not False:
        raise _VerificationError("unexpected published ports are not admitted")
    _admit_unset_or_enum(
        host.get("NetworkMode"),
        frozenset({"bridge", authority.network_name}),
        "container network mode is not admitted",
    )
    if type(host.get("IpcMode")) is not str or host["IpcMode"] != "private":
        raise _VerificationError("container IPC mode is not private")
    for setting in ("PidMode", "UTSMode", "UsernsMode"):
        _admit_unset_or_enum(
            host.get(setting),
            frozenset({"private", "default"}),
            "container namespace mode is not admitted",
        )
    security = host.get("SecurityOpt")
    if not isinstance(security, list) or set(security) != {"no-new-privileges"}:
        raise _VerificationError("container security options do not match")
    for extension in ("CapAdd", "Devices", "DeviceRequests", "DeviceCgroupRules"):
        value = host.get(extension)
        if value is not None and (not isinstance(value, list) or value):
            raise _VerificationError(
                f"container {extension} extensions are not admitted"
            )
    if host.get("RestartPolicy") != {"Name": "no", "MaximumRetryCount": 0}:
        raise _VerificationError("container restart policy does not match")
    mounts = observed.get("Mounts")
    if not isinstance(mounts, list) or len(mounts) != 1 or not isinstance(mounts[0], Mapping):
        raise _VerificationError("container mounts do not match")
    mount = mounts[0]
    if (
        mount.get("Type") != "volume"
        or mount.get("Name") != authority.volume_name
        or mount.get("Destination") != authority.volume_target
        or mount.get("RW") is not True
    ):
        raise _VerificationError("container data mount does not match")
    _admit_unset_or_enum(
        mount.get("Propagation"),
        frozenset({"private", "rprivate"}),
        "container mount propagation is not admitted",
    )
    health = config.get("Healthcheck")
    if not isinstance(health, Mapping):
        raise _VerificationError("container healthcheck is missing")
    if health.get("Test") != list(authority.health_argv):
        raise _VerificationError("container healthcheck argv does not match")
    expected_health = {
        "Interval": authority.health_interval * 1_000_000_000,
        "Timeout": authority.health_timeout * 1_000_000_000,
        "Retries": authority.health_retries,
        "StartPeriod": authority.health_start_period * 1_000_000_000,
    }
    for key, value in expected_health.items():
        if health.get(key) != value:
            raise _VerificationError("container healthcheck settings do not match")
    networks = settings.get("Networks")
    if not isinstance(networks, Mapping) or set(networks) != {authority.network_name}:
        raise _VerificationError("container network membership does not match")
    membership = networks[authority.network_name]
    if not isinstance(membership, Mapping):
        raise _VerificationError("container network membership is malformed")
    network_id = membership.get("NetworkID")
    if network_id != authority.network_name:
        raise _VerificationError("container network identity does not match")
    running = state.get("Running")
    paused = state.get("Paused")
    restarting = state.get("Restarting")
    status = state.get("Status")
    if type(running) is not bool:
        raise _VerificationError("container running state is malformed")
    if paused is not None and type(paused) is not bool:
        raise _VerificationError("container paused state is malformed")
    if restarting is not None and type(restarting) is not bool:
        raise _VerificationError("container restarting state is malformed")
    if status is not None and type(status) is not str:
        raise _VerificationError("container status is malformed")
    if paused is True or restarting is True:
        raise _VerificationError("container process state is not admitted")
    if not running and status == "running":
        raise _VerificationError("container running state is contradictory")
    health_state = state.get("Health")
    health_status = health_state.get("Status") if isinstance(health_state, Mapping) else None
    if health_status is not None and type(health_status) is not str:
        raise _VerificationError("container health state is malformed")
    return identifier, state.get("Running") is True, health_status


# ---------------------------------------------------------------------------
# Provider
# ---------------------------------------------------------------------------


class PodmanComposeFixtureProvider:
    """Owned rootless RustFS provider for the restricted compiled topology."""

    def __init__(
        self,
        *,
        runner: object | None = None,
        clock: Callable[[], float] = time.monotonic,
        credential_source: Callable[[], _Credentials] | None = None,
        receipt_sink: Callable[[FixtureContext, _Receipt], None] | None = None,
    ):
        self._runner = runner if runner is not None else SubprocessPodmanRunner(clock=clock)
        self._clock = clock
        self._credential_source = credential_source or _generate_credentials
        self._receipt_sink = receipt_sink or _write_receipt

    # -- provider contract -------------------------------------------------

    def validate(self, spec: FixtureSpec) -> None:
        if not isinstance(spec, FixtureSpec) or spec.provider != _PROVIDER:
            raise _fail("FIXTURE_SPEC_INVALID")
        try:
            _validate_declaration(spec)
        except AttestationError:
            raise _fail("FIXTURE_VALIDATION_FAILED") from None
        if not isinstance(spec.readiness, Mapping) or spec.readiness.get("type") != "s3":
            raise _fail("FIXTURE_CONFIG_INVALID")
        if not isinstance(spec.exports, Mapping) or not spec.exports:
            raise _fail("FIXTURE_CONFIG_INVALID")
        try:
            _validate_owned_export_binding(
                _declared_readiness_plan(spec.readiness),
                _declared_export_plans(spec.exports),
            )
        except _EvidenceError:
            raise _fail("FIXTURE_CONFIG_INVALID") from None

    def provision(self, spec: FixtureSpec, context: FixtureContext) -> FixtureHandle:
        self.validate(spec)
        _require_supplied_spec_matches_pin(spec, context)
        authority = _attested_authority(spec, context)
        self._verify_scratch(context)
        deadline = self._deadline(context)
        credentials = self._credential_source()
        _validate_generated_credentials(credentials)
        readiness, _readiness_values = _readiness_plan(spec, authority, credentials)
        exports, _export_values = _export_plans(spec, authority, credentials)
        self._verify_runtime(deadline, "FIXTURE_PROVISION_FAILED")
        image = self._image_identity(authority, deadline)
        self._create_credentials(context, credentials)
        receipt_version = (
            _RECEIPT_VERSION_V3
            if authority.ownership is FixtureOwnership.OPERATOR
            else _RECEIPT_VERSION_V2
        )
        receipt = _Receipt(
            operation_id=authority.operation_id,
            fixture_id=authority.fixture_id,
            instance_id=authority.instance_id,
            topology_digest=authority.topology_digest,
            binding_digest=authority.binding_digest,
            namespace=authority.namespace,
            image=image,
            readiness=readiness,
            exports=exports,
            version=receipt_version,
            purpose=authority.purpose,
            ownership=authority.ownership,
        )
        self._save_receipt(context, receipt)

        receipt = self._create_volume(context, authority, receipt, deadline)
        receipt = self._create_network(context, authority, receipt, deadline)
        receipt = self._create_container(
            context, authority, receipt, deadline, credentials
        )
        self._start_container(authority, receipt, deadline)
        observed = self._inspect_kind("container", authority.container_name, deadline, "FIXTURE_PROVISION_FAILED")
        try:
            container_resource = self._require_resource(receipt, "container")
            network_resource = self._require_resource(receipt, "network")
            identifier, running, _health = _verify_container(
                observed, authority, receipt.image,
                credentials=credentials,
                resource_id=container_resource.id,
                token=container_resource.token or None,
            )
            if not running:
                raise _VerificationError("container is not running")
            network = self._inspect_kind(
                "network", authority.network_name, deadline, "FIXTURE_PROVISION_FAILED"
            )
            _verify_network(
                network, authority,
                resource_id=network_resource.id,
                token=network_resource.token or None,
            )
            if self._network_attachments(authority.network_name, deadline) != (identifier,):
                raise _VerificationError("network attachment does not match")
        except (_VerificationError, FixtureLifecycleError):
            raise _fail("FIXTURE_PROVISION_FAILED") from None
        return FixtureHandle(
            authority.fixture_id,
            _PROVIDER,
            authority.instance_id,
            authority.ownership,
            (
                self._require_resource(receipt, "container").id,
                self._require_resource(receipt, "network").id,
                self._require_resource(receipt, "volume").id,
            ),
        )

    def await_ready(
        self, handle: FixtureHandle, context: FixtureContext
    ) -> FixtureConnection:
        authority = _binding_authority(context)
        try:
            _pinned_owned_declaration(context)
        except _EvidenceError:
            raise _fail("FIXTURE_IDENTITY_MISMATCH") from None
        deadline = self._deadline(context)
        self._verify_runtime(deadline, "FIXTURE_READINESS_FAILED")
        try:
            receipt = _read_receipt(context, authority)
        except _EvidenceError:
            raise _fail("FIXTURE_IDENTITY_MISMATCH") from None
        if receipt is None:
            raise _fail("FIXTURE_IDENTITY_MISMATCH")
        self._verify_handle(handle, authority, receipt)
        credentials = self._read_credentials(context)
        container_resource = self._require_resource(receipt, "container")
        network_resource = self._require_resource(receipt, "network")
        volume_resource = self._require_resource(receipt, "volume")
        container_id = container_resource.id
        network_id = network_resource.id
        volume_id = volume_resource.id
        try:
            container = self._inspect_kind(
                "container", authority.container_name, deadline, "FIXTURE_READINESS_FAILED"
            )
            _identifier, running, health = _verify_container(
                container, authority, receipt.image,
                credentials=credentials, resource_id=container_id,
                token=container_resource.token or None,
            )
            if not running or health == "unhealthy":
                raise _VerificationError("container is not running healthy")
            network = self._inspect_kind(
                "network", authority.network_name, deadline, "FIXTURE_READINESS_FAILED"
            )
            _verify_network(
                network, authority, resource_id=network_id,
                token=network_resource.token or None,
            )
            if self._network_attachments(authority.network_name, deadline) != (container_id,):
                raise _VerificationError("network attachment does not match")
            volume = self._inspect_kind(
                "volume", authority.volume_name, deadline, "FIXTURE_READINESS_FAILED"
            )
            _verify_volume(
                volume, authority, resource_id=volume_id,
                token=volume_resource.token or None,
            )
            if self._volume_consumers(authority.volume_name, deadline) != (container_id,):
                raise _VerificationError("volume consumer does not match")
            readiness_values = _resolve_readiness_with_binding(
                receipt.readiness, credentials, authority
            )
        except (_EvidenceError, _VerificationError):
            raise _fail("FIXTURE_READINESS_FAILED") from None
        try:
            if receipt.readiness.health_path is not None:
                probe_health(
                    readiness_values["endpoint"],
                    receipt.readiness.health_path,
                    deadline=deadline,
                    clock=self._clock,
                )
            probe_s3_list(
                readiness_values["endpoint"],
                readiness_values["region"],
                readiness_values["access_key"],
                readiness_values["secret_key"],
                forbidden=authority.namespace,
                deadline=deadline,
                clock=self._clock,
            )
            probe_s3_head_absent(
                readiness_values["endpoint"],
                readiness_values["region"],
                readiness_values["access_key"],
                readiness_values["secret_key"],
                authority.namespace,
                deadline=deadline,
                clock=self._clock,
            )
        except FixtureProbeError as exc:
            raise _fail(exc.code) from None
        if self._clock() >= deadline:
            raise _fail("FIXTURE_TIMEOUT")
        exports = self._resolve_exports(receipt, credentials, authority)
        if set(exports) != {entry.name for entry in receipt.exports}:
            raise _fail("FIXTURE_EXPORT_MISMATCH")
        if exports != _expected_export_values(
            receipt, readiness_values, authority.namespace
        ):
            raise _fail("FIXTURE_EXPORT_MISMATCH")
        return FixtureConnection(MappingProxyType(exports))

    def inspect(self, spec: FixtureSpec, context: FixtureContext) -> FixtureStatus:
        try:
            authority = _attested_authority(spec, context)
            _require_supplied_spec_matches_pin(spec, context)
        except (FixtureLifecycleError, _EvidenceError):
            return FixtureStatus.UNKNOWN
        try:
            deadline = self._deadline(context)
            self._verify_runtime(deadline, "FIXTURE_CLEANUP_UNCERTAIN")
        except FixtureLifecycleError:
            return FixtureStatus.UNKNOWN
        try:
            receipt = _read_receipt(context, authority)
        except _EvidenceError:
            # Invalid receipt evidence is not the same as a receipt that was
            # never written. Absence of every resource must not launder a
            # failed ownership check into ABSENT or authorize CLEANED.
            return FixtureStatus.UNKNOWN
        try:
            presence = {
                kind: self._exists(
                    kind,
                    {
                        "volume": authority.volume_name,
                        "network": authority.network_name,
                        "container": authority.container_name,
                    }[kind],
                    deadline,
                    "FIXTURE_CLEANUP_UNCERTAIN",
                )
                for kind in _KINDS
            }
        except FixtureLifecycleError:
            return FixtureStatus.UNKNOWN
        if any(code not in (0, 1) for code in presence.values()):
            return FixtureStatus.UNKNOWN
        if not any(code == 0 for code in presence.values()):
            return FixtureStatus.ABSENT
        if receipt is None:
            return FixtureStatus.UNKNOWN
        credentials = self._credentials_for_inspection(context)
        present = {kind: code == 0 for kind, code in presence.items()}
        admitted = {resource.kind: resource for resource in receipt.resources}
        # Validated pending creation intent is authoritative for both v2 and
        # v3 operator receipts; v1 decoding never produces a pending record.
        pending = receipt.pending
        expected_present = set(admitted)
        if pending is not None:
            expected_present.add(pending.kind)
        if any(kind for kind, value in present.items() if value and kind not in expected_present):
            return FixtureStatus.UNKNOWN
        try:
            container_id: str | None = None
            running = False
            health: str | None = None
            for kind in _CREATION_ORDER:
                resource = admitted.get(kind)
                if resource is None or not present[kind]:
                    continue
                identifier, running, health = self._prove_resource(
                    kind, authority, resource, receipt.image, credentials, deadline
                )
                if kind == "container":
                    container_id = identifier
            if pending is not None and present[pending.kind]:
                if pending.kind in ("network", "container") and not present["volume"]:
                    return FixtureStatus.UNKNOWN
                if pending.kind == "container" and not present["network"]:
                    return FixtureStatus.UNKNOWN
                if pending.kind == "container" and credentials is None:
                    return FixtureStatus.UNKNOWN
                identifier, running, health = self._prove_pending(
                    authority, receipt, credentials, deadline
                )
                if pending.kind == "container":
                    container_id = identifier
            if present["container"] and not (present["network"] and present["volume"]):
                return FixtureStatus.UNKNOWN
            if present["container"] and container_id is None:
                return FixtureStatus.UNKNOWN
            if present["network"]:
                attachments = self._network_attachments(authority.network_name, deadline)
                if attachments != (() if container_id is None else (container_id,)):
                    return FixtureStatus.UNKNOWN
            if present["volume"]:
                consumers = self._volume_consumers(authority.volume_name, deadline)
                if consumers != (() if container_id is None else (container_id,)):
                    return FixtureStatus.UNKNOWN
            if pending is not None:
                return FixtureStatus.PROVISIONING
            if container_id is None:
                return FixtureStatus.PROVISIONING
            if not running or health == "unhealthy":
                return FixtureStatus.FAILED
            return FixtureStatus.READY
        except (_EvidenceError, _VerificationError, FixtureLifecycleError):
            return FixtureStatus.UNKNOWN

    def destroy(self, spec: FixtureSpec, context: FixtureContext) -> None:
        authority = _attested_authority(spec, context)
        _require_supplied_spec_matches_pin(spec, context)
        deadline = self._deadline(context)
        self._verify_runtime(deadline, "FIXTURE_CLEANUP_UNCERTAIN")
        try:
            receipt = _read_receipt(context, authority)
        except _EvidenceError:
            raise _fail("FIXTURE_CLEANUP_UNCERTAIN") from None
        try:
            presence = {
                kind: self._exists(
                    kind,
                    {
                        "volume": authority.volume_name,
                        "network": authority.network_name,
                        "container": authority.container_name,
                    }[kind],
                    deadline,
                    "FIXTURE_CLEANUP_UNCERTAIN",
                )
                for kind in _KINDS
            }
        except FixtureLifecycleError:
            raise _fail("FIXTURE_CLEANUP_UNCERTAIN") from None
        if any(code not in (0, 1) for code in presence.values()):
            raise _fail("FIXTURE_CLEANUP_UNCERTAIN")
        if not any(code == 0 for code in presence.values()):
            if receipt is not None and receipt.pending is not None:
                # The pending name is proven absent; clear only that intent.
                receipt = receipt.without_pending()
                self._save_receipt(context, receipt)
            self._remove_credentials_safely(context)
            return
        if receipt is None:
            raise _fail("FIXTURE_CLEANUP_UNCERTAIN")
        credentials = self._credentials_for_inspection(context)
        present = {kind: code == 0 for kind, code in presence.items()}
        admitted = {resource.kind: resource for resource in receipt.resources}
        # Validated pending creation intent is authoritative for both v2 and
        # v3 operator receipts; v1 decoding never produces a pending record.
        pending = receipt.pending
        expected_present = set(admitted)
        if pending is not None:
            expected_present.add(pending.kind)
        if any(kind for kind, value in present.items() if value and kind not in expected_present):
            raise _fail("FIXTURE_CLEANUP_UNCERTAIN")
        try:
            if pending is not None:
                if present[pending.kind]:
                    if pending.kind in ("network", "container") and not present["volume"]:
                        raise _EvidenceError("pending predecessor is absent")
                    if pending.kind == "container" and not present["network"]:
                        raise _EvidenceError("pending predecessor is absent")
                    if pending.kind == "container" and credentials is None:
                        raise _EvidenceError("pending container credentials are unavailable")
                    # Persist the exact inspected identity and clear the pending
                    # record before any stop or removal.
                    identifier, _running, _health = self._prove_pending(
                        authority, receipt, credentials, deadline
                    )
                    receipt = receipt.with_resource(_Resource(
                        pending.kind, pending.name, identifier, pending.token
                    ))
                    self._save_receipt(context, receipt)
                else:
                    # The pending name is definitely absent; clear that intent
                    # before any predecessor cleanup.
                    receipt = receipt.without_pending()
                    self._save_receipt(context, receipt)
            if present["container"]:
                container = self._require_resource(receipt, "container")
                self._require_resource(receipt, "network")
                self._require_resource(receipt, "volume")
                _identifier, running = self._prove_complete_topology(
                    authority, receipt, credentials, deadline
                )
                if running:
                    self._stop_container(container.id, context, deadline)
                    _identifier, running = self._prove_complete_topology(
                        authority, receipt, credentials, deadline
                    )
                    if running:
                        raise _VerificationError(
                            "container is still running after the checked stop"
                        )
                self._call_expect(
                    ["container", "rm", container.id],
                    deadline, "FIXTURE_CLEANUP_FAILED",
                )
                self._require_absent("container", authority.container_name, deadline)
            else:
                # A container-free partial state may clean each receipt-proven
                # dependency, but only when no foreign attachment or consumer
                # remains. Absence never authorizes a name- or label-only guess.
                if present["network"]:
                    self._prove_present("network", authority, receipt, credentials, deadline)
                    if self._network_attachments(authority.network_name, deadline):
                        raise _EvidenceError("network has a foreign attachment")
                if present["volume"]:
                    self._prove_present("volume", authority, receipt, credentials, deadline)
                    if self._volume_consumers(authority.volume_name, deadline):
                        raise _EvidenceError("volume has a foreign consumer")
            if present["network"]:
                network = self._require_resource(receipt, "network")
                self._prove_present("network", authority, receipt, credentials, deadline)
                if self._network_attachments(authority.network_name, deadline):
                    raise _EvidenceError("network still has an attachment")
                self._call_expect(
                    ["network", "rm", network.id],
                    deadline, "FIXTURE_CLEANUP_FAILED",
                )
                self._require_absent("network", authority.network_name, deadline)
            if present["volume"]:
                volume = self._require_resource(receipt, "volume")
                self._prove_present("volume", authority, receipt, credentials, deadline)
                if self._volume_consumers(authority.volume_name, deadline):
                    raise _EvidenceError("volume still has a consumer")
                self._call_expect(
                    ["volume", "rm", volume.name],
                    deadline, "FIXTURE_CLEANUP_FAILED",
                )
                self._require_absent("volume", authority.volume_name, deadline)
        except (FixtureLifecycleError, _EvidenceError, _VerificationError):
            raise _fail("FIXTURE_CLEANUP_UNCERTAIN") from None
        self._remove_credentials_safely(context)

    # -- command boundary --------------------------------------------------

    def _call(self, argv: Sequence[str], deadline: float, code: str) -> PodmanResult:
        try:
            return self._runner.run(tuple(argv), deadline=deadline)  # type: ignore[attr-defined]
        except KeyboardInterrupt:
            raise
        except _PodmanTimeout:
            raise _fail("FIXTURE_TIMEOUT") from None
        except _PodmanError:
            raise _fail(code) from None
        except BaseException:
            raise _fail(code) from None

    def _deadline(self, context: FixtureContext) -> float:
        if context.startup_deadline is not None:
            try:
                deadline = float(context.startup_deadline)
            except (TypeError, ValueError):
                raise _fail("FIXTURE_TIMEOUT") from None
            if deadline <= self._clock():
                raise _fail("FIXTURE_TIMEOUT")
            return deadline
        timeout = context.timeout_seconds
        if type(timeout) is not int or not 1 <= timeout <= 3600:
            raise _fail("FIXTURE_CONFIG_INVALID")
        return self._clock() + min(timeout, _MAX_COMMAND_SECONDS)

    def _verify_runtime(self, deadline: float, code: str) -> None:
        version = self._call(["--version"], deadline, code)
        if (
            version.returncode != 0
            or version.stdout.rstrip(b" \t\r\n") != _SUPPORTED_PODMAN_VERSION
        ):
            raise _fail(code)
        result = self._call(
            ["info", "--format", "{{.Host.Security.Rootless}}"], deadline, code
        )
        if result.returncode != 0 or result.stdout.strip() != b"true":
            raise _fail(code)

    def _call_expect(self, argv: Sequence[str], deadline: float, code: str) -> PodmanResult:
        result = self._call(argv, deadline, code)
        if result.returncode != 0:
            raise _fail(code)
        return result

    def _exists(self, kind: str, name: str, deadline: float, code: str) -> int:
        result = self._call([kind, "exists", name], deadline, code)
        return result.returncode

    def _require_absent(self, kind: str, name: str, deadline: float) -> None:
        code = self._exists(kind, name, deadline, "FIXTURE_PROVISION_FAILED")
        if code == 0:
            raise _fail("FIXTURE_PROVISION_FAILED")
        if code != 1:
            raise _fail("FIXTURE_PROVISION_FAILED")

    def _inspect_kind(self, kind: str, name: str, deadline: float, code: str) -> object:
        result = self._call_expect(
            [kind, "inspect", "--format", "json", name], deadline, code
        )
        try:
            entries = _json_list(result.stdout, kind + " inspect")
        except _VerificationError:
            raise _fail(code) from None
        if len(entries) != 1:
            raise _fail(code)
        return entries[0]

    def _image_identity(self, authority: _Authority, deadline: float) -> _ImageIdentity:
        code = "FIXTURE_PROVISION_FAILED"
        result = self._call_expect(
            ["image", "inspect", "--format", "json", authority.image_reference],
            deadline, code,
        )
        try:
            entries = _json_list(result.stdout, "image inspect")
        except _VerificationError:
            raise _fail(code) from None
        if len(entries) != 1 or not isinstance(entries[0], Mapping):
            raise _fail(code)
        entry = entries[0]
        image_id = entry.get("Id")
        if type(image_id) is not str or not _IMAGE_ID.fullmatch(image_id):
            raise _fail(code)
        if entry.get("Digest") != authority.image_digest:
            raise _fail(code)
        if entry.get("Os") != "linux" or entry.get("Architecture") != _platform_architecture():
            raise _fail(code)
        repo_digests = entry.get("RepoDigests")
        if not isinstance(repo_digests, list) or authority.image_reference not in repo_digests:
            raise _fail(code)
        return _ImageIdentity(authority.image_reference, authority.image_digest, image_id)

    def _pending_create(
        self, context: FixtureContext, authority: _Authority, receipt: _Receipt,
        kind: str,
    ) -> _Receipt:
        name = {
            "volume": authority.volume_name,
            "network": authority.network_name,
            "container": authority.container_name,
        }[kind]
        pending = _Pending(kind, name, secrets.token_hex(16))
        receipt = receipt.with_pending(pending)
        self._save_receipt(context, receipt)
        return receipt

    def _create_volume(
        self, context: FixtureContext, authority: _Authority, receipt: _Receipt,
        deadline: float,
    ) -> _Receipt:
        name = authority.volume_name
        self._require_absent("volume", name, deadline)
        receipt = self._pending_create(context, authority, receipt, "volume")
        pending = receipt.pending
        assert pending is not None and pending.kind == "volume"
        argv = ["volume", "create"]
        for key, value in sorted(authority.labels("volume").items()):
            argv.extend(["--label", f"{key}={value}"])
        argv.extend(["--label", f"{_TOKEN_LABEL}={pending.token}"])
        argv.append(name)
        result = self._call_expect(argv, deadline, "FIXTURE_PROVISION_FAILED")
        try:
            observed = self._inspect_kind("volume", name, deadline, "FIXTURE_PROVISION_FAILED")
            identifier = _verify_volume(
                observed, authority, resource_id=None, token=pending.token
            )
            _create_acknowledgement(result.stdout, identifier)
        except (_VerificationError, FixtureLifecycleError):
            raise _fail("FIXTURE_PROVISION_FAILED") from None
        receipt = receipt.with_resource(_Resource("volume", name, name, pending.token))
        self._save_receipt(context, receipt)
        return receipt

    def _create_network(
        self, context: FixtureContext, authority: _Authority, receipt: _Receipt,
        deadline: float,
    ) -> _Receipt:
        name = authority.network_name
        self._require_absent("network", name, deadline)
        receipt = self._pending_create(context, authority, receipt, "network")
        pending = receipt.pending
        assert pending is not None and pending.kind == "network"
        argv = ["network", "create", "--driver", "bridge"]
        for key, value in sorted(authority.labels("network").items()):
            argv.extend(["--label", f"{key}={value}"])
        argv.extend(["--label", f"{_TOKEN_LABEL}={pending.token}"])
        argv.append(name)
        result = self._call_expect(argv, deadline, "FIXTURE_PROVISION_FAILED")
        try:
            observed = self._inspect_kind("network", name, deadline, "FIXTURE_PROVISION_FAILED")
            identifier = _verify_network(
                observed, authority, resource_id=None, token=pending.token
            )
            # Podman 4.9.3 acknowledges network creation with its exact name;
            # typed inspection above binds that name to the receipt identity.
            _create_acknowledgement(result.stdout, name)
        except (_VerificationError, FixtureLifecycleError):
            raise _fail("FIXTURE_PROVISION_FAILED") from None
        receipt = receipt.with_resource(
            _Resource("network", name, identifier, pending.token)
        )
        self._save_receipt(context, receipt)
        return receipt

    def _create_container(
        self, context: FixtureContext, authority: _Authority, receipt: _Receipt,
        deadline: float, credentials: _Credentials,
    ) -> _Receipt:
        name = authority.container_name
        self._require_absent("container", name, deadline)
        receipt = self._pending_create(context, authority, receipt, "container")
        pending = receipt.pending
        assert pending is not None and pending.kind == "container"
        argv = [
            "create", "--name", name, "--pull=never", "--image-volume=ignore",
            "--network", authority.network_name,
            "--volume", f"{authority.volume_name}:{authority.volume_target}",
            "--env-file", str(_scratch_directory(context) / _ENV_FILE),
        ]
        for key, value in sorted(authority.labels("container").items()):
            argv.extend(["--label", f"{key}={value}"])
        argv.extend(["--label", f"{_TOKEN_LABEL}={pending.token}"])
        for env_name, env_value in authority.non_secret_environment:
            argv.extend(["--env", f"{env_name}={env_value}"])
        for variable, host_port, container_port in authority.ports:
            argv.extend(
                ["--publish", f"127.0.0.1:{host_port}:{container_port}/tcp"]
            )
        # Podman 4.9.3 stores a JSON array string as one shell-form element.
        # Its compatible exec-form spelling is "CMD <argv...>"; the typed
        # inspection below still requires the exact reviewed argv list.
        argv.extend([
            "--health-cmd", " ".join(authority.health_argv),
            "--health-interval", f"{authority.health_interval}s",
            "--health-timeout", f"{authority.health_timeout}s",
            "--health-retries", str(authority.health_retries),
            "--health-start-period", f"{authority.health_start_period}s",
            "--security-opt", "no-new-privileges",
            "--restart=no",
            "--ipc=private",
            receipt.image.image_id,
        ])
        result = self._call_expect(argv, deadline, "FIXTURE_PROVISION_FAILED")
        try:
            observed = self._inspect_kind(
                "container", name, deadline, "FIXTURE_PROVISION_FAILED"
            )
            identifier, _running, _health = _verify_container(
                observed, authority, receipt.image,
                credentials=credentials, resource_id=None, token=pending.token,
            )
            if self._network_attachments(authority.network_name, deadline) != (identifier,):
                raise _VerificationError("network attachment does not match")
            if self._volume_consumers(authority.volume_name, deadline) != (identifier,):
                raise _VerificationError("volume consumer does not match")
            _create_acknowledgement(result.stdout, identifier)
        except (_VerificationError, FixtureLifecycleError):
            raise _fail("FIXTURE_PROVISION_FAILED") from None
        receipt = receipt.with_resource(
            _Resource("container", name, identifier, pending.token)
        )
        self._save_receipt(context, receipt)
        return receipt

    def _start_container(
        self, authority: _Authority, receipt: _Receipt, deadline: float
    ) -> None:
        container = self._require_resource(receipt, "container")
        self._call_expect(
            ["start", container.id], deadline, "FIXTURE_PROVISION_FAILED"
        )

    def _stop_container(
        self, container_id: str, context: FixtureContext, deadline: float
    ) -> None:
        timeout = max(1, min(context.timeout_seconds, _MAX_STOP_SECONDS))
        self._call_expect(
            ["stop", "--time", str(timeout), container_id],
            deadline, "FIXTURE_CLEANUP_FAILED",
        )

    def _network_attachments(self, network: str, deadline: float) -> tuple[str, ...]:
        result = self._call_expect(
            ["ps", "-a", "--filter", f"network={network}", "--format", "json"],
            deadline, "FIXTURE_CLEANUP_UNCERTAIN",
        )
        return self._parse_ids(result.stdout, "network attachment")

    def _volume_consumers(self, volume: str, deadline: float) -> tuple[str, ...]:
        result = self._call_expect(
            ["ps", "-a", "--filter", f"volume={volume}", "--format", "json"],
            deadline, "FIXTURE_CLEANUP_UNCERTAIN",
        )
        return self._parse_ids(result.stdout, "volume consumer")

    @staticmethod
    def _parse_ids(payload: bytes, label: str) -> tuple[str, ...]:
        entries = _json_list(payload, label)
        identifiers: list[str] = []
        for entry in entries:
            if not isinstance(entry, Mapping):
                raise _EvidenceError(label + " evidence is malformed")
            identifier = entry.get("Id")
            if type(identifier) is not str or not _HEX_ID.fullmatch(identifier):
                raise _EvidenceError(label + " evidence is malformed")
            identifiers.append(identifier)
        if len(set(identifiers)) != len(identifiers):
            raise _EvidenceError(label + " evidence is duplicated")
        return tuple(identifiers)

    def _prove_complete_topology(
        self, authority: _Authority, receipt: _Receipt,
        credentials: _Credentials | None, deadline: float,
    ) -> tuple[str, bool]:
        """Require the full receipt-matched owned topology at one boundary."""
        container = self._require_resource(receipt, "container")
        self._require_resource(receipt, "network")
        self._require_resource(receipt, "volume")
        identifier, running, _health = self._prove_resource(
            "container", authority, container, receipt.image, credentials, deadline
        )
        self._prove_present("network", authority, receipt, credentials, deadline)
        if self._network_attachments(authority.network_name, deadline) != (container.id,):
            raise _EvidenceError("network attachment does not match")
        self._prove_present("volume", authority, receipt, credentials, deadline)
        if self._volume_consumers(authority.volume_name, deadline) != (container.id,):
            raise _EvidenceError("volume consumer does not match")
        return identifier, running

    def _prove_resource(
        self, kind: str, authority: _Authority, resource: _Resource,
        image: _ImageIdentity, credentials: _Credentials | None, deadline: float,
    ) -> tuple[str, bool, str | None]:
        observed = self._inspect_kind(
            kind,
            {
                "container": authority.container_name,
                "network": authority.network_name,
                "volume": authority.volume_name,
            }[kind],
            deadline,
            "FIXTURE_CLEANUP_UNCERTAIN",
        )
        token = resource.token or None
        if kind == "container":
            identifier, running, health = _verify_container(
                observed, authority, image,
                credentials=credentials, resource_id=resource.id, token=token,
            )
            return identifier, running, health
        if kind == "network":
            return _verify_network(
                observed, authority, resource_id=resource.id, token=token
            ), False, None
        if kind == "volume":
            return _verify_volume(
                observed, authority, resource_id=resource.id, token=token
            ), False, None
        raise _EvidenceError("resource kind is invalid")

    def _prove_pending(
        self, authority: _Authority, receipt: _Receipt,
        credentials: _Credentials | None, deadline: float,
    ) -> tuple[str, bool, str | None]:
        pending = receipt.pending
        if pending is None:
            raise _EvidenceError("pending creation is absent")
        observed = self._inspect_kind(
            pending.kind,
            {
                "container": authority.container_name,
                "network": authority.network_name,
                "volume": authority.volume_name,
            }[pending.kind],
            deadline,
            "FIXTURE_CLEANUP_UNCERTAIN",
        )
        if pending.kind == "container":
            if credentials is None:
                raise _EvidenceError("pending container credentials are unavailable")
            return _verify_container(
                observed, authority, receipt.image,
                credentials=credentials, resource_id=None, token=pending.token,
            )
        if pending.kind == "network":
            return _verify_network(
                observed, authority, resource_id=None, token=pending.token
            ), False, None
        if pending.kind == "volume":
            return _verify_volume(
                observed, authority, resource_id=None, token=pending.token
            ), False, None
        raise _EvidenceError("resource kind is invalid")

    def _prove_present(
        self, kind: str, authority: _Authority, receipt: _Receipt,
        credentials: _Credentials | None, deadline: float,
    ) -> str:
        resource = self._require_resource(receipt, kind)
        identifier, _running, _health = self._prove_resource(
            kind, authority, resource, receipt.image, credentials, deadline
        )
        return identifier

    # -- private evidence --------------------------------------------------

    def _verify_scratch(self, context: FixtureContext) -> None:
        try:
            present = _scratch_present(context)
        except _EvidenceError:
            raise _fail("FIXTURE_CONFIG_INVALID") from None
        if not present:
            raise _fail("FIXTURE_CONFIG_INVALID")

    def _create_credentials(self, context: FixtureContext, credentials: _Credentials) -> None:
        try:
            _create_credentials(context, credentials)
        except _EvidenceError:
            raise _fail("FIXTURE_PROVISION_FAILED") from None

    def _save_receipt(self, context: FixtureContext, receipt: _Receipt) -> None:
        try:
            self._receipt_sink(context, receipt)
        except _EvidenceError:
            raise _fail("FIXTURE_RECORD_INVALID") from None

    def _read_credentials(self, context: FixtureContext) -> _Credentials:
        try:
            return _read_credentials(context)
        except _EvidenceError:
            raise _fail("FIXTURE_IDENTITY_MISMATCH") from None

    @staticmethod
    def _credentials_for_inspection(context: FixtureContext) -> _Credentials | None:
        # Resource identity does not depend on the live secret. The credentials
        # are used only when comparing effective environment values.
        try:
            return _read_credentials(context)
        except _EvidenceError:
            return None

    @staticmethod
    def _require_resource(receipt: _Receipt, kind: str) -> _Resource:
        resource = receipt.resource(kind)
        if resource is None:
            raise _fail("FIXTURE_IDENTITY_MISMATCH")
        return resource

    def _verify_handle(
        self, handle: FixtureHandle, authority: _Authority, receipt: _Receipt
    ) -> None:
        if (
            type(handle) is not FixtureHandle
            or handle.provider != _PROVIDER
            or handle.fixture_id != authority.fixture_id
            or handle.instance_id != authority.instance_id
            or handle.ownership is not authority.ownership
            or type(handle.resource_ids) is not tuple
        ):
            raise _fail("FIXTURE_IDENTITY_MISMATCH")
        expected = tuple(
            self._require_resource(receipt, kind).id
            for kind in ("container", "network", "volume")
        )
        if handle.resource_ids != expected:
            raise _fail("FIXTURE_IDENTITY_MISMATCH")

    def _resolve_exports(
        self, receipt: _Receipt, credentials: _Credentials, authority: _Authority
    ) -> dict[str, str]:
        values: dict[str, str] = {}
        for entry in receipt.exports:
            values[entry.name] = _resolve_export_value(
                entry.reference, credentials, authority
            )
        return values

    def _remove_credentials_safely(self, context: FixtureContext) -> None:
        try:
            _remove_credentials(context)
        except _EvidenceError:
            raise _fail("FIXTURE_CLEANUP_UNCERTAIN") from None


# ---------------------------------------------------------------------------
# Credential and receipt resolution helpers
# ---------------------------------------------------------------------------


def _generate_credentials() -> _Credentials:
    for _attempt in range(16):
        access = "CG" + secrets.token_hex(16)
        secret = secrets.token_hex(32)
        if (
            access not in (_PLACEHOLDER_ACCESS, _PLACEHOLDER_SECRET)
            and secret not in (_PLACEHOLDER_ACCESS, _PLACEHOLDER_SECRET)
            and access != secret
        ):
            return _Credentials(access, secret)
    raise _fail("FIXTURE_CONFIG_INVALID")


def _validate_generated_credentials(credentials: object) -> None:
    if not isinstance(credentials, _Credentials):
        raise _fail("FIXTURE_CONFIG_INVALID")
    if (
        not _ACCESS_KEY.fullmatch(credentials.access_key)
        or not credentials.secret_key
        or _has_workspace_placeholder(credentials.access_key)
        or _has_workspace_placeholder(credentials.secret_key)
    ):
        raise _fail("FIXTURE_CONFIG_INVALID")


def _resolve_reference_value(
    reference: _Reference, credentials: _Credentials, namespace: str
) -> str:
    if reference.kind == "literal":
        return reference.value
    if reference.kind == "namespace":
        return namespace
    if reference.kind == "generated":
        if reference.name not in _CREDENTIAL_NAMES:
            raise _EvidenceError("receipt references an unknown credential")
        return credentials.values()[reference.name]
    raise _EvidenceError("receipt endpoint reference cannot be resolved here")


def _resolve_export_value(
    reference: _Reference, credentials: _Credentials, authority: _Authority
) -> str:
    if reference.kind == "endpoint":
        return _port_endpoint(authority, reference.name)
    return _resolve_reference_value(reference, credentials, authority.namespace)


def _expected_export_values(
    receipt: _Receipt, readiness_values: Mapping[str, str], namespace: str
) -> dict[str, str]:
    by_reference = {
        receipt.readiness.endpoint: readiness_values["endpoint"],
        receipt.readiness.region: readiness_values["region"],
        receipt.readiness.access_key: readiness_values["access_key"],
        receipt.readiness.secret_key: readiness_values["secret_key"],
        _Reference("namespace"): namespace,
    }
    return {entry.name: by_reference[entry.reference] for entry in receipt.exports}


def _port_endpoint(authority: _Authority, variable: str) -> str:
    for name, host_port, _container_port in authority.ports:
        if name == variable:
            return f"http://127.0.0.1:{host_port}"
    raise _EvidenceError("receipt references an unknown port")


def _resolve_readiness_with_binding(
    plan: _ReadinessPlan, credentials: _Credentials, authority: _Authority
) -> dict[str, str]:
    def resolve(reference: _Reference) -> str:
        if reference.kind == "endpoint":
            return _port_endpoint(authority, reference.name)
        return _resolve_reference_value(reference, credentials, authority.namespace)

    return {
        "endpoint": resolve(plan.endpoint),
        "region": resolve(plan.region),
        "access_key": resolve(plan.access_key),
        "secret_key": resolve(plan.secret_key),
    }
