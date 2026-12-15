"""Disposable workflow child for real durable crash-window recovery tests.

The child owns the real single-runner lock, runs a real fixture operation and
child process, and exits with status 73 at one selected durable boundary.  The
parent then constructs a fresh orchestrator from disk and observes journals,
artifacts and real process/check markers independently.
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path

from codegrinder import engine, fixture_lifecycle, fixture_verify
from codegrinder.adapters.pi import PiAdapter
from codegrinder.coding_settings import BackoffSettings, CodingSettings
from codegrinder.fixture_lifecycle import FixturePhase, FixtureStore
from codegrinder.fixture_verify import PENDING_KEY

from fixture_podman_support import GitRepo
from test_fixture_coding import (
    FakeExternalProvider,
    RecordingCoder,
    _ambient,
    _fake_native_coding_cli,
    _runtime,
    _spec,
    _CHILD_RECEIPT_ENV,
    _PROBE_RECEIPT_ENV,
)
from test_fixture_verify import _orchestrator

EXIT_CODE = 73
MISSED = 74
SIGNAL_EXIT_CODE = 75
CODING_SIGNAL_FAULTS = frozenset({
    "coding_signal_before_admission",
    "coding_signal_after_admission",
})


def _crash() -> None:
    os._exit(EXIT_CODE)


def _missed() -> None:
    os._exit(MISSED)


def _worktree(context_repo: Path, state: Path, pid: str) -> Path:
    wt = state / "worktrees" / pid
    if not wt.exists():
        wt.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["git", "-C", str(context_repo), "worktree", "add", "-q",
             "-b", f"prflow/{pid}", str(wt)],
            check=True, capture_output=True,
        )
    return wt


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--case", required=True)
    parser.add_argument("--endpoint", required=True)
    parser.add_argument("--checks", required=True)
    parser.add_argument("--stage", choices=("VERIFY", "CODE", "CODE_FIXUP"), required=True)
    parser.add_argument("--fault", required=True)
    parser.add_argument("--probe-receipt", default="")
    parser.add_argument("--child-receipt", default="")
    parser.add_argument("--coding-hold", type=float, default=0.0)
    args = parser.parse_args(argv)
    case = Path(args.case)
    checks = json.loads(args.checks)
    repo_root = case / "trusted"
    gitrepo = GitRepo(repo_root)
    coding_signal = args.fault in CODING_SIGNAL_FAULTS
    if not coding_signal:
        engine.base_reconciliation.check_candidate = lambda *a, **k: None
        engine.base_reconciliation.modified_paths = lambda *a, **k: {"src/file.py"}
        engine.validate_paths = lambda *a, **k: None
    else:
        subprocess.run(
            ["git", "-C", str(repo_root), "update-ref",
             "refs/remotes/origin/main", "HEAD"],
            check=True, capture_output=True,
        )
    ambient = _ambient(args.endpoint)
    coder = RecordingCoder()
    if coding_signal:
        if not args.probe_receipt or not args.child_receipt:
            _missed()
        ambient = {
            **ambient,
            _PROBE_RECEIPT_ENV: args.probe_receipt,
            _CHILD_RECEIPT_ENV: args.child_receipt,
        }
        cli = case / "native-coding-cli"
        _fake_native_coding_cli(
            cli, adapter="pi", endpoint=args.endpoint, ambient=ambient,
            coding_hold_seconds=args.coding_hold,
        )
        executable = cli
        if os.environ.get("CG_WORKFLOW_STICKY_CODING") == "1":
            wrapper = case / "sticky-coding-cli"
            wrapper.write_text(
                f"#!{sys.executable}\n"
                "import os, subprocess, sys\n"
                "if 'CODEGRINDER_FIXTURE_PROBE_MARKER' not in os.environ:\n"
                f"    subprocess.Popen([{sys.executable!r}, '-c', "
                "'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                "time.sleep(300)'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
                f"os.execv({str(cli)!r}, [{str(cli)!r}, *sys.argv[1:]])\n"
            )
            wrapper.chmod(0o755)
            executable = wrapper
        coder = PiAdapter(
            provider="test-provider", model="test-model",
            executable=str(executable), reasoning_effort="high",
        )
    provider = FakeExternalProvider()
    runtime = _runtime(case, gitrepo, provider, ambient)
    orchestrator = _orchestrator(
        case, gitrepo, _spec(), runtime, coder, checks=checks,
    )
    if coding_signal:
        orchestrator.context = replace(
            orchestrator.context,
            coding_settings=CodingSettings(backoff=BackoffSettings(enabled=False)),
        )
    wt = _worktree(repo_root, case / "state", "P1")
    if args.stage == "CODE_FIXUP":
        plan = ("## Scope\n" + "Initial approved plan detail. " * 20 +
                "\n## Steps\n1. implement\n## Tests\n- tests\n"
                "## Decision Matrix\n| D | yes |\n## Stop Conditions\nSTOP\n")
        orchestrator._persist_handoff("P1", "plan.md", (plan + "\n").encode("utf-8"))
        orchestrator.entry("P1")["active_plan"] = "plan.md"
        orchestrator.save()
        orchestrator.transition("P1", "CODE", "plan ready")
        orchestrator._begin_attempt("P1", "CODE")
        orchestrator._capture_baseline("P1", wt)
        code_attempt = orchestrator.entry("P1")["execution"]["id"]
        orchestrator._admit_agent_attempt("P1", "code")
        orchestrator._record_step_result(
            "P1", stage="CODE", outcome="POSITIVE", verdict="COMPLETED",
        )
        orchestrator.entry("P1")["latest_coding_attempt"] = code_attempt
        orchestrator._finish_attempt("P1", "SUCCEEDED")
        orchestrator.transition("P1", "VERIFY", "code done")
        orchestrator._begin_attempt("P1", "VERIFY")
        orchestrator._capture_baseline("P1", wt)
        orchestrator._record_step_result(
            "P1", stage="VERIFY", outcome="NEGATIVE", verdict="CHECKS_FAILED",
        )
        orchestrator._start_replan(
            "P1", source="deterministic_checks",
            findings=[{
                "id": "CHECK-0", "severity": "high", "file": "<check>",
                "description": "Check failed", "required_fix": "Fix the check.",
            }],
            summary="Deterministic checks failed",
        )
        orchestrator._finish_attempt("P1", "SUCCEEDED")
        plan2 = ("## Scope\n" + "Revised correction plan detail. " * 20 +
                 "\n## Steps\n1. fix\n## Tests\n- tests\n"
                 "## Decision Matrix\n| D | yes |\n## Stop Conditions\nSTOP\n")
        orchestrator._persist_handoff(
            "P1", "plan-fixup-1.md", (plan2 + "\n").encode("utf-8"),
        )
        orchestrator.entry("P1")["active_plan"] = "plan-fixup-1.md"
        orchestrator.save()
        orchestrator._begin_attempt("P1", "REPLAN")
        orchestrator._capture_baseline("P1", wt)
        orchestrator._record_step_result(
            "P1", stage="REPLAN", outcome="POSITIVE", verdict="READY",
        )
        orchestrator.transition("P1", "CODE_FIXUP", "revised plan validated")
        orchestrator._finish_attempt("P1", "SUCCEEDED")
        orchestrator._begin_attempt("P1", "CODE_FIXUP")
    else:
        orchestrator.transition("P1", args.stage, "child")
        orchestrator._begin_attempt("P1", args.stage)
    orchestrator._capture_baseline("P1", wt)
    attempt_id = orchestrator.entry("P1")["execution"]["id"]

    real_cleanup = fixture_lifecycle._cleanup_operation

    def cleanup(**kwargs):
        operation = kwargs.get("operation")
        if args.fault == "after_pending_before_cleanup":
            record = orchestrator.entry("P1")["execution"]
            if record.get("id") != attempt_id or record.get(PENDING_KEY) is None:
                _missed()
            if not isinstance(operation, dict) or operation.get("stage") != args.stage:
                _missed()
            _crash()
        if args.fault == "before_cleanup_after_child":
            operation = kwargs.get("operation")
            if not isinstance(operation, dict) or operation.get("workload", {}).get("launched") is not True:
                _missed()
            _crash()
        return real_cleanup(**kwargs)

    fixture_lifecycle._cleanup_operation = cleanup
    if args.fault == "coding_signal_before_admission":
        real_admit = orchestrator._admit_agent_attempt

        def admit(pid, step, **kwargs):
            if pid == "P1" and step == "code":
                record = orchestrator.entry(pid)["execution"]
                operation = FixtureStore(case / "state").read_operation(attempt_id)
                if (
                    record.get("id") != attempt_id
                    or not isinstance(operation, dict)
                    or operation.get("phase") != FixturePhase.READY.value
                    or operation.get("workload") != {"launched": False, "process": None}
                ):
                    _missed()
                if os.environ.get("CG_WORKFLOW_SUPPRESS_SIGNAL") != "1":
                    os.kill(os.getpid(), signal.SIGINT)
                    time.sleep(30)
                    _missed()
            return real_admit(pid, step, **kwargs)

        orchestrator._admit_agent_attempt = admit  # type: ignore[method-assign]
    if args.fault == "before_pending_after_exit":
        def build(**kwargs):
            if kwargs.get("child_exit_code") is None:
                _missed()
            _crash()

        # engine imported build_pending_result by value at module import.
        engine.build_pending_result = build
        fixture_verify.build_pending_result = build
    try:
        with engine.single_runner(case / "state"):
            if args.stage == "VERIFY":
                orchestrator.verify(orchestrator.config["prs"][0], wt)
            elif args.stage == "CODE_FIXUP":
                orchestrator._coding(wt, "P1", "fixup", "fix implementation")
            else:
                orchestrator._coding(wt, "P1", "code", "implement")
    except KeyboardInterrupt:
        if coding_signal:
            return SIGNAL_EXIT_CODE
        raise
    _missed()
    return 0


if __name__ == "__main__":
    sys.exit(main())
