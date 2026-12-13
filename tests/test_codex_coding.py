"""Mock Codex JSONL subprocess and prove coding-result provenance and safety."""
from __future__ import annotations

import asyncio
import hashlib
import json
import signal
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from codegrinder.adapters.codex_coding import CodexCodingAdapter, CodexCodingError
from codegrinder.coding_reports import verified_report
from codegrinder.interfaces import CodingResult, CodingTask


def event(value: dict) -> bytes:
    return (json.dumps(value) + "\n").encode()


def successful_stream(message: str = "Finished bounded implementation") -> bytes:
    return b"".join((
        event({"type": "thread.started", "thread_id": "thread-xyz"}),
        event({"type": "turn.started"}),
        event({"type": "item.started", "item": {"id": "one",
                                               "type": "command_execution",
                                               "command": "CONFIDENTIAL_PARAMETERS"}}),
        event({"type": "item.completed", "item": {"id": "one",
                                                 "type": "command_execution",
                                                 "status": "completed",
                                                 "output": "CONFIDENTIAL_OUTPUT"}}),
        event({"type": "item.completed", "item": {"id": "two",
                                                 "type": "agent_message",
                                                 "text": message}}),
        event({"type": "turn.completed", "usage": {}}),
    ))


class Reader:
    def __init__(self, data: bytes, pause: float = 0.0):
        midpoint = min(41, len(data))
        self.parts = [data[:midpoint], data[midpoint:]]
        self.pause = pause

    async def read(self, _size: int) -> bytes:
        await asyncio.sleep(self.pause)
        return self.parts.pop(0) if self.parts else b""


class Writer:
    def __init__(self):
        self.data = b""
        self.closed = False

    def write(self, data: bytes) -> None:
        self.data += data

    async def drain(self) -> None:
        await asyncio.sleep(0)

    def close(self) -> None:
        self.closed = True


class Process:
    def __init__(self, stdout: bytes, stderr: bytes = b"", code: int = 0):
        self.stdout = Reader(stdout)
        self.stderr = Reader(stderr)
        self.stdin = Writer()
        self.exit_status = code
        self.returncode: int | None = None
        self.terminated = False
        self.pid = None

    async def wait(self):
        await asyncio.sleep(0)
        self.returncode = self.exit_status
        return self.returncode

    def terminate(self):
        self.terminated = True
        self.returncode = -15

    def kill(self):
        self.terminated = True
        self.returncode = -9


