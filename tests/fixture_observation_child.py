"""Disposable child for observation crash/restart and second-interruption cases.

It owns the real single-runner lock, production engine/recovery/fixture
lifecycle and real child processes. Selected durable observation boundaries
exit abruptly with status 73 so the parent can restart from disk.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

from codegrinder import attempt_observation, engine, fixture_lifecycle
from codegrinder.recovery import process_identity, process_status
from fixture_podman_support import GitRepo, make_repo
from test_fixture_coding import (
    FakeExternalProvider,
    HealthServer,
    RecordingCoder,
    _ambient,
    _runtime,
    _spec,
)
from test_fixture_verify import _orchestrator

EXIT_CODE = 73
PLAN = (
    "## Scope\n" + ("Verified observation crash design. " * 12)
    + "\n## Steps\n## Tests\n## Decision Matrix\n## Stop Conditions\n"
)


def _crash() -> None:
    os._exit(EXIT_CODE)


def _seed_planned(orchestrator) -> None:
    pid = "P1"
    orchestrator._begin_attempt(pid, "PLAN")
    orchestrator._admit_agent_attempt(pid, "plan")
    orchestrator._persist_handoff(pid, "plan.md", (PLAN + "\n").encode("utf-8"))
    entry = orchestrator.entry(pid)
    entry["active_plan"] = "plan.md"
    orchestrator._record_step_result(pid, stage="PLAN", outcome="POSITIVE", verdict="READY")
    orchestrator.transition(pid, "CODE", "test")
    orchestrator._finish_attempt(pid, "SUCCEEDED")


def _build(case: Path, *, fixture: bool, checks: list[str] | None = None):
    repo_root = case / "trusted"
    if not (repo_root / ".git").exists():
        make_repo(case)
    gitrepo = GitRepo(repo_root)
    selected_checks = ["true"] if checks is None else list(checks)
    if fixture:
        health = HealthServer()
        health.__enter__()
        provider = FakeExternalProvider()
        runtime = _runtime(case, gitrepo, provider, _ambient(health.endpoint))
        coder = RecordingCoder()
        orchestrator = _orchestrator(
            case, gitrepo, _spec(), runtime, coder,
            checks=selected_checks, fixtures=True,
        )
        return orchestrator, coder, gitrepo, health
    orchestrator = _orchestrator(
        case, gitrepo, _spec(), None, RecordingCoder(),
        checks=selected_checks, fixtures=False,
    )
    return orchestrator, orchestrator.coder, gitrepo, None


_VERIFY_SCRIPT = "verify-check.py"
_VERIFY_WITNESS = "verify-check-witness.json"
_SCAN_TARGET_KINDS = ("WORKTREE", "CHECK_DIR")


def _scan_log_line(targets: object) -> str:
    """Render only bounded allowlisted target kinds for disposable scan logs."""
    present: set[str] = set()
    if isinstance(targets, (list, tuple)):
        for target in targets:
            if isinstance(target, dict):
                kind = target.get("kind")
                if isinstance(kind, str) and kind in _SCAN_TARGET_KINDS:
                    present.add(kind)
    kinds = ",".join(kind for kind in _SCAN_TARGET_KINDS if kind in present)
    return f"SCAN:{kinds}\n"


def _verify_check_command(case: Path) -> str:
    return f"{sys.executable} {case / _VERIFY_SCRIPT}"


def _write_verify_check_script(case: Path) -> None:
    state_dir = case / "state"
    witness = case / _VERIFY_WITNESS
    script = case / _VERIFY_SCRIPT
    script.write_text(
        "import json, os, pathlib, time\n"
        f"state = pathlib.Path({str(state_dir)!r})\n"
        f"witness_path = pathlib.Path({str(witness)!r})\n"
        "record = json.loads((state / 'state.json').read_text())['prs']['P1']['execution']\n"
        "assert record['stage'] == 'VERIFY'\n"
        "ancestors = []\n"
        "pid = os.getpid()\n"
        "for _ in range(32):\n"
        "    ancestors.append(pid)\n"
        "    try:\n"
        "        data = pathlib.Path(f'/proc/{pid}/stat').read_text()\n"
        "        ppid = int(data.rsplit(')', 1)[1].split()[1])\n"
        "    except Exception:\n"
        "        break\n"
        "    if ppid <= 1 or ppid in ancestors:\n"
        "        break\n"
        "    pid = ppid\n"
        "witness = {\n"
        "    'attempt_id': record['id'], 'check_index': 0,\n"
        "    'pid': os.getpid(), 'ancestors': ancestors,\n"
        "}\n"
        "witness_path.write_text(json.dumps(witness, sort_keys=True), encoding='utf-8')\n"
        "while True:\n"
        "    time.sleep(1)\n",
        encoding="utf-8",
    )


def _verify_launch_observed(
    case: Path, fixture: bool, record: object, witness: object,
) -> bool:
    if not isinstance(record, dict) or not isinstance(witness, dict):
        return False
    attempt_id = record.get("id")
    if (
        not isinstance(attempt_id, str)
        or record.get("stage") != "VERIFY"
        or record.get("status") != "RUNNING"
        or witness.get("attempt_id") != attempt_id
        or witness.get("check_index") != 0
    ):
        return False
    pid = witness.get("pid")
    ancestors = witness.get("ancestors")
    if (
        type(pid) is not int
        or pid <= 0
        or not isinstance(ancestors, list)
        or not 1 <= len(ancestors) <= 64
        or any(type(item) is not int or item <= 0 for item in ancestors)
        or pid not in ancestors
    ):
        return False
    state_dir = case / "state"
    marker = record.get(attempt_observation.MARKER_KEY)
    if not isinstance(marker, dict):
        return False
    identity = attempt_observation.identity_from_marker(
        state_dir, marker, pr_id="P1", stage="VERIFY", attempt_id=attempt_id,
    )
    check_identity = attempt_observation.check_identity(identity, 0)
    process = record.get("process")
    if not isinstance(process, dict) or process.get("pid") not in ancestors:
        return False
    baseline_snapshot = attempt_observation.read_snapshot(
        state_dir, check_identity, "check-0-baseline.json",
        expected_phases={attempt_observation.PHASE_BASELINE},
    )
    if baseline_snapshot is None:
        return False
    if attempt_observation.read_snapshot(
        state_dir, check_identity, "check-0-final.json",
        expected_phases={attempt_observation.PHASE_FINAL},
    ) is not None:
        return False
    if fixture:
        if (
            record.get("launch_state") != "LAUNCHED"
            or process.get("pid") == pid
            or process_status(process) != "ACTIVE"
        ):
            return False
        manifest_path = (
            state_dir / "artifacts" / "P1" / f"verify-{attempt_id}" / "checks.json"
        )
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if attempt_observation._bind_manifest_observation(
            manifest_path, manifest, expected_identity=identity,
        ) is None:
            return False
        entry = manifest.get("observation", {}).get("checks", {}).get("0")
        if not isinstance(entry, dict):
            return False
        baseline_pin = entry.get("baseline")
        if (
            baseline_pin is None
            or entry.get("final") is not None
            or entry.get("launched") is not True
            or entry.get("launch_state") != "LAUNCHED"
            or baseline_snapshot[1] != baseline_pin
        ):
            return False
        return True
    if record.get("launch_state") != "LAUNCHED":
        return False
    validated = attempt_observation.validate_marker(
        marker, state_dir=state_dir, pr_id="P1", stage="VERIFY",
        attempt_id=attempt_id,
    )
    entry = validated.get("checks", {}).get("0")
    if not isinstance(entry, dict):
        return False
    baseline_pin = entry.get("baseline")
    return (
        baseline_pin is not None
        and entry.get("final") is None
        and entry.get("launched") is True
        and entry.get("launch_state") == "LAUNCHED"
        and baseline_snapshot[1] == baseline_pin
    )


def _verify_watchdog(case: Path, fixture: bool) -> None:
    witness_path = case / _VERIFY_WITNESS
    state_path = case / "state" / "state.json"
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        try:
            witness = json.loads(witness_path.read_text(encoding="utf-8"))
            state = json.loads(state_path.read_text(encoding="utf-8"))
            record = state["prs"]["P1"]["execution"]
        except (OSError, ValueError, KeyError, TypeError):
            time.sleep(0.05)
            continue
        try:
            if _verify_launch_observed(case, fixture, record, witness):
                _crash()
        except Exception:
            pass
        time.sleep(0.05)
    message = "VERIFY launch boundary was not observed before the watchdog deadline"
    try:
        (case / "verify-watchdog-error").write_text(message + "\n", encoding="utf-8")
    except OSError:
        pass
    try:
        sys.stderr.write(message + "\n")
        sys.stderr.flush()
    except Exception:
        pass
    os._exit(74)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--case", required=True)
    parser.add_argument("--action", required=True)
    parser.add_argument("--fixture", action="store_true")
    args = parser.parse_args(argv)
    case = Path(args.case)
    case.mkdir(parents=True, exist_ok=True)
    engine.base_reconciliation.check_candidate = lambda *a, **k: None
    engine.base_reconciliation.modified_paths = lambda *a, **k: {"src/file.py"}
    engine.validate_paths = lambda *a, **k: None

    verify_script = case / _VERIFY_SCRIPT
    if args.action in ("verify_free", "verify_fixture"):
        _write_verify_check_script(case)
    verify_checks = (
        [_verify_check_command(case)] if verify_script.is_file() else ["true"]
    )
    if args.action == "recover":
        from codegrinder.recovery_runner import RecoveryCoordinator

        orchestrator, _coder, repo, health = _build(
            case, fixture=args.fixture, checks=verify_checks,
        )
        scan_log = os.environ.get("CG_OBSERVATION_SCAN_LOG", "")
        if scan_log:
            original_linux = attempt_observation.collect_linux_processes

            def scanning_linux(targets):
                with open(scan_log, "a", encoding="utf-8") as handle:
                    handle.write(_scan_log_line(targets))
                return original_linux(targets)

            attempt_observation.collect_linux_processes = scanning_linux
        event_log = os.environ.get("CG_OBSERVATION_EVENT_LOG", "")
        if event_log:
            original_cleanup = fixture_lifecycle._cleanup_operation

            def logged_cleanup(**kwargs):
                with open(event_log, "a", encoding="utf-8") as handle:
                    handle.write("CLEANUP\n")
                return original_cleanup(**kwargs)

            fixture_lifecycle._cleanup_operation = logged_cleanup
            original_snapshot_capture = attempt_observation.capture_and_write_snapshot

            def logged_capture(*a, **k):
                filename = a[2] if len(a) > 2 else k.get("filename", "")
                with open(event_log, "a", encoding="utf-8") as handle:
                    handle.write(f"CAPTURE:{filename}\n")
                return original_snapshot_capture(*a, **k)

            attempt_observation.capture_and_write_snapshot = logged_capture
        fault = os.environ.get("CG_OBSERVATION_RECOVERY_FAULT", "")
        if fault:
            original_capture = attempt_observation.capture_and_write_snapshot
            original_compare = attempt_observation.publish_comparison

            def capture(*a, **k):
                filename = a[2] if len(a) > 2 else k.get("filename", "")
                if isinstance(filename, str) and filename.endswith("-recovery-final.json"):
                    if fault == "before_final":
                        _crash()
                    result = original_capture(*a, **k)
                    if fault == "after_final":
                        _crash()
                    return result
                return original_capture(*a, **k)

            def compare(*a, **k):
                filename = a[2] if len(a) > 2 else k.get("filename", "")
                if fault == "before_comparison" and isinstance(filename, str):
                    _crash()
                return original_compare(*a, **k)

            attempt_observation.capture_and_write_snapshot = capture
            attempt_observation.publish_comparison = compare
        try:
            with engine.single_runner(case / "state"):
                coordinator = RecoveryCoordinator(orchestrator)
                coordinator.reconcile()
        finally:
            if health is not None:
                health.__exit__(None, None, None)
        return 0

    fixture_mode = args.fixture or args.action == "verify_fixture"
    orchestrator, coder, repo, health = _build(
        case, fixture=fixture_mode, checks=verify_checks,
    )
    _seed_planned(orchestrator)
    worktree = case / "state" / "worktrees" / "P1"
    if not worktree.exists():
        worktree.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["git", "-C", str(repo.root), "worktree", "add", "-q",
             "-b", "prflow/P1", str(worktree)],
            check=True, capture_output=True,
        )
    orchestrator.prepare = lambda pid: (worktree, "prflow/P1")  # type: ignore[method-assign]
    action = args.action
    if action in ("verify_free", "verify_fixture"):
        original_execute = coder.execute

        def creating_execute(task):
            target = Path(task.worktree) / "src" / "file.py"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("# observed verify crash change\n", encoding="utf-8")
            return original_execute(task)

        coder.execute = creating_execute  # type: ignore[method-assign]
        pr = orchestrator.config["prs"][0]
        with engine.single_runner(case / "state"):
            orchestrator.advance(pr)
        assert orchestrator.entry("P1")["stage"] == "VERIFY"
        watchdog = threading.Thread(
            target=_verify_watchdog,
            args=(case, fixture_mode),
            daemon=True,
        )
        watchdog.start()
        with engine.single_runner(case / "state"):
            orchestrator.advance(pr)
        return 1
    if action in ("active", "unknown"):
        orchestrator._begin_attempt("P1", "CODE")
        orchestrator._capture_baseline("P1", worktree)
        orchestrator._capture_attempt_observation_baseline("P1", worktree)
        if action == "active":
            child = subprocess.Popen(
                ["sleep", "30"], start_new_session=True,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            (case / "active-pid").write_text(str(child.pid), encoding="utf-8")
            orchestrator._update_attempt(
                "P1", launch_state="LAUNCHED", process=process_identity(child.pid),
            )
        else:
            orchestrator._update_attempt(
                "P1", launch_state="LAUNCHED",
                process={"pid": 999999, "boot_id": None, "start_ticks": None},
            )
        if health is not None:
            health.__exit__(None, None, None)
        return 0
    if action == "prelaunch":
        def advance_stage(*_a, **_k):
            _crash()
        orchestrator._advance_stage = advance_stage  # type: ignore[method-assign]
    elif action == "launched":
        def execute(task):
            child = subprocess.Popen(["true"], start_new_session=True)
            (case / "launched-child-pid").write_text(str(child.pid), encoding="utf-8")
            _crash()
        coder.execute = execute  # type: ignore[method-assign]
    elif action == "persistence":
        original_write = attempt_observation.write_snapshot

        def write_snapshot(*a, **k):
            filename = a[2] if len(a) > 2 else k.get("filename", "")
            result = original_write(*a, **k)
            if filename == "attempt-baseline.json":
                _crash()
            return result

        attempt_observation.write_snapshot = write_snapshot
    elif action == "final_publication":
        original_write = attempt_observation.write_snapshot

        def write_snapshot(*a, **k):
            filename = a[2] if len(a) > 2 else k.get("filename", "")
            result = original_write(*a, **k)
            if filename == "attempt-final.json":
                _crash()
            return result

        attempt_observation.write_snapshot = write_snapshot
    elif action == "before_comparison":
        def publish_comparison(*a, **k):
            filename = a[2] if len(a) > 2 else k.get("filename", "")
            if isinstance(filename, str) and filename == "attempt-comparison.json":
                _crash()
            raise AssertionError("unexpected comparison")
        attempt_observation.publish_comparison = publish_comparison
    elif action == "teardown":
        real_cleanup = fixture_lifecycle._cleanup_operation
        crashed = {"done": False}
        original_execute = coder.execute

        def execute(task):
            result = original_execute(task)
            (case / "teardown-child").write_text("ran", encoding="utf-8")
            return result

        def cleanup(**kwargs):
            operation = kwargs.get("operation")
            if (
                not crashed["done"]
                and isinstance(operation, dict)
                and operation.get("stage") == "CODE"
                and isinstance(operation.get("workload"), dict)
                and operation["workload"].get("launched") is True
            ):
                crashed["done"] = True
                _crash()
            return real_cleanup(**kwargs)

        coder.execute = execute  # type: ignore[method-assign]
        fixture_lifecycle._cleanup_operation = cleanup
    elif action not in ("prelaunch", "launched", "persistence",
                        "final_publication", "before_comparison", "teardown",
                        "verify_free", "verify_fixture"):
        parser.error(f"unknown action: {action}")
    try:
        with engine.single_runner(case / "state"):
            orchestrator.advance(orchestrator.config["prs"][0])
    finally:
        if health is not None:
            health.__exit__(None, None, None)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
