"""Local, offline checks for host admission, authentication and guest provisioning."""
import base64
from dataclasses import replace
import hashlib
import json
import os
import subprocess
import time
from types import SimpleNamespace

import pytest

from codegrinder import cli, coding_host_checks as checks, host_check_builder as builder
from codegrinder import host_check_deps as deps, host_check_proposal as proposal, host_check_vm as vm
from codegrinder import managed_guest as guest

PIN = "project/test:1.0@sha256:" + "a" * 64
EXPANDED = "docker.io/project/test@sha256:" + "a" * 64


@pytest.mark.parametrize("distro,manager,packages", [
    ("ubuntu", "apt-get", ["qemu-system-x86", "qemu-utils", "cloud-image-utils", "gpg", "acl"]),
    ("fedora", "dnf", ["qemu-system-x86", "qemu-img", "xorriso", "gnupg2", "acl"]),
    ("rocky", "dnf", ["qemu-kvm", "qemu-img", "genisoimage", "gnupg2", "acl"]),
    ("centos", "yum", ["qemu-kvm", "qemu-img", "genisoimage", "gnupg2", "acl"]),
    ("sles", "zypper", ["qemu-x86", "qemu-tools", "xorriso", "gpg2", "acl"]),
    ("arch", "pacman", ["qemu-system-x86", "qemu-img", "libisoburn", "gnupg", "acl"]),
])
def test_fixed_package_commands(monkeypatch, distro, manager, packages):
    monkeypatch.setattr(deps.platform, "freedesktop_os_release", lambda: {"ID": distro})
    monkeypatch.setattr(deps, "executable", lambda path: path == "/usr/bin/" + manager)
    plan = deps.install_plan(list(deps.TOOLS))
    assert plan[-1][-5:] == packages
    assert plan[-1][0] == "/usr/bin/" + manager
    assert len(plan) == (2 if manager == "apt-get" else 1)
    assert deps.install_plan(["convert"])[-1][-1] == packages[1]
    assert deps.install_plan([]) == []
    monkeypatch.setattr(deps, "executable", lambda path: False)
    with pytest.raises(vm.CheckRefused, match="PACKAGE_MANAGER"):
        deps.install_plan(["seed"])


@pytest.fixture
def host(monkeypatch):
    # Never invoke a package manager, a VM or sudo on the test host.
    available = set()
    monkeypatch.setattr(deps, "_membership", lambda: None)
    monkeypatch.setattr(deps, "_device", lambda: "device" in available)
    monkeypatch.setattr(deps, "tool", lambda role: deps.TOOLS[role][0] if role in available else None)
    monkeypatch.setattr(deps.platform, "freedesktop_os_release", lambda: {"ID": "ubuntu"})
    monkeypatch.setattr(deps, "executable", lambda path: path in ("/usr/bin/sudo", "/usr/bin/apt-get"))
    monkeypatch.setattr(vm, "preflight", lambda: None)
    monkeypatch.setattr(deps, "_admin", lambda *a, **kw: pytest.fail("unexpected administrator request"))
    return available


def test_only_missing_roles_and_idempotence(host, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "_repo_root", lambda: tmp_path / "repo")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    host.update({"runtime", "verify"})
    calls = []

    def admin(args, deadline, *, interactive):
        calls.append((args, interactive))
        if "install" in args:
            host.update({"seed", "convert", "acl"})
        if args[0].endswith("setfacl"):
            host.add("device")

    monkeypatch.setattr(deps, "_admin", admin)
    with pytest.raises(vm.CheckRefused, match="KVM_ACCESS_UNAVAILABLE"):
        deps.plan(no_install=True)
    assert calls == []
    assert cli.main(["setup", "--coding-host-check", "--yes"]) == 0
    assert len(calls) == 3 and all(not flag for _, flag in calls)
    assert calls[1][0][5:] == ["qemu-utils", "cloud-image-utils", "acl"]
    assert calls[2][0] == ["/usr/bin/setfacl", "-n", "-m", f"u:{os.getuid()}:rw", "/dev/kvm"]
    assert cli.main(["setup", "--coding-host-check"]) == 0
    deps.validate(deps.HOST_TOOLS)
    assert len(calls) == 3


