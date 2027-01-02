"""Focused deterministic tests for durable attempt observations.

Collectors are replaced by fast, real-validator-compatible wrappers unless a
case explicitly exercises the real collector.  Engine, recovery, fixture
manager, worker, journals and child processes remain production code.
"""
from __future__ import annotations

import json
import os
import stat
import threading
import time
from pathlib import Path

import pytest

from codegrinder import (
    attempt_observation,
    check_artifacts,
    engine,
    fixture_lifecycle,
    podman_audit,
    resource_audit,
    verify_runner,
)
from codegrinder.fixture_lifecycle import FixturePhase, FixtureStore
from codegrinder.recovery_runner import RecoveryCoordinator

from fixture_podman_support import make_repo
from test_fixture_coding import FakeExternalProvider, HealthServer, RecordingCoder, _ambient, _runtime, _spec
from test_fixture_verify import _orchestrator, _patch_scope, _py, _verify


PLAN = (
    "## Scope\n" + ("Verified observation implementation design. " * 12)
    + "\n## Steps\n## Tests\n## Decision Matrix\n## Stop Conditions\n"
)


@pytest.fixture
def fast_collectors(monkeypatch):
    calls: list[tuple[str, object]] = []
    real_linux = resource_audit.collect_linux_processes

    def linux(targets):
        observation = real_linux(targets)
        calls.append(("linux", json.loads(json.dumps(observation["targets"]))))
        return observation

    def podman(linux_observation):
        observation = podman_audit.collect_podman_observation(
            linux_observation, executable_resolver=lambda _name: None,
        )
        calls.append(("podman", observation["runtime"]))
        return observation

    monkeypatch.setattr(attempt_observation, "collect_linux_processes", linux)
    monkeypatch.setattr(attempt_observation, "collect_podman_observation", podman)
    return calls


def _seed_planned(orchestrator, stage: str) -> None:
    pid = "P1"
    orchestrator._begin_attempt(pid, "PLAN")
    orchestrator._admit_agent_attempt(pid, "plan")
    orchestrator._persist_handoff(pid, "plan.md", (PLAN + "\n").encode("utf-8"))
    entry = orchestrator.entry(pid)
    entry["active_plan"] = "plan.md"
    if stage == "CODE_FIXUP":
        entry["fixups"] = 1
        orchestrator._persist_handoff(
            pid, "plan-fixup-1.md", (PLAN + "\n").encode("utf-8"),
        )
        orchestrator._persist_handoff(
            pid, "feedback-1.json", b'{"findings":[]}\n',
        )
        entry["active_plan"] = "plan-fixup-1.md"
    orchestrator._record_step_result(pid, stage="PLAN", outcome="POSITIVE", verdict="READY")
    orchestrator.transition(pid, stage, "test")
    orchestrator._finish_attempt(pid, "SUCCEEDED")


def _state_text(state_dir: Path) -> str:
    parts = []
    for path in state_dir.rglob("*"):
        if path.is_file():
            try:
                parts.append(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeError):
                continue
    return "\n".join(parts)


def _assert_private_tree(state_dir: Path, pr_id: str, attempt_id: str) -> Path:
    directory = state_dir / "attempt-observations" / pr_id / attempt_id
    for component in (
        state_dir / "attempt-observations",
        state_dir / "attempt-observations" / pr_id,
        directory,
    ):
        info = component.lstat()
        assert stat.S_ISDIR(info.st_mode)
        assert stat.S_IMODE(info.st_mode) == 0o700
        assert info.st_uid == os.getuid()
    for path in directory.iterdir():
        info = path.lstat()
        assert stat.S_ISREG(info.st_mode)
        assert stat.S_IMODE(info.st_mode) == 0o600
        assert info.st_nlink == 1
        assert info.st_uid == os.getuid()
    return directory


def _fixture_free_advance_case(tmp_path, monkeypatch, stage: str = "CODE"):
    _patch_scope(monkeypatch)
    repo = make_repo(tmp_path)
    coder = RecordingCoder()
    orchestrator = _orchestrator(
        tmp_path, repo, _spec(), None, coder,
        checks=[_py("print('ok')")], fixtures=False,
    )
    _seed_planned(orchestrator, stage)
    events: list[str] = []
    original_execute = coder.execute

    def execute(task):
        events.append("execute")
        record = orchestrator.entry("P1")["execution"]
        marker = record["attempt_observation"]
        assert marker["baseline"]["size_bytes"] > 0
        assert (orchestrator.state_dir / "attempt-observations" / "P1" /
                record["id"] / "attempt-baseline.json").is_file()
        return original_execute(task)

    monkeypatch.setattr(coder, "execute", execute)
    monkeypatch.setattr(orchestrator, "prepare", lambda pid: (repo.root, "prflow/P1"))
    return orchestrator, coder, repo, events


def test_t1_code_and_fixup_advance_pin_baselines_and_isolate_attempts(
    tmp_path, monkeypatch, fast_collectors,
):
    for stage in ("CODE", "CODE_FIXUP"):
        case = tmp_path / stage
        case.mkdir()
        orchestrator, coder, repo, events = _fixture_free_advance_case(
            case, monkeypatch, stage,
        )
        with engine.single_runner(orchestrator.state_dir):
            orchestrator.advance(orchestrator.config["prs"][0])
        record = orchestrator.entry("P1")["execution"]
        attempt_id = record["id"]
        directory = _assert_private_tree(orchestrator.state_dir, "P1", attempt_id)
        assert events == ["execute"]
        assert record["status"] == "SUCCEEDED"
        marker = attempt_observation.validate_marker(
            record["attempt_observation"], state_dir=orchestrator.state_dir,
            pr_id="P1", stage=record["stage"], attempt_id=attempt_id,
        )
        assert marker["workflow_digest"] == attempt_observation.workflow_digest(
            orchestrator.state_dir,
        )
        assert len(marker["nonce"]) == 32
        baseline, baseline_pin = attempt_observation.read_snapshot(
            orchestrator.state_dir,
            attempt_observation.identity_from_marker(
                orchestrator.state_dir, record["attempt_observation"],
                pr_id="P1", stage=record["stage"], attempt_id=attempt_id,
            ),
            "attempt-baseline.json",
        )
        assert baseline["phase"] == "BASELINE"
        assert marker["baseline"] == baseline_pin
        assert baseline["visibility"] == "PRIVATE"
        final, final_pin = attempt_observation.read_snapshot(
            orchestrator.state_dir,
            attempt_observation.identity_from_marker(
                orchestrator.state_dir, record["attempt_observation"],
                pr_id="P1", stage=record["stage"], attempt_id=attempt_id,
            ),
            "attempt-final.json",
        )
        assert final["phase"] == "FINAL"
        comparison, _comparison_pin = attempt_observation.read_comparison(
            orchestrator.state_dir,
            attempt_observation.identity_from_marker(
                orchestrator.state_dir, record["attempt_observation"],
                pr_id="P1", stage=record["stage"], attempt_id=attempt_id,
            ),
            "attempt-comparison.json", baseline, baseline_pin, final, final_pin,
        )
        assert comparison["phase"] == "COMPARISON"
        assert "linux_comparison" in comparison and "podman_comparison" in comparison
        assert str(orchestrator.state_dir) not in "\n".join(
            path.read_text(encoding="utf-8") for path in directory.iterdir()
        )
        # A second attempt has a distinct identity directory and nonce.
        orchestrator._begin_attempt("P1", stage)
        second = orchestrator.entry("P1")["execution"]
        assert second["id"] != attempt_id
        assert second["attempt_observation"]["nonce"] != marker["nonce"]
        assert (
            orchestrator.state_dir / "attempt-observations" / "P1" / second["id"]
        ) != directory


def test_t4_baseline_persistence_failure_stops_before_launch(
    tmp_path, monkeypatch, fast_collectors,
):
    _patch_scope(monkeypatch)
    repo = make_repo(tmp_path)
    coder = RecordingCoder()
    orchestrator = _orchestrator(
        tmp_path, repo, _spec(), None, coder,
        checks=[_py("print('ok')")], fixtures=False,
    )
    _seed_planned(orchestrator, "CODE")
    monkeypatch.setattr(orchestrator, "prepare", lambda pid: (repo.root, "prflow/P1"))
    original_save = orchestrator._save_attempt
    original_capture = attempt_observation.capture_and_write_snapshot
    state = {"armed": False}

    def capture_then_arm(*args, **kwargs):
        result = original_capture(*args, **kwargs)
        state["armed"] = True
        return result

    def fail_pin_once(pid):
        if state["armed"]:
            state["armed"] = False
            raise OSError("disk full")
        return original_save(pid)

    monkeypatch.setattr(
        attempt_observation, "capture_and_write_snapshot", capture_then_arm,
    )
    monkeypatch.setattr(orchestrator, "_save_attempt", fail_pin_once)
    with engine.single_runner(orchestrator.state_dir):
        with pytest.raises(engine.StepExecutionError, match="ATTEMPT_OBSERVATION_BASELINE_FAILED"):
            orchestrator.advance(orchestrator.config["prs"][0])
    assert coder.tasks == []
    record = orchestrator.entry("P1")["execution"]
    assert record["status"] == "FAILED"
    assert record["step_result"]["error_code"] == "ATTEMPT_OBSERVATION_BASELINE_FAILED"
    assert record["step_result"]["failure_category"] == "ENVIRONMENT"
    identity = attempt_observation.identity_from_marker(
        orchestrator.state_dir, record["attempt_observation"],
        pr_id="P1", stage="CODE", attempt_id=record["id"],
    )
    assert record["attempt_observation"]["baseline"] is None
    ok, _pin = attempt_observation.read_snapshot(
        orchestrator.state_dir, identity, "attempt-baseline.json",
    )
    assert ok is not None
    assert attempt_observation.read_comparison(
        orchestrator.state_dir, identity, "attempt-comparison.json", None, None, None, None,
    ) is None


def test_t2_fixture_free_verify_checks_capture_unmodified_classification(
    tmp_path, monkeypatch, fast_collectors,
):
    _patch_scope(monkeypatch)
    case = tmp_path / "verify"
    case.mkdir()
    seq = case / "seq"
    check_pass = _py(
        "import pathlib; p=pathlib.Path(" + repr(str(seq)) + "); "
        "p.write_text((p.read_text() if p.exists() else '')+'P')"
    )
    check_negative = _py(
        "import pathlib, sys; p=pathlib.Path(" + repr(str(seq)) + "); "
        "p.write_text((p.read_text() if p.exists() else '')+'N'); "
        "sys.stderr.write('AssertionError: expected\\n'); sys.exit(1)"
    )
    repo = make_repo(case)
    orchestrator = _orchestrator(
        case, repo, _spec(), None, RecordingCoder(),
        checks=[check_pass, check_negative], fixtures=False,
    )
    orchestrator.transition("P1", "VERIFY", "test")
    orchestrator._begin_attempt("P1", "VERIFY")
    orchestrator._capture_baseline("P1", repo.root)
    orchestrator._capture_attempt_observation_baseline("P1", repo.root)
    record = orchestrator.entry("P1")["execution"]
    attempt_id = record["id"]
    _verify(orchestrator, repo.root)
    assert seq.read_text() == "PN"
    assert orchestrator.entry("P1")["stage"] == "REPLAN"
    folder = orchestrator.artifact("P1") / f"verify-{attempt_id}"
    assert json.loads((folder / "check-0.json").read_text())["classification"] == "PASS"
    assert json.loads((folder / "check-1.json").read_text())["classification"] == "NEGATIVE"
    identity = attempt_observation.identity_from_marker(
        orchestrator.state_dir, record["attempt_observation"],
        pr_id="P1", stage="VERIFY", attempt_id=attempt_id,
    )
    _assert_private_tree(orchestrator.state_dir, "P1", attempt_id)
    for index in (0, 1):
        check_identity = attempt_observation.check_identity(identity, index)
        baseline, baseline_pin = attempt_observation.read_snapshot(
            orchestrator.state_dir, check_identity,
            attempt_observation.attempt_name("baseline", index),
        )
        assert baseline["check_index"] == index
        assert [target["kind"] for target in baseline["linux"]["targets"]] == [
            "CHECK_DIR", "WORKTREE",
        ] or {target["kind"] for target in baseline["linux"]["targets"]} == {
            "CHECK_DIR", "WORKTREE",
        }
        final, final_pin = attempt_observation.read_snapshot(
            orchestrator.state_dir, check_identity,
            attempt_observation.attempt_name("final", index),
        )
        comparison, _ = attempt_observation.read_comparison(
            orchestrator.state_dir, check_identity,
            attempt_observation.attempt_name("comparison", index),
            baseline, baseline_pin, final, final_pin,
        )
        assert comparison["check_index"] == index
    # An unlaunched check has no metadata or PASS receipt.
    assert not (folder / "check-2.json").exists()


def test_t7_fixture_free_verify_check_receives_its_own_artifact_directory(
    tmp_path, monkeypatch, fast_collectors,
):
    _patch_scope(monkeypatch)
    case = tmp_path / "verify-artifact"
    case.mkdir()
    outer = case / "outer-artifacts"
    outer.mkdir(mode=0o700)
    outer.chmod(0o700)
    observation = case / "check-observation.json"
    check = _py(
        "import json, os, pathlib; "
        f"pathlib.Path({str(observation)!r}).write_text(json.dumps("
        "{'artifact_dir': os.environ['CODEGRINDER_CHECK_ARTIFACT_DIR'], "
        "'ordinary': os.environ.get('CG_FIXTURE_FREE_AMBIENT')}))"
    )
    monkeypatch.setenv(check_artifacts.ENV, str(outer))
    monkeypatch.setenv("CG_FIXTURE_FREE_AMBIENT", "ordinary-ambient-value")
    repo = make_repo(case)
    orchestrator = _orchestrator(
        case, repo, _spec(), None, RecordingCoder(),
        checks=[check], fixtures=False,
    )
    orchestrator.transition("P1", "VERIFY", "test")
    orchestrator._begin_attempt("P1", "VERIFY")
    orchestrator._capture_baseline("P1", repo.root)
    orchestrator._capture_attempt_observation_baseline("P1", repo.root)
    record = orchestrator.entry("P1")["execution"]
    attempt_id = record["id"]
    _verify(orchestrator, repo.root)
    assert orchestrator.entry("P1")["stage"] == "PUBLISH"
    folder = orchestrator.artifact("P1") / f"verify-{attempt_id}"
    expected = folder / "check-0-artifacts"
    observed = json.loads(observation.read_text(encoding="utf-8"))
    assert observed == {
        "artifact_dir": str(expected),
        "ordinary": "ordinary-ambient-value",
    }
    assert observed["artifact_dir"] != str(outer)
    assert expected.is_dir()
    assert expected.stat().st_mode & 0o077 == 0
    assert not list(outer.iterdir())
    metadata = json.loads((folder / "check-0.json").read_text(encoding="utf-8"))
    assert metadata["index"] == 0
    assert metadata["artifact_dir"] == str(expected)
    identity = attempt_observation.identity_from_marker(
        orchestrator.state_dir, record["attempt_observation"],
        pr_id="P1", stage="VERIFY", attempt_id=attempt_id,
    )
    check_identity = attempt_observation.check_identity(identity, 0)
    baseline, _ = attempt_observation.read_snapshot(
        orchestrator.state_dir, check_identity,
        attempt_observation.attempt_name("baseline", 0),
    )
    assert baseline["check_index"] == 0
    directory = orchestrator.state_dir / "attempt-observations" / "P1" / attempt_id
    assert not (directory / "check-1-baseline.json").exists()
    assert not (directory / "check-1-final.json").exists()


def test_t2_verify_timeout_and_handled_interruption_still_capture_final(
    tmp_path, monkeypatch, fast_collectors,
):
    _patch_scope(monkeypatch)
    for mode in ("timeout", "interrupt"):
        case = tmp_path / mode
        case.mkdir()
        if mode == "timeout":
            command = _py("import time; time.sleep(5)")
            timeout = 1
        else:
            command = _py("import time; time.sleep(5)")
            timeout = 30
        repo = make_repo(case)
        orchestrator = _orchestrator(
            case, repo, _spec(), None, RecordingCoder(),
            checks=[command], fixtures=False, timeout=timeout,
        )
        orchestrator.transition("P1", "VERIFY", "test")
        orchestrator._begin_attempt("P1", "VERIFY")
        orchestrator._capture_baseline("P1", repo.root)
        orchestrator._capture_attempt_observation_baseline("P1", repo.root)
        record = orchestrator.entry("P1")["execution"]
        attempt_id = record["id"]
        identity = attempt_observation.identity_from_marker(
            orchestrator.state_dir, record["attempt_observation"],
            pr_id="P1", stage="VERIFY", attempt_id=attempt_id,
        )
        check_identity = attempt_observation.check_identity(identity, 0)
        if mode == "interrupt":
            original_capture = verify_runner._capture

            def interrupt_capture(*args, **kwargs):
                time.sleep(0.1)
                raise KeyboardInterrupt()

            monkeypatch.setattr(verify_runner, "_capture", interrupt_capture)
            with pytest.raises(KeyboardInterrupt):
                _verify(orchestrator, repo.root)
            monkeypatch.setattr(verify_runner, "_capture", original_capture)
        else:
            with pytest.raises(engine.StepExecutionError, match="VERIFY_CHECK_TIMEOUT"):
                _verify(orchestrator, repo.root)
        final, _ = attempt_observation.read_snapshot(
            orchestrator.state_dir, check_identity,
            attempt_observation.attempt_name("final", 0),
        )
        assert final["phase"] == "FINAL"
        assert not any(
            item.get("verdict") == "CHECKS_PASSED"
            for item in orchestrator.entry("P1").get("step_results", [])
        )


def test_t2_check_baseline_failure_prevents_check_launch(
    tmp_path, monkeypatch, fast_collectors,
):
    _patch_scope(monkeypatch)
    marker = tmp_path / "check-ran"
    repo = make_repo(tmp_path)
    orchestrator = _orchestrator(
        tmp_path, repo, _spec(), None, RecordingCoder(),
        checks=[_py("import pathlib; pathlib.Path(" + repr(str(marker)) + ").write_text('x')")],
        fixtures=False,
    )
    orchestrator.transition("P1", "VERIFY", "test")
    orchestrator._begin_attempt("P1", "VERIFY")
    orchestrator._capture_baseline("P1", repo.root)
    orchestrator._capture_attempt_observation_baseline("P1", repo.root)
    def fail_check_baseline(*args, **kwargs):
        raise attempt_observation.ObservationError("BASELINE_PERSIST_FAILED")

    monkeypatch.setattr(attempt_observation, "capture_and_write_snapshot", fail_check_baseline)
    with pytest.raises(engine.StepExecutionError, match="ATTEMPT_OBSERVATION_BASELINE_FAILED"):
        _verify(orchestrator, repo.root)
    assert not marker.exists()


def test_t5_snapshot_and_comparison_validation_refuses_tampering(
    tmp_path, monkeypatch, fast_collectors,
):
    _patch_scope(monkeypatch)
    repo = make_repo(tmp_path)
    orchestrator = _orchestrator(
        tmp_path, repo, _spec(), None, RecordingCoder(), checks=["true"], fixtures=False,
    )
    orchestrator.transition("P1", "CODE", "test")
    orchestrator._begin_attempt("P1", "CODE")
    orchestrator._capture_baseline("P1", repo.root)
    orchestrator._capture_attempt_observation_baseline("P1", repo.root)
    orchestrator._capture_attempt_observation_final("P1", repo.root)
    orchestrator._finish_attempt("P1", "SUCCEEDED")
    record = orchestrator.entry("P1")["execution"]
    attempt_id = record["id"]
    identity = attempt_observation.identity_from_marker(
        orchestrator.state_dir, record["attempt_observation"],
        pr_id="P1", stage="CODE", attempt_id=attempt_id,
    )
    directory = _assert_private_tree(orchestrator.state_dir, "P1", attempt_id)
    baseline_path = directory / "attempt-baseline.json"
    final_path = directory / "attempt-final.json"
    comparison_path = directory / "attempt-comparison.json"
    original_final = final_path.read_bytes()
    original_comparison = comparison_path.read_bytes()

    # Hard link and symlink are rejected as evidence.
    hardlink = directory / "attempt-recovery-final.json"
    os.link(final_path, hardlink)
    with pytest.raises(attempt_observation.ObservationError):
        attempt_observation.read_snapshot(
            orchestrator.state_dir, identity, "attempt-recovery-final.json",
        )
    hardlink.unlink()
    symlink = directory / "attempt-recovery-final.json"
    symlink.symlink_to(final_path)
    with pytest.raises(attempt_observation.ObservationError):
        attempt_observation.read_snapshot(
            orchestrator.state_dir, identity, "attempt-recovery-final.json",
        )
    symlink.unlink()

    # Duplicate JSON keys are rejected without accepting the last value.
    duplicate = directory / "attempt-recovery-final.json"
    duplicate.write_text('{"phase":"FINAL","phase":"BASELINE"}\n', encoding="utf-8")
    duplicate.chmod(0o600)
    with pytest.raises(attempt_observation.ObservationError):
        attempt_observation.read_snapshot(
            orchestrator.state_dir, identity, "attempt-recovery-final.json",
        )
    duplicate.unlink()

    # An independent final artifact swap is refused while intact control compares.
    final_path.write_bytes(baseline_path.read_bytes())
    final_path.chmod(0o600)
    try:
        with pytest.raises(attempt_observation.ObservationError):
            attempt_observation.read_comparison(
                orchestrator.state_dir, identity, "attempt-comparison.json",
                *attempt_observation.read_snapshot(
                    orchestrator.state_dir, identity, "attempt-baseline.json",
                ),
                *attempt_observation.read_snapshot(
                    orchestrator.state_dir, identity, "attempt-baseline.json",
                ),
            )
        # Restore intact control and prove the comparison still validates.
        final_path.unlink()
        final_path.write_bytes(original_final)
        final_path.chmod(0o600)
        baseline, bpin = attempt_observation.read_snapshot(
            orchestrator.state_dir, identity, "attempt-baseline.json",
        )
        final, fpin = attempt_observation.read_snapshot(
            orchestrator.state_dir, identity, "attempt-final.json",
        )
        comparison, _ = attempt_observation.read_comparison(
            orchestrator.state_dir, identity, "attempt-comparison.json",
            baseline, bpin, final, fpin,
        )
        assert comparison["phase"] == "COMPARISON"
        assert comparison_path.read_bytes() == original_comparison
    finally:
        if comparison_path.exists():
            comparison_path.write_bytes(original_comparison)
            comparison_path.chmod(0o600)


def test_t5_collector_partial_absent_and_comparison_refusals_are_explicit(
    tmp_path, monkeypatch, fast_collectors,
):
    _patch_scope(monkeypatch)
    repo = make_repo(tmp_path)
    orchestrator = _orchestrator(
        tmp_path, repo, _spec(), None, RecordingCoder(), checks=["true"], fixtures=False,
    )
    orchestrator.transition("P1", "CODE", "test")
    orchestrator._begin_attempt("P1", "CODE")
    orchestrator._capture_baseline("P1", repo.root)
    orchestrator._capture_attempt_observation_baseline("P1", repo.root)
    record = orchestrator.entry("P1")["execution"]
    attempt_id = record["id"]
    identity = attempt_observation.identity_from_marker(
        orchestrator.state_dir, record["attempt_observation"],
        pr_id="P1", stage="CODE", attempt_id=attempt_id,
    )
    # Absent Podman is stored as reported, not silently complete.
    baseline, baseline_pin = attempt_observation.read_snapshot(
        orchestrator.state_dir, identity, "attempt-baseline.json",
    )
    assert baseline["podman"]["runtime"] == "ABSENT"
    assert baseline["podman"]["coverage"] == "NOT_APPLICABLE"
    # A collector that raises records a fixed incomplete marker.
    def broken_podman(_linux):
        raise RuntimeError("secret raw collector failure")

    monkeypatch.setattr(attempt_observation, "collect_podman_observation", broken_podman)
    with pytest.raises(attempt_observation.ObservationError):
        attempt_observation.capture_and_write_snapshot(
            orchestrator.state_dir, identity, "attempt-final.json",
            "FINAL", [{"kind": "WORKTREE", "path": str(repo.root)}],
        )
    incomplete = attempt_observation.read_incomplete(
        orchestrator.state_dir, identity, "attempt-final.json",
    )
    assert incomplete is not None
    assert incomplete["reason_code"] == "FINAL_COLLECTION_FAILED"
    assert "secret raw collector failure" not in json.dumps(incomplete)
    assert not (orchestrator.state_dir / "attempt-observations" / "P1" /
                attempt_id / "attempt-comparison.json").exists()


