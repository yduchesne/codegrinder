"""Read-only fixture diagnostics tests for explain and internal status boundaries."""
from __future__ import annotations

import contextlib
import copy
import errno
import io
import json
import os
import shutil
import stat
from dataclasses import replace
from pathlib import Path

import pytest

from codegrinder import (
    cli,
    diagnostic_state,
    diagnostics,
    engine,
    fixture_diagnostics,
    fixture_lifecycle,
    fixture_probes,
)
from codegrinder.atomic_store import _atomic_bytes
from codegrinder.config import load_config
from codegrinder.fixture_compose import RestrictedComposeCompiler, TrustedBindingAllocator
from codegrinder.fixture_lifecycle import (
    FixtureManager,
    FixturePhase,
    FixtureRegistry,
    FixtureStatus,
    FixtureStore,
    _fixture_record_bytes,
    _source_record,
    _spec_snapshot,
    _sha256,
)
from codegrinder.fixture_standalone import (
    PURPOSE_START,
    StandaloneStore,
    render_status,
    standalone_state_directory,
)
from fixture_podman_support import make_repo, spec_for
from test_fixture_standalone import FakeOwnedProvider, external_probe_spec, make_controller, owned_specs


ROADMAP_TEMPLATE = """# Fixture roadmap

version: 2
roadmap-revision: v1
base-branch: main
command-timeout-seconds: 60
merge-mode: manual
required-checks:
- tests

## P1: Fixture diagnostics

### Goal
Exercise read-only fixture diagnostics.

### Dependencies
- none

### Acceptance
- Fixture evidence is inspected safely.

### Allowed Paths
- src/**

{fixtures}### Checks
- true
"""

OWNED_FIXTURE_TOML = '''[fixtures.rustfs]
provider = "podman-compose"
startup_timeout_seconds = 60

[fixtures.rustfs.settings]
compose_file = "fixtures/rustfs/compose.yaml"
service = "rustfs"

[fixtures.rustfs.settings.ports]
RUSTFS_PORT = 9000
RUSTFS_CONSOLE_PORT = 9001

[fixtures.rustfs.settings.generated_env]
RUSTFS_ACCESS_KEY = "access-key"
RUSTFS_SECRET_KEY = "random-secret"

[fixtures.rustfs.readiness]
type = "s3"
health_path = "/health"
endpoint = "${endpoint.RUSTFS_PORT}"
region = "us-east-1"
access_key = "${generated.RUSTFS_ACCESS_KEY}"
secret_key = "${generated.RUSTFS_SECRET_KEY}"

[fixtures.rustfs.exports]
RUSTFS_ENDPOINT = "${endpoint.RUSTFS_PORT}"
RUSTFS_REGION = "us-east-1"
RUSTFS_BUCKET = "${namespace}"
RUSTFS_ACCESS_KEY = "${generated.RUSTFS_ACCESS_KEY}"
RUSTFS_SECRET_KEY = "${generated.RUSTFS_SECRET_KEY}"
'''

EXTERNAL_LEAKY_TOML = '''[fixtures.safe]
provider = "external"
startup_timeout_seconds = 45

[fixtures.safe.settings]
environment = ["SAFE_ENDPOINT"]
isolation = { mode = "probe-only" }

[fixtures.safe.readiness]
type = "http"
endpoint = "http://configuration-literal-sentinel.invalid:9999"
health_path = "/configuration-literal-health-sentinel"
'''


def roadmap_text(*, fixtures: tuple[str, ...] = ("rustfs",)) -> str:
    section = ""
    if fixtures:
        section = "### Fixtures\n" + "".join(f"- {item}\n" for item in fixtures) + "\n"
    return ROADMAP_TEMPLATE.format(fixtures=section)


def write_project(
    tmp_path: Path,
    *,
    config_text: str = OWNED_FIXTURE_TOML,
    fixtures: tuple[str, ...] = ("rustfs",),
    roadmap_override: str | None = None,
) -> tuple[Path, Path, Path]:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    (repo / ".git").mkdir(exist_ok=True)
    roadmap = repo / "roadmap.md"
    if roadmap_override is not None:
        roadmap.write_text(roadmap_override, encoding="utf-8")
    else:
        roadmap.write_text(roadmap_text(fixtures=fixtures), encoding="utf-8")
    guide = repo / "guide.md"
    guide.write_text("Guide\n", encoding="utf-8")
    conf = repo / "grind.toml"
    conf.write_text(
        '[plan.roadmap]\npath = "roadmap.md"\n[plan.guide]\npath = "guide.md"\n'
        + config_text,
        encoding="utf-8",
    )
    return repo, conf, roadmap


def prepare_owned_journal(
    tmp_path: Path,
    *,
    state: Path,
    repo=None,
    operation_id: str = "P1-00000001",
    pr_id: str = "P1",
    stage: str = "VERIFY",
    fixture_id: str = "rustfs",
) -> tuple[Path, object, FixtureStore, dict, list[dict]]:
    if repo is None or not hasattr(repo, "selection"):
        repo = make_repo(tmp_path)
    provider = FakeOwnedProvider([])
    registry = FixtureRegistry({"podman-compose": provider}, v2_only={"podman-compose"})
    manager = FixtureManager(state_dir=state, registry=registry)
    allocator = TrustedBindingAllocator(
        lambda variables: list(range(47000, 47000 + len(variables)))
    )
    specs = {fixture_id: spec_for(fixture_id)}
    with engine.single_runner(state):
        manager.prepare_v2(
            operation_id=operation_id,
            pr_id=pr_id,
            stage=stage,
            fixture_ids=[fixture_id],
            specs=specs,
            selection=repo.selection(),
            attestor=RestrictedComposeCompiler(),
            allocator=allocator,
            ambient={},
        )
    store = FixtureStore(state)
    operation = store.read_operation(operation_id)
    assert operation is not None
    records = [store.read_instance(item) for item in operation["instance_ids"]]
    assert all(record is not None for record in records)
    return state, repo, store, operation, records


def prepare_multi_fixture_journal(
    tmp_path: Path,
    *,
    state: Path,
    repo=None,
    fixture_ids: tuple[str, ...] = ("rustfs", "other"),
    operation_id: str = "P1-00000001",
    pr_id: str = "P1",
    stage: str = "VERIFY",
) -> tuple[Path, object, FixtureStore, dict, list[dict]]:
    if repo is None or not hasattr(repo, "selection"):
        repo = make_repo(tmp_path)
    provider = FakeOwnedProvider([])
    registry = FixtureRegistry({"podman-compose": provider}, v2_only={"podman-compose"})
    manager = FixtureManager(state_dir=state, registry=registry)
    next_port = [47100]

    def allocate(variables):
        values = list(range(next_port[0], next_port[0] + len(variables)))
        next_port[0] += len(variables) + 1
        return values

    allocator = TrustedBindingAllocator(allocate)
    specs = {
        fixture_id: spec_for(fixture_id, export_prefix=f"{fixture_id.upper()}_")
        for fixture_id in fixture_ids
    }
    with engine.single_runner(state):
        manager.prepare_v2(
            operation_id=operation_id,
            pr_id=pr_id,
            stage=stage,
            fixture_ids=list(fixture_ids),
            specs=specs,
            selection=repo.selection(),
            attestor=RestrictedComposeCompiler(),
            allocator=allocator,
            ambient={},
        )
    store = FixtureStore(state)
    operation = store.read_operation(operation_id)
    assert operation is not None
    records = [store.read_instance(item) for item in operation["instance_ids"]]
    assert all(record is not None for record in records)
    return state, repo, store, operation, records


def valid_v2_attempt(
    operation: dict,
    records: list[dict],
    *,
    include_claim: bool = True,
    include_redacted_operation: bool = False,
    redacted_operation: dict | None = None,
) -> dict:
    fixture_ids = [record["fixture_id"] for record in records]
    record: dict = {
        "id": operation["operation_id"],
        "pr_id": operation["pr_id"],
        "stage": operation["stage"],
        "status": "SUCCEEDED",
        "fixture_ids": fixture_ids,
    }
    if include_claim:
        record["fixture_operation_claim"] = {
            "operation_id": operation["operation_id"],
            "pr_id": operation["pr_id"],
            "stage": operation["stage"],
            "schema": operation["schema"],
            "fixture_ids": fixture_ids,
            "selection": copy.deepcopy(operation["trusted_selection"]),
        }
    if include_redacted_operation:
        record["fixture_operation"] = copy.deepcopy(redacted_operation)
    return record


def valid_match_state(
    operation: dict,
    records: list[dict],
    *,
    pr_id: str = "P1",
    pr_stage: str = "CODE",
    execution: dict | None = None,
    selection: dict | None = None,
) -> dict:
    fixture_ids = [record["fixture_id"] for record in records]
    if selection is None:
        selection = {
            "version": 1,
            "cli_additions": [],
            "effective": fixture_ids,
        }
    if execution is None:
        execution = valid_v2_attempt(operation, records)
    return {
        "prs": {
            pr_id: {
                "stage": pr_stage,
                "fixture_selection": selection,
                "execution": execution,
            },
        },
    }


def rewrite_record(store: FixtureStore, operation: dict | None = None,
                   instances: list[dict] | None = None) -> None:
    with engine.single_runner(store.state_dir):
        if operation is not None:
            store.write_operation(operation)
        for record in instances or []:
            store.write_instance(record)


def run_explain(
    repo: Path,
    state: Path,
    *args: str,
) -> str:
    previous = Path.cwd()
    os.chdir(repo)
    try:
        output = io.StringIO()
        with (
            pytest.MonkeyPatch.context() as patch,
        ):
            patch.setattr(cli, "_repo_root", lambda: repo)
            patch.setattr(cli, "state_directory", lambda _repo, _roadmap: state)
            with contextlib.redirect_stdout(output):
                assert cli.main(["explain", *args]) == 0
        return output.getvalue()
    finally:
        os.chdir(previous)


def snapshot_tree(root: Path | None) -> tuple:
    if root is None or not root.exists():
        return ()
    items = []
    for path in sorted(root.rglob("*")):
        info = path.lstat()
        if path.is_symlink():
            items.append((str(path.relative_to(root)), "symlink", os.readlink(path)))
        elif stat.S_ISDIR(info.st_mode):
            items.append((str(path.relative_to(root)), stat.S_IMODE(info.st_mode), "dir"))
        else:
            items.append((str(path.relative_to(root)), stat.S_IMODE(info.st_mode), path.read_bytes()))
    return tuple(items)


def assert_redacted(output: str, sentinels: tuple[str, ...]) -> None:
    for sentinel in sentinels:
        assert sentinel not in output, f"unredacted sentinel leaked: {sentinel}"


# ---------------------------------------------------------------------------
# T1: detailed fixture view and category composition
# ---------------------------------------------------------------------------


def test_t1_valid_v2_fixture_details_and_all_composition(tmp_path):
    repo, conf, roadmap = write_project(tmp_path)
    state = tmp_path / "state"
    _, _, store, operation, records = prepare_owned_journal(
        tmp_path, state=state, repo=repo,
    )
    # Record a reached cleanup disposition and launched workload.
    cleaned = copy.deepcopy(operation)
    cleaned["phase"] = FixturePhase.CLEANED.value
    cleaned["workload"] = {
        "launched": True,
        "process": {"pid": 1234, "boot_id": "00000000-0000-0000-0000-000000000000",
                    "start_ticks": "1"},
    }
    cleaned["cleanup"] = {
        "cleaned_instance_ids": list(operation["instance_ids"]),
        "retained_instance_ids": [],
    }
    instance = copy.deepcopy(records[0])
    instance["phase"] = FixturePhase.CLEANED.value
    instance["cleanup"] = {"kind": "OWNED", "destroyed": True, "disposition": "DESTROYED"}
    rewrite_record(store, cleaned, [instance])
    state_payload = {
        "prs": {
            "P1": {
                "stage": "CODE",
                "fixture_selection": {
                    "version": 1,
                    "cli_additions": [],
                    "effective": ["rustfs"],
                },
                "execution": {
                    "id": operation["operation_id"],
                    "pr_id": "P1",
                    "stage": "VERIFY",
                    "status": "SUCCEEDED",
                    "fixture_ids": ["rustfs"],
                    "fixture_operation_claim": {
                        "operation_id": operation["operation_id"],
                        "pr_id": "P1",
                        "stage": "VERIFY",
                        "schema": operation["schema"],
                        "fixture_ids": ["rustfs"],
                        "selection": operation["trusted_selection"],
                    },
                },
            },
        },
    }
    (state / "state.json").write_text(json.dumps(state_payload), encoding="utf-8")
    before = snapshot_tree(state)
    expected_instance = instance
    detail = run_explain(repo, state, "-c", "fixtures", "-d")
    assert "Fixture diagnostics (fixtures)" in detail
    assert "Definitions: 1 validated declaration(s)" in detail
    assert "rustfs | provider=podman-compose timeout=60s readiness=s3 isolation=N/A" in detail
    assert "exports=5" in detail and "environment=4" in detail
    assert "Current roadmap requirement: rustfs" in detail
    assert "Saved PR-cycle selection: additions=[none] effective=[rustfs]" in detail
    assert "Attempt recorded fixture IDs: [rustfs]" in detail
    assert "Recorded fixture operation: MATCH (recorded fixture operation)" in detail
    assert "Saved phase: CLEANED (recorded; not live)" in detail
    assert "Workload launched: true" in detail
    assert "Cleanup disposition: cleaned=1 retained=0" in detail
    assert "Ownership: ATTEMPT" in detail
    assert f"commit={operation['trusted_selection']['commit']}" in detail
    assert f"provenance_sha256={_sha256(operation['trusted_selection'])}" in detail
    assert f"source_content_sha256={expected_instance['source_pin']['content_sha256']}" in detail
    assert f"blob_oid={expected_instance['source_pin']['blob_oid']}" in detail
    assert f"topology_digest={expected_instance['topology_digest']}" in detail
    assert f"binding_digest={expected_instance['binding_digest']}" in detail
    assert f"spec_sha256={expected_instance['spec_sha256']}" in detail
    assert "source_path=[redacted]" in detail
    assert "cleanup=DESTROYED" in detail
    assert snapshot_tree(state) == before

    all_output = run_explain(repo, state, "--all")
    assert all_output.count("Fixture diagnostics (fixtures)") == 1
    assert all_output.index("State diagnostics (state)") < all_output.index(
        "Fixture diagnostics (fixtures)"
    )
    # Focused config and plain overview never collect fixture journals.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            fixture_diagnostics,
            "_scan_workflow_journal",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("fixture journal read")),
        )
        assert "Configuration diagnostics (config)" in run_explain(repo, state, "-c", "config")
        assert "Workflow overview" in run_explain(repo, state)
    assert "Fixture diagnostics (fixtures)" not in run_explain(repo, state, "-c", "config")
    assert snapshot_tree(state) == before


# ---------------------------------------------------------------------------
# T2: no forbidden effect and public gate still closed
# ---------------------------------------------------------------------------


def test_t2_list_and_explain_have_no_forbidden_effects(tmp_path, monkeypatch):
    repo, conf, roadmap = write_project(tmp_path)
    state = tmp_path / "state"
    prepare_owned_journal(tmp_path, state=state, repo=repo)
    (state / "state.json").write_text(json.dumps({"prs": {}}), encoding="utf-8")
    before = snapshot_tree(state)
    project_before = snapshot_tree(tmp_path / "repo")

    def forbidden(*_args, **_kwargs):
        raise AssertionError("forbidden fixture effect")

    forbidden_targets = [
        (engine, "single_runner"),
        (engine, "DefaultOrchestrator"),
        (fixture_lifecycle, "FixtureManager"),
        (fixture_lifecycle, "FixtureRecovery"),
        (fixture_lifecycle, "_provider_call"),
        (fixture_lifecycle, "FixtureStore"),
        (fixture_lifecycle, "runner_lock"),
        (fixture_probes, "probe_health"),
        (fixture_probes, "probe_s3_list"),
        (fixture_probes, "probe_s3_head_absent"),
        (cli, "single_runner"),
        (cli, "DefaultOrchestrator"),
    ]
    # FixtureStore is only used for path derivation and validators; replace its
    # mutating/locking methods while keeping read-only canonical path helpers.
    original_store = fixture_lifecycle.FixtureStore
    for module, name in forbidden_targets:
        if name == "FixtureStore":
            continue
        if hasattr(module, name):
            monkeypatch.setattr(module, name, forbidden)
    for method in ("require_runner_lock", "write_operation", "write_instance",
                   "private_directory", "_ensure_root", "new_instance_id"):
        monkeypatch.setattr(original_store, method, forbidden, raising=False)
    monkeypatch.setattr(fixture_lifecycle, "_provider_status", forbidden, raising=False)
    monkeypatch.setattr(fixture_lifecycle, "_provider_call", forbidden, raising=False)

    previous = Path.cwd()
    os.chdir(repo)
    try:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            assert cli.main(["fixtures", "list"]) == 0
        assert "rustfs\tpodman-compose" in out.getvalue()
        for args in (("-c", "fixtures"), ("-c", "fixtures", "-d"), ("--all", "-d"),
                     ("-c", "config"), ()):
            output = run_explain(repo, state, *args)
            assert "STOP:" not in output
        # Public status is read-only and stop refuses a missing record
        # without acquiring a lease, writing state or consulting providers.
        standalone_state = tmp_path / "standalone"
        monkeypatch.setattr(cli, "_repo_root", lambda: repo)
        monkeypatch.setattr(cli, "standalone_state_directory", lambda _repo: standalone_state)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            assert cli.main(["fixtures", "status"]) == 0
        assert "No standalone fixture records." in out.getvalue()
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            assert cli.main(["fixtures", "stop", "rustfs"]) == 2
        assert "FIXTURE_OPERATION_NOT_FOUND" in err.getvalue()
        assert not standalone_state.exists()
    finally:
        os.chdir(previous)
    assert snapshot_tree(state) == before
    assert snapshot_tree(tmp_path / "repo") == project_before


# ---------------------------------------------------------------------------
# T3: allowlisted rendering and targeted redaction control
# ---------------------------------------------------------------------------


def test_t3_redaction_allowlist_and_unfiltered_negative_control(tmp_path, monkeypatch):
    sentinels = (
        "AMBIENT-CREDENTIAL-SENTINEL-7a1",
        "configuration-literal-sentinel",
        "SOURCE-PATH-SENTINEL-9b2",
        "ERROR-TEXT-SENTINEL-3c4",
        "HANDLE-RECEIPT-SENTINEL-5d6",
        "MALFORMED-JSON-SENTINEL-8e9",
    )
    repo = make_repo(tmp_path, name="SOURCE-PATH-SENTINEL-9b2")
    # Add a malformed source-path declaration literal in config while keeping
    # valid declarations for the safe fields.
    repo_dir = repo.root
    (repo_dir / ".git").mkdir(exist_ok=True)
    roadmap = repo_dir / "roadmap.md"
    roadmap.write_text(roadmap_text(fixtures=("safe",)), encoding="utf-8")
    guide = repo_dir / "guide.md"
    guide.write_text("Guide\n", encoding="utf-8")
    conf = repo_dir / "grind.toml"
    conf.write_text(
        '[plan.roadmap]\npath = "roadmap.md"\n[plan.guide]\npath = "guide.md"\n'
        + EXTERNAL_LEAKY_TOML
        + OWNED_FIXTURE_TOML,
        encoding="utf-8",
    )
    state = tmp_path / "state"
    # Valid v2 owned operation whose root path and handle carry sentinels.
    _, _, store, operation, records = prepare_owned_journal(
        tmp_path, state=state, repo=repo, operation_id="P1-00000001",
        fixture_id="rustfs",
    )
    instance = copy.deepcopy(records[0])
    instance["handle"] = {
        "fixture_id": instance["fixture_id"],
        "provider": instance["provider"],
        "instance_id": instance["instance_id"],
        "ownership": instance["ownership"],
        "resource_ids": ["HANDLE-RECEIPT-SENTINEL-5d6"],
    }
    # A private receipt-like file outside the opened record directories.
    private = state / "fixtures" / "private" / instance["instance_id"]
    private.mkdir(parents=True, exist_ok=True, mode=0o700)
    (private / "receipt.json").write_text(
        json.dumps({"secret": "HANDLE-RECEIPT-SENTINEL-5d6",
                    "source": "SOURCE-PATH-SENTINEL-9b2"}),
        encoding="utf-8",
    )
    (private / "receipt.json").chmod(0o600)
    rewrite_record(store, None, [instance])
    # Malformed JSON record with an untrusted sentinel that must never echo.
    malformed = state / "fixtures" / "operations" / ("a" * 64 + ".json")
    malformed.write_text(
        '{"schema": "codegrinder.fixture.lifecycle/2", "secret": "MALFORMED-JSON-SENTINEL-8e9"',
        encoding="utf-8",
    )
    malformed.chmod(0o600)
    # Malformed error text sentinel in a second invalid record.
    bad_error = state / "fixtures" / "instances" / ("b" * 32 + ".json")
    bad_error.write_text(
        json.dumps({"schema": "codegrinder.fixture.lifecycle/2",
                    "instance_id": "b" * 32,
                    "operation_id": "P1-VERIFY-00000001",
                    "error": {"code": "ERROR-TEXT-SENTINEL-3c4", "phase": "READY"}}),
        encoding="utf-8",
    )
    bad_error.chmod(0o600)
    state_payload = {
        "prs": {
            "P1": {
                "stage": "VERIFY",
                "execution": {"id": operation["operation_id"], "fixture_ids": ["rustfs"]},
            }
        }
    }
    (state / "state.json").write_text(json.dumps(state_payload), encoding="utf-8")

    monkeypatch.setenv("SAFE_ENDPOINT", "AMBIENT-CREDENTIAL-SENTINEL-7a1")
    monkeypatch.setattr(
        fixture_lifecycle,
        "_ambient_snapshot",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("ambient read")),
    )
    output = run_explain(repo_dir, state, "-c", "fixtures", "-d")
    assert_redacted(output, sentinels)
    assert "safe | provider=external timeout=45s readiness=http isolation=probe-only" in output
    assert "rustfs | provider=podman-compose" in output
    assert "Operation P1-00000001" in output
    assert "HANDLE-RECEIPT-SENTINEL-5d6" not in output

    # Disposable negative control: an unfiltered render of the same record
    # must fail the identical sentinel assertion, proving the oracle detects a
    # real leak rather than passing trivially.
    def unfiltered_render(raw_record: dict) -> str:
        return "\n".join([
            raw_record["trusted_selection"]["root"],
            raw_record["handle"]["resource_ids"][0],
            json.dumps({"error": "ERROR-TEXT-SENTINEL-3c4"}),
            "MALFORMED-JSON-SENTINEL-8e9",
        ])

    with pytest.raises(AssertionError):
        assert_redacted(unfiltered_render(instance), sentinels)


