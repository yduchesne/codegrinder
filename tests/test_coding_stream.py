"""Mock asynchronous Pi subprocess streaming, timeouts, and result validation."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import signal
import subprocess
import sys
import time
from dataclasses import replace
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from codegrinder.adapters.pi import (PiAdapter, PiAdapterError, PiCompletionError, classify_provider_error,
                                     credit_failure_from_transcript)
from codegrinder.interfaces import CodingResult, CodingTask, PreflightTask
from codegrinder.preflight import preflight_failure_message


def line(value: dict) -> bytes:
    return (json.dumps(value) + "\n").encode("utf-8")


def good_events(model="test-model", provider="test-provider") -> bytes:
    return b"".join((
        line({"type": "session", "id": "session-123"}),
        line({"type": "agent_start"}),
        line({"type": "tool_execution_start", "toolName": "edit", "args": {"secret": "DO_NOT_LOG"}}),
        line({"type": "tool_execution_end", "toolName": "edit", "isError": False}),
        line({"type": "message_end", "message": {
            "role": "assistant", "stopReason": "stop", "model": model, "provider": provider,
            "content": [{"type": "text", "text": "Sensitive final content"}],
        }}),
        line({"type": "agent_settled", "aborted": False}),
    ))


def failed_retry_events() -> bytes:
    """Pi 1.0.4 reports the final failed retry after agent_end, before settlement."""
    error = '503: {"type":"service_unavailable_error","message":"PRIVATE_DIAGNOSTIC"}'
    events = [{"type": "agent_start"}]
    events.extend({"type": "message_end", "message": {"role": "assistant", "stopReason": "toolUse"}}
                  for _ in range(4))
    for attempt in range(4):
        if attempt:
            events.append({"type": "auto_retry_start", "attempt": attempt, "maxAttempts": 3})
            events.append({"type": "agent_start"})
        events.append({"type": "message_end", "message": {
            "role": "assistant", "stopReason": "error", "errorMessage": error,
        }})
        events.append({"type": "agent_end", "willRetry": attempt < 3})
    events.append({"type": "auto_retry_end", "attempt": 3, "success": False, "finalError": error})
    events.append({"type": "agent_settled"})
    return b"".join(map(line, events))


class Stream:
    def __init__(self, chunks: list[bytes], delay: float = 0.0):
        self.chunks, self.delay = list(chunks), delay

    async def read(self, _n: int) -> bytes:
        await asyncio.sleep(self.delay)
        return self.chunks.pop(0) if self.chunks else b""


class FakeProcess:
    def __init__(self, stdout: bytes, stderr: bytes = b"", status: int = 0):
        self.stdout = Stream([stdout[:27], stdout[27:]])
        self.stderr = Stream([stderr])
        self.exit_status = status
        self.returncode: int | None = None
        self.terminated = False

    async def wait(self):
        await asyncio.sleep(0)
        self.returncode = self.exit_status
        return self.exit_status

    def terminate(self):
        self.terminated = True
        self.returncode = -15

    def kill(self):
        self.terminated = True
        self.returncode = -9


class TestPiStream(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.events = []
        self.task = CodingTask(
            self.root, "PR-1", "code", "implement", self.root / "artifacts",
            self.root / "state", 0, 5, self.events.append,
        )
        self.adapter = PiAdapter(provider="test-provider", model="test-model")

    def invoke(self, fake: FakeProcess, *, environment=None):
        async def spawn(*args, **kwargs):
            self.assertEqual("pi", args[0])
            self.assertEqual(environment, kwargs["env"])
            self.assertIn("test-model", args)
            self.assertNotIn(self.task.prompt, args)
            self.assertEqual(self.task.prompt.encode("utf-8"), kwargs["stdin"].read())
            return fake
        with patch("codegrinder.adapters.pi.asyncio.create_subprocess_exec", side_effect=spawn):
            return self.adapter.execute(self.task)

    def test_fixture_environment_is_exact_and_not_in_argv_or_result(self):
        environment = {"PATH": "/usr/bin", "FIXTURE_SENTINEL": "secret-fixture-value"}
        self.task = replace(self.task, environment=environment)
        result = self.invoke(FakeProcess(good_events()), environment=environment)
        self.assertEqual("COMPLETED", result.status)
        self.assertNotIn("secret-fixture-value", json.dumps(result.__dict__))
        self.assertNotIn("secret-fixture-value", Path(result.stdout_path).read_text())
        self.assertNotIn("secret-fixture-value", Path(result.progress_path).read_text())

    def test_streamed_progress_result_and_private_logs(self):
        output = good_events()
        result = self.invoke(FakeProcess(output, b"stderr diagnostic"))
        self.assertIsInstance(result, CodingResult)
        self.assertEqual("COMPLETED", result.status)
        self.assertEqual("session-123", result.session_id)
        self.assertEqual(6, result.event_count)
        self.assertEqual(1, result.tool_calls)
        self.assertEqual("edit", self.events[2].tool_name)
        self.assertIn("agent_settled", [e.event_type for e in self.events])
        self.assertNotIn("DO_NOT_LOG", Path(result.progress_path).read_text())
        self.assertNotIn("Sensitive final content", Path(result.progress_path).read_text())
        self.assertEqual(output, Path(result.stdout_path).read_bytes())
        self.assertEqual(b"stderr diagnostic", Path(result.stderr_path).read_bytes())
        self.assertEqual(0o600, Path(result.stdout_path).stat().st_mode & 0o777)
        self.assertEqual("Sensitive final content", Path(result.final_report_path).read_text())
        self.assertEqual(
            hashlib.sha256(b"Sensitive final content").hexdigest(),
            result.final_report_sha256,
        )
        self.assertEqual(0o600, Path(result.final_report_path).stat().st_mode & 0o777)
        self.assertEqual("COMPLETED", json.loads(
            (self.task.artifacts / "code-0.result.json").read_text()
        )["status"])

    def test_stream_accepts_observed_fieldless_settled_and_preserves_report(self):
        settled = line({"type": "agent_settled", "aborted": False})
        output = good_events().removesuffix(settled) + line(
            {"type": "agent_end", "willRetry": False}
        ) + line({"type": "agent_settled"})
        result = self.invoke(FakeProcess(output))
        self.assertEqual("COMPLETED", result.status)
        self.assertEqual("Sensitive final content", Path(result.final_report_path).read_text())
        self.assertEqual(output, Path(result.stdout_path).read_bytes())

    def test_failed_retry_is_terminal_and_provider_error_stays_private(self):
        self.task = replace(self.task, phase="fixup", fixup_number=2)
        output = failed_retry_events()
        with self.assertRaises(PiCompletionError) as raised:
            self.invoke(FakeProcess(output))
        self.assertEqual("PI_INCOMPLETE: RETRY_FAILED", str(raised.exception))
        self.assertEqual("PROVIDER_UNAVAILABLE", raised.exception.provider_failure)
        self.assertEqual(output, (self.task.artifacts / "fixup-2.stdout").read_bytes())
        self.assertNotIn("PRIVATE_DIAGNOSTIC", (self.task.artifacts / "fixup-2.progress.jsonl").read_text())
        self.assertFalse((self.task.artifacts / "fixup-2.result.json").exists())

    def test_probe_reports_failed_retry_without_provider_output(self):
        auth = subprocess.CompletedProcess([], 0, "", "")
        probe = subprocess.CompletedProcess([], 0, failed_retry_events().decode(), "")
        with patch("codegrinder.adapters.pi.subprocess.run", side_effect=[auth, probe]):
            result = self.adapter.preflight(PreflightTask(self.root, "code", 30))
        self.assertEqual("PROVIDER_UNAVAILABLE", result.code)
        hint = preflight_failure_message("code", self.adapter.identity(), result.code)
        self.assertIn("transient server error", hint)
        self.assertNotIn("PRIVATE_DIAGNOSTIC", hint)

    def test_credit_transcript_requires_exact_root_completion(self):
        error = {"type": "message_end", "message": {
            "role": "assistant", "stopReason": "error", "provider": self.adapter.provider,
            "model": self.adapter.model,
            "errorMessage": '402: {"type":"insufficient_balance_error","message":"Insufficient Balance"}',
        }}
        settled = line({"type": "agent_settled", "aborted": False})
        output = line(error) + settled
        kwargs = {"provider": self.adapter.provider, "model": self.adapter.model}
        self.assertEqual("ASSISTANT_NOT_SUCCESSFUL", credit_failure_from_transcript(output, **kwargs))
        for invalid in (
            line(error), line({**error, "parentToolCallId": "child"}) + settled,
            line(error) + line({"type": "agent_settled", "aborted": True}),
            output + line({"type": "agent_start"}),
            b"bad JSON\n" + output,
            line({**error, "message": {**error["message"], "provider": "other"}}) + settled,
            line(error) + line({"type": "auto_retry_end", "success": False,
                               "finalError": '503: {"type":"service_unavailable_error"}'}) + settled,
        ):
            self.assertIsNone(credit_failure_from_transcript(invalid, **kwargs))
        auth = subprocess.CompletedProcess([], 0, "", "")
        probe = subprocess.CompletedProcess([], 0, output.decode(), "")
        with patch("codegrinder.adapters.pi.subprocess.run", side_effect=[auth, probe]):
            result = self.adapter.preflight(PreflightTask(self.root, "code", 30))
        self.assertEqual("PROVIDER_CREDIT_EXHAUSTED", result.code)
        self.assertIn("Replenish", preflight_failure_message("code", self.adapter.identity(), result.code))

    def test_provider_error_classification_is_conservative(self):
        for status in (500, 502, 503, 504):
            self.assertEqual("PROVIDER_UNAVAILABLE", classify_provider_error(
                f'{status}: {{"type":"service_unavailable_error","message":"private"}}'))
        self.assertEqual("PROVIDER_RATE_LIMITED", classify_provider_error(
            '429: {"error":{"type":"rate_limit_error"}}'))
        self.assertEqual("PROVIDER_TIMEOUT", classify_provider_error(
            '408: {"type":"request_timeout"}'))
        self.assertEqual("PROVIDER_CREDIT_EXHAUSTED", classify_provider_error(
            '402: {"message":"Insufficient Balance (request_id: test-id)",'
            '"type":"insufficient_balance_error","param":null,"code":"insufficient_balance_error"}'))
        for value in (
            '402: {"type":"insufficient_balance_error","message":"This content was flagged for possible cybersecurity risk."}',
            '402: {"type":"insufficient_balance_error","code":"policy_violation","message":"Insufficient Balance"}',
            '402: {"type":"billing_error","message":"Insufficient Balance"}',
            '429: {"type":"insufficient_balance_error","message":"Insufficient Balance"}',
            '402: insufficient balance',
            '429: {"type":"insufficient_quota"}',
            '429: {"type":"rate_limit_error","message":"insufficient balance"}',
            '401: {"type":"authentication_error"}',
            '400: {"type":"invalid_model"}',
            '503: {"type":"billing_error"}',
            '503: {"type":"safety_policy_violation"}',
            '503: {"type":"service_unavailable_error","message":"This content was flagged for possible cybersecurity risk."}',
            '503: not structured',
            'model said 503: {"type":"service_unavailable_error"}',
            None,
        ):
            self.assertIsNone(classify_provider_error(value))

    def test_stream_rejects_fieldless_settled_without_successful_end_and_pending_retry(self):
        prefix = good_events().removesuffix(line({"type": "agent_settled", "aborted": False}))
        settled = line({"type": "agent_settled"})
        cases = [
            (prefix + settled, "RETRY_OR_RUN_PENDING"),
            (failed_retry_events().removesuffix(settled), "MISSING_SETTLED"),
            (failed_retry_events().removesuffix(settled)
             + line({"type": "agent_settled", "aborted": True}), "ABORTED"),
            (prefix + line({"type": "auto_retry_end", "success": 0}) + settled, "INVALID_RETRY_FLAG"),
            (prefix + line({"type": "agent_end", "willRetry": True}) + settled,
             "RETRY_OR_RUN_PENDING"),
            (prefix + line({"type": "agent_end", "willRetry": False}), "MISSING_SETTLED"),
            (prefix + line({"type": "agent_end", "willRetry": False})
             + line({"type": "agent_settled", "aborted": True}), "ABORTED"),
            (prefix + line({"type": "agent_end", "willRetry": False})
             + line({"type": "agent_settled", "aborted": "false"}), "INVALID_ABORT_FLAG"),
        ]
        for output, code in cases:
            with self.subTest(code=code), self.assertRaisesRegex(PiAdapterError, code):
                self.invoke(FakeProcess(output))
        self.assertFalse((self.task.artifacts / "code-0.result.json").exists())

    def test_real_subprocess_accepts_large_utf8_prompt_without_argv_limit(self):
        # A fake executable exercises the actual Linux subprocess transport,
        # not Pi's service or a mocked subprocess boundary.
        payload = ("A large implementation plan — café.\n" * 10000)
        self.assertGreater(len(payload.encode("utf-8")), 128 * 1024)
        script = self.root / "fake-pi"
        expected = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        script.write_text(
            "#!" + sys.executable + "\nimport hashlib, sys\n"
            + "assert all(len(arg.encode('utf-8')) < 1024 for arg in sys.argv)\n"
            + "assert hashlib.sha256(sys.stdin.buffer.read()).hexdigest() == " + repr(expected) + "\n"
            + "sys.stdout.buffer.write(" + repr(good_events()) + ")\n",
            encoding="utf-8",
        )
        script.chmod(0o700)
        result = replace(self.adapter, executable=str(script)).execute(
            replace(self.task, prompt=payload, timeout_seconds=10)
        )
        self.assertEqual("COMPLETED", result.status)
        self.assertEqual("Sensitive final content", Path(result.final_report_path).read_text())

    def test_uses_only_last_assistant_final_text_not_intermediate_or_tool_output(self):
        prefix = b"".join((
            line({"type": "session", "id": "session-123"}),
            line({"type": "message_end", "message": {
                "role": "assistant", "stopReason": "toolUse",
                "content": [{"type": "text", "text": "INTERMEDIATE_MESSAGE_NOT_IN_REPORT"}],
            }}),
            line({"type": "tool_execution_end", "toolName": "bash",
                  "result": "TOOL_OUTPUT_NOT_IN_REPORT"}),
        ))
        suffix = b"".join((
            line({"type": "message_end", "message": {
                "role": "assistant", "stopReason": "stop", "provider": "test-provider",
                "model": "test-model",
                "content": [
                    {"type": "thinking", "thinking": "THINKING_NOT_IN_REPORT"},
                    {"type": "text", "text": "Completed implementation."},
                    {"type": "tool_result", "text": "IGNORED_TOOL_TEXT"},
                    {"type": "text", "text": "Tests passed."},
                ],
            }}),
            line({"type": "agent_settled", "aborted": False}),
        ))
        result = self.invoke(FakeProcess(prefix + suffix))
        self.assertEqual(
            "Completed implementation.\\n\\nTests passed.".replace("\\n", "\n"),
            Path(result.final_report_path).read_text(),
        )
        self.assertNotIn("INTERMEDIATE_MESSAGE_NOT_IN_REPORT", Path(result.final_report_path).read_text())
        self.assertNotIn("TOOL_OUTPUT_NOT_IN_REPORT", Path(result.final_report_path).read_text())
        self.assertNotIn("THINKING_NOT_IN_REPORT", Path(result.final_report_path).read_text())

    def test_missing_empty_or_malformed_final_report_fails_closed(self):
        def events(content):
            return b"".join((
                line({"type": "agent_start"}),
                line({"type": "message_end", "message": {
                    "role": "assistant", "stopReason": "stop", "provider": "test-provider",
                    "model": "test-model", "content": content,
                }}),
                line({"type": "agent_settled", "aborted": False}),
            ))
        for content, code in (
            ([], "CODING_REPORT_EMPTY"),
            ([{"type": "thinking", "thinking": "private"}], "CODING_REPORT_EMPTY"),
            ([{"type": "text", "text": "   "}], "CODING_REPORT_EMPTY"),
            ([{"type": "text", "text": 123}], "CODING_REPORT_CONTENT_INVALID"),
            ([{"type": "text", "text": "X" * (256 * 1024 + 1)}], "CODING_REPORT_TOO_LARGE"),
        ):
            with self.subTest(code=code), self.assertRaisesRegex(PiAdapterError, code):
                self.invoke(FakeProcess(events(content)))
            self.assertFalse((self.task.artifacts / "code-0.result.json").exists())

    def test_assistant_after_settled_or_without_terminal_stop_is_rejected(self):
        complete = b"".join((
            line({"type": "message_end", "message": {
                "role": "assistant", "stopReason": "stop", "model": "test-model",
                "provider": "test-provider", "content": [{"type": "text", "text": "first report"}],
            }}),
            line({"type": "agent_settled", "aborted": False}),
        ))
        late = complete + line({"type": "message_end", "message": {
            "role": "assistant", "stopReason": "stop", "model": "test-model",
            "provider": "test-provider", "content": [{"type": "text", "text": "late report"}],
        }})
        no_stop = b"".join((
            line({"type": "message_end", "message": {
                "role": "assistant", "model": "test-model",
                "provider": "test-provider", "content": [{"type": "text", "text": "unknown status"}],
            }}),
            line({"type": "agent_settled", "aborted": False}),
        ))
        for raw, code in (
            (late, "PI_MESSAGE_AFTER_SETTLED"),
            (no_stop, "PI_INCOMPLETE"),
        ):
            with self.subTest(code=code), self.assertRaisesRegex(PiAdapterError, code):
                self.invoke(FakeProcess(raw))

    def test_progress_callback_runs_before_process_exits(self):
        """An agent waiting on progress must not deadlock the adapter."""
        gate = asyncio.Event()

        class GateProcess(FakeProcess):
            async def wait(self):
                await asyncio.wait_for(gate.wait(), timeout=1.0)
                self.returncode = 0
                return 0

        fake = GateProcess(good_events())
        progress = []

        def on_progress(evt):
            progress.append(evt)
            if evt.event_type == "tool_started":
                gate.set()

        self.task = CodingTask(
            self.root, "PR-1", "code", "implement",
            self.root / "artifacts", self.root / "state", 0, 3,
            on_progress,
        )
        result = self.invoke(fake)
        self.assertEqual("COMPLETED", result.status)
        self.assertTrue(gate.is_set())
        self.assertIn("tool_started", [e.event_type for e in progress])

    def test_unique_attempt_result_and_process_callback(self):
        from codegrinder.interfaces import CodingTask
        seen = []
        fake = FakeProcess(good_events())
        fake.pid = 987654
        self.task = CodingTask(
            self.root, "PR-1", "code", "implement",
            self.root / "artifacts", self.root / "state", 0, 5,
            self.events.append, "PR-1-00000008", seen.append,
        )
        result = self.invoke(fake)
        self.assertEqual("PR-1-00000008", result.attempt_id)
        self.assertEqual([987654], seen)
        path = self.task.artifacts / "code-0-PR-1-00000008.result.json"
        self.assertTrue(path.is_file())
        self.assertEqual(result.attempt_id, json.loads(path.read_text())["attempt_id"])

    def test_invalid_json_nonzero_and_incomplete_fail_closed(self):
        for stdout, rc, code in (
            (b'{"type":"agent_start"}\nnot-json\n', 0, "PI_INVALID_JSONL"),
            (good_events(), 1, "PI_FAILED"),
            (line({"type": "agent_start"}), 0, "PI_INCOMPLETE"),
            (good_events(model="other-model"), 0, "PI_MODEL_SELECTION_MISMATCH"),
        ):
            with self.subTest(code=code):
                with self.assertRaisesRegex(PiAdapterError, code):
                    self.invoke(FakeProcess(stdout, status=rc))

    def test_timeout_terminates_and_never_returns_success(self):
        class HungStream:
            async def read(self, _n):
                await asyncio.Event().wait()
        class HungProcess(FakeProcess):
            async def wait(self):
                if not self.terminated:
                    await asyncio.Event().wait()
                return self.returncode
        fake = HungProcess(b"")
        fake.stdout = HungStream()
        fake.stderr = HungStream()
        self.task = CodingTask(
            self.root, "PR-1", "code", "implement", self.root / "artifacts",
            self.root / "state", 0, 0.01,
        )
        with self.assertRaisesRegex(PiAdapterError, "PI_TIMEOUT"):
            self.invoke(fake)
        self.assertTrue(fake.terminated)
        self.assertFalse((self.task.artifacts / "code-0.result.json").exists())

    def test_terminate_process_bounds_a_pending_wait_after_kill(self):
        """The shared helper reaches KILL, re-enters wait and then returns.

        KILL delivery is not proof that the awaited child completed. The final
        wait must therefore have its own deadline instead of blocking forever.
        """
        from codegrinder.adapters import pi as pi_module

        events: list[tuple[str, object, float]] = []

        class PendingProcess:
            pid = 765432
            returncode = None

            def __init__(self):
                self.waits = 0

            async def wait(self):
                self.waits += 1
                events.append(("wait", self.waits, time.monotonic()))
                await asyncio.Event().wait()

        process = PendingProcess()
        signals: list[int] = []

        def signal_group(pgid, signum):
            self.assertEqual(process.pid, pgid)
            signals.append(signum)
            events.append(("signal", signum, time.monotonic()))

        async def exercise():
            await asyncio.wait_for(pi_module._terminate_process(process), timeout=12)

        with patch("codegrinder.adapters.pi.os.killpg", side_effect=signal_group):
            asyncio.run(exercise())
            returned = time.monotonic()

        self.assertEqual(
            [event[0] for event in events], ["signal", "wait", "signal", "wait"]
        )
        self.assertEqual([signal.SIGTERM, signal.SIGKILL], signals)
        self.assertEqual(2, process.waits)
        self.assertIsNone(process.returncode)
        killed_at, second_wait_at = events[2][2], events[3][2]
        self.assertGreaterEqual(killed_at - events[1][2], 4.5)
        self.assertLess(killed_at - events[1][2], 6.0)
        self.assertGreaterEqual(second_wait_at, killed_at)
        self.assertGreaterEqual(returned - second_wait_at, 4.5)
        self.assertLess(returned - second_wait_at, 6.0)

    def test_terminate_process_reaps_real_children_after_term_and_kill(self):
        from codegrinder.adapters import pi as pi_module

        async def exercise():
            children = []
            try:
                responsive = await asyncio.create_subprocess_exec(
                    sys.executable, "-c", "import time; time.sleep(60)",
                    start_new_session=True,
                )
                children.append(responsive)
                await pi_module._terminate_process(responsive)
                self.assertEqual(-signal.SIGTERM, responsive.returncode)

                stubborn = await asyncio.create_subprocess_exec(
                    sys.executable, "-c",
                    "import pathlib, signal, sys, time; "
                    "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                    "pathlib.Path(sys.argv[1]).write_text('ready'); time.sleep(60)",
                    str(self.root / "stubborn-ready"),
                    start_new_session=True,
                )
                children.append(stubborn)
                deadline = time.monotonic() + 5
                while not (self.root / "stubborn-ready").exists():
                    self.assertLess(time.monotonic(), deadline)
                    await asyncio.sleep(0.01)
                started = time.monotonic()
                await pi_module._terminate_process(stubborn)
                elapsed = time.monotonic() - started
                self.assertEqual(-signal.SIGKILL, stubborn.returncode)
                self.assertGreaterEqual(elapsed, 4.5)
                self.assertLess(elapsed, 7.0)
            finally:
                for child in children:
                    if child.returncode is None:
                        try:
                            os.killpg(child.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                        await child.wait()

        asyncio.run(exercise())

    def test_post_spawn_pi_failure_with_pending_post_kill_wait_is_bounded(self):
        class PendingAfterKill:
            pid = 765433
            stdout = None
            stderr = None
            returncode = None

            def __init__(self):
                self.waits = 0

            async def wait(self):
                self.waits += 1
                if self.waits == 1:
                    raise TimeoutError
                await asyncio.Event().wait()

        process = PendingAfterKill()
        callbacks: list[int] = []
        signals: list[int] = []
        self.task = CodingTask(
            worktree=self.root, pr_id="PR-1", phase="code", prompt="implement",
            artifacts=self.root / "artifacts", state_dir=self.root / "state",
            fixup_number=0, timeout_seconds=5, on_process_started=callbacks.append,
        )

        async def spawn(*args, **kwargs):
            return process

        def signal_group(pgid, signum):
            self.assertEqual(process.pid, pgid)
            signals.append(signum)

        async def exercise():
            await asyncio.wait_for(self.adapter.execute_async(self.task), timeout=7)

        with (
            patch(
                "codegrinder.adapters.pi.asyncio.create_subprocess_exec",
                side_effect=spawn,
            ),
            patch("codegrinder.adapters.pi.os.killpg", side_effect=signal_group),
        ):
            with self.assertRaisesRegex(PiAdapterError, "PI_MISSING_OUTPUT_STREAM"):
                asyncio.run(exercise())

        self.assertEqual(2, process.waits)
        self.assertEqual([signal.SIGTERM, signal.SIGKILL], signals)
        self.assertEqual([process.pid], callbacks)
        self.assertIsNone(process.returncode)
        self.assertFalse((self.task.artifacts / "code-0.result.json").exists())
        self.assertFalse((self.task.artifacts / "code-0.report.md").exists())


if __name__ == "__main__":
    unittest.main()
