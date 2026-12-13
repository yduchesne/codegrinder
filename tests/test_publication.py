"""Publication recovery against actual Git trees and simulated GitHub metadata."""
from __future__ import annotations

import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from codegrinder import engine, publication
from codegrinder.recovery import worktree_snapshot

SAMPLE = Path(__file__).resolve().parents[1] / "examples" / "roadmap.v2.md"
BRANCH = "prflow/PR-001"
URL = "https://github.com/example/repository/pull/155"
REAL_GIT = engine.git


class TestPublication(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.repo = root / "repo"
        self.repo.mkdir()
        REAL_GIT(self.repo, "init", "-b", "main")
        REAL_GIT(self.repo, "config", "user.name", "Codegrinder Test")
        REAL_GIT(self.repo, "config", "user.email", "test@example.invalid")
        REAL_GIT(self.repo, "config", "commit.gpgsign", "false")
        REAL_GIT(self.repo, "config", "core.autocrlf", "false")
        REAL_GIT(self.repo, "remote", "add", "origin", "https://github.com/example/repository.git")
        (self.repo / "src").mkdir()
        (self.repo / "src/file.py").write_text("original\n")
        REAL_GIT(self.repo, "add", "--all")
        REAL_GIT(self.repo, "commit", "-m", "base")
        base = REAL_GIT(self.repo, "rev-parse", "HEAD")
        REAL_GIT(self.repo, "update-ref", "refs/remotes/origin/main", base)
        self.roadmap = root / "roadmap.md"
        self.roadmap.write_text(SAMPLE.read_text())
        self.guide = root / "guide.md"
        self.guide.write_text("Test authoring guide")
        self.state = root / "state"
        self.worker = self.resume()
        self.pid = "PR-001"
        self.pr = self.worker.config["prs"][0]
        self.wt = self.worker.wt(self.pid)
        self.wt.parent.mkdir(parents=True, exist_ok=True)
        REAL_GIT(self.repo, "worktree", "add", "-b", BRANCH, str(self.wt), base)
        # Simulate a previously published, reviewed candidate.
        (self.wt / "src/file.py").write_text("first candidate\n")
        REAL_GIT(self.wt, "add", "--all")
        REAL_GIT(self.wt, "commit", "-m", "previous publication")
        self.previous = REAL_GIT(self.wt, "rev-parse", "HEAD")
        ent = self.worker.entry(self.pid)
        ent.update(stage="VERIFY", pr_number=155, pr_url=URL, published_head=self.previous, fixups=2)
        ent["step_attempt_counts"] = {"plan": 3, "code": 3, "review": 1}
        self.worker.save()
        # A tracked unstaged correction and an untracked in-scope file.
        (self.wt / "src/file.py").write_text("corrected candidate\n")
        (self.wt / "docs").mkdir()
        (self.wt / "docs/testing.md").write_text("independent test\n")
        self.remote = self.previous
        self.observed = self.previous
        self.pushes = []
        self.reads = 0
        self.stale_reads = 0

    def resume(self):
        worker = engine.Controller(self.repo, self.roadmap, self.state, self.guide)
        self.addCleanup(worker.logs.close)
        return worker

    def verify_record(self):
        """Write the same journal and check metadata as a successful VERIFY."""
        rec = self.worker._begin_attempt(self.pid, "VERIFY")
        self.worker._capture_baseline(self.pid, self.wt)
        for n, command in enumerate(self.pr["checks"]):
            path = self.worker._check_output_base(self.pid, n, rec["id"]).with_suffix(".json")
            engine.atomic_json(path, {"index": n, "command": command, "exit_code": 0,
                                      "classification": "PASS", "reason": "CHECK_PASSED"})
        self.worker.entry(self.pid)["latest_verify_attempt"] = rec["id"]
        self.worker._record_step_result(self.pid, outcome="POSITIVE", verdict="CHECKS_PASSED")
        self.worker.transition(self.pid, "PUBLISH", "all configured checks passed")
        self.worker._finish_attempt(self.pid, "SUCCEEDED")
        return rec

    def legacy_checkpoint(self, *, failed=True, journal_intent=False):
        self.verify_record()
        rec = self.worker._begin_attempt(self.pid, "PUBLISH")
        self.worker._capture_baseline(self.pid, self.wt)
        REAL_GIT(self.wt, "add", "--all")
        REAL_GIT(self.wt, "commit", "-m", "PR-001: correction")
        head = REAL_GIT(self.wt, "rev-parse", "HEAD")
        self.remote = self.observed = head
        if journal_intent:
            self.worker._update_attempt(self.pid, publication={
                "head": head, "tree": REAL_GIT(self.wt, "rev-parse", "HEAD^{tree}"),
                "branch": BRANCH, "base": "main", "repository": "github.com/example/repository",
                "verify_attempt": self.worker.entry(self.pid)["latest_verify_attempt"],
                "previous_head": self.previous, "pr_number": 155, "pr_url": URL,
            })
        if failed:
            reason = "PUBLISHED_SHA_OR_BASE_MISMATCH"
            self.worker._record_step_result(self.pid, execution_status="FAILED",
                                            failure_category="PROTOCOL", error_code=reason)
            self.worker._finish_attempt(self.pid, "FAILED", reason)
            with contextlib.redirect_stderr(io.StringIO()):
                self.worker.stop(self.pid, "StopWorkflow: " + reason)
        return rec, head

    def git_boundary(self, cwd, *args, **kwargs):
        if args[:3] == ("ls-remote", "--heads", "origin"):
            return f"{self.remote}\trefs/heads/{BRANCH}" if self.remote else ""
        if args[:2] == ("push", "--set-upstream"):
            self.remote = REAL_GIT(cwd, "rev-parse", "HEAD")
            # The exact commit, tree and verification ID must be on disk
            # before a push is admitted.
            rec = self.worker.entry(self.pid)["execution"]
            audit = json.loads(self.worker._attempt_path(self.pid, rec["id"]).read_text())
            self.assertEqual(self.remote, audit["publication"]["head"])
            self.assertEqual(REAL_GIT(cwd, "rev-parse", "HEAD^{tree}"), audit["publication"]["tree"])
            self.assertEqual(self.previous, audit["publication"]["previous_head"])
            self.assertEqual(self.worker.entry(self.pid)["latest_verify_attempt"],
                             audit["publication"]["verify_attempt"])
            self.pushes.append(self.remote)
            self.stale_reads = 1
            return ""
        return REAL_GIT(cwd, *args, **kwargs)

    def row(self, **overrides):
        row = {"number": 155, "url": URL, "state": "OPEN", "headRefName": BRANCH,
               "headRefOid": self.observed, "baseRefName": "main", "isCrossRepository": False}
        row.update(overrides)
        return row

    def gh_boundary(self, command, _cwd, **kwargs):
        self.assertEqual(["gh", "pr", "list"], command[:3])
        self.assertIn("github.com/example/repository", command)
        self.reads += 1
        if self.stale_reads:
            self.stale_reads -= 1
        else:
            self.observed = self.remote
        return subprocess.CompletedProcess(command, 0, json.dumps([self.row()]), "")

    def recover(self, worker, run_fn=None):
        real_git = self.git_boundary
        # Recovery itself must never mutate local Git or the remote.
        def readonly_git(cwd, *args, **kwargs):
            self.assertNotIn(args[0], ("add", "commit", "push", "reset", "checkout", "switch", "update-ref"))
            return real_git(cwd, *args, **kwargs)
        with (patch.object(engine, "git", side_effect=readonly_git),
              patch.object(engine, "run", side_effect=self.only_gh(run_fn or self.gh_boundary)),
              patch("codegrinder.publication.sleep")):
            worker.recover_interrupted()

    @staticmethod
    def only_gh(handler):
        original = engine.run
        def run(command, cwd, **kwargs):
            if command[0] == "gh":
                return handler(command, cwd, **kwargs)
            return original(command, cwd, **kwargs)
        return run

    def test_legacy_failed_republication_resumes_review_without_repeating_work(self):
        rec, head = self.legacy_checkpoint()
        audit_path = self.worker._attempt_path(self.pid, rec["id"])
        original_audit = audit_path.read_bytes()
        resumed = self.resume()
        self.recover(resumed)
        ent = resumed.entry(self.pid)
        self.assertEqual("REVIEW", ent["stage"])
        self.assertEqual(head, ent["published_head"])
        self.assertEqual(155, ent["pr_number"])
        self.assertEqual({"plan": 3, "code": 3, "review": 1}, ent["step_attempt_counts"])
        self.assertEqual(self.previous, ent["publication_reconciliation"]["previous_head"])
        self.assertEqual(rec["id"], ent["publication_reconciliation"]["attempt_id"])
        self.assertEqual(original_audit, audit_path.read_bytes())
        self.assertEqual("FAILED", ent["execution"]["status"])
        self.assertEqual([], self.pushes)
        self.assertEqual(1, self.reads)
        self.recover(resumed)
        self.assertEqual(1, self.reads)  # Already reconciled; no repeat.
        resumed._begin_attempt(self.pid, "REVIEW")
        self.assertEqual(original_audit, audit_path.read_bytes())

    def test_interrupted_publication_with_intended_commit_recovers_existing_pr(self):
        rec, head = self.legacy_checkpoint(failed=False, journal_intent=True)
        resumed = self.resume()
        self.recover(resumed)
        ent = resumed.entry(self.pid)
        self.assertEqual("REVIEW", ent["stage"])
        self.assertEqual(head, ent["published_head"])
        self.assertEqual(rec["id"], ent["execution"]["id"])
        self.assertEqual("RECOVERED", ent["execution"]["status"])
        self.assertEqual([], self.pushes)

    def test_publish_journals_before_push_and_retries_stale_pr_metadata(self):
        self.verify_record()
        with (patch.object(engine, "git", side_effect=self.git_boundary),
              patch.object(engine, "run", side_effect=self.only_gh(self.gh_boundary)),
              patch("codegrinder.publication.sleep") as delay):
            self.worker.advance(self.pr)
        self.assertEqual("REVIEW", self.worker.entry(self.pid)["stage"])
        self.assertEqual([REAL_GIT(self.wt, "rev-parse", "HEAD")], self.pushes)
        self.assertEqual(self.remote, self.worker.entry(self.pid)["published_head"])
        delay.assert_called_once()
        self.assertEqual(3, self.reads)  # Existing PR, stale response, fresh response.

    def test_legacy_recovery_refuses_unverified_candidate(self):
        rec, _ = self.legacy_checkpoint()
        original = self.worker._attempt_path(self.pid, rec["id"]).read_bytes()
        # Replace the candidate by a distinct commit, with the same parent.
        (self.wt / "src/file.py").write_text("unverified edit\n")
        REAL_GIT(self.wt, "add", "--all")
        REAL_GIT(self.wt, "commit", "--amend", "--no-edit")
        self.remote = self.observed = REAL_GIT(self.wt, "rev-parse", "HEAD")
        resumed = self.resume()
        with self.assertRaisesRegex(engine.StopWorkflow, "RECOVERY_PUBLISH_LEGACY_CANDIDATE_MISMATCH"):
            self.recover(resumed)
        self.assertEqual("STOPPED", resumed.entry(self.pid)["stage"])
        self.assertEqual(original, self.worker._attempt_path(self.pid, rec["id"]).read_bytes())
        self.assertEqual(0, self.reads)

    def test_recovery_refuses_missing_verify_evidence_and_wrong_remote(self):
        rec, head = self.legacy_checkpoint()
        original = self.worker._attempt_path(self.pid, rec["id"]).read_bytes()
        self.remote = self.previous
        resumed = self.resume()
        with self.assertRaisesRegex(engine.StopWorkflow, "RECOVERY_PUBLISH_REMOTE_HEAD_MISMATCH"):
            self.recover(resumed)
        self.remote = head
        check = self.worker._check_output_base(
            self.pid, 0, self.worker.entry(self.pid)["latest_verify_attempt"]).with_suffix(".json")
        check.unlink()
        with self.assertRaises(engine.StopWorkflow):
            self.recover(resumed)
        self.assertEqual("STOPPED", resumed.entry(self.pid)["stage"])
        self.assertEqual(original, self.worker._attempt_path(self.pid, rec["id"]).read_bytes())

    def test_failed_pr_lookup_never_authorizes_push_or_create(self):
        self.verify_record()
        def unavailable(command, _cwd, **kwargs):
            self.assertEqual(["gh", "pr", "list"], command[:3])
            return subprocess.CompletedProcess(command, 1, "", "unavailable")
        with (patch.object(engine, "git", side_effect=self.git_boundary),
              patch.object(engine, "run", side_effect=self.only_gh(unavailable)),
              self.assertRaisesRegex(engine.StopWorkflow, "PUBLISH_CONFIRMATION_UNAVAILABLE")):
            self.worker.advance(self.pr)
        self.assertEqual(self.previous, REAL_GIT(self.wt, "rev-parse", "HEAD"))
        self.assertEqual([], self.pushes)
        self.assertTrue(worktree_snapshot(self.wt, REAL_GIT)["dirty"])

    def test_confirmation_rejects_identity_conflicts_and_unrelated_head(self):
        _, head = self.legacy_checkpoint()
        for changes, reason in [
            ({"baseRefName": "other"}, "PUBLISH_PR_IDENTITY_MISMATCH"),
            ({"headRefName": "prflow/other"}, "PUBLISH_PR_IDENTITY_MISMATCH"),
            ({"state": "MERGED"}, "PUBLISH_PR_IDENTITY_MISMATCH"),
            ({"isCrossRepository": True}, "PUBLISH_PR_IDENTITY_MISMATCH"),
            ({"number": 156, "url": URL.replace("155", "156")}, "PUBLISH_PR_IDENTITY_MISMATCH"),
            ({"headRefOid": "d" * 40}, "PUBLISHED_SHA_OR_BASE_MISMATCH"),
        ]:
            with self.subTest(changes=changes):
                def bad(command, _cwd, **kwargs):
                    return subprocess.CompletedProcess(command, 0, json.dumps([self.row(**changes)]), "")
                with (patch("codegrinder.publication.sleep") as delay,
                      self.assertRaisesRegex(publication.PublicationError, reason)):
                    publication.confirm(self.wt, sha=head, branch=BRANCH, base="main", number=155,
                                        url=URL, prior_head=self.previous, git_fn=self.git_boundary,
                                        run_fn=bad)
                delay.assert_not_called()

    def test_confirmation_retries_are_bounded_and_never_mutate(self):
        _, head = self.legacy_checkpoint()
        for rows, rc in [([], 0), ([self.row(headRefOid=self.previous)], 0), ([], 1)]:
            with self.subTest(rows=rows, rc=rc):
                calls = []
                def stale(command, _cwd, **kwargs):
                    calls.append(command)
                    return subprocess.CompletedProcess(command, rc, json.dumps(rows), "")
                with (patch("codegrinder.publication.sleep") as delay,
                      self.assertRaisesRegex(publication.PublicationError, "PUBLISH_CONFIRMATION_TIMEOUT")):
                    publication.confirm(self.wt, sha=head, branch=BRANCH, base="main", number=155,
                                        url=URL, prior_head=self.previous, git_fn=self.git_boundary,
                                        run_fn=stale)
                self.assertEqual(publication.CONFIRM_ATTEMPTS, len(calls))
                self.assertEqual(publication.CONFIRM_ATTEMPTS - 1, delay.call_count)
                self.assertTrue(all(command[:3] == ["gh", "pr", "list"] for command in calls))

    def test_latest_pr_selection_ignores_older_closed_history(self):
        closed = self.row(number=154, url=URL.replace("155", "154"), state="CLOSED",
                          headRefOid="a" * 40)
        opened = self.row()
        for rows in ([closed, opened], [opened, closed]):
            def lookup(command, _cwd, **kwargs):
                return subprocess.CompletedProcess(command, 0, json.dumps(rows), "")
            self.assertEqual(opened, publication.lookup_pr(
                self.wt, BRANCH, "github.com/example/repository", lookup))
            self.assertEqual(opened, publication.lookup_pr(
                self.wt, BRANCH, "github.com/example/repository", lookup, ignore_closed_history=True))

    def test_closed_history_is_not_an_open_pr_or_merged_history(self):
        closed = self.row(state="CLOSED")
        older = self.row(number=154, url=URL.replace("155", "154"), state="CLOSED")
        def lookup(command, _cwd, **kwargs):
            return subprocess.CompletedProcess(command, 0, json.dumps([older, closed]), "")
        self.assertEqual(closed, publication.lookup_pr(
            self.wt, BRANCH, "github.com/example/repository", lookup))
        self.assertIsNone(publication.lookup_pr(
            self.wt, BRANCH, "github.com/example/repository", lookup, ignore_closed_history=True))
        for state in ("MERGED", "OPEN"):
            older["state"] = state
            with self.assertRaisesRegex(publication.PublicationError, "PUBLISH_PR_AMBIGUOUS"):
                publication.lookup_pr(self.wt, BRANCH, "github.com/example/repository", lookup,
                                      ignore_closed_history=True)

    def test_closed_history_initial_publication_recovery_preserves_verified_candidate(self):
        # Model a new cycle with no recorded PR identity, but a closed
        # predecessor PR on the same branch and no live origin ref.
        ent = self.worker.entry(self.pid)
        for key in ("pr_number", "pr_url", "published_head"):
            ent.pop(key)
        old_head = self.previous
        self.previous = None
        self.remote = None
        verify = self.verify_record()
        rec = self.worker._begin_attempt(self.pid, "PUBLISH")
        self.worker._capture_baseline(self.pid, self.wt)
        reason = "PUBLISH_PR_IDENTITY_MISMATCH"
        self.worker._record_step_result(self.pid, execution_status="FAILED",
                                        failure_category="PROTOCOL", error_code=reason)
        self.worker._finish_attempt(self.pid, "FAILED", reason)
        with contextlib.redirect_stderr(io.StringIO()):
            self.worker.stop(self.pid, "StopWorkflow: " + reason)
        old_audit = self.worker._attempt_path(self.pid, rec["id"]).read_bytes()
        closed = self.row(number=154, url=URL.replace("155", "154"), state="CLOSED", headRefOid=old_head)
        created = []
        def github(command, _cwd, **kwargs):
            if command[:3] == ["gh", "pr", "create"]:
                created.append(self.remote)
                return subprocess.CompletedProcess(command, 0, "", "")
            self.assertEqual(["gh", "pr", "list"], command[:3])
            rows = [closed]
            if created:
                rows.append(self.row(headRefOid=self.remote))
            return subprocess.CompletedProcess(command, 0, json.dumps(rows), "")
        resumed = self.resume()
        self.recover(resumed, github)
        self.assertEqual("PUBLISH", resumed.entry(self.pid)["stage"])
        self.assertEqual(verify["id"], resumed.entry(self.pid)["latest_verify_attempt"])
        self.assertEqual([], self.pushes)
        self.assertEqual([], created)
        self.assertEqual(old_audit, self.worker._attempt_path(self.pid, rec["id"]).read_bytes())
        self.worker = resumed
        with (patch.object(engine, "git", side_effect=self.git_boundary),
              patch.object(engine, "run", side_effect=self.only_gh(github)),
              patch("codegrinder.publication.sleep")):
            self.assertTrue(resumed.advance(self.pr))
        self.assertEqual("REVIEW", resumed.entry(self.pid)["stage"])
        self.assertEqual(155, resumed.entry(self.pid)["pr_number"])
        self.assertEqual(self.pushes, created)
        self.assertEqual(1, len(created))
        self.assertEqual(old_audit, self.worker._attempt_path(self.pid, rec["id"]).read_bytes())

    def test_reconstruct_legacy_all_staged_and_refuse_wrong_parent(self):
        REAL_GIT(self.wt, "add", "--all")
        baseline = worktree_snapshot(self.wt, REAL_GIT)
        REAL_GIT(self.wt, "commit", "-m", "staged candidate")
        head = REAL_GIT(self.wt, "rev-parse", "HEAD")
        publication.prove_legacy_commit(self.wt, baseline, head, REAL_GIT)
        with self.assertRaisesRegex(publication.PublicationError, "PUBLISH_LEGACY_PARENT_MISMATCH"):
            publication.prove_legacy_commit(self.wt, dict(baseline, head="a" * 40), head, REAL_GIT)


    def test_host_only_verify_records_scope_and_publication_requires_it(self):
        self.pr["checks"] = ["test -s src/file.py", "host-only: test -s docs/testing.md"]
        verify = self.worker._begin_attempt(self.pid, "VERIFY")
        self.worker._capture_baseline(self.pid, self.wt)
        self.worker.verify(self.pr, self.wt)
        self.worker._finish_attempt(self.pid, "SUCCEEDED")
        record = self.worker._begin_attempt(self.pid, "PUBLISH")
        self.worker._capture_baseline(self.pid, self.wt)
        self.assertEqual(verify["id"], publication.verified_baseline(self.worker, self.pr, record)[0])
        path = self.worker._check_output_base(self.pid, 1, verify["id"]).with_suffix(".json")
        metadata = json.loads(path.read_text())
        self.assertEqual("test -s docs/testing.md", metadata["command"])
        self.assertEqual("host-only", metadata.pop("execution_scope"))
        engine.atomic_json(path, metadata)
        with self.assertRaisesRegex(publication.PublicationError, "PUBLISH_CHECK_EVIDENCE_INVALID"):
            publication.verified_baseline(self.worker, self.pr, record)

    def test_failed_host_only_gate_is_not_skipped(self):
        self.pr["checks"] = ["test -s src/file.py", "host-only: false"]
        verify = self.worker._begin_attempt(self.pid, "VERIFY")
        self.worker._capture_baseline(self.pid, self.wt)
        with self.assertRaisesRegex(engine.StepExecutionError, "VERIFY_CHECK_UNCLASSIFIED"):
            self.worker.verify(self.pr, self.wt)
        self.assertEqual("VERIFY", self.worker.entry(self.pid)["stage"])
        path = self.worker._check_output_base(self.pid, 1, verify["id"]).with_suffix(".json")
        metadata = json.loads(path.read_text())
        self.assertEqual(1, metadata["exit_code"])
        self.assertEqual("host-only", metadata["execution_scope"])

    def test_coding_prompt_separates_host_checks(self):
        self.pr["checks"] = ["test -s src/file.py", "host-only: test -s docs/testing.md"]
        with patch.object(self.worker, "_active_plan", return_value=("plan.md", "approved plan")):
            prompt = self.worker.coding_prompt(self.pr, False)
        agent, host = prompt.split("HOST-ONLY ROADMAP CHECKS (mandatory at VERIFY; do not execute as coder):", 1)
        self.assertIn('"test -s src/file.py"', agent)
        self.assertNotIn('"test -s docs/testing.md"', agent)
        self.assertIn('"test -s docs/testing.md"', host)

if __name__ == "__main__":
    unittest.main()
