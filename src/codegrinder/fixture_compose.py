"""Constrained Compose compilation and per-instance binding allocation.

Only exact reviewed Compose bytes from a trusted Git blob are admitted. The
compiler parses a deliberately small YAML subset without constructing YAML
objects and applies the fixed RustFS policy. The allocator derives symbolic
resources and one loopback host port per declared variable. Neither component
starts a container, invokes Podman, or resolves ambient variables.
"""
from __future__ import annotations

import re
import socket
from collections.abc import Callable, Mapping, Sequence
import yaml
from yaml.events import (
    AliasEvent,
    DocumentEndEvent,
    DocumentStartEvent,
    MappingEndEvent,
    MappingStartEvent,
    ScalarEvent,
    SequenceEndEvent,
    SequenceStartEvent,
    StreamEndEvent,
    StreamStartEvent,
)
from yaml.nodes import MappingNode, Node, ScalarNode, SequenceNode

from .fixture_attestation import (
    AttestationError,
    BindingRequest,
    TopologyRequest,
    canonical_digest,
    validate_binding,
    validate_topology,
)
from .fixture_source import (
    MAX_BLOB_BYTES,
    FixtureSourceError,
    read_trusted_blob,
    validate_source_pin,
)
from .fixture_spec import FixtureSpec

_PURPOSE = "WORKFLOW"
_PURPOSES = frozenset({_PURPOSE, "STANDALONE_CHECK", "STANDALONE_START"})
_SAFE_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,255}")
_INSTANCE = re.compile(r"[0-9a-f]{32}")
_ENV_NAME = re.compile(r"[A-Z_][A-Z0-9_]*")
_PORT = re.compile(
    r"127\.0\.0\.1:\$\{([A-Z_][A-Z0-9_]*)(?::-([1-9][0-9]{0,4}))?\}:([1-9][0-9]{0,4})"
)
_DURATION = re.compile(r"([1-9][0-9]*)s")
_DECIMAL = re.compile(r"0|[1-9][0-9]*")

_MAX_EVENTS = 4096
_MAX_DEPTH = 16

_STR_TAG = "tag:yaml.org,2002:str"
_INT_TAG = "tag:yaml.org,2002:int"
_NULL_TAG = "tag:yaml.org,2002:null"
_ALLOWED_TAGS = frozenset({_STR_TAG, _INT_TAG, _NULL_TAG})

_SERVICE = "rustfs"
_VOLUME_LABEL = "rustfs-data"
_VOLUME_TARGET = "/data/rustfs0"
_MOUNT = _VOLUME_LABEL + ":" + _VOLUME_TARGET
_SOURCE_IMAGE = (
    "rustfs/rustfs:1.0.7"
    "@sha256:69bd3c4d8d79b74723bfd68c9fbd9085155d4d4b44a5a136d87502f3075cc68c"
)
_CANONICAL_IMAGE = (
    "docker.io/rustfs/rustfs"
    "@sha256:69bd3c4d8d79b74723bfd68c9fbd9085155d4d4b44a5a136d87502f3075cc68c"
)
_IMAGES = frozenset({_SOURCE_IMAGE, "docker.io/" + _SOURCE_IMAGE})
_SECURITY_OPT = "no-new-privileges:true"
_RESTART = "no"
_HEALTH_ARGV = ("CMD", "curl", "-f", "http://127.0.0.1:9000/health")
_ACCESS_VALUE = "${RUSTFS_ACCESS_KEY}"
_ACCESS_FALLBACK = "${RUSTFS_ACCESS_KEY:-quervant-test-access}"
_SECRET_VALUE = "${RUSTFS_SECRET_KEY}"
_SECRET_FALLBACK = "${RUSTFS_SECRET_KEY:-quervant-test-secret}"
_NON_SECRET_ENVIRONMENT = {
    "RUSTFS_ADDRESS": "0.0.0.0:9000",
    "RUSTFS_CONSOLE_ADDRESS": "0.0.0.0:9001",
    "RUSTFS_CONSOLE_ENABLE": "true",
    "RUSTFS_OBS_LOGGER_LEVEL": "warn",
    "RUSTFS_VOLUMES": "/data/rustfs0",
}
_CREDENTIAL_NAMES = ("RUSTFS_ACCESS_KEY", "RUSTFS_SECRET_KEY")
_ENVIRONMENT_NAMES = frozenset(_NON_SECRET_ENVIRONMENT) | frozenset(_CREDENTIAL_NAMES)

