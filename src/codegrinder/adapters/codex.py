"""Codex CLI adapter for read-only planning and independent review."""
from __future__ import annotations

import json
import os
import signal
import subprocess
import time
from dataclasses import dataclass

from ..interfaces import (
    AgentExecutionError, PreflightResult, PreflightTask, StructuredTask,
    ProviderDiagnosticError, ProviderDiagnosticTask,
)
from ..authentication import AuthTarget, auth_code, communicate_with_health, runtime_failure
from ..prompt_artifacts import read_snapshot, verified_prompt


class CodexAdapterError(AgentExecutionError):
    pass


@dataclass(frozen=True)
class CodexAdapter:
    supports_preflight_backoff = True
    model: str = "gpt-6-sol"
    reasoning_effort: str = "high"
    executable: str = "codex"

    def __post_init__(self) -> None:
        if not isinstance(self.model, str) or not self.model.strip():
            raise ValueError("CODEX_MODEL_INVALID: model must be a nonempty string")
        if self.reasoning_effort not in {"low", "medium", "high", "xhigh"}:
            raise ValueError(
                f"CODEX_REASONING_EFFORT_INVALID: {self.reasoning_effort!r}; "
                "supported values: 'low', 'medium', 'high', 'xhigh'; "
                "the selected model may support fewer levels"
            )

    def identity(self) -> dict[str, str]:
        return {"adapter": "codex", "model": self.model, "reasoning_effort": self.reasoning_effort}

    def preflight(self, task: PreflightTask) -> PreflightResult:
        """Verify Codex authentication and the configured model using a read-only probe.

        A successful login alone is insufficient: the model may be unavailable
        or authorization may expire between authentication and execution.
        No CLI stderr or credential-bearing output is retained or surfaced.
        """
        timeout = max(1, task.timeout_seconds)
        deadline = time.monotonic() + timeout
        probe_started = False
        try:
            auth = subprocess.run(
                [self.executable, "login", "status"],
                cwd=task.repo, capture_output=True, text=True,
                timeout=min(20, timeout), check=False,
            )
            if auth.returncode:
                return PreflightResult.failed(auth_code(auth.stdout + "\n" + auth.stderr) or "AUTH_NOT_READY")
            probe_started = True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return PreflightResult.failed("MODEL_PROBE_TIMEOUT")
            probe = subprocess.run(
                [
                    self.executable, "exec", "--ephemeral",
                    "--sandbox", "read-only", "--model", self.model,
                    "-c", f"model_reasoning_effort={self.reasoning_effort}",
                    "-",
                ],
                cwd=task.repo,
                input="Reply with exactly CODEGRINDER_PREFLIGHT_OK. Do not use tools.",
                capture_output=True, text=True,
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
        if probe.returncode:
            return PreflightResult.failed(auth_code(probe.stderr) or "MODEL_PROBE_FAILED")
        if "CODEGRINDER_PREFLIGHT_OK" not in probe.stdout:
            return PreflightResult.failed("MODEL_PROBE_UNVERIFIED")
        return PreflightResult.passed()

    def assess_provider_notice(self, task: ProviderDiagnosticTask) -> object:
        """Isolated advisory request; never resume the original coding session."""
        schema = task.directory / "schema.json"
        answer = task.directory / "assessment.json"
        schema.write_text(json.dumps(task.schema), encoding="utf-8")
        result = subprocess.run(
            [
                self.executable, "exec", "--ephemeral", "--skip-git-repo-check",
                "--sandbox", "read-only", "-c", 'approval_policy="never"',
                "--model", self.model, "-c", f"model_reasoning_effort={self.reasoning_effort}",
                "--output-schema", str(schema), "-o", str(answer), "-",
            ],
            cwd=task.directory, input=task.prompt, text=True,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=task.timeout_seconds, check=False,
        )
        if result.returncode:
            raise ProviderDiagnosticError("PROVIDER_ASSESSMENT_FAILED")
        return json.loads(read_snapshot(answer, limit=task.max_response_bytes))

    def execute(self, task: StructuredTask) -> dict:
        prompt = verified_prompt(task.prompt, task.prompt_input)
        task.artifacts.mkdir(parents=True, exist_ok=True)
        output = task.artifacts / (task.phase + ".json")
        if output.exists():
            output.unlink()  # Never accept stale JSON after a failed invocation.
        args = [
            self.executable, "exec", "--model", self.model,
            "-c", f"model_reasoning_effort={self.reasoning_effort}",
            "--sandbox", "read-only", "--output-schema", str(task.schema),
            "-o", str(output), "-",
        ]
        if task.on_process_started is None and task.on_health_check is None:
            completed = subprocess.run(
                args, cwd=task.worktree, input=prompt,
                capture_output=True, text=True, encoding="utf-8",
                timeout=task.timeout_seconds, check=False,
            )
        else:
            # Spawn with a dedicated session so restart detection can also
            # account for surviving subprocess-group descendants.
            process = subprocess.Popen(
                args, cwd=task.worktree, stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, encoding="utf-8", start_new_session=True,
            )
            try:
                if task.on_process_started is not None:
                    task.on_process_started(process.pid)
                stdout, stderr = communicate_with_health(
                    process, prompt=prompt, timeout=task.timeout_seconds,
                    callback=task.on_health_check, interval=task.health_interval_seconds,
                )
            except BaseException:
                # CLI workers execute inside a dedicated process session.
                # Terminate child tools as well as the harness itself.
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                try:
                    process.communicate(timeout=3)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    process.communicate()
                raise
            completed = subprocess.CompletedProcess(
                args, process.returncode, stdout, stderr,
            )
        (task.artifacts / (task.phase + ".stdout")).write_text(completed.stdout, encoding="utf-8")
        (task.artifacts / (task.phase + ".stderr")).write_text(completed.stderr, encoding="utf-8")
        if completed.returncode:
            failure = runtime_failure(AuthTarget("codex"), completed.stderr)
            if failure is not None:
                raise failure
            raise CodexAdapterError(f"CODEX_FAILED({completed.returncode}): {completed.stderr[-650:]}")
        if not output.is_file():
            raise CodexAdapterError(f"CODEX_MISSING_OUTPUT: {task.phase}")
        try:
            result = json.loads(output.read_text(encoding="utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise CodexAdapterError(f"CODEX_INVALID_JSON: {task.phase}") from exc
        if not isinstance(result, dict):
            raise CodexAdapterError("CODEX_INVALID_JSON: expected object")
        return result