# ---------------------------------------------------------------------------
# T4: absent, malformed and conflicting evidence
# ---------------------------------------------------------------------------


def test_t4_distinct_missing_invalid_and_conflicting_outputs(tmp_path):
    repo, conf, roadmap = write_project(tmp_path)
    config = load_config(conf, cwd=repo)
    guide = repo / "guide.md"
    no_state = diagnostics.explain(
        config, repo=repo, state_dir=None, roadmap=roadmap, guide=guide,
        categories=("fixtures",), details=True,
    )
    assert "N/A (no workflow state directory)" in no_state

    missing_state = tmp_path / "missing-state"
    no_fixture = diagnostics.explain(
        config, repo=repo, state_dir=missing_state, roadmap=roadmap, guide=guide,
        categories=("fixtures",), details=True,
    )
    assert "N/A (workflow state directory not initialized)" in no_fixture

    uninitialized_state = tmp_path / "uninitialized-state"
    uninitialized_state.mkdir(mode=0o700)
    uninitialized = diagnostics.explain(
        config, repo=repo, state_dir=uninitialized_state, roadmap=roadmap,
        guide=guide, categories=("fixtures",), details=True,
    )
    assert "Workflow fixture journal: N/A (fixture journal not initialized)" in uninitialized
    for absent in (no_state, no_fixture, uninitialized):
        assert "WARNING: manual reconciliation required for fixture evidence" not in absent

    empty_state = tmp_path / "empty-state"
    (empty_state / "fixtures" / "operations").mkdir(parents=True, mode=0o700)
    (empty_state / "fixtures" / "instances").mkdir(parents=True, mode=0o700)
    empty_state.chmod(0o700)
    for path in empty_state.rglob("*"):
        if path.is_dir():
            path.chmod(0o700)
    emptied = diagnostics.explain(
        config, repo=repo, state_dir=empty_state, roadmap=roadmap, guide=guide,
        categories=("fixtures",), details=True,
    )
    assert "PRESENT (empty)" in emptied
    assert "WARNING: manual reconciliation required for fixture evidence" not in emptied
    assert "PASS" not in emptied and "Saved phase: READY" not in emptied

    no_roadmap_config = replace(config, roadmap_path=None)
    no_roadmap = diagnostics.explain(
        no_roadmap_config, repo=repo, state_dir=empty_state, roadmap=None, guide=guide,
        categories=("fixtures",), details=True,
    )
    assert "Current roadmap fixture requirements: N/A (roadmap not configured)" in no_roadmap

    malformed_roadmap_path = repo / "bad-roadmap.md"
    malformed_roadmap_path.write_text("not a valid roadmap", encoding="utf-8")
    bad_roadmap = diagnostics.explain(
        config, repo=repo, state_dir=empty_state, roadmap=malformed_roadmap_path,
        guide=guide, categories=("fixtures",), details=True,
    )
    assert "Current roadmap fixture requirements: UNAVAILABLE (roadmap parsing failed)" in bad_roadmap

    # A malformed roadmap does not suppress independently readable saved
    # fixture selection or workflow journal evidence.
    saved_state = tmp_path / "saved-bad-roadmap"
    saved_state.mkdir(mode=0o700)
    (saved_state / "fixtures" / "operations").mkdir(parents=True, mode=0o700)
    (saved_state / "fixtures" / "instances").mkdir(parents=True, mode=0o700)
    (saved_state / "fixtures").chmod(0o700)
    for path in saved_state.rglob("*"):
        if path.is_dir():
            path.chmod(0o700)
    (saved_state / "state.json").write_text(json.dumps({"prs": {
        "P1": {
            "stage": "PLAN",
            "fixture_selection": {
                "version": 1, "cli_additions": ["other"], "effective": ["rustfs", "other"],
            },
        },
    }}), encoding="utf-8")
    malformed_with_saved = diagnostics.explain(
        config, repo=repo, state_dir=saved_state, roadmap=malformed_roadmap_path,
        guide=guide, categories=("fixtures",), details=True,
    )
    assert "Current roadmap fixture requirements: UNAVAILABLE (roadmap parsing failed)" in malformed_with_saved
    assert "Saved PR-cycle selection: additions=[other] effective=[rustfs, other]" in malformed_with_saved

    # Current roadmap requirements must not overwrite saved per-cycle selection.
    state = tmp_path / "selection-state"
    state.mkdir(mode=0o700)
    (state / "fixtures" / "operations").mkdir(parents=True, mode=0o700)
    (state / "fixtures" / "instances").mkdir(parents=True, mode=0o700)
    (state / "fixtures").chmod(0o700)
    for path in state.rglob("*"):
        if path.is_dir():
            path.chmod(0o700)
    (state / "state.json").write_text(json.dumps({"prs": {
        "P1": {
            "stage": "PLAN",
            "fixture_selection": {
                "version": 1, "cli_additions": ["other"], "effective": ["rustfs", "other"],
            },
        },
    }}), encoding="utf-8")
    conflict = diagnostics.explain(
        config, repo=repo, state_dir=state, roadmap=roadmap, guide=guide,
        categories=("fixtures",), details=True,
    )
    assert "Current roadmap requirement: rustfs" in conflict
    assert "Saved PR-cycle selection: additions=[other] effective=[rustfs, other]" in conflict

    # Malformed saved selection is INVALID without echoing arbitrary values.
    sentinel = "MALFORMED-SELECTION-SENTINEL"
    state_bad = tmp_path / "bad-selection-state"
    state_bad.mkdir(mode=0o700)
    (state_bad / "fixtures" / "operations").mkdir(parents=True, mode=0o700)
    (state_bad / "fixtures" / "instances").mkdir(parents=True, mode=0o700)
    (state_bad / "fixtures").chmod(0o700)
    for path in state_bad.rglob("*"):
        if path.is_dir():
            path.chmod(0o700)
    (state_bad / "state.json").write_text(json.dumps({"prs": {
        "P1": {"stage": "PLAN", "fixture_selection": {"version": 1,
              "cli_additions": [sentinel], "effective": []}},
    }}), encoding="utf-8")
    invalid = diagnostics.explain(
        config, repo=repo, state_dir=state_bad, roadmap=roadmap, guide=guide,
        categories=("fixtures",), details=True,
    )
    assert "INVALID (malformed saved fixture selection)" in invalid
    assert sentinel not in invalid
    assert "WARNING: manual reconciliation required" in invalid
    # All four absent/malformed forms have distinct status text.
    assert len({line for line in (
        next(line for line in no_state.splitlines() if "Workflow fixture journal" in line),
        next(line for line in no_fixture.splitlines() if "Workflow fixture journal" in line),
        next(line for line in emptied.splitlines() if "Workflow fixture journal" in line),
        next(line for line in invalid.splitlines() if "Saved PR-cycle selection" in line),
    )}) == 4


# ---------------------------------------------------------------------------
# T5: bounded read boundary and malformed file matrix
# ---------------------------------------------------------------------------


def _journal_case(tmp_path: Path, name: str):
    repo, conf, roadmap = write_project(tmp_path / name)
    state = tmp_path / name / "state"
    _, _, store, operation, records = prepare_owned_journal(
        tmp_path / name, state=state, repo=repo,
    )
    return repo, state, store, operation, records


def _assert_uncertain_output(repo: Path, state: Path, *, sentinel: str | None = None) -> str:
    output = run_explain(repo, state, "-c", "fixtures", "-d")
    assert "WARNING: manual reconciliation required" in output
    assert "Saved phase: CLEANED" not in output
    assert "Saved phase: READY" not in output
    assert "phase=READY" not in output
    assert "phase=CLEANED" not in output
    assert "UNCERTAIN" in output or "INVALID" in output or "TRUNCATED" in output
    if sentinel is not None:
        assert sentinel not in output
    return output


@pytest.mark.parametrize("case", [
    "absent-instance", "wrong-filename", "duplicate-claim", "orphan-instance",
    "symlink", "overlarge", "nonprivate", "malformed-json", "over-limit",
])
def test_t5_malformed_journal_matrix_and_no_follow(tmp_path, case):
    repo, state, store, operation, records = _journal_case(tmp_path, case)
    fixture_instance = records[0]
    instance_path = store.instance_path(fixture_instance["instance_id"])
    sentinel = f"OUTSIDE-SENTINEL-{case}"
    if case == "absent-instance":
        instance_path.unlink()
    elif case == "wrong-filename":
        wrong = store.instances / ("f" * 32 + ".json")
        instance_path.rename(wrong)
    elif case == "duplicate-claim":
        duplicate = store.instances / ("e" * 32 + ".json")
        duplicate.write_bytes(instance_path.read_bytes())
        duplicate.chmod(0o600)
    elif case == "orphan-instance":
        orphan = copy.deepcopy(fixture_instance)
        orphan["instance_id"] = "d" * 32
        orphan["operation_id"] = "ORPHAN-OP"
        orphan["context"]["instance_id"] = "d" * 32
        orphan["context"]["private_directory"] = str(store.private / ("d" * 32))
        orphan_path = store.instance_path("d" * 32)
        orphan_path.write_text(json.dumps(orphan, sort_keys=True, indent=2) + "\n",
                               encoding="utf-8")
        orphan_path.chmod(0o600)
    elif case == "symlink":
        outside = tmp_path / "outside-sentinel.txt"
        outside.write_text(sentinel, encoding="utf-8")
        outside.chmod(0o600)
        instance_path.unlink()
        instance_path.symlink_to(outside)
    elif case == "overlarge":
        instance_path.write_text("{" + sentinel + ":" + " " * (1024 * 1024 + 10) + "}",
                                 encoding="utf-8")
        instance_path.chmod(0o600)
    elif case == "nonprivate":
        instance_path.chmod(0o644)
    elif case == "malformed-json":
        instance_path.write_text("{" + sentinel, encoding="utf-8")
        instance_path.chmod(0o600)
    elif case == "over-limit":
        for index in range(fixture_diagnostics.MAX_FIXTURE_DIRECTORY_ENTRIES):
            extra = store.instances / (f"{index:032x}.json")
            extra.write_text("{}", encoding="utf-8")
            extra.chmod(0o600)
    output = _assert_uncertain_output(repo, state, sentinel=sentinel)
    if case == "over-limit":
        assert "TRUNCATED" in output
        assert "PRESENT" not in output
    assert "FIXTURE_RECORD_INVALID" in output or "TRUNCATED" in output


def test_t5_concurrent_record_replacement_is_uncertain(tmp_path, monkeypatch):
    repo, state, store, operation, records = _journal_case(tmp_path, "concurrent")
    instance_path = store.instance_path(records[0]["instance_id"])
    original_bytes = instance_path.read_bytes()
    original_reader = fixture_diagnostics._read_strict_record
    mutated = []

    def replace_after_read(dir_fd, name):
        result = original_reader(dir_fd, name)
        if not mutated and name == instance_path.name:
            mutated.append(name)
            _atomic_bytes(instance_path, original_bytes)
        return result

    monkeypatch.setattr(fixture_diagnostics, "_read_strict_record", replace_after_read)
    output = run_explain(repo, state, "-c", "fixtures", "-d")
    assert mutated
    assert "UNCERTAIN (records changed during read)" in output
    assert "WARNING: manual reconciliation required" in output
    assert "Saved phase: READY" not in output
    assert "Saved phase: CLEANED" not in output


# ---------------------------------------------------------------------------
# T6: v1/v2 distinct provenance and mixed schema rejection
# ---------------------------------------------------------------------------


def write_v1_journal(state: Path, *, provider: str = "external",
                     fixture_id: str = "v1fix") -> tuple[str, str, dict, dict]:
    store = FixtureStore(state)
    operation_id = "P1-00000001"
    instance_id = "1" * 32
    if provider == "external":
        spec = external_probe_spec(fixture_id)
        ownership = "EXTERNAL"
    else:
        spec = spec_for(fixture_id)
        ownership = "ATTEMPT"
    snapshot = _spec_snapshot(spec)
    source = _source_record(store.state_dir, "candidate-revision")
    operation = {
        "schema": fixture_lifecycle.SCHEMA_V1,
        "operation_id": operation_id,
        "pr_id": "P1",
        "stage": "CODE",
        "trusted_source": dict(source),
        "instance_ids": [instance_id],
        "phase": FixturePhase.READY.value,
        "workload": {"launched": False, "process": None},
        "error": None,
    }
    instance = {
        "schema": fixture_lifecycle.SCHEMA_V1,
        "operation_id": operation_id,
        "pr_id": "P1",
        "stage": "CODE",
        "sequence": 0,
        "fixture_id": fixture_id,
        "provider": provider,
        "instance_id": instance_id,
        "ownership": ownership,
        "spec": snapshot,
        "spec_sha256": _sha256(snapshot),
        "trusted_source": dict(source),
        "context": {
            "instance_id": instance_id,
            "ownership": ownership,
            "trusted_root": str(store.state_dir),
            "private_directory": str(store.private / instance_id),
            "timeout_seconds": spec.startup_timeout_seconds,
        },
        "phase": FixturePhase.READY.value,
        "handle": None,
        "error": None,
        "cleanup": None,
    }
    with engine.single_runner(state):
        store.write_operation(operation)
        store.write_instance(instance)
    return operation_id, instance_id, operation, instance


def test_t6_v1_v2_provenance_and_mixed_schema(tmp_path):
    # Valid v1 record: provenance digest only, no topology claim or source text.
    v1_repo, v1_conf, v1_roadmap = write_project(tmp_path / "v1")
    v1_state = tmp_path / "v1" / "state"
    _, _, v1_op, _ = write_v1_journal(v1_state)
    v1_output = run_explain(v1_repo, v1_state, "-c", "fixtures", "-d")
    assert "Schema: codegrinder.fixture.lifecycle/1" in v1_output
    assert f"provenance_sha256={v1_op['trusted_source']['digest']}" in v1_output
    assert "Topology: N/A (v1)" in v1_output
    assert "candidate-revision" not in v1_output

    # Valid v2 record: validated digests and identities.
    v2_repo, _, _ = write_project(tmp_path / "v2")
    v2_state = tmp_path / "v2" / "state"
    _, _, store, operation, records = prepare_owned_journal(
        tmp_path / "v2", state=v2_state, repo=v2_repo,
    )
    instance = records[0]
    v2_output = run_explain(v2_repo, v2_state, "-c", "fixtures", "-d")
    assert "Schema: codegrinder.fixture.lifecycle/2" in v2_output
    for expected in (
        operation["trusted_selection"]["commit"],
        instance["source_pin"]["content_sha256"],
        instance["source_pin"]["blob_oid"],
        instance["topology_digest"],
        instance["binding_digest"],
        instance["spec_sha256"],
    ):
        assert expected in v2_output

    # Altered topology digest becomes uncertain and never prints untrusted path.
    altered = copy.deepcopy(instance)
    altered["topology_digest"] = "0" * 64
    altered["source_pin"]["path"] = "SOURCE-PATH-SENTINEL-UNTRUSTED"
    rewrite_record(store, None, [altered])
    bad_digest = run_explain(v2_repo, v2_state, "-c", "fixtures", "-d")
    assert "Saved phase: UNCERTAIN (recorded; not live)" in bad_digest
    assert "SOURCE-PATH-SENTINEL-UNTRUSTED" not in bad_digest
    assert "0" * 64 not in bad_digest

    # Source selection mismatch is uncertain as well.
    rewrite_record(store, None, [instance])
    changed_op = copy.deepcopy(operation)
    changed_op["trusted_selection"] = {
        **changed_op["trusted_selection"], "commit": "f" * 40,
    }
    rewrite_record(store, changed_op, None)
    source_mismatch = run_explain(v2_repo, v2_state, "-c", "fixtures", "-d")
    assert "Saved phase: UNCERTAIN (recorded; not live)" in source_mismatch
    assert "SOURC" not in source_mismatch  # no untrusted source path text
    rewrite_record(store, operation, None)

    # Mixed v1/v2 operation-instance pair is rejected.
    mixed_state = tmp_path / "mixed" / "state"
    mixed_repo, _, _ = write_project(tmp_path / "mixed")
    _, _, mixed_store, mixed_op, mixed_records = prepare_owned_journal(
        tmp_path / "mixed", state=mixed_state, repo=mixed_repo,
    )
    v1_instance = {
        "schema": fixture_lifecycle.SCHEMA_V1,
        "operation_id": mixed_op["operation_id"],
        "pr_id": mixed_op["pr_id"],
        "stage": mixed_op["stage"],
        "sequence": 0,
        "fixture_id": mixed_records[0]["fixture_id"],
        "provider": "podman-compose",
        "instance_id": mixed_records[0]["instance_id"],
        "ownership": "ATTEMPT",
        "spec": mixed_records[0]["spec"],
        "spec_sha256": mixed_records[0]["spec_sha256"],
        "trusted_source": _source_record(mixed_store.state_dir, "old"),
        "context": mixed_records[0]["context"],
        "phase": FixturePhase.READY.value,
        "handle": None,
        "error": None,
        "cleanup": None,
    }
    with engine.single_runner(mixed_state):
        mixed_store.write_instance(v1_instance)
    mixed_output = run_explain(mixed_repo, mixed_state, "-c", "fixtures", "-d")
    assert "Saved phase: UNCERTAIN (recorded; not live)" in mixed_output
    assert "Topology: N/A (v1)" not in mixed_output


# ---------------------------------------------------------------------------
# T7: standalone and workflow ownership separation
# ---------------------------------------------------------------------------


def test_t7_standalone_and_workflow_roots_are_separate(tmp_path, monkeypatch):
    state_home = tmp_path / "xdg"
    monkeypatch.setenv("XDG_STATE_HOME", str(state_home))
    repo = make_repo(tmp_path)
    standalone_root = standalone_state_directory(repo.root)
    specs = owned_specs("alpha")
    controller, _ = make_controller(
        tmp_path, repo, specs,
        providers={"podman-compose": FakeOwnedProvider([])},
        state=standalone_root,
    )
    standalone_result = controller.start(["alpha"])
    standalone_store = StandaloneStore(standalone_root)
    standalone_operation = standalone_store.read_operation(standalone_result.operation_id)
    assert standalone_operation is not None
    standalone_instance_ids = set(standalone_operation["instance_ids"])

    # Workflow state with its own valid operation.
    workflow_repo, _, _ = write_project(tmp_path / "workflow")
    workflow_state = tmp_path / "workflow" / "state"
    _, _, _, workflow_op, workflow_records = prepare_owned_journal(
        tmp_path / "workflow", state=workflow_state, repo=workflow_repo,
        operation_id="P1-00000001",
    )
    explain_output = run_explain(workflow_repo, workflow_state, "-c", "fixtures", "-d")
    assert workflow_op["operation_id"] in explain_output
    assert standalone_operation["operation_id"] not in explain_output
    assert not any(instance_id in explain_output for instance_id in standalone_instance_ids)

    status = controller.status()
    rendered = render_status(status)
    assert workflow_op["operation_id"] not in rendered
    assert all(entry["operation_id"] != workflow_op["operation_id"] for entry in status["fixtures"])
    assert any(entry["operation_id"] == standalone_operation["operation_id"]
               for entry in status["fixtures"])
    assert all(instance_id not in rendered for instance_id in
               [record["instance_id"] for record in workflow_records])

    # Cross-root substitution: standalone record placed in workflow journal
    # cannot become a clean workflow operation.
    cross_state = tmp_path / "cross" / "state"
    cross_repo, _, _ = write_project(tmp_path / "cross")
    prepare_owned_journal(tmp_path / "cross", state=cross_state, repo=cross_repo)
    cross_store = FixtureStore(cross_state)
    standalone_op_record = standalone_store.read_operation(standalone_operation["operation_id"])
    standalone_inst_record = standalone_store.read_instance(next(iter(standalone_instance_ids)))
    standalone_path = cross_store.operation_path(standalone_operation["operation_id"])
    standalone_path.write_text(json.dumps(standalone_op_record), encoding="utf-8")
    standalone_path.chmod(0o600)
    inst_path = cross_store.instance_path(next(iter(standalone_instance_ids)))
    inst_path.write_text(json.dumps(standalone_inst_record), encoding="utf-8")
    inst_path.chmod(0o600)
    cross_output = run_explain(cross_repo, cross_state, "-c", "fixtures", "-d")
    assert "FIXTURE_RECORD_INVALID" in cross_output
    assert "Saved phase: READY" not in cross_output
    assert "Saved phase: CLEANED" not in cross_output

    # Workflow record in standalone root is rejected by strict standalone decoder.
    workflow_store = FixtureStore(workflow_state)
    workflow_op_record = workflow_store.read_operation(workflow_op["operation_id"])
    workflow_inst_record = workflow_store.read_instance(workflow_records[0]["instance_id"])
    with engine.single_runner(workflow_state):
        pass
    wrong_path = standalone_store.operation_path(workflow_op["operation_id"])
    wrong_path.write_text(json.dumps(workflow_op_record), encoding="utf-8")
    wrong_path.chmod(0o600)
    wrong_inst = standalone_store.instance_path(workflow_inst_record["instance_id"])
    wrong_inst.write_text(json.dumps(workflow_inst_record), encoding="utf-8")
    wrong_inst.chmod(0o600)
    wrong_controller, _ = make_controller(
        tmp_path, repo, specs,
        providers={"podman-compose": FakeOwnedProvider([])},
        state=standalone_root,
    )
    wrong_status = wrong_controller.status()
    rendered_wrong = render_status(wrong_status)
    assert "FIXTURE_RECORD_INVALID" in rendered_wrong
    assert workflow_op["operation_id"] not in rendered_wrong or "UNCERTAIN" in rendered_wrong
    assert all(entry["live_status"] == "UNKNOWN"
               for entry in wrong_status["fixtures"]
               if entry["operation_id"] == workflow_op["operation_id"])