@pytest.mark.parametrize("interactive,tty,authorized", [
    (False, True, False), (False, False, False), (False, True, True),
    (True, True, True), (True, True, False), (True, False, False),
])
def test_only_setup_can_authenticate(monkeypatch, capsys, interactive, tty, authorized):
    monkeypatch.setattr(deps.sys.stdin, "isatty", lambda: tty)
    monkeypatch.setattr(deps.sys.stderr, "isatty", lambda: tty)
    monkeypatch.setenv("SUDO_ASKPASS", "never")
    commands = []
    argv = ["/usr/bin/apt-get", "update"]

    def execute(command, **kw):
        commands.append(command)
        assert kw["cwd"] == "/" and kw["stdin"] == subprocess.DEVNULL
        assert set(kw["env"]) == {"PATH", "LANG", "HOME"}
        if "-n" in command:
            return subprocess.CompletedProcess(command, 0 if authorized else 1, stderr=b"sudo: a password is required\n")
        assert interactive and tty
        assert "sudo may request authentication now" in capsys.readouterr().err
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, "run", execute)
    if authorized or (interactive and tty):
        deps._admin(argv, time.monotonic()+20, interactive=interactive)
    else:
        with pytest.raises(vm.CheckRefused, match="grind setup --coding-host-check"):
            deps._admin(argv, time.monotonic()+20, interactive=interactive)
    flags = [] if interactive and tty else ["-n"]
    assert commands == [["/usr/bin/sudo", *flags, "--", *argv]]


def test_package_failure_is_never_retried(monkeypatch):
    calls = []

    def fail(args, **kw):
        calls.append(args)
        return subprocess.CompletedProcess(args, 100, stderr=b"package not found")

    monkeypatch.setattr(subprocess, "run", fail)
    with pytest.raises(vm.CheckRefused, match="HOST_INSTALL_FAILED"):
        deps._admin(["/usr/bin/apt-get", "update"], time.monotonic()+60, interactive=True)
    assert len(calls) == 1


def test_explain_warning_and_ready_are_read_only(host, tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "_repo_root", lambda: None)
    monkeypatch.setattr(deps, "install_plan", lambda *a: pytest.fail("package manager in explain"))
    monkeypatch.setattr(deps, "confirm", lambda *a: pytest.fail("unexpected prompt"))
    host.update({"runtime", "seed"})
    args = ["explain", "-c", "coding-host-check"]
    assert cli.main(args) == 0
    output = capsys.readouterr().out
    assert "WARNING" in output and "grind setup --coding-host-check" in output
    assert "qemu-img  MISSING" in output and "MISSING read/write access" in output
    host.update((*deps.HOST_TOOLS, "device"))
    assert cli.main([*args, "-d"]) == 0
    output = capsys.readouterr().out
    assert "READY for managed guest" in output and "WARNING" not in output
    assert "/usr/bin/qemu-img" in output
    assert not list(tmp_path.iterdir())
    monkeypatch.setattr(deps, "_device", lambda: (_ for _ in ()).throw(vm.CheckRefused("HOST_CHECK_KVM_DEVICE_MISSING")))
    assert cli.main(["explain", "--all"]) == 0
    assert "HOST_CHECK_KVM_DEVICE_MISSING" in capsys.readouterr().out


def test_workflow_startup_never_prompts_even_when_terminal_available(host, monkeypatch):
    host.update(("runtime", "device"))
    calls = []

    def admin(argv, deadline, *, interactive):
        assert interactive is False
        calls.append(argv)
        host.add("convert")

    monkeypatch.setattr(deps, "_admin", admin)
    with pytest.raises(vm.CheckRefused, match="qemu-img"):
        deps.validate(("runtime", "convert"))
    assert not calls


