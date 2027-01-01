"""Disposable offline development VM. No shared mounts, sockets or host command shell."""
from __future__ import annotations

import base64
import fcntl
import hashlib
import json
import os
import platform
import resource
from pathlib import Path
import signal
import stat
import subprocess
import sys
import tempfile
import time
from typing import BinaryIO, Callable

from . import host_check_launch as launch
from .host_check_monitor import QemuMonitor

# Some standalone CPython builds omit the Linux UAPI seal names. The numerical
# constants below are those of linux/fcntl.h on the supported Linux x86-64 ABI.
ADD_SEALS = getattr(fcntl, "F_ADD_SEALS", 1033)
GET_SEALS = getattr(fcntl, "F_GET_SEALS", 1034)
SIZE_SEALS = 0x01 | 0x02 | 0x04
WRITE_SEAL = 0x08
# The probe never needs to create nested VMs, even on a host exposing those CPU flags.
CPU = "host,vmx=off,svm=off"
QEMU_PATHS = ("/usr/bin/qemu-system-x86_64", "/usr/libexec/qemu-kvm", "/usr/bin/qemu-kvm")


def qemu() -> str:
    # Re-resolve after a successful package installation in this process.
    return next((path for path in QEMU_PATHS if os.access(path, os.X_OK)), QEMU_PATHS[0])


MAX_SOURCE = 128 * 1024 * 1024
MAX_REPLY = 512 * 1024
GIB = 1024**3


class CheckRefused(ValueError):
    """A request that cannot be safely completed."""


def _pid_capacity() -> list[tuple[str, int]]:
    """Visible cgroup v2 ancestors can impose a tighter task ceiling than the user limit."""
    result = []
    root = Path("/sys/fs/cgroup")
    try:
        for line in Path("/proc/self/cgroup").read_text().splitlines():
            if not line.startswith("0::/") or ".." in line.split("/"):
                continue
            group = root / line[4:].lstrip("/")
            while group.is_relative_to(root):
                try:
                    maximum = (group / "pids.max").read_text().strip()
                    if maximum.isdecimal():
                        free = int(maximum) - int((group / "pids.current").read_text())
                        result.append(("cgroup pids.max available tasks", free))
                except FileNotFoundError:
                    pass
                group = group.parent
    except (OSError, UnicodeError, ValueError):
        pass  # No visible controller. The kernel still enforces its own limits.
    return result


def check_limits(*, provisioning: bool) -> None:
    """Check what the child can set without modifying the operator's process."""
    labels = {resource.RLIMIT_AS: "RLIMIT_AS (bytes)", resource.RLIMIT_STACK: "RLIMIT_STACK (bytes)",
              resource.RLIMIT_CPU: "RLIMIT_CPU (seconds)", resource.RLIMIT_FSIZE: "RLIMIT_FSIZE (bytes)"}
    for kind, required in launch.limits(provisioning):
        hard = resource.getrlimit(kind)[1]
        if hard != resource.RLIM_INFINITY and hard < required:
            raise CheckRefused(f"HOST_CHECK_LIMIT_LOW: {labels[kind]} hard limit {hard}, need {required}. "
                               "Use a session or service with sufficient hard limits. Setup cannot raise them.")
    minimum = 1 + launch.VCPUS + launch.IO_WORKERS
    soft = resource.getrlimit(resource.RLIMIT_NPROC)[0]
    budgets = _pid_capacity()
    if soft != resource.RLIM_INFINITY:
        budgets.append(("RLIMIT_NPROC", soft))
    for label, capacity in budgets:
        if capacity < minimum:
            raise CheckRefused(f"HOST_CHECK_TASK_LIMIT_LOW: {label} is {capacity}, need at least {minimum}. "
                               "Free task slots or use a session with a higher task limit.")


