"""Provision an operator-owned offline image, then boot a fresh snapshot for a smoke test."""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

from . import host_check_vm as vm, host_check_deps as deps

SERVICE = """[Unit]
Description=Run one disposable development check
After=local-fs.target systemd-user-sessions.service
Requires=dev-disk-by\\x2did-virtio\\x2dgrind\\x2dinput.device dev-disk-by\\x2did-virtio\\x2dgrind\\x2doutput.device
After=dev-disk-by\\x2did-virtio\\x2dgrind\\x2dinput.device dev-disk-by\\x2did-virtio\\x2dgrind\\x2doutput.device

[Service]
Type=oneshot
ExecStart=/usr/bin/python3 -I /usr/local/lib/grind-check.py
ExecStopPost=/usr/bin/systemctl --no-block poweroff
TimeoutStartSec=infinity

[Install]
WantedBy=multi-user.target
"""
BOOTSTRAP = """#!/bin/bash
set -euo pipefail
trap 'sync; systemctl --no-block poweroff' EXIT
phase() { echo "GRIND_BOOT_$1" > /dev/ttyS0; }
phase PACKAGES
export DEBIAN_FRONTEND=noninteractive
export NEEDRESTART_MODE=a
apt-get -o Acquire::Retries=3 -o Acquire::http::Timeout=30 update
apt-get -y install podman uidmap crun fuse-overlayfs slirp4netns dbus-user-session
phase USER
grep -q '^grind:' /etc/subuid
grep -q '^grind:' /etc/subgid
loginctl enable-linger grind
uid=$(id -u grind)
systemctl start "user@$uid.service"
phase PULL
for ref in "$@"; do
    runuser -u grind -- env XDG_RUNTIME_DIR="/run/user/$uid" DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$uid/bus" podman pull "$ref"
done
phase SERVICES
# The probe uses the local rootless CLI. Never activate a rootful API on guest boot.
systemctl mask podman.socket podman.service
systemctl enable grind-check.service
systemctl mask systemd-networkd-wait-online.service
touch /etc/cloud/cloud-init.disabled
printf 'READY' | dd of=/dev/disk/by-id/virtio-grind-ready conv=fsync
sync
phase READY
"""
SMOKE = b'''import json, os, pathlib, subprocess
assert os.getuid() != 0
assert not os.access(__file__, os.W_OK)
assert set(os.listdir("/sys/class/net")) == {"lo"}
print("GRIND_SMOKE_RUNTIME", flush=True)
version = subprocess.check_output(["podman", "--version"], text=True)
subprocess.run(["podman", "info"], check=True, stdout=subprocess.DEVNULL)
for original, pinned in json.loads(pathlib.Path("images.json").read_bytes()):
    ids = []
    for ref in (pinned, original):
        print("GRIND_SMOKE_ORIGINAL" if ids else "GRIND_SMOKE_PINNED", flush=True)
        item, = json.loads(subprocess.check_output(["podman", "image", "inspect", ref]))
        ids.append(item.get("Id") or item.get("ID"))
    if not ids[0] or ids[0] != ids[1]:
        raise ValueError("offline image lookup mismatch")
print(version.strip())
p = pathlib.Path(os.environ["CODEGRINDER_CHECK_ARTIFACT_DIR"]) / "result.json"
p.write_text(json.dumps(dict(version=1, outcome="PASS", exit_code=0, reason_code="SMOKE_PASS")))
'''


# A short reference may be proposed to the operator with its Docker Hub
# expansion. Never infer a second registry on lookup failure.
IMAGE = re.compile(r"(?P<name>[a-z0-9][a-z0-9._-]*(?::[0-9]{1,5})?(?:/[a-z0-9][a-z0-9._-]*)+)"
                   r"(?::[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127})?@(?P<pin>sha256:[0-9a-f]{64})")


def canonical(ref: str) -> str:
    match = IMAGE.fullmatch(ref) if isinstance(ref, str) and len(ref) <= 384 else None
    if not match:
        raise vm.CheckRefused("HOST_CHECK_PRELOAD_INVALID")
    name = match["name"]
    if not any(mark in name.split("/")[0] for mark in (".", ":")):
        name = "docker.io/" + name
    return name + "@" + match["pin"]


def preloads(refs: list[str] | tuple[str, ...]) -> list[tuple[str, str]]:
    if len(refs) > 16:
        raise vm.CheckRefused("HOST_CHECK_PRELOAD_LIMIT")
    return sorted({(ref, canonical(ref)) for ref in refs})


