"""Checkout-scoped setup and ordinary CLI admission, without a live VM or administrator access."""
from pathlib import Path
import os
import subprocess
import sys

import pytest

from codegrinder import cli, engine, host_check_deps as deps, host_check_proposal as discovery
from codegrinder import managed_guest, probe_authorization as auth
from codegrinder.host_check_vm import CheckRefused

SAMPLE = Path(__file__).resolve().parents[1] / "examples/roadmap.v2.md"
COMMAND = "python3 tests/fixture/qualify_storage.py --runtime podman"
SETUP = ["setup", "--coding-host-checks"]


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    repo = tmp_path / "checkout"
    repo.mkdir()
    monkeypatch.chdir(repo)
    subprocess.run(["git", "init", "-q"], check=True)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    checks = f"true\n- host-only: {COMMAND}\n- host-only: bash native/gate.sh\n\n### Coding Host Checks\n- {COMMAND}"
    (repo / "roadmap.md").write_text(SAMPLE.read_text().replace("REPLACE_WITH_REAL_TEST_COMMAND", checks))
    (repo / "grind.toml").write_text('[plan.roadmap]\npath = "roadmap.md"\n')
    monkeypatch.setattr(deps, "_device", lambda: True)
    monkeypatch.setattr(deps, "tool", lambda role: deps.TOOLS[role][0])
    monkeypatch.setattr(deps.vm, "preflight", lambda: None)
    monkeypatch.setattr(deps, "_admin", lambda *a, **kw: pytest.fail("no sudo"))
    monkeypatch.setattr(deps, "confirm", lambda *a: pytest.fail("no prompt"))
    monkeypatch.setattr(managed_guest, "check_resources", lambda *a, **kw: None)
    monkeypatch.setattr(managed_guest, "ensure", lambda *a, **kw: pytest.fail("unexpected VM build"))
    return repo


def test_setup_installs_profile_once_and_refreshes_granted_checkout(checkout, monkeypatch, capsys):
    import json
    from codegrinder.host_check_launch import profile

    assert cli.main([*SETUP, "--yes", "--no-install"]) == 0
    path, grant = auth.profile_path(checkout), auth.location(checkout)
    saved = grant.read_bytes()
    original = path.read_bytes()
    assert json.loads(original) == {"repository_id": grant.parent.name, "profile": profile()}
    assert path.stat().st_mode & 0o777 == 0o600
    initial = (path.stat().st_ino, path.stat().st_mtime_ns)
    assert cli.main(SETUP) == 0
    assert (path.stat().st_ino, path.stat().st_mtime_ns) == initial
    assert "resource profile ready" in capsys.readouterr().out
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    state = cli.state_directory(checkout, checkout / "roadmap.md") / "state.json"
    for failure in ("MISSING", "STALE", "INVALID"):
        if failure == "MISSING":
            path.unlink()
        elif failure == "STALE":
            path.write_bytes(original.replace(b'"io_workers": 8', b'"io_workers": 999'))
        else:
            path.chmod(0o644)
        assert auth.status(checkout) == "AUTHORIZED" and auth.profile_status(checkout) == failure
        assert cli.main(["explain", "-c", "coding-host-checks", "-d"]) == 0
        report = capsys.readouterr().out
        assert "QEMU resource profile  " + failure in report and auth.SETUP in report
        for args in (["run"], ["resume", "--pr", "PR-001"]):
            assert cli.main(args) == 2 and not state.exists()
            output = capsys.readouterr()
            assert "HOST_CHECK_PROFILE_" + failure in output.err and auth.SETUP in output.err
            assert "verification has passed" not in output.out
            assert auth.profile_status(checkout) == failure
        assert cli.main(SETUP) == 0
        assert path.read_bytes() == original and grant.read_bytes() == saved
        auth.require(checkout)
    assert cli.main(["setup", "--revoke-coding-host-checks"]) == 0
    assert not path.exists() and not grant.exists()


