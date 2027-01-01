"""Development feedback is bounded, isolated and cannot satisfy independent VERIFY."""
from __future__ import annotations

import base64
from copy import deepcopy
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import subprocess
import sys

import pytest

from codegrinder import coding_host_checks as checks, engine, host_check_vm as vm, managed_guest
from test_roadmap_suspension import PID, blocked_prerequisite, good_events, Workflow


@pytest.fixture
def workflow(tmp_path, monkeypatch):
    case = Workflow(tmp_path, monkeypatch)
    yield case
    for worker in case.workers:
        worker.logs.close()


def reply(outcome="PASS", code=0, cleanup="PASS"):
    result = dict(version=1, outcome=outcome, exit_code=code, reason_code="SUCCESS" if not code else "MISSING_MOUNT_SPEC")
    cases = {"cases": [{"id": "cleanup", "status": cleanup}]}
    return {"exit_code": code, "files": {
        "result.json": base64.b64encode(json.dumps(result).encode()).decode(),
        "cases.json": base64.b64encode(json.dumps(cases).encode()).decode(),
        "stderr": base64.b64encode(b"do not inject this string into prompts").decode(),
    }}


def policy(tmp_path, command, index=8, pid="FIX-B"):
    disk = tmp_path / "base.raw"
    disk.write_bytes(b"trusted")
    disk.chmod(0o400)
    path = tmp_path / "policy.toml"
    path.write_text(f"""
pr_id = "{pid}"
image = "{disk}"
image_sha256 = "{hashlib.sha256(disk.read_bytes()).hexdigest()}"
sources = ["src"]
[[checks]]
index = {index}
command = "{command}"
repeatable = true
""")
    return checks.load_policy(path, tmp_path / "repo", tmp_path / "state")


def guest_started(started):
    with subprocess.Popen([sys.executable, "-c", "import time;time.sleep(.1)"], start_new_session=True) as child:
        started(child.pid)


def _parked_fixup(workflow, monkeypatch, *, opt_in=True):
    """Reach REPLAN after the last host gate fails with the original PR suspended."""
    probe = "python3 tests/fixture/qualify_storage.py --runtime podman"
    extra = "".join(f"- true {i}\n" for i in range(1, 8)) + f"- host-only: {probe}\n\n### Coding Host Checks\n- {probe}"
    if not opt_in:
        extra = extra.split("### Coding Host Checks")[0].rstrip()
    before = blocked_prerequisite(workflow, extra_checks=extra)
    parked = deepcopy(before.entry(PID))
    original = engine.run
    gates = []

    def verify(args, cwd, **kwargs):
        if args[:2] == ["bash", "-lc"] and kwargs.get("output_base"):
            gates.append(kwargs["output_base"].name)
            if args[-1] == probe:
                args = ["bash", "-c", """umask 077
echo '{"version":1,"outcome":"TEST_FAILURE","exit_code":1,"reason_code":"MISSING_MOUNT_SPEC"}' > "$CODEGRINDER_CHECK_ARTIFACT_DIR/result.json"
exit 1""" if len(gates) == 9 else "true"]
        return original(args, cwd, **kwargs)

    monkeypatch.setattr(engine, "run", verify)
    prior = workflow.worker(resume="FIX-B")
    advance = prior.advance

    def pause(pr):
        if prior.entry("FIX-B")["stage"] == "REPLAN":
            raise KeyboardInterrupt
        return advance(pr)

    monkeypatch.setattr(prior, "advance", pause)
    with engine.single_runner(prior.state_dir), pytest.raises(KeyboardInterrupt):
        prior.resume(pr_id="FIX-B")
    entry = prior.entry("FIX-B")
    assert entry["stage"] == "REPLAN"
    return prior, parked, probe, gates


@pytest.mark.parametrize("managed,cleanup", [(False, False), (True, False), (True, True)])
def test_upgrade_parked_pr_during_existing_correction_cycle(workflow, tmp_path, monkeypatch, managed, cleanup):
    prior, parked, probe, gates = _parked_fixup(workflow, monkeypatch)
    entry = prior.entry("FIX-B")
    saved = prior._attempt_path("FIX-B", entry["execution"]["id"])
    original_audit = saved.read_bytes()
    prior_counts = entry["step_attempt_counts"]["code"]
    pinned_roadmap = workflow.roadmap.read_bytes()
    guest_calls = []
    tasks = []

    def launch(image, digest, source, command, deadline, started, *, monitor):
        assert command == probe
        assert json.loads(source)[-1][0] == "src/FIX-B"
        guest_calls.append(source)
        guest_started(started)
        if cleanup and len(guest_calls) == 1:
            return cleanup_failure()
        return reply("TEST_FAILURE", 1) if len(guest_calls) == 1 else reply()

    monkeypatch.setattr(vm, "preflight", lambda: None)
    monkeypatch.setattr(vm, "execute", launch)
    configured = policy(tmp_path, probe)
    preparation = []
    if managed:
        def prepare(*args, **kwargs):
            preparation.append(("guest", len(tasks)))
            return Path(tmp_path / "base.raw"), hashlib.sha256(b"trusted").hexdigest()

        monkeypatch.setattr(managed_guest, "startup", lambda *a, **kw: preparation.append(("host", len(tasks))))
        monkeypatch.setattr(managed_guest, "ensure", prepare)
        configured = replace(configured, image="", image_sha256="", managed=True, allow_install=True)
    workflow.context = replace(workflow.context, coding_host_checks=configured)
    worker = workflow.worker()
    execute = workflow.coder.execute

    def turn(task):
        assert task.pr_id == "FIX-B" and task.phase == "fixup"
        tasks.append(task)
        events = good_events(workflow.coder.model, workflow.coder.provider)
        if len(tasks) <= 2:
            events = events.replace(b"Sensitive final content", b"CODEGRINDER_HOST_CHECK 8")
        workflow.script_agent(events, f"change {len(tasks)}\n" if len(tasks) <= 2 else "")
        workflow.script.write_text(workflow.script.read_text().replace("src/file.py", "src/FIX-B"))
        return execute(task)

    monkeypatch.setattr(type(workflow.coder), "execute", lambda self, task: turn(task))
    with engine.single_runner(worker.state_dir):
        assert worker.run(pr_id="FIX-B") == 0
    assert preparation == ([("host", 0), ("guest", 1)] if managed else [])
    assert worker.entry(PID) == parked
    assert workflow.roadmap.read_bytes() == pinned_roadmap and saved.read_bytes() == original_audit
    assert worker.entry("FIX-B")["step_attempt_counts"]["code"] == prior_counts + 1
    assert len(tasks) == 3 and len({task.attempt_id for task in tasks}) == 1
    if cleanup:
        assert "MALFORMED_MOUNTINFO" in tasks[1].prompt and "RUNTIME_TIMEOUT" in tasks[1].prompt
        assert "private_text" not in tasks[1].prompt
    else:
        assert "MISSING_MOUNT_SPEC" in tasks[1].prompt
    assert "PASS" in tasks[2].prompt
    assert all("do not inject" not in task.prompt for task in tasks)
    assert len(set(guest_calls)) == 2
    assert gates == [f"check-{n}" for n in range(9)] * 2
    audit = json.loads(worker._attempt_path("FIX-B", tasks[0].attempt_id).read_bytes())
    assert audit["status"] == "SUCCEEDED" and len(audit["development_checks"]) == 2
    checks.validate_recovery(worker.artifact("FIX-B"), audit, audit)
    assert Path(audit["result"]["final_report_path"]).read_text().strip() == "Sensitive final content"


