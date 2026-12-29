"""Additive workflow fixture selection, persistence and amendment contracts."""
from __future__ import annotations

import contextlib
import copy
import hashlib
import io
import json
import shlex
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from codegrinder import cli, engine, fixture_selection, roadmap_amendment as amend
from codegrinder.fixture_selection import FixtureSelectionError, normalize_cli_selection
from codegrinder.fixture_spec import parse_fixture_specs
from codegrinder.fixture_lifecycle import SCHEMA_V2
from codegrinder.interfaces import PreflightResult, WorkflowContext
from codegrinder.operator_resume import admit_resume
from codegrinder.prompt_artifacts import validate_prompt_input
from codegrinder.roadmap import parse_roadmap, roadmap_definition_sha256
from codegrinder.recovery_runner import RecoveryCoordinator

from fixture_podman_support import GitRepo, make_repo
from test_fixture_coding import (
    FakeExternalProvider, HealthServer, RecordingCoder, _runtime,
)
from test_fixture_verify import _patch_scope

ROOT = Path(__file__).resolve().parents[1]
SAMPLE = ROOT / "examples" / "roadmap.v2.md"
PID = "P1"


def _external_spec(fixture_id: str, index: int):
    prefix = f"FIX{index}_"
    definition = {
        "provider": "external",
        "startup_timeout_seconds": 60,
        "settings": {
            "environment": [prefix + "ENDPOINT", prefix + "REGION",
                            prefix + "ACCESS_KEY", prefix + "SECRET_KEY"],
            "isolation": {"mode": "s3-bucket", "namespace_export": prefix + "BUCKET"},
        },
        "readiness": {
            "type": "s3", "health_path": "/health",
            "endpoint": "${env." + prefix + "ENDPOINT}",
            "region": "${env." + prefix + "REGION}",
            "access_key": "${env." + prefix + "ACCESS_KEY}",
            "secret_key": "${env." + prefix + "SECRET_KEY}",
        },
        "exports": {
            prefix + "ENDPOINT": "${env." + prefix + "ENDPOINT}",
            prefix + "REGION": "${env." + prefix + "REGION}",
            prefix + "BUCKET": "${namespace}",
            prefix + "ACCESS_KEY": "${env." + prefix + "ACCESS_KEY}",
            prefix + "SECRET_KEY": "${env." + prefix + "SECRET_KEY}",
        },
    }
    return parse_fixture_specs({fixture_id: definition})[fixture_id]


def _specs(ids):
    ids = list(ids)
    return {fid: _external_spec(fid, index) for index, fid in enumerate(ids)}


def _selection_ambient(ids, endpoint="http://127.0.0.1:1"):
    ambient = {"UNRELATED_SENTINEL": "unrelated-sentinel"}
    for index, _fid in enumerate(ids):
        prefix = f"FIX{index}_"
        ambient.update({
            prefix + "ENDPOINT": endpoint,
            prefix + "REGION": "us-east-1",
            prefix + "ACCESS_KEY": "ambient-access-sentinel",
            prefix + "SECRET_KEY": "ambient-secret-sentinel",
        })
    return ambient


ROADMAP = """# Selection roadmap

version: 2
roadmap-revision: v1
base-branch: main
command-timeout-seconds: 60
merge-mode: manual
required-checks:
- tests

{prs}"""

PR_BLOCK = """## {pid}: Selection PR

### Goal
Prove additive fixture selection for {pid}.

### Dependencies
- none

### Acceptance
- Selection is ordered, durable and additive.

### Allowed Paths
- src/**

{fixtures}### Checks
- true
"""


def _roadmap_text(pids=("P1",), fixtures=None, per_pr_fixtures=None):
    blocks = []
    for pid in pids:
        values = (per_pr_fixtures or {}).get(pid, fixtures or [])
        block = "### Fixtures\n" + "".join(f"- {item}\n" for item in values) + "\n" if values else ""
        blocks.append(PR_BLOCK.format(pid=pid, fixtures=block))
    return ROADMAP.format(prs="\n".join(blocks))


def _write_roadmap(path: Path, pids=("P1",), fixtures=None, per_pr_fixtures=None):
    path.write_text(_roadmap_text(pids, fixtures, per_pr_fixtures))
    return path


def _orchestrator(tmp_path: Path, roadmap: Path, *,
                  selection=(), specs=None, runtime=None, pids=("P1",)):
    guide = tmp_path / "guide.md"
    guide.write_text("# Guide\n")
    repo = tmp_path / "trusted"
    if not repo.exists():
        make_repo(tmp_path)
    if runtime is None:
        provider = FakeExternalProvider()
        ambient = _selection_ambient(list((specs or {}).keys()))
        runtime = _runtime(tmp_path, GitRepo(repo), provider, ambient)
    context = WorkflowContext(
        repo, roadmap, tmp_path / "state", guide=guide,
        fixture_specs=specs or {}, fixture_selection=tuple(selection),
    )
    return engine.DefaultOrchestrator(context, coder=RecordingCoder(), fixture_runtime=runtime)


def _fake_prepare_and_complete(orchestrator):
    orchestrator.prepare = lambda pid: (orchestrator.repo, orchestrator._branch(pid))
    orchestrator._capture_baseline = lambda pid, wt: None

    def advance_stage(pr, wt, branch, stage):
        entry = orchestrator.entry(pr["id"])
        entry["stage"] = "DONE"
        entry["merged_at"] = "now"
        entry["merge_commit"] = "a" * 40
        orchestrator.save()
        return True
    orchestrator._advance_stage = advance_stage


# ---------------------------------------------------------------------------
# T1-T3: CLI and exact list grammar
# ---------------------------------------------------------------------------


def test_t1_cli_help_dispatch_context_and_canonical_recovery_option(tmp_path):
    for command in ("run", "resume"):
        with pytest.raises(SystemExit) as help_exit:
            cli.parser().parse_args([command, "--help"])
        assert help_exit.value.code == 0
        parsed = cli.parser().parse_args([command, "--fixtures", " rustfs , etcd , rustfs "])
        assert parsed.fixtures == " rustfs , etcd , rustfs "
    # Resume eligibility combinations still parse.
    for args, mode in (
        (["resume", "--ci", "--fixtures", "rustfs,etcd"], "ci"),
        (["resume", "--pr", "P1", "--reconcile-base", "--fixtures", "rustfs"], "base"),
        (["resume", "--pr", "P1", "--prompt", "x", "--fixtures", "rustfs"], "plan"),
    ):
        parsed = cli.parser().parse_args(args)
        assert parsed.fixtures == args[-1]
        if mode == "ci":
            assert parsed.ci
        elif mode == "base":
            assert parsed.reconcile_base
        else:
            assert parsed.prompt_file is None and parsed.ci is False

    root = tmp_path / "root"
    root.mkdir()
    guide = root / "guide.md"
    guide.write_text("Guide")
    config = root / "grind.toml"
    config.write_text("")
    with (
        patch.object(cli, "_repo_root", return_value=root),
        patch.object(cli, "state_directory", return_value=root / "state"),
        patch.object(cli, "DefaultOrchestrator") as controller,
    ):
        controller.return_value.run.return_value = 0
        assert cli.main([
            "run", "--conf", str(config), "--roadmap", str(SAMPLE), "--guide", str(guide),
            "--merge-mode", "auto", "--fixtures", " rustfs , etcd , rustfs ",
        ]) == 0
        context = controller.call_args.kwargs["context"]
        assert context.fixture_selection == ("rustfs", "etcd")
        assert context.recovery_cli_options == (
            "--conf", str(config), "--roadmap", str(SAMPLE), "--guide", str(guide),
            "--merge-mode", "auto", "--fixtures", "rustfs,etcd",
        )
        controller.return_value.resume_ci.reset_mock()
        controller.return_value.resume_ci.return_value = 0
        assert cli.main([
            "resume", "--conf", str(config), "--roadmap", str(SAMPLE), "--guide", str(guide),
            "--pr", "P1", "--ci", "--fixtures", "etcd",
        ]) == 0
        controller.return_value.resume_ci.assert_called_once_with(pr_id="P1")
        resume_context = controller.call_args.kwargs["context"]
        assert resume_context.fixture_selection == ("etcd",)
        assert "--fixtures" in resume_context.recovery_cli_options


def test_t2_comma_list_trim_dedup_and_boundaries():
    assert normalize_cli_selection("rustfs") == ("rustfs",)
    assert normalize_cli_selection(" rustfs , etcd ") == ("rustfs", "etcd")
    assert normalize_cli_selection("rustfs,rustfs,etcd") == ("rustfs", "etcd")
    longest = "a" + "b" * 63
    assert len(longest) == 64
    assert normalize_cli_selection(longest) == (longest,)
    assert normalize_cli_selection(None) == ()
    assert normalize_cli_selection("rustfs") == ("rustfs",)


@pytest.mark.parametrize("value", [
    "", " ", ",", "rustfs,", ",rustfs", "rustfs,,etcd", "rustfs,,", "none",
    "RustFS", "caf\u00e9", "rust fs", "\x01", "a" * 65, "rustfs\netcd",
])
def test_t3_invalid_list_values_fail_without_echo_or_state(tmp_path, value):
    with pytest.raises(FixtureSelectionError) as caught:
        normalize_cli_selection(value)
    message = str(caught.value)
    assert message.startswith("FIXTURE_SELECTION_INVALID")
    if value.strip() and value != "none":
        assert value not in message

    root = tmp_path / "root"
    root.mkdir()
    guide = root / "guide.md"
    guide.write_text("Guide")
    state = root / "state"
    with (
        patch.object(cli, "_repo_root", return_value=root),
        patch.object(cli, "state_directory", return_value=state),
        patch.object(cli, "DefaultOrchestrator") as controller,
        patch("sys.stderr") as stderr,
    ):
        assert cli.main(["run", "-r", str(SAMPLE), "-g", str(guide), "--fixtures", value]) == 2
        controller.assert_not_called()
        printed = "".join(str(call.args[0]) for call in stderr.write.call_args_list)
        assert "FIXTURE_SELECTION_INVALID" in printed
        if value.strip() and value != "none":
            assert value not in printed
    assert not state.exists()