PortSupplier = Callable[[tuple[str, ...]], Sequence[int]]


def _fail(detail: str) -> AttestationError:
    return AttestationError(detail)


# -- YAML event pre-scan ----------------------------------------------------

def _scan_document(text: str) -> None:
    """Bound and filter the YAML event stream before composing a node tree."""
    count = 0
    depth = 0
    documents = 0
    content = False
    try:
        for event in yaml.parse(text, Loader=yaml.SafeLoader):
            count += 1
            if count > _MAX_EVENTS:
                raise _fail("trusted Compose document exceeds its event bound")
            if isinstance(event, DocumentStartEvent):
                documents += 1
                if documents > 1:
                    raise _fail("trusted Compose document must contain exactly one document")
                content = False
                continue
            if isinstance(event, DocumentEndEvent):
                if not content:
                    raise _fail("trusted Compose document is empty")
                content = False
                continue
            if isinstance(event, (StreamStartEvent, StreamEndEvent)):
                continue
            if isinstance(event, AliasEvent):
                raise _fail("trusted Compose document contains a YAML alias")
            if getattr(event, "anchor", None) is not None:
                raise _fail("trusted Compose document contains a YAML anchor")
            if getattr(event, "tag", None) is not None:
                raise _fail("trusted Compose document contains an explicit YAML tag")
            if isinstance(event, (MappingStartEvent, SequenceStartEvent)):
                depth += 1
                if depth > _MAX_DEPTH:
                    raise _fail("trusted Compose document exceeds its nesting bound")
            elif isinstance(event, (MappingEndEvent, SequenceEndEvent)):
                if depth <= 0:
                    raise _fail("trusted Compose document could not be parsed")
                depth -= 1
            elif isinstance(event, ScalarEvent):
                if event.value == "<<":
                    raise _fail("trusted Compose document contains a merge key")
            else:
                raise _fail("trusted Compose document could not be parsed")
            content = True
    except AttestationError:
        raise
    except (yaml.YAMLError, RecursionError, ValueError, UnicodeError):
        raise _fail("trusted Compose document could not be parsed") from None
    if documents != 1 or depth != 0:
        raise _fail("trusted Compose document must contain exactly one document")


# -- node-only YAML tree ----------------------------------------------------

def _check_node(node: Node, depth: int = 0) -> None:
    """Reject unsupported tags, non-string keys and duplicate keys at any depth."""
    if depth > _MAX_DEPTH:
        raise _fail("trusted Compose document exceeds its nesting bound")
    if isinstance(node, ScalarNode):
        if node.tag not in _ALLOWED_TAGS:
            raise _fail("trusted Compose document contains an unsupported scalar type")
        return
    if isinstance(node, SequenceNode):
        for child in node.value:
            _check_node(child, depth + 1)
        return
    if isinstance(node, MappingNode):
        seen: set[str] = set()
        for key, value in node.value:
            if not isinstance(key, ScalarNode) or key.tag != _STR_TAG:
                raise _fail("trusted Compose document contains a non-string mapping key")
            if key.value in seen:
                raise _fail("trusted Compose document contains a duplicate mapping key")
            seen.add(key.value)
            _check_node(value, depth + 1)
        return
    raise _fail("trusted Compose document could not be parsed")


def _compose(text: str) -> Node:
    try:
        node = yaml.compose(text, Loader=yaml.SafeLoader)
    except (yaml.YAMLError, RecursionError, ValueError, UnicodeError):
        raise _fail("trusted Compose document could not be parsed") from None
    if node is None:
        raise _fail("trusted Compose document is empty")
    try:
        _check_node(node)
    except RecursionError:
        raise _fail("trusted Compose document exceeds its nesting bound") from None
    return node


def _mapping(node: Node, label: str) -> dict[str, Node]:
    if not isinstance(node, MappingNode):
        raise _fail(label + " must be a mapping")
    result: dict[str, Node] = {}
    for key, value in node.value:
        if not isinstance(key, ScalarNode) or key.tag != _STR_TAG:
            raise _fail("trusted Compose document contains a non-string mapping key")
        if key.value in result:
            raise _fail("trusted Compose document contains a duplicate mapping key")
        result[key.value] = value
    return result


def _sequence(node: Node, label: str) -> list[Node]:
    if not isinstance(node, SequenceNode):
        raise _fail(label + " must be a sequence")
    return list(node.value)


