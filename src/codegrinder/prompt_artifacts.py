"""Private, immutable step inputs and SHA-256-bound inter-step handoffs."""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# A transport bound, not a model context-window guarantee.
MAX_INPUT_BYTES = 16 * 1024 * 1024
MAX_CHECK_LOG_BYTES = 128 * 1024 * 1024
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_SHA = re.compile(r"[0-9a-f]{64}")


class PromptArtifactError(ValueError):
    """Untrusted, missing, oversized or inconsistent prompt/handoff evidence."""


def fingerprint(data: bytes) -> dict[str, Any]:
    return {"sha256": hashlib.sha256(data).hexdigest(), "size_bytes": len(data)}


def valid_fingerprint(pin: object) -> bool:
    return (isinstance(pin, dict) and set(pin) == {"sha256", "size_bytes"}
            and isinstance(pin.get("sha256"), str) and _SHA.fullmatch(pin["sha256"]) is not None
            and type(pin.get("size_bytes")) is int and 0 <= pin["size_bytes"] <= MAX_INPUT_BYTES)


def read_snapshot(path: Path, *, limit: int = MAX_INPUT_BYTES) -> bytes:
    """Read once through a no-follow descriptor; reject nonregular files."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as reader:
            info = os.fstat(reader.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise PromptArtifactError("PROMPT_ARTIFACT_NOT_REGULAR")
            if info.st_size > limit:
                raise PromptArtifactError("PROMPT_ARTIFACT_TOO_LARGE")
            data = reader.read(limit + 1)
    except OSError as exc:
        raise PromptArtifactError("PROMPT_ARTIFACT_UNREADABLE") from exc
    if len(data) > limit:
        raise PromptArtifactError("PROMPT_ARTIFACT_TOO_LARGE")
    return data


def read_pinned(path: Path, pin: object) -> bytes:
    if not valid_fingerprint(pin):
        raise PromptArtifactError("PROMPT_ARTIFACT_PIN_INVALID")
    data = read_snapshot(path)
    if fingerprint(data) != pin:
        raise PromptArtifactError("PROMPT_ARTIFACT_DIGEST_MISMATCH")
    return data


def utf8(data: bytes) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise PromptArtifactError("PROMPT_ARTIFACT_ENCODING_INVALID") from exc


def json_bytes(value: dict) -> bytes:
    return (json.dumps(value, indent=2, sort_keys=True) + "\n").encode("utf-8")


def write_once(path: Path, data: bytes) -> dict[str, Any]:
    """Publish private bytes atomically, never replace a prior artifact.

    An identical orphan from a crash before the checkpoint is safe to adopt;
    different bytes at the same logical identity require reconciliation.
    """
    if not data or len(data) > MAX_INPUT_BYTES:
        raise PromptArtifactError("PROMPT_ARTIFACT_INVALID_SIZE")
    pin = fingerprint(data)
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if path.parent.is_symlink() or path.parent.stat().st_mode & 0o077:
            raise PromptArtifactError("PROMPT_ARTIFACT_DIRECTORY_UNSAFE")
        temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        try:
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as writer:
                writer.write(data)
                writer.flush()
                os.fsync(writer.fileno())
            try:
                os.link(temporary, path)
            except FileExistsError:
                # Refuse symlinks, other file types, or conflicting prior bytes.
                read_pinned(path, pin)
                if path.stat().st_mode & 0o077:
                    raise PromptArtifactError("PROMPT_ARTIFACT_PERMISSIONS_UNSAFE")
            directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            temporary.unlink(missing_ok=True)
    except OSError as exc:
        raise PromptArtifactError("PROMPT_ARTIFACT_WRITE_FAILED") from exc
    return pin


def source_entry(role: str, path: Path, data: bytes) -> dict:
    return {"role": role, "path": str(path.absolute()), **fingerprint(data)}


@dataclass(frozen=True)
class PromptInput:
    """Journaled references to the exact UTF-8 input and its provenance."""

    path: str
    sha256: str
    size_bytes: int
    manifest_path: str
    manifest_sha256: str
    manifest_size_bytes: int

    def prompt_pin(self) -> dict:
        return {"sha256": self.sha256, "size_bytes": self.size_bytes}

    def manifest_pin(self) -> dict:
        return {"sha256": self.manifest_sha256, "size_bytes": self.manifest_size_bytes}


def _prompt_paths(directory: Path, attempt_id: str) -> tuple[Path, Path]:
    if not isinstance(attempt_id, str) or not _ID.fullmatch(attempt_id):
        raise PromptArtifactError("PROMPT_ATTEMPT_ID_INVALID")
    return (directory / f"{attempt_id}.prompt.md", directory / f"{attempt_id}.manifest.json")


def persist_prompt(directory: Path, *, attempt_id: str, pr_id: str, stage: str,
                   phase: str, adapter: dict[str, str], prompt: str,
                   sources: list[dict], baseline: dict | None) -> PromptInput:
    if (not isinstance(adapter, dict) or not adapter
            or any(not isinstance(k, str) or not isinstance(v, str) for k, v in adapter.items())):
        raise PromptArtifactError("PROMPT_ADAPTER_IDENTITY_INVALID")
    path, manifest_path = _prompt_paths(directory, attempt_id)
    data = prompt.encode("utf-8")
    pin = write_once(path, data)
    manifest = {
        "version": 1, "pr_id": pr_id, "attempt_id": attempt_id,
        "stage": stage, "phase": phase, "adapter": adapter,
        "prompt": {"path": str(path), **pin},
        "sources": sources,
        "worktree_baseline": baseline,
        "encoding": "utf-8",
    }
    manifest_pin = write_once(manifest_path, json_bytes(manifest))
    return PromptInput(str(path), pin["sha256"], pin["size_bytes"], str(manifest_path),
                       manifest_pin["sha256"], manifest_pin["size_bytes"])


def validate_prompt_input(directory: Path, *, attempt_id: str, pr_id: str, stage: str,
                          raw: object) -> PromptInput:
    """Validate independently derived paths, both digests and manifest identity."""
    try:
        if not isinstance(raw, dict):
            raise ValueError("invalid input")
        item = PromptInput(**raw)
        path, manifest_path = _prompt_paths(directory, attempt_id)
        if item.path != str(path) or item.manifest_path != str(manifest_path):
            raise PromptArtifactError("PROMPT_ARTIFACT_PATH_MISMATCH")
        read_pinned(path, item.prompt_pin())
        manifest = json.loads(utf8(read_pinned(manifest_path, item.manifest_pin())))
        if (not isinstance(manifest, dict) or manifest.get("version") != 1
                or manifest.get("pr_id") != pr_id or manifest.get("attempt_id") != attempt_id
                or manifest.get("stage") != stage
                or manifest.get("prompt") != {"path": item.path, **item.prompt_pin()}):
            raise PromptArtifactError("PROMPT_MANIFEST_IDENTITY_MISMATCH")
        return item
    except PromptArtifactError:
        raise
    except (TypeError, ValueError) as exc:
        raise PromptArtifactError("PROMPT_MANIFEST_INVALID") from exc


def verified_prompt(prompt: str, item: PromptInput | None) -> str:
    """Read and authenticate the exact submitted bytes before spawning a CLI.

    Direct adapter integrations can still supply a string without a workflow
    journal. Normal orchestrator calls always supply the persisted reference.
    """
    if item is None:
        if not prompt or len(prompt.encode("utf-8")) > MAX_INPUT_BYTES:
            raise PromptArtifactError("PROMPT_ARTIFACT_INVALID_SIZE")
        return prompt
    data = read_pinned(Path(item.path), item.prompt_pin())
    read_pinned(Path(item.manifest_path), item.manifest_pin())
    if data != prompt.encode("utf-8"):
        raise PromptArtifactError("PROMPT_PAYLOAD_MISMATCH")
    return utf8(data)