def seed(images):
    pins = sorted({pin for _, pin in preloads(images)})
    guest = Path(__file__).with_name("host_check_guest.py").read_text()
    config = {
        "users": [{"name": "grind", "lock_passwd": True, "shell": "/bin/bash"}],
        "write_files": [
            {"path": "/usr/local/lib/grind-check.py", "content": guest},
            {"path": "/usr/local/lib/grind-setup", "permissions": "0700", "content": BOOTSTRAP},
            {"path": "/etc/systemd/system/grind-check.service", "content": SERVICE},
        ],
        "runcmd": [["/usr/local/lib/grind-setup", *pins]],
        "power_state": {"mode": "poweroff", "delay": "now", "timeout": 90},
    }
    return "#cloud-config\n" + json.dumps(config) + "\n"


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _seed_disk(folder: Path, deadline: float) -> None:
    exe = deps.tool("seed")
    if not exe:
        raise vm.CheckRefused("HOST_CHECK_SEED_TOOL_MISSING")
    (folder / "meta-data").write_text("instance-id: codegrinder-guest\nlocal-hostname: coding-guest\n")
    if exe == "/usr/bin/cloud-localds":
        command = [exe, "seed.img", "user-data", "meta-data"]
    else:
        command = [exe, *(["-as", "mkisofs"] if exe.endswith("/xorriso") else []),
                   "-o", "seed.img", "-V", "cidata", "-J", "-R", "user-data", "meta-data"]
    subprocess.run(command, cwd=folder, check=True, timeout=deps.seconds_left(deadline, 60))


def _boot_status(folder: Path) -> None:
    # Report only fixed observations. Never forward raw firmware or serial data.
    try:
        with (folder / "firmware.log").open("rb") as stream:
            bios = stream.read(65536)
    except OSError:
        bios = b""
    firmware = {b"SeaBIOS": "firmware", b"Booting from Hard Disk": "disk",
                b"Booting from 0000:7c00": "loader", b"Boot failed": "failed",
                b"No bootable device": "no-boot-device"}
    detected = ",".join(step for signature, step in firmware.items() if signature in bios)
    print(f"Firmware observations {detected or 'none'} ({len(bios)} bytes examined)",
          file=sys.stderr, flush=True)
    try:
        with (folder / "provision.log").open("rb") as log:
            log.seek(max(0, os.fstat(log.fileno()).st_size - 262144))
            tail = log.read(262144)
    except OSError:
        tail = b""
    markers = {
        b"Linux version": "kernel", b"cloud-init": "cloud-init", b"DataSourceNoCloud": "seed",
        b"Kernel panic": "panic", b"emergency mode": "emergency", b"login:": "login",
        b"Failed to": "service-failure", b"Temporary failure resolving": "dns-failure",
        b"Unable to locate package": "package-missing", b"Failed to fetch": "fetch-failure",
        b"Connection timed out": "network-timeout", b"Could not connect": "connection-failed",
        b"GRIND_BOOT_PACKAGES": "packages", b"GRIND_BOOT_USER": "user",
        b"GRIND_BOOT_PULL": "pull", b"GRIND_BOOT_SERVICES": "services", b"GRIND_BOOT_READY": "ready",
    }
    observations = ",".join(value for marker, value in markers.items() if marker in tail)
    print(f"Guest boot observations {observations or 'none'} (serial bytes examined {len(tail)})",
          file=sys.stderr, flush=True)


