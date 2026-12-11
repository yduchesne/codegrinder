"""FIXTURE-03-B borrowed external provider, snapshot and recovery tests.

The loopback protocol server is the only service substitution. The real
manager, journal, session, provider and worker subprocess are exercised.
"""
from __future__ import annotations

import json
import os
import subprocess
from collections import Counter
from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType

import pytest

from codegrinder import engine, fixture_external, fixture_lifecycle
from codegrinder.fixture_external import ExternalFixtureProvider
from codegrinder.fixture_lifecycle import (
    FixtureLifecycleError,
    FixtureManager,
    FixturePhase,
    FixturePreparationError,
    FixtureRecovery,
    FixtureRegistry,
    FixtureStore,
)
from codegrinder.fixture_provider import (
    FixtureConnection,
    FixtureContext,
    FixtureHandle,
    FixtureOwnership,
    FixtureResolvedInputs,
    FixtureStatus,
)
from codegrinder.fixture_source import TrustedSourceSelection
from codegrinder.fixture_spec import FixtureSpec, parse_fixture_specs
from fixture_server_support import ProtocolServer, ProtocolState

SECRET = "fixture-" + "sentinel-" + "external"
ACCESS = "AKIDEXAMPLE"
REGION = "us-east-1"
BOOT_ID = "12345678-1234-4234-8234-123456789abc"
FIXED_INSTANCE = "b" * 32


class SimulatedCrash(BaseException):
    """Process death; never classified as an ordinary provider failure."""


class Ambient(dict):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.reads: Counter[str] = Counter()

    def __getitem__(self, key):
        self.reads[key] += 1
        return super().__getitem__(key)


class ManualClock:
    def __init__(self, value: float = 1000.0):
        self.value = value

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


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

    def git(self, *args: str) -> bytes:
        return subprocess.run(
            ["git", "-C", str(self.root), *args],
            capture_output=True,
            check=True,
            env=self.env,
        ).stdout

    def selection(self) -> TrustedSourceSelection:
        root = Path(os.path.realpath(self.root))
        common = self.git("rev-parse", "--git-common-dir").decode().strip()
        common_path = Path(common)
        if not common_path.is_absolute():
            common_path = root / common_path
        return TrustedSourceSelection(
            root,
            Path(os.path.realpath(common_path)),
            self.git("rev-parse", "HEAD").decode().strip(),
        )


def make_selection(tmp_path: Path) -> TrustedSourceSelection:
    root = tmp_path / "trusted"
    root.mkdir()
    repo = GitRepo(root)
    repo.git("init", "-q")
    (root / "README.md").write_text("fixture\n")
    repo.git("add", "-A")
    repo.git("commit", "-qm", "fixture")
    return repo.selection()


def valid_identity() -> dict:
    return {"pid": 4242, "boot_id": BOOT_ID, "start_ticks": "77"}


def external_spec(
    fixture_id: str = "alpha",
    *,
    env_prefix: str = "SHARED",
    export_prefix: str | None = None,
    probe_only: bool = False,
    include_isolation: bool = True,
    startup_timeout_seconds: int | None = None,
) -> FixtureSpec:
    prefix = export_prefix or fixture_id.upper()
    environment = [
        env_prefix + "_ENDPOINT",
        env_prefix + "_REGION",
        env_prefix + "_ACCESS_KEY",
        env_prefix + "_SECRET_KEY",
    ]
    definition: dict = {
        "provider": "external",
        "settings": {"environment": environment},
        "readiness": {
            "type": "s3",
            "health_path": "/health",
            "endpoint": "${env." + env_prefix + "_ENDPOINT}",
            "region": "${env." + env_prefix + "_REGION}",
            "access_key": "${env." + env_prefix + "_ACCESS_KEY}",
            "secret_key": "${env." + env_prefix + "_SECRET_KEY}",
        },
        "exports": {
            prefix + "_ENDPOINT": "${env." + env_prefix + "_ENDPOINT}",
            prefix + "_REGION": "${env." + env_prefix + "_REGION}",
            prefix + "_BUCKET": "${namespace}",
            prefix + "_ACCESS_KEY": "${env." + env_prefix + "_ACCESS_KEY}",
            prefix + "_SECRET_KEY": "${env." + env_prefix + "_SECRET_KEY}",
        },
    }
    if startup_timeout_seconds is not None:
        definition["startup_timeout_seconds"] = startup_timeout_seconds
    if probe_only:
        definition["settings"] = {
            "environment": [env_prefix + "_ENDPOINT"],
            "isolation": {"mode": "probe-only"},
        }
        definition["readiness"] = {
            "type": "http",
            "health_path": "/health",
            "endpoint": "${env." + env_prefix + "_ENDPOINT}",
        }
        definition["exports"] = {}
    elif include_isolation:
        definition["settings"]["isolation"] = {
            "mode": "s3-bucket",
            "namespace_export": prefix + "_BUCKET",
        }
    else:
        definition["exports"] = {
            prefix + "_ENDPOINT": "${env." + env_prefix + "_ENDPOINT}",
            prefix + "_REGION": "${env." + env_prefix + "_REGION}",
            prefix + "_ACCESS_KEY": "${env." + env_prefix + "_ACCESS_KEY}",
            prefix + "_SECRET_KEY": "${env." + env_prefix + "_SECRET_KEY}",
        }
    return parse_fixture_specs({fixture_id: definition})[fixture_id]


def ambient_for(server: ProtocolServer, prefix: str = "SHARED") -> Ambient:
    return Ambient({
        prefix + "_ENDPOINT": server.endpoint,
        prefix + "_REGION": REGION,
        prefix + "_ACCESS_KEY": ACCESS,
        prefix + "_SECRET_KEY": SECRET,
    })


def manager_for(
    state: Path,
    provider: object | None = None,
    *,
    clock=None,
) -> FixtureManager:
    provider = provider or ExternalFixtureProvider()
    registry = FixtureRegistry({"external": provider}, v2_only=("external",))
    if clock is None:
        return FixtureManager(state_dir=state, registry=registry)
    return FixtureManager(state_dir=state, registry=registry, clock=clock)