def test_insufficient_inherited_limits_abort_before_setup_or_admission(checkout, monkeypatch, capsys):
    import resource

    get = resource.getrlimit
    path = auth.profile_path(checkout)
    with monkeypatch.context() as limited:
        limited.setattr(resource, "getrlimit", lambda k: (1024, 1024) if k == resource.RLIMIT_AS else get(k))
        assert cli.main([*SETUP, "--yes"]) == 2
        assert not path.exists() and not auth.location(checkout).exists()
    assert cli.main([*SETUP, "--yes"]) == 0
    saved = path.read_bytes()
    capsys.readouterr()
    monkeypatch.setattr(resource, "getrlimit", lambda k: (1024, 1024) if k == resource.RLIMIT_AS else get(k))
    for args in (["run"], ["resume", "--pr", "PR-001"]):
        assert cli.main(args) == 2
        output = capsys.readouterr()
        assert "RLIMIT_AS" in output.err and "hard limit" in output.err
        assert "verification has passed" not in output.out
    assert path.read_bytes() == saved


def test_authorize_once_across_roadmaps_and_revoke(checkout, monkeypatch, capsys):
    path = auth.location(checkout)
    assert not path.exists()
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    assert cli.main(SETUP) == 2
    assert "--yes" in capsys.readouterr().err and not path.exists()
    assert cli.main([*SETUP, "--yes", "--no-install"]) == 0
    original = path.read_bytes()
    assert auth.status(checkout) == "AUTHORIZED" and path.stat().st_mode & 0o777 == 0o600
    (checkout / "roadmap.md").rename(checkout / "new-name.md")
    assert cli.main(SETUP) == 0 and path.read_bytes() == original
    other = checkout.parent / "other"
    assert auth.status(other) == "MISSING"
    copy = auth.location(other)
    copy.parent.mkdir(mode=0o700)
    copy.write_bytes(original)
    assert auth.status(other) == "INVALID"
    path.chmod(0o644)
    assert auth.status(checkout) == "INVALID"
    assert cli.main([*SETUP, "--yes"]) == 0
    assert auth.status(checkout) == "AUTHORIZED"
    monkeypatch.setattr(auth, "VERSION", 2)
    assert auth.status(checkout) == "INVALID"
    assert cli.main(["setup", "--revoke-coding-host-checks"]) == 0
    assert cli.main(["setup", "--revoke-coding-host-checks"]) == 0
    assert not path.exists() and copy.read_bytes() == original


def test_approval_decline_repair_and_root(checkout, monkeypatch):
    for stream in (sys.stdin, sys.stderr):
        monkeypatch.setattr(stream, "isatty", lambda: True)
    answers = iter([False, True])
    prompts = []

    def confirm(message):
        prompts.append(message)
        return next(answers)
    monkeypatch.setattr(deps, "confirm", confirm)
    assert cli.main(SETUP) == 2 and auth.status(checkout) == "MISSING"
    assert cli.main(SETUP) == 0
    assert cli.main(SETUP) == 0
    assert len(prompts) == 2 and "future" in prompts[0] and str(checkout) in prompts[0]
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    assert cli.main(SETUP) == 2


def test_no_install_or_failed_setup_never_grants(checkout, monkeypatch, capsys):
    monkeypatch.setattr(deps, "_device", lambda: False)
    monkeypatch.setattr(deps, "install_plan", lambda *a: pytest.fail("no package manager"))
    assert cli.main([*SETUP, "--yes", "--no-install"]) == 2
    assert "KVM_ACCESS" in capsys.readouterr().err
    assert auth.status(checkout) == "MISSING"
    monkeypatch.setattr(deps, "_device", lambda: True)
    monkeypatch.setattr(deps, "tool", lambda role: None)
    assert cli.main([*SETUP, "--yes", "--no-install"]) == 2
    assert "qemu-img" in capsys.readouterr().err and auth.status(checkout) == "MISSING"


