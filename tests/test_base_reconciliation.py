"""Base reconciliation through real Git and the normal agent/check pipeline."""
from __future__ import annotations

import io
import json
import subprocess
import sys
from contextlib import redirect_stderr
from unittest.mock import Mock, patch

import pytest

from codegrinder import base_reconciliation, cli, engine, publication, recovery_guidance
from codegrinder.recovery import worktree_snapshot
from test_coding_recovery import PID, URL, Scenario
from test_coding_stream import good_events
from test_workflow_simulated import VALID_PLAN, completed


@pytest.fixture
def case(tmp_path, monkeypatch):
    scenario = Scenario(tmp_path, monkeypatch)
    yield scenario
    for worker in scenario.workers:
        worker.logs.close()


def blocked_plan(task):
    with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE) as child:
        task.on_process_started(child.pid)
    return {"status": "BLOCKED", "blocker": "Missing service diagnostics.", "plan_markdown": ""}


def prepare(case, monkeypatch, *, conflict=True, stop=True, blocked=False, dirty=False):
    worker = case.worker()
    case.reviewer.first_review_requires_changes = False
    events = good_events(case.coder.model, case.coder.provider)
    case.script_agent(events, "published\n")
    pr = worker.config["prs"][0]
    with engine.single_runner(worker.state_dir):
        stages = ("PLAN", "CODE", "VERIFY", "PUBLISH")
        for stage in stages if blocked else (*stages, "REVIEW", "WAIT_CI"):
            assert worker.entry(PID)["stage"] == stage
            assert worker.advance(pr)
        wt = worker.wt(PID)
        if blocked:
            if dirty:
                (wt / "src/retained.py").write_text("unpublished correction\n")
                (wt / "src/file.py").write_text("published\nnew edit\n")
            worker._start_replan(PID, source="deterministic_checks", findings=[{
                "id": "CHECK-6", "severity": "high", "file": "src/file.py",
                "description": "Unknown service failure", "required_fix": "Recover the missing evidence.",
            }])

            monkeypatch.setattr(case.planner, "execute", blocked_plan)
            assert worker.process() == 2
            assert worker.entry(PID)["stopped_reason"] == "PLANNING_BLOCKED: Missing service diagnostics."
        else:
            assert worker.entry(PID)["stage"] == "WAIT_MERGE"
    old = worker.entry(PID)["published_head"]
    repo = case.context.repo
    (repo / "base-only.txt").write_text("inherited base change\n")
    if conflict:
        (repo / "src").mkdir()
        (repo / "src/file.py").write_text("base contract\n")
    engine.git(repo, "add", "--all")
    engine.git(repo, "commit", "-m", "Concurrent base improvement")
    engine.git(repo, "push", "origin", "main")
    target = engine.git(repo, "rev-parse", "HEAD")

    def command(args, cwd, **kwargs):
        if args[:3] == ["gh", "pr", "view"]:
            head = publication.remote_head(cwd, f"prflow/{PID}", engine.git)
            is_new = head != old
            return completed(args, json.dumps({
                "number": 173, "url": URL, "state": "MERGED" if is_new else "OPEN",
                "headRefName": f"prflow/{PID}", "headRefOid": head,
                "baseRefName": "main", "isCrossRepository": False,
                "autoMergeRequest": None, "mergeable": "CONFLICTING" if conflict and not is_new else "MERGEABLE",
                "mergeStateStatus": "DIRTY" if conflict and not is_new else "CLEAN", "isDraft": False,
                "mergedAt": "then" if is_new else None, "mergeCommit": {"oid": "f" * 40},
            }))
        return case.command(args, cwd, **kwargs)

    monkeypatch.setattr(engine, "run", command)
    if stop:
        assert conflict and not blocked
        with engine.single_runner(worker.state_dir):
            assert worker.process() == 2
        assert worker.entry(PID)["stopped_reason"] == base_reconciliation.STOP
        assert recovery_guidance.entry_hint(PID, worker.entry(PID)).command() == (
            f"grind resume --pr {PID} --reconcile-base"
        )

    def revise(task):
        if blocked:
            assert (wt / "base-only.txt").read_text() == "inherited base change\n"
            if dirty:
                assert (wt / "src/retained.py").read_text() == "unpublished correction\n"
                assert "new edit" in (wt / "src/file.py").read_text()
        case.planner.calls.append(task)
        return {"status": "READY", "plan_markdown": VALID_PLAN + "\nPreserve both sides of the pinned base merge."}

    monkeypatch.setattr(case.planner, "execute", revise)
    # A real coding subprocess resolves the file; no Git operations by agents.
    case.script.write_text(
        f"#!{sys.executable}\n"
        "import sys\nfrom pathlib import Path\nsys.stdin.read()\n"
        "Path('src/file.py').write_text('published\\nbase contract\\n')\n"
        f"sys.stdout.buffer.write({events!r})\n"
    )
    case.script.chmod(0o700)
    return worker, pr, wt, old, target


