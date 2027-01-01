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
import tempfile
import time

from codegrinder import host_check_vm as vm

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
export DEBIAN_FRONTEND=noninteractive
apt-get -o Acquire::Retries=3 update
apt-get -y install podman uidmap crun fuse-overlayfs slirp4netns dbus-user-session
grep -q '^grind:' /etc/subuid
grep -q '^grind:' /etc/subgid
loginctl enable-linger grind
uid=$(id -u grind)
systemctl start "user@$uid.service"
for ref in "$@"; do
    runuser -u grind -- env XDG_RUNTIME_DIR="/run/user/$uid" DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$uid/bus" podman pull "$ref"
done
systemctl enable grind-check.service
systemctl mask systemd-networkd-wait-online.service
touch /etc/cloud/cloud-init.disabled
printf 'READY' | dd of=/dev/disk/by-id/virtio-grind-ready conv=fsync
sync
"""
SMOKE = b'''import json, os, pathlib, subprocess
assert os.getuid() != 0
assert not os.access(__file__, os.W_OK)
assert set(os.listdir("/sys/class/net")) == {"lo"}
version = subprocess.check_output(["podman", "--version"], text=True)
subprocess.run(["podman", "info"], check=True, stdout=subprocess.DEVNULL)
print(version.strip())
p = pathlib.Path(os.environ["CODEGRINDER_CHECK_ARTIFACT_DIR"]) / "result.json"
p.write_text(json.dumps(dict(version=1, outcome="PASS", exit_code=0, reason_code="SMOKE_PASS")))
'''


def seed(images):
    if any(not re.fullmatch(r"[a-z0-9][a-z0-9.:-]*/[a-z0-9._/-]+@sha256:[a-f0-9]{64}", ref) for ref in images):
        raise ValueError("Supply only fully qualified digest-pinned public image references")
    guest = Path(__file__).with_name("host_check_guest.py").read_text()
    config = {
        "users": [{"name": "grind", "lock_passwd": True, "shell": "/bin/bash"}],
        "write_files": [
            {"path": "/usr/local/lib/grind-check.py", "content": guest},
            {"path": "/usr/local/lib/grind-setup", "permissions": "0700", "content": BOOTSTRAP},
            {"path": "/etc/systemd/system/grind-check.service", "content": SERVICE},
        ],
        "runcmd": [["/usr/local/lib/grind-setup", *images]],
        "power_state": {"mode": "poweroff", "delay": "now", "timeout": 90},
    }
    return "#cloud-config\n" + json.dumps(config) + "\n"


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def build(base, expected, output, images):
    vm.preflight()
    config = seed(images)
    if output.exists() or output.is_symlink() or sha256(base) != expected:
        raise ValueError("Refusing existing output or unverified Ubuntu cloud image")
    with tempfile.TemporaryDirectory(dir=output.parent) as directory:
        folder = Path(directory)
        disk = folder / "guest.raw"
        (folder / "user-data").write_text(config)
        (folder / "ready.raw").write_bytes(bytes(512))
        subprocess.run(["/usr/bin/cloud-localds", "seed.img", "user-data"], cwd=folder, check=True)
        subprocess.run(["/usr/bin/qemu-img", "convert", "-f", "qcow2", "-O", "raw", str(base.resolve()), "guest.raw"],
                       cwd=folder, check=True)
        subprocess.run(["/usr/bin/qemu-img", "resize", "-f", "raw", "guest.raw", "10G"], cwd=folder, check=True)
        # Only this provisioning boot uses networking. No candidate or check command is supplied.
        subprocess.run([vm.QEMU, "-machine", "q35,accel=kvm", "-cpu", "host", "-smp", "2", "-m", "4096",
                        "-no-reboot", "-display", "none", "-serial", "stdio", "-monitor", "none",
                        "-nic", "user,model=virtio-net-pci",
                        "-drive", "file=guest.raw,format=raw,if=virtio",
                        "-drive", "file=seed.img,format=raw,if=virtio,readonly=on",
                        "-drive", "file=ready.raw,format=raw,if=none,id=ready",
                        "-device", "virtio-blk-pci,drive=ready,serial=grind-ready"],
                       cwd=folder, timeout=1800, check=True)
        if (folder / "ready.raw").read_bytes()[:5] != b"READY":
            raise ValueError("Guest provisioning failed. Inspect the cloud-init console")
        disk.chmod(0o400)
        digest = sha256(disk)
        source = json.dumps([["smoke.py", False, base64.b64encode(SMOKE).decode()]]).encode()
        snapshot = vm.execute(disk, digest, source, "python3 smoke.py", time.monotonic()+300, lambda pid: None)
        if "result.json" not in snapshot["files"]:
            raise ValueError("Guest smoke command did not produce a result. Check rootless Podman and guest setup")
        result = json.loads(base64.b64decode(snapshot["files"]["result.json"]))
        if snapshot["exit_code"] != 0 or result.get("reason_code") != "SMOKE_PASS" or sha256(disk) != digest:
            raise ValueError("Offline guest smoke test failed")
        print("Guest runtime", base64.b64decode(snapshot["files"]["stdout"]).decode().strip())
        os.link(disk, output)
        print(f'image = {json.dumps(str(output))}\nimage_sha256 = "{digest}"')


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", type=Path, help="Trusted Ubuntu 24.04 amd64 cloud image (QCOW2)")
    parser.add_argument("sha256", help="SHA-256 from the verified Ubuntu signed release manifest")
    parser.add_argument("output", type=Path, help="New raw guest image outside the checkout and workflow state")
    parser.add_argument("--preload", action="append", default=[], help="Public image pinned by digest, repeat as needed")
    args = parser.parse_args()
    build(args.base, args.sha256, args.output.absolute(), args.preload)