def _string(node: Node, label: str) -> str:
    if not isinstance(node, ScalarNode) or node.tag != _STR_TAG:
        raise _fail(label + " must be a string")
    return node.value


def _bounded_decimal(text: str, label: str, low: int, high: int) -> int:
    if len(text) > len(str(high)):
        raise _fail(label + " is outside its bound")
    value = int(text)
    if not low <= value <= high:
        raise _fail(label + " is outside its bound")
    return value


def _integer(node: Node, label: str, low: int, high: int) -> int:
    if not isinstance(node, ScalarNode) or node.tag != _INT_TAG:
        raise _fail(label + " must be an integer")
    if not _DECIMAL.fullmatch(node.value):
        raise _fail(label + " must be a decimal integer")
    return _bounded_decimal(node.value, label, low, high)


def _null_or_empty_mapping(node: Node, label: str) -> None:
    if isinstance(node, ScalarNode) and node.tag == _NULL_TAG:
        return
    if isinstance(node, MappingNode) and not node.value:
        return
    raise _fail(label + " must be null or an empty mapping")


# -- fixed fixture declaration policy --------------------------------------

def _validate_declaration(spec: object) -> tuple[str, dict[str, int], dict[str, str]]:
    if not isinstance(spec, FixtureSpec) or spec.provider != "podman-compose":
        raise _fail("fixture declaration does not select the owned Compose provider")
    settings = spec.settings
    if not isinstance(settings, Mapping):
        raise _fail("fixture Compose settings are invalid")
    if set(settings) != {"compose_file", "service", "ports", "generated_env"}:
        raise _fail("fixture Compose settings are invalid")
    compose_file = settings["compose_file"]
    if not isinstance(compose_file, str) or not compose_file:
        raise _fail("fixture Compose file is invalid")
    if settings["service"] != _SERVICE:
        raise _fail("fixture Compose service is not the reviewed RustFS service")
    ports = settings["ports"]
    if not isinstance(ports, Mapping):
        raise _fail("fixture Compose ports are invalid")
    checked_ports = dict(ports)
    if checked_ports != {"RUSTFS_PORT": 9000, "RUSTFS_CONSOLE_PORT": 9001}:
        raise _fail("fixture Compose ports are not the reviewed RustFS listeners")
    generated = settings["generated_env"]
    if not isinstance(generated, Mapping):
        raise _fail("fixture generated environment is invalid")
    checked_generated = dict(generated)
    if checked_generated != {
        "RUSTFS_ACCESS_KEY": "access-key",
        "RUSTFS_SECRET_KEY": "random-secret",
    }:
        raise _fail("fixture generated environment is not the reviewed credential pair")
    return compose_file, checked_ports, checked_generated


def _validate_identity(spec: FixtureSpec, operation_id: object, fixture_id: object,
                       instance_id: object, purpose: object) -> str:
    if not isinstance(fixture_id, str) or fixture_id != spec.fixture_id:
        raise _fail("fixture identity does not match the declared fixture")
    if not isinstance(operation_id, str) or not _SAFE_TOKEN.fullmatch(operation_id):
        raise _fail("operation identity is invalid")
    if not isinstance(instance_id, str) or not _INSTANCE.fullmatch(instance_id):
        raise _fail("instance identity is invalid")
    if not isinstance(purpose, str) or purpose not in _PURPOSES:
        raise _fail("operation purpose is invalid")
    return instance_id


# -- trusted source boundary ------------------------------------------------

def _decode_source(content: bytes) -> str:
    if not 1 <= len(content) <= MAX_BLOB_BYTES:
        raise _fail("trusted Compose source is empty or exceeds its size bound")
    try:
        return content.decode("utf-8", "strict")
    except UnicodeDecodeError:
        raise _fail("trusted Compose source is not valid UTF-8") from None


def _read_source(request: TopologyRequest, compose_file: str) -> tuple[str, str]:
    try:
        blob = read_trusted_blob(request.selection, compose_file)
    except FixtureSourceError:
        raise _fail("trusted Compose source is unavailable") from None
    if not isinstance(request.source_pin, Mapping) or blob.pin() != dict(request.source_pin):
        raise _fail("trusted Compose source pin does not match the admitted source")
    expected_snapshot = {
        "name": blob.content_sha256 + ".blob",
        "size": blob.size,
        "content_sha256": blob.content_sha256,
    }
    if not isinstance(request.snapshot, Mapping) or dict(request.snapshot) != expected_snapshot:
        raise _fail("trusted Compose snapshot does not match the admitted source")
    return _decode_source(blob.content), blob.content_sha256


