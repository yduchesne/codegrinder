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
import subprocess
import sys
from pathlib import Path

from codegrinder import engine, fixture_lifecycle, fixture_verify
from codegrinder.fixture_verify import PENDING_KEY

from fixture_podman_support import GitRepo
from test_fixture_coding import FakeExternalProvider, RecordingCoder, _ambient, _runtime, _spec
from test_fixture_verify import _orchestrator

EXIT_CODE = 73
MISSED = 74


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
    parser.add_argument("--stage", choices=("VERIFY", "CODE"), required=True)
    parser.add_argument("--fault", required=True)
    args = parser.parse_args(argv)
    case = Path(args.case)
    checks = json.loads(args.checks)
    repo_root = case / "trusted"
    gitrepo = GitRepo(repo_root)
    engine.base_reconciliation.check_candidate = lambda *a, **k: None
    engine.base_reconciliation.modified_paths = lambda *a, **k: {"src/file.py"}
    engine.validate_paths = lambda *a, **k: None
    provider = FakeExternalProvider()
    runtime = _runtime(case, gitrepo, provider, _ambient(args.endpoint))
    orchestrator = _orchestrator(
        case, gitrepo, _spec(), runtime, RecordingCoder(), checks=checks,
    )
    wt = _worktree(repo_root, case / "state", "P1")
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
    if args.fault == "before_pending_after_exit":
        def build(**kwargs):
            if kwargs.get("child_exit_code") is None:
                _missed()
            _crash()

        # engine imported build_pending_result by value at module import.
        engine.build_pending_result = build
        fixture_verify.build_pending_result = build
    with engine.single_runner(case / "state"):
        if args.stage == "VERIFY":
            orchestrator.verify(orchestrator.config["prs"][0], wt)
        else:
            orchestrator._coding(wt, "P1", "code", "implement")
    _missed()
    return 0


if __name__ == "__main__":
    sys.exit(main())