# ---------------------------------------------------------------------------
# T8: distinct saved failures, cleanup/launch evidence and historical cleaned
# ---------------------------------------------------------------------------


def test_t8_saved_phases_codes_and_no_recovery_authority(tmp_path, monkeypatch):
    repo, conf, roadmap = write_project(tmp_path)
    state = tmp_path / "state"
    _, _, store, operation, records = prepare_owned_journal(
        tmp_path, state=state, repo=repo,
    )
    instance = records[0]
    (state / "state.json").write_text(
        json.dumps(valid_match_state(operation, records)), encoding="utf-8",
    )

    def forbidden(*_args, **_kwargs):
        raise AssertionError("recovery effect attempted")

    for module, name in (
        (fixture_lifecycle, "FixtureRecovery"),
        (fixture_lifecycle, "_provider_call"),
        (fixture_lifecycle, "_provider_status"),
        (fixture_lifecycle, "FixtureManager"),
        (fixture_probes, "probe_health"),
    ):
        if hasattr(module, name):
            monkeypatch.setattr(module, name, forbidden)
    for method in ("require_runner_lock", "write_operation", "write_instance",
                   "private_directory", "new_instance_id"):
        monkeypatch.setattr(FixtureStore, method, forbidden, raising=False)

    cases = [
        (
            "readiness",
            {
                **operation,
                "phase": FixturePhase.CLEANUP_PENDING.value,
                "error": {"code": "FIXTURE_READINESS_FAILED", "phase": FixturePhase.READY.value},
                "cleanup": {"cleaned_instance_ids": [], "retained_instance_ids": list(operation["instance_ids"])},
            },
            {
                **instance,
                "phase": FixturePhase.CLEANUP_PENDING.value,
                "error": {"code": "FIXTURE_READINESS_FAILED", "phase": FixturePhase.READY.value},
                "cleanup": {"kind": "OWNED", "destroyed": False, "disposition": "ABSENT"},
            },
            "FIXTURE_READINESS_FAILED",
        ),
        (
            "cleanup-pending",
            {
                **operation,
                "phase": FixturePhase.CLEANUP_PENDING.value,
                "error": {"code": "FIXTURE_CLEANUP_INCOMPLETE",
                          "phase": FixturePhase.CLEANUP_PENDING.value},
                "cleanup": {"cleaned_instance_ids": [], "retained_instance_ids": list(operation["instance_ids"])},
            },
            {
                **instance,
                "phase": FixturePhase.CLEANUP_PENDING.value,
                "error": {"code": "FIXTURE_CLEANUP_FAILED",
                          "phase": FixturePhase.CLEANUP_PENDING.value},
                "cleanup": None,
            },
            "FIXTURE_CLEANUP_INCOMPLETE",
        ),
        (
            "launched",
            {
                **operation,
                "phase": FixturePhase.ACTIVE.value,
                "workload": {
                    "launched": True,
                    "process": {"pid": 4321, "boot_id": "00000000-0000-0000-0000-000000000000",
                                "start_ticks": "1"},
                },
                "error": None,
            },
            {**instance, "phase": FixturePhase.READY.value, "cleanup": None, "error": None},
            None,
        ),
        (
            "missing-pin",
            operation,
            {**instance, "spec_sha256": "0" * 64},
            "FIXTURE_RECORD_INVALID",
        ),
        (
            "invalid-operation",
            {**operation, "stage": "PLAN"},
            instance,
            "FIXTURE_RECORD_INVALID",
        ),
        (
            "cleaned-historical",
            {
                **operation,
                "phase": FixturePhase.CLEANED.value,
                "cleanup": {"cleaned_instance_ids": list(operation["instance_ids"]),
                            "retained_instance_ids": []},
                "error": None,
            },
            {
                **instance,
                "phase": FixturePhase.CLEANED.value,
                "cleanup": {"kind": "OWNED", "destroyed": True, "disposition": "DESTROYED"},
                "error": None,
            },
            None,
        ),
    ]
    for label, operation_record, instance_record, expected_code in cases:
        # Persist each synthetic case directly without invoking the patched
        # read-only store methods.
        operation_path = store.operation_path(operation["operation_id"])
        instance_path = store.instance_path(instance["instance_id"])
        _atomic_bytes(operation_path, _fixture_record_bytes(operation_record))
        _atomic_bytes(instance_path, _fixture_record_bytes(instance_record))
        before = snapshot_tree(state)
        output = run_explain(repo, state, "-c", "fixtures", "-d")
        assert snapshot_tree(state) == before
        if label == "readiness":
            assert "Saved phase: CLEANUP_PENDING (recorded; not live)" in output
            assert "Error code: FIXTURE_READINESS_FAILED" in output
            assert "WARNING: manual reconciliation required" in output
        elif label == "cleanup-pending":
            assert "Error code: FIXTURE_CLEANUP_INCOMPLETE" in output
            assert "error_code=FIXTURE_CLEANUP_FAILED" in output
            assert "WARNING: manual reconciliation required" in output
        elif label == "launched":
            assert "Saved phase: ACTIVE (recorded; not live)" in output
            assert "Workload launched: true" in output
            assert "Live fixture observation: NOT_PERFORMED" in output
            assert "Workflow fixture journal: PRESENT" in output
            assert "anomalies: 0; truncation: none" in output
            assert "Recorded fixture operation: MATCH (recorded fixture operation)" in output
            assert "WARNING: manual reconciliation required for fixture evidence" not in output
        elif label == "missing-pin":
            assert "Saved phase: UNCERTAIN (recorded; not live)" in output
            assert "Error code: FIXTURE_RECORD_INVALID" in output
            assert "WARNING: manual reconciliation required" in output
            assert "0" * 64 not in output
        elif label == "invalid-operation":
            assert "Saved phase: UNCERTAIN (recorded; not live)" in output
            assert "Error code: FIXTURE_RECORD_INVALID" in output
            assert "WARNING: manual reconciliation required" in output
        elif label == "cleaned-historical":
            assert "Saved phase: CLEANED (recorded; not live)" in output
            assert "Live fixture observation: NOT_PERFORMED" in output
            assert "Saved phase: READY" not in output
        if expected_code is not None:
            assert expected_code in output
        assert "This warning does not authorize run, resume, cleanup or stop." in output or (
            label in ("launched", "cleaned-historical")
        )


# ---------------------------------------------------------------------------
# T9 / T10: bounded internal status and safe renderer
# ---------------------------------------------------------------------------


def test_t9_internal_status_bounded_inspection_and_unknown_controls(tmp_path):
    repo = make_repo(tmp_path)
    specs = owned_specs("alpha")
    state = tmp_path / "status-state"
    provider = FakeOwnedProvider([])
    controller, _ = make_controller(
        tmp_path, repo, specs, providers={"podman-compose": provider}, state=state,
    )
    started = controller.start(["alpha"])
    store = StandaloneStore(state)
    operation = store.read_operation(started.operation_id)
    instance_id = operation["instance_ids"][0]
    provider.statuses[instance_id] = FixtureStatus.READY
    (state / "runner.lock").unlink(missing_ok=True)
    before = snapshot_tree(state)
    status_controller, _ = make_controller(
        tmp_path, repo, specs, providers={"podman-compose": provider}, state=state,
    )
    status = status_controller.status()
    assert provider.calls("inspect") == [("alpha", instance_id)]
    entry = status["fixtures"][0]
    assert entry["saved_phase"] == FixturePhase.READY.value
    assert entry["operation_phase"] == FixturePhase.READY.value
    assert entry["purpose"] == PURPOSE_START
    assert entry["live_status"] == FixtureStatus.READY.value
    rendered = render_status(status)
    assert "purpose=STANDALONE_START" in rendered
    assert "phase=READY" in rendered and "saved_phase=READY" in rendered
    assert "operation_phase=READY" in rendered
    assert "ownership=OPERATOR" in rendered
    assert "cleanup=N/A" in rendered
    assert "live=READY" in rendered
    assert snapshot_tree(state) == before

    # Error, timeout and unsupported return values never produce READY.
    class ErrorProvider(FakeOwnedProvider):
        def inspect(self, spec, context):
            self.ledger.append(("inspect", spec.fixture_id, context.instance_id))
            raise TimeoutError("provider deadline")

    class UnknownProvider(FakeOwnedProvider):
        def inspect(self, spec, context):
            self.ledger.append(("inspect", spec.fixture_id, context.instance_id))
            return FixtureStatus.PROVISIONING

    for provider_cls in (ErrorProvider, UnknownProvider):
        bad_provider = provider_cls([])
        status_controller, _ = make_controller(
            tmp_path, repo, specs, providers={"podman-compose": bad_provider}, state=state,
        )
        status = status_controller.status()
        assert len(bad_provider.calls("inspect")) == 1
        entry = status["fixtures"][0]
        assert entry["live_status"] == "UNKNOWN"
        assert entry["saved_phase"] == FixturePhase.READY.value
        assert "live=UNKNOWN" in render_status(status)
        assert "live=READY" not in render_status(status)

    # External records remain UNKNOWN without invoking inspect.
    external_specs = {"probe": external_probe_spec("probe")}
    ambient = {
        "PROBE_ENDPOINT": "http://127.0.0.1:9",
        "PROBE_REGION": "us-east-1",
        "PROBE_ACCESS": "A" * 32,
        "PROBE_SECRET": "s" * 64,
    }
    ext_controller, _ = make_controller(
        tmp_path, repo, external_specs,
        providers={"external": FakeOwnedProvider([])},
        state=tmp_path / "external-state",
        ambient=ambient,
    )
    ext_started = ext_controller.check(["probe"])
    assert ext_started.status == "CHECKED"
    ext_status_provider = FakeOwnedProvider([])
    ext_status_controller, _ = make_controller(
        tmp_path, repo, external_specs,
        providers={"external": ext_status_provider},
        state=tmp_path / "external-state",
        ambient=ambient,
    )
    ext_status = ext_status_controller.status()
    assert ext_status_provider.calls("inspect") == []
    assert ext_status["fixtures"][0]["live_status"] == "UNKNOWN"


def test_t10_renderer_cleanup_disposition_and_public_gate_unchanged(tmp_path, monkeypatch):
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
    status_controller, _ = make_controller(
        tmp_path, repo, specs, providers={"podman-compose": provider}, state=state,
    )
    rendered = render_status(status_controller.status())
    assert "purpose=STANDALONE_START" in rendered
    assert "phase=CLEANED" in rendered
    assert "saved_phase=CLEANED" in rendered
    assert "operation_phase=CLEANED" in rendered
    assert "cleanup=DESTROYED" in rendered
    assert "live=ABSENT" in rendered
    assert "raw provider output" not in rendered
    # Public parser/help and gate behavior remain unchanged.
    help_out = io.StringIO()
    with pytest.raises(SystemExit) as raised, contextlib.redirect_stdout(help_out):
        cli.parser().parse_args(["fixtures", "--help"])
    assert raised.value.code == 0
    assert "status" in help_out.getvalue()
    state_home = tmp_path / "public-state-home"
    monkeypatch.setenv("XDG_STATE_HOME", str(state_home))
    monkeypatch.setattr(cli, "_repo_root", lambda: repo.root)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        assert cli.main(["fixtures", "status"]) == 0
    assert "No standalone fixture records." in out.getvalue()
    assert not state_home.exists()


# ---------------------------------------------------------------------------
# T11: advisory hints and uncertainty cannot authorize actions
# ---------------------------------------------------------------------------


def test_t11_recovery_hint_options_and_uncertain_warning_not_permission(tmp_path):
    repo, conf, roadmap = write_project(tmp_path)
    state = tmp_path / "state"
    _, _, store, operation, records = prepare_owned_journal(
        tmp_path, state=state, repo=repo,
    )
    import hashlib

    from codegrinder.roadmap import parse_roadmap, roadmap_definition_sha256

    config = load_config(conf, cwd=repo)
    parsed_roadmap = parse_roadmap(roadmap.read_text(encoding="utf-8"))
    (state / "state.json").write_text(json.dumps({
        "roadmap_sha256": hashlib.sha256(roadmap.read_bytes()).hexdigest(),
        "roadmap_definition_sha256": roadmap_definition_sha256(parsed_roadmap),
        "guide_sha256": hashlib.sha256((repo / "guide.md").read_bytes()).hexdigest(),
        "configuration_sha256": config.sha256,
        "configuration_definition_sha256": config.definition_sha256,
        "prs": {
            "P1": {
                "stage": "WAIT_MERGE",
                "fixture_selection": {
                    "version": 1, "cli_additions": ["rustfs"], "effective": ["rustfs"],
                },
                "execution": {
                    "id": operation["operation_id"], "stage": "WAIT_MERGE",
                    "status": "SUCCEEDED", "fixture_ids": ["rustfs"],
                },
            },
        },
    }), encoding="utf-8")
    # Break the referenced instance so the fixture warning is active.
    store.instance_path(records[0]["instance_id"]).unlink()
    output = run_explain(
        repo, state, "-c", "fixtures", "-d",
        "--conf", str(conf), "--roadmap", str(roadmap), "--guide", str(repo / "guide.md"),
        "--merge-mode", "manual",
    )
    assert "WARNING: manual reconciliation required" in output
    assert "This warning does not authorize run, resume, cleanup or stop." in output
    assert "Advisory guidance only" in output
    assert "Recommended command: grind run" in output
    assert f"--conf {conf}" in output
    assert f"--roadmap {roadmap}" in output
    assert f"--guide {repo / 'guide.md'}" in output
    assert "--merge-mode manual" in output
    assert "Recommended command: grind fixtures" not in output
    assert "grind fixtures stop" not in output
    assert "grind fixtures status" not in output


# ---------------------------------------------------------------------------
# FIXUP-1 reproduction: correlation, scan failures, and identifier redaction
# ---------------------------------------------------------------------------


def test_repro_f1_saved_attempt_must_correlate_complete_operation(tmp_path):
    repo, _, _ = write_project(tmp_path)
    state = tmp_path / "state"
    _, _, store, operation, records = prepare_owned_journal(
        tmp_path, state=state, repo=repo,
    )
    state_payload = {
        "prs": {
            "P1": {
                "stage": "CODE",
                "fixture_selection": {
                    "version": 1, "cli_additions": [], "effective": ["rustfs"],
                },
                "execution": {
                    "id": operation["operation_id"],
                    "pr_id": "P1",
                    "stage": "CODE",
                    "status": "SUCCEEDED",
                    "fixture_ids": ["other"],
                },
            },
        },
    }
    (state / "state.json").write_text(json.dumps(state_payload), encoding="utf-8")
    output = run_explain(repo, state, "-c", "fixtures", "-d")
    assert "Recorded fixture operation: MATCH" not in output
    assert "Recorded fixture operation: UNCERTAIN" in output
    assert "WARNING: manual reconciliation required" in output


def test_repro_f2_initial_scan_error_is_not_empty_success(tmp_path, monkeypatch):
    repo, _, _ = write_project(tmp_path)
    state = tmp_path / "state"
    (state / "fixtures" / "operations").mkdir(parents=True, mode=0o700)
    (state / "fixtures" / "instances").mkdir(parents=True, mode=0o700)
    state.chmod(0o700)
    (state / "fixtures").chmod(0o700)
    operations = state / "fixtures" / "operations"
    target_identity = (
        operations.stat().st_dev, operations.stat().st_ino,
    )
    real_scandir = os.scandir
    reached = []

    def fail_scandir(fd):
        info = os.fstat(fd)
        if (info.st_dev, info.st_ino) == target_identity:
            reached.append("operations")
            raise OSError("SCANDIR-SENTINEL")
        return real_scandir(fd)

    monkeypatch.setattr(fixture_diagnostics.os, "scandir", fail_scandir)
    output = run_explain(repo, state, "-c", "fixtures", "-d")
    assert reached
    assert "SCANDIR-SENTINEL" not in output
    assert "PRESENT (empty)" not in output
    assert "INVALID" in output
    assert "WARNING: manual reconciliation required" in output


def test_repro_f2_post_read_stat_failure_is_sanitized(tmp_path, monkeypatch):
    repo, _, _ = write_project(tmp_path)
    state = tmp_path / "state"
    _, _, store, operation, records = prepare_owned_journal(
        tmp_path, state=state, repo=repo,
    )
    target_name = store.operation_path(operation["operation_id"]).name
    real_stat = os.stat
    calls = []

    def fail_stat(path, *args, **kwargs):
        if path == target_name and kwargs.get("dir_fd") is not None:
            calls.append(path)
            if len(calls) == 2:
                raise OSError("POST-READ-STAT-SENTINEL")
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(fixture_diagnostics.os, "stat", fail_stat)
    output = run_explain(repo, state, "-c", "fixtures", "-d")
    assert len(calls) >= 2
    assert "POST-READ-STAT-SENTINEL" not in output
    assert "Saved phase: READY" not in output
    assert "Saved phase: CLEANED" not in output
    assert "INVALID" in output or "UNCERTAIN" in output
    assert "WARNING: manual reconciliation required" in output


def test_repro_f3_invalid_saved_and_operation_pr_ids_are_redacted(tmp_path):
    repo, _, _ = write_project(tmp_path)
    state = tmp_path / "state"
    _, _, store, operation, records = prepare_owned_journal(
        tmp_path, state=state, repo=repo,
    )
    invalid_saved = "SAVED-PR-SENTINEL..BAD"
    invalid_operation = "OPERATION-PR-SENTINEL..BAD"
    state_payload = {
        "prs": {
            "P1": {"stage": "PLAN"},
            invalid_saved: {"stage": "STOPPED"},
        },
    }
    (state / "state.json").write_text(json.dumps(state_payload), encoding="utf-8")
    output = run_explain(repo, state, "-c", "fixtures", "-d")
    assert invalid_saved not in output
    assert "Invalid saved PR identifiers:" in output
    assert "INVALID" in output
    assert "WARNING: manual reconciliation required" in output

    # Lifecycle PR ID invalid under the shared validator must not leak.
    bad_operation = copy.deepcopy(operation)
    bad_operation["pr_id"] = invalid_operation
    bad_instance = copy.deepcopy(records[0])
    bad_instance["pr_id"] = invalid_operation
    _atomic_bytes(
        store.operation_path(operation["operation_id"]),
        _fixture_record_bytes(bad_operation),
    )
    _atomic_bytes(
        store.instance_path(records[0]["instance_id"]),
        _fixture_record_bytes(bad_instance),
    )
    output = run_explain(repo, state, "-c", "fixtures", "-d")
    assert invalid_operation not in output
    assert "Saved phase: READY" not in output
    assert "Saved phase: CLEANED" not in output
    assert "UNCERTAIN" in output or "INVALID" in output
    assert "WARNING: manual reconciliation required" in output


# ---------------------------------------------------------------------------
# FIXUP-1 corrective evidence: F1 complete attempt/operation correlation
# ---------------------------------------------------------------------------


def _assert_uncertain_association(output: str) -> None:
    assert "Recorded fixture operation: MATCH" not in output
    assert "Recorded fixture operation: UNCERTAIN" in output
    assert "WARNING: manual reconciliation required" in output
    assert "Saved phase: READY (recorded; not live)" in output
    assert "Operation P1-00000001" in output


def _forbidden_fixture_effect(*_args, **_kwargs):
    raise AssertionError("fixture provider or recovery effect attempted")


