"""Operator-facing recovery hints; never authorize an actual recovery here."""
from __future__ import annotations

import contextlib
import io
import shlex
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from codegrinder import cli, engine, recovery_guidance as guidance
from codegrinder.interfaces import WorkflowContext

PID = "PR-001"
SAMPLE = Path(__file__).resolve().parents[1] / "examples" / "roadmap.v2.md"


def stopped(stage, verdict, reason, *, status="SUCCEEDED", step=None):
    result = {"stage": stage, "step": step or stage.lower(), "attempt_id": PID + "-00000001",
              "execution_status": "SUCCEEDED", "functional_outcome": "BLOCKED", "verdict": verdict}
    return {"stage": "STOPPED", "stopped_reason": reason,
            "execution": {"stage": stage, "status": status, "step_result": result},
            "last_step_result": result}


def running(stage="CODE", **fields):
    return {"stage": stage, "execution": {"stage": stage, "status": "RUNNING", **fields}}


def failed(stage, code, *, current="STOPPED"):
    return {"stage": current, "stopped_reason": code,
            "execution": {"stage": stage, "status": "FAILED", "reason_code": code}}


class TestRecoveryHint(unittest.TestCase):
    def assert_action(self, entry, action, code=None):
        hint = guidance.entry_hint(PID, entry)
        self.assertEqual(action, hint.action, hint)
        if code:
            self.assertEqual(code, hint.code)
        return hint

    def test_resume_modes_and_command_quoting(self):
        plan = stopped("PLAN", "BLOCKED", "PLANNING_BLOCKED: private")
        hint = self.assert_action(plan, "plan", "PLANNING_BLOCKED")
        self.assertEqual("grind resume --pr PR-001 --prompt-file correction.md", hint.command())
        self.assertIn("create correction.md", hint.message)
        amendment = guidance.roadmap_amendment_hint(hint)
        self.assertEqual("grind resume --pr PR-001 --conf custom.toml", amendment.command(("--conf", "custom.toml")))
        self.assertEqual("ROADMAP_AMENDMENT_PENDING", amendment.code)
        self.assertNotIn("private", "\n".join(hint.lines()))
        blocker = stopped("BLOCKER", "OPERATOR_REQUIRED", "PLANNING_BLOCKED: private")
        blocker["active_blocker"] = {}
        self.assert_action(blocker, "plan")
        for stage, reason, verdict, expected in (
            ("REVIEW", "REVIEW_STOP: private", "STOP", "REVIEW_STOP"),
            ("WAIT_CI", "CI_OPERATOR_REQUIRED: cancelled", "CI_OPERATOR_REQUIRED", "CI_OPERATOR_REQUIRED"),
        ):
            with self.subTest(stage=stage):
                hint = self.assert_action(stopped(stage, verdict, reason), "ci", expected)
                self.assertEqual("grind resume --pr PR-001 --ci --conf 'my config.toml'",
                                 hint.command(("--conf", "my config.toml")))
        wait_failure = failed("WAIT_CI", "CI_STATUS_UNAVAILABLE")
        wait_failure["stopped_reason"] = "StepExecutionError: CI_STATUS_UNAVAILABLE: unavailable"
        self.assert_action(wait_failure, "ci", "CI_STATUS_UNAVAILABLE")
        wait_failure["stage"] = "WAIT_CI"
        wait_failure["execution"]["id"] = PID + "-00000001"
        wait_failure["history"] = [
            {"from": "WAIT_CI", "to": "STOPPED", "reason": wait_failure["stopped_reason"]},
            {"from": "STOPPED", "to": "WAIT_CI", "reason": "OPERATOR_RESUME_CI: " + PID + "-00000001"},
        ]
        self.assert_action(wait_failure, "run", "RECOVERY_ADMITTED")
        for code in ("CI_CHECK_NAME_AMBIGUOUS", "CI_CHECK_IDENTITY_UNVERIFIED"):
            legacy = failed("WAIT_CI", code)
            legacy["stopped_reason"] = "ValueError: " + code
            hint = self.assert_action(legacy, "ci", code)
            self.assertEqual("grind resume --pr PR-001 --ci", hint.command())


    def parse_command_line(self, lines, prefix):
        line = next(line for line in lines if line.startswith(prefix))
        tokens = shlex.split(line[len(prefix):].strip())
        self.assertEqual("grind", tokens[0], tokens)
        return tokens[1:]

    def test_generated_hints_accept_their_own_options_and_filter_fixtures_for_inspect(self):
        options = (
            "--conf", "my config.toml",
            "--roadmap", "road maps/road map.md",
            "--guide", "guides/my guide.md",
            "--merge-mode", "auto",
            "--fixtures", "rustfs,etcd",
        )
        inspect_tokens = [
            "explain", "-c", "state", "-d",
            "--conf", "my config.toml",
            "--roadmap", "road maps/road map.md",
            "--guide", "guides/my guide.md",
            "--merge-mode", "auto",
        ]

        # Runnable advice keeps the canonical fixture selection and parses.
        run_hint = guidance.entry_hint(PID, {"stage": "WAIT_MERGE"})
        self.assertEqual("grind run " + shlex.join(options), run_hint.command(options))
        run_lines = run_hint.lines(options)
        run_tokens = self.parse_command_line(run_lines, "  Recommended command:")
        self.assertEqual("grind run " + shlex.join(options), "grind " + shlex.join(run_tokens))
        run_args = cli.parser().parse_args(run_tokens)
        self.assertEqual("run", run_args.command)
        self.assertEqual(Path("my config.toml"), run_args.run_conf)
        self.assertEqual(Path("road maps/road map.md"), run_args.roadmap)
        self.assertEqual(Path("guides/my guide.md"), run_args.guide)
        self.assertEqual("auto", run_args.merge_mode)
        self.assertEqual("rustfs,etcd", run_args.fixtures)
        inspect_tokens_from_run = self.parse_command_line(run_lines, "  Inspect:")
        self.assertEqual(inspect_tokens, inspect_tokens_from_run)
        inspect_args = cli.parser().parse_args(inspect_tokens_from_run)
        self.assertEqual("explain", inspect_args.command)
        self.assertEqual(["state"], inspect_args.category)
        self.assertTrue(inspect_args.details)
        self.assertEqual(Path("my config.toml"), inspect_args.explain_conf)
        self.assertEqual(Path("road maps/road map.md"), inspect_args.roadmap)
        self.assertEqual(Path("guides/my guide.md"), inspect_args.guide)
        self.assertEqual("auto", inspect_args.merge_mode)
        self.assertNotIn("--fixtures", inspect_tokens_from_run)
        self.assertNotIn("rustfs,etcd", inspect_tokens_from_run)

        plan_hint = guidance.entry_hint(PID, stopped("PLAN", "BLOCKED", "PLANNING_BLOCKED: private"))
        plan_tokens = self.parse_command_line(plan_hint.lines(options), "  Recommended command:")
        plan_args = cli.parser().parse_args(plan_tokens)
        self.assertEqual(("resume", PID, "rustfs,etcd"),
                         (plan_args.command, plan_args.pr, plan_args.fixtures))
        self.assertEqual(Path("correction.md"), plan_args.prompt_file)
        self.assertEqual(inspect_tokens, self.parse_command_line(plan_hint.lines(options), "  Inspect:"))

        ci_hint = guidance.entry_hint(PID, stopped("REVIEW", "STOP", "REVIEW_STOP: pending"))
        ci_tokens = self.parse_command_line(ci_hint.lines(options), "  Recommended command:")
        ci_args = cli.parser().parse_args(ci_tokens)
        self.assertEqual("resume", ci_args.command)
        self.assertTrue(ci_args.ci)
        self.assertEqual("rustfs,etcd", ci_args.fixtures)
        self.assertEqual(inspect_tokens, self.parse_command_line(ci_hint.lines(options), "  Inspect:"))

        # Diagnose keeps only its own supported overrides, and still parses with fixtures supplied.
        coding_entry = {
            "stage": "STOPPED",
            "stopped_reason": "CodexCodingError: CODEX_CODING_TURN_FAILED",
            "execution": {"stage": "CODE", "status": "FAILED",
                          "reason_code": "CODEX_CODING_TURN_FAILED"},
        }
        coding_hint = self.assert_action(coding_entry, "coding", "CODING_OPERATOR_CORRECTION_REQUIRED")
        coding_lines = coding_hint.lines(options)
        diagnose_tokens = self.parse_command_line(coding_lines, "  Diagnose failed coding:")
        diagnose_args = cli.parser().parse_args(diagnose_tokens)
        self.assertEqual("diagnose", diagnose_args.command)
        self.assertEqual(PID, diagnose_args.pr)
        self.assertEqual(Path("my config.toml"), diagnose_args.diagnose_conf)
        self.assertEqual(Path("road maps/road map.md"), diagnose_args.roadmap)
        self.assertFalse(hasattr(diagnose_args, "guide"))
        self.assertFalse(hasattr(diagnose_args, "merge_mode"))
        self.assertNotIn("--fixtures", diagnose_tokens)
        self.assertNotIn("--guide", diagnose_tokens)
        self.assertNotIn("--merge-mode", diagnose_tokens)
        self.assertEqual(inspect_tokens, self.parse_command_line(coding_lines, "  Inspect:"))

        # Plain, manual and wait hints still emit parseable or absent commands as appropriate.
        plain = self.parse_command_line(
            guidance.entry_hint(PID, {"stage": "WAIT_MERGE"}).lines(), "  Inspect:")
        self.assertEqual(["explain", "-c", "state", "-d"], plain)
        self.assertEqual("explain", cli.parser().parse_args(plain).command)
        manual_hint = guidance.manual("BLOCKED", "Resolve the block.", PID)
        manual_lines = manual_hint.lines(options)
        self.assertFalse(any(line.startswith("  Recommended command:") for line in manual_lines))
        self.assertEqual(inspect_tokens, self.parse_command_line(manual_lines, "  Inspect:"))
        wait_hint = guidance.entry_hint(PID, running(process={"pid": 123}))
        with patch.object(guidance, "process_status", return_value="ACTIVE"):
            wait_hint = guidance.entry_hint(PID, running(process={"pid": 123}))
        wait_lines = wait_hint.lines(options)
        self.assertFalse(any(line.startswith("  Recommended command:") for line in wait_lines))
        self.assertEqual(inspect_tokens, self.parse_command_line(wait_lines, "  Inspect:"))

    def test_verify_operator_selection_and_pending_hint(self):
        for code in ("VERIFY_CHECK_UNCLASSIFIED", "VERIFY_ENVIRONMENT_FAILURE"):
            with self.subTest(code=code):
                entry = failed("VERIFY", code)
                self.assert_action(entry, "run", "VERIFY_RETRY_PENDING")
                with self.assertRaisesRegex(ValueError, "RESUME_SELECTION_NONE"):
                    guidance.infer_resume_pr({"prs": {PID: entry}})
                failure = {"index": 5, "exit_code": 2, "reason": code}
                entry["execution"]["verify_failure"] = failure
                self.assertEqual(PID, guidance.infer_resume_pr({"prs": {PID: entry}}))
                hint = self.assert_action(entry, "run", "VERIFY_RETRY_PENDING")
                self.assertIn("grind resume --prompt-file correction.md", hint.message)
                self.assertEqual("grind run --conf local.toml", hint.command(("--conf", "local.toml")))
                failure["exit_code"] = 127
                with self.assertRaisesRegex(ValueError, "RESUME_SELECTION_NONE"):
                    guidance.infer_resume_pr({"prs": {PID: entry}})
                self.assertNotIn("grind resume --prompt-file", guidance.entry_hint(PID, entry).message)
                entry.update(stage="REPLAN", pending_verify_correction={"revision": 1})
                self.assert_action(entry, "run", "VERIFY_CORRECTION_ADMITTED")

    def test_infer_resume_pr_selects_unique_candidate_without_authorizing_it(self):
        plan = stopped("PLAN", "BLOCKED", "PLANNING_BLOCKED: missing scope", step="plan")
        replan = stopped("REPLAN", "BLOCKED", "PLANNING_BLOCKED: correction", step="plan")
        blocker = stopped("BLOCKER", "OPERATOR_REQUIRED", "PLANNING_BLOCKED: scope")
        blocker["active_blocker"] = {}
        review = stopped("REVIEW", "STOP", "REVIEW_STOP: pending")
        for entry in (plan, replan, blocker):
            state = {"prs": {PID: entry, "OLD-001": {"stage": "DONE"},
                             "OLD-002": {**plan, "superseded_by": PID}}}
            self.assertEqual(PID, guidance.infer_resume_pr(state))
            with self.assertRaisesRegex(ValueError, "RESUME_SELECTION_MODE_MISMATCH"):
                guidance.infer_resume_pr(state, ci=True)
        state = {"prs": {PID: review}}
        self.assertEqual(PID, guidance.infer_resume_pr(state, ci=True))
        with self.assertRaisesRegex(ValueError, "RESUME_SELECTION_MODE_MISMATCH"):
            guidance.infer_resume_pr(state)
        for ci in (False, True):
            with self.assertRaisesRegex(ValueError, "RESUME_SELECTION_AMBIGUOUS"):
                guidance.infer_resume_pr({"prs": {PID: plan, "PR-002": review}}, ci=ci)
            for state in (None, {"prs": {}}, {"prs": {PID: {"stage": "PLAN"}}},
                          {"prs": {PID: running()}}):
                with self.assertRaisesRegex(ValueError, "RESUME_SELECTION_NONE"):
                    guidance.infer_resume_pr(state, ci=ci)
        for state in ({"prs": []}, {"prs": {"invalid id": plan}}, {"prs": {PID: []}}):
            with self.assertRaisesRegex(ValueError, "RESUME_SELECTION_STATE_INVALID"):
                guidance.infer_resume_pr(state)

    def test_interruption_and_process_identity(self):
        self.assert_action(running(), "run", "RECOVERY_PENDING")
        self.assert_action(running(launch_state="LAUNCHING"), "manual", "RECOVERY_BLOCKED")
        self.assert_action(running(recovery={"decision": "MANUAL_REQUIRED"}), "manual", "RECOVERY_BLOCKED")
        for observation, action in (("ACTIVE", "wait"), ("UNKNOWN", "manual"), ("EXITED", "run")):
            with self.subTest(observation=observation):
                entry = running(process={"pid": 123})
                with patch.object(guidance, "process_status", return_value=observation):
                    hint = self.assert_action(entry, action)
                    if action != "run":
                        self.assertIsNone(hint.command())
        self.assert_action({"stage": "WAIT_MERGE"}, "run", "WAIT_MERGE")
        self.assert_action({"stage": "WAIT_CI", "execution": {"stage": "PUBLISH", "status": "SUCCEEDED"}},
                           "run", "WAIT_CI")
        self.assert_action({"stage": "PLAN"}, "run", "READY_TO_RUN")
        self.assert_action({"stage": "CODE", "execution": {"stage": "PLAN", "status": "SUCCEEDED"}},
                           "run", "CHECKPOINT_PENDING")

    def test_retry_candidates_and_manual_refusals(self):
        for stage, code, label in (
            ("CODE", "ADAPTER_PREFLIGHT_FAILED", "PREFLIGHT_RETRY_PENDING"),
            ("VERIFY", "VERIFY_CHECK_UNCLASSIFIED", "VERIFY_RETRY_PENDING"),
            ("PUBLISH", "PUBLISH_CONFIRMATION_TIMEOUT", "PUBLISH_RECONCILIATION_PENDING"),
        ):
            self.assert_action(failed(stage, code), "run", label)
        entry = failed("PUBLISH", "PUBLISH_CONFIRMATION_TIMEOUT", current="WAIT_CI")
        entry["execution"]["id"] = PID + "-00000002"
        entry["published_head"] = "a" * 40
        entry["publication_reconciliation"] = {"attempt_id": PID + "-00000002", "head": entry["published_head"]}
        self.assert_action(entry, "run", "RECOVERY_ADMITTED")
        for entry, code in (
            ({"stage": "BLOCKED", "blocked_reason": "MAX_ATTEMPTS_REACHED: budget"}, "ATTEMPT_BUDGET_EXHAUSTED"),
            ({"stage": "BLOCKED"}, "BLOCKED"),
            ({"stage": "FIXUP"}, "LEGACY_CHECKPOINT_UNSAFE"),
            ({"stage": "CODE"}, "LEGACY_CHECKPOINT_UNSAFE"),
            ({"stage": "CODE", "execution": {"stage": "CODE", "status": "SUCCEEDED"}}, "RECOVERY_BLOCKED"),
            ({"stage": "PLAN", "execution": {"stage": "PLAN", "status": "SUPERSEDED"}}, "INVALID_ATTEMPT"),
            (running(stage="STOPPED"), "RECOVERY_BLOCKED"),
            ({"stage": "DONE"}, "MERGE_UNVERIFIED"),
            ({"stage": "STOPPED", "stopped_reason": "REQUIRED_CI_FAILED: late failure"}, "REQUIRED_CI_FAILED"),
            (failed("CODE", "COMMAND_FAILED", current="CODE"), "RECOVERY_BLOCKED"),
            ({"stage": "INVALID"}, "INVALID_STAGE"),
            ({"stage": []}, "INVALID_STAGE"),
            ({"stage": "CODE", "execution": "invalid"}, "INVALID_ATTEMPT"),
            ({"stage": "CODE", "execution": {"status": []}}, "INVALID_ATTEMPT"),
            ({"stage": "PLAN", "last_step_result": {"invalid": True}}, "INVALID_STEP_RESULT"),
            ({"stage": "PLAN", "last_step_result": "invalid"}, "INVALID_STEP_RESULT"),
        ):
            with self.subTest(code=code):
                hint = self.assert_action(entry, "manual", code)
                self.assertIsNone(hint.command())
                self.assertIn("No automatic execution command", "\n".join(hint.lines()))
        self.assertEqual("INVALID_PR_ID", guidance.entry_hint("x; bad", {}).code)
        self.assert_action({"stage": "STOPPED", "superseded_by": {"pr_id": "PR-002"}}, "none", "SUPERSEDED")
        self.assert_action({"stage": "DONE", "merged_at": "now", "merge_commit": "sha"}, "none", "COMPLETED")

    def test_workflow_priority_auth_holds_and_completed(self):
        prs = [{"id": PID}, {"id": "PR-002"}]
        self.assertEqual(PID, guidance.workflow_hint(None, prs).pid)
        self.assertEqual("run", guidance.workflow_hint(None).action)
        self.assertEqual("INVALID_STATE", guidance.workflow_hint({"prs": []}).code)
        self.assertEqual("INVALID_STATE", guidance.workflow_hint({"prs": {"OTHER": {}}}, prs).code)
        done = {"stage": "DONE", "merged_at": "now", "merge_commit": "sha"}
        stopped_review = stopped("REVIEW", "STOP", "REVIEW_STOP: pending")
        state = {"prs": {PID: done, "PR-002": stopped_review}}
        hint = guidance.workflow_hint(state, prs, requested_pr=PID)
        self.assertEqual("PR-002", hint.pid)
        self.assertEqual("ci", hint.action)
        state["authentication_suspension"] = {"target": "codex"}
        hint = guidance.workflow_hint(state, prs)
        self.assertEqual("AUTHENTICATION_SUSPENDED", hint.code)
        self.assertIn("grind auth check", hint.message)
        self.assertEqual("ci", hint.action)
        self.assertEqual("ROADMAP_HOLD", guidance.workflow_hint({"prs": {}}, [{"id": PID, "status": "BLOCKED"}]).code)
        self.assertEqual("MERGE_UNVERIFIED", guidance.workflow_hint({"prs": {}}, [{"id": PID, "status": "DONE"}]).code)
        self.assertEqual("MULTIPLE_CHECKPOINTS", guidance.workflow_hint({"prs": {PID: running(), "PR-002": stopped_review}},
                                                                       prs).code)
        self.assertEqual("ROADMAP_COMPLETE", guidance.workflow_hint({"prs": {PID: done}}, [{"id": PID}]).code)
        self.assertEqual("run", guidance.workflow_hint({"prs": {PID: {"stage": "PLAN"}}},
                                                      prs, requested_pr=PID).action)

    def test_rejected_command_does_not_offer_same_unsafe_recovery(self):
        run_hint = self.assert_action(running(), "run")
        ci_hint = self.assert_action(stopped("REVIEW", "STOP", "REVIEW_STOP: pending"), "ci")
        self.assertEqual("run", guidance.rejected_command(run_hint, "CI_RESUME_NOT_ELIGIBLE", "ci").action)
        self.assertEqual("ci", guidance.rejected_command(ci_hint, "RESUME_NOT_BLOCKED_PLANNING", "plan").action)
        self.assertEqual("manual", guidance.rejected_command(ci_hint, "CI_RESUME_AUDIT_MISMATCH", "ci").action)
        self.assertIn("Another PR", guidance.rejected_command(run_hint, "CI_RESUME_OTHER_PR_ACTIVE", "ci").message)
        self.assertEqual("wait", guidance.rejected_command(run_hint, "ANOTHER_RUNNER_ACTIVE", "run").action)
        self.assertEqual("manual", guidance.rejected_command(run_hint, "CONFIG_DUPLICATE", "run").action)
        self.assertEqual("manual", guidance.rejected_command(run_hint, "GUIDE_CHANGED", "run").action)
        self.assertEqual("manual", guidance.rejected_command(run_hint, "RECOVERY_AUDIT_MISMATCH", "run").action)
        self.assertEqual("run", guidance.rejected_command(run_hint, "RECOVERY_REQUIRED", "run").action)
        self.assertEqual("run", guidance.rejected_command(run_hint, "FORCE_REQUIRES_PR", "run").action)
        self.assertEqual("run", guidance.rejected_command(run_hint, "ADAPTER_PREFLIGHT_FAILED", "run").action)
        self.assertEqual(ci_hint, guidance.rejected_command(ci_hint, "OPERATOR_RESUME_REQUIRED", "run"))
        self.assertEqual("manual", guidance.rejected_command(run_hint, "UNKNOWN_FAILURE", "run").action)