@pytest.fixture
def cache(tmp_path, monkeypatch, host):
    monkeypatch.setenv("HOME", str(tmp_path))
    host.update((*deps.HOST_TOOLS, "device"))
    monkeypatch.setattr(guest, "_download", lambda *a: pytest.fail("unexpected network"))
    monkeypatch.setattr(builder, "build", lambda *a, **kw: pytest.fail("unexpected build"))
    return {"repo": tmp_path / "repo", "state_dir": tmp_path / "state"}


def write_image(path, data):
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_bytes(data)
    path.chmod(0o400)
    return hashlib.sha256(data).hexdigest()


def test_cold_host_then_warm_guest(cache, tmp_path, monkeypatch, host):
    builds = []
    downloads = []
    deadline = time.monotonic()+60
    base = b"verified base"

    def download(server, url, dest, *args):
        downloads.append((server, url))
        dest.write_bytes(base)

    def build(path, digest, target, images, **kw):
        assert path.read_bytes() == base and digest == builder.sha256(path)
        assert kw["managed"] and kw["deadline"] <= deadline
        builds.append(images)
        return write_image(target, b"offline tested guest")

    monkeypatch.setattr(guest, "_signed_digest", lambda *a: hashlib.sha256(base).hexdigest())
    monkeypatch.setattr(guest, "_download", download)
    monkeypatch.setattr(builder, "build", build)
    guest.startup((PIN,), **cache)
    assert builds == downloads == []
    disk, digest = guest.ensure((PIN,), deadline, **cache)
    assert digest == builder.sha256(disk)
    assert builds == [(PIN,)] and downloads == [("cloud-images.ubuntu.com", guest.RELEASE + guest.BASE_NAME)]
    host.difference_update(("convert", "seed", "verify"))
    guest.startup((PIN,), **cache)
    assert guest.ensure((PIN,), deadline, **cache) == (disk, digest)
    with pytest.raises(guest.SetupError, match="PREREQUISITE_CHANGED"):
        guest.ensure((), deadline, **cache)
    host.update(("convert", "seed"))
    guest.startup((), **cache)
    assert guest.ensure((), deadline, **cache)[0] != disk
    assert len(downloads) == 1 and builds == [(PIN,), ()]
    disk.chmod(0o600)
    write_image(disk, b"tamper")
    with pytest.raises(vm.CheckRefused, match="IMAGE_UNTRUSTED"):
        guest.startup((PIN,), **cache)


def test_import_authenticated_local_base_and_atomic_build_failure(cache, tmp_path, monkeypatch, host):
    host.remove("verify")
    path = tmp_path / ".cache/codegrinder/noble" / guest.BASE_NAME
    monkeypatch.setattr(guest, "KNOWN_BASE", write_image(path, b"previous download"))
    guest.startup((), **cache)

    def fail(base, sha, target, images, **kwargs):
        assert sha == guest.KNOWN_BASE
        write_image(target, b"unfinished")
        raise ValueError("bad smoke test")

    monkeypatch.setattr(builder, "build", fail)
    with pytest.raises(guest.SetupError, match="PROVISIONING_FAILED"):
        guest.ensure((), time.monotonic()+20, **cache)
    assert not (path.parent.parent / "managed-guests" / guest.recipe(())).exists()


@pytest.mark.parametrize("case", ["good", "wrong_key", "missing", "duplicate"])
def test_pinned_signer_and_exact_manifest_entry(tmp_path, host, monkeypatch, case):
    host.add("verify")
    digest = "b" * 64

    def download(server, url, dest, *args):
        count = {"duplicate": 2, "missing": 0}.get(case, 1)
        dest.write_text((digest + " *" + guest.BASE_NAME + "\n") * count)

    def verify(cmd, **kwargs):
        assert kwargs["check"] and "--no-options" in cmd and "--no-auto-key-retrieve" in cmd
        status = "[GNUPG:] VALIDSIG " + ("0" * 40 if case == "wrong_key" else guest.SIGNER) + " 2026"
        return subprocess.CompletedProcess(cmd, 0, stdout=status.encode())

    monkeypatch.setattr(guest, "_download", download)
    monkeypatch.setattr(subprocess, "run", verify)
    if case == "good":
        assert guest._signed_digest(tmp_path, time.monotonic()+60) == digest
    else:
        with pytest.raises(vm.CheckRefused, match="SIGNER_MISMATCH|MANIFEST_INVALID"):
            guest._signed_digest(tmp_path, time.monotonic()+60)