def test_f1_valid_correlation_and_complete_identity_mutation_matrix(tmp_path, monkeypatch):
    repo, _, _ = write_project(tmp_path)
    state = tmp_path / "state"
    _, _, store, operation, records = prepare_owned_journal(
        tmp_path, state=state, repo=repo,
    )
    base = valid_match_state(operation, records)
    redacted = store.redacted_operation(operation["operation_id"])
    for module, name in (
        (fixture_lifecycle, "_provider_call"),
        (fixture_lifecycle, "_provider_status"),
        (fixture_lifecycle, "FixtureRecovery"),
    ):
        if hasattr(module, name):
            monkeypatch.setattr(module, name, _forbidden_fixture_effect)

    def run_payload(payload: dict) -> str:
        (state / "state.json").write_text(json.dumps(payload), encoding="utf-8")
        before = snapshot_tree(state)
        output = run_explain(repo, state, "-c", "fixtures", "-d")
        assert snapshot_tree(state) == before
        return output

    positive = run_payload(base)
    assert "Recorded fixture operation: MATCH (recorded fixture operation)" in positive
    assert "recorded phase=READY" in positive
    assert "WARNING: manual reconciliation required" not in positive

    # A valid present redacted operation and valid markers remain accepted.
    accepted_variants = [
        valid_v2_attempt(
            operation, records, include_redacted_operation=True,
            redacted_operation=redacted,
        ),
        {
            **valid_v2_attempt(operation, records),
            "fixture_verify_admission": {"operation_id": operation["operation_id"]},
        },
        {
            **valid_v2_attempt(operation, records),
            "fixture_pre_admission_failure": {"operation_id": operation["operation_id"]},
        },
    ]
    for execution in accepted_variants:
        output = run_payload(valid_match_state(operation, records, execution=execution))
        assert "Recorded fixture operation: MATCH (recorded fixture operation)" in output
        assert "WARNING: manual reconciliation required" not in output

    def mutate_execution(fn):
        payload = copy.deepcopy(base)
        execution = payload["prs"]["P1"]["execution"]
        fn(execution)
        return payload

    mutations: list[tuple[str, dict]] = []
    mutations.append(("attempt-id", mutate_execution(
        lambda record: record.update(id="P1-00000002"))))
    mutations.append(("attempt-pr", mutate_execution(
        lambda record: record.update(pr_id="P2"))))
    mutations.append(("attempt-stage", mutate_execution(
        lambda record: record.update(stage="CODE"))))
    mutations.append(("attempt-status", mutate_execution(
        lambda record: record.update(status="BOGUS"))))
    mutations.append(("attempt-status-missing", mutate_execution(
        lambda record: record.pop("status"))))
    mutations.append(("fixture-omission", mutate_execution(
        lambda record: record.update(fixture_ids=[]))))
    mutations.append(("fixture-addition", mutate_execution(
        lambda record: record.update(fixture_ids=["rustfs", "extra"]))))
    mutations.append(("selection-effective", (lambda p: (
        p["prs"]["P1"]["fixture_selection"].update(effective=["extra"]), p
    )[1])(copy.deepcopy(base))))
    mutations.append(("selection-malformed", (lambda p: (
        p["prs"]["P1"]["fixture_selection"].update(version=2), p
    )[1])(copy.deepcopy(base))))
    mutations.append(("claim-missing", mutate_execution(
        lambda record: record.pop("fixture_operation_claim"))))
    mutations.append(("claim-operation", mutate_execution(
        lambda record: record["fixture_operation_claim"].update(
            operation_id="P1-00000002"))))
    mutations.append(("claim-pr", mutate_execution(
        lambda record: record["fixture_operation_claim"].update(pr_id="P2"))))
    mutations.append(("claim-stage", mutate_execution(
        lambda record: record["fixture_operation_claim"].update(stage="CODE"))))
    mutations.append(("claim-schema", mutate_execution(
        lambda record: record["fixture_operation_claim"].update(
            schema=fixture_lifecycle.SCHEMA_V1))))
    mutations.append(("claim-fixtures", mutate_execution(
        lambda record: record["fixture_operation_claim"].update(fixture_ids=["other"]))))
    mutations.append(("claim-selection", mutate_execution(
        lambda record: record["fixture_operation_claim"].update(
            selection={**operation["trusted_selection"], "commit": "f" * 40}))))
    mutations.append(("claim-malformed", mutate_execution(
        lambda record: record.update(fixture_operation_claim=["bad"]))))

    bad_redacted = copy.deepcopy(redacted)
    bad_redacted["operation_id"] = "P1-00000002"
    mutations.append(("redacted-operation-id", mutate_execution(
        lambda record: record.update(fixture_operation=bad_redacted))))

    bad_redacted_fixture = copy.deepcopy(redacted)
    bad_redacted_fixture["fixtures"][0]["instance_id"] = "0" * 32
    mutations.append(("redacted-operation-fixture", mutate_execution(
        lambda record: record.update(fixture_operation=bad_redacted_fixture))))

    bad_redacted_phase = copy.deepcopy(redacted)
    bad_redacted_phase["phase"] = "CLEANED"
    mutations.append(("redacted-operation-phase", mutate_execution(
        lambda record: record.update(fixture_operation=bad_redacted_phase))))

    mutations.append(("marker-admission", {
        **base,
        "prs": {
            "P1": {
                **base["prs"]["P1"],
                "execution": {
                    **base["prs"]["P1"]["execution"],
                    "fixture_verify_admission": {"operation_id": "other"},
                },
            },
        },
    }))
    mutations.append(("marker-pre-admission", {
        **base,
        "prs": {
            "P1": {
                **base["prs"]["P1"],
                "execution": {
                    **base["prs"]["P1"]["execution"],
                    "fixture_pre_admission_failure": {"operation_id": "other"},
                },
            },
        },
    }))

    for label, payload in mutations:
        output = run_payload(payload)
        try:
            _assert_uncertain_association(output)
        except AssertionError as exc:
            raise AssertionError(f"mutation {label} failed its oracle: {exc}") from exc


def test_f1_ordered_fixture_set_and_v1_identity(monkeypatch, tmp_path):
    repo, _, _ = write_project(tmp_path / "ordered")
    state = tmp_path / "ordered" / "state"
    _, _, store, operation, records = prepare_multi_fixture_journal(
        tmp_path / "ordered", state=state, repo=repo,
        fixture_ids=("rustfs", "other"),
    )
    assert [item["fixture_id"] for item in records] == ["rustfs", "other"]
    base = valid_match_state(operation, records)
    (state / "state.json").write_text(json.dumps(base), encoding="utf-8")
    output = run_explain(repo, state, "-c", "fixtures", "-d")
    assert "Recorded fixture operation: MATCH (recorded fixture operation)" in output
    assert "Attempt recorded fixture IDs: [rustfs, other]" in output

    # Reordered attempt IDs and reordered saved effective selection both fail.
    reordered = copy.deepcopy(base)
    reordered["prs"]["P1"]["execution"]["fixture_ids"] = ["other", "rustfs"]
    (state / "state.json").write_text(json.dumps(reordered), encoding="utf-8")
    output = run_explain(repo, state, "-c", "fixtures", "-d")
    assert "Recorded fixture operation: MATCH" not in output
    assert "Recorded fixture operation: UNCERTAIN" in output
    assert "WARNING: manual reconciliation required" in output

    reordered_selection = copy.deepcopy(base)
    reordered_selection["prs"]["P1"]["fixture_selection"]["effective"] = ["other", "rustfs"]
    (state / "state.json").write_text(json.dumps(reordered_selection), encoding="utf-8")
    output = run_explain(repo, state, "-c", "fixtures", "-d")
    assert "Recorded fixture operation: MATCH" not in output
    assert "Recorded fixture operation: UNCERTAIN" in output
    assert "WARNING: manual reconciliation required" in output

    reordered_claim = copy.deepcopy(base)
    reordered_claim["prs"]["P1"]["execution"]["fixture_operation_claim"]["fixture_ids"] = [
        "other", "rustfs"
    ]
    (state / "state.json").write_text(json.dumps(reordered_claim), encoding="utf-8")
    output = run_explain(repo, state, "-c", "fixtures", "-d")
    assert "Recorded fixture operation: MATCH" not in output
    assert "Recorded fixture operation: UNCERTAIN" in output
    assert "WARNING: manual reconciliation required" in output

    for module, name in (
        (fixture_lifecycle, "_provider_call"),
        (fixture_lifecycle, "_provider_status"),
        (fixture_lifecycle, "FixtureRecovery"),
    ):
        if hasattr(module, name):
            monkeypatch.setattr(module, name, _forbidden_fixture_effect)

    v1_repo, _, _ = write_project(tmp_path / "v1-match")
    v1_state = tmp_path / "v1-match" / "state"
    op_id, _instance_id, v1_op, _v1_instance = write_v1_journal(v1_state)
    v1_payload = {
        "prs": {
            "P1": {
                "stage": "CODE",
                "execution": {
                    "id": op_id,
                    "pr_id": "P1",
                    "stage": "CODE",
                    "status": "RUNNING",
                    "fixture_ids": ["v1fix"],
                },
            },
        },
    }
    (v1_state / "state.json").write_text(json.dumps(v1_payload), encoding="utf-8")
    v1_output = run_explain(v1_repo, v1_state, "-c", "fixtures", "-d")
    assert "Recorded fixture operation: MATCH (recorded fixture operation)" in v1_output
    assert "Topology: N/A (v1)" in v1_output
    assert "WARNING: manual reconciliation required" not in v1_output

    for mutate in (
        lambda p: p["prs"]["P1"]["execution"].pop("fixture_ids"),
        lambda p: p["prs"]["P1"]["execution"].update(fixture_ids=["other"]),
        lambda p: p["prs"]["P1"]["execution"].update(stage="VERIFY"),
    ):
        payload = copy.deepcopy(v1_payload)
        mutate(payload)
        (v1_state / "state.json").write_text(json.dumps(payload), encoding="utf-8")
        output = run_explain(v1_repo, v1_state, "-c", "fixtures", "-d")
        assert "Recorded fixture operation: MATCH" not in output
        assert "Recorded fixture operation: UNCERTAIN" in output
        assert "WARNING: manual reconciliation required" in output
        assert output.count(f"Operation {op_id}") == 1
        assert v1_op["trusted_source"]["digest"] in output


def test_f1_saved_additions_are_a_separate_recorded_fact(tmp_path):
    repo, _, _ = write_project(tmp_path)
    state = tmp_path / "state"
    _, _, store, operation, records = prepare_owned_journal(
        tmp_path, state=state, repo=repo,
    )
    payload = valid_match_state(
        operation, records,
        execution=None,
        selection={
            "version": 1,
            "cli_additions": ["extra"],
            "effective": ["rustfs", "extra"],
        },
    )
    payload["prs"]["P1"].pop("execution")
    (state / "state.json").write_text(json.dumps(payload), encoding="utf-8")
    output = run_explain(repo, state, "-c", "fixtures", "-d")
    assert "Saved PR-cycle selection: additions=[extra] effective=[rustfs, extra]" in output
    assert "Attempt recorded fixture IDs: N/A (no saved attempt)" in output
    assert (
        "Recorded fixture operation: UNCERTAIN "
        "(recorded operation lacks saved attempt evidence)"
    ) in output
    assert "Recorded fixture operation: N/A (no saved attempt)" not in output
    assert "Recorded fixture operation: MATCH" not in output
    assert "WARNING: manual reconciliation required" in output
    assert "Saved PR fixture selections: PRESENT (1 PR row(s))" in output


# ---------------------------------------------------------------------------
# FIXUP-1 corrective evidence: F2 scan outcomes and fault boundaries
# ---------------------------------------------------------------------------


def _fail_scandir_for_target(monkeypatch, target: Path, *, fail_call: int):
    target_info = target.stat()
    target_identity = (target_info.st_dev, target_info.st_ino)
    real_scandir = os.scandir
    calls: list[int] = []

    def fake_scandir(path):
        if not isinstance(path, int):
            return real_scandir(path)
        info = os.fstat(path)
        if (info.st_dev, info.st_ino) == target_identity:
            calls.append(1)
            if len(calls) == fail_call:
                raise OSError("SCANDIR-FAULT-SENTINEL")
        return real_scandir(path)

    monkeypatch.setattr(fixture_diagnostics.os, "scandir", fake_scandir)
    return calls


def test_f2_empty_pair_and_one_sided_missing_directories(tmp_path):
    repo, _, _ = write_project(tmp_path)
    config = load_config(repo / "grind.toml", cwd=repo)
    guide = repo / "guide.md"
    roadmap = repo / "roadmap.md"

    empty = tmp_path / "empty"
    (empty / "fixtures" / "operations").mkdir(parents=True, mode=0o700)
    (empty / "fixtures" / "instances").mkdir(parents=True, mode=0o700)
    empty.chmod(0o700)
    (empty / "fixtures").chmod(0o700)
    (empty / "fixtures" / "operations").chmod(0o700)
    (empty / "fixtures" / "instances").chmod(0o700)
    output = diagnostics.explain(
        config, repo=repo, state_dir=empty, roadmap=roadmap, guide=guide,
        categories=("fixtures",), details=True,
    )
    assert "Workflow fixture journal: PRESENT (empty)" in output
    assert "WARNING: manual reconciliation required" not in output

    for present, missing in (("operations", "instances"), ("instances", "operations")):
        case = tmp_path / f"one-sided-{present}"
        repo_case, _, _ = write_project(case)
        state = case / "state"
        prepare_owned_journal(case, state=state, repo=repo_case)
        shutil.rmtree(state / "fixtures" / missing)
        before = snapshot_tree(state)
        output = run_explain(repo_case, state, "-c", "fixtures", "-d")
        assert snapshot_tree(state) == before
        assert "Workflow fixture journal: INVALID (fixture journal subdirectory missing)" in output
        assert "Workflow operations: 0 recorded; instances: 0 recorded" in output
        assert "Saved phase: READY" not in output
        assert "Saved phase: CLEANED" not in output
        assert "PRESENT" not in output
        assert "WARNING: manual reconciliation required" in output

    both_missing_repo, _, _ = write_project(tmp_path / "both-missing")
    both_missing = tmp_path / "both-missing" / "state"
    (both_missing / "fixtures").mkdir(parents=True, mode=0o700)
    both_missing.chmod(0o700)
    (both_missing / "fixtures").chmod(0o700)
    output = run_explain(both_missing_repo, both_missing, "-c", "fixtures", "-d")
    assert "Workflow fixture journal: N/A (fixture journal not initialized)" in output
    assert "WARNING: manual reconciliation required" not in output


@pytest.mark.parametrize("target_name", ["operations", "instances"])
@pytest.mark.parametrize("failure", ["initial", "final"])
def test_f2_scandir_faults_on_each_directory_and_phase(
    tmp_path, monkeypatch, target_name, failure,
):
    repo, _, _ = write_project(tmp_path / f"{target_name}-{failure}")
    state = tmp_path / f"{target_name}-{failure}" / "state"
    _, _, _store, operation, _records = prepare_owned_journal(
        tmp_path / f"{target_name}-{failure}", state=state, repo=repo,
    )
    before = snapshot_tree(state)
    calls = _fail_scandir_for_target(
        monkeypatch, state / "fixtures" / target_name,
        fail_call=1 if failure == "initial" else 2,
    )
    output = run_explain(repo, state, "-c", "fixtures", "-d")
    assert len(calls) >= (1 if failure == "initial" else 2)
    assert snapshot_tree(state) == before
    assert "SCANDIR-FAULT-SENTINEL" not in output
    assert "WARNING: manual reconciliation required" in output
    assert "Saved phase: READY" not in output
    assert "Saved phase: CLEANED" not in output
    if failure == "initial":
        assert "Workflow fixture journal: INVALID (fixture journal directory unreadable)" in output
        assert "Workflow operations: 0 recorded; instances: 0 recorded" in output
        assert "PRESENT" not in output
        assert operation["operation_id"] not in output
    else:
        assert "Workflow fixture journal: UNCERTAIN (records changed during read)" in output
        assert "Saved phase: UNCERTAIN (recorded; not live)" in output
        assert f"Operation {operation['operation_id']}" in output


@pytest.mark.parametrize("target_kind", ["operation", "instance"])
def test_f2_post_read_stat_fault_is_sanitized(tmp_path, monkeypatch, target_kind):
    repo, _, _ = write_project(tmp_path / target_kind)
    state = tmp_path / target_kind / "state"
    _, _, store, operation, records = prepare_owned_journal(
        tmp_path / target_kind, state=state, repo=repo,
    )
    if target_kind == "operation":
        target_name = store.operation_path(operation["operation_id"]).name
    else:
        target_name = store.instance_path(records[0]["instance_id"]).name
    real_stat = os.stat
    calls: list[str] = []

    def fail_stat(path, *args, **kwargs):
        if path == target_name and kwargs.get("dir_fd") is not None:
            calls.append(path)
            if len(calls) == 2:
                raise OSError("POST-READ-STAT-FAULT-SENTINEL")
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(fixture_diagnostics.os, "stat", fail_stat)
    before = snapshot_tree(state)
    output = run_explain(repo, state, "-c", "fixtures", "-d")
    assert len(calls) == 2
    assert snapshot_tree(state) == before
    assert "POST-READ-STAT-FAULT-SENTINEL" not in output
    assert "Saved phase: READY" not in output
    assert "Saved phase: CLEANED" not in output
    assert "Workflow fixture journal: INVALID (unsafe or malformed fixture records)" in output
    expected_anomalies = 2 if target_kind == "operation" else 1
    assert f"Anomalies: {expected_anomalies} invalid fixture record(s)" in output
    assert "WARNING: manual reconciliation required" in output


@pytest.mark.parametrize("target_name", ["operations", "instances"])
@pytest.mark.parametrize("mode", ["renamed", "replaced"])
def test_f2_opened_directory_rename_or_replacement_is_uncertain(
    tmp_path, monkeypatch, target_name, mode,
):
    case = tmp_path / f"{target_name}-{mode}"
    repo, _, _ = write_project(case)
    state = case / "state"
    _, _, _store, operation, _records = prepare_owned_journal(
        case, state=state, repo=repo,
    )
    target = state / "fixtures" / target_name
    target_info = target.stat()
    target_identity = (target_info.st_dev, target_info.st_ino)
    original_reader = fixture_diagnostics._read_strict_record
    mutated: list[str] = []

    def mutate_after_read(dir_fd, name):
        result = original_reader(dir_fd, name)
        info = os.fstat(dir_fd)
        if not mutated and (info.st_dev, info.st_ino) == target_identity:
            mutated.append(name)
            moved = state / "fixtures" / f"{target_name}-moved"
            target.rename(moved)
            if mode == "replaced":
                target.mkdir(mode=0o700)
        return result

    monkeypatch.setattr(fixture_diagnostics, "_read_strict_record", mutate_after_read)
    output = run_explain(repo, state, "-c", "fixtures", "-d")
    assert mutated
    assert "Workflow fixture journal: UNCERTAIN (records changed during read)" in output
    assert "Saved phase: READY" not in output
    assert "Saved phase: CLEANED" not in output
    assert "Saved phase: UNCERTAIN (recorded; not live)" in output
    assert "WARNING: manual reconciliation required" in output
    assert f"Operation {operation['operation_id']}" in output
    moved = state / "fixtures" / f"{target_name}-moved"
    assert moved.is_dir()
    if mode == "replaced":
        assert target.is_dir()
        assert list(target.iterdir()) == []


# ---------------------------------------------------------------------------
# FIXUP-1 corrective evidence: F3 PR identifier redaction boundaries
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("invalid_saved", [
    "SAVED-PR-SENTINEL..BAD",
    "SAVED-PR-SENTINEL-force-12345678",
    "SAVED/PR-SENTINEL",
    "SAVED-PR-SENTINEL.",
])
def test_f3_invalid_saved_pr_identifiers_are_skipped_and_counted(
    tmp_path, invalid_saved,
):
    repo, _, _ = write_project(tmp_path)
    state = tmp_path / "state"
    _, _, store, operation, records = prepare_owned_journal(
        tmp_path, state=state, repo=repo,
    )
    payload = valid_match_state(operation, records)
    payload["prs"][invalid_saved] = {
        "stage": "STOPPED",
        "branch": "INVALID-SAVED-DETAIL-SENTINEL",
        "fixture_selection": {"version": 1, "cli_additions": [], "effective": ["extra"]},
    }
    # Add one malformed journal record so fixture-record anomalies are separate.
    malformed = state / "fixtures" / "operations" / ("a" * 64 + ".json")
    malformed.write_text("{" + "MALFORMED-RECORD-SENTINEL", encoding="utf-8")
    malformed.chmod(0o600)
    (state / "state.json").write_text(json.dumps(payload), encoding="utf-8")
    before = snapshot_tree(state)
    fixtures = run_explain(repo, state, "-c", "fixtures", "-d")
    all_output = run_explain(repo, state, "--all", "-d")
    assert snapshot_tree(state) == before
    sentinel = invalid_saved.split("..")[0].split("/")[0].split("-force")[0].rstrip(".")
    for output in (fixtures, all_output):
        assert invalid_saved not in output
        assert sentinel not in output
        assert "INVALID-SAVED-DETAIL-SENTINEL" not in output
        assert "MALFORMED-RECORD-SENTINEL" not in output
        assert "Invalid saved PR identifiers: 1 (redacted; reconciliation required)" in output
        assert "Saved PR fixture selections: INVALID (invalid saved PR identifier)" in output
        assert "Anomalies: 1 invalid fixture record(s)" in output
        assert "WARNING: manual reconciliation required" in output
        assert "Operation P1-00000001" in output
        assert "    P1" in output
    assert "Saved phase: UNCERTAIN (recorded; not live)" in fixtures
    details = run_explain(repo, state, "-c", "state", "-d")
    assert invalid_saved not in details


@pytest.mark.parametrize("invalid_operation", [
    "OP-PR-SENTINEL..BAD",
    "OP-PR-SENTINEL-force-12345678",
    "OP/PR-SENTINEL",
    "OP-PR-SENTINEL.",
])
def test_f3_invalid_lifecycle_pr_ids_are_redacted_and_taint_journal(
    tmp_path, invalid_operation,
):
    repo, _, _ = write_project(tmp_path)
    state = tmp_path / "state"
    _, _, store, operation, records = prepare_owned_journal(
        tmp_path, state=state, repo=repo,
    )
    (state / "state.json").write_text(
        json.dumps(valid_match_state(operation, records)), encoding="utf-8",
    )
    original_op_bytes = store.operation_path(operation["operation_id"]).read_bytes()
    original_inst_bytes = store.instance_path(records[0]["instance_id"]).read_bytes()
    bad_operation = copy.deepcopy(operation)
    bad_operation["pr_id"] = invalid_operation
    bad_instance = copy.deepcopy(records[0])
    bad_instance["pr_id"] = invalid_operation
    _atomic_bytes(
        store.operation_path(operation["operation_id"]),
        _fixture_record_bytes(bad_operation),
    )
    _atomic_bytes(
        store.instance_path(records[0]["instance_id"]),
        _fixture_record_bytes(bad_instance),
    )
    before = snapshot_tree(state)
    fixtures = run_explain(repo, state, "-c", "fixtures", "-d")
    all_output = run_explain(repo, state, "--all", "-d")
    assert snapshot_tree(state) == before
    sentinel = invalid_operation.split("..")[0].split("/")[0].split("-force")[0].rstrip(".")
    for output in (fixtures, all_output):
        assert invalid_operation not in output
        assert sentinel not in output
        assert "Saved phase: READY" not in output
        assert "Saved phase: CLEANED" not in output
        assert "Workflow fixture journal: INVALID" in output
        assert "Saved phase: UNCERTAIN (recorded; not live)" in output
        assert "PR: N/A" in output
        assert "WARNING: manual reconciliation required" in output
        assert "Recorded fixture operation: MATCH" not in output
    assert original_op_bytes != store.operation_path(operation["operation_id"]).read_bytes()
    assert original_inst_bytes != store.instance_path(records[0]["instance_id"]).read_bytes()


