"""Tests for timestamped, rotating, independently configured log destinations."""
from __future__ import annotations

import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from codegrinder.config import ConfigurationError, load_config
from codegrinder.coding_reports import persist_report, report_path
from codegrinder.engine import Controller
from codegrinder.interfaces import CodingResult, PreflightResult
from codegrinder.run_logging import LoggingSettings, WorkflowEventLogger, safe_error_code, short_finding

SAMPLE = Path(__file__).resolve().parents[1] / "examples" / "roadmap.v2.md"


class TestLogging(unittest.TestCase):
    def test_default_uses_files_and_stdout_with_identical_event(self):
        with tempfile.TemporaryDirectory() as temp:
            state = Path(temp) / "state"
            captured = io.StringIO()
            with contextlib.redirect_stdout(captured):
                logs = WorkflowEventLogger(state)
                logs.emit("STEP_START", pr_id="PR-001", step="plan", state="PLAN",
                          disposition="STARTED")
                logs.emit("STEP_FINISH", pr_id="PR-001", step="plan", state="PLAN",
                          disposition="SUCCEEDED", duration_ms=14)
                logs.close()
            logfile = next((state / "logs" / "PR-001").glob("*.log"))
            self.assertIn(logs.stamp, logfile.name)
            self.assertEqual(0o600, logfile.stat().st_mode & 0o777)
            self.assertEqual(0o700, logfile.parent.stat().st_mode & 0o777)
            self.assertEqual(2, len(logfile.read_text().splitlines()))
            self.assertEqual(logfile.read_text(), captured.getvalue())
            self.assertIn("pr=PR-001 step=plan state=PLAN disposition=SUCCEEDED", captured.getvalue())
            self.assertIn("duration_ms=14", captured.getvalue())

    def test_structured_execution_status_and_functional_outcome_are_separate(self):
        with tempfile.TemporaryDirectory() as temp:
            logs = WorkflowEventLogger(
                Path(temp), LoggingSettings(stdout=False, files=True),
            )
            logs.emit(
                "STEP_RESULT", pr_id="PR-001", step="review", state="REVIEW",
                disposition="SUCCEEDED", execution_status="SUCCEEDED",
                outcome="NEGATIVE", verdict="CHANGES_REQUIRED",
            )
            logs.emit(
                "STEP_RESULT", pr_id="PR-001", step="verify", state="VERIFY",
                disposition="FAILED", execution_status="FAILED",
                failure_category="ENVIRONMENT", error_code="DISK_FULL",
            )
            logs.close()
            recorded = next((Path(temp) / "logs" / "PR-001").glob("*.log")).read_text()
            self.assertIn(
                "disposition=SUCCEEDED execution_status=SUCCEEDED outcome=NEGATIVE "
                "verdict=CHANGES_REQUIRED", recorded,
            )
            self.assertIn(
                "disposition=FAILED error_code=DISK_FULL execution_status=FAILED "
                "failure_category=ENVIRONMENT", recorded,
            )
            self.assertNotIn("outcome=FAILED", recorded)

    def test_stdout_only_does_not_create_file_directories(self):
        with tempfile.TemporaryDirectory() as temp:
            state = Path(temp) / "state"
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                logs = WorkflowEventLogger(
                    state, LoggingSettings(stdout=True, files=False)
                )
                logs.emit("STEP_START", pr_id="PR-55", state="CODE")
                logs.close()
            self.assertIn("pr=PR-55", output.getvalue())
            self.assertFalse((state / "logs").exists())

    def test_files_only_does_not_write_to_stdout(self):
        with tempfile.TemporaryDirectory() as temp:
            state = Path(temp) / "state"
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                logs = WorkflowEventLogger(
                    state, LoggingSettings(stdout=False, files=True)
                )
                logs.emit("STEP_START", pr_id="PR-42", step="review", state="REVIEW")
                logs.close()
            self.assertEqual("", output.getvalue())
            log = next((state / "logs" / "PR-42").glob("*.log")).read_text()
            self.assertIn("pr=PR-42 step=review state=REVIEW", log)

    def test_custom_root_and_rotation_keeps_timestamp_in_backup_names(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "tmp-log" / "codegrinder"
            logs = WorkflowEventLogger(
                Path(temp) / "state",
                LoggingSettings(directory=root, stdout=False, files=True,
                                max_bytes=180, backup_count=2),
            )
            for _ in range(14):
                logs.emit("STEP_FINISH", pr_id="PR-101", step="code",
                          state="CODE", disposition="SUCCEEDED", duration_ms=200)
            logs.close()
            paths = sorted((root / "PR-101").iterdir())
            self.assertEqual(3, len(paths))
            self.assertTrue(any(p.name.endswith(".log.1") for p in paths))
            self.assertTrue(any(p.name.endswith(".log.2") for p in paths))
            self.assertTrue(all(logs.stamp in p.name for p in paths))
            self.assertTrue(all((p.stat().st_mode & 0o777) == 0o600 for p in paths))

    def test_run_scoped_preflight_log_is_separate_from_pr_logs(self):
        with tempfile.TemporaryDirectory() as temp:
            logs = WorkflowEventLogger(
                Path(temp), LoggingSettings(stdout=False, files=True)
            )
            logs.emit("STEP_START", step="preflight_plan",
                      state="PREFLIGHT", disposition="STARTED")
            logs.emit("STEP_FINISH", step="preflight_plan",
                      state="PREFLIGHT", disposition="SUCCEEDED")
            logs.emit("STATE_TRANSITION", pr_id="PR-1", step="PLAN",
                      state="CODE", disposition="SUCCEEDED")
            logs.close()
            self.assertEqual(1, len(list((Path(temp) / "logs" / "_run").glob("*.log"))))
            self.assertEqual(1, len(list((Path(temp) / "logs" / "PR-1").glob("*.log"))))

    def test_no_raw_exception_or_untrusted_directory_name(self):
        with tempfile.TemporaryDirectory() as temp:
            logs = WorkflowEventLogger(
                Path(temp), LoggingSettings(stdout=False, files=True)
            )
            failure = RuntimeError("AUTH_FAILED: private credential content")
            self.assertEqual("AUTH_FAILED", safe_error_code(failure))
            logs.emit("STEP_FINISH", pr_id="../untrusted", step="code",
                      state="CODE", disposition="FAILED",
                      error_code=safe_error_code(failure))
            logs.close()
            log = next((Path(temp) / "logs" / "UNSPECIFIED").glob("*.log"))
            self.assertNotIn("private credential", log.read_text())
            self.assertIn("error_code=AUTH_FAILED", log.read_text())

    def test_summary_description_limits_and_normalization(self):
        self.assertEqual("a" * 80, short_finding("a" * 80))
        self.assertEqual("a" * 77 + "...", short_finding("a" * 81))
        self.assertEqual("a" * 77 + "...", short_finding("a" * 1000))
        self.assertEqual("one two three", short_finding("one\n\t two \x1b[31mthree\x1b[0m"))
        self.assertEqual("one two", short_finding("one\u202etwo"))
        self.assertEqual("Found [redacted]", short_finding("Found ghp_1234567890ABCDEF"))
        self.assertEqual("Found [redacted]", short_finding("Found password=secret-value"))

    def test_review_and_ci_summaries_use_same_configured_destinations(self):
        with tempfile.TemporaryDirectory() as temp:
            state = Path(temp)
            output = io.StringIO()
            descriptions = [{"description": "x" * 90}, {"description": "Missing\ncheck"}]
            with contextlib.redirect_stdout(output):
                logs = WorkflowEventLogger(state)
                logs.review_summary("PR-1", {"verdict": "CHANGES_REQUIRED", "findings": descriptions})
                logs.review_summary("PR-1", {"verdict": "PASS", "findings": []})
                logs.review_summary("PR-1", {"verdict": "STOP", "summary": "Approval required", "findings": []})
                logs.review_summary("PR-1", {"verdict": "CHANGES_REQUIRED", "summary": "Legacy"})
                logs.ci_summary("PR-1", [
                    {"classification": "NEGATIVE", "description": "compile failed", "log_tail": "PRIVATE"},
                    {"classification": "UNKNOWN", "description": "required check failed", "diagnostics": "UNAVAILABLE"},
                    {"classification": "ENVIRONMENT", "description": "test host failed", "diagnostics": "AVAILABLE"},
                ])
                logs.ci_summary("PR-1", [])  # No observations do not establish CI success.
                logs.ci_summary("PR-1", [], passed=True)
                logs.close()
            log = next((state / "logs" / "PR-1").glob("*.log")).read_text()
            self.assertEqual(log, output.getvalue())
            self.assertIn("Found 2 issues to fix:", log)
            self.assertIn("  - " + "x" * 77 + "...\n", log)
            self.assertIn("  - Missing check\n", log)
            self.assertIn("The review found no issues.", log)
            self.assertIn("The review is blocked: Approval required", log)
            self.assertIn("legacy review has no structured findings.", log)
            self.assertIn("Found 1 CI issue to fix:", log)
            self.assertIn("Found 2 other CI observations requiring investigation:", log)
            self.assertIn("Diagnostics unavailable: required check failed", log)
            self.assertIn("Environment failure: test host failed", log)
            self.assertNotIn("PRIVATE", log)
            self.assertEqual(1, log.count("All required CI checks passed."))
            self.assertTrue(all(" INFO " in line and "pr=PR-1" in line for line in log.splitlines()))
            self.assertEqual("x" * 90, descriptions[0]["description"])

    def test_findings_summaries_respect_log_level_and_files_only(self):
        with tempfile.TemporaryDirectory() as temp:
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                logs = WorkflowEventLogger(Path(temp), LoggingSettings(stdout=False, files=True, level="WARNING"))
                logs.review_summary("PR-1", {"verdict": "PASS", "findings": []})
                logs.close()
            self.assertEqual("", output.getvalue())
            self.assertEqual("", next((Path(temp) / "logs" / "PR-1").glob("*.log")).read_text())

    def test_config_accepts_independent_outputs_and_cwd_relative_root(self):
        with tempfile.TemporaryDirectory() as temp:
            cwd = Path(temp) / "cwd"
            cwd.mkdir()
            config_parent = Path(temp) / "elsewhere"
            config_parent.mkdir()
            path = config_parent / "agents.toml"
            path.write_text(
                '[logging]\n'
                'directory = "logs"\n'
                'stdout = false\n'
                'files = true\n'
                'level = "DEBUG"\n'
                'max_bytes = 128\n'
                'backup_count = 3\n'
            )
            config = load_config(path, cwd=cwd)
            self.assertEqual((cwd / "logs").resolve(), config.logging.directory)
            self.assertFalse(config.logging.stdout)
            self.assertTrue(config.logging.files)
            self.assertEqual("DEBUG", config.logging.level)
            self.assertEqual(128, config.logging.max_bytes)
            self.assertEqual(3, config.logging.backup_count)
            defaults = load_config(cwd=cwd).logging
            self.assertTrue(defaults.stdout)
            self.assertTrue(defaults.files)

    def test_invalid_destination_configuration_rejected(self):
        cases = [
            '[logging]\nstdout = false\nfiles = false\n',
            '[logging]\nstdout = "yes"\n',
            '[logging]\nfiles = 1\n',
            '[logging]\nunknown = true\n',
            '[logging]\nlevel = "trace"\n',
            '[logging]\nmax_bytes = true\n',
            '[logging]\nbackup_count = -1\n',
        ]
        for toml in cases:
            with self.subTest(toml=toml), tempfile.TemporaryDirectory() as temp:
                Path(temp, "grind.toml").write_text(toml)
                with self.assertRaises(ConfigurationError):
                    load_config(cwd=Path(temp))

    def test_orchestrator_step_start_success_and_failure_dispositions(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            repo = root / "repo"
            repo.mkdir()
            (repo / ".git").mkdir()
            guide = root / "guide.md"
            guide.write_text("Guide")
            worker = Controller(repo, SAMPLE, root / "state", guide)
            mock = Mock()
            mock.execute.return_value = {"status": "READY"}
            with contextlib.redirect_stdout(io.StringIO()):
                worker._structured(mock, repo, "PR-001", "plan", "prompt", guide)
                mock.execute.side_effect = RuntimeError("TOKEN_should_not_leak")
                with self.assertRaises(RuntimeError):
                    worker._structured(mock, repo, "PR-001", "review", "prompt", guide)
            worker.logs.close()
            log = next((root / "state" / "logs" / "PR-001").glob("*.log")).read_text()
            self.assertIn("step=plan state=PLAN disposition=STARTED", log)
            self.assertIn("step=plan state=PLAN disposition=SUCCEEDED", log)
            self.assertIn("step=review state=PLAN disposition=FAILED", log)
            self.assertNotIn("TOKEN_should_not_leak", log)

    def test_orchestrator_coding_result_and_state_logged(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            repo = root / "repo"
            repo.mkdir()
            (repo / ".git").mkdir()
            guide = root / "guide.md"
            guide.write_text("Guide")
            coder = Mock()
            coder.identity.return_value = {"adapter": "fake"}
            artifacts = root / "state" / "artifacts" / "PR-001"
            report = report_path(artifacts, phase="code", fixup_number=0, attempt_id="")
            digest = persist_report(report, "Implementation completed.")
            coder.execute.return_value = CodingResult(
                "PR-001", "code", "fake", "mock-model", "COMPLETED",
                0, 0.1, 3, 0, 0, None, "", "", "", None, str(report), digest,
            )
            worker = Controller(repo, SAMPLE, root / "state", guide, coder=coder)
            with contextlib.redirect_stdout(io.StringIO()):
                worker.transition("PR-001", "CODE")
                worker._coding(repo, "PR-001", "code", "prompt")
            worker.logs.close()
            log = next((root / "state" / "logs" / "PR-001").glob("*.log")).read_text()
            self.assertIn("event=STATE_TRANSITION", log)
            self.assertIn("step=code state=CODE disposition=STARTED", log)
            self.assertIn("step=code state=CODE disposition=SUCCEEDED", log)

    def test_preflight_logs_lifecycle(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            repo = root / "repo"
            repo.mkdir()
            (repo / ".git").mkdir()
            guide = root / "guide.md"
            guide.write_text("Guide")
            adapters = []
            for label in ("plan", "code", "review"):
                adapter = Mock()
                adapter.identity.return_value = {"adapter": label, "model": "fake"}
                adapter.preflight.return_value = PreflightResult.passed()
                adapters.append(adapter)
            worker = Controller(repo, SAMPLE, root / "state", guide,
                                planner=adapters[0], coder=adapters[1], reviewer=adapters[2])
            with contextlib.redirect_stdout(io.StringIO()):
                worker.preflight()
            worker.logs.close()
            log = next((root / "state" / "logs" / "_run").glob("*.log")).read_text()
            for phase in ("plan", "code", "review"):
                self.assertIn(f"step=preflight_{phase} state=PREFLIGHT disposition=STARTED", log)
                self.assertIn(f"step=preflight_{phase} state=PREFLIGHT disposition=SUCCEEDED", log)


if __name__ == "__main__":
    unittest.main()
