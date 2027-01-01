"""Bounded host-side observations of a QEMU probe, independent of its guest reply."""
from __future__ import annotations

import os
from pathlib import Path
import select
import subprocess
import time

from .host_check_launch import profile

TAIL_BYTES = 8192
_METRICS = {b"VmPeak:": "vm_peak_kib", b"VmHWM:": "rss_peak_kib", b"Threads:": "threads_peak"}
_TAGS = {
    b"Permission denied": "access", b"Invalid argument": "option", b"No such file": "path",
    b"fdset": "fdset", b"Could not open": "open", b"Cannot allocate memory": "memory",
    b"seccomp": "seccomp", b"KVM": "kvm", b"read-only": "readonly", b"Failed to get": "lock",
    b"not supported": "unsupported", b"/dev/fdset/1": "base", b"/dev/fdset/2": "source",
    b"/dev/fdset/3": "result", b"qemu_thread_create": "thread_create",
    b"Resource temporarily unavailable": "resource_unavailable", b"thread-pool-max": "pool_option",
}
_LIMITS = profile()


class QemuMonitor:
    """Read Linux high-water marks while the child is owned. Never sample a reaped PID."""

    def __init__(self) -> None:
        self.peaks: dict[str, int | None] = dict.fromkeys(_METRICS.values())
        self.stderr = b""
        self.returncode: int | None = None

    def _sample(self, pid: int) -> None:
        try:
            status = Path(f"/proc/{pid}/status").read_bytes()
        except OSError:
            return  # Missing observations cannot obscure the actual exit status.
        for line in status.splitlines():
            fields = line.split()
            if len(fields) >= 2 and fields[0] in _METRICS and fields[1].isdigit():
                key = _METRICS[fields[0]]
                self.peaks[key] = max(self.peaks[key] or 0, int(fields[1]))

    def wait(self, child: subprocess.Popen[bytes], deadline: float) -> int:
        """Drain the pipe without accumulating a transcript or blocking the deadline."""
        if child.stderr is None:
            raise ValueError("HOST_CHECK_DIAGNOSTIC_PIPE_REQUIRED")
        fd = child.stderr.fileno()
        os.set_blocking(fd, False)
        poll = select.poll()
        poll.register(fd, select.POLLIN)
        sample_at = 0.0
        while True:
            now = time.monotonic()
            if now >= sample_at:
                self._sample(child.pid)
                sample_at = now + 0.1
            status = child.poll()
            if status is not None:
                self.returncode = status
                # Bound the last drain even if an unexpected descendant holds the pipe.
                for _ in range(16):
                    if not self._read(fd):
                        break
                return status
            if now >= deadline:
                raise subprocess.TimeoutExpired(child.args, 0)
            if poll.poll(max(1, int(1000 * (min(sample_at, deadline) - now)))):
                if not self._read(fd):
                    poll.unregister(fd)

    def _read(self, fd: int) -> bool:
        try:
            data = os.read(fd, 65536)
        except BlockingIOError:
            return False
        self.stderr = (self.stderr + data)[-TAIL_BYTES:]
        return bool(data)

    def summary(self) -> dict:
        return {**_LIMITS, **self.peaks, "returncode": self.returncode,
                "observations": [tag for token, tag in _TAGS.items() if token in self.stderr]}


def valid_summary(value: object, *, failed: bool) -> bool:
    """Accept only host-generated fields before sharing evidence with a read-only worker."""
    if not isinstance(value, dict) or set(value) != {*_LIMITS, *_METRICS.values(), "returncode", "observations"}:
        return False
    tags = value["observations"]
    status = value["returncode"]
    return (type(status) is int and -64 <= status <= 255 and (status != 0) == failed
            and all(type(value[k]) is int and value[k] == v for k, v in _LIMITS.items())
            and all(value[k] is None or type(value[k]) is int and 0 <= value[k] <= 2**40 for k in _METRICS.values())
            and isinstance(tags, list) and tags == [tag for tag in _TAGS.values() if tag in tags])
