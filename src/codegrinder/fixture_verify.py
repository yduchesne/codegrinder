"""Internal fixture-aware VERIFY seam.

This module is the small boundary between the fixture lifecycle and the
orchestrator's independent VERIFY step used by the fixed production assembly
and internal callers; it adds no environment-variable bypass. Its
responsibilities are limited to:

* deriving the secret-free environment used by connectivity probes;
* constructing the private, secret-free check manifest consumed by the child;
* validating and redacting the child's attempt-scoped check artifacts; and
* returning only typed, non-secret evidence to the engine.

Fixture connection values travel to the check child through its detached
environment only. They never enter argv, the manifest, ordinary journals,
event logs or check artifacts.
"""
from __future__ import annotations

import hashlib
import json
import os
import stat
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .atomic_store import _atomic_bytes, _json_bytes
from . import check_artifacts
from .check_artifacts import classify as classify_check_protocol
from .coverage_checks import LineCoverageFailure, line_coverage_failure
from .fixture_lifecycle import FixtureLifecycleError
from .step_results import classify_check_failure
from .fixture_provider import FixtureConnection
from .fixture_spec import FixtureSpec
from .interfaces import FIXTURE_PROBE_MARKER_ENV, FIXTURE_PROBE_URL_ENV

MANIFEST_NAME = "checks.json"
RESULT_NAME = "result.json"
LEGACY_MANIFEST_VERSION = 1
MANIFEST_VERSION = 2
RESULT_VERSION = 1
MAX_CHECK_OUTPUT_BYTES = 4 * 1024 * 1024
MAX_MANIFEST_BYTES = 1024 * 1024
PENDING_KEY = "fixture_verify_pending_result"
PENDING_VERSION = 1
MAX_PENDING_RESULT_BYTES = 512 * 1024
LAUNCH_CONTEXT_VERSION = 1
MAX_LAUNCH_CONTEXT_BYTES = 2048
CLASSIFICATIONS = frozenset({"PASS", "NEGATIVE", "ENVIRONMENT", "UNKNOWN"})
_REASONS = frozenset({
    "CHECK_PASSED", "CHECK_FAILED", "COVERAGE_BELOW_THRESHOLD",
    "VERIFY_ENVIRONMENT_FAILURE", "VERIFY_CHECK_UNCLASSIFIED",
    "VERIFY_RUNNER_FAILED", "VERIFY_CHECK_TIMEOUT",
})
_SECRET_PLACEHOLDER = "[REDACTED]"
_UNSET = object()


class FixtureVerifyError(FixtureLifecycleError):
    """The fixture-aware VERIFY boundary refused admission or evidence."""


@dataclass(frozen=True)
class CheckArtifact:
    """One validated, redacted check result from the supervised child."""

    index: int
    command: str
    host_only: bool
    exit_code: int | None
    classification: str
    reason: str
    stdout: str
    stderr: str
    metadata_path: Path
    stdout_path: Path
    stderr_path: Path
    artifact_dir: Path | None = None
    check_protocol: dict | None = None


def redact_values(text: object, values: Sequence[str] | Mapping[str, str]) -> str:
    """Replace exact credential values in text without persisting them."""
    if not isinstance(text, str):
        return ""
    secrets = list(values.values()) if isinstance(values, Mapping) else list(values)
    for value in sorted(
        {value for value in secrets if isinstance(value, str) and value},
        key=len,
        reverse=True,
    ):
        text = text.replace(value, _SECRET_PLACEHOLDER)
    return text


def _ordered_fixtures(fixture_ids: Sequence[str]) -> list[str]:
    ordered: list[str] = []
    for fixture_id in fixture_ids:
        if fixture_id not in ordered:
            ordered.append(fixture_id)
    return ordered


def secret_values(
    fixture_ids: Sequence[str],
    specs: Mapping[str, FixtureSpec],
    connections: Sequence[FixtureConnection],
    ambient: Mapping[str, str] | None = None,
) -> tuple[str, ...]:
    """Return transient values that must never reach durable evidence."""
    values: set[str] = set()
    for connection in connections:
        if isinstance(connection, FixtureConnection):
            for value in connection.environment.values():
                if isinstance(value, str) and value:
                    values.add(value)
    environment = dict(os.environ) if ambient is None else dict(ambient)
    for fixture_id in _ordered_fixtures(fixture_ids):
        spec = specs.get(fixture_id)
        if not isinstance(spec, FixtureSpec) or spec.provider != "external":
            continue
        declared = spec.settings.get("environment")
        if not isinstance(declared, (list, tuple)):
            continue
        for name in declared:
            if isinstance(name, str) and environment.get(name):
                values.add(environment[name])
    return tuple(sorted(values, key=len, reverse=True))