def preflight() -> None:
    if sys.platform != "linux" or platform.machine() != "x86_64" or os.geteuid() == 0:
        raise CheckRefused("HOST_CHECK_KVM_REQUIRED")
    if not os.access(qemu(), os.X_OK):
        raise CheckRefused("HOST_CHECK_QEMU_UNAVAILABLE")
    if not os.access("/dev/kvm", os.R_OK | os.W_OK):
        raise CheckRefused("HOST_CHECK_KVM_ACCESS_UNAVAILABLE")
    # A property query exits during argument parsing, before creating a VM.
    try:
        result = subprocess.run([qemu(), "-no-user-config", "-object", "main-loop,help"],
                                cwd="/", stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, timeout=5, env={"PATH": "/usr/bin:/bin", "HOME": "/"})
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CheckRefused("HOST_CHECK_QEMU_QUERY_FAILED: Check the system QEMU installation.") from exc
    if result.returncode or b"thread-pool-max" not in result.stdout:
        raise CheckRefused("HOST_CHECK_QEMU_POOL_UNSUPPORTED: Install QEMU with main-loop thread-pool-max "
                           "support (upstream 7.1 or newer), then run grind setup --coding-host-checks.")


def image_fd(path: Path, digest: str) -> BinaryIO:
    """Verify the actual descriptor passed to the VM, including after a coding turn."""
    if not path.is_absolute() or path.resolve() != path:
        raise CheckRefused("HOST_CHECK_IMAGE_PATH")
    handle = os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb")
    try:
        info = os.fstat(handle.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid not in (0, os.getuid())
                or info.st_mode & 0o222 or not 0 < info.st_size <= 16 * GIB
                or hashlib.file_digest(handle, "sha256").hexdigest() != digest):
            raise CheckRefused("HOST_CHECK_IMAGE_UNTRUSTED")
        handle.seek(0)
        return handle
    except BaseException:
        handle.close()
        raise


def _source(root: int, name: str, remaining: int) -> tuple[int, bytes]:
    """Walk each component relative to already-open directories. No links, devices or FIFOs."""
    parts = name.split("/")
    if any(p in ("", ".", "..", ".git") for p in parts):
        raise CheckRefused("HOST_CHECK_UNSAFE_PATH")
    current = os.dup(root)
    try:
        for part in parts[:-1]:
            child = os.open(part, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY, dir_fd=current)
            os.close(current)
            current = child
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=current)
        with os.fdopen(fd, "rb") as f:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size > remaining:
                raise CheckRefused("HOST_CHECK_UNSAFE_FILE")
            data = f.read(st.st_size + 1)
            if len(data) != st.st_size:
                raise CheckRefused("HOST_CHECK_SOURCE_CHANGED")
            return st.st_mode & 0o111, data
    finally:
        os.close(current)