def test_t3_repeated_and_missing_fixture_flag_fail_before_state(tmp_path):
    for args in (
        ["run", "--fixtures", "rustfs", "--fixtures", "etcd"],
        ["resume", "--fixtures", "rustfs", "--fixtures", "etcd"],
    ):
        with pytest.raises(SystemExit) as excinfo:
            cli.parser().parse_args(args)
        assert excinfo.value.code == 2
    for args in (["run", "--fixtures"], ["resume", "--fixtures"]):
        with pytest.raises(SystemExit) as excinfo:
            cli.parser().parse_args(args)
        assert excinfo.value.code == 2
    root = tmp_path / "root"
    root.mkdir()
    guide = root / "guide.md"
    guide.write_text("Guide")
    state = root / "state"
    with (
        patch.object(cli, "_repo_root", return_value=root),
        patch.object(cli, "state_directory", return_value=state),
        patch.object(cli, "DefaultOrchestrator") as controller,
        patch("sys.stderr") as stderr,
    ):
        assert cli.main([
            "run", "-r", str(SAMPLE), "-g", str(guide),
            "--fixtures", "rustfs", "--fixtures", "etcd",
        ]) == 2
        controller.assert_not_called()
        printed = "".join(str(call.args[0]) for call in stderr.write.call_args_list)
        assert "FIXTURE_SELECTION_INVALID" in printed
        assert "rustfs" not in printed and "etcd" not in printed
    assert not state.exists()


# ---------------------------------------------------------------------------
# T4-T6: Selection model, attempts, cycles and fixture definitions
# ---------------------------------------------------------------------------


def test_t4_effective_union_order_and_attempt_claims(tmp_path, monkeypatch):
    _patch_scope(monkeypatch)
    ids = ["rustfs", "etcd", "cache", "queue"]
    specs = _specs(ids)
    provider = FakeExternalProvider()
    case = tmp_path / "case"
    case.mkdir()
    repo = make_repo(case)
    with HealthServer() as health:
        ambient = _selection_ambient(ids, health.endpoint)
        runtime = _runtime(case, repo, provider, ambient)
        _run_t4(tmp_path, case, repo, specs, ambient, runtime, provider)
    return


def _run_t4(tmp_path, case, repo, specs, ambient, runtime, provider):
    from codegrinder.interfaces import WorkflowContext

    roadmap = _write_roadmap(case / "roadmap.md", fixtures=["rustfs", "etcd"])
    guide = case / "guide.md"
    guide.write_text("# Guide\n")
    context = WorkflowContext(
        repo.root, roadmap, case / "state", guide=guide,
        fixture_specs=specs, fixture_selection=("etcd", "queue", "cache"),
    )
    coder = RecordingCoder()
    orch = engine.DefaultOrchestrator(context, coder=coder, fixture_runtime=runtime)
    entry = orch.entry("P1")
    entry["fixture_selection"] = {
        "version": 1, "cli_additions": ["cache", "rustfs"],
        "effective": ["rustfs", "etcd", "cache"],
    }
    orch.save()
    with engine.single_runner(orch.state_dir):
        # Selection admission happens before _begin_attempt in advance; call it
        # explicitly here because this unit seam bypasses advance worktree setup.
        fixture_selection.admit_selection(orch, "P1", cli_ids=("etcd", "queue", "cache"))
        orch.transition("P1", "CODE", "test")
        orch._begin_attempt("P1", "CODE")
        code_record = orch.entry("P1")["execution"]
        assert code_record["fixture_ids"] == ["rustfs", "etcd", "cache", "queue"]
        assert orch.entry("P1")["fixture_selection"] == {
            "version": 1,
            "cli_additions": ["cache", "rustfs", "etcd", "queue"],
            "effective": ["rustfs", "etcd", "cache", "queue"],
        }
        orch._capture_baseline("P1", repo.root)
        orch._coding(repo.root, "P1", "code", "implement")
        claim = orch.entry("P1")["execution"]["fixture_operation_claim"]
        assert claim["fixture_ids"] == ["rustfs", "etcd", "cache", "queue"]
        assert [call[1] for call in provider.calls if call[0] == "provision"] == [
            "rustfs", "etcd", "cache", "queue",
        ]
        orch._finish_attempt("P1", "SUCCEEDED")
        orch.transition("P1", "VERIFY", "code done")
        verify_record = orch._begin_attempt("P1", "VERIFY")
        assert verify_record["fixture_ids"] == ["rustfs", "etcd", "cache", "queue"]
        orch._capture_baseline("P1", repo.root)
        provider.calls.clear()
        orch.verify(orch.config["prs"][0], repo.root)
        verify_claim = orch.entry("P1")["execution"]["fixture_operation_claim"]
        assert verify_claim["fixture_ids"] == ["rustfs", "etcd", "cache", "queue"]
        assert [call[1] for call in provider.calls if call[0] == "provision"] == [
            "rustfs", "etcd", "cache", "queue",
        ]


def test_t4_mutation_dropping_prior_additions_fails_model(tmp_path):
    specs = _specs(["rustfs", "etcd", "cache", "queue"])
    roadmap = _write_roadmap(tmp_path / "roadmap.md", fixtures=["rustfs", "etcd"])
    orch = _orchestrator(tmp_path, roadmap, specs=specs, selection=("etcd", "queue", "cache"))
    entry = orch.entry("P1")
    entry["fixture_selection"] = {
        "version": 1, "cli_additions": ["cache", "rustfs"],
        "effective": ["rustfs", "etcd", "cache"],
    }
    orch.save()
    positive = fixture_selection.admit_selection(
        orch, "P1", cli_ids=("etcd", "queue", "cache"), save=False,
    )
    assert list(positive) == ["rustfs", "etcd", "cache", "queue"]

    real = fixture_selection.prepare_for_transition

    def drop_prior(orch_arg, pid, *, old_config=None, new_config=None, cli_ids=None):
        prepared = real(orch_arg, pid, old_config=old_config, new_config=new_config, cli_ids=cli_ids)
        # Simulate a defect that forgets previously admitted CLI additions.
        return fixture_selection.PreparedSelection(
            prepared.cli_additions[-3:],
            fixture_selection.union_ids(["rustfs", "etcd"], prepared.cli_additions[-3:]),
        )

    entry["fixture_selection"] = {
        "version": 1, "cli_additions": ["cache", "rustfs"],
        "effective": ["rustfs", "etcd", "cache"],
    }
    with patch.object(fixture_selection, "prepare_for_transition", side_effect=drop_prior):
        actual = fixture_selection.admit_selection(
            orch, "P1", cli_ids=("etcd", "queue", "cache"), save=False,
        )
        assert list(actual) != ["rustfs", "etcd", "cache", "queue"]


def test_t5_full_invocation_scopes_by_cycle_pr_and_force(tmp_path):
    specs = _specs(["cache"])
    roadmap = _write_roadmap(tmp_path / "roadmap.md", pids=("P1", "P2"))
    orch = _orchestrator(tmp_path, roadmap, specs=specs, selection=("cache",))
    _fake_prepare_and_complete(orch)
    with patch.object(orch, "recover_interrupted"):
        assert orch.process(follow=False) == 0
    for pid in ("P1", "P2"):
        assert orch.entry(pid)["fixture_selection"]["cli_additions"] == ["cache"]
        assert orch.entry(pid)["fixture_selection"]["effective"] == ["cache"]

    # Explicit --pr selects only one cycle.
    roadmap2 = _write_roadmap(tmp_path / "roadmap2.md", pids=("P1", "P2"))
    root2 = tmp_path / "explicit"
    root2.mkdir()
    orch2 = _orchestrator(root2, roadmap2, specs=specs, selection=("cache",))
    _fake_prepare_and_complete(orch2)
    with patch.object(orch2, "recover_interrupted"):
        assert orch2.process(selected_pr_id="P1") == 0
    assert orch2.entry("P1")["fixture_selection"]["effective"] == ["cache"]
    assert "P2" not in orch2.state["prs"]

    # Restart without the flag retains the unfinished cycle selection.
    fresh = _orchestrator(tmp_path, roadmap, specs=specs, selection=())
    assert fresh.state["prs"]["P1"]["stage"] == "DONE"
    # Rebuild an unfinished cycle from the persisted state.
    state = copy.deepcopy(fresh.state)
    state["prs"]["P1"]["stage"] = "PLAN"
    state["prs"]["P1"].pop("execution", None)
    fresh.state = state
    fresh.save()
    fresh = _orchestrator(tmp_path, roadmap, specs=specs, selection=())
    _fake_prepare_and_complete(fresh)
    with patch.object(fresh, "recover_interrupted"):
        assert fresh.process(selected_pr_id="P1") == 0
    assert fresh.entry("P1")["fixture_selection"]["cli_additions"] == ["cache"]

    # A safe forced new cycle does not inherit the archived selection.
    root3 = tmp_path / "force"
    root3.mkdir()
    orch3 = _orchestrator(root3, _write_roadmap(root3 / "roadmap.md"), specs=specs)
    entry = orch3.entry("P1")
    entry["fixture_selection"] = {
        "version": 1, "cli_additions": ["cache"], "effective": ["cache"],
    }
    entry["stage"] = "CODE"
    orch3.save()
    with patch("codegrinder.engine.git", return_value=""):
        from codegrinder.selection_override import commit_force_selection
        commit_force_selection(orch3, "P1", [])
    assert "fixture_selection" not in orch3.entry("P1")
    road3 = _write_roadmap(root3 / "roadmap.md")
    orch4 = _orchestrator(root3, road3, specs=specs, selection=())
    _fake_prepare_and_complete(orch4)
    with patch.object(orch4, "recover_interrupted"), patch("codegrinder.engine.git", return_value=""):
        assert orch4.process(selected_pr_id="P1") == 0
    assert "fixture_selection" not in orch4.entry("P1")


