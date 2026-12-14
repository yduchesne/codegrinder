"""Attempt-scoped private check output and optional versioned result protocol.

The check is a trusted operator-configured command, not a model response.
Auxiliary files are untrusted observations. Only the small result.json
contract participates in classification; it cannot turn nonzero into pass.
"""
from __future__ import annotations

import json
import os
import re
import stat
from pathlib import Path

from .prompt_artifacts import fingerprint, read_snapshot
from .step_results import classify_check_failure

ENV = "CODEGRINDER_CHECK_ARTIFACT_DIR"
MAX_RESULT_BYTES = 16 * 1024
_TOKEN = re.compile(r"[A-Z][A-Z0-9_]{0,79}")
_OUTCOMES = {"PASS", "TEST_FAILURE", "ENVIRONMENT_FAILURE", "UNKNOWN"}


def path_for(base: Path) -> Path:
    return base.with_name(base.name + "-artifacts")


def _private_directory(path: Path) -> None:
    info = path.lstat()
    if (path.resolve() != path or not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.getuid() or info.st_mode & 0o077):
        raise ValueError("VERIFY_ARTIFACT_DIRECTORY_UNSAFE")


def create(base: Path) -> Path:
    """Never adopt an earlier check's output directory or follow a symlink."""
    _private_directory(base.parent)
    path = path_for(base)
    path.mkdir(mode=0o700, exist_ok=False)
    _private_directory(path)
    return path


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    value: dict = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("VERIFY_RESULT_DUPLICATE_FIELD")
        value[key] = item
    return value


def result(directory: Path, exit_code: int) -> dict:
    """Return an absence, validated report+pin, or non-secret invalid marker."""
    try:
        _private_directory(directory.parent)
        _private_directory(directory)
        path = directory / "result.json"
        try:
            info = path.lstat()
        except FileNotFoundError:
            return {"status": "ABSENT"}
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_nlink != 1 or info.st_mode & 0o077 or path.resolve() != path):
            raise ValueError("VERIFY_RESULT_PATH_INVALID")
        raw = read_snapshot(path, limit=MAX_RESULT_BYTES)
        value = json.loads(raw, object_pairs_hook=_unique_object)
        if (not isinstance(value, dict) or set(value) != {"version", "outcome", "exit_code", "reason_code"}
                or type(value["version"]) is not int or value["version"] != 1
                or not isinstance(value["outcome"], str) or value["outcome"] not in _OUTCOMES
                or type(value["exit_code"]) is not int or value["exit_code"] != exit_code
                or not isinstance(value["reason_code"], str) or not _TOKEN.fullmatch(value["reason_code"])
                or (exit_code == 0) != (value["outcome"] == "PASS")
                or (value["outcome"] in ("TEST_FAILURE", "UNKNOWN") and not 1 <= exit_code <= 123)):
            raise ValueError("VERIFY_RESULT_INVALID")
        return {"status": "VALID", "report": value, "pin": fingerprint(raw)}
    except (OSError, ValueError, RuntimeError):
        return {"status": "INVALID"}


def fields(base: Path, exit_code: int) -> dict:
    directory = path_for(base)
    return {"artifact_dir": str(directory), "check_protocol": result(directory, exit_code)}


def classify(exit_code: int, protocol: dict, stdout: str, stderr: str, *, command: str) -> str:
    """An explicit validated result supersedes textual heuristics, not process status."""
    if exit_code < 0 or exit_code >= 128 or exit_code in (124, 125, 126, 127):
        return "ENVIRONMENT"
    if protocol.get("status") == "INVALID":
        return "UNKNOWN"
    if protocol.get("status") == "VALID":
        return {"PASS": "PASS", "TEST_FAILURE": "NEGATIVE", "ENVIRONMENT_FAILURE": "ENVIRONMENT",
                "UNKNOWN": "UNKNOWN"}[protocol["report"]["outcome"]]
    if exit_code == 0:
        return "PASS"
    return classify_check_failure(exit_code, stdout, stderr, command=command)
