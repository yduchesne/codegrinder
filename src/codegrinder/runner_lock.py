"""Caller-owned single-runner lock authority.

The workflow acquires exactly one ``runner.lock`` in ``single_runner``. Fixture
lifecycle effects are only allowed inside that lease: another process holding
the file, an inherited descriptor, or a copied context is not authority.
"""
from __future__ import annotations

import fcntl
import os
import stat
import threading
from dataclasses import dataclass
from pathlib import Path


class RunnerLockError(RuntimeError):
    """The caller does not own the live single-runner lock lease."""


@dataclass(frozen=True)
class RunnerLockAuthority:
    state_dir: str
    pid: int
    thread_id: int
    descriptor: int
    device: int
    inode: int


_authorities: dict[str, RunnerLockAuthority] = {}
_guard = threading.Lock()


def canonical_state_dir(folder: Path) -> str:
    return os.path.realpath(os.path.abspath(folder))


def acquire(folder: Path, descriptor: int) -> RunnerLockAuthority:
    """Record authority only after the caller has successfully locked ``descriptor``."""
    metadata = os.fstat(descriptor)
    if not stat.S_ISREG(metadata.st_mode):
        raise RunnerLockError("runner lock descriptor is not a regular file")
    authority = RunnerLockAuthority(
        state_dir=canonical_state_dir(folder),
        pid=os.getpid(),
        thread_id=threading.get_ident(),
        descriptor=descriptor,
        device=metadata.st_dev,
        inode=metadata.st_ino,
    )
    with _guard:
        _authorities[authority.state_dir] = authority
    return authority


def release(authority: RunnerLockAuthority) -> None:
    with _guard:
        if _authorities.get(authority.state_dir) == authority:
            del _authorities[authority.state_dir]


def require(folder: Path) -> None:
    """Reject any caller that does not still own the live runner-lock lease."""
    state_dir = canonical_state_dir(folder)
    with _guard:
        authority = _authorities.get(state_dir)
    if authority is None:
        raise RunnerLockError("caller must hold the workflow runner lock")
    if authority.pid != os.getpid() or authority.thread_id != threading.get_ident():
        raise RunnerLockError("runner lock authority belongs to another process or thread")
    try:
        descriptor_metadata = os.fstat(authority.descriptor)
    except OSError:
        raise RunnerLockError("runner lock descriptor is closed") from None
    if not stat.S_ISREG(descriptor_metadata.st_mode):
        raise RunnerLockError("runner lock descriptor is not a regular file")
    lock_path = Path(state_dir) / "runner.lock"
    try:
        live_metadata = os.lstat(lock_path)
    except OSError:
        raise RunnerLockError("workflow runner lock is missing") from None
    if stat.S_ISLNK(live_metadata.st_mode) or not stat.S_ISREG(live_metadata.st_mode):
        raise RunnerLockError("workflow runner lock is not a regular file")
    observed = (live_metadata.st_dev, live_metadata.st_ino)
    if observed != (authority.device, authority.inode):
        raise RunnerLockError("workflow runner lock path was replaced")
    if observed != (descriptor_metadata.st_dev, descriptor_metadata.st_ino):
        raise RunnerLockError("runner lock descriptor does not match the live lock path")
    try:
        probe = os.open(lock_path, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        raise RunnerLockError("workflow runner lock is unavailable") from None
    try:
        probe_metadata = os.fstat(probe)
        if (not stat.S_ISREG(probe_metadata.st_mode)
            or (probe_metadata.st_dev, probe_metadata.st_ino) != observed):
            raise RunnerLockError("workflow runner lock probe does not match the live lock path")
        try:
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            # A conflict proves only that *some* descriptor holds the lease.
            # The recorded descriptor must independently retain it.
            try:
                fcntl.flock(authority.descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RunnerLockError("workflow runner lock is held by another descriptor") from None
        else:
            fcntl.flock(probe, fcntl.LOCK_UN)
            raise RunnerLockError("workflow runner lock is not held")
    except OSError:
        try:
            os.close(probe)
        except OSError:
            pass
        raise RunnerLockError("workflow runner lock could not be verified") from None
    except BaseException:
        try:
            os.close(probe)
        except OSError:
            pass
        raise
    try:
        os.close(probe)
    except OSError:
        raise RunnerLockError("workflow runner lock probe could not be closed") from None