@pytest.mark.parametrize("value", ["CODEGRINDER_HOST_CHECK 8 --verbose", "CODEGRINDER_HOST_CHECK 08",
                                  "CODEGRINDER_HOST_CHECK -1", "CODEGRINDER_HOST_CHECK 1\nmore",
                                  "CODEGRINDER_HOST_CHECK 0\nCODEGRINDER_HOST_CHECK 1"])
def test_only_one_unadorned_index(value):
    assert checks._request("final report") is None
    assert checks._request("CODEGRINDER_HOST_CHECK 0\n") == 0
    with pytest.raises(vm.CheckRefused, match="REQUEST_INVALID"):
        checks._request(value)


@pytest.mark.parametrize("old,new", [
    ("true", "false"), ("index = 8", "index = true"), ("index = 8", "index = -1"),
    ('"src"', '"../src"'), ('"src"', '".git/config"'), ("repeatable", "override"),
    ("[[checks]]", "max_requests = 9\n[[checks]]"), ("[[checks]]", "timeout_seconds = 0\n[[checks]]"),
    ("[[checks]]", "total_seconds = 3600\n[[checks]]"),
])
def test_strict_external_policy(tmp_path, old, new):
    value = policy(tmp_path, "probe")
    path = tmp_path / "policy.toml"
    path.write_text(path.read_text().replace(old, new))
    with pytest.raises(vm.CheckRefused):
        checks.load_policy(path, tmp_path / "repo", tmp_path / "state")
    with pytest.raises(vm.CheckRefused, match="POLICY_UNSAFE"):
        checks.load_policy(path, tmp_path, tmp_path / "state")
    with pytest.raises(vm.CheckRefused):
        value.validate({"id": "FIX-B", "checks": ["probe"] * 9})


@pytest.mark.parametrize("problem", ["wrong_pr", "scope", "command", "index", "fixtures", "duplicate", "unlisted"])
def test_exact_pr_and_declaration(tmp_path, problem):
    p = policy(tmp_path, "probe.py", index=1)
    pr = {"id": "FIX-B", "checks": ["test", "host-only: probe.py"], "coding_host_checks": ["probe.py"]}
    p.validate(pr)
    if problem == "wrong_pr":
        pr["id"] = "FIX-C"
    elif problem == "scope":
        pr["checks"][1] = "probe.py"
    elif problem == "unlisted":
        del pr["coding_host_checks"]
    elif problem == "command":
        pr["checks"][1] += " --option"
    elif problem == "index":
        pr["checks"].reverse()
    elif problem == "fixtures":
        pr["fixtures"] = ["example"]
    else:
        p = replace(p, checks=p.checks * 2)
    with pytest.raises(vm.CheckRefused):
        p.validate(pr)


@pytest.mark.parametrize("problem", ["cleanup", "missing", "unknown_file", "duplicate", "exit", "bool", "signal"])
def test_reject_bad_guest_evidence(tmp_path, problem):
    tmp_path.chmod(0o700)
    folder = tmp_path / "request"
    folder.mkdir(mode=0o700)
    data = reply()
    if problem == "cleanup":
        data = reply("TEST_FAILURE", 1, "FAIL")
    elif problem == "missing":
        del data["files"]["result.json"]
    elif problem == "duplicate":
        data["files"]["result.json"] = base64.b64encode(b'{"version":1,"version":1}').decode()
    elif problem == "unknown_file":
        data["files"]["../../escape"] = ""
    else:
        data["exit_code"] = {"exit": 1, "bool": False, "signal": -9}[problem]
    with pytest.raises(vm.CheckRefused):
        checks._collect(folder, data)


def test_snapshot_includes_only_selected_regular_files(tmp_path):
    engine.git(tmp_path, "init")
    src = tmp_path / "src"
    src.mkdir()
    (tmp_path / ".gitignore").write_text("*.private\n")
    (tmp_path / "other").write_text("outside")
    (src / "ignored.private").write_text("ignored")
    (src / "tracked").write_text("before")
    engine.git(tmp_path, "add", "src")
    (src / "tracked").write_text("edited")
    (src / "new").write_text("new")
    rows = json.loads(vm.snapshot(tmp_path, ("src",)))
    assert {k: base64.b64decode(v) for k, _, v in rows} == {"src/tracked": b"edited", "src/new": b"new"}
    (src / "link").symlink_to(tmp_path / "other")
    with pytest.raises(OSError):
        vm.snapshot(tmp_path, ("src",))
    (src / "link").unlink()
    (src / "link").hardlink_to(tmp_path / "other")
    with pytest.raises(vm.CheckRefused):
        vm.snapshot(tmp_path, ("src",))


def test_image_bound_before_launch(tmp_path):
    p = policy(tmp_path, "probe")
    path = Path(p.image)
    with vm.image_fd(path, p.image_sha256) as image:
        assert image.read() == b"trusted"
    with pytest.raises(vm.CheckRefused):
        vm.image_fd(path, "0" * 64)
    path.chmod(0o600)
    with pytest.raises(vm.CheckRefused):
        vm.image_fd(path, p.image_sha256)


def test_no_command_or_host_environment_crosses_qemu_argv(tmp_path, monkeypatch):
    import os
    import fcntl

    p = policy(tmp_path, "probe")
    monkeypatch.setenv("HOST_SECRET", "inaccessible")
    monkeypatch.setattr(vm, "preflight", lambda: None)
    real = subprocess.Popen

    def boot(args, **kwargs):
        assert [item for item in args if "bootindex=" in item] == [
            "virtio-blk-pci,drive=base,serial=grind-base,bootindex=1"]
        assert args[args.index("-nic")+1] == "none" and "q35,accel=kvm" in args
        assert not any("probe" in arg or "virtfs" in arg or "socket" in arg for arg in args)
        assert set(kwargs["env"]) == {"PATH", "HOME", "TMPDIR"}
        base, request, output = kwargs["pass_fds"]
        assert [fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE for fd in (base, request, output)] == [
            os.O_RDONLY, os.O_RDONLY, os.O_RDWR]
        assert [arg for arg in args if arg.startswith("file=/dev/fdset/")] == [
            "file=/dev/fdset/1,format=raw,if=none,id=base,snapshot=on",
            "file=/dev/fdset/2,format=raw,if=none,id=input,readonly=on",
            "file=/dev/fdset/3,format=raw,if=none,id=output,auto-read-only=off",
        ]
        assert fcntl.fcntl(request, vm.GET_SEALS) & vm.WRITE_SEAL
        assert os.pread(base, 7, 0) == b"trusted"
        size = int.from_bytes(os.pread(request, 8, 0))
        assert json.loads(os.pread(request, size, 8)) == {"command": "probe", "files": []}
        data = json.dumps(reply()).encode()
        os.pwrite(output, len(data).to_bytes(8) + data, 0)
        return real([sys.executable, "-c", "pass"], **kwargs)

    monkeypatch.setattr(subprocess, "Popen", boot)
    children = []
    result = vm.execute(Path(p.image), p.image_sha256, b"[]", "probe", vm.time.monotonic()+10, children.append)
    assert len(children) == 1 and result == reply()


