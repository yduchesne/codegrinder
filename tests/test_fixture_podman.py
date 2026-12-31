"""FIXTURE-03-D deterministic provider, gate and ownership tests.

The repository, compiler, allocator, manager, journal and lifecycle are real.
Only the Podman command boundary and the authenticated network probes are
deterministic test doubles; the real gate lives in test_fixture_runtime.py.
"""
from __future__ import annotations

import dataclasses
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest

from codegrinder import engine, fixture_lifecycle, fixture_podman
from codegrinder.fixture_lifecycle import (
    FixtureCleanupError,
    FixtureExecutionError,
    FixtureLifecycleError,
    FixtureManager,
    FixturePhase,
    FixturePreparationError,
    FixtureRecovery,
    FixtureStore,
)
from codegrinder.fixture_podman import PodmanComposeFixtureProvider
from codegrinder.fixture_probes import FixtureProbeError
from codegrinder.fixture_provider import FixtureContext, FixtureOwnership, FixtureStatus
from codegrinder.fixture_spec import FixtureSpec

from fixture_decoder_support import exact_json_decoder_failure
from fixture_podman_support import (
    CANONICAL_IMAGE,
    FakePodman,
    OPERATION,
    PR_ID,
    ROOT,
    STAGE,
    default_ports,
    make_context,
    make_repo,
    registry,
    spec_for,
)
from fixture_runtime_support import (
    FaultRunner,
    LoggingRunner,
    TamperRunner,
    assert_exact_inspect_tamper,
    assert_no_provider_destructive,
    make_inspect_tamper,
)

SCRIPTS = ROOT / "scripts"


@pytest.fixture(autouse=True)
def _default_probes(monkeypatch):
    # Manager-level tests prove ordering and failure classification without a
    # live service. test_u3 installs its own recording/failing probes.
    monkeypatch.setattr(fixture_podman, "probe_health", lambda *args, **kwargs: None)
    monkeypatch.setattr(fixture_podman, "probe_s3_list", lambda *args, **kwargs: None)
    monkeypatch.setattr(fixture_podman, "probe_s3_head_absent", lambda *args, **kwargs: None)


# ---------------------------------------------------------------------------
# Manager helpers
# ---------------------------------------------------------------------------


@dataclass
class Prepared:
    provider: PodmanComposeFixtureProvider
    manager: FixtureManager
    session: object
    spec: FixtureSpec
    state: Path
    record: dict
    name: str
    operation_id: str

    @property
    def instance_id(self) -> str:
        return self.record["instance_id"]

    @property
    def scratch(self) -> Path:
        return Path(self.record["context"]["private_directory"])


def _manager(tmp_path: Path, fake: FakePodman, state_dir: Path | None = None) -> tuple[PodmanComposeFixtureProvider, FixtureManager, Path]:
    state = state_dir if state_dir is not None else tmp_path / "state"
    provider = PodmanComposeFixtureProvider(runner=fake)
    manager = FixtureManager(state_dir=state, registry=registry(provider))
    return provider, manager, state


def prepare_one(
    tmp_path: Path,
    repo,
    fake: FakePodman,
    *,
    operation_id: str = OPERATION,
    spec: FixtureSpec | None = None,
    ports: list[int] | None = None,
    state_dir: Path | None = None,
) -> Prepared:
    from codegrinder.fixture_compose import RestrictedComposeCompiler, TrustedBindingAllocator

    spec = spec or spec_for()
    provider, manager, state = _manager(tmp_path, fake, state_dir)
    fixture_id = spec.fixture_id
    session = manager.prepare_v2(
        operation_id=operation_id,
        pr_id=PR_ID,
        stage=STAGE,
        fixture_ids=[fixture_id],
        specs={fixture_id: spec},
        selection=repo.selection(),
        attestor=RestrictedComposeCompiler(),
        allocator=TrustedBindingAllocator(
            lambda variables: list(ports) if ports is not None else default_ports(variables)
        ),
    )
    record = FixtureStore(state).read_instance(json_instance_id(state, operation_id))
    assert record is not None
    return Prepared(provider, manager, session, spec, state, record, fixture_id, operation_id)


def json_instance_id(state: Path, operation_id: str) -> str:
    store = FixtureStore(state)
    operation = store.read_operation(operation_id)
    assert operation is not None
    return operation["instance_ids"][0]


def prepare_failure(
    tmp_path: Path,
    repo,
    fake: FakePodman,
    *,
    operation_id: str = OPERATION,
    spec: FixtureSpec | None = None,
    ports: list[int] | None = None,
    state_dir: Path | None = None,
) -> tuple[PodmanComposeFixtureProvider, FixtureManager, Path, FixtureSpec, dict, FixturePreparationError]:
    from codegrinder.fixture_compose import RestrictedComposeCompiler, TrustedBindingAllocator

    spec = spec or spec_for()
    provider, manager, state = _manager(tmp_path, fake, state_dir)
    with pytest.raises(FixturePreparationError) as caught:
        manager.prepare_v2(
            operation_id=operation_id,
            pr_id=PR_ID,
            stage=STAGE,
            fixture_ids=[spec.fixture_id],
            specs={spec.fixture_id: spec},
            selection=repo.selection(),
            attestor=RestrictedComposeCompiler(),
            allocator=TrustedBindingAllocator(
                lambda variables: list(ports) if ports is not None else default_ports(variables)
            ),
        )
    operation = FixtureStore(state).read_operation(operation_id)
    assert operation is not None
    record = FixtureStore(state).read_instance(operation["instance_ids"][0])
    assert record is not None
    return provider, manager, state, spec, record, caught.value


def _abort_if_ready(prepared: Prepared) -> None:
    operation = prepared.session._operation
    if operation is not None and operation["phase"] == FixturePhase.READY.value:
        prepared.session.abort()


def _owned_names(record: dict) -> tuple[str, str, str]:
    binding = record["binding"]
    return (
        binding["container_name"],
        binding["network_name"],
        binding["volume_name"],
    )


# ---------------------------------------------------------------------------
# U1: pinned identity is the only authority for runtime effects
# ---------------------------------------------------------------------------


def _context_mutations(repo, root: Path):
    for index, (label, mutate) in enumerate([
        ("source-pin", lambda spec, context: dataclasses.replace(
            context, source_pin={**dict(context.source_pin), "content_sha256": "0" * 64}
        )),
        ("snapshot", lambda spec, context: dataclasses.replace(
            context, snapshot={**dict(context.snapshot), "size": 1}
        )),
        ("selection", lambda spec, context: dataclasses.replace(
            context, selection=dataclasses.replace(context.selection, commit="0" * 40)
        )),
        ("topology-image", lambda spec, context: dataclasses.replace(
            context, topology={**dict(context.topology), "image": CANONICAL_IMAGE.replace("69bd", "0000")}
        )),
        ("topology-extra", lambda spec, context: dataclasses.replace(
            context, topology={**dict(context.topology), "extra": True}
        )),
        ("topology-digest", lambda spec, context: dataclasses.replace(
            context, topology_digest="0" * 64
        )),
        ("binding-operation", lambda spec, context: dataclasses.replace(
            context, binding={**dict(context.binding), "operation_id": "OTHER"}
        )),
        ("binding-instance", lambda spec, context: dataclasses.replace(
            context, binding={**dict(context.binding), "instance_id": "f" * 32}
        )),
        ("binding-extra", lambda spec, context: dataclasses.replace(
            context, binding={**dict(context.binding), "extra": True}
        )),
        ("binding-digest", lambda spec, context: dataclasses.replace(
            context, binding_digest="0" * 64
        )),
        ("ownership", lambda spec, context: dataclasses.replace(
            context, ownership=FixtureOwnership.EXTERNAL
        )),
        ("purpose", lambda spec, context: dataclasses.replace(context, purpose="OTHER")),
        ("instance", lambda spec, context: dataclasses.replace(
            context, instance_id="f" * 32
        )),
    ]):
        case = root / label
        case.mkdir(parents=True)
        spec, context = make_context(
            repo, case, instance_id=f"{index + 1:032x}", operation_id=f"OP-{index}"
        )
        yield label, spec, mutate(spec, context)


def test_u1_invalid_pins_never_reach_the_podman_boundary(tmp_path):
    repo = make_repo(tmp_path)
    for label, spec, context in _context_mutations(repo, tmp_path):
        fake = FakePodman()
        provider = PodmanComposeFixtureProvider(runner=fake)
        with pytest.raises(FixtureLifecycleError) as exc:
            provider.provision(spec, context)
        assert exc.value.code in {
            "FIXTURE_ADMISSION_FAILED",
            "FIXTURE_IDENTITY_MISMATCH",
            "FIXTURE_OWNERSHIP_INVALID",
            "FIXTURE_CONFIG_INVALID",
        }, label
        assert fake.calls == [], label
        assert list(context.private_directory.iterdir()) == [], label


def test_u1_valid_pins_reach_the_first_expected_call_and_valid_spec_is_checked(tmp_path):
    repo = make_repo(tmp_path)
    spec, context = make_context(repo, tmp_path / "valid")
    fake = FakePodman()
    provider = PodmanComposeFixtureProvider(runner=fake)
    handle = provider.provision(spec, context)
    assert fake.calls[0] == ("--version",)
    assert fake.calls[1][0] == "info"
    assert fake.calls[1][1].startswith("--format")
    assert handle.provider == "podman-compose"
    assert handle.instance_id == context.instance_id
    assert len(handle.resource_ids) == 3
    assert set(fake.volumes) == {dict(context.binding)["volume_name"]}
    assert set(fake.networks) == {dict(context.binding)["network_name"]}
    assert set(fake.containers) == {dict(context.binding)["container_name"]}
    provider.destroy(spec, context)
    assert fake.volumes == {}
    assert fake.networks == {}
    assert fake.containers == {}


def test_u1_spec_provider_and_invalid_declaration_are_refused_before_effects(tmp_path):
    repo = make_repo(tmp_path)
    spec, context = make_context(repo, tmp_path / "spec")
    fake = FakePodman()
    provider = PodmanComposeFixtureProvider(runner=fake)
    external = dataclasses.replace(spec, provider="external")
    with pytest.raises(FixtureLifecycleError) as exc:
        provider.provision(external, context)
    assert exc.value.code == "FIXTURE_SPEC_INVALID"
    assert fake.calls == []


# ---------------------------------------------------------------------------
# U2: effective topology must agree with the pin
# ---------------------------------------------------------------------------


def test_u2_valid_simulation_reaches_ready_with_matching_topology(tmp_path):
    repo = make_repo(tmp_path)
    fake = FakePodman()
    state = tmp_path / "state"
    with engine.single_runner(state):
        prepared = prepare_one(tmp_path, repo, fake)
        try:
            assert prepared.session.operation_id == OPERATION
            connection = prepared.session.connections[0]
            assert set(connection.environment) == set(prepared.spec.exports)
            container_name, _network_name, _volume_name = _owned_names(prepared.record)
            assert container_name in fake.containers
            receipt = json.loads((prepared.scratch / "fixture-receipt.json").read_text())
            assert [entry["kind"] for entry in receipt["resources"]] == [
                "volume", "network", "container"
            ]
            assert receipt["image"]["digest"] == fixture_podman._pinned_digest(CANONICAL_IMAGE)
            assert fake.commands("container", "rm") == []
        finally:
            _abort_if_ready(prepared)
    assert fake.volumes == {}
    assert fake.networks == {}
    assert fake.containers == {}


def _container_mutations():
    return {
        "image": lambda record: record.__setitem__("Image", "0" * 64),
        "port": lambda record: record["HostConfig"]["PortBindings"]["9000/tcp"][0].__setitem__(
            "HostPort", "1"
        ),
        "mount": lambda record: record["Mounts"][0].__setitem__("Name", "foreign-volume"),
        "labels": lambda record: record["Config"]["Labels"].__setitem__(
            "codegrinder.fixture.instance", "0" * 32
        ),
        "health": lambda record: record["Config"]["Healthcheck"].__setitem__(
            "Test", ["CMD-SHELL", "curl -f http://127.0.0.1:9000/health"]
        ),
        "security": lambda record: record["HostConfig"].__setitem__(
            "SecurityOpt", ["privileged"]
        ),
        "restart": lambda record: record["HostConfig"].__setitem__(
            "RestartPolicy", {"Name": "always", "MaximumRetryCount": 0}
        ),
        "identity": lambda record: record.__setitem__("Id", "f" * 64),
    }


def _volume_and_mount_mutations():
    return {
        "volume-options": ("volume", lambda record: record.__setitem__(
            "Options", {"type": "nfs"}
        )),
        "volume-options-string": ("volume", lambda record: record.__setitem__(
            "Options", "type=nfs"
        )),
        "volume-options-list": ("volume", lambda record: record.__setitem__(
            "Options", ["type=nfs"]
        )),
        "volume-anonymous-true": ("volume", lambda record: record.__setitem__(
            "Anonymous", True
        )),
        "volume-anonymous-int": ("volume", lambda record: record.__setitem__(
            "Anonymous", 1
        )),
        "volume-anonymous-string": ("volume", lambda record: record.__setitem__(
            "Anonymous", "false"
        )),
        "volume-anonymous-map": ("volume", lambda record: record.__setitem__(
            "Anonymous", {"value": False}
        )),
        "mount-propagation-shared": ("container", lambda record: record[
            "Mounts"
        ][0].__setitem__("Propagation", "shared")),
        "mount-propagation-slave": ("container", lambda record: record[
            "Mounts"
        ][0].__setitem__("Propagation", "slave")),
        "mount-propagation-host": ("container", lambda record: record[
            "Mounts"
        ][0].__setitem__("Propagation", "host")),
        "mount-propagation-list": ("container", lambda record: record[
            "Mounts"
        ][0].__setitem__("Propagation", ["rprivate"])),
    }


def _namespace_and_publication_mutations():
    cases: dict[str, Callable[[dict], None]] = {}
    for field in ("PidMode", "IpcMode", "UTSMode", "UsernsMode"):
        for label, value in (
            ("host", "host"),
            ("none", "none"),
            ("shareable", "shareable"),
            ("container", "container:foreign"),
            ("path", "/proc/1/ns/user"),
            ("list", ["private"]),
            ("map", {"mode": "private"}),
        ):
            cases[f"{field.lower()}-{label}"] = (
                lambda record, field=field, value=value: record["HostConfig"].__setitem__(
                    field, value
                )
            )
    for label, value in (
        ("missing", "missing"), ("null", None), ("empty", ""),
        ("default", "default"),
    ):
        def mutate_ipc(record: dict, value=value) -> None:
            if value == "missing":
                record["HostConfig"].pop("IpcMode", None)
            else:
                record["HostConfig"]["IpcMode"] = value
        cases[f"ipcmode-{label}"] = mutate_ipc
    for label, value in (
        ("none", "none"),
        ("host", "host"),
        ("container", "container:foreign"),
        ("path", "/proc/1/ns/net"),
        ("list", ["bridge"]),
        ("map", {"mode": "bridge"}),
    ):
        cases[f"network-mode-{label}"] = (
            lambda record, value=value: record["HostConfig"].__setitem__(
                "NetworkMode", value
            )
        )
    for label, value in (
        ("int", 1),
        ("string", "false"),
        ("list", []),
        ("map", {}),
    ):
        cases[f"publish-all-{label}"] = (
            lambda record, value=value: record["HostConfig"].__setitem__(
                "PublishAllPorts", value
            )
        )
    return cases


def _permitted_topology_forms(network_name: str) -> list[tuple[str, str, Callable[[dict], None]]]:
    cases: list[tuple[str, str, Callable[[dict], None]]] = []
    for label, value in (
        ("volume-options-null", None),
        ("volume-options-empty", {}),
        ("volume-anonymous-null", None),
        ("volume-anonymous-false", False),
    ):
        cases.append(("volume", label, lambda record, value=value, label=label: (
            record.__setitem__(
                "Options" if label.startswith("volume-options") else "Anonymous", value
            )
        )))
    for label, value in (
        ("mount-propagation-missing", "missing"),
        ("mount-propagation-null", None),
        ("mount-propagation-empty", ""),
        ("mount-propagation-private", "private"),
        ("mount-propagation-rprivate", "rprivate"),
    ):
        def mutate_mount(record: dict, value=value) -> None:
            if value == "missing":
                record["Mounts"][0].pop("Propagation", None)
            else:
                record["Mounts"][0]["Propagation"] = value
        cases.append(("container", label, mutate_mount))
    for label, value in (
        ("network-mode-bridge", "bridge"),
        ("network-mode-owned", network_name),
    ):
        cases.append(("container", label, lambda record, value=value: record[
            "HostConfig"
        ].__setitem__("NetworkMode", value)))
    for field in ("PidMode", "UTSMode", "UsernsMode"):
        for label, value in (
            ("missing", "missing"),
            ("null", None),
            ("empty", ""),
            ("private", "private"),
            ("default", "default"),
        ):
            def mutate_namespace(record: dict, field=field, value=value) -> None:
                if value == "missing":
                    record["HostConfig"].pop(field, None)
                else:
                    record["HostConfig"][field] = value
            cases.append(("container", f"{field.lower()}-{label}", mutate_namespace))
    cases.append(("container", "ipcmode-private", lambda record: record[
        "HostConfig"
    ].__setitem__("IpcMode", "private")))
    for label, value in (("publish-all-null", None), ("publish-all-false", False)):
        cases.append(("container", label, lambda record, value=value: record[
            "HostConfig"
        ].__setitem__("PublishAllPorts", value)))
    return cases


def test_f1_f2_single_effective_topology_defects_fail_at_create(tmp_path):
    repo = make_repo(tmp_path)
    mutations = {
        **{label: (kind, mutate) for label, (kind, mutate)
           in _volume_and_mount_mutations().items()},
        **{label: ("container", mutate)
           for label, mutate in _namespace_and_publication_mutations().items()},
    }
    for index, (label, (kind, mutate)) in enumerate(mutations.items()):
        case = tmp_path / label
        case.mkdir()
        spec, context = make_context(
            repo, case, instance_id=f"{index + 1:032x}", operation_id=f"OP-CREATE-{index}"
        )
        fake = FakePodman()
        fake.mutate_inspect(kind, mutate)
        provider = PodmanComposeFixtureProvider(runner=fake)
        with pytest.raises(FixtureLifecycleError) as exc:
            provider.provision(spec, context)
        assert exc.value.code == "FIXTURE_PROVISION_FAILED", label
        assert fake.commands("start") == [], label
        assert fake.commands("stop") == [], label
        assert fake.commands("container", "rm") == [], label
        assert fake.commands("network", "rm") == [], label
        assert fake.commands("volume", "rm") == [], label
        assert (context.private_directory / "fixture-receipt.json").exists(), label
        if kind == "volume":
            assert fake.commands("network", "create") == [], label
        else:
            assert fake.containers, label
            assert fake.networks, label
            assert fake.volumes, label


def test_private_ipc_is_explicit_in_create_command(tmp_path):
    repo = make_repo(tmp_path)
    fake = FakePodman()
    spec, context = make_context(repo, tmp_path)
    provider = PodmanComposeFixtureProvider(runner=fake)
    provider.provision(spec, context)
    (command,) = fake.commands("create")
    assert command.count("--ipc=private") == 1
    assert command[-2] == "--ipc=private"
    assert fake.commands("start")
    assert next(iter(fake.containers.values())).record["HostConfig"]["IpcMode"] == "private"


def test_fake_create_rejects_duplicate_and_unsupported_ipc_flags(tmp_path):
    repo = make_repo(tmp_path)
    source = FakePodman()
    spec, context = make_context(repo, tmp_path)
    PodmanComposeFixtureProvider(runner=source).provision(spec, context)
    (valid,) = source.commands("create")

    def fresh() -> FakePodman:
        fake = FakePodman()
        fake.volumes.update(source.volumes)
        fake.networks.update(source.networks)
        return fake

    positive = fresh()
    assert positive.run(valid, deadline=time.monotonic() + 30).returncode == 0
    assert next(iter(positive.containers.values())).record["HostConfig"]["IpcMode"] == "private"
    for bad in (
        valid[:-1] + ("--ipc=private", valid[-1]),
        tuple("--ipc=host" if arg == "--ipc=private" else arg for arg in valid),
        valid[:-2] + ("--ipc", "private", valid[-1]),
    ):
        fake = fresh()
        assert fake.run(bad, deadline=time.monotonic() + 30).returncode == 125
        assert fake.containers == {}


class _DroppedIpcFlagFake(FakePodman):
    """Retain the provider command but model a runtime that ignores its IPC flag."""

    submitted_create: tuple[str, ...] | None = None

    def run(self, argv, *, deadline):
        if argv[0] == "create":
            self.submitted_create = tuple(argv)
            argv = [arg for arg in argv if arg != "--ipc=private"]
        return super().run(argv, deadline=deadline)


