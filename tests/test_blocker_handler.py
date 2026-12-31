"""Blocked planning -> independent mitigation or deliberate operator deferral."""
from __future__ import annotations

import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from codegrinder import blocker_handler as handler, engine, operator_resume, recovery_guidance
from codegrinder.config import ConfigurationError, load_config
from codegrinder.interfaces import CodingResult, PreflightResult
from codegrinder.coding_reports import persist_report, report_path
from codegrinder import check_artifacts, verification_recovery, verification_prompts
from codegrinder.prompt_artifacts import PromptArtifactError

SAMPLE = Path(__file__).resolve().parents[1] / "examples" / "roadmap.v2.md"
PID = "PR-001"
HEAD = "a" * 40
BASELINE = {"head": HEAD, "dirty": False, "fingerprint": "unchanged", "path_count": 0}
BLOCK = "Provider rejected the required conditional policy."
PLAN = "## Scope\n" + "Detailed implementation and qualification. " * 16 + (
    "\n## Steps\n## Tests\n## Decision Matrix\n## Stop Conditions"
)
MITIGATION = {"status": "MITIGATION_PROPOSED", "summary": "A supported exact conditional policy exists.",
              "resolution_prompt": "Qualify the stricter condition without relaxing any tests."}
DEFER = {"status": "OPERATOR_REQUIRED", "summary": "No verified compatible policy; choose a supported provider.",
         "resolution_prompt": ""}


class TestBlockerConfiguration(unittest.TestCase):
    def test_inheritance_includes_effective_plan_routes_and_budget(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "grind.toml").write_text(
                '[steps.plan]\nmodel="custom-model"\nreasoning_effort="medium"\nmax_attempts=4\n'
                '[[steps.plan.overrides]]\nfrom_attempt=2\nadapter="codex"\n'
                'model="escalated-model"\nreasoning_effort="xhigh"\n'
            )
            conf = load_config(cwd=root)
            self.assertTrue(conf.blocker_inherited)
            self.assertEqual(conf.plan, conf.blocker)
            self.assertEqual(4, conf.attempt_limits["blocker"])
            self.assertEqual(conf.attempt_routes["plan"], conf.attempt_routes["blocker"])
            self.assertIsNot(conf.attempt_routes["plan"], conf.attempt_routes["blocker"])
            self.assertEqual(conf.blocker, conf.blocker_adapter().identity())

    def test_explicit_override_inherits_scalar_defaults_not_route_list(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "grind.toml").write_text(
                '[steps.plan]\nmodel="planner-model"\nmax_attempts=4\n'
                '[[steps.plan.overrides]]\nfrom_attempt=2\nadapter="codex"\n'
                'model="escalated-model"\nreasoning_effort="xhigh"\n'
                '[steps.blocker]\nreasoning_effort="xhigh"\nmax_attempts=2\n'
            )
            conf = load_config(cwd=root)
            self.assertFalse(conf.blocker_inherited)
            self.assertEqual("planner-model", conf.blocker["model"])
            self.assertEqual("xhigh", conf.blocker["reasoning_effort"])
            self.assertEqual(2, conf.attempt_limits["blocker"])
            self.assertEqual([], conf.attempt_routes["blocker"]["overrides"])
            for invalid in ('adapter="pi"', 'max_attempts=0', 'provider="vendor"', 'reasoning_effort="max"'):
                (root / "grind.toml").write_text("[steps.blocker]\n" + invalid + "\n")
                with self.subTest(invalid=invalid), self.assertRaises(ConfigurationError):
                    load_config(cwd=root)

    def test_invalid_structured_decisions(self):
        for invalid in (
            None, {}, {**MITIGATION, "status": "READY"}, {**MITIGATION, "resolution_prompt": ""},
            {**DEFER, "resolution_prompt": "Do it anyway"}, {**DEFER, "summary": " "},
            {**DEFER, "extra": True}, {**DEFER, "summary": "\0"},
            {**DEFER, "summary": "x" * (handler.MAX_DECISION_BYTES + 1)},
        ):
            with self.subTest(status=type(invalid).__name__), self.assertRaisesRegex(ValueError, "BLOCKER_RESPONSE_INVALID"):
                handler.validate_decision(invalid)