class FractionalProvisionProvider(ExternalFixtureProvider):
    """Consume part of the manager budget while provisioning succeeds."""

    def __init__(self, clock: ManualClock):
        super().__init__(clock=clock)
        self.clock = clock

    def provision(self, spec, context):
        handle = super().provision(spec, context)
        self.clock.advance(0.5)
        return handle


def prepare(
    manager: FixtureManager,
    selection: TrustedSourceSelection,
    specs: Mapping[str, FixtureSpec],
    ambient: Mapping[str, str],
    *,
    operation_id: str = "D03-B-001-CODE",
):
    return manager.prepare_v2(
        operation_id=operation_id,
        pr_id="D03-B",
        stage="CODE",
        fixture_ids=list(specs),
        specs=specs,
        selection=selection,
        ambient=ambient,
    )


def read_operation(state: Path, operation_id: str = "D03-B-001-CODE"):
    return FixtureStore(state).read_operation(operation_id)


def crash_writes(store: FixtureStore, *, instance_phase: str | None = None) -> None:
    original_instance = store.write_instance

    def write_instance(record):
        if instance_phase is not None and record.get("phase") == instance_phase:
            raise SimulatedCrash()
        original_instance(record)

    store.write_instance = write_instance


def files_under(root: Path) -> list[Path]:
    return [path for path in root.rglob("*") if path.is_file()]


def encoded_dtd_list_body() -> bytes:
    """A well-formed ListBuckets result whose DTD is hidden by UTF-16 bytes."""
    text = (
        '<!DOCTYPE ListAllMyBucketsResult ['
        '<!ENTITY harmless "fixture">]>'
        '<ListAllMyBucketsResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
        "<Owner><ID>&harmless;</ID></Owner>"
        "<Buckets><Bucket><Name>one</Name></Bucket></Buckets>"
        "</ListAllMyBucketsResult>"
    )
    return text.encode("utf-16")


def advance_after_ready_instance_write(
    store: FixtureStore, clock: ManualClock, expiry: float
) -> list[tuple[float, str]]:
    """Run the real writer, then advance to exact expiry after an instance READY write."""
    original = store.write_instance
    observed: list[tuple[float, str]] = []

    def write_instance(record):
        original(record)
        if record.get("phase") == FixturePhase.READY.value and not observed:
            assert clock() < expiry
            observed.append((clock(), record["phase"]))
            clock.value = expiry

    store.write_instance = write_instance
    return observed


def crash_after_ready_instance_write(store: FixtureStore) -> list[str]:
    original = store.write_instance
    crashed: list[str] = []

    def write_instance(record):
        original(record)
        if record.get("phase") == FixturePhase.READY.value and not crashed:
            crashed.append(record["phase"])
            raise SimulatedCrash()

    store.write_instance = write_instance
    return crashed


def test_e1_multi_fixture_snapshot_reads_each_declared_name_once(tmp_path):
    selection = make_selection(tmp_path)
    state = tmp_path / "state"
    specs = {
        "alpha": external_spec("alpha"),
        "beta": external_spec("beta"),
    }
    with ProtocolServer(ProtocolState(access_key=ACCESS, secret_key=SECRET, region=REGION)) as server:
        ambient = ambient_for(server)
        callbacks: list[str] = []
        with engine.single_runner(state):
            session = prepare(manager_for(state), selection, specs, ambient)
            assert ambient.reads == {
                "SHARED_ENDPOINT": 1,
                "SHARED_REGION": 1,
                "SHARED_ACCESS_KEY": 1,
                "SHARED_SECRET_KEY": 1,
            }
            assert len(session.connections) == 2
            instance_ids = read_operation(state)["instance_ids"]
            assert len(instance_ids) == 2
            for spec, connection in zip(specs.values(), session.connections):
                environment = connection.environment
                assert set(environment) == set(spec.exports)
                assert environment[spec.isolation.namespace_export] in {
                    "cg-" + item for item in instance_ids
                }
                assert environment[next(
                    name for name, value in spec.exports.items()
                    if value == "${env.SHARED_ENDPOINT}"
                )] == server.endpoint
            outcome = session.run_workload(
                qualify=lambda connections: callbacks.append("qualify"),
                admit=lambda: callbacks.append("admit"),
                launch=lambda: (callbacks.append("launch"), valid_identity())[1],
                quiesce=lambda identity, timeout: callbacks.append("quiesce"),
                observe=lambda identity: "EXITED",
            )
            assert callbacks == ["qualify", "admit", "launch", "quiesce"]
            assert outcome.process == valid_identity()
        assert {record["method"] for record in server.state.records} == {"GET", "HEAD"}
        assert len(server.state.records) == 6


@pytest.mark.parametrize("mutation", ["missing", "empty", "none", "integer"])
def test_e2_missing_or_invalid_ambient_input_refuses_before_effects(tmp_path, mutation):
    selection = make_selection(tmp_path)
    state = tmp_path / "state"
    spec = external_spec("alpha")
    with ProtocolServer(ProtocolState(access_key=ACCESS, secret_key=SECRET, region=REGION)) as server:
        ambient = ambient_for(server)
        if mutation == "missing":
            del ambient["SHARED_ENDPOINT"]
        elif mutation == "empty":
            ambient["SHARED_ENDPOINT"] = ""
        elif mutation == "none":
            ambient["SHARED_ENDPOINT"] = None
        else:
            ambient["SHARED_ENDPOINT"] = 123
        with engine.single_runner(state):
            with pytest.raises(FixtureLifecycleError, match="FIXTURE_CONFIG_INVALID"):
                prepare(manager_for(state), selection, {"alpha": spec}, ambient)
        assert server.state.records == []
        assert read_operation(state) is None
        assert not (state / "fixtures").exists()


def test_e2_legacy_missing_isolation_refuses_before_ambient_or_network(tmp_path):
    selection = make_selection(tmp_path)
    state = tmp_path / "state"
    spec = external_spec("alpha", include_isolation=False)
    with ProtocolServer(ProtocolState(access_key=ACCESS, secret_key=SECRET, region=REGION)) as server:
        ambient = ambient_for(server)
        with engine.single_runner(state):
            with pytest.raises(FixtureLifecycleError, match="FIXTURE_CONFIG_INVALID"):
                prepare(manager_for(state), selection, {"alpha": spec}, ambient)
        assert sum(ambient.reads.values()) == 0
        assert server.state.records == []
        assert read_operation(state) is None