# -- Compose policy ---------------------------------------------------------

def _compile_ports(node: Node, declared: Mapping[str, int]) -> list[dict[str, object]]:
    items = _sequence(node, "service ports")
    if len(items) != 2:
        raise _fail("service ports must contain exactly the two reviewed listeners")
    parsed: list[tuple[str, int]] = []
    seen: set[str] = set()
    for item in items:
        text = _string(item, "service port")
        match = _PORT.fullmatch(text)
        if match is None:
            raise _fail("service port is not an exact loopback variable mapping")
        variable, default, target_text = match.groups()
        if variable in seen:
            raise _fail("service port variable is duplicated")
        seen.add(variable)
        target = int(target_text)
        if variable not in declared or target != declared[variable]:
            raise _fail("service port variable or target is not declared")
        if default is not None and int(default) != target:
            raise _fail("service port fallback does not equal the declared target")
        parsed.append((variable, target))
    if seen != set(declared):
        raise _fail("service ports do not declare exactly the configured variables")
    return [
        {"variable": variable, "container_port": target, "host_ip": "127.0.0.1", "protocol": "tcp"}
        for variable, target in sorted(parsed)
    ]


def _parse_environment(node: Node) -> dict[str, str]:
    entries: dict[str, str] = {}
    if isinstance(node, MappingNode):
        for name, value in _mapping(node, "service environment").items():
            if not _ENV_NAME.fullmatch(name):
                raise _fail("service environment name is invalid")
            entries[name] = _string(value, "service environment value")
        return entries
    for item in _sequence(node, "service environment"):
        raw = _string(item, "service environment entry")
        if "=" not in raw:
            raise _fail("service environment entry must contain an equals sign")
        name, value = raw.split("=", 1)
        if not _ENV_NAME.fullmatch(name):
            raise _fail("service environment name is invalid")
        if name in entries:
            raise _fail("service environment name is duplicated")
        entries[name] = value
    return entries


def _compile_environment(node: Node) -> list[dict[str, str]]:
    entries = _parse_environment(node)
    if set(entries) != _ENVIRONMENT_NAMES:
        raise _fail("service environment does not match the reviewed RustFS settings")
    for name, expected in _NON_SECRET_ENVIRONMENT.items():
        if entries[name] != expected:
            raise _fail("service environment value is not the reviewed RustFS setting")
    if entries["RUSTFS_ACCESS_KEY"] not in {_ACCESS_VALUE, _ACCESS_FALLBACK}:
        raise _fail("service access-key expression is not an admitted typed slot")
    if entries["RUSTFS_SECRET_KEY"] not in {_SECRET_VALUE, _SECRET_FALLBACK}:
        raise _fail("service secret-key expression is not an admitted typed slot")
    return [
        {"name": name, "value": entries[name]}
        for name in sorted(_NON_SECRET_ENVIRONMENT)
    ]


def _duration(node: Node, label: str, low: int, high: int) -> int:
    text = _string(node, label)
    match = _DURATION.fullmatch(text)
    if match is None:
        raise _fail(label + " must be decimal whole seconds")
    return _bounded_decimal(match.group(1), label, low, high)


def _compile_healthcheck(node: Node) -> dict[str, object]:
    health = _mapping(node, "service healthcheck")
    if set(health) != {"test", "interval", "timeout", "retries", "start_period"}:
        raise _fail("service healthcheck has an invalid field set")
    argv = [_string(item, "healthcheck argument") for item in _sequence(health["test"], "healthcheck test")]
    if tuple(argv) != _HEALTH_ARGV:
        raise _fail("healthcheck test is not the reviewed exec probe")
    retries = _integer(health["retries"], "healthcheck retries", 1, 100)
    return {
        "argv": argv,
        "interval_seconds": _duration(health["interval"], "healthcheck interval", 1, 3600),
        "timeout_seconds": _duration(health["timeout"], "healthcheck timeout", 1, 300),
        "retries": retries,
        "start_period_seconds": _duration(health["start_period"], "healthcheck start period", 1, 3600),
    }


