"""Resolve missing Linux guest tools without running any repository-supplied installer."""
from __future__ import annotations

import fcntl
import os
import platform
from pathlib import Path
import stat
import subprocess
import sys
import time

from . import host_check_vm as vm

# Each row maps the same four capabilities plus optional device access.
TOOLS = {
    "runtime": vm.QEMU_PATHS,
    "convert": ("/usr/bin/qemu-img",),
    "seed": ("/usr/bin/cloud-localds", "/usr/bin/genisoimage", "/usr/bin/mkisofs", "/usr/bin/xorriso"),
    "verify": ("/usr/bin/gpg", "/usr/bin/gpg2"),
    "acl": ("/usr/bin/setfacl",),
}
BUILD_TOOLS = ("runtime", "convert", "seed")
HOST_TOOLS = (*BUILD_TOOLS, "verify")
_LABELS = {"runtime": "QEMU x86-64", "convert": "qemu-img", "seed": "cloud-init seed tool",
           "verify": "GnuPG for Ubuntu image verification"}
_PACKAGES = {
    "apt-get": ("qemu-system-x86", "qemu-utils", "cloud-image-utils", "gpg", "acl"),
    "dnf": ("qemu-system-x86", "qemu-img", "xorriso", "gnupg2", "acl"),
    "yum": ("qemu-kvm", "qemu-img", "genisoimage", "gnupg2", "acl"),
    "zypper": ("qemu-x86", "qemu-tools", "xorriso", "gpg2", "acl"),
    "pacman": ("qemu-system-x86", "qemu-img", "libisoburn", "gnupg", "acl"),
}
ALLOWED_HOST = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C", "HOME": "/"}


def executable(path: str) -> bool:
    return os.path.isfile(path) and os.access(path, os.X_OK)


def tool(role: str) -> str | None:
    return next((exe for exe in TOOLS[role] if executable(exe)), None)


def install_plan(missing: list[str]) -> list[list[str]]:
    if not missing:
        return []
    try:
        release = platform.freedesktop_os_release()
    except OSError:
        release = {}
    family = set((release.get("ID", "") + " " + release.get("ID_LIKE", "")).split())
    if family & {"suse", "opensuse", "opensuse-leap", "opensuse-tumbleweed", "sles"}:
        managers = ["zypper"]
    elif family & {"fedora", "rhel", "centos", "rocky", "almalinux", "ol"}:
        managers = ["dnf", "yum"]
    elif family & {"debian", "ubuntu"}:
        managers = ["apt-get"]
    elif family & {"arch", "manjaro"}:
        managers = ["pacman"]
    else:
        managers = list(_PACKAGES)
    name = next((m for m in managers if executable("/usr/bin/" + m)), None)
    if name is None:
        raise vm.CheckRefused("HOST_CHECK_PACKAGE_MANAGER_UNAVAILABLE")
    pkg = dict(zip(TOOLS, _PACKAGES[name], strict=True))
    if name == "dnf" and family & {"rhel", "centos", "rocky", "almalinux", "ol"}:
        pkg.update(runtime="qemu-kvm", seed="genisoimage")
    command = "/usr/bin/" + name
    packages = [pkg[role] for role in TOOLS if role in missing]
    if name == "apt-get":
        return [[command, "update"], [command, "install", "-y", "--no-remove", "--no-upgrade", *packages]]
    if name == "zypper":
        return [[command, "--non-interactive", "install", "--no-recommends", *packages]]
    if name == "pacman":
        # Never refresh just the sync DB or trigger a system upgrade.
        return [[command, "-S", "--needed", "--noconfirm", *packages]]
    return [[command, "install", "-y", *packages]]


def confirm(message: str) -> bool:
    """Require a terminal for review of a proposed development policy."""
    if not (sys.stdin.isatty() and sys.stderr.isatty()):
        return False
    print(message, file=sys.stderr)
    print("Approve? [y/N] ", end="", file=sys.stderr, flush=True)
    return sys.stdin.readline().strip().lower() in ("y", "yes")


def seconds_left(deadline: float, maximum: float) -> float:
    seconds = min(deadline - time.monotonic(), maximum)
    if seconds <= 0:
        raise vm.CheckRefused("HOST_CHECK_SETUP_TIMEOUT")
    return seconds