def test_t4_recovery_reuses_final_and_never_recaptures_or_spends_admission(
    tmp_path, monkeypatch, fast_collectors,
):
    _patch_scope(monkeypatch)
    repo_holder = make_repo(tmp_path)
    monkeypatch.setattr(
        engine.DefaultOrchestrator, "wt", lambda self, pid: repo_holder.root,
    )
    repo = repo_holder
    orchestrator = _orchestrator(
        tmp_path, repo, _spec(), None, RecordingCoder(), checks=["true"], fixtures=False,
    )
    orchestrator.transition("P1", "CODE", "test")
    orchestrator._begin_attempt("P1", "CODE")
    orchestrator._capture_baseline("P1", repo.root)
    orchestrator._capture_attempt_observation_baseline("P1", repo.root)
    record = orchestrator.entry("P1")["execution"]
    attempt_id = record["id"]
    # Simulate a crash after the baseline pin: no normal/recovery final exists.
    before_counts = (
        orchestrator.entry("P1")["attempt_counter"],
        json.loads(json.dumps(orchestrator.entry("P1")["step_attempt_counts"])),
        json.loads(json.dumps(orchestrator.entry("P1")["step_attempt_admissions"])),
    )
    with engine.single_runner(orchestrator.state_dir):
        RecoveryCoordinator(orchestrator)._reconcile_attempt_observations()
    recovery_path = (
        orchestrator.state_dir / "attempt-observations" / "P1" / attempt_id /
        "attempt-recovery-final.json"
    )
    comparison_path = recovery_path.with_name("attempt-comparison.json")
    assert recovery_path.is_file()
    assert comparison_path.is_file()
    snapshot_bytes = recovery_path.read_bytes()
    comparison_bytes = comparison_path.read_bytes()
    assert (
        orchestrator.entry("P1")["attempt_counter"],
        orchestrator.entry("P1")["step_attempt_counts"],
        orchestrator.entry("P1")["step_attempt_admissions"],
    ) == before_counts
    calls_before = len(fast_collectors)
    with engine.single_runner(orchestrator.state_dir):
        RecoveryCoordinator(orchestrator)._reconcile_attempt_observations()
    assert len(fast_collectors) == calls_before
    assert recovery_path.read_bytes() == snapshot_bytes
    assert comparison_path.read_bytes() == comparison_bytes
    # A complete normal final is never recaptured either.
    orchestrator._capture_attempt_observation_final("P1", repo.root)
    final_path = recovery_path.with_name("attempt-final.json")
    assert final_path.is_file()
    final_bytes = final_path.read_bytes()
    calls_before = len(fast_collectors)
    with engine.single_runner(orchestrator.state_dir):
        RecoveryCoordinator(orchestrator)._reconcile_attempt_observations()
    assert final_path.read_bytes() == final_bytes
    assert len(fast_collectors) == calls_before


def test_t4_recovery_interrupted_final_capture_preserves_evidence(
    tmp_path, monkeypatch, fast_collectors,
):
    _patch_scope(monkeypatch)
    repo_holder = make_repo(tmp_path)
    monkeypatch.setattr(
        engine.DefaultOrchestrator, "wt", lambda self, pid: repo_holder.root,
    )
    repo = repo_holder
    orchestrator = _orchestrator(
        tmp_path, repo, _spec(), None, RecordingCoder(), checks=["true"], fixtures=False,
    )
    orchestrator.transition("P1", "CODE", "test")
    orchestrator._begin_attempt("P1", "CODE")
    orchestrator._capture_baseline("P1", repo.root)
    orchestrator._capture_attempt_observation_baseline("P1", repo.root)
    record = orchestrator.entry("P1")["execution"]
    attempt_id = record["id"]
    original_capture = attempt_observation.capture_and_write_snapshot
    calls = {"count": 0}

    def interrupt_once(*args, **kwargs):
        calls["count"] += 1
        raise KeyboardInterrupt()

    monkeypatch.setattr(attempt_observation, "capture_and_write_snapshot", interrupt_once)
    with pytest.raises(KeyboardInterrupt):
        with engine.single_runner(orchestrator.state_dir):
            RecoveryCoordinator(orchestrator)._reconcile_attempt_observations()
    directory = orchestrator.state_dir / "attempt-observations" / "P1" / attempt_id
    assert not (directory / "attempt-recovery-final.json").exists()
    assert not (directory / "attempt-recovery-final-incomplete.json").exists()
    monkeypatch.setattr(attempt_observation, "capture_and_write_snapshot", original_capture)
    with engine.single_runner(orchestrator.state_dir):
        RecoveryCoordinator(orchestrator)._reconcile_attempt_observations()
    assert (directory / "attempt-recovery-final.json").is_file()
    assert (directory / "attempt-comparison.json").is_file()


def test_t4_missing_baseline_is_incomplete_without_scan_or_comparison(
    tmp_path, monkeypatch, fast_collectors,
):
    _patch_scope(monkeypatch)
    repo = make_repo(tmp_path)
    orchestrator = _orchestrator(
        tmp_path, repo, _spec(), None, RecordingCoder(), checks=["true"], fixtures=False,
    )
    orchestrator.transition("P1", "CODE", "test")
    orchestrator._begin_attempt("P1", "CODE")
    orchestrator._capture_baseline("P1", repo.root)
    orchestrator._capture_attempt_observation_baseline("P1", repo.root)
    record = orchestrator.entry("P1")["execution"]
    attempt_id = record["id"]
    directory = orchestrator.state_dir / "attempt-observations" / "P1" / attempt_id
    # Remove the pinned baseline and simulate an unpinned publication crash.
    marker = record["attempt_observation"]
    marker["baseline"] = None
    marker["baseline_pin"] = None
    orchestrator._save_attempt("P1")
    calls_before = len(fast_collectors)
    with engine.single_runner(orchestrator.state_dir):
        RecoveryCoordinator(orchestrator)._reconcile_attempt_observations()
    assert len(fast_collectors) == calls_before
    assert (directory / "attempt-baseline-incomplete.json").is_file()
    assert not (directory / "attempt-recovery-final.json").exists()
    assert not (directory / "attempt-comparison.json").exists()


def test_t4_runner_lock_is_required_when_lock_authority_exists(
    tmp_path, monkeypatch, fast_collectors,
):
    _patch_scope(monkeypatch)
    repo_holder = make_repo(tmp_path)
    monkeypatch.setattr(
        engine.DefaultOrchestrator, "wt", lambda self, pid: repo_holder.root,
    )
    repo = repo_holder
    orchestrator = _orchestrator(
        tmp_path, repo, _spec(), None, RecordingCoder(), checks=["true"], fixtures=False,
    )
    orchestrator.transition("P1", "CODE", "test")
    orchestrator._begin_attempt("P1", "CODE")
    orchestrator._capture_baseline("P1", repo.root)
    orchestrator._capture_attempt_observation_baseline("P1", repo.root)
    (orchestrator.state_dir / "runner.lock").write_bytes(b"")
    os.chmod(orchestrator.state_dir / "runner.lock", 0o600)
    with pytest.raises(engine.StopWorkflow, match="RECOVERY_OBSERVATION_LOCK_REQUIRED"):
        RecoveryCoordinator(orchestrator)._reconcile_attempt_observations()
    with engine.single_runner(orchestrator.state_dir):
        RecoveryCoordinator(orchestrator)._reconcile_attempt_observations()
    directory = (
        orchestrator.state_dir / "attempt-observations" / "P1" /
        orchestrator.entry("P1")["execution"]["id"]
    )
    assert (directory / "attempt-recovery-final.json").is_file()


def test_t6_concurrent_state_directories_keep_distinct_identities(
    tmp_path, monkeypatch, fast_collectors,
):
    _patch_scope(monkeypatch)
    observations: dict[str, dict] = {}
    errors: list[BaseException] = []

    def run(index: int) -> None:
        try:
            case = tmp_path / f"case-{index}"
            case.mkdir()
            repo = make_repo(case)
            orchestrator = _orchestrator(
                case, repo, _spec(), None, RecordingCoder(), checks=["true"], fixtures=False,
            )
            orchestrator.transition("P1", "CODE", "test")
            orchestrator._begin_attempt("P1", "CODE")
            orchestrator._capture_baseline("P1", repo.root)
            orchestrator._capture_attempt_observation_baseline("P1", repo.root)
            orchestrator._capture_attempt_observation_final("P1", repo.root)
            record = orchestrator.entry("P1")["execution"]
            identity = attempt_observation.identity_from_marker(
                orchestrator.state_dir, record["attempt_observation"],
                pr_id="P1", stage="CODE", attempt_id=record["id"],
            )
            directory = _assert_private_tree(
                orchestrator.state_dir, "P1", record["id"],
            )
            observations[str(index)] = {
                "identity": identity,
                "marker": record["attempt_observation"],
                "directory": str(directory),
                "state": str(orchestrator.state_dir),
                "comparison": (directory / "attempt-comparison.json").read_bytes(),
            }
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(index,)) for index in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=120)
    assert not errors
    first, second = observations["0"], observations["1"]
    assert first["state"] != second["state"]
    assert first["directory"] != second["directory"]
    assert first["marker"]["nonce"] != second["marker"]["nonce"]
    assert first["identity"]["workflow_digest"] != second["identity"]["workflow_digest"]
    assert first["comparison"] != second["comparison"]
    # Normalized target digests include the distinct worktree paths.
    first_targets = attempt_observation.read_snapshot(
        first["state"], first["identity"], "attempt-baseline.json",
    )[0]["linux"]["targets"]
    second_targets = attempt_observation.read_snapshot(
        second["state"], second["identity"], "attempt-baseline.json",
    )[0]["linux"]["targets"]
    assert first_targets != second_targets


def test_t3_fixture_worker_manifest_and_check_observations_preserve_fixture_cleanup(
    tmp_path, monkeypatch, fast_collectors,
):
    _patch_scope(monkeypatch)
    case = tmp_path / "fixture-observation"
    case.mkdir()
    repo = make_repo(case)
    marker = case / "check-ran"
    check = _py(
        "import pathlib; pathlib.Path(" + repr(str(marker)) + ").write_text('ran'); print('ok')"
    )
    with HealthServer() as health:
        provider = FakeExternalProvider()
        runtime = _runtime(case, repo, provider, _ambient(health.endpoint))
        orchestrator = _orchestrator(
            case, repo, _spec(), runtime, RecordingCoder(),
            checks=[check], fixtures=True,
        )
        events: list[str] = []
        original_validate = provider.validate
        original_cleanup = fixture_lifecycle._cleanup_operation

        def validate(spec):
            record = orchestrator.entry("P1")["execution"]
            marker_obj = record["attempt_observation"]
            assert marker_obj["baseline"] is not None
            directory = (
                orchestrator.state_dir / "attempt-observations" / "P1" /
                record["id"]
            )
            assert (directory / "attempt-baseline.json").is_file()
            assert not (directory / "attempt-final.json").exists()
            events.append("prepare")
            return original_validate(spec)

        def cleanup(**kwargs):
            operation = kwargs.get("operation")
            if (
                isinstance(operation, dict)
                and isinstance(operation.get("workload"), dict)
                and operation["workload"].get("launched") is True
            ):
                record = orchestrator.entry("P1")["execution"]
                directory = (
                    orchestrator.state_dir / "attempt-observations" / "P1" /
                    record["id"]
                )
                assert not (directory / "attempt-final.json").exists()
                events.append("cleanup")
            return original_cleanup(**kwargs)

        monkeypatch.setattr(provider, "validate", validate)
        monkeypatch.setattr(fixture_lifecycle, "_cleanup_operation", cleanup)
        orchestrator.transition("P1", "CODE", "test")
        orchestrator._begin_attempt("P1", "CODE")
        orchestrator._capture_baseline("P1", repo.root)
        orchestrator._capture_attempt_observation_baseline("P1", repo.root)
        record = orchestrator.entry("P1")["execution"]
        code_id = record["id"]
        with engine.single_runner(orchestrator.state_dir):
            orchestrator._coding(repo.root, "P1", "code", "implement")
        orchestrator._capture_attempt_observation_final("P1", repo.root)
        orchestrator._finish_attempt("P1", "SUCCEEDED")
        assert events[:2] == ["prepare", "cleanup"]
        store = FixtureStore(case / "state")
        coding_op = store.read_operation(code_id)
        assert coding_op is not None and coding_op["phase"] == FixturePhase.CLEANED.value
        code_identity = attempt_observation.identity_from_marker(
            orchestrator.state_dir, record["attempt_observation"],
            pr_id="P1", stage="CODE", attempt_id=code_id,
        )
        _assert_private_tree(orchestrator.state_dir, "P1", code_id)
        bas, bpin = attempt_observation.read_snapshot(
            orchestrator.state_dir, code_identity, "attempt-baseline.json",
        )
        fin, fpin = attempt_observation.read_snapshot(
            orchestrator.state_dir, code_identity, "attempt-final.json",
        )
        attempt_observation.read_comparison(
            orchestrator.state_dir, code_identity, "attempt-comparison.json",
            bas, bpin, fin, fpin,
        )

        # Fixture-aware VERIFY: worker captures per-check evidence and parent
        # preserves check classification and fixture cleanup.
        orchestrator.transition("P1", "VERIFY", "test")
        orchestrator._begin_attempt("P1", "VERIFY")
        orchestrator._capture_baseline("P1", repo.root)
        orchestrator._capture_attempt_observation_baseline("P1", repo.root)
        verify_record = orchestrator.entry("P1")["execution"]
        verify_id = verify_record["id"]
        events.clear()
        _verify(orchestrator, repo.root)
        orchestrator._capture_attempt_observation_final("P1", repo.root)
        orchestrator._finish_attempt("P1", "SUCCEEDED")
        assert marker.exists()
        assert orchestrator.entry("P1")["stage"] == "PUBLISH"
        assert events == ["prepare", "cleanup"]
        verify_op = store.read_operation(verify_id)
        assert verify_op is not None and verify_op["phase"] == FixturePhase.CLEANED.value
        verify_dir = orchestrator.artifact("P1") / f"verify-{verify_id}"
        manifest = json.loads((verify_dir / "checks.json").read_text(encoding="utf-8"))
        assert manifest["observation"]["nonce"] == verify_record["attempt_observation"]["nonce"]
        verify_identity = attempt_observation.identity_from_marker(
            orchestrator.state_dir, verify_record["attempt_observation"],
            pr_id="P1", stage="VERIFY", attempt_id=verify_id,
        )
        check_identity = attempt_observation.check_identity(verify_identity, 0)
        directory = _assert_private_tree(orchestrator.state_dir, "P1", verify_id)
        check_baseline, cbpin = attempt_observation.read_snapshot(
            orchestrator.state_dir, check_identity, "check-0-baseline.json",
        )
        check_final, cfpin = attempt_observation.read_snapshot(
            orchestrator.state_dir, check_identity, "check-0-final.json",
        )
        attempt_observation.read_comparison(
            orchestrator.state_dir, check_identity,
            "check-0-comparison.json", check_baseline, cbpin,
            check_final, cfpin,
        )
        assert check_baseline["linux"]["targets"] != bas["linux"]["targets"]
        assert (directory / "attempt-final.json").is_file()
        assert json.loads((verify_dir / "check-0.json").read_text())["classification"] == "PASS"


def test_t4_missing_pinned_final_is_refused_without_recapture(
    tmp_path, monkeypatch, fast_collectors,
):
    _patch_scope(monkeypatch)
    repo = make_repo(tmp_path)
    orchestrator = _orchestrator(
        tmp_path, repo, _spec(), None, RecordingCoder(), checks=["true"], fixtures=False,
    )
    monkeypatch.setattr(orchestrator, "wt", lambda pid: repo.root)
    orchestrator.transition("P1", "CODE", "test")
    orchestrator._begin_attempt("P1", "CODE")
    orchestrator._capture_baseline("P1", repo.root)
    orchestrator._capture_attempt_observation_baseline("P1", repo.root)
    orchestrator._capture_attempt_observation_final("P1", repo.root)
    orchestrator._finish_attempt("P1", "SUCCEEDED")
    record = orchestrator.entry("P1")["execution"]
    directory = (
        orchestrator.state_dir / "attempt-observations" / "P1" / record["id"]
    )
    final_path = directory / "attempt-final.json"
    comparison_path = directory / "attempt-comparison.json"
    assert record["attempt_observation"]["final"] is not None
    final_path.unlink()
    comparison_path.unlink()
    calls_before = len(fast_collectors)
    with engine.single_runner(orchestrator.state_dir):
        RecoveryCoordinator(orchestrator)._reconcile_attempt_observations()
    assert len(fast_collectors) == calls_before
    assert (directory / "attempt-final-incomplete.json").is_file()
    assert not (directory / "attempt-recovery-final.json").exists()
    assert not comparison_path.exists()


def test_t4_existing_comparison_tampering_and_oversize_refusals(
    tmp_path, monkeypatch, fast_collectors,
):
    _patch_scope(monkeypatch)
    repo = make_repo(tmp_path)
    orchestrator = _orchestrator(
        tmp_path, repo, _spec(), None, RecordingCoder(), checks=["true"], fixtures=False,
    )
    monkeypatch.setattr(orchestrator, "wt", lambda pid: repo.root)
    orchestrator.transition("P1", "CODE", "test")
    orchestrator._begin_attempt("P1", "CODE")
    orchestrator._capture_baseline("P1", repo.root)
    orchestrator._capture_attempt_observation_baseline("P1", repo.root)
    orchestrator._capture_attempt_observation_final("P1", repo.root)
    orchestrator._finish_attempt("P1", "SUCCEEDED")
    record = orchestrator.entry("P1")["execution"]
    identity = attempt_observation.identity_from_marker(
        orchestrator.state_dir, record["attempt_observation"],
        pr_id="P1", stage="CODE", attempt_id=record["id"],
    )
    directory = (
        orchestrator.state_dir / "attempt-observations" / "P1" / record["id"]
    )
    comparison_path = directory / "attempt-comparison.json"
    original = comparison_path.read_bytes()
    comparison_path.write_text('{"phase":"COMPARISON","coverage":"COMPLETE"}\n', encoding="utf-8")
    comparison_path.chmod(0o600)
    with engine.single_runner(orchestrator.state_dir):
        RecoveryCoordinator(orchestrator)._reconcile_attempt_observations()
    assert (directory / "attempt-comparison-incomplete.json").is_file()
    assert comparison_path.read_text(encoding="utf-8").startswith('{"phase":"COMPARISON"')
    # Restore valid comparison and prove an over-limit comparison becomes an
    # explicit incomplete record rather than a truncated clean result.
    comparison_path.unlink()
    comparison_path.write_bytes(original)
    comparison_path.chmod(0o600)
    baseline, bpin = attempt_observation.read_snapshot(
        orchestrator.state_dir, identity, "attempt-baseline.json",
    )
    final, fpin = attempt_observation.read_snapshot(
        orchestrator.state_dir, identity, "attempt-final.json",
    )
    comparison_path.unlink()
    (directory / "attempt-comparison-incomplete.json").unlink()
    monkeypatch.setattr(attempt_observation, "MAX_COMPARISON_BYTES", 64)
    with pytest.raises(attempt_observation.ObservationError, match="COMPARISON_TOO_LARGE"):
        attempt_observation.publish_comparison(
            orchestrator.state_dir, identity, "attempt-comparison.json",
            "attempt-baseline.json", "attempt-final.json",
            baseline_pin=bpin, final_pin=fpin,
        )
    incomplete = attempt_observation.read_incomplete(
        orchestrator.state_dir, identity, "attempt-comparison.json",
    )
    assert incomplete["reason_code"] == "COMPARISON_TOO_LARGE"
    assert not comparison_path.exists()


def test_t5_clock_reversal_target_change_and_podman_failure_incomplete(
    tmp_path, monkeypatch, fast_collectors,
):
    _patch_scope(monkeypatch)
    repo = make_repo(tmp_path)
    orchestrator = _orchestrator(
        tmp_path, repo, _spec(), None, RecordingCoder(), checks=["true"], fixtures=False,
    )
    orchestrator.transition("P1", "CODE", "test")
    orchestrator._begin_attempt("P1", "CODE")
    orchestrator._capture_baseline("P1", repo.root)
    orchestrator._capture_attempt_observation_baseline("P1", repo.root)
    record = orchestrator.entry("P1")["execution"]
    identity = attempt_observation.identity_from_marker(
        orchestrator.state_dir, record["attempt_observation"],
        pr_id="P1", stage="CODE", attempt_id=record["id"],
    )
    baseline, bpin = attempt_observation.read_snapshot(
        orchestrator.state_dir, identity, "attempt-baseline.json",
    )
    # Clock reversal: final observation's Linux timestamps precede baseline.
    # Construct a final with an earlier monotonic window in a fresh attempt.
    candidate = tmp_path / "clock"
    candidate.mkdir()
    repo2 = make_repo(candidate)
    orch2 = _orchestrator(
        candidate, repo2, _spec(), None, RecordingCoder(), checks=["true"], fixtures=False,
    )
    orch2.transition("P1", "CODE", "test")
    orch2._begin_attempt("P1", "CODE")
    orch2._capture_baseline("P1", repo2.root)
    orch2._capture_attempt_observation_baseline("P1", repo2.root)
    rec2 = orch2.entry("P1")["execution"]
    id2 = attempt_observation.identity_from_marker(
        orch2.state_dir, rec2["attempt_observation"],
        pr_id="P1", stage="CODE", attempt_id=rec2["id"],
    )
    b2, b2pin = attempt_observation.read_snapshot(
        orch2.state_dir, id2, "attempt-baseline.json",
    )
    bad_linux = json.loads(json.dumps(b2["linux"]))
    bad_linux["started_utc"] = "2000-01-01T00:00:00.000000Z"
    bad_linux["ended_utc"] = "2000-01-01T00:00:00.000001Z"
    bad_linux["started_monotonic_ns"] = 1
    bad_linux["ended_monotonic_ns"] = 2
    bad_podman = json.loads(json.dumps(b2["podman"]))
    bad_podman["started_monotonic_ns"] = 1
    bad_podman["ended_monotonic_ns"] = 2
    final_env = attempt_observation.build_snapshot_envelope(
        id2, "FINAL", bad_linux, bad_podman,
    )
    fpin = attempt_observation.write_snapshot(
        orch2.state_dir, id2, "attempt-final.json", final_env,
    )
    with pytest.raises(attempt_observation.ObservationError) as exc:
        attempt_observation.publish_comparison(
            orch2.state_dir, id2, "attempt-comparison.json",
            "attempt-baseline.json", "attempt-final.json",
            baseline_pin=b2pin, final_pin=fpin,
        )
    assert exc.value.code in ("LINUX_COMPARISON_REJECTED", "TARGET_SET_CHANGED")
    assert not (
        orch2.state_dir / "attempt-observations" / "P1" / rec2["id"] /
        "attempt-comparison.json"
    ).exists()
    assert attempt_observation.read_incomplete(
        orch2.state_dir, id2, "attempt-comparison.json",
    ) is not None

    # Changed target set is explicitly incomplete.
    changed = tmp_path / "targets"
    changed.mkdir()
    other = tmp_path / "other-worktree"
    other.mkdir()
    repo3 = make_repo(changed)
    orch3 = _orchestrator(
        changed, repo3, _spec(), None, RecordingCoder(), checks=["true"], fixtures=False,
    )
    orch3.transition("P1", "CODE", "test")
    orch3._begin_attempt("P1", "CODE")
    orch3._capture_baseline("P1", repo3.root)
    orch3._capture_attempt_observation_baseline("P1", repo3.root)
    rec3 = orch3.entry("P1")["execution"]
    id3 = attempt_observation.identity_from_marker(
        orch3.state_dir, rec3["attempt_observation"],
        pr_id="P1", stage="CODE", attempt_id=rec3["id"],
    )
    b3, b3pin = attempt_observation.read_snapshot(
        orch3.state_dir, id3, "attempt-baseline.json",
    )
    f3pin, _ = attempt_observation.capture_and_write_snapshot(
        orch3.state_dir, id3, "attempt-final.json", "FINAL",
        [{"kind": "WORKTREE", "path": str(other)}],
    )
    with pytest.raises(attempt_observation.ObservationError, match="TARGET_SET_CHANGED"):
        attempt_observation.publish_comparison(
            orch3.state_dir, id3, "attempt-comparison.json",
            "attempt-baseline.json", "attempt-final.json",
            baseline_pin=b3pin, final_pin=f3pin,
        )
    assert attempt_observation.read_incomplete(
        orch3.state_dir, id3, "attempt-comparison.json",
    )["reason_code"] == "TARGET_SET_CHANGED"


