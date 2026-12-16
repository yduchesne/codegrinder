"""Deterministic workflow interruption, correction and cleanup recovery tests.

The fixture manager/provider/publication/attempt journals, real Git worktree,
real check child processes and durable private artifacts are production code.
Only external fixture services and model adapters are small deterministic
test doubles; real Podman/RustFS qualification is the separate host gate.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from codegrinder import engine, fixture_lifecycle
from codegrinder.fixture_lifecycle import FixtureLifecycleError, FixturePhase, FixtureStore
from codegrinder.fixture_verify import PENDING_KEY
from codegrinder.recovery import process_identity, process_status, worktree_snapshot
from codegrinder.recovery_runner import RecoveryCoordinator

from fixture_podman_support import GitRepo, make_repo
from test_fixture_coding import (
    FakeExternalProvider, HealthServer, RecordingCoder, _PROBE_RECEIPT_ENV,
    _CHILD_RECEIPT_ENV, _ambient, _fake_native_coding_cli, _runtime, _spec,
)
from codegrinder.adapters.pi import PiAdapter
from codegrinder.coding_settings import BackoffSettings, CodingSettings
from dataclasses import replace
from test_fixture_verify import (
    _begin, _finish, _orchestrator, _patch_scope, _py, _verify,
)

ROOT = Path(__file__).resolve().parents[1]
CHILD = Path(__file__).resolve().parent / "fixture_workflow_child.py"


def _reconcile(orchestrator):
    with engine.single_runner(orchestrator.state_dir):
        RecoveryCoordinator(orchestrator).reconcile()


def _state_text(state: Path) -> str:
    parts = []
    for path in state.rglob("*"):
        if path.is_file():
            try:
                parts.append(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeError):
                continue
    return "\n".join(parts)


def _write_worktree(repo_root: Path, state: Path, pid: str) -> Path:
    wt = state / "worktrees" / pid
    if not wt.exists():
        wt.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["git", "-C", str(repo_root), "worktree", "add", "-q",
             "-b", f"prflow/{pid}", str(wt)],
            check=True, capture_output=True,
        )
    return wt


def _child_command(
    case: Path, endpoint: str, checks: list[str], stage: str, fault: str,
    *, probe_receipt: Path | None = None, child_receipt: Path | None = None,
    coding_hold: float = 0.0,
) -> list[str]:
    command = [
        sys.executable, str(CHILD), "--case", str(case), "--endpoint", endpoint,
        "--checks", json.dumps(checks), "--stage", stage, "--fault", fault,
        "--coding-hold", str(coding_hold),
    ]
    if probe_receipt is not None:
        command.extend(["--probe-receipt", str(probe_receipt)])
    if child_receipt is not None:
        command.extend(["--child-receipt", str(child_receipt)])
    return command


def _child_environment() -> dict[str, str]:
    environment = dict(os.environ)
    tests = str(ROOT / "tests")
    environment["PYTHONPATH"] = tests + (
        os.pathsep + environment["PYTHONPATH"] if environment.get("PYTHONPATH") else ""
    )
    return environment


def _forget_worktree(repo_root: Path, name: str) -> None:
    wt = repo_root.parent / "state" / "worktrees" / name
    if wt.exists():
        subprocess.run(
            ["git", "-C", str(repo_root), "worktree", "remove", "--force", str(wt)],
            capture_output=True,
        )


def _run_child(
    case: Path, endpoint: str, checks: list[str], stage: str, fault: str,
    *, probe_receipt: Path | None = None, child_receipt: Path | None = None,
    coding_hold: float = 0.0, extra_env: dict[str, str] | None = None,
):
    environment = _child_environment()
    if extra_env:
        environment.update(extra_env)
    return subprocess.run(
        _child_command(
            case, endpoint, checks, stage, fault,
            probe_receipt=probe_receipt, child_receipt=child_receipt,
            coding_hold=coding_hold,
        ),
        cwd=ROOT, env=environment, capture_output=True, text=True, timeout=120,
    )


def _start_child(
    case: Path, endpoint: str, checks: list[str], stage: str, fault: str,
    *, probe_receipt: Path, child_receipt: Path, coding_hold: float = 30.0,
    extra_env: dict[str, str] | None = None,
):
    environment = _child_environment()
    if extra_env:
        environment.update(extra_env)
    return subprocess.Popen(
        _child_command(
            case, endpoint, checks, stage, fault,
            probe_receipt=probe_receipt, child_receipt=child_receipt,
            coding_hold=coding_hold,
        ),
        cwd=ROOT, env=environment,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )


def _prior_correction_evidence(case: Path, state: dict) -> dict[str, object]:
    entry = state["prs"]["P1"]
    artifacts = case / "state" / "artifacts" / "P1"
    return {
        "fixups": entry.get("fixups"),
        "active_feedback": entry.get("active_feedback"),
        "active_plan": entry.get("active_plan"),
        "handoff_artifacts": json.loads(json.dumps(entry.get("handoff_artifacts"))),
        "feedback_1": (artifacts / "feedback-1.json").read_bytes()
        if (artifacts / "feedback-1.json").exists() else None,
        "plan": (artifacts / "plan.md").read_bytes()
        if (artifacts / "plan.md").exists() else None,
        "plan_fixup_1": (artifacts / "plan-fixup-1.md").read_bytes()
        if (artifacts / "plan-fixup-1.md").exists() else None,
        "prior_admissions": json.loads(json.dumps(entry.get("step_attempt_admissions"))),
        "prior_history": json.loads(json.dumps(entry.get("history"))),
        "prior_results": json.loads(json.dumps(entry.get("step_results"))),
        "latest_coding_attempt": entry.get("latest_coding_attempt"),
    }


def _assert_prior_correction_preserved(
    case: Path, state: dict, prior: dict[str, object], stage: str,
) -> None:
    entry = state["prs"]["P1"]
    artifacts = case / "state" / "artifacts" / "P1"
    if stage != "CODE_FIXUP":
        return
    assert entry.get("fixups") == prior["fixups"] or entry.get("fixups") == 2
    assert entry.get("handoff_artifacts", {}).get("feedback-1.json") == prior["handoff_artifacts"].get("feedback-1.json")
    assert entry.get("handoff_artifacts", {}).get("plan.md") == prior["handoff_artifacts"].get("plan.md")
    assert entry.get("handoff_artifacts", {}).get("plan-fixup-1.md") == prior["handoff_artifacts"].get("plan-fixup-1.md")
    assert (artifacts / "feedback-1.json").read_bytes() == prior["feedback_1"]
    assert (artifacts / "plan.md").read_bytes() == prior["plan"]
    assert (artifacts / "plan-fixup-1.md").read_bytes() == prior["plan_fixup_1"]
    assert entry.get("step_attempt_admissions")[:len(prior["prior_admissions"])] == prior["prior_admissions"]
    assert entry.get("step_attempt_counts", {}).get("code", 0) >= (
        1 if stage == "CODE_FIXUP" else 0
    )


def _wait_coding_launch(
    case: Path, child_receipt: Path, child: subprocess.Popen[str],
    timeout: float = 180.0,
) -> tuple[str, dict, dict]:
    deadline = time.monotonic() + timeout
    state_file = case / "state" / "state.json"
    while True:
        if child.poll() is not None:
            out, err = child.communicate()
            raise AssertionError(
                f"coding child exited before launch marker: {child.returncode} "
                f"{out[-1000:]} {err[-2000:]}"
            )
        if child_receipt.exists() and state_file.exists():
            try:
                receipt = json.loads(child_receipt.read_text(encoding="utf-8"))
                state = json.loads(state_file.read_text(encoding="utf-8"))
                record = state["prs"]["P1"]["execution"]
                process = record.get("process")
                pid = receipt.get("pid")
                if (
                    record.get("launch_state") == "LAUNCHED"
                    and isinstance(process, dict)
                    and type(pid) is int and pid > 0
                    and process.get("pid") == pid
                    and record.get("id")
                ):
                    operation = FixtureStore(case / "state").read_operation(record["id"])
                    if isinstance(operation, dict) and operation.get("phase") in (
                        FixturePhase.LAUNCHING.value, FixturePhase.ACTIVE.value,
                    ):
                        return record["id"], process, operation
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                pass
        if time.monotonic() >= deadline:
            raise AssertionError("timed out waiting for coding launch marker")
        time.sleep(0.05)


def _setup_case(tmp_path: Path, monkeypatch, checks: list[str], *, stage="VERIFY"):
    _patch_scope(monkeypatch)
    case = tmp_path / "case"
    case.mkdir()
    repo = make_repo(case)
    return case, repo


def _fresh(case: Path, repo, provider):
    gitrepo = GitRepo(repo.root)
    runtime = _runtime(case, gitrepo, provider, _ambient("http://127.0.0.1:1"))
    return _orchestrator(case, gitrepo, _spec(), runtime, RecordingCoder(), checks=[]), runtime


def _prepare_ready_operation(orchestrator, runtime, repo, pid: str, stage: str):
    record = orchestrator.entry(pid)["execution"]
    attempt_id = record["id"]
    orchestrator._record_fixture_claim(
        pid, attempt_id, stage, ["rustfs"], repo.selection(),
    )
    return runtime.manager.prepare_v2(
        operation_id=attempt_id,
        pr_id=pid,
        stage=stage,
        fixture_ids=["rustfs"],
        specs={"rustfs": _spec()},
        selection=repo.selection(),
        attestor=runtime.attestor,
        allocator=runtime.allocator,
        ambient=_ambient("http://127.0.0.1:1"),
    )


def _direct_recovery_case(tmp_path, monkeypatch, phase, *, stage="VERIFY"):
    """Build valid current state/audit/operation/instance evidence for one phase."""
    _patch_scope(monkeypatch)
    case = tmp_path / "case"
    case.mkdir()
    repo = make_repo(case)
    provider = FakeExternalProvider()
    ambient = _ambient("http://127.0.0.1:1")
    runtime = _runtime(case, repo, provider, ambient)
    orchestrator = _orchestrator(
        case, repo, _spec(), runtime, RecordingCoder(), checks=["true"],
    )
    orchestrator.transition("P1", stage, "test")
    orchestrator._begin_attempt("P1", stage)
    orchestrator._capture_baseline("P1", repo.root)
    attempt_id = orchestrator.entry("P1")["execution"]["id"]
    store = runtime.manager.store
    if phase == FixturePhase.INTENT.value:
        real_write = store.write_instance
        written: list[str] = []

        def write_then_interrupt(record):
            real_write(record)
            if not written:
                written.append(record["instance_id"])
                raise KeyboardInterrupt

        store.write_instance = write_then_interrupt
        try:
            with engine.single_runner(case / "state"):
                with pytest.raises(KeyboardInterrupt):
                    _prepare_ready_operation(orchestrator, runtime, repo, "P1", stage)
        finally:
            store.write_instance = real_write
        operation = store.read_operation(attempt_id)
        assert operation is not None and operation["phase"] == FixturePhase.INTENT.value
    else:
        with engine.single_runner(case / "state"):
            _prepare_ready_operation(orchestrator, runtime, repo, "P1", stage)
        operation = store.read_operation(attempt_id)
        assert operation is not None and operation["phase"] == FixturePhase.READY.value
    identity = None
    if phase == FixturePhase.LAUNCHING.value:
        child = subprocess.Popen(["true"], start_new_session=True)
        identity = process_identity(child.pid)
        child.wait(timeout=10)
        with engine.single_runner(case / "state"):
            operation = store.read_operation(attempt_id)
            assert operation is not None
            store.write_operation({**operation, "phase": FixturePhase.LAUNCHING.value})
        orchestrator._update_attempt("P1", launch_state="LAUNCHED", process=identity)
    provider.calls.clear()
    return case, repo, orchestrator, runtime, provider, store, attempt_id, identity


def _conflict_archived_claim(orchestrator, pid, attempt_id, mutation):
    path = orchestrator._attempt_path(pid, attempt_id)
    original = path.read_bytes()
    audit = json.loads(original)
    claim = audit["fixture_operation_claim"]
    if mutation == "fixture_ids":
        claim["fixture_ids"] = ["other"]
    else:
        claim["selection"] = {**claim["selection"], "commit": "0" * 40}
    path.write_text(json.dumps(audit, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    return path, original


def _remove_attempt_claim(orchestrator, pid, attempt_id):
    state_path = orchestrator.state_dir / "state.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    execution = state["prs"][pid]["execution"]
    assert execution["id"] == attempt_id
    execution.pop("fixture_operation_claim")
    state_path.write_text(
        json.dumps(state, sort_keys=True, indent=2) + "\n", encoding="utf-8",
    )
    orchestrator.state = json.loads(state_path.read_text(encoding="utf-8"))
    audit_path = orchestrator._attempt_path(pid, attempt_id)
    audit = json.loads(audit_path.read_text(encoding="utf-8"))
    audit.pop("fixture_operation_claim")
    audit_path.write_text(
        json.dumps(audit, sort_keys=True, indent=2) + "\n", encoding="utf-8",
    )
    return state_path, audit_path


def _record_cleanup(monkeypatch):
    calls: list[object] = []
    real_cleanup = fixture_lifecycle._cleanup_operation

    def recording_cleanup(**kwargs):
        operation = kwargs.get("operation")
        calls.append(operation.get("operation_id") if isinstance(operation, dict) else None)
        return real_cleanup(**kwargs)

    monkeypatch.setattr(fixture_lifecycle, "_cleanup_operation", recording_cleanup)
    return calls


@pytest.mark.parametrize("mutation", ["fixture_ids", "selection"])
def test_direct_recovery_intent_refuses_archived_claim_conflict_before_cleanup(
    tmp_path, monkeypatch, mutation,
):
    (case, repo, orchestrator, runtime, provider, store, attempt_id, identity
     ) = _direct_recovery_case(tmp_path, monkeypatch, FixturePhase.INTENT.value)
    operation = store.read_operation(attempt_id)
    instance_id = operation["instance_ids"][0]
    operation_path = store.operation_path(attempt_id)
    instance_path = store.instance_path(instance_id)
    operation_bytes = operation_path.read_bytes()
    instance_bytes = instance_path.read_bytes()
    state_bytes = (case / "state" / "state.json").read_bytes()
    audit_path, valid_audit = _conflict_archived_claim(
        orchestrator, "P1", attempt_id, mutation,
    )
    cleanup_calls = _record_cleanup(monkeypatch)
    with engine.single_runner(store.state_dir):
        result = fixture_lifecycle.FixtureRecovery(
            store=store, registry=runtime.manager.registry,
        ).reconcile(operation_id=attempt_id)[0]
    assert result.code == "FIXTURE_RECORD_INVALID"
    assert result.phase == FixturePhase.UNCERTAIN.value
    assert not result.cleaned
    assert result.retained_instance_ids == (instance_id,)
    assert operation_path.read_bytes() == operation_bytes
    assert instance_path.read_bytes() == instance_bytes
    assert (case / "state" / "state.json").read_bytes() == state_bytes
    assert cleanup_calls == []
    assert provider.calls == []
    assert orchestrator.entry("P1")["attempt_counter"] == 1
    assert orchestrator.entry("P1")["step_attempt_admissions"] == []
    # Restoring the matching archived claim permits ordinary safe recovery.
    audit_path.write_bytes(valid_audit)
    with engine.single_runner(store.state_dir):
        recovered = fixture_lifecycle.FixtureRecovery(
            store=store, registry=runtime.manager.registry,
        ).reconcile(operation_id=attempt_id)[0]
    assert recovered.cleaned and recovered.code is None
    assert cleanup_calls == [attempt_id]
    assert provider.calls == []
    assert store.read_operation(attempt_id)["phase"] == FixturePhase.CLEANED.value
    assert store.read_instance(instance_id)["phase"] == FixturePhase.CLEANED.value


@pytest.mark.parametrize("phase", [FixturePhase.READY.value, FixturePhase.LAUNCHING.value])
@pytest.mark.parametrize("mutation", ["fixture_ids", "selection"])
def test_direct_recovery_ready_and_launching_refuse_archived_claim_conflict(
    tmp_path, monkeypatch, phase, mutation,
):
    (case, repo, orchestrator, runtime, provider, store, attempt_id, identity
     ) = _direct_recovery_case(tmp_path, monkeypatch, phase)
    operation = store.read_operation(attempt_id)
    instance_id = operation["instance_ids"][0]
    operation_path = store.operation_path(attempt_id)
    instance_path = store.instance_path(instance_id)
    operation_bytes = operation_path.read_bytes()
    instance_bytes = instance_path.read_bytes()
    state_bytes = (case / "state" / "state.json").read_bytes()
    audit_path, valid_audit = _conflict_archived_claim(
        orchestrator, "P1", attempt_id, mutation,
    )
    cleanup_calls = _record_cleanup(monkeypatch)
    with engine.single_runner(store.state_dir):
        result = fixture_lifecycle.FixtureRecovery(
            store=store, registry=runtime.manager.registry,
        ).reconcile(operation_id=attempt_id)[0]
    assert result.code == "FIXTURE_RECORD_INVALID"
    assert result.phase == FixturePhase.UNCERTAIN.value
    assert not result.cleaned
    assert result.retained_instance_ids == (instance_id,)
    assert operation_path.read_bytes() == operation_bytes
    assert instance_path.read_bytes() == instance_bytes
    assert (case / "state" / "state.json").read_bytes() == state_bytes
    assert cleanup_calls == []
    assert provider.calls == []
    persisted = store.read_operation(attempt_id)
    assert persisted["phase"] == phase
    assert persisted["workload"] == {"launched": False, "process": None}
    assert orchestrator.entry("P1")["attempt_counter"] == 1
    assert orchestrator.entry("P1")["step_attempt_admissions"] == []
    # Restoring the matching archived claim permits ordinary safe recovery;
    # LAUNCHING binds the exact current attempt process before cleanup.
    audit_path.write_bytes(valid_audit)
    with engine.single_runner(store.state_dir):
        recovered = fixture_lifecycle.FixtureRecovery(
            store=store, registry=runtime.manager.registry,
        ).reconcile(operation_id=attempt_id)[0]
    assert recovered.cleaned and recovered.code is None
    assert cleanup_calls == [attempt_id]
    assert provider.calls == []
    persisted = store.read_operation(attempt_id)
    assert persisted["phase"] == FixturePhase.CLEANED.value
    assert store.read_instance(instance_id)["phase"] == FixturePhase.CLEANED.value
    if phase == FixturePhase.LAUNCHING.value:
        assert persisted["workload"] == {"launched": True, "process": identity}


@pytest.mark.parametrize("variant", [
    "redacted_instance", "redacted_spec", "marker_wrong_operation",
    "malformed_marker", "archived_only_marker", "audit_launch_ahead",
    "audit_process_malformed",
])
def test_direct_recovery_refuses_archived_evidence_conflict_before_cleanup(
    tmp_path, monkeypatch, variant,
):
    (case, repo, orchestrator, runtime, provider, store, attempt_id, _identity
     ) = _direct_recovery_case(tmp_path, monkeypatch, FixturePhase.READY.value)
    if variant in {"redacted_instance", "redacted_spec"}:
        orchestrator._update_attempt(
            "P1", fixture_operation=store.redacted_operation(attempt_id),
        )
    elif variant in {"marker_wrong_operation", "malformed_marker"}:
        orchestrator._update_attempt(
            "P1",
            fixture_verify_admission={
                "operation_id": attempt_id, "probe_count": 1, "check_count": 1,
            },
        )
    operation = store.read_operation(attempt_id)
    instance_id = operation["instance_ids"][0]
    operation_path = store.operation_path(attempt_id)
    instance_path = store.instance_path(instance_id)
    operation_bytes = operation_path.read_bytes()
    instance_bytes = instance_path.read_bytes()
    state_bytes = (case / "state" / "state.json").read_bytes()
    audit_path = orchestrator._attempt_path("P1", attempt_id)
    valid_audit = audit_path.read_bytes()
    audit = json.loads(valid_audit)
    if variant == "redacted_instance":
        audit["fixture_operation"]["fixtures"][0]["instance_id"] = "other-instance"
    elif variant == "redacted_spec":
        audit["fixture_operation"]["fixtures"][0]["spec_sha256"] = "0" * 64
    elif variant == "marker_wrong_operation":
        audit["fixture_verify_admission"]["operation_id"] = "other"
    elif variant == "malformed_marker":
        audit["fixture_verify_admission"] = None
    elif variant == "archived_only_marker":
        audit["fixture_verify_admission"] = {"operation_id": attempt_id}
    elif variant == "audit_launch_ahead":
        audit["launch_state"] = "LAUNCHING"
        audit["process"] = None
    else:
        audit["launch_state"] = "LAUNCHED"
        audit["process"] = "bad"
    audit_path.write_text(
        json.dumps(audit, sort_keys=True, indent=2) + "\n", encoding="utf-8",
    )
    cleanup_calls = _record_cleanup(monkeypatch)
    with engine.single_runner(store.state_dir):
        result = fixture_lifecycle.FixtureRecovery(
            store=store, registry=runtime.manager.registry,
        ).reconcile(operation_id=attempt_id)[0]
    assert result.code == "FIXTURE_RECORD_INVALID"
    assert result.phase == FixturePhase.UNCERTAIN.value
    assert not result.cleaned
    assert result.retained_instance_ids == (instance_id,)
    assert operation_path.read_bytes() == operation_bytes
    assert instance_path.read_bytes() == instance_bytes
    assert (case / "state" / "state.json").read_bytes() == state_bytes
    assert cleanup_calls == []
    assert provider.calls == []
    assert orchestrator.entry("P1")["attempt_counter"] == 1
    assert orchestrator.entry("P1")["step_attempt_admissions"] == []
    audit_path.write_bytes(valid_audit)
    with engine.single_runner(store.state_dir):
        recovered = fixture_lifecycle.FixtureRecovery(
            store=store, registry=runtime.manager.registry,
        ).reconcile(operation_id=attempt_id)[0]
    assert recovered.cleaned and recovered.code is None
    assert cleanup_calls == [attempt_id]
    assert provider.calls == []
    assert store.read_operation(attempt_id)["phase"] == FixturePhase.CLEANED.value


def test_workflow_startup_recovery_refuses_archived_claim_before_new_effects(
    tmp_path, monkeypatch,
):
    (case, repo, orchestrator, runtime, provider, store, attempt_id, _identity
     ) = _direct_recovery_case(tmp_path, monkeypatch, FixturePhase.READY.value, stage="CODE")
    operation = store.read_operation(attempt_id)
    instance_id = operation["instance_ids"][0]
    operation_path = store.operation_path(attempt_id)
    instance_path = store.instance_path(instance_id)
    operation_bytes = operation_path.read_bytes()
    instance_bytes = instance_path.read_bytes()
    _conflict_archived_claim(orchestrator, "P1", attempt_id, "fixture_ids")
    coder = orchestrator.coder
    with pytest.raises(engine.StopWorkflow, match="FIXTURE_RECORD_INVALID"):
        _reconcile(orchestrator)
    assert operation_path.read_bytes() == operation_bytes
    assert instance_path.read_bytes() == instance_bytes
    assert provider.calls == []
    assert coder.tasks == []
    assert coder.qualifications == []
    entry = orchestrator.entry("P1")
    assert entry["stage"] == "CODE"
    assert entry["execution"]["id"] == attempt_id
    assert entry["execution"]["recovery"]["decision"] == "MANUAL_REQUIRED"
    assert entry["execution"]["recovery"]["reason"] == "FIXTURE_RECORD_INVALID"
    assert entry["attempt_counter"] == 1
    assert entry["step_attempt_admissions"] == []
    assert not any(item.get("to") in ("VERIFY", "PUBLISH") for item in entry.get("history", []))


@pytest.mark.parametrize("phase", [
    FixturePhase.INTENT.value, FixturePhase.READY.value, FixturePhase.LAUNCHING.value,
])
def test_direct_recovery_refuses_missing_claim_before_cleanup(
    tmp_path, monkeypatch, phase,
):
    (case, repo, orchestrator, runtime, provider, store, attempt_id, _identity
     ) = _direct_recovery_case(tmp_path, monkeypatch, phase)
    operation = store.read_operation(attempt_id)
    instance_id = operation["instance_ids"][0]
    operation_path = store.operation_path(attempt_id)
    instance_path = store.instance_path(instance_id)
    state_path, audit_path = _remove_attempt_claim(orchestrator, "P1", attempt_id)
    operation_bytes = operation_path.read_bytes()
    instance_bytes = instance_path.read_bytes()
    state_bytes = state_path.read_bytes()
    audit_bytes = audit_path.read_bytes()
    cleanup_calls = _record_cleanup(monkeypatch)
    provider.calls.clear()
    with engine.single_runner(store.state_dir):
        result = fixture_lifecycle.FixtureRecovery(
            store=store, registry=runtime.manager.registry,
        ).reconcile(operation_id=attempt_id)[0]
    assert result.code == "FIXTURE_RECORD_INVALID"
    assert result.phase == FixturePhase.UNCERTAIN.value
    assert not result.cleaned
    assert result.retained_instance_ids == (instance_id,)
    assert operation_path.read_bytes() == operation_bytes
    assert instance_path.read_bytes() == instance_bytes
    assert state_path.read_bytes() == state_bytes
    assert audit_path.read_bytes() == audit_bytes
    assert cleanup_calls == []
    assert provider.calls == []
    persisted = store.read_operation(attempt_id)
    assert persisted["phase"] == phase
    assert persisted["workload"] == {"launched": False, "process": None}
    entry = orchestrator.entry("P1")
    assert entry["attempt_counter"] == 1
    assert entry["step_attempt_admissions"] == []
    # No automatic claim reconstruction, cleanup or binding on repeat.
    with engine.single_runner(store.state_dir):
        repeated = fixture_lifecycle.FixtureRecovery(
            store=store, registry=runtime.manager.registry,
        ).reconcile(operation_id=attempt_id)[0]
    assert repeated.code == "FIXTURE_RECORD_INVALID"
    assert not repeated.cleaned
    assert repeated.retained_instance_ids == (instance_id,)
    assert operation_path.read_bytes() == operation_bytes
    assert instance_path.read_bytes() == instance_bytes
    assert state_path.read_bytes() == state_bytes
    assert audit_path.read_bytes() == audit_bytes
    assert cleanup_calls == []
    assert provider.calls == []


@pytest.mark.parametrize("phase", [
    FixturePhase.INTENT.value, FixturePhase.READY.value, FixturePhase.LAUNCHING.value,
])
def test_direct_recovery_explicitly_restored_claim_recovers(tmp_path, monkeypatch, phase):
    (case, repo, orchestrator, runtime, provider, store, attempt_id, identity
     ) = _direct_recovery_case(tmp_path, monkeypatch, phase)
    operation = store.read_operation(attempt_id)
    instance_id = operation["instance_ids"][0]
    state_path = orchestrator.state_dir / "state.json"
    audit_path = orchestrator._attempt_path("P1", attempt_id)
    valid_state_bytes = state_path.read_bytes()
    valid_audit_bytes = audit_path.read_bytes()
    _remove_attempt_claim(orchestrator, "P1", attempt_id)
    cleanup_calls = _record_cleanup(monkeypatch)
    provider.calls.clear()
    with engine.single_runner(store.state_dir):
        refused = fixture_lifecycle.FixtureRecovery(
            store=store, registry=runtime.manager.registry,
        ).reconcile(operation_id=attempt_id)[0]
    assert refused.code == "FIXTURE_RECORD_INVALID"
    assert not refused.cleaned
    assert "fixture_operation_claim" not in json.loads(
        state_path.read_text(encoding="utf-8"),
    )["prs"]["P1"]["execution"]
    assert "fixture_operation_claim" not in json.loads(
        audit_path.read_text(encoding="utf-8"),
    )
    assert cleanup_calls == []
    # Only explicit restoration of both durable copies authorizes cleanup.
    state_path.write_bytes(valid_state_bytes)
    audit_path.write_bytes(valid_audit_bytes)
    orchestrator.state = json.loads(valid_state_bytes)
    with engine.single_runner(store.state_dir):
        recovered = fixture_lifecycle.FixtureRecovery(
            store=store, registry=runtime.manager.registry,
        ).reconcile(operation_id=attempt_id)[0]
    assert recovered.cleaned and recovered.code is None
    assert cleanup_calls == [attempt_id]
    assert provider.calls == []
    persisted = store.read_operation(attempt_id)
    assert persisted["phase"] == FixturePhase.CLEANED.value
    assert store.read_instance(instance_id)["phase"] == FixturePhase.CLEANED.value
    if phase == FixturePhase.LAUNCHING.value:
        assert persisted["workload"] == {"launched": True, "process": identity}


def test_workflow_startup_recovery_refuses_missing_claim_before_new_effects(
    tmp_path, monkeypatch,
):
    (case, repo, orchestrator, runtime, provider, store, attempt_id, _identity
     ) = _direct_recovery_case(
        tmp_path, monkeypatch, FixturePhase.READY.value, stage="CODE",
    )
    operation = store.read_operation(attempt_id)
    instance_id = operation["instance_ids"][0]
    operation_path = store.operation_path(attempt_id)
    instance_path = store.instance_path(instance_id)
    state_path, audit_path = _remove_attempt_claim(orchestrator, "P1", attempt_id)
    operation_bytes = operation_path.read_bytes()
    instance_bytes = instance_path.read_bytes()
    provider.calls.clear()
    coder = orchestrator.coder
    with pytest.raises(engine.StopWorkflow, match="FIXTURE_RECORD_INVALID"):
        _reconcile(orchestrator)
    assert operation_path.read_bytes() == operation_bytes
    assert instance_path.read_bytes() == instance_bytes
    assert "fixture_operation_claim" not in json.loads(
        state_path.read_text(encoding="utf-8"),
    )["prs"]["P1"]["execution"]
    assert "fixture_operation_claim" not in json.loads(
        audit_path.read_text(encoding="utf-8"),
    )
    assert provider.calls == []
    assert coder.tasks == []
    assert coder.qualifications == []
    entry = orchestrator.entry("P1")
    assert entry["stage"] == "CODE"
    assert entry["execution"]["id"] == attempt_id
    assert entry["execution"]["recovery"]["decision"] == "MANUAL_REQUIRED"
    assert entry["execution"]["recovery"]["reason"] == "FIXTURE_RECORD_INVALID"
    assert entry["attempt_counter"] == 1
    assert entry["step_attempt_admissions"] == []
    assert not any(item.get("to") in ("VERIFY", "PUBLISH") for item in entry.get("history", []))


def test_prepare_v2_refuses_new_operation_while_missing_claim_remains(
    tmp_path, monkeypatch,
):
    (case, repo, orchestrator, runtime, provider, store, attempt_id, _identity
     ) = _direct_recovery_case(tmp_path, monkeypatch, FixturePhase.READY.value)
    operation = store.read_operation(attempt_id)
    instance_id = operation["instance_ids"][0]
    operation_path = store.operation_path(attempt_id)
    instance_path = store.instance_path(instance_id)
    state_path, audit_path = _remove_attempt_claim(orchestrator, "P1", attempt_id)
    operation_bytes = operation_path.read_bytes()
    instance_bytes = instance_path.read_bytes()
    state_bytes = state_path.read_bytes()
    audit_bytes = audit_path.read_bytes()
    operations_before = sorted(path.name for path in store.operation_paths())
    instances_before = sorted(path.name for path in store.instance_paths())
    cleanup_calls = _record_cleanup(monkeypatch)
    provider.calls.clear()
    with engine.single_runner(store.state_dir):
        with pytest.raises(fixture_lifecycle.FixturePreparationError) as caught:
            runtime.manager.prepare_v2(
                operation_id="P1-00000002", pr_id="P1", stage="VERIFY",
                fixture_ids=["rustfs"], specs={"rustfs": _spec()},
                selection=repo.selection(), attestor=runtime.attestor,
                allocator=runtime.allocator,
                ambient=_ambient("http://127.0.0.1:1"),
            )
    assert caught.value.code == "FIXTURE_RECOVERY_REQUIRED"
    assert caught.value.evidence.get("code") == "FIXTURE_RECORD_INVALID"
    assert store.read_operation("P1-00000002") is None
    assert not store.operation_path("P1-00000002").exists()
    assert sorted(path.name for path in store.operation_paths()) == operations_before
    assert sorted(path.name for path in store.instance_paths()) == instances_before
    assert operation_path.read_bytes() == operation_bytes
    assert instance_path.read_bytes() == instance_bytes
    assert state_path.read_bytes() == state_bytes
    assert audit_path.read_bytes() == audit_bytes
    assert cleanup_calls == []
    assert provider.calls == []
    entry = orchestrator.entry("P1")
    assert entry["attempt_counter"] == 1
    assert entry["step_attempt_admissions"] == []


@pytest.mark.parametrize("stage", ["CODE", "VERIFY"])
def test_cleaned_operation_missing_claim_refuses_before_result_advance(
    tmp_path, monkeypatch, stage,
):
    (case, repo, orchestrator, runtime, provider, store, attempt_id, _identity
     ) = _direct_recovery_case(tmp_path, monkeypatch, FixturePhase.READY.value, stage=stage)
    with engine.single_runner(store.state_dir):
        cleaned = fixture_lifecycle.FixtureRecovery(
            store=store, registry=runtime.manager.registry,
        ).reconcile(operation_id=attempt_id)[0]
    assert cleaned.cleaned and cleaned.code is None
    operation = store.read_operation(attempt_id)
    instance_id = operation["instance_ids"][0]
    assert operation["phase"] == FixturePhase.CLEANED.value
    state_path, audit_path = _remove_attempt_claim(orchestrator, "P1", attempt_id)
    operation_path = store.operation_path(attempt_id)
    instance_path = store.instance_path(instance_id)
    operation_bytes = operation_path.read_bytes()
    instance_bytes = instance_path.read_bytes()
    with pytest.raises(FixtureLifecycleError) as caught:
        orchestrator._fixture_operation_cleaned("P1", attempt_id)
    assert caught.value.code == "FIXTURE_RECORD_INVALID"
    assert operation_path.read_bytes() == operation_bytes
    assert instance_path.read_bytes() == instance_bytes
    if stage == "CODE":
        record = {
            **orchestrator.entry("P1")["execution"],
            "result": {"status": "COMPLETED", "attempt_id": attempt_id},
        }
        coordinator = RecoveryCoordinator(orchestrator)
        with pytest.raises(engine.StopWorkflow, match="FIXTURE_RECORD_INVALID"):
            coordinator._require_fixture_cleaned("P1", record)
        entry = orchestrator.entry("P1")
        assert entry["stage"] == "CODE"
        assert entry["execution"]["recovery"]["decision"] == "MANUAL_REQUIRED"
        assert entry["execution"]["recovery"]["reason"] == "FIXTURE_RECORD_INVALID"
        assert not any(item.get("to") == "VERIFY" for item in entry.get("history", []))
        assert "fixture_operation_claim" not in json.loads(
            state_path.read_text(encoding="utf-8"),
        )["prs"]["P1"]["execution"]
        assert "fixture_operation_claim" not in json.loads(
            audit_path.read_text(encoding="utf-8"),
        )
    else:
        record = {
            **orchestrator.entry("P1")["execution"],
            "fixture_verify_pending_result": {"pending": True},
        }
        with pytest.raises(FixtureLifecycleError) as caught:
            orchestrator._validate_pending_verify_result(
                {"id": "P1"}, repo.root, record, {"pending": True},
            )
        assert caught.value.code == "FIXTURE_RECORD_INVALID"
        entry = orchestrator.entry("P1")
        assert entry["stage"] == "VERIFY"
        assert not any(item.get("to") == "PUBLISH" for item in entry.get("history", []))
    assert operation_path.read_bytes() == operation_bytes
    assert instance_path.read_bytes() == instance_bytes
    assert provider.calls == []


# ---------------------------------------------------------------------------
# T1: exact workflow/fixture correlation before provider effects
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mutation", [
    "wrong_pr", "wrong_stage", "wrong_attempt", "duplicate_operation",
    "changed_spec_pin", "missing_instance",
])
def test_t1_correlation_rejection_has_no_provider_effect(tmp_path, monkeypatch, mutation):
    _patch_scope(monkeypatch)
    check = _py("print('ok')")
    with HealthServer() as health:
        provider = FakeExternalProvider()
        case = tmp_path / mutation
        case.mkdir()
        repo = make_repo(case)
        runtime = _runtime(case, repo, provider, _ambient(health.endpoint))
        orchestrator = _orchestrator(case, repo, _spec(), runtime, RecordingCoder(), checks=[check])
        attempt_id = _begin(orchestrator, repo.root)
        _verify(orchestrator, repo.root)
        _finish(orchestrator)
        store = FixtureStore(case / "state")
        operation = store.read_operation(attempt_id)
        assert operation is not None and operation["phase"] == FixturePhase.CLEANED.value
        instance_id = operation["instance_ids"][0]
        instance = store.read_instance(instance_id)
        assert instance is not None
        provider.calls.clear()

        with engine.single_runner(case / "state"):
            if mutation == "wrong_pr":
                store.write_operation({**operation, "pr_id": "OTHER"})
            elif mutation == "wrong_stage":
                store.write_operation({**operation, "stage": "CODE_FIXUP"})
            elif mutation == "wrong_attempt":
                # A copied record under another canonical path is an orphan/duplicate claim.
                other = dict(operation, operation_id="P1-00000099")
                path = store.operation_path(other["operation_id"])
                path.write_text(json.dumps(other, sort_keys=True, indent=2) + "\n", encoding="utf-8")
                os.chmod(path, 0o600)
            elif mutation == "duplicate_operation":
                duplicate = store.operations / "duplicate.json"
                duplicate.write_text(json.dumps(operation, sort_keys=True, indent=2) + "\n", encoding="utf-8")
                os.chmod(duplicate, 0o600)
            elif mutation == "changed_spec_pin":
                store.write_instance({**instance, "spec_sha256": "0" * 64})
            elif mutation == "missing_instance":
                store.instance_path(instance_id).unlink()

        with pytest.raises(engine.StopWorkflow):
            _reconcile(orchestrator)
        assert provider.calls == []
        # No new attempt or check marker was launched.
        assert orchestrator.entry("P1")["attempt_counter"] == 1
        folder = orchestrator.artifact("P1") / f"verify-{attempt_id}"
        assert sorted(path.name for path in folder.glob("check-*.json")) == ["check-0.json"]


def test_t1_clean_operation_with_contradictory_scratch_or_cleanup_is_rejected(tmp_path, monkeypatch):
    _patch_scope(monkeypatch)
    with HealthServer() as health:
        provider = FakeExternalProvider()
        case = tmp_path / "case"
        case.mkdir()
        repo = make_repo(case)
        runtime = _runtime(case, repo, provider, _ambient(health.endpoint))
        orchestrator = _orchestrator(case, repo, _spec(), runtime, RecordingCoder(),
                                     checks=[_py("print('ok')")])
        attempt_id = _begin(orchestrator, repo.root)
        _verify(orchestrator, repo.root)
        _finish(orchestrator)
        store = FixtureStore(case / "state")
        operation = store.read_operation(attempt_id)
        instance = store.read_instance(operation["instance_ids"][0])
        provider.calls.clear()
        # Contradictory operation cleanup disposition while the journal says CLEANED.
        with engine.single_runner(case / "state"):
            store.write_operation({
                **operation,
                "cleanup": {"cleaned_instance_ids": [], "retained_instance_ids": [instance["instance_id"]]},
            })
        with pytest.raises(engine.StopWorkflow):
            _reconcile(orchestrator)
        assert provider.calls == []
        assert store.read_operation(attempt_id)["phase"] == FixturePhase.CLEANED.value


def test_t1_current_config_change_uses_original_pins_without_new_provider_effects(tmp_path, monkeypatch):
    _patch_scope(monkeypatch)
    with HealthServer() as health:
        provider = FakeExternalProvider()
        case = tmp_path / "case"
        case.mkdir()
        repo = make_repo(case)
        runtime = _runtime(case, repo, provider, _ambient(health.endpoint))
        orchestrator = _orchestrator(case, repo, _spec(), runtime, RecordingCoder(),
                                     checks=[_py("print('ok')")])
        wt = _write_worktree(repo.root, case / "state", "P1")
        orchestrator.transition("P1", "CODE", "test")
        orchestrator._begin_attempt("P1", "CODE")
        orchestrator._capture_baseline("P1", wt)
        attempt_id = orchestrator.entry("P1")["execution"]["id"]
        with engine.single_runner(case / "state"):
            session = _prepare_ready_operation(orchestrator, runtime, repo, "P1", "CODE")
            assert session.operation_id == attempt_id
        operation = FixtureStore(case / "state").read_operation(attempt_id)
        assert operation["phase"] == FixturePhase.READY.value
        provider.calls.clear()
        # Current configuration changes after the operation was journaled.
        from dataclasses import replace
        changed = replace(_spec(), exports={**_spec().exports, "NEW_FIXTURE_EXPORT": "${namespace}"})
        orchestrator.context = engine.WorkflowContext(
            repo.root, case / "roadmap.md", case / "state", guide=case / "guide.md",
            fixture_specs={"rustfs": changed},
        )
        # Recovery uses the original pinned spec; borrowed cleanup only releases
        # scratch and never provisions the changed declaration.
        _reconcile(orchestrator)
        assert FixtureStore(case / "state").read_operation(attempt_id)["phase"] == FixturePhase.CLEANED.value
        assert provider.calls == []
        assert orchestrator.entry("P1")["execution"]["fixture_recovery"]["phase"] == "CLEANED"


# ---------------------------------------------------------------------------
# T2: launch windows bind only exact durable identity; never replay
# ---------------------------------------------------------------------------


def _launching_case(tmp_path, monkeypatch, *, attempt_launch="LAUNCHED", process_alive=False,
                    audit_override=None):
    _patch_scope(monkeypatch)
    health = HealthServer()
    health.__enter__()
    provider = FakeExternalProvider()
    case = tmp_path / "case"
    case.mkdir()
    repo = make_repo(case)
    runtime = _runtime(case, repo, provider, _ambient(health.endpoint))
    orchestrator = _orchestrator(case, repo, _spec(), runtime, RecordingCoder(),
                                 checks=[_py("print('ok')")])
    wt = _write_worktree(repo.root, case / "state", "P1")
    orchestrator.transition("P1", "CODE", "test")
    orchestrator._begin_attempt("P1", "CODE")
    orchestrator._capture_baseline("P1", wt)
    attempt_id = orchestrator.entry("P1")["execution"]["id"]
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(300)" if process_alive else "pass"],
        start_new_session=True, stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    identity = process_identity(child.pid)
    if not process_alive:
        child.wait(timeout=10)
    with engine.single_runner(case / "state"):
        session = _prepare_ready_operation(orchestrator, runtime, repo, "P1", "CODE")
        store = FixtureStore(case / "state")
        operation = store.read_operation(attempt_id)
        store.write_operation({**operation, "phase": FixturePhase.LAUNCHING.value})
    if attempt_launch == "LAUNCHED":
        orchestrator._update_attempt("P1", launch_state="LAUNCHED", process=identity)
    elif attempt_launch == "LAUNCHING":
        orchestrator._update_attempt("P1", launch_state="LAUNCHING", process=None)
    if audit_override is not None:
        audit = json.loads(orchestrator._attempt_path("P1", attempt_id).read_text())
        audit.update(audit_override)
        orchestrator._attempt_path("P1", attempt_id).write_text(json.dumps(audit, sort_keys=True))
    provider.calls.clear()
    return (case, repo, orchestrator, runtime, provider, attempt_id, identity,
            session, health, child)


def test_t2_launching_binds_exact_attempt_identity_and_cleans_before_outcome(tmp_path, monkeypatch):
    case, repo, orchestrator, runtime, provider, attempt_id, identity, _session, health, child = _launching_case(
        tmp_path, monkeypatch, attempt_launch="LAUNCHED", process_alive=False,
    )
    try:
        with pytest.raises(engine.StopWorkflow, match="RECOVERY_CODING_OUTCOME_UNKNOWN"):
            _reconcile(orchestrator)
    finally:
        health.__exit__(None, None, None)
    store = FixtureStore(case / "state")
    operation = store.read_operation(attempt_id)
    assert operation["phase"] == FixturePhase.CLEANED.value
    assert operation["workload"] == {"launched": True, "process": identity}
    assert process_status(identity) == "EXITED"
    assert provider.calls == []
    execution = orchestrator.entry("P1")["execution"]
    assert execution["fixture_operation"]["phase"] == FixturePhase.CLEANED.value
    assert execution["fixture_recovery"]["operation_id"] == attempt_id
    assert orchestrator.entry("P1")["step_attempt_counts"]["code"] == 0


@pytest.mark.parametrize("attempt_launch,audit_override,expected", [
    ("LAUNCHING", None, "FIXTURE_WORKLOAD_UNKNOWN"),
    ("LAUNCHED", {"process": {"pid": 1, "boot_id": "00000000-0000-0000-0000-000000000000",
                              "start_ticks": "1"}}, "FIXTURE_RECORD_INVALID"),
])
def test_t2_unproven_or_conflicting_launch_identity_is_retained_without_effect(
    tmp_path, monkeypatch, attempt_launch, audit_override, expected,
):
    case, repo, orchestrator, runtime, provider, attempt_id, identity, _session, health, child = _launching_case(
        tmp_path, monkeypatch, attempt_launch=attempt_launch,
        process_alive=False, audit_override=audit_override,
    )
    try:
        with pytest.raises(engine.StopWorkflow, match=expected):
            _reconcile(orchestrator)
    finally:
        health.__exit__(None, None, None)
    operation = FixtureStore(case / "state").read_operation(attempt_id)
    assert operation["phase"] == FixturePhase.LAUNCHING.value
    assert operation["workload"] == {"launched": False, "process": None}
    assert provider.calls == []


def test_t2_active_process_retains_uncertain_and_never_destroys(tmp_path, monkeypatch):
    case, repo, orchestrator, runtime, provider, attempt_id, identity, _session, health, child = _launching_case(
        tmp_path, monkeypatch, attempt_launch="LAUNCHED", process_alive=True,
    )
    try:
        with pytest.raises(engine.StopWorkflow, match="FIXTURE_WORKLOAD_ACTIVE"):
            _reconcile(orchestrator)
        operation = FixtureStore(case / "state").read_operation(attempt_id)
        assert operation["phase"] == FixturePhase.ACTIVE.value
        assert operation["workload"]["process"] == identity
        assert process_status(identity) == "ACTIVE"
        assert provider.calls == []
    finally:
        child.kill()
        child.wait(timeout=10)
        health.__exit__(None, None, None)


def test_t2_ready_operation_contradicting_attempt_launch_is_rejected(tmp_path, monkeypatch):
    _patch_scope(monkeypatch)
    with HealthServer() as health:
        provider = FakeExternalProvider()
        case = tmp_path / "case"
        case.mkdir()
        repo = make_repo(case)
        runtime = _runtime(case, repo, provider, _ambient(health.endpoint))
        orchestrator = _orchestrator(case, repo, _spec(), runtime, RecordingCoder(),
                                     checks=[_py("print('ok')")])
        wt = _write_worktree(repo.root, case / "state", "P1")
        orchestrator.transition("P1", "VERIFY", "test")
        orchestrator._begin_attempt("P1", "VERIFY")
        orchestrator._capture_baseline("P1", wt)
        attempt_id = orchestrator.entry("P1")["execution"]["id"]
        child = subprocess.Popen(["true"], start_new_session=True)
        identity = process_identity(child.pid)
        child.wait(timeout=10)
        with engine.single_runner(case / "state"):
            _prepare_ready_operation(orchestrator, runtime, repo, "P1", "VERIFY")
        orchestrator._update_attempt("P1", launch_state="LAUNCHED", process=identity)
        provider.calls.clear()
        with pytest.raises(engine.StopWorkflow, match="FIXTURE_RECORD_INVALID"):
            _reconcile(orchestrator)
        operation = FixtureStore(case / "state").read_operation(attempt_id)
        assert operation["phase"] == FixturePhase.READY.value
        assert provider.calls == []


# ---------------------------------------------------------------------------
# T4/T5: pending VERIFY result recovery, no replay, correction preservation
# ---------------------------------------------------------------------------


def _crash_verify(tmp_path, checks, fault="after_pending_before_cleanup"):
    with HealthServer() as health:
        case = tmp_path / "case"
        case.mkdir()
        repo = make_repo(case)
        completed = _run_child(case, health.endpoint, checks, "VERIFY", fault)
        assert completed.returncode == 73, (completed.returncode, completed.stdout, completed.stderr)
        return case, repo, health


def test_t4_positive_pending_result_finalizes_once_after_cleanup(tmp_path, monkeypatch):
    _patch_scope(monkeypatch)
    marker = tmp_path / "child-invocations"
    check = _py(
        "import pathlib; "
        f"p=pathlib.Path({str(marker)!r}); "
        "p.write_text(str(int(p.read_text()) + 1) if p.exists() else '1'); "
        "print('ok')"
    )
    with HealthServer() as health:
        case = tmp_path / "case"
        case.mkdir()
        repo = make_repo(case)
        completed = _run_child(case, health.endpoint, [check], "VERIFY",
                               "after_pending_before_cleanup")
        assert completed.returncode == 73, (completed.returncode, completed.stdout, completed.stderr)
        store = FixtureStore(case / "state")
        state = json.loads((case / "state" / "state.json").read_text())
        rec = state["prs"]["P1"]["execution"]
        attempt_id = rec["id"]
        assert rec[PENDING_KEY]["checks"][0]["classification"] == "PASS"
        assert store.read_operation(attempt_id)["phase"] == FixturePhase.QUIESCING.value
        assert marker.read_text() == "1"
        provider = FakeExternalProvider()
        runtime = _runtime(case, repo, provider, _ambient(health.endpoint))
        fresh = _orchestrator(case, repo, _spec(), runtime, RecordingCoder(), checks=[check])
        _reconcile(fresh)
        entry = fresh.entry("P1")
        assert entry["stage"] == "PUBLISH"
        assert entry["latest_verify_attempt"] == attempt_id
        assert entry["execution"]["status"] == "RECOVERED"
        assert entry["execution"]["fixture_recovery"]["disposition"] == "CLEANED"
        assert store.read_operation(attempt_id)["phase"] == FixturePhase.CLEANED.value
        assert marker.read_text() == "1"
        assert provider.calls == []
        # A second reconciliation must not re-run or double-finalize.
        _reconcile(fresh)
        assert fresh.entry("P1")["stage"] == "PUBLISH"
        assert marker.read_text() == "1"


def test_t4_negative_pending_result_preserves_feedback_and_correction_history(tmp_path, monkeypatch):
    _patch_scope(monkeypatch)
    marker = tmp_path / "child-invocations"
    negative = _py(
        "import pathlib, sys; "
        f"p=pathlib.Path({str(marker)!r}); "
        "p.write_text(str(int(p.read_text()) + 1) if p.exists() else '1'); "
        "sys.stderr.write('AssertionError: expected failure\\n'); sys.exit(1)"
    )
    with HealthServer() as health:
        case = tmp_path / "case"
        case.mkdir()
        repo = make_repo(case)
        completed = _run_child(case, health.endpoint, [negative], "VERIFY",
                               "after_pending_before_cleanup")
        assert completed.returncode == 73
        store = FixtureStore(case / "state")
        state = json.loads((case / "state" / "state.json").read_text())
        rec = state["prs"]["P1"]["execution"]
        attempt_id = rec["id"]
        feedback = case / "state" / "artifacts" / "P1" / "plan.md"
        feedback.parent.mkdir(parents=True, exist_ok=True)
        plan_bytes = b"# Plan\n## Scope\nold plan bytes preserved\n"
        feedback.write_bytes(plan_bytes)
        pins_before = dict(state["prs"]["P1"].get("handoff_artifacts", {}))
        provider = FakeExternalProvider()
        runtime = _runtime(case, repo, provider, _ambient(health.endpoint))
        fresh = _orchestrator(case, repo, _spec(), runtime, RecordingCoder(), checks=[negative])
        _reconcile(fresh)
        entry = fresh.entry("P1")
        assert entry["stage"] == "REPLAN"
        assert entry["fixups"] == 1
        assert entry["active_feedback"] == "feedback-1.json"
        loaded = json.loads((case / "state" / "artifacts" / "P1" / "feedback-1.json").read_text())
        assert loaded["source"] == "deterministic_checks"
        assert loaded["previous_plan"] == "plan.md"
        assert loaded["findings"][0]["id"] == "CHECK-0"
        assert "AssertionError" in loaded["findings"][0]["stderr_tail"]
        assert entry["execution"]["step_result"]["verdict"] == "CHECKS_FAILED"
        assert store.read_operation(attempt_id)["phase"] == FixturePhase.CLEANED.value
        assert marker.read_text() == "1"
        assert feedback.read_bytes() == plan_bytes
        assert entry.get("handoff_artifacts", {}).get("plan.md") == pins_before.get("plan.md")
        assert provider.calls == []


@pytest.mark.parametrize("tamper", ["missing_pending", "altered_artifact", "altered_metadata",
                                   "altered_result", "missing_manifest"])
def test_t4_unproven_or_altered_result_never_replays_or_publishes(tmp_path, monkeypatch, tamper):
    _patch_scope(monkeypatch)
    marker = tmp_path / "child-invocations"
    check = _py(
        "import pathlib; "
        f"p=pathlib.Path({str(marker)!r}); "
        "p.write_text(str(int(p.read_text()) + 1) if p.exists() else '1'); "
        "print('ok')"
    )
    with HealthServer() as health:
        case = tmp_path / "case"
        case.mkdir()
        repo = make_repo(case)
        completed = _run_child(case, health.endpoint, [check], "VERIFY",
                               "after_pending_before_cleanup")
        assert completed.returncode == 73
        state_file = case / "state" / "state.json"
        state = json.loads(state_file.read_text())
        rec = state["prs"]["P1"]["execution"]
        attempt_id = rec["id"]
        folder = case / "state" / "artifacts" / "P1" / f"verify-{attempt_id}"
        if tamper == "missing_pending":
            rec.pop(PENDING_KEY)
            state_file.write_text(json.dumps(state, sort_keys=True, indent=2) + "\n")
            audit_path = case / "state" / "attempts" / "P1" / f"{attempt_id}.json"
            audit = json.loads(audit_path.read_text())
            audit.pop(PENDING_KEY)
            audit_path.write_text(json.dumps(audit, sort_keys=True, indent=2) + "\n")
        elif tamper == "altered_artifact":
            (folder / "check-0.stdout").write_text("changed\n")
        elif tamper == "altered_metadata":
            metadata = json.loads((folder / "check-0.json").read_text())
            metadata["classification"] = "NEGATIVE"
            (folder / "check-0.json").write_text(json.dumps(metadata, sort_keys=True, indent=2))
        elif tamper == "altered_result":
            result = json.loads((folder / "result.json").read_text())
            result["checks"][0]["reason"] = "CHECK_FAILED"
            (folder / "result.json").write_text(json.dumps(result, sort_keys=True, indent=2))
        elif tamper == "missing_manifest":
            (folder / "checks.json").unlink()
        provider = FakeExternalProvider()
        runtime = _runtime(case, repo, provider, _ambient(health.endpoint))
        fresh = _orchestrator(case, repo, _spec(), runtime, RecordingCoder(), checks=[check])
        with pytest.raises(engine.StopWorkflow):
            _reconcile(fresh)
        entry = fresh.entry("P1")
        assert entry["stage"] == "VERIFY"
        assert not any(
            item.get("verdict") == "CHECKS_PASSED" for item in entry.get("step_results", [])
        )
        assert all(item.get("to") != "PUBLISH" for item in entry.get("history", []))
        assert marker.read_text() == "1"
        # Fixture resources are still safely cleaned, but no result is promoted.
        if tamper != "missing_pending":
            assert FixtureStore(case / "state").read_operation(attempt_id)["phase"] == (
                FixturePhase.CLEANED.value
            )


def _cleaned_crashed_pending_verify(tmp_path, health, monkeypatch, check):
    """Run the real crash child, then reconcile its fixture operation to CLEANED."""
    _patch_scope(monkeypatch)
    case = tmp_path / "case"
    case.mkdir()
    repo = make_repo(case)
    completed = _run_child(case, health.endpoint, [check], "VERIFY",
                           "after_pending_before_cleanup")
    assert completed.returncode == 73, (
        completed.returncode, completed.stdout, completed.stderr,
    )
    state = json.loads((case / "state" / "state.json").read_text())
    attempt_id = state["prs"]["P1"]["execution"]["id"]
    provider = FakeExternalProvider()
    runtime = _runtime(case, repo, provider, _ambient(health.endpoint))
    store = FixtureStore(case / "state")
    with engine.single_runner(case / "state"):
        cleaned = fixture_lifecycle.FixtureRecovery(
            store=store, registry=runtime.manager.registry,
        ).reconcile(operation_id=attempt_id)[0]
    assert cleaned.cleaned and cleaned.code is None
    operation = store.read_operation(attempt_id)
    assert operation is not None
    assert operation["phase"] == FixturePhase.CLEANED.value
    instance_id = operation["instance_ids"][0]
    journals = (
        store.operation_path(attempt_id).read_bytes(),
        store.instance_path(instance_id).read_bytes(),
    )
    provider.calls.clear()
    return case, repo, runtime, provider, store, attempt_id, journals


def _tamper_pending_check_path(case, attempt_id, field="metadata_path"):
    state_file = case / "state" / "state.json"
    state = json.loads(state_file.read_text(encoding="utf-8"))
    record = state["prs"]["P1"]["execution"]
    assert record["id"] == attempt_id
    pending = record[PENDING_KEY]
    previous = pending["checks"][0][field]
    assert isinstance(previous, str)
    pending["checks"][0][field] = f"{previous}\u0000"
    state_file.write_text(
        json.dumps(state, sort_keys=True, indent=2) + "\n", encoding="utf-8",
    )
    return previous


def _fixture_journals(store, attempt_id):
    operation = store.read_operation(attempt_id)
    assert operation is not None
    instance_id = operation["instance_ids"][0]
    return (
        store.operation_path(attempt_id).read_bytes(),
        store.instance_path(instance_id).read_bytes(),
    )


def test_t4_malformed_pending_path_same_stage_refuses_manual_recovery(
    tmp_path, monkeypatch,
):
    marker = tmp_path / "child-invocations"
    check = _py(
        "import pathlib; "
        f"p=pathlib.Path({str(marker)!r}); "
        "p.write_text(str(int(p.read_text()) + 1) if p.exists() else '1'); "
        "print('ok')"
    )
    with HealthServer() as health:
        case, repo, runtime, provider, store, attempt_id, journals = (
            _cleaned_crashed_pending_verify(tmp_path, health, monkeypatch, check)
        )
        assert marker.read_text() == "1"
        _tamper_pending_check_path(case, attempt_id)
        fresh = _orchestrator(
            case, repo, _spec(), runtime, RecordingCoder(), checks=[check],
        )
        before = json.loads((case / "state" / "state.json").read_text())["prs"]["P1"]
        before_history = json.dumps(before.get("history"), sort_keys=True)
        before_results = json.dumps(before.get("step_results"), sort_keys=True)
        before_counts = (
            before.get("attempt_counter"), before.get("step_attempt_counts"),
            before.get("step_attempt_admissions"),
        )
        with pytest.raises(engine.StopWorkflow, match="RECOVERY_VERIFY_RESULT_INVALID"):
            _reconcile(fresh)
        entry = fresh.entry("P1")
        assert entry["stage"] == "VERIFY"
        assert entry["execution"]["recovery"] == {
            "decision": "MANUAL_REQUIRED",
            "reason": "RECOVERY_VERIFY_RESULT_INVALID",
        }
        assert entry.get("attempt_counter") == before_counts[0]
        assert entry.get("step_attempt_counts") == before_counts[1]
        assert entry.get("step_attempt_admissions") == before_counts[2]
        assert json.dumps(entry.get("history"), sort_keys=True) == before_history
        assert json.dumps(entry.get("step_results"), sort_keys=True) == before_results
        assert entry["execution"].get("step_result") is None
        assert not any(
            item.get("verdict") == "CHECKS_PASSED"
            for item in entry.get("step_results", [])
        )
        assert all(
            item.get("to") not in ("PUBLISH", "REPLAN")
            for item in entry.get("history", [])
        )
        assert marker.read_text() == "1"
        assert provider.calls == []
        assert _fixture_journals(store, attempt_id) == journals


@pytest.mark.parametrize("target", ["PUBLISH", "REPLAN"])
def test_t4_malformed_pending_path_changed_stage_refuses_transition(
    tmp_path, monkeypatch, target,
):
    marker = tmp_path / "child-invocations"
    if target == "PUBLISH":
        check = _py(
            "import pathlib; "
            f"p=pathlib.Path({str(marker)!r}); "
            "p.write_text(str(int(p.read_text()) + 1) if p.exists() else '1'); "
            "print('ok')"
        )
    else:
        check = _py(
            "import pathlib, sys; "
            f"p=pathlib.Path({str(marker)!r}); "
            "p.write_text(str(int(p.read_text()) + 1) if p.exists() else '1'); "
            "sys.stderr.write('AssertionError: expected failure\\n'); sys.exit(1)"
        )
    with HealthServer() as health:
        case, repo, runtime, provider, store, attempt_id, journals = (
            _cleaned_crashed_pending_verify(tmp_path, health, monkeypatch, check)
        )
        assert marker.read_text() == "1"
        setup = _orchestrator(
            case, repo, _spec(), runtime, RecordingCoder(), checks=[check],
        )
        if target == "PUBLISH":
            setup._record_step_result(
                "P1", stage="VERIFY", outcome="POSITIVE", verdict="CHECKS_PASSED",
            )
            setup.transition("P1", "PUBLISH", "all configured checks passed")
        else:
            folder = setup.artifact("P1") / f"verify-{attempt_id}"
            setup._finalize_verify("P1", attempt_id, [{
                "id": "CHECK-0", "severity": "high", "file": "<check>",
                "description": "Check failed: false (exit 1)",
                "required_fix": "Fix underlying check without weakening it.",
                "check_index": 0, "exit_code": 1, "reason": "CHECK_FAILED",
                "stdout_path": str(folder / "check-0.stdout"),
                "stderr_path": str(folder / "check-0.stderr"),
                "stdout_tail": "", "stderr_tail": "AssertionError: expected failure",
            }])
        assert setup.entry("P1")["stage"] == target
        _tamper_pending_check_path(case, attempt_id)
        fresh = _orchestrator(
            case, repo, _spec(), runtime, RecordingCoder(), checks=[check],
        )
        before = json.loads((case / "state" / "state.json").read_text())["prs"]["P1"]
        before_history = json.dumps(before.get("history"), sort_keys=True)
        before_results = json.dumps(before.get("step_results"), sort_keys=True)
        before_counts = (
            before.get("attempt_counter"), before.get("step_attempt_counts"),
            before.get("step_attempt_admissions"),
        )
        with pytest.raises(engine.StopWorkflow, match="FIXTURE_VALIDATION_FAILED"):
            _reconcile(fresh)
        entry = fresh.entry("P1")
        assert entry["stage"] == target
        assert entry["execution"]["recovery"] == {
            "decision": "MANUAL_REQUIRED",
            "reason": "FIXTURE_VALIDATION_FAILED",
        }
        assert entry.get("attempt_counter") == before_counts[0]
        assert entry.get("step_attempt_counts") == before_counts[1]
        assert entry.get("step_attempt_admissions") == before_counts[2]
        assert json.dumps(entry.get("history"), sort_keys=True) == before_history
        assert json.dumps(entry.get("step_results"), sort_keys=True) == before_results
        assert marker.read_text() == "1"
        assert provider.calls == []
        assert _fixture_journals(store, attempt_id) == journals


def test_t4_pending_result_is_secret_free_and_bounded(tmp_path, monkeypatch):
    _patch_scope(monkeypatch)
    secret = "fixture-secret-workflow-sentinel-91ab"
    check = _py(
        "import os, sys; "
        "print('out-' + os.environ['FIXTURE_SECRET_KEY']); "
        "sys.stderr.write('AssertionError: ' + os.environ['FIXTURE_SECRET_KEY'] + '\\n'); "
        "sys.exit(1)"
    )
    with HealthServer() as health:
        ambient = {**_ambient(health.endpoint), "FIXTURE_SECRET_KEY": secret}
        provider = FakeExternalProvider()
        case = tmp_path / "case"
        case.mkdir()
        repo = make_repo(case)
        runtime = _runtime(case, repo, provider, ambient)
        orchestrator = _orchestrator(case, repo, _spec(), runtime, RecordingCoder(), checks=[check])
        attempt_id = _begin(orchestrator, repo.root)
        _verify(orchestrator, repo.root)
        _finish(orchestrator)
        rec = orchestrator.entry("P1")["execution"]
        pending = rec[PENDING_KEY]
        assert len(json.dumps(pending)) < 512 * 1024
        assert secret not in json.dumps(pending)
        assert secret not in _state_text(case / "state")
        assert "[REDACTED]" in (orchestrator.artifact("P1") / f"verify-{attempt_id}" /
                                "check-0.stdout").read_text()


# ---------------------------------------------------------------------------
# T3: coding recovery requires cleanup and preserves admission budgets
# ---------------------------------------------------------------------------


def _clean_coding_attempt(tmp_path, monkeypatch, *, admitted: bool, edits: bool):
    _patch_scope(monkeypatch)
    health = HealthServer()
    health.__enter__()
    provider = FakeExternalProvider()
    case = tmp_path / "case"
    case.mkdir()
    repo = make_repo(case)
    runtime = _runtime(case, repo, provider, _ambient(health.endpoint))
    orchestrator = _orchestrator(case, repo, _spec(), runtime, RecordingCoder(),
                                 checks=[_py("print('ok')")])
    wt = _write_worktree(repo.root, case / "state", "P1")
    orchestrator.transition("P1", "CODE", "test")
    orchestrator._begin_attempt("P1", "CODE")
    orchestrator._capture_baseline("P1", wt)
    attempt_id = orchestrator.entry("P1")["execution"]["id"]
    with engine.single_runner(case / "state"):
        session = _prepare_ready_operation(orchestrator, runtime, repo, "P1", "CODE")
        if admitted:
            orchestrator._admit_agent_attempt("P1", "code")
        session.abort()
    if edits:
        (wt / "changed.txt").write_text("partial edit\n")
    return case, repo, orchestrator, runtime, provider, attempt_id, wt, health


def test_t3_admitted_unlaunched_attempt_keeps_spent_slot_and_uses_new_attempt(tmp_path, monkeypatch):
    case, repo, orchestrator, runtime, provider, attempt_id, wt, health = _clean_coding_attempt(
        tmp_path, monkeypatch, admitted=True, edits=False,
    )
    try:
        assert orchestrator.entry("P1")["step_attempt_counts"]["code"] == 1
        _reconcile(orchestrator)
        entry = orchestrator.entry("P1")
        rec = entry["execution"]
        assert rec["id"] == attempt_id
        assert rec["status"] == "INTERRUPTED"
        assert rec["recovery"]["decision"] == "CODING_NOT_LAUNCHED_RETRY"
        assert entry["step_attempt_counts"]["code"] == 1
        assert FixtureStore(case / "state").read_operation(attempt_id)["phase"] == "CLEANED"
        # New coding attempt gets a new identity; the old admitted slot is not refunded.
        orchestrator._begin_attempt("P1", "CODE")
        new_id = orchestrator.entry("P1")["execution"]["id"]
        assert new_id != attempt_id
        orchestrator.attempt_limits["code"] = 1
        with pytest.raises(engine.AttemptBudgetBlocked):
            orchestrator._check_attempt_budget("P1", "code")
    finally:
        health.__exit__(None, None, None)


def test_t3_cleaned_pre_admission_retry_does_not_spend_code_budget(tmp_path, monkeypatch):
    _patch_scope(monkeypatch)
    with HealthServer() as health:
        provider = FakeExternalProvider()
        case = tmp_path / "case"
        case.mkdir()
        repo = make_repo(case)
        runtime = _runtime(case, repo, provider, _ambient(health.endpoint))
        coder = RecordingCoder(qualify=False)
        orchestrator = _orchestrator(case, repo, _spec(), runtime, coder, checks=[_py("print('ok')")])
        wt = _write_worktree(repo.root, case / "state", "P1")
        orchestrator.transition("P1", "CODE", "test")
        orchestrator._begin_attempt("P1", "CODE")
        orchestrator._capture_baseline("P1", wt)
        with engine.single_runner(case / "state"):
            with pytest.raises(fixture_lifecycle.FixturePreparationError):
                orchestrator._coding(wt, "P1", "code", "implement")
            orchestrator._record_step_result(
                "P1", stage="CODE", execution_status="FAILED",
                failure_category="CONFIGURATION", error_code="FIXTURE_QUALIFICATION_FAILED",
            )
            orchestrator._finish_attempt("P1", "FAILED", "FIXTURE_QUALIFICATION_FAILED")
            first = orchestrator.entry("P1")["execution"]["id"]
            RecoveryCoordinator(orchestrator).reconcile()
            assert orchestrator._failed_attempt_retries["P1"] == first
            orchestrator._begin_attempt("P1", "CODE")
        entry = orchestrator.entry("P1")
        assert entry["execution"]["id"] != first
        assert entry["step_attempt_counts"]["code"] == 0
        archived = json.loads(orchestrator._attempt_path("P1", first).read_text())
        assert archived["fixture_recovery"]["disposition"] == "CLEANED"
        assert archived["fixture_operation"]["phase"] == "CLEANED"


def test_t4_exited_coding_child_with_partial_edits_replans_without_relaunch(tmp_path, monkeypatch):
    _patch_scope(monkeypatch)
    health = HealthServer()
    health.__enter__()
    try:
        provider = FakeExternalProvider()
        case = tmp_path / "case"
        case.mkdir()
        repo = make_repo(case)
        runtime = _runtime(case, repo, provider, _ambient(health.endpoint))
        coder = RecordingCoder()
        orchestrator = _orchestrator(case, repo, _spec(), runtime, coder,
                                     checks=[_py("print('ok')")])
        wt = _write_worktree(repo.root, case / "state", "P1")
        orchestrator.transition("P1", "CODE", "test")
        orchestrator._begin_attempt("P1", "CODE")
        orchestrator._capture_baseline("P1", wt)
        attempt_id = orchestrator.entry("P1")["execution"]["id"]
        child = subprocess.Popen(["true"], start_new_session=True)
        identity = process_identity(child.pid)
        child.wait(timeout=10)
        with engine.single_runner(case / "state"):
            _prepare_ready_operation(orchestrator, runtime, repo, "P1", "CODE")
            store = FixtureStore(case / "state")
            operation = store.read_operation(attempt_id)
            store.write_operation({
                **operation, "phase": "ACTIVE",
                "workload": {"launched": True, "process": identity},
            })
        # Leave the fixture operation active with an exited identity, the
        # worktree partially edited, and no completed report/result.
        (wt / "partial.txt").write_text("partial\n")
        orchestrator._update_attempt("P1", launch_state="LAUNCHED", process=identity)
        provider.calls.clear()
        _reconcile(orchestrator)
        entry = orchestrator.entry("P1")
        assert entry["stage"] == "REPLAN"
        assert entry["execution"]["status"] == "RECOVERED"
        assert entry["execution"]["recovery"]["decision"] == "PARTIAL_CODING_REPLAN"
        assert coder.tasks == []
        assert provider.calls == []
        feedback = json.loads((orchestrator.artifact("P1") / "feedback-1.json").read_text())
        assert feedback["source"] == "interrupted_coding"
    finally:
        health.__exit__(None, None, None)


def test_t5_prelaunch_verify_failure_with_cleaned_resources_retries_new_attempt(tmp_path, monkeypatch):
    _patch_scope(monkeypatch)
    with HealthServer() as health:
        provider = FakeExternalProvider()
        case = tmp_path / "case"
        case.mkdir()
        repo = make_repo(case)
        runtime = _runtime(case, repo, provider, _ambient(health.endpoint))
        orchestrator = _orchestrator(case, repo, _spec(), runtime, RecordingCoder(),
                                     checks=[_py("print('ok')")])
        wt = _write_worktree(repo.root, case / "state", "P1")
        orchestrator.transition("P1", "VERIFY", "test")
        orchestrator._begin_attempt("P1", "VERIFY")
        orchestrator._capture_baseline("P1", wt)
        attempt_id = orchestrator.entry("P1")["execution"]["id"]
        provider.fail_validate = RuntimeError("provider unavailable")
        with pytest.raises(engine.StepExecutionError) as failure:
            _verify(orchestrator, wt)
        exc = failure.value
        orchestrator._record_step_result(
            "P1", stage="VERIFY", execution_status="FAILED",
            failure_category=exc.failure_category, error_code=exc.code,
        )
        orchestrator._finish_attempt("P1", "FAILED", exc.code)
        orchestrator.stop("P1", f"StepExecutionError: {exc}")
        assert orchestrator.entry("P1")["stage"] == "STOPPED"
        store = FixtureStore(case / "state")
        assert store.read_operation(attempt_id)["phase"] == FixturePhase.CLEANED.value
        provider.fail_validate = None
        provider.calls.clear()
        _reconcile(orchestrator)
        assert orchestrator.entry("P1")["stage"] == "VERIFY"
        assert orchestrator._failed_attempt_retries["P1"] == attempt_id
        orchestrator._begin_attempt("P1", "VERIFY")
        new_id = orchestrator.entry("P1")["execution"]["id"]
        assert new_id != attempt_id
        orchestrator._capture_baseline("P1", wt)
        _verify(orchestrator, wt)
        orchestrator._finish_attempt("P1", "SUCCEEDED")
        assert orchestrator.entry("P1")["stage"] == "PUBLISH"
        assert store.read_operation(new_id)["phase"] == FixturePhase.CLEANED.value
        assert store.read_operation(attempt_id)["phase"] == FixturePhase.CLEANED.value


def test_t4_unclassified_pending_result_stops_without_replay(tmp_path, monkeypatch):
    _patch_scope(monkeypatch)
    marker = tmp_path / "child-invocations"
    check = _py(
        "import pathlib, sys; "
        f"p=pathlib.Path({str(marker)!r}); "
        "p.write_text(str(int(p.read_text()) + 1) if p.exists() else '1'); "
        "sys.stderr.write('Unexpected harness output\\n'); sys.exit(2)"
    )
    with HealthServer() as health:
        case = tmp_path / "case"
        case.mkdir()
        repo = make_repo(case)
        completed = _run_child(case, health.endpoint, [check], "VERIFY",
                               "after_pending_before_cleanup")
        assert completed.returncode == 73
        provider = FakeExternalProvider()
        runtime = _runtime(case, repo, provider, _ambient(health.endpoint))
        fresh = _orchestrator(case, repo, _spec(), runtime, RecordingCoder(), checks=[check])
        _reconcile(fresh)
        entry = fresh.entry("P1")
        assert entry["stage"] == "STOPPED"
        assert entry["execution"]["status"] == "FAILED"
        assert entry["execution"]["reason_code"] == "VERIFY_CHECK_UNCLASSIFIED"
        assert not any(
            item.get("verdict") == "CHECKS_PASSED" for item in entry.get("step_results", [])
        )
        assert marker.read_text() == "1"
        assert provider.calls == []
        store = FixtureStore(case / "state")
        attempt_id = entry["execution"]["id"]
        assert store.read_operation(attempt_id)["phase"] == FixturePhase.CLEANED.value


def test_t5_full_workflow_uses_production_pi_adapter_across_restart(tmp_path, monkeypatch):
    _patch_scope(monkeypatch)
    counter = tmp_path / "verify-counter"
    check_script = tmp_path / "check.py"
    check_script.write_text("\n".join([
        "import pathlib, sys",
        f"c = pathlib.Path({str(counter)!r})",
        "if not c.exists():",
        "    c.write_text('1')",
        "    sys.stderr.write('AssertionError: initial negative\\n')",
        "    sys.exit(1)",
        "c.write_text(c.read_text() + '2')",
        "print('verified')",
    ]) + "\n")
    check = f"{sys.executable} {check_script}"
    with HealthServer() as health:
        ambient = {
            **_ambient(health.endpoint),
            _PROBE_RECEIPT_ENV: str(tmp_path / "probe.json"),
            _CHILD_RECEIPT_ENV: str(tmp_path / "child.json"),
        }
        provider = FakeExternalProvider()
        case = tmp_path / "case"
        case.mkdir()
        repo = make_repo(case)
        runtime = _runtime(case, repo, provider, ambient)
        cli = tmp_path / "pi-workflow-cli"
        _fake_native_coding_cli(
            cli, adapter="pi", endpoint=health.endpoint, ambient=ambient,
        )
        def make_coder():
            return PiAdapter(
                provider="test-provider", model="test-model",
                executable=str(cli), reasoning_effort="high",
            )
        orchestrator = _orchestrator(
            case, repo, _spec(), runtime, make_coder(), checks=[check],
        )
        orchestrator.context = replace(
            orchestrator.context,
            coding_settings=CodingSettings(backoff=BackoffSettings(enabled=False)),
        )
        plan = ("## Scope\n" + "Plan detail for production adapter workflow. " * 10 +
                "\n## Steps\n1. implement\n## Tests\n- tests\n"
                "## Decision Matrix\n| D | yes |\n## Stop Conditions\nSTOP\n")
        orchestrator._persist_handoff("P1", "plan.md", (plan + "\n").encode())
        orchestrator.entry("P1")["active_plan"] = "plan.md"
        orchestrator.save()
        orchestrator.transition("P1", "CODE", "plan ready")
        orchestrator._begin_attempt("P1", "CODE")
        orchestrator._capture_baseline("P1", repo.root)
        code_id = orchestrator.entry("P1")["execution"]["id"]
        with engine.single_runner(case / "state"):
            result = orchestrator._coding(repo.root, "P1", "code", "implement")
        assert result.adapter == "pi" and result.attempt_id == code_id
        orchestrator._finish_attempt("P1", "SUCCEEDED")
        orchestrator.transition("P1", "VERIFY", "code done")
        orchestrator._begin_attempt("P1", "VERIFY")
        orchestrator._capture_baseline("P1", repo.root)
        verify_id = orchestrator.entry("P1")["execution"]["id"]
        with engine.single_runner(case / "state"):
            orchestrator.verify(orchestrator.config["prs"][0], repo.root)
        orchestrator._finish_attempt("P1", "SUCCEEDED")
        assert orchestrator.entry("P1")["stage"] == "REPLAN"
        admission = [
            item for item in orchestrator.entry("P1")["step_attempt_admissions"]
            if item["attempt_id"] == code_id
        ]
        assert len(admission) == 1
        assert admission[0]["agent_identity"]["adapter"] == "pi"
        feedback = (orchestrator.artifact("P1") / "feedback-1.json").read_bytes()
        plan_bytes = (orchestrator.artifact("P1") / "plan.md").read_bytes()
        # Fresh orchestrator from disk preserves plan/feedback/adapter evidence.
        fresh = _orchestrator(
            case, repo, _spec(), runtime, make_coder(), checks=[check],
        )
        fresh.context = replace(
            fresh.context,
            coding_settings=CodingSettings(backoff=BackoffSettings(enabled=False)),
        )
        restored = fresh.entry("P1")
        assert restored["step_attempt_admissions"] == orchestrator.entry("P1")["step_attempt_admissions"]
        assert (fresh.artifact("P1") / "feedback-1.json").read_bytes() == feedback
        assert (fresh.artifact("P1") / "plan.md").read_bytes() == plan_bytes
        plan2 = ("## Scope\n" + "Revised plan detail for production adapter workflow. " * 10 +
                 "\n## Steps\n1. fix\n## Tests\n- tests\n"
                 "## Decision Matrix\n| D | yes |\n## Stop Conditions\nSTOP\n")
        fresh._persist_handoff("P1", "plan-fixup-1.md", (plan2 + "\n").encode())
        fresh.entry("P1")["active_plan"] = "plan-fixup-1.md"
        fresh.save()
        fresh._begin_attempt("P1", "REPLAN")
        fresh._capture_baseline("P1", repo.root)
        fresh._record_step_result("P1", stage="REPLAN", outcome="POSITIVE", verdict="READY")
        fresh.transition("P1", "CODE_FIXUP", "replanned")
        fresh._finish_attempt("P1", "SUCCEEDED")
        fresh._begin_attempt("P1", "CODE_FIXUP")
        fresh._capture_baseline("P1", repo.root)
        fixup_id = fresh.entry("P1")["execution"]["id"]
        with engine.single_runner(case / "state"):
            fixup_result = fresh._coding(repo.root, "P1", "fixup", "fix implementation")
        assert fixup_result.adapter == "pi" and fixup_result.attempt_id == fixup_id
        fresh._finish_attempt("P1", "SUCCEEDED")
        fresh.transition("P1", "VERIFY", "fixup done")
        fresh._begin_attempt("P1", "VERIFY")
        fresh._capture_baseline("P1", repo.root)
        verify_two = fresh.entry("P1")["execution"]["id"]
        with engine.single_runner(case / "state"):
            fresh.verify(fresh.config["prs"][0], repo.root)
        fresh._finish_attempt("P1", "SUCCEEDED")
        assert fresh.entry("P1")["stage"] == "PUBLISH"
        assert counter.read_text() == "12"
        assert len({code_id, verify_id, fixup_id, verify_two}) == 4
        assert fresh.entry("P1")["step_attempt_counts"]["code"] == 2
        assert (fresh.artifact("P1") / "feedback-1.json").read_bytes() == feedback
        assert (fresh.artifact("P1") / "plan.md").read_bytes() == plan_bytes
        assert provider.calls.count(("validate", "rustfs")) >= 4

@pytest.mark.parametrize("stage", ["CODE", "CODE_FIXUP"])
def test_coding_signal_before_admission_cleans_without_spending_slot(
    tmp_path, stage,
):
    check = _py("print('ok')")
    with HealthServer() as health:
        case = tmp_path / f"pre-{stage.lower()}"
        case.mkdir()
        repo = make_repo(case)
        probe_receipt = case / "probe.json"
        child_receipt = case / "coding-child.json"
        completed = _run_child(
            case, health.endpoint, [check], stage,
            "coding_signal_before_admission",
            probe_receipt=probe_receipt, child_receipt=child_receipt,
            coding_hold=0,
        )
        assert completed.returncode == 75, (
            completed.returncode, completed.stdout[-1000:], completed.stderr[-2000:],
        )
        state_file = case / "state" / "state.json"
        state = json.loads(state_file.read_text(encoding="utf-8"))
        entry = state["prs"]["P1"]
        record = entry["execution"]
        attempt_id = record["id"]
        store = FixtureStore(case / "state")
        operation = store.read_operation(attempt_id)
        assert operation is not None
        assert operation["stage"] == stage
        assert operation["phase"] == FixturePhase.CLEANED.value
        assert operation["workload"] == {"launched": False, "process": None}
        assert operation["error"]["code"] == "FIXTURE_INTERRUPTED"
        assert operation["cleanup"]["retained_instance_ids"] == []
        assert record["status"] == "RUNNING"
        assert record["launch_state"] == "NOT_STARTED"
        assert record["process"] is None
        assert not child_receipt.exists()
        assert probe_receipt.exists()
        prior = _prior_correction_evidence(case, state)
        expected_count = 1 if stage == "CODE_FIXUP" else 0
        assert entry["step_attempt_counts"]["code"] == expected_count
        admissions = [
            item for item in entry["step_attempt_admissions"]
            if item["attempt_id"] == attempt_id
        ]
        assert admissions == []
        assert list(entry["step_attempt_admissions"]) == prior["prior_admissions"]

        provider = FakeExternalProvider()
        runtime = _runtime(case, repo, provider, _ambient(health.endpoint))
        fresh = _orchestrator(
            case, repo, _spec(), runtime, RecordingCoder(), checks=[check],
        )
        _reconcile(fresh)
        restored = fresh.entry("P1")
        assert restored["stage"] == stage
        assert restored["execution"]["id"] == attempt_id
        assert restored["execution"]["status"] == "INTERRUPTED"
        assert restored["execution"]["recovery"]["decision"] == (
            "CODING_NOT_LAUNCHED_RETRY"
        )
        assert restored["step_attempt_counts"]["code"] == expected_count
        assert list(restored["step_attempt_admissions"]) == prior["prior_admissions"]
        assert not child_receipt.exists()
        wt = case / "state" / "worktrees" / "P1"
        assert worktree_snapshot(wt, engine.git) == restored["execution"]["baseline"]
        fresh._require_unchanged_fixture_baseline("P1", wt)
        assert FixtureStore(case / "state").read_operation(attempt_id)["phase"] == (
            FixturePhase.CLEANED.value
        )
        assert provider.calls == []
        _assert_prior_correction_preserved(
            case, {"prs": {"P1": restored}}, prior, stage,
        )
        _forget_worktree(repo.root, "P1")


@pytest.mark.parametrize("stage", ["CODE", "CODE_FIXUP"])
@pytest.mark.parametrize("edits", ["partial", "unchanged"])
def test_coding_signal_after_admission_preserves_slot_and_handles_outcome(
    tmp_path, stage, edits,
):
    check = _py("print('ok')")
    with HealthServer() as health:
        case = tmp_path / f"post-{stage.lower()}-{edits}"
        case.mkdir()
        repo = make_repo(case)
        probe_receipt = case / "probe.json"
        child_receipt = case / "coding-child.json"
        child = _start_child(
            case, health.endpoint, [check], stage,
            "coding_signal_after_admission",
            probe_receipt=probe_receipt, child_receipt=child_receipt,
            coding_hold=30.0,
        )
        identity = None
        try:
            attempt_id, identity, _operation = _wait_coding_launch(
                case, child_receipt, child,
            )
            receipt = json.loads(child_receipt.read_text(encoding="utf-8"))
            assert identity["pid"] == receipt["pid"]
            os.kill(child.pid, signal.SIGINT)
            out, err = child.communicate(timeout=120)
            assert child.returncode == 75, (
                child.returncode, out[-1000:], err[-2000:],
            )
            state_file = case / "state" / "state.json"
            state = json.loads(state_file.read_text(encoding="utf-8"))
            entry = state["prs"]["P1"]
            record = entry["execution"]
            assert record["id"] == attempt_id
            assert record["status"] == "RUNNING"
            assert record["launch_state"] == "LAUNCHED"
            assert record["process"] == identity
            audit = json.loads(
                (case / "state" / "attempts" / "P1" / f"{attempt_id}.json")
                .read_text(encoding="utf-8")
            )
            assert audit["launch_state"] == "LAUNCHED"
            assert audit["process"] == identity
            store = FixtureStore(case / "state")
            operation = store.read_operation(attempt_id)
            assert operation is not None
            assert process_status(identity) == "EXITED"
            assert operation["phase"] == FixturePhase.CLEANED.value
            assert operation["workload"] == {
                "launched": True, "process": identity,
            }
            assert operation["cleanup"]["retained_instance_ids"] == []
            expected_count = 2 if stage == "CODE_FIXUP" else 1
            assert entry["step_attempt_counts"]["code"] == expected_count
            target_admissions = [
                item for item in entry["step_attempt_admissions"]
                if item["attempt_id"] == attempt_id
            ]
            assert len(target_admissions) == 1
            assert target_admissions[0]["number"] == expected_count
            assert target_admissions[0]["agent_identity"]["adapter"] == "pi"
            assert entry.get("latest_coding_attempt") != attempt_id
            assert not any(
                item.get("attempt_id") == attempt_id
                for item in entry.get("coding_results", [])
            )
            assert probe_receipt.exists()
            prior = _prior_correction_evidence(case, state)
            child_bytes = child_receipt.read_bytes()

            wt = case / "state" / "worktrees" / "P1"
            if edits == "partial":
                (wt / "src").mkdir(parents=True, exist_ok=True)
                (wt / "src" / "allowed.py").write_text(
                    "partial allowed edit\n", encoding="utf-8",
                )
            provider = FakeExternalProvider()
            runtime = _runtime(case, repo, provider, _ambient(health.endpoint))
            fresh = _orchestrator(
                case, repo, _spec(), runtime, RecordingCoder(), checks=[check],
            )
            if edits == "partial":
                _reconcile(fresh)
                restored = fresh.entry("P1")
                assert restored["stage"] == "REPLAN"
                assert restored["execution"]["id"] == attempt_id
                assert restored["execution"]["status"] == "RECOVERED"
                assert restored["execution"]["recovery"]["decision"] == (
                    "PARTIAL_CODING_REPLAN"
                )
                assert restored["step_attempt_counts"]["code"] == expected_count
                assert child_receipt.read_bytes() == child_bytes
                assert len([
                    item for item in restored["step_attempt_admissions"]
                    if item["attempt_id"] == attempt_id
                ]) == 1
                revision = 2 if stage == "CODE_FIXUP" else 1
                feedback = json.loads(
                    (fresh.artifact("P1") / f"feedback-{revision}.json")
                    .read_text(encoding="utf-8")
                )
                assert feedback["source"] == "interrupted_coding"
                assert feedback["previous_plan"] == (
                    "plan-fixup-1.md" if stage == "CODE_FIXUP" else "plan.md"
                )
                _assert_prior_correction_preserved(
                    case, {"prs": {"P1": restored}}, prior, stage,
                )
                assert provider.calls == []
                # A second restart must not replay the coding child or spend a slot.
                _reconcile(fresh)
                assert fresh.entry("P1")["step_attempt_counts"]["code"] == expected_count
                assert child_receipt.read_bytes() == child_bytes
            else:
                with pytest.raises(engine.StopWorkflow, match="RECOVERY_CODING_OUTCOME_UNKNOWN"):
                    _reconcile(fresh)
                restored = fresh.entry("P1")
                assert restored["stage"] == stage
                assert restored["execution"]["id"] == attempt_id
                assert restored["execution"]["recovery"] == {
                    "decision": "MANUAL_REQUIRED",
                    "reason": "RECOVERY_CODING_OUTCOME_UNKNOWN",
                }
                assert restored["step_attempt_counts"]["code"] == expected_count
                assert child_receipt.read_bytes() == child_bytes
                assert len([
                    item for item in restored["step_attempt_admissions"]
                    if item["attempt_id"] == attempt_id
                ]) == 1
                _assert_prior_correction_preserved(
                    case, {"prs": {"P1": restored}}, prior, stage,
                )
                assert provider.calls == []
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=10)
            if identity is not None and process_status(identity) != "EXITED":
                try:
                    os.killpg(identity["pid"], signal.SIGKILL)
                except ProcessLookupError:
                    pass
                deadline = time.monotonic() + 10
                while process_status(identity) != "EXITED" and time.monotonic() < deadline:
                    time.sleep(0.05)
            _forget_worktree(repo.root, "P1")

def test_coding_signal_pre_admission_suppressed_reaches_missed_boundary(tmp_path):
    check = _py("print('ok')")
    with HealthServer() as health:
        case = tmp_path / "suppressed-pre"
        case.mkdir()
        repo = make_repo(case)
        probe_receipt = case / "probe.json"
        child_receipt = case / "coding-child.json"
        completed = _run_child(
            case, health.endpoint, [check], "CODE",
            "coding_signal_before_admission",
            probe_receipt=probe_receipt, child_receipt=child_receipt,
            coding_hold=0, extra_env={"CG_WORKFLOW_SUPPRESS_SIGNAL": "1"},
        )
        # Suppressing the signal bypasses the intended cancellation boundary,
        # reaches admission and launch, and ends at the missed-injection code.
        assert completed.returncode == 74, (
            completed.returncode, completed.stdout[-1000:], completed.stderr[-2000:],
        )
        assert completed.returncode != 75
        state = json.loads(
            (case / "state" / "state.json").read_text(encoding="utf-8")
        )
        record = state["prs"]["P1"]["execution"]
        assert record["launch_state"] == "LAUNCHED"
        assert state["prs"]["P1"]["step_attempt_counts"]["code"] == 1
        assert child_receipt.exists()
        _forget_worktree(repo.root, "P1")


def test_coding_signal_post_admission_suppressed_reaches_missed_boundary(tmp_path):
    check = _py("print('ok')")
    with HealthServer() as health:
        case = tmp_path / "suppressed-post"
        case.mkdir()
        repo = make_repo(case)
        probe_receipt = case / "probe.json"
        child_receipt = case / "coding-child.json"
        child = _start_child(
            case, health.endpoint, [check], "CODE",
            "coding_signal_after_admission",
            probe_receipt=probe_receipt, child_receipt=child_receipt,
            coding_hold=2.0,
        )
        try:
            attempt_id, identity, _operation = _wait_coding_launch(
                case, child_receipt, child,
            )
            # Intentionally suppress the post-launch signal and let the child
            # finish normally; it must reach the missed-injection code after
            # proving admission and launch occurred.
            out, err = child.communicate(timeout=60)
            assert child.returncode == 74, (
                child.returncode, out[-1000:], err[-2000:],
            )
            assert child.returncode != 75
            state = json.loads(
                (case / "state" / "state.json").read_text(encoding="utf-8")
            )
            entry = state["prs"]["P1"]
            record = entry["execution"]
            assert record["id"] == attempt_id
            assert record["launch_state"] == "LAUNCHED"
            assert record["process"] == identity
            assert entry["step_attempt_counts"]["code"] == 1
            assert child_receipt.exists()
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=10)
            if process_status(identity if "identity" in locals() else None) != "EXITED":
                if "identity" in locals() and isinstance(identity, dict):
                    try:
                        os.killpg(identity["pid"], signal.SIGKILL)
                    except ProcessLookupError:
                        pass
            _forget_worktree(repo.root, "P1")

@pytest.mark.parametrize("stage", ["CODE", "CODE_FIXUP"])
def test_coding_signal_after_admission_live_identity_is_retained(
    tmp_path, stage,
):
    check = _py("print('ok')")
    with HealthServer() as health:
        case = tmp_path / f"live-{stage.lower()}"
        case.mkdir()
        repo = make_repo(case)
        probe_receipt = case / "probe.json"
        child_receipt = case / "coding-child.json"
        child = _start_child(
            case, health.endpoint, [check], stage,
            "coding_signal_after_admission",
            probe_receipt=probe_receipt, child_receipt=child_receipt,
            coding_hold=30.0, extra_env={"CG_WORKFLOW_STICKY_CODING": "1"},
        )
        identity = None
        try:
            attempt_id, identity, _operation = _wait_coding_launch(
                case, child_receipt, child,
            )
            os.kill(child.pid, signal.SIGINT)
            out, err = child.communicate(timeout=120)
            assert child.returncode == 75, (
                child.returncode, out[-1000:], err[-2000:],
            )
            assert process_status(identity) == "ACTIVE"
            state = json.loads(
                (case / "state" / "state.json").read_text(encoding="utf-8")
            )
            entry = state["prs"]["P1"]
            record = entry["execution"]
            assert record["id"] == attempt_id
            assert record["status"] == "RUNNING"
            assert record["launch_state"] == "LAUNCHED"
            assert record["process"] == identity
            store = FixtureStore(case / "state")
            operation = store.read_operation(attempt_id)
            assert operation is not None
            assert operation["phase"] == FixturePhase.UNCERTAIN.value
            assert operation["workload"] == {
                "launched": True, "process": identity,
            }
            assert operation["error"]["code"] == "FIXTURE_WORKLOAD_ACTIVE"
            expected_count = 2 if stage == "CODE_FIXUP" else 1
            assert entry["step_attempt_counts"]["code"] == expected_count
            prior = _prior_correction_evidence(case, state)
            child_bytes = child_receipt.read_bytes()
            provider = FakeExternalProvider()
            runtime = _runtime(case, repo, provider, _ambient(health.endpoint))
            fresh = _orchestrator(
                case, repo, _spec(), runtime, RecordingCoder(), checks=[check],
            )
            with pytest.raises(engine.StopWorkflow, match="FIXTURE_WORKLOAD_ACTIVE"):
                _reconcile(fresh)
            restored = fresh.entry("P1")
            assert restored["stage"] == stage
            assert restored["execution"]["id"] == attempt_id
            assert restored["execution"]["recovery"] == {
                "decision": "MANUAL_REQUIRED",
                "reason": "FIXTURE_WORKLOAD_ACTIVE",
            }
            assert restored["step_attempt_counts"]["code"] == expected_count
            assert child_receipt.read_bytes() == child_bytes
            retained = store.read_operation(attempt_id)
            assert retained is not None
            assert retained["phase"] != FixturePhase.CLEANED.value
            assert retained["workload"]["process"] == identity
            assert process_status(identity) == "ACTIVE"
            assert provider.calls == []
            _assert_prior_correction_preserved(
                case, {"prs": {"P1": restored}}, prior, stage,
            )
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=10)
            if identity is not None and process_status(identity) != "EXITED":
                try:
                    os.killpg(identity["pid"], signal.SIGKILL)
                except ProcessLookupError:
                    pass
                deadline = time.monotonic() + 10
                while process_status(identity) != "EXITED" and time.monotonic() < deadline:
                    time.sleep(0.05)
            _forget_worktree(repo.root, "P1")


def test_verify_observation_interrupt_propagates_without_verify_result(
    tmp_path, monkeypatch,
):
    _patch_scope(monkeypatch)
    case = tmp_path / "case"
    case.mkdir()
    repo = make_repo(case)
    provider = FakeExternalProvider()
    runtime = _runtime(case, repo, provider, _ambient("http://127.0.0.1:1"))
    orchestrator = _orchestrator(
        case, repo, _spec(), runtime, RecordingCoder(), checks=["true"],
    )
    orchestrator.transition("P1", "VERIFY", "test")
    orchestrator._begin_attempt("P1", "VERIFY")
    orchestrator._capture_baseline("P1", repo.root)
    attempt_id = orchestrator.entry("P1")["execution"]["id"]
    identity = {
        "pid": 4242,
        "boot_id": "12345678-1234-4234-8234-123456789abc",
        "start_ticks": "77",
    }
    with engine.single_runner(case / "state"):
        session = _prepare_ready_operation(
            orchestrator, runtime, repo, "P1", "VERIFY",
        )
        provider.calls.clear()
        state_file = case / "state" / "state.json"
        before_state = state_file.read_bytes()
        observed: list[object] = []
        admitted: list[bool] = []

        def observe(observed_identity):
            observed.append(observed_identity)
            raise KeyboardInterrupt()

        with pytest.raises(KeyboardInterrupt):
            session.run_workload(
                qualify=lambda connections: None,
                admit=lambda: admitted.append(True),
                launch=lambda: identity,
                quiesce=lambda observed_identity, timeout: None,
                observe=observe,
            )
        assert observed == [identity]
        assert admitted == [True]
        assert provider.calls == []
        assert state_file.read_bytes() == before_state
        entry = json.loads(state_file.read_text(encoding="utf-8"))["prs"]["P1"]
        assert entry["stage"] == "VERIFY"
        assert entry["execution"]["id"] == attempt_id
        assert not any(
            item.get("verdict") == "CHECKS_PASSED"
            for item in entry.get("step_results", [])
        )
        assert all(item.get("to") != "PUBLISH" for item in entry.get("history", []))
        operation = FixtureStore(case / "state").read_operation(attempt_id)
        assert operation is not None
        assert operation["phase"] == FixturePhase.UNCERTAIN.value
        assert operation["error"]["code"] == "FIXTURE_INTERRUPTED"
        assert operation["workload"] == {"launched": True, "process": identity}


@pytest.mark.parametrize("interrupt", [KeyboardInterrupt, SystemExit])
def test_redacted_operation_record_propagates_interrupt(interrupt):
    from codegrinder.fixture_coding import redacted_operation_record

    class Interrupted:
        def redacted(self):
            raise interrupt("fixture-secret-sentinel")

    with pytest.raises(interrupt):
        redacted_operation_record(Interrupted())

    class Broken:
        def redacted(self):
            raise RuntimeError("fixture-secret-sentinel")

    assert redacted_operation_record(Broken()) is None

    class Valid:
        def redacted(self):
            return {"operation_id": None, "fixtures": []}

    assert redacted_operation_record(Valid()) == {
        "operation_id": None, "fixtures": [],
    }


@pytest.mark.parametrize("fault", [
    "signal_before_verify_admission",
    "signal_after_verify_launch",
])
def test_workflow_e2e_child_signal_exit_path_without_podman(
    tmp_path, monkeypatch, fault,
):
    import importlib.util

    child_path = ROOT / "tests" / "fixture_workflow_e2e_child.py"
    spec = importlib.util.spec_from_file_location(
        "fixture_workflow_e2e_child_under_test", child_path,
    )
    assert spec is not None and spec.loader is not None
    child = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(child)
    case = tmp_path / "case"
    case.mkdir()
    make_repo(case)
    (case / "roadmap.md").write_text("# Roadmap\n", encoding="utf-8")
    (case / "guide.md").write_text("# Guide\n", encoding="utf-8")

    class SignalOrchestrator:
        def __init__(self, *args, **kwargs):
            self.fixture_runtime = kwargs.get("fixture_runtime")
            self.config = {"prs": [{"id": "P1"}]}

        def entry(self, pid):
            return {"execution": {"id": "P1-00000001", "pr_id": pid}}

        def transition(self, *args, **kwargs):
            return None

        def _begin_attempt(self, *args, **kwargs):
            return None

        def _capture_baseline(self, *args, **kwargs):
            return None

        def _update_attempt(self, *args, **kwargs):
            return None

        def verify(self, *args, **kwargs):
            os.kill(os.getpid(), signal.SIGINT)
            raise AssertionError("SIGINT was not delivered as KeyboardInterrupt")

    saved_cleanup = fixture_lifecycle._cleanup_operation
    saved_check = engine.base_reconciliation.check_candidate
    saved_modified = engine.base_reconciliation.modified_paths
    saved_validate = engine.validate_paths
    monkeypatch.setattr(child.engine, "DefaultOrchestrator", SignalOrchestrator)
    try:
        result = child.main(["--case", str(case), "--fault", fault])
    finally:
        fixture_lifecycle._cleanup_operation = saved_cleanup
        engine.base_reconciliation.check_candidate = saved_check
        engine.base_reconciliation.modified_paths = saved_modified
        engine.validate_paths = saved_validate
    assert child.SIGNAL_EXIT_CODE == 75
    assert result == 75