@pytest.mark.parametrize("conflict", [True, False])
def test_reconciliation_qualifies_two_parent_commit_and_preserves_pr(case, monkeypatch, conflict):
    before, _, wt, old, target = prepare(case, monkeypatch, conflict=conflict, stop=conflict)
    saved = before.entry(PID)
    audit = before._attempt_path(PID, saved["execution"]["id"])
    old_bytes = audit.read_bytes()
    old_counts = dict(saved["step_attempt_counts"])
    old_cycles = saved["fixups"]
    fresh = case.worker()
    with engine.single_runner(fresh.state_dir):
        assert fresh.resume_base(pr_id=PID, prompt=b"Keep the concurrent timeout policy and the existing feature.") == 0
    entry = fresh.entry(PID)
    head = engine.git(wt, "rev-parse", "HEAD")
    assert entry["stage"] == "DONE"
    assert entry["pr_number"] == 173 and entry["pr_url"] == URL
    assert head != old and entry["published_head"] == head
    assert engine.git(wt, "rev-list", "--parents", "-n", "1", head).split() == [head, old, target]
    assert publication.remote_head(wt, f"prflow/{PID}", engine.git) == head
    assert (wt / "base-only.txt").read_text() == "inherited base change\n"
    assert (wt / "src/file.py").read_text() == "published\nbase contract\n"
    assert not engine.git(wt, "status", "--porcelain")
    assert entry["fixups"] == old_cycles + 1
    assert all(entry["step_attempt_counts"][step] == old_counts[step] + 1 for step in ("plan", "code", "review"))
    assert entry["accepted_head"] == entry["review_observation"]["head"] == entry["hosted_ci"]["head"] == head
    assert audit.read_bytes() == old_bytes
    assert base_reconciliation.KEY not in entry
    receipt = entry["base_reconciliation_history"][-1]
    assert receipt["published_head"] == head
    assert "Keep the concurrent timeout policy" in case.planner.calls[-1].prompt
    assert target in case.planner.calls[-1].prompt
    assert old in case.planner.calls[-1].prompt