def test_e2_probe_only_cannot_enter_workflow_preparation(tmp_path):
    selection = make_selection(tmp_path)
    state = tmp_path / "state"
    spec = external_spec("alpha", probe_only=True)
    with ProtocolServer(ProtocolState(access_key=ACCESS, secret_key=SECRET, region=REGION)) as server:
        ambient = Ambient({"SHARED_ENDPOINT": server.endpoint})
        with engine.single_runner(state):
            with pytest.raises(FixtureLifecycleError, match="FIXTURE_CONFIG_INVALID"):
                prepare(manager_for(state), selection, {"alpha": spec}, ambient)
        assert ambient.reads == {}
        assert server.state.records == []


def test_e3_snapshot_values_do_not_change_after_ambient_mutation(tmp_path):
    selection = make_selection(tmp_path)
    state = tmp_path / "state"
    spec = external_spec("alpha")
    with ProtocolServer(ProtocolState(access_key=ACCESS, secret_key=SECRET, region=REGION)) as server:
        ambient = ambient_for(server)
        captured: list[tuple[FixtureConnection, ...]] = []
        with engine.single_runner(state):
            session = prepare(manager_for(state), selection, {"alpha": spec}, ambient)
            expected_endpoint = session.connections[0].environment["ALPHA_ENDPOINT"]
            ambient["SHARED_ENDPOINT"] = "http://127.0.0.1:1"
            ambient["SHARED_SECRET_KEY"] = "changed"
            session.run_workload(
                qualify=lambda connections: captured.append(tuple(connections)),
                admit=lambda: None,
                launch=valid_identity,
                quiesce=lambda identity, timeout: None,
                observe=lambda identity: "EXITED",
            )
        assert captured[0][0].environment["ALPHA_ENDPOINT"] == expected_endpoint
        assert captured[0][0].environment["ALPHA_SECRET_KEY"] == SECRET
        assert ambient.reads["SHARED_ENDPOINT"] == 1
        assert ambient.reads["SHARED_SECRET_KEY"] == 1


def test_e4_namespace_collision_refuses_before_journal(tmp_path, monkeypatch):
    selection = make_selection(tmp_path)
    state = tmp_path / "state"
    spec = external_spec("alpha")
    with ProtocolServer(ProtocolState(access_key=ACCESS, secret_key=SECRET, region=REGION)) as server:
        ambient = ambient_for(server)
        with engine.single_runner(state):
            manager = manager_for(state)
            monkeypatch.setattr(
                manager.store, "new_instance_id", lambda reserved=None: FIXED_INSTANCE
            )
            monkeypatch.setattr(
                manager, "_existing_namespaces", lambda: {"cg-" + FIXED_INSTANCE}
            )
            with pytest.raises(FixtureLifecycleError, match="FIXTURE_IDENTITY_MISMATCH"):
                prepare(manager, selection, {"alpha": spec}, ambient)
        assert server.state.records == []
        assert read_operation(state) is None


class TamperingProvider(ExternalFixtureProvider):
    def __init__(self, action: str):
        super().__init__()
        self.action = action

    def await_ready(self, handle, context):
        connection = super().await_ready(handle, context)
        environment = dict(connection.environment)
        name = next(iter(environment))
        if self.action == "alter":
            environment[name] = environment[name] + "-other"
        elif self.action == "extra":
            environment["UNDECLARED_SECRET"] = "extra"
        elif self.action == "remove":
            del environment[name]
        elif self.action == "empty":
            environment[name] = ""
        return FixtureConnection(MappingProxyType(environment))


@pytest.mark.parametrize("action", ["alter", "extra", "remove", "empty"])
def test_e2_provider_export_mismatch_is_refused_before_ready(tmp_path, action):
    selection = make_selection(tmp_path)
    state = tmp_path / "state"
    spec = external_spec("alpha")
    with ProtocolServer(ProtocolState(access_key=ACCESS, secret_key=SECRET, region=REGION)) as server:
        ambient = ambient_for(server)
        with engine.single_runner(state):
            with pytest.raises(FixturePreparationError, match="FIXTURE_EXPORT_MISMATCH"):
                prepare(
                    manager_for(state, TamperingProvider(action)),
                    selection,
                    {"alpha": spec},
                    ambient,
                )
        operation = read_operation(state)
        assert operation["phase"] == FixturePhase.CLEANED.value
        assert operation["error"]["code"] == "FIXTURE_EXPORT_MISMATCH"
        assert {record["method"] for record in server.state.records} == {"GET", "HEAD"}


def test_e5_e6_borrowed_identity_and_no_administration(tmp_path):
    provider = ExternalFixtureProvider()
    spec = external_spec("alpha")
    provider.validate(spec)
    resolved = FixtureResolvedInputs(
        MappingProxyType({
            "type": "s3",
            "health_path": "/health",
            "endpoint": "http://127.0.0.1:1",
            "region": REGION,
            "access_key": ACCESS,
            "secret_key": SECRET,
        }),
        MappingProxyType({
            name: "cg-" + FIXED_INSTANCE if value == "${namespace}" else "value"
            for name, value in spec.exports.items()
        }),
    )
    context = FixtureContext(
        instance_id=FIXED_INSTANCE,
        ownership=FixtureOwnership.EXTERNAL,
        trusted_root=tmp_path,
        private_directory=tmp_path / "private",
        timeout_seconds=5,
        namespace="cg-" + FIXED_INSTANCE,
        resolved_inputs=resolved,
    )
    handle = provider.provision(spec, context)
    assert handle.ownership is FixtureOwnership.EXTERNAL
    assert handle.resource_ids == ()
    assert FixtureStatus(provider.inspect(spec, context)) is FixtureStatus.UNKNOWN
    with pytest.raises(FixtureLifecycleError, match="FIXTURE_OWNERSHIP_INVALID"):
        provider.destroy(spec, context)
    assert "resolved" not in repr(context)
    assert SECRET not in repr(resolved)
    assert SECRET not in str(resolved)