def test_t1_legacy_attempt_without_marker_is_not_fabricated(
    tmp_path, monkeypatch, fast_collectors,
):
    _patch_scope(monkeypatch)
    repo = make_repo(tmp_path)
    orchestrator = _orchestrator(
        tmp_path, repo, _spec(), None, RecordingCoder(), checks=["true"], fixtures=False,
    )
    orchestrator.transition("P1", "VERIFY", "test")
    orchestrator._begin_attempt("P1", "VERIFY")
    record = orchestrator.entry("P1")["execution"]
    record.pop("attempt_observation")
    orchestrator._save_attempt("P1")
    monkeypatch.setattr(orchestrator, "wt", lambda pid: repo.root)
    calls_before = len(fast_collectors)
    with engine.single_runner(orchestrator.state_dir):
        RecoveryCoordinator(orchestrator)._reconcile_attempt_observations()
    assert len(fast_collectors) == calls_before
    assert not (orchestrator.state_dir / "attempt-observations").exists()


def test_t5_envelope_marker_manifest_and_path_validation_rejections(
    tmp_path, monkeypatch, fast_collectors,
):
    _patch_scope(monkeypatch)
    repo = make_repo(tmp_path)
    orchestrator = _orchestrator(
        tmp_path, repo, _spec(), None, RecordingCoder(), checks=["true"], fixtures=False,
    )
    orchestrator.transition("P1", "CODE", "test")
    orchestrator._begin_attempt("P1", "CODE")
    orchestrator._capture_baseline("P1", repo.root)
    orchestrator._capture_attempt_observation_baseline("P1", repo.root)
    record = orchestrator.entry("P1")["execution"]
    identity = attempt_observation.identity_from_marker(
        orchestrator.state_dir, record["attempt_observation"],
        pr_id="P1", stage="CODE", attempt_id=record["id"],
    )
    marker = record["attempt_observation"]
    for bad_marker in (
        {"version": True},
        {"workflow_digest": "0" * 64},
        {"nonce": "not-a-nonce"},
        {"unexpected": "field"},
        {"checks": {"x": {}}},
        {"baseline": {"sha256": "0" * 64, "size_bytes": 1},
         "baseline_pin": {"sha256": "1" * 64, "size_bytes": 1}},
    ):
        mutated = dict(marker)
        mutated.update(bad_marker)
        with pytest.raises(attempt_observation.ObservationError):
            attempt_observation.validate_marker(
                mutated, state_dir=orchestrator.state_dir, pr_id="P1",
                stage="CODE", attempt_id=record["id"],
            )
    with pytest.raises(attempt_observation.ObservationError):
        attempt_observation.evidence_directory(
            orchestrator.state_dir, "../escape", record["id"],
        )
    with pytest.raises(attempt_observation.ObservationError):
        attempt_observation.identity_from_marker(
            orchestrator.state_dir, marker, pr_id="P1", stage="CODE",
            attempt_id=record["id"], check_index=-1,
        )
    # Path and file safety checks.
    directory = (
        orchestrator.state_dir / "attempt-observations" / "P1" / record["id"]
    )
    baseline_path = directory / "attempt-baseline.json"
    original_raw = json.loads(baseline_path.read_text(encoding="utf-8"))
    bad_envelopes = [
        {**original_raw, "visibility": "PUBLIC"},
        {**original_raw, "version": 2},
        {**original_raw, "extra": True},
        {k: v for k, v in original_raw.items() if k != "podman"},
        {**original_raw, "pr_id": "OTHER"},
        {**original_raw, "stage": "PLAN"},
        {**original_raw, "attempt_id": "P1-99999999"},
        {**original_raw, "nonce": "0" * 32},
        {**original_raw, "phase": "FINAL"},
        {**original_raw, "linux": {}},
    ]
    for bad in bad_envelopes:
        path = directory / "check-0-baseline.json"
        if path.exists():
            path.unlink()
        path.write_text(json.dumps(bad), encoding="utf-8")
        path.chmod(0o600)
        check_identity = attempt_observation.check_identity(identity, 0)
        with pytest.raises(attempt_observation.ObservationError):
            attempt_observation.read_snapshot(
                orchestrator.state_dir, check_identity, "check-0-baseline.json",
            )
        path.unlink()
    # Slot/identity mismatch, duplicate keys, nonprivate mode, and oversize file.
    with pytest.raises(attempt_observation.ObservationError):
        attempt_observation.read_snapshot(
            orchestrator.state_dir, identity, "check-0-baseline.json",
        )
    duplicate = directory / "attempt-recovery-final.json"
    duplicate.write_text('{"version":1,"version":1}\n', encoding="utf-8")
    duplicate.chmod(0o600)
    with pytest.raises(attempt_observation.ObservationError):
        attempt_observation.read_snapshot(
            orchestrator.state_dir, identity, "attempt-recovery-final.json",
        )
    duplicate.chmod(0o644)
    with pytest.raises(attempt_observation.ObservationError):
        attempt_observation.read_snapshot(
            orchestrator.state_dir, identity, "attempt-recovery-final.json",
        )
    duplicate.unlink()
    baseline_path.chmod(0o644)
    with pytest.raises(attempt_observation.ObservationError):
        attempt_observation.read_snapshot(
            orchestrator.state_dir, identity, "attempt-baseline.json",
        )
    baseline_path.chmod(0o600)
    monkeypatch.setattr(attempt_observation, "MAX_SNAPSHOT_BYTES", 64)
    with pytest.raises(attempt_observation.ObservationError):
        attempt_observation.read_snapshot(
            orchestrator.state_dir, identity, "attempt-baseline.json",
        )
    monkeypatch.setattr(attempt_observation, "MAX_SNAPSHOT_BYTES", 2 * 1024 * 1024 + 4096)
    # Directory mode/symlink safety.
    directory.chmod(0o755)
    with pytest.raises(attempt_observation.ObservationError):
        attempt_observation.read_snapshot(
            orchestrator.state_dir, identity, "attempt-baseline.json",
        )
    directory.chmod(0o700)
    (orchestrator.state_dir / "attempt-observations").chmod(0o755)
    with pytest.raises(attempt_observation.ObservationError):
        attempt_observation.evidence_directory(
            orchestrator.state_dir, "P1", record["id"],
        )
    (orchestrator.state_dir / "attempt-observations").chmod(0o700)
    # Manifest observation identity and ancestry validation.
    manifest_path = (
        orchestrator.state_dir / "artifacts" / "P1" /
        f"verify-{record['id']}" / "checks.json"
    )
    manifest_path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    manifest_observation = attempt_observation.manifest_observation_identity(
        orchestrator.state_dir, marker, pr_id="P1", stage="VERIFY",
        attempt_id=record["id"],
    )
    for bad_observation in (
        {**manifest_observation, "stage": "CODE"},
        {**manifest_observation, "nonce": "not-a-nonce"},
        {**manifest_observation, "checks": {"bad": {}}},
        {**manifest_observation, "unexpected": True},
    ):
        with pytest.raises(attempt_observation.ObservationError):
            attempt_observation.validate_manifest_observation(
                manifest_path, bad_observation,
            )
    state_dir, checked = attempt_observation.validate_manifest_observation(
        manifest_path, manifest_observation,
    )
    assert state_dir == Path(orchestrator.state_dir).resolve()
    assert checked["attempt_id"] == record["id"]


def test_t1_overlimit_baseline_is_explicit_incomplete_and_stops_launch(
    tmp_path, monkeypatch, fast_collectors,
):
    _patch_scope(monkeypatch)
    repo = make_repo(tmp_path)
    coder = RecordingCoder()
    orchestrator = _orchestrator(
        tmp_path, repo, _spec(), None, coder,
        checks=[_py("print('ok')")], fixtures=False,
    )
    orchestrator.transition("P1", "CODE", "test")
    orchestrator._begin_attempt("P1", "CODE")
    orchestrator._capture_baseline("P1", repo.root)
    monkeypatch.setattr(attempt_observation, "MAX_SNAPSHOT_BYTES", 64)
    with pytest.raises(engine.StepExecutionError, match="ATTEMPT_OBSERVATION_BASELINE_FAILED"):
        orchestrator._capture_attempt_observation_baseline("P1", repo.root)
    assert coder.tasks == []
    record = orchestrator.entry("P1")["execution"]
    identity = attempt_observation.identity_from_marker(
        orchestrator.state_dir, record["attempt_observation"],
        pr_id="P1", stage="CODE", attempt_id=record["id"],
    )
    incomplete = attempt_observation.read_incomplete(
        orchestrator.state_dir, identity, "attempt-baseline.json",
    )
    assert incomplete["reason_code"] == "SNAPSHOT_TOO_LARGE"


def test_t4_check_observation_recovery_not_started_and_missing_final(
    tmp_path, monkeypatch, fast_collectors,
):
    _patch_scope(monkeypatch)
    cases = (
        ("prepared", False, "PREPARED", "CHECK_NOT_STARTED", False),
        ("legacy-false", False, None, "CHECK_LAUNCH_UNCERTAIN", False),
        ("launching", False, "LAUNCHING", "CHECK_LAUNCH_UNCERTAIN", False),
        ("legacy-true", True, None, None, True),
        ("launched", True, "LAUNCHED", None, True),
    )
    for name, launched, launch_state, expected_reason, capture in cases:
        case = tmp_path / name
        case.mkdir()
        repo = make_repo(case)
        orchestrator = _orchestrator(
            case, repo, _spec(), None, RecordingCoder(), checks=["true"], fixtures=False,
        )
        monkeypatch.setattr(orchestrator, "wt", lambda pid, repo=repo: repo.root)
        orchestrator.transition("P1", "VERIFY", "test")
        orchestrator._begin_attempt("P1", "VERIFY")
        orchestrator._capture_baseline("P1", repo.root)
        orchestrator._capture_attempt_observation_baseline("P1", repo.root)
        record = orchestrator.entry("P1")["execution"]
        attempt_id = record["id"]
        identity = attempt_observation.identity_from_marker(
            orchestrator.state_dir, record["attempt_observation"],
            pr_id="P1", stage="VERIFY", attempt_id=attempt_id,
        )
        check_identity = attempt_observation.check_identity(identity, 0)
        check_dir = orchestrator.artifact("P1") / f"verify-{attempt_id}" / "check-0-artifacts"
        check_dir.mkdir(parents=True, mode=0o700)
        check_dir.chmod(0o700)
        pin, _ = attempt_observation.capture_and_write_snapshot(
            orchestrator.state_dir, check_identity, "check-0-baseline.json",
            "BASELINE", [
                {"kind": "WORKTREE", "path": str(repo.root)},
                {"kind": "CHECK_DIR", "path": str(check_dir)},
            ],
        )
        kwargs = {"baseline_pin": pin, "launched": launched}
        if launch_state is not None:
            kwargs["launch_state"] = launch_state
        updated = attempt_observation.set_check_entry(
            record["attempt_observation"], 0, **kwargs,
        )
        orchestrator._update_attempt("P1", attempt_observation=updated)
        with engine.single_runner(orchestrator.state_dir):
            RecoveryCoordinator(orchestrator)._reconcile_attempt_observations()
        directory = (
            orchestrator.state_dir / "attempt-observations" / "P1" / attempt_id
        )
        if capture:
            check_final, check_fpin = attempt_observation.read_snapshot(
                orchestrator.state_dir, check_identity,
                "check-0-recovery-final.json",
            )
            check_baseline, check_bpin = attempt_observation.read_snapshot(
                orchestrator.state_dir, check_identity, "check-0-baseline.json",
            )
            attempt_observation.read_comparison(
                orchestrator.state_dir, check_identity,
                "check-0-comparison.json", check_baseline, check_bpin,
                check_final, check_fpin,
            )
            assert not (directory / "check-0-final-incomplete.json").exists()
        else:
            assert not (directory / "check-0-recovery-final.json").exists()
            assert not (directory / "check-0-final.json").exists()
            assert not (directory / "check-0-comparison.json").exists()
            incomplete = attempt_observation.read_incomplete(
                orchestrator.state_dir, check_identity, "check-0-final.json",
            )
            assert incomplete["reason_code"] == expected_reason
        marker_entry = attempt_observation.marker_check_entry(
            orchestrator.entry("P1")["execution"]["attempt_observation"], 0,
        )
        assert marker_entry is not None


def test_t4_recovery_refuses_corrupt_foreign_and_comparison_pin_mismatch(
    tmp_path, monkeypatch, fast_collectors,
):
    _patch_scope(monkeypatch)
    repo = make_repo(tmp_path)
    orchestrator = _orchestrator(
        tmp_path, repo, _spec(), None, RecordingCoder(), checks=["true"], fixtures=False,
    )
    monkeypatch.setattr(orchestrator, "wt", lambda pid: repo.root)
    orchestrator.transition("P1", "CODE", "test")
    orchestrator._begin_attempt("P1", "CODE")
    orchestrator._capture_baseline("P1", repo.root)
    orchestrator._capture_attempt_observation_baseline("P1", repo.root)
    orchestrator._capture_attempt_observation_final("P1", repo.root)
    orchestrator._finish_attempt("P1", "SUCCEEDED")
    record = orchestrator.entry("P1")["execution"]
    identity = attempt_observation.identity_from_marker(
        orchestrator.state_dir, record["attempt_observation"],
        pr_id="P1", stage="CODE", attempt_id=record["id"],
    )
    directory = (
        orchestrator.state_dir / "attempt-observations" / "P1" / record["id"]
    )
    baseline, bpin = attempt_observation.read_snapshot(
        orchestrator.state_dir, identity, "attempt-baseline.json",
    )
    final, fpin = attempt_observation.read_snapshot(
        orchestrator.state_dir, identity, "attempt-final.json",
    )
    comparison = json.loads(
        (directory / "attempt-comparison.json").read_text(encoding="utf-8"),
    )
    # Wrong pins in a comparison record are refused without overwriting it.
    bad_comparison = dict(comparison)
    bad_comparison["baseline_pin"] = {"sha256": "0" * 64, "size_bytes": 1}
    path = directory / "attempt-comparison.json"
    path.write_text(json.dumps(bad_comparison, sort_keys=True) + "\n", encoding="utf-8")
    path.chmod(0o600)
    with engine.single_runner(orchestrator.state_dir):
        RecoveryCoordinator(orchestrator)._reconcile_attempt_observations()
    assert (directory / "attempt-comparison-incomplete.json").is_file()
    assert json.loads(path.read_text(encoding="utf-8"))["baseline_pin"] != bpin
    # Foreign identity final is refused.
    path.write_text(json.dumps(comparison, sort_keys=True) + "\n", encoding="utf-8")
    path.chmod(0o600)
    (directory / "attempt-comparison-incomplete.json").unlink()
    foreign = dict(final)
    foreign["attempt_id"] = "P1-99999999"
    final_path = directory / "attempt-final.json"
    final_path.write_text(json.dumps(foreign, sort_keys=True) + "\n", encoding="utf-8")
    final_path.chmod(0o600)
    with engine.single_runner(orchestrator.state_dir):
        RecoveryCoordinator(orchestrator)._reconcile_attempt_observations()
    assert (directory / "attempt-final-incomplete.json").is_file()
    # Restore intact control: comparison validates again.
    final_path.write_text(json.dumps(final, sort_keys=True) + "\n", encoding="utf-8")
    final_path.chmod(0o600)
    path.write_text(json.dumps(comparison, sort_keys=True) + "\n", encoding="utf-8")
    path.chmod(0o600)
    attempt_observation.read_comparison(
        orchestrator.state_dir, identity, "attempt-comparison.json",
        baseline, bpin, final, fpin,
    )


def test_t5_collector_real_validator_partial_and_absent_substitution(
    tmp_path, monkeypatch,
):
    _patch_scope(monkeypatch)
    repo = make_repo(tmp_path)
    orchestrator = _orchestrator(
        tmp_path, repo, _spec(), None, RecordingCoder(), checks=["true"], fixtures=False,
    )
    orchestrator.transition("P1", "CODE", "test")
    orchestrator._begin_attempt("P1", "CODE")
    orchestrator._capture_baseline("P1", repo.root)
    # Real Linux collector + explicit absent Podman resolver substitution.
    real_podman = podman_audit.collect_podman_observation

    def absent_podman(linux_observation, limits=None, *, runner=None,
                      executable_resolver=None, monotonic=None):
        return real_podman(
            linux_observation, limits, runner=runner,
            executable_resolver=lambda _name: None, monotonic=monotonic,
        )

    monkeypatch.setattr(attempt_observation, "collect_podman_observation", absent_podman)
    orch = orchestrator
    pid = "P1"
    identity = attempt_observation.identity_from_marker(
        orch.state_dir, orch.entry(pid)["execution"]["attempt_observation"],
        pr_id=pid, stage="CODE",
        attempt_id=orch.entry(pid)["execution"]["id"],
    )
    pin, envelope = attempt_observation.capture_and_write_snapshot(
        orch.state_dir, identity, "attempt-baseline.json", "BASELINE",
        [{"kind": "WORKTREE", "path": str(repo.root)}],
    )
    assert envelope["podman"]["runtime"] == "ABSENT"
    assert envelope["podman"]["coverage"] == "NOT_APPLICABLE"
    assert pin["size_bytes"] > 0
    # Failed Podman query is preserved as reported incomplete coverage, never
    # silently complete; comparison coverage records the uncertainty.
    class FailingRunner:
        def run(self, argv, deadline):
            raise RuntimeError("podman unavailable")

    def failing_podman(linux_observation):
        return real_podman(linux_observation, runner=FailingRunner())

    monkeypatch.setattr(attempt_observation, "collect_podman_observation", failing_podman)
    final_name = "attempt-final.json"
    final_pin, final_envelope = attempt_observation.capture_and_write_snapshot(
        orch.state_dir, identity, final_name, "FINAL",
        [{"kind": "WORKTREE", "path": str(repo.root)}],
    )
    assert final_envelope["podman"]["coverage"] != "COMPLETE"
    comparison_pin = attempt_observation.publish_comparison(
        orch.state_dir, identity, "attempt-comparison.json",
        "attempt-baseline.json", final_name,
        baseline_pin=pin, final_pin=final_pin,
    )
    comparison, _ = attempt_observation.read_comparison(
        orch.state_dir, identity, "attempt-comparison.json",
        envelope, pin, final_envelope, final_pin,
    )
    assert comparison["podman_comparison"]["coverage"] != "COMPLETE"
    assert comparison_pin["size_bytes"] > 0


def test_t5_identity_helper_aliases_manifest_updates_and_conflicts(
    tmp_path, monkeypatch, fast_collectors,
):
    _patch_scope(monkeypatch)
    repo = make_repo(tmp_path)
    orchestrator = _orchestrator(
        tmp_path, repo, _spec(), None, RecordingCoder(), checks=["true"], fixtures=False,
    )
    orchestrator.transition("P1", "CODE", "test")
    orchestrator._begin_attempt("P1", "CODE")
    orchestrator._capture_baseline("P1", repo.root)
    orchestrator._capture_attempt_observation_baseline("P1", repo.root)
    record = orchestrator.entry("P1")["execution"]
    marker = record["attempt_observation"]
    identity = attempt_observation.identity_from_marker(
        orchestrator.state_dir, marker, pr_id="P1", stage="CODE",
        attempt_id=record["id"],
    )
    assert attempt_observation.canonical_state_dir(orchestrator.state_dir) == (
        Path(orchestrator.state_dir).resolve()
    )
    assert attempt_observation._fixed_code("BASELINE_MISSING") == "BASELINE_MISSING"
    assert attempt_observation._fixed_code("not-a-code") == "EVIDENCE_INVALID"
    paths = (
        attempt_observation.attempt_baseline_path(
            orchestrator.state_dir, "P1", record["id"],
        ),
        attempt_observation.attempt_final_path(
            orchestrator.state_dir, "P1", record["id"],
        ),
        attempt_observation.attempt_recovery_final_path(
            orchestrator.state_dir, "P1", record["id"],
        ),
        attempt_observation.attempt_comparison_path(
            orchestrator.state_dir, "P1", record["id"],
        ),
    )
    assert all(path.parent.name == record["id"] for path in paths)
    assert attempt_observation.attempt_directory is attempt_observation.evidence_directory
    with pytest.raises(attempt_observation.ObservationError):
        attempt_observation.check_identity(identity, -1)
    with pytest.raises(attempt_observation.ObservationError):
        attempt_observation.check_identity(identity, True)
    assert attempt_observation.marker_check_entry(marker, 0) is None
    assert attempt_observation.snapshot_targets_match(
        {"linux": {"targets": attempt_observation.expected_target_records(
            [{"kind": "WORKTREE", "path": str(repo.root)}],
        )}},
        [{"kind": "WORKTREE", "path": str(repo.root)}],
    )
    assert not attempt_observation.snapshot_targets_match(
        {"linux": {"targets": []}},
        [{"kind": "WORKTREE", "path": str(repo.root)}],
    )
    with pytest.raises(attempt_observation.ObservationError):
        attempt_observation.expected_target_records([{"kind": "BAD", "path": "x"}])
    for mutation in (
        {"pr_id": ".."},
        {"stage": "PLAN"},
        {"attempt_id": "bad/id"},
        {"nonce": "0"},
        {"check_index": -1},
        {"check_index": True},
    ):
        with pytest.raises(attempt_observation.ObservationError):
            attempt_observation.identity_from_marker(
                orchestrator.state_dir,
                {**marker, **({"nonce": "0"} if "nonce" in mutation else {})},
                pr_id=mutation.get("pr_id", "P1"),
                stage=mutation.get("stage", "CODE"),
                attempt_id=mutation.get("attempt_id", record["id"]),
                check_index=mutation.get("check_index", None),
            )
    with pytest.raises(attempt_observation.ObservationError):
        attempt_observation.identity_from_marker(
            orchestrator.state_dir, {**marker, "workflow_digest": "0" * 64},
            pr_id="P1", stage="CODE", attempt_id=record["id"],
        )
    # Manifest observation check updates preserve prior pins and reject conflicts.
    manifest_path = (
        orchestrator.state_dir / "artifacts" / "P1" /
        f"verify-{record['id']}" / "checks.json"
    )
    manifest_path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    observation = attempt_observation.manifest_observation_identity(
        orchestrator.state_dir, marker, pr_id="P1", stage="VERIFY",
        attempt_id=record["id"],
    )
    manifest = {"observation": observation, "checks": []}
    updated = attempt_observation.update_manifest_observation_check(
        manifest_path, manifest["observation"], manifest, index=0,
        baseline_pin=marker["baseline"], launched=False,
    )
    assert updated["checks"]["0"]["baseline"] == marker["baseline"]
    attempt_observation.update_manifest_observation_check(
        manifest_path, manifest["observation"], manifest, index=0,
        final_pin=marker["baseline"], launched=True,
    )
    assert manifest["observation"]["checks"]["0"]["launched"] is True
    with pytest.raises(attempt_observation.ObservationError):
        attempt_observation.update_manifest_observation_check(
            manifest_path, manifest["observation"], manifest, index=0,
            baseline_pin={"sha256": "1" * 64, "size_bytes": 1},
        )
    with pytest.raises(attempt_observation.ObservationError):
        attempt_observation.update_manifest_observation_check(
            manifest_path, manifest["observation"], manifest, index=0,
            launched="yes",
        )
    with pytest.raises(attempt_observation.ObservationError):
        attempt_observation.update_manifest_observation_check(
            manifest_path, manifest["observation"], manifest, index=-1,
        )
    # Existing different bytes at a write-once slot are a conflict, not replaced.
    directory = (
        orchestrator.state_dir / "attempt-observations" / "P1" / record["id"]
    )
    conflict = directory / "attempt-final.json"
    conflict.write_text('{"different":true}\n', encoding="utf-8")
    conflict.chmod(0o600)
    envelope = attempt_observation.build_snapshot_envelope(
        identity, "FINAL",
        attempt_observation.read_snapshot(
            orchestrator.state_dir, identity, "attempt-baseline.json",
        )[0]["linux"],
        attempt_observation.read_snapshot(
            orchestrator.state_dir, identity, "attempt-baseline.json",
        )[0]["podman"],
    )
    with pytest.raises(attempt_observation.ObservationError, match="EVIDENCE_CONFLICT"):
        attempt_observation.write_snapshot(
            orchestrator.state_dir, identity, "attempt-final.json", envelope,
        )
    assert conflict.read_text(encoding="utf-8") == '{"different":true}\n'
    # Invalid incomplete content reads as unavailable rather than trusted.
    bad_incomplete = directory / "attempt-baseline-incomplete.json"
    bad_incomplete.write_text('{"phase":"INCOMPLETE"}\n', encoding="utf-8")
    bad_incomplete.chmod(0o600)
    assert attempt_observation.read_incomplete(
        orchestrator.state_dir, identity, "attempt-baseline.json",
    ) is None
    path_like = attempt_observation.write_incomplete(
        orchestrator.state_dir, identity, "attempt-recovery-final.json",
        "raw exception text",
    )
    assert path_like is not None
    assert json.loads(path_like.read_text(encoding="utf-8"))["reason_code"] == "EVIDENCE_INVALID"