def probe_environment_base(
    fixture_ids: Sequence[str],
    specs: Mapping[str, FixtureSpec],
    ambient: Mapping[str, str],
) -> dict[str, str]:
    """Strip fixture exports, declared external inputs and probe controls."""
    blocked = {FIXTURE_PROBE_MARKER_ENV, FIXTURE_PROBE_URL_ENV, check_artifacts.ENV}
    for fixture_id in _ordered_fixtures(fixture_ids):
        spec = specs.get(fixture_id)
        if not isinstance(spec, FixtureSpec):
            continue
        blocked.update(spec.exports)
        declared = spec.settings.get("environment")
        if isinstance(declared, (list, tuple)):
            blocked.update(name for name in declared if isinstance(name, str))
    return {name: value for name, value in ambient.items() if name not in blocked}


def redact_names(
    fixture_ids: Sequence[str],
    specs: Mapping[str, FixtureSpec],
) -> tuple[str, ...]:
    """Environment names whose child values must be scrubbed from output."""
    names: set[str] = {FIXTURE_PROBE_MARKER_ENV, FIXTURE_PROBE_URL_ENV}
    for fixture_id in _ordered_fixtures(fixture_ids):
        spec = specs.get(fixture_id)
        if not isinstance(spec, FixtureSpec):
            continue
        names.update(name for name in spec.exports if isinstance(name, str))
        declared = spec.settings.get("environment")
        if isinstance(declared, (list, tuple)):
            names.update(name for name in declared if isinstance(name, str))
    return tuple(sorted(names))


def _private_path(value: object, *, base: Path) -> Path:
    if not isinstance(value, str) or not value:
        raise FixtureVerifyError("FIXTURE_VALIDATION_FAILED: check artifact path is invalid")
    path = Path(value)
    if not path.is_absolute():
        raise FixtureVerifyError("FIXTURE_VALIDATION_FAILED: check artifact path is not absolute")
    try:
        path.resolve().relative_to(base.resolve())
    except (OSError, ValueError):
        raise FixtureVerifyError(
            "FIXTURE_VALIDATION_FAILED: check artifact path escapes its attempt directory"
        ) from None
    return path


def write_manifest(path: Path, value: Mapping[str, Any]) -> str:
    """Persist one serialization of the manifest and return its SHA-256 digest."""
    payload = _json_bytes(dict(value))
    _atomic_bytes(path, payload)
    return hashlib.sha256(payload).hexdigest()


_LAUNCH_CONTEXT_KEYS = frozenset({"version", "identity", "manifest_digest"})
_LAUNCH_IDENTITY_KEYS = frozenset({
    "workflow_digest", "nonce", "pr_id", "stage", "attempt_id", "check_index",
})


def _valid_sha256(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(character in "0123456789abcdef" for character in value)
    )