def build(base, expected, output, images, *, deadline=None, managed=False):
    deadline = time.monotonic() + 2700 if deadline is None else deadline
    vm.preflight()
    config = seed(images)
    if output.exists() or output.is_symlink() or sha256(base) != expected:
        raise ValueError("Refusing existing output or unverified Ubuntu cloud image")
    with tempfile.TemporaryDirectory(dir=output.parent) as directory:
        folder = Path(directory)
        disk = folder / "guest.raw"
        (folder / "user-data").write_text(config)
        (folder / "ready.raw").write_bytes(bytes(512))
        _seed_disk(folder, deadline)
        subprocess.run(["/usr/bin/qemu-img", "convert", "-f", "qcow2", "-O", "raw", str(base.resolve()), "guest.raw"],
                       cwd=folder, check=True, timeout=deps.seconds_left(deadline, 300))
        subprocess.run(["/usr/bin/qemu-img", "resize", "-f", "raw", "guest.raw", "10G"], cwd=folder, check=True,
                       timeout=deps.seconds_left(deadline, 60))
        # Only this provisioning boot uses networking. No candidate or check command is supplied.
        # Use a private serial log in managed mode, never the workflow terminal.
        serial = "file:provision.log" if managed else "stdio"
        # Give the OS disk priority explicitly. Mixing an implicit virtio disk with
        # an explicit receipt device can present the blank receipt disk first.
        firmware = ["-debugcon", "file:firmware.log", "-global", "isa-debugcon.iobase=0x402"] if managed else []
        try:
            subprocess.run([sys.executable, "-I", str(Path(__file__).with_name("host_check_launch.py")),
                            str(os.getpid()), vm.qemu(), "-no-user-config", "-machine", "q35,accel=kvm", "-cpu", vm.CPU, "-smp", "2", "-m", "4096",
                            "-no-reboot", "-display", "none", "-serial", serial, "-monitor", "none",
                            "-nic", "user,model=virtio-net-pci", *firmware,
                            "-smbios", "type=1,serial=ds=nocloud",
                            "-device", "virtio-rng-pci",
                            "-drive", "file=guest.raw,format=raw,if=none,id=base",
                            "-device", "virtio-blk-pci,drive=base,serial=grind-base,bootindex=1",
                            "-drive", "file=seed.img,format=raw,media=cdrom,readonly=on",
                            "-drive", "file=ready.raw,format=raw,if=none,id=ready",
                            "-device", "virtio-blk-pci,drive=ready,serial=grind-ready"],
                           cwd=folder, timeout=deps.seconds_left(deadline, 1800), check=True,
                           env={"PATH": "/usr/bin:/bin", "HOME": str(folder), "TMPDIR": str(folder)},
                           stdin=subprocess.DEVNULL, start_new_session=managed)
        finally:
            if managed:
                _boot_status(folder)
        if (folder / "ready.raw").read_bytes()[:5] != b"READY":
            raise vm.CheckRefused("HOST_CHECK_GUEST_BOOTSTRAP_FAILED")
        disk.chmod(0o400)
        digest = sha256(disk)
        refs = json.dumps(preloads(images)).encode()
        source = json.dumps([["smoke.py", False, base64.b64encode(SMOKE).decode()],
                             ["images.json", False, base64.b64encode(refs).decode()]]).encode()
        print("Starting offline Podman smoke test", file=sys.stderr, flush=True)
        snapshot = vm.execute(disk, digest, source, "python3 smoke.py", min(deadline, time.monotonic()+300), lambda pid: None)
        if "result.json" not in snapshot["files"]:
            output_tail = base64.b64decode(snapshot["files"].get("stdout", ""), validate=True)
            phases = [name for name in ("RUNTIME", "PINNED", "ORIGINAL")
                      if ("GRIND_SMOKE_" + name).encode() in output_tail.splitlines()]
            print("Offline smoke reached " + (",".join(phases) or "no runtime marker"), file=sys.stderr)
            raise vm.CheckRefused("HOST_CHECK_GUEST_SMOKE_INCOMPLETE")
        result = json.loads(base64.b64decode(snapshot["files"]["result.json"]))
        expected_result = {"version": 1, "outcome": "PASS", "exit_code": 0, "reason_code": "SMOKE_PASS"}
        if snapshot["exit_code"] != 0 or result != expected_result or sha256(disk) != digest:
            raise vm.CheckRefused("HOST_CHECK_GUEST_SMOKE_FAILED")
        if not managed:
            print("Guest runtime", base64.b64decode(snapshot["files"]["stdout"]).decode().strip().splitlines()[-1])
        os.link(disk, output)
        if not managed:
            print(f'image = {json.dumps(str(output))}\nimage_sha256 = "{digest}"')
        return digest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", type=Path, help="Trusted Ubuntu 24.04 amd64 cloud image (QCOW2)")
    parser.add_argument("sha256", help="SHA-256 from the verified Ubuntu signed release manifest")
    parser.add_argument("output", type=Path, help="New raw guest image outside the checkout and workflow state")
    parser.add_argument("--preload", action="append", default=[], help="Public image pinned by digest, repeat as needed")
    args = parser.parse_args()
    build(args.base, args.sha256, args.output.absolute(), args.preload)


if __name__ == "__main__":
    main()