# ---------------------------------------------------------------------------
# FIXTURE-07-C fixup: quiescence ordering, durable publication, check launch
# reconciliation, unbounded check-consumer conflicts and unconditional lock.
# ---------------------------------------------------------------------------


def _full_reconcile_case(tmp_path, monkeypatch, stage="CODE", *, checks=("true",)):
    _patch_scope(monkeypatch)
    repo = make_repo(tmp_path)
    orchestrator = _orchestrator(
        tmp_path, repo, _spec(), None, RecordingCoder(),
        checks=list(checks), fixtures=False,
    )
    monkeypatch.setattr(orchestrator, "wt", lambda pid, repo=repo: repo.root)
    orchestrator.transition("P1", stage, "test")
    record = orchestrator._begin_attempt("P1", stage)
    orchestrator._capture_baseline("P1", repo.root)
    orchestrator._capture_attempt_observation_baseline("P1", repo.root)
    attempt_id = record["id"]
    identity = attempt_observation.identity_from_marker(
        orchestrator.state_dir, record["attempt_observation"],
        pr_id="P1", stage=stage, attempt_id=attempt_id,
    )
    directory = orchestrator.state_dir / "attempt-observations" / "P1" / attempt_id
    return orchestrator, repo, record, identity, directory


def test_f1_full_reconcile_refuses_active_and_unknown_before_final_capture(
    tmp_path, monkeypatch, fast_collectors,
):
    import subprocess as _subprocess

    # Active saved process: existing ACTIVE refusal, no final or comparison.
    active_case = tmp_path / "active"
    active_case.mkdir()
    orchestrator, repo, record, _identity, directory = _full_reconcile_case(
        active_case, monkeypatch,
    )
    child = _subprocess.Popen(["sleep", "30"], start_new_session=True)
    try:
        from codegrinder.recovery import process_identity as _identity_of

        orchestrator._update_attempt(
            "P1", launch_state="LAUNCHED", process=_identity_of(child.pid),
        )
        record = orchestrator.entry("P1")["execution"]
        before_counts = (
            orchestrator.entry("P1")["attempt_counter"],
            json.loads(json.dumps(orchestrator.entry("P1")["step_attempt_counts"])),
            json.loads(json.dumps(orchestrator.entry("P1")["step_attempt_admissions"])),
        )
        assert child.poll() is None
        with engine.single_runner(orchestrator.state_dir):
            with pytest.raises(
                engine.StopWorkflow, match="RECOVERY_PREVIOUS_PROCESS_ACTIVE",
            ):
                RecoveryCoordinator(orchestrator).reconcile()
        assert not (directory / "attempt-recovery-final.json").exists()
        assert not (directory / "attempt-final.json").exists()
        assert not (directory / "attempt-comparison.json").exists()
        assert (
            orchestrator.entry("P1")["attempt_counter"],
            orchestrator.entry("P1")["step_attempt_counts"],
            orchestrator.entry("P1")["step_attempt_admissions"],
        ) == before_counts
        assert record["id"] == orchestrator.entry("P1")["execution"]["id"]
    finally:
        child.kill()
        child.wait(timeout=10)

    # Unknown saved process identity: existing UNKNOWN refusal, no observation.
    unknown_case = tmp_path / "unknown"
    unknown_case.mkdir()
    orchestrator, repo, record, _identity, directory = _full_reconcile_case(
        unknown_case, monkeypatch,
    )
    orchestrator._update_attempt(
        "P1", launch_state="LAUNCHED", process={"pid": child.pid},
    )
    with engine.single_runner(orchestrator.state_dir):
        with pytest.raises(
            engine.StopWorkflow, match="RECOVERY_PROCESS_IDENTITY_UNKNOWN",
        ):
            RecoveryCoordinator(orchestrator).reconcile()
    assert not (directory / "attempt-recovery-final.json").exists()
    assert not (directory / "attempt-comparison.json").exists()

    # Launch without saved identity: fixed incomplete, not a final/comparison.
    missing_case = tmp_path / "missing-identity"
    missing_case.mkdir()
    orchestrator, repo, record, _identity, directory = _full_reconcile_case(
        missing_case, monkeypatch,
    )
    orchestrator._update_attempt("P1", launch_state="LAUNCHED", process=None)
    with engine.single_runner(orchestrator.state_dir):
        with pytest.raises(
            engine.StopWorkflow, match="RECOVERY_CODING_PROCESS_UNKNOWN",
        ):
            RecoveryCoordinator(orchestrator).reconcile()
    assert not (directory / "attempt-recovery-final.json").exists()
    assert not (directory / "attempt-final.json").exists()
    assert not (directory / "attempt-comparison.json").exists()
    incomplete = attempt_observation.read_incomplete(
        orchestrator.state_dir, _identity,
        "attempt-recovery-final.json",
    )
    assert incomplete is not None
    assert incomplete["reason_code"] == "ATTEMPT_LAUNCH_UNCERTAIN"


def test_f1_full_reconcile_captures_exited_recovery_final_before_resolution(
    tmp_path, monkeypatch, fast_collectors,
):
    import subprocess as _subprocess
    from codegrinder.recovery import process_identity as _identity_of

    orchestrator, repo, record, _identity, directory = _full_reconcile_case(
        tmp_path, monkeypatch, stage="VERIFY",
    )
    exited = _subprocess.Popen(["true"], start_new_session=True)
    identity = _identity_of(exited.pid)
    exited.wait(timeout=10)
    orchestrator._update_attempt(
        "P1", launch_state="LAUNCHED", process=identity,
    )
    original_resolved = RecoveryCoordinator.resolved
    observed: list[tuple] = []

    def resolved(self, pid, decision, *, retry):
        observed.append((
            decision,
            (directory / "attempt-recovery-final.json").is_file(),
            (directory / "attempt-comparison.json").is_file(),
        ))
        return original_resolved(self, pid, decision, retry=retry)

    monkeypatch.setattr(RecoveryCoordinator, "resolved", resolved)
    with engine.single_runner(orchestrator.state_dir):
        RecoveryCoordinator(orchestrator).reconcile()
    assert observed
    assert all(final and comparison for _decision, final, comparison in observed)
    assert (directory / "attempt-recovery-final.json").is_file()
    assert (directory / "attempt-comparison.json").is_file()
    assert not (directory / "attempt-final.json").exists()