def encode_worker_launch_context(
    identity: Mapping[str, Any], manifest_digest: str,
) -> str:
    """Serialize the bounded parent-selected worker admission context."""
    from . import attempt_observation

    if not isinstance(identity, Mapping) or set(identity) != _LAUNCH_IDENTITY_KEYS:
        raise FixtureVerifyError("FIXTURE_VALIDATION_FAILED: launch identity is invalid")
    try:
        checked = attempt_observation._identity(dict(identity))
    except (ValueError, TypeError):
        raise FixtureVerifyError(
            "FIXTURE_VALIDATION_FAILED: launch identity is invalid"
        ) from None
    if checked["stage"] != "VERIFY" or checked["check_index"] is not None:
        raise FixtureVerifyError("FIXTURE_VALIDATION_FAILED: launch identity is invalid")
    if not _valid_sha256(manifest_digest):
        raise FixtureVerifyError(
            "FIXTURE_VALIDATION_FAILED: launch manifest digest is invalid"
        )
    payload = json.dumps(
        {
            "version": LAUNCH_CONTEXT_VERSION,
            "identity": checked,
            "manifest_digest": manifest_digest,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    if len(payload) > MAX_LAUNCH_CONTEXT_BYTES:
        raise FixtureVerifyError(
            "FIXTURE_VALIDATION_FAILED: launch context exceeds its byte bound"
        )
    return payload.decode("ascii")


def parse_worker_launch_context(raw: object) -> tuple[dict, str]:
    """Strictly validate one internal worker launch-context argument."""
    from . import attempt_observation

    if not isinstance(raw, str):
        raise FixtureVerifyError("FIXTURE_VALIDATION_FAILED: launch context is invalid")
    try:
        encoded = raw.encode("utf-8")
    except UnicodeError:
        raise FixtureVerifyError(
            "FIXTURE_VALIDATION_FAILED: launch context is invalid"
        ) from None
    if len(encoded) > MAX_LAUNCH_CONTEXT_BYTES:
        raise FixtureVerifyError(
            "FIXTURE_VALIDATION_FAILED: launch context exceeds its byte bound"
        )
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError):
        raise FixtureVerifyError(
            "FIXTURE_VALIDATION_FAILED: launch context is malformed"
        ) from None
    if not isinstance(value, dict) or set(value) != _LAUNCH_CONTEXT_KEYS:
        raise FixtureVerifyError(
            "FIXTURE_VALIDATION_FAILED: launch context is malformed"
        )
    if type(value.get("version")) is not int or value["version"] != LAUNCH_CONTEXT_VERSION:
        raise FixtureVerifyError(
            "FIXTURE_VALIDATION_FAILED: launch context version is invalid"
        )
    identity = value.get("identity")
    if not isinstance(identity, dict) or set(identity) != _LAUNCH_IDENTITY_KEYS:
        raise FixtureVerifyError("FIXTURE_VALIDATION_FAILED: launch identity is invalid")
    try:
        checked = attempt_observation._identity(identity)
    except (ValueError, TypeError):
        raise FixtureVerifyError(
            "FIXTURE_VALIDATION_FAILED: launch identity is invalid"
        ) from None
    if checked["stage"] != "VERIFY" or checked["check_index"] is not None:
        raise FixtureVerifyError("FIXTURE_VALIDATION_FAILED: launch identity is invalid")
    digest = value.get("manifest_digest")
    if not isinstance(digest, str) or not _valid_sha256(digest):
        raise FixtureVerifyError(
            "FIXTURE_VALIDATION_FAILED: launch manifest digest is invalid"
        )
    return checked, digest


def _read_json(path: Path, limit: int) -> dict:
    try:
        if path.is_symlink() or not path.is_file():
            raise FixtureVerifyError(
                "FIXTURE_VALIDATION_FAILED: child evidence file is unavailable"
            )
        size = path.stat().st_size
        if size > limit:
            raise FixtureVerifyError(
                "FIXTURE_VALIDATION_FAILED: child evidence exceeds its byte bound"
            )
        value = json.loads(path.read_text(encoding="utf-8"))
    except FixtureVerifyError:
        raise
    except (OSError, UnicodeError, ValueError, RecursionError):
        raise FixtureVerifyError(
            "FIXTURE_VALIDATION_FAILED: child evidence is malformed"
        ) from None
    if not isinstance(value, dict):
        raise FixtureVerifyError(
            "FIXTURE_VALIDATION_FAILED: child evidence is malformed"
        )
    return value


def _read_output(path: Path, secrets: Sequence[str]) -> str:
    try:
        if path.is_symlink() or not path.is_file():
            raise FixtureVerifyError(
                "FIXTURE_VALIDATION_FAILED: check output is unavailable"
            )
        if path.stat().st_size > MAX_CHECK_OUTPUT_BYTES:
            raise FixtureVerifyError(
                "FIXTURE_VALIDATION_FAILED: check output exceeds its byte bound"
            )
        text = path.read_text(encoding="utf-8")
    except FixtureVerifyError:
        raise
    except (OSError, UnicodeError):
        raise FixtureVerifyError(
            "FIXTURE_VALIDATION_FAILED: check output is malformed"
        ) from None
    redacted = redact_values(text, secrets)
    if redacted != text:
        try:
            _atomic_bytes(path, redacted.encode("utf-8"))
        except OSError:
            raise FixtureVerifyError(
                "FIXTURE_VALIDATION_FAILED: check output could not be redacted"
            ) from None
    return redacted


def read_check_artifacts(
    manifest_path: Path,
    *,
    ambient: Mapping[str, str] | None = None,
    secrets: Sequence[str] = (),
    expected_pr_id: str | None = None,
    expected_attempt_id: str | None = None,
    expected_worktree: str | None = None,
    expected_checks: Sequence[Mapping[str, Any]] | None = None,
    expected_identity: object = _UNSET,
) -> tuple[list[CheckArtifact], dict]:
    """Validate the complete child result and return only redacted artifacts.

    Missing, malformed, duplicate or incomplete records fail closed. The caller
    remains responsible for applying the existing check classifier to the
    returned redacted output. Optional expected identities bind the manifest to
    the exact attempt, worktree and configured check order.
    """
    manifest = _read_json(manifest_path, MAX_MANIFEST_BYTES)
    version = manifest.get("version")
    if (
        type(version) is not int
        or version not in (LEGACY_MANIFEST_VERSION, MANIFEST_VERSION)
        or not isinstance(manifest.get("pr_id"), str)
        or not isinstance(manifest.get("attempt_id"), str)
        or not isinstance(manifest.get("worktree"), str)
        or not isinstance(manifest.get("result_path"), str)
        or not isinstance(manifest.get("checks"), list)
        or not isinstance(manifest.get("redact_names"), list)
        or any(not isinstance(name, str) for name in manifest["redact_names"])
    ):
        raise FixtureVerifyError("FIXTURE_VALIDATION_FAILED: check manifest is malformed")
    from . import attempt_observation

    try:
        if expected_identity is _UNSET:
            attempt_observation._bind_manifest_observation(
                manifest_path, manifest,
            )
        elif expected_identity is None:
            if "observation" in manifest:
                raise attempt_observation.ObservationError("IDENTITY_INVALID")
        else:
            if version != MANIFEST_VERSION or "observation" not in manifest:
                raise attempt_observation.ObservationError("IDENTITY_INVALID")
            if attempt_observation._bind_manifest_observation(
                manifest_path, manifest,
                expected_identity=expected_identity,
            ) is None:
                raise attempt_observation.ObservationError("IDENTITY_INVALID")
    except (ValueError, TypeError):
        raise FixtureVerifyError(
            "FIXTURE_VALIDATION_FAILED: check manifest observation identity is invalid"
        ) from None
    if expected_pr_id is not None and manifest.get("pr_id") != expected_pr_id:
        raise FixtureVerifyError("FIXTURE_VALIDATION_FAILED: check manifest PR identity mismatch")
    if expected_attempt_id is not None and manifest.get("attempt_id") != expected_attempt_id:
        raise FixtureVerifyError("FIXTURE_VALIDATION_FAILED: check manifest attempt identity mismatch")
    if expected_worktree is not None and manifest.get("worktree") != expected_worktree:
        raise FixtureVerifyError("FIXTURE_VALIDATION_FAILED: check manifest worktree mismatch")
    if expected_checks is not None:
        if not isinstance(expected_checks, (list, tuple)) or [
            dict(item) if isinstance(item, Mapping) else item for item in expected_checks
        ] != manifest.get("checks"):
            raise FixtureVerifyError("FIXTURE_VALIDATION_FAILED: check manifest order mismatch")
    base = manifest_path.parent
    result_path = _private_path(manifest["result_path"], base=base)
    if result_path != base / RESULT_NAME:
        raise FixtureVerifyError("FIXTURE_VALIDATION_FAILED: check result path is invalid")
    expected = manifest["checks"]
    seen_indexes: set[int] = set()
    for expected_index, item in enumerate(expected):
        if (
            not isinstance(item, dict)
            or item.get("index") != expected_index
            or not isinstance(item.get("command"), str)
            or not isinstance(item.get("host_only"), bool)
            or not isinstance(item.get("metadata_path"), str)
            or not isinstance(item.get("stdout_path"), str)
            or not isinstance(item.get("stderr_path"), str)
        ):
            raise FixtureVerifyError("FIXTURE_VALIDATION_FAILED: check manifest entry is invalid")
        if expected_index in seen_indexes:
            raise FixtureVerifyError("FIXTURE_VALIDATION_FAILED: duplicate check index")
        seen_indexes.add(expected_index)
        for key in ("metadata_path", "stdout_path", "stderr_path"):
            _private_path(item[key], base=base)

    summary = _read_json(result_path, 64 * 1024)
    if (
        summary.get("version") != RESULT_VERSION
        or summary.get("status") not in ("COMPLETE", "FAILED")
        or not isinstance(summary.get("checks"), list)
    ):
        raise FixtureVerifyError("FIXTURE_VALIDATION_FAILED: child result is malformed")
    reported = summary["checks"]
    if summary["status"] == "COMPLETE":
        if len(reported) != len(expected):
            raise FixtureVerifyError("FIXTURE_VALIDATION_FAILED: child result is incomplete")
    else:
        if not (0 < len(reported) <= len(expected)):
            raise FixtureVerifyError("FIXTURE_VALIDATION_FAILED: child failure result is incomplete")
        if not isinstance(summary.get("failure_reason"), str):
            raise FixtureVerifyError("FIXTURE_VALIDATION_FAILED: child failure is unclassified")
    environment = dict(os.environ) if ambient is None else dict(ambient)
    child_secrets = [environment[name] for name in manifest["redact_names"]
                     if environment.get(name)]
    all_secrets = tuple(dict.fromkeys([*secrets, *child_secrets]))
    artifacts: list[CheckArtifact] = []
    for position, record in enumerate(reported):
        expected_item = expected[position]
        if (
            not isinstance(record, dict)
            or record.get("index") != position
            or record.get("classification") not in CLASSIFICATIONS
            or record.get("reason") not in _REASONS
            or not (record.get("exit_code") is None or type(record.get("exit_code")) is int)
        ):
            raise FixtureVerifyError("FIXTURE_VALIDATION_FAILED: child check record is malformed")
        metadata_path = _private_path(expected_item["metadata_path"], base=base)
        metadata = _read_json(metadata_path, 64 * 1024)
        expected_keys = {
            "index", "command", "exit_code", "classification", "reason",
            "stdout_path", "stderr_path",
        }
        if expected_item["host_only"]:
            expected_keys.add("execution_scope")
        completed_v2 = version == MANIFEST_VERSION and record.get("exit_code") is not None
        if completed_v2:
            expected_keys.update({"artifact_dir", "check_protocol"})
        if (
            set(metadata) != expected_keys
            or metadata.get("index") != position
            or metadata.get("command") != expected_item["command"]
            or metadata.get("exit_code") != record.get("exit_code")
            or metadata.get("classification") != record.get("classification")
            or metadata.get("reason") != record.get("reason")
            or metadata.get("stdout_path") != expected_item["stdout_path"]
            or metadata.get("stderr_path") != expected_item["stderr_path"]
            or (expected_item["host_only"] and metadata.get("execution_scope") != "host-only")
        ):
            raise FixtureVerifyError("FIXTURE_VALIDATION_FAILED: check metadata is inconsistent")
        artifact_dir: Path | None = None
        check_protocol: dict | None = None
        if version == MANIFEST_VERSION and record.get("exit_code") is None:
            if (
                record["classification"] != "ENVIRONMENT"
                or record["reason"] not in ("VERIFY_RUNNER_FAILED", "VERIFY_ENVIRONMENT_FAILURE", "VERIFY_CHECK_TIMEOUT")
            ):
                raise FixtureVerifyError(
                    "FIXTURE_VALIDATION_FAILED: runner failure evidence is inconsistent"
                )
        if completed_v2:
            recorded_dir = metadata.get("artifact_dir")
            recorded_protocol = metadata.get("check_protocol")
            deterministic = check_artifacts.path_for(metadata_path.with_suffix(""))
            if (
                not isinstance(recorded_dir, str)
                or not isinstance(recorded_protocol, dict)
                or recorded_dir != str(deterministic)
            ):
                raise FixtureVerifyError(
                    "FIXTURE_VALIDATION_FAILED: check artifact path is inconsistent"
                )
            artifact_dir = _private_path(recorded_dir, base=base)
            recomputed = check_artifacts.result(artifact_dir, record["exit_code"])
            if recorded_protocol != recomputed:
                raise FixtureVerifyError(
                    "FIXTURE_VALIDATION_FAILED: check artifact evidence is inconsistent"
                )
            check_protocol = recomputed
        stdout_path = _private_path(expected_item["stdout_path"], base=base)
        stderr_path = _private_path(expected_item["stderr_path"], base=base)
        artifacts.append(CheckArtifact(
            index=position,
            command=expected_item["command"],
            host_only=expected_item["host_only"],
            exit_code=record.get("exit_code"),
            classification=record["classification"],
            reason=record["reason"],
            stdout=_read_output(stdout_path, all_secrets),
            stderr=_read_output(stderr_path, all_secrets),
            metadata_path=metadata_path,
            stdout_path=stdout_path,
            stderr_path=stderr_path,
            artifact_dir=artifact_dir,
            check_protocol=check_protocol,
        ))
    if artifacts and summary["status"] == "FAILED":
        last = artifacts[-1]
        if last.classification not in ("ENVIRONMENT", "UNKNOWN"):
            raise FixtureVerifyError("FIXTURE_VALIDATION_FAILED: child failure is unclassified")
        if summary.get("failure_reason") != last.reason:
            raise FixtureVerifyError("FIXTURE_VALIDATION_FAILED: child failure evidence is inconsistent")
    return artifacts, summary


def classify_check_artifact(
    artifact: CheckArtifact,
) -> tuple[str, str, LineCoverageFailure | None, dict]:
    """Apply the single shared post-worker classification rule."""
    artifact_fields: dict = {}
    if artifact.artifact_dir is not None and artifact.check_protocol is not None:
        artifact_fields = {
            "artifact_dir": str(artifact.artifact_dir),
            "check_protocol": artifact.check_protocol,
        }
    if artifact.exit_code is None:
        classification = "ENVIRONMENT"
        coverage = None
        code = artifact.reason
    else:
        if artifact.check_protocol is None:
            if artifact.exit_code == 0:
                classification = "PASS"
            else:
                classification = classify_check_failure(
                    artifact.exit_code, artifact.stdout, artifact.stderr,
                    command=artifact.command,
                )
        else:
            status = artifact.check_protocol.get("status")
            if status in ("VALID", "INVALID"):
                classification = classify_check_protocol(
                    artifact.exit_code, artifact.check_protocol,
                    artifact.stdout, artifact.stderr, command=artifact.command,
                )
            elif status == "ABSENT":
                if (artifact.exit_code < 0 or artifact.exit_code >= 128
                        or artifact.exit_code in (124, 125, 126, 127)):
                    classification = "ENVIRONMENT"
                elif artifact.exit_code == 0:
                    classification = "PASS"
                else:
                    classification = classify_check_failure(
                        artifact.exit_code, artifact.stdout, artifact.stderr,
                        command=artifact.command,
                    )
            else:
                classification = "UNKNOWN"
        if classification == "PASS":
            coverage = None
            code = "CHECK_PASSED"
        else:
            coverage = (line_coverage_failure(
                artifact.command, artifact.exit_code, artifact.stdout, artifact.stderr,
            ) if classification == "NEGATIVE" else None)
            code = {"ENVIRONMENT": "VERIFY_ENVIRONMENT_FAILURE",
                    "UNKNOWN": "VERIFY_CHECK_UNCLASSIFIED",
                    "NEGATIVE": "COVERAGE_BELOW_THRESHOLD" if coverage else "CHECK_FAILED"}[
                        classification
                    ]
    return classification, code, coverage, artifact_fields


def _file_pin(path: Path, *, limit: int) -> dict:
    try:
        metadata = path.lstat()
    except (OSError, ValueError):
        raise FixtureVerifyError("FIXTURE_VALIDATION_FAILED: artifact file is unavailable") from None
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
        raise FixtureVerifyError("FIXTURE_VALIDATION_FAILED: artifact file is unsafe")
    if metadata.st_size > limit:
        raise FixtureVerifyError("FIXTURE_VALIDATION_FAILED: artifact file exceeds its byte bound")
    try:
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except (OSError, ValueError):
        raise FixtureVerifyError("FIXTURE_VALIDATION_FAILED: artifact file is unavailable") from None
    digest = hashlib.sha256()
    size = 0
    try:
        while True:
            block = os.read(descriptor, 65536)
            if not block:
                break
            size += len(block)
            if size > limit:
                raise FixtureVerifyError("FIXTURE_VALIDATION_FAILED: artifact file exceeds its byte bound")
            digest.update(block)
    except OSError:
        raise FixtureVerifyError("FIXTURE_VALIDATION_FAILED: artifact file is unavailable") from None
    finally:
        os.close(descriptor)
    return {"sha256": digest.hexdigest(), "size_bytes": size}


def _check_pin(value: object) -> dict:
    if (
        not isinstance(value, dict)
        or set(value) != {"sha256", "size_bytes"}
        or not isinstance(value.get("sha256"), str)
        or len(value["sha256"]) != 64
        or any(character not in "0123456789abcdef" for character in value["sha256"])
        or type(value.get("size_bytes")) is not int
        or value["size_bytes"] < 0
    ):
        raise FixtureVerifyError("FIXTURE_VALIDATION_FAILED: pending result digest is malformed")
    return value


def _artifact_result_path(artifact: CheckArtifact) -> Path | None:
    if artifact.artifact_dir is None:
        return None
    return artifact.artifact_dir / "result.json"


def _check_artifact_record(
    artifact: CheckArtifact, *, manifest_path: Path
) -> dict:
    classification, code, _coverage, _fields = classify_check_artifact(artifact)
    if classification != artifact.classification or code != artifact.reason:
        raise FixtureVerifyError(
            "FIXTURE_VALIDATION_FAILED: check evidence disagrees with classification"
        )
    digests: dict[str, object] = {
        "metadata": _file_pin(artifact.metadata_path, limit=64 * 1024),
        "stdout": _file_pin(artifact.stdout_path, limit=MAX_CHECK_OUTPUT_BYTES),
        "stderr": _file_pin(artifact.stderr_path, limit=MAX_CHECK_OUTPUT_BYTES),
    }
    result_path = _artifact_result_path(artifact)
    digests["artifact_result"] = (
        _file_pin(result_path, limit=64 * 1024)
        if result_path is not None and result_path.exists() else None
    )
    return {
        "index": artifact.index,
        "command": artifact.command,
        "host_only": artifact.host_only,
        "exit_code": artifact.exit_code,
        "classification": artifact.classification,
        "reason": artifact.reason,
        "metadata_path": str(artifact.metadata_path),
        "stdout_path": str(artifact.stdout_path),
        "stderr_path": str(artifact.stderr_path),
        "artifact_dir": None if artifact.artifact_dir is None else str(artifact.artifact_dir),
        "check_protocol": artifact.check_protocol,
        "digests": digests,
    }


def build_pending_result(
    *,
    pr_id: str,
    attempt_id: str,
    baseline: object,
    worktree: str,
    manifest_path: Path,
    manifest_checks: Sequence[Mapping[str, Any]],
    artifacts: Sequence[CheckArtifact],
    summary: Mapping[str, Any],
    child_exit_code: int,
    process: object,
    configured_checks: Sequence[Mapping[str, Any]] | None = None,
) -> dict:
    """Build the bounded secret-free result persisted before fixture cleanup."""
    if type(child_exit_code) is not int:
        raise FixtureVerifyError("FIXTURE_VALIDATION_FAILED: child exit status is malformed")
    if summary.get("status") == "COMPLETE" and child_exit_code != 0:
        raise FixtureVerifyError(
            "FIXTURE_VALIDATION_FAILED: child result disagrees with its exit status"
        )
    if summary.get("status") == "FAILED" and child_exit_code != 1:
        raise FixtureVerifyError(
            "FIXTURE_VALIDATION_FAILED: child failure disagrees with its exit status"
        )
    result_path = manifest_path.parent / RESULT_NAME
    checks = [_check_artifact_record(artifact, manifest_path=manifest_path) for artifact in artifacts]
    pending = {
        "version": PENDING_VERSION,
        "pr_id": pr_id,
        "attempt_id": attempt_id,
        "stage": "VERIFY",
        "baseline": baseline,
        "worktree": worktree,
        "manifest_path": str(manifest_path),
        "manifest_digest": _file_pin(manifest_path, limit=MAX_MANIFEST_BYTES),
        "result_path": str(result_path),
        "result_digest": _file_pin(result_path, limit=64 * 1024),
        "process": process,
        "child_exit_code": child_exit_code,
        "summary": json.loads(json.dumps(dict(summary))),
        "configured_checks": [
            json.loads(json.dumps(dict(item))) for item in (
                manifest_checks if configured_checks is None else configured_checks
            )
        ],
        "checks": checks,
    }
    payload = _json_bytes(pending)
    if len(payload) > MAX_PENDING_RESULT_BYTES:
        raise FixtureVerifyError("FIXTURE_VALIDATION_FAILED: pending result exceeds its byte bound")
    return pending


def validate_pending_result(
    pending: object,
    *,
    expected_pr_id: str,
    expected_attempt_id: str,
    expected_worktree: str,
    expected_baseline: object,
    expected_checks: Sequence[Mapping[str, Any]],
    expected_process: object,
    expected_identity: object = _UNSET,
) -> tuple[list[CheckArtifact], dict]:
    """Revalidate a durable pending VERIFY result without replaying checks."""
    if not isinstance(pending, dict) or set(pending) != {
        "version", "pr_id", "attempt_id", "stage", "baseline", "worktree",
        "manifest_path", "manifest_digest", "result_path", "result_digest",
        "process", "child_exit_code", "summary", "configured_checks", "checks",
    }:
        raise FixtureVerifyError("FIXTURE_VALIDATION_FAILED: pending result is malformed")
    try:
        size = len(_json_bytes(pending))
    except (TypeError, ValueError, OverflowError, RecursionError):
        raise FixtureVerifyError("FIXTURE_VALIDATION_FAILED: pending result is malformed") from None
    if size > MAX_PENDING_RESULT_BYTES:
        raise FixtureVerifyError("FIXTURE_VALIDATION_FAILED: pending result exceeds its byte bound")
    if (
        type(pending["version"]) is not int or pending["version"] != PENDING_VERSION
        or pending["pr_id"] != expected_pr_id
        or pending["attempt_id"] != expected_attempt_id
        or pending["stage"] != "VERIFY"
        or pending["worktree"] != expected_worktree
        or pending["baseline"] != expected_baseline
        or pending["process"] != expected_process
    ):
        raise FixtureVerifyError("FIXTURE_VALIDATION_FAILED: pending result identity mismatch")
    if (
        isinstance(expected_checks, (str, bytes, bytearray))
        or not isinstance(expected_checks, Sequence)
        or not expected_checks
    ):
        raise FixtureVerifyError("FIXTURE_VALIDATION_FAILED: pending check order mismatch")
    normalized_expected = [
        dict(item) if isinstance(item, Mapping) else item for item in expected_checks
    ]
    if (
        not isinstance(pending["configured_checks"], list)
        or normalized_expected != pending["configured_checks"]
        or not isinstance(pending["checks"], list)
        or len(pending["checks"]) > len(pending["configured_checks"])
    ):
        raise FixtureVerifyError("FIXTURE_VALIDATION_FAILED: pending check order mismatch")
    first_expected = normalized_expected[0]
    if (
        not isinstance(first_expected, dict)
        or not isinstance(first_expected.get("metadata_path"), str)
        or not first_expected["metadata_path"]
    ):
        raise FixtureVerifyError("FIXTURE_VALIDATION_FAILED: pending check path is invalid")
    first_metadata = Path(first_expected["metadata_path"])
    if not first_metadata.is_absolute():
        raise FixtureVerifyError("FIXTURE_VALIDATION_FAILED: pending check path is invalid")
    attempt_dir = first_metadata.parent
    if (
        not isinstance(pending["manifest_path"], str)
        or not isinstance(pending["result_path"], str)
        or pending["manifest_path"] != str(attempt_dir / MANIFEST_NAME)
        or pending["result_path"] != str(attempt_dir / RESULT_NAME)
    ):
        raise FixtureVerifyError("FIXTURE_VALIDATION_FAILED: pending result path is invalid")
    manifest_path = _private_path(pending["manifest_path"], base=attempt_dir)
    result_path = _private_path(pending["result_path"], base=attempt_dir)
    if manifest_path != attempt_dir / MANIFEST_NAME or result_path != attempt_dir / RESULT_NAME:
        raise FixtureVerifyError("FIXTURE_VALIDATION_FAILED: pending result path is invalid")
    check_paths: list[tuple[Path, Path, Path, Path | None]] = []
    for position, record in enumerate(pending["checks"]):
        if not isinstance(record, dict) or set(record) != {
            "index", "command", "host_only", "exit_code", "classification", "reason",
            "metadata_path", "stdout_path", "stderr_path", "artifact_dir",
            "check_protocol", "digests",
        }:
            raise FixtureVerifyError("FIXTURE_VALIDATION_FAILED: pending check is malformed")
        digests = record["digests"]
        if not isinstance(digests, dict) or set(digests) != {
            "metadata", "stdout", "stderr", "artifact_result",
        }:
            raise FixtureVerifyError("FIXTURE_VALIDATION_FAILED: pending check digest is malformed")
        expected_item = normalized_expected[position]
        if (
            not isinstance(expected_item, dict)
            or type(record["index"]) is not int
            or record["index"] != expected_item.get("index")
        ):
            raise FixtureVerifyError("FIXTURE_VALIDATION_FAILED: pending check path is invalid")
        paths: list[Path] = []
        for key in ("metadata_path", "stdout_path", "stderr_path"):
            value = record[key]
            if not isinstance(value, str) or value != expected_item.get(key):
                raise FixtureVerifyError("FIXTURE_VALIDATION_FAILED: pending check path is invalid")
            paths.append(_private_path(value, base=attempt_dir))
        metadata_path, stdout_path, stderr_path = paths
        deterministic = _private_path(
            str(check_artifacts.path_for(metadata_path.with_suffix(""))), base=attempt_dir,
        )
        recorded_dir = record["artifact_dir"]
        if recorded_dir is None:
            artifact_dir = None
        elif isinstance(recorded_dir, str) and recorded_dir == str(deterministic):
            artifact_dir = _private_path(recorded_dir, base=attempt_dir)
        else:
            raise FixtureVerifyError("FIXTURE_VALIDATION_FAILED: check artifact path is invalid")
        if digests["artifact_result"] is not None and artifact_dir is None:
            raise FixtureVerifyError("FIXTURE_VALIDATION_FAILED: check artifact result is missing")
        check_paths.append((metadata_path, stdout_path, stderr_path, artifact_dir))
    if _file_pin(manifest_path, limit=MAX_MANIFEST_BYTES) != _check_pin(pending["manifest_digest"]):
        raise FixtureVerifyError("FIXTURE_VALIDATION_FAILED: manifest digest mismatch")
    if _file_pin(result_path, limit=64 * 1024) != _check_pin(pending["result_digest"]):
        raise FixtureVerifyError("FIXTURE_VALIDATION_FAILED: result digest mismatch")
    for record, stored_paths in zip(pending["checks"], check_paths):
        digests = record["digests"]
        metadata_path, stdout_path, stderr_path, artifact_dir = stored_paths
        if _file_pin(metadata_path, limit=64 * 1024) != _check_pin(digests["metadata"]):
            raise FixtureVerifyError("FIXTURE_VALIDATION_FAILED: metadata digest mismatch")
        if _file_pin(stdout_path, limit=MAX_CHECK_OUTPUT_BYTES) != _check_pin(digests["stdout"]):
            raise FixtureVerifyError("FIXTURE_VALIDATION_FAILED: stdout digest mismatch")
        if _file_pin(stderr_path, limit=MAX_CHECK_OUTPUT_BYTES) != _check_pin(digests["stderr"]):
            raise FixtureVerifyError("FIXTURE_VALIDATION_FAILED: stderr digest mismatch")
        artifact_result = artifact_dir / "result.json" if artifact_dir is not None else None
        expected_result_pin = digests["artifact_result"]
        if expected_result_pin is None:
            if artifact_result is not None and artifact_result.exists():
                raise FixtureVerifyError("FIXTURE_VALIDATION_FAILED: check artifact result is unexpected")
        else:
            if artifact_result is None:
                raise FixtureVerifyError("FIXTURE_VALIDATION_FAILED: check artifact result is missing")
            if _file_pin(artifact_result, limit=64 * 1024) != _check_pin(expected_result_pin):
                raise FixtureVerifyError("FIXTURE_VALIDATION_FAILED: check artifact result digest mismatch")
    artifacts, summary = read_check_artifacts(
        manifest_path,
        ambient={},
        secrets=(),
        expected_pr_id=expected_pr_id,
        expected_attempt_id=expected_attempt_id,
        expected_worktree=expected_worktree,
        expected_checks=pending["configured_checks"],
        expected_identity=expected_identity,
    )
    if child_exit_code_mismatch(summary, pending["child_exit_code"]):
        raise FixtureVerifyError(
            "FIXTURE_VALIDATION_FAILED: child result disagrees with its exit status"
        )
    if pending["summary"] != summary:
        raise FixtureVerifyError("FIXTURE_VALIDATION_FAILED: pending summary mismatch")
    if len(artifacts) != len(pending["checks"]):
        raise FixtureVerifyError("FIXTURE_VALIDATION_FAILED: pending check count mismatch")
    for artifact, record in zip(artifacts, pending["checks"]):
        classification, code, _coverage, fields = classify_check_artifact(artifact)
        if (
            classification != artifact.classification
            or code != artifact.reason
            or artifact.index != record["index"]
            or artifact.command != record["command"]
            or artifact.host_only != record["host_only"]
            or artifact.exit_code != record["exit_code"]
            or artifact.classification != record["classification"]
            or artifact.reason != record["reason"]
            or str(artifact.metadata_path) != record["metadata_path"]
            or str(artifact.stdout_path) != record["stdout_path"]
            or str(artifact.stderr_path) != record["stderr_path"]
            or (None if artifact.artifact_dir is None else str(artifact.artifact_dir))
                != record["artifact_dir"]
            or artifact.check_protocol != record["check_protocol"]
            or fields.get("artifact_dir") != record["artifact_dir"]
            or fields.get("check_protocol") != record["check_protocol"]
        ):
            raise FixtureVerifyError("FIXTURE_VALIDATION_FAILED: pending check evidence mismatch")
    return artifacts, summary


def child_exit_code_mismatch(summary: Mapping[str, Any], child_exit_code: object) -> bool:
    if type(child_exit_code) is not int:
        return True
    if summary.get("status") == "COMPLETE":
        return child_exit_code != 0
    if summary.get("status") == "FAILED":
        return child_exit_code != 1
    return True
