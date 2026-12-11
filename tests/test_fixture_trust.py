"""FIXTURE-03 trusted source, attestation and external isolation contracts.

Real Git objects, the real manager/journal/recovery/session code and private
files are exercised. Only provider callbacks, the topology attestor and the
binding allocator are deterministic fakes. No real service is contacted.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import tomllib
from types import SimpleNamespace

import pytest

from codegrinder import engine, fixture_attestation, fixture_lifecycle, fixture_source
from codegrinder.fixture_lifecycle import (
    SCHEMA_V1,
    SCHEMA_V2,
    FixtureExecutionError,
    FixtureLifecycleError,
    FixtureManager,
    FixturePhase,
    FixturePreparationError,
    FixtureRecovery,
    FixtureRegistry,
    FixtureSession,
    FixtureStore,
)
from codegrinder.fixture_provider import (
    FixtureConnection,
    FixtureHandle,
    FixtureStatus,
)
from codegrinder.fixture_source import (
    FixtureSourceError,
    TrustedSourceSelection,
    read_trusted_blob,
    validate_selection,
)
from codegrinder.fixture_spec import FixtureSpec, FixtureSpecError, parse_fixture_specs

SECRET = "fixture-" + "sentinel-" + "5c19d2"
MB = 1_048_576


def reference_canonical_bytes(value: object) -> bytes:
    """Independent canonical JSON bytes; never calls production helpers."""
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")


def reference_digest(value: object) -> str:
    """Independent SHA-256 over the reference canonical JSON bytes."""
    return hashlib.sha256(reference_canonical_bytes(value)).hexdigest()


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class SimulatedCrash(BaseException):
    """Process death; never classified as a provider failure."""


class FakeProvider:
    def __init__(self, ledger: list, name: str, clock: Clock):
        self.ledger = ledger
        self.name = name
        self.clock = clock
        self.statuses: dict[str, FixtureStatus] = {}
        self.exports: dict[str, tuple[str, ...]] = {}
        self.validate_error = None
        self.provision_error = None
        self.ready_error = None
        self.inspect_error = None
        self.destroy_error = None
        self.connection_override = None
        self.connection_factory = None
        self.handle_override = None

    def _log(self, *entry) -> None:
        self.ledger.append((self.name,) + entry)

    def _raise(self, error) -> None:
        if error is not None:
            raise error

    def calls(self, kind: str) -> list[tuple]:
        return [entry[1:] for entry in self.ledger if entry[0] == self.name and entry[1] == kind]

    def validate(self, spec):
        self._log("validate", spec.fixture_id)
        self._raise(self.validate_error)

    def provision(self, spec, context):
        self._log("provision", spec.fixture_id, context.instance_id, context)
        self._raise(self.provision_error)
        self.exports[context.instance_id] = dict(spec.exports)
        self.statuses[context.instance_id] = FixtureStatus.PROVISIONING
        if self.handle_override is not None:
            return self.handle_override
        return FixtureHandle(
            spec.fixture_id, spec.provider, context.instance_id, context.ownership,
            ("resource-" + context.instance_id,),
        )

    def await_ready(self, handle, context):
        self._log("await_ready", handle.fixture_id, context.timeout_seconds)
        self._raise(self.ready_error)
        self.statuses[context.instance_id] = FixtureStatus.READY
        environment = {}
        for name, value in self.exports[context.instance_id].items():
            if value == "${namespace}":
                environment[name] = context.namespace or "missing-namespace"
            elif value.startswith("${env."):
                environment[name] = "ambient-" + name
            else:
                environment[name] = "declared-literal"
        if self.connection_override is not None:
            environment = dict(self.connection_override)
        if self.connection_factory is not None:
            return self.connection_factory(handle, context)
        return FixtureConnection(environment)

    def inspect(self, spec, context):
        self._log("inspect", spec.fixture_id, context.instance_id)
        self._raise(self.inspect_error)
        return self.statuses.get(context.instance_id, FixtureStatus.ABSENT)

    def destroy(self, spec, context):
        self._log("destroy", spec.fixture_id, context.instance_id)
        self._raise(self.destroy_error)
        self.statuses[context.instance_id] = FixtureStatus.ABSENT


def _default_topology(request):
    spec = request.spec
    generated = spec.settings.get("generated_env", {})
    return {
        "version": 1,
        "source_content_sha256": request.source_pin["content_sha256"],
        "service": spec.settings["service"],
        "image": "docker.io/rustfs/rustfs@sha256:" + "a" * 64,
        "ports": [
            {
                "variable": name,
                "container_port": target,
                "host_ip": "127.0.0.1",
                "protocol": "tcp",
            }
            for name, target in sorted(spec.settings["ports"].items())
        ],
        "volume": {"source": "data-" + request.instance_id, "target": "/data"},
        "network": "net-" + request.instance_id,
        "environment": [{"name": "RUSTFS_LOG_LEVEL", "value": "info"}],
        "secret_slots": [
            {"name": name, "slot": generated[name]} for name in sorted(generated)
        ],
        "healthcheck": {
            "argv": ["/usr/bin/healthcheck"],
            "interval_seconds": 5,
            "timeout_seconds": 3,
            "retries": 3,
            "start_period_seconds": 1,
        },
        "no_new_privileges": True,
        "restart_disabled": True,
    }


class FakeAttestor:
    def __init__(self, ledger: list):
        self.ledger = ledger
        self.factory = _default_topology
        self.error = None

    def attest(self, request):
        self.ledger.append(("attest", request.operation_id, request.instance_id))
        if self.error is not None:
            raise self.error
        return self.factory(request)


class FakeAllocator:
    def __init__(self, ledger: list):
        self.ledger = ledger
        self.factory = None
        self.error = None
        self.sequence = 0

    def allocate(self, request):
        self.ledger.append(("allocate", request.operation_id, request.instance_id))
        if self.error is not None:
            raise self.error
        if self.factory is not None:
            return self.factory(request)
        self.sequence += 1
        ports = [
            {
                "variable": entry["variable"],
                "host_port": 20000 + self.sequence * 10 + index,
                "container_port": entry["container_port"],
                "host_ip": "127.0.0.1",
                "protocol": "tcp",
            }
            for index, entry in enumerate(request.topology["ports"])
        ]
        return {
            "version": 1,
            "operation_id": request.operation_id,
            "fixture_id": request.fixture_id,
            "instance_id": request.instance_id,
            "topology_digest": request.topology_digest,
            "ports": ports,
            "container_name": "container-" + request.instance_id,
            "network_name": request.topology["network"],
            "volume_name": request.topology["volume"]["source"],
            "secret_slots": request.topology["secret_slots"],
        }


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
            root, Path(os.path.realpath(common_path)), self.git("rev-parse", "HEAD").decode().strip()
        )


def make_repo(tmp_path: Path) -> tuple[GitRepo, dict[str, object]]:
    root = tmp_path / "trusted"
    root.mkdir()
    repo = GitRepo(root)
    repo.git("init", "-q")
    (root / "compose").mkdir()
    (root / "compose" / "nested").mkdir()
    (root / "compose" / "good.yaml").write_bytes(b"services:\n  rustfs:\n    image: reviewed\n")
    (root / "compose" / "empty.yaml").write_bytes(b"")
    (root / "compose" / "exact.yaml").write_bytes(b"x" * MB)
    (root / "compose" / "oversize.yaml").write_bytes(b"x" * (MB + 1))
    (root / "compose" / "nested" / "target.yaml").write_bytes(b"nested")
    (root / "links").mkdir()
    os.symlink("../compose/good.yaml", root / "links" / "leaf.yaml")
    os.symlink("compose", root / "linkdir")
    commit = repo.commit("first")
    repo.git(
        "update-index", "--add", "--cacheinfo",
        "160000," + "1" * 40 + ",vendor/module/compose.yaml",
    )
    repo.git("commit", "-qm", "gitlink")
    return repo, {"first": commit, "head": repo.git("rev-parse", "HEAD").decode().strip()}


def make_format_repo(tmp_path: Path, object_format: str, name: str) -> tuple[GitRepo, str]:
    """Create a real repository in one storage format with one trusted compose file."""
    root = tmp_path / name
    root.mkdir()
    repo = GitRepo(root)
    repo.git("init", "-q", "--object-format=" + object_format)
    (root / "compose").mkdir()
    (root / "compose" / "good.yaml").write_bytes(
        b"services:\n  rustfs:\n    image: reviewed\n"
    )
    commit = repo.commit("format control")
    return repo, commit


def filesystem_selection(repo: GitRepo) -> TrustedSourceSelection:
    """Build a selection without strict UTF-8 decoding of Git path output."""
    root = Path(os.path.realpath(repo.root))
    common_output = repo.git("rev-parse", "--git-common-dir")
    assert common_output.endswith(b"\n")
    common = Path(os.fsdecode(common_output[:-1]))
    if not common.is_absolute():
        common = root / common
    return TrustedSourceSelection(
        root,
        Path(os.path.realpath(common)),
        repo.git("rev-parse", "HEAD").decode("ascii").strip(),
    )


def install_fake_git(tmp_path: Path, name: str, *, output: int, sleep: float = 0,
                     sustained: bool = False, pid_file: Path | None = None) -> Path:
    directory = tmp_path / name
    directory.mkdir()
    script = directory / "git"
    lines = ["#!/usr/bin/env python3", "import os, time"]
    if pid_file is not None:
        lines.append(f"open({str(pid_file)!r}, 'w').write(str(os.getpid()))")
    lines += [
        f"data = b'x' * {output}",
        "view = memoryview(data)",
        "while view:",
        "    view = view[os.write(1, view):]",
    ]
    if sustained:
        lines += ["while True:", "    os.write(1, b'x' * 4096)"]
    if sleep:
        lines.append(f"time.sleep({sleep})")
    script.write_text("\n".join(lines) + "\n")
    script.chmod(0o755)
    return directory


def pid_is_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def configure_pair_collision(env, variant: str) -> None:
    base_topology = _default_topology

    def topology_factory(request):
        topology = base_topology(request)
        if variant == "network":
            topology["network"] = "shared-network"
        elif variant == "volume":
            topology["volume"] = {"source": "shared-volume", "target": "/data"}
        elif variant == "cross-kind" and request.fixture_id == "beta-owned":
            topology["network"] = "shared-cross"
        return topology

    if variant in ("network", "volume", "cross-kind"):
        env.attestor.factory = topology_factory
    if variant not in ("port", "container", "cross-kind"):
        return

    def binding_factory(request):
        env.allocator.sequence += 1
        sequence = env.allocator.sequence
        ports = [
            {
                "variable": entry["variable"],
                "host_port": 25000 if variant == "port" else 24000 + sequence * 10 + index,
                "container_port": entry["container_port"],
                "host_ip": "127.0.0.1",
                "protocol": "tcp",
            }
            for index, entry in enumerate(request.topology["ports"])
        ]
        container_name = "container-" + request.instance_id
        if variant == "container":
            container_name = "shared-container"
        elif variant == "cross-kind" and request.fixture_id == "alpha-owned":
            container_name = "shared-cross"
        return {
            "version": 1,
            "operation_id": request.operation_id,
            "fixture_id": request.fixture_id,
            "instance_id": request.instance_id,
            "topology_digest": request.topology_digest,
            "ports": ports,
            "container_name": container_name,
            "network_name": request.topology["network"],
            "volume_name": request.topology["volume"]["source"],
            "secret_slots": request.topology["secret_slots"],
        }

    env.allocator.factory = binding_factory


def owned_spec(compose_file: str = "compose/good.yaml", fixture_id: str = "container"):
    return parse_fixture_specs({fixture_id: {
        "provider": "podman-compose",
        "startup_timeout_seconds": 60,
        "settings": {
            "compose_file": compose_file,
            "service": "rustfs",
            "ports": {"RUSTFS_PORT": 9000, "RUSTFS_CONSOLE_PORT": 9001},
            "generated_env": {
                "RUSTFS_ACCESS_KEY": "access-key",
                "RUSTFS_SECRET_KEY": "random-secret",
            },
        },
        "readiness": {
            "type": "s3",
            "endpoint": "${endpoint.RUSTFS_PORT}",
            "region": "us-east-1",
            "access_key": "${generated.RUSTFS_ACCESS_KEY}",
            "secret_key": "${generated.RUSTFS_SECRET_KEY}",
        },
        "exports": {
            "RUSTFS_ENDPOINT": "${endpoint.RUSTFS_PORT}",
            "RUSTFS_REGION": "us-east-1",
            "RUSTFS_BUCKET": "${namespace}",
            "RUSTFS_ACCESS_KEY": "${generated.RUSTFS_ACCESS_KEY}",
            "RUSTFS_SECRET_KEY": "${generated.RUSTFS_SECRET_KEY}",
        },
    }})[fixture_id]


def owned_pair_specs():
    raw = {}
    for fixture_id, prefix, port in (
        ("alpha-owned", "ALPHA", 9000),
        ("beta-owned", "BETA", 9002),
    ):
        raw[fixture_id] = {
            "provider": "podman-compose",
            "startup_timeout_seconds": 60,
            "settings": {
                "compose_file": "compose/good.yaml",
                "service": "rustfs",
                "ports": {f"{prefix}_PORT": port},
                "generated_env": {
                    f"{prefix}_ACCESS_KEY": "access-key",
                    f"{prefix}_SECRET_KEY": "random-secret",
                },
            },
            "readiness": {
                "type": "s3",
                "endpoint": f"${{endpoint.{prefix}_PORT}}",
                "region": "us-east-1",
                "access_key": f"${{generated.{prefix}_ACCESS_KEY}}",
                "secret_key": f"${{generated.{prefix}_SECRET_KEY}}",
            },
            "exports": {
                f"{prefix}_ENDPOINT": f"${{endpoint.{prefix}_PORT}}",
                f"{prefix}_REGION": "us-east-1",
                f"{prefix}_BUCKET": "${namespace}",
                f"{prefix}_ACCESS_KEY": f"${{generated.{prefix}_ACCESS_KEY}}",
                f"{prefix}_SECRET_KEY": f"${{generated.{prefix}_SECRET_KEY}}",
            },
        }
    return parse_fixture_specs(raw)


def s3_spec(fixture_id: str = "alpha", namespace_export: str = "ALPHA_BUCKET"):
    return parse_fixture_specs({fixture_id: {
        "provider": "external",
        "settings": {
            "environment": ["ALPHA_ENDPOINT", "ALPHA_REGION", "ALPHA_ACCESS", "ALPHA_SECRET"],
            "isolation": {"mode": "s3-bucket", "namespace_export": namespace_export},
        },
        "readiness": {
            "type": "s3",
            "endpoint": "${env.ALPHA_ENDPOINT}",
            "region": "${env.ALPHA_REGION}",
            "access_key": "${env.ALPHA_ACCESS}",
            "secret_key": "${env.ALPHA_SECRET}",
        },
        "exports": {
            "ALPHA_ENDPOINT": "${env.ALPHA_ENDPOINT}",
            "ALPHA_REGION": "${env.ALPHA_REGION}",
            "ALPHA_ACCESS": "${env.ALPHA_ACCESS}",
            "ALPHA_SECRET": "${env.ALPHA_SECRET}",
            namespace_export: "${namespace}",
        },
    }})[fixture_id]


def legacy_external_spec(fixture_id: str = "alpha"):
    return parse_fixture_specs({fixture_id: {
        "provider": "external",
        "settings": {
            "environment": [
                "ALPHA_ENDPOINT", "ALPHA_REGION", "ALPHA_BUCKET", "ALPHA_ACCESS", "ALPHA_SECRET",
            ],
        },
        "readiness": {
            "type": "s3",
            "endpoint": "${env.ALPHA_ENDPOINT}",
            "region": "${env.ALPHA_REGION}",
            "access_key": "${env.ALPHA_ACCESS}",
            "secret_key": "${env.ALPHA_SECRET}",
        },
    }})[fixture_id]


def probe_only_spec(fixture_id: str = "probe"):
    return parse_fixture_specs({fixture_id: {
        "provider": "external",
        "settings": {
            "environment": ["PROBE_URL"],
            "isolation": {"mode": "probe-only"},
        },
        "readiness": {"type": "http", "endpoint": "${env.PROBE_URL}"},
    }})[fixture_id]


@pytest.fixture
def env(tmp_path):
    state = tmp_path / "state"
    ledger: list = []
    trusted_ledger: list = []
    clock = Clock()
    compose = FakeProvider(ledger, "podman-compose", clock)
    external = FakeProvider(ledger, "external", clock)
    return SimpleNamespace(
        tmp_path=tmp_path, state=state, ledger=ledger, trusted_ledger=trusted_ledger,
        clock=clock, compose=compose, external=external,
        registry=FixtureRegistry({"podman-compose": compose, "external": external}),
        attestor=FakeAttestor(trusted_ledger), allocator=FakeAllocator(trusted_ledger),
    )


def manager_for(env, registry=None):
    return FixtureManager(
        state_dir=env.state, registry=registry or env.registry, clock=env.clock,
    )


def prepare_v2(manager, env, repo, *, specs=None, fixture_ids=None,
               operation_id="D04-F-001-CODE", pr_id="D04-F", stage="CODE", selection=None):
    specs = {"container": owned_spec()} if specs is None else specs
    return manager.prepare_v2(
        operation_id=operation_id, pr_id=pr_id, stage=stage,
        fixture_ids=list(specs) if fixture_ids is None else list(fixture_ids),
        specs=specs, selection=selection or repo.selection(),
        attestor=env.attestor, allocator=env.allocator,
    )


def read_operation(env, operation_id):
    return FixtureStore(env.state).read_operation(operation_id)


def read_instances(env, operation_id):
    store = FixtureStore(env.state)
    operation = store.read_operation(operation_id)
    assert operation is not None
    return [store.read_instance(instance_id) for instance_id in operation["instance_ids"]]


def crash_writes(store: FixtureStore, *, operation_after=None, instance_after=None) -> None:
    counts = {"operation": 0, "instance": 0}
    original_operation = store.write_operation
    original_instance = store.write_instance

    def write_operation(record):
        counts["operation"] += 1
        if operation_after is not None and counts["operation"] > operation_after:
            raise SimulatedCrash()
        original_operation(record)

    def write_instance(record):
        counts["instance"] += 1
        if instance_after is not None and counts["instance"] > instance_after:
            raise SimulatedCrash()
        original_instance(record)

    store.write_operation = write_operation
    store.write_instance = write_instance


# ---------------------------------------------------------------------------
# S: trusted blob and immutable snapshot
# ---------------------------------------------------------------------------


def test_s1_exact_blob_and_snapshot_survive_worktree_and_head_changes(env, tmp_path):
    repo, commits = make_repo(tmp_path)
    with engine.single_runner(env.state):
        session = prepare_v2(manager_for(env), env, repo)
        record = read_instances(env, "D04-F-001-CODE")[0]
        source = record["source_pin"]
        expected = repo.git("show", commits["head"] + ":compose/good.yaml")
        assert source["commit"] == commits["head"]
        assert source["blob_oid"] == repo.git("rev-parse", commits["head"] + ":compose/good.yaml").decode().strip()
        assert source["content_sha256"] == hashlib.sha256(expected).hexdigest()
        assert source["size"] == len(expected)
        snapshot_path = (
            FixtureStore(env.state).private / record["instance_id"] / record["snapshot"]["name"]
        )
        assert snapshot_path.read_bytes() == expected
        assert record["topology_digest"] == reference_digest(record["topology"])
        assert record["binding_digest"] == reference_digest(record["binding"])
        # The candidate worktree and HEAD are no longer authority.
        (repo.root / "compose" / "good.yaml").write_bytes(b"changed in the candidate")
        (repo.root / "compose" / "new.yaml").write_bytes(b"new")
        repo.commit("candidate change")
        assert snapshot_path.read_bytes() == expected
        outcome = session.run_workload(
            qualify=lambda connections: None, admit=lambda: None,
            launch=lambda: {"pid": 4242, "boot_id": "12345678-1234-4234-8234-123456789abc",
                            "start_ticks": "77"},
            quiesce=lambda identity, timeout: None, observe=lambda identity: "EXITED",
        )
        assert outcome.process["pid"] == 4242
        assert env.compose.calls("destroy")
        assert read_instances(env, "D04-F-001-CODE")[0]["source_pin"] == source


def test_s2_blob_size_bounds(tmp_path, monkeypatch):
    repo, _commits = make_repo(tmp_path)
    selection = repo.selection()
    empty = read_trusted_blob(selection, "compose/empty.yaml")
    exact = read_trusted_blob(selection, "compose/exact.yaml")
    assert empty.size == 0 and empty.content == b""
    assert exact.size == MB and len(exact.content) == MB
    calls = []
    original = fixture_source._run_git

    def recording(root, args, **kwargs):
        calls.append(list(args))
        return original(root, args, **kwargs)

    monkeypatch.setattr(fixture_source, "_run_git", recording)
    with pytest.raises(FixtureSourceError, match="FIXTURE_SOURCE_INVALID"):
        read_trusted_blob(selection, "compose/oversize.yaml")
    assert any(args[:2] == ["cat-file", "-s"] for args in calls)
    assert not any(args[:2] == ["cat-file", "blob"] for args in calls)


def test_s3_selection_requires_the_repository_top_level_and_common_directory(tmp_path):
    repo, _commits = make_repo(tmp_path)
    good = repo.selection()
    with pytest.raises(FixtureSourceError, match="FIXTURE_SOURCE_INVALID"):
        validate_selection(TrustedSourceSelection(
            repo.root / "compose", good.common_directory, good.commit,
        ))
    with pytest.raises(FixtureSourceError, match="FIXTURE_SOURCE_INVALID"):
        validate_selection(TrustedSourceSelection(
            good.repository_root, repo.root / "other-git", good.commit,
        ))


def test_s3_missing_commit_path_and_unsafe_modes_are_rejected(tmp_path):
    repo, _commits = make_repo(tmp_path)
    good = repo.selection()
    with pytest.raises(FixtureSourceError):
        read_trusted_blob(
            TrustedSourceSelection(good.repository_root, good.common_directory, "0" * 40),
            "compose/good.yaml",
        )
    for path in (
        "compose/missing.yaml", "../compose/good.yaml", "/compose/good.yaml",
        "compose//good.yaml", "compose/./good.yaml", "compose\\good.yaml",
        "links/leaf.yaml", "linkdir/good.yaml", "vendor/module/compose.yaml",
        "compose", "",
    ):
        with pytest.raises(FixtureSourceError):
            read_trusted_blob(good, path)


@pytest.mark.parametrize("mutation", ["blob", "digest", "size", "root", "commit"])
def test_s4_altered_source_pin_is_uncertain_without_provider_callbacks(env, tmp_path, mutation):
    repo, commits = make_repo(tmp_path)
    with engine.single_runner(env.state):
        prepare_v2(manager_for(env), env, repo)
        assert env.compose.calls("provision")
        env.ledger.clear()
        record = read_instances(env, "D04-F-001-CODE")[0]
        trusted_bytes = repo.git("show", commits["head"] + ":compose/good.yaml")
        assert record["source_pin"]["content_sha256"] == hashlib.sha256(
            trusted_bytes
        ).hexdigest()
        damaged = json.loads(json.dumps(record))
        if mutation == "blob":
            damaged["source_pin"].update(blob_oid="0" * 40)
        elif mutation == "digest":
            damaged["source_pin"].update(content_sha256="0" * 64)
        elif mutation == "size":
            damaged["source_pin"].update(size=1)
        elif mutation == "root":
            damaged["trusted_selection"].update(root="/tmp/not-the-root")
        else:
            damaged["trusted_selection"].update(commit="0" * 40)
        FixtureStore(env.state).write_instance(damaged)
        results = FixtureRecovery(
            store=FixtureStore(env.state), registry=env.registry, clock=env.clock
        ).reconcile(operation_id="D04-F-001-CODE")
        assert results[0].phase == FixturePhase.UNCERTAIN.value
        assert results[0].code == "FIXTURE_RECORD_INVALID"
        assert not results[0].cleaned
        assert env.ledger == []
        persisted = FixtureStore(env.state).read_instance(record["instance_id"])
        assert persisted["source_pin"] == damaged["source_pin"]


@pytest.mark.parametrize("kind", ["missing", "truncated", "changed", "symlink"])
def test_s5_snapshot_tamper_blocks_workload_and_recovery(env, tmp_path, kind):
    repo, commits = make_repo(tmp_path)
    with engine.single_runner(env.state):
        session = prepare_v2(manager_for(env), env, repo)
        record = read_instances(env, "D04-F-001-CODE")[0]
        path = FixtureStore(env.state).private / record["instance_id"] / record["snapshot"]["name"]
        trusted_bytes = repo.git("show", commits["head"] + ":compose/good.yaml")
        assert path.read_bytes() == trusted_bytes
        if kind == "missing":
            path.unlink()
        elif kind == "truncated":
            path.write_bytes(path.read_bytes()[:-1])
        elif kind == "changed":
            path.write_bytes(b"replacement")
        else:
            target = path.with_name("target")
            target.write_bytes(path.read_bytes())
            path.unlink()
            os.symlink(target, path)
        env.ledger.clear()
        with pytest.raises(FixtureLifecycleError):
            session.run_workload(
                qualify=lambda connections: None, admit=lambda: None,
                launch=lambda: {"pid": 4242, "boot_id": "12345678-1234-4234-8234-123456789abc",
                                "start_ticks": "77"},
                quiesce=lambda identity, timeout: None, observe=lambda identity: "EXITED",
            )
        assert env.ledger == []
        results = FixtureRecovery(
            store=FixtureStore(env.state), registry=env.registry, clock=env.clock
        ).reconcile(operation_id="D04-F-001-CODE")
        assert results[0].phase == FixturePhase.UNCERTAIN.value
        assert results[0].code == "FIXTURE_RECORD_INVALID"
        assert env.ledger == []


def test_f2_filesystem_path_bytes_survive_real_git_preparation_and_recovery(env, tmp_path):
    raw_root = os.path.join(os.fsencode(tmp_path), b"trusted-\xff")
    os.mkdir(raw_root)
    root = Path(os.fsdecode(raw_root))
    repo = GitRepo(root)
    repo.git("init", "-q")
    (root / "compose").mkdir()
    trusted = b"services:\n  rustfs:\n    image: reviewed\n"
    (root / "compose" / "good.yaml").write_bytes(trusted)
    commit = repo.commit("non-utf8 root")
    selection = filesystem_selection(repo)
    assert str(selection.repository_root).endswith("trusted-\udcff")
    assert validate_selection(selection) == selection

    blob = read_trusted_blob(selection, "compose/good.yaml")
    expected_oid = repo.git("rev-parse", commit + ":compose/good.yaml").decode("ascii").strip()
    assert blob.content == trusted
    assert blob.blob_oid == expected_oid
    assert blob.size == len(trusted)
    assert blob.content_sha256 == hashlib.sha256(trusted).hexdigest()

    with engine.single_runner(env.state):
        prepare_v2(manager_for(env), env, repo, selection=selection)
        record = read_instances(env, "D04-F-001-CODE")[0]
        assert record["source_pin"]["root"] == str(selection.repository_root)
        assert record["source_pin"]["blob_oid"] == expected_oid
        assert record["source_pin"]["content_sha256"] == hashlib.sha256(trusted).hexdigest()
        assert len(env.compose.calls("provision")) == 1
        env.ledger.clear()
        results = FixtureRecovery(
            store=FixtureStore(env.state), registry=env.registry, clock=env.clock,
        ).reconcile(operation_id="D04-F-001-CODE")
        assert results[0].cleaned
        assert env.compose.calls("inspect")
        assert env.compose.calls("destroy")


@pytest.mark.parametrize("producer", [
    "top_path", "common_path", "commit_type", "blob_type", "blob_size", "hash_output",
])
def test_f2_malformed_git_metadata_is_a_fixed_source_error_before_effects(
    env, tmp_path, monkeypatch, producer
):
    repo, _commits = make_repo(tmp_path)
    original = fixture_source._run_git
    state = {"triggered": False, "target": None, "type_calls": 0}

    def target(args):
        if producer == "top_path":
            return args[:2] == ["rev-parse", "--show-toplevel"]
        if producer == "common_path":
            return args[:2] == ["rev-parse", "--git-common-dir"]
        if producer == "commit_type":
            return args[:2] == ["cat-file", "-t"] and state["type_calls"] == 1
        if producer == "blob_type":
            return args[:2] == ["cat-file", "-t"] and state["type_calls"] == 2
        if producer == "blob_size":
            return args[:2] == ["cat-file", "-s"]
        return args[:2] == ["hash-object", "--stdin"]

    def substituted(root, args, **kwargs):
        if args[:2] == ["cat-file", "-t"]:
            state["type_calls"] += 1
        if not state["triggered"] and target(args):
            state["triggered"] = True
            state["target"] = list(args)
            return b"\xff\n"
        return original(root, args, **kwargs)

    monkeypatch.setattr(fixture_source, "_run_git", substituted)
    with engine.single_runner(env.state):
        with pytest.raises(FixtureLifecycleError) as exc:
            prepare_v2(manager_for(env), env, repo)
        assert exc.value.code == "FIXTURE_SOURCE_INVALID"
        assert state["triggered"]
        expected_command = {
            "top_path": ["rev-parse", "--show-toplevel"],
            "common_path": ["rev-parse", "--git-common-dir"],
            "commit_type": ["cat-file", "-t"],
            "blob_type": ["cat-file", "-t"],
            "blob_size": ["cat-file", "-s"],
            "hash_output": ["hash-object", "--stdin"],
        }[producer]
        assert state["target"][:2] == expected_command
        assert env.ledger == []
        assert FixtureStore(env.state).operation_paths() == []


def test_f2_surrogate_compose_path_is_a_fixed_source_error_before_effects(env, tmp_path):
    repo, _commits = make_repo(tmp_path)
    with engine.single_runner(env.state):
        with pytest.raises(FixtureLifecycleError) as exc:
            prepare_v2(
                manager_for(env), env, repo,
                specs={"container": owned_spec("compose/caf\udcff.yaml")},
            )
        assert exc.value.code == "FIXTURE_SOURCE_INVALID"
        assert env.ledger == []
        assert FixtureStore(env.state).operation_paths() == []


def test_f2_malformed_persisted_source_pin_path_is_record_invalid(env, tmp_path):
    repo, _commits = make_repo(tmp_path)
    with engine.single_runner(env.state):
        prepare_v2(manager_for(env), env, repo)
        store = FixtureStore(env.state)
        operation = read_operation(env, "D04-F-001-CODE")
        record = read_instances(env, "D04-F-001-CODE")[0]
        damaged = json.loads(json.dumps(record))
        damaged["source_pin"]["path"] = "compose/caf\udcff.yaml"
        with pytest.raises(FixtureSourceError) as exc:
            fixture_source.validate_source_pin(damaged["source_pin"])
        assert exc.value.code == "FIXTURE_RECORD_INVALID"
        store.write_instance(damaged)
        operation_before = store.operation_path(operation["operation_id"]).read_bytes()
        instance_before = store.instance_path(record["instance_id"]).read_bytes()
        env.ledger.clear()
        results = FixtureRecovery(
            store=store, registry=env.registry, clock=env.clock,
        ).reconcile(operation_id="D04-F-001-CODE")
        assert results[0].phase == FixturePhase.UNCERTAIN.value
        assert results[0].code == "FIXTURE_RECORD_INVALID"
        assert not results[0].cleaned
        assert env.ledger == []
        assert store.operation_path(operation["operation_id"]).read_bytes() == operation_before
        assert store.instance_path(record["instance_id"]).read_bytes() == instance_before


@pytest.mark.parametrize(
    ("location", "field"),
    [
        (location, field)
        for location in ("operation", "instance", "source_pin")
        for field in ("root", "common_directory")
    ],
)
def test_f1_persisted_selection_path_codec_error_is_record_invalid(
    env, tmp_path, location, field
):
    repo, _commits = make_repo(tmp_path)
    surrogate = "/tmp/" + "\ud800" + field
    with engine.single_runner(env.state):
        prepare_v2(manager_for(env), env, repo)
        assert len(env.compose.calls("provision")) == 1
        store = FixtureStore(env.state)
        operation = read_operation(env, "D04-F-001-CODE")
        record = read_instances(env, "D04-F-001-CODE")[0]
        assert fixture_source.validate_selection_record(
            record["trusted_selection"]
        ) == record["trusted_selection"]
        assert fixture_source.validate_source_pin(record["source_pin"]) == record["source_pin"]
        damaged_operation = json.loads(json.dumps(operation))
        damaged_record = json.loads(json.dumps(record))
        if location == "operation":
            damaged_operation["trusted_selection"][field] = surrogate
            store.write_operation(damaged_operation)
            with pytest.raises(FixtureSourceError) as exc:
                fixture_source.validate_selection_record(
                    damaged_operation["trusted_selection"]
                )
        elif location == "instance":
            damaged_record["trusted_selection"][field] = surrogate
            store.write_instance(damaged_record)
            with pytest.raises(FixtureSourceError) as exc:
                fixture_source.validate_selection_record(
                    damaged_record["trusted_selection"]
                )
        else:
            damaged_record["source_pin"][field] = surrogate
            store.write_instance(damaged_record)
            with pytest.raises(FixtureSourceError) as exc:
                fixture_source.validate_source_pin(damaged_record["source_pin"])
        assert exc.value.code == "FIXTURE_RECORD_INVALID"
        assert exc.value.detail == (
            "trusted source root is not canonical"
            if field == "root"
            else "trusted common directory is not canonical"
        )
        operation_before = store.operation_path(operation["operation_id"]).read_bytes()
        instance_before = store.instance_path(record["instance_id"]).read_bytes()
        env.ledger.clear()
        results = FixtureRecovery(
            store=store, registry=env.registry, clock=env.clock,
        ).reconcile(operation_id="D04-F-001-CODE")
        assert results[0].phase == FixturePhase.UNCERTAIN.value
        assert results[0].code == "FIXTURE_RECORD_INVALID"
        assert not results[0].cleaned
        assert env.ledger == []
        assert store.operation_path(operation["operation_id"]).read_bytes() == operation_before
        assert store.instance_path(record["instance_id"]).read_bytes() == instance_before
        if location == "operation":
            with pytest.raises(FixtureLifecycleError) as view_exc:
                store.redacted_operation(operation["operation_id"])
            assert view_exc.value.code == "FIXTURE_RECORD_INVALID"
        else:
            view = store.redacted_operation(operation["operation_id"])
            assert view["phase"] == FixturePhase.UNCERTAIN.value
            assert view["phase"] not in (
                FixturePhase.READY.value, FixturePhase.CLEANED.value,
            )
            assert env.ledger == []


def test_f1_malformed_persisted_instance_selection_has_no_effect_authority(env, tmp_path):
    repo, _commits = make_repo(tmp_path)
    with engine.single_runner(env.state):
        session = prepare_v2(manager_for(env), env, repo)
        store = FixtureStore(env.state)
        operation = read_operation(env, "D04-F-001-CODE")
        record = read_instances(env, "D04-F-001-CODE")[0]
        damaged = json.loads(json.dumps(record))
        damaged["trusted_selection"]["root"] = "/tmp/" + "\ud800root"
        store.write_instance(damaged)
        operation_before = store.operation_path(operation["operation_id"]).read_bytes()
        instance_before = store.instance_path(record["instance_id"]).read_bytes()
        env.ledger.clear()
        callbacks: list[str] = []
        with pytest.raises(FixtureLifecycleError):
            session.run_workload(
                qualify=lambda connections: callbacks.append("qualify"),
                admit=lambda connections: callbacks.append("admit"),
                launch=lambda: callbacks.append("launch"),
                quiesce=lambda identity, timeout: callbacks.append("quiesce"),
                observe=lambda identity: "EXITED",
            )
        assert callbacks == []
        assert env.ledger == []
        report = fixture_lifecycle._cleanup_operation(
            store=store,
            registry=env.registry,
            operation=operation,
            instances=[damaged],
            workload_cleared=True,
            error=None,
        )
        assert report.phase == FixturePhase.UNCERTAIN.value
        assert env.ledger == []
        assert store.operation_path(operation["operation_id"]).read_bytes() == operation_before
        assert store.instance_path(record["instance_id"]).read_bytes() == instance_before
        view = store.redacted_operation(operation["operation_id"])
        assert view["phase"] == FixturePhase.UNCERTAIN.value
        assert view["phase"] not in (FixturePhase.READY.value, FixturePhase.CLEANED.value)
        assert env.ledger == []


@pytest.mark.parametrize("field", ["root", "common_directory"])
def test_f1_selection_path_filesystem_error_is_record_invalid(monkeypatch, field):
    target = "/tmp/realpath-" + field
    record = {
        "root": "/tmp/valid-root",
        "common_directory": "/tmp/valid-common",
        "commit": "a" * 40,
    }
    record[field] = target
    original = fixture_source.os.path.realpath

    def failing(value):
        if value == target:
            raise OSError("injected realpath failure")
        return original(value)

    monkeypatch.setattr(fixture_source.os.path, "realpath", failing)
    with pytest.raises(FixtureSourceError) as exc:
        fixture_source.validate_selection_record(record)
    assert exc.value.code == "FIXTURE_RECORD_INVALID"
    assert exc.value.detail == (
        "trusted source root is not canonical"
        if field == "root"
        else "trusted common directory is not canonical"
    )

# ---------------------------------------------------------------------------
# A: attestations and admission boundaries
# ---------------------------------------------------------------------------


def test_c1_independent_canonical_reference_pins_literal_bytes_and_sha():
    value = {"z": "café", "a": [2, 1]}
    literal = b'{"a":[2,1],"z":"caf\xc3\xa9"}'
    assert reference_canonical_bytes(value) == literal
    assert reference_digest(value) == hashlib.sha256(literal).hexdigest()

    escaped = b'{"a":[2,1],"z":"caf\\u00e9"}'
    noncompact = b'{"a": [2, 1], "z": "caf\xc3\xa9"}'
    assert escaped != literal
    assert noncompact != literal
    assert hashlib.sha256(escaped).hexdigest() != reference_digest(value)
    assert hashlib.sha256(noncompact).hexdigest() != reference_digest(value)


def test_a1_valid_attestation_digests_gate_one_fake_provision(env, tmp_path):
    repo, _commits = make_repo(tmp_path)

    def non_ascii_topology(request):
        topology = _default_topology(request)
        topology["environment"] = [{"name": "RUSTFS_LOG_LEVEL", "value": "café"}]
        return topology

    env.attestor.factory = non_ascii_topology
    with engine.single_runner(env.state):
        session = prepare_v2(manager_for(env), env, repo)
        record = read_instances(env, "D04-F-001-CODE")[0]
        assert record["schema"] == SCHEMA_V2
        assert record["topology"]["environment"] == [
            {"name": "RUSTFS_LOG_LEVEL", "value": "café"},
        ]
        assert record["topology_digest"] == reference_digest(record["topology"])
        assert record["binding_digest"] == reference_digest(record["binding"])
        assert record["binding"]["topology_digest"] == record["topology_digest"]
        assert record["binding"]["instance_id"] == record["instance_id"]
        assert record["binding"]["operation_id"] == record["operation_id"]
        escaped_topology_digest = hashlib.sha256(
            json.dumps(
                record["topology"], sort_keys=True, separators=(",", ":"), ensure_ascii=True,
            ).encode("utf-8")
        ).hexdigest()
        assert escaped_topology_digest != record["topology_digest"]
        assert len(env.compose.calls("provision")) == 1
        assert len(env.compose.calls("destroy")) == 0
        session.abort()
        assert env.compose.calls("destroy")


@pytest.mark.parametrize("field", [
    "source", "topology_digest", "topology_content", "topology_version",
    "instance", "operation", "port", "resource", "slot",
])
def test_a2_perturbed_attestation_pins_are_uncertain_without_callbacks(env, tmp_path, field):
    repo, _commits = make_repo(tmp_path)
    with engine.single_runner(env.state):
        prepare_v2(manager_for(env), env, repo)
        assert env.compose.calls("provision")
        env.ledger.clear()
        record = read_instances(env, "D04-F-001-CODE")[0]
        damaged = json.loads(json.dumps(record))
        if field == "source":
            damaged["topology"]["source_content_sha256"] = "0" * 64
        elif field == "topology_digest":
            damaged["topology_digest"] = "0" * 64
        elif field == "topology_content":
            damaged["topology"]["service"] = "other"
        elif field == "topology_version":
            damaged["topology"]["version"] = 2
        elif field == "instance":
            damaged["binding"]["instance_id"] = "0" * 32
        elif field == "operation":
            damaged["binding"]["operation_id"] = "OTHER-CODE"
        elif field == "port":
            damaged["binding"]["ports"][0]["container_port"] += 1
        elif field == "resource":
            damaged["binding"]["container_name"] = damaged["binding"]["network_name"]
        else:
            damaged["binding"]["secret_slots"] = []
        FixtureStore(env.state).write_instance(damaged)
        results = FixtureRecovery(
            store=FixtureStore(env.state), registry=env.registry, clock=env.clock
        ).reconcile(operation_id="D04-F-001-CODE")
        assert results[0].phase == FixturePhase.UNCERTAIN.value
        assert results[0].code == "FIXTURE_RECORD_INVALID"
        assert not results[0].cleaned
        assert env.ledger == []
        assert FixtureStore(env.state).read_instance(record["instance_id"]) is not None


@pytest.mark.parametrize(("kind", "detail"), [
    ("stale_topology_digest", "symbolic topology digest does not match its object"),
    ("stale_topology_content", "symbolic topology digest does not match its object"),
    ("stale_binding_content", "instance binding digest does not match its object"),
])
def test_a2_stale_digest_is_the_first_rejection_and_blocks_every_effect(
    env, tmp_path, kind, detail
):
    repo, _commits = make_repo(tmp_path)
    with engine.single_runner(env.state):
        session = prepare_v2(manager_for(env), env, repo)
        assert len(env.compose.calls("provision")) == 1
        env.ledger.clear()
        store = FixtureStore(env.state)
        operation = read_operation(env, "D04-F-001-CODE")
        record = read_instances(env, "D04-F-001-CODE")[0]
        assert record["topology_digest"] == reference_digest(record["topology"])
        assert record["binding_digest"] == reference_digest(record["binding"])

        damaged = json.loads(json.dumps(record))
        if kind == "stale_topology_digest":
            damaged["topology_digest"] = "0" * 64
            assert damaged["topology_digest"] != reference_digest(damaged["topology"])
        elif kind == "stale_topology_content":
            damaged["topology"]["healthcheck"]["retries"] = 4
            assert damaged["topology"] != record["topology"]
            assert damaged["topology_digest"] == reference_digest(record["topology"])
            assert damaged["topology_digest"] != reference_digest(damaged["topology"])
        else:
            damaged["binding"]["container_name"] = "alternate-" + record["instance_id"]
            assert damaged["binding"] != record["binding"]
            assert damaged["binding_digest"] == reference_digest(record["binding"])
            assert damaged["binding_digest"] != reference_digest(damaged["binding"])
        store.write_instance(damaged)
        operation_before = store.operation_path(operation["operation_id"]).read_bytes()
        instance_before = store.instance_path(record["instance_id"]).read_bytes()
        env.ledger.clear()

        with pytest.raises(FixtureLifecycleError) as exc:
            fixture_lifecycle._validate_instance(
                damaged,
                expected_operation_id=operation["operation_id"],
                store=store,
                operation=operation,
            )
        assert exc.value.code == "FIXTURE_RECORD_INVALID"
        assert exc.value.detail == detail

        results = FixtureRecovery(
            store=store, registry=env.registry, clock=env.clock,
        ).reconcile(operation_id="D04-F-001-CODE")
        assert results[0].phase == FixturePhase.UNCERTAIN.value
        assert results[0].code == "FIXTURE_RECORD_INVALID"
        assert not results[0].cleaned
        assert env.ledger == []
        assert store.operation_path(operation["operation_id"]).read_bytes() == operation_before
        assert store.instance_path(record["instance_id"]).read_bytes() == instance_before

        callbacks: list[str] = []
        with pytest.raises(FixtureLifecycleError):
            session.run_workload(
                qualify=lambda connections: callbacks.append("qualify"),
                admit=lambda connections: callbacks.append("admit"),
                launch=lambda: callbacks.append("launch"),
                quiesce=lambda identity, timeout: callbacks.append("quiesce"),
                observe=lambda identity: "EXITED",
            )
        assert callbacks == []
        assert env.ledger == []

        report = fixture_lifecycle._cleanup_operation(
            store=store,
            registry=env.registry,
            operation=operation,
            instances=[damaged],
            workload_cleared=True,
            error=None,
        )
        assert report.phase == FixturePhase.UNCERTAIN.value
        assert env.ledger == []
        assert store.operation_path(operation["operation_id"]).read_bytes() == operation_before
        assert store.instance_path(record["instance_id"]).read_bytes() == instance_before

        view = store.redacted_operation("D04-F-001-CODE")
        assert view["phase"] == FixturePhase.UNCERTAIN.value
        assert view["phase"] not in (
            FixturePhase.READY.value, FixturePhase.CLEANED.value,
        )
        assert env.ledger == []


def test_a2_disposable_topology_digest_guard_bypass_reaches_fake_inspect(
    env, tmp_path, monkeypatch
):
    repo, _commits = make_repo(tmp_path)
    with engine.single_runner(env.state):
        prepare_v2(manager_for(env), env, repo)
        store = FixtureStore(env.state)
        record = read_instances(env, "D04-F-001-CODE")[0]
        damaged = json.loads(json.dumps(record))
        damaged["topology"]["healthcheck"]["retries"] = 4
        assert damaged["topology_digest"] != reference_digest(damaged["topology"])
        store.write_instance(damaged)
        env.ledger.clear()

        original_digest = fixture_lifecycle.canonical_digest

        def stale_topology_digest(value):
            if value == damaged["topology"]:
                return record["topology_digest"]
            return original_digest(value)

        monkeypatch.setattr(
            fixture_lifecycle, "canonical_digest", stale_topology_digest,
        )
        results = FixtureRecovery(
            store=store, registry=env.registry, clock=env.clock,
        ).reconcile(operation_id="D04-F-001-CODE")
        assert env.compose.calls("inspect")
        assert env.compose.calls("destroy")
        assert results[0].cleaned


def test_f2_persisted_unencodable_topology_text_is_record_invalid(env, tmp_path):
    repo, _commits = make_repo(tmp_path)

    def non_ascii_topology(request):
        topology = _default_topology(request)
        topology["environment"] = [{"name": "RUSTFS_LOG_LEVEL", "value": "café"}]
        return topology

    env.attestor.factory = non_ascii_topology
    with engine.single_runner(env.state):
        session = prepare_v2(manager_for(env), env, repo)
        assert len(env.compose.calls("provision")) == 1
        store = FixtureStore(env.state)
        operation = read_operation(env, "D04-F-001-CODE")
        record = read_instances(env, "D04-F-001-CODE")[0]
        spec = fixture_lifecycle._restore_spec(record["spec"])
        assert record["topology"]["environment"] == [
            {"name": "RUSTFS_LOG_LEVEL", "value": "café"},
        ]
        assert fixture_attestation.validate_topology_record(record["topology"], spec=spec)
        assert record["topology_digest"] == reference_digest(record["topology"])
        assert record["binding_digest"] == reference_digest(record["binding"])
        assert fixture_source.validate_selection_record(
            record["trusted_selection"]
        ) == record["trusted_selection"]

        damaged = json.loads(json.dumps(record))
        damaged["topology"]["environment"][0]["value"] = "\ud800"
        assert damaged["topology_digest"] == record["topology_digest"]
        with pytest.raises(fixture_attestation.AttestationError) as unencodable:
            fixture_attestation.validate_topology_record(damaged["topology"], spec=spec)
        assert unencodable.value.detail == "environment value is invalid"

        store.write_instance(damaged)
        operation_before = store.operation_path(operation["operation_id"]).read_bytes()
        instance_before = store.instance_path(record["instance_id"]).read_bytes()
        env.ledger.clear()
        with pytest.raises(FixtureLifecycleError) as direct:
            fixture_lifecycle._validate_instance(
                damaged,
                expected_operation_id=operation["operation_id"],
                store=store,
                operation=operation,
            )
        assert direct.value.code == "FIXTURE_RECORD_INVALID"
        assert direct.value.detail == "symbolic topology attestation is invalid"

        results = FixtureRecovery(
            store=store, registry=env.registry, clock=env.clock,
        ).reconcile(operation_id="D04-F-001-CODE")
        assert results[0].phase == FixturePhase.UNCERTAIN.value
        assert results[0].code == "FIXTURE_RECORD_INVALID"
        assert not results[0].cleaned
        assert env.ledger == []
        assert store.operation_path(operation["operation_id"]).read_bytes() == operation_before
        assert store.instance_path(record["instance_id"]).read_bytes() == instance_before

        callbacks: list[str] = []
        with pytest.raises(FixtureLifecycleError):
            session.run_workload(
                qualify=lambda connections: callbacks.append("qualify"),
                admit=lambda connections: callbacks.append("admit"),
                launch=lambda: callbacks.append("launch"),
                quiesce=lambda identity, timeout: callbacks.append("quiesce"),
                observe=lambda identity: "EXITED",
            )
        assert callbacks == []
        assert env.ledger == []

        report = fixture_lifecycle._cleanup_operation(
            store=store,
            registry=env.registry,
            operation=operation,
            instances=[damaged],
            workload_cleared=True,
            error=None,
        )
        assert report.phase == FixturePhase.UNCERTAIN.value
        assert env.ledger == []
        assert store.operation_path(operation["operation_id"]).read_bytes() == operation_before
        assert store.instance_path(record["instance_id"]).read_bytes() == instance_before

        view = store.redacted_operation(operation["operation_id"])
        assert view["phase"] == FixturePhase.UNCERTAIN.value
        assert view["phase"] not in (FixturePhase.READY.value, FixturePhase.CLEANED.value)
        assert env.ledger == []


def test_f2_unencodable_attested_topology_is_fixed_admission_failure(env, tmp_path):
    repo, _commits = make_repo(tmp_path)

    def surrogate_topology(request):
        topology = _default_topology(request)
        topology["environment"] = [{"name": "RUSTFS_LOG_LEVEL", "value": "\ud800"}]
        return topology

    env.attestor.factory = surrogate_topology
    with engine.single_runner(env.state):
        with pytest.raises(FixtureLifecycleError) as exc:
            prepare_v2(manager_for(env), env, repo)
        assert exc.value.code == "FIXTURE_ADMISSION_FAILED"
        assert env.ledger == []
        assert FixtureStore(env.state).operation_paths() == []


@pytest.mark.parametrize("label", ["healthcheck argument", "volume target"])
def test_f2_shared_text_rule_requires_utf8_encodable_unicode(label):
    assert fixture_attestation._text("café", label) == "café"
    with pytest.raises(fixture_attestation.AttestationError) as exc:
        fixture_attestation._text("\ud800", label)
    assert exc.value.detail == label + " is invalid"


@pytest.mark.parametrize(("kind", "detail"), [
    ("topology", "symbolic topology attestation is invalid"),
    ("binding", "instance binding attestation is invalid"),
])
def test_f2_persisted_canonical_digest_error_maps_to_record_invalid(
    env, tmp_path, monkeypatch, kind, detail
):
    repo, _commits = make_repo(tmp_path)
    with engine.single_runner(env.state):
        prepare_v2(manager_for(env), env, repo)
        store = FixtureStore(env.state)
        operation = read_operation(env, "D04-F-001-CODE")
        record = read_instances(env, "D04-F-001-CODE")[0]
        fixture_lifecycle._validate_instance(
            record,
            expected_operation_id=operation["operation_id"],
            store=store,
            operation=operation,
        )
        original = fixture_lifecycle.canonical_digest
        target = record["topology"] if kind == "topology" else record["binding"]

        def injected(value):
            if value == target:
                raise fixture_attestation.AttestationError(
                    "injected canonicalization failure"
                )
            return original(value)

        monkeypatch.setattr(fixture_lifecycle, "canonical_digest", injected)
        env.ledger.clear()
        with pytest.raises(FixtureLifecycleError) as exc:
            fixture_lifecycle._validate_instance(
                record,
                expected_operation_id=operation["operation_id"],
                store=store,
                operation=operation,
            )
        assert exc.value.code == "FIXTURE_RECORD_INVALID"
        assert exc.value.detail == detail
        assert env.ledger == []


def test_f2_preparation_binding_digest_error_is_fixed_admission_failure(
    env, tmp_path, monkeypatch
):
    repo, _commits = make_repo(tmp_path)
    original = fixture_lifecycle.canonical_digest

    def injected(value):
        if (
            isinstance(value, dict)
            and "container_name" in value
            and "topology_digest" in value
        ):
            raise fixture_attestation.AttestationError(
                "injected binding canonicalization failure"
            )
        return original(value)

    monkeypatch.setattr(fixture_lifecycle, "canonical_digest", injected)
    with engine.single_runner(env.state):
        with pytest.raises(FixtureLifecycleError) as exc:
            prepare_v2(manager_for(env), env, repo)
        assert exc.value.code == "FIXTURE_ADMISSION_FAILED"
        assert env.ledger == []
        assert FixtureStore(env.state).operation_paths() == []


def test_a3_unsorted_duplicate_and_missing_trusted_inputs_are_rejected(env, tmp_path):
    repo, _commits = make_repo(tmp_path)
    with engine.single_runner(env.state):
        env.attestor.factory = lambda request: {
            **_default_topology(request),
            "ports": list(reversed(_default_topology(request)["ports"])),
        }
        with pytest.raises(FixtureLifecycleError, match="FIXTURE_ADMISSION_FAILED"):
            prepare_v2(manager_for(env), env, repo)
        assert env.ledger == []
        assert FixtureStore(env.state).operation_paths() == []
        env.attestor.factory = _default_topology
        env.allocator.factory = lambda request: {
            **FakeAllocator([]).allocate(request),
            "container_name": "same-name",
            "network_name": "same-name",
        }
        with pytest.raises(FixtureLifecycleError, match="FIXTURE_ADMISSION_FAILED"):
            prepare_v2(manager_for(env), env, repo)
        assert env.ledger == []
        with pytest.raises(FixtureLifecycleError, match="FIXTURE_CONFIG_INVALID"):
            manager_for(env).prepare_v2(
                operation_id="D04-F-002-CODE", pr_id="D04-F", stage="CODE",
                fixture_ids=["container"], specs={"container": owned_spec()},
                selection=repo.selection(), attestor=None, allocator=env.allocator,
            )
        assert env.ledger == []
        env.attestor.factory = lambda request: {
            **_default_topology(request), "unexpected": "field",
        }
        with pytest.raises(FixtureLifecycleError, match="FIXTURE_ADMISSION_FAILED"):
            prepare_v2(manager_for(env), env, repo)
        assert env.ledger == []


@pytest.mark.parametrize("boundary", ["operation", "instance", "scratch", "snapshot"])
def test_a4_intent_only_crashes_finish_local_cleanup_without_callbacks(
    env, tmp_path, monkeypatch, boundary
):
    repo, _commits = make_repo(tmp_path)
    with engine.single_runner(env.state):
        manager = manager_for(env)
        if boundary == "operation":
            crash_writes(manager.store, instance_after=0)
        elif boundary == "instance":
            def crash(*args, **kwargs):
                raise SimulatedCrash()
            monkeypatch.setattr(manager.store, "private_directory", crash)
        elif boundary == "scratch":
            original = manager.store.private_directory
            def crash_after_create(*args, **kwargs):
                original(*args, **kwargs)
                raise SimulatedCrash()
            monkeypatch.setattr(manager.store, "private_directory", crash_after_create)
        else:
            def crash(*args, **kwargs):
                raise SimulatedCrash()
            monkeypatch.setattr(fixture_lifecycle, "_publish_snapshot", crash)
        with pytest.raises(SimulatedCrash):
            prepare_v2(manager, env, repo)
        if "write_instance" in manager.store.__dict__:
            del manager.store.write_instance
        if "write_operation" in manager.store.__dict__:
            del manager.store.write_operation
        operation = read_operation(env, "D04-F-001-CODE")
        assert operation["phase"] == FixturePhase.INTENT.value
        env.ledger.clear()
        results = FixtureRecovery(
            store=FixtureStore(env.state), registry=env.registry, clock=env.clock
        ).reconcile(operation_id="D04-F-001-CODE")
        if boundary == "operation":
            assert results[0].phase == FixturePhase.UNCERTAIN.value
            assert read_instances(env, "D04-F-001-CODE") == [None]
        else:
            assert results[0].cleaned
            assert results[0].phase == FixturePhase.CLEANED.value
            cleaned = read_instances(env, "D04-F-001-CODE")
            assert cleaned[0]["source_pin"]["path"] == "compose/good.yaml"
            assert all(record["source_pin"] == cleaned[0]["source_pin"] for record in cleaned)
        assert env.ledger == []


def test_a5_post_provisioning_missing_snapshot_is_uncertain_without_callbacks(env, tmp_path):
    repo, _commits = make_repo(tmp_path)
    with engine.single_runner(env.state):
        prepare_v2(manager_for(env), env, repo)
        record = read_instances(env, "D04-F-001-CODE")[0]
        path = FixtureStore(env.state).private / record["instance_id"] / record["snapshot"]["name"]
        path.unlink()
        env.ledger.clear()
        results = FixtureRecovery(
            store=FixtureStore(env.state), registry=env.registry, clock=env.clock
        ).reconcile(operation_id="D04-F-001-CODE")
        assert results[0].phase == FixturePhase.UNCERTAIN.value
        assert not results[0].cleaned
        assert env.ledger == []
        assert read_operation(env, "D04-F-001-CODE")["phase"] == FixturePhase.UNCERTAIN.value


def test_a6_changed_pin_stales_session_before_callbacks(env, tmp_path):
    repo, _commits = make_repo(tmp_path)
    callbacks: list[str] = []
    with engine.single_runner(env.state):
        session = prepare_v2(manager_for(env), env, repo)
        record = read_instances(env, "D04-F-001-CODE")[0]
        damaged = json.loads(json.dumps(record))
        damaged["binding"]["secret_slots"] = []
        FixtureStore(env.state).write_instance(damaged)
        env.ledger.clear()
        with pytest.raises(FixtureLifecycleError):
            session.run_workload(
                qualify=lambda connections: callbacks.append("qualify"),
                admit=lambda: callbacks.append("admit"),
                launch=lambda: callbacks.append("launch"),
                quiesce=lambda identity, timeout: callbacks.append("quiesce"),
                observe=lambda identity: "EXITED",
            )
        assert callbacks == []
        assert env.ledger == []


# ---------------------------------------------------------------------------
# E: typed external isolation and namespace allocation
# ---------------------------------------------------------------------------


def test_e1_external_isolation_allocates_distinct_namespaces_and_admits_workload(env, tmp_path):
    repo, _commits = make_repo(tmp_path)
    spec = s3_spec()
    with engine.single_runner(env.state):
        first = prepare_v2(
            manager_for(env), env, repo, specs={"alpha": spec},
            operation_id="D04-F-001-CODE",
        )
        first_record = read_instances(env, "D04-F-001-CODE")[0]
        namespace = first_record["namespace"]
        assert namespace == "cg-" + first_record["instance_id"]
        assert first.connections[0].environment["ALPHA_BUCKET"] == namespace
        first.abort()
        second = prepare_v2(
            manager_for(env), env, repo, specs={"alpha": spec},
            operation_id="D04-F-002-CODE",
        )
        second_record = read_instances(env, "D04-F-002-CODE")[0]
        assert second_record["namespace"] != namespace
        assert second.connections[0].environment["ALPHA_BUCKET"] == second_record["namespace"]
        callbacks: list[str] = []
        outcome = second.run_workload(
            qualify=lambda connections: callbacks.append("qualify"),
            admit=lambda: callbacks.append("admit"),
            launch=lambda: {"pid": 1, "boot_id": "12345678-1234-4234-8234-123456789abc",
                            "start_ticks": "1"},
            quiesce=lambda identity, timeout: callbacks.append("quiesce"),
            observe=lambda identity: "EXITED",
        )
        assert callbacks == ["qualify", "admit", "quiesce"]
        assert outcome.redacted["phase"] == FixturePhase.CLEANED.value
        assert env.external.calls("destroy") == []


def test_e1_checked_in_external_isolation_target_parses():
    raw = tomllib.loads(
        (Path(__file__).resolve().parents[1]
         / "docs" / "roadmap" / "fixtures" / "EXTERNAL_ISOLATION_TARGET.toml").read_text()
    )
    spec = parse_fixture_specs(raw["fixtures"])["rustfs"]
    assert spec.isolation is not None
    assert spec.isolation.mode == "s3-bucket"
    assert spec.isolation.namespace_export == "QUERVANT_RUSTFS_BUCKET"
    assert len(spec.exports) == 5
    assert spec.exports["QUERVANT_RUSTFS_BUCKET"] == "${namespace}"
    assert dict(spec.exports) == {
        "QUERVANT_RUSTFS_ENDPOINT": "${env.QUERVANT_RUSTFS_ENDPOINT}",
        "QUERVANT_RUSTFS_REGION": "${env.QUERVANT_RUSTFS_REGION}",
        "QUERVANT_RUSTFS_BUCKET": "${namespace}",
        "QUERVANT_RUSTFS_ACCESS_KEY": "${env.QUERVANT_RUSTFS_ACCESS_KEY}",
        "QUERVANT_RUSTFS_SECRET_KEY": "${env.QUERVANT_RUSTFS_SECRET_KEY}",
    }


def test_e2_legacy_external_still_parses_but_v2_admission_rejects(env, tmp_path):
    repo, _commits = make_repo(tmp_path)
    legacy = legacy_external_spec()
    assert legacy.isolation is None
    assert dict(legacy.exports) == {
        "ALPHA_ENDPOINT": "${env.ALPHA_ENDPOINT}",
        "ALPHA_REGION": "${env.ALPHA_REGION}",
        "ALPHA_BUCKET": "${env.ALPHA_BUCKET}",
        "ALPHA_ACCESS": "${env.ALPHA_ACCESS}",
        "ALPHA_SECRET": "${env.ALPHA_SECRET}",
    }
    with engine.single_runner(env.state):
        with pytest.raises(FixtureLifecycleError, match="FIXTURE_CONFIG_INVALID"):
            prepare_v2(manager_for(env), env, repo, specs={"alpha": legacy})
        assert env.ledger == []
        assert FixtureStore(env.state).operation_paths() == []


def test_e3_parser_rejects_incomplete_or_ambiguous_isolation_policies():
    base = {
        "provider": "external",
        "settings": {
            "environment": ["ALPHA_ENDPOINT", "ALPHA_REGION", "ALPHA_ACCESS", "ALPHA_SECRET"],
        },
        "readiness": {
            "type": "s3",
            "endpoint": "${env.ALPHA_ENDPOINT}",
            "region": "${env.ALPHA_REGION}",
            "access_key": "${env.ALPHA_ACCESS}",
            "secret_key": "${env.ALPHA_SECRET}",
        },
        "exports": {
            "ALPHA_ENDPOINT": "${env.ALPHA_ENDPOINT}",
            "ALPHA_REGION": "${env.ALPHA_REGION}",
            "ALPHA_ACCESS": "${env.ALPHA_ACCESS}",
            "ALPHA_SECRET": "${env.ALPHA_SECRET}",
            "ALPHA_BUCKET": "${namespace}",
        },
    }
    invalid = []
    for isolation in (
        {}, {"namespace_export": "ALPHA_BUCKET"}, {"mode": "other"},
        {"mode": "s3-bucket"}, {"mode": "s3-bucket", "namespace_export": "ALPHA_BUCKET", "extra": 1},
        {"mode": "probe-only", "namespace_export": "ALPHA_BUCKET"},
    ):
        item = json.loads(json.dumps(base))
        item["settings"]["isolation"] = isolation
        invalid.append(item)
    item = json.loads(json.dumps(base))
    item["settings"]["isolation"] = {"mode": "s3-bucket", "namespace_export": "ALPHA_BUCKET"}
    item["readiness"]["type"] = "http"
    invalid.append(item)
    item = json.loads(json.dumps(base))
    item["settings"]["isolation"] = {"mode": "s3-bucket", "namespace_export": "ALPHA_BUCKET"}
    del item["exports"]
    invalid.append(item)
    item = json.loads(json.dumps(base))
    item["settings"]["isolation"] = {"mode": "s3-bucket", "namespace_export": "ALPHA_BUCKET"}
    item["exports"]["ALPHA_EXTRA"] = "${namespace}"
    invalid.append(item)
    item = json.loads(json.dumps(base))
    item["settings"]["isolation"] = {"mode": "s3-bucket", "namespace_export": "ALPHA_BUCKET"}
    item["settings"]["environment"].append("ALPHA_BUCKET")
    invalid.append(item)
    item = json.loads(json.dumps(base))
    item["settings"]["isolation"] = {"mode": "s3-bucket", "namespace_export": "OTHER_BUCKET"}
    invalid.append(item)
    for definition in invalid:
        with pytest.raises(FixtureSpecError, match="FIXTURE_CONFIG_INVALID"):
            parse_fixture_specs({"alpha": definition})


def test_e3_returned_namespace_must_match_the_allocation(env, tmp_path):
    repo, _commits = make_repo(tmp_path)
    env.external.connection_override = {
        "ALPHA_ENDPOINT": "http://127.0.0.1", "ALPHA_REGION": "us-east-1",
        "ALPHA_ACCESS": "access", "ALPHA_SECRET": "secret", "ALPHA_BUCKET": "cg-" + "0" * 32,
    }
    with engine.single_runner(env.state):
        with pytest.raises(FixturePreparationError, match="FIXTURE_EXPORT_MISMATCH"):
            prepare_v2(manager_for(env), env, repo, specs={"alpha": s3_spec()})
        assert env.external.calls("destroy") == []


def test_e3_namespace_export_valid_control_and_one_field_mutation(env, tmp_path):
    repo, _commits = make_repo(tmp_path)
    with engine.single_runner(env.state):
        session = prepare_v2(
            manager_for(env), env, repo, specs={"alpha": s3_spec()},
        )
        record = read_instances(env, "D04-F-001-CODE")[0]
        expected_namespace = "cg-" + record["instance_id"]
        assert record["namespace"] == expected_namespace
        assert session.connections[0].environment["ALPHA_BUCKET"] == expected_namespace
        assert env.external.calls("await_ready")
        session.abort()
        assert env.external.calls("destroy") == []

        wrong_namespace = "cg-" + "0" * 32
        assert wrong_namespace != expected_namespace
        env.external.connection_override = {
            "ALPHA_ENDPOINT": "http://127.0.0.1",
            "ALPHA_REGION": "us-east-1",
            "ALPHA_ACCESS": "access",
            "ALPHA_SECRET": "secret",
            "ALPHA_BUCKET": wrong_namespace,
        }
        env.ledger.clear()
        with pytest.raises(FixturePreparationError, match="FIXTURE_EXPORT_MISMATCH"):
            prepare_v2(
                manager_for(env), env, repo, specs={"alpha": s3_spec()},
                operation_id="D04-F-002-CODE",
            )
        assert env.external.calls("inspect") == []
        assert env.external.calls("destroy") == []


def test_e4_probe_only_parses_but_cannot_reach_a_workload(env, tmp_path):
    repo, _commits = make_repo(tmp_path)
    spec = probe_only_spec()
    assert spec.isolation is not None and spec.isolation.mode == "probe-only"
    assert dict(spec.exports) == {}
    with engine.single_runner(env.state):
        with pytest.raises(FixtureLifecycleError, match="FIXTURE_CONFIG_INVALID"):
            prepare_v2(manager_for(env), env, repo, specs={"probe": spec})
        assert env.ledger == []
    callbacks: list[str] = []
    session = FixtureSession(
        store=FixtureStore(env.state), registry=env.registry, clock=env.clock,
        operation=None,
        records=[{"schema": SCHEMA_V2, "isolation": {"mode": "probe-only"}}],
        connections=(FixtureConnection({}),),
    )
    with pytest.raises(FixtureExecutionError, match="FIXTURE_ADMISSION_FAILED"):
        session.run_workload(
            qualify=lambda connections: callbacks.append("qualify"),
            admit=lambda: callbacks.append("admit"),
            launch=lambda: callbacks.append("launch"),
            quiesce=lambda identity, timeout: callbacks.append("quiesce"),
        )
    assert callbacks == []


def test_e5_namespace_collision_is_rejected_without_reuse(env, tmp_path, monkeypatch):
    repo, _commits = make_repo(tmp_path)
    spec = s3_spec()
    with engine.single_runner(env.state):
        first = prepare_v2(
            manager_for(env), env, repo, specs={"alpha": spec}, operation_id="D04-F-001-CODE",
        )
        existing = read_instances(env, "D04-F-001-CODE")[0]["namespace"]
        first.abort()
        manager = manager_for(env)
        monkeypatch.setattr(manager, "_allocate_namespace", lambda instance_id: existing)
        env.ledger.clear()
        with pytest.raises(FixtureLifecycleError, match="FIXTURE_IDENTITY_MISMATCH"):
            prepare_v2(manager, env, repo, specs={"alpha": spec}, operation_id="D04-F-002-CODE")
        assert env.ledger == []
        assert read_operation(env, "D04-F-002-CODE") is None


# ---------------------------------------------------------------------------
# J: versioned recovery, compatibility and redaction
# ---------------------------------------------------------------------------


def test_j1_v1_evidence_is_unchanged_and_concrete_registration_refuses_effects(env, tmp_path):
    with engine.single_runner(env.state):
        manager = manager_for(env)
        crash_writes(manager.store, instance_after=1)
        with pytest.raises(SimulatedCrash):
            manager.prepare(
                operation_id="D04-F-001-CODE", pr_id="D04-F", stage="CODE",
                fixture_ids=["container"], specs={"container": owned_spec()},
                trusted_root=tmp_path, source_revision="candidate-revision",
            )
        operation = read_operation(env, "D04-F-001-CODE")
        record = read_instances(env, "D04-F-001-CODE")[0]
        assert operation["schema"] == SCHEMA_V1
        assert "trusted_selection" not in operation
        assert record["schema"] == SCHEMA_V1
        assert "source_pin" not in record and "topology" not in record
        assert operation["trusted_source"]["revision"] == "candidate-revision"
        env.ledger.clear()
        concrete = FixtureRegistry(
            {"podman-compose": env.compose, "external": env.external},
            v2_only={"podman-compose"},
        )
        results = FixtureRecovery(
            store=FixtureStore(env.state), registry=concrete, clock=env.clock
        ).reconcile(operation_id="D04-F-001-CODE")
        assert results[0].phase == FixturePhase.UNCERTAIN.value
        assert not results[0].cleaned
        assert env.ledger == []
        assert read_operation(env, "D04-F-001-CODE")["schema"] == SCHEMA_V1


def test_j2_v2_recovery_uses_pinned_source_despite_changed_worktree(env, tmp_path):
    repo, _commits = make_repo(tmp_path)
    with engine.single_runner(env.state):
        prepare_v2(manager_for(env), env, repo)
        original = read_instances(env, "D04-F-001-CODE")[0]
        (repo.root / "compose" / "good.yaml").write_bytes(b"candidate replacement")
        repo.commit("candidate")
        changed = owned_spec(compose_file="compose/new.yaml")
        (repo.root / "compose" / "new.yaml").write_bytes(b"new")
        repo.commit("new source")
        env.ledger.clear()
        results = FixtureRecovery(
            store=FixtureStore(env.state), registry=env.registry, clock=env.clock
        ).reconcile(operation_id="D04-F-001-CODE")
        assert results[0].cleaned
        assert results[0].phase == FixturePhase.CLEANED.value
        assert env.compose.calls("inspect")
        assert env.compose.calls("destroy")
        final = read_instances(env, "D04-F-001-CODE")[0]
        assert final["source_pin"] == original["source_pin"]
        assert final["spec"]["settings"]["compose_file"] == "compose/good.yaml"
        assert final["spec"]["settings"] != changed.settings


@pytest.mark.parametrize("damage", ["unknown_operation", "unknown_instance", "mixed", "one_sided"])
def test_j3_unknown_or_mixed_schema_and_altered_pins_retain_records(env, tmp_path, damage):
    repo, _commits = make_repo(tmp_path)
    with engine.single_runner(env.state):
        prepare_v2(manager_for(env), env, repo)
        store = FixtureStore(env.state)
        operation = read_operation(env, "D04-F-001-CODE")
        record = read_instances(env, "D04-F-001-CODE")[0]
        if damage == "unknown_operation":
            operation["schema"] = "codegrinder.fixture.lifecycle/999"
            store.write_operation(operation)
        elif damage == "unknown_instance":
            record["schema"] = "codegrinder.fixture.lifecycle/999"
            store.write_instance(record)
        elif damage == "mixed":
            record["schema"] = SCHEMA_V1
            store.write_instance(record)
        else:
            record["trusted_selection"]["commit"] = "0" * 40
            store.write_instance(record)
        before_operation = store.operation_path(operation["operation_id"]).read_bytes()
        before_instance = store.instance_path(record["instance_id"]).read_bytes()
        env.ledger.clear()
        results = FixtureRecovery(store=store, registry=env.registry, clock=env.clock).reconcile()
        assert any(result.phase == FixturePhase.UNCERTAIN.value for result in results)
        assert all(result.code == "FIXTURE_RECORD_INVALID" for result in results)
        assert env.ledger == []
        assert store.operation_path(operation["operation_id"]).read_bytes() == before_operation
        assert store.instance_path(record["instance_id"]).read_bytes() == before_instance


def test_j4_v2_journal_is_private_bounded_and_secret_free(env, tmp_path):
    repo, _commits = make_repo(tmp_path)

    def connection(handle, context):
        return FixtureConnection({
            "ALPHA_ENDPOINT": "http://127.0.0.1",
            "ALPHA_REGION": "us-east-1",
            "ALPHA_ACCESS": "access",
            "ALPHA_SECRET": SECRET,
            "ALPHA_BUCKET": context.namespace,
        })

    env.external.connection_factory = connection
    with engine.single_runner(env.state):
        prepare_v2(manager_for(env), env, repo, specs={"alpha": s3_spec()})
        view = FixtureStore(env.state).redacted_operation("D04-F-001-CODE")
        assert SECRET not in json.dumps(view)
        for path in sorted((env.state / "fixtures").rglob("*")):
            if path.is_file():
                assert SECRET.encode() not in path.read_bytes()
                assert path.stat().st_mode & 0o077 == 0
        assert "trusted_root" not in json.dumps(view)
        assert "private_directory" not in json.dumps(view)


def test_g1_registry_has_no_real_provider_registration():
    provider = FakeProvider([], "external", Clock())
    registry = FixtureRegistry({"external": provider})
    assert registry.names() == ("external",)
    assert registry.v2_only() == ()
    with pytest.raises(FixtureLifecycleError, match="FIXTURE_PROVIDER_UNAVAILABLE"):
        registry.provider_for("podman-compose")


# ---------------------------------------------------------------------------
# T: causal controls for the correction-cycle invariants
# ---------------------------------------------------------------------------


def test_t1_replacement_ref_and_inherited_git_overrides_cannot_redirect_source(
    env, tmp_path, monkeypatch
):
    repo, commits = make_repo(tmp_path)
    original_commit = commits["head"]
    original_bytes = repo.git("show", original_commit + ":compose/good.yaml")
    original_blob = repo.git(
        "rev-parse", original_commit + ":compose/good.yaml"
    ).decode().strip()
    base = repo.selection()
    selection = TrustedSourceSelection(
        base.repository_root, base.common_directory, original_commit
    )
    (repo.root / "compose" / "good.yaml").write_bytes(b"alternate tree bytes\n")
    alternate_commit = repo.commit("alternate")
    repo.git("replace", original_commit, alternate_commit)

    replacement_enabled = subprocess.run(
        ["git", "-C", str(repo.root), "cat-file", "blob",
         original_commit + ":compose/good.yaml"],
        capture_output=True, check=True, env=repo.env,
    ).stdout
    assert replacement_enabled == b"alternate tree bytes\n"

    replacement_disabled_env = dict(repo.env, GIT_NO_REPLACE_OBJECTS="1")
    oracle_bytes = subprocess.run(
        ["git", "-C", str(repo.root), "cat-file", "blob",
         original_commit + ":compose/good.yaml"],
        capture_output=True, check=True, env=replacement_disabled_env,
    ).stdout
    oracle_blob = subprocess.run(
        ["git", "-C", str(repo.root), "rev-parse",
         original_commit + ":compose/good.yaml"],
        capture_output=True, check=True, env=replacement_disabled_env,
    ).stdout.decode().strip()
    assert oracle_bytes == original_bytes
    assert oracle_blob == original_blob

    original_path = os.environ["PATH"]
    monkeypatch.setenv("GIT_OBJECT_DIRECTORY", str(tmp_path / "foreign-objects"))
    monkeypatch.setenv("GIT_COMMON_DIR", str(tmp_path / "foreign-common"))
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.bare")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "true")
    assert "GIT_OBJECT_DIRECTORY" not in fixture_source._git_env()
    assert "GIT_COMMON_DIR" not in fixture_source._git_env()
    assert "GIT_CONFIG_COUNT" not in fixture_source._git_env()
    assert fixture_source._git_env()["GIT_NO_REPLACE_OBJECTS"] == "1"

    blob = read_trusted_blob(selection, "compose/good.yaml")
    assert blob.content == original_bytes
    assert blob.blob_oid == original_blob
    assert blob.content_sha256 == hashlib.sha256(original_bytes).hexdigest()

    with engine.single_runner(env.state):
        session = prepare_v2(manager_for(env), env, repo, selection=selection)
        record = read_instances(env, "D04-F-001-CODE")[0]
        assert record["source_pin"]["commit"] == original_commit
        assert record["source_pin"]["blob_oid"] == original_blob
        assert record["source_pin"]["content_sha256"] == hashlib.sha256(
            original_bytes
        ).hexdigest()
        snapshot = (
            FixtureStore(env.state).private / record["instance_id"]
            / record["snapshot"]["name"]
        )
        assert snapshot.read_bytes() == original_bytes
        (repo.root / "compose" / "good.yaml").write_bytes(b"later worktree bytes\n")
        repo.commit("later head")
        assert snapshot.read_bytes() == original_bytes
        assert record["source_pin"]["commit"] == original_commit
        assert original_path
        session.abort()


def test_t2_bounded_child_output_timeout_and_reaping(tmp_path, monkeypatch):
    limit = 1024
    original_path = os.environ["PATH"]
    counts = {"bytes": 0}
    original_read = fixture_source.os.read

    def counting_read(descriptor, size):
        data = original_read(descriptor, size)
        counts["bytes"] += len(data)
        return data

    monkeypatch.setattr(fixture_source.os, "read", counting_read)
    for index, emitted in enumerate((0, limit, limit + 1)):
        pid_file = tmp_path / f"pid-{index}"
        directory = install_fake_git(
            tmp_path, f"bounded-{index}", output=emitted, pid_file=pid_file,
        )
        monkeypatch.setenv("PATH", f"{directory}{os.pathsep}{original_path}")
        counts["bytes"] = 0
        if emitted > limit:
            with pytest.raises(FixtureSourceError) as exc:
                fixture_source._run_git(
                    tmp_path, ["cat-file", "blob", "x"], max_output=limit,
                )
            assert exc.value.code == "FIXTURE_SOURCE_INVALID"
        else:
            assert fixture_source._run_git(
                tmp_path, ["cat-file", "blob", "x"], max_output=limit,
            ) == b"x" * emitted
        assert counts["bytes"] <= limit + 1
        assert not pid_is_alive(int(pid_file.read_text()))


def test_t2_sustained_writer_is_stopped_before_full_capture(tmp_path, monkeypatch):
    limit = 1024
    original_path = os.environ["PATH"]
    pid_file = tmp_path / "sustained-pid"
    directory = install_fake_git(
        tmp_path, "sustained-git", output=limit + 1, sustained=True,
        pid_file=pid_file,
    )
    monkeypatch.setenv("PATH", f"{directory}{os.pathsep}{original_path}")
    counts = {"bytes": 0}
    original_read = fixture_source.os.read

    def counting_read(descriptor, size):
        data = original_read(descriptor, size)
        counts["bytes"] += len(data)
        return data

    monkeypatch.setattr(fixture_source.os, "read", counting_read)
    with pytest.raises(FixtureSourceError) as exc:
        fixture_source._run_git(
            tmp_path, ["cat-file", "blob", "x"], max_output=limit,
        )
    assert exc.value.code == "FIXTURE_SOURCE_INVALID"
    assert counts["bytes"] <= limit + 1
    assert not pid_is_alive(int(pid_file.read_text()))


def test_t2_sleeping_child_times_out_and_is_reaped(tmp_path, monkeypatch):
    original_path = os.environ["PATH"]
    pid_file = tmp_path / "sleeping-pid"
    directory = install_fake_git(
        tmp_path, "sleeping-git", output=0, sleep=5, pid_file=pid_file,
    )
    monkeypatch.setenv("PATH", f"{directory}{os.pathsep}{original_path}")
    monkeypatch.setattr(fixture_source, "_GIT_TIMEOUT_SECONDS", 0.2)
    with pytest.raises(FixtureSourceError) as exc:
        fixture_source._run_git(tmp_path, ["cat-file", "blob", "x"], max_output=1024)
    assert exc.value.code == "FIXTURE_SOURCE_UNAVAILABLE"
    assert not pid_is_alive(int(pid_file.read_text()))


def test_t2_legacy_helper_control_captures_the_full_output_before_checking(
    tmp_path, monkeypatch
):
    limit = 1024
    original_path = os.environ["PATH"]
    directory = install_fake_git(tmp_path, "legacy-git", output=8192)
    monkeypatch.setenv("PATH", f"{directory}{os.pathsep}{original_path}")
    completed = subprocess.run(
        ["git", "-C", str(tmp_path), "cat-file", "blob", "x"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False,
        env=dict(os.environ),
    )
    assert len(completed.stdout) == 8192 > limit
    with pytest.raises(FixtureSourceError) as exc:
        fixture_source._run_git(
            tmp_path, ["cat-file", "blob", "x"], max_output=limit,
        )
    assert exc.value.code == "FIXTURE_SOURCE_INVALID"


def test_t3_distinct_owned_allocations_reach_both_provisions(env, tmp_path):
    repo, _commits = make_repo(tmp_path)
    with engine.single_runner(env.state):
        session = prepare_v2(
            manager_for(env), env, repo, specs=owned_pair_specs(),
        )
        assert len(env.compose.calls("provision")) == 2
        records = read_instances(env, "D04-F-001-CODE")
        ports = [
            entry["host_port"]
            for record in records
            for entry in record["binding"]["ports"]
        ]
        names = [
            record["binding"][key]
            for record in records
            for key in ("container_name", "network_name", "volume_name")
        ]
        assert len(ports) == len(set(ports))
        assert len(names) == len(set(names))
        session.abort()
        assert len(env.compose.calls("destroy")) == 2


@pytest.mark.parametrize(
    "variant", ["port", "container", "network", "volume", "cross-kind"]
)
def test_t3_cross_instance_collision_is_rejected_before_effects(
    env, tmp_path, variant
):
    repo, _commits = make_repo(tmp_path)
    with engine.single_runner(env.state):
        configure_pair_collision(env, variant)
        with pytest.raises(FixtureLifecycleError, match="FIXTURE_ADMISSION_FAILED"):
            prepare_v2(manager_for(env), env, repo, specs=owned_pair_specs())
        assert env.ledger == []
        assert FixtureStore(env.state).operation_paths() == []


def test_t3_disposable_set_validator_bypass_reaches_fake_provider(
    env, tmp_path, monkeypatch
):
    repo, _commits = make_repo(tmp_path)

    def permissive_set_validator(operation, records, *, store=None):
        operation = fixture_lifecycle._validate_operation(operation)
        return [
            fixture_lifecycle._validate_instance(
                record,
                expected_operation_id=operation["operation_id"],
                store=store,
                operation=operation,
            )
            for record in records
        ]

    with engine.single_runner(env.state):
        configure_pair_collision(env, "port")
        monkeypatch.setattr(
            fixture_lifecycle, "_validate_fixture_set", permissive_set_validator,
        )
        session = prepare_v2(
            manager_for(env), env, repo, specs=owned_pair_specs(),
        )
        assert len(env.compose.calls("provision")) == 2
        session.abort()


def test_t3_persisted_collision_retains_evidence_and_blocks_effects(env, tmp_path):
    repo, _commits = make_repo(tmp_path)
    with engine.single_runner(env.state):
        session = prepare_v2(
            manager_for(env), env, repo, specs=owned_pair_specs(),
        )
        store = FixtureStore(env.state)
        operation = read_operation(env, "D04-F-001-CODE")
        records = read_instances(env, "D04-F-001-CODE")
        damaged = json.loads(json.dumps(records[1]))
        damaged["binding"]["container_name"] = records[0]["binding"]["container_name"]
        damaged["binding_digest"] = reference_digest(damaged["binding"])
        for record in (records[0], damaged):
            fixture_lifecycle._validate_instance(
                record,
                expected_operation_id=operation["operation_id"],
                store=store,
                operation=operation,
            )
        store.write_instance(damaged)
        operation_before = store.operation_path(operation["operation_id"]).read_bytes()
        instance_before = {
            record["instance_id"]: store.instance_path(record["instance_id"]).read_bytes()
            for record in records
        }
        env.ledger.clear()
        results = FixtureRecovery(
            store=store, registry=env.registry, clock=env.clock,
        ).reconcile(operation_id="D04-F-001-CODE")
        assert results[0].phase == FixturePhase.UNCERTAIN.value
        assert results[0].code == "FIXTURE_RECORD_INVALID"
        assert env.ledger == []
        assert store.operation_path(operation["operation_id"]).read_bytes() == operation_before
        assert {
            instance_id: store.instance_path(instance_id).read_bytes()
            for instance_id in instance_before
        } == instance_before

        callbacks: list[str] = []
        with pytest.raises(FixtureLifecycleError):
            session.run_workload(
                qualify=lambda connections: callbacks.append("qualify"),
                admit=lambda: callbacks.append("admit"),
                launch=lambda: callbacks.append("launch"),
                quiesce=lambda identity, timeout: callbacks.append("quiesce"),
                observe=lambda identity: "EXITED",
            )
        assert callbacks == []
        assert env.ledger == []

        report = fixture_lifecycle._cleanup_operation(
            store=store,
            registry=env.registry,
            operation=operation,
            instances=[records[0], damaged],
            workload_cleared=True,
            error=None,
        )
        assert report.phase == FixturePhase.UNCERTAIN.value
        assert env.ledger == []
        assert store.operation_path(operation["operation_id"]).read_bytes() == operation_before
        assert {
            instance_id: store.instance_path(instance_id).read_bytes()
            for instance_id in instance_before
        } == instance_before

        view = store.redacted_operation("D04-F-001-CODE")
        assert view["phase"] == FixturePhase.UNCERTAIN.value
        assert view["phase"] not in (
            FixturePhase.READY.value, FixturePhase.CLEANED.value,
        )
        assert env.ledger == []


def test_t4_valid_v2_recovery_reaches_inspect_and_destroy(env, tmp_path):
    repo, _commits = make_repo(tmp_path)
    with engine.single_runner(env.state):
        prepare_v2(manager_for(env), env, repo)
        env.ledger.clear()
        results = FixtureRecovery(
            store=FixtureStore(env.state), registry=env.registry, clock=env.clock,
        ).reconcile(operation_id="D04-F-001-CODE")
        assert results[0].cleaned
        assert results[0].phase == FixturePhase.CLEANED.value
        assert env.compose.calls("inspect")
        assert env.compose.calls("destroy")


def test_t4_divergent_context_timeout_is_uncertain_and_bypass_reaches_inspect(
    env, tmp_path, monkeypatch
):
    repo, _commits = make_repo(tmp_path)
    with engine.single_runner(env.state):
        session = prepare_v2(manager_for(env), env, repo)
        store = FixtureStore(env.state)
        operation = read_operation(env, "D04-F-001-CODE")
        record = read_instances(env, "D04-F-001-CODE")[0]
        assert record["context"]["timeout_seconds"] == 60
        damaged = json.loads(json.dumps(record))
        damaged["context"]["timeout_seconds"] = 61
        store.write_instance(damaged)
        operation_before = store.operation_path(operation["operation_id"]).read_bytes()
        instance_before = store.instance_path(record["instance_id"]).read_bytes()
        env.ledger.clear()
        results = FixtureRecovery(
            store=store, registry=env.registry, clock=env.clock,
        ).reconcile(operation_id="D04-F-001-CODE")
        assert results[0].phase == FixturePhase.UNCERTAIN.value
        assert results[0].code == "FIXTURE_RECORD_INVALID"
        assert env.ledger == []
        assert store.operation_path(operation["operation_id"]).read_bytes() == operation_before
        assert store.instance_path(record["instance_id"]).read_bytes() == instance_before
        view = store.redacted_operation("D04-F-001-CODE")
        assert view["phase"] == FixturePhase.UNCERTAIN.value
        assert view["phase"] not in (
            FixturePhase.READY.value, FixturePhase.CLEANED.value,
        )

        callbacks: list[str] = []
        with pytest.raises(FixtureLifecycleError):
            session.run_workload(
                qualify=lambda connections: callbacks.append("qualify"),
                admit=lambda: callbacks.append("admit"),
                launch=lambda: callbacks.append("launch"),
                quiesce=lambda identity, timeout: callbacks.append("quiesce"),
                observe=lambda identity: "EXITED",
            )
        assert callbacks == []
        assert env.ledger == []

        original_validate = fixture_lifecycle._validate_instance_v2

        def ignoring_timeout_association(record, **kwargs):
            if record.get("schema") == SCHEMA_V2:
                record = dict(record)
                spec = fixture_lifecycle._restore_spec(record["spec"])
                record["context"] = {
                    **record["context"],
                    "timeout_seconds": spec.startup_timeout_seconds,
                }
            return original_validate(record, **kwargs)

        monkeypatch.setattr(
            fixture_lifecycle,
            "_validate_instance_v2",
            ignoring_timeout_association,
        )
        env.ledger.clear()
        results = FixtureRecovery(
            store=store, registry=env.registry, clock=env.clock,
        ).reconcile(operation_id="D04-F-001-CODE")
        assert env.compose.calls("inspect")
        assert env.compose.calls("destroy")
        assert results[0].cleaned


# ---------------------------------------------------------------------------
# Correction cycle 4: repository-format admission and isolation copy pins
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("object_format", "length"), [("sha1", 40), ("sha256", 64)])
def test_f1_full_commit_for_repository_format_reaches_fake_provision(
    env, tmp_path, object_format, length
):
    repo, commit = make_format_repo(tmp_path, object_format, "trusted-" + object_format)
    assert len(commit) == length
    selection = repo.selection()
    assert selection.commit == commit
    blob = read_trusted_blob(selection, "compose/good.yaml")
    assert len(blob.blob_oid) == length
    expected = repo.git("show", commit + ":compose/good.yaml")
    with engine.single_runner(env.state):
        prepare_v2(manager_for(env), env, repo, selection=selection)
        record = read_instances(env, "D04-F-001-CODE")[0]
        assert record["source_pin"]["commit"] == commit
        assert len(record["source_pin"]["blob_oid"]) == length
        assert record["source_pin"]["content_sha256"] == hashlib.sha256(expected).hexdigest()
        assert len(env.compose.calls("provision")) == 1
        snapshot_path = (
            FixtureStore(env.state).private / record["instance_id"] / record["snapshot"]["name"]
        )
        assert snapshot_path.read_bytes() == expected
        env.ledger.clear()
        results = FixtureRecovery(
            store=FixtureStore(env.state), registry=env.registry, clock=env.clock,
        ).reconcile(operation_id="D04-F-001-CODE")
        assert results[0].cleaned
        assert env.compose.calls("inspect")
        assert env.compose.calls("destroy")


def test_f1_sha256_abbreviated_commit_is_rejected_before_lookup_or_intent(
    env, tmp_path, monkeypatch
):
    repo, commit = make_format_repo(tmp_path, "sha256", "trusted-sha256-prefix")
    prefix = commit[:40]
    assert len(commit) == 64 and len(prefix) == 40
    # Git itself resolves this unique abbreviation; admission must not treat
    # that incidental resolution as a full trusted commit identity.
    assert repo.git("rev-parse", prefix).decode().strip() == commit
    selection = repo.selection()
    abbreviated = TrustedSourceSelection(
        selection.repository_root, selection.common_directory, prefix,
    )
    calls: list[list[str]] = []
    original = fixture_source._run_git

    def recording(root, args, **kwargs):
        calls.append(list(args))
        return original(root, args, **kwargs)

    monkeypatch.setattr(fixture_source, "_run_git", recording)
    with pytest.raises(FixtureSourceError) as direct:
        validate_selection(abbreviated)
    assert direct.value.code == "FIXTURE_SOURCE_INVALID"
    with pytest.raises(FixtureSourceError) as direct_blob:
        read_trusted_blob(abbreviated, "compose/good.yaml")
    assert direct_blob.value.code == "FIXTURE_SOURCE_INVALID"
    calls.clear()
    with engine.single_runner(env.state):
        with pytest.raises(FixtureLifecycleError) as exc:
            prepare_v2(manager_for(env), env, repo, selection=abbreviated)
        assert exc.value.code == "FIXTURE_SOURCE_INVALID"
        assert env.ledger == []
        assert FixtureStore(env.state).operation_paths() == []
    assert any(args[:2] == ["rev-parse", "--show-object-format=storage"] for args in calls)
    assert not any(args and args[0] == "cat-file" for args in calls)


@pytest.mark.parametrize("output", [b"sha512\n", b"\xff\n", b"", b"sha1 extra\n"])
def test_f1_malformed_or_unsupported_object_format_fails_before_lookup(
    env, tmp_path, monkeypatch, output
):
    repo, _commit = make_format_repo(tmp_path, "sha1", "trusted-bad-format")
    calls: list[list[str]] = []
    original = fixture_source._run_git

    def substituted(root, args, **kwargs):
        calls.append(list(args))
        if args[:2] == ["rev-parse", "--show-object-format=storage"]:
            return output
        return original(root, args, **kwargs)

    monkeypatch.setattr(fixture_source, "_run_git", substituted)
    with engine.single_runner(env.state):
        with pytest.raises(FixtureLifecycleError) as exc:
            prepare_v2(manager_for(env), env, repo)
        assert exc.value.code == "FIXTURE_SOURCE_INVALID"
        assert env.ledger == []
        assert FixtureStore(env.state).operation_paths() == []
    assert any(args[:2] == ["rev-parse", "--show-object-format=storage"] for args in calls)
    assert not any(args and args[0] == "cat-file" for args in calls)


@pytest.mark.parametrize("field", ["commit", "blob_oid"])
def test_f1_mixed_length_persisted_source_pin_is_record_invalid_without_effects(
    env, tmp_path, field
):
    repo, _commits = make_repo(tmp_path)
    with engine.single_runner(env.state):
        prepare_v2(manager_for(env), env, repo)
        store = FixtureStore(env.state)
        operation = read_operation(env, "D04-F-001-CODE")
        record = read_instances(env, "D04-F-001-CODE")[0]
        assert fixture_source.validate_source_pin(record["source_pin"]) == record["source_pin"]
        damaged = json.loads(json.dumps(record))
        damaged["source_pin"][field] = "0" * 64
        with pytest.raises(FixtureSourceError) as direct:
            fixture_source.validate_source_pin(damaged["source_pin"])
        assert direct.value.code == "FIXTURE_RECORD_INVALID"
        store.write_instance(damaged)
        operation_before = store.operation_path(operation["operation_id"]).read_bytes()
        instance_before = store.instance_path(record["instance_id"]).read_bytes()
        env.ledger.clear()
        results = FixtureRecovery(
            store=store, registry=env.registry, clock=env.clock,
        ).reconcile(operation_id="D04-F-001-CODE")
        assert results[0].phase == FixturePhase.UNCERTAIN.value
        assert results[0].code == "FIXTURE_RECORD_INVALID"
        assert not results[0].cleaned
        assert env.ledger == []
        assert store.operation_path(operation["operation_id"]).read_bytes() == operation_before
        assert store.instance_path(record["instance_id"]).read_bytes() == instance_before


def test_f2_isolation_copy_presence_and_equality_guard():
    snapshots = {}
    equal = fixture_lifecycle._spec_snapshot(s3_spec())
    assert equal["settings"]["isolation"] == equal["isolation"]
    restored = fixture_lifecycle._restore_spec(equal)
    assert restored.isolation is not None
    assert restored.isolation.as_record() == equal["isolation"]
    snapshots["equal"] = equal

    conflict = json.loads(json.dumps(equal))
    conflict["settings"]["isolation"] = {"mode": "probe-only"}
    snapshots["conflict"] = conflict

    settings_only = json.loads(json.dumps(equal))
    del settings_only["isolation"]
    snapshots["settings_only"] = settings_only

    top_only = json.loads(json.dumps(equal))
    del top_only["settings"]["isolation"]
    snapshots["top_only"] = top_only

    non_dict = json.loads(json.dumps(equal))
    non_dict["settings"]["isolation"] = "probe-only"
    snapshots["non_dict"] = non_dict

    for name in ("conflict", "settings_only", "top_only", "non_dict"):
        with pytest.raises(FixtureLifecycleError) as exc:
            fixture_lifecycle._restore_spec(snapshots[name])
        assert exc.value.code == "FIXTURE_RECORD_INVALID"
        assert "isolation copies" in (exc.value.detail or "")

    legacy = fixture_lifecycle._spec_snapshot(legacy_external_spec())
    assert "isolation" not in legacy["settings"]
    assert "isolation" not in legacy
    assert fixture_lifecycle._restore_spec(legacy).isolation is None


def test_f2_inconsistent_constructed_spec_is_rejected_before_intent(env, tmp_path):
    repo, _commits = make_repo(tmp_path)
    base = s3_spec()
    inconsistent = FixtureSpec(
        base.fixture_id,
        base.provider,
        base.startup_timeout_seconds,
        {**base.settings, "isolation": {"mode": "probe-only"}},
        base.readiness,
        base.exports,
        base.isolation,
    )
    with pytest.raises(FixtureLifecycleError, match="FIXTURE_SPEC_INVALID"):
        fixture_lifecycle._spec_snapshot(inconsistent)
    with engine.single_runner(env.state):
        with pytest.raises(FixtureLifecycleError) as exc:
            prepare_v2(manager_for(env), env, repo, specs={"alpha": inconsistent})
        assert exc.value.code == "FIXTURE_CONFIG_INVALID"
        assert env.ledger == []
        assert FixtureStore(env.state).operation_paths() == []


def test_f2_valid_s3_copy_pin_round_trips_and_borrowed_cleanup_does_not_destroy(
    env, tmp_path
):
    repo, _commits = make_repo(tmp_path)
    with engine.single_runner(env.state):
        prepare_v2(manager_for(env), env, repo, specs={"alpha": s3_spec()})
        record = read_instances(env, "D04-F-001-CODE")[0]
        assert record["spec"]["settings"]["isolation"] == record["spec"]["isolation"]
        assert record["spec"]["isolation"] == record["isolation"]
        restored = fixture_lifecycle._restore_spec(record["spec"])
        assert restored.isolation is not None
        assert restored.isolation.as_record() == record["isolation"]
        assert len(env.external.calls("provision")) == 1
        env.ledger.clear()
        results = FixtureRecovery(
            store=FixtureStore(env.state), registry=env.registry, clock=env.clock,
        ).reconcile(operation_id="D04-F-001-CODE")
        assert results[0].cleaned
        assert results[0].phase == FixturePhase.CLEANED.value
        assert env.external.calls("destroy") == []


def test_f2_conflicting_persisted_isolation_copy_is_uncertain_without_effects(
    env, tmp_path
):
    repo, _commits = make_repo(tmp_path)
    with engine.single_runner(env.state):
        session = prepare_v2(manager_for(env), env, repo, specs={"alpha": s3_spec()})
        store = FixtureStore(env.state)
        operation = read_operation(env, "D04-F-001-CODE")
        record = read_instances(env, "D04-F-001-CODE")[0]
        fixture_lifecycle._validate_instance(
            record,
            expected_operation_id=operation["operation_id"],
            store=store,
            operation=operation,
        )
        assert record["spec"]["settings"]["isolation"] == record["spec"]["isolation"]

        damaged = json.loads(json.dumps(record))
        damaged["spec"]["settings"]["isolation"] = {"mode": "probe-only"}
        assert damaged["spec"]["isolation"] == record["isolation"]
        assert damaged["isolation"] == record["isolation"]
        damaged["spec_sha256"] = reference_digest(damaged["spec"])
        assert damaged["spec_sha256"] != record["spec_sha256"]
        with pytest.raises(FixtureLifecycleError) as direct:
            fixture_lifecycle._restore_spec(damaged["spec"])
        assert direct.value.code == "FIXTURE_RECORD_INVALID"
        assert "isolation copies" in (direct.value.detail or "")
        store.write_instance(damaged)
        operation_before = store.operation_path(operation["operation_id"]).read_bytes()
        instance_before = store.instance_path(record["instance_id"]).read_bytes()
        env.ledger.clear()
        results = FixtureRecovery(
            store=store, registry=env.registry, clock=env.clock,
        ).reconcile(operation_id="D04-F-001-CODE")
        assert results[0].phase == FixturePhase.UNCERTAIN.value
        assert results[0].code == "FIXTURE_RECORD_INVALID"
        assert not results[0].cleaned
        assert env.ledger == []
        assert store.operation_path(operation["operation_id"]).read_bytes() == operation_before
        assert store.instance_path(record["instance_id"]).read_bytes() == instance_before

        callbacks: list[str] = []
        with pytest.raises(FixtureLifecycleError):
            session.run_workload(
                qualify=lambda connections: callbacks.append("qualify"),
                admit=lambda: callbacks.append("admit"),
                launch=lambda: callbacks.append("launch"),
                quiesce=lambda identity, timeout: callbacks.append("quiesce"),
                observe=lambda identity: "EXITED",
            )
        assert callbacks == []
        assert env.ledger == []

        report = fixture_lifecycle._cleanup_operation(
            store=store,
            registry=env.registry,
            operation=operation,
            instances=[damaged],
            workload_cleared=True,
            error=None,
        )
        assert report.phase == FixturePhase.UNCERTAIN.value
        assert report.code == "FIXTURE_RECORD_INVALID"
        assert env.ledger == []
        assert store.operation_path(operation["operation_id"]).read_bytes() == operation_before
        assert store.instance_path(record["instance_id"]).read_bytes() == instance_before

        view = store.redacted_operation("D04-F-001-CODE")
        assert view["phase"] == FixturePhase.UNCERTAIN.value
        assert view["phase"] not in (
            FixturePhase.READY.value, FixturePhase.CLEANED.value,
        )
        assert env.ledger == []
