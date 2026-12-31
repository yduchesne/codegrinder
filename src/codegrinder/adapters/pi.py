"""Pi CLI adapter using the configured provider and model."""
from __future__ import annotations

import asyncio
import io
import json
import os
import re
import signal
import subprocess
import tempfile
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

from ..interfaces import (
    AgentExecutionError, CodingPreSpawnFailure, CodingProgress, CodingResult, CodingTask,
    FixtureQualificationTask, PreflightTask, PreflightResult, ProviderDiagnosticError,
    ProviderDiagnosticTask,
)
from ..coding_reports import CodingReportError, extract_final_report, persist_report, report_path
from ..authentication import AuthTarget, auth_code, pi_event_auth_code, runtime_failure, wait_with_health
from ..prompt_artifacts import read_snapshot, verified_prompt
from .native_probe import (
    FixtureProbeFailure, ProbeFailureReason, parse_probe_stream, probe_environment, probe_prompt,
    run_probe_process, validate_pi_probe,
)


def classify_provider_error(value: object) -> str | None:
    """Only explicit provider error metadata, never assistant prose/tool output.

    Pi exposes the upstream HTTP status and JSON error envelope in its root
    terminal error. A generic timeout, quota or unknown error is not evidence
    of a temporary provider outage.
    """
    if not isinstance(value, str) or len(value) > 32768:
        return None
    match = re.match(r"^([45][0-9]{2}):\s*(.*)$", value.strip(), re.DOTALL)
    if match is None:
        return None
    status = int(match.group(1))
    try:
        payload = json.loads(match.group(2))
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    error = payload.get("error", payload)
    if not isinstance(error, dict):
        return None
    identifiers = {error[k].lower() for k in ("type", "code") if isinstance(error.get(k), str)}
    message = error.get("message")
    # DeepSeek's explicit billing envelope is not a transient outage. Require
    # the exact status, identifier and balance message; never infer billing from
    # an HTTP status alone, assistant prose or a conflicting provider error.
    if (status == 402 and identifiers == {"insufficient_balance_error"}
            and isinstance(message, str)
            and re.fullmatch(r"Insufficient Balance(?: \(request_id: [A-Za-z0-9_-]+\))?", message.strip())):
        return "PROVIDER_CREDIT_EXHAUSTED"
    if (any(any(term in item for term in ("quota", "balance", "billing", "credit", "payment", "auth",
                                                       "safety", "policy", "moderation", "content_filter", "refusal"))
            for item in identifiers)
            or isinstance(message, str) and any(term in message.lower() for term in
                ("insufficient quota", "insufficient balance", "insufficient credit", "billing", "payment required",
                 "exhausted quota", "quota exceeded", "flagged for possible cybersecurity risk",
                 "safety restriction", "content policy", "content filter", "policy violation"))):
        return None
    if status == 429 and identifiers & {"rate_limit_error", "rate_limit_exceeded", "rate_limited",
                                       "too_many_requests", "rate_limit"}:
        return "PROVIDER_RATE_LIMITED"
    if status in (500, 502, 503, 504):
        return "PROVIDER_UNAVAILABLE"
    if status == 408 and identifiers & {"timeout", "request_timeout", "timeout_error"}:
        return "PROVIDER_TIMEOUT"
    return None


class PiAdapterError(AgentExecutionError):
    pass


class PiPreSpawnError(PiAdapterError, CodingPreSpawnFailure):
    """A Pi coding launch failed before any child process was created."""


class PiCompletionError(PiAdapterError):
    """An allowlisted terminal-event failure, never raw provider text."""

    def __init__(self, code: str, *, provider_failure: str | None = None):
        self.code = code
        self.provider_failure = provider_failure
        prefix = "PI_MESSAGE_AFTER_SETTLED" if code == "AFTER_SETTLED" else "PI_INCOMPLETE"
        if provider_failure == "PROVIDER_CREDIT_EXHAUSTED":
            prefix = provider_failure
        super().__init__(f"{prefix}: {code}")


