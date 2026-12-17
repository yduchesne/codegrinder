"""Focused FIXTURE-02 lifecycle, persistence and recovery tests.

The manager, registry, private journal and recovery code are real. Only the
provider operations and workload-boundary callbacks are deterministic fakes.
"""
from __future__ import annotations

import json
import os
import fcntl
import select
from collections.abc import Mapping
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import types

import pytest

from codegrinder import engine, fixture_lifecycle, runner_lock
from codegrinder.adapters import pi as pi_module
from codegrinder.adapters.codex_coding import CodexPreSpawnError
from codegrinder.adapters.pi import PiAdapter, PiAdapterError, PiPreSpawnError
from codegrinder.atomic_store import _json_bytes, atomic_json
from codegrinder.fixture_lifecycle import (
    SCHEMA,
    FixtureCleanupError,
    FixtureExecutionError,
    FixtureLifecycleError,
    FixtureManager,
    FixturePhase,
    FixturePreparationError,
    FixtureRecordError,
    FixtureRecovery,
    FixtureRegistry,
    FixtureStore,
    _spec_snapshot,
    _validate_instance,
    _validate_operation,
)
from codegrinder.fixture_provider import (
    FixtureConnection,
    FixtureContext,
    FixtureHandle,
    FixtureOwnership,
    FixtureStatus,
)
from codegrinder.fixture_spec import FixtureSpec, parse_fixture_specs
from codegrinder.interfaces import CodingTask
from codegrinder.recovery import process_status

from fixture_decoder_support import exact_json_decoder_failure

SECRET = "fixture-" + "sentinel-" + "9f3a7c"
BOOT_ID = "12345678-1234-4234-8234-123456789abc"


def valid_identity(pid: int = 4242, start_ticks: str = "77") -> dict:
    return {"pid": pid, "boot_id": BOOT_ID, "start_ticks": start_ticks}


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class SimulatedCrash(BaseException):
    """A process-death stand-in that must never be classified as provider failure."""


class FakeProvider:
    """Deterministic provider whose call ledger is the test oracle."""

    def __init__(self, ledger: list, name: str):
        self.ledger = ledger
        self.name = name
        self.statuses: dict[str, FixtureStatus] = {}
        self.status_override: dict[str, FixtureStatus] = {}
        self.exports: dict[str, tuple[str, ...]] = {}
        self.validate_error: BaseException | None = None
        self.provision_error: BaseException | None = None
        self.ready_error: BaseException | None = None
        self.inspect_error: BaseException | None = None
        self.destroy_error: BaseException | None = None
        self.connection_value = "fixture-value"
        self.connection_override: dict[str, str] | None = None
        self.clock: Clock | None = None
        self.advance_seconds = 0.0
        self.on_provision = None
        self.handle_override = None
        self.connection_factory = None

    def _raise(self, error: BaseException | None) -> None:
        if error is not None:
            raise error

    def _advance(self) -> None:
        if self.clock is not None:
            self.clock.advance(self.advance_seconds)

    def _log(self, *entry) -> None:
        self.ledger.append((self.name,) + entry)

    def calls(self, kind: str) -> list[tuple]:
        return [entry[1:] for entry in self.ledger if entry[0] == self.name and entry[1] == kind]

    def validate(self, spec):
        self._log("validate", spec.fixture_id)
        self._raise(self.validate_error)

    def provision(self, spec, context: FixtureContext) -> FixtureHandle:
        self._log("provision", spec.fixture_id, context.instance_id, spec.settings)
        self._advance()
        self._raise(self.provision_error)
        self.exports[context.instance_id] = tuple(spec.exports)
        self.statuses[context.instance_id] = FixtureStatus.PROVISIONING
        if self.on_provision is not None:
            self.on_provision(context.instance_id)
        if self.handle_override is not None:
            return self.handle_override
        return FixtureHandle(
            spec.fixture_id,
            spec.provider,
            context.instance_id,
            context.ownership,
            ("resource-" + context.instance_id,),
        )

    def await_ready(self, handle, context):
        self._log("await_ready", handle.fixture_id, context.timeout_seconds)
        self._advance()
        self._raise(self.ready_error)
        self.statuses[context.instance_id] = FixtureStatus.READY
        environment = {name: self.connection_value for name in self.exports[context.instance_id]}
        if self.connection_override is not None:
            environment = dict(self.connection_override)
        if self.connection_factory is not None:
            return self.connection_factory(handle, context)
        return FixtureConnection(environment)

    def inspect(self, spec, context):
        self._log("inspect", spec.fixture_id, context.instance_id, spec.settings)
        self._raise(self.inspect_error)
        return self.status_override.get(
            context.instance_id, self.statuses.get(context.instance_id, FixtureStatus.ABSENT)
        )

    def destroy(self, spec, context):
        self._log("destroy", spec.fixture_id, context.instance_id)
        self._raise(self.destroy_error)
        self.statuses[context.instance_id] = FixtureStatus.ABSENT


def external_spec(fixture_id: str = "alpha", env: str = "ALPHA_URL", exports: dict | None = None):
    definition = {
        "provider": "external",
        "settings": {"environment": [env]},
        "readiness": {"type": "http", "endpoint": "${env." + env + "}"},
    }
    if exports is not None:
        definition["exports"] = exports
    return parse_fixture_specs({fixture_id: definition})[fixture_id]


def owned_spec(fixture_id: str = "container", compose_file: str = "tests/old-compose.yaml",
               export: str = "SERVICE_URL", timeout: int = 60):
    definition = {
        "provider": "podman-compose",
        "startup_timeout_seconds": timeout,
        "settings": {
            "compose_file": compose_file,
            "service": "service",
            "ports": {"PORT": 9000},
        },
        "readiness": {"type": "http", "endpoint": "${endpoint.PORT}"},
        "exports": {export: "${endpoint.PORT}"},
    }
    return parse_fixture_specs({fixture_id: definition})[fixture_id]


@pytest.fixture
def env(tmp_path):
    trusted = tmp_path / "trusted"
    trusted.mkdir()
    state = tmp_path / "state"
    ledger: list = []
    clock = Clock()
    compose = FakeProvider(ledger, "podman-compose")
    external = FakeProvider(ledger, "external")
    compose.clock = clock
    external.clock = clock
    registry = FixtureRegistry({"podman-compose": compose, "external": external})
    return types.SimpleNamespace(
        tmp_path=tmp_path, trusted=trusted, state=state, ledger=ledger, clock=clock,
        compose=compose, external=external, registry=registry,
    )


def manager_for(env) -> FixtureManager:
    return FixtureManager(state_dir=env.state, registry=env.registry, clock=env.clock)


def recovery_for(env, *, observe=None) -> FixtureRecovery:
    kwargs = {"store": FixtureStore(env.state), "registry": env.registry, "clock": env.clock}
    if observe is not None:
        kwargs["observe"] = observe
    return FixtureRecovery(**kwargs)


def prepare(manager, env, *, operation_id="D04-F-001-CODE", fixture_ids=None,
            specs=None, pr_id="D04-F", stage="CODE", revision="candidate-revision"):
    specs = {"alpha": external_spec()} if specs is None else specs
    return manager.prepare(
        operation_id=operation_id,
        pr_id=pr_id,
        stage=stage,
        fixture_ids=list(specs) if fixture_ids is None else list(fixture_ids),
        specs=specs,
        trusted_root=env.trusted,
        source_revision=revision,
    )


def read_operation(env, operation_id):
    return FixtureStore(env.state).read_operation(operation_id)


def read_instances(env, operation_id):
    store = FixtureStore(env.state)
    operation = store.read_operation(operation_id)
    assert operation is not None
    return [store.read_instance(instance_id) for instance_id in operation["instance_ids"]]


def crash_writes(store: FixtureStore, *, operation_after=None, instance_after=None,
                 operation_phase=None, instance_phase=None,
                 operation_after_phase=None, instance_after_phase=None) -> None:
    counts = {"operation": 0, "instance": 0}
    original_operation = store.write_operation
    original_instance = store.write_instance

    def write_operation(record):
        counts["operation"] += 1
        if operation_after is not None and counts["operation"] > operation_after:
            raise SimulatedCrash()
        if operation_phase is not None and record.get("phase") == operation_phase:
            raise SimulatedCrash()
        original_operation(record)
        if operation_after_phase is not None and record.get("phase") == operation_after_phase:
            raise SimulatedCrash()

    def write_instance(record):
        counts["instance"] += 1
        if instance_after is not None and counts["instance"] > instance_after:
            raise SimulatedCrash()
        if instance_phase is not None and record.get("phase") == instance_phase:
            raise SimulatedCrash()
        original_instance(record)
        if instance_after_phase is not None and record.get("phase") == instance_after_phase:
            raise SimulatedCrash()

    store.write_operation = write_operation
    store.write_instance = write_instance


# ---------------------------------------------------------------------------
# F01: durable intent before any provider effect
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("requirements", [("alpha",), ("alpha", "beta")])
def test_f01_every_intent_is_durable_before_any_provider_effect(env, requirements):
    specs = {"alpha": external_spec("alpha", "ALPHA_URL"), "beta": external_spec("beta", "BETA_URL")}
    with engine.single_runner(env.state):
        manager = manager_for(env)
        crash_writes(manager.store, instance_after=len(requirements))
        with pytest.raises(SimulatedCrash):
            prepare(manager, env, fixture_ids=requirements, specs=specs)
        assert env.ledger == []
        operation = read_operation(env, "D04-F-001-CODE")
        assert operation["phase"] == FixturePhase.INTENT.value
        instance_ids = operation["instance_ids"]
        assert len(instance_ids) == len(requirements)
        assert len(set(instance_ids)) == len(instance_ids)
        assert all(len(instance_id) == 32 for instance_id in instance_ids)
        records = read_instances(env, "D04-F-001-CODE")
        assert [record["fixture_id"] for record in records] == list(requirements)
        assert [record["sequence"] for record in records] == list(range(len(requirements)))
        assert all(record["phase"] == FixturePhase.INTENT.value for record in records)
        assert all(record["handle"] is None for record in records)
        # Recovery closes intents that provably preceded any provider effect.
        outcome = recovery_for(env).reconcile(operation_id="D04-F-001-CODE")
        assert outcome[0].cleaned
        assert env.ledger == []  # borrowed fixtures are released, never inspected or destroyed
        cleanup = read_instances(env, "D04-F-001-CODE")
        assert all(record["phase"] == FixturePhase.CLEANED.value for record in cleanup)
        assert all(record["cleanup"]["disposition"] == "BORROWED_RELEASED" for record in cleanup)


@pytest.mark.parametrize("crash", [{"instance_after": value} for value in range(4)] + [
    {"operation_after": 1},
])
def test_f01_crash_between_every_durable_transition(env, crash):
    specs = {"alpha": external_spec()}
    with engine.single_runner(env.state):
        manager = manager_for(env)
        crash_writes(manager.store, **crash)
        with pytest.raises(SimulatedCrash):
            prepare(manager, env, specs=specs)
        del manager.store.write_instance, manager.store.write_operation
    with engine.single_runner(env.state):
        results = recovery_for(env).reconcile()
        for result in results:
            assert not result.cleaned or result.phase == FixturePhase.CLEANED.value
        assert len(env.external.calls("provision")) <= 1
        if results and not results[0].cleaned:
            with pytest.raises(FixturePreparationError, match="FIXTURE_RECOVERY_REQUIRED"):
                prepare(manager_for(env), env, specs=specs, operation_id="D04-F-002-CODE")
            assert len(env.external.calls("provision")) <= 1
        else:
            prepare(manager_for(env), env, specs=specs, operation_id="D04-F-002-CODE")


# ---------------------------------------------------------------------------
# F02: validation precedes every intent and provider call
# ---------------------------------------------------------------------------


def test_f02_empty_requirement_set_is_a_no_op(env):
    with engine.single_runner(env.state):
        session = prepare(manager_for(env), env, fixture_ids=(), specs={})
        assert session.connections == ()
        assert session.redacted() == {"operation_id": None, "fixtures": []}
        assert not (env.state / "fixtures").exists()
        assert env.ledger == []


def test_f02_invalid_requirement_sets_make_zero_provider_calls(env):
    alpha = external_spec("alpha", "ALPHA_URL")
    collision_a = external_spec("alpha", "ALPHA_URL", {"SHARED": "${env.ALPHA_URL}"})
    collision_b = external_spec("beta", "BETA_URL", {"SHARED": "${env.BETA_URL}"})
    owned = owned_spec()
    cases = [
        (("alpha", "alpha"), {"alpha": alpha}, "FIXTURE_CONFIG_INVALID"),
        (("missing",), {"alpha": alpha}, "FIXTURE_CONFIG_INVALID"),
        (("alpha",), {}, "FIXTURE_CONFIG_INVALID"),
        (("container",), {"container": owned}, "FIXTURE_PROVIDER_UNAVAILABLE"),
        (("alpha", "beta"), {"alpha": collision_a, "beta": collision_b}, "FIXTURE_CONFIG_INVALID"),
        (("alpha",), {"alpha": external_spec("different")}, "FIXTURE_CONFIG_INVALID"),
    ]
    registry = FixtureRegistry({"external": env.external})
    with engine.single_runner(env.state):
        for fixture_ids, specs, code in cases:
            manager = FixtureManager(state_dir=env.state, registry=registry, clock=env.clock)
            with pytest.raises(FixtureLifecycleError, match=code):
                prepare(manager, env, fixture_ids=fixture_ids, specs=specs)
            assert env.ledger == []
            store = FixtureStore(env.state)
            assert store.operation_paths() == []
            assert store.instance_paths() == []


def test_f02_requires_the_existing_runner_lock(env):
    with pytest.raises(FixtureLifecycleError, match="FIXTURE_LOCK_REQUIRED"):
        prepare(manager_for(env), env, specs={"alpha": external_spec()})
    assert env.ledger == []


# ---------------------------------------------------------------------------
# F03: readiness, qualification and ownership classification
# ---------------------------------------------------------------------------


def test_f03_ready_owned_and_borrowed_fixtures(env):
    specs = {"container": owned_spec(), "alpha": external_spec()}
    callbacks: list[str] = []
    with engine.single_runner(env.state):
        session = prepare(manager_for(env), env, fixture_ids=("container", "alpha"), specs=specs)
        assert session.connections
        operation = read_operation(env, "D04-F-001-CODE")
        assert operation["phase"] == FixturePhase.READY.value
        records = read_instances(env, "D04-F-001-CODE")
        assert [record["ownership"] for record in records] == ["ATTEMPT", "EXTERNAL"]
        assert all(record["phase"] == FixturePhase.READY.value for record in records)
        outcome = session.run_workload(
            qualify=lambda connections: callbacks.append("qualify"),
            admit=lambda: callbacks.append("admit"),
            launch=lambda: (callbacks.append("launch"), valid_identity())[1],
            quiesce=lambda identity, timeout: callbacks.append("quiesce"),
            observe=lambda identity: "EXITED",
        )
        assert callbacks == ["qualify", "admit", "launch", "quiesce"]
        assert outcome.process == valid_identity()
        assert len(env.compose.calls("destroy")) == 1
        assert env.external.calls("destroy") == []
        cleaned = read_instances(env, "D04-F-001-CODE")
        assert [record["phase"] for record in cleaned] == ["CLEANED", "CLEANED"]
        assert cleaned[1]["cleanup"] == {
            "kind": "EXTERNAL", "destroyed": False, "disposition": "BORROWED_RELEASED",
        }


def test_f03_readiness_failure_consumes_no_admission_or_budget(env):
    env.compose.ready_error = RuntimeError("authenticated readiness failed")
    budget = {"count": 0}
    with engine.single_runner(env.state):
        state_file = env.state / "state.json"
        atomic_json(state_file, {"step_attempt_counts": {"code": budget["count"]}})
        before = state_file.read_bytes()
        with pytest.raises(FixturePreparationError, match="FIXTURE_READINESS_FAILED") as captured:
            prepare(manager_for(env), env, specs={"container": owned_spec()})
        assert captured.value.evidence["pr_id"] == "D04-F"
        assert captured.value.evidence["stage"] == "CODE"
        assert captured.value.evidence["fixture_id"] == "container"
        assert captured.value.evidence["provider"] == "podman-compose"
        assert captured.value.evidence["phase"] == FixturePhase.PROVISIONED.value
        assert budget["count"] == 0
        assert state_file.read_bytes() == before
        operation = read_operation(env, "D04-F-001-CODE")
        assert operation["error"]["code"] == "FIXTURE_READINESS_FAILED"
        assert operation["phase"] == FixturePhase.CLEANED.value
        assert env.compose.calls("destroy")


def test_f03_qualification_failure_prevents_admission_and_cleans_owned_only(env):
    specs = {"container": owned_spec(), "alpha": external_spec()}
    callbacks: list[str] = []
    with engine.single_runner(env.state):
        session = prepare(manager_for(env), env, fixture_ids=("container", "alpha"), specs=specs)
        state_file = env.state / "state.json"
        atomic_json(state_file, {"step_attempt_counts": {"code": 2}})
        budget_before = state_file.read_bytes()

        def fail(_connections):
            raise RuntimeError("workload boundary cannot reach fixture")

        with pytest.raises(FixturePreparationError, match="FIXTURE_QUALIFICATION_FAILED") as captured:
            session.run_workload(
                qualify=fail,
                admit=lambda: callbacks.append("admit"),
                launch=lambda: callbacks.append("launch"),
                quiesce=lambda identity, timeout: None,
                observe=lambda identity: "EXITED",
            )
        assert callbacks == []
        assert state_file.read_bytes() == budget_before
        assert len(env.compose.calls("destroy")) == 1
        assert env.external.calls("destroy") == []
        evidence = captured.value.evidence
        assert evidence["pr_id"] == "D04-F"
        assert evidence["stage"] == "CODE"
        assert evidence["operation_id"] == "D04-F-001-CODE"
        assert evidence["phase"] == FixturePhase.READY.value
        assert evidence["code"] == "FIXTURE_QUALIFICATION_FAILED"
        assert evidence["cleanup_phase"] == FixturePhase.CLEANED.value
        assert len(evidence["cleaned_instance_ids"]) == 2
        assert evidence["retained_instance_ids"] == []
        operation = read_operation(env, "D04-F-001-CODE")
        assert operation["error"]["code"] == "FIXTURE_QUALIFICATION_FAILED"
        assert operation["phase"] == FixturePhase.CLEANED.value


def test_f03_exports_must_match_declared_names(env):
    env.compose.connection_override = {"UNDECLARED": "value"}
    with engine.single_runner(env.state):
        with pytest.raises(FixturePreparationError, match="FIXTURE_EXPORT_MISMATCH"):
            prepare(manager_for(env), env, specs={"container": owned_spec()})
        assert env.compose.calls("destroy")


@pytest.mark.parametrize(("keys", "value"), [
    ([], "valid"),
    (["UNDECLARED"], "valid"),
    (["SERVICE_URL", "SERVICE_URL"], "valid"),
    ([7], "valid"),
    (["SERVICE_URL"], 7),
    (["SERVICE_URL"], ""),
])
def test_export_mapping_rejects_missing_extra_duplicate_and_bad_values(env, keys, value):
    class Exports(Mapping):
        def __iter__(self):
            return iter(keys)

        def __len__(self):
            return len(keys)

        def __getitem__(self, key):
            return value

    env.compose.connection_factory = lambda _handle, _context: FixtureConnection(Exports())
    with engine.single_runner(env.state):
        with pytest.raises(FixturePreparationError, match="FIXTURE_EXPORT_MISMATCH"):
            prepare(manager_for(env), env, specs={"container": owned_spec()})
        assert len(env.compose.calls("destroy")) == 1


@pytest.mark.parametrize("failure", ["iterate", "lookup"])
@pytest.mark.parametrize("inspection", [FixtureStatus.READY, FixtureStatus.UNKNOWN])
def test_export_mapping_failure_has_fixed_evidence_and_owned_cleanup(env, failure, inspection):
    class BrokenExports(Mapping):
        def __iter__(self):
            if failure == "iterate":
                raise RuntimeError(SECRET)
            return iter(("SERVICE_URL",))

        def __len__(self):
            return 1

        def __getitem__(self, key):
            raise RuntimeError(SECRET)

    env.compose.connection_factory = lambda _handle, _context: FixtureConnection(BrokenExports())
    manager = manager_for(env)
    if inspection is FixtureStatus.UNKNOWN:
        env.compose.inspect = lambda spec, context: (
            env.compose._log("inspect", spec.fixture_id, context.instance_id, spec.settings),
            FixtureStatus.UNKNOWN,
        )[1]
    with engine.single_runner(env.state):
        with pytest.raises(FixturePreparationError) as caught:
            prepare(manager, env, specs={"container": owned_spec()})
        assert caught.value.code == "FIXTURE_EXPORT_MISMATCH"
        assert caught.value.evidence["code"] == "FIXTURE_EXPORT_MISMATCH"
        assert SECRET not in str(caught.value)
        assert SECRET not in repr(caught.value.evidence)
        assert env.compose.calls("inspect")
        assert len(env.compose.calls("destroy")) == (1 if inspection is FixtureStatus.READY else 0)
        if inspection is FixtureStatus.READY:
            effect_calls = [entry for entry in env.ledger if entry[1] in ("inspect", "destroy")]
            destroy_index = next(index for index, entry in enumerate(effect_calls) if entry[1] == "destroy")
            assert any(entry[1] == "inspect" and entry[3] == effect_calls[destroy_index][3]
                       for entry in effect_calls[:destroy_index])
        operation = read_operation(env, "D04-F-001-CODE")
        assert operation["error"]["code"] == "FIXTURE_EXPORT_MISMATCH"
        assert SECRET not in repr(operation)
        assert SECRET not in repr(read_instances(env, "D04-F-001-CODE"))
        assert SECRET not in repr(manager.store.redacted_operation("D04-F-001-CODE"))
        if inspection is FixtureStatus.UNKNOWN:
            assert operation["phase"] != FixturePhase.CLEANED.value
            assert (manager.store.private / operation["instance_ids"][0]).exists()
        before = len(env.compose.calls("destroy"))
        recovery_for(env).reconcile(operation_id="D04-F-001-CODE")
        assert len(env.compose.calls("destroy")) == before


def test_export_mapping_interrupt_propagates_with_owned_cleanup(env):
    class InterruptedExports(Mapping):
        def __iter__(self):
            raise KeyboardInterrupt(SECRET)

        def __len__(self):
            return 1

        def __getitem__(self, key):
            raise AssertionError("unreachable")

    env.compose.connection_factory = lambda _handle, _context: FixtureConnection(InterruptedExports())
    with engine.single_runner(env.state):
        with pytest.raises(KeyboardInterrupt):
            prepare(manager_for(env), env, specs={"container": owned_spec()})
        assert env.compose.calls("inspect")
        assert len(env.compose.calls("destroy")) == 1
        assert read_operation(env, "D04-F-001-CODE")["error"]["code"] == "FIXTURE_INTERRUPTED"
        assert SECRET not in repr(read_instances(env, "D04-F-001-CODE"))


def test_export_mapping_scratch_replacement_quarantines_before_ready(env):
    manager = manager_for(env)
    replaced = []

    class ReplacingExports(Mapping):
        def __iter__(self):
            return iter(("SERVICE_URL",))

        def __len__(self):
            return 1

        def __getitem__(self, key):
            path = manager.store.private / read_operation(env, "D04-F-001-CODE")["instance_ids"][0]
            shutil.rmtree(path)
            path.mkdir(mode=0o700)
            (path / "foreign").write_bytes(b"keep")
            replaced.append(path)
            return "valid"

    env.compose.connection_factory = lambda _handle, _context: FixtureConnection(ReplacingExports())
    with engine.single_runner(env.state):
        with pytest.raises(FixturePreparationError) as caught:
            prepare(manager, env, specs={"container": owned_spec()})
        assert caught.value.code == "FIXTURE_RECORD_INVALID"
        assert caught.value.cleanup_phase == FixturePhase.UNCERTAIN.value
        assert read_operation(env, "D04-F-001-CODE")["phase"] == FixturePhase.UNCERTAIN.value
        assert read_instances(env, "D04-F-001-CODE")[0]["phase"] != FixturePhase.READY.value
        assert env.compose.calls("inspect") == []
        assert env.compose.calls("destroy") == []
        assert (replaced[0] / "foreign").read_bytes() == b"keep"


def test_export_snapshot_is_detached_before_qualification(env):
    live = {"SERVICE_URL": SECRET}
    env.compose.connection_factory = lambda _handle, _context: FixtureConnection(live)
    with engine.single_runner(env.state):
        session = prepare(manager_for(env), env, specs={"container": owned_spec()})
        live["SERVICE_URL"] = "changed"
        del live["SERVICE_URL"]
        live["EXTRA"] = "added"
        assert dict(session.connections[0].environment) == {"SERVICE_URL": SECRET}
        with pytest.raises(TypeError):
            session.connections[0].environment["SERVICE_URL"] = "changed"
        seen = []
        outcome = session.run_workload(
            qualify=lambda connections: seen.append(dict(connections[0].environment)),
            admit=lambda: seen.append("admit"),
            launch=lambda: (seen.append("launch"), valid_identity())[1],
            quiesce=lambda _identity, _timeout: None,
            observe=lambda _identity: "EXITED",
        )
        assert outcome.process == valid_identity()
        assert seen == [{"SERVICE_URL": SECRET}, "admit", "launch"]
        assert SECRET not in repr(read_operation(env, "D04-F-001-CODE"))
        assert SECRET not in repr(read_instances(env, "D04-F-001-CODE"))
        assert SECRET not in repr(session.redacted())
        assert len(env.compose.calls("destroy")) == 1


def test_f03_provision_timeout_prevents_readiness(env):
    env.external.advance_seconds = 500.0
    with engine.single_runner(env.state):
        with pytest.raises(FixturePreparationError, match="FIXTURE_TIMEOUT"):
            prepare(manager_for(env), env, specs={"alpha": external_spec()})
        operation = read_operation(env, "D04-F-001-CODE")
        assert operation["error"]["code"] == "FIXTURE_TIMEOUT"
        assert env.external.calls("await_ready") == []


@pytest.mark.parametrize("owned", [True, False], ids=["owned", "borrowed"])
def test_f03_readiness_crosses_pinned_deadline_and_cleans_by_ownership(env, monkeypatch, owned):
    provider = env.compose if owned else env.external
    spec = owned_spec(timeout=60) if owned else external_spec()
    original_ready = provider.await_ready
    readiness_timeouts = []

    def late_ready(handle, context):
        readiness_timeouts.append(context.timeout_seconds)
        connection = original_ready(handle, context)
        env.clock.advance(spec.startup_timeout_seconds + 1)
        return connection

    monkeypatch.setattr(provider, "await_ready", late_ready)
    with engine.single_runner(env.state):
        state_file = env.state / "state.json"
        atomic_json(state_file, {"step_attempt_counts": {"code": 2}})
        before = state_file.read_bytes()
        with pytest.raises(FixturePreparationError) as caught:
            prepare(manager_for(env), env, specs={spec.fixture_id: spec})
        assert caught.value.code == "FIXTURE_TIMEOUT"
        operation = read_operation(env, "D04-F-001-CODE")
        assert operation["error"]["code"] == "FIXTURE_TIMEOUT"
        assert operation["workload"]["launched"] is False
        assert state_file.read_bytes() == before
        record, = read_instances(env, "D04-F-001-CODE")
        assert len(readiness_timeouts) == 1
        assert 0 < readiness_timeouts[0] <= spec.startup_timeout_seconds
        assert len(provider.calls("await_ready")) == 1
        assert provider.calls("validate") and provider.calls("provision")
        if owned:
            assert provider.calls("inspect")
            assert all(call == ("inspect", spec.fixture_id, record["instance_id"], spec.settings)
                       for call in provider.calls("inspect"))
            assert len(provider.calls("destroy")) == 1
            assert provider.calls("destroy")[0][2] == record["instance_id"]
            assert operation["phase"] == FixturePhase.CLEANED.value
            assert record["cleanup"]["destroyed"] is True
        else:
            assert provider.calls("destroy") == []
            assert operation["phase"] == FixturePhase.CLEANED.value
            assert record["cleanup"] == {
                "kind": "EXTERNAL", "destroyed": False, "disposition": "BORROWED_RELEASED",
            }


# ---------------------------------------------------------------------------
# F04: workload boundary, quiescence and cleanup order
# ---------------------------------------------------------------------------


def _owned_two(env):
    specs = {"container": owned_spec("container", export="FIRST_URL"),
             "second": owned_spec("second", export="SECOND_URL")}
    return specs


def test_f04_cleanup_is_reverse_order_after_quiescence(env):
    specs = _owned_two(env)
    sequence: list[str] = []
    identity = valid_identity()
    with engine.single_runner(env.state):
        session = prepare(manager_for(env), env, fixture_ids=("container", "second"), specs=specs)
        outcome = session.run_workload(
            qualify=lambda connections: sequence.append("qualify"),
            admit=lambda: sequence.append("admit"),
            launch=lambda: (sequence.append("launch"), identity)[1],
            quiesce=lambda observed, timeout: (sequence.append("quiesce"), None)[1],
            observe=lambda observed: "EXITED",
        )
        assert outcome.process == identity
        assert sequence == ["qualify", "admit", "launch", "quiesce"]
        destroyed = [call[1] for call in env.compose.calls("destroy")]
        assert destroyed == ["second", "container"]
        operation = read_operation(env, "D04-F-001-CODE")
        assert operation["phase"] == FixturePhase.CLEANED.value
        assert operation["workload"] == {"launched": True, "process": identity}


@pytest.mark.parametrize("failure", [RuntimeError("launch failed"), TimeoutError("timed out")])
def test_f04_launch_failure_retains_uncertain_evidence_without_cleanup(env, failure):
    specs = _owned_two(env)
    sequence: list[str] = []

    def launch():
        sequence.append("launch")
        raise failure

    def quiesce(observed, timeout):
        sequence.append(("quiesce", observed))

    with engine.single_runner(env.state):
        session = prepare(manager_for(env), env, fixture_ids=("container", "second"), specs=specs)
        with pytest.raises(FixtureExecutionError) as captured:
            session.run_workload(
                qualify=lambda connections: sequence.append("qualify"),
                admit=lambda: sequence.append("admit"),
                launch=launch,
                quiesce=quiesce,
                observe=lambda observed: "EXITED",
            )
        assert captured.value.code == "FIXTURE_WORKLOAD_LAUNCH_FAILED"
        assert sequence == ["qualify", "admit", "launch"]
        assert env.compose.calls("destroy") == []
        assert env.compose.calls("inspect") == []
        operation = read_operation(env, "D04-F-001-CODE")
        assert operation["error"]["code"] == "FIXTURE_WORKLOAD_LAUNCH_FAILED"
        assert operation["phase"] == FixturePhase.UNCERTAIN.value
        assert operation["workload"] == {"launched": False, "process": None}


def test_f04_launch_interrupt_retains_uncertain_evidence(env):
    specs = _owned_two(env)
    with engine.single_runner(env.state):
        session = prepare(manager_for(env), env, fixture_ids=("container", "second"), specs=specs)

        def launch():
            raise KeyboardInterrupt()

        with pytest.raises(KeyboardInterrupt):
            session.run_workload(
                qualify=lambda connections: None,
                admit=lambda: None,
                launch=launch,
                quiesce=lambda identity, timeout: None,
                observe=lambda identity: "EXITED",
            )
        assert env.compose.calls("destroy") == []
        operation = read_operation(env, "D04-F-001-CODE")
        assert operation["error"]["code"] == "FIXTURE_INTERRUPTED"
        assert operation["phase"] == FixturePhase.UNCERTAIN.value


@pytest.mark.parametrize("status, code", [
    ("ACTIVE", "FIXTURE_WORKLOAD_ACTIVE"),
    ("UNKNOWN", "FIXTURE_WORKLOAD_UNKNOWN"),
])
def test_f04_surviving_or_unknown_process_forbids_destroy(env, status, code):
    specs = _owned_two(env)
    with engine.single_runner(env.state):
        session = prepare(manager_for(env), env, fixture_ids=("container", "second"), specs=specs)
        with pytest.raises(FixtureExecutionError, match=code):
            session.run_workload(
                qualify=lambda connections: None,
                admit=lambda: None,
                launch=lambda: valid_identity(11),
                quiesce=lambda identity, timeout: None,
                observe=lambda identity: status,
            )
        assert env.compose.calls("destroy") == []
        operation = read_operation(env, "D04-F-001-CODE")
        assert operation["phase"] == FixturePhase.UNCERTAIN.value
        assert operation["error"]["code"] == code


def test_f04_abort_closes_a_prepared_session(env):
    specs = {"alpha": external_spec()}
    with engine.single_runner(env.state):
        session = prepare(manager_for(env), env, specs=specs)
        session.abort()
        assert read_operation(env, "D04-F-001-CODE")["phase"] == FixturePhase.CLEANED.value
        assert env.external.calls("destroy") == []


# ---------------------------------------------------------------------------
# F05: partial provisioning, absent and exact owned instances
# ---------------------------------------------------------------------------


def test_f05_crash_before_handle_persist_cleans_exact_instance(env):
    specs = {"container": owned_spec()}
    with engine.single_runner(env.state):
        manager = manager_for(env)
        crash_writes(manager.store, instance_phase=FixturePhase.PROVISIONED.value)
        with pytest.raises(SimulatedCrash):
            prepare(manager, env, specs=specs)
        del manager.store.write_instance, manager.store.write_operation
        instance = read_instances(env, "D04-F-001-CODE")[0]
        assert instance["phase"] == FixturePhase.PROVISIONING.value
        assert instance["handle"] is None
        assert instance["instance_id"] in env.compose.statuses
    with engine.single_runner(env.state):
        results = recovery_for(env).reconcile(operation_id="D04-F-001-CODE")
        assert results[0].cleaned
        instance = read_instances(env, "D04-F-001-CODE")[0]
        assert instance["instance_id"] == results[0].cleaned_instance_ids[0]
        assert instance["cleanup"] == {"kind": "OWNED", "destroyed": True, "disposition": "DESTROYED"}
        assert len(env.compose.calls("provision")) == 1
        assert env.compose.calls("destroy")[0][2] == instance["instance_id"]


def test_f05_absent_instance_closes_without_destroy(env):
    specs = {"container": owned_spec()}
    with engine.single_runner(env.state):
        manager = manager_for(env)
        crash_writes(manager.store, instance_after=1)
        with pytest.raises(SimulatedCrash):
            prepare(manager, env, specs=specs)
        del manager.store.write_instance, manager.store.write_operation
        results = recovery_for(env).reconcile(operation_id="D04-F-001-CODE")
        assert results[0].cleaned
        assert env.compose.calls("destroy") == []
        assert read_instances(env, "D04-F-001-CODE")[0]["cleanup"]["disposition"] == "ABSENT"


# ---------------------------------------------------------------------------
# F06: pinned original definition versus changed current definition
# ---------------------------------------------------------------------------


def test_f06_recovery_uses_pinned_spec_and_future_operation_uses_new_spec(env):
    old = {"container": owned_spec(compose_file="tests/old-compose.yaml")}
    new = {"container": owned_spec(compose_file="tests/new-compose.yaml")}
    with engine.single_runner(env.state):
        manager = manager_for(env)
        crash_writes(manager.store, instance_after=2)
        with pytest.raises(SimulatedCrash):
            prepare(manager, env, specs=old, operation_id="D04-F-001-CODE")
        del manager.store.write_instance, manager.store.write_operation
        old_record = read_instances(env, "D04-F-001-CODE")[0]
        assert old_record["spec"]["settings"]["compose_file"] == "tests/old-compose.yaml"
    with engine.single_runner(env.state):
        # A new operation automatically reconciles the pinned old one first.
        session = prepare(manager_for(env), env, specs=new, operation_id="D04-F-002-CODE")
        old_operation = read_operation(env, "D04-F-001-CODE")
        new_operation = read_operation(env, "D04-F-002-CODE")
        assert old_operation["phase"] == FixturePhase.CLEANED.value
        assert old_operation["trusted_source"]["revision"] == "candidate-revision"
        assert new_operation["phase"] == FixturePhase.READY.value
        assert new_operation["instance_ids"] != old_operation["instance_ids"]
        provisions = env.compose.calls("provision")
        assert provisions[0][3]["compose_file"] == "tests/old-compose.yaml"
        assert provisions[-1][3]["compose_file"] == "tests/new-compose.yaml"
        assert session.connections


# ---------------------------------------------------------------------------
# F07: fail closed on uncertain ownership, missing evidence and missing provider
# ---------------------------------------------------------------------------


def _crashed_intent(env, specs=None, operation_id="D04-F-001-CODE"):
    with engine.single_runner(env.state):
        manager = manager_for(env)
        crash_writes(manager.store, instance_after=2)
        with pytest.raises(SimulatedCrash):
            prepare(manager, env, specs=specs or {"container": owned_spec()}, operation_id=operation_id)
        del manager.store.write_instance, manager.store.write_operation


def test_f07_unknown_ownership_stops_without_destroy(env):
    _crashed_intent(env)
    instance = read_instances(env, "D04-F-001-CODE")[0]
    env.compose.status_override[instance["instance_id"]] = FixtureStatus.UNKNOWN
    with engine.single_runner(env.state):
        results = recovery_for(env).reconcile(operation_id="D04-F-001-CODE")
        assert not results[0].cleaned
        assert results[0].code == "FIXTURE_CLEANUP_UNCERTAIN"
        assert env.compose.calls("destroy") == []
        operation = read_operation(env, "D04-F-001-CODE")
        assert operation["phase"] == FixturePhase.UNCERTAIN.value
        assert read_instances(env, "D04-F-001-CODE")[0]["phase"] == FixturePhase.UNCERTAIN.value


def test_f07_missing_instance_record_stops_without_effects(env):
    _crashed_intent(env)
    store = FixtureStore(env.state)
    instance = read_instances(env, "D04-F-001-CODE")[0]
    store.instance_path(instance["instance_id"]).unlink()
    operation_path = store.operation_path("D04-F-001-CODE")
    operation_bytes = operation_path.read_bytes()
    calls_before = len(env.ledger)
    with engine.single_runner(env.state):
        results = recovery_for(env).reconcile(operation_id="D04-F-001-CODE")
        assert not results[0].cleaned
        assert results[0].code == "FIXTURE_RECORD_INVALID"
        assert instance["instance_id"] in results[0].retained_instance_ids
        assert len(env.ledger) == calls_before
        assert operation_path.read_bytes() == operation_bytes
        assert read_operation(env, "D04-F-001-CODE")["phase"] == FixturePhase.INTENT.value


