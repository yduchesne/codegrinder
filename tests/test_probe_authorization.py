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
    (repo / "roadmap.md").write_text(SAMPLE.read_text().replace("REPLACE_WITH_REAL_TEST_COMMAND",
                                                               "true\n- host-only: " + COMMAND))
    (repo / "grind.toml").write_text('[plan.roadmap]\npath = "roadmap.md"\n')
    monkeypatch.setattr(deps, "_device", lambda: True)
    monkeypatch.setattr(deps, "tool", lambda role: deps.TOOLS[role][0])
    monkeypatch.setattr(deps.vm, "preflight", lambda: None)
    monkeypatch.setattr(deps, "_admin", lambda *a, **kw: pytest.fail("no sudo"))
    monkeypatch.setattr(deps, "confirm", lambda *a: pytest.fail("no prompt"))
    monkeypatch.setattr(managed_guest, "check_resources", lambda *a, **kw: None)
    monkeypatch.setattr(managed_guest, "ensure", lambda *a, **kw: pytest.fail("unexpected VM build"))
    return repo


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
    pr = {"id": "PR-001", "checks": checks}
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
