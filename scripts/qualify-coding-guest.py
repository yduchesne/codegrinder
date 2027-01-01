"""Exercise the installed controller's actual KVM path on a prepared disposable Linux runner."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

from codegrinder import check_artifacts, coding_host_checks, engine, host_check_vm as vm, managed_guest
from codegrinder.config import load_config
from codegrinder.host_check_monitor import QemuMonitor, valid_summary
from codegrinder.probe_authorization import profile_path
from codegrinder.interfaces import WorkflowContext

# Same public, immutable fixture as the real Podman gate. Exercise a short tagged lookup too.
IMAGE = "rustfs/rustfs:1.0.7@sha256:69bd3c4d8d79b74723bfd68c9fbd9085155d4d4b44a5a136d87502f3075cc68c"
PROBE = r'''import errno, json, os, socket, subprocess
from pathlib import Path

def require(condition, message):
    if not condition:
        raise RuntimeError(message)

def podman(*args):
    print("CHECK_" + args[0].upper(), flush=True)
    return subprocess.check_output(["podman", *args], text=True, timeout=45).strip()

require(os.getuid() != 0, "guest must be unprivileged")
require(not os.access(__file__, os.W_OK), "writable source")
require(not Path("unselected").exists(), "unexpected source")
import sys
sys.path.insert(0, "helpers")
import support
require(support.VALUE == 42 and not os.access(support.__file__, os.W_OK), "missing or writable dependency")
require(not Path("helpers/unselected").exists(), "unexpected sibling")
require("GRIND_HOST_CANARY" not in os.environ, "host environment present")
require(set(os.listdir("/sys/class/net")) == {"lo"}, "unexpected network")
require(not Path("/dev/kvm").exists(), "unexpected device")
with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
    status = client.connect_ex("/run/podman/podman.sock")
    require(status in (errno.ENOENT, errno.EACCES), "unexpected socket")
require(podman("info", "--format", "{{.Host.Security.Rootless}}") == "true", "rootful Podman")
marker = Path.home() / ".previous-probe"
require(not marker.exists(), "previous writable layer survived")
marker.write_text("private")
image = Path("probe/image").read_text()
item, = json.loads(podman("image", "inspect", image))
identity = (item.get("Id") or item.get("ID") or "").removeprefix("sha256:")
require(len(identity) == 64 and all(c in "0123456789abcdef" for c in identity), "invalid local image identity")
container = podman("create", "--pull=never", "--network=none", "--cap-drop=all", "--name", "offline-check", identity)
require(len(container) == 64, "invalid rootless container identity")
podman("rm", "-v", container)
require(not podman("ps", "-aq"), "container cleanup")

# Exercise the disk-backed guest home, including flushes, while guest RAM is
# committed. More simultaneous callers than host AIO workers must make progress.
import concurrent.futures, tempfile, threading
print("CHECK_PRESSURE", flush=True)
pressure = bytearray(384 * 1024**2)
pressure[::4096] = b"x" * (len(pressure) // 4096)
workers = 16
barrier = threading.Barrier(workers, timeout=30)
def writer(i):
    data = bytes([i+1]) * (1024**2)
    with tempfile.TemporaryFile(dir=Path.home()) as stream:
        for _ in range(8):
            barrier.wait()
            stream.seek(0)
            require(stream.write(data) == len(data), "incomplete write")
            stream.flush()
            os.fsync(stream.fileno())
            stream.seek(0)
            require(stream.read(len(data)) == data, "readback failed")
    return i
with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
    require(list(pool.map(writer, range(workers))) == list(range(workers)), "missing writer")
require(pressure[::4096].count(120) == len(pressure) // 4096, "memory verification failed")
del pressure
number = int(Path("probe/number").read_text())
code = 1 if number == 1 else 0
result = dict(version=1, outcome="TEST_FAILURE" if code else "PASS", exit_code=code,
              reason_code="EXPECTED_REFUSAL" if code else "PROBE_PASS")
folder = Path(os.environ["CODEGRINDER_CHECK_ARTIFACT_DIR"])
(folder / "result.json").write_text(json.dumps(result))
(folder / "cases.json").write_text(json.dumps({"cases":[{"id":"cleanup","status":"PASS"}]}))
raise SystemExit(code)
'''


def report_failure(evidence: Path, exit_code: int) -> None:
    # Treat even the synthetic probe output as untrusted. Report fixed categories only.
    def read(name: str) -> bytes:
        path = evidence / name
        return path.read_bytes()[:32768] if path.is_file() else b""

    stages = read("stdout").splitlines()
    stderr = read("stderr")
    facts = [name for name in ("INFO", "IMAGE", "CREATE", "RM", "PS", "PRESSURE") if b"CHECK_" + name.encode() in stages]
    causes = {
        b"guest must be unprivileged": "guest-user", b"writable source": "source",
        b"unexpected source": "selection", b"host environment present": "environment",
        b"unexpected network": "network", b"unexpected device": "device", b"unexpected socket": "socket",
        b"rootful Podman": "rootless", b"previous writable layer survived": "overlay",
        b"invalid local image identity": "image-id", b"invalid rootless container identity": "container-id",
        b"container cleanup": "cleanup", b"Permission denied": "access", b"permission denied": "access",
        b"read-only": "readonly", b"CalledProcessError": "podman-exit", b"TimeoutExpired": "deadline",
        b"not found": "absent", b"No such file": "missing-file", b"invalid reference": "reference",
        b"operation not permitted": "denied", b"cannot clone": "user-namespace",
        b"OCI runtime": "oci", b"cgroup": "cgroup", b"overlay": "overlayfs",
    }
    status = check_artifacts.result(evidence, exit_code)["status"]
    hints = [value for token, value in causes.items() if token in stderr]
    print(f"Probe exit={exit_code} result={status} stages={facts} observations={hints}", flush=True)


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
    (repo / "helpers").mkdir()
    (repo / "helpers/support.py").write_text("VALUE = 42")
    (repo / "helpers/unselected").write_text("excluded")
    config = repo / "grind.toml"
    config.write_text('[coding.host_checks]\nadditional_sources = ["helpers/support.py"]\n')
    extra = load_config(config).coding_host_additional_sources
    (source / "main.py").write_text(PROBE)
    (source / "image").write_text(IMAGE)
    (source / "pin.toml").write_text(f'image = "{IMAGE}"')
    roadmap = repo / "roadmap.md"
    sample = Path(__file__).resolve().parents[1] / "examples/roadmap.v2.md"
    command = "python3 probe/main.py"
    checks = f"host-only: {command}\n- host-only: bash native/verify.sh\n\n### Coding Host Checks\n- {command}"
    roadmap.write_text(sample.read_text().replace("REPLACE_WITH_REAL_TEST_COMMAND", checks))
    os.environ["XDG_STATE_HOME"] = str(folder / "operator")
    grind = str(Path(sys.executable).with_name("grind"))

    def invoke(*args: str, expected: int = 0) -> str:
        result = subprocess.run([grind, *args], cwd=repo, stdin=subprocess.DEVNULL,
                                timeout=45, capture_output=True, text=True)
        if result.returncode != expected or "Approve?" in result.stderr:
            raise RuntimeError(f"Unexpected CLI result for {args}: {result.returncode}")
        return result.stdout + result.stderr

    if "HOST_CHECK_AUTHORIZATION_MISSING" not in invoke("run", "--roadmap", "roadmap.md", expected=2):
        raise RuntimeError("Missing setup did not stop workflow preflight")
    invoke("setup", "--coding-host-checks", "--yes", "--no-install")
    profile = profile_path(repo)
    saved = profile.stat()
    invoke("setup", "--coding-host-checks", "--no-install")
    if profile.stat().st_ino != saved.st_ino or profile.stat().st_mtime_ns != saved.st_mtime_ns:
        raise RuntimeError("Setup replaced a healthy resource profile")
    if "AUTHORIZED" not in invoke("explain", "-c", "coding-host-checks"):
        raise RuntimeError("Authorization missing in a fresh process")
    with engine.single_runner(state):
        workflow = engine.DefaultOrchestrator(WorkflowContext(repo, roadmap, state, coding_host_scope=(),
                                                              coding_host_additional_sources=extra),
                                              planner=None, coder=None, reviewer=None)
        workflow.logs.close()
        policy = workflow.coding_policies["PR-001"]
        if policy.preload != (IMAGE,) or policy.checks != ((0, command),) or policy.sources != ("helpers/support.py", "probe"):
            raise RuntimeError("Automatic policy selection changed the probe scope")
    print("Unattended setup, reuse and automatic probe selection passed", flush=True)
    deadline = time.monotonic() + 900
    image, digest = managed_guest.ensure(policy.preload, time.monotonic() + 600, repo=repo, state_dir=state)
    cold = image.stat()
    for number, expected in enumerate(("TEST_FAILURE", "PASS"), 1):
        print(f"KVM probe {number} expects {expected}", flush=True)
        if number == 2:
            warm = managed_guest.ensure(policy.preload, deadline, repo=repo, state_dir=state)
            if warm != (image, digest) or image.stat().st_ino != cold.st_ino:
                raise RuntimeError("guest cache was not reused")
        (source / "number").write_text(str(number))
        snapshot = vm.snapshot(repo, policy.sources, extra)
        launched: list[int] = []
        monitor = QemuMonitor()
        reply = vm.execute(image, digest, snapshot, policy.checks[0][1],
                           min(deadline, time.monotonic()+300), launched.append, monitor=monitor)
        report = monitor.summary()
        print(f"QEMU pressure test {number} {report}", flush=True)
        if (not valid_summary(report, failed=False) or not report["threads_peak"]
                or not report["rss_peak_kib"] or not report["vm_peak_kib"]
                or report["vm_peak_kib"] > report["address_space_kib"] - 128 * 1024):
            raise RuntimeError("Missing QEMU resource measurements or less than 128 MiB of headroom")
        if len(launched) != 1:
            raise RuntimeError("expected a single VM launch")
        evidence = state / f"probe-{number}"
        evidence.mkdir(mode=0o700)
        try:
            checked = coding_host_checks._collect(evidence, reply)
        except vm.CheckRefused:
            report_failure(evidence, reply["exit_code"])
            raise
        if checked["result"]["outcome"] != expected or "cases.json" not in checked["files"]:
            raise RuntimeError("probe failed to return the expected evidence")
    with vm.image_fd(image, digest):
        pass
    invoke("setup", "--revoke-coding-host-checks")
    if "HOST_CHECK_AUTHORIZATION_MISSING" not in invoke("run", "--roadmap", "roadmap.md", expected=2):
        raise RuntimeError("Revocation failed")
    print("KVM guest qualification passed with a reusable image and fresh offline overlays", flush=True)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="coding-guest-") as temp:
        qualify(Path(temp))
