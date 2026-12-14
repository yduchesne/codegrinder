"""Deterministic FIXTURE-04-B fixture-aware VERIFY tests.

The manager, journal, session, worker process and real child processes are
production code. The external fixture service and its HTTP health endpoint are
small deterministic test doubles; real rootless Podman/RustFS qualification is
the separate host-only end-to-end gate.
"""
from __future__ import annotations

import json
import os
import shlex
import signal
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from codegrinder import engine, fixture_coding, fixture_lifecycle
from codegrinder.fixture_compose import TrustedBindingAllocator
from codegrinder.fixture_lifecycle import FixturePhase, FixtureStore
from codegrinder.fixture_spec import parse_fixture_specs
from codegrinder.recovery import process_status

from fixture_podman_support import make_repo, spec_for
from fixture_runtime_support import unique_ports
from test_fixture_coding import (
    FakeExternalProvider,
    HealthServer,
    RecordingCoder,
    _ambient,
    _runtime,
    _spec,
)


def _py(code: str) -> str:
    return f"{sys.executable} -c {shlex.quote(code)}"


ROADMAP = """# Fixture VERIFY roadmap

version: 2
roadmap-revision: v1
base-branch: main
command-timeout-seconds: {timeout}
merge-mode: manual
required-checks:
- tests

## P1: Fixture verify

### Goal
Prove independent fixture-aware VERIFY.

### Dependencies
- none

### Acceptance
- Checks receive only validated fixture exports.

### Allowed Paths
- src/**

{fixtures}### Checks
{checks}
"""


def _orchestrator(tmp_path: Path, gitrepo, spec, runtime, coder, *,
                  checks: list[str], fixtures: bool = True,
                  timeout: int = 60):
    guide = tmp_path / "guide.md"
    guide.write_text("# Guide\n")
    roadmap = tmp_path / "roadmap.md"
    declarations = "\n".join(f"- {check}" for check in checks)
    roadmap.write_text(ROADMAP.format(
        timeout=timeout,
        fixtures="### Fixtures\n- rustfs\n\n" if fixtures else "",
        checks=declarations,
    ))
    context = engine.WorkflowContext(
        gitrepo.root, roadmap, tmp_path / "state", guide=guide,
        fixture_specs={"rustfs": spec} if fixtures else {},
    )
    return engine.DefaultOrchestrator(context, coder=coder, fixture_runtime=runtime)


def _patch_scope(monkeypatch) -> None:
    monkeypatch.setattr(engine.base_reconciliation, "check_candidate", lambda *a, **k: None)
    monkeypatch.setattr(engine.base_reconciliation, "modified_paths", lambda *a, **k: {"src/file.py"})
    monkeypatch.setattr(engine, "validate_paths", lambda *a, **k: None)


def _begin(orchestrator, wt: Path, stage: str = "VERIFY") -> str:
    orchestrator.transition("P1", stage, "test")
    orchestrator._begin_attempt("P1", stage)
    orchestrator._capture_baseline("P1", wt)
    return orchestrator.entry("P1")["execution"]["id"]


def _finish(orchestrator, status: str = "SUCCEEDED") -> None:
    orchestrator._finish_attempt("P1", status)


def _verify(orchestrator, wt: Path):
    with engine.single_runner(orchestrator.state_dir):
        orchestrator.verify(orchestrator.config["prs"][0], wt)


def _pr(orchestrator):
    return orchestrator.config["prs"][0]


def _instance_bucket(state: Path, operation_id: str) -> tuple[str, str]:
    store = FixtureStore(state)
    operation = store.read_operation(operation_id)
    assert operation is not None
    instance_id = operation["instance_ids"][0]
    record = store.read_instance(instance_id)
    assert record is not None
    return instance_id, record["namespace"]


def _state_text(state: Path) -> str:
    parts = []
    for path in state.rglob("*"):
        if path.is_file():
            try:
                parts.append(path.read_text(encoding="utf-8"))
            except (UnicodeError, OSError):
                continue
    return "\n".join(parts)


def test_t0_owned_port_supplier_contract_uses_the_variable_tuple():
    seen: list[tuple[str, ...]] = []

    def supplier(variables: tuple[str, ...]) -> list[int]:
        seen.append(variables)
        return unique_ports(len(variables))

    allocator = TrustedBindingAllocator(supplier)
    ports = allocator._supplied_ports(("RUSTFS_CONSOLE_PORT", "RUSTFS_PORT"))
    assert seen == [("RUSTFS_CONSOLE_PORT", "RUSTFS_PORT")]
    assert len(ports) == 2
    assert len(set(ports)) == 2
    assert all(isinstance(port, int) and 1 <= port <= 65535 for port in ports)


# ---------------------------------------------------------------------------
# T1: fresh operation and allocation per VERIFY attempt
# ---------------------------------------------------------------------------


def test_t1_verify_attempts_use_fresh_operations_and_namespaces(tmp_path, monkeypatch):
    _patch_scope(monkeypatch)
    check = _py(
        "import os; assert os.environ.get('FIXTURE_BUCKET'); "
        "assert os.environ.get('UNRELATED_SENTINEL') == 'unrelated-sentinel'; print('ok')"
    )
    with HealthServer() as health:
        provider = FakeExternalProvider()
        gitrepo = make_repo(tmp_path)
        runtime = _runtime(tmp_path, gitrepo, provider, _ambient(health.endpoint))
        coder = RecordingCoder()
        orchestrator = _orchestrator(
            tmp_path, gitrepo, _spec(), runtime, coder, checks=[check],
        )
        coding_id = _begin(orchestrator, gitrepo.root, "CODE")
        with engine.single_runner(orchestrator.state_dir):
            orchestrator._coding(gitrepo.root, "P1", "code", "implement")
        _finish(orchestrator)
        verify_one = _begin(orchestrator, gitrepo.root)
        _verify(orchestrator, gitrepo.root)
        _finish(orchestrator)
        verify_two = _begin(orchestrator, gitrepo.root)
        _verify(orchestrator, gitrepo.root)
        _finish(orchestrator)

    assert len({coding_id, verify_one, verify_two}) == 3
    observations = []
    for attempt_id, stage in ((coding_id, "CODE"), (verify_one, "VERIFY"), (verify_two, "VERIFY")):
        store = FixtureStore(tmp_path / "state")
        operation = store.read_operation(attempt_id)
        assert operation is not None
        assert operation["stage"] == stage
        assert operation["phase"] == FixturePhase.CLEANED.value
        instance_id, namespace = _instance_bucket(tmp_path / "state", attempt_id)
        observations.append((attempt_id, instance_id, namespace))
    assert len({item[1] for item in observations}) == 3
    assert len({item[2] for item in observations}) == 3
    assert [call[0] for call in provider.calls] == [
        "validate", "provision", "ready",
    ] * 3
    entry = orchestrator.entry("P1")
    assert entry["latest_verify_attempt"] == verify_two
    assert entry["execution"]["fixture_operation"]["operation_id"] == verify_two
    assert entry["execution"]["fixture_operation"]["phase"] == FixturePhase.CLEANED.value


