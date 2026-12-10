"""Operator continuation: real journals and pinned inputs, simulated external services."""
from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from dataclasses import asdict
from pathlib import Path
from unittest.mock import Mock, patch

from codegrinder import cli, engine, operator_resume as resume
from codegrinder.interfaces import PreflightResult
from codegrinder.prompt_artifacts import PromptArtifactError, persist_prompt

SAMPLE = Path(__file__).resolve().parents[1] / "examples" / "roadmap.v2.md"
PID = "PR-001"
HEAD = "a" * 40
BASELINE = {"head": HEAD, "dirty": False, "fingerprint": "unchanged", "path_count": 0}
PROMPT = b"Use the supported policy; retain every safety check."
PLAN = "## Scope\n" + "Detailed instructions. " * 20 + "\n## Steps\n## Tests\n## Decision Matrix\n## Stop Conditions"


class TestResumeCLI(unittest.TestCase):
    def test_parser_accepts_optional_pr_and_at_most_one_resume_mode(self):
        valid = cli.parser().parse_args(["resume", "--pr", PID, "--prompt", "instructions", "--merge-mode", "auto"])
        self.assertEqual("auto", valid.merge_mode)
        self.assertEqual(PID, valid.pr)
        bare = cli.parser().parse_args(["resume", "--pr", PID])
        self.assertEqual(PID, bare.pr)
        self.assertIsNone(bare.prompt)
        self.assertIsNone(bare.prompt_file)
        self.assertFalse(bare.ci)
        inferred = cli.parser().parse_args(["resume"])
        self.assertIsNone(inferred.pr)
        self.assertIsNone(inferred.prompt)
        self.assertFalse(inferred.ci)
        self.assertIsNone(bare.decomposition_file)
        split = cli.parser().parse_args(["resume", "--pr", PID, "--decomposition-file", "approval.json"])
        self.assertEqual(Path("approval.json"), split.decomposition_file)
        self.assertIsNone(cli.parser().parse_args(["resume", "--ci"]).pr)
        self.assertEqual("x", cli.parser().parse_args(["resume", "--prompt", "x"]).prompt)
        for args in (
            ["resume", "--pr"],
            ["resume", "--pr", PID, "--ci", "--prompt", "x"],
            ["resume", "--pr", PID, "--prompt", "x", "--prompt-file", "file"],
            ["resume", "--pr", PID, "--prompt", "x", "--force"],
        ):
            with self.subTest(args=args), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                cli.parser().parse_args(args)

    def test_prompt_reading_and_validation(self):
        self.assertEqual("café".encode(), resume.prompt_bytes(prompt="café"))
        for data in (b"", b" \n", b"x\0y", b"\xff", b"x" * (resume.MAX_RESUME_PROMPT_BYTES + 1)):
            with self.subTest(length=len(data)), self.assertRaises(ValueError):
                resume.validate_prompt(data)
        with self.assertRaisesRegex(ValueError, "RESUME_PROMPT_REQUIRED"):
            resume.prompt_bytes()
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "decision.md"
            file.write_bytes(PROMPT)
            self.assertEqual(PROMPT, resume.prompt_bytes(prompt_file=file))
            link = Path(tmp) / "link"
            link.symlink_to(file)
            with self.assertRaises(PromptArtifactError):
                resume.prompt_bytes(prompt_file=link)
            with self.assertRaises(PromptArtifactError):
                resume.prompt_bytes(prompt_file=Path(tmp) / "missing")
            file.write_bytes(b"x" * (resume.MAX_RESUME_PROMPT_BYTES + 1))
            with self.assertRaises(PromptArtifactError):
                resume.prompt_bytes(prompt_file=file)

    def test_cli_dispatches_same_pr_with_snapshot_and_merge_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            guide = root / "guide.md"
            guide.write_text("Guide")
            prompt = root / "correction.md"
            prompt.write_bytes(PROMPT)
            with (
                patch.object(cli, "_repo_root", return_value=root),
                patch.object(cli, "state_directory", return_value=root / "state"),
                patch.object(cli, "DefaultOrchestrator") as controller,
            ):
                controller.return_value.resume.return_value = 0
                result = cli.main(["resume", "--pr", PID, "--prompt-file", str(prompt),
                                   "--merge-mode", "auto", "-r", str(SAMPLE), "-g", str(guide)])
                self.assertEqual(0, result)
                controller.return_value.resume.assert_called_once_with(pr_id=PID, prompt=PROMPT)
                controller.return_value.run.assert_not_called()
                self.assertEqual("auto", controller.call_args.kwargs["context"].cli_merge_mode)