def test_f1a_manager_keeps_one_original_deadline_for_all_probes(tmp_path, monkeypatch):
    selection = make_selection(tmp_path)
    state = tmp_path / "state"
    spec = external_spec("alpha", startup_timeout_seconds=5)
    clock = ManualClock()
    calls: list[tuple[str, float, float]] = []

    def fake_health(endpoint, path, *, deadline, clock):
        calls.append(("health", deadline, clock()))
        clock.value = 1005.25

    def fake_list(*args, deadline, clock, **kwargs):
        if clock() >= deadline:
            raise fixture_external.FixtureProbeError("FIXTURE_TIMEOUT")
        calls.append(("list", deadline, clock()))

    def fake_head(*args, deadline, clock, **kwargs):
        if clock() >= deadline:
            raise fixture_external.FixtureProbeError("FIXTURE_TIMEOUT")
        calls.append(("head", deadline, clock()))

    monkeypatch.setattr(fixture_external, "probe_health", fake_health)
    monkeypatch.setattr(fixture_external, "probe_s3_list", fake_list)
    monkeypatch.setattr(fixture_external, "probe_s3_head_absent", fake_head)
    provider = FractionalProvisionProvider(clock)
    with ProtocolServer(ProtocolState(access_key=ACCESS, secret_key=SECRET, region=REGION)) as server:
        ambient = ambient_for(server)
        with engine.single_runner(state):
            with pytest.raises(FixturePreparationError, match="FIXTURE_TIMEOUT"):
                prepare(
                    manager_for(state, provider, clock=clock),
                    selection,
                    {"alpha": spec},
                    ambient,
                )
        assert server.state.records == []
    assert [name for name, _deadline, _now in calls] == ["health"]
    assert calls[0][1] == pytest.approx(1005.0)
    assert calls[0][2] < 1005.0
    operation = read_operation(state)
    assert operation["phase"] == FixturePhase.CLEANED.value
    assert operation["error"]["code"] == "FIXTURE_TIMEOUT"
    instance = FixtureStore(state).read_instance(operation["instance_ids"][0])
    assert instance["phase"] != FixturePhase.READY.value
    assert "startup_deadline" not in json.dumps(operation, sort_keys=True)
    assert "startup_deadline" not in json.dumps(instance, sort_keys=True)


def test_f1c_exact_expiry_during_export_validation_never_becomes_ready(
    tmp_path, monkeypatch
):
    selection = make_selection(tmp_path)
    state = tmp_path / "state"
    spec = external_spec("alpha", startup_timeout_seconds=5)
    clock = ManualClock()
    calls: list[str] = []
    monkeypatch.setattr(
        fixture_external, "probe_health", lambda *args, **kwargs: calls.append("health")
    )
    monkeypatch.setattr(
        fixture_external, "probe_s3_list", lambda *args, **kwargs: calls.append("list")
    )
    monkeypatch.setattr(
        fixture_external,
        "probe_s3_head_absent",
        lambda *args, **kwargs: calls.append("head"),
    )

    class ExportExpiryManager(FixtureManager):
        def _check_exports(self, connection, spec, resolved_inputs=None):
            checked = super()._check_exports(connection, spec, resolved_inputs)
            self.clock.value = 1005.0
            return checked

    provider = ExternalFixtureProvider(clock=clock)
    manager = ExportExpiryManager(
        state_dir=state,
        registry=FixtureRegistry({"external": provider}, v2_only=("external",)),
        clock=clock,
    )
    with ProtocolServer(ProtocolState(access_key=ACCESS, secret_key=SECRET, region=REGION)) as server:
        ambient = ambient_for(server)
        with engine.single_runner(state):
            with pytest.raises(FixturePreparationError, match="FIXTURE_TIMEOUT"):
                prepare(manager, selection, {"alpha": spec}, ambient)
        assert server.state.records == []
    assert calls == ["health", "list", "head"]
    operation = read_operation(state)
    assert operation["phase"] == FixturePhase.CLEANED.value
    assert operation["error"]["code"] == "FIXTURE_TIMEOUT"
    instance = FixtureStore(state).read_instance(operation["instance_ids"][0])
    assert instance["phase"] != FixturePhase.READY.value


def test_f1_encoded_dtd_signed_list_refuses_before_head_or_session(tmp_path):
    selection = make_selection(tmp_path)
    state = tmp_path / "state"
    spec = external_spec("alpha")
    with ProtocolServer(
        ProtocolState(
            access_key=ACCESS, secret_key=SECRET, region=REGION,
            list_body=encoded_dtd_list_body(),
        )
    ) as server:
        ambient = ambient_for(server)
        with engine.single_runner(state):
            with pytest.raises(
                FixturePreparationError, match="FIXTURE_READINESS_FAILED"
            ):
                prepare(manager_for(state), selection, {"alpha": spec}, ambient)
        assert server.paths() == ["/health", "/"]
        assert {record["method"] for record in server.state.records} == {"GET"}
        list_record = server.state.records[-1]
        assert list_record["path"] == "/"
        assert list_record["signed"] is True
        assert list_record["signature_valid"] is True
        assert list_record["access_key"] == ACCESS
        operation = read_operation(state)
        assert operation["phase"] == FixturePhase.CLEANED.value
        assert operation["error"]["code"] == "FIXTURE_READINESS_FAILED"
        instance = FixtureStore(state).read_instance(operation["instance_ids"][0])
        assert instance["phase"] == FixturePhase.CLEANED.value
        assert instance["cleanup"] == {
            "kind": "EXTERNAL", "destroyed": False,
            "disposition": "BORROWED_RELEASED",
        }
        rendered = json.dumps([operation, instance], sort_keys=True)
        assert SECRET not in rendered
        assert "startup_deadline" not in rendered
        before_reads = dict(ambient.reads)
        before_records = list(server.state.records)
        with engine.single_runner(state):
            results = FixtureRecovery(
                store=FixtureStore(state),
                registry=FixtureRegistry(
                    {"external": ExternalFixtureProvider()}, v2_only=("external",)
                ),
                clock=fixture_lifecycle.time.monotonic,
            ).reconcile(operation_id="D03-B-001-CODE")
        assert results and results[0].cleaned
        assert ambient.reads == before_reads
        assert server.state.records == before_records
        assert read_operation(state)["phase"] == FixturePhase.CLEANED.value