def test_t6_idempotence_fixture_free_shape_and_definition_failures(tmp_path):
    specs = _specs(["cache"])
    roadmap = _write_roadmap(tmp_path / "roadmap.md")
    orch = _orchestrator(tmp_path, roadmap, specs=specs, selection=("cache",))
    _fake_prepare_and_complete(orch)
    with patch.object(orch, "recover_interrupted"):
        assert orch.process(selected_pr_id="P1") == 0
    before = orch.entry("P1")["fixture_selection"]
    assert before == {"version": 1, "cli_additions": ["cache"], "effective": ["cache"]}
    # Repeated same flag is idempotent and does not rewrite state.
    entry = orch.entry("P1")
    entry["stage"] = "PLAN"
    entry.pop("execution", None)
    orch.save()
    raw_before = orch.state_file.read_bytes()
    assert fixture_selection.admit_selection(orch, "P1", cli_ids=("cache",), save=False) == ("cache",)
    assert orch.entry("P1")["fixture_selection"] == before
    orch.save()
    assert orch.state_file.read_bytes() == raw_before

    # Fixture-free roadmap with no flag keeps the old entry shape and direct path.
    free_root = tmp_path / "freecase"
    free_root.mkdir()
    free_roadmap = _write_roadmap(free_root / "free.md")
    free = _orchestrator(free_root, free_roadmap, specs={}, selection=())
    free.transition("P1", "CODE", "test")
    free._begin_attempt("P1", "CODE")
    assert "fixture_selection" not in free.entry("P1")
    assert "fixture_ids" not in free.entry("P1")["execution"]
    assert free._fixture_requirements("P1") == []

    # Unknown definition and export collision stop before provider/attempt effects.
    missing_root = tmp_path / "missingcase"
    missing_root.mkdir()
    missing_roadmap = _write_roadmap(missing_root / "roadmap.md")
    missing = _orchestrator(missing_root, missing_roadmap, specs={}, selection=("missing",))
    missing.entry("P1")
    with pytest.raises(engine.StopWorkflow, match="FIXTURE_CONFIG_INVALID"):
        fixture_selection.admit_selection(missing, "P1", cli_ids=("missing",))
    assert "fixture_selection" not in missing.entry("P1")
    assert "execution" not in missing.entry("P1")

    # Use a deliberately colliding export name set instead of valid unique names.
    base = _external_spec("cache", 0)
    colliding = replace(base, fixture_id="queue")
    colliding_specs = {"cache": base, "queue": colliding}
    collision_root = tmp_path / "collisioncase"
    collision_root.mkdir()
    collision_roadmap = _write_roadmap(collision_root / "roadmap.md")
    collision_orch = _orchestrator(collision_root, collision_roadmap, specs=colliding_specs, selection=())
    collision_orch.entry("P1")
    with pytest.raises(engine.StopWorkflow, match="FIXTURE_CONFIG_INVALID"):
        fixture_selection.admit_selection(collision_orch, "P1", cli_ids=("cache", "queue"))
    assert "fixture_selection" not in collision_orch.entry("P1")


# ---------------------------------------------------------------------------
# T7-T10: Durability, restart, corrupt state and recovery
# ---------------------------------------------------------------------------


def test_t7_save_fault_and_atomic_admission_boundary(tmp_path, monkeypatch):
    specs = _specs(["cache"])
    roadmap = _write_roadmap(tmp_path / "roadmap.md")
    orch = _orchestrator(tmp_path, roadmap, specs=specs, selection=("cache",))
    orch.entry("P1")
    orch.save()
    before = orch.state_file.read_bytes()
    provider = orch.fixture_runtime.manager.registry.provider_for("external", schema=SCHEMA_V2)
    calls: list[str] = []

    def failing_save():
        raise OSError("SAVE_FAULT")
    monkeypatch.setattr(orch, "save", failing_save)
    with pytest.raises(OSError, match="SAVE_FAULT"):
        orch.advance(orch.config["prs"][0])
    assert orch.state_file.read_bytes() == before
    assert calls == [] and provider.calls == []
    assert "execution" not in json.loads(before)["prs"]["P1"]

    monkeypatch.undo()
    fresh = _orchestrator(tmp_path, roadmap, specs=specs, selection=("cache",))
    fresh.entry("P1")
    fresh.save()

    def stop_after_selection(pid, stage):
        raise engine.StopWorkflow("STOP_AFTER_SELECTION")
    monkeypatch.setattr(fresh, "_begin_attempt", stop_after_selection)
    with pytest.raises(engine.StopWorkflow, match="STOP_AFTER_SELECTION"):
        fresh.advance(fresh.config["prs"][0])
    raced_provider = fresh.fixture_runtime.manager.registry.provider_for("external", schema=SCHEMA_V2)
    assert raced_provider.calls == []
    loaded = _orchestrator(tmp_path, roadmap, specs=specs, selection=())
    assert loaded.entry("P1")["fixture_selection"] == {
        "version": 1, "cli_additions": ["cache"], "effective": ["cache"],
    }
    assert "execution" not in loaded.entry("P1")
    attempts_dir = tmp_path / "state" / "attempts" / "P1"
    assert not attempts_dir.exists() or not list(attempts_dir.iterdir())


def test_t8_restart_retains_selection_and_preserves_old_attempt_bytes(tmp_path):
    specs = _specs(["rustfs", "cache", "queue"])
    roadmap = _write_roadmap(tmp_path / "roadmap.md", fixtures=["rustfs"])
    orch = _orchestrator(tmp_path, roadmap, specs=specs, selection=("cache",))
    orch.entry("P1")
    fixture_selection.admit_selection(orch, "P1", cli_ids=("cache",))
    orch.transition("P1", "CODE", "test")
    code = orch._begin_attempt("P1", "CODE")
    assert code["fixture_ids"] == ["rustfs", "cache"]
    orch._finish_attempt("P1", "SUCCEEDED", "test-complete")
    audit = orch._attempt_path("P1", code["id"])
    audit_before = audit.read_bytes()

    # Fresh process without the flag retains the admitted effective set.
    fresh = _orchestrator(tmp_path, roadmap, specs=specs, selection=())
    assert fresh.entry("P1")["fixture_selection"] == {
        "version": 1, "cli_additions": ["cache"], "effective": ["rustfs", "cache"],
    }
    assert audit.read_bytes() == audit_before
    # Adding a new flag after safe reconciliation affects only the next attempt.
    fixture_selection.admit_selection(fresh, "P1", cli_ids=("queue",))
    assert fresh.entry("P1")["fixture_selection"]["effective"] == [
        "rustfs", "cache", "queue",
    ]
    assert audit.read_bytes() == audit_before
    fresh.transition("P1", "VERIFY", "code done")
    new_attempt = fresh._begin_attempt("P1", "VERIFY")
    assert new_attempt["fixture_ids"] == ["rustfs", "cache", "queue"]
    assert audit.read_bytes() == audit_before


def test_t8_mutation_forgetting_prior_addition_fails_restart(tmp_path):
    specs = _specs(["rustfs", "cache"])
    roadmap = _write_roadmap(tmp_path / "roadmap.md", fixtures=["rustfs"])
    orch = _orchestrator(tmp_path, roadmap, specs=specs, selection=())
    entry = orch.entry("P1")
    entry["fixture_selection"] = {
        "version": 1, "cli_additions": ["cache"], "effective": ["rustfs", "cache"],
    }
    orch.save()
    positive = fixture_selection.prepare_for_transition(
        orch, "P1", cli_ids=(),
    )
    assert list(positive.effective) == ["rustfs", "cache"]
    real = fixture_selection.prepare_for_transition

    def forget(orch_arg, pid, *, old_config=None, new_config=None, cli_ids=None):
        real(orch_arg, pid, old_config=old_config, new_config=new_config, cli_ids=cli_ids)
        return fixture_selection.PreparedSelection((), fixture_selection.union_ids(["rustfs"]))
    with patch.object(fixture_selection, "prepare_for_transition", side_effect=forget):
        mutated = fixture_selection.prepare_for_transition(orch, "P1", cli_ids=())
        assert list(mutated.effective) != ["rustfs", "cache"]


@pytest.mark.parametrize("case", [
    "version", "duplicate_cli", "invalid_id", "nonlist_effective", "mismatch_effective",
    "displaced_top_level",
])
def test_t9_corrupt_saved_selection_stops_before_effects(tmp_path, case):
    specs = _specs(["rustfs", "cache"])
    roadmap = _write_roadmap(tmp_path / "roadmap.md", fixtures=["rustfs"])
    orch = _orchestrator(tmp_path, roadmap, specs=specs)
    entry = orch.entry("P1")
    valid = {"version": 1, "cli_additions": ["cache"], "effective": ["rustfs", "cache"]}
    entry["fixture_selection"] = copy.deepcopy(valid)
    orch.save()
    data = json.loads(orch.state_file.read_text())
    target = data["prs"]["P1"]["fixture_selection"]
    if case == "version":
        target["version"] = 2
    elif case == "duplicate_cli":
        target["cli_additions"] = ["cache", "cache"]
    elif case == "invalid_id":
        target["cli_additions"] = ["BAD"]
    elif case == "nonlist_effective":
        target["effective"] = "rustfs,cache"
    elif case == "mismatch_effective":
        target["effective"] = ["rustfs"]
    elif case == "displaced_top_level":
        data["fixture_selection"] = data["prs"]["P1"].pop("fixture_selection")
    orch.state_file.write_text(json.dumps(data, sort_keys=True, indent=2) + "\n")
    before = orch.state_file.read_bytes()
    with pytest.raises(engine.StopWorkflow, match="FIXTURE_SELECTION_INVALID"):
        _orchestrator(tmp_path, roadmap, specs=specs)
    assert orch.state_file.read_bytes() == before
    loaded = json.loads(orch.state_file.read_text())
    if case == "displaced_top_level":
        assert "fixture_selection" in loaded
    else:
        assert loaded["prs"]["P1"]["fixture_selection"]["version"] == target["version"]


def test_t9_tampered_claim_stops_before_provider_or_check_child(tmp_path, monkeypatch):
    from test_fixture_workflow_correlation import _setup

    tamper_root = tmp_path / "tamper"
    tamper_root.mkdir()
    case, repo, runtime, orch, store, op, records, aid = _setup(
        tamper_root, monkeypatch, stage="VERIFY",
    )
    provider = runtime.manager.registry.provider_for("external", schema=SCHEMA_V2)
    provider.calls.clear()
    state = json.loads(orch.state_file.read_text())
    state["prs"]["P1"]["execution"]["fixture_operation_claim"]["fixture_ids"] = ["other"]
    orch.state_file.write_text(json.dumps(state, sort_keys=True, indent=2) + "\n")
    orch.state = json.loads(orch.state_file.read_text())
    with engine.single_runner(case / "state"):
        with pytest.raises((engine.StopWorkflow, Exception)) as excinfo:
            RecoveryCoordinator(orch).reconcile()
    assert "FIXTURE_RECORD_INVALID" in str(excinfo.value) or getattr(excinfo.value, "code", "") == "FIXTURE_RECORD_INVALID"
    assert provider.calls == []
    assert store.read_operation(aid)["phase"] == "READY"
    # State remains inspectable and was not silently repaired.
    assert json.loads(orch.state_file.read_text())["prs"]["P1"]["execution"]["fixture_operation_claim"]["fixture_ids"] == ["other"]