# ---------------------------------------------------------------------------
# T2: all pre-check refusals leave zero check effects
# ---------------------------------------------------------------------------


def _check_marker(path: Path) -> str:
    return _py(f"import pathlib; pathlib.Path({str(path)!r}).write_text('ran')")


def test_t2_export_collision_and_missing_definition_prevent_provider_and_checks(
    tmp_path, monkeypatch,
):
    _patch_scope(monkeypatch)
    marker = tmp_path / "collision-marker"
    with HealthServer() as health:
        provider = FakeExternalProvider()
        gitrepo = make_repo(tmp_path)
        _runtime(tmp_path, gitrepo, provider, _ambient(health.endpoint))
        base = _spec()
        collision = replace(
            base,
            exports={
                **base.exports,
                "CODEGRINDER_FIXTURE_PROBE_URL": base.exports["FIXTURE_BUCKET"],
            },
        )
        ambient = {
            **_ambient(health.endpoint),
            "CODEGRINDER_FIXTURE_PROBE_URL": health.endpoint,
        }
        # The reserved probe control is rejected before any provider effect.
        collision_case = tmp_path / "collision"
        collision_case.mkdir()
        colliding_runtime = _runtime(collision_case, gitrepo, provider, ambient)
        orchestrator = _orchestrator(
            collision_case, gitrepo, collision, colliding_runtime,
            RecordingCoder(), checks=[_check_marker(marker)],
        )
        _begin(orchestrator, gitrepo.root)
        with pytest.raises(engine.StepExecutionError, match="FIXTURE_CONFIG_INVALID"):
            _verify(orchestrator, gitrepo.root)
        assert provider.calls == []
        assert not marker.exists()
        assert not list(orchestrator.artifact("P1").rglob("check-0.json"))

        # A missing selected definition is refused before provider effects too.
        missing_runtime = _runtime(tmp_path, gitrepo, provider, _ambient(health.endpoint))
        missing = _orchestrator(
            tmp_path, gitrepo, base, missing_runtime, RecordingCoder(),
            checks=[_check_marker(marker)],
        )
        missing.context = engine.WorkflowContext(
            gitrepo.root, tmp_path / "roadmap.md", tmp_path / "state",
            guide=tmp_path / "guide.md", fixture_specs={},
        )
        _begin(missing, gitrepo.root)
        with pytest.raises(engine.StepExecutionError, match="FIXTURE_CONFIG_INVALID"):
            _verify(missing, gitrepo.root)
        assert provider.calls == []
        assert not marker.exists()


def test_t2_selected_definition_id_must_match_before_any_effect(tmp_path, monkeypatch):
    """A malformed test definition cannot be smuggled past the shared guard."""
    for wrong_id in ("rustfs-verify", "rustfs-cleanup"):
        with pytest.raises(fixture_coding.FixtureCodingError) as excinfo:
            fixture_coding._selected_specs(
                ["rustfs"], {"rustfs": spec_for(wrong_id)},
            )
        assert excinfo.value.code == "FIXTURE_CONFIG_INVALID"
    matched = fixture_coding._selected_specs(
        ["rustfs"], {"rustfs": spec_for("rustfs")},
    )
    assert [(fixture_id, spec.fixture_id) for fixture_id, spec in matched] == [
        ("rustfs", "rustfs"),
    ]

    _patch_scope(monkeypatch)
    marker = tmp_path / "mismatch-marker"
    provider = FakeExternalProvider()
    gitrepo = make_repo(tmp_path)
    runtime = _runtime(
        tmp_path, gitrepo, provider, _ambient("http://127.0.0.1:1"),
    )
    orchestrator = _orchestrator(
        tmp_path, gitrepo, spec_for("rustfs-verify"), runtime, RecordingCoder(),
        checks=[_check_marker(marker)],
    )
    assert spec_for("rustfs-verify").fixture_id == "rustfs-verify"
    _begin(orchestrator, gitrepo.root)
    with pytest.raises(engine.StepExecutionError, match="FIXTURE_CONFIG_INVALID"):
        _verify(orchestrator, gitrepo.root)
    assert provider.calls == []
    assert not marker.exists()
    assert not list(orchestrator.artifact("P1").rglob("check-0.json"))