def test_f1_dtd_free_signed_list_reaches_headbucket_and_returns_session(tmp_path):
    selection = make_selection(tmp_path)
    state = tmp_path / "state"
    spec = external_spec("alpha")
    with ProtocolServer(
        ProtocolState(access_key=ACCESS, secret_key=SECRET, region=REGION)
    ) as server:
        ambient = ambient_for(server)
        with engine.single_runner(state):
            session = prepare(
                manager_for(state), selection, {"alpha": spec}, ambient
            )
            namespace = session.connections[0].environment["ALPHA_BUCKET"]
            assert len(session.connections) == 1
        assert server.paths() == ["/health", "/", "/" + namespace]
        assert server.state.records[1]["signed"] is True
        assert server.state.records[1]["signature_valid"] is True
        assert server.state.records[2]["signed"] is True
        assert server.state.records[2]["signature_valid"] is True
        assert {record["method"] for record in server.state.records} == {"GET", "HEAD"}
        assert read_operation(state)["phase"] == FixturePhase.READY.value


def test_f2_exact_expiry_after_ready_instance_write_never_returns_session(tmp_path):
    selection = make_selection(tmp_path)
    state = tmp_path / "state"
    spec = external_spec("alpha", startup_timeout_seconds=5)
    clock = ManualClock()
    with ProtocolServer(
        ProtocolState(access_key=ACCESS, secret_key=SECRET, region=REGION)
    ) as server:
        ambient = ambient_for(server)
        with engine.single_runner(state):
            manager = manager_for(
                state, ExternalFixtureProvider(clock=clock), clock=clock
            )
            observed = advance_after_ready_instance_write(
                manager.store, clock, 1005.0
            )
            with pytest.raises(FixturePreparationError, match="FIXTURE_TIMEOUT"):
                prepare(manager, selection, {"alpha": spec}, ambient)
        assert len(observed) == 1
        assert observed[0][0] < 1005.0
        assert observed[0][1] == FixturePhase.READY.value
        operation = read_operation(state)
        assert operation["phase"] == FixturePhase.CLEANED.value
        assert operation["error"]["code"] == "FIXTURE_TIMEOUT"
        instance = FixtureStore(state).read_instance(operation["instance_ids"][0])
        assert instance["phase"] != FixturePhase.READY.value
        assert instance["phase"] == FixturePhase.CLEANED.value
        assert instance["cleanup"] == {
            "kind": "EXTERNAL", "destroyed": False,
            "disposition": "BORROWED_RELEASED",
        }
        namespace = instance["namespace"]
        assert server.paths() == ["/health", "/", "/" + namespace]
        assert {record["method"] for record in server.state.records} == {"GET", "HEAD"}
        assert server.state.records[1]["signature_valid"] is True
        rendered = json.dumps([operation, instance], sort_keys=True)
        assert SECRET not in rendered
        assert "startup_deadline" not in rendered


def test_f2_masking_post_ready_guard_would_return_a_session(tmp_path, monkeypatch):
    selection = make_selection(tmp_path)
    state = tmp_path / "state"
    spec = external_spec("alpha", startup_timeout_seconds=5)
    clock = ManualClock()
    with ProtocolServer(
        ProtocolState(access_key=ACCESS, secret_key=SECRET, region=REGION)
    ) as server:
        ambient = ambient_for(server)
        with engine.single_runner(state):
            manager = manager_for(
                state, ExternalFixtureProvider(clock=clock), clock=clock
            )
            observed = advance_after_ready_instance_write(
                manager.store, clock, 1005.0
            )
            original_check = manager._check_deadline
            masked: list[float] = []

            def skip_first_post_ready_check(deadline):
                if observed and not masked:
                    masked.append(deadline)
                    return
                original_check(deadline)

            monkeypatch.setattr(
                manager, "_check_deadline", skip_first_post_ready_check
            )
            session = prepare(manager, selection, {"alpha": spec}, ambient)
        assert masked == [1005.0]
        assert len(session.connections) == 1
        assert read_operation(state)["phase"] == FixturePhase.READY.value
        assert server.paths()[:2] == ["/health", "/"]


def test_f2_crash_after_ready_instance_write_reconciles_without_replay(tmp_path):
    selection = make_selection(tmp_path)
    state = tmp_path / "state"
    spec = external_spec("alpha", startup_timeout_seconds=5)
    clock = ManualClock()
    with ProtocolServer(
        ProtocolState(access_key=ACCESS, secret_key=SECRET, region=REGION)
    ) as server:
        ambient = ambient_for(server)
        with engine.single_runner(state):
            manager = manager_for(
                state, ExternalFixtureProvider(clock=clock), clock=clock
            )
            crashed = crash_after_ready_instance_write(manager.store)
            with pytest.raises(SimulatedCrash):
                prepare(manager, selection, {"alpha": spec}, ambient)
        assert crashed == [FixturePhase.READY.value]
        operation = read_operation(state)
        instance = FixtureStore(state).read_instance(operation["instance_ids"][0])
        assert instance["phase"] == FixturePhase.READY.value
        namespace = instance["namespace"]
        assert server.paths() == ["/health", "/", "/" + namespace]
        before_reads = dict(ambient.reads)
        before_records = list(server.state.records)
        with engine.single_runner(state):
            results = FixtureRecovery(
                store=FixtureStore(state),
                registry=FixtureRegistry(
                    {"external": ExternalFixtureProvider()}, v2_only=("external",)
                ),
                clock=fixture_lifecycle.time.monotonic,
            ).reconcile(operation_id="D03-B-001-CODE")
        assert results and results[0].cleaned
        assert ambient.reads == before_reads
        assert server.state.records == before_records
        operation = read_operation(state)
        assert operation["phase"] == FixturePhase.CLEANED.value
        instance = FixtureStore(state).read_instance(operation["instance_ids"][0])
        assert instance["phase"] == FixturePhase.CLEANED.value
        assert instance["cleanup"] == {
            "kind": "EXTERNAL", "destroyed": False,
            "disposition": "BORROWED_RELEASED",
        }