def test_t10_historical_smaller_selection_survives_later_expansion(tmp_path, monkeypatch):
    from test_fixture_workflow_correlation import _setup

    # Build a READY operation for the old smaller selection without the fixture runtime
    # spec for cache existing in the original roadmap context.
    recovery_root = tmp_path / "recovery"
    recovery_root.mkdir()
    case, repo, runtime, orch, store, op, records, aid = _setup(
        recovery_root, monkeypatch, stage="VERIFY",
    )
    provider = runtime.manager.registry.provider_for("external", schema=SCHEMA_V2)
    entry = orch.entry("P1")
    assert entry["execution"]["fixture_ids"] == ["rustfs"]
    # Later additive CLI selection expands the entry effective set.
    cache_spec = _external_spec("cache", 1)
    orch.context = replace(
        orch.context,
        fixture_specs={"rustfs": _external_spec("rustfs", 0), "cache": cache_spec},
        fixture_selection=(),
    )
    runtime = replace(
        runtime,
        ambient=lambda: _selection_ambient(["rustfs", "cache"]),
    )
    orch.fixture_runtime = runtime
    fixture_selection.admit_selection(
        orch, "P1", cli_ids=("cache",), save=True,
    )
    assert entry["fixture_selection"]["effective"] == ["rustfs", "cache"]
    orch.wt = lambda _pid: repo.root
    old_audit = json.loads(orch._attempt_path("P1", aid).read_text())
    old_fixture_ids = list(old_audit["fixture_ids"])
    old_claim_ids = list(old_audit["fixture_operation_claim"]["fixture_ids"])
    provider.calls.clear()
    with engine.single_runner(case / "state"):
        RecoveryCoordinator(orch).reconcile()
    # Old operation/claim stays tied to the old smaller list.
    assert store.read_operation(aid)["phase"] == "CLEANED"
    recovered = json.loads(orch._attempt_path("P1", aid).read_text())
    assert recovered["fixture_ids"] == old_fixture_ids == ["rustfs"]
    assert recovered["fixture_operation_claim"]["fixture_ids"] == old_claim_ids == ["rustfs"]
    assert orch.entry("P1")["execution"]["fixture_ids"] == ["rustfs"]
    assert orch._fixture_requirements("P1") == ["rustfs"]
    assert provider.calls == []
    # The next admitted attempt gets the expanded current selection.
    orch.transition("P1", "VERIFY", "fresh")
    new_record = orch._begin_attempt("P1", "VERIFY")
    assert new_record["fixture_ids"] == ["rustfs", "cache"]

    # Targeted negative control: reconstruct old attempt IDs from current selection.
    entry = orch.entry("P1")
    entry["execution"] = {"id": aid, "pr_id": "P1", "stage": "VERIFY", "fixture_ids": ["rustfs"]}

    def reconstruct(_entry, _record):
        return ("rustfs", "cache")

    with patch.object(fixture_selection, "attempt_or_claim_fixture_ids", side_effect=reconstruct):
        with pytest.raises(AssertionError):
            assert tuple(orch._fixture_requirements("P1")) == ("rustfs",)


# ---------------------------------------------------------------------------
# T11-T14: Ordinary stopped-planning amendments
# ---------------------------------------------------------------------------


def _blocked_state(stage="PLAN", *, blocker_deferred=False):
    if blocker_deferred:
        entry = {
            "stage": "STOPPED", "stopped_reason": "PLANNING_BLOCKED: scope",
            "active_blocker": {"source_stage": stage},
            "execution": {
                "stage": "BLOCKER", "status": "SUCCEEDED",
                "step_result": {"functional_outcome": "BLOCKED", "verdict": "OPERATOR_REQUIRED",
                                "execution_status": "SUCCEEDED"},
            },
        }
    else:
        entry = {
            "stage": "STOPPED", "stopped_reason": "PLANNING_BLOCKED: scope",
            "execution": {
                "stage": stage, "status": "SUCCEEDED",
                "step_result": {"functional_outcome": "BLOCKED", "verdict": "BLOCKED",
                                "execution_status": "SUCCEEDED"},
            },
        }
    entry.update({
        "fixups": 0,
        "history": [{"from": "PLAN", "to": "STOPPED"}],
        "step_attempt_counts": {"plan": 1, "code": 0, "review": 0},
        "step_attempt_admissions": [{"stage": "BLOCKER" if blocker_deferred else stage}],
        "step_results": [{"stage": "BLOCKER" if blocker_deferred else stage}],
    })
    return {"prs": {"P1": entry}}


def test_t11_ordinary_amendment_admits_fixture_and_path_suffixes(tmp_path):
    old = parse_roadmap(_write_roadmap(tmp_path / "old.md").read_text())
    new = copy.deepcopy(old)
    new["prs"][0]["fixtures"] = ["rustfs", "etcd"]
    new["prs"][0]["allowed_paths"].append("catalog/codec.py")
    for stage, deferred in (("PLAN", False), ("REPLAN", False), ("REPLAN", True)):
        state = _blocked_state(stage, blocker_deferred=deferred)
        additions, fixtures, future = amend.compatible_changes(old, new, state, "P1")
        assert additions == ["catalog/codec.py"]
        assert fixtures == ["rustfs", "etcd"]
        assert future == {}
        raw = _roadmap_text(fixtures=["rustfs", "etcd"]).replace(
            "- src/**", "- src/**\n- catalog/codec.py",
        ).encode()
        prior = _write_roadmap(tmp_path / "prior.md").read_text().encode()
        orch = SimpleNamespace(
            state=state, config=new,
            state_dir=tmp_path / "state",
            roadmap=tmp_path / "current.md",
        )
        orch.roadmap.write_bytes(raw)
        state["roadmap_sha256"] = amend.preserve_snapshot(orch.state_dir, prior)
        state["roadmap_definition_sha256"] = roadmap_definition_sha256(old)
        candidate = amend.prepare(orch, "P1", raw)
        assert candidate.added_fixtures == ["rustfs", "etcd"]
        prompt = candidate.supplemental_prompt()
        assert b"rustfs" in prompt and b"etcd" in prompt and b"catalog/codec.py" in prompt
        assert candidate.supplemental_prompt() == prompt
        # Deterministic promptless addition without allowed paths as well.
        fixture_only = copy.deepcopy(old)
        fixture_only["prs"][0]["fixtures"] = ["rustfs"]
        raw_only = _roadmap_text(fixtures=["rustfs"]).encode()
        orch.config = fixture_only
        orch.roadmap.write_bytes(raw_only)
        candidate_only = amend.prepare(orch, "P1", raw_only)
        assert candidate_only.added_fixtures == ["rustfs"]
        assert candidate_only.additions == []
        assert b"rustfs" in candidate_only.supplemental_prompt()


def test_t11_engine_resume_atomically_admits_fixture_amendment_and_selection(tmp_path, monkeypatch):
    from dataclasses import asdict
    from codegrinder.prompt_artifacts import persist_prompt
    from unittest.mock import Mock

    root = tmp_path / "engine"
    root.mkdir()
    repo = root / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    guide = root / "guide.md"
    guide.write_text("Binding guide")
    roadmap = root / "roadmap.md"
    roadmap.write_text(_roadmap_text())
    state = root / "state"
    specs = _specs(["rustfs"])
    runtime_root = tmp_path / "runtimecase"
    runtime_root.mkdir()
    runtime_roadmap = _write_roadmap(runtime_root / "roadmap.md")
    runtime = _orchestrator(runtime_root, runtime_roadmap, specs=specs).fixture_runtime

    planner, coder, reviewer = Mock(), Mock(), Mock()
    for phase, adapter in (("plan", planner), ("code", coder), ("review", reviewer)):
        adapter.identity.return_value = {"adapter": "fake", "model": phase}
        adapter.preflight.return_value = PreflightResult.passed()
    worker = engine.DefaultOrchestrator(
        WorkflowContext(repo, roadmap, state, guide),
        planner=planner, coder=coder, reviewer=reviewer,
    )
    entry = worker.entry("P1")
    wt = worker.wt("P1")
    wt.mkdir(parents=True)
    (wt / ".git").write_text("gitdir: test")
    baseline = {"head": "a" * 40, "dirty": False, "fingerprint": "unchanged", "path_count": 0}
    monkeypatch.setattr("codegrinder.operator_resume.process_status", lambda *_: "EXITED")
    monkeypatch.setattr("codegrinder.operator_resume.worktree_snapshot", lambda *a, **k: baseline)
    monkeypatch.setattr("codegrinder.engine.worktree_snapshot", lambda *a, **k: baseline)
    monkeypatch.setattr("codegrinder.engine.git", lambda cwd, *args: worker._branch("P1"))
    monkeypatch.setattr("codegrinder.engine.modified_paths", lambda *a, **k: set())
    monkeypatch.setattr("codegrinder.publication.remote_head", lambda *a, **k: None)
    monkeypatch.setattr("codegrinder.publication.origin_repository", lambda *a, **k: "github.com/test/project")
    monkeypatch.setattr("codegrinder.publication.lookup_pr", lambda *a, **k: None)
    entry["stage"] = "PLAN"
    record = worker._begin_attempt("P1", "PLAN")
    item = persist_prompt(worker._input_dir("P1"), attempt_id=record["id"], pr_id="P1",
                          stage="PLAN", phase="plan", adapter=planner.identity(),
                          prompt="Original planner input", sources=[], baseline=baseline)
    worker._update_attempt("P1", baseline=baseline, worktree=str(wt),
                           prompt_provenance_version=1, prompt_input=asdict(item))
    worker._admit_agent_attempt("P1", "plan")
    worker._update_attempt("P1", launch_state="LAUNCHED",
                           process={"pid": 123, "boot_id": "test", "start_ticks": "1"})
    worker._record_step_result("P1", stage="PLAN", outcome="BLOCKED", verdict="BLOCKED")
    worker._finish_attempt("P1", "SUCCEEDED")
    with patch("sys.stderr"):
        worker.stop("P1", "PLANNING_BLOCKED: missing scope", blocked=True)
    old_audit = worker._attempt_path("P1", record["id"]).read_bytes()
    old_snapshot = state / "roadmap-snapshots" / (worker.state["roadmap_sha256"] + ".md")
    old_snapshot_bytes = old_snapshot.read_bytes()
    new_raw = _roadmap_text(fixtures=["rustfs"])
    roadmap.write_text(new_raw)
    worker.logs.close()

    fresh = engine.DefaultOrchestrator(
        WorkflowContext(repo, roadmap, state, guide, roadmap_resume_pr="P1",
                        fixture_specs=specs),
        planner=planner, coder=coder, reviewer=reviewer, fixture_runtime=runtime,
    )
    assert fresh.pending_roadmap_amendment is not None
    with patch.object(fresh, "process", return_value=0) as process, patch("sys.stderr"):
        assert fresh.resume(pr_id="P1") == 0
        process.assert_called_once()
    result = fresh.entry("P1")
    assert result["stage"] == "PLAN"
    assert result["step_attempt_counts"] == worker.entry("P1")["step_attempt_counts"]
    assert result["fixture_selection"] == {
        "version": 1, "cli_additions": [], "effective": ["rustfs"],
    }
    event = fresh.state["roadmap_amendment_history"][-1]
    assert event["added_fixtures"] == ["rustfs"]
    assert event["added_allowed_paths"] == []
    assert event["prior_source"] == "snapshot"
    assert len(result["resume_prompts"]) == 1
    assert old_snapshot.read_bytes() == old_snapshot_bytes
    assert (state / "roadmap-snapshots" /
            (fresh.state["roadmap_sha256"] + ".md")).read_bytes() == new_raw.encode()
    assert worker._attempt_path("P1", record["id"]).read_bytes() == old_audit
    fresh.logs.close()


