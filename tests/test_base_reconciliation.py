"""Base reconciliation through real Git and the normal agent/check pipeline."""
from __future__ import annotations

import json
import sys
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


def prepare(case, monkeypatch, *, conflict=True, stop=True):
    worker = case.worker()
    case.reviewer.first_review_requires_changes = False
    events = good_events(case.coder.model, case.coder.provider)
    case.script_agent(events, "published\n")
    pr = worker.config["prs"][0]
    with engine.single_runner(worker.state_dir):
        for stage in ("PLAN", "CODE", "VERIFY", "PUBLISH", "REVIEW", "WAIT_CI"):
            assert worker.entry(PID)["stage"] == stage
            assert worker.advance(pr)
    assert worker.entry(PID)["stage"] == "WAIT_MERGE"
    wt = worker.wt(PID)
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
        assert conflict
        with engine.single_runner(worker.state_dir):
            assert worker.process() == 2
        assert worker.entry(PID)["stopped_reason"] == base_reconciliation.STOP
        assert recovery_guidance.entry_hint(PID, worker.entry(PID)).command() == (
            f"grind resume --pr {PID} --reconcile-base"
        )

    def revise(task):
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