class TestBlockerWorkflow(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.repo = root / "repo"
        self.repo.mkdir()
        (self.repo / ".git").mkdir()
        self.roadmap = root / "roadmap.md"
        self.roadmap.write_text(SAMPLE.read_text())
        self.guide = root / "guide.md"
        self.guide.write_text("Original guide and mandatory safety invariants")
        self.state = root / "state"
        self.planner, self.coder, self.reviewer, self.blocker = (Mock() for _ in range(4))
        for phase, adapter in (("plan", self.planner), ("code", self.coder),
                               ("review", self.reviewer), ("plan", self.blocker)):
            adapter.identity.return_value = {"adapter": "fake", "model": phase}
            adapter.preflight.return_value = PreflightResult.passed()
        self.blocker.execute.side_effect = self.propose
        self.planner.execute.side_effect = self.block_plan
        self.worker = self.new_worker()
        self.entry = self.worker.entry(PID)
        self.wt = self.worker.wt(PID)
        self.wt.mkdir(parents=True)
        (self.wt / ".git").write_text("gitdir: fake")
        for name, target, value in (
            ("source_process", "codegrinder.operator_resume.process_status", "EXITED"),
            ("handler_process", "codegrinder.blocker_handler.process_status", "EXITED"),
            ("recover_process", "codegrinder.recovery_runner.process_status", "EXITED"),
            ("source_snapshot", "codegrinder.operator_resume.worktree_snapshot", BASELINE),
            ("handler_snapshot", "codegrinder.blocker_handler.worktree_snapshot", BASELINE),
            ("recovery_snapshot", "codegrinder.recovery_runner.worktree_snapshot", BASELINE),
            ("baseline", "codegrinder.engine.worktree_snapshot", BASELINE),
            ("paths", "codegrinder.engine.modified_paths", set()),
            ("clean", "codegrinder.engine.require_clean", None),
            ("process_identity", "codegrinder.engine.process_identity", {"pid": 123, "boot_id": "test", "start_ticks": "1"}),
            ("remote", "codegrinder.publication.remote_head", None),
            ("repository", "codegrinder.publication.origin_repository", "github.com/test/project"),
            ("remote_pr", "codegrinder.publication.lookup_pr", None),
        ):
            setattr(self, name, self.enterContext(patch(target, return_value=value)))
        self.enterContext(patch.object(engine, "git", side_effect=self.git))
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.enterContext(contextlib.redirect_stderr(io.StringIO()))

    def new_worker(self, *, enabled=True, roadmap_resume_pr=None):
        worker = engine.DefaultOrchestrator(
            engine.WorkflowContext(self.repo, self.roadmap, self.state, self.guide,
                                   roadmap_resume_pr=roadmap_resume_pr),
            planner=self.planner, coder=self.coder, reviewer=self.reviewer,
            blocker=self.blocker if enabled else None,
        )
        self.addCleanup(worker.logs.close)
        return worker

    def git(self, cwd, *args, **kwargs):
        if args == ("branch", "--show-current"):
            return self.worker._branch(PID)
        if args == ("rev-parse", "HEAD"):
            return HEAD
        return ""

    def pr(self):
        return self.worker.config["prs"][0]

    def response(self, task, data):
        if task.on_process_started:
            task.on_process_started(123)
        return data

    def block_plan(self, task):
        return self.response(task, {"status": "BLOCKED", "blocker": BLOCK, "plan_markdown": ""})

    def ready_plan(self, task):
        return self.response(task, {"status": "READY", "blocker": "", "plan_markdown": PLAN})

    def propose(self, task):
        return self.response(task, MITIGATION)

    def defer(self, task):
        return self.response(task, DEFER)

    def prepare_blocked(self):
        with self.assertRaises(engine.PlanningBlocked) as exc:
            self.worker.advance(self.pr())
        source = self.entry["execution"].copy()
        self.assertEqual("SUCCEEDED", source["status"])
        self.assertEqual("BLOCKED", source["step_result"]["verdict"])
        self.assertTrue(handler.schedule(self.worker, PID, str(exc.exception)))
        self.assertEqual("BLOCKER", self.entry["stage"])
        return source

    def test_blocker_model_probe_timeout_recovers_without_new_plan_or_blocker_admission(self):
        from codegrinder import provider_backoff
        from codegrinder.coding_settings import BackoffSettings, PreflightSettings
        from dataclasses import replace

        self.worker.context = replace(
            self.worker.context,
            preflight_settings=PreflightSettings(240, BackoffSettings(
                initial_delay_seconds=2, max_delay_seconds=8, max_elapsed_seconds=30, jitter=False,
            )),
        )
        source = self.prepare_blocked()
        self.blocker.supports_preflight_backoff = True
        self.blocker.preflight.side_effect = [
            PreflightResult.failed("MODEL_PROBE_TIMEOUT"),
            PreflightResult.passed(), PreflightResult.passed(),
        ]
        self.blocker.execute.side_effect = self.defer
        clock = Mock()
        now = [1000.0]
        clock.time.side_effect = clock.monotonic.side_effect = lambda: now[0]
        def sleep(seconds):
            now[0] += seconds
        clock.sleep.side_effect = sleep
        audit = self.worker._attempt_path(PID, source["id"])
        original = audit.read_bytes()
        with patch.object(provider_backoff, "time", clock):
            self.assertEqual(2, self.worker.process())
        self.assertEqual(1, self.entry["step_attempt_counts"]["plan"])
        self.assertEqual(1, self.entry["step_attempt_counts"]["blocker"])
        self.blocker.execute.assert_called_once()
        clock.sleep.assert_called_once_with(2.0)
        self.assertEqual(original, audit.read_bytes())
        self.assertEqual(3, self.blocker.preflight.call_count)
        self.assertEqual(240, self.blocker.preflight.call_args.args[0].timeout_seconds)
        self.assertNotIn("provider_backoff", self.entry)

    def execute_handler(self):
        self.assertTrue(self.worker.advance(self.pr()))
        self.assertEqual("BLOCKER", self.entry["stage"])
        result = self.entry["execution"].copy()
        self.assertEqual("SUCCEEDED", result["status"])
        self.assertTrue(self.worker.advance(self.pr()))
        return result



    def prepare_no_change(self, adapter="codex", *, fail=True):
        self.planner.execute.side_effect = self.ready_plan
        self.worker.advance(self.pr())

        def code(task):
            path = report_path(task.artifacts, phase=task.phase,
                               fixup_number=task.fixup_number, attempt_id=task.attempt_id)
            digest = persist_report(path, "Missing directory. private-report")
            stream = path.with_suffix("").with_suffix(".stdout")
            if adapter == "codex":
                events = [
                    {"type": "item.started", "item": {"type": "command_execution", "id": "t"}},
                    {"type": "item.completed", "item": {"type": "command_execution", "id": "t",
                     "exit_code": 1, "status": "failed" if fail else "completed",
                     "aggregated_output": "private-output: No such file or directory"}},
                ]
            else:
                events = [
                    {"type": "tool_execution_start", "toolCallId": "t", "toolName": "write"},
                    {"type": "tool_execution_end", "toolCallId": "t", "toolName": "write", "isError": fail,
                     "result": {"content": [{"type": "text", "text": "private-output: ENOENT"}]}},
                ]
            stream.write_text("\n".join(map(json.dumps, events)))
            return CodingResult(task.pr_id, task.phase, adapter, "fake-model", "COMPLETED",
                                0, 0.0, len(events), 1, int(fail), None, str(stream), "", "", task.attempt_id,
                                str(path), digest)

        self.coder.execute.side_effect = code
        self.worker.advance(self.pr())
        return self.entry["execution"]

    def test_empty_diff_routes_current_failed_tool_to_blocker_without_operator(self):
        with engine.single_runner(self.state):
            coding = self.prepare_no_change()
            self.blocker.execute.side_effect = self.defer
            self.assertEqual(2, self.worker.process(once=True))
            self.blocker.execute.assert_called_once()
            prompt = self.blocker.execute.call_args.args[0].prompt
            for term in ("NO_CHANGE", "PATH_NOT_FOUND", "MISSING_DIRECTORY", coding["id"], "COMMAND"):
                self.assertIn(term, prompt)
            self.assertNotIn("private-output", prompt)
            self.assertNotIn("private-report", prompt)
            self.assertIn(coding["result"]["final_report_path"], prompt)
            self.assertIn("plan.md", prompt)
            self.assertTrue(handler.verify_deferred(self.entry))
            self.assertEqual("NO_CHANGE", self.entry["stopped_reason"])
            self.worker.recover_interrupted()
            self.assertEqual("STOPPED", self.entry["stage"])
            self.assertEqual("coding", recovery_guidance.entry_hint(PID, self.entry).action)
            handler.resume_verify(self.worker, PID, b"Fix missing directory.")
            self.assertEqual("REPLAN", self.entry["stage"])

    def test_empty_diff_restart_after_failed_verify_revalidates_pi_and_replans(self):
        with engine.single_runner(self.state):
            self.prepare_no_change("pi")
            with self.assertRaisesRegex(engine.StopWorkflow, "NO_CHANGE"):
                self.worker.advance(self.pr())
            verify = self.entry["execution"]
            self.assertNotIn("verify_failure", verify)
            self.assertEqual("FILE_CHANGE", verify["no_change"]["summary"]["failures"][0]["tool"])
            self.assertIsNone(verify["no_change"]["summary"]["failures"][0]["exit_code"])
            worker = self.new_worker()
            worker.recover_interrupted()
            self.assertEqual("BLOCKER", worker.entry(PID)["stage"])
            worker.advance(self.pr())
            worker.advance(self.pr())
            self.assertEqual("REPLAN", worker.entry(PID)["stage"])
            self.planner.execute.side_effect = lambda task: self.response(
                task, {"status": "READY", "plan_markdown": PLAN + "\nEnsure the parent directory exists."})
            worker.advance(self.pr())
            self.assertEqual("CODE_FIXUP", worker.entry(PID)["stage"])
            prompt = self.planner.execute.call_args.args[0].prompt
            self.assertIn("PATH_NOT_FOUND", prompt)
            self.assertNotIn("private-output", prompt)
            self.assertEqual(1, self.coder.execute.call_count)
            self.assertEqual(verify, json.loads(worker._attempt_path(PID, verify["id"]).read_bytes()))

    def test_empty_diff_successful_tool_retains_existing_stop(self):
        with engine.single_runner(self.state):
            self.prepare_no_change(fail=False)
            self.assertEqual(2, self.worker.process(once=True))
            self.assertEqual("NO_CHANGE", self.entry["execution"]["reason_code"])
            self.blocker.execute.assert_not_called()

    def test_empty_diff_changed_tool_stream_blocks_investigation(self):
        with engine.single_runner(self.state):
            coding = self.prepare_no_change()
            with self.assertRaisesRegex(engine.StopWorkflow, "NO_CHANGE"):
                self.worker.advance(self.pr())
            path = Path(coding["result"]["stdout_path"])
            before = path.read_bytes()
            path.write_bytes(before + b"\n")
            self.assertFalse(handler.schedule(self.worker, PID, "NO_CHANGE"))
            path.write_bytes(before)
            self.assertTrue(handler.schedule(self.worker, PID, "NO_CHANGE"))
            path.write_bytes(before + b"\n")
            with self.assertRaisesRegex(ValueError, "NO_CHANGE_EVIDENCE_INVALID"):
                self.worker.advance(self.pr())
            self.blocker.execute.assert_not_called()

    def test_empty_diff_repeat_guard_applies_after_fixup_with_another_failed_tool(self):
        with engine.single_runner(self.state):
            self.prepare_no_change()
            with self.assertRaisesRegex(engine.StopWorkflow, "NO_CHANGE"):
                self.worker.advance(self.pr())
            self.assertTrue(handler.schedule(self.worker, PID, "NO_CHANGE"))
            self.execute_handler()
            self.planner.execute.side_effect = lambda task: self.response(
                task, {"status": "READY", "plan_markdown": PLAN + "\nUse the correct target path."})
            self.worker.advance(self.pr())
            self.worker.advance(self.pr())
            coding = self.entry["execution"]
            self.assertEqual("CODE_FIXUP", coding["stage"])
            with self.assertRaisesRegex(engine.StopWorkflow, "NO_CHANGE"):
                self.worker.advance(self.pr())
            observation = self.entry["execution"]["no_change"]
            self.assertEqual(coding["id"], observation["summary"]["coding_attempt_id"])
            self.assertEqual(1, observation["revision"])
            self.assertFalse(handler.schedule(self.worker, PID, "NO_CHANGE"))
            self.blocker.execute.assert_called_once()

    def test_empty_diff_requires_matching_coding_evidence_and_budget(self):
        with engine.single_runner(self.state):
            coding = self.prepare_no_change()
            with self.assertRaisesRegex(engine.StopWorkflow, "NO_CHANGE"):
                self.worker.advance(self.pr())
            verify = self.entry["execution"]
            for changes in ({"fixture_ids": ["database"]}, {"verify_failure": {}}, {"no_change": None}):
                with patch.dict(verify, changes):
                    self.assertFalse(verification_recovery.blocker_source(verify))
            with patch.dict(self.worker.attempt_limits, blocker=0):
                self.assertFalse(handler.schedule(self.worker, PID, "NO_CHANGE"))
            with patch.dict(self.entry, latest_coding_attempt=PID + "-00000001"):
                self.assertFalse(handler.schedule(self.worker, PID, "NO_CHANGE"))
            with patch.dict(verify["no_change"]["summary"]["failures"][0], tool_signal="OTHER"):
                self.assertFalse(handler.schedule(self.worker, PID, "NO_CHANGE"))
            report = Path(coding["result"]["final_report_path"])
            report.write_text("different report")
            self.assertFalse(handler.schedule(self.worker, PID, "NO_CHANGE"))
            self.blocker.execute.assert_not_called()

    def prepare_verify_failure(self, *, environment=False):
        self.planner.execute.side_effect = self.ready_plan
        self.worker.advance(self.pr())

        def code(task):
            path = report_path(task.artifacts, phase=task.phase,
                               fixup_number=task.fixup_number, attempt_id=task.attempt_id)
            digest = persist_report(path, "Implemented candidate.")
            return CodingResult(task.pr_id, task.phase, "fake", "fake-model", "COMPLETED",
                                0, 0.0, 4, 1, 0, None, "", "", "", task.attempt_id,
                                str(path), digest)

        self.coder.execute.side_effect = code
        self.worker.advance(self.pr())
        self.paths.return_value = {"src/file.py"}

        def run(args, cwd, **kwargs):
            base = kwargs["output_base"]
            directory = Path(kwargs["env"][check_artifacts.ENV])
            self.assertEqual(check_artifacts.path_for(base), directory)
            self.assertEqual(0o700, directory.stat().st_mode & 0o777)
            base.with_suffix(".stdout").write_text("Ambiguous harness report")
            stderr = "Permission denied" if environment else ""
            base.with_suffix(".stderr").write_text(stderr)
            (directory / "sanitized.json").write_text('{"diagnosis":"unknown"}')
            return subprocess.CompletedProcess(args, 1, "Ambiguous harness report", stderr)

        reason = verification_recovery.ENVIRONMENT_CODE if environment else verification_recovery.CODE
        with patch.object(engine, "run", side_effect=run):
            with self.assertRaisesRegex(engine.StepExecutionError, reason):
                self.worker.advance(self.pr())
        source = self.entry["execution"].copy()
        self.assertEqual("FAILED", source["status"])
        self.assertEqual("VERIFY", self.entry["stage"])
        return source

    def test_saved_environment_resume_rejects_invalid_evidence_and_exhausted_budgets(self):
        reason = verification_recovery.ENVIRONMENT_CODE
        with engine.single_runner(self.state):
            source = self.prepare_verify_failure(environment=True)
            self.worker.stop(PID, reason)
            check = self.worker.artifact(PID) / f"verify-{source['id']}" / "check-0.json"
            saved = check.read_bytes()
            checkpoint = json.dumps(self.entry, sort_keys=True)

            def refused(step=None):
                worker = self.new_worker()
                if step:
                    worker.attempt_limits[step] = worker.entry(PID)["step_attempt_counts"][step]
                with patch.object(worker, "process") as process:
                    self.assertEqual(2, worker.resume(pr_id=PID))
                    process.assert_not_called()
                self.assertEqual(checkpoint, json.dumps(worker.entry(PID), sort_keys=True))

            for step in ("blocker", "plan", "code", "review"):
                with self.subTest(step=step):
                    refused(step)
            check.write_bytes(saved + b" ")
            refused()
            check.write_bytes(saved)
            with patch.dict(self.entry["history"][-1], reason="manual hold"):
                with self.assertRaisesRegex(operator_resume.ResumeError, "STOP_UNPROVEN"):
                    handler.schedule(self.worker, PID, reason, resume_verify=True)
            self.blocker.execute.assert_not_called()
            self.assertEqual(checkpoint, json.dumps(self.entry, sort_keys=True))

    def test_saved_environment_resume_restarts_at_blocker_and_rechecks_stop(self):
        with engine.single_runner(self.state):
            source = self.prepare_verify_failure(environment=True)
            self.worker.stop(PID, verification_recovery.ENVIRONMENT_CODE)
            with patch.object(self.worker, "process", side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    self.worker.resume(pr_id=PID)
            self.worker = self.new_worker()
            self.entry = self.worker.entry(PID)
            self.assertEqual("BLOCKER", self.entry["stage"])
            self.assertEqual("STOPPED", self.entry["history"][-1]["from"])
            self.assertEqual(source, self.entry["execution"])
            with patch.dict(self.entry["history"][-2], reason="changed"):
                with self.assertRaisesRegex(operator_resume.ResumeError, "VERIFY_BLOCKER_STOP_INVALID"):
                    handler.validate_active_source(self.worker, PID)
            check = self.worker.artifact(PID) / f"verify-{source['id']}" / "check-0.stderr"
            saved = check.read_bytes()
            check.write_text("changed")
            with self.assertRaisesRegex(operator_resume.ResumeError, "EVIDENCE_CHANGED"):
                handler.validate_active_source(self.worker, PID)
            check.write_bytes(saved)
            self.blocker.execute.assert_not_called()
            self.blocker.execute.side_effect = self.defer
            self.worker.recover_interrupted()
            self.execute_handler()
            self.assertTrue(handler.verify_deferred(self.entry))
            self.blocker.execute.assert_called_once()

    def test_verify_mitigation_allocates_fresh_replan_and_preserves_failure(self):
        with engine.single_runner(self.state):
            source = self.prepare_verify_failure()
            audit = self.worker._attempt_path(PID, source["id"])
            before = audit.read_bytes()
            self.assertTrue(handler.schedule(self.worker, PID, verification_recovery.CODE))
            self.assertEqual("BLOCKER", self.entry["stage"])
            # Use an existing project's override, which knows nothing
            # about the new result protocol.
            self.worker.prompt_directory = self.repo / ".codegrinder" / "prompts"
            template = self.worker.prompt_directory / "blocker" / "general.prompt.txt"
            template.parent.mkdir(parents=True, exist_ok=True)
            template.write_text("LOCAL BLOCKER OVERRIDE")
            self.assertTrue(self.worker.advance(self.pr()))
            prompt = self.blocker.execute.call_args.args[0].prompt
            self.assertIn("LOCAL BLOCKER OVERRIDE", prompt)
            self.assertIn(verification_prompts.CONTRACT, prompt)
            self.assertIn(verification_prompts.READ_ONLY, prompt)
            self.assertIn(verification_prompts.BLOCKER, prompt)
            self.assertNotIn(verification_prompts.CODING, prompt)
            self.assertEqual(1, self.coder.execute.call_count)
            # Reconstruct the controller in the completed-handler crash window.
            self.worker = self.new_worker()
            self.entry = self.worker.entry(PID)
            self.worker.recover_interrupted()
            self.assertTrue(self.worker.advance(self.pr()))
            self.assertEqual("REPLAN", self.entry["stage"])
            self.assertEqual(1, self.entry["fixups"])
            self.assertEqual(1, self.entry["step_attempt_counts"]["blocker"])
            feedback = self.worker._load_feedback(PID, 1, role="current_feedback")
            self.assertEqual(handler.VERIFY_REPLAN_SOURCE, feedback["source"])
            self.assertIn("UNKNOWN", feedback["findings"][0]["description"])
            self.assertIn(MITIGATION["resolution_prompt"], feedback["findings"][0]["required_fix"])
            self.assertEqual(before, audit.read_bytes())
            self.worker = self.new_worker()
            self.entry = self.worker.entry(PID)
            self.worker.recover_interrupted()
            self.planner.execute.side_effect = lambda task: self.response(
                task, {"status": "READY", "plan_markdown": PLAN + "\nCorrect the check harness."})
            self.worker.advance(self.pr())
            self.assertEqual("CODE_FIXUP", self.entry["stage"])
            prompt = self.planner.execute.call_args.args[0].prompt
            self.assertIn(verification_prompts.CONTRACT, prompt)
            self.assertIn(verification_prompts.READ_ONLY, prompt)
            self.assertIn(verification_prompts.PLANNING, prompt)
            self.assertIn("CURRENT REVIEW/TEST OBSERVATIONS", prompt)
            self.assertNotIn("active_blocker", self.entry)
            self.assertNotIn(handler.VERIFY_REPLAN_KEY, self.entry)
            self.assertEqual(before, audit.read_bytes())
            self.assertEqual(1, self.coder.execute.call_count)

    def test_verify_deferral_allows_explicit_correction_or_operator_retry(self):
        with engine.single_runner(self.state):
            source = self.prepare_verify_failure()
            self.assertTrue(handler.schedule(self.worker, PID, verification_recovery.CODE))
            self.blocker.execute.side_effect = self.defer
            self.execute_handler()
            self.assertEqual("STOPPED", self.entry["stage"])
            self.assertTrue(handler.verify_deferred(self.entry))
            with self.assertRaisesRegex(ValueError, "CORRECTION_REQUIRED"):
                handler.resume_verify(self.worker, PID, None)
            handler.resume_verify(self.worker, PID, b"Repair the diagnosed harness defect.")
            self.assertEqual("REPLAN", self.entry["stage"])
            self.assertEqual(1, self.entry["fixups"])
            handler.check_pending_planning(self.worker, PID)
            self.assertEqual("FAILED", json.loads(self.worker._attempt_path(PID, source["id"]).read_text())["status"])

    def test_verify_blocker_repeated_candidate_stops_and_changed_evidence_refused(self):
        with engine.single_runner(self.state):
            source = self.prepare_verify_failure()
            self.assertTrue(handler.schedule(self.worker, PID, verification_recovery.CODE))
            check = self.worker.artifact(PID) / f"verify-{source['id']}" / "check-0.stdout"
            before = check.read_bytes()
            check.write_text("changed")
            with self.assertRaisesRegex(ValueError, "EVIDENCE_CHANGED"):
                self.worker.advance(self.pr())
            self.blocker.execute.assert_not_called()
            check.write_bytes(before)
            self.blocker.execute.side_effect = self.defer
            self.execute_handler()
            self.worker.recover_interrupted()
            self.assertEqual("VERIFY", self.entry["stage"])
            # A new VERIFY attempt cannot reuse the old handler as a pass.
            def run(args, cwd, **kwargs):
                base = kwargs["output_base"]
                base.with_suffix(".stdout").write_text("Ambiguous harness report")
                base.with_suffix(".stderr").write_text("")
                return subprocess.CompletedProcess(args, 1, "Ambiguous harness report", "")
            with patch.object(engine, "run", side_effect=run):
                with self.assertRaisesRegex(engine.StepExecutionError, verification_recovery.CODE):
                    self.worker.advance(self.pr())
            self.assertFalse(handler.schedule(self.worker, PID, verification_recovery.CODE))
            self.assertEqual(1, self.blocker.execute.call_count)
            self.assertEqual(0, self.entry["fixups"])

    def test_initial_mitigation_replans_without_operator_or_new_branch(self):
        source = self.prepare_blocked()
        before = self.worker._attempt_path(PID, source["id"]).read_bytes()
        result = self.execute_handler()
        self.assertEqual("PLAN", self.entry["stage"])
        self.assertEqual("MITIGATION_PROPOSED", result["step_result"]["verdict"])
        self.assertEqual("POSITIVE", result["step_result"]["functional_outcome"])
        self.assertEqual({"plan": 1, "code": 0, "review": 0, "blocker": 1}, self.entry["step_attempt_counts"])
        self.assertEqual(0, self.entry["fixups"])
        self.assertEqual(before, self.worker._attempt_path(PID, source["id"]).read_bytes())
        self.assertNotIn("resume_prompts", self.entry)
        task = self.blocker.execute.call_args.args[0]
        self.assertIn(BLOCK, task.prompt)
        self.assertIn("Original guide", task.prompt)
        decision = task.artifacts / "decision.json"
        self.assertEqual(MITIGATION, json.loads(decision.read_text()))
        self.assertEqual(0o600, decision.stat().st_mode & 0o777)
        manifest = json.loads(Path(task.prompt_input.manifest_path).read_text())
        self.assertEqual("BLOCKER", manifest["stage"])
        self.assertIn("ILLUSTRATIVE STRUCTURED RESPONSE EXAMPLES — BLOCKER", task.prompt)
        self.assertIn("Any examples embedded in prior prompts are likewise illustrative", task.prompt)
        examples = [source for source in manifest["sources"] if source["role"] == "structured_examples"]
        self.assertEqual(1, len(examples))
        self.assertTrue(examples[0]["path"].endswith("/prompt_examples/blocker.json"))
        self.planner.execute.side_effect = self.ready_plan
        # Reload the saved checkpoint between mitigation and planning.
        self.worker = self.new_worker()
        self.entry = self.worker.entry(PID)
        self.worker.advance(self.pr())
        self.assertEqual("CODE", self.entry["stage"])
        self.assertNotIn("active_blocker", self.entry)
        self.assertEqual(2, self.entry["step_attempt_counts"]["plan"])
        self.assertIn(MITIGATION["resolution_prompt"], self.planner.execute.call_args.args[0].prompt)
        self.assertIn("not operator authorization", self.planner.execute.call_args.args[0].prompt)
        self.coder.execute.assert_not_called()

    def test_deferred_blocker_resumes_with_amended_roadmap_without_prompt(self):
        self.prepare_blocked()
        self.blocker.execute.side_effect = self.defer
        self.execute_handler()
        self.assertEqual("STOPPED", self.entry["stage"])
        old = json.loads(self.worker.state_file.read_text())
        audit_paths = list((self.state / "attempts" / PID).glob("*.json"))
        audits = {path: path.read_bytes() for path in audit_paths}
        # Add exactly one path to the blocked PR, retaining its other requirements.
        raw = self.roadmap.read_text()
        self.roadmap.write_text(raw.replace("### Allowed Paths\n", "### Allowed Paths\n- catalog/codec.py\n", 1))
        with self.assertRaisesRegex(engine.StopWorkflow, "ROADMAP_CHANGED"):
            self.new_worker()
        selected = recovery_guidance.infer_resume_pr(old)
        self.assertEqual(PID, selected)
        # A simultaneous operational configuration update must not invalidate
        # the old blocked planner or finalized blocker decision.
        self.planner.identity.return_value = {"adapter": "test-planner-new", "model": "new-model"}
        self.blocker.identity.return_value = {"adapter": "test-blocker-new", "model": "new-model"}
        amended = self.new_worker(roadmap_resume_pr=selected)
        self.worker = amended
        self.entry = amended.entry(PID)
        self.assertEqual(old["roadmap_definition_sha256"], amended.state["roadmap_definition_sha256"])
        self.assertEqual("STOPPED", self.entry["stage"])
        # Newly allowed paths cannot legalize an existing out-of-scope diff.
        self.paths.return_value = {"catalog/codec.py"}
        with patch.object(amended, "process") as process:
            self.assertEqual(2, amended.resume(pr_id=PID))
            process.assert_not_called()
        self.assertEqual(old["roadmap_definition_sha256"], json.loads(amended.state_file.read_text())[
            "roadmap_definition_sha256"])
        self.assertEqual("STOPPED", self.entry["stage"])
        self.paths.return_value = set()
        with patch.object(amended, "preflight", side_effect=engine.StopWorkflow("PREFLIGHT_FAILED")):
            self.assertEqual(2, amended.resume(pr_id=PID))
        self.assertEqual(old["roadmap_definition_sha256"], json.loads(amended.state_file.read_text())[
            "roadmap_definition_sha256"])
        self.assertEqual("STOPPED", self.entry["stage"])
        self.assertNotIn("roadmap_amendment_history", amended.state)
        with patch.object(amended, "process", return_value=0) as process:
            self.assertEqual(0, amended.resume(pr_id=PID))
            process.assert_called_once_with(follow=True, max_wait_minutes=None, selected_pr_id=PID)
        self.assertEqual("PLAN", self.entry["stage"])
        self.assertEqual(old["prs"][PID]["step_attempt_counts"], self.entry["step_attempt_counts"])
        self.assertEqual(old["prs"][PID]["blocker_results"], self.entry["blocker_results"])
        self.assertEqual(amended.definition_hash, amended.state["roadmap_definition_sha256"])
        event = amended.state["roadmap_amendment_history"][0]
        self.assertEqual(["catalog/codec.py"], event["added_allowed_paths"])
        self.assertEqual(old["roadmap_definition_sha256"], event["from_definition_sha256"])
        self.assertEqual("snapshot", event["prior_source"])
        for path, data in audits.items():
            self.assertEqual(data, path.read_bytes())
        self.planner.execute.side_effect = self.ready_plan
        self.worker = self.new_worker()
        self.entry = self.worker.entry(PID)
        self.worker.advance(self.pr())
        self.assertEqual("CODE", self.entry["stage"])
        self.assertEqual(2, self.entry["step_attempt_counts"]["plan"])
        self.assertEqual("new-model", self.entry["execution"]["agent_identity"]["model"])
        task = self.planner.execute.call_args.args[0]
        self.assertIn("catalog/codec.py", task.prompt)
        self.assertIn("The operator explicitly resumed after amending the roadmap", task.prompt)
        self.coder.execute.assert_not_called()

    def test_published_replan_defers_then_manual_resume_keeps_original_pr(self):
        self.worker._persist_handoff(PID, "plan.md", PLAN.encode())
        self.entry["active_plan"] = "plan.md"
        self.entry.update({"stage": "REVIEW", "published_head": HEAD, "pr_number": 157,
                           "pr_url": "https://github.com/test/project/pull/157"})
        self.worker._start_replan(PID, source="codex_review", summary="Correct the implementation",
                                  reviewed_head=HEAD, review_markdown=PLAN)
        self.remote.return_value = HEAD
        self.remote_pr.return_value = {
            "number": 157, "url": self.entry["pr_url"], "state": "OPEN", "headRefOid": HEAD,
            "headRefName": self.worker._branch(PID), "baseRefName": "main", "isCrossRepository": False,
        }
        self.blocker.execute.side_effect = self.defer
        source = self.prepare_blocked()
        result = self.execute_handler()
        self.assertEqual("STOPPED", self.entry["stage"])
        self.assertEqual(("SUCCEEDED", "BLOCKED", "OPERATOR_REQUIRED"),
                         tuple(result["step_result"][key] for key in ("execution_status", "functional_outcome", "verdict")))
        self.assertTrue(operator_resume.planning_resume_candidate(self.entry))
        self.assertEqual(2, self.worker.process(follow=False, selected_pr_id=PID))
        self.blocker.execute.assert_called_once()
        self.worker = self.new_worker()
        self.entry = self.worker.entry(PID)
        operator_resume.admit_resume(self.worker, PID, b"Operator confirms the supported approach.")
        self.planner.execute.side_effect = self.ready_plan
        self.worker.advance(self.pr())
        self.assertEqual("CODE_FIXUP", self.entry["stage"])
        self.assertEqual(157, self.entry["pr_number"])
        self.assertEqual(HEAD, self.entry["published_head"])
        self.assertEqual(1, self.entry["fixups"])
        self.assertEqual(source["id"], self.entry["resume_prompts"][0]["attempt_id"])
        prompt = self.planner.execute.call_args.args[0].prompt
        for fragment in (BLOCK, DEFER["summary"], "Correct the implementation", "Operator confirms"):
            self.assertIn(fragment, prompt)

    def test_repeat_block_and_budgets_prevent_loop(self):
        self.prepare_blocked()
        self.execute_handler()
        with self.assertRaises(engine.PlanningBlocked) as exc:
            self.worker.advance(self.pr())
        self.assertFalse(handler.schedule(self.worker, PID, str(exc.exception)))
        self.blocker.execute.assert_called_once()
        self.worker.stop(PID, str(exc.exception), blocked=True)
        self.assertTrue(operator_resume.planning_resume_candidate(self.entry))

    def test_exhausted_planning_budget_prevents_handler(self):
        self.worker.attempt_limits["plan"] = 1
        with self.assertRaises(engine.PlanningBlocked) as exc:
            self.worker.advance(self.pr())
        self.assertFalse(handler.schedule(self.worker, PID, str(exc.exception)))
        self.blocker.execute.assert_not_called()

    def test_exhausted_handler_budget_does_not_forbid_operator_resume(self):
        self.worker.attempt_limits["blocker"] = 1
        self.prepare_blocked()
        self.blocker.execute.side_effect = self.defer
        self.execute_handler()
        operator_resume.admit_resume(self.worker, PID, b"New operator evidence.")
        self.assertEqual("PLAN", self.entry["stage"])

    def test_handler_cannot_mutate_worktree(self):
        self.prepare_blocked()
        self.handler_snapshot.return_value = {**BASELINE, "dirty": True}
        with self.assertRaisesRegex(ValueError, "BLOCKER_WORKTREE_CHANGED"):
            self.worker.advance(self.pr())
        self.assertEqual("FAILED", self.entry["execution"]["status"])
        self.coder.execute.assert_not_called()

    def test_tampered_decision_cannot_authorize_planning(self):
        self.prepare_blocked()
        self.execute_handler()
        task = self.blocker.execute.call_args.args[0]
        (task.artifacts / "decision.json").write_text(json.dumps(DEFER))
        with self.assertRaises(PromptArtifactError):
            self.worker.advance(self.pr())
        self.assertEqual(1, self.entry["step_attempt_counts"]["plan"])

    def test_recovery_after_result_before_terminal_journal(self):
        self.prepare_blocked()
        real_finish = self.worker._finish_attempt

        def crash(pid, status, reason=""):
            if self.entry["stage"] == "BLOCKER":
                raise KeyboardInterrupt
            return real_finish(pid, status, reason)

        with patch.object(self.worker, "_finish_attempt", side_effect=crash), self.assertRaises(KeyboardInterrupt):
            self.worker.advance(self.pr())
        self.assertEqual("RUNNING", self.entry["execution"]["status"])
        self.worker = self.new_worker()
        self.entry = self.worker.entry(PID)
        self.worker.recover_interrupted()
        self.assertEqual("SUCCEEDED", self.entry["execution"]["status"])
        self.worker.advance(self.pr())
        self.assertEqual("PLAN", self.entry["stage"])
        self.blocker.execute.assert_called_once()

    def test_upgrade_preserves_old_stopped_checkpoint_for_manual_resume(self):
        # Create a pre-handler state using the compatible injected API.
        self.worker.logs.close()
        self.worker.state_file.unlink()
        self.worker = self.new_worker(enabled=False)
        self.entry = self.worker.entry(PID)
        with self.assertRaises(engine.PlanningBlocked) as exc:
            self.worker.advance(self.pr())
        self.worker.stop(PID, str(exc.exception), blocked=True)
        previous = self.entry["execution"].copy()
        self.worker = self.new_worker()
        self.entry = self.worker.entry(PID)
        self.assertEqual(previous, self.entry["execution"])
        self.assertEqual({"plan": 1, "code": 0, "review": 0, "blocker": 0}, self.entry["step_attempt_counts"])
        self.assertEqual("STOPPED", self.entry["stage"])
        self.blocker.execute.assert_not_called()
        operator_resume.admit_resume(self.worker, PID, b"New operator input")
        self.assertEqual("PLAN", self.entry["stage"])


if __name__ == "__main__":
    unittest.main()