def test_missing_effective_private_ipc_refuses_before_start_or_handle(tmp_path):
    repo = make_repo(tmp_path)
    fake = _DroppedIpcFlagFake()
    state = tmp_path / "state"
    with engine.single_runner(state):
        _provider, _manager, state, _spec, record, failure = prepare_failure(
            tmp_path, repo, fake, state_dir=state
        )
    assert failure.code == "FIXTURE_PROVISION_FAILED"
    assert fake.submitted_create is not None
    assert fake.submitted_create.count("--ipc=private") == 1
    assert fake.commands("create") and "--ipc=private" not in fake.commands("create")[0]
    assert fake.commands("container", "inspect")
    assert next(iter(fake.containers.values())).record["HostConfig"]["IpcMode"] == "shareable"
    assert fake.commands("start") == []
    assert fake.commands("stop") == []
    assert fake.commands("container", "rm") == []
    assert record["handle"] is None
    assert record["phase"] == FixturePhase.UNCERTAIN.value
    receipt = json.loads((Path(record["context"]["private_directory"]) / "fixture-receipt.json").read_text())
    assert {resource["kind"] for resource in receipt["resources"]} == {"volume", "network"}
    operation = FixtureStore(state).read_operation(OPERATION)
    assert operation is not None
    assert operation["phase"] == FixturePhase.UNCERTAIN.value
    assert record["instance_id"] in operation["cleanup"]["retained_instance_ids"]


def test_f1_f2_permitted_unset_and_private_forms_remain_admitted(tmp_path):
    repo = make_repo(tmp_path)
    case_count = len(_permitted_topology_forms("placeholder"))
    for index in range(case_count):
        case = tmp_path / f"allowed-{index}"
        case.mkdir()
        spec, context = make_context(
            repo, case, instance_id=f"{index + 1:032x}", operation_id=f"OP-ALLOWED-{index}"
        )
        kind, label, mutate = _permitted_topology_forms(
            dict(context.binding)["network_name"]
        )[index]
        fake = FakePodman()
        fake.mutate_inspect(kind, mutate)
        provider = PodmanComposeFixtureProvider(runner=fake)
        provider.provision(spec, context)
        assert fake.commands("start"), label


def test_f1_f2_single_effective_topology_defects_block_readiness_and_cleanup(
    tmp_path, monkeypatch
):
    repo = make_repo(tmp_path)
    mutations = {
        **{label: (kind, mutate) for label, (kind, mutate)
           in _volume_and_mount_mutations().items()},
        **{label: ("container", mutate)
           for label, mutate in _namespace_and_publication_mutations().items()},
    }
    for index, (label, (kind, mutate)) in enumerate(mutations.items()):
        case = tmp_path / f"after-{label}"
        case.mkdir()
        fake = FakePodman()
        state = case / "state"
        calls: list[str] = []
        _install_probes(monkeypatch, calls, {})
        with engine.single_runner(state):
            prepared = prepare_one(
                case, repo, fake, operation_id=f"OP-AFTER-{index}", state_dir=state
            )
            record = prepared.record
            context = prepared.manager._context(record, 60)
            handle = fixture_lifecycle._restore_handle(record["handle"])
            calls.clear()
            fake.mutate_inspect(kind, mutate)
            with pytest.raises(FixtureLifecycleError) as exc:
                prepared.provider.await_ready(handle, context)
            assert exc.value.code == "FIXTURE_READINESS_FAILED", label
            assert calls == [], label
            assert prepared.provider.inspect(
                prepared.spec, context
            ) is FixtureStatus.UNKNOWN, label
            start = len(fake.calls)
            with pytest.raises(FixtureLifecycleError) as destroyed:
                prepared.provider.destroy(prepared.spec, context)
            assert destroyed.value.code == "FIXTURE_CLEANUP_UNCERTAIN", label
            _assert_no_destructive_effect(fake, start)
            assert calls == [], label
            _assert_retained_cleanup_failure(prepared, fake, start)
            assert calls == [], label
            container, network, volume = _owned_names(record)
            assert container in fake.containers, label
            assert network in fake.networks, label
            assert volume in fake.volumes, label
            if label in {"ipcmode-shareable", "ipcmode-host"}:
                retained = FixtureStore(state).read_instance(prepared.instance_id)
                assert retained is not None and retained["handle"] is not None
                assert retained["phase"] != FixturePhase.CLEANED.value
                assert prepared.scratch.is_dir()
                assert (prepared.scratch / "fixture-receipt.json").is_file()
                assert set(retained["handle"]["resource_ids"]) == {
                    fake.containers[container].record["Id"],
                    fake.networks[network]["id"], volume,
                }
            fake.clear_mutations()
            fake.containers.clear()
            fake.networks.clear()
            fake.volumes.clear()


def test_u2_single_inspected_field_defects_fail_without_deletion(tmp_path):
    repo = make_repo(tmp_path)
    for index, (label, mutate) in enumerate(_container_mutations().items()):
        case = tmp_path / label
        case.mkdir()
        spec, context = make_context(
            repo, case, instance_id=f"{index + 1:032x}", operation_id=f"OP-{index}"
        )
        fake = FakePodman()
        fake.mutate_inspect("container", mutate)
        provider = PodmanComposeFixtureProvider(runner=fake)
        with pytest.raises(FixtureLifecycleError):
            provider.provision(spec, context)
        assert fake.commands("container", "rm") == [], label
        assert fake.commands("network", "rm") == [], label
        assert fake.commands("volume", "rm") == [], label
        assert (context.private_directory / "fixture-receipt.json").exists(), label
        assert fake.volumes, label


def test_u2_single_network_and_volume_field_defects_fail_without_deletion(tmp_path):
    repo = make_repo(tmp_path)
    for index, (kind, mutate) in enumerate([
        ("network", lambda record: record.__setitem__("driver", "macvlan")),
        ("network", lambda record: record.__setitem__("labels", {"foreign": "true"})),
        ("volume", lambda record: record.__setitem__("Labels", {"foreign": "true"})),
        ("volume", lambda record: record.__setitem__("Driver", "nfs")),
    ]):
        case = tmp_path / f"{kind}-{index}"
        case.mkdir()
        spec, context = make_context(
            repo, case, instance_id=f"{index + 1:032x}", operation_id=f"OP-{index}"
        )
        fake = FakePodman()
        fake.mutate_inspect(kind, mutate)
        provider = PodmanComposeFixtureProvider(runner=fake)
        with pytest.raises(FixtureLifecycleError):
            provider.provision(spec, context)
        assert fake.commands("container", "rm") == []
        assert fake.commands("network", "rm") == []
        assert fake.commands("volume", "rm") == []


def test_f1_create_acknowledgement_is_one_exact_identity_line():
    fp = fixture_podman
    fp._create_acknowledgement(b"owned-name\n", "owned-name")
    fp._create_acknowledgement(b"owned-name", "owned-name")
    for payload, expected in [
        (b"", "owned-name"),
        (b"\n", "owned-name"),
        (b"owned-name\nextra\n", "owned-name"),
        (b"owned-name extra", "owned-name"),
        (b"other\n", "owned-name"),
        (b"owned-name\r\n", "owned-name"),
    ]:
        with pytest.raises(fp._VerificationError):
            fp._create_acknowledgement(payload, expected)


@pytest.mark.parametrize(
    "kind,mutation,resources",
    [
        ("volume", lambda value: "", []),
        ("volume", lambda value: value + "\nextra", []),
        ("network", lambda value: "f" * 64, ["volume"]),
        ("network", lambda value: value + " ", ["volume"]),
        ("container", lambda value: "f" * 64, ["volume", "network"]),
    ],
    ids=["volume-empty", "volume-multiple", "network-wrong", "network-extra", "container-wrong"],
)
def test_f1_create_ack_mismatch_stops_before_receipt_and_later_effects(
    tmp_path, request, kind, mutation, resources
):
    repo = make_repo(tmp_path)
    case = tmp_path / request.node.callspec.id
    case.mkdir()
    fake = FakePodman()
    fake.mutate_ack(kind, mutation)
    state = case / "state"
    with engine.single_runner(state):
        provider, manager, _state, spec, record, error = prepare_failure(
            case, repo, fake, state_dir=state, operation_id="OP-ACK-" + kind
        )
        assert error.code == "FIXTURE_PROVISION_FAILED"
        scratch = Path(record["context"]["private_directory"])
        if scratch.exists():
            receipt = json.loads((scratch / "fixture-receipt.json").read_text())
            if receipt.get("version") == 2:
                assert "pending" in receipt
                assert [entry["kind"] for entry in receipt["resources"]] == resources
            else:
                assert [entry["kind"] for entry in receipt["resources"]] == resources
        if kind == "volume":
            assert fake.commands("network", "create") == []
        if kind in ("volume", "network"):
            assert fake.commands("create") == []
            assert fake.commands("start") == []
        # The durable pending create lets recovery remove only the exact
        # acknowledged-mismatch resource; no later provision step may run.
        assert fake.commands("start") == []
        assert fake.containers == {}
        assert fake.networks == {}
        assert fake.volumes == {}
        context = manager._context(record, 60)
        assert provider.inspect(spec, context) is FixtureStatus.ABSENT
        assert record["phase"] == FixturePhase.CLEANED.value


def test_u2_name_collision_and_runtime_errors_never_delete_foreign_resources(tmp_path):
    repo = make_repo(tmp_path)
    spec, context = make_context(repo, tmp_path / "collision")
    volume_name = dict(context.binding)["volume_name"]
    fake = FakePodman()
    fake.add_foreign_volume(volume_name)
    provider = PodmanComposeFixtureProvider(runner=fake)
    with pytest.raises(FixtureLifecycleError) as exc:
        provider.provision(spec, context)
    assert exc.value.code == "FIXTURE_PROVISION_FAILED"
    assert volume_name in fake.volumes
    assert fake.commands("volume", "rm") == []
    assert fake.commands("create") == []

    for index, (label, failure) in enumerate([
        ("exists", ("volume", "exists")),
        ("create", ("volume", "create")),
        ("info", ("info",)),
        ("image", ("image", "inspect")),
    ]):
        case = tmp_path / label
        case.mkdir()
        spec, context = make_context(
            repo, case, instance_id=f"{index + 1:032x}", operation_id=f"OP-{label}"
        )
        fake = FakePodman()
        fake.fail(*failure)
        provider = PodmanComposeFixtureProvider(runner=fake)
        with pytest.raises(FixtureLifecycleError) as exc:
            provider.provision(spec, context)
        assert exc.value.code in {"FIXTURE_PROVISION_FAILED", "FIXTURE_TIMEOUT"}
        assert fake.commands("volume", "rm") == []
        assert fake.commands("container", "rm") == []
        assert fake.commands("network", "rm") == []


def test_u2_image_provenance_and_collision_failures_are_bounded(tmp_path):
    repo = make_repo(tmp_path)
    spec, context = make_context(repo, tmp_path / "image")
    fake = FakePodman()
    fake.image_missing = True
    provider = PodmanComposeFixtureProvider(runner=fake)
    with pytest.raises(FixtureLifecycleError) as exc:
        provider.provision(spec, context)
    assert exc.value.code == "FIXTURE_PROVISION_FAILED"
    assert fake.commands("create") == []

    case = tmp_path / "wrong-image"
    case.mkdir()
    spec, context = make_context(repo, case, instance_id="b" * 32, operation_id="OP-IMAGE")
    fake = FakePodman(digest="sha256:" + "0" * 64)
    provider = PodmanComposeFixtureProvider(runner=fake)
    with pytest.raises(FixtureLifecycleError) as exc:
        provider.provision(spec, context)
    assert exc.value.code == "FIXTURE_PROVISION_FAILED"
    assert fake.commands("create") == []


# ---------------------------------------------------------------------------
# U3: readiness ordering and fail-closed probes
# ---------------------------------------------------------------------------


def _install_probes(monkeypatch, calls: list[str], failures: dict[str, BaseException]):
    def health(endpoint, path, *, deadline, clock):
        calls.append("health")
        failure = failures.get("health")
        if failure is not None:
            raise failure

    def s3_list(endpoint, region, access_key, secret_key, *, forbidden, deadline, clock):
        calls.append("list")
        assert forbidden is not None
        failure = failures.get("list")
        if failure is not None:
            raise failure

    def head_absent(endpoint, region, access_key, secret_key, bucket, *, deadline, clock):
        calls.append("head")
        failure = failures.get("head")
        if failure is not None:
            raise failure

    monkeypatch.setattr(fixture_podman, "probe_health", health)
    monkeypatch.setattr(fixture_podman, "probe_s3_list", s3_list)
    monkeypatch.setattr(fixture_podman, "probe_s3_head_absent", head_absent)


def _effective_container_mutations():
    return {
        "effective-port": lambda record: record["NetworkSettings"]["Ports"]["9000/tcp"][0].__setitem__(
            "HostPort", "1"
        ),
        "effective-ip": lambda record: record["NetworkSettings"]["Ports"]["9001/tcp"][0].__setitem__(
            "HostIp", "0.0.0.0"
        ),
        "effective-extra": lambda record: record["NetworkSettings"]["Ports"].__setitem__(
            "9002/tcp", [{"HostIp": "127.0.0.1", "HostPort": "12345"}]
        ),
        "effective-missing": lambda record: record["NetworkSettings"]["Ports"].pop("9001/tcp"),
        "membership-identity": lambda record: next(
            iter(record["NetworkSettings"]["Networks"].values())
        ).__setitem__("NetworkID", "f" * 64),
    }


def _privilege_field_mutations():
    return {
        "capability": lambda record: record["HostConfig"].__setitem__(
            "CapAdd", ["NET_ADMIN"]
        ),
        "capability-scalar": lambda record: record["HostConfig"].__setitem__(
            "CapAdd", "NET_ADMIN"
        ),
        "device": lambda record: record["HostConfig"].__setitem__("Devices", [{
            "PathOnHost": "/dev/null",
            "PathInContainer": "/dev/null",
            "CgroupPermissions": "rwm",
        }]),
        "device-map": lambda record: record["HostConfig"].__setitem__(
            "Devices", {"PathOnHost": "/dev/null"}
        ),
        "device-request": lambda record: record["HostConfig"].__setitem__(
            "DeviceRequests", [{
                "Driver": "nvidia", "Count": -1, "DeviceIDs": [],
                "Capabilities": [["gpu"]], "Options": {},
            }]
        ),
        "device-request-scalar": lambda record: record["HostConfig"].__setitem__(
            "DeviceRequests", "all"
        ),
        "device-cgroup-rule": lambda record: record["HostConfig"].__setitem__(
            "DeviceCgroupRules", ["c 1:3 rwm"]
        ),
        "device-cgroup-rule-map": lambda record: record["HostConfig"].__setitem__(
            "DeviceCgroupRules", {"rule": "c 1:3 rwm"}
        ),
    }


def test_f3_effective_privilege_and_device_extensions_fail_provision(tmp_path):
    repo = make_repo(tmp_path)
    for index, (label, mutate) in enumerate(_privilege_field_mutations().items()):
        case = tmp_path / label
        case.mkdir()
        spec, context = make_context(
            repo, case, instance_id=f"{index + 1:032x}", operation_id=f"OP-PRIV-{index}"
        )
        fake = FakePodman()
        fake.mutate_inspect("container", mutate)
        provider = PodmanComposeFixtureProvider(runner=fake)
        with pytest.raises(FixtureLifecycleError) as exc:
            provider.provision(spec, context)
        assert exc.value.code == "FIXTURE_PROVISION_FAILED", label
        assert fake.commands("start") == [], label
        assert fake.commands("container", "rm") == [], label
        assert fake.commands("network", "rm") == [], label
        assert fake.commands("volume", "rm") == [], label
        assert (context.private_directory / "fixture-receipt.json").exists(), label
        assert fake.containers, label
        assert fake.networks, label
        assert fake.volumes, label


def test_f3_effective_privilege_and_device_extensions_block_readiness_and_removal(
    tmp_path, monkeypatch
):
    repo = make_repo(tmp_path)
    for index, (label, mutate) in enumerate(_privilege_field_mutations().items()):
        case = tmp_path / f"after-{label}"
        case.mkdir()
        fake = FakePodman()
        state = case / "state"
        calls: list[str] = []
        _install_probes(monkeypatch, calls, {})
        with engine.single_runner(state):
            prepared = prepare_one(
                case, repo, fake, operation_id=f"OP-PRIV-AFTER-{index}",
                state_dir=state,
            )
            record = prepared.record
            context = prepared.manager._context(record, 60)
            handle = fixture_lifecycle._restore_handle(record["handle"])
            calls.clear()
            fake.mutate_inspect("container", mutate)
            with pytest.raises(FixtureLifecycleError) as exc:
                prepared.provider.await_ready(handle, context)
            assert exc.value.code == "FIXTURE_READINESS_FAILED", label
            assert calls == [], label
            assert prepared.provider.inspect(
                prepared.spec, context
            ) is FixtureStatus.UNKNOWN, label
            start = len(fake.calls)
            with pytest.raises(FixtureLifecycleError) as destroyed:
                prepared.provider.destroy(prepared.spec, context)
            assert destroyed.value.code == "FIXTURE_CLEANUP_UNCERTAIN", label
            _assert_no_destructive_effect(fake, start)
            assert calls == [], label
            _assert_retained_cleanup_failure(prepared, fake, start)
            assert calls == [], label
            container, network, volume = _owned_names(record)
            assert container in fake.containers, label
            assert network in fake.networks, label
            assert volume in fake.volumes, label
            fake.clear_mutations()
            fake.containers.clear()
            fake.networks.clear()
            fake.volumes.clear()


class _VersionTimeoutFake(FakePodman):
    def run(self, argv, *, deadline):
        if tuple(argv)[:1] == ("--version",):
            self.calls.append(tuple(argv))
            raise fixture_podman._PodmanTimeout("version command timed out")
        return super().run(argv, deadline=deadline)


@pytest.mark.parametrize(
    "label,version_output,returncode,timeout",
    [
        ("alternate", b"podman version 4.9.4\n", None, False),
        ("suffix", b"podman version 4.9.3 extra\n", None, False),
        ("leading-space", b" podman version 4.9.3\n", None, False),
        ("extra-line", b"podman version 4.9.3\nextra\n", None, False),
        ("malformed-bytes", b"\xff\xfe\n", None, False),
        ("nonzero", None, 125, False),
        ("timeout", None, None, True),
    ],
)
def test_f3_runtime_version_mismatch_refuses_provision_before_effects(
    tmp_path, label, version_output, returncode, timeout
):
    repo = make_repo(tmp_path)
    case = tmp_path / label
    case.mkdir()
    fake = _VersionTimeoutFake() if timeout else FakePodman()
    if version_output is not None:
        assert not timeout
        fake.version_output = version_output
    if returncode is not None:
        fake.fail("--version", returncode=returncode)
    state = case / "state"
    with engine.single_runner(state):
        provider, manager, _state, spec, record, error = prepare_failure(
            case, repo, fake, state_dir=state, operation_id=f"OP-VERSION-{label}"
        )
        assert error.code in {"FIXTURE_PROVISION_FAILED", "FIXTURE_TIMEOUT"}, label
        if timeout:
            assert error.code == "FIXTURE_TIMEOUT", label
        else:
            assert error.code == "FIXTURE_PROVISION_FAILED", label
        assert fake.commands("--version"), label
        assert fake.commands("info") == [], label
        assert fake.commands("create") == [], label
        assert fake.commands("start") == [], label
        assert fake.commands("stop") == [], label
        assert fake.commands("container", "rm") == [], label
        assert fake.commands("network", "rm") == [], label
        assert fake.commands("volume", "rm") == [], label
        context = manager._context(record, 60)
        assert provider.inspect(spec, context) is FixtureStatus.UNKNOWN, label
        assert Path(record["context"]["private_directory"]).exists(), label
        assert record["phase"] != FixturePhase.CLEANED.value, label
        start = len(fake.calls)
        results = FixtureRecovery(
            store=FixtureStore(state), registry=registry(provider)
        ).reconcile(operation_id=f"OP-VERSION-{label}")
    assert len(results) == 1, label
    assert not results[0].cleaned, label
    assert results[0].code in {
        "FIXTURE_PROVISION_FAILED", "FIXTURE_TIMEOUT", "FIXTURE_CLEANUP_UNCERTAIN",
    }, label
    _assert_no_destructive_effect(fake, start)
    record = FixtureStore(state).read_instance(record["instance_id"])
    assert record is not None, label
    assert record["phase"] in {
        FixturePhase.CLEANUP_PENDING.value, FixturePhase.UNCERTAIN.value,
    }, label
    assert Path(record["context"]["private_directory"]).exists(), label


