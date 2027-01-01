"""Supervised child that runs one ordered fixture-enabled VERIFY check list.

The parent passes a private, secret-free manifest path on argv and fixture
connection values only through the inherited environment. This process writes
bounded, redacted attempt-scoped artifacts and a small non-secret summary.
It never writes a raw fixture value or an unbounded subprocess stream.
"""
from __future__ import annotations

import hashlib
import json
import os
import selectors
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

from . import attempt_observation, check_artifacts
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


def _read_manifest_bytes(path: Path) -> bytes:
    try:
        data = path.read_bytes()
    except OSError:
        raise SystemExit(2) from None
    if len(data) > _MAX_MANIFEST_BYTES:
        raise SystemExit(2)
    return data


def _parse_manifest(data: bytes) -> dict:
    try:
        value = json.loads(data.decode("utf-8"))
    except (UnicodeError, ValueError, RecursionError):
        raise SystemExit(2) from None
    if not isinstance(value, dict):
        raise SystemExit(2)
    return value


def _read_manifest(path: Path) -> dict:
    return _parse_manifest(_read_manifest_bytes(path))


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
               artifact_dir: Path | None = None,
               started: Callable[[], None] | None = None) -> tuple[int | None, bytes, bytes, str | None]:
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
    if started is not None:
        try:
            started()
        except Exception:
            try:
                process.kill()
            except OSError:
                pass
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
            return None, b"", b"", "VERIFY_ENVIRONMENT_FAILURE"
        except BaseException:
            try:
                process.kill()
            except OSError:
                pass
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
            raise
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


def _manifest_identity(checked: dict, index: int) -> dict:
    return {
        "workflow_digest": checked["workflow_digest"],
        "nonce": checked["nonce"],
        "pr_id": checked["pr_id"],
        "stage": "VERIFY",
        "attempt_id": checked["attempt_id"],
        "check_index": index,
    }


def _write_manifest_state(
    manifest_path: Path, manifest: dict,
    *, index: int, baseline_pin: object = "__same__",
    final_pin: object = "__same__", launched: object = "__same__",
    launch_state: object = "__same__",
) -> bool:
    staged = dict(manifest)
    try:
        attempt_observation.update_manifest_observation_check(
            manifest_path, manifest.get("observation"), staged, index=index,
            baseline_pin=baseline_pin, final_pin=final_pin, launched=launched,
            launch_state=launch_state,
        )
        _write(manifest_path, _json_bytes(staged))
    except Exception:
        return False
    manifest["observation"] = staged["observation"]
    return True


def _observe_check_baseline(
    state_dir: Path, manifest_path: Path, manifest: dict, observation: dict,
    index: int, worktree: str, directory: Path,
) -> dict | None:
    bound = attempt_observation._bind_manifest_observation(
        manifest_path, manifest,
    )
    if bound is None:
        raise attempt_observation.ObservationError("IDENTITY_INVALID")
    identity = _manifest_identity(bound[1], index)
    targets = [
        {"kind": "WORKTREE", "path": worktree},
        {"kind": "CHECK_DIR", "path": str(directory)},
    ]
    try:
        pin, _envelope = attempt_observation.capture_and_write_snapshot(
            state_dir, identity,
            attempt_observation.attempt_name("baseline", index),
            attempt_observation.PHASE_BASELINE, targets,
        )
    except BaseException:
        return None
    if not _write_manifest_state(
        manifest_path, manifest, index=index,
        baseline_pin=pin, launched=False, launch_state="PREPARED",
    ):
        try:
            attempt_observation.write_incomplete(
                state_dir, identity,
                attempt_observation.attempt_name("baseline", index),
                "BASELINE_PERSIST_FAILED",
            )
        except Exception:
            pass
        return None
    return {"identity": identity, "pin": pin}