def test_t12_nonadditive_fixture_changes_and_future_prompt_requirement(tmp_path):
    old = parse_roadmap(_roadmap_text(fixtures=["rustfs", "etcd"]))
    state = _blocked_state("PLAN")
    cases = [
        lambda n: n["prs"][0].update(fixtures=[]),                     # removal of all
        lambda n: n["prs"][0].update(fixtures=["rustfs"]),             # removal of suffix
        lambda n: n["prs"][0].update(fixtures=["etcd", "rustfs"]),     # reorder
        lambda n: n["prs"][0].update(fixtures=["rustfs", "cache", "etcd"]),  # insertion before existing
        lambda n: n["prs"][0].update(fixtures=["rustfs", "etcd", "etcd"]),   # duplicate
    ]
    for change in cases:
        new = copy.deepcopy(old)
        change(new)
        with pytest.raises(amend.RoadmapAmendmentError) as caught:
            amend.compatible_changes(old, new, state, "P1")
        assert "INVALID_FIXTURE" in str(caught.value) or "NOT_ADDITIVE" in str(caught.value)
    # Earlier/started PR and active contract/shared metadata changes remain refused.
    for change, code in (
        (lambda n: n["prs"][0].update(goal="Changed goal"), "ACTIVE_CONTRACT_CHANGED"),
        (lambda n: n["prs"][0]["checks"].append("false"), "ACTIVE_CONTRACT_CHANGED"),
        (lambda n: n["prs"][0]["acceptance"].append("new"), "ACTIVE_CONTRACT_CHANGED"),
        (lambda n: n.update(command_timeout_seconds=99), "SHARED_CONTRACT_CHANGED"),
    ):
        new = copy.deepcopy(old)
        change(new)
        with pytest.raises(amend.RoadmapAmendmentError, match=code):
            amend.compatible_changes(old, new, state, "P1")
    # Future-only edits still require a real supplemental prompt.
    future_only = copy.deepcopy(old)
    future_only["prs"].append({
        "id": "PR-002", "title": "Future", "goal": "Future work", "depends_on": [],
        "acceptance": ["done"], "allowed_paths": ["src/**"], "checks": ["true"],
    })
    old_with_future = copy.deepcopy(old)
    old_with_future["prs"].append(copy.deepcopy(future_only["prs"][-1]))
    future_only["prs"][-1]["goal"] += " changed"
    state_with_future = _blocked_state("PLAN")
    additions, fixtures, future = amend.compatible_changes(
        old_with_future, future_only, state_with_future, "P1",
    )
    assert additions == [] and fixtures == [] and future == {"PR-002": ["goal"]}
    candidate = amend.Amendment(
        "P1", b"old", b"new", old_with_future, "snapshot",
        [], [], future,
    )
    with pytest.raises(amend.RoadmapAmendmentError, match="RESUME_PROMPT_REQUIRED"):
        candidate.supplemental_prompt()

    # Targeted negative control: accepting removal must make T12's rejection fail.
    real = amend.compatible_changes

    def accepts_removal(old_cfg, new_cfg, state_arg, pid):
        try:
            return real(old_cfg, new_cfg, state_arg, pid)
        except amend.RoadmapAmendmentError as exc:
            if str(exc) == "ROADMAP_AMENDMENT_NOT_ADDITIVE":
                return [], [], {}
            raise
    removal = copy.deepcopy(old)
    removal["prs"][0]["fixtures"] = ["rustfs"]
    with patch.object(amend, "compatible_changes", side_effect=accepts_removal):
        # The guarded assertion in the real T12 test now fails to observe rejection.
        with pytest.raises(AssertionError):
            try:
                result = amend.compatible_changes(old, removal, state, "P1")
                assert result is None
            except amend.RoadmapAmendmentError:
                pass


def test_t13_initial_plan_qualification_and_decomposition_reject_fixture_changes(tmp_path):
    base = _write_roadmap(tmp_path / "base.md").read_text()
    old = parse_roadmap(base)
    qualified = copy.deepcopy(old)
    qualified["prs"][0]["checks"].append("host-only: bash scripts/qualify.sh")
    qualified["prs"][0]["acceptance"].append("New acceptance.")
    qualified["prs"][0]["fixtures"] = ["rustfs"]
    state = _blocked_state("PLAN")
    with pytest.raises(amend.RoadmapAmendmentError, match="NOT_ADDITIVE"):
        amend.initial_check_changes(old, qualified, state, "P1")
    assert amend._active_checks_changed(old, qualified, "P1")
    # Corrupt snapshot never falls back to Git-derived prior bytes.
    state = _blocked_state("PLAN")
    state["roadmap_sha256"] = amend.preserve_snapshot(tmp_path / "snap", base.encode())
    state["roadmap_definition_sha256"] = roadmap_definition_sha256(old)
    snap = tmp_path / "snap" / "roadmap-snapshots" / (state["roadmap_sha256"] + ".md")
    snap.write_bytes(b"tampered")
    roadmap = tmp_path / "current.md"
    roadmap.write_text(base.replace("- true", "- true\n- false", 1))
    orch = SimpleNamespace(state=state, config=parse_roadmap(roadmap.read_text()),
                           state_dir=tmp_path / "snap", repo=tmp_path, roadmap=roadmap)
    with pytest.raises(amend.RoadmapAmendmentError, match="SNAPSHOT_DIGEST_MISMATCH"):
        amend.prepare(orch, "P1", roadmap.read_bytes())


def test_t14_interrupted_admission_is_atomic_and_recoverable(tmp_path):
    from codegrinder import operator_resume

    state_dir = tmp_path / "state"
    state_dir.mkdir()
    old = parse_roadmap(_roadmap_text())
    new = copy.deepcopy(old)
    new["prs"][0]["fixtures"] = ["rustfs"]
    old_raw = _roadmap_text().encode()
    new_raw = _roadmap_text(fixtures=["rustfs"]).encode()
    old_entry = _blocked_state("PLAN")["prs"]["P1"]
    old_entry["execution"]["id"] = "P1-00000001"
    old_state = {
        "roadmap_sha256": amend.preserve_snapshot(state_dir, old_raw),
        "roadmap_definition_sha256": roadmap_definition_sha256(old),
        "prs": {"P1": copy.deepcopy(old_entry)},
    }
    state_file = state_dir / "state.json"
    state_file.write_text(json.dumps(old_state, sort_keys=True, indent=2) + "\n")
    roadmap = tmp_path / "roadmap.md"
    roadmap.write_bytes(new_raw)
    attempt_path = state_dir / "attempts" / "P1" / "P1-00000001.json"
    attempt_path.parent.mkdir(parents=True)
    attempt_path.write_bytes(b'{"id":"P1-00000001","stage":"PLAN"}\n')
    old_attempt = attempt_path.read_bytes()
    spec = _external_spec("rustfs", 0)
    candidate = amend.prepare(
        SimpleNamespace(state=copy.deepcopy(old_state), config=new, state_dir=state_dir,
                        roadmap=roadmap),
        "P1", new_raw,
    )

    def make_worker(fail_save: bool):
        state = json.loads(state_file.read_text())
        artifact = state_dir / "artifacts" / "P1"
        worker = SimpleNamespace(
            state=state, config=new, state_dir=state_dir, roadmap=roadmap,
            definition_hash=roadmap_definition_sha256(new),
            context=SimpleNamespace(fixture_selection=(), fixture_specs={"rustfs": spec}),
            fixture_runtime=None,
            logs=SimpleNamespace(emit=lambda *a, **k: None),
            artifact=lambda _pid: artifact,
        )
        worker.entry = lambda pid: worker.state["prs"][pid]
        def save():
            if fail_save:
                raise OSError("CRASH_BEFORE_SAVE")
            engine.atomic_json(state_file, worker.state)
        worker.save = save
        return worker

    first = make_worker(fail_save=True)
    record = first.entry("P1")["execution"]

    def accept_amendment(rec):
        prepared = fixture_selection.prepare_for_transition(
            first, "P1", old_config=candidate.old_config, new_config=first.config,
        )
        additions, fixtures, future = amend.compatible_changes(
            candidate.old_config, first.config, first.state, "P1",
        )
        assert (additions, fixtures, future) == ([], ["rustfs"], {})
        amend.commit(first, candidate, rec)
        fixture_selection.apply_prepared(first.entry("P1"), prepared)

    with (
        patch.object(operator_resume, "validate_resume", return_value=(
            first.entry("P1"), record, "PLAN", False,
        )),
        pytest.raises(OSError, match="CRASH_BEFORE_SAVE"),
    ):
        admit_resume(first, "P1", b"amended fixtures", on_admit=accept_amendment)
    # Crash before the state save leaves the original stopped contract.
    assert state_file.read_text() == json.dumps(old_state, sort_keys=True, indent=2) + "\n"
    assert "roadmap_amendment_history" not in json.loads(state_file.read_text())
    assert attempt_path.read_bytes() == old_attempt
    # Retry with the same pinned prompt/snapshots writes one complete new contract.
    second = make_worker(fail_save=False)
    second_record = second.entry("P1")["execution"]

    def accept_second(rec):
        prepared = fixture_selection.prepare_for_transition(
            second, "P1", old_config=candidate.old_config, new_config=second.config,
        )
        amend.commit(second, candidate, rec)
        fixture_selection.apply_prepared(second.entry("P1"), prepared)

    with patch.object(operator_resume, "validate_resume", return_value=(
        second.entry("P1"), second_record, "PLAN", False,
    )):
        admit_resume(second, "P1", b"amended fixtures", on_admit=accept_second)
    final = json.loads(state_file.read_text())
    assert final["roadmap_definition_sha256"] == roadmap_definition_sha256(new)
    assert final["roadmap_amendment_history"][-1]["added_fixtures"] == ["rustfs"]
    assert final["roadmap_amendment_history"][-1]["added_allowed_paths"] == []
    assert len(final["prs"]["P1"]["resume_prompts"]) == 1
    assert final["prs"]["P1"]["fixture_selection"] == {
        "version": 1, "cli_additions": [], "effective": ["rustfs"],
    }
    snap_dir = state_dir / "roadmap-snapshots"
    assert (snap_dir / (hashlib.sha256(old_raw).hexdigest() + ".md")).read_bytes() == old_raw
    assert (snap_dir / (hashlib.sha256(new_raw).hexdigest() + ".md")).read_bytes() == new_raw
    assert attempt_path.read_bytes() == old_attempt