def test_f3_runtime_version_flip_blocks_readiness_inspection_and_cleanup(
    tmp_path, monkeypatch
):
    repo = make_repo(tmp_path)
    fake = FakePodman()
    state = tmp_path / "state"
    calls: list[str] = []
    _install_probes(monkeypatch, calls, {})
    with engine.single_runner(state):
        prepared = prepare_one(tmp_path, repo, fake, state_dir=state)
        record = prepared.record
        context = prepared.manager._context(record, 60)
        handle = fixture_lifecycle._restore_handle(record["handle"])
        container, network, volume = _owned_names(record)
        fake.version_output = b"podman version 4.9.4\n"
        calls.clear()
        with pytest.raises(FixtureLifecycleError) as exc:
            prepared.provider.await_ready(handle, context)
        assert exc.value.code == "FIXTURE_READINESS_FAILED"
        assert calls == []
        assert prepared.provider.inspect(prepared.spec, context) is FixtureStatus.UNKNOWN
        start = len(fake.calls)
        with pytest.raises(FixtureLifecycleError) as destroyed:
            prepared.provider.destroy(prepared.spec, context)
        assert destroyed.value.code == "FIXTURE_CLEANUP_UNCERTAIN"
        _assert_no_destructive_effect(fake, start)
        assert calls == []
        assert container in fake.containers
        assert network in fake.networks
        assert volume in fake.volumes
        _assert_retained_cleanup_failure(prepared, fake, start)
        assert container in fake.containers
        assert network in fake.networks
        assert volume in fake.volumes
        retry_start = len(fake.calls)
        results = FixtureRecovery(
            store=FixtureStore(state), registry=registry(prepared.provider)
        ).reconcile(operation_id=prepared.operation_id)
        assert len(results) == 1
        assert not results[0].cleaned
        assert results[0].code in {
            "FIXTURE_OPERATION_ABORTED", "FIXTURE_CLEANUP_UNCERTAIN",
        }
        _assert_no_destructive_effect(fake, retry_start)
        assert container in fake.containers
        assert network in fake.networks
        assert volume in fake.volumes
        assert prepared.scratch.exists()
        fake.containers.clear()
        fake.networks.clear()
        fake.volumes.clear()


def test_f2_effective_topology_mismatch_blocks_readiness_and_deletion(tmp_path):
    repo = make_repo(tmp_path)
    for index, (label, mutation) in enumerate(_effective_container_mutations().items()):
        case = tmp_path / label
        case.mkdir()
        fake = FakePodman()
        state = case / "state"
        with engine.single_runner(state):
            prepared = prepare_one(
                case, repo, fake, operation_id=f"OP-EFFECTIVE-{index}", state_dir=state
            )
            record = prepared.record
            context = prepared.manager._context(record, 60)
            handle = fixture_lifecycle._restore_handle(record["handle"])
            fake.mutate_inspect("container", mutation)
            with pytest.raises(FixtureLifecycleError) as exc:
                prepared.provider.await_ready(handle, context)
            assert exc.value.code == "FIXTURE_READINESS_FAILED", label
            assert prepared.provider.inspect(prepared.spec, context) is FixtureStatus.UNKNOWN
            with pytest.raises(FixtureCleanupError):
                prepared.session.abort()
            assert fake.commands("container", "rm") == [], label
            assert fake.commands("network", "rm") == [], label
            assert fake.commands("volume", "rm") == [], label
            container, network, volume = _owned_names(record)
            assert container in fake.containers, label
            assert network in fake.networks, label
            assert volume in fake.volumes, label


def test_f2_typed_network_identity_mismatch_blocks_readiness_and_deletion(tmp_path):
    repo = make_repo(tmp_path)
    fake = FakePodman()
    state = tmp_path / "state"
    with engine.single_runner(state):
        prepared = prepare_one(tmp_path, repo, fake)
        record = prepared.record
        context = prepared.manager._context(record, 60)
        handle = fixture_lifecycle._restore_handle(record["handle"])
        fake.mutate_inspect("network", lambda observed: observed.__setitem__("id", "f" * 64))
        with pytest.raises(FixtureLifecycleError) as exc:
            prepared.provider.await_ready(handle, context)
        assert exc.value.code == "FIXTURE_READINESS_FAILED"
        assert prepared.provider.inspect(prepared.spec, context) is FixtureStatus.UNKNOWN
        with pytest.raises(FixtureCleanupError):
            prepared.session.abort()
        assert fake.commands("container", "rm") == []
        assert fake.commands("network", "rm") == []
        assert fake.commands("volume", "rm") == []