def test_f07_malformed_snapshot_stops_without_provider_calls(env):
    _crashed_intent(env)
    store = FixtureStore(env.state)
    instance = read_instances(env, "D04-F-001-CODE")[0]
    instance["spec"] = None
    atomic_json(store.instance_path(instance["instance_id"]), instance)
    with engine.single_runner(env.state):
        results = recovery_for(env).reconcile(operation_id="D04-F-001-CODE")
        assert results[0].code == "FIXTURE_SPEC_INVALID"
        assert env.compose.calls("inspect") == []
        assert env.compose.calls("destroy") == []


def test_f07_missing_registered_provider_stops_without_destroy(env):
    _crashed_intent(env, specs={"container": owned_spec()})
    with engine.single_runner(env.state):
        registry = FixtureRegistry({"external": env.external})
        recovery = FixtureRecovery(store=FixtureStore(env.state), registry=registry, clock=env.clock)
        results = recovery.reconcile(operation_id="D04-F-001-CODE")
        assert results[0].code == "FIXTURE_PROVIDER_UNAVAILABLE"
        assert env.compose.calls("destroy") == []
        assert read_operation(env, "D04-F-001-CODE")["phase"] == FixturePhase.UNCERTAIN.value


def test_f07_missing_trusted_root_stops_without_provider_calls(env):
    _crashed_intent(env)
    env.trusted.rmdir()
    with engine.single_runner(env.state):
        results = recovery_for(env).reconcile(operation_id="D04-F-001-CODE")
        assert results[0].code == "FIXTURE_SOURCE_UNAVAILABLE"
        assert env.compose.calls("inspect") == []
        assert read_instances(env, "D04-F-001-CODE")[0]["phase"] == FixturePhase.UNCERTAIN.value


def test_f07_symlinked_record_is_uncertain(env):
    _crashed_intent(env)
    store = FixtureStore(env.state)
    instance = read_instances(env, "D04-F-001-CODE")[0]
    target = env.tmp_path / "outside.json"
    target.write_text(json.dumps(instance))
    path = store.instance_path(instance["instance_id"])
    path.unlink()
    path.symlink_to(target)
    with engine.single_runner(env.state):
        results = recovery_for(env).reconcile(operation_id="D04-F-001-CODE")
        assert results[0].code == "FIXTURE_RECORD_INVALID"
        assert env.compose.calls("inspect") == []
        assert path.is_symlink()


# ---------------------------------------------------------------------------
# F08: interrupted cleanup survives and retries the same identity
# ---------------------------------------------------------------------------


def test_f08_cleanup_pending_retries_the_original_instance(env):
    _crashed_intent(env, specs={"container": owned_spec()})
    instance = read_instances(env, "D04-F-001-CODE")[0]
    env.compose.destroy_error = RuntimeError("podman cleanup failed")
    with engine.single_runner(env.state):
        results = recovery_for(env).reconcile(operation_id="D04-F-001-CODE")
        assert not results[0].cleaned
        assert read_operation(env, "D04-F-001-CODE")["phase"] == FixturePhase.CLEANUP_PENDING.value
        pending = read_instances(env, "D04-F-001-CODE")[0]
        assert pending["phase"] == FixturePhase.CLEANUP_PENDING.value
        assert pending["error"]["code"] == "FIXTURE_CLEANUP_FAILED"
        assert pending["instance_id"] == instance["instance_id"]
    env.compose.destroy_error = None
    with engine.single_runner(env.state):
        results = recovery_for(env).reconcile(operation_id="D04-F-001-CODE")
        assert results[0].cleaned
        cleaned = read_instances(env, "D04-F-001-CODE")[0]
        assert cleaned["instance_id"] == instance["instance_id"]
        assert cleaned["cleanup"]["disposition"] == "DESTROYED"
        assert [call[2] for call in env.compose.calls("destroy")] == [instance["instance_id"]] * 2


# ---------------------------------------------------------------------------
# F09: preparation failure is distinct from an admitted agent failure
# ---------------------------------------------------------------------------


def test_f09_fixture_preparation_never_writes_agent_budgets(env):
    source = (Path(__file__).resolve().parents[1] / "src" / "codegrinder" / "fixture_lifecycle.py").read_text()
    assert "step_attempt_counts" not in source
    env.external.provision_error = RuntimeError("runtime unavailable")
    with engine.single_runner(env.state):
        state_file = env.state / "state.json"
        atomic_json(state_file, {"prs": {"D04-F": {"step_attempt_counts": {"code": 2}}}})
        before = state_file.read_bytes()
        with pytest.raises(FixturePreparationError, match="FIXTURE_PROVISION_FAILED"):
            prepare(manager_for(env), env, specs={"alpha": external_spec()})
        assert state_file.read_bytes() == before


# ---------------------------------------------------------------------------
# F10: launch recovery never replays and never invents a coding result
# ---------------------------------------------------------------------------


def test_f10_restart_from_launching_probes_and_stops_on_unknown(env):
    specs = {"container": owned_spec()}
    with engine.single_runner(env.state):
        manager = manager_for(env)
        crash_writes(manager.store, operation_phase=FixturePhase.ACTIVE.value)
        session = prepare(manager, env, specs=specs)
        with pytest.raises(SimulatedCrash):
            session.run_workload(
                qualify=lambda connections: None,
                admit=lambda: None,
                launch=lambda: valid_identity(99),
                quiesce=lambda identity, timeout: None,
                observe=lambda identity: "EXITED",
            )
        del manager.store.write_instance, manager.store.write_operation
        operation = read_operation(env, "D04-F-001-CODE")
        assert operation["phase"] == FixturePhase.LAUNCHING.value
        assert operation["workload"]["process"] is None
    with engine.single_runner(env.state):
        results = recovery_for(env, observe=lambda identity: "UNKNOWN").reconcile(
            operation_id="D04-F-001-CODE"
        )
        assert not results[0].cleaned
        assert results[0].code == "FIXTURE_WORKLOAD_UNKNOWN"
        assert env.compose.calls("destroy") == []
        assert len(env.compose.calls("provision")) == 1


@pytest.mark.parametrize("status", ["ACTIVE", "UNKNOWN"])
def test_f10_active_or_unknown_process_blocks_recovery_cleanup(env, status):
    _crashed_intent(env, specs={"container": owned_spec()})
    store = FixtureStore(env.state)
    operation = store.read_operation("D04-F-001-CODE")
    operation["phase"] = FixturePhase.ACTIVE.value
    operation["workload"] = {"launched": True, "process": valid_identity(1234, "7")}
    with engine.single_runner(env.state):
        store.write_operation(operation)
        results = recovery_for(env, observe=lambda identity: status).reconcile(
            operation_id="D04-F-001-CODE"
        )
        assert not results[0].cleaned
        assert env.compose.calls("destroy") == []
        assert len(env.compose.calls("provision")) == 1
    with engine.single_runner(env.state):
        results = recovery_for(env, observe=lambda identity: "EXITED").reconcile(
            operation_id="D04-F-001-CODE"
        )
        assert results[0].cleaned
        assert read_operation(env, "D04-F-001-CODE")["phase"] == FixturePhase.CLEANED.value


# ---------------------------------------------------------------------------
# F11: redaction of transient connection and provider material
# ---------------------------------------------------------------------------


def _state_bytes(state: Path) -> bytes:
    chunks = []
    for path in sorted(state.rglob("*")):
        if path.is_file():
            chunks.append(path.read_bytes())
    return b"\n".join(chunks)


def test_f11_connection_environment_is_never_persisted_or_rendered(env):
    env.external.connection_override = {"ALPHA_URL": SECRET}
    os.environ["FIXTURE_AMBIENT_SENTINEL"] = SECRET
    try:
        with engine.single_runner(env.state):
            session = prepare(manager_for(env), env, specs={"alpha": external_spec()})
            assert session.connections
            redacted = session.redacted()
            assert SECRET not in json.dumps(redacted)
            assert "environment" not in json.dumps(redacted)
            assert SECRET.encode() not in _state_bytes(env.state)
            session.run_workload(
                qualify=lambda connections: None, admit=lambda: None, launch=lambda: valid_identity(),
                quiesce=lambda identity, timeout: None, observe=lambda identity: "EXITED",
            )
        assert SECRET.encode() not in _state_bytes(env.state)
    finally:
        os.environ.pop("FIXTURE_AMBIENT_SENTINEL", None)


def test_f11_provider_exception_text_never_escapes(env):
    env.external.advance_seconds = 0
    env.external.ready_error = RuntimeError("provider failed with " + SECRET)
    with engine.single_runner(env.state):
        with pytest.raises(FixturePreparationError) as captured:
            prepare(manager_for(env), env, specs={"alpha": external_spec()})
        assert SECRET not in str(captured.value)
        assert SECRET not in repr(captured.value)
        assert SECRET not in json.dumps(captured.value.evidence)
        assert SECRET.encode() not in _state_bytes(env.state)


def test_f11_redacted_view_contains_only_safe_identities(env):
    with engine.single_runner(env.state):
        prepare(manager_for(env), env, specs={"alpha": external_spec()})
        view = FixtureStore(env.state).redacted_operation("D04-F-001-CODE")
        assert view["operation_id"] == "D04-F-001-CODE"
        assert view["pr_id"] == "D04-F"
        assert view["stage"] == "CODE"
        assert view["provenance_sha256"]
        assert view["source_revision"] == "candidate-revision"
        assert "trusted_root" not in json.dumps(view)
        assert "private_directory" not in json.dumps(view)
        assert view["fixtures"][0]["instance_id"]


# ---------------------------------------------------------------------------
# F12: existing fail-closed public behavior and module isolation
# ---------------------------------------------------------------------------


def test_f12_public_fixture_execution_remains_refused(tmp_path):
    roadmap = Path(__file__).resolve().parents[1] / "examples" / "roadmap.v2.md"
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    guide = tmp_path / "guide.md"
    guide.write_text("# Guide\n")
    state = tmp_path / "state"
    roadmap_file = tmp_path / "roadmap.md"
    roadmap_file.write_text(roadmap.read_text().replace("### Checks", "### Fixtures\n- alpha\n\n### Checks", 1))
    context = engine.WorkflowContext(repo, roadmap_file, state, guide=guide)
    with pytest.raises(engine.StopWorkflow, match="FIXTURE_EXECUTION_UNAVAILABLE"):
        engine.DefaultOrchestrator(context)
    assert not state.exists()


def test_f12_lifecycle_module_does_not_wire_public_execution():
    source = (Path(__file__).resolve().parents[1] / "src" / "codegrinder" / "fixture_lifecycle.py").read_text()
    for forbidden in ("from .engine", "import engine", "step_attempt_counts",
                      "os.environ", "subprocess."):
        assert forbidden not in source


def test_f12_engine_atomic_json_alias_is_preserved(tmp_path):
    path = tmp_path / "record.json"
    engine.atomic_json(path, {"value": 1})
    assert path.read_text() == json.dumps({"value": 1}, indent=2, sort_keys=True) + "\n"
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o077 == 0


def test_b1_atomic_json_preserves_exact_utf8_bytes(tmp_path):
    value = {"z": "é\n\\", "a": "\u2603"}
    path = tmp_path / "bytes.json"
    engine.atomic_json(path, value)
    assert engine.atomic_json is atomic_json
    assert path.read_bytes() == _json_bytes(value)
    assert path.read_bytes() == (json.dumps(value, indent=2, sort_keys=True) + "\n").encode("utf-8")


@pytest.mark.parametrize("kind", ["operation", "instance"])
def test_b1_fixture_writer_exact_limit_and_rejection_preserve_bytes(env, kind):
    store = FixtureStore(env.state)
    limit = fixture_lifecycle._MAX_RECORD_BYTES
    record = {"schema": SCHEMA, "padding": ""}
    if kind == "operation":
        record["operation_id"] = "D04-F-001-CODE"
        write, read, path = store.write_operation, store.read_operation, store.operation_path
        other = "D04-F-002-CODE"
    else:
        record["instance_id"] = "a" * 32
        write, read, path = store.write_instance, store.read_instance, store.instance_path
        other = "b" * 32
    record["padding"] = "a" * (limit - len(_json_bytes(record)))
    assert len(_json_bytes(record)) == limit
    with engine.single_runner(env.state):
        write(record)
        saved = path(record["operation_id" if kind == "operation" else "instance_id"]).read_bytes()
        assert len(saved) == limit
        assert read(record["operation_id" if kind == "operation" else "instance_id"]) == record
        record["padding"] += "x"
        with pytest.raises(FixtureRecordError, match="FIXTURE_RECORD_INVALID"):
            write(record)
        assert path(record["operation_id" if kind == "operation" else "instance_id"]).read_bytes() == saved
        record["operation_id" if kind == "operation" else "instance_id"] = other
        with pytest.raises(FixtureRecordError, match="FIXTURE_RECORD_INVALID"):
            write(record)
        assert not path(other).exists()
        record["padding"] = {1, 2}
        with pytest.raises(FixtureRecordError, match="FIXTURE_RECORD_INVALID"):
            write(record)
        assert not path(other).exists()


@pytest.mark.parametrize("kind", ["operation", "instance"])
def test_record_growth_after_fstat_is_bounded_before_parse(env, monkeypatch, kind):
    store = FixtureStore(env.state)
    limit = fixture_lifecycle._MAX_RECORD_BYTES
    if kind == "operation":
        identifier = "D04-F-001-CODE"
        record = {"schema": SCHEMA, "operation_id": identifier, "padding": ""}
        write, read, path = store.write_operation, store.read_operation, store.operation_path(identifier)
    else:
        identifier = "a" * 32
        record = {"schema": SCHEMA, "instance_id": identifier, "padding": ""}
        write, read, path = store.write_instance, store.read_instance, store.instance_path(identifier)
    record["padding"] = "x" * (limit - len(_json_bytes(record)) - 1)
    with engine.single_runner(env.state):
        write(record)
        saved = path.read_bytes()
        assert len(saved) == limit - 1
        assert read(identifier) == record
        original_read = os.read
        original_loads = json.loads
        requests = []
        opened = []
        parsed = []
        total = 0

        def growing_read(descriptor, size):
            nonlocal total
            if not opened:
                opened.append(descriptor)
                with path.open("ab") as stream:
                    stream.write(b"  ")
            requests.append((total, size))
            block = original_read(descriptor, min(size, 17000))
            total += len(block)
            return block

        monkeypatch.setattr(fixture_lifecycle.os, "read", growing_read)
        monkeypatch.setattr(fixture_lifecycle.json, "loads", lambda value: (
            parsed.append(value), original_loads(value)
        )[1])
        with pytest.raises(FixtureRecordError, match="FIXTURE_RECORD_INVALID"):
            read(identifier)
        monkeypatch.undo()
        assert parsed == []
        assert path.read_bytes() == saved + b"  "
        assert json.loads(path.read_bytes()) == record
        assert total == limit + 1
        assert all(0 < size <= min(65536, limit + 1 - before) for before, size in requests)
        with pytest.raises(OSError):
            os.fstat(opened[0])
        with pytest.raises(FixtureRecordError, match="FIXTURE_RECORD_INVALID"):
            read(identifier)
        before_effects = list(env.ledger)
        results = recovery_for(env).reconcile()
        assert results and all(result.code == "FIXTURE_RECORD_INVALID" for result in results)
        assert all(result.phase == FixturePhase.UNCERTAIN.value for result in results)
        assert env.ledger == before_effects
        assert path.read_bytes() == saved + b"  "


def test_b1_invalid_direct_write_does_not_create_fixture_tree(env):
    store = FixtureStore(env.state)
    with engine.single_runner(env.state):
        with pytest.raises(FixtureRecordError, match="FIXTURE_RECORD_INVALID"):
            store.write_operation({"operation_id": "D04-F-001-CODE", "bad": {1}})
        with pytest.raises(FixtureRecordError, match="FIXTURE_RECORD_INVALID"):
            store.write_instance({"instance_id": "a" * 32, "bad": "x" * fixture_lifecycle._MAX_RECORD_BYTES})
        assert not store.root.exists()


@pytest.mark.parametrize("resource_ids", [
    None, ["resource"], (7,), ("",),
], ids=["none", "list", "non-string", "empty-string"])
def test_h1_malformed_owned_handle_is_cleaned_only_after_inspection(env, resource_ids):
    def returned(instance_id):
        env.compose.handle_override = FixtureHandle(
            "container", "podman-compose", instance_id, FixtureOwnership.ATTEMPT, resource_ids
        )

    env.compose.on_provision = returned
    with engine.single_runner(env.state):
        with pytest.raises(FixturePreparationError) as captured:
            prepare(manager_for(env), env, specs={"container": owned_spec()})
        assert captured.value.code == "FIXTURE_IDENTITY_MISMATCH"
        assert captured.value.cleanup_phase == FixturePhase.CLEANED.value
        record = read_instances(env, "D04-F-001-CODE")[0]
        assert record["handle"] is None
        assert record["phase"] == FixturePhase.CLEANED.value
        assert len(env.compose.calls("inspect")) >= 1
        assert len(env.compose.calls("destroy")) == 1
        assert env.compose.calls("await_ready") == []
        assert FixtureStore(env.state).read_operation("D04-F-001-CODE") is not None
        assert recovery_for(env).reconcile(operation_id="D04-F-001-CODE")[0].cleaned
        assert len(env.compose.calls("destroy")) == 1
    assert "resource" not in str(captured.value)


def test_h1_malformed_handle_unknown_status_is_retained(env):
    def returned(instance_id):
        env.compose.handle_override = FixtureHandle(
            "container", "podman-compose", instance_id, FixtureOwnership.ATTEMPT, None
        )
        env.compose.status_override[instance_id] = FixtureStatus.UNKNOWN

    env.compose.on_provision = returned
    with engine.single_runner(env.state):
        with pytest.raises(FixturePreparationError) as captured:
            prepare(manager_for(env), env, specs={"container": owned_spec()})
        assert captured.value.code == "FIXTURE_IDENTITY_MISMATCH"
        assert captured.value.cleanup_phase != FixturePhase.CLEANED.value
        assert env.compose.calls("destroy") == []
        assert read_instances(env, "D04-F-001-CODE")[0]["handle"] is None
        assert not recovery_for(env).reconcile(operation_id="D04-F-001-CODE")[0].cleaned


@pytest.mark.parametrize("resource_ids", [(), ("resource",)])
def test_h1_valid_owned_handle_tuples_remain_admissible(env, resource_ids):
    def returned(instance_id):
        env.compose.handle_override = FixtureHandle(
            "container", "podman-compose", instance_id, FixtureOwnership.ATTEMPT, resource_ids
        )

    env.compose.on_provision = returned
    with engine.single_runner(env.state):
        session = prepare(manager_for(env), env, specs={"container": owned_spec()})
        assert tuple(read_instances(env, "D04-F-001-CODE")[0]["handle"]["resource_ids"]) == resource_ids
        session.abort()
        assert len(env.compose.calls("destroy")) == 1
        assert recovery_for(env).reconcile(operation_id="D04-F-001-CODE")[0].cleaned


@pytest.mark.parametrize("second", [False, True])
def test_b2_oversized_declaration_rejected_before_any_intent(env, second):
    huge = parse_fixture_specs({"large": {
        "provider": "external", "settings": {"environment": ["LARGE_URL"]},
        "readiness": {"type": "http", "endpoint": "${env.LARGE_URL}",
                      "health_path": "/" + "s" * fixture_lifecycle._MAX_RECORD_BYTES},
    }})["large"]
    specs = {"alpha": external_spec(), "large": huge} if second else {"large": huge}
    with engine.single_runner(env.state):
        with pytest.raises(FixtureLifecycleError) as captured:
            prepare(manager_for(env), env, specs=specs)
        assert captured.value.code == "FIXTURE_CONFIG_INVALID"
        store = FixtureStore(env.state)
        assert store.operation_paths() == []
        assert store.instance_paths() == []
        assert list(store.private.iterdir()) == []
        assert env.ledger == []
    assert "ssssssss" not in str(captured.value)


def test_b2_oversized_returned_handle_uses_readable_original_intent(env):
    def returned(instance_id):
        env.compose.handle_override = FixtureHandle(
            "container", "podman-compose", instance_id, FixtureOwnership.ATTEMPT,
            ("r" * fixture_lifecycle._MAX_RECORD_BYTES,),
        )

    env.compose.on_provision = returned
    with engine.single_runner(env.state):
        with pytest.raises(FixturePreparationError) as captured:
            prepare(manager_for(env), env, specs={"container": owned_spec()})
        assert captured.value.code == "FIXTURE_RECORD_INVALID"
        assert captured.value.cleanup_phase == FixturePhase.CLEANED.value
        store = FixtureStore(env.state)
        record = read_instances(env, "D04-F-001-CODE")[0]
        assert record["handle"] is None
        assert record["phase"] == FixturePhase.CLEANED.value
        assert len(env.compose.calls("destroy")) == 1
        assert recovery_for(env).reconcile(operation_id="D04-F-001-CODE")[0].cleaned
        assert len(env.compose.calls("destroy")) == 1
        for path in store.operation_paths() + store.instance_paths():
            assert path.stat().st_size <= fixture_lifecycle._MAX_RECORD_BYTES
            assert store._read_document(path) is not None
    assert "rrrrrrrr" not in str(captured.value)


def test_b1_large_validated_process_identity_retains_readable_launching(env, monkeypatch):
    with engine.single_runner(env.state):
        session = prepare(manager_for(env), env, specs={"container": owned_spec()})
        # The lowered bound keeps this boundary test fast while exercising a
        # real positive integer accepted by the process identity validator.
        monkeypatch.setattr(fixture_lifecycle, "_MAX_RECORD_BYTES", 3000)
        callbacks = []
        with pytest.raises(FixtureExecutionError) as captured:
            session.run_workload(
                qualify=lambda connections: None,
                admit=lambda: callbacks.append("admit"),
                launch=lambda: (callbacks.append("launch"), valid_identity(pid=10**3500))[1],
                quiesce=lambda identity, timeout: callbacks.append("quiesce"),
            )
        assert captured.value.code == "FIXTURE_PROCESS_IDENTITY_INVALID"
        assert callbacks == ["admit", "launch"]
        assert env.compose.calls("destroy") == []
        store = FixtureStore(env.state)
        operation = store.read_operation("D04-F-001-CODE")
        assert operation["phase"] == FixturePhase.UNCERTAIN.value
        assert operation["workload"] == {"launched": False, "process": None}
        assert all(path.stat().st_size <= 3000 for path in store.operation_paths() + store.instance_paths())


def test_b1_multi_instance_cleanup_envelope_admits_limit_and_rejects_one_under(env, monkeypatch):
    specs = {f"fixture{i}": external_spec(f"fixture{i}", f"ENV{i}") for i in range(20)}
    store = FixtureStore(env.state)
    with engine.single_runner(env.state):
        prepare(manager_for(env), env, specs=specs).abort()
        sample = store.read_operation("D04-F-001-CODE")
        assert sample is not None
        envelope = fixture_lifecycle._future_envelope(sample, instance_ids=sample["instance_ids"])
        limit = len(_json_bytes(envelope))
        assert limit > max(path.stat().st_size for path in store.instance_paths())
        monkeypatch.setattr(fixture_lifecycle, "_MAX_RECORD_BYTES", limit)
        prepare(manager_for(env), env, operation_id="D04-F-002-CODE", specs=specs).abort()
        for path in store.operation_paths() + store.instance_paths():
            assert path.stat().st_size <= limit
            assert store._read_document(path) is not None
        prior_paths = {path: path.read_bytes() for path in store.operation_paths() + store.instance_paths()}
        monkeypatch.setattr(fixture_lifecycle, "_MAX_RECORD_BYTES", limit - 1)
        calls_before = len(env.ledger)
        with pytest.raises(FixtureLifecycleError) as captured:
            prepare(manager_for(env), env, operation_id="D04-F-003-CODE", specs=specs)
        assert captured.value.code == "FIXTURE_CONFIG_INVALID"
        assert len(env.ledger) == calls_before
        assert {path: path.read_bytes() for path in store.operation_paths() + store.instance_paths()} == prior_paths
        assert not store.operation_path("D04-F-003-CODE").exists()


def test_b2_near_limit_declaration_stays_readable_through_lifecycle(env):
    store = FixtureStore(env.state)
    base = owned_spec()

    def with_health(length):
        return parse_fixture_specs({"container": {
            "provider": base.provider,
            "startup_timeout_seconds": base.startup_timeout_seconds,
            "settings": _spec_snapshot(base)["settings"],
            "readiness": {**base.readiness, "health_path": "/" + "h" * length},
            "exports": dict(base.exports),
        }})["container"]

    with engine.single_runner(env.state):
        prepare(manager_for(env), env, specs={"container": base}).abort()
        baseline = read_instances(env, "D04-F-001-CODE")[0]
        baseline_size = len(_json_bytes(baseline))
        length = fixture_lifecycle._MAX_RECORD_BYTES - baseline_size - 1024
        assert length > 0
        near = with_health(length)
        prepare(manager_for(env), env, operation_id="D04-F-002-CODE", specs={"container": near}).abort()
        near_record = read_instances(env, "D04-F-002-CODE")[0]
        near_path = store.instance_path(near_record["instance_id"])
        assert fixture_lifecycle._MAX_RECORD_BYTES - 2048 < near_path.stat().st_size <= fixture_lifecycle._MAX_RECORD_BYTES
        env.compose.ready_error = RuntimeError("private provider text")
        with pytest.raises(FixturePreparationError) as captured:
            prepare(manager_for(env), env, operation_id="D04-F-003-CODE", specs={"container": near})
        assert captured.value.code == "FIXTURE_READINESS_FAILED"
        for path in store.operation_paths() + store.instance_paths():
            assert path.stat().st_size <= fixture_lifecycle._MAX_RECORD_BYTES
            assert store._read_document(path) is not None
        results = recovery_for(env).reconcile()
        assert results and all(result.cleaned for result in results)
        for path in store.operation_paths() + store.instance_paths():
            assert path.stat().st_size <= fixture_lifecycle._MAX_RECORD_BYTES
            assert store._read_document(path) is not None


# ---------------------------------------------------------------------------
# Record-store hardening and lock/error surface
# ---------------------------------------------------------------------------


def test_record_store_rejects_wide_permissions_and_missing_directories(env):
    _crashed_intent(env)
    store = FixtureStore(env.state)
    instance = read_instances(env, "D04-F-001-CODE")[0]
    path = store.instance_path(instance["instance_id"])
    path.chmod(0o644)
    with engine.single_runner(env.state):
        results = recovery_for(env).reconcile(operation_id="D04-F-001-CODE")
        assert results[0].code == "FIXTURE_RECORD_INVALID"
        assert env.compose.calls("inspect") == []



# ---------------------------------------------------------------------------
# Correction Cycle 4: decoder depth failures at fixture trust boundaries
# ---------------------------------------------------------------------------


def _max_json_container_depth(payload: bytes) -> int:
    """Independent test oracle for maximum unquoted JSON container nesting."""
    depth = maximum = 0
    in_string = False
    escaped = False
    for byte in payload:
        if in_string:
            if escaped:
                escaped = False
            elif byte == 0x5C:
                escaped = True
            elif byte == 0x22:
                in_string = False
            continue
        if byte == 0x22:
            in_string = True
        elif byte in (0x7B, 0x5B):
            depth += 1
            maximum = max(maximum, depth)
        elif byte in (0x7D, 0x5D) and depth:
            depth -= 1
    return maximum


def _journal_with_extra_field(record_bytes: bytes, key: bytes = b"zz-deep") -> bytes:
    assert record_bytes.startswith(b"{") and record_bytes.endswith(b"\n}\n")
    assert b'"' + key + b'":' not in record_bytes
    fields = json.loads(record_bytes)
    corrupted = record_bytes[:-3] + b',\n  "' + key + b'": 0\n}\n'
    assert json.loads(corrupted) == {**fields, key.decode(): 0}
    assert fixture_lifecycle._fixture_record_bytes(json.loads(corrupted)) == corrupted
    assert len(corrupted) <= fixture_lifecycle._MAX_RECORD_BYTES
    return corrupted


def _journal_with_nested_extra(
    record_bytes: bytes, *, container_depth: int, key: bytes = b"zz-deep"
) -> bytes:
    """Append an extra field reaching ``container_depth`` JSON containers.

    The root object counts as the first container, so the array value itself
    has ``container_depth - 1`` nested levels.
    """
    assert container_depth >= 2
    nesting = container_depth - 1
    nested = b"[" * nesting + b"0" + b"]" * nesting
    assert len(nested) == 2 * nesting + 1
    assert record_bytes.startswith(b"{") and record_bytes.endswith(b"\n}\n")
    assert b'"' + key + b'":' not in record_bytes
    corrupted = record_bytes[:-3] + b',\n  "' + key + b'": ' + nested + b'\n}\n'
    assert len(corrupted) <= fixture_lifecycle._MAX_RECORD_BYTES
    assert _max_json_container_depth(corrupted) == container_depth
    return corrupted


@pytest.mark.parametrize("kind", ["operation", "instance"])
def test_f1_deep_journal_record_read_maps_decoder_depth_to_invalid_record(
    env, monkeypatch, kind
):
    store = FixtureStore(env.state)
    with engine.single_runner(env.state):
        prepare(manager_for(env), env, specs={"alpha": external_spec()})
        operation = read_operation(env, "D04-F-001-CODE")
        instance = read_instances(env, "D04-F-001-CODE")[0]
        if kind == "operation":
            identifier = "D04-F-001-CODE"
            path = store.operation_path(identifier)
            read = store.read_operation
            expected = operation
        else:
            identifier = instance["instance_id"]
            path = store.instance_path(identifier)
            read = store.read_instance
            expected = instance
        original = path.read_bytes()
        assert json.loads(original) == expected
        assert fixture_lifecycle._fixture_record_bytes(expected) == original
        assert path.stat().st_mode & 0o777 == 0o600
        assert read(identifier) == expected
        corrupted = _journal_with_extra_field(original)
        sentinel = corrupted.decode("utf-8")
        path.write_bytes(corrupted)
        path.chmod(0o600)
        with exact_json_decoder_failure(monkeypatch, sentinel) as hits:
            with pytest.raises(FixtureRecordError) as caught:
                read(identifier)
            assert caught.value.code == "FIXTURE_RECORD_INVALID"
            assert hits and all(value == sentinel for value in hits)
            assert "zz-deep" not in str(caught.value)
            assert sentinel not in str(caught.value)
            assert path.read_bytes() == corrupted
            assert path.stat().st_mode & 0o777 == 0o600
        assert isinstance(json.loads(sentinel), dict)
        path.write_bytes(original)
        path.chmod(0o600)
        assert read(identifier) == expected


@pytest.mark.parametrize("kind", ["operation", "instance"])
@pytest.mark.parametrize("scope", ["explicit", "full"])
def test_f1_deep_journal_record_blocks_workflow_recovery_without_effects(
    env, monkeypatch, kind, scope
):
    # Setup two unfinished operations without having the second prepare
    # reconcile the first. Recovery under test is restored immediately.
    monkeypatch.setattr(FixtureRecovery, "reconcile", lambda self, **kwargs: ())
    _crashed_intent(
        env, specs={"container": owned_spec()}, operation_id="D04-F-001-CODE"
    )
    _crashed_intent(
        env, specs={"container": owned_spec()}, operation_id="D04-F-002-CODE"
    )
    monkeypatch.undo()
    store = FixtureStore(env.state)
    affected_op = read_operation(env, "D04-F-001-CODE")
    affected_inst = read_instances(env, "D04-F-001-CODE")[0]
    affected_instance_id = affected_inst["instance_id"]
    unrelated_instance_id = read_instances(env, "D04-F-002-CODE")[0]["instance_id"]
    if kind == "operation":
        path = store.operation_path("D04-F-001-CODE")
    else:
        path = store.instance_path(affected_instance_id)
    original = path.read_bytes()
    corrupted = _journal_with_extra_field(original)
    sentinel = corrupted.decode("utf-8")
    path.write_bytes(corrupted)
    path.chmod(0o600)
    affected_paths = [
        store.operation_path("D04-F-001-CODE"),
        store.instance_path(affected_instance_id),
    ]
    affected_before = {
        item: (item.read_bytes(), item.stat().st_mode & 0o777)
        for item in affected_paths
    }
    scratch = store.private / affected_instance_id

    def tree_state() -> dict:
        if not scratch.exists():
            return {}
        return {
            item.relative_to(scratch): (
                item.read_bytes() if item.is_file() else None,
                item.stat().st_mode & 0o777,
            )
            for item in sorted(scratch.rglob("*"))
        }

    scratch_before = tree_state()
    with exact_json_decoder_failure(monkeypatch, sentinel) as view_hits:
        if kind == "instance":
            view = store.redacted_operation("D04-F-001-CODE")
            assert view["phase"] == FixturePhase.UNCERTAIN.value
            assert view["error_code"] == "FIXTURE_RECORD_INVALID"
        else:
            with pytest.raises(FixtureRecordError) as view_exc:
                store.redacted_operation("D04-F-001-CODE")
            assert view_exc.value.code == "FIXTURE_RECORD_INVALID"
        assert view_hits and all(value == sentinel for value in view_hits)
    ledger_before = len(env.ledger)
    with exact_json_decoder_failure(monkeypatch, sentinel) as reconcile_hits:
        with engine.single_runner(env.state):
            if scope == "explicit":
                results = recovery_for(env).reconcile(operation_id="D04-F-001-CODE")
            else:
                results = recovery_for(env).reconcile()
            affected_results = [
                result for result in results if result.operation_id == "D04-F-001-CODE"
            ]
            assert affected_results
            assert all(
                not result.cleaned
                and result.phase == FixturePhase.UNCERTAIN.value
                and result.code == "FIXTURE_RECORD_INVALID"
                for result in affected_results
            )
            new_entries = env.ledger[ledger_before:]
            if scope == "explicit":
                assert new_entries == []
            else:
                unrelated_results = [
                    result for result in results if result.operation_id == "D04-F-002-CODE"
                ]
                assert unrelated_results and unrelated_results[0].cleaned
                assert any(
                    unrelated_instance_id in repr(entry) for entry in new_entries
                )
            assert all(
                affected_instance_id not in repr(entry) for entry in new_entries
            )
        assert reconcile_hits and all(value == sentinel for value in reconcile_hits)
    for item, (data, mode) in affected_before.items():
        assert item.read_bytes() == data
        assert item.stat().st_mode & 0o777 == mode
    assert tree_state() == scratch_before
    assert isinstance(json.loads(sentinel), dict)
    path.write_bytes(original)
    path.chmod(0o600)
    with engine.single_runner(env.state):
        assert store.read_operation("D04-F-001-CODE") == affected_op
        assert store.read_instance(affected_instance_id) == affected_inst
        restored = recovery_for(env).reconcile(operation_id="D04-F-001-CODE")
        assert restored[0].cleaned


@pytest.mark.parametrize("kind", ["operation", "instance"])
def test_bounded_nested_extra_journal_record_is_refused_without_effects(env, kind):
    with engine.single_runner(env.state):
        prepare(manager_for(env), env, specs={"container": owned_spec()})
    store = FixtureStore(env.state)
    operation = read_operation(env, "D04-F-001-CODE")
    instance = read_instances(env, "D04-F-001-CODE")[0]
    if kind == "operation":
        path = store.operation_path("D04-F-001-CODE")
    else:
        path = store.instance_path(instance["instance_id"])
    original = path.read_bytes()
    # Preserve the original hosted-CI regression shape: 120012 nested arrays
    # below the document root (120013 total containers).
    corrupted = _journal_with_nested_extra(original, container_depth=120013)
    assert corrupted.count(b"[") - original.count(b"[") == 120012
    assert corrupted.count(b"]") - original.count(b"]") == 120012
    path.write_bytes(corrupted)
    path.chmod(0o600)
    ledger_before = list(env.ledger)

    with pytest.raises(FixtureRecordError) as direct:
        store._read_document(path)
    assert direct.value.code == "FIXTURE_RECORD_INVALID"
    assert direct.value.detail == "lifecycle record exceeds its nesting bound"
    if kind == "operation":
        with pytest.raises(FixtureRecordError) as read_error:
            store.read_operation("D04-F-001-CODE")
    else:
        with pytest.raises(FixtureRecordError) as read_error:
            store.read_instance(instance["instance_id"])
    assert read_error.value.code == "FIXTURE_RECORD_INVALID"
    if kind == "instance":
        view = store.redacted_operation("D04-F-001-CODE")
        assert view["phase"] == FixturePhase.UNCERTAIN.value
        assert view["error_code"] == "FIXTURE_RECORD_INVALID"
    else:
        with pytest.raises(FixtureRecordError) as caught:
            store.redacted_operation("D04-F-001-CODE")
        assert caught.value.code == "FIXTURE_RECORD_INVALID"
    with engine.single_runner(env.state):
        results = recovery_for(env).reconcile()
    affected = [
        result for result in results
        if result.operation_id in ("D04-F-001-CODE", None)
    ]
    assert affected
    assert any(
        not result.cleaned
        and result.phase == FixturePhase.UNCERTAIN.value
        and result.code == "FIXTURE_RECORD_INVALID"
        for result in affected
    )
    assert path.read_bytes() == corrupted
    assert path.stat().st_mode & 0o777 == 0o600
    assert env.ledger == ledger_before
    path.write_bytes(original)
    path.chmod(0o600)
    assert store.read_operation("D04-F-001-CODE") == operation
    assert store.read_instance(instance["instance_id"]) == instance
    restored = store.redacted_operation("D04-F-001-CODE")
    assert restored["phase"] == FixturePhase.READY.value
    assert restored["error_code"] is None


