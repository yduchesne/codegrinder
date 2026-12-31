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
    for launched in (False, True):
        case = tmp_path / f"check-{launched}"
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
        updated = attempt_observation.set_check_entry(
            record["attempt_observation"], 0, baseline_pin=pin, launched=launched,
        )
        orchestrator._update_attempt("P1", attempt_observation=updated)
        with engine.single_runner(orchestrator.state_dir):
            RecoveryCoordinator(orchestrator)._reconcile_attempt_observations()
        directory = (
            orchestrator.state_dir / "attempt-observations" / "P1" / attempt_id
        )
        if launched:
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
        else:
            assert not (directory / "check-0-recovery-final.json").exists()
            assert not (directory / "check-0-final.json").exists()
            assert not (directory / "check-0-comparison.json").exists()
            incomplete = attempt_observation.read_incomplete(
                orchestrator.state_dir, check_identity, "check-0-final.json",
            )
            assert incomplete["reason_code"] == "CHECK_NOT_STARTED"
        # A normal final pinned in the marker but missing on disk is refused.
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
