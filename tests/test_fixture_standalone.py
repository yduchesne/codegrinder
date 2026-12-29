"""Deterministic standalone fixture lifecycle tests (FIXTURE-05-B)."""
from __future__ import annotations

import contextlib
import dataclasses
import io
import json
import os
import subprocess
import sys
import time
import types
from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType

import pytest

from codegrinder import cli, fixture_lifecycle, fixture_podman, fixture_standalone
from codegrinder.fixture_attestation import canonical_digest
from codegrinder.fixture_coding import FixtureCodingError
from codegrinder.fixture_compose import RestrictedComposeCompiler, TrustedBindingAllocator
from codegrinder.fixture_external import ExternalFixtureProvider
from codegrinder.fixture_lifecycle import (
    FixtureLifecycleError,
    FixturePhase,
    FixtureRegistry,
    FixtureStatus,
)
from codegrinder.fixture_podman import PodmanComposeFixtureProvider
from codegrinder.fixture_provider import (
    FixtureConnection,
    FixtureHandle,
    FixtureOwnership,
)
from codegrinder.fixture_spec import parse_fixture_specs
from codegrinder.fixture_standalone import (
    PURPOSE_CHECK,
    PURPOSE_START,
    STANDALONE_SCHEMA,
    StandaloneFixtureController,
    StandaloneStore,
    decode_standalone_instance,
    decode_standalone_operation,
    dispatch_standalone_command,
    format_internal_failure,
    render_fixture_diagnostic,
    render_fixture_list,
    render_status,
    run_internal_fixtures,
    standalone_runner,
    standalone_state_directory,
    validate_standalone_fixture_set,
)

from fixture_podman_support import (
    FakePodman,
    make_context,
    make_repo,
    spec_for,
)

from fixture_decoder_support import exact_json_decoder_failure

SECRET = "standalone-secret-sentinel-91a7"


class SimulatedCrash(BaseException):
    """Process-death stand-in; must not be caught as an ordinary failure."""


class _PodmanEffectCrashRunner:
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
                raise SimulatedCrash()
            self._delegate.run(command, deadline=deadline)
            raise SimulatedCrash()
        return self._delegate.run(command, deadline=deadline)


_V3_CREATE_COMMANDS = {
    "volume": ("volume", "create"),
    "network": ("network", "create"),
    "container": ("create",),
}
_V3_CREATION_ORDER = ("volume", "network", "container")


class FakeOwnedProvider:
    def __init__(self, ledger: list, *, partial_crash: set[str] | None = None,
                 fail_provision: dict[str, str] | None = None,
                 fail_ready: dict[str, str] | None = None,
                 fail_destroy: dict[str, str] | None = None,
                 inspect_override: dict[str, FixtureStatus] | None = None,
                 destroy_override: set[str] | None = None,
                 connection_mutation=None):
        self.ledger = ledger
        self.statuses: dict[str, FixtureStatus] = {}
        self.partial_crash = partial_crash or set()
        self.fail_provision = fail_provision or {}
        self.fail_ready = fail_ready or {}
        self.fail_destroy = fail_destroy or {}
        self.inspect_override = inspect_override or {}
        self.destroy_override = destroy_override or set()
        self.connection_mutation = connection_mutation
        self.specs_seen: dict[str, object] = {}
        self.inspect_specs: dict[str, object] = {}
        self.destroy_specs: dict[str, object] = {}

    def calls(self, kind: str) -> list[tuple]:
        return [entry[1:] for entry in self.ledger if entry[0] == kind]

    def validate(self, spec):
        self.ledger.append(("validate", spec.fixture_id))

    def provision(self, spec, context):
        self.ledger.append(("provision", spec.fixture_id, context.instance_id))
        self.specs_seen[context.instance_id] = spec
        fixture_id = spec.fixture_id
        if fixture_id in self.partial_crash:
            self.statuses[context.instance_id] = FixtureStatus.READY
            raise SimulatedCrash("crash after resource creation")
        if fixture_id in self.fail_provision:
            raise FixtureLifecycleError(self.fail_provision[fixture_id])
        self.statuses[context.instance_id] = FixtureStatus.PROVISIONING
        return FixtureHandle(
            spec.fixture_id, spec.provider, context.instance_id,
            context.ownership, ("resource-" + context.instance_id,),
        )

    def await_ready(self, handle, context):
        self.ledger.append(("await_ready", handle.fixture_id, context.instance_id))
        fixture_id = handle.fixture_id
        if fixture_id in self.fail_ready:
            raise FixtureLifecycleError(self.fail_ready[fixture_id])
        self.statuses[context.instance_id] = FixtureStatus.READY
        environment = {}
        for name, reference in self.specs_seen.get(context.instance_id, FixtureSpecProxy({})).exports.items():
            if reference == "${namespace}":
                environment[name] = context.namespace or ("cg-" + context.instance_id)
            else:
                environment[name] = "safe-value"
        if self.connection_mutation is not None:
            self.connection_mutation(environment, context)
        return FixtureConnection(MappingProxyType(environment))

    def inspect(self, spec, context):
        self.ledger.append(("inspect", spec.fixture_id, context.instance_id))
        self.inspect_specs[context.instance_id] = spec
        if context.instance_id in self.inspect_override:
            return self.inspect_override[context.instance_id]
        return self.statuses.get(context.instance_id, FixtureStatus.ABSENT)

    def destroy(self, spec, context):
        self.ledger.append(("destroy", spec.fixture_id, context.instance_id))
        self.destroy_specs[context.instance_id] = spec
        if spec.fixture_id in self.fail_destroy:
            raise FixtureLifecycleError(self.fail_destroy[spec.fixture_id])
        if spec.fixture_id in self.destroy_override:
            return
        self.statuses[context.instance_id] = FixtureStatus.ABSENT


class FixtureSpecProxy:
    def __init__(self, exports):
        self.exports = exports


class FakeExternalProvider:
    def __init__(self, ledger: list, *, ready_error: BaseException | None = None,
                 connection_override: Mapping[str, str] | None = None):
        self.ledger = ledger
        self.ready_error = ready_error
        self.connection_override = connection_override
        self.destroy_calls = 0
        self.specs_seen: dict[str, object] = {}

    def calls(self, kind: str) -> list[tuple]:
        return [entry[1:] for entry in self.ledger if entry[0] == kind]

    def validate(self, spec):
        self.ledger.append(("validate", spec.fixture_id))

    def provision(self, spec, context):
        self.ledger.append(("provision", spec.fixture_id, context.instance_id))
        self.specs_seen[context.instance_id] = spec
        return FixtureHandle(
            spec.fixture_id, spec.provider, context.instance_id,
            context.ownership, (),
        )

    def await_ready(self, handle, context):
        self.ledger.append(("await_ready", handle.fixture_id, context.instance_id))
        if self.ready_error is not None:
            raise self.ready_error
        if self.connection_override is not None:
            return FixtureConnection(MappingProxyType(dict(self.connection_override)))
        view = context.resolved_inputs
        if view is not None:
            return FixtureConnection(MappingProxyType(dict(view.exports)))
        return FixtureConnection(MappingProxyType({}))

    def inspect(self, spec, context):
        self.ledger.append(("inspect", spec.fixture_id, context.instance_id))
        return FixtureStatus.UNKNOWN

    def destroy(self, spec, context):
        self.destroy_calls += 1
        self.ledger.append(("destroy", spec.fixture_id, context.instance_id))
        raise FixtureLifecycleError("FIXTURE_OWNERSHIP_INVALID")


def owned_specs(*ids: str, prefix: str = "OWNED_") -> dict:
    return {
        fixture_id: spec_for(fixture_id, export_prefix=f"{prefix}{fixture_id.upper()}_")
        for fixture_id in ids
    }


def external_probe_spec(fixture_id: str = "probe") -> object:
    return parse_fixture_specs({fixture_id: {
        "provider": "external",
        "settings": {
            "environment": [
                "PROBE_ENDPOINT", "PROBE_REGION", "PROBE_ACCESS", "PROBE_SECRET",
            ],
            "isolation": {"mode": "probe-only"},
        },
        "readiness": {
            "type": "s3",
            "endpoint": "${env.PROBE_ENDPOINT}",
            "region": "${env.PROBE_REGION}",
            "access_key": "${env.PROBE_ACCESS}",
            "secret_key": "${env.PROBE_SECRET}",
        },
        "exports": {},
    }})[fixture_id]


def external_bucket_spec(fixture_id: str = "borrowed") -> object:
    return parse_fixture_specs({fixture_id: {
        "provider": "external",
        "settings": {
            "environment": [
                "B_ENDPOINT", "B_REGION", "B_ACCESS", "B_SECRET",
            ],
            "isolation": {"mode": "s3-bucket", "namespace_export": "B_BUCKET"},
        },
        "readiness": {
            "type": "s3",
            "endpoint": "${env.B_ENDPOINT}",
            "region": "${env.B_REGION}",
            "access_key": "${env.B_ACCESS}",
            "secret_key": "${env.B_SECRET}",
        },
        "exports": {
            "B_ENDPOINT": "${env.B_ENDPOINT}",
            "B_REGION": "${env.B_REGION}",
            "B_ACCESS": "${env.B_ACCESS}",
            "B_SECRET": "${env.B_SECRET}",
            "B_BUCKET": "${namespace}",
        },
    }})[fixture_id]


def make_controller(
    tmp_path: Path, repo, specs: dict,
    providers: dict | None = None,
    *,
    state: Path | None = None,
    ambient: Mapping[str, str] | None = None,
    prefix: str = "state",
    port_start: int = 36000,
):
    ledger: list[tuple] = []
    if providers is None:
        providers = {"podman-compose": FakeOwnedProvider(ledger)}
    state_root = state or (tmp_path / prefix)
    port_counter = [port_start]

    def ports(variables):
        values = list(range(port_counter[0], port_counter[0] + len(variables)))
        port_counter[0] += len(variables) + 1
        return values

    registry = FixtureRegistry(providers, v2_only=set(providers))
    controller = StandaloneFixtureController(
        state_dir=state_root,
        repository=repo.root,
        base_branch="main",
        specs=specs,
        registry=registry,
        attestor=RestrictedComposeCompiler(),
        allocator=TrustedBindingAllocator(ports),
        source_selector=lambda _repo, _branch: repo.selection(),
        ambient=ambient if ambient is not None else {},
    )
    return controller, ledger


def journal_files(state: Path) -> list[Path]:
    root = state / "fixtures"
    if not root.exists():
        return []
    return sorted(path for path in root.rglob("*") if path.is_file())


def all_file_bytes(state: Path) -> dict[Path, bytes]:
    return {path: path.read_bytes() for path in journal_files(state)}


def _public_owned_config(fixtures: list[tuple[str, str]], roadmap: Path) -> str:
    lines = ["[plan.roadmap]", f"path = {json.dumps(str(roadmap))}"]
    for fixture_id, prefix in fixtures:
        lines.extend([
            f"[fixtures.{fixture_id}]",
            'provider = "podman-compose"',
            "startup_timeout_seconds = 60",
            f"[fixtures.{fixture_id}.settings]",
            'compose_file = "fixtures/rustfs/compose.yaml"',
            'service = "rustfs"',
            f"[fixtures.{fixture_id}.settings.ports]",
            "RUSTFS_PORT = 9000",
            "RUSTFS_CONSOLE_PORT = 9001",
            f"[fixtures.{fixture_id}.settings.generated_env]",
            'RUSTFS_ACCESS_KEY = "access-key"',
            'RUSTFS_SECRET_KEY = "random-secret"',
            f"[fixtures.{fixture_id}.readiness]",
            'type = "s3"',
            'health_path = "/health"',
            'endpoint = "${endpoint.RUSTFS_PORT}"',
            'region = "us-east-1"',
            'access_key = "${generated.RUSTFS_ACCESS_KEY}"',
            'secret_key = "${generated.RUSTFS_SECRET_KEY}"',
            f"[fixtures.{fixture_id}.exports]",
            f'{prefix}ENDPOINT = "${{endpoint.RUSTFS_PORT}}"',
            f'{prefix}REGION = "us-east-1"',
            f'{prefix}BUCKET = "${{namespace}}"',
            f'{prefix}ACCESS_KEY = "${{generated.RUSTFS_ACCESS_KEY}}"',
            f'{prefix}SECRET_KEY = "${{generated.RUSTFS_SECRET_KEY}}"',
        ])
    return "\n".join(lines) + "\n"


def _public_roadmap_text() -> str:
    return "\n".join([
        "# Public standalone roadmap",
        "",
        "version: 2",
        "roadmap-revision: v1",
        "base-branch: main",
        "command-timeout-seconds: 60",
        "merge-mode: manual",
        "required-checks:",
        "- tests",
        "",
        "## P1: Public standalone",
        "",
        "### Goal",
        "Standalone fixture commands.",
        "",
        "### Dependencies",
        "- none",
        "",
        "### Acceptance",
        "- Standalone journal stays separate.",
        "",
        "### Allowed Paths",
        "- src/**",
        "",
        "### Checks",
        "- true",
        "",
    ])


def _install_public_standalone_harness(
    base: Path, monkeypatch, *, fixtures: list[tuple[str, str]] | None = None,
):
    base.mkdir(parents=True, exist_ok=True)
    repo = make_repo(base)
    roadmap = base / "roadmap.md"
    roadmap.write_text(_public_roadmap_text(), encoding="utf-8")
    config = base / "original.toml"
    config.write_text(
        _public_owned_config(fixtures or [("rustfs", "RUSTFS_")], roadmap),
        encoding="utf-8",
    )
    state = base / "public-standalone"
    ledger: list[tuple] = []
    provider = FakeOwnedProvider(ledger)
    external = FakeExternalProvider([])
    port_counter = [38100]

    def ports(variables):
        values = list(range(port_counter[0], port_counter[0] + len(variables)))
        port_counter[0] += len(variables) + 1
        return values

    monkeypatch.setattr(
        fixture_standalone, "PodmanComposeFixtureProvider",
        lambda clock=None: provider,
    )
    monkeypatch.setattr(
        fixture_standalone, "ExternalFixtureProvider",
        lambda clock=None: external,
    )
    monkeypatch.setattr(
        fixture_standalone, "TrustedBindingAllocator",
        lambda: TrustedBindingAllocator(ports),
    )
    monkeypatch.setattr(
        fixture_standalone, "select_trusted_base",
        lambda _root, _branch: repo.selection(),
    )
    monkeypatch.setattr(
        fixture_standalone, "standalone_state_directory", lambda _repo: state,
    )
    monkeypatch.setattr(cli, "_repo_root", lambda: repo.root)
    return repo, roadmap, config, state, provider, external


def _journal_snapshot(state: Path) -> dict[Path, tuple[bytes, int, int]]:
    if not state.exists():
        return {}
    return {
        path: (path.read_bytes(), path.stat().st_mtime_ns, path.stat().st_mode)
        for path in sorted(state.rglob("*")) if path.is_file()
    }