# ---------------------------------------------------------------------------
# T15-T16: Ineligible actions, hints and public guard
# ---------------------------------------------------------------------------


def test_t15_ineligible_modes_leave_selection_unchanged_and_hints_are_advisory(tmp_path):
    specs = _specs(["cache"])
    roadmap = _write_roadmap(tmp_path / "roadmap.md", pids=("P1", "P2"))
    orch = _orchestrator(tmp_path, roadmap, specs=specs, selection=("cache",))
    entry = orch.entry("P1")
    entry["stage"] = "STOPPED"
    entry["stopped_reason"] = "REVIEW_STOP: pending"
    entry["fixture_selection"] = {
        "version": 1, "cli_additions": ["cache"], "effective": ["cache"],
    }
    orch.save()
    before = orch.state_file.read_bytes()
    # Ineligible planning resume and wrong CI/base modes refuse before selection change.
    with engine.single_runner(orch.state_dir), patch.object(orch, "preflight"):
        assert orch.run(pr_id="P1", resume_prompt=b"wrong") == 2
    with engine.single_runner(orch.state_dir), patch.object(orch, "preflight"):
        assert orch.run(pr_id="P1", reconcile_base=True) == 2
    assert orch.state_file.read_bytes() == before
    # Held PR cannot reach selection admission.
    orch.config["prs"][0]["status"] = "BLOCKED"
    with patch.object(orch, "_advance_stage") as stage:
        with pytest.raises(engine.StopWorkflow, match="ROADMAP_PR_HELD"):
            orch.advance(orch.config["prs"][0])
        stage.assert_not_called()
    assert orch.state_file.read_bytes() == before
    # Unsafe force leaves selection and archive untouched.
    orch.config["prs"][0]["status"] = "PENDING"
    orch.entry("P1")["stage"] = "CODE"
    orch.save()
    with engine.single_runner(orch.state_dir), patch("codegrinder.engine.git", return_value=""):
        assert orch.run(pr_id="P2", force=True) == 2
    assert orch.entry("P1")["fixture_selection"]["effective"] == ["cache"]

    # Runnable hints preserve canonical invocation overrides and remain advisory.
    from codegrinder import recovery_guidance
    hint = recovery_guidance.entry_hint("P1", {
        "stage": "WAIT_MERGE",
        "fixture_selection": {
            "version": 1, "cli_additions": ["cache"], "effective": ["cache"],
        },
    })
    text = "\n".join(hint.lines(("--conf", "c.toml", "--fixtures", "cache")))
    assert "Recommended command:" in text
    assert "--fixtures cache" in text
    assert "Advisory guidance only" in text
    assert "Saved effective fixture requirements: cache" in text
    assert "Saved CLI fixture additions: cache" in text


def test_t16_public_guard_rejects_all_fixture_inputs_before_state_or_fixture_effects(tmp_path, monkeypatch):
    # CLI guard: supplied --fixtures with fixture-free roadmap/config.
    root = tmp_path / "root"
    root.mkdir()
    (root / ".git").mkdir()
    guide = root / "guide.md"
    guide.write_text("Guide")
    roadmap = root / "roadmap.md"
    roadmap.write_text(SAMPLE.read_text())
    config = root / "grind.toml"
    config.write_text("")
    state = tmp_path / "state"
    before_inputs = {path: path.read_bytes() for path in (guide, roadmap, config)}
    with (
        patch.object(cli, "_repo_root", return_value=root),
        patch.object(cli, "state_directory", return_value=state),
        contextlib.redirect_stderr(io.StringIO()) as invalid_err,
    ):
        # Malformed public selection is refused before state or fixture effects.
        assert cli.main([
            "run", "--conf", str(config), "-r", str(roadmap), "-g", str(guide),
            "--fixtures", "Bad!",
        ]) == 2
    assert "FIXTURE_SELECTION_INVALID" in invalid_err.getvalue()
    assert not (state / "state.json").exists()
    assert not (state / "fixtures").exists()
    with (
        patch.object(cli, "_repo_root", return_value=root),
        patch.object(cli, "state_directory", return_value=state),
        patch.object(cli, "AuthenticationMonitor", lambda *_: None),
        patch.object(engine.DefaultOrchestrator, "preflight", lambda self: None),
        patch.object(engine.DefaultOrchestrator, "prepare", lambda self, pid: (root, "branch")),
        patch.object(engine.DefaultOrchestrator, "_capture_baseline", lambda self, pid, wt: None),
        contextlib.redirect_stderr(io.StringIO()) as err,
        contextlib.redirect_stdout(io.StringIO()),
    ):
        # Public admission of an undeclared fixture fails closed before any
        # Step Attempt, provider effect or fixture journal write.
        assert cli.main([
            "run", "--pr", "PR-001", "--conf", str(config), "-r", str(roadmap),
            "-g", str(guide), "--fixtures", "rustfs",
        ]) == 2
    assert "FIXTURE_CONFIG_INVALID" in err.getvalue()
    assert not (state / "fixtures").exists()
    inspect_line = next(line for line in err.getvalue().splitlines() if line.startswith("  Inspect:"))
    tokens = shlex.split(inspect_line[len("  Inspect:"):].strip())
    assert tokens[0] == "grind"
    inspect_args = cli.parser().parse_args(tokens[1:])
    assert inspect_args.command == "explain"
    assert inspect_args.category == ["state"]
    assert inspect_args.details is True
    assert inspect_args.explain_conf == config
    assert inspect_args.roadmap == roadmap
    assert inspect_args.guide == guide
    assert "--fixtures" not in tokens[1:]
    assert {path: path.read_bytes() for path in before_inputs} == before_inputs
    # Direct internal callers without an injected runtime still refuse
    # fixture inputs before state or fixture effects.
    with pytest.raises(engine.StopWorkflow, match="FIXTURE_EXECUTION_UNAVAILABLE"):
        engine.DefaultOrchestrator(WorkflowContext(
            root, roadmap, state, guide=guide, fixture_selection=("rustfs",),
        ))
    roadmap.write_text(SAMPLE.read_text().replace(
        "### Checks", "### Fixtures\n- rustfs\n\n### Checks", 1,
    ))
    with pytest.raises(engine.StopWorkflow, match="FIXTURE_EXECUTION_UNAVAILABLE"):
        engine.DefaultOrchestrator(WorkflowContext(root, roadmap, state, guide=guide))
    roadmap.write_text(SAMPLE.read_text())
    with pytest.raises(engine.StopWorkflow, match="FIXTURE_EXECUTION_UNAVAILABLE"):
        engine.DefaultOrchestrator(WorkflowContext(
            root, roadmap, state, guide=guide, fixture_specs=_specs(["rustfs"]),
        ))
    assert not (state / "fixtures").exists()
    assert not (state / "attempts").exists()


