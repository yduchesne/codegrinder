"""FIXTURE-03-C: constrained Compose compilation and trusted binding allocation.

Real Git objects, the real manager/journal/recovery code and the real compiler
and allocator are exercised. Only provider callbacks and, where required, the
host-port supplier are deterministic fakes. No service, Podman or Compose
process is started.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import subprocess
import tempfile
import tomllib
from dataclasses import dataclass, replace
from pathlib import Path

import pytest

from codegrinder import engine, fixture_compose, fixture_lifecycle
from codegrinder.fixture_attestation import (
    AttestationError,
    BindingRequest,
    TopologyRequest,
    canonical_bytes,
    canonical_digest,
)
from codegrinder.fixture_compose import RestrictedComposeCompiler, TrustedBindingAllocator
from codegrinder.fixture_lifecycle import (
    FixtureLifecycleError,
    FixtureManager,
    FixturePhase,
    FixtureRecovery,
    FixtureRegistry,
    FixtureStore,
)
from codegrinder.fixture_provider import (
    FixtureConnection,
    FixtureHandle,
    FixtureStatus,
)
from codegrinder.fixture_source import (
    MAX_BLOB_BYTES,
    TrustedSourceSelection,
    read_trusted_blob,
)
from codegrinder.fixture_spec import FixtureSpec, parse_fixture_specs
from codegrinder.engine import DefaultOrchestrator, StopWorkflow
from codegrinder.interfaces import WorkflowContext

ROOT = Path(__file__).resolve().parents[1]
COMPOSE_PATH = ROOT / "fixtures" / "rustfs" / "compose.yaml"
COMPOSE_BYTES = COMPOSE_PATH.read_bytes()
COMPOSE_TEXT = COMPOSE_BYTES.decode("utf-8")
COMPOSE_FILE = "fixtures/rustfs/compose.yaml"
EXPECTED_BLOB_OID = "0f1cc59d582ccbf837e65d52d3b0ce5300949e43"
EXPECTED_SHA256 = hashlib.sha256(COMPOSE_BYTES).hexdigest()
CANONICAL_IMAGE = (
    "docker.io/rustfs/rustfs"
    "@sha256:69bd3c4d8d79b74723bfd68c9fbd9085155d4d4b44a5a136d87502f3075cc68c"
)
INSTANCE = "0123456789abcdef" * 2
SECOND_INSTANCE = "fedcba9876543210" * 2
OPERATION = "FIXTURE-03-C-CODE"
PR_ID = "FIXTURE-03-C"
STAGE = "CODE"
CREDENTIAL_DEFAULTS = ("quervant-test-access", "quervant-test-secret")


def reference_canonical_bytes(value: object) -> bytes:
    """Independent canonical JSON bytes; never calls production helpers."""
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")


def reference_digest(value: object) -> str:
    return hashlib.sha256(reference_canonical_bytes(value)).hexdigest()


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


def make_repo(tmp_path: Path, *, content: bytes = COMPOSE_BYTES,
              path: str = COMPOSE_FILE, name: str = "trusted") -> GitRepo:
    root = tmp_path / name
    root.mkdir(parents=True)
    repo = GitRepo(root)
    repo.git("init", "-q")
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(content)
    repo.commit("source")
    return repo


def spec_for(fixture_id: str = "container") -> FixtureSpec:
    return parse_fixture_specs({fixture_id: {
        "provider": "podman-compose",
        "startup_timeout_seconds": 60,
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


def topology_request(
    repo: GitRepo,
    *,
    spec: FixtureSpec | None = None,
    instance_id: str = INSTANCE,
    operation_id: str = OPERATION,
    fixture_id: str = "container",
    purpose: str = "WORKFLOW",
) -> tuple[TopologyRequest, object]:
    spec = spec or spec_for()
    blob = read_trusted_blob(repo.selection(), spec.settings["compose_file"])
    snapshot = {
        "name": blob.content_sha256 + ".blob",
        "size": blob.size,
        "content_sha256": blob.content_sha256,
    }
    request = TopologyRequest(
        selection=repo.selection(), source_pin=blob.pin(), snapshot=snapshot,
        spec=spec, operation_id=operation_id, fixture_id=fixture_id,
        instance_id=instance_id, purpose=purpose,
    )
    return request, blob


def _request_without_blob(repo: GitRepo, spec: FixtureSpec) -> TopologyRequest:
    return TopologyRequest(
        selection=repo.selection(), source_pin={}, snapshot={}, spec=spec,
        operation_id=OPERATION, fixture_id=spec.fixture_id,
        instance_id=INSTANCE, purpose="WORKFLOW",
    )


def binding_request(
    topology: dict,
    *,
    spec: FixtureSpec | None = None,
    request: TopologyRequest | None = None,
    instance_id: str = INSTANCE,
    operation_id: str = OPERATION,
    fixture_id: str = "container",
    purpose: str = "WORKFLOW",
    source_pin: object | None = None,
) -> BindingRequest:
    spec = spec or spec_for()
    pin = source_pin
    if pin is None:
        assert request is not None
        pin = request.source_pin
    digest = canonical_digest(topology)
    return BindingRequest(
        topology=topology, topology_digest=digest, source_pin=pin,
        spec=spec, operation_id=operation_id, fixture_id=fixture_id,
        instance_id=instance_id, purpose=purpose,
    )


def compile_text(tmp_path: Path, text: str, *, name: str) -> dict:
    repo = make_repo(tmp_path, content=text.encode("utf-8"), name=name)
    request, _blob = topology_request(repo)
    return RestrictedComposeCompiler().attest(request)


def compile_bytes(tmp_path: Path, content: bytes, *, name: str) -> dict:
    repo = make_repo(tmp_path, content=content, name=name)
    request, _blob = topology_request(repo)
    return RestrictedComposeCompiler().attest(request)


def expected_topology(*, source_sha256: str = EXPECTED_SHA256,
                      instance_id: str = INSTANCE) -> dict:
    return {
        "version": 1,
        "source_content_sha256": source_sha256,
        "service": "rustfs",
        "image": CANONICAL_IMAGE,
        "ports": [
            {
                "variable": "RUSTFS_CONSOLE_PORT",
                "container_port": 9001,
                "host_ip": "127.0.0.1",
                "protocol": "tcp",
            },
            {
                "variable": "RUSTFS_PORT",
                "container_port": 9000,
                "host_ip": "127.0.0.1",
                "protocol": "tcp",
            },
        ],
        "volume": {
            "source": f"cg-{instance_id}-rustfs-data",
            "target": "/data/rustfs0",
        },
        "network": f"cg-{instance_id}-net",
        "environment": [
            {"name": "RUSTFS_ADDRESS", "value": "0.0.0.0:9000"},
            {"name": "RUSTFS_CONSOLE_ADDRESS", "value": "0.0.0.0:9001"},
            {"name": "RUSTFS_CONSOLE_ENABLE", "value": "true"},
            {"name": "RUSTFS_OBS_LOGGER_LEVEL", "value": "warn"},
            {"name": "RUSTFS_VOLUMES", "value": "/data/rustfs0"},
        ],
        "secret_slots": [
            {"name": "RUSTFS_ACCESS_KEY", "slot": "access-key"},
            {"name": "RUSTFS_SECRET_KEY", "slot": "random-secret"},
        ],
        "healthcheck": {
            "argv": ["CMD", "curl", "-f", "http://127.0.0.1:9000/health"],
            "interval_seconds": 2,
            "timeout_seconds": 2,
            "retries": 30,
            "start_period_seconds": 5,
        },
        "no_new_privileges": True,
        "restart_disabled": True,
    }


class RecordingProvider:
    """Deterministic owned-provider fake; never runs a process."""

    def __init__(self, ledger: list):
        self.ledger = ledger
        self.statuses: dict[str, FixtureStatus] = {}
        self.exports: dict[str, tuple[str, ...]] = {}

    def validate(self, spec: FixtureSpec) -> None:
        self.ledger.append(("validate", spec.fixture_id))

    def provision(self, spec: FixtureSpec, context) -> FixtureHandle:
        self.ledger.append(("provision", context.instance_id))
        self.exports[context.instance_id] = tuple(spec.exports)
        self.statuses[context.instance_id] = FixtureStatus.PROVISIONING
        return FixtureHandle(
            spec.fixture_id, spec.provider, context.instance_id, context.ownership,
            ("resource-" + context.instance_id,),
        )

    def await_ready(self, handle: FixtureHandle, context) -> FixtureConnection:
        self.ledger.append(("await_ready", context.instance_id))
        self.statuses[context.instance_id] = FixtureStatus.READY
        return FixtureConnection({
            name: "fixture-test-value" for name in self.exports[context.instance_id]
        })

    def inspect(self, spec: FixtureSpec, context) -> FixtureStatus:
        self.ledger.append(("inspect", context.instance_id))
        return self.statuses.get(context.instance_id, FixtureStatus.ABSENT)

    def destroy(self, spec: FixtureSpec, context) -> None:
        self.ledger.append(("destroy", context.instance_id))
        self.statuses[context.instance_id] = FixtureStatus.ABSENT


@dataclass
class ManagerEnvironment:
    state: Path
    ledger: list
    provider: RecordingProvider
    registry: FixtureRegistry


def manager_environment(tmp_path: Path) -> ManagerEnvironment:
    ledger: list = []
    provider = RecordingProvider(ledger)
    return ManagerEnvironment(
        state=tmp_path / "state", ledger=ledger, provider=provider,
        registry=FixtureRegistry({"podman-compose": provider}),
    )


def prepare_with_manager(
    env: ManagerEnvironment,
    repo: GitRepo,
    *,
    allocator: object | None = None,
    operation_id: str = OPERATION,
    spec: FixtureSpec | None = None,
    selection: TrustedSourceSelection | None = None,
):
    manager = FixtureManager(state_dir=env.state, registry=env.registry)
    spec = spec or spec_for()
    return manager.prepare_v2(
        operation_id=operation_id, pr_id=PR_ID, stage=STAGE,
        fixture_ids=[spec.fixture_id], specs={spec.fixture_id: spec},
        selection=selection or repo.selection(),
        attestor=RestrictedComposeCompiler(),
        allocator=allocator or TrustedBindingAllocator(
            lambda variables: [35100 + index * 10 for index, _ in enumerate(variables)]
        ),
    )


def semantic(topology: dict) -> dict:
    return {key: value for key, value in topology.items() if key != "source_content_sha256"}


def _connected_allocator(calls: list) -> TrustedBindingAllocator:
    def supplier(variables: tuple[str, ...]) -> list[int]:
        calls.append(variables)
        return [35100 + index * 10 for index, _ in enumerate(variables)]
    return TrustedBindingAllocator(supplier)


def _private_entries(store: FixtureStore) -> list[Path]:
    return sorted(store.private.rglob("*")) if store.private.exists() else []


def _assert_zero_manager_effects(env: ManagerEnvironment, supplier_calls: list) -> None:
    assert supplier_calls == []
    assert env.ledger == []
    store = FixtureStore(env.state)
    assert store.operation_paths() == []
    assert store.instance_paths() == []
    assert _private_entries(store) == []


def _reject_through_manager(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, repo: GitRepo, name: str,
) -> tuple[ManagerEnvironment, list, FixtureLifecycleError]:
    commands: list[list[str]] = []
    real_popen = subprocess.Popen

    def recording_popen(argv, *args, **kwargs):
        commands.append(list(argv))
        return real_popen(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", recording_popen)
    env = manager_environment(tmp_path / (name + "_manager"))
    supplier_calls: list = []
    with engine.single_runner(env.state):
        with pytest.raises(FixtureLifecycleError) as exc:
            prepare_with_manager(env, repo, allocator=_connected_allocator(supplier_calls))
        assert exc.value.code == "FIXTURE_ADMISSION_FAILED"
        assert "trusted topology or binding attestation is invalid" in str(exc.value)
        _assert_zero_manager_effects(env, supplier_calls)
    assert commands
    assert {Path(command[0]).name for command in commands} == {"git"}
    return env, supplier_calls, exc.value


# ---------------------------------------------------------------------------
# T1: golden bytes, trusted source boundary, independent canonical oracle
# ---------------------------------------------------------------------------


def test_t1_checked_in_fixture_is_the_exact_reviewed_blob():
    assert COMPOSE_PATH.read_bytes() == COMPOSE_BYTES
    assert len(COMPOSE_BYTES) == 1555
    assert EXPECTED_SHA256 == "ea7cdca366f17fb147d67507fe3ba3d15c1027ba218b429c63db8d19366ce8e4"
    output = subprocess.run(
        ["git", "hash-object", str(COMPOSE_PATH)],
        capture_output=True, check=True, text=True,
    ).stdout.strip()
    assert output == EXPECTED_BLOB_OID


def test_t1_golden_topology_and_canonical_digest(tmp_path):
    repo = make_repo(tmp_path)
    request, blob = topology_request(repo)
    topology = RestrictedComposeCompiler().attest(request)
    assert dict(request.source_pin) == blob.pin()
    assert request.source_pin["blob_oid"] == EXPECTED_BLOB_OID
    assert request.source_pin["size"] == 1555
    assert request.source_pin["content_sha256"] == EXPECTED_SHA256
    assert dict(request.snapshot) == {
        "name": EXPECTED_SHA256 + ".blob",
        "size": 1555,
        "content_sha256": EXPECTED_SHA256,
    }
    assert topology == expected_topology()
    expected_bytes = reference_canonical_bytes(expected_topology())
    assert canonical_bytes(topology) == expected_bytes
    assert canonical_digest(topology) == reference_digest(expected_topology())


def test_t1_selected_commit_remains_authority_after_worktree_and_head_change(tmp_path):
    repo = make_repo(tmp_path)
    selection = repo.selection()
    request, _blob = topology_request(repo)
    original = RestrictedComposeCompiler().attest(request)
    (repo.root / COMPOSE_FILE).write_bytes(b"services: {}\n")
    repo.commit("candidate change")
    assert repo.selection().commit != selection.commit
    after = RestrictedComposeCompiler().attest(request)
    assert after == original
    assert canonical_digest(after) == canonical_digest(original)


@pytest.mark.parametrize("case", ["missing", "non_regular", "empty", "oversize", "malformed"])
def test_t1_invalid_source_bodies_fail_closed(tmp_path, case):
    if case == "missing":
        repo = make_repo(tmp_path)
        (repo.root / COMPOSE_FILE).unlink()
        repo.commit("remove source")
        request = _request_without_blob(repo, spec_for())
        with pytest.raises(AttestationError, match="source is unavailable"):
            RestrictedComposeCompiler().attest(request)
        return
    if case == "non_regular":
        repo = make_repo(tmp_path, name="trusted")
        (repo.root / "fixtures" / "rustfs" / "link.yaml").symlink_to("compose.yaml")
        repo.commit("symlink")
        spec = spec_for()
        spec = parse_fixture_specs({"container": {
            "provider": "podman-compose",
            "startup_timeout_seconds": 60,
            "settings": {
                "compose_file": "fixtures/rustfs/link.yaml",
                "service": "rustfs",
                "ports": {"RUSTFS_PORT": 9000, "RUSTFS_CONSOLE_PORT": 9001},
                "generated_env": {
                    "RUSTFS_ACCESS_KEY": "access-key",
                    "RUSTFS_SECRET_KEY": "random-secret",
                },
            },
            "readiness": {
                "type": "s3", "endpoint": "${endpoint.RUSTFS_PORT}",
                "region": "us-east-1",
                "access_key": "${generated.RUSTFS_ACCESS_KEY}",
                "secret_key": "${generated.RUSTFS_SECRET_KEY}",
            },
            "exports": {
                "RUSTFS_ENDPOINT": "${endpoint.RUSTFS_PORT}", "RUSTFS_REGION": "us-east-1",
                "RUSTFS_BUCKET": "${namespace}",
                "RUSTFS_ACCESS_KEY": "${generated.RUSTFS_ACCESS_KEY}",
                "RUSTFS_SECRET_KEY": "${generated.RUSTFS_SECRET_KEY}",
            },
        }})["container"]
        request = _request_without_blob(repo, spec)
        with pytest.raises(AttestationError, match="source is unavailable"):
            RestrictedComposeCompiler().attest(request)
        return
    if case == "empty":
        content = b""
        match = "empty or exceeds"
    elif case == "oversize":
        content = b"x" * (MAX_BLOB_BYTES + 1)
        match = "source is unavailable"
    else:
        content = COMPOSE_BYTES + b"\n# \xff\n"
        match = "not valid UTF-8"
    repo = make_repo(tmp_path, content=content)
    if case == "oversize":
        request = _request_without_blob(repo, spec_for())
    else:
        request, _blob = topology_request(repo)
    with pytest.raises(AttestationError, match=match):
        RestrictedComposeCompiler().attest(request)


def test_t1_pin_and_snapshot_mismatches_fail_before_parsing(tmp_path):
    repo = make_repo(tmp_path)
    request, _blob = topology_request(repo)
    bad_pin = dict(request.source_pin)
    bad_pin["size"] = 1
    with pytest.raises(AttestationError, match="source pin"):
        RestrictedComposeCompiler().attest(replace(request, source_pin=bad_pin))
    bad_snapshot = dict(request.snapshot)
    bad_snapshot["name"] = "0" * 64 + ".blob"
    with pytest.raises(AttestationError, match="snapshot"):
        RestrictedComposeCompiler().attest(replace(request, snapshot=bad_snapshot))


# ---------------------------------------------------------------------------
# T2: YAML parser and document adversaries
# ---------------------------------------------------------------------------


def _replace(text: str, old: str, new: str) -> str:
    assert old in text, old
    return text.replace(old, new, 1)


def _yaml_adversaries() -> list[tuple[str, str, str]]:
    base = COMPOSE_TEXT
    duplicate_top = base + "\nservices:\n  rustfs:\n    image: duplicate\n"
    duplicate_nested = _replace(
        base,
        "    image: rustfs/rustfs:1.0.7",
        "    image: rustfs/rustfs:1.0.7\n    image: rustfs/rustfs:1.0.7",
    )
    anchor = _replace(base, "services:", "services: &root")
    alias = base + "\nextra: *undefined\n"
    merge = _replace(base, "    restart:", "    <<: {}\n    restart:")
    explicit_tag = _replace(base, "    image: rustfs/rustfs:1.0.7", "    image: !custom rustfs/rustfs:1.0.7")
    second_document = base + "\n---\nservices: {}\n"
    extension = _replace(base, "    restart:", "    x-extension: unsafe\n    restart:")
    wrong_tag = _replace(base, "      retries: 30", "      retries: true")
    event_bound = base + "\nextra:\n" + "  - value\n" * 4200
    deep = base + "\nextra:\n" + "".join("  " * (index + 1) + "a:\n" for index in range(16))
    return [
        ("duplicate_top", duplicate_top, "duplicate mapping key"),
        ("duplicate_nested", duplicate_nested, "duplicate mapping key"),
        ("anchor", anchor, "YAML anchor"),
        ("alias", alias, "YAML alias"),
        ("merge", merge, "merge key"),
        ("explicit_tag", explicit_tag, "explicit YAML tag"),
        ("second_document", second_document, "exactly one document"),
        ("extension", extension, "unsupported field"),
        ("wrong_tag", wrong_tag, "unsupported scalar type"),
        ("event_bound", event_bound, "event bound"),
        ("depth", deep, "nesting bound"),
    ]


@pytest.mark.parametrize(("name", "text", "match"), _yaml_adversaries())
def test_t2_yaml_adversaries_are_rejected_before_allocation(
    tmp_path, monkeypatch, name, text, match,
):
    compile_text(tmp_path, COMPOSE_TEXT, name=name + "_control")
    repo = make_repo(tmp_path, content=text.encode("utf-8"), name=name)
    request, _blob = topology_request(repo)
    with pytest.raises(AttestationError, match=match):
        RestrictedComposeCompiler().attest(request)
    _reject_through_manager(monkeypatch, tmp_path, repo, name)


def test_t2_positive_control_with_comments_quotes_and_normal_structures(tmp_path):
    text = _replace(
        COMPOSE_TEXT,
        "    restart: \"no\"",
        "    restart: 'no'  # quoted string, not a YAML boolean",
    )
    topology = compile_text(tmp_path, text, name="positive")
    assert topology["restart_disabled"] is True


def test_t2_connected_manager_positive_control_allocates_persists_and_publishes(tmp_path):
    repo = make_repo(tmp_path)
    env = manager_environment(tmp_path)
    supplier_calls: list = []
    with engine.single_runner(env.state):
        prepare_with_manager(env, repo, allocator=_connected_allocator(supplier_calls))
        assert supplier_calls == [("RUSTFS_CONSOLE_PORT", "RUSTFS_PORT")]
        assert [entry[0] for entry in env.ledger] == ["validate", "provision", "await_ready"]
        store = FixtureStore(env.state)
        assert len(store.operation_paths()) == 1
        operation = store.read_operation(OPERATION)
        assert operation is not None
        record = store.read_instance(operation["instance_ids"][0])
        assert record is not None
        assert record["source_pin"]["content_sha256"] == EXPECTED_SHA256
        assert record["source_pin"]["blob_oid"] == EXPECTED_BLOB_OID
        snapshot = store.private / record["instance_id"] / record["snapshot"]["name"]
        assert snapshot.read_bytes() == COMPOSE_BYTES


# ---------------------------------------------------------------------------
# T3: canonical projection, allocation ordering and ambient isolation
# ---------------------------------------------------------------------------


def _environment_mapping_variant() -> str:
    start = COMPOSE_TEXT.index("    environment:\n")
    end = COMPOSE_TEXT.index("    volumes:\n")
    block = (
        "    environment:\n"
        "      RUSTFS_VOLUMES: \"/data/rustfs0\"\n"
        "      RUSTFS_ADDRESS: \"0.0.0.0:9000\"\n"
        "      RUSTFS_CONSOLE_ADDRESS: \"0.0.0.0:9001\"\n"
        "      RUSTFS_CONSOLE_ENABLE: \"true\"\n"
        "      RUSTFS_ACCESS_KEY: \"${RUSTFS_ACCESS_KEY:-quervant-test-access}\"\n"
        "      RUSTFS_SECRET_KEY: \"${RUSTFS_SECRET_KEY:-quervant-test-secret}\"\n"
        "      RUSTFS_OBS_LOGGER_LEVEL: \"warn\"\n"
    )
    return COMPOSE_TEXT[:start] + block + COMPOSE_TEXT[end:]


def _reordered_ports_variant() -> str:
    first = '      - "127.0.0.1:${RUSTFS_PORT:-9000}:9000"\n'
    second = '      - "127.0.0.1:${RUSTFS_CONSOLE_PORT:-9001}:9001"\n'
    swapped = _replace(COMPOSE_TEXT, first, "__FIRST_PORT__")
    swapped = _replace(swapped, second, first)
    return swapped.replace("__FIRST_PORT__", second)


def _reordered_environment_variant() -> str:
    volumes = "      - RUSTFS_VOLUMES=/data/rustfs0\n"
    address = "      - RUSTFS_ADDRESS=0.0.0.0:9000\n"
    swapped = _replace(COMPOSE_TEXT, volumes, "__FIRST_ENV__")
    swapped = _replace(swapped, address, volumes)
    return swapped.replace("__FIRST_ENV__", address)


def _empty_volume_variant() -> str:
    return _replace(COMPOSE_TEXT, "volumes:\n  rustfs-data:\n", "volumes:\n  rustfs-data: {}\n")


def test_t3_supported_variants_have_the_same_semantic_projection(tmp_path):
    base = compile_text(tmp_path, COMPOSE_TEXT, name="base")
    variants = {
        "mapping": _environment_mapping_variant(),
        "ports": _reordered_ports_variant(),
        "environment": _reordered_environment_variant(),
        "volume": _empty_volume_variant(),
    }
    for name, text in variants.items():
        observed = compile_text(tmp_path, text, name=name)
        assert semantic(observed) == semantic(base)
        # The complete pin also binds the exact source, so these must differ.
        assert observed["source_content_sha256"] != base["source_content_sha256"]
        assert canonical_digest(observed) != canonical_digest(base)


def test_t3_binding_uses_supplied_order_source_defaults_and_no_ambient_values(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("RUSTFS_PORT", "5555")
    monkeypatch.setenv("RUSTFS_CONSOLE_PORT", "5556")
    monkeypatch.setenv("RUSTFS_ACCESS_KEY", "ambient-access")
    repo = make_repo(tmp_path)
    request, _blob = topology_request(repo)
    topology = RestrictedComposeCompiler().attest(request)
    seen: list[tuple[str, ...]] = []

    def supplier(variables: tuple[str, ...]):
        seen.append(variables)
        return [41001, 41002]

    binding = TrustedBindingAllocator(supplier).allocate(
        binding_request(topology, request=request)
    )
    assert seen == [("RUSTFS_CONSOLE_PORT", "RUSTFS_PORT")]
    assert binding["ports"] == [
        {
            "variable": "RUSTFS_CONSOLE_PORT", "host_port": 41001,
            "container_port": 9001, "host_ip": "127.0.0.1", "protocol": "tcp",
        },
        {
            "variable": "RUSTFS_PORT", "host_port": 41002,
            "container_port": 9000, "host_ip": "127.0.0.1", "protocol": "tcp",
        },
    ]
    assert binding["container_name"] == f"cg-{INSTANCE}-rustfs"
    assert binding["network_name"] == f"cg-{INSTANCE}-net"
    assert binding["volume_name"] == f"cg-{INSTANCE}-rustfs-data"
    assert binding["secret_slots"] == topology["secret_slots"]
    assert all(set(slot) == {"name", "slot"} for slot in binding["secret_slots"])
    assert all("value" not in slot for slot in binding["secret_slots"])

    second_request, _blob = topology_request(repo, instance_id=SECOND_INSTANCE)
    second_topology = RestrictedComposeCompiler().attest(second_request)
    second_binding = TrustedBindingAllocator(lambda _variables: [42001, 42002]).allocate(
        binding_request(second_topology, request=second_request, instance_id=SECOND_INSTANCE)
    )
    assert second_binding["container_name"] != binding["container_name"]
    assert second_binding["network_name"] != binding["network_name"]
    assert second_binding["volume_name"] != binding["volume_name"]


def test_t3_real_loopback_port_allocation_without_runtime_services(tmp_path):
    repo = make_repo(tmp_path)
    request, _blob = topology_request(repo)
    topology = RestrictedComposeCompiler().attest(request)
    before = set()
    for _ in range(2):
        binding = TrustedBindingAllocator().allocate(binding_request(topology, request=request))
        ports = [entry["host_port"] for entry in binding["ports"]]
        assert len(ports) == 2 and len(set(ports)) == 2
        assert all(isinstance(port, int) and 1 <= port <= 65535 for port in ports)
        before.update(ports)
    assert before
    # No listener is started by this test.
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.bind(("127.0.0.1", 0))
        assert probe.getsockname()[1] > 0
    finally:
        probe.close()


@pytest.mark.parametrize(("name", "supplier", "match"), [
    ("count", lambda variables: [40001], "wrong count"),
    ("out_of_range", lambda variables: [0, 40002], "invalid port"),
    ("duplicate", lambda variables: [40001, 40001], "duplicate"),
    ("bool", lambda variables: [True, 40002], "invalid port"),
    ("not_sequence", lambda variables: "40001", "invalid sequence"),
])
def test_t3_bad_supplied_ports_are_rejected(tmp_path, name, supplier, match):
    repo = make_repo(tmp_path, name=name)
    request, _blob = topology_request(repo)
    topology = RestrictedComposeCompiler().attest(request)
    with pytest.raises(AttestationError, match=match):
        TrustedBindingAllocator(supplier).allocate(binding_request(topology, request=request))


@pytest.mark.parametrize(("name", "mutate", "match"), [
    ("image", lambda topology: topology.update(image="docker.io/rustfs/rustfs@sha256:" + "0" * 64), "image"),
    (
        "environment",
        lambda topology: topology["environment"][0].update(value="0.0.0.0:1234"),
        "environment",
    ),
    (
        "health",
        lambda topology: topology["healthcheck"].update(argv=["CMD", "wget"]),
        "healthcheck",
    ),
    ("network", lambda topology: topology.update(network="shared-network"), "instance"),
    ("volume", lambda topology: topology["volume"].update(source="shared-volume"), "instance"),
])
def test_t3_allocator_rejects_tampered_topology_before_requesting_ports(
    tmp_path, name, mutate, match
):
    repo = make_repo(tmp_path, name=name)
    request, _blob = topology_request(repo)
    topology = json.loads(json.dumps(RestrictedComposeCompiler().attest(request)))
    mutate(topology)
    digest = reference_digest(topology)
    calls: list = []
    allocation = TrustedBindingAllocator(lambda variables: calls.append(variables) or [40001, 40002])
    with pytest.raises(AttestationError, match=match):
        allocation.allocate(BindingRequest(
            topology=topology, topology_digest=digest, source_pin=request.source_pin,
            spec=request.spec, operation_id=request.operation_id,
            fixture_id=request.fixture_id, instance_id=request.instance_id,
            purpose=request.purpose,
        ))
    assert calls == []


# ---------------------------------------------------------------------------
# T4: one-field RustFS policy adversaries and bypass negative controls
# ---------------------------------------------------------------------------


def _health_field_text(field: str, value: str) -> str:
    current = {
        "retries": "      retries: 30",
        "interval": "      interval: 2s",
        "timeout": "      timeout: 2s",
        "start_period": "      start_period: 5s",
    }[field]
    return _replace(COMPOSE_TEXT, current, f"      {field}: {value}")


def _policy_adversaries() -> list[tuple[str, str, str]]:
    base = COMPOSE_TEXT
    return [
        ("mutable_image", _replace(base, "rustfs/rustfs:1.0.7@sha256:69bd3c4d8d79b74723bfd68c9fbd9085155d4d4b44a5a136d87502f3075cc68c", "rustfs/rustfs:1.0.7"), "image"),
        ("wrong_registry", _replace(base, "image: rustfs/rustfs", "image: ghcr.io/rustfs/rustfs"), "image"),
        ("wrong_digest", _replace(base, "69bd3c4d8d79b74723bfd68c9fbd9085155d4d4b44a5a136d87502f3075cc68c", "0" * 64), "image"),
        ("extra_service", _replace(base, "volumes:\n  rustfs-data:\n", "  other:\n    image: rustfs/rustfs:1.0.7\nvolumes:\n  rustfs-data:\n"), "services must contain"),
        ("extra_field", _replace(base, "    restart:", '    privileged: "enabled"\n    restart:'), "unsupported field"),
        ("public_port", _replace(base, '      - "127.0.0.1:${RUSTFS_PORT', '      - "0.0.0.0:${RUSTFS_PORT'), "loopback"),
        ("duplicate_port", _replace(base, '      - "127.0.0.1:${RUSTFS_CONSOLE_PORT:-9001}:9001"', '      - "127.0.0.1:${RUSTFS_PORT:-9000}:9000"'), "duplicated"),
        ("undeclared_port", _replace(base, "RUSTFS_CONSOLE_PORT:-9001", "RUSTFS_OTHER_PORT:-9001"), "not declared"),
        ("wrong_target", _replace(base, '${RUSTFS_CONSOLE_PORT:-9001}:9001"', '${RUSTFS_CONSOLE_PORT:-9001}:9002"'), "not declared"),
        ("udp", _replace(base, '${RUSTFS_PORT:-9000}:9000"', '${RUSTFS_PORT:-9000}:9000/udp"'), "loopback variable"),
        ("bind_mount", _replace(base, "      - rustfs-data:/data/rustfs0", "      - ./data:/data/rustfs0"), "volume"),
        ("external_volume", _replace(base, "volumes:\n  rustfs-data:\n", 'volumes:\n  rustfs-data:\n    external: "true"\n'), "null or an empty"),
        ("device", _replace(base, "    restart:", '    devices: ["/dev/null:/dev/null"]\n    restart:'), "unsupported field"),
        ("extra_environment", _replace(base, "      - RUSTFS_OBS_LOGGER_LEVEL=warn", "      - RUSTFS_OBS_LOGGER_LEVEL=warn\n      - RUSTFS_EXTRA=x"), "environment"),
        ("missing_environment", _replace(base, "      - RUSTFS_OBS_LOGGER_LEVEL=warn\n", ""), "environment"),
        ("non_string_environment", _replace(_environment_mapping_variant(), 'RUSTFS_VOLUMES: "/data/rustfs0"', "RUSTFS_VOLUMES: 123"), "environment"),
        ("duplicate_environment", _replace(base, "      - RUSTFS_OBS_LOGGER_LEVEL=warn", "      - RUSTFS_VOLUMES=/data/rustfs0\n      - RUSTFS_OBS_LOGGER_LEVEL=warn"), "duplicated"),
        ("ambient_expression", _replace(base, "RUSTFS_VOLUMES=/data/rustfs0", "RUSTFS_VOLUMES=${AMBIENT_VOLUME}"), "environment"),
        ("credential_default", _replace(base, "${RUSTFS_ACCESS_KEY:-quervant-test-access}", "${RUSTFS_ACCESS_KEY:-other-secret}"), "typed slot"),
        ("credential_literal", _replace(base, "${RUSTFS_SECRET_KEY:-quervant-test-secret}", "literal-secret"), "typed slot"),
        ("wrong_health_argv", _replace(base, '"curl"', '"wget"'), "healthcheck"),
        ("cmd_shell", _replace(base, 'test: ["CMD", "curl", "-f", "http://127.0.0.1:9000/health"]', 'test: "CMD-SHELL curl -f http://127.0.0.1:9000/health"'), "sequence"),
        ("external_health", _replace(base, "http://127.0.0.1:9000/health", "http://example.invalid/health"), "healthcheck"),
        ("zero_interval", _replace(base, "      interval: 2s", "      interval: 0s"), "interval"),
        ("long_interval", _replace(base, "      interval: 2s", "      interval: 3601s"), "interval"),
        ("zero_timeout", _replace(base, "      timeout: 2s", "      timeout: 0s"), "timeout"),
        ("long_timeout", _replace(base, "      timeout: 2s", "      timeout: 301s"), "timeout"),
        ("zero_retries", _replace(base, "      retries: 30", "      retries: 0"), "retries"),
        ("long_retries", _replace(base, "      retries: 30", "      retries: 101"), "retries"),
        ("long_digits_retries", _health_field_text("retries", "9" * 5000), "retries"),
        ("long_digits_interval", _health_field_text("interval", "9" * 5000 + "s"), "interval"),
        ("long_digits_timeout", _health_field_text("timeout", "9" * 5000 + "s"), "timeout"),
        ("long_digits_start_period", _health_field_text("start_period", "9" * 5000 + "s"), "start period"),
        ("float_retries", _replace(base, "      retries: 30", "      retries: 1.5"), "scalar"),
        ("security_escape", _replace(base, "no-new-privileges:true", "seccomp=unconfined"), "security"),
        ("restart_enabled", _replace(base, '    restart: "no"', '    restart: "always"'), "restart"),
    ]


@pytest.mark.parametrize(("field", "value", "accepted"), [
    ("retries", "1", True),
    ("retries", "100", True),
    ("retries", "101", False),
    ("retries", "0", False),
    ("retries", "9" * 5000, False),
    ("interval", "1s", True),
    ("interval", "3600s", True),
    ("interval", "3601s", False),
    ("interval", "0s", False),
    ("interval", "9" * 5000 + "s", False),
    ("timeout", "1s", True),
    ("timeout", "300s", True),
    ("timeout", "301s", False),
    ("timeout", "0s", False),
    ("timeout", "9" * 5000 + "s", False),
    ("start_period", "1s", True),
    ("start_period", "3600s", True),
    ("start_period", "3601s", False),
    ("start_period", "0s", False),
    ("start_period", "9" * 5000 + "s", False),
])
def test_t4_healthcheck_bounds_and_long_scalars(tmp_path, field, value, accepted):
    text = _health_field_text(field, value)
    label = field.replace("_", " ")
    if accepted:
        topology = compile_text(tmp_path, text, name="boundary_" + field)
        key = "retries" if field == "retries" else field + "_seconds"
        assert topology["healthcheck"][key] == int(value.removesuffix("s"))
        return
    repo = make_repo(tmp_path, content=text.encode("utf-8"), name="boundary_rejected_" + field)
    request, _blob = topology_request(repo)
    with pytest.raises(AttestationError, match=label):
        RestrictedComposeCompiler().attest(request)


@pytest.mark.parametrize(("name", "text", "match"), _policy_adversaries())
def test_t4_one_field_policy_adversaries_are_rejected_without_effects(
    tmp_path, monkeypatch, name, text, match,
):
    compile_text(tmp_path, COMPOSE_TEXT, name=name + "_control")
    repo = make_repo(tmp_path, content=text.encode("utf-8"), name=name)
    request, _blob = topology_request(repo)
    with pytest.raises(AttestationError, match=match):
        RestrictedComposeCompiler().attest(request)
    _reject_through_manager(monkeypatch, tmp_path, repo, name)


@pytest.mark.parametrize(("field", "value", "match"), [
    ("retries", "9" * 5000, "retries"),
    ("interval", "9" * 5000 + "s", "interval"),
    ("timeout", "9" * 5000 + "s", "timeout"),
    ("start_period", "9" * 5000 + "s", "start period"),
])
def test_t4_long_healthcheck_scalars_are_rejected_through_manager_without_effects(
    tmp_path, monkeypatch, field, value, match,
):
    text = _health_field_text(field, value)
    name = "long_manager_" + field
    repo = make_repo(tmp_path, content=text.encode("utf-8"), name=name)
    request, _blob = topology_request(repo)
    with pytest.raises(AttestationError, match=match):
        RestrictedComposeCompiler().attest(request)
    _env, supplier_calls, error = _reject_through_manager(monkeypatch, tmp_path, repo, name)
    assert supplier_calls == []
    assert "9" * 32 not in str(error)


def _attempt_rejection(tmp_path: Path, text: str, match: str) -> bool:
    repo = make_repo(tmp_path, content=text.encode("utf-8"), name="mutated")
    request, _blob = topology_request(repo)
    try:
        RestrictedComposeCompiler().attest(request)
    except AttestationError as exc:
        return match in str(exc)
    return False


@pytest.mark.parametrize(("name", "old", "new", "match", "attribute", "bypass"), [
    (
        "image",
        "image: rustfs/rustfs:1.0.7@sha256:69bd3c4d8d79b74723bfd68c9fbd9085155d4d4b44a5a136d87502f3075cc68c",
        "image: rustfs/rustfs:1.0.7",
        "image", "_IMAGES",
        None,
    ),
    (
        "listener",
        '      - "127.0.0.1:${RUSTFS_PORT:-9000}:9000"',
        '      - "0.0.0.0:${RUSTFS_PORT:-9000}:9000"',
        "loopback", "_PORT",
        re.compile(r"(?:127\.0\.0\.1|0\.0\.0\.0):\$\{([A-Z_][A-Z0-9_]*)(?::-([1-9][0-9]{0,4}))?\}:([1-9][0-9]{0,4})"),
    ),
    (
        "credential",
        "${RUSTFS_ACCESS_KEY:-quervant-test-access}",
        "${RUSTFS_ACCESS_KEY:-other-secret}",
        "typed slot", "_ACCESS_FALLBACK",
        "${RUSTFS_ACCESS_KEY:-other-secret}",
    ),
    (
        "mount",
        "      - rustfs-data:/data/rustfs0",
        "      - ./data:/data/rustfs0",
        "volume", "_MOUNT",
        "./data:/data/rustfs0",
    ),
    (
        "security",
        "no-new-privileges:true",
        "seccomp=unconfined",
        "security", "_SECURITY_OPT",
        "seccomp=unconfined",
    ),
])
def test_t4_high_risk_family_bypass_defeats_only_its_rejection_then_restores(
    tmp_path, monkeypatch, name, old, new, match, attribute, bypass
):
    assert _attempt_rejection(tmp_path, COMPOSE_TEXT, "never") is False
    mutated = _replace(COMPOSE_TEXT, old, new)
    assert _attempt_rejection(tmp_path / name, mutated, match) is True
    with monkeypatch.context() as patch:
        if name == "image":
            patch.setattr(fixture_compose, attribute, fixture_compose._IMAGES | {new.split(": ", 1)[1]})
        elif name == "credential":
            patch.setattr(fixture_compose, attribute, bypass)
            patch.setattr(fixture_compose, "_ACCESS_VALUE", bypass)
        else:
            patch.setattr(fixture_compose, attribute, bypass)
        # The corresponding rejection assertion no longer holds: this is the
        # observed negative-control failure location.
        assert _attempt_rejection(tmp_path / (name + "_bypass"), mutated, match) is False
    # Restoring only that validator restores the rejection.
    assert _attempt_rejection(tmp_path / (name + "_restored"), mutated, match) is True


def test_t4_mutable_image_bypass_reaches_connected_effects_until_restored(
    tmp_path, monkeypatch
):
    mutable_text = _replace(
        COMPOSE_TEXT,
        "image: rustfs/rustfs:1.0.7@sha256:69bd3c4d8d79b74723bfd68c9fbd9085155d4d4b44a5a136d87502f3075cc68c",
        "image: rustfs/rustfs:1.0.7",
    )
    mutable_bytes = mutable_text.encode("utf-8")
    repo = make_repo(tmp_path, content=mutable_bytes, name="mutable_image")
    request, _blob = topology_request(repo)
    with pytest.raises(AttestationError, match="image"):
        RestrictedComposeCompiler().attest(request)

    env = manager_environment(tmp_path / "bypass")
    supplier_calls: list = []
    with monkeypatch.context() as patch:
        patch.setattr(
            fixture_compose, "_IMAGES",
            fixture_compose._IMAGES | {"rustfs/rustfs:1.0.7"},
        )
        with engine.single_runner(env.state):
            prepare_with_manager(env, repo, allocator=_connected_allocator(supplier_calls))
            assert supplier_calls == [("RUSTFS_CONSOLE_PORT", "RUSTFS_PORT")]
            assert [entry[0] for entry in env.ledger] == [
                "validate", "provision", "await_ready",
            ]
            store = FixtureStore(env.state)
            operation = store.read_operation(OPERATION)
            assert operation is not None
            assert store.operation_paths() and store.instance_paths()
            record = store.read_instance(operation["instance_ids"][0])
            assert record is not None
            assert record["snapshot"]["content_sha256"] == hashlib.sha256(
                mutable_bytes
            ).hexdigest()
            snapshot = store.private / record["instance_id"] / record["snapshot"]["name"]
            assert snapshot.read_bytes() == mutable_bytes
            with pytest.raises(AssertionError):
                _assert_zero_manager_effects(env, supplier_calls)

    with pytest.raises(AttestationError, match="image"):
        RestrictedComposeCompiler().attest(request)
    restored_env = manager_environment(tmp_path / "restored")
    supplier_calls_restored: list = []
    with engine.single_runner(restored_env.state):
        with pytest.raises(FixtureLifecycleError) as exc:
            prepare_with_manager(
                restored_env, repo,
                allocator=_connected_allocator(supplier_calls_restored),
            )
        assert exc.value.code == "FIXTURE_ADMISSION_FAILED"
        _assert_zero_manager_effects(restored_env, supplier_calls_restored)


# ---------------------------------------------------------------------------
# T5: real manager persistence, recovery, and tamper refusal
# ---------------------------------------------------------------------------


def test_t5_manager_persists_real_topology_binding_snapshot_and_no_credentials(tmp_path):
    repo = make_repo(tmp_path)
    env = manager_environment(tmp_path)
    with engine.single_runner(env.state):
        prepare_with_manager(env, repo)
        store = FixtureStore(env.state)
        operation = store.read_operation(OPERATION)
        assert operation is not None
        record = store.read_instance(operation["instance_ids"][0])
        assert record is not None
        assert record["schema"] == fixture_lifecycle.SCHEMA_V2
        assert record["source_pin"]["content_sha256"] == EXPECTED_SHA256
        assert record["source_pin"]["blob_oid"] == EXPECTED_BLOB_OID
        assert record["snapshot"] == {
            "name": EXPECTED_SHA256 + ".blob",
            "size": 1555,
            "content_sha256": EXPECTED_SHA256,
        }
        assert record["topology"] == expected_topology(instance_id=record["instance_id"])
        assert record["topology_digest"] == reference_digest(record["topology"])
        assert record["binding_digest"] == reference_digest(record["binding"])
        assert record["binding"]["operation_id"] == OPERATION
        assert record["binding"]["fixture_id"] == "container"
        assert record["binding"]["instance_id"] == record["instance_id"]
        assert record["binding"]["topology_digest"] == record["topology_digest"]
        assert record["binding"]["container_name"] == f"cg-{record['instance_id']}-rustfs"
        assert record["binding"]["network_name"] == f"cg-{record['instance_id']}-net"
        assert record["binding"]["volume_name"] == f"cg-{record['instance_id']}-rustfs-data"
        assert [entry["host_port"] for entry in record["binding"]["ports"]] == [35100, 35110]
        snapshot = store.private / record["instance_id"] / record["snapshot"]["name"]
        assert snapshot.read_bytes() == COMPOSE_BYTES
        durable = json.dumps(record, sort_keys=True)
        for default in CREDENTIAL_DEFAULTS:
            assert default not in durable
        assert "${RUSTFS_ACCESS_KEY" not in durable
        assert "${RUSTFS_SECRET_KEY" not in durable
        assert [entry[0] for entry in env.ledger] == ["validate", "provision", "await_ready"]


def test_t5_invalid_compilation_or_allocation_writes_no_journal_and_calls_no_provider(
    tmp_path, monkeypatch
):
    commands: list[list[str]] = []
    real_popen = subprocess.Popen

    def recording_popen(argv, *args, **kwargs):
        commands.append(list(argv))
        return real_popen(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", recording_popen)
    bad_source = make_repo(
        tmp_path, name="bad_source",
        content=_replace(
            COMPOSE_TEXT,
            "image: rustfs/rustfs:1.0.7@sha256:69bd3c4d8d79b74723bfd68c9fbd9085155d4d4b44a5a136d87502f3075cc68c",
            "image: rustfs/rustfs:latest",
        ).encode("utf-8"),
    )
    env = manager_environment(tmp_path / "invalid_source")
    with engine.single_runner(env.state):
        with pytest.raises(FixtureLifecycleError) as exc:
            prepare_with_manager(env, bad_source)
        assert exc.value.code == "FIXTURE_ADMISSION_FAILED"
        assert FixtureStore(env.state).operation_paths() == []
        assert FixtureStore(env.state).instance_paths() == []
        assert env.ledger == []

    good_source = make_repo(tmp_path, name="good_source")
    env = manager_environment(tmp_path / "invalid_allocation")
    with engine.single_runner(env.state):
        with pytest.raises(FixtureLifecycleError) as exc:
            prepare_with_manager(
                env, good_source,
                allocator=TrustedBindingAllocator(lambda _variables: [35000, 35000]),
            )
        assert exc.value.code == "FIXTURE_ADMISSION_FAILED"
        assert FixtureStore(env.state).operation_paths() == []
        assert FixtureStore(env.state).instance_paths() == []
        assert env.ledger == []
    assert commands
    assert {Path(command[0]).name for command in commands} == {"git"}


def test_t5_worktree_and_head_changes_retain_original_pins(tmp_path):
    repo = make_repo(tmp_path)
    env = manager_environment(tmp_path)
    with engine.single_runner(env.state):
        prepare_with_manager(env, repo)
        store = FixtureStore(env.state)
        operation = store.read_operation(OPERATION)
        record = store.read_instance(operation["instance_ids"][0])
        original = json.loads(json.dumps(record))
        (repo.root / COMPOSE_FILE).write_bytes(b"services: {}\n")
        repo.commit("candidate replacement")
        env.ledger.clear()
        results = FixtureRecovery(
            store=store, registry=env.registry,
        ).reconcile(operation_id=OPERATION)
        assert results[0].phase == FixturePhase.CLEANED.value
        final = store.read_instance(record["instance_id"])
        assert final["source_pin"] == original["source_pin"]
        assert final["snapshot"] == original["snapshot"]
        assert final["topology"] == original["topology"]
        assert final["topology_digest"] == original["topology_digest"]
        assert final["binding"] == original["binding"]
        assert final["binding_digest"] == original["binding_digest"]
        kinds = [entry[0] for entry in env.ledger]
        assert kinds.count("inspect") >= 1 and kinds.count("destroy") == 1
        assert "provision" not in kinds and "await_ready" not in kinds
        assert all(entry[1] == record["instance_id"] for entry in env.ledger)


@pytest.mark.parametrize("damage", [
    "source_pin", "snapshot", "topology", "binding", "topology_digest", "binding_digest",
])
def test_t5_mutated_stored_evidence_is_refused_before_further_provider_effects(tmp_path, damage):
    repo = make_repo(tmp_path)
    env = manager_environment(tmp_path)
    with engine.single_runner(env.state):
        prepare_with_manager(env, repo)
        store = FixtureStore(env.state)
        operation = store.read_operation(OPERATION)
        assert operation is not None
        record = store.read_instance(operation["instance_ids"][0])
        original = json.loads(json.dumps(record))
        damaged = json.loads(json.dumps(record))
        if damage == "source_pin":
            damaged["source_pin"]["size"] = 1
        elif damage == "snapshot":
            damaged["snapshot"]["size"] = 1
        elif damage == "topology":
            damaged["topology"]["environment"][0]["value"] = "changed"
        elif damage == "binding":
            damaged["binding"]["ports"][0]["host_port"] = 1
        elif damage == "topology_digest":
            damaged["topology_digest"] = "0" * 64
        else:
            damaged["binding_digest"] = "0" * 64
        store.write_instance(damaged)
        instance_before = store.instance_path(record["instance_id"]).read_bytes()
        operation_before = store.operation_path(OPERATION).read_bytes()
        env.ledger.clear()
        results = FixtureRecovery(
            store=store, registry=env.registry,
        ).reconcile(operation_id=OPERATION)
        assert results[0].phase == FixturePhase.UNCERTAIN.value
        assert results[0].code == "FIXTURE_RECORD_INVALID"
        assert not results[0].cleaned
        assert env.ledger == []
        assert store.instance_path(record["instance_id"]).read_bytes() == instance_before
        assert store.operation_path(OPERATION).read_bytes() == operation_before
        persisted = store.read_instance(record["instance_id"])
        assert persisted[damage] == damaged[damage]
        assert persisted["source_pin"] == original["source_pin"] or damage == "source_pin"


def test_t5_no_runtime_subprocess_is_reached(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    env = manager_environment(tmp_path)
    commands: list[list[str]] = []
    real_popen = subprocess.Popen

    def recording_popen(argv, *args, **kwargs):
        commands.append(list(argv))
        return real_popen(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", recording_popen)
    with engine.single_runner(env.state):
        prepare_with_manager(env, repo)
    assert commands
    executables = [Path(command[0]).name for command in commands]
    assert set(executables) == {"git"}
    assert not any(
        "podman" in executable or "docker" in executable or "compose" in executable
        for executable in executables
    )


# ---------------------------------------------------------------------------
# T6: public refusal, dependency and supply-chain boundary
# ---------------------------------------------------------------------------


def test_t6_public_fixture_execution_stays_refused_and_no_provider_is_registered(tmp_path):
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        repo = root / "repo"
        repo.mkdir()
        (repo / ".git").mkdir()
        guide = root / "guide.md"
        guide.write_text("# Guide\nPlan the work.")
        roadmap = root / "roadmap.md"
        roadmap.write_text((ROOT / "examples" / "roadmap.v2.md").read_text())
        state = root / "state"
        context = WorkflowContext(
            repo, roadmap, state, guide=guide, fixture_specs={"container": spec_for()},
        )
        with pytest.raises(StopWorkflow, match="FIXTURE_EXECUTION_UNAVAILABLE"):
            DefaultOrchestrator(context)
        assert not state.exists()
    engine_source = (ROOT / "src" / "codegrinder" / "engine.py").read_text()
    assert "FixtureRegistry(" not in engine_source


def test_t6_fixture_and_dependency_are_exactly_pinned():
    assert COMPOSE_PATH.is_file()
    assert COMPOSE_PATH.read_bytes() == COMPOSE_BYTES
    output = subprocess.run(
        ["git", "hash-object", str(COMPOSE_PATH)],
        capture_output=True, check=True, text=True,
    ).stdout.strip()
    assert output == EXPECTED_BLOB_OID
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())
    assert "PyYAML==6.0.3" in project["project"]["dependencies"]
    lock = tomllib.loads((ROOT / "uv.lock").read_text())
    packages = {package["name"]: package for package in lock["package"]}
    assert packages["pyyaml"]["version"] == "6.0.3"
    assert "pyyaml" in {entry["name"] for entry in packages["codegrinder"]["dependencies"]}