class TestResumeAdmission(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.repo = root / "repo"
        self.repo.mkdir()
        (self.repo / ".git").mkdir()
        self.roadmap = root / "roadmap.md"
        self.roadmap.write_text(SAMPLE.read_text())
        self.guide = root / "guide.md"
        self.guide.write_text("Original guide")
        self.state = root / "state"
        self.planner = Mock()
        self.planner.identity.return_value = {"adapter": "test-planner"}
        self.planner.preflight.return_value = PreflightResult.passed()
        self.planner.execute.return_value = {"status": "READY", "plan_markdown": PLAN}
        self.coder, self.reviewer = Mock(), Mock()
        for phase, adapter in (("code", self.coder), ("review", self.reviewer)):
            adapter.identity.return_value = {"adapter": "test-" + phase}
            adapter.preflight.return_value = PreflightResult.passed()
        self.worker = self.new_worker()
        self.entry = self.worker.entry(PID)
        self.wt = self.worker.wt(PID)
        self.wt.mkdir(parents=True)
        (self.wt / ".git").write_text("gitdir: test")
        for name, target, value in (
            ("process", "codegrinder.operator_resume.process_status", "EXITED"),
            ("snapshot", "codegrinder.operator_resume.worktree_snapshot", BASELINE),
            ("git", "codegrinder.engine.git", self.worker._branch(PID)),
            ("paths", "codegrinder.engine.modified_paths", set()),
            ("remote", "codegrinder.publication.remote_head", None),
            ("repo_lookup", "codegrinder.publication.origin_repository", "github.com/test/project"),
            ("pr_lookup", "codegrinder.publication.lookup_pr", None),
        ):
            mock = self.enterContext(patch(target, return_value=value))
            setattr(self, name, mock)

    def new_worker(self):
        worker = engine.Controller(self.repo, self.roadmap, self.state, self.guide,
                                   planner=self.planner, coder=self.coder, reviewer=self.reviewer)
        self.addCleanup(worker.logs.close)
        return worker

    def blocked(self, stage="PLAN"):
        self.entry["stage"] = stage
        record = self.worker._begin_attempt(PID, stage)
        item = persist_prompt(self.worker._input_dir(PID), attempt_id=record["id"], pr_id=PID,
                              stage=stage, phase="plan", adapter=self.planner.identity(),
                              prompt="Original planner input", sources=[], baseline=BASELINE)
        self.worker._update_attempt(PID, baseline=BASELINE, worktree=str(self.wt),
                                    prompt_provenance_version=1, prompt_input=asdict(item))
        self.worker._admit_agent_attempt(PID, "plan")
        self.worker._update_attempt(PID, launch_state="LAUNCHED",
                                    process={"pid": 123, "boot_id": "test", "start_ticks": "1"})
        self.worker._record_step_result(PID, stage=stage, outcome="BLOCKED", verdict="BLOCKED")
        self.worker._finish_attempt(PID, "SUCCEEDED")
        with contextlib.redirect_stderr(io.StringIO()):
            self.worker.stop(PID, "PLANNING_BLOCKED: missing operator instructions", blocked=True)
        return record

    def published_replan(self):
        # Exercise the existing plan and feedback handoff format, rather than
        # supplying a synthetic unpinned "approved" plan to the resume helper.
        self.worker._persist_handoff(PID, "plan.md", PLAN.encode())
        self.entry["active_plan"] = "plan.md"
        self.entry.update({"stage": "REVIEW", "published_head": HEAD,
                           "pr_number": 157, "pr_url": "https://github.com/test/project/pull/157"})
        self.worker._start_replan(PID, source="codex_review", summary="Need a corrective plan",
                                  reviewed_head=HEAD, review_markdown=PLAN)
        self.remote.return_value = HEAD
        self.pr_lookup.return_value = {
            "number": 157, "url": self.entry["pr_url"], "state": "OPEN",
            "headRefOid": HEAD, "headRefName": self.worker._branch(PID),
            "baseRefName": "main", "isCrossRepository": False,
        }
        return self.blocked("REPLAN")

    def assert_refused(self, pattern, data=PROMPT):
        before = self.worker.state_file.read_bytes()
        with self.assertRaisesRegex((ValueError, engine.StopWorkflow, engine.publication.PublicationError), pattern):
            resume.admit_resume(self.worker, PID, data)
        self.assertEqual(before, self.worker.state_file.read_bytes())
        self.assertEqual("STOPPED", self.entry["stage"])
        self.planner.execute.assert_not_called()

    def test_resume_plan_uses_persisted_input_and_consumes_new_attempt(self):
        old = self.blocked()
        audit = self.worker._attempt_path(PID, old["id"])
        old_bytes = audit.read_bytes()
        self.assertTrue(resume.planning_resume_candidate(self.entry))
        with (
            patch.object(self.worker, "process", return_value=0) as process,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(0, self.worker.resume(pr_id=PID, prompt=PROMPT))
            process.assert_called_once_with(follow=True, max_wait_minutes=None, selected_pr_id=PID)
        self.assertEqual("PLAN", self.entry["stage"])
        self.assertEqual(1, self.entry["step_attempt_counts"]["plan"])
        self.assertEqual(old_bytes, audit.read_bytes())
        again = self.new_worker()
        with patch.object(again, "prepare", return_value=(self.wt, again._branch(PID))), \
             patch.object(engine, "worktree_snapshot", return_value=BASELINE), \
             patch.object(engine, "require_clean"):
            again.advance(again.config["prs"][0])
        self.assertEqual("CODE", again.entry(PID)["stage"])
        self.assertEqual(2, again.entry(PID)["step_attempt_counts"]["plan"])
        self.assertEqual(old_bytes, audit.read_bytes())
        task = self.planner.execute.call_args.args[0]
        self.assertIn(PROMPT.decode(), task.prompt)
        self.assertIn("missing operator instructions", task.prompt)
        self.assertIn("plan-attempts", str(task.artifacts))
        self.assertTrue((task.artifacts / "response.json").is_file())
        manifest = json.loads(Path(task.prompt_input.manifest_path).read_text())
        self.assertTrue(any(item["role"] == "operator_resume_prompt" for item in manifest["sources"]))
        self.assertIn(PROMPT.decode(), Path(task.prompt_input.path).read_text())

    def test_promptless_resume_without_amendment_or_prior_admission_is_refused(self):
        self.blocked()
        before = self.worker.state_file.read_bytes()
        with (
            patch.object(self.worker, "process") as process,
            patch.object(self.worker, "preflight") as preflight,
            contextlib.redirect_stderr(io.StringIO()) as err,
        ):
            self.assertEqual(2, self.worker.resume(pr_id=PID))
            self.assertIn("RESUME_PROMPT_REQUIRED", err.getvalue())
            process.assert_not_called()
            preflight.assert_not_called()
        self.assertEqual(before, self.worker.state_file.read_bytes())
        self.assertEqual("STOPPED", self.entry["stage"])
        self.planner.execute.assert_not_called()

    def test_promptless_resume_reuses_previously_admitted_input(self):
        self.blocked()
        resume.admit_resume(self.worker, PID, PROMPT)
        again = self.new_worker()
        before = again.state_file.read_bytes()
        with patch.object(again, "process", return_value=0) as process:
            self.assertEqual(0, again.resume(pr_id=PID))
            process.assert_called_once_with(follow=True, max_wait_minutes=None, selected_pr_id=PID)
        self.assertEqual(before, again.state_file.read_bytes())
        self.assertEqual(1, len(again.entry(PID)["resume_prompts"]))
        self.assertEqual(PROMPT, resume.pending_prompt(again, PID))

    def test_published_replan_keeps_identity_revision_feedback_and_review(self):
        prior = self.published_replan()
        previous_plan = (self.worker.artifact(PID) / "plan.md").read_bytes()
        branch = self.worker._branch(PID)
        resume.admit_resume(self.worker, PID, PROMPT)
        self.assertEqual("REPLAN", self.entry["stage"])
        self.assertEqual(1, self.entry["fixups"])
        with patch.object(self.worker, "prepare", return_value=(self.wt, branch)), \
             patch.object(engine, "worktree_snapshot", return_value=BASELINE), \
             patch.object(engine, "require_clean"), \
             patch.object(engine, "git", return_value=HEAD) as git:
            # The branch check is only used in the resume admission; replan
            # itself also verifies the reviewed HEAD.
            git.side_effect = lambda _cwd, *args: branch if args == ("branch", "--show-current") else HEAD
            self.worker.advance(self.worker.config["prs"][0])
        self.assertEqual("CODE_FIXUP", self.entry["stage"])
        self.assertEqual("plan-fixup-1.md", self.entry["active_plan"])
        self.assertEqual(157, self.entry["pr_number"])
        self.assertEqual(HEAD, self.entry["published_head"])
        self.assertEqual(branch, self.worker._branch(PID))
        self.assertEqual(previous_plan, (self.worker.artifact(PID) / "plan.md").read_bytes())
        task = self.planner.execute.call_args.args[0]
        self.assertIn("Need a corrective plan", task.prompt)
        self.assertIn(PROMPT.decode(), task.prompt)
        sources = []
        reviewer_context = resume.append_resume_prompts(self.worker, PID, "Independent review", sources)
        self.assertIn("not a PASS instruction", reviewer_context)
        self.assertIn(PROMPT.decode(), reviewer_context)
        self.assertEqual(prior["id"], self.entry["resume_prompts"][0]["attempt_id"])
        self.coder.execute.assert_not_called()  # The validated plan, not the operator prompt, authorizes code.

    def test_idempotent_admission_and_tamper_detection(self):
        self.blocked()
        resume.admit_resume(self.worker, PID, PROMPT)
        again = self.new_worker()
        before = again.state_file.read_bytes()
        resume.admit_resume(again, PID, PROMPT)
        self.assertEqual(before, again.state_file.read_bytes())
        self.assertEqual(1, len(again.entry(PID)["resume_prompts"]))
        with self.assertRaisesRegex(ValueError, "RESUME_PROMPT_CONFLICT"):
            resume.admit_resume(again, PID, b"different")
        path = Path(again.artifact(PID) / "resume-prompts" / (again.entry(PID)["execution"]["id"] + ".txt"))
        self.assertEqual(0o600, path.stat().st_mode & 0o777)
        path.write_bytes(b"tampered")
        with self.assertRaises(PromptArtifactError):
            resume.check_pending_resume(again, PID)

    def test_no_implicit_replay_when_stop_checkpoint_missing(self):
        self.blocked()
        self.entry["stage"] = "PLAN"
        self.entry["history"].pop()
        with self.assertRaisesRegex(ValueError, "RESUME_STOP_UNPROVEN"):
            resume.check_pending_resume(self.worker, PID)

    def test_process_unknown_active_and_missing_evidence_refused(self):
        self.blocked()
        for status in ("ACTIVE", "UNKNOWN"):
            self.process.return_value = status
            self.assert_refused("RESUME_PROCESS_NOT_CONFIRMED_EXITED")
        self.process.return_value = "EXITED"
        audit = self.worker._attempt_path(PID, self.entry["execution"]["id"])
        changed = json.loads(audit.read_text())
        changed["stage_after"] = "CODE"
        audit.write_text(json.dumps(changed))
        self.assert_refused("RESUME_AUDIT_MISMATCH")

    def test_different_worktree_or_remote_head_refused(self):
        self.published_replan()
        self.snapshot.return_value = {**BASELINE, "dirty": True}
        self.assert_refused("RESUME_WORKTREE_CHANGED")
        self.snapshot.return_value = BASELINE
        self.remote.return_value = "b" * 40
        self.assert_refused("RESUME_PUBLICATION_MISMATCH")
        self.remote.return_value = HEAD
        self.pr_lookup.return_value["state"] = "MERGED"
        self.assert_refused("PUBLISH_PR_IDENTITY_MISMATCH")

    def test_unrecorded_publication_scope_hold_or_other_pr_refused(self):
        self.blocked()
        self.remote.return_value = HEAD
        self.assert_refused("RESUME_UNRECORDED_PUBLICATION")
        self.remote.return_value = None
        self.paths.return_value = {"unapproved.txt"}
        self.assert_refused("SCOPE_VIOLATION")
        self.paths.return_value = set()
        self.worker.config["prs"][0]["status"] = "BLOCKED"
        self.assert_refused("ROADMAP_PR_HELD")
        self.worker.config["prs"][0]["status"] = "PENDING"
        self.worker.entry("PR-002")["stage"] = "REVIEW"
        self.worker.save()
        self.assert_refused("RESUME_OTHER_PR_ACTIVE")

    def test_exhausted_attempt_budget_does_not_reset(self):
        for _ in range(self.worker.attempt_limits["plan"]):
            self.blocked()
        self.assert_refused("MAX_ATTEMPTS_REACHED")

    def test_refuse_nonplanning_stop(self):
        self.blocked()
        self.entry["stopped_reason"] = "REVIEW_STOP: unsafe change"
        self.worker.save()
        self.assert_refused("RESUME_NOT_ELIGIBLE")


if __name__ == "__main__":
    unittest.main()