@pytest.mark.parametrize("kind", ["pass", "denied", "verify_only", "exhausted", "environment", "unchanged", "unresolved",
                                  "mutation", "timeout", "scope", "tamper", "setup_error"])
def test_codex_requests_and_stops(workflow, monkeypatch, tmp_path, kind):
    from codegrinder.adapters.codex_coding import CodexCodingAdapter
    from codegrinder import coding_recovery
    from test_codex_coding import successful_stream

    workflow.fail = False
    probe = "python3 src/file.py"
    commands = (f"- test -s src/file.py\n- host-only: {probe}\n- host-only: {probe} --verify"
                f"\n\n### Coding Host Checks\n- {probe}")
    workflow.commit(workflow.original.replace("- test -s src/file.py", commands))
    workflow.coder = CodexCodingAdapter(executable=str(workflow.script))
    p = policy(tmp_path, probe, 1, PID)
    if kind == "setup_error":
        def fail(*args, **kwargs):
            raise managed_guest.SetupError("HOST_CHECK_PREREQUISITE_CHANGED")
        p = replace(p, managed=True, image="", image_sha256="")
        monkeypatch.setattr(managed_guest, "startup", lambda *args, **kw: None)
        monkeypatch.setattr(managed_guest, "ensure", fail)
    if kind == "exhausted":
        p = replace(p, max_requests=1)
    workflow.context = replace(workflow.context, coding_host_checks=p)
    worker = workflow.worker()
    calls = []
    turns = []

    def launch(image, digest, source, command, deadline, started, *, monitor):
        calls.append(command)
        guest_started(started)
        if kind == "timeout":
            raise vm.CheckRefused("HOST_CHECK_TIMEOUT")
        if kind == "mutation":
            (worker.wt(PID) / "src/file.py").write_text("concurrent")
        if kind == "environment":
            return reply("ENVIRONMENT_FAILURE", 2)
        return reply() if kind in ("pass", "tamper") else reply("TEST_FAILURE", 1)

    monkeypatch.setattr(vm, "preflight", lambda: None)
    monkeypatch.setattr(vm, "execute", launch)
    execute = workflow.coder.execute

    def turn(self, task):
        turns.append(task)
        index = {"denied": 0, "verify_only": 2}.get(kind, 1)
        msg = f"CODEGRINDER_HOST_CHECK {index}"
        if len(turns) > 1 and kind != "unchanged":
            msg = "normal handoff"
        if kind == "tamper" and len(turns) > 1:
            (task.artifacts.parent / "request-01/result.json").write_text("{}")
        workflow.script_agent(successful_stream(msg), "pass" if len(turns) == 1 else "")
        if kind == "scope":
            (task.worktree / "forbidden").write_text("outside")
        return execute(task)

    monkeypatch.setattr(CodexCodingAdapter, "execute", turn)
    with engine.single_runner(worker.state_dir):
        result = worker.run(pr_id=PID)
    entry = worker.entry(PID)
    assert calls == ([] if kind in ("denied", "verify_only", "scope", "setup_error") else [probe])
    if kind == "pass":
        assert result == 0 and len(turns) == 2 and entry["stage"] == "DONE"
        return
    assert result == 2 and entry["stage"] == "STOPPED"
    assert not entry.get("coding_results") and not workflow.rows
    if kind == "setup_error":
        assert coding_recovery.candidate(entry)
        assert entry["execution"]["reason_code"] == "CODING_HOST_SETUP_FAILED"
        retry = workflow.worker()
        with engine.single_runner(retry.state_dir):
            coding_recovery.admit(retry, retry.config["prs"][0])
        assert retry.entry(PID)["stage"] == "REPLAN"
    if kind in ("unresolved", "exhausted", "environment", "unchanged", "denied", "verify_only"):
        assert coding_recovery.operator_candidate(entry)
        saved = worker._attempt_path(PID, entry["execution"]["id"]).read_bytes()
        retry = workflow.worker(resume=PID)
        with engine.single_runner(retry.state_dir):
            with pytest.raises(ValueError, match="CORRECTION_REQUIRED"):
                coding_recovery.admit(retry, retry.config["prs"][0])
            coding_recovery.admit(retry, retry.config["prs"][0], correction=b"Review the saved evidence.")
        assert retry.entry(PID)["stage"] == "REPLAN"
        assert worker._attempt_path(PID, entry["execution"]["id"]).read_bytes() == saved
    assert len(turns) <= 2


def test_guest_source_and_provisioning(tmp_path, monkeypatch):
    import os

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    import build_host_check_vm as builder
    import host_check_guest as guest

    image = "docker.io/example/runtime@sha256:" + "a" * 64
    cloud = json.loads(builder.seed([image]).split("\n", 1)[1])
    assert cloud["runcmd"] == [["/usr/local/lib/grind-setup", image]]
    assert "grind-check.service" in builder.BOOTSTRAP
    assert "grind-input" not in builder.BOOTSTRAP
    with pytest.raises(ValueError):
        builder.seed(["example:latest"])
    root = tmp_path / "candidate"
    guest.materialize(root, [["tests/test.py", False, "eA=="], ["tools/run", True, "eQ=="]])
    assert (root / "tests/test.py").read_bytes() == b"x"
    assert (root / "tests/test.py").stat().st_mode & 0o777 == 0o444
    assert (root / "tools/run").stat().st_mode & 0o777 == 0o555
    with pytest.raises(ValueError):
        guest.materialize(tmp_path / "bad", [["../outside", False, "eA=="]])
    fd = os.open(tmp_path, os.O_DIRECTORY | os.O_RDONLY)
    try:
        result = tmp_path / "result.json"
        result.write_bytes(b"{}")
        result.chmod(0o600)
        assert guest.read_artifact(fd, result.name, 3, os.getuid()) == "e30="
        with pytest.raises(ValueError):
            guest.read_artifact(fd, result.name, 1, os.getuid())
        result.chmod(0o644)
        with pytest.raises(ValueError):
            guest.read_artifact(fd, result.name, 3, os.getuid())
        (tmp_path / "cases.json").symlink_to(result)
        with pytest.raises(OSError):
            guest.read_artifact(fd, "cases.json", 3, os.getuid())
    finally:
        os.close(fd)