def test_unauthorized_or_damaged_grant_does_not_advance(checkout, monkeypatch, capsys):
    state = cli.state_directory(checkout, checkout / "roadmap.md")
    assert cli.main(["explain"]) == 0
    assert auth.SETUP in capsys.readouterr().out
    assert not state.exists() and not auth.location(checkout).exists()
    for invocation in (["run"], ["resume", "--pr", "PR-001"]):
        assert cli.main(invocation) == 2
        reason = capsys.readouterr().err
        assert "AUTHORIZATION_MISSING" in reason and auth.SETUP in reason and "--skip-coding-host-checks" in reason
        assert not (state / "state.json").exists()
    assert cli.main([*SETUP, "--yes"]) == 0
    assert cli.main(["explain", "-c", "coding-host-checks", "-d"]) == 0
    assert "AUTHORIZED" in capsys.readouterr().out
    assert cli.main(["explain"]) == 0 and auth.WARNING not in capsys.readouterr().out
    grant = auth.location(checkout)
    grant.write_text("not a grant")
    assert cli.main(["run"]) == 2 and "AUTHORIZATION_INVALID" in capsys.readouterr().err
    grant.unlink()
    grant.symlink_to(checkout / "grind.toml")
    assert auth.status(checkout) == "INVALID"
    assert not (state / "state.json").exists()


def test_implicit_selection_all_prs_and_temporary_skip(checkout, monkeypatch, capsys):
    admitted = []

    def record(self, **kwargs):
        admitted.append((set(self.coding_policies), self.context.skip_coding_host_checks))
        for policy in self.coding_policies.values():
            assert policy.checks == ((1, COMMAND),)
            assert policy.sources == ("tests/fixture",) and policy.managed and not policy.allow_install
        self.logs.close()
        return 0
    monkeypatch.setattr(engine.DefaultOrchestrator, "run", record)
    monkeypatch.setattr(engine.DefaultOrchestrator, "resume", record)
    assert cli.main(["run", "--skip-coding-host-checks"]) == 0
    assert cli.main(["run"]) == 2
    assert cli.main([*SETUP, "--yes", "--no-install"]) == 0
    assert cli.main(["run"]) == 0
    assert cli.main(["run", "--pr", "PR-001"]) == 0
    assert cli.main(["resume", "--pr", "PR-001", "--skip-coding-host-checks"]) == 0
    assert cli.main(["resume", "--pr", "PR-001"]) == 0
    assert admitted == [(set(), True), ({"PR-001", "PR-002"}, False), ({"PR-001"}, False),
                        (set(), True), ({"PR-001"}, False)]
    state = cli.state_directory(checkout, checkout / "roadmap.md") / "state.json"
    saved = state.read_bytes()
    monkeypatch.setattr(deps, "_device", lambda: False)
    assert cli.main(["run"]) == 2 and "KVM_ACCESS_UNAVAILABLE" in capsys.readouterr().err
    assert state.read_bytes() == saved and auth.status(checkout) == "AUTHORIZED"


def test_no_probe_for_fixture_completed_held_or_arbitrary_shell(checkout):
    checks = ["host-only: " + COMMAND, "host-only: echo arbitrary", "host-only: bash x.sh && echo next",
              "host-only: python3 ../outside.py", "host-only: sh run.sh > output"]
    pr = {"id": "PR-001", "checks": checks, "coding_host_checks": [COMMAND]}
    assert discovery.eligible(pr) == ((0, COMMAND, "tests/fixture"),)
    assert not discovery.pending([dict(pr, fixtures=["db"])], {})
    assert not discovery.pending([dict(pr, status="DONE")], {})
    assert not discovery.pending([dict(pr, status="BLOCKED")], {})
    assert not discovery.pending([pr], {"PR-001": {"stage": "DONE"}})
    assert not discovery.pending([pr], {}, ("PR-002",))
    with pytest.raises(CheckRefused, match="AUTHORIZATION_MISSING"):
        auth.require(checkout)


