"""Ordinary VERIFY checks own a session and private, live output files."""
from __future__ import annotations

import json
import os
import selectors
import signal
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import BinaryIO

from .prompt_artifacts import MAX_CHECK_LOG_BYTES
from .recovery import process_identity, process_status


class CheckTimeout(Exception):
    """Only expiration of our check deadline, never a child's exit status."""

    def __init__(self, identity: dict, cleaned: bool):
        self.identity = identity
        self.cleaned = cleaned
        super().__init__("VERIFY_CHECK_TIMEOUT")


def _log(path: Path) -> BinaryIO:
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    return os.fdopen(fd, "w+b")


def _terminate(process: subprocess.Popen[bytes], identity: dict) -> bool:
    # The leader can already be gone while a grandchild holds a pipe open.
    # Never perform an unbounded communicate() after killing the leader.
    for sig, grace in ((signal.SIGTERM, 1.0), (signal.SIGKILL, 2.0)):
        try:
            os.killpg(process.pid, sig)
        except ProcessLookupError:
            pass
        except OSError:
            return False
        deadline = time.monotonic() + grace
        while True:
            if process.poll() is not None and process_status(identity) == "EXITED":
                return True
            if time.monotonic() >= deadline:
                break
            time.sleep(0.05)
    return False


def _capture(process: subprocess.Popen[bytes], stdout: BinaryIO, stderr: BinaryIO,
             deadline: float, health: Callable[[], None] | None, interval: int) -> bool:
    """Return False only on our deadline, including after early pipe EOF."""
    next_probe = time.monotonic() + interval
    assert process.stdout is not None and process.stderr is not None
    with selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ, stdout)
        selector.register(process.stderr, selectors.EVENT_READ, stderr)
        while selector.get_map() or process.poll() is None:
            now = time.monotonic()
            if now >= deadline:
                return False
            if health is not None and now >= next_probe:
                health()
                next_probe = time.monotonic() + interval
                continue
            remaining = (min(deadline, next_probe) if health else deadline) - now
            if not selector.get_map():
                try:
                    process.wait(timeout=remaining)
                except subprocess.TimeoutExpired:
                    continue
                break
            for key, _ in selector.select(remaining):
                data = os.read(key.fd, 65536)
                if not data:
                    selector.unregister(key.fileobj)
                    continue
                stream = key.data
                if stream.tell() + len(data) > MAX_CHECK_LOG_BYTES:
                    raise ValueError("VERIFY_OUTPUT_TOO_LARGE")
                stream.write(data)
                stream.flush()
    return True


def run_check(command: list[str], cwd: Path, base: Path, *, timeout: int,
              env: dict[str, str] | None, health: Callable[[], None] | None,
              interval: int, started: Callable[[dict], None] | None) -> subprocess.CompletedProcess[str]:
    """Persist each chunk before classification, even on cancellation or timeout."""
    with _log(base.with_suffix(".stdout")) as stdout, _log(base.with_suffix(".stderr")) as stderr:
        process = subprocess.Popen(command, cwd=str(cwd), stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   env=env, start_new_session=True)
        deadline = time.monotonic() + timeout
        identity = process_identity(process.pid)
        assert process.stdout is not None and process.stderr is not None
        with process.stdout, process.stderr:
            try:
                if started is not None:
                    started(identity)
                done = _capture(process, stdout, stderr, deadline, health, interval)
            except BaseException:
                _terminate(process, identity)
                raise
            if not done:
                raise CheckTimeout(identity, _terminate(process, identity))
        stdout.seek(0)
        stderr.seek(0)
        return subprocess.CompletedProcess(command, process.returncode,
                                           stdout.read().decode("utf-8", "replace"),
                                           stderr.read().decode("utf-8", "replace"))


def detail(base: Path, index: int, rc: int | None, fields: dict) -> str:
    """The pre-timeout runner used this exact location-only stop message."""
    message = (f"CHECK-{index} (roadmap Checks[{index}]) exit_code={rc if rc is not None else 'N/A'}; "
               f"command and result={json.dumps(str(base.with_suffix('.json')))}; "
               f"stdout={json.dumps(str(base.with_suffix('.stdout')))}; "
               f"stderr={json.dumps(str(base.with_suffix('.stderr')))}")
    if "artifact_dir" in fields:
        message += f"; artifacts={json.dumps(fields['artifact_dir'])}"
    if "timeout_seconds" in fields:
        message += (f"; timeout_seconds={fields['timeout_seconds']}"
                    f"; process_group_exited={fields['process_group_exited']}")
    return message