def test_automatic_policy_respects_literal_pins(tmp_path, monkeypatch):
    path = tmp_path / "policy.toml"
    raw = f'''pr_id = "PR-001"
guest = "managed"
preload = ["{PIN}"]
sources = ["tests/probe"]
[[checks]]
index = 1
command = "python3 tests/probe/main.py"
repeatable = true
'''
    def load(data):
        path.write_text(data)
        return checks.load_policy(path, tmp_path / "repo", tmp_path / "state")

    p = load(raw)
    assert p.managed and not p.allow_install and p.preload == (PIN,)
    assert load("allow_install = true\n"+raw) == replace(p, allow_install=True)
    for bad in ('allow_install = "yes"\n'+raw, 'image = "/tmp/file"\n'+raw, raw.replace(PIN, "project/test:latest")):
        with pytest.raises(vm.CheckRefused):
            load(bad)

    source = b'PIN = (\n "project/test:1.0@"\n "sha256:' + b"a"*64 + b'"\n)'
    def snapshot(content):
        return json.dumps([["tests/probe/pins.py", False, base64.b64encode(content).decode()]]).encode()

    (tmp_path / "tests/probe").mkdir(parents=True)
    monkeypatch.setattr(vm, "snapshot", lambda *a: snapshot(source))
    pr = {"id": p.pr_id, "checks": ["true", "host-only: " + p.checks[0][1]], "coding_host_checks": [p.checks[0][1]]}
    orch = SimpleNamespace(repo=tmp_path, wt=lambda pid: tmp_path, _fixture_requirements=lambda pid: [],
                           context=SimpleNamespace(coding_host_additional_sources=()))
    monkeypatch.setattr(deps, "confirm", lambda msg: pytest.fail("workflow must never prompt"))
    assert proposal.propose(orch, dict(pr, checks=["true"])) is None
    assert proposal.propose(orch, pr) == p
    with pytest.raises(vm.CheckRefused, match="REGISTRY_UNSUPPORTED"):
        proposal._pins(snapshot(("localhost.example/" + PIN).encode()))


@pytest.mark.parametrize("outcome", ["ready", "missing", "wrong_device", "denied", "wrong_api", "missing_extension"])
def test_readiness_queries_kvm_without_creating_a_vm(monkeypatch, outcome):
    import stat
    from pathlib import Path

    device = SimpleNamespace(st_mode=stat.S_IFCHR, st_rdev=os.makedev(10, 232))
    if outcome == "wrong_device":
        device.st_mode = stat.S_IFREG

    def inspect(path):
        assert path == Path("/dev/kvm")
        if outcome == "missing":
            raise FileNotFoundError
        return device

    calls = []

    def ioctl(fd, request, *args):
        calls.append((fd, request, *args))
        if request == 0xAE03:
            return 0 if outcome == "missing_extension" else 1
        return 11 if outcome == "wrong_api" else 12

    with monkeypatch.context() as patch:
        patch.setattr(deps.platform, "machine", lambda: "x86_64")
        patch.setattr(os, "geteuid", lambda: 1000)
        patch.setattr(Path, "lstat", inspect)
        patch.setattr(os, "access", lambda *a: outcome != "denied")
        patch.setattr(os, "open", lambda *a: 1234)
        patch.setattr(os, "fstat", lambda fd: device)
        patch.setattr(os, "close", lambda fd: calls.append(fd))
        patch.setattr(deps.fcntl, "ioctl", ioctl)
        patch.setattr(deps, "tool", lambda role: deps.TOOLS[role][0])
        output = "\n".join(deps.readiness(details=True))
    assert ("WARNING" in output) == (outcome != "ready")
    if outcome in ("ready", "missing_extension"):
        assert calls == [(1234, 0xAE00), (1234, 0xAE03, 3), 1234]
    elif outcome == "wrong_api":
        assert calls == [(1234, 0xAE00), 1234]
    else:
        assert not calls