def test_t2_probe_failure_and_probe_only_policy_prevent_checks(tmp_path, monkeypatch):
    _patch_scope(monkeypatch)
    marker = tmp_path / "probe-marker"
    provider = FakeExternalProvider()
    gitrepo = make_repo(tmp_path)
    runtime = _runtime(tmp_path, gitrepo, provider, _ambient("http://127.0.0.1:1"))
    orchestrator = _orchestrator(
        tmp_path, gitrepo, _spec(), runtime, RecordingCoder(),
        checks=[_check_marker(marker)],
    )
    _begin(orchestrator, gitrepo.root)
    with pytest.raises(engine.StepExecutionError):
        _verify(orchestrator, gitrepo.root)
    assert [call[0] for call in provider.calls] == ["validate", "provision", "ready"]
    assert not marker.exists()
    execution = orchestrator.entry("P1")["execution"]
    assert execution["fixture_verify_failure"]["code"] == "FIXTURE_QUALIFICATION_FAILED"
    operation = FixtureStore(tmp_path / "state").read_operation(execution["id"])
    assert operation["phase"] == FixturePhase.CLEANED.value
    assert not list(orchestrator.artifact("P1").rglob("check-0.json"))

    probe_only = parse_fixture_specs({"rustfs": {
        "provider": "external",
        "startup_timeout_seconds": 60,
        "settings": {
            "environment": ["FIXTURE_ENDPOINT"],
            "isolation": {"mode": "probe-only"},
        },
        "readiness": {"type": "http", "endpoint": "${env.FIXTURE_ENDPOINT}"},
        "exports": {},
    }})["rustfs"]
    probe_ambient = {"FIXTURE_ENDPOINT": "http://127.0.0.1:1"}
    case = tmp_path / "probe-only"
    case.mkdir()
    probe_provider = FakeExternalProvider()
    probe_repo = make_repo(case)
    probe_runtime = _runtime(case, probe_repo, probe_provider, probe_ambient)
    probe_orch = _orchestrator(
        case, probe_repo, probe_only, probe_runtime, RecordingCoder(),
        checks=[_check_marker(marker)],
    )
    _begin(probe_orch, probe_repo.root)
    with pytest.raises(engine.StepExecutionError, match="FIXTURE_CONFIG_INVALID"):
        _verify(probe_orch, probe_repo.root)
    assert probe_provider.calls == []
    assert not marker.exists()


# ---------------------------------------------------------------------------
# T3/T4: real ordered child, negative continuation, unclassified stop, coverage
# ---------------------------------------------------------------------------


def test_t3_ordered_checks_continue_negative_and_stop_unclassified(tmp_path, monkeypatch):
    _patch_scope(monkeypatch)
    sequence = tmp_path / "sequence"
    negative = _py(
        "import pathlib, sys; "
        f"pathlib.Path({str(sequence)!r}).write_text('1'); "
        "sys.stderr.write('AssertionError: expected failure\\n'); sys.exit(1)"
    )
    positive = _py(
        "import os, pathlib; "
        f"pathlib.Path({str(sequence)!r}).write_text(pathlib.Path({str(sequence)!r}).read_text() + '2'); "
        "assert os.environ['FIXTURE_BUCKET']; assert os.environ['UNRELATED_SENTINEL'] == 'unrelated-sentinel'; "
        "print('second')"
    )
    with HealthServer() as health:
        provider = FakeExternalProvider()
        gitrepo = make_repo(tmp_path)
        runtime = _runtime(tmp_path, gitrepo, provider, _ambient(health.endpoint))
        orchestrator = _orchestrator(
            tmp_path, gitrepo, _spec(), runtime, RecordingCoder(),
            checks=[negative, positive],
        )
        attempt_id = _begin(orchestrator, gitrepo.root)
        _verify(orchestrator, gitrepo.root)
        _finish(orchestrator)

    assert sequence.read_text() == "12"
    assert orchestrator.entry("P1")["stage"] == "REPLAN"
    folder = orchestrator.artifact("P1") / f"verify-{attempt_id}"
    first = json.loads((folder / "check-0.json").read_text())
    second = json.loads((folder / "check-1.json").read_text())
    assert (first["classification"], first["reason"]) == ("NEGATIVE", "CHECK_FAILED")
    assert (second["classification"], second["reason"]) == ("PASS", "CHECK_PASSED")
    assert (folder / "check-0.stdout").read_text() == ""
    assert (folder / "check-1.stdout").read_text() == "second\n"
    assert "AssertionError" not in (folder / "check-1.stderr").read_text()

    # An unclassified result stops the sequence and never launches check 2.
    stop_marker = tmp_path / "stop-marker"
    unclassified = _py(
        "import sys; sys.stderr.write('Unexpected harness output\\n'); sys.exit(2)"
    )
    after = _check_marker(stop_marker)
    case = tmp_path / "unclassified"
    case.mkdir()
    stop_repo = make_repo(case)
    stop_provider = FakeExternalProvider()
    with HealthServer() as stop_health:
        stop_runtime = _runtime(case, stop_repo, stop_provider, _ambient(stop_health.endpoint))
        stop_orch = _orchestrator(
            case, stop_repo, _spec(), stop_runtime, RecordingCoder(),
            checks=[unclassified, after],
        )
        stop_id = _begin(stop_orch, stop_repo.root)
        with pytest.raises(engine.StepExecutionError, match="VERIFY_CHECK_UNCLASSIFIED"):
            _verify(stop_orch, stop_repo.root)
    assert not stop_marker.exists()
    failure = stop_orch.entry("P1")["execution"]["verify_failure"]
    assert failure == {"index": 0, "exit_code": 2, "reason": "VERIFY_CHECK_UNCLASSIFIED"}
    assert (stop_orch.artifact("P1") / f"verify-{stop_id}" / "check-0.json").exists()
    assert not (stop_orch.artifact("P1") / f"verify-{stop_id}" / "check-1.json").exists()
    assert stop_orch.entry("P1")["stage"] == "VERIFY"