@pytest.mark.parametrize("window", ["before_apply", "after_apply", "before_ref", "after_ref"])
def test_interrupted_reconciliation_resumes_once(case, monkeypatch, window):
    before, pr, wt, old, target = prepare(case, monkeypatch)
    old_cycle = before.entry(PID)["fixups"]
    worker = case.worker()
    if window == "before_apply":
        with engine.single_runner(worker.state_dir), patch.object(
            base_reconciliation, "prepare_pending", side_effect=KeyboardInterrupt
        ), pytest.raises(KeyboardInterrupt):
            base_reconciliation.admit(worker, pr, b"Retain the base contract.")
    elif window == "after_apply":
        with engine.single_runner(worker.state_dir), patch.object(
            worker, "_start_replan", side_effect=KeyboardInterrupt
        ), pytest.raises(KeyboardInterrupt):
            base_reconciliation.admit(worker, pr, b"Retain the base contract.")
    else:
        with engine.single_runner(worker.state_dir):
            base_reconciliation.admit(worker, pr, b"Retain the base contract.")
            for stage in ("REPLAN", "CODE_FIXUP", "VERIFY"):
                assert worker.entry(PID)["stage"] == stage
                assert worker.advance(pr)
            if window == "before_ref":
                with patch.object(base_reconciliation, "complete_publication", side_effect=KeyboardInterrupt):
                    with pytest.raises(KeyboardInterrupt):
                        worker.advance(pr)
            else:
                original = engine.git

                def stop_after_ref(cwd, *args, **kwargs):
                    result = original(cwd, *args, **kwargs)
                    if args[:2] == ("update-ref", f"refs/heads/prflow/{PID}"):
                        raise KeyboardInterrupt
                    return result

                with patch.object(engine, "git", side_effect=stop_after_ref), pytest.raises(KeyboardInterrupt):
                    worker.advance(pr)
    fresh = case.worker()
    with engine.single_runner(fresh.state_dir):
        assert fresh.run() == 0
    head = fresh.entry(PID)["published_head"]
    assert fresh.entry(PID)["fixups"] == old_cycle + 1
    assert engine.git(wt, "rev-list", "--parents", "-n", "1", head).split() == [head, old, target]
    assert len(fresh.entry(PID)["base_reconciliation_history"]) == 1
    assert "Retain the base contract." in case.planner.calls[-1].prompt


@pytest.mark.parametrize("problem", ["dirty", "remote", "scope", "receipt"])
def test_refusal_does_not_reset_or_publish(case, monkeypatch, problem):
    before, pr, wt, old, _ = prepare(case, monkeypatch)
    worker = case.worker()
    if problem == "dirty":
        (wt / "src/file.py").write_text("preserve unfinished work\n")
    elif problem == "remote":
        # Simulate an independently changed origin branch, without touching
        # the worktree or making the new identity authoritative.
        remote = case.context.repo.parent / "origin.git"
        target = engine.git(case.context.repo, "rev-parse", "HEAD")
        engine.git(remote, "update-ref", f"refs/heads/prflow/{PID}", target, old)
    elif problem == "scope":
        # Base-only additions are permitted; editing them after preparation is not.
        with engine.single_runner(worker.state_dir):
            base_reconciliation.admit(worker, pr, None)
        (wt / "base-only.txt").write_text("unauthorized local change\n")
    else:
        with engine.single_runner(worker.state_dir), patch.object(
            base_reconciliation, "prepare_pending", side_effect=KeyboardInterrupt
        ), pytest.raises(KeyboardInterrupt):
            base_reconciliation.admit(worker, pr, None)
        ref = worker.entry(PID)[base_reconciliation.KEY]
        path = worker.artifact(PID) / "base-reconciliations" / (ref["source_attempt_id"] + ".json")
        path.write_text("{}\n")
    snapshot = worktree_snapshot(wt, engine.git)
    remote_before = publication.remote_head(wt, f"prflow/{PID}", engine.git)
    fresh = case.worker()
    with engine.single_runner(fresh.state_dir):
        if problem in ("dirty", "remote"):
            assert fresh.resume_base(pr_id=PID) == 2
        else:
            assert fresh.run() == 2
    assert worktree_snapshot(wt, engine.git) == snapshot
    assert publication.remote_head(wt, f"prflow/{PID}", engine.git) == remote_before
    assert fresh.entry(PID)["step_attempt_counts"] == before.entry(PID)["step_attempt_counts"]


def test_cli_uses_existing_prompt_options_and_exact_selection(case, monkeypatch, tmp_path):
    monkeypatch.chdir(case.context.repo)
    monkeypatch.setattr(cli, "_repo_root", lambda: case.context.repo)
    monkeypatch.setattr(cli, "state_directory", lambda *_: case.context.state_dir)
    controller = Mock()
    controller.resume_base.return_value = 0
    monkeypatch.setattr(cli, "DefaultOrchestrator", lambda **_: controller)
    args = ["resume", "--pr", PID, "--reconcile-base", "--roadmap", str(case.context.roadmap)]
    assert cli.main(args + ["--prompt", "Keep both contracts."]) == 0
    controller.resume_base.assert_called_once_with(pr_id=PID, prompt=b"Keep both contracts.")
    prompt = tmp_path / "reconciliation.md"
    prompt.write_text("Preserve the base changes.\n")
    assert cli.main(args + ["--prompt-file", str(prompt)]) == 0
    controller.resume_base.assert_called_with(pr_id=PID, prompt=prompt.read_bytes())
    assert cli.main(["resume", "--reconcile-base", "--roadmap", str(case.context.roadmap)]) == 2
    assert cli.main(args + ["--ci"]) == 2
    assert cli.main(args + ["--decomposition-file", str(prompt)]) == 2