def test_f2_publication_unlink_fsync_and_parent_directory_durability(
    tmp_path, monkeypatch, fast_collectors,
):
    _patch_scope(monkeypatch)
    state = tmp_path / "parent-fsync"
    state.mkdir()
    calls: list[Path] = []
    original_directory_fsync = attempt_observation._fsync_directory_path

    def record_directory_fsync(path):
        calls.append(path)
        return original_directory_fsync(path)

    monkeypatch.setattr(
        attempt_observation, "_fsync_directory_path", record_directory_fsync,
    )
    attempt_observation.evidence_directory(
        state, "P1", "P1-00000001", create=True,
    )
    assert calls == [
        state,
        state / attempt_observation.ROOT_NAME,
        state / attempt_observation.ROOT_NAME / "P1",
    ]
    monkeypatch.setattr(
        attempt_observation, "_fsync_directory_path", original_directory_fsync,
    )

    # Unlink failure after a successful link returns no pin and leaves the
    # published leaf with two links rather than silently pinning it.
    unlink_case = tmp_path / "unlink"
    unlink_case.mkdir()
    orchestrator, repo, record, identity, directory = _full_reconcile_case(
        unlink_case, monkeypatch,
    )
    baseline, _bpin = attempt_observation.read_snapshot(
        orchestrator.state_dir, identity, "attempt-baseline.json",
    )
    envelope = attempt_observation.build_snapshot_envelope(
        identity, "FINAL", baseline["linux"], baseline["podman"],
    )
    real_unlink = os.unlink
    witness = {"failed": False}

    def fail_temp_unlink(path, *args, **kwargs):
        if (
            isinstance(path, str)
            and path.startswith(".attempt-final.json.")
            and path.endswith(".tmp")
        ):
            witness["failed"] = True
            raise OSError("simulated unlink failure")
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", fail_temp_unlink)
    with pytest.raises(attempt_observation.ObservationError) as excinfo:
        attempt_observation.write_snapshot(
            orchestrator.state_dir, identity, "attempt-final.json", envelope,
        )
    assert excinfo.value.code == "PUBLICATION_FAILED"
    assert witness["failed"] is True
    final_path = directory / "attempt-final.json"
    assert final_path.is_file()
    assert final_path.stat().st_nlink == 2
    assert record["attempt_observation"]["final"] is None
    # Cleanup the disposable two-link witness before restoring the writer.
    monkeypatch.setattr(os, "unlink", real_unlink)
    for leftover in directory.iterdir():
        if leftover.name.startswith(".attempt-final.json.") and leftover.name.endswith(".tmp"):
            leftover.unlink()
    final_path.unlink()

    # Parent directory fsync failure returns no pin; positive retry pins and
    # validates the durable one-link file after restart.
    real_fsync = os.fsync
    fsync_witness = {"directory_failures": 0}

    def fail_directory_fsync(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            fsync_witness["directory_failures"] += 1
            raise OSError("simulated directory fsync failure")
        return real_fsync(fd)

    monkeypatch.setattr(os, "fsync", fail_directory_fsync)
    with pytest.raises(attempt_observation.ObservationError) as excinfo:
        attempt_observation.write_snapshot(
            orchestrator.state_dir, identity, "attempt-final.json", envelope,
        )
    assert excinfo.value.code == "PUBLICATION_FAILED"
    assert fsync_witness["directory_failures"] >= 1
    assert record["attempt_observation"]["final"] is None
    monkeypatch.setattr(os, "fsync", real_fsync)
    pin = attempt_observation.write_snapshot(
        orchestrator.state_dir, identity, "attempt-final.json", envelope,
    )
    assert pin["size_bytes"] == len(attempt_observation._json_bytes(envelope))
    info = final_path.lstat()
    assert info.st_nlink == 1
    assert stat.S_IMODE(info.st_mode) == 0o600
    restored, restored_pin = attempt_observation.read_snapshot(
        orchestrator.state_dir, identity, "attempt-final.json",
    )
    assert restored == envelope
    assert restored_pin == pin


def test_f2_baseline_unlink_failure_stops_before_coding_launch(
    tmp_path, monkeypatch, fast_collectors,
):
    _patch_scope(monkeypatch)
    repo = make_repo(tmp_path)
    coder = RecordingCoder()
    orchestrator = _orchestrator(
        tmp_path, repo, _spec(), None, coder,
        checks=[_py("print('ok')")], fixtures=False,
    )
    _seed_planned(orchestrator, "CODE")
    monkeypatch.setattr(orchestrator, "prepare", lambda pid: (repo.root, "prflow/P1"))
    real_unlink = os.unlink
    witness = {"failed": False}

    def fail_baseline_temp_unlink(path, *args, **kwargs):
        if (
            isinstance(path, str)
            and path.startswith(".attempt-baseline.json.")
            and path.endswith(".tmp")
        ):
            witness["failed"] = True
            raise OSError("simulated baseline unlink failure")
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", fail_baseline_temp_unlink)
    with engine.single_runner(orchestrator.state_dir):
        with pytest.raises(
            engine.StepExecutionError,
            match="ATTEMPT_OBSERVATION_BASELINE_FAILED",
        ):
            orchestrator.advance(orchestrator.config["prs"][0])
    assert witness["failed"] is True
    assert coder.tasks == []
    record = orchestrator.entry("P1")["execution"]
    assert record["attempt_observation"]["baseline"] is None
    assert record["status"] == "FAILED"
    identity = attempt_observation.identity_from_marker(
        orchestrator.state_dir, record["attempt_observation"],
        pr_id="P1", stage="CODE", attempt_id=record["id"],
    )
    incomplete = attempt_observation.read_incomplete(
        orchestrator.state_dir, identity, "attempt-baseline.json",
    )
    assert incomplete is not None
    assert incomplete["reason_code"] == "BASELINE_PERSIST_FAILED"
    assert not (
        orchestrator.state_dir / "attempt-observations" / "P1" / record["id"] /
        "attempt-recovery-final.json"
    ).exists()


def test_f3_launch_state_validation_progression_and_manifest_legacy(
    tmp_path,
):
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    pin_a = {"sha256": "a" * 64, "size_bytes": 10}
    pin_b = {"sha256": "b" * 64, "size_bytes": 11}
    marker = attempt_observation.new_marker(state)
    marker = attempt_observation.set_check_entry(
        marker, 0, baseline_pin=pin_a, launched=False, launch_state="PREPARED",
    )
    marker = attempt_observation.set_check_entry(
        marker, 0, launched=False, launch_state="LAUNCHING",
    )
    marker = attempt_observation.set_check_entry(
        marker, 0, launched=True, launch_state="LAUNCHED",
    )
    with pytest.raises(attempt_observation.ObservationError, match="EVIDENCE_CONFLICT"):
        attempt_observation.set_check_entry(
            marker, 0, launch_state="PREPARED",
        )
    with pytest.raises(attempt_observation.ObservationError):
        attempt_observation.set_check_entry(
            marker, 0, launched=False,
        )
    with pytest.raises(attempt_observation.ObservationError):
        attempt_observation.set_check_entry(
            attempt_observation.new_marker(state), 0,
            baseline_pin=pin_b, launched=True, launch_state="PREPARED",
        )
    legacy = attempt_observation.set_check_entry(
        attempt_observation.new_marker(state), 0, baseline_pin=pin_a,
        launched=True,
    )
    assert "launch_state" not in legacy["checks"]["0"]
    assert legacy["checks"]["0"]["launched"] is True
    validated = attempt_observation.validate_marker(
        marker, state_dir=state, pr_id="P1", stage="VERIFY",
        attempt_id="P1-00000001",
    )
    assert validated["checks"]["0"]["launch_state"] == "LAUNCHED"
    assert validated["checks"]["0"]["launched"] is True

    attempt_id = "P1-00000001"
    folder = state / "artifacts" / "P1" / f"verify-{attempt_id}"
    folder.mkdir(parents=True, mode=0o700)
    folder.chmod(0o700)
    manifest_path = folder / "checks.json"
    observation = attempt_observation.manifest_observation_identity(
        state, attempt_observation.new_marker(state), pr_id="P1",
        stage="VERIFY", attempt_id=attempt_id,
    )
    manifest = {"observation": observation}
    attempt_observation.update_manifest_observation_check(
        manifest_path, manifest["observation"], manifest, index=0,
        baseline_pin=pin_a, launched=False, launch_state="PREPARED",
    )
    attempt_observation.update_manifest_observation_check(
        manifest_path, manifest["observation"], manifest, index=0,
        launch_state="LAUNCHING",
    )
    attempt_observation.update_manifest_observation_check(
        manifest_path, manifest["observation"], manifest, index=0,
        launch_state="LAUNCHED",
    )
    with pytest.raises(attempt_observation.ObservationError, match="EVIDENCE_CONFLICT"):
        attempt_observation.update_manifest_observation_check(
            manifest_path, manifest["observation"], manifest, index=0,
            launch_state="PREPARED",
        )
    with pytest.raises(attempt_observation.ObservationError):
        attempt_observation.update_manifest_observation_check(
            manifest_path, manifest["observation"], manifest, index=0,
            launched=False,
        )
    assert manifest["observation"]["checks"]["0"]["launch_state"] == "LAUNCHED"


def test_f3_fixture_free_check_launch_state_is_durable_before_spawn(
    tmp_path, monkeypatch, fast_collectors,
):
    _patch_scope(monkeypatch)
    repo = make_repo(tmp_path)
    marker = tmp_path / "check-ran"
    check = _py(
        "import pathlib; pathlib.Path(" + repr(str(marker)) + ").write_text('ran')"
    )
    orchestrator = _orchestrator(
        tmp_path, repo, _spec(), None, RecordingCoder(),
        checks=[check], fixtures=False,
    )
    orchestrator.transition("P1", "VERIFY", "test")
    orchestrator._begin_attempt("P1", "VERIFY")
    orchestrator._capture_baseline("P1", repo.root)
    orchestrator._capture_attempt_observation_baseline("P1", repo.root)
    original_run_check = engine.verify_runner.run_check
    observed_before_spawn: list[tuple[str, str]] = []

    def observe_then_run(*args, **kwargs):
        record = orchestrator.entry("P1")["execution"]
        entry = record["attempt_observation"]["checks"]["0"]
        observed_before_spawn.append((
            entry["launch_state"], record["launch_state"],
        ))
        return original_run_check(*args, **kwargs)

    monkeypatch.setattr(engine.verify_runner, "run_check", observe_then_run)
    _verify(orchestrator, repo.root)
    assert marker.exists()
    assert observed_before_spawn == [("LAUNCHING", "LAUNCHING")]
    record = orchestrator.entry("P1")["execution"]
    entry = record["attempt_observation"]["checks"]["0"]
    assert entry["launch_state"] == "LAUNCHED"
    assert entry["launched"] is True
    assert record["launch_state"] == "NOT_STARTED"
    assert record["process"] is None


def test_f3_spawned_check_without_started_callback_is_launch_uncertain(
    tmp_path, monkeypatch, fast_collectors,
):
    _patch_scope(monkeypatch)
    repo = make_repo(tmp_path)
    orchestrator = _orchestrator(
        tmp_path, repo, _spec(), None, RecordingCoder(),
        checks=["true"], fixtures=False,
    )
    monkeypatch.setattr(orchestrator, "wt", lambda pid: repo.root)
    orchestrator.transition("P1", "VERIFY", "test")
    orchestrator._begin_attempt("P1", "VERIFY")
    orchestrator._capture_baseline("P1", repo.root)
    orchestrator._capture_attempt_observation_baseline("P1", repo.root)
    record = orchestrator.entry("P1")["execution"]
    attempt_id = record["id"]
    identity = attempt_observation.identity_from_marker(
        orchestrator.state_dir, record["attempt_observation"],
        pr_id="P1", stage="VERIFY", attempt_id=attempt_id,
    )
    check_identity = attempt_observation.check_identity(identity, 0)
    check_dir = (
        orchestrator.artifact("P1") / f"verify-{attempt_id}" /
        "check-0-artifacts"
    )
    check_dir.mkdir(parents=True, mode=0o700)
    check_dir.chmod(0o700)
    pin, _ = attempt_observation.capture_and_write_snapshot(
        orchestrator.state_dir, check_identity, "check-0-baseline.json",
        "BASELINE", [
            {"kind": "WORKTREE", "path": str(repo.root)},
            {"kind": "CHECK_DIR", "path": str(check_dir)},
        ],
    )
    updated = attempt_observation.set_check_entry(
        record["attempt_observation"], 0,
        baseline_pin=pin, launched=False, launch_state="LAUNCHING",
    )
    orchestrator._update_attempt("P1", attempt_observation=updated)
    witness = tmp_path / "spawned-before-callback"
    witness.write_text("check process spawned")
    with engine.single_runner(orchestrator.state_dir):
        RecoveryCoordinator(orchestrator)._reconcile_attempt_observations()
    assert witness.exists()
    directory = (
        orchestrator.state_dir / "attempt-observations" / "P1" / attempt_id
    )
    assert not (directory / "check-0-recovery-final.json").exists()
    assert not (directory / "check-0-final.json").exists()
    assert not (directory / "check-0-comparison.json").exists()
    incomplete = attempt_observation.read_incomplete(
        orchestrator.state_dir, check_identity, "check-0-final.json",
    )
    assert incomplete is not None
    assert incomplete["reason_code"] == "CHECK_LAUNCH_UNCERTAIN"


def _worker_manifest_case(tmp_path, monkeypatch, *, commands):
    import sys as _sys
    from codegrinder import fixture_verify_worker as worker

    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    repo = make_repo(tmp_path / "repo")
    attempt_id = "P1-00000001"
    folder = state / "artifacts" / "P1" / f"verify-{attempt_id}"
    folder.mkdir(parents=True, mode=0o700)
    folder.chmod(0o700)
    from codegrinder import fixture_verify

    manifest_path = folder / "checks.json"
    marker = attempt_observation.new_marker(state)
    observation = attempt_observation.manifest_observation_identity(
        state, marker, pr_id="P1", stage="VERIFY", attempt_id=attempt_id,
    )
    identity = attempt_observation.identity_from_marker(
        state, marker, pr_id="P1", stage="VERIFY", attempt_id=attempt_id,
    )
    checks = []
    for index, command in enumerate(commands):
        checks.append({
            "index": index,
            "command": command,
            "host_only": False,
            "metadata_path": str(folder / f"check-{index}.json"),
            "stdout_path": str(folder / f"check-{index}.stdout"),
            "stderr_path": str(folder / f"check-{index}.stderr"),
        })
    manifest = {
        "version": 2,
        "pr_id": "P1",
        "attempt_id": attempt_id,
        "worktree": str(repo.root),
        "result_path": str(folder / "result.json"),
        "timeout_seconds": 10,
        "redact_names": [],
        "observation": observation,
        "checks": checks,
    }
    digest = fixture_verify.write_manifest(manifest_path, manifest)
    context = fixture_verify.encode_worker_launch_context(identity, digest)
    monkeypatch.setattr(
        _sys, "argv",
        ["fixture_verify_worker", str(manifest_path), context],
    )
    evidence_dir = state / "attempt-observations" / "P1" / attempt_id
    return {
        "worker": worker,
        "state": state,
        "repo": repo,
        "folder": folder,
        "manifest_path": manifest_path,
        "observation": observation,
        "identity": identity,
        "attempt_id": attempt_id,
        "evidence_dir": evidence_dir,
    }


def _manifest_write_injector(worker, manifest_path, trigger):
    original_write = worker._write
    witness = {"failed": False, "writes": []}

    def write(path, payload):
        is_manifest = Path(path) == manifest_path
        proposed = None
        if is_manifest:
            proposed = json.loads(payload.decode("utf-8"))
            entry = proposed.get("observation", {}).get("checks", {}).get("0", {})
            if not witness["failed"] and trigger(proposed, entry):
                witness["failed"] = True
                witness["writes"].append(("failed", proposed))
                raise OSError("injected manifest persistence failure")
        original_write(path, payload)
        if is_manifest:
            witness["writes"].append(("saved", proposed))

    return write, witness


def test_f3_worker_callback_persistence_failure_is_environment_and_truthful(
    tmp_path, monkeypatch,
):
    case = _worker_manifest_case(
        tmp_path, monkeypatch,
        commands=[_py("import time; time.sleep(30)")],
    )
    worker = case["worker"]
    manifest_path = case["manifest_path"]
    folder = case["folder"]
    write, witness = _manifest_write_injector(
        worker, manifest_path,
        lambda proposed, entry: (
            entry.get("launch_state") == "LAUNCHED"
            and entry.get("launched") is True
        ),
    )
    monkeypatch.setattr(worker, "_write", write)
    assert worker.main() == 1
    assert witness["failed"] is True
    metadata = json.loads((folder / "check-0.json").read_text(encoding="utf-8"))
    assert metadata["classification"] == "ENVIRONMENT"
    assert metadata["reason"] == "VERIFY_ENVIRONMENT_FAILURE"
    assert metadata["exit_code"] is None
    summary = json.loads((folder / "result.json").read_text(encoding="utf-8"))
    assert summary["status"] == "FAILED"
    assert summary["failure_reason"] == "VERIFY_ENVIRONMENT_FAILURE"
    assert all(item["classification"] != "PASS" for item in summary["checks"])
    saved = json.loads(manifest_path.read_text(encoding="utf-8"))
    entry = saved["observation"]["checks"]["0"]
    assert entry["launch_state"] == "LAUNCHING"
    assert entry["launched"] is False
    assert entry["final"] is not None


def test_f5_worker_baseline_and_launching_persistence_failures_refuse_child(
    tmp_path, monkeypatch,
):
    for name, trigger_state in (
        ("baseline", "PREPARED"),
        ("launching", "LAUNCHING"),
    ):
        case_dir = tmp_path / name
        case_dir.mkdir()
        marker = case_dir / "check-ran"
        command = _py(
            "import pathlib; pathlib.Path(" + repr(str(marker)) + ").write_text('ran')",
        )
        case = _worker_manifest_case(case_dir, monkeypatch, commands=[command])
        worker = case["worker"]
        observation = case["observation"]

        def trigger(proposed, entry, expected=trigger_state):
            if expected == "PREPARED":
                return (
                    entry.get("baseline") is not None
                    and entry.get("launch_state") == "PREPARED"
                )
            return entry.get("launch_state") == expected

        write, witness = _manifest_write_injector(
            worker, case["manifest_path"], trigger,
        )
        monkeypatch.setattr(worker, "_write", write)
        assert worker.main() == 1
        assert witness["failed"] is True
        assert not marker.exists()
        metadata = json.loads(
            (case["folder"] / "check-0.json").read_text(encoding="utf-8"),
        )
        assert metadata["classification"] == "ENVIRONMENT"
        assert metadata["reason"] == "VERIFY_ENVIRONMENT_FAILURE"
        assert metadata["exit_code"] is None
        summary = json.loads(
            (case["folder"] / "result.json").read_text(encoding="utf-8"),
        )
        assert summary["status"] == "FAILED"
        assert summary["failure_reason"] == "VERIFY_ENVIRONMENT_FAILURE"
        saved = json.loads(
            case["manifest_path"].read_text(encoding="utf-8"),
        )
        check_identity = attempt_observation.check_identity(observation, 0)
        if trigger_state == "PREPARED":
            assert saved["observation"]["checks"] == {}
            incomplete = attempt_observation.read_incomplete(
                case["state"], check_identity,
                attempt_observation.attempt_name("baseline", 0),
            )
            assert incomplete is not None
            assert incomplete["reason_code"] == "BASELINE_PERSIST_FAILED"
        else:
            entry = saved["observation"]["checks"]["0"]
            assert entry["baseline"] is not None
            assert entry["final"] is None
            assert entry["launch_state"] == "PREPARED"
            assert entry["launched"] is False
            assert attempt_observation.read_snapshot(
                case["state"], check_identity,
                attempt_observation.attempt_name("final", 0),
            ) is None
            assert attempt_observation.read_snapshot(
                case["state"], check_identity,
                attempt_observation.attempt_name("baseline", 0),
            ) is not None


def test_f5_worker_manifest_retains_two_check_pins_and_ordered_results(
    tmp_path, monkeypatch,
):
    marker_zero = tmp_path / "zero-ran"
    marker_one = tmp_path / "one-ran"
    commands = [
        _py("import pathlib; pathlib.Path(" + repr(str(marker_zero)) + ").write_text('ran')"),
        _py("import pathlib; pathlib.Path(" + repr(str(marker_one)) + ").write_text('ran')"),
    ]
    case = _worker_manifest_case(tmp_path, monkeypatch, commands=commands)
    worker = case["worker"]
    observation = case["observation"]
    evidence_dir = case["evidence_dir"]
    assert worker.main() == 0
    assert marker_zero.exists()
    assert marker_one.exists()
    manifest = json.loads(
        case["manifest_path"].read_text(encoding="utf-8"),
    )
    saved = manifest["observation"]
    assert list(saved["checks"]) == ["0", "1"]
    for index in (0, 1):
        entry = saved["checks"][str(index)]
        check_identity = attempt_observation.check_identity(observation, index)
        baseline, baseline_pin = attempt_observation.read_snapshot(
            case["state"], check_identity,
            attempt_observation.attempt_name("baseline", index),
        )
        final, final_pin = attempt_observation.read_snapshot(
            case["state"], check_identity,
            attempt_observation.attempt_name("final", index),
        )
        assert entry["baseline"] == baseline_pin
        assert entry["final"] == final_pin
        assert entry["launch_state"] == "LAUNCHED"
        assert entry["launched"] is True
        assert not (
            evidence_dir / f"check-{index}-final-incomplete.json"
        ).exists()
        attempt_observation.read_comparison(
            case["state"], check_identity,
            attempt_observation.attempt_name("comparison", index),
            baseline, baseline_pin, final, final_pin,
        )
        metadata = json.loads(
            (case["folder"] / f"check-{index}.json").read_text(encoding="utf-8"),
        )
        assert metadata["index"] == index
        assert metadata["classification"] == "PASS"
        assert metadata["reason"] == "CHECK_PASSED"
        assert metadata["exit_code"] == 0
    summary = json.loads(
        (case["folder"] / "result.json").read_text(encoding="utf-8"),
    )
    assert summary["status"] == "COMPLETE"
    assert [item["index"] for item in summary["checks"]] == [0, 1]
    assert [item["classification"] for item in summary["checks"]] == ["PASS", "PASS"]


def test_f5_worker_final_pin_persistence_failure_records_incomplete(
    tmp_path, monkeypatch,
):
    marker = tmp_path / "check-ran"
    command = _py(
        "import pathlib; pathlib.Path(" + repr(str(marker)) + ").write_text('ran')",
    )
    case = _worker_manifest_case(tmp_path, monkeypatch, commands=[command])
    worker = case["worker"]
    observation = case["observation"]
    evidence_dir = case["evidence_dir"]
    write, witness = _manifest_write_injector(
        worker, case["manifest_path"],
        lambda proposed, entry: entry.get("final") is not None,
    )
    monkeypatch.setattr(worker, "_write", write)
    assert worker.main() == 0
    assert witness["failed"] is True
    assert marker.exists()
    saved_states = [
        payload["observation"]["checks"].get("0", {})
        for status, payload in witness["writes"]
        if status == "saved"
    ]
    assert any(
        entry.get("baseline") is not None
        and entry.get("launch_state") == "PREPARED"
        for entry in saved_states
    )
    assert any(
        entry.get("launch_state") == "LAUNCHING"
        for entry in saved_states
    )
    assert any(
        entry.get("launch_state") == "LAUNCHED"
        and entry.get("launched") is True
        and entry.get("final") is None
        for entry in saved_states
    )
    check_identity = attempt_observation.check_identity(observation, 0)
    final_snapshot = attempt_observation.read_snapshot(
        case["state"], check_identity,
        attempt_observation.attempt_name("final", 0),
    )
    assert final_snapshot is not None
    incomplete = attempt_observation.read_incomplete(
        case["state"], check_identity,
        attempt_observation.attempt_name("final", 0),
    )
    assert incomplete is not None
    assert incomplete["reason_code"] == "FINAL_PERSIST_FAILED"
    assert not (
        evidence_dir / attempt_observation.attempt_name("comparison", 0)
    ).exists()
    saved = json.loads(
        case["manifest_path"].read_text(encoding="utf-8"),
    )
    entry = saved["observation"]["checks"]["0"]
    assert entry["baseline"] is not None
    assert entry["final"] is None
    assert entry["launch_state"] == "LAUNCHED"
    assert entry["launched"] is True
    metadata = json.loads(
        (case["folder"] / "check-0.json").read_text(encoding="utf-8"),
    )
    assert metadata["classification"] == "PASS"
    assert metadata["reason"] == "CHECK_PASSED"
    assert metadata["exit_code"] == 0
    summary = json.loads(
        (case["folder"] / "result.json").read_text(encoding="utf-8"),
    )
    assert summary["status"] == "COMPLETE"
    assert [item["classification"] for item in summary["checks"]] == ["PASS"]


def test_f5_worker_final_pin_failure_does_not_leak_to_next_check(
    tmp_path, monkeypatch,
):
    marker_zero = tmp_path / "zero-ran"
    marker_one = tmp_path / "one-ran"
    commands = [
        _py("import pathlib; pathlib.Path(" + repr(str(marker_zero)) + ").write_text('ran')"),
        _py("import pathlib; pathlib.Path(" + repr(str(marker_one)) + ").write_text('ran')"),
    ]
    case = _worker_manifest_case(tmp_path, monkeypatch, commands=commands)
    worker = case["worker"]
    observation = case["observation"]
    evidence_dir = case["evidence_dir"]
    write, witness = _manifest_write_injector(
        worker, case["manifest_path"],
        lambda proposed, entry: entry.get("final") is not None,
    )
    monkeypatch.setattr(worker, "_write", write)
    assert worker.main() == 0
    assert witness["failed"] is True
    assert marker_zero.exists()
    assert marker_one.exists()
    check_zero = attempt_observation.check_identity(observation, 0)
    check_one = attempt_observation.check_identity(observation, 1)
    incomplete = attempt_observation.read_incomplete(
        case["state"], check_zero,
        attempt_observation.attempt_name("final", 0),
    )
    assert incomplete is not None
    assert incomplete["reason_code"] == "FINAL_PERSIST_FAILED"
    assert not (
        evidence_dir / attempt_observation.attempt_name("comparison", 0)
    ).exists()
    assert attempt_observation.read_snapshot(
        case["state"], check_zero,
        attempt_observation.attempt_name("final", 0),
    ) is not None
    first_baseline, first_baseline_pin = attempt_observation.read_snapshot(
        case["state"], check_one,
        attempt_observation.attempt_name("baseline", 1),
    )
    first_final, first_final_pin = attempt_observation.read_snapshot(
        case["state"], check_one,
        attempt_observation.attempt_name("final", 1),
    )
    attempt_observation.read_comparison(
        case["state"], check_one,
        attempt_observation.attempt_name("comparison", 1),
        first_baseline, first_baseline_pin,
        first_final, first_final_pin,
    )
    saved = json.loads(
        case["manifest_path"].read_text(encoding="utf-8"),
    )
    saved_checks = saved["observation"]["checks"]
    assert saved_checks["0"]["final"] is None
    assert saved_checks["0"]["baseline"] is not None
    assert saved_checks["1"]["baseline"] == first_baseline_pin
    assert saved_checks["1"]["final"] == first_final_pin
    assert saved_checks["1"]["launch_state"] == "LAUNCHED"
    summary = json.loads(
        (case["folder"] / "result.json").read_text(encoding="utf-8"),
    )
    assert summary["status"] == "COMPLETE"
    assert [item["index"] for item in summary["checks"]] == [0, 1]
    assert [item["classification"] for item in summary["checks"]] == ["PASS", "PASS"]


def test_f5_recovery_preserves_saved_final_incomplete_without_recapture(
    tmp_path, monkeypatch, fast_collectors,
):
    _patch_scope(monkeypatch)
    orchestrator, repo, _record, identity, directory = _full_reconcile_case(
        tmp_path, monkeypatch, stage="VERIFY", checks=("true",),
    )
    orchestrator._capture_attempt_observation_final("P1", repo.root)
    record = orchestrator.entry("P1")["execution"]
    attempt_id = record["id"]
    check_identity = attempt_observation.check_identity(identity, 0)
    artifact_folder = orchestrator.artifact("P1") / f"verify-{attempt_id}"
    artifact_folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    artifact_folder.chmod(0o700)
    check_dir = check_artifacts.path_for(artifact_folder / "check-0")
    check_dir.mkdir(mode=0o700)
    check_dir.chmod(0o700)
    targets = [
        {"kind": "WORKTREE", "path": str(repo.root)},
        {"kind": "CHECK_DIR", "path": str(check_dir)},
    ]
    baseline_pin, _ = attempt_observation.capture_and_write_snapshot(
        orchestrator.state_dir, check_identity,
        attempt_observation.attempt_name("baseline", 0),
        attempt_observation.PHASE_BASELINE, targets,
    )
    final_pin, _ = attempt_observation.capture_and_write_snapshot(
        orchestrator.state_dir, check_identity,
        attempt_observation.attempt_name("final", 0),
        attempt_observation.PHASE_FINAL, targets,
    )
    attempt_observation.write_incomplete(
        orchestrator.state_dir, check_identity,
        attempt_observation.attempt_name("final", 0),
        "FINAL_PERSIST_FAILED",
    )
    metadata_path = artifact_folder / "check-0.json"
    metadata_bytes = json.dumps({
        "index": 0, "command": "true", "exit_code": 0,
        "classification": "PASS", "reason": "CHECK_PASSED",
        "stdout_path": str(artifact_folder / "check-0.stdout"),
        "stderr_path": str(artifact_folder / "check-0.stderr"),
    }, indent=2, sort_keys=True).encode("utf-8") + b"\n"
    metadata_path.write_bytes(metadata_bytes)
    metadata_path.chmod(0o600)
    result_path = artifact_folder / "result.json"
    result_bytes = json.dumps({
        "version": 1, "status": "COMPLETE",
        "checks": [{
            "index": 0, "exit_code": 0, "classification": "PASS",
            "reason": "CHECK_PASSED",
        }],
    }, indent=2, sort_keys=True).encode("utf-8") + b"\n"
    result_path.write_bytes(result_bytes)
    result_path.chmod(0o600)
    updated = attempt_observation.set_check_entry(
        record["attempt_observation"], 0,
        baseline_pin=baseline_pin, launched=True, launch_state="LAUNCHED",
    )
    orchestrator._update_attempt("P1", attempt_observation=updated)
    observation = attempt_observation.manifest_observation_identity(
        orchestrator.state_dir, updated, pr_id="P1", stage="VERIFY",
        attempt_id=attempt_id,
    )
    manifest_path = artifact_folder / "checks.json"
    manifest = {
        "version": 2,
        "pr_id": "P1",
        "attempt_id": attempt_id,
        "worktree": str(repo.root),
        "result_path": str(result_path),
        "timeout_seconds": 10,
        "redact_names": [],
        "observation": observation,
        "checks": [{
            "index": 0,
            "command": "true",
            "host_only": False,
            "metadata_path": str(metadata_path),
            "stdout_path": str(artifact_folder / "check-0.stdout"),
            "stderr_path": str(artifact_folder / "check-0.stderr"),
        }],
    }
    attempt_observation.update_manifest_observation_check(
        manifest_path, observation, manifest, index=0,
        baseline_pin=baseline_pin, launched=True, launch_state="LAUNCHED",
    )
    manifest_path.write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    manifest_path.chmod(0o600)
    final_path = directory / attempt_observation.attempt_name("final", 0)
    incomplete_path = directory / "check-0-final-incomplete.json"
    final_bytes = final_path.read_bytes()
    incomplete_bytes = incomplete_path.read_bytes()
    manifest_bytes = manifest_path.read_bytes()
    calls_before = len(fast_collectors)
    with engine.single_runner(orchestrator.state_dir):
        RecoveryCoordinator(orchestrator)._reconcile_attempt_observations()
    assert len(fast_collectors) == calls_before
    assert final_path.read_bytes() == final_bytes
    assert incomplete_path.read_bytes() == incomplete_bytes
    assert attempt_observation.read_incomplete(
        orchestrator.state_dir, check_identity,
        attempt_observation.attempt_name("final", 0),
    )["reason_code"] == "FINAL_PERSIST_FAILED"
    assert not (directory / "check-0-recovery-final.json").exists()
    assert metadata_path.read_bytes() == metadata_bytes
    assert result_path.read_bytes() == result_bytes
    assert manifest_path.read_bytes() == manifest_bytes
    baseline, saved_baseline_pin = attempt_observation.read_snapshot(
        orchestrator.state_dir, check_identity,
        attempt_observation.attempt_name("baseline", 0),
    )
    final, saved_final_pin = attempt_observation.read_snapshot(
        orchestrator.state_dir, check_identity,
        attempt_observation.attempt_name("final", 0),
    )
    assert saved_baseline_pin == baseline_pin
    assert saved_final_pin == final_pin
    attempt_observation.read_comparison(
        orchestrator.state_dir, check_identity,
        attempt_observation.attempt_name("comparison", 0),
        baseline, baseline_pin, final, final_pin,
    )


def test_f3_check_consumer_out_of_range_foreign_and_conflicting_state(
    tmp_path, monkeypatch, fast_collectors,
):
    _patch_scope(monkeypatch)
    cases = ("out-of-range", "foreign-manifest", "conflicting-state")
    for name in cases:
        case = tmp_path / name
        case.mkdir()
        orchestrator, repo, record, identity, directory = _full_reconcile_case(
            case, monkeypatch, stage="VERIFY", checks=("true",),
        )
        attempt_id = record["id"]
        artifact_folder = (
            orchestrator.artifact("P1") / f"verify-{attempt_id}"
        )
        artifact_folder.mkdir(parents=True, mode=0o700, exist_ok=True)
        artifact_folder.chmod(0o700)
        if name == "out-of-range":
            out_identity = attempt_observation.check_identity(identity, 1)
            attempt_observation.capture_and_write_snapshot(
                orchestrator.state_dir, out_identity,
                "check-1-baseline.json", "BASELINE",
                [{"kind": "WORKTREE", "path": str(repo.root)}],
            )
            with engine.single_runner(orchestrator.state_dir):
                RecoveryCoordinator(orchestrator)._reconcile_attempt_observations()
            assert (
                directory / "check-1-baseline-incomplete.json"
            ).is_file()
            assert not (directory / "check-1-recovery-final.json").exists()
            assert not (directory / "check-1-comparison.json").exists()
            continue
        check_identity = attempt_observation.check_identity(identity, 0)
        check_dir = artifact_folder / "check-0-artifacts"
        check_dir.mkdir(mode=0o700)
        check_dir.chmod(0o700)
        baseline_pin, _ = attempt_observation.capture_and_write_snapshot(
            orchestrator.state_dir, check_identity,
            "check-0-baseline.json", "BASELINE", [
                {"kind": "WORKTREE", "path": str(repo.root)},
                {"kind": "CHECK_DIR", "path": str(check_dir)},
            ],
        )
        configured_checks = orchestrator._fixture_check_entries(
            "P1", orchestrator.config["prs"][0], attempt_id,
        )
        if name == "foreign-manifest":
            manifest_observation = attempt_observation.manifest_observation_identity(
                orchestrator.state_dir, record["attempt_observation"],
                pr_id="P1", stage="VERIFY", attempt_id=attempt_id,
            )
            manifest_observation["nonce"] = "0" * 32
            manifest_path = artifact_folder / "checks.json"
            manifest_path.write_text(json.dumps({
                "version": 2,
                "pr_id": "P1",
                "attempt_id": attempt_id,
                "worktree": str(repo.root),
                "result_path": str(artifact_folder / "result.json"),
                "timeout_seconds": 10,
                "redact_names": [],
                "checks": configured_checks,
                "observation": manifest_observation,
            }) + "\n", encoding="utf-8")
            with engine.single_runner(orchestrator.state_dir):
                RecoveryCoordinator(orchestrator)._reconcile_attempt_observations()
            incomplete = attempt_observation.read_incomplete(
                orchestrator.state_dir, check_identity, "check-0-final.json",
            )
            assert incomplete is not None
            assert incomplete["reason_code"] == "IDENTITY_INVALID"
            assert not (directory / "check-0-comparison.json").exists()
            continue
        # Matching identity but conflicting baseline pin across marker/manifest.
        manifest_observation = attempt_observation.manifest_observation_identity(
            orchestrator.state_dir, record["attempt_observation"],
            pr_id="P1", stage="VERIFY", attempt_id=attempt_id,
        )
        manifest_observation["checks"] = {"0": {
            "baseline": {"sha256": "f" * 64, "size_bytes": 99},
            "final": None,
            "launched": True,
            "launch_state": "LAUNCHED",
        }}
        manifest_path = artifact_folder / "checks.json"
        manifest_path.write_text(json.dumps({
            "version": 2,
            "pr_id": "P1",
            "attempt_id": attempt_id,
            "worktree": str(repo.root),
            "result_path": str(artifact_folder / "result.json"),
            "timeout_seconds": 10,
            "redact_names": [],
            "checks": configured_checks,
            "observation": manifest_observation,
        }) + "\n", encoding="utf-8")
        updated = attempt_observation.set_check_entry(
            record["attempt_observation"], 0,
            baseline_pin=baseline_pin, launched=False,
            launch_state="PREPARED",
        )
        orchestrator._update_attempt("P1", attempt_observation=updated)
        with engine.single_runner(orchestrator.state_dir):
            RecoveryCoordinator(orchestrator)._reconcile_attempt_observations()
        incomplete = attempt_observation.read_incomplete(
            orchestrator.state_dir, check_identity, "check-0-baseline.json",
        )
        assert incomplete is not None
        assert incomplete["reason_code"] == "EVIDENCE_CONFLICT"
        assert not (directory / "check-0-recovery-final.json").exists()
        assert not (directory / "check-0-comparison.json").exists()


def test_f5_observation_entry_requires_live_lock_even_when_path_absent(
    tmp_path, monkeypatch, fast_collectors,
):
    for name in ("direct", "full"):
        case = tmp_path / name
        case.mkdir()
        orchestrator, repo, record, identity, directory = _full_reconcile_case(
            case, monkeypatch,
        )
        lock_path = orchestrator.state_dir / "runner.lock"
        assert not lock_path.exists()
        with pytest.raises(
            engine.StopWorkflow, match="RECOVERY_OBSERVATION_LOCK_REQUIRED",
        ):
            if name == "direct":
                RecoveryCoordinator(orchestrator)._reconcile_attempt_observations()
            else:
                RecoveryCoordinator(orchestrator).reconcile()
        assert not (directory / "attempt-recovery-final.json").exists()
        assert not (directory / "attempt-comparison.json").exists()
        with engine.single_runner(orchestrator.state_dir):
            RecoveryCoordinator(orchestrator).reconcile()
        assert (directory / "attempt-recovery-final.json").is_file()
        assert (directory / "attempt-comparison.json").is_file()
        # A displaced lock path loses authority before any new observation write.
        second = tmp_path / f"{name}-displaced"
        second.mkdir()
        orchestrator2, repo2, record2, identity2, directory2 = _full_reconcile_case(
            second, monkeypatch,
        )
        with engine.single_runner(orchestrator2.state_dir):
            (orchestrator2.state_dir / "runner.lock").rename(
                orchestrator2.state_dir / "runner.lock.displaced",
            )
            with pytest.raises(
                engine.StopWorkflow,
                match="RECOVERY_OBSERVATION_LOCK_REQUIRED",
            ):
                RecoveryCoordinator(orchestrator2)._reconcile_attempt_observations()
        assert not (directory2 / "attempt-recovery-final.json").exists()
        assert not (directory2 / "attempt-comparison.json").exists()


# ---------------------------------------------------------------------------
# FIXTURE-07-C fixup 6: manifest identity binding and recovery target checks
# ---------------------------------------------------------------------------


def _f2_completed_attempt(orchestrator, repo):
    orchestrator._capture_attempt_observation_final("P1", repo.root)


def _f2_check_setup(tmp_path, monkeypatch, *, checks=("true",)):
    orchestrator, repo, record, identity, directory = _full_reconcile_case(
        tmp_path, monkeypatch, stage="VERIFY", checks=checks,
    )
    attempt_id = record["id"]
    artifact_folder = orchestrator.artifact("P1") / f"verify-{attempt_id}"
    artifact_folder.mkdir(parents=True, mode=0o700, exist_ok=True)
    artifact_folder.chmod(0o700)
    metadata_path = artifact_folder / "check-0.json"
    metadata_bytes = b'{"preserved": "metadata"}\n'
    metadata_path.write_bytes(metadata_bytes)
    metadata_path.chmod(0o600)
    result_path = artifact_folder / "result.json"
    result_bytes = b'{"preserved": "result"}\n'
    result_path.write_bytes(result_bytes)
    result_path.chmod(0o600)
    check_identity = attempt_observation.check_identity(identity, 0)
    check_dir = check_artifacts.path_for(artifact_folder / "check-0")
    check_dir.mkdir(mode=0o700)
    check_dir.chmod(0o700)
    matching_targets = [
        {"kind": "WORKTREE", "path": str(repo.root)},
        {"kind": "CHECK_DIR", "path": str(check_dir)},
    ]
    return {
        "orchestrator": orchestrator,
        "repo": repo,
        "record": record,
        "identity": identity,
        "directory": directory,
        "attempt_id": attempt_id,
        "artifact_folder": artifact_folder,
        "metadata_path": metadata_path,
        "metadata_bytes": metadata_bytes,
        "result_path": result_path,
        "result_bytes": result_bytes,
        "check_identity": check_identity,
        "check_dir": check_dir,
        "matching_targets": matching_targets,
        "manifest_path": artifact_folder / "checks.json",
        "state_path": orchestrator.state_dir / "state.json",
        "journal_path": orchestrator.state_dir / "attempts" / "P1" / f"{attempt_id}.json",
    }


def _f2_manifest(case, *, worktree: str | None = None, observation=None):
    return {
        "version": 2,
        "pr_id": "P1",
        "attempt_id": case["attempt_id"],
        "worktree": str(case["repo"].root) if worktree is None else worktree,
        "result_path": str(case["artifact_folder"] / "result.json"),
        "timeout_seconds": 20,
        "redact_names": [],
        "observation": observation,
        "checks": [{
            "index": 0,
            "command": "true",
            "host_only": False,
            "metadata_path": str(case["artifact_folder"] / "check-0.json"),
            "stdout_path": str(case["artifact_folder"] / "check-0.stdout"),
            "stderr_path": str(case["artifact_folder"] / "check-0.stderr"),
        }],
    }


def _f2_pin_check(case, baseline_pin, *, launched=True, launch_state="LAUNCHED"):
    updated = attempt_observation.set_check_entry(
        case["record"]["attempt_observation"], 0,
        baseline_pin=baseline_pin, launched=launched,
        launch_state=launch_state,
    )
    case["orchestrator"]._update_attempt("P1", attempt_observation=updated)
    case["record"] = case["orchestrator"].entry("P1")["execution"]
    return updated


def _f2_track_raw_targets(monkeypatch):
    seen: list[list[dict]] = []
    original = attempt_observation.collect_linux_processes

    def spy(targets):
        seen.append(json.loads(json.dumps(list(targets))))
        return original(targets)

    monkeypatch.setattr(attempt_observation, "collect_linux_processes", spy)
    return seen


def _f2_reconcile(case):
    with engine.single_runner(case["orchestrator"].state_dir):
        RecoveryCoordinator(case["orchestrator"])._reconcile_attempt_observations()


def _f2_assert_preserved(case, *, state_before, journal_before, baseline_before,
                         extra_bytes=()):
    assert case["state_path"].read_bytes() == state_before
    assert case["journal_path"].read_bytes() == journal_before
    assert (case["directory"] / "check-0-baseline.json").read_bytes() == baseline_before
    assert case["metadata_path"].read_bytes() == case["metadata_bytes"]
    assert case["result_path"].read_bytes() == case["result_bytes"]
    for path, data in extra_bytes:
        assert path.read_bytes() == data


def test_f2_stale_manifest_worktree_and_record_worktree_mismatch_refused(
    tmp_path, monkeypatch, fast_collectors,
):
    _patch_scope(monkeypatch)
    # Stale manifest worktree: pinned check baseline matches selected target,
    # but the manifest's worktree differs. No new capture or comparison runs.
    stale_case = tmp_path / "stale-manifest"
    stale_case.mkdir()
    case = _f2_check_setup(stale_case, monkeypatch)
    _f2_completed_attempt(case["orchestrator"], case["repo"])
    baseline_pin, _ = attempt_observation.capture_and_write_snapshot(
        case["orchestrator"].state_dir, case["check_identity"],
        "check-0-baseline.json", "BASELINE", case["matching_targets"],
    )
    updated = _f2_pin_check(case, baseline_pin)
    stale = tmp_path / "stale-worktree"
    stale.mkdir(mode=0o700)
    stale.chmod(0o700)
    observation = attempt_observation.manifest_observation_identity(
        case["orchestrator"].state_dir, updated, pr_id="P1",
        stage="VERIFY", attempt_id=case["attempt_id"],
    )
    manifest = _f2_manifest(case, worktree=str(stale), observation=observation)
    attempt_observation.update_manifest_observation_check(
        case["manifest_path"], observation, manifest, index=0,
        baseline_pin=baseline_pin, launched=True, launch_state="LAUNCHED",
    )
    manifest_bytes = json.dumps(manifest, sort_keys=True).encode("utf-8") + b"\n"
    case["manifest_path"].write_bytes(manifest_bytes)
    case["manifest_path"].chmod(0o600)
    baseline_before = (case["directory"] / "check-0-baseline.json").read_bytes()
    state_before = case["state_path"].read_bytes()
    journal_before = case["journal_path"].read_bytes()
    seen = _f2_track_raw_targets(monkeypatch)
    calls_before = len(fast_collectors)
    _f2_reconcile(case)
    assert len(fast_collectors) == calls_before
    assert not any(
        stale in [target.get("path") for target in batch] for batch in seen
    )
    assert not (case["directory"] / "check-0-recovery-final.json").exists()
    assert not (case["directory"] / "check-0-comparison.json").exists()
    incomplete = attempt_observation.read_incomplete(
        case["orchestrator"].state_dir, case["check_identity"],
        "check-0-final.json",
    )
    assert incomplete is not None
    assert incomplete["reason_code"] == "TARGET_MISMATCH"
    _f2_assert_preserved(
        case, state_before=state_before, journal_before=journal_before,
        baseline_before=baseline_before,
        extra_bytes=((case["manifest_path"], manifest_bytes),),
    )

    # Saved record.worktree conflict is rejected before accepting an
    # attempt-level saved final or publishing its comparison.
    record_case = tmp_path / "record-mismatch"
    record_case.mkdir()
    case = _f2_check_setup(record_case, monkeypatch)
    _f2_completed_attempt(case["orchestrator"], case["repo"])
    case["orchestrator"]._update_attempt("P1", worktree=str(stale))
    case["record"] = case["orchestrator"].entry("P1")["execution"]
    baseline_pin = case["record"]["attempt_observation"]["baseline"]
    assert baseline_pin is not None
    attempt_final_path = case["directory"] / "attempt-final.json"
    attempt_comparison_path = case["directory"] / "attempt-comparison.json"
    final_before = attempt_final_path.read_bytes()
    comparison_before = attempt_comparison_path.read_bytes()
    base_before = (case["directory"] / "attempt-baseline.json").read_bytes()
    state_before = case["state_path"].read_bytes()
    journal_before = case["journal_path"].read_bytes()
    calls_before = len(fast_collectors)
    _f2_reconcile(case)
    assert len(fast_collectors) == calls_before
    assert attempt_final_path.read_bytes() == final_before
    assert attempt_comparison_path.read_bytes() == comparison_before
    assert (case["directory"] / "attempt-baseline.json").read_bytes() == base_before
    assert attempt_observation.read_incomplete(
        case["orchestrator"].state_dir, case["identity"],
        "attempt-baseline.json",
    )["reason_code"] == "TARGET_MISMATCH"
    assert case["state_path"].read_bytes() == state_before
    assert case["journal_path"].read_bytes() == journal_before


def test_f2_pinned_baseline_target_mismatch_refused_missing_final(
    tmp_path, monkeypatch, fast_collectors,
):
    _patch_scope(monkeypatch)
    stale = tmp_path / "stale-target"
    stale.mkdir(mode=0o700)
    stale.chmod(0o700)
    for name in ("worktree", "check-dir"):
        case_dir = tmp_path / name
        case_dir.mkdir()
        case = _f2_check_setup(case_dir, monkeypatch)
        _f2_completed_attempt(case["orchestrator"], case["repo"])
        wrong = (
            [{"kind": "WORKTREE", "path": str(stale)},
             {"kind": "CHECK_DIR", "path": str(case["check_dir"])}]
            if name == "worktree" else
            [{"kind": "WORKTREE", "path": str(case["repo"].root)},
             {"kind": "CHECK_DIR", "path": str(stale)}]
        )
        baseline_pin, _ = attempt_observation.capture_and_write_snapshot(
            case["orchestrator"].state_dir, case["check_identity"],
            "check-0-baseline.json", "BASELINE", wrong,
        )
        _f2_pin_check(case, baseline_pin)
        baseline_before = (case["directory"] / "check-0-baseline.json").read_bytes()
        state_before = case["state_path"].read_bytes()
        journal_before = case["journal_path"].read_bytes()
        seen = _f2_track_raw_targets(monkeypatch)
        calls_before = len(fast_collectors)
        _f2_reconcile(case)
        assert len(fast_collectors) == calls_before
        assert not any(
            stale in [target.get("path") for target in batch] for batch in seen
        )
        assert not (case["directory"] / "check-0-recovery-final.json").exists()
        assert not (case["directory"] / "check-0-comparison.json").exists()
        incomplete = attempt_observation.read_incomplete(
            case["orchestrator"].state_dir, case["check_identity"],
            "check-0-baseline.json",
        )
        assert incomplete is not None
        assert incomplete["reason_code"] == "TARGET_MISMATCH"
        _f2_assert_preserved(
            case, state_before=state_before, journal_before=journal_before,
            baseline_before=baseline_before,
        )


def test_f2_saved_normal_and_recovery_final_target_mismatch_refused(
    tmp_path, monkeypatch, fast_collectors,
):
    _patch_scope(monkeypatch)
    stale = tmp_path / "stale-final-target"
    stale.mkdir(mode=0o700)
    stale.chmod(0o700)
    for name, final_name, phase, wrong_targets in (
        (
            "normal-final",
            "check-0-final.json",
            "FINAL",
            [{"kind": "WORKTREE", "path": str(stale)},
             {"kind": "CHECK_DIR", "path": str(stale)}],
        ),
        (
            "recovery-final",
            "check-0-recovery-final.json",
            "RECOVERY_FINAL",
            [{"kind": "WORKTREE", "path": str(stale)}],
        ),
    ):
        case_dir = tmp_path / name
        case_dir.mkdir()
        case = _f2_check_setup(case_dir, monkeypatch)
        _f2_completed_attempt(case["orchestrator"], case["repo"])
        baseline_pin, _ = attempt_observation.capture_and_write_snapshot(
            case["orchestrator"].state_dir, case["check_identity"],
            "check-0-baseline.json", "BASELINE", case["matching_targets"],
        )
        _f2_pin_check(case, baseline_pin)
        attempt_observation.capture_and_write_snapshot(
            case["orchestrator"].state_dir, case["check_identity"],
            final_name, phase, wrong_targets,
        )
        baseline_before = (case["directory"] / "check-0-baseline.json").read_bytes()
        final_before = (case["directory"] / final_name).read_bytes()
        state_before = case["state_path"].read_bytes()
        journal_before = case["journal_path"].read_bytes()
        seen = _f2_track_raw_targets(monkeypatch)
        calls_before = len(fast_collectors)
        _f2_reconcile(case)
        assert len(fast_collectors) == calls_before
        assert not any(
            stale in [target.get("path") for target in batch] for batch in seen
        )
        assert not (case["directory"] / "check-0-comparison.json").exists()
        incomplete = attempt_observation.read_incomplete(
            case["orchestrator"].state_dir, case["check_identity"],
            final_name,
        )
        assert incomplete is not None
        assert incomplete["reason_code"] == "TARGET_MISMATCH"
        _f2_assert_preserved(
            case, state_before=state_before, journal_before=journal_before,
            baseline_before=baseline_before,
            extra_bytes=((case["directory"] / final_name, final_before),),
        )


def test_f2_attempt_level_saved_final_target_mismatch_refused(
    tmp_path, monkeypatch, fast_collectors,
):
    _patch_scope(monkeypatch)
    stale = tmp_path / "stale-attempt-final"
    stale.mkdir(mode=0o700)
    stale.chmod(0o700)
    orchestrator, repo, record, identity, directory = _full_reconcile_case(
        tmp_path, monkeypatch, stage="VERIFY", checks=("true",),
    )
    baseline_pin = record["attempt_observation"]["baseline"]
    assert baseline_pin is not None
    stale_pin, _ = attempt_observation.capture_and_write_snapshot(
        orchestrator.state_dir, identity, "attempt-final.json", "FINAL",
        [{"kind": "WORKTREE", "path": str(stale)}],
    )
    updated = attempt_observation.set_attempt_final_pin(
        record["attempt_observation"], stale_pin,
    )
    orchestrator._update_attempt("P1", attempt_observation=updated)
    baseline_before = (directory / "attempt-baseline.json").read_bytes()
    final_before = (directory / "attempt-final.json").read_bytes()
    state_path = orchestrator.state_dir / "state.json"
    journal_path = orchestrator.state_dir / "attempts" / "P1" / f"{record['id']}.json"
    state_before = state_path.read_bytes()
    journal_before = journal_path.read_bytes()
    seen = _f2_track_raw_targets(monkeypatch)
    calls_before = len(fast_collectors)
    with engine.single_runner(orchestrator.state_dir):
        RecoveryCoordinator(orchestrator)._reconcile_attempt_observations()
    assert len(fast_collectors) == calls_before
    assert not any(
        stale in [target.get("path") for target in batch] for batch in seen
    )
    assert (directory / "attempt-baseline.json").read_bytes() == baseline_before
    assert (directory / "attempt-final.json").read_bytes() == final_before
    assert not (directory / "attempt-comparison.json").exists()
    incomplete = attempt_observation.read_incomplete(
        orchestrator.state_dir, identity, "attempt-final.json",
    )
    assert incomplete is not None
    assert incomplete["reason_code"] == "TARGET_MISMATCH"
    assert state_path.read_bytes() == state_before
    assert journal_path.read_bytes() == journal_before


def test_f2_matching_check_targets_capture_once_and_reuse(
    tmp_path, monkeypatch, fast_collectors,
):
    _patch_scope(monkeypatch)
    case = _f2_check_setup(tmp_path, monkeypatch)
    _f2_completed_attempt(case["orchestrator"], case["repo"])
    baseline_pin, _ = attempt_observation.capture_and_write_snapshot(
        case["orchestrator"].state_dir, case["check_identity"],
        "check-0-baseline.json", "BASELINE", case["matching_targets"],
    )
    _f2_pin_check(case, baseline_pin)
    baseline_before = (case["directory"] / "check-0-baseline.json").read_bytes()
    state_before = case["state_path"].read_bytes()
    journal_before = case["journal_path"].read_bytes()
    calls_before = len(fast_collectors)
    _f2_reconcile(case)
    assert len(fast_collectors) == calls_before + 2
    final_path = case["directory"] / "check-0-recovery-final.json"
    comparison_path = case["directory"] / "check-0-comparison.json"
    assert final_path.is_file() and comparison_path.is_file()
    baseline, baseline_read_pin = attempt_observation.read_snapshot(
        case["orchestrator"].state_dir, case["check_identity"],
        "check-0-baseline.json",
    )
    final, final_pin = attempt_observation.read_snapshot(
        case["orchestrator"].state_dir, case["check_identity"],
        "check-0-recovery-final.json",
    )
    attempt_observation.read_comparison(
        case["orchestrator"].state_dir, case["check_identity"],
        "check-0-comparison.json", baseline, baseline_read_pin, final, final_pin,
    )
    final_bytes = final_path.read_bytes()
    comparison_bytes = comparison_path.read_bytes()
    calls_after_first = len(fast_collectors)
    _f2_reconcile(case)
    assert len(fast_collectors) == calls_after_first
    assert final_path.read_bytes() == final_bytes
    assert comparison_path.read_bytes() == comparison_bytes
    _f2_assert_preserved(
        case, state_before=state_before, journal_before=journal_before,
        baseline_before=baseline_before,
    )


def test_f1_engine_pending_validation_binds_marker_identity(
    tmp_path, monkeypatch, fast_collectors,
):
    import sys as _sys
    from codegrinder import fixture_verify, fixture_verify_worker as worker

    _patch_scope(monkeypatch)
    case_dir = tmp_path / "pending-identity"
    case_dir.mkdir()
    orchestrator, repo, record, identity, _directory = _full_reconcile_case(
        case_dir, monkeypatch, stage="VERIFY", checks=("true",),
    )
    attempt_id = record["id"]
    pr = orchestrator.config["prs"][0]
    artifact_folder = orchestrator.artifact("P1") / f"verify-{attempt_id}"
    artifact_folder.mkdir(parents=True, mode=0o700, exist_ok=True)
    artifact_folder.chmod(0o700)
    observation = attempt_observation.manifest_observation_identity(
        orchestrator.state_dir, record["attempt_observation"],
        pr_id="P1", stage="VERIFY", attempt_id=attempt_id,
    )
    check = {
        "index": 0,
        "command": "true",
        "host_only": False,
        "metadata_path": str(artifact_folder / "check-0.json"),
        "stdout_path": str(artifact_folder / "check-0.stdout"),
        "stderr_path": str(artifact_folder / "check-0.stderr"),
    }
    manifest_path = artifact_folder / "checks.json"
    manifest = {
        "version": 2,
        "pr_id": "P1",
        "attempt_id": attempt_id,
        "worktree": str(repo.root),
        "result_path": str(artifact_folder / "result.json"),
        "timeout_seconds": 30,
        "redact_names": [],
        "observation": observation,
        "checks": [check],
    }
    manifest_digest = fixture_verify.write_manifest(manifest_path, manifest)
    context = fixture_verify.encode_worker_launch_context(identity, manifest_digest)
    saved_argv = _sys.argv
    _sys.argv = ["fixture_verify_worker", str(manifest_path), context]
    try:
        assert worker.main() == 0
    finally:
        _sys.argv = saved_argv
    artifacts, summary = fixture_verify.read_check_artifacts(
        manifest_path,
        ambient={},
        expected_pr_id="P1",
        expected_attempt_id=attempt_id,
        expected_worktree=str(repo.root),
        expected_checks=[check],
        expected_identity=identity,
    )
    pending = fixture_verify.build_pending_result(
        pr_id="P1",
        attempt_id=attempt_id,
        baseline=record.get("baseline"),
        worktree=str(repo.root),
        manifest_path=manifest_path,
        manifest_checks=[check],
        artifacts=artifacts,
        summary=summary,
        child_exit_code=0,
        process=None,
        configured_checks=[check],
    )
    validated, validated_summary = orchestrator._validate_pending_verify_result(
        pr, repo.root, record, pending,
    )
    assert validated_summary["status"] == "COMPLETE"
    assert validated[0].classification == "PASS"

    # Missing or invalid current marker on observation-bearing evidence is a
    # validation failure, never a fabricated identity or reclassified check.
    no_marker = dict(record)
    no_marker.pop(attempt_observation.MARKER_KEY)
    with pytest.raises(fixture_verify.FixtureVerifyError, match="observation identity is invalid"):
        orchestrator._validate_pending_verify_result(pr, repo.root, no_marker, pending)
    bad_marker = dict(record)
    bad_marker[attempt_observation.MARKER_KEY] = {
        **record["attempt_observation"], "nonce": "not-a-nonce",
    }
    with pytest.raises(fixture_verify.FixtureVerifyError, match="observation identity is invalid"):
        orchestrator._validate_pending_verify_result(pr, repo.root, bad_marker, pending)
    with pytest.raises(fixture_verify.FixtureVerifyError, match="observation identity is invalid"):
        orchestrator._admitted_verify_observation_identity("P1", bad_marker, attempt_id)
    with pytest.raises(fixture_verify.FixtureVerifyError, match="observation identity is invalid"):
        orchestrator._admitted_verify_observation_identity(
            "P1", no_marker, attempt_id,
        )


# ---------------------------------------------------------------------------
# FIXTURE-07-C fixup 7: present invalid recovery manifests fail closed.
# ---------------------------------------------------------------------------


def _f2_manifest_case(tmp_path, monkeypatch, *, marker_check=True,
                      complete_attempt=True):
    from codegrinder import fixture_verify
    from codegrinder.recovery import process_identity

    case = _f2_check_setup(tmp_path, monkeypatch)
    if complete_attempt:
        _f2_completed_attempt(case["orchestrator"], case["repo"])
    exited = __import__("subprocess").Popen(["true"], start_new_session=True)
    identity = process_identity(exited.pid)
    exited.wait(timeout=10)
    case["orchestrator"]._update_attempt(
        "P1", launch_state="LAUNCHED", process=identity,
    )
    case["record"] = case["orchestrator"].entry("P1")["execution"]
    baseline_pin, _ = attempt_observation.capture_and_write_snapshot(
        case["orchestrator"].state_dir, case["check_identity"],
        "check-0-baseline.json", "BASELINE", case["matching_targets"],
    )
    updated = _f2_pin_check(case, baseline_pin) if marker_check else case["record"]["attempt_observation"]
    observation = attempt_observation.manifest_observation_identity(
        case["orchestrator"].state_dir, updated, pr_id="P1",
        stage="VERIFY", attempt_id=case["attempt_id"],
    )
    manifest = _f2_manifest(case, observation=observation)
    if marker_check:
        attempt_observation.update_manifest_observation_check(
            case["manifest_path"], observation, manifest, index=0,
            baseline_pin=baseline_pin, launched=True, launch_state="LAUNCHED",
        )
    fixture_verify.write_manifest(case["manifest_path"], manifest)
    return case, manifest, baseline_pin, observation


def _f2_tree_bytes(root: Path):
    if not root.exists() and not root.is_symlink():
        return None
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file() or path.is_symlink()
    }