@dataclass
class PiCompletion:
    """Track the root invocation's final assistant and settled boundary.

    Older Pi builds omit the abort flag. Accept that shape only with an
    explicit final agent_end (willRetry=false) and successful assistant stop.
    The explicit aborted=false form remains compatible with older streams
    lacking agent_end. Never use agent_end alone as terminal evidence.
    """

    assistant: dict | None = None
    settled: bool = False
    aborted: bool | None = None
    ended_without_retry: bool = False
    retry_pending: bool = False
    retry_failed: bool = False
    agent_running: bool = False
    retry_failure_code: str | None = None
    expected_provider: str | None = None
    expected_model: str | None = None

    def observe(self, event: dict) -> None:
        # Subagent events are not evidence for the root invocation.
        if event.get("parentToolCallId") is not None:
            return
        kind = event["type"]
        message = event.get("message")
        assistant_end = (kind == "message_end" and isinstance(message, dict)
                         and message.get("role") == "assistant")
        if self.settled and (assistant_end or kind in {
            "agent_start", "agent_end", "agent_settled", "turn_start",
            "tool_execution_start", "tool_execution_end", "auto_retry_start", "auto_retry_end",
            "compaction_start", "compaction_end", "message_start", "message_update",
        }):
            raise PiCompletionError("AFTER_SETTLED")
        if kind == "agent_start":
            self.agent_running = True
            self.ended_without_retry = False
            self.retry_failed = False
            self.retry_failure_code = None
            self.assistant = None
        elif assistant_end:
            self.assistant = message
            self.ended_without_retry = False
        elif kind == "agent_end":
            self.agent_running = False
            if "willRetry" in event and type(event["willRetry"]) is not bool:
                raise PiCompletionError("INVALID_RETRY_FLAG")
            if "willRetry" in event:
                self.retry_pending = event["willRetry"]
                self.ended_without_retry = not self.retry_pending
            else:
                self.ended_without_retry = False
        elif kind == "auto_retry_start":
            self.retry_pending = True
            self.ended_without_retry = False
        elif kind == "auto_retry_end":
            if type(event.get("success")) is not bool:
                raise PiCompletionError("INVALID_RETRY_FLAG")
            # Both outcomes end the retry. Wait for settlement to check for
            # aborts and keep finalError confined to the private transcript.
            self.retry_pending = False
            self.retry_failed = not event["success"]
            self.retry_failure_code = classify_provider_error(event.get("finalError")) if self.retry_failed else None
        elif kind == "compaction_end" and "willRetry" in event:
            if type(event["willRetry"]) is not bool:
                raise PiCompletionError("INVALID_RETRY_FLAG")
            if event["willRetry"]:
                self.retry_pending = True
                self.ended_without_retry = False
        elif kind == "agent_settled":
            if "aborted" in event and type(event["aborted"]) is not bool:
                raise PiCompletionError("INVALID_ABORT_FLAG")
            self.settled = True
            self.aborted = event.get("aborted")

    def finish(self) -> dict:
        if not self.settled:
            raise PiCompletionError("MISSING_SETTLED")
        if self.aborted is True:
            raise PiCompletionError("ABORTED")
        if self.retry_pending or (self.agent_running and self.aborted is None):
            raise PiCompletionError("RETRY_OR_RUN_PENDING")
        if self.aborted is None and not self.ended_without_retry:
            raise PiCompletionError("MISSING_TERMINAL_EVIDENCE")
        if self.assistant is None:
            raise PiCompletionError("MISSING_ASSISTANT")
        provider_failure = None
        if (self.assistant.get("stopReason") == "error"
                and (self.expected_provider is None or self.assistant.get("provider") in (None, self.expected_provider))
                and (self.expected_model is None or self.assistant.get("model") in (None, self.expected_model))):
            assistant_error = self.assistant.get("errorMessage")
            assistant_code = classify_provider_error(assistant_error)
            if self.retry_failed:
                if assistant_code == self.retry_failure_code or assistant_error is None:
                    provider_failure = self.retry_failure_code
            else:
                provider_failure = assistant_code
        if self.retry_failed:
            raise PiCompletionError("RETRY_FAILED", provider_failure=provider_failure)
        if self.assistant.get("stopReason") != "stop":
            raise PiCompletionError("ASSISTANT_NOT_SUCCESSFUL", provider_failure=provider_failure)
        return self.assistant


