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

from codegrinder import blocker_handler, budget_recovery, ci_retry, cli, engine, hosted_ci, parallel_review, recovery_guidance
from codegrinder.config_identity import definition_sha256
from codegrinder.interfaces import PreflightResult, WorkflowContext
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
REVIEW_FINDING = {"id": "F1", "severity": "high", "file": "src/file.py", "line": None,
                  "description": "Independent reviewer found an implementation defect",
                  "required_fix": "Repair the implementation according to the review plan"}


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
        self.reviewer.execute.return_value = {"verdict": "PASS", "summary": "independent review", "plan_markdown": "", "findings": []}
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
        self.api_runs = []
        self.api_details = {}
        self.cancel_calls = []
        self.cancel_returncode = 0
        self.rerun_calls = []
        self.rerun_returncode = 0
        self.check_job_id = 10
        self.jobs_by_attempt = {}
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

    def new_worker(self, *, blocker=None):
        worker = engine.Controller(self.repo, self.roadmap, self.state, self.guide,
                                   planner=self.planner, coder=self.coder, reviewer=self.reviewer, blocker=blocker)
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
                "link": f"https://{REPO}/actions/runs/42/job/{self.check_job_id}",
            }], 8 if self.bucket == "pending" else 1 if self.bucket == "fail" else 0)
        if cmd[:2] == ["gh", "api"]:
            endpoint = cmd[-1]
            if "/actions/runs?" in endpoint:
                return completed(cmd, {"workflow_runs": self.api_runs, "total_count": len(self.api_runs)})
            if "/attempts/" in endpoint:
                parts = endpoint.split("/")
                run_id, attempt = int(parts[-4]), int(parts[-2])
                jobs = self.jobs_by_attempt.get((run_id, attempt), [])
                return completed(cmd, {"jobs": jobs, "total_count": len(jobs)})
            if "/actions/runs/" in endpoint:
                return completed(cmd, self.api_details.get(int(endpoint.rsplit("/", 1)[1]), {}))
            if "/actions/jobs/" in endpoint:
                return subprocess.CompletedProcess(cmd, 1, "", "logs unavailable")
        if cmd[:3] == ["gh", "run", "rerun"]:
            run_id = int(cmd[3])
            saved = json.loads(self.worker.state_file.read_text())["prs"][PID]["ci_retry"]
            self.assertEqual("INTENT", saved["requests"][-1]["state"])
            self.rerun_calls.append(run_id)
            return subprocess.CompletedProcess(cmd, self.rerun_returncode, "", "")
        if cmd[:3] == ["gh", "run", "cancel"]:
            run_id = int(cmd[3])
            record = self.worker.entry(PID)["execution"]
            self.assertEqual("INTENT", record["rejected_ci"]["cancellation"][str(run_id)])
            self.cancel_calls.append(run_id)
            return subprocess.CompletedProcess(cmd, self.cancel_returncode, "", "")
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
        self.assertEqual("WAIT_CI", self.entry["stage"])
        self.assertNotIn("accepted_head", self.entry)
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

    def start_review(self, verdict="PASS"):
        self.entry["stage"] = "REVIEW"
        self.worker.save()
        self.reviewer.execute.return_value = {
            "verdict": verdict, "summary": "independent review",
            "plan_markdown": PLAN if verdict == "CHANGES_REQUIRED" else "",
            "findings": [REVIEW_FINDING] if verdict == "CHANGES_REQUIRED" else [],
        }
        self.assertTrue(self.worker.advance(self.pr))
        self.assertEqual("WAIT_CI", self.entry["stage"])
        self.assertNotIn("accepted_head", self.entry)
        self.assertEqual(0, self.check_calls, "review must not wait for or query CI before running")
        self.assertEqual(verdict, self.entry["review_observation"]["verdict"])

    def scoped_run(self, run_id=42, status="in_progress"):
        repo = {"id": 1, "full_name": "test/project"}
        return {"id": run_id, "head_sha": HEAD, "head_branch": self.branch, "event": "pull_request",
                "status": status, "repository": repo, "head_repository": repo,
                "pull_requests": [{"number": 157, "head": {"sha": HEAD, "ref": self.branch, "repo": repo},
                                   "base": {"ref": "main", "repo": repo}}]}

    def prepare_partial_failure(self):
        self.run_data["status"] = "in_progress"
        self.run_data["conclusion"] = None
        self.run_data["jobs"][0].update(status="in_progress", conclusion=None)
        scope = self.scoped_run()
        self.api_runs = [scope]
        self.api_details[42] = scope

    def _protocol_review(self, outputs):
        from codegrinder import protocol_retry

        self.entry["stage"] = "REVIEW"
        self.worker.save()
        self.enterContext(patch.object(engine, "process_identity", return_value={
            "pid": 123, "boot_id": "test", "start_ticks": "1",
        }))
        self.enterContext(patch.object(protocol_retry, "process_status", return_value="EXITED"))
        self.enterContext(patch.object(protocol_retry, "worktree_snapshot", return_value=BASELINE))
        responses = iter(outputs)

        def execute(task):
            task.on_process_started(123)
            return next(responses)

        self.reviewer.execute.side_effect = execute

    def test_invalid_review_is_retried_without_correction_cycle(self):
        from codegrinder import protocol_retry

        malformed = {"verdict": "CHANGES_REQUIRED", "summary": "invalid fields",
                     "plan_markdown": PLAN, "findings": [{**REVIEW_FINDING, "unknown": "untrusted"}]}
        valid = {"verdict": "PASS", "summary": "reviewed", "plan_markdown": "", "findings": []}
        self._protocol_review([malformed, valid])
        self.assertEqual(3, self.worker.process(follow=False))
        self.assertEqual("WAIT_CI", self.entry["stage"])
        self.assertEqual(0, self.entry["fixups"])
        self.assertEqual(2, self.entry["step_attempt_counts"]["review"])
        self.assertEqual(2, self.reviewer.execute.call_count)
        results = [r for r in self.entry["step_results"] if r["stage"] == "REVIEW"]
        self.assertEqual(["FAILED", "SUCCEEDED"], [r["execution_status"] for r in results])
        failed = results[0]
        self.assertIsNone(failed["verdict"])
        self.assertEqual("REVIEW_SCHEMA_INVALID", failed["error_code"])
        record = json.loads(self.worker._attempt_path(PID, results[1]["attempt_id"]).read_text())
        self.assertEqual(failed["attempt_id"], record["protocol_retry_from"])
        prompt = self.reviewer.execute.call_args_list[1].args[0].prompt
        self.assertIn("STRUCTURED OUTPUT RETRY", prompt)
        self.assertIn("unexpected field count 1", prompt)
        self.assertNotIn("unknown\u0022: \u0022untrusted", prompt)
        self.assertEqual(malformed, json.loads((self.worker.artifact(PID) / "review-attempts"
                                              / failed["attempt_id"] / "response.json").read_text()))
        self.assertFalse(protocol_retry.candidate(self.entry))
        self.coder.execute.assert_not_called()

    def test_existing_stopped_review_protocol_failure_recovers_after_restart(self):
        malformed = {"verdict": "CHANGES_REQUIRED", "summary": "invalid fields",
                     "plan_markdown": PLAN, "findings": [{**REVIEW_FINDING, "unknown": 1}]}
        valid = {"verdict": "PASS", "summary": "reviewed", "plan_markdown": "", "findings": []}
        self._protocol_review([malformed, valid])
        with self.assertRaisesRegex(engine.StopWorkflow, "REVIEW_SCHEMA_INVALID") as failed:
            self.worker.advance(self.pr)
        record = self.entry["execution"]
        audit = self.worker._attempt_path(PID, record["id"])
        before = audit.read_bytes()
        self.worker.stop(PID, f"StopWorkflow: {failed.exception}")
        self.assertEqual("PROTOCOL_RETRY_PENDING", recovery_guidance.entry_hint(PID, self.entry).code)
        again = self.new_worker()
        self.assertEqual(3, again.process(follow=False))
        self.assertEqual("WAIT_CI", again.entry(PID)["stage"])
        self.assertEqual(0, again.entry(PID)["fixups"])
        self.assertEqual(2, self.reviewer.execute.call_count)
        self.assertEqual(before, audit.read_bytes())
        self.assertEqual(HEAD, again.entry(PID)["published_head"])

    def test_protocol_retry_refuses_changed_worktree_and_tampered_response(self):
        from codegrinder import protocol_retry

        malformed = {"verdict": "CHANGES_REQUIRED", "summary": "invalid fields",
                     "plan_markdown": PLAN, "findings": [{**REVIEW_FINDING, "unknown": 1}]}
        self._protocol_review([malformed])
        with self.assertRaisesRegex(engine.StopWorkflow, "REVIEW_SCHEMA_INVALID") as failed:
            self.worker.advance(self.pr)
        self.worker.stop(PID, f"StopWorkflow: {failed.exception}")
        with patch.object(protocol_retry, "worktree_snapshot", return_value={**BASELINE, "dirty": True}):
            with self.assertRaisesRegex(ValueError, "PROTOCOL_RETRY_WORKTREE_CHANGED"):
                protocol_retry.admit(self.worker, self.pr)
        path = self.worker.artifact(PID) / "review-attempts" / self.entry["execution"]["id"] / "response.json"
        path.write_text("{}")
        with self.assertRaisesRegex(ValueError, "PROMPT_ARTIFACT|PIN|DIGEST|HASH"):
            protocol_retry.admit(self.worker, self.pr)
        self.assertEqual("STOPPED", self.entry["stage"])
        self.assertEqual(1, self.reviewer.execute.call_count)

    def test_protocol_retries_are_bounded_across_restart(self):
        from codegrinder import protocol_retry

        malformed = {"verdict": "CHANGES_REQUIRED", "summary": "invalid fields",
                     "plan_markdown": PLAN, "findings": [{**REVIEW_FINDING, "unknown": 1}]}
        self._protocol_review([malformed] * 3)
        self.assertEqual(2, self.worker.process(follow=False))
        self.assertEqual("STOPPED", self.entry["stage"])
        self.assertEqual(3, protocol_retry.failure_count(self.entry))
        self.assertEqual("PROTOCOL_RETRY_EXHAUSTED", recovery_guidance.entry_hint(PID, self.entry).code)
        again = self.new_worker()
        self.assertEqual(2, again.process(follow=False))
        self.assertEqual(3, self.reviewer.execute.call_count)
        self.assertEqual(0, again.entry(PID)["fixups"])

    def test_review_starts_immediately_and_ci_wait_survives_restart(self):
        self.start_review()
        aid = self.entry["review_observation"]["attempt_id"]
        self.assertEqual(3, self.worker.process(follow=False))
        self.assertEqual("CI_PENDING", self.entry["last_step_result"]["verdict"])
        self.assertEqual(1, self.entry["step_attempt_counts"]["review"])
        self.assertNotIn("accepted_head", self.entry)
        again = self.new_worker()
        self.bucket = "pass"
        self.assertTrue(again.advance(again.config["prs"][0]))
        self.assertEqual("WAIT_MERGE", again.entry(PID)["stage"])
        self.assertEqual(HEAD, again.entry(PID)["accepted_head"])
        self.assertEqual(aid, again.entry(PID)["review_observation"]["attempt_id"])
        self.assertEqual(1, self.reviewer.execute.call_count)
        parallel_review.require_merge_qualification(again, PID)

    def prepare_cancelled_ci(self, attempt=1, *, bucket="fail"):
        self.bucket = bucket
        self.check_job_id = 10 + (attempt - 1) * 10
        other = self.check_job_id + 1
        first = "failure" if bucket == "fail" else "cancelled"
        self.run_data.update(status="completed", conclusion="cancelled", jobs=[
            {"databaseId": self.check_job_id, "name": self.required,
             "status": "completed", "conclusion": first},
            {"databaseId": other, "name": "compile",
             "status": "completed", "conclusion": "cancelled"},
        ])
        self.logs[self.check_job_id] = "QA_GATE_FAIL JOB_RESULT_MISMATCH workspace expected=success actual=cancelled"
        scope = self.scoped_run(status="completed")
        scope.update(run_attempt=attempt, workflow_id=51, run_number=7, conclusion="cancelled")
        self.api_runs = [scope]
        self.api_details[42] = scope
        self.jobs_by_attempt[(42, attempt)] = [
            {"id": j["databaseId"], "run_id": 42, "head_sha": HEAD, "name": j["name"],
             "status": j["status"], "conclusion": j["conclusion"]}
            for j in self.run_data["jobs"]
        ]

    def test_cancelled_aggregate_retry_and_restart_preserve_passing_review(self):
        self.start_review()
        self.prepare_cancelled_ci()
        aid = self.entry["review_observation"]["attempt_id"]
        self.assertFalse(self.worker.advance(self.pr))
        self.assertEqual([42], self.rerun_calls)
        self.assertEqual("CI_PENDING", self.entry["last_step_result"]["verdict"])
        self.assertEqual("REQUESTED", self.entry["ci_retry"]["requests"][0]["state"])
        self.assertNotIn("accepted_head", self.entry)
        self.assertEqual({"plan": 0, "code": 0, "review": 1}, self.entry["step_attempt_counts"])
        again = self.new_worker()
        self.assertFalse(again.advance(again.config["prs"][0]))
        self.assertEqual([42], self.rerun_calls, "stale cancelled checks must not repeat a request")
        self.bucket = "pending"
        self.assertFalse(again.advance(again.config["prs"][0]))
        self.bucket = "pass"
        self.assertTrue(again.advance(again.config["prs"][0]))
        self.assertEqual("WAIT_MERGE", again.entry(PID)["stage"])
        self.assertEqual(aid, again.entry(PID)["review_observation"]["attempt_id"])
        self.assertEqual(1, self.reviewer.execute.call_count)
        parallel_review.require_merge_qualification(again, PID)
        self.planner.execute.assert_not_called()
        self.coder.execute.assert_not_called()

    def test_cancel_retry_budget_is_per_head_and_survives_explicit_resume(self):
        self.start_review()
        for attempt in range(1, ci_retry.MAX_RERUN_REQUESTS + 1):
            self.prepare_cancelled_ci(attempt, bucket="cancel")
            self.assertFalse(self.worker.advance(self.pr))
        self.prepare_cancelled_ci(ci_retry.MAX_RERUN_REQUESTS + 1, bucket="cancel")
        self.assertEqual(2, self.worker.process(follow=False))
        self.assertEqual("CI_OPERATOR_REQUIRED", self.entry["last_step_result"]["verdict"])
        self.assertEqual(ci_retry.MAX_RERUN_REQUESTS, len(self.rerun_calls))
        hosted_ci.admit_resume(self.worker, PID)
        self.assertEqual(2, self.worker.process(follow=False))
        self.assertEqual(ci_retry.MAX_RERUN_REQUESTS, len(self.rerun_calls))
        self.assertEqual(0, self.entry["fixups"])

    def test_newer_exact_workflow_run_prevents_rerun(self):
        self.start_review()
        self.prepare_cancelled_ci()
        replacement = self.scoped_run(43)
        replacement.update(run_attempt=1, workflow_id=51, run_number=8, conclusion=None)
        self.api_runs.append(replacement)
        self.assertFalse(self.worker.advance(self.pr))
        self.assertEqual([], self.rerun_calls)
        self.assertEqual(1, self.entry["ci_retry"]["stale_polls"])
        self.bucket = "pass"
        self.assertTrue(self.worker.advance(self.pr))
        self.assertEqual("WAIT_MERGE", self.entry["stage"])

    def test_cancelled_check_with_real_failed_child_replans(self):
        self.start_review()
        self.prepare_cancelled_ci(bucket="cancel")
        self.run_data["jobs"][1]["conclusion"] = "failure"
        self.jobs_by_attempt[(42, 1)][1]["conclusion"] = "failure"
        self.logs[11] = "error[E0432]: unresolved import"
        self.assertTrue(self.worker.advance(self.pr))
        self.assertEqual("REPLAN", self.entry["stage"])
        self.assertEqual([], self.rerun_calls)
        self.assertIn("unresolved import", str(self.worker._load_feedback(PID, 1, role="current_feedback")))

    def test_cancel_retry_refuses_unverified_or_shared_pr(self):
        self.start_review()
        self.prepare_cancelled_ci()
        self.api_details[42]["pull_requests"].append({"number": 998})
        self.assertEqual(2, self.worker.process(follow=False))
        self.assertEqual("CI_OPERATOR_REQUIRED", self.entry["last_step_result"]["verdict"])
        self.assertEqual([], self.rerun_calls)

    def test_uncertain_request_never_repeats_and_stale_wait_is_bounded(self):
        self.start_review()
        self.prepare_cancelled_ci()
        self.rerun_returncode = 1
        self.assertFalse(self.worker.advance(self.pr))
        self.assertEqual("UNKNOWN", self.entry["ci_retry"]["requests"][0]["state"])
        for _ in range(ci_retry.MAX_STALE_POLLS):
            self.assertFalse(self.worker.advance(self.pr))
        self.assertEqual(2, self.worker.process(follow=False))
        self.assertEqual("CI_OPERATOR_REQUIRED", self.entry["last_step_result"]["verdict"])
        self.assertEqual([42], self.rerun_calls)

    def test_interrupted_rerun_intent_is_not_reissued(self):
        self.start_review()
        self.prepare_cancelled_ci()
        original = self.run_command

        def interrupt(cmd, cwd, **kwargs):
            if cmd[:3] == ["gh", "run", "rerun"]:
                raise KeyboardInterrupt
            return original(cmd, cwd, **kwargs)

        with patch.object(engine, "run", side_effect=interrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.worker.advance(self.pr)
        self.assertEqual("INTENT", self.entry["ci_retry"]["requests"][0]["state"])
        again = self.new_worker()
        again.recover_interrupted()
        self.assertFalse(again.advance(again.config["prs"][0]))
        self.assertEqual([], self.rerun_calls)
        self.assertEqual("INTENT", again.entry(PID)["ci_retry"]["requests"][0]["state"])

    def test_pass_then_failed_ci_supplies_planner_diagnostics_without_re_review(self):
        self.start_review()
        self.bucket = "fail"
        self.assertTrue(self.worker.advance(self.pr))
        self.assertEqual("REPLAN", self.entry["stage"])
        data = self.worker._load_feedback(PID, 1, role="current_feedback")
        self.assertEqual("hosted_ci", data["source"])
        self.assertIn("unresolved import", str(data["findings"]))
        self.assertNotIn("accepted_head", self.entry)
        self.assertEqual(1, self.reviewer.execute.call_count)
        self.assertTrue(self.worker.advance(self.pr))
        self.assertIn("unresolved import", self.planner.execute.call_args.args[0].prompt)
        self.assertEqual("CODE_FIXUP", self.entry["stage"])

    def test_ci_failure_missing_one_job_log_does_not_discard_other_actionable_error(self):
        self.start_review()
        self.bucket = "fail"
        self.logs[10] = ""  # Aggregate log unavailable, child compile diagnostic still actionable.
        self.assertTrue(self.worker.advance(self.pr))
        self.assertEqual("REPLAN", self.entry["stage"])
        data = self.worker._load_feedback(PID, 1, role="current_feedback")
        self.assertEqual(["UNAVAILABLE", "AVAILABLE"], [f["diagnostics"] for f in data["findings"]])
        self.assertIn("unresolved import", str(data["findings"]))
        self.assertEqual(1, self.reviewer.execute.call_count)

    def test_rejection_collects_child_failure_while_aggregate_pending_then_cancels(self):
        self.start_review("CHANGES_REQUIRED")
        self.prepare_partial_failure()
        self.assertTrue(self.worker.advance(self.pr))
        self.assertEqual("REPLAN", self.entry["stage"])
        self.assertEqual([42], self.cancel_calls)
        self.assertEqual(1, self.entry["fixups"])
        feedback = self.worker._load_feedback(PID, 1, role="current_feedback")
        self.assertEqual(PLAN + "\n", feedback["plan_markdown"])
        self.assertEqual(HEAD, feedback["reviewed_head"])
        self.assertEqual(["CI-42-11"], [f["id"] for f in feedback["findings"]])
        self.assertEqual([REVIEW_FINDING], feedback["review_findings"])
        operational_log = "\n".join(p.read_text() for p in (self.state / "logs" / PID).glob("*.log"))
        self.assertIn("Found 1 issue to fix:", operational_log)
        self.assertIn("Found 1 CI issue to fix:", operational_log)
        self.assertIn("Independent reviewer found an implementation defect", operational_log)
        self.assertNotIn("unresolved import", operational_log)  # No raw CI log excerpts.
        self.assertIn("unresolved import", str(feedback["findings"]))
        self.assertEqual("REQUESTED", feedback["ci_observation"]["cancellation"]["42"])
        self.assertTrue(self.worker.advance(self.pr))
        prompt = self.planner.execute.call_args.args[0].prompt
        self.assertIn("unresolved import", prompt)
        self.assertIn("independent review", prompt)
        self.assertIn("Precise implementation design", prompt)
        self.assertEqual(1, self.reviewer.execute.call_count)

    def test_completed_failed_ci_and_review_are_combined_without_cancelling(self):
        self.start_review("CHANGES_REQUIRED")
        self.bucket = "fail"
        scope = self.scoped_run(status="completed")
        self.api_runs = [scope]
        self.api_details[42] = scope
        self.assertTrue(self.worker.advance(self.pr))
        data = self.worker._load_feedback(PID, 1, role="current_feedback")
        self.assertEqual(PLAN + "\n", data["plan_markdown"])
        self.assertEqual(["CI-42-10", "CI-42-11"], [f["id"] for f in data["findings"]])
        self.assertEqual("ALREADY_COMPLETED", data["ci_observation"]["cancellation"]["42"])
        self.assertEqual([], self.cancel_calls)

    def test_cancel_failure_does_not_block_correction_and_wrong_pr_is_not_cancelled(self):
        self.start_review("CHANGES_REQUIRED")
        self.prepare_partial_failure()
        wrong = self.scoped_run(43)
        wrong["pull_requests"][0]["number"] = 999
        shared = self.scoped_run(44)
        shared["pull_requests"].append({"number": 999})
        wrong_head = self.scoped_run(45)
        wrong_head["head_sha"] = "b" * 40
        self.api_runs.extend([wrong, shared, wrong_head])
        self.cancel_returncode = 1
        self.assertTrue(self.worker.advance(self.pr))
        data = self.worker._load_feedback(PID, 1, role="current_feedback")
        self.assertEqual([42], self.cancel_calls)
        self.assertEqual({"42": "REQUEST_FAILED"}, data["ci_observation"]["cancellation"])
        self.assertIn("unresolved import", str(data["findings"]))

    def test_unavailable_child_logs_preserve_failure_and_do_not_cancel_run(self):
        self.start_review("CHANGES_REQUIRED")
        self.prepare_partial_failure()
        self.logs[11] = ""
        self.assertTrue(self.worker.advance(self.pr))
        data = self.worker._load_feedback(PID, 1, role="current_feedback")
        self.assertEqual("UNAVAILABLE", data["findings"][0]["diagnostics"])
        self.assertEqual("UNKNOWN", data["findings"][0]["classification"])
        self.assertEqual("NOT_CANCELLED_DIAGNOSTICS_INCOMPLETE", data["ci_observation"]["cancellation"]["42"])
        self.assertEqual([], self.cancel_calls)

    def test_cancellation_identity_rechecked_immediately_before_mutation(self):
        self.start_review("CHANGES_REQUIRED")
        self.prepare_partial_failure()
        self.api_details[42] = self.scoped_run()
        self.api_details[42]["head_sha"] = "b" * 40
        self.assertTrue(self.worker.advance(self.pr))
        data = self.worker._load_feedback(PID, 1, role="current_feedback")
        self.assertEqual("NOT_CANCELLED_IDENTITY_UNVERIFIED", data["ci_observation"]["cancellation"]["42"])
        self.assertEqual([], self.cancel_calls)

    def test_crash_during_cancellation_preserves_findings_and_does_not_repeat_mutation(self):
        self.start_review("CHANGES_REQUIRED")
        self.prepare_partial_failure()
        original = self.run_command
        def interrupted(cmd, cwd, **kwargs):
            if cmd[:3] == ["gh", "run", "cancel"]:
                raise KeyboardInterrupt
            return original(cmd, cwd, **kwargs)
        with patch.object(engine, "run", side_effect=interrupted), self.assertRaises(KeyboardInterrupt):
            self.worker.advance(self.pr)
        self.assertEqual("INTENT", self.entry["execution"]["rejected_ci"]["cancellation"]["42"])
        again = self.new_worker()
        again.recover_interrupted()
        self.assertEqual("REPLAN", again.entry(PID)["stage"])
        data = again._load_feedback(PID, 1, role="current_feedback")
        self.assertEqual("UNKNOWN_AFTER_INTERRUPTION", data["ci_observation"]["cancellation"]["42"])
        self.assertIn("unresolved import", str(data["findings"]))
        self.assertEqual([], self.cancel_calls)
        self.assertEqual(1, again.entry(PID)["fixups"])

    def test_recover_review_decision_before_stage_transition_without_second_review(self):
        self.entry["stage"] = "REVIEW"
        self.worker.save()
        with patch.object(parallel_review, "commit_review", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.worker.advance(self.pr)
        rec = self.entry["execution"]
        self.assertIn("review_observation", rec)
        self.worker._update_attempt(PID, launch_state="LAUNCHED",
                                    process={"pid": 123, "boot_id": "test", "start_ticks": "1"})
        again = self.new_worker()
        with patch("codegrinder.recovery_runner.process_status", return_value="EXITED"):
            again.recover_interrupted()
        self.assertEqual("WAIT_CI", again.entry(PID)["stage"])
        self.assertEqual("RECOVERED", again.entry(PID)["execution"]["status"])
        self.assertEqual(1, self.reviewer.execute.call_count)
        self.bucket = "pass"
        again.advance(again.config["prs"][0])
        self.assertEqual("WAIT_MERGE", again.entry(PID)["stage"])

    def test_tampered_review_receipt_refused_before_ci_or_merge(self):
        self.start_review()
        aid = self.entry["review_observation"]["attempt_id"]
        path = parallel_review._decision_path(self.worker, PID, aid)
        path.write_text("tampered")
        with self.assertRaisesRegex(ValueError, "PROMPT_ARTIFACT_DIGEST_MISMATCH"):
            self.worker.advance(self.pr)
        self.assertEqual(0, self.check_calls)
        self.assertNotIn("accepted_head", self.entry)

    def test_stop_does_not_cancel_or_replan(self):
        self.entry["stage"] = "REVIEW"
        self.worker.save()
        self.reviewer.execute.return_value = {"verdict": "STOP", "summary": "genuine unresolved blocker", "plan_markdown": "", "findings": []}
        self.assertEqual(2, self.worker.process(follow=False))
        self.assertEqual("STOPPED", self.entry["stage"])
        self.assertEqual([], self.cancel_calls)
        self.assertEqual(0, self.check_calls)
        self.planner.execute.assert_not_called()
        from codegrinder.diagnostic_state import review_response_details
        details = "\n".join(review_response_details(self.state, PID, self.entry))
        self.assertIn("Last review verdict: STOP", details)
        self.assertIn("Last review summary: genuine unresolved blocker", details)
        task = self.reviewer.execute.call_args.args[0]
        self.assertIn(str(task.artifacts / "response.json"), details)

    def enable_review_blocker(self, *, defer=False):
        self.blocker = Mock()
        self.blocker.identity.return_value = self.planner.identity()
        self.blocker.preflight.return_value = PreflightResult.passed()
        for target, value in (
            ("codegrinder.blocker_handler.process_status", "EXITED"),
            ("codegrinder.blocker_handler.worktree_snapshot", BASELINE),
            ("codegrinder.recovery_runner.process_status", "EXITED"),
            ("codegrinder.engine.process_identity", {"pid": 123, "boot_id": "test", "start_ticks": "1"}),
        ):
            self.enterContext(patch(target, return_value=value))
        self.worker = self.new_worker(blocker=self.blocker)
        self.entry = self.worker.entry(PID)
        self.pr = self.worker.config["prs"][0]
        self.entry["stage"] = "REVIEW"
        self.worker.save()
        self.review_stop = {"verdict": "STOP", "summary": "Blocking in-scope defect",
                            "plan_markdown": "", "findings": [REVIEW_FINDING]}
        self.mitigation = (
            {"status": "OPERATOR_REQUIRED", "summary": "Indispensable policy decision", "resolution_prompt": ""}
            if defer else
            {"status": "MITIGATION_PROPOSED", "summary": "In-scope repair is authorized",
             "resolution_prompt": "Verify F1 and design the bounded correction."}
        )
        self.reviewer.execute.side_effect = lambda task: self.respond(task, self.review_stop)
        self.blocker.execute.side_effect = lambda task: self.respond(task, self.mitigation)

    @staticmethod
    def respond(task, value):
        if task.on_process_started:
            task.on_process_started(123)
        return value

    def reload_review_blocker(self):
        self.worker = self.new_worker(blocker=self.blocker)
        self.entry = self.worker.entry(PID)
        self.pr = self.worker.config["prs"][0]

    def finish_review_stop(self):
        with self.assertRaisesRegex(engine.OutcomeBlocked, "REVIEW_STOP:"):
            self.worker.advance(self.pr)
        record = self.entry["execution"]
        self.assertEqual("SUCCEEDED", record["status"])
        self.assertEqual("STOP", record["step_result"]["verdict"])
        return record

    def repeated_history(self, *, defer=True):
        self.enable_review_blocker(defer=defer)
        self.enterContext(patch("codegrinder.review_recurrence.worktree_snapshot", return_value=BASELINE))
        self.planner.execute.side_effect = lambda task: self.respond(task, self.planner.execute.return_value)
        original = {**REVIEW_FINDING, "id": "review-1:F2", "file": "<repository>",
                    "defect_class": "unexplained-gate-failure", "relationship": "new",
                    "relationship_evidence": "Original observation", "related_findings": []}
        for revision in (1, 2):
            self.worker._start_replan(PID, source="codex_review", summary="original", reviewed_head=HEAD,
                                      review_markdown=PLAN, review_findings=[{**original, "id": f"review-{revision}:F2"}])
        self.worker._start_replan(PID, source="deterministic_checks", findings=[{"id": "CHECK-0"}])
        prior = {**original, "id": "review-4:F1", "relationship": "incomplete_prior_fix",
                 "related_findings": ["review-1:review-1:F2", "review-2:review-2:F2"],
                 "relationship_evidence": "Earlier authority, placement, writer, R09 and listener failures remain UNKNOWN"}
        child = {**original, "id": "review-5:F1", "defect_class": "unbounded-diagnostic-child-wait",
                 "description": "Bound R09 child output and wait"}
        current = {**prior, "id": "review-5:F2", "related_findings": [*prior["related_findings"], "review-4:review-4:F1"]}
        for revision, findings in ((4, [prior]), (5, [child, current])):
            self.entry["stage"] = "REVIEW"
            self.entry.pop("review_observation", None)
            self.review_stop = {"verdict": "CHANGES_REQUIRED", "summary": "review issues",
                                "plan_markdown": PLAN, "findings": findings}
            self.worker.advance(self.pr)
            self.worker.advance(self.pr)
            self.assertEqual("REPLAN", self.entry["stage"])
            if revision == 4:
                self.worker.advance(self.pr)
                self.assertIn("CONVERGENCE REASSESSMENT REQUIRED", self.planner.execute.call_args.args[0].prompt)
                self.assertEqual("CODE_FIXUP", self.entry["stage"])
                self.blocker.execute.assert_not_called()
        self.disposition = ("5", "review-5:F2", HEAD, "Authority, placement, writer, R09 and listener rebind only")
        return self.entry["execution"]

    def recurring_handler(self, *, defer=True):
        source = self.repeated_history(defer=defer)
        self.reload_review_blocker()
        self.worker.advance(self.pr)
        self.assertEqual("BLOCKER", self.entry["stage"])
        self.assertEqual(["review-5:review-5:F2"], self.entry["active_blocker"]["recurring_findings"])
        self.worker.advance(self.pr)
        prompt = self.blocker.execute.call_args.args[0].prompt
        self.assertIn("review-4:review-4:F1", prompt)
        self.assertIn("Bound R09 child output and wait", prompt)
        self.assertIn("irretrievable evidence", prompt)
        self.reload_review_blocker()
        self.worker.advance(self.pr)
        self.assertEqual("STOPPED" if defer else "REPLAN", self.entry["stage"])
        self.assertEqual(5, self.entry["fixups"])
        self.assertEqual(source, json.loads(self.worker._attempt_path(PID, source["id"]).read_bytes()))
        self.assertEqual(1, self.blocker.execute.call_count)
        self.coder.execute.assert_not_called()

    def test_repeated_incomplete_repair_mitigation_requires_replan(self):
        self.recurring_handler(defer=False)
        self.worker.advance(self.pr)
        self.assertEqual("CODE_FIXUP", self.entry["stage"])
        self.assertEqual(5, self.entry["fixups"])
        self.assertIn(self.mitigation["resolution_prompt"], self.planner.execute.call_args.args[0].prompt)
        self.assertNotIn("accepted_head", self.entry)

    def test_recurring_deferral_and_disposition_survive_restart(self):
        from codegrinder import maintainer

        self.recurring_handler()
        self.assertEqual("RECURRING_REVIEW_OPERATOR_REQUIRED", recovery_guidance.entry_hint(PID, self.entry).code)
        self.assertFalse(self.worker.advance(self.pr))
        with engine.single_runner(self.state):
            for bad in (("5", "review-5:F1", HEAD, "wrong target"), ("5", "review-5:F2", "b" * 40, "stale"),
                        ("4", "review-4:F1", HEAD, "earlier finding"), (*self.disposition[:3], "   ")):
                with self.assertRaises(ValueError):
                    maintainer.admit(self.worker, PID, bad, None)
                self.assertEqual("STOPPED", self.entry["stage"])
                self.assertNotIn(maintainer.KEY, self.entry)
            maintainer.admit(self.worker, PID, self.disposition, None)
        self.reload_review_blocker()
        self.assertEqual("REPLAN", self.entry["stage"])
        self.worker.advance(self.pr)
        self.assertEqual("CODE_FIXUP", self.entry["stage"])
        prompt = self.planner.execute.call_args.args[0].prompt
        self.assertIn(self.disposition[3], prompt)
        self.assertIn("Bound R09 child output and wait", prompt)
        self.assertIn("DEFER HISTORICAL CAUSE ONLY", prompt)
        self.assertNotIn("active_blocker", self.entry)
        self.assertNotIn("accepted_head", self.entry)
        path, = (self.worker.artifact(PID) / "maintainer-decisions").glob("*.json")
        path.write_text("{}")
        with self.assertRaises(ValueError):
            maintainer.append_decisions(self.worker, PID, "", [])

    def test_disposition_recovers_interrupted_verify_and_preserves_independent_review(self):
        from codegrinder import maintainer

        self.repeated_history()
        # Old version had already entered coding. Preserve the unpublished candidate.
        self.entry["stage"] = "VERIFY"
        record = self.worker._begin_attempt(PID, "VERIFY")
        self.worker._capture_baseline(PID, self.wt)
        counts = dict(self.entry["step_attempt_counts"])
        self.reload_review_blocker()
        with engine.single_runner(self.state), patch.object(self.worker, "preflight"), \
                patch.object(self.worker, "reconcile_completed"), patch.object(self.worker, "process", return_value=0):
            self.assertEqual(0, self.worker.resume(pr_id=PID, disposition=self.disposition))
            self.assertEqual("VERIFY", self.entry["stage"])
            self.assertEqual("INTERRUPTED", self.entry["execution"]["status"])
            self.assertEqual(record["id"], self.entry["execution"]["id"])
            self.assertEqual(counts, self.entry["step_attempt_counts"])
            maintainer.admit(self.worker, PID, self.disposition, None)
            self.assertEqual(1, len(self.entry[maintainer.KEY]))
            with self.assertRaisesRegex(ValueError, "CONFLICT"):
                maintainer.admit(self.worker, PID, (*self.disposition[:3], "expand"), None)
        self.reload_review_blocker()
        self.entry["stage"] = "REVIEW"
        self.entry.pop("review_observation", None)
        self.review_stop["findings"] = [self.review_stop["findings"][0]]
        self.worker.advance(self.pr)
        prompt = self.reviewer.execute.call_args.args[0].prompt
        self.assertIn(self.disposition[3], prompt)
        self.assertIn("New evidence or recurrence reopens", prompt)
        self.assertEqual("CHANGES_REQUIRED", self.entry["review_observation"]["verdict"])
        self.assertNotIn("accepted_head", self.entry)

    def test_recurring_review_admission_revalidates_evidence_and_budget(self):
        self.repeated_history()
        with patch.dict(self.worker.attempt_limits, blocker=0), self.assertRaisesRegex(
                ValueError, "RECURRING_REVIEW_BUDGET_EXHAUSTED"):
            self.worker.advance(self.pr)
        self.assertEqual("REPLAN", self.entry["stage"])
        with patch.dict(self.entry["execution"], pending_replan={}), self.assertRaisesRegex(
                ValueError, "RECURRING_REVIEW_SOURCE_INVALID"):
            self.worker.advance(self.pr)
        self.worker.advance(self.pr)
        with patch.dict(self.entry["active_blocker"], recurring_findings=[]), self.assertRaisesRegex(
                ValueError, "RECURRING_REVIEW_SOURCE_INVALID"):
            self.worker.advance(self.pr)
        with patch("codegrinder.review_recurrence.worktree_snapshot", return_value={}), self.assertRaisesRegex(
                ValueError, "RECURRING_REVIEW_CHECKPOINT_CHANGED"):
            self.worker.advance(self.pr)
        self.blocker.execute.assert_not_called()

    def test_recurring_operator_can_supply_evidence_without_a_disposition(self):
        from codegrinder import maintainer

        self.recurring_handler()
        with engine.single_runner(self.state):
            with self.assertRaisesRegex(ValueError, "OPERATOR_INPUT_REQUIRED"):
                maintainer.admit(self.worker, PID, None, None)
            maintainer.admit(self.worker, PID, None, b"Inspect new socket ownership records.")
        self.reload_review_blocker()
        self.worker.advance(self.pr)
        prompt = self.planner.execute.call_args.args[0].prompt
        self.assertIn("Inspect new socket ownership records.", prompt)
        self.assertNotIn("DEFER HISTORICAL CAUSE ONLY", prompt)
        self.assertEqual("CODE_FIXUP", self.entry["stage"])

    def test_review_blocker_mitigation_requires_fresh_review_and_normal_replan(self):
        self.enable_review_blocker()
        source = self.finish_review_stop()
        original_audit = self.worker._attempt_path(PID, source["id"])
        original_bytes = original_audit.read_bytes()
        self.assertEqual("REVIEW_BLOCKER_PENDING", recovery_guidance.entry_hint(PID, self.entry).code)
        # Simulate interruption after the source review finished but before dispatch.
        self.reload_review_blocker()
        self.assertTrue(self.worker.advance(self.pr))
        self.assertEqual("BLOCKER", self.entry["stage"])
        self.assertTrue(self.worker.advance(self.pr))
        handler = self.entry["execution"]
        self.assertEqual("MITIGATION_PROPOSED", handler["step_result"]["verdict"])
        task = self.blocker.execute.call_args.args[0]
        self.assertIn(REVIEW_FINDING["description"], task.prompt)
        self.assertIn("SAME published HEAD", task.prompt)
        self.assertTrue((task.artifacts / "decision.json").is_file())
        self.assertEqual(1, self.entry["step_attempt_counts"]["review"])
        self.assertEqual(1, self.entry["step_attempt_counts"]["blocker"])
        self.assertEqual(0, self.entry["fixups"])
        self.assertEqual(0, self.check_calls)
        self.assertEqual([], self.cancel_calls)
        # Finalization and the fresh review each survive a restart.
        self.reload_review_blocker()
        self.assertTrue(self.worker.advance(self.pr))
        self.assertEqual("REVIEW", self.entry["stage"])
        self.assertNotIn("accepted_head", self.entry)
        self.reload_review_blocker()
        changed = {"verdict": "CHANGES_REQUIRED", "summary": "Repair F1", "plan_markdown": PLAN,
                   "findings": [REVIEW_FINDING]}
        self.reviewer.execute.side_effect = lambda task: self.respond(task, changed)
        self.assertTrue(self.worker.advance(self.pr))
        self.assertEqual("WAIT_CI", self.entry["stage"])
        self.assertNotIn("active_blocker", self.entry)
        self.assertIn(self.mitigation["resolution_prompt"], self.reviewer.execute.call_args.args[0].prompt)
        self.assertIn(REVIEW_FINDING["description"], self.reviewer.execute.call_args.args[0].prompt)
        self.assertEqual(0, self.check_calls)
        self.assertTrue(self.worker.advance(self.pr))
        self.assertEqual("REPLAN", self.entry["stage"])
        self.assertEqual(1, self.entry["fixups"])
        self.assertEqual(2, self.entry["step_attempt_counts"]["review"])
        self.assertEqual(original_bytes, original_audit.read_bytes())
        self.assertNotIn("accepted_head", self.entry)
        self.coder.execute.assert_not_called()
        self.planner.execute.assert_not_called()

    def test_review_blocker_deferral_retains_operator_ci_resume(self):
        self.enable_review_blocker(defer=True)
        self.assertEqual(2, self.worker.process(follow=False))
        self.assertEqual("STOPPED", self.entry["stage"])
        self.assertEqual("OPERATOR_REQUIRED", self.entry["last_step_result"]["verdict"])
        self.assertTrue(hosted_ci.resume_candidate(self.entry))
        self.assertEqual("ci", recovery_guidance.entry_hint(PID, self.entry).action)
        self.assertEqual(0, self.check_calls)
        self.assertEqual([], self.cancel_calls)
        source_id = self.entry["active_blocker"]["source_attempt_id"]
        source_audit = self.worker._attempt_path(PID, source_id)
        source_bytes = source_audit.read_bytes()
        handler_audit = self.worker._attempt_path(PID, self.entry["execution"]["id"])
        handler_bytes = handler_audit.read_bytes()
        self.assertFalse(self.entry.get("accepted_head"))
        hosted_ci.admit_resume(self.worker, PID)
        self.assertEqual("WAIT_CI", self.entry["stage"])
        self.reload_review_blocker()
        self.bucket = "pass"
        self.assertTrue(self.worker.advance(self.pr))
        self.assertEqual("REVIEW", self.entry["stage"])
        self.assertNotIn("active_blocker", self.entry)
        self.assertNotIn("accepted_head", self.entry)
        self.assertEqual(source_bytes, source_audit.read_bytes())
        self.assertEqual(handler_bytes, handler_audit.read_bytes())
        self.assertEqual(1, self.entry["step_attempt_counts"]["review"])
        self.assertEqual(1, self.entry["step_attempt_counts"]["blocker"])

    def test_review_blocker_repeated_stop_same_head_defers(self):
        self.enable_review_blocker()
        self.assertEqual(2, self.worker.process(follow=False))
        self.assertEqual("STOPPED", self.entry["stage"])
        self.assertEqual("STOP", self.entry["last_step_result"]["verdict"])
        self.assertEqual(2, self.reviewer.execute.call_count)
        self.assertEqual(1, self.blocker.execute.call_count)
        self.assertTrue(hosted_ci.resume_candidate(self.entry))
        self.assertEqual(0, self.check_calls)
        self.assertEqual([], self.cancel_calls)
        self.coder.execute.assert_not_called()

    def test_review_blocker_refuses_tampered_stop_response(self):
        self.enable_review_blocker()
        source = self.finish_review_stop()
        path = self.worker.artifact(PID) / "review-attempts" / source["id"] / "response.json"
        path.write_text("tampered response")
        self.assertFalse(blocker_handler.schedule(self.worker, PID, source["review_stop"]))
        self.assertEqual("REVIEW", self.entry["stage"])
        self.blocker.execute.assert_not_called()
        self.assertTrue(self.worker.advance(self.pr))
        self.assertEqual("STOPPED", self.entry["stage"])

    def test_review_blocker_requires_unchanged_candidate_and_budget(self):
        self.enable_review_blocker()
        source = self.finish_review_stop()
        with patch("codegrinder.blocker_handler.worktree_snapshot", return_value={**BASELINE, "dirty": True}):
            self.assertFalse(blocker_handler.schedule(self.worker, PID, source["review_stop"]))
        self.worker.attempt_limits["review"] = 1
        self.assertFalse(blocker_handler.schedule(self.worker, PID, source["review_stop"]))
        self.blocker.execute.assert_not_called()

    def test_review_stop_recovery_does_not_repeat_completed_reviewer(self):
        self.enable_review_blocker()
        with patch.object(self.worker, "_finish_attempt", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.worker.advance(self.pr)
        self.assertEqual("RUNNING", self.entry["execution"]["status"])
        self.reload_review_blocker()
        self.worker.recover_interrupted()
        self.assertEqual("SUCCEEDED", self.entry["execution"]["status"])
        self.assertEqual("STOP", self.entry["execution"]["step_result"]["verdict"])
        self.assertTrue(self.worker.advance(self.pr))
        self.assertEqual("BLOCKER", self.entry["stage"])
        self.reviewer.execute.assert_called_once()

    def test_review_blocker_refuses_tampered_deferred_decision(self):
        self.enable_review_blocker(defer=True)
        self.assertEqual(2, self.worker.process(follow=False))
        path = self.blocker.execute.call_args.args[0].artifacts / "decision.json"
        path.write_text("tampered decision")
        before = self.worker.state_file.read_bytes()
        with self.assertRaisesRegex(ValueError, "PROMPT_ARTIFACT_DIGEST_MISMATCH"):
            hosted_ci.admit_resume(self.worker, PID)
        self.assertEqual(before, self.worker.state_file.read_bytes())
        self.assertEqual("STOPPED", self.entry["stage"])

    def exhaust_step(self, step, stage):
        # Seed individually journaled historical admissions; no model call is
        # required to test recovery of the next budget-denied operation.
        for _ in range(self.worker.attempt_limits[step]):
            self.entry["stage"] = stage
            self.worker._begin_attempt(PID, stage)
            self.worker._admit_agent_attempt(PID, step)
            self.worker._record_step_result(PID, stage=stage, outcome="POSITIVE", verdict="READY" if step == "plan" else "PASS")
            self.worker._finish_attempt(PID, "SUCCEEDED")

    def reload_after_budget_increase(self, step):
        # Simulate a previous release's existing exact TOML definition pin,
        # then pass only the changed max_attempts to the new constructor.
        old = {"steps": {key: {"max_attempts": value} for key, value in self.worker.attempt_limits.items()}}
        old_definition = definition_sha256(old)
        self.worker.state.update(configuration_sha256=old_definition,
                                 configuration_definition_sha256=old_definition)
        self.worker.save()
        limits = {**self.worker.attempt_limits, step: self.worker.attempt_limits[step] + 1}
        new = {"steps": {key: {"max_attempts": value} for key, value in limits.items()}}
        digest = definition_sha256(new)
        again = engine.DefaultOrchestrator(
            WorkflowContext(self.repo, self.roadmap, self.state, self.guide,
                            configuration_sha256=digest, configuration_definition_sha256=digest,
                            configuration_definition_data=new, attempt_limits=limits),
            planner=self.planner, coder=self.coder, reviewer=self.reviewer,
        )
        self.addCleanup(again.logs.close)
        self.enterContext(patch.object(again, "_review_coding_report", return_value="pinned coding report"))
        self.assertEqual(limits, again.state["attempt_limits"])
        self.assertEqual(self.worker.attempt_limits, again.state["attempt_limit_history"][-1]["from"])
        return again

    def test_exhausted_replan_retains_both_review_and_ci_and_resumes_without_repeating(self):
        self.exhaust_step("plan", "PLAN")
        self.start_review("CHANGES_REQUIRED")
        self.prepare_partial_failure()
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(2, self.worker.process(follow=False))
        self.assertEqual("BLOCKED", self.entry["stage"])
        self.assertEqual(0, self.entry["fixups"])
        self.assertEqual({"plan": 3, "code": 0, "review": 1}, self.entry["step_attempt_counts"])
        self.assertIn("steps.plan.max_attempts = 4 (or higher)", err.getvalue())
        self.assertIn("Recommended command: grind run --pr PR-001", err.getvalue())
        record = self.entry["execution"]
        self.assertEqual("REVIEW_REJECTED", record["step_result"]["verdict"])
        self.assertEqual("feedback-1.json", record["pending_replan"]["name"])
        old = self.worker._attempt_path(PID, record["id"])
        old_bytes = old.read_bytes()
        checks_before = self.check_calls
        again = self.reload_after_budget_increase("plan")
        with patch.object(budget_recovery, "worktree_snapshot", return_value=BASELINE):
            self.assertTrue(budget_recovery.admit(again, PID))
        self.assertEqual("REPLAN", again.entry(PID)["stage"])
        self.assertEqual(1, again.entry(PID)["fixups"])
        self.assertEqual(1, self.reviewer.execute.call_count)
        self.assertEqual([42], self.cancel_calls)
        self.assertEqual(checks_before, self.check_calls)
        feedback = again._load_feedback(PID, 1, role="current_feedback")
        self.assertEqual(PLAN + "\n", feedback["plan_markdown"])
        self.assertEqual([REVIEW_FINDING], feedback["review_findings"])
        self.assertIn("unresolved import", str(feedback["findings"]))
        operational_log = "\n".join(p.read_text() for p in (self.state / "logs" / PID).glob("*.log"))
        self.assertIn("Found 1 issue to fix:", operational_log)
        self.assertIn("Found 1 CI issue to fix:", operational_log)
        self.assertEqual(old_bytes, old.read_bytes())
        self.assertTrue(again.advance(again.config["prs"][0]))
        self.assertEqual("CODE_FIXUP", again.entry(PID)["stage"])
        self.assertEqual(4, again.entry(PID)["step_attempt_counts"]["plan"])
        self.assertIn("unresolved import", self.planner.execute.call_args.args[0].prompt)
        self.assertEqual(old_bytes, old.read_bytes())

    def test_legacy_review_budget_stop_recovers_pinned_plan_without_new_review(self):
        self.exhaust_step("plan", "PLAN")
        self.entry["stage"] = "REVIEW"
        rec = self.worker._begin_attempt(PID, "REVIEW")
        item = persist_prompt(self.worker._input_dir(PID), attempt_id=rec["id"], pr_id=PID,
                              stage="REVIEW", phase="review-0", adapter=self.reviewer.identity(),
                              prompt="Legacy independent review", sources=[], baseline=BASELINE)
        self.worker._update_attempt(PID, baseline=BASELINE, worktree=str(self.wt),
                                    prompt_provenance_version=1, prompt_input=asdict(item))
        self.worker._admit_agent_attempt(PID, "review")
        self.worker._update_attempt(PID, launch_state="LAUNCHED",
                                    process={"pid": 123, "boot_id": "test", "start_ticks": "1"})
        self.worker._persist_handoff(PID, "review-plan-1.md", (PLAN + "\n").encode())
        self.worker._record_step_result(PID, stage="REVIEW", outcome="NEGATIVE", verdict="CHANGES_REQUIRED")
        self.worker._finish_attempt(PID, "SUCCEEDED")
        self.worker.stop(PID, "MAX_ATTEMPTS_REACHED: PR=PR-001 step=plan used=3 limit=3", blocked=True)
        old = self.worker._attempt_path(PID, rec["id"])
        before = old.read_bytes()
        again = self.reload_after_budget_increase("plan")
        path = again.artifact(PID) / "review-plan-1.md"
        plan_bytes = path.read_bytes()
        with (patch.object(budget_recovery, "worktree_snapshot", return_value=BASELINE),
              patch.object(budget_recovery, "process_status", return_value="EXITED")):
            path.write_text("tampered")
            with self.assertRaisesRegex(ValueError, "PROMPT_ARTIFACT_DIGEST_MISMATCH"):
                budget_recovery.admit(again, PID)
            self.assertEqual("BLOCKED", again.entry(PID)["stage"])
            path.write_bytes(plan_bytes)
            self.assertTrue(budget_recovery.admit(again, PID))
        self.assertEqual("REPLAN", again.entry(PID)["stage"])
        recovered = again._load_feedback(PID, 1, role="current_feedback")
        self.assertEqual(PLAN + "\n", recovered["plan_markdown"])
        self.assertNotIn("review_findings", recovered)
        self.reviewer.execute.assert_not_called()
        self.assertEqual(before, old.read_bytes())

    def test_never_launched_review_retry_rechecks_saved_worktree_after_restart(self):
        self.exhaust_step("review", "REVIEW")
        self.entry["stage"] = "REVIEW"
        self.worker.save()
        self.assertEqual(2, self.worker.process(follow=False))
        self.assertEqual("BLOCKED", self.entry["stage"])
        self.reviewer.execute.assert_not_called()
        self.assertEqual("MAX_ATTEMPTS_REACHED", self.entry["last_step_result"]["verdict"])
        again = self.reload_after_budget_increase("review")
        with patch.object(budget_recovery, "worktree_snapshot", return_value=BASELINE):
            self.assertTrue(budget_recovery.admit(again, PID))
        self.assertEqual("REVIEW", again.entry(PID)["stage"])
        self.assertEqual(3, again.entry(PID)["step_attempt_counts"]["review"])
        with patch.object(budget_recovery, "worktree_snapshot", return_value={**BASELINE, "dirty": True}):
            with self.assertRaisesRegex(ValueError, "BUDGET_RECOVERY_WORKTREE_CHANGED"):
                again.advance(again.config["prs"][0])
        self.reviewer.execute.assert_not_called()
        with patch.object(budget_recovery, "worktree_snapshot", return_value=BASELINE):
            self.assertTrue(again.advance(again.config["prs"][0]))
        self.assertEqual(4, again.entry(PID)["step_attempt_counts"]["review"])
        self.assertEqual(1, self.reviewer.execute.call_count)

    def test_exhausted_correction_hint_names_all_needed_limits_and_full_command(self):
        self.exhaust_step("plan", "PLAN")
        self.exhaust_step("review", "REVIEW")
        # A completed old reviewer with a negative verdict is enough for the
        # advisory hint; live recovery still requires the full journal proof.
        rec = self.entry["execution"]
        rec["step_result"].update(functional_outcome="NEGATIVE", verdict="CHANGES_REQUIRED")
        self.worker.stop(PID, "MAX_ATTEMPTS_REACHED: PR=PR-001 step=plan used=3 limit=3", blocked=True)
        hint = recovery_guidance.entry_hint(PID, self.entry, attempt_limits=self.worker.attempt_limits)
        self.assertEqual("budget", hint.action)
        self.assertIn("steps.plan.max_attempts = 4", hint.message)
        self.assertIn("steps.review.max_attempts = 4", hint.message)
        self.assertEqual("grind run --pr PR-001 --conf 'custom config.toml' --merge-mode auto",
                         hint.command(("--conf", "custom config.toml", "--merge-mode", "auto")))

    def test_not_yet_reported_checks_are_pending(self):
        with patch.object(engine, "run", return_value=subprocess.CompletedProcess(
                [], 1, "", "no checks reported on the 'prflow/PR-001' branch\n")):
            self.assertFalse(self.worker.advance(self.pr))
        self.assertEqual("CI_PENDING", self.entry["last_step_result"]["verdict"])
        self.reviewer.execute.assert_not_called()

    def duplicate_checks(self, first="pass", second="pass"):
        """Model push and pull_request jobs for exactly the same publication."""
        statuses = {
            "pass": ("completed", "success"), "fail": ("completed", "failure"),
            "pending": ("in_progress", None), "cancel": ("completed", "cancelled"),
            "skipping": ("completed", "skipped"),
        }
        rows = []
        for run_id, job_id, event, bucket in ((42, 10, "pull_request", first), (43, 20, "push", second)):
            status, conclusion = statuses[bucket]
            link = f"https://{REPO}/actions/runs/{run_id}/job/{job_id}"
            scope = self.scoped_run(run_id, status=status)
            scope.update(event=event, run_attempt=1, workflow_id=51, conclusion=conclusion)
            self.api_details[run_id] = scope
            self.jobs_by_attempt[(run_id, 1)] = [{
                "id": job_id, "run_id": run_id, "run_attempt": 1, "head_sha": HEAD,
                "name": self.required, "status": status, "conclusion": conclusion, "html_url": link,
            }]
            rows.append({"name": self.required, "bucket": bucket, "link": link})
        return rows

    def duplicate_command(self, rows, cmd, cwd, **kwargs):
        if cmd[:3] == ["gh", "pr", "checks"]:
            return completed(cmd, list(reversed(rows)))
        if cmd[:3] == ["gh", "pr", "view"]:
            return completed(cmd, {"state": "OPEN", "headRefOid": HEAD, "baseRefName": "main",
                                   "autoMergeRequest": None, "number": 157, "url": URL,
                                   "headRefName": self.branch, "isCrossRepository": False})
        return self.run_command(cmd, cwd, **kwargs)

    def test_duplicate_jobs_all_pass_qualify_and_merge_gate_rechecks_all(self):
        self.start_review()
        original_review = self.entry["review_observation"]["attempt_id"]
        rows = self.duplicate_checks()
        with patch.object(engine, "run", side_effect=lambda *a, **kw: self.duplicate_command(rows, *a, **kw)):
            self.assertTrue(self.worker.advance(self.pr))
        self.assertEqual("WAIT_MERGE", self.entry["stage"])
        self.assertEqual(rows, self.entry["hosted_ci"]["checks"])
        self.assertEqual(HEAD, self.entry["accepted_head"])
        self.assertEqual(original_review, self.entry["review_observation"]["attempt_id"])
        parallel_review.require_merge_qualification(self.worker, PID)
        self.worker.merge_policy = engine.resolve_merge_policy("auto")
        for other in ("fail", "cancel", "skipping", "pending"):
            for pair in (("pass", other), (other, "pass")):
                with self.subTest(pair=pair):
                    rows = self.duplicate_checks(*pair)
                    with patch.object(engine, "run", side_effect=lambda *a, **kw: self.duplicate_command(rows, *a, **kw)) as run:
                        if other == "pending":
                            self.assertFalse(self.worker.wait_merge(self.pr, self.wt))
                        else:
                            with self.assertRaisesRegex(engine.OutcomeBlocked, "REQUIRED_CI_FAILED"):
                                self.worker.wait_merge(self.pr, self.wt)
                        self.assertFalse(any(call.args[0][:3] == ["gh", "pr", "merge"] for call in run.call_args_list))
        self.assertEqual(1, self.reviewer.execute.call_count)
        self.planner.execute.assert_not_called()
        self.coder.execute.assert_not_called()

    def test_duplicate_pending_and_nonqualifying_cannot_pass_wait_ci(self):
        self.start_review()
        rows = self.duplicate_checks("pass", "pending")
        with patch.object(engine, "run", side_effect=lambda *a, **kw: self.duplicate_command(rows, *a, **kw)):
            self.assertFalse(self.worker.advance(self.pr))
        self.assertEqual("CI_PENDING", self.entry["last_step_result"]["verdict"])
        self.assertNotIn("accepted_head", self.entry)
        rows = self.duplicate_checks("pass", "cancel")
        with patch.object(engine, "run", side_effect=lambda *a, **kw: self.duplicate_command(rows, *a, **kw)):
            self.assertEqual(2, self.worker.process(follow=False))
        self.assertEqual("CI_OPERATOR_REQUIRED", self.entry["last_step_result"]["verdict"])
        self.assertNotIn("accepted_head", self.entry)
        self.assertEqual([], self.rerun_calls, "a push run is never a PR-owned rerun target")
        self.assertEqual([], self.cancel_calls)
        self.assertEqual(1, self.reviewer.execute.call_count)

    def test_duplicate_failure_preserves_actionable_diagnostics(self):
        self.start_review()
        rows = self.duplicate_checks("fail", "pass")
        with patch.object(engine, "run", side_effect=lambda *a, **kw: self.duplicate_command(rows, *a, **kw)):
            self.assertTrue(self.worker.advance(self.pr))
        self.assertEqual("REPLAN", self.entry["stage"])
        self.assertEqual("CI_FAILED", self.entry["last_step_result"]["verdict"])
        self.assertNotIn("accepted_head", self.entry)
        feedback = self.worker._load_feedback(PID, 1, role="current_feedback")
        self.assertTrue(any(f["classification"] == "NEGATIVE" for f in feedback["findings"]))
        self.assertEqual(1, self.reviewer.execute.call_count)

    def test_duplicate_identity_refuses_unverified_metadata(self):
        for label in ("head", "repo", "branch", "name", "job_head", "attempt", "status", "missing_job",
                      "workflow", "link", "truncated", "unavailable", "event", "pr"):
            with self.subTest(label=label):
                rows = self.duplicate_checks()
                info, jobs = self.api_details[43], self.jobs_by_attempt[(43, 1)]
                if label == "head":
                    info["head_sha"] = "b" * 40
                elif label == "repo":
                    info["head_repository"] = {"id": 2, "full_name": "other/project"}
                elif label == "branch":
                    info["head_branch"] = "other"
                elif label == "name":
                    jobs[0]["name"] = "other"
                elif label == "job_head":
                    jobs[0]["head_sha"] = "b" * 40
                elif label == "attempt":
                    info["run_attempt"] = 2
                elif label == "status":
                    jobs[0]["conclusion"] = "failure"
                elif label == "missing_job":
                    jobs.clear()
                elif label == "workflow":
                    info["workflow_id"] = None
                elif label == "link":
                    rows[1]["link"] = rows[1]["link"].replace(REPO, "github.com/other/project")
                elif label == "truncated":
                    jobs.extend([{**jobs[0], "id": n} for n in range(100, 201)])
                elif label == "unavailable":
                    self.api_details.pop(43)
                elif label == "event":
                    info["event"] = "workflow_dispatch"
                else:
                    info["pull_requests"][0]["number"] = 999
                with self.assertRaisesRegex(ValueError, "CI_CHECK_IDENTITY_UNVERIFIED"):
                    hosted_ci.verify_duplicate_rows(self.worker, PID, self.wt, REPO, HEAD, rows)

    def test_legacy_ambiguous_stop_resume_preserves_passing_review_and_attempt(self):
        self.start_review()
        review = self.entry["review_observation"]["attempt_id"]
        # Reproduce the precise legacy ValueError via the old polling path.
        with patch.object(hosted_ci, "_query", side_effect=ValueError("CI_CHECK_NAME_AMBIGUOUS")):
            self.assertEqual(2, self.worker.process(follow=False))
        record = self.entry["execution"]
        self.assertEqual("ValueError: CI_CHECK_NAME_AMBIGUOUS", self.entry["stopped_reason"])
        self.assertEqual("CI_CHECK_NAME_AMBIGUOUS", record["reason_code"])
        self.assertEqual("PROTOCOL", record["step_result"]["failure_category"])
        path = self.worker._attempt_path(PID, record["id"])
        before = path.read_bytes()
        budgets = dict(self.entry["step_attempt_counts"])
        hint = recovery_guidance.entry_hint(PID, self.entry)
        self.assertEqual("CI_CHECK_NAME_AMBIGUOUS", hint.code)
        self.assertEqual("grind resume --pr PR-001 --ci", hint.command())
        hosted_ci.admit_resume(self.worker, PID)
        again = self.new_worker()
        self.assertEqual("run", recovery_guidance.entry_hint(PID, again.entry(PID)).action)
        again.recover_interrupted()
        rows = self.duplicate_checks()
        with patch.object(engine, "run", side_effect=lambda *a, **kw: self.duplicate_command(rows, *a, **kw)):
            self.assertTrue(again.advance(again.config["prs"][0]))
        self.assertEqual("WAIT_MERGE", again.entry(PID)["stage"])
        self.assertEqual(HEAD, again.entry(PID)["accepted_head"])
        self.assertEqual(review, again.entry(PID)["review_observation"]["attempt_id"])
        self.assertEqual(budgets, again.entry(PID)["step_attempt_counts"])
        self.assertEqual(before, path.read_bytes())
        self.assertEqual(1, self.reviewer.execute.call_count)
        self.planner.execute.assert_not_called()
        self.coder.execute.assert_not_called()

    def prepare_merge(self):
        from codegrinder import merge_execution

        self.start_review()
        self.bucket = "pass"
        self.assertTrue(self.worker.advance(self.pr))
        self.assertEqual("WAIT_MERGE", self.entry["stage"])
        self.worker.merge_policy = engine.resolve_merge_policy("auto")
        self.merge_info = {
            "state": "OPEN", "headRefOid": HEAD, "baseRefName": "main",
            "number": 157, "url": URL, "headRefName": self.branch, "isCrossRepository": False,
            "autoMergeRequest": None, "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN", "isDraft": False,
        }
        self.merge_settings = {
            "full_name": REPO.split("/", 1)[1], "allow_squash_merge": True, "allow_auto_merge": False,
        }
        self.merge_calls = []
        self.merge_effect = "merged"
        self.merge_rc = 0
        self.enterContext(patch.object(merge_execution, "worktree_snapshot", return_value=BASELINE))
        self.enterContext(patch.object(merge_execution.time, "sleep"))
        self.enterContext(patch.object(engine, "run", side_effect=self.merge_command))

    def merge_command(self, cmd, cwd, **kwargs):
        if cmd[:3] == ["gh", "pr", "view"]:
            self.assertIn(REPO, cmd)
            return completed(cmd, self.merge_info)
        if cmd[:2] == ["gh", "api"] and cmd[-1] == "repos/" + REPO.split("/", 1)[1]:
            return completed(cmd, self.merge_settings)
        if cmd[:3] == ["gh", "pr", "merge"]:
            self.assertIn(REPO, cmd)
            self.assertEqual(HEAD, cmd[cmd.index("--match-head-commit") + 1])
            self.assertIn("--squash", cmd)
            self.assertNotIn("--admin", cmd)
            record = json.loads(self.worker.state_file.read_text())["prs"][PID]["execution"]
            self.assertEqual({
                "repository": REPO, "number": 157, "head": HEAD,
                "method": "auto" if "--auto" in cmd else "direct",
            }, record["merge_intent"])
            self.merge_calls.append(cmd)
            if self.merge_effect == "merged":
                self.merge_info.update(state="MERGED", mergedAt="2026-12-10T11:30:00Z",
                                       mergeCommit={"oid": "b" * 40})
            elif self.merge_effect == "auto":
                self.merge_info["autoMergeRequest"] = {"enabledAt": "2026-12-10T11:30:00Z"}
            return completed(cmd, {}, self.merge_rc)
        return self.run_command(cmd, cwd, **kwargs)

    def test_direct_merge_does_not_require_github_auto_merge(self):
        self.prepare_merge()
        self.assertTrue(self.worker.advance(self.pr))
        self.assertEqual("DONE", self.entry["stage"])
        self.assertEqual("b" * 40, self.entry["merge_commit"])
        self.assertEqual(1, len(self.merge_calls))
        self.assertNotIn("--auto", self.merge_calls[0])
        self.assertEqual(1, self.entry["step_attempt_counts"]["review"])
        self.assertEqual(0, self.entry["step_attempt_counts"]["code"])

    def test_wait_for_repository_requirements_and_optional_auto_merge(self):
        self.prepare_merge()
        self.merge_info["mergeStateStatus"] = "BLOCKED"
        self.assertFalse(self.worker.advance(self.pr))
        self.assertEqual("WAIT_MERGE", self.entry["stage"])
        self.assertEqual([], self.merge_calls)
        self.merge_settings["allow_auto_merge"] = True
        self.merge_effect = "auto"
        self.assertFalse(self.worker.advance(self.pr))
        self.assertIn("--auto", self.merge_calls[0])
        self.assertTrue(self.entry["merge_requested"])
        self.assertFalse(self.worker.advance(self.pr))
        self.assertEqual(1, len(self.merge_calls))
        self.worker.merge_policy = engine.resolve_merge_policy("manual")
        self.assertFalse(self.worker.advance(self.pr))
        self.assertEqual(1, len(self.merge_calls))

    def test_legacy_auto_merge_stop_recovers_same_qualified_head(self):
        self.prepare_merge()
        aid = self.entry["review_observation"]["attempt_id"]
        counts = dict(self.entry["step_attempt_counts"])
        with patch.object(self.worker, "wait_merge", side_effect=engine.StopWorkflow(
                "COMMAND_FAILED(1): gh pr; stderr=GraphQL: "
                "Auto merge is not allowed for this repository (enablePullRequestAutoMerge)")):
            self.assertEqual(2, self.worker.process(follow=False))
        old = self.worker._attempt_path(PID, self.entry["execution"]["id"])
        before = old.read_bytes()
        self.assertEqual("MERGE_RECONCILIATION_PENDING", recovery_guidance.entry_hint(PID, self.entry).code)
        again = self.new_worker()
        again.merge_policy = engine.resolve_merge_policy("auto")
        again.recover_interrupted()
        self.assertEqual("WAIT_MERGE", again.entry(PID)["stage"])
        # Crash after admission but before allocating the next attempt.
        again = self.new_worker()
        again.merge_policy = engine.resolve_merge_policy("auto")
        again.recover_interrupted()
        self.assertTrue(again.advance(again.config["prs"][0]))
        self.assertEqual("DONE", again.entry(PID)["stage"])
        self.assertEqual(counts, again.entry(PID)["step_attempt_counts"])
        self.assertEqual(aid, again.entry(PID)["review_observation"]["attempt_id"])
        self.assertEqual(before, old.read_bytes())
        self.assertEqual(1, len(self.merge_calls))
        self.reviewer.execute.assert_called_once()
        self.planner.execute.assert_not_called()
        self.coder.execute.assert_not_called()

    def test_failed_merge_that_took_effect_is_not_retried(self):
        self.prepare_merge()
        self.merge_rc = 1
        self.assertTrue(self.worker.advance(self.pr))
        self.assertEqual("DONE", self.entry["stage"])
        self.assertEqual(1, len(self.merge_calls))

    def test_unconfirmed_merge_response_recovers_without_repeating_observed_merge(self):
        self.prepare_merge()
        self.merge_effect = None
        self.assertEqual(2, self.worker.process(follow=False))
        self.assertEqual("STOPPED", self.entry["stage"])
        self.assertEqual("MERGE_REQUEST_UNCONFIRMED", self.entry["execution"]["reason_code"])
        self.assertEqual(1, len(self.merge_calls))
        self.merge_info.update(state="MERGED", mergedAt="2026-12-10T11:30:00Z",
                               mergeCommit={"oid": "b" * 40})
        again = self.new_worker()
        again.merge_policy = engine.resolve_merge_policy("auto")
        again.recover_interrupted()
        self.assertTrue(again.advance(again.config["prs"][0]))
        self.assertEqual("DONE", again.entry(PID)["stage"])
        self.assertEqual(1, len(self.merge_calls))

    def test_unconfirmed_merge_refuses_changed_head_and_invalid_receipt(self):
        self.prepare_merge()
        self.merge_effect = None
        self.merge_rc = 1
        self.assertEqual(2, self.worker.process(follow=False))
        self.assertEqual("MERGE_REQUEST_FAILED", self.entry["execution"]["reason_code"])
        self.merge_info["headRefOid"] = "c" * 40
        again = self.new_worker()
        with self.assertRaisesRegex(engine.StopWorkflow, "PR_HEAD_CHANGED_AFTER_REVIEW"):
            again.recover_interrupted()
        self.merge_info["headRefOid"] = HEAD
        again.entry(PID)["hosted_ci"]["head"] = "c" * 40
        again.save()
        with self.assertRaisesRegex(ValueError, "CI_PASS_EVIDENCE_INVALID"):
            again.recover_interrupted()
        self.assertEqual(1, len(self.merge_calls))

    def test_merge_recovery_metadata_outage_preserves_failed_checkpoint(self):
        self.prepare_merge()
        self.merge_effect = None
        self.assertEqual(2, self.worker.process(follow=False))
        before = self.worker._attempt_path(PID, self.entry["execution"]["id"]).read_bytes()
        again = self.new_worker()
        with patch.object(engine.merge_execution, "_read_json", side_effect=engine.StepExecutionError(
                "MERGE_STATUS_UNAVAILABLE", "ENVIRONMENT", "GitHub unavailable")):
            with self.assertRaisesRegex(engine.StopWorkflow, "MERGE_STATUS_UNAVAILABLE"):
                again.recover_interrupted()
        self.assertEqual("STOPPED", again.entry(PID)["stage"])
        self.assertEqual(before, again._attempt_path(PID, self.entry["execution"]["id"]).read_bytes())
        self.assertEqual(1, len(self.merge_calls))

    def test_squash_disabled_recovery_and_unknown_mergeability(self):
        self.prepare_merge()
        self.merge_info.update(mergeable="UNKNOWN", mergeStateStatus="UNKNOWN")
        self.assertFalse(self.worker.advance(self.pr))
        self.assertEqual([], self.merge_calls)
        self.merge_info.update(mergeable="MERGEABLE", mergeStateStatus="CLEAN")
        self.merge_settings["allow_squash_merge"] = False
        self.assertEqual(2, self.worker.process(follow=False))
        self.assertEqual("MERGE_SQUASH_DISABLED", self.entry["execution"]["reason_code"])
        self.assertEqual([], self.merge_calls)
        self.merge_settings["allow_squash_merge"] = True
        again = self.new_worker()
        again.merge_policy = engine.resolve_merge_policy("auto")
        again.recover_interrupted()
        self.assertTrue(again.advance(again.config["prs"][0]))
        self.assertEqual("DONE", again.entry(PID)["stage"])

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