@pytest.mark.parametrize("kind", ["operation", "instance"])
def test_compact_nested_extra_journal_record_boundary(env, kind):
    with engine.single_runner(env.state):
        prepare(manager_for(env), env, specs={"container": owned_spec()})
    store = FixtureStore(env.state)
    operation = read_operation(env, "D04-F-001-CODE")
    instance = read_instances(env, "D04-F-001-CODE")[0]
    operation_id = "D04-F-001-CODE"
    instance_id = instance["instance_id"]
    if kind == "operation":
        path = store.operation_path(operation_id)
    else:
        path = store.instance_path(instance_id)
    original = path.read_bytes()

    # A depth-128 extra v1 field remains readable and preserves READY state.
    at_limit = _journal_with_nested_extra(original, container_depth=128)
    assert isinstance(json.loads(at_limit), dict)
    assert len(at_limit) <= fixture_lifecycle._MAX_RECORD_BYTES
    path.write_bytes(at_limit)
    path.chmod(0o600)
    assert path.stat().st_mode & 0o777 == 0o600
    assert store._read_document(path) == json.loads(at_limit)
    if kind == "operation":
        assert store.read_operation(operation_id)["zz-deep"] == json.loads(at_limit)["zz-deep"]
        assert store.read_instance(instance_id) == instance
    else:
        assert store.read_instance(instance_id)["zz-deep"] == json.loads(at_limit)["zz-deep"]
        assert store.read_operation(operation_id) == operation
    readable = store.redacted_operation(operation_id)
    assert readable["phase"] == FixturePhase.READY.value
    assert readable["error_code"] is None
    assert all(item["phase"] == FixturePhase.READY.value for item in readable["fixtures"])

    # A normally parseable depth-129 record must be refused at the reader.
    over_limit = _journal_with_nested_extra(original, container_depth=129)
    assert isinstance(json.loads(over_limit), dict)
    assert len(over_limit) <= fixture_lifecycle._MAX_RECORD_BYTES
    path.write_bytes(over_limit)
    path.chmod(0o600)
    ledger_before = list(env.ledger)
    provider_calls_before = {
        name: len(env.compose.calls(name)) for name in ("inspect", "provision", "destroy")
    }
    if kind == "operation":
        with pytest.raises(FixtureRecordError) as caught:
            store.redacted_operation(operation_id)
        assert caught.value.code == "FIXTURE_RECORD_INVALID"
    else:
        view = store.redacted_operation(operation_id)
        assert view["phase"] == FixturePhase.UNCERTAIN.value
        assert view["error_code"] == "FIXTURE_RECORD_INVALID"
    with pytest.raises(FixtureRecordError) as direct:
        store._read_document(path)
    assert direct.value.code == "FIXTURE_RECORD_INVALID"
    assert direct.value.detail == "lifecycle record exceeds its nesting bound"
    if kind == "operation":
        with pytest.raises(FixtureRecordError) as read_error:
            store.read_operation(operation_id)
    else:
        with pytest.raises(FixtureRecordError) as read_error:
            store.read_instance(instance_id)
    assert read_error.value.code == "FIXTURE_RECORD_INVALID"
    with engine.single_runner(env.state):
        explicit = recovery_for(env).reconcile(operation_id=operation_id)
        full = recovery_for(env).reconcile()
    assert len(explicit) == 1
    assert explicit[0].phase == FixturePhase.UNCERTAIN.value
    assert explicit[0].code == "FIXTURE_RECORD_INVALID"
    assert not explicit[0].cleaned
    affected_full = [item for item in full if item.operation_id == operation_id]
    assert affected_full
    assert all(
        item.phase == FixturePhase.UNCERTAIN.value
        and item.code == "FIXTURE_RECORD_INVALID"
        and not item.cleaned
        for item in affected_full
    )
    assert path.read_bytes() == over_limit
    assert path.stat().st_mode & 0o777 == 0o600
    assert env.ledger == ledger_before
    assert {
        name: len(env.compose.calls(name)) for name in ("inspect", "provision", "destroy")
    } == provider_calls_before
    path.write_bytes(original)
    path.chmod(0o600)
    assert store._read_document(path) == json.loads(original)
    restored = store.redacted_operation(operation_id)
    assert restored["phase"] == FixturePhase.READY.value
    assert restored["error_code"] is None
    assert all(item["phase"] == FixturePhase.READY.value for item in restored["fixtures"])


def test_record_nesting_ignores_strings_and_honors_escapes(env):
    with engine.single_runner(env.state):
        prepare(manager_for(env), env, specs={"container": owned_spec()})
    store = FixtureStore(env.state)
    operation_id = "D04-F-001-CODE"
    path = store.operation_path(operation_id)
    original = path.read_bytes()
    assert _max_json_container_depth(original) < fixture_lifecycle._MAX_RECORD_NESTING
    tricky = '\\"' + "[" * 200 + "{" * 200 + '\\\\"' + "\\"
    shallow = (
        original[:-3]
        + b',\n  "zz-string": '
        + json.dumps(tricky).encode("utf-8")
        + b"\n}\n"
    )
    assert _max_json_container_depth(shallow) == _max_json_container_depth(original)
    path.write_bytes(shallow)
    path.chmod(0o600)
    parsed = json.loads(shallow)
    assert parsed["zz-string"] == tricky
    assert store._read_document(path) == parsed
    assert store.read_operation(operation_id) == parsed

    deepest = (
        original[:-3]
        + b',\n  "zz-string": '
        + json.dumps(tricky).encode("utf-8")
        + b',\n  "zz-deep": '
        + b"[" * 128 + b"0" + b"]" * 128
        + b"\n}\n"
    )
    assert _max_json_container_depth(deepest) == 129
    assert isinstance(json.loads(deepest), dict)
    path.write_bytes(deepest)
    path.chmod(0o600)
    with pytest.raises(FixtureRecordError) as caught:
        store._read_document(path)
    assert caught.value.code == "FIXTURE_RECORD_INVALID"
    assert caught.value.detail == "lifecycle record exceeds its nesting bound"

    malformed = b'{"schema": "codegrinder.fixture.lifecycle/1",]'
    path.write_bytes(malformed)
    path.chmod(0o600)
    with pytest.raises(FixtureRecordError) as syntax:
        store._read_document(path)
    assert syntax.value.code == "FIXTURE_RECORD_INVALID"
    assert syntax.value.detail == "lifecycle record is not valid JSON"
    path.write_bytes(original)
    path.chmod(0o600)
    assert store.read_operation(operation_id) == json.loads(original)


@pytest.mark.parametrize("kind", ["operation", "instance"])
@pytest.mark.parametrize("scope", ["explicit", "full"])
@pytest.mark.parametrize("container_depth", [129, 120013])
def test_nested_extra_journal_record_blocks_recovery_with_unrelated_control(
    env, monkeypatch, kind, scope, container_depth
):
    monkeypatch.setattr(FixtureRecovery, "reconcile", lambda self, **kwargs: ())
    _crashed_intent(
        env, specs={"container": owned_spec()}, operation_id="D04-F-001-CODE"
    )
    _crashed_intent(
        env, specs={"container": owned_spec()}, operation_id="D04-F-002-CODE"
    )
    monkeypatch.undo()
    store = FixtureStore(env.state)
    affected_operation_id = "D04-F-001-CODE"
    affected_op = read_operation(env, affected_operation_id)
    affected_inst = read_instances(env, affected_operation_id)[0]
    affected_instance_id = affected_inst["instance_id"]
    unrelated_instance_id = read_instances(env, "D04-F-002-CODE")[0]["instance_id"]
    if kind == "operation":
        path = store.operation_path(affected_operation_id)
    else:
        path = store.instance_path(affected_instance_id)
    original = path.read_bytes()
    corrupted = _journal_with_nested_extra(
        original, container_depth=container_depth
    )
    if container_depth == 129:
        assert isinstance(json.loads(corrupted), dict)
    path.write_bytes(corrupted)
    path.chmod(0o600)
    affected_paths = [
        store.operation_path(affected_operation_id),
        store.instance_path(affected_instance_id),
    ]
    affected_before = {
        item: (item.read_bytes(), item.stat().st_mode & 0o777)
        for item in affected_paths
    }
    scratch = store.private / affected_instance_id

    def tree_state() -> dict:
        if not scratch.exists():
            return {}
        return {
            item.relative_to(scratch): (
                item.read_bytes() if item.is_file() else None,
                item.stat().st_mode & 0o777,
            )
            for item in sorted(scratch.rglob("*"))
        }

    scratch_before = tree_state()
    ledger_before = list(env.ledger)
    provider_calls_before = {
        name: len(env.compose.calls(name))
        for name in ("inspect", "provision", "destroy")
    }
    with engine.single_runner(env.state):
        if scope == "explicit":
            results = recovery_for(env).reconcile(operation_id=affected_operation_id)
            assert len(results) == 1
            affected_results = results
        else:
            results = recovery_for(env).reconcile()
            affected_results = [
                result for result in results
                if result.operation_id == affected_operation_id
            ]
            assert affected_results
            unrelated_results = [
                result for result in results if result.operation_id == "D04-F-002-CODE"
            ]
            assert unrelated_results and unrelated_results[0].cleaned
            new_entries = env.ledger[len(ledger_before):]
            assert any(unrelated_instance_id in repr(entry) for entry in new_entries)
            assert all(
                affected_instance_id not in repr(entry) for entry in new_entries
            )
    assert all(
        not result.cleaned
        and result.phase == FixturePhase.UNCERTAIN.value
        and result.code == "FIXTURE_RECORD_INVALID"
        for result in affected_results
    )
    if scope == "explicit":
        assert env.ledger == ledger_before
    for item, (data, mode) in affected_before.items():
        assert item.read_bytes() == data
        assert item.stat().st_mode & 0o777 == mode
    assert tree_state() == scratch_before
    for name, before_count in provider_calls_before.items():
        new_calls = env.compose.calls(name)[before_count:]
        assert all(affected_instance_id not in repr(call) for call in new_calls), name
    path.write_bytes(original)
    path.chmod(0o600)
    with engine.single_runner(env.state):
        assert store.read_operation(affected_operation_id) == affected_op
        assert store.read_instance(affected_instance_id) == affected_inst


def _v2_lifecycle_env(tmp_path):
    from test_fixture_trust import (
        Clock as V2Clock,
        FakeAllocator,
        FakeAttestor,
        FakeProvider as V2Provider,
        make_repo as make_v2_repo,
        manager_for as v2_manager_for,
        prepare_v2,
    )

    state = tmp_path / "v2-state"
    ledger: list = []
    trusted_ledger: list = []
    clock = V2Clock()
    compose = V2Provider(ledger, "podman-compose", clock)
    external = V2Provider(ledger, "external", clock)
    env = types.SimpleNamespace(
        tmp_path=tmp_path,
        state=state,
        ledger=ledger,
        trusted_ledger=trusted_ledger,
        clock=clock,
        compose=compose,
        external=external,
        registry=FixtureRegistry({"podman-compose": compose, "external": external}),
        attestor=FakeAttestor(trusted_ledger),
        allocator=FakeAllocator(trusted_ledger),
    )
    repo, _commits = make_v2_repo(tmp_path)
    with engine.single_runner(state):
        prepare_v2(v2_manager_for(env), env, repo)
    return env, FixtureStore(state)


@pytest.mark.parametrize("kind", ["operation", "instance"])
def test_v2_nested_extra_journal_record_uses_shared_boundary(tmp_path, kind):
    env, store = _v2_lifecycle_env(tmp_path)
    operation_id = "D04-F-001-CODE"
    operation = store.read_operation(operation_id)
    assert operation["schema"] == fixture_lifecycle.SCHEMA_V2
    instance_id = operation["instance_ids"][0]
    instance = store.read_instance(instance_id)
    assert instance["schema"] == fixture_lifecycle.SCHEMA_V2
    if kind == "operation":
        path = store.operation_path(operation_id)
    else:
        path = store.instance_path(instance_id)
    original = path.read_bytes()
    assert _max_json_container_depth(original) < fixture_lifecycle._MAX_RECORD_NESTING

    at_limit = _journal_with_nested_extra(original, container_depth=128)
    assert _max_json_container_depth(at_limit) == 128
    assert isinstance(json.loads(at_limit), dict)
    path.write_bytes(at_limit)
    path.chmod(0o600)
    assert store._read_document(path) == json.loads(at_limit)

    over_limit = _journal_with_nested_extra(original, container_depth=129)
    assert _max_json_container_depth(over_limit) == 129
    assert isinstance(json.loads(over_limit), dict)
    path.write_bytes(over_limit)
    path.chmod(0o600)
    ledger_before = list(env.ledger)
    with pytest.raises(FixtureRecordError) as direct:
        store._read_document(path)
    assert direct.value.code == "FIXTURE_RECORD_INVALID"
    assert direct.value.detail == "lifecycle record exceeds its nesting bound"
    if kind == "operation":
        with pytest.raises(FixtureRecordError) as read_error:
            store.read_operation(operation_id)
        assert read_error.value.code == "FIXTURE_RECORD_INVALID"
        with pytest.raises(FixtureRecordError) as view_error:
            store.redacted_operation(operation_id)
        assert view_error.value.code == "FIXTURE_RECORD_INVALID"
    else:
        with pytest.raises(FixtureRecordError) as read_error:
            store.read_instance(instance_id)
        assert read_error.value.code == "FIXTURE_RECORD_INVALID"
        view = store.redacted_operation(operation_id)
        assert view["phase"] == FixturePhase.UNCERTAIN.value
        assert view["error_code"] == "FIXTURE_RECORD_INVALID"
    with engine.single_runner(env.state):
        explicit = FixtureRecovery(store=store, registry=env.registry).reconcile(
            operation_id=operation_id
        )
        full = FixtureRecovery(store=store, registry=env.registry).reconcile()
    affected_full = [
        result for result in full if result.operation_id == operation_id
    ]
    assert len(explicit) == 1
    assert affected_full
    for result in (*explicit, *affected_full):
        assert result.phase == FixturePhase.UNCERTAIN.value
        assert result.code == "FIXTURE_RECORD_INVALID"
        assert not result.cleaned
    assert path.read_bytes() == over_limit
    assert path.stat().st_mode & 0o777 == 0o600
    assert env.ledger == ledger_before
    path.write_bytes(original)
    path.chmod(0o600)
    assert store.read_operation(operation_id) == operation
    assert store.read_instance(instance_id) == instance


def test_scratch_marker_decoder_depth_failure_is_unproven_without_cleanup(
    env, monkeypatch
):
    with engine.single_runner(env.state):
        prepare(manager_for(env), env, specs={"container": owned_spec()})
    store = FixtureStore(env.state)
    record = read_instances(env, "D04-F-001-CODE")[0]
    marker_path = (
        store.private / record["instance_id"] / fixture_lifecycle._SCRATCH_MARKER
    )
    marker_bytes = marker_path.read_bytes()
    assert (
        fixture_lifecycle._scratch_state(store, record)
        is fixture_lifecycle._ScratchState.OWNED
    )
    original_loads = json.loads
    calls: list[str] = []
    marker_text = marker_bytes.decode("utf-8")

    def marker_recursion(value):
        if value == marker_text:
            calls.append(value)
            raise RecursionError("synthetic marker depth")
        return original_loads(value)

    monkeypatch.setattr(fixture_lifecycle.json, "loads", marker_recursion)
    assert (
        fixture_lifecycle._scratch_state(store, record)
        is fixture_lifecycle._ScratchState.UNPROVEN
    )
    assert calls and all(value == marker_text for value in calls)
    assert fixture_lifecycle._private_path_present(store, record) is True
    ledger_before = list(env.ledger)
    with engine.single_runner(env.state):
        result = recovery_for(env).reconcile(operation_id="D04-F-001-CODE")[0]
    assert result.code == "FIXTURE_RECORD_INVALID"
    assert result.phase == FixturePhase.UNCERTAIN.value
    assert not result.cleaned
    assert marker_path.read_bytes() == marker_bytes
    assert env.ledger == ledger_before
    assert store.read_instance(record["instance_id"])["phase"] != FixturePhase.CLEANED.value

def test_operation_identity_reuse_is_rejected(env):
    with engine.single_runner(env.state):
        prepare(manager_for(env), env, specs={"alpha": external_spec()})
        with pytest.raises(FixtureLifecycleError, match="FIXTURE_OPERATION_EXISTS"):
            prepare(manager_for(env), env, specs={"alpha": external_spec()})
        assert len(env.external.calls("provision")) == 1


def test_registry_rejects_unsupported_provider_names():
    with pytest.raises(FixtureLifecycleError, match="FIXTURE_PROVIDER_UNAVAILABLE"):
        FixtureRegistry({"process": FakeProvider([], "process")})
    assert FixtureRegistry({"external": FakeProvider([], "external")}).names() == ("external",)


def test_operator_ownership_is_unavailable_for_workflow_attempts(env):
    spec = external_spec()
    with engine.single_runner(env.state):
        manager = manager_for(env)
        session = prepare(manager, env, specs={"alpha": spec})
        assert session.connections
        operation = read_operation(env, "D04-F-001-CODE")
        operation["workload"] = {"launched": True, "process": None}
        with pytest.raises(FixtureLifecycleError, match="FIXTURE_OPERATION_NOT_FOUND"):
            FixtureStore(env.state).redacted_operation("unknown-operation")


# ---------------------------------------------------------------------------
# Additional boundary, negative and recovery-state coverage
# ---------------------------------------------------------------------------


import copy  # noqa: E402


def valid_records(env):
    with engine.single_runner(env.state):
        prepare(manager_for(env), env, specs={"container": owned_spec()})
    store = FixtureStore(env.state)
    operation = store.read_operation("D04-F-001-CODE")
    records = read_instances(env, "D04-F-001-CODE")
    return copy.deepcopy(operation), copy.deepcopy(records[0])


def _mutate_operation(mutation):
    def apply(operation):
        mutation(operation)
    return apply


OPERATION_MUTATIONS = [
    lambda value: value.update(schema="wrong"),
    lambda value: value.update(operation_id=""),
    lambda value: value.update(pr_id=""),
    lambda value: value.update(stage="PLAN"),
    lambda value: value.update(trusted_source=None),
    lambda value: value["trusted_source"].update(root="relative/path"),
    lambda value: value["trusted_source"].update(revision=""),
    lambda value: value["trusted_source"].update(digest="0" * 64),
    lambda value: value.update(instance_ids=[]),
    lambda value: value.update(instance_ids=["short"]),
    lambda value: value.update(instance_ids=["0" * 32, "0" * 32]),
    lambda value: value.update(phase="BROKEN"),
    lambda value: value.update(workload=None),
    lambda value: value["workload"].update(launched="yes"),
    lambda value: value["workload"].update(process=7),
    lambda value: value.update(error={"code": "X"}),
]


@pytest.mark.parametrize("mutation", OPERATION_MUTATIONS)
def test_operation_record_validation_rejects_malformed_evidence(env, mutation):
    operation, _record = valid_records(env)
    mutation(operation)
    with pytest.raises(FixtureLifecycleError, match="FIXTURE_RECORD_INVALID"):
        _validate_operation(operation)


INSTANCE_MUTATIONS = [
    lambda value: value.update(schema="wrong"),
    lambda value: value.update(operation_id=""),
    lambda value: value.update(pr_id=""),
    lambda value: value.update(stage="PLAN"),
    lambda value: value.update(fixture_id="Bad"),
    lambda value: value.update(provider="process"),
    lambda value: value.update(instance_id="bad"),
    lambda value: value.update(sequence=-1),
    lambda value: value.update(ownership="BROKEN"),
    lambda value: value.update(ownership="OPERATOR"),
    lambda value: value.update(ownership="EXTERNAL"),
    lambda value: value["trusted_source"].update(root="/elsewhere"),
    lambda value: value.update(spec_sha256="0" * 64),
    lambda value: value.update(spec=None),
    lambda value: value.update(context=None),
    lambda value: value["context"].update(instance_id="0" * 32),
    lambda value: value["context"].update(private_directory="/tmp/escape"),
    lambda value: value["context"].update(timeout_seconds=0),
    lambda value: value.update(handle={"fixture_id": "alpha"}),
    lambda value: value["handle"].update(instance_id="0" * 32),
    lambda value: value.update(phase="BROKEN"),
    lambda value: value.update(error={"code": "X"}),
    lambda value: value.update(cleanup={"kind": "OWNED"}),
]


@pytest.mark.parametrize("mutation", INSTANCE_MUTATIONS)
def test_instance_record_validation_rejects_malformed_evidence(env, mutation):
    operation, record = valid_records(env)
    mutation(record)
    with pytest.raises(FixtureLifecycleError):
        _validate_instance(
            record, expected_operation_id=operation["operation_id"],
            store=FixtureStore(env.state), operation=operation,
        )


def test_spec_snapshot_rejects_non_primitive_values():
    spec = FixtureSpec(
        "alpha", "external", 60,
        {"environment": ["ALPHA_URL"], "unsupported": object()},
        {"type": "http", "endpoint": "${env.ALPHA_URL}"},
        {"ALPHA_URL": "${env.ALPHA_URL}"},
    )
    with pytest.raises(FixtureLifecycleError, match="FIXTURE_SPEC_INVALID"):
        _spec_snapshot(spec)


def test_resolve_rejects_invalid_preparation_inputs(env):
    manager = manager_for(env)
    spec = external_spec()
    not_a_directory = env.tmp_path / "file"
    not_a_directory.write_text("x")
    cases = [
        ({"operation_id": "bad id"}, "FIXTURE_CONFIG_INVALID"),
        ({"pr_id": ""}, "FIXTURE_CONFIG_INVALID"),
        ({"stage": "PLAN"}, "FIXTURE_CONFIG_INVALID"),
        ({"trusted_root": Path("relative")}, "FIXTURE_SOURCE_INVALID"),
        ({"trusted_root": not_a_directory}, "FIXTURE_SOURCE_INVALID"),
        ({"source_revision": ""}, "FIXTURE_SOURCE_INVALID"),
        ({"fixture_ids": "alpha"}, "FIXTURE_CONFIG_INVALID"),
        ({"specs": []}, "FIXTURE_CONFIG_INVALID"),
        ({"fixture_ids": ["Bad"]}, "FIXTURE_CONFIG_INVALID"),
    ]
    base = {
        "operation_id": "D04-F-001-CODE", "pr_id": "D04-F", "stage": "CODE",
        "fixture_ids": ["alpha"], "specs": {"alpha": spec},
        "trusted_root": env.trusted, "source_revision": "rev",
    }
    for override, code in cases:
        with pytest.raises(FixtureLifecycleError, match=code):
            manager.prepare(**{**base, **override})
        assert env.ledger == []


def test_resolve_rejects_operator_ownership_for_workflow_attempts(env, monkeypatch):
    monkeypatch.setattr(fixture_lifecycle, "_ownership_for", lambda spec: FixtureOwnership.OPERATOR)
    with pytest.raises(FixtureLifecycleError, match="FIXTURE_OWNERSHIP_INVALID"):
        manager_for(env).prepare(
            operation_id="D04-F-001-CODE", pr_id="D04-F", stage="CODE",
            fixture_ids=["alpha"], specs={"alpha": external_spec()},
            trusted_root=env.trusted, source_revision="rev",
        )


def test_manager_provider_validation_and_identity_failures(env):
    with engine.single_runner(env.state):
        env.external.validate_error = RuntimeError("bad provider settings")
        with pytest.raises(FixturePreparationError, match="FIXTURE_VALIDATION_FAILED"):
            prepare(manager_for(env), env, specs={"alpha": external_spec()})
        assert env.external.calls("provision") == []
    with engine.single_runner(env.state):
        env.external.validate_error = None
        env.external.handle_override = FixtureHandle(
            "alpha", "external", "0" * 32, FixtureOwnership.EXTERNAL, ()
        )
        with pytest.raises(FixturePreparationError, match="FIXTURE_IDENTITY_MISMATCH"):
            prepare(manager_for(env), env, specs={"alpha": external_spec()}, operation_id="D04-F-002-CODE")
    with engine.single_runner(env.state):
        env.external.handle_override = None
        env.external.connection_factory = lambda handle, context: {}
        with pytest.raises(FixturePreparationError, match="FIXTURE_EXPORT_MISMATCH"):
            prepare(manager_for(env), env, specs={"alpha": external_spec()}, operation_id="D04-F-003-CODE")


def test_manager_provision_timeout_is_bounded(env):
    env.external.advance_seconds = 500.0
    with engine.single_runner(env.state):
        with pytest.raises(FixturePreparationError, match="FIXTURE_TIMEOUT"):
            prepare(manager_for(env), env, specs={"alpha": external_spec()})
        assert read_operation(env, "D04-F-001-CODE")["error"]["code"] == "FIXTURE_TIMEOUT"


def test_preparation_failure_cleanup_uncertainty_is_retained(env):
    env.compose.ready_error = RuntimeError("readiness failed")
    env.compose.destroy_error = RuntimeError("destroy failed")
    with engine.single_runner(env.state):
        with pytest.raises(FixturePreparationError, match="FIXTURE_READINESS_FAILED") as captured:
            prepare(manager_for(env), env, specs={"container": owned_spec()})
        assert captured.value.cleanup_phase == FixturePhase.CLEANUP_PENDING.value
        assert read_operation(env, "D04-F-001-CODE")["phase"] == FixturePhase.CLEANUP_PENDING.value
    env.compose.destroy_error = None
    with engine.single_runner(env.state):
        results = recovery_for(env).reconcile(operation_id="D04-F-001-CODE")
        assert results[0].cleaned
        assert read_operation(env, "D04-F-001-CODE")["error"]["code"] == "FIXTURE_READINESS_FAILED"


def test_empty_session_runs_the_boundary_without_records(env):
    with engine.single_runner(env.state):
        session = prepare(manager_for(env), env, fixture_ids=(), specs={})
        sequence = []
        outcome = session.run_workload(
            qualify=lambda connections: sequence.append(("qualify", connections)),
            admit=lambda: sequence.append("admit"),
            launch=lambda: sequence.append("launch"),
            quiesce=lambda identity, timeout: sequence.append("quiesce"),
            observe=lambda identity: "EXITED",
        )
        assert outcome.process is None
        assert sequence == [("qualify", ()), "admit", "launch", "quiesce"]
        session.abort()
        assert session.operation_id is None
        assert not (env.state / "fixtures").exists()


@pytest.mark.parametrize("callback, code", [
    ("qualification", "FIXTURE_QUALIFICATION_FAILED"),
    ("admission", "FIXTURE_ADMISSION_FAILED"),
])
def test_session_callback_failures_clean_without_launch(env, callback, code):
    with engine.single_runner(env.state):
        session = prepare(manager_for(env), env, specs={"container": owned_spec()})
        launched = []

        def qualify(connections):
            if callback == "qualification":
                raise RuntimeError("boundary failed")

        def admit():
            if callback == "admission":
                raise RuntimeError("admission failed")

        expected = FixturePreparationError if callback == "qualification" else FixtureExecutionError
        with pytest.raises(expected, match=code):
            session.run_workload(
                qualify=qualify, admit=admit, launch=lambda: launched.append(True),
                quiesce=lambda identity, timeout: None, observe=lambda identity: "EXITED",
            )
        assert launched == []
        assert env.compose.calls("destroy")


@pytest.mark.parametrize("callback", ["qualification", "admission"])
def test_session_interrupts_clean_and_propagate(env, callback):
    with engine.single_runner(env.state):
        session = prepare(manager_for(env), env, specs={"container": owned_spec()})

        def qualify(connections):
            if callback == "qualification":
                raise KeyboardInterrupt()

        def admit():
            if callback == "admission":
                raise KeyboardInterrupt()

        with pytest.raises(KeyboardInterrupt):
            session.run_workload(
                qualify=qualify, admit=admit, launch=lambda: None,
                quiesce=lambda identity, timeout: None, observe=lambda identity: "EXITED",
            )
        assert env.compose.calls("destroy")


def test_session_quiesce_failure_retains_evidence_and_blocks_destroy(env):
    with engine.single_runner(env.state):
        session = prepare(manager_for(env), env, specs={"container": owned_spec()})

        def quiesce(identity, timeout):
            raise RuntimeError("quiesce failed")

        with pytest.raises(FixtureExecutionError, match="FIXTURE_WORKLOAD_UNKNOWN"):
            session.run_workload(
                qualify=lambda connections: None, admit=lambda: None,
                launch=lambda: valid_identity(1), quiesce=quiesce,
                observe=lambda identity: "UNKNOWN",
            )
        assert env.compose.calls("destroy") == []
        operation = read_operation(env, "D04-F-001-CODE")
        assert operation["phase"] == FixturePhase.UNCERTAIN.value


@pytest.mark.parametrize("interrupt", [KeyboardInterrupt, SystemExit])
def test_session_quiesce_interrupt_retains_evidence(env, interrupt):
    identity = valid_identity(1)
    with engine.single_runner(env.state):
        session = prepare(manager_for(env), env, specs={"container": owned_spec()})

        def quiesce(observed, timeout):
            assert observed == identity
            raise interrupt()

        with pytest.raises(interrupt):
            session.run_workload(
                qualify=lambda connections: None, admit=lambda: None,
                launch=lambda: identity, quiesce=quiesce,
                observe=lambda identity: "EXITED",
            )
        assert env.compose.calls("destroy") == []
        operation = read_operation(env, "D04-F-001-CODE")
        assert operation["phase"] == FixturePhase.UNCERTAIN.value
        assert operation["error"]["code"] == "FIXTURE_INTERRUPTED"
        assert operation["workload"] == {"launched": True, "process": identity}


@pytest.mark.parametrize("interrupt", [KeyboardInterrupt, SystemExit])
def test_session_observation_interrupt_retains_uncertain_and_propagates(
    env, interrupt,
):
    identity = valid_identity(77, "123")
    with engine.single_runner(env.state):
        session = prepare(manager_for(env), env, specs={"container": owned_spec()})
        observed: list[object] = []

        def observe(observed_identity):
            observed.append(observed_identity)
            raise interrupt()

        with pytest.raises(interrupt):
            session.run_workload(
                qualify=lambda connections: None, admit=lambda: None,
                launch=lambda: identity, quiesce=lambda observed, timeout: None,
                observe=observe,
            )
        assert observed == [identity]
        assert env.compose.calls("destroy") == []
        assert env.compose.calls("inspect") == []
        operation = read_operation(env, "D04-F-001-CODE")
        assert operation["phase"] == FixturePhase.UNCERTAIN.value
        assert operation["error"]["code"] == "FIXTURE_INTERRUPTED"
        assert operation["workload"] == {"launched": True, "process": identity}
        assert read_instances(env, "D04-F-001-CODE")[0]["phase"] == (
            FixturePhase.UNCERTAIN.value
        )


def test_session_observation_failure_is_unknown_and_blocks_destroy(env):
    with engine.single_runner(env.state):
        session = prepare(manager_for(env), env, specs={"container": owned_spec()})

        def observe(identity):
            raise RuntimeError("probe failed")

        with pytest.raises(FixtureExecutionError, match="FIXTURE_WORKLOAD_UNKNOWN"):
            session.run_workload(
                qualify=lambda connections: None, admit=lambda: None,
                launch=lambda: valid_identity(1), quiesce=lambda identity, timeout: None,
                observe=observe,
            )
        assert env.compose.calls("destroy") == []


@pytest.mark.parametrize("interrupt", [KeyboardInterrupt, SystemExit])
def test_recovery_observation_interrupt_propagates_without_cleanup(
    env, interrupt,
):
    _crashed_intent(env, specs={"container": owned_spec()})
    store = FixtureStore(env.state)
    identity = valid_identity(55)
    operation = store.read_operation("D04-F-001-CODE")
    assert operation is not None
    operation["phase"] = FixturePhase.ACTIVE.value
    operation["workload"] = {"launched": True, "process": identity}
    seen: list[object] = []

    def observe(observed_identity):
        seen.append(observed_identity)
        raise interrupt()

    with engine.single_runner(env.state):
        store.write_operation(operation)
        operation_bytes = store.operation_path("D04-F-001-CODE").read_bytes()
        record_bytes = [
            store.instance_path(record["instance_id"]).read_bytes()
            for record in read_instances(env, "D04-F-001-CODE")
        ]
        with pytest.raises(interrupt):
            recovery_for(env, observe=observe).reconcile(
                operation_id="D04-F-001-CODE",
            )
        assert seen == [identity]
        assert env.compose.calls("destroy") == []
        assert env.compose.calls("inspect") == []
        assert store.operation_path("D04-F-001-CODE").read_bytes() == operation_bytes
        assert [
            store.instance_path(record["instance_id"]).read_bytes()
            for record in read_instances(env, "D04-F-001-CODE")
        ] == record_bytes


@pytest.mark.parametrize("interrupt", [KeyboardInterrupt, SystemExit])
def test_recovery_quiesce_interrupt_propagates_without_cleanup(
    env, interrupt,
):
    _crashed_intent(env, specs={"container": owned_spec()})
    store = FixtureStore(env.state)
    identity = valid_identity(55)
    operation = store.read_operation("D04-F-001-CODE")
    assert operation is not None
    operation["phase"] = FixturePhase.ACTIVE.value
    operation["workload"] = {"launched": True, "process": identity}
    seen: list[tuple[object, int]] = []

    def quiesce(observed_identity, timeout):
        seen.append((observed_identity, timeout))
        raise interrupt()

    with engine.single_runner(env.state):
        store.write_operation(operation)
        operation_bytes = store.operation_path("D04-F-001-CODE").read_bytes()
        record_bytes = [
            store.instance_path(record["instance_id"]).read_bytes()
            for record in read_instances(env, "D04-F-001-CODE")
        ]
        with pytest.raises(interrupt):
            recovery_for(env, observe=lambda identity: "EXITED").reconcile(
                operation_id="D04-F-001-CODE", quiesce=quiesce,
            )
        assert len(seen) == 1
        assert seen[0][0] == identity
        assert type(seen[0][1]) is int and seen[0][1] > 0
        assert env.compose.calls("destroy") == []
        assert env.compose.calls("inspect") == []
        assert store.operation_path("D04-F-001-CODE").read_bytes() == operation_bytes
        assert [
            store.instance_path(record["instance_id"]).read_bytes()
            for record in read_instances(env, "D04-F-001-CODE")
        ] == record_bytes


def test_session_cleanup_failure_surfaces_as_cleanup_error(env):
    env.compose.destroy_error = RuntimeError("destroy failed")
    with engine.single_runner(env.state):
        session = prepare(manager_for(env), env, specs={"container": owned_spec()})
        with pytest.raises(FixtureCleanupError, match="FIXTURE_CLEANUP_INCOMPLETE"):
            session.run_workload(
                qualify=lambda connections: None, admit=lambda: None, launch=lambda: valid_identity(),
                quiesce=lambda identity, timeout: None, observe=lambda identity: "EXITED",
            )
        assert read_operation(env, "D04-F-001-CODE")["phase"] == FixturePhase.CLEANUP_PENDING.value


def test_session_abort_cleanup_failure_surfaces(env):
    env.compose.destroy_error = RuntimeError("destroy failed")
    with engine.single_runner(env.state):
        session = prepare(manager_for(env), env, specs={"container": owned_spec()})
        with pytest.raises(FixtureCleanupError):
            session.abort()
        assert env.compose.calls("destroy")


def test_recovery_quiesces_exited_launch_evidence_without_replaying(env):
    _crashed_intent(env, specs={"container": owned_spec()})
    store = FixtureStore(env.state)
    operation = store.read_operation("D04-F-001-CODE")
    operation["phase"] = FixturePhase.QUIESCING.value
    operation["workload"] = {"launched": True, "process": valid_identity(55)}
    quiesced = []
    with engine.single_runner(env.state):
        store.write_operation(operation)
        results = recovery_for(env, observe=lambda identity: "EXITED").reconcile(
            operation_id="D04-F-001-CODE",
            quiesce=lambda identity, timeout: quiesced.append(identity),
        )
        assert results[0].cleaned
        assert quiesced == [valid_identity(55)]
        assert len(env.compose.calls("provision")) == 1
        assert env.compose.calls("destroy")


def test_recovery_quiesce_failure_stops(env):
    _crashed_intent(env, specs={"container": owned_spec()})
    store = FixtureStore(env.state)
    operation = store.read_operation("D04-F-001-CODE")
    operation["phase"] = FixturePhase.ACTIVE.value
    operation["workload"] = {"launched": True, "process": valid_identity(55)}

    def quiesce(identity, timeout):
        raise RuntimeError("failed")

    with engine.single_runner(env.state):
        store.write_operation(operation)
        results = recovery_for(env, observe=lambda identity: "EXITED").reconcile(
            operation_id="D04-F-001-CODE", quiesce=quiesce,
        )
        assert results[0].code == "FIXTURE_QUIESCE_FAILED"
        assert env.compose.calls("destroy") == []


def test_recovery_cleanup_pending_with_live_process_stops(env):
    _crashed_intent(env, specs={"container": owned_spec()})
    store = FixtureStore(env.state)
    operation = store.read_operation("D04-F-001-CODE")
    operation["phase"] = FixturePhase.CLEANUP_PENDING.value
    operation["workload"] = {"launched": True, "process": valid_identity(55)}
    with engine.single_runner(env.state):
        store.write_operation(operation)
        results = recovery_for(env, observe=lambda identity: "ACTIVE").reconcile(
            operation_id="D04-F-001-CODE"
        )
        assert results[0].code == "FIXTURE_WORKLOAD_ACTIVE"
        assert env.compose.calls("destroy") == []


@pytest.mark.parametrize("phase, launched", [
    (FixturePhase.INTENT.value, True),
    (FixturePhase.READY.value, True),
    (FixturePhase.ACTIVE.value, False),
])
def test_recovery_rejects_inconsistent_launch_evidence(env, phase, launched):
    _crashed_intent(env, specs={"container": owned_spec()})
    store = FixtureStore(env.state)
    operation = store.read_operation("D04-F-001-CODE")
    operation["phase"] = phase
    operation["workload"] = {"launched": launched, "process": None}
    with engine.single_runner(env.state):
        store.write_operation(operation)
        results = recovery_for(env).reconcile(operation_id="D04-F-001-CODE")
        assert results[0].code == "FIXTURE_RECORD_INVALID"
        assert env.compose.calls("destroy") == []


def test_recovery_cleaned_operation_with_unclean_instance_is_uncertain(env):
    with engine.single_runner(env.state):
        prepare(manager_for(env), env, specs={"container": owned_spec()})
        store = FixtureStore(env.state)
        operation = store.read_operation("D04-F-001-CODE")
        operation["phase"] = FixturePhase.CLEANED.value
        store.write_operation(operation)
        results = recovery_for(env).reconcile(operation_id="D04-F-001-CODE")
        assert results[0].code == "FIXTURE_RECORD_INVALID"
        assert read_operation(env, "D04-F-001-CODE")["phase"] == FixturePhase.UNCERTAIN.value


def test_recovery_uncertain_operation_has_no_effects(env):
    _crashed_intent(env, specs={"container": owned_spec()})
    store = FixtureStore(env.state)
    operation = store.read_operation("D04-F-001-CODE")
    operation["phase"] = FixturePhase.UNCERTAIN.value
    operation["error"] = {"code": "FIXTURE_CLEANUP_UNCERTAIN", "phase": FixturePhase.CLEANUP_PENDING.value}
    calls_before = len(env.ledger)
    with engine.single_runner(env.state):
        store.write_operation(operation)
        results = recovery_for(env).reconcile(operation_id="D04-F-001-CODE")
        assert results[0].code == "FIXTURE_CLEANUP_UNCERTAIN"
        assert len(env.ledger) == calls_before