def test_terminal_free_setup_in_subprocess(tmp_path):
    # Stand in for only the physical host checks. Exercise the real installed
    # CLI parsing, repository discovery and state across separate processes.
    subprocess.run(["git", "init", "-q", str(tmp_path / "repo")], check=True)
    script = """
from codegrinder import cli, host_check_deps as deps, managed_guest
deps._device = lambda: True
deps.vm.preflight = lambda: None
deps.tool = lambda role: deps.TOOLS[role][0]
managed_guest.check_resources = lambda *a, **k: None
raise SystemExit(cli.main())
"""
    for args, code in [([], 2), (["--yes", "--no-install"], 0), ([], 0)]:
        result = subprocess.run([sys.executable, "-I", "-c", script, *SETUP, *args],
                                cwd=tmp_path / "repo", stdin=subprocess.DEVNULL, capture_output=True,
                                env={**os.environ, "XDG_STATE_HOME": str(tmp_path / "state")}, timeout=15)
        assert result.returncode == code, result.stderr
        assert b"Approve?" not in result.stderr


@pytest.mark.parametrize("value", ['"file"', '[1]', '[""]', '["/tmp/file"]', '["."]', '["../lib"]',
                                   '["x//y"]', '["x/.git/config"]', '["a/*"]', '["file", "file"]'])
def test_additional_source_configuration_is_literal(checkout, value, capsys):
    (checkout / "grind.toml").write_text("[coding.host_checks]\nadditional_sources = " + value)
    assert cli.main(["run"]) == 2
    assert "CONFIG_INVALID" in capsys.readouterr().err


@pytest.mark.parametrize("command", ["run", "resume"])
def test_additional_dependencies_and_preflight_messages(checkout, command, monkeypatch, capsys):
    from codegrinder import host_check_vm as vm
    import json

    helper = checkout / "lib"
    helper.mkdir()
    (helper / "support.py").write_text('EXTRA = "docker.io/library/private@sha256:' + "1"*64 + '"')
    (helper / "skip").write_text("ignored")
    (checkout / ".gitignore").write_text("lib/skip\n")
    (checkout / "unrelated").write_text("excluded")
    script = checkout / "tests/fixture"
    script.mkdir(parents=True)
    (script / "qualify_storage.py").write_text("pass")
    with (checkout / "grind.toml").open("a") as conf:
        conf.write('[coding.host_checks]\nadditional_sources=["lib"]\n')
    assert cli.main([*SETUP, "--yes", "--no-install"]) == 0
    assert cli.main(["explain", "-c", "coding-host-checks", "-d"]) == 0
    assert "Additional guest sources  lib" in capsys.readouterr().out
    args = [command, "--pr", "PR-001"]
    calls = []

    def startup(pins, **kwargs):
        assert pins == ()
        calls.append("preflight")
        print("SLOW CHECK")

    def record(self, **kwargs):
        if not self.context.skip_coding_host_checks:
            policy = self.coding_policies["PR-001"]
            assert policy.sources == ("lib", "tests/fixture")
            files = json.loads(vm.snapshot(checkout, policy.sources))
            assert [row[0] for row in files] == ["lib/support.py", "tests/fixture/qualify_storage.py"]
        self.logs.close()
        return 0

    monkeypatch.setattr(managed_guest, "startup", startup)
    monkeypatch.setattr(engine.DefaultOrchestrator, command, record)
    assert cli.main(args) == 0
    logs = capsys.readouterr().out
    assert logs.index("WARNING event=CODING_HOST_PREFLIGHT") < logs.index("SLOW CHECK") < logs.index(
        "Environment verification has passed.")
    assert "may take a few seconds" in logs
    (helper / "support.py").unlink()
    assert cli.main(args) == 2
    failed = capsys.readouterr()
    assert "HOST_CHECK_SOURCE_MISSING" in failed.err and "additional_sources" in failed.err
    assert "disposition=FAILED" in failed.out and "verification has passed" not in failed.out
    assert cli.main([*args, "--skip-coding-host-checks"]) == 0
    assert "CODING_HOST_PREFLIGHT" not in capsys.readouterr().out and calls == ["preflight"]


