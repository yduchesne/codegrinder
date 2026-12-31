"""Failed VERIFY recovery with staged changes inherited from a pinned base."""
from __future__ import annotations

import json
from contextlib import nullcontext
from dataclasses import replace
from unittest.mock import patch

import pytest

from codegrinder import base_reconciliation as base, blocker_handler, engine, publication, verification_recovery
from codegrinder.recovery import worktree_snapshot
from test_base_reconciliation import blocked_checkpoint
from test_coding_recovery import PID, Scenario
from test_workflow_simulated import VALID_PLAN


@pytest.fixture
def failed(tmp_path, monkeypatch, request):
    case = Scenario(tmp_path, monkeypatch)
    case.context = replace(case.context, attempt_limits=dict(plan=12, code=12, review=12, blocker=12))
    before, pr, wt, old, target = blocked_checkpoint(case, monkeypatch)
    worker = case.worker()
    command = engine.run
    checks = []

    def unknown(args, cwd, **kwargs):
        if args[:2] == ["bash", "-lc"] and kwargs.get("output_base"):
            checks.append(kwargs["output_base"])
            if len(checks) == 1:
                args = ["bash", "-lc", """umask 077
echo '{"version":1,"outcome":"UNKNOWN","exit_code":101,"reason_code":"CHILD_UNKNOWN_FAILURE"}' > "$CODEGRINDER_CHECK_ARTIFACT_DIR/result.json"
echo "sanitized diagnostic summary" >&2
exit 101"""]
        return command(args, cwd, **kwargs)

    monkeypatch.setattr(engine, "run", unknown)
    # Recreate an existing STOPPED checkpoint from the release which refused
    # to dispatch investigations while base reconciliation was active.
    immediate = getattr(request, "param", None) == "immediate"
    schedule = nullcontext() if immediate else patch.object(blocker_handler, "schedule", return_value=False)
    with engine.single_runner(worker.state_dir), schedule:
        assert worker.resume_base(pr_id=PID) == 2
    entry = worker.entry(PID)
    assert entry["stage"] == "STOPPED" and entry[base.KEY]["phase"] == "ACTIVE"
    if not immediate:
        assert entry["execution"]["reason_code"] == verification_recovery.CODE
        assert entry["execution"]["verify_failure"]["exit_code"] == 101
    assert entry[base.KEY]["source_attempt_id"] == before.entry(PID)["execution"]["id"]
    assert (wt / "src/retained.py").exists()

    def revised(task):
        case.planner.calls.append(task)
        return {"status": "READY", "plan_markdown": VALID_PLAN + "\nAddress the failed service check."}

    monkeypatch.setattr(case.planner, "execute", revised)
    yield case, worker, pr, wt, old, target, checks
    for instance in case.workers:
        instance.logs.close()


def newer_base(case):
    repo = case.context.repo
    (repo / "base-only.txt").write_text("updated inherited diagnostics\n")
    engine.git(repo, "commit", "-am", "Advance previously inherited diagnostics")
    engine.git(repo, "push", "origin", "main")
    return engine.git(repo, "rev-parse", "HEAD")


def assert_qualified(worker, wt, old, target, checks):
    entry = worker.entry(PID)
    assert entry["stage"] == "DONE" and entry["pr_number"] == 173
    assert len(checks) == 2 and checks[0] != checks[1]
    assert entry["latest_verify_attempt"] in str(checks[1])
    assert json.loads(checks[0].with_suffix(".json").read_bytes())["classification"] == "UNKNOWN"
    assert engine.git(wt, "show", "HEAD:src/retained.py") == "unpublished correction"
    head = entry["published_head"]
    assert engine.git(wt, "rev-list", "--parents", "-n", "1", head).split() == [head, old, target]
    assert entry["accepted_head"] == entry["review_observation"]["head"] == entry["hosted_ci"]["head"] == head


@pytest.mark.parametrize("failed", ["immediate"], indirect=True)
def test_new_failure_dispatches_blocker_without_restart(failed):
    _, worker, _, _, _, _, checks = failed
    assert len(checks) == 1
    assert blocker_handler.verify_deferred(worker.entry(PID))


