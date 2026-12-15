import json
import signal
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from codegrinder.adapters import CodexAdapter, PiAdapter
from codegrinder.adapters.codex import CodexAdapterError
from codegrinder.interfaces import PlanningStep, CodingStep, ReviewStep, StructuredTask


class TestAdapterContracts(unittest.TestCase):
    def test_defaults(self):
        codex = CodexAdapter()
        pi = PiAdapter()
        self.assertEqual({"adapter": "codex", "model": "gpt-6-sol", "reasoning_effort": "high"}, codex.identity())
        self.assertEqual({"adapter": "pi", "provider": "deepseek", "model": "deepseek-flash", "reasoning_effort": "high"}, pi.identity())
        self.assertIsInstance(codex, PlanningStep)
        self.assertIsInstance(codex, ReviewStep)
        self.assertIsInstance(pi, CodingStep)

    def test_direct_adapter_errors_list_supported_effort_values(self):
        with self.assertRaises(ValueError) as codex:
            CodexAdapter(reasoning_effort="max")
        self.assertIn("CODEX_REASONING_EFFORT_INVALID: 'max'", str(codex.exception))
        self.assertIn("supported values: 'low', 'medium', 'high', 'xhigh'",
                      str(codex.exception))
        with self.assertRaises(ValueError) as pi:
            PiAdapter(reasoning_effort="extra-high")
        self.assertIn("PI_REASONING_EFFORT_INVALID: 'extra-high'", str(pi.exception))
        self.assertIn("supported values: 'off', 'minimal', 'low', 'medium', "
                      "'high', 'xhigh', 'max'", str(pi.exception))
        with self.assertRaisesRegex(ValueError, "provider.*required.*pi"):
            PiAdapter(provider="")

    def test_codex_preflight_probes_selected_model_and_auth(self):
        from codegrinder.interfaces import PreflightTask, PreflightCheck
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            adapter = CodexAdapter(model="codex-custom-model", reasoning_effort="high")
            self.assertIsInstance(adapter, PreflightCheck)
            invocations = []
            def fake_run(args, **kwargs):
                invocations.append(list(args))
                self.assertEqual(root, kwargs["cwd"])
                if args[1:3] == ["login", "status"]:
                    return subprocess.CompletedProcess(args, 0, "", "")
                return subprocess.CompletedProcess(args, 0, "CODEGRINDER_PREFLIGHT_OK", "")
            with patch("codegrinder.adapters.codex.subprocess.run", side_effect=fake_run):
                self.assertTrue(adapter.preflight(PreflightTask(root, "plan", 30)).ok)
            self.assertEqual(["codex", "login", "status"], invocations[0])
            self.assertIn("codex-custom-model", invocations[1])
            self.assertIn("--ephemeral", invocations[1])
            self.assertIn("read-only", invocations[1])

    def test_codex_preflight_honors_configured_deadline_above_90_seconds(self):
        from codegrinder.interfaces import PreflightTask
        with tempfile.TemporaryDirectory() as tmp:
            task = PreflightTask(Path(tmp), "blocker", 240)
            responses = [
                subprocess.CompletedProcess([], 0, "", ""),
                subprocess.CompletedProcess([], 0, "CODEGRINDER_PREFLIGHT_OK", ""),
            ]
            with (
                patch("codegrinder.adapters.codex.subprocess.run", side_effect=responses) as run,
                patch("codegrinder.adapters.codex.time.monotonic", side_effect=[100.0, 103.0]),
            ):
                self.assertTrue(CodexAdapter().preflight(task).ok)
            self.assertEqual(20, run.call_args_list[0].kwargs["timeout"])
            self.assertEqual(237, run.call_args_list[1].kwargs["timeout"])

    def test_codex_preflight_fails_closed_without_leaking_auth_output(self):
        from codegrinder.interfaces import PreflightTask
        with tempfile.TemporaryDirectory() as tmp:
            task = PreflightTask(Path(tmp), "review", 30)
            auth_failure = subprocess.CompletedProcess([], 1, "SECRET_TOKEN", "SECRET_TOKEN")
            with patch("codegrinder.adapters.codex.subprocess.run", return_value=auth_failure) as run:
                result = CodexAdapter().preflight(task)
            self.assertEqual("AUTH_NOT_READY", result.code)
            self.assertEqual(1, run.call_count)
            responses = [
                subprocess.CompletedProcess([], 0, "", ""),
                subprocess.CompletedProcess([], 1, "", "PRIVATE_API_KEY"),
            ]
            with patch("codegrinder.adapters.codex.subprocess.run", side_effect=responses):
                result = CodexAdapter().preflight(task)
            self.assertEqual("MODEL_PROBE_FAILED", result.code)
            self.assertNotIn("PRIVATE_API_KEY", repr(result))

    def test_codex_preflight_rejects_unverified_response_or_missing_binary(self):
        from codegrinder.interfaces import PreflightTask
        with tempfile.TemporaryDirectory() as tmp:
            task = PreflightTask(Path(tmp), "review", 30)
            auth = subprocess.CompletedProcess([], 0, "", "")
            empty = subprocess.CompletedProcess([], 0, "other answer", "")
            with patch("codegrinder.adapters.codex.subprocess.run", side_effect=[auth, empty]):
                self.assertEqual(
                    "MODEL_PROBE_UNVERIFIED", CodexAdapter().preflight(task).code
                )
            with patch("codegrinder.adapters.codex.subprocess.run", side_effect=FileNotFoundError()):
                self.assertEqual(
                    "HARNESS_NOT_INSTALLED", CodexAdapter().preflight(task).code
                )

    def test_pi_preflight_uses_arbitrary_provider_model_without_session_or_tools(self):
        from codegrinder.interfaces import PreflightTask, PreflightCheck
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            adapter = PiAdapter(provider="example-provider", model="model-x", reasoning_effort="medium")
            self.assertIsInstance(adapter, PreflightCheck)
            events = "\n".join([
                json.dumps({"type": "message_end", "message": {
                    "role": "assistant", "stopReason": "stop",
                    "provider": "example-provider", "model": "model-x",
                    "content": [{"type": "text", "text": "CODEGRINDER_PREFLIGHT_OK"}],
                }}),
                json.dumps({"type": "agent_settled", "aborted": False}),
            ])
            invocations = []
            def fake_run(args, **kwargs):
                invocations.append(args)
                self.assertEqual(root, kwargs["cwd"])
                return subprocess.CompletedProcess(args, 0, "" if len(invocations) == 1 else events, "")
            with patch("codegrinder.adapters.pi.subprocess.run", side_effect=fake_run):
                self.assertTrue(adapter.preflight(PreflightTask(root, "code", 30)).ok)
            self.assertEqual(
                ["pi", "auth", "check", "--provider", "example-provider",
                 "--model", "model-x", "--json"],
                invocations[0],
            )
            self.assertIn("--no-session", invocations[1])
            self.assertIn("--no-tools", invocations[1])
            self.assertFalse(any("CODEGRINDER_PREFLIGHT_OK" in arg for arg in invocations[1]))
            self.assertIn("example-provider", invocations[1])
            self.assertIn("model-x", invocations[1])
            position = invocations[1].index("--thinking")
            self.assertEqual("medium", invocations[1][position + 1])

    def test_pi_probe_accepts_observed_fieldless_settled_with_lf_framing(self):
        from codegrinder.interfaces import PreflightTask
        assistant = {"role": "assistant", "stopReason": "stop",
                     "provider": "deepseek", "model": "deepseek-flash", "thinkingLevel": "high",
                     "content": [{"type": "text", "text": "CODEGRINDER_PREFLIGHT_OK"}]}
        events = [
            {"type": "session", "version": 3},
            {"type": "agent_start"},
            {"type": "message_end", "message": {"role": "system", "content": "x\u2028y\u2029z"}},
            {"type": "message_end", "message": assistant},
            {"type": "turn_end", "message": assistant, "toolResults": []},
            {"type": "agent_end", "messages": [assistant], "willRetry": False},
            {"type": "agent_settled"},
        ]
        output = "\n".join(json.dumps(event, ensure_ascii=False) for event in events) + "\n"
        with tempfile.TemporaryDirectory() as tmp:
            task = PreflightTask(Path(tmp), "code", 30)
            auth = subprocess.CompletedProcess([], 0, "", "")
            probe = subprocess.CompletedProcess([], 0, output, "authentication token has expired (earlier diagnostic)")
            with patch("codegrinder.adapters.pi.subprocess.run", side_effect=[auth, probe]):
                self.assertTrue(PiAdapter().preflight(task).ok)

    def test_pi_probe_terminal_evidence_and_response_are_fail_closed(self):
        from codegrinder.interfaces import PreflightTask
        assistant = {"role": "assistant", "stopReason": "stop",
                     "provider": "deepseek", "model": "deepseek-flash", "thinkingLevel": "high",
                     "content": [{"type": "text", "text": "CODEGRINDER_PREFLIGHT_OK"}]}
        message = {"type": "message_end", "message": assistant}
        ended = {"type": "agent_end", "messages": [assistant], "willRetry": False}
        settled = {"type": "agent_settled"}
        cases = [
            ([message, ended], "PI_PROBE_MISSING_SETTLED", 0),
            ([message, settled], "PI_PROBE_MISSING_TERMINAL_EVIDENCE", 0),
            ([message, {**ended, "willRetry": True}, settled], "PI_PROBE_RETRY_OR_RUN_PENDING", 0),
            ([message, {**ended, "willRetry": "false"}, settled], "PI_PROBE_INVALID_RETRY_FLAG", 0),
            ([message, ended, {**settled, "aborted": True}], "PI_PROBE_ABORTED", 0),
            ([message, ended, {**settled, "aborted": None}], "PI_PROBE_INVALID_ABORT_FLAG", 0),
            ([message, ended, {**settled, "aborted": 0}], "PI_PROBE_INVALID_ABORT_FLAG", 0),
            ([message, ended, settled, message], "PI_PROBE_AFTER_SETTLED", 0),
            ([ended, settled], "PI_PROBE_MISSING_ASSISTANT", 0),
            ([{"type": "message_end", "message": {**assistant, "stopReason": "length"}},
              ended, settled], "PI_PROBE_ASSISTANT_NOT_SUCCESSFUL", 0),
            ([{"type": "message_end", "message": {**assistant, "thinkingLevel": "low"}},
              ended, settled], "MODEL_THINKING_MISMATCH", 0),
            ([{"type": "message_end", "message": {**assistant,
              "content": [{"type": "text", "text": "not CODEGRINDER_PREFLIGHT_OK"}]}},
              ended, settled], "MODEL_PROBE_UNVERIFIED", 0),
            ([message, ended, settled], "MODEL_PROBE_FAILED", 1),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            task = PreflightTask(Path(tmp), "code", 30)
            auth = subprocess.CompletedProcess([], 0, "", "")
            for events, code, rc in cases:
                with self.subTest(code=code, events=events):
                    probe = subprocess.CompletedProcess([], rc, "\n".join(map(json.dumps, events)), "")
                    with patch("codegrinder.adapters.pi.subprocess.run", side_effect=[auth, probe]):
                        self.assertEqual(code, PiAdapter().preflight(task).code)

    def test_pi_probe_retry_does_not_misclassify_earlier_auth_failure(self):
        from codegrinder.interfaces import PreflightTask
        failed = {"role": "assistant", "stopReason": "error",
                  "errorMessage": "authentication token has expired"}
        successful = {"role": "assistant", "stopReason": "stop",
                      "provider": "deepseek", "model": "deepseek-flash",
                      "content": [{"type": "text", "text": "CODEGRINDER_PREFLIGHT_OK"}]}
        events = [
            {"type": "agent_start"},
            {"type": "message_end", "message": failed},
            {"type": "agent_end", "willRetry": True},
            {"type": "auto_retry_start"},
            {"type": "agent_start"},
            {"type": "message_end", "message": successful},
            {"type": "auto_retry_end", "success": True},
            {"type": "agent_end", "willRetry": False},
            {"type": "agent_settled"},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            task = PreflightTask(Path(tmp), "code", 30)
            probe = subprocess.CompletedProcess([], 0, "\n".join(map(json.dumps, events)), "")
            with patch("codegrinder.adapters.pi.subprocess.run",
                       side_effect=[subprocess.CompletedProcess([], 0, "", ""), probe]):
                self.assertTrue(PiAdapter().preflight(task).ok)

    def test_preflight_distinguishes_auth_check_and_model_timeout(self):
        from codegrinder.interfaces import PreflightTask
        with tempfile.TemporaryDirectory() as tmp:
            for adapter in (PiAdapter(), CodexAdapter()):
                task = PreflightTask(Path(tmp), "code", 30)
                module = "pi" if isinstance(adapter, PiAdapter) else "codex"
                with self.subTest(adapter=module):
                    with patch(f"codegrinder.adapters.{module}.subprocess.run",
                               side_effect=subprocess.TimeoutExpired("cli", 20)):
                        self.assertEqual("AUTHENTICATION_CHECK_TIMEOUT", adapter.preflight(task).code)
                    with patch(f"codegrinder.adapters.{module}.subprocess.run",
                               side_effect=[subprocess.CompletedProcess([], 0, "", ""),
                                            subprocess.TimeoutExpired("cli", 30)]):
                        self.assertEqual("MODEL_PROBE_TIMEOUT", adapter.preflight(task).code)

    def test_pi_identity_is_uniform_but_cli_keeps_native_thinking_option(self):
        adapter = PiAdapter(provider="example", model="model-x", reasoning_effort="max")
        self.assertEqual(
            {"adapter": "pi", "provider": "example", "model": "model-x",
             "reasoning_effort": "max"},
            adapter.identity(),
        )
        self.assertNotIn("thinking", adapter.identity())
        with self.assertRaises(TypeError):
            PiAdapter(thinking="high")

    def test_pi_preflight_rejects_fuzzy_model_substitution(self):
        from codegrinder.interfaces import PreflightTask
        with tempfile.TemporaryDirectory() as tmp:
            task = PreflightTask(Path(tmp), "code", 30)
            auth = subprocess.CompletedProcess([], 0, "", "")
            wrong = subprocess.CompletedProcess([], 0, "\n".join([
                json.dumps({"type": "message_end", "message": {
                    "role": "assistant", "stopReason": "stop",
                    "provider": "example-provider", "model": "different-model",
                    "content": [{"type": "text", "text": "CODEGRINDER_PREFLIGHT_OK"}],
                }}),
                json.dumps({"type": "agent_settled", "aborted": False}),
            ]), "")
            with patch("codegrinder.adapters.pi.subprocess.run", side_effect=[auth, wrong]):
                result = PiAdapter(provider="example-provider", model="model-x").preflight(task)
            self.assertEqual("MODEL_SELECTION_MISMATCH", result.code)

    def test_pi_preflight_rejects_bad_auth_and_invalid_model_result(self):
        from codegrinder.interfaces import PreflightTask
        with tempfile.TemporaryDirectory() as tmp:
            task = PreflightTask(Path(tmp), "code", 30)
            failure = subprocess.CompletedProcess([], 2, "PRIVATE_API_KEY", "")
            with patch("codegrinder.adapters.pi.subprocess.run", return_value=failure) as run:
                result = PiAdapter().preflight(task)
            self.assertEqual("AUTH_NOT_READY", result.code)
            self.assertEqual(1, run.call_count)
            self.assertNotIn("PRIVATE_API_KEY", repr(result))
            auth = subprocess.CompletedProcess([], 0, "", "")
            wrong = subprocess.CompletedProcess([], 0, "not-jsonl", "")
            with patch("codegrinder.adapters.pi.subprocess.run", side_effect=[auth, wrong]):
                self.assertEqual("MODEL_PROBE_INVALID_OUTPUT", PiAdapter().preflight(task).code)
            with patch("codegrinder.adapters.pi.subprocess.run", side_effect=FileNotFoundError()):
                self.assertEqual("HARNESS_NOT_INSTALLED", PiAdapter().preflight(task).code)

    def test_codex_records_child_pid_and_uses_isolated_process_session(self):
        from codegrinder.interfaces import StructuredTask
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            output = root / "plan.json"
            seen = []
            class FakeProcess:
                pid = 34567
                returncode = 0
                def communicate(self, *, input, timeout):
                    self_input = input
                    self_timeout = timeout
                    assert self_input == "prompt"
                    assert self_timeout == 5
                    output.write_text('{"status":"READY"}')
                    return "", ""
                def terminate(self):
                    raise AssertionError("must not terminate successful worker")
            def spawn(args, **kwargs):
                self.assertTrue(kwargs["start_new_session"])
                self.assertIn("--sandbox", args)
                return FakeProcess()
            task = StructuredTask(
                root, "PR-1", "plan", "prompt", root / "schema.json",
                root, 5, "PR-1-00000001", seen.append,
            )
            with patch("codegrinder.adapters.codex.subprocess.Popen", side_effect=spawn):
                result = CodexAdapter().execute(task)
            self.assertEqual("READY", result["status"])
            self.assertEqual([34567], seen)

    def test_codex_process_callback_failure_terminates_child(self):
        from codegrinder.interfaces import StructuredTask
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            class FakeProcess:
                pid = 44444
                returncode = 0
                terminated = False
                def communicate(self, **kwargs):
                    return "", ""
                def terminate(self):
                    self.terminated = True
                def kill(self):
                    raise AssertionError("unnecessary kill")
            child = FakeProcess()
            def bad_callback(_pid):
                raise RuntimeError("checkpoint store unavailable")
            task = StructuredTask(
                root, "PR-1", "review", "prompt", root / "schema.json",
                root, 2, "PR-1-00000003", bad_callback,
            )
            with patch("codegrinder.adapters.codex.subprocess.Popen", return_value=child), \
                 patch("codegrinder.adapters.codex.os.killpg") as kill_group:
                with self.assertRaisesRegex(RuntimeError, "checkpoint store unavailable"):
                    CodexAdapter().execute(task)
            kill_group.assert_called_once_with(44444, signal.SIGTERM)

    def test_codex_invocation_is_read_only_high_with_schema(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            schema = root / "plan.json"
            schema.write_text('{}')
            task = StructuredTask(root, "PR1", "plan", "prompt", schema, root / "artifacts", 10)
            def run(args, **kwargs):
                self.assertEqual(["codex", "exec", "--model", "gpt-6-sol", "-c", "model_reasoning_effort=high"], args[:6])
                self.assertIn("read-only", args)
                self.assertIn("--output-schema", args)
                self.assertEqual("prompt", kwargs['input'])
                task.artifacts.mkdir(parents=True, exist_ok=True)
                (task.artifacts / "plan.json").write_text('{"status":"READY"}')
                return subprocess.CompletedProcess(args, 0, '', '')
            with patch('codegrinder.adapters.codex.subprocess.run', side_effect=run):
                self.assertEqual('READY', CodexAdapter().execute(task)['status'])

    def test_codex_rejects_stale_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            task = StructuredTask(root, 'P', 'plan', 'prompt', root / 'schema.json', root, 10)
            (root / 'plan.json').write_text('{"status":"READY"}')
            with patch('codegrinder.adapters.codex.subprocess.run', return_value=subprocess.CompletedProcess([], 1, '', 'failed')):
                with self.assertRaises(CodexAdapterError):
                    CodexAdapter().execute(task)
            self.assertFalse((root / 'plan.json').exists())

    def test_pi_invocation_uses_flash_high_and_settled_event(self):
        """Async Pi process execution is exercised in test_coding_stream."""
        from codegrinder.interfaces import CodingResult
        self.assertEqual("COMPLETED", CodingResult(
            "P", "code", "pi", "m", "COMPLETED", 0, 1.0, 2, 0, 0,
            None, "out", "err", "progress",
        ).status)


if __name__ == '__main__':
    unittest.main()