def test_cli_uses_roadmap_by_default_and_skip_is_invocation_only():
    from codegrinder import cli
    for command in ("run", "resume"):
        assert not cli.parser().parse_args([command]).skip_coding_host_checks
        assert cli.parser().parse_args([command, "--skip-coding-host-checks"]).skip_coding_host_checks
        with pytest.raises(SystemExit):
            cli.parser().parse_args([command, "--coding-host-checks"])


def test_never_replay_pending_or_unproven_guest(tmp_path):
    record = {"id": "PR-001-00000004", "development_checks": [], "development_pending": {"number": 1}}
    with pytest.raises(vm.CheckRefused, match="CLEANUP"):
        checks.validate_recovery(tmp_path, record, record)
    with pytest.raises(vm.CheckRefused, match="JOURNAL"):
        checks.validate_recovery(tmp_path, record, {})
    record.update(development_pending=None, development_vm={"pid": -1})
    with pytest.raises(vm.CheckRefused, match="CLEANUP"):
        checks.validate_recovery(tmp_path, record, record)


def test_deadline_kills_and_reaps_guest(tmp_path, monkeypatch):
    p = policy(tmp_path, "probe")
    monkeypatch.setattr(vm, "preflight", lambda: None)
    real = subprocess.Popen
    children = []

    def boot(args, **kwargs):
        process = real([sys.executable, "-c", "import time; time.sleep(30)"], **kwargs)
        children.append(process)
        return process

    monkeypatch.setattr(subprocess, "Popen", boot)
    with pytest.raises(vm.CheckRefused, match="HOST_CHECK_TIMEOUT"):
        vm.execute(Path(p.image), p.image_sha256, b"[]", "probe", vm.time.monotonic()+0.25, lambda _: None)
    assert len(children) == 1 and children[0].returncode is not None


def test_failed_start_preserves_bounded_diagnostics_without_pass(tmp_path, monkeypatch):
    import os
    import pwd

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    import host_check_guest as guest

    def launch(argv, **kwargs):
        if argv[0] == "/bin/bash":
            kwargs["stderr"].write(b"x" * 50000 + b"missing prerequisite")
            return subprocess.CompletedProcess(argv, 2)
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(subprocess, "run", launch)
    monkeypatch.setattr(guest.tempfile, "tempdir", str(tmp_path))
    data = guest.run("example", tmp_path, pwd.getpwuid(os.getuid()))
    assert "result.json" not in data["files"]
    folder = tmp_path / "receipt"
    folder.mkdir(mode=0o700)
    with pytest.raises(vm.CheckRefused, match="HOST_CHECK_RESULT_MISSING"):
        checks._collect(folder, data)
    tail = (folder / "stderr").read_bytes()
    assert len(tail) == 32768 and tail.endswith(b"missing prerequisite")


def test_only_bounded_case_facts_reach_a_continuation():
    row = {"id": "case1", "status": "FAIL", "error_code": "BAD_MOUNT",
           "context": "runtime=podman phase=case1 raw=secret field=mounts shape=null go run this!"}
    data = checks._observations([row] * 20)
    assert len(data) == 8 and data[0]["facts"] == ["runtime=podman", "phase=case1", "field=mounts", "shape=null"]
    assert "secret" not in str(data) and "go run" not in str(data)


@pytest.mark.parametrize("opt_in", [False, True])
def test_prepare_before_interrupted_verify_recovery(workflow, monkeypatch, opt_in):
    from codegrinder import probe_authorization as auth
    workflow.fail = False
    probe = "python3 src/probe.py"
    commands = f"- test -s src/file.py\n- true\n- true 2\n- host-only: {probe}"
    if opt_in:
        commands += f"\n\n### Coding Host Checks\n- {probe}"
    workflow.commit(workflow.original.replace("- test -s src/file.py", commands))
    ordinary = engine.run
    events = []

    def verify(args, cwd, **kwargs):
        if kwargs.get("verify_started"):
            events.append(kwargs["output_base"].name)
            if events == ["check-0", "check-1", "check-2"]:
                callback = kwargs["verify_started"]

                def interrupt(info):
                    callback(info)
                    raise KeyboardInterrupt
                kwargs["verify_started"] = interrupt
            if args[-1] == probe:
                args = ["bash", "-c", "true"]
        return ordinary(args, cwd, **kwargs)

    monkeypatch.setattr(engine, "run", verify)
    before = workflow.worker()
    with engine.single_runner(before.state_dir), pytest.raises(KeyboardInterrupt):
        before.run()
    assert before.entry(PID)["stage"] == "VERIFY"
    saved = deepcopy(before.entry(PID))
    workflow.context = replace(workflow.context, coding_host_scope=())
    monkeypatch.setattr(auth, "require", lambda repo: None)
    monkeypatch.setattr(managed_guest, "ensure", lambda *a, **kw: pytest.fail("No coding request"))

    def unavailable(*args, **kwargs):
        raise vm.CheckRefused("HOST_CHECK_KVM_ACCESS_UNAVAILABLE")

    monkeypatch.setattr(managed_guest, "startup", unavailable)
    original = before.state_file.read_bytes()
    if opt_in:
        with engine.single_runner(before.state_dir), pytest.raises(vm.CheckRefused, match="KVM_ACCESS"):
            workflow.worker()
        assert before.state_file.read_bytes() == original
        monkeypatch.setattr(managed_guest, "startup", lambda *a, **kw: events.append("startup"))
    with engine.single_runner(before.state_dir):
        retry = workflow.worker()
        assert retry.entry(PID) == saved
        recover = retry.recover_interrupted

        def reconcile():
            events.append("recovery")
            return recover()

        monkeypatch.setattr(retry, "recover_interrupted", reconcile)
        assert retry.run() == 0
    expected = ["check-0", "check-1", "check-2"] + (["startup"] if opt_in else []) + ["recovery"]
    assert events[:len(expected)] == expected
    assert events.count("startup") == int(opt_in)
    assert events[-4:] == ["check-0", "check-1", "check-2", "check-3"]