def test_reconciliation_rejects_invalid_source_checkpoint(case, monkeypatch):
    worker, _, wt, old, _ = prepare(case, monkeypatch)
    entry = worker.entry(PID)
    audit = worker._attempt_path(PID, entry["execution"]["id"])
    audit_before = audit.read_bytes()
    snapshot = worktree_snapshot(wt, engine.git)

    def changed_entry(**changes):
        return {**entry, **changes}

    def changed_record(**changes):
        return changed_entry(execution={**entry["execution"], **changes})

    for invalid, reason in (
        (changed_record(recovery={"decision": "MANUAL_REQUIRED"}), "CHECKPOINT_INVALID"),
        (changed_record(merge_intent={}), "CHECKPOINT_INVALID"),
        (changed_entry(merge_requested=True), "CHECKPOINT_INVALID"),
        (changed_record(process=None, launch_state="LAUNCHED"), "WORKER_UNPROVEN"),
        (changed_record(unexpected_field=True), "AUDIT_MISMATCH"),
        (changed_entry(last_step_result=None), "SOURCE_RESULT_INVALID"),
        (changed_entry(published_head="invalid"), "HEAD_CHANGED"),
        (changed_entry(fixups=-1), "PLAN_INVALID"),
    ):
        with pytest.raises(engine.StopWorkflow, match=f"BASE_RECONCILIATION_{reason}"):
            base_reconciliation._source(worker, PID, invalid)

    assert audit.read_bytes() == audit_before
    assert worktree_snapshot(wt, engine.git) == snapshot
    assert publication.remote_head(wt, worker._branch(PID), engine.git) == old
    assert base_reconciliation.KEY not in entry


def test_reconciliation_refuses_pending_or_unavailable_live_merge(case, monkeypatch):
    worker, pr, wt, old, _ = prepare(case, monkeypatch)
    run = engine.run
    info = {
        "number": 173, "url": URL, "state": "OPEN",
        "headRefName": worker._branch(PID), "headRefOid": old,
        "baseRefName": "main", "isCrossRepository": False,
    }
    snapshot = worktree_snapshot(wt, engine.git)
    counts = dict(worker.entry(PID)["step_attempt_counts"])

    for response, returncode, reason in (
        ({**info, "autoMergeRequest": {"enabledAt": "then"}}, 0, "MERGE_PENDING"),
        (info, 0, "PR_INVALID"),
        ([], 0, "PR_INVALID"),
        ({}, 1, "PR_UNAVAILABLE"),
        ({**info, "headRefOid": "0" * 40, "autoMergeRequest": None}, 0, "MERGE_PENDING"),
    ):
        def command(args, cwd, **kwargs):
            if args[:3] == ["gh", "pr", "view"] and "autoMergeRequest" in args[-1]:
                return completed(args, json.dumps(response), returncode)
            return run(args, cwd, **kwargs)

        with engine.single_runner(worker.state_dir), patch.object(engine, "run", side_effect=command):
            with pytest.raises(ValueError, match=f"BASE_RECONCILIATION_{reason}"):
                base_reconciliation.admit(worker, pr, None)

        assert base_reconciliation.KEY not in worker.entry(PID)
        assert worker.entry(PID)["step_attempt_counts"] == counts
        assert worktree_snapshot(wt, engine.git) == snapshot
        assert publication.remote_head(wt, worker._branch(PID), engine.git) == old


