"""Internal fixture-aware VERIFY seam.

This module is the small, explicitly injected boundary between the fixture
lifecycle and the orchestrator's independent VERIFY step. It deliberately adds
no public CLI path. Its responsibilities are limited to:

* deriving the secret-free environment used by connectivity probes;
* constructing the private, secret-free check manifest consumed by the child;
* validating and redacting the child's attempt-scoped check artifacts; and
* returning only typed, non-secret evidence to the engine.

Fixture connection values travel to the check child through its detached
environment only. They never enter argv, the manifest, ordinary journals,
event logs or check artifacts.
"""
from __future__ import annotations

import json
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .atomic_store import _atomic_bytes, _json_bytes
from . import check_artifacts
from .fixture_lifecycle import FixtureLifecycleError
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
CLASSIFICATIONS = frozenset({"PASS", "NEGATIVE", "ENVIRONMENT", "UNKNOWN"})
_REASONS = frozenset({
    "CHECK_PASSED", "CHECK_FAILED", "COVERAGE_BELOW_THRESHOLD",
    "VERIFY_ENVIRONMENT_FAILURE", "VERIFY_CHECK_UNCLASSIFIED",
    "VERIFY_RUNNER_FAILED",
})
_SECRET_PLACEHOLDER = "[REDACTED]"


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


def write_manifest(path: Path, value: Mapping[str, Any]) -> None:
    """Persist the secret-free child manifest with private permissions."""
    _atomic_bytes(path, _json_bytes(dict(value)))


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
) -> tuple[list[CheckArtifact], dict]:
    """Validate the complete child result and return only redacted artifacts.

    Missing, malformed, duplicate or incomplete records fail closed. The caller
    remains responsible for applying the existing check classifier to the
    returned redacted output.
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
                or record["reason"] not in ("VERIFY_RUNNER_FAILED", "VERIFY_ENVIRONMENT_FAILURE")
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
