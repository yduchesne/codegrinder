"""Supervised child that runs one ordered fixture-enabled VERIFY check list.

The parent passes a private, secret-free manifest path on argv and fixture
connection values only through the inherited environment. This process writes
bounded, redacted attempt-scoped artifacts and a small non-secret summary.
It never writes a raw fixture value or an unbounded subprocess stream.
"""
from __future__ import annotations

import json
import os
import selectors
import subprocess
import sys
import time
from pathlib import Path

from . import check_artifacts
from .atomic_store import _atomic_bytes
from .coverage_checks import line_coverage_failure
from .step_results import classify_check_failure

_CHUNK = 64 * 1024
_MAX_MANIFEST_BYTES = 1024 * 1024
_MAX_OUTPUT_BYTES = 4 * 1024 * 1024
_PLACEHOLDER = "[REDACTED]"


class _CaptureFailure(Exception):
    """Internal marker for a bounded capture or deadline failure."""


def _json_bytes(value: dict) -> bytes:
    return (json.dumps(value, indent=2, sort_keys=True) + "\n").encode("utf-8")


def _write(path: Path, payload: bytes) -> None:
    _atomic_bytes(path, payload)


def _redact(text: str, secrets: tuple[str, ...]) -> str:
    for value in secrets:
        text = text.replace(value, _PLACEHOLDER)
    return text


def _read_manifest(path: Path) -> dict:
    try:
        data = path.read_bytes()
    except OSError:
        raise SystemExit(2) from None
    if len(data) > _MAX_MANIFEST_BYTES:
        raise SystemExit(2)
    try:
        value = json.loads(data.decode("utf-8"))
    except (UnicodeError, ValueError, RecursionError):
        raise SystemExit(2) from None
    if not isinstance(value, dict):
        raise SystemExit(2)
    return value


def _pump(process: subprocess.Popen[bytes], deadline: float) -> tuple[bytes, bytes, str | None]:
    """Drain both pipes with fixed bounds and a hard per-command deadline."""
    selector = selectors.DefaultSelector()
    stdout = bytearray()
    stderr = bytearray()
    stdout_count = 0
    stderr_count = 0
    overflow = False
    assert process.stdout is not None and process.stderr is not None
    try:
        os.set_blocking(process.stdout.fileno(), False)
        os.set_blocking(process.stderr.fileno(), False)
        selector.register(process.stdout, selectors.EVENT_READ, "stdout")
        selector.register(process.stderr, selectors.EVENT_READ, "stderr")
        while selector.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return bytes(stdout), bytes(stderr), "VERIFY_CHECK_TIMEOUT"
            for key, _events in selector.select(min(0.1, remaining)):
                pipe = key.fileobj
                try:
                    chunk = os.read(key.fd, _CHUNK)
                except BlockingIOError:
                    continue
                except OSError:
                    raise _CaptureFailure() from None
                if not chunk:
                    selector.unregister(pipe)
                    continue
                if key.data == "stdout":
                    stdout_count += len(chunk)
                    if stdout_count > _MAX_OUTPUT_BYTES:
                        overflow = True
                        break
                    stdout.extend(chunk)
                else:
                    stderr_count += len(chunk)
                    if stderr_count > _MAX_OUTPUT_BYTES:
                        overflow = True
                        break
                    stderr.extend(chunk)
            if overflow:
                break
    finally:
        selector.close()
    return bytes(stdout), bytes(stderr), "VERIFY_RUNNER_FAILED" if overflow else None


