"""Exercise launch policy, preflight and process diagnostics without a KVM device."""
import os
from pathlib import Path
import resource
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from codegrinder import host_check_launch as launch, host_check_vm as vm
from codegrinder.host_check_monitor import QemuMonitor, TAIL_BYTES, valid_summary


@pytest.mark.parametrize("provisioning", [True, False])
def test_process_local_profile_matches_launch(monkeypatch, provisioning):
    qemu = vm.QEMU_PATHS[0]
    args = ["file=guest.raw,format=raw,if=none,id=base"] if provisioning else vm._argv((3, 4, 5))[1:]
    monkeypatch.setattr(sys, "argv", ["launch", str(os.getppid()), qemu, *args])
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.setattr(launch.ctypes, "CDLL", lambda _: SimpleNamespace(prctl=lambda *args: 0))
    seen = {}
    monkeypatch.setattr(resource, "setrlimit", lambda kind, pair: seen.update({kind: pair}))
    monkeypatch.setenv("MALLOC_ARENA_MAX", "100")
    commands = []
    monkeypatch.setattr(os, "execve", lambda *args: commands.append(args))
    launch.main()
    assert seen == {k: (n, n) for k, n in launch.limits(provisioning)}
    assert seen[resource.RLIMIT_AS] == (8 * 1024**3,) * 2
    assert seen[resource.RLIMIT_STACK] == (8 * 1024**2,) * 2
    assert seen[resource.RLIMIT_FSIZE][1] == (10 if provisioning else 2) * 1024**3
    exe, argv, env = commands[0]
    assert exe == qemu and argv == [qemu, "-object", "main-loop,id=grind-main,thread-pool-max=8", *args]
    assert env["MALLOC_ARENA_MAX"] == "4" and os.environ["MALLOC_ARENA_MAX"] == "100"


def test_preflight_checks_supported_properties_without_booting(monkeypatch):
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.setattr(os, "access", lambda *a: True)
    monkeypatch.setattr(vm.platform, "machine", lambda: "x86_64")
    calls = []

    def query(cmd, **kwargs):
        assert cmd == [vm.QEMU_PATHS[0], "-no-user-config", "-object", "main-loop,help"]
        assert kwargs["stdin"] == subprocess.DEVNULL and kwargs["cwd"] == "/" and kwargs["timeout"] <= 5
        calls.append(cmd)
        if len(calls) == 3:
            raise subprocess.TimeoutExpired(cmd, 5)
        return subprocess.CompletedProcess(cmd, 0, stdout=b"thread-pool-max=<int>" if len(calls) == 1 else b"")
    monkeypatch.setattr(subprocess, "run", query)
    vm.preflight()
    with pytest.raises(vm.CheckRefused, match="POOL_UNSUPPORTED"):
        vm.preflight()
    with pytest.raises(vm.CheckRefused, match="QUERY_FAILED"):
        vm.preflight()


def test_runtime_and_build_file_limits_and_task_headroom(monkeypatch):
    monkeypatch.setattr(resource, "getrlimit", lambda k: (128, 3 * vm.GIB) if k == resource.RLIMIT_FSIZE
                        else (resource.RLIM_INFINITY,) * 2)
    monkeypatch.setattr(vm, "_pid_capacity", lambda: [])
    vm.check_limits(provisioning=False)
    with pytest.raises(vm.CheckRefused, match="RLIMIT_FSIZE"):
        vm.check_limits(provisioning=True)
    monkeypatch.setattr(vm, "_pid_capacity", lambda: [("cgroup pids.max available tasks", 3)])
    with pytest.raises(vm.CheckRefused, match="TASK_LIMIT_LOW"):
        vm.check_limits(provisioning=False)


def test_resource_sampling_and_bounded_private_tail(monkeypatch, tmp_path, capsys):
    from hashlib import sha256
    image = tmp_path / "base"
    image.write_bytes(b"trusted")
    image.chmod(0o400)
    real = subprocess.Popen

    def launch_guest(args, **kwargs):
        code = """import os, resource, signal, time
resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
block = bytearray(12*1024*1024)
time.sleep(0.25)
os.write(2, b'x'*2**20 + b'private-text qemu_thread_create: Resource temporarily unavailable')
os.kill(os.getpid(), signal.SIGTERM)
"""
        # Use a normal signal exit here. Never ask the host's core handler to collect a dump.
        return real([sys.executable, "-c", code], **kwargs)

    monkeypatch.setattr(subprocess, "Popen", launch_guest)
    monkeypatch.setattr(vm, "preflight", lambda: None)
    monitor = QemuMonitor()
    with pytest.raises(vm.CheckRefused, match="HOST_CHECK_GUEST_FAILED"):
        vm.execute(image, sha256(b"trusted").hexdigest(), b"[]", "unused", time.monotonic()+10,
                   lambda pid: None, monitor=monitor)
    report = monitor.summary()
    assert valid_summary(report, failed=True) and report["returncode"] == -15
    assert report["vm_peak_kib"] >= report["rss_peak_kib"] >= 12000 and report["threads_peak"] >= 1
    assert len(monitor.stderr) == TAIL_BYTES and b"private-text" in monitor.stderr
    assert report["observations"] == ["thread_create", "resource_unavailable"]
    assert "private-text" not in capsys.readouterr().err
    assert not valid_summary(dict(report, observations=["raw"]), failed=True)
    assert not valid_summary(dict(report, returncode=0), failed=True)


def test_unavailable_samples_are_unknown(monkeypatch):
    monitor = QemuMonitor()
    monkeypatch.setattr(Path, "read_bytes", lambda self: b"VmPeak:\t1024 kB\nVmHWM:\t900 kB\nThreads:\t12")
    monitor._sample(1)
    monkeypatch.setattr(Path, "read_bytes", lambda self: b"VmPeak:\t512 kB\nThreads:\t8")
    monitor._sample(1)
    assert monitor.peaks == dict(vm_peak_kib=1024, rss_peak_kib=900, threads_peak=12)
    def gone(path):
        raise FileNotFoundError
    monkeypatch.setattr(Path, "read_bytes", gone)
    monitor = QemuMonitor()
    monitor._sample(1)
    assert set(monitor.peaks.values()) == {None}
