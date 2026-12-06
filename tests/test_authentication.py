"""Credential-free probes, expiry metadata, periodic checks and recovery boundaries."""
from __future__ import annotations

import asyncio
import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from codegrinder import cli, engine
from codegrinder.adapters import CodexAdapter, PiAdapter
from codegrinder.authentication import (
    AuthReport, AuthTarget, AuthenticationFailure, AuthenticationMonitor, AuthenticationSettings,
    GITHUB, auth_code, communicate_with_health, format_report, pi_event_auth_code,
    remaining_seconds, report_for, runtime_failure, targets_for, terminate_monitored_process,
    timestamp, wait_with_health,
)
from codegrinder.config import ConfigurationError, load_config
from codegrinder.interfaces import WorkflowContext

SAMPLE = Path(__file__).resolve().parents[1] / "examples" / "roadmap.v2.md"
CODEX = AuthTarget("codex")
PI = AuthTarget("pi", "deepseek", "deepseek-flash")


def completed(code=0, stdout="", stderr=""):
    return subprocess.CompletedProcess([], code, stdout, stderr)


def gh_status(**fields):
    return completed(stdout=json.dumps({"hosts": {"github.com": [{"active": True, **fields}]}}))


class TestAuthentication(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.repo = Path(self.temp.name)
        self.monitor = AuthenticationMonitor(self.repo, AuthenticationSettings())
        self.monitor._host = "github.com"

    def test_config_and_targets(self):
        self.assertEqual(AuthenticationSettings(), load_config(cwd=self.repo).authentication)
        path = self.repo / "grind.toml"
        path.write_text("[authentication]\ncheck_interval_seconds=10\ncheck_timeout_seconds=3\n"
                        "check_before_each_step=false\n")
        self.assertEqual(AuthenticationSettings(10, 3, False), load_config(path).authentication)
        for bad in ("check_interval_seconds=0", "check_timeout_seconds=true", "check_timeout_seconds=121",
                    'check_before_each_step="false"', "extra=1"):
            path.write_text("[authentication]\n" + bad)
            with self.subTest(bad=bad), self.assertRaises(ConfigurationError):
                load_config(path)
        path.write_text("authentication = 1")
        with self.assertRaises(ConfigurationError):
            load_config(path)
        self.assertEqual((GITHUB, CODEX, PI), targets_for([
            None, {"adapter": "fake"}, {"adapter": "codex"},
            {"adapter": "codex"}, {"adapter": "pi", "provider": PI.provider, "model": PI.model},
        ]))

    def test_gh_expiry_is_separate_and_safe(self):
        with patch.object(self.monitor, "_run", return_value=gh_status(
            state="success", refreshable=True, tokenExpiresAt="2027-01-01T00:00:00Z",
            refreshTokenExpiresAt="2027-02-01T00:00:00Z", token="SHOULD_NOT_BE_PERSISTED",
        )) as invoke:
            report = self.monitor.probe(GITHUB, refresh=False)
        self.assertEqual("READY", report.code)
        self.assertEqual("REMOTE", report.verification)
        self.assertEqual("2027-01-01T00:00:00+00:00", report.access_expires_at)
        self.assertEqual("2027-02-01T00:00:00+00:00", report.refresh_expires_at)
        self.assertTrue(report.refreshable)
        self.assertNotIn("SHOULD_NOT_BE_PERSISTED", repr(report))
        self.assertIn("--no-refresh", invoke.call_args.args[0])
        self.assertNotIn("--show-token", invoke.call_args.args[0])
        with patch("codegrinder.authentication.utc_now",
                   return_value=datetime(2026, 12, 31, 23, 59, tzinfo=timezone.utc)):
            self.assertEqual(60, remaining_seconds(report.access_expires_at))
            self.assertIn("(60s remaining)", format_report(report))
        self.assertIsNone(timestamp("not-a-date"))
        self.assertIsNone(timestamp("2027-01-01T00:00:00"))
        self.assertIsNone(remaining_seconds(None))
        self.assertEqual(0, remaining_seconds("2000-01-01T00:00:00Z"))
        for args in (("bad\nname", "READY", "2027-01-01T00:00:00Z", "LOCAL"),
                     ("gh", "UNKNOWN", "2027-01-01T00:00:00Z", "LOCAL"),
                     ("gh", "READY", "bad", "LOCAL")):
            with self.assertRaises(ValueError):
                AuthReport(*args)
        with self.assertRaises(ValueError):
            AuthReport("gh", "READY", "2027-01-01T00:00:00Z", "LOCAL", access_expires_at="invalid")

    def test_json_zero_exit_is_not_auth_success(self):
        for result, expected in (
            (gh_status(state="refresh_expired"), "AUTHENTICATION_EXPIRED"),
            (gh_status(state="timeout"), "AUTHENTICATION_CHECK_TIMEOUT"),
            (gh_status(state="error", error="HTTP 401"), "AUTHENTICATION_REJECTED"),
            (gh_status(state="error", error="insufficient permissions"), "AUTHORIZATION_DENIED"),
            (gh_status(state="unexpected"), "AUTHENTICATION_CHECK_FAILED"),
            (completed(stdout='{"hosts":{}}'), "AUTHENTICATION_MISSING"),
            (completed(stdout='{"hosts":{"github.com":[{}]}}'), "AUTHENTICATION_CHECK_FAILED"),
            (completed(stdout='{"hosts":{"github.com":4}}'), "AUTHENTICATION_CHECK_FAILED"),
            (completed(stdout='[]'), "AUTHENTICATION_CHECK_FAILED"),
            (completed(stdout='invalid'), "AUTHENTICATION_CHECK_FAILED"),
            (completed(1, stderr="private"), "AUTHENTICATION_CHECK_FAILED"),
        ):
            with self.subTest(expected=expected), patch.object(self.monitor, "_run", return_value=result):
                self.assertEqual(expected, self.monitor.probe(GITHUB, refresh=True).code)

    def test_refreshable_access_expiry_is_not_session_expiry(self):
        result = gh_status(state="error", error="HTTP 401", refreshable=True,
                           tokenExpiresAt="2000-01-01T00:00:00Z",
                           refreshTokenExpiresAt="2099-01-01T00:00:00Z")
        with patch.object(self.monitor, "_run", return_value=result):
            active = self.monitor.probe(GITHUB, refresh=False)
            self.assertEqual("AUTHENTICATION_REFRESH_REQUIRED", active.code)
            self.assertTrue(active.may_continue)
            self.assertFalse(self.monitor.probe(GITHUB, refresh=True).may_continue)
        both_expired = gh_status(state="error", error="HTTP 401", refreshable=True,
                                 tokenExpiresAt="2000-01-01T00:00:00Z",
                                 refreshTokenExpiresAt="2000-01-02T00:00:00Z")
        with patch.object(self.monitor, "_run", return_value=both_expired):
            self.assertEqual("AUTHENTICATION_EXPIRED", self.monitor.probe(GITHUB, refresh=False).code)
        unsupported = completed(1, stderr="unknown flag: --json")
        with patch.object(self.monitor, "_run", return_value=unsupported):
            self.assertEqual("AUTHENTICATION_PROBE_DEFERRED", self.monitor.probe(GITHUB, refresh=False).code)
        with patch.object(self.monitor, "_run", side_effect=[unsupported, completed()]):
            self.assertEqual("READY", self.monitor.probe(GITHUB, refresh=True).code)
        with patch.object(self.monitor, "_run", side_effect=[unsupported, completed(1, stderr="bad credentials")]):
            self.assertEqual("AUTHENTICATION_REJECTED", self.monitor.probe(GITHUB, refresh=True).code)

    def test_origin_and_codex(self):
        self.monitor._host = None
        with patch("codegrinder.authentication.subprocess.run", side_effect=[
            completed(stdout="git@github.example.com:owner/repo.git"),
            completed(stdout='{"hosts":{"github.example.com":[{"active":true,"state":"success"}]}}'),
        ]) as invoke:
            self.assertTrue(self.monitor.probe(GITHUB, refresh=True).may_continue)
            self.assertIn("github.example.com", invoke.call_args.args[0])
        for origin in ("https://github.example.com/owner/repo", "bad origin"):
            self.monitor._host = None
            with patch("codegrinder.authentication.subprocess.run", side_effect=[
                completed(stdout=origin), completed(stdout='{"hosts":{}}'),
            ]):
                self.assertFalse(self.monitor.probe(GITHUB, refresh=True).may_continue)
        with patch.object(self.monitor, "_run", return_value=completed(stdout="Logged in using ChatGPT")):
            report = self.monitor.probe(CODEX, refresh=True)
            self.assertEqual("LOCAL", report.verification)
            self.assertIn("UNKNOWN", format_report(report))
        with patch.object(self.monitor, "_run", return_value=completed(1, stderr="Not logged in")):
            self.assertEqual("AUTHENTICATION_MISSING", self.monitor.probe(CODEX, refresh=True).code)
        with patch.object(self.monitor, "_run", return_value=completed(1, stderr="other failure")):
            self.assertEqual("AUTHENTICATION_CHECK_FAILED", self.monitor.probe(CODEX, refresh=True).code)
        for exc, expected in (
            (subprocess.TimeoutExpired("codex", 1), "AUTHENTICATION_CHECK_TIMEOUT"),
            (FileNotFoundError(), "AUTHENTICATION_CHECK_UNSUPPORTED"),
            (OSError(), "AUTHENTICATION_CHECK_FAILED"),
        ):
            with patch.object(self.monitor, "_run", side_effect=exc):
                self.assertEqual(expected, self.monitor.probe(CODEX, refresh=True).code)
        self.assertEqual("AUTHENTICATION_CHECK_UNSUPPORTED",
                         self.monitor.probe(AuthTarget("unimplemented"), refresh=True).code)

    def test_pi_and_runtime_classification(self):
        for code, data, refresh, expected in (
            (0, {"status": "ready"}, False, "READY"),
            (0, {"status": "ready", "provider": "other"}, True, "AUTHENTICATION_CHECK_FAILED"),
            (1, {"status": "not_ready", "reason": "oauth_token_expired"}, False, "AUTHENTICATION_REFRESH_REQUIRED"),
            (1, {"status": "not_ready"}, True, "AUTHENTICATION_NOT_READY"),
            (1, {"status": "not_ready", "reason": "oauth_token_expired"}, True, "AUTHENTICATION_EXPIRED"),
            (2, {"status": "invalid"}, True, "AUTHENTICATION_INVALID"),
            (2, {"status": "ready"}, True, "AUTHENTICATION_CHECK_FAILED"),
        ):
            with patch.object(self.monitor, "_run", return_value=completed(code, json.dumps(data))) as invoke:
                report = self.monitor.probe(PI, refresh=refresh)
                self.assertEqual(expected, report.code)
                self.assertEqual(not refresh, "--no-refresh" in invoke.call_args.args[0])
                self.assertNotIn("--credentials", invoke.call_args.args[0])
        for refresh in (True, False):
            with patch.object(self.monitor, "_run", return_value=completed(1, stderr="unknown option")):
                self.assertEqual("AUTHENTICATION_CHECK_UNSUPPORTED" if refresh else "AUTHENTICATION_PROBE_DEFERRED",
                                 self.monitor.probe(PI, refresh=refresh).code)
        for message, expected in (
            ("Your authentication token has expired", "AUTHENTICATION_EXPIRED"),
            ("invalid_grant", "AUTHENTICATION_INVALID"), ("invalid_api_key", "AUTHENTICATION_REJECTED"),
            ("insufficient_scope", "AUTHORIZATION_DENIED"), ("rate limit 429", None), (None, None),
        ):
            self.assertEqual(expected, auth_code(message))
        self.assertIsNone(runtime_failure(CODEX, "network unreachable"))
        failure = runtime_failure(CODEX, "Your authentication token has expired PRIVATE_VALUE")
        self.assertIsInstance(failure, AuthenticationFailure)
        self.assertNotIn("PRIVATE_VALUE", str(failure))
        self.assertIn("codex authentication expired", str(failure))
        self.assertEqual("AUTHENTICATION_EXPIRED", pi_event_auth_code(
            "invalid\n" + json.dumps({"type": "message_end", "message": {
                "role": "assistant", "stopReason": "error", "errorMessage": "authentication token has expired",
            }})))
        self.assertIsNone(pi_event_auth_code('{"type":"tool_execution_end"}'))

    def test_interval_and_refresh_domains(self):
        with patch.object(self.monitor, "probe", side_effect=lambda target, **kw: report_for(target, "READY")) as probe:
            self.assertEqual(2, len(self.monitor.check([GITHUB, CODEX, CODEX], refresh=True)))
            self.assertEqual([], self.monitor.check([GITHUB, CODEX], refresh=True))
            self.assertEqual(2, len(self.monitor.check([GITHUB, CODEX], refresh=False)))
            self.assertEqual(1, len(self.monitor.check([GITHUB], refresh=True, force=True)))
            self.assertEqual(5, probe.call_count)
        with patch.object(self.monitor, "probe", side_effect=[
            report_for(GITHUB, "AUTHENTICATION_REFRESH_REQUIRED", "DEFERRED"),
            report_for(GITHUB, "READY", "REMOTE"),
        ]) as probe:
            self.monitor.check([GITHUB], refresh=False, force=True)
            self.monitor.check([GITHUB], refresh=True)
            self.assertEqual(2, probe.call_count)

    def test_live_diagnostics_do_not_require_roadmap(self):
        with (patch.object(cli, "_repo_root", return_value=self.repo),
              patch.object(cli, "AuthenticationMonitor") as monitor,
              contextlib.redirect_stdout(io.StringIO()) as out):
            monitor.return_value.check.return_value = [report_for(CODEX, "READY")]
            self.assertEqual(0, cli.main(["auth", "check"]))
            self.assertIn("access-token expiry=UNKNOWN", out.getvalue())
            self.assertFalse(monitor.return_value.check.call_args.kwargs["refresh"])
            monitor.return_value.check.return_value = [report_for(CODEX, "AUTHENTICATION_EXPIRED")]
            self.assertEqual(2, cli.main(["auth", "check"]))
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(2, cli.main(["--conf", "a", "auth", "check", "--conf", "b"]))

    def controller(self):
        repo = self.repo / "repo"
        repo.mkdir()
        (repo / ".git").mkdir()
        guide = self.repo / "guide.md"
        guide.write_text("Guide")
        monitor = Mock(spec=AuthenticationMonitor)
        monitor.settings = AuthenticationSettings()
        controller = engine.DefaultOrchestrator(
            WorkflowContext(repo, SAMPLE, self.repo / "state", guide),
            planner=CodexAdapter(), coder=PiAdapter(), reviewer=CodexAdapter(), authentication=monitor,
        )
        self.addCleanup(lambda: controller.logs.close())
        return controller, monitor, guide

    def test_suspension_before_attempt_and_resume(self):
        controller, monitor, _ = self.controller()
        monitor.check.side_effect = [
            [report_for(GITHUB, "READY", "REMOTE")],
            [report_for(CODEX, "AUTHENTICATION_EXPIRED")],
        ]
        with contextlib.redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(2, controller.run())
        self.assertIn("codex authentication expired", errors.getvalue())
        self.assertEqual({}, controller.state["prs"])
        self.assertEqual("AUTHENTICATION_EXPIRED", controller.state["authentication_suspension"]["code"])
        pr = controller.config["prs"][0]
        controller.logs = engine.WorkflowEventLogger(controller.state_dir)
        monitor.check.side_effect = None
        monitor.check.return_value = [report_for(CODEX, "AUTHENTICATION_EXPIRED")]
        with self.assertRaises(AuthenticationFailure):
            controller.advance(pr)
        entry = controller.entry(pr["id"])
        self.assertEqual("PLAN", entry["stage"])
        self.assertNotIn("execution", entry)
        self.assertEqual({"plan": 0, "code": 0, "review": 0}, entry["step_attempt_counts"])
        monitor.check.return_value = [report_for(CODEX, "READY")]
        with (patch.object(controller, "recover_interrupted"), patch.object(controller, "preflight"),
              patch.object(controller, "reconcile_completed"), patch.object(controller, "process", return_value=0)):
            self.assertEqual(0, controller.run())
        self.assertNotIn("authentication_suspension", controller.state)

    def test_mid_attempt_failure_preserves_journal(self):
        controller, monitor, guide = self.controller()
        monitor.check.return_value = [report_for(GITHUB, "READY", "REMOTE")]
        pr = controller.config["prs"][0]
        pid = pr["id"]
        failure = AuthenticationFailure(report_for(CODEX, "AUTHENTICATION_EXPIRED", "RUNTIME"))
        with (patch.object(controller, "prepare", return_value=(controller.repo, "branch")),
              patch.object(controller, "_capture_baseline"),
              patch.object(controller, "_advance_stage", side_effect=failure),
              contextlib.redirect_stderr(io.StringIO())):
            self.assertEqual(2, controller.process())
        entry = controller.entry(pid)
        self.assertEqual("PLAN", entry["stage"])
        self.assertEqual("RUNNING", entry["execution"]["status"])
        self.assertEqual("AUTHENTICATION_EXPIRED", entry["execution"]["authentication_interruption"]["code"])
        self.assertEqual("PLAN", controller.state["authentication_suspension"]["stage"])
        self.assertEqual(0, entry["step_attempt_counts"]["plan"])
        from codegrinder.diagnostics import explain
        with patch("codegrinder.diagnostics.shutil.which", return_value=None):
            output = explain(load_config(cwd=self.repo), repo=controller.repo, roadmap=SAMPLE, guide=guide,
                             state_dir=controller.state_dir)
        self.assertIn("Suspension: codex AUTHENTICATION_EXPIRED", output)
        self.assertIn("saved evidence only", output)

    def test_health_callback_does_not_refresh_or_consume_attempt(self):
        controller, monitor, _ = self.controller()
        pid = controller.config["prs"][0]["id"]
        controller.entry(pid)
        monitor.check.return_value = []
        options = controller._health_options(pid, controller.coder)
        self.assertEqual(300, options["health_interval_seconds"])
        options["on_health_check"]()
        self.assertEqual((GITHUB, CODEX, PI), monitor.check.call_args.args[0])
        self.assertFalse(monitor.check.call_args.kwargs["refresh"])
        self.assertEqual(0, controller.entry(pid)["step_attempt_counts"]["code"])
        with self.assertRaises(AuthenticationFailure):
            controller._check_preflight_auth_error({"adapter": "codex"}, "AUTH_NOT_READY")
        controller._check_preflight_auth_error({"adapter": "codex"}, "MODEL_PROBE_FAILED")

    def test_runtime_gh_auth_error_even_for_unchecked_command(self):
        with patch("codegrinder.engine.subprocess.run", return_value=completed(1, stderr="HTTP 401: Bad credentials")):
            with self.assertRaises(AuthenticationFailure):
                engine.run(["gh", "pr", "view"], self.repo, check=False)

    def test_sync_health_communicate_and_cleanup(self):
        process = Mock()
        process.communicate.side_effect = [subprocess.TimeoutExpired("codex", 1), ("done", "")]
        callback = Mock()
        self.assertEqual(("done", ""), communicate_with_health(
            process, prompt="once", timeout=30, callback=callback, interval=1))
        self.assertEqual("once", process.communicate.call_args_list[0].kwargs["input"])
        self.assertIsNone(process.communicate.call_args_list[1].kwargs["input"])
        callback.assert_called_once_with()
        process.communicate.side_effect = None
        process.communicate.return_value = ("done", "")
        self.assertEqual(("done", ""), communicate_with_health(
            process, prompt=None, timeout=30, callback=None, interval=1))
        process.pid = 101
        process.communicate.side_effect = [subprocess.TimeoutExpired("codex", 1), ("", "")]
        with patch("codegrinder.authentication.os.killpg") as kill:
            terminate_monitored_process(process)
        self.assertEqual(2, kill.call_count)
        process.communicate.side_effect = None
        process.communicate.return_value = ("", "")
        with patch("codegrinder.authentication.os.killpg", side_effect=ProcessLookupError):
            terminate_monitored_process(process)

    def test_monitored_verification_subprocess_terminates_on_health_failure(self):
        process = Mock()
        process.pid = 101
        process.returncode = 0
        process.communicate.return_value = ("ok", "")
        with patch("codegrinder.engine.subprocess.Popen", return_value=process):
            result = engine.run(["bash", "-lc", "check"], self.repo, on_health_check=Mock())
        self.assertEqual("ok", result.stdout)
        process.communicate.side_effect = [subprocess.TimeoutExpired("bash", 1), ("", "")]
        failure = AuthenticationFailure(report_for(CODEX, "AUTHENTICATION_EXPIRED"))
        with (patch("codegrinder.engine.subprocess.Popen", return_value=process),
              patch("codegrinder.authentication.os.killpg") as kill,
              self.assertRaises(AuthenticationFailure)):
            engine.run(["bash", "-lc", "check"], self.repo, on_health_check=Mock(side_effect=failure),
                       health_interval_seconds=1)
        kill.assert_called_once()

    def test_async_monitor_runs_without_progress_and_cancels(self):
        async def scenario():
            gate = asyncio.Event()

            async def work():
                await gate.wait()

            callback = Mock(side_effect=AuthenticationFailure(report_for(CODEX, "AUTHENTICATION_EXPIRED")))
            worker = asyncio.create_task(work())
            with self.assertRaises(AuthenticationFailure):
                await wait_with_health(worker, callback, 0)
            self.assertTrue(worker.cancelled())
            callback.assert_called_once_with()
            await wait_with_health(asyncio.sleep(0), None, 1)
            await wait_with_health(asyncio.sleep(0), Mock(), 1)
        asyncio.run(scenario())