@pytest.mark.parametrize("args", [["run"], ["run", "--pr", "PR-001"], ["resume", "--pr", "PR-001"]])
def test_verify_only_needs_no_setup_or_skip_flag(checkout, monkeypatch, capsys, args):
    roadmap = checkout / "roadmap.md"
    roadmap.write_text(roadmap.read_text().replace(f"\n\n### Coding Host Checks\n- {COMMAND}", ""))
    with (checkout / "grind.toml").open("a") as conf:
        conf.write('[coding.host_checks]\nadditional_sources=["unused/missing.py"]\n')

    def unexpected(*a, **kw):
        pytest.fail("VERIFY-only checks must not touch authorization, inputs or the VM")

    for module, name in ((auth, "require"), (auth, "status"), (deps, "readiness"),
                         (deps.vm, "snapshot"), (managed_guest, "startup")):
        monkeypatch.setattr(module, name, unexpected)

    def record(self, **kwargs):
        assert not self.coding_policies and not self.context.skip_coding_host_checks
        assert self.config["prs"][0]["checks"] == ["true", "host-only: " + COMMAND, "host-only: bash native/gate.sh"]
        self.logs.close()
        return 0

    monkeypatch.setattr(engine.DefaultOrchestrator, args[0], record)
    assert cli.main(args) == 0
    assert cli.main(["explain"]) == 0
    out, err = capsys.readouterr()
    assert "CODING_HOST_PREFLIGHT" not in out + err and auth.WARNING not in out + err


def test_explicit_inventory_without_selected_probes(checkout, monkeypatch, capsys):
    roadmap = checkout / "roadmap.md"
    roadmap.write_text(roadmap.read_text().replace(f"\n\n### Coding Host Checks\n- {COMMAND}", ""))
    args = ["explain", "-c", "coding-host-checks", "-d"]
    monkeypatch.setattr(deps, "_device", lambda: False)
    assert cli.main(args) == 0
    output = capsys.readouterr().out
    assert "No setup required" in output and "WARNING" not in output
    assert "/dev/kvm  MISSING" in output and "Repository authorization  MISSING" in output
    monkeypatch.setattr(deps, "_device", lambda: True)
    assert cli.main([*SETUP, "--yes", "--no-install"]) == 0
    assert cli.main(args) == 0
    output = capsys.readouterr().out
    assert "/dev/kvm  READY" in output and "Repository authorization  AUTHORIZED" in output
    assert "WARNING" not in output and "No setup required" in output


def test_selected_pr_ignores_later_opt_in(checkout, monkeypatch, capsys):
    roadmap = checkout / "roadmap.md"
    roadmap.write_text(roadmap.read_text().replace(f"\n\n### Coding Host Checks\n- {COMMAND}", "", 1))

    def record(self, **kwargs):
        assert not self.coding_policies
        self.logs.close()
        return 0

    monkeypatch.setattr(engine.DefaultOrchestrator, "run", record)
    monkeypatch.setattr(engine.DefaultOrchestrator, "resume", record)
    assert cli.main(["run", "--pr", "PR-001"]) == 0
    assert cli.main(["resume", "--pr", "PR-001"]) == 0
    assert cli.main(["explain", "-c", "coding-host-checks", "-d"]) == 0
    output = capsys.readouterr().out
    assert "PR-002  CHECK-1" in output and "PR-001" not in output
    assert cli.main(["run"]) == 2
    assert "AUTHORIZATION_MISSING" in capsys.readouterr().err


def test_fixture_qualification_does_not_require_a_guest():
    from codegrinder.roadmap import parse_roadmap

    roadmap = parse_roadmap((SAMPLE.parents[1] / "docs/roadmap/fixtures/ROADMAP.md").read_text())
    qualification = next(pr for pr in roadmap["prs"] if pr["id"] == "FIXTURE-07-C")
    assert "host-only: bash scripts/qualify-fixtures-e2e.sh" in qualification["checks"]
    assert not discovery.eligible(qualification)
