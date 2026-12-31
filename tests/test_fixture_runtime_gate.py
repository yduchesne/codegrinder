"""Synthetic protocol tests for scripts/test-fixtures.sh without live Podman."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from codegrinder import check_artifacts
from fixture_runtime_support import nested_gate_environment

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "test-fixtures.sh"
MODULES = (
    "fixture_gate.py",
    "fixture_e2e_diagnostics.py",
    "fixture_e2e_schema.py",
    "fixture_e2e_report.py",
    "fixture_child_diagnostics.py",
)


def _private_dir(tmp_path: Path, name: str = "artifacts") -> Path:
    parent = tmp_path / f"{name}-parent"
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    parent.chmod(0o700)
    directory = parent / name
    directory.mkdir(mode=0o700, exist_ok=True)
    directory.chmod(0o700)
    return directory


def _make_case(
    tmp_path: Path, source: str, *,
    required: str | tuple[str, ...] = "test_mini_case",
    child_state: tuple[Path, Path] | None = None,
) -> tuple[Path, Path, Path]:
    case = tmp_path / "runtime-gate"
    for directory in (case / "scripts", case / "tests", case / "bin"):
        directory.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(SCRIPT, case / "scripts" / "test-fixtures.sh")
    for module in MODULES:
        shutil.copyfile(ROOT / "scripts" / module, case / "scripts" / module)
    copied = (case / "scripts" / "test-fixtures.sh").read_text(encoding="utf-8")
    head, rest = copied.split("required_tests=(", 1)
    _, tail = rest.split(")", 1)
    required_names = (required,) if isinstance(required, str) else tuple(required)
    required_lines = "".join(
        f'  "tests/test_fixture_runtime.py::{name}"\n'
        for name in required_names
    )
    copied = (
        head
        + "required_tests=(\n"
        + required_lines
        + ")\n"
        + tail
    )
    (case / "scripts" / "test-fixtures.sh").write_text(copied, encoding="utf-8")
    (case / "pytest.ini").write_text(
        "[pytest]\nmarkers =\n    fixture_runtime: synthetic runtime gate\n",
        encoding="utf-8",
    )
    (case / "tests" / "test_fixture_runtime.py").write_text(
        textwrap.dedent(source), encoding="utf-8",
    )
    if child_state is not None:
        state, operation_id = child_state
        operations = state / "operations"
        operations.mkdir(parents=True, mode=0o700, exist_ok=True)
        operation = operations / "op.json"
        operation.write_text(
            json.dumps({"operation_id": operation_id, "phase": "PROVISIONING"}),
            encoding="utf-8",
        )
        operation.chmod(0o600)
    podman = case / "bin" / "podman"
    podman.write_text(
        "#!/usr/bin/env bash\n"
        "if [[ -n \"${PREFLIGHT_LOG:-}\" ]]; then\n"
        "  printf '%s\\n' \"$*\" >> \"$PREFLIGHT_LOG\"\n"
        "fi\n"
        "case \"$1\" in\n"
        "  --version) echo 'podman version 4.9.3' ;;\n"
        "  info)\n"
        "    case \"$*\" in\n"
        "      *Rootless*) echo true ;;\n"
        "      *NetworkBackend*) echo netavark ;;\n"
        "      *OCIRuntime*) echo crun ;;\n"
        "    esac ;;\n"
        "  image)\n"
        "    if [[ \"$2\" == exists ]]; then exit 0; fi\n"
        "    if [[ \"$2\" == inspect ]]; then\n"
        "      echo 'sha256:69bd3c4d8d79b74723bfd68c9fbd9085155d4d4b44a5a136d87502f3075cc68c'\n"
        "    fi ;;\n"
        "  *) exit 1 ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    podman.chmod(0o755)
    uv = case / "bin" / "uv"
    uv.write_text(
        f"#!{sys.executable}\n"
        "import os, sys\n"
        "args = sys.argv[1:]\n"
        "log = os.environ.get('RUNTIME_GATE_UV_LOG')\n"
        "if log:\n"
        "    with open(log, 'a', encoding='utf-8') as handle:\n"
        "        handle.write(' '.join(args) + '\\n')\n"
        "forced = os.environ.get('RUNTIME_GATE_UV_EXIT')\n"
        "if forced:\n"
        "    sys.exit(int(forced))\n"
        "if args[:1] == ['run']:\n"
        "    args = args[1:]\n"
        "if args[:1] == ['--no-sync']:\n"
        "    args = args[1:]\n"
        "if args[:1] == ['pytest']:\n"
        "    args = args[1:]\n"
        "    os.execv(sys.executable, [sys.executable, '-m', 'pytest', *args])\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    uv.chmod(0o755)
    return case, podman, uv


def _environment(
    case: Path, podman: Path, *, artifact: Path | None = None,
    standalone: Path | None = None, **extra: str,
) -> dict[str, str]:
    environment = dict(os.environ)
    environment.pop("CODEGRINDER_CHECK_ARTIFACT_DIR", None)
    environment.pop("CODEGRINDER_FIXTURE_RUNTIME_EVIDENCE", None)
    environment.pop("PYTHONPATH", None)
    environment["PATH"] = (
        str(case / "bin")
        + os.pathsep
        + environment.get("PATH", "/usr/bin:/bin")
    )
    environment["CODEGRINDER_PODMAN"] = str(podman)
    if artifact is not None:
        environment["CODEGRINDER_CHECK_ARTIFACT_DIR"] = str(artifact)
    if standalone is not None:
        environment["CODEGRINDER_FIXTURE_RUNTIME_EVIDENCE"] = str(standalone)
    environment.update(extra)
    return environment


def _run(case: Path, environment: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(case / "scripts" / "test-fixtures.sh")],
        cwd=case, env=environment, capture_output=True, text=True, timeout=120,
    )


def _assert_private_single_link(path: Path) -> None:
    info = path.lstat()
    assert path.is_file()
    assert info.st_mode & 0o077 == 0
    assert info.st_nlink == 1
    assert path.resolve() == path


def _directory_snapshot(directory: Path):
    root = directory.lstat()
    entries = {}
    for path in sorted(directory.rglob("*")):
        info = path.lstat()
        relative = path.relative_to(directory).as_posix()
        if path.is_symlink():
            payload = os.readlink(path).encode("utf-8")
        elif path.is_file():
            payload = path.read_bytes()
        else:
            payload = b""
        entries[relative] = (
            info.st_mode, info.st_uid, info.st_gid,
            info.st_size, info.st_mtime_ns, payload,
        )
    return (
        (root.st_mode, root.st_uid, root.st_gid, root.st_mtime_ns),
        entries,
    )


def test_nested_gate_environment_is_isolated_and_does_not_mutate_parent(
    tmp_path, monkeypatch,
):
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    podman = fake_bin / "podman"
    podman.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    podman.chmod(0o755)
    monkeypatch.setenv("CODEGRINDER_CHECK_ARTIFACT_DIR", str(tmp_path / "parent"))
    monkeypatch.setenv(
        "CODEGRINDER_FIXTURE_RUNTIME_EVIDENCE", str(tmp_path / "evidence"),
    )
    monkeypatch.setenv("CODEGRINDER_FIXTURE_RUNTIME_TIMEOUT", "invalid")
    ambient = dict(os.environ)
    environment = nested_gate_environment(
        fake_bin, podman, PREFLIGHT_LOG=str(tmp_path / "preflight.log"),
    )
    assert dict(os.environ) == ambient
    for name in (
        "CODEGRINDER_CHECK_ARTIFACT_DIR",
        "CODEGRINDER_FIXTURE_RUNTIME_EVIDENCE",
        "CODEGRINDER_FIXTURE_RUNTIME_TIMEOUT",
    ):
        assert name not in environment
    assert environment["CODEGRINDER_PODMAN"] == str(podman)
    assert environment["PATH"].split(os.pathsep, 1)[0] == str(fake_bin)
    assert environment["PREFLIGHT_LOG"] == str(tmp_path / "preflight.log")


@pytest.mark.parametrize("populated", [False, True], ids=["empty", "populated"])
def test_runtime_gate_nested_script_ignores_inherited_artifact_directory(
    tmp_path, monkeypatch, populated,
):
    secret = "secret-nested-gate-sentinel"
    marker = tmp_path / f"body-marker-{int(populated)}"
    source = (
        "from pathlib import Path\n"
        "import pytest\n"
        "pytestmark = pytest.mark.fixture_runtime\n"
        "\n"
        "def test_mini_case():\n"
        f"    Path({str(marker)!r}).write_text('body reached')\n"
        f"    print({secret!r})\n"
        "    assert True\n"
    )
    case_root = tmp_path / ("populated" if populated else "empty")
    case, podman, _uv = _make_case(case_root, source)
    parent_artifact = _private_dir(tmp_path, f"parent-artifacts-{int(populated)}")
    if populated:
        sentinel = parent_artifact / "prior.json"
        sentinel.write_text('{"sentinel":"prior evidence"}\n', encoding="utf-8")
        sentinel.chmod(0o600)
    parent_before = _directory_snapshot(parent_artifact)
    inherited_evidence = _private_dir(tmp_path, f"inherited-evidence-{int(populated)}")
    evidence_before = _directory_snapshot(inherited_evidence)
    monkeypatch.setenv("CODEGRINDER_CHECK_ARTIFACT_DIR", str(parent_artifact))
    monkeypatch.setenv(
        "CODEGRINDER_FIXTURE_RUNTIME_EVIDENCE", str(inherited_evidence),
    )
    monkeypatch.setenv("CODEGRINDER_FIXTURE_RUNTIME_TIMEOUT", "invalid")
    preflight_log = case / "preflight.log"
    environment = nested_gate_environment(
        case / "bin", podman, PREFLIGHT_LOG=str(preflight_log),
    )
    result = _run(case, environment)
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert marker.read_text(encoding="utf-8") == "body reached"
    assert preflight_log.exists()
    log = preflight_log.read_text(encoding="utf-8")
    for expected in ("--version", "info", "image exists", "image inspect"):
        assert expected in log, (expected, log)
    assert "PASS test_mini_case receipt=" in result.stdout, result.stdout
    assert secret not in result.stdout + result.stderr
    assert _directory_snapshot(parent_artifact) == parent_before
    assert _directory_snapshot(inherited_evidence) == evidence_before
    assert not (parent_artifact / "result.json").exists()
    if populated:
        assert (parent_artifact / "prior.json").read_text(
            encoding="utf-8",
        ) == '{"sentinel":"prior evidence"}\n'
    else:
        assert list(parent_artifact.iterdir()) == []
    evidence_line = next(
        line for line in result.stdout.splitlines()
        if line.startswith("EVIDENCE ")
    )
    evidence_path = Path(evidence_line.split(" ", 1)[1])
    assert evidence_path != parent_artifact
    assert not evidence_path.exists()


def test_runtime_gate_unsafe_inherited_artifact_directory_still_refuses(
    tmp_path,
):
    secret = "secret-nested-gate-sentinel"
    marker = tmp_path / "unsafe-body-marker"
    source = (
        "from pathlib import Path\n"
        "import pytest\n"
        "pytestmark = pytest.mark.fixture_runtime\n"
        "\n"
        "def test_mini_case():\n"
        f"    Path({str(marker)!r}).write_text('body reached')\n"
        f"    print({secret!r})\n"
        "    assert True\n"
    )
    case, podman, _uv = _make_case(tmp_path / "unsafe", source)
    parent_artifact = _private_dir(tmp_path, "unsafe-parent-artifacts")
    sentinel = parent_artifact / "prior.json"
    sentinel.write_text('{"sentinel":"prior evidence"}\n', encoding="utf-8")
    sentinel.chmod(0o600)
    parent_before = _directory_snapshot(parent_artifact)
    preflight_log = case / "preflight.log"
    environment = nested_gate_environment(
        case / "bin", podman, PREFLIGHT_LOG=str(preflight_log),
    )
    # Deliberately reintroduce unsafe inheritance of a populated parent.
    environment["CODEGRINDER_CHECK_ARTIFACT_DIR"] = str(parent_artifact)
    result = _run(case, environment)
    assert result.returncode != 0, (result.stdout, result.stderr)
    assert "FIXTURE GATE FAILED" in result.stderr
    assert "supplied check artifact directory must be empty" in result.stderr
    assert not preflight_log.exists()
    assert not marker.exists()
    assert _directory_snapshot(parent_artifact) == parent_before
    assert not (parent_artifact / "result.json").exists()
    assert secret not in result.stdout + result.stderr


def test_runtime_gate_supplied_artifact_pass_precedence_and_private_schema(tmp_path):
    source = (
        "import pytest\n"
        "pytestmark = pytest.mark.fixture_runtime\n"
        "def test_mini_case():\n"
        "    print('secret-runtime-sentinel')\n"
        "    assert True\n"
    )
    case, podman, _uv = _make_case(tmp_path, source)
    artifact = _private_dir(tmp_path, "artifacts")
    standalone = tmp_path / "standalone-parent" / "standalone"
    environment = _environment(
        case, podman, artifact=artifact, standalone=standalone,
    )
    result = _run(case, environment)
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert not standalone.exists()
    names = {item.name for item in artifact.iterdir()}
    assert names == {"case-01.json", "summary.json", "result.json"}
    for path in artifact.iterdir():
        _assert_private_single_link(path)
    oracle = check_artifacts.result(artifact, 0)
    assert oracle["status"] == "VALID"
    assert oracle["report"] == {
        "version": 1,
        "outcome": "PASS",
        "exit_code": 0,
        "reason_code": "ALL_REQUIRED_CASES_PASSED",
    }
    assert (artifact / "result.json").stat().st_size <= 16 * 1024
    receipt = json.loads((artifact / "case-01.json").read_text(encoding="utf-8"))
    assert receipt == {
        "case_id": "test_mini_case",
        "status": "pass",
        "duration_seconds": receipt["duration_seconds"],
    }
    retained = "\n".join(
        path.read_text(encoding="utf-8") for path in artifact.iterdir()
    )
    assert "secret-runtime-sentinel" not in retained
    assert "secret-runtime-sentinel" not in result.stdout + result.stderr
    assert "PASS test_mini_case" in result.stdout
    assert "EVIDENCE" in result.stdout


def test_runtime_gate_known_assertion_is_test_failure_without_secret_leak(tmp_path):
    source = (
        "import sys\n"
        "import pytest\n"
        "pytestmark = pytest.mark.fixture_runtime\n"
        "def test_mini_case():\n"
        "    secret = 'secret-runtime-sentinel'\n"
        "    print(secret)\n"
        "    sys.stderr.write(secret + '\\n')\n"
        "    assert secret == 'other-runtime-sentinel'\n"
    )
    case, podman, _uv = _make_case(tmp_path, source)
    artifact = _private_dir(tmp_path, "artifacts")
    result = _run(case, _environment(case, podman, artifact=artifact))
    assert result.returncode == 1, (result.stdout, result.stderr)
    oracle = check_artifacts.result(artifact, 1)
    assert oracle["status"] == "VALID"
    assert oracle["report"] == {
        "version": 1,
        "outcome": "TEST_FAILURE",
        "exit_code": 1,
        "reason_code": "REQUIRED_CASE_ASSERTION_FAILED",
    }
    receipt = json.loads((artifact / "case-01.json").read_text(encoding="utf-8"))
    assert receipt["status"] == "fail"
    assert receipt["diagnostic"]["status"] == "AVAILABLE"
    assert receipt["diagnostic"]["exception_type"] == "AssertionError"
    retained = "\n".join(
        path.read_text(encoding="utf-8") for path in artifact.iterdir()
    )
    assert "secret-runtime-sentinel" not in retained
    assert "secret-runtime-sentinel" not in result.stdout + result.stderr
    assert "FAIL test_mini_case" in result.stdout


def test_runtime_gate_r9_like_child_exit_is_unknown_with_child_evidence(tmp_path):
    case, podman, _uv = _make_case(tmp_path, "", child_state=(
        tmp_path / "runtime-gate" / "state", "OP-1",
    ))
    child_dir = case / "child-evidence"
    child_dir.mkdir(mode=0o700)
    child_dir.chmod(0o700)
    child_path = child_dir / "child.json"
    state = case / "state"
    source = f"""