def test_public_standalone_cli_uses_shared_controller_and_saved_pins(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    roadmap = tmp_path / "roadmap.md"
    roadmap.write_text(_public_roadmap_text(), encoding="utf-8")
    config = tmp_path / "grind.toml"
    config.write_text(
        _public_owned_config([
            ("rustfs", "RUSTFS_"), ("edge", "EDGE_"),
        ], roadmap),
        encoding="utf-8",
    )
    state = tmp_path / "public-standalone"
    ledger: list[tuple] = []
    provider = FakeOwnedProvider(ledger)
    external = FakeExternalProvider([])
    port_counter = [38100]

    def ports(variables):
        values = list(range(port_counter[0], port_counter[0] + len(variables)))
        port_counter[0] += len(variables) + 1
        return values

    def source_selector(_root, branch):
        assert branch == "main"
        return repo.selection()

    monkeypatch.setattr(
        fixture_standalone, "PodmanComposeFixtureProvider",
        lambda clock=None: provider,
    )
    monkeypatch.setattr(
        fixture_standalone, "ExternalFixtureProvider",
        lambda clock=None: external,
    )
    monkeypatch.setattr(
        fixture_standalone, "TrustedBindingAllocator",
        lambda: TrustedBindingAllocator(ports),
    )
    monkeypatch.setattr(fixture_standalone, "select_trusted_base", source_selector)
    monkeypatch.setattr(fixture_standalone, "standalone_state_directory", lambda _repo: state)
    monkeypatch.setattr(cli, "_repo_root", lambda: repo.root)

    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        assert cli.main(["fixtures", "check", "rustfs", "--conf", str(config)]) == 0
    assert "STATUS: CHECKED" in out.getvalue()
    store = StandaloneStore(state)
    check_paths = store.operation_paths()
    assert len(check_paths) == 1
    check_op = json.loads(check_paths[0].read_text(encoding="utf-8"))
    check_record = store.read_instance(check_op["instance_ids"][0])
    assert check_op["purpose"] == PURPOSE_CHECK
    assert check_op["phase"] == "CLEANED"
    assert check_record["cleanup"]["disposition"] == "DESTROYED"
    assert provider.calls("destroy") == [("rustfs", check_record["instance_id"])]

    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        assert cli.main(["fixtures", "start", "rustfs, edge", "--conf", str(config)]) == 0
    assert "STATUS: STARTED" in out.getvalue()
    before_start = set(check_paths)
    start_paths = set(store.operation_paths()) - before_start
    assert len(start_paths) == 1
    start_op = json.loads(next(iter(start_paths)).read_text(encoding="utf-8"))
    started_id = start_op["operation_id"]
    ids = {
        record["fixture_id"]: record
        for record in (
            store.read_instance(item) for item in start_op["instance_ids"]
        )
    }
    assert start_op["phase"] == "READY"
    assert set(ids) == {"rustfs", "edge"}

    # Status is read-only and uses saved pins even after current TOML edits.
    edited = tmp_path / "grind.toml"
    edited.write_text(
        _public_owned_config([("rustfs", "EDITED_RUSTFS_")], roadmap),
        encoding="utf-8",
    )
    operation_bytes = {
        path: path.read_bytes() for path in store.operation_paths()
    }
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        assert cli.main(["fixtures", "status", "--conf", str(edited)]) == 0
    assert "saved_phase=READY" in out.getvalue()
    assert "live=READY" in out.getvalue()
    assert {path: path.read_bytes() for path in store.operation_paths()} == operation_bytes

    # Public subset stop uses saved pins; repeat stop reports already stopped.
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        assert cli.main(["fixtures", "stop", "rustfs", "--conf", str(edited)]) == 0
    assert "STATUS: STOPPED" in out.getvalue()
    saved_op = store.read_operation(started_id)
    assert saved_op["phase"] == "READY"
    assert store.read_instance(ids["rustfs"]["instance_id"])["phase"] == "CLEANED"
    assert store.read_instance(ids["edge"]["instance_id"])["phase"] == "READY"
    assert provider.inspect_specs[ids["rustfs"]["instance_id"]].exports == (
        parse_fixture_specs({"rustfs": {
            "provider": "podman-compose",
            "settings": {
                "compose_file": "fixtures/rustfs/compose.yaml",
                "service": "rustfs",
                "ports": {"RUSTFS_PORT": 9000, "RUSTFS_CONSOLE_PORT": 9001},
                "generated_env": {
                    "RUSTFS_ACCESS_KEY": "access-key",
                    "RUSTFS_SECRET_KEY": "random-secret",
                },
            },
            "readiness": {
                "type": "s3", "health_path": "/health",
                "endpoint": "${endpoint.RUSTFS_PORT}", "region": "us-east-1",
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
        }})["rustfs"].exports
    )
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        assert cli.main(["fixtures", "stop", "rustfs", "--conf", str(edited)]) == 0
    assert "STATUS: ALREADY_STOPPED" in out.getvalue()
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        assert cli.main(["fixtures", "stop", "edge", "--conf", str(edited)]) == 0
    assert store.read_operation(started_id)["phase"] == "CLEANED"


def test_public_standalone_cli_preserves_failed_cleanup_and_refuses_replay(
    tmp_path, monkeypatch,
):
    repo = make_repo(tmp_path)
    roadmap = tmp_path / "roadmap.md"
    roadmap.write_text(_public_roadmap_text(), encoding="utf-8")
    config = tmp_path / "grind.toml"
    config.write_text(
        _public_owned_config([("rustfs", "RUSTFS_")], roadmap),
        encoding="utf-8",
    )
    state = tmp_path / "public-cleanup-state"
    ledger: list[tuple] = []
    provider = FakeOwnedProvider(ledger)
    monkeypatch.setattr(
        fixture_standalone, "PodmanComposeFixtureProvider",
        lambda clock=None: provider,
    )
    monkeypatch.setattr(
        fixture_standalone, "ExternalFixtureProvider",
        lambda clock=None: FakeExternalProvider([]),
    )
    monkeypatch.setattr(
        fixture_standalone, "TrustedBindingAllocator",
        lambda: TrustedBindingAllocator(lambda variables: list(range(39100, 39100 + len(variables)))),
    )
    monkeypatch.setattr(
        fixture_standalone, "select_trusted_base",
        lambda _root, _branch: repo.selection(),
    )
    monkeypatch.setattr(fixture_standalone, "standalone_state_directory", lambda _repo: state)
    monkeypatch.setattr(cli, "_repo_root", lambda: repo.root)

    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        assert cli.main(["fixtures", "start", "rustfs", "--conf", str(config)]) == 0
    store = StandaloneStore(state)
    operation_path = store.operation_paths()[0]
    operation = json.loads(operation_path.read_text(encoding="utf-8"))
    operation_id = operation["operation_id"]
    instance_id = operation["instance_ids"][0]
    provision_calls = provider.calls("provision")
    assert len(provision_calls) == 1

    # A failed destroy preserves cleanup-pending evidence and refuses to
    # pretend the resource is cleaned; no new operation is created.
    provider.fail_destroy["rustfs"] = "FIXTURE_CLEANUP_FAILED"
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        assert cli.main(["fixtures", "stop", "rustfs", "--conf", str(config)]) == 2
    assert "FIXTURE_CLEANUP" in err.getvalue()
    saved_operation = store.read_operation(operation_id)
    saved_record = store.read_instance(instance_id)
    assert saved_operation["phase"] != "CLEANED"
    assert saved_record["phase"] != "CLEANED"
    assert len(store.operation_paths()) == 1
    assert len(provider.calls("provision")) == 1

    # A fresh public controller retries only after the provider stops failing.
    del provider.fail_destroy["rustfs"]
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        assert cli.main(["fixtures", "stop", "rustfs", "--conf", str(config)]) == 0
    assert "STATUS: STOPPED" in out.getvalue()
    assert store.read_operation(operation_id)["phase"] == "CLEANED"
    assert store.read_instance(instance_id)["phase"] == "CLEANED"
    assert len(store.operation_paths()) == 1
    assert len(provider.calls("provision")) == 1



def test_public_standalone_cli_rejects_bad_selection_and_config_before_effects(
    tmp_path, monkeypatch,
):
    repo = make_repo(tmp_path)
    roadmap = tmp_path / "roadmap.md"
    roadmap.write_text(_public_roadmap_text(), encoding="utf-8")
    config = tmp_path / "grind.toml"
    config.write_text(
        _public_owned_config([("rustfs", "RUSTFS_")], roadmap),
        encoding="utf-8",
    )
    constructed: list[str] = []

    def forbidden_provider(*args, **kwargs):
        constructed.append("provider")
        raise AssertionError("provider construction reached")

    monkeypatch.setattr(
        fixture_standalone, "PodmanComposeFixtureProvider", forbidden_provider,
    )
    monkeypatch.setattr(
        fixture_standalone, "ExternalFixtureProvider", forbidden_provider,
    )
    monkeypatch.setattr(cli, "_repo_root", lambda: repo.root)
    state = tmp_path / "standalone"
    monkeypatch.setattr(fixture_standalone, "standalone_state_directory", lambda _repo: state)

    # Invalid selection grammar is refused before configuration or providers.
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        assert cli.main([
            "fixtures", "check", "BAD!",
            "--conf", str(tmp_path / "missing.toml"),
        ]) == 2
    assert "FIXTURE_SELECTION_INVALID" in err.getvalue()
    assert constructed == []
    assert not state.exists()

    # Malformed configuration is refused before provider construction.
    invalid = tmp_path / "invalid.toml"
    invalid.write_text("[fixtures.bad\nprovider = ", encoding="utf-8")
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        assert cli.main([
            "fixtures", "check", "rustfs", "--conf", str(invalid),
        ]) == 2
    assert "CONFIG_INVALID" in err.getvalue()
    assert constructed == []
    assert not state.exists()

    # Stop/status do not require the original roadmap contents or parse it.
    no_roadmap = tmp_path / "no-roadmap.toml"
    no_roadmap.write_text(
        _public_owned_config([("rustfs", "RUSTFS_")], tmp_path / "absent-roadmap.md"),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        fixture_standalone, "PodmanComposeFixtureProvider",
        lambda clock=None: FakeOwnedProvider([]),
    )
    monkeypatch.setattr(
        fixture_standalone, "ExternalFixtureProvider",
        lambda clock=None: FakeExternalProvider([]),
    )
    monkeypatch.setattr(
        fixture_standalone, "TrustedBindingAllocator",
        lambda: TrustedBindingAllocator(lambda variables: list(range(39000, 39000 + len(variables)))),
    )
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        assert cli.main(["fixtures", "status", "--conf", str(no_roadmap)]) == 0
    assert "No standalone fixture records." in out.getvalue()
    assert not state.exists()
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        assert cli.main(["fixtures", "stop", "rustfs", "--conf", str(no_roadmap)]) == 2
    assert "FIXTURE_OPERATION_NOT_FOUND" in err.getvalue()
    assert not state.exists()


@pytest.mark.parametrize("variant", [
    "explicit_malformed",
    "explicit_missing",
    "default_malformed",
    "default_absent",
    "edited_declaration",
    "original_declaration",
])
def test_public_standalone_recovery_ignores_current_config(
    tmp_path, monkeypatch, variant,
):
    repo, roadmap, config, state, provider, _external = (
        _install_public_standalone_harness(tmp_path, monkeypatch)
    )
    monkeypatch.chdir(tmp_path)
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        assert cli.main(["fixtures", "start", "rustfs", "--conf", str(config)]) == 0
    store = StandaloneStore(state)
    assert len(store.operation_paths()) == 1
    operation = json.loads(store.operation_paths()[0].read_text(encoding="utf-8"))
    operation_id = operation["operation_id"]
    instance_id = operation["instance_ids"][0]
    assert operation["phase"] == "READY"
    assert provider.statuses[instance_id] is FixtureStatus.READY
    original_spec = provider.specs_seen[instance_id]
    foreign_id = "f" * 32
    provider.statuses[foreign_id] = FixtureStatus.READY

    if variant == "explicit_malformed":
        current = tmp_path / "malformed.toml"
        current.write_text("[fixtures.bad\nprovider = ", encoding="utf-8")
        args = ["--conf", str(current)]
    elif variant == "explicit_missing":
        args = ["--conf", str(tmp_path / "missing.toml")]
    elif variant == "default_malformed":
        (tmp_path / "grind.toml").write_text(
            "[fixtures.bad\nprovider = ", encoding="utf-8",
        )
        args = []
    elif variant == "default_absent":
        args = []
    elif variant == "edited_declaration":
        current = tmp_path / "edited.toml"
        current.write_text(
            _public_owned_config([
                ("rustfs", "EDITED_RUSTFS_"), ("edge", "EDGE_"),
            ], roadmap),
            encoding="utf-8",
        )
        args = ["--conf", str(current)]
    else:
        args = ["--conf", str(config)]

    loader_calls: list[tuple] = []

    def forbidden_load(*load_args, **load_kwargs):
        loader_calls.append((load_args, load_kwargs))
        raise AssertionError("recovery command loaded current TOML")

    monkeypatch.setattr(cli, "load_config", forbidden_load)
    before_state = _journal_snapshot(state)
    before_operation = store.read_operation(operation_id)
    before_instance = store.read_instance(instance_id)
    before_provision = provider.calls("provision")

    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        assert cli.main(["fixtures", "status", *args]) == 0
    rendered = out.getvalue()
    assert "fixture=rustfs" in rendered
    assert f"instance={instance_id}" in rendered
    assert "saved_phase=READY" in rendered
    assert "live=READY" in rendered
    assert loader_calls == []
    assert _journal_snapshot(state) == before_state
    assert store.read_operation(operation_id) == before_operation
    assert store.read_instance(instance_id) == before_instance
    assert provider.inspect_specs[instance_id] == original_spec
    assert provider.calls("inspect") == [("rustfs", instance_id)]
    assert provider.calls("provision") == before_provision
    assert provider.calls("destroy") == []
    assert provider.statuses[foreign_id] is FixtureStatus.READY

    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        assert cli.main(["fixtures", "stop", "rustfs", *args]) == 0
    assert "STATUS: STOPPED" in out.getvalue()
    assert loader_calls == []
    assert provider.inspect_specs[instance_id] == original_spec
    assert provider.destroy_specs[instance_id] == original_spec
    assert provider.calls("destroy") == [("rustfs", instance_id)]
    assert all(call[1] == instance_id for call in provider.calls("inspect"))
    assert provider.calls("provision") == before_provision
    assert provider.statuses[instance_id] is FixtureStatus.ABSENT
    assert provider.statuses[foreign_id] is FixtureStatus.READY
    assert len(store.operation_paths()) == 1
    assert store.read_operation(operation_id)["phase"] == "CLEANED"
    assert store.read_instance(instance_id)["phase"] == "CLEANED"
    if variant == "edited_declaration":
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            assert cli.main(["fixtures", "stop", "edge", *args]) == 2
        assert "FIXTURE_OPERATION_NOT_FOUND" in err.getvalue()
        assert loader_calls == []
        assert provider.calls("provision") == before_provision
        assert len(store.operation_paths()) == 1

    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        assert cli.main(["fixtures", "stop", "rustfs", *args]) == 0
    assert "STATUS: ALREADY_STOPPED" in out.getvalue()
    assert loader_calls == []
    assert provider.calls("destroy") == [("rustfs", instance_id)]


def test_public_standalone_admission_and_recovery_boundaries(tmp_path, monkeypatch):
    repo, roadmap, config, state, provider, _external = (
        _install_public_standalone_harness(tmp_path, monkeypatch)
    )
    monkeypatch.chdir(tmp_path)
    malformed = tmp_path / "malformed.toml"
    malformed.write_text("[fixtures.bad\nprovider = ", encoding="utf-8")
    missing = tmp_path / "missing.toml"

    # Valid list still works from current TOML.
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        assert cli.main(["fixtures", "list", "--conf", str(config)]) == 0
    assert out.getvalue() == "rustfs\tpodman-compose\n"

    # Malformed explicit and implicit current TOML block list/check/start
    # before state, provider or operation effects.
    (tmp_path / "grind.toml").write_text(
        "[fixtures.bad\nprovider = ", encoding="utf-8",
    )
    for command in (
        ["fixtures", "list", "--conf", str(malformed)],
        ["fixtures", "list"],
        ["fixtures", "check", "rustfs", "--conf", str(malformed)],
        ["fixtures", "check", "rustfs"],
        ["fixtures", "start", "rustfs", "--conf", str(malformed)],
        ["fixtures", "start", "rustfs"],
    ):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            assert cli.main(command) == 2
        assert "CONFIG_INVALID" in err.getvalue()
        assert not state.exists()
        assert provider.ledger == []
    for subcommand in ("list", "check", "start"):
        command = ["fixtures", subcommand]
        if subcommand != "list":
            command.append("rustfs")
        command.extend(["--conf", str(missing)])
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            assert cli.main(command) == 2
        assert "CONFIG_MISSING" in err.getvalue()
        assert not state.exists()
        assert provider.ledger == []

    # Recovery commands do not load malformed/missing/absent config and empty
    # journals remain empty/invalid rather than synthesized.
    loader_calls: list[tuple] = []

    def forbidden_load(*load_args, **load_kwargs):
        loader_calls.append((load_args, load_kwargs))
        raise AssertionError("recovery command loaded current TOML")

    monkeypatch.setattr(cli, "load_config", forbidden_load)
    for args in (["--conf", str(malformed)], ["--conf", str(missing)], []):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            assert cli.main(["fixtures", "status", *args]) == 0
        assert "No standalone fixture records." in out.getvalue()
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            assert cli.main(["fixtures", "stop", "rustfs", *args]) == 2
        assert "FIXTURE_OPERATION_NOT_FOUND" in err.getvalue()
        assert not state.exists()
        assert provider.ledger == []
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        assert cli.main([
            "fixtures", "stop", "BAD!", "--conf", str(malformed),
        ]) == 2
    assert "FIXTURE_SELECTION_INVALID" in err.getvalue()
    assert loader_calls == []

    # Duplicate global/leaf --conf fails at the existing parser boundary.
    for command in (
        ["--conf", str(config), "fixtures", "status", "--conf", str(malformed)],
        ["--conf", str(config), "fixtures", "stop", "rustfs", "--conf", str(malformed)],
    ):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            assert cli.main(command) == 2
        assert "CONFIG_DUPLICATE" in err.getvalue()
    assert loader_calls == []


def test_public_standalone_recovery_refuses_unsafe_saved_evidence(
    tmp_path, monkeypatch,
):
    # Check-only evidence cannot be stopped, even under malformed current TOML.
    base = tmp_path / "check-only"
    repo, roadmap, config, state, provider, _external = (
        _install_public_standalone_harness(base, monkeypatch)
    )
    monkeypatch.chdir(base)
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        assert cli.main(["fixtures", "check", "rustfs", "--conf", str(config)]) == 0
    store = StandaloneStore(state)
    assert len(store.operation_paths()) == 1
    malformed = base / "malformed.toml"
    malformed.write_text("[fixtures.bad\nprovider = ", encoding="utf-8")
    loader_calls: list[tuple] = []

    def forbidden_load(*load_args, **load_kwargs):
        loader_calls.append((load_args, load_kwargs))
        raise AssertionError("recovery command loaded current TOML")

    monkeypatch.setattr(cli, "load_config", forbidden_load)
    before_state = _journal_snapshot(state)
    destroys_before = provider.calls("destroy")
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        assert cli.main(["fixtures", "status", "--conf", str(malformed)]) == 0
    assert "saved_phase=CLEANED" in out.getvalue()
    assert _journal_snapshot(state) == before_state
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        assert cli.main([
            "fixtures", "stop", "rustfs", "--conf", str(malformed),
        ]) == 2
    assert "FIXTURE_OWNERSHIP_INVALID" in err.getvalue()
    assert provider.calls("destroy") == destroys_before
    assert len(store.operation_paths()) == 1
    assert loader_calls == []
    monkeypatch.undo()

    # Malformed journal evidence renders invalid without provider inspection
    # and refuses cleanup.
    base = tmp_path / "malformed-journal"
    repo, roadmap, config, state, provider, _external = (
        _install_public_standalone_harness(base, monkeypatch)
    )
    monkeypatch.chdir(base)
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        assert cli.main(["fixtures", "start", "rustfs", "--conf", str(config)]) == 0
    store = StandaloneStore(state)
    operation = json.loads(store.operation_paths()[0].read_text(encoding="utf-8"))
    corrupt = dict(operation, extra=True)
    with standalone_runner(state):
        store.write_operation(corrupt)
    malformed = base / "malformed.toml"
    malformed.write_text("[fixtures.bad\nprovider = ", encoding="utf-8")
    monkeypatch.setattr(cli, "load_config", forbidden_load)
    before_state = _journal_snapshot(state)
    before_inspects = provider.calls("inspect")
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        assert cli.main(["fixtures", "status", "--conf", str(malformed)]) == 0
    assert "FIXTURE_RECORD_INVALID" in out.getvalue()
    assert "live=UNKNOWN" in out.getvalue()
    assert provider.calls("inspect") == before_inspects
    assert _journal_snapshot(state) == before_state
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        assert cli.main([
            "fixtures", "stop", "rustfs", "--conf", str(malformed),
        ]) == 2
    assert "FIXTURE_RECORD_INVALID" in err.getvalue()
    assert provider.calls("destroy") == []
    assert _journal_snapshot(state) == before_state
    assert loader_calls == []
    monkeypatch.undo()

    # Symlinked instance evidence renders invalid and never admits deletion.
    base = tmp_path / "symlink-record"
    repo, roadmap, config, state, provider, _external = (
        _install_public_standalone_harness(base, monkeypatch)
    )
    monkeypatch.chdir(base)
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        assert cli.main(["fixtures", "start", "rustfs", "--conf", str(config)]) == 0
    store = StandaloneStore(state)
    operation = json.loads(store.operation_paths()[0].read_text(encoding="utf-8"))
    instance_id = operation["instance_ids"][0]
    record_path = store.instance_path(instance_id)
    target = base / "displaced-instance.json"
    target.write_bytes(record_path.read_bytes())
    target.chmod(0o600)
    record_path.unlink()
    record_path.symlink_to(target)
    malformed = base / "malformed.toml"
    malformed.write_text("[fixtures.bad\nprovider = ", encoding="utf-8")
    monkeypatch.setattr(cli, "load_config", forbidden_load)
    before_state = _journal_snapshot(state)
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        assert cli.main(["fixtures", "status", "--conf", str(malformed)]) == 0
    assert "FIXTURE_RECORD_INVALID" in out.getvalue()
    assert provider.calls("inspect") == []
    assert _journal_snapshot(state) == before_state
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        assert cli.main([
            "fixtures", "stop", "rustfs", "--conf", str(malformed),
        ]) == 2
    assert "FIXTURE_RECORD_INVALID" in err.getvalue()
    assert provider.calls("destroy") == []
    assert loader_calls == []
    monkeypatch.undo()

    # Cleanup failure is preserved and retried only after the provider recovers.
    base = tmp_path / "cleanup-failure"
    repo, roadmap, config, state, provider, _external = (
        _install_public_standalone_harness(base, monkeypatch)
    )
    monkeypatch.chdir(base)
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        assert cli.main(["fixtures", "start", "rustfs", "--conf", str(config)]) == 0
    store = StandaloneStore(state)
    operation = json.loads(store.operation_paths()[0].read_text(encoding="utf-8"))
    operation_id = operation["operation_id"]
    instance_id = operation["instance_ids"][0]
    malformed = base / "malformed.toml"
    malformed.write_text("[fixtures.bad\nprovider = ", encoding="utf-8")
    monkeypatch.setattr(cli, "load_config", forbidden_load)
    provider.fail_destroy["rustfs"] = "FIXTURE_CLEANUP_FAILED"
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        assert cli.main([
            "fixtures", "stop", "rustfs", "--conf", str(malformed),
        ]) == 2
    assert "FIXTURE_CLEANUP" in err.getvalue()
    assert store.read_operation(operation_id)["phase"] != "CLEANED"
    assert store.read_instance(instance_id)["phase"] != "CLEANED"
    assert len(store.operation_paths()) == 1
    assert len(provider.calls("provision")) == 1
    del provider.fail_destroy["rustfs"]
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        assert cli.main([
            "fixtures", "stop", "rustfs", "--conf", str(malformed),
        ]) == 0
    assert "STATUS: STOPPED" in out.getvalue()
    assert store.read_operation(operation_id)["phase"] == "CLEANED"
    assert store.read_instance(instance_id)["phase"] == "CLEANED"
    assert len(store.operation_paths()) == 1
    assert len(provider.calls("provision")) == 1
    assert loader_calls == []


# ---------------------------------------------------------------------------
# T1: static list/status and read-only guarantees
# ---------------------------------------------------------------------------


def test_t1_cli_list_sorted_and_runtime_commands_guarded(tmp_path, monkeypatch):
    state_home = tmp_path / "state-home"
    monkeypatch.setenv("XDG_STATE_HOME", str(state_home))
    config = tmp_path / "grind.toml"
    config.write_text(
        "\n".join([
            "[fixtures.zeta]",
            'provider = "external"',
            "[fixtures.zeta.settings]",
            'environment = ["Z_URL"]',
            "[fixtures.zeta.readiness]",
            'type = "http"',
            'endpoint = "${env.Z_URL}"',
            "[fixtures.zeta.exports]",
            'Z_URL = "${env.Z_URL}"',
            "",
            "[fixtures.alpha]",
            'provider = "external"',
            "[fixtures.alpha.settings]",
            'environment = ["A_URL"]',
            "[fixtures.alpha.readiness]",
            'type = "http"',
            'endpoint = "${env.A_URL}"',
            "[fixtures.alpha.exports]",
            'A_URL = "${env.A_URL}"',
            "",
        ]),
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        assert cli.main(["fixtures", "list", "--conf", str(config)]) == 0
    lines = out.getvalue().splitlines()
    assert lines == ["alpha\texternal", "zeta\texternal"]
    assert not state_home.exists()

    for command, code in (
        (["fixtures", "check", "alpha"], "FIXTURE_SOURCE_UNAVAILABLE"),
        (["fixtures", "start", "alpha"], "FIXTURE_SOURCE_UNAVAILABLE"),
        (["fixtures", "stop", "alpha"], "FIXTURE_SOURCE_UNAVAILABLE"),
        (["fixtures", "status"], "FIXTURE_SOURCE_UNAVAILABLE"),
        (["fixtures", "check", "not-declared", "--conf", str(tmp_path / "missing.toml")],
         "CONFIG_MISSING"),
        (["fixtures", "check", "BAD!"], "FIXTURE_SELECTION_INVALID"),
    ):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            assert cli.main(command) == 2
        text = err.getvalue()
        assert code in text
        assert "FIXTURE_EXECUTION_UNAVAILABLE" not in text
        assert "not-declared" not in text
        assert "Recovery action:" in text
    assert not state_home.exists()

    # Duplicate --conf is rejected exactly as for other commands.
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        assert cli.main([
            "--conf", str(config), "fixtures", "list", "--conf", str(config),
        ]) == 2
    assert "CONFIG_DUPLICATE" in err.getvalue()


def test_t1_status_is_read_only_and_never_creates_lock(tmp_path):
    repo = make_repo(tmp_path)
    specs = owned_specs("rustfs")
    controller, ledger = make_controller(tmp_path, repo, specs)
    started = controller.start(["rustfs"])
    operation_id = started.operation_id
    state = tmp_path / "state"
    operation = StandaloneStore(state).read_operation(operation_id)
    instance_id = operation["instance_ids"][0]

    # Remove the lease after the persistent start to prove status neither
    # requires nor creates it.
    lock = state / "runner.lock"
    lock.unlink()
    before = all_file_bytes(state)
    snapshot = {path: (path.stat().st_mtime_ns, path.stat().st_mode) for path in before}
    status_provider = FakeOwnedProvider([])
    status_provider.statuses[instance_id] = FixtureStatus.READY
    controller2, _ = make_controller(
        tmp_path, repo, owned_specs("rustfs", prefix="EDITED_"),
        providers={"podman-compose": status_provider},
        state=state,
    )
    result = controller2.status()
    assert not lock.exists()
    assert all_file_bytes(state) == before
    assert all(
        (path.stat().st_mtime_ns, path.stat().st_mode) == snapshot[path]
        for path in before
    )
    assert status_provider.calls("inspect") == [("rustfs", instance_id)]
    assert status_provider.calls("provision") == []
    assert status_provider.calls("destroy") == []
    entry = result["fixtures"][0]
    assert entry["fixture_id"] == "rustfs"
    assert entry["saved_phase"] == "READY"
    assert entry["live_status"] == "READY"
    assert entry["ownership"] == "OPERATOR"
    rendered = render_status(result)
    assert "rustfs" in rendered
    assert "phase=READY" in rendered
    assert "live=READY" in rendered


def test_t1_external_status_is_unknown_without_provider_call(tmp_path):
    repo = make_repo(tmp_path)
    ledger: list[tuple] = []
    external = FakeExternalProvider(ledger)
    specs = {"probe": external_probe_spec("probe")}
    ambient = {
        "PROBE_ENDPOINT": "http://127.0.0.1:9",
        "PROBE_REGION": "us-east-1",
        "PROBE_ACCESS": "CG" + "a" * 32,
        "PROBE_SECRET": "s" * 64,
    }
    controller, _ = make_controller(
        tmp_path, repo, specs, providers={"external": external}, ambient=ambient,
    )
    started = controller.check(["probe"])
    assert started.status == "CHECKED"
    assert external.destroy_calls == 0
    status_provider = FakeExternalProvider([])
    controller2, _ = make_controller(
        tmp_path, repo, specs, providers={"external": status_provider},
        state=tmp_path / "state", ambient=ambient,
    )
    result = controller2.status()
    assert status_provider.calls("inspect") == []
    assert result["fixtures"][0]["live_status"] == "UNKNOWN"
    assert result["fixtures"][0]["saved_phase"] == "CLEANED"


# ---------------------------------------------------------------------------
# T2: selection validation and request ordering
# ---------------------------------------------------------------------------


def test_t2_invalid_selections_have_zero_effects(tmp_path):
    repo = make_repo(tmp_path)
    specs = owned_specs("alpha", "beta")
    controller, ledger = make_controller(tmp_path, repo, specs)
    state = tmp_path / "state"
    for value in ("", [], ["alpha", ""], ["alpha", "bad!"], ["missing"], ["none"]):
        with pytest.raises(FixtureLifecycleError) as exc:
            controller.check(value)
        assert exc.value.code in {"FIXTURE_SELECTION_INVALID", "FIXTURE_CONFIG_INVALID"}
        assert ledger == []
        assert not state.exists()
    with pytest.raises(FixtureLifecycleError) as exc:
        controller.start(["alpha", "external"])
    assert exc.value.code == "FIXTURE_CONFIG_INVALID"
    assert not state.exists()


def test_t2_duplicate_ids_deduplicate_in_first_seen_order(tmp_path):
    repo = make_repo(tmp_path)
    specs = owned_specs("alpha", "beta")
    controller, ledger = make_controller(tmp_path, repo, specs)
    result = controller.check(" beta , alpha , beta ")
    operation = StandaloneStore(tmp_path / "state").read_operation(result.operation_id)
    assert operation["fixture_ids"] == ["beta", "alpha"]
    assert [call[1] for call in ledger if call[0] == "provision"] == ["beta", "alpha"]
    assert [call[1] for call in ledger if call[0] == "destroy"] == ["alpha", "beta"]
    assert result.status == "CHECKED"


# ---------------------------------------------------------------------------
# T3: ownership refusal and non-interference
# ---------------------------------------------------------------------------


def test_t3_check_only_stop_is_refused_without_destroy(tmp_path):
    repo = make_repo(tmp_path)
    specs = owned_specs("rustfs")
    controller, ledger = make_controller(tmp_path, repo, specs)
    controller.check(["rustfs"])
    destroys = len([call for call in ledger if call[0] == "destroy"])
    assert destroys == 1
    with pytest.raises(FixtureLifecycleError) as exc:
        controller.stop(["rustfs"])
    assert exc.value.code == "FIXTURE_OWNERSHIP_INVALID"
    assert len([call for call in ledger if call[0] == "destroy"]) == destroys


def test_t3_forged_workflow_external_and_altered_purpose_refused(tmp_path):
    repo = make_repo(tmp_path)
    specs = owned_specs("rustfs")
    controller, ledger = make_controller(tmp_path, repo, specs)
    result = controller.start(["rustfs"])
    state = tmp_path / "state"
    store = StandaloneStore(state)
    operation = store.read_operation(result.operation_id)
    instance_id = operation["instance_ids"][0]
    original_instance = store.read_instance(instance_id)
    original_operation = store.read_operation(result.operation_id)
    destroys = len([call for call in ledger if call[0] == "destroy"])
    assert destroys == 0

    def rewrite(record):
        with standalone_runner(state):
            store.write_instance(record)

    # Altered ownership (forged external claim on an operator start).
    forged = json.loads(json.dumps(original_instance))
    forged["ownership"] = "EXTERNAL"
    forged["context"]["ownership"] = "EXTERNAL"
    rewrite(forged)
    with pytest.raises(FixtureLifecycleError):
        controller.stop(["rustfs"])
    assert len([call for call in ledger if call[0] == "destroy"]) == destroys

    # Altered purpose (start evidence reinterpreted as check-only).
    forged = json.loads(json.dumps(original_instance))
    forged["purpose"] = PURPOSE_CHECK
    rewrite(forged)
    with pytest.raises(FixtureLifecycleError):
        controller.stop(["rustfs"])
    assert len([call for call in ledger if call[0] == "destroy"]) == destroys

    # Altered binding identity (swapped receipt/record pin).
    forged = json.loads(json.dumps(original_instance))
    forged["binding"]["instance_id"] = "f" * 32
    rewrite(forged)
    with pytest.raises(FixtureLifecycleError):
        controller.stop(["rustfs"])
    assert len([call for call in ledger if call[0] == "destroy"]) == destroys

    # A workflow schema record injected into standalone storage is never
    # interpreted as operator ownership.
    rewrite(original_instance)
    workflow_path = store.instance_path("a" * 32)
    store._ensure_root()
    workflow_path.write_text(json.dumps({
        "schema": "codegrinder.fixture.lifecycle/2",
        "operation_id": result.operation_id,
        "instance_id": "a" * 32,
        "fixture_id": "rustfs",
        "provider": "podman-compose",
        "ownership": "ATTEMPT",
        "purpose": "WORKFLOW",
    }), encoding="utf-8")
    workflow_path.chmod(0o600)
    with pytest.raises(FixtureLifecycleError) as exc:
        controller.stop(["rustfs"])
    assert exc.value.code == "FIXTURE_RECORD_INVALID"
    assert len([call for call in ledger if call[0] == "destroy"]) == destroys
    workflow_path.unlink()
    assert store.read_operation(result.operation_id) == original_operation


def test_t3_missing_lock_and_unsafe_roots_fail_closed(tmp_path):
    repo = make_repo(tmp_path)
    specs = owned_specs("rustfs")
    controller, ledger = make_controller(tmp_path, repo, specs)
    state = tmp_path / "state"
    store = StandaloneStore(state)
    operation = {
        "schema": STANDALONE_SCHEMA,
        "operation_id": "a" * 32,
        "purpose": PURPOSE_CHECK,
        "trusted_selection": repo.selection_record if hasattr(repo, "selection_record") else {
            "root": str(Path(os.path.realpath(repo.root))),
            "common_directory": str(repo.selection().common_directory),
            "commit": repo.selection().commit,
        },
        "fixture_ids": ["rustfs"],
        "instance_ids": ["b" * 32],
        "phase": "INTENT",
        "error": None,
        "cleanup": None,
    }
    with pytest.raises(FixtureLifecycleError) as exc:
        store.write_operation(operation)
    assert exc.value.code == "FIXTURE_LOCK_REQUIRED"
    assert not state.exists()

    nonprivate = tmp_path / "nonprivate"
    nonprivate.mkdir(mode=0o755)
    nonprivate.chmod(0o755)
    controller_bad, ledger_bad = make_controller(
        tmp_path, repo, specs, state=nonprivate,
    )
    with pytest.raises(FixtureLifecycleError) as exc:
        controller_bad.check(["rustfs"])
    assert exc.value.code == "FIXTURE_LOCK_REQUIRED"
    assert ledger_bad == []

    symlink_state = tmp_path / "symlink-state"
    symlink_state.mkdir(mode=0o700)
    symlink_state.chmod(0o700)
    target = tmp_path / "target-lock"
    target.write_text("not a lock", encoding="utf-8")
    (symlink_state / "runner.lock").symlink_to(target)
    controller_link, ledger_link = make_controller(
        tmp_path, repo, specs, state=symlink_state,
    )
    with pytest.raises(FixtureLifecycleError) as exc:
        controller_link.check(["rustfs"])
    assert exc.value.code == "FIXTURE_LOCK_REQUIRED"
    assert ledger_link == []
    assert target.read_text(encoding="utf-8") == "not a lock"


def test_t3_owned_provider_v3_receipt_labels_and_foreign_attachment(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    spec = spec_for("rustfs", export_prefix="RUSTFS_")
    fake = FakePodman()

    def command(*args: str, check: bool = True):
        result = fake.run(args, deadline=time.monotonic() + 30)
        stdout = result.stdout.decode("utf-8") if isinstance(result.stdout, bytes) else result.stdout
        stderr = result.stderr.decode("utf-8") if isinstance(result.stderr, bytes) else result.stderr
        if check and result.returncode != 0:
            raise subprocess.CalledProcessError(result.returncode, args, output=stdout, stderr=stderr)
        return subprocess.CompletedProcess(args, result.returncode, stdout, stderr)

    monkeypatch.setattr(fixture_podman, "probe_health", lambda *a, **k: None)
    monkeypatch.setattr(fixture_podman, "probe_s3_list", lambda *a, **k: None)
    monkeypatch.setattr(fixture_podman, "probe_s3_head_absent", lambda *a, **k: None)
    provider = PodmanComposeFixtureProvider(runner=fake)
    state = tmp_path / "state"
    port_counter = [37100]

    def ports(variables):
        values = list(range(port_counter[0], port_counter[0] + len(variables)))
        port_counter[0] += len(variables) + 2
        return values

    registry = FixtureRegistry({"podman-compose": provider}, v2_only={"podman-compose"})
    controller = StandaloneFixtureController(
        state_dir=state, repository=repo.root, base_branch="main",
        specs={"rustfs": spec}, registry=registry,
        allocator=TrustedBindingAllocator(ports),
        source_selector=lambda _repo, _branch: repo.selection(),
    )
    result = controller.start(["rustfs"])
    store = StandaloneStore(state)
    operation = store.read_operation(result.operation_id)
    record = store.read_instance(operation["instance_ids"][0])
    assert record["ownership"] == "OPERATOR"
    assert record["purpose"] == PURPOSE_START
    receipt_path = Path(record["context"]["private_directory"]) / "fixture-receipt.json"
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert receipt["version"] == 3
    assert receipt["purpose"] == PURPOSE_START
    assert receipt["ownership"] == "OPERATOR"
    volume = next(iter(fake.volumes.values()))
    assert volume["Labels"]["codegrinder.fixture.purpose"] == PURPOSE_START
    assert volume["Labels"]["codegrinder.fixture.ownership"] == "OPERATOR"

    # A foreign container attached to the owned network blocks cleanup.
    name = record["binding"]["container_name"]
    volume_name = record["binding"]["volume_name"]
    network_name = record["binding"]["network_name"]
    container_id = fake.containers[name].record["Id"]
    foreign_id = fake.add_foreign_container(
        "foreign-attached", network=network_name, volume=volume_name,
    )
    with pytest.raises(FixtureLifecycleError) as exc:
        controller.stop(["rustfs"])
    assert exc.value.code in {"FIXTURE_CLEANUP_UNCERTAIN", "FIXTURE_CLEANUP_INCOMPLETE"}
    assert fake.containers[name].record["Id"] == container_id
    assert fake.containers["foreign-attached"].record["Id"] == foreign_id
    assert network_name in fake.networks
    assert volume_name in fake.volumes
    saved = store.read_instance(record["instance_id"])
    assert saved["phase"] in {"CLEANUP_PENDING", "UNCERTAIN"}
    # No broad destruction or retry occurs while the foreign attachment makes
    # ownership uncertain; the foreign resource and owned identities survive.
    with pytest.raises(FixtureLifecycleError):
        controller.stop(["rustfs"])
    assert name in fake.containers
    assert network_name in fake.networks
    assert volume_name in fake.volumes
    assert "foreign-attached" in fake.containers


# ---------------------------------------------------------------------------
# T4: external probe-only and negative/cleanup outcomes
# ---------------------------------------------------------------------------


def test_t4_external_probe_only_positive_and_negative_controls(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    spec = external_probe_spec("probe")
    ambient = {
        "PROBE_ENDPOINT": "http://127.0.0.1:9",
        "PROBE_REGION": "us-east-1",
        "PROBE_ACCESS": "CG" + "a" * 32,
        "PROBE_SECRET": "s" * 64,
    }
    probes = []
    monkeypatch.setattr(
        "codegrinder.fixture_external.probe_s3_list",
        lambda *args, **kwargs: probes.append(("list", args)),
    )
    provider = ExternalFixtureProvider()
    controller, _ = make_controller(
        tmp_path, repo, {"probe": spec},
        providers={"external": provider}, ambient=ambient,
    )
    result = controller.check(["probe"])
    assert result.status == "CHECKED"
    assert len(probes) == 1 and probes[0][0] == "list"
    operation = StandaloneStore(tmp_path / "state").read_operation(result.operation_id)
    record = StandaloneStore(tmp_path / "state").read_instance(operation["instance_ids"][0])
    assert record["cleanup"]["disposition"] == "BORROWED_RELEASED"
    assert record["phase"] == "CLEANED"

    # Wrong credentials / malformed response / timeout preserve original safe
    # error and release the borrowed binding without destroying anything.
    for index, (error, expected) in enumerate([
        (FixtureLifecycleError("FIXTURE_READINESS_FAILED"), "FIXTURE_READINESS_FAILED"),
        (FixtureLifecycleError("FIXTURE_TIMEOUT"), "FIXTURE_TIMEOUT"),
    ]):
        ledger: list[tuple] = []
        external = FakeExternalProvider(ledger, ready_error=error)
        bad_controller, _ = make_controller(
            tmp_path, repo, {"probe": spec},
            providers={"external": external}, state=tmp_path / f"bad-{index}",
            ambient=ambient, prefix=f"bad-{index}",
        )
        with pytest.raises(FixtureLifecycleError) as exc:
            bad_controller.check(["probe"])
        assert exc.value.code == expected
        assert external.destroy_calls == 0
        store = StandaloneStore(tmp_path / f"bad-{index}")
        operation = store.read_operation(exc.value.operation_id)
        record = store.read_instance(operation["instance_ids"][0])
        assert operation["error"]["code"] == expected
        assert record["cleanup"]["disposition"] == "BORROWED_RELEASED"
        assert record["phase"] == "CLEANED"
    # Malformed response (extra export) is an export mismatch, not success.
    ledger: list[tuple] = []
    external = FakeExternalProvider(
        ledger, connection_override={"EXTRA_SECRET": "should-not-leak"},
    )
    bad_controller, _ = make_controller(
        tmp_path, repo, {"probe": spec},
        providers={"external": external}, state=tmp_path / "malformed",
        ambient=ambient, prefix="malformed",
    )
    with pytest.raises(FixtureLifecycleError) as exc:
        bad_controller.check(["probe"])
    assert exc.value.code == "FIXTURE_EXPORT_MISMATCH"
    assert external.destroy_calls == 0
    assert "should-not-leak" not in json.dumps(exc.value.describe())


def test_t4_owned_check_cleanup_failure_retains_original_and_cleanup_evidence(tmp_path):
    repo = make_repo(tmp_path)
    specs = owned_specs("rustfs")
    ledger: list[tuple] = []
    provider = FakeOwnedProvider(
        ledger,
        fail_ready={"rustfs": "FIXTURE_READINESS_FAILED"},
        fail_destroy={"rustfs": "FIXTURE_CLEANUP_FAILED"},
    )
    controller, _ = make_controller(
        tmp_path, repo, specs, providers={"podman-compose": provider},
    )
    with pytest.raises(FixtureLifecycleError) as exc:
        controller.check(["rustfs"])
    assert exc.value.code == "FIXTURE_READINESS_FAILED"
    store = StandaloneStore(tmp_path / "state")
    operation = store.read_operation(exc.value.operation_id)
    record = store.read_instance(operation["instance_ids"][0])
    assert operation["error"]["code"] == "FIXTURE_READINESS_FAILED"
    assert operation["phase"] == "CLEANUP_PENDING"
    assert record["phase"] == "CLEANUP_PENDING"
    assert record["error"]["code"] in {
        "FIXTURE_CLEANUP_FAILED", "FIXTURE_CLEANUP_UNCERTAIN",
    }
    assert record["instance_id"] in operation["cleanup"]["retained_instance_ids"]
    assert [call[0] for call in ledger].count("destroy") == 1


@pytest.mark.parametrize(
    "mutation",
    [
        lambda environment, context: environment.pop("OWNED_RUSTFS_ENDPOINT"),
        lambda environment, context: environment.__setitem__(
            "EXTRA_SECRET", SECRET,
        ),
        lambda environment, context: environment.__setitem__(
            "OWNED_RUSTFS_REGION", "",
        ),
    ],
    ids=["missing", "extra", "wrong"],
)
def test_t4_owned_check_export_mismatch_cleans_without_secret_leak(
    tmp_path, mutation,
):
    repo = make_repo(tmp_path)
    specs = owned_specs("rustfs")
    ledger: list[tuple] = []
    provider = FakeOwnedProvider(ledger, connection_mutation=mutation)
    controller, _ = make_controller(
        tmp_path, repo, specs, providers={"podman-compose": provider},
    )
    stdout, stderr = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        with pytest.raises(FixtureLifecycleError) as exc:
            controller.check(["rustfs"])
    assert exc.value.code == "FIXTURE_EXPORT_MISMATCH"
    assert len(provider.calls("await_ready")) == 1
    assert len(provider.calls("destroy")) == 1
    store = StandaloneStore(tmp_path / "state")
    operation = store.read_operation(exc.value.operation_id)
    record = store.read_instance(operation["instance_ids"][0])
    assert operation["phase"] == "CLEANED"
    assert operation["error"]["code"] == "FIXTURE_EXPORT_MISMATCH"
    assert record["phase"] == "CLEANED"
    assert record["cleanup"] == {
        "kind": "OWNED", "destroyed": True, "disposition": "DESTROYED",
    }
    assert provider.statuses[record["instance_id"]] is FixtureStatus.ABSENT
    surfaces = [
        json.dumps(operation),
        json.dumps(record),
        json.dumps(exc.value.describe()),
        format_internal_failure(
            exc.value, command="check", fixture_ids=["rustfs"],
            config_argument="grind.toml",
        ),
        stdout.getvalue(),
        stderr.getvalue(),
    ]
    for path in journal_files(tmp_path / "state"):
        surfaces.append(path.read_text(encoding="utf-8"))
    for surface in surfaces:
        assert SECRET not in surface


def test_t4_external_s3_bucket_check_never_administers_service(tmp_path):
    repo = make_repo(tmp_path)
    spec = external_bucket_spec("borrowed")
    ambient = {
        "B_ENDPOINT": "http://127.0.0.1:9",
        "B_REGION": "us-east-1",
        "B_ACCESS": "CG" + "a" * 32,
        "B_SECRET": "s" * 64,
    }
    ledger: list[tuple] = []
    external = FakeExternalProvider(ledger)
    controller, _ = make_controller(
        tmp_path, repo, {"borrowed": spec},
        providers={"external": external}, ambient=ambient,
    )
    result = controller.check(["borrowed"])
    operation = StandaloneStore(tmp_path / "state").read_operation(result.operation_id)
    record = StandaloneStore(tmp_path / "state").read_instance(operation["instance_ids"][0])
    assert record["namespace"] == "cg-" + record["instance_id"]
    assert external.destroy_calls == 0
    assert external.calls("destroy") == []


# ---------------------------------------------------------------------------
# T5: persistent start, restart, edited TOML, subset stop, repeat stop
# ---------------------------------------------------------------------------


def test_t5_start_restart_edit_subset_and_repeat_stop(tmp_path, monkeypatch):
    state_home = tmp_path / "state-home"
    monkeypatch.setenv("XDG_STATE_HOME", str(state_home))
    repo = make_repo(tmp_path)
    specs = owned_specs("alpha", "beta")
    controller, ledger = make_controller(tmp_path, repo, specs, prefix="standalone")
    started = controller.start(["alpha", "beta"])
    assert started.status == "STARTED"
    state = tmp_path / "standalone"
    store = StandaloneStore(state)
    operation = store.read_operation(started.operation_id)
    assert operation["phase"] == "READY"
    ids = {record["instance_id"]: record["fixture_id"]
           for record in (store.read_instance(i) for i in operation["instance_ids"])}
    provisioning = [call for call in ledger if call[0] == "provision"]
    assert [call[1] for call in provisioning] == ["alpha", "beta"]

    # Process restart + edited current declarations: saved pins are used for
    # inspection and stop; no workflow selection or state is consulted.
    edited = owned_specs("alpha", "beta", prefix="EDITED_")
    inspect_provider = FakeOwnedProvider([])
    inspect_provider.statuses.update({
        instance_id: FixtureStatus.READY for instance_id in operation["instance_ids"]
    })
    restarted, _ = make_controller(
        tmp_path, repo, edited,
        providers={"podman-compose": inspect_provider},
        state=state, prefix="unused",
    )
    status = restarted.status()
    assert {entry["saved_phase"] for entry in status["fixtures"]} == {"READY"}
    assert {entry["live_status"] for entry in status["fixtures"]} == {"READY"}
    # The inspect provider saw the original saved declarations, not the edit.
    for instance_id in operation["instance_ids"]:
        seen = inspect_provider.inspect_specs[instance_id]
        original = specs[ids[instance_id]]
        assert seen.settings == original.settings
        assert seen.exports == original.exports

    # Repeat start of an active logical fixture is refused before any effect.
    with pytest.raises(FixtureLifecycleError) as exc:
        restarted.start(["alpha"])
    assert exc.value.code == "FIXTURE_OPERATION_EXISTS"

    # Subset stop keeps the batch READY while beta remains active.
    stop_controller, stop_ledger = make_controller(
        tmp_path, repo, edited, state=state, prefix="unused",
    )
    stop_provider = stop_controller.registry._providers["podman-compose"]
    for instance_id, fixture_id in ids.items():
        stop_provider.statuses[instance_id] = FixtureStatus.READY
    stopped = stop_controller.stop(["alpha"])
    assert stopped.status == "STOPPED"
    alpha_id = next(i for i, f in ids.items() if f == "alpha")
    beta_id = next(i for i, f in ids.items() if f == "beta")
    assert stop_provider.calls("destroy") == [("alpha", alpha_id)]
    saved = store.read_operation(started.operation_id)
    assert saved["phase"] == "READY"
    assert store.read_instance(alpha_id)["phase"] == "CLEANED"
    assert store.read_instance(beta_id)["phase"] == "READY"
    assert stop_provider.statuses[beta_id] == FixtureStatus.READY

    # Repeat stop of a proven cleaned instance reports already stopped.
    repeats_before = len(stop_provider.calls("destroy"))
    repeat = stop_controller.stop(["alpha"])
    assert repeat.status == "ALREADY_STOPPED"
    assert len(stop_provider.calls("destroy")) == repeats_before

    # Stopping the remaining member completes the batch.
    stop_controller.stop(["beta"])
    saved = store.read_operation(started.operation_id)
    assert saved["phase"] == "CLEANED"
    assert all(
        store.read_instance(i)["phase"] == "CLEANED"
        for i in operation["instance_ids"]
    )
    # Stop used the saved original declarations even though the current
    # configuration was edited.
    assert stop_provider.inspect_specs[alpha_id].exports == specs["alpha"].exports
    assert stop_provider.inspect_specs[beta_id].exports == specs["beta"].exports
    assert not (tmp_path / "unused").exists()
    assert fixture_lifecycle.STANDALONE_SCHEMA == STANDALONE_SCHEMA


def test_t5_standalone_state_root_is_shared_across_worktrees(tmp_path, monkeypatch):
    state_home = tmp_path / "state-home"
    monkeypatch.setenv("XDG_STATE_HOME", str(state_home))
    repo = make_repo(tmp_path)
    worktree = tmp_path / "worktree"
    repo.git("worktree", "add", "-q", str(worktree), "-b", "fixture-worktree")
    first = standalone_state_directory(repo.root)
    second = standalone_state_directory(worktree)
    assert first == second
    assert first.parent == state_home / "codegrinder" / "standalone"
    assert len(first.name) == 20
    assert not first.exists()


# ---------------------------------------------------------------------------
# T6: failure, crash, reconciliation, missing and unsafe evidence
# ---------------------------------------------------------------------------


def test_t6_second_fixture_failure_cleans_only_new_owned_resources(tmp_path):
    repo = make_repo(tmp_path)
    specs = owned_specs("alpha", "beta")
    ledger: list[tuple] = []
    provider = FakeOwnedProvider(
        ledger, fail_provision={"beta": "FIXTURE_PROVISION_FAILED"},
    )
    unrelated_id = "f" * 32
    provider.statuses[unrelated_id] = FixtureStatus.READY
    controller, _ = make_controller(
        tmp_path, repo, specs, providers={"podman-compose": provider},
    )
    with pytest.raises(FixtureLifecycleError) as exc:
        controller.start(["alpha", "beta"])
    assert exc.value.code == "FIXTURE_PROVISION_FAILED"
    store = StandaloneStore(tmp_path / "state")
    operation = store.read_operation(exc.value.operation_id)
    assert operation["phase"] == "CLEANED"
    assert operation["error"]["code"] == "FIXTURE_PROVISION_FAILED"
    assert operation["cleanup"]["retained_instance_ids"] == []
    assert set(operation["cleanup"]["cleaned_instance_ids"]) == set(operation["instance_ids"])
    destroyed = [call for call in ledger if call[0] == "destroy"]
    # Only the newly provisioned alpha resource is destroyed; the failed beta
    # never acquired a handle and the unrelated resource is untouched.
    assert len(destroyed) == 1
    assert destroyed[0][1] == "alpha"
    assert provider.statuses[unrelated_id] == FixtureStatus.READY
    assert store.read_instance(unrelated_id) is None


def test_t6_incomplete_start_crash_reconciles_without_replaying_start(tmp_path):
    repo = make_repo(tmp_path)
    specs = owned_specs("alpha", "beta")
    ledger: list[tuple] = []
    provider = FakeOwnedProvider(ledger)
    controller, _ = make_controller(
        tmp_path, repo, specs, providers={"podman-compose": provider},
    )
    state = tmp_path / "state"
    store = controller.store
    original_write_operation = store.write_operation

    def crash_before_ready(record):
        if record.get("phase") == FixturePhase.READY.value:
            raise SimulatedCrash()
        original_write_operation(record)

    store.write_operation = crash_before_ready  # type: ignore[method-assign]
    with pytest.raises(SimulatedCrash):
        controller.start(["alpha", "beta"])
    del store.write_operation
    operations = [path for path in store.operation_paths()]
    assert len(operations) == 1
    operation = store.read_operation(json.loads(operations[0].read_text())["operation_id"])
    assert operation["phase"] == "INTENT"
    records = [store.read_instance(i) for i in operation["instance_ids"]]
    assert [record["phase"] for record in records] == ["READY", "READY"]

    # Reconciliation uses saved pins and fresh inspection; it never replays a
    # provision/start callback.
    provision_before = len([call for call in ledger if call[0] == "provision"])
    reconcile_provider = FakeOwnedProvider([])
    reconcile_provider.statuses = dict(provider.statuses)
    reconcile_controller, _ = make_controller(
        tmp_path, repo, specs, providers={"podman-compose": reconcile_provider},
        state=state,
    )
    results = reconcile_controller.reconcile()
    assert results and all(result.cleaned for result in results)
    assert len([call for call in ledger if call[0] == "provision"]) == provision_before
    assert reconcile_provider.calls("provision") == []
    assert sorted(call[0] for call in reconcile_provider.calls("destroy")) == ["alpha", "beta"]
    cleaned = store.read_operation(operation["operation_id"])
    assert cleaned["phase"] == "CLEANED"


def test_t6_persistent_ready_start_survives_reconciliation(tmp_path):
    repo = make_repo(tmp_path)
    specs = owned_specs("alpha")
    controller, ledger = make_controller(tmp_path, repo, specs)
    started = controller.start(["alpha"])
    state = tmp_path / "state"
    reconcile_provider = FakeOwnedProvider([])
    store = StandaloneStore(state)
    operation = store.read_operation(started.operation_id)
    reconcile_provider.statuses[operation["instance_ids"][0]] = FixtureStatus.READY
    reconcile_controller, _ = make_controller(
        tmp_path, repo, specs, providers={"podman-compose": reconcile_provider},
        state=state,
    )
    results = reconcile_controller.reconcile()
    assert all(result.cleaned or result.active for result in results)
    assert reconcile_provider.calls("destroy") == []
    assert store.read_operation(started.operation_id)["phase"] == "READY"
    assert reconcile_provider.statuses[operation["instance_ids"][0]] == FixtureStatus.READY


def test_t6_interrupted_cleanup_retry_removes_only_proven_resources(tmp_path):
    repo = make_repo(tmp_path)
    specs = owned_specs("alpha")
    controller, ledger = make_controller(tmp_path, repo, specs)
    started = controller.start(["alpha"])
    state = tmp_path / "state"
    store = StandaloneStore(state)
    operation = store.read_operation(started.operation_id)
    instance_id = operation["instance_ids"][0]
    fail_provider = FakeOwnedProvider(
        [], fail_destroy={"alpha": "FIXTURE_CLEANUP_FAILED"},
    )
    fail_provider.statuses[instance_id] = FixtureStatus.READY
    fail_controller, _ = make_controller(
        tmp_path, repo, specs, providers={"podman-compose": fail_provider},
        state=state,
    )
    with pytest.raises(FixtureLifecycleError) as exc:
        fail_controller.stop(["alpha"])
    assert exc.value.code == "FIXTURE_CLEANUP_FAILED"
    saved = store.read_instance(instance_id)
    assert saved["phase"] == "CLEANUP_PENDING"
    assert store.read_operation(started.operation_id)["phase"] == "CLEANUP_PENDING"

    retry_provider = FakeOwnedProvider([])
    retry_provider.statuses[instance_id] = FixtureStatus.READY
    retry_controller, _ = make_controller(
        tmp_path, repo, specs, providers={"podman-compose": retry_provider},
        state=state,
    )
    result = retry_controller.stop(["alpha"])
    assert result.status == "STOPPED"
    assert retry_provider.calls("destroy") == [("alpha", instance_id)]
    assert retry_provider.statuses[instance_id] == FixtureStatus.ABSENT
    assert store.read_instance(instance_id)["phase"] == "CLEANED"
    assert store.read_operation(started.operation_id)["phase"] == "CLEANED"


def test_t6_missing_record_and_corrupt_symlink_never_admit_destroy(tmp_path):
    repo = make_repo(tmp_path)
    specs = owned_specs("alpha")
    controller, ledger = make_controller(tmp_path, repo, specs)
    state = tmp_path / "state"
    with pytest.raises(FixtureLifecycleError) as exc:
        controller.stop(["alpha"])
    assert exc.value.code == "FIXTURE_OPERATION_NOT_FOUND"
    assert not state.exists()
    assert ledger == []

    # Corrupt/displaced record evidence is refused before any provider effect.
    started = controller.start(["alpha"])
    store = StandaloneStore(state)
    operation = store.read_operation(started.operation_id)
    instance_id = operation["instance_ids"][0]
    path = store.instance_path(instance_id)
    target = tmp_path / "elsewhere.json"
    target.write_bytes(path.read_bytes())
    target.chmod(0o600)
    path.unlink()
    path.symlink_to(target)
    destroys_before = len([call for call in ledger if call[0] == "destroy"])
    with pytest.raises(FixtureLifecycleError) as exc:
        controller.stop(["alpha"])
    assert exc.value.code == "FIXTURE_RECORD_INVALID"
    assert len([call for call in ledger if call[0] == "destroy"]) == destroys_before


def test_t6_uncertain_provider_retains_records_and_refuses_admission(tmp_path):
    repo = make_repo(tmp_path)
    specs = owned_specs("alpha")
    controller, ledger = make_controller(tmp_path, repo, specs)
    started = controller.start(["alpha"])
    state = tmp_path / "state"
    store = StandaloneStore(state)
    operation = store.read_operation(started.operation_id)
    instance_id = operation["instance_ids"][0]
    unknown_provider = FakeOwnedProvider([])
    unknown_provider.statuses[instance_id] = FixtureStatus.READY
    unknown_provider.inspect_override[instance_id] = FixtureStatus.UNKNOWN
    unknown_controller, _ = make_controller(
        tmp_path, repo, specs, providers={"podman-compose": unknown_provider},
        state=state,
    )
    with pytest.raises(FixtureLifecycleError) as exc:
        unknown_controller.stop(["alpha"])
    assert exc.value.code == "FIXTURE_CLEANUP_UNCERTAIN"
    assert unknown_provider.calls("destroy") == []
    saved = store.read_instance(instance_id)
    assert saved["phase"] == "UNCERTAIN"
    assert store.read_operation(started.operation_id)["phase"] == "UNCERTAIN"
    # An uncertain record blocks a fresh start before any provision effect.
    fresh_provider = FakeOwnedProvider([])
    fresh_controller, _ = make_controller(
        tmp_path, repo, specs, providers={"podman-compose": fresh_provider},
        state=state,
    )
    with pytest.raises(FixtureLifecycleError) as exc:
        fresh_controller.start(["alpha"])
    assert exc.value.code == "FIXTURE_RECOVERY_REQUIRED"
    assert fresh_provider.calls("provision") == []


# ---------------------------------------------------------------------------
# T7: secret redaction
# ---------------------------------------------------------------------------


def test_t7_secrets_never_enter_journal_status_or_diagnostics(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    spec = external_probe_spec("probe")
    ambient = {
        "PROBE_ENDPOINT": "http://127.0.0.1:9",
        "PROBE_REGION": "us-east-1",
        "PROBE_ACCESS": "CG" + "a" * 32,
        "PROBE_SECRET": SECRET,
    }
    ledger: list[tuple] = []
    external = FakeExternalProvider(ledger)
    controller, _ = make_controller(
        tmp_path, repo, {"probe": spec},
        providers={"external": external}, ambient=ambient,
    )
    stdout, stderr = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        result = controller.check(["probe"])
        status = controller.status()
        rendered = render_status(status)
    failure = format_internal_failure(
        FixtureLifecycleError("FIXTURE_READINESS_FAILED: " + SECRET),
        command="stop", fixture_ids=["probe"], config_argument="cfg with space.toml",
    )
    surfaces = [
        json.dumps(result.as_record()),
        json.dumps(status),
        rendered,
        failure,
        stdout.getvalue(),
        stderr.getvalue(),
    ]
    for path in journal_files(tmp_path / "state"):
        surfaces.append(path.read_text(encoding="utf-8"))
    for surface in surfaces:
        assert SECRET not in surface
    assert "grind fixtures stop probe --conf" in failure
    assert "pending public admission" not in failure
    assert "cfg with space.toml" in failure

    # Provider exception text containing a secret is never echoed either.
    failing_ledger: list[tuple] = []
    failing = FakeExternalProvider(
        failing_ledger, ready_error=RuntimeError(SECRET),
    )
    fail_controller, _ = make_controller(
        tmp_path, repo, {"probe": spec},
        providers={"external": failing}, state=tmp_path / "fail-state",
        ambient=ambient, prefix="fail-state",
    )
    with pytest.raises(FixtureLifecycleError) as exc:
        fail_controller.check(["probe"])
    assert SECRET not in exc.value.describe()
    assert exc.value.code == "FIXTURE_READINESS_FAILED"


# ---------------------------------------------------------------------------
# Decoder and dispatcher boundaries
# ---------------------------------------------------------------------------


def test_decoders_reject_v1_workflow_extra_fields_and_reordered_instances(tmp_path):
    repo = make_repo(tmp_path)
    specs = owned_specs("alpha")
    controller, _ = make_controller(tmp_path, repo, specs)
    started = controller.start(["alpha"])
    store = StandaloneStore(tmp_path / "state")
    operation = store.read_operation(started.operation_id)
    record = store.read_instance(operation["instance_ids"][0])
    assert decode_standalone_operation(operation) == operation
    pinned = decode_standalone_instance(record, store=store, operation=operation)
    assert pinned.spec.fixture_id == "alpha"

    malformed_operation = dict(operation)
    malformed_operation["schema"] = "codegrinder.fixture.lifecycle/2"
    with pytest.raises(FixtureLifecycleError):
        decode_standalone_operation(malformed_operation)
    malformed_operation = dict(operation, extra=True)
    with pytest.raises(FixtureLifecycleError):
        decode_standalone_operation(malformed_operation)
    malformed_record = dict(record, extra=True)
    with pytest.raises(FixtureLifecycleError):
        decode_standalone_instance(malformed_record, operation=operation)
    swapped = json.loads(json.dumps(record))
    swapped["sequence"] = 1
    with pytest.raises(FixtureLifecycleError):
        validate_standalone_fixture_set(operation, [swapped], store=store)
    assert dispatch_standalone_command(
        "status", controller=controller,
    )["fixtures"][0]["fixture_id"] == "alpha"
    assert render_fixture_list(specs) == "alpha\tpodman-compose\n"

def test_t1_cli_help_and_status_invalid_evidence(tmp_path, monkeypatch):
    for args, expected in (
        (["fixtures", "--help"], ("list", "check", "start", "stop", "status")),
        (["fixtures", "list", "--help"], ("--conf",)),
        (["fixtures", "check", "--help"], ("IDS", "--conf")),
    ):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            with pytest.raises(SystemExit) as exc:
                cli.parser().parse_args(args)
        assert exc.value.code == 0
        for item in expected:
            assert item in out.getvalue()

    # Symlink root and malformed journal are displayed as invalid without any
    # provider inspection or state creation.
    state_home = tmp_path / "state-home"
    monkeypatch.setenv("XDG_STATE_HOME", str(state_home))
    repo = make_repo(tmp_path)
    real_state = tmp_path / "real-state"
    real_state.mkdir(mode=0o700)
    real_state.chmod(0o700)
    link_state = tmp_path / "link-state"
    link_state.symlink_to(real_state)
    ledger: list[tuple] = []
    controller, _ = make_controller(
        tmp_path, repo, owned_specs("alpha"),
        providers={"podman-compose": FakeOwnedProvider(ledger)},
        state=link_state,
    )
    result = controller.status()
    assert result["fixtures"][0]["error_code"] == "FIXTURE_RECORD_INVALID"
    assert ledger == []

    corrupt_state = tmp_path / "corrupt-state"
    corrupt_store = StandaloneStore(corrupt_state)
    with standalone_runner(corrupt_state):
        corrupt_store.write_operation({
            "schema": STANDALONE_SCHEMA,
            "operation_id": "a" * 32,
            "purpose": PURPOSE_CHECK,
            "trusted_selection": {
                "root": str(Path(os.path.realpath(repo.root))),
                "common_directory": str(repo.selection().common_directory),
                "commit": repo.selection().commit,
            },
            "fixture_ids": ["alpha"],
            "instance_ids": ["b" * 32],
            "phase": "INTENT",
            "error": None,
            "cleanup": None,
            "extra": True,
        })
    provider = FakeOwnedProvider([])
    corrupt_controller, _ = make_controller(
        tmp_path, repo, owned_specs("alpha"),
        providers={"podman-compose": provider}, state=corrupt_state,
    )
    status = corrupt_controller.status()
    assert status["fixtures"][0]["error_code"] == "FIXTURE_RECORD_INVALID"
    assert provider.calls("inspect") == []


def test_t2_decoder_strict_shapes(tmp_path):
    repo = make_repo(tmp_path)
    controller, _ = make_controller(tmp_path, repo, owned_specs("alpha"))
    started = controller.start(["alpha"])
    store = StandaloneStore(tmp_path / "state")
    operation = store.read_operation(started.operation_id)
    record = store.read_instance(operation["instance_ids"][0])
    bad_operations = []
    for mutate in (
        lambda value: value.pop("purpose"),
        lambda value: value.__setitem__("purpose", "WORKFLOW"),
        lambda value: value.__setitem__("operation_id", "bad id"),
        lambda value: value.__setitem__("fixture_ids", []),
        lambda value: value.__setitem__("fixture_ids", ["alpha", "alpha"]),
        lambda value: value.__setitem__("fixture_ids", ["Bad"]),
        lambda value: value.__setitem__("instance_ids", []),
        lambda value: value.__setitem__("instance_ids", ["short"]),
        lambda value: value.__setitem__("phase", "PROVISIONING"),
        lambda value: value.__setitem__("error", {"code": "SECRET", "phase": "INTENT"}),
        lambda value: value.__setitem__("cleanup", {"cleaned_instance_ids": [], "retained_instance_ids": []}),
        lambda value: value.__setitem__("schema", "codegrinder.fixture.lifecycle/2"),
    ):
        candidate = json.loads(json.dumps(operation))
        mutate(candidate)
        bad_operations.append(candidate)
    for candidate in bad_operations:
        with pytest.raises(FixtureLifecycleError):
            decode_standalone_operation(candidate)
    bad_records = []
    for mutate in (
        lambda value: value.pop("handle"),
        lambda value: value.__setitem__("schema", "codegrinder.fixture.lifecycle/2"),
        lambda value: value.__setitem__("sequence", 1),
        lambda value: value.__setitem__("provider", "unknown"),
        lambda value: value.__setitem__("ownership", "ATTEMPT"),
        lambda value: value.__setitem__("purpose", "WORKFLOW"),
        lambda value: value.__setitem__("spec_sha256", "0" * 64),
        lambda value: value.__setitem__("binding_digest", "0" * 64),
        lambda value: value.__setitem__("isolation", {"mode": "probe-only"}),
        lambda value: value.__setitem__("phase", "ACTIVE"),
        lambda value: value.__setitem__("cleanup", {"kind": "OWNED", "destroyed": False, "disposition": "ABSENT"}),
        lambda value: value["context"].__setitem__("private_directory", "/tmp/elsewhere"),
        lambda value: value["spec"].__setitem__("extra", True),
    ):
        candidate = json.loads(json.dumps(record))
        mutate(candidate)
        bad_records.append(candidate)
    for candidate in bad_records:
        with pytest.raises(FixtureLifecycleError):
            decode_standalone_instance(candidate, store=store, operation=operation)
    # Duplicate host ports across an operation are rejected once bindings are
    # internally consistent.
    second = json.loads(json.dumps(record))
    second["instance_id"] = "c" * 32
    second["sequence"] = 1
    second["context"]["instance_id"] = "c" * 32
    second["context"]["private_directory"] = str(store.private / ("c" * 32))
    binding = json.loads(json.dumps(second["binding"]))
    binding["instance_id"] = "c" * 32
    binding["network_name"] = second["binding"]["network_name"] + "-c"
    binding["volume_name"] = second["binding"]["volume_name"] + "-c"
    binding["container_name"] = second["binding"]["container_name"] + "-c"
    binding["topology_digest"] = second["topology_digest"]
    second["binding"] = binding
    second["binding_digest"] = canonical_digest(binding)
    dup_operation = json.loads(json.dumps(operation))
    dup_operation["fixture_ids"] = ["alpha", "beta"]
    dup_operation["instance_ids"] = [record["instance_id"], second["instance_id"]]
    with pytest.raises(FixtureLifecycleError):
        validate_standalone_fixture_set(dup_operation, [record, second], store=store)


def test_t5_from_configuration_and_internal_dispatcher(tmp_path):
    repo = make_repo(tmp_path)
    specs = owned_specs("alpha")
    roadmap = tmp_path / "roadmap.md"
    roadmap.write_text(
        "\n".join([
            "# Standalone roadmap",
            "",
            "version: 2",
            "roadmap-revision: v1",
            "base-branch: main",
            "command-timeout-seconds: 60",
            "merge-mode: manual",
            "required-checks:",
            "- tests",
            "",
            "## P1: Standalone",
            "",
            "### Goal",
            "Standalone.",
            "",
            "### Dependencies",
            "- none",
            "",
            "### Acceptance",
            "- Standalone.",
            "",
            "### Allowed Paths",
            "- src/**",
            "",
            "### Checks",
            "- pytest",
            "",
        ]),
        encoding="utf-8",
    )
    configuration = types.SimpleNamespace(fixtures=specs, roadmap_path=roadmap)
    ledger: list[tuple] = []
    controller = StandaloneFixtureController.from_configuration(
        configuration,
        repository=repo.root,
        roadmap_path=roadmap,
        state_dir=tmp_path / "state",
        registry=FixtureRegistry(
            {"podman-compose": FakeOwnedProvider(ledger)},
            v2_only={"podman-compose"},
        ),
        allocator=TrustedBindingAllocator(lambda variables: list(range(38000, 38000 + len(variables)))),
        source_selector=lambda _root, _branch: repo.selection(),
    )
    assert controller.base_branch == "main"
    out = io.StringIO()
    assert run_internal_fixtures(
        ["fixtures", "list"], controller=controller, stdout=out,
    ) == 0
    assert out.getvalue() == "alpha\tpodman-compose\n"
    out = io.StringIO()
    assert run_internal_fixtures(
        ["fixtures", "check", "alpha"], controller=controller, stdout=out,
    ) == 0
    assert "STATUS: CHECKED" in out.getvalue()
    out = io.StringIO()
    assert run_internal_fixtures(
        ["fixtures", "status"], controller=controller, stdout=out,
    ) == 0
    assert "live=" in out.getvalue()
    err = io.StringIO()
    assert run_internal_fixtures(
        ["fixtures", "check", "bad!"], controller=controller, stderr=err,
    ) == 2
    assert "FIXTURE_SELECTION_INVALID" in err.getvalue()
    assert "pending public admission" not in err.getvalue()
    err = io.StringIO()
    assert run_internal_fixtures(
        ["fixtures", "stop", "missing", "--conf", "cfg with space.toml"],
        controller=controller, stderr=err,
    ) == 2
    assert "FIXTURE_OPERATION_NOT_FOUND" in err.getvalue()
    assert "grind fixtures stop missing --conf" in err.getvalue()
    assert "cfg with space.toml" in err.getvalue()
    # Unsupported command and malformed roadmap are rejected safely.
    with pytest.raises(FixtureLifecycleError):
        StandaloneFixtureController.from_configuration(
            types.SimpleNamespace(fixtures=specs, roadmap_path=tmp_path / "missing.md"),
            repository=repo.root,
        )
    with pytest.raises(FixtureLifecycleError):
        dispatch_standalone_command("unknown", controller=controller)
    with pytest.raises(FixtureLifecycleError):
        render_fixture_list({"alpha": object()})
    failure = format_internal_failure(
        RuntimeError("raw provider output " + SECRET),
        command="check", fixture_ids=["bad id"], config_argument=None,
    )
    assert SECRET not in failure
    assert "grind fixtures status" in failure
    assert "--conf" not in failure
    assert render_status({"fixtures": []}) == (
        "Fixture standalone status (read-only; saved and live status are distinct):\n"
        "  No standalone fixture records.\n"
    )


def test_t10_internal_status_renderer_exposes_operation_and_cleanup_fields(tmp_path):
    repo = make_repo(tmp_path)
    specs = owned_specs("alpha")
    state = tmp_path / "render-state"
    controller, _ = make_controller(
        tmp_path, repo, specs, providers={"podman-compose": FakeOwnedProvider([])}, state=state,
    )
    started = controller.start(["alpha"])
    controller.stop(["alpha"])
    store = StandaloneStore(state)
    operation = store.read_operation(started.operation_id)
    instance_id = operation["instance_ids"][0]
    provider = FakeOwnedProvider([])
    provider.statuses[instance_id] = FixtureStatus.ABSENT
    (state / "runner.lock").unlink(missing_ok=True)
    before = _state_tree_snapshot(state)
    status_controller, _ = make_controller(
        tmp_path, repo, specs, providers={"podman-compose": provider}, state=state,
    )
    status = status_controller.status()
    assert _state_tree_snapshot(state) == before
    assert provider.calls("inspect") == [("alpha", instance_id)]
    entry = status["fixtures"][0]
    assert entry["purpose"] == PURPOSE_START
    assert entry["saved_phase"] == FixturePhase.CLEANED.value
    assert entry["operation_phase"] == FixturePhase.CLEANED.value
    assert entry["ownership"] == "OPERATOR"
    assert entry["cleanup"] == {"destroyed": True, "disposition": "DESTROYED"}
    rendered = render_status(status)
    for fragment in (
        "fixture=alpha", "provider=podman-compose",
        f"operation={started.operation_id}", f"instance={instance_id}",
        "ownership=OPERATOR", f"purpose={PURPOSE_START}",
        "phase=CLEANED", "saved_phase=CLEANED", "operation_phase=CLEANED",
        "live=ABSENT", "cleanup=DESTROYED",
    ):
        assert fragment in rendered
    assert SECRET not in rendered
    # Public parser/help remains available; runtime status is read-only.
    help_output = io.StringIO()
    with pytest.raises(SystemExit) as raised, contextlib.redirect_stdout(help_output):
        cli.parser().parse_args(["fixtures", "status", "--help"])
    assert raised.value.code == 0
    assert "status" in help_output.getvalue()


def test_t6_crash_boundaries_and_unproven_scratch(tmp_path):
    repo = make_repo(tmp_path)
    specs = owned_specs("alpha")

    # Crash after the provider handle is durably recorded but before readiness.
    ledger: list[tuple] = []
    provider = FakeOwnedProvider(ledger)
    controller, _ = make_controller(
        tmp_path, repo, specs, providers={"podman-compose": provider},
        state=tmp_path / "crash-handle",
    )
    store = controller.store
    original_write = store.write_instance

    def crash_provisioned(record):
        original_write(record)
        if record.get("phase") == FixturePhase.PROVISIONED.value and record.get("handle"):
            raise SimulatedCrash()

    store.write_instance = crash_provisioned  # type: ignore[method-assign]
    with pytest.raises(SimulatedCrash):
        controller.start(["alpha"])
    del store.write_instance
    reconcile_provider = FakeOwnedProvider([])
    reconcile_provider.statuses = dict(provider.statuses)
    reconcile_provider.statuses[store.read_operation(
        store.operation_paths()[0].stem and json.loads(
            store.operation_paths()[0].read_text()
        )["operation_id"]
    )["instance_ids"][0]] = FixtureStatus.PROVISIONING
    reconcile_controller, _ = make_controller(
        tmp_path, repo, specs, providers={"podman-compose": reconcile_provider},
        state=tmp_path / "crash-handle",
    )
    results = reconcile_controller.reconcile()
    assert results and results[0].cleaned
    assert reconcile_provider.calls("destroy")

    # Crash after the last instance CLEANED write but before the operation
    # CLEANED update: reconciliation finishes the operation without destroy.
    provider2 = FakeOwnedProvider([])
    controller2, _ = make_controller(
        tmp_path, repo, specs, providers={"podman-compose": provider2},
        state=tmp_path / "crash-stop",
    )
    started = controller2.start(["alpha"])
    store2 = controller2.store
    operation2 = store2.read_operation(started.operation_id)
    instance_id = operation2["instance_ids"][0]
    original_write2 = store2.write_instance

    def crash_cleaned(record):
        original_write2(record)
        if record.get("phase") == FixturePhase.CLEANED.value:
            raise SimulatedCrash()

    store2.write_instance = crash_cleaned  # type: ignore[method-assign]
    with pytest.raises(SimulatedCrash):
        controller2.stop(["alpha"])
    del store2.write_instance
    assert store2.read_instance(instance_id)["phase"] == "CLEANED"
    assert store2.read_operation(started.operation_id)["phase"] == "READY"
    provider3 = FakeOwnedProvider([])
    provider3.statuses[instance_id] = FixtureStatus.ABSENT
    controller3, _ = make_controller(
        tmp_path, repo, specs, providers={"podman-compose": provider3},
        state=tmp_path / "crash-stop",
    )
    results = controller3.reconcile()
    assert any(result.cleaned for result in results)
    assert provider3.calls("destroy") == []
    assert store2.read_operation(started.operation_id)["phase"] == "CLEANED"

    # Corrupt scratch marker evidence is never adopted or destroyed.
    provider4 = FakeOwnedProvider([])
    controller4, _ = make_controller(
        tmp_path, repo, specs, providers={"podman-compose": provider4},
        state=tmp_path / "unproven",
    )
    started4 = controller4.start(["alpha"])
    store4 = controller4.store
    record4 = store4.read_instance(
        store4.read_operation(started4.operation_id)["instance_ids"][0]
    )
    marker = Path(record4["context"]["private_directory"]) / ".codegrinder-owner"
    marker.write_text("{}", encoding="utf-8")
    marker.chmod(0o600)
    with pytest.raises(FixtureLifecycleError) as exc:
        controller4.stop(["alpha"])
    assert exc.value.code == "FIXTURE_RECORD_INVALID"
    assert provider4.calls("destroy") == []

    # Missing original snapshot refuses destructive cleanup.
    provider5 = FakeOwnedProvider([])
    controller5, _ = make_controller(
        tmp_path, repo, specs, providers={"podman-compose": provider5},
        state=tmp_path / "missing-snapshot",
    )
    started5 = controller5.start(["alpha"])
    store5 = controller5.store
    record5 = store5.read_instance(
        store5.read_operation(started5.operation_id)["instance_ids"][0]
    )
    snapshot = Path(record5["context"]["private_directory"]) / record5["snapshot"]["name"]
    snapshot.unlink()
    with pytest.raises(FixtureLifecycleError):
        controller5.stop(["alpha"])
    assert provider5.calls("destroy") == []
    saved5 = store5.read_instance(record5["instance_id"])
    assert saved5["phase"] == FixturePhase.CLEANUP_PENDING.value
    assert store5.read_operation(started5.operation_id)["phase"] == "CLEANUP_PENDING"

def test_t3_provider_v3_operator_receipt_and_workflow_refusal(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    spec = spec_for("rustfs", export_prefix="RUSTFS_")
    fake = FakePodman()
    monkeypatch.setattr(fixture_podman, "probe_health", lambda *a, **k: None)
    monkeypatch.setattr(fixture_podman, "probe_s3_list", lambda *a, **k: None)
    monkeypatch.setattr(fixture_podman, "probe_s3_head_absent", lambda *a, **k: None)
    workflow_context = make_context(repo, tmp_path / "operator-scratch")[1]
    operator_context = dataclasses.replace(
        workflow_context,
        ownership=FixtureOwnership.OPERATOR,
        purpose=PURPOSE_START,
    )
    provider = PodmanComposeFixtureProvider(runner=fake)
    handle = provider.provision(spec, operator_context)
    assert handle.ownership is FixtureOwnership.OPERATOR
    receipt_path = operator_context.private_directory / "fixture-receipt.json"
    original_receipt = receipt_path.read_bytes()
    receipt = json.loads(original_receipt)
    assert receipt["version"] == 3
    assert receipt["purpose"] == PURPOSE_START
    assert receipt["ownership"] == "OPERATOR"
    labels = fake.volumes[operator_context.binding["volume_name"]]["Labels"]
    assert labels["codegrinder.fixture.purpose"] == PURPOSE_START
    assert labels["codegrinder.fixture.ownership"] == "OPERATOR"

    before = len(fake.calls)
    assert provider.inspect(spec, workflow_context) is FixtureStatus.UNKNOWN
    with pytest.raises(FixtureLifecycleError) as exc:
        provider.destroy(spec, workflow_context)
    assert exc.value.code == "FIXTURE_CLEANUP_UNCERTAIN"
    assert not any(
        call[:2] in (("container", "rm"), ("network", "rm"), ("volume", "rm"))
        for call in fake.calls[before:]
    )

    tampered = json.loads(original_receipt)
    tampered["version"] = 2
    tampered.pop("purpose")
    tampered.pop("ownership")
    receipt_path.write_text(json.dumps(tampered), encoding="utf-8")
    receipt_path.chmod(0o600)
    before = len(fake.calls)
    assert provider.inspect(spec, operator_context) is FixtureStatus.UNKNOWN
    with pytest.raises(FixtureLifecycleError) as exc:
        provider.destroy(spec, operator_context)
    assert exc.value.code == "FIXTURE_CLEANUP_UNCERTAIN"
    assert not any(
        call[:2] in (("container", "rm"), ("network", "rm"), ("volume", "rm"))
        for call in fake.calls[before:]
    )
    receipt_path.write_bytes(original_receipt)
    receipt_path.chmod(0o600)
    provider.destroy(spec, operator_context)
    assert provider.inspect(spec, operator_context) is FixtureStatus.ABSENT
    assert fake.calls[-1][:2] == ("volume", "exists") or any(
        call[:2] == ("volume", "rm") for call in fake.calls
    )


def test_t8_host_gate_registers_standalone_cases():
    root = Path(__file__).resolve().parents[1]
    script = (root / "scripts" / "qualify-fixtures-e2e.sh").read_text(encoding="utf-8")
    module = (root / "tests" / "test_fixture_verify_e2e.py").read_text(encoding="utf-8")
    for name in (
        "test_s15_standalone_owned_check_and_cleanup",
        "test_s16_standalone_start_status_restart_stop",
        "test_s17_standalone_multi_failure_and_recovery",
        "test_s18_standalone_workflow_noninterference",
        "test_s19_standalone_external_probe_only",
        "test_s20_standalone_crash_and_foreign_refusal",
    ):
        assert f"tests/test_fixture_verify_e2e.py::{name}" in script
        assert f"def {name}(" in module
        assert f'"{name}"' in module
    for inherited in ("test_e1_", "test_e7_", "test_h8_", "test_h14_"):
        assert inherited in script

def test_t2_declaration_source_and_ambient_preflight_failures(tmp_path):
    repo = make_repo(tmp_path)
    owned = owned_specs("alpha")
    external = external_probe_spec("probe")
    state = tmp_path / "preflight-state"

    def controller(specs, providers, *, repository=repo.root, ambient=None, source=None):
        return StandaloneFixtureController(
            state_dir=state,
            repository=repository,
            base_branch="main",
            specs=specs,
            registry=FixtureRegistry(providers, v2_only=set(providers)),
            allocator=TrustedBindingAllocator(
                lambda variables: list(range(39000, 39000 + len(variables)))
            ),
            source_selector=source or (lambda _root, _branch: repo.selection()),
            ambient=ambient,
        )

    ledger: list[tuple] = []
    providers = {
        "podman-compose": FakeOwnedProvider(ledger),
        "external": FakeExternalProvider(ledger),
    }
    external_controller = controller({"alpha": owned["alpha"], "probe": external}, providers)
    with pytest.raises(FixtureLifecycleError) as exc:
        external_controller.start(["probe"])
    assert exc.value.code == "FIXTURE_CONFIG_INVALID"
    assert ledger == [] and not state.exists()

    legacy = parse_fixture_specs({"legacy": {
        "provider": "external",
        "settings": {"environment": ["LEGACY_URL"]},
        "readiness": {"type": "http", "endpoint": "${env.LEGACY_URL}"},
    }})["legacy"]
    legacy_controller = controller({"legacy": legacy}, providers)
    with pytest.raises(FixtureLifecycleError) as exc:
        legacy_controller.check(["legacy"])
    assert exc.value.code == "FIXTURE_CONFIG_INVALID"
    assert ledger == [] and not state.exists()

    collision_specs = {
        "alpha": spec_for("alpha", export_prefix="SAME_"),
        "beta": spec_for("beta", export_prefix="SAME_"),
    }
    collision_controller = controller(collision_specs, providers)
    with pytest.raises(FixtureLifecycleError) as exc:
        collision_controller.check(["alpha", "beta"])
    assert exc.value.code == "FIXTURE_CONFIG_INVALID"
    assert ledger == [] and not state.exists()

    missing_provider = controller(owned, {})
    with pytest.raises(FixtureLifecycleError) as exc:
        missing_provider.check(["alpha"])
    assert exc.value.code == "FIXTURE_PROVIDER_UNAVAILABLE"
    assert not state.exists()

    source_failed = controller(
        owned, providers,
        source=lambda _root, _branch: (_ for _ in ()).throw(
            FixtureCodingError("FIXTURE_SOURCE_INVALID: no base")
        ),
    )
    with pytest.raises(FixtureLifecycleError) as exc:
        source_failed.check(["alpha"])
    assert exc.value.code == "FIXTURE_SOURCE_INVALID"
    assert ledger == [] and not state.exists()

    no_repo = controller(owned, providers, repository=None)
    with pytest.raises(FixtureLifecycleError) as exc:
        no_repo.check(["alpha"])
    assert exc.value.code == "FIXTURE_SOURCE_INVALID"
    assert not state.exists()

    missing_ambient = controller(
        {"probe": external}, providers, ambient={},
    )
    with pytest.raises(FixtureLifecycleError) as exc:
        missing_ambient.check(["probe"])
    assert exc.value.code == "FIXTURE_CONFIG_INVALID"
    assert ledger == [] and not state.exists()
    with pytest.raises(FixtureLifecycleError):
        standalone_state_directory(tmp_path / "not-a-repo")
    with pytest.raises(FixtureLifecycleError):
        standalone_state_directory(types.SimpleNamespace())  # type: ignore[arg-type]


def test_t5_cli_internal_wrapper_and_state_derivation(tmp_path, monkeypatch):
    state_home = tmp_path / "state-home"
    monkeypatch.setenv("XDG_STATE_HOME", str(state_home))
    repo = make_repo(tmp_path)
    specs = owned_specs("alpha")
    controller, _ledger = make_controller(
        tmp_path, repo, specs, state=tmp_path / "state",
    )
    out = io.StringIO()
    original = sys.stdout
    try:
        sys.stdout = out
        assert cli.run_fixtures_internal(
            ["fixtures", "list"], controller=controller, config_argument="cfg.toml",
        ) == 0
    finally:
        sys.stdout = original
    assert out.getvalue() == "alpha\tpodman-compose\n"
    assert cli.standalone_state_directory(repo.root) == standalone_state_directory(repo.root)
    assert cli.fixtures_internal is cli.run_fixtures_internal
    # A non-fixtures argv or parse failure returns exit status without dispatch.
    assert cli.run_fixtures_internal(
        ["explain"], controller=controller,
    ) == 2
    assert cli.run_fixtures_internal(
        ["fixtures", "list", "extra"], controller=controller,
    ) == 2
    with pytest.raises(FixtureLifecycleError):
        cli.run_fixtures_internal(
            ["fixtures", "list"], controller=types.SimpleNamespace(),
        )


def test_t6_cleanup_branches_and_retention(tmp_path):
    repo = make_repo(tmp_path)
    specs = owned_specs("alpha")

    # Missing provider registration retains pending evidence.
    ledger: list[tuple] = []
    controller, _ = make_controller(
        tmp_path, repo, specs, providers={"podman-compose": FakeOwnedProvider(ledger)},
        state=tmp_path / "no-provider",
    )
    started = controller.start(["alpha"])
    state = tmp_path / "no-provider"
    store = StandaloneStore(state)
    no_provider, _ = make_controller(
        tmp_path, repo, specs, providers={}, state=state,
    )
    with pytest.raises(FixtureLifecycleError) as exc:
        no_provider.stop(["alpha"])
    assert exc.value.code == "FIXTURE_PROVIDER_UNAVAILABLE"
    operation = store.read_operation(started.operation_id)
    record = store.read_instance(operation["instance_ids"][0])
    assert record["phase"] == FixturePhase.CLEANUP_PENDING.value
    assert record["error"]["code"] == "FIXTURE_PROVIDER_UNAVAILABLE"

    # Unavailable original source refuses destructive cleanup.
    provider = FakeOwnedProvider([])
    controller2, _ = make_controller(
        tmp_path, repo, specs, providers={"podman-compose": provider},
        state=tmp_path / "source-gone",
    )
    started2 = controller2.start(["alpha"])
    state2 = tmp_path / "source-gone"
    store2 = StandaloneStore(state2)
    original_record = store2.read_instance(
        store2.read_operation(started2.operation_id)["instance_ids"][0]
    )
    moved = repo.root.with_name(repo.root.name + "-moved")
    repo.root.rename(moved)
    try:
        with pytest.raises(FixtureLifecycleError) as exc:
            controller2.stop(["alpha"])
        assert exc.value.code == "FIXTURE_SOURCE_UNAVAILABLE"
        assert provider.calls("destroy") == []
        saved = store2.read_instance(original_record["instance_id"])
        assert saved["phase"] == FixturePhase.CLEANUP_PENDING.value
        assert saved["error"]["code"] == "FIXTURE_SOURCE_UNAVAILABLE"
    finally:
        moved.rename(repo.root)

    # A recorded cleanup outcome plus absent scratch finalizes locally with no
    # provider inspect/destroy, even if the provider would report present.
    provider3 = FakeOwnedProvider([])
    controller3, _ = make_controller(
        tmp_path, repo, specs, providers={"podman-compose": provider3},
        state=tmp_path / "recorded-absent",
    )
    started3 = controller3.start(["alpha"])
    state3 = tmp_path / "recorded-absent"
    store3 = StandaloneStore(state3)
    operation3 = store3.read_operation(started3.operation_id)
    record3 = store3.read_instance(operation3["instance_ids"][0])
    with standalone_runner(state3):
        record3["phase"] = FixturePhase.CLEANUP_PENDING.value
        record3["cleanup"] = {
            "kind": "OWNED", "destroyed": True, "disposition": "DESTROYED",
        }
        store3.write_instance(record3)
        fixture_lifecycle._remove_private_directory(store3, record3)
    fresh_provider3 = FakeOwnedProvider([])
    fresh_provider3.statuses[record3["instance_id"]] = FixtureStatus.READY
    fresh3, _ = make_controller(
        tmp_path, repo, specs, providers={"podman-compose": fresh_provider3},
        state=state3,
    )
    results = fresh3.reconcile()
    assert results and results[0].cleaned
    assert fresh_provider3.calls("inspect") == []
    assert fresh_provider3.calls("destroy") == []
    assert store3.read_operation(started3.operation_id)["phase"] == "CLEANED"

    # A recorded cleanup outcome with residual scratch requires fresh provider
    # absence, preserves the outcome without destroy, and refuses UNKNOWN.
    for index, status, expect_cleaned in (
        (0, FixtureStatus.ABSENT, True),
        (1, FixtureStatus.UNKNOWN, False),
    ):
        case_state = tmp_path / f"recorded-present-{index}"
        provider4 = FakeOwnedProvider([])
        controller4, _ = make_controller(
            tmp_path, repo, specs, providers={"podman-compose": provider4},
            state=case_state,
        )
        started4 = controller4.start(["alpha"])
        store4 = StandaloneStore(case_state)
        operation4 = store4.read_operation(started4.operation_id)
        record4 = store4.read_instance(operation4["instance_ids"][0])
        with standalone_runner(case_state):
            record4["phase"] = FixturePhase.CLEANUP_PENDING.value
            record4["cleanup"] = {
                "kind": "OWNED", "destroyed": True, "disposition": "DESTROYED",
            }
            store4.write_instance(record4)
        inspect_provider = FakeOwnedProvider([])
        inspect_provider.inspect_override[record4["instance_id"]] = status
        fresh4, _ = make_controller(
            tmp_path, repo, specs, providers={"podman-compose": inspect_provider},
            state=case_state,
        )
        results = fresh4.reconcile()
        if expect_cleaned:
            assert results and results[0].cleaned
            assert inspect_provider.calls("destroy") == []
            assert store4.read_operation(started4.operation_id)["phase"] == "CLEANED"
        else:
            assert results and not results[0].cleaned
            assert inspect_provider.calls("destroy") == []
            assert store4.read_operation(started4.operation_id)["phase"] == "CLEANUP_PENDING"
            assert store4.read_instance(record4["instance_id"])["cleanup"] == record4["cleanup"]

    # Destroy that leaves a present resource retains incomplete cleanup.
    incomplete = FakeOwnedProvider([], destroy_override={"alpha"})
    incomplete_controller, _ = make_controller(
        tmp_path, repo, specs, providers={"podman-compose": incomplete},
        state=tmp_path / "incomplete-cleanup",
    )
    with pytest.raises(FixtureLifecycleError) as exc:
        incomplete_controller.check(["alpha"])
    assert exc.value.code in {
        "FIXTURE_CLEANUP_INCOMPLETE", "FIXTURE_CLEANUP_UNCERTAIN",
    }
    incomplete_store = StandaloneStore(tmp_path / "incomplete-cleanup")
    incomplete_op = incomplete_store.read_operation(exc.value.operation_id)
    assert incomplete_op["phase"] == "CLEANUP_PENDING"

    # Destroy followed by an UNKNOWN final inspection becomes UNCERTAIN.
    class UnknownAfterDestroy(FakeOwnedProvider):
        def __init__(self):
            super().__init__([])
            self.destroyed = False

        def destroy(self, spec, context):
            self.destroyed = True
            return super().destroy(spec, context)

        def inspect(self, spec, context):
            if self.destroyed:
                super().inspect(spec, context)
                return FixtureStatus.UNKNOWN
            return super().inspect(spec, context)

    unknown = UnknownAfterDestroy()
    unknown_controller, _ = make_controller(
        tmp_path, repo, specs, providers={"podman-compose": unknown},
        state=tmp_path / "unknown-final",
    )
    with pytest.raises(FixtureLifecycleError) as exc:
        unknown_controller.check(["alpha"])
    assert exc.value.code == "FIXTURE_CLEANUP_UNCERTAIN"
    unknown_store = StandaloneStore(tmp_path / "unknown-final")
    unknown_op = unknown_store.read_operation(exc.value.operation_id)
    unknown_record = unknown_store.read_instance(unknown_op["instance_ids"][0])
    assert unknown_record["phase"] == "UNCERTAIN"
    assert unknown_op["phase"] == "UNCERTAIN"

    # Historical CLEANED operation with residual scratch is never rewritten.
    residual_provider = FakeOwnedProvider([])
    residual_controller, _ = make_controller(
        tmp_path, repo, specs, providers={"podman-compose": residual_provider},
        state=tmp_path / "residual",
    )
    checked = residual_controller.check(["alpha"])
    residual_state = tmp_path / "residual"
    residual_store = StandaloneStore(residual_state)
    residual_op = residual_store.read_operation(checked.operation_id)
    with standalone_runner(residual_state):
        residual_store.private_directory(
            checked.operation_id, residual_op["instance_ids"][0]
        )
    results = residual_controller.reconcile()
    assert results and not results[0].cleaned
    assert residual_store.read_operation(checked.operation_id)["phase"] == "CLEANED"

def test_lease_helpers_diagnostics_and_scan_errors(tmp_path):
    repo = make_repo(tmp_path)
    specs = owned_specs("alpha")
    state = tmp_path / "state"
    controller, _ = make_controller(tmp_path, repo, specs, state=state)
    # Non-Path folder conversion and nonreentrant lock conflict.
    with standalone_runner(str(state)):
        with pytest.raises(FixtureLifecycleError) as exc:
            with standalone_runner(state):
                pass
        assert exc.value.code == "FIXTURE_LOCK_REQUIRED"
    state2 = tmp_path / "state2"
    with standalone_runner(state2):
        store = StandaloneStore(state2)
        assert len(store.new_operation_id({"reserved"})) == 32
        # Already-held lease is reused by the controller.
        controller2, _ = make_controller(
            tmp_path, repo, specs, state=state2,
            providers={"podman-compose": FakeOwnedProvider([])},
        )
        controller2.check(["alpha"])
    # Acquiring a directory as the lock path is rejected as non-regular.
    directory_lock = tmp_path / "dir-lock"
    directory_lock.mkdir(mode=0o700)
    directory_lock.chmod(0o700)
    (directory_lock / "runner.lock").mkdir(mode=0o600)
    with pytest.raises(FixtureLifecycleError) as exc:
        with standalone_runner(directory_lock):
            pass
    assert exc.value.code == "FIXTURE_LOCK_REQUIRED"
    # Non-private lock file is rejected.
    mode_lock = tmp_path / "mode-lock"
    mode_lock.mkdir(mode=0o700)
    mode_lock.chmod(0o700)
    lock_file = mode_lock / "runner.lock"
    lock_file.write_text("", encoding="utf-8")
    lock_file.chmod(0o644)
    with pytest.raises(FixtureLifecycleError) as exc:
        with standalone_runner(mode_lock):
            pass
    assert exc.value.code == "FIXTURE_LOCK_REQUIRED"

    # Diagnostic formatting with deliberately invalid fields is bounded and safe.
    line = render_fixture_diagnostic({
        "fixture_id": "BAD ID",
        "provider": "other",
        "operation_id": "bad id",
        "instance_id": "short",
        "ownership": "ATTEMPT",
        "phase": "NOPE",
        "saved_phase": "NOPE",
        "live_status": "NOPE",
        "error_code": "SECRET_" + SECRET,
    })
    assert "<unavailable>" in line
    assert SECRET not in line
    assert render_status({"fixtures": ["not a mapping"]}).endswith("\n")
    assert "No standalone fixture records" in render_status({"fixtures": "not-a-list"})
    failure = format_internal_failure(
        FixtureLifecycleError(
            "FIXTURE_CLEANUP_FAILED",
            fixture_id="alpha", provider="podman-compose",
            operation_id="a" * 32, phase="CLEANUP_PENDING",
        ),
        command="stop", fixture_ids=(), config_argument="line\nbreak",
    )
    assert "fixture: alpha" in failure
    assert "provider: podman-compose" in failure
    assert "operation: " + "a" * 32 in failure
    assert "phase: CLEANUP_PENDING" in failure
    assert "grind fixtures status" in failure
    assert "--conf" not in failure

    # Unreadable and workflow-schema files in standalone storage are reported
    # as unsafe records without any provider inspection.
    bad_state = tmp_path / "bad-journal"
    bad_store = StandaloneStore(bad_state)
    bad_store._ensure_root()
    corrupt = bad_store.operations / ("0" * 64 + ".json")
    corrupt.write_text("{not json", encoding="utf-8")
    corrupt.chmod(0o600)
    workflow = bad_store.instances / ("a" * 32 + ".json")
    workflow.write_text(json.dumps({
        "schema": "codegrinder.fixture.lifecycle/2",
        "operation_id": "b" * 32,
        "instance_id": "a" * 32,
        "fixture_id": "alpha",
        "provider": "podman-compose",
    }), encoding="utf-8")
    workflow.chmod(0o600)
    provider = FakeOwnedProvider([])
    bad_controller, _ = make_controller(
        tmp_path, repo, specs, providers={"podman-compose": provider},
        state=bad_state,
    )
    status = bad_controller.status()
    assert status["issues"]
    assert all(item["live_status"] == "UNKNOWN" for item in status["fixtures"])
    assert provider.calls("inspect") == []
    with pytest.raises(FixtureLifecycleError) as exc:
        bad_controller.stop(["alpha"])
    assert exc.value.code == "FIXTURE_RECORD_INVALID"
    assert provider.calls("destroy") == []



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


def _standalone_with_extra_field(record_bytes: bytes) -> bytes:
    assert record_bytes.startswith(b"{") and record_bytes.endswith(b"\n}\n")
    assert b'"zz-deep":' not in record_bytes
    fields = json.loads(record_bytes)
    corrupted = record_bytes[:-3] + b',\n  "zz-deep": 0\n}\n'
    assert json.loads(corrupted) == {**fields, "zz-deep": 0}
    assert fixture_lifecycle._fixture_record_bytes(json.loads(corrupted)) == corrupted
    assert len(corrupted) <= fixture_lifecycle._MAX_RECORD_BYTES
    return corrupted


def _standalone_with_nested_extra(
    record_bytes: bytes, *, container_depth: int
) -> bytes:
    """Append a field reaching ``container_depth`` containers including root."""
    assert container_depth >= 2
    nesting = container_depth - 1
    nested = b"[" * nesting + b"0" + b"]" * nesting
    assert len(nested) == 2 * nesting + 1
    assert record_bytes.startswith(b"{") and record_bytes.endswith(b"\n}\n")
    assert b'"zz-deep":' not in record_bytes
    corrupted = record_bytes[:-3] + b',\n  "zz-deep": ' + nested + b'\n}\n'
    assert len(corrupted) <= fixture_lifecycle._MAX_RECORD_BYTES
    assert _max_json_container_depth(corrupted) == container_depth
    return corrupted


@pytest.mark.parametrize("kind", ["operation", "instance"])
def test_deep_nested_standalone_record_is_uncertain_read_only_and_refused(
    tmp_path, monkeypatch, kind
):
    repo = make_repo(tmp_path)
    specs = owned_specs("alpha")
    controller, _ledger = make_controller(tmp_path, repo, specs)
    started = controller.start(["alpha"])
    state = tmp_path / "state"
    store = StandaloneStore(state)
    operation_id = started.operation_id
    operation = store.read_operation(operation_id)
    instance_id = operation["instance_ids"][0]
    instance = store.read_instance(instance_id)
    if kind == "operation":
        path = store.operation_path(operation_id)
    else:
        path = store.instance_path(instance_id)
    original = path.read_bytes()
    assert json.loads(original) == (operation if kind == "operation" else instance)
    assert fixture_lifecycle._fixture_record_bytes(
        operation if kind == "operation" else instance
    ) == original
    assert path.stat().st_mode & 0o777 == 0o600
    corrupted = _standalone_with_extra_field(original)
    sentinel = corrupted.decode("utf-8")
    path.write_bytes(corrupted)
    path.chmod(0o600)

    # Status and rendering are read-only, redacted and never create a lease.
    lock = state / "runner.lock"
    if lock.exists():
        lock.unlink()
    before = all_file_bytes(state)
    snapshot = {
        item: (item.stat().st_mtime_ns, item.stat().st_mode)
        for item in before
    }
    status_provider = FakeOwnedProvider([])
    status_provider.statuses[instance_id] = FixtureStatus.READY
    status_controller, _ = make_controller(
        tmp_path,
        repo,
        specs,
        providers={"podman-compose": status_provider},
        state=state,
    )
    reconcile_provider = FakeOwnedProvider([])
    reconcile_controller, _ = make_controller(
        tmp_path,
        repo,
        specs,
        providers={"podman-compose": reconcile_provider},
        state=state,
    )
    with exact_json_decoder_failure(monkeypatch, sentinel) as hits:
        result = status_controller.status()
        assert hits and all(value == sentinel for value in hits)
        status_hits = len(hits)
        rendered = status_controller.render_status()
        assert len(hits) > status_hits
        assert not lock.exists()
        assert all_file_bytes(state) == before
        assert all(
            (item.stat().st_mtime_ns, item.stat().st_mode) == snapshot[item]
            for item in before
        )
        assert result["issues"]
        assert all(
            issue["code"] == "FIXTURE_RECORD_INVALID" for issue in result["issues"]
        )
        assert result["fixtures"]
        assert all(
            entry["phase"] == "UNCERTAIN"
            and entry["saved_phase"] == "UNCERTAIN"
            and entry["live_status"] == "UNKNOWN"
            and entry["error_code"] == "FIXTURE_RECORD_INVALID"
            for entry in result["fixtures"]
        )
        assert "UNCERTAIN" in rendered and "UNKNOWN" in rendered
        assert "zz-deep" not in rendered and "zz-deep" not in json.dumps(result)
        assert status_provider.calls("inspect") == []
        assert status_provider.calls("provision") == []
        assert status_provider.calls("destroy") == []

        journal_before = all_file_bytes(state)
        reconcile_hits = len(hits)
        results = reconcile_controller.reconcile()
        assert len(hits) > reconcile_hits
        assert results
        assert any(
            item.code == "FIXTURE_RECORD_INVALID"
            and item.phase == FixturePhase.UNCERTAIN.value
            for item in results
        )
        assert not any(
            item.cleaned and item.operation_id in (operation_id, "")
            for item in results
        )
        assert all_file_bytes(state) == journal_before
        assert reconcile_provider.calls("inspect") == []
        assert reconcile_provider.calls("provision") == []
        assert reconcile_provider.calls("destroy") == []

        for command, expected_code in (
            ("check", "FIXTURE_RECOVERY_REQUIRED"),
            ("start", "FIXTURE_RECOVERY_REQUIRED"),
            ("stop", "FIXTURE_RECORD_INVALID"),
        ):
            provider = FakeOwnedProvider([])
            refusal_controller, _ = make_controller(
                tmp_path,
                repo,
                specs,
                providers={"podman-compose": provider},
                state=state,
            )
            journal_before = all_file_bytes(state)
            command_hits = len(hits)
            with pytest.raises(FixtureLifecycleError) as caught:
                getattr(refusal_controller, command)(["alpha"])
            assert len(hits) > command_hits
            assert caught.value.code == expected_code, (command, caught.value.code)
            assert all_file_bytes(state) == journal_before
            assert provider.calls("inspect") == []
            assert provider.calls("provision") == []
            assert provider.calls("destroy") == []
        assert hits and all(value == sentinel for value in hits)
    assert isinstance(json.loads(sentinel), dict)
    path.write_bytes(original)
    path.chmod(0o600)
    assert store.read_operation(operation_id) == operation
    assert store.read_instance(instance_id) == instance


@pytest.mark.parametrize("kind", ["operation", "instance"])
def test_bounded_nested_extra_standalone_record_is_refused_without_effects(
    tmp_path, kind
):
    repo = make_repo(tmp_path)
    specs = owned_specs("alpha")
    controller, _ledger = make_controller(tmp_path, repo, specs)
    started = controller.start(["alpha"])
    state = tmp_path / "state"
    store = StandaloneStore(state)
    operation_id = started.operation_id
    operation = store.read_operation(operation_id)
    instance_id = operation["instance_ids"][0]
    instance = store.read_instance(instance_id)
    if kind == "operation":
        path = store.operation_path(operation_id)
    else:
        path = store.instance_path(instance_id)
    original = path.read_bytes()
    corrupted = _standalone_with_nested_extra(original, container_depth=120013)
    assert corrupted.count(b"[") - original.count(b"[") == 120012
    assert corrupted.count(b"]") - original.count(b"]") == 120012
    path.write_bytes(corrupted)
    path.chmod(0o600)
    with pytest.raises(FixtureLifecycleError) as direct:
        store._read_document(path)
    assert direct.value.code == "FIXTURE_RECORD_INVALID"
    assert direct.value.detail == "lifecycle record exceeds its nesting bound"

    status_provider = FakeOwnedProvider([])
    status_provider.statuses[instance_id] = FixtureStatus.READY
    status_controller, _ = make_controller(
        tmp_path,
        repo,
        specs,
        providers={"podman-compose": status_provider},
        state=state,
    )
    result = status_controller.status()
    rendered = status_controller.render_status()
    assert result["fixtures"]
    assert all(
        entry["phase"] == "UNCERTAIN"
        and entry["saved_phase"] == "UNCERTAIN"
        and entry["live_status"] == "UNKNOWN"
        and entry["error_code"] == "FIXTURE_RECORD_INVALID"
        for entry in result["fixtures"]
    )
    assert "UNCERTAIN" in rendered and "UNKNOWN" in rendered
    assert "zz-deep" not in rendered and "zz-deep" not in json.dumps(result)
    assert status_provider.calls("inspect") == []
    assert status_provider.calls("provision") == []
    assert status_provider.calls("destroy") == []

    reconcile_provider = FakeOwnedProvider([])
    reconcile_controller, _ = make_controller(
        tmp_path,
        repo,
        specs,
        providers={"podman-compose": reconcile_provider},
        state=state,
    )
    journal_before = all_file_bytes(state)
    results = reconcile_controller.reconcile()
    assert results
    assert any(
        item.code == "FIXTURE_RECORD_INVALID"
        and item.phase == FixturePhase.UNCERTAIN.value
        for item in results
    )
    assert not any(
        item.cleaned and item.operation_id in (operation_id, "")
        for item in results
    )
    assert all_file_bytes(state) == journal_before
    assert reconcile_provider.calls("inspect") == []
    assert reconcile_provider.calls("provision") == []
    assert reconcile_provider.calls("destroy") == []

    stop_provider = FakeOwnedProvider([])
    stop_controller, _ = make_controller(
        tmp_path,
        repo,
        specs,
        providers={"podman-compose": stop_provider},
        state=state,
    )
    journal_before = all_file_bytes(state)
    with pytest.raises(FixtureLifecycleError) as caught:
        stop_controller.stop(["alpha"])
    assert caught.value.code == "FIXTURE_RECORD_INVALID"
    assert all_file_bytes(state) == journal_before
    assert stop_provider.calls("inspect") == []
    assert stop_provider.calls("provision") == []
    assert stop_provider.calls("destroy") == []

    path.write_bytes(original)
    path.chmod(0o600)
    assert store.read_operation(operation_id) == operation
    assert store.read_instance(instance_id) == instance
    restored = status_controller.status()
    assert not restored["issues"]
    assert all(
        entry["phase"] == FixturePhase.READY.value
        and entry["saved_phase"] == FixturePhase.READY.value
        for entry in restored["fixtures"]
    )


@pytest.mark.parametrize("kind", ["operation", "instance"])
def test_compact_nested_extra_standalone_record_boundary(tmp_path, kind):
    repo = make_repo(tmp_path)
    specs = owned_specs("alpha")
    controller, _ledger = make_controller(tmp_path, repo, specs)
    started = controller.start(["alpha"])
    state = tmp_path / "state"
    store = StandaloneStore(state)
    operation_id = started.operation_id
    operation = store.read_operation(operation_id)
    instance_id = operation["instance_ids"][0]
    instance = store.read_instance(instance_id)
    if kind == "operation":
        path = store.operation_path(operation_id)
    else:
        path = store.instance_path(instance_id)
    original = path.read_bytes()
    assert _max_json_container_depth(original) < fixture_lifecycle._MAX_RECORD_NESTING

    # Depth 128 is readable through the shared store boundary. The standalone
    # schema remains strict about unknown fields, so only the reader is probed.
    at_limit = _standalone_with_nested_extra(original, container_depth=128)
    assert isinstance(json.loads(at_limit), dict)
    assert len(at_limit) <= fixture_lifecycle._MAX_RECORD_BYTES
    path.write_bytes(at_limit)
    path.chmod(0o600)
    assert path.stat().st_mode & 0o777 == 0o600
    assert store._read_document(path) == json.loads(at_limit)

    # A normally parseable depth-129 record is refused at the shared reader.
    over_limit = _standalone_with_nested_extra(original, container_depth=129)
    assert isinstance(json.loads(over_limit), dict)
    assert len(over_limit) <= fixture_lifecycle._MAX_RECORD_BYTES
    path.write_bytes(over_limit)
    path.chmod(0o600)
    with pytest.raises(FixtureLifecycleError) as direct:
        store._read_document(path)
    assert direct.value.code == "FIXTURE_RECORD_INVALID"
    assert direct.value.detail == "lifecycle record exceeds its nesting bound"
    if kind == "operation":
        with pytest.raises(FixtureLifecycleError) as read_error:
            store.read_operation(operation_id)
    else:
        with pytest.raises(FixtureLifecycleError) as read_error:
            store.read_instance(instance_id)
    assert read_error.value.code == "FIXTURE_RECORD_INVALID"

    lock = state / "runner.lock"
    if lock.exists():
        lock.unlink()
    before = all_file_bytes(state)
    snapshot = {
        item: (item.stat().st_mtime_ns, item.stat().st_mode)
        for item in before
    }
    status_provider = FakeOwnedProvider([])
    status_provider.statuses[instance_id] = FixtureStatus.READY
    status_controller, _ = make_controller(
        tmp_path,
        repo,
        specs,
        providers={"podman-compose": status_provider},
        state=state,
    )
    result = status_controller.status()
    rendered = status_controller.render_status()
    assert not lock.exists()
    assert all_file_bytes(state) == before
    assert all(
        (item.stat().st_mtime_ns, item.stat().st_mode) == snapshot[item]
        for item in before
    )
    assert result["issues"]
    assert all(issue["code"] == "FIXTURE_RECORD_INVALID" for issue in result["issues"])
    assert result["fixtures"]
    assert all(
        entry["phase"] == "UNCERTAIN"
        and entry["saved_phase"] == "UNCERTAIN"
        and entry["live_status"] == "UNKNOWN"
        and entry["error_code"] == "FIXTURE_RECORD_INVALID"
        for entry in result["fixtures"]
    )
    assert "UNCERTAIN" in rendered and "UNKNOWN" in rendered
    assert "zz-deep" not in rendered and "zz-deep" not in json.dumps(result)
    assert status_provider.calls("inspect") == []
    assert status_provider.calls("provision") == []
    assert status_provider.calls("destroy") == []

    reconcile_provider = FakeOwnedProvider([])
    reconcile_controller, _ = make_controller(
        tmp_path,
        repo,
        specs,
        providers={"podman-compose": reconcile_provider},
        state=state,
    )
    journal_before = all_file_bytes(state)
    results = reconcile_controller.reconcile()
    assert results
    assert any(
        item.code == "FIXTURE_RECORD_INVALID"
        and item.phase == FixturePhase.UNCERTAIN.value
        for item in results
    )
    assert not any(
        item.cleaned and item.operation_id in (operation_id, "")
        for item in results
    )
    assert all_file_bytes(state) == journal_before
    assert reconcile_provider.calls("inspect") == []
    assert reconcile_provider.calls("provision") == []
    assert reconcile_provider.calls("destroy") == []

    for command, expected_code in (
        ("check", "FIXTURE_RECOVERY_REQUIRED"),
        ("start", "FIXTURE_RECOVERY_REQUIRED"),
        ("stop", "FIXTURE_RECORD_INVALID"),
    ):
        provider = FakeOwnedProvider([])
        refusal_controller, _ = make_controller(
            tmp_path,
            repo,
            specs,
            providers={"podman-compose": provider},
            state=state,
        )
        journal_before = all_file_bytes(state)
        with pytest.raises(FixtureLifecycleError) as caught:
            getattr(refusal_controller, command)(["alpha"])
        assert caught.value.code == expected_code, (command, caught.value.code)
        assert all_file_bytes(state) == journal_before
        assert provider.calls("inspect") == []
        assert provider.calls("provision") == []
        assert provider.calls("destroy") == []

    assert path.read_bytes() == over_limit
    assert path.stat().st_mode & 0o777 == 0o600
    path.write_bytes(original)
    path.chmod(0o600)
    assert store.read_operation(operation_id) == operation
    assert store.read_instance(instance_id) == instance
    restored = status_controller.status()
    assert not restored["issues"]
    assert all(
        entry["phase"] == FixturePhase.READY.value
        and entry["saved_phase"] == FixturePhase.READY.value
        for entry in restored["fixtures"]
    )


def test_standalone_record_nesting_ignores_strings_and_honors_escapes(tmp_path):
    repo = make_repo(tmp_path)
    specs = owned_specs("alpha")
    controller, _ledger = make_controller(tmp_path, repo, specs)
    started = controller.start(["alpha"])
    state = tmp_path / "state"
    store = StandaloneStore(state)
    operation_id = started.operation_id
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
    with pytest.raises(FixtureLifecycleError) as caught:
        store._read_document(path)
    assert caught.value.code == "FIXTURE_RECORD_INVALID"
    assert caught.value.detail == "lifecycle record exceeds its nesting bound"
    path.write_bytes(original)
    path.chmod(0o600)
    assert store.read_operation(operation_id) == json.loads(original)


def test_standalone_decoder_deep_rejections(tmp_path):
    repo = make_repo(tmp_path)
    specs = owned_specs("alpha")
    controller, _ = make_controller(tmp_path, repo, specs)
    started = controller.start(["alpha"])
    store = StandaloneStore(tmp_path / "state")
    operation = store.read_operation(started.operation_id)
    record = store.read_instance(operation["instance_ids"][0])

    def expect_op(mutate):
        candidate = json.loads(json.dumps(operation))
        mutate(candidate)
        with pytest.raises(FixtureLifecycleError):
            decode_standalone_operation(candidate)

    for mutate in (
        lambda value: value.__setitem__("trusted_selection", None),
        lambda value: value.__setitem__("trusted_selection", {"root": "relative"}),
        lambda value: value.__setitem__("fixture_ids", "alpha"),
        lambda value: value.__setitem__("fixture_ids", ["alpha", 1]),
        lambda value: value.__setitem__("instance_ids", "short"),
        lambda value: value.__setitem__("instance_ids", ["a" * 32, "a" * 32]),
        lambda value: value.__setitem__("phase", "unknown"),
        lambda value: value.__setitem__("cleanup", "bad"),
        lambda value: value.__setitem__("cleanup", {
            "cleaned_instance_ids": ["short"], "retained_instance_ids": [],
        }),
        lambda value: value.__setitem__("cleanup", {
            "cleaned_instance_ids": [value["instance_ids"][0], value["instance_ids"][0]],
            "retained_instance_ids": [],
        }),
        lambda value: value.__setitem__("cleanup", {
            "cleaned_instance_ids": [value["instance_ids"][0]],
            "retained_instance_ids": [value["instance_ids"][0]],
        }),
        lambda value: value.__setitem__("cleanup", {
            "cleaned_instance_ids": [], "retained_instance_ids": [],
        }),
    ):
        expect_op(mutate)

    def expect_record(mutate, *, operation_value=None):
        candidate = json.loads(json.dumps(record))
        mutate(candidate)
        with pytest.raises(FixtureLifecycleError):
            decode_standalone_instance(
                candidate, store=store, operation=operation_value or operation,
            )

    for mutate in (
        lambda value: value.__setitem__("operation_id", "c" * 32),
        lambda value: value.__setitem__("sequence", -1),
        lambda value: value.__setitem__("fixture_id", "Bad"),
        lambda value: value.__setitem__("instance_id", "short"),
        lambda value: value.__setitem__("ownership", "BOGUS"),
        lambda value: value.__setitem__("ownership", "ATTEMPT"),
        lambda value: value.__setitem__("provider", "external"),
        lambda value: (value.__setitem__("provider", "external"),
                       value.__setitem__("ownership", "EXTERNAL"),
                       value.__setitem__("purpose", PURPOSE_START)),
        lambda value: value.__setitem__("purpose", "WORKFLOW"),
        lambda value: value.__setitem__("trusted_selection", None),
        lambda value: value["spec"].__setitem__("fixture_id", "beta"),
        lambda value: value.__setitem__("spec_sha256", "0" * 64),
        lambda value: value.__setitem__("context", "bad"),
        lambda value: value["context"].pop("timeout_seconds"),
        lambda value: value["context"].__setitem__("instance_id", "c" * 32),
        lambda value: value["context"].__setitem__("trusted_root", "/tmp"),
        lambda value: value["context"].__setitem__("private_directory", "relative"),
        lambda value: value["context"].__setitem__("timeout_seconds", 0),
        lambda value: value["context"].__setitem__("timeout_seconds", 61),
        lambda value: value.__setitem__("source_pin", None),
        lambda value: value.__setitem__("snapshot", {"name": "x", "size": 1, "content_sha256": "0" * 64}),
        lambda value: value["snapshot"].__setitem__("size", 999999),
        lambda value: value["topology"].__setitem__("image", "bad"),
        lambda value: value.__setitem__("topology_digest", "0" * 64),
        lambda value: value.__setitem__("binding", {"bad": True}),
        lambda value: value.__setitem__("binding_digest", "0" * 64),
        lambda value: value.__setitem__("isolation", {"mode": "probe-only"}),
        lambda value: value.__setitem__("namespace", "cg-" + "a" * 32),
        lambda value: value.__setitem__("handle", {
            **value["handle"], "fixture_id": "beta",
        }),
        lambda value: value.__setitem__("phase", "CLEANED"),
        lambda value: (value.__setitem__("phase", "READY"),
                       value.__setitem__("cleanup", {
                           "kind": "OWNED", "destroyed": True, "disposition": "DESTROYED",
                       })),
        lambda value: value.__setitem__("error", {"code": "SECRET", "phase": "READY"}),
    ):
        expect_record(mutate)
    # Cross-operation mismatches are rejected even when each record is valid.
    for mutated_operation in (
        {**operation, "operation_id": "c" * 32},
        {**operation, "fixture_ids": ["beta"]},
        {**operation, "instance_ids": ["c" * 32]},
        {**operation, "purpose": PURPOSE_CHECK},
        {**operation, "trusted_selection": {
            **operation["trusted_selection"], "commit": "1" * 40,
        }},
    ):
        with pytest.raises(FixtureLifecycleError):
            decode_standalone_instance(record, store=store, operation=mutated_operation)
    # Validation-set shape rejections.
    for records in (
        [dict(record), record],
        [{"instance_id": "short"}],
        [],
        [None],
    ):
        with pytest.raises(FixtureLifecycleError):
            validate_standalone_fixture_set(operation, records, store=store)
    cleaned_operation = {
        **operation, "phase": "CLEANED",
        "cleanup": {"cleaned_instance_ids": [], "retained_instance_ids": operation["instance_ids"]},
    }
    with pytest.raises(FixtureLifecycleError):
        validate_standalone_fixture_set(cleaned_operation, [record], store=store)
    ready_nonready = {
        **operation, "purpose": PURPOSE_START, "phase": "READY",
    }
    nonready_record = json.loads(json.dumps(record))
    nonready_record["purpose"] = PURPOSE_START
    nonready_record["phase"] = "READY"
    # Binding digest still valid because purpose is not part of the binding.
    validated = validate_standalone_fixture_set(
        ready_nonready, [nonready_record], store=store,
    )
    assert validated[0]["phase"] == "READY"
    nonready_record["phase"] = "INTENT"
    with pytest.raises(FixtureLifecycleError):
        validate_standalone_fixture_set(ready_nonready, [nonready_record], store=store)

def test_t6_failures_during_scratch_snapshot_and_interrupt(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    specs = owned_specs("alpha")

    # Ordinary scratch creation failure leaves durable intents with zero
    # provider effects and can be reconciled by the next operation.
    ledger: list[tuple] = []
    controller, _ = make_controller(
        tmp_path, repo, specs, providers={"podman-compose": FakeOwnedProvider(ledger)},
        state=tmp_path / "scratch-fail",
    )
    real_private = controller.store.private_directory

    def fail_private(_operation_id, _instance_id):
        raise OSError("scratch failure")

    controller.store.private_directory = fail_private  # type: ignore[method-assign]
    with pytest.raises(FixtureLifecycleError) as exc:
        controller.check(["alpha"])
    assert exc.value.code == "FIXTURE_RECORD_INVALID"
    assert [call for call in ledger if call[0] in ("provision", "await_ready", "destroy")] == []
    store = controller.store
    operation = store.read_operation(exc.value.operation_id)
    assert operation["phase"] == "INTENT"
    assert store.read_instance(operation["instance_ids"][0])["phase"] == "INTENT"
    del controller.store.private_directory
    assert real_private is not None
    results = controller.reconcile()
    assert results and results[0].cleaned
    assert ledger == []

    # Snapshot publication failure cleans the durable intents locally and
    # retains safe failure evidence.
    controller2, _ = make_controller(
        tmp_path, repo, specs,
        providers={"podman-compose": FakeOwnedProvider([])},
        state=tmp_path / "snapshot-fail",
    )

    def fail_snapshot(*_args, **_kwargs):
        raise FixtureLifecycleError("FIXTURE_RECORD_INVALID")

    original_publish = fixture_lifecycle._publish_snapshot
    monkeypatch.setattr(fixture_lifecycle, "_publish_snapshot", fail_snapshot)
    try:
        with pytest.raises(FixtureLifecycleError) as exc:
            controller2.check(["alpha"])
        assert exc.value.code == "FIXTURE_RECORD_INVALID"
        snap_store = controller2.store
        snap_op = snap_store.read_operation(exc.value.operation_id)
        assert snap_op["phase"] == "CLEANED"
        assert snap_op["error"]["code"] == "FIXTURE_RECORD_INVALID"
    finally:
        monkeypatch.setattr(fixture_lifecycle, "_publish_snapshot", original_publish)

    # KeyboardInterrupt during provisioning records interruption, cleans the
    # new batch and propagates the interruption unchanged.
    class InterruptProvider(FakeOwnedProvider):
        def provision(self, spec, context):
            self.ledger.append(("provision", spec.fixture_id, context.instance_id))
            raise KeyboardInterrupt()

    interrupt = InterruptProvider([])
    controller3, _ = make_controller(
        tmp_path, repo, specs, providers={"podman-compose": interrupt},
        state=tmp_path / "interrupt",
    )
    with pytest.raises(KeyboardInterrupt):
        controller3.start(["alpha"])
    interrupt_store = controller3.store
    interrupt_op = interrupt_store.read_operation(
        json.loads(interrupt_store.operation_paths()[0].read_text())["operation_id"]
    )
    assert interrupt_op["phase"] == "CLEANED"
    assert interrupt_op["error"]["code"] == "FIXTURE_INTERRUPTED"


def test_stop_edge_claims_and_incomplete_batch(tmp_path):
    repo = make_repo(tmp_path)
    specs = owned_specs("alpha")

    # Stopping an uncommitted incomplete start cleans its whole batch.
    ledger: list[tuple] = []
    provider = FakeOwnedProvider(ledger)
    controller, _ = make_controller(
        tmp_path, repo, specs, providers={"podman-compose": provider},
        state=tmp_path / "incomplete-stop",
    )
    started = controller.start(["alpha"])
    store = controller.store
    operation = store.read_operation(started.operation_id)
    with standalone_runner(tmp_path / "incomplete-stop"):
        operation["phase"] = "INTENT"
        operation["cleanup"] = None
        store.write_operation(operation)
    result = controller.stop(["alpha"])
    assert result.status == "STOPPED"
    assert store.read_operation(started.operation_id)["phase"] == "CLEANED"

    # A historical cleaned start whose operation is uncertain is refused.
    provider2 = FakeOwnedProvider([])
    controller2, _ = make_controller(
        tmp_path, repo, specs, providers={"podman-compose": provider2},
        state=tmp_path / "uncertain-stopped",
    )
    started2 = controller2.start(["alpha"])
    controller2.stop(["alpha"])
    store2 = controller2.store
    operation2 = store2.read_operation(started2.operation_id)
    with standalone_runner(tmp_path / "uncertain-stopped"):
        operation2["phase"] = "UNCERTAIN"
        operation2["error"] = {"code": "FIXTURE_CLEANUP_UNCERTAIN", "phase": "UNCERTAIN"}
        store2.write_operation(operation2)
    destroys_before = len(provider2.calls("destroy"))
    with pytest.raises(FixtureLifecycleError) as exc:
        controller2.stop(["alpha"])
    assert exc.value.code == "FIXTURE_CLEANUP_UNCERTAIN"
    assert len(provider2.calls("destroy")) == destroys_before

    # Two active standalone starts for one logical ID are ambiguous and refuse
    # all destructive work.
    provider3 = FakeOwnedProvider([])
    controller3, _ = make_controller(
        tmp_path, repo, specs, providers={"podman-compose": provider3},
        state=tmp_path / "ambiguous",
    )
    first = controller3.start(["alpha"])
    controller3.stop(["alpha"])
    second = controller3.start(["alpha"])
    store3 = controller3.store
    with standalone_runner(tmp_path / "ambiguous"):
        old_op = store3.read_operation(first.operation_id)
        old_record = store3.read_instance(old_op["instance_ids"][0])
        for item in (old_op, old_record):
            item["phase"] = "READY"
        old_op["cleanup"] = None
        old_record["cleanup"] = None
        old_record["handle"] = None
        store3.write_operation(old_op)
        store3.write_instance(old_record)
    assert second.operation_id != first.operation_id
    before = len(provider3.calls("destroy"))
    with pytest.raises(FixtureLifecycleError) as exc:
        controller3.stop(["alpha"])
    assert exc.value.code == "FIXTURE_RECORD_INVALID"
    assert len(provider3.calls("destroy")) == before


def test_status_and_external_decoder_edge_branches(tmp_path):
    repo = make_repo(tmp_path)
    specs = owned_specs("alpha")
    # Missing provider during status reports UNKNOWN without writing.
    provider = FakeOwnedProvider([])
    controller, _ = make_controller(
        tmp_path, repo, specs, providers={"podman-compose": provider},
        state=tmp_path / "status-missing-provider",
    )
    controller.start(["alpha"])
    missing, _ = make_controller(
        tmp_path, repo, specs, providers={},
        state=tmp_path / "status-missing-provider",
    )
    result = missing.status()
    assert result["fixtures"][0]["live_status"] == "UNKNOWN"
    # Nonprivate journal directory is reported as invalid rather than raising.
    unsafe_state = tmp_path / "unsafe-status"
    unsafe_store = StandaloneStore(unsafe_state)
    unsafe_store._ensure_root()
    unsafe_store.operations.chmod(0o755)
    unsafe_controller, _ = make_controller(
        tmp_path, repo, specs, providers={"podman-compose": FakeOwnedProvider([])},
        state=unsafe_state,
    )
    unsafe = unsafe_controller.status()
    assert unsafe["fixtures"][0]["error_code"] == "FIXTURE_RECORD_INVALID"

    # Operation with a missing instance record is reported as invalid.
    missing_instance_state = tmp_path / "missing-instance-status"
    missing_instance_store = StandaloneStore(missing_instance_state)
    with standalone_runner(missing_instance_state):
        missing_instance_store.write_operation({
            "schema": STANDALONE_SCHEMA,
            "operation_id": "a" * 32,
            "purpose": PURPOSE_CHECK,
            "trusted_selection": {
                "root": str(Path(os.path.realpath(repo.root))),
                "common_directory": str(repo.selection().common_directory),
                "commit": repo.selection().commit,
            },
            "fixture_ids": ["alpha"],
            "instance_ids": ["b" * 32],
            "phase": "INTENT",
            "error": None,
            "cleanup": None,
        })
    missing_instance_controller, _ = make_controller(
        tmp_path, repo, specs, providers={"podman-compose": FakeOwnedProvider([])},
        state=missing_instance_state,
    )
    invalid = missing_instance_controller.status()
    assert invalid["fixtures"][0]["error_code"] == "FIXTURE_RECORD_INVALID"

    # External decoder rejects mismatched isolation, namespace, owned evidence
    # and handle/purpose confusion.
    spec = external_bucket_spec("borrowed")
    ambient = {
        "B_ENDPOINT": "http://127.0.0.1:9",
        "B_REGION": "us-east-1",
        "B_ACCESS": "CG" + "a" * 32,
        "B_SECRET": "s" * 64,
    }
    ledger: list[tuple] = []
    external_controller, _ = make_controller(
        tmp_path, repo, {"borrowed": spec},
        providers={"external": FakeExternalProvider(ledger)},
        state=tmp_path / "external-decode", ambient=ambient,
    )
    checked = external_controller.check(["borrowed"])
    ext_store = StandaloneStore(tmp_path / "external-decode")
    ext_op = ext_store.read_operation(checked.operation_id)
    ext_record = ext_store.read_instance(ext_op["instance_ids"][0])
    for mutate in (
        lambda value: value.__setitem__("isolation", {"mode": "probe-only"}),
        lambda value: value.__setitem__("namespace", "cg-" + "f" * 32),
        lambda value: value.__setitem__("source_pin", {"bad": True}),
        lambda value: value.__setitem__("purpose", PURPOSE_START),
        lambda value: value.__setitem__("handle", {
            "fixture_id": "borrowed", "provider": "external",
            "instance_id": value["instance_id"], "ownership": "OPERATOR",
            "resource_ids": [],
        }),
    ):
        candidate = json.loads(json.dumps(ext_record))
        mutate(candidate)
        with pytest.raises(FixtureLifecycleError):
            decode_standalone_instance(candidate, store=ext_store, operation=ext_op)
    probe_spec = external_probe_spec("probe")
    probe_ambient = {
        "PROBE_ENDPOINT": "http://127.0.0.1:9",
        "PROBE_REGION": "us-east-1",
        "PROBE_ACCESS": "CG" + "a" * 32,
        "PROBE_SECRET": "s" * 64,
    }
    probe_controller, _ = make_controller(
        tmp_path, repo, {"probe": probe_spec},
        providers={"external": FakeExternalProvider([])},
        state=tmp_path / "probe-decode", ambient=probe_ambient,
    )
    probe_result = probe_controller.check(["probe"])
    probe_store = StandaloneStore(tmp_path / "probe-decode")
    probe_op = probe_store.read_operation(probe_result.operation_id)
    probe_record = probe_store.read_instance(probe_op["instance_ids"][0])
    candidate = json.loads(json.dumps(probe_record))
    candidate["namespace"] = "cg-" + probe_record["instance_id"]
    with pytest.raises(FixtureLifecycleError):
        decode_standalone_instance(candidate, store=probe_store, operation=probe_op)

def test_t6_scratch_proof_failure_marks_operation_uncertain(tmp_path):
    repo = make_repo(tmp_path)
    specs = owned_specs("alpha")
    for case_name, raise_error in (("unproven-return", False), ("unproven-raise", True)):
        state = tmp_path / case_name
        ledger: list[tuple] = []
        provider = FakeOwnedProvider(ledger)
        controller, _ = make_controller(
            tmp_path, repo, specs, providers={"podman-compose": provider},
            state=state,
        )

        def bad_private(_operation_id, instance_id, *, _state=state, _raise=raise_error):
            path = controller.store.private / instance_id
            path.mkdir(mode=0o700, exist_ok=True)
            marker = path / ".codegrinder-owner"
            marker.write_text("{}", encoding="utf-8")
            marker.chmod(0o600)
            if _raise:
                raise FileExistsError("unproven prior path")
            return path

        controller.store.private_directory = bad_private  # type: ignore[method-assign]
        with pytest.raises(FixtureLifecycleError) as exc:
            controller.start(["alpha"])
        assert exc.value.code == "FIXTURE_RECORD_INVALID"
        store = StandaloneStore(state)
        operation = store.read_operation(exc.value.operation_id)
        assert operation["phase"] == "UNCERTAIN"
        assert operation["error"]["code"] == "FIXTURE_RECORD_INVALID"
        record = store.read_instance(operation["instance_ids"][0])
        assert record["phase"] == "UNCERTAIN"
        assert record["cleanup"] is None
        assert operation["instance_ids"][0] in operation["cleanup"]["retained_instance_ids"]
        assert [call for call in ledger if call[0] in ("provision", "destroy")] == []

    # A provider that reports an intermediate live status is shown as UNKNOWN
    # rather than leaking an unsupported status through status output.
    provider = FakeOwnedProvider([])
    controller, _ = make_controller(
        tmp_path, repo, specs, providers={"podman-compose": provider},
        state=tmp_path / "status-intermediate",
    )
    started = controller.start(["alpha"])
    operation = controller.store.read_operation(started.operation_id)
    instance_id = operation["instance_ids"][0]
    provider.inspect_override[instance_id] = FixtureStatus.PROVISIONING
    status = controller.status()
    assert status["fixtures"][0]["live_status"] == "UNKNOWN"

def test_constructor_preparation_and_finalize_edge_branches(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    specs = owned_specs("alpha")
    # Default registry/attestor/allocator are constructed without provider calls.
    controller = StandaloneFixtureController(
        state_dir=tmp_path / "defaults",
        repository=repo.root,
        specs=specs,
    )
    assert controller.registry.names() == ("external", "podman-compose")
    assert callable(getattr(controller.attestor, "attest"))
    assert callable(getattr(controller.allocator, "allocate"))
    with pytest.raises(FixtureLifecycleError):
        StandaloneFixtureController(repository=None)
    # Derive the state root when repository is supplied without state_dir.
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state-home"))
    derived = StandaloneFixtureController(
        repository=repo.root, specs=specs,
        registry=FixtureRegistry({}, v2_only=set()),
    )
    assert derived.store.state_dir == standalone_state_directory(repo.root)

    def build(source_selector=None, ambient=None, attestor=None, allocator=None, spec_map=None):
        return StandaloneFixtureController(
            state_dir=tmp_path / "prep",
            repository=repo.root,
            specs=spec_map if spec_map is not None else specs,
            registry=FixtureRegistry(
                {"podman-compose": FakeOwnedProvider([])}, v2_only={"podman-compose"},
            ),
            attestor=attestor,
            allocator=allocator,
            source_selector=source_selector or (lambda _root, _branch: repo.selection()),
            ambient=ambient,
        )

    from codegrinder.fixture_source import FixtureSourceError
    for selector in (
        lambda _root, _branch: (_ for _ in ()).throw(
            FixtureSourceError("FIXTURE_SOURCE_INVALID", "bad base")
        ),
        lambda _root, _branch: (_ for _ in ()).throw(
            FixtureCodingError("FIXTURE_SOURCE_UNAVAILABLE")
        ),
        lambda _root, _branch: (_ for _ in ()).throw(RuntimeError("raw")),
        lambda _root, _branch: None,
    ):
        with pytest.raises(FixtureLifecycleError):
            build(source_selector=selector).check(["alpha"])
    with pytest.raises(FixtureLifecycleError):
        build(
            ambient=lambda: (_ for _ in ()).throw(RuntimeError("ambient")),
            spec_map={"probe": external_probe_spec("probe")},
        ).check(["probe"])
    missing_blob_spec = parse_fixture_specs({"missing": {
        "provider": "podman-compose",
        "settings": {
            "compose_file": "fixtures/absent.yaml",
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
            "MISSING_ENDPOINT": "${endpoint.RUSTFS_PORT}",
            "MISSING_REGION": "us-east-1",
            "MISSING_BUCKET": "${namespace}",
            "MISSING_ACCESS_KEY": "${generated.RUSTFS_ACCESS_KEY}",
            "MISSING_SECRET_KEY": "${generated.RUSTFS_SECRET_KEY}",
        },
    }})["missing"]
    with pytest.raises(FixtureLifecycleError):
        build(spec_map={"missing": missing_blob_spec}).check(["missing"])
    class BadAttestor:
        def attest(self, _request):
            raise RuntimeError("attest failed")
    with pytest.raises(FixtureLifecycleError):
        build(attestor=BadAttestor()).check(["alpha"])
    with pytest.raises(FixtureLifecycleError):
        build(attestor=object()).check(["alpha"])
    with pytest.raises(FixtureLifecycleError):
        build(spec_map={"probe": external_probe_spec("probe")}, ambient=None).check(
            ["probe"]
        )
    with pytest.raises(FixtureLifecycleError):
        build(
            spec_map={"probe": external_probe_spec("probe")},
            ambient={"PROBE_ENDPOINT": "", "PROBE_REGION": "x",
                     "PROBE_ACCESS": "a", "PROBE_SECRET": "s"},
        ).check(["probe"])
    with pytest.raises(FixtureLifecycleError):
        StandaloneFixtureController.from_configuration(
            types.SimpleNamespace(fixtures=None), repository=repo.root,
        )
    with pytest.raises(FixtureLifecycleError):
        StandaloneFixtureController.from_configuration(
            types.SimpleNamespace(fixtures=specs), repository=repo.root,
        )
    with pytest.raises(FixtureLifecycleError):
        controller.check([1])

    # Local scratch removal failure retains CLEANUP_PENDING with safe evidence.
    provider = FakeOwnedProvider([])
    fail_controller, _ = make_controller(
        tmp_path, repo, specs, providers={"podman-compose": provider},
        state=tmp_path / "finalize-fail",
    )

    def fail_remove(*_args, **_kwargs):
        raise FixtureLifecycleError("FIXTURE_CLEANUP_FAILED")

    import codegrinder.fixture_standalone as standalone_module

    original_remove = standalone_module._remove_private_directory
    monkeypatch.setattr(standalone_module, "_remove_private_directory", fail_remove)
    try:
        with pytest.raises(FixtureLifecycleError) as exc:
            fail_controller.check(["alpha"])
        assert exc.value.code == "FIXTURE_CLEANUP_FAILED"
        saved = fail_controller.store.read_operation(exc.value.operation_id)
        assert saved["phase"] == "CLEANUP_PENDING"
        assert saved["error"]["code"] == "FIXTURE_CLEANUP_FAILED"
        record = fail_controller.store.read_instance(saved["instance_ids"][0])
        assert record["phase"] == "CLEANUP_PENDING"
        assert record["cleanup"]["disposition"] == "DESTROYED"
    finally:
        monkeypatch.setattr(standalone_module, "_remove_private_directory", original_remove)

    # A valid orphan instance and a workflow operation are reported as issues.
    orphan_state = tmp_path / "orphan"
    orphan_store = StandaloneStore(orphan_state)
    orphan_store._ensure_root()
    orphan = orphan_store.instances / ("d" * 32 + ".json")
    orphan.write_text(json.dumps({
        "schema": STANDALONE_SCHEMA,
        "operation_id": "e" * 32,
        "instance_id": "d" * 32,
        "fixture_id": "alpha",
        "provider": "podman-compose",
    }), encoding="utf-8")
    orphan.chmod(0o600)
    workflow_op = orphan_store.operations / ("0" * 64 + ".json")
    workflow_op.write_text(json.dumps({
        "schema": "codegrinder.fixture.lifecycle/2",
        "operation_id": "e" * 32,
    }), encoding="utf-8")
    workflow_op.chmod(0o600)
    orphan_controller, _ = make_controller(
        tmp_path, repo, specs, providers={"podman-compose": FakeOwnedProvider([])},
        state=orphan_state,
    )
    status = orphan_controller.status()
    assert status["issues"]
    assert all(entry["error_code"] == "FIXTURE_RECORD_INVALID" for entry in status["fixtures"])


@pytest.mark.parametrize("kind", _V3_CREATION_ORDER)
@pytest.mark.parametrize(
    "post_effect", [True, False], ids=["after-effect", "before-effect"],
)
def test_t6_v3_pending_controller_reconciliation_each_kind_and_crash_window(
    tmp_path, kind, post_effect,
):
    repo = make_repo(tmp_path)
    spec = spec_for("rustfs", export_prefix="RUSTFS_")
    fake = FakePodman()
    runner = _PodmanEffectCrashRunner(
        fake, prefix=_V3_CREATE_COMMANDS[kind], post_effect=post_effect,
    )
    provider = PodmanComposeFixtureProvider(runner=runner)
    state = tmp_path / "state"
    controller, _ = make_controller(
        tmp_path, repo, {"rustfs": spec},
        providers={"podman-compose": provider}, state=state,
    )
    store = controller.store
    original_write_operation = store.write_operation

    def crash_after_error(operation):
        if (
            operation.get("error") is not None
            and operation.get("phase") == FixturePhase.INTENT.value
        ):
            raise SimulatedCrash()
        original_write_operation(operation)

    store.write_operation = crash_after_error  # type: ignore[method-assign]
    with pytest.raises(SimulatedCrash):
        controller.start(["rustfs"])
    del store.write_operation
    assert runner.hit

    reader = StandaloneStore(state)
    operation_paths = reader.operation_paths()
    assert len(operation_paths) == 1
    operation_id = json.loads(operation_paths[0].read_text())["operation_id"]
    operation = reader.read_operation(operation_id)
    record = reader.read_instance(operation["instance_ids"][0])
    assert operation["phase"] == FixturePhase.INTENT.value
    assert record["phase"] == FixturePhase.PROVISIONING.value
    assert record["error"]["code"] == "FIXTURE_PROVISION_FAILED"

    scratch = Path(record["context"]["private_directory"])
    receipt_path = scratch / "fixture-receipt.json"
    receipt = json.loads(receipt_path.read_text())
    assert receipt["version"] == 3
    assert receipt["purpose"] == PURPOSE_START
    assert receipt["ownership"] == "OPERATOR"
    pending = receipt["pending"]
    assert pending["kind"] == kind
    binding = record["binding"]
    names = {
        "volume": binding["volume_name"],
        "network": binding["network_name"],
        "container": binding["container_name"],
    }
    assert pending["name"] == names[kind]
    assert isinstance(pending["token"], str) and len(pending["token"]) == 32
    expected_present = set(_V3_CREATION_ORDER[: _V3_CREATION_ORDER.index(kind)])
    if post_effect:
        expected_present.add(kind)
    before_ids: dict[str, str] = {}
    if names["volume"] in fake.volumes:
        before_ids["volume"] = names["volume"]
    if names["network"] in fake.networks:
        before_ids["network"] = fake.networks[names["network"]]["id"]
    if names["container"] in fake.containers:
        before_ids["container"] = fake.containers[names["container"]].record["Id"]
    assert set(before_ids) == expected_present
    if post_effect:
        if kind == "volume":
            token = fake.volumes[names[kind]]["Labels"][
                "codegrinder.fixture.token"
            ]
        elif kind == "network":
            token = fake.networks[names[kind]]["labels"][
                "codegrinder.fixture.token"
            ]
        else:
            token = fake.containers[names[kind]].record["Config"]["Labels"][
                "codegrinder.fixture.token"
            ]
        assert token == pending["token"]

    fresh_provider = PodmanComposeFixtureProvider(runner=fake)
    fresh_controller, _ = make_controller(
        tmp_path, repo, {"rustfs": spec},
        providers={"podman-compose": fresh_provider}, state=state,
    )
    calls_before = len(fake.calls)
    results = fresh_controller.reconcile()
    assert results and any(result.cleaned for result in results)
    replay = [
        command for command in fake.calls[calls_before:]
        if command[:2] in (
            ("volume", "create"), ("network", "create"),
        ) or command[:1] == ("create",) or command[:1] == ("start",)
    ]
    assert replay == []
    assert reader.read_operation(operation_id)["phase"] == FixturePhase.CLEANED.value
    assert reader.read_instance(
        record["instance_id"]
    )["phase"] == FixturePhase.CLEANED.value
    assert names["volume"] not in fake.volumes
    assert names["network"] not in fake.networks
    assert names["container"] not in fake.containers
    assert not scratch.exists()


def test_f1_standalone_purpose_predicate_in_both_decoders(tmp_path):
    """Untyped purpose values fail as safe record errors, never TypeError."""
    repo = make_repo(tmp_path)
    specs = owned_specs("alpha")
    state = tmp_path / "f1-state"
    controller, _ = make_controller(tmp_path, repo, specs, state=state)
    checked = controller.check(["alpha"])
    started = controller.start(["alpha"])
    store = StandaloneStore(state)
    check_operation = store.read_operation(checked.operation_id)
    check_record = store.read_instance(check_operation["instance_ids"][0])
    start_operation = store.read_operation(started.operation_id)
    start_record = store.read_instance(start_operation["instance_ids"][0])
    assert check_operation["purpose"] == PURPOSE_CHECK
    assert start_operation["purpose"] == PURPOSE_START
    assert decode_standalone_operation(check_operation) == check_operation
    assert decode_standalone_operation(start_operation) == start_operation
    assert decode_standalone_instance(
        check_record, store=store, operation=check_operation,
    ).record == check_record
    assert decode_standalone_instance(
        start_record, store=store, operation=start_operation,
    ).record == start_record

    before = {
        path: (path.read_bytes(), path.stat().st_mode, path.stat().st_mtime_ns)
        for path in journal_files(state)
    }
    provider = FakeOwnedProvider([])
    _probe_controller, _ = make_controller(
        tmp_path, repo, specs,
        providers={"podman-compose": provider}, state=state,
    )
    malformed_purposes = (
        ["STANDALONE_START"],
        {"purpose": "STANDALONE_START"},
        "WORKFLOW",
        None,
    )
    for purpose in malformed_purposes:
        malformed_operation = json.loads(json.dumps(start_operation))
        malformed_operation["purpose"] = purpose
        with pytest.raises(FixtureLifecycleError) as exc:
            decode_standalone_operation(malformed_operation)
        assert exc.value.code == "FIXTURE_RECORD_INVALID"
        with pytest.raises(FixtureLifecycleError) as exc:
            validate_standalone_fixture_set(
                malformed_operation, [json.loads(json.dumps(start_record))],
                store=store,
            )
        assert exc.value.code == "FIXTURE_RECORD_INVALID"

        malformed_record = json.loads(json.dumps(start_record))
        malformed_record["purpose"] = purpose
        with pytest.raises(FixtureLifecycleError) as exc:
            decode_standalone_instance(
                malformed_record, store=store, operation=start_operation,
            )
        assert exc.value.code == "FIXTURE_RECORD_INVALID"
        with pytest.raises(FixtureLifecycleError) as exc:
            validate_standalone_fixture_set(
                start_operation, [malformed_record], store=store,
            )
        assert exc.value.code == "FIXTURE_RECORD_INVALID"

    altered_pin = json.loads(json.dumps(start_record))
    altered_pin["spec_sha256"] = "0" * 64
    with pytest.raises(FixtureLifecycleError) as exc:
        decode_standalone_instance(
            altered_pin, store=store, operation=start_operation,
        )
    assert exc.value.code == "FIXTURE_RECORD_INVALID"

    assert {
        path: (path.read_bytes(), path.stat().st_mode, path.stat().st_mtime_ns)
        for path in journal_files(state)
    } == before
    assert provider.ledger == []


def test_f2_malformed_status_diagnostics_and_mutation_recovery(tmp_path):
    """Malformed durable fields yield safe read-only status and refused mutation."""
    repo = make_repo(tmp_path)
    specs = owned_specs("alpha")

    def snapshot(state: Path) -> dict[Path, tuple[bytes, int, int]]:
        return {
            path: (path.read_bytes(), path.stat().st_mode, path.stat().st_mtime_ns)
            for path in journal_files(state)
        }

    # Positive control: a valid saved READY record with live READY status.
    valid_state = tmp_path / "f2-valid"
    base_controller, _ = make_controller(
        tmp_path, repo, specs, state=valid_state,
    )
    valid_started = base_controller.start(["alpha"])
    valid_store = StandaloneStore(valid_state)
    valid_operation = valid_store.read_operation(valid_started.operation_id)
    valid_instance_id = valid_operation["instance_ids"][0]
    valid_provider = FakeOwnedProvider([])
    valid_provider.statuses[valid_instance_id] = FixtureStatus.READY
    valid_controller, _ = make_controller(
        tmp_path, repo, specs,
        providers={"podman-compose": valid_provider}, state=valid_state,
    )
    valid_lock = valid_state / "runner.lock"
    valid_lock.unlink(missing_ok=True)
    valid_before = snapshot(valid_state)
    valid_status = valid_controller.status()
    assert snapshot(valid_state) == valid_before
    assert not valid_lock.exists()
    valid_entry = valid_status["fixtures"][0]
    assert valid_entry["saved_phase"] == FixturePhase.READY.value
    assert valid_entry["live_status"] == FixtureStatus.READY.value
    valid_rendered = render_status(valid_status)
    assert "phase=READY" in valid_rendered
    assert "live=READY" in valid_rendered
    assert valid_provider.calls("inspect") == [("alpha", valid_instance_id)]
    assert valid_provider.calls("provision") == []
    assert valid_provider.calls("destroy") == []

    variants = [
        (
            "op-purpose-list", "operation",
            lambda value: value.__setitem__("purpose", ["LEAK_OP_PURPOSE_LIST"]),
            "LEAK_OP_PURPOSE_LIST", {},
        ),
        (
            "op-purpose-object", "operation",
            lambda value: value.__setitem__(
                "purpose", {"token": "LEAK_OP_PURPOSE_OBJECT"}
            ),
            "LEAK_OP_PURPOSE_OBJECT", {},
        ),
        (
            "instance-purpose-list", "instance",
            lambda value: value.__setitem__("purpose", ["LEAK_INSTANCE_PURPOSE_LIST"]),
            "LEAK_INSTANCE_PURPOSE_LIST", {"purpose": None},
        ),
        (
            "instance-purpose-object", "instance",
            lambda value: value.__setitem__(
                "purpose", {"token": "LEAK_INSTANCE_PURPOSE_OBJECT"}
            ),
            "LEAK_INSTANCE_PURPOSE_OBJECT", {"purpose": None},
        ),
        (
            "operation-phase-list", "operation",
            lambda value: value.__setitem__("phase", ["LEAK_OPERATION_PHASE"]),
            "LEAK_OPERATION_PHASE",
            {"operation_phase": None, "operation_error_code": None},
        ),
        (
            "operation-error-string", "operation",
            lambda value: value.__setitem__(
                "error", "LEAK_OPERATION_ERROR_STRING"
            ),
            "LEAK_OPERATION_ERROR_STRING",
            {"operation_phase": "READY", "operation_error_code": None},
        ),
        (
            "operation-error-list", "operation",
            lambda value: value.__setitem__(
                "error", ["LEAK_OPERATION_ERROR_LIST"]
            ),
            "LEAK_OPERATION_ERROR_LIST",
            {"operation_phase": "READY", "operation_error_code": None},
        ),
        (
            "operation-phase-list-with-error", "operation",
            lambda value: (
                value.__setitem__(
                    "phase", ["LEAK_OPERATION_PHASE_WITH_ERROR"]
                ),
                value.__setitem__(
                    "error", {
                        "code": "FIXTURE_PROVIDER_UNAVAILABLE",
                        "phase": "INTENT",
                    },
                ),
            ),
            "LEAK_OPERATION_PHASE_WITH_ERROR",
            {
                "operation_phase": None,
                "operation_error_code": "FIXTURE_PROVIDER_UNAVAILABLE",
            },
        ),
    ]
    for label, kind, mutate, sentinel, expected in variants:
        state = tmp_path / "f2-states" / label
        controller, _ = make_controller(
            tmp_path, repo, specs, state=state,
        )
        started = controller.start(["alpha"])
        store = StandaloneStore(state)
        operation = store.read_operation(started.operation_id)
        record = store.read_instance(operation["instance_ids"][0])
        if kind == "operation":
            mutate(operation)
            with standalone_runner(state):
                store.write_operation(operation)
        else:
            mutate(record)
            with standalone_runner(state):
                store.write_instance(record)
        (state / "runner.lock").unlink(missing_ok=True)
        before = snapshot(state)
        durable_before = all_file_bytes(state)
        provider = FakeOwnedProvider([])
        status_controller, _ = make_controller(
            tmp_path, repo, specs,
            providers={"podman-compose": provider}, state=state,
        )
        status = status_controller.status()
        assert snapshot(state) == before
        assert not (state / "runner.lock").exists()
        assert provider.ledger == []
        assert len(status["fixtures"]) == 1
        entry = status["fixtures"][0]
        assert entry["error_code"] == "FIXTURE_RECORD_INVALID"
        assert entry["phase"] == FixturePhase.UNCERTAIN.value
        assert entry["saved_phase"] == FixturePhase.UNCERTAIN.value
        assert entry["live_status"] == "UNKNOWN"
        for field, value in expected.items():
            assert entry[field] == value
        rendered = render_status(status)
        encoded = json.dumps(status, sort_keys=True)
        assert sentinel not in rendered
        assert sentinel not in encoded
        assert sentinel not in repr(status)
        assert "phase=UNCERTAIN" in rendered
        assert "live=UNKNOWN" in rendered
        assert "error_code=FIXTURE_RECORD_INVALID" in rendered

        results = status_controller.reconcile()
        assert results
        assert any(
            result.phase == FixturePhase.UNCERTAIN.value
            and result.code == "FIXTURE_RECORD_INVALID"
            and not result.cleaned
            for result in results
        )
        assert all_file_bytes(state) == durable_before
        assert provider.ledger == []
        for command in ("check", "start", "stop"):
            with pytest.raises(FixtureLifecycleError) as exc:
                getattr(status_controller, command)(["alpha"])
            assert exc.value.code == "FIXTURE_RECORD_INVALID"
            assert all_file_bytes(state) == durable_before
            assert provider.ledger == []


@pytest.mark.parametrize("record_kind", ["operation", "instance"])
@pytest.mark.parametrize(
    "bad_schema", [["LEAK_STANDALONE_SCHEMA"], {"token": "LEAK_STANDALONE_SCHEMA"}]
)
def test_f3_untyped_schema_reads_status_recovery_and_mutations(
    tmp_path, record_kind, bad_schema,
):
    repo = make_repo(tmp_path)
    specs = owned_specs("alpha")
    state = tmp_path / "f3-schema-state"
    controller, _ = make_controller(tmp_path, repo, specs, state=state)
    started = controller.start(["alpha"])
    store = StandaloneStore(state)
    operation = store.read_operation(started.operation_id)
    instance_id = operation["instance_ids"][0]
    record = store.read_instance(instance_id)
    assert operation["schema"] == STANDALONE_SCHEMA
    assert record["schema"] == STANDALONE_SCHEMA
    if record_kind == "operation":
        path = store.operation_path(started.operation_id)
        operation["schema"] = bad_schema
        with standalone_runner(state):
            store.write_operation(operation)

        def read():
            return store.read_operation(started.operation_id)
    else:
        path = store.instance_path(instance_id)
        record["schema"] = bad_schema
        with standalone_runner(state):
            store.write_instance(record)

        def read():
            return store.read_instance(instance_id)
    with pytest.raises(FixtureLifecycleError) as direct:
        read()
    assert direct.value.code == "FIXTURE_RECORD_INVALID"
    assert "LEAK_STANDALONE_SCHEMA" not in str(direct.value)

    (state / "runner.lock").unlink(missing_ok=True)

    def snapshot() -> dict[Path, tuple[bytes, int, int]]:
        return {
            item: (item.read_bytes(), item.stat().st_mode, item.stat().st_mtime_ns)
            for item in journal_files(state)
        }

    before = snapshot()
    durable_before = all_file_bytes(state)
    provider = FakeOwnedProvider([])
    status_controller, _ = make_controller(
        tmp_path, repo, specs,
        providers={"podman-compose": provider}, state=state,
    )
    status = status_controller.status()
    assert snapshot() == before
    assert not (state / "runner.lock").exists()
    assert provider.ledger == []
    assert status["fixtures"]
    assert status["issues"]
    for entry in status["fixtures"]:
        assert entry["error_code"] == "FIXTURE_RECORD_INVALID"
        assert entry["phase"] == FixturePhase.UNCERTAIN.value
        assert entry["saved_phase"] == FixturePhase.UNCERTAIN.value
        assert entry["live_status"] == "UNKNOWN"
    rendered = render_status(status)
    encoded = json.dumps(status, sort_keys=True)
    assert "LEAK_STANDALONE_SCHEMA" not in rendered
    assert "LEAK_STANDALONE_SCHEMA" not in encoded
    assert "LEAK_STANDALONE_SCHEMA" not in repr(status)
    assert "phase=UNCERTAIN" in rendered
    assert "live=UNKNOWN" in rendered
    assert "error_code=FIXTURE_RECORD_INVALID" in rendered

    results = status_controller.reconcile()
    assert results
    assert all(
        result.phase == FixturePhase.UNCERTAIN.value
        and result.code == "FIXTURE_RECORD_INVALID"
        and not result.cleaned
        for result in results
    )
    assert all_file_bytes(state) == durable_before
    assert provider.ledger == []
    for command in ("check", "start", "stop"):
        with pytest.raises(FixtureLifecycleError) as exc:
            getattr(status_controller, command)(["alpha"])
        assert exc.value.code == (
            "FIXTURE_RECORD_INVALID" if command == "stop"
            else "FIXTURE_RECOVERY_REQUIRED"
        )
        assert all_file_bytes(state) == durable_before
        assert provider.ledger == []
    assert path.is_file()


# ---------------------------------------------------------------------------
# F1 cycle 5: status proves standalone scratch/phase integrity before inspection
# ---------------------------------------------------------------------------


def _state_tree_snapshot(root: Path) -> dict[Path, tuple[object, int, int]]:
    snapshot: dict[Path, tuple[object, int, int]] = {}
    for path in sorted(root.rglob("*")):
        info = path.lstat()
        if path.is_symlink():
            content: object = ("symlink", os.readlink(path))
        elif path.is_file():
            content = ("file", path.read_bytes())
        elif path.is_dir():
            content = ("dir", None)
        else:
            content = ("other", None)
        snapshot[path] = (content, info.st_mode, info.st_mtime_ns)
    return snapshot


def _assert_unproven_status_is_uncertain_and_read_only(
    tmp_path: Path,
    repo,
    specs: dict,
    state: Path,
    instance_id: str,
) -> tuple[dict, str]:
    lock = state / "runner.lock"
    lock.unlink(missing_ok=True)
    before = _state_tree_snapshot(state)
    durable_before = all_file_bytes(state)
    provider = FakeOwnedProvider([])
    provider.statuses[instance_id] = FixtureStatus.READY
    controller, _ = make_controller(
        tmp_path,
        repo,
        specs,
        providers={"podman-compose": provider},
        state=state,
    )
    result = controller.status()
    rendered = render_status(result)
    observed = (
        provider.calls("inspect"),
        result["fixtures"][0]["saved_phase"],
        result["fixtures"][0]["live_status"],
    )
    assert observed == (
        [],
        FixturePhase.UNCERTAIN.value,
        "UNKNOWN",
    ), observed
    assert provider.calls("provision") == []
    assert provider.calls("destroy") == []
    assert result["fixtures"]
    for entry in result["fixtures"]:
        assert entry["phase"] == FixturePhase.UNCERTAIN.value
        assert entry["saved_phase"] == FixturePhase.UNCERTAIN.value
        assert entry["live_status"] == "UNKNOWN"
        assert entry["error_code"] == "FIXTURE_RECORD_INVALID"
    assert "phase=UNCERTAIN" in rendered
    assert "live=UNKNOWN" in rendered
    assert "error_code=FIXTURE_RECORD_INVALID" in rendered
    assert "phase=READY" not in rendered
    assert "live=READY" not in rendered
    assert not lock.exists()
    assert _state_tree_snapshot(state) == before
    assert all_file_bytes(state) == durable_before

    # The direct rendering entry point is equally read-only.
    rendered_again = controller.render_status()
    assert rendered_again == rendered
    assert provider.calls("inspect") == []
    assert provider.calls("provision") == []
    assert provider.calls("destroy") == []
    assert not lock.exists()
    assert _state_tree_snapshot(state) == before
    return result, rendered


@pytest.mark.parametrize(
    "marker_case",
    [
        "malformed",
        "missing",
        "wrong-operation",
        "wrong-instance",
        "wrong-mode",
        "symlink",
        "decoder-recursion",
    ],
)
def test_f1_status_rejects_unproven_scratch_marker_read_only(
    tmp_path, monkeypatch, marker_case,
):
    repo = make_repo(tmp_path)
    specs = owned_specs("alpha")
    state = tmp_path / "marker-state"
    provider = FakeOwnedProvider([])
    controller, _ = make_controller(
        tmp_path,
        repo,
        specs,
        providers={"podman-compose": provider},
        state=state,
    )
    started = controller.start(["alpha"])
    store = StandaloneStore(state)
    operation = store.read_operation(started.operation_id)
    instance_id = operation["instance_ids"][0]
    record = store.read_instance(instance_id)
    marker = Path(record["context"]["private_directory"]) / ".codegrinder-owner"
    original = marker.read_bytes()
    if marker_case == "malformed":
        marker.write_text("{}", encoding="utf-8")
        marker.chmod(0o600)
    elif marker_case == "missing":
        marker.unlink()
    elif marker_case == "wrong-operation":
        data = json.loads(original.decode("utf-8"))
        data["operation_id"] = "f" * 32
        marker.write_bytes(fixture_lifecycle._canonical_bytes(data))
        marker.chmod(0o600)
    elif marker_case == "wrong-instance":
        data = json.loads(original.decode("utf-8"))
        data["instance_id"] = "f" * 32
        marker.write_bytes(fixture_lifecycle._canonical_bytes(data))
        marker.chmod(0o600)
    elif marker_case == "wrong-mode":
        marker.chmod(0o644)
    elif marker_case == "symlink":
        target = marker.parent / "marker-copy"
        target.write_bytes(original)
        target.chmod(0o600)
        marker.unlink()
        marker.symlink_to(target.name)
    elif marker_case == "decoder-recursion":
        real_loads = fixture_lifecycle.json.loads
        marker_text = original.decode("utf-8")

        def raising_loads(value, *args, **kwargs):
            if isinstance(value, str) and value == marker_text:
                raise RecursionError("synthetic marker recursion")
            return real_loads(value, *args, **kwargs)

        monkeypatch.setattr(fixture_lifecycle.json, "loads", raising_loads)
    assert fixture_lifecycle._scratch_state(store, record) is (
        fixture_lifecycle._ScratchState.UNPROVEN
    )
    result, rendered = _assert_unproven_status_is_uncertain_and_read_only(
        tmp_path, repo, specs, state, instance_id,
    )
    assert "{}" not in rendered
    assert "marker-copy" not in rendered
    assert str(marker) not in rendered

    # Stop and new work refuse the affected operation without any effect.
    durable_before = all_file_bytes(state)
    refusal_provider = FakeOwnedProvider([])
    refusal_provider.statuses[instance_id] = FixtureStatus.READY
    refusal_controller, _ = make_controller(
        tmp_path,
        repo,
        specs,
        providers={"podman-compose": refusal_provider},
        state=state,
    )
    lock = state / "runner.lock"
    with pytest.raises(FixtureLifecycleError) as exc:
        refusal_controller.stop(["alpha"])
    assert exc.value.code == "FIXTURE_RECORD_INVALID"
    assert not lock.exists()
    assert all_file_bytes(state) == durable_before
    assert refusal_provider.ledger == []
    for command in ("check", "start"):
        with pytest.raises(FixtureLifecycleError) as exc:
            getattr(refusal_controller, command)(["alpha"])
        assert exc.value.code == "FIXTURE_RECORD_INVALID"
        assert all_file_bytes(state) == durable_before
        assert refusal_provider.ledger == []

    results = refusal_controller.reconcile()
    assert results
    assert any(
        item.operation_id == started.operation_id
        and item.phase == FixturePhase.UNCERTAIN.value
        and item.code == "FIXTURE_RECORD_INVALID"
        and not item.cleaned
        for item in results
    )
    assert all_file_bytes(state) == durable_before
    assert refusal_provider.ledger == []


@pytest.mark.parametrize("phase_case", ["ready-absent", "cleaned-residual"])
def test_f1_status_rejects_phase_inconsistent_scratch_read_only(
    tmp_path, phase_case,
):
    repo = make_repo(tmp_path)
    specs = owned_specs("alpha")
    state = tmp_path / phase_case
    provider = FakeOwnedProvider([])
    controller, _ = make_controller(
        tmp_path,
        repo,
        specs,
        providers={"podman-compose": provider},
        state=state,
    )
    started = controller.start(["alpha"])
    store = StandaloneStore(state)
    operation = store.read_operation(started.operation_id)
    instance_id = operation["instance_ids"][0]
    record = store.read_instance(instance_id)
    expected_state = fixture_lifecycle._ScratchState.ABSENT
    if phase_case == "ready-absent":
        assert operation["phase"] == FixturePhase.READY.value
        assert record["phase"] == FixturePhase.READY.value
        scratch = Path(record["context"]["private_directory"])
        scratch.rename(scratch.with_name(scratch.name + "-displaced"))
    else:
        controller.stop(["alpha"])
        store = StandaloneStore(state)
        operation = store.read_operation(started.operation_id)
        instance_id = operation["instance_ids"][0]
        record = store.read_instance(instance_id)
        assert operation["phase"] == FixturePhase.CLEANED.value
        assert record["phase"] == FixturePhase.CLEANED.value
        assert fixture_lifecycle._scratch_state(store, record) is (
            fixture_lifecycle._ScratchState.ABSENT
        )
        with standalone_runner(state):
            store.private_directory(started.operation_id, instance_id)
        expected_state = fixture_lifecycle._ScratchState.OWNED
    assert fixture_lifecycle._scratch_state(store, record) is expected_state
    _assert_unproven_status_is_uncertain_and_read_only(
        tmp_path, repo, specs, state, instance_id,
    )

    durable_before = all_file_bytes(state)
    refusal_provider = FakeOwnedProvider([])
    refusal_provider.statuses[instance_id] = FixtureStatus.READY
    refusal_controller, _ = make_controller(
        tmp_path,
        repo,
        specs,
        providers={"podman-compose": refusal_provider},
        state=state,
    )
    with pytest.raises(FixtureLifecycleError) as exc:
        refusal_controller.stop(["alpha"])
    assert exc.value.code == "FIXTURE_RECORD_INVALID"
    assert all_file_bytes(state) == durable_before
    assert refusal_provider.ledger == []
    results = refusal_controller.reconcile()
    assert results
    assert any(
        item.operation_id == started.operation_id
        and item.phase == FixturePhase.UNCERTAIN.value
        and item.code == "FIXTURE_RECORD_INVALID"
        and not item.cleaned
        for item in results
    )
    assert all_file_bytes(state) == durable_before
    assert refusal_provider.ledger == []
    assert refusal_provider.calls("destroy") == []
    if phase_case == "cleaned-residual":
        assert store.read_operation(started.operation_id)["phase"] == (
            FixturePhase.CLEANED.value
        )


def test_f1_corrupt_scratch_blocks_partial_batch_and_keeps_valid_operation(
    tmp_path,
):
    repo = make_repo(tmp_path)
    specs = owned_specs("alpha", "beta", "gamma")
    state = tmp_path / "multi-f1"
    provider = FakeOwnedProvider([])
    controller, _ = make_controller(
        tmp_path,
        repo,
        specs,
        providers={"podman-compose": provider},
        state=state,
    )
    valid_started = controller.start(["gamma"])
    crash_store = controller.store
    original_write = crash_store.write_instance

    def crash_beta_ready(record):
        original_write(record)
        if (
            record.get("fixture_id") == "beta"
            and record.get("phase") == FixturePhase.READY.value
        ):
            raise SimulatedCrash("crash before batch READY commit")

    crash_store.write_instance = crash_beta_ready  # type: ignore[method-assign]
    try:
        with pytest.raises(SimulatedCrash):
            controller.start(["alpha", "beta"])
    finally:
        del crash_store.write_instance
    store = StandaloneStore(state)
    valid_operation = store.read_operation(valid_started.operation_id)
    valid_instance_id = valid_operation["instance_ids"][0]
    # Identify the partial batch through its saved operation records.
    saved_operations = [
        json.loads(path.read_text(encoding="utf-8"))
        for path in store.operation_paths()
    ]
    partial_operation = next(
        item for item in saved_operations
        if item["operation_id"] != valid_started.operation_id
    )
    partial_ids = partial_operation["instance_ids"]
    partial_records = [store.read_instance(item) for item in partial_ids]
    assert {record["phase"] for record in partial_records} == {
        FixturePhase.READY.value,
    }
    assert partial_operation["phase"] == FixturePhase.INTENT.value
    beta_record = next(
        record for record in partial_records if record["fixture_id"] == "beta"
    )
    beta_marker = (
        Path(beta_record["context"]["private_directory"]) / ".codegrinder-owner"
    )
    beta_marker.write_text("{}", encoding="utf-8")
    beta_marker.chmod(0o600)
    assert fixture_lifecycle._scratch_state(store, beta_record) is (
        fixture_lifecycle._ScratchState.UNPROVEN
    )
    lock = state / "runner.lock"
    lock.unlink(missing_ok=True)
    before = _state_tree_snapshot(state)
    durable_before = all_file_bytes(state)
    status_provider = FakeOwnedProvider([])
    status_provider.statuses.update({
        record["instance_id"]: FixtureStatus.READY for record in partial_records
    })
    status_provider.statuses[valid_instance_id] = FixtureStatus.READY
    status_controller, _ = make_controller(
        tmp_path,
        repo,
        specs,
        providers={"podman-compose": status_provider},
        state=state,
    )
    status = status_controller.status()
    assert status_provider.calls("inspect") == [("gamma", valid_instance_id)]
    assert status_provider.calls("provision") == []
    assert status_provider.calls("destroy") == []
    assert not lock.exists()
    assert _state_tree_snapshot(state) == before
    by_fixture = {entry["fixture_id"]: entry for entry in status["fixtures"]}
    assert by_fixture["gamma"]["saved_phase"] == FixturePhase.READY.value
    assert by_fixture["gamma"]["live_status"] == FixtureStatus.READY.value
    assert by_fixture["gamma"]["error_code"] is None
    for fixture_id in ("alpha", "beta"):
        assert by_fixture[fixture_id]["phase"] == FixturePhase.UNCERTAIN.value
        assert by_fixture[fixture_id]["saved_phase"] == FixturePhase.UNCERTAIN.value
        assert by_fixture[fixture_id]["live_status"] == "UNKNOWN"
        assert by_fixture[fixture_id]["error_code"] == "FIXTURE_RECORD_INVALID"
    rendered = render_status(status)
    assert "fixture=gamma" in rendered and "phase=READY" in rendered
    assert "fixture=alpha" in rendered and "fixture=beta" in rendered
    assert "phase=UNCERTAIN" in rendered
    assert "error_code=FIXTURE_RECORD_INVALID" in rendered
    assert "{}" not in rendered

    refusal_provider = FakeOwnedProvider([])
    refusal_provider.statuses[valid_instance_id] = FixtureStatus.READY
    refusal_controller, _ = make_controller(
        tmp_path,
        repo,
        specs,
        providers={"podman-compose": refusal_provider},
        state=state,
    )
    for selection in (["alpha"], ["beta"], ["alpha", "beta"]):
        with pytest.raises(FixtureLifecycleError) as exc:
            refusal_controller.stop(selection)
        assert exc.value.code == "FIXTURE_RECORD_INVALID"
    assert all_file_bytes(state) == durable_before
    assert refusal_provider.ledger == []
    with pytest.raises(FixtureLifecycleError) as exc:
        refusal_controller.start(["gamma"])
    assert exc.value.code == "FIXTURE_RECORD_INVALID"
    assert all_file_bytes(state) == durable_before
    assert refusal_provider.ledger == []
    results = refusal_controller.reconcile()
    assert results
    assert any(
        item.operation_id == partial_operation["operation_id"]
        and item.phase == FixturePhase.UNCERTAIN.value
        and item.code == "FIXTURE_RECORD_INVALID"
        and not item.cleaned
        for item in results
    )
    assert any(
        item.operation_id == valid_started.operation_id
        and item.phase == FixturePhase.READY.value
        and item.active
        for item in results
    )
    assert all_file_bytes(state) == durable_before
    assert refusal_provider.ledger == []


def test_f1_valid_status_controls_and_absent_scratch_intent(tmp_path):
    repo = make_repo(tmp_path)
    specs = owned_specs("alpha", "beta")

    # Valid live READY multi-fixture operation remains admitted.
    ready_state = tmp_path / "valid-ready"
    ready_provider = FakeOwnedProvider([])
    ready_controller, _ = make_controller(
        tmp_path,
        repo,
        specs,
        providers={"podman-compose": ready_provider},
        state=ready_state,
    )
    ready_started = ready_controller.start(["alpha", "beta"])
    ready_store = StandaloneStore(ready_state)
    ready_operation = ready_store.read_operation(ready_started.operation_id)
    ready_status_provider = FakeOwnedProvider([])
    ready_status_provider.statuses.update({
        instance_id: FixtureStatus.READY
        for instance_id in ready_operation["instance_ids"]
    })
    ready_status_controller, _ = make_controller(
        tmp_path,
        repo,
        specs,
        providers={"podman-compose": ready_status_provider},
        state=ready_state,
    )
    (ready_state / "runner.lock").unlink(missing_ok=True)
    status = ready_status_controller.status()
    assert {entry["saved_phase"] for entry in status["fixtures"]} == {"READY"}
    assert {entry["live_status"] for entry in status["fixtures"]} == {"READY"}
    assert all(entry["error_code"] is None for entry in status["fixtures"])
    assert len(ready_status_provider.calls("inspect")) == 2
    assert ready_status_provider.calls("provision") == []
    assert ready_status_provider.calls("destroy") == []
    rendered = render_status(status)
    assert "phase=READY" in rendered and "live=READY" in rendered
    assert "UNCERTAIN" not in rendered

    # Genuine scratch-free CLEANED owned operation remains cleaned.
    cleaned_state = tmp_path / "valid-cleaned"
    cleaned_provider = FakeOwnedProvider([])
    cleaned_controller, _ = make_controller(
        tmp_path,
        repo,
        specs,
        providers={"podman-compose": cleaned_provider},
        state=cleaned_state,
    )
    cleaned_started = cleaned_controller.start(["alpha"])
    cleaned_controller.stop(["alpha"])
    cleaned_store = StandaloneStore(cleaned_state)
    cleaned_operation = cleaned_store.read_operation(cleaned_started.operation_id)
    cleaned_instance_id = cleaned_operation["instance_ids"][0]
    assert cleaned_operation["phase"] == FixturePhase.CLEANED.value
    assert cleaned_store.read_instance(cleaned_instance_id)["phase"] == (
        FixturePhase.CLEANED.value
    )
    cleaned_status_provider = FakeOwnedProvider([])
    cleaned_status_provider.statuses[cleaned_instance_id] = FixtureStatus.ABSENT
    cleaned_status_controller, _ = make_controller(
        tmp_path,
        repo,
        specs,
        providers={"podman-compose": cleaned_status_provider},
        state=cleaned_state,
    )
    cleaned_status = cleaned_status_controller.status()
    assert cleaned_status_provider.calls("inspect") == [("alpha", cleaned_instance_id)]
    assert cleaned_status_provider.calls("provision") == []
    assert cleaned_status_provider.calls("destroy") == []
    cleaned_entry = cleaned_status["fixtures"][0]
    assert cleaned_entry["saved_phase"] == FixturePhase.CLEANED.value
    assert cleaned_entry["live_status"] == FixtureStatus.ABSENT.value
    assert cleaned_entry["error_code"] is None
    cleaned_rendered = render_status(cleaned_status)
    assert "phase=CLEANED" in cleaned_rendered
    assert "live=ABSENT" in cleaned_rendered
    assert "UNCERTAIN" not in cleaned_rendered

    # Genuine pre-scratch INTENT with absent scratch is not invalid evidence.
    intent_state = tmp_path / "valid-intent"
    intent_provider = FakeOwnedProvider([])
    intent_controller, _ = make_controller(
        tmp_path,
        repo,
        specs,
        providers={"podman-compose": intent_provider},
        state=intent_state,
    )

    def crash_before_scratch(_operation_id, _instance_id):
        raise SimulatedCrash("before scratch creation")

    intent_controller.store.private_directory = crash_before_scratch  # type: ignore[method-assign]
    with pytest.raises(SimulatedCrash):
        intent_controller.start(["alpha"])
    del intent_controller.store.private_directory
    intent_store = StandaloneStore(intent_state)
    intent_operations = [
        json.loads(path.read_text(encoding="utf-8"))
        for path in intent_store.operation_paths()
    ]
    assert len(intent_operations) == 1
    intent_operation = intent_operations[0]
    assert intent_operation["phase"] == FixturePhase.INTENT.value
    intent_instance_id = intent_operation["instance_ids"][0]
    intent_record = intent_store.read_instance(intent_instance_id)
    assert intent_record["phase"] == FixturePhase.INTENT.value
    assert fixture_lifecycle._scratch_state(intent_store, intent_record) is (
        fixture_lifecycle._ScratchState.ABSENT
    )
    (intent_state / "runner.lock").unlink(missing_ok=True)
    intent_before = _state_tree_snapshot(intent_state)
    intent_status_provider = FakeOwnedProvider([])
    intent_status_provider.statuses[intent_instance_id] = FixtureStatus.ABSENT
    intent_status_controller, _ = make_controller(
        tmp_path,
        repo,
        specs,
        providers={"podman-compose": intent_status_provider},
        state=intent_state,
    )
    intent_status = intent_status_controller.status()
    assert intent_status_provider.calls("inspect") == [
        ("alpha", intent_instance_id)
    ]
    assert intent_status_provider.calls("provision") == []
    assert intent_status_provider.calls("destroy") == []
    assert not (intent_state / "runner.lock").exists()
    assert _state_tree_snapshot(intent_state) == intent_before
    intent_entry = intent_status["fixtures"][0]
    assert intent_entry["saved_phase"] == FixturePhase.INTENT.value
    assert intent_entry["live_status"] == FixtureStatus.ABSENT.value
    assert intent_entry["error_code"] is None
    intent_rendered = render_status(intent_status)
    assert "phase=INTENT" in intent_rendered
    assert "FIXTURE_RECORD_INVALID" not in intent_rendered

    # External check-only status remains UNKNOWN without provider inspection.
    external_specs = {"probe": external_probe_spec("probe")}
    ambient = {
        "PROBE_ENDPOINT": "http://127.0.0.1:9",
        "PROBE_REGION": "us-east-1",
        "PROBE_ACCESS": "CG" + "a" * 32,
        "PROBE_SECRET": "s" * 64,
    }
    external_ledger: list[tuple] = []
    external_controller, _ = make_controller(
        tmp_path,
        repo,
        external_specs,
        providers={"external": FakeExternalProvider(external_ledger)},
        state=tmp_path / "valid-external",
        ambient=ambient,
    )
    external_started = external_controller.check(["probe"])
    assert external_started.status == "CHECKED"
    external_status_provider = FakeExternalProvider([])
    external_status_controller, _ = make_controller(
        tmp_path,
        repo,
        external_specs,
        providers={"external": external_status_provider},
        state=tmp_path / "valid-external",
        ambient=ambient,
    )
    external_status = external_status_controller.status()
    assert external_status_provider.calls("inspect") == []
    external_entry = external_status["fixtures"][0]
    assert external_entry["saved_phase"] == FixturePhase.CLEANED.value
    assert external_entry["live_status"] == "UNKNOWN"
    assert external_entry["error_code"] is None
