"""Resolve missing Linux guest tools without running any repository-supplied installer."""
from __future__ import annotations

import fcntl
import grp
import os
import platform
import pwd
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
    """Request repository authorization only from a terminal."""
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
            # Query KVM_GET_API_VERSION and KVM_CHECK_EXTENSION(KVM_CAP_USER_MEMORY).
            # Creating even an empty VM here can trigger a udev change that resets device ACLs.
            if (os.fstat(fd).st_rdev != info.st_rdev or fcntl.ioctl(fd, 0xAE00) != 12
                    or fcntl.ioctl(fd, 0xAE03, 3) <= 0):
                raise vm.CheckRefused("HOST_CHECK_KVM_API_UNAVAILABLE: Check host or nested virtualization support.")
        finally:
            os.close(fd)
    except OSError as exc:
        raise vm.CheckRefused("HOST_CHECK_KVM_API_UNAVAILABLE") from exc
    return True


def readiness(*, details: bool, advise_setup: bool = True) -> list[str]:
    """Check the same host capabilities as setup, without installing or executing tools."""
    lines = ["Coding host check diagnostics (coding-host-checks)"]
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
    elif advise_setup:
        lines.append("  WARNING Missing or inaccessible host prerequisites. Run grind setup --coding-host-checks.")
        if device.startswith("HOST_CHECK_KVM_"):
            lines.append("  Use a non-root account on x86-64 Linux with virtualization exposed by the host.")
    if details:
        lines.append("  Checks local tools and KVM access only. Guest creation and offline smoke tests run on demand.")
    return lines


RETRY = ("Run grind setup --coding-host-checks in a terminal with administrator authorization, "
         "then retry the original command with the same options.")


def _admin(argv: list[str], deadline: float, *, interactive: bool) -> None:
    # Let sudo apply its own credential cache and per-command policy. Do
    # not parse localized error text to decide whether to rerun an installer.
    terminal = interactive and sys.stdin.isatty() and sys.stderr.isatty()
    flags = [] if terminal else ["-n"]
    if terminal:
        print("KVM setup needs administrator privileges for " + " ".join(argv)
              + ". sudo may request authentication now.", file=sys.stderr, flush=True)
    try:
        # Disable debconf and interactive restart questions inside sudo's sanitized environment.
        # sudo stops parsing assignments after "--". Only fixed absolute commands are admitted.
        prefix = (["DEBIAN_FRONTEND=noninteractive", "NEEDRESTART_MODE=a"]
                  if argv[0] == "/usr/bin/apt-get" and "install" in argv else ["--"])
        result = subprocess.run(["/usr/bin/sudo", *flags, *prefix, *argv], cwd="/", env=ALLOWED_HOST,
                                start_new_session=not terminal,
                                timeout=seconds_left(deadline, 900), stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as exc:
        raise vm.CheckRefused("HOST_CHECK_HOST_INSTALL_FAILED: Could not prepare KVM. " + RETRY) from exc
    if result.returncode == 0:
        return
    if not terminal and result.returncode == 1:
        raise vm.CheckRefused("HOST_CHECK_ADMIN_AUTH_REQUIRED: Cannot prepare missing KVM prerequisites "
                              "with current noninteractive permissions. Check sudo authorization and "
                              "the command output above. " + RETRY)
    raise vm.CheckRefused("HOST_CHECK_HOST_INSTALL_FAILED: Administrator command denied or failed for "
                          + " ".join(argv) + ". Check sudo policy and package availability. " + RETRY)


def validate(roles: tuple[str, ...]) -> None:
    if not _device():
        raise vm.CheckRefused("HOST_CHECK_KVM_ACCESS_UNAVAILABLE: Grant the runner read/write access to /dev/kvm. "
                              "If device ACLs reset, arrange stable KVM group access and start a new login session.")
    missing = [_LABELS[role] for role in roles if tool(role) is None]
    if missing:
        raise vm.CheckRefused("HOST_CHECK_PREREQUISITE_UNAVAILABLE: Missing " + ", ".join(missing) + ". " + RETRY)
    vm.check_limits(provisioning="convert" in roles)
    vm.preflight()


def _membership() -> list[str] | None:
    """Only the calling account and the standard device-owning group are eligible."""
    try:
        device = Path("/dev/kvm").lstat()
        group = grp.getgrnam("kvm")
        user = pwd.getpwuid(os.getuid())
        if (device.st_gid == group.gr_gid and device.st_mode & 0o060 == 0o060
                and group.gr_gid not in os.getgrouplist(user.pw_name, user.pw_gid)
                and executable("/usr/sbin/usermod")):
            return ["/usr/sbin/usermod", "-aG", "kvm", "--", user.pw_name]
    except (OSError, KeyError):
        pass
    return None


def plan(*, no_install: bool) -> list[list[str]]:
    if no_install:
        validate(HOST_TOOLS)
        return []
    grant = not _device()
    needed = (*HOST_TOOLS, "acl") if grant else HOST_TOOLS
    actions = install_plan([role for role in needed if tool(role) is None])
    if grant:
        membership = _membership()
        if membership:
            actions.append(membership)
        # A fresh login is required for group changes. Bridge this session with a UID-only ACL.
        actions.append(["/usr/bin/setfacl", "-n", "-m", f"u:{os.getuid()}:rw", "/dev/kvm"])
    return actions


def setup(actions: list[list[str]], *, interactive: bool) -> None:
    """Only repository setup may run the fixed administration plan."""
    deadline = time.monotonic() + 1800
    if actions:
        if not executable("/usr/bin/sudo"):
            raise vm.CheckRefused("HOST_CHECK_SUDO_UNAVAILABLE: Missing KVM prerequisites require sudo. "
                                  "Ask an administrator to provide sudo or the required tools. " + RETRY)
        display = "\n".join("  sudo -- " + " ".join(a) for a in actions)
        print("Codegrinder needs the following host changes for KVM development checks.\n" + display,
              file=sys.stderr, flush=True)
        for argv in actions:
            if argv[0] == "/usr/bin/setfacl" and _device():
                continue
            if argv[0] == "/usr/sbin/usermod" and (_device() or _membership() != argv):
                continue
            _admin(argv, deadline, interactive=interactive)
            if argv[0] == "/usr/sbin/usermod":
                print("Start a new login session to activate persistent kvm group access.", file=sys.stderr)
    validate(HOST_TOOLS)
