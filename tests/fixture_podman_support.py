"""Shared helpers for deterministic Podman provider tests.

The fake runner models only the effective Podman 4.9.3 shapes observed by the
real-runtime qualification. It is a test double for command boundaries and
ownership bookkeeping, not a claim of runtime support.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import platform
import socket
import subprocess
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from codegrinder.fixture_attestation import (
    BindingRequest,
    TopologyRequest,
    canonical_digest,
)
from codegrinder.fixture_compose import RestrictedComposeCompiler, TrustedBindingAllocator
from codegrinder.fixture_lifecycle import FixtureRegistry, _pinned_mapping
from codegrinder.fixture_podman import PodmanResult
from codegrinder.fixture_provider import FixtureContext, FixtureOwnership
from codegrinder.fixture_source import TrustedSourceSelection, read_trusted_blob
from codegrinder.fixture_spec import FixtureSpec, parse_fixture_specs

ROOT = Path(__file__).resolve().parents[1]
COMPOSE_PATH = ROOT / "fixtures" / "rustfs" / "compose.yaml"
COMPOSE_BYTES = COMPOSE_PATH.read_bytes()
COMPOSE_FILE = "fixtures/rustfs/compose.yaml"
CANONICAL_IMAGE = (
    "docker.io/rustfs/rustfs"
    "@sha256:69bd3c4d8d79b74723bfd68c9fbd9085155d4d4b44a5a136d87502f3075cc68c"
)
PINNED_DIGEST = "sha256:69bd3c4d8d79b74723bfd68c9fbd9085155d4d4b44a5a136d87502f3075cc68c"
IMAGE_ID = "4e6d414b92e62aa96a4a1b7bbe7e2f147f661ea23ffc11b3faef7e2c69a97b2e"
INSTANCE = "0123456789abcdef" * 2
SECOND_INSTANCE = "fedcba9876543210" * 2
OPERATION = "FIXTURE-03-D-CODE"
PR_ID = "FIXTURE-03-D"
STAGE = "CODE"


def platform_arch() -> str:
    machine = platform.machine().lower()
    return {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}[machine]


class GitRepo:
    def __init__(self, root: Path):
        self.root = root
        self.env = dict(
            os.environ,
            GIT_AUTHOR_NAME="Fixture Test",
            GIT_AUTHOR_EMAIL="fixture@example.invalid",
            GIT_COMMITTER_NAME="Fixture Test",
            GIT_COMMITTER_EMAIL="fixture@example.invalid",
        )

    def git(self, *args: str, input: bytes | None = None) -> bytes:
        return subprocess.run(
            ["git", "-C", str(self.root), *args],
            input=input, capture_output=True, check=True, env=self.env,
        ).stdout

    def commit(self, message: str = "fixture") -> str:
        self.git("add", "-A")
        self.git("commit", "-qm", message)
        return self.git("rev-parse", "HEAD").decode().strip()

    def selection(self) -> TrustedSourceSelection:
        root = Path(os.path.realpath(self.root))
        common = self.git("rev-parse", "--git-common-dir").decode().strip()
        common_path = Path(common)
        if not common_path.is_absolute():
            common_path = root / common_path
        return TrustedSourceSelection(
            root, Path(os.path.realpath(common_path)),
            self.git("rev-parse", "HEAD").decode().strip(),
        )


def make_repo(tmp_path: Path, *, name: str = "trusted") -> GitRepo:
    root = tmp_path / name
    root.mkdir(parents=True)
    repo = GitRepo(root)
    repo.git("init", "-q")
    target = root / COMPOSE_FILE
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(COMPOSE_BYTES)
    repo.commit("source")
    return repo


def spec_for(
    fixture_id: str = "rustfs",
    *,
    export_prefix: str = "RUSTFS_",
    startup_timeout_seconds: int = 60,
) -> FixtureSpec:
    return parse_fixture_specs({fixture_id: {
        "provider": "podman-compose",
        "startup_timeout_seconds": startup_timeout_seconds,
        "settings": {
            "compose_file": COMPOSE_FILE,
            "service": "rustfs",
            "ports": {"RUSTFS_PORT": 9000, "RUSTFS_CONSOLE_PORT": 9001},
            "generated_env": {
                "RUSTFS_ACCESS_KEY": "access-key",
                "RUSTFS_SECRET_KEY": "random-secret",
            },
        },
        "readiness": {
            "type": "s3",
            "health_path": "/health",
            "endpoint": "${endpoint.RUSTFS_PORT}",
            "region": "us-east-1",
            "access_key": "${generated.RUSTFS_ACCESS_KEY}",
            "secret_key": "${generated.RUSTFS_SECRET_KEY}",
        },
        "exports": {
            export_prefix + "ENDPOINT": "${endpoint.RUSTFS_PORT}",
            export_prefix + "REGION": "us-east-1",
            export_prefix + "BUCKET": "${namespace}",
            export_prefix + "ACCESS_KEY": "${generated.RUSTFS_ACCESS_KEY}",
            export_prefix + "SECRET_KEY": "${generated.RUSTFS_SECRET_KEY}",
        },
    }})[fixture_id]


def default_ports(variables: tuple[str, ...]) -> list[int]:
    return [35100 + index * 10 for index, _name in enumerate(variables)]


def make_context(
    repo: GitRepo,
    tmp_path: Path,
    *,
    spec: FixtureSpec | None = None,
    instance_id: str = INSTANCE,
    operation_id: str = OPERATION,
    ports: Sequence[int] | None = None,
    private_mode: int = 0o700,
    startup_deadline: float | None = None,
) -> tuple[FixtureSpec, FixtureContext]:
    spec = spec or spec_for()
    selection = repo.selection()
    blob = read_trusted_blob(selection, spec.settings["compose_file"])
    snapshot = {
        "name": blob.content_sha256 + ".blob",
        "size": blob.size,
        "content_sha256": blob.content_sha256,
    }
    topology = RestrictedComposeCompiler().attest(TopologyRequest(
        selection=selection, source_pin=blob.pin(), snapshot=snapshot, spec=spec,
        operation_id=operation_id, fixture_id=spec.fixture_id,
        instance_id=instance_id, purpose="WORKFLOW",
    ))
    topology_digest = canonical_digest(topology)
    supplied = (
        list(ports) if ports is not None
        else default_ports(tuple(str(entry["variable"]) for entry in topology["ports"]))
    )
    allocator = TrustedBindingAllocator(lambda variables: supplied)
    binding = allocator.allocate(BindingRequest(
        topology=topology, topology_digest=topology_digest, source_pin=blob.pin(),
        spec=spec, operation_id=operation_id, fixture_id=spec.fixture_id,
        instance_id=instance_id, purpose="WORKFLOW",
    ))
    binding_digest = canonical_digest(binding)
    private = tmp_path / f"private-{instance_id}"
    private.parent.mkdir(parents=True, exist_ok=True)
    private.mkdir(mode=0o700, exist_ok=True)
    os.chmod(private, private_mode)
    context = FixtureContext(
        instance_id=instance_id,
        ownership=FixtureOwnership.ATTEMPT,
        trusted_root=selection.repository_root,
        private_directory=private,
        timeout_seconds=spec.startup_timeout_seconds,
        purpose="WORKFLOW",
        selection=selection,
        source_pin=blob.pin(),
        snapshot=snapshot,
        topology=topology,
        topology_digest=topology_digest,
        binding=binding,
        binding_digest=binding_digest,
        owned_readiness=_pinned_mapping(spec.readiness),
        owned_exports=_pinned_mapping(spec.exports),
        startup_deadline=startup_deadline if startup_deadline is not None else time.monotonic() + 60,
    )
    return spec, context


def registry(provider: object) -> FixtureRegistry:
    return FixtureRegistry({"podman-compose": provider}, v2_only={"podman-compose"})  # type: ignore[arg-type]


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _labels_from_argv(argv: Sequence[str]) -> dict[str, str]:
    labels: dict[str, str] = {}
    for index, item in enumerate(argv):
        if item == "--label" and index + 1 < len(argv):
            key, separator, value = argv[index + 1].partition("=")
            if separator:
                labels[key] = value
    return labels


def _values_from_argv(argv: Sequence[str], flag: str) -> list[str]:
    values: list[str] = []
    for index, item in enumerate(argv):
        if item == flag and index + 1 < len(argv):
            values.append(argv[index + 1])
    return values


def _env_file(path: str) -> list[str]:
    values: list[str] = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if "=" in line and line:
            values.append(line)
    return values


def _health_test(value: str) -> list[str]:
    if value.startswith("CMD "):
        return value.split(" ")
    return [value]


@dataclass
class _Container:
    record: dict
    network: str
    volume: str


class FakePodman:
    """Small stateful model of the exact Podman commands the provider uses."""

    def __init__(self, *, image_id: str = IMAGE_ID, digest: str = PINNED_DIGEST):
        self.calls: list[tuple[str, ...]] = []
        self.image_id = image_id
        self.digest = digest
        self.image_missing = False
        self.rootless = b"true\n"
        self.version_output = b"podman version 4.9.3\n"
        self.volumes: dict[str, dict] = {}
        self.networks: dict[str, dict] = {}
        self.containers: dict[str, _Container] = {}
        self.failures: dict[tuple[str, ...], int] = {}
        self.after_failures: dict[tuple[str, ...], int] = {}
        self.ack_mutators: dict[str, Callable[[str], str]] = {}
        self.mutators: dict[str, Callable[[dict], None]] = {}
        self.before_calls: dict[tuple[str, ...], Callable[[], bool | None]] = {}

    # -- test controls -----------------------------------------------------

    def fail(self, *prefix: str, returncode: int = 125) -> None:
        self.failures[tuple(prefix)] = returncode

    def fail_after_effect(self, *prefix: str, returncode: int = 125) -> None:
        self.after_failures[tuple(prefix)] = returncode

    def clear_failure(self, *prefix: str) -> None:
        self.failures.pop(tuple(prefix), None)
        self.after_failures.pop(tuple(prefix), None)

    def mutate_ack(self, kind: str, callback: Callable[[str], str]) -> None:
        self.ack_mutators[kind] = callback

    def clear_ack_mutations(self) -> None:
        self.ack_mutators.clear()

    def _acknowledge(self, kind: str, value: str) -> str:
        mutator = self.ack_mutators.get(kind)
        return value if mutator is None else mutator(value)

    def mutate_inspect(self, kind: str, callback: Callable[[dict], None]) -> None:
        self.mutators[kind] = callback

    def clear_mutations(self) -> None:
        self.mutators.clear()

    def before_call(self, *prefix: str, callback: Callable[[], bool | None]) -> None:
        """Run a one-shot hook before the first matching command.

        Returning ``False`` keeps the hook armed for a later matching call.
        """
        self.before_calls[tuple(prefix)] = callback

    def clear_before_calls(self) -> None:
        self.before_calls.clear()

    def add_foreign_volume(self, name: str) -> None:
        self.volumes[name] = {
            "Name": name, "Driver": "local", "Mountpoint": f"/fake/vol/{name}",
            "Labels": {"foreign": "true"}, "Scope": "local", "MountCount": 0,
        }

    def add_unrelated_resources(self, suffix: str) -> tuple[str, str, str]:
        name = f"cg-unrelated-{suffix}"
        self.volumes[name] = {
            "Name": name, "Driver": "local", "Mountpoint": f"/fake/vol/{name}",
            "Labels": {"foreign": "true"}, "Scope": "local", "MountCount": 0,
        }
        network_id = hashlib.sha256(("network:" + name).encode()).hexdigest()
        self.networks[name] = {
            "name": name, "id": network_id, "driver": "bridge",
            "internal": False, "labels": {"foreign": "true"},
            "network_interface": "podman9",
            "subnets": [{"subnet": "10.99.0.0/24", "gateway": "10.99.0.1"}],
            "dns_enabled": True, "ipv6_enabled": False,
        }
        container_id = hashlib.sha256(("container:" + name).encode()).hexdigest()
        self.containers[name] = _Container(
            {
                "Id": container_id, "Name": name, "Image": self.image_id,
                "ImageDigest": self.digest,
                "Config": {
                    "Labels": {"foreign": "true"},
                    "Env": ["FOREIGN=1"],
                    "Healthcheck": None,
                },
                "HostConfig": {
                    "PortBindings": {}, "SecurityOpt": [], "RestartPolicy": {"Name": "no"},
                    "Privileged": False, "NetworkMode": name,
                },
                "Mounts": [],
                "NetworkSettings": {
                    "Networks": {name: {"NetworkID": name, "IPAddress": "10.99.0.2"}},
                    "Ports": {},
                },
                "State": {"Status": "running", "Running": True, "Paused": False,
                          "Restarting": False, "Health": {"Status": "healthy"}},
            },
            name, name,
        )
        return name, name, container_id

    def add_foreign_container(
        self, name: str, *, network: str, volume: str | None = None
    ) -> str:
        identifier = hashlib.sha256(("container:" + name).encode()).hexdigest()
        self.containers[name] = _Container(
            {
                "Id": identifier, "Name": name, "Image": self.image_id,
                "ImageDigest": self.digest, "Config": {"Labels": {}, "Env": []},
                "HostConfig": {"PortBindings": {}, "SecurityOpt": []},
                "Mounts": [], "NetworkSettings": {"Networks": {}, "Ports": {}},
                "State": {"Status": "running", "Running": True},
            },
            network, volume or "",
        )
        return identifier

    # -- runner protocol ---------------------------------------------------

    def run(self, argv: Sequence[str], *, deadline: float) -> PodmanResult:
        command = tuple(argv)
        self.calls.append(command)
        for prefix, callback in list(self.before_calls.items()):
            if command[:len(prefix)] == prefix:
                if callback() is not False:
                    self.before_calls.pop(prefix, None)
                break
        for prefix, returncode in self.failures.items():
            if command[:len(prefix)] == prefix:
                return PodmanResult(returncode)
        try:
            result = self._dispatch(command)
        except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
            return PodmanResult(125)
        for prefix, returncode in self.after_failures.items():
            if command[:len(prefix)] == prefix:
                return PodmanResult(returncode, result.stdout)
        return result

    def _dispatch(self, argv: tuple[str, ...]) -> PodmanResult:
        if argv[0] == "--version":
            return PodmanResult(0, self.version_output)
        if argv[0] == "info":
            return PodmanResult(0, self.rootless)
        if argv[0] == "image":
            if self.image_missing:
                return PodmanResult(125)
            record = {
                "Id": self.image_id, "Digest": self.digest, "Os": "linux",
                "Architecture": platform_arch(),
                "RepoDigests": [CANONICAL_IMAGE],
            }
            return PodmanResult(0, json.dumps([record]).encode())
        if argv[0] == "volume":
            return self._volume(argv)
        if argv[0] == "network":
            return self._network(argv)
        if argv[0] == "container":
            return self._container(argv)
        if argv[0] == "create":
            return self._create_container(argv)
        if argv[0] == "start":
            return self._start(argv)
        if argv[0] == "stop":
            return self._stop(argv)
        if argv[0] == "ps":
            return self._ps(argv)
        return PodmanResult(125)

    def _volume(self, argv: tuple[str, ...]) -> PodmanResult:
        action = argv[1]
        if action == "exists":
            return PodmanResult(0 if argv[2] in self.volumes else 1)
        if action == "create":
            name = argv[-1]
            if name in self.volumes:
                return PodmanResult(125)
            self.volumes[name] = {
                "Name": name, "Driver": "local", "Mountpoint": f"/fake/vol/{name}",
                "Labels": _labels_from_argv(argv), "Scope": "local", "MountCount": 0,
            }
            return PodmanResult(0, self._acknowledge("volume", name).encode())
        if action == "inspect":
            name = argv[-1]
            record = self.volumes.get(name)
            if record is None:
                return PodmanResult(125, b"[]")
            copy_record = copy.deepcopy(record)
            mutator = self.mutators.get("volume")
            if mutator is not None:
                mutator(copy_record)
            return PodmanResult(0, json.dumps([copy_record]).encode())
        if action == "rm":
            name = argv[-1]
            if any(container.volume == name for container in self.containers.values()):
                return PodmanResult(125)
            if name not in self.volumes:
                return PodmanResult(125)
            del self.volumes[name]
            return PodmanResult(0, name.encode())
        return PodmanResult(125)

    def _network(self, argv: tuple[str, ...]) -> PodmanResult:
        action = argv[1]
        if action == "exists":
            return PodmanResult(0 if argv[2] in self.networks else 1)
        if action == "create":
            name = argv[-1]
            if name in self.networks:
                return PodmanResult(125)
            identifier = hashlib.sha256(("network:" + name).encode()).hexdigest()
            self.networks[name] = {
                "name": name, "id": identifier, "driver": "bridge",
                "internal": False, "labels": _labels_from_argv(argv),
                "network_interface": "podman9",
                "subnets": [{"subnet": "10.88.0.0/24", "gateway": "10.88.0.1"}],
                "dns_enabled": True, "ipv6_enabled": False,
            }
            return PodmanResult(0, self._acknowledge("network", name).encode())
        if action == "inspect":
            name = argv[-1]
            record = self.networks.get(name)
            if record is None:
                return PodmanResult(125, b"[]")
            copy_record = copy.deepcopy(record)
            mutator = self.mutators.get("network")
            if mutator is not None:
                mutator(copy_record)
            return PodmanResult(0, json.dumps([copy_record]).encode())
        if action == "rm":
            identifier = argv[-1]
            matched = next(
                (key for key, value in self.networks.items() if value["id"] == identifier or key == identifier),
                None,
            )
            if matched is None:
                return PodmanResult(125)
            if any(container.network == matched for container in self.containers.values()):
                return PodmanResult(125)
            del self.networks[matched]
            return PodmanResult(0, identifier.encode())
        return PodmanResult(125)

    def _container(self, argv: tuple[str, ...]) -> PodmanResult:
        action = argv[1]
        if action == "exists":
            return PodmanResult(0 if argv[2] in self.containers else 1)
        if action == "inspect":
            name = argv[-1]
            container = self.containers.get(name)
            if container is None:
                return PodmanResult(125, b"[]")
            record = copy.deepcopy(container.record)
            mutator = self.mutators.get("container")
            if mutator is not None:
                mutator(record)
            return PodmanResult(0, json.dumps([record]).encode())
        if action == "rm":
            identifier = argv[-1]
            matched = next(
                (key for key, value in self.containers.items()
                 if value.record["Id"] == identifier or key == identifier),
                None,
            )
            if matched is None:
                return PodmanResult(125)
            del self.containers[matched]
            return PodmanResult(0, identifier.encode())
        return PodmanResult(125)

    def _create_container(self, argv: tuple[str, ...]) -> PodmanResult:
        ipc_flags = [arg for arg in argv if arg == "--ipc" or arg.startswith("--ipc=")]
        if ipc_flags not in ([], ["--ipc=private"]):
            return PodmanResult(125)
        names = _values_from_argv(argv, "--name")
        if len(names) != 1:
            return PodmanResult(125)
        name = names[0]
        if name in self.containers:
            return PodmanResult(125)
        labels = _labels_from_argv(argv)
        networks = _values_from_argv(argv, "--network")
        volumes = _values_from_argv(argv, "--volume")
        env_files = _values_from_argv(argv, "--env-file")
        if len(networks) != 1 or len(volumes) != 1 or len(env_files) != 1:
            return PodmanResult(125)
        network = networks[0]
        volume_name, _, target = volumes[0].partition(":")
        if network not in self.networks or volume_name not in self.volumes:
            return PodmanResult(125)
        environment = _env_file(env_files[0])
        for value in _values_from_argv(argv, "--env"):
            environment.append(value)
        health = _values_from_argv(argv, "--health-cmd")
        if len(health) != 1:
            return PodmanResult(125)
        interval = _values_from_argv(argv, "--health-interval")
        timeout = _values_from_argv(argv, "--health-timeout")
        retries = _values_from_argv(argv, "--health-retries")
        start_period = _values_from_argv(argv, "--health-start-period")
        def seconds(values: list[str]) -> int:
            return int(values[0].removesuffix("s")) * 1_000_000_000
        port_bindings: dict[str, list[dict]] = {}
        for publish in _values_from_argv(argv, "--publish"):
            host_ip, host_port, target_port = publish.split(":")
            container_port, _slash, protocol = target_port.partition("/")
            port_bindings[f"{container_port}/{protocol}"] = [
                {"HostIp": host_ip, "HostPort": host_port}
            ]
        image_id = argv[-1]
        identifier = hashlib.sha256(("container:" + name).encode()).hexdigest()
        record = {
            "Id": identifier,
            "Name": name,
            "Image": image_id,
            "ImageDigest": self.digest,
            "Config": {
                "Labels": labels,
                "Env": environment,
                "Healthcheck": {
                    "Test": _health_test(health[0]),
                    "Interval": seconds(interval),
                    "Timeout": seconds(timeout),
                    "Retries": int(retries[0]),
                    "StartPeriod": seconds(start_period),
                },
            },
            "HostConfig": {
                "PortBindings": port_bindings,
                "SecurityOpt": _values_from_argv(argv, "--security-opt"),
                "RestartPolicy": {"Name": "no", "MaximumRetryCount": 0},
                "Privileged": False,
                "PublishAllPorts": False,
                "NetworkMode": "bridge",
                "IpcMode": "private" if ipc_flags else "shareable",
                "CapAdd": [],
                "Devices": [],
                "DeviceRequests": [],
                "DeviceCgroupRules": [],
            },
            "Mounts": [{
                "Type": "volume", "Name": volume_name, "Destination": target,
                "Driver": "local", "RW": True,
            }],
            "NetworkSettings": {
                "Networks": {network: {"NetworkID": network, "IPAddress": "10.88.0.2"}},
                "Ports": {
                    key: [{"HostIp": binding[0]["HostIp"], "HostPort": binding[0]["HostPort"]}]
                    for key, binding in port_bindings.items()
                },
            },
            "State": {
                "Status": "created", "Running": False, "Paused": False,
                "Restarting": False, "Health": {"Status": "starting"},
            },
        }
        self.containers[name] = _Container(record, network, volume_name)
        return PodmanResult(0, self._acknowledge("container", identifier).encode())

    def _start(self, argv: tuple[str, ...]) -> PodmanResult:
        identifier = argv[-1]
        name = next(
            (key for key, value in self.containers.items()
             if value.record["Id"] == identifier or key == identifier),
            None,
        )
        if name is None:
            return PodmanResult(125)
        container = self.containers[name]
        container.record["State"] = {
            "Status": "running", "Running": True, "Paused": False,
            "Restarting": False, "Health": {"Status": "healthy"},
        }
        return PodmanResult(0, identifier.encode())

    def _stop(self, argv: tuple[str, ...]) -> PodmanResult:
        identifier = argv[-1]
        name = next(
            (key for key, value in self.containers.items()
             if value.record["Id"] == identifier or key == identifier),
            None,
        )
        if name is None:
            return PodmanResult(125)
        container = self.containers[name]
        container.record["State"] = {
            "Status": "exited", "Running": False, "Paused": False,
            "Restarting": False, "Health": {"Status": "unhealthy"},
        }
        return PodmanResult(0, identifier.encode())

    def _ps(self, argv: tuple[str, ...]) -> PodmanResult:
        filters = _values_from_argv(argv, "--filter")
        selected: list[dict] = []
        for container in self.containers.values():
            for expression in filters:
                key, _, value = expression.partition("=")
                if key == "network" and container.network != value:
                    break
                if key == "volume" and container.volume != value:
                    break
            else:
                selected.append({"Id": container.record["Id"], "Names": container.record["Name"]})
        return PodmanResult(0, json.dumps(selected).encode())

    # -- assertions --------------------------------------------------------

    def commands(self, *prefix: str) -> list[tuple[str, ...]]:
        return [command for command in self.calls if command[:len(prefix)] == prefix]

    def mutations(self) -> list[tuple[str, ...]]:
        destructive = {"create", "start", "stop", "rm", "network", "volume", "container"}
        return [
            command for command in self.calls
            if command[0] in destructive
            and command[:2] not in (("volume", "inspect"), ("volume", "exists"),
                                     ("network", "inspect"), ("network", "exists"),
                                     ("container", "inspect"), ("container", "exists"))
        ]