def _run_check(command: str, cwd: str, timeout_seconds: int, *,
               artifact_dir: Path | None = None) -> tuple[int | None, bytes, bytes, str | None]:
    environment = dict(os.environ)
    if artifact_dir is not None:
        environment[check_artifacts.ENV] = str(artifact_dir)
    try:
        process = subprocess.Popen(
            ["bash", "-lc", command],
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            close_fds=True,
            env=environment,
        )
    except (OSError, ValueError):
        return None, b"", b"", "VERIFY_RUNNER_FAILED"
    deadline = time.monotonic() + timeout_seconds
    try:
        stdout, stderr, failed = _pump(process, deadline)
    except _CaptureFailure:
        try:
            process.kill()
        except OSError:
            pass
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        return None, b"", b"", "VERIFY_RUNNER_FAILED"
    if failed:
        # The direct child may have exited while a descendant keeps the pipes
        # open. Terminate only the direct process; the parent's process-group
        # observation must prove whether the whole group is actually absent.
        try:
            process.kill()
        except OSError:
            pass
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        return None, stdout, stderr, failed
    try:
        process.wait(timeout=max(0.0, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        try:
            process.kill()
        except OSError:
            pass
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        return None, stdout, stderr, "VERIFY_CHECK_TIMEOUT"
    return process.returncode, stdout, stderr, None


def _decode(value: bytes) -> str:
    return value.decode("utf-8", "replace")


def _classification(command: str, exit_code: int | None, stdout: str, stderr: str,
                    runner_failure: str | None, *,
                    protocol: dict | None = None) -> tuple[str, str]:
    if runner_failure is not None or exit_code is None:
        return "ENVIRONMENT", runner_failure or "VERIFY_RUNNER_FAILED"
    if protocol is None:
        if exit_code == 0:
            return "PASS", "CHECK_PASSED"
        classification = classify_check_failure(exit_code, stdout, stderr, command=command)
    else:
        classification = check_artifacts.classify(
            exit_code, protocol, stdout, stderr, command=command,
        )
    if classification == "PASS":
        return "PASS", "CHECK_PASSED"
    coverage = (line_coverage_failure(command, exit_code, stdout, stderr)
                if classification == "NEGATIVE" else None)
    reason = {
        "ENVIRONMENT": "VERIFY_ENVIRONMENT_FAILURE",
        "UNKNOWN": "VERIFY_CHECK_UNCLASSIFIED",
        "NEGATIVE": "COVERAGE_BELOW_THRESHOLD" if coverage else "CHECK_FAILED",
    }[classification]
    return classification, reason


def main() -> int:
    if len(sys.argv) != 2:
        return 2
    manifest = _read_manifest(Path(sys.argv[1]))
    version = manifest.get("version")
    if type(version) is not int or version not in (1, 2):
        return 2
    try:
        checks = manifest["checks"]
        worktree = manifest["worktree"]
        timeout_seconds = manifest["timeout_seconds"]
        result_path = Path(manifest["result_path"])
        redact_names = manifest["redact_names"]
    except (KeyError, TypeError, ValueError):
        return 2
    if (
        not isinstance(checks, list)
        or not isinstance(worktree, str)
        or type(timeout_seconds) is not int
        or not 1 <= timeout_seconds <= 3600
        or not isinstance(redact_names, list)
        or not all(isinstance(name, str) for name in redact_names)
    ):
        return 2
    secrets = tuple(
        sorted(
            {
                value for name in redact_names
                for value in (os.environ.get(name),)
                if isinstance(value, str) and value
            },
            key=len,
            reverse=True,
        )
    )
    summary_checks: list[dict] = []
    status = "COMPLETE"
    failure_reason: str | None = None
    for expected_index, item in enumerate(checks):
        if (
            not isinstance(item, dict)
            or item.get("index") != expected_index
            or not isinstance(item.get("command"), str)
            or not isinstance(item.get("metadata_path"), str)
            or not isinstance(item.get("stdout_path"), str)
            or not isinstance(item.get("stderr_path"), str)
            or not isinstance(item.get("host_only"), bool)
        ):
            return 2
        command = item["command"]
        exit_code: int | None
        stdout_bytes: bytes
        stderr_bytes: bytes
        runner_failure: str | None
        artifact_fields: dict = {}
        protocol: dict | None = None
        if version == 2:
            base = Path(item["metadata_path"]).with_suffix("")
            try:
                directory = check_artifacts.create(base)
            except (OSError, ValueError):
                exit_code, stdout_bytes, stderr_bytes, runner_failure = (
                    None, b"", b"", "VERIFY_RUNNER_FAILED",
                )
            else:
                exit_code, stdout_bytes, stderr_bytes, runner_failure = _run_check(
                    command, worktree, timeout_seconds, artifact_dir=directory,
                )
                if runner_failure is None and exit_code is not None:
                    artifact_fields = check_artifacts.fields(base, exit_code)
                    protocol = artifact_fields["check_protocol"]
        else:
            exit_code, stdout_bytes, stderr_bytes, runner_failure = _run_check(
                command, worktree, timeout_seconds,
            )
        stdout = _redact(_decode(stdout_bytes), secrets)
        stderr = _redact(_decode(stderr_bytes), secrets)
        classification, reason = _classification(
            command, exit_code, stdout, stderr, runner_failure, protocol=protocol,
        )
        try:
            _write(Path(item["stdout_path"]), stdout.encode("utf-8"))
            _write(Path(item["stderr_path"]), stderr.encode("utf-8"))
            metadata = {
                "index": expected_index,
                "command": command,
                "exit_code": exit_code,
                "classification": classification,
                "reason": reason,
                "stdout_path": item["stdout_path"],
                "stderr_path": item["stderr_path"],
                **artifact_fields,
            }
            if item["host_only"]:
                metadata["execution_scope"] = "host-only"
            _write(Path(item["metadata_path"]), _json_bytes(metadata))
        except OSError:
            return 2
        summary_checks.append({
            "index": expected_index,
            "exit_code": exit_code,
            "classification": classification,
            "reason": reason,
        })
        if classification in ("ENVIRONMENT", "UNKNOWN"):
            status = "FAILED"
            failure_reason = reason
            break
    summary: dict = {
        "version": 1,
        "status": status,
        "checks": summary_checks,
    }
    if failure_reason is not None:
        summary["failure_reason"] = failure_reason
    try:
        _write(result_path, _json_bytes(summary))
    except OSError:
        return 2
    return 0 if status == "COMPLETE" else 1


if __name__ == "__main__":
    raise SystemExit(main())