def test_e5_probe_only_direct_probe_has_no_exports(tmp_path):
    with ProtocolServer(ProtocolState()) as server:
        provider = ExternalFixtureProvider()
        spec = external_spec("probe", probe_only=True)
        provider.validate(spec)
        context = FixtureContext(
            instance_id=FIXED_INSTANCE,
            ownership=FixtureOwnership.EXTERNAL,
            trusted_root=tmp_path,
            private_directory=tmp_path / "private",
            timeout_seconds=5,
            resolved_inputs=FixtureResolvedInputs(
                MappingProxyType({
                    "type": "http",
                    "health_path": "/health",
                    "endpoint": server.endpoint,
                }),
                MappingProxyType({}),
            ),
        )
        handle = provider.provision(spec, context)
        connection = provider.await_ready(handle, context)
        assert dict(connection.environment) == {}
        assert server.paths() == ["/health"]


def test_r1_crash_before_handle_save_does_not_reprobe_or_read_ambient(tmp_path):
    selection = make_selection(tmp_path)
    state = tmp_path / "state"
    spec = external_spec("alpha")
    with ProtocolServer(ProtocolState(access_key=ACCESS, secret_key=SECRET, region=REGION)) as server:
        ambient = ambient_for(server)
        with engine.single_runner(state):
            manager = manager_for(state)
            crash_writes(manager.store, instance_phase=FixturePhase.PROVISIONING.value)
            with pytest.raises(SimulatedCrash):
                prepare(manager, selection, {"alpha": spec}, ambient)
        assert server.state.records == []
        before = dict(ambient.reads)
        with engine.single_runner(state):
            results = FixtureRecovery(
                store=FixtureStore(state),
                registry=FixtureRegistry(
                    {"external": ExternalFixtureProvider()}, v2_only=("external",)
                ),
                clock=fixture_lifecycle.time.monotonic,
            ).reconcile(operation_id="D03-B-001-CODE")
        assert results and results[0].cleaned
        assert ambient.reads == before
        assert server.state.records == []
        assert read_operation(state)["phase"] == FixturePhase.CLEANED.value


def test_r2_interruption_during_probe_is_not_replayed(tmp_path, monkeypatch):
    selection = make_selection(tmp_path)
    state = tmp_path / "state"
    spec = external_spec("alpha")
    real_list = fixture_external.probe_s3_list

    def interrupted(*args, **kwargs):
        real_list(*args, **kwargs)
        raise KeyboardInterrupt()

    monkeypatch.setattr(fixture_external, "probe_s3_list", interrupted)
    with ProtocolServer(ProtocolState(access_key=ACCESS, secret_key=SECRET, region=REGION)) as server:
        ambient = ambient_for(server)
        with engine.single_runner(state):
            with pytest.raises(KeyboardInterrupt):
                prepare(manager_for(state), selection, {"alpha": spec}, ambient)
        assert server.paths() == ["/health", "/"]
        before = dict(ambient.reads)
        requests_before = list(server.state.records)
        with engine.single_runner(state):
            FixtureRecovery(
                store=FixtureStore(state),
                registry=FixtureRegistry(
                    {"external": ExternalFixtureProvider()}, v2_only=("external",)
                ),
                clock=fixture_lifecycle.time.monotonic,
            ).reconcile(operation_id="D03-B-001-CODE")
        assert ambient.reads == before
        assert server.state.records == requests_before
        assert read_operation(state)["phase"] == FixturePhase.CLEANED.value


def test_r3_ready_recovery_does_not_reprobe_or_readmit(tmp_path):
    selection = make_selection(tmp_path)
    state = tmp_path / "state"
    spec = external_spec("alpha")
    with ProtocolServer(ProtocolState(access_key=ACCESS, secret_key=SECRET, region=REGION)) as server:
        ambient = ambient_for(server)
        with engine.single_runner(state):
            session = prepare(manager_for(state), selection, {"alpha": spec}, ambient)
        before = dict(ambient.reads)
        requests_before = list(server.state.records)
        with engine.single_runner(state):
            results = FixtureRecovery(
                store=FixtureStore(state),
                registry=FixtureRegistry(
                    {"external": ExternalFixtureProvider()}, v2_only=("external",)
                ),
                clock=fixture_lifecycle.time.monotonic,
            ).reconcile(operation_id="D03-B-001-CODE")
            assert results[0].cleaned
            with pytest.raises(FixtureLifecycleError, match="FIXTURE_SESSION_STALE"):
                session.run_workload(
                    qualify=lambda connections: None,
                    admit=lambda: None,
                    launch=lambda: valid_identity(),
                    quiesce=lambda identity, timeout: None,
                    observe=lambda identity: "EXITED",
                )
        assert ambient.reads == before
        assert server.state.records == requests_before
        assert read_operation(state)["phase"] == FixturePhase.CLEANED.value


def test_r4_launch_interruption_is_retained_without_replay(tmp_path):
    selection = make_selection(tmp_path)
    state = tmp_path / "state"
    spec = external_spec("alpha")
    with ProtocolServer(ProtocolState(access_key=ACCESS, secret_key=SECRET, region=REGION)) as server:
        ambient = ambient_for(server)
        with engine.single_runner(state):
            session = prepare(manager_for(state), selection, {"alpha": spec}, ambient)
            with pytest.raises(KeyboardInterrupt):
                session.run_workload(
                    qualify=lambda connections: None,
                    admit=lambda: None,
                    launch=lambda: (_ for _ in ()).throw(KeyboardInterrupt()),
                    quiesce=lambda identity, timeout: None,
                    observe=lambda identity: "EXITED",
                )
        before = dict(ambient.reads)
        requests_before = list(server.state.records)
        with engine.single_runner(state):
            results = FixtureRecovery(
                store=FixtureStore(state),
                registry=FixtureRegistry(
                    {"external": ExternalFixtureProvider()}, v2_only=("external",)
                ),
                clock=fixture_lifecycle.time.monotonic,
            ).reconcile(operation_id="D03-B-001-CODE")
        operation = read_operation(state)
        assert ambient.reads == before
        assert server.state.records == requests_before
        assert results
        assert operation["workload"] == {"launched": False, "process": None}
        assert operation["phase"] in {
            FixturePhase.CLEANED.value,
            FixturePhase.UNCERTAIN.value,
            FixturePhase.CLEANUP_PENDING.value,
        }


