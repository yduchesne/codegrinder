"""Bounded, attempt-bound Codex coding adapter using native JSONL events.

Codegrinder verifies Codex's final report *and* independently validates the
worktree diff. A successful subprocess alone is never proof of completion.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import time
from dataclasses import asdict, dataclass

from ..coding_reports import CodingReportError, persist_report, report_path
from ..interfaces import (
    AgentExecutionError, CodingProgress, CodingResult, CodingTask, FixtureQualificationTask,
    PreflightResult, PreflightTask, ProviderDiagnosticTask,
)
from ..authentication import AuthTarget, runtime_failure, wait_with_health
from ..prompt_artifacts import verified_prompt
from .codex import CodexAdapter
from .native_probe import (
    FixtureProbeFailure, final_message_has_result, is_controlled_tool_event,
    probe_environment, probe_prompt, tool_event_has_result,
)
from .pi import _private_binary, _terminate_process


class CodexCodingError(AgentExecutionError):
    """A Codex coding invocation has no trustworthy terminal result."""


@dataclass(frozen=True)
class CodexCodingAdapter:
    model: str = "gpt-6-sol"
    reasoning_effort: str = "high"
    executable: str = "codex"

    def __post_init__(self) -> None:
        # Share the existing Codex model/effort validation.
        CodexAdapter(self.model, self.reasoning_effort, self.executable)

    def identity(self) -> dict[str, str]:
        return {"adapter": "codex", "model": self.model,
                "reasoning_effort": self.reasoning_effort}

    def preflight(self, task: PreflightTask) -> PreflightResult:
        # The read-only probe is sufficient to prove model/auth before a
        # separate workspace-write execution, without modifying the worktree.
        return CodexAdapter(self.model, self.reasoning_effort, self.executable).preflight(task)

    def assess_provider_notice(self, task: ProviderDiagnosticTask) -> object:
        return CodexAdapter(self.model, self.reasoning_effort, self.executable).assess_provider_notice(task)

    def _argv(self) -> list[str]:
        return [
            self.executable, "exec", "--json", "--ephemeral",
            "--sandbox", "workspace-write",
            "--model", self.model,
            "-c", f"model_reasoning_effort={self.reasoning_effort}", "-",
        ]

    @staticmethod
    def _environment(environment: object | None) -> dict[str, str] | None:
        if environment is None:
            return None
        if not isinstance(environment, dict):
            raise CodexCodingError("CODEX_CODING_ENVIRONMENT_INVALID")
        return dict(environment)

    def qualify_fixture(self, task: FixtureQualificationTask) -> None:
        """Prove the selected Codex workspace-write boundary can reach a fixture."""
        if not isinstance(task, FixtureQualificationTask):
            raise FixtureProbeFailure()
        base = task.environment if task.environment is not None else os.environ
        environment = probe_environment(base, task.marker, task.url)
        try:
            completed = subprocess.run(
                self._argv(), cwd=str(task.worktree), input=probe_prompt(), text=True,
                capture_output=True, encoding="utf-8", timeout=max(1, task.timeout_seconds), check=False,
                env=environment,
            )
        except (OSError, subprocess.TimeoutExpired, UnicodeError):
            raise FixtureProbeFailure() from None
        if completed.returncode != 0:
            raise FixtureProbeFailure()
        events: list[object] = []
        final: str | None = None
        try:
            for line in completed.stdout.split("\n"):
                if not line.strip():
                    continue
                event = json.loads(line)
                if not isinstance(event, dict):
                    raise ValueError
                events.append(event)
                item = event.get("item")
                if (event.get("type") == "item.completed" and isinstance(item, dict)
                        and item.get("type") == "agent_message"
                        and isinstance(item.get("text"), str)):
                    final = item["text"]
        except (TypeError, ValueError):
            raise FixtureProbeFailure() from None
        if not any(is_controlled_tool_event(event) for event in events):
            raise FixtureProbeFailure()
        if not tool_event_has_result(events, task.marker):
            raise FixtureProbeFailure()
        if final is None or not final_message_has_result(final.strip(), task.marker):
            raise FixtureProbeFailure()

    def execute(self, task: CodingTask) -> CodingResult:
        return asyncio.run(self.execute_async(task))

    async def execute_async(self, task: CodingTask) -> CodingResult:
        if task.phase not in {"code", "fixup"}:
            raise CodexCodingError("CODEX_CODING_PHASE_INVALID")
        payload = verified_prompt(task.prompt, task.prompt_input).encode("utf-8")
        task.artifacts.mkdir(mode=0o700, parents=True, exist_ok=True)
        suffix = f"-{task.attempt_id}" if task.attempt_id else ""
        name = f"{task.phase}-{task.fixup_number}{suffix}"
        stdout_path = task.artifacts / f"{name}.stdout"
        stderr_path = task.artifacts / f"{name}.stderr"
        progress_path = task.artifacts / f"{name}.progress.jsonl"
        result_path = task.artifacts / f"{name}.result.json"
        final_path = report_path(
            task.artifacts, phase=task.phase,
            fixup_number=task.fixup_number, attempt_id=task.attempt_id,
        )
        args = self._argv()
        environment = self._environment(task.environment)
        try:
            process = await asyncio.create_subprocess_exec(
                *args, cwd=str(task.worktree),
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, start_new_session=True,
                env=environment,
            )
        except OSError as exc:
            raise CodexCodingError("CODEX_CODING_LAUNCH_FAILED") from exc
        try:
            if task.on_process_started is not None:
                if type(process.pid) is not int or process.pid <= 0:
                    raise CodexCodingError("CODEX_CODING_PROCESS_ID_INVALID")
                task.on_process_started(process.pid)
        except BaseException:
            await _terminate_process(process)
            raise
        if process.stdin is None or process.stdout is None or process.stderr is None:
            await _terminate_process(process)
            raise CodexCodingError("CODEX_CODING_STREAMS_MISSING")

        started = time.monotonic()
        event_count = 0
        tool_calls = 0
        failed_tools = 0
        progress_sequence = 0
        session_id: str | None = None
        thread_started = False
        terminal = False
        message: str | None = None
        MAX_LINE = 4 * 1024 * 1024
        MAX_STDOUT = 128 * 1024 * 1024
        MAX_STDERR = 8 * 1024 * 1024
        MAX_EVENTS = 1_000_000

        def progress(kind: str, progress_file, tool: str | None = None) -> None:
            nonlocal progress_sequence
            progress_sequence += 1
            safe_tool = tool if isinstance(tool, str) and re.fullmatch(
                r"[A-Za-z0-9_.-]{1,64}", tool
            ) else None
            item = CodingProgress(
                pr_id=task.pr_id, phase=task.phase, sequence=progress_sequence,
                elapsed_seconds=round(time.monotonic() - started, 3),
                event_type=kind, tool_name=safe_tool,
            )
            progress_file.write(
                (json.dumps(asdict(item), sort_keys=True) + "\n").encode("utf-8")
            )
            progress_file.flush()
            if task.on_progress is not None:
                task.on_progress(item)

        def consume(raw: bytes, progress_file) -> None:
            nonlocal event_count, tool_calls, failed_tools, session_id
            nonlocal thread_started, terminal, message
            if len(raw) > MAX_LINE:
                raise CodexCodingError("CODEX_CODING_EVENT_TOO_LARGE")
            try:
                event = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                raise CodexCodingError("CODEX_CODING_JSONL_INVALID") from exc
            if not isinstance(event, dict) or not isinstance(event.get("type"), str):
                raise CodexCodingError("CODEX_CODING_EVENT_INVALID")
            event_count += 1
            if event_count > MAX_EVENTS:
                raise CodexCodingError("CODEX_CODING_EVENTS_LIMIT")
            kind = event["type"]
            if terminal and kind != "turn.completed":
                raise CodexCodingError("CODEX_CODING_EVENT_AFTER_TERMINAL")
            if kind == "thread.started":
                if thread_started:
                    raise CodexCodingError("CODEX_CODING_DUPLICATE_THREAD")
                thread_started = True
                thread_id = event.get("thread_id")
                if isinstance(thread_id, str):
                    session_id = thread_id[:128]
                progress("thread_started", progress_file)
            elif kind in {"turn.failed", "error"}:
                error = event.get("error")
                detail = error.get("message") if isinstance(error, dict) else event.get("message")
                failure = runtime_failure(AuthTarget("codex"), detail)
                if failure is not None:
                    raise failure
                raise CodexCodingError("CODEX_CODING_TURN_FAILED")
            elif kind == "turn.completed":
                if terminal or not thread_started or not message:
                    raise CodexCodingError("CODEX_CODING_TERMINAL_INVALID")
                terminal = True
                progress("turn_completed", progress_file)
            elif kind == "turn.started":
                progress("turn_started", progress_file)
            elif kind.startswith("item."):
                obj = event.get("item")
                if not isinstance(obj, dict) or not isinstance(obj.get("type"), str):
                    raise CodexCodingError("CODEX_CODING_ITEM_INVALID")
                item_type = obj["type"]
                if kind == "item.started" and item_type in {
                    "command_execution", "file_change", "mcp_tool_call",
                }:
                    tool_calls += 1
                    progress("tool_started", progress_file, item_type)
                elif kind in {"item.failed", "item.completed"} and item_type in {
                    "command_execution", "file_change", "mcp_tool_call",
                }:
                    if kind == "item.failed" or obj.get("status") == "failed":
                        failed_tools += 1
                    progress("tool_finished", progress_file, item_type)
                elif kind == "item.completed" and item_type == "agent_message":
                    text = obj.get("text")
                    if not isinstance(text, str) or not text.strip():
                        raise CodexCodingError("CODEX_CODING_REPORT_MISSING")
                    message = text.strip()
                    progress("assistant_message", progress_file)
                else:
                    progress("item_activity", progress_file)
            else:
                # Unknown events never convey successful completion.
                progress("stream_activity", progress_file)

        async def send_prompt() -> None:
            assert process.stdin is not None
            process.stdin.write(payload)
            await process.stdin.drain()
            process.stdin.close()

        async def drain_stdout(output, progress_file) -> None:
            assert process.stdout is not None
            buffer = b""
            total = 0
            while True:
                chunk = await process.stdout.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_STDOUT:
                    raise CodexCodingError("CODEX_CODING_STDOUT_LIMIT")
                output.write(chunk)
                output.flush()
                buffer += chunk
                if len(buffer) > MAX_LINE and b"\n" not in buffer:
                    raise CodexCodingError("CODEX_CODING_EVENT_TOO_LARGE")
                while b"\n" in buffer:
                    line, buffer = buffer.split(b"\n", 1)
                    if line.strip():
                        consume(line, progress_file)
                if len(buffer) > MAX_LINE:
                    raise CodexCodingError("CODEX_CODING_EVENT_TOO_LARGE")
            if buffer.strip():
                consume(buffer, progress_file)

        async def drain_stderr(output) -> None:
            assert process.stderr is not None
            total = 0
            while True:
                chunk = await process.stderr.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_STDERR:
                    raise CodexCodingError("CODEX_CODING_STDERR_LIMIT")
                output.write(chunk)
                output.flush()

        try:
            with (
                _private_binary(stdout_path) as out,
                _private_binary(stderr_path) as err,
                _private_binary(progress_path) as progress_file,
            ):
                progress("started", progress_file)
                await asyncio.wait_for(
                    wait_with_health(
                        asyncio.gather(send_prompt(), drain_stdout(out, progress_file),
                                       drain_stderr(err), process.wait()),
                        task.on_health_check, task.health_interval_seconds,
                    ),
                    timeout=task.timeout_seconds,
                )
        except TimeoutError as exc:
            await _terminate_process(process)
            raise CodexCodingError("CODEX_CODING_TIMEOUT") from exc
        except BaseException:
            await _terminate_process(process)
            raise

        if process.returncode != 0:
            failure = runtime_failure(AuthTarget("codex"), stderr_path.read_text(encoding="utf-8", errors="replace"))
            if failure is not None:
                raise failure
            raise CodexCodingError(f"CODEX_CODING_FAILED({process.returncode})")
        if not thread_started or not terminal or not message:
            raise CodexCodingError("CODEX_CODING_INCOMPLETE")
        try:
            digest = persist_report(final_path, message)
        except CodingReportError as exc:
            raise CodexCodingError(str(exc)) from exc
        result = CodingResult(
            pr_id=task.pr_id, phase=task.phase, adapter="codex", model=self.model,
            status="COMPLETED", exit_code=process.returncode,
            duration_seconds=round(time.monotonic() - started, 3),
            event_count=event_count, tool_calls=tool_calls, failed_tools=failed_tools,
            session_id=session_id, stdout_path=str(stdout_path),
            stderr_path=str(stderr_path), progress_path=str(progress_path),
            attempt_id=task.attempt_id or None,
            final_report_path=str(final_path), final_report_sha256=digest,
        )
        with _private_binary(result_path) as handle:
            handle.write((json.dumps(asdict(result), sort_keys=True, indent=2) + "\n").encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        return result
