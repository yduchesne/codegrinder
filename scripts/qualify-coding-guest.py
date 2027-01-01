"""Exercise the installed controller's actual KVM path on a prepared disposable Linux runner."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import tempfile
import time

from codegrinder import coding_host_checks, host_check_vm as vm, managed_guest

# Same public, immutable fixture as the real Podman gate. Exercise a short tagged lookup too.
IMAGE = "rustfs/rustfs:1.0.7@sha256:69bd3c4d8d79b74723bfd68c9fbd9085155d4d4b44a5a136d87502f3075cc68c"
PROBE = r'''import json, os, subprocess
from pathlib import Path

def require(condition, message):
    if not condition:
        raise RuntimeError(message)

def podman(*args):
    return subprocess.check_output(["podman", *args], text=True, timeout=45).strip()

require(os.getuid() != 0, "guest must be unprivileged")
require(not os.access(__file__, os.W_OK), "writable source")
require(not Path("unselected").exists(), "unexpected source")
require("GRIND_HOST_CANARY" not in os.environ, "host environment present")
require(set(os.listdir("/sys/class/net")) == {"lo"}, "unexpected network")
require(not Path("/dev/kvm").exists(), "unexpected device")
require(not Path("/run/podman/podman.sock").exists(), "unexpected socket")
require(podman("info", "--format", "{{.Host.Security.Rootless}}") == "true", "rootful Podman")
marker = Path.home() / ".previous-probe"
require(not marker.exists(), "previous writable layer survived")
marker.write_text("private")
image = Path("probe/image").read_text()
container = podman("create", "--pull=never", "--network=none", "--cap-drop=all", "--name", "offline-check", image)
require(len(container) == 64, "invalid rootless container identity")
podman("rm", "-v", container)
require(not podman("ps", "-aq"), "container cleanup")
number = int(Path("probe/number").read_text())
code = 1 if number == 1 else 0
result = dict(version=1, outcome="TEST_FAILURE" if code else "PASS", exit_code=code,
              reason_code="EXPECTED_REFUSAL" if code else "PROBE_PASS")
folder = Path(os.environ["CODEGRINDER_CHECK_ARTIFACT_DIR"])
(folder / "result.json").write_text(json.dumps(result))
(folder / "cases.json").write_text(json.dumps({"cases":[{"id":"cleanup","status":"PASS"}]}))
raise SystemExit(code)
'''


def qualify(folder: Path) -> None:
    home, repo, state = (folder / name for name in ("home", "repo", "state"))
    for directory in (home, repo, state):
        directory.mkdir(mode=0o700)
    os.environ["HOME"] = str(home)
    os.environ["GRIND_HOST_CANARY"] = "synthetic"
    subprocess.run(["/usr/bin/git", "init", "-q", str(repo)], check=True)
    source = repo / "probe"
    source.mkdir()
    (repo / "unselected").write_text("excluded")
    (source / "main.py").write_text(PROBE)
    (source / "image").write_text(IMAGE)
    deadline = time.monotonic() + 900
    managed_guest.startup((IMAGE,), False, repo=repo, state_dir=state)
    image, digest = managed_guest.ensure((IMAGE,), time.monotonic() + 600, repo=repo, state_dir=state)
    cold = image.stat()
    for number, expected in enumerate(("TEST_FAILURE", "PASS"), 1):
        print(f"KVM probe {number} expects {expected}", flush=True)
        if number == 2:
            warm = managed_guest.ensure((IMAGE,), deadline, repo=repo, state_dir=state)
            if warm != (image, digest) or image.stat().st_ino != cold.st_ino:
                raise RuntimeError("guest cache was not reused")
        (source / "number").write_text(str(number))
        snapshot = vm.snapshot(repo, ("probe",))
        launched: list[int] = []
        reply = vm.execute(image, digest, snapshot, "python3 probe/main.py",
                           min(deadline, time.monotonic()+300), launched.append)
        if len(launched) != 1:
            raise RuntimeError("expected a single VM launch")
        evidence = state / f"probe-{number}"
        evidence.mkdir(mode=0o700)
        checked = coding_host_checks._collect(evidence, reply)
        if checked["result"]["outcome"] != expected or "cases.json" not in checked["files"]:
            raise RuntimeError("probe failed to return the expected evidence")
    with vm.image_fd(image, digest):
        pass
    print("KVM guest qualification passed with a reusable image and fresh offline overlays", flush=True)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="coding-guest-") as temp:
        qualify(Path(temp))