class TestCodexCoding(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.progress = []
        self.adapter = CodexCodingAdapter("gpt-6-sol", "high")
        self.task = CodingTask(
            worktree=self.root, pr_id="PR-1", phase="code",
            prompt="Follow the frozen plan; do not reveal secrets.",
            artifacts=self.root / "artifacts", state_dir=self.root / "state",
            fixup_number=0, timeout_seconds=5,
            on_progress=self.progress.append,
            attempt_id="PR-1-00000001",
        )

    def invoke(self, process: Process, *, environment=None):
        async def spawn(*args, **kwargs):
            self.assertEqual("codex", args[0])
            self.assertEqual(environment, kwargs["env"])
            self.assertEqual("exec", args[1])
            self.assertIn("--json", args)
            self.assertIn("--ephemeral", args)
            self.assertNotIn(self.task.prompt, args)
            self.assertEqual("workspace-write", args[args.index("--sandbox") + 1])
            self.assertEqual("model_reasoning_effort=high", args[args.index("-c") + 1])
            self.assertTrue(kwargs["start_new_session"])
            self.assertEqual(str(self.root), kwargs["cwd"])
            return process
        with patch(
            "codegrinder.adapters.codex_coding.asyncio.create_subprocess_exec",
            side_effect=spawn,
        ):
            return self.adapter.execute(self.task)

    def test_coding_environment_is_exact_and_not_in_argv_or_result(self):
        environment = {"PATH": "/usr/bin", "FIXTURE_SENTINEL": "secret-fixture-value"}
        self.task = CodingTask(
            self.root, "PR-1", "code", "Follow the frozen plan; do not reveal secrets.",
            self.root / "artifacts", self.root / "state", 0, 5,
            self.progress.append, "PR-1-00000001", environment=environment,
        )
        source = successful_stream()
        result = self.invoke(Process(source), environment=environment)
        self.assertEqual("COMPLETED", result.status)
        self.assertNotIn("secret-fixture-value", " ".join(source.decode().split()))
        self.assertNotIn("secret-fixture-value", json.dumps(result.__dict__))
        self.assertNotIn("secret-fixture-value", Path(result.progress_path).read_text())

    def test_terminal_jsonl_result_report_and_private_provenance(self):
        source = successful_stream()
        p = Process(source, b"diagnostic only")
        result = self.invoke(p)
        self.assertIsInstance(result, CodingResult)
        self.assertEqual("codex", result.adapter)
        self.assertEqual("gpt-6-sol", result.model)
        self.assertEqual("COMPLETED", result.status)
        self.assertEqual("PR-1-00000001", result.attempt_id)
        self.assertEqual("thread-xyz", result.session_id)
        self.assertEqual(6, result.event_count)
        self.assertEqual(1, result.tool_calls)
        self.assertEqual(0, result.failed_tools)
        self.assertEqual("Finished bounded implementation", verified_report(
            result, self.task.artifacts, pr_id="PR-1", phase="code",
            fixup_number=0, attempt_id="PR-1-00000001",
        ))
        self.assertEqual(hashlib.sha256(b"Finished bounded implementation").hexdigest(),
                         result.final_report_sha256)
        self.assertEqual(0o600, Path(result.stdout_path).stat().st_mode & 0o777)
        self.assertEqual(0o600, Path(result.stderr_path).stat().st_mode & 0o777)
        self.assertEqual(source, Path(result.stdout_path).read_bytes())
        self.assertEqual(b"diagnostic only", Path(result.stderr_path).read_bytes())
        self.assertEqual("COMPLETED", json.loads(
            (self.task.artifacts / "code-0-PR-1-00000001.result.json").read_text()
        )["status"])
        progress = Path(result.progress_path).read_text()
        self.assertNotIn("CONFIDENTIAL_PARAMETERS", progress)
        self.assertNotIn("CONFIDENTIAL_OUTPUT", progress)
        self.assertNotIn("Finished bounded implementation", progress)
        self.assertIn("tool_started", [item.event_type for item in self.progress])
        self.assertTrue(p.stdin.closed)
        self.assertIn(b"frozen plan", p.stdin.data)

    def test_fixup_creates_unique_attempt_artifacts_and_child_identity(self):
        started = []
        self.task = CodingTask(
            self.root, "PR-1", "fixup", "repair", self.root / "artifacts",
            self.root / "state", 2, 5, self.progress.append,
            "PR-1-00000008", started.append,
        )
        p = Process(successful_stream("Corrective changes complete"))
        p.pid = 987654
        result = self.invoke(p)
        self.assertEqual([987654], started)
        self.assertTrue(result.final_report_path.endswith(
            "fixup-2-PR-1-00000008.report.md"
        ))
        self.assertEqual("Corrective changes complete", verified_report(
            result, self.task.artifacts, pr_id="PR-1",
            phase="fixup", fixup_number=2, attempt_id="PR-1-00000008",
        ))

    def test_bad_json_or_incomplete_terminal_evidence_never_succeeds(self):
        inputs = (
            (b"not-json\n", 0, "CODEX_CODING_JSONL_INVALID"),
            (event({"type": "thread.started", "thread_id": "x"}), 0,
             "CODEX_CODING_INCOMPLETE"),
            (successful_stream(), 3, "CODEX_CODING_FAILED"),
            (successful_stream() + event({"type": "turn.started"}), 0,
             "CODEX_CODING_EVENT_AFTER_TERMINAL"),
            (successful_stream() + event({"type": "turn.completed"}), 0,
             "CODEX_CODING_TERMINAL_INVALID"),
            (event({"type": "error", "message": "test"}), 0,
             "CODEX_CODING_TURN_FAILED"),
            (event({"type": "turn.failed", "error": {}}), 0,
             "CODEX_CODING_TURN_FAILED"),
            (event({"type": "turn.completed"}), 0,
             "CODEX_CODING_TERMINAL_INVALID"),
            (event({"type": "unexpected", "id": 3}), 0,
             "CODEX_CODING_INCOMPLETE"),
            (b'{}\n', 0, "CODEX_CODING_EVENT_INVALID"),
            (event({"type": "thread.started"}) + event({"type": "thread.started"}), 0,
             "CODEX_CODING_DUPLICATE_THREAD"),
            (event({"type": "thread.started"}) +
             event({"type": "item.started", "item": 1}), 0,
             "CODEX_CODING_ITEM_INVALID"),
            (event({"type": "thread.started"}) +
             event({"type": "item.completed", "item": {
                 "type": "agent_message", "text": "  "}}), 0,
             "CODEX_CODING_REPORT_MISSING"),
        )
        for payload, code, expected in inputs:
            with self.subTest(expected=expected):
                with self.assertRaisesRegex(CodexCodingError, expected):
                    self.invoke(Process(payload, code=code))
                self.assertFalse(
                    (self.task.artifacts / "code-0-PR-1-00000001.result.json").exists()
                )

    def test_tool_failure_is_diagnostic_not_sufficient_for_completion(self):
        source = (
            event({"type": "thread.started", "thread_id": "run"})
            + event({"type": "item.started", "item": {"type": "file_change"}})
            + event({"type": "item.failed", "item": {"type": "file_change"}})
            + event({"type": "item.completed", "item": {
                "type": "agent_message", "text": "Final response"}})
            + event({"type": "turn.completed"})
        )
        result = self.invoke(Process(source))
        self.assertEqual(1, result.failed_tools)
        self.assertEqual(1, result.tool_calls)
        self.assertEqual("Final response", Path(result.final_report_path).read_text())

    def test_invalid_phase_prevents_process_start(self):
        self.task = CodingTask(
            self.root, "PR-1", "review", "read-only",
            self.root / "artifacts", self.root / "state", 0, 5,
        )
        with patch("codegrinder.adapters.codex_coding.asyncio.create_subprocess_exec") as spawn:
            with self.assertRaisesRegex(CodexCodingError, "CODEX_CODING_PHASE_INVALID"):
                self.invoke(Process(successful_stream()))
            spawn.assert_not_called()

    def test_launch_failure_and_process_started_callback_failure(self):
        async def fail(*args, **kwargs):
            raise OSError("launch failed")
        with patch(
            "codegrinder.adapters.codex_coding.asyncio.create_subprocess_exec", side_effect=fail
        ):
            with self.assertRaisesRegex(CodexCodingError, "CODEX_CODING_LAUNCH_FAILED"):
                self.adapter.execute(self.task)

        process = Process(successful_stream())
        process.pid = 444444
        self.task = CodingTask(
            self.root, "PR-1", "code", "code", self.root / "artifacts",
            self.root / "state", 0, 5, None, "PR-1-00000001",
            lambda pid: (_ for _ in ()).throw(ValueError("process check failed")),
        )
        with patch("codegrinder.adapters.codex_coding._terminate_process") as terminated:
            async def spawn(*args, **kwargs):
                return process
            async def stop(_):
                process.terminated = True
                process.returncode = -15
            terminated.side_effect = stop
            with patch(
                "codegrinder.adapters.codex_coding.asyncio.create_subprocess_exec",
                side_effect=spawn,
            ):
                with self.assertRaisesRegex(ValueError, "process check failed"):
                    self.adapter.execute(self.task)
        self.assertTrue(process.terminated)

    def test_stdout_invalid_progress_callback_and_timeout_are_fail_closed(self):
        old_task = self.task
        self.task = CodingTask(
            self.root, "PR-1", "code", "code", self.root / "artifacts",
            self.root / "state", 0, 0.01,
        )
        class Hung:
            async def read(self, size):
                await asyncio.Event().wait()
        p = Process(b"")
        p.stdout = Hung()
        p.stderr = Hung()
        async def hang():
            if not p.terminated:
                await asyncio.Event().wait()
            return p.returncode
        p.wait = hang
        with self.assertRaisesRegex(CodexCodingError, "CODEX_CODING_TIMEOUT"):
            self.invoke(p)
        self.assertTrue(p.terminated)
        self.task = old_task

        def fail_progress(_):
            raise ValueError("reject progress")
        self.task = CodingTask(
            self.root, "PR-1", "code", "code", self.root / "artifacts",
            self.root / "state", 0, 5, fail_progress,
        )
        p2 = Process(successful_stream())
        with self.assertRaisesRegex(ValueError, "reject progress"):
            self.invoke(p2)
        self.assertTrue(p2.terminated)

    def test_post_spawn_failure_with_pending_post_kill_wait_is_bounded(self):
        """Codex uses the shared helper and never treats KILL as exit proof."""
        class PendingAfterKill:
            pid = 765434
            stdin = None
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
                "codegrinder.adapters.codex_coding.asyncio.create_subprocess_exec",
                side_effect=spawn,
            ),
            patch("codegrinder.adapters.pi.os.killpg", side_effect=signal_group),
        ):
            with self.assertRaisesRegex(CodexCodingError, "CODEX_CODING_STREAMS_MISSING"):
                asyncio.run(exercise())

        self.assertEqual(2, process.waits)
        self.assertEqual([signal.SIGTERM, signal.SIGKILL], signals)
        self.assertEqual([process.pid], callbacks)
        self.assertIsNone(process.returncode)
        self.assertFalse((self.task.artifacts / "code-0.result.json").exists())
        self.assertFalse((self.task.artifacts / "code-0.report.md").exists())

    def test_unsupported_effort_never_starts_a_coding_process(self):
        with self.assertRaisesRegex(ValueError, "CODEX_REASONING_EFFORT_INVALID.*'low'.*'xhigh'"):
            CodexCodingAdapter(reasoning_effort="max")


if __name__ == "__main__":
    unittest.main()