def test_f3_raw_render_negative_control_detects_leak():
    sentinel = "RAW-RENDER-PR-SENTINEL..BAD"
    raw = f"    {sentinel}\n"
    with pytest.raises(AssertionError):
        assert_redacted(raw, (sentinel,))


# ---------------------------------------------------------------------------
# FIXUP-2 corrective evidence: malformed attempt, inconsistent selection, fd
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "malformed",
    ["EXECUTION-SENTINEL-STRING", ["EXECUTION-SENTINEL-LIST"], 987654321],
    ids=["string", "list", "scalar"],
)
def test_f2fix_present_malformed_execution_is_invalid_not_absent(tmp_path, malformed):
    repo, _, _ = write_project(tmp_path)
    state = tmp_path / "state"
    _, _, store, operation, records = prepare_owned_journal(
        tmp_path, state=state, repo=repo,
    )
    base = valid_match_state(operation, records)
    (state / "state.json").write_text(json.dumps(base), encoding="utf-8")
    positive = run_explain(repo, state, "-c", "fixtures", "-d")
    assert "Attempt recorded fixture IDs: [rustfs]" in positive
    assert "Recorded fixture operation: MATCH (recorded fixture operation)" in positive
    assert "WARNING: manual reconciliation required" not in positive

    payload = copy.deepcopy(base)
    payload["prs"]["P1"]["execution"] = malformed
    (state / "state.json").write_text(json.dumps(payload), encoding="utf-8")
    before = snapshot_tree(state)
    fixtures = run_explain(repo, state, "-c", "fixtures", "-d")
    state_details = run_explain(repo, state, "-c", "state", "-d")
    all_details = run_explain(repo, state, "--all", "-d")
    assert snapshot_tree(state) == before
    assert "Recorded fixture operation: MATCH" not in fixtures
    assert "Recorded fixture operation: UNCERTAIN (invalid saved attempt evidence)" in fixtures
    assert "Attempt recorded fixture IDs: INVALID (malformed saved attempt)" in fixtures
    assert "WARNING: manual reconciliation required" in fixtures
    # Operation and instance records remain independently readable historical facts.
    assert f"Operation {operation['operation_id']}" in fixtures
    assert "Saved phase: READY (recorded; not live)" in fixtures
    assert "PR: P1 | Stage: VERIFY | Schema: codegrinder.fixture.lifecycle/2" in fixtures
    for output in (fixtures, state_details, all_details):
        assert "EXECUTION-SENTINEL" not in output
        assert "987654321" not in output
    for output in (state_details, all_details):
        assert "Execution status: INVALID (saved record)" in output

    # A missing execution key and an explicit null remain distinct N/A controls.
    for mode in ("absent", "null"):
        control = copy.deepcopy(base)
        if mode == "absent":
            control["prs"]["P1"].pop("execution")
        else:
            control["prs"]["P1"]["execution"] = None
        (state / "state.json").write_text(json.dumps(control), encoding="utf-8")
        output = run_explain(repo, state, "-c", "fixtures", "-d")
        assert "Attempt recorded fixture IDs: N/A (no saved attempt)" in output
        assert (
            "Recorded fixture operation: UNCERTAIN "
            "(recorded operation lacks saved attempt evidence)"
        ) in output
        assert "Recorded fixture operation: N/A (no saved attempt)" not in output
        assert "Recorded fixture operation: MATCH" not in output
        assert "WARNING: manual reconciliation required" in output


def test_f2fix_saved_addition_omitted_from_effective_is_rejected_by_fixture_and_state_views(tmp_path):
    repo, _, _ = write_project(tmp_path)
    state = tmp_path / "state"
    _, _, store, operation, records = prepare_multi_fixture_journal(
        tmp_path, state=state, repo=repo, fixture_ids=("rustfs", "other"),
    )
    selection = {
        "version": 1,
        "cli_additions": ["other"],
        "effective": ["rustfs", "other"],
    }
    base = valid_match_state(operation, records, selection=selection)
    (state / "state.json").write_text(json.dumps(base), encoding="utf-8")
    positive = run_explain(repo, state, "-c", "fixtures", "-d")
    assert "Saved PR-cycle selection: additions=[other] effective=[rustfs, other]" in positive
    assert "Attempt recorded fixture IDs: [rustfs, other]" in positive
    assert "Recorded fixture operation: MATCH (recorded fixture operation)" in positive
    assert "WARNING: manual reconciliation required" not in positive

    sentinel = "shadowextra"
    payload = copy.deepcopy(base)
    payload["prs"]["P1"]["fixture_selection"]["cli_additions"].append(sentinel)
    (state / "state.json").write_text(json.dumps(payload), encoding="utf-8")
    before = snapshot_tree(state)
    fixtures = run_explain(repo, state, "-c", "fixtures", "-d")
    state_details = run_explain(repo, state, "-c", "state", "-d")
    all_details = run_explain(repo, state, "--all", "-d")
    assert snapshot_tree(state) == before
    assert "Saved PR-cycle selection: INVALID (malformed saved fixture selection)" in fixtures
    assert "Recorded fixture operation: MATCH" not in fixtures
    assert "Recorded fixture operation: UNCERTAIN" in fixtures
    assert "WARNING: manual reconciliation required" in fixtures
    assert sentinel not in fixtures
    assert f"Operation {operation['operation_id']}" in fixtures
    assert "Saved fixture selection: INVALID (reconciliation required)" in state_details
    assert sentinel not in state_details
    assert "Saved effective fixture requirements:" not in state_details
    assert "Saved CLI fixture additions:" not in state_details
    assert "Saved PR-cycle selection: INVALID (malformed saved fixture selection)" in all_details
    assert "Saved fixture selection: INVALID (reconciliation required)" in all_details
    assert "Recorded fixture operation: MATCH" not in all_details
    assert sentinel not in all_details


@pytest.mark.parametrize("target_name", ["fixtures", "operations", "instances"])
def test_f2fix_named_directory_metadata_failure_closes_descriptor(
    tmp_path, monkeypatch, target_name,
):
    repo, _, _ = write_project(tmp_path / target_name)
    state = tmp_path / target_name / "state"
    prepare_owned_journal(tmp_path / target_name, state=state, repo=repo)
    target = (
        state / "fixtures" if target_name == "fixtures"
        else state / "fixtures" / target_name
    )
    target_info = target.stat()
    target_identity = (target_info.st_dev, target_info.st_ino)
    real_open = os.open
    real_fstat = os.fstat
    real_close = os.close
    captured: list[int] = []
    faults: list[int] = []

    def fake_open(path, flags, mode=0o777, *, dir_fd=None):
        fd = real_open(path, flags, mode, dir_fd=dir_fd)
        if isinstance(path, str) and path == target_name and dir_fd is not None:
            info = real_fstat(fd)
            if (info.st_dev, info.st_ino) == target_identity:
                captured.append(fd)
        return fd

    def fake_fstat(fd):
        if captured and fd == captured[0] and not faults:
            faults.append(fd)
            raise OSError(errno.EIO, "FSTAT-FAULT-SENTINEL")
        return real_fstat(fd)

    before = snapshot_tree(state)
    with monkeypatch.context() as patch:
        patch.setattr(fixture_diagnostics.os, "open", fake_open)
        patch.setattr(fixture_diagnostics.os, "fstat", fake_fstat)
        output = run_explain(repo, state, "-c", "fixtures", "-d")
    assert snapshot_tree(state) == before
    assert len(captured) == 1
    assert faults == captured
    expected = (
        "Workflow fixture journal: INVALID (fixture journal directory unsafe)"
        if target_name == "fixtures"
        else "Workflow fixture journal: INVALID (fixture journal subdirectory unsafe)"
    )
    assert expected in output
    assert "FSTAT-FAULT-SENTINEL" not in output
    assert "Traceback" not in output
    assert "WARNING: manual reconciliation required" in output
    assert "Saved phase: READY" not in output
    assert "Saved phase: CLEANED" not in output

    closed = False
    try:
        real_fstat(captured[0])
    except OSError as exc:
        closed = exc.errno == errno.EBADF
    finally:
        if not closed:
            try:
                real_close(captured[0])
            except OSError:
                pass
    assert closed, "opened named-directory descriptor remained open after metadata failure"

# ---------------------------------------------------------------------------
# FIXUP-3 corrective evidence: whole-state invalidity is not absent selection
# ---------------------------------------------------------------------------


def test_review3_f1_invalid_saved_state_is_not_absent_fixture_selection(
    tmp_path, monkeypatch,
):
    repo, conf, roadmap = write_project(tmp_path)
    config = load_config(conf, cwd=repo)
    no_roadmap_config = replace(config, roadmap_path=None)
    guide = repo / "guide.md"
    state = tmp_path / "state"
    _, _, _store, operation, records = prepare_owned_journal(
        tmp_path, state=state, repo=repo,
    )
    base = valid_match_state(operation, records)
    state_file = state / "state.json"
    instance_id = records[0]["instance_id"]
    provenance = _sha256(operation["trusted_selection"])
    source_commit = operation["trusted_selection"]["commit"]

    for module, name in (
        (fixture_lifecycle, "_provider_call"),
        (fixture_lifecycle, "_provider_status"),
        (fixture_lifecycle, "FixtureRecovery"),
        (fixture_probes, "probe_health"),
        (fixture_probes, "probe_s3_list"),
        (fixture_probes, "probe_s3_head_absent"),
    ):
        if hasattr(module, name):
            monkeypatch.setattr(module, name, _forbidden_fixture_effect)

    def explain(category_config, category_roadmap, *, details=False,
                all_categories=False, categories=None):
        return diagnostics.explain(
            category_config,
            repo=repo,
            state_dir=state,
            roadmap=category_roadmap,
            guide=guide,
            categories=None if all_categories else categories,
            all_categories=all_categories,
            details=details,
        )

    def assert_recorded_journal_facts(output: str) -> None:
        assert "Workflow fixture journal: PRESENT" in output
        assert (
            "Workflow operations: 1 recorded; instances: 1 recorded; "
            "anomalies: 0; truncation: none"
        ) in output
        assert f"Operation {operation['operation_id']}" in output
        assert "Saved phase: READY (recorded; not live)" in output
        assert f"instance={instance_id}" in output
        assert f"provenance_sha256={provenance}" in output
        assert f"commit={source_commit}" in output

    # Valid saved matching P1 evidence with no configured roadmap remains fully
    # visible; the current roadmap unavailability is reported separately.
    state_file.write_text(json.dumps(base), encoding="utf-8")
    assert diagnostic_state._read_state(state)[1] == "PRESENT"
    before = snapshot_tree(state)
    valid_concise = explain(
        no_roadmap_config, None, categories=("fixtures",),
    )
    valid_detailed = explain(
        no_roadmap_config, None, categories=("fixtures",), details=True,
    )
    valid_all = explain(
        no_roadmap_config, None, all_categories=True, details=True,
    )
    assert snapshot_tree(state) == before
    for output in (valid_concise, valid_detailed, valid_all):
        assert "Saved PR fixture selections: PRESENT (1 PR row(s))" in output
        assert "WARNING: manual reconciliation required" not in output
    for output in (valid_detailed, valid_all):
        assert "Recorded fixture operation: MATCH (recorded fixture operation)" in output
    assert "Current roadmap fixture requirements: N/A (roadmap not configured)" in valid_detailed
    assert "Current roadmap requirement: N/A (roadmap not configured)" in valid_detailed
    assert "    P1" in valid_detailed
    assert "Saved PR-cycle selection: additions=[none] effective=[rustfs]" in valid_detailed
    assert "Attempt recorded fixture IDs: [rustfs]" in valid_detailed
    assert_recorded_journal_facts(valid_detailed)

    sentinel = "SAVED-STATE-SECRET-SENTINEL"
    invalid_cases = (
        (
            "malformed-json",
            '{"prs": {"P1": {"secret": "' + sentinel + '"',
            "INVALID (state unreadable, unsafe, malformed or oversized)",
        ),
        (
            "prs-list",
            json.dumps({"prs": [{"id": "P1", "secret": sentinel}]}),
            "INVALID (state structure)",
        ),
        (
            "non-dict-entry",
            json.dumps({"prs": {"P1": sentinel}}),
            "INVALID (PR entries)",
        ),
    )

    for label, raw_state, expected_status in invalid_cases:
        state_file.write_text(raw_state, encoding="utf-8")
        saved, read_status = diagnostic_state._read_state(state)
        assert saved is None, label
        assert read_status == expected_status, label
        assert read_status.startswith("INVALID"), label
        before = snapshot_tree(state)
        journal_before = snapshot_tree(state / "fixtures")
        concise = explain(no_roadmap_config, None, categories=("fixtures",))
        detailed = explain(
            no_roadmap_config, None, categories=("fixtures",), details=True,
        )
        all_details = explain(
            no_roadmap_config, None, all_categories=True, details=True,
        )
        state_details = explain(
            no_roadmap_config, None, categories=("state",), details=True,
        )
        assert snapshot_tree(state) == before, label
        assert snapshot_tree(state / "fixtures") == journal_before, label
        # The defect oracle: invalid whole state must not collapse into an
        # absent selection or omit fixture reconciliation.
        assert "Saved PR fixture selections: INVALID (saved workflow state)" in concise, label
        for output in (concise, detailed, all_details):
            assert "Saved PR fixture selections: INVALID (saved workflow state)" in output, label
            assert "N/A (no saved fixture selections)" not in output, label
            assert "WARNING: manual reconciliation required" in output, label
            assert "Recorded fixture operation: MATCH" not in output, label
            assert sentinel not in output, label
        for output in (detailed, all_details):
            assert (
                "    INVALID (saved workflow state; PR rows unavailable)" in output
            ), label
            assert "    N/A (no roadmap or saved PR rows)" not in output, label
            assert_recorded_journal_facts(output)
        assert f"State file status: {expected_status}" in state_details, label
        assert f"State file status: {expected_status}" in all_details, label

    # Invalid whole state with a valid roadmap P1 row retains PR row labels
    # without inventing a MATCH or suppressing recorded journal facts.
    for label, raw_state, expected_status in invalid_cases:
        state_file.write_text(raw_state, encoding="utf-8")
        assert diagnostic_state._read_state(state)[1] == expected_status, label
        concise = explain(config, roadmap, categories=("fixtures",))
        detailed = explain(config, roadmap, categories=("fixtures",), details=True)
        all_details = explain(config, roadmap, all_categories=True, details=True)
        state_details = explain(config, roadmap, categories=("state",), details=True)
        for output in (concise, detailed, all_details):
            assert "Saved PR fixture selections: INVALID (saved workflow state)" in output, label
            assert "WARNING: manual reconciliation required" in output, label
            assert "Recorded fixture operation: MATCH" not in output, label
            assert sentinel not in output, label
        assert "    P1" in detailed, label
        assert "Current roadmap requirement: rustfs" in detailed, label
        assert "Saved PR-cycle selection: INVALID (saved workflow state)" in detailed, label
        assert "Attempt recorded fixture IDs: INVALID (saved workflow state)" in detailed, label
        assert "Recorded fixture operation: INVALID (saved workflow state)" in detailed, label
        assert "    N/A (no roadmap or saved PR rows)" not in detailed, label
        assert_recorded_journal_facts(detailed)
        assert f"State file status: {expected_status}" in state_details, label
        assert f"State file status: {expected_status}" in all_details, label

    # A present valid operation with missing state.json is uncertain association,
    # not clean absence; operation-derived PR rows remain visible.
    state_file.unlink()
    assert diagnostic_state._read_state(state)[1] == "NOT_STARTED"
    before = snapshot_tree(state)
    concise = explain(no_roadmap_config, None, categories=("fixtures",))
    detailed = explain(
        no_roadmap_config, None, categories=("fixtures",), details=True,
    )
    all_details = explain(
        no_roadmap_config, None, all_categories=True, details=True,
    )
    state_details = explain(
        no_roadmap_config, None, categories=("state",), details=True,
    )
    assert snapshot_tree(state) == before
    for output in (concise, detailed, all_details):
        assert (
            "Saved PR fixture selections: UNCERTAIN "
            "(recorded operation lacks saved attempt evidence)"
        ) in output
        assert "Saved PR fixture selections: INVALID" not in output
        assert "Saved PR fixture selections: N/A (no saved fixture selections)" not in output
        assert "WARNING: manual reconciliation required" in output
        assert "Recorded fixture operation: MATCH" not in output
    for output in (detailed, all_details):
        assert "    P1" in output
        assert (
            "Recorded fixture operation: UNCERTAIN "
            "(recorded operation lacks saved attempt evidence)"
        ) in output
        assert "Saved PR-cycle selection: N/A (no saved state)" in output
        assert "Attempt recorded fixture IDs: N/A (no saved state)" in output
        assert "    N/A (no roadmap or saved PR rows)" not in output
        assert "    INVALID (saved workflow state; PR rows unavailable)" not in output
        assert_recorded_journal_facts(output)
    assert "State file status: NOT_STARTED" in state_details

    # A present state with no PR entry for the valid operation is likewise
    # uncertain, with the operation-derived row visible.
    state_file.write_text(json.dumps({"prs": {}}), encoding="utf-8")
    assert diagnostic_state._read_state(state)[1] == "PRESENT"
    before = snapshot_tree(state)
    concise = explain(no_roadmap_config, None, categories=("fixtures",))
    detailed = explain(
        no_roadmap_config, None, categories=("fixtures",), details=True,
    )
    all_details = explain(
        no_roadmap_config, None, all_categories=True, details=True,
    )
    state_details = explain(
        no_roadmap_config, None, categories=("state",), details=True,
    )
    assert snapshot_tree(state) == before
    for output in (concise, detailed, all_details):
        assert (
            "Saved PR fixture selections: UNCERTAIN "
            "(recorded operation lacks saved attempt evidence)"
        ) in output
        assert "Saved PR fixture selections: INVALID" not in output
        assert "Saved PR fixture selections: N/A (no saved fixture selections)" not in output
        assert "WARNING: manual reconciliation required" in output
        assert "Recorded fixture operation: MATCH" not in output
    for output in (detailed, all_details):
        assert "    P1" in output
        assert (
            "Recorded fixture operation: UNCERTAIN "
            "(recorded operation lacks saved attempt evidence)"
        ) in output
        assert "Saved PR-cycle selection: N/A (no saved PR entry)" in output
        assert "Attempt recorded fixture IDs: N/A (no saved PR entry)" in output
        assert "    N/A (no roadmap or saved PR rows)" not in output
        assert "    INVALID (saved workflow state; PR rows unavailable)" not in output
        assert_recorded_journal_facts(output)
    assert "State file status: PRESENT" in state_details

    # A genuinely empty journal with absent state or empty saved PR rows stays
    # clean absence without a fixture warning.
    empty_journal = tmp_path / "empty-journal"
    for directory in (
        empty_journal,
        empty_journal / "fixtures",
        empty_journal / "fixtures" / "operations",
        empty_journal / "fixtures" / "instances",
    ):
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        directory.chmod(0o700)
    state = empty_journal
    assert diagnostic_state._read_state(state)[1] == "NOT_STARTED"
    before = snapshot_tree(state)
    concise = explain(no_roadmap_config, None, categories=("fixtures",))
    detailed = explain(
        no_roadmap_config, None, categories=("fixtures",), details=True,
    )
    all_details = explain(
        no_roadmap_config, None, all_categories=True, details=True,
    )
    state_details = explain(
        no_roadmap_config, None, categories=("state",), details=True,
    )
    assert snapshot_tree(state) == before
    for output in (concise, detailed, all_details):
        assert "Saved PR fixture selections: N/A (no saved fixture selections)" in output
        assert "Saved PR fixture selections: UNCERTAIN" not in output
        assert "Saved PR fixture selections: INVALID" not in output
        assert "WARNING: manual reconciliation required" not in output
        assert "Recorded fixture operation: MATCH" not in output
    assert "    N/A (no roadmap or saved PR rows)" in detailed
    assert "    INVALID (saved workflow state; PR rows unavailable)" not in detailed
    assert "Workflow fixture journal: PRESENT (empty)" in detailed
    assert "State file status: NOT_STARTED" in state_details

    (empty_journal / "state.json").write_text(
        json.dumps({"prs": {}}), encoding="utf-8",
    )
    assert diagnostic_state._read_state(state)[1] == "PRESENT"
    before = snapshot_tree(state)
    concise = explain(no_roadmap_config, None, categories=("fixtures",))
    detailed = explain(
        no_roadmap_config, None, categories=("fixtures",), details=True,
    )
    all_details = explain(
        no_roadmap_config, None, all_categories=True, details=True,
    )
    state_details = explain(
        no_roadmap_config, None, categories=("state",), details=True,
    )
    assert snapshot_tree(state) == before
    for output in (concise, detailed, all_details):
        assert "Saved PR fixture selections: N/A (no saved fixture selections)" in output
        assert "Saved PR fixture selections: UNCERTAIN" not in output
        assert "Saved PR fixture selections: INVALID" not in output
        assert "WARNING: manual reconciliation required" not in output
        assert "Recorded fixture operation: MATCH" not in output
    assert "    N/A (no roadmap or saved PR rows)" in detailed
    assert "    INVALID (saved workflow state; PR rows unavailable)" not in detailed
    assert "Workflow fixture journal: PRESENT (empty)" in detailed
    assert "State file status: PRESENT" in state_details


# ---------------------------------------------------------------------------
# FIXUP-4 corrective evidence: bounded PR rows cannot hide invalid evidence
# ---------------------------------------------------------------------------


