"""Helpers for the mandatory real rootless Podman/RustFS gate.

The independent S3 client implements SigV4 with the standard library only. It
is deliberately not the production probe worker, so readiness and bucket state
are verified independently.
"""
from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.parse
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from codegrinder import engine
from codegrinder.fixture_compose import RestrictedComposeCompiler, TrustedBindingAllocator
from codegrinder.fixture_lifecycle import FixtureManager, FixtureRegistry, FixtureStore
from codegrinder.fixture_podman import (
    PodmanComposeFixtureProvider,
    PodmanResult,
    SubprocessPodmanRunner,
)
from codegrinder.fixture_source import TrustedSourceSelection
from codegrinder.fixture_spec import FixtureSpec, parse_fixture_specs

from fixture_podman_support import (
    CANONICAL_IMAGE,
    COMPOSE_FILE,
    PINNED_DIGEST,
    GitRepo,
    make_repo,
    spec_for,
)

ROOT = Path(__file__).resolve().parents[1]
PODMAN = os.environ.get("CODEGRINDER_PODMAN", "podman")
EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()
S3_NS = "http://s3.amazonaws.com/doc/2006-03-01/"


def podman(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        [PODMAN, *args], capture_output=True, text=True, check=check
    )


def assert_runtime() -> None:
    version = podman("--version").stdout.rstrip()
    if version != "podman version 4.9.3":
        raise AssertionError(f"podman 4.9.3 is required, observed: {version}")
    if podman("info", "--format", "{{.Host.Security.Rootless}}").stdout.strip() != "true":
        raise AssertionError("rootless Podman runtime is not available")
    if podman("image", "exists", CANONICAL_IMAGE, check=False).returncode != 0:
        raise AssertionError(f"pinned image is unavailable: {CANONICAL_IMAGE}")
    digest = podman("image", "inspect", "--format", "{{.Digest}}", CANONICAL_IMAGE).stdout.strip()
    if digest != PINNED_DIGEST:
        raise AssertionError(f"pinned image digest mismatch: {digest}")


def inspect_json(kind: str, name: str) -> dict:
    output = podman(kind, "inspect", "--format", "json", name).stdout
    entries = json.loads(output)
    if not isinstance(entries, list) or len(entries) != 1:
        raise AssertionError(f"{kind} inspect did not return exactly one entry")
    return entries[0]


def exists(kind: str, name: str) -> int:
    return podman(kind, "exists", name, check=False).returncode


def pods_with_filter(kind: str, value: str) -> list[str]:
    output = podman("ps", "-a", "--filter", f"{kind}={value}", "--format", "json").stdout
    return [entry["Id"] for entry in json.loads(output)]


def unique_suffix() -> str:
    return os.urandom(8).hex()


# ---------------------------------------------------------------------------
# Independent SigV4 client
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class S3Response:
    status: int
    body: bytes


