"""Hosted qualification, corrective planning and explicit stopped-review recovery."""
from __future__ import annotations

import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from dataclasses import asdict
from pathlib import Path
from unittest.mock import Mock, patch

from codegrinder import cli, engine, hosted_ci
from codegrinder.interfaces import PreflightResult
from codegrinder.prompt_artifacts import persist_prompt
from codegrinder.selection_override import selection_conflicts

SAMPLE = Path(__file__).resolve().parents[1] / "examples" / "roadmap.v2.md"
PID = "PR-001"
HEAD = "a" * 40
REPO = "github.com/test/project"
URL = f"https://{REPO}/pull/157"
BASELINE = {"head": HEAD, "dirty": False, "fingerprint": "unchanged", "path_count": 0}
PLAN = ("## Scope\n" + "Precise implementation design. " * 18
        + "\n## Steps\n## Tests\n## Decision Matrix\n## Stop Conditions")


def completed(cmd, data, rc=0):
    return subprocess.CompletedProcess(cmd, rc, json.dumps(data), "")


class TestHostedCI(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.repo = root / "repo"
        self.repo.mkdir()
        (self.repo / ".git").mkdir()
        self.roadmap = root / "roadmap.md"
        self.roadmap.write_text(SAMPLE.read_text())
        self.guide = root / "guide.md"
        self.guide.write_text("Original required plan guide")
        self.state = root / "state"
        self.planner, self.coder, self.reviewer = (Mock() for _ in range(3))
        for step, adapter in (("plan", self.planner), ("code", self.coder), ("review", self.reviewer)):
            adapter.identity.return_value = {"adapter": "fake", "model": step}
            adapter.preflight.return_value = PreflightResult.passed()
        self.planner.execute.return_value = {"status": "READY", "plan_markdown": PLAN}
        self.reviewer.execute.return_value = {"verdict": "PASS", "summary": "independent review", "plan_markdown": ""}
        self.worker = self.new_worker()
        self.entry = self.worker.entry(PID)
        self.pr = self.worker.config["prs"][0]
        self.required = self.worker.config["required_checks"][0]
        self.branch = self.worker._branch(PID)
        self.wt = self.worker.wt(PID)
        self.wt.mkdir(parents=True)
        (self.wt / ".git").write_text("gitdir: test")
        self.entry.update(stage="PUBLISH", published_head=HEAD, pr_number=157, pr_url=URL)
        self.worker._begin_attempt(PID, "PUBLISH")
        self.worker._record_step_result(PID, stage="PUBLISH", outcome="POSITIVE", verdict="PUBLISHED")
        self.worker.transition(PID, "WAIT_CI", "published HEAD")
        self.worker._finish_attempt(PID, "SUCCEEDED")
        self.worker._persist_handoff(PID, "plan.md", PLAN.encode())
        self.entry["active_plan"] = "plan.md"
        self.worker.save()
        self.bucket = "pending"
        self.run_data = {
            "databaseId": 42, "headSha": HEAD, "status": "completed",
            "conclusion": "failure", "event": "pull_request",
            "url": f"https://{REPO}/actions/runs/42",
            "jobs": [
                {"databaseId": 10, "name": self.required, "status": "completed", "conclusion": "failure"},
                {"databaseId": 11, "name": "compile", "status": "completed", "conclusion": "failure"},
            ],
        }
        self.logs = {10: "Required job did not pass", 11: "error[E0432]: unresolved import"}
        self.check_calls = 0
        for name, target, value in (
            ("process_status", "codegrinder.hosted_ci.process_status", "EXITED"),
            ("resume_snapshot", "codegrinder.hosted_ci.worktree_snapshot", BASELINE),
            ("snapshot", "codegrinder.engine.worktree_snapshot", BASELINE),
            ("recovery_snapshot", "codegrinder.recovery_runner.worktree_snapshot", BASELINE),
            ("paths", "codegrinder.engine.modified_paths", set()),
            ("clean", "codegrinder.engine.require_clean", None),
            ("remote", "codegrinder.publication.remote_head", HEAD),
            ("origin", "codegrinder.publication.origin_repository", REPO),
            ("lookup", "codegrinder.publication.lookup_pr", {
                "number": 157, "url": URL, "state": "OPEN", "headRefOid": HEAD,
                "headRefName": self.branch, "baseRefName": "main", "isCrossRepository": False,
            }),
        ):
            setattr(self, name, self.enterContext(patch(target, return_value=value)))
        self.enterContext(patch.object(engine, "git", side_effect=self.git))
        self.enterContext(patch.object(engine, "run", side_effect=self.run_command))
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.enterContext(contextlib.redirect_stderr(io.StringIO()))

    def new_worker(self):
        worker = engine.Controller(self.repo, self.roadmap, self.state, self.guide,
                                   planner=self.planner, coder=self.coder, reviewer=self.reviewer)
        self.addCleanup(worker.logs.close)
        self.enterContext(patch.object(worker, "_review_coding_report", return_value="pinned coding report"))
        return worker

    def git(self, cwd, *args, **kwargs):
        if args == ("rev-parse", "HEAD"):
            return HEAD
        if args == ("branch", "--show-current"):
            return self.branch
        return ""

    def run_command(self, cmd, cwd, **kwargs):
        if cmd[:3] == ["gh", "pr", "checks"]:
            self.check_calls += 1
            return completed(cmd, [{
                "name": self.required, "bucket": self.bucket,
                "link": f"https://{REPO}/actions/runs/42/job/10",
            }], 8 if self.bucket == "pending" else 1 if self.bucket == "fail" else 0)
        if cmd[:3] == ["gh", "run", "view"]:
            if "--job" in cmd:
                job = int(cmd[cmd.index("--job") + 1])
                return subprocess.CompletedProcess(cmd, 0, self.logs[job], "")
            return completed(cmd, self.run_data)
        raise AssertionError(f"unexpected subprocess {cmd}")

    def stopped_review(self):
        self.entry["stage"] = "REVIEW"
        rec = self.worker._begin_attempt(PID, "REVIEW")
        item = persist_prompt(self.worker._input_dir(PID), attempt_id=rec["id"], pr_id=PID,
                              stage="REVIEW", phase="review-0", adapter=self.reviewer.identity(),
                              prompt="Old review with pending CI", sources=[], baseline=BASELINE)
        self.worker._update_attempt(PID, baseline=BASELINE, worktree=str(self.wt),
                                    prompt_provenance_version=1, prompt_input=asdict(item))
        self.worker._admit_agent_attempt(PID, "review")
        self.worker._update_attempt(PID, launch_state="LAUNCHED",
                                    process={"pid": 123, "boot_id": "test", "start_ticks": "1"})
        self.worker._record_step_result(PID, stage="REVIEW", outcome="BLOCKED", verdict="STOP")
        self.worker._finish_attempt(PID, "SUCCEEDED")
        self.worker.stop(PID, "REVIEW_STOP: hosted CI is still running", blocked=True)
        return rec

    def test_pending_is_durable_and_pass_requires_new_review(self):
        self.assertEqual(3, self.worker.process(follow=False))
        self.assertEqual("WAIT_CI", self.entry["stage"])
        self.assertEqual("CI_PENDING", self.entry["last_step_result"]["verdict"])
        self.assertEqual({"plan": 0, "code": 0, "review": 0}, self.entry["step_attempt_counts"])
        self.assertFalse(selection_conflicts(self.worker.config, self.worker.state, PID))
        self.reviewer.execute.assert_not_called()
        self.bucket = "pass"
        self.assertTrue(self.worker.advance(self.pr))
        self.assertEqual("REVIEW", self.entry["stage"])
        proof = hosted_ci.review_evidence(self.worker, PID, HEAD, [])
        self.assertEqual(HEAD, proof["head"])
        self.assertTrue(self.worker.advance(self.pr))
        self.assertEqual("WAIT_MERGE", self.entry["stage"])
        self.assertEqual(HEAD, self.entry["accepted_head"])
        self.assertEqual(1, self.entry["step_attempt_counts"]["review"])
        self.assertIn("HOSTED CI EVIDENCE", self.reviewer.execute.call_args.args[0].prompt)
        self.assertIn("review-attempts", str(self.reviewer.execute.call_args.args[0].artifacts))

    def test_failed_aggregate_uses_child_diagnostics_before_review(self):
        self.bucket = "fail"
        self.assertTrue(self.worker.advance(self.pr))
        self.assertEqual("REPLAN", self.entry["stage"])
        self.assertEqual("CI_FAILED", self.entry["last_step_result"]["verdict"])
        self.assertEqual(0, self.entry["step_attempt_counts"]["review"])
        data = self.worker._load_feedback(PID, 1, role="current_feedback")
        self.assertEqual("hosted_ci", data["source"])
        self.assertEqual(HEAD, data["reviewed_head"])
        self.assertEqual(["UNKNOWN", "NEGATIVE"], [f["classification"] for f in data["findings"]])
        self.assertIn("unresolved import", data["findings"][1]["log_tail"])
        self.reviewer.execute.assert_not_called()
        self.coder.execute.assert_not_called()
        self.assertTrue(self.worker.advance(self.pr))
        self.assertEqual("CODE_FIXUP", self.entry["stage"])
        self.assertIn("unresolved import", self.planner.execute.call_args.args[0].prompt)

    def test_cancel_or_skip_stops_and_can_reenter_gate(self):
        for bucket in ("cancel", "skipping"):
            self.bucket = bucket
            self.assertEqual(2, self.worker.process(follow=False))
            self.assertEqual("STOPPED", self.entry["stage"])
            self.assertTrue(hosted_ci.resume_candidate(self.entry))
            self.assertEqual("CI_OPERATOR_REQUIRED", self.entry["last_step_result"]["verdict"])
            hosted_ci.admit_resume(self.worker, PID)
            self.assertEqual("WAIT_CI", self.entry["stage"])
            self.assertEqual(0, self.entry["fixups"])
            self.reviewer.execute.assert_not_called()

    def test_unclassified_wrong_sha_or_infrastructure_never_replans(self):
        self.bucket = "fail"
        self.logs[11] = "No space left on device"
        self.assertEqual(2, self.worker.process(follow=False))
        self.assertEqual("CI_OPERATOR_REQUIRED", self.entry["last_step_result"]["verdict"])
        hosted_ci.admit_resume(self.worker, PID)
        self.logs[11] = "error[E0432]: unresolved import"
        self.run_data["headSha"] = "b" * 40
        self.assertEqual(2, self.worker.process(follow=False))
        self.assertEqual("CI_OPERATOR_REQUIRED", self.entry["last_step_result"]["verdict"])
        self.assertEqual(0, self.entry["fixups"])
        self.planner.execute.assert_not_called()

    def test_transport_retries_and_recovery_after_explicit_admission(self):
        with (patch.object(engine, "run", return_value=subprocess.CompletedProcess([], 1, "", "unavailable")) as run,
              patch.object(hosted_ci.time, "sleep")):
            self.assertEqual(2, self.worker.process(follow=False))
        self.assertEqual(hosted_ci.QUERY_ATTEMPTS, run.call_count)
        self.assertEqual("FAILED", self.entry["execution"]["status"])
        self.assertEqual("CI_STATUS_UNAVAILABLE", self.entry["last_step_result"]["error_code"])
        self.assertTrue(hosted_ci.resume_candidate(self.entry))
        old = self.worker._attempt_path(PID, self.entry["execution"]["id"])
        before = old.read_bytes()
        hosted_ci.admit_resume(self.worker, PID)
        again = self.new_worker()
        again.recover_interrupted()
        self.bucket = "pass"
        self.assertTrue(again.advance(again.config["prs"][0]))
        self.assertEqual("REVIEW", again.entry(PID)["stage"])
        self.assertEqual(before, old.read_bytes())

    def test_review_stop_explicit_resume_retains_old_audit_and_budget(self):
        old = self.stopped_review()
        audit = self.worker._attempt_path(PID, old["id"])
        old_bytes = audit.read_bytes()
        with patch.object(self.worker, "process", return_value=3) as process:
            self.assertEqual(3, self.worker.resume_ci(pr_id=PID))
            process.assert_called_once_with(follow=True, max_wait_minutes=None, selected_pr_id=PID)
        self.assertEqual("WAIT_CI", self.entry["stage"])
        self.assertEqual(1, self.entry["step_attempt_counts"]["review"])
        self.assertEqual(157, self.entry["pr_number"])
        self.assertEqual(old_bytes, audit.read_bytes())
        self.assertNotIn("accepted_head", self.entry)
        self.bucket = "pass"
        again = self.new_worker()  # run() closes its logger; exercise a restart.
        again.advance(again.config["prs"][0])
        again.advance(again.config["prs"][0])
        self.assertEqual(2, again.entry(PID)["step_attempt_counts"]["review"])
        self.assertEqual(old_bytes, audit.read_bytes())
        self.assertEqual("WAIT_MERGE", again.entry(PID)["stage"])

    def test_resume_rejects_active_process_changed_worktree_or_audit(self):
        old = self.stopped_review()
        audit = self.worker._attempt_path(PID, old["id"])
        before = self.worker.state_file.read_bytes()
        self.process_status.return_value = "ACTIVE"
        with self.assertRaisesRegex(ValueError, "CI_RESUME_REVIEW_EVIDENCE_INVALID"):
            hosted_ci.admit_resume(self.worker, PID)
        self.process_status.return_value = "EXITED"
        self.resume_snapshot.return_value = {**BASELINE, "dirty": True}
        with self.assertRaisesRegex(ValueError, "CI_RESUME_WORKTREE_CHANGED"):
            hosted_ci.admit_resume(self.worker, PID)
        self.resume_snapshot.return_value = BASELINE
        data = json.loads(audit.read_bytes())
        data["finished_at"] = "changed"
        audit.write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, "CI_RESUME_AUDIT_MISMATCH"):
            hosted_ci.admit_resume(self.worker, PID)
        self.assertEqual(before, self.worker.state_file.read_bytes())
        self.assertEqual("STOPPED", self.entry["stage"])

    def test_recovery_of_pass_transition_and_tamper_refusal(self):
        self.bucket = "pass"
        self.worker._begin_attempt(PID, "WAIT_CI")
        self.worker._capture_baseline(PID, self.wt)
        self.assertTrue(hosted_ci.poll(self.worker, self.pr, self.wt))
        again = self.new_worker()
        again.recover_interrupted()
        entry = again.entry(PID)
        self.assertEqual("RECOVERED", entry["execution"]["status"])
        self.assertEqual("REVIEW", entry["stage"])
        self.assertEqual(HEAD, hosted_ci.review_evidence(again, PID, HEAD, [])["head"])
        entry["hosted_ci"]["head"] = "b" * 40
        with self.assertRaisesRegex(ValueError, "CI_PASS_EVIDENCE_INVALID"):
            hosted_ci.review_evidence(again, PID, HEAD, [])

    def test_review_rejects_missing_or_non_string_ci_attempt_id(self):
        self.bucket = "pass"
        self.assertTrue(self.worker.advance(self.pr))
        evidence = self.entry["hosted_ci"]
        for invalid in (None, 123, [], {}, ""):
            with self.subTest(invalid=invalid):
                evidence["attempt_id"] = invalid
                with patch.object(hosted_ci.publication, "read_audit") as audit:
                    with self.assertRaisesRegex(ValueError, "CI_PASS_EVIDENCE_INVALID"):
                        hosted_ci.review_evidence(self.worker, PID, HEAD, [])
                    audit.assert_not_called()
        evidence.pop("attempt_id")
        with self.assertRaisesRegex(ValueError, "CI_PASS_EVIDENCE_INVALID"):
            hosted_ci.review_evidence(self.worker, PID, HEAD, [])
        self.reviewer.execute.assert_not_called()

    def test_legacy_published_checkpoint_enters_gate(self):
        self.entry["stage"] = "REVIEW"
        self.worker.advance(self.pr)
        self.assertEqual("WAIT_CI", self.entry["stage"])
        self.reviewer.execute.assert_not_called()

    def test_not_yet_reported_checks_are_pending(self):
        with patch.object(engine, "run", return_value=subprocess.CompletedProcess(
                [], 1, "", "no checks reported on the 'prflow/PR-001' branch\n")):
            self.assertFalse(self.worker.advance(self.pr))
        self.assertEqual("CI_PENDING", self.entry["last_step_result"]["verdict"])
        self.reviewer.execute.assert_not_called()

    def test_check_rows_missing_duplicate_unknown_and_empty(self):
        self.assertEqual([{"name": "rust", "bucket": "pending", "link": ""}],
                         hosted_ci._required_rows([], ["rust"]))
        for rows, names, code in (
            ([], [], "CI_REQUIRED_CHECKS_INVALID"),
            ([{"name": "rust", "bucket": "pass"}] * 2, ["rust"], "CI_CHECK_NAME_AMBIGUOUS"),
            ([{"name": "rust", "bucket": "weird"}], ["rust"], "CI_STATUS_INVALID"),
            ({}, ["rust"], "CI_STATUS_INVALID"),
        ):
            with self.subTest(code=code), self.assertRaisesRegex(ValueError, code):
                hosted_ci._required_rows(rows, names)

    def test_cli_ci_resume_mutually_exclusive_with_prompt(self):
        parsed = cli.parser().parse_args(["resume", "--pr", PID, "--ci"])
        self.assertTrue(parsed.ci)
        with self.assertRaises(SystemExit):
            cli.parser().parse_args(["resume", "--pr", PID, "--ci", "--prompt", "not allowed"])
        with (patch.object(cli, "_repo_root", return_value=self.repo),
              patch.object(cli, "state_directory", return_value=self.state),
              patch.object(cli, "DefaultOrchestrator") as controller):
            controller.return_value.resume_ci.return_value = 3
            self.assertEqual(3, cli.main(["resume", "--pr", PID, "--ci",
                                          "-r", str(self.roadmap), "-g", str(self.guide)]))
            controller.return_value.resume_ci.assert_called_once_with(pr_id=PID)
            controller.return_value.resume.assert_not_called()


if __name__ == "__main__":
    unittest.main()