import pytest
import fixture_child_diagnostics as child_diag
pytestmark = pytest.mark.fixture_runtime

def _inject_inner():
    secret = 'secret-runtime-child-sentinel'
    raise RuntimeError(secret)

def test_mini_case():
    try:
        _inject_inner()
    except RuntimeError as exc:
        child_diag.emit_child_diagnostic(
            {str(child_path)!r}, exc, state_dir={str(state)!r},
            operation_id='OP-1', child_exit_code=1,
            provider_stage='volume_create', provider_return_code=1,
        )
    error = AssertionError('secret-runtime-child-sentinel')
    error.runtime_child_exit_code = 1
    error.child_diagnostic_path = {str(child_path)!r}
    raise error
"""
    (case / "tests" / "test_fixture_runtime.py").write_text(
        textwrap.dedent(source), encoding="utf-8",
    )
    artifact = _private_dir(tmp_path, "artifacts")
    result = _run(case, _environment(case, podman, artifact=artifact))
    assert result.returncode == 1, (result.stdout, result.stderr)
    oracle = check_artifacts.result(artifact, 1)
    assert oracle["status"] == "VALID"
    assert oracle["report"] == {
        "version": 1,
        "outcome": "UNKNOWN",
        "exit_code": 1,
        "reason_code": "GATE_RESULT_UNCLASSIFIED",
    }
    receipt = json.loads((artifact / "case-01.json").read_text(encoding="utf-8"))
    diagnostic = receipt["diagnostic"]
    assert diagnostic["reason"] == "RUNTIME_CHILD_EXIT_1"
    child = diagnostic["child"]
    assert child["status"] == "AVAILABLE"
    assert child["child_exit_code"] == 1
    assert child["exception_type"] == "RuntimeError"
    assert child["operation_phase"] == "PROVISIONING"
    assert child["provider_stage"] == "volume_create"
    assert child["provider_return_code"] == 1
    assert child["location"] == "repository"
    assert child["file"] == "tests/test_fixture_runtime.py"
    assert child["frames"]
    assert child["chain"][0]["relation"] == "exception"
    retained = "\n".join(
        path.read_text(encoding="utf-8") for path in artifact.iterdir()
    )
    assert "secret-runtime-child-sentinel" not in retained
    assert "secret-runtime-child-sentinel" not in result.stdout + result.stderr
    assert "child_exit=1" in result.stdout
    assert "child_provider_stage=volume_create" in result.stdout
    assert "child_operation_phase=PROVISIONING" in result.stdout


@pytest.mark.parametrize("mode", ["absent", "malformed"])
def test_runtime_gate_child_exit_without_valid_evidence_is_unavailable(
    tmp_path, mode,
):
    case, podman, _uv = _make_case(tmp_path, "")
    artifact = _private_dir(tmp_path, "artifacts")
    malformed = case / "malformed-child.json"
    malformed.write_text("{not-json", encoding="utf-8")
    malformed.chmod(0o600)
    path_line = (
        "" if mode == "absent"
        else f"    error.child_diagnostic_path = {str(malformed)!r}\n"
    )
    source = (
        "import pytest\n"
        "pytestmark = pytest.mark.fixture_runtime\n"
        "def test_mini_case():\n"
        "    secret = 'secret-runtime-child-sentinel'\n"
        "    error = AssertionError(secret)\n"
        "    error.runtime_child_exit_code = 1\n"
        + path_line
        + "    raise error\n"
    )
    (case / "tests" / "test_fixture_runtime.py").write_text(source, encoding="utf-8")
    result = _run(case, _environment(case, podman, artifact=artifact))
    assert result.returncode == 1, (result.stdout, result.stderr)
    oracle = check_artifacts.result(artifact, 1)
    assert oracle["status"] == "VALID"
    assert oracle["report"] == {
        "version": 1,
        "outcome": "UNKNOWN",
        "exit_code": 1,
        "reason_code": "GATE_RESULT_UNCLASSIFIED",
    }
    receipt = json.loads((artifact / "case-01.json").read_text(encoding="utf-8"))
    assert receipt["diagnostic"]["reason"] == "RUNTIME_CHILD_EXIT_1"
    assert receipt["diagnostic"]["child"] == {"status": "DIAGNOSTIC_UNAVAILABLE"}
    assert "child=DIAGNOSTIC_UNAVAILABLE" in result.stdout
    assert "secret-runtime-child-sentinel" not in result.stdout + result.stderr
    retained = "\n".join(
        path.read_text(encoding="utf-8") for path in artifact.iterdir()
    )
    assert "secret-runtime-child-sentinel" not in retained


def test_runtime_gate_absent_variable_retains_standalone_private_evidence(tmp_path):
    source = (
        "import pytest\n"
        "pytestmark = pytest.mark.fixture_runtime\n"
        "def test_mini_case():\n"
        "    print('secret-runtime-sentinel')\n"
        "    assert True\n"
    )
    case, podman, _uv = _make_case(tmp_path, source)
    standalone = _private_dir(tmp_path, "standalone")
    result = _run(case, _environment(case, podman, standalone=standalone))
    assert result.returncode == 0, (result.stdout, result.stderr)
    names = {item.name for item in standalone.iterdir()}
    assert names == {"case-01.json", "summary.json"}
    assert "result.json" not in names
    assert "classification.json" not in names
    for path in standalone.iterdir():
        _assert_private_single_link(path)
    assert "secret-runtime-sentinel" not in result.stdout + result.stderr
    retained = "\n".join(
        path.read_text(encoding="utf-8") for path in standalone.iterdir()
    )
    assert "secret-runtime-sentinel" not in retained

    # With neither variable set, the transient evidence workspace is removed.
    transient_case, transient_podman, _ = _make_case(
        tmp_path / "transient", source,
    )
    transient = _run(transient_case, _environment(transient_case, transient_podman))
    assert transient.returncode == 0, (transient.stdout, transient.stderr)
    evidence_line = next(
        line for line in transient.stdout.splitlines() if line.startswith("EVIDENCE ")
    )
    evidence_path = Path(evidence_line.split(" ", 1)[1])
    assert not evidence_path.exists()
    assert not evidence_path.parent.exists()


@pytest.mark.parametrize("kind", [
    "empty", "missing", "symlink", "nonprivate", "nonempty", "relative",
    "unwritable",
])
def test_runtime_gate_invalid_supplied_directory_fails_closed(tmp_path, kind):
    if kind == "unwritable" and os.geteuid() == 0:
        pytest.skip("root ignores directory write permissions")
    source = (
        "import pytest\n"
        "pytestmark = pytest.mark.fixture_runtime\n"
        "def test_mini_case():\n"
        "    assert True\n"
    )
    case, podman, _uv = _make_case(tmp_path, source)
    standalone = _private_dir(tmp_path, "standalone")
    if kind == "empty":
        artifact_value = ""
    elif kind == "missing":
        artifact_value = str(tmp_path / "missing-artifacts")
    elif kind == "relative":
        artifact_value = "relative/artifacts"
    elif kind == "symlink":
        target = _private_dir(tmp_path, "target")
        link = tmp_path / "link-artifacts"
        link.symlink_to(target)
        artifact_value = str(link)
    elif kind == "nonprivate":
        directory = tmp_path / "nonprivate-artifacts"
        directory.mkdir()
        directory.chmod(0o755)
        artifact_value = str(directory)
    elif kind == "unwritable":
        directory = _private_dir(tmp_path, "unwritable")
        directory.chmod(0o500)
        artifact_value = str(directory)
    else:
        directory = _private_dir(tmp_path, "nonempty")
        (directory / "existing").write_text("occupied", encoding="utf-8")
        artifact_value = str(directory)
    environment = _environment(
        case, podman, standalone=standalone,
        CODEGRINDER_CHECK_ARTIFACT_DIR=artifact_value,
    )
    try:
        result = _run(case, environment)
        assert result.returncode != 0
        assert "supplied check artifact directory" in result.stderr
        assert check_artifacts.result(standalone, 1)["status"] == "ABSENT"
        if kind not in ("empty", "missing", "relative"):
            assert not (Path(artifact_value) / "result.json").exists()
        if kind == "nonempty":
            assert (Path(artifact_value) / "existing").read_text() == "occupied"
    finally:
        if kind == "unwritable":
            Path(artifact_value).chmod(0o700)


def test_runtime_gate_preserves_previous_attempt_evidence_on_refusal(tmp_path):
    source = (
        "import pytest\n"
        "pytestmark = pytest.mark.fixture_runtime\n"
        "def test_mini_case():\n"
        "    assert True\n"
    )
    case, podman, _uv = _make_case(tmp_path, source)
    artifact = _private_dir(tmp_path, "artifacts")
    first = _run(case, _environment(case, podman, artifact=artifact))
    assert first.returncode == 0, (first.stdout, first.stderr)
    before = {
        path.name: (path.read_bytes(), path.lstat().st_mode)
        for path in artifact.iterdir()
    }
    second = _run(case, _environment(case, podman, artifact=artifact))
    assert second.returncode != 0
    assert "supplied check artifact directory must be empty" in second.stderr
    after = {
        path.name: (path.read_bytes(), path.lstat().st_mode)
        for path in artifact.iterdir()
    }
    assert after == before
    assert check_artifacts.result(artifact, 0)["report"]["outcome"] == "PASS"


def test_runtime_gate_prerequisite_failure_and_timeout_report(tmp_path):
    source = (
        "import pytest\n"
        "pytestmark = pytest.mark.fixture_runtime\n"
        "def test_mini_case():\n"
        "    assert True\n"
    )
    case, podman, _uv = _make_case(tmp_path, source)
    artifact = _private_dir(tmp_path, "artifacts")
    environment = _environment(case, podman, artifact=artifact)
    environment["CODEGRINDER_PODMAN"] = str(tmp_path / "missing-podman")
    prerequisite = _run(case, environment)
    assert prerequisite.returncode == 1, (prerequisite.stdout, prerequisite.stderr)
    assert "podman is not installed" in prerequisite.stderr
    assert sorted(path.name for path in artifact.iterdir()) == ["result.json"]
    oracle = check_artifacts.result(artifact, 1)
    assert oracle["status"] == "VALID"
    assert oracle["report"] == {
        "version": 1,
        "outcome": "ENVIRONMENT_FAILURE",
        "exit_code": 1,
        "reason_code": "GATE_PREREQUISITE_FAILED",
    }

    timeout_artifact = _private_dir(tmp_path, "timeout-artifacts")
    timeout_case, timeout_podman, _ = _make_case(tmp_path / "timeout", source)
    timeout_env = _environment(
        timeout_case, timeout_podman, artifact=timeout_artifact,
        RUNTIME_GATE_UV_EXIT="124",
    )
    timeout = _run(timeout_case, timeout_env)
    assert timeout.returncode == 124, (timeout.stdout, timeout.stderr)
    oracle = check_artifacts.result(timeout_artifact, 124)
    assert oracle["status"] == "VALID"
    assert oracle["report"] == {
        "version": 1,
        "outcome": "ENVIRONMENT_FAILURE",
        "exit_code": 124,
        "reason_code": "GATE_TIMEOUT",
    }


def _assert_final_result(
    directory: Path, *, outcome: str, reason_code: str, exit_code: int,
) -> dict[str, object]:
    path = directory / "result.json"
    _assert_private_single_link(path)
    info = path.lstat()
    assert info.st_mode & 0o777 == 0o600
    assert info.st_size <= 16 * 1024
    body = json.loads(path.read_text(encoding="utf-8"))
    assert set(body) == {"version", "outcome", "exit_code", "reason_code"}
    assert body == {
        "version": 1,
        "outcome": outcome,
        "exit_code": exit_code,
        "reason_code": reason_code,
    }
    oracle = check_artifacts.result(directory, exit_code)
    assert oracle["status"] == "VALID"
    assert oracle["report"] == body
    return body


def _marker_source(
    pytest_marker: Path, body_marker: Path, secret: str,
) -> str:
    return (
        "from pathlib import Path\n"
        "import pytest\n"
        "pytestmark = pytest.mark.fixture_runtime\n"
        f"Path({str(pytest_marker)!r}).write_text('pytest entered', encoding='utf-8')\n"
        "def test_mini_case():\n"
        f"    Path({str(body_marker)!r}).write_text('body reached', encoding='utf-8')\n"
        f"    print({secret!r})\n"
        "    assert True\n"
    )


@pytest.mark.parametrize(("timeout_value", "message"), [
    ("0", "gate timeout must be a positive integer"),
    ("abc", "gate timeout must be a positive integer"),
    ("7101", "gate timeout must be at most 7100 seconds"),
    ("7200", "gate timeout must be at most 7100 seconds"),
    ("9" * 80, "gate timeout must be at most 7100 seconds"),
])
def test_runtime_gate_invalid_timeout_reports_prerequisite_before_preflight(
    tmp_path, timeout_value, message,
):
    secret = "secret-runtime-timeout-sentinel"
    pytest_marker = tmp_path / "pytest-entered"
    body_marker = tmp_path / "body-reached"
    case, podman, _uv = _make_case(
        tmp_path / "case",
        _marker_source(pytest_marker, body_marker, secret),
    )
    artifact = _private_dir(tmp_path, "artifacts")
    environment = _environment(
        case, podman, artifact=artifact,
        PREFLIGHT_LOG=str(case / "preflight.log"),
        RUNTIME_GATE_UV_LOG=str(case / "uv.log"),
        CODEGRINDER_FIXTURE_RUNTIME_TIMEOUT=timeout_value,
    )
    result = _run(case, environment)
    assert result.returncode == 1, (result.stdout, result.stderr)
    assert message in result.stderr
    assert not (case / "preflight.log").exists()
    assert not (case / "uv.log").exists()
    assert not pytest_marker.exists()
    assert not body_marker.exists()
    assert sorted(item.name for item in artifact.iterdir()) == ["result.json"]
    _assert_final_result(
        artifact, outcome="ENVIRONMENT_FAILURE",
        reason_code="GATE_PREREQUISITE_FAILED", exit_code=1,
    )
    retained = (artifact / "result.json").read_text(encoding="utf-8")
    assert secret not in result.stdout + result.stderr + retained


@pytest.mark.parametrize(("timeout_value", "outcome", "reason_code", "exit_code"), [
    (None, "PASS", "ALL_REQUIRED_CASES_PASSED", 0),
    ("7100", "PASS", "ALL_REQUIRED_CASES_PASSED", 0),
    ("1", "ENVIRONMENT_FAILURE", "GATE_PREREQUISITE_FAILED", 1),
])
def test_runtime_gate_timeout_boundaries_accept_supported_values(
    tmp_path, timeout_value, outcome, reason_code, exit_code,
):
    secret = "secret-runtime-boundary-sentinel"
    pytest_marker = tmp_path / "pytest-entered"
    body_marker = tmp_path / "body-reached"
    case, podman, _uv = _make_case(
        tmp_path / "case",
        _marker_source(pytest_marker, body_marker, secret),
    )
    artifact = _private_dir(tmp_path, "artifacts")
    environment = _environment(
        case, podman, artifact=artifact,
        PREFLIGHT_LOG=str(case / "preflight.log"),
        RUNTIME_GATE_UV_LOG=str(case / "uv.log"),
    )
    environment.pop("CODEGRINDER_FIXTURE_RUNTIME_TIMEOUT", None)
    if timeout_value is not None:
        environment["CODEGRINDER_FIXTURE_RUNTIME_TIMEOUT"] = timeout_value
    result = _run(case, environment)
    assert result.returncode == exit_code, (result.stdout, result.stderr)
    assert "gate timeout must" not in result.stderr
    _assert_final_result(
        artifact, outcome=outcome, reason_code=reason_code, exit_code=exit_code,
    )
    if outcome == "PASS":
        assert pytest_marker.exists()
        assert body_marker.exists()
        assert {
            item.name for item in artifact.iterdir()
        } == {"case-01.json", "summary.json", "result.json"}
    else:
        assert not pytest_marker.exists()
        assert not body_marker.exists()
        assert sorted(item.name for item in artifact.iterdir()) == ["result.json"]
    retained = "\n".join(
        path.read_text(encoding="utf-8") for path in artifact.iterdir()
    )
    assert secret not in result.stdout + result.stderr + retained


def test_runtime_gate_reserve_exhaustion_is_prerequisite_without_pytest_or_reporter(
    tmp_path,
):
    secret = "secret-runtime-reserve-sentinel"
    pytest_marker = tmp_path / "pytest-entered"
    body_marker = tmp_path / "body-reached"
    case, podman, _uv = _make_case(
        tmp_path / "case",
        _marker_source(pytest_marker, body_marker, secret),
    )
    artifact = _private_dir(tmp_path, "artifacts")
    environment = _environment(
        case, podman, artifact=artifact,
        PREFLIGHT_LOG=str(case / "preflight.log"),
        RUNTIME_GATE_UV_LOG=str(case / "uv.log"),
        CODEGRINDER_FIXTURE_RUNTIME_TIMEOUT="90",
    )
    result = _run(case, environment)
    assert result.returncode == 1, (result.stdout, result.stderr)
    assert "gate timeout must" not in result.stderr
    preflight = (case / "preflight.log").read_text(encoding="utf-8")
    assert "--version" in preflight
    assert not pytest_marker.exists()
    assert not body_marker.exists()
    assert not (case / "uv.log").exists()
    assert sorted(item.name for item in artifact.iterdir()) == ["result.json"]
    _assert_final_result(
        artifact, outcome="ENVIRONMENT_FAILURE",
        reason_code="GATE_PREREQUISITE_FAILED", exit_code=1,
    )
    retained = (artifact / "result.json").read_text(encoding="utf-8")
    assert secret not in result.stdout + result.stderr + retained


@pytest.mark.parametrize(("status", "reason_code"), [
    (124, "GATE_TIMEOUT"),
    (125, "GATE_PROCESS_FAILURE"),
    (126, "GATE_PROCESS_FAILURE"),
    (127, "GATE_PROCESS_FAILURE"),
    (143, "GATE_SIGNALED"),
])
def test_runtime_gate_launched_process_status_is_environment_failure(
    tmp_path, status, reason_code,
):
    source = (
        "import pytest\n"
        "pytestmark = pytest.mark.fixture_runtime\n"
        "def test_mini_case():\n"
        "    assert True\n"
    )
    case, podman, _uv = _make_case(tmp_path, source)
    artifact = _private_dir(tmp_path, "artifacts")
    environment = _environment(
        case, podman, artifact=artifact,
        RUNTIME_GATE_UV_EXIT=str(status),
    )
    result = _run(case, environment)
    assert result.returncode == status, (result.stdout, result.stderr)
    _assert_final_result(
        artifact, outcome="ENVIRONMENT_FAILURE",
        reason_code=reason_code, exit_code=status,
    )
    assert "PASS test_mini_case" not in result.stdout
    for path in artifact.iterdir():
        if path.name.startswith("case-"):
            receipt = json.loads(path.read_text(encoding="utf-8"))
            assert receipt["status"] != "pass"


@pytest.mark.parametrize("kind", ["populated", "invalid-timeout"])
def test_runtime_gate_directory_validation_precedes_invalid_timeout(tmp_path, kind):
    secret = "secret-runtime-evidence-sentinel"
    pytest_marker = tmp_path / "pytest-entered"
    body_marker = tmp_path / "body-reached"
    case, podman, _uv = _make_case(
        tmp_path / "case",
        _marker_source(pytest_marker, body_marker, secret),
    )
    sentinel_dir = _private_dir(tmp_path, "supplied")
    if kind == "populated":
        sentinel = sentinel_dir / "prior.json"
        sentinel.write_text('{"sentinel":"prior evidence"}\n', encoding="utf-8")
        sentinel.chmod(0o600)
        artifact_value = str(sentinel_dir)
        expected = "supplied check artifact directory must be empty"
    else:
        artifact_value = "relative/artifacts"
        expected = "the supplied check artifact directory must be a nonempty absolute path"
    before = _directory_snapshot(sentinel_dir)
    standalone = tmp_path / "standalone-parent" / "standalone"
    environment = _environment(
        case, podman, standalone=standalone,
        PREFLIGHT_LOG=str(case / "preflight.log"),
        CODEGRINDER_CHECK_ARTIFACT_DIR=artifact_value,
        CODEGRINDER_FIXTURE_RUNTIME_TIMEOUT="invalid",
    )
    result = _run(case, environment)
    assert result.returncode != 0, (result.stdout, result.stderr)
    assert expected in result.stderr
    assert "gate timeout must" not in result.stderr
    assert _directory_snapshot(sentinel_dir) == before
    assert not (sentinel_dir / "result.json").exists()
    assert not standalone.exists()
    assert not (case / "preflight.log").exists()
    assert not pytest_marker.exists()
    assert not body_marker.exists()
    assert secret not in result.stdout + result.stderr


def test_runtime_gate_report_write_failure_and_cleanup_failure(tmp_path):
    source = (
        "import pytest\n"
        "pytestmark = pytest.mark.fixture_runtime\n"
        "def test_mini_case():\n"
        "    assert True\n"
    )
    case, podman, _uv = _make_case(tmp_path, source)
    artifact = _private_dir(tmp_path, "artifacts")
    real_python = shutil.which("python3")
    assert real_python
    wrapper = case / "bin" / "python3"
    wrapper.write_text(
        "#!/usr/bin/env bash\n"
        f"{real_python!r} \"$@\"\n"
        "status=$?\n"
        "if [[ \"$*\" == *fixture_e2e_report.py* && \"$*\" != *classification-read* && \"$*\" != *final-result* ]]; then\n"
        f"  chmod 500 {str(artifact)!r}\n"
        "fi\n"
        "exit $status\n",
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    try:
        result = _run(case, _environment(case, podman, artifact=artifact))
        assert result.returncode != 0, (result.stdout, result.stderr)
        assert "check result report could not be written" in result.stderr
        assert not (artifact / "result.json").exists()
        assert check_artifacts.result(artifact, 0)["status"] == "ABSENT"
    finally:
        artifact.chmod(0o700)

    cleanup_case, cleanup_podman, _ = _make_case(tmp_path / "cleanup", source)
    cleanup_artifact = _private_dir(tmp_path, "cleanup-artifacts")
    real_timeout = shutil.which("timeout")
    assert real_timeout
    timeout_log = tmp_path / "cleanup-timeout.log"
    timeout_wrapper = cleanup_case / "bin" / "timeout"
    timeout_wrapper.write_text(
        "#!/usr/bin/env bash\n"
        "if [[ \"$*\" == *' rm -rf -- '* ]]; then\n"
        f"  printf '%s\\n' \"$*\" >> {str(timeout_log)!r}\n"
        f"  {real_timeout} \"$@\"\n"
        "  exit 1\n"
        "fi\n"
        f"exec {real_timeout} \"$@\"\n",
        encoding="utf-8",
    )
    timeout_wrapper.chmod(0o755)
    cleanup_result = _run(
        cleanup_case,
        _environment(cleanup_case, cleanup_podman, artifact=cleanup_artifact),
    )
    assert cleanup_result.returncode == 1, (
        cleanup_result.stdout, cleanup_result.stderr,
    )
    assert "transient evidence cleanup failed" in cleanup_result.stderr
    assert timeout_log.exists()
    oracle = check_artifacts.result(cleanup_artifact, 1)
    assert oracle["status"] == "VALID"
    assert oracle["report"] == {
        "version": 1,
        "outcome": "ENVIRONMENT_FAILURE",
        "exit_code": 1,
        "reason_code": "GATE_CLEANUP_FAILED",
    }

REAL_RUNTIME_CASE_IDS = (
    "test_r1_gate_preflight_rejects_unavailable_runtime_or_image",
    "test_r2_two_instances_and_port_collision",
    "test_r3_health_succeeds_but_wrong_s3_credentials_fail",
    "test_r4_independent_s3_credentials_and_secret_free_records",
    "test_r5_normal_cleanup_and_injected_failures",
    "test_r6_external_borrowing_and_occupied_namespace",
    "test_r7_bounded_timeout_and_cleanup_evidence",
    "test_r8_crash_windows_recover_or_retain_owned_resources",
    "test_r9_handle_readiness_workload_and_partial_cleanup",
    "test_r10_foreign_and_tampered_evidence_never_deletes",
    "test_r11_external_interruption_never_reprobes_or_reuses_namespace",
    "test_r12_gate_rejects_missing_skip_xfail_failure",
    "test_r13_native_coding_child_qualification_and_cleanup",
    "test_r14_unlabelled_podman_audit_and_control",
)


def test_runtime_gate_registers_all_14_mandatory_real_case_ids():
    script = SCRIPT.read_text(encoding="utf-8")
    registered = script.split("required_tests=(", 1)[1].split(")", 1)[0]
    assert len(REAL_RUNTIME_CASE_IDS) == 14
    for case_id in REAL_RUNTIME_CASE_IDS:
        assert f'"tests/test_fixture_runtime.py::{case_id}"' in registered
    assert registered.count('"tests/test_fixture_runtime.py::') == 14


@pytest.mark.parametrize("kind", [
    "missing", "duplicate", "skipped", "xfailed", "failed", "unexecuted",
])
def test_runtime_gate_nonpassing_mandatory_ids_never_pass(tmp_path, kind):
    secret = "secret-nonpassing-mandatory-sentinel"
    if kind == "missing":
        source = (
            "import pytest\n"
            "pytestmark = pytest.mark.fixture_runtime\n"
            "def test_other_case():\n"
            "    assert True\n"
        )
        required: str | tuple[str, ...] = ("test_mini_case", "test_other_case")
    elif kind == "duplicate":
        source = (
            "import pytest\n"
            "pytestmark = pytest.mark.fixture_runtime\n"
            "def test_mini_case():\n"
            "    assert True\n"
        )
        required = ("test_mini_case", "test_mini_case")
    elif kind == "skipped":
        source = (
            "import pytest\n"
            "pytestmark = pytest.mark.fixture_runtime\n"
            "def test_mini_case():\n"
            f"    pytest.skip({secret!r})\n"
        )
        required = "test_mini_case"
    elif kind == "xfailed":
        source = (
            "import pytest\n"
            "pytestmark = pytest.mark.fixture_runtime\n"
            "@pytest.mark.xfail(reason='synthetic xfail')\n"
            "def test_mini_case():\n"
            f"    assert {secret!r} == 'other'\n"
        )
        required = "test_mini_case"
    elif kind == "failed":
        source = (
            "import pytest\n"
            "pytestmark = pytest.mark.fixture_runtime\n"
            "def test_mini_case():\n"
            f"    assert {secret!r} == 'other'\n"
        )
        required = "test_mini_case"
    else:
        source = (
            "def test_mini_case():\n"
            "    assert True\n"
        )
        required = "test_mini_case"
    case, podman, _uv = _make_case(
        tmp_path / kind, source, required=required,
    )
    artifact = _private_dir(tmp_path, "artifacts")
    result = _run(case, _environment(case, podman, artifact=artifact))
    assert result.returncode != 0, (result.stdout, result.stderr)
    oracle = check_artifacts.result(artifact, result.returncode)
    assert oracle["status"] == "VALID"
    assert oracle["report"]["outcome"] != "PASS"
    assert oracle["report"]["exit_code"] == result.returncode
    _assert_final_result(
        artifact,
        outcome=oracle["report"]["outcome"],
        reason_code=oracle["report"]["reason_code"],
        exit_code=result.returncode,
    )
    assert "PASS test_mini_case" not in result.stdout
    retained = "\n".join(
        path.read_text(encoding="utf-8") for path in artifact.iterdir()
    )
    assert secret not in result.stdout + result.stderr + retained


@pytest.mark.parametrize((
    "cause_code", "outcome", "reason_code",
), [
    ("COMMAND_LAUNCH", "ENVIRONMENT_FAILURE", "GATE_PROCESS_FAILURE"),
    ("COMMAND_TIMEOUT", "ENVIRONMENT_FAILURE", "GATE_TIMEOUT"),
    ("COMMAND_SIGNALED", "ENVIRONMENT_FAILURE", "GATE_SIGNALED"),
    ("COMMAND_NONZERO", "UNKNOWN", "GATE_RESULT_UNCLASSIFIED"),
    ("MALFORMED_OUTPUT", "UNKNOWN", "GATE_RESULT_UNCLASSIFIED"),
    ("CONSUMER_PRESENT", "UNKNOWN", "GATE_RESULT_UNCLASSIFIED"),
    ("UNRESOLVED", "UNKNOWN", "GATE_RESULT_UNCLASSIFIED"),
])
def test_runtime_gate_teardown_evidence_receipt_and_classification(
    tmp_path, cause_code, outcome, reason_code,
):
    secret = "secret-gate-teardown-sentinel"
    source = (
        "import pytest\n"
        "class TeardownError(RuntimeError):\n"
        "    def __init__(self, message, evidence):\n"
        "        super().__init__(message)\n"
        "        self.teardown_evidence = evidence\n"
        "pytestmark = pytest.mark.fixture_runtime\n"
        "def test_mini_case():\n"
        f"    print({secret!r})\n"
        "    raise TeardownError(\n"
        f"        'network consumer failed {secret}',\n"
        f"        ('CONSUMER_QUERY', 'network', {cause_code!r}),\n"
        "    )\n"
    )
    case, podman, _uv = _make_case(tmp_path / cause_code, source)
    artifact = _private_dir(tmp_path, "artifacts")
    result = _run(case, _environment(case, podman, artifact=artifact))
    assert result.returncode == 1, (result.stdout, result.stderr)
    oracle = check_artifacts.result(artifact, 1)
    assert oracle["status"] == "VALID"
    assert oracle["report"] == {
        "version": 1,
        "outcome": outcome,
        "exit_code": 1,
        "reason_code": reason_code,
    }
    _assert_final_result(
        artifact, outcome=outcome, reason_code=reason_code, exit_code=1,
    )
    receipt = json.loads((artifact / "case-01.json").read_text(encoding="utf-8"))
    assert receipt["diagnostic"]["teardown"] == {
        "context": "CONSUMER_QUERY",
        "resource_kind": "network",
        "cause_code": cause_code,
    }
    assert f"teardown=CONSUMER_QUERY,network,{cause_code}" in result.stdout
    retained = "\n".join(
        path.read_text(encoding="utf-8") for path in artifact.iterdir()
    )
    assert secret not in result.stdout + result.stderr + retained


@pytest.mark.parametrize("kind", [
    "missing", "duplicate", "skipped", "xfailed", "failed", "unexecuted",
])
def test_runtime_gate_r14_nonpassing_never_passes_and_redacts(tmp_path, kind):
    r14 = "test_r14_unlabelled_podman_audit_and_control"
    secret = "secret-r14-gate-sentinel"
    if kind == "missing":
        source = (
            "import pytest\npytestmark = pytest.mark.fixture_runtime\n"
            "def test_other():\n    assert True\n"
        )
        required: str | tuple[str, ...] = (r14, "test_other")
    elif kind == "duplicate":
        source = (
            "import pytest\npytestmark = pytest.mark.fixture_runtime\n"
            f"def {r14}():\n    assert True\n"
        )
        required = (r14, r14)
    elif kind == "skipped":
        source = (
            "import pytest\npytestmark = pytest.mark.fixture_runtime\n"
            f"def {r14}():\n    pytest.skip({secret!r})\n"
        )
        required = r14
    elif kind == "xfailed":
        source = (
            "import pytest\npytestmark = pytest.mark.fixture_runtime\n"
            f"@pytest.mark.xfail(reason={secret!r})\n"
            f"def {r14}():\n    assert False\n"
        )
        required = r14
    elif kind == "failed":
        source = (
            "import pytest\npytestmark = pytest.mark.fixture_runtime\n"
            f"def {r14}():\n    assert {secret!r} == 'other'\n"
        )
        required = r14
    else:
        source = f"def {r14}():\n    assert True\n"
        required = r14
    case, podman, _uv = _make_case(tmp_path / kind, source, required=required)
    artifact = _private_dir(tmp_path, "artifacts")
    result = _run(case, _environment(case, podman, artifact=artifact))
    assert result.returncode != 0, (result.stdout, result.stderr)
    oracle = check_artifacts.result(artifact, result.returncode)
    assert oracle["status"] == "VALID"
    assert oracle["report"]["outcome"] != "PASS"
    _assert_final_result(
        artifact,
        outcome=oracle["report"]["outcome"],
        reason_code=oracle["report"]["reason_code"],
        exit_code=result.returncode,
    )
    retained = "\n".join(
        path.read_text(encoding="utf-8") for path in artifact.iterdir()
    )
    assert secret not in result.stdout + result.stderr + retained


@pytest.mark.parametrize((
    "kind", "outcome", "reason_code",
), [
    ("prerequisite", "ENVIRONMENT_FAILURE", "GATE_PREREQUISITE_FAILED"),
    ("target-assertion", "TEST_FAILURE", "REQUIRED_CASE_ASSERTION_FAILED"),
    ("unknown-query", "UNKNOWN", "GATE_RESULT_UNCLASSIFIED"),
])
def test_runtime_gate_r14_context_classification_and_redaction(
    tmp_path, kind, outcome, reason_code,
):
    r14 = "test_r14_unlabelled_podman_audit_and_control"
    secret = "secret-r14-context-gate-sentinel"
    context = {
        "stage": "BASELINE",
        "runtime": "PARTIAL",
        "coverage": "PARTIAL",
        "phase": None,
        "phase_status": None,
        "reason_code": "LINUX_RELATIONSHIPS_INCOMPLETE",
        "target_code": "INCONCLUSIVE_OBSERVATION",
        "omissions": [{
            "reason_code": "LINUX_RELATIONSHIPS_INCOMPLETE", "count": 1,
        }],
        "extra": secret,
    }
    if kind == "prerequisite":
        context.update(
            stage="BASELINE", runtime="TRUNCATED", coverage="PARTIAL",
            phase="containers", phase_status="TRUNCATED",
            reason_code="COMMAND_TIMEOUT",
            target_code="PREREQUISITE_FAILED",
            omissions=[{"reason_code": "COMMAND_TIMEOUT", "count": 1}],
        )
        raise_source = (
            "    error = FixtureLifecycleError('FIXTURE_PROVIDER_UNAVAILABLE')\n"
        )
    elif kind == "target-assertion":
        context.update(
            stage="FINAL", runtime="AVAILABLE", coverage="COMPLETE",
            phase=None, phase_status=None,
            reason_code=None, target_code="PROCESS_LINK_MISMATCH",
            omissions=[],
        )
        raise_source = f"    error = AssertionError({secret!r})\n"
    else:
        context.update(
            stage="BASELINE", runtime="FAILED", coverage="PARTIAL",
            phase="containers", phase_status="FAILED",
            reason_code="MALFORMED_OUTPUT",
            target_code="INCONCLUSIVE_OBSERVATION",
            omissions=[{"reason_code": "MALFORMED_OUTPUT", "count": 1}],
        )
        raise_source = f"    error = RuntimeError({secret!r})\n"
    source = (
        "import pytest\n"
        "class FixtureLifecycleError(RuntimeError):\n"
        "    def __init__(self, code):\n"
        "        super().__init__(code)\n"
        "        self.code = code\n"
        "pytestmark = pytest.mark.fixture_runtime\n"
        f"def {r14}():\n"
        f"    print({secret!r})\n"
        + raise_source
        + f"    error.r14_context = {context!r}\n"
        "    raise error\n"
    )
    case, podman, _uv = _make_case(tmp_path / kind, source, required=r14)
    artifact = _private_dir(tmp_path, "artifacts")
    result = _run(case, _environment(case, podman, artifact=artifact))
    assert result.returncode == 1, (result.stdout, result.stderr)
    oracle = check_artifacts.result(artifact, 1)
    assert oracle["status"] == "VALID"
    assert oracle["report"] == {
        "version": 1,
        "outcome": outcome,
        "exit_code": 1,
        "reason_code": reason_code,
    }
    _assert_final_result(
        artifact, outcome=outcome, reason_code=reason_code, exit_code=1,
    )
    receipt = json.loads((artifact / "case-01.json").read_text(encoding="utf-8"))
    saved = receipt["diagnostic"]["r14_context"]
    assert set(saved) == {
        "stage", "runtime", "coverage", "phase", "phase_status",
        "reason_code", "target_code", "omissions",
    }
    assert saved["stage"] == context["stage"]
    assert saved["runtime"] == context["runtime"]
    assert saved["coverage"] == context["coverage"]
    assert saved["phase"] == context["phase"]
    assert saved["phase_status"] == context["phase_status"]
    assert saved["reason_code"] == context["reason_code"]
    assert saved["target_code"] == context["target_code"]
    assert saved["omissions"] == context["omissions"]
    assert "r14=stage=" + context["stage"] in result.stdout
    retained = "\n".join(
        path.read_text(encoding="utf-8") for path in artifact.iterdir()
    )
    assert secret not in result.stdout + result.stderr + retained


@pytest.mark.parametrize((
    "kind", "context", "cause_code", "outcome", "reason_code",
), [
    (
        "proof-refusal", "PROOF", "UNPROVED_RESOURCE_PRESENT",
        "UNKNOWN", "GATE_RESULT_UNCLASSIFIED",
    ),
    (
        "proof-launch", "COMMAND", "COMMAND_LAUNCH",
        "ENVIRONMENT_FAILURE", "GATE_PROCESS_FAILURE",
    ),
    (
        "proof-timeout", "COMMAND", "COMMAND_TIMEOUT",
        "ENVIRONMENT_FAILURE", "GATE_TIMEOUT",
    ),
    (
        "proof-signal", "COMMAND", "COMMAND_SIGNALED",
        "ENVIRONMENT_FAILURE", "GATE_SIGNALED",
    ),
    (
        "proof-nonzero", "COMMAND", "COMMAND_NONZERO",
        "UNKNOWN", "GATE_RESULT_UNCLASSIFIED",
    ),
    (
        "masked-assertion", "PROOF", "UNPROVED_RESOURCE_PRESENT",
        "UNKNOWN", "GATE_RESULT_UNCLASSIFIED",
    ),
])
def test_runtime_gate_r14_aggregate_cleanup_receipt_and_classification(
    tmp_path, kind, context, cause_code, outcome, reason_code,
):
    r14 = "test_r14_unlabelled_podman_audit_and_control"
    secret = "secret-r14-aggregate-gate-sentinel"
    failure_kind = "ASSERTION" if kind == "masked-assertion" else "PREREQUISITE"
    stage = "INJECTED_FAILURE" if kind == "masked-assertion" else "SERVICE_SETUP"
    aggregate = {
        "preceding": {
            "stage": stage,
            "failure_kind": failure_kind,
            "code": "FIXTURE_PROVIDER_UNAVAILABLE",
        },
        "cleanup_failures": [{
            "harness": "SERVICE",
            "context": context,
            "resource_kind": "container",
            "cause_code": cause_code,
        }],
        "extra": secret,
    }
    source = (
        "import pytest\n"
        "class TeardownError(RuntimeError):\n"
        "    def __init__(self, message, evidence):\n"
        "        super().__init__(message)\n"
        "        self.teardown_evidence = evidence\n"
        "pytestmark = pytest.mark.fixture_runtime\n"
        f"def {r14}():\n"
        f"    print({secret!r})\n"
        "    error = TeardownError(\n"
        f"        {secret!r},\n"
        f"        ({context!r}, 'container', {cause_code!r}),\n"
        "    )\n"
        f"    error.r14_failure_aggregate = {aggregate!r}\n"
        "    raise error\n"
    )
    case, podman, _uv = _make_case(tmp_path / kind, source, required=r14)
    artifact = _private_dir(tmp_path, "artifacts")
    result = _run(case, _environment(case, podman, artifact=artifact))
    assert result.returncode == 1, (result.stdout, result.stderr)
    oracle = check_artifacts.result(artifact, 1)
    assert oracle["status"] == "VALID"
    assert oracle["report"] == {
        "version": 1,
        "outcome": outcome,
        "exit_code": 1,
        "reason_code": reason_code,
    }
    _assert_final_result(
        artifact, outcome=outcome, reason_code=reason_code, exit_code=1,
    )
    receipt = json.loads((artifact / "case-01.json").read_text(encoding="utf-8"))
    diagnostic = receipt["diagnostic"]
    assert diagnostic["teardown"] == {
        "context": context,
        "resource_kind": "container",
        "cause_code": cause_code,
    }
    assert diagnostic["r14_aggregate"] == {
        "preceding": {
            "stage": stage,
            "failure_kind": failure_kind,
            "code": "FIXTURE_PROVIDER_UNAVAILABLE",
        },
        "cleanup_failures": [{
            "harness": "SERVICE",
            "context": context,
            "resource_kind": "container",
            "cause_code": cause_code,
        }],
    }
    assert f"teardown={context},container,{cause_code}" in result.stdout
    assert (
        f"r14_aggregate=preceding={stage}/{failure_kind}/"
        "FIXTURE_PROVIDER_UNAVAILABLE,"
        f"cleanup=SERVICE:{context}/container/{cause_code}"
    ) in result.stdout
    retained = "\n".join(
        path.read_text(encoding="utf-8") for path in artifact.iterdir()
    )
    assert secret not in result.stdout + result.stderr + retained


def test_runtime_gate_r14_body_assertion_is_test_failure_without_masking(
    tmp_path,
):
    r14 = "test_r14_unlabelled_podman_audit_and_control"
    secret = "secret-r14-body-assertion-sentinel"
    source = (
        "import pytest\n"
        "pytestmark = pytest.mark.fixture_runtime\n"
        f"def {r14}():\n"
        f"    print({secret!r})\n"
        f"    assert {secret!r} == 'other'\n"
    )
    case, podman, _uv = _make_case(tmp_path / "body-assertion", source, required=r14)
    artifact = _private_dir(tmp_path, "artifacts")
    result = _run(case, _environment(case, podman, artifact=artifact))
    assert result.returncode == 1, (result.stdout, result.stderr)
    oracle = check_artifacts.result(artifact, 1)
    assert oracle["status"] == "VALID"
    assert oracle["report"] == {
        "version": 1,
        "outcome": "TEST_FAILURE",
        "exit_code": 1,
        "reason_code": "REQUIRED_CASE_ASSERTION_FAILED",
    }
    _assert_final_result(
        artifact,
        outcome="TEST_FAILURE",
        reason_code="REQUIRED_CASE_ASSERTION_FAILED",
        exit_code=1,
    )
    receipt = json.loads((artifact / "case-01.json").read_text(encoding="utf-8"))
    assert receipt["diagnostic"].get("r14_aggregate") is None
    retained = "\n".join(
        path.read_text(encoding="utf-8") for path in artifact.iterdir()
    )
    assert secret not in result.stdout + result.stderr + retained


def test_runtime_gate_r14_passes_only_when_every_required_case_passes(
    tmp_path,
):
    r14 = "test_r14_unlabelled_podman_audit_and_control"
    source = (
        "import pytest\n"
        "pytestmark = pytest.mark.fixture_runtime\n"
        f"def {r14}():\n"
        "    assert True\n"
    )
    case, podman, _uv = _make_case(tmp_path / "pass", source, required=r14)
    artifact = _private_dir(tmp_path, "artifacts")
    result = _run(case, _environment(case, podman, artifact=artifact))
    assert result.returncode == 0, (result.stdout, result.stderr)
    oracle = check_artifacts.result(artifact, 0)
    assert oracle["status"] == "VALID"
    assert oracle["report"] == {
        "version": 1,
        "outcome": "PASS",
        "exit_code": 0,
        "reason_code": "ALL_REQUIRED_CASES_PASSED",
    }
    _assert_final_result(
        artifact,
        outcome="PASS",
        reason_code="ALL_REQUIRED_CASES_PASSED",
        exit_code=0,
    )


def test_runtime_gate_r14_hostile_aggregate_normalizes_and_redacts(tmp_path):
    r14 = "test_r14_unlabelled_podman_audit_and_control"
    secret = "secret-r14-hostile-aggregate-gate"
    source = (
        "import pytest\n"
        "pytestmark = pytest.mark.fixture_runtime\n"
        f"def {r14}():\n"
        f"    print({secret!r})\n"
        f"    error = AssertionError({secret!r})\n"
        "    error.r14_failure_aggregate = {\n"
        f"        'preceding': {{'stage': {secret!r}, 'failure_kind': {secret!r},\n"
        f"                      'code': {secret!r}, 'extra': {secret!r}}},\n"
        f"        'cleanup_failures': [{{'harness': {secret!r},\n"
        f"                              'context': {secret!r},\n"
        f"                              'resource_kind': {secret!r},\n"
        f"                              'cause_code': {secret!r}, 'extra': {secret!r}}}],\n"
        f"        'extra': {secret!r},\n"
        "    }\n"
        "    raise error\n"
    )
    case, podman, _uv = _make_case(
        tmp_path / "hostile-aggregate", source, required=r14,
    )
    artifact = _private_dir(tmp_path, "artifacts")
    result = _run(case, _environment(case, podman, artifact=artifact))
    assert result.returncode == 1, (result.stdout, result.stderr)
    oracle = check_artifacts.result(artifact, 1)
    assert oracle["status"] == "VALID"
    assert oracle["report"] == {
        "version": 1,
        "outcome": "UNKNOWN",
        "exit_code": 1,
        "reason_code": "GATE_RESULT_UNCLASSIFIED",
    }
    _assert_final_result(
        artifact,
        outcome="UNKNOWN",
        reason_code="GATE_RESULT_UNCLASSIFIED",
        exit_code=1,
    )
    receipt = json.loads((artifact / "case-01.json").read_text(encoding="utf-8"))
    assert receipt["diagnostic"]["r14_aggregate"] == {
        "preceding": {
            "stage": "UNKNOWN",
            "failure_kind": "UNKNOWN",
            "code": "UNRESOLVED",
        },
        "cleanup_failures": [{
            "harness": "UNKNOWN",
            "context": "UNKNOWN",
            "resource_kind": "UNKNOWN",
            "cause_code": "UNRESOLVED",
        }],
    }
    assert (
        "r14_aggregate=preceding=UNKNOWN/UNKNOWN/UNRESOLVED,"
        "cleanup=UNKNOWN:UNKNOWN/UNKNOWN/UNRESOLVED"
    ) in result.stdout
    retained = "\n".join(
        path.read_text(encoding="utf-8") for path in artifact.iterdir()
    )
    assert secret not in result.stdout + result.stderr + retained


@pytest.mark.parametrize((
    "kind", "point", "cause", "masked", "outcome", "reason_code",
), [
    (
        "setup-timeout", "CONTAINER_START", "COMMAND_TIMEOUT",
        False, "ENVIRONMENT_FAILURE", "GATE_TIMEOUT",
    ),
    (
        "setup-mismatch", "CONTAINER_NAME", "IDENTITY_MISMATCH",
        False, "UNKNOWN", "GATE_RESULT_UNCLASSIFIED",
    ),
    (
        "setup-timeout-masked", "CONTAINER_START", "COMMAND_TIMEOUT",
        True, "UNKNOWN", "GATE_RESULT_UNCLASSIFIED",
    ),
])
def test_runtime_gate_r14_setup_code_receipt_and_classification(
    tmp_path, kind, point, cause, masked, outcome, reason_code,
):
    r14 = "test_r14_unlabelled_podman_audit_and_control"
    secret = "secret-r14-setup-gate-sentinel"
    cleanup_failures = [{
        "harness": "SERVICE",
        "context": "PROOF",
        "resource_kind": "container",
        "cause_code": "UNPROVED_RESOURCE_PRESENT",
    }] if masked else []
    aggregate = {
        "preceding": {
            "stage": "SERVICE_SETUP",
            "failure_kind": "TEARDOWN",
            "code": f"R14_SETUP_{point}_{cause}",
        },
        "cleanup_failures": cleanup_failures,
        "extra": secret,
    }
    if masked:
        source = (
            "import pytest\n"
            "class TeardownError(RuntimeError):\n"
            "    def __init__(self, message, evidence):\n"
            "        super().__init__(message)\n"
            "        self.teardown_evidence = evidence\n"
            "pytestmark = pytest.mark.fixture_runtime\n"
            f"def {r14}():\n"
            f"    print({secret!r})\n"
            "    error = TeardownError(\n"
            f"        {secret!r},\n"
            "        ('PROOF', 'container', 'UNPROVED_RESOURCE_PRESENT'),\n"
            "    )\n"
            f"    error.r14_failure_aggregate = {aggregate!r}\n"
            "    raise error\n"
        )
    else:
        source = (
            "import pytest\n"
            "pytestmark = pytest.mark.fixture_runtime\n"
            f"def {r14}():\n"
            f"    print({secret!r})\n"
            f"    error = AssertionError({secret!r})\n"
            f"    error.r14_failure_aggregate = {aggregate!r}\n"
            "    raise error\n"
        )
    case, podman, _uv = _make_case(tmp_path / kind, source, required=r14)
    artifact = _private_dir(tmp_path, "artifacts")
    result = _run(case, _environment(case, podman, artifact=artifact))
    assert result.returncode == 1, (result.stdout, result.stderr)
    oracle = check_artifacts.result(artifact, 1)
    assert oracle["status"] == "VALID"
    assert oracle["report"] == {
        "version": 1,
        "outcome": outcome,
        "exit_code": 1,
        "reason_code": reason_code,
    }
    _assert_final_result(
        artifact, outcome=outcome, reason_code=reason_code, exit_code=1,
    )
    receipt = json.loads((artifact / "case-01.json").read_text(encoding="utf-8"))
    assert receipt["diagnostic"]["r14_aggregate"] == {
        "preceding": aggregate["preceding"],
        "cleanup_failures": cleanup_failures,
    }
    assert (
        "r14_aggregate=preceding=SERVICE_SETUP/TEARDOWN/"
        f"R14_SETUP_{point}_{cause},"
        + (
            "cleanup=SERVICE:PROOF/container/UNPROVED_RESOURCE_PRESENT"
            if masked else "cleanup=NONE"
        )
    ) in result.stdout
    retained = "\n".join(
        path.read_text(encoding="utf-8") for path in artifact.iterdir()
    )
    assert secret not in result.stdout + result.stderr + retained