def _forbid_explain_effects(monkeypatch) -> None:
    for module, name in (
        (engine, "single_runner"),
        (engine, "DefaultOrchestrator"),
        (fixture_lifecycle, "FixtureManager"),
        (fixture_lifecycle, "FixtureRecovery"),
        (fixture_lifecycle, "_provider_call"),
        (fixture_lifecycle, "_provider_status"),
        (fixture_probes, "probe_health"),
        (fixture_probes, "probe_s3_list"),
        (fixture_probes, "probe_s3_head_absent"),
        (cli, "single_runner"),
        (cli, "DefaultOrchestrator"),
    ):
        if hasattr(module, name):
            monkeypatch.setattr(module, name, _forbidden_fixture_effect)
    for method in ("require_runner_lock", "write_operation", "write_instance",
                   "private_directory", "_ensure_root", "new_instance_id"):
        monkeypatch.setattr(FixtureStore, method, _forbidden_fixture_effect, raising=False)


def test_review4_f1_over_limit_pr_rows_require_reconciliation(tmp_path, monkeypatch):
    repo, conf, _roadmap = write_project(tmp_path)
    config = load_config(conf, cwd=repo)
    no_roadmap_config = replace(config, roadmap_path=None)
    guide = repo / "guide.md"
    state = tmp_path / "state"
    _, _, _store, operation, records = prepare_owned_journal(
        tmp_path, state=state, repo=repo,
    )
    state_file = state / "state.json"
    state_file.write_text(json.dumps(valid_match_state(operation, records)), encoding="utf-8")
    _forbid_explain_effects(monkeypatch)

    def explain(category_config, category_roadmap, *, details=False,
                all_categories=False, categories=None):
        return diagnostics.explain(
            category_config,
            repo=repo,
            state_dir=state,
            roadmap=category_roadmap,
            guide=guide,
            categories=None if all_categories else categories,
            all_categories=all_categories,
            details=details,
        )

    def assert_recorded_journal_facts(output: str) -> None:
        assert "Workflow fixture journal: PRESENT" in output
        assert (
            "Workflow operations: 1 recorded; instances: 1 recorded; "
            "anomalies: 0; truncation: none"
        ) in output
        assert f"Operation {operation['operation_id']}" in output
        assert "Saved phase: READY (recorded; not live)" in output
        assert f"instance={records[0]['instance_id']}" in output

    # Positive control: valid P1 selection and journal correlate without
    # truncation or reconciliation warnings.
    before = snapshot_tree(state)
    valid_concise = explain(no_roadmap_config, None, categories=("fixtures",))
    assert snapshot_tree(state) == before
    valid_detailed = explain(
        no_roadmap_config, None, categories=("fixtures",), details=True,
    )
    assert snapshot_tree(state) == before
    valid_all = explain(
        no_roadmap_config, None, all_categories=True, details=True,
    )
    assert snapshot_tree(state) == before
    for output in (valid_concise, valid_detailed, valid_all):
        assert "Saved PR fixture selections: PRESENT (1 PR row(s))" in output
        assert "WARNING: manual reconciliation required" not in output
    assert "Recorded fixture operation: MATCH (recorded fixture operation)" in valid_detailed
    assert "recorded phase=READY" in valid_detailed
    assert "Saved PR fixture selections: PRESENT (1 PR row(s))" in valid_all
    assert_recorded_journal_facts(valid_detailed)
    assert_recorded_journal_facts(valid_all)

    sentinel = "OMITTED-PR-SELECTION-SECRET-SENTINEL"
    entries = {f"P{index:04d}": {} for index in range(999)}
    entries["P1"] = {}
    entries["Z9999"] = {
        "stage": "CODE",
        "fixture_selection": {
            "version": 1, "cli_additions": [sentinel], "effective": [],
        },
    }
    assert len(entries) == 1001
    state_file.write_text(json.dumps({"prs": entries}), encoding="utf-8")
    saved, read_status = diagnostic_state._read_state(state)
    assert saved is not None
    assert read_status == "PRESENT"
    assert len(saved["prs"]) == 1001
    view = fixture_diagnostics.collect_fixture_view(
        state_dir=state,
        specs=config.fixtures,
        roadmap_config=None,
        roadmap_status="N/A (roadmap not configured)",
        state=saved,
        state_status=read_status,
    )
    assert len(view.prs) == 1000
    assert all(pr.pr_id != "Z9999" for pr in view.prs)
    assert view.pr_rows_truncated is True

    before = snapshot_tree(state)
    concise = explain(no_roadmap_config, None, categories=("fixtures",))
    assert snapshot_tree(state) == before
    detailed = explain(
        no_roadmap_config, None, categories=("fixtures",), details=True,
    )
    assert snapshot_tree(state) == before
    all_details = explain(
        no_roadmap_config, None, all_categories=True, details=True,
    )
    assert snapshot_tree(state) == before
    exact_summary = (
        "Saved PR fixture selections: TRUNCATED "
        "(first 1000 PR rows; omitted PR evidence not summarized)"
    )
    for output in (concise, detailed, all_details):
        assert exact_summary in output
        assert "WARNING: manual reconciliation required" in output
        assert "Saved PR fixture selections: N/A" not in output
        assert "Saved PR fixture selections: PRESENT (1000 PR row(s))" not in output
        assert sentinel not in output
        assert "Recorded fixture operation: MATCH" not in output
    for output in (detailed, all_details):
        assert "    TRUNCATED (first 1000 PR rows)" in output
        assert "    Z9999" not in output
        assert_recorded_journal_facts(output)
    assert view.requires_reconciliation is True

    # An omitted valid selection gets the same conservative incomplete display.
    entries["Z9999"] = {
        "stage": "CODE",
        "fixture_selection": {
            "version": 1, "cli_additions": [], "effective": ["rustfs"],
        },
    }
    state_file.write_text(json.dumps({"prs": entries}), encoding="utf-8")
    saved, read_status = diagnostic_state._read_state(state)
    assert read_status == "PRESENT"
    view = fixture_diagnostics.collect_fixture_view(
        state_dir=state,
        specs=config.fixtures,
        roadmap_config=None,
        roadmap_status="N/A (roadmap not configured)",
        state=saved,
        state_status=read_status,
    )
    assert len(view.prs) == 1000 and view.pr_rows_truncated is True
    before = snapshot_tree(state)
    concise = explain(no_roadmap_config, None, categories=("fixtures",))
    detailed = explain(
        no_roadmap_config, None, categories=("fixtures",), details=True,
    )
    all_details = explain(
        no_roadmap_config, None, all_categories=True, details=True,
    )
    assert snapshot_tree(state) == before
    for output in (concise, detailed, all_details):
        assert exact_summary in output
        assert "WARNING: manual reconciliation required" in output
        assert "Saved PR fixture selections: N/A" not in output
        assert "Saved PR fixture selections: PRESENT (1000 PR row(s))" not in output
        assert "Saved PR-cycle selection: additions=[none] effective=[rustfs]" not in output
        assert "Recorded fixture operation: MATCH" not in output
    for output in (detailed, all_details):
        assert "    TRUNCATED (first 1000 PR rows)" in output
        assert "    Z9999" not in output
        assert_recorded_journal_facts(output)
    assert view.requires_reconciliation is True

    # A visible invalid selection retains precedence over the truncation summary
    # while the bounded-row marker and reconciliation warning remain present.
    entries["P1"] = {
        "stage": "CODE",
        "fixture_selection": {
            "version": 1, "cli_additions": [sentinel], "effective": [],
        },
    }
    entries["Z9999"] = {}
    state_file.write_text(json.dumps({"prs": entries}), encoding="utf-8")
    saved, read_status = diagnostic_state._read_state(state)
    assert read_status == "PRESENT"
    before = snapshot_tree(state)
    concise = explain(no_roadmap_config, None, categories=("fixtures",))
    detailed = explain(
        no_roadmap_config, None, categories=("fixtures",), details=True,
    )
    all_details = explain(
        no_roadmap_config, None, all_categories=True, details=True,
    )
    assert snapshot_tree(state) == before
    invalid_summary = (
        "Saved PR fixture selections: INVALID "
        "(malformed or unavailable saved selection)"
    )
    for output in (concise, detailed, all_details):
        assert invalid_summary in output
        assert "Saved PR fixture selections: TRUNCATED" not in output
        assert "WARNING: manual reconciliation required" in output
        assert sentinel not in output
    for output in (detailed, all_details):
        assert "    TRUNCATED (first 1000 PR rows)" in output
        assert "Saved PR-cycle selection: INVALID (malformed saved fixture selection)" in output
        assert_recorded_journal_facts(output)


def test_review4_f1_exact_limit_controls_retain_absent_and_present(tmp_path, monkeypatch):
    repo, conf, _roadmap = write_project(tmp_path)
    config = load_config(conf, cwd=repo)
    no_roadmap_config = replace(config, roadmap_path=None)
    guide = repo / "guide.md"
    state = tmp_path / "state"
    _, _, _store, operation, records = prepare_owned_journal(
        tmp_path, state=state, repo=repo,
    )
    base_p1 = valid_match_state(operation, records)["prs"]["P1"]
    state_file = state / "state.json"
    _forbid_explain_effects(monkeypatch)

    def explain(*, details=False, all_categories=False, state_dir=state):
        return diagnostics.explain(
            no_roadmap_config,
            repo=repo,
            state_dir=state_dir,
            roadmap=None,
            guide=guide,
            categories=None if all_categories else ("fixtures",),
            all_categories=all_categories,
            details=details,
        )

    cases = (
        (
            "999-visible-valid",
            998,
            copy.deepcopy(base_p1),
            "Saved PR fixture selections: PRESENT (999 PR row(s))",
            False,
            False,
            "MATCH",
        ),
        (
            "1000-visible-valid",
            999,
            copy.deepcopy(base_p1),
            "Saved PR fixture selections: PRESENT (1000 PR row(s))",
            False,
            False,
            "MATCH",
        ),
        (
            "1000-operation-without-execution",
            999,
            {},
            "Saved PR fixture selections: UNCERTAIN "
            "(recorded operation lacks saved attempt evidence)",
            True,
            True,
            "MISSING",
        ),
    )
    for (
        label,
        filler_count,
        p1_entry,
        expected_summary,
        expected_reconciliation,
        expected_warning,
        expected_operation,
    ) in cases:
        entries = {f"P{index:04d}": {} for index in range(filler_count)}
        entries["P1"] = p1_entry
        assert len(entries) in (999, 1000), label
        state_file.write_text(json.dumps({"prs": entries}), encoding="utf-8")
        saved, read_status = diagnostic_state._read_state(state)
        assert read_status == "PRESENT", label
        view = fixture_diagnostics.collect_fixture_view(
            state_dir=state,
            specs=config.fixtures,
            roadmap_config=None,
            roadmap_status="N/A (roadmap not configured)",
            state=saved,
            state_status=read_status,
        )
        assert len(view.prs) == len(entries), label
        assert view.pr_rows_truncated is False, label
        assert view.missing_association is expected_reconciliation, label
        assert view.requires_reconciliation is expected_reconciliation, label
        before = snapshot_tree(state)
        concise = explain()
        detailed = explain(details=True)
        all_details = explain(all_categories=True, details=True)
        assert snapshot_tree(state) == before, label
        for output in (concise, detailed, all_details):
            assert expected_summary in output, label
            if expected_warning:
                assert "WARNING: manual reconciliation required" in output, label
            else:
                assert "WARNING: manual reconciliation required" not in output, label
        for output in (detailed, all_details):
            if expected_operation == "MATCH":
                assert (
                    "Recorded fixture operation: MATCH (recorded fixture operation)"
                    in output
                ), label
                assert "Recorded fixture operation: UNCERTAIN" not in output, label
            else:
                assert (
                    "Recorded fixture operation: UNCERTAIN "
                    "(recorded operation lacks saved attempt evidence)"
                ) in output, label
                assert "Recorded fixture operation: MATCH" not in output, label
                assert "Saved PR-cycle selection: N/A (no saved fixture selection)" in output, label
                assert "Attempt recorded fixture IDs: N/A (no saved attempt)" in output, label
            assert "    TRUNCATED (first 1000 PR rows)" not in output, label
            assert (
                "Workflow operations: 1 recorded; instances: 1 recorded; "
                "anomalies: 0; truncation: none"
            ) in output, label

    # With no fixture journal at all, the same 1,000-row empty-selection state
    # remains genuinely absent rather than uncertain.
    no_journal_state = tmp_path / "no-journal-state"
    no_journal_state.mkdir(mode=0o700)
    no_journal_state.chmod(0o700)
    entries = {f"P{index:04d}": {} for index in range(999)}
    entries["P1"] = {}
    assert len(entries) == 1000
    (no_journal_state / "state.json").write_text(
        json.dumps({"prs": entries}), encoding="utf-8",
    )
    saved, read_status = diagnostic_state._read_state(no_journal_state)
    assert read_status == "PRESENT"
    view = fixture_diagnostics.collect_fixture_view(
        state_dir=no_journal_state,
        specs=config.fixtures,
        roadmap_config=None,
        roadmap_status="N/A (roadmap not configured)",
        state=saved,
        state_status=read_status,
    )
    assert len(view.prs) == len(entries)
    assert view.pr_rows_truncated is False
    assert view.missing_association is False
    assert view.requires_reconciliation is False
    before = snapshot_tree(no_journal_state)
    concise = explain(state_dir=no_journal_state)
    detailed = explain(details=True, state_dir=no_journal_state)
    all_details = explain(all_categories=True, details=True, state_dir=no_journal_state)
    assert snapshot_tree(no_journal_state) == before
    for output in (concise, detailed, all_details):
        assert "Saved PR fixture selections: N/A (no saved fixture selections)" in output
        assert "Saved PR fixture selections: UNCERTAIN" not in output
        assert "WARNING: manual reconciliation required" not in output
        assert "Recorded fixture operation: MATCH" not in output
    for output in (detailed, all_details):
        assert "Workflow fixture journal: N/A (fixture journal not initialized)" in output
        assert (
            "Workflow operations: 0 recorded; instances: 0 recorded; "
            "anomalies: 0; truncation: none"
        ) in output
        assert "Recorded fixture operation: UNCERTAIN" not in output
        assert "    TRUNCATED (first 1000 PR rows)" not in output


def test_review4_f1_roadmap_only_union_truncation_is_generic(tmp_path):
    def collect(count):
        roadmap_config = {
            "prs": [{"id": f"R{index:04d}"} for index in range(count)],
        }
        return fixture_diagnostics.collect_fixture_view(
            state_dir=None,
            specs={},
            roadmap_config=roadmap_config,
            roadmap_status="VALID",
            state=None,
            state_status="N/A (no repository or roadmap)",
        )

    over = collect(1001)
    assert len(over.prs) == 1000
    assert over.pr_rows_truncated is True
    assert over.saved_state_status.startswith("N/A")
    assert over.requires_reconciliation is True
    assert diagnostics._saved_selection_summary(over) == (
        "TRUNCATED (first 1000 PR rows; omitted PR evidence not summarized)"
    )

    exact = collect(1000)
    assert len(exact.prs) == 1000
    assert exact.pr_rows_truncated is False
    assert exact.requires_reconciliation is False
    assert diagnostics._saved_selection_summary(exact) == (
        "N/A (no saved fixture selections)"
    )


def test_review6_f1_operation_without_saved_attempt_is_uncertain(tmp_path, monkeypatch):
    repo, _, _ = write_project(tmp_path)
    state = tmp_path / "state"
    _, _, _store, operation, records = prepare_owned_journal(
        tmp_path, state=state, repo=repo,
    )
    _forbid_explain_effects(monkeypatch)
    assert not (state / "state.json").exists()

    before = snapshot_tree(state)
    detailed = run_explain(repo, state, "-c", "fixtures", "-d")
    assert snapshot_tree(state) == before

    # The valid journal and its recorded historical phase are still visible.
    assert "Workflow fixture journal: PRESENT" in detailed
    assert (
        "Workflow operations: 1 recorded; instances: 1 recorded; "
        "anomalies: 0; truncation: none"
    ) in detailed
    assert "Saved phase: READY (recorded; not live)" in detailed
    assert "Live fixture observation: NOT_PERFORMED" in detailed
    assert f"Operation {operation['operation_id']}" in detailed
    assert f"instance={records[0]['instance_id']}" in detailed

    # The valid operation lacks saved attempt evidence: association is
    # uncertain, not clean absence, and requires advisory reconciliation.
    assert (
        "Recorded fixture operation: UNCERTAIN "
        "(recorded operation lacks saved attempt evidence)"
    ) in detailed
    assert "Attempt recorded fixture IDs: N/A (no saved state)" in detailed
    assert "Saved PR-cycle selection: N/A (no saved state)" in detailed
    assert "WARNING: manual reconciliation required" in detailed
    concise = run_explain(repo, state, "-c", "fixtures")
    all_details = run_explain(repo, state, "--all", "-d")
    assert snapshot_tree(state) == before
    for output in (concise, all_details):
        assert "Saved PR fixture selections: UNCERTAIN (recorded operation lacks saved attempt evidence)" in output
        assert "WARNING: manual reconciliation required for fixture evidence" in output
    assert "Workflow fixture journal: PRESENT" in all_details


def test_review6_f1_missing_association_production_variants(tmp_path, monkeypatch):
    cases = (
        "absent-state",
        "no-pr-entry",
        "absent-execution",
        "null-execution",
    )
    for mode in cases:
        case_dir = tmp_path / mode
        case_dir.mkdir()
        repo, _, _ = write_project(case_dir)
        state = case_dir / "state"
        _, _, _store, operation, records = prepare_owned_journal(
            case_dir, state=state, repo=repo,
        )
        state_file = state / "state.json"
        if mode == "no-pr-entry":
            state_file.write_text(json.dumps({"prs": {}}), encoding="utf-8")
        elif mode in ("absent-execution", "null-execution"):
            payload = valid_match_state(operation, records)
            if mode == "absent-execution":
                payload["prs"]["P1"].pop("execution")
            else:
                payload["prs"]["P1"]["execution"] = None
            state_file.write_text(json.dumps(payload), encoding="utf-8")
        else:
            assert not state_file.exists()

        with monkeypatch.context() as patch:
            _forbid_explain_effects(patch)
            before = snapshot_tree(state)
            concise = run_explain(repo, state, "-c", "fixtures")
            detailed = run_explain(repo, state, "-c", "fixtures", "-d")
            all_details = run_explain(repo, state, "--all", "-d")
            assert snapshot_tree(state) == before, mode

        for output in (concise, detailed, all_details):
            assert "Workflow fixture journal: PRESENT" in output, mode
            assert (
                "Workflow operations: 1 recorded; instances: 1 recorded; "
                "anomalies: 0; truncation: none"
            ) in output, mode
            assert "Live fixture observation: NOT_PERFORMED" in output, mode
            assert "WARNING: manual reconciliation required" in output, mode
            assert "Recorded fixture operation: MATCH" not in output, mode
            if mode in ("absent-state", "no-pr-entry"):
                assert (
                    "Saved PR fixture selections: UNCERTAIN "
                    "(recorded operation lacks saved attempt evidence)"
                ) in output, mode
            else:
                assert (
                    "Saved PR fixture selections: PRESENT (1 PR row(s))"
                ) in output, mode
                assert "Saved PR fixture selections: UNCERTAIN" not in output, mode
        for output in (detailed, all_details):
            assert "    P1" in output, mode
            assert "Saved phase: READY (recorded; not live)" in output, mode
            assert (
                "Recorded fixture operation: UNCERTAIN "
                "(recorded operation lacks saved attempt evidence)"
            ) in output, mode
            if mode == "absent-state":
                assert "Saved PR-cycle selection: N/A (no saved state)" in output, mode
                assert "Attempt recorded fixture IDs: N/A (no saved state)" in output, mode
            elif mode == "no-pr-entry":
                assert "Saved PR-cycle selection: N/A (no saved PR entry)" in output, mode
                assert "Attempt recorded fixture IDs: N/A (no saved PR entry)" in output, mode
            else:
                assert (
                    "Saved PR-cycle selection: additions=[none] effective=[rustfs]"
                ) in output, mode
                assert "Attempt recorded fixture IDs: N/A (no saved attempt)" in output, mode


def test_review6_f1_operation_row_visible_without_roadmap_or_state(
    tmp_path, monkeypatch,
):
    repo, conf, _roadmap = write_project(tmp_path)
    config = load_config(conf, cwd=repo)
    no_roadmap_config = replace(config, roadmap_path=None)
    guide = repo / "guide.md"
    state = tmp_path / "state"
    _, _, _store, operation, records = prepare_owned_journal(
        tmp_path, state=state, repo=repo,
    )
    _forbid_explain_effects(monkeypatch)
    assert not (state / "state.json").exists()
    before = snapshot_tree(state)
    concise = diagnostics.explain(
        no_roadmap_config,
        repo=repo,
        state_dir=state,
        roadmap=None,
        guide=guide,
        categories=("fixtures",),
    )
    detailed = diagnostics.explain(
        no_roadmap_config,
        repo=repo,
        state_dir=state,
        roadmap=None,
        guide=guide,
        categories=("fixtures",),
        details=True,
    )
    all_details = diagnostics.explain(
        no_roadmap_config,
        repo=repo,
        state_dir=state,
        roadmap=None,
        guide=guide,
        all_categories=True,
        details=True,
    )
    assert snapshot_tree(state) == before
    for output in (concise, detailed, all_details):
        assert (
            "Saved PR fixture selections: UNCERTAIN "
            "(recorded operation lacks saved attempt evidence)"
        ) in output
        assert "WARNING: manual reconciliation required" in output
        assert "Workflow fixture journal: PRESENT" in output
        assert "Recorded fixture operation: MATCH" not in output
    for output in (detailed, all_details):
        assert "    P1" in output
        assert "Current roadmap fixture requirements: N/A (roadmap not configured)" in output
        assert "Current roadmap requirement: N/A (roadmap not configured)" in output
        assert (
            "Recorded fixture operation: UNCERTAIN "
            "(recorded operation lacks saved attempt evidence)"
        ) in output
        assert "Saved PR-cycle selection: N/A (no saved state)" in output
        assert "Attempt recorded fixture IDs: N/A (no saved state)" in output
        assert "    N/A (no roadmap or saved PR rows)" not in output
        assert "Saved phase: READY (recorded; not live)" in output
        assert f"Operation {operation['operation_id']}" in output