def _f2_admission_counts(case) -> tuple:
    entry = case["orchestrator"].entry("P1")
    return (
        entry.get("attempt_counter"),
        json.loads(json.dumps(entry.get("step_attempt_counts"))),
        json.loads(json.dumps(entry.get("step_attempt_admissions"))),
    )


def test_f2_valid_manifest_recovers_once_and_reuses_on_second_restart(
    tmp_path, monkeypatch, fast_collectors,
):
    _patch_scope(monkeypatch)
    case_dir = tmp_path / "valid"
    case_dir.mkdir()
    case, _manifest, _baseline_pin, _observation = _f2_manifest_case(
        case_dir, monkeypatch,
    )
    manifest_bytes = case["manifest_path"].read_bytes()
    baseline_path = case["directory"] / "check-0-baseline.json"
    baseline_bytes = baseline_path.read_bytes()
    state_before = case["state_path"].read_bytes()
    journal_before = case["journal_path"].read_bytes()
    calls_before = len(fast_collectors)
    _f2_reconcile(case)
    final_path = case["directory"] / "check-0-recovery-final.json"
    comparison_path = case["directory"] / "check-0-comparison.json"
    assert final_path.is_file() and comparison_path.is_file()
    assert len(fast_collectors) == calls_before + 2
    assert case["manifest_path"].read_bytes() == manifest_bytes
    assert baseline_path.read_bytes() == baseline_bytes
    assert case["metadata_path"].read_bytes() == case["metadata_bytes"]
    assert case["result_path"].read_bytes() == case["result_bytes"]
    assert case["state_path"].read_bytes() == state_before
    assert case["journal_path"].read_bytes() == journal_before
    final_bytes = final_path.read_bytes()
    comparison_bytes = comparison_path.read_bytes()
    calls_after_first = len(fast_collectors)
    _f2_reconcile(case)
    assert len(fast_collectors) == calls_after_first
    assert final_path.read_bytes() == final_bytes
    assert comparison_path.read_bytes() == comparison_bytes
    assert case["manifest_path"].read_bytes() == manifest_bytes


