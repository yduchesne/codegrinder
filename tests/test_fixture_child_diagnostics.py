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