@pytest.mark.parametrize("tool,stage", [("cloud-localds", "ok"), ("xorriso", "ok"), ("mkisofs", "bootstrap"),
                                       ("genisoimage", "no_result"), ("xorriso", "bad_result")])
def test_offline_smoke_is_required_before_publish(monkeypatch, tmp_path, tool, stage):
    base = tmp_path / "base"
    expected = write_image(base, b"trusted")
    output = tmp_path / "guest"
    monkeypatch.setattr(vm, "preflight", lambda: None)
    monkeypatch.setattr(vm, "qemu", lambda: vm.QEMU_PATHS[0])
    monkeypatch.setattr(deps, "tool", lambda role: "/usr/bin/" + tool)
    commands = []

    def run(args, cwd, **kw):
        commands.append(args)
        assert kw["timeout"] > 0 and kw["check"]
        if len(commands) == 1:
            assert args[0] == "/usr/bin/" + tool
            if tool != "cloud-localds":
                assert "cidata" in args and (cwd / "meta-data").is_file()
            seed = json.loads((cwd / "user-data").read_text().split("\n", 1)[1])
            assert seed["runcmd"] == [["/usr/local/lib/grind-setup", EXPANDED]]
        if "convert" in args:
            (cwd / "guest.raw").write_bytes(b"private guest")
        if "-nic" in args:
            assert "user,model=virtio-net-pci" in args
            assert "type=1,serial=ds=nocloud" in args
            assert [item for item in args if "bootindex=" in item] == [
                "virtio-blk-pci,drive=base,serial=grind-base,bootindex=1"]
            assert args.index("file=guest.raw,format=raw,if=none,id=base") < args.index(
                "file=ready.raw,format=raw,if=none,id=ready")
            assert "-boot" not in args
            assert "file=seed.img,format=raw,media=cdrom,readonly=on" in args
            assert "vmx=off" in vm.CPU and "svm=off" in vm.CPU
            assert args[args.index("-cpu")+1] == vm.CPU
            assert set(kw["env"]) == {"PATH", "HOME", "TMPDIR"}
            assert kw["start_new_session"] and kw["stdin"] == subprocess.DEVNULL
            if stage != "bootstrap":
                (cwd / "ready.raw").write_bytes(b"READY")

    def smoke(image, digest, source, cmd, deadline, started):
        assert not output.exists() and digest == builder.sha256(image)
        assert cmd == "python3 smoke.py" and deadline > time.monotonic()
        script, pins = json.loads(source)
        assert base64.b64decode(script[2]) == builder.SMOKE
        assert json.loads(base64.b64decode(pins[2])) == [[PIN, EXPANDED]]
        result = dict(version=1, outcome="FAIL" if stage == "bad_result" else "PASS", exit_code=0, reason_code="SMOKE_PASS")
        files = {} if stage == "no_result" else {"result.json": base64.b64encode(json.dumps(result).encode())}
        return {"files": files, "exit_code": 0}

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(vm, "execute", smoke)
    if stage == "ok":
        assert builder.build(base, expected, output, [PIN], managed=True) == builder.sha256(output)
        assert output.stat().st_mode & 0o222 == 0
    else:
        with pytest.raises(vm.CheckRefused, match="GUEST_BOOTSTRAP|GUEST_SMOKE"):
            builder.build(base, expected, output, [PIN], managed=True)
        assert not output.exists()
    assert len(commands) == 4


