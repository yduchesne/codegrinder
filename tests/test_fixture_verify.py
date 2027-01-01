"""Deterministic FIXTURE-04-B fixture-aware VERIFY tests.

The manager, journal, session, worker process and real child processes are
production code. The external fixture service and its HTTP health endpoint are
small deterministic test doubles; real rootless Podman/RustFS qualification is
the separate host-only end-to-end gate.
"""
from __future__ import annotations

import hashlib
import json
import os
import shlex
import signal
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from codegrinder import check_artifacts, engine, fixture_coding, fixture_lifecycle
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
    _reserved_artifact_namespace_spec,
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


@pytest.mark.parametrize("artifact_ambient", [False, True])
def test_controller_artifact_directory_export_refused_before_verify_effects(
    tmp_path, monkeypatch, artifact_ambient,
):
    _patch_scope(monkeypatch)
    marker = tmp_path / "controller-artifact-marker"
    secret = "controller-artifact-verify-secret-sentinel"
    case = tmp_path / f"reserved-artifact-{artifact_ambient}"
    case.mkdir()
    spec = _reserved_artifact_namespace_spec()
    assert spec.isolation is not None
    assert spec.isolation.namespace_export == check_artifacts.ENV
    with HealthServer() as health:
        ambient = {**_ambient(health.endpoint), "FIXTURE_SECRET_KEY": secret}
        if artifact_ambient:
            ambient[check_artifacts.ENV] = str(case / "stale-verify-artifacts")
        provider = FakeExternalProvider()
        gitrepo = make_repo(case)
        runtime = _runtime(case, gitrepo, provider, ambient)
        orchestrator = _orchestrator(
            case, gitrepo, spec, runtime, RecordingCoder(),
            checks=[_check_marker(marker)],
        )
        attempt_id = _begin(orchestrator, gitrepo.root)
        with pytest.raises(engine.StepExecutionError, match="FIXTURE_CONFIG_INVALID") as excinfo:
            _verify(orchestrator, gitrepo.root)
    assert excinfo.value.code == "FIXTURE_CONFIG_INVALID"
    assert excinfo.value.failure_category == "CONFIGURATION"
    assert "reserved" in str(excinfo.value)
    assert provider.calls == []
    assert not marker.exists()
    assert not list(orchestrator.artifact("P1").rglob("check-0.json"))
    assert FixtureStore(case / "state").read_operation(attempt_id) is None
    entry = orchestrator.entry("P1")
    assert entry["stage"] == "VERIFY"
    execution = entry["execution"]
    assert "fixture_operation" not in execution
    assert "fixture_verify_admission" not in execution
    assert "fixture_pre_admission_failure" not in execution
    assert "latest_verify_attempt" not in entry
    assert not any(
        item.get("verdict") == "CHECKS_PASSED"
        for item in entry.get("step_results", [])
    )
    assert not any(item.get("to") == "PUBLISH" for item in entry.get("history", []))
    assert secret not in json.dumps(entry)
    assert secret not in _state_text(case / "state")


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
    # VERIFY uses a login shell, whose system profile can replace the
    # inherited PATH. Select the deterministic test double in the command.
    check = f"export PATH={shlex.quote(str(bin_dir))}:$PATH && cargo llvm-cov --fail-under-lines 90"
    with HealthServer() as health:
        ambient = _ambient(health.endpoint)
        provider = FakeExternalProvider()
        gitrepo = make_repo(tmp_path)
        runtime = _runtime(tmp_path, gitrepo, provider, ambient)
        orchestrator = _orchestrator(
            tmp_path, gitrepo, _spec(), runtime, RecordingCoder(),
            checks=[check],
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
    assert orchestrator.config["prs"][0]["checks"] == [check]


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


def _result_report(outcome: str, exit_code: int, reason_code: str = "TEST_OUTCOME") -> dict:
    return {
        "version": 1,
        "outcome": outcome,
        "exit_code": exit_code,
        "reason_code": reason_code,
    }


def _result_check(
    report: dict | None, *, actual_exit: int, mode: int = 0o600,
    output: str = "opaque diagnostic line\n",
    stderr: str = "second opaque line\n", after: str = "",
) -> str:
    report_code = "None" if report is None else repr(report)
    lines = [
        "import json, os, pathlib, sys",
        "artifact = pathlib.Path(os.environ['CODEGRINDER_CHECK_ARTIFACT_DIR'])",
        f"report = {report_code}",
        "if report is not None:",
        "    tmp = artifact / 'result.tmp'",
        "    tmp.write_text(json.dumps(report))",
        f"    tmp.chmod({mode})",
        "    tmp.replace(artifact / 'result.json')",
        f"sys.stdout.write({output!r})",
        f"sys.stderr.write({stderr!r})",
    ]
    if after:
        lines.append(after)
    lines.append(f"sys.exit({actual_exit})")
    return _py("exec(" + repr("\n".join(lines)) + ")")


def _run_fixture_verify_case(
    tmp_path: Path, monkeypatch, name: str, checks: list[str], *,
    ambient_update: dict[str, str] | None = None, timeout: int = 60,
):
    _patch_scope(monkeypatch)
    case = tmp_path / name
    case.mkdir()
    error: engine.StepExecutionError | None = None
    with HealthServer() as health:
        ambient = _ambient(health.endpoint)
        ambient.update(ambient_update or {})
        provider = FakeExternalProvider()
        gitrepo = make_repo(case)
        runtime = _runtime(case, gitrepo, provider, ambient)
        orchestrator = _orchestrator(
            case, gitrepo, _spec(), runtime, RecordingCoder(),
            checks=checks, timeout=timeout,
        )
        attempt_id = _begin(orchestrator, gitrepo.root)
        try:
            _verify(orchestrator, gitrepo.root)
        except engine.StepExecutionError as exc:
            error = exc
        _finish(orchestrator, "FAILED" if error is not None else "SUCCEEDED")
    return orchestrator, attempt_id, error, case, provider


def test_v2_result_protocol_negative_continues_with_validated_evidence(tmp_path, monkeypatch):
    from codegrinder.step_results import classify_check_failure

    report = _result_report("TEST_FAILURE", 1, "ASSERTION_FAILED")
    output = "opaque diagnostic line\n"
    stderr = "second opaque line\n"
    assert classify_check_failure(1, output, stderr) == "UNKNOWN"
    marker = tmp_path / "second-check-ran"
    orchestrator, attempt_id, error, case, provider = _run_fixture_verify_case(
        tmp_path, monkeypatch, "v2-negative",
        [
            _result_check(report, actual_exit=1, output=output, stderr=stderr),
            _check_marker(marker),
        ],
    )
    assert error is None
    assert marker.exists()
    entry = orchestrator.entry("P1")
    assert entry["stage"] == "REPLAN"
    assert not any(item.get("verdict") == "CHECKS_PASSED" for item in entry.get("step_results", []))
    folder = orchestrator.artifact("P1") / f"verify-{attempt_id}"
    first = json.loads((folder / "check-0.json").read_text())
    second = json.loads((folder / "check-1.json").read_text())
    assert (first["classification"], first["reason"], first["exit_code"]) == (
        "NEGATIVE", "CHECK_FAILED", 1,
    )
    assert first["artifact_dir"] == str(folder / "check-0-artifacts")
    assert first["check_protocol"]["status"] == "VALID"
    assert first["check_protocol"]["report"] == report
    assert set(first["check_protocol"]["pin"]) == {"sha256", "size_bytes"}
    assert second["classification"] == "PASS"
    assert second["artifact_dir"] == str(folder / "check-1-artifacts")
    assert second["check_protocol"] == {"status": "ABSENT"}
    assert first["artifact_dir"] != second["artifact_dir"]
    assert (folder / "check-0-artifacts").stat().st_mode & 0o077 == 0
    assert (folder / "check-1-artifacts").stat().st_mode & 0o077 == 0
    assert (folder / "check-0.stdout").read_text() == output
    assert (folder / "check-0.stderr").read_text().endswith(stderr)
    assert not any(item.get("to") == "PUBLISH" for item in entry.get("history", []))


def test_v2_absent_report_and_invalid_reports_stop_without_next_launch(tmp_path, monkeypatch):
    from codegrinder.step_results import classify_check_failure

    output = "opaque diagnostic line\n"
    stderr = "second opaque line\n"
    assert classify_check_failure(2, output, stderr) == "UNKNOWN"

    # An absent report retains legacy classification: ambiguous exit 2 is UNKNOWN.
    marker_absent = tmp_path / "absent-next"
    orchestrator, attempt_id, error, _case, _provider = _run_fixture_verify_case(
        tmp_path, monkeypatch, "v2-absent",
        [
            _result_check(None, actual_exit=2, output=output, stderr=stderr),
            _check_marker(marker_absent),
        ],
    )
    assert isinstance(error, engine.StepExecutionError)
    assert error.code == "VERIFY_CHECK_UNCLASSIFIED"
    assert error.failure_category == "PROTOCOL"
    assert not marker_absent.exists()
    folder = orchestrator.artifact("P1") / f"verify-{attempt_id}"
    absent = json.loads((folder / "check-0.json").read_text())
    assert (absent["classification"], absent["reason"]) == (
        "UNKNOWN", "VERIFY_CHECK_UNCLASSIFIED",
    )
    assert absent["check_protocol"] == {"status": "ABSENT"}
    assert not (folder / "check-1.json").exists()
    assert orchestrator.entry("P1")["stage"] == "VERIFY"
    assert "latest_verify_attempt" not in orchestrator.entry("P1")

    # Invalid zero-exit evidence cannot pass and stops before the next check.
    marker_invalid = tmp_path / "invalid-zero-next"
    invalid_report = _result_report("TEST_FAILURE", 0, "CONTRADICTORY")
    orchestrator, attempt_id, error, _case, _provider = _run_fixture_verify_case(
        tmp_path, monkeypatch, "v2-invalid-zero",
        [
            _result_check(invalid_report, actual_exit=0, output="", stderr=""),
            _check_marker(marker_invalid),
        ],
    )
    assert isinstance(error, engine.StepExecutionError)
    assert error.code == "VERIFY_CHECK_UNCLASSIFIED"
    assert "VERIFY_CHECK_PROTOCOL_INVALID" != error.code
    assert not marker_invalid.exists()
    entry = orchestrator.entry("P1")
    assert entry["stage"] == "VERIFY"
    assert not any(item.get("verdict") == "CHECKS_PASSED" for item in entry.get("step_results", []))
    assert not any(item.get("to") == "PUBLISH" for item in entry.get("history", []))
    folder = orchestrator.artifact("P1") / f"verify-{attempt_id}"
    invalid = json.loads((folder / "check-0.json").read_text())
    assert (invalid["classification"], invalid["reason"]) == (
        "UNKNOWN", "VERIFY_CHECK_UNCLASSIFIED",
    )
    assert invalid["check_protocol"] == {"status": "INVALID"}
    assert not (folder / "check-1.json").exists()

    # A declared PASS with a nonzero actual exit remains invalid and cannot pass.
    marker_mismatch = tmp_path / "mismatch-next"
    pass_on_nonzero = _result_report("PASS", 0, "ALL_GOOD")
    orchestrator, attempt_id, error, _case, _provider = _run_fixture_verify_case(
        tmp_path, monkeypatch, "v2-mismatch",
        [
            _result_check(pass_on_nonzero, actual_exit=1, output="", stderr=""),
            _check_marker(marker_mismatch),
        ],
    )
    assert isinstance(error, engine.StepExecutionError)
    assert error.code == "VERIFY_CHECK_UNCLASSIFIED"
    assert not marker_mismatch.exists()
    folder = orchestrator.artifact("P1") / f"verify-{attempt_id}"
    mismatch = json.loads((folder / "check-0.json").read_text())
    assert mismatch["classification"] == "UNKNOWN"
    assert mismatch["check_protocol"] == {"status": "INVALID"}
    assert not (folder / "check-1.json").exists()


def test_v2_valid_pass_private_path_and_create_failure(tmp_path, monkeypatch):
    marker = tmp_path / "pass-next"
    report = _result_report("PASS", 0, "ALL_GOOD")
    orchestrator, attempt_id, error, _case, _provider = _run_fixture_verify_case(
        tmp_path, monkeypatch, "v2-pass",
        [
            _result_check(report, actual_exit=0, output="", stderr=""),
            _check_marker(marker),
        ],
    )
    assert error is None
    assert marker.exists()
    assert orchestrator.entry("P1")["stage"] == "PUBLISH"
    assert orchestrator.entry("P1")["latest_verify_attempt"] == attempt_id
    folder = orchestrator.artifact("P1") / f"verify-{attempt_id}"
    first = json.loads((folder / "check-0.json").read_text())
    assert (first["classification"], first["reason"]) == ("PASS", "CHECK_PASSED")
    assert first["check_protocol"]["status"] == "VALID"
    assert first["check_protocol"]["report"] == report
    assert json.loads((folder / "check-1.json").read_text())["classification"] == "PASS"

    # A non-private zero-exit report is invalid evidence and cannot qualify.
    marker_private = tmp_path / "private-next"
    orchestrator, attempt_id, error, _case, _provider = _run_fixture_verify_case(
        tmp_path, monkeypatch, "v2-nonprivate",
        [
            _result_check(report, actual_exit=0, mode=0o644, output="", stderr=""),
            _check_marker(marker_private),
        ],
    )
    assert isinstance(error, engine.StepExecutionError)
    assert error.code == "VERIFY_CHECK_UNCLASSIFIED"
    assert not marker_private.exists()
    assert orchestrator.entry("P1")["stage"] == "VERIFY"
    folder = orchestrator.artifact("P1") / f"verify-{attempt_id}"
    unsafe = json.loads((folder / "check-0.json").read_text())
    assert unsafe["classification"] == "UNKNOWN"
    assert unsafe["check_protocol"] == {"status": "INVALID"}

    # A pre-existing artifact directory prevents the check launch entirely.
    marker_create = tmp_path / "create-failed"
    _patch_scope(monkeypatch)
    case = tmp_path / "v2-create-failure"
    case.mkdir()
    with HealthServer() as health:
        provider = FakeExternalProvider()
        gitrepo = make_repo(case)
        runtime = _runtime(case, gitrepo, provider, _ambient(health.endpoint))
        orchestrator = _orchestrator(
            case, gitrepo, _spec(), runtime, RecordingCoder(),
            checks=[_check_marker(marker_create)],
        )
        attempt_id = _begin(orchestrator, gitrepo.root)
        verify_dir = orchestrator.artifact("P1") / f"verify-{attempt_id}"
        verify_dir.mkdir(mode=0o700)
        (verify_dir / "check-0-artifacts").mkdir(mode=0o700)
        with pytest.raises(engine.StepExecutionError, match="VERIFY_RUNNER_FAILED"):
            _verify(orchestrator, gitrepo.root)
        _finish(orchestrator, "FAILED")
    assert not marker_create.exists()
    stage_entry = orchestrator.entry("P1")
    assert stage_entry["stage"] == "VERIFY"
    assert not any(item.get("verdict") == "CHECKS_PASSED"
                   for item in stage_entry.get("step_results", []))
    assert not any(item.get("to") == "PUBLISH" for item in stage_entry.get("history", []))
    failed = json.loads((verify_dir / "check-0.json").read_text())
    assert (failed["exit_code"], failed["classification"], failed["reason"]) == (
        None, "ENVIRONMENT", "VERIFY_RUNNER_FAILED",
    )
    assert "artifact_dir" not in failed and "check_protocol" not in failed


def test_v2_runner_failure_remains_environment_without_next_launch(tmp_path, monkeypatch):
    marker = tmp_path / "runner-failure-next"
    overflow = _py("import sys; sys.stdout.write('x' * (4 * 1024 * 1024 + 1))")
    orchestrator, attempt_id, error, _case, _provider = _run_fixture_verify_case(
        tmp_path, monkeypatch, "v2-runner-failure",
        [overflow, _check_marker(marker)],
    )
    assert isinstance(error, engine.StepExecutionError)
    assert error.code == "VERIFY_RUNNER_FAILED"
    assert error.failure_category == "ENVIRONMENT"
    assert not marker.exists()
    entry = orchestrator.entry("P1")
    assert entry["stage"] == "VERIFY"
    assert not any(item.get("verdict") == "CHECKS_PASSED"
                   for item in entry.get("step_results", []))
    assert not any(item.get("to") == "PUBLISH" for item in entry.get("history", []))
    folder = orchestrator.artifact("P1") / f"verify-{attempt_id}"
    metadata = json.loads((folder / "check-0.json").read_text())
    assert (metadata["exit_code"], metadata["classification"], metadata["reason"]) == (
        None, "ENVIRONMENT", "VERIFY_RUNNER_FAILED",
    )
    assert "artifact_dir" not in metadata and "check_protocol" not in metadata
    assert not (folder / "check-1.json").exists()


def test_v2_stale_ambient_directory_is_stripped_from_probe_and_checks(tmp_path, monkeypatch):
    from codegrinder.fixture_verify import probe_environment_base

    stale = str(tmp_path / "stale-ambient-artifacts")
    spec = _spec()
    probe_base = probe_environment_base(
        ["rustfs"], {"rustfs": spec},
        {**_ambient("http://127.0.0.1:1"), "CODEGRINDER_CHECK_ARTIFACT_DIR": stale},
    )
    assert "CODEGRINDER_CHECK_ARTIFACT_DIR" not in probe_base

    observations = [tmp_path / "check-zero-artifact-dir", tmp_path / "check-one-artifact-dir"]
    checks = [
        _py(
            "import os, pathlib; "
            f"pathlib.Path({str(path)!r}).write_text("
            "os.environ['CODEGRINDER_CHECK_ARTIFACT_DIR'])"
        )
        for path in observations
    ]
    original_probe = engine.run_probe_process
    probe_environments: list[dict[str, str]] = []

    def capturing_probe(*args, **kwargs):
        probe_environments.append(dict(kwargs["environment"]))
        return original_probe(*args, **kwargs)

    monkeypatch.setattr(engine, "run_probe_process", capturing_probe)
    orchestrator, attempt_id, error, case, _provider = _run_fixture_verify_case(
        tmp_path, monkeypatch, "v2-stale-ambient", checks,
        ambient_update={"CODEGRINDER_CHECK_ARTIFACT_DIR": stale},
    )
    assert error is None
    assert orchestrator.entry("P1")["stage"] == "PUBLISH"
    folder = orchestrator.artifact("P1") / f"verify-{attempt_id}"
    observed = [path.read_text() for path in observations]
    assert observed == [
        str(folder / "check-0-artifacts"),
        str(folder / "check-1-artifacts"),
    ]
    assert len(set(observed)) == 2
    assert stale not in observed
    assert probe_environments
    for environment in probe_environments:
        assert "CODEGRINDER_CHECK_ARTIFACT_DIR" not in environment
        assert "ambient-secret-sentinel" not in environment.values()
    assert stale not in _state_text(case / "state")
    for index in (0, 1):
        metadata = json.loads((folder / f"check-{index}.json").read_text())
        assert metadata["artifact_dir"] == observed[index]
        assert metadata["check_protocol"] == {"status": "ABSENT"}


def test_valid_fixture_verify_child_receives_namespace_and_artifact_directory(
    tmp_path, monkeypatch,
):
    _patch_scope(monkeypatch)
    observation = tmp_path / "verify-child-environment.json"
    check = _py(
        "import json, os, pathlib; "
        f"pathlib.Path({str(observation)!r}).write_text("
        "json.dumps({'bucket': os.environ.get('FIXTURE_BUCKET'), "
        "'artifact_dir': os.environ.get('CODEGRINDER_CHECK_ARTIFACT_DIR'), "
        "'unrelated': os.environ.get('UNRELATED_SENTINEL')}))"
    )
    orchestrator, attempt_id, error, case, _provider = _run_fixture_verify_case(
        tmp_path, monkeypatch, "valid-namespace-artifact", [check],
    )
    assert error is None
    assert orchestrator.entry("P1")["stage"] == "PUBLISH"
    observed = json.loads(observation.read_text())
    folder = orchestrator.artifact("P1") / f"verify-{attempt_id}"
    _instance_id, namespace = _instance_bucket(case / "state", attempt_id)
    assert observed == {
        "bucket": namespace,
        "artifact_dir": str(folder / "check-0-artifacts"),
        "unrelated": "unrelated-sentinel",
    }
    assert (folder / "check-0-artifacts").is_dir()
    metadata = json.loads((folder / "check-0.json").read_text())
    assert metadata["artifact_dir"] == observed["artifact_dir"]
    assert metadata["check_protocol"] == {"status": "ABSENT"}


def test_v2_host_only_metadata_and_credential_redaction(tmp_path, monkeypatch):
    sentinel = "fixture-v2-secret-sentinel-93ab"
    report = _result_report("TEST_FAILURE", 1, "SECRET_CHECK_FAILED")
    source = "\n".join([
        "import json, os, pathlib, sys",
        "artifact = pathlib.Path(os.environ['CODEGRINDER_CHECK_ARTIFACT_DIR'])",
        f"report = {report!r}",
        "tmp = artifact / 'result.tmp'",
        "tmp.write_text(json.dumps(report))",
        "tmp.chmod(0o600)",
        "tmp.replace(artifact / 'result.json')",
        "secret = os.environ['FIXTURE_SECRET_KEY']",
        "sys.stdout.write('opaque ' + secret + '\\n')",
        "sys.stderr.write('opaque stderr ' + secret + '\\n')",
        "sys.exit(1)",
    ])
    check = _py("exec(" + repr(source) + ")")
    orchestrator, attempt_id, error, case, _provider = _run_fixture_verify_case(
        tmp_path, monkeypatch, "v2-host-only",
        ["host-only: " + check],
        ambient_update={"FIXTURE_SECRET_KEY": sentinel},
    )
    assert error is None
    assert orchestrator.entry("P1")["stage"] == "REPLAN"
    folder = orchestrator.artifact("P1") / f"verify-{attempt_id}"
    metadata = json.loads((folder / "check-0.json").read_text())
    assert metadata["execution_scope"] == "host-only"
    assert metadata["classification"] == "NEGATIVE"
    assert metadata["artifact_dir"] == str(folder / "check-0-artifacts")
    assert metadata["check_protocol"]["status"] == "VALID"
    assert metadata["check_protocol"]["report"] == report
    assert (folder / "check-0.stdout").read_text() == "opaque [REDACTED]\n"
    stderr_text = (folder / "check-0.stderr").read_text()
    assert stderr_text.endswith("opaque stderr [REDACTED]\n")
    assert sentinel not in stderr_text
    assert sentinel not in _state_text(case / "state")
    assert sentinel not in json.dumps(orchestrator.entry("P1"))
    finding = json.loads((orchestrator.artifact("P1") / "feedback-1.json").read_text())[
        "findings"
    ][0]
    assert finding["artifact_dir"] == metadata["artifact_dir"]
    assert finding["check_protocol"] == metadata["check_protocol"]
    assert sentinel not in json.dumps(finding)


def test_v2_artifact_reader_rejects_unsafe_or_changed_evidence(tmp_path, monkeypatch):
    from codegrinder import fixture_verify_worker as worker
    from codegrinder.fixture_verify import (
        MANIFEST_NAME, FixtureVerifyError, read_check_artifacts, write_manifest,
    )

    folder = tmp_path / "verify-P1-00000006"
    folder.mkdir(mode=0o700)
    manifest_path = folder / MANIFEST_NAME
    result_path = folder / "result.json"
    base = folder / "check-0"
    artifact_dir = folder / "check-0-artifacts"
    report = _result_report("PASS", 0, "ALL_GOOD")
    manifest = {
        "version": 2,
        "pr_id": "P1",
        "attempt_id": "P1-00000006",
        "worktree": str(tmp_path),
        "result_path": str(result_path),
        "timeout_seconds": 20,
        "redact_names": [],
        "checks": [{
            "index": 0,
            "command": _result_check(report, actual_exit=0, output="", stderr=""),
            "host_only": False,
            "metadata_path": str(base.with_suffix(".json")),
            "stdout_path": str(base.with_suffix(".stdout")),
            "stderr_path": str(base.with_suffix(".stderr")),
        }],
    }
    write_manifest(manifest_path, manifest)
    monkeypatch.setattr(
        sys, "argv",
        ["fixture_verify_worker", str(manifest_path)],
    )
    # The check command reads its artifact directory from the worker environment.
    assert worker.main() == 0
    metadata_path = base.with_suffix(".json")
    report_path = artifact_dir / "result.json"
    originals = {
        "metadata": metadata_path.read_text(),
        "result": result_path.read_text(),
        "report": report_path.read_text(),
        "manifest": manifest_path.read_text(),
    }

    def restore() -> None:
        metadata_path.write_text(originals["metadata"])
        result_path.write_text(originals["result"])
        report_path.write_text(originals["report"])
        report_path.chmod(0o600)
        manifest_path.write_text(originals["manifest"])

    artifacts, _summary = read_check_artifacts(manifest_path)
    assert artifacts[0].artifact_dir == artifact_dir
    assert artifacts[0].check_protocol is not None
    assert artifacts[0].check_protocol["status"] == "VALID"
    assert artifacts[0].check_protocol["report"] == report

    def metadata_with(**changes):
        value = json.loads(originals["metadata"])
        value.update(changes)
        return value

    def metadata_without(key: str):
        value = json.loads(originals["metadata"])
        value.pop(key)
        return value

    # Missing v2 fields and wrong deterministic artifact paths fail closed.
    cases = [
        ("missing protocol", metadata_without("check_protocol"), "metadata is inconsistent"),
        ("missing dir", metadata_without("artifact_dir"), "metadata is inconsistent"),
        ("wrong dir", metadata_with(artifact_dir=str(folder / "check-1-artifacts")),
         "artifact path is inconsistent"),
        ("outside dir", metadata_with(artifact_dir="/etc"), "artifact path is inconsistent"),
    ]
    for _label, metadata, match in cases:
        restore()
        metadata_path.write_text(json.dumps(metadata))
        with pytest.raises(FixtureVerifyError, match=match):
            read_check_artifacts(manifest_path)

    # A report changed after the worker digest was recorded is rejected.
    restore()
    changed_report = _result_report("PASS", 0, "CHANGED_LATER")
    report_path.write_text(json.dumps(changed_report))
    with pytest.raises(FixtureVerifyError, match="artifact evidence is inconsistent"):
        read_check_artifacts(manifest_path)

    # A forged recorded digest or outcome also disagrees with recomputation.
    restore()
    forged = json.loads(originals["metadata"])
    forged["check_protocol"]["pin"]["sha256"] = "0" * 64
    metadata_path.write_text(json.dumps(forged))
    with pytest.raises(FixtureVerifyError, match="artifact evidence is inconsistent"):
        read_check_artifacts(manifest_path)
    restore()
    forged = json.loads(originals["metadata"])
    forged["check_protocol"]["report"]["outcome"] = "TEST_FAILURE"
    metadata_path.write_text(json.dumps(forged))
    with pytest.raises(FixtureVerifyError, match="artifact evidence is inconsistent"):
        read_check_artifacts(manifest_path)

    # Non-private or symlinked reports cannot qualify even if metadata claims PASS.
    restore()
    report_path.chmod(0o644)
    with pytest.raises(FixtureVerifyError, match="artifact evidence is inconsistent"):
        read_check_artifacts(manifest_path)
    restore()
    target = tmp_path / "outside-report.json"
    target.write_text(json.dumps(report))
    target.chmod(0o600)
    report_path.unlink()
    report_path.symlink_to(target)
    try:
        with pytest.raises(FixtureVerifyError, match="artifact evidence is inconsistent"):
            read_check_artifacts(manifest_path)
    finally:
        report_path.unlink()
        restore()

    # Incomplete v2 child results are rejected before any pass is emitted.
    restore()
    result_path.write_text(json.dumps({"version": 1, "status": "COMPLETE", "checks": []}))
    with pytest.raises(FixtureVerifyError, match="incomplete"):
        read_check_artifacts(manifest_path)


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
    assert artifacts[0].artifact_dir is None
    assert artifacts[0].check_protocol is None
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
    assert failure == "VERIFY_CHECK_TIMEOUT"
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
    cases.append(("manifest version", dict(manifest, version=3), None, None, "manifest is malformed"))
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


# ---------------------------------------------------------------------------
# T17: engine quiescence interrupt must not be masked by secondary lifecycle
# ---------------------------------------------------------------------------


def _quiesce_interrupt_case(
    tmp_path: Path, monkeypatch, *, status: str, error: BaseException | None,
):
    _patch_scope(monkeypatch)
    called = {"quiesce": 0}
    case = tmp_path / ("case-" + status)
    case.mkdir()
    with HealthServer() as health:
        provider = FakeExternalProvider()
        gitrepo = make_repo(case)
        runtime = _runtime(case, gitrepo, provider, _ambient(health.endpoint))
        orchestrator = _orchestrator(
            case, gitrepo, _spec(), runtime, RecordingCoder(),
            checks=[_py("print('ok')")],
        )
        attempt_id = _begin(orchestrator, gitrepo.root)

        def quiesce_failure(*args, **kwargs):
            called["quiesce"] += 1
            if error is not None:
                raise error

        monkeypatch.setattr(engine, "communicate_with_health", quiesce_failure)
        monkeypatch.setattr(
            fixture_lifecycle, "_observe_workload",
            lambda observe, identity: status,
        )
        raised: BaseException | None = None
        try:
            _verify(orchestrator, gitrepo.root)
        except BaseException as exc:
            raised = exc
        return case, orchestrator, attempt_id, provider, called, raised


@pytest.mark.parametrize("status", ["ACTIVE", "UNKNOWN"])
@pytest.mark.parametrize("interrupt", [KeyboardInterrupt, SystemExit])
def test_t17_engine_quiesce_interrupt_propagates_without_destroy_or_pass(
    tmp_path, monkeypatch, status, interrupt,
):
    case, orchestrator, attempt_id, provider, called, raised = _quiesce_interrupt_case(
        tmp_path, monkeypatch, status=status, error=interrupt(),
    )
    assert called["quiesce"] == 1
    assert isinstance(raised, interrupt)
    assert all(call[0] != "destroy" for call in provider.calls)
    assert len(provider.calls) == 3
    operation = FixtureStore(case / "state").read_operation(attempt_id)
    assert operation is not None
    assert operation["phase"] == FixturePhase.UNCERTAIN.value
    assert operation["workload"]["launched"] is True
    assert operation["workload"]["process"] is not None
    assert operation["error"]["code"] in {
        "FIXTURE_WORKLOAD_ACTIVE", "FIXTURE_WORKLOAD_UNKNOWN",
    }
    entry = orchestrator.entry("P1")
    assert entry["execution"]["id"] == attempt_id
    assert not any(
        item.get("verdict") == "CHECKS_PASSED"
        for item in entry.get("step_results", [])
    )
    assert all(item.get("to") != "PUBLISH" for item in entry.get("history", []))
    assert "latest_verify_attempt" not in entry
    assert entry["execution"]["fixture_operation"]["phase"] == FixturePhase.UNCERTAIN.value


def test_t17_ordinary_quiesce_error_still_fails_closed_with_secondary_code(
    tmp_path, monkeypatch,
):
    case, orchestrator, attempt_id, provider, called, raised = _quiesce_interrupt_case(
        tmp_path, monkeypatch, status="UNKNOWN",
        error=RuntimeError("secret-quiesce-error"),
    )
    assert called["quiesce"] == 1
    assert isinstance(raised, engine.StepExecutionError)
    assert raised.code == "FIXTURE_WORKLOAD_UNKNOWN"
    assert all(call[0] != "destroy" for call in provider.calls)
    assert len(provider.calls) == 3
    operation = FixtureStore(case / "state").read_operation(attempt_id)
    assert operation["phase"] == FixturePhase.UNCERTAIN.value
    assert operation["workload"]["launched"] is True
    assert not any(
        item.get("verdict") == "CHECKS_PASSED"
        for item in orchestrator.entry("P1").get("step_results", [])
    )
    assert "secret-quiesce-error" not in json.dumps(orchestrator.entry("P1"))


def test_t17_pre_admission_interrupt_propagates_and_cleans_ready_resources(
    tmp_path, monkeypatch,
):
    _patch_scope(monkeypatch)
    with HealthServer() as health:
        provider = FakeExternalProvider()
        gitrepo = make_repo(tmp_path)
        runtime = _runtime(tmp_path, gitrepo, provider, _ambient(health.endpoint))
        orchestrator = _orchestrator(
            tmp_path, gitrepo, _spec(), runtime, RecordingCoder(),
            checks=[_py("print('ok')")],
        )
        attempt_id = _begin(orchestrator, gitrepo.root)

        def interrupt_qualification(*args, **kwargs):
            raise KeyboardInterrupt()

        monkeypatch.setattr(
            engine, "validate_fixture_connections", interrupt_qualification,
        )
        with pytest.raises(KeyboardInterrupt):
            _verify(orchestrator, gitrepo.root)
        operation = FixtureStore(tmp_path / "state").read_operation(attempt_id)
        assert operation is not None
        assert operation["phase"] == FixturePhase.CLEANED.value
        assert operation["error"]["code"] == "FIXTURE_INTERRUPTED"
        assert operation["workload"] == {"launched": False, "process": None}
        assert operation["cleanup"]["cleaned_instance_ids"] == operation["instance_ids"]
        assert operation["cleanup"]["retained_instance_ids"] == []
        entry = orchestrator.entry("P1")
        assert entry["execution"]["launch_state"] != "LAUNCHED"
        assert not any(
            item.get("verdict") == "CHECKS_PASSED"
            for item in entry.get("step_results", [])
        )


def test_t17_proven_exited_cleanup_with_quiesce_interrupt_propagates(
    tmp_path, monkeypatch,
):
    case, orchestrator, attempt_id, provider, called, raised = _quiesce_interrupt_case(
        tmp_path, monkeypatch, status="EXITED", error=KeyboardInterrupt(),
    )
    assert called["quiesce"] == 1
    assert isinstance(raised, KeyboardInterrupt)
    assert provider.calls == [
        ("validate", "rustfs"),
        ("provision", "rustfs", provider.calls[1][2]),
        ("ready", "rustfs"),
    ]
    operation = FixtureStore(case / "state").read_operation(attempt_id)
    assert operation is not None
    assert operation["phase"] == FixturePhase.CLEANED.value
    assert operation["workload"]["launched"] is True
    assert operation["cleanup"]["cleaned_instance_ids"] == operation["instance_ids"]
    assert operation["cleanup"]["retained_instance_ids"] == []
    entry = orchestrator.entry("P1")
    assert not any(
        item.get("verdict") == "CHECKS_PASSED"
        for item in entry.get("step_results", [])
    )
    assert all(item.get("to") != "PUBLISH" for item in entry.get("history", []))
    assert "latest_verify_attempt" not in entry


@pytest.mark.parametrize("close_streams", [False, True])
def test_fixture_check_timeout_keeps_partial_output_redacted_and_stops(
        tmp_path, monkeypatch, close_streams):
    from codegrinder.recovery import verification_retry_candidate

    sentinel = "private-fixture-test-value"
    marker = tmp_path / "later-check"
    command = _py(
        "import os,time; "
        "os.write(1, b'first ' + os.environ['FIXTURE_SECRET_KEY'].encode()); "
        "os.write(2, b'second ' + os.environ['FIXTURE_SECRET_KEY'].encode()); "
        + ("os.close(1); os.close(2); " if close_streams else "")
        + "time.sleep(15)"
    )
    orch, aid, error, _, _ = _run_fixture_verify_case(
        tmp_path, monkeypatch, "fixture-deadline", ["exec " + command, _check_marker(marker)],
        ambient_update={"FIXTURE_SECRET_KEY": sentinel}, timeout=1,
    )
    assert error is not None and error.code == "VERIFY_CHECK_TIMEOUT"
    assert not marker.exists()
    folder = orch.artifact("P1") / f"verify-{aid}"
    metadata = json.loads((folder / "check-0.json").read_bytes())
    assert metadata["reason"] == "VERIFY_CHECK_TIMEOUT" and metadata["exit_code"] is None
    assert (folder / "check-0.stdout").read_text() == "first [REDACTED]"
    assert (folder / "check-0.stderr").read_text().endswith("second [REDACTED]")
    assert not verification_retry_candidate(orch.entry("P1"))


# ---------------------------------------------------------------------------
# FIXTURE-07-C fixup 6/7: manifest observation identity binding and launch
# context binding.
# ---------------------------------------------------------------------------


def _observed_manifest_case(
    root: Path, *, nonce: str | None = None, top_pr_id: str = "P1",
    top_attempt_id: str = "P1-00000001", obs_pr_id: str = "P1",
    obs_attempt_id: str = "P1-00000001", remove_observation: bool = False,
    path_attempt_id: str = "P1-00000001", marker: dict | None = None,
    command: str | None = None, admitted_attempt_id: str = "P1-00000001",
    include_context: bool = True, encoded_context: str | None = None,
    manifest_mutator=None,
):
    from codegrinder import attempt_observation
    from codegrinder import fixture_verify_worker as worker
    from codegrinder.fixture_verify import (
        MANIFEST_NAME, encode_worker_launch_context, write_manifest,
    )

    root.mkdir(mode=0o700)
    state = root / "state"
    state.mkdir(mode=0o700)
    worktree = root / "worktree"
    worktree.mkdir(mode=0o700)
    observed_marker = (
        marker if marker is not None else attempt_observation.new_marker(state)
    )
    identity = attempt_observation.identity_from_marker(
        state, observed_marker, pr_id="P1", stage="VERIFY",
        attempt_id=admitted_attempt_id,
    )
    observation = attempt_observation.manifest_observation_identity(
        state, observed_marker, pr_id="P1", stage="VERIFY",
        attempt_id=admitted_attempt_id,
    )
    observation["pr_id"] = obs_pr_id
    observation["attempt_id"] = obs_attempt_id
    if nonce is not None:
        observation["nonce"] = nonce
    folder = state / "artifacts" / "P1" / f"verify-{path_attempt_id}"
    folder.mkdir(parents=True, mode=0o700)
    folder.chmod(0o700)
    base = folder / "check-0"
    check_marker = root / "check-ran"
    selected_command = command or _py(
        "import pathlib; pathlib.Path(" + repr(str(check_marker))
        + ").write_text('ran'); print('ok')"
    )
    check = {
        "index": 0,
        "command": selected_command,
        "host_only": False,
        "metadata_path": str(base.with_suffix(".json")),
        "stdout_path": str(base.with_suffix(".stdout")),
        "stderr_path": str(base.with_suffix(".stderr")),
    }
    manifest = {
        "version": 2,
        "pr_id": top_pr_id,
        "attempt_id": top_attempt_id,
        "worktree": str(worktree),
        "result_path": str(folder / "result.json"),
        "timeout_seconds": 30,
        "redact_names": [],
        "checks": [check],
    }
    if not remove_observation:
        manifest["observation"] = observation
    manifest_path = folder / MANIFEST_NAME
    manifest_digest = write_manifest(manifest_path, manifest)
    if manifest_mutator is not None:
        manifest_mutator(manifest_path, manifest)
    if include_context:
        context = (
            encoded_context
            if encoded_context is not None
            else encode_worker_launch_context(identity, manifest_digest)
        )
        argv = ["fixture_verify_worker", str(manifest_path), context]
    else:
        argv = ["fixture_verify_worker", str(manifest_path)]
    saved_argv = sys.argv
    sys.argv = argv
    try:
        worker_code = worker.main()
    finally:
        sys.argv = saved_argv
    return {
        "root": root,
        "state": state,
        "worktree": worktree,
        "marker": observed_marker,
        "identity": identity,
        "folder": folder,
        "manifest_path": manifest_path,
        "manifest_digest": manifest_digest,
        "manifest": manifest,
        "check": check,
        "baseline": {"head": "abc"},
        "check_marker": check_marker,
        "worker_code": worker_code,
    }


def _assert_no_marked_check_effects(case, *, label: str = "") -> None:
    folder = case["folder"]
    assert case["worker_code"] == 2, label
    assert not case["check_marker"].exists(), label
    assert not (folder / "check-0-artifacts").exists(), label
    assert not (folder / "check-0-artifacts").is_symlink(), label
    assert not (folder / "check-0.json").exists(), label
    assert not (folder / "check-0.stdout").exists(), label
    assert not (folder / "check-0.stderr").exists(), label
    assert not (folder / "result.json").exists(), label
    assert not (case["state"] / "attempt-observations").exists(), label


def _pending_from_case(case, *, expected_identity, expected_attempt_id="P1-00000001"):
    from codegrinder import fixture_verify

    artifacts, summary = fixture_verify.read_check_artifacts(
        case["manifest_path"],
        ambient={},
        expected_pr_id="P1",
        expected_attempt_id=expected_attempt_id,
        expected_worktree=str(case["worktree"]),
        expected_checks=[case["check"]],
        expected_identity=expected_identity,
    )
    pending = fixture_verify.build_pending_result(
        pr_id="P1",
        attempt_id=expected_attempt_id,
        baseline=case["baseline"],
        worktree=str(case["worktree"]),
        manifest_path=case["manifest_path"],
        manifest_checks=[case["check"]],
        artifacts=artifacts,
        summary=summary,
        child_exit_code=0,
        process=None,
        configured_checks=[case["check"]],
    )
    return artifacts, summary, pending


def test_manifest_observation_binding_normal_pending_worker_and_legacy(
    tmp_path,
):
    from codegrinder import attempt_observation, fixture_verify
    from codegrinder.fixture_verify import FixtureVerifyError, write_manifest

    # Positive marked v2 manifest: matching context identity and digest launch
    # the worker and produce valid PASS artifacts for normal and pending reads.
    root = tmp_path / "positive"
    case = _observed_manifest_case(root)
    assert case["worker_code"] == 0
    assert case["check_marker"].exists()
    assert (case["folder"] / "check-0-artifacts").is_dir()
    artifacts, summary = fixture_verify.read_check_artifacts(
        case["manifest_path"],
        ambient={},
        expected_pr_id="P1",
        expected_attempt_id="P1-00000001",
        expected_worktree=str(case["worktree"]),
        expected_checks=[case["check"]],
        expected_identity=case["identity"],
    )
    assert summary["status"] == "COMPLETE"
    assert artifacts[0].classification == "PASS"
    # Generic legacy reads without an expected admitted identity remain valid.
    generic, _ = fixture_verify.read_check_artifacts(case["manifest_path"])
    assert generic[0].classification == "PASS"
    artifacts, summary, pending = _pending_from_case(
        case, expected_identity=case["identity"],
    )
    pending_artifacts, pending_summary = fixture_verify.validate_pending_result(
        pending,
        expected_pr_id="P1",
        expected_attempt_id="P1-00000001",
        expected_worktree=str(case["worktree"]),
        expected_baseline=case["baseline"],
        expected_checks=[case["check"]],
        expected_process=None,
        expected_identity=case["identity"],
    )
    assert pending_summary["status"] == "COMPLETE"
    assert pending_artifacts[0].classification == "PASS"

    # A well-formed substituted nonce produces otherwise valid PASS artifacts,
    # a consistent manifest digest and a rebuilt consistent pending result. The
    # normal and pending readers reject it only at the identity boundary.
    foreign_reader = _observed_manifest_case(tmp_path / "foreign-reader")
    assert foreign_reader["worker_code"] == 0
    assert foreign_reader["check_marker"].exists()
    foreign_manifest = json.loads(
        foreign_reader["manifest_path"].read_text(encoding="utf-8"),
    )
    foreign_manifest["observation"]["nonce"] = "f" * 32
    foreign_digest = write_manifest(
        foreign_reader["manifest_path"], foreign_manifest,
    )
    assert foreign_digest == hashlib.sha256(
        foreign_reader["manifest_path"].read_bytes(),
    ).hexdigest()
    generic_artifacts, generic_summary = fixture_verify.read_check_artifacts(
        foreign_reader["manifest_path"],
        expected_pr_id="P1",
        expected_attempt_id="P1-00000001",
        expected_worktree=str(foreign_reader["worktree"]),
        expected_checks=[foreign_reader["check"]],
    )
    assert generic_summary["status"] == "COMPLETE"
    assert generic_artifacts[0].classification == "PASS"
    pending_foreign = fixture_verify.build_pending_result(
        pr_id="P1",
        attempt_id="P1-00000001",
        baseline=foreign_reader["baseline"],
        worktree=str(foreign_reader["worktree"]),
        manifest_path=foreign_reader["manifest_path"],
        manifest_checks=[foreign_reader["check"]],
        artifacts=generic_artifacts,
        summary=generic_summary,
        child_exit_code=0,
        process=None,
        configured_checks=[foreign_reader["check"]],
    )
    with pytest.raises(FixtureVerifyError, match="observation identity is invalid"):
        fixture_verify.read_check_artifacts(
            foreign_reader["manifest_path"],
            ambient={},
            expected_pr_id="P1",
            expected_attempt_id="P1-00000001",
            expected_worktree=str(foreign_reader["worktree"]),
            expected_checks=[foreign_reader["check"]],
            expected_identity=foreign_reader["identity"],
        )
    with pytest.raises(FixtureVerifyError, match="observation identity is invalid"):
        fixture_verify.validate_pending_result(
            pending_foreign,
            expected_pr_id="P1",
            expected_attempt_id="P1-00000001",
            expected_worktree=str(foreign_reader["worktree"]),
            expected_baseline=foreign_reader["baseline"],
            expected_checks=[foreign_reader["check"]],
            expected_process=None,
            expected_identity=foreign_reader["identity"],
        )
    # Production caller explicitly without a marker rejects observation-bearing
    # evidence instead of fabricating an identity.
    with pytest.raises(FixtureVerifyError, match="observation identity is invalid"):
        fixture_verify.read_check_artifacts(
            foreign_reader["manifest_path"],
            expected_pr_id="P1",
            expected_attempt_id="P1-00000001",
            expected_worktree=str(foreign_reader["worktree"]),
            expected_checks=[foreign_reader["check"]],
            expected_identity=None,
        )

    # Observation PR/attempt substitution and top-level conflicts refuse before
    # any artifact directory, check metadata or child marker exists.
    for name, kwargs in (
        ("observation-pr-mismatch", {"obs_pr_id": "P2"}),
        ("observation-attempt-mismatch", {"obs_attempt_id": "P1-00000099"}),
        ("top-level-pr-mismatch", {"top_pr_id": "P2"}),
        ("top-level-attempt-mismatch", {"top_attempt_id": "P1-00000099"}),
    ):
        rejected = _observed_manifest_case(tmp_path / name, **kwargs)
        _assert_no_marked_check_effects(rejected, label=name)
        with pytest.raises(FixtureVerifyError, match="observation identity is invalid"):
            fixture_verify.read_check_artifacts(
                rejected["manifest_path"],
                expected_pr_id="P1",
                expected_attempt_id="P1-00000001",
                expected_identity=None,
            )

    # A consistently shifted observation attempt produces otherwise valid PASS
    # artifacts, but the independently admitted marker identity rejects normal
    # and pending reads at identity validation, not digest validation.
    shifted = _observed_manifest_case(
        tmp_path / "shifted-attempt",
        admitted_attempt_id="P1-00000099",
        path_attempt_id="P1-00000099",
        top_attempt_id="P1-00000099",
        obs_attempt_id="P1-00000099",
    )
    assert shifted["worker_code"] == 0
    assert shifted["check_marker"].exists()
    shifted_expected = attempt_observation.identity_from_marker(
        shifted["state"], shifted["marker"], pr_id="P1", stage="VERIFY",
        attempt_id="P1-00000001",
    )
    shifted_artifacts, shifted_summary = fixture_verify.read_check_artifacts(
        shifted["manifest_path"],
        ambient={},
        expected_pr_id="P1",
        expected_attempt_id="P1-00000099",
        expected_worktree=str(shifted["worktree"]),
        expected_checks=[shifted["check"]],
    )
    assert shifted_summary["status"] == "COMPLETE"
    shifted_pending = fixture_verify.build_pending_result(
        pr_id="P1",
        attempt_id="P1-00000001",
        baseline=shifted["baseline"],
        worktree=str(shifted["worktree"]),
        manifest_path=shifted["manifest_path"],
        manifest_checks=[shifted["check"]],
        artifacts=shifted_artifacts,
        summary=shifted_summary,
        child_exit_code=0,
        process=None,
        configured_checks=[shifted["check"]],
    )
    with pytest.raises(FixtureVerifyError, match="observation identity is invalid"):
        fixture_verify.read_check_artifacts(
            shifted["manifest_path"],
            ambient={},
            expected_pr_id="P1",
            expected_attempt_id="P1-00000001",
            expected_worktree=str(shifted["worktree"]),
            expected_checks=[shifted["check"]],
            expected_identity=shifted_expected,
        )
    with pytest.raises(FixtureVerifyError, match="observation identity is invalid"):
        fixture_verify.validate_pending_result(
            shifted_pending,
            expected_pr_id="P1",
            expected_attempt_id="P1-00000001",
            expected_worktree=str(shifted["worktree"]),
            expected_baseline=shifted["baseline"],
            expected_checks=[shifted["check"]],
            expected_process=None,
            expected_identity=shifted_expected,
        )

    # Missing observation on a marked version-2 attempt refuses the marked
    # worker launch and normal/pending marked reads, while genuine
    # observation-free legacy evidence remains valid with the one-path form.
    missing_observation = _observed_manifest_case(
        tmp_path / "missing-observation-marked", remove_observation=True,
    )
    _assert_no_marked_check_effects(missing_observation, label="missing observation")
    legacy = _observed_manifest_case(
        tmp_path / "missing-observation", remove_observation=True,
        include_context=False,
    )
    assert legacy["worker_code"] == 0
    assert legacy["check_marker"].exists()
    with pytest.raises(FixtureVerifyError, match="observation identity is invalid"):
        fixture_verify.read_check_artifacts(
            legacy["manifest_path"],
            expected_pr_id="P1",
            expected_attempt_id="P1-00000001",
            expected_worktree=str(legacy["worktree"]),
            expected_checks=[legacy["check"]],
            expected_identity=legacy["identity"],
        )
    legacy_artifacts, legacy_summary, legacy_pending = _pending_from_case(
        legacy, expected_identity=None,
    )
    assert legacy_summary["status"] == "COMPLETE"
    with pytest.raises(FixtureVerifyError, match="observation identity is invalid"):
        fixture_verify.validate_pending_result(
            legacy_pending,
            expected_pr_id="P1",
            expected_attempt_id="P1-00000001",
            expected_worktree=str(legacy["worktree"]),
            expected_baseline=legacy["baseline"],
            expected_checks=[legacy["check"]],
            expected_process=None,
            expected_identity=legacy["identity"],
        )
    legacy_artifacts, legacy_summary = fixture_verify.validate_pending_result(
        legacy_pending,
        expected_pr_id="P1",
        expected_attempt_id="P1-00000001",
        expected_worktree=str(legacy["worktree"]),
        expected_baseline=legacy["baseline"],
        expected_checks=[legacy["check"]],
        expected_process=None,
        expected_identity=None,
    )
    assert legacy_summary["status"] == "COMPLETE"


def test_worker_marked_launch_rejects_foreign_identity_context_and_edits(
    tmp_path,
):
    from codegrinder.fixture_verify import encode_worker_launch_context, write_manifest

    # Valid-digest foreign nonce: the manifest digest matches the published
    # bytes, so rejection must come from the worker's admitted-identity check
    # before any check effect.
    foreign = _observed_manifest_case(tmp_path / "foreign-worker", nonce="f" * 32)
    _assert_no_marked_check_effects(foreign, label="foreign nonce")

    # Marked manifest launched with the legacy one-path form is refused rather
    # than silently downgraded.
    missing_context = _observed_manifest_case(
        tmp_path / "missing-context", include_context=False,
    )
    _assert_no_marked_check_effects(missing_context, label="missing context")

    base = _observed_manifest_case(tmp_path / "context-template")
    assert base["worker_code"] == 0
    manifest_digest = base["manifest_digest"]
    from codegrinder.fixture_verify import FixtureVerifyError

    with pytest.raises(FixtureVerifyError, match="digest is invalid"):
        encode_worker_launch_context(base["identity"], "A" * 64)
    with pytest.raises(FixtureVerifyError, match="identity is invalid"):
        encode_worker_launch_context(
            {**base["identity"], "stage": "CODE"}, manifest_digest,
        )
    with pytest.raises(FixtureVerifyError, match="identity is invalid"):
        encode_worker_launch_context(
            {**base["identity"], "check_index": 0}, manifest_digest,
        )
    valid_context = encode_worker_launch_context(
        base["identity"], manifest_digest,
    )
    encoded = json.loads(valid_context)
    malformed_contexts = {
        "not-json": "{not-json",
        "oversized": "x" * 4096,
        "wrong-keys": json.dumps({"version": 1}),
        "extra-key": json.dumps({**encoded, "extra": True}),
        "wrong-version": json.dumps({**encoded, "version": 2}),
        "bad-digest": json.dumps({**encoded, "manifest_digest": "A" * 64}),
        "wrong-stage": json.dumps({
            **encoded,
            "identity": {**encoded["identity"], "stage": "CODE"},
        }),
        "wrong-check-index": json.dumps({
            **encoded,
            "identity": {**encoded["identity"], "check_index": 0},
        }),
        "extra-identity-key": json.dumps({
            **encoded,
            "identity": {**encoded["identity"], "extra": True},
        }),
    }
    for name, context in malformed_contexts.items():
        case = _observed_manifest_case(
            tmp_path / f"context-{name}", encoded_context=context,
        )
        _assert_no_marked_check_effects(case, label=name)

    # Post-publication manifest edits keep the original digest in the launch
    # context and are refused before any check artifact or command effect.
    def mutator(change):
        def apply(path, manifest):
            changed = json.loads(json.dumps(manifest))
            change(changed, path)
            write_manifest(path, changed)
        return apply

    def change_worktree(manifest, _path):
        manifest["worktree"] = str(tmp_path / "foreign-worktree")

    def change_command(manifest, _path):
        manifest["checks"][0]["command"] = _py("print('changed')")

    def change_roster(manifest, _path):
        extra = json.loads(json.dumps(manifest["checks"][0]))
        extra["index"] = 1
        extra["metadata_path"] = str(
            manifest["checks"][0]["metadata_path"].replace("check-0", "check-1"),
        )
        extra["stdout_path"] = str(
            manifest["checks"][0]["stdout_path"].replace("check-0", "check-1"),
        )
        extra["stderr_path"] = str(
            manifest["checks"][0]["stderr_path"].replace("check-0", "check-1"),
        )
        manifest["checks"].append(extra)

    def change_result(manifest, path):
        manifest["result_path"] = str(path.parent / "other.json")

    for name, change in (
        ("worktree", change_worktree),
        ("command", change_command),
        ("roster", change_roster),
        ("result", change_result),
    ):
        case = _observed_manifest_case(
            tmp_path / f"edit-{name}", manifest_mutator=mutator(change),
        )
        _assert_no_marked_check_effects(case, label=name)


def test_production_fixture_verify_launch_context_rejects_changed_manifest(
    tmp_path, monkeypatch,
):
    marker = tmp_path / "check-ran"
    original_write = engine.write_manifest
    tampered: dict[str, object] = {}

    def write_then_change(path, value):
        digest = original_write(path, value)
        if "path" not in tampered:
            changed = json.loads(json.dumps(dict(value)))
            changed["worktree"] = str(tmp_path / "foreign-worktree")
            original_write(path, changed)
            tampered["path"] = path
            tampered["bytes"] = path.read_bytes()
        return digest

    monkeypatch.setattr(engine, "write_manifest", write_then_change)
    orchestrator, attempt_id, error, _case, _provider = _run_fixture_verify_case(
        tmp_path, monkeypatch, "changed-manifest",
        [_check_marker(marker)],
    )
    assert isinstance(error, engine.StepExecutionError)
    assert not marker.exists()
    folder = orchestrator.artifact("P1") / f"verify-{attempt_id}"
    assert not (folder / "check-0-artifacts").exists()
    assert not (folder / "check-0.json").exists()
    assert not (folder / "check-0.stdout").exists()
    assert not (folder / "check-0.stderr").exists()
    assert not (folder / "result.json").exists()
    assert tampered["path"] == folder / "checks.json"
    assert tampered["path"].read_bytes() == tampered["bytes"]
    assert not any(
        item.get("verdict") == "CHECKS_PASSED"
        for item in orchestrator.entry("P1").get("step_results", [])
    )
    assert orchestrator.entry("P1")["stage"] == "VERIFY"


def test_production_fixture_verify_rejects_identity_change_before_launch(
    tmp_path, monkeypatch,
):
    _patch_scope(monkeypatch)
    marker = tmp_path / "check-ran"
    with HealthServer() as health:
        provider = FakeExternalProvider()
        gitrepo = make_repo(tmp_path)
        runtime = _runtime(tmp_path, gitrepo, provider, _ambient(health.endpoint))
        orchestrator = _orchestrator(
            tmp_path, gitrepo, _spec(), runtime, RecordingCoder(),
            checks=[_check_marker(marker)],
        )
        attempt_id = _begin(orchestrator, gitrepo.root)
        original = orchestrator._admitted_verify_observation_identity
        calls = {"count": 0}

        def changed(pid, record, attempt):
            identity = original(pid, record, attempt)
            calls["count"] += 1
            if calls["count"] >= 2 and identity is not None:
                return {**identity, "nonce": "0" * 32}
            return identity

        monkeypatch.setattr(
            orchestrator, "_admitted_verify_observation_identity", changed,
        )
        with pytest.raises(engine.StepExecutionError) as caught:
            _verify(orchestrator, gitrepo.root)
        _finish(orchestrator, "FAILED")
    assert calls["count"] >= 2
    assert caught.value.code == "FIXTURE_WORKLOAD_LAUNCH_FAILED"
    assert not marker.exists()
    folder = orchestrator.artifact("P1") / f"verify-{attempt_id}"
    assert not (folder / "check-0-artifacts").exists()
    assert not (folder / "check-0.json").exists()
    assert not (folder / "check-0.stdout").exists()
    assert not (folder / "check-0.stderr").exists()
    assert not (folder / "result.json").exists()
    assert not any(
        item.get("verdict") == "CHECKS_PASSED"
        for item in orchestrator.entry("P1").get("step_results", [])
    )
    assert orchestrator.entry("P1")["stage"] == "VERIFY"