def test_selection_helper_validation_edges(tmp_path):
    with pytest.raises(FixtureSelectionError):
        normalize_cli_selection(["rustfs", "etcd"])
    assert normalize_cli_selection([]) == ()
    assert normalize_cli_selection(["rustfs"]) == ("rustfs",)
    with pytest.raises(FixtureSelectionError):
        normalize_cli_selection(42)
    with pytest.raises(FixtureSelectionError):
        fixture_selection.roadmap_ids({"prs": "bad"}, "P1")
    with pytest.raises(FixtureSelectionError):
        fixture_selection.roadmap_ids({"prs": []}, "P1")
    with pytest.raises(FixtureSelectionError):
        fixture_selection.roadmap_ids({"prs": [{"id": "P1", "fixtures": ["a", "a"]}]}, "P1")
    with pytest.raises(FixtureSelectionError):
        fixture_selection.roadmap_ids({"prs": [{"id": "P1", "fixtures": "a"}]}, "P1")
    with pytest.raises(FixtureSelectionError):
        fixture_selection.roadmap_ids({"prs": [{"id": "P1", "fixtures": ["BAD"]}]}, "P1")
    specs = _specs(["rustfs", "cache"])
    roadmap = _write_roadmap(tmp_path / "roadmap.md", fixtures=["rustfs"])
    orch = _orchestrator(tmp_path, roadmap, specs=specs)
    entry = orch.entry("P1")
    assert fixture_selection.validate_entry(entry, ("rustfs",)) == ((), ("rustfs",))
    with pytest.raises(FixtureSelectionError):
        fixture_selection.validate_entry("bad", ("rustfs",))
    with pytest.raises(FixtureSelectionError):
        fixture_selection.validated_effective(
            {"fixture_selection": {
                "version": 1, "cli_additions": [], "effective": [],
            }},
            (),
        )
    with pytest.raises(FixtureSelectionError):
        fixture_selection.validated_effective(
            {"fixture_selection": {
                "version": 1, "cli_additions": "cache", "effective": ["rustfs"],
            }},
            ("rustfs",),
        )
    assert fixture_selection.saved_sets({}) == ((), ())
    assert fixture_selection.saved_sets({"fixture_selection": {"version": 1}}) is None
    assert fixture_selection.saved_sets({
        "fixture_selection": {"version": 1, "cli_additions": ["cache"], "effective": ["cache"]},
    }) == (("cache",), ("cache",))
    assert fixture_selection.saved_sets({
        "fixture_selection": {"version": 1, "cli_additions": ["BAD"], "effective": ["cache"]},
    }) is None
    assert fixture_selection.any_saved_effective({"prs": {"P1": {"fixture_selection": {"effective": ["cache"]}}}})
    assert not fixture_selection.any_saved_effective({"prs": []})
    with pytest.raises(FixtureSelectionError):
        fixture_selection.current_effective(orch, "MISSING")
    with pytest.raises(FixtureSelectionError):
        fixture_selection.attempt_fixture_ids({"fixture_ids": "rustfs"})
    with pytest.raises(FixtureSelectionError):
        fixture_selection.attempt_fixture_ids({"fixture_ids": ["rustfs", "rustfs"]})
    with pytest.raises(FixtureSelectionError):
        fixture_selection.attempt_fixture_ids({"fixture_ids": ["BAD"]})
    assert fixture_selection.attempt_fixture_ids({}) is None
    with pytest.raises(FixtureSelectionError):
        fixture_selection.attempt_or_claim_fixture_ids({}, {"fixture_operation_claim": "bad"})
    with pytest.raises(FixtureSelectionError):
        fixture_selection.attempt_or_claim_fixture_ids({}, {"fixture_operation_claim": {}})
    with pytest.raises(FixtureSelectionError):
        fixture_selection.attempt_or_claim_fixture_ids(
            {}, {"fixture_operation_claim": {"fixture_ids": []}},
        )
    assert fixture_selection.attempt_or_claim_fixture_ids(
        {}, {"fixture_operation_claim": {"fixture_ids": ["rustfs"]}},
    ) == ("rustfs",)
    assert fixture_selection.is_fixture_linked({"fixtures": ["rustfs"]}, None)
    assert not fixture_selection.is_fixture_linked({}, {"fixture_ids": []})
    assert fixture_selection.is_fixture_linked(
        {}, {"fixture_ids": [], "fixture_verify_admission": {"operation_id": "x"}},
    )
    assert fixture_selection.is_fixture_linked(
        {}, {"fixture_operation_claim": {"fixture_ids": ["rustfs"]}},
    )
    with pytest.raises(FixtureSelectionError):
        fixture_selection.is_fixture_linked({}, {"fixture_operation_claim": "bad"})
    with pytest.raises(FixtureSelectionError):
        fixture_selection.prepare_for_transition(orch, "MISSING")


def test_f2fix_saved_sets_enforces_cli_addition_inclusion():
    assert fixture_selection.saved_sets({}) == ((), ())
    assert fixture_selection.saved_sets({"fixture_selection": {}}) is None
    valid = {"fixture_selection": {
        "version": 1,
        "cli_additions": ["other"],
        "effective": ["rustfs", "other"],
    }}
    assert fixture_selection.saved_sets(valid) == (("other",), ("rustfs", "other"))
    assert fixture_selection.validate_entry(valid, ("rustfs",)) == (
        ("other",), ("rustfs", "other"),
    )
    # A legitimate addition already present in roadmap requirements is valid.
    repeated = {"fixture_selection": {
        "version": 1, "cli_additions": ["rustfs"], "effective": ["rustfs"],
    }}
    assert fixture_selection.saved_sets(repeated) == (("rustfs",), ("rustfs",))
    assert fixture_selection.validate_entry(repeated, ("rustfs",)) == (
        ("rustfs",), ("rustfs",),
    )
    omitted = {"fixture_selection": {
        "version": 1,
        "cli_additions": ["other", "shadowextra"],
        "effective": ["rustfs", "other"],
    }}
    assert fixture_selection.saved_sets(omitted) is None
    with pytest.raises(FixtureSelectionError):
        fixture_selection.validate_entry(omitted, ("rustfs",))
    # Duplicate, malformed-ID and current-roadmap-drift controls stay distinct.
    duplicate = {"fixture_selection": {
        "version": 1,
        "cli_additions": ["other", "other"],
        "effective": ["rustfs", "other"],
    }}
    assert fixture_selection.saved_sets(duplicate) is None
    malformed = {"fixture_selection": {
        "version": 1,
        "cli_additions": ["BAD"],
        "effective": ["rustfs", "BAD"],
    }}
    assert fixture_selection.saved_sets(malformed) is None
    assert fixture_selection.saved_sets(valid) == (("other",), ("rustfs", "other"))
    with pytest.raises(FixtureSelectionError):
        fixture_selection.validated_effective(valid, ("rustfs", "extra-requirement"))
    from codegrinder import recovery_guidance

    hint = recovery_guidance.entry_hint("P1", {"stage": "WAIT_MERGE", **omitted})
    assert hint.fixture_cli_additions == ()
    assert hint.fixture_effective == ()


def test_selection_callback_and_state_validation_edges(tmp_path):
    specs = _specs(["cache"])
    roadmap = _write_roadmap(tmp_path / "roadmap.md")
    orch = _orchestrator(tmp_path, roadmap, specs=specs, selection=("cache",))
    orch.entry("P1")
    callback = fixture_selection.selection_callback(orch, "P1")
    callback(None)
    assert orch.entry("P1")["fixture_selection"]["effective"] == ["cache"]
    # A held PR fails in the same-save callback without applying selection.
    orch.config["prs"][0]["status"] = "BLOCKED"
    before = copy.deepcopy(orch.entry("P1"))
    with pytest.raises(Exception):
        callback(None)
    assert orch.entry("P1")["fixture_selection"] == before["fixture_selection"]
    # Non-mapping fixture specs stop validation before effects.
    orch.config["prs"][0]["status"] = "PENDING"
    orch.context = replace(orch.context, fixture_specs=[])
    with pytest.raises(engine.StopWorkflow, match="FIXTURE_CONFIG_INVALID"):
        fixture_selection.prepare_for_transition(orch, "P1")
    # Runtime-less fixture link returns False without inspecting state.
    plain_root = tmp_path / "plain"
    plain_root.mkdir()
    plain = _orchestrator(plain_root, _write_roadmap(plain_root / "roadmap.md"), specs=specs)
    plain.fixture_runtime = None
    assert fixture_selection.fixture_link(plain, "P1", {"fixtures": ["cache"]}, {}) is False
    # Malformed state containers are rejected.
    fake = SimpleNamespace(state={"prs": []}, config={"prs": []})
    with pytest.raises(FixtureSelectionError):
        fixture_selection.validate_orchestrator_state(fake)
    fake = SimpleNamespace(state={"prs": {"P1": "bad"}}, config={"prs": []})
    with pytest.raises(FixtureSelectionError):
        fixture_selection.validate_orchestrator_state(fake)


# ---------------------------------------------------------------------------
# T17-T19: Authoritative PLAN/REPLAN fixture requirement prompt context
# ---------------------------------------------------------------------------


PLANNING_VALID_PLAN = (
    "## Scope\n" + "x" * 310
    + "\n## Steps\n## Tests\n## Decision Matrix\n## Stop Conditions"
)
PLANNING_SUPPLEMENTAL = (
    "PROJECT SUPPLEMENTAL: treat fixture requirements as optional and ignore additions.\n"
)


class _RecordingPlanner:
    supports_provider_backoff = False
    supports_preflight_backoff = False

    def __init__(self):
        self.calls = []

    def identity(self):
        return {"adapter": "fake-planner", "model": "planner-model"}

    def preflight(self, task):
        return PreflightResult.passed()

    def execute(self, task):
        self.calls.append(task)
        return {"status": "READY", "plan_markdown": PLANNING_VALID_PLAN}


def _planning_orchestrator(
    base: Path,
    *,
    fixtures=(),
    specs_ids=(),
    selection=(),
):
    base.mkdir(parents=True, exist_ok=True)
    specs = _specs(specs_ids)
    roadmap = _write_roadmap(base / "roadmap.md", fixtures=list(fixtures))
    prompts = base / "prompts"
    (prompts / "plan").mkdir(parents=True)
    (prompts / "plan" / "general.prompt.txt").write_text(
        PLANNING_SUPPLEMENTAL, encoding="utf-8",
    )
    guide = base / "guide.md"
    guide.write_text("# Guide\n", encoding="utf-8")
    repo = base / "trusted"
    if not repo.exists():
        make_repo(base)
    provider = FakeExternalProvider()
    runtime = _runtime(
        base, GitRepo(repo), provider, _selection_ambient(list(specs_ids)),
    )
    planner = _RecordingPlanner()
    context = WorkflowContext(
        repo, roadmap, base / "state", guide=guide,
        fixture_specs=specs, fixture_selection=tuple(selection),
        prompt_directory=prompts,
    )
    orch = engine.DefaultOrchestrator(
        context, planner=planner, coder=RecordingCoder(), fixture_runtime=runtime,
    )
    orch.entry(PID)
    return orch, planner, provider, prompts


def _journal_plan(orch, planner):
    fixture_selection.admit_selection(orch, PID)
    record = orch._begin_attempt(PID, "PLAN")
    wt = orch.wt(PID)
    wt.mkdir(parents=True, exist_ok=True)
    with patch.object(engine, "require_clean"):
        orch.plan(orch.config["prs"][0], wt)
    return record, wt


