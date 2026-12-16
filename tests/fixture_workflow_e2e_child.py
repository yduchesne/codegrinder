"""Real-service workflow child for durable VERIFY crash-window qualification.

This script owns the real single-runner lock and rootless Podman fixture
lifecycle.  It exits with status 73 at one selected durable boundary so the
parent can construct a fresh orchestrator with the real provider from disk.
"""
from __future__ import annotations

import argparse
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from fixture_child_diagnostics import emit_child_diagnostic  # noqa: E402

from codegrinder import engine, fixture_lifecycle  # noqa: E402
from codegrinder.fixture_coding import FixtureRuntime  # noqa: E402
from codegrinder.fixture_compose import RestrictedComposeCompiler, TrustedBindingAllocator  # noqa: E402
from codegrinder.fixture_lifecycle import FixtureManager, FixturePhase, FixtureRegistry, FixtureStore  # noqa: E402
from codegrinder.fixture_podman import PodmanComposeFixtureProvider, SubprocessPodmanRunner  # noqa: E402
from codegrinder.fixture_verify import PENDING_KEY  # noqa: E402

from fixture_podman_support import GitRepo, spec_for  # noqa: E402
from fixture_runtime_support import unique_ports  # noqa: E402

EXIT_CODE = 73
MISSED = 74
SIGNAL_EXIT_CODE = 75
SIGNAL_FAULTS = frozenset({
    "signal_before_verify_admission",
    "signal_after_verify_launch",
})


def _crash() -> None:
    os._exit(EXIT_CODE)


def _missed() -> None:
    os._exit(MISSED)


def _worktree(repo_root: Path, state: Path, pid: str) -> Path:
    wt = state / "worktrees" / pid
    if not wt.exists():
        wt.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["git", "-C", str(repo_root), "worktree", "add", "-q",
             "-b", f"prflow/{pid}", str(wt)],
            check=True, capture_output=True,
        )
    return wt


def _run(args: argparse.Namespace, child_context: dict) -> int:
    case = Path(args.case)
    repo_root = case / "trusted"
    state = case / "state"
    roadmap = case / "roadmap.md"
    guide = case / "guide.md"
    engine.base_reconciliation.check_candidate = lambda *a, **k: None
    engine.base_reconciliation.modified_paths = lambda *a, **k: {"src/file.py"}
    engine.validate_paths = lambda *a, **k: None
    spec = spec_for("rustfs", export_prefix="RUSTFS_")
    provider = PodmanComposeFixtureProvider(runner=SubprocessPodmanRunner())
    registry = FixtureRegistry({"podman-compose": provider}, v2_only={"podman-compose"})
    manager = FixtureManager(state_dir=state, registry=registry)
    runtime = FixtureRuntime(
        manager=manager,
        attestor=RestrictedComposeCompiler(),
        allocator=TrustedBindingAllocator(lambda variables: unique_ports(len(variables))),
        source_selector=lambda root, _base: GitRepo(root).selection(),
        ambient=lambda: dict(os.environ),
        marker_factory=lambda: "fixture-workflow-e2e-marker",
    )
    context = engine.WorkflowContext(
        repo_root, roadmap, state, guide=guide,
        fixture_specs={"rustfs": spec},
    )
    orchestrator = engine.DefaultOrchestrator(context, coder=None, fixture_runtime=runtime)
    wt = _worktree(repo_root, state, "P1")
    orchestrator.transition("P1", "VERIFY", "child")
    orchestrator._begin_attempt("P1", "VERIFY")
    attempt_id = orchestrator.entry("P1")["execution"]["id"]
    child_context["operation_id"] = attempt_id
    orchestrator._capture_baseline("P1", wt)
    real_cleanup = fixture_lifecycle._cleanup_operation
    real_update = orchestrator._update_attempt

    def cleanup(**kwargs):
        operation = kwargs.get("operation")
        if args.fault == "after_pending_before_cleanup":
            record = orchestrator.entry("P1")["execution"]
            if record.get("id") != attempt_id or record.get(PENDING_KEY) is None:
                _missed()
            if not isinstance(operation, dict) or operation.get("stage") != "VERIFY":
                _missed()
            _crash()
        return real_cleanup(**kwargs)

    def update(pid, **fields):
        if (
            args.fault == "signal_before_verify_admission"
            and isinstance(fields.get("fixture_verify_admission"), dict)
        ):
            record = orchestrator.entry("P1")["execution"]
            operation = FixtureStore(state).read_operation(attempt_id)
            if (
                record.get("id") != attempt_id
                or not isinstance(operation, dict)
                or operation.get("phase") != FixturePhase.READY.value
                or operation.get("workload") != {"launched": False, "process": None}
            ):
                _missed()
            # Deliver the real cancellation signal to this workflow child
            # immediately before admission would be persisted.
            os.kill(os.getpid(), signal.SIGINT)
            time.sleep(30)
            _missed()
        result = real_update(pid, **fields)
        if (
            args.fault == "after_launch_identity"
            and fields.get("launch_state") == "LAUNCHED"
            and fields.get("process") is not None
        ):
            _crash()
        if (
            args.fault == "after_admission_before_launch"
            and isinstance(fields.get("fixture_verify_admission"), dict)
        ):
            _crash()
        return result

    fixture_lifecycle._cleanup_operation = cleanup
    orchestrator._update_attempt = update  # type: ignore[method-assign]
    try:
        with engine.single_runner(state):
            orchestrator.verify(orchestrator.config["prs"][0], wt)
    except KeyboardInterrupt:
        if args.fault in SIGNAL_FAULTS:
            return SIGNAL_EXIT_CODE
        raise
    _missed()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--case", required=True)
    parser.add_argument("--fault", required=True)
    parser.add_argument("--diagnostic-file", default="")
    args = parser.parse_args(argv)
    child_context = {
        "state": Path(args.case) / "state",
        "operation_id": None,
    }
    try:
        return _run(args, child_context)
    except Exception as exc:
        emit_child_diagnostic(
            args.diagnostic_file,
            exc,
            state_dir=child_context["state"],
            operation_id=child_context["operation_id"],
            child_exit_code=1,
        )
        return 1


if __name__ == "__main__":
    sys.exit(main())