def test_c32_scan_log_records_only_allowlisted_target_kinds():
    import fixture_observation_child as child

    secret = "/tmp/private-secret-token"
    assert child._scan_log_line(None) == "SCAN:\n"
    assert child._scan_log_line([{"kind": "WORKTREE", "path": secret}]) == (
        "SCAN:WORKTREE\n"
    )
    line = child._scan_log_line([
        {"kind": "CHECK_DIR", "path": secret},
        {"kind": "WORKTREE", "path": secret},
        {"kind": "SECRET_KIND", "path": secret},
        {"kind": secret, "path": secret},
        "not-a-target",
    ])
    assert line == "SCAN:WORKTREE,CHECK_DIR\n"
    assert secret not in line


def test_f2_invalid_manifest_preserves_attempt_recovery_without_check_scan(
    tmp_path, monkeypatch, fast_collectors,
):
    _patch_scope(monkeypatch)
    case_dir = tmp_path / "attempt-recovery-corrupt-check-manifest"
    case_dir.mkdir()
    case, _manifest, _baseline_pin, _observation = _f2_manifest_case(
        case_dir, monkeypatch, complete_attempt=False,
    )
    manifest_path = case["manifest_path"]
    corrupt_bytes = b"{corrupt-manifest\n"
    manifest_path.write_bytes(corrupt_bytes)
    manifest_path.chmod(0o600)
    attempt_baseline_path = case["directory"] / "attempt-baseline.json"
    attempt_baseline_bytes = attempt_baseline_path.read_bytes()
    attempt_final_path = case["directory"] / "attempt-recovery-final.json"
    attempt_comparison_path = case["directory"] / "attempt-comparison.json"
    assert not (case["directory"] / "attempt-final.json").exists()
    assert not attempt_final_path.exists()
    assert not attempt_comparison_path.exists()
    baseline_path = case["directory"] / "check-0-baseline.json"
    baseline_bytes = baseline_path.read_bytes()
    state_before = case["state_path"].read_bytes()
    journal_before = case["journal_path"].read_bytes()
    counts_before = _f2_admission_counts(case)
    attempt_baseline, attempt_baseline_pin = attempt_observation.read_snapshot(
        case["orchestrator"].state_dir, case["identity"],
        "attempt-baseline.json",
        expected_phases={attempt_observation.PHASE_BASELINE},
    )
    seen = _f2_track_raw_targets(monkeypatch)
    calls_before = len(fast_collectors)
    _f2_reconcile(case)
    assert len(fast_collectors) == calls_before + 2
    expected_targets = [{"kind": "WORKTREE", "path": str(case["repo"].root)}]
    assert seen == [expected_targets]
    assert attempt_final_path.is_file() and attempt_comparison_path.is_file()
    attempt_final, attempt_final_pin = attempt_observation.read_snapshot(
        case["orchestrator"].state_dir, case["identity"],
        "attempt-recovery-final.json",
        expected_phases={attempt_observation.PHASE_RECOVERY_FINAL},
    )
    assert attempt_observation.snapshot_targets_match(
        attempt_final, expected_targets,
    )
    assert attempt_final["linux"]["targets"] == attempt_baseline["linux"]["targets"]
    attempt_observation.read_comparison(
        case["orchestrator"].state_dir, case["identity"],
        "attempt-comparison.json", attempt_baseline, attempt_baseline_pin,
        attempt_final, attempt_final_pin,
    )
    assert not (case["directory"] / "check-0-final.json").exists()
    assert not (case["directory"] / "check-0-recovery-final.json").exists()
    assert not (case["directory"] / "check-0-comparison.json").exists()
    incomplete = attempt_observation.read_incomplete(
        case["orchestrator"].state_dir, case["check_identity"],
        "check-0-final.json",
    )
    assert incomplete is not None
    assert incomplete["reason_code"] == "EVIDENCE_INVALID"
    incomplete_path = case["directory"] / "check-0-final-incomplete.json"
    incomplete_bytes = incomplete_path.read_bytes()
    extra = (
        (attempt_baseline_path, attempt_baseline_bytes),
        (manifest_path, corrupt_bytes),
    )
    _f2_assert_preserved(
        case, state_before=state_before, journal_before=journal_before,
        baseline_before=baseline_bytes, extra_bytes=extra,
    )
    assert _f2_admission_counts(case) == counts_before
    final_bytes = attempt_final_path.read_bytes()
    comparison_bytes = attempt_comparison_path.read_bytes()
    calls_after_first = len(fast_collectors)
    seen_after_first = len(seen)
    _f2_reconcile(case)
    assert len(fast_collectors) == calls_after_first
    assert len(seen) == seen_after_first
    assert attempt_final_path.read_bytes() == final_bytes
    assert attempt_comparison_path.read_bytes() == comparison_bytes
    assert incomplete_path.read_bytes() == incomplete_bytes
    assert manifest_path.read_bytes() == corrupt_bytes
    assert not (case["directory"] / "check-0-final.json").exists()
    assert not (case["directory"] / "check-0-recovery-final.json").exists()
    assert not (case["directory"] / "check-0-comparison.json").exists()
    _f2_assert_preserved(
        case, state_before=state_before, journal_before=journal_before,
        baseline_before=baseline_bytes, extra_bytes=extra,
    )
    assert _f2_admission_counts(case) == counts_before


def test_f2_present_invalid_manifest_marks_configured_slots_incomplete(
    tmp_path, monkeypatch, fast_collectors,
):
    _patch_scope(monkeypatch)
    cases = (
        "malformed-json",
        "non-object",
        "oversized",
        "unreadable",
        "symlink",
        "missing-roster",
        "short-roster",
        "altered-command",
        "altered-path",
        "invalid-row",
        "no-marker-entry",
    )
    for name in cases:
        case_dir = tmp_path / name
        case_dir.mkdir()
        marker_check = name != "no-marker-entry"
        case, manifest, _baseline_pin, _observation = _f2_manifest_case(
            case_dir, monkeypatch, marker_check=marker_check,
        )
        manifest_path = case["manifest_path"]
        valid_manifest = json.loads(json.dumps(manifest))
        manifest_bytes = manifest_path.read_bytes()
        manifest_kind = "bytes"
        manifest_link = None
        manifest_target = None
        manifest_target_bytes = None

        def rewrite(value: object) -> None:
            manifest_path.write_text(
                json.dumps(value) + "\n", encoding="utf-8",
            )
            manifest_path.chmod(0o600)

        if name in ("malformed-json", "no-marker-entry"):
            manifest_path.write_bytes(b"{not-json\n")
            manifest_path.chmod(0o600)
        elif name == "non-object":
            manifest_path.write_bytes(b"[]\n")
            manifest_path.chmod(0o600)
        elif name == "oversized":
            manifest_path.write_bytes(b"{" + b" " * (1024 * 1024 + 1))
            manifest_path.chmod(0o600)
        elif name == "unreadable":
            manifest_kind = "unreadable"
            manifest_path.chmod(0o000)
        elif name == "symlink":
            manifest_kind = "symlink"
            manifest_target = case_dir / "foreign-manifest.json"
            manifest_target.write_bytes(manifest_bytes)
            manifest_target.chmod(0o600)
            manifest_target_bytes = manifest_target.read_bytes()
            manifest_path.unlink()
            manifest_path.symlink_to(manifest_target)
            manifest_link = os.readlink(manifest_path)
        elif name == "missing-roster":
            changed = json.loads(json.dumps(valid_manifest))
            changed.pop("checks")
            rewrite(changed)
        elif name == "short-roster":
            changed = json.loads(json.dumps(valid_manifest))
            changed["checks"] = []
            rewrite(changed)
        elif name == "altered-command":
            changed = json.loads(json.dumps(valid_manifest))
            changed["checks"][0]["command"] = "false"
            rewrite(changed)
        elif name == "altered-path":
            changed = json.loads(json.dumps(valid_manifest))
            changed["checks"][0]["stderr_path"] = str(
                case["artifact_folder"] / "other.stderr",
            )
            rewrite(changed)
        else:
            changed = json.loads(json.dumps(valid_manifest))
            changed["checks"][0]["command"] = None
            rewrite(changed)
        if manifest_kind == "bytes":
            manifest_expected = manifest_path.read_bytes()
        elif manifest_kind == "unreadable":
            manifest_expected = manifest_bytes

        baseline_path = case["directory"] / "check-0-baseline.json"
        baseline_bytes = baseline_path.read_bytes()
        fixture_before = _f2_tree_bytes(case["orchestrator"].state_dir / "fixtures")
        counts_before = _f2_admission_counts(case)
        state_before = case["state_path"].read_bytes()
        journal_before = case["journal_path"].read_bytes()
        seen = _f2_track_raw_targets(monkeypatch)
        calls_before = len(fast_collectors)
        _f2_reconcile(case)
        assert len(fast_collectors) == calls_before, name
        assert not any(
            str(case["check_dir"]) in [target.get("path") for target in batch]
            for batch in seen
        ), name
        assert not (case["directory"] / "check-0-recovery-final.json").exists(), name
        assert not (case["directory"] / "check-0-comparison.json").exists(), name
        incomplete = attempt_observation.read_incomplete(
            case["orchestrator"].state_dir, case["check_identity"],
            "check-0-final.json",
        )
        assert incomplete is not None and incomplete["reason_code"] == "EVIDENCE_INVALID", name
        incomplete_bytes = (
            case["directory"] / "check-0-final-incomplete.json"
        ).read_bytes()
        assert baseline_path.read_bytes() == baseline_bytes, name
        assert case["metadata_path"].read_bytes() == case["metadata_bytes"], name
        assert case["result_path"].read_bytes() == case["result_bytes"], name
        assert case["state_path"].read_bytes() == state_before, name
        assert case["journal_path"].read_bytes() == journal_before, name
        assert _f2_admission_counts(case) == counts_before, name
        assert _f2_tree_bytes(
            case["orchestrator"].state_dir / "fixtures",
        ) == fixture_before, name

        calls_after_first = len(fast_collectors)
        _f2_reconcile(case)
        assert len(fast_collectors) == calls_after_first, name
        assert not (case["directory"] / "check-0-recovery-final.json").exists(), name
        assert not (case["directory"] / "check-0-comparison.json").exists(), name
        assert (
            case["directory"] / "check-0-final-incomplete.json"
        ).read_bytes() == incomplete_bytes, name
        assert case["state_path"].read_bytes() == state_before, name
        assert case["journal_path"].read_bytes() == journal_before, name
        assert _f2_admission_counts(case) == counts_before, name

        if manifest_kind == "bytes":
            assert not manifest_path.is_symlink(), name
            assert manifest_path.read_bytes() == manifest_expected, name
        elif manifest_kind == "symlink":
            assert manifest_path.is_symlink(), name
            assert os.readlink(manifest_path) == manifest_link, name
            assert manifest_target.read_bytes() == manifest_target_bytes, name
        else:
            assert not manifest_path.is_symlink(), name
            assert manifest_path.stat().st_mode & 0o777 == 0, name
            manifest_path.chmod(0o600)
            try:
                assert manifest_path.read_bytes() == manifest_expected, name
            finally:
                manifest_path.chmod(0o000)


# ---------------------------------------------------------------------------
# FIXTURE-07-C fixup 10: invalid admitted markers cannot downgrade to legacy.
# ---------------------------------------------------------------------------


def _journaled_invalid_marker_case(tmp_path, monkeypatch, stage="CODE"):
    _patch_scope(monkeypatch)
    repo = make_repo(tmp_path)
    coder = RecordingCoder()
    orchestrator = _orchestrator(
        tmp_path, repo, _spec(), None, coder,
        checks=[_py("print('ok')")], fixtures=False,
    )
    _seed_planned(orchestrator, stage)
    events: list[str] = []
    original_execute = coder.execute

    def execute(task):
        events.append("adapter")
        return original_execute(task)

    monkeypatch.setattr(coder, "execute", execute)

    def prepare(pid):
        events.append("prepared")
        return repo.root, "prflow/P1"

    monkeypatch.setattr(orchestrator, "prepare", prepare)
    return orchestrator, coder, repo, events


def test_review10_f1_invalid_state_marker_refuses_code_launch_before_adapter(
    tmp_path, monkeypatch, fast_collectors,
):
    orchestrator, coder, repo, events = _journaled_invalid_marker_case(
        tmp_path, monkeypatch, "CODE",
    )
    original_capture_baseline = orchestrator._capture_baseline
    injected: dict[str, object] = {}

    def capture_then_corrupt(pid, wt):
        original_capture_baseline(pid, wt)
        record = orchestrator.entry(pid)["execution"]
        journal = orchestrator._attempt_path(pid, record["id"])
        journal_record = json.loads(journal.read_text(encoding="utf-8"))
        assert journal_record["id"] == record["id"]
        assert journal_record["pr_id"] == pid
        assert journal_record["stage"] == record["stage"] == "CODE"
        original_marker = record["attempt_observation"]
        attempt_observation.validate_marker(
            original_marker, state_dir=orchestrator.state_dir,
            pr_id=pid, stage="CODE", attempt_id=record["id"],
        )
        attempt_observation.validate_marker(
            journal_record["attempt_observation"],
            state_dir=orchestrator.state_dir,
            pr_id=pid, stage="CODE", attempt_id=record["id"],
        )
        injected["attempt_id"] = record["id"]
        # Inject a malformed marker into live state only; the journaled
        # admission identity remains valid and unchanged.
        record["attempt_observation"] = {
            **original_marker, "nonce": "not-a-nonce",
        }

    monkeypatch.setattr(orchestrator, "_capture_baseline", capture_then_corrupt)
    calls_before = len(fast_collectors)
    failure: engine.StepExecutionError | None = None
    with engine.single_runner(orchestrator.state_dir):
        try:
            orchestrator.advance(orchestrator.config["prs"][0])
        except engine.StepExecutionError as exc:
            failure = exc
    record = orchestrator.entry("P1")["execution"]
    attempt_id = str(injected["attempt_id"])
    directory = orchestrator.state_dir / "attempt-observations" / "P1" / attempt_id
    if failure is None:
        pytest.fail(
            "invalid admitted marker silently permitted covered CODE launch: "
            f"events={events!r} collector_calls={len(fast_collectors) - calls_before} "
            f"baseline={record.get('attempt_observation', {}).get('baseline')!r} "
            f"baseline_file={(directory / 'attempt-baseline.json').is_file()} "
            f"status={record.get('status')!r}"
        )
    assert failure.code == attempt_observation.PERSISTENCE_CODE
    assert failure.failure_category == "ENVIRONMENT"
    assert events == ["prepared"]
    assert coder.tasks == []
    assert len(fast_collectors) == calls_before
    assert record["status"] == "FAILED"
    assert record["step_result"]["error_code"] == attempt_observation.PERSISTENCE_CODE
    assert record["step_result"]["failure_category"] == "ENVIRONMENT"
    assert not (directory / "attempt-baseline.json").exists()
    assert not (directory / "attempt-final.json").exists()
    assert not (directory / "attempt-comparison.json").exists()


def _clone_json(value):
    return json.loads(json.dumps(value))


def _write_private_json(path: Path, value) -> None:
    path.write_text(json.dumps(value, sort_keys=True) + "\n", encoding="utf-8")
    path.chmod(0o600)


def test_review10_f1_admitted_marker_validator_matrix(
    tmp_path, monkeypatch, fast_collectors,
):
    _patch_scope(monkeypatch)
    case = tmp_path / "marker-matrix"
    case.mkdir()
    orchestrator, _repo, record, _identity, _directory = _full_reconcile_case(
        case, monkeypatch, stage="CODE",
    )
    attempt_id = record["id"]
    journal_path = orchestrator._attempt_path("P1", attempt_id)
    original_journal = journal_path.read_bytes()
    marker = record["attempt_observation"]

    status, checked = attempt_observation.validate_admitted_marker(
        orchestrator.state_dir, record, pr_id="P1", stage="CODE",
        attempt_id=attempt_id,
    )
    assert status == attempt_observation.ADMITTED
    assert checked["nonce"] == marker["nonce"]
    assert checked["baseline"] == marker["baseline"]

    def expect_invalid(state_record, *, stage="CODE", pr_id="P1"):
        with pytest.raises(attempt_observation.ObservationError, match="MARKER_INVALID"):
            attempt_observation.validate_admitted_marker(
                orchestrator.state_dir, state_record, pr_id=pr_id,
                stage=stage, attempt_id=attempt_id,
            )

    try:
        # State-only defects against a valid retained journal.
        state_null = _clone_json(record)
        state_null[attempt_observation.MARKER_KEY] = None
        expect_invalid(state_null)

        state_loss = _clone_json(record)
        state_loss.pop(attempt_observation.MARKER_KEY)
        expect_invalid(state_loss)

        state_foreign = _clone_json(record)
        state_foreign[attempt_observation.MARKER_KEY]["nonce"] = "0" * 32
        expect_invalid(state_foreign)

        state_malformed = _clone_json(record)
        state_malformed[attempt_observation.MARKER_KEY]["nonce"] = "not-a-nonce"
        expect_invalid(state_malformed)

        state_wrong_pr = _clone_json(record)
        state_wrong_pr["pr_id"] = "P2"
        expect_invalid(state_wrong_pr)
        state_wrong_stage = _clone_json(record)
        state_wrong_stage["stage"] = "CODE_FIXUP"
        expect_invalid(state_wrong_stage)
        state_wrong_attempt = _clone_json(record)
        state_wrong_attempt["id"] = "P1-99999999"
        expect_invalid(state_wrong_attempt)
        expect_invalid(record, stage="CODE_FIXUP")
        expect_invalid(record, pr_id="P2")

        # Journal-only defects against valid current state.
        journal_value = _clone_json(json.loads(original_journal))
        journal_value[attempt_observation.MARKER_KEY] = None
        _write_private_json(journal_path, journal_value)
        expect_invalid(record)

        journal_value = _clone_json(json.loads(original_journal))
        journal_value.pop(attempt_observation.MARKER_KEY)
        _write_private_json(journal_path, journal_value)
        expect_invalid(record)

        journal_value = _clone_json(json.loads(original_journal))
        journal_value[attempt_observation.MARKER_KEY]["nonce"] = "0" * 32
        _write_private_json(journal_path, journal_value)
        expect_invalid(record)

        journal_value = _clone_json(json.loads(original_journal))
        journal_value[attempt_observation.MARKER_KEY]["nonce"] = "not-a-nonce"
        _write_private_json(journal_path, journal_value)
        expect_invalid(record)

        for field, value in (("pr_id", "P2"), ("stage", "CODE_FIXUP"),
                             ("id", "P1-99999999")):
            journal_value = _clone_json(json.loads(original_journal))
            journal_value[field] = value
            _write_private_json(journal_path, journal_value)
            expect_invalid(record)

        journal_path.write_bytes(b"{not-json\n")
        journal_path.chmod(0o600)
        expect_invalid(record)

        journal_path.write_bytes(original_journal + b" " * (1024 * 1024))
        journal_path.chmod(0o600)
        expect_invalid(record)

        journal_path.unlink()
        expect_invalid(record)

        journal_path.write_bytes(original_journal)
        journal_path.chmod(0o600)
        foreign_target = case / "foreign-journal.json"
        foreign_target.write_bytes(original_journal)
        foreign_target.chmod(0o600)
        journal_path.unlink()
        journal_path.symlink_to(foreign_target)
        expect_invalid(record)
        journal_path.unlink()

        journal_path.mkdir()
        expect_invalid(record)
        journal_path.rmdir()

        journal_path.write_bytes(original_journal)
        journal_path.chmod(0o600)
        if os.geteuid() != 0:
            journal_path.chmod(0o000)
            expect_invalid(record)
            journal_path.chmod(0o600)

        # A marker-free pair accompanied by the existing observation directory
        # is a conflict, not cleanup proof. The evidence-free legacy control is
        # exercised separately below.
        journal_value = _clone_json(json.loads(original_journal))
        legacy_state = _clone_json(record)
        legacy_state.pop(attempt_observation.MARKER_KEY)
        journal_value.pop(attempt_observation.MARKER_KEY)
        _write_private_json(journal_path, journal_value)
        with pytest.raises(attempt_observation.ObservationError, match="MARKER_INVALID"):
            attempt_observation.validate_admitted_marker(
                orchestrator.state_dir, legacy_state, pr_id="P1", stage="CODE",
                attempt_id=attempt_id,
            )
        _directory.chmod(0o000)
        with pytest.raises(attempt_observation.ObservationError, match="MARKER_INVALID"):
            attempt_observation.validate_admitted_marker(
                orchestrator.state_dir, legacy_state, pr_id="P1", stage="CODE",
                attempt_id=attempt_id,
            )
        _directory.chmod(0o700)
    finally:
        if journal_path.exists() and not journal_path.is_dir():
            journal_path.chmod(0o600)
            journal_path.write_bytes(original_journal)
            journal_path.chmod(0o600)
        if _directory.exists():
            _directory.chmod(0o700)