class IndependentS3:
    """Minimal SigV4 S3 client used only as an independent test oracle."""

    def __init__(self, endpoint: str, region: str, access_key: str, secret_key: str):
        parsed = urllib.parse.urlsplit(endpoint)
        hostname, port = parsed.hostname, parsed.port
        if parsed.scheme not in ("http", "https") or not hostname or not port:
            raise AssertionError(f"invalid test endpoint: {endpoint}")
        self.endpoint = parsed
        self._hostname = hostname
        self._port = port
        self.region = region
        self.access_key = access_key
        self.secret_key = secret_key

    def _sign(self, method: str, path: str, host: str) -> dict[str, str]:
        now = time.gmtime()
        amz_date = time.strftime("%Y%m%dT%H%M%SZ", now)
        date = amz_date[:8]
        canonical_headers = (
            f"host:{host}\n"
            f"x-amz-content-sha256:{EMPTY_SHA256}\n"
            f"x-amz-date:{amz_date}\n"
        )
        signed_headers = "host;x-amz-content-sha256;x-amz-date"
        canonical_request = "\n".join([
            method, path, "", canonical_headers, signed_headers, EMPTY_SHA256,
        ])
        scope = f"{date}/{self.region}/s3/aws4_request"
        string_to_sign = "\n".join([
            "AWS4-HMAC-SHA256", amz_date, scope,
            hashlib.sha256(canonical_request.encode()).hexdigest(),
        ])

        def sign(key: bytes, message: str) -> bytes:
            return hmac.new(key, message.encode(), hashlib.sha256).digest()

        key = sign(("AWS4" + self.secret_key).encode(), date)
        key = sign(key, self.region)
        key = sign(key, "s3")
        key = sign(key, "aws4_request")
        signature = hmac.new(key, string_to_sign.encode(), hashlib.sha256).hexdigest()
        return {
            "Host": host,
            "x-amz-content-sha256": EMPTY_SHA256,
            "x-amz-date": amz_date,
            "Authorization": (
                f"AWS4-HMAC-SHA256 Credential={self.access_key}/{scope}, "
                f"SignedHeaders={signed_headers}, Signature={signature}"
            ),
            "Content-Length": "0",
            "Connection": "close",
        }

    def request(self, method: str, path: str) -> S3Response:
        host = self.endpoint.netloc
        headers = self._sign(method, path, host)
        if self.endpoint.scheme == "https":
            connection: http.client.HTTPConnection = http.client.HTTPSConnection(
                self._hostname, self._port, timeout=15
            )
        else:
            connection = http.client.HTTPConnection(
                self._hostname, self._port, timeout=15
            )
        try:
            connection.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
            for name, value in headers.items():
                connection.putheader(name, value)
            connection.endheaders()
            response = connection.getresponse()
            return S3Response(response.status, response.read())
        finally:
            connection.close()

    def list_buckets(self) -> tuple[str, ...]:
        response = self.request("GET", "/")
        if response.status != 200:
            raise AssertionError(f"ListBuckets failed with HTTP {response.status}")
        root = ET.fromstring(response.body)
        names = []
        for element in root.iter():
            if element.tag.endswith("}Name") or element.tag == "Name":
                if element.text:
                    names.append(element.text)
        return tuple(names)

    def create_bucket(self, bucket: str) -> int:
        return self.request("PUT", "/" + bucket).status

    def delete_bucket(self, bucket: str) -> int:
        return self.request("DELETE", "/" + bucket).status

    def head_bucket(self, bucket: str) -> int:
        return self.request("HEAD", "/" + bucket).status


# ---------------------------------------------------------------------------
# Manager integration
# ---------------------------------------------------------------------------


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def held_port() -> tuple[int, socket.socket]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(1)
    return int(sock.getsockname()[1]), sock


def spec_for_id(fixture_id: str) -> FixtureSpec:
    return spec_for(fixture_id)


def external_spec() -> FixtureSpec:
    return parse_fixture_specs({"rustfs": {
        "provider": "external",
        "startup_timeout_seconds": 60,
        "settings": {
            "environment": [
                "FIXTURE_ENDPOINT",
                "FIXTURE_REGION",
                "FIXTURE_ACCESS_KEY",
                "FIXTURE_SECRET_KEY",
            ],
            "isolation": {"mode": "s3-bucket", "namespace_export": "FIXTURE_BUCKET"},
        },
        "readiness": {
            "type": "s3",
            "health_path": "/health",
            "endpoint": "${env.FIXTURE_ENDPOINT}",
            "region": "${env.FIXTURE_REGION}",
            "access_key": "${env.FIXTURE_ACCESS_KEY}",
            "secret_key": "${env.FIXTURE_SECRET_KEY}",
        },
        "exports": {
            "FIXTURE_ENDPOINT": "${env.FIXTURE_ENDPOINT}",
            "FIXTURE_REGION": "${env.FIXTURE_REGION}",
            "FIXTURE_BUCKET": "${namespace}",
            "FIXTURE_ACCESS_KEY": "${env.FIXTURE_ACCESS_KEY}",
            "FIXTURE_SECRET_KEY": "${env.FIXTURE_SECRET_KEY}",
        },
    }})["rustfs"]


@dataclass
class OwnedSetup:
    session: object
    manager: FixtureManager
    provider: PodmanComposeFixtureProvider
    state: Path
    repo: GitRepo
    records: list[dict]