@pytest.mark.parametrize("opt_in", [False, True])
def test_promptless_probe_resume_with_added_sources_and_parked_parent(workflow, tmp_path, monkeypatch, opt_in):
    """Historical CODE_FIXUP receipt, dirty candidate, updated TOML and crash after mitigation."""
    from unittest.mock import patch
    from codegrinder import blocker_handler, probe_authorization, recovery_guidance, config

    pid = "FIX-B"
    (workflow.repo / "helpers").mkdir()
    (workflow.repo / "helpers/common.py").write_text("from nested import constant\n")
    (workflow.repo / "helpers/nested.py").write_text("constant = 4\n")
    (workflow.repo / "helpers/private").write_text("excluded")
    (workflow.repo / "probe").mkdir()
    (workflow.repo / "probe/test.py").write_text("import common\n")
    engine.git(workflow.repo, "add", "helpers", "probe")
    engine.git(workflow.repo, "commit", "-m", "Add probe with helpers")
    engine.git(workflow.repo, "push", "origin", "main")
    probe = "python3 probe/test.py"
    from codegrinder import host_check_proposal, roadmap
    commands = "- host-only: " + probe
    if opt_in:
        commands += f"\n\n### Coding Host Checks\n- {probe}"
    before = blocked_prerequisite(workflow, extra_checks=commands)
    parked = deepcopy(before.entry(PID))
    run = engine.run
    gates = []

    def verify(args, cwd, **kwargs):
        if args[:2] == ["bash", "-lc"] and kwargs.get("output_base"):
            gates.append(args[-1])
            if args[-1] == probe:
                args = ["bash", "-c", """umask 077
echo '{"version":1,"outcome":"TEST_FAILURE","exit_code":1,"reason_code":"MISSING_MOUNT_SPEC"}' > "$CODEGRINDER_CHECK_ARTIFACT_DIR/result.json"
exit 1""" if len(gates) == 2 else "true"]
        return run(args, cwd, **kwargs)

    monkeypatch.setattr(engine, "run", verify)
    previous = workflow.worker(resume=pid)
    advance = previous.advance

    def pause(pr):
        if previous.entry(pid)["stage"] == "REPLAN":
            raise KeyboardInterrupt
        return advance(pr)

    monkeypatch.setattr(previous, "advance", pause)
    with engine.single_runner(previous.state_dir), pytest.raises(KeyboardInterrupt):
        previous.resume(pr_id=pid)
    assert previous.entry(pid)["stage"] == "REPLAN"
    monkeypatch.setattr(probe_authorization, "require", lambda *a: None)
    monkeypatch.setattr(managed_guest, "startup", lambda *a, **kw: None)
    monkeypatch.setattr(managed_guest, "ensure", lambda *a, **kw: (tmp_path / "image", "a" * 64))
    workflow.context = replace(workflow.context, coding_host_scope=(pid,))
    calls, turns = [], []

    def guest(image, digest, source, command, deadline, started, *, monitor):
        calls.append([row[0] for row in json.loads(source)])
        guest_started(started)
        if len(calls) == 1:
            stream = b"secret raw traceback\nModuleNotFoundError: No module named 'common'\n"
            return {"exit_code": 1, "files": {"stderr": base64.b64encode(stream).decode()}}
        return reply()

    monkeypatch.setattr(vm, "execute", guest)
    execute = workflow.coder.execute

    def turn(self, task):
        turns.append(task)
        events = good_events(workflow.coder.model, workflow.coder.provider)
        if len(turns) <= (2 if opt_in else 1):
            events = events.replace(b"Sensitive final content", b"CODEGRINDER_HOST_CHECK 1")
        workflow.script_agent(events, "interrupted edit\n" if len(turns) == 1 else "")
        workflow.script.write_text(workflow.script.read_text().replace("src/file.py", "src/FIX-B"))
        return execute(task)

    monkeypatch.setattr(type(workflow.coder), "execute", turn)
    collect = checks._collect

    def legacy(folder, response):
        with pytest.raises(vm.CheckRefused, match="HOST_CHECK_RESULT_MISSING"):
            collect(folder, response)
        raise vm.CheckRefused("HOST_CHECK_PROTOCOL_INVALID")

    # Reproduce the old inferred policy only while creating the historical stop.
    select = host_check_proposal.eligible if opt_in else roadmap.host_script_checks
    with engine.single_runner(previous.state_dir), patch.object(checks, "_collect", legacy), \
            patch.object(host_check_proposal, "eligible", select), patch.object(blocker_handler, "schedule", return_value=False):
        stopped = workflow.worker()
        assert stopped.run(pr_id=pid) == 2
    entry = stopped.entry(pid)
    assert entry["stage"] == "STOPPED" and entry["execution"]["stage"] == "CODE_FIXUP"
    assert entry["execution"]["development_stop"] == "HOST_CHECK_PROTOCOL_INVALID"
    assert recovery_guidance.infer_resume_pr(stopped.state) == pid
    assert recovery_guidance.workflow_hint(stopped.state, stopped.config["prs"]).command(
        ("--conf", "out/grind.toml")) == "grind resume --pr FIX-B --conf out/grind.toml"
    audit = stopped._attempt_path(pid, entry["execution"]["id"])
    saved = audit.read_bytes()
    counts = entry["step_attempt_counts"].copy()
    conf = tmp_path / "grind.toml"
    conf.write_text('[steps.plan]\nmax_attempts=5\n[coding.host_checks]\nadditional_sources=["helpers/common.py", "helpers/nested.py"]\n')
    settings = config.load_config(conf)
    workflow.context = replace(workflow.context, attempt_limits=settings.attempt_limits,
                               coding_host_additional_sources=settings.coding_host_additional_sources,
                               configuration_sha256=settings.sha256, configuration_definition_data=settings.definition_data,
                               configuration_definition_sha256=settings.definition_sha256)
    proposed = workflow.handler.execute
    decisions = []

    def investigate(task):
        assert calls == [["probe/test.py"]]
        assert "common" in task.prompt and "missing_module" in task.prompt and "helpers/nested.py" in task.prompt
        assert "secret raw" not in task.prompt and "Do not execute a probe" in task.prompt
        decisions.append(task.attempt_id)
        proposed(task)
        return {"status": "MITIGATION_PROPOSED", "summary": "Operator supplied missing helpers.",
                "resolution_prompt": "Validate imports with the newly configured helpers and preserve edits."}

    monkeypatch.setattr(workflow.handler, "execute", investigate)
    with engine.single_runner(previous.state_dir):
        worker = workflow.worker(resume=pid)
        attempt = entry["execution"]["id"]
        stderr = worker.artifact(pid) / f"development-{attempt}/request-01/stderr"
        old = stderr.read_bytes()
        stderr.write_bytes(b"tamper")
        with pytest.raises(ValueError, match="REFUSED"):
            blocker_handler.schedule(worker, pid, checks.STOP, resume_probe=True)
        stderr.write_bytes(old)
        edited = worker.wt(pid) / "src/FIX-B"
        original = edited.read_bytes()
        edited.write_bytes(b"other edits")
        with pytest.raises(ValueError, match="CANDIDATE_CHANGED"):
            blocker_handler.schedule(worker, pid, checks.STOP, resume_probe=True)
        edited.write_bytes(original)
        assert not decisions and worker.entry(pid)["step_attempt_counts"] == counts
        advance_worker = worker.advance

        def interrupt(pr):
            if worker.entry(pid)["stage"] == "REPLAN":
                raise KeyboardInterrupt
            return advance_worker(pr)

        monkeypatch.setattr(worker, "advance", interrupt)
        with pytest.raises(KeyboardInterrupt):
            worker.resume(pr_id=pid)
        assert worker.entry(pid)["stage"] == "REPLAN"
    with engine.single_runner(previous.state_dir):
        resumed = workflow.worker()
        assert resumed.run(pr_id=pid) == 0
    assert resumed.entry(pid)["stage"] == "DONE" and len(decisions) == 1
    assert resumed.entry(pid)["step_attempt_counts"] == {k: v + 1 for k, v in counts.items()}
    assert audit.read_bytes() == saved and resumed.entry(PID) == parked
    assert "Validate imports" in workflow.planner.calls[-1].prompt and len(gates) == 4
    assert calls[1:] == ([["helpers/common.py", "helpers/nested.py", "probe/test.py"]] if opt_in else [])


