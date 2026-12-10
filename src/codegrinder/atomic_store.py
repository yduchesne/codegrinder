"""Crash-durable atomic JSON primitives shared by workflow and fixture state.

The write contract is unchanged from the original ``engine.atomic_json``:
private parent directories, a private temporary file, fsync of the file,
an atomic replace and a parent-directory fsync. Callers that imported the
function from :mod:`codegrinder.engine` keep working.
"""
from __future__ import annotations

import json
import os
import uuid
from pathlib import Path


def _json_bytes(value: dict) -> bytes:
    """Return the exact bytes used by the existing atomic JSON writer."""
    return (json.dumps(value, indent=2, sort_keys=True) + "\n").encode("utf-8")


def _atomic_bytes(path: Path, payload: bytes) -> None:
    """Atomically persist already serialized bytes without a second conversion."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "wb") as output:
            output.write(payload)
            output.flush()
            os.fsync(output.fileno())
        os.replace(tmp, path)
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        tmp.unlink(missing_ok=True)


def atomic_json(path: Path, value: dict):
    """Crash-durable atomic JSON: private file, fsync, replace, parent fsync."""
    _atomic_bytes(path, _json_bytes(value))