def _device() -> bool:
    if sys.platform != "linux" or platform.machine() != "x86_64" or os.geteuid() == 0:
        raise vm.CheckRefused("HOST_CHECK_KVM_REQUIRED")
    try:
        info = Path("/dev/kvm").lstat()
    except OSError as exc:
        raise vm.CheckRefused("HOST_CHECK_KVM_DEVICE_MISSING") from exc
    if not stat.S_ISCHR(info.st_mode) or info.st_rdev != os.makedev(10, 232):
        raise vm.CheckRefused("HOST_CHECK_KVM_DEVICE_INVALID")
    if not os.access("/dev/kvm", os.R_OK | os.W_OK):
        return False
    try:
        fd = os.open("/dev/kvm", os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            # Linux KVM_GET_API_VERSION is a read-only query. No VM is created.
            if os.fstat(fd).st_rdev != info.st_rdev or fcntl.ioctl(fd, 0xAE00) != 12:
                raise vm.CheckRefused("HOST_CHECK_KVM_API_UNAVAILABLE")
        finally:
            os.close(fd)
    except OSError as exc:
        raise vm.CheckRefused("HOST_CHECK_KVM_API_UNAVAILABLE") from exc
    return True


def readiness(*, details: bool) -> list[str]:
    """Check the same host capabilities as setup, without installing or executing tools."""
    lines = ["Coding host check diagnostics (coding-host-check)"]
    try:
        device = "READY" if _device() else "MISSING read/write access"
    except vm.CheckRefused as exc:
        device = str(exc)
    lines.append("  /dev/kvm  " + device)
    ready = device == "READY"
    for role in HOST_TOOLS:
        resolved = tool(role)
        ready &= resolved is not None
        status = "READY" if resolved else "MISSING"
        lines.append(f"  {_LABELS[role]}  {status}")
        if details:
            lines.append("    " + (resolved or " or ".join(TOOLS[role])))
    if ready:
        lines.append("  READY for managed guest preparation.")
    else:
        lines.append("  WARNING Missing or inaccessible host prerequisites. Run grind setup --coding-host-check.")
        if device.startswith("HOST_CHECK_KVM_"):
            lines.append("  Use a non-root account on x86-64 Linux with virtualization exposed by the host.")
    if details:
        lines.append("  Checks local tools and KVM access only. Guest creation and offline smoke tests run on demand.")
    return lines


RETRY = ("Run grind setup --coding-host-check in a terminal with administrator authorization, "
         "then retry the original command with the same options.")


def _admin(argv: list[str], deadline: float, *, interactive: bool) -> None:
    # Use existing authorizations first. Only sudo itself may read a password,
    # on a real terminal. Never retry a failed package operation interactively.
    try:
        result = subprocess.run(["/usr/bin/sudo", "-n", "--", *argv], cwd="/", env=ALLOWED_HOST,
                                timeout=seconds_left(deadline, 900), stdin=subprocess.DEVNULL,
                                stderr=subprocess.PIPE)
        if result.returncode == 0:
            return
        if result.stderr.strip() not in (b"sudo: a password is required", b"sudo-rs: a password is required"):
            raise vm.CheckRefused("HOST_CHECK_HOST_INSTALL_FAILED: Administrator command denied or failed for "
                                  + " ".join(argv) + ". Check sudo policy and package availability. " + RETRY)
        if not interactive or not (sys.stdin.isatty() and sys.stderr.isatty()):
            raise vm.CheckRefused("HOST_CHECK_ADMIN_AUTH_REQUIRED: Missing KVM prerequisites require "
                                  "administrator authentication. " + RETRY)
        print("Codegrinder needs administrator authentication now for KVM setup before work begins.\n"
              "sudo will ask for your password to run " + " ".join(argv), file=sys.stderr, flush=True)
        subprocess.run(["/usr/bin/sudo", "--", *argv], cwd="/", env=ALLOWED_HOST,
                       stdin=subprocess.DEVNULL, timeout=seconds_left(deadline, 900), check=True)
    except (OSError, subprocess.SubprocessError) as exc:
        raise vm.CheckRefused("HOST_CHECK_HOST_INSTALL_FAILED: Could not prepare KVM. " + RETRY) from exc


def startup(roles: tuple[str, ...], deadline: float, *, allow_install: bool) -> None:
    """Workflow startup must never ask for administrator credentials."""
    _prepare(roles, deadline, allow_install=allow_install, interactive=False)


def setup(roles: tuple[str, ...]) -> None:
    """The dedicated setup command is the only entry point for interactive sudo."""
    _prepare(roles, time.monotonic() + 1800, allow_install=True, interactive=True)


def _prepare(roles: tuple[str, ...], deadline: float, *, allow_install: bool, interactive: bool) -> None:
    grant = not _device()
    needed = (*roles, "acl") if grant else roles
    missing = [role for role in needed if tool(role) is None]
    if (missing or grant) and not allow_install:
        raise vm.CheckRefused("HOST_CHECK_ADMIN_APPROVAL_REQUIRED: Missing KVM prerequisites. "
                              "The policy does not authorize automatic host changes. " + RETRY)
    actions = install_plan(missing)
    if grant:
        # Grant only the calling UID access for this device's lifetime. Preserve the ACL mask.
        actions.append(["/usr/bin/setfacl", "-n", "-m", f"u:{os.getuid()}:rw", "/dev/kvm"])
    if actions:
        if not executable("/usr/bin/sudo"):
            raise vm.CheckRefused("HOST_CHECK_SUDO_UNAVAILABLE: Missing KVM prerequisites require sudo. "
                                  "Ask an administrator to provide sudo or the required tools. " + RETRY)
        display = "\n".join("  sudo -- " + " ".join(a) for a in actions)
        print("The selected development checks need KVM. Codegrinder will prepare missing host "
              "requirements now, before recovery or agent work.\n" + display, file=sys.stderr, flush=True)
        for argv in actions:
            if argv[0] == "/usr/bin/setfacl" and _device():
                continue
            _admin(argv, deadline, interactive=interactive)
    if not _device() or any(tool(role) is None for role in roles):
        raise vm.CheckRefused("HOST_CHECK_PREREQUISITE_UNAVAILABLE")
    vm.preflight()