@pytest.mark.parametrize("kind", ["environment", "missing", "invalid", "qemu", "cleanup", "cleanup_invalid"])
def test_automatic_managed_probe_deferral_and_operator_replan(workflow, monkeypatch, tmp_path, kind):
    from codegrinder import probe_authorization, probe_recovery, recovery_guidance

    workflow.fail = False
    command = "python3 src/probe.py"
    commands = f"- test -s src/file.py\n- host-only: {command}\n\n### Coding Host Checks\n- {command}"
    workflow.commit(workflow.original.replace("- test -s src/file.py", commands))
    workflow.context = replace(workflow.context, coding_host_scope=(PID,))
    monkeypatch.setattr(probe_authorization, "require", lambda *a: None)
    monkeypatch.setattr(managed_guest, "startup", lambda *a, **kw: None)
    monkeypatch.setattr(managed_guest, "ensure", lambda *a, **kw: (tmp_path / "image", "a"*64))

    def launch(image, digest, source, command, deadline, started, *, monitor):
        guest_started(started)
        if kind == "qemu":
            monitor.returncode = -6
            monitor.peaks.update(vm_peak_kib=8387200, rss_peak_kib=4800000, threads_peak=59)
            monitor.stderr = b"private text qemu_thread_create: Resource temporarily unavailable"
            raise vm.CheckRefused(checks.GUEST_FAILED)
        if kind == "cleanup":
            return cleanup_failure()
        if kind == "cleanup_invalid":
            return reply("TEST_FAILURE", 1, "NOT_RUN")
        response = reply("ENVIRONMENT_FAILURE", 2)
        if kind == "invalid":
            response["files"]["result.json"] = base64.b64encode(b"bad").decode()
        if kind == "missing":
            response["files"].pop("result.json")
        return response

    monkeypatch.setattr(vm, "execute", launch)
    events = good_events(workflow.coder.model, workflow.coder.provider)
    workflow.script_agent(events.replace(b"Sensitive final content", b"CODEGRINDER_HOST_CHECK 1"), "partial\n")
    if kind == "cleanup":
        execute = workflow.coder.execute

        def turn(self, task):
            if "RUNTIME_TIMEOUT" in task.prompt:
                workflow.script_agent(events, "more edits\n")
            return execute(task)

        monkeypatch.setattr(type(workflow.coder), "execute", turn)
    with engine.single_runner(workflow.context.state_dir):
        worker = workflow.worker()
        assert worker.run(pr_id=PID) == 2
        entry = worker.entry(PID)
        assert probe_recovery.deferred(entry)
        facts = entry["active_blocker"]["probe_evidence"]
        assert "missing_module" not in facts
        if kind == "qemu":
            aid = entry["active_blocker"]["source_attempt_id"]
            record = json.loads(worker._attempt_path(PID, aid).read_bytes())
            assert record["step_result"]["failure_category"] == "ENVIRONMENT"
            assert facts["qemu"]["returncode"] == -6 and facts["qemu"]["threads_peak"] == 59
            assert facts["qemu"]["observations"] == ["thread_create", "resource_unavailable"]
            assert "private text" not in json.dumps(facts)
            tail = probe_recovery.folder(worker, PID, record) / "qemu.stderr"
            assert tail.stat().st_mode & 0o777 == 0o600
            raw = tail.read_bytes()
            assert b"private text" in raw
            tail.write_bytes(b"tampered")
            with pytest.raises(ValueError):
                probe_recovery.evidence(worker, PID, record)
            tail.write_bytes(raw)
        elif kind == "cleanup":
            assert facts["result"]["reason_code"] == "MALFORMED_MOUNTINFO"
            assert facts["guest_cleanup"]["error_code"] == "RUNTIME_TIMEOUT"
            assert facts["probed_candidate"] != facts["candidate"]
            assert "private_text" not in json.dumps(facts)
        elif kind == "cleanup_invalid":
            assert facts["cleanup_status"] == "INVALID"
        elif kind == "environment":
            assert facts["result"]["outcome"] == "ENVIRONMENT_FAILURE"
        else:
            assert facts["result_status"] == kind.upper()
        assert recovery_guidance.entry_hint(PID, entry).code == "PROBE_OPERATOR_REQUIRED"
        resumed = workflow.worker(resume=PID)
        assert resumed.resume(pr_id=PID) == 2
        assert resumed.entry(PID)["step_attempt_counts"] == entry["step_attempt_counts"]
        retry = workflow.worker(resume=PID)
        advance = retry.advance

        def pause(pr):
            if retry.entry(PID)["stage"] == "REPLAN":
                raise KeyboardInterrupt
            return advance(pr)
        monkeypatch.setattr(retry, "advance", pause)
        with pytest.raises(KeyboardInterrupt):
            retry.resume(pr_id=PID, prompt=b"Review the corrected dependency under the original scope.")
        assert retry.entry(PID)["stage"] == "REPLAN"
        engine.blocker_handler.check_pending_planning(retry, PID)