def test_recovery_filters_operations_by_pr_and_stage(env):
    with engine.single_runner(env.state):
        prepare(manager_for(env), env, specs={"container": owned_spec()})
        assert recovery_for(env).reconcile(pr_id="OTHER", stage="CODE") == ()
        assert recovery_for(env).reconcile(pr_id="D04-F", stage="VERIFY") == ()


def test_recovery_explicit_unknown_operation_is_an_error(env):
    with engine.single_runner(env.state):
        with pytest.raises(FixtureLifecycleError, match="FIXTURE_OPERATION_NOT_FOUND"):
            recovery_for(env).reconcile(operation_id="missing-operation")


def test_recovery_reports_malformed_operation_and_orphan_instance_records(env):
    _crashed_intent(env, specs={"container": owned_spec()})
    store = FixtureStore(env.state)
    instance = read_instances(env, "D04-F-001-CODE")[0]
    operation_path = store.operation_path("D04-F-001-CODE")
    operation_path.unlink()
    with engine.single_runner(env.state):
        results = recovery_for(env).reconcile()
        assert results[0].code == "FIXTURE_RECORD_INVALID"
        assert results[0].operation_id == "D04-F-001-CODE"
        assert env.compose.calls("destroy") == []
        assert store.read_instance(instance["instance_id"])["instance_id"] == instance["instance_id"]
    atomic_json(operation_path, {"schema": SCHEMA})
    with engine.single_runner(env.state):
        results = recovery_for(env).reconcile()
        assert any(result.code == "FIXTURE_RECORD_INVALID" for result in results)


def test_store_rejects_malformed_oversized_and_non_file_records(env):
    _crashed_intent(env, specs={"container": owned_spec()})
    store = FixtureStore(env.state)
    instance = read_instances(env, "D04-F-001-CODE")[0]
    path = store.instance_path(instance["instance_id"])
    path.write_text("{not json")
    path.chmod(0o600)
    with engine.single_runner(env.state):
        results = recovery_for(env).reconcile(operation_id="D04-F-001-CODE")
        assert any(result.code == "FIXTURE_RECORD_INVALID" for result in results)
    path.unlink()
    path.write_text("x" * ((1 << 20) + 1))
    path.chmod(0o600)
    with engine.single_runner(env.state):
        results = recovery_for(env).reconcile(operation_id="D04-F-001-CODE")
        assert any(result.code == "FIXTURE_RECORD_INVALID" for result in results)
    path.unlink()
    path.mkdir(mode=0o700)
    with engine.single_runner(env.state):
        results = recovery_for(env).reconcile(operation_id="D04-F-001-CODE")
        assert any(result.code == "FIXTURE_RECORD_INVALID" for result in results)


def test_store_rejects_wide_or_symlinked_storage_directories(env):
    _crashed_intent(env, specs={"container": owned_spec()})
    store = FixtureStore(env.state)
    store.operations.chmod(0o755)
    with pytest.raises(FixtureLifecycleError, match="FIXTURE_RECORD_INVALID"):
        with engine.single_runner(env.state):
            recovery_for(env).reconcile()
    store.operations.chmod(0o700)
    moved = env.tmp_path / "operations-moved"
    store.operations.rename(moved)
    store.operations.symlink_to(moved)
    with pytest.raises(FixtureLifecycleError, match="FIXTURE_RECORD_INVALID"):
        with engine.single_runner(env.state):
            recovery_for(env).reconcile()


def test_redacted_view_reports_missing_or_invalid_instance_evidence(env):
    with engine.single_runner(env.state):
        prepare(manager_for(env), env, specs={"container": owned_spec()})
    store = FixtureStore(env.state)
    instance = read_instances(env, "D04-F-001-CODE")[0]
    path = store.instance_path(instance["instance_id"])
    path.unlink()
    view = store.redacted_operation("D04-F-001-CODE")
    assert view["fixtures"][0]["error_code"] == "FIXTURE_RECORD_INVALID"
    instance["spec"] = None
    atomic_json(path, instance)
    view = store.redacted_operation("D04-F-001-CODE")
    assert view["fixtures"][0]["error_code"] == "FIXTURE_SPEC_INVALID"


def test_registry_missing_and_invalid_provider_lookups(env):
    registry = FixtureRegistry({"external": env.external})
    with pytest.raises(FixtureLifecycleError, match="FIXTURE_PROVIDER_UNAVAILABLE"):
        registry.provider_for("podman-compose")
    with pytest.raises(FixtureLifecycleError, match="FIXTURE_PROVIDER_UNAVAILABLE"):
        registry.provider_for(None)
    empty = FixtureRegistry({})
    assert empty.names() == ()
    with pytest.raises(FixtureLifecycleError):
        FixtureRegistry([])


def test_f06_provider_selection_is_pinned_per_operation(env):
    old = {"container": owned_spec()}
    replacement = {"alpha": external_spec("alpha", "ALPHA_URL")}
    with engine.single_runner(env.state):
        manager = manager_for(env)
        crash_writes(manager.store, instance_after=2)
        with pytest.raises(SimulatedCrash):
            prepare(manager, env, specs=old, operation_id="D04-F-001-CODE")
        del manager.store.write_instance, manager.store.write_operation
    with engine.single_runner(env.state):
        prepare(
            manager_for(env), env, specs=replacement,
            fixture_ids=("alpha",), operation_id="D04-F-002-CODE",
        )
        old_operation = read_operation(env, "D04-F-001-CODE")
        new_operation = read_operation(env, "D04-F-002-CODE")
        assert old_operation["phase"] == FixturePhase.CLEANED.value
        assert new_operation["phase"] == FixturePhase.READY.value
        assert env.compose.calls("destroy")[0][1] == "container"
        assert env.external.calls("provision")[0][1] == "alpha"
        assert read_instances(env, "D04-F-002-CODE")[0]["provider"] == "external"


# ---------------------------------------------------------------------------
# T1: caller-owned runner-lock authority
# ---------------------------------------------------------------------------