def _observe_check_final(
    state_dir: Path, manifest_path: Path, manifest: dict, observation: dict,
    index: int, worktree: str, directory: Path, baseline: dict,
    suppress_base: bool,
) -> None:
    identity = baseline["identity"]
    baseline_pin = baseline["pin"]
    baseline_name = attempt_observation.attempt_name("baseline", index)
    final_name = attempt_observation.attempt_name("final", index)
    comparison_name = attempt_observation.attempt_name("comparison", index)
    try:
        existing = attempt_observation.read_snapshot(
            state_dir, identity, final_name,
            expected_phases={attempt_observation.PHASE_FINAL},
        )
        if existing is None:
            final_pin, _envelope = attempt_observation.capture_and_write_snapshot(
                state_dir, identity, final_name,
                attempt_observation.PHASE_FINAL,
                [
                    {"kind": "WORKTREE", "path": worktree},
                    {"kind": "CHECK_DIR", "path": str(directory)},
                ],
            )
        else:
            final_pin = existing[1]
    except BaseException as exc:
        if not suppress_base and isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        if isinstance(exc, Exception):
            try:
                attempt_observation.write_incomplete(
                    state_dir, identity, final_name,
                    attempt_observation._fixed_code(
                        getattr(exc, "code", None), "FINAL_INVALID",
                    ),
                )
            except Exception:
                pass
        return
    if not _write_manifest_state(
        manifest_path, manifest, index=index, final_pin=final_pin,
    ):
        try:
            attempt_observation.write_incomplete(
                state_dir, identity, final_name, "FINAL_PERSIST_FAILED",
            )
        except Exception:
            pass
        return
    try:
        baseline_result = attempt_observation.read_snapshot(
            state_dir, identity, baseline_name,
            expected_phases={attempt_observation.PHASE_BASELINE},
        )
        final_result = attempt_observation.read_snapshot(
            state_dir, identity, final_name,
            expected_phases={attempt_observation.PHASE_FINAL},
        )
        if baseline_result is None or final_result is None:
            attempt_observation.write_incomplete(
                state_dir, identity, comparison_name, "BASELINE_MISSING"
                if baseline_result is None else "FINAL_MISSING",
            )
            return
        comparison_dir = attempt_observation.evidence_directory(
            state_dir, identity["pr_id"], identity["attempt_id"],
        )
        comparison_path = comparison_dir / comparison_name
        if comparison_path.exists() or comparison_path.is_symlink():
            attempt_observation.read_comparison(
                state_dir, identity, comparison_name,
                baseline_result[0], baseline_pin,
                final_result[0], final_pin,
            )
            return
        attempt_observation.publish_comparison(
            state_dir, identity, comparison_name,
            baseline_name, final_name,
            baseline_pin=baseline_pin, final_pin=final_pin,
        )
    except BaseException as exc:
        if not suppress_base and isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        if isinstance(exc, Exception):
            try:
                attempt_observation.write_incomplete(
                    state_dir, identity, comparison_name,
                    attempt_observation._fixed_code(
                        getattr(exc, "code", None), "COMPARISON_INVALID",
                    ),
                )
            except Exception:
                pass

def main() -> int:
    if len(sys.argv) not in (2, 3):
        return 2
    manifest_path = Path(sys.argv[1])
    launch_context: tuple[dict, str] | None = None
    if len(sys.argv) == 3:
        from .fixture_verify import parse_worker_launch_context

        try:
            launch_context = parse_worker_launch_context(sys.argv[2])
        except Exception:
            return 2
    manifest_bytes = _read_manifest_bytes(manifest_path)
    if launch_context is not None:
        if hashlib.sha256(manifest_bytes).hexdigest() != launch_context[1]:
            return 2
    manifest = _parse_manifest(manifest_bytes)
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
    observation_state: Path | None = None
    if launch_context is None:
        if "observation" in manifest:
            return 2
        observation = None
    else:
        expected_identity, _digest = launch_context
        if version != 2 or "observation" not in manifest:
            return 2
        try:
            bound = attempt_observation._bind_manifest_observation(
                manifest_path, manifest, expected_identity=expected_identity,
            )
        except (ValueError, TypeError):
            return 2
        if bound is None:
            return 2
        observation_state, checked_observation = bound
        if (
            manifest.get("pr_id") != checked_observation["pr_id"]
            or manifest.get("attempt_id") != checked_observation["attempt_id"]
            or checked_observation["pr_id"] != expected_identity["pr_id"]
            or checked_observation["attempt_id"] != expected_identity["attempt_id"]
        ):
            return 2
        observation = manifest.get("observation")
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
        baseline_observation: dict | None = None
        if version == 2:
            base = Path(item["metadata_path"]).with_suffix("")
            try:
                directory = check_artifacts.create(base)
            except (OSError, ValueError):
                exit_code, stdout_bytes, stderr_bytes, runner_failure = (
                    None, b"", b"", "VERIFY_RUNNER_FAILED",
                )
            else:
                if observation_state is not None and observation is not None:
                    baseline_observation = _observe_check_baseline(
                        observation_state, manifest_path, manifest, observation,
                        expected_index, worktree, directory,
                    )
                if observation is not None and baseline_observation is None:
                    exit_code, stdout_bytes, stderr_bytes, runner_failure = (
                        None, b"", b"", "VERIFY_ENVIRONMENT_FAILURE",
                    )
                elif (
                    observation_state is not None
                    and observation is not None
                    and not _write_manifest_state(
                        manifest_path, manifest,
                        index=expected_index, launched=False,
                        launch_state="LAUNCHING",
                    )
                ):
                    exit_code, stdout_bytes, stderr_bytes, runner_failure = (
                        None, b"", b"", "VERIFY_ENVIRONMENT_FAILURE",
                    )
                else:
                    def mark_launched() -> None:
                        if observation_state is not None and observation is not None:
                            if not _write_manifest_state(
                                manifest_path, manifest,
                                index=expected_index, launched=True,
                                launch_state="LAUNCHED",
                            ):
                                raise RuntimeError("manifest launch persistence failed")

                    primary_error: BaseException | None = None
                    try:
                        exit_code, stdout_bytes, stderr_bytes, runner_failure = _run_check(
                            command, worktree, timeout_seconds,
                            artifact_dir=directory, started=mark_launched,
                        )
                    except BaseException as exc:
                        primary_error = exc
                        raise
                    finally:
                        if (
                            observation_state is not None
                            and baseline_observation is not None
                            and observation is not None
                        ):
                            _observe_check_final(
                                observation_state, manifest_path, manifest, observation,
                                expected_index, worktree, directory,
                                baseline_observation, primary_error is not None,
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