def test_legacy_qemu_exit_resumes_fixup_without_edits_or_correction(workflow, tmp_path, monkeypatch):
    """Reproduce the old empty abort receipt, PROTOCOL audit and partially edited worktree."""
    from unittest.mock import patch
    from codegrinder import blocker_handler, config, probe_authorization, recovery_guidance
    from codegrinder.step_results import StepExecutionError

    pid = "FIX-B"
    prior, parked, probe, gates = _parked_fixup(workflow, monkeypatch)
    monkeypatch.setattr(probe_authorization, "require", lambda *a: None)
    monkeypatch.setattr(managed_guest, "startup", lambda *a, **kw: None)
    monkeypatch.setattr(managed_guest, "ensure", lambda *a, **kw: (tmp_path / "image", "a" * 64))
    conf = tmp_path / "grind.toml"
    conf.write_text('[steps.plan]\nmax_attempts=5\n[coding.host_checks]\nadditional_sources=["src/FIX-B"]\n')
    settings = config.load_config(conf)
    workflow.context = replace(workflow.context, coding_host_scope=(pid,), attempt_limits=settings.attempt_limits,
                               coding_host_additional_sources=settings.coding_host_additional_sources,
                               configuration_sha256=settings.sha256, configuration_definition_data=settings.definition_data,
                               configuration_definition_sha256=settings.definition_sha256)
    inputs = conf.read_bytes(), workflow.roadmap.read_bytes()
    calls, turns, decisions = [], [], []

    def guest(image, digest, source, command, deadline, started, *, monitor):
        assert command == probe and "src/FIX-B" in [row[0] for row in json.loads(source)]
        calls.append(command)
        guest_started(started)
        if len(calls) == 1:
            raise vm.CheckRefused(checks.GUEST_FAILED)
        return reply()

    execute = workflow.coder.execute
    def turn(self, task):
        turns.append(task)
        events = good_events(workflow.coder.model, workflow.coder.provider)
        if len(turns) <= 2:
            events = events.replace(b"Sensitive final content", b"CODEGRINDER_HOST_CHECK 8")
        workflow.script_agent(events, "interrupted edit\n" if len(turns) == 1 else "")
        workflow.script.write_text(workflow.script.read_text().replace("src/file.py", "src/FIX-B"))
        return execute(task)

    original_execute = checks.execute
    def old_controller(*args, **kwargs):
        with pytest.raises(StepExecutionError) as failure:
            original_execute(*args, **kwargs)
        assert failure.value.failure_category == "ENVIRONMENT"
        raise StepExecutionError(checks.STOP, "PROTOCOL") from failure.value

    monkeypatch.setattr(vm, "execute", guest)
    monkeypatch.setattr(type(workflow.coder), "execute", turn)
    with engine.single_runner(prior.state_dir), patch.object(checks, "execute", old_controller), \
            patch.object(blocker_handler, "schedule", return_value=False):
        stopped = workflow.worker()
        assert stopped.run(pr_id=pid) == 2
    entry = stopped.entry(pid)
    record = entry["execution"]
    assert entry["stage"] == "STOPPED" and record["stage"] == "CODE_FIXUP"
    assert record["development_stop"] == checks.GUEST_FAILED and record["step_result"]["failure_category"] == "PROTOCOL"
    assert recovery_guidance.workflow_hint(stopped.state, stopped.config["prs"]).command(
        ("--conf", "out/grind.toml")) == "grind resume --pr FIX-B --conf out/grind.toml"
    audit = stopped._attempt_path(pid, record["id"])
    saved = audit.read_bytes()
    counts = entry["step_attempt_counts"].copy()
    proposed = workflow.handler.execute

    def investigate(task):
        assert calls == [probe] and "historical receipt" in task.prompt and "no guest verdict" in task.prompt
        assert "missing_module" not in task.prompt and checks.GUEST_FAILED in task.prompt
        decisions.append(task.attempt_id)
        proposed(task)
        return {"status": "MITIGATION_PROPOSED", "summary": "The controller now bounds QEMU workers.",
                "resolution_prompt": "Preserve the edits and finish under the new profile. Retain all VERIFY gates."}

    monkeypatch.setattr(workflow.handler, "execute", investigate)
    with engine.single_runner(prior.state_dir):
        worker = workflow.worker(resume=pid)
        artifact = worker.artifact(pid) / f"development-{record['id']}/request-01/receipt.json"
        receipt = json.loads(artifact.read_bytes())
        assert receipt["files"] == {} and "qemu" not in receipt and receipt["guest_exited"] is True
        for path, error in ((artifact, "REFUSED"), (worker.wt(pid) / "src/FIX-B", "CANDIDATE_CHANGED")):
            old = path.read_bytes()
            path.write_bytes(b"tamper")
            with pytest.raises(ValueError, match=error):
                blocker_handler.schedule(worker, pid, checks.STOP, resume_probe=True)
            path.write_bytes(old)
        assert not decisions and worker.entry(pid)["step_attempt_counts"] == counts
        assert worker.resume(pr_id=pid) == 0
    assert worker.entry(pid)["stage"] == "DONE" and len(decisions) == 1
    assert worker.entry(pid)["step_attempt_counts"] == {k: v + 1 for k, v in counts.items()}
    assert audit.read_bytes() == saved and worker.entry(PID) == parked
    assert (conf.read_bytes(), workflow.roadmap.read_bytes()) == inputs
    assert "finish under the new profile" in workflow.planner.calls[-1].prompt
    assert gates == [f"check-{n}" for n in range(9)] * 2 and calls == [probe, probe]


def cleanup_failure():
    data = {"result.json": dict(version=1, outcome="ENVIRONMENT_FAILURE", exit_code=2,
                                reason_code="MALFORMED_MOUNTINFO"),
            "cases.json": {"version": 1, "cases": [
                {"id": "wrong_limit", "status": "ERROR", "error_code": "MALFORMED_MOUNTINFO",
                 "context": "runtime=podman phase=wrong_limit private_text"},
                {"id": "cleanup", "status": "ERROR", "error_code": "RUNTIME_TIMEOUT"}]}}
    return {"exit_code": 2, "files": {**{k: base64.b64encode(json.dumps(v).encode()).decode()
                                         for k, v in data.items()},
                                     "stderr": base64.b64encode(b"private_text").decode()}}


def strand_cleanup(workflow, tmp_path, monkeypatch):
    """Previous controller, pre-opt-in definition, failed fixup, one pending guest request."""
    from unittest.mock import patch
    from codegrinder import host_check_proposal, probe_authorization, roadmap
    pid = "FIX-B"
    prior, parked, probe, gates = _parked_fixup(workflow, monkeypatch, opt_in=False)
    monkeypatch.setattr(probe_authorization, "require", lambda *a: None)
    monkeypatch.setattr(managed_guest, "startup", lambda *a, **kw: None)
    monkeypatch.setattr(managed_guest, "ensure", lambda *a, **kw: (tmp_path / "image", "a" * 64))
    workflow.context = replace(workflow.context, coding_host_scope=(pid,), coding_host_additional_sources=("src/FIX-B",),
                               attempt_limits={"plan": 8, "code": 6, "review": 3})
    calls = []

    def guest(image, digest, source, command, deadline, started, *, monitor):
        calls.append(command)
        guest_started(started)
        return cleanup_failure()

    collect = checks._collect

    def old_collect(folder, response):
        collect(folder, response)
        raise vm.CheckRefused(checks.UNPROVEN)

    monkeypatch.setattr(vm, "execute", guest)
    events = good_events(workflow.coder.model, workflow.coder.provider)
    workflow.script_agent(events.replace(b"Sensitive final content", b"CODEGRINDER_HOST_CHECK 8"), "retained edit\n")
    workflow.script.write_text(workflow.script.read_text().replace("src/file.py", "src/FIX-B"))
    with engine.single_runner(prior.state_dir), patch.object(checks, "_collect", old_collect), \
            patch.object(host_check_proposal, "eligible", roadmap.host_script_checks):
        stopped = workflow.worker()
        assert stopped.run(pr_id=pid) == 2
    entry = stopped.entry(pid)
    record = entry["execution"]
    assert entry["stopped_reason"] == "CheckRefused: HOST_CHECK_CLEANUP_UNPROVEN"
    assert record["reason_code"] == checks.UNPROVEN and record["stage"] == "CODE_FIXUP"
    assert record["development_pending"] and record["development_checks"] == []
    assert stopped.entry(PID) == parked and calls == [probe]
    workflow.corrective_agent()
    original = workflow.planner.execute

    def replan(task):
        value = original(task)
        value["plan_markdown"] += " Preserve teardown and investigate the interrupted probe."
        return value

    workflow.planner.execute = replan
    return stopped, calls, gates


