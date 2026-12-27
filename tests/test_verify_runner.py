"""Exercise real ordinary checks with and without periodic authentication."""
import subprocess
import sys

import pytest

from codegrinder import verify_runner
from codegrinder.recovery import process_status


def check(tmp_path, body, *, timeout=1, health=None, started=None):
    return verify_runner.run_check(
        [sys.executable, "-c", body], tmp_path, tmp_path / "check-0",
        timeout=timeout, interval=0.1, env=None, health=health, started=started,
    )


@pytest.mark.parametrize("monitored", [True, False])
def test_partial_streams_are_private_live_and_retained_on_timeout(tmp_path, monitored):
    probes = []
    out, err = (tmp_path / f"check-0.{suffix}" for suffix in ("stdout", "stderr"))

    def probe():
        probes.append((out.read_bytes(), err.read_bytes()))

    with pytest.raises(verify_runner.CheckTimeout) as caught:
        check(tmp_path, """
import os, signal, time
os.write(1, b'partial-out')
os.write(2, b'partial-err')
signal.signal(signal.SIGTERM, signal.SIG_IGN)
time.sleep(30)
""", health=probe if monitored else None)
    assert caught.value.cleaned
    assert process_status(caught.value.identity) == "EXITED"
    assert (out.read_bytes(), err.read_bytes()) == (b"partial-out", b"partial-err")
    if monitored:
        assert (b"partial-out", b"partial-err") in probes
    assert all(path.stat().st_mode & 0o777 == 0o600 for path in (out, err))


def test_closed_pipes_do_not_disable_deadline(tmp_path):
    with pytest.raises(verify_runner.CheckTimeout) as caught:
        check(tmp_path, "import os,time; os.close(1); os.close(2); time.sleep(30)")
    assert caught.value.cleaned


def test_grandchild_holding_pipe_after_leader_exits_is_signalled(tmp_path):
    # Reap the orphan here even on container hosts whose PID 1 is not an init.
    # A separate test subprocess owns subreaper status, never the pytest runner.
    script = r"""
import ctypes, os, subprocess, sys, threading
from pathlib import Path
from codegrinder import verify_runner
assert ctypes.CDLL(None).prctl(36, 1, 0, 0, 0) == 0
leader = '''
import os, signal, time
if os.fork() == 0:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    print(os.getpid(), flush=True)
    time.sleep(30)
os._exit(0)
'''
base = Path.cwd() / 'check'
def reap():
    while not base.with_suffix('.stdout').stat().st_size:
        threading.Event().wait(.02)
    pid = int(base.with_suffix('.stdout').read_text())
    while True:
        try:
            os.waitpid(pid, 0)
            return
        except ChildProcessError:
            threading.Event().wait(.02)
try:
    verify_runner.run_check([sys.executable, '-c', leader], Path.cwd(), base, timeout=1,
                            env=None, health=None, interval=1,
                            started=lambda _: threading.Thread(target=reap, daemon=True).start())
except verify_runner.CheckTimeout as exc:
    assert exc.cleaned
else:
    raise AssertionError('missed descendant')
"""
    subprocess.run([sys.executable, "-c", script], cwd=tmp_path, timeout=10, check=True)


def test_real_exit_124_is_not_the_runner_deadline(tmp_path):
    res = check(tmp_path, "import os; os.write(2,b'bad byte: \\xff'); raise SystemExit(124)")
    assert res.returncode == 124
    assert res.stderr.endswith("\ufffd")
    assert (tmp_path / "check-0.stderr").read_bytes().endswith(b"\xff")


def test_health_interruption_keeps_partial_output_and_original_exception(tmp_path):
    started = []

    def cancel():
        if (tmp_path / "check-0.stdout").read_bytes():
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        check(tmp_path, "import time; print('line',flush=True); time.sleep(30)",
              health=cancel, started=started.append, timeout=4)
    assert process_status(started[0]) == "EXITED"
    assert (tmp_path / "check-0.stdout").read_text() == "line\n"


def test_oversized_output_is_a_runner_error_and_reaps_process(tmp_path, monkeypatch):
    monkeypatch.setattr(verify_runner, "MAX_CHECK_LOG_BYTES", 1024)
    started = []
    with pytest.raises(ValueError, match="VERIFY_OUTPUT_TOO_LARGE"):
        check(tmp_path, "import os,time; os.write(1,b'x'*2000); time.sleep(30)", started=started.append)
    assert process_status(started[0]) == "EXITED"


def test_exclusive_logs_never_overwrite_existing_paths(tmp_path):
    victim = tmp_path / "other"
    victim.write_text("untouched")
    (tmp_path / "check-0.stderr").symlink_to(victim)
    with pytest.raises(FileExistsError):
        check(tmp_path, "raise AssertionError")
    assert victim.read_text() == "untouched"