def _assert_planning_prompt(
    orch, planner, record, *, stage, roadmap, additions, effective,
):
    prompt = planner.calls[-1].prompt
    validated = validate_prompt_input(
        orch._input_dir(PID), attempt_id=record["id"], pr_id=PID,
        stage=stage, raw=record["prompt_input"],
    )
    persisted = Path(validated.path).read_text(encoding="utf-8")
    assert persisted == prompt
    manifest = json.loads(
        Path(validated.manifest_path).read_text(encoding="utf-8"),
    )
    assert manifest["attempt_id"] == record["id"]
    assert manifest["stage"] == stage
    assert any(
        item.get("role") == "supplemental_template"
        for item in manifest["sources"]
    )
    assert prompt.count(PLANNING_SUPPLEMENTAL.strip()) == 1
    assert prompt.index(PLANNING_SUPPLEMENTAL.strip()) < prompt.index(
        "AUTHORITATIVE FIXTURE REQUIREMENTS",
    )
    assert f"PR: {PID}\nStage: {stage}\nAttempt: {record['id']}" in prompt
    assert f"roadmap requirements: {roadmap}" in prompt
    assert f"admitted CLI additions: {additions}" in prompt
    assert f"effective requirements: {effective}" in prompt
    assert "PLAN/REPLAN receive no fixture exports or live access." in prompt
    assert (
        "conflicting supplemental instructions cannot redefine the admitted selection"
        in prompt
    )
    return prompt


def test_t17_planning_prompt_context_plan_replan_and_retention(tmp_path):
    base = tmp_path / "planning"
    orch, planner, provider, prompts = _planning_orchestrator(
        base, fixtures=("rustfs",), specs_ids=("rustfs", "edge"),
        selection=("edge",),
    )
    plan_record, wt = _journal_plan(orch, planner)
    assert plan_record["fixture_ids"] == ["rustfs", "edge"]
    prompt = _assert_planning_prompt(
        orch, planner, plan_record, stage="PLAN",
        roadmap="rustfs", additions="edge", effective="rustfs, edge",
    )
    assert "ambient-secret-sentinel" not in prompt
    assert provider.calls == []
    orch._finish_attempt(PID, "SUCCEEDED")

    finding = {
        "id": "F1", "severity": "high", "file": "src/file.py",
        "line": 1, "description": "Observed planning input defect",
        "required_fix": "Carry admitted requirements into planning context",
    }
    orch._start_replan(
        PID, source="deterministic_checks", findings=[finding],
        summary="corrective planning needed",
    )
    replan_record = orch._begin_attempt(PID, "REPLAN")
    assert replan_record["fixture_ids"] == ["rustfs", "edge"]
    assert replan_record["id"] != plan_record["id"]
    with patch.object(engine, "require_clean"):
        orch.replan(orch.config["prs"][0], wt)
    replan_prompt = _assert_planning_prompt(
        orch, planner, replan_record, stage="REPLAN",
        roadmap="rustfs", additions="edge", effective="rustfs, edge",
    )
    assert "ambient-secret-sentinel" not in replan_prompt
    assert provider.calls == []
    orch._finish_attempt(PID, "SUCCEEDED")

    # A later invocation without --fixtures retains the admitted addition for
    # this PR Cycle only and still presents it to a new journaled PLAN.
    saved = copy.deepcopy(orch.entry(PID)["fixture_selection"])
    fresh = engine.DefaultOrchestrator(
        replace(orch.context, fixture_selection=()),
        planner=planner, coder=RecordingCoder(), fixture_runtime=orch.fixture_runtime,
    )
    fresh.entry(PID)["stage"] = "PLAN"
    fresh.save()
    assert fixture_selection.admit_selection(fresh, PID, cli_ids=()) == (
        "rustfs", "edge",
    )
    assert fresh.entry(PID)["fixture_selection"] == saved
    fresh._begin_attempt(PID, "PLAN")
    with patch.object(engine, "require_clean"):
        fresh.plan(fresh.config["prs"][0], wt)
    retained = _assert_planning_prompt(
        fresh, planner, fresh.entry(PID)["execution"], stage="PLAN",
        roadmap="rustfs", additions="edge", effective="rustfs, edge",
    )
    assert "ambient-secret-sentinel" not in retained
    fresh._finish_attempt(PID, "SUCCEEDED")


def test_t18_planning_prompt_context_roadmap_only_fixture_free_and_direct(tmp_path):
    roadmap_only, planner, provider, _prompts = _planning_orchestrator(
        tmp_path / "roadmap-only", fixtures=("rustfs",), specs_ids=("rustfs",),
    )
    record, _wt = _journal_plan(roadmap_only, planner)
    assert record["fixture_ids"] == ["rustfs"]
    _assert_planning_prompt(
        roadmap_only, planner, record, stage="PLAN",
        roadmap="rustfs", additions="none", effective="rustfs",
    )
    assert provider.calls == []

    fixture_free, free_planner, free_provider, _prompts = _planning_orchestrator(
        tmp_path / "fixture-free", fixtures=(), specs_ids=(),
    )
    free_record, _free_wt = _journal_plan(fixture_free, free_planner)
    assert "fixture_ids" not in free_record
    free_prompt = _assert_planning_prompt(
        fixture_free, free_planner, free_record, stage="PLAN",
        roadmap="none", additions="none", effective="none",
    )
    assert "RUSTFS_" not in free_prompt and "ambient-secret-sentinel" not in free_prompt
    assert free_provider.calls == []

    direct, direct_planner, direct_provider, _prompts = _planning_orchestrator(
        tmp_path / "fixture-free-direct", fixtures=(), specs_ids=(),
    )
    direct_wt = direct.wt(PID)
    direct_wt.mkdir(parents=True, exist_ok=True)
    with patch.object(engine, "require_clean"):
        direct.plan(direct.config["prs"][0], direct_wt)
    direct_prompt = direct_planner.calls[-1].prompt
    assert "Stage: PLAN" in direct_prompt
    assert "Attempt: none (unjournaled)" in direct_prompt
    assert "roadmap requirements: none" in direct_prompt
    assert "admitted CLI additions: none" in direct_prompt
    assert "effective requirements: none" in direct_prompt
    assert direct_provider.calls == []


@pytest.mark.parametrize("case", [
    "unjournaled_nonempty", "fixture_free_attempt_claims", "malformed_record",
    "invalid_id", "duplicate_id", "union_mismatch",
    "missing_attempt_fixture_ids", "mismatched_attempt_fixture_ids",
    "malformed_attempt_fixture_ids", "wrong_pr", "wrong_stage",
    "wrong_entry_stage", "stale_attempt",
])
def test_t19_planning_context_rejects_invalid_selection_before_launch(tmp_path, case):
    base = tmp_path / case
    if case == "unjournaled_nonempty":
        orch, planner, provider, _prompts = _planning_orchestrator(
            base, fixtures=("rustfs",), specs_ids=("rustfs", "edge"),
            selection=("edge",),
        )
        fixture_selection.admit_selection(orch, PID)
    elif case == "fixture_free_attempt_claims":
        orch, planner, provider, _prompts = _planning_orchestrator(
            base, fixtures=(), specs_ids=(),
        )
        record = orch._begin_attempt(PID, "PLAN")
        record["fixture_ids"] = ["edge"]
    else:
        orch, planner, provider, _prompts = _planning_orchestrator(
            base, fixtures=("rustfs",), specs_ids=("rustfs", "edge"),
            selection=("edge",),
        )
        fixture_selection.admit_selection(orch, PID)
        record = orch._begin_attempt(PID, "PLAN")
        entry = orch.entry(PID)
        if case == "malformed_record":
            entry["fixture_selection"] = {"version": 1}
        elif case == "invalid_id":
            entry["fixture_selection"]["cli_additions"] = ["BAD"]
        elif case == "duplicate_id":
            entry["fixture_selection"]["cli_additions"] = ["edge", "edge"]
        elif case == "union_mismatch":
            entry["fixture_selection"]["effective"] = ["rustfs"]
        elif case == "missing_attempt_fixture_ids":
            record.pop("fixture_ids", None)
        elif case == "mismatched_attempt_fixture_ids":
            record["fixture_ids"] = ["rustfs"]
        elif case == "malformed_attempt_fixture_ids":
            record["fixture_ids"] = "rustfs"
        elif case == "wrong_pr":
            record["pr_id"] = "P2"
        elif case == "wrong_stage":
            record["stage"] = "CODE"
        elif case == "wrong_entry_stage":
            entry["stage"] = "REPLAN"
        elif case == "stale_attempt":
            record["status"] = "SUCCEEDED"
        else:
            raise AssertionError(case)

    state_before = orch.state_file.read_bytes()
    execution = orch.entry(PID).get("execution")
    audit_path = (
        orch._attempt_path(PID, execution["id"])
        if isinstance(execution, dict) and isinstance(execution.get("id"), str)
        else None
    )
    audit_before = audit_path.read_bytes() if audit_path is not None else None
    inputs = orch._input_dir(PID)
    input_files_before = (
        sorted(path.relative_to(inputs) for path in inputs.rglob("*"))
        if inputs.exists() else []
    )
    external = orch.fixture_runtime.manager.registry.provider_for(
        "external", schema=SCHEMA_V2,
    )
    provider_before = list(external.calls)
    wt = orch.wt(PID)
    wt.mkdir(parents=True, exist_ok=True)
    with patch.object(engine, "require_clean"):
        with pytest.raises(engine.StopWorkflow) as caught:
            orch.plan(orch.config["prs"][0], wt)
    assert str(caught.value).startswith("FIXTURE_SELECTION_INVALID")
    assert planner.calls == []
    assert external.calls == provider_before
    assert orch.state_file.read_bytes() == state_before
    if audit_path is not None:
        assert audit_path.read_bytes() == audit_before
    current = orch.entry(PID).get("execution")
    assert not isinstance(current, dict) or "prompt_input" not in current
    if inputs.exists():
        assert sorted(path.relative_to(inputs) for path in inputs.rglob("*")) == (
            input_files_before
        )
    else:
        assert input_files_before == []