def _compile_topology(
    text: str,
    *,
    spec: FixtureSpec,
    instance_id: str,
    source_sha256: str,
    generated: Mapping[str, str],
    declared_ports: Mapping[str, int],
) -> dict:
    _scan_document(text)
    root = _mapping(_compose(text), "trusted Compose document")
    if set(root) != {"services", "volumes"}:
        raise _fail("trusted Compose document has an invalid top-level field set")
    services = _mapping(root["services"], "services")
    if set(services) != {_SERVICE}:
        raise _fail("services must contain exactly the reviewed RustFS service")
    service = _mapping(services[_SERVICE], "RustFS service")
    if set(service) != {
        "image", "security_opt", "ports", "environment", "volumes", "healthcheck", "restart",
    }:
        raise _fail("RustFS service has an unsupported field")
    image = _string(service["image"], "service image")
    if image not in _IMAGES:
        raise _fail("service image is not the reviewed digest-pinned RustFS image")
    security = [_string(item, "security option") for item in _sequence(service["security_opt"], "security_opt")]
    if security != [_SECURITY_OPT]:
        raise _fail("service security policy is not no-new-privileges")
    ports = _compile_ports(service["ports"], declared_ports)
    environment = _compile_environment(service["environment"])
    mounts = [_string(item, "service volume") for item in _sequence(service["volumes"], "service volumes")]
    if mounts != [_MOUNT]:
        raise _fail("service volume is not the reviewed named RustFS mount")
    volumes = _mapping(root["volumes"], "volumes")
    if set(volumes) != {_VOLUME_LABEL}:
        raise _fail("volumes must declare exactly the reviewed named volume")
    _null_or_empty_mapping(volumes[_VOLUME_LABEL], "named volume declaration")
    healthcheck = _compile_healthcheck(service["healthcheck"])
    restart = _string(service["restart"], "service restart")
    if restart != _RESTART:
        raise _fail("service restart is not disabled")

    volume_source = f"cg-{instance_id}-{_VOLUME_LABEL}"
    network = f"cg-{instance_id}-net"
    topology = {
        "version": 1,
        "source_content_sha256": source_sha256,
        "service": _SERVICE,
        "image": _CANONICAL_IMAGE,
        "ports": ports,
        "volume": {"source": volume_source, "target": _VOLUME_TARGET},
        "network": network,
        "environment": environment,
        "secret_slots": [
            {"name": name, "slot": generated[name]} for name in sorted(generated)
        ],
        "healthcheck": healthcheck,
        "no_new_privileges": True,
        "restart_disabled": True,
    }
    return validate_topology(topology, spec=spec, source_sha256=source_sha256)


class RestrictedComposeCompiler:
    """Deterministic compiler for the exact reviewed RustFS Compose subset."""

    def attest(self, request: TopologyRequest) -> Mapping[str, object]:
        if not isinstance(request, TopologyRequest):
            raise _fail("trusted topology request is invalid")
        compose_file, _ports, generated = _validate_declaration(request.spec)
        instance_id = _validate_identity(
            request.spec, request.operation_id, request.fixture_id,
            request.instance_id, request.purpose,
        )
        text, source_sha256 = _read_source(request, compose_file)
        return _compile_topology(
            text, spec=request.spec, instance_id=instance_id,
            source_sha256=source_sha256, generated=generated,
            declared_ports=_ports,
        )


# -- binding allocation -----------------------------------------------------

def _allocator_topology_problem(topology: Mapping[str, object], spec: FixtureSpec,
                                instance_id: str) -> str | None:
    try:
        _compose_file, _ports, generated = _validate_declaration(spec)
    except AttestationError as exc:
        return exc.detail
    if topology.get("service") != _SERVICE:
        return "symbolic topology service is not the reviewed RustFS service"
    if topology.get("image") != _CANONICAL_IMAGE:
        return "symbolic topology image is not the reviewed RustFS image"
    if topology.get("environment") != [
        {"name": name, "value": value} for name, value in sorted(_NON_SECRET_ENVIRONMENT.items())
    ]:
        return "symbolic topology environment is not the reviewed RustFS settings"
    if topology.get("secret_slots") != [
        {"name": name, "slot": generated[name]} for name in sorted(generated)
    ]:
        return "symbolic topology secret slots are not the reviewed typed slots"
    healthcheck = topology.get("healthcheck")
    if not isinstance(healthcheck, Mapping) or healthcheck.get("argv") != list(_HEALTH_ARGV):
        return "symbolic topology healthcheck is not the reviewed exec probe"
    if topology.get("volume") != {
        "source": f"cg-{instance_id}-{_VOLUME_LABEL}", "target": _VOLUME_TARGET,
    }:
        return "symbolic topology volume name is not derived from the instance"
    if topology.get("network") != f"cg-{instance_id}-net":
        return "symbolic topology network name is not derived from the instance"
    if topology.get("no_new_privileges") is not True or topology.get("restart_disabled") is not True:
        return "symbolic topology security or restart policy is not admitted"
    return None