def snapshot(wt: Path, roots: tuple[str, ...], required: tuple[str, ...] = ()) -> bytes:
    """Copy only approved tracked or non-ignored files, never the index, history or build caches."""
    names = subprocess.run(
        ["/usr/bin/git", "--literal-pathspecs", "ls-files", "--cached", "--others",
         "--exclude-standard", "-z", "--", *roots], cwd=wt, capture_output=True, timeout=30,
        env={"PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"},
    )
    if names.returncode or len(names.stdout) > 4 * 1024**2:
        raise CheckRefused("HOST_CHECK_FILE_LIST")
    keys = sorted(set(filter(None, names.stdout.decode("utf-8").split("\0"))))
    if len(keys) > 20000 or not keys and not required:
        raise CheckRefused("HOST_CHECK_FILE_COUNT")
    root = os.open(wt, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    files: list[tuple[str, bool, str]] = []
    remaining = MAX_SOURCE
    try:
        for name in keys:
            if not any(name == p or name.startswith(p + "/") for p in roots):
                raise CheckRefused("HOST_CHECK_PATH_ESCAPE")
            try:
                mode, data = _source(root, name, remaining)
            except FileNotFoundError:  # unstaged deletion
                continue
            remaining -= len(data)
            files.append((name, bool(mode), base64.b64encode(data).decode("ascii")))
    finally:
        os.close(root)
    for path in required:
        if not any(name == path or name.startswith(path + "/") for name, _, _ in files):
            raise CheckRefused(f"HOST_CHECK_SOURCE_MISSING: Check coding.host_checks.additional_sources. "
                               f"No tracked or non-ignored files found for {path}.")
    if not files:
        raise CheckRefused("HOST_CHECK_EMPTY_SOURCE")
    return json.dumps(files, separators=(",", ":")).encode()


def _disk(name: str, data: bytes | None) -> BinaryIO:
    fd = os.memfd_create(name, os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
    with os.fdopen(fd, "w+b") as f:
        if data is not None:
            f.write(len(data).to_bytes(8))
            f.write(data)
            f.flush()
            f.truncate((len(data) + 8 + 511) // 512 * 512)
        else:
            f.truncate(MAX_REPLY)
        seals = SIZE_SEALS | (WRITE_SEAL if data is not None else 0)
        fcntl.fcntl(fd, ADD_SEALS, seals)
        if fcntl.fcntl(fd, GET_SEALS) & seals != seals:
            raise CheckRefused("HOST_CHECK_DISK_UNSEALED")
        return open(f"/proc/self/fd/{fd}", "rb" if data is not None else "r+b")


def _argv(disks: tuple[int, int, int]) -> list[str]:
    args = [qemu(), "-no-user-config", "-nodefaults", "-machine", "q35,accel=kvm", "-cpu", CPU,
            "-smp", str(launch.VCPUS), "-m", str(launch.GUEST_MIB), "-nic", "none", "-display", "none", "-monitor", "none",
            "-serial", "none", "-no-reboot", "-sandbox",
            "on,obsolete=deny,elevateprivileges=deny,spawn=deny,resourcecontrol=deny"]
    # QEMU's default auto-read-only opens a disk read-only until it has a writer.
    # fdset requires an exact mode match. Only the bounded result FD is O_RDWR.
    modes = (",snapshot=on", ",readonly=on", ",auto-read-only=off")
    for i, (fd, role, mode) in enumerate(zip(disks, ("base", "input", "output"), modes, strict=True), 1):
        boot = ",bootindex=1" if role == "base" else ""
        args.extend(["-add-fd", f"fd={fd},set={i}", "-drive",
                     f"file=/dev/fdset/{i},format=raw,if=none,id={role}{mode}",
                     "-device", f"virtio-blk-pci,drive={role},serial=grind-{role}{boot}"])
    return args


def execute(image: Path, digest: str, source: bytes, command: str, deadline: float,
            started: Callable[[int], None], *, monitor: QemuMonitor | None = None) -> dict:
    """The reply is untrusted even after a clean VM shutdown."""
    preflight()
    body = b'{"command":' + json.dumps(command).encode() + b',"files":' + source + b'}'
    with (image_fd(image, digest) as base, _disk("input", body) as request,
          _disk("output", None) as response, tempfile.TemporaryDirectory(prefix="grind-vm-") as tmp):
        monitor = monitor or QemuMonitor()
        fds = (base.fileno(), request.fileno(), response.fileno())
        if time.monotonic() >= deadline:
            raise CheckRefused("HOST_CHECK_TIMEOUT")
        argv = [sys.executable, "-I", str(Path(__file__).with_name("host_check_launch.py")),
                str(os.getpid()), *_argv(fds)]
        child = subprocess.Popen(
            argv, pass_fds=fds, cwd=tmp, env={"PATH": "/usr/bin:/bin", "HOME": tmp, "TMPDIR": tmp},
            start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        )
        try:
            started(child.pid)
            status = monitor.wait(child, deadline)
            if status:
                facts = monitor.summary()
                tags = ",".join(facts["observations"]) or "none"
                print(f"QEMU exit {status}, observations {tags}, "
                      f"peak virtual KiB={facts['vm_peak_kib']}, peak resident KiB={facts['rss_peak_kib']}",
                      file=sys.stderr, flush=True)
                raise CheckRefused("HOST_CHECK_GUEST_FAILED")
        except subprocess.TimeoutExpired:
            raise CheckRefused("HOST_CHECK_TIMEOUT") from None
        finally:
            if child.stderr is not None:
                child.stderr.close()
            if child.poll() is None:
                child.kill()
                child.wait(timeout=10)
            try:
                os.killpg(child.pid, 0)
            except ProcessLookupError:
                pass
            else:
                os.killpg(child.pid, signal.SIGKILL)
                raise CheckRefused("HOST_CHECK_CLEANUP_UNCERTAIN")
        length = int.from_bytes(os.pread(response.fileno(), 8, 0))
        if not 0 < length <= MAX_REPLY - 8:
            raise CheckRefused("HOST_CHECK_REPLY_INVALID")
        from .check_artifacts import _unique_object
        try:
            return json.loads(os.pread(response.fileno(), length, 8), object_pairs_hook=_unique_object)
        except (ValueError, RecursionError):
            raise CheckRefused("HOST_CHECK_REPLY_INVALID") from None
