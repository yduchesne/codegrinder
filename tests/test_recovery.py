"""Deterministic simulated-crash tests for Codegrinder's execution recovery."""
from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock, patch

from codegrinder import check_artifacts, engine, publication, verification_recovery
from codegrinder.coding_reports import persist_report, report_path
from codegrinder.interfaces import CodingResult, PreflightResult
from codegrinder.recovery import process_identity, process_status, worktree_snapshot
from codegrinder.roadmap import check_command, is_host_only_check

SAMPLE = Path(__file__).resolve().parents[1] / "examples" / "roadmap.v2.md"
BASELINE = {"head": "abc123", "dirty": False, "fingerprint": "before", "path_count": 0}
EDITED = {"head": "abc123", "dirty": True, "fingerprint": "after", "path_count": 1}


class TestRecovery(unittest.TestCase):
    def setUp(self, *, host_only=False, pid="PR-001", legacy_runner=False):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.repo = root / "repo"
        self.repo.mkdir()
        (self.repo / ".git").mkdir()
        self.roadmap = root / "roadmap.md"
        roadmap = SAMPLE.read_text().replace("PR-001", pid)
        if legacy_runner:
            roadmap = roadmap.replace("command-timeout-seconds: 3600", "command-timeout-seconds: 7200")
            roadmap = roadmap.replace("- REPLACE_WITH_REAL_TEST_COMMAND",
                                      "- first\n- host-only: second\n- cargo llvm-cov --fail-under-lines 85\n- fourth", 1)
        if host_only:
            roadmap = roadmap.replace("- REPLACE_WITH_REAL_TEST_COMMAND",
                                      "- host-only: ./build.sh --intg", 1)
        self.roadmap.write_text(roadmap)
        self.guide = root / "guide.md"
        self.guide.write_text("Authoring guide")
        self.state = root / "state"
        self.coder = Mock()
        self.coder.identity.return_value = {"adapter": "fake", "model": "test-model"}
        self.worker = engine.Controller(
            self.repo, self.roadmap, self.state, self.guide, coder=self.coder
        )
        self.pid = pid
        self.wt = self.worker.wt(self.pid)
        self.wt.mkdir(parents=True, exist_ok=True)
        (self.wt / ".git").write_text("gitdir: fake")
        self.addCleanup(self.worker.logs.close)

    def begin(self, stage="CODE", *, launched=False):
        entry = self.worker.entry(self.pid)
        entry["stage"] = stage
        self.worker.save()
        record = self.worker._begin_attempt(self.pid, stage)
        with patch.object(engine, "worktree_snapshot", return_value=dict(BASELINE)):
            self.worker._capture_baseline(self.pid, self.wt)
        if launched:
            record["launch_state"] = "LAUNCHED"
            record["process"] = {"pid": 987654, "boot_id": "test", "start_ticks": "100"}
            self.worker._save_attempt(self.pid)
        return record

    def resumed(self):
        again = engine.Controller(
            self.repo, self.roadmap, self.state, self.guide, coder=self.coder
        )
        self.addCleanup(again.logs.close)
        return again

    def reconcile(self, worker, snapshot=EDITED, process="EXITED"):
        with patch("codegrinder.recovery_runner.process_status", return_value=process), \
             patch("codegrinder.recovery_runner.worktree_snapshot", return_value=snapshot), \
             patch.object(engine, "modified_paths", return_value={"src/file.py"}):
            worker.recover_interrupted()

    def coding_result(self, attempt_id):
        path = report_path(
            self.worker.artifact(self.pid),
            phase="code", fixup_number=0, attempt_id=attempt_id,
        )
        digest = persist_report(path, f"Verified completed implementation for {attempt_id}")
        return CodingResult(
            self.pid, "code", "pi", "test-model", "COMPLETED", 0, 12.4, 8, 3, 0,
            "s-123", "out", "err", "progress", attempt_id, str(path), digest,
        )

    def test_journal_is_written_before_step_invocation(self):
        record = self.begin("CODE")
        state = json.loads((self.state / "state.json").read_text())
        self.assertEqual("RUNNING", state["prs"][self.pid]["execution"]["status"])
        self.assertEqual(record["id"], state["prs"][self.pid]["execution"]["id"])
        attempt_path = self.worker._attempt_path(self.pid, record["id"])
        self.assertEqual("RUNNING", json.loads(attempt_path.read_text())["status"])
        self.assertEqual(0o600, attempt_path.stat().st_mode & 0o777)

    def test_finished_pi_result_from_crash_window_skips_duplicate_coding(self):
        rec = self.begin(launched=True)
        path = self.worker.artifact(self.pid) / f"code-0-{rec['id']}.result.json"
        path.write_text(json.dumps(asdict(self.coding_result(rec["id"]))))
        resumed = self.resumed()
        self.reconcile(resumed)
        self.assertEqual("VERIFY", resumed.entry(self.pid)["stage"])
        self.assertEqual("RECOVERED", resumed.entry(self.pid)["execution"]["status"])
        self.assertEqual(1, len(resumed.entry(self.pid)["coding_results"]))
        self.assertEqual(rec["id"], resumed.entry(self.pid)["latest_coding_attempt"])
        recovered = resumed.entry(self.pid)["last_step_result"]
        self.assertEqual(("SUCCEEDED", "POSITIVE", "COMPLETED"),
                         (recovered["execution_status"], recovered["functional_outcome"],
                          recovered["verdict"]))
        self.assertEqual(rec["id"], recovered["attempt_id"])
        self.coder.execute.assert_not_called()

    def test_configuration_change_does_not_reinterpret_prior_coding_result(self):
        rec = self.begin(launched=True)
        self.worker._admit_agent_attempt(self.pid, "code")
        path = self.worker.artifact(self.pid) / f"code-0-{rec['id']}.result.json"
        path.write_text(json.dumps(asdict(self.coding_result(rec["id"]))))
        self.coder.identity.return_value = {"adapter": "codex", "model": "new-model", "reasoning_effort": "low"}
        again = self.resumed()
        self.assertEqual("new-model", again.agents["code"]["model"])
        self.assertEqual("test-model", again.entry(self.pid)["execution"]["agent_identity"]["model"])
        self.reconcile(again)
        self.assertEqual("VERIFY", again.entry(self.pid)["stage"])
        self.assertEqual("RECOVERED", again.entry(self.pid)["execution"]["status"])
        self.assertEqual(1, again.entry(self.pid)["step_attempt_counts"]["code"])
        self.coder.execute.assert_not_called()

    def test_legacy_coding_result_uses_preupgrade_identity_after_config_change(self):
        rec = self.begin(launched=True)
        self.worker.state.pop("configuration_revisions")
        self.worker.save()
        path = self.worker.artifact(self.pid) / f"code-0-{rec['id']}.result.json"
        path.write_text(json.dumps(asdict(self.coding_result(rec["id"]))))
        self.coder.identity.return_value = {"adapter": "codex", "model": "new-model", "reasoning_effort": "high"}
        again = self.resumed()
        self.assertEqual("test-model", again.state["configuration_revisions"][0]["agents"]["code"]["model"])
        self.reconcile(again)
        self.assertEqual("VERIFY", again.entry(self.pid)["stage"])
        self.coder.execute.assert_not_called()

    def test_completed_result_wrong_attempt_is_rejected(self):
        rec = self.begin(launched=True)
        path = self.worker.artifact(self.pid) / f"code-0-{rec['id']}.result.json"
        path.write_text(json.dumps(asdict(self.coding_result("another-attempt"))))
        resumed = self.resumed()
        with self.assertRaisesRegex(engine.StopWorkflow, "RECOVERY_RESULT_MISMATCH"):
            self.reconcile(resumed)
        self.assertEqual("MANUAL_REQUIRED", resumed.entry(self.pid)["execution"]["recovery"]["decision"])
        self.assertEqual("CODE", resumed.entry(self.pid)["stage"])

    def test_missing_report_blocks_completed_coding_recovery(self):
        rec = self.begin(launched=True)
        result = self.coding_result(rec["id"])
        Path(result.final_report_path).unlink()
        path = self.worker.artifact(self.pid) / f"code-0-{rec['id']}.result.json"
        path.write_text(json.dumps(asdict(result)))
        resumed = self.resumed()
        with self.assertRaisesRegex(engine.StopWorkflow, "RECOVERY_CODING_REPORT_INVALID"):
            self.reconcile(resumed)
        self.coder.execute.assert_not_called()

    def test_tampered_report_blocks_completed_coding_recovery(self):
        rec = self.begin(launched=True)
        result = self.coding_result(rec["id"])
        Path(result.final_report_path).write_text("changed report after completion")
        path = self.worker.artifact(self.pid) / f"code-0-{rec['id']}.result.json"
        path.write_text(json.dumps(asdict(result)))
        resumed = self.resumed()
        with self.assertRaisesRegex(engine.StopWorkflow, "RECOVERY_CODING_REPORT_INVALID"):
            self.reconcile(resumed)
        self.coder.execute.assert_not_called()

    def test_missing_report_metadata_in_legacy_result_is_rejected(self):
        rec = self.begin(launched=True)
        result = asdict(self.coding_result(rec["id"]))
        del result["final_report_path"]
        del result["final_report_sha256"]
        path = self.worker.artifact(self.pid) / f"code-0-{rec['id']}.result.json"
        path.write_text(json.dumps(result))
        resumed = self.resumed()
        with self.assertRaisesRegex(engine.StopWorkflow, "RECOVERY_CODING_REPORT_INVALID"):
            self.reconcile(resumed)
        self.coder.execute.assert_not_called()

    def test_partial_coding_returns_to_planning_and_is_not_repeated(self):
        self.begin(launched=True)
        resumed = self.resumed()
        self.reconcile(resumed)
        entry = resumed.entry(self.pid)
        self.assertEqual("REPLAN", entry["stage"])
        self.assertEqual(1, entry["fixups"])
        self.assertEqual("RECOVERED", entry["execution"]["status"])
        self.assertEqual("PARTIAL_CODING_REPLAN", entry["execution"]["recovery"]["decision"])
        last = entry["last_step_result"]
        self.assertEqual("INTERRUPTED", last["execution_status"])
        self.assertIsNone(last["functional_outcome"])
        self.assertEqual("RECOVERY", last["failure_category"])
        feedback = json.loads((resumed.artifact(self.pid) / "feedback-1.json").read_text())
        self.assertEqual("interrupted_coding", feedback["source"])
        self.assertIn("RECOVERY-001", str(feedback["findings"]))
        self.coder.execute.assert_not_called()
        # Interruption is only reconciled once; a repeated recovery cannot
        # consume another fixup slot or overwrite the previous feedback.
        self.reconcile(resumed)
        self.assertEqual(1, resumed.entry(self.pid)["fixups"])

    def test_previous_process_still_active_blocks_restart(self):
        self.begin(launched=True)
        resumed = self.resumed()
        with self.assertRaisesRegex(engine.StopWorkflow, "RECOVERY_PREVIOUS_PROCESS_ACTIVE"):
            self.reconcile(resumed, process="ACTIVE")
        self.assertEqual("CODE", resumed.entry(self.pid)["stage"])
        self.coder.execute.assert_not_called()

    def test_unknown_process_identity_never_retries(self):
        self.begin(launched=True)
        resumed = self.resumed()
        with self.assertRaisesRegex(engine.StopWorkflow, "RECOVERY_PROCESS_IDENTITY_UNKNOWN"):
            self.reconcile(resumed, process="UNKNOWN")
        self.coder.execute.assert_not_called()

    def test_no_edits_after_launched_coding_remains_ambiguous(self):
        self.begin(launched=True)
        resumed = self.resumed()
        with self.assertRaisesRegex(engine.StopWorkflow, "RECOVERY_CODING_OUTCOME_UNKNOWN"):
            self.reconcile(resumed, snapshot=dict(BASELINE))
        self.assertEqual("CODE", resumed.entry(self.pid)["stage"])
        self.coder.execute.assert_not_called()

    def test_not_launched_can_retry_without_double_execution(self):
        self.begin()
        resumed = self.resumed()
        self.reconcile(resumed, snapshot=dict(BASELINE))
        rec = resumed.entry(self.pid)["execution"]
        self.assertEqual("INTERRUPTED", rec["status"])
        self.assertEqual("CODING_NOT_LAUNCHED_RETRY", rec["recovery"]["decision"])

    def test_read_only_plan_retries_only_after_stable_worktree(self):
        self.begin("PLAN", launched=True)
        resumed = self.resumed()
        self.reconcile(resumed, snapshot=dict(BASELINE))
        self.assertEqual("PLAN", resumed.entry(self.pid)["stage"])
        self.assertEqual("SAFE_STEP_RETRY", resumed.entry(self.pid)["execution"]["recovery"]["decision"])
        result = resumed.entry(self.pid)["last_step_result"]
        self.assertEqual("INTERRUPTED", result["execution_status"])
        self.assertIsNone(result["functional_outcome"])
        self.assertEqual("RECOVERY", result["failure_category"])

    def test_changed_head_before_coding_recovery_blocks(self):
        self.begin(launched=True)
        resumed = self.resumed()
        snapshot = dict(EDITED, head="changed-sha")
        with self.assertRaisesRegex(engine.StopWorkflow, "RECOVERY_HEAD_CHANGED"):
            self.reconcile(resumed, snapshot=snapshot)

    def test_stage_already_advanced_before_terminal_attempt_saved(self):
        rec = self.begin("CODE", launched=True)
        entry = self.worker.entry(self.pid)
        entry["stage"] = "VERIFY"
        entry["coding_results"] = [asdict(self.coding_result(rec["id"]))]
        self.worker.save()
        resumed = self.resumed()
        self.reconcile(resumed)
        self.assertEqual("VERIFY", resumed.entry(self.pid)["stage"])
        self.assertEqual("RECOVERED", resumed.entry(self.pid)["execution"]["status"])
        self.coder.execute.assert_not_called()

    def test_publish_recovery_requires_verified_candidate_not_only_matching_pr(self):
        self.begin("PUBLISH")
        resumed = self.resumed()
        with (patch("codegrinder.recovery_runner.worktree_snapshot", return_value=EDITED),
              patch("codegrinder.publication.prove_publication",
                    side_effect=engine.publication.PublicationError("PUBLISH_VERIFY_EVIDENCE_MISMATCH"))):
            with self.assertRaisesRegex(engine.StopWorkflow, "RECOVERY_PUBLISH_VERIFY_EVIDENCE_MISMATCH"):
                resumed.recover_interrupted()
        self.assertEqual("PUBLISH", resumed.entry(self.pid)["stage"])
        self.assertEqual("MANUAL_REQUIRED", resumed.entry(self.pid)["execution"]["recovery"]["decision"])

    def test_publish_unknown_remote_state_fails_closed(self):
        self.begin("PUBLISH")
        resumed = self.resumed()
        with (patch("codegrinder.recovery_runner.worktree_snapshot", return_value=EDITED),
              patch("codegrinder.publication.prove_publication", return_value=("a" * 40, None)),
              patch.object(engine, "modified_paths", return_value={"src/file.py"}),
              patch("codegrinder.publication.confirm",
                    side_effect=engine.publication.PublicationError("PUBLISH_CONFIRMATION_TIMEOUT"))):
            with self.assertRaisesRegex(engine.StopWorkflow, "RECOVERY_PUBLISH_CONFIRMATION_TIMEOUT"):
                resumed.recover_interrupted()

    def test_intercepted_publication_failure_stops_with_retained_failed_attempt(self):
        entry = self.worker.entry(self.pid)
        entry["stage"] = "VERIFY"
        self.worker.save()
        self.worker.transition(
            self.pid, "PUBLISH", "all configured checks passed"
        )
        pr = next(
            item for item in self.worker.config["prs"]
            if item["id"] == self.pid
        )
        stderr = io.StringIO()
        with (
            patch.object(engine, "worktree_snapshot", return_value=dict(BASELINE)),
            patch.object(
                self.worker, "prepare",
                return_value=(self.wt, self.worker._branch(self.pid)),
            ),
            patch.object(
                self.worker, "publish",
                side_effect=engine.publication.PublicationError(
                    "QUALIFICATION_PUBLICATION_INTERCEPTED"
                ),
            ),
        ):
            with self.assertRaisesRegex(
                publication.PublicationError,
                "QUALIFICATION_PUBLICATION_INTERCEPTED",
            ):
                self.worker.advance(pr)
        with contextlib.redirect_stderr(stderr):
            self.worker.stop(
                self.pid,
                "PublicationError: QUALIFICATION_PUBLICATION_INTERCEPTED",
            )
        entry = self.worker.entry(self.pid)
        self.assertEqual("STOPPED", entry["stage"])
        self.assertEqual(
            "PublicationError: QUALIFICATION_PUBLICATION_INTERCEPTED",
            entry["stopped_reason"],
        )
        publish_transitions = [
            item for item in entry["history"]
            if isinstance(item, dict) and item.get("to") == "PUBLISH"
        ]
        self.assertEqual(1, len(publish_transitions))
        self.assertEqual(
            {
                "from": "PUBLISH",
                "to": "STOPPED",
                "reason": (
                    "PublicationError: QUALIFICATION_PUBLICATION_INTERCEPTED"
                ),
            },
            {
                key: entry["history"][-1].get(key)
                for key in ("from", "to", "reason")
            },
        )
        execution = entry["execution"]
        self.assertEqual("PUBLISH", execution["stage"])
        self.assertEqual("FAILED", execution["status"])
        self.assertEqual(
            "QUALIFICATION_PUBLICATION_INTERCEPTED",
            execution.get("reason_code"),
        )
        step_result = execution.get("step_result")
        self.assertEqual(execution["id"], step_result["attempt_id"])
        self.assertEqual("PUBLISH", step_result["stage"])
        self.assertEqual("FAILED", step_result["execution_status"])
        self.assertIsNone(step_result["functional_outcome"])
        self.assertIsNone(step_result["verdict"])
        self.assertEqual("PROTOCOL", step_result["failure_category"])
        self.assertEqual(
            "QUALIFICATION_PUBLICATION_INTERCEPTED",
            step_result["error_code"],
        )
        audit_path = self.worker._attempt_path(self.pid, execution["id"])
        audit = json.loads(audit_path.read_text(encoding="utf-8"))
        self.assertEqual(execution, audit)
        self.assertEqual(
            "STOP: PublicationError: QUALIFICATION_PUBLICATION_INTERCEPTED",
            stderr.getvalue().splitlines()[0],
        )

    def test_legacy_incomplete_stage_cannot_relaunch_code(self):
        ent = self.worker.entry(self.pid)
        ent["stage"] = "CODE"
        self.worker.save()
        with self.assertRaisesRegex(engine.StopWorkflow, "RECOVERY_LEGACY_STATE"):
            self.worker.recover_interrupted()

    def test_run_checks_recovery_before_preflight(self):
        self.begin(launched=True)
        resumed = self.resumed()
        with patch("codegrinder.recovery_runner.process_status", return_value="ACTIVE"), \
             patch.object(resumed, "preflight") as preflight, \
             patch.object(resumed, "process") as process, \
             contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(2, resumed.run())
        preflight.assert_not_called()
        process.assert_not_called()

    def test_snapshot_fingerprints_real_changed_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            wt = Path(tmp)
            (wt / "file.txt").write_text("version 1")
            def fake_git(_wd, *args):
                if args[0] == "rev-parse":
                    return "sha"
                if args[0] == "status":
                    return " M file.txt"
                if args[0] == "ls-files":
                    return "file.txt\0"
                return ""
            first = worktree_snapshot(wt, fake_git)
            (wt / "file.txt").write_text("version 2")
            second = worktree_snapshot(wt, fake_git)
            self.assertNotEqual(first["fingerprint"], second["fingerprint"])
            self.assertTrue(second["dirty"])

    def test_snapshot_rejects_symlink_escape(self):
        with tempfile.TemporaryDirectory() as outside, tempfile.TemporaryDirectory() as source:
            root = Path(source)
            (root / "link").symlink_to(Path(outside), target_is_directory=True)
            (Path(outside) / "file").write_text("private")
            def fake_git(_wd, *args):
                if args[0] == "rev-parse":
                    return "sha"
                if args[0] == "status":
                    return " M link/file"
                if args[0] == "ls-files":
                    return "link/file\0"
                return ""
            with self.assertRaisesRegex(Exception, "RECOVERY_PATH_ESCAPES_WORKTREE"):
                worktree_snapshot(root, fake_git)

    def test_process_identity_ties_pid_to_this_boot(self):
        actual = process_identity(os.getpid())
        if not actual["boot_id"] or not actual["start_ticks"]:
            self.skipTest("Linux /proc not available on this runner")
        self.assertEqual("ACTIVE", process_status(actual))
        self.assertEqual("UNKNOWN", process_status({"pid": 1}))


    def test_interrupted_preparation_without_launched_worker_can_retry(self):
        self.worker._begin_attempt(self.pid, "PLAN")
        resumed = self.resumed()
        resumed.recover_interrupted()
        rec = resumed.entry(self.pid)["execution"]
        self.assertEqual("INTERRUPTED", rec["status"])
        self.assertEqual("PREPARATION_RETRY", rec["recovery"]["decision"])

    def test_missing_process_identity_after_launch_blocks(self):
        record = self.begin("CODE")
        record["launch_state"] = "LAUNCHING"
        self.worker._save_attempt(self.pid)
        resumed = self.resumed()
        with self.assertRaisesRegex(engine.StopWorkflow, "RECOVERY_CODING_PROCESS_UNKNOWN"):
            self.reconcile(resumed)
        self.coder.execute.assert_not_called()

    def test_changed_files_outside_allowed_scope_block_replan(self):
        self.begin(launched=True)
        resumed = self.resumed()
        with patch("codegrinder.recovery_runner.process_status", return_value="EXITED"), \
             patch("codegrinder.recovery_runner.worktree_snapshot", return_value=EDITED), \
             patch.object(engine, "modified_paths", return_value={"secrets/outside.py"}):
            with self.assertRaisesRegex(engine.StopWorkflow, "RECOVERY_SCOPE_VIOLATION"):
                resumed.recover_interrupted()
        self.assertEqual("CODE", resumed.entry(self.pid)["stage"])

    def test_tampered_journal_blocks_without_invocation(self):
        rec = self.begin(launched=True)
        self.worker._attempt_path(self.pid, rec["id"]).unlink()
        resumed = self.resumed()
        with self.assertRaisesRegex(
            engine.StopWorkflow, "RECOVERY_ATTEMPT_OBSERVATION_INVALID",
        ):
            self.reconcile(resumed)
        self.coder.execute.assert_not_called()

    def test_read_only_worktree_change_blocks_retry(self):
        self.begin("PLAN", launched=True)
        resumed = self.resumed()
        with self.assertRaisesRegex(engine.StopWorkflow, "RECOVERY_WORKTREE_CHANGED"):
            self.reconcile(resumed, snapshot=EDITED)

    def test_review_with_dirty_worktree_is_not_replayed(self):
        self.begin("REVIEW", launched=True)
        resumed = self.resumed()
        baseline = dict(BASELINE, dirty=True)
        rec = resumed.entry(self.pid)["execution"]
        rec["baseline"] = baseline
        resumed._save_attempt(self.pid)
        with self.assertRaisesRegex(engine.StopWorkflow, "RECOVERY_READONLY_STEP_DIRTY"):
            self.reconcile(resumed, snapshot=baseline)

    def test_interrupted_verification_can_repeat_unchanged_deterministic_checks(self):
        self.begin("VERIFY")
        resumed = self.resumed()
        self.reconcile(resumed, snapshot=dict(BASELINE))
        self.assertEqual("VERIFY", resumed.entry(self.pid)["stage"])
        self.assertEqual("SAFE_STEP_RETRY", resumed.entry(self.pid)["execution"]["recovery"]["decision"])

    def test_selected_run_refuses_interrupted_verify_while_ordinary_run_reconciles(self):
        old = self.begin("VERIFY")
        old_id = old["id"]
        audit_path = self.worker._attempt_path(self.pid, old_id)
        audit_before = audit_path.read_bytes()
        state_before = (self.state / "state.json").read_bytes()
        attempts_before = sorted((self.state / "attempts" / self.pid).iterdir())
        artifact_dir = self.worker.artifact(self.pid)
        artifacts_before = (
            sorted(artifact_dir.rglob("*")) if artifact_dir.exists() else []
        )

        with (
            patch.object(self.worker, "preflight") as preflight,
            patch.object(self.worker, "process") as process,
            patch.object(self.worker, "recover_interrupted") as recover,
            patch.object(
                self.worker.logs, "emit", wraps=self.worker.logs.emit,
            ) as emit,
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()) as stderr,
        ):
            self.assertEqual(2, self.worker.run(pr_id=self.pid))
        preflight.assert_not_called()
        process.assert_not_called()
        recover.assert_not_called()
        events = [
            (call.args[0], call.kwargs.get("state"), call.kwargs.get("disposition"))
            for call in emit.call_args_list
        ]
        self.assertIn(
            ("RECOVERY_OVERRIDE_REQUESTED", "PREFLIGHT", "BLOCKED"), events,
        )
        self.assertIn(("WORKFLOW_FINISH", "STOPPED", "FAILED"), events)
        self.assertIn("RECOVERY_REQUIRED", stderr.getvalue())
        self.assertIn(old_id, stderr.getvalue())
        self.assertEqual(audit_before, audit_path.read_bytes())
        self.assertEqual(state_before, (self.state / "state.json").read_bytes())
        self.assertEqual(
            attempts_before, sorted((self.state / "attempts" / self.pid).iterdir()),
        )
        entry = self.worker.entry(self.pid)
        self.assertEqual(1, entry["attempt_counter"])
        self.assertEqual(old_id, entry["execution"]["id"])
        self.assertEqual("RUNNING", entry["execution"]["status"])
        self.assertIsNone(entry.get("published_head"))
        self.assertIsNone(entry.get("pr_number"))
        self.assertFalse((self.state / "fixtures").exists())
        self.assertEqual(
            artifacts_before,
            sorted(artifact_dir.rglob("*")) if artifact_dir.exists() else [],
        )

        resumed = self.resumed()
        emitted: list[tuple[str, dict]] = []

        def record_emit(event, **kwargs):
            emitted.append((event, dict(kwargs)))
            return original_emit(event, **kwargs)

        original_emit = resumed.logs.emit
        with (
            patch(
                "codegrinder.recovery_runner.worktree_snapshot",
                return_value=dict(BASELINE),
            ),
            patch.object(engine, "worktree_snapshot", return_value=dict(BASELINE)),
            patch.object(resumed, "preflight"),
            patch.object(resumed, "reconcile_completed"),
            patch.object(
                resumed, "prepare", return_value=(self.wt, f"prflow/{self.pid}"),
            ),
            patch.object(
                resumed, "verify",
                side_effect=engine.StopWorkflow("TEST_VERIFY_BOUNDARY_STOP"),
            ),
            patch.object(resumed.logs, "emit", side_effect=record_emit),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()) as stderr,
        ):
            self.assertEqual(2, resumed.run())
        self.assertIn("TEST_VERIFY_BOUNDARY_STOP", stderr.getvalue())
        entry = resumed.entry(self.pid)
        new_record = entry["execution"]
        new_id = new_record["id"]
        self.assertEqual(2, entry["attempt_counter"])
        self.assertEqual("PR-001-00000002", new_id)
        self.assertNotEqual(old_id, new_id)
        old_audit = json.loads(audit_path.read_text(encoding="utf-8"))
        self.assertEqual(old_id, old_audit["id"])
        self.assertEqual("VERIFY", old_audit["stage"])
        self.assertEqual("INTERRUPTED", old_audit["status"])
        self.assertEqual(
            "SAFE_STEP_RETRY", old_audit["recovery"]["decision"],
        )
        new_audit_path = resumed._attempt_path(self.pid, new_id)
        self.assertTrue(new_audit_path.is_file())
        new_audit = json.loads(new_audit_path.read_text(encoding="utf-8"))
        self.assertEqual(new_id, new_audit["id"])
        self.assertEqual(new_id, audit_path.parent.joinpath(f"{new_id}.json").stem)
        old_finish = next(
            index for index, (event, kwargs) in enumerate(emitted)
            if event == "ATTEMPT_FINISH"
            and kwargs.get("disposition") == "INTERRUPTED"
        )
        new_start = next(
            index for index, (event, _kwargs) in enumerate(emitted)
            if event == "ATTEMPT_START"
        )
        self.assertLess(old_finish, new_start)

    def test_ordinary_run_still_refuses_changed_verify_pin_and_unsafe_process(self):
        old = self.begin("VERIFY")
        old_id = old["id"]
        audit_dir = self.state / "attempts" / self.pid
        audit_path = self.worker._attempt_path(self.pid, old_id)
        with (
            patch(
                "codegrinder.recovery_runner.worktree_snapshot",
                return_value=dict(EDITED),
            ),
            patch.object(self.worker, "preflight") as preflight,
            patch.object(self.worker, "process") as process,
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()) as stderr,
        ):
            self.assertEqual(2, self.worker.run())
        preflight.assert_not_called()
        process.assert_not_called()
        self.assertIn("RECOVERY_WORKTREE_CHANGED", stderr.getvalue())
        entry = self.worker.entry(self.pid)
        self.assertEqual(1, entry["attempt_counter"])
        self.assertEqual("VERIFY", entry["stage"])
        self.assertEqual(
            "MANUAL_REQUIRED", entry["execution"]["recovery"]["decision"],
        )
        self.assertEqual([audit_path], sorted(audit_dir.iterdir()))
        blocked_audit = json.loads(audit_path.read_text(encoding="utf-8"))
        self.assertEqual(old_id, blocked_audit["id"])
        self.assertEqual("VERIFY", blocked_audit["stage"])
        self.assertEqual(
            "MANUAL_REQUIRED", blocked_audit["recovery"]["decision"],
        )
        self.assertFalse(
            (self.state / "attempts" / self.pid / "PR-001-00000002.json")
            .exists(),
        )

        # Recreate a clean disposable checkpoint with a live worker identity;
        # ordinary run must refuse it before any admission or new attempt.
        self.worker.state["prs"].clear()
        self.worker.save()
        self.worker = self.resumed()
        self.begin("VERIFY", launched=True)
        live_id = self.worker.entry(self.pid)["execution"]["id"]
        live_audit = self.worker._attempt_path(self.pid, live_id)
        self.worker.logs.close()
        resumed = self.resumed()
        with (
            patch(
                "codegrinder.recovery_runner.process_status",
                return_value="ACTIVE",
            ),
            patch(
                "codegrinder.recovery_runner.worktree_snapshot",
                return_value=dict(BASELINE),
            ),
            patch.object(resumed, "preflight") as preflight,
            patch.object(resumed, "process") as process,
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()) as stderr,
        ):
            self.assertEqual(2, resumed.run())
        preflight.assert_not_called()
        process.assert_not_called()
        self.assertIn("RECOVERY_PREVIOUS_PROCESS_ACTIVE", stderr.getvalue())
        live_entry = resumed.entry(self.pid)
        self.assertEqual(1, live_entry["attempt_counter"])
        self.assertEqual(live_id, live_entry["execution"]["id"])
        self.assertEqual(
            "MANUAL_REQUIRED", live_entry["execution"]["recovery"]["decision"],
        )
        live_audit_record = json.loads(live_audit.read_text(encoding="utf-8"))
        self.assertEqual(live_id, live_audit_record["id"])
        self.assertEqual(
            "MANUAL_REQUIRED", live_audit_record["recovery"]["decision"],
        )
        self.assertFalse(
            (resumed.state_dir / "attempts" / self.pid / "PR-001-00000002.json")
            .exists(),
        )

    def test_partially_modified_fixup_returns_to_planning_again(self):
        self.worker.entry(self.pid)["fixups"] = 1
        self.worker.entry(self.pid)["active_plan"] = "plan-fixup-1.md"
        self.begin("CODE_FIXUP", launched=True)
        resumed = self.resumed()
        self.reconcile(resumed)
        ent = resumed.entry(self.pid)
        self.assertEqual("REPLAN", ent["stage"])
        self.assertEqual(2, ent["fixups"])
        self.assertEqual("interrupted_coding", json.loads(
            (resumed.artifact(self.pid) / "feedback-2.json").read_text()
        )["source"])

    def test_replan_with_preexisting_partial_edits_can_be_retried(self):
        self.begin("REPLAN", launched=True)
        rec = self.worker.entry(self.pid)["execution"]
        rec["baseline"] = dict(EDITED)
        self.worker._save_attempt(self.pid)
        resumed = self.resumed()
        self.reconcile(resumed, snapshot=dict(EDITED))
        self.assertEqual("REPLAN", resumed.entry(self.pid)["stage"])
        self.assertEqual("SAFE_STEP_RETRY", resumed.entry(self.pid)["execution"]["recovery"]["decision"])

    def test_saved_attempt_coding_result_is_recovered(self):
        rec = self.begin(launched=True)
        rec["result"] = asdict(self.coding_result(rec["id"]))
        self.worker._save_attempt(self.pid)
        resumed = self.resumed()
        self.reconcile(resumed)
        self.assertEqual("VERIFY", resumed.entry(self.pid)["stage"])
        self.coder.execute.assert_not_called()

    def test_malformed_attempt_scoped_result_is_rejected(self):
        rec = self.begin(launched=True)
        path = self.worker.artifact(self.pid) / f"code-0-{rec['id']}.result.json"
        path.write_text("{malformed")
        resumed = self.resumed()
        with self.assertRaisesRegex(engine.StopWorkflow, "RECOVERY_RESULT_INVALID"):
            self.reconcile(resumed)

    def test_recover_saved_plan_transition_without_new_agent(self):
        self.begin("PLAN", launched=True)
        self.worker._persist_handoff(self.pid, "plan.md", (
            "## Scope\n" + "Explanation. " * 30
            + "\n## Steps\n## Tests\n## Decision Matrix\n## Stop Conditions\n"
        ).encode("utf-8"))
        entry = self.worker.entry(self.pid)
        entry["stage"] = "CODE"
        entry["active_plan"] = "plan.md"
        self.worker.save()
        resumed = self.resumed()
        self.reconcile(resumed, snapshot=dict(BASELINE))
        self.assertEqual("RECOVERED", resumed.entry(self.pid)["execution"]["status"])
        self.assertEqual("COMMITTED_TRANSITION_RECONCILED",
                         resumed.entry(self.pid)["execution"]["recovery"]["decision"])
        self.coder.execute.assert_not_called()

    def test_recovery_refuses_mutated_prompt_or_manifest(self):
        for field in ("path", "manifest_path"):
            with self.subTest(field=field):
                record = self.begin("CODE", launched=True)
                self.worker._persist_step_prompt(self.pid, "code", self.coder, None, "Frozen prompt", [])
                Path(record["prompt_input"][field]).write_text("tampered", encoding="utf-8")
                resumed = self.resumed()
                with self.assertRaisesRegex(engine.StopWorkflow, "RECOVERY_PROMPT_EVIDENCE_INVALID"):
                    self.reconcile(resumed)
                self.coder.execute.assert_not_called()
                self.worker._finish_attempt(self.pid, "INTERRUPTED", "TEST_NEXT_ATTEMPT")

    def test_recovery_refuses_unpinned_legacy_plan_transition(self):
        self.begin("PLAN", launched=True)
        (self.worker.artifact(self.pid) / "plan.md").write_text(
            "## Scope\n" + "Explanation. " * 30
            + "\n## Steps\n## Tests\n## Decision Matrix\n## Stop Conditions\n"
        )
        entry = self.worker.entry(self.pid)
        entry.update(stage="CODE", active_plan="plan.md")
        self.worker.save()
        resumed = self.resumed()
        with self.assertRaisesRegex(engine.StopWorkflow, "RECOVERY_PLAN_EVIDENCE_INVALID"):
            self.reconcile(resumed, snapshot=dict(BASELINE))
        self.coder.execute.assert_not_called()

    def test_recover_saved_review_pass_without_second_review(self):
        self.begin("REVIEW", launched=True)
        entry = self.worker.entry(self.pid)
        entry["stage"] = "WAIT_MERGE"
        entry["accepted_head"] = "abc123"
        self.worker.save()
        resumed = self.resumed()
        self.reconcile(resumed, snapshot=dict(BASELINE))
        self.assertEqual("RECOVERED", resumed.entry(self.pid)["execution"]["status"])
        self.assertEqual("WAIT_MERGE", resumed.entry(self.pid)["stage"])
        result = resumed.entry(self.pid)["last_step_result"]
        self.assertEqual(("SUCCEEDED", "POSITIVE", "PASS"),
                         (result["execution_status"], result["functional_outcome"], result["verdict"]))

    def test_recover_published_stage_with_saved_evidence_and_remote_match(self):
        self.begin("PUBLISH")
        entry = self.worker.entry(self.pid)
        entry.update({
            "stage": "REVIEW", "pr_number": 42,
            "published_head": "a" * 40, "pr_url": "https://example.invalid/owner/repo/pull/42",
        })
        self.worker.save()
        resumed = self.resumed()
        evidence = {"number": 42, "headRefOid": "a" * 40, "baseRefName": "main", "url": entry["pr_url"]}
        with patch("codegrinder.recovery_runner.RecoveryCoordinator.confirmed_publication",
                   return_value=(evidence, "a" * 40)) as confirm:
            resumed.recover_interrupted()
        confirm.assert_called_once()
        self.assertEqual("RECOVERED", resumed.entry(self.pid)["execution"]["status"])

    def failed_preflight(self, *, legacy=False, stopped=True):
        """Reproduce PLAN success followed by a pre-admission CODE failure."""
        self.begin("PLAN")
        self.worker._admit_agent_attempt(self.pid, "plan")
        plan = ("## Scope\n" + "Verified implementation design. " * 18
                + "\n## Steps\n## Tests\n## Decision Matrix\n## Stop Conditions\n")
        self.worker._persist_handoff(self.pid, "plan.md", plan.encode("utf-8"))
        entry = self.worker.entry(self.pid)
        entry["active_plan"] = "plan.md"
        self.worker._record_step_result(self.pid, stage="PLAN", outcome="POSITIVE", verdict="READY")
        self.worker.transition(self.pid, "CODE")
        self.worker._finish_attempt(self.pid, "SUCCEEDED")
        pr = self.worker.config["prs"][0]
        self.coder.preflight.return_value = PreflightResult.failed("MODEL_PROBE_INVALID_OUTPUT")
        with (
            patch.object(self.worker, "prepare", return_value=(self.wt, f"prflow/{self.pid}")),
            patch.object(engine, "worktree_snapshot", return_value=dict(BASELINE)),
            patch.object(self.worker, "_advance_stage",
                         side_effect=lambda *_: self.worker._preflight_selected("code", self.coder)),
            self.assertRaisesRegex(engine.StopWorkflow, "ADAPTER_PREFLIGHT_FAILED") as failure,
        ):
            self.worker.advance(pr)
        message = str(failure.exception)
        self.assertIn("reason=MODEL_PROBE_INVALID_OUTPUT", message)
        self.assertIn("JSON", message)
        self.assertNotIn("authentication", message)
        self.assertNotIn("supported reasoning levels", message)
        record = entry["execution"]
        self.assertEqual("MODEL_PROBE_INVALID_OUTPUT", record["preflight_reason"])
        self.assertEqual("PROTOCOL", record["step_result"]["failure_category"])
        self.assertEqual("NOT_STARTED", record["launch_state"])
        if legacy:
            # Match the pre-fix durable format, including its generic category.
            record.pop("preflight_reason")
            for result in (record["step_result"], entry["last_step_result"],
                           entry["step_results"][-1]):
                result["failure_category"] = "ENVIRONMENT"
            self.worker._save_attempt(self.pid)
            message = ("ADAPTER_PREFLIGHT_FAILED: phase=code adapter=pi model=deepseek-flash "
                       "reasoning_effort=high reason=MODEL_PROBE_INVALID_OUTPUT; check the selected "
                       "provider/model's supported reasoning levels and authentication")
        if stopped:
            with contextlib.redirect_stderr(io.StringIO()):
                self.worker.stop(self.pid, "StopWorkflow: " + message)
        self.coder.execute.assert_not_called()
        return record

    def retry_preflight(self, worker, *, snapshot=BASELINE, branch=None):
        with (
            patch.object(engine, "git", return_value=branch or f"prflow/{self.pid}"),
            patch("codegrinder.recovery_runner.worktree_snapshot", return_value=dict(snapshot)),
            engine.single_runner(worker.state_dir),
        ):
            worker.recover_interrupted()

    def test_legacy_stopped_preflight_reuses_original_plan_without_consuming_attempt(self):
        record = self.failed_preflight(legacy=True)
        old_id = record["id"]
        audit = self.worker._attempt_path(self.pid, old_id)
        original_audit = audit.read_bytes()
        plan = self.worker.artifact(self.pid) / "plan.md"
        original_plan = plan.read_bytes()
        resumed = self.resumed()
        self.retry_preflight(resumed)
        entry = resumed.entry(self.pid)
        self.assertEqual("CODE", entry["stage"])
        self.assertEqual({"plan": 1, "code": 0, "review": 0}, entry["step_attempt_counts"])
        self.assertEqual("FAILED", entry["execution"]["status"])
        self.assertEqual(original_audit, audit.read_bytes())
        self.assertEqual(original_plan, plan.read_bytes())
        # Crash/restart before a new attempt must repeat the locked proof.
        again = self.resumed()
        with self.assertRaisesRegex(engine.StopWorkflow, "FAILED_ATTEMPT_REQUIRES_RECONCILIATION"):
            again._begin_attempt(self.pid, "CODE")
        self.retry_preflight(again)
        self.coder.execute.side_effect = lambda task: self.coding_result(task.attempt_id)
        with (
            patch.object(again, "prepare", return_value=(self.wt, f"prflow/{self.pid}")),
            patch.object(engine, "worktree_snapshot", return_value=dict(BASELINE)),
        ):
            again.advance(again.config["prs"][0])
        self.coder.execute.assert_called_once()
        entry = again.entry(self.pid)
        self.assertEqual("VERIFY", entry["stage"])
        self.assertEqual({"plan": 1, "code": 1, "review": 0}, entry["step_attempt_counts"])
        self.assertEqual("PR-001-00000003", entry["execution"]["id"])
        self.assertEqual(original_audit, audit.read_bytes())
        self.assertEqual(original_plan, plan.read_bytes())

    def test_retry_preflight_crash_before_stopped_transition(self):
        record = self.failed_preflight(stopped=False)
        resumed = self.resumed()
        self.retry_preflight(resumed)
        self.assertEqual("CODE", resumed.entry(self.pid)["stage"])
        self.assertEqual(record["id"], resumed.entry(self.pid)["execution"]["id"])
        self.assertEqual("PR-001-00000003", resumed._begin_attempt(self.pid, "CODE")["id"])

    def test_retry_preflight_rejects_changed_worktree_or_branch(self):
        self.failed_preflight()
        for snapshot, branch in ((EDITED, None), (BASELINE, "another-branch")):
            with self.subTest(branch=branch, snapshot=snapshot):
                resumed = self.resumed()
                with self.assertRaisesRegex(engine.StopWorkflow, "RECOVERY_PREFLIGHT_WORKTREE_CHANGED"):
                    self.retry_preflight(resumed, snapshot=snapshot, branch=branch)
                self.assertEqual("STOPPED", resumed.entry(self.pid)["stage"])
        self.coder.execute.assert_not_called()

    def test_retry_preflight_requires_exact_journal(self):
        record = self.failed_preflight()
        path = self.worker._attempt_path(self.pid, record["id"])
        changed = {**record, "finished_at": "different"}
        path.write_text(json.dumps(changed))
        resumed = self.resumed()
        with self.assertRaisesRegex(engine.StopWorkflow, "RECOVERY_PREFLIGHT_AUDIT_MISMATCH"):
            self.retry_preflight(resumed)
        self.assertEqual(changed, json.loads(path.read_text()))
        self.coder.execute.assert_not_called()

    def test_retry_preflight_requires_pinned_plan(self):
        self.failed_preflight()
        (self.worker.artifact(self.pid) / "plan.md").write_text("changed")
        resumed = self.resumed()
        with self.assertRaisesRegex(engine.StopWorkflow, "RECOVERY_PREFLIGHT_PLAN_INVALID"):
            self.retry_preflight(resumed)
        self.coder.execute.assert_not_called()

    def test_retry_preflight_refuses_admitted_or_launched_attempt(self):
        record = self.failed_preflight()
        entry = self.worker.entry(self.pid)
        entry["step_attempt_counts"]["code"] = 1
        entry["step_attempt_admissions"].append(
            {"attempt_id": record["id"], "stage": "CODE", "step": "code", "number": 1}
        )
        self.worker.save()
        resumed = self.resumed()
        with self.assertRaisesRegex(engine.StopWorkflow, "RECOVERY_PREFLIGHT_ADMISSION_UNPROVEN"):
            self.retry_preflight(resumed)
        record["launch_state"] = "LAUNCHING"
        self.worker._save_attempt(self.pid)
        resumed = self.resumed()
        with self.assertRaisesRegex(engine.StopWorkflow, "RECOVERY_PREFLIGHT_LAUNCH_UNPROVEN"):
            self.retry_preflight(resumed)
        self.coder.execute.assert_not_called()

    def test_retry_preflight_does_not_override_operator_hold(self):
        self.failed_preflight()
        resumed = self.resumed()
        resumed.config["prs"][0]["status"] = "BLOCKED"
        self.retry_preflight(resumed)
        self.assertEqual("STOPPED", resumed.entry(self.pid)["stage"])
        self.coder.execute.assert_not_called()

    def ready_for_verification(self):
        self.begin("PLAN")
        self.worker._admit_agent_attempt(self.pid, "plan")
        plan = ("## Scope\n" + "Verified implementation design. " * 18
                + "\n## Steps\n## Tests\n## Decision Matrix\n## Stop Conditions\n")
        self.worker._persist_handoff(self.pid, "plan.md", plan.encode("utf-8"))
        entry = self.worker.entry(self.pid)
        entry["active_plan"] = "plan.md"
        self.worker._record_step_result(self.pid, stage="PLAN", outcome="POSITIVE", verdict="READY")
        self.worker.transition(self.pid, "CODE")
        self.worker._finish_attempt(self.pid, "SUCCEEDED")
        coding = self.begin("CODE", launched=True)
        self.worker._admit_agent_attempt(self.pid, "code")
        result = asdict(self.coding_result(coding["id"]))
        coding["result"] = result
        entry["coding_results"] = [result]
        entry["latest_coding_attempt"] = coding["id"]
        self.worker._record_step_result(self.pid, stage="CODE", outcome="POSITIVE", verdict="COMPLETED")
        self.worker.transition(self.pid, "VERIFY")
        self.worker._finish_attempt(self.pid, "SUCCEEDED")

    def stopped_verification(self, *, stopped=True, code="VERIFY_CHECK_UNCLASSIFIED"):
        """Create the legacy durable shape of an actually completed CODE + failed VERIFY."""
        self.ready_for_verification()
        failed = self.begin("VERIFY")
        failed["baseline"] = dict(EDITED)
        self.worker._record_step_result(self.pid, stage="VERIFY", execution_status="FAILED",
                                        failure_category="PROTOCOL" if code == "VERIFY_CHECK_UNCLASSIFIED" else "ENVIRONMENT",
                                        error_code=code)
        self.worker._finish_attempt(self.pid, "FAILED", code)
        if stopped:
            with contextlib.redirect_stderr(io.StringIO()):
                self.worker.stop(self.pid, "StepExecutionError: " + code)
        # Historical logs had no persisted exit status. They must not be
        # promoted to a verdict or overwritten when retrying.
        (self.worker.artifact(self.pid) / "check-0.stdout").write_text("legacy coverage report")
        return failed

    def test_legacy_verify_retry_preserves_code_plan_and_history_then_replans(self):
        from test_coverage_checks import COMMAND, REPORT
        failed = self.stopped_verification()
        old_id = failed["id"]
        entry = self.worker.entry(self.pid)
        audit = self.worker._attempt_path(self.pid, old_id)
        old_audit = audit.read_bytes()
        code_audit = self.worker._attempt_path(self.pid, entry["latest_coding_attempt"])
        old_code_audit = code_audit.read_bytes()
        plan = self.worker.artifact(self.pid) / "plan.md"
        old_plan = plan.read_bytes()
        legacy_log = self.worker.artifact(self.pid) / "check-0.stdout"
        resumed = self.resumed()
        self.retry_preflight(resumed, snapshot=EDITED)
        self.assertEqual("VERIFY", resumed.entry(self.pid)["stage"])
        self.assertEqual({"plan": 1, "code": 1, "review": 0}, resumed.entry(self.pid)["step_attempt_counts"])
        # A restart before the retry revalidates evidence, never consumes an
        # agent slot, and never replaces the old attempt record.
        again = self.resumed()
        with self.assertRaisesRegex(engine.StopWorkflow, "FAILED_ATTEMPT_REQUIRES_RECONCILIATION"):
            again._begin_attempt(self.pid, "VERIFY")
        self.retry_preflight(again, snapshot=EDITED)
        pr = again.config["prs"][0]
        # The fixture's pinned sample roadmap is deliberately small. Use
        # the actual observed command/report at the verification boundary.
        pr["checks"] = [COMMAND]
        def check_run(command, cwd, **kwargs):
            self.assertEqual(["bash", "-lc", COMMAND], command)
            self.assertEqual(self.wt, cwd)
            base = kwargs["output_base"]
            base.with_suffix(".stdout").write_text(REPORT)
            base.with_suffix(".stderr").write_text("test result: ok")
            return subprocess.CompletedProcess(command, 1, REPORT, "test result: ok")
        with (
            patch.object(again, "prepare", return_value=(self.wt, f"prflow/{self.pid}")),
            patch.object(engine, "worktree_snapshot", return_value=dict(EDITED)),
            patch.object(engine, "modified_paths", return_value={"src/file.py"}),
            patch.object(engine, "run", side_effect=check_run) as run,
            contextlib.redirect_stderr(io.StringIO()),
        ):
            again.advance(pr)
        run.assert_called_once()
        self.coder.execute.assert_not_called()
        entry = again.entry(self.pid)
        self.assertEqual("REPLAN", entry["stage"])
        self.assertEqual(1, entry["fixups"])
        self.assertEqual({"plan": 1, "code": 1, "review": 0}, entry["step_attempt_counts"])
        self.assertEqual(("SUCCEEDED", "NEGATIVE", "CHECKS_FAILED"),
                         tuple(entry["last_step_result"][k] for k in ("execution_status", "functional_outcome", "verdict")))
        feedback = json.loads((again.artifact(self.pid) / "feedback-1.json").read_text())
        finding = feedback["findings"][0]
        self.assertEqual("COVERAGE_BELOW_THRESHOLD", finding["reason"])
        self.assertEqual(1559, finding["coverage"]["covered_lines"])
        self.assertEqual("68.23%", finding["coverage"]["reported_percent"])
        self.assertEqual(1, finding["exit_code"])
        self.assertEqual(REPORT, Path(finding["stdout_path"]).read_text())
        self.assertEqual("legacy coverage report", legacy_log.read_text())
        self.assertEqual(old_audit, audit.read_bytes())
        self.assertEqual(old_code_audit, code_audit.read_bytes())
        self.assertEqual(old_plan, plan.read_bytes())

    def test_verify_retry_rejects_changed_tree_plan_report_or_journal(self):
        for fault, code in (
            ("tree", "WORKTREE_CHANGED"), ("branch", "WORKTREE_CHANGED"),
            ("plan", "PLAN_INVALID"), ("report", "CODING_EVIDENCE_INVALID"),
            ("coding_journal", "CODING_EVIDENCE_INVALID"),
            ("verify_journal", "AUDIT_MISMATCH"),
        ):
            with self.subTest(fault=fault):
                self.setUp()
                failed = self.stopped_verification()
                entry = self.worker.entry(self.pid)
                if fault == "plan":
                    (self.worker.artifact(self.pid) / "plan.md").write_text("tampered")
                elif fault == "report":
                    Path(entry["coding_results"][-1]["final_report_path"]).write_text("tampered")
                elif fault == "coding_journal":
                    self.worker._attempt_path(self.pid, entry["latest_coding_attempt"]).unlink()
                elif fault == "verify_journal":
                    self.worker._attempt_path(self.pid, failed["id"]).write_text("{}")
                resumed = self.resumed()
                expected = (
                    "RECOVERY_ATTEMPT_OBSERVATION_INVALID"
                    if fault == "verify_journal" else "RECOVERY_VERIFY_" + code
                )
                with self.assertRaisesRegex(engine.StopWorkflow, expected):
                    self.retry_preflight(resumed, snapshot=BASELINE if fault == "tree" else EDITED,
                                         branch="different" if fault == "branch" else None)
                self.assertEqual("STOPPED", resumed.entry(self.pid)["stage"])
                self.coder.execute.assert_not_called()

    def test_verify_retry_crash_window_and_roadmap_hold(self):
        record = self.stopped_verification(stopped=False)
        resumed = self.resumed()
        resumed.config["prs"][0]["status"] = "BLOCKED"
        self.retry_preflight(resumed, snapshot=EDITED)
        with self.assertRaisesRegex(engine.StopWorkflow, "FAILED_ATTEMPT_REQUIRES_RECONCILIATION"):
            resumed._begin_attempt(self.pid, "VERIFY")
        resumed.config["prs"][0]["status"] = "PENDING"
        self.retry_preflight(resumed, snapshot=EDITED)
        self.assertEqual(record["id"], resumed.entry(self.pid)["execution"]["id"])
        self.assertNotEqual(record["id"], resumed._begin_attempt(self.pid, "VERIFY")["id"])

    def test_verify_signal_or_legacy_environment_failure_requires_reconciliation(self):
        for rc in (None, 124, 137, -9):
            with self.subTest(rc=rc):
                self.setUp()
                record = self.stopped_verification(code="VERIFY_ENVIRONMENT_FAILURE")
                if rc is not None:
                    record["verify_failure"] = {"index": 0, "exit_code": rc,
                                                "reason": "VERIFY_ENVIRONMENT_FAILURE"}
                    self.worker._save_attempt(self.pid)
                resumed = self.resumed()
                with self.assertRaisesRegex(engine.StopWorkflow, "RECOVERY_VERIFY_CHECK_EVIDENCE_INVALID"):
                    self.retry_preflight(resumed, snapshot=EDITED)
                self.assertEqual("STOPPED", resumed.entry(self.pid)["stage"])
                self.coder.execute.assert_not_called()

    def legacy_runner_stop(self):
        """Published fixup, third check, no streams or verify_failure (D06-PRE-A0)."""
        self.setUp(pid="D06-PRE-A0", legacy_runner=True)
        pid, worker = self.pid, self.worker
        entry = worker.entry(pid)
        head = "a" * 40
        entry.update(attempt_counter=34, fixups=1, published_head=head, pr_number=193,
                     pr_url="https://example.invalid/test/repo/pull/193")
        self.begin("REPLAN")
        worker._admit_agent_attempt(pid, "plan")
        plan = ("## Scope\n" + "Verified implementation design. " * 18
                + "\n## Steps\n## Tests\n## Decision Matrix\n## Stop Conditions\n")
        worker._persist_handoff(pid, "plan-fixup-1.md", plan.encode())
        entry["active_plan"] = "plan-fixup-1.md"
        worker._record_step_result(pid, stage="REPLAN", outcome="POSITIVE", verdict="READY")
        worker.transition(pid, "CODE_FIXUP")
        worker._finish_attempt(pid, "SUCCEEDED")
        coding = self.begin("CODE_FIXUP", launched=True)
        worker._admit_agent_attempt(pid, "code")
        report = report_path(worker.artifact(pid), phase="fixup", fixup_number=1, attempt_id=coding["id"])
        result = asdict(self.coding_result(coding["id"]))
        result.update(phase="fixup", final_report_path=str(report),
                      final_report_sha256=persist_report(report, "Complete fixup"))
        coding["result"] = result
        entry.update(coding_results=[result], latest_coding_attempt=coding["id"])
        worker._record_step_result(pid, stage="CODE_FIXUP", outcome="POSITIVE", verdict="COMPLETED")
        worker.transition(pid, "VERIFY")
        worker._finish_attempt(pid, "SUCCEEDED")
        record = self.begin("VERIFY")
        record["baseline"] = dict(EDITED, head=head)
        record["started_at"] = "2026-12-26T17:33:00+00:00"
        self.assertEqual("D06-PRE-A0-00000037", record["id"])
        base = worker._check_output_base(pid, 2, record["id"])
        directory = check_artifacts.create(base)
        code = "VERIFY_RUNNER_FAILED"
        meta = {
            "classification": "ENVIRONMENT", "index": 2, "reason": code,
            "command": worker.config["prs"][0]["checks"][2], "exit_code": None,
            "stdout_path": str(base.with_suffix(".stdout")), "stderr_path": str(base.with_suffix(".stderr")),
            "artifact_dir": str(directory),
        }
        engine.atomic_json(base.with_suffix(".json"), meta)
        worker._record_step_result(pid, stage="VERIFY", execution_status="FAILED",
                                   failure_category="ENVIRONMENT", error_code=code)
        with patch.object(engine, "utcnow", return_value="2026-12-26T19:33:04+00:00"):
            worker._finish_attempt(pid, "FAILED", code)
            worker.stop(pid, f'StepExecutionError: {code}: CHECK-2 (roadmap Checks[2]) exit_code=N/A; '
                        f'command and result="{base}.json"; stdout="{base}.stdout"; stderr="{base}.stderr"; '
                        f'artifacts="{directory}"')
        info = dict(number=193, url=entry["pr_url"], headRefOid=head, headRefName=f"prflow/{pid}",
                    baseRefName="main", state="OPEN", isCrossRepository=False)
        return record, base, info

    def test_d06_legacy_runner_retry_rechecks_open_pr_then_restarts_all_checks(self):
        record, base, info = self.legacy_runner_stop()
        old_journal = self.worker._attempt_path(self.pid, record["id"])
        old = old_journal.read_bytes(), base.with_suffix(".json").read_bytes()
        hint = engine.recovery_guidance.entry_hint(self.pid, self.worker.entry(self.pid))
        self.assertEqual("grind run --conf out/grind.toml", hint.command(("--conf", "out/grind.toml")))
        self.assertFalse(verification_recovery.operator_candidate(self.worker.entry(self.pid)))
        snapshot = record["baseline"]
        for _ in range(2):  # including a crash after the stage was restored
            worker = self.resumed()
            with self.verify_correction_context(snapshot, remote=snapshot["head"]), \
                    patch.object(publication, "lookup_pr", return_value=info) as lookup:
                worker.recover_interrupted()
                lookup.assert_called_once()
                self.assertEqual("VERIFY", worker.entry(self.pid)["stage"])
        counts = dict(worker.entry(self.pid)["step_attempt_counts"])
        with (patch.object(worker, "prepare", return_value=(self.wt, info["headRefName"])),
              patch.object(engine, "worktree_snapshot", return_value=snapshot),
              patch.object(engine, "modified_paths", return_value={"src/file.py"}),
              patch.object(engine, "run", return_value=subprocess.CompletedProcess([], 0, "", "")) as run):
            worker.advance(worker.config["prs"][0])
        entry = worker.entry(self.pid)
        self.assertEqual([c.args[0][-1] for c in run.call_args_list],
                         [check_command(d) for d in worker.config["prs"][0]["checks"]])
        self.assertEqual(entry["latest_verify_attempt"], "D06-PRE-A0-00000038")
        self.assertEqual("PUBLISH", entry["stage"])
        self.assertEqual((193, snapshot["head"], 1, counts),
                         (entry["pr_number"], entry["published_head"], entry["fixups"], entry["step_attempt_counts"]))
        self.assertEqual(old, (old_journal.read_bytes(), base.with_suffix(".json").read_bytes()))
        self.assertFalse(base.with_suffix(".stdout").exists())
        self.coder.execute.assert_not_called()

    def test_legacy_runner_stop_refuses_incomplete_or_conflicting_proof(self):
        for fault in ("lock", "duration", "scope", "output", "metadata", "command", "pr", "active", "symlink"):
            with self.subTest(fault=fault):
                record, base, info = self.legacy_runner_stop()
                snapshot = record["baseline"]
                meta_path = base.with_suffix(".json")
                if fault == "duration":
                    record["started_at"] = record["finished_at"]
                    self.worker._save_attempt(self.pid)
                if fault == "scope":
                    info["baseRefName"] = "other"
                if fault == "pr":
                    info["headRefOid"] = "b" * 40
                if fault == "output":
                    base.with_suffix(".stdout").touch()
                if fault == "metadata":
                    meta_path.unlink()
                if fault == "command":
                    engine.atomic_json(meta_path, dict(json.loads(meta_path.read_bytes()), command="true"))
                if fault == "symlink":
                    meta_path.rename(base)
                    meta_path.symlink_to(base)
                resumed = self.resumed()
                with self.verify_correction_context(snapshot, remote=snapshot["head"]), \
                        patch.object(publication, "lookup_pr", return_value=info), \
                        patch.object(verification_recovery, "_legacy_idle", return_value=fault != "active"), \
                        contextlib.ExitStack() as stack:
                    if fault == "lock":
                        stack.enter_context(patch.object(engine.runner_lock, "require",
                                                         side_effect=engine.runner_lock.RunnerLockError()))
                    with self.assertRaisesRegex(engine.StopWorkflow, "RECOVERY_VERIFY_CHECK_EVIDENCE_INVALID"):
                        resumed.recover_interrupted()
                self.assertEqual("STOPPED", resumed.entry(self.pid)["stage"])

    def test_new_check_timeout_is_typed_preserves_logs_and_revalidates_exit(self):
        self.ready_for_verification()
        worker, pid = self.worker, self.pid
        pr = worker.config["prs"][0]
        pr["checks"] = ["printf private-output; printf private-error >&2; exec sleep 30", "false"]
        worker.config["command_timeout_seconds"] = 1
        snapshot = dict(EDITED, head="a"*40)
        with (patch.object(worker, "prepare", return_value=(self.wt, f"prflow/{pid}")),
              patch.object(engine, "worktree_snapshot", return_value=snapshot),
              patch.object(engine, "modified_paths", return_value={"src/file.py"}),
              self.assertRaisesRegex(engine.StepExecutionError, "VERIFY_CHECK_TIMEOUT") as exc):
            worker.advance(pr)
        worker.stop(pid, f"StepExecutionError: {exc.exception}")
        entry = worker.entry(pid)
        record = entry["execution"]
        base = worker._check_output_base(pid, 0, record["id"])
        meta = json.loads(base.with_suffix(".json").read_bytes())
        self.assertTrue(meta["process_group_exited"])
        self.assertEqual(1, meta["timeout_seconds"])
        self.assertEqual(record["process"], meta["process"])
        self.assertIsNone(meta["exit_code"])
        self.assertEqual("ENVIRONMENT", record["step_result"]["failure_category"])
        self.assertIsNone(record["step_result"]["verdict"])
        self.assertFalse((base.parent / "check-1.json").exists())
        self.assertEqual("private-output", base.with_suffix(".stdout").read_text())
        self.assertEqual("private-error", base.with_suffix(".stderr").read_text())
        self.assertNotIn("private-", json.dumps(entry))
        self.assertFalse(verification_recovery.operator_candidate(entry))
        hint = engine.recovery_guidance.entry_hint(pid, entry)
        self.assertEqual("VERIFY_RETRY_PENDING", hint.code)
        self.assertIn("CHECK-0", hint.message)
        self.assertIsNone(engine.recovery_guidance.entry_hint(pid, entry, observed="ACTIVE").command())
        self.assertIsNone(engine.recovery_guidance.entry_hint(pid, entry, observed="UNKNOWN").command())
        with self.verify_correction_context(snapshot):
            original = base.with_suffix(".json").read_bytes()
            base.with_suffix(".json").write_bytes(original + b" ")
            with self.assertRaisesRegex(engine.StopWorkflow, "RECOVERY_VERIFY_CHECK_EVIDENCE_INVALID"):
                worker.recover_interrupted()
            base.with_suffix(".json").write_bytes(original)
            for status in ("ACTIVE", "UNKNOWN"):
                with patch("codegrinder.recovery.process_status", return_value=status), \
                        self.assertRaisesRegex(engine.StopWorkflow, "RECOVERY_VERIFY_CHECK_EVIDENCE_INVALID"):
                    worker.recover_interrupted()
                self.assertEqual("STOPPED", entry["stage"])
            worker.recover_interrupted()
            self.assertEqual("VERIFY", entry["stage"])
            worker.recover_interrupted()
            self.assertNotEqual(record["id"], worker._begin_attempt(pid, "VERIFY")["id"])
        self.coder.execute.assert_not_called()

    def test_crash_before_verify_launch_identity_is_not_a_safe_retry(self):
        self.begin("VERIFY")
        self.worker._update_attempt(self.pid, launch_state="LAUNCHING")
        with self.assertRaisesRegex(engine.StopWorkflow, "RECOVERY_AGENT_PROCESS_UNKNOWN"):
            self.reconcile(self.resumed(), snapshot=BASELINE)

    def test_legacy_worktree_busy_probe_never_terminates_the_process(self):
        start = datetime.fromtimestamp(1000, UTC)
        finish = datetime.fromtimestamp(2000, UTC)
        with subprocess.Popen(["sleep", "30"], cwd=self.wt) as process:
            try:
                self.assertFalse(verification_recovery._legacy_idle(
                    self.wt, self.worker.artifact(self.pid), start, finish))
                self.assertIsNone(process.poll())
            finally:
                process.kill()

    def test_legacy_protected_process_requires_unambiguous_start_outside_attempt(self):
        start = datetime.fromtimestamp(1000, UTC)
        finish = datetime.fromtimestamp(2000, UTC)
        proc = self.repo / "proc"
        (proc / "1129").mkdir(parents=True)
        (proc / "stat").write_text("btime 500\n")

        def idle():
            return verification_recovery._legacy_idle(self.wt, self.worker.artifact(self.pid), start, finish)

        with (patch.object(verification_recovery, "Path", side_effect=lambda p: self.repo / p.lstrip("/")),
              patch.object(Path, "readlink", side_effect=PermissionError) as readlink,
              patch("codegrinder.recovery.process_identity") as identity,
              patch.object(os, "sysconf", return_value=100)):
            for ticks, expected in (("100", True), ("49999", False), ("60000", False),
                                    ("150000", False), ("160000", True), (None, False)):
                with self.subTest(ticks=ticks):
                    identity.return_value = {"start_ticks": ticks}
                    self.assertEqual(expected, idle())
            identity.return_value = {"start_ticks": "100"}
            (proc / "stat").write_text("missing boot time\n")
            self.assertFalse(idle())
            (proc / "stat").write_text("btime 500\n")
            readlink.side_effect = [PermissionError(), self.wt / "bin"]
            self.assertFalse(idle())

    def test_verify_runner_failure_not_automatically_retried(self):
        self.stopped_verification(code="VERIFY_RUNNER_FAILED")
        resumed = self.resumed()
        self.retry_preflight(resumed, snapshot=EDITED)
        self.assertEqual("STOPPED", resumed.entry(self.pid)["stage"])
        self.coder.execute.assert_not_called()

    def test_failed_unresolved_attempt_cannot_be_restarted(self):
        record = self.begin("CODE")
        record["status"] = "FAILED"
        self.worker._save_attempt(self.pid)
        resumed = self.resumed()
        with self.assertRaisesRegex(engine.StopWorkflow, "RECOVERY_FAILED_ATTEMPT"):
            resumed.recover_interrupted()



    def completed_verify(self, *, code=verification_recovery.CODE, structured=False):
        failed = self.stopped_verification(code=code)
        baseline = dict(EDITED, head="a" * 40)
        failed["baseline"] = baseline
        environment = code == verification_recovery.ENVIRONMENT_CODE
        rc = 2 if environment else 1
        failed["verify_failure"] = {"index": 0, "exit_code": rc, "reason": code}
        self.worker._save_attempt(self.pid)
        pr = self.worker.config["prs"][0]
        declaration = pr["checks"][0]
        base = self.worker._check_output_base(self.pid, 0, failed["id"])
        meta = {
            "index": 0, "command": check_command(declaration), "exit_code": rc,
            "classification": "ENVIRONMENT" if environment else "UNKNOWN", "reason": code,
            "stdout_path": str(base.with_suffix(".stdout")),
            "stderr_path": str(base.with_suffix(".stderr")),
            **({"execution_scope": "host-only"} if is_host_only_check(declaration) else {}),
        }
        if structured:
            directory = check_artifacts.create(base)
            report = {"version": 1, "exit_code": rc,
                      "outcome": "ENVIRONMENT_FAILURE" if environment else "UNKNOWN",
                      "reason_code": "PROVISIONING_FAILED_POSTGRES_START" if environment else "UNCLASSIFIED"}
            result_path = directory / "result.json"
            result_path.write_text(json.dumps(report))
            result_path.chmod(0o600)
            meta.update(check_artifacts.fields(base, rc))
        base.with_suffix(".json").write_text(json.dumps(meta))
        base.with_suffix(".stdout").write_text("Provisioning failed" if environment else "Unclassified test report")
        base.with_suffix(".stderr").write_text("")
        return failed, baseline, base

    @contextlib.contextmanager
    def verify_correction_context(self, snapshot, *, remote=None):
        def fake_git(_wt, *args):
            if args == ("branch", "--show-current"):
                return f"prflow/{self.pid}"
            if args in (("ls-files", "--unmerged"),
                        ("diff", "--cached", "--no-renames", "--name-only", "-z")):
                return ""
            raise AssertionError(args)

        with (engine.single_runner(self.state),
              patch.object(engine, "git", side_effect=fake_git),
              patch.object(engine, "modified_paths", return_value={"src/file.py"}),
              patch("codegrinder.recovery_runner.worktree_snapshot", return_value=dict(snapshot)),
              patch.object(publication, "origin_repository", return_value="example.invalid/test/repo"),
              patch.object(publication, "remote_head", return_value=remote),
              patch.object(publication, "lookup_pr", return_value=None)):
            yield

    def test_explicit_verify_correction_preserves_failed_evidence_and_resumes_once(self):
        failed, snapshot, base = self.completed_verify()
        audit = self.worker._attempt_path(self.pid, failed["id"])
        original = audit.read_bytes()
        logs = {p: p.read_bytes() for p in base.parent.iterdir()}
        counts = dict(self.worker.entry(self.pid)["step_attempt_counts"])
        correction = b"Diagnosed JUnit result matching defect; repair the qualification harness."
        worker = self.resumed()
        with self.verify_correction_context(snapshot):
            with (patch.object(worker, "preflight"), patch.object(worker, "reconcile_completed"),
                  patch.object(worker, "process", return_value=0) as process):
                self.assertEqual(0, worker.resume(pr_id=self.pid, prompt=correction))
                process.assert_called_once()
            entry = worker.entry(self.pid)
            self.assertEqual("REPLAN", entry["stage"])
            self.assertEqual("FAILED", entry["last_step_result"]["execution_status"])
            self.assertEqual(1, entry["fixups"])
            self.assertEqual(counts, entry["step_attempt_counts"])
            receipt = entry[verification_recovery.KEY]
            self.assertEqual(failed["id"], receipt["attempt_id"])
            feedback = worker._load_feedback(self.pid, 1, role="current_feedback")
            self.assertEqual(verification_recovery.SOURCE, feedback["source"])
            self.assertIn(correction.decode(), feedback["findings"][0]["required_fix"])
            self.assertEqual(original, audit.read_bytes())
            self.assertEqual(logs, {p: p.read_bytes() for p in base.parent.iterdir()})
            # Restart after durable admission, before the fresh plan. The
            # same pinned correction is consumed, never allocated twice.
            again = self.resumed()
            again.recover_interrupted()
            self.assertEqual(receipt, again.entry(self.pid)[verification_recovery.KEY])
            new = again._begin_attempt(self.pid, "REPLAN")
            self.assertEqual(receipt, new["verification_correction_from"])
            self.assertNotEqual(failed["id"], new["id"])
            self.assertEqual(1, again.entry(self.pid)["fixups"])
            self.assertEqual(counts, again.entry(self.pid)["step_attempt_counts"])
            self.assertNotIn(verification_recovery.KEY, again.entry(self.pid))
            self.assertEqual(original, audit.read_bytes())
        self.coder.execute.assert_not_called()

    def test_explicit_environment_verify_correction_preserves_structured_host_only_failure(self):
        # DPOD-A's repository-owned host-only gate returned a valid v1
        # ENVIRONMENT_FAILURE report even though its implementation was wrong.
        self.setUp(host_only=True)
        failed, snapshot, base = self.completed_verify(
            code=verification_recovery.ENVIRONMENT_CODE, structured=True,
        )
        self.assertFalse(verification_recovery.blocker_source(failed))
        audit = self.worker._attempt_path(self.pid, failed["id"])
        original_audit = audit.read_bytes()
        logs = {p: p.read_bytes() for p in base.parent.rglob("*") if p.is_file()}
        counts = dict(self.worker.entry(self.pid)["step_attempt_counts"])
        correction = b"Podman 4.9.3 volume metadata lacks a native ID. Fix resource-kind-specific identity."
        worker = self.resumed()
        with self.verify_correction_context(snapshot):
            with (patch.object(worker, "preflight"), patch.object(worker, "reconcile_completed"),
                  patch.object(worker, "process", return_value=0) as process):
                self.assertEqual(0, worker.resume(pr_id=self.pid, prompt=correction))
                process.assert_called_once()
            entry = worker.entry(self.pid)
            self.assertEqual("REPLAN", entry["stage"])
            self.assertEqual(failed["step_result"], entry["last_step_result"])
            self.assertEqual("FAILED", entry["last_step_result"]["execution_status"])
            self.assertEqual("ENVIRONMENT", entry["last_step_result"]["failure_category"])
            self.assertIsNone(entry["last_step_result"]["functional_outcome"])
            self.assertEqual(1, entry["fixups"])
            self.assertEqual(counts, entry["step_attempt_counts"])
            receipt = entry[verification_recovery.KEY]
            self.assertEqual(failed["id"], receipt["attempt_id"])
            feedback = worker._load_feedback(self.pid, 1, role="current_feedback")
            finding = feedback["findings"][0]
            self.assertEqual("Completed check returned exit 2; classification remains ENVIRONMENT.",
                             finding["description"])
            self.assertEqual("ENVIRONMENT", finding["check"]["classification"])
            self.assertEqual("host-only", finding["check"]["execution_scope"])
            self.assertEqual("./build.sh --intg", finding["check"]["command"])
            self.assertEqual("VALID", finding["check"]["check_protocol"]["status"])
            self.assertEqual("ENVIRONMENT_FAILURE", finding["check"]["check_protocol"]["report"]["outcome"])
            self.assertIn(correction.decode(), finding["required_fix"])
            self.assertEqual(original_audit, audit.read_bytes())
            self.assertEqual(logs, {p: p.read_bytes() for p in base.parent.rglob("*") if p.is_file()})
            again = self.resumed()
            again.recover_interrupted()
            self.assertEqual(receipt, again.entry(self.pid)[verification_recovery.KEY])
            new = again._begin_attempt(self.pid, "REPLAN")
            self.assertEqual(receipt, new["verification_correction_from"])
            self.assertNotEqual(failed["id"], new["id"])
            self.assertEqual(1, again.entry(self.pid)["fixups"])
            self.assertEqual(counts, again.entry(self.pid)["step_attempt_counts"])
            self.assertEqual(original_audit, audit.read_bytes())
            self.assertEqual(logs, {p: p.read_bytes() for p in base.parent.rglob("*") if p.is_file()})
        self.coder.execute.assert_not_called()

    def test_environment_verify_correction_rejects_changed_protocol_and_retry_stays_verify(self):
        failed, snapshot, base = self.completed_verify(
            code=verification_recovery.ENVIRONMENT_CODE, structured=True,
        )
        pr = self.worker.config["prs"][0]
        metadata = base.with_suffix(".json")
        original = metadata.read_bytes()
        report = check_artifacts.path_for(base) / "result.json"
        original_report = report.read_bytes()
        before = (self.state / "state.json").read_bytes()
        with self.verify_correction_context(snapshot):
            with self.assertRaisesRegex(ValueError, "CORRECTION_REQUIRED"):
                verification_recovery.admit(self.worker, pr)
            for change in ({"classification": "UNKNOWN"}, {"reason": verification_recovery.CODE},
                           {"exit_code": 1}):
                metadata.write_text(json.dumps(dict(json.loads(original), **change)))
                with self.assertRaisesRegex(ValueError, "CHECK_EVIDENCE_INVALID"):
                    verification_recovery.admit(self.worker, pr, correction=b"Repair")
            metadata.write_bytes(original)
            modified_report = dict(json.loads(original_report), outcome="TEST_FAILURE")
            report.write_text(json.dumps(modified_report))
            # A valid but contradictory report must not be adopted even if
            # the check JSON is modified to contain the new report's pin.
            metadata.write_text(json.dumps(dict(json.loads(original), **check_artifacts.fields(base, 2))))
            with self.assertRaisesRegex(ValueError, "CHECK_EVIDENCE_INVALID"):
                verification_recovery.admit(self.worker, pr, correction=b"Repair")
            report.write_bytes(original_report)
            metadata.write_bytes(original)
            self.assertEqual(before, (self.state / "state.json").read_bytes())
            self.assertFalse(verification_recovery.blocker_source(failed))
            self.worker.recover_interrupted()
            entry = self.worker.entry(self.pid)
            self.assertEqual("VERIFY", entry["stage"])
            self.assertEqual(0, entry["fixups"])
            self.assertNotIn(verification_recovery.KEY, entry)
        self.coder.execute.assert_not_called()

    def test_environment_verify_correction_refuses_unsupported_exit_and_tampered_report(self):
        failed, snapshot, base = self.completed_verify(
            code=verification_recovery.ENVIRONMENT_CODE, structured=True,
        )
        entry = self.worker.entry(self.pid)
        failure = failed["verify_failure"]
        for rc in (None, 0, 124, 125, 126, 127, 137, -9, True):
            failure["exit_code"] = rc
            self.assertFalse(verification_recovery.operator_candidate(entry))
        failure["exit_code"] = 2
        failed.pop("verify_failure")
        self.assertFalse(verification_recovery.operator_candidate(entry))
        failed["verify_failure"] = failure
        self.assertTrue(verification_recovery.operator_candidate(entry))
        pr = self.worker.config["prs"][0]
        with self.verify_correction_context(snapshot):
            verification_recovery.admit(self.worker, pr, correction=b"Repair")
            report = check_artifacts.path_for(base) / "result.json"
            report.write_text(json.dumps(dict(json.loads(report.read_text()), reason_code="CHANGED")))
            again = self.resumed()
            with self.assertRaisesRegex(engine.StopWorkflow, "CHECK_EVIDENCE_INVALID"):
                again.recover_interrupted()
            self.assertEqual("REPLAN", again.entry(self.pid)["stage"])
            self.assertEqual(failed["id"], again.entry(self.pid)["execution"]["id"])
        self.coder.execute.assert_not_called()

    def test_explicit_verify_correction_refuses_missing_prompt_and_changed_evidence(self):
        failed, snapshot, base = self.completed_verify()
        pr = self.worker.config["prs"][0]
        before = (self.state / "state.json").read_bytes()
        with self.verify_correction_context(snapshot):
            with self.assertRaisesRegex(ValueError, "CORRECTION_REQUIRED"):
                verification_recovery.admit(self.worker, pr)
            # No prompt or state write is allowed before live proof.
            with self.assertRaisesRegex(ValueError, "CORRECTION_UNEXPECTED|CHECK_EVIDENCE_INVALID"):
                meta = json.loads(base.with_suffix(".json").read_text())
                base.with_suffix(".json").write_text(json.dumps(dict(meta, exit_code=2)))
                verification_recovery.admit(self.worker, pr, correction=b"Repair")
            self.assertEqual(before, (self.state / "state.json").read_bytes())
            base.with_suffix(".json").write_text(json.dumps(meta))
        with self.verify_correction_context(dict(snapshot, fingerprint="changed")):
            with self.assertRaisesRegex(engine.StopWorkflow, "WORKTREE_CHANGED"):
                verification_recovery.admit(self.worker, pr, correction=b"Repair")
        with self.verify_correction_context(snapshot, remote="a" * 40):
            with self.assertRaisesRegex(ValueError, "UNRECORDED_PUBLICATION"):
                verification_recovery.admit(self.worker, pr, correction=b"Repair")
        self.assertEqual(before, (self.state / "state.json").read_bytes())
        with self.verify_correction_context(snapshot):
            verification_recovery.admit(self.worker, pr, correction=b"Repair")
            base.with_suffix(".stdout").write_text("Changed evidence")
            again = self.resumed()
            with self.assertRaisesRegex(engine.StopWorkflow, "CORRECTION_EVIDENCE_CHANGED"):
                again.recover_interrupted()
            self.assertEqual("REPLAN", again.entry(self.pid)["stage"])
            self.assertEqual(failed["id"], again.entry(self.pid)["execution"]["id"])
        self.coder.execute.assert_not_called()

    def test_explicit_verify_correction_refuses_budget_exhaustion_and_noncompleted_checks(self):
        failed, snapshot, _ = self.completed_verify()
        pr = self.worker.config["prs"][0]
        self.worker.attempt_limits["plan"] = 1
        with self.verify_correction_context(snapshot):
            with self.assertRaisesRegex(engine.AttemptBudgetBlocked, "MAX_ATTEMPTS_REACHED"):
                verification_recovery.admit(self.worker, pr, correction=b"Repair")
        self.assertEqual("STOPPED", self.worker.entry(self.pid)["stage"])
        self.assertNotIn(verification_recovery.KEY, self.worker.entry(self.pid))
        for rc in (0, 124, 126, 127, 137, -9):
            failed["verify_failure"]["exit_code"] = rc
            self.assertFalse(verification_recovery.operator_candidate(self.worker.entry(self.pid)))


    def test_explicit_verify_correction_requires_lock_and_exclusive_eligible_checkpoint(self):
        _, snapshot, _ = self.completed_verify()
        pr = self.worker.config["prs"][0]
        entry = self.worker.entry(self.pid)
        before = (self.state / "state.json").read_bytes()
        with self.assertRaisesRegex(ValueError, "RUNNER_LOCK_REQUIRED"):
            verification_recovery.admit(self.worker, pr, correction=b"Repair")
        with self.verify_correction_context(snapshot):
            # An unresolved checkpoint belonging to another PR cannot be
            # silently superseded by a correction for this candidate.
            other = self.worker.entry("PR-002")
            other["stage"] = "STOPPED"
            # entry() persists newly created checkpoints. Persist the
            # intentional conflicting fixture and compare against that
            # exact state, then explicitly restore the original fixture.
            self.worker.save()
            conflicting = (self.state / "state.json").read_bytes()
            with self.assertRaisesRegex(ValueError, "RESUME_OTHER_PR_ACTIVE"):
                verification_recovery.admit(self.worker, pr, correction=b"Repair")
            self.assertEqual(conflicting, (self.state / "state.json").read_bytes())
            self.assertEqual("STOPPED", other["stage"])
            del self.worker.state["prs"]["PR-002"]
            self.worker.save()
            self.assertEqual(before, (self.state / "state.json").read_bytes())
            entry["stage"] = "VERIFY"
            with self.assertRaisesRegex(ValueError, "RESUME_VERIFY_STOP_INVALID"):
                verification_recovery.admit(self.worker, pr, correction=b"Repair")
            entry["stage"] = "STOPPED"
            pr["fixtures"] = ["borrowed-service"]
            with self.assertRaisesRegex(ValueError, "LIFECYCLE_UNSUPPORTED"):
                verification_recovery.admit(self.worker, pr, correction=b"Repair")
            pr.pop("fixtures")
            with contextlib.redirect_stderr(io.StringIO()) as output:
                self.assertEqual(2, self.worker.resume(pr_id=self.pid))
            self.assertIn("RESUME_VERIFY_CORRECTION_REQUIRED", output.getvalue())
        self.assertEqual(before, (self.state / "state.json").read_bytes())
        self.assertNotIn(verification_recovery.KEY, entry)
        self.coder.execute.assert_not_called()

    def test_explicit_verify_correction_refuses_untrusted_check_output(self):
        _, snapshot, base = self.completed_verify()
        pr = self.worker.config["prs"][0]
        before = (self.state / "state.json").read_bytes()
        stdout = base.with_suffix(".stdout")
        original = stdout.read_bytes()
        with self.verify_correction_context(snapshot):
            stdout.unlink()
            with self.assertRaisesRegex(ValueError, "PROMPT_ARTIFACT_UNREADABLE"):
                verification_recovery.admit(self.worker, pr, correction=b"Repair")
            target = self.repo / "unrelated-output"
            target.write_bytes(original)
            stdout.symlink_to(target)
            with self.assertRaisesRegex(ValueError, "RESUME_VERIFY_CHECK_PATH_INVALID"):
                verification_recovery.admit(self.worker, pr, correction=b"Repair")
            self.assertEqual(original, target.read_bytes())
            stdout.unlink()
            stdout.write_bytes(original)
        self.assertEqual(before, (self.state / "state.json").read_bytes())
        self.assertEqual("STOPPED", self.worker.entry(self.pid)["stage"])
        self.assertNotIn(verification_recovery.KEY, self.worker.entry(self.pid))
        self.coder.execute.assert_not_called()

    def test_explicit_verify_correction_rejects_missing_or_duplicate_admission(self):
        failed, snapshot, _ = self.completed_verify()
        pr = self.worker.config["prs"][0]
        with self.verify_correction_context(snapshot):
            with self.assertRaisesRegex(engine.StopWorkflow, "CORRECTION_ADMISSION_REQUIRED"):
                self.worker._begin_attempt(self.pid, "REPLAN")
            verification_recovery.admit(self.worker, pr, correction=b"Repair")
            entry = self.worker.entry(self.pid)
            receipt = entry[verification_recovery.KEY]
            before = (self.state / "state.json").read_bytes()
            with self.assertRaisesRegex(ValueError, "ALREADY_ADMITTED"):
                verification_recovery.admit(self.worker, pr, correction=b"Different repair")
            with self.assertRaisesRegex(engine.StopWorkflow, "CORRECTION_STAGE_INVALID"):
                self.worker._begin_attempt(self.pid, "VERIFY")
            # The transition must be supported by the exact saved history,
            # not merely by the current stage and pending receipt.
            saved_event = dict(entry["history"][-1])
            entry["history"][-1]["reason"] = "unrelated transition"
            with self.assertRaisesRegex(ValueError, "CORRECTION_HISTORY_INVALID"):
                verification_recovery.admit(self.worker, pr)
            entry["history"][-1] = saved_event
            self.assertEqual(before, (self.state / "state.json").read_bytes())
            self.assertEqual(receipt, entry[verification_recovery.KEY])
            self.assertEqual(1, entry["fixups"])
            self.assertEqual(failed["id"], entry["execution"]["id"])
            # Once the authentic history is available the same receipt
            # remains eligible, without allocating another correction.
            self.worker.recover_interrupted()
            self.assertEqual(receipt, entry[verification_recovery.KEY])
            self.assertEqual(1, entry["fixups"])
        self.coder.execute.assert_not_called()



if __name__ == "__main__":
    unittest.main()