def test_expired_setup_never_installs_or_builds(cache):
    with pytest.raises(guest.SetupError, match="SETUP_TIMEOUT"):
        guest.ensure((), time.monotonic()-1, **cache)


def test_documented_commands():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    doc = (root / "docs/CODING_HOST_CHECKS.md").read_text()
    assert "grind setup --coding-host-checks --yes --no-install" in doc
    assert "grind run --conf out/grind.toml --skip-coding-host-checks" in doc
    for name in ("INSTALLATION", "GETTING_STARTED", "TROUBLESHOOTING", "DIAGNOSTICS", "CONFIGURATION"):
        text = (root / f"docs/{name}.md").read_text()
        assert "grind setup --coding-host-check" in text and "grind explain -c coding-host-check" in text


def test_boot_diagnostics_are_bounded_and_do_not_echo_serial_data(tmp_path, capsys):
    (tmp_path / "firmware.log").write_bytes(b"SeaBIOS\nBooting from Hard Disk\nprivate-firmware")
    log = tmp_path / "provision.log"
    log.write_bytes(b"Kernel panic" + b"x" * 300000 + b"GRIND_BOOT_PULL\nprivate-content\n")
    builder._boot_status(tmp_path)
    message = capsys.readouterr().err
    assert "firmware,disk" in message and "private-firmware" not in message
    assert "pull" in message and "262144" in message
    assert "private-content" not in message and "panic" not in message


def test_guest_refuses_a_system_socket_before_running_unprivileged_code(tmp_path, monkeypatch):
    from pathlib import Path
    from codegrinder import host_check_guest

    assert "systemctl mask podman.socket podman.service" in builder.BOOTSTRAP
    target = tmp_path / "podman.sock"
    host_check_guest.require_no_system_socket(target)
    target.touch()  # Any existing entry at the system socket path is forbidden.
    with pytest.raises(ValueError, match="unexpected system Podman socket"):
        host_check_guest.require_no_system_socket(target)
    target.unlink()
    target.symlink_to(tmp_path / "missing")
    with pytest.raises(ValueError, match="unexpected system Podman socket"):
        host_check_guest.require_no_system_socket(target)

    def denied(path):
        raise PermissionError
    with monkeypatch.context() as patch:
        patch.setattr(Path, "lstat", denied)
        with pytest.raises(PermissionError):
            host_check_guest.require_no_system_socket(target)


def test_apt_install_uses_sudo_assignments_before_the_command(monkeypatch):
    def execute(cmd, **kwargs):
        assert cmd == ["/usr/bin/sudo", "-n", "DEBIAN_FRONTEND=noninteractive", "NEEDRESTART_MODE=a",
                       "/usr/bin/apt-get", "install", "-y", "qemu-utils"]
        assert kwargs["start_new_session"] and kwargs["stdin"] == subprocess.DEVNULL
        return subprocess.CompletedProcess(cmd, 0)
    monkeypatch.setattr(subprocess, "run", execute)
    deps._admin(["/usr/bin/apt-get", "install", "-y", "qemu-utils"], time.monotonic()+30, interactive=False)


def test_only_the_calling_account_can_join_the_device_group(monkeypatch):
    from pathlib import Path

    monkeypatch.setattr(Path, "lstat", lambda p: SimpleNamespace(st_mode=0o660, st_gid=54))
    monkeypatch.setattr(deps.grp, "getgrnam", lambda name: SimpleNamespace(gr_gid=54))
    monkeypatch.setattr(deps.pwd, "getpwuid", lambda uid: SimpleNamespace(pw_name="operator", pw_gid=21))
    monkeypatch.setattr(deps, "executable", lambda path: True)
    monkeypatch.setattr(os, "getgrouplist", lambda name, gid: [21])
    assert deps._membership() == ["/usr/sbin/usermod", "-aG", "kvm", "--", "operator"]
    monkeypatch.setattr(os, "getgrouplist", lambda name, gid: [21, 54])
    assert deps._membership() is None