def decode_pi_event(line: str) -> dict:
    try:
        event = json.loads(line)
    except (ValueError, TypeError) as exc:
        raise PiAdapterError("PI_INVALID_JSONL") from exc
    if not isinstance(event, dict) or not isinstance(event.get("type"), str):
        raise PiAdapterError("PI_INVALID_JSONL: object/event type required")
    return event


def validate_pi_events(text: str, *, provider: str | None = None, model: str | None = None) -> dict:
    completion = PiCompletion(expected_provider=provider, expected_model=model)
    # LF only: U+2028/U+2029 inside JSON strings are not record boundaries.
    for line in text.split("\n"):
        if line.strip():
            completion.observe(decode_pi_event(line))
    return completion.finish()


def credit_failure_from_transcript(raw: bytes, *, provider: str, model: str) -> str | None:
    """Verify bounded root terminal evidence without invoking an agent.

    Legacy failed transcripts are private attempt artifacts, not successful
    reports. Require the same completion/settlement contract as live Pi.
    """
    if len(raw) > 128 * 1024 * 1024:
        return None
    completion = PiCompletion(expected_provider=provider, expected_model=model)
    count = 0
    try:
        for line in io.BytesIO(raw):
            line = line.removesuffix(b"\n")
            if len(line) > 4 * 1024 * 1024:
                return None
            if line.strip():
                count += 1
                if count > 1_000_000:
                    return None
                completion.observe(decode_pi_event(line.decode("utf-8")))
        completion.finish()
    except PiCompletionError as exc:
        if exc.provider_failure == "PROVIDER_CREDIT_EXHAUSTED":
            return exc.code
    except (PiAdapterError, UnicodeError, ValueError, RecursionError):
        pass
    return None