@contextmanager
def owned_setup(
    tmp_path: Path,
    *,
    specs: list[FixtureSpec] | None = None,
    operation_id: str = "REAL-OP",
    port_supplier=None,
    runner=None,
    provider_clock=None,
):
    assert_runtime()
    repo = make_repo(tmp_path)
    state = tmp_path / "state"
    provider = PodmanComposeFixtureProvider(
        runner=runner if runner is not None else SubprocessPodmanRunner(),
        clock=provider_clock if provider_clock is not None else time.monotonic,
    )
    registry = FixtureRegistry({"podman-compose": provider}, v2_only={"podman-compose"})
    manager = FixtureManager(state_dir=state, registry=registry)
    specs = specs or [spec_for_id("rustfs")]
    with engine.single_runner(state):
        session = manager.prepare_v2(
            operation_id=operation_id,
            pr_id="FIXTURE-03-D",
            stage="CODE",
            fixture_ids=[spec.fixture_id for spec in specs],
            specs={spec.fixture_id: spec for spec in specs},
            selection=repo.selection(),
            attestor=RestrictedComposeCompiler(),
            allocator=TrustedBindingAllocator(
                port_supplier if port_supplier is not None else _real_ports
            ),
        )
        store = FixtureStore(state)
        records = []
        for instance_id in session._operation["instance_ids"]:
            record = store.read_instance(instance_id)
            assert record is not None
            records.append(record)
        setup = OwnedSetup(session, manager, provider, state, repo, records)
        try:
            yield setup
        finally:
            operation = session._operation
            if operation is not None and operation["phase"] == "READY":
                session.abort()


_USED_PORTS: set[int] = set()


def _real_ports(variables: tuple[str, ...]) -> list[int]:
    ports: list[int] = []
    while len(ports) < len(variables):
        candidate = free_port()
        if candidate in _USED_PORTS:
            continue
        _USED_PORTS.add(candidate)
        ports.append(candidate)
    return ports


def context_for(setup: OwnedSetup, record: dict, *, deadline: float | None = None):
    return setup.manager._context(
        record, record["context"]["timeout_seconds"], startup_deadline=deadline
    )


# ---------------------------------------------------------------------------
# Direct container harness for the borrowed external provider
# ---------------------------------------------------------------------------


