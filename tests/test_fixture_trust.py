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

from codegrinder import engine, fixture_lifecycle
from codegrinder.fixture_attestation import canonical_digest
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
from codegrinder.fixture_spec import FixtureSpecError, parse_fixture_specs

SECRET = "fixture-" + "sentinel-" + "5c19d2"
MB = 1_048_576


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
        assert record["topology_digest"] == canonical_digest(record["topology"])
        assert record["binding_digest"] == canonical_digest(record["binding"])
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


def test_s2_blob_size_bounds(tmp_path):
    repo, _commits = make_repo(tmp_path)
    selection = repo.selection()
    empty = read_trusted_blob(selection, "compose/empty.yaml")
    exact = read_trusted_blob(selection, "compose/exact.yaml")
    assert empty.size == 0 and empty.content == b""
    assert exact.size == MB and len(exact.content) == MB
    with pytest.raises(FixtureSourceError, match="FIXTURE_SOURCE_INVALID"):
        read_trusted_blob(selection, "compose/oversize.yaml")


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
    repo, _commits = make_repo(tmp_path)
    with engine.single_runner(env.state):
        prepare_v2(manager_for(env), env, repo)
        env.ledger.clear()
        record = read_instances(env, "D04-F-001-CODE")[0]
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
        assert not results[0].cleaned
        assert env.ledger == []


@pytest.mark.parametrize("kind", ["missing", "truncated", "changed", "symlink"])
def test_s5_snapshot_tamper_blocks_workload_and_recovery(env, tmp_path, kind):
    repo, _commits = make_repo(tmp_path)
    with engine.single_runner(env.state):
        session = prepare_v2(manager_for(env), env, repo)
        record = read_instances(env, "D04-F-001-CODE")[0]
        path = FixtureStore(env.state).private / record["instance_id"] / record["snapshot"]["name"]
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
        assert env.ledger == []

# ---------------------------------------------------------------------------
# A: attestations and admission boundaries
# ---------------------------------------------------------------------------


def test_a1_valid_attestation_digests_gate_one_fake_provision(env, tmp_path):
    repo, _commits = make_repo(tmp_path)
    with engine.single_runner(env.state):
        session = prepare_v2(manager_for(env), env, repo)
        record = read_instances(env, "D04-F-001-CODE")[0]
        assert record["schema"] == SCHEMA_V2
        assert record["topology_digest"] == canonical_digest(record["topology"])
        assert record["binding_digest"] == canonical_digest(record["binding"])
        assert record["binding"]["topology_digest"] == record["topology_digest"]
        assert record["binding"]["instance_id"] == record["instance_id"]
        assert record["binding"]["operation_id"] == record["operation_id"]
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
        assert not results[0].cleaned
        assert env.ledger == []
        assert FixtureStore(env.state).read_instance(record["instance_id"]) is not None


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