def test_reconciliation_refuses_an_existing_git_operation(case, monkeypatch):
    worker, pr, wt, old, target = prepare(case, monkeypatch)
    snapshot = worktree_snapshot(wt, engine.git)
    operation = wt / engine.git(wt, "rev-parse", "--git-path", "MERGE_HEAD")
    operation.write_text(target + "\n")
    try:
        with engine.single_runner(worker.state_dir):
            with pytest.raises(engine.StopWorkflow, match="BASE_RECONCILIATION_GIT_OPERATION_ACTIVE"):
                base_reconciliation.admit(worker, pr, None)
        assert operation.read_text() == target + "\n"
        assert base_reconciliation.KEY not in worker.entry(PID)
        assert publication.remote_head(wt, worker._branch(PID), engine.git) == old
    finally:
        operation.unlink()
    assert worktree_snapshot(wt, engine.git) == snapshot


def test_preparation_recovery_preserves_intervening_edits(case, monkeypatch):
    worker, pr, wt, old, _ = prepare(case, monkeypatch)
    counts = dict(worker.entry(PID)["step_attempt_counts"])
    with engine.single_runner(worker.state_dir), patch.object(
        base_reconciliation, "prepare_pending", side_effect=KeyboardInterrupt
    ), pytest.raises(KeyboardInterrupt):
        base_reconciliation.admit(worker, pr, None)

    (wt / "src/file.py").write_text("operator edit after admission\n")
    snapshot = worktree_snapshot(wt, engine.git)
    fresh = case.worker()
    with engine.single_runner(fresh.state_dir):
        with pytest.raises(engine.StopWorkflow, match="BASE_RECONCILIATION_PREPARATION_UNCERTAIN"):
            base_reconciliation.prepare_pending(fresh, PID)

    assert fresh.entry(PID)[base_reconciliation.KEY]["phase"] == "PREPARED"
    assert fresh.entry(PID)["step_attempt_counts"] == counts
    assert worktree_snapshot(wt, engine.git) == snapshot
    assert publication.remote_head(wt, fresh._branch(PID), engine.git) == old


def test_active_candidate_requires_resolved_diff_and_pinned_feedback(case, monkeypatch):
    worker, pr, wt, old, target = prepare(case, monkeypatch)
    with engine.single_runner(worker.state_dir):
        base_reconciliation.admit(worker, pr, None)
        path = wt / "src/file.py"
        assert "<<<<<<<" in path.read_text()
        assert not base_reconciliation.diff_valid(wt, target)
        with pytest.raises(engine.StopWorkflow, match="BASE_RECONCILIATION_UNRESOLVED_OR_INVALID_DIFF"):
            base_reconciliation.check_candidate(worker, PID, wt, resolved=True)

        path.write_text("published\nbase contract\n")
        assert base_reconciliation.diff_valid(wt, target)
        assert base_reconciliation.check_candidate(worker, PID, wt, resolved=True)["target"] == target
        snapshot = worktree_snapshot(wt, engine.git)
        with patch.object(worker, "_load_feedback", return_value={}):
            with pytest.raises(engine.StopWorkflow, match="BASE_RECONCILIATION_FEEDBACK_CHANGED"):
                base_reconciliation.check_candidate(worker, PID, wt, resolved=True)

    assert worktree_snapshot(wt, engine.git) == snapshot
    assert engine.git(wt, "rev-parse", "HEAD") == old
    assert publication.remote_head(wt, worker._branch(PID), engine.git) == old

def blocked_checkpoint(case, monkeypatch, *, deferred=True, dirty=True):
    if deferred:
        from test_roadmap_suspension import Deferred

        blocker = Deferred()
        blocker.preflight = case.planner.preflight

        def worker():
            instance = engine.DefaultOrchestrator(case.context, planner=case.planner, coder=case.coder,
                                                  reviewer=case.reviewer, blocker=blocker)
            case.workers.append(instance)
            return instance

        monkeypatch.setattr(case, "worker", worker)
    before, pr, wt, old, target = prepare(case, monkeypatch, conflict=False, stop=False, blocked=True, dirty=dirty)
    assert before.entry(PID)["execution"]["stage"] == ("BLOCKER" if deferred else "REPLAN")
    return before, pr, wt, old, target