class HarnessRustFS:
    """Start a disposable RustFS with plain Podman commands, not the provider."""

    def __init__(self, endpoint_port: int | None = None):
        self.suffix = unique_suffix()
        self.network = f"cg-harness-{self.suffix}-net"
        self.volume = f"cg-harness-{self.suffix}-data"
        self.container = f"cg-harness-{self.suffix}-rustfs"
        self.tempdir = Path(tempfile.mkdtemp(prefix="cg-harness-"))
        os.chmod(self.tempdir, 0o700)
        self.port = endpoint_port or free_port()
        self.console_port = free_port()
        self.access_key = "CG" + os.urandom(16).hex()
        self.secret_key = os.urandom(32).hex()
        self.env_file = self.tempdir / "env"
        self.env_file.write_text(
            f"RUSTFS_ACCESS_KEY={self.access_key}\nRUSTFS_SECRET_KEY={self.secret_key}\n"
        )
        os.chmod(self.env_file, 0o600)
        self.started = False

    @property
    def endpoint(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> None:
        podman("network", "create", "--driver", "bridge", self.network)
        podman("volume", "create", self.volume)
        image_id = json.loads(
            podman("image", "inspect", "--format", "json", CANONICAL_IMAGE).stdout
        )[0]["Id"]
        podman(
            "create", "--name", self.container, "--pull=never", "--image-volume=ignore",
            "--network", self.network, "--volume", f"{self.volume}:/data/rustfs0",
            "--env", "RUSTFS_VOLUMES=/data/rustfs0",
            "--env", "RUSTFS_ADDRESS=0.0.0.0:9000",
            "--env", "RUSTFS_CONSOLE_ADDRESS=0.0.0.0:9001",
            "--env", "RUSTFS_CONSOLE_ENABLE=true",
            "--env", "RUSTFS_OBS_LOGGER_LEVEL=warn",
            "--env-file", str(self.env_file),
            "--publish", f"127.0.0.1:{self.port}:9000/tcp",
            "--publish", f"127.0.0.1:{self.console_port}:9001/tcp",
            "--health-cmd", "CMD curl -f http://127.0.0.1:9000/health",
            "--health-interval", "2s", "--health-timeout", "2s",
            "--health-retries", "30", "--health-start-period", "5s",
            "--security-opt", "no-new-privileges", "--restart=no",
            image_id,
        )
        podman("start", self.container)
        self.started = True
        self.wait_health()

    def wait_health(self, timeout: float = 60.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=2)
                try:
                    connection.request("GET", "/health")
                    response = connection.getresponse()
                    response.read()
                    if 200 <= response.status < 300:
                        return
                finally:
                    connection.close()
            except OSError:
                pass
            time.sleep(1)
        raise AssertionError("harness RustFS did not become healthy")

    def alive(self) -> bool:
        return exists("container", self.container) == 0

    def cleanup(self) -> None:
        if exists("container", self.container) == 0:
            podman("stop", "--time", "20", self.container, check=False)
            podman("container", "rm", self.container, check=False)
        if exists("network", self.network) == 0:
            podman("network", "rm", self.network, check=False)
        if exists("volume", self.volume) == 0:
            podman("volume", "rm", self.volume, check=False)
        shutil.rmtree(self.tempdir, ignore_errors=True)


class FaultRunner:
    """Delegate to the real runner, failing a selected command prefix."""

    def __init__(self, runner: SubprocessPodmanRunner, *prefixes: tuple[str, ...]):
        self._runner = runner
        self._prefixes = prefixes
        self.failures = 0

    def run(self, argv, *, deadline: float) -> PodmanResult:
        for prefix in self._prefixes:
            if tuple(argv[:len(prefix)]) == prefix:
                self.failures += 1
                return PodmanResult(125)
        return self._runner.run(argv, deadline=deadline)


class RecordingRunner:
    """Transparent real runner that retains successful create acknowledgements."""

    def __init__(self, runner: SubprocessPodmanRunner):
        self._runner = runner
        self.acks: dict[tuple[str, str], bytes] = {}

    def run(self, argv, *, deadline: float) -> PodmanResult:
        command = tuple(argv)
        result = self._runner.run(command, deadline=deadline)
        if result.returncode != 0:
            return result
        if command[:2] == ("volume", "create"):
            self.acks[("volume", command[-1])] = result.stdout
        elif command[:2] == ("network", "create"):
            self.acks[("network", command[-1])] = result.stdout
        elif command[:1] == ("create",):
            for index, item in enumerate(command):
                if item == "--name" and index + 1 < len(command):
                    self.acks[("container", command[index + 1])] = result.stdout
                    break
        return result


class LoggingRunner:
    """Transparent real runner retained for command-log assertions."""

    def __init__(self, runner: SubprocessPodmanRunner):
        self._runner = runner
        self.commands: list[tuple[str, ...]] = []

    def run(self, argv, *, deadline: float) -> PodmanResult:
        command = tuple(argv)
        self.commands.append(command)
        return self._runner.run(command, deadline=deadline)

    def destructive(self) -> list[tuple[str, ...]]:
        return [
            command for command in self.commands
            if command[:1] in (("stop",), ("start",))
            or command[:2] in (
                ("container", "rm"), ("network", "rm"), ("volume", "rm"),
                ("volume", "create"), ("network", "create"), ("container", "create"),
            )
            or command[:1] == ("create",)
        ]


class TamperRunner:
    """Delegate to the real runner, then overlay one selected result field."""

    def __init__(self, runner: SubprocessPodmanRunner, tamper):
        self._runner = runner
        self._tamper = tamper

    def run(self, argv, *, deadline: float) -> PodmanResult:
        command = tuple(argv)
        result = self._runner.run(command, deadline=deadline)
        replacement = self._tamper(command, result)
        return result if replacement is None else replacement


def run_crash_child(
    *arguments: str,
    timeout: float = 180.0,
    stdin_payload: str | None = None,
    argv_sink: list[str] | None = None,
) -> subprocess.CompletedProcess:
    """Run the separate crash child with this interpreter and test imports.

    Transient credentials travel only over bounded stdin. The exact child argv
    can be captured for an independent exposure assertion without changing
    the environment or the child's observable arguments.
    """
    command = [sys.executable, str(ROOT / "tests" / "fixture_crash_child.py"), *arguments]
    if argv_sink is not None:
        argv_sink.extend(command)
    return subprocess.run(
        command, cwd=ROOT, capture_output=True, text=True, timeout=timeout,
        input=stdin_payload,
    )


def image_identity() -> dict:
    return json.loads(
        podman("image", "inspect", "--format", "json", CANONICAL_IMAGE).stdout
    )[0]


def container_image_chain(container: str) -> tuple[str, str]:
    inspected = inspect_json("container", container)
    return inspected["Image"], inspected["ImageDigest"]


def scratch_path(record: dict) -> Path:
    return Path(record["context"]["private_directory"])


def instance_id_for_operation(state: Path, operation_id: str) -> str:
    operation = FixtureStore(state).read_operation(operation_id)
    assert operation is not None
    return operation["instance_ids"][0]


def selection(repo: GitRepo) -> TrustedSourceSelection:
    return repo.selection()


def compose_file() -> str:
    return COMPOSE_FILE