def _foreign_lock_holder(lock_path: Path) -> subprocess.Popen:
    script = (
        "import fcntl, os, sys, time\n"
        "fd = os.open(sys.argv[1], os.O_CREAT | os.O_RDWR, 0o600)\n"
        "fcntl.flock(fd, fcntl.LOCK_EX)\n"
        "print('ready', flush=True)\n"
        "time.sleep(60)\n"
    )
    process = subprocess.Popen(
        [sys.executable, "-c", script, str(lock_path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert process.stdout is not None
    assert select.select([process.stdout], [], [], 10)[0], "foreign holder did not acquire lock"
    assert process.stdout.readline().strip() == "ready"
    return process


def test_t1_foreign_process_lock_is_not_authority(env):
    env.state.mkdir()
    process = _foreign_lock_holder(env.state / "runner.lock")
    try:
        store = FixtureStore(env.state)
        with pytest.raises(FixtureLifecycleError, match="FIXTURE_LOCK_REQUIRED"):
            prepare(manager_for(env), env, specs={"alpha": external_spec()})
        with pytest.raises(FixtureLifecycleError, match="FIXTURE_LOCK_REQUIRED"):
            store.new_instance_id()
        with pytest.raises(FixtureLifecycleError, match="FIXTURE_LOCK_REQUIRED"):
            store.private_directory("D04-F-001-CODE", "0" * 32)
        with pytest.raises(FixtureLifecycleError, match="FIXTURE_LOCK_REQUIRED"):
            store.write_operation({})
        with pytest.raises(FixtureLifecycleError, match="FIXTURE_LOCK_REQUIRED"):
            store.write_instance({})
        with pytest.raises(FixtureLifecycleError, match="FIXTURE_LOCK_REQUIRED"):
            recovery_for(env).reconcile()
        assert env.ledger == []
        assert not (env.state / "fixtures").exists()
    finally:
        process.terminate()
        process.wait(timeout=10)


def test_t1_copied_context_in_another_thread_is_rejected(env):
    errors: list[BaseException] = []
    with engine.single_runner(env.state):
        def worker() -> None:
            try:
                prepare(manager_for(env), env, specs={"alpha": external_spec()})
            except BaseException as exc:  # noqa: BLE001 - collected for assertion
                errors.append(exc)

        thread = threading.Thread(target=worker)
        thread.start()
        thread.join(timeout=10)
        assert not thread.is_alive()
        assert len(errors) == 1
        assert isinstance(errors[0], FixtureLifecycleError)
        assert "FIXTURE_LOCK_REQUIRED" in str(errors[0])
        assert env.ledger == []


def test_t1_released_scope_and_replaced_lock_path_are_rejected(env):
    with engine.single_runner(env.state):
        session = prepare(manager_for(env), env, specs={"container": owned_spec()})
    before = _state_bytes(env.state)
    with pytest.raises(FixtureLifecycleError, match="FIXTURE_LOCK_REQUIRED"):
        session.run_workload(
            qualify=lambda connections: None, admit=lambda: None,
            launch=lambda: valid_identity(), quiesce=lambda identity, timeout: None,
            observe=lambda identity: "EXITED",
        )
    assert _state_bytes(env.state) == before
    assert env.compose.calls("destroy") == []

    with engine.single_runner(env.state):
        lock_path = env.state / "runner.lock"
        lock_path.unlink()
        descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(descriptor)
        calls_before = len(env.ledger)
        with pytest.raises(FixtureLifecycleError, match="FIXTURE_LOCK_REQUIRED"):
            prepare(manager_for(env), env, specs={"alpha": external_spec()}, operation_id="D04-F-002-CODE")
        assert len(env.ledger) == calls_before


def test_t1_closed_authority_descriptor_is_rejected(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    import fcntl

    descriptor = os.open(state / "runner.lock", os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    authority = runner_lock.acquire(state, descriptor)
    os.close(descriptor)
    try:
        with pytest.raises(runner_lock.RunnerLockError):
            runner_lock.require(state)
    finally:
        runner_lock.release(authority)


def test_t1_recorded_descriptor_must_hold_lease(env):
    with engine.single_runner(env.state):
        session = prepare(manager_for(env), env, specs={"container": owned_spec()})
        authority = runner_lock._authorities[runner_lock.canonical_state_dir(env.state)]
        fcntl.flock(authority.descriptor, fcntl.LOCK_UN)
        before = _state_bytes(env.state)
        calls = list(env.ledger)
        callbacks = []
        process = _foreign_lock_holder(env.state / "runner.lock")
        try:
            with pytest.raises(runner_lock.RunnerLockError):
                runner_lock.require(env.state)
            with pytest.raises(FixtureLifecycleError, match="FIXTURE_LOCK_REQUIRED"):
                prepare(manager_for(env), env, operation_id="D04-F-002-CODE",
                        specs={"alpha": external_spec()})
            with pytest.raises(FixtureLifecycleError, match="FIXTURE_LOCK_REQUIRED"):
                session.run_workload(
                    qualify=lambda _: callbacks.append("qualify"),
                    admit=lambda: callbacks.append("admit"),
                    launch=lambda: callbacks.append("launch"),
                    quiesce=lambda *_: callbacks.append("quiesce"),
                )
            assert _state_bytes(env.state) == before
            assert env.ledger == calls
            assert callbacks == []
        finally:
            process.terminate()
            process.wait(timeout=10)
        with pytest.raises(runner_lock.RunnerLockError):
            runner_lock.require(env.state)


def test_t1_probe_inode_and_close_faults_are_fixed(env, monkeypatch):
    with engine.single_runner(env.state):
        original_close = os.close
        closed = []

        def tracked(descriptor):
            closed.append(descriptor)
            return original_close(descriptor)

        monkeypatch.setattr(runner_lock.os, "close", tracked)
        runner_lock.require(env.state)
        assert len(closed) == 1
        monkeypatch.undo()
        decoy = env.state / "decoy"
        decoy.write_bytes(b"")
        original_open, original_close = os.open, os.close
        closed = []

        def swapped(path, flags, *args, **kwargs):
            if str(path) == str(env.state / "runner.lock") and not flags & os.O_CREAT:
                return original_open(decoy, flags, *args, **kwargs)
            return original_open(path, flags, *args, **kwargs)

        def tracked(descriptor):
            closed.append(descriptor)
            return original_close(descriptor)

        monkeypatch.setattr(runner_lock.os, "open", swapped)
        monkeypatch.setattr(runner_lock.os, "close", tracked)
        with pytest.raises(runner_lock.RunnerLockError):
            runner_lock.require(env.state)
        assert len(closed) == 1
        monkeypatch.undo()
        original_flock = fcntl.flock

        def broken_lock(descriptor, flags):
            if descriptor != runner_lock._authorities[
                runner_lock.canonical_state_dir(env.state)
            ].descriptor:
                raise OSError("synthetic probe failure")
            return original_flock(descriptor, flags)

        monkeypatch.setattr(runner_lock.fcntl, "flock", broken_lock)
        with pytest.raises(runner_lock.RunnerLockError) as caught:
            runner_lock.require(env.state)
        assert "synthetic" not in str(caught.value)
        monkeypatch.undo()

        def fail_close(descriptor):
            if os.readlink(f"/proc/self/fd/{descriptor}") == str(env.state / "runner.lock"):
                original_close(descriptor)
                raise OSError("synthetic probe close failure")
            return original_close(descriptor)

        monkeypatch.setattr(runner_lock.os, "close", fail_close)
        with pytest.raises(runner_lock.RunnerLockError) as caught:
            runner_lock.require(env.state)
        assert "synthetic" not in str(caught.value)
        monkeypatch.undo()


def test_export_subclass_snapshots_base_content(env):
    class MutableString(str):
        def __str__(self):
            return self.changed

        def __bool__(self):
            return False

    value = MutableString(SECRET)
    value.changed = "initial override"
    env.compose.connection_factory = lambda *_: FixtureConnection({"SERVICE_URL": value})
    with engine.single_runner(env.state):
        session = prepare(manager_for(env), env, specs={"container": owned_spec()})
        exported = session.connections[0].environment["SERVICE_URL"]
        assert type(exported) is str and exported == SECRET
        value.changed = "later override"
        assert session.connections[0].environment["SERVICE_URL"] == SECRET
        with pytest.raises(TypeError):
            session.connections[0].environment["SERVICE_URL"] = "replacement"
        seen = []
        session.run_workload(
            qualify=lambda connections: seen.append(connections[0].environment["SERVICE_URL"]),
            admit=lambda: None,
            launch=valid_identity,
            quiesce=lambda *_: None,
            observe=lambda *_: "EXITED",
        )
        assert len(seen) == 1 and type(seen[0]) is str and seen[0] == SECRET
        assert SECRET not in repr(read_operation(env, "D04-F-001-CODE"))
        assert SECRET not in repr(read_instances(env, "D04-F-001-CODE"))
        assert SECRET not in repr(session.redacted())


def test_export_subclass_empty_base_is_rejected(env):
    class MisleadingString(str):
        def __str__(self):
            return "nonempty override"

        def __bool__(self):
            return True

    env.compose.connection_factory = lambda *_: FixtureConnection({
        "SERVICE_URL": MisleadingString("")
    })
    with engine.single_runner(env.state):
        with pytest.raises(FixturePreparationError, match="FIXTURE_EXPORT_MISMATCH"):
            prepare(manager_for(env), env, specs={"container": owned_spec()})


def _fault_record_io(monkeypatch, path, fault):
    """Fault only the selected journal file, leaving lock and other I/O intact."""
    original_lstat = Path.lstat
    original_fstat, original_read, original_close = os.fstat, os.read, os.close
    calls = {"close": 0, "read": 0}

    def target(descriptor):
        try:
            return os.readlink(f"/proc/self/fd/{descriptor}") == str(path)
        except OSError:
            return False

    def lstat(self, *args, **kwargs):
        if self == path and fault == "lstat":
            raise OSError("synthetic record metadata failure")
        return original_lstat(self, *args, **kwargs)

    def fstat(descriptor):
        if target(descriptor) and fault == "fstat":
            raise OSError("synthetic record descriptor failure")
        return original_fstat(descriptor)

    def read(descriptor, count):
        if target(descriptor) and fault == "read":
            calls["read"] += 1
            if calls["read"] == 2:
                raise OSError("synthetic record read failure")
            return original_read(descriptor, min(count, 5))
        return original_read(descriptor, count)

    def close(descriptor):
        if target(descriptor):
            calls["close"] += 1
            original_close(descriptor)
            if fault == "close":
                raise OSError("synthetic record close failure")
            return None
        return original_close(descriptor)

    monkeypatch.setattr(Path, "lstat", lstat)
    monkeypatch.setattr(fixture_lifecycle.os, "fstat", fstat)
    monkeypatch.setattr(fixture_lifecycle.os, "read", read)
    monkeypatch.setattr(fixture_lifecycle.os, "close", close)
    return calls


@pytest.mark.parametrize("kind", ["operation", "instance"])
@pytest.mark.parametrize("fault", ["lstat", "fstat", "read", "close"])
def test_record_io_fault_is_fixed_for_direct_reader(env, monkeypatch, kind, fault):
    with engine.single_runner(env.state):
        prepare(manager_for(env), env)
        store = FixtureStore(env.state)
        operation = store.read_operation("D04-F-001-CODE")
        identifier = operation["operation_id"] if kind == "operation" else operation["instance_ids"][0]
        path = store.operation_path(identifier) if kind == "operation" else store.instance_path(identifier)
        read = store.read_operation if kind == "operation" else store.read_instance
        before = path.read_bytes()
        original_loads = fixture_lifecycle.json.loads
        parsed = []
        monkeypatch.setattr(fixture_lifecycle.json, "loads", lambda *args, **kwargs: (
            parsed.append(True), original_loads(*args, **kwargs)
        )[1])
        calls = _fault_record_io(monkeypatch, path, fault)
        with pytest.raises(FixtureRecordError) as caught:
            read(identifier)
        assert caught.value.code == "FIXTURE_RECORD_INVALID"
        assert "synthetic" not in str(caught.value)
        assert parsed == []
        assert calls["close"] == (0 if fault == "lstat" else 1)
        assert calls["read"] == (2 if fault == "read" else 0)
        monkeypatch.undo()
        assert path.read_bytes() == before


@pytest.mark.parametrize("mode", ["explicit", "scan"])
@pytest.mark.parametrize("fault", ["lstat", "fstat", "read", "close"])
def test_record_io_fault_quarantines_recovery(env, monkeypatch, mode, fault):
    with engine.single_runner(env.state):
        prepare(manager_for(env), env, specs={"alpha": external_spec()})
        prepare(manager_for(env), env, operation_id="D04-F-002-CODE",
                specs={"beta": external_spec("beta", "BETA_URL")}).abort()
        store = FixtureStore(env.state)
        target_path = store.instance_path(store.read_operation("D04-F-001-CODE")["instance_ids"][0])
        before = _state_bytes(env.state)
        ledger = list(env.ledger)
        calls = _fault_record_io(monkeypatch, target_path, fault)
        results = recovery_for(env).reconcile(**(
            {"operation_id": "D04-F-001-CODE"} if mode == "explicit" else {}
        ))
        assert any(result.code == "FIXTURE_RECORD_INVALID"
                   and result.phase == FixturePhase.UNCERTAIN.value for result in results)
        assert calls["close"] == (0 if fault == "lstat" else 1)
        assert env.ledger == ledger
        assert _state_bytes(env.state) == before
        unrelated = recovery_for(env).reconcile(operation_id="D04-F-002-CODE")[0]
        assert unrelated.cleaned
        assert env.ledger == ledger
        assert _state_bytes(env.state) == before
        monkeypatch.undo()


def test_record_validation_error_wins_over_close_failure(env, monkeypatch):
    with engine.single_runner(env.state):
        prepare(manager_for(env), env)
        store = FixtureStore(env.state)
        path = store.operation_path("D04-F-001-CODE")
        path.write_bytes(b"x" * (fixture_lifecycle._MAX_RECORD_BYTES + 1))
        original_close = os.close
        original_loads = fixture_lifecycle.json.loads
        parsed = []
        closes = []

        def fail_close(descriptor):
            if os.readlink(f"/proc/self/fd/{descriptor}") == str(path):
                closes.append(descriptor)
                original_close(descriptor)
                raise OSError("synthetic close failure")
            return original_close(descriptor)

        monkeypatch.setattr(fixture_lifecycle.os, "close", fail_close)
        monkeypatch.setattr(fixture_lifecycle.json, "loads", lambda *args, **kwargs: (
            parsed.append(True), original_loads(*args, **kwargs)
        )[1])
        with pytest.raises(FixtureRecordError) as caught:
            store.read_operation("D04-F-001-CODE")
        assert caught.value.code == "FIXTURE_RECORD_INVALID"
        assert caught.value.detail == "lifecycle record exceeds its size bound"
        assert len(closes) == 1 and parsed == []


def test_record_parent_metadata_fault_is_fixed(env, monkeypatch):
    with engine.single_runner(env.state):
        prepare(manager_for(env), env)
        store = FixtureStore(env.state)
        path = store.operation_path("D04-F-001-CODE")
        before = path.read_bytes()
        original_lstat = Path.lstat

        def fail_parent(self, *args, **kwargs):
            if self == path.parent:
                raise OSError("synthetic parent metadata failure")
            return original_lstat(self, *args, **kwargs)

        monkeypatch.setattr(Path, "lstat", fail_parent)
        with pytest.raises(FixtureRecordError) as caught:
            store.read_operation("D04-F-001-CODE")
        assert caught.value.code == "FIXTURE_RECORD_INVALID"
        assert "synthetic" not in str(caught.value)
        monkeypatch.undo()
        assert path.read_bytes() == before


# ---------------------------------------------------------------------------
# T2: one-shot freshly verified READY sessions
# ---------------------------------------------------------------------------


def _run_once(session) -> None:
    session.run_workload(
        qualify=lambda connections: None, admit=lambda: None,
        launch=lambda: valid_identity(), quiesce=lambda identity, timeout: None,
        observe=lambda identity: "EXITED",
    )


def test_t2_completed_and_repeated_sessions_are_rejected(env):
    with engine.single_runner(env.state):
        session = prepare(manager_for(env), env, specs={"container": owned_spec()})
        _run_once(session)
        before = _state_bytes(env.state)
        destroys = len(env.compose.calls("destroy"))
        callbacks: list[str] = []
        with pytest.raises(FixtureLifecycleError, match="FIXTURE_SESSION_STALE"):
            session.run_workload(
                qualify=lambda connections: callbacks.append("qualify"),
                admit=lambda: callbacks.append("admit"),
                launch=lambda: callbacks.append("launch"),
                quiesce=lambda identity, timeout: callbacks.append("quiesce"),
                observe=lambda identity: "EXITED",
            )
        with pytest.raises(FixtureLifecycleError, match="FIXTURE_SESSION_STALE"):
            session.abort()
        assert callbacks == []
        assert _state_bytes(env.state) == before
        assert len(env.compose.calls("destroy")) == destroys


def test_t2_aborted_session_and_fresh_recovery_are_rejected(env):
    with engine.single_runner(env.state):
        aborted = prepare(manager_for(env), env, specs={"container": owned_spec()})
        aborted.abort()
        with pytest.raises(FixtureLifecycleError, match="FIXTURE_SESSION_STALE"):
            aborted.run_workload(
                qualify=lambda connections: None, admit=lambda: None,
                launch=lambda: valid_identity(), quiesce=lambda identity, timeout: None,
                observe=lambda identity: "EXITED",
            )

    with engine.single_runner(env.state):
        recovered = prepare(
            manager_for(env), env, specs={"container": owned_spec()},
            operation_id="D04-F-002-CODE",
        )
        recovery_for(env).reconcile(operation_id="D04-F-002-CODE")
        before = _state_bytes(env.state)
        callbacks: list[str] = []
        with pytest.raises(FixtureLifecycleError, match="FIXTURE_SESSION_STALE"):
            recovered.run_workload(
                qualify=lambda connections: callbacks.append("qualify"),
                admit=lambda: callbacks.append("admit"),
                launch=lambda: callbacks.append("launch"),
                quiesce=lambda identity, timeout: callbacks.append("quiesce"),
                observe=lambda identity: "EXITED",
            )
        assert callbacks == []
        assert _state_bytes(env.state) == before


def test_t2_changed_ready_evidence_and_reentrant_call_are_rejected(env):
    with engine.single_runner(env.state):
        session = prepare(manager_for(env), env, specs={"container": owned_spec()})
        store = FixtureStore(env.state)
        operation = store.read_operation("D04-F-001-CODE")
        instance = store.read_instance(operation["instance_ids"][0])
        instance["handle"]["resource_ids"] = ["replacement-resource"]
        store.write_instance(instance)
        before = _state_bytes(env.state)
        with pytest.raises(FixtureLifecycleError, match="FIXTURE_SESSION_STALE"):
            _run_once(session)
        assert _state_bytes(env.state) == before
        assert env.compose.calls("destroy") == []

    with engine.single_runner(env.state):
        session = prepare(
            manager_for(env), env, specs={"container": owned_spec()},
            operation_id="D04-F-002-CODE",
        )
        inner: list[str] = []

        def qualify(connections):
            with pytest.raises(FixtureLifecycleError, match="FIXTURE_SESSION_STALE"):
                session.run_workload(
                    qualify=lambda _connections: inner.append("inner-qualify"),
                    admit=lambda: inner.append("inner-admit"),
                    launch=lambda: inner.append("inner-launch"),
                    quiesce=lambda identity, timeout: None,
                    observe=lambda identity: "EXITED",
                )

        session.run_workload(
            qualify=qualify,
            admit=lambda: inner.append("admit"),
            launch=lambda: (inner.append("launch"), valid_identity())[1],
            quiesce=lambda identity, timeout: inner.append("quiesce"),
            observe=lambda identity: "EXITED",
        )
        assert inner == ["admit", "launch", "quiesce"]
        assert session.redacted()["phase"] == FixturePhase.CLEANED.value


# ---------------------------------------------------------------------------
# T3: qualification is preparation, never admission or budget
# ---------------------------------------------------------------------------


def test_t3_qualification_interrupt_cleans_before_propagating(env):
    specs = {"container": owned_spec(), "alpha": external_spec()}
    with engine.single_runner(env.state):
        session = prepare(manager_for(env), env, fixture_ids=("container", "alpha"), specs=specs)
        state_file = env.state / "state.json"
        atomic_json(state_file, {"step_attempt_counts": {"code": 2}})
        before = state_file.read_bytes()
        calls: list[str] = []

        def qualify(_connections):
            raise KeyboardInterrupt()

        with pytest.raises(KeyboardInterrupt):
            session.run_workload(
                qualify=qualify,
                admit=lambda: calls.append("admit"),
                launch=lambda: calls.append("launch"),
                quiesce=lambda identity, timeout: None,
                observe=lambda identity: "EXITED",
            )
        assert calls == []
        assert state_file.read_bytes() == before
        assert len(env.compose.calls("destroy")) == 1
        assert env.external.calls("destroy") == []
        operation = read_operation(env, "D04-F-001-CODE")
        assert operation["error"]["code"] == "FIXTURE_INTERRUPTED"
        assert operation["phase"] == FixturePhase.CLEANED.value


# ---------------------------------------------------------------------------
# T4: strict non-secret process identity binding
# ---------------------------------------------------------------------------


INVALID_LAUNCH_IDENTITIES = [
    ("extra-field", {**valid_identity(), "sentinel": SECRET}),
    ("missing-field", {"pid": 1, "boot_id": BOOT_ID}),
    ("none", None),
    ("boolean-pid", {**valid_identity(), "pid": True}),
    ("string-pid", {**valid_identity(), "pid": "1"}),
    ("noncanonical-boot", {**valid_identity(), "boot_id": BOOT_ID.upper()}),
    ("zero-ticks", {**valid_identity(), "start_ticks": "0"}),
    ("negative-ticks", {**valid_identity(), "start_ticks": "-1"}),
    ("non-string-ticks", {**valid_identity(), "start_ticks": 77}),
    ("opaque-object", object()),
]


@pytest.mark.parametrize("label, returned", INVALID_LAUNCH_IDENTITIES, ids=[item[0] for item in INVALID_LAUNCH_IDENTITIES])
def test_t4_invalid_launch_identity_retains_owned_resources(env, label, returned):
    with engine.single_runner(env.state):
        session = prepare(manager_for(env), env, specs={"container": owned_spec()})
        quiesced: list[object] = []
        with pytest.raises(FixtureExecutionError, match="FIXTURE_PROCESS_IDENTITY_INVALID") as captured:
            session.run_workload(
                qualify=lambda connections: None,
                admit=lambda: None,
                launch=lambda: returned,
                quiesce=lambda identity, timeout: quiesced.append(identity),
                observe=lambda identity: "EXITED",
            )
        assert quiesced == []
        assert env.compose.calls("destroy") == []
        assert env.compose.calls("inspect") == []
        operation = read_operation(env, "D04-F-001-CODE")
        assert operation["phase"] == FixturePhase.UNCERTAIN.value
        assert operation["error"]["code"] == "FIXTURE_PROCESS_IDENTITY_INVALID"
        assert operation["workload"] == {"launched": False, "process": None}
        assert SECRET not in str(captured.value)
        assert SECRET.encode() not in _state_bytes(env.state)


def test_t4_launch_exception_never_serializes_or_trusts_text(env):
    with engine.single_runner(env.state):
        session = prepare(manager_for(env), env, specs={"container": owned_spec()})

        def launch():
            raise RuntimeError("launch failed with " + SECRET)

        quiesced: list[object] = []
        with pytest.raises(FixtureExecutionError, match="FIXTURE_WORKLOAD_LAUNCH_FAILED") as captured:
            session.run_workload(
                qualify=lambda connections: None, admit=lambda: None, launch=launch,
                quiesce=lambda identity, timeout: quiesced.append(identity),
                observe=lambda identity: "EXITED",
            )
        assert quiesced == []
        assert env.compose.calls("destroy") == []
        assert SECRET not in str(captured.value)
        assert SECRET not in repr(captured.value)
        assert SECRET.encode() not in _state_bytes(env.state)
        operation = read_operation(env, "D04-F-001-CODE")
        assert operation["phase"] == FixturePhase.UNCERTAIN.value
        assert operation["error"]["code"] == "FIXTURE_WORKLOAD_LAUNCH_FAILED"


def test_t4_valid_identity_round_trips_through_fresh_recovery(env):
    identity = valid_identity(4321, "12345")
    with engine.single_runner(env.state):
        manager = manager_for(env)
        crash_writes(manager.store, operation_after_phase=FixturePhase.ACTIVE.value)
        session = prepare(manager, env, specs={"container": owned_spec()})
        with pytest.raises(SimulatedCrash):
            session.run_workload(
                qualify=lambda connections: None, admit=lambda: None,
                launch=lambda: identity, quiesce=lambda observed, timeout: None,
                observe=lambda observed: "EXITED",
            )
        del manager.store.write_instance, manager.store.write_operation
        operation = read_operation(env, "D04-F-001-CODE")
        assert operation["phase"] == FixturePhase.ACTIVE.value
        assert operation["workload"] == {"launched": True, "process": identity}
    with engine.single_runner(env.state):
        results = recovery_for(env, observe=lambda observed: "ACTIVE").reconcile(
            operation_id="D04-F-001-CODE"
        )
        assert not results[0].cleaned
        assert results[0].code == "FIXTURE_WORKLOAD_ACTIVE"
        assert env.compose.calls("destroy") == []
    with engine.single_runner(env.state):
        results = recovery_for(env, observe=lambda observed: "EXITED").reconcile(
            operation_id="D04-F-001-CODE"
        )
        assert results[0].cleaned
        assert read_operation(env, "D04-F-001-CODE")["workload"]["process"] == identity
        assert len(env.compose.calls("destroy")) == 1


def test_t4_malformed_historical_process_evidence_is_uncertain_without_effects(env):
    with engine.single_runner(env.state):
        prepare(manager_for(env), env, specs={"container": owned_spec()})
        store = FixtureStore(env.state)
        operation = store.read_operation("D04-F-001-CODE")
        operation["workload"] = {"launched": True, "process": {"pid": 99}}
        path = store.operation_path("D04-F-001-CODE")
        atomic_json(path, operation)
        before = path.read_bytes()
        calls_before = len(env.ledger)
        results = recovery_for(env).reconcile(operation_id="D04-F-001-CODE")
        assert results[0].code == "FIXTURE_RECORD_INVALID"
        assert not results[0].cleaned
        assert len(env.ledger) == calls_before
        assert path.read_bytes() == before


# ---------------------------------------------------------------------------
# T5: quiescence never substitutes or guesses the process identity
# ---------------------------------------------------------------------------


def test_t5_quiesce_return_is_not_process_evidence(env):
    original = valid_identity(111, "11")
    unrelated = valid_identity(222, "22")
    with engine.single_runner(env.state):
        session = prepare(manager_for(env), env, specs={"container": owned_spec()})
        with pytest.raises(FixtureExecutionError, match="FIXTURE_WORKLOAD_ACTIVE"):
            session.run_workload(
                qualify=lambda connections: None, admit=lambda: None,
                launch=lambda: original,
                quiesce=lambda identity, timeout: unrelated,
                observe=lambda identity: "EXITED" if identity == unrelated else "ACTIVE",
            )
        assert env.compose.calls("destroy") == []
        operation = read_operation(env, "D04-F-001-CODE")
        assert operation["phase"] == FixturePhase.UNCERTAIN.value
        assert operation["error"]["code"] == "FIXTURE_WORKLOAD_ACTIVE"
        assert operation["workload"]["process"] == original


@pytest.mark.parametrize("phase", [FixturePhase.ACTIVE.value, FixturePhase.CLEANUP_PENDING.value])
def test_t5_recovery_probes_original_identity_after_substituted_quiesce(env, phase):
    original = valid_identity(111, "11")
    unrelated = valid_identity(222, "22")
    with engine.single_runner(env.state):
        prepare(manager_for(env), env, specs={"container": owned_spec()})
        store = FixtureStore(env.state)
        operation = store.read_operation("D04-F-001-CODE")
        operation["phase"] = phase
        operation["workload"] = {"launched": True, "process": original}
        store.write_operation(operation)
        results = recovery_for(
            env, observe=lambda identity: "EXITED" if identity == unrelated else "ACTIVE"
        ).reconcile(
            operation_id="D04-F-001-CODE",
            quiesce=lambda identity, timeout: unrelated,
        )
        assert not results[0].cleaned
        assert results[0].code == "FIXTURE_WORKLOAD_ACTIVE"
        assert env.compose.calls("destroy") == []
        assert read_operation(env, "D04-F-001-CODE")["workload"]["process"] == original


def test_t5_missing_original_identity_forbids_cleanup(env):
    with engine.single_runner(env.state):
        prepare(manager_for(env), env, specs={"container": owned_spec()})
        store = FixtureStore(env.state)
        operation = store.read_operation("D04-F-001-CODE")
        operation["phase"] = FixturePhase.ACTIVE.value
        operation["workload"] = {"launched": True, "process": None}
        store.write_operation(operation)
        results = recovery_for(env).reconcile(operation_id="D04-F-001-CODE")
        assert results[0].code == "FIXTURE_RECORD_INVALID"
        assert env.compose.calls("destroy") == []


def test_t5_exited_original_cleans_in_reverse_order_after_original_context_inspect(env):
    identity = valid_identity(333, "33")
    with engine.single_runner(env.state):
        session = prepare(manager_for(env), env, fixture_ids=("container", "second"), specs=_owned_two(env))
        session.run_workload(
            qualify=lambda connections: None, admit=lambda: None,
            launch=lambda: identity, quiesce=lambda observed, timeout: None,
            observe=lambda observed: "EXITED",
        )
        inspected = [call[2] for call in env.compose.calls("inspect")]
        destroyed = [call[2] for call in env.compose.calls("destroy")]
        assert inspected[0::2] == destroyed
        assert len(destroyed) == 2
        assert destroyed[0] != destroyed[1]


# ---------------------------------------------------------------------------
# T6: fixed safe error codes and abort API
# ---------------------------------------------------------------------------


def test_t6_abort_rejects_caller_codes_before_writes(env):
    with engine.single_runner(env.state):
        session = prepare(manager_for(env), env, specs={"container": owned_spec()})
        before = _state_bytes(env.state)
        calls_before = len(env.ledger)
        with pytest.raises(TypeError):
            session.abort(code="FIXTURE_SENTINEL")  # type: ignore[call-arg]
        assert _state_bytes(env.state) == before
        assert len(env.ledger) == calls_before
        session.abort()
        operation = read_operation(env, "D04-F-001-CODE")
        assert operation["error"]["code"] == "FIXTURE_OPERATION_ABORTED"
        assert operation["phase"] == FixturePhase.CLEANED.value


def test_t6_unknown_persisted_error_code_is_malformed_evidence(env):
    with engine.single_runner(env.state):
        prepare(manager_for(env), env, specs={"container": owned_spec()})
        store = FixtureStore(env.state)
        operation = store.read_operation("D04-F-001-CODE")
        operation["error"] = {"code": "FIXTURE_SENTINEL", "phase": FixturePhase.READY.value}
        path = store.operation_path("D04-F-001-CODE")
        atomic_json(path, operation)
        before = path.read_bytes()
        calls_before = len(env.ledger)
        with pytest.raises(FixtureLifecycleError, match="FIXTURE_RECORD_INVALID"):
            store.redacted_operation("D04-F-001-CODE")
        results = recovery_for(env).reconcile(operation_id="D04-F-001-CODE")
        assert results[0].code == "FIXTURE_RECORD_INVALID"
        assert len(env.ledger) == calls_before
        assert path.read_bytes() == before


# ---------------------------------------------------------------------------
# T7: real Linux process identity and post-write crash recovery
# ---------------------------------------------------------------------------


def test_t7_real_process_identity_survives_until_confirmed_exit(env):
    from codegrinder.recovery import process_identity

    process = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        start_new_session=True,
    )
    try:
        identity = process_identity(process.pid)
        assert identity["boot_id"] and identity["start_ticks"]
        with engine.single_runner(env.state):
            manager = manager_for(env)
            crash_writes(manager.store, operation_after_phase=FixturePhase.ACTIVE.value)
            session = prepare(manager, env, specs={"container": owned_spec()})
            with pytest.raises(SimulatedCrash):
                session.run_workload(
                    qualify=lambda connections: None, admit=lambda: None,
                    launch=lambda: identity, quiesce=lambda observed, timeout: None,
                    observe=lambda observed: "EXITED",
                )
            del manager.store.write_instance, manager.store.write_operation
            operation = read_operation(env, "D04-F-001-CODE")
            assert operation["phase"] == FixturePhase.ACTIVE.value
            assert operation["workload"]["process"] == identity
        with engine.single_runner(env.state):
            results = recovery_for(env).reconcile(operation_id="D04-F-001-CODE")
            assert not results[0].cleaned
            assert results[0].code == "FIXTURE_WORKLOAD_ACTIVE"
            assert env.compose.calls("destroy") == []
    finally:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait(timeout=10)
    with engine.single_runner(env.state):
        results = recovery_for(env).reconcile(operation_id="D04-F-001-CODE")
        assert results[0].cleaned
        assert len(env.compose.calls("destroy")) == 1
    with engine.single_runner(env.state):
        results = recovery_for(env).reconcile(operation_id="D04-F-001-CODE")
        assert results[0].cleaned
        assert len(env.compose.calls("destroy")) == 1


@pytest.mark.parametrize("instance_phase", [FixturePhase.PROVISIONED.value, FixturePhase.READY.value])
def test_t7_crash_after_instance_phase_recovers_from_pinned_records(env, instance_phase):
    with engine.single_runner(env.state):
        manager = manager_for(env)
        crash_writes(manager.store, instance_after_phase=instance_phase)
        with pytest.raises(SimulatedCrash):
            prepare(manager, env, specs={"container": owned_spec()})
        del manager.store.write_instance, manager.store.write_operation
        instance = read_instances(env, "D04-F-001-CODE")[0]
        assert instance["phase"] == instance_phase
    with engine.single_runner(env.state):
        results = recovery_for(env).reconcile(operation_id="D04-F-001-CODE")
        assert results[0].cleaned
        assert len(env.compose.calls("provision")) == 1
        assert len(env.compose.calls("inspect")) == 2
        assert len(env.compose.calls("destroy")) == 1
        assert read_instances(env, "D04-F-001-CODE")[0]["phase"] == FixturePhase.CLEANED.value


@pytest.mark.parametrize("operation_phase", [FixturePhase.QUIESCING.value, FixturePhase.CLEANUP_PENDING.value])
def test_t7_crash_after_operation_phase_recovers_without_replay(env, operation_phase):
    identity = valid_identity(777, "777")
    with engine.single_runner(env.state):
        manager = manager_for(env)
        crash_writes(manager.store, operation_after_phase=operation_phase)
        session = prepare(manager, env, specs={"container": owned_spec()})
        with pytest.raises(SimulatedCrash):
            session.run_workload(
                qualify=lambda connections: None, admit=lambda: None,
                launch=lambda: identity, quiesce=lambda observed, timeout: None,
                observe=lambda observed: "EXITED",
            )
        del manager.store.write_instance, manager.store.write_operation
        operation = read_operation(env, "D04-F-001-CODE")
        assert operation["phase"] == operation_phase
        assert operation["workload"]["process"] == identity
        assert len(env.compose.calls("provision")) == 1
    with engine.single_runner(env.state):
        results = recovery_for(env, observe=lambda observed: "EXITED").reconcile(
            operation_id="D04-F-001-CODE"
        )
        assert results[0].cleaned
        assert len(env.compose.calls("provision")) == 1
        assert len(env.compose.calls("destroy")) == 1
        assert read_operation(env, "D04-F-001-CODE")["phase"] == FixturePhase.CLEANED.value


# ---------------------------------------------------------------------------
# A1: canonical record identity and displacement quarantine
# ---------------------------------------------------------------------------


def test_a1_misplaced_operation_is_quarantined_without_effects(env):
    with engine.single_runner(env.state):
        prepare(
            manager_for(env), env, specs={"alpha": external_spec()},
            operation_id="D04-G-001-VERIFY", pr_id="D04-G", stage="VERIFY",
        )
        prepare(
            manager_for(env), env, specs={"container": owned_spec()},
            operation_id="D04-F-001-CODE", pr_id="D04-F", stage="CODE",
        )
        owned_operation = read_operation(env, "D04-F-001-CODE")
        owned_instance_ids = list(owned_operation["instance_ids"])
    store = FixtureStore(env.state)
    source = store.operation_path("D04-F-001-CODE")
    target = store.operation_path("D04-F-002-CODE")
    source.rename(target)
    target_bytes = target.read_bytes()
    assert store.read_operation("D04-F-001-CODE") is None
    with pytest.raises(FixtureLifecycleError, match="FIXTURE_RECORD_INVALID"):
        store.read_operation("D04-F-002-CODE")
    with pytest.raises(FixtureLifecycleError, match="FIXTURE_RECORD_INVALID"):
        store.redacted_operation("D04-F-002-CODE")
    calls_before = len(env.ledger)
    with engine.single_runner(env.state):
        explicit = recovery_for(env).reconcile(operation_id="D04-F-001-CODE")
        assert explicit[0].code == "FIXTURE_RECORD_INVALID"
        assert not explicit[0].cleaned
        explicit_target = recovery_for(env).reconcile(operation_id="D04-F-002-CODE")
        assert explicit_target[0].code == "FIXTURE_RECORD_INVALID"
        assert target.read_bytes() == target_bytes
        assert env.ledger[calls_before:] == []
        results = recovery_for(env).reconcile()
    by_id = {result.operation_id: result for result in results}
    assert by_id["D04-F-001-CODE"].code == "FIXTURE_RECORD_INVALID"
    assert not by_id["D04-F-001-CODE"].cleaned
    assert set(by_id["D04-F-001-CODE"].retained_instance_ids) == set(owned_instance_ids)
    assert by_id["D04-G-001-VERIFY"].cleaned
    assert target.read_bytes() == target_bytes
    assert env.compose.calls("inspect") == []
    assert env.compose.calls("destroy") == []
    assert all((store.private / instance_id).is_dir() for instance_id in owned_instance_ids)
    assert read_operation(env, "D04-G-001-VERIFY")["phase"] == FixturePhase.CLEANED.value


def test_a1_duplicate_operation_claim_is_quarantined_without_effects(env):
    with engine.single_runner(env.state):
        prepare(manager_for(env), env, specs={"container": owned_spec()})
        operation = read_operation(env, "D04-F-001-CODE")
        instance_ids = list(operation["instance_ids"])
    store = FixtureStore(env.state)
    canonical = store.operation_path("D04-F-001-CODE")
    duplicate = store.operation_path("D04-F-002-CODE")
    duplicate.write_bytes(canonical.read_bytes())
    duplicate.chmod(0o600)
    canonical_bytes = canonical.read_bytes()
    duplicate_bytes = duplicate.read_bytes()
    calls_before = len(env.ledger)
    with engine.single_runner(env.state):
        explicit = recovery_for(env).reconcile(operation_id="D04-F-001-CODE")
        assert explicit[0].code == "FIXTURE_RECORD_INVALID"
        assert not explicit[0].cleaned
        results = recovery_for(env).reconcile()
    affected = [result for result in results if result.operation_id == "D04-F-001-CODE"]
    assert len(affected) == 1
    assert affected[0].code == "FIXTURE_RECORD_INVALID"
    assert not affected[0].cleaned
    assert set(affected[0].retained_instance_ids) == set(instance_ids)
    assert canonical.read_bytes() == canonical_bytes
    assert duplicate.read_bytes() == duplicate_bytes
    assert len(env.ledger) == calls_before
    assert env.compose.calls("inspect") == []
    assert env.compose.calls("destroy") == []


def test_a1_misplaced_instance_quarantines_its_operation_without_effects(env):
    with engine.single_runner(env.state):
        prepare(manager_for(env), env, specs={"container": owned_spec()})
        operation = read_operation(env, "D04-F-001-CODE")
        instance_id = operation["instance_ids"][0]
    store = FixtureStore(env.state)
    original = store.instance_path(instance_id)
    displaced_id = "f" * 32
    displaced = store.instance_path(displaced_id)
    original.rename(displaced)
    displaced_bytes = displaced.read_bytes()
    assert store.read_instance(instance_id) is None
    with pytest.raises(FixtureLifecycleError, match="FIXTURE_RECORD_INVALID"):
        store.read_instance(displaced_id)
    view = store.redacted_operation("D04-F-001-CODE")
    assert view["fixtures"][0]["error_code"] == "FIXTURE_RECORD_INVALID"
    calls_before = len(env.ledger)
    with engine.single_runner(env.state):
        results = recovery_for(env).reconcile(operation_id="D04-F-001-CODE")
        full_scan = recovery_for(env).reconcile()
    assert results[0].code == "FIXTURE_RECORD_INVALID"
    assert not results[0].cleaned
    assert instance_id in results[0].retained_instance_ids
    assert any(result.operation_id == "D04-F-001-CODE" for result in full_scan)
    assert displaced.read_bytes() == displaced_bytes
    assert len(env.ledger) == calls_before
    assert env.compose.calls("inspect") == []
    assert env.compose.calls("destroy") == []


def test_a1_duplicate_instance_claim_is_quarantined_without_effects(env):
    with engine.single_runner(env.state):
        prepare(manager_for(env), env, specs={"container": owned_spec()})
        operation = read_operation(env, "D04-F-001-CODE")
        instance_id = operation["instance_ids"][0]
    store = FixtureStore(env.state)
    canonical = store.instance_path(instance_id)
    duplicate = store.instance_path("e" * 32)
    duplicate.write_bytes(canonical.read_bytes())
    duplicate.chmod(0o600)
    canonical_bytes = canonical.read_bytes()
    duplicate_bytes = duplicate.read_bytes()
    calls_before = len(env.ledger)
    with engine.single_runner(env.state):
        explicit = recovery_for(env).reconcile(operation_id="D04-F-001-CODE")
        assert explicit[0].code == "FIXTURE_RECORD_INVALID"
        results = recovery_for(env).reconcile()
    affected = [result for result in results if result.operation_id == "D04-F-001-CODE"]
    assert len(affected) == 1
    assert affected[0].code == "FIXTURE_RECORD_INVALID"
    assert instance_id in affected[0].retained_instance_ids
    assert canonical.read_bytes() == canonical_bytes
    assert duplicate.read_bytes() == duplicate_bytes
    assert len(env.ledger) == calls_before
    assert env.compose.calls("inspect") == []
    assert env.compose.calls("destroy") == []


def test_a1_overwritten_operation_leaves_instances_orphaned_without_effects(env):
    with engine.single_runner(env.state):
        prepare(manager_for(env), env, specs={"container": owned_spec()})
        operation = read_operation(env, "D04-F-001-CODE")
        instance_id = operation["instance_ids"][0]
    store = FixtureStore(env.state)
    operation_path = store.operation_path("D04-F-001-CODE")
    atomic_json(operation_path, {"schema": SCHEMA})
    operation_bytes = operation_path.read_bytes()
    instance_path = store.instance_path(instance_id)
    instance_bytes = instance_path.read_bytes()
    calls_before = len(env.ledger)
    with engine.single_runner(env.state):
        explicit = recovery_for(env).reconcile(operation_id="D04-F-001-CODE")
        assert explicit[0].code == "FIXTURE_RECORD_INVALID"
        results = recovery_for(env).reconcile()
    orphan = [result for result in results if result.operation_id == "D04-F-001-CODE"]
    assert any(result.code == "FIXTURE_RECORD_INVALID" for result in orphan)
    assert any(instance_id in result.retained_instance_ids for result in orphan)
    assert operation_path.read_bytes() == operation_bytes
    assert instance_path.read_bytes() == instance_bytes
    assert len(env.ledger) == calls_before
    assert env.compose.calls("inspect") == []
    assert env.compose.calls("destroy") == []


# ---------------------------------------------------------------------------
# A2: workload flag, process identity and operation phase consistency
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("phase, workload", [
    (FixturePhase.READY.value, {"launched": False, "process": valid_identity()}),
    (FixturePhase.CLEANUP_PENDING.value, {"launched": False, "process": valid_identity()}),
    (FixturePhase.LAUNCHING.value, {"launched": True, "process": valid_identity()}),
    (FixturePhase.ACTIVE.value, {"launched": False, "process": None}),
    (FixturePhase.QUIESCING.value, {"launched": False, "process": None}),
    (FixturePhase.PROVISIONING.value, {"launched": False, "process": None}),
    (FixturePhase.PROVISIONED.value, {"launched": False, "process": None}),
])
def test_a2_inconsistent_workload_evidence_is_uncertain_without_effects(env, phase, workload):
    with engine.single_runner(env.state):
        prepare(manager_for(env), env, specs={"container": owned_spec()})
    store = FixtureStore(env.state)
    operation = store.read_operation("D04-F-001-CODE")
    operation["phase"] = phase
    operation["workload"] = workload
    path = store.operation_path("D04-F-001-CODE")
    atomic_json(path, operation)
    before = path.read_bytes()
    observed: list[object] = []
    calls_before = len(env.ledger)
    with engine.single_runner(env.state):
        results = recovery_for(env, observe=lambda identity: observed.append(identity) or "EXITED").reconcile(
            operation_id="D04-F-001-CODE"
        )
    assert results[0].code == "FIXTURE_RECORD_INVALID"
    assert not results[0].cleaned
    assert path.read_bytes() == before
    assert observed == []
    assert len(env.ledger) == calls_before
    assert env.compose.calls("inspect") == []
    assert env.compose.calls("destroy") == []


def test_a2_valid_launching_prebinding_is_retained_without_replay(env):
    with engine.single_runner(env.state):
        prepare(manager_for(env), env, specs={"container": owned_spec()})
    store = FixtureStore(env.state)
    operation = store.read_operation("D04-F-001-CODE")
    operation["phase"] = FixturePhase.LAUNCHING.value
    operation["workload"] = {"launched": False, "process": None}
    path = store.operation_path("D04-F-001-CODE")
    atomic_json(path, operation)
    before = path.read_bytes()
    observed: list[object] = []
    calls_before = len(env.ledger)
    with engine.single_runner(env.state):
        results = recovery_for(env, observe=lambda identity: observed.append(identity) or "EXITED").reconcile(
            operation_id="D04-F-001-CODE"
        )
    assert results[0].code == "FIXTURE_WORKLOAD_UNKNOWN"
    assert results[0].phase == FixturePhase.LAUNCHING.value
    assert not results[0].cleaned
    assert path.read_bytes() == before
    assert observed == []
    assert len(env.ledger) == calls_before
    assert env.compose.calls("inspect") == []
    assert env.compose.calls("destroy") == []


# ---------------------------------------------------------------------------
# A3: finite cleanup evidence and redacted safety
# ---------------------------------------------------------------------------


def test_a3_owned_cleanup_combinations_round_trip_in_allowed_phases(env):
    operation, record = valid_records(env)
    store = FixtureStore(env.state)
    combinations = [
        (FixturePhase.CLEANUP_PENDING.value, None),
        (FixturePhase.CLEANUP_PENDING.value, {"kind": "OWNED", "destroyed": False, "disposition": "ABSENT"}),
        (FixturePhase.CLEANUP_PENDING.value, {"kind": "OWNED", "destroyed": True, "disposition": "DESTROYED"}),
        (FixturePhase.CLEANED.value, {"kind": "OWNED", "destroyed": False, "disposition": "ABSENT"}),
        (FixturePhase.CLEANED.value, {"kind": "OWNED", "destroyed": True, "disposition": "DESTROYED"}),
    ]
    for phase, cleanup in combinations:
        candidate = copy.deepcopy(record)
        candidate["phase"] = phase
        candidate["cleanup"] = copy.deepcopy(cleanup)
        pinned = _validate_instance(
            candidate, expected_operation_id=operation["operation_id"],
            store=store, operation=operation,
        )
        assert pinned.record["phase"] == phase


def test_a3_external_cleanup_combinations_round_trip_in_allowed_phases(env):
    with engine.single_runner(env.state):
        prepare(manager_for(env), env, specs={"alpha": external_spec()})
    store = FixtureStore(env.state)
    operation = store.read_operation("D04-F-001-CODE")
    record = read_instances(env, "D04-F-001-CODE")[0]
    combinations = [
        (FixturePhase.CLEANUP_PENDING.value, None),
        (FixturePhase.CLEANUP_PENDING.value, {
            "kind": "EXTERNAL", "destroyed": False, "disposition": "BORROWED_RELEASED",
        }),
        (FixturePhase.CLEANED.value, {
            "kind": "EXTERNAL", "destroyed": False, "disposition": "BORROWED_RELEASED",
        }),
    ]
    for phase, cleanup in combinations:
        candidate = copy.deepcopy(record)
        candidate["phase"] = phase
        candidate["cleanup"] = copy.deepcopy(cleanup)
        _validate_instance(
            candidate, expected_operation_id=operation["operation_id"],
            store=store, operation=operation,
        )


@pytest.mark.parametrize("phase, cleanup", [
    (FixturePhase.CLEANUP_PENDING.value, {
        "kind": "OWNED", "destroyed": True, "disposition": "FORGED-CLEANUP-TEXT",
    }),
    (FixturePhase.CLEANED.value, {
        "kind": "EXTERNAL", "destroyed": False, "disposition": "BORROWED_RELEASED",
    }),
    (FixturePhase.CLEANED.value, {
        "kind": "OWNED", "destroyed": False, "disposition": "DESTROYED",
    }),
    (FixturePhase.READY.value, {
        "kind": "OWNED", "destroyed": False, "disposition": "ABSENT",
    }),
    (FixturePhase.CLEANED.value, None),
])
def test_a3_malformed_cleanup_evidence_is_rejected(env, phase, cleanup):
    operation, record = valid_records(env)
    candidate = copy.deepcopy(record)
    candidate["phase"] = phase
    candidate["cleanup"] = copy.deepcopy(cleanup)
    with pytest.raises(FixtureLifecycleError, match="FIXTURE_RECORD_INVALID"):
        _validate_instance(
            candidate, expected_operation_id=operation["operation_id"],
            store=FixtureStore(env.state), operation=operation,
        )


def test_a3_forged_cleanup_text_never_reaches_redacted_output_or_recovery(env):
    sentinel = "forged-" + "cleanup-" + "text"
    with engine.single_runner(env.state):
        prepare(manager_for(env), env, specs={"container": owned_spec()})
    store = FixtureStore(env.state)
    operation = store.read_operation("D04-F-001-CODE")
    instance_id = operation["instance_ids"][0]
    record = store.read_instance(instance_id)
    record["phase"] = FixturePhase.CLEANUP_PENDING.value
    record["cleanup"] = {"kind": "OWNED", "destroyed": True, "disposition": sentinel}
    path = store.instance_path(instance_id)
    atomic_json(path, record)
    before = path.read_bytes()
    view = store.redacted_operation("D04-F-001-CODE")
    assert sentinel not in json.dumps(view)
    assert view["fixtures"][0]["error_code"] == "FIXTURE_RECORD_INVALID"
    assert view["fixtures"][0].get("cleanup") is None
    calls_before = len(env.ledger)
    with engine.single_runner(env.state):
        results = recovery_for(env).reconcile(operation_id="D04-F-001-CODE")
    assert results[0].code == "FIXTURE_RECORD_INVALID"
    assert not results[0].cleaned
    assert path.read_bytes() == before
    assert len(env.ledger) == calls_before
    assert env.compose.calls("inspect") == []
    assert env.compose.calls("destroy") == []


# ---------------------------------------------------------------------------
# A4: scratch removal is part of durable cleanup
# ---------------------------------------------------------------------------


def _scratch_file(env, instance_id: str) -> Path:
    path = FixtureStore(env.state).private / instance_id / "leftover.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("scratch")
    return path


def test_a4_absent_owned_scratch_failure_is_pending_and_retries_without_destroy(env, monkeypatch):
    with engine.single_runner(env.state):
        session = prepare(manager_for(env), env, specs={"container": owned_spec()})
        instance_id = read_operation(env, "D04-F-001-CODE")["instance_ids"][0]
        scratch = _scratch_file(env, instance_id)
        env.compose.statuses[instance_id] = FixtureStatus.ABSENT
        monkeypatch.setattr(
            fixture_lifecycle.shutil, "rmtree",
            lambda *args, **kwargs: (_ for _ in ()).throw(OSError("busy")),
        )
        with pytest.raises(FixtureCleanupError):
            session.abort()
    record = read_instances(env, "D04-F-001-CODE")[0]
    assert record["phase"] == FixturePhase.CLEANUP_PENDING.value
    assert record["cleanup"] == {"kind": "OWNED", "destroyed": False, "disposition": "ABSENT"}
    assert record["error"]["code"] == "FIXTURE_CLEANUP_FAILED"
    assert read_operation(env, "D04-F-001-CODE")["phase"] == FixturePhase.CLEANUP_PENDING.value
    assert scratch.exists()
    assert env.compose.calls("destroy") == []
    monkeypatch.undo()
    with engine.single_runner(env.state):
        results = recovery_for(env).reconcile(operation_id="D04-F-001-CODE")
    assert results[0].cleaned
    record = read_instances(env, "D04-F-001-CODE")[0]
    assert record["phase"] == FixturePhase.CLEANED.value
    assert record["cleanup"]["disposition"] == "ABSENT"
    assert not scratch.exists()
    assert env.compose.calls("destroy") == []


def test_a4_proven_destroy_scratch_failure_retries_local_removal_only(env, monkeypatch):
    with engine.single_runner(env.state):
        session = prepare(manager_for(env), env, specs={"container": owned_spec()})
        instance_id = read_operation(env, "D04-F-001-CODE")["instance_ids"][0]
        scratch = _scratch_file(env, instance_id)
        monkeypatch.setattr(
            fixture_lifecycle.shutil, "rmtree",
            lambda *args, **kwargs: (_ for _ in ()).throw(OSError("busy")),
        )
        with pytest.raises(FixtureCleanupError):
            session.abort()
    record = read_instances(env, "D04-F-001-CODE")[0]
    assert record["phase"] == FixturePhase.CLEANUP_PENDING.value
    assert record["cleanup"] == {"kind": "OWNED", "destroyed": True, "disposition": "DESTROYED"}
    assert record["error"]["code"] == "FIXTURE_CLEANUP_FAILED"
    assert scratch.exists()
    assert len(env.compose.calls("destroy")) == 1
    monkeypatch.undo()
    with engine.single_runner(env.state):
        results = recovery_for(env).reconcile(operation_id="D04-F-001-CODE")
    assert results[0].cleaned
    assert not scratch.exists()
    assert len(env.compose.calls("destroy")) == 1


def test_a4_borrowed_scratch_failure_retains_release_without_destroy(env, monkeypatch):
    with engine.single_runner(env.state):
        session = prepare(manager_for(env), env, specs={"alpha": external_spec()})
        instance_id = read_operation(env, "D04-F-001-CODE")["instance_ids"][0]
        scratch = _scratch_file(env, instance_id)
        monkeypatch.setattr(
            fixture_lifecycle.shutil, "rmtree",
            lambda *args, **kwargs: (_ for _ in ()).throw(OSError("busy")),
        )
        with pytest.raises(FixtureCleanupError):
            session.abort()
    record = read_instances(env, "D04-F-001-CODE")[0]
    assert record["phase"] == FixturePhase.CLEANUP_PENDING.value
    assert record["cleanup"] == {
        "kind": "EXTERNAL", "destroyed": False, "disposition": "BORROWED_RELEASED",
    }
    assert record["error"]["code"] == "FIXTURE_CLEANUP_FAILED"
    assert scratch.exists()
    assert env.external.calls("destroy") == []
    monkeypatch.undo()
    with engine.single_runner(env.state):
        results = recovery_for(env).reconcile(operation_id="D04-F-001-CODE")
    assert results[0].cleaned
    assert not scratch.exists()
    assert env.external.calls("destroy") == []


def test_a4_crash_after_pending_disposition_recovers_local_removal_without_destroy(env):
    with engine.single_runner(env.state):
        manager = manager_for(env)
        session = prepare(manager, env, specs={"container": owned_spec()})
        instance_id = read_operation(env, "D04-F-001-CODE")["instance_ids"][0]
        scratch = _scratch_file(env, instance_id)
        env.compose.statuses[instance_id] = FixtureStatus.ABSENT
        original_write = manager.store.write_instance

        def write_instance(record):
            original_write(record)
            if record.get("phase") == FixturePhase.CLEANUP_PENDING.value and record.get("cleanup") is not None:
                raise SimulatedCrash()

        manager.store.write_instance = write_instance
        with pytest.raises(SimulatedCrash):
            session.abort()
        del manager.store.write_instance
    record = read_instances(env, "D04-F-001-CODE")[0]
    assert record["phase"] == FixturePhase.CLEANUP_PENDING.value
    assert record["cleanup"] == {"kind": "OWNED", "destroyed": False, "disposition": "ABSENT"}
    assert scratch.exists()
    with engine.single_runner(env.state):
        results = recovery_for(env).reconcile(operation_id="D04-F-001-CODE")
    assert results[0].cleaned
    assert not scratch.exists()
    assert env.compose.calls("destroy") == []


def test_a4_crash_after_scratch_removal_before_cleaned_finalizes_without_destroy(env):
    with engine.single_runner(env.state):
        manager = manager_for(env)
        crash_writes(manager.store, instance_phase=FixturePhase.CLEANED.value)
        session = prepare(manager, env, specs={"container": owned_spec()})
        instance_id = read_operation(env, "D04-F-001-CODE")["instance_ids"][0]
        scratch = _scratch_file(env, instance_id)
        env.compose.statuses[instance_id] = FixtureStatus.ABSENT
        with pytest.raises(SimulatedCrash):
            session.abort()
        del manager.store.write_instance, manager.store.write_operation
    record = read_instances(env, "D04-F-001-CODE")[0]
    assert record["phase"] == FixturePhase.CLEANUP_PENDING.value
    assert record["cleanup"] == {"kind": "OWNED", "destroyed": False, "disposition": "ABSENT"}
    assert not scratch.exists()
    with engine.single_runner(env.state):
        results = recovery_for(env).reconcile(operation_id="D04-F-001-CODE")
    assert results[0].cleaned
    assert read_instances(env, "D04-F-001-CODE")[0]["phase"] == FixturePhase.CLEANED.value
    assert env.compose.calls("destroy") == []


def test_a4_old_cleaned_record_with_residual_scratch_is_repaired_without_destroy(env):
    with engine.single_runner(env.state):
        prepare(manager_for(env), env, specs={"container": owned_spec()})
        store = FixtureStore(env.state)
        operation = store.read_operation("D04-F-001-CODE")
        instance_id = operation["instance_ids"][0]
        scratch = _scratch_file(env, instance_id)
        instance = store.read_instance(instance_id)
        instance["phase"] = FixturePhase.CLEANED.value
        instance["cleanup"] = {"kind": "OWNED", "destroyed": True, "disposition": "DESTROYED"}
        store.write_instance(instance)
        operation["phase"] = FixturePhase.CLEANED.value
        operation["workload"] = {"launched": False, "process": None}
        store.write_operation(operation)
        env.compose.statuses[instance_id] = FixtureStatus.ABSENT
    with engine.single_runner(env.state):
        results = recovery_for(env).reconcile(operation_id="D04-F-001-CODE")
    assert results[0].cleaned
    assert not scratch.exists()
    assert read_operation(env, "D04-F-001-CODE")["phase"] == FixturePhase.CLEANED.value
    assert read_instances(env, "D04-F-001-CODE")[0]["phase"] == FixturePhase.CLEANED.value
    assert env.compose.calls("destroy") == []


@pytest.mark.parametrize("status, code", [
    ("ACTIVE", "FIXTURE_WORKLOAD_ACTIVE"),
    ("UNKNOWN", "FIXTURE_WORKLOAD_UNKNOWN"),
])
def test_a4_old_cleaned_scratch_repair_requires_original_process_exit(env, status, code):
    identity = valid_identity(818, "818")
    with engine.single_runner(env.state):
        prepare(manager_for(env), env, specs={"container": owned_spec()})
        store = FixtureStore(env.state)
        operation = store.read_operation("D04-F-001-CODE")
        instance_id = operation["instance_ids"][0]
        scratch = _scratch_file(env, instance_id)
        instance = store.read_instance(instance_id)
        instance["phase"] = FixturePhase.CLEANED.value
        instance["cleanup"] = {"kind": "OWNED", "destroyed": True, "disposition": "DESTROYED"}
        store.write_instance(instance)
        operation["phase"] = FixturePhase.CLEANED.value
        operation["workload"] = {"launched": True, "process": identity}
        store.write_operation(operation)
        path = store.operation_path("D04-F-001-CODE")
        before = path.read_bytes()
        calls_before = len(env.ledger)
    observed: list[object] = []
    with engine.single_runner(env.state):
        results = recovery_for(env, observe=lambda value: observed.append(value) or status).reconcile(
            operation_id="D04-F-001-CODE"
        )
    assert results[0].code == code
    assert results[0].phase == FixturePhase.CLEANUP_PENDING.value
    assert not results[0].cleaned
    assert observed == [identity]
    assert path.read_bytes() != before
    operation = read_operation(env, "D04-F-001-CODE")
    assert operation["phase"] == FixturePhase.CLEANUP_PENDING.value
    assert operation["error"]["code"] == code
    instance = read_instances(env, "D04-F-001-CODE")[0]
    assert instance["phase"] == FixturePhase.CLEANUP_PENDING.value
    assert instance["cleanup"] == {"kind": "OWNED", "destroyed": True, "disposition": "DESTROYED"}
    assert scratch.exists()
    assert len(env.ledger) == calls_before
    assert env.compose.calls("inspect") == []
    assert env.compose.calls("destroy") == []
    env.compose.statuses[instance_id] = FixtureStatus.ABSENT
    with engine.single_runner(env.state):
        repaired = recovery_for(env, observe=lambda value: "EXITED").reconcile(
            operation_id="D04-F-001-CODE"
        )
    assert repaired[0].cleaned
    assert not scratch.exists()
    assert env.compose.calls("destroy") == []


def test_a4_symlinked_scratch_is_retained_without_following_its_target(env):
    with engine.single_runner(env.state):
        session = prepare(manager_for(env), env, specs={"alpha": external_spec()})
        instance_id = read_operation(env, "D04-F-001-CODE")["instance_ids"][0]
        private = FixtureStore(env.state).private / instance_id
        shutil.rmtree(private)
        target = env.tmp_path / "untouched-target"
        target.mkdir()
        kept = target / "keep.txt"
        kept.write_text("keep")
        private.symlink_to(target, target_is_directory=True)
        with pytest.raises(FixtureLifecycleError, match="FIXTURE_SESSION_STALE"):
            session.abort()
        result = recovery_for(env).reconcile(operation_id="D04-F-001-CODE")[0]
        assert result.code == "FIXTURE_RECORD_INVALID"
    assert private.is_symlink()
    assert target.is_dir()
    assert kept.read_text() == "keep"
    assert read_instances(env, "D04-F-001-CODE")[0]["phase"] == FixturePhase.UNCERTAIN.value


def test_a4_unexpected_file_at_scratch_path_is_not_reported_cleaned(env):
    with engine.single_runner(env.state):
        session = prepare(manager_for(env), env, specs={"alpha": external_spec()})
        instance_id = read_operation(env, "D04-F-001-CODE")["instance_ids"][0]
        private = FixtureStore(env.state).private / instance_id
        shutil.rmtree(private)
        private.write_text("not a directory")
        with pytest.raises(FixtureLifecycleError, match="FIXTURE_SESSION_STALE"):
            session.abort()
    record = read_instances(env, "D04-F-001-CODE")[0]
    assert record["phase"] == FixturePhase.READY.value
    assert private.is_file()
    with engine.single_runner(env.state):
        results = recovery_for(env).reconcile(operation_id="D04-F-001-CODE")
    assert results[0].code == "FIXTURE_RECORD_INVALID"
    assert private.read_text() == "not a directory"


@pytest.mark.parametrize("provider_status, code", [
    (FixtureStatus.READY, "FIXTURE_CLEANUP_INCOMPLETE"),
    (FixtureStatus.UNKNOWN, "FIXTURE_CLEANUP_UNCERTAIN"),
])
def test_a4_proven_destroy_conflict_is_pending_without_second_destroy(env, provider_status, code):
    with engine.single_runner(env.state):
        prepare(manager_for(env), env, specs={"container": owned_spec()})
        store = FixtureStore(env.state)
        operation = store.read_operation("D04-F-001-CODE")
        instance_id = operation["instance_ids"][0]
        scratch = _scratch_file(env, instance_id)
        instance = store.read_instance(instance_id)
        instance["phase"] = FixturePhase.CLEANUP_PENDING.value
        instance["cleanup"] = {"kind": "OWNED", "destroyed": True, "disposition": "DESTROYED"}
        store.write_instance(instance)
        operation["phase"] = FixturePhase.CLEANUP_PENDING.value
        operation["workload"] = {"launched": False, "process": None}
        store.write_operation(operation)
        env.compose.statuses[instance_id] = provider_status
    with engine.single_runner(env.state):
        results = recovery_for(env).reconcile(operation_id="D04-F-001-CODE")
    assert results[0].code == code
    assert results[0].phase == FixturePhase.CLEANUP_PENDING.value
    assert not results[0].cleaned
    record = read_instances(env, "D04-F-001-CODE")[0]
    assert record["phase"] == FixturePhase.CLEANUP_PENDING.value
    assert record["cleanup"] == {"kind": "OWNED", "destroyed": True, "disposition": "DESTROYED"}
    assert record["error"]["code"] == code
    assert scratch.exists()
    assert env.compose.calls("destroy") == []
    env.compose.statuses[instance_id] = FixtureStatus.ABSENT
    with engine.single_runner(env.state):
        repaired = recovery_for(env).reconcile(operation_id="D04-F-001-CODE")
    assert repaired[0].cleaned
    assert not scratch.exists()
    assert env.compose.calls("destroy") == []


# ---------------------------------------------------------------------------
# F1: session identity pre-scan rejects duplicate claims before effects
# ---------------------------------------------------------------------------


def _add_extra_canonical_claim(store: FixtureStore, operation_id: str) -> Path:
    listed_id = store.read_operation(operation_id)["instance_ids"][0]
    extra_id = "e" * 32
    extra = store.read_instance(listed_id)
    extra["instance_id"] = extra_id
    extra["context"] = {
        **extra["context"], "instance_id": extra_id,
        "private_directory": str(store.private / extra_id),
    }
    path = store.instance_path(extra_id)
    atomic_json(path, extra)
    return path


@pytest.mark.parametrize("action", ["run", "abort"])
def test_f1_extra_canonical_claim_before_session_action_is_stale(env, action):
    with engine.single_runner(env.state):
        session = prepare(manager_for(env), env, specs={"container": owned_spec()})
        store = FixtureStore(env.state)
        extra_path = _add_extra_canonical_claim(store, "D04-F-001-CODE")
        before = _journal_bytes(store)
        ledger = list(env.ledger)
        callbacks = []
        with pytest.raises(FixtureLifecycleError) as error:
            if action == "abort":
                session.abort()
            else:
                session.run_workload(
                    qualify=lambda _: callbacks.append("qualify"),
                    admit=lambda: callbacks.append("admit"),
                    launch=lambda: callbacks.append("launch"),
                    quiesce=lambda *_: callbacks.append("quiesce"),
                    observe=lambda _: callbacks.append("observe"),
                )
        assert error.value.code == "FIXTURE_SESSION_STALE"
        assert callbacks == []
        assert _journal_bytes(store) == before
        assert extra_path.read_bytes() == before[extra_path]
        assert env.ledger == ledger
        assert (store.private / store.read_operation("D04-F-001-CODE")["instance_ids"][0]).is_dir()


@pytest.mark.parametrize("callback,raises", [
    ("qualify", False), ("qualify", True), ("admit", False), ("admit", True),
])
def test_f1_extra_canonical_claim_during_callback_is_stale(env, callback, raises):
    with engine.single_runner(env.state):
        session = prepare(manager_for(env), env, specs={"container": owned_spec()})
        store = FixtureStore(env.state)
        before = _journal_bytes(store)
        ledger = list(env.ledger)
        callbacks = []

        def inject(name):
            callbacks.append(name)
            if name == callback:
                _add_extra_canonical_claim(store, "D04-F-001-CODE")
                if raises:
                    raise RuntimeError("callback failed")

        expected = FixtureLifecycleError if callback == "qualify" else FixtureExecutionError
        with pytest.raises(expected) as error:
            session.run_workload(
                qualify=lambda _: inject("qualify"),
                admit=lambda: inject("admit"),
                launch=lambda: inject("launch"),
                quiesce=lambda *_: inject("quiesce"),
                observe=lambda _: inject("observe"),
            )
        assert error.value.code == "FIXTURE_SESSION_STALE"
        assert callbacks == (["qualify"] if callback == "qualify" else ["qualify", "admit"])
        after = _journal_bytes(store)
        assert all(after[path] == contents for path, contents in before.items())
        assert set(after) == {*before, store.instance_path("e" * 32)}
        assert env.ledger == ledger
        assert (store.private / store.read_operation("D04-F-001-CODE")["instance_ids"][0]).is_dir()


@pytest.mark.parametrize("claim", ["operation", "instance"])
def test_f1_session_identity_pre_scan_rejects_duplicate_claims(env, claim):
    with engine.single_runner(env.state):
        session = prepare(manager_for(env), env, specs={"container": owned_spec()})
        store = FixtureStore(env.state)
        operation = read_operation(env, "D04-F-001-CODE")
        if claim == "operation":
            canonical = store.operation_path("D04-F-001-CODE")
            duplicate = store.operation_path("D04-F-002-CODE")
        else:
            canonical = store.instance_path(operation["instance_ids"][0])
            duplicate = store.instance_path("e" * 32)
        duplicate.write_bytes(canonical.read_bytes())
        duplicate.chmod(0o600)
        before = _state_bytes(env.state)
        calls_before = len(env.ledger)
        callbacks: list[str] = []
        with pytest.raises(FixtureLifecycleError, match="FIXTURE_SESSION_STALE"):
            session.run_workload(
                qualify=lambda connections: callbacks.append("qualify"),
                admit=lambda: callbacks.append("admit"),
                launch=lambda: (callbacks.append("launch"), valid_identity())[1],
                quiesce=lambda identity, timeout: callbacks.append("quiesce"),
                observe=lambda identity: callbacks.append("observe") or "EXITED",
            )
        with pytest.raises(FixtureLifecycleError, match="FIXTURE_SESSION_STALE"):
            session.abort()
        assert callbacks == []
        assert _state_bytes(env.state) == before
        assert len(env.ledger) == calls_before
        assert env.compose.calls("inspect") == []
        assert env.compose.calls("destroy") == []


def test_f1_unrelated_operation_anomaly_does_not_stale_canonical_session(env):
    with engine.single_runner(env.state):
        prepare(
            manager_for(env), env, specs={"beta": external_spec("beta", "BETA_URL")},
            operation_id="D04-G-001-VERIFY", pr_id="D04-G", stage="VERIFY",
        )
        canonical = prepare(manager_for(env), env, specs={"alpha": external_spec()})
        store = FixtureStore(env.state)
        other = store.operation_path("D04-G-001-VERIFY")
        duplicate = store.operation_path("D04-G-002-VERIFY")
        duplicate.write_bytes(other.read_bytes())
        duplicate.chmod(0o600)
        _run_once(canonical)
        assert canonical.redacted()["phase"] == FixturePhase.CLEANED.value


def test_f1_session_scan_error_fails_closed_as_stale(env):
    with engine.single_runner(env.state):
        session = prepare(manager_for(env), env, specs={"alpha": external_spec()})
        store = FixtureStore(env.state)
        moved = env.tmp_path / "operations-moved"
        store.operations.rename(moved)
        store.operations.symlink_to(moved)
        callbacks: list[str] = []
        with pytest.raises(FixtureLifecycleError, match="FIXTURE_SESSION_STALE"):
            session.run_workload(
                qualify=lambda connections: callbacks.append("qualify"),
                admit=lambda: callbacks.append("admit"),
                launch=lambda: (callbacks.append("launch"), valid_identity())[1],
                quiesce=lambda identity, timeout: callbacks.append("quiesce"),
                observe=lambda identity: callbacks.append("observe") or "EXITED",
            )
        assert callbacks == []


# ---------------------------------------------------------------------------
# F2: malformed instance evidence is reported without rewriting records
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("record_kind", ["operation", "instance"])
@pytest.mark.parametrize("bad_stage", [["private-stage-marker"], {"private-stage-marker": True}])
def test_f2_non_string_journal_stage_is_fixed_uncertainty(env, record_kind, bad_stage):
    store, other_id, _ = _scratch_free_cleaned(
        env, operation_id="D04-G-001-VERIFY", pr_id="D04-G", stage="VERIFY",
    )
    with engine.single_runner(env.state):
        prepare(manager_for(env), env, specs={"container": owned_spec()})
    operation_id = "D04-F-001-CODE"
    operation = store.read_operation(operation_id)
    instance_id = operation["instance_ids"][0]
    if record_kind == "operation":
        record = operation
        path = store.operation_path(operation_id)
    else:
        record = store.read_instance(instance_id)
        path = store.instance_path(instance_id)
    record["stage"] = bad_stage
    atomic_json(path, record)
    with pytest.raises(FixtureRecordError) as direct:
        if record_kind == "operation":
            _validate_operation(record)
        else:
            _validate_instance(record, expected_operation_id=operation_id, store=store, operation=operation)
    assert direct.value.code == "FIXTURE_RECORD_INVALID"
    assert "private-stage-marker" not in str(direct.value)

    before = _journal_bytes(store)
    ledger = list(env.ledger)
    scratch = store.private / instance_id
    assert scratch.is_dir()
    if record_kind == "operation":
        with pytest.raises(FixtureRecordError) as view_error:
            store.redacted_operation(operation_id)
        assert view_error.value.code == "FIXTURE_RECORD_INVALID"
    else:
        view = store.redacted_operation(operation_id)
        assert view["phase"] == "UNCERTAIN"
        assert view["error_code"] == "FIXTURE_RECORD_INVALID"
        assert view["fixtures"][0]["error_code"] == "FIXTURE_RECORD_INVALID"

    observed = []
    with engine.single_runner(env.state):
        explicit = recovery_for(
            env, observe=lambda identity: observed.append(identity) or "EXITED",
        ).reconcile(operation_id=operation_id)
        full = recovery_for(
            env, observe=lambda identity: observed.append(identity) or "EXITED",
        ).reconcile()
    affected = [result for result in full if result.operation_id == operation_id]
    assert len(explicit) == len(affected) == 1
    for result in (*explicit, *affected):
        assert result.phase == "UNCERTAIN"
        assert result.code == "FIXTURE_RECORD_INVALID"
        assert not result.cleaned
        assert "private-stage-marker" not in repr(result)
        assert "TypeError" not in repr(result)
    assert any(result.operation_id == other_id and result.cleaned for result in full)
    assert _journal_bytes(store) == before
    assert env.ledger == ledger
    assert observed == []
    assert scratch.is_dir()


@pytest.mark.parametrize("bad_stage", [["private-stage-marker"], {"private-stage-marker": True}])
def test_f2_non_string_preparation_stage_rejected_before_allocation(env, bad_stage):
    manager = manager_for(env)
    with pytest.raises(FixtureLifecycleError) as error:
        prepare(manager, env, stage=bad_stage)
    assert error.value.code == "FIXTURE_CONFIG_INVALID"
    assert "private-stage-marker" not in str(error.value)
    assert not (env.state / "fixtures").exists()
    assert env.ledger == []


F2_MALFORMED_CASES = [
    ("cleanup", "FIXTURE_RECORD_INVALID"),
    ("spec", "FIXTURE_SPEC_INVALID"),
    ("context", "FIXTURE_RECORD_INVALID"),
    ("missing", "FIXTURE_RECORD_INVALID"),
    ("claimed-instance-id", "FIXTURE_RECORD_INVALID"),
    ("claimed-fixture-id", "FIXTURE_RECORD_INVALID"),
]


@pytest.mark.parametrize("mutation, code", F2_MALFORMED_CASES)
def test_f2_malformed_instance_evidence_is_not_rewritten(env, mutation, code):
    with engine.single_runner(env.state):
        prepare(manager_for(env), env, specs={"container": owned_spec()})
    store = FixtureStore(env.state)
    operation = read_operation(env, "D04-F-001-CODE")
    instance_id = operation["instance_ids"][0]
    instance_path = store.instance_path(instance_id)
    operation_path = store.operation_path("D04-F-001-CODE")
    private = store.private / instance_id
    if mutation == "missing":
        instance_path.unlink()
    else:
        instance = store.read_instance(instance_id)
        if mutation == "cleanup":
            instance["phase"] = FixturePhase.CLEANUP_PENDING.value
            instance["cleanup"] = {"kind": "OWNED", "destroyed": True, "disposition": "FORGED"}
        elif mutation == "spec":
            instance["spec"] = None
        elif mutation == "context":
            instance["context"] = None
        elif mutation == "claimed-instance-id":
            instance["instance_id"] = "0" * 32
        else:
            instance["fixture_id"] = "Bad"
        atomic_json(instance_path, instance)
    operation_bytes = operation_path.read_bytes()
    instance_bytes = instance_path.read_bytes() if instance_path.exists() else None
    calls_before = len(env.ledger)
    observed: list[object] = []
    with engine.single_runner(env.state):
        explicit = recovery_for(env, observe=lambda identity: observed.append(identity) or "EXITED").reconcile(
            operation_id="D04-F-001-CODE"
        )
    assert explicit[0].code == code
    assert explicit[0].phase == FixturePhase.UNCERTAIN.value
    assert not explicit[0].cleaned
    assert operation_bytes == operation_path.read_bytes()
    if instance_bytes is None:
        assert not instance_path.exists()
    else:
        assert instance_bytes == instance_path.read_bytes()
    assert private.is_dir()
    assert observed == []
    assert len(env.ledger) == calls_before
    assert env.compose.calls("inspect") == []
    assert env.compose.calls("destroy") == []
    with engine.single_runner(env.state):
        full = recovery_for(env, observe=lambda identity: observed.append(identity) or "EXITED").reconcile()
    result = next(item for item in full if item.operation_id == "D04-F-001-CODE")
    assert result.code == code
    assert result.phase == FixturePhase.UNCERTAIN.value
    assert not result.cleaned
    assert operation_bytes == operation_path.read_bytes()
    if instance_bytes is not None:
        assert instance_bytes == instance_path.read_bytes()
    assert observed == []
    assert len(env.ledger) == calls_before
    assert env.compose.calls("inspect") == []
    assert env.compose.calls("destroy") == []


def test_f2_malformed_evidence_does_not_block_unrelated_operation(env):
    with engine.single_runner(env.state):
        prepare(manager_for(env), env, specs={"container": owned_spec()})
        prepare(
            manager_for(env), env, specs={"alpha": external_spec()},
            operation_id="D04-G-001-VERIFY", pr_id="D04-G", stage="VERIFY",
        )
        store = FixtureStore(env.state)
        broken_operation = store.read_operation("D04-F-001-CODE")
        instance_id = broken_operation["instance_ids"][0]
        broken_operation_path = store.operation_path("D04-F-001-CODE")
        broken_instance_path = store.instance_path(instance_id)
        broken_instance = store.read_instance(instance_id)
        broken_instance["spec"] = None
        atomic_json(broken_instance_path, broken_instance)
        operation_bytes = broken_operation_path.read_bytes()
        instance_bytes = broken_instance_path.read_bytes()
    with engine.single_runner(env.state):
        results = recovery_for(env).reconcile()
    by_id = {result.operation_id: result for result in results if result.operation_id}
    assert by_id["D04-F-001-CODE"].code == "FIXTURE_SPEC_INVALID"
    assert not by_id["D04-F-001-CODE"].cleaned
    assert by_id["D04-G-001-VERIFY"].cleaned
    assert broken_operation_path.read_bytes() == operation_bytes
    assert broken_instance_path.read_bytes() == instance_bytes
    assert read_operation(env, "D04-G-001-VERIFY")["phase"] == FixturePhase.CLEANED.value


# ---------------------------------------------------------------------------
# F3: the read-only view never claims completion while scratch or evidence is bad
# ---------------------------------------------------------------------------


def _cleaned_external_records(
    env, *, fixture_ids=("alpha",), operation_id="D04-F-001-CODE",
    pr_id="D04-F", stage="CODE",
):
    specs = {
        fixture_id: external_spec(fixture_id, fixture_id.upper() + "_URL")
        for fixture_id in fixture_ids
    }
    with engine.single_runner(env.state):
        prepare(
            manager_for(env), env, fixture_ids=fixture_ids, specs=specs,
            operation_id=operation_id, pr_id=pr_id, stage=stage,
        )
        store = FixtureStore(env.state)
        operation = store.read_operation(operation_id)
        instance_ids = list(operation["instance_ids"])
        for instance_id in instance_ids:
            instance = store.read_instance(instance_id)
            instance["phase"] = FixturePhase.CLEANED.value
            instance["cleanup"] = {
                "kind": "EXTERNAL", "destroyed": False, "disposition": "BORROWED_RELEASED",
            }
            store.write_instance(instance)
        operation["phase"] = FixturePhase.CLEANED.value
        operation["workload"] = {"launched": False, "process": None}
        store.write_operation(operation)
    return store, operation_id, instance_ids


def _scratch_free_cleaned(env, **kwargs):
    store, operation_id, instance_ids = _cleaned_external_records(env, **kwargs)
    for instance_id in instance_ids:
        shutil.rmtree(store.private / instance_id)
    return store, operation_id, instance_ids


def _journal_bytes(store):
    return {
        path: path.read_bytes()
        for path in (*store.operation_paths(), *store.instance_paths())
    }


def _fault_directory_metadata(monkeypatch, target, method):
    original = getattr(Path, method)
    hits = []

    def fault(path, *args, **kwargs):
        if path == target:
            hits.append(path)
            raise PermissionError("private directory marker must not leak")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, method, fault)
    return hits


@pytest.mark.parametrize("kind", ["operations", "instances"])
def test_late_journal_directory_fault_stops_eligible_recovery(env, monkeypatch, kind):
    _cleaned_external_records(env)
    with engine.single_runner(env.state):
        prepare(
            manager_for(env), env, operation_id="D04-G-001-VERIFY",
            pr_id="D04-G", stage="VERIFY",
        )
    store = FixtureStore(env.state)
    before = _journal_bytes(store)
    ledger = list(env.ledger)
    target = getattr(store, kind)
    original_listing = getattr(FixtureStore, "operation_paths" if kind == "operations" else "instance_paths")
    original_lstat = Path.lstat
    listed = []
    hits = []

    def listing(current):
        paths = original_listing(current)
        listed.append(tuple(paths))
        return paths

    def lstat(path, *args, **kwargs):
        if path == target and listed and not hits:
            hits.append(path)
            raise PermissionError("private directory marker must not leak")
        return original_lstat(path, *args, **kwargs)

    with engine.single_runner(env.state):
        with monkeypatch.context() as patch:
            patch.setattr(FixtureStore, "operation_paths" if kind == "operations" else "instance_paths", listing)
            patch.setattr(Path, "lstat", lstat)
            try:
                recovery_for(env).reconcile()
            except FixtureRecordError as error:
                assert error.code == "FIXTURE_RECORD_INVALID"
                assert "private directory marker" not in str(error)
            else:
                assert hits == [target]
                assert _journal_bytes(store) != before or env.ledger != ledger
                pytest.fail("late directory fault allowed unrelated recovery effects")
    assert listed and listed[0]
    assert hits == [target]
    assert _journal_bytes(store) == before
    assert env.ledger == ledger


def _late_scan_directory_fault(patch, store, *, kind, directory, failure, check=1):
    """Arm a one-shot metadata failure only after the selected listing returns."""
    target = getattr(store, directory)
    listing_name = "operation_paths" if kind == "operations" else "instance_paths"
    original_listing = getattr(FixtureStore, listing_name)
    original_lstat = Path.lstat
    observed = {"listed": 0, "checked": 0, "hit": 0}

    def listing(current):
        paths = original_listing(current)
        assert paths
        observed["listed"] += 1
        return paths

    def lstat(path, *args, **kwargs):
        if path == target and observed["listed"]:
            observed["checked"] += 1
            if observed["checked"] == check:
                observed["hit"] += 1
                raise failure("private directory marker must not leak")
        return original_lstat(path, *args, **kwargs)

    patch.setattr(FixtureStore, listing_name, listing)
    patch.setattr(Path, "lstat", lstat)
    return observed


@pytest.mark.parametrize("kind,directory", [
    ("operations", "root"), ("operations", "operations"),
    ("instances", "root"), ("instances", "instances"),
])
@pytest.mark.parametrize("failure", [PermissionError, FileNotFoundError])
@pytest.mark.parametrize("check", [1, 2, 3], ids=["scan-check", "read-check", "post-read-check"])
@pytest.mark.parametrize("explicit", [True, False], ids=["explicit", "full"])
def test_late_directory_fault_propagates_before_recovery_effects(
    env, monkeypatch, kind, directory, failure, check, explicit,
):
    _cleaned_external_records(env)
    with engine.single_runner(env.state):
        prepare(
            manager_for(env), env, operation_id="D04-G-001-VERIFY",
            pr_id="D04-G", stage="VERIFY",
        )
    store = FixtureStore(env.state)
    before = _journal_bytes(store)
    ledger = list(env.ledger)
    observed = []
    with engine.single_runner(env.state):
        with monkeypatch.context() as patch:
            hits = _late_scan_directory_fault(
                patch, store, kind=kind, directory=directory, failure=failure, check=check,
            )
            with pytest.raises(FixtureRecordError) as caught:
                recovery_for(env, observe=lambda identity: observed.append(identity)).reconcile(
                    **({"operation_id": "D04-G-001-VERIFY"} if explicit else {})
                )
            assert caught.value.code == "FIXTURE_RECORD_INVALID"
            assert "private directory marker" not in str(caught.value)
            assert hits["listed"] == hits["hit"] == 1
    assert _journal_bytes(store) == before
    assert env.ledger == ledger
    assert observed == []


@pytest.mark.parametrize("kind", ["operations", "instances"])
def test_directory_disappearing_between_record_metadata_and_open_stops_scan(env, monkeypatch, kind):
    with engine.single_runner(env.state):
        prepare(manager_for(env), env)
    store = FixtureStore(env.state)
    before = _journal_bytes(store)
    ledger = list(env.ledger)
    listing_name = "operation_paths" if kind == "operations" else "instance_paths"
    original_listing = getattr(FixtureStore, listing_name)
    original_open = fixture_lifecycle.os.open
    original_lstat = Path.lstat
    target = getattr(store, kind)
    hits = {"listed": 0, "open": 0, "directory": 0}

    def listing(current):
        paths = original_listing(current)
        hits["listed"] += 1
        return paths

    def open_record(path, *args, **kwargs):
        if isinstance(path, Path) and path.parent == target and not hits["open"]:
            hits["open"] += 1
            raise FileNotFoundError("private record marker must not leak")
        return original_open(path, *args, **kwargs)

    def lstat(path, *args, **kwargs):
        if path == target and hits["open"] and not hits["directory"]:
            hits["directory"] += 1
            raise FileNotFoundError("private directory marker must not leak")
        return original_lstat(path, *args, **kwargs)

    with engine.single_runner(env.state):
        with monkeypatch.context() as patch:
            patch.setattr(FixtureStore, listing_name, listing)
            patch.setattr(fixture_lifecycle.os, "open", open_record)
            patch.setattr(Path, "lstat", lstat)
            with pytest.raises(FixtureRecordError) as caught:
                recovery_for(env).reconcile()
            assert caught.value.code == "FIXTURE_RECORD_INVALID"
            assert "private" not in str(caught.value)
            assert hits == {"listed": 1, "open": 1, "directory": 1}
    assert _journal_bytes(store) == before
    assert env.ledger == ledger


@pytest.mark.parametrize("entry", ["view", "prepare", "run", "abort"])
@pytest.mark.parametrize("kind,directory", [
    ("operations", "operations"), ("instances", "instances"),
])
def test_late_directory_fault_stops_view_preparation_and_session(
    env, monkeypatch, entry, kind, directory,
):
    _cleaned_external_records(env)
    with engine.single_runner(env.state):
        session = prepare(
            manager_for(env), env, operation_id="D04-G-001-VERIFY",
            pr_id="D04-G", stage="VERIFY",
        )
    store = FixtureStore(env.state)
    manager = manager_for(env)
    allocated = []
    monkeypatch.setattr(manager.store, "new_instance_id", lambda reserved: allocated.append(reserved))
    before = _journal_bytes(store)
    ledger = list(env.ledger)
    callbacks = []

    def action():
        if entry == "view":
            return store.redacted_operation("D04-F-001-CODE")
        if entry == "prepare":
            return prepare(
                manager, env, operation_id="D04-H-001-CODE", pr_id="D04-H",
            )
        if entry == "abort":
            return session.abort()
        return session.run_workload(
            qualify=lambda _: callbacks.append("qualify"),
            admit=lambda: callbacks.append("admit"),
            launch=lambda: callbacks.append("launch"),
            quiesce=lambda *_: callbacks.append("quiesce"),
            observe=lambda _: callbacks.append("observe"),
        )

    with engine.single_runner(env.state):
        with monkeypatch.context() as patch:
            hits = _late_scan_directory_fault(
                patch, store, kind=kind, directory=directory, failure=PermissionError,
            )
            with pytest.raises(FixtureLifecycleError) as caught:
                action()
            assert caught.value.code == (
                "FIXTURE_SESSION_STALE" if entry in ("run", "abort") else "FIXTURE_RECORD_INVALID"
            )
            assert "private directory marker" not in str(caught.value)
            assert hits["listed"] == hits["hit"] == 1
    assert _journal_bytes(store) == before
    assert allocated == callbacks == []
    assert [call for call in env.ledger[len(ledger):] if call[1] != "validate"] == []
    assert store.read_operation("D04-H-001-CODE") is None


@pytest.mark.parametrize("kind", ["operation", "instance"])
def test_record_only_late_fault_keeps_unrelated_recovery_eligible(env, monkeypatch, kind):
    _cleaned_external_records(env)
    with engine.single_runner(env.state):
        prepare(
            manager_for(env), env, operation_id="D04-G-001-VERIFY",
            pr_id="D04-G", stage="VERIFY",
        )
    store = FixtureStore(env.state)
    first_id = "D04-F-001-CODE"
    first = store.read_operation(first_id)
    target = (
        store.operation_path(first_id) if kind == "operation"
        else store.instance_path(first["instance_ids"][0])
    )
    original_lstat = Path.lstat
    hits = []

    def lstat(path, *args, **kwargs):
        if path == target and not hits:
            hits.append(path)
            raise PermissionError("private record marker must not leak")
        return original_lstat(path, *args, **kwargs)

    with engine.single_runner(env.state):
        with monkeypatch.context() as patch:
            patch.setattr(Path, "lstat", lstat)
            results = recovery_for(env).reconcile()
    assert hits == [target]
    assert any(result.code == "FIXTURE_RECORD_INVALID" and not result.cleaned for result in results)
    assert any(result.operation_id == "D04-G-001-VERIFY" and result.cleaned for result in results)
    assert store.read_operation("D04-G-001-VERIFY")["phase"] == FixturePhase.CLEANED.value


@pytest.mark.parametrize("kind,directory", [
    ("operations", "operations"), ("instances", "instances"),
])
@pytest.mark.parametrize("explicit", [True, False], ids=["explicit", "full"])
def test_late_directory_fault_prevents_eligible_owned_cleanup(
    env, monkeypatch, kind, directory, explicit,
):
    _cleaned_external_records(env)
    owned_id = "D04-G-001-VERIFY"
    with engine.single_runner(env.state):
        prepare(
            manager_for(env), env, operation_id=owned_id, pr_id="D04-G", stage="VERIFY",
            specs={"container": owned_spec()},
        )
    store = FixtureStore(env.state)
    instance_id = store.read_operation(owned_id)["instance_ids"][0]
    scratch = store.private / instance_id
    before = _state_bytes(env.state)
    ledger = list(env.ledger)
    observed = []
    with engine.single_runner(env.state):
        with monkeypatch.context() as patch:
            hits = _late_scan_directory_fault(
                patch, store, kind=kind, directory=directory, failure=PermissionError,
            )
            with pytest.raises(FixtureRecordError) as caught:
                recovery_for(
                    env, observe=lambda identity: observed.append(identity)
                ).reconcile(**({"operation_id": owned_id} if explicit else {}))
            assert caught.value.code == "FIXTURE_RECORD_INVALID"
            assert hits["listed"] == hits["hit"] == 1
    assert _state_bytes(env.state) == before
    assert env.ledger == ledger
    assert observed == []
    assert scratch.is_dir()
    assert env.compose.calls("destroy") == []
    with engine.single_runner(env.state):
        result, = recovery_for(env).reconcile(operation_id=owned_id)
    assert result.cleaned
    assert len(env.compose.calls("destroy")) == 1


def test_journal_discovery_distinguishes_missing_directories_and_sorts(env):
    store = FixtureStore(env.state)
    assert store.operation_paths() == store.instance_paths() == []
    assert store.read_operation("missing") is None
    assert store.read_instance("a" * 32) is None
    assert not store.root.exists()
    with engine.single_runner(env.state):
        store._ensure_root()
    store.operations.rmdir()
    assert store.operation_paths() == []
    assert store.read_operation("missing") is None
    assert not store.operations.exists()
    store.instances.rmdir()
    assert store.instance_paths() == []
    assert store.read_instance("a" * 32) is None
    assert not store.instances.exists()
    with engine.single_runner(env.state):
        store._ensure_root()
    for parent in (store.operations, store.instances):
        for name in ("z.json", "a.json", "ignored.txt"):
            (parent / name).write_bytes(b"journal-list-only")
    assert [path.name for path in store.operation_paths()] == ["a.json", "z.json"]
    assert [path.name for path in store.instance_paths()] == ["a.json", "z.json"]
    assert store.read_operation("missing") is None
    assert store.read_instance("a" * 32) is None


@pytest.mark.parametrize("directory", ["root", "operations", "instances"])
@pytest.mark.parametrize("invalid", ["file", "symlink", "wide-mode"])
def test_journal_discovery_rejects_present_invalid_directories(env, directory, invalid):
    store = FixtureStore(env.state)
    with engine.single_runner(env.state):
        store._ensure_root()
    target = getattr(store, directory)
    if invalid == "wide-mode":
        target.chmod(0o755)
    else:
        if directory == "root":
            shutil.rmtree(target)
        else:
            target.rmdir()
        if invalid == "file":
            target.write_bytes(b"ordinary file")
        else:
            alternate = env.state / "alternate"
            alternate.mkdir(mode=0o700)
            target.symlink_to(alternate, target_is_directory=True)
    discovery = store.instance_paths if directory == "instances" else store.operation_paths
    with pytest.raises(FixtureRecordError) as caught:
        discovery()
    assert caught.value.code == "FIXTURE_RECORD_INVALID"


@pytest.mark.parametrize("directory", ["root", "operations", "instances"])
def test_journal_metadata_fault_is_fixed_for_discovery_and_direct_read(env, monkeypatch, directory):
    store = FixtureStore(env.state)
    with engine.single_runner(env.state):
        store._ensure_root()
    target = getattr(store, directory)
    before = _journal_bytes(store)
    with monkeypatch.context() as patch:
        hits = _fault_directory_metadata(patch, target, "lstat")
        discovery = store.operation_paths if directory != "instances" else store.instance_paths
        read = (lambda: store.read_operation("missing")) if directory != "instances" else (
            lambda: store.read_instance("a" * 32)
        )
        for action in (discovery, read):
            with pytest.raises(FixtureRecordError) as caught:
                action()
            assert caught.value.code == "FIXTURE_RECORD_INVALID"
            assert "private directory marker" not in str(caught.value)
        assert len(hits) >= 2
    assert _journal_bytes(store) == before


@pytest.mark.parametrize("failure", [PermissionError, FileNotFoundError])
@pytest.mark.parametrize("directory", ["operations", "instances"])
def test_journal_enumeration_failure_is_fixed_after_validation(env, monkeypatch, directory, failure):
    store = FixtureStore(env.state)
    with engine.single_runner(env.state):
        store._ensure_root()
    before = _journal_bytes(store)
    original = Path.iterdir
    hits = []

    def fault(path):
        if path == getattr(store, directory):
            hits.append(path)
            raise failure("private directory marker must not leak")
        return original(path)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "iterdir", fault)
        with pytest.raises(FixtureRecordError) as caught:
            getattr(store, "operation_paths" if directory == "operations" else "instance_paths")()
        assert caught.value.code == "FIXTURE_RECORD_INVALID"
        assert "private directory marker" not in str(caught.value)
        assert hits == [getattr(store, directory)]
    assert _journal_bytes(store) == before


@pytest.mark.parametrize("directory", ["root", "operations", "instances"])
@pytest.mark.parametrize("explicit", [True, False], ids=["explicit", "full"])
def test_journal_metadata_fault_stops_recovery_before_effects(env, monkeypatch, directory, explicit):
    with engine.single_runner(env.state):
        prepare(manager_for(env), env)
    store = FixtureStore(env.state)
    before = _journal_bytes(store)
    ledger = list(env.ledger)
    observed = []
    with engine.single_runner(env.state):
        with monkeypatch.context() as patch:
            hits = _fault_directory_metadata(patch, getattr(store, directory), "lstat")
            with pytest.raises(FixtureRecordError) as caught:
                recovery_for(env, observe=lambda identity: observed.append(identity)).reconcile(
                    **({"operation_id": "D04-F-001-CODE"} if explicit else {})
                )
            assert caught.value.code == "FIXTURE_RECORD_INVALID"
            assert hits
    assert _journal_bytes(store) == before
    assert env.ledger == ledger
    assert observed == []


def test_journal_instance_metadata_fault_stops_new_preparation_with_orphan(env, monkeypatch):
    with engine.single_runner(env.state):
        prepare(manager_for(env), env)
        store = FixtureStore(env.state)
        old_id = "D04-F-001-CODE"
        old_instance_id = store.read_operation(old_id)["instance_ids"][0]
        result, = recovery_for(env).reconcile(operation_id=old_id)
        assert result.cleaned
        orphan = store.read_instance(old_instance_id)
        orphan["operation_id"] = "D04-G-001-VERIFY"
        orphan["pr_id"] = "D04-G"
        orphan["stage"] = "VERIFY"
        orphan["instance_id"] = "a" * 32
        orphan["context"]["instance_id"] = "a" * 32
        orphan["context"]["private_directory"] = str(store.private / ("a" * 32))
        store.write_instance(orphan)
    before = _journal_bytes(store)
    ledger = list(env.ledger)
    manager = manager_for(env)
    allocated = []
    monkeypatch.setattr(manager.store, "new_instance_id", lambda reserved: allocated.append(reserved))
    with engine.single_runner(env.state):
        with monkeypatch.context() as patch:
            hits = _fault_directory_metadata(patch, store.instances, "lstat")
            with pytest.raises(FixtureRecordError) as caught:
                prepare(manager, env, operation_id="D04-H-001-CODE", pr_id="D04-H")
            assert caught.value.code == "FIXTURE_RECORD_INVALID"
            assert hits
    assert allocated == []
    assert _journal_bytes(store) == before
    assert env.ledger == ledger
    assert store.read_operation("D04-H-001-CODE") is None


def _f1_launching_operation(env):
    operation_id = "D04-F-001-CODE"
    with engine.single_runner(env.state):
        prepare(manager_for(env), env, operation_id=operation_id)
        store = FixtureStore(env.state)
        operation = store.read_operation(operation_id)
        instance_id = operation["instance_ids"][0]
        operation["phase"] = FixturePhase.LAUNCHING.value
        operation["workload"] = {"launched": False, "process": None}
        store.write_operation(operation)
    return store, operation_id, instance_id


@pytest.mark.parametrize("operation_id, pr_id, stage", [
    ("D04-F-002-FIXUP", "D04-F", "CODE_FIXUP"),
    ("D04-F-002-VERIFY", "D04-F", "VERIFY"),
    ("D04-G-001-CODE", "D04-G", "CODE"),
])
def test_f1n_other_stage_or_pr_launching_blocks_preparation(
    env, monkeypatch, operation_id, pr_id, stage,
):
    store, old_id, instance_id = _f1_launching_operation(env)
    old_operation = store.operation_path(old_id).read_bytes()
    old_instance = store.instance_path(instance_id).read_bytes()
    marker = (store.private / instance_id / ".codegrinder-owner").read_bytes()
    before = _journal_bytes(store)
    private_paths = set(store.private.iterdir())
    ledger = list(env.ledger)
    with engine.single_runner(env.state):
        result, = recovery_for(env).reconcile()
        assert result.operation_id == old_id
        assert result.phase == FixturePhase.LAUNCHING.value
        assert result.code == "FIXTURE_WORKLOAD_UNKNOWN"
        assert not result.cleaned
        manager = manager_for(env)
        allocated = []
        monkeypatch.setattr(manager.store, "new_instance_id", lambda reserved: allocated.append(reserved))
        with pytest.raises(FixturePreparationError) as caught:
            prepare(manager, env, operation_id=operation_id, pr_id=pr_id, stage=stage)
    assert caught.value.code == "FIXTURE_RECOVERY_REQUIRED"
    assert caught.value.evidence["code"] == "FIXTURE_WORKLOAD_UNKNOWN"
    assert allocated == []
    assert _journal_bytes(store) == before
    assert store.operation_path(old_id).read_bytes() == old_operation
    assert store.instance_path(instance_id).read_bytes() == old_instance
    assert (store.private / instance_id / ".codegrinder-owner").read_bytes() == marker
    assert set(store.private.iterdir()) == private_paths
    assert store.read_operation(operation_id) is None
    assert env.ledger == ledger


@pytest.mark.parametrize("bad_stage", [["private-stage-marker"], {"private-stage-marker": True}])
def test_f1m_malformed_other_stage_blocks_preparation_without_leaking(env, bad_stage, monkeypatch):
    store, old_id, instance_id = _f1_launching_operation(env)
    old = store.read_operation(old_id)
    old["stage"] = bad_stage
    atomic_json(store.operation_path(old_id), old)
    before = _journal_bytes(store)
    private_paths = set(store.private.iterdir())
    marker = (store.private / instance_id / ".codegrinder-owner").read_bytes()
    ledger = list(env.ledger)
    with engine.single_runner(env.state):
        result, = recovery_for(env).reconcile()
        assert (result.operation_id, result.phase, result.code, result.cleaned) == (
            old_id, FixturePhase.UNCERTAIN.value, "FIXTURE_RECORD_INVALID", False,
        )
        manager = manager_for(env)
        allocated = []
        monkeypatch.setattr(manager.store, "new_instance_id", lambda reserved: allocated.append(reserved))
        with pytest.raises(FixturePreparationError) as caught:
            prepare(manager, env, operation_id="D04-F-002-VERIFY", stage="VERIFY")
    assert caught.value.code == "FIXTURE_RECOVERY_REQUIRED"
    assert caught.value.evidence["code"] == "FIXTURE_RECORD_INVALID"
    assert "private-stage-marker" not in str(caught.value)
    assert "private-stage-marker" not in repr(caught.value.evidence)
    assert allocated == []
    assert _journal_bytes(store) == before
    assert set(store.private.iterdir()) == private_paths
    assert (store.private / instance_id / ".codegrinder-owner").read_bytes() == marker
    assert store.read_operation("D04-F-002-VERIFY") is None
    assert env.ledger == ledger


def test_f1a_orphan_other_pr_blocks_preparation(env, monkeypatch):
    with engine.single_runner(env.state):
        prepare(manager_for(env), env)
        store = FixtureStore(env.state)
        old_id = "D04-F-001-CODE"
        old_instance_id = store.read_operation(old_id)["instance_ids"][0]
        result, = recovery_for(env).reconcile(operation_id=old_id)
        assert result.cleaned
        orphan_id = "D04-G-001-VERIFY"
        orphan_instance_id = "a" * 32
        orphan = store.read_instance(old_instance_id)
        orphan["operation_id"] = orphan_id
        orphan["pr_id"] = "D04-G"
        orphan["stage"] = "VERIFY"
        orphan["instance_id"] = orphan_instance_id
        orphan["context"]["instance_id"] = orphan_instance_id
        orphan["context"]["private_directory"] = str(store.private / orphan_instance_id)
        store.write_instance(orphan)
        assert store.read_operation(orphan_id) is None
        before = _journal_bytes(store)
        private_paths = set(store.private.iterdir())
        ledger = list(env.ledger)
        results = recovery_for(env).reconcile()
        assert any(item.operation_id == orphan_id and not item.cleaned
                   and item.code == "FIXTURE_RECORD_INVALID" for item in results)
        assert any(item.operation_id == old_id and item.cleaned for item in results)
        manager = manager_for(env)
        allocated = []
        monkeypatch.setattr(manager.store, "new_instance_id", lambda reserved: allocated.append(reserved))
        with pytest.raises(FixturePreparationError) as caught:
            prepare(manager, env, operation_id="D04-H-001-CODE", pr_id="D04-H")
    assert caught.value.code == "FIXTURE_RECOVERY_REQUIRED"
    assert allocated == []
    assert _journal_bytes(store) == before
    assert set(store.private.iterdir()) == private_paths
    assert store.read_operation("D04-H-001-CODE") is None
    assert env.ledger == ledger


def test_f1p_cleaned_other_stage_allows_fresh_preparation(env):
    with engine.single_runner(env.state):
        prepare(manager_for(env), env)
        store = FixtureStore(env.state)
        old_instance_id = store.read_operation("D04-F-001-CODE")["instance_ids"][0]
        result, = recovery_for(env).reconcile(operation_id="D04-F-001-CODE")
        assert result.cleaned
        assert not (store.private / old_instance_id).exists()
        ledger = list(env.ledger)
        prepare(manager_for(env), env, operation_id="D04-F-002-FIXUP", stage="CODE_FIXUP")
    new_operation = store.read_operation("D04-F-002-FIXUP")
    assert new_operation["phase"] == FixturePhase.READY.value
    assert new_operation["instance_ids"][0] != old_instance_id
    assert [entry[1] for entry in env.ledger[len(ledger):]] == [
        "validate", "provision", "await_ready",
    ]


def test_f1p_ready_other_pr_is_cleaned_before_new_provision(env):
    with engine.single_runner(env.state):
        prepare(manager_for(env), env)
        store = FixtureStore(env.state)
        old_id = "D04-F-001-CODE"
        old_instance_id = store.read_operation(old_id)["instance_ids"][0]
        assertions = []

        def inspect_old_before_new_provision(new_instance_id):
            assert store.read_operation(old_id)["phase"] == FixturePhase.CLEANED.value
            assert not (store.private / old_instance_id).exists()
            assert new_instance_id != old_instance_id
            assertions.append(new_instance_id)

        env.external.on_provision = inspect_old_before_new_provision
        ledger = list(env.ledger)
        prepare(manager_for(env), env, operation_id="D04-G-001-CODE", pr_id="D04-G")
    assert assertions == store.read_operation("D04-G-001-CODE")["instance_ids"]
    assert [entry[1] for entry in env.ledger[len(ledger):]] == [
        "validate", "provision", "await_ready",
    ]
    assert store.read_operation(old_id)["phase"] == FixturePhase.CLEANED.value


@pytest.mark.parametrize("fixture_ids", [("alpha",), ("alpha", "beta")])
def test_view_identity_valid_cleaned_claims_match_recovery(env, fixture_ids):
    store, operation_id, instance_ids = _scratch_free_cleaned(env, fixture_ids=fixture_ids)
    before = _journal_bytes(store)
    calls_before = list(env.ledger)
    view = store.redacted_operation(operation_id)
    assert view["phase"] == "CLEANED"
    assert view["error_code"] is None
    assert [fixture["instance_id"] for fixture in view["fixtures"]] == instance_ids
    assert all(
        fixture["phase"] == "CLEANED"
        and fixture["error_code"] is None
        and fixture["cleanup"] == {"destroyed": False, "disposition": "BORROWED_RELEASED"}
        and fixture["provider"] == "external"
        for fixture in view["fixtures"]
    )
    assert _journal_bytes(store) == before
    assert env.ledger == calls_before
    with engine.single_runner(env.state):
        result, = recovery_for(env).reconcile(operation_id=operation_id)
    assert result.cleaned and result.phase == "CLEANED"
    assert _journal_bytes(store) == before
    assert env.ledger == calls_before


@pytest.mark.parametrize("claim", ["operation", "instance"])
def test_view_duplicate_identity_claim_is_uncertain_without_effects(env, claim):
    store, operation_id, instance_ids = _scratch_free_cleaned(
        env, fixture_ids=("alpha", "beta")
    )
    if claim == "operation":
        source = store.operation_path(operation_id)
        duplicate = store.operation_path("D04-F-002-CODE")
    else:
        source = store.instance_path(instance_ids[0])
        duplicate = store.instance_path("e" * 32)
    duplicate.write_bytes(source.read_bytes())
    duplicate.chmod(0o600)
    before = _journal_bytes(store)
    calls_before = list(env.ledger)
    view = store.redacted_operation(operation_id)
    assert view["phase"] == "UNCERTAIN"
    assert view["error_code"] == "FIXTURE_RECORD_INVALID"
    assert [fixture["instance_id"] for fixture in view["fixtures"]] == instance_ids
    assert all(
        fixture["phase"] == "UNCERTAIN"
        and fixture["error_code"] == "FIXTURE_RECORD_INVALID"
        for fixture in view["fixtures"]
    )
    assert _journal_bytes(store) == before
    assert env.ledger == calls_before
    with engine.single_runner(env.state):
        explicit, = recovery_for(env).reconcile(operation_id=operation_id)
        full = recovery_for(env).reconcile()
    assert not explicit.cleaned and explicit.code == "FIXTURE_RECORD_INVALID"
    assert any(
        result.operation_id == operation_id and not result.cleaned
        and result.code == "FIXTURE_RECORD_INVALID" for result in full
    )
    assert _journal_bytes(store) == before
    assert env.ledger == calls_before
    assert all(not (store.private / instance_id).exists() for instance_id in instance_ids)


def test_view_extra_canonical_instance_claim_is_uncertain_without_effects(env):
    store, operation_id, instance_ids = _scratch_free_cleaned(env)
    extra_id = "e" * 32
    extra = store.read_instance(instance_ids[0]).copy()
    extra["instance_id"] = extra_id
    extra["context"] = {
        **extra["context"],
        "instance_id": extra_id,
        "private_directory": str(store.private / extra_id),
    }
    atomic_json(store.instance_path(extra_id), extra)
    before = _journal_bytes(store)
    calls_before = list(env.ledger)
    view = store.redacted_operation(operation_id)
    assert view["phase"] == "UNCERTAIN"
    assert view["error_code"] == "FIXTURE_RECORD_INVALID"
    assert len(view["fixtures"]) == 1
    assert view["fixtures"][0]["instance_id"] == instance_ids[0]
    assert view["fixtures"][0]["phase"] == "UNCERTAIN"
    assert view["fixtures"][0]["error_code"] == "FIXTURE_RECORD_INVALID"
    assert _journal_bytes(store) == before
    assert env.ledger == calls_before
    with engine.single_runner(env.state):
        explicit, = recovery_for(env).reconcile(operation_id=operation_id)
        full = recovery_for(env).reconcile()
    assert not explicit.cleaned and explicit.code == "FIXTURE_RECORD_INVALID"
    assert any(
        result.operation_id == operation_id and not result.cleaned
        and result.code == "FIXTURE_RECORD_INVALID" for result in full
    )
    assert _journal_bytes(store) == before
    assert env.ledger == calls_before
    assert not (store.private / instance_ids[0]).exists()
    assert not (store.private / extra_id).exists()


def test_view_unrelated_duplicate_claim_does_not_quarantine_cleaned_operation(env):
    store, operation_id, instance_ids = _scratch_free_cleaned(env)
    other_id = "D04-G-001-VERIFY"
    _scratch_free_cleaned(
        env, fixture_ids=("beta",), operation_id=other_id, pr_id="D04-G", stage="VERIFY",
    )
    duplicate = store.operation_path("D04-G-002-VERIFY")
    duplicate.write_bytes(store.operation_path(other_id).read_bytes())
    duplicate.chmod(0o600)
    before = _journal_bytes(store)
    calls_before = list(env.ledger)
    view = store.redacted_operation(operation_id)
    assert view["phase"] == "CLEANED"
    assert [fixture["instance_id"] for fixture in view["fixtures"]] == instance_ids
    assert all(fixture["phase"] == "CLEANED" for fixture in view["fixtures"])
    assert _journal_bytes(store) == before
    assert env.ledger == calls_before
    with engine.single_runner(env.state):
        result, = recovery_for(env).reconcile(operation_id=operation_id)
    assert result.cleaned and result.phase == "CLEANED"
    assert _journal_bytes(store) == before
    assert env.ledger == calls_before


def test_view_scan_enumeration_failure_raises_fixed_record_error(env, monkeypatch):
    store, operation_id, instance_ids = _scratch_free_cleaned(env)
    before = _journal_bytes(store)
    calls_before = list(env.ledger)
    seen = []
    original_read = store.read_operation

    def read_then_note(identifier):
        result = original_read(identifier)
        seen.append(identifier)
        return result

    def fail_enumeration():
        assert seen == [operation_id]
        raise OSError("sensitive scan failure")

    monkeypatch.setattr(store, "read_operation", read_then_note)
    monkeypatch.setattr(store, "operation_paths", fail_enumeration)
    with pytest.raises(FixtureLifecycleError) as error:
        store.redacted_operation(operation_id)
    assert error.value.code == "FIXTURE_RECORD_INVALID"
    assert "sensitive scan failure" not in str(error.value)
    assert _journal_bytes(FixtureStore(env.state)) == before
    assert env.ledger == calls_before
    assert all(not (store.private / instance_id).exists() for instance_id in instance_ids)


@pytest.mark.parametrize("scratch_kind", ["directory", "symlink", "file"])
def test_f3_view_reports_incomplete_when_cleaned_instance_has_residual_scratch(env, scratch_kind):
    store, operation_id, instance_ids = _cleaned_external_records(env)
    instance_id = instance_ids[0]
    private = store.private / instance_id
    target = env.tmp_path / "view-target"
    if scratch_kind == "directory":
        _scratch_file(env, instance_id)
    elif scratch_kind == "symlink":
        shutil.rmtree(private)
        target.mkdir()
        (target / "keep.txt").write_text("keep")
        private.symlink_to(target, target_is_directory=True)
    else:
        shutil.rmtree(private)
        private.write_text("not a directory")
    operation_path = store.operation_path(operation_id)
    instance_path = store.instance_path(instance_id)
    operation_bytes = operation_path.read_bytes()
    instance_bytes = instance_path.read_bytes()
    calls_before = len(env.ledger)
    view = store.redacted_operation(operation_id)
    assert view["phase"] == FixturePhase.UNCERTAIN.value
    assert view["error_code"] == ("FIXTURE_CLEANUP_INCOMPLETE" if scratch_kind == "directory" else "FIXTURE_RECORD_INVALID")
    fixture = view["fixtures"][0]
    assert fixture["phase"] == FixturePhase.UNCERTAIN.value
    assert fixture["error_code"] == ("FIXTURE_CLEANUP_INCOMPLETE" if scratch_kind == "directory" else "FIXTURE_RECORD_INVALID")
    if scratch_kind == "directory":
        assert fixture["cleanup"] == {"destroyed": False, "disposition": "BORROWED_RELEASED"}
    assert operation_path.read_bytes() == operation_bytes
    assert instance_path.read_bytes() == instance_bytes
    assert len(env.ledger) == calls_before
    assert env.external.calls("destroy") == []
    assert env.external.calls("inspect") == []
    if scratch_kind == "symlink":
        assert private.is_symlink()
        assert (target / "keep.txt").read_text() == "keep"
    else:
        assert private.exists()
    with engine.single_runner(env.state):
        results = recovery_for(env).reconcile(operation_id=operation_id)
    if scratch_kind != "directory":
        assert not results[0].cleaned
        assert results[0].code == "FIXTURE_RECORD_INVALID"
        assert private.is_file() or private.is_symlink()
    else:
        assert results[0].cleaned
        assert not private.exists()
        assert not private.is_symlink()
    assert env.external.calls("destroy") == []
    assert env.external.calls("inspect") == []


@pytest.mark.parametrize("reference", ["missing", "malformed", "unclean"])
def test_f3_cleaned_operation_with_invalid_referenced_instance_is_uncertain(env, reference):
    store, operation_id, instance_ids = _cleaned_external_records(env)
    instance_id = instance_ids[0]
    operation_path = store.operation_path(operation_id)
    instance_path = store.instance_path(instance_id)
    private = store.private / instance_id
    if reference == "missing":
        instance_path.unlink()
    else:
        instance = store.read_instance(instance_id)
        if reference == "malformed":
            instance["spec"] = None
        else:
            instance["phase"] = FixturePhase.READY.value
            instance["cleanup"] = None
        atomic_json(instance_path, instance)
    operation_bytes = operation_path.read_bytes()
    instance_bytes = instance_path.read_bytes() if instance_path.exists() else None
    calls_before = len(env.ledger)
    view = store.redacted_operation(operation_id)
    assert view["phase"] == FixturePhase.UNCERTAIN.value
    assert view["error_code"] == "FIXTURE_RECORD_INVALID"
    assert operation_path.read_bytes() == operation_bytes
    if instance_bytes is None:
        assert not instance_path.exists()
    else:
        assert instance_path.read_bytes() == instance_bytes
    assert private.is_dir()
    assert len(env.ledger) == calls_before
    assert env.external.calls("destroy") == []
    assert env.external.calls("inspect") == []


def test_f3_scratch_free_cleaned_set_still_renders_cleaned(env):
    store, operation_id, instance_ids = _cleaned_external_records(env)
    instance_id = instance_ids[0]
    shutil.rmtree(store.private / instance_id)
    operation_path = store.operation_path(operation_id)
    instance_path = store.instance_path(instance_id)
    operation_bytes = operation_path.read_bytes()
    instance_bytes = instance_path.read_bytes()
    view = store.redacted_operation(operation_id)
    assert view["phase"] == FixturePhase.CLEANED.value
    assert view["error_code"] is None
    fixture = view["fixtures"][0]
    assert fixture["phase"] == FixturePhase.CLEANED.value
    assert fixture["error_code"] is None
    assert fixture["cleanup"] == {"destroyed": False, "disposition": "BORROWED_RELEASED"}
    assert operation_path.read_bytes() == operation_bytes
    assert instance_path.read_bytes() == instance_bytes
    assert env.external.calls("destroy") == []
    assert env.external.calls("inspect") == []


def _two_external_specs():
    return {"alpha": external_spec("alpha", "ALPHA_URL"), "beta": external_spec("beta", "BETA_URL")}


def _canonical_retained(result):
    return all(isinstance(item, str) and re.fullmatch(r"[0-9a-f]{32}", item) for item in result.retained_instance_ids)


def _mutate_instance(store, instance_id, mutation):
    record = store.read_instance(instance_id)
    mutation(record)
    store.write_instance(record)


def test_f1_valid_noncleaned_incomplete_error_is_record_invalid(env):
    store, operation_id, instance_ids = _cleaned_external_records(env)
    instance_id = instance_ids[0]

    def pending_incomplete(record):
        record["phase"] = FixturePhase.CLEANUP_PENDING.value
        record["cleanup"] = None
        record["error"] = {
            "code": "FIXTURE_CLEANUP_INCOMPLETE", "phase": FixturePhase.CLEANUP_PENDING.value,
        }

    with engine.single_runner(env.state):
        _mutate_instance(store, instance_id, pending_incomplete)
    operation_path = store.operation_path(operation_id)
    instance_path = store.instance_path(instance_id)
    operation_bytes = operation_path.read_bytes()
    instance_bytes = instance_path.read_bytes()
    calls_before = len(env.ledger)
    view = store.redacted_operation(operation_id)
    assert view["phase"] == FixturePhase.UNCERTAIN.value
    assert view["error_code"] == "FIXTURE_RECORD_INVALID"
    fixture = view["fixtures"][0]
    assert fixture["phase"] == FixturePhase.CLEANUP_PENDING.value
    assert fixture["error_code"] == "FIXTURE_CLEANUP_INCOMPLETE"
    assert operation_path.read_bytes() == operation_bytes
    assert instance_path.read_bytes() == instance_bytes
    assert (store.private / instance_id).is_dir()
    assert len(env.ledger) == calls_before
    assert env.external.calls("destroy") == []
    assert env.external.calls("inspect") == []


def test_f1_invalid_evidence_wins_over_scratch_incomplete(env):
    store, operation_id, instance_ids = _cleaned_external_records(env, fixture_ids=("alpha", "beta"))
    invalid_id, scratch_id = instance_ids

    def pending_incomplete(record):
        record["phase"] = FixturePhase.CLEANUP_PENDING.value
        record["cleanup"] = None
        record["error"] = {
            "code": "FIXTURE_CLEANUP_INCOMPLETE", "phase": FixturePhase.CLEANUP_PENDING.value,
        }

    with engine.single_runner(env.state):
        _mutate_instance(store, invalid_id, pending_incomplete)
    _scratch_file(env, scratch_id)
    view = store.redacted_operation(operation_id)
    assert view["phase"] == FixturePhase.UNCERTAIN.value
    assert view["error_code"] == "FIXTURE_RECORD_INVALID"
    by_id = {fixture["instance_id"]: fixture for fixture in view["fixtures"]}
    assert by_id[invalid_id]["error_code"] == "FIXTURE_CLEANUP_INCOMPLETE"
    assert by_id[scratch_id]["phase"] == FixturePhase.UNCERTAIN.value
    assert by_id[scratch_id]["error_code"] == "FIXTURE_CLEANUP_INCOMPLETE"


def test_f1_scratch_presence_decides_completion_for_valid_set(env):
    store, operation_id, instance_ids = _cleaned_external_records(env, fixture_ids=("alpha", "beta"))
    for instance_id in instance_ids:
        shutil.rmtree(store.private / instance_id)
    _scratch_file(env, instance_ids[1])
    view = store.redacted_operation(operation_id)
    assert view["phase"] == FixturePhase.UNCERTAIN.value
    assert view["error_code"] == "FIXTURE_RECORD_INVALID"
    by_id = {fixture["instance_id"]: fixture for fixture in view["fixtures"]}
    assert by_id[instance_ids[0]]["phase"] == FixturePhase.CLEANED.value
    assert by_id[instance_ids[1]]["phase"] == FixturePhase.UNCERTAIN.value
    assert by_id[instance_ids[1]]["error_code"] == "FIXTURE_RECORD_INVALID"
    shutil.rmtree(store.private / instance_ids[1])
    view = store.redacted_operation(operation_id)
    assert view["phase"] == FixturePhase.CLEANED.value
    assert view["error_code"] is None
    assert all(fixture["phase"] == FixturePhase.CLEANED.value for fixture in view["fixtures"])


def test_f2_swapped_instance_sequences_are_record_invalid(env):
    store, operation_id, instance_ids = _cleaned_external_records(env, fixture_ids=("alpha", "beta"))
    first, second = instance_ids
    first_path = store.instance_path(first)
    second_path = store.instance_path(second)
    first_record = store.read_instance(first)
    second_record = store.read_instance(second)
    assert (first_record["sequence"], second_record["sequence"]) == (0, 1)
    first_record["sequence"], second_record["sequence"] = 1, 0
    atomic_json(first_path, first_record)
    atomic_json(second_path, second_record)
    operation_path = store.operation_path(operation_id)
    operation_bytes = operation_path.read_bytes()
    first_bytes, second_bytes = first_path.read_bytes(), second_path.read_bytes()
    view = store.redacted_operation(operation_id)
    assert view["phase"] == FixturePhase.UNCERTAIN.value
    assert view["error_code"] == "FIXTURE_RECORD_INVALID"
    assert all(
        fixture["error_code"] == "FIXTURE_RECORD_INVALID" for fixture in view["fixtures"]
    )
    observed: list = []
    calls_before = len(env.ledger)
    with engine.single_runner(env.state):
        explicit = recovery_for(env, observe=lambda identity: observed.append(identity) or "EXITED").reconcile(
            operation_id=operation_id
        )
        full = recovery_for(env, observe=lambda identity: observed.append(identity) or "EXITED").reconcile()
    assert explicit[0].code == "FIXTURE_RECORD_INVALID"
    assert not explicit[0].cleaned
    assert _canonical_retained(explicit[0])
    affected = [
        result for result in full
        if result.operation_id == operation_id and result.code == "FIXTURE_RECORD_INVALID"
    ]
    assert affected and not any(result.cleaned for result in affected)
    assert operation_path.read_bytes() == operation_bytes
    assert first_path.read_bytes() == first_bytes
    assert second_path.read_bytes() == second_bytes
    assert read_operation(env, operation_id)["phase"] == FixturePhase.CLEANED.value
    assert observed == []
    assert len(env.ledger) == calls_before
    assert (store.private / first).is_dir() and (store.private / second).is_dir()

    first_record["sequence"], second_record["sequence"] = 0, 1
    atomic_json(first_path, first_record)
    atomic_json(second_path, second_record)
    for instance_id in instance_ids:
        shutil.rmtree(store.private / instance_id)
    view = store.redacted_operation(operation_id)
    assert view["phase"] == FixturePhase.CLEANED.value
    with engine.single_runner(env.state):
        recovered = recovery_for(env).reconcile(operation_id=operation_id)
    assert recovered[0].cleaned
    assert set(recovered[0].cleaned_instance_ids) == set(instance_ids)


def test_f2_swapped_sequence_stales_session_before_callbacks(env):
    with engine.single_runner(env.state):
        session = prepare(
            manager_for(env), env, fixture_ids=("alpha", "beta"), specs=_two_external_specs()
        )
        store = FixtureStore(env.state)
        operation = store.read_operation("D04-F-001-CODE")
        first, second = operation["instance_ids"]
        first_record, second_record = store.read_instance(first), store.read_instance(second)
        first_record["sequence"], second_record["sequence"] = 1, 0
        store.write_instance(first_record)
        store.write_instance(second_record)
        callbacks: list[str] = []
        with pytest.raises(FixtureLifecycleError, match="FIXTURE_SESSION_STALE"):
            session.run_workload(
                qualify=lambda connections: callbacks.append("qualify"),
                admit=lambda: callbacks.append("admit"),
                launch=lambda: callbacks.append("launch"),
                quiesce=lambda identity, timeout: callbacks.append("quiesce"),
                observe=lambda identity: "EXITED",
            )
        assert callbacks == []


def test_f3_displaced_noncanonical_instance_id_is_not_retained(env):
    marker = "noncanonical-" + "embedded-marker"
    with engine.single_runner(env.state):
        prepare(
            manager_for(env), env, specs={"beta": external_spec("beta", "BETA_URL")},
            operation_id="D04-G-001-VERIFY", pr_id="D04-G", stage="VERIFY",
        )
        prepare(manager_for(env), env, specs={"alpha": external_spec()})
        store = FixtureStore(env.state)
        operation = store.read_operation("D04-F-001-CODE")
        instance_id = operation["instance_ids"][0]

        record = store.read_instance(instance_id)
        record["instance_id"] = marker
        operation_path = store.operation_path("D04-F-001-CODE")
        instance_path = store.instance_path(instance_id)
        atomic_json(instance_path, record)
        operation_bytes = operation_path.read_bytes()
        instance_bytes = instance_path.read_bytes()
        calls_before = len(env.ledger)
    with engine.single_runner(env.state):
        explicit = recovery_for(env).reconcile(operation_id="D04-F-001-CODE")
        full = recovery_for(env).reconcile()
    affected = [result for result in full if result.operation_id == "D04-F-001-CODE"]
    assert explicit[0].code == "FIXTURE_RECORD_INVALID"
    assert not explicit[0].cleaned
    assert affected and all(not result.cleaned for result in affected)
    for result in (explicit[0], *affected):
        assert marker not in result.retained_instance_ids
        assert _canonical_retained(result)
    assert operation_path.read_bytes() == operation_bytes
    assert instance_path.read_bytes() == instance_bytes
    assert (store.private / instance_id).is_dir()
    assert len(env.ledger) == calls_before
    assert env.external.calls("destroy") == []
    by_id = {result.operation_id: result for result in full if result.operation_id}
    assert by_id["D04-G-001-VERIFY"].cleaned


def test_f3_invalid_operation_list_ids_are_not_displayed(env):
    marker = "list-marker-" + "not-an-id"
    untrusted = "a" * 32
    with engine.single_runner(env.state):
        prepare(manager_for(env), env, specs={"alpha": external_spec()})
        store = FixtureStore(env.state)
        operation = store.read_operation("D04-F-001-CODE")
        real_ids = list(operation["instance_ids"])
        operation["instance_ids"] = [marker, untrusted]
        store.write_operation(operation)
        canonical = store.operation_path("D04-F-001-CODE")
        duplicate = store.operation_path("D04-F-002-CODE")
        duplicate.write_bytes(canonical.read_bytes())
        duplicate.chmod(0o600)
        operation_bytes = canonical.read_bytes()
        duplicate_bytes = duplicate.read_bytes()
        calls_before = len(env.ledger)
    with engine.single_runner(env.state):
        explicit = recovery_for(env).reconcile(operation_id="D04-F-001-CODE")
        full = recovery_for(env).reconcile()
    affected = [result for result in full if result.operation_id == "D04-F-001-CODE"]
    assert explicit[0].code == "FIXTURE_RECORD_INVALID"
    assert not explicit[0].cleaned
    assert affected and all(not result.cleaned for result in affected)
    for result in (explicit[0], *affected):
        assert marker not in result.retained_instance_ids
        assert untrusted not in result.retained_instance_ids
        assert _canonical_retained(result)
    assert set(real_ids) <= set(explicit[0].retained_instance_ids)
    assert canonical.read_bytes() == operation_bytes
    assert duplicate.read_bytes() == duplicate_bytes
    assert all((store.private / instance_id).is_dir() for instance_id in real_ids)
    assert len(env.ledger) == calls_before
    assert env.external.calls("destroy") == []


def test_f3_anomaly_with_malformed_embedded_text_is_redacted(env):
    marker = "malformed embedded " + "operation text"
    with engine.single_runner(env.state):
        prepare(manager_for(env), env, specs={"alpha": external_spec()})
        store = FixtureStore(env.state)
        operation = store.read_operation("D04-F-001-CODE")
        instance_id = operation["instance_ids"][0]

        def embed_marker(record):
            record["operation_id"] = marker

        _mutate_instance(store, instance_id, embed_marker)
        operation_path = store.operation_path("D04-F-001-CODE")
        atomic_json(operation_path, {"schema": SCHEMA})
        instance_path = store.instance_path(instance_id)
        operation_bytes = operation_path.read_bytes()
        instance_bytes = instance_path.read_bytes()
        calls_before = len(env.ledger)
    with engine.single_runner(env.state):
        results = recovery_for(env).reconcile()
    assert results
    assert all(_canonical_retained(result) for result in results)
    assert all(marker not in result.retained_instance_ids for result in results)
    anomaly = [
        result for result in results
        if result.operation_id is None and instance_id in result.retained_instance_ids
    ]
    assert anomaly
    assert all(result.code == "FIXTURE_RECORD_INVALID" for result in anomaly)
    assert all("unavailable" not in result.retained_instance_ids for result in results)
    assert operation_path.read_bytes() == operation_bytes
    assert instance_path.read_bytes() == instance_bytes
    assert len(env.ledger) == calls_before
    assert env.external.calls("destroy") == []


# ---------------------------------------------------------------------------
# F4: every selected constructed spec is parsed before allocation or effects
# ---------------------------------------------------------------------------


def _constructed_spec(
    fixture_id: str, *, settings=None, readiness=None, exports=None, timeout: int = 60
) -> FixtureSpec:
    return FixtureSpec(
        fixture_id,
        "external",
        timeout,
        {"environment": ["ALPHA_URL"]} if settings is None else settings,
        {"type": "http", "endpoint": "${env.ALPHA_URL}"} if readiness is None else readiness,
        {"ALPHA_URL": "${env.ALPHA_URL}"} if exports is None else exports,
    )


INVALID_SPEC_CASES = [
    ("settings", lambda fixture_id: _constructed_spec(fixture_id, settings={})),
    ("readiness", lambda fixture_id: _constructed_spec(fixture_id, readiness={"type": "bogus"})),
    ("exports", lambda fixture_id: _constructed_spec(fixture_id, exports={"lowercase": "${env.ALPHA_URL}"})),
    ("timeout", lambda fixture_id: _constructed_spec(fixture_id, timeout=0)),
    ("non-string-key", lambda fixture_id: _constructed_spec(
        fixture_id, settings={"environment": ["ALPHA_URL"], 7: "value"}
    )),
    ("non-primitive", lambda fixture_id: _constructed_spec(
        fixture_id, settings={"environment": ["ALPHA_URL"], "unsupported": object()}
    )),
]


@pytest.mark.parametrize("name, factory", INVALID_SPEC_CASES, ids=[case[0] for case in INVALID_SPEC_CASES])
@pytest.mark.parametrize("position", ["first", "last"])
def test_f4_constructed_specs_are_validated_before_effects(env, name, factory, position):
    invalid_id = "broken"
    invalid = factory(invalid_id)
    valid = external_spec("alpha", "ALPHA_URL")
    if position == "first":
        fixture_ids = [invalid_id, "alpha"]
        specs = {invalid_id: invalid, "alpha": valid}
    else:
        fixture_ids = ["alpha", invalid_id]
        specs = {"alpha": valid, invalid_id: invalid}
    with engine.single_runner(env.state):
        with pytest.raises(FixtureLifecycleError, match="FIXTURE_CONFIG_INVALID"):
            prepare(manager_for(env), env, fixture_ids=fixture_ids, specs=specs)
    assert env.ledger == []
    store = FixtureStore(env.state)
    assert store.operation_paths() == []
    assert store.instance_paths() == []
    assert not (env.state / "fixtures").exists()


def test_f4_valid_parsed_external_and_owned_specs_still_prepare(env):
    with engine.single_runner(env.state):
        session = prepare(
            manager_for(env), env, fixture_ids=("container", "alpha"),
            specs={"container": owned_spec(), "alpha": external_spec()},
        )
        assert [connection.environment for connection in session.connections]
        assert len(session.connections) == 2


# Correction Cycle 5: allocation identity and scratch ordering.


def test_allocation_reserves_ids_and_providers_see_all_intents_and_scratch(env, monkeypatch):
    first, second = "a" * 32, "b" * 32
    draws = iter((first, first, second))
    monkeypatch.setattr(fixture_lifecycle.secrets, "token_hex", lambda size: next(draws))
    store = FixtureStore(env.state)
    seen = []

    def check(_instance_id):
        operation = read_operation(env, "D04-F-001-CODE")
        records = read_instances(env, "D04-F-001-CODE")
        assert operation["instance_ids"] == [first, second]
        assert all(record is not None for record in records)
        assert records[1]["phase"] in (FixturePhase.INTENT.value, FixturePhase.PROVISIONING.value)
        assert all((store.private / identity).is_dir() for identity in (first, second))
        assert [record["context"]["private_directory"] for record in records] == [
            str(store.private / identity) for identity in (first, second)
        ]
        seen.append(_instance_id)

    env.external.on_provision = check
    with engine.single_runner(env.state):
        prepare(manager_for(env), env, specs={
            "alpha": external_spec("alpha", "ALPHA_URL"),
            "beta": external_spec("beta", "BETA_URL"),
        })
    assert seen == [first, second]
    assert [path.stem for path in store.instance_paths()] == [first, second]


@pytest.mark.parametrize("occupied_kind", ["record", "directory", "symlink"])
def test_allocation_skips_occupied_record_or_private_path(env, monkeypatch, occupied_kind):
    occupied, free = "c" * 32, "d" * 32
    store = FixtureStore(env.state)
    with engine.single_runner(env.state):
        store._ensure_root()
        if occupied_kind == "record":
            path = store.instance_path(occupied)
            path.write_bytes(b"occupied record")
        elif occupied_kind == "directory":
            path = store.private / occupied
            path.mkdir(mode=0o700)
            (path / "marker").write_bytes(b"occupied directory")
        else:
            path = store.private / occupied
            path.symlink_to(env.tmp_path / "missing-target")
        before = path.lstat()
        contents = (path / "marker").read_bytes() if occupied_kind == "directory" else (
            path.read_bytes() if occupied_kind == "record" else os.readlink(path)
        )
        draws = iter((occupied, free))
        monkeypatch.setattr(fixture_lifecycle.secrets, "token_hex", lambda size: next(draws))
        if occupied_kind == "record":
            assert store.new_instance_id() == free
            assert store.operation_paths() == []
        else:
            prepare(manager_for(env), env)
            assert read_operation(env, "D04-F-001-CODE")["instance_ids"] == [free]
        assert path.lstat().st_ino == before.st_ino
        if occupied_kind == "directory":
            assert (path / "marker").read_bytes() == contents
        elif occupied_kind == "record":
            assert path.read_bytes() == contents
        else:
            assert os.readlink(path) == contents


def test_allocation_exhaustion_fails_before_intent(env, monkeypatch):
    occupied = "e" * 32
    store = FixtureStore(env.state)
    with engine.single_runner(env.state):
        store._ensure_root()
        (store.private / occupied).mkdir(mode=0o700)
        monkeypatch.setattr(fixture_lifecycle.secrets, "token_hex", lambda size: occupied)
        with pytest.raises(FixtureLifecycleError, match="FIXTURE_IDENTITY_MISMATCH"):
            prepare(manager_for(env), env)
        assert store.operation_paths() == []
        assert store.instance_paths() == []
        assert sorted(path.name for path in store.private.iterdir()) == [occupied]
        assert env.ledger == []


@pytest.mark.parametrize("bad_value", ["A" * 32, "short", None])
def test_allocation_rejects_malformed_generated_id_before_intent(env, monkeypatch, bad_value):
    monkeypatch.setattr(fixture_lifecycle.secrets, "token_hex", lambda size: bad_value)
    with engine.single_runner(env.state):
        with pytest.raises(FixtureLifecycleError, match="FIXTURE_RECORD_INVALID"):
            prepare(manager_for(env), env)
        store = FixtureStore(env.state)
        assert store.operation_paths() == store.instance_paths() == []
        assert list(store.private.iterdir()) == []
        assert env.ledger == []


def test_allocation_unreadable_candidate_path_fails_closed(env, monkeypatch):
    candidate = "f" * 32
    monkeypatch.setattr(fixture_lifecycle.secrets, "token_hex", lambda size: candidate)
    store = FixtureStore(env.state)
    original = Path.lstat

    def unreadable(path):
        if path == store.instance_path(candidate):
            raise PermissionError("synthetic unreadable candidate")
        return original(path)

    monkeypatch.setattr(Path, "lstat", unreadable)
    with engine.single_runner(env.state):
        with pytest.raises(FixtureLifecycleError, match="FIXTURE_RECORD_INVALID"):
            prepare(manager_for(env), env)
        assert store.operation_paths() == store.instance_paths() == []
        assert list(store.private.iterdir()) == []
        assert env.ledger == []


@pytest.mark.parametrize("recovery_mode", ["explicit", "scan"])
@pytest.mark.parametrize("boundary", ["before_operation", "after_operation", "first_instance",
                                      "before_mkdir", "after_first_mkdir"])
def test_scratch_intent_crash_boundaries_recover_from_pinned_records(env, boundary, recovery_mode):
    with engine.single_runner(env.state):
        manager = manager_for(env)
        store = manager.store
        if boundary == "before_operation":
            crash_writes(store, operation_after=0)
        elif boundary == "after_operation":
            crash_writes(store, operation_after_phase=FixturePhase.INTENT.value)
        elif boundary == "first_instance":
            crash_writes(store, instance_after_phase=FixturePhase.INTENT.value)
        else:
            original = store.private_directory
            count = 0

            def crash_directory(operation_id, instance_id):
                nonlocal count
                if boundary == "before_mkdir" or count == 1:
                    raise SimulatedCrash()
                count += 1
                return original(operation_id, instance_id)

            store.private_directory = crash_directory
        with pytest.raises(SimulatedCrash):
            prepare(manager, env, specs={
                "alpha": external_spec("alpha", "ALPHA_URL"),
                "container": owned_spec(),
            })
        operation = read_operation(env, "D04-F-001-CODE")
        paths = [] if operation is None else [store.private / identity for identity in operation["instance_ids"]]
        assert sum(path.is_dir() for path in paths) == (1 if boundary == "after_first_mkdir" else 0)
        assert env.ledger == []
        if operation is None:
            assert store.instance_paths() == []
        else:
            before = _state_bytes(env.state)
    if operation is None:
        return
    with engine.single_runner(env.state):
        recovery = recovery_for(env)
        results = recovery.reconcile(**({"operation_id": "D04-F-001-CODE"} if recovery_mode == "explicit" else {}))
        assert len(results) == 1
        if boundary in ("after_operation", "first_instance"):
            assert results[0].phase == FixturePhase.UNCERTAIN.value
            assert results[0].code == "FIXTURE_RECORD_INVALID"
            assert _state_bytes(env.state) == before
            assert env.ledger == []
        else:
            assert results[0].cleaned
            assert read_operation(env, "D04-F-001-CODE")["instance_ids"] == operation["instance_ids"]
            assert all(not path.exists() for path in paths)
            assert len(env.compose.calls("inspect")) >= 1
            assert env.compose.calls("provision") == []
            assert env.compose.calls("destroy") == []
            assert env.external.calls("inspect") == []


@pytest.mark.parametrize("failed_index", [0, 1])
def test_scratch_creation_oserror_quarantines_absent_selected_scratch(env, failed_index):
    with engine.single_runner(env.state):
        manager = manager_for(env)
        original = manager.store.private_directory
        calls = 0

        def fail_directory(operation_id, instance_id):
            nonlocal calls
            index = calls
            calls += 1
            if index == failed_index:
                raise OSError("synthetic directory failure")
            return original(operation_id, instance_id)

        manager.store.private_directory = fail_directory
        with pytest.raises(FixturePreparationError, match="FIXTURE_RECORD_INVALID") as caught:
            prepare(manager, env, specs={
                "alpha": external_spec("alpha", "ALPHA_URL"),
                "container": owned_spec(),
            })
        operation = read_operation(env, "D04-F-001-CODE")
        records = read_instances(env, "D04-F-001-CODE")
        assert caught.value.evidence["cleanup_phase"] == FixturePhase.UNCERTAIN.value
        assert operation["phase"] == FixturePhase.UNCERTAIN.value
        assert all(record["phase"] == FixturePhase.UNCERTAIN.value for record in records)
        assert sum((manager.store.private / record["instance_id"]).is_dir() for record in records) == failed_index
        assert env.compose.calls("provision") == []
        assert env.external.calls("provision") == []
        assert env.compose.calls("destroy") == []
        assert env.external.calls("destroy") == []
        assert env.compose.calls("inspect") == []
    with engine.single_runner(env.state):
        assert recovery_for(env).reconcile(operation_id="D04-F-001-CODE")[0].code == "FIXTURE_RECORD_INVALID"


def test_scratch_creation_failure_retains_uncertain_owned_resource(env):
    with engine.single_runner(env.state):
        manager = manager_for(env)

        def fail_directory(operation_id, instance_id):
            env.compose.status_override[instance_id] = FixtureStatus.UNKNOWN
            raise OSError("synthetic directory failure")

        manager.store.private_directory = fail_directory
        with pytest.raises(FixturePreparationError, match="FIXTURE_RECORD_INVALID") as caught:
            prepare(manager, env, specs={"container": owned_spec()})
        assert caught.value.evidence["cleanup_phase"] == FixturePhase.UNCERTAIN.value
        assert read_operation(env, "D04-F-001-CODE")["phase"] == FixturePhase.UNCERTAIN.value
        assert read_instances(env, "D04-F-001-CODE")[0]["phase"] == FixturePhase.UNCERTAIN.value
        assert env.compose.calls("provision") == env.compose.calls("destroy") == []
        before = _state_bytes(env.state)
    with engine.single_runner(env.state):
        result = recovery_for(env).reconcile(operation_id="D04-F-001-CODE")[0]
        assert result.phase == FixturePhase.UNCERTAIN.value
        assert _state_bytes(env.state) == before
        assert env.compose.calls("inspect") == []


def test_late_scratch_collision_retains_occupant_and_uncertain_records(env):
    with engine.single_runner(env.state):
        manager = manager_for(env)
        original = manager.store.private_directory
        occupant = None

        def collide(operation_id, instance_id):
            nonlocal occupant
            occupant = manager.store.private / instance_id
            occupant.mkdir(mode=0o700)
            (occupant / "marker").write_bytes(b"unrelated occupant")
            return original(operation_id, instance_id)

        manager.store.private_directory = collide
        with pytest.raises(FixturePreparationError, match="FIXTURE_RECORD_INVALID") as caught:
            prepare(manager, env, specs={"alpha": external_spec()})
        assert occupant is not None
        assert (occupant / "marker").read_bytes() == b"unrelated occupant"
        assert caught.value.evidence["cleanup_phase"] == FixturePhase.UNCERTAIN.value
        operation = read_operation(env, "D04-F-001-CODE")
        record = read_instances(env, "D04-F-001-CODE")[0]
        assert operation["phase"] == record["phase"] == FixturePhase.UNCERTAIN.value
        before = _state_bytes(env.state)
        assert env.ledger == []
    with engine.single_runner(env.state):
        result = recovery_for(env).reconcile(operation_id="D04-F-001-CODE")[0]
        assert result.phase == FixturePhase.UNCERTAIN.value
        assert _state_bytes(env.state) == before
        assert (occupant / "marker").read_bytes() == b"unrelated occupant"
        assert env.ledger == []
        with pytest.raises(FixturePreparationError, match="FIXTURE_RECOVERY_REQUIRED"):
            prepare(
                manager_for(env), env, operation_id="D04-G-001-CODE", pr_id="D04-G",
                specs={"beta": external_spec("beta", "BETA_URL")},
            )
        assert _state_bytes(env.state) == before
        assert env.ledger == []


# Correction Cycle 6: scratch ownership survives crashes and session callbacks.


def test_owned_scratch_markers_precede_first_provider_callback(env, monkeypatch):
    store = FixtureStore(env.state)
    original_fsync = os.fsync
    syncs = []

    def recording_fsync(descriptor):
        syncs.append(os.readlink(f"/proc/self/fd/{descriptor}"))
        return original_fsync(descriptor)

    monkeypatch.setattr(fixture_lifecycle.os, "fsync", recording_fsync)

    def check(_instance_id):
        operation = read_operation(env, "D04-F-001-CODE")
        records = read_instances(env, "D04-F-001-CODE")
        assert len(records) == 2
        for record in records:
            path = store.private / record["instance_id"]
            marker = path / fixture_lifecycle._SCRATCH_MARKER
            assert path.stat().st_mode & 0o777 == 0o700
            assert marker.stat().st_mode & 0o777 == 0o600
            assert json.loads(marker.read_text()) == {
                "version": 1, "operation_id": operation["operation_id"],
                "instance_id": record["instance_id"],
                "st_dev": path.stat().st_dev, "st_ino": path.stat().st_ino,
            }
            assert str(path / fixture_lifecycle._SCRATCH_MARKER_PENDING) in syncs
            marker_sync = syncs.index(str(path / fixture_lifecycle._SCRATCH_MARKER_PENDING))
            child_sync = syncs.index(str(path), marker_sync + 1)
            parent_sync = syncs.index(str(store.private), child_sync + 1)
            assert marker_sync < child_sync < parent_sync

    env.external.on_provision = check
    with engine.single_runner(env.state):
        session = prepare(manager_for(env), env, specs={
            "alpha": external_spec("alpha", "ALPHA_URL"),
            "beta": external_spec("beta", "BETA_URL"),
        })
        session.abort()
    assert len(env.external.calls("provision")) == 2
    assert env.external.calls("destroy") == []


@pytest.mark.parametrize("boundary", ["before_operation", "after_operation"])
@pytest.mark.parametrize("mode", ["explicit", "scan"])
def test_collision_uncertainty_crash_quarantines_without_effects(env, boundary, mode):
    with engine.single_runner(env.state):
        manager = manager_for(env)
        original_directory = manager.store.private_directory
        original_write = manager.store.write_operation
        occupant = None

        def collide(operation_id, instance_id):
            nonlocal occupant
            occupant = manager.store.private / instance_id
            occupant.mkdir(mode=0o700)
            (occupant / "foreign").write_bytes(b"keep")
            return original_directory(operation_id, instance_id)

        def crash_uncertainty(record):
            if record["phase"] == FixturePhase.UNCERTAIN.value and boundary == "before_operation":
                raise SimulatedCrash()
            original_write(record)
            if record["phase"] == FixturePhase.UNCERTAIN.value:
                raise SimulatedCrash()

        manager.store.private_directory = collide
        manager.store.write_operation = crash_uncertainty
        with pytest.raises(SimulatedCrash):
            prepare(manager, env)
        assert occupant is not None
        before = occupant.stat().st_ino
        del manager.store.write_operation
    with engine.single_runner(env.state):
        result = recovery_for(env).reconcile(**(
            {"operation_id": "D04-F-001-CODE"} if mode == "explicit" else {}
        ))[0]
    assert result.code == "FIXTURE_RECORD_INVALID"
    assert result.phase == FixturePhase.UNCERTAIN.value
    assert occupant.stat().st_ino == before
    assert (occupant / "foreign").read_bytes() == b"keep"
    assert env.ledger == []


@pytest.mark.parametrize("failure", ["crash_before_marker", "fsync_error"])
def test_marker_publication_failure_retains_unproven_directory(env, monkeypatch, failure):
    original_open = os.open
    original_fsync = os.fsync

    def fail_open(path, *args, **kwargs):
        if path == fixture_lifecycle._SCRATCH_MARKER_PENDING and failure == "crash_before_marker":
            raise SimulatedCrash()
        return original_open(path, *args, **kwargs)

    def fail_fsync(descriptor):
        if (failure == "fsync_error" and
            os.readlink(f"/proc/self/fd/{descriptor}").endswith(fixture_lifecycle._SCRATCH_MARKER_PENDING)):
            raise OSError("synthetic marker fsync failure")
        return original_fsync(descriptor)

    with engine.single_runner(env.state):
        manager = manager_for(env)
        monkeypatch.setattr(fixture_lifecycle.os, "open", fail_open)
        monkeypatch.setattr(fixture_lifecycle.os, "fsync", fail_fsync)
        if failure == "crash_before_marker":
            with pytest.raises(SimulatedCrash):
                prepare(manager, env)
        else:
            with pytest.raises(FixturePreparationError) as caught:
                prepare(manager, env)
            assert caught.value.code == "FIXTURE_RECORD_INVALID"
            assert caught.value.cleanup_phase == FixturePhase.UNCERTAIN.value
        monkeypatch.undo()
        record = read_instances(env, "D04-F-001-CODE")[0]
        path = manager.store.private / record["instance_id"]
        inode = path.stat().st_ino
        assert env.external.calls("provision") == []
    with engine.single_runner(env.state):
        result = recovery_for(env).reconcile(operation_id="D04-F-001-CODE")[0]
    assert result.code == "FIXTURE_RECORD_INVALID"
    assert path.stat().st_ino == inode
    assert env.ledger == []


def test_marker_publication_never_replaces_late_foreign_marker(env, monkeypatch):
    original_link = os.link
    occupant = None

    def collide(source, destination, *args, **kwargs):
        nonlocal occupant
        if source == fixture_lifecycle._SCRATCH_MARKER_PENDING:
            child = kwargs["dst_dir_fd"]
            descriptor = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=child)
            try:
                os.write(descriptor, b"foreign marker")
            finally:
                os.close(descriptor)
            occupant = os.stat(destination, dir_fd=child).st_ino
        return original_link(source, destination, *args, **kwargs)

    with engine.single_runner(env.state):
        monkeypatch.setattr(fixture_lifecycle.os, "link", collide)
        with pytest.raises(FixturePreparationError, match="FIXTURE_RECORD_INVALID"):
            prepare(manager_for(env), env)
        monkeypatch.undo()
        record = read_instances(env, "D04-F-001-CODE")[0]
        marker = FixtureStore(env.state).private / record["instance_id"] / fixture_lifecycle._SCRATCH_MARKER
        assert marker.stat().st_ino == occupant
        assert marker.read_bytes() == b"foreign marker"
        assert env.ledger == []
        result = recovery_for(env).reconcile(operation_id="D04-F-001-CODE")[0]
        assert result.code == "FIXTURE_RECORD_INVALID"
        assert marker.read_bytes() == b"foreign marker"


def test_failed_creation_never_adopts_matching_preexisting_marker(env):
    with engine.single_runner(env.state):
        manager = manager_for(env)
        original = manager.store.private_directory
        occupant = None

        def collide_with_matching_marker(operation_id, instance_id):
            nonlocal occupant
            occupant = manager.store.private / instance_id
            occupant.mkdir(mode=0o700)
            metadata = occupant.stat()
            marker = occupant / fixture_lifecycle._SCRATCH_MARKER
            marker.write_bytes(json.dumps({
                "version": 1, "operation_id": operation_id, "instance_id": instance_id,
                "st_dev": metadata.st_dev, "st_ino": metadata.st_ino,
            }, sort_keys=True, separators=(",", ":")).encode())
            marker.chmod(0o600)
            return original(operation_id, instance_id)

        manager.store.private_directory = collide_with_matching_marker
        with pytest.raises(FixturePreparationError, match="FIXTURE_RECORD_INVALID"):
            prepare(manager, env)
        assert occupant is not None
        inode = occupant.stat().st_ino
        assert read_operation(env, "D04-F-001-CODE")["phase"] == FixturePhase.UNCERTAIN.value
        assert env.ledger == []
        result = recovery_for(env).reconcile(operation_id="D04-F-001-CODE")[0]
        assert result.phase == FixturePhase.UNCERTAIN.value
        assert occupant.stat().st_ino == inode


@pytest.mark.parametrize("kind", ["missing", "symlink", "file", "markerless", "altered", "copied", "unreadable"])
@pytest.mark.parametrize("action", ["run", "abort"])
def test_stale_scratch_rejects_session_before_effects(env, kind, action):
    with engine.single_runner(env.state):
        session = prepare(manager_for(env), env)
        store = FixtureStore(env.state)
        record = read_instances(env, "D04-F-001-CODE")[0]
        path = store.private / record["instance_id"]
        marker = path / fixture_lifecycle._SCRATCH_MARKER
        if kind in ("missing", "symlink", "file", "markerless", "copied"):
            saved = marker.read_bytes()
            # Keep the old inode allocated while building a different object.
            held_directory = os.open(path, os.O_RDONLY | os.O_DIRECTORY) if kind == "copied" else None
            shutil.rmtree(path)
            if kind == "symlink":
                target = env.tmp_path / "foreign"
                target.mkdir()
                path.symlink_to(target, target_is_directory=True)
            elif kind == "file":
                path.write_bytes(b"foreign")
            elif kind in ("markerless", "copied"):
                path.mkdir(mode=0o700)
                if kind == "copied":
                    marker.write_bytes(saved)
                    marker.chmod(0o600)
            if held_directory is not None:
                os.close(held_directory)
        elif kind == "altered":
            marker.write_bytes(b"{}")
        else:
            marker.chmod(0)
        before = None if kind == "unreadable" else _state_bytes(env.state)
        callbacks = []
        with pytest.raises(FixtureLifecycleError, match="FIXTURE_SESSION_STALE"):
            if action == "abort":
                session.abort()
            else:
                session.run_workload(
                    qualify=lambda _: callbacks.append("qualify"),
                    admit=lambda: callbacks.append("admit"),
                    launch=lambda: callbacks.append("launch"),
                    quiesce=lambda *_: callbacks.append("quiesce"),
                )
        assert callbacks == []
        if kind == "unreadable":
            assert marker.stat().st_mode & 0o777 == 0
        else:
            assert _state_bytes(env.state) == before
        assert env.external.calls("destroy") == []


@pytest.mark.parametrize("boundary", ["qualify", "admit"])
def test_callback_replaces_scratch_before_next_boundary(env, boundary):
    with engine.single_runner(env.state):
        session = prepare(manager_for(env), env)
        store = FixtureStore(env.state)
        record = read_instances(env, "D04-F-001-CODE")[0]
        path = store.private / record["instance_id"]
        callbacks = []

        def replace():
            shutil.rmtree(path)
            path.mkdir(mode=0o700)
            (path / "foreign").write_bytes(b"keep")

        def qualify(_):
            callbacks.append("qualify")
            if boundary == "qualify":
                replace()

        def admit():
            callbacks.append("admit")
            if boundary == "admit":
                replace()

        expected = FixtureLifecycleError if boundary == "qualify" else FixtureExecutionError
        with pytest.raises(expected, match="FIXTURE_SESSION_STALE"):
            session.run_workload(
                qualify=qualify, admit=admit, launch=lambda: callbacks.append("launch"),
                quiesce=lambda *_: callbacks.append("quiesce"),
            )
        assert callbacks == (["qualify"] if boundary == "qualify" else ["qualify", "admit"])
        assert (path / "foreign").read_bytes() == b"keep"
        assert env.external.calls("destroy") == []


@pytest.mark.parametrize("mode", ["explicit", "scan"])
def test_collision_crash_between_instance_uncertainty_writes_retains_all(env, mode):
    with engine.single_runner(env.state):
        manager = manager_for(env)
        original_directory = manager.store.private_directory
        original_write = manager.store.write_instance
        calls = 0
        occupant = None

        def second_collides(operation_id, instance_id):
            nonlocal calls, occupant
            calls += 1
            if calls == 2:
                occupant = manager.store.private / instance_id
                occupant.mkdir(mode=0o700)
                (occupant / "foreign").write_bytes(b"keep")
            return original_directory(operation_id, instance_id)

        def crash_after_first_instance(record):
            original_write(record)
            if record["phase"] == FixturePhase.UNCERTAIN.value:
                raise SimulatedCrash()

        manager.store.private_directory = second_collides
        manager.store.write_instance = crash_after_first_instance
        with pytest.raises(SimulatedCrash):
            prepare(manager, env, specs={
                "alpha": external_spec("alpha", "ALPHA_URL"),
                "container": owned_spec(),
            })
        assert occupant is not None
        other = manager.store.private / read_operation(env, "D04-F-001-CODE")["instance_ids"][0]
        assert other.is_dir()
        del manager.store.write_instance
    with engine.single_runner(env.state):
        result = recovery_for(env).reconcile(**(
            {"operation_id": "D04-F-001-CODE"} if mode == "explicit" else {}
        ))[0]
    assert result.code == "FIXTURE_RECORD_INVALID"
    assert (occupant / "foreign").read_bytes() == b"keep"
    assert other.is_dir()
    assert env.ledger == []


@pytest.mark.parametrize("phase", [FixturePhase.CLEANUP_PENDING.value, FixturePhase.CLEANED.value])
def test_unproven_scratch_preserves_proven_cleanup_outcome(env, phase):
    with engine.single_runner(env.state):
        manager = manager_for(env)
        prepare(manager, env, specs={"container": owned_spec()})
        store = manager.store
        operation = store.read_operation("D04-F-001-CODE")
        record = store.read_instance(operation["instance_ids"][0])
        record["phase"] = phase
        record["cleanup"] = {"kind": "OWNED", "destroyed": True, "disposition": "DESTROYED"}
        store.write_instance(record)
        operation["phase"] = phase
        store.write_operation(operation)
        path = store.private / record["instance_id"]
        shutil.rmtree(path)
        path.mkdir(mode=0o700)
        (path / "foreign").write_bytes(b"keep")
        before_calls = len(env.ledger)
        result = recovery_for(env).reconcile(operation_id="D04-F-001-CODE")[0]
        assert result.code == "FIXTURE_RECORD_INVALID"
        assert result.phase == FixturePhase.UNCERTAIN.value
        assert store.read_instance(record["instance_id"])["cleanup"] == record["cleanup"]
        assert (path / "foreign").read_bytes() == b"keep"
        assert len(env.ledger) == before_calls


@pytest.mark.parametrize("callback", ["validate", "provision", "await_ready"])
@pytest.mark.parametrize("outcome", ["return", "error", "interrupt"])
def test_provider_callback_quarantines_other_selected_scratch(env, monkeypatch, callback, outcome):
    manager = manager_for(env)
    original = getattr(env.external, callback)
    original_write_instance = manager.store.write_instance
    occupant = []

    def operation_first(record):
        if record["phase"] == FixturePhase.UNCERTAIN.value:
            assert read_operation(env, "D04-F-001-CODE")["phase"] == FixturePhase.UNCERTAIN.value
        return original_write_instance(record)

    def changed(*args):
        result = original(*args)
        if not occupant:
            records = read_instances(env, "D04-F-001-CODE")
            path = manager.store.private / records[1]["instance_id"]
            shutil.rmtree(path)
            path.mkdir(mode=0o700)
            (path / "foreign").write_bytes(b"keep")
            occupant.append((path, path.stat().st_ino))
            if outcome == "error":
                raise RuntimeError("provider failure")
            if outcome == "interrupt":
                raise KeyboardInterrupt
        return result

    monkeypatch.setattr(env.external, callback, changed)
    monkeypatch.setattr(manager.store, "write_instance", operation_first)
    with engine.single_runner(env.state):
        with pytest.raises(FixturePreparationError) as caught:
            prepare(manager, env, specs={
                "alpha": external_spec("alpha", "ALPHA_URL"),
                "beta": external_spec("beta", "BETA_URL"),
            })
        assert caught.value.code == "FIXTURE_RECORD_INVALID"
        assert caught.value.cleanup_phase == FixturePhase.UNCERTAIN.value
        assert caught.value.evidence["retained_instance_ids"] == read_operation(env, "D04-F-001-CODE")["instance_ids"]
        assert read_operation(env, "D04-F-001-CODE")["phase"] == FixturePhase.UNCERTAIN.value
        assert all(record["phase"] == FixturePhase.UNCERTAIN.value for record in read_instances(env, "D04-F-001-CODE"))
        calls = [entry[1] for entry in env.ledger]
        assert calls[-1] == callback
        assert all(name not in ("inspect", "destroy") for name in calls)
        path, inode = occupant[0]
        before = _state_bytes(env.state)
    monkeypatch.undo()
    for mode in ("explicit", "scan"):
        with engine.single_runner(env.state):
            result = recovery_for(env).reconcile(**(
                {"operation_id": "D04-F-001-CODE"} if mode == "explicit" else {}
            ))[0]
            assert result.code == "FIXTURE_RECORD_INVALID"
            assert _state_bytes(env.state) == before
            assert path.stat().st_ino == inode
            assert (path / "foreign").read_bytes() == b"keep"
            assert env.ledger[-1][1] == callback


@pytest.mark.parametrize("boundary", ["before_operation", "between_instances"])
@pytest.mark.parametrize("mode", ["explicit", "scan"])
def test_callback_staleness_crash_before_uncertainty_recovery(env, boundary, mode):
    manager = manager_for(env)
    original_write_operation = manager.store.write_operation
    original_write_instance = manager.store.write_instance
    occupant = []

    def mutate(_instance_id):
        record = read_instances(env, "D04-F-001-CODE")[1]
        path = manager.store.private / record["instance_id"]
        shutil.rmtree(path)
        path.mkdir(mode=0o700)
        (path / "foreign").write_bytes(b"keep")
        occupant.append((path, path.stat().st_ino))

    def crash_operation(record):
        if record["phase"] == FixturePhase.UNCERTAIN.value and boundary == "before_operation":
            raise SimulatedCrash()
        original_write_operation(record)

    def crash_instance(record):
        original_write_instance(record)
        if record["phase"] == FixturePhase.UNCERTAIN.value and boundary == "between_instances":
            raise SimulatedCrash()

    env.external.on_provision = mutate
    manager.store.write_operation = crash_operation
    manager.store.write_instance = crash_instance
    with engine.single_runner(env.state):
        with pytest.raises(SimulatedCrash):
            prepare(manager, env, specs={
                "alpha": external_spec("alpha", "ALPHA_URL"),
                "beta": external_spec("beta", "BETA_URL"),
            })
        path, inode = occupant[0]
        assert [entry[1] for entry in env.ledger] == ["validate", "provision"]
    with engine.single_runner(env.state):
        result = recovery_for(env).reconcile(**(
            {"operation_id": "D04-F-001-CODE"} if mode == "explicit" else {}
        ))[0]
        assert result.code == "FIXTURE_RECORD_INVALID"
        assert result.phase == FixturePhase.UNCERTAIN.value
        assert read_operation(env, "D04-F-001-CODE")["phase"] == FixturePhase.UNCERTAIN.value
        assert path.stat().st_ino == inode
        assert (path / "foreign").read_bytes() == b"keep"
        assert [entry[1] for entry in env.ledger] == ["validate", "provision"]


def test_pre_callback_guard_checks_other_selected_scratch(env):
    manager = manager_for(env)
    original = manager._provision
    calls = 0
    occupant = None

    def mutate_before_second(operation, records, record):
        nonlocal calls, occupant
        calls += 1
        if calls == 2:
            occupant = manager.store.private / records[0]["instance_id"]
            shutil.rmtree(occupant)
            occupant.mkdir(mode=0o700)
            (occupant / "foreign").write_bytes(b"keep")
        return original(operation, records, record)

    manager._provision = mutate_before_second
    with engine.single_runner(env.state):
        with pytest.raises(FixturePreparationError, match="FIXTURE_RECORD_INVALID"):
            prepare(manager, env, specs={
                "alpha": external_spec("alpha", "ALPHA_URL"),
                "beta": external_spec("beta", "BETA_URL"),
            })
        assert occupant is not None and (occupant / "foreign").read_bytes() == b"keep"
        assert [entry[1] for entry in env.ledger] == ["validate", "provision", "await_ready"]


@pytest.mark.parametrize("boundary", ["qualify", "admit"])
@pytest.mark.parametrize("outcome", ["return", "error", "interrupt"])
@pytest.mark.parametrize("mutation", ["scratch", "record"])
def test_session_callback_staleness_precedes_failure_paths(env, boundary, outcome, mutation):
    with engine.single_runner(env.state):
        session = prepare(manager_for(env), env)
        store = FixtureStore(env.state)
        record = read_instances(env, "D04-F-001-CODE")[0]
        path = store.private / record["instance_id"]
        callbacks = []
        post_mutation = []

        def change():
            if mutation == "scratch":
                shutil.rmtree(path)
                path.mkdir(mode=0o700)
                (path / "foreign").write_bytes(b"keep")
            else:
                fresh = store.read_instance(record["instance_id"])
                fresh["error"] = {"code": "FIXTURE_RECORD_INVALID", "phase": FixturePhase.READY.value}
                store.write_instance(fresh)

        def callback(name):
            callbacks.append(name)
            if name == boundary:
                change()
                post_mutation.append(_state_bytes(env.state))
                if outcome == "error":
                    raise RuntimeError("callback failed")
                if outcome == "interrupt":
                    raise KeyboardInterrupt

        def qualify(_):
            callback("qualify")

        def admit():
            callback("admit")

        expected = FixtureLifecycleError if boundary == "qualify" else FixtureExecutionError
        with pytest.raises(expected) as caught:
            session.run_workload(
                qualify=lambda _: qualify(_), admit=admit,
                launch=lambda: callbacks.append("launch"),
                quiesce=lambda *_: callbacks.append("quiesce"),
            )
        assert caught.value.code == "FIXTURE_SESSION_STALE"
        assert callbacks == (["qualify"] if boundary == "qualify" else ["qualify", "admit"])
        assert _state_bytes(env.state) == post_mutation[-1]
        assert env.external.calls("destroy") == []
        if mutation == "scratch":
            assert (path / "foreign").read_bytes() == b"keep"


@pytest.mark.parametrize("failure", ["child", "parent"])
@pytest.mark.parametrize("mode", ["explicit", "scan"])
def test_second_marker_directory_fsync_failure_retains_unproven_scratch(
    env, monkeypatch, failure, mode
):
    first, second = "a" * 32, "b" * 32
    draws = iter((first, second))
    monkeypatch.setattr(fixture_lifecycle.secrets, "token_hex", lambda _: next(draws))
    store = FixtureStore(env.state)
    original_fsync = os.fsync
    parent_syncs = 0
    failed = False

    def fail_second(descriptor):
        nonlocal parent_syncs, failed
        target = os.readlink(f"/proc/self/fd/{descriptor}")
        if target == str(store.private):
            parent_syncs += 1
        if not failed and (
            (failure == "child" and target == str(store.private / second))
            or (failure == "parent" and target == str(store.private) and parent_syncs == 2)
        ):
            failed = True
            raise OSError("synthetic directory fsync failure")
        return original_fsync(descriptor)

    with engine.single_runner(env.state):
        monkeypatch.setattr(fixture_lifecycle.os, "fsync", fail_second)
        with pytest.raises(FixturePreparationError) as caught:
            prepare(manager_for(env), env, specs={
                "alpha": external_spec("alpha", "ALPHA_URL"),
                "beta": external_spec("beta", "BETA_URL"),
            })
        monkeypatch.undo()
        assert failed
        assert caught.value.code == "FIXTURE_RECORD_INVALID"
        assert caught.value.cleanup_phase == FixturePhase.UNCERTAIN.value
        operation = read_operation(env, "D04-F-001-CODE")
        assert operation["phase"] == FixturePhase.UNCERTAIN.value
        assert operation["instance_ids"] == [first, second]
        first_path, second_path = (store.private / first, store.private / second)
        assert (first_path / fixture_lifecycle._SCRATCH_MARKER).is_file()
        assert not (second_path / fixture_lifecycle._SCRATCH_MARKER).exists()
        before_inode = second_path.stat().st_ino
        before_bytes = sorted((path.name, path.read_bytes()) for path in second_path.iterdir())
        journal = _state_bytes(env.state)
        assert env.ledger == []
    with engine.single_runner(env.state):
        result = recovery_for(env).reconcile(**(
            {"operation_id": "D04-F-001-CODE"} if mode == "explicit" else {}
        ))[0]
        assert result.code == "FIXTURE_RECORD_INVALID"
        assert _state_bytes(env.state) == journal
        assert second_path.stat().st_ino == before_inode
        assert sorted((path.name, path.read_bytes()) for path in second_path.iterdir()) == before_bytes
        assert env.ledger == []


# ---------------------------------------------------------------------------
# FIXTURE-04 coding bridge: blocking child identity and cleanup authority
# ---------------------------------------------------------------------------


def test_fixture_coding_bridge_success_cleans_after_proven_exit(env):
    callbacks: list[str] = []
    result = object()
    with engine.single_runner(env.state):
        session = prepare(manager_for(env), env, specs={"container": owned_spec()})

        def execute(started):
            child = subprocess.Popen(["true"], start_new_session=True)
            started(child.pid)
            child.wait()
            callbacks.append("execute")
            return result

        outcome = session.run_coding(
            qualify=lambda connections: callbacks.append("qualify"),
            admit=lambda: callbacks.append("admit"),
            execute=execute,
            quiesce=lambda identity, timeout: callbacks.append("quiesce"),
        )
    assert outcome.result is result
    assert callbacks == ["qualify", "admit", "execute", "quiesce"]
    assert len(env.compose.calls("destroy")) == 1
    operation = read_operation(env, "D04-F-001-CODE")
    assert operation["phase"] == FixturePhase.CLEANED.value
    assert operation["workload"]["launched"] is True


@pytest.mark.parametrize("text", [
    "PI_LAUNCH_FAILED",
    "PI_ENVIRONMENT_INVALID",
    "CODEX_CODING_LAUNCH_FAILED",
    "CODEX_CODING_ENVIRONMENT_INVALID",
])
def test_fixture_coding_bridge_untyped_launch_text_retains_without_cleanup(env, text):
    class LaunchFailure(RuntimeError):
        pass

    with engine.single_runner(env.state):
        session = prepare(manager_for(env), env, specs={"container": owned_spec()})
        with pytest.raises(LaunchFailure, match=text):
            session.run_coding(
                qualify=lambda connections: None,
                admit=lambda: None,
                execute=lambda started: (_ for _ in ()).throw(LaunchFailure(text)),
            )
    operation = read_operation(env, "D04-F-001-CODE")
    assert operation["phase"] == FixturePhase.UNCERTAIN.value
    assert operation["workload"] == {"launched": False, "process": None}
    assert env.compose.calls("destroy") == []


def test_fixture_coding_bridge_real_pi_close_failure_destroys_after_exited_observation(
    env, monkeypatch,
):
    """The post-spawn close fault cleans only after the saved group is EXITED."""
    receipt = env.tmp_path / "pi-close-child.json"
    executable = env.tmp_path / "pi-close-child"
    executable.write_text(
        "#!" + sys.executable + "\n"
        "import json, os, pathlib, time\n"
        f"pathlib.Path({str(receipt)!r}).write_text(json.dumps({{'pid': os.getpid()}}))\n"
        "time.sleep(60)\n"
    )
    executable.chmod(0o755)
    original = pi_module.tempfile.TemporaryFile
    captured: dict[str, int] = {}

    class CloseFault:
        def __init__(self, real):
            self._real = real
            self._faulted = False

        def __getattr__(self, name):
            return getattr(self._real, name)

        def close(self):
            if self._faulted:
                return self._real.close()
            self._faulted = True
            deadline = time.monotonic() + 5
            while not receipt.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert receipt.exists()
            captured["pid"] = json.loads(receipt.read_text())["pid"]
            self._real.close()
            raise OSError("injected input-file close failure")

    def temporary_file(*args, **kwargs):
        return CloseFault(original(*args, **kwargs))

    monkeypatch.setattr(pi_module.tempfile, "TemporaryFile", temporary_file)
    sequence: list[tuple[str, object]] = []

    def observe(identity):
        status = process_status(identity)
        sequence.append(("observed", status))
        return status

    original_destroy = env.compose.destroy

    def destroy(spec, context):
        pid = captured.get("pid")
        live = False
        if pid is not None:
            try:
                os.killpg(pid, 0)
                live = True
            except ProcessLookupError:
                live = False
        sequence.append(("destroy", live))
        return original_destroy(spec, context)

    env.compose.destroy = destroy
    adapter = PiAdapter(
        provider="test-provider", model="test-model", executable=str(executable),
    )
    task = CodingTask(
        worktree=env.tmp_path, pr_id="D04-F", phase="code", prompt="implement",
        artifacts=env.tmp_path / "artifacts", state_dir=env.state,
        fixup_number=0, timeout_seconds=20, environment={"PATH": "/usr/bin"},
    )
    try:
        with engine.single_runner(env.state):
            session = prepare(manager_for(env), env, specs={"container": owned_spec()})
            with pytest.raises(PiAdapterError, match="PI_INPUT_FILE_CLOSE_FAILED"):
                session.run_coding(
                    qualify=lambda connections: None,
                    admit=lambda: None,
                    execute=lambda started: adapter.execute(
                        CodingTask(
                            worktree=task.worktree, pr_id=task.pr_id, phase=task.phase,
                            prompt=task.prompt, artifacts=task.artifacts,
                            state_dir=task.state_dir, fixup_number=task.fixup_number,
                            timeout_seconds=task.timeout_seconds,
                            environment=task.environment,
                            on_process_started=started,
                        )
                    ),
                    observe=observe,
                )
        operation = read_operation(env, "D04-F-001-CODE")
        assert operation["phase"] == FixturePhase.CLEANED.value
        assert operation["error"]["code"] == "FIXTURE_WORKLOAD_LAUNCH_FAILED"
        assert operation["workload"]["launched"] is True
        assert operation["workload"]["process"]["pid"] == captured["pid"]
        assert sequence == [("observed", "EXITED"), ("destroy", False)]
        assert len(env.compose.calls("destroy")) == 1
    finally:
        pid = captured.get("pid")
        if pid is not None:
            try:
                os.killpg(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


@pytest.mark.parametrize(("error_type", "text"), [
    (PiPreSpawnError, "PI_LAUNCH_FAILED"),
    (PiPreSpawnError, "PI_ENVIRONMENT_INVALID"),
    (CodexPreSpawnError, "CODEX_CODING_LAUNCH_FAILED"),
    (CodexPreSpawnError, "CODEX_CODING_ENVIRONMENT_INVALID"),
])
def test_fixture_coding_bridge_typed_pre_spawn_failure_cleans_ready_resources(
    env, error_type, text,
):
    admissions: list[bool] = []
    with engine.single_runner(env.state):
        session = prepare(manager_for(env), env, specs={"container": owned_spec()})
        with pytest.raises(error_type, match=text):
            session.run_coding(
                qualify=lambda connections: None,
                admit=lambda: admissions.append(True),
                execute=lambda started: (_ for _ in ()).throw(error_type(text)),
            )
    operation = read_operation(env, "D04-F-001-CODE")
    assert operation["phase"] == FixturePhase.CLEANED.value
    assert operation["workload"] == {"launched": False, "process": None}
    assert len(env.compose.calls("destroy")) == 1
    assert admissions == [True]


def test_fixture_coding_bridge_unknown_observation_retains_without_cleanup(env):
    children: list[subprocess.Popen] = []
    with engine.single_runner(env.state):
        session = prepare(manager_for(env), env, specs={"container": owned_spec()})

        def execute(started):
            child = subprocess.Popen(["true"], start_new_session=True)
            children.append(child)
            started(child.pid)
            child.wait()
            raise RuntimeError("failed after an unobservable exit")

        with pytest.raises(FixtureExecutionError, match="FIXTURE_WORKLOAD_UNKNOWN"):
            session.run_coding(
                qualify=lambda connections: None,
                admit=lambda: None,
                execute=execute,
                observe=lambda identity: "UNKNOWN",
            )
        operation = read_operation(env, "D04-F-001-CODE")
        assert operation["phase"] == FixturePhase.UNCERTAIN.value
        assert operation["error"]["code"] == "FIXTURE_WORKLOAD_UNKNOWN"
        assert env.compose.calls("destroy") == []
        assert operation["workload"]["launched"] is True


def test_fixture_coding_bridge_real_active_process_retains_without_cleanup(env):
    """A live saved identity is retained; helper return is never exit proof."""
    children: list[subprocess.Popen] = []
    try:
        with engine.single_runner(env.state):
            session = prepare(manager_for(env), env, specs={"container": owned_spec()})

            def execute(started):
                child = subprocess.Popen(
                    [sys.executable, "-c", "import time; time.sleep(60)"],
                    start_new_session=True,
                )
                children.append(child)
                started(child.pid)
                raise RuntimeError("failed while the child survives")

            with pytest.raises(
                FixtureExecutionError, match="FIXTURE_WORKLOAD_ACTIVE"
            ) as caught:
                session.run_coding(
                    qualify=lambda connections: None,
                    admit=lambda: None,
                    execute=execute,
                )
            assert isinstance(caught.value.__cause__, RuntimeError)
            operation = read_operation(env, "D04-F-001-CODE")
            assert operation["phase"] == FixturePhase.UNCERTAIN.value
            assert operation["error"]["code"] == "FIXTURE_WORKLOAD_ACTIVE"
            assert env.compose.calls("destroy") == []
            assert operation["workload"]["launched"] is True
            assert operation["workload"]["process"]["pid"] == children[0].pid
            assert process_status(operation["workload"]["process"]) == "ACTIVE"
    finally:
        for child in children:
            if child.returncode is None:
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                child.wait()


def test_fixture_coding_bridge_post_spawn_exit_cleans_then_reraises(env):
    with engine.single_runner(env.state):
        session = prepare(manager_for(env), env, specs={"container": owned_spec()})

        def execute(started):
            child = subprocess.Popen(["true"], start_new_session=True)
            started(child.pid)
            child.wait()
            raise RuntimeError("adapter failed after exit")

        with pytest.raises(RuntimeError, match="adapter failed after exit"):
            session.run_coding(
                qualify=lambda connections: None, admit=lambda: None, execute=execute,
            )
    assert read_operation(env, "D04-F-001-CODE")["phase"] == FixturePhase.CLEANED.value
    assert len(env.compose.calls("destroy")) == 1


@pytest.mark.parametrize("mode", ["survivor", "unknown"])
def test_fixture_coding_bridge_surviving_descendant_or_unknown_identity_retains(env, mode):
    with engine.single_runner(env.state):
        session = prepare(
            manager_for(env), env, operation_id=f"D04-F-{mode}-CODE",
            specs={"container": owned_spec()},
        )
        children: list[subprocess.Popen] = []

        def execute(started):
            if mode == "unknown":
                raise RuntimeError("failed before identity")
            child = subprocess.Popen(
                ["sh", "-c", "sleep 30 & exit 0"], start_new_session=True,
            )
            children.append(child)
            started(child.pid)
            child.wait()
            raise RuntimeError("failed with survivor")

        with pytest.raises((FixtureExecutionError, RuntimeError)):
            session.run_coding(
                qualify=lambda connections: None, admit=lambda: None, execute=execute,
            )
        operation = read_operation(env, f"D04-F-{mode}-CODE")
        assert operation["phase"] == FixturePhase.UNCERTAIN.value
        assert env.compose.calls("destroy") == []
        for child in children:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


def test_f1_registry_provider_for_requires_typed_declared_schema():
    ledger: list = []
    external = FakeProvider(ledger, "external")
    compose = FakeProvider(ledger, "podman-compose")
    registry = FixtureRegistry(
        {"external": external, "podman-compose": compose},
        v2_only={"podman-compose"},
    )
    assert registry.provider_for("external") is external
    for schema in (SCHEMA, fixture_lifecycle.SCHEMA_V2, fixture_lifecycle.STANDALONE_SCHEMA):
        assert registry.provider_for("external", schema=schema) is external
    for schema in (fixture_lifecycle.SCHEMA_V2, fixture_lifecycle.STANDALONE_SCHEMA):
        assert registry.provider_for("podman-compose", schema=schema) is compose
    with pytest.raises(FixtureLifecycleError) as concrete_v1:
        registry.provider_for("podman-compose", schema=SCHEMA)
    assert concrete_v1.value.code == "FIXTURE_PROVIDER_UNAVAILABLE"
    external_v2_only = FixtureRegistry({"external": external}, v2_only={"external"})
    with pytest.raises(FixtureLifecycleError) as external_v1:
        external_v2_only.provider_for("external", schema=SCHEMA)
    assert external_v1.value.code == "FIXTURE_PROVIDER_UNAVAILABLE"
    for schema in ([], {}, ["LEAK_SCHEMA"], {"token": "LEAK_SCHEMA"}, "unknown", None, 7):
        for name in ("external", "podman-compose"):
            with pytest.raises(FixtureLifecycleError) as exc:
                registry.provider_for(name, schema=schema)
            assert exc.value.code == "FIXTURE_PROVIDER_UNAVAILABLE"
            assert "LEAK_SCHEMA" not in str(exc.value)
        with pytest.raises(FixtureLifecycleError) as exc:
            external_v2_only.provider_for("external", schema=schema)
        assert exc.value.code == "FIXTURE_PROVIDER_UNAVAILABLE"
        assert "LEAK_SCHEMA" not in str(exc.value)
    assert ledger == []


@pytest.mark.parametrize("record_kind", ["operation", "instance"])
@pytest.mark.parametrize(
    "bad_schema", [["private-schema-marker"], {"private-schema-marker": True}]
)
def test_f1_untyped_schema_workflow_journal_reads_and_recovery(
    env, record_kind, bad_schema,
):
    store, other_id, _ = _scratch_free_cleaned(
        env, operation_id="D04-G-001-VERIFY", pr_id="D04-G", stage="VERIFY",
    )
    with engine.single_runner(env.state):
        prepare(manager_for(env), env, specs={"container": owned_spec()})
    operation_id = "D04-F-001-CODE"
    operation = store.read_operation(operation_id)
    instance_id = operation["instance_ids"][0]
    instance = store.read_instance(instance_id)
    assert operation["schema"] == SCHEMA
    assert instance["schema"] == SCHEMA
    if record_kind == "operation":
        path = store.operation_path(operation_id)
        record = operation

        def read():
            return store.read_operation(operation_id)
    else:
        path = store.instance_path(instance_id)
        record = instance

        def read():
            return store.read_instance(instance_id)
    record["schema"] = bad_schema
    atomic_json(path, record)
    with pytest.raises(FixtureRecordError) as direct:
        read()
    assert direct.value.code == "FIXTURE_RECORD_INVALID"
    assert "private-schema-marker" not in str(direct.value)

    before = _journal_bytes(store)
    ledger = list(env.ledger)
    scratch = store.private / instance_id
    assert scratch.is_dir()
    if record_kind == "operation":
        with pytest.raises(FixtureRecordError) as view_error:
            store.redacted_operation(operation_id)
        assert view_error.value.code == "FIXTURE_RECORD_INVALID"
    else:
        view = store.redacted_operation(operation_id)
        assert view["phase"] == "UNCERTAIN"
        assert view["error_code"] == "FIXTURE_RECORD_INVALID"
        assert view["fixtures"][0]["error_code"] == "FIXTURE_RECORD_INVALID"

    observed = []
    with engine.single_runner(env.state):
        explicit = recovery_for(
            env, observe=lambda identity: observed.append(identity) or "EXITED",
        ).reconcile(operation_id=operation_id)
        full = recovery_for(
            env, observe=lambda identity: observed.append(identity) or "EXITED",
        ).reconcile()
    affected = [result for result in full if result.operation_id == operation_id]
    assert len(explicit) == len(affected) == 1
    for result in (*explicit, *affected):
        assert result.phase == "UNCERTAIN"
        assert result.code == "FIXTURE_RECORD_INVALID"
        assert not result.cleaned
        assert "private-schema-marker" not in repr(result)
        assert "TypeError" not in repr(result)
    assert any(result.operation_id == other_id and result.cleaned for result in full)
    assert _journal_bytes(store) == before
    assert env.ledger == ledger
    assert observed == []
    assert scratch.is_dir()