def test_review6_f1_newer_fixture_free_execution_keeps_history_without_match(
    tmp_path, monkeypatch,
):
    repo, conf, _roadmap = write_project(tmp_path)
    config = load_config(conf, cwd=repo)
    no_roadmap_config = replace(config, roadmap_path=None)
    guide = repo / "guide.md"
    state = tmp_path / "state"
    _, _, _store, operation, records = prepare_owned_journal(
        tmp_path, state=state, repo=repo,
    )
    payload = {
        "prs": {
            "P1": {
                "stage": "CODE",
                "execution": {
                    "id": "P1-00000002",
                    "pr_id": "P1",
                    "stage": "CODE",
                    "status": "RUNNING",
                },
            },
        },
    }
    (state / "state.json").write_text(json.dumps(payload), encoding="utf-8")
    _forbid_explain_effects(monkeypatch)
    saved, read_status = diagnostic_state._read_state(state)
    assert read_status == "PRESENT"
    view = fixture_diagnostics.collect_fixture_view(
        state_dir=state,
        specs=config.fixtures,
        roadmap_config=None,
        roadmap_status="N/A (roadmap not configured)",
        state=saved,
        state_status=read_status,
    )
    assert view.missing_association is False
    assert view.requires_reconciliation is False
    assert len(view.prs) == 1
    assert view.prs[0].pr_id == "P1"
    assert view.prs[0].operation_status == "N/A (no matching fixture operation record)"
    before = snapshot_tree(state)
    concise = diagnostics.explain(
        no_roadmap_config,
        repo=repo,
        state_dir=state,
        roadmap=None,
        guide=guide,
        categories=("fixtures",),
    )
    detailed = diagnostics.explain(
        no_roadmap_config,
        repo=repo,
        state_dir=state,
        roadmap=None,
        guide=guide,
        categories=("fixtures",),
        details=True,
    )
    all_details = diagnostics.explain(
        no_roadmap_config,
        repo=repo,
        state_dir=state,
        roadmap=None,
        guide=guide,
        all_categories=True,
        details=True,
    )
    assert snapshot_tree(state) == before
    for output in (concise, detailed, all_details):
        assert "Saved PR fixture selections: N/A (no saved fixture selections)" in output
        assert "WARNING: manual reconciliation required" not in output
        assert "Recorded fixture operation: MATCH" not in output
        assert "recorded operation lacks saved attempt evidence" not in output
        assert "Workflow fixture journal: PRESENT" in output
        assert (
            "Workflow operations: 1 recorded; instances: 1 recorded; "
            "anomalies: 0; truncation: none"
        ) in output
    for output in (detailed, all_details):
        assert "Saved phase: READY (recorded; not live)" in output
        assert f"Operation {operation['operation_id']}" in output
        assert "Saved PR-cycle selection: N/A (no saved fixture selection)" in output
        assert "Attempt recorded fixture IDs: N/A (no recorded fixture IDs)" in output
        assert (
            "Recorded fixture operation: N/A (no matching fixture operation record)"
        ) in output


def test_review7_f1_present_malformed_dictionary_attempt_is_uncertain(
    tmp_path, monkeypatch,
):
    repo, conf, _roadmap = write_project(tmp_path)
    config = load_config(conf, cwd=repo)
    state = tmp_path / "state"
    _, _, _store, operation, records = prepare_owned_journal(
        tmp_path, state=state, repo=repo,
    )
    payload = {
        "prs": {
            "P1": {
                "stage": "CODE",
                "execution": {"status": "RUNNING"},
            },
        },
    }
    (state / "state.json").write_text(json.dumps(payload), encoding="utf-8")
    saved, read_status = diagnostic_state._read_state(state)
    assert read_status == "PRESENT"
    _forbid_explain_effects(monkeypatch)

    before = snapshot_tree(state)
    view = fixture_diagnostics.collect_fixture_view(
        state_dir=state,
        specs=config.fixtures,
        roadmap_config=None,
        roadmap_status="N/A (roadmap not configured)",
        state=saved,
        state_status=read_status,
    )
    # Valid journal and state facts must be established before the defect
    # oracle below; a malformed journal or invalid state would not prove F1.
    assert view.saved_state_status == "PRESENT"
    assert view.journal_status == "PRESENT"
    assert len(view.operations) == 1
    assert len(view.instances) == 1
    assert view.issues == 0
    assert view.operations[0].phase == "READY"
    assert view.operations[0].operation_id == operation["operation_id"]
    assert len(view.prs) == 1
    assert view.prs[0].pr_id == "P1"
    assert view.prs[0].saved_selection_status == "N/A (no saved fixture selection)"
    # Defect oracle: this present malformed dictionary must not be treated as
    # absence or a usable attempt.
    assert view.prs[0].attempt_status == "INVALID (malformed saved attempt)"
    assert (
        view.prs[0].operation_status
        == "UNCERTAIN (invalid saved attempt evidence)"
    )
    assert view.malformed_saved_attempt is True
    assert view.missing_association is False
    assert view.requires_reconciliation is True
    assert diagnostics._saved_selection_summary(view) == (
        "UNCERTAIN (recorded operation has invalid saved attempt evidence)"
    )
    concise = run_explain(repo, state, "-c", "fixtures")
    detailed = run_explain(repo, state, "-c", "fixtures", "-d")
    all_details = run_explain(repo, state, "--all", "-d")
    assert snapshot_tree(state) == before
    for output in (concise, detailed, all_details):
        assert "Workflow fixture journal: PRESENT" in output
        assert (
            "Workflow operations: 1 recorded; instances: 1 recorded; "
            "anomalies: 0; truncation: none"
        ) in output
        assert "Live fixture observation: NOT_PERFORMED" in output
        assert (
            "Saved PR fixture selections: UNCERTAIN "
            "(recorded operation has invalid saved attempt evidence)"
        ) in output
        assert "recorded operation lacks saved attempt evidence" not in output
        assert "Recorded fixture operation: MATCH" not in output
        assert "WARNING: manual reconciliation required" in output
    for output in (detailed, all_details):
        assert "Saved phase: READY (recorded; not live)" in output
        assert "Attempt recorded fixture IDs: INVALID (malformed saved attempt)" in output
        assert (
            "Recorded fixture operation: UNCERTAIN (invalid saved attempt evidence)"
        ) in output
        assert "Attempt recorded fixture IDs: N/A" not in output
        assert "Recorded fixture operation: N/A" not in output
        assert f"Operation {operation['operation_id']}" in output
        assert f"instance={records[0]['instance_id']}" in output


@pytest.mark.parametrize("case", [
    "missing-pr",
    "missing-id",
    "missing-stage",
    "missing-status",
    "invalid-status-string",
    "invalid-status-number",
    "invalid-status-list",
    "invalid-status-dict",
    "nonstring-stage",
    "short-id",
    "suffix-id",
    "unsafe-id",
    "terminal-stage-done",
    "terminal-stage-stopped",
    "terminal-stage-blocked",
])
def test_review7_f1_malformed_attempt_shape_controls(tmp_path, monkeypatch, case):
    repo, conf, _roadmap = write_project(tmp_path)
    config = load_config(conf, cwd=repo)
    state = tmp_path / "state"
    _, _, _store, operation, records = prepare_owned_journal(
        tmp_path, state=state, repo=repo,
    )
    payload = valid_match_state(operation, records)
    payload["prs"]["P1"].pop("fixture_selection")
    execution = payload["prs"]["P1"]["execution"]
    sentinels: tuple[str, ...] = ()
    if case == "missing-pr":
        execution.pop("pr_id")
    elif case == "missing-id":
        execution.pop("id")
    elif case == "missing-stage":
        execution.pop("stage")
    elif case == "missing-status":
        execution.pop("status")
    elif case == "invalid-status-string":
        execution["status"] = "BOGUS-STATUS-SENTINEL"
        sentinels = ("BOGUS-STATUS-SENTINEL",)
    elif case == "invalid-status-number":
        execution["status"] = 987654321
        sentinels = ("987654321",)
    elif case == "invalid-status-list":
        execution["status"] = ["STATUS-SENTINEL-LIST"]
        sentinels = ("STATUS-SENTINEL-LIST",)
    elif case == "invalid-status-dict":
        execution["status"] = {"value": "STATUS-SENTINEL-DICT"}
        sentinels = ("STATUS-SENTINEL-DICT",)
    elif case == "nonstring-stage":
        execution["stage"] = ["STAGE-SENTINEL-LIST"]
        sentinels = ("STAGE-SENTINEL-LIST",)
    elif case == "short-id":
        execution["id"] = "P1-0000001"
    elif case == "suffix-id":
        execution["id"] = "P1-00000001-extra"
    elif case == "unsafe-id":
        execution["id"] = "P1-../ID-SENTINEL-00000001"
        sentinels = ("ID-SENTINEL",)
    elif case == "terminal-stage-done":
        execution["stage"] = "DONE"
    elif case == "terminal-stage-stopped":
        execution["stage"] = "STOPPED"
    elif case == "terminal-stage-blocked":
        execution["stage"] = "BLOCKED"
    else:
        raise AssertionError(case)
    (state / "state.json").write_text(json.dumps(payload), encoding="utf-8")
    saved, read_status = diagnostic_state._read_state(state)
    assert read_status == "PRESENT"
    _forbid_explain_effects(monkeypatch)
    before = snapshot_tree(state)
    view = fixture_diagnostics.collect_fixture_view(
        state_dir=state,
        specs=config.fixtures,
        roadmap_config=None,
        roadmap_status="N/A (roadmap not configured)",
        state=saved,
        state_status=read_status,
    )
    assert view.journal_status == "PRESENT", case
    assert view.issues == 0, case
    assert len(view.operations) == 1, case
    assert view.operations[0].phase == "READY", case
    assert len(view.prs) == 1, case
    assert view.prs[0].attempt_status == "INVALID (malformed saved attempt)", case
    assert view.prs[0].operation_status == (
        "UNCERTAIN (invalid saved attempt evidence)"
    ), case
    assert view.prs[0].attempt_fixture_ids == (), case
    assert view.prs[0].operation_phase is None, case
    assert view.prs[0].operation_error_code is None, case
    assert view.malformed_saved_attempt is True, case
    assert view.missing_association is False, case
    assert view.requires_reconciliation is True, case
    assert diagnostics._saved_selection_summary(view) == (
        "UNCERTAIN (recorded operation has invalid saved attempt evidence)"
    ), case
    concise = run_explain(repo, state, "-c", "fixtures")
    detailed = run_explain(repo, state, "-c", "fixtures", "-d")
    all_details = run_explain(repo, state, "--all", "-d")
    assert snapshot_tree(state) == before, case
    for output in (concise, detailed, all_details):
        assert "Workflow fixture journal: PRESENT" in output, case
        assert (
            "Workflow operations: 1 recorded; instances: 1 recorded; "
            "anomalies: 0; truncation: none"
        ) in output, case
        assert "Live fixture observation: NOT_PERFORMED" in output, case
        assert (
            "Saved PR fixture selections: UNCERTAIN "
            "(recorded operation has invalid saved attempt evidence)"
        ) in output, case
        assert "Recorded fixture operation: MATCH" not in output, case
        assert "WARNING: manual reconciliation required" in output, case
        assert "recorded operation lacks saved attempt evidence" not in output, case
        for sentinel in sentinels:
            assert sentinel not in output, case
    for output in (detailed, all_details):
        assert "Saved phase: READY (recorded; not live)" in output, case
        assert "Attempt recorded fixture IDs: INVALID (malformed saved attempt)" in output, case
        assert (
            "Recorded fixture operation: UNCERTAIN (invalid saved attempt evidence)"
        ) in output, case
        assert "Attempt recorded fixture IDs: [rustfs]" not in output, case
        assert "Attempt recorded fixture IDs: N/A" not in output, case
        assert f"Operation {operation['operation_id']}" in output, case


def test_review7_f1_invalid_attempt_without_validated_operation(tmp_path, monkeypatch):
    repo, _, _ = write_project(tmp_path)
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    payload = {
        "prs": {
            "P1": {
                "stage": "CODE",
                "execution": {"status": "RUNNING"},
            },
        },
    }
    (state / "state.json").write_text(json.dumps(payload), encoding="utf-8")
    saved, read_status = diagnostic_state._read_state(state)
    assert read_status == "PRESENT"
    _forbid_explain_effects(monkeypatch)
    before = snapshot_tree(state)
    view = fixture_diagnostics.collect_fixture_view(
        state_dir=state,
        specs={},
        roadmap_config=None,
        roadmap_status="N/A (roadmap not configured)",
        state=saved,
        state_status=read_status,
    )
    assert len(view.operations) == 0
    assert view.issues == 0
    assert view.malformed_saved_attempt is False
    assert view.missing_association is False
    assert view.prs[0].attempt_status == "INVALID (malformed saved attempt)"
    assert view.prs[0].operation_status == "UNCERTAIN (invalid saved attempt evidence)"
    assert view.prs[0].attempt_fixture_ids == ()
    assert view.prs[0].operation_phase is None
    assert view.requires_reconciliation is True
    # No independently validated operation exists, so the summary must not
    # claim that a recorded operation has broken attempt evidence.
    assert diagnostics._saved_selection_summary(view) == "N/A (no saved fixture selections)"
    concise = run_explain(repo, state, "-c", "fixtures")
    detailed = run_explain(repo, state, "-c", "fixtures", "-d")
    all_details = run_explain(repo, state, "--all", "-d")
    assert snapshot_tree(state) == before
    for output in (concise, detailed, all_details):
        assert "Saved PR fixture selections: N/A (no saved fixture selections)" in output
        assert "Saved PR fixture selections: UNCERTAIN" not in output
        assert "recorded operation has invalid saved attempt evidence" not in output
        assert "WARNING: manual reconciliation required" in output
        assert "Recorded fixture operation: MATCH" not in output
    for output in (detailed, all_details):
        assert "Attempt recorded fixture IDs: INVALID (malformed saved attempt)" in output
        assert (
            "Recorded fixture operation: UNCERTAIN (invalid saved attempt evidence)"
        ) in output
        assert "No workflow fixture operation records." in output


def test_review7_f1_malformed_journal_does_not_fabricate_operation_uncertainty(
    tmp_path, monkeypatch,
):
    repo, conf, _roadmap = write_project(tmp_path)
    config = load_config(conf, cwd=repo)
    state = tmp_path / "state"
    _, _, store, operation, _records = prepare_owned_journal(
        tmp_path, state=state, repo=repo,
    )
    payload = {
        "prs": {
            "P1": {
                "stage": "CODE",
                "execution": {"status": "RUNNING"},
            },
        },
    }
    (state / "state.json").write_text(json.dumps(payload), encoding="utf-8")
    bad_operation = copy.deepcopy(operation)
    bad_operation["stage"] = "PLAN"
    _atomic_bytes(
        store.operation_path(operation["operation_id"]),
        _fixture_record_bytes(bad_operation),
    )
    saved, read_status = diagnostic_state._read_state(state)
    assert read_status == "PRESENT"
    _forbid_explain_effects(monkeypatch)
    before = snapshot_tree(state)
    view = fixture_diagnostics.collect_fixture_view(
        state_dir=state,
        specs=config.fixtures,
        roadmap_config=None,
        roadmap_status="N/A (roadmap not configured)",
        state=saved,
        state_status=read_status,
    )
    assert view.journal_status.startswith("INVALID")
    assert view.issues == 1
    assert len(view.operations) == 1
    assert view.operations[0].uncertain is True
    assert view.malformed_saved_attempt is False
    assert view.missing_association is False
    assert view.requires_reconciliation is True
    assert diagnostics._saved_selection_summary(view) == "N/A (no saved fixture selections)"
    detailed = run_explain(repo, state, "-c", "fixtures", "-d")
    all_details = run_explain(repo, state, "--all", "-d")
    assert snapshot_tree(state) == before
    for output in (detailed, all_details):
        assert "Workflow fixture journal: INVALID" in output
        assert "WARNING: manual reconciliation required" in output
        assert "Saved PR fixture selections: UNCERTAIN" not in output
        assert "recorded operation has invalid saved attempt evidence" not in output


def test_review7_f1_valid_later_attempt_stages_and_terminal_controls(
    tmp_path, monkeypatch,
):
    repo, conf, _roadmap = write_project(tmp_path)
    config = load_config(conf, cwd=repo)
    state = tmp_path / "state"
    _, _, _store, operation, records = prepare_owned_journal(
        tmp_path, state=state, repo=repo,
    )
    base = valid_match_state(operation, records)
    state_file = state / "state.json"
    state_file.write_text(json.dumps(base), encoding="utf-8")
    _forbid_explain_effects(monkeypatch)
    before = snapshot_tree(state)
    positive = run_explain(repo, state, "-c", "fixtures", "-d")
    assert "Attempt recorded fixture IDs: [rustfs]" in positive
    assert "Recorded fixture operation: MATCH (recorded fixture operation)" in positive
    assert "WARNING: manual reconciliation required" not in positive
    assert snapshot_tree(state) == before

    valid_stages = (
        "PLAN", "BLOCKER", "CODE", "VERIFY", "PUBLISH", "WAIT_CI",
        "REVIEW", "REPLAN", "CODE_FIXUP", "FIXUP", "WAIT_MERGE",
    )
    for stage in valid_stages:
        payload = {
            "prs": {
                "P1": {
                    "stage": "CODE",
                    "execution": {
                        "id": "P1-00000002",
                        "pr_id": "P1",
                        "stage": stage,
                        "status": "RUNNING",
                    },
                },
            },
        }
        state_file.write_text(json.dumps(payload), encoding="utf-8")
        saved, read_status = diagnostic_state._read_state(state)
        iteration_before = snapshot_tree(state)
        view = fixture_diagnostics.collect_fixture_view(
            state_dir=state,
            specs=config.fixtures,
            roadmap_config=None,
            roadmap_status="N/A (roadmap not configured)",
            state=saved,
            state_status=read_status,
        )
        assert view.journal_status == "PRESENT", stage
        assert view.issues == 0, stage
        assert view.malformed_saved_attempt is False, stage
        assert view.missing_association is False, stage
        assert view.requires_reconciliation is False, stage
        assert view.prs[0].attempt_status == "N/A (no recorded fixture IDs)", stage
        assert view.prs[0].operation_status == (
            "N/A (no matching fixture operation record)"
        ), stage
        assert diagnostics._saved_selection_summary(view) == (
            "N/A (no saved fixture selections)"
        ), stage
        detailed = run_explain(repo, state, "-c", "fixtures", "-d")
        concise = run_explain(repo, state, "-c", "fixtures")
        all_details = run_explain(repo, state, "--all", "-d")
        assert snapshot_tree(state) == iteration_before, stage
        for output in (concise, detailed, all_details):
            assert "Saved PR fixture selections: N/A (no saved fixture selections)" in output, stage
            assert "WARNING: manual reconciliation required" not in output, stage
            assert "Recorded fixture operation: MATCH" not in output, stage
            assert "Attempt recorded fixture IDs: INVALID" not in output, stage
            assert "recorded operation lacks saved attempt evidence" not in output, stage
        assert "Saved phase: READY (recorded; not live)" in detailed, stage
        assert (
            "Recorded fixture operation: N/A (no matching fixture operation record)"
        ) in detailed, stage
        assert "Attempt recorded fixture IDs: N/A (no recorded fixture IDs)" in detailed, stage

    for stage in ("DONE", "STOPPED", "BLOCKED"):
        payload = {
            "prs": {
                "P1": {
                    "stage": "CODE",
                    "execution": {
                        "id": "P1-00000002",
                        "pr_id": "P1",
                        "stage": stage,
                        "status": "RUNNING",
                    },
                },
            },
        }
        state_file.write_text(json.dumps(payload), encoding="utf-8")
        saved, read_status = diagnostic_state._read_state(state)
        iteration_before = snapshot_tree(state)
        view = fixture_diagnostics.collect_fixture_view(
            state_dir=state,
            specs=config.fixtures,
            roadmap_config=None,
            roadmap_status="N/A (roadmap not configured)",
            state=saved,
            state_status=read_status,
        )
        assert view.malformed_saved_attempt is True, stage
        assert view.requires_reconciliation is True, stage
        assert view.prs[0].attempt_status == "INVALID (malformed saved attempt)", stage
        assert view.prs[0].operation_status == (
            "UNCERTAIN (invalid saved attempt evidence)"
        ), stage
        detailed = run_explain(repo, state, "-c", "fixtures", "-d")
        assert snapshot_tree(state) == iteration_before, stage
        assert "WARNING: manual reconciliation required" in detailed, stage
        assert "Attempt recorded fixture IDs: INVALID (malformed saved attempt)" in detailed, stage
        assert "Recorded fixture operation: MATCH" not in detailed, stage