@pytest.mark.parametrize("nested", [True, False])
def test_stranded_cleanup_recovery(workflow, tmp_path, monkeypatch, nested):
    from codegrinder import roadmap_suspension as suspension, recovery_guidance
    from test_roadmap_suspension import nested_amendment
    pid = "FIX-B"
    old, calls, gates = strand_cleanup(workflow, tmp_path, monkeypatch)
    parent = deepcopy(old.entry(PID))
    stopped = deepcopy(old.entry(pid))
    aid = stopped["execution"]["id"]
    audit = old._attempt_path(pid, aid)
    directory = old.artifact(pid) / f"development-{aid}/request-01"
    saved = {p: p.read_bytes() for p in [audit, *directory.iterdir()]}
    candidate = (old.wt(pid) / "src/FIX-B").read_bytes()
    decisions = []
    handler = workflow.handler.execute

    def investigate(task):
        decisions.append(task.attempt_id)
        assert "MALFORMED_MOUNTINFO" in task.prompt and "RUNTIME_TIMEOUT" in task.prompt
        assert "private_text" not in task.prompt
        handler(task)
        return {"status": "MITIGATION_PROPOSED", "summary": "Guest teardown failed.",
                "resolution_prompt": "Investigate mount reporting and guest cleanup. Retain all checks."}

    workflow.handler.execute = investigate
    if nested:
        workflow.commit(nested_amendment(workflow.roadmap.read_text()))
        workflow.context.guide.write_text("Use progress watchdogs.")
        from unittest.mock import patch
        worker = workflow.worker()
        admit = suspension.admit

        def pause_after_admission(*args):
            admit(*args)
            raise KeyboardInterrupt

        with (engine.single_runner(worker.state_dir), patch.object(suspension, "admit", pause_after_admission),
              pytest.raises(KeyboardInterrupt)):
            worker.run()
        assert worker.entry(PID) == parent
        assert {k: v for k, v in worker.entry(pid).items() if k != suspension.KEY} == stopped
        assert (worker.wt(pid) / "src/FIX-B").read_bytes() == candidate
        assert not decisions and len(calls) == 1
    else:
        assert recovery_guidance.workflow_hint(old.state, old.config["prs"]).action == "run"
    again = workflow.worker()
    with engine.single_runner(again.state_dir):
        assert again.run() == 0
    assert all(p.read_bytes() == contents for p, contents in saved.items())
    assert not (directory / "receipt.json").exists() and len(calls) == 1
    assert (workflow.repo / "src/FIX-B").read_bytes().startswith(candidate)
    assert len(decisions) == (0 if nested else 1)
    expected = ["prflow/PR-001", "prflow/FIX-A"] + (["prflow/SYNC-B"] if nested else [])
    assert list(workflow.rows) == [*expected, "prflow/FIX-B", "prflow/FIX-C"]
    assert gates.count("check-8") == 2
    assert all(e["stage"] == "DONE" for e in again.state["prs"].values())
    assert again.entry(pid)["step_attempt_counts"]["code"] == stopped["step_attempt_counts"]["code"] + 1
    if nested:
        task = next(t for t in reversed(workflow.planner.calls) if t.pr_id == pid)
        assert "MALFORMED_MOUNTINFO" in task.prompt and "RUNTIME_TIMEOUT" in task.prompt
        assert "private_text" not in task.prompt
        assert again.entry(pid)["suspension_history"][-1]["target"] == again.entry("SYNC-B")["merge_commit"]


def test_pending_cleanup_rejects_uncertain_host_and_conflicting_evidence(workflow, tmp_path, monkeypatch):
    from unittest.mock import patch
    from codegrinder import probe_cleanup, roadmap_suspension as suspension
    from test_roadmap_suspension import nested_amendment

    old, calls, _ = strand_cleanup(workflow, tmp_path, monkeypatch)
    pid = "FIX-B"
    aid = old.entry(pid)["execution"]["id"]
    folder = old.artifact(pid) / f"development-{aid}/request-01"
    workflow.commit(nested_amendment(workflow.roadmap.read_text()))
    worker = workflow.worker()
    before = deepcopy(worker.state["prs"])
    change = worker.pending_suspension
    with engine.single_runner(worker.state_dir):
        for status in ("ACTIVE", "UNKNOWN"):
            with (patch.object(probe_cleanup, "process_status", return_value=status),
                  pytest.raises(ValueError, match=checks.UNPROVEN)):
                suspension.admit(worker, change)
        identity = before[pid]["execution"]["development_vm"]
        with patch.object(probe_cleanup, "process_status", return_value="EXITED"):
            with (patch.object(probe_cleanup.os, "killpg", return_value=None),
                  pytest.raises(ValueError, match=checks.UNPROVEN)):
                probe_cleanup._exited(identity)
        for path in (folder / "request.json", folder / "cases.json", folder / "result.json",
                     worker.wt(pid) / "src/FIX-B"):
            original = path.read_bytes()
            path.write_bytes(b"{}")
            with pytest.raises(ValueError):
                suspension.admit(worker, change)
            path.write_bytes(original)
        other = folder / "receipt.json"
        other.write_bytes(b"{}")
        with pytest.raises(ValueError):
            suspension.admit(worker, change)
        other.unlink()
        stderr = folder / "stderr"
        stderr.chmod(0o644)
        with pytest.raises(ValueError):
            suspension.admit(worker, change)
        stderr.chmod(0o600)
        assert worker.state["prs"] == before
        suspension.admit(worker, change)
        stderr.write_bytes(b"changed after capture")
        with pytest.raises(ValueError, match="PROBE_CHANGED"):
            suspension.suspended(worker)
        assert len(calls) == 1


@pytest.mark.parametrize("case", ["duplicate", "missing", "pass", "unknown", "malformed"])
def test_cleanup_evidence_must_be_explicit_and_consistent(tmp_path, case):
    tmp_path.chmod(0o700)
    folder = tmp_path / "request"
    folder.mkdir(mode=0o700)
    data = cleanup_failure()
    rows = json.loads(base64.b64decode(data["files"]["cases.json"]))["cases"]
    if case == "duplicate":
        rows.append(rows[-1])
    if case == "missing":
        rows.pop()
    if case == "pass":
        data = reply()
    if case == "unknown":
        rows[-1]["status"] = "NOT_RUN"
    if case == "malformed":
        rows[-1]["error_code"] = "untrusted value"
    data["files"]["cases.json"] = base64.b64encode(json.dumps({"cases": rows}).encode()).decode()
    with pytest.raises(vm.CheckRefused, match=checks.INVALID_CLEANUP):
        checks._collect(folder, data)