def _bind_loopback_ports(count: int) -> list[int]:
    sockets: list[socket.socket] = []
    try:
        for _ in range(count):
            candidate = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sockets.append(candidate)
            candidate.bind(("127.0.0.1", 0))
        ports = [int(candidate.getsockname()[1]) for candidate in sockets]
    finally:
        for candidate in sockets:
            try:
                candidate.close()
            except OSError:
                pass
    if len(set(ports)) != len(ports) or any(not 1 <= port <= 65535 for port in ports):
        raise OSError("loopback candidate ports are not unique or in range")
    return ports


class TrustedBindingAllocator:
    """Allocate non-secret per-instance host ports and symbolic resource names.

    A port supplier is accepted only so tests can inject deterministic values.
    The returned ports are candidates: the OS does not reserve them after this
    call, so runtime collision handling remains a FIXTURE-03-D obligation.
    """

    def __init__(self, port_supplier: PortSupplier | None = None) -> None:
        self._port_supplier = port_supplier

    def _supplied_ports(self, variables: tuple[str, ...]) -> list[int]:
        if self._port_supplier is None:
            for _attempt in range(3):
                try:
                    return _bind_loopback_ports(len(variables))
                except OSError:
                    continue
            raise _fail("loopback host-port allocation failed")
        try:
            supplied = self._port_supplier(variables)
        except Exception:
            raise _fail("injected host-port supplier failed") from None
        if isinstance(supplied, (str, bytes)) or not isinstance(supplied, Sequence):
            raise _fail("injected host-port supplier returned an invalid sequence")
        if len(supplied) != len(variables):
            raise _fail("injected host-port supplier returned the wrong count")
        ports: list[int] = []
        for value in supplied:
            if type(value) is not int or not 1 <= value <= 65535:
                raise _fail("injected host-port supplier returned an invalid port")
            ports.append(value)
        if len(set(ports)) != len(ports):
            raise _fail("injected host-port supplier returned duplicate ports")
        return ports

    def allocate(self, request: BindingRequest) -> Mapping[str, object]:
        if not isinstance(request, BindingRequest):
            raise _fail("binding request is invalid")
        _compose_file, _ports, _generated = _validate_declaration(request.spec)
        instance_id = _validate_identity(
            request.spec, request.operation_id, request.fixture_id,
            request.instance_id, request.purpose,
        )
        if not isinstance(request.source_pin, Mapping):
            raise _fail("binding source pin is invalid")
        try:
            source_pin = validate_source_pin(dict(request.source_pin))
        except FixtureSourceError:
            raise _fail("binding source pin is invalid") from None
        topology = validate_topology(
            request.topology,
            spec=request.spec,
            source_sha256=source_pin["content_sha256"],  # type: ignore[arg-type]
        )
        digest = canonical_digest(topology)
        if not isinstance(request.topology_digest, str) or request.topology_digest != digest:
            raise _fail("binding topology digest does not match the symbolic topology")
        problem = _allocator_topology_problem(topology, request.spec, instance_id)
        if problem is not None:
            raise _fail(problem)
        symbolic_ports = topology["ports"]
        assert isinstance(symbolic_ports, list)
        variables = tuple(str(entry["variable"]) for entry in symbolic_ports)
        host_ports = self._supplied_ports(variables)
        binding = {
            "version": 1,
            "operation_id": request.operation_id,
            "fixture_id": request.fixture_id,
            "instance_id": request.instance_id,
            "topology_digest": digest,
            "ports": [
                {
                    "variable": entry["variable"],
                    "host_port": host_port,
                    "container_port": entry["container_port"],
                    "host_ip": "127.0.0.1",
                    "protocol": "tcp",
                }
                for entry, host_port in zip(symbolic_ports, host_ports, strict=True)
            ],
            "container_name": f"cg-{instance_id}-rustfs",
            "network_name": f"cg-{instance_id}-net",
            "volume_name": f"cg-{instance_id}-{_VOLUME_LABEL}",
            "secret_slots": topology["secret_slots"],
        }
        validated = validate_binding(
            binding,
            topology=topology,
            topology_digest=digest,
            operation_id=request.operation_id,
            fixture_id=request.fixture_id,
            instance_id=request.instance_id,
        )
        canonical_digest(validated)
        return validated