class TestExecutionRecoveryFeedback(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        (self.repo / ".git").mkdir()
        self.guide = self.repo / "guide.md"
        self.guide.write_text("Guide")
        self.state = self.root / "state"
        self.worker = engine.DefaultOrchestrator(
            WorkflowContext(self.repo, SAMPLE, self.state, self.guide, recovery_cli_options=("--merge-mode", "auto")))
        self.addCleanup(self.worker.logs.close)

    def save_entry(self, entry):
        self.worker.state["prs"][PID] = entry
        self.worker.save()

    def test_run_on_deliberate_stop_identifies_exact_resume_without_preflight(self):
        for entry, expected in (
            (stopped("PLAN", "BLOCKED", "PLANNING_BLOCKED: private"),
             "grind resume --pr PR-001 --prompt-file correction.md --merge-mode auto"),
            (stopped("REVIEW", "STOP", "REVIEW_STOP: pending"),
             "grind resume --pr PR-001 --ci --merge-mode auto"),
        ):
            with self.subTest(expected=expected):
                self.save_entry(entry)
                with (patch.object(self.worker, "preflight") as preflight,
                      contextlib.redirect_stderr(io.StringIO()) as err):
                    self.assertEqual(2, self.worker.run())
                    preflight.assert_not_called()
                self.assertIn("OPERATOR_RESUME_REQUIRED", err.getvalue())
                self.assertIn("Recommended command: " + expected, err.getvalue())

    def test_explicit_run_selection_and_wrong_resume_modes(self):
        self.save_entry(stopped("REVIEW", "STOP", "REVIEW_STOP: pending"))
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(2, self.worker.run(pr_id=PID))
        self.assertIn("Recommended command: grind resume --pr PR-001 --ci", err.getvalue())
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(2, self.worker.resume(pr_id=PID, prompt=b"wrong mode"))
        self.assertIn("does not match the saved checkpoint", err.getvalue())
        self.assertIn("Recommended command: grind resume --pr PR-001 --ci", err.getvalue())
        self.save_entry({"stage": "WAIT_MERGE"})
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(2, self.worker.resume_ci(pr_id=PID))
        self.assertIn("does not match the saved checkpoint", err.getvalue())
        self.assertIn("Recommended command: grind run --merge-mode auto", err.getvalue())

    def test_new_and_existing_stop_print_hint(self):
        entry = stopped("REVIEW", "STOP", "REVIEW_STOP: pending")
        entry.update(stage="REVIEW", history=[])
        self.save_entry(entry)
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.worker.stop(PID, "REVIEW_STOP: pending", blocked=True)
        self.assertIn("Recommended command: grind resume --pr PR-001 --ci", err.getvalue())
        with contextlib.redirect_stderr(io.StringIO()) as err, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(2, self.worker.process())
        self.assertIn("Recommended command: grind resume --pr PR-001 --ci", err.getvalue())

    def test_cli_ctrl_c_after_resume_admission_suggests_run(self):
        self.save_entry({"stage": "WAIT_CI", "execution": {"stage": "REVIEW", "status": "SUCCEEDED"}})
        with (patch.object(cli, "_repo_root", return_value=self.repo),
              patch.object(cli, "state_directory", return_value=self.state),
              patch.object(cli, "DefaultOrchestrator") as controller,
              contextlib.redirect_stderr(io.StringIO()) as err):
            controller.return_value.resume_ci.side_effect = KeyboardInterrupt
            code = cli.main(["resume", "--pr", PID, "--ci", "-r", str(SAMPLE), "-g", str(self.guide)])
        self.assertEqual(130, code)
        self.assertIn("INTERRUPTED:", err.getvalue())
        self.assertIn("Recommended command: grind run --roadmap", err.getvalue())
        self.assertNotIn("Recommended command: grind resume", err.getvalue())

    def test_cli_ctrl_c_before_resume_admission_keeps_resume_hint(self):
        self.save_entry(stopped("REVIEW", "STOP", "REVIEW_STOP: pending"))
        before = (self.state / "state.json").read_bytes()
        with (patch.object(cli, "_repo_root", return_value=self.repo),
              patch.object(cli, "state_directory", return_value=self.state),
              patch.object(cli, "DefaultOrchestrator") as controller,
              contextlib.redirect_stderr(io.StringIO()) as err):
            controller.return_value.resume_ci.side_effect = KeyboardInterrupt
            code = cli.main(["resume", "--pr", PID, "--ci", "-r", str(SAMPLE), "-g", str(self.guide)])
        self.assertEqual(130, code)
        self.assertIn("Recommended command: grind resume --pr PR-001 --ci", err.getvalue())
        self.assertEqual(before, (self.state / "state.json").read_bytes())

    def test_cli_lock_refusal_never_recommends_another_runner(self):
        self.save_entry({"stage": "WAIT_MERGE"})
        with (patch.object(cli, "_repo_root", return_value=self.repo),
              patch.object(cli, "state_directory", return_value=self.state),
              patch.object(cli, "single_runner", side_effect=engine.StopWorkflow("ANOTHER_RUNNER_ACTIVE")),
              contextlib.redirect_stderr(io.StringIO()) as err):
            code = cli.main(["run", "-r", str(SAMPLE), "-g", str(self.guide)])
        self.assertEqual(2, code)
        self.assertIn("Wait for the existing runner", err.getvalue())
        self.assertNotIn("Recommended command:", err.getvalue())


if __name__ == "__main__":
    unittest.main()