@dataclass(frozen=True)
class PiAdapter:
    supports_preflight_backoff = True
    supports_provider_backoff = True

    provider: str = "deepseek"
    model: str = "deepseek-flash"
    reasoning_effort: str = "high"
    executable: str = "pi"

    def __post_init__(self) -> None:
        if (not isinstance(self.provider, str) or not self.provider.strip()
                or not isinstance(self.model, str) or not self.model.strip()):
            raise ValueError(
                "PI_IDENTITY_INVALID: 'provider' and 'model' must be "
                "nonempty strings; 'provider' is required only for adapter='pi'"
            )
        if self.reasoning_effort not in {
            "off", "minimal", "low", "medium", "high", "xhigh", "max",
        }:
            raise ValueError(
                f"PI_REASONING_EFFORT_INVALID: {self.reasoning_effort!r}; "
                "supported values: 'off', 'minimal', 'low', 'medium', "
                "'high', 'xhigh', 'max'; "
                "the selected provider/model may support fewer levels"
            )

    def identity(self) -> dict[str, str]:
        return {
            "adapter": "pi", "provider": self.provider, "model": self.model,
            "reasoning_effort": self.reasoning_effort,
        }

    def preflight(self, task: PreflightTask) -> PreflightResult:
        """Check auth and run a no-tools, no-session probe on the selected model."""
        timeout = max(1, task.timeout_seconds)
        deadline = time.monotonic() + timeout
        probe_started = False
        try:
            auth = subprocess.run(
                [
                    self.executable, "auth", "check", "--provider", self.provider,
                    "--model", self.model, "--json",
                ],
                cwd=task.repo, capture_output=True, text=True,
                timeout=min(20, timeout), check=False,
            )
            # Status codes: 0 ready; 1 not ready; 2 invalid.
            # Output is deliberately not logged (it may contain sensitive data).
            if auth.returncode:
                return PreflightResult.failed(auth_code(auth.stderr) or "AUTH_NOT_READY")
            probe_started = True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return PreflightResult.failed("MODEL_PROBE_TIMEOUT")
            probe = subprocess.run(
                [
                    self.executable, "--mode", "json", "--no-session", "--no-tools",
                    "--no-extensions", "--no-skills", "--no-context-files",
                    "--provider", self.provider, "--model", self.model,
                    "--thinking", self.reasoning_effort,
                ],
                cwd=task.repo, capture_output=True, text=True, encoding="utf-8",
                input="Reply with exactly CODEGRINDER_PREFLIGHT_OK. Do not use tools.",
                timeout=remaining, check=False,
            )
        except FileNotFoundError:
            return PreflightResult.failed("HARNESS_NOT_INSTALLED")
        except subprocess.TimeoutExpired:
            return PreflightResult.failed("MODEL_PROBE_TIMEOUT" if probe_started else "AUTHENTICATION_CHECK_TIMEOUT")
        except UnicodeError:
            return PreflightResult.failed("MODEL_PROBE_INVALID_OUTPUT" if probe_started else "AUTHENTICATION_CHECK_FAILED")
        except OSError:
            return PreflightResult.failed("HARNESS_EXECUTION_FAILED")
        failure_code = pi_event_auth_code(probe.stdout)
        if failure_code:
            return PreflightResult.failed(failure_code)
        if probe.returncode:
            return PreflightResult.failed(auth_code(probe.stderr) or "MODEL_PROBE_FAILED")
        try:
            assistant = validate_pi_events(probe.stdout, provider=self.provider, model=self.model)
            content = assistant.get("content")
            if not isinstance(content, list) or not content:
                return PreflightResult.failed("MODEL_PROBE_UNVERIFIED")
            text = "".join(item["text"] for item in content
                           if isinstance(item, dict) and item.get("type") == "text"
                           and isinstance(item.get("text"), str))
            if text.strip() != "CODEGRINDER_PREFLIGHT_OK":
                return PreflightResult.failed("MODEL_PROBE_UNVERIFIED")
            # Pi permits fuzzy --model matching. Verify the actual selection.
            if (assistant.get("provider") != self.provider
                    or assistant.get("model") != self.model):
                return PreflightResult.failed("MODEL_SELECTION_MISMATCH")
            if ("thinkingLevel" in assistant
                    and assistant["thinkingLevel"] != self.reasoning_effort):
                return PreflightResult.failed("MODEL_THINKING_MISMATCH")
        except PiCompletionError as exc:
            return PreflightResult.failed(exc.provider_failure or "PI_PROBE_" + exc.code)
        except (PiAdapterError, ValueError, TypeError, AttributeError):
            return PreflightResult.failed("MODEL_PROBE_INVALID_OUTPUT")
        return PreflightResult.passed()

    def assess_provider_notice(self, task: ProviderDiagnosticTask) -> object:
        """Request JSON from the historical Pi provider in a tool-free session."""
        output = task.directory / "assessment.stdout"
        prompt = (task.prompt + "\nReturn only one JSON object conforming to this schema:\n"
                  + json.dumps(task.schema, sort_keys=True))
        with output.open("wb") as stream:
            result = subprocess.run(
                [
                    self.executable, "--mode", "json", "--no-session", "--no-tools",
                    "--no-extensions", "--no-skills", "--no-context-files",
                    "--provider", self.provider, "--model", self.model,
                    "--thinking", self.reasoning_effort,
                ],
                cwd=task.directory, input=prompt, text=True,
                stdout=stream, stderr=subprocess.DEVNULL,
                timeout=task.timeout_seconds, check=False,
            )
        if result.returncode:
            raise ProviderDiagnosticError("PROVIDER_ASSESSMENT_FAILED")
        try:
            raw = read_snapshot(output, limit=4 * 1024 * 1024).decode("utf-8")
            completion = PiCompletion(expected_provider=self.provider, expected_model=self.model)
            for line in raw.split("\n"):
                if not line.strip():
                    continue
                event = decode_pi_event(line)
                if (event.get("parentToolCallId") is not None
                        or event["type"] in {"tool_execution_start", "tool_execution_end", "tool_execution_update"}):
                    raise ProviderDiagnosticError("PROVIDER_ASSESSMENT_INVALID")
                completion.observe(event)
            assistant = completion.finish()
            if (assistant.get("provider") != self.provider or assistant.get("model") != self.model
                    or ("thinkingLevel" in assistant and assistant["thinkingLevel"] != self.reasoning_effort)):
                raise ProviderDiagnosticError("PROVIDER_ASSESSMENT_IDENTITY_MISMATCH")
            content = assistant.get("content")
            if not isinstance(content, list) or any(
                not isinstance(item, dict) or item.get("type") not in {"text", "thinking"} for item in content
            ):
                raise ProviderDiagnosticError("PROVIDER_ASSESSMENT_INVALID")
            text = "".join(item["text"] for item in content
                           if item.get("type") == "text" and isinstance(item.get("text"), str))
            if not text or len(text.encode("utf-8")) > task.max_response_bytes:
                raise ProviderDiagnosticError("PROVIDER_ASSESSMENT_INVALID")
            return json.loads(text)
        except (PiAdapterError, ValueError, UnicodeError, RecursionError) as exc:
            raise ProviderDiagnosticError("PROVIDER_ASSESSMENT_INVALID") from exc

    def _coding_argv(self, session_dir: Path) -> list[str]:
        return [
            self.executable, "--mode", "json", "--provider", self.provider,
            "--model", self.model, "--thinking", self.reasoning_effort,
            "--session-dir", str(session_dir),
        ]

    @staticmethod
    def _environment(environment: object | None) -> dict[str, str] | None:
        if environment is None:
            return None
        if not isinstance(environment, dict):
            raise PiPreSpawnError("PI_ENVIRONMENT_INVALID")
        return dict(environment)

    def qualify_fixture(self, task: FixtureQualificationTask) -> None:
        """Prove the selected Pi JSON launch boundary can reach a fixture."""
        if not isinstance(task, FixtureQualificationTask):
            raise FixtureProbeFailure()
        session_dir = task.state_dir / "pi-qualification"
        session_dir.mkdir(parents=True, exist_ok=True)
        base = task.environment if task.environment is not None else os.environ
        environment = probe_environment(base, task.marker, task.url)
        output = run_probe_process(
            self._coding_argv(session_dir), cwd=task.worktree, input_text=probe_prompt(),
            environment=environment, timeout_seconds=task.timeout_seconds,
        )
        events = parse_probe_stream(output)
        validate_pi_probe(events, task.marker)
        completion = PiCompletion(
            expected_provider=self.provider, expected_model=self.model,
        )
        try:
            for event in events:
                completion.observe(dict(event))
            completion.finish()
        except PiCompletionError:
            raise FixtureProbeFailure(reason=ProbeFailureReason.INVALID_TERMINAL) from None

    def execute(self, task: CodingTask) -> CodingResult:
        """Sync compatibility wrapper; async hosts should await execute_async()."""
        return asyncio.run(self.execute_async(task))

    async def execute_async(self, task: CodingTask) -> CodingResult:
        """Drain Pi's stdout/stderr concurrently and convert JSONL to safe progress."""
        task.artifacts.mkdir(parents=True, exist_ok=True)
        session_dir = task.state_dir / "pi-sessions" / task.pr_id
        session_dir.mkdir(parents=True, exist_ok=True)
        name = f"{task.phase}-{task.fixup_number}"
        if task.attempt_id:
            name += f"-{task.attempt_id}"
        stdout_path = task.artifacts / f"{name}.stdout"
        stderr_path = task.artifacts / f"{name}.stderr"
        progress_path = task.artifacts / f"{name}.progress.jsonl"
        result_path = task.artifacts / f"{name}.result.json"
        final_report_path = report_path(
            task.artifacts, phase=task.phase,
            fixup_number=task.fixup_number, attempt_id=task.attempt_id,
        )
        args = self._coding_argv(session_dir)
        environment = self._environment(task.environment)
        payload = verified_prompt(task.prompt, task.prompt_input).encode("utf-8")
        process = None
        try:
            # Pi reads non-TTY stdin in JSON mode. A private temporary file
            # supplies the verified bytes without ARG_MAX limits, process-list
            # exposure, or a pipe writer that can deadlock before stdout drains.
            input_file = tempfile.TemporaryFile(mode="w+b", dir=task.artifacts)
            try:
                input_file.write(payload)
                input_file.seek(0)
                process = await asyncio.create_subprocess_exec(
                    *args, cwd=str(task.worktree), stdin=input_file,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                    start_new_session=True, env=environment,
                )
            except OSError as exc:
                raise PiPreSpawnError("PI_LAUNCH_FAILED") from exc
            finally:
                if process is None:
                    try:
                        input_file.close()
                    except OSError:
                        pass
        except OSError as exc:
            raise PiPreSpawnError("PI_LAUNCH_FAILED") from exc
        try:
            if task.on_process_started is not None:
                if type(process.pid) is not int or process.pid <= 0:
                    raise PiAdapterError("PI_PROCESS_ID_INVALID")
                task.on_process_started(process.pid)
        except BaseException:
            try:
                input_file.close()
            except OSError:
                pass
            await _terminate_process(process)
            raise
        try:
            input_file.close()
        except OSError as exc:
            # The child already exists, so this is never pre-spawn evidence.
            await _terminate_process(process)
            raise PiAdapterError("PI_INPUT_FILE_CLOSE_FAILED") from exc
        stdout_stream, stderr_stream = process.stdout, process.stderr
        if stdout_stream is None or stderr_stream is None:
            await _terminate_process(process)
            raise PiAdapterError("PI_MISSING_OUTPUT_STREAM")

        started = time.monotonic()
        event_count = 0
        tool_calls = 0
        failed_tools = 0
        session_id: str | None = None
        completion = PiCompletion(expected_provider=self.provider, expected_model=self.model)
        progress_sequence = 0
        updates = 0
        max_line_bytes = 4 * 1024 * 1024
        max_stdout_bytes = 128 * 1024 * 1024
        max_stderr_bytes = 8 * 1024 * 1024

        def record(event_type: str, progress_file, tool_name: str | None = None) -> None:
            nonlocal progress_sequence
            progress_sequence += 1
            tool = (
                tool_name if isinstance(tool_name, str)
                and re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", tool_name) else None
            )
            progress = CodingProgress(
                pr_id=task.pr_id, phase=task.phase,
                sequence=progress_sequence,
                elapsed_seconds=round(time.monotonic() - started, 3),
                event_type=event_type, tool_name=tool,
            )
            progress_file.write(
                (json.dumps(asdict(progress), sort_keys=True) + "\n").encode("utf-8")
            )
            progress_file.flush()
            if task.on_progress is not None:
                task.on_progress(progress)

        def consume(raw: bytes, progress_file) -> None:
            nonlocal event_count, tool_calls, failed_tools, session_id, updates
            if len(raw) > max_line_bytes:
                raise PiAdapterError("PI_EVENT_TOO_LARGE")
            try:
                event = decode_pi_event(raw.decode("utf-8"))
            except UnicodeDecodeError as exc:
                raise PiAdapterError("PI_INVALID_JSONL") from exc
            completion.observe(event)
            event_count += 1
            if event_count > 1_000_000:
                raise PiAdapterError("PI_EVENT_COUNT_LIMIT")
            kind = event["type"]
            if kind == "session" and isinstance(event.get("id"), str):
                session_id = event["id"][:128]
            if kind == "message_end" and isinstance(event.get("message"), dict):
                if event["message"].get("role") == "assistant":
                    record("assistant_message", progress_file)
            elif kind == "tool_execution_start":
                tool_calls += 1
                record("tool_started", progress_file, event.get("toolName"))
            elif kind == "tool_execution_end":
                if event.get("isError") is True:
                    failed_tools += 1
                record("tool_finished", progress_file, event.get("toolName"))
            elif kind in {
                "agent_start", "agent_settled", "turn_start", "turn_end",
                "auto_retry_start", "auto_retry_end", "compaction_start", "compaction_end",
            }:
                record(kind, progress_file)
            elif kind == "message_update":
                updates += 1
                if updates % 100 == 0:
                    record("stream_activity", progress_file)

        async def drain_stdout(output, progress_file) -> None:
            buffer = b""
            total = 0
            while True:
                chunk = await stdout_stream.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_stdout_bytes:
                    raise PiAdapterError("PI_STDOUT_LIMIT")
                output.write(chunk)
                output.flush()
                buffer += chunk
                if len(buffer) > max_line_bytes and b"\n" not in buffer:
                    raise PiAdapterError("PI_EVENT_TOO_LARGE")
                while b"\n" in buffer:
                    raw, buffer = buffer.split(b"\n", 1)
                    if raw.strip():
                        consume(raw, progress_file)
                if len(buffer) > max_line_bytes:
                    raise PiAdapterError("PI_EVENT_TOO_LARGE")
            if buffer.strip():
                consume(buffer, progress_file)

        async def drain_stderr(output) -> None:
            total = 0
            while True:
                chunk = await stderr_stream.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_stderr_bytes:
                    raise PiAdapterError("PI_STDERR_LIMIT")
                output.write(chunk)
                output.flush()

        try:
            with (
                _private_binary(stdout_path) as out,
                _private_binary(stderr_path) as err,
                _private_binary(progress_path) as progress,
            ):
                record("started", progress)
                await asyncio.wait_for(
                    wait_with_health(
                        asyncio.gather(drain_stdout(out, progress), drain_stderr(err), process.wait()),
                        task.on_health_check, task.health_interval_seconds,
                    ),
                    timeout=task.timeout_seconds,
                )
        except TimeoutError as exc:
            await _terminate_process(process)
            raise PiAdapterError("PI_TIMEOUT") from exc
        except BaseException:
            await _terminate_process(process)
            raise

        assistant = completion.assistant
        if assistant is not None and assistant.get("stopReason") == "error":
            failure = runtime_failure(AuthTarget("pi", self.provider, self.model), assistant.get("errorMessage"))
            if failure is not None:
                raise failure
        if process.returncode != 0:
            failure = runtime_failure(AuthTarget("pi", self.provider, self.model),
                                      stderr_path.read_text(encoding="utf-8", errors="replace"))
            if failure is not None:
                raise failure
            raise PiAdapterError(f"PI_FAILED({process.returncode})")
        assistant = completion.finish()
        if (
            assistant.get("provider") is not None
            and assistant.get("provider") != self.provider
        ) or (
            assistant.get("model") is not None and assistant.get("model") != self.model
        ):
            raise PiAdapterError("PI_MODEL_SELECTION_MISMATCH")

        # Only the final completed assistant message contributes report text.
        # Intermediate model output and tool traces remain in the private JSONL.
        try:
            report = extract_final_report(assistant)
            report_sha256 = persist_report(final_report_path, report)
        except CodingReportError as exc:
            raise PiAdapterError(str(exc)) from exc

        result = CodingResult(
            pr_id=task.pr_id, phase=task.phase, adapter="pi",
            model=self.model, status="COMPLETED",
            exit_code=process.returncode,
            duration_seconds=round(time.monotonic() - started, 3),
            event_count=event_count, tool_calls=tool_calls,
            failed_tools=failed_tools, session_id=session_id,
            stdout_path=str(stdout_path), stderr_path=str(stderr_path),
            progress_path=str(progress_path), attempt_id=task.attempt_id or None,
            final_report_path=str(final_report_path),
            final_report_sha256=report_sha256,
        )
        with _private_binary(result_path) as handle:
            handle.write((json.dumps(asdict(result), sort_keys=True, indent=2) + "\n").encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        return result


@contextmanager
def _private_binary(path: Path):
    """Keep raw agent traces restricted to the current user."""
    fd = os.open(path, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
    os.chmod(path, 0o600)
    with os.fdopen(fd, "wb") as handle:
        yield handle


async def _terminate_process(process) -> None:
    if process.returncode is not None:
        return
    try:
        # Pi runs in a dedicated process group, so child tools are terminated
        # together on timeout or a failed progress callback.
        pid = getattr(process, "pid", None)
        if type(pid) is int and pid > 0:
            os.killpg(pid, signal.SIGTERM)
        else:
            process.terminate()
    except ProcessLookupError:
        return
    try:
        await asyncio.wait_for(process.wait(), timeout=5)
    except TimeoutError:
        try:
            pid = getattr(process, "pid", None)
            if type(pid) is int and pid > 0:
                os.killpg(pid, signal.SIGKILL)
            else:
                process.kill()
        except ProcessLookupError:
            pass
        try:
            # KILL delivery is not proof of process-group exit. Bound this
            # final reap as well; the fixture session still decides cleanup
            # from its saved identity and independent observation.
            await asyncio.wait_for(process.wait(), timeout=5)
        except TimeoutError:
            return