def test_r4_no_credential_reaches_journal_views_or_errors(tmp_path):
    selection = make_selection(tmp_path)
    state = tmp_path / "state"
    spec = external_spec("alpha")
    with ProtocolServer(ProtocolState(access_key=ACCESS, secret_key=SECRET, region=REGION)) as server:
        ambient = ambient_for(server)
        with engine.single_runner(state):
            session = prepare(manager_for(state), selection, {"alpha": spec}, ambient)
            rendered = json.dumps(session.redacted(), sort_keys=True)
            assert SECRET not in rendered
            assert SECRET not in repr(session.connections)
            assert SECRET not in repr(session.connections[0])
            session.run_workload(
                qualify=lambda connections: None,
                admit=lambda: None,
                launch=valid_identity,
                quiesce=lambda identity, timeout: None,
                observe=lambda identity: "EXITED",
            )
        for path in files_under(state / "fixtures"):
            assert SECRET.encode() not in path.read_bytes()

    with ProtocolServer(ProtocolState(access_key=ACCESS, secret_key=SECRET, region=REGION)) as server:
        ambient = ambient_for(server)
        ambient["SHARED_SECRET_KEY"] = "wrong-" + SECRET
        with engine.single_runner(state):
            with pytest.raises(FixturePreparationError) as captured:
                prepare(
                    manager_for(state), selection, {"alpha": spec}, ambient,
                    operation_id="D03-B-002-CODE",
                )
        assert SECRET not in str(captured.value)
        assert SECRET not in repr(captured.value)
        for path in files_under(state / "fixtures"):
            assert SECRET.encode() not in path.read_bytes()


from dataclasses import replace  # noqa: E402

from codegrinder.fixture_spec import ExternalIsolation  # noqa: E402


def base_context(tmp_path, *, namespace: str | None = None, view=None) -> FixtureContext:
    return FixtureContext(
        instance_id=FIXED_INSTANCE,
        ownership=FixtureOwnership.EXTERNAL,
        trusted_root=tmp_path,
        private_directory=tmp_path / "private",
        timeout_seconds=5,
        namespace=namespace,
        resolved_inputs=view,
    )


def base_view(spec: FixtureSpec, namespace: str | None = None) -> FixtureResolvedInputs:
    return FixtureResolvedInputs(
        MappingProxyType({
            "type": "s3",
            "health_path": "/health",
            "endpoint": "http://127.0.0.1:1",
            "region": REGION,
            "access_key": ACCESS,
            "secret_key": SECRET,
        }),
        MappingProxyType({
            name: namespace if value == "${namespace}" else "value"
            for name, value in spec.exports.items()
        }),
    )


def test_external_validate_rejects_unsupported_policies():
    spec = external_spec("alpha")
    cases = [
        (object(), "FIXTURE_SPEC_INVALID"),
        (replace(spec, provider="podman-compose"), "FIXTURE_SPEC_INVALID"),
        (replace(spec, isolation=None), "FIXTURE_CONFIG_INVALID"),
        (replace(spec, isolation=ExternalIsolation("other")), "FIXTURE_CONFIG_INVALID"),
        (
            replace(
                spec,
                isolation=ExternalIsolation("s3-bucket", "ALPHA_BUCKET"),
                readiness=MappingProxyType(dict(spec.readiness, type="http")),
            ),
            "FIXTURE_CONFIG_INVALID",
        ),
        (
            replace(
                spec,
                isolation=ExternalIsolation("probe-only"),
                exports=spec.exports,
            ),
            "FIXTURE_CONFIG_INVALID",
        ),
    ]
    provider = ExternalFixtureProvider()
    for candidate, code in cases:
        with pytest.raises(FixtureLifecycleError, match=code):
            provider.validate(candidate)


def test_external_provision_rejects_identity_and_view_mismatches(tmp_path):
    provider = ExternalFixtureProvider()
    spec = external_spec("alpha")
    namespace = "cg-" + FIXED_INSTANCE
    valid_view = base_view(spec, namespace)
    bad_view_type = base_view(spec, "cg-" + "c" * 32)
    cases = [
        (
            spec,
            replace(base_context(tmp_path, namespace=namespace, view=valid_view),
                    ownership=FixtureOwnership.ATTEMPT),
            "FIXTURE_OWNERSHIP_INVALID",
        ),
        (
            replace(spec, isolation=None),
            base_context(tmp_path, namespace=namespace, view=valid_view),
            "FIXTURE_CONFIG_INVALID",
        ),
        (
            spec,
            base_context(tmp_path, namespace=None, view=valid_view),
            "FIXTURE_IDENTITY_MISMATCH",
        ),
        (
            spec,
            replace(base_context(tmp_path, namespace=namespace, view=valid_view),
                    instance_id=""),
            "FIXTURE_IDENTITY_MISMATCH",
        ),
        (
            spec,
            replace(base_context(tmp_path, namespace=namespace, view=valid_view),
                    resolved_inputs=object()),
            "FIXTURE_CONFIG_INVALID",
        ),
        (
            spec,
            base_context(tmp_path, namespace=namespace, view=bad_view_type),
            "FIXTURE_PROVISION_FAILED",
        ),
        (
            spec,
            base_context(
                tmp_path,
                namespace=namespace,
                view=FixtureResolvedInputs(
                    valid_view.readiness,
                    MappingProxyType(dict(valid_view.exports, EXTRA="value")),
                ),
            ),
            "FIXTURE_EXPORT_MISMATCH",
        ),
        (
            spec,
            base_context(
                tmp_path,
                namespace=namespace,
                view=FixtureResolvedInputs(
                    valid_view.readiness,
                    MappingProxyType({
                        name: "" if index == 0 else value
                        for index, (name, value) in enumerate(valid_view.exports.items())
                    }),
                ),
            ),
            "FIXTURE_EXPORT_MISMATCH",
        ),
    ]
    for candidate, context, code in cases:
        with pytest.raises(FixtureLifecycleError, match=code):
            provider.provision(candidate, context)