def test_review10_f1_legacy_marker_free_case_is_not_conflicted_by_attempt_only(
    tmp_path, monkeypatch, fast_collectors,
):
    _patch_scope(monkeypatch)
    repo = make_repo(tmp_path)
    orchestrator = _orchestrator(
        tmp_path, repo, _spec(), None, RecordingCoder(), checks=["true"], fixtures=False,
    )
    orchestrator.transition("P1", "VERIFY", "test")
    record = orchestrator._begin_attempt("P1", "VERIFY")
    attempt_id = record["id"]
    journal_path = orchestrator._attempt_path("P1", attempt_id)
    record.pop(attempt_observation.MARKER_KEY)
    journal_value = json.loads(journal_path.read_text(encoding="utf-8"))
    journal_value.pop(attempt_observation.MARKER_KEY)
    orchestrator._save_attempt("P1")
    _write_private_json(journal_path, journal_value)
    status, marker = attempt_observation.validate_admitted_marker(
        orchestrator.state_dir, record, pr_id="P1", stage="VERIFY",
        attempt_id=attempt_id,
    )
    assert status == attempt_observation.LEGACY and marker is None
    artifact_folder = orchestrator.artifact("P1") / f"verify-{attempt_id}"
    artifact_folder.mkdir(parents=True, mode=0o700, exist_ok=True)
    artifact_folder.chmod(0o700)
    legacy_manifest = artifact_folder / "checks.json"
    _write_private_json(legacy_manifest, {"version": 1})
    status, marker = attempt_observation.validate_admitted_marker(
        orchestrator.state_dir, record, pr_id="P1", stage="VERIFY",
        attempt_id=attempt_id,
    )
    assert status == attempt_observation.LEGACY and marker is None
    _write_private_json(legacy_manifest, {"version": 2, "observation": None})
    with pytest.raises(attempt_observation.ObservationError, match="MARKER_INVALID"):
        attempt_observation.validate_admitted_marker(
            orchestrator.state_dir, record, pr_id="P1", stage="VERIFY",
            attempt_id=attempt_id,
        )
    legacy_manifest.unlink()
    attempt_directory = (
        orchestrator.state_dir / "attempt-observations" / "P1" / attempt_id
    )
    for parent in (
        orchestrator.state_dir / "attempt-observations",
        orchestrator.state_dir / "attempt-observations" / "P1",
    ):
        parent.mkdir(mode=0o700, exist_ok=True)
        parent.chmod(0o700)
    attempt_directory.mkdir(mode=0o700, exist_ok=True)
    attempt_directory.chmod(0o700)
    with pytest.raises(attempt_observation.ObservationError, match="MARKER_INVALID"):
        attempt_observation.validate_admitted_marker(
            orchestrator.state_dir, record, pr_id="P1", stage="VERIFY",
            attempt_id=attempt_id,
        )


def test_review10_f1_valid_lagging_journal_pins_are_accepted_and_final_captures(
    tmp_path, monkeypatch, fast_collectors,
):
    _patch_scope(monkeypatch)
    case = tmp_path / "lagging-journal"
    case.mkdir()
    orchestrator, repo, record, _identity, directory = _full_reconcile_case(
        case, monkeypatch, stage="CODE",
    )
    attempt_id = record["id"]
    journal_path = orchestrator._attempt_path("P1", attempt_id)
    current_journal = json.loads(journal_path.read_text(encoding="utf-8"))
    lagging_journal = _clone_json(current_journal)
    lagging_marker = lagging_journal[attempt_observation.MARKER_KEY]
    lagging_marker["baseline"] = None
    lagging_marker["baseline_pin"] = None
    _write_private_json(journal_path, lagging_journal)
    status, marker = attempt_observation.validate_admitted_marker(
        orchestrator.state_dir, record, pr_id="P1", stage="CODE",
        attempt_id=attempt_id,
    )
    assert status == attempt_observation.ADMITTED
    assert marker["baseline"] == record["attempt_observation"]["baseline"]
    assert marker["baseline"] is not None
    calls_before = len(fast_collectors)
    orchestrator._capture_attempt_observation_final("P1", repo.root)
    assert len(fast_collectors) == calls_before + 2
    assert (directory / "attempt-final.json").is_file()
    assert (directory / "attempt-comparison.json").is_file()
    refreshed = json.loads(journal_path.read_text(encoding="utf-8"))
    assert refreshed["attempt_observation"]["nonce"] == marker["nonce"]
    updated = orchestrator.entry("P1")["execution"]["attempt_observation"]
    assert updated["baseline"] == marker["baseline"]
    assert updated["final"] is not None


def test_review10_f1_invalid_markers_refuse_code_and_fixup_launches(
    tmp_path, monkeypatch, fast_collectors,
):
    for stage in ("CODE", "CODE_FIXUP"):
        for defect in (
            "state_null", "state_loss", "state_foreign_nonce",
            "journal_loss", "journal_foreign_nonce", "journal_malformed",
        ):
            case = tmp_path / f"{stage}-{defect}"
            case.mkdir()
            orchestrator, coder, repo, events = _journaled_invalid_marker_case(
                case, monkeypatch, stage,
            )
            original_capture_baseline = orchestrator._capture_baseline
            injected: dict[str, object] = {}

            def capture_then_corrupt(pid, wt):
                original_capture_baseline(pid, wt)
                record = orchestrator.entry(pid)["execution"]
                journal_path = orchestrator._attempt_path(pid, record["id"])
                original_marker = record["attempt_observation"]
                attempt_observation.validate_marker(
                    original_marker, state_dir=orchestrator.state_dir,
                    pr_id=pid, stage=stage, attempt_id=record["id"],
                )
                injected["attempt_id"] = record["id"]
                if defect == "state_null":
                    record[attempt_observation.MARKER_KEY] = None
                elif defect == "state_loss":
                    record.pop(attempt_observation.MARKER_KEY)
                elif defect == "state_foreign_nonce":
                    record[attempt_observation.MARKER_KEY] = {
                        **original_marker, "nonce": "0" * 32,
                    }
                elif defect == "journal_loss":
                    value = json.loads(journal_path.read_text(encoding="utf-8"))
                    value.pop(attempt_observation.MARKER_KEY)
                    _write_private_json(journal_path, value)
                elif defect == "journal_foreign_nonce":
                    value = json.loads(journal_path.read_text(encoding="utf-8"))
                    value[attempt_observation.MARKER_KEY]["nonce"] = "0" * 32
                    _write_private_json(journal_path, value)
                else:
                    journal_path.write_bytes(b"{malformed")
                    journal_path.chmod(0o600)

            monkeypatch.setattr(
                orchestrator, "_capture_baseline", capture_then_corrupt,
            )
            calls_before = len(fast_collectors)
            with engine.single_runner(orchestrator.state_dir):
                with pytest.raises(engine.StepExecutionError) as caught:
                    orchestrator.advance(orchestrator.config["prs"][0])
            assert caught.value.code == attempt_observation.PERSISTENCE_CODE
            assert caught.value.failure_category == "ENVIRONMENT"
            assert events == ["prepared"], (stage, defect)
            assert coder.tasks == [], (stage, defect)
            assert len(fast_collectors) == calls_before, (stage, defect)
            record = orchestrator.entry("P1")["execution"]
            assert record["status"] == "FAILED"
            assert record["step_result"]["error_code"] == attempt_observation.PERSISTENCE_CODE
            directory = (
                orchestrator.state_dir / "attempt-observations" / "P1" /
                str(injected["attempt_id"])
            )
            assert not (directory / "attempt-baseline.json").exists(), (stage, defect)
            assert not (directory / "attempt-final.json").exists(), (stage, defect)
            assert not (directory / "attempt-comparison.json").exists(), (stage, defect)


def test_review10_f1_fixture_free_verify_refuses_invalid_marker_before_check_launch(
    tmp_path, monkeypatch, fast_collectors,
):
    for mode in ("before_baseline", "after_baseline"):
        case = tmp_path / mode
        case.mkdir()
        _patch_scope(monkeypatch)
        check_marker = case / "check-ran"
        check = _py(
            "import pathlib; pathlib.Path("
            + repr(str(check_marker))
            + ").write_text('ran'); print('ok')"
        )
        repo = make_repo(case)
        orchestrator = _orchestrator(
            case, repo, _spec(), None, RecordingCoder(),
            checks=[check], fixtures=False,
        )
        orchestrator.transition("P1", "VERIFY", "test")
        orchestrator._begin_attempt("P1", "VERIFY")
        orchestrator._capture_baseline("P1", repo.root)
        orchestrator._capture_attempt_observation_baseline("P1", repo.root)
        record = orchestrator.entry("P1")["execution"]
        attempt_id = record["id"]
        directory = (
            orchestrator.state_dir / "attempt-observations" / "P1" / attempt_id
        )
        folder = orchestrator.artifact("P1") / f"verify-{attempt_id}"
        if mode == "before_baseline":
            record[attempt_observation.MARKER_KEY] = {
                **record[attempt_observation.MARKER_KEY],
                "nonce": "not-a-nonce",
            }
        else:
            original_check_baseline = orchestrator._capture_check_observation_baseline

            after_baseline_calls: list[int] = []

            def baseline_then_corrupt(pid, wt, index, check_directory):
                original_check_baseline(pid, wt, index, check_directory)
                after_baseline_calls.append(len(fast_collectors))
                current = orchestrator.entry(pid)["execution"]
                current[attempt_observation.MARKER_KEY] = {
                    **current[attempt_observation.MARKER_KEY],
                    "nonce": "0" * 32,
                }

            monkeypatch.setattr(
                orchestrator, "_capture_check_observation_baseline",
                baseline_then_corrupt,
            )
        calls_before = len(fast_collectors)
        with engine.single_runner(orchestrator.state_dir):
            with pytest.raises(engine.StepExecutionError) as caught:
                orchestrator.verify(orchestrator.config["prs"][0], repo.root)
        assert caught.value.code == attempt_observation.PERSISTENCE_CODE, mode
        assert caught.value.failure_category == "ENVIRONMENT", mode
        assert not check_marker.exists(), mode
        assert not (folder / "check-0.json").exists(), mode
        assert not (folder / "check-0.stdout").exists(), mode
        assert not (folder / "check-0.stderr").exists(), mode
        assert not (directory / "check-0-final.json").exists(), mode
        assert not (directory / "check-0-comparison.json").exists(), mode
        if mode == "before_baseline":
            assert len(fast_collectors) == calls_before, mode
            assert not (directory / "check-0-baseline.json").exists(), mode
        else:
            # The check baseline ran before the later corruption; no further
            # collector call or launch occurred afterward.
            assert after_baseline_calls
            assert len(fast_collectors) == after_baseline_calls[0], mode
            assert (directory / "check-0-baseline.json").is_file(), mode


def test_review10_f1_fixture_aware_verify_refuses_invalid_marker_before_manifest(
    tmp_path, monkeypatch, fast_collectors,
):
    _patch_scope(monkeypatch)
    case = tmp_path / "fixture-before-manifest"
    case.mkdir()
    check_marker = case / "check-ran"
    check = _py(
        "import pathlib; pathlib.Path("
        + repr(str(check_marker))
        + ").write_text('ran'); print('ok')"
    )
    with HealthServer() as health:
        provider = FakeExternalProvider()
        repo = make_repo(case)
        runtime = _runtime(case, repo, provider, _ambient(health.endpoint))
        orchestrator = _orchestrator(
            case, repo, _spec(), runtime, RecordingCoder(),
            checks=[check], fixtures=True,
        )
        orchestrator.transition("P1", "VERIFY", "test")
        orchestrator._begin_attempt("P1", "VERIFY")
        orchestrator._capture_baseline("P1", repo.root)
        orchestrator._capture_attempt_observation_baseline("P1", repo.root)
        record = orchestrator.entry("P1")["execution"]
        attempt_id = record["id"]
        directory = (
            orchestrator.state_dir / "attempt-observations" / "P1" / attempt_id
        )
        folder = orchestrator.artifact("P1") / f"verify-{attempt_id}"
        state_path = orchestrator.state_dir / "state.json"
        journal_path = orchestrator._attempt_path("P1", attempt_id)
        state_before = state_path.read_bytes()
        journal_before = journal_path.read_bytes()
        record[attempt_observation.MARKER_KEY] = {
            **record[attempt_observation.MARKER_KEY],
            "nonce": "0" * 32,
        }
        calls_before = len(fast_collectors)
        with engine.single_runner(orchestrator.state_dir):
            with pytest.raises(engine.StepExecutionError) as caught:
                orchestrator.verify(orchestrator.config["prs"][0], repo.root)
        assert caught.value.code == attempt_observation.PERSISTENCE_CODE
        assert caught.value.failure_category == "ENVIRONMENT"
        assert not check_marker.exists()
        assert provider.calls == []
        assert not (folder / "checks.json").exists()
        assert not (folder / "check-0.json").exists()
        assert not (folder / "result.json").exists()
        assert not (directory / "attempt-final.json").exists()
        assert not (directory / "attempt-comparison.json").exists()
        assert len(fast_collectors) == calls_before
        assert state_path.read_bytes() == state_before
        assert journal_path.read_bytes() == journal_before


def test_review10_f1_fixture_aware_verify_refuses_invalid_marker_before_worker_launch(
    tmp_path, monkeypatch, fast_collectors,
):
    _patch_scope(monkeypatch)
    case = tmp_path / "fixture-before-launch"
    case.mkdir()
    check_marker = case / "check-ran"
    check = _py(
        "import pathlib; pathlib.Path("
        + repr(str(check_marker))
        + ").write_text('ran'); print('ok')"
    )
    with HealthServer() as health:
        provider = FakeExternalProvider()
        repo = make_repo(case)
        runtime = _runtime(case, repo, provider, _ambient(health.endpoint))
        orchestrator = _orchestrator(
            case, repo, _spec(), runtime, RecordingCoder(),
            checks=[check], fixtures=True,
        )
        orchestrator.transition("P1", "VERIFY", "test")
        orchestrator._begin_attempt("P1", "VERIFY")
        orchestrator._capture_baseline("P1", repo.root)
        orchestrator._capture_attempt_observation_baseline("P1", repo.root)
        record = orchestrator.entry("P1")["execution"]
        attempt_id = record["id"]
        directory = (
            orchestrator.state_dir / "attempt-observations" / "P1" / attempt_id
        )
        folder = orchestrator.artifact("P1") / f"verify-{attempt_id}"
        original_update = orchestrator._update_attempt

        def update_then_corrupt(pid, **fields):
            result = original_update(pid, **fields)
            if fields.get("fixture_verify_admission") is not None:
                current = orchestrator.entry(pid)["execution"]
                current[attempt_observation.MARKER_KEY] = {
                    **current[attempt_observation.MARKER_KEY],
                    "nonce": "0" * 32,
                }
            return result

        monkeypatch.setattr(orchestrator, "_update_attempt", update_then_corrupt)
        calls_before = len(fast_collectors)
        with engine.single_runner(orchestrator.state_dir):
            with pytest.raises(engine.StepExecutionError) as caught:
                orchestrator.verify(orchestrator.config["prs"][0], repo.root)
        assert caught.value.code == attempt_observation.PERSISTENCE_CODE
        assert caught.value.failure_category == "ENVIRONMENT"
        assert (folder / "checks.json").is_file()
        assert not check_marker.exists()
        assert not (folder / "check-0-artifacts").exists()
        assert not (folder / "check-0.json").exists()
        assert not (folder / "result.json").exists()
        assert not (directory / "attempt-final.json").exists()
        assert not (directory / "attempt-comparison.json").exists()
        assert len(fast_collectors) == calls_before


@pytest.mark.parametrize("status", ["RUNNING", "FAILED"])
@pytest.mark.parametrize("defect", [
    "state_null", "state_loss", "state_foreign_nonce",
    "journal_loss", "journal_foreign_nonce", "journal_malformed",
    "journal_wrong_pr", "journal_wrong_stage", "journal_wrong_id",
])
def test_review10_f1_locked_recovery_refuses_invalid_markers_read_only(
    tmp_path, monkeypatch, fast_collectors, status, defect,
):
    _patch_scope(monkeypatch)
    case = tmp_path / f"recovery-{status}-{defect}"
    case.mkdir()
    orchestrator, _repo, record, _identity, directory = _full_reconcile_case(
        case, monkeypatch, stage="CODE",
    )
    attempt_id = record["id"]
    journal_path = orchestrator._attempt_path("P1", attempt_id)
    state_path = orchestrator.state_dir / "state.json"
    if status == "FAILED":
        record["status"] = "FAILED"
        record["result"] = {"preserved": "failed-original-result"}
        record["reason_code"] = "ORIGINAL_FAILURE"
        orchestrator.save()
    original_marker = record["attempt_observation"]
    if defect == "state_null":
        record[attempt_observation.MARKER_KEY] = None
        orchestrator.save()
    elif defect == "state_loss":
        record.pop(attempt_observation.MARKER_KEY)
        orchestrator.save()
    elif defect == "state_foreign_nonce":
        record[attempt_observation.MARKER_KEY] = {
            **original_marker, "nonce": "0" * 32,
        }
        orchestrator.save()
    elif defect == "journal_loss":
        value = json.loads(journal_path.read_text(encoding="utf-8"))
        value.pop(attempt_observation.MARKER_KEY)
        _write_private_json(journal_path, value)
    elif defect == "journal_foreign_nonce":
        value = json.loads(journal_path.read_text(encoding="utf-8"))
        value[attempt_observation.MARKER_KEY]["nonce"] = "0" * 32
        _write_private_json(journal_path, value)
    elif defect == "journal_malformed":
        journal_path.write_bytes(b"{malformed\n")
        journal_path.chmod(0o600)
    else:
        field, value = {
            "journal_wrong_pr": ("pr_id", "P2"),
            "journal_wrong_stage": ("stage", "CODE_FIXUP"),
            "journal_wrong_id": ("id", "P1-99999999"),
        }[defect]
        journal_value = json.loads(journal_path.read_text(encoding="utf-8"))
        journal_value[field] = value
        _write_private_json(journal_path, journal_value)

    state_before = state_path.read_bytes()
    journal_before = journal_path.read_bytes()
    directory_before = _f2_tree_bytes(directory)
    counts_before = (
        orchestrator.entry("P1").get("attempt_counter"),
        _clone_json(orchestrator.entry("P1").get("step_attempt_counts")),
        _clone_json(orchestrator.entry("P1").get("step_attempt_admissions")),
    )
    calls_before = len(fast_collectors)
    coordinator = RecoveryCoordinator(orchestrator)

    def forbidden(*_args, **_kwargs):
        raise AssertionError("recovery mismatch performed a forbidden effect")

    monkeypatch.setattr(orchestrator, "_save_attempt", forbidden)
    monkeypatch.setattr(coordinator, "block", forbidden)
    monkeypatch.setattr(coordinator, "_reconcile_workflow_fixtures", forbidden)
    monkeypatch.setattr(RecoveryCoordinator, "retry_failed_stage", forbidden)
    monkeypatch.setattr(attempt_observation, "write_incomplete", forbidden)

    with engine.single_runner(orchestrator.state_dir):
        with pytest.raises(
            engine.StopWorkflow,
            match="RECOVERY_ATTEMPT_OBSERVATION_INVALID",
        ):
            coordinator.reconcile()
    with engine.single_runner(orchestrator.state_dir):
        with pytest.raises(
            engine.StopWorkflow,
            match="RECOVERY_ATTEMPT_OBSERVATION_INVALID",
        ):
            coordinator._reconcile_attempt_observations()
    with engine.single_runner(orchestrator.state_dir):
        with pytest.raises(
            engine.StopWorkflow,
            match="RECOVERY_ATTEMPT_OBSERVATION_INVALID",
        ):
            coordinator._reconcile_attempt_observation("P1", record)

    assert state_path.read_bytes() == state_before
    assert journal_path.read_bytes() == journal_before
    assert _f2_tree_bytes(directory) == directory_before
    assert (
        orchestrator.entry("P1").get("attempt_counter"),
        orchestrator.entry("P1").get("step_attempt_counts"),
        orchestrator.entry("P1").get("step_attempt_admissions"),
    ) == counts_before
    assert len(fast_collectors) == calls_before
    assert not (directory / "attempt-recovery-final.json").exists()
    assert not (directory / "attempt-comparison.json").exists()
    if status == "FAILED":
        assert orchestrator.entry("P1")["execution"]["result"] == {
            "preserved": "failed-original-result",
        }
        assert orchestrator.entry("P1")["execution"]["reason_code"] == "ORIGINAL_FAILURE"


def test_review10_f1_final_capture_with_invalid_state_marker_retains_result(
    tmp_path, monkeypatch, fast_collectors,
):
    for journal_state in ("valid", "invalid"):
        case = tmp_path / f"final-{journal_state}"
        case.mkdir()
        orchestrator, repo, record, identity, directory = _full_reconcile_case(
            case, monkeypatch, stage="CODE",
        )
        attempt_id = record["id"]
        journal_path = orchestrator._attempt_path("P1", attempt_id)
        orchestrator._update_attempt(
            "P1", result={"preserved": "original-result"},
        )
        record = orchestrator.entry("P1")["execution"]
        original_marker = record["attempt_observation"]
        if journal_state == "invalid":
            journal_path.write_bytes(b"{malformed\n")
            journal_path.chmod(0o600)
        else:
            attempt_observation.validate_marker(
                original_marker, state_dir=orchestrator.state_dir,
                pr_id="P1", stage="CODE", attempt_id=attempt_id,
            )
        record[attempt_observation.MARKER_KEY] = {
            **original_marker, "nonce": "0" * 32,
        }
        orchestrator._capture_attempt_observation_final("P1", repo.root)
        assert orchestrator.entry("P1")["execution"]["result"] == {
            "preserved": "original-result",
        }
        assert not (directory / "attempt-final.json").exists(), journal_state
        assert not (directory / "attempt-comparison.json").exists(), journal_state
        incomplete_path = directory / "attempt-final-incomplete.json"
        if journal_state == "valid":
            assert incomplete_path.is_file()
            incomplete = attempt_observation.read_incomplete(
                orchestrator.state_dir, identity, "attempt-final.json",
            )
            assert incomplete is not None
            assert incomplete["reason_code"] == "MARKER_INVALID"
            assert incomplete["nonce"] == original_marker["nonce"]
        else:
            assert not incomplete_path.exists()


def test_review10_f1_fixture_free_check_final_capture_retains_pass_result(
    tmp_path, monkeypatch, fast_collectors,
):
    _patch_scope(monkeypatch)
    case = tmp_path / "check-final-invalid-marker"
    case.mkdir()
    check_marker = case / "check-ran"
    check = _py(
        "import pathlib; pathlib.Path("
        + repr(str(check_marker))
        + ").write_text('ran'); print('ok')"
    )
    repo = make_repo(case)
    orchestrator = _orchestrator(
        case, repo, _spec(), None, RecordingCoder(),
        checks=[check], fixtures=False,
    )
    orchestrator.transition("P1", "VERIFY", "test")
    orchestrator._begin_attempt("P1", "VERIFY")
    orchestrator._capture_baseline("P1", repo.root)
    orchestrator._capture_attempt_observation_baseline("P1", repo.root)
    record = orchestrator.entry("P1")["execution"]
    attempt_id = record["id"]
    identity = attempt_observation.identity_from_marker(
        orchestrator.state_dir, record["attempt_observation"],
        pr_id="P1", stage="VERIFY", attempt_id=attempt_id,
    )
    directory = (
        orchestrator.state_dir / "attempt-observations" / "P1" / attempt_id
    )
    folder = orchestrator.artifact("P1") / f"verify-{attempt_id}"
    original_update = orchestrator._update_attempt

    def update_then_corrupt(pid, **fields):
        result = original_update(pid, **fields)
        if fields.get("launch_state") == "LAUNCHED" and fields.get("process") is not None:
            current = orchestrator.entry(pid)["execution"]
            current[attempt_observation.MARKER_KEY] = {
                **current[attempt_observation.MARKER_KEY], "nonce": "0" * 32,
            }
        return result

    monkeypatch.setattr(orchestrator, "_update_attempt", update_then_corrupt)
    with engine.single_runner(orchestrator.state_dir):
        orchestrator.verify(orchestrator.config["prs"][0], repo.root)
    assert check_marker.exists()
    assert orchestrator.entry("P1")["stage"] == "PUBLISH"
    metadata = json.loads((folder / "check-0.json").read_text(encoding="utf-8"))
    assert metadata["classification"] == "PASS"
    assert not (directory / "check-0-final.json").exists()
    assert not (directory / "check-0-comparison.json").exists()
    check_identity = attempt_observation.check_identity(identity, 0)
    incomplete = attempt_observation.read_incomplete(
        orchestrator.state_dir, check_identity, "check-0-final.json",
    )
    assert incomplete is not None
    assert incomplete["reason_code"] == "MARKER_INVALID"
    assert incomplete["nonce"] == identity["nonce"]
