"""Disposable child for observation crash/restart and second-interruption cases.

It owns the real single-runner lock, production engine/recovery/fixture
lifecycle and real child processes. Selected durable observation boundaries
exit abruptly with status 73 so the parent can restart from disk.
"""
from __future__ import annotations

import argparse
import os
import subprocess
from pathlib import Path

from codegrinder import attempt_observation, engine, fixture_lifecycle
from codegrinder.recovery import process_identity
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


def _build(case: Path, *, fixture: bool):
    repo_root = case / "trusted"
    if not (repo_root / ".git").exists():
        make_repo(case)
    gitrepo = GitRepo(repo_root)
    if fixture:
        health = HealthServer()
        health.__enter__()
        provider = FakeExternalProvider()
        runtime = _runtime(case, gitrepo, provider, _ambient(health.endpoint))
        coder = RecordingCoder()
        orchestrator = _orchestrator(
            case, gitrepo, _spec(), runtime, coder,
            checks=["true"], fixtures=True,
        )
        return orchestrator, coder, gitrepo, health
    orchestrator = _orchestrator(
        case, gitrepo, _spec(), None, RecordingCoder(),
        checks=["true"], fixtures=False,
    )
    return orchestrator, orchestrator.coder, gitrepo, None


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

    if args.action == "recover":
        from codegrinder.recovery_runner import RecoveryCoordinator

        orchestrator, _coder, repo, health = _build(case, fixture=args.fixture)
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

    orchestrator, coder, repo, health = _build(case, fixture=args.fixture)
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
                        "final_publication", "before_comparison", "teardown"):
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