def test_review7_f1_valid_selection_with_malformed_attempt_stays_present(
    tmp_path, monkeypatch,
):
    repo, conf, _roadmap = write_project(tmp_path)
    config = load_config(conf, cwd=repo)
    state = tmp_path / "state"
    _, _, _store, operation, records = prepare_owned_journal(
        tmp_path, state=state, repo=repo,
    )
    payload = valid_match_state(operation, records)
    payload["prs"]["P1"]["execution"] = {
        "status": "RUNNING",
        "fixture_ids": ["rustfs"],
    }
    (state / "state.json").write_text(json.dumps(payload), encoding="utf-8")
    saved, read_status = diagnostic_state._read_state(state)
    _forbid_explain_effects(monkeypatch)
    before = snapshot_tree(state)
    view = fixture_diagnostics.collect_fixture_view(
        state_dir=state,
        specs=config.fixtures,
        roadmap_config=None,
        roadmap_status="N/A (roadmap not configured)",
        state=saved,
        state_status=read_status,
    )
    assert view.prs[0].saved_selection_status == "VALID"
    assert view.prs[0].attempt_status == "INVALID (malformed saved attempt)"
    assert view.prs[0].operation_status == "UNCERTAIN (invalid saved attempt evidence)"
    assert view.prs[0].operation_phase is None
    assert view.malformed_saved_attempt is True
    assert view.missing_association is False
    assert view.requires_reconciliation is True
    assert diagnostics._saved_selection_summary(view) == "PRESENT (1 PR row(s))"
    concise = run_explain(repo, state, "-c", "fixtures")
    detailed = run_explain(repo, state, "-c", "fixtures", "-d")
    all_details = run_explain(repo, state, "--all", "-d")
    assert snapshot_tree(state) == before
    for output in (concise, detailed, all_details):
        assert "Saved PR fixture selections: PRESENT (1 PR row(s))" in output
        assert "Saved PR fixture selections: UNCERTAIN" not in output
        assert "WARNING: manual reconciliation required" in output
        assert "Recorded fixture operation: MATCH" not in output
    for output in (detailed, all_details):
        assert "Saved PR-cycle selection: additions=[none] effective=[rustfs]" in output
        assert "Attempt recorded fixture IDs: INVALID (malformed saved attempt)" in output
        assert "Attempt recorded fixture IDs: [rustfs]" not in output
        assert (
            "Recorded fixture operation: UNCERTAIN (invalid saved attempt evidence)"
        ) in output
        assert "Saved phase: READY (recorded; not live)" in output


def test_review7_f1_malformed_attempt_aggregation_before_row_limit(
    tmp_path, monkeypatch,
):
    repo, conf, _roadmap = write_project(tmp_path)
    config = load_config(conf, cwd=repo)
    state = tmp_path / "state"
    _, _, _store, operation, records = prepare_owned_journal(
        tmp_path, state=state, repo=repo,
    )
    no_roadmap_config = replace(config, roadmap_path=None)
    guide = repo / "guide.md"
    state_file = state / "state.json"
    _forbid_explain_effects(monkeypatch)

    def explain(*, details=False, all_categories=False):
        return diagnostics.explain(
            no_roadmap_config,
            repo=repo,
            state_dir=state,
            roadmap=None,
            guide=guide,
            categories=None if all_categories else ("fixtures",),
            all_categories=all_categories,
            details=details,
        )

    def run_case(filler_count: int, *, truncated: bool) -> None:
        entries = {f"P{index:04d}": {} for index in range(filler_count)}
        entries["P1"] = {"execution": {"status": "RUNNING"}}
        assert len(entries) == filler_count + 1
        state_file.write_text(json.dumps({"prs": entries}), encoding="utf-8")
        saved, read_status = diagnostic_state._read_state(state)
        assert read_status == "PRESENT"
        before = snapshot_tree(state)
        view = fixture_diagnostics.collect_fixture_view(
            state_dir=state,
            specs=config.fixtures,
            roadmap_config=None,
            roadmap_status="N/A (roadmap not configured)",
            state=saved,
            state_status=read_status,
        )
        assert len(view.prs) == 1000
        assert view.pr_rows_truncated is truncated
        assert view.malformed_saved_attempt is True
        assert view.missing_association is False
        assert view.requires_reconciliation is True
        expected_summary = (
            "TRUNCATED (first 1000 PR rows; omitted PR evidence not summarized)"
            if truncated
            else "UNCERTAIN (recorded operation has invalid saved attempt evidence)"
        )
        assert diagnostics._saved_selection_summary(view) == expected_summary
        concise = explain()
        detailed = explain(details=True)
        all_details = explain(all_categories=True, details=True)
        assert snapshot_tree(state) == before
        for output in (concise, detailed, all_details):
            assert f"Saved PR fixture selections: {expected_summary}" in output
            assert "WARNING: manual reconciliation required" in output
            assert "Workflow fixture journal: PRESENT" in output
            assert (
                "Workflow operations: 1 recorded; instances: 1 recorded; "
                "anomalies: 0; truncation: none"
            ) in output
        if truncated:
            assert "\n    P1\n" not in detailed
            assert "    TRUNCATED (first 1000 PR rows)" in detailed
        else:
            assert "\n    P1\n" in detailed
            assert "    TRUNCATED (first 1000 PR rows)" not in detailed
            assert "Attempt recorded fixture IDs: INVALID (malformed saved attempt)" in detailed
            assert (
                "Recorded fixture operation: UNCERTAIN (invalid saved attempt evidence)"
            ) in detailed
            assert f"Operation {operation['operation_id']}" in detailed
            assert f"instance={records[0]['instance_id']}" in detailed

    # Exactly 1,000 rows: the affected P1 row is visible and classified.
    run_case(999, truncated=False)
    # 1,001 rows: P1 is omitted, but aggregate malformed evidence still warns
    # while the truncated summary retains precedence.
    run_case(1000, truncated=True)


def test_review7_f1_invalid_state_and_selection_precedence(tmp_path, monkeypatch):
    repo, conf, _roadmap = write_project(tmp_path)
    config = load_config(conf, cwd=repo)
    state = tmp_path / "state"
    _, _, _store, operation, records = prepare_owned_journal(
        tmp_path, state=state, repo=repo,
    )
    state_file = state / "state.json"
    _forbid_explain_effects(monkeypatch)

    # Malformed saved selection retains INVALID precedence over malformed
    # attempt uncertainty.
    payload = valid_match_state(operation, records)
    payload["prs"]["P1"]["fixture_selection"] = {
        "version": 2,
        "cli_additions": [],
        "effective": ["rustfs"],
    }
    payload["prs"]["P1"]["execution"] = {"status": "RUNNING"}
    state_file.write_text(json.dumps(payload), encoding="utf-8")
    saved, read_status = diagnostic_state._read_state(state)
    assert read_status == "PRESENT"
    before = snapshot_tree(state)
    view = fixture_diagnostics.collect_fixture_view(
        state_dir=state,
        specs=config.fixtures,
        roadmap_config=None,
        roadmap_status="N/A (roadmap not configured)",
        state=saved,
        state_status=read_status,
    )
    assert view.malformed_saved_attempt is True
    assert view.prs[0].saved_selection_status == "INVALID (malformed saved fixture selection)"
    assert view.prs[0].attempt_status == "INVALID (malformed saved attempt)"
    assert view.requires_reconciliation is True
    assert diagnostics._saved_selection_summary(view) == (
        "INVALID (malformed or unavailable saved selection)"
    )
    concise = run_explain(repo, state, "-c", "fixtures")
    detailed = run_explain(repo, state, "-c", "fixtures", "-d")
    assert snapshot_tree(state) == before
    for output in (concise, detailed):
        assert (
            "Saved PR fixture selections: INVALID "
            "(malformed or unavailable saved selection)"
        ) in output
        assert "Saved PR fixture selections: UNCERTAIN" not in output
        assert "WARNING: manual reconciliation required" in output
        assert "Recorded fixture operation: MATCH" not in output
    assert "Attempt recorded fixture IDs: INVALID (malformed saved attempt)" in detailed
    assert (
        "Recorded fixture operation: UNCERTAIN (invalid saved attempt evidence)"
    ) in detailed

    # Invalid whole state keeps INVALID precedence and does not fabricate an
    # aggregate malformed-attempt flag from unreadable state.
    state_file.write_text('{"prs": {"P1": ', encoding="utf-8")
    saved, read_status = diagnostic_state._read_state(state)
    assert saved is None
    assert read_status.startswith("INVALID")
    view = fixture_diagnostics.collect_fixture_view(
        state_dir=state,
        specs=config.fixtures,
        roadmap_config=None,
        roadmap_status="N/A (roadmap not configured)",
        state=saved,
        state_status=read_status,
    )
    assert view.malformed_saved_attempt is False
    assert view.missing_association is False
    assert view.requires_reconciliation is True
    assert diagnostics._saved_selection_summary(view) == "INVALID (saved workflow state)"
    assert view.journal_status == "PRESENT"
    assert view.issues == 0
    detailed = run_explain(repo, state, "-c", "fixtures", "-d")
    assert "Saved PR fixture selections: INVALID (saved workflow state)" in detailed
    assert "WARNING: manual reconciliation required" in detailed


def test_review7_f1_malformed_summary_precedes_missing_association_label(
    tmp_path, monkeypatch,
):
    repo, conf, _roadmap = write_project(tmp_path)
    config = load_config(conf, cwd=repo)
    source_repo = make_repo(tmp_path)
    state = tmp_path / "state"
    prepare_owned_journal(
        tmp_path, state=state, repo=source_repo,
        operation_id="P1-00000001", pr_id="P1",
    )
    prepare_owned_journal(
        tmp_path, state=state, repo=source_repo,
        operation_id="P2-00000001", pr_id="P2",
    )
    payload = {
        "prs": {
            "P1": {"stage": "CODE", "execution": {"status": "RUNNING"}},
            "P2": {"stage": "CODE"},
        },
    }
    (state / "state.json").write_text(json.dumps(payload), encoding="utf-8")
    saved, read_status = diagnostic_state._read_state(state)
    assert read_status == "PRESENT"
    _forbid_explain_effects(monkeypatch)
    before = snapshot_tree(state)
    view = fixture_diagnostics.collect_fixture_view(
        state_dir=state,
        specs=config.fixtures,
        roadmap_config=None,
        roadmap_status="N/A (roadmap not configured)",
        state=saved,
        state_status=read_status,
    )
    assert view.journal_status == "PRESENT"
    assert view.issues == 0
    assert len(view.operations) == 2
    assert view.malformed_saved_attempt is True
    assert view.missing_association is True
    assert view.requires_reconciliation is True
    assert diagnostics._saved_selection_summary(view) == (
        "UNCERTAIN (recorded operation has invalid saved attempt evidence)"
    )
    by_pid = {pr.pr_id: pr for pr in view.prs}
    assert by_pid["P1"].attempt_status == "INVALID (malformed saved attempt)"
    assert by_pid["P1"].operation_status == "UNCERTAIN (invalid saved attempt evidence)"
    assert by_pid["P2"].attempt_status == "N/A (no saved attempt)"
    assert by_pid["P2"].operation_status == (
        "UNCERTAIN (recorded operation lacks saved attempt evidence)"
    )
    concise = run_explain(repo, state, "-c", "fixtures")
    detailed = run_explain(repo, state, "-c", "fixtures", "-d")
    all_details = run_explain(repo, state, "--all", "-d")
    assert snapshot_tree(state) == before
    for output in (concise, detailed, all_details):
        assert (
            "Saved PR fixture selections: UNCERTAIN "
            "(recorded operation has invalid saved attempt evidence)"
        ) in output
        assert (
            "Saved PR fixture selections: UNCERTAIN "
            "(recorded operation lacks saved attempt evidence)"
        ) not in output
        assert "WARNING: manual reconciliation required" in output
        assert "Recorded fixture operation: MATCH" not in output
    assert "recorded operation lacks saved attempt evidence" in detailed
    assert "Attempt recorded fixture IDs: INVALID (malformed saved attempt)" in detailed
    assert "Saved phase: READY (recorded; not live)" in detailed


# ---------------------------------------------------------------------------
# Review-8 corrective evidence: ACTIVE recorded launch association controls
# ---------------------------------------------------------------------------


def _write_active_operation_records(
    store: FixtureStore,
    operation: dict,
    records: list[dict],
) -> tuple[dict, dict]:
    active_operation = {
        **operation,
        "phase": FixturePhase.ACTIVE.value,
        "workload": {
            "launched": True,
            "process": {
                "pid": 4321,
                "boot_id": "00000000-0000-0000-0000-000000000000",
                "start_ticks": "1",
            },
        },
        "error": None,
    }
    active_instance = {
        **records[0],
        "phase": FixturePhase.READY.value,
        "cleanup": None,
        "error": None,
    }
    _atomic_bytes(
        store.operation_path(operation["operation_id"]),
        _fixture_record_bytes(active_operation),
    )
    _atomic_bytes(
        store.instance_path(records[0]["instance_id"]),
        _fixture_record_bytes(active_instance),
    )
    return active_operation, active_instance


def test_review8_f1_active_operation_later_fixture_free_attempt_is_warning_free(
    tmp_path, monkeypatch,
):
    repo, conf, _roadmap = write_project(tmp_path)
    config = load_config(conf, cwd=repo)
    state = tmp_path / "state"
    _, _, store, operation, records = prepare_owned_journal(
        tmp_path, state=state, repo=repo,
    )
    _write_active_operation_records(store, operation, records)
    payload = {
        "prs": {
            "P1": {
                "stage": "CODE",
                "execution": {
                    "id": "P1-00000002",
                    "pr_id": "P1",
                    "stage": "CODE",
                    "status": "RUNNING",
                },
            },
        },
    }
    (state / "state.json").write_text(json.dumps(payload), encoding="utf-8")
    _forbid_explain_effects(monkeypatch)
    saved, read_status = diagnostic_state._read_state(state)
    assert read_status == "PRESENT"
    before = snapshot_tree(state)
    view = fixture_diagnostics.collect_fixture_view(
        state_dir=state,
        specs=config.fixtures,
        roadmap_config=None,
        roadmap_status="N/A (roadmap not configured)",
        state=saved,
        state_status=read_status,
    )
    # Establish valid journal, state and recorded ACTIVE evidence before the
    # association oracle; only a usable later fixture-free attempt may receive
    # the unmatched historical exception.
    assert view.saved_state_status == "PRESENT"
    assert view.journal_status == "PRESENT"
    assert len(view.operations) == 1
    assert len(view.instances) == 1
    assert view.issues == 0
    assert view.operations[0].operation_id == operation["operation_id"]
    assert view.operations[0].phase == FixturePhase.ACTIVE.value
    assert view.operations[0].workload_launched is True
    assert len(view.prs) == 1
    assert view.prs[0].pr_id == "P1"
    assert view.prs[0].attempt_status == "N/A (no recorded fixture IDs)"
    assert view.prs[0].attempt_fixture_ids == ()
    assert view.prs[0].operation_status == (
        "N/A (no matching fixture operation record)"
    )
    assert view.missing_association is False
    assert view.malformed_saved_attempt is False
    assert view.requires_reconciliation is False
    assert diagnostics._saved_selection_summary(view) == (
        "N/A (no saved fixture selections)"
    )
    concise = run_explain(repo, state, "-c", "fixtures")
    detailed = run_explain(repo, state, "-c", "fixtures", "-d")
    all_details = run_explain(repo, state, "--all", "-d")
    assert snapshot_tree(state) == before
    for output in (concise, detailed, all_details):
        assert "Workflow fixture journal: PRESENT" in output
        assert (
            "Workflow operations: 1 recorded; instances: 1 recorded; "
            "anomalies: 0; truncation: none"
        ) in output
        assert "Live fixture observation: NOT_PERFORMED" in output
        assert "Saved PR fixture selections: N/A (no saved fixture selections)" in output
        assert "WARNING: manual reconciliation required" not in output
        assert "Recorded fixture operation: MATCH" not in output
        assert "Recorded fixture operation: UNCERTAIN" not in output
        assert "recorded operation lacks saved attempt evidence" not in output
        assert "invalid saved attempt evidence" not in output
    for output in (detailed, all_details):
        assert "Saved phase: ACTIVE (recorded; not live)" in output
        assert "Workload launched: true" in output
        assert f"Operation {operation['operation_id']}" in output
        assert f"instance={records[0]['instance_id']}" in output
        assert (
            "Attempt recorded fixture IDs: N/A (no recorded fixture IDs)"
            in output
        )
        assert "Attempt recorded fixture IDs: [rustfs]" not in output
        assert (
            "Recorded fixture operation: N/A (no matching fixture operation record)"
            in output
        )


@pytest.mark.parametrize("case", [
    "matching",
    "absent-execution",
    "null-execution",
    "malformed-present",
])
def test_review8_f1_active_operation_association_controls(
    tmp_path, monkeypatch, case,
):
    repo, conf, _roadmap = write_project(tmp_path)
    config = load_config(conf, cwd=repo)
    state = tmp_path / "state"
    _, _, store, operation, records = prepare_owned_journal(
        tmp_path, state=state, repo=repo,
    )
    active_operation, active_instance = _write_active_operation_records(
        store, operation, records,
    )
    if case == "matching":
        payload = valid_match_state(active_operation, [active_instance])
    elif case == "absent-execution":
        payload = {"prs": {"P1": {"stage": "CODE"}}}
    elif case == "null-execution":
        payload = {"prs": {"P1": {"stage": "CODE", "execution": None}}}
    else:
        assert case == "malformed-present"
        payload = {
            "prs": {
                "P1": {
                    "stage": "CODE",
                    "execution": {"status": "RUNNING"},
                },
            },
        }
    (state / "state.json").write_text(json.dumps(payload), encoding="utf-8")
    _forbid_explain_effects(monkeypatch)
    saved, read_status = diagnostic_state._read_state(state)
    assert read_status == "PRESENT"
    before = snapshot_tree(state)
    view = fixture_diagnostics.collect_fixture_view(
        state_dir=state,
        specs=config.fixtures,
        roadmap_config=None,
        roadmap_status="N/A (roadmap not configured)",
        state=saved,
        state_status=read_status,
    )
    assert view.saved_state_status == "PRESENT", case
    assert view.journal_status == "PRESENT", case
    assert len(view.operations) == 1, case
    assert len(view.instances) == 1, case
    assert view.issues == 0, case
    assert view.operations[0].phase == FixturePhase.ACTIVE.value, case
    assert view.operations[0].workload_launched is True, case
    assert view.operations[0].operation_id == operation["operation_id"], case
    assert len(view.prs) == 1, case
    assert view.prs[0].pr_id == "P1", case
    if case == "matching":
        assert view.prs[0].attempt_status == "VALID", case
        assert view.prs[0].attempt_fixture_ids == ("rustfs",), case
        assert view.prs[0].operation_status == (
            "MATCH (recorded fixture operation)"
        ), case
        assert view.missing_association is False, case
        assert view.malformed_saved_attempt is False, case
        assert view.requires_reconciliation is False, case
        assert diagnostics._saved_selection_summary(view) == (
            "PRESENT (1 PR row(s))"
        ), case
    elif case in ("absent-execution", "null-execution"):
        assert view.prs[0].attempt_status == "N/A (no saved attempt)", case
        assert view.prs[0].attempt_fixture_ids == (), case
        assert view.prs[0].operation_status == (
            "UNCERTAIN (recorded operation lacks saved attempt evidence)"
        ), case
        assert view.missing_association is True, case
        assert view.malformed_saved_attempt is False, case
        assert view.requires_reconciliation is True, case
        assert diagnostics._saved_selection_summary(view) == (
            "UNCERTAIN (recorded operation lacks saved attempt evidence)"
        ), case
    else:
        assert view.prs[0].attempt_status == (
            "INVALID (malformed saved attempt)"
        ), case
        assert view.prs[0].attempt_fixture_ids == (), case
        assert view.prs[0].operation_status == (
            "UNCERTAIN (invalid saved attempt evidence)"
        ), case
        assert view.missing_association is False, case
        assert view.malformed_saved_attempt is True, case
        assert view.requires_reconciliation is True, case
        assert diagnostics._saved_selection_summary(view) == (
            "UNCERTAIN (recorded operation has invalid saved attempt evidence)"
        ), case
    concise = run_explain(repo, state, "-c", "fixtures")
    detailed = run_explain(repo, state, "-c", "fixtures", "-d")
    all_details = run_explain(repo, state, "--all", "-d")
    assert snapshot_tree(state) == before, case
    for output in (concise, detailed, all_details):
        assert "Workflow fixture journal: PRESENT" in output, case
        assert (
            "Workflow operations: 1 recorded; instances: 1 recorded; "
            "anomalies: 0; truncation: none"
        ) in output, case
        assert "Live fixture observation: NOT_PERFORMED" in output, case
        if case == "matching":
            assert "Saved PR fixture selections: PRESENT (1 PR row(s))" in output, case
            assert "WARNING: manual reconciliation required" not in output, case
            assert "Recorded fixture operation: UNCERTAIN" not in output, case
        else:
            assert "WARNING: manual reconciliation required" in output, case
            assert "Recorded fixture operation: MATCH" not in output, case
            expected_summary = (
                "UNCERTAIN (recorded operation has invalid saved attempt evidence)"
                if case == "malformed-present"
                else "UNCERTAIN (recorded operation lacks saved attempt evidence)"
            )
            assert f"Saved PR fixture selections: {expected_summary}" in output, case
            if case == "malformed-present":
                assert "recorded operation lacks saved attempt evidence" not in output, case
            else:
                assert "invalid saved attempt evidence" not in output, case
    for output in (detailed, all_details):
        assert "Saved phase: ACTIVE (recorded; not live)" in output, case
        assert "Workload launched: true" in output, case
        assert f"Operation {operation['operation_id']}" in output, case
        if case == "matching":
            assert "Attempt recorded fixture IDs: [rustfs]" in output, case
            assert (
                "Recorded fixture operation: MATCH (recorded fixture operation)"
                in output
            ), case
        elif case in ("absent-execution", "null-execution"):
            assert "Attempt recorded fixture IDs: N/A (no saved attempt)" in output, case
            assert (
                "Recorded fixture operation: UNCERTAIN "
                "(recorded operation lacks saved attempt evidence)"
                in output
            ), case
        else:
            assert "Attempt recorded fixture IDs: INVALID (malformed saved attempt)" in output, case
            assert (
                "Recorded fixture operation: UNCERTAIN (invalid saved attempt evidence)"
                in output
            ), case