@pytest.mark.parametrize("deferred,dirty", [(True, True), (False, False)])
def test_reconcile_stopped_replan(case, monkeypatch, deferred, dirty):
    before, _, wt, old, target = blocked_checkpoint(case, monkeypatch, deferred=deferred, dirty=dirty)
    saved = before.entry(PID)
    audit = before._attempt_path(PID, saved["execution"]["id"])
    original = audit.read_bytes()
    worker = case.worker()
    with engine.single_runner(worker.state_dir):
        assert worker.resume_base(pr_id=PID, prompt=b"Use the new diagnostics." if deferred else None) == 0
    entry = worker.entry(PID)
    assert entry["stage"] == "DONE" and entry["pr_number"] == 173
    assert entry["fixups"] == saved["fixups"] + 1
    assert "active_blocker" not in entry and "stopped_reason" not in entry
    assert audit.read_bytes() == original
    assert entry.get("blocker_results") == saved.get("blocker_results")
    assert all(entry["step_attempt_counts"][k] == saved["step_attempt_counts"][k] + 1
               for k in ("plan", "code", "review"))
    head = entry["published_head"]
    assert engine.git(wt, "rev-list", "--parents", "-n", "1", head).split() == [head, old, target]
    assert entry["accepted_head"] == entry["review_observation"]["head"] == entry["hosted_ci"]["head"] == head
    assert entry["latest_verify_attempt"] != saved["latest_verify_attempt"]
    assert "Missing service diagnostics." in case.planner.calls[-1].prompt
    assert target in case.planner.calls[-1].prompt
    if deferred:
        assert "Use the new diagnostics." in case.planner.calls[-1].prompt
        assert "Investigate failed service." in case.planner.calls[-1].prompt
    if dirty:
        assert engine.git(wt, "show", "HEAD:src/retained.py") == "unpublished correction"


@pytest.mark.parametrize("window", ["receipt", "prepared", "staged", "merged", "active"])
def test_blocked_reconciliation_restarts_exactly_once(case, monkeypatch, window):
    before, pr, wt, old, target = blocked_checkpoint(case, monkeypatch)
    saved = before.entry(PID)
    worker = case.worker()
    original = engine.git

    def interrupt(cwd, *args, **kwargs):
        result = original(cwd, *args, **kwargs)
        if args == ("add", "--all") and "env" not in kwargs:
            raise KeyboardInterrupt
        return result

    with engine.single_runner(worker.state_dir):
        if window == "active":
            base_reconciliation.admit(worker, pr, None)
        else:
            fault = {
                "receipt": patch.object(worker, "save", side_effect=KeyboardInterrupt),
                "prepared": patch.object(base_reconciliation, "prepare_pending", side_effect=KeyboardInterrupt),
                "staged": patch.object(engine, "git", side_effect=interrupt),
                "merged": patch.object(worker, "_start_replan", side_effect=KeyboardInterrupt),
            }[window]
            with fault, pytest.raises(KeyboardInterrupt):
                base_reconciliation.admit(worker, pr, None)
    assert engine.git(wt, "rev-parse", "HEAD") == old
    fresh = case.worker()
    with engine.single_runner(fresh.state_dir):
        assert (fresh.resume_base(pr_id=PID) if window == "receipt" else fresh.run()) == 0
    entry = fresh.entry(PID)
    assert entry["stage"] == "DONE" and entry["fixups"] == saved["fixups"] + 1
    assert len(entry["base_reconciliation_history"]) == 1
    assert entry["step_attempt_counts"]["blocker"] == saved["step_attempt_counts"]["blocker"]
    head = entry["published_head"]
    assert engine.git(wt, "rev-list", "--parents", "-n", "1", head).split() == [head, old, target]
    assert engine.git(wt, "show", "HEAD:src/retained.py") == "unpublished correction"