@pytest.mark.parametrize("mode", ["operator", "defer", "mitigate"])
def test_investigate_or_correct_same_failed_candidate(failed, mode, monkeypatch):
    case, before, pr, wt, old, target, checks = failed
    saved = before.entry(PID)
    audit = before._attempt_path(PID, saved["execution"]["id"])
    original = audit.read_bytes()
    worker = case.worker()
    decision = worker.blocker.execute
    calls = []

    def investigate(task):
        calls.append(task)
        assert len(checks) == 1
        response = decision(task)
        if mode == "mitigate":
            return dict(status="MITIGATION_PROPOSED", summary="Verified the check defect.",
                        resolution_prompt="Repair the in-scope check using the recorded failure.")
        return response

    monkeypatch.setattr(worker.blocker, "execute", investigate)
    if mode == "defer":
        with engine.single_runner(worker.state_dir):
            assert worker.run() == 2
        assert blocker_handler.verify_deferred(worker.entry(PID))
        assert len(checks) == 1
        worker = case.worker()
    with engine.single_runner(worker.state_dir):
        result = (worker.run() if mode == "mitigate" else
                  worker.resume(pr_id=PID, prompt=b"Correct the diagnosed test defect and rerun all checks."))
        assert result == 0
    assert len(calls) == (0 if mode == "operator" else 1)
    assert audit.read_bytes() == original
    assert saved["execution"]["id"] in case.planner.calls[-1].prompt
    assert_qualified(worker, wt, old, target, checks)


@pytest.mark.parametrize("window", ["none", "before", "after"])
def test_refresh_failed_verify_before_planning(failed, window):
    case, before, pr, wt, old, first, checks = failed
    new = newer_base(case)
    saved = before.entry(PID)
    audit = before._attempt_path(PID, saved["execution"]["id"])
    original = audit.read_bytes()
    worker = case.worker()
    apply = base.apply_verify_refresh

    def crash(*args):
        if window == "after":
            apply(*args)
        raise KeyboardInterrupt

    prompt = b"Integrate the merged diagnostics and preserve every check."
    if window == "none":
        with engine.single_runner(worker.state_dir):
            assert worker.resume_base(pr_id=PID, prompt=prompt) == 0
    else:
        with engine.single_runner(worker.state_dir), patch.object(base, "apply_verify_refresh", crash), pytest.raises(KeyboardInterrupt):
            worker.resume_base(pr_id=PID, prompt=prompt)
        assert len(checks) == 1 and engine.git(wt, "rev-parse", "HEAD") == old
        worker = case.worker()
        with engine.single_runner(worker.state_dir):
            assert worker.run() == 0
    entry = worker.entry(PID)
    assert entry["fixups"] == saved["fixups"] + 1
    assert audit.read_bytes() == original
    assert engine.git(wt, "show", "HEAD:base-only.txt") == "updated inherited diagnostics"
    assert all(t in case.planner.calls[-1].prompt for t in (new, first, prompt.decode(), saved["execution"]["id"]))
    assert_qualified(worker, wt, old, new, checks)


@pytest.mark.parametrize("problem", ["unchanged", "staged", "unstaged", "metadata", "receipt", "remote"])
def test_refuse_ambiguous_refresh_without_retry(failed, problem):
    case, before, pr, wt, old, target, checks = failed
    if problem != "unchanged":
        newer_base(case)
    if problem in ("staged", "unstaged"):
        (wt / "src/retained.py").write_text("changed after failure\n")
        if problem == "staged":
            engine.git(wt, "add", "src/retained.py")
    elif problem == "metadata":
        checks[0].with_suffix(".json").write_text("{}")
    elif problem == "receipt":
        base._path(before, PID, before.entry(PID)[base.KEY]["source_attempt_id"]).write_text("{}")
    elif problem == "remote":
        engine.git(case.context.repo.parent / "origin.git", "update-ref", "refs/heads/prflow/" + PID, target, old)
    snapshot = worktree_snapshot(wt, engine.git)
    remote = publication.remote_head(wt, before._branch(PID), engine.git)
    fresh = case.worker()
    with engine.single_runner(fresh.state_dir):
        assert fresh.resume_base(pr_id=PID) == 2
    assert len(checks) == 1 and worktree_snapshot(wt, engine.git) == snapshot
    assert fresh.entry(PID)["execution"] == before.entry(PID)["execution"]
    assert fresh.entry(PID)[base.KEY] == before.entry(PID)[base.KEY]
    assert publication.remote_head(wt, fresh._branch(PID), engine.git) == remote