def test_u3_success_order_is_health_list_absent_head(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    fake = FakePodman()
    calls: list[str] = []
    _install_probes(monkeypatch, calls, {})
    state = tmp_path / "state"
    with engine.single_runner(state):
        prepared = prepare_one(tmp_path, repo, fake)
        try:
            assert calls == ["health", "list", "head"]
            assert prepared.session.connections[0].environment
        finally:
            _abort_if_ready(prepared)
    assert fake.volumes == {}
    assert fake.containers == {}


@pytest.mark.parametrize("stage,error_code", [
    ("list", "FIXTURE_READINESS_FAILED"),
    ("head", "FIXTURE_READINESS_FAILED"),
    ("health", "FIXTURE_TIMEOUT"),
])
def test_u3_failed_probe_never_returns_a_connection(
    tmp_path, monkeypatch, stage, error_code
):
    repo = make_repo(tmp_path)
    fake = FakePodman()
    calls: list[str] = []
    failure = FixtureProbeError(error_code)
    _install_probes(monkeypatch, calls, {stage: failure})
    state = tmp_path / "state"
    with engine.single_runner(state):
        with pytest.raises(FixturePreparationError) as exc:
            prepare_one(tmp_path, repo, fake)
        assert exc.value.code == error_code
        assert calls == (["health", "list", "head"][: ["health", "list", "head"].index(stage) + 1])
    assert fake.volumes == {}
    assert fake.networks == {}
    assert fake.containers == {}


def test_u3_malformed_reply_and_cancellation_are_refused(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    fake = FakePodman()
    calls: list[str] = []
    _install_probes(monkeypatch, calls, {"list": FixtureProbeError()})
    with engine.single_runner(tmp_path / "state"):
        with pytest.raises(FixturePreparationError) as exc:
            prepare_one(tmp_path, repo, fake)
        assert exc.value.code == "FIXTURE_READINESS_FAILED"
    assert fake.containers == {}

    fake = FakePodman()
    calls = []
    _install_probes(monkeypatch, calls, {"health": KeyboardInterrupt()})
    with engine.single_runner(tmp_path / "state-cancel"):
        with pytest.raises(KeyboardInterrupt):
            prepare_one(
                tmp_path, repo, fake, operation_id="OP-CANCEL",
                state_dir=tmp_path / "state-cancel",
            )
        operation = FixtureStore(tmp_path / "state-cancel").read_operation("OP-CANCEL")
        assert operation is not None
        assert operation["phase"] == FixturePhase.CLEANED.value
    assert fake.volumes == {}
    assert fake.containers == {}


# ---------------------------------------------------------------------------
# U4: transient credentials and declared exports
# ---------------------------------------------------------------------------


def _credential_file(prepared: Prepared) -> tuple[str, str]:
    text = (prepared.scratch / "fixture-env").read_text()
    values = dict(line.split("=", 1) for line in text.splitlines() if line)
    return values["RUSTFS_ACCESS_KEY"], values["RUSTFS_SECRET_KEY"]


def test_u4_credentials_exports_and_redaction(tmp_path):
    repo = make_repo(tmp_path)
    collected: list[tuple[Prepared, str, str, dict]] = []
    for index, name in enumerate(("one", "two")):
        fake = FakePodman()
        state = tmp_path / f"state-{name}"
        case = tmp_path / name
        case.mkdir()
        with engine.single_runner(state):
            prepared = prepare_one(
                case, repo, fake, operation_id=f"OP-{index}", state_dir=state
            )
            try:
                access, secret = _credential_file(prepared)
                connection = prepared.session.connections[0]
                exports = dict(connection.environment)
                binding = dict(prepared.record["binding"])
                assert exports == {
                    "RUSTFS_ENDPOINT": f"http://127.0.0.1:{next(p['host_port'] for p in binding['ports'] if p['variable'] == 'RUSTFS_PORT')}",
                    "RUSTFS_REGION": "us-east-1",
                    "RUSTFS_BUCKET": "cg-" + prepared.instance_id,
                    "RUSTFS_ACCESS_KEY": access,
                    "RUSTFS_SECRET_KEY": secret,
                }
                assert stat.S_IMODE(os.stat(prepared.scratch).st_mode) == 0o700
                assert stat.S_IMODE(os.stat(prepared.scratch / "fixture-env").st_mode) == 0o600
                assert access not in ("quervant-test-access", "quervant-test-secret")
                assert secret not in ("quervant-test-access", "quervant-test-secret")
                secret_bytes = secret.encode()
                access_bytes = access.encode()
                for path in (
                    FixtureStore(state).operation_path(f"OP-{index}"),
                    FixtureStore(state).instance_path(prepared.instance_id),
                    prepared.scratch / "fixture-receipt.json",
                ):
                    payload = path.read_bytes()
                    assert secret_bytes not in payload
                    assert access_bytes not in payload
                assert secret not in json.dumps(prepared.session.redacted())
                assert secret not in repr(connection)
                for command in fake.calls:
                    for token in command:
                        assert secret not in token
                        assert access not in token
                collected.append((prepared, access, secret, exports))
            finally:
                _abort_if_ready(prepared)
    assert collected[0][1] != collected[1][1]
    assert collected[0][2] != collected[1][2]


def test_u4_unsafe_credential_file_is_refused(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    fake = FakePodman()
    state = tmp_path / "state"
    with engine.single_runner(state):
        prepared = prepare_one(tmp_path, repo, fake)
        try:
            access, secret = _credential_file(prepared)

            def context() -> FixtureContext:
                record = FixtureStore(state).read_instance(prepared.instance_id)
                assert record is not None
                return prepared.manager._context(
                    record, 60, startup_deadline=time.monotonic() + 30
                )

            handle = fixture_lifecycle._restore_handle(prepared.record["handle"])
            path = prepared.scratch / "fixture-env"
            target = tmp_path / "outside-env"
            target.write_text(
                f"RUSTFS_ACCESS_KEY={access}\nRUSTFS_SECRET_KEY={secret}\n"
            )
            os.chmod(target, 0o600)
            path.unlink()
            os.symlink(target, path)
            with pytest.raises(FixtureLifecycleError):
                prepared.provider.await_ready(handle, context())

            path.unlink()
            path.write_text(
                f"RUSTFS_ACCESS_KEY={access}\nRUSTFS_SECRET_KEY={secret}\n"
            )
            os.chmod(path, 0o644)
            with pytest.raises(FixtureLifecycleError):
                prepared.provider.await_ready(handle, context())
        finally:
            _abort_if_ready(prepared)
    assert fake.containers == {}


# ---------------------------------------------------------------------------
# U5: ownership-proven removal
# ---------------------------------------------------------------------------


def test_u5_normal_cleanup_uses_reverse_dependency_order_and_preserves_unrelated(
    tmp_path,
):
    repo = make_repo(tmp_path)
    fake = FakePodman()
    state = tmp_path / "state"
    with engine.single_runner(state):
        prepared = prepare_one(tmp_path, repo, fake)
        container, network, volume = _owned_names(prepared.record)
        fake.add_unrelated_resources("keep")
        prepared.session.abort()
        assert container not in fake.containers
        assert network not in fake.networks
        assert volume not in fake.volumes
        assert "cg-unrelated-keep" in fake.volumes
        assert "cg-unrelated-keep" in fake.networks
        assert "cg-unrelated-keep" in fake.containers
        removals = [
            command for command in fake.calls
            if command[:2] in (
                ("container", "rm"), ("network", "rm"), ("volume", "rm"),
            )
        ]
        assert [command[:2] for command in removals] == [
            ("container", "rm"), ("network", "rm"), ("volume", "rm"),
        ]
    operation = FixtureStore(state).read_operation(OPERATION)
    assert operation is not None
    assert operation["phase"] == FixturePhase.CLEANED.value
    assert not prepared.scratch.exists()


@pytest.mark.parametrize("failure,removed", [
    (("stop",), ()),
    (("container", "rm"), ()),
    (("network", "inspect"), ()),
    (("network", "rm"), ("container rm",)),
    (("volume", "rm"), ("container rm", "network rm")),
])
def test_u5_cleanup_failure_preserves_evidence_and_never_advances(
    tmp_path, failure, removed
):
    repo = make_repo(tmp_path)
    fake = FakePodman()
    state = tmp_path / "state"
    with engine.single_runner(state):
        prepared = prepare_one(tmp_path, repo, fake)
        container, network, volume = _owned_names(prepared.record)
        fake.fail(*failure)
        with pytest.raises(FixtureCleanupError):
            prepared.session.abort()
        attempted = [
            "container rm" if command[:2] == ("container", "rm")
            else "network rm" if command[:2] == ("network", "rm")
            else "volume rm" if command[:2] == ("volume", "rm")
            else ""
            for command in fake.calls
        ]
        attempted = [item for item in attempted if item]
        successful = []
        if container not in fake.containers:
            successful.append("container rm")
        if network not in fake.networks:
            successful.append("network rm")
        if volume not in fake.volumes:
            successful.append("volume rm")
        assert successful == list(removed)
        order = {"container rm": 0, "network rm": 1, "volume rm": 2}
        positions = [order[command] for command in attempted]
        assert positions == sorted(positions)
        record = FixtureStore(state).read_instance(prepared.instance_id)
        assert record is not None
        assert record["phase"] in {
            FixturePhase.CLEANUP_PENDING.value, FixturePhase.UNCERTAIN.value,
        }
        operation = FixtureStore(state).read_operation(OPERATION)
        assert operation is not None
        assert operation["phase"] in {
            FixturePhase.CLEANUP_PENDING.value, FixturePhase.UNCERTAIN.value,
        }
        if "container rm" not in removed:
            assert container in fake.containers
        if "network rm" not in removed:
            assert network in fake.networks
        if "volume rm" not in removed:
            assert volume in fake.volumes


def test_u5_foreign_attachment_and_changed_identity_block_removal(tmp_path):
    repo = make_repo(tmp_path)
    for index, kind in enumerate(("foreign", "identity", "receipt")):
        case = tmp_path / kind
        case.mkdir()
        fake = FakePodman()
        state = case / "state"
        with engine.single_runner(state):
            prepared = prepare_one(case, repo, fake, operation_id=f"OP-{index}")
            container, network, _volume = _owned_names(prepared.record)
            if kind == "foreign":
                fake.add_foreign_container("cg-foreign", network=network)
            elif kind == "identity":
                fake.mutate_inspect("network", lambda record: record.__setitem__("id", "f" * 64))
            else:
                (prepared.scratch / "fixture-receipt.json").unlink()
            with pytest.raises(FixtureCleanupError):
                prepared.session.abort()
            assert fake.commands("container", "rm") == []
            assert fake.commands("network", "rm") == []
            assert fake.commands("volume", "rm") == []
            assert container in fake.containers
            assert network in fake.networks
            assert prepared.scratch.exists()
            fake.clear_mutations()
            # Direct removal of the disposable fake state; no broad host action.
            del fake.containers[container]
            del fake.networks[network]


def test_f3_owned_export_policy_rejects_extra_and_swapped_bindings_before_effects(tmp_path):
    repo = make_repo(tmp_path)
    valid = dict(spec_for().exports)
    invalid = {
        "extra-sixth": {**valid, "RUSTFS_EXTRA": "us-east-1"},
        "missing-region": {
            key: value for key, value in valid.items() if key != "RUSTFS_REGION"
        },
        "duplicate-region": {
            **{key: value for key, value in valid.items() if key != "RUSTFS_BUCKET"},
            "RUSTFS_ALT_REGION": "us-east-1",
        },
        "alternate-endpoint": {**valid, "RUSTFS_ENDPOINT": "${endpoint.RUSTFS_CONSOLE_PORT}"},
        "alternate-region": {**valid, "RUSTFS_REGION": "eu-west-1"},
        "alternate-credential": {
            **valid, "RUSTFS_ACCESS_KEY": "${generated.RUSTFS_SECRET_KEY}"
        },
    }
    for index, (label, exports) in enumerate(invalid.items()):
        case = tmp_path / label
        case.mkdir()
        spec, context = make_context(
            repo, case, spec=dataclasses.replace(spec_for(), exports=exports),
            instance_id=f"{index + 1:032x}", operation_id=f"OP-EXPORT-{index}",
        )
        fake = FakePodman()
        provider = PodmanComposeFixtureProvider(runner=fake)
        with pytest.raises(FixtureLifecycleError) as exc:
            provider.provision(spec, context)
        assert exc.value.code == "FIXTURE_CONFIG_INVALID", label
        assert fake.calls == [], label
        assert list(context.private_directory.iterdir()) == [], label


def test_f3_alternative_export_names_bind_the_same_readiness_values(tmp_path):
    repo = make_repo(tmp_path)
    spec, context = make_context(repo, tmp_path / "alternative", spec=spec_for(export_prefix="ALT_"))
    fake = FakePodman()
    provider = PodmanComposeFixtureProvider(runner=fake)
    handle = provider.provision(spec, context)
    authority = fixture_podman._attested_authority(spec, context)
    credentials = fixture_podman._read_credentials(context)
    _plan, resolved = fixture_podman._export_plans(spec, authority, credentials)
    connection = provider.await_ready(handle, context)
    assert dict(connection.environment) == resolved
    assert set(resolved) == set(spec.exports)
    receipt = json.loads((context.private_directory / "fixture-receipt.json").read_text())
    assert {entry["name"] for entry in receipt["exports"]} == set(spec.exports)
    assert len(receipt["exports"]) == 5
    provider.destroy(spec, context)


def _swap_export_references(payload: dict, first: str, second: str) -> None:
    by_name = {entry["name"]: entry for entry in payload["exports"]}
    by_name[first]["reference"], by_name[second]["reference"] = (
        by_name[second]["reference"],
        by_name[first]["reference"],
    )


def test_f2_receipt_binding_must_match_pinned_declaration(tmp_path):
    repo = make_repo(tmp_path)
    spec = spec_for(export_prefix="ALT_")
    cases = (
        "swap-endpoint-region",
        "swap-credentials",
        "joint-region",
        "health-path",
    )
    for index, mode in enumerate(cases):
        case = tmp_path / mode
        case.mkdir()
        fake = FakePodman()
        state = case / "state"
        with engine.single_runner(state):
            prepared = prepare_one(
                case, repo, fake, spec=spec,
                operation_id=f"OP-F2-RECEIPT-{index}", state_dir=state,
            )
            path = prepared.scratch / "fixture-receipt.json"
            payload = json.loads(path.read_text())
            if mode == "swap-endpoint-region":
                _swap_export_references(payload, "ALT_ENDPOINT", "ALT_REGION")
            elif mode == "swap-credentials":
                _swap_export_references(payload, "ALT_ACCESS_KEY", "ALT_SECRET_KEY")
            elif mode == "joint-region":
                payload["readiness"]["region"] = {"kind": "literal", "value": "eu-west-1"}
                by_name = {entry["name"]: entry for entry in payload["exports"]}
                by_name["ALT_REGION"]["reference"] = {
                    "kind": "literal", "value": "eu-west-1",
                }
            else:
                payload["readiness"]["health_path"] = "/tampered"
            path.write_text(json.dumps(payload))
            os.chmod(path, 0o600)
            context = prepared.manager._context(prepared.record, 60)
            handle = fixture_lifecycle._restore_handle(prepared.record["handle"])
            assert prepared.provider.inspect(prepared.spec, context) is FixtureStatus.UNKNOWN
            with pytest.raises(FixtureLifecycleError) as ready:
                prepared.provider.await_ready(handle, context)
            assert ready.value.code == "FIXTURE_IDENTITY_MISMATCH"
            start = len(fake.calls)
            with pytest.raises(FixtureLifecycleError) as destroyed:
                prepared.provider.destroy(prepared.spec, context)
            assert destroyed.value.code == "FIXTURE_CLEANUP_UNCERTAIN"
            _assert_no_destructive_effect(fake, start)
            _assert_retained_cleanup_failure(prepared, fake, start)
            fake.containers.clear()
            fake.networks.clear()
            fake.volumes.clear()


def test_f2_supplied_spec_and_missing_pin_refuse_before_effects(tmp_path):
    repo = make_repo(tmp_path)
    spec, context = make_context(repo, tmp_path / "supplied")
    changed = spec_for(export_prefix="OTHER_")
    fake = FakePodman()
    provider = PodmanComposeFixtureProvider(runner=fake)
    with pytest.raises(FixtureLifecycleError) as exc:
        provider.provision(changed, context)
    assert exc.value.code == "FIXTURE_CONFIG_INVALID"
    assert fake.calls == []
    assert list(context.private_directory.iterdir()) == []

    missing = dataclasses.replace(context, owned_readiness=None, owned_exports=None)
    for operation in (
        lambda: provider.provision(spec, missing),
        lambda: provider.destroy(spec, missing),
        lambda: provider.await_ready(
            fixture_podman.FixtureHandle(
                spec.fixture_id, "podman-compose", missing.instance_id,
                FixtureOwnership.ATTEMPT, (),
            ),
            missing,
        ),
    ):
        with pytest.raises(FixtureLifecycleError) as refused:
            operation()
        assert refused.value.code in {
            "FIXTURE_ADMISSION_FAILED", "FIXTURE_IDENTITY_MISMATCH",
        }
        assert fake.calls == []
        assert list(context.private_directory.iterdir()) == []
    assert provider.inspect(spec, missing) is FixtureStatus.UNKNOWN
    assert fake.calls == []


def test_f2_manager_receipt_tamper_between_provision_and_readiness_is_retained(tmp_path):
    from codegrinder.fixture_compose import RestrictedComposeCompiler, TrustedBindingAllocator

    class TamperingProvider(PodmanComposeFixtureProvider):
        def provision(self, spec, context):
            handle = super().provision(spec, context)
            path = context.private_directory / "fixture-receipt.json"
            payload = json.loads(path.read_text())
            _swap_export_references(payload, "ALT_ENDPOINT", "ALT_REGION")
            path.write_text(json.dumps(payload))
            os.chmod(path, 0o600)
            return handle

    repo = make_repo(tmp_path)
    spec = spec_for(export_prefix="ALT_")
    fake = FakePodman()
    provider = TamperingProvider(runner=fake)
    state = tmp_path / "state"
    manager = FixtureManager(state_dir=state, registry=registry(provider))
    with engine.single_runner(state):
        with pytest.raises(FixturePreparationError) as exc:
            manager.prepare_v2(
                operation_id="OP-F2-MANAGER",
                pr_id=PR_ID,
                stage=STAGE,
                fixture_ids=[spec.fixture_id],
                specs={spec.fixture_id: spec},
                selection=repo.selection(),
                attestor=RestrictedComposeCompiler(),
                allocator=TrustedBindingAllocator(
                    lambda variables: default_ports(variables)
                ),
            )
    assert exc.value.code == "FIXTURE_READINESS_FAILED"
    assert fake.commands("stop") == []
    assert fake.commands("container", "rm") == []
    assert fake.commands("network", "rm") == []
    assert fake.commands("volume", "rm") == []
    operation = FixtureStore(state).read_operation("OP-F2-MANAGER")
    assert operation is not None
    assert operation["phase"] in {
        FixturePhase.CLEANUP_PENDING.value, FixturePhase.UNCERTAIN.value,
    }
    instance_id = operation["instance_ids"][0]
    record = FixtureStore(state).read_instance(instance_id)
    assert record is not None
    assert record["phase"] != FixturePhase.CLEANED.value
    assert record["error"]["code"] in {
        "FIXTURE_READINESS_FAILED", "FIXTURE_CLEANUP_UNCERTAIN",
    }
    assert instance_id in operation["cleanup"]["retained_instance_ids"]
    fake.containers.clear()
    fake.networks.clear()
    fake.volumes.clear()


def test_f3_tampered_receipt_export_cannot_gain_readiness_or_cleanup_authority(tmp_path):
    repo = make_repo(tmp_path)
    for index, mode in enumerate(("extra", "swapped")):
        case = tmp_path / mode
        case.mkdir()
        fake = FakePodman()
        state = case / "state"
        with engine.single_runner(state):
            prepared = prepare_one(case, repo, fake, operation_id=f"OP-RECEIPT-{index}", state_dir=state)
            record = prepared.record
            context = prepared.manager._context(record, 60)
            handle = fixture_lifecycle._restore_handle(record["handle"])
            path = Path(record["context"]["private_directory"]) / "fixture-receipt.json"
            payload = json.loads(path.read_text())
            if mode == "extra":
                payload["exports"].append({
                    "name": "RUSTFS_EXTRA",
                    "reference": {"kind": "literal", "value": "us-east-1"},
                })
            else:
                endpoint = next(
                    entry for entry in payload["exports"]
                    if entry["reference"]["kind"] == "endpoint"
                )
                endpoint["reference"] = {
                    "kind": "endpoint", "name": "RUSTFS_CONSOLE_PORT"
                }
            path.write_text(json.dumps(payload))
            os.chmod(path, 0o600)
            assert prepared.provider.inspect(prepared.spec, context) is FixtureStatus.UNKNOWN
            with pytest.raises(FixtureLifecycleError):
                prepared.provider.await_ready(handle, context)
            with pytest.raises(FixtureLifecycleError):
                prepared.provider.destroy(prepared.spec, context)
            assert fake.commands("container", "rm") == []
            assert fake.commands("network", "rm") == []
            assert fake.commands("volume", "rm") == []


def test_u5_repeated_proven_absence_is_safe(tmp_path):
    repo = make_repo(tmp_path)
    fake = FakePodman()
    state = tmp_path / "state"
    with engine.single_runner(state):
        prepared = prepare_one(tmp_path, repo, fake)
        prepared.session.abort()
        record = FixtureStore(state).read_instance(prepared.instance_id)
        assert record is not None
        context = prepared.manager._context(record, 60)
        assert prepared.provider.inspect(prepared.spec, context) is FixtureStatus.ABSENT
        before = len(fake.calls)
        prepared.provider.destroy(prepared.spec, context)
        repeated = fake.calls[before:]
        assert not any(
            command[:2] in (("container", "rm"), ("network", "rm"), ("volume", "rm"))
            for command in repeated
        )


def test_f4_nonzero_removal_after_deletion_retains_pending_evidence(tmp_path):
    repo = make_repo(tmp_path)
    for index, (kind, prefix) in enumerate([
        ("container", ("container", "rm")),
        ("network", ("network", "rm")),
        ("volume", ("volume", "rm")),
    ]):
        case = tmp_path / kind
        case.mkdir()
        fake = FakePodman()
        state = case / "state"
        with engine.single_runner(state):
            prepared = prepare_one(case, repo, fake, operation_id=f"OP-REMOVE-{index}", state_dir=state)
            container, network, volume = _owned_names(prepared.record)
            fake.fail_after_effect(*prefix)
            with pytest.raises(FixtureCleanupError):
                prepared.session.abort()
            if kind == "container":
                assert container not in fake.containers
                assert fake.commands("network", "rm") == []
                assert fake.commands("volume", "rm") == []
            elif kind == "network":
                assert container not in fake.containers
                assert network not in fake.networks
                assert fake.commands("volume", "rm") == []
            else:
                assert container not in fake.containers
                assert network not in fake.networks
                assert volume not in fake.volumes
            record = FixtureStore(state).read_instance(prepared.instance_id)
            assert record is not None
            assert record["phase"] in {
                FixturePhase.CLEANUP_PENDING.value, FixturePhase.UNCERTAIN.value,
            }
            assert record["error"]["code"] == "FIXTURE_CLEANUP_FAILED"
            operation = FixtureStore(state).read_operation(f"OP-REMOVE-{index}")
            assert operation is not None
            assert operation["phase"] in {
                FixturePhase.CLEANUP_PENDING.value, FixturePhase.UNCERTAIN.value,
            }


def test_u5_surviving_workload_refuses_teardown(tmp_path):
    repo = make_repo(tmp_path)
    fake = FakePodman()
    state = tmp_path / "state"
    with engine.single_runner(state):
        prepared = prepare_one(tmp_path, repo, fake)
        identity = {
            "pid": os.getpid(),
            "boot_id": "12345678-1234-4234-8234-123456789abc",
            "start_ticks": "77",
        }
        with pytest.raises(FixtureExecutionError) as exc:
            prepared.session.run_workload(
                qualify=lambda connections: None,
                admit=lambda: None,
                launch=lambda: identity,
                quiesce=lambda identity, timeout: None,
                observe=lambda identity: fixture_lifecycle.PROCESS_ACTIVE,
            )
        assert exc.value.code == "FIXTURE_WORKLOAD_ACTIVE"
        assert fake.commands("container", "rm") == []
        assert fake.commands("network", "rm") == []
        assert fake.commands("volume", "rm") == []
        operation = FixtureStore(state).read_operation(OPERATION)
        assert operation is not None
        assert operation["phase"] == FixturePhase.UNCERTAIN.value


# ---------------------------------------------------------------------------
# U6: gate helper
# ---------------------------------------------------------------------------


def _run_gate(
    tmp_path: Path, name: str, source: str, required: str | None
) -> subprocess.CompletedProcess:
    path = tmp_path / f"test_{name}.py"
    path.write_text(source, encoding="utf-8")
    node_id = f"{path.name}::test_case"
    args = [
        sys.executable, "-m", "pytest", "-q", "-o", "addopts=",
        "--strict-markers", "-p", "fixture_gate",
    ]
    if required is not None:
        args.extend(["--fixture-required-test", required or node_id])
    args.append(path.name)
    env = dict(os.environ, PYTHONPATH=str(SCRIPTS))
    return subprocess.run(
        args, capture_output=True, text=True, env=env, cwd=tmp_path,
    )


def test_u6_gate_accepts_a_complete_passing_collection(tmp_path):
    result = _run_gate(
        tmp_path, "passing", "def test_case():\n    assert True\n", ""
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_u6_gate_rejects_zero_registered_cases_even_when_a_test_passes(tmp_path):
    result = _run_gate(
        tmp_path,
        "zero-registered",
        "def test_case():\n    assert True\n",
        None,
    )
    output = result.stdout + result.stderr
    assert result.returncode != 0
    assert "1 passed" in result.stdout
    assert "FIXTURE GATE: no mandatory runtime cases were registered" in output


def _run_fixture_script(
    tmp_path: Path, source: str, *, podman_version: str = "podman version 4.9.3"
) -> tuple[subprocess.CompletedProcess, Path]:
    root = tmp_path / "fixture-root"
    scripts = root / "scripts"
    scripts.mkdir(parents=True)
    script = scripts / "test-fixtures.sh"
    script.write_text(source, encoding="utf-8")
    for module in (
        "fixture_gate.py", "fixture_e2e_diagnostics.py",
        "fixture_e2e_schema.py", "fixture_e2e_report.py",
        "fixture_child_diagnostics.py",
    ):
        shutil.copyfile(SCRIPTS / module, scripts / module)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    podman = bin_dir / "podman"
    podman.write_text(
        "#!/bin/sh\n"
        "case \"$1\" in\n"
        f"  --version) echo '{podman_version}'; exit 0 ;;\n"
        "  info) case \"$3\" in\n"
        "    *Rootless*) echo true ;;\n"
        "    *NetworkBackend*) echo netavark ;;\n"
        "    *OCIRuntime.Name*) echo crun ;;\n"
        "    *) exit 125 ;;\n"
        "  esac; exit 0 ;;\n"
        "  image) if [ \"$2\" = exists ]; then exit 0; fi\n"
        "    if [ \"$2\" = inspect ]; then\n"
        "      echo 'sha256:69bd3c4d8d79b74723bfd68c9fbd9085155d4d4b44a5a136d87502f3075cc68c'\n"
        "      exit 0\n"
        "    fi; exit 125 ;;\n"
        "  *) exit 125 ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    os.chmod(podman, 0o755)
    uv = bin_dir / "uv"
    uv.write_text(
        f"#!{sys.executable}\n"
        "import os, pathlib, sys\n"
        "args = sys.argv[1:]\n"
        "with open(os.environ['UV_LOG'], 'a', encoding='utf-8') as handle:\n"
        "    handle.write('UV_CALLED ' + ' '.join(args) + '\\n')\n"
        "if args[:1] == ['run']:\n"
        "    args = args[1:]\n"
        "if args[:1] == ['--no-sync']:\n"
        "    args = args[1:]\n"
        "if args[:1] == ['pytest']:\n"
        "    required = []\n"
        "    index = 0\n"
        "    while index < len(args):\n"
        "        if args[index] == '--fixture-required-test':\n"
        "            required.append(args[index + 1]); index += 2\n"
        "        else:\n"
        "            index += 1\n"
        "    junit = next(a.split('=', 1)[1] for a in args if a.startswith('--junitxml='))\n"
        "    cases = []\n"
        "    for nodeid in required:\n"
        "        file_part, rest = nodeid.split('::', 1)\n"
        "        symbols = rest.split('::')\n"
        "        module = file_part[:-3].replace('/', '.')\n"
        "        classname = '.'.join([module, *symbols[:-1]])\n"
        "        cases.append(f'<testcase classname=\"{classname}\" name=\"{symbols[-1]}\" time=\"0.01\" />')\n"
        "    pathlib.Path(junit).write_text('<testsuites><testsuite>' + ''.join(cases) + '</testsuite></testsuites>', encoding='utf-8')\n"
        "    sys.exit(0)\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    os.chmod(uv, 0o755)
    log = tmp_path / "uv.log"
    log.write_text("", encoding="utf-8")
    env = dict(
        os.environ,
        PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        UV_LOG=str(log),
    )
    env.pop("CODEGRINDER_CHECK_ARTIFACT_DIR", None)
    env.pop("CODEGRINDER_FIXTURE_RUNTIME_EVIDENCE", None)
    result = subprocess.run(
        ["bash", str(script)], capture_output=True, text=True, cwd=root, env=env
    )
    return result, log


def test_f4_shell_gate_rejects_version_suffix_before_uv(tmp_path):
    source = (SCRIPTS / "test-fixtures.sh").read_text(encoding="utf-8")
    result, log = _run_fixture_script(
        tmp_path, source, podman_version="podman version 4.9.3 extra"
    )
    assert result.returncode != 0
    assert "FIXTURE GATE FAILED" in result.stderr
    assert "podman 4.9.3 is required" in result.stderr
    assert log.read_text(encoding="utf-8") == ""


def test_f4_shell_gate_rejects_empty_registration_before_uv(tmp_path):
    source = (SCRIPTS / "test-fixtures.sh").read_text(encoding="utf-8")
    empty = re.sub(
        r"required_tests=\(\n(?:  .*\n)+\)",
        "required_tests=()\n",
        source,
        count=1,
    )
    assert "required_tests=()" in empty
    exact_result, exact_log = _run_fixture_script(tmp_path / "exact", source)
    assert exact_result.returncode == 0, exact_result.stderr
    assert "UV_CALLED" in exact_log.read_text(encoding="utf-8")
    result, log = _run_fixture_script(tmp_path / "empty", empty)
    assert result.returncode != 0
    assert "FIXTURE GATE FAILED" in result.stderr
    assert "no mandatory runtime cases are registered" in result.stderr
    assert log.read_text(encoding="utf-8") == ""


def test_u6_gate_rejects_zero_collection_missing_id_skip_and_failure(tmp_path):
    cases = [
        ("zero", "", ""),
        ("missing", "def test_case():\n    assert True\n", "test_missing.py::other"),
        (
            "skip",
            "import pytest\n\n@pytest.mark.skip(reason='x')\ndef test_case():\n    assert True\n",
            "",
        ),
        ("failure", "def test_case():\n    assert False\n", ""),
        (
            "empty-param",
            "import pytest\n\n@pytest.mark.parametrize('value', [])\ndef test_case(value):\n    assert value\n",
            "",
        ),
    ]
    for name, source, required in cases:
        result = _run_gate(tmp_path, name, source, required)
        assert result.returncode != 0, name


# ---------------------------------------------------------------------------
# Boundary and status tests
# ---------------------------------------------------------------------------



# ---------------------------------------------------------------------------
# Correction Cycle 4: bounded decoder depth failure at provider boundaries
# ---------------------------------------------------------------------------


def _json_list_sentinel_bytes() -> bytes:
    payload = b'["decoder-sentinel-000000"]'
    assert json.loads(payload) == ["decoder-sentinel-000000"]
    return payload


def _bounded_nested_json_array_bytes() -> bytes:
    depth = 120000
    payload = b"[" * depth + b"0" + b"]" * depth
    assert len(payload) == 240001
    return payload


class _OverrideOutputRunner:
    """Return a synthetic successful stdout for selected commands."""

    def __init__(self, delegate: FakePodman, selector):
        self.delegate = delegate
        self.selector = selector
        self.overridden: list[tuple[tuple[str, ...], int]] = []

    def run(self, argv, *, deadline: float) -> fixture_podman.PodmanResult:
        command = tuple(argv)
        result = self.delegate.run(command, deadline=deadline)
        if result.returncode == 0:
            payload = self.selector(command, result, self)
            if payload is not None:
                self.overridden.append((command, len(self.delegate.calls) - 1))
                return fixture_podman.PodmanResult(result.returncode, payload)
        return result


def _manager_with_runner(tmp_path, runner):
    spec = spec_for()
    provider = PodmanComposeFixtureProvider(runner=runner)
    state = tmp_path / "state"
    manager = FixtureManager(state_dir=state, registry=registry(provider))
    return spec, provider, manager, state


def _prepare_v2(manager, repo, spec):
    from codegrinder.fixture_compose import (
        RestrictedComposeCompiler,
        TrustedBindingAllocator,
    )

    return manager.prepare_v2(
        operation_id=OPERATION,
        pr_id=PR_ID,
        stage=STAGE,
        fixture_ids=[spec.fixture_id],
        specs={spec.fixture_id: spec},
        selection=repo.selection(),
        attestor=RestrictedComposeCompiler(),
        allocator=TrustedBindingAllocator(lambda variables: default_ports(variables)),
    )


def test_f2_json_list_valid_control_and_deep_decoder_mapping(monkeypatch):
    assert fixture_podman._json_list(
        b'[{"Id":"ok"}]', "inspect"
    ) == [{"Id": "ok"}]
    sentinel = _json_list_sentinel_bytes()
    sentinel_text = sentinel.decode("utf-8")
    with exact_json_decoder_failure(monkeypatch, sentinel_text) as hits:
        with pytest.raises(fixture_podman._VerificationError) as exc:
            fixture_podman._json_list(sentinel, "inspect")
        assert hits == [sentinel_text]
        assert "not valid JSON" in str(exc.value)
        assert "000000" not in str(exc.value)
        assert sentinel_text not in str(exc.value)
    assert fixture_podman._json_list(sentinel, "inspect") == [
        "decoder-sentinel-000000"
    ]


def test_f2_deep_image_inspect_fails_before_create(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    fake = FakePodman()
    sentinel = _json_list_sentinel_bytes()
    sentinel_text = sentinel.decode("utf-8")
    runner = _OverrideOutputRunner(
        fake,
        lambda command, _result, _runner: (
            sentinel if command[:2] == ("image", "inspect") else None
        ),
    )
    spec, _provider, manager, state = _manager_with_runner(tmp_path, runner)
    with exact_json_decoder_failure(monkeypatch, sentinel_text) as hits:
        with engine.single_runner(state):
            with pytest.raises(FixturePreparationError) as caught:
                _prepare_v2(manager, repo, spec)
    assert hits and all(value == sentinel_text for value in hits)
    assert caught.value.code == "FIXTURE_PROVISION_FAILED"
    assert runner.overridden
    assert fake.mutations() == []
    assert fake.commands("create") == []
    assert fake.commands("start") == []


def test_f2_deep_post_start_inspect_maps_to_provision_failure(
    tmp_path, monkeypatch
):
    spec, context, _authority, _credentials = _helper_authority(tmp_path)
    fake = FakePodman()
    sentinel = _json_list_sentinel_bytes()
    sentinel_text = sentinel.decode("utf-8")
    state = {"started": False}

    def selector(command, result, _runner):
        if command[:1] == ("start",) and result.returncode == 0:
            state["started"] = True
            return None
        if (
            state["started"]
            and command[:2] == ("container", "inspect")
            and result.returncode == 0
        ):
            return sentinel
        return None

    runner = _OverrideOutputRunner(fake, selector)
    provider = PodmanComposeFixtureProvider(runner=runner)
    receipt_path = context.private_directory / "fixture-receipt.json"
    with exact_json_decoder_failure(monkeypatch, sentinel_text) as hits:
        with pytest.raises(FixtureLifecycleError) as caught:
            provider.provision(spec, context)
    assert hits and all(value == sentinel_text for value in hits)
    assert caught.value.code == "FIXTURE_PROVISION_FAILED"
    assert runner.overridden
    assert all(
        command[:2] == ("container", "inspect")
        for command, _index in runner.overridden
    )
    failed_index = runner.overridden[0][1]
    assert fake.calls[failed_index + 1:] == []
    assert fake.commands("stop") == []
    assert not any(
        command[:2] in (("container", "rm"), ("network", "rm"), ("volume", "rm"))
        for command in fake.calls
    )
    assert receipt_path.is_file()
    receipt = json.loads(receipt_path.read_text())
    assert receipt["version"] == 2
    assert {entry["kind"] for entry in receipt["resources"]} == {
        "volume",
        "network",
        "container",
    }
    assert receipt["pending"] is None


def test_f2_deep_post_start_inspect_manager_retains_uncertain_receipt(
    tmp_path, monkeypatch
):
    repo = make_repo(tmp_path)
    fake = FakePodman()
    sentinel = _json_list_sentinel_bytes()
    sentinel_text = sentinel.decode("utf-8")
    state = {"started": False}

    def selector(command, result, _runner):
        if command[:1] == ("start",) and result.returncode == 0:
            state["started"] = True
            return None
        if (
            state["started"]
            and command[:2] == ("container", "inspect")
            and result.returncode == 0
        ):
            return sentinel
        return None

    runner = _OverrideOutputRunner(fake, selector)
    spec, _provider, manager, state_dir = _manager_with_runner(tmp_path, runner)
    with exact_json_decoder_failure(monkeypatch, sentinel_text) as hits:
        with engine.single_runner(state_dir):
            with pytest.raises(FixturePreparationError) as caught:
                _prepare_v2(manager, repo, spec)
    assert hits and all(value == sentinel_text for value in hits)
    assert caught.value.code == "FIXTURE_PROVISION_FAILED"
    assert caught.value.cleanup_phase == FixturePhase.UNCERTAIN.value
    assert fake.commands("stop") == []
    assert not any(
        command[:2] in (("container", "rm"), ("network", "rm"), ("volume", "rm"))
        for command in fake.calls
    )
    store = FixtureStore(state_dir)
    operation = store.read_operation(OPERATION)
    assert operation is not None
    record = store.read_instance(operation["instance_ids"][0])
    assert record is not None
    assert record["phase"] != FixturePhase.CLEANED.value
    receipt_path = (
        Path(record["context"]["private_directory"]) / "fixture-receipt.json"
    )
    assert receipt_path.is_file()
    assert json.loads(receipt_path.read_text())["version"] == 2


def test_f2_deep_live_inspection_returns_unknown_without_effects(
    tmp_path, monkeypatch
):
    repo = make_repo(tmp_path)
    fake = FakePodman()
    state = tmp_path / "state"
    sentinel = _json_list_sentinel_bytes()
    sentinel_text = sentinel.decode("utf-8")
    with engine.single_runner(state):
        prepared = prepare_one(tmp_path, repo, fake)
        context = prepared.manager._context(prepared.record, 60)
        runner = _OverrideOutputRunner(
            fake,
            lambda command, _result, _runner: (
                sentinel if command[:2] == ("container", "inspect") else None
            ),
        )
        provider = PodmanComposeFixtureProvider(runner=runner)
        start = len(fake.calls)
        with exact_json_decoder_failure(monkeypatch, sentinel_text) as hits:
            assert provider.inspect(prepared.spec, context) is FixtureStatus.UNKNOWN
        assert hits and all(value == sentinel_text for value in hits)
        assert runner.overridden
        _assert_no_destructive_effect(fake, start)


def test_f2_deep_readiness_inspection_maps_to_readiness_failure(
    tmp_path, monkeypatch
):
    repo = make_repo(tmp_path)
    fake = FakePodman()
    state = tmp_path / "state"
    sentinel = _json_list_sentinel_bytes()
    sentinel_text = sentinel.decode("utf-8")
    with engine.single_runner(state):
        prepared = prepare_one(tmp_path, repo, fake)
        context = prepared.manager._context(prepared.record, 60)
        handle = fixture_lifecycle._restore_handle(prepared.record["handle"])
        runner = _OverrideOutputRunner(
            fake,
            lambda command, _result, _runner: (
                sentinel if command[:2] == ("container", "inspect") else None
            ),
        )
        provider = PodmanComposeFixtureProvider(runner=runner)
        start = len(fake.calls)
        with exact_json_decoder_failure(monkeypatch, sentinel_text) as hits:
            with pytest.raises(FixtureLifecycleError) as caught:
                provider.await_ready(handle, context)
        assert hits and all(value == sentinel_text for value in hits)
        assert caught.value.code == "FIXTURE_READINESS_FAILED"
        assert runner.overridden
        _assert_no_destructive_effect(fake, start)


@pytest.mark.parametrize("kind", ["network", "volume"])
def test_f2_deep_consumer_query_refuses_cleanup_without_stop_or_remove(
    tmp_path, monkeypatch, kind
):
    repo = make_repo(tmp_path)
    fake = FakePodman()
    state = tmp_path / "state"
    sentinel = _json_list_sentinel_bytes()
    sentinel_text = sentinel.decode("utf-8")
    with engine.single_runner(state):
        prepared = prepare_one(tmp_path, repo, fake)
        context = prepared.manager._context(prepared.record, 60)
        container, network, volume = _owned_names(prepared.record)
        needle = f"network={network}" if kind == "network" else f"volume={volume}"
        runner = _OverrideOutputRunner(
            fake,
            lambda command, _result, _runner: (
                sentinel
                if command[:1] == ("ps",) and needle in command
                else None
            ),
        )
        provider = PodmanComposeFixtureProvider(runner=runner)
        start = len(fake.calls)
        with exact_json_decoder_failure(monkeypatch, sentinel_text) as hits:
            with pytest.raises(FixtureLifecycleError) as caught:
                provider.destroy(prepared.spec, context)
        assert hits and all(value == sentinel_text for value in hits)
        assert caught.value.code == "FIXTURE_CLEANUP_UNCERTAIN"
        assert runner.overridden
        _assert_no_destructive_effect(fake, start)
        assert fake.commands("stop") == []
        assert container in fake.containers
        assert network in fake.networks
        assert volume in fake.volumes


def test_f2_bounded_nested_list_caller_refuses_without_effects(tmp_path):
    repo = make_repo(tmp_path)
    fake = FakePodman()
    nested = _bounded_nested_json_array_bytes()
    runner = _OverrideOutputRunner(
        fake,
        lambda command, _result, _runner: (
            nested if command[:2] == ("image", "inspect") else None
        ),
    )
    spec, _provider, manager, state = _manager_with_runner(tmp_path, runner)
    with engine.single_runner(state):
        with pytest.raises(FixturePreparationError) as caught:
            _prepare_v2(manager, repo, spec)
    assert caught.value.code == "FIXTURE_PROVISION_FAILED"
    assert runner.overridden
    assert fake.mutations() == []
    assert fake.commands("create") == []
    assert fake.commands("start") == []


def test_a1_deep_receipt_decoder_failure_refuses_inspection_and_cleanup(
    tmp_path, monkeypatch
):
    repo = make_repo(tmp_path)
    fake = FakePodman()
    state = tmp_path / "state"
    with engine.single_runner(state):
        prepared = prepare_one(tmp_path, repo, fake)
        context = prepared.manager._context(prepared.record, 60)
        receipt_path = prepared.scratch / "fixture-receipt.json"
        receipt_bytes = receipt_path.read_bytes()
        assert prepared.provider.inspect(prepared.spec, context) is FixtureStatus.READY
        original_loads = json.loads
        calls: list[str] = []
        receipt_text = receipt_bytes.decode("utf-8")

        def receipt_recursion(value):
            if value == receipt_text:
                calls.append(value)
                raise RecursionError("synthetic receipt depth")
            return original_loads(value)

        monkeypatch.setattr(fixture_podman.json, "loads", receipt_recursion)
        authority = fixture_podman._attested_authority(prepared.spec, context)
        with pytest.raises(fixture_podman._EvidenceError) as direct:
            fixture_podman._read_receipt(context, authority)
        assert "synthetic" not in str(direct.value)
        start = len(fake.calls)
        assert prepared.provider.inspect(prepared.spec, context) is FixtureStatus.UNKNOWN
        with pytest.raises(FixtureLifecycleError) as cleanup:
            prepared.provider.destroy(prepared.spec, context)
        assert cleanup.value.code == "FIXTURE_CLEANUP_UNCERTAIN"
        _assert_no_destructive_effect(fake, start)
        assert receipt_path.read_bytes() == receipt_bytes
        assert calls

def test_inspect_statuses_are_derived_only_from_proven_evidence(tmp_path):
    repo = make_repo(tmp_path)
    fake = FakePodman()
    state = tmp_path / "state"
    with engine.single_runner(state):
        prepared = prepare_one(tmp_path, repo, fake)
        try:
            record = prepared.record
            context = prepared.manager._context(record, 60)
            container, network, volume = _owned_names(record)
            assert prepared.provider.inspect(prepared.spec, context) is FixtureStatus.READY

            fake.containers[container].record["State"] = {
                "Status": "exited", "Running": False, "Paused": False,
                "Restarting": False, "Health": {"Status": "unhealthy"},
            }
            assert prepared.provider.inspect(prepared.spec, context) is FixtureStatus.FAILED

            del fake.containers[container]
            assert prepared.provider.inspect(prepared.spec, context) is FixtureStatus.PROVISIONING

            (prepared.scratch / "fixture-receipt.json").unlink()
            assert prepared.provider.inspect(prepared.spec, context) is FixtureStatus.UNKNOWN

            del fake.networks[network]
            del fake.volumes[volume]
            assert prepared.provider.inspect(prepared.spec, context) is FixtureStatus.ABSENT
        finally:
            fake.containers.clear()
            fake.networks.clear()
            fake.volumes.clear()


def test_inspect_returns_unknown_for_malformed_or_foreign_evidence(tmp_path):
    repo = make_repo(tmp_path)
    for index, mode in enumerate(("malformed", "foreign")):
        case = tmp_path / mode
        case.mkdir()
        fake = FakePodman()
        state = case / "state"
        with engine.single_runner(state):
            prepared = prepare_one(case, repo, fake, operation_id=f"OP-{index}")
            record = prepared.record
            context = prepared.manager._context(record, 60)
            _container, network, _volume = _owned_names(record)
            if mode == "malformed":
                fake.fail("container", "inspect")
            else:
                fake.add_foreign_container("cg-foreign", network=network)
            assert prepared.provider.inspect(prepared.spec, context) is FixtureStatus.UNKNOWN
            with pytest.raises(FixtureCleanupError):
                prepared.session.abort()
            fake.clear_failure("container", "inspect")
            fake.containers.clear()
            fake.networks.clear()
            fake.volumes.clear()


def test_inspect_tamper_assertion_rejects_early_refusal_and_accepts_target(
    tmp_path,
):
    repo = make_repo(tmp_path)
    fake = FakePodman()
    state = tmp_path / "state"
    altered_digest = "sha256:" + "0" * 64
    with engine.single_runner(state):
        prepared = prepare_one(
            tmp_path, repo, fake, operation_id="OP-INSPECT-TAMPER",
            state_dir=state,
        )
        context = prepared.manager._context(prepared.record, 60)
        container, _network, _volume = _owned_names(prepared.record)
        owned_id = fake.containers[container].record["Id"]
        command = ("container", "inspect", "--format", "json", container)
        tamper, hits = make_inspect_tamper(
            kind="container",
            expected_name=container,
            expected_id=owned_id,
            mutate=lambda entries: entries[0].__setitem__(
                "ImageDigest", altered_digest
            ),
            field=("ImageDigest",),
            expected_original=fake.digest,
            expected_altered=altered_digest,
        )

        # An earlier runtime refusal must not qualify as the inspection oracle.
        fault = FaultRunner(fake, ("--version",))
        refused = LoggingRunner(fault)
        provider = PodmanComposeFixtureProvider(runner=refused)
        assert provider.inspect(prepared.spec, context) is FixtureStatus.UNKNOWN
        assert fault.failures == 1
        assert hits == []
        assert not any(entry == command for entry in refused.commands)
        assert_no_provider_destructive(refused)
        with pytest.raises(AssertionError, match="exact target inspect command"):
            assert_exact_inspect_tamper(
                hits,
                refused.commands,
                command=command,
                original_id=owned_id,
                field=("ImageDigest",),
                expected_original=fake.digest,
                expected_altered=altered_digest,
            )

        # The same assertion accepts one exact successful targeted mutation.
        accepted = LoggingRunner(TamperRunner(fake, tamper))
        provider = PodmanComposeFixtureProvider(runner=accepted)
        assert provider.inspect(prepared.spec, context) is FixtureStatus.UNKNOWN
        assert len(hits) == 1
        assert hits[0].original_id == owned_id
        assert_exact_inspect_tamper(
            hits,
            accepted.commands,
            command=command,
            original_id=owned_id,
            field=("ImageDigest",),
            expected_original=fake.digest,
            expected_altered=altered_digest,
        )
        assert_no_provider_destructive(accepted)
        assert fake.containers[container].record["ImageDigest"] == fake.digest


def _assert_no_destructive_effect(
    fake: FakePodman, start: int, *, allow_stop: bool = False
) -> None:
    later = fake.calls[start:]
    if not allow_stop:
        assert not any(command[:1] == ("stop",) for command in later), later
    assert not any(
        command[:2] in (("container", "rm"), ("network", "rm"), ("volume", "rm"))
        for command in later
    ), later


def _assert_retained_cleanup_failure(
    prepared: Prepared, fake: FakePodman, start: int, *, allow_stop: bool = False
) -> None:
    with pytest.raises(FixtureCleanupError):
        prepared.session.abort()
    _assert_no_destructive_effect(fake, start, allow_stop=allow_stop)
    record = FixtureStore(prepared.state).read_instance(prepared.instance_id)
    assert record is not None
    assert record["phase"] in {
        FixturePhase.CLEANUP_PENDING.value, FixturePhase.UNCERTAIN.value,
    }
    assert record["phase"] != FixturePhase.CLEANED.value
    assert record["error"]["code"] in {
        "FIXTURE_CLEANUP_FAILED", "FIXTURE_CLEANUP_UNCERTAIN",
        "FIXTURE_CLEANUP_INCOMPLETE",
    }
    operation = FixtureStore(prepared.state).read_operation(prepared.operation_id)
    assert operation is not None
    assert prepared.instance_id in operation["cleanup"]["retained_instance_ids"]


def _tamper_owned_receipt(path: Path, mode: str) -> None:
    if mode == "malformed":
        path.write_text("{}\n")
        return
    payload = json.loads(path.read_text())
    if mode == "identity":
        payload["instance_id"] = "f" * 32
    elif mode == "declaration":
        payload["readiness"]["health_path"] = "/tampered"
    elif mode == "metadata":
        os.chmod(path, 0o644)
        return
    else:
        raise AssertionError(mode)
    path.write_text(json.dumps(payload))
    os.chmod(path, 0o600)


def test_f1_valid_or_missing_receipt_with_all_resources_absent_is_absent(tmp_path):
    repo = make_repo(tmp_path)
    fake = FakePodman()
    state = tmp_path / "state"
    with engine.single_runner(state):
        prepared = prepare_one(tmp_path, repo, fake, state_dir=state)
        fake.containers.clear()
        fake.networks.clear()
        fake.volumes.clear()
        context = prepared.manager._context(prepared.record, 60)
        assert prepared.provider.inspect(prepared.spec, context) is FixtureStatus.ABSENT
        assert fake.commands("stop") == []
        assert fake.commands("container", "rm") == []
        (prepared.scratch / "fixture-receipt.json").unlink()
        assert prepared.provider.inspect(prepared.spec, context) is FixtureStatus.ABSENT
        prepared.session.abort()
    record = FixtureStore(state).read_instance(prepared.instance_id)
    assert record is not None
    assert record["phase"] == FixturePhase.CLEANED.value
    assert not prepared.scratch.exists()


def test_f1_invalid_receipt_with_all_resources_absent_is_unknown_and_retained(tmp_path):
    repo = make_repo(tmp_path)
    for index, mode in enumerate(("malformed", "metadata", "identity", "declaration")):
        case = tmp_path / mode
        case.mkdir()
        fake = FakePodman()
        state = case / "state"
        with engine.single_runner(state):
            prepared = prepare_one(
                case, repo, fake, operation_id=f"OP-F1-ABSENT-{index}", state_dir=state
            )
            fake.containers.clear()
            fake.networks.clear()
            fake.volumes.clear()
            _tamper_owned_receipt(prepared.scratch / "fixture-receipt.json", mode)
            context = prepared.manager._context(prepared.record, 60)
            assert prepared.provider.inspect(
                prepared.spec, context
            ) is FixtureStatus.UNKNOWN, mode
            start = len(fake.calls)
            with pytest.raises(FixtureCleanupError):
                prepared.session.abort()
            _assert_no_destructive_effect(fake, start)
            assert prepared.scratch.exists(), mode
            record = FixtureStore(state).read_instance(prepared.instance_id)
            assert record is not None
            assert record["phase"] != FixturePhase.CLEANED.value, mode
            assert record["cleanup"] is None, mode
            assert record["error"]["code"] == "FIXTURE_CLEANUP_UNCERTAIN", mode
            operation = FixtureStore(state).read_operation(prepared.operation_id)
            assert operation is not None
            assert prepared.instance_id in operation["cleanup"]["retained_instance_ids"], mode
            assert operation["phase"] != FixturePhase.CLEANED.value, mode


def test_f1_completed_provider_outcome_retry_cannot_finalize_invalid_receipt(tmp_path):
    repo = make_repo(tmp_path)
    fake = FakePodman()
    state = tmp_path / "state"
    with engine.single_runner(state):
        prepared = prepare_one(tmp_path, repo, fake, state_dir=state)
        fake.containers.clear()
        fake.networks.clear()
        fake.volumes.clear()
        store = FixtureStore(state)
        record = store.read_instance(prepared.instance_id)
        assert record is not None
        record["phase"] = FixturePhase.CLEANUP_PENDING.value
        record["cleanup"] = {"kind": "OWNED", "destroyed": False, "disposition": "ABSENT"}
        store.write_instance(record)
        operation = store.read_operation(prepared.operation_id)
        assert operation is not None
        operation["phase"] = FixturePhase.CLEANUP_PENDING.value
        store.write_operation(operation)
        _tamper_owned_receipt(prepared.scratch / "fixture-receipt.json", "declaration")
    with engine.single_runner(state):
        start = len(fake.calls)
        results = FixtureRecovery(
            store=FixtureStore(state), registry=registry(prepared.provider)
        ).reconcile(operation_id=prepared.operation_id)
    assert len(results) == 1
    assert not results[0].cleaned
    assert results[0].code == "FIXTURE_CLEANUP_UNCERTAIN"
    _assert_no_destructive_effect(fake, start)
    record = FixtureStore(state).read_instance(prepared.instance_id)
    assert record is not None
    assert record["phase"] != FixturePhase.CLEANED.value
    assert record["cleanup"] == {
        "kind": "OWNED", "destroyed": False, "disposition": "ABSENT"
    }
    assert record["error"]["code"] == "FIXTURE_CLEANUP_UNCERTAIN"
    assert prepared.instance_id in results[0].retained_instance_ids
    assert prepared.scratch.exists()


def test_f1_residual_scratch_recovery_retains_invalid_receipt(tmp_path):
    repo = make_repo(tmp_path)
    fake = FakePodman()
    state = tmp_path / "state"
    with engine.single_runner(state):
        prepared = prepare_one(tmp_path, repo, fake, state_dir=state)
        fake.containers.clear()
        fake.networks.clear()
        fake.volumes.clear()
        store = FixtureStore(state)
        record = store.read_instance(prepared.instance_id)
        assert record is not None
        record["phase"] = FixturePhase.CLEANED.value
        record["cleanup"] = {
            "kind": "OWNED", "destroyed": True, "disposition": "DESTROYED"
        }
        store.write_instance(record)
        operation = store.read_operation(prepared.operation_id)
        assert operation is not None
        operation["phase"] = FixturePhase.CLEANED.value
        operation["workload"] = {"launched": False, "process": None}
        store.write_operation(operation)
        _tamper_owned_receipt(prepared.scratch / "fixture-receipt.json", "identity")
    with engine.single_runner(state):
        start = len(fake.calls)
        results = FixtureRecovery(
            store=FixtureStore(state), registry=registry(prepared.provider)
        ).reconcile(operation_id=prepared.operation_id)
    assert len(results) == 1
    assert not results[0].cleaned
    assert results[0].code == "FIXTURE_CLEANUP_UNCERTAIN"
    _assert_no_destructive_effect(fake, start)
    record = FixtureStore(state).read_instance(prepared.instance_id)
    assert record is not None
    assert record["phase"] == FixturePhase.CLEANUP_PENDING.value
    assert record["cleanup"] == {
        "kind": "OWNED", "destroyed": True, "disposition": "DESTROYED"
    }
    assert record["error"]["code"] == "FIXTURE_CLEANUP_UNCERTAIN"
    assert prepared.instance_id in results[0].retained_instance_ids
    assert prepared.scratch.exists()
    operation = FixtureStore(state).read_operation(prepared.operation_id)
    assert operation is not None
    assert operation["phase"] != FixturePhase.CLEANED.value


class _QueryRecordingRunner:
    """Record the exact provider ``ps`` query responses around the fake boundary."""

    def __init__(self, delegate: FakePodman):
        self._delegate = delegate
        self.ps_queries: list[tuple[tuple[str, ...], list[str]]] = []

    def run(self, argv, *, deadline: float) -> fixture_podman.PodmanResult:
        command = tuple(argv)
        result = self._delegate.run(command, deadline=deadline)
        if command[:1] == ("ps",) and result.returncode == 0:
            self.ps_queries.append(
                (command, [entry["Id"] for entry in json.loads(result.stdout)])
            )
        return result


def test_f1_direct_destroy_proves_foreign_volume_consumer_before_stop(tmp_path):
    repo = make_repo(tmp_path)
    fake = FakePodman()
    state = tmp_path / "state"
    with engine.single_runner(state):
        prepared = prepare_one(
            tmp_path, repo, fake, operation_id="OP-F1-CONSUMER", state_dir=state
        )
        context = prepared.manager._context(prepared.record, 60)
        container, network, volume = _owned_names(prepared.record)
        owned_id = fake.containers[container].record["Id"]
        network_id = fake.networks[network]["id"]
        _, unrelated_network, _ = fake.add_unrelated_resources("foreign")
        foreign_id = fake.add_foreign_container(
            "cg-foreign", network=unrelated_network, volume=volume
        )
        unrelated_volume = "cg-unrelated-foreign"
        unrelated_container_id = fake.containers[unrelated_volume].record["Id"]
        assert foreign_id != owned_id
        receipt_path = prepared.scratch / "fixture-receipt.json"
        receipt_before = receipt_path.read_bytes()
        recorder = _QueryRecordingRunner(fake)
        provider = PodmanComposeFixtureProvider(runner=recorder)
        start = len(fake.calls)
        with pytest.raises(FixtureLifecycleError) as exc:
            provider.destroy(prepared.spec, context)
        assert exc.value.code == "FIXTURE_CLEANUP_UNCERTAIN"
        later = fake.calls[start:]
        assert not any(
            command[:1] in (("stop",), ("start",), ("create",))
            or command[:2] in (
                ("container", "rm"), ("network", "rm"), ("volume", "rm"),
                ("network", "create"), ("volume", "create"),
            )
            for command in later
        ), later
        network_query = (
            "ps", "-a", "--filter", f"network={network}", "--format", "json"
        )
        volume_query = (
            "ps", "-a", "--filter", f"volume={volume}", "--format", "json"
        )
        assert [query for query, _ids in recorder.ps_queries] == [
            network_query, volume_query,
        ]
        assert recorder.ps_queries[0][1] == [owned_id]
        assert recorder.ps_queries[1][1] == [owned_id, foreign_id]
        assert fake.containers[container].record["Id"] == owned_id
        assert fake.containers["cg-foreign"].record["Id"] == foreign_id
        assert fake.networks[network]["id"] == network_id
        assert volume in fake.volumes
        assert unrelated_network in fake.networks
        assert unrelated_volume in fake.volumes
        assert (
            fake.containers[unrelated_volume].record["Id"] == unrelated_container_id
        )
        assert receipt_path.read_bytes() == receipt_before
        assert prepared.scratch.exists()
        fake.containers.clear()
        fake.networks.clear()
        fake.volumes.clear()


def test_f1_direct_destroy_without_foreign_consumers_removes_only_owned(tmp_path):
    repo = make_repo(tmp_path)
    case = tmp_path / "clean"
    case.mkdir()
    fake = FakePodman()
    state = case / "state"
    with engine.single_runner(state):
        prepared = prepare_one(
            case, repo, fake, operation_id="OP-F1-DIRECT-CLEAN", state_dir=state
        )
        context = prepared.manager._context(prepared.record, 60)
        container, network, volume = _owned_names(prepared.record)
        owned_id = fake.containers[container].record["Id"]
        network_id = fake.networks[network]["id"]
        recorder = _QueryRecordingRunner(fake)
        provider = PodmanComposeFixtureProvider(runner=recorder)
        start = len(fake.calls)
        provider.destroy(prepared.spec, context)
        assert fake.containers == {}
        assert fake.networks == {}
        assert fake.volumes == {}
        destructive = [
            command for command in fake.calls[start:]
            if command[:1] in (("stop",), ("start",))
            or command[:2] in (
                ("container", "rm"), ("network", "rm"), ("volume", "rm"),
            )
        ]
        assert destructive == [
            ("stop", "--time", "30", owned_id),
            ("container", "rm", owned_id),
            ("network", "rm", network_id),
            ("volume", "rm", volume),
        ]
        assert recorder.ps_queries
        assert all(
            set(ids) <= {owned_id} for _query, ids in recorder.ps_queries
        ), recorder.ps_queries


def test_f1_present_container_requires_complete_proven_topology_before_destroy(tmp_path):
    repo = make_repo(tmp_path)
    for index, mode in enumerate(
        ("missing-network", "missing-volume", "network-id", "volume-labels")
    ):
        case = tmp_path / mode
        case.mkdir()
        fake = FakePodman()
        state = case / "state"
        with engine.single_runner(state):
            prepared = prepare_one(case, repo, fake, operation_id=f"OP-F1-{index}", state_dir=state)
            record = prepared.record
            context = prepared.manager._context(record, 60)
            container, network, volume = _owned_names(record)
            if mode == "missing-network":
                del fake.networks[network]
            elif mode == "missing-volume":
                del fake.volumes[volume]
            elif mode == "network-id":
                fake.networks[network]["id"] = "f" * 64
            else:
                fake.volumes[volume]["Labels"] = {"foreign": "true"}
            start = len(fake.calls)
            with pytest.raises(FixtureLifecycleError) as exc:
                prepared.provider.destroy(prepared.spec, context)
            assert exc.value.code == "FIXTURE_CLEANUP_UNCERTAIN", mode
            _assert_no_destructive_effect(fake, start)
            assert container in fake.containers, mode
            _assert_retained_cleanup_failure(prepared, fake, start)
            fake.containers.clear()
            fake.networks.clear()
            fake.volumes.clear()


def test_f1_destroy_disappearance_between_presence_and_proof_refuses(tmp_path):
    repo = make_repo(tmp_path)
    for index, kind in enumerate(("network", "volume")):
        case = tmp_path / kind
        case.mkdir()
        fake = FakePodman()
        state = case / "state"
        with engine.single_runner(state):
            prepared = prepare_one(case, repo, fake, operation_id=f"OP-F1-GAP-{index}", state_dir=state)
            context = prepared.manager._context(prepared.record, 60)
            container, network, volume = _owned_names(prepared.record)

            def remove_dependency() -> None:
                if kind == "network":
                    fake.networks.pop(network, None)
                else:
                    fake.volumes.pop(volume, None)

            fake.before_call("container", "inspect", callback=remove_dependency)
            start = len(fake.calls)
            with pytest.raises(FixtureLifecycleError) as exc:
                prepared.provider.destroy(prepared.spec, context)
            assert exc.value.code == "FIXTURE_CLEANUP_UNCERTAIN"
            _assert_no_destructive_effect(fake, start)
            assert container in fake.containers
            _assert_retained_cleanup_failure(prepared, fake, start)
            fake.containers.clear()
            fake.networks.clear()
            fake.volumes.clear()


def test_f1_post_stop_mutation_blocks_container_and_dependency_removal(tmp_path):
    repo = make_repo(tmp_path)
    for index, mode in enumerate((
        "network-id", "volume-labels", "volume-options", "ipc-shareable",
    )):
        case = tmp_path / mode
        case.mkdir()
        fake = FakePodman()
        state = case / "state"
        with engine.single_runner(state):
            prepared = prepare_one(case, repo, fake, operation_id=f"OP-F1-STOP-{index}", state_dir=state)
            context = prepared.manager._context(prepared.record, 60)
            container, network, volume = _owned_names(prepared.record)
            if mode == "network-id":
                def mutate(record: dict) -> None:
                    if fake.commands("stop"):
                        record["id"] = "f" * 64
                fake.mutate_inspect("network", mutate)
            elif mode == "volume-labels":
                def mutate(record: dict) -> None:
                    if fake.commands("stop"):
                        record["Labels"] = {"foreign": "true"}
                fake.mutate_inspect("volume", mutate)
            elif mode == "volume-options":
                def mutate(record: dict) -> None:
                    if fake.commands("stop"):
                        record["Options"] = {"type": "nfs"}
                fake.mutate_inspect("volume", mutate)
            else:
                def mutate(record: dict) -> None:
                    if fake.commands("stop"):
                        record["HostConfig"]["IpcMode"] = "shareable"
                fake.mutate_inspect("container", mutate)
            start = len(fake.calls)
            with pytest.raises(FixtureLifecycleError) as exc:
                prepared.provider.destroy(prepared.spec, context)
            assert exc.value.code == "FIXTURE_CLEANUP_UNCERTAIN", mode
            assert len(fake.commands("stop")) == 1, mode
            assert fake.commands("container", "rm") == []
            assert fake.commands("network", "rm") == []
            assert fake.commands("volume", "rm") == []
            assert container in fake.containers
            _assert_retained_cleanup_failure(prepared, fake, start, allow_stop=True)
            fake.clear_mutations()
            fake.containers.clear()
            fake.networks.clear()
            fake.volumes.clear()


def test_f1_successful_stop_without_quiescence_blocks_removal(tmp_path):
    repo = make_repo(tmp_path)
    fake = FakePodman()
    state = tmp_path / "state"
    with engine.single_runner(state):
        prepared = prepare_one(tmp_path, repo, fake, state_dir=state)
        container, _network, _volume = _owned_names(prepared.record)

        def leave_running(record: dict) -> None:
            if fake.commands("stop"):
                record["State"] = {
                    "Status": "running", "Running": True, "Paused": False,
                    "Restarting": False, "Health": {"Status": "healthy"},
                }

        fake.mutate_inspect("container", leave_running)
        start = len(fake.calls)
        with pytest.raises(FixtureLifecycleError) as exc:
            prepared.provider.destroy(prepared.spec, prepared.manager._context(
                prepared.record, 60
            ))
        assert exc.value.code == "FIXTURE_CLEANUP_UNCERTAIN"
        assert len(fake.commands("stop")) == 1
        _assert_no_destructive_effect(fake, start, allow_stop=True)
        assert container in fake.containers
        _assert_retained_cleanup_failure(prepared, fake, start, allow_stop=True)
        fake.clear_mutations()
        fake.containers.clear()
        fake.networks.clear()
        fake.volumes.clear()


def test_f1_contradictory_post_stop_state_blocks_removal(tmp_path):
    repo = make_repo(tmp_path)
    states = {
        "paused": {
            "Status": "exited", "Running": False, "Paused": True,
            "Restarting": False, "Health": {"Status": "unhealthy"},
        },
        "restarting": {
            "Status": "exited", "Running": False, "Paused": False,
            "Restarting": True, "Health": {"Status": "unhealthy"},
        },
        "status-running": {
            "Status": "running", "Running": False, "Paused": False,
            "Restarting": False, "Health": {"Status": "unhealthy"},
        },
        "running-missing": {
            "Status": "exited", "Paused": False, "Restarting": False,
        },
        "running-scalar": {
            "Status": "exited", "Running": "false", "Paused": False,
            "Restarting": False,
        },
        "paused-scalar": {
            "Status": "exited", "Running": False, "Paused": "false",
            "Restarting": False,
        },
        "status-scalar": {
            "Status": 1, "Running": False, "Paused": False, "Restarting": False,
        },
        "state-empty": {},
    }
    for index, (label, state_value) in enumerate(states.items()):
        case = tmp_path / label
        case.mkdir()
        fake = FakePodman()
        state = case / "state"
        with engine.single_runner(state):
            prepared = prepare_one(
                case, repo, fake, operation_id=f"OP-F1-BADSTOP-{index}",
                state_dir=state,
            )
            container, _network, _volume = _owned_names(prepared.record)

            def replace_state(record: dict) -> None:
                if fake.commands("stop"):
                    record["State"] = dict(state_value)

            fake.mutate_inspect("container", replace_state)
            start = len(fake.calls)
            with pytest.raises(FixtureLifecycleError) as exc:
                prepared.provider.destroy(prepared.spec, prepared.manager._context(
                    prepared.record, 60
                ))
            assert exc.value.code == "FIXTURE_CLEANUP_UNCERTAIN", label
            assert len(fake.commands("stop")) == 1, label
            _assert_no_destructive_effect(fake, start, allow_stop=True)
            assert container in fake.containers, label
            _assert_retained_cleanup_failure(prepared, fake, start, allow_stop=True)
            fake.clear_mutations()
            fake.containers.clear()
            fake.networks.clear()
            fake.volumes.clear()


def test_f1_initially_stopped_container_removes_without_stop(tmp_path):
    repo = make_repo(tmp_path)
    fake = FakePodman()
    state = tmp_path / "state"
    with engine.single_runner(state):
        prepared = prepare_one(tmp_path, repo, fake, state_dir=state)
        container, network, volume = _owned_names(prepared.record)
        fake.containers[container].record["State"] = {
            "Status": "exited", "Running": False, "Paused": False,
            "Restarting": False, "Health": {"Status": "unhealthy"},
        }
        start = len(fake.calls)
        prepared.session.abort()
        assert fake.commands("stop") == []
        removals = [
            command for command in fake.calls[start:]
            if command[:2] in (
                ("container", "rm"), ("network", "rm"), ("volume", "rm"),
            )
        ]
        assert [command[:2] for command in removals] == [
            ("container", "rm"), ("network", "rm"), ("volume", "rm"),
        ]
        assert container not in fake.containers
        assert network not in fake.networks
        assert volume not in fake.volumes
    record = FixtureStore(state).read_instance(prepared.instance_id)
    assert record is not None
    assert record["phase"] == FixturePhase.CLEANED.value
    assert not prepared.scratch.exists()


def test_f1_manager_status_then_disappearance_never_grants_cleanup_authority(tmp_path):
    repo = make_repo(tmp_path)
    fake = FakePodman()
    state = tmp_path / "state"
    with engine.single_runner(state):
        prepared = prepare_one(tmp_path, repo, fake, state_dir=state)
        _container, network, _volume = _owned_names(prepared.record)
        original_inspect = prepared.provider.inspect

        def inspect_then_lose_network(spec, context):
            status = original_inspect(spec, context)
            if status is FixtureStatus.READY:
                fake.networks.pop(network, None)
            return status

        prepared.provider.inspect = inspect_then_lose_network  # type: ignore[method-assign]
        start = len(fake.calls)
        with pytest.raises(FixtureCleanupError):
            prepared.session.abort()
        later = fake.calls[start:]
        assert fake.commands("stop") == []
        assert not any(
            command[:2] in (("container", "rm"), ("network", "rm"), ("volume", "rm"))
            for command in later
        )
        record = FixtureStore(state).read_instance(prepared.instance_id)
        assert record is not None
        assert record["phase"] in {
            FixturePhase.CLEANUP_PENDING.value, FixturePhase.UNCERTAIN.value,
        }
        assert record["phase"] != FixturePhase.CLEANED.value
        operation = FixtureStore(state).read_operation(prepared.operation_id)
        assert operation is not None
        assert prepared.instance_id in operation["cleanup"]["retained_instance_ids"]
        fake.containers.clear()
        fake.networks.clear()
        fake.volumes.clear()


def test_f1_no_container_partial_state_cleans_present_proven_dependencies(tmp_path):
    repo = make_repo(tmp_path)
    for index, missing in enumerate(("volume", "network")):
        case = tmp_path / missing
        case.mkdir()
        fake = FakePodman()
        state = case / "state"
        with engine.single_runner(state):
            prepared = prepare_one(case, repo, fake, operation_id=f"OP-F1-PARTIAL-{index}", state_dir=state)
            context = prepared.manager._context(prepared.record, 60)
            container, network, volume = _owned_names(prepared.record)
            del fake.containers[container]
            (prepared.scratch / "fixture-env").unlink()
            if missing == "volume":
                del fake.volumes[volume]
                expected = ("network", network)
            else:
                del fake.networks[network]
                expected = ("volume", volume)
            start = len(fake.calls)
            prepared.provider.destroy(prepared.spec, context)
            assert fake.commands("container", "rm") == []
            assert not any(
                command[:2] == (missing, "rm") for command in fake.calls[start:]
            )
            # The present dependency is removed by its own proven identity.
            assert any(
                command[:2] == (expected[0], "rm") for command in fake.calls[start:]
            )
            assert expected[1] not in (
                fake.networks if expected[0] == "network" else fake.volumes
            )
            assert prepared.provider.inspect(prepared.spec, context) is FixtureStatus.ABSENT
            _abort_if_ready(prepared)


def test_f1_saved_container_cleanup_without_credentials_requires_exact_topology(tmp_path):
    repo = make_repo(tmp_path)
    fake = FakePodman()
    state = tmp_path / "state"
    with engine.single_runner(state):
        prepared = prepare_one(tmp_path, repo, fake, state_dir=state)
        context = prepared.manager._context(prepared.record, 60)
        container, network, volume = _owned_names(prepared.record)
        saved_id = fake.containers[container].record["Id"]
        (prepared.scratch / "fixture-env").unlink()
        start = len(fake.calls)

        prepared.provider.destroy(prepared.spec, context)

        later = fake.calls[start:]
        assert ("container", "rm", saved_id) in later
        assert not any(command[:2] == ("container", "rm") and command[-1] != saved_id
                       for command in later)
        assert container not in fake.containers
        assert network not in fake.networks
        assert volume not in fake.volumes
        assert prepared.provider.inspect(prepared.spec, context) is FixtureStatus.ABSENT
        _abort_if_ready(prepared)


def test_f1_pending_live_container_without_credentials_refuses_before_stop(tmp_path):
    repo = make_repo(tmp_path)
    fake = FakePodman()
    state = tmp_path / "state"
    with engine.single_runner(state):
        prepared = prepare_one(tmp_path, repo, fake, state_dir=state)
        context = prepared.manager._context(prepared.record, 60)
        container, network, volume = _owned_names(prepared.record)
        receipt_path = prepared.scratch / "fixture-receipt.json"
        receipt = json.loads(receipt_path.read_text())
        saved_container = next(resource for resource in receipt["resources"]
                               if resource["kind"] == "container")
        receipt["resources"] = [resource for resource in receipt["resources"]
                                if resource["kind"] != "container"]
        receipt["pending"] = {
            "kind": "container", "name": container,
            "token": saved_container["token"],
        }
        receipt_path.write_text(json.dumps(receipt))
        (prepared.scratch / "fixture-env").unlink()
        start = len(fake.calls)

        assert prepared.provider.inspect(prepared.spec, context) is FixtureStatus.UNKNOWN
        with pytest.raises(FixtureLifecycleError) as exc:
            prepared.provider.destroy(prepared.spec, context)
        assert exc.value.code == "FIXTURE_CLEANUP_UNCERTAIN"
        _assert_no_destructive_effect(fake, start)
        assert container in fake.containers
        assert network in fake.networks
        assert volume in fake.volumes
        assert receipt_path.is_file()


def test_f1_container_absent_unsupported_volume_retains_dependencies(tmp_path):
    repo = make_repo(tmp_path)
    fake = FakePodman()
    state = tmp_path / "state"
    with engine.single_runner(state):
        prepared = prepare_one(tmp_path, repo, fake, state_dir=state)
        context = prepared.manager._context(prepared.record, 60)
        container, network, volume = _owned_names(prepared.record)
        del fake.containers[container]
        (prepared.scratch / "fixture-env").unlink()
        fake.mutate_inspect(
            "volume", lambda record: record.__setitem__("Options", {"type": "nfs"})
        )
        start = len(fake.calls)
        with pytest.raises(FixtureLifecycleError) as exc:
            prepared.provider.destroy(prepared.spec, context)
        assert exc.value.code == "FIXTURE_CLEANUP_UNCERTAIN"
        _assert_no_destructive_effect(fake, start)
        assert network in fake.networks
        assert volume in fake.volumes
        assert prepared.provider.inspect(prepared.spec, context) is FixtureStatus.UNKNOWN
        _assert_retained_cleanup_failure(prepared, fake, start)
        assert network in fake.networks
        assert volume in fake.volumes
        fake.clear_mutations()
        fake.networks.clear()
        fake.volumes.clear()


def test_malformed_receipt_fails_closed_without_deletion(tmp_path):
    repo = make_repo(tmp_path)
    fake = FakePodman()
    state = tmp_path / "state"
    with engine.single_runner(state):
        prepared = prepare_one(tmp_path, repo, fake)
        record = prepared.record
        context = prepared.manager._context(record, 60)
        (prepared.scratch / "fixture-receipt.json").write_text("{}\n")
        assert prepared.provider.inspect(prepared.spec, context) is FixtureStatus.UNKNOWN
        with pytest.raises(FixtureLifecycleError):
            prepared.provider.destroy(prepared.spec, context)
        assert fake.commands("container", "rm") == []
        assert fake.commands("network", "rm") == []
        assert fake.commands("volume", "rm") == []
        fake.containers.clear()
        fake.networks.clear()
        fake.volumes.clear()


def test_runner_enforces_deadline_and_output_bounds():
    runner = fixture_podman.SubprocessPodmanRunner(executable="/bin/sh", max_output_bytes=1)
    with pytest.raises(fixture_podman._PodmanError):
        runner.run([], deadline=time.monotonic() + 5)
    with pytest.raises(fixture_podman._PodmanError):
        runner.run(["-c", "printf ok"], deadline=time.monotonic() + 5)
    with pytest.raises(fixture_podman._PodmanTimeout):
        runner.run(["-c", "sleep 5"], deadline=time.monotonic() + 0.1)
    with pytest.raises(fixture_podman._PodmanTimeout):
        runner.run(["-c", "true"], deadline=time.monotonic() - 1)
    success = fixture_podman.SubprocessPodmanRunner(executable="/bin/sh")
    assert success.run(["-c", "printf ok"], deadline=time.monotonic() + 5).stdout == b"ok"


def _read_recorded_pid(path: Path) -> int:
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        try:
            text = path.read_text().strip()
        except FileNotFoundError:
            text = ""
        if text:
            return int(text)
        time.sleep(0.01)
    raise AssertionError("child did not record its pid")


def _assert_process_reaped(pid: int, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not Path(f"/proc/{pid}").exists():
            return
        time.sleep(0.01)
    raise AssertionError(f"process {pid} was not reaped")


@pytest.mark.parametrize(
    "script,expected_stdout,expected_stderr",
    [
        ("exit 0", b"", b""),
        ("printf 1234", b"1234", b""),
        ("printf 1234 >&2", b"", b"1234"),
        ("printf ab; printf cd >&2; printf ef", b"abef", b"cd"),
    ],
)
def test_runner_returns_bounded_streams(
    script, expected_stdout, expected_stderr
):
    runner = fixture_podman.SubprocessPodmanRunner(
        executable="/bin/sh", max_output_bytes=4
    )
    result = runner.run(
        ["-c", script], deadline=time.monotonic() + 5
    )
    assert result.returncode == 0
    assert result.stdout == expected_stdout
    assert result.stderr == expected_stderr


def test_runner_preserves_nonzero_status_and_bounded_output():
    runner = fixture_podman.SubprocessPodmanRunner(
        executable="/bin/sh", max_output_bytes=10
    )
    result = runner.run(
        ["-c", "printf out; printf err >&2; exit 7"],
        deadline=time.monotonic() + 5,
    )
    assert result.returncode == 7
    assert result.stdout == b"out"
    assert result.stderr == b"err"


@pytest.mark.parametrize(
    "emit",
    ["printf secret-runner-sentinel-9c1", "printf secret-runner-sentinel-9c1 >&2"],
)
def test_runner_detects_overflow_before_delayed_exit_and_reaps(tmp_path, emit):
    pid_path = tmp_path / "child.pid"
    script = f'echo $$ > "$1"; {emit}; sleep 5'
    runner = fixture_podman.SubprocessPodmanRunner(
        executable="/bin/sh", max_output_bytes=1
    )
    started = time.monotonic()
    with pytest.raises(fixture_podman._PodmanOutputLimit) as caught:
        runner.run(
            ["-c", script, "sh", str(pid_path)],
            deadline=time.monotonic() + 3.0,
        )
    elapsed = time.monotonic() - started
    assert elapsed < 2.0
    assert str(caught.value) == "command output exceeded its bound"
    assert "secret-runner-sentinel-9c1" not in str(caught.value)
    assert "secret-runner-sentinel-9c1" not in repr(caught.value)
    _assert_process_reaped(_read_recorded_pid(pid_path))


def test_runner_timeout_without_overflow_reaps_and_is_distinct(tmp_path):
    pid_path = tmp_path / "child.pid"
    runner = fixture_podman.SubprocessPodmanRunner(
        executable="/bin/sh", max_output_bytes=16
    )
    started = time.monotonic()
    with pytest.raises(fixture_podman._PodmanTimeout) as caught:
        runner.run(
            ["-c", 'echo $$ > "$1"; sleep 5', "sh", str(pid_path)],
            deadline=time.monotonic() + 0.4,
        )
    elapsed = time.monotonic() - started
    assert elapsed < 3.0
    assert str(caught.value) == "command exceeded its deadline"
    _assert_process_reaped(_read_recorded_pid(pid_path))


def test_runner_real_elapsed_ceiling_with_frozen_injected_clock(tmp_path):
    pid_path = tmp_path / "child.pid"
    runner = fixture_podman.SubprocessPodmanRunner(
        executable="/bin/sh",
        clock=lambda: 0.0,
        max_output_bytes=16,
    )
    started = time.monotonic()
    with pytest.raises(fixture_podman._PodmanTimeout):
        runner.run(
            ["-c", 'echo $$ > "$1"; sleep 5', "sh", str(pid_path)],
            deadline=0.35,
        )
    elapsed = time.monotonic() - started
    assert elapsed < 3.0
    _assert_process_reaped(_read_recorded_pid(pid_path))


def test_runner_injected_deadline_is_enforced_during_drain(tmp_path):
    pid_path = tmp_path / "child.pid"
    readings = [10.0, 10.0]

    def advancing_clock():
        if readings:
            return readings.pop(0)
        return 20.0

    runner = fixture_podman.SubprocessPodmanRunner(
        executable="/bin/sh",
        clock=advancing_clock,
        max_output_bytes=16,
    )
    started = time.monotonic()
    with pytest.raises(fixture_podman._PodmanTimeout):
        runner.run(
            ["-c", 'echo $$ > "$1"; printf x; sleep 5', "sh", str(pid_path)],
            deadline=15.0,
        )
    elapsed = time.monotonic() - started
    assert elapsed < 1.0
    _assert_process_reaped(_read_recorded_pid(pid_path))


def test_runner_timeout_terminates_process_group_holding_pipes(tmp_path):
    parent_path = tmp_path / "parent.pid"
    child_path = tmp_path / "child.pid"
    script = (
        'echo $$ > "$1"; '
        'sleep 5 & '
        'echo $! > "$2"; '
        'exit 0'
    )
    runner = fixture_podman.SubprocessPodmanRunner(
        executable="/bin/sh", max_output_bytes=16
    )
    started = time.monotonic()
    with pytest.raises(fixture_podman._PodmanTimeout):
        runner.run(
            ["-c", script, "sh", str(parent_path), str(child_path)],
            deadline=time.monotonic() + 0.4,
        )
    elapsed = time.monotonic() - started
    assert elapsed < 3.0
    parent_pid = _read_recorded_pid(parent_path)
    child_pid = _read_recorded_pid(child_path)
    assert parent_pid != child_pid
    _assert_process_reaped(parent_pid)
    _assert_process_reaped(child_pid)


def test_runner_overflow_terminates_process_group_descendant(tmp_path):
    parent_path = tmp_path / "parent.pid"
    child_path = tmp_path / "child.pid"
    script = (
        'echo $$ > "$1"; '
        '(printf secret-runner-sentinel-9c1; sleep 5) & '
        'echo $! > "$2"; '
        'wait'
    )
    runner = fixture_podman.SubprocessPodmanRunner(
        executable="/bin/sh", max_output_bytes=1
    )
    started = time.monotonic()
    with pytest.raises(fixture_podman._PodmanOutputLimit) as caught:
        runner.run(
            ["-c", script, "sh", str(parent_path), str(child_path)],
            deadline=time.monotonic() + 3.0,
        )
    elapsed = time.monotonic() - started
    assert elapsed < 2.0
    assert "secret-runner-sentinel-9c1" not in repr(caught.value)
    parent_pid = _read_recorded_pid(parent_path)
    child_pid = _read_recorded_pid(child_path)
    assert parent_pid != child_pid
    _assert_process_reaped(parent_pid)
    _assert_process_reaped(child_pid)


def test_runner_enforces_combined_total_output_exact_and_overflow(tmp_path):
    runner = fixture_podman.SubprocessPodmanRunner(
        executable="/bin/sh", max_output_bytes=16,
        max_total_output_bytes=12,
    )
    exact = runner.run(
        ["-c", "printf 123456; printf abcdef >&2"],
        deadline=time.monotonic() + 5,
    )
    assert exact.returncode == 0
    assert exact.stdout == b"123456"
    assert exact.stderr == b"abcdef"

    pid_path = tmp_path / "child.pid"
    script = (
        'echo $$ > "$1"; '
        'printf secret9c1; printf secret9c2 >&2; sleep 5'
    )
    started = time.monotonic()
    with pytest.raises(fixture_podman._PodmanOutputLimit) as caught:
        runner.run(
            ["-c", script, "sh", str(pid_path)],
            deadline=time.monotonic() + 3.0,
        )
    elapsed = time.monotonic() - started
    assert elapsed < 2.0
    assert str(caught.value) == "command output exceeded its bound"
    for sentinel in ("secret9c1", "secret9c2"):
        assert sentinel not in str(caught.value)
        assert sentinel not in repr(caught.value)
    _assert_process_reaped(_read_recorded_pid(pid_path))


def test_runner_total_output_bound_preserves_timeout_and_provider_default(
    tmp_path,
):
    pid_path = tmp_path / "child.pid"
    runner = fixture_podman.SubprocessPodmanRunner(
        executable="/bin/sh", max_output_bytes=16,
        max_total_output_bytes=12,
    )
    started = time.monotonic()
    with pytest.raises(fixture_podman._PodmanTimeout):
        runner.run(
            ["-c", 'echo $$ > "$1"; printf x; sleep 5', "sh", str(pid_path)],
            deadline=time.monotonic() + 0.4,
        )
    assert time.monotonic() - started < 3.0
    _assert_process_reaped(_read_recorded_pid(pid_path))

    provider_default = fixture_podman.SubprocessPodmanRunner(
        executable="/bin/sh", max_output_bytes=4,
    )
    result = provider_default.run(
        ["-c", "printf abcd; printf efgh >&2"],
        deadline=time.monotonic() + 5,
    )
    assert result.returncode == 0
    assert result.stdout == b"abcd"
    assert result.stderr == b"efgh"


@pytest.mark.parametrize("bad_total", [0, -1, True, "12", 12.0])
def test_runner_rejects_invalid_total_output_bound_before_launch(
    tmp_path, bad_total,
):
    marker = tmp_path / "launched"
    runner = fixture_podman.SubprocessPodmanRunner(
        executable="/bin/sh", max_total_output_bytes=bad_total,
    )
    with pytest.raises(fixture_podman._PodmanError) as caught:
        runner.run(
            ["-c", 'printf launched > "$1"', "sh", str(marker)],
            deadline=time.monotonic() + 5,
        )
    assert str(caught.value) == "invalid total output bound"
    assert not marker.exists()


def test_runner_never_spools_output_to_temporary_files(monkeypatch):
    import tempfile

    def forbidden(*args, **kwargs):
        raise AssertionError("temporary output spool must not be used")

    monkeypatch.setattr(tempfile, "TemporaryFile", forbidden)
    monkeypatch.setattr(tempfile, "NamedTemporaryFile", forbidden)
    monkeypatch.setattr(tempfile, "mkstemp", forbidden)
    runner = fixture_podman.SubprocessPodmanRunner(
        executable="/bin/sh", max_output_bytes=16
    )
    result = runner.run(
        ["-c", "printf ok"], deadline=time.monotonic() + 5
    )
    assert result.stdout == b"ok"


def test_runner_permission_denied_and_launch_errors_unchanged(tmp_path):
    with pytest.raises(fixture_podman._PodmanPermissionDenied) as denied:
        fixture_podman.SubprocessPodmanRunner(executable=str(tmp_path)).run(
            ["x"], deadline=time.monotonic() + 5
        )
    assert str(denied.value) == "command permission was denied"
    with pytest.raises(fixture_podman._PodmanError) as launch:
        fixture_podman.SubprocessPodmanRunner(
            executable="/does/not/exist"
        ).run(["x"], deadline=time.monotonic() + 5)
    assert type(launch.value) is fixture_podman._PodmanError
    assert str(launch.value) == "command could not be started"


def _helper_authority(tmp_path: Path):
    repo = make_repo(tmp_path)
    spec, context = make_context(repo, tmp_path / "helper")
    authority = fixture_podman._attested_authority(spec, context)
    credentials = fixture_podman._Credentials("CG" + "a" * 16, "b" * 32)
    return spec, context, authority, credentials


def test_reference_receipt_and_resolution_boundaries(tmp_path):
    spec, context, authority, credentials = _helper_authority(tmp_path)
    fp = fixture_podman
    for value in (
        None, {}, {"kind": "literal"}, {"kind": "literal", "value": ""},
        {"kind": "literal", "value": "$x"}, {"kind": "endpoint"},
        {"kind": "endpoint", "name": "bad name"}, {"kind": "namespace", "extra": 1},
        {"kind": "unknown"},
    ):
        with pytest.raises(fp._EvidenceError):
            fp._reference_from_record(value)
    for reference in (
        fp._Reference("literal", value="x"),
        fp._Reference("endpoint", name="RUSTFS_PORT"),
        fp._Reference("generated", name="RUSTFS_ACCESS_KEY"),
        fp._Reference("namespace"),
    ):
        assert fp._reference_from_record(fp._reference_record(reference)) == reference
    with pytest.raises(fp._EvidenceError):
        fp._reference_record(fp._Reference("unknown"))
    for bad in ("no-at", "x@sha256:short"):
        with pytest.raises(fp._EvidenceError):
            fp._pinned_digest(bad)
    with pytest.raises(fp._EvidenceError):
        fp._mapping(None, "x")

    for value in (
        "", "${bad}", "${endpoint.NOPE}", "${generated.NOPE}",
        "${unknown.value}", "mixed$value", "quervant-test-access",
    ):
        with pytest.raises(FixtureLifecycleError):
            fp._resolve_reference(value, authority=authority, credentials=credentials, label="x")
    assert fp._resolve_reference(
        "${generated.RUSTFS_ACCESS_KEY}", authority=authority,
        credentials=credentials, label="x",
    )[1] == credentials.access_key
    assert fp._resolve_reference(
        "${namespace}", authority=authority, credentials=credentials, label="x",
    )[1] == authority.namespace


def test_readiness_and_export_plan_boundaries(tmp_path):
    spec, _context, authority, credentials = _helper_authority(tmp_path)
    fp = fixture_podman
    valid_readiness = dict(spec.readiness)
    invalid_readiness = [
        {"type": "http", "endpoint": "${endpoint.RUSTFS_PORT}"},
        {**valid_readiness, "extra": "x"},
        {**valid_readiness, "endpoint": "literal"},
        {**valid_readiness, "health_path": "relative"},
        {**valid_readiness, "health_path": "/bad?query"},
        {**valid_readiness, "endpoint": "${endpoint.NOPE}"},
    ]
    for readiness in invalid_readiness:
        with pytest.raises(FixtureLifecycleError):
            fp._readiness_plan(dataclasses.replace(spec, readiness=readiness), authority, credentials)
    plan, values = fp._readiness_plan(spec, authority, credentials)
    assert plan.kind == "s3"
    assert values["endpoint"].startswith("http://127.0.0.1:")

    valid_exports = dict(spec.exports)
    invalid_exports = [
        {key: value for key, value in valid_exports.items() if key != "RUSTFS_BUCKET"},
        {**valid_exports, "EXTRA_BUCKET": "${namespace}"},
        {**valid_exports, "RUSTFS_ENDPOINT": "${endpoint.RUSTFS_PORT}"},
    ]
    # Duplicate endpoint references are rejected even with distinct keys.
    invalid_exports[-1] = {
        "ONE": "${endpoint.RUSTFS_PORT}",
        "TWO": "${endpoint.RUSTFS_PORT}",
        "BUCKET": "${namespace}",
    }
    for exports in invalid_exports:
        with pytest.raises(FixtureLifecycleError):
            fp._export_plans(dataclasses.replace(spec, exports=exports), authority, credentials)
    plans, resolved = fp._export_plans(spec, authority, credentials)
    assert len(plans) == 5
    assert resolved["RUSTFS_BUCKET"] == authority.namespace


def test_private_credential_and_receipt_boundaries(tmp_path):
    spec, context, authority, credentials = _helper_authority(tmp_path)
    fp = fixture_podman
    parent = tmp_path / "scratch"
    parent.mkdir(parents=True, exist_ok=True)

    def fresh(mode: int = 0o700) -> FixtureContext:
        path = parent / f"p{len(list(parent.iterdir()))}"
        path.mkdir(mode=mode)
        os.chmod(path, mode)
        return dataclasses.replace(context, private_directory=path)

    for mode in (0o755,):
        with pytest.raises(fp._EvidenceError):
            fp._scratch_present(fresh(mode))
    missing = dataclasses.replace(context, private_directory=parent / "missing")
    assert fp._scratch_present(missing) is False
    file_context = fresh()
    (file_context.private_directory / "file").write_text("x")
    with pytest.raises(fp._EvidenceError):
        fp._scratch_present(dataclasses.replace(context, private_directory=file_context.private_directory / "file"))

    invalid_credentials = [
        "",
        "RUSTFS_ACCESS_KEY=CG123\n",
        "RUSTFS_ACCESS_KEY=CG123\nRUSTFS_SECRET_KEY=s\nEXTRA=x\n",
        "WRONG=1\nRUSTFS_SECRET_KEY=s\n",
        "RUSTFS_ACCESS_KEY=bad key\nRUSTFS_SECRET_KEY=s\n",
        "RUSTFS_ACCESS_KEY=quervant-test-access\nRUSTFS_SECRET_KEY=s\n",
        "RUSTFS_ACCESS_KEY=CG123\nRUSTFS_SECRET_KEY=quervant-test-secret\n",
    ]
    for index, payload in enumerate(invalid_credentials):
        scratch = fresh()
        path = scratch.private_directory / "fixture-env"
        path.write_text(payload)
        os.chmod(path, 0o600)
        with pytest.raises(fp._EvidenceError):
            fp._read_credentials(scratch)
    valid = fresh()
    path = valid.private_directory / "fixture-env"
    path.write_text("RUSTFS_ACCESS_KEY=CG123\nRUSTFS_SECRET_KEY=secret\n")
    os.chmod(path, 0o600)
    assert fp._read_credentials(valid) == fp._Credentials("CG123", "secret")
    os.chmod(path, 0o644)
    with pytest.raises(fp._EvidenceError):
        fp._read_credentials(valid)
    os.chmod(path, 0o600)
    link = fresh()
    target = tmp_path / "target-env"
    target.write_text("RUSTFS_ACCESS_KEY=CG123\nRUSTFS_SECRET_KEY=secret\n")
    os.chmod(target, 0o600)
    os.symlink(target, link.private_directory / "fixture-env")
    with pytest.raises(fp._EvidenceError):
        fp._read_credentials(link)

    # Receipt evidence must match every pinned identity and finite shape.
    receipt_context = fresh()
    fp._write_receipt(receipt_context, fp._Receipt(
        operation_id=authority.operation_id,
        fixture_id=authority.fixture_id,
        instance_id=authority.instance_id,
        topology_digest=authority.topology_digest,
        binding_digest=authority.binding_digest,
        namespace=authority.namespace,
        image=fp._ImageIdentity(authority.image_reference, authority.image_digest, "a" * 64),
        readiness=fp._readiness_plan(spec, authority, credentials)[0],
        exports=fp._export_plans(spec, authority, credentials)[0],
    ))
    receipt_path = receipt_context.private_directory / "fixture-receipt.json"
    base = json.loads(receipt_path.read_text())
    assert fp._read_receipt(receipt_context, authority) is not None
    mutations = [
        {**base, "version": 2},
        {**base, "operation_id": "other"},
        {**base, "image": {**base["image"], "digest": "sha256:" + "0" * 64}},
        {**base, "readiness": {**base["readiness"], "type": "http"}},
        {**base, "exports": []},
        {**base, "resources": [{"kind": "volume", "name": "x", "id": "x"}]},
        {key: value for key, value in base.items() if key != "resources"},
    ]
    for record in mutations:
        receipt_path.write_text(json.dumps(record))
        os.chmod(receipt_path, 0o600)
        with pytest.raises(fp._EvidenceError):
            fp._read_receipt(receipt_context, authority)
    receipt_path.write_text("not-json")
    with pytest.raises(fp._EvidenceError):
        fp._read_receipt(receipt_context, authority)
    receipt_path.unlink()
    assert fp._read_receipt(receipt_context, authority) is None


def test_runner_start_and_clock_errors():
    runner = fixture_podman.SubprocessPodmanRunner(executable="/does/not/exist")
    with pytest.raises(fixture_podman._PodmanError):
        runner.run(["x"], deadline=time.monotonic() + 5)
    with pytest.raises(fixture_podman._PodmanError):
        fixture_podman.SubprocessPodmanRunner().run(
            ["x"], deadline="not-a-deadline"  # type: ignore[arg-type]
        )


def test_v2_private_receipt_pending_intent_and_strict_order(tmp_path):
    spec, context, authority, credentials = _helper_authority(tmp_path)
    fp = fixture_podman
    readiness = fp._readiness_plan(spec, authority, credentials)[0]
    exports = fp._export_plans(spec, authority, credentials)[0]
    volume = authority.volume_name
    network = authority.network_name
    container = authority.container_name
    tokens = [f"{index:032x}" for index in range(1, 6)]
    base = fp._Receipt(
        operation_id=authority.operation_id,
        fixture_id=authority.fixture_id,
        instance_id=authority.instance_id,
        topology_digest=authority.topology_digest,
        binding_digest=authority.binding_digest,
        namespace=authority.namespace,
        image=fp._ImageIdentity(
            authority.image_reference, authority.image_digest, "a" * 64
        ),
        readiness=readiness,
        exports=exports,
        version=fp._RECEIPT_VERSION_V2,
    )

    def validate(record):
        return fp._validate_receipt(record, authority, readiness, exports)

    assert validate(base.as_record()).version == fp._RECEIPT_VERSION_V2
    pending = base.with_pending(fp._Pending("volume", volume, tokens[0]))
    assert validate(pending.as_record()).pending == fp._Pending("volume", volume, tokens[0])
    with_volume = pending.with_resource(fp._Resource("volume", volume, volume, tokens[0]))
    assert with_volume.pending is None
    assert validate(with_volume.as_record()).resource("volume").token == tokens[0]
    with_network = with_volume.with_pending(
        fp._Pending("network", network, tokens[1])
    )
    with_network = with_network.with_resource(
        fp._Resource("network", network, "b" * 64, tokens[1])
    )
    with_container = with_network.with_pending(
        fp._Pending("container", container, tokens[2])
    )
    with_container = with_container.with_resource(
        fp._Resource("container", container, "c" * 64, tokens[2])
    )
    assert validate(with_container.as_record()).pending is None

    valid = with_volume.with_pending(fp._Pending("network", network, tokens[1])).as_record()
    malformed = []
    for mutate in (
        lambda record: record.pop("pending"),
        lambda record: record.__setitem__("extra", True),
        lambda record: record.__setitem__(
            "pending", {"kind": "container", "name": container, "token": tokens[1]}
        ),
        lambda record: record.__setitem__(
            "pending", {"kind": "network", "name": network, "token": "short"}
        ),
        lambda record: record.__setitem__(
            "pending", {"kind": "network", "name": network, "token": tokens[0]}
        ),
        lambda record: record["resources"][0].pop("token"),
        lambda record: record["resources"][0].__setitem__("token", "z" * 32),
        lambda record: record.__setitem__("resources", [
            {"kind": "network", "name": network, "id": "b" * 64, "token": tokens[1]},
        ]),
        lambda record: record.__setitem__("resources", [
            {"kind": "volume", "name": volume, "id": volume, "token": tokens[0]},
            {"kind": "volume", "name": volume, "id": volume, "token": tokens[1]},
        ]),
        lambda record: record.__setitem__("pending", {
            "kind": "volume", "name": volume, "token": tokens[1],
        }),
    ):
        record = json.loads(json.dumps(valid))
        mutate(record)
        malformed.append(record)
    for record in malformed:
        with pytest.raises(fp._EvidenceError):
            validate(record)

    # The v1 decoder remains available for already persisted D receipts and
    # never acquires pending or token authority.
    v1 = fp._Receipt(
        operation_id=authority.operation_id,
        fixture_id=authority.fixture_id,
        instance_id=authority.instance_id,
        topology_digest=authority.topology_digest,
        binding_digest=authority.binding_digest,
        namespace=authority.namespace,
        image=base.image,
        readiness=readiness,
        exports=exports,
        resources=(fp._Resource("volume", volume, volume),),
        version=fp._RECEIPT_VERSION_V1,
    )
    decoded = validate(v1.as_record())
    assert decoded.version == fp._RECEIPT_VERSION_V1
    assert decoded.pending is None
    assert decoded.resource("volume").token == ""
    record = v1.as_record()
    record["version"] = fp._RECEIPT_VERSION_V2
    with pytest.raises(fp._EvidenceError):
        validate(record)


def test_f1_v2_receipt_resource_count_and_exact_version_bounds(tmp_path):
    spec, _context, authority, credentials = _helper_authority(tmp_path)
    fp = fixture_podman
    readiness = fp._readiness_plan(spec, authority, credentials)[0]
    exports = fp._export_plans(spec, authority, credentials)[0]
    tokens = [f"{index:032x}" for index in range(1, 5)]
    base = fp._Receipt(
        operation_id=authority.operation_id,
        fixture_id=authority.fixture_id,
        instance_id=authority.instance_id,
        topology_digest=authority.topology_digest,
        binding_digest=authority.binding_digest,
        namespace=authority.namespace,
        image=fp._ImageIdentity(
            authority.image_reference, authority.image_digest, "a" * 64
        ),
        readiness=readiness,
        exports=exports,
        version=fp._RECEIPT_VERSION_V2,
    )

    def validate(record):
        return fp._validate_receipt(record, authority, readiness, exports)

    ordered = [
        fp._Resource("volume", authority.volume_name, authority.volume_name, tokens[0]),
        fp._Resource("network", authority.network_name, "b" * 64, tokens[1]),
        fp._Resource("container", authority.container_name, "c" * 64, tokens[2]),
    ]
    for count in range(4):
        record = base.as_record()
        record["resources"] = [
            {
                "kind": item.kind, "name": item.name, "id": item.id,
                "token": item.token,
            }
            for item in ordered[:count]
        ]
        record["pending"] = None
        decoded = validate(record)
        assert [item.kind for item in decoded.resources] == [
            item.kind for item in ordered[:count]
        ]

    # One resource beyond the fixed creation order must be typed invalid
    # evidence, not an uncaught IndexError. All pins and other fields remain
    # valid so a pin or field failure cannot mask the count boundary.
    oversized = base.as_record()
    oversized["resources"] = [
        {
            "kind": item.kind, "name": item.name, "id": item.id,
            "token": item.token,
        }
        for item in ordered
    ] + [{
        "kind": "volume", "name": authority.volume_name,
        "id": authority.volume_name, "token": tokens[3],
    }]
    oversized["pending"] = None
    with pytest.raises(fp._EvidenceError):
        validate(oversized)

    # Only exact JSON integers may select a receipt decoder.
    v1 = fp._Receipt(
        operation_id=authority.operation_id,
        fixture_id=authority.fixture_id,
        instance_id=authority.instance_id,
        topology_digest=authority.topology_digest,
        binding_digest=authority.binding_digest,
        namespace=authority.namespace,
        image=base.image,
        readiness=readiness,
        exports=exports,
        resources=(ordered[0],),
        version=fp._RECEIPT_VERSION_V1,
    )
    for version in (True, 1.0):
        record = v1.as_record()
        record["version"] = version
        with pytest.raises(fp._EvidenceError):
            validate(record)
    record = base.as_record()
    record["version"] = 2.0
    with pytest.raises(fp._EvidenceError):
        validate(record)


def test_f1_oversized_on_disk_receipt_refuses_inspect_destroy_and_cleanup(tmp_path):
    repo = make_repo(tmp_path)
    fake = FakePodman()
    state = tmp_path / "state"
    with engine.single_runner(state):
        prepared = prepare_one(tmp_path, repo, fake, state_dir=state)
        path = prepared.scratch / "fixture-receipt.json"
        payload = json.loads(path.read_text())
        volume = prepared.record["binding"]["volume_name"]
        payload["resources"].append({
            "kind": "volume", "name": volume, "id": volume,
            "token": "0" * 32,
        })
        path.write_text(json.dumps(payload))
        os.chmod(path, 0o600)
        context = prepared.manager._context(prepared.record, 60)
        assert prepared.provider.inspect(
            prepared.spec, context
        ) is FixtureStatus.UNKNOWN
        with pytest.raises(FixtureLifecycleError) as exc:
            prepared.provider.destroy(prepared.spec, context)
        assert exc.value.code == "FIXTURE_CLEANUP_UNCERTAIN"
        start = len(fake.calls)
        with pytest.raises(FixtureCleanupError):
            prepared.session.abort()
        _assert_no_destructive_effect(fake, start)
        assert prepared.scratch.exists()
        record = FixtureStore(state).read_instance(prepared.instance_id)
        assert record is not None
        assert record["phase"] != FixturePhase.CLEANED.value
        operation = FixtureStore(state).read_operation(prepared.operation_id)
        assert operation is not None
        assert prepared.instance_id in operation["cleanup"]["retained_instance_ids"]


class _EffectCrash(BaseException):
    """Test-only process-death stand-in raised from the Podman boundary."""


class _EffectCrashRunner:
    """Delegate to FakePodman, then abort around one selected command."""

    def __init__(
        self,
        delegate: FakePodman,
        *,
        prefix: tuple[str, ...],
        post_effect: bool = True,
    ):
        self._delegate = delegate
        self._prefix = prefix
        self._post_effect = post_effect
        self.hit = False

    def run(self, argv, *, deadline: float):
        command = tuple(argv)
        if not self.hit and command[:len(self._prefix)] == self._prefix:
            self.hit = True
            if not self._post_effect:
                raise _EffectCrash()
            self._delegate.run(command, deadline=deadline)
            raise _EffectCrash()
        return self._delegate.run(command, deadline=deadline)


_CREATION_ORDER = ("volume", "network", "container")
_CREATE_COMMANDS = {
    "volume": ("volume", "create"),
    "network": ("network", "create"),
    "container": ("create",),
}


def _operator_context_for_v3(
    tmp_path: Path,
    *,
    case_name: str = "v3-case",
    instance_id: str = "a" * 32,
):
    case = tmp_path / case_name
    case.mkdir()
    repo = make_repo(case)
    spec, workflow_context = make_context(
        repo, case, instance_id=instance_id, operation_id="OP-V3-" + instance_id[:8],
    )
    context = dataclasses.replace(
        workflow_context,
        ownership=FixtureOwnership.OPERATOR,
        purpose="STANDALONE_START",
    )
    return repo, spec, context


def _owned_names_from_context(context: FixtureContext) -> dict[str, str]:
    binding = context.binding
    return {
        "volume": binding["volume_name"],
        "network": binding["network_name"],
        "container": binding["container_name"],
    }


def _owned_ids_present(fake: FakePodman, names: dict[str, str]) -> dict[str, str]:
    present: dict[str, str] = {}
    if names["volume"] in fake.volumes:
        present["volume"] = names["volume"]
    if names["network"] in fake.networks:
        present["network"] = fake.networks[names["network"]]["id"]
    if names["container"] in fake.containers:
        present["container"] = fake.containers[names["container"]].record["Id"]
    return present


def _owned_token(fake: FakePodman, kind: str, names: dict[str, str]) -> str:
    if kind == "volume":
        return fake.volumes[names[kind]]["Labels"]["codegrinder.fixture.token"]
    if kind == "network":
        return fake.networks[names[kind]]["labels"]["codegrinder.fixture.token"]
    return fake.containers[names[kind]].record["Config"]["Labels"][
        "codegrinder.fixture.token"
    ]


def _v3_pending_case(
    tmp_path: Path,
    case_name: str,
    *,
    kind: str,
    post_effect: bool = True,
):
    _repo, spec, context = _operator_context_for_v3(
        tmp_path, case_name=case_name,
    )
    fake = FakePodman()
    runner = _EffectCrashRunner(
        fake, prefix=_CREATE_COMMANDS[kind], post_effect=post_effect,
    )
    provider = PodmanComposeFixtureProvider(runner=runner)
    with pytest.raises(FixtureLifecycleError) as exc:
        provider.provision(spec, context)
    assert exc.value.code == "FIXTURE_PROVISION_FAILED"
    assert runner.hit
    return spec, context, fake


def test_f1_v3_pending_volume_recovery_after_create_effect(tmp_path):
    _repo, spec, context = _operator_context_for_v3(tmp_path)
    fake = FakePodman()
    runner = _EffectCrashRunner(fake, prefix=("volume", "create"))
    provider = PodmanComposeFixtureProvider(runner=runner)
    with pytest.raises(FixtureLifecycleError) as exc:
        provider.provision(spec, context)
    assert exc.value.code == "FIXTURE_PROVISION_FAILED"
    assert runner.hit

    receipt_path = context.private_directory / "fixture-receipt.json"
    receipt = json.loads(receipt_path.read_text())
    assert receipt["version"] == 3
    assert receipt["purpose"] == "STANDALONE_START"
    assert receipt["ownership"] == "OPERATOR"
    pending = receipt["pending"]
    volume_name = context.binding["volume_name"]
    assert pending["kind"] == "volume"
    assert pending["name"] == volume_name
    assert len(pending["token"]) == 32
    assert volume_name in fake.volumes
    assert fake.volumes[volume_name]["Labels"]["codegrinder.fixture.token"] == pending["token"]

    recovered = PodmanComposeFixtureProvider(runner=fake)
    assert recovered.inspect(spec, context) is FixtureStatus.PROVISIONING
    recovered.destroy(spec, context)
    assert fake.volumes == {}
    assert recovered.inspect(spec, context) is FixtureStatus.ABSENT


@pytest.mark.parametrize("kind", _CREATION_ORDER)
@pytest.mark.parametrize(
    "post_effect", [True, False], ids=["after-effect", "before-effect"],
)
def test_f1_v3_pending_recovery_each_kind_and_crash_window(
    tmp_path, kind, post_effect,
):
    _repo, spec, context = _operator_context_for_v3(
        tmp_path, case_name=f"v3-{kind}-{post_effect}",
    )
    fake = FakePodman()
    unrelated_name, _unrelated_network, unrelated_container_id = (
        fake.add_unrelated_resources("v3")
    )
    unrelated_volume = unrelated_name
    unrelated_network = unrelated_name
    unrelated_container = unrelated_name
    assert fake.containers[unrelated_container].record["Id"] == unrelated_container_id
    unrelated_keys = (
        set(fake.volumes), set(fake.networks), set(fake.containers),
    )
    runner = _EffectCrashRunner(
        fake, prefix=_CREATE_COMMANDS[kind], post_effect=post_effect,
    )
    provider = PodmanComposeFixtureProvider(runner=runner)
    with pytest.raises(FixtureLifecycleError) as exc:
        provider.provision(spec, context)
    assert exc.value.code == "FIXTURE_PROVISION_FAILED"
    assert runner.hit

    receipt_path = context.private_directory / "fixture-receipt.json"
    receipt = json.loads(receipt_path.read_text())
    assert receipt["version"] == 3
    assert receipt["purpose"] == "STANDALONE_START"
    assert receipt["ownership"] == "OPERATOR"
    pending = receipt["pending"]
    assert pending["kind"] == kind
    names = _owned_names_from_context(context)
    assert pending["name"] == names[kind]
    assert isinstance(pending["token"], str) and len(pending["token"]) == 32
    expected_present = set(_CREATION_ORDER[: _CREATION_ORDER.index(kind)])
    if post_effect:
        expected_present.add(kind)
        assert _owned_token(fake, kind, names) == pending["token"]
    before_ids = _owned_ids_present(fake, names)
    assert set(before_ids) == expected_present

    recovered = PodmanComposeFixtureProvider(runner=fake)
    start = len(fake.calls)
    expected_status = (
        FixtureStatus.PROVISIONING if expected_present else FixtureStatus.ABSENT
    )
    assert recovered.inspect(spec, context) is expected_status
    _assert_no_destructive_effect(fake, start)
    assert _owned_ids_present(fake, names) == before_ids

    destroyed_start = len(fake.calls)
    recovered.destroy(spec, context)
    assert _owned_ids_present(fake, names) == {}
    assert set(fake.volumes) == unrelated_keys[0]
    assert set(fake.networks) == unrelated_keys[1]
    assert set(fake.containers) == unrelated_keys[2]
    assert fake.containers[unrelated_container].record["Id"] == unrelated_container_id
    assert unrelated_volume in fake.volumes
    assert unrelated_network in fake.networks
    for command in fake.calls[destroyed_start:]:
        assert unrelated_volume not in command
        assert unrelated_network not in command
        assert unrelated_container not in command
        assert unrelated_container_id not in command

    persisted = json.loads(receipt_path.read_text())
    assert persisted["pending"] is None
    resources = {entry["kind"]: entry for entry in persisted["resources"]}
    assert set(resources) == set(before_ids)
    for resource_kind, identifier in before_ids.items():
        assert resources[resource_kind]["id"] == identifier
    if post_effect:
        assert resources[kind]["id"] == before_ids[kind]
        assert resources[kind]["token"] == pending["token"]
    assert recovered.inspect(spec, context) is FixtureStatus.ABSENT


def test_f1_v3_pending_negatives_fail_closed_without_destructive_effect(tmp_path):
    scenarios = [
        ("missing-token", "volume", True),
        ("malformed-receipt", "volume", True),
        ("swapped-resource-id", "container", True),
        ("foreign-attachment", "network", True),
        ("foreign-consumer", "volume", True),
        ("missing-credentials", "container", True),
        ("unavailable-pending-inspection", "volume", True),
        ("unavailable-container-inspection", "container", True),
        ("unavailable-presence", "volume", True),
    ]
    for index, (label, kind, post_effect) in enumerate(scenarios):
        spec, context, fake = _v3_pending_case(
            tmp_path, f"{index}-{label}", kind=kind, post_effect=post_effect,
        )
        names = _owned_names_from_context(context)
        receipt_path = context.private_directory / "fixture-receipt.json"
        receipt = json.loads(receipt_path.read_text())
        before_ids = _owned_ids_present(fake, names)
        assert before_ids

        foreign_key: str | None = None
        foreign_id: str | None = None
        if label == "missing-token":
            receipt["pending"].pop("token")
            receipt_path.write_text(json.dumps(receipt))
            os.chmod(receipt_path, 0o600)
        elif label == "malformed-receipt":
            receipt_path.write_text("{}\n")
            os.chmod(receipt_path, 0o600)
        elif label == "swapped-resource-id":
            network = next(
                entry for entry in receipt["resources"]
                if entry["kind"] == "network"
            )
            network["id"] = "f" * 64
            assert fake.networks[names["network"]]["id"] != "f" * 64
            receipt_path.write_text(json.dumps(receipt))
            os.chmod(receipt_path, 0o600)
        elif label == "foreign-attachment":
            foreign_key = "foreign-attach"
            foreign_id = fake.add_foreign_container(
                foreign_key, network=names["network"],
            )
        elif label == "foreign-consumer":
            foreign_key = "foreign-consume"
            foreign_id = fake.add_foreign_container(
                foreign_key, network="foreign-net", volume=names["volume"],
            )
        elif label == "missing-credentials":
            (context.private_directory / "fixture-env").unlink()
        elif label == "unavailable-pending-inspection":
            fake.fail("volume", "inspect")
        elif label == "unavailable-container-inspection":
            fake.fail("container", "inspect")
        elif label == "unavailable-presence":
            fake.fail("volume", "exists")

        provider = PodmanComposeFixtureProvider(runner=fake)
        start = len(fake.calls)
        assert provider.inspect(spec, context) is FixtureStatus.UNKNOWN, label
        _assert_no_destructive_effect(fake, start)
        assert _owned_ids_present(fake, names) == before_ids, label

        destroy_start = len(fake.calls)
        with pytest.raises(FixtureLifecycleError) as exc:
            provider.destroy(spec, context)
        assert exc.value.code == "FIXTURE_CLEANUP_UNCERTAIN", label
        _assert_no_destructive_effect(fake, destroy_start)
        assert _owned_ids_present(fake, names) == before_ids, label
        if foreign_key is not None:
            assert foreign_key in fake.containers, label
            assert fake.containers[foreign_key].record["Id"] == foreign_id, label
        assert receipt_path.exists(), label


@pytest.mark.parametrize("kind", _CREATION_ORDER)
def test_f1_v2_pending_recovery_positive_control(tmp_path, kind):
    case = tmp_path / f"v2-positive-{kind}"
    case.mkdir()
    repo = make_repo(case)
    spec, context = make_context(repo, case)
    fake = FakePodman()
    runner = _EffectCrashRunner(
        fake, prefix=_CREATE_COMMANDS[kind], post_effect=True,
    )
    provider = PodmanComposeFixtureProvider(runner=runner)
    with pytest.raises(FixtureLifecycleError) as exc:
        provider.provision(spec, context)
    assert exc.value.code == "FIXTURE_PROVISION_FAILED"
    assert runner.hit

    receipt_path = context.private_directory / "fixture-receipt.json"
    receipt = json.loads(receipt_path.read_text())
    assert receipt["version"] == 2
    assert receipt["pending"]["kind"] == kind
    names = _owned_names_from_context(context)
    before_ids = _owned_ids_present(fake, names)
    assert set(before_ids) == set(_CREATION_ORDER[: _CREATION_ORDER.index(kind)] + (kind,))

    recovered = PodmanComposeFixtureProvider(runner=fake)
    assert recovered.inspect(spec, context) is FixtureStatus.PROVISIONING
    recovered.destroy(spec, context)
    assert _owned_ids_present(fake, names) == {}
    persisted = json.loads(receipt_path.read_text())
    assert persisted["version"] == 2
    assert persisted["pending"] is None
    resources = {entry["kind"]: entry for entry in persisted["resources"]}
    for resource_kind, identifier in before_ids.items():
        assert resources[resource_kind]["id"] == identifier
    assert recovered.inspect(spec, context) is FixtureStatus.ABSENT


def test_f1_v1_receipt_has_no_pending_authority_control(tmp_path):
    case = tmp_path / "v1-control"
    case.mkdir()
    repo = make_repo(case)
    spec, context = make_context(repo, case)
    fake = FakePodman()
    provider = PodmanComposeFixtureProvider(runner=fake)
    handle = provider.provision(spec, context)
    names = _owned_names_from_context(context)
    assert handle.resource_ids

    # Rewrite the durable receipt and fake labels to the legacy v1 shape,
    # which has resources but neither tokens nor a pending field.
    for name in (names["volume"],):
        fake.volumes[name]["Labels"].pop("codegrinder.fixture.token")
    fake.networks[names["network"]]["labels"].pop("codegrinder.fixture.token")
    fake.containers[names["container"]].record["Config"]["Labels"].pop(
        "codegrinder.fixture.token"
    )
    receipt_path = context.private_directory / "fixture-receipt.json"
    receipt = json.loads(receipt_path.read_text())
    assert receipt["version"] == 2
    receipt["version"] = 1
    receipt["resources"] = [
        {"kind": entry["kind"], "name": entry["name"], "id": entry["id"]}
        for entry in receipt["resources"]
    ]
    receipt.pop("pending")
    receipt_path.write_text(json.dumps(receipt))
    os.chmod(receipt_path, 0o600)

    recovered = PodmanComposeFixtureProvider(runner=fake)
    assert recovered.inspect(spec, context) is FixtureStatus.READY
    recovered.destroy(spec, context)
    assert _owned_ids_present(fake, names) == {}
    persisted = json.loads(receipt_path.read_text())
    assert persisted["version"] == 1
    assert "pending" not in persisted
    assert recovered.inspect(spec, context) is FixtureStatus.ABSENT