def test_t4_existing_coverage_classifier_is_preserved(tmp_path, monkeypatch):
    _patch_scope(monkeypatch)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    cargo = bin_dir / "cargo"
    cargo.write_text(
        "#!/bin/sh\n"
        "cat >&2 <<'EOF'\n"
        "Filename Regions Missed Regions Cover Functions Missed Functions Executed "
        "Lines Missed Lines Cover\n"
        "TOTAL 10 2 80.00% 4 1 75.00% 10 3 70.00%\n"
        "EOF\n"
        "exit 1\n"
    )
    cargo.chmod(0o755)
    with HealthServer() as health:
        ambient = {**_ambient(health.endpoint), "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}
        provider = FakeExternalProvider()
        gitrepo = make_repo(tmp_path)
        runtime = _runtime(tmp_path, gitrepo, provider, ambient)
        orchestrator = _orchestrator(
            tmp_path, gitrepo, _spec(), runtime, RecordingCoder(),
            checks=["cargo llvm-cov --fail-under-lines 90"],
        )
        attempt_id = _begin(orchestrator, gitrepo.root)
        _verify(orchestrator, gitrepo.root)
        _finish(orchestrator)

    metadata = json.loads(
        (orchestrator.artifact("P1") / f"verify-{attempt_id}" / "check-0.json").read_text()
    )
    assert metadata["classification"] == "NEGATIVE"
    assert metadata["reason"] == "COVERAGE_BELOW_THRESHOLD"
    feedback = json.loads(
        (orchestrator.artifact("P1") / "feedback-1.json").read_text()
    )
    finding = feedback["findings"][0]
    assert finding["coverage"]["required_percent"] == "90"
    assert finding["coverage"]["reported_percent"] == "70.00%"
    assert finding["reason"] == "COVERAGE_BELOW_THRESHOLD"
    assert orchestrator.config["prs"][0]["checks"] == ["cargo llvm-cov --fail-under-lines 90"]


# ---------------------------------------------------------------------------
# T5: credential sentinel is redacted from every retained artifact
# ---------------------------------------------------------------------------


def test_t5_printed_fixture_secret_is_absent_from_retained_evidence(tmp_path, monkeypatch):
    _patch_scope(monkeypatch)
    sentinel = "fixture-secret-sentinel-6f3487"
    ambient = {**_ambient("http://127.0.0.1:1"), "FIXTURE_SECRET_KEY": sentinel}
    check = _py(
        "import os, sys; "
        "assert os.environ['FIXTURE_SECRET_KEY'].startswith('fixture-secret-'); "
        "assert os.environ['FIXTURE_BUCKET']; "
        "print('stdout-' + os.environ['FIXTURE_SECRET_KEY']); "
        "sys.stderr.write('stderr-' + os.environ['FIXTURE_SECRET_KEY'] + '\\n'); "
        "sys.stderr.write('AssertionError: printed secret\\n'); sys.exit(1)"
    )
    with HealthServer() as health:
        ambient["FIXTURE_ENDPOINT"] = health.endpoint
        provider = FakeExternalProvider()
        gitrepo = make_repo(tmp_path)
        runtime = _runtime(tmp_path, gitrepo, provider, ambient)
        orchestrator = _orchestrator(
            tmp_path, gitrepo, _spec(), runtime, RecordingCoder(), checks=[check],
        )
        attempt_id = _begin(orchestrator, gitrepo.root)
        _verify(orchestrator, gitrepo.root)
        _finish(orchestrator)

    folder = orchestrator.artifact("P1") / f"verify-{attempt_id}"
    stdout = (folder / "check-0.stdout").read_text()
    stderr = (folder / "check-0.stderr").read_text()
    assert "[REDACTED]" in stdout and "[REDACTED]" in stderr
    assert sentinel not in stdout and sentinel not in stderr
    assert sentinel not in _state_text(tmp_path / "state")
    assert sentinel not in json.dumps(orchestrator.entry("P1"))
    assert sentinel not in json.dumps(orchestrator.entry("P1")["execution"]["fixture_operation"])
    assert os.environ.get("FIXTURE_SECRET_KEY") != sentinel
    assert orchestrator.entry("P1")["stage"] == "REPLAN"


# ---------------------------------------------------------------------------
# T6: timeout, surviving descendant and cleanup failure never pass VERIFY
# ---------------------------------------------------------------------------


def test_t6_timeout_and_surviving_descendant_retain_uncertain_evidence(
    tmp_path, monkeypatch,
):
    _patch_scope(monkeypatch)
    pid_file = tmp_path / "check-child.pid"
    sleeper = _py(
        "import os, pathlib, subprocess, sys, time; "
        f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid())); "
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
        "time.sleep(30)"
    )
    child_pid = None
    try:
        with HealthServer() as health:
            provider = FakeExternalProvider()
            gitrepo = make_repo(tmp_path)
            runtime = _runtime(tmp_path, gitrepo, provider, _ambient(health.endpoint))
            orchestrator = _orchestrator(
                tmp_path, gitrepo, _spec(), runtime, RecordingCoder(),
                checks=[sleeper], timeout=1,
            )
            attempt_id = _begin(orchestrator, gitrepo.root)
            with pytest.raises(engine.StepExecutionError):
                _verify(orchestrator, gitrepo.root)
            _finish(orchestrator, "FAILED")
        assert pid_file.exists()
        child_pid = int(pid_file.read_text())
        entry = orchestrator.entry("P1")
        assert entry["stage"] == "VERIFY"
        assert not any(
            item.get("verdict") == "CHECKS_PASSED" for item in entry.get("step_results", [])
        )
        operation = FixtureStore(tmp_path / "state").read_operation(attempt_id)
        assert operation["phase"] == FixturePhase.UNCERTAIN.value
        assert operation["workload"]["launched"] is True
        assert operation["workload"]["process"]["pid"] > 0
        assert process_status(operation["workload"]["process"]) == "ACTIVE"
        assert entry["execution"]["fixture_operation"]["phase"] == FixturePhase.UNCERTAIN.value
        assert "FIXTURE_WORKLOAD" in json.dumps(entry["execution"]["fixture_verify_failure"])
        assert "latest_verify_attempt" not in entry
    finally:
        if child_pid is not None:
            try:
                os.killpg(child_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


def test_t6_cleanup_failure_never_produces_passed_or_publication(tmp_path, monkeypatch):
    _patch_scope(monkeypatch)

    def failed_cleanup(**kwargs):
        operation = kwargs["operation"]
        operation["phase"] = FixturePhase.UNCERTAIN.value
        return fixture_lifecycle._CleanupReport(
            FixturePhase.UNCERTAIN.value,
            retained_instance_ids=list(operation["instance_ids"]),
            code="FIXTURE_CLEANUP_INCOMPLETE",
        )

    monkeypatch.setattr(fixture_lifecycle, "_cleanup_operation", failed_cleanup)
    with HealthServer() as health:
        provider = FakeExternalProvider()
        gitrepo = make_repo(tmp_path)
        runtime = _runtime(tmp_path, gitrepo, provider, _ambient(health.endpoint))
        orchestrator = _orchestrator(
            tmp_path, gitrepo, _spec(), runtime, RecordingCoder(),
            checks=[_py("print('would pass')")],
        )
        attempt_id = _begin(orchestrator, gitrepo.root)
        with pytest.raises(engine.StepExecutionError):
            _verify(orchestrator, gitrepo.root)
        _finish(orchestrator, "FAILED")
    entry = orchestrator.entry("P1")
    assert entry["stage"] == "VERIFY"
    assert not any(
        item.get("verdict") == "CHECKS_PASSED" for item in entry.get("step_results", [])
    )
    assert all(item.get("to") != "PUBLISH" for item in entry.get("history", []))
    operation = FixtureStore(tmp_path / "state").read_operation(attempt_id)
    assert operation["phase"] in (
        FixturePhase.QUIESCING.value,
        FixturePhase.CLEANUP_PENDING.value,
        FixturePhase.UNCERTAIN.value,
    )
    assert operation["phase"] != FixturePhase.CLEANED.value
    assert operation["workload"]["launched"] is True
    assert operation["workload"]["process"]["pid"] > 0
    assert ("destroy", "rustfs") not in provider.calls


# ---------------------------------------------------------------------------
# T7: fixture-free VERIFY retains the existing direct path
# ---------------------------------------------------------------------------


def _fixture_free(tmp_path: Path, monkeypatch, checks: list[str], *, timeout: int = 60):
    _patch_scope(monkeypatch)
    provider = FakeExternalProvider()
    gitrepo = make_repo(tmp_path)
    spec = _spec()
    orchestrator = _orchestrator(
        tmp_path, gitrepo, spec, None, RecordingCoder(),
        checks=checks, fixtures=False, timeout=timeout,
    )
    return orchestrator, gitrepo, provider


def test_t7_fixture_free_verify_pass_negative_environment_and_host_only(
    tmp_path, monkeypatch,
):
    pass_marker = tmp_path / "direct-pass"
    orchestrator, gitrepo, provider = _fixture_free(
        tmp_path / "pass",
        monkeypatch,
        [_check_marker(pass_marker), "host-only: " + _py("print('host')")],
    )
    attempt_id = _begin(orchestrator, gitrepo.root)
    _verify(orchestrator, gitrepo.root)
    _finish(orchestrator)
    assert pass_marker.exists()
    assert orchestrator.entry("P1")["stage"] == "PUBLISH"
    assert provider.calls == []
    assert "fixture_operation" not in orchestrator.entry("P1")["execution"]
    folder = orchestrator.artifact("P1") / f"verify-{attempt_id}"
    host = json.loads((folder / "check-1.json").read_text())
    assert host["execution_scope"] == "host-only"
    assert host["command"].startswith(sys.executable)
    assert host["classification"] == "PASS"

    negative_case = tmp_path / "negative"
    negative_case.mkdir()
    orchestrator, gitrepo, provider = _fixture_free(
        negative_case, monkeypatch,
        [_py("import sys; sys.stderr.write('AssertionError: direct\\n'); sys.exit(1)")],
    )
    _begin(orchestrator, gitrepo.root)
    _verify(orchestrator, gitrepo.root)
    _finish(orchestrator)
    assert orchestrator.entry("P1")["stage"] == "REPLAN"
    assert provider.calls == []

    environment_case = tmp_path / "environment"
    environment_case.mkdir()
    orchestrator, gitrepo, provider = _fixture_free(
        environment_case, monkeypatch,
        [_py("import sys; sys.stderr.write('bash: uv: command not found\\n'); sys.exit(127)")],
    )
    attempt_id = _begin(orchestrator, gitrepo.root)
    with pytest.raises(engine.StepExecutionError, match="VERIFY_ENVIRONMENT_FAILURE"):
        _verify(orchestrator, gitrepo.root)
    assert orchestrator.entry("P1")["execution"]["verify_failure"] == {
        "index": 0, "exit_code": 127, "reason": "VERIFY_ENVIRONMENT_FAILURE",
    }
    assert orchestrator.entry("P1")["stage"] == "VERIFY"
    assert (orchestrator.artifact("P1") / f"verify-{attempt_id}" / "check-0.json").exists()
    assert provider.calls == []


def test_fixture_verify_artifact_validation_rejects_incomplete_and_escaped_records(tmp_path):
    from codegrinder.fixture_verify import (
        MANIFEST_NAME, RESULT_NAME, FixtureVerifyError, probe_environment_base,
        read_check_artifacts, redact_names, redact_values, secret_values,
        write_manifest,
    )

    assert redact_values("value secret value", ["secret"]) == "value [REDACTED] value"
    assert redact_values(None, ["secret"]) == ""
    spec = _spec()
    assert "FIXTURE_SECRET_KEY" in redact_names(["rustfs"], {"rustfs": spec})
    probe_base = probe_environment_base(
        ["rustfs"], {"rustfs": spec},
        {"FIXTURE_ENDPOINT": "http://x", "FIXTURE_SECRET_KEY": "s", "KEEP": "1"},
    )
    assert probe_base == {"KEEP": "1"}

    case = tmp_path / "artifacts"
    case.mkdir()
    folder = case / "verify-P1-00000001"
    folder.mkdir(mode=0o700)
    manifest_path = folder / MANIFEST_NAME
    result_path = folder / RESULT_NAME
    base = folder / "check-0"
    manifest = {
        "version": 1,
        "pr_id": "P1",
        "attempt_id": "P1-00000001",
        "worktree": str(tmp_path),
        "result_path": str(result_path),
        "timeout_seconds": 10,
        "redact_names": ["FIXTURE_SECRET_KEY"],
        "checks": [{
            "index": 0,
            "command": "true",
            "host_only": False,
            "metadata_path": str(base.with_suffix(".json")),
            "stdout_path": str(base.with_suffix(".stdout")),
            "stderr_path": str(base.with_suffix(".stderr")),
        }],
    }
    write_manifest(manifest_path, manifest)
    result_path.write_text(json.dumps({
        "version": 1,
        "status": "COMPLETE",
        "checks": [{
            "index": 0, "exit_code": 0, "classification": "PASS",
            "reason": "CHECK_PASSED",
        }],
    }))
    base.with_suffix(".stdout").write_text("secret\n")
    base.with_suffix(".stderr").write_text("")
    base.with_suffix(".json").write_text(json.dumps({
        "index": 0, "command": "true", "exit_code": 0,
        "classification": "PASS", "reason": "CHECK_PASSED",
        "stdout_path": str(base.with_suffix(".stdout")),
        "stderr_path": str(base.with_suffix(".stderr")),
    }))
    artifacts, summary = read_check_artifacts(
        manifest_path, ambient={"FIXTURE_SECRET_KEY": "secret"},
    )
    assert summary["status"] == "COMPLETE"
    assert artifacts[0].stdout == "[REDACTED]\n"
    assert (base.with_suffix(".stdout")).read_text() == "[REDACTED]\n"
    from codegrinder.fixture_provider import FixtureConnection

    assert set(secret_values(
        ["rustfs"], {"rustfs": spec},
        [FixtureConnection({"A": "one", "B": "two"})],
        {},
    )) == {"one", "two"}

    result_path.write_text(json.dumps({
        "version": 1, "status": "COMPLETE", "checks": [],
    }))
    with pytest.raises(FixtureVerifyError, match="incomplete"):
        read_check_artifacts(manifest_path)

    result_path.write_text(json.dumps({
        "version": 1, "status": "FAILED", "failure_reason": "CHECK_FAILED",
        "checks": [{
            "index": 0, "exit_code": 1, "classification": "NEGATIVE",
            "reason": "CHECK_FAILED",
        }],
    }))
    base.with_suffix(".json").write_text(json.dumps({
        "index": 0, "command": "true", "exit_code": 1,
        "classification": "NEGATIVE", "reason": "CHECK_FAILED",
        "stdout_path": str(base.with_suffix(".stdout")),
        "stderr_path": str(base.with_suffix(".stderr")),
    }))
    with pytest.raises(FixtureVerifyError, match="unclassified"):
        read_check_artifacts(manifest_path)

    escaped = dict(manifest, checks=[dict(manifest["checks"][0], metadata_path="/etc/passwd")])
    write_manifest(manifest_path, escaped)
    with pytest.raises(FixtureVerifyError, match="escapes"):
        read_check_artifacts(manifest_path)

    manifest_path.write_text("{")
    with pytest.raises(FixtureVerifyError, match="malformed"):
        read_check_artifacts(manifest_path)

    missing_manifest = tmp_path / "missing" / MANIFEST_NAME
    missing_manifest.parent.mkdir()
    with pytest.raises(FixtureVerifyError, match="unavailable"):
        read_check_artifacts(missing_manifest)


def test_fixture_verify_worker_bounded_child_helpers(tmp_path):
    from codegrinder import fixture_verify_worker as worker

    assert worker._redact("a secret b", ("secret",)) == "a [REDACTED] b"
    assert worker._classification("true", 0, "", "", None) == ("PASS", "CHECK_PASSED")
    assert worker._classification(
        "true", None, "", "", "VERIFY_RUNNER_FAILED",
    ) == ("ENVIRONMENT", "VERIFY_RUNNER_FAILED")
    assert worker._classification(
        "true", 1, "", "AssertionError: failed\n", None,
    ) == ("NEGATIVE", "CHECK_FAILED")
    exit_code, stdout, stderr, failure = worker._run_check(
        f"{sys.executable} -c \"print('child')\"", str(tmp_path), 20,
    )
    assert (exit_code, stdout, stderr, failure) == (0, b"child\n", b"", None)
    exit_code, _stdout, _stderr, failure = worker._run_check(
        f"{sys.executable} -c \"import time; time.sleep(5)\"", str(tmp_path), 1,
    )
    assert exit_code is None
    assert failure == "VERIFY_RUNNER_FAILED"
    with pytest.raises(SystemExit):
        worker._read_manifest(tmp_path / "absent")


def test_fixture_verify_worker_main_writes_complete_and_failed_summary(
    tmp_path, monkeypatch,
):
    from codegrinder import fixture_verify_worker as worker
    from codegrinder.fixture_verify import MANIFEST_NAME, write_manifest

    folder = tmp_path / "verify-P1-00000002"
    folder.mkdir(mode=0o700)
    manifest_path = folder / MANIFEST_NAME
    result_path = folder / "result.json"

    def manifest(checks):
        base = folder / "check"
        return {
            "version": 1,
            "pr_id": "P1",
            "attempt_id": "P1-00000002",
            "worktree": str(tmp_path),
            "result_path": str(result_path),
            "timeout_seconds": 20,
            "redact_names": ["FIXTURE_SECRET_KEY"],
            "checks": [
                {
                    "index": index,
                    "command": command,
                    "host_only": False,
                    "metadata_path": str(base) + f"-{index}.json",
                    "stdout_path": str(base) + f"-{index}.stdout",
                    "stderr_path": str(base) + f"-{index}.stderr",
                }
                for index, command in enumerate(checks)
            ],
        }

    passing = _py("print('child output')")
    negative = _py(
        "import sys; sys.stderr.write('AssertionError: expected\\n'); sys.exit(1)"
    )
    write_manifest(manifest_path, manifest([passing, negative]))
    monkeypatch.setattr(sys, "argv", ["fixture_verify_worker", str(manifest_path)])
    assert worker.main() == 0
    summary = json.loads(result_path.read_text())
    assert summary["status"] == "COMPLETE"
    assert [item["classification"] for item in summary["checks"]] == ["PASS", "NEGATIVE"]
    assert json.loads((folder / "check-0.json").read_text())["reason"] == "CHECK_PASSED"
    assert json.loads((folder / "check-1.json").read_text())["reason"] == "CHECK_FAILED"

    unclassified = _py("import sys; sys.stderr.write('Unexpected\\n'); sys.exit(2)")
    write_manifest(manifest_path, manifest([unclassified, passing]))
    assert worker.main() == 1
    summary = json.loads(result_path.read_text())
    assert summary["status"] == "FAILED"
    assert summary["failure_reason"] == "VERIFY_CHECK_UNCLASSIFIED"
    assert len(summary["checks"]) == 1

    malformed = dict(manifest([passing]))
    malformed.pop("checks")
    write_manifest(manifest_path, malformed)
    assert worker.main() == 2
    monkeypatch.setattr(sys, "argv", ["fixture_verify_worker"])
    assert worker.main() == 2


def test_fixture_verify_artifact_validation_shapes_fail_closed(tmp_path):
    from codegrinder.fixture_verify import (
        MANIFEST_NAME, RESULT_NAME, FixtureVerifyError, read_check_artifacts,
        write_manifest,
    )

    folder = tmp_path / "verify-P1-00000003"
    folder.mkdir(mode=0o700)
    manifest_path = folder / MANIFEST_NAME
    result_path = folder / RESULT_NAME
    base = folder / "check-0"
    manifest = {
        "version": 1,
        "pr_id": "P1",
        "attempt_id": "P1-00000003",
        "worktree": str(tmp_path),
        "result_path": str(result_path),
        "timeout_seconds": 10,
        "redact_names": [],
        "checks": [{
            "index": 0,
            "command": "true",
            "host_only": False,
            "metadata_path": str(base.with_suffix(".json")),
            "stdout_path": str(base.with_suffix(".stdout")),
            "stderr_path": str(base.with_suffix(".stderr")),
        }],
    }
    metadata = {
        "index": 0, "command": "true", "exit_code": 0,
        "classification": "PASS", "reason": "CHECK_PASSED",
        "stdout_path": str(base.with_suffix(".stdout")),
        "stderr_path": str(base.with_suffix(".stderr")),
    }
    result = {
        "version": 1, "status": "COMPLETE",
        "checks": [{
            "index": 0, "exit_code": 0, "classification": "PASS",
            "reason": "CHECK_PASSED",
        }],
    }

    def reset(*, current_manifest=None, current_metadata=None, current_result=None):
        write_manifest(manifest_path, current_manifest or manifest)
        base.with_suffix(".json").write_text(json.dumps(
            current_metadata if current_metadata is not None else metadata
        ))
        base.with_suffix(".stdout").write_text("")
        base.with_suffix(".stderr").write_text("")
        result_path.write_text(json.dumps(
            current_result if current_result is not None else result
        ))

    cases = []
    cases.append(("result path", dict(manifest, result_path=str(folder / "other.json")),
                  None, None, "result path"))
    cases.append(("manifest version", dict(manifest, version=2), None, None, "manifest is malformed"))
    cases.append(("manifest entry", dict(manifest, checks=[{"index": 0}]), None, None,
                  "manifest entry"))
    cases.append(("result version", None, None,
                  dict(result, version=2), "child result is malformed"))
    cases.append(("failed empty", None, None,
                  {"version": 1, "status": "FAILED", "checks": []},
                  "failure result is incomplete"))
    cases.append(("failed unclassified", None, None,
                  {"version": 1, "status": "FAILED", "checks": [
                      dict(result["checks"][0], exit_code=1, classification="NEGATIVE",
                           reason="CHECK_FAILED")]},
                  "child failure is unclassified"))
    cases.append(("record malformed", None, None,
                  dict(result, checks=[dict(result["checks"][0], reason="UNKNOWN_REASON")]),
                  "check record is malformed"))
    cases.append(("metadata inconsistent", None, dict(metadata, command="false"), None,
                  "metadata is inconsistent"))
    cases.append(("failed negative", None,
                  dict(metadata, exit_code=1, classification="NEGATIVE", reason="CHECK_FAILED"),
                  {"version": 1, "status": "FAILED", "failure_reason": "CHECK_FAILED",
                   "checks": [dict(result["checks"][0], exit_code=1,
                                   classification="NEGATIVE", reason="CHECK_FAILED")]},
                  "child failure is unclassified"))
    cases.append(("failed inconsistent", None,
                  dict(metadata, exit_code=2, classification="ENVIRONMENT",
                       reason="VERIFY_ENVIRONMENT_FAILURE"),
                  {"version": 1, "status": "FAILED",
                   "failure_reason": "VERIFY_CHECK_UNCLASSIFIED",
                   "checks": [dict(result["checks"][0], exit_code=2,
                                   classification="ENVIRONMENT",
                                   reason="VERIFY_ENVIRONMENT_FAILURE")]},
                  "failure evidence is inconsistent"))
    for label, change_manifest, change_metadata, change_result, match in cases:
        reset(current_manifest=change_manifest, current_metadata=change_metadata,
              current_result=change_result)
        with pytest.raises(FixtureVerifyError, match=match):
            read_check_artifacts(manifest_path)

    # Missing files, malformed output and explicit byte bounds fail closed too.
    reset()
    base.with_suffix(".json").unlink()
    with pytest.raises(FixtureVerifyError, match="unavailable"):
        read_check_artifacts(manifest_path)
    reset()
    base.with_suffix(".stdout").unlink()
    with pytest.raises(FixtureVerifyError, match="output is unavailable"):
        read_check_artifacts(manifest_path)
    reset()
    base.with_suffix(".stdout").write_bytes(b"\xff")
    with pytest.raises(FixtureVerifyError, match="output is malformed"):
        read_check_artifacts(manifest_path)
    reset()
    result_path.write_text("x" * (64 * 1024 + 1))
    with pytest.raises(FixtureVerifyError, match="byte bound"):
        read_check_artifacts(manifest_path)
    reset()
    base.with_suffix(".stdout").write_text("x" * (4 * 1024 * 1024 + 1))
    with pytest.raises(FixtureVerifyError, match="byte bound"):
        read_check_artifacts(manifest_path)
    reset()
    result_path.write_text("[]")
    with pytest.raises(FixtureVerifyError, match="malformed"):
        read_check_artifacts(manifest_path)


def test_fixture_verify_worker_rejects_bad_manifests_and_bounds_output(tmp_path, monkeypatch):
    from codegrinder import fixture_verify_worker as worker

    huge = tmp_path / "huge.json"
    huge.write_bytes(b"{" + b" " * (worker._MAX_MANIFEST_BYTES + 1))
    with pytest.raises(SystemExit):
        worker._read_manifest(huge)
    malformed = tmp_path / "malformed.json"
    malformed.write_bytes(b"\xff")
    with pytest.raises(SystemExit):
        worker._read_manifest(malformed)
    nonobject = tmp_path / "nonobject.json"
    nonobject.write_text("[]")
    with pytest.raises(SystemExit):
        worker._read_manifest(nonobject)

    exit_code, _stdout, _stderr, failure = worker._run_check(
        f"{sys.executable} -c \"print('x')\"", str(tmp_path / "missing"), 5,
    )
    assert exit_code is None
    assert failure == "VERIFY_RUNNER_FAILED"

    overflow = tmp_path / "overflow"
    overflow.mkdir()
    exit_code, stdout, _stderr, failure = worker._run_check(
        f"{sys.executable} -c \"import sys; sys.stdout.write('x' * {worker._MAX_OUTPUT_BYTES + 1})\"",
        str(overflow), 30,
    )
    assert exit_code is None
    assert failure == "VERIFY_RUNNER_FAILED"
    assert len(stdout) <= worker._MAX_OUTPUT_BYTES

    def capture_failure(_process, _timeout):
        raise worker._CaptureFailure()

    monkeypatch.setattr(worker, "_pump", capture_failure)
    exit_code, _stdout, _stderr, failure = worker._run_check(
        f"{sys.executable} -c \"print('x')\"", str(overflow), 5,
    )
    assert exit_code is None
    assert failure == "VERIFY_RUNNER_FAILED"


def test_fixture_verify_worker_main_host_only_and_write_failures(tmp_path, monkeypatch):
    from codegrinder import fixture_verify_worker as worker
    from codegrinder.fixture_verify import MANIFEST_NAME, write_manifest

    folder = tmp_path / "verify-P1-00000004"
    folder.mkdir(mode=0o700)
    manifest_path = folder / MANIFEST_NAME
    result_path = folder / "result.json"
    base = folder / "check-0"
    manifest = {
        "version": 1,
        "pr_id": "P1",
        "attempt_id": "P1-00000004",
        "worktree": str(tmp_path),
        "result_path": str(result_path),
        "timeout_seconds": 20,
        "redact_names": [],
        "checks": [{
            "index": 0,
            "command": _py("print('host')"),
            "host_only": True,
            "metadata_path": str(base.with_suffix(".json")),
            "stdout_path": str(base.with_suffix(".stdout")),
            "stderr_path": str(base.with_suffix(".stderr")),
        }],
    }
    write_manifest(manifest_path, manifest)
    monkeypatch.setattr(sys, "argv", ["fixture_verify_worker", str(manifest_path)])
    assert worker.main() == 0
    metadata = json.loads(base.with_suffix(".json").read_text())
    assert metadata["execution_scope"] == "host-only"

    bad = dict(manifest, checks=[dict(manifest["checks"][0], index=1)])
    write_manifest(manifest_path, bad)
    assert worker.main() == 2
    bad = dict(manifest, checks=[dict(manifest["checks"][0], command=None)])
    write_manifest(manifest_path, bad)
    assert worker.main() == 2
    bad = dict(manifest, timeout_seconds=0)
    write_manifest(manifest_path, bad)
    assert worker.main() == 2
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory")
    write_manifest(manifest_path, dict(manifest, checks=[dict(
        manifest["checks"][0], stdout_path=str(blocker / "out"),
    )]))
    assert worker.main() == 2
    write_manifest(manifest_path, dict(manifest, result_path=str(blocker / "result")))
    assert worker.main() == 2


def test_fixture_verify_host_only_metadata_and_redaction_write_failure(tmp_path, monkeypatch):
    import codegrinder.fixture_verify as fixture_verify
    from codegrinder.fixture_verify import (
        MANIFEST_NAME, FixtureVerifyError, read_check_artifacts, write_manifest,
    )

    folder = tmp_path / "verify-P1-00000005"
    folder.mkdir(mode=0o700)
    manifest_path = folder / MANIFEST_NAME
    result_path = folder / "result.json"
    base = folder / "check-0"
    manifest = {
        "version": 1,
        "pr_id": "P1",
        "attempt_id": "P1-00000005",
        "worktree": str(tmp_path),
        "result_path": str(result_path),
        "redact_names": [],
        "checks": [{
            "index": 0,
            "command": "true",
            "host_only": True,
            "metadata_path": str(base.with_suffix(".json")),
            "stdout_path": str(base.with_suffix(".stdout")),
            "stderr_path": str(base.with_suffix(".stderr")),
        }],
    }
    metadata = {
        "index": 0, "command": "true", "exit_code": 0,
        "execution_scope": "host-only",
        "classification": "PASS", "reason": "CHECK_PASSED",
        "stdout_path": str(base.with_suffix(".stdout")),
        "stderr_path": str(base.with_suffix(".stderr")),
    }
    result = {
        "version": 1, "status": "COMPLETE",
        "checks": [{
            "index": 0, "exit_code": 0, "classification": "PASS",
            "reason": "CHECK_PASSED",
        }],
    }
    write_manifest(manifest_path, manifest)
    base.with_suffix(".json").write_text(json.dumps(metadata))
    base.with_suffix(".stdout").write_text("secret\n")
    base.with_suffix(".stderr").write_text("")
    result_path.write_text(json.dumps(result))
    artifacts, _summary = read_check_artifacts(manifest_path, secrets=("secret",))
    assert artifacts[0].host_only is True
    assert artifacts[0].stdout == "[REDACTED]\n"

    base.with_suffix(".stdout").write_text("secret-again\n")

    def fail_write(_path, _payload):
        raise OSError("injected redaction write failure")

    monkeypatch.setattr(fixture_verify, "_atomic_bytes", fail_write)
    with pytest.raises(FixtureVerifyError, match="could not be redacted"):
        read_check_artifacts(manifest_path, secrets=("secret-again",))


def test_fixture_verify_worker_pipe_faults_and_stderr_overflow(tmp_path, monkeypatch):
    from codegrinder import fixture_verify_worker as worker

    exit_code, _stdout, stderr, failure = worker._run_check(
        f"{sys.executable} -c \"import sys; sys.stderr.write('x' * {worker._MAX_OUTPUT_BYTES + 1})\"",
        str(tmp_path), 30,
    )
    assert exit_code is None
    assert failure == "VERIFY_RUNNER_FAILED"
    assert len(stderr) <= worker._MAX_OUTPUT_BYTES

    monkeypatch.setattr(worker.os, "read", lambda _fd, _size: (_ for _ in ()).throw(BlockingIOError()))
    exit_code, _stdout, _stderr, failure = worker._run_check("true", str(tmp_path), 1)
    assert exit_code is None
    assert failure == "VERIFY_RUNNER_FAILED"

    monkeypatch.setattr(worker.os, "read", lambda _fd, _size: (_ for _ in ()).throw(OSError("boom")))
    exit_code, _stdout, _stderr, failure = worker._run_check("true", str(tmp_path), 5)
    assert exit_code is None
    assert failure == "VERIFY_RUNNER_FAILED"
