"""Deterministic tests for unexpected fixture-child failure diagnostics."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for extra in (ROOT / "scripts", ROOT / "tests"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

import fixture_child_diagnostics as child_diagnostics  # noqa: E402
import fixture_crash_child  # noqa: E402
import fixture_workflow_e2e_child  # noqa: E402
from codegrinder import engine  # noqa: E402
from codegrinder.fixture_podman import PodmanResult  # noqa: E402
from fixture_podman_support import make_repo  # noqa: E402


def _private_dir(tmp_path: Path, name: str = "evidence") -> Path:
    directory = tmp_path / name
    directory.mkdir(mode=0o700, parents=True)
    directory.chmod(0o700)
    return directory


def _operation_phase(state: Path, operation_id: str, phase: str) -> None:
    operations = state / "operations"
    operations.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = operations / "op.json"
    path.write_text(
        json.dumps({"operation_id": operation_id, "phase": phase}),
        encoding="utf-8",
    )
    path.chmod(0o600)


def _raise_with_chain(secret: str) -> None:
    try:
        raise ValueError(secret)
    except ValueError as cause:
        try:
            raise KeyError(secret)
        except KeyError as suppressed:
            error = RuntimeError(secret)
            error.__cause__ = cause
            error.__context__ = suppressed
            error.__suppress_context__ = True
            raise error


def test_crash_child_main_records_unexpected_exception_and_provider_stage(
    tmp_path, monkeypatch,
):
    case = tmp_path / "crash"
    state = case / "state"
    _operation_phase(state, "OP-1", "PROVISIONING")
    directory = _private_dir(case)
    destination = directory / "child.json"
    secret = "secret-crash-child-sentinel"

    def injected_owned(args, context):
        context["provider_stage"] = "volume_create"
        context["provider_return_code"] = 1
        try:
            _raise_with_chain(secret)
        except RuntimeError as error:
            raise error

    monkeypatch.setattr(fixture_crash_child, "_owned", injected_owned)
    status = fixture_crash_child.main([
        "owned", "--state", str(state), "--repo", str(case / "repo"),
        "--operation-id", "OP-1", "--fault", "injected",
        "--diagnostic-file", str(destination),
    ])
    assert status == 1
    record = child_diagnostics.read_child_diagnostic(
        destination, expected_exit_code=1,
    )
    assert record.status == "AVAILABLE"
    assert record.exception_type == "RuntimeError"
    assert record.operation_phase == "PROVISIONING"
    assert record.provider_stage == "volume_create"
    assert record.provider_return_code == 1
    assert record.child_exit_code == 1
    assert [entry["relation"] for entry in record.chain] == [
        "exception", "cause", "context",
    ]
    assert record.frames
    assert record.location == "repository"
    assert secret not in destination.read_text(encoding="utf-8")


def test_workflow_child_main_records_phase_and_safe_frames_after_admission(
    tmp_path, monkeypatch,
):
    case = tmp_path / "workflow"
    state = case / "state"
    _operation_phase(state, "OP-2", "ACTIVE")
    directory = _private_dir(case)
    destination = directory / "child.json"
    secret = "secret-workflow-child-sentinel"

    def injected_run(args, context):
        context["operation_id"] = "OP-2"
        _raise_with_chain(secret)

    monkeypatch.setattr(fixture_workflow_e2e_child, "_run", injected_run)
    status = fixture_workflow_e2e_child.main([
        "--case", str(case), "--fault", "injected",
        "--diagnostic-file", str(destination),
    ])
    assert status == 1
    record = child_diagnostics.read_child_diagnostic(
        destination, expected_exit_code=1,
    )
    assert record.status == "AVAILABLE"
    assert record.operation_phase == "ACTIVE"
    assert record.exception_type == "RuntimeError"
    assert record.location == "repository"
    assert record.file == "tests/test_fixture_child_diagnostics.py"
    assert [entry["relation"] for entry in record.chain] == [
        "exception", "cause", "context",
    ]
    assert secret not in destination.read_text(encoding="utf-8")


def test_workflow_child_outer_entry_records_failure_before_launch(
    tmp_path, monkeypatch,
):
    case = tmp_path / "before-launch"
    case.mkdir()
    make_repo(case)
    (case / "guide.md").write_text("# Guide\n", encoding="utf-8")
    (case / "roadmap.md").write_text(
        "# Synthetic roadmap\n\n"
        "version: 2\n"
        "roadmap-revision: v1\n"
        "base-branch: main\n"
        "command-timeout-seconds: 120\n"
        "merge-mode: manual\n"
        "required-checks:\n"
        "- tests\n\n"
        "## P1: Synthetic\n\n"
        "### Goal\nProve failure evidence.\n\n"
        "### Dependencies\n- none\n\n"
        "### Acceptance\n- Evidence is retained.\n\n"
        "### Allowed Paths\n- src/**\n\n"
        "### Fixtures\n- rustfs\n\n"
        "### Checks\n- true\n",
        encoding="utf-8",
    )
    directory = _private_dir(case)
    destination = directory / "child.json"
    secret = "secret-before-launch"

    def failing_worktree(*args, **kwargs):
        raise OSError(secret)

    monkeypatch.setattr(fixture_workflow_e2e_child, "_worktree", failing_worktree)
    # _run installs test-only engine seams; record them so teardown restores.
    monkeypatch.setattr(
        engine.base_reconciliation, "check_candidate",
        engine.base_reconciliation.check_candidate,
    )
    monkeypatch.setattr(
        engine.base_reconciliation, "modified_paths",
        engine.base_reconciliation.modified_paths,
    )
    monkeypatch.setattr(engine, "validate_paths", engine.validate_paths)
    status = fixture_workflow_e2e_child.main([
        "--case", str(case), "--fault", "injected",
        "--diagnostic-file", str(destination),
    ])
    assert status == 1
    record = child_diagnostics.read_child_diagnostic(
        destination, expected_exit_code=1,
    )
    assert record.status == "AVAILABLE"
    assert record.exception_type == "OSError"
    assert record.operation_phase is None
    assert record.frames
    assert record.location == "repository"
    assert secret not in destination.read_text(encoding="utf-8")


def test_crash_runner_records_only_fixed_stage_and_numeric_status():
    class StubRunner:
        def __init__(self):
            self.fail = False

        def run(self, argv, *, deadline):
            if self.fail:
                raise RuntimeError("secret-podman-argv-and-output")
            return PodmanResult(1, b"secret stdout")

    context: dict[str, object] = {}
    stub = StubRunner()
    runner = fixture_crash_child.CrashRunner(stub, "no-fault", context)  # type: ignore[arg-type]
    result = runner.run(
        ["volume", "create", "--label", "secret=value", "volume-secret-name"],
        deadline=0.0,
    )
    assert result.returncode == 1
    assert context == {
        "provider_stage": "volume_create",
        "provider_return_code": 1,
    }
    assert "secret" not in json.dumps(context)

    stub.fail = True
    with pytest.raises(RuntimeError):
        runner.run(
            ["image", "inspect", "--format", "json", "secret-image"],
            deadline=0.0,
        )
    assert context == {
        "provider_stage": "image_inspect",
        "provider_return_code": None,
    }
    assert "secret" not in json.dumps(context)


@pytest.mark.parametrize(("command", "stage"), [
    (("--version",), "runtime_version"),
    (("info", "--format", "x"), "runtime_info"),
    (("image", "exists", "x"), "image_exists"),
    (("image", "inspect", "x"), "image_inspect"),
    (("volume", "create", "x"), "volume_create"),
    (("network", "create", "x"), "network_create"),
    (("create", "--name", "x"), "container_create"),
    (("start", "x"), "container_start"),
    (("stop", "--time", "30", "x"), "container_stop"),
    (("container", "rm", "x"), "container_remove"),
    (("network", "rm", "x"), "network_remove"),
    (("volume", "rm", "x"), "volume_remove"),
    (("ps", "-a", "--filter", "x"), "topology_ps"),
    (("unknown", "secret"), "other"),
])
def test_provider_command_stage_never_retains_arguments(command, stage):
    mapped = child_diagnostics.provider_command_stage(command)
    assert mapped == stage
    assert "secret" not in mapped
    assert child_diagnostics.provider_command_stage("volume create secret") == "other"


def test_child_return_record_schema_privacy_exclusivity_and_validation(tmp_path):
    directory = _private_dir(tmp_path, "returns")
    destination = directory / "return.json"
    assert child_diagnostics.emit_child_return(
        destination,
        child_exit_code=2,
        error_code=None,
        workflow_stage="VERIFY",
        attempt_id="P1-00000004",
    )
    info = destination.lstat()
    assert info.st_mode & 0o077 == 0
    assert info.st_nlink == 1
    record = child_diagnostics.read_child_diagnostic(
        destination, expected_exit_code=2,
    )
    assert record.status == "AVAILABLE"
    assert record.record_type == "return"
    assert record.child_exit_code == 2
    assert record.error_code is None
    assert record.workflow_stage == "VERIFY"
    assert record.attempt_id == "P1-00000004"
    assert record.payload() == {
        "record_type": "return",
        "status": "AVAILABLE",
        "child_exit_code": 2,
        "error_code": None,
        "workflow_stage": "VERIFY",
        "attempt_id": "P1-00000004",
        "stop_code": None,
    }
    assert "child_record=return" in child_diagnostics.safe_child_summary(record)
    assert "child_attempt_id=P1-00000004" in child_diagnostics.safe_child_summary(record)
    with pytest.raises(child_diagnostics.ChildDiagnosticError):
        child_diagnostics.read_child_diagnostic(
            destination, expected_exit_code=3,
        )
    # Exclusive one-shot evidence is never overwritten.
    before = destination.read_bytes()
    assert not child_diagnostics.emit_child_return(destination, child_exit_code=2)
    assert destination.read_bytes() == before

    # A normal return record is distinct from an exception record.
    error = RuntimeError("secret-exception-message")
    exception_destination = directory / "exception.json"
    assert child_diagnostics.emit_child_diagnostic(
        exception_destination, error, child_exit_code=2,
        workflow_stage="VERIFY", attempt_id="P1-00000004",
    )
    exception_payload = json.loads(exception_destination.read_text(encoding="utf-8"))
    assert exception_payload["exception_type"] == "RuntimeError"
    assert "record_type" not in exception_payload
    assert exception_payload["workflow_stage"] == "VERIFY"
    assert exception_payload["attempt_id"] == "P1-00000004"

    # Bounds and allowlists fail closed as an explicit INCOMPLETE record.
    assert child_diagnostics.build_child_return_record(
        child_exit_code=256,
    ) == {"version": 1, "status": "INCOMPLETE"}
    for overrides in (
        {"child_exit_code": 2, "error_code": "SECRET_CODE"},
        {"child_exit_code": 2, "workflow_stage": "SECRET_STAGE"},
        {"child_exit_code": 2, "attempt_id": "../secret"},
        {"child_exit_code": "2"},
    ):
        assert child_diagnostics.build_child_return_record(**overrides) == {
            "version": 1, "status": "INCOMPLETE",
        }

    valid = json.loads(destination.read_text(encoding="utf-8"))
    mutations = [
        {"record_type": "exception"},
        {"extra": "secret-extra"},
        {"child_exit_code": 256},
        {"child_exit_code": True},
        {"error_code": "SECRET_CODE"},
        {"workflow_stage": "SECRET_STAGE"},
        {"attempt_id": "../secret"},
    ]
    for index, mutation in enumerate(mutations):
        body = {**valid, **mutation}
        path = directory / f"invalid-{index}.json"
        path.write_text(json.dumps(body), encoding="utf-8")
        path.chmod(0o600)
        with pytest.raises(child_diagnostics.ChildDiagnosticError):
            child_diagnostics.read_child_diagnostic(path)
    # Return records use the same private-directory and link safeguards.
    open_directory = tmp_path / "open-return-dir"
    open_directory.mkdir()
    open_directory.chmod(0o755)
    assert not child_diagnostics.emit_child_return(
        open_directory / "return.json", child_exit_code=2,
    )


def test_child_return_stop_code_is_optional_allowlisted_and_private(tmp_path):
    directory = _private_dir(tmp_path, "return-stops")
    destination = directory / "return.json"
    secret = "secret-child-stop-code-detail"
    assert child_diagnostics.emit_child_return(
        destination,
        child_exit_code=2,
        error_code=None,
        workflow_stage="PLAN",
        attempt_id="P1-00000004",
        stop_code="PLANNING_BLOCKED",
    )
    record = child_diagnostics.read_child_diagnostic(
        destination, expected_exit_code=2,
    )
    assert record.stop_code == "PLANNING_BLOCKED"
    assert record.payload()["stop_code"] == "PLANNING_BLOCKED"
    assert "child_stop_code=PLANNING_BLOCKED" in child_diagnostics.safe_child_summary(record)
    retained = destination.read_text(encoding="utf-8")
    assert "stop_code" in retained
    assert secret not in retained

    # Legacy return records without the optional field remain readable.
    legacy_path = directory / "legacy.json"
    legacy_path.write_text(json.dumps({
        "version": 1,
        "status": "AVAILABLE",
        "record_type": "return",
        "child_exit_code": 2,
        "error_code": None,
        "workflow_stage": "VERIFY",
        "attempt_id": "P1-00000004",
    }) + "\n", encoding="utf-8")
    legacy_path.chmod(0o600)
    legacy = child_diagnostics.read_child_diagnostic(legacy_path)
    assert legacy.stop_code is None
    assert legacy.payload()["stop_code"] is None

    # Invalid/unrecognized stop codes fail closed to INCOMPLETE or rejection.
    assert child_diagnostics.build_child_return_record(
        child_exit_code=2, stop_code="SECRET_UNLISTED_TOKEN",
    ) == {"version": 1, "status": "INCOMPLETE"}
    assert child_diagnostics.build_child_return_record(
        child_exit_code=2, stop_code=secret,
    ) == {"version": 1, "status": "INCOMPLETE"}
    valid = json.loads(destination.read_text(encoding="utf-8"))
    for index, mutation in enumerate((
        {"stop_code": "SECRET_UNLISTED_TOKEN"},
        {"stop_code": 7},
        {"stop_code": secret},
        {"extra": "secret-extra"},
    )):
        body = {**valid, **mutation}
        path = directory / f"invalid-stop-{index}.json"
        path.write_text(json.dumps(body), encoding="utf-8")
        path.chmod(0o600)
        with pytest.raises(child_diagnostics.ChildDiagnosticError):
            child_diagnostics.read_child_diagnostic(path)


def _valid_public_invocation_body(**overrides):
    from fixture_e2e_schema import validate_public_invocation

    invocation_id = overrides.pop("invocation_id", "ab" * 16)
    att = "P1-00000003"
    summary = [
        "PRESENT", "VERIFY", 3, att, "INTERRUPTED", "NOT_STARTED",
        "MATCH", "ABSENT", "MATCH", "CLEANED", True, True, False, True,
        "FIXTURE_INTERRUPTED",
    ]
    event = [1, "EMIT", "WORKFLOW_START", "PREFLIGHT", None, None]
    body = {
        "version": 1,
        "invocation_id": invocation_id,
        "case": "P25",
        "subcase": "CRASH_CONTINUATION",
        "command": "RUN",
        "inputs": {
            "config_sha256": "c" * 64,
            "roadmap_sha256": "d" * 64,
            "guide_sha256": "e" * 64,
            "repository": "UNAVAILABLE",
            "state_location": "MATCH",
            "context": "NOT_CONSTRUCTED",
            "context_mismatch": "NOT_APPLICABLE",
            "fixtures": ["rustfs"],
        },
        "prior_attempt_id": att,
        "expected_next_attempt_id": "P1-00000004",
        "before": list(summary),
        "after": list(summary),
        "events": [list(event)],
        "event_count": 1,
        "events_overflow": 0,
        "first_refusal": None,
        "terminal": {
            "exit_kind": "RETURN", "exit_code": 2,
            "site": "CLI_HANDLER_ERROR", "code": "ROADMAP_MISSING",
            "exception_type": "OTHER_EXCEPTION", "decision_count": 1,
        },
        "admission": "NOT_ADMITTED",
        "marker": {"status": "NOT_APPLICABLE", "attempt_id": None},
        "signal": {"sent": None, "target_current": None},
        "evidence_status": "LIMITED",
    }
    body.update(overrides)
    normalized = validate_public_invocation(body)
    assert normalized is not None
    return normalized


def _maximal_public_invocation_body():
    from fixture_e2e_schema import (
        FIXTURE_ERROR_CODES,
        WORKFLOW_STOP_CODES,
        validate_public_invocation,
    )

    att = "A" * 24
    max_fixture = max(FIXTURE_ERROR_CODES, key=len)
    max_stop = max(WORKFLOW_STOP_CODES, key=len)
    summary = [
        "PRESENT", "CODE_FIXUP", 1_000_000, att, "INTERRUPTED", "NOT_STARTED",
        "UNAVAILABLE", "UNAVAILABLE", "UNAVAILABLE", "CLEANUP_PENDING",
        False, False, False, False, max_fixture,
    ]
    def event(ordinal):
        return [
            ordinal, "OPERATION_WRITE", "N" * 33, "CODE_FIXUP",
            att, max_stop,
        ]
    events = [event(index + 1) for index in range(6)] + [
        event(99995 + index) for index in range(6)
    ]
    body = {
        "version": 1,
        "invocation_id": "f" * 32,
        "case": "P28",
        "subcase": "WORKFLOW_CANCELLATION",
        "command": "RUN",
        "inputs": {
            "config_sha256": "f" * 64,
            "roadmap_sha256": "f" * 64,
            "guide_sha256": "f" * 64,
            "repository": "MISMATCH",
            "state_location": "MISMATCH",
            "context": "NOT_CONSTRUCTED",
            "context_mismatch": "CONFIG_DEFINITION",
            "fixtures": ["r" * 24, "s" * 24],
        },
        "prior_attempt_id": att,
        "expected_next_attempt_id": att,
        "before": list(summary),
        "after": list(summary),
        "events": events,
        "event_count": 100_000,
        "events_overflow": 100_000 - len(events),
        "first_refusal": event(1),
        "terminal": {
            "exit_kind": "SYSTEM_EXIT", "exit_code": -255,
            "site": "RECOVERY_STAGE_RECONCILIATION", "code": max_stop,
            "exception_type": "OTHER_EXCEPTION", "decision_count": 1000,
        },
        "admission": "UNKNOWN",
        "marker": {"status": "UNAVAILABLE", "attempt_id": att},
        "signal": {"sent": False, "target_current": False},
        "evidence_status": "UNAVAILABLE",
    }
    normalized = validate_public_invocation(body)
    assert normalized is not None
    return normalized


def test_child_records_extend_with_validated_public_invocation(tmp_path):
    directory = _private_dir(tmp_path, "public-invocation-return")
    invocation = _valid_public_invocation_body()
    destination = directory / "return.json"
    assert child_diagnostics.emit_child_return(
        destination, child_exit_code=2, error_code=None,
        workflow_stage="VERIFY", attempt_id="P1-00000003",
        stop_code="ROADMAP_MISSING", public_invocation=invocation,
    )
    record = child_diagnostics.read_child_diagnostic(
        destination, expected_exit_code=2,
    )
    assert record.public_invocation == invocation
    assert record.payload()["public_invocation"] == invocation
    assert "public_invocation=" in child_diagnostics.safe_child_summary(record)
    assert "DIAGNOSTIC_UNAVAILABLE" not in child_diagnostics.safe_child_summary(record)
    assert destination.stat().st_size <= child_diagnostics.MAX_CHILD_DIAGNOSTIC_BYTES

    # Exception records also retain the same validated extension.
    exception_destination = directory / "exception.json"
    error = RuntimeError("secret-public-invocation-exception")
    assert child_diagnostics.emit_child_diagnostic(
        exception_destination, error, child_exit_code=1,
        workflow_stage="VERIFY", attempt_id="P1-00000003",
        public_invocation=invocation,
    )
    exception = child_diagnostics.read_child_diagnostic(
        exception_destination, expected_exit_code=1,
    )
    assert exception.public_invocation == invocation
    assert "secret-public-invocation-exception" not in exception_destination.read_text(
        encoding="utf-8",
    )

    # Invalid, extra and secret-bearing invocation fields fail closed.
    for index, mutation in enumerate((
        {"extra": "secret-extra"},
        {"invocation_id": "not-hex"},
        {"terminal": {**invocation["terminal"], "code": "SECRET_CODE"}},
        {"before": invocation["before"][:-1] + ["SECRET_STALE"]},
        {"signal": {"sent": True, "target_current": True}},
    )):
        invalid = {**invocation, **mutation}
        rejected_path = directory / f"invalid-{index}.json"
        assert child_diagnostics.emit_child_return(
            rejected_path, child_exit_code=2,
            public_invocation=invalid,
        )
        rejected = child_diagnostics.read_child_diagnostic(rejected_path)
        assert rejected.status == "INCOMPLETE"
        assert rejected.public_invocation is None
        assert child_diagnostics.build_child_return_record(
            child_exit_code=2, public_invocation=invalid,
        ) == {"version": 1, "status": "INCOMPLETE"}


def test_child_record_bounds_compact_events_but_keep_public_invocation_terminal(
    tmp_path,
):
    directory = _private_dir(tmp_path, "public-invocation-bounds")
    maximal = _maximal_public_invocation_body()
    destination = directory / "return.json"
    assert child_diagnostics.emit_child_return(
        destination, child_exit_code=2, error_code=None,
        workflow_stage="VERIFY", attempt_id="P" * 80,
        stop_code="ROADMAP_MISSING", public_invocation=maximal,
    )
    assert destination.stat().st_size <= child_diagnostics.MAX_CHILD_DIAGNOSTIC_BYTES
    record = child_diagnostics.read_child_diagnostic(
        destination, expected_exit_code=2,
    )
    assert record.status == "AVAILABLE"
    assert record.public_invocation is not None
    assert record.public_invocation["terminal"] == maximal["terminal"]
    assert record.public_invocation["events"] == maximal["events"]
    assert record.public_invocation["events_overflow"] == maximal["events_overflow"]

    # A deep exception record fits by the same terminal-preserving
    # compaction rather than overflowing the private file bound.
    def deep_exception(depth):
        if depth <= 0:
            raise RuntimeError("bounded")
        return deep_exception(depth - 1)

    try:
        deep_exception(10)
    except RuntimeError as caught:
        error = caught
    exception_destination = directory / "exception.json"
    assert child_diagnostics.emit_child_diagnostic(
        exception_destination, error, child_exit_code=1,
        public_invocation=maximal,
    )
    assert exception_destination.stat().st_size <= child_diagnostics.MAX_CHILD_DIAGNOSTIC_BYTES
    exception = child_diagnostics.read_child_diagnostic(
        exception_destination, expected_exit_code=1,
    )
    assert exception.status == "AVAILABLE"
    assert exception.public_invocation is not None
    assert exception.public_invocation["terminal"] == maximal["terminal"]
    assert exception.public_invocation["events"] == []
    assert exception.public_invocation["events_overflow"] == maximal["event_count"]

    # One extra unknown field in the stored envelope is rejected on read.
    valid = json.loads(destination.read_text(encoding="utf-8"))
    valid["public_invocation"]["extra"] = "secret-extra"
    hostile = directory / "hostile.json"
    hostile.write_text(json.dumps(valid), encoding="utf-8")
    hostile.chmod(0o600)
    with pytest.raises(child_diagnostics.ChildDiagnosticError):
        child_diagnostics.read_child_diagnostic(hostile)


def test_public_workflow_child_ordinary_run_mode_argv_and_mixing_refusal(
    tmp_path, monkeypatch,
):
    import fixture_public_workflow_child as public_child

    case = tmp_path / "public-child-ordinary"
    case.mkdir()
    repo = make_repo(case)
    roadmap = case / "roadmap.md"
    roadmap.write_text("# synthetic\n", encoding="utf-8")
    config = case / "grind.toml"
    config.write_text("", encoding="utf-8")
    guide = case / "guide.md"
    guide.write_text("# Guide\n", encoding="utf-8")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state-home"))
    monkeypatch.chdir(repo.root)
    calls: list[list[str]] = []

    def capture(argv):
        calls.append(list(argv))
        return 0

    monkeypatch.setattr(public_child.cli, "main", capture)
    base = [
        "--config", str(config), "--roadmap", str(roadmap),
        "--guide", str(guide),
    ]
    assert public_child.main(base) == 0
    assert calls[-1] == [
        "run", "--pr", "P1", "--conf", str(config),
        "-r", str(roadmap), "-g", str(guide),
    ]
    assert public_child.main(base + ["--ordinary-run"]) == 0
    assert calls[-1] == [
        "run", "--conf", str(config),
        "-r", str(roadmap), "-g", str(guide),
    ]
    assert "--pr" not in calls[-1]
    assert public_child.main(base + ["--fixtures", "edge"]) == 0
    assert calls[-1] == [
        "run", "--pr", "P1", "--conf", str(config),
        "-r", str(roadmap), "-g", str(guide), "--fixtures", "edge",
    ]

    calls.clear()
    marker = tmp_path / "before-verify-admission"
    assert public_child.main(base + [
        "--ordinary-run", "--fault", "signal_before_verify_admission",
        "--marker", str(marker),
    ]) == 2
    assert public_child.main(base + [
        "--ordinary-run", "--fixtures", "edge",
    ]) == 2
    assert calls == []
    assert not marker.exists()


def test_public_workflow_child_invocation_option_records_current_invocation(
    tmp_path, monkeypatch,
):
    import fixture_public_workflow_child as public_child

    case = tmp_path / "public-child-invocation"
    case.mkdir()
    repo = make_repo(case)
    roadmap = case / "roadmap.md"
    roadmap.write_text("# synthetic\n", encoding="utf-8")
    config = case / "grind.toml"
    config.write_text("", encoding="utf-8")
    guide = case / "guide.md"
    guide.write_text("# Guide\n", encoding="utf-8")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state-home"))
    monkeypatch.chdir(repo.root)
    state_dir, _worktree = (
        __import__("test_fixture_verify_e2e", fromlist=["_public_workflow_paths"])
        ._public_workflow_paths(repo.root, roadmap)
    )
    state_dir.mkdir(parents=True, mode=0o700)
    state_dir.chmod(0o700)
    state_file = state_dir / "state.json"
    state_file.write_text(json.dumps({
        "prs": {"P1": {
            "attempt_counter": 3,
            "stage": "VERIFY",
            "execution": {
                "id": "P1-00000003", "pr_id": "P1", "stage": "VERIFY",
                "status": "INTERRUPTED", "launch_state": "NOT_STARTED",
                "process": None,
            },
        }},
    }), encoding="utf-8")
    state_file.chmod(0o600)
    directory = _private_dir(tmp_path, "child-invocation-records")
    invocation_id = "cd" * 16

    def normal_exit(_argv):
        return 2

    monkeypatch.setattr(
        public_child.cli, "main", normal_exit,
    )
    destination = directory / "return.json"
    assert public_child.main([
        "--config", str(config), "--roadmap", str(roadmap),
        "--guide", str(guide), "--diagnostic-file", str(destination),
        "--invocation-id", invocation_id,
        "--invocation-fixtures", "rustfs",
    ]) == 2
    record = child_diagnostics.read_child_diagnostic(
        destination, expected_exit_code=2,
    )
    assert record.status == "AVAILABLE"
    assert record.record_type == "return"
    assert record.attempt_id == "P1-00000003"
    assert record.error_code is None
    assert record.stop_code is None
    assert record.public_invocation is not None
    assert record.public_invocation["invocation_id"] == invocation_id
    assert record.public_invocation["case"] == "P28"
    assert record.public_invocation["subcase"] == "WORKFLOW_CANCELLATION"
    assert record.public_invocation["terminal"]["exit_kind"] == "RETURN"
    assert record.public_invocation["terminal"]["exit_code"] == 2
    assert record.public_invocation["admission"] in (
        "NOT_ADMITTED", "UNKNOWN",
    )

    # Numeric SystemExit preserves both its actual exit status and exception
    # record type, with the current invocation attached.
    def numeric_exit(_argv):
        raise SystemExit(7)

    monkeypatch.setattr(public_child.cli, "main", numeric_exit)
    exit_path = directory / "system-exit.json"
    assert public_child.main([
        "--config", str(config), "--roadmap", str(roadmap),
        "--guide", str(guide), "--diagnostic-file", str(exit_path),
        "--invocation-id", "ef" * 16,
    ]) == 7
    exit_record = child_diagnostics.read_child_diagnostic(
        exit_path, expected_exit_code=7,
    )
    assert exit_record.status == "AVAILABLE"
    assert exit_record.record_type is None
    assert exit_record.exception_type == "SystemExit"
    assert exit_record.child_exit_code == 7
    assert exit_record.public_invocation is not None
    assert exit_record.public_invocation["terminal"]["exit_kind"] == "SYSTEM_EXIT"
    assert exit_record.public_invocation["terminal"]["exit_code"] == 7