@pytest.mark.parametrize("problem", ["edited", "decision", "budget", "stale", "edited_after_merge", "decision_after_merge"])
def test_blocked_reconciliation_refuses_unproven_checkpoint(case, monkeypatch, problem):
    before, pr, wt, old, _ = blocked_checkpoint(case, monkeypatch)
    entry = before.entry(PID)
    assert "--reconcile-base" in recovery_guidance.entry_hint(PID, entry).message
    decision = before.artifact(PID) / "blockers" / entry["execution"]["id"] / "decision.json"
    if problem.endswith("_after_merge"):
        with engine.single_runner(before.state_dir), patch.object(
            before, "_start_replan", side_effect=KeyboardInterrupt
        ), pytest.raises(KeyboardInterrupt):
            base_reconciliation.admit(before, pr, None)
    if problem.startswith("edited"):
        (wt / "src/retained.py").write_text("extra edits after stop\\n")
    elif problem.startswith("decision"):
        decision.write_text("{}")
    elif problem == "stale":
        remote = case.context.repo.parent / "origin.git"
        engine.git(remote, "update-ref", f"refs/heads/prflow/{PID}", "refs/heads/main", old)
    snapshot = worktree_snapshot(wt, engine.git)
    remote_before = publication.remote_head(wt, before._branch(PID), engine.git)
    worker = case.worker()
    if problem == "budget":
        worker.attempt_limits["code"] = entry["step_attempt_counts"]["code"]
    with engine.single_runner(worker.state_dir), redirect_stderr(io.StringIO()) as output:
        assert (worker.run() if problem.endswith("_after_merge") else worker.resume_base(pr_id=PID)) == 2
    assert "Recommended command: grind resume" not in output.getvalue()
    assert worker.entry(PID)["step_attempt_counts"] == entry["step_attempt_counts"]
    assert worker.entry(PID)["stage"] == "STOPPED"
    assert worktree_snapshot(wt, engine.git) == snapshot
    assert publication.remote_head(wt, before._branch(PID), engine.git) == remote_before


def test_blocked_reconciliation_rejects_unpublished_or_unrelated_stop(case, monkeypatch):
    before, _, wt, old, _ = blocked_checkpoint(case, monkeypatch, deferred=False)
    entry = before.entry(PID)
    snapshot = worktree_snapshot(wt, engine.git)
    for invalid in (
        {**entry, "published_head": None},
        {**entry, "stage": "BLOCKED"},
        {**entry, "execution": {**entry["execution"], "stage": "PLAN"}},
        {**entry, "stopped_reason": "VERIFY_CHECK_UNCLASSIFIED"},
        {**entry, "execution": {**entry["execution"], "status": "RUNNING"}},
    ):
        assert not base_reconciliation.eligible_stage(invalid)
    with engine.single_runner(before.state_dir):
        assert before.run() == 2
    assert base_reconciliation.KEY not in before.entry(PID)
    assert worktree_snapshot(wt, engine.git) == snapshot
    assert publication.remote_head(wt, before._branch(PID), engine.git) == old


def test_new_block_after_reconciliation_requires_new_planning_instructions(case, monkeypatch):
    before, _, wt, old, _ = blocked_checkpoint(case, monkeypatch)
    monkeypatch.setattr(case.planner, "execute", blocked_plan)
    worker = case.worker()
    with engine.single_runner(worker.state_dir):
        assert worker.resume_base(pr_id=PID) == 2
    entry = worker.entry(PID)
    assert entry["stage"] == "STOPPED" and entry["stopped_reason"].startswith("PLANNING_BLOCKED:")
    assert entry["step_attempt_counts"]["code"] == before.entry(PID)["step_attempt_counts"]["code"]
    assert entry[base_reconciliation.KEY]["phase"] == "ACTIVE"
    assert (wt / "base-only.txt").read_text() == "inherited base change\n"
    assert publication.remote_head(wt, worker._branch(PID), engine.git) == old
    again = case.worker()
    with engine.single_runner(again.state_dir), redirect_stderr(io.StringIO()) as output:
        assert again.resume_base(pr_id=PID) == 2
    message = output.getvalue()
    assert "The base is already prepared." in message
    assert f"Recommended command: grind resume --pr {PID} --prompt-file correction.md" in message
    assert "--reconcile-base" not in message
    assert again.entry(PID)["attempt_counter"] == entry["attempt_counter"]