def test_external_await_ready_rejects_identity_and_transient_inputs(tmp_path, monkeypatch):
    provider = ExternalFixtureProvider()
    spec = external_spec("alpha")
    namespace = "cg-" + FIXED_INSTANCE
    view = base_view(spec, namespace)
    handle = FixtureHandle(
        "alpha", "external", FIXED_INSTANCE, FixtureOwnership.EXTERNAL, ()
    )
    context = base_context(tmp_path, namespace=namespace, view=view)
    cases = [
        (object(), context, "FIXTURE_IDENTITY_MISMATCH"),
        (replace(handle, provider="podman-compose"), context, "FIXTURE_IDENTITY_MISMATCH"),
        (replace(handle, ownership=FixtureOwnership.ATTEMPT), context, "FIXTURE_IDENTITY_MISMATCH"),
        (replace(handle, instance_id="c" * 32), context, "FIXTURE_IDENTITY_MISMATCH"),
        (replace(handle, resource_ids=("owned",)), context, "FIXTURE_IDENTITY_MISMATCH"),
        (
            handle,
            replace(context, ownership=FixtureOwnership.ATTEMPT),
            "FIXTURE_OWNERSHIP_INVALID",
        ),
        (handle, replace(context, resolved_inputs=None), "FIXTURE_CONFIG_INVALID"),
        (
            handle,
            replace(context, resolved_inputs=object()),
            "FIXTURE_CONFIG_INVALID",
        ),
        (
            handle,
            replace(
                context,
                resolved_inputs=FixtureResolvedInputs(
                    view.readiness,
                    MappingProxyType({
                        name: "" if index == 0 else value
                        for index, (name, value) in enumerate(view.exports.items())
                    }),
                ),
            ),
            "FIXTURE_EXPORT_MISMATCH",
        ),
        (
            handle,
            replace(
                context,
                resolved_inputs=FixtureResolvedInputs(
                    MappingProxyType(dict(view.readiness, endpoint="")),
                    view.exports,
                ),
            ),
            "FIXTURE_CONFIG_INVALID",
        ),
        (
            handle,
            replace(
                context,
                resolved_inputs=FixtureResolvedInputs(
                    MappingProxyType(dict(view.readiness, endpoint="bad endpoint")),
                    view.exports,
                ),
            ),
            "FIXTURE_CONFIG_INVALID",
        ),
        (
            handle,
            replace(
                context,
                resolved_inputs=FixtureResolvedInputs(
                    MappingProxyType(dict(view.readiness, type="unknown")),
                    view.exports,
                ),
            ),
            "FIXTURE_CONFIG_INVALID",
        ),
        (
            handle,
            replace(
                context,
                resolved_inputs=FixtureResolvedInputs(
                    MappingProxyType({
                        "type": "s3", "endpoint": "http://127.0.0.1:1",
                        "region": REGION, "access_key": ACCESS,
                    }),
                    view.exports,
                ),
            ),
            "FIXTURE_CONFIG_INVALID",
        ),
    ]
    for candidate, candidate_context, code in cases:
        with pytest.raises(FixtureLifecycleError, match=code):
            provider.await_ready(candidate, candidate_context)

    monkeypatch.setattr(fixture_external, "probe_health", lambda *args, **kwargs: None)
    missing_namespace = FixtureResolvedInputs(
        MappingProxyType(dict(view.readiness, type="http")),
        MappingProxyType({
            name: "other" for name in view.exports
        }),
    )
    with pytest.raises(FixtureLifecycleError, match="FIXTURE_EXPORT_MISMATCH"):
        provider.await_ready(handle, replace(context, resolved_inputs=missing_namespace))


def test_external_await_ready_http_and_s3_without_health_path(tmp_path, monkeypatch):
    provider = ExternalFixtureProvider()
    spec = external_spec("alpha")
    namespace = "cg-" + FIXED_INSTANCE
    handle = FixtureHandle(
        "alpha", "external", FIXED_INSTANCE, FixtureOwnership.EXTERNAL, ()
    )
    calls: list[str] = []
    monkeypatch.setattr(
        fixture_external, "probe_health", lambda *args, **kwargs: calls.append("health")
    )
    monkeypatch.setattr(
        fixture_external, "probe_s3_list", lambda *args, **kwargs: calls.append("list")
    )
    monkeypatch.setattr(
        fixture_external, "probe_s3_head_absent",
        lambda *args, **kwargs: calls.append("head"),
    )
    view = FixtureResolvedInputs(
        MappingProxyType(dict(base_view(spec, namespace).readiness, type="http")),
        base_view(spec, namespace).exports,
    )
    connection = provider.await_ready(
        handle, base_context(tmp_path, namespace=None, view=view)
    )
    assert calls == ["health"]
    assert connection.environment[spec.isolation.namespace_export] == namespace

    calls.clear()
    view = FixtureResolvedInputs(
        MappingProxyType({
            key: value for key, value in base_view(spec, namespace).readiness.items()
            if key != "health_path"
        }),
        base_view(spec, namespace).exports,
    )
    connection = provider.await_ready(
        handle, base_context(tmp_path, namespace=namespace, view=view)
    )
    assert calls == ["list", "head"]
    assert connection.environment[spec.isolation.namespace_export] == namespace


def test_r1_intent_and_namespace_are_journaled_before_probes(tmp_path, monkeypatch):
    selection = make_selection(tmp_path)
    state = tmp_path / "state"
    spec = external_spec("alpha")
    real_list = fixture_external.probe_s3_list
    observed: list[tuple[dict, dict]] = []

    def observed_list(*args, **kwargs):
        operation = read_operation(state)
        record = FixtureStore(state).read_instance(operation["instance_ids"][0])
        observed.append((operation, record))
        real_list(*args, **kwargs)

    monkeypatch.setattr(fixture_external, "probe_s3_list", observed_list)
    with ProtocolServer(ProtocolState(access_key=ACCESS, secret_key=SECRET, region=REGION)) as server:
        ambient = ambient_for(server)
        with engine.single_runner(state):
            prepare(manager_for(state), selection, {"alpha": spec}, ambient)
    assert len(observed) == 1
    operation, record = observed[0]
    assert operation["phase"] == FixturePhase.INTENT.value
    assert record["phase"] in {
        FixturePhase.PROVISIONING.value,
        FixturePhase.PROVISIONED.value,
    }
    assert record["namespace"] == "cg-" + record["instance_id"]
    assert operation["instance_ids"] == [record["instance_id"]]
