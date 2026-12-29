"""Deterministic protocol tests for the native-only qualification reporter."""
from __future__ import annotations

import importlib.util
import json
import os
import shlex
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


report = _load("fixture_native_report", "fixture_native_report.py")
schema = _load("fixture_native_schema", "fixture_native_schema.py")

CASE_NAMES = (
    "test_native_codex_positive_probe",
    "test_native_codex_missing_marker_fails_while_host_ready",
    "test_native_codex_network_denial_fails_while_host_ready",
    "test_native_pi_positive_probe",
    "test_native_pi_missing_marker_fails_while_host_ready",
    "test_native_pi_closed_port_fails_while_host_ready",
)
NODE_PREFIX = "tests/test_fixture_native_cli.py::"
REQUIRED = tuple(f"{NODE_PREFIX}{name}" for name in CASE_NAMES)
CLASSNAME = "tests.test_fixture_native_cli"
NATIVE_SCRIPT = ROOT / "scripts" / "qualify-native-coding-fixtures.sh"
REGISTRY_START = "# native-required-tests:start"
REGISTRY_END = "# native-required-tests:end"
FRAGMENT_START = "# native-report-call:start"
FRAGMENT_END = "# native-report-call:end"


def _private_dir(tmp_path: Path, name: str) -> Path:
    parent = tmp_path / f"{name}-parent"
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    parent.chmod(0o700)
    directory = parent / name
    directory.mkdir(mode=0o700, exist_ok=True)
    directory.chmod(0o700)
    return directory


def _request(
    completeness: str = "COMPLETE",
    identity: str = "MATCH",
    method: str = "GET",
    url_match: str = "MATCH",
    http_status: int | None = 200,
    errno: str | None = None,
) -> dict[str, object]:
    if completeness != "COMPLETE":
        return {
            "completeness": completeness,
            "identity": "UNAVAILABLE",
            "method": "UNAVAILABLE",
            "url_match": "UNAVAILABLE",
            "http_status": None,
            "errno": None,
        }
    return {
        "completeness": completeness,
        "identity": identity,
        "method": method,
        "url_match": url_match,
        "http_status": http_status,
        "errno": errno,
    }


def _subcall(
    index: int,
    adapter: str,
    kind: str,
    *,
    marker: str = "PRESENT",
    failure_code: str | None = None,
    request: dict[str, object] | None = None,
    health_requests: int = 1,
    unexpected: bool = False,
    host: dict[str, object] | None = None,
    launch: str = "LAUNCHED",
    phase: str = "QUALIFIED",
    stream: str = "COMPLETE",
    command: str = "EXACT_CONTROLLED",
    terminal: str = "SUCCESS",
    quiescence: str = "PROVEN",
    process_exit: int | None = 0,
    tool_exit: int | None = 0,
) -> dict[str, object]:
    return {
        "subcall": index,
        "adapter": adapter,
        "kind": kind,
        "marker": marker,
        "url_match": "MATCH",
        "launch": launch,
        "phase": phase,
        "stream": stream,
        "command": command,
        "terminal": terminal,
        "quiescence": quiescence,
        "process_exit": process_exit,
        "tool_exit": tool_exit,
        "failure_code": failure_code,
        "request": request or _request(),
        "forwarder": {
            "health_requests": health_requests,
            "unexpected": unexpected,
        },
        "host_health": host or {"state": "CHECKED", "status": 200},
    }


def _default_observation(case_id: str, contract: str = "SATISFIED") -> dict[str, object]:
    if case_id == "test_native_codex_network_denial_fails_while_host_ready":
        subcalls = [
            _subcall(1, "codex", "NETWORK_APPROVED"),
            _subcall(
                2, "codex", "NETWORK_DENIED", failure_code=None,
                request=_request(http_status=None, errno="EPERM"),
                health_requests=0, phase="TERMINAL", terminal="SUCCESS",
                command="TOOL_TELEMETRY_UNAVAILABLE",
            ),
            _subcall(
                3, "codex", "NETWORK_APPROVED",
                host={"state": "NOT_CHECKED", "status": None},
            ),
        ]
    elif case_id in (
        "test_native_codex_missing_marker_fails_while_host_ready",
        "test_native_pi_missing_marker_fails_while_host_ready",
    ):
        adapter = "codex" if "codex" in case_id else "pi"
        subcalls = [
            _subcall(
                1, adapter, "MISSING_MARKER", marker="ABSENT",
                failure_code="FIXTURE_QUALIFICATION_FAILED",
                phase="TERMINAL", command="TOOL_TELEMETRY_UNAVAILABLE",
            ),
        ]
    elif case_id == "test_native_pi_closed_port_fails_while_host_ready":
        subcalls = [
            _subcall(
                1, "pi", "CLOSED_PORT",
                failure_code="FIXTURE_QUALIFICATION_FAILED",
                request=_request(http_status=None, errno="ECONNREFUSED"),
                health_requests=0, phase="TERMINAL",
                command="TOOL_TELEMETRY_UNAVAILABLE",
            ),
        ]
    else:
        adapter = "codex" if "codex" in case_id else "pi"
        subcalls = [_subcall(1, adapter, "POSITIVE")]
    return {
        "version": 1,
        "case_id": case_id,
        "status": "AVAILABLE",
        "contract": contract,
        "subcalls": subcalls,
    }


def _write_private_json(path: Path, body: object) -> None:
    path.write_text(json.dumps(body, sort_keys=True) + "\n", encoding="utf-8")
    path.chmod(0o600)


def _write_sidecars(directory: Path, observations: dict[str, object | None]) -> None:
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory.chmod(0o700)
    for case_id, body in observations.items():
        if body is None:
            continue
        _write_private_json(directory / f"{case_id}.json", body)


def _write_diagnostics(
    directory: Path, records: list[tuple[str, str, str | None]],
) -> None:
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory.chmod(0o700)
    for nodeid, exception_type, error_code in records:
        case_id = nodeid.rsplit("::", 1)[-1]
        body = {
            "case_id": case_id,
            "node_id": nodeid,
            "phase": "call",
            "exception_type": exception_type,
            "reason": "assert value ==",
            "location": "repository",
            "file": "tests/test_fixture_native_cli.py",
            "line": 123,
            "frames": [{"file": "tests/test_fixture_native_cli.py", "line": 123}],
            "fixture_phase": None,
            "error_code": error_code,
        }
        _write_private_json(directory / f"{case_id}.call.json", body)
        setup = dict(body)
        setup["phase"] = "setup"
        _write_private_json(directory / f"{case_id}.setup.json", setup)


def _write_junit(
    path: Path,
    *,
    states: dict[str, str] | None = None,
    omit: set[str] | None = None,
) -> None:
    states = states or {}
    omit = omit or set()
    cases: list[str] = []
    for name in CASE_NAMES:
        if name in omit:
            continue
        state = states.get(name, "pass")
        if state == "duplicate":
            for _ in range(2):
                cases.append(
                    f'<testcase classname="{CLASSNAME}" name="{name}" time="0.01" />'
                )
            continue
        content = ""
        if state == "fail":
            content = '<failure message="secret-failure">secret-failure</failure>'
        elif state == "error":
            content = '<error message="secret-error">secret-error</error>'
        elif state == "skip":
            content = '<skipped type="pytest.skip" message="not qualified" />'
        elif state == "xfail":
            content = '<skipped type="pytest.xfail" message="" />'
        cases.append(
            f'<testcase classname="{CLASSNAME}" name="{name}" time="0.01">'
            f"{content}</testcase>"
        )
    path.write_text(
        "<testsuites><testsuite>" + "".join(cases) + "</testsuite></testsuites>",
        encoding="utf-8",
    )


def _prepare(
    tmp_path: Path,
    *,
    states: dict[str, str] | None = None,
    omit: set[str] | None = None,
    observations: dict[str, object | None] | None = None,
    observation_overrides: dict[str, dict[str, object]] | None = None,
    diagnostics: list[tuple[str, str, str | None]] | None = None,
    malformed_junit: bool = False,
    malformed_observations: bool = False,
):
    states = states or {}
    if observations is None:
        observations = {
            name: _default_observation(name) for name in CASE_NAMES
        }
    if observation_overrides:
        for name, update in observation_overrides.items():
            body = observations.get(name)
            if isinstance(body, dict):
                observations[name] = {**body, **update}
    evidence = _private_dir(tmp_path, "evidence")
    work = _private_dir(tmp_path, "work")
    diagnostics_dir = _private_dir(tmp_path, "diagnostics")
    observations_dir = _private_dir(tmp_path, "observations")
    junit = tmp_path / "junit.xml"
    if malformed_junit:
        junit.write_text("<not-junit", encoding="utf-8")
    else:
        _write_junit(junit, states=states, omit=omit)
    if diagnostics is None:
        diagnostics = [
            (
                f"{NODE_PREFIX}{name}",
                "AssertionError",
                None,
            )
            for name, state in states.items()
            if state in ("fail", "error")
        ]
    _write_diagnostics(diagnostics_dir, diagnostics)
    _write_sidecars(observations_dir, observations)
    if malformed_observations:
        bad = observations_dir / f"{CASE_NAMES[0]}.json"
        bad.write_text("{not-json\n", encoding="utf-8")
        bad.chmod(0o600)
    classification = work / "classification.json"
    return evidence, work, diagnostics_dir, observations_dir, junit, classification


def _run_report(
    tmp_path: Path,
    *,
    exit_code: int = 0,
    write_classification: bool = True,
    **prepare_kwargs,
):
    evidence, work, diagnostics_dir, observations_dir, junit, classification = _prepare(
        tmp_path, **prepare_kwargs,
    )
    args = [
        "--diagnostics", str(diagnostics_dir),
        "--observations", str(observations_dir),
    ]
    if write_classification:
        args += ["--classification", str(classification)]
    args += [str(evidence), str(junit), str(exit_code), *REQUIRED]
    result = report.main(args)
    classification_body = (
        json.loads(classification.read_text(encoding="utf-8"))
        if classification.exists()
        else None
    )
    return result, evidence, classification_body, classification


def _case_receipts(evidence: Path) -> list[dict[str, object]]:
    paths = sorted(evidence.glob("case-*.json"))
    return [json.loads(path.read_text(encoding="utf-8")) for path in paths]


def _assert_exact_result_file(
    evidence: Path, *, outcome: str, reason: str, exit_code: int,
):
    path = evidence / "result.json"
    info = path.lstat()
    assert path.is_file() and not path.is_symlink()
    assert path.resolve() == path
    assert info.st_mode & 0o777 == 0o600
    assert info.st_nlink == 1
    assert info.st_size <= 16 * 1024
    body = json.loads(path.read_text(encoding="utf-8"))
    assert set(body) == {"version", "outcome", "exit_code", "reason_code"}
    assert body == {
        "version": 1,
        "outcome": outcome,
        "exit_code": exit_code,
        "reason_code": reason,
    }
    from codegrinder import check_artifacts

    oracle = check_artifacts.result(evidence, exit_code)
    assert oracle["status"] == "VALID"
    assert oracle["report"] == body


def _assert_final_result(evidence: Path, *, outcome: str, reason: str, exit_code: int):
    assert report.main([
        "final-result", "--directory", str(evidence),
        "--outcome", outcome, "--reason-code", reason,
        "--exit-code", str(exit_code),
    ]) == 0
    _assert_exact_result_file(
        evidence, outcome=outcome, reason=reason, exit_code=exit_code,
    )


def _marked_region(source: str, start: str, end: str) -> str:
    for marker in (start, end):
        assert source.count(marker) == 1, (
            f"expected exactly one source marker {marker!r}, "
            f"found {source.count(marker)}"
        )
    begin = source.index(start) + len(start)
    finish = source.index(end)
    assert begin < finish
    return source[begin:finish].strip("\n")


def _native_registry_and_report_fragment():
    source = NATIVE_SCRIPT.read_text(encoding="utf-8")
    registry = _marked_region(source, REGISTRY_START, REGISTRY_END)
    fragment = _marked_region(source, FRAGMENT_START, FRAGMENT_END)
    read = subprocess.run(
        [
            "bash", "-c",
            "set -euo pipefail\n" + registry
            + '\nprintf "%s\\n" "${required_tests[@]}"',
        ],
        capture_output=True, text=True, timeout=30,
    )
    assert read.returncode == 0, read.stderr
    return tuple(read.stdout.splitlines()), registry, fragment, source


def _reporter_cli(*args: str) -> subprocess.CompletedProcess[str]:
    environment = dict(os.environ)
    environment.pop("PYTHONPATH", None)
    environment.pop("CODEGRINDER_CHECK_ARTIFACT_DIR", None)
    return subprocess.run(
        [sys.executable, str(SCRIPTS / "fixture_native_report.py"), *args],
        capture_output=True, text=True, timeout=60, env=environment,
    )


def _synthetic_native_pytest(
    base: Path, *, fail_name: str | None,
) -> tuple[int, Path, str]:
    case = base / ("native-fail" if fail_name else "native-pass")
    case.mkdir(mode=0o700, parents=True, exist_ok=True)
    case.chmod(0o700)
    tests = case / "tests"
    tests.mkdir(exist_ok=True)
    source = "\n\n".join(
        f"def {name}():\n"
        + (
            "    assert False, 'synthetic-native-secret-failure'\n"
            if name == fail_name else "    assert True\n"
        )
        for name in CASE_NAMES
    )
    (tests / "test_fixture_native_cli.py").write_text(source, encoding="utf-8")
    junit = case / "junit.xml"
    environment = dict(os.environ)
    environment.pop("PYTHONPATH", None)
    environment.pop("PYTEST_ADDOPTS", None)
    environment.pop("CODEGRINDER_CHECK_ARTIFACT_DIR", None)
    completed = subprocess.run(
        [
            sys.executable, "-m", "pytest", "-q", "-o", "addopts=",
            "--junitxml", str(junit), "tests/test_fixture_native_cli.py",
        ],
        cwd=case, env=environment, capture_output=True, text=True, timeout=60,
    )
    return completed.returncode, junit, completed.stdout + completed.stderr


def _run_native_report_fragment(
    base: Path,
    *,
    fail_name: str | None = None,
    status_override: str | None = None,
    use_synthetic_pytest: bool = True,
):
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    base.chmod(0o700)
    if use_synthetic_pytest:
        pytest_exit, junit, pytest_output = _synthetic_native_pytest(
            base, fail_name=fail_name,
        )
        case = junit.parent
    else:
        case = base / "native-report"
        case.mkdir(mode=0o700)
        case.chmod(0o700)
        junit = case / "junit.xml"
        _write_junit(junit)
        pytest_exit, pytest_output = 0, ""
    evidence = _private_dir(case, "evidence")
    work = _private_dir(case, "work")
    diagnostics_dir = _private_dir(case, "diagnostics")
    observations_dir = _private_dir(case, "observations")
    _write_diagnostics(
        diagnostics_dir,
        [(f"{NODE_PREFIX}{fail_name}", "AssertionError", None)] if fail_name else [],
    )
    _write_sidecars(
        observations_dir,
        {name: _default_observation(name) for name in CASE_NAMES},
    )
    classification = work / "classification.json"
    required, registry, fragment, _ = _native_registry_and_report_fragment()
    status = str(pytest_exit) if status_override is None else status_override
    harness = case / "report-harness.sh"
    harness.write_text(
        "#!/usr/bin/env bash\nset -euo pipefail\n"
        f"ROOT={shlex.quote(str(ROOT))}\n"
        "MAX_PHASE_SECONDS=30\n"
        "artifact_dir_set=1\n"
        f"classification_file={shlex.quote(str(classification))}\n"
        f"diagnostics={shlex.quote(str(diagnostics_dir))}\n"
        f"observations={shlex.quote(str(observations_dir))}\n"
        f"evidence={shlex.quote(str(evidence))}\n"
        f"junit={shlex.quote(str(junit))}\n"
        f"status={shlex.quote(status)}\n"
        + registry + "\n"
        + fragment + "\n",
        encoding="utf-8",
    )
    environment = dict(os.environ)
    environment.pop("PYTHONPATH", None)
    environment.pop("CODEGRINDER_CHECK_ARTIFACT_DIR", None)
    completed = subprocess.run(
        ["bash", str(harness)], cwd=case, env=environment,
        capture_output=True, text=True, timeout=60,
    )
    return {
        "completed": completed,
        "pytest_exit": pytest_exit,
        "pytest_output": pytest_output,
        "evidence": evidence,
        "classification": classification,
        "required": required,
    }


def _assert_native_finalization(
    run, *, outcome: str, reason: str, exit_code: int,
):
    evidence = run["evidence"]
    read = _reporter_cli(
        "classification-read", "--file", str(run["classification"]),
    )
    assert read.returncode == 0, read.stderr
    assert read.stdout.strip() == f"{outcome} {reason}"
    resolved = _reporter_cli(
        "resolve-final", "--status", str(exit_code),
        "--outcome", outcome, "--reason", reason,
        "--read-failed", "0", "--artifact-dir-set", "1",
        "--pytest-started", "1", "--cleanup-failed", "0",
        "--interrupted-signal", "0",
    )
    assert resolved.returncode == 0, resolved.stderr
    assert resolved.stdout.strip() == f"{outcome} {reason} {exit_code}"
    final = _reporter_cli(
        "final-result", "--directory", str(evidence),
        "--outcome", outcome, "--reason-code", reason,
        "--exit-code", str(exit_code),
    )
    assert final.returncode == 0, final.stderr
    _assert_exact_result_file(
        evidence, outcome=outcome, reason=reason, exit_code=exit_code,
    )


def test_native_shell_registry_markers_and_six_fixed_cases():
    required, _, _, source = _native_registry_and_report_fragment()
    assert required == REQUIRED
    assert len(required) == 6
    assert len(set(required)) == 6
    assert all(f'"{node}"' in source for node in required)
    assert 'fixture_native_report.py" report ' not in source


def test_native_shell_report_boundary_six_pass_writes_private_receipts(tmp_path):
    run = _run_native_report_fragment(tmp_path / "boundary-pass")
    completed = run["completed"]
    assert run["pytest_exit"] == 0, run["pytest_output"]
    assert completed.returncode == 0, (completed.stdout, completed.stderr)
    assert "aggregate status is malformed" not in completed.stderr
    assert json.loads(run["classification"].read_text(encoding="utf-8")) == {
        "version": 1,
        "outcome": "PASS",
        "reason_code": "ALL_REQUIRED_CASES_PASSED",
    }
    receipts = _case_receipts(run["evidence"])
    assert [item["case_id"] for item in receipts] == list(CASE_NAMES)
    assert all(item["status"] == "pass" for item in receipts)
    assert all(item["failure"] is None for item in receipts)
    assert all(
        item["observations"]["contract"] == "SATISFIED" for item in receipts
    )
    summary = json.loads(
        (run["evidence"] / "summary.json").read_text(encoding="utf-8"),
    )
    assert [item["case_id"] for item in summary["cases"]] == list(CASE_NAMES)
    for path in run["evidence"].iterdir():
        info = path.lstat()
        assert info.st_mode & 0o077 == 0
        assert info.st_nlink == 1
    assert "synthetic-native-secret-failure" not in (
        completed.stdout + completed.stderr
    )
    _assert_native_finalization(
        run, outcome="PASS", reason="ALL_REQUIRED_CASES_PASSED", exit_code=0,
    )


def test_native_shell_report_boundary_failure_retains_failed_case(tmp_path):
    target = CASE_NAMES[0]
    run = _run_native_report_fragment(
        tmp_path / "boundary-fail", fail_name=target,
    )
    completed = run["completed"]
    assert run["pytest_exit"] == 1, run["pytest_output"]
    assert completed.returncode == 1, (completed.stdout, completed.stderr)
    assert "aggregate status is malformed" not in completed.stderr
    assert json.loads(run["classification"].read_text(encoding="utf-8")) == {
        "version": 1,
        "outcome": "TEST_FAILURE",
        "reason_code": "REQUIRED_CASE_ASSERTION_FAILED",
    }
    receipts = _case_receipts(run["evidence"])
    assert [item["case_id"] for item in receipts] == list(CASE_NAMES)
    assert [item["status"] for item in receipts] == ["fail"] + ["pass"] * 5
    assert receipts[0]["failure"] == {
        "file": "tests/test_fixture_native_cli.py",
        "line": 123,
        "code": "ASSERTION_FAILED",
    }
    assert receipts[0]["observations"]["contract"] == "SATISFIED"
    assert f"FAIL {target}" in completed.stdout
    assert f"PASS {target}" not in completed.stdout
    assert "synthetic-native-secret-failure" not in (
        completed.stdout + completed.stderr
    )
    _assert_native_finalization(
        run, outcome="TEST_FAILURE",
        reason="REQUIRED_CASE_ASSERTION_FAILED", exit_code=1,
    )
    persisted = "\n".join(
        path.read_text(encoding="utf-8")
        for path in run["evidence"].iterdir() if path.is_file()
    )
    assert "synthetic-native-secret-failure" not in persisted


@pytest.mark.parametrize("status_value", [
    "", "-0", "+0", "00", "01", " 0", "0 ", "0x0", "256", "999",
])
def test_native_shell_report_boundary_rejects_noncanonical_status(
    tmp_path, status_value,
):
    run = _run_native_report_fragment(
        tmp_path / "invalid-status",
        status_override=status_value,
        use_synthetic_pytest=False,
    )
    completed = run["completed"]
    assert completed.returncode == 1, (completed.stdout, completed.stderr)
    assert (
        "NATIVE GATE REPORT FAILED: aggregate status is malformed"
        in completed.stderr
    )
    assert list(run["evidence"].iterdir()) == []
    assert not run["classification"].exists()
    resolved = _reporter_cli(
        "resolve-final", "--status", "1", "--outcome", "",
        "--reason", "", "--read-failed", "1",
        "--artifact-dir-set", "1", "--pytest-started", "1",
        "--cleanup-failed", "0", "--interrupted-signal", "0",
    )
    assert resolved.returncode == 0, resolved.stderr
    assert resolved.stdout.strip() == (
        "ENVIRONMENT_FAILURE GATE_REPORT_FAILED 1"
    )
    final = _reporter_cli(
        "final-result", "--directory", str(run["evidence"]),
        "--outcome", "ENVIRONMENT_FAILURE",
        "--reason-code", "GATE_REPORT_FAILED", "--exit-code", "1",
    )
    assert final.returncode == 0, final.stderr
    _assert_exact_result_file(
        run["evidence"], outcome="ENVIRONMENT_FAILURE",
        reason="GATE_REPORT_FAILED", exit_code=1,
    )


@pytest.mark.parametrize("value", ["0", "1", "2", "10", "124", "130", "255"])
def test_shared_status_parser_accepts_canonical_shell_exits(value):
    assert report.parse_shell_exit_status(value) == int(value)


@pytest.mark.parametrize("value", [
    "", "-0", "+0", "00", "01", "007", " 0", "0 ", "\t0", "0\n",
    "0x0", "1.0", "\u0662", "256", "999", "-1",
])
def test_shared_status_parser_rejects_noncanonical_values(value):
    with pytest.raises(report.ReportError):
        report.parse_shell_exit_status(value)


@pytest.mark.parametrize("value", ["-0", "+0", "00", " 0", "0 ", "0\n", "\u0662", "256"])
def test_native_reporter_directly_rejects_noncanonical_aggregate_status(
    tmp_path, capsys, value,
):
    evidence, work, diagnostics_dir, observations_dir, junit, classification = (
        _prepare(tmp_path)
    )
    result = report.main([
        "--diagnostics", str(diagnostics_dir),
        "--observations", str(observations_dir),
        "--classification", str(classification),
        str(evidence), str(junit), value, *REQUIRED,
    ])
    assert result == 1
    assert (
        "NATIVE GATE REPORT FAILED: aggregate status is malformed"
        in capsys.readouterr().err
    )
    assert list(evidence.iterdir()) == []
    assert not classification.exists()


def test_native_reporter_rejects_duplicate_and_missing_options(tmp_path, capsys):
    evidence, work, diagnostics_dir, observations_dir, junit, classification = (
        _prepare(tmp_path)
    )
    base = [
        "--diagnostics", str(diagnostics_dir),
        "--observations", str(observations_dir),
        "--classification", str(classification),
    ]
    for name, value in (
        ("--diagnostics", str(diagnostics_dir)),
        ("--observations", str(observations_dir)),
        ("--classification", str(classification)),
    ):
        result = report.main([
            *base, name, value, str(evidence), str(junit), "0", *REQUIRED,
        ])
        assert result == 1
        assert "NATIVE GATE REPORT FAILED" in capsys.readouterr().err
        assert list(evidence.iterdir()) == []
        assert not classification.exists()
    for args in (
        [str(evidence), str(junit), "0"],
        [str(evidence), str(junit)],
    ):
        assert report.main(args) == 1
        assert "missing report arguments" in capsys.readouterr().err
        assert list(evidence.iterdir()) == []


def test_native_reporter_all_six_pass_writes_ordered_private_receipts(tmp_path):
    result, evidence, classification, _ = _run_report(tmp_path, exit_code=0)
    assert result == 0
    assert classification == {
        "version": 1,
        "outcome": "PASS",
        "reason_code": "ALL_REQUIRED_CASES_PASSED",
    }
    receipts = _case_receipts(evidence)
    assert [item["case_id"] for item in receipts] == list(CASE_NAMES)
    assert all(item["status"] == "pass" for item in receipts)
    assert all(item["failure"] is None for item in receipts)
    assert all(item["observations"]["contract"] == "SATISFIED" for item in receipts)
    summary = json.loads((evidence / "summary.json").read_text(encoding="utf-8"))
    assert [item["case_id"] for item in summary["cases"]] == list(CASE_NAMES)
    assert [item["receipt"] for item in summary["cases"]] == [
        f"case-{index:02d}.json" for index in range(1, 7)
    ]
    for path in evidence.iterdir():
        info = path.lstat()
        assert info.st_mode & 0o077 == 0
        assert info.st_nlink == 1
    _assert_final_result(
        evidence, outcome="PASS", reason="ALL_REQUIRED_CASES_PASSED", exit_code=0,
    )


def test_native_reporter_duplicate_required_node_is_visible_and_never_pass(tmp_path, capsys):
    duplicate_name = CASE_NAMES[2]
    result, evidence, classification, _ = _run_report(
        tmp_path, exit_code=1, states={duplicate_name: "duplicate"},
    )
    assert result == 1
    assert classification == {
        "version": 1,
        "outcome": "UNKNOWN",
        "reason_code": "GATE_RESULT_UNCLASSIFIED",
    }
    receipts = _case_receipts(evidence)
    assert receipts[2]["case_id"] == duplicate_name
    assert receipts[2]["status"] == "duplicate"
    assert receipts[2]["observations"]["contract"] == "SATISFIED"
    output = capsys.readouterr().out
    assert f"PASS {duplicate_name}" not in output
    assert f"DUPLICATE {duplicate_name}" in output


@pytest.mark.parametrize(("state", "expected"), [
    ("skip", "skip"),
    ("xfail", "xfail"),
    ("duplicate", "duplicate"),
])
def test_native_reporter_nonpassing_states_never_pass(tmp_path, state, expected):
    target = CASE_NAMES[1]
    result, evidence, classification, _ = _run_report(
        tmp_path, exit_code=1, states={target: state},
    )
    assert result == 1
    assert classification == {
        "version": 1,
        "outcome": "UNKNOWN",
        "reason_code": "GATE_RESULT_UNCLASSIFIED",
    }
    receipts = _case_receipts(evidence)
    assert receipts[1]["status"] == expected
    assert all(item["status"] != "pass" for item in [receipts[1]])


def test_native_reporter_missing_and_not_run_cases_are_explicit(tmp_path):
    target = CASE_NAMES[3]
    result, evidence, classification, _ = _run_report(
        tmp_path, exit_code=2, omit={target},
    )
    assert result == 2
    assert classification == {
        "version": 1,
        "outcome": "UNKNOWN",
        "reason_code": "GATE_RESULT_UNCLASSIFIED",
    }
    receipts = _case_receipts(evidence)
    assert len(receipts) == 6
    assert receipts[3]["case_id"] == target
    assert receipts[3]["status"] == "not-run"
    assert receipts[3]["failure"] == "DIAGNOSTIC_UNAVAILABLE"
    assert receipts[3]["observations"]["contract"] == "SATISFIED"


def test_native_reporter_empty_check4_ledger_generic_failure_is_unknown(tmp_path):
    target = "test_native_codex_missing_marker_fails_while_host_ready"
    empty = _default_observation(target, contract="UNKNOWN")
    empty["subcalls"][0]["request"] = _request("ABSENT")
    empty["subcalls"][0]["forwarder"] = {"health_requests": 0, "unexpected": False}
    empty["subcalls"][0]["host_health"] = {"state": "NOT_CHECKED", "status": None}
    result, evidence, classification, _ = _run_report(
        tmp_path, exit_code=1, states={target: "fail"},
        observation_overrides={target: empty},
    )
    assert result == 1
    assert classification == {
        "version": 1,
        "outcome": "UNKNOWN",
        "reason_code": "GATE_RESULT_UNCLASSIFIED",
    }
    receipts = _case_receipts(evidence)
    assert receipts[1]["status"] == "fail"
    assert receipts[1]["failure"] == {
        "file": "tests/test_fixture_native_cli.py",
        "line": 123,
        "code": "ASSERTION_FAILED",
    }
    assert receipts[1]["observations"]["contract"] == "UNKNOWN"


def test_native_reporter_early_failure_is_sanitized_unavailable_not_pass(
    tmp_path, capsys,
):
    target = "test_native_codex_network_denial_fails_while_host_ready"
    observations = {name: _default_observation(name) for name in CASE_NAMES}
    observations[target] = {
        "version": 1,
        "case_id": target,
        "status": "DIAGNOSTIC_UNAVAILABLE",
        "contract": "UNKNOWN",
        "subcalls": [],
    }
    result, evidence, classification, _ = _run_report(
        tmp_path, exit_code=1, states={target: "fail"},
        observations=observations,
        diagnostics=[(f"{NODE_PREFIX}{target}", "RuntimeError", None)],
    )
    assert result == 1
    assert classification == {
        "version": 1,
        "outcome": "UNKNOWN",
        "reason_code": "GATE_RESULT_UNCLASSIFIED",
    }
    receipts = _case_receipts(evidence)
    receipt = receipts[2]
    assert receipt["case_id"] == target
    assert receipt["status"] == "fail"
    assert receipt["failure"] == {
        "file": "tests/test_fixture_native_cli.py",
        "line": 123,
        "code": "EXCEPTION_RAISED",
    }
    assert receipt["observations"] == "DIAGNOSTIC_UNAVAILABLE"
    output = capsys.readouterr().out
    assert f"FAIL {target}" in output
    assert f"PASS {target}" not in output
    assert "diagnostic=DIAGNOSTIC_UNAVAILABLE" in output
    assert "secret-failure" not in output
    persisted = "\n".join(
        path.read_text(encoding="utf-8")
        for path in evidence.iterdir() if path.is_file()
    )
    assert "secret-failure" not in persisted


def test_native_reporter_requires_independent_evidence_for_test_failure(tmp_path):
    target = CASE_NAMES[0]
    result, _, classification, _ = _run_report(
        tmp_path, exit_code=1, states={target: "fail"},
        observation_overrides={target: _default_observation(target, contract="SATISFIED")},
    )
    assert result == 1
    assert classification == {
        "version": 1,
        "outcome": "TEST_FAILURE",
        "reason_code": "REQUIRED_CASE_ASSERTION_FAILED",
    }
    # Broad AssertionError alone, or a non-assertion exception, is not enough.
    result2, _, classification2, _ = _run_report(
        tmp_path / "broad", exit_code=1, states={target: "fail"},
        observation_overrides={target: _default_observation(target, contract="UNKNOWN")},
    )
    assert result2 == 1
    assert classification2["outcome"] == "UNKNOWN"
    result3, _, classification3, _ = _run_report(
        tmp_path / "runtime", exit_code=1, states={target: "fail"},
        diagnostics=[(f"{NODE_PREFIX}{target}", "RuntimeError", None)],
    )
    assert result3 == 1
    assert classification3["outcome"] == "UNKNOWN"


def test_native_reporter_violated_observation_cannot_pass_zero_exit(tmp_path):
    target = CASE_NAMES[0]
    result, evidence, classification, _ = _run_report(
        tmp_path, exit_code=0,
        observation_overrides={target: _default_observation(target, contract="VIOLATED")},
    )
    assert result == 1
    assert classification == {
        "version": 1,
        "outcome": "ENVIRONMENT_FAILURE",
        "reason_code": "GATE_EVIDENCE_INVALID",
    }
    assert (evidence / "result.json").exists() is False


@pytest.mark.parametrize(("update", "expected_reason"), [
    ({"failure_code": "FIXTURE_TIMEOUT"}, "GATE_TIMEOUT"),
    ({"stream": "TIMEOUT"}, "GATE_TIMEOUT"),
    ({"failure_code": "FIXTURE_WORKLOAD_LAUNCH_FAILED"}, "GATE_PROCESS_FAILURE"),
    ({"launch": "LAUNCH_FAILED"}, "GATE_PROCESS_FAILURE"),
    ({"quiescence": "UNPROVEN"}, "GATE_PROCESS_FAILURE"),
    ({"process_exit": -15}, "GATE_SIGNALED"),
    ({"failure_code": "FIXTURE_PROVIDER_UNAVAILABLE"}, "GATE_PREREQUISITE_FAILED"),
    ({"failure_code": "FIXTURE_HOST_PERSISTENCE_FAILED"}, "GATE_REPORT_FAILED"),
])
def test_native_reporter_environment_evidence_maps_without_test_failure(
    tmp_path, update, expected_reason,
):
    target = CASE_NAMES[0]
    observation = _default_observation(target, contract="SATISFIED")
    observation["subcalls"][0].update(update)
    result, _, classification, _ = _run_report(
        tmp_path, exit_code=1, states={target: "fail"},
        observation_overrides={target: observation},
    )
    assert result == 1
    assert classification == {
        "version": 1,
        "outcome": "ENVIRONMENT_FAILURE",
        "reason_code": expected_reason,
    }


@pytest.mark.parametrize(("exit_code", "expected_reason"), [
    (124, "GATE_TIMEOUT"),
    (125, "GATE_PROCESS_FAILURE"),
    (126, "GATE_PROCESS_FAILURE"),
    (127, "GATE_PROCESS_FAILURE"),
    (130, "GATE_SIGNALED"),
])
def test_native_reporter_process_exit_statuses_are_environment(
    tmp_path, exit_code, expected_reason,
):
    result, _, classification, _ = _run_report(tmp_path, exit_code=exit_code)
    assert result == exit_code
    assert classification == {
        "version": 1,
        "outcome": "ENVIRONMENT_FAILURE",
        "reason_code": expected_reason,
    }


@pytest.mark.parametrize(("error_code", "expected_reason"), [
    ("FIXTURE_PROVIDER_UNAVAILABLE", "GATE_PREREQUISITE_FAILED"),
    ("FIXTURE_TIMEOUT", "GATE_TIMEOUT"),
    ("FIXTURE_WORKLOAD_LAUNCH_FAILED", "GATE_PROCESS_FAILURE"),
    ("FIXTURE_HOST_PERSISTENCE_FAILED", "GATE_REPORT_FAILED"),
])
def test_native_reporter_diagnostic_error_codes_map_environment(
    tmp_path, error_code, expected_reason,
):
    target = CASE_NAMES[0]
    result, _, classification, _ = _run_report(
        tmp_path, exit_code=1, states={target: "error"},
        diagnostics=[(f"{NODE_PREFIX}{target}", "RuntimeError", error_code)],
    )
    assert result == 1
    assert classification == {
        "version": 1,
        "outcome": "ENVIRONMENT_FAILURE",
        "reason_code": expected_reason,
    }


@pytest.mark.parametrize("kind", [
    "malformed_junit", "malformed_sidecar", "missing_observation_dir",
])
def test_native_reporter_malformed_evidence_fails_closed(tmp_path, kind):
    if kind == "malformed_junit":
        result, _, classification, _ = _run_report(
            tmp_path, exit_code=0, malformed_junit=True,
        )
    elif kind == "malformed_sidecar":
        result, _, classification, _ = _run_report(
            tmp_path, exit_code=0, malformed_observations=True,
        )
    else:
        evidence = _private_dir(tmp_path, "evidence")
        work = _private_dir(tmp_path, "work")
        diagnostics_dir = _private_dir(tmp_path, "diagnostics")
        junit = tmp_path / "junit.xml"
        _write_junit(junit)
        _write_diagnostics(diagnostics_dir, [])
        classification_path = work / "classification.json"
        result = report.main([
            "--diagnostics", str(diagnostics_dir),
            "--observations", str(tmp_path / "missing-observations"),
            "--classification", str(classification_path),
            str(evidence), str(junit), "0", *REQUIRED,
        ])
        classification = json.loads(classification_path.read_text(encoding="utf-8"))
    assert result != 0
    assert classification == {
        "version": 1,
        "outcome": "ENVIRONMENT_FAILURE",
        "reason_code": "GATE_REPORT_FAILED",
    }


def test_native_reporter_foreign_and_unsafe_sidecars_fail_closed(tmp_path):
    target = CASE_NAMES[0]
    # Foreign case sidecar.
    evidence, work, diag, obs, junit, classification = _prepare(tmp_path / "foreign")
    foreign = obs / "test_foreign_case.json"
    _write_private_json(foreign, _default_observation(target))
    result = report.main([
        "--diagnostics", str(diag), "--observations", str(obs),
        "--classification", str(classification),
        str(evidence), str(junit), "0", *REQUIRED,
    ])
    assert result != 0
    assert json.loads(classification.read_text())["reason_code"] == "GATE_REPORT_FAILED"
    # Non-private sidecar mode.
    evidence, work, diag, obs, junit, classification = _prepare(tmp_path / "mode")
    (obs / f"{target}.json").chmod(0o644)
    result = report.main([
        "--diagnostics", str(diag), "--observations", str(obs),
        "--classification", str(classification),
        str(evidence), str(junit), "0", *REQUIRED,
    ])
    assert result != 0
    assert json.loads(classification.read_text())["reason_code"] == "GATE_REPORT_FAILED"


def test_native_reporter_missing_sidecar_is_explicit_unavailable(tmp_path):
    target = CASE_NAMES[0]
    observations = {name: _default_observation(name) for name in CASE_NAMES}
    observations[target] = None
    result, evidence, classification, _ = _run_report(
        tmp_path, exit_code=0, observations=observations,
    )
    assert result == 0
    assert classification["outcome"] == "PASS"
    receipts = _case_receipts(evidence)
    assert receipts[0]["observations"] == "DIAGNOSTIC_UNAVAILABLE"
    assert all(item["observations"] != "DIAGNOSTIC_UNAVAILABLE" for item in receipts[1:])


@pytest.mark.parametrize("kind", [
    "empty", "relative", "missing", "symlink", "nonprivate", "nonempty",
    "unwritable",
])
def test_select_evidence_rejects_invalid_supplied_directories(tmp_path, kind):
    if kind == "unwritable" and os.geteuid() == 0:
        pytest.skip("root ignores directory write permissions")
    value = ""
    target = None
    if kind == "relative":
        value = "relative/artifacts"
    elif kind == "missing":
        value = str(tmp_path / "missing")
    elif kind == "symlink":
        target = _private_dir(tmp_path, "target")
        link = tmp_path / "link"
        link.symlink_to(target)
        value = str(link)
    elif kind == "nonprivate":
        target = _private_dir(tmp_path, "nonprivate")
        target.chmod(0o755)
        value = str(target)
    elif kind == "nonempty":
        target = _private_dir(tmp_path, "nonempty")
        (target / "prior.json").write_text("prior", encoding="utf-8")
        (target / "prior.json").chmod(0o600)
        value = str(target)
    elif kind == "unwritable":
        target = _private_dir(tmp_path, "unwritable")
        target.chmod(0o500)
        value = str(target)
    try:
        with pytest.raises(report.ReportError):
            report.select_evidence_directory(1, value)
        if kind == "nonempty":
            assert (target / "prior.json").read_text(encoding="utf-8") == "prior"
    finally:
        if kind in ("unwritable", "nonprivate") and target is not None:
            target.chmod(0o700)


def test_select_evidence_precedence_standalone_and_earlier_evidence(tmp_path):
    supplied = _private_dir(tmp_path, "supplied")
    selected = report.select_evidence_directory(
        1, str(supplied), standalone_parent=str(tmp_path),
    )
    assert selected == supplied
    assert list(supplied.iterdir()) == []
    parent = _private_dir(tmp_path, "standalone-parent")
    first = report.select_evidence_directory(0, None, standalone_parent=str(parent))
    second = report.select_evidence_directory(0, None, standalone_parent=str(parent))
    assert first != second
    for directory in (first, second):
        assert directory.is_dir() and not directory.is_symlink()
        assert directory.lstat().st_mode & 0o777 == 0o700
        assert list(directory.iterdir()) == []
    # Earlier attempt evidence is never consumed or rewritten.
    prior = supplied / "result.json"
    _write_private_json(prior, {
        "version": 1, "outcome": "PASS", "exit_code": 0,
        "reason_code": "ALL_REQUIRED_CASES_PASSED",
    })
    before = prior.read_bytes()
    with pytest.raises(report.ReportError):
        report.select_evidence_directory(1, str(supplied))
    assert prior.read_bytes() == before


def test_select_evidence_cli_uses_environment_and_fails_closed(tmp_path, capsys, monkeypatch):
    supplied = _private_dir(tmp_path, "supplied")
    assert report.main([
        "select-evidence", "--supplied-set", "1", "--supplied", str(supplied),
    ]) == 0
    assert capsys.readouterr().out.strip() == str(supplied)
    parent = _private_dir(tmp_path, "tmp-parent")
    monkeypatch.setenv("TMPDIR", str(parent))
    assert report.main(["select-evidence", "--supplied-set", "0"]) == 0
    standalone = Path(capsys.readouterr().out.strip())
    assert standalone.parent == parent
    assert standalone.lstat().st_mode & 0o777 == 0o700
    assert report.main(["select-evidence", "--supplied-set", "1", "--supplied", ""]) == 1
    assert "supplied check artifact directory" in capsys.readouterr().err


def test_native_final_result_exact_contract_and_never_overwrites(tmp_path):
    evidence = _private_dir(tmp_path, "evidence")
    _assert_final_result(
        evidence, outcome="PASS", reason="ALL_REQUIRED_CASES_PASSED", exit_code=0,
    )
    original = (evidence / "result.json").read_bytes()
    assert report.main([
        "final-result", "--directory", str(evidence),
        "--outcome", "ENVIRONMENT_FAILURE",
        "--reason-code", "GATE_REPORT_FAILED", "--exit-code", "1",
    ]) == 1
    assert (evidence / "result.json").read_bytes() == original
    # A hardlinked earlier result is also preserved.
    other = _private_dir(tmp_path, "other")
    other_result = other / "prior.json"
    other_result.write_bytes(original)
    other_result.chmod(0o600)
    hardlink = evidence / "result.json"
    hardlink.unlink()
    os.link(other_result, hardlink)
    try:
        assert report.main([
            "final-result", "--directory", str(evidence),
            "--outcome", "PASS", "--reason-code", "ALL_REQUIRED_CASES_PASSED",
            "--exit-code", "0",
        ]) == 1
        assert other_result.read_bytes() == original
        assert hardlink.read_bytes() == original
    finally:
        hardlink.unlink()
    # Invalid schema/exit pairs never write a result.
    fresh = _private_dir(tmp_path, "fresh")
    for outcome, reason, exit_code in (
        ("PASS", "ALL_REQUIRED_CASES_PASSED", 1),
        ("TEST_FAILURE", "REQUIRED_CASE_ASSERTION_FAILED", 0),
        ("TEST_FAILURE", "REQUIRED_CASE_ASSERTION_FAILED", 124),
        ("UNKNOWN", "GATE_RESULT_UNCLASSIFIED", 130),
        ("ENVIRONMENT_FAILURE", "GATE_REPORT_FAILED", 0),
        ("PASS", "GATE_REPORT_FAILED", 0),
        ("TEST_FAILURE", "UNKNOWN_TOKEN", 1),
    ):
        assert report.main([
            "final-result", "--directory", str(fresh),
            "--outcome", outcome, "--reason-code", reason,
            "--exit-code", str(exit_code),
        ]) == 1
        assert not (fresh / "result.json").exists()


@pytest.mark.parametrize(("kwargs", "expected"), [
    ({"status": 0, "cleanup_failed": True, "artifact_dir_set": True},
     ("ENVIRONMENT_FAILURE", "GATE_CLEANUP_FAILED", 1)),
    ({"status": 0, "cleanup_failed": True, "artifact_dir_set": False},
     ("NONE", "NONE", 1)),
    ({"status": 0, "interrupted_signal": True, "artifact_dir_set": True},
     ("ENVIRONMENT_FAILURE", "GATE_SIGNALED", 130)),
    ({"status": 124, "artifact_dir_set": True},
     ("ENVIRONMENT_FAILURE", "GATE_TIMEOUT", 124)),
    ({"status": 126, "artifact_dir_set": True},
     ("ENVIRONMENT_FAILURE", "GATE_PROCESS_FAILURE", 126)),
    ({"status": 130, "artifact_dir_set": True},
     ("ENVIRONMENT_FAILURE", "GATE_SIGNALED", 130)),
    ({"status": 1, "read_failed": True, "artifact_dir_set": True,
      "pytest_started": False},
     ("ENVIRONMENT_FAILURE", "GATE_PREREQUISITE_FAILED", 1)),
    ({"status": 1, "read_failed": True, "artifact_dir_set": True,
      "pytest_started": True},
     ("ENVIRONMENT_FAILURE", "GATE_REPORT_FAILED", 1)),
    ({"status": 0, "outcome": "PASS", "reason": "ALL_REQUIRED_CASES_PASSED",
      "artifact_dir_set": True},
     ("PASS", "ALL_REQUIRED_CASES_PASSED", 0)),
    ({"status": 1, "outcome": "PASS", "reason": "ALL_REQUIRED_CASES_PASSED",
      "artifact_dir_set": True},
     ("ENVIRONMENT_FAILURE", "GATE_REPORT_FAILED", 1)),
    ({"status": 1, "outcome": "TEST_FAILURE",
      "reason": "REQUIRED_CASE_ASSERTION_FAILED", "artifact_dir_set": True},
     ("TEST_FAILURE", "REQUIRED_CASE_ASSERTION_FAILED", 1)),
    ({"status": 124, "outcome": "TEST_FAILURE",
      "reason": "REQUIRED_CASE_ASSERTION_FAILED", "artifact_dir_set": True},
     ("ENVIRONMENT_FAILURE", "GATE_TIMEOUT", 124)),
    ({"status": 130, "outcome": "UNKNOWN",
      "reason": "GATE_RESULT_UNCLASSIFIED", "artifact_dir_set": True},
     ("ENVIRONMENT_FAILURE", "GATE_SIGNALED", 130)),
    ({"status": 0, "outcome": "ENVIRONMENT_FAILURE",
      "reason": "GATE_PREREQUISITE_FAILED", "artifact_dir_set": True},
     ("ENVIRONMENT_FAILURE", "GATE_PREREQUISITE_FAILED", 1)),
    ({"status": 0, "artifact_dir_set": False}, ("NONE", "NONE", 0)),
])
def test_resolve_final_status_maps_reporter_cleanup_and_signal_contract(
    kwargs, expected,
):
    values = {
        "outcome": "", "reason": "", "read_failed": False,
        "artifact_dir_set": False, "pytest_started": False,
        "cleanup_failed": False, "interrupted_signal": False,
    }
    values.update(kwargs)
    assert report.resolve_final_status(
        values.pop("status"),
        outcome=values.pop("outcome"),
        reason=values.pop("reason"),
        **values,
    ) == expected


def test_resolve_final_cli_round_trip(tmp_path, capsys):
    assert report.main([
        "resolve-final", "--status", "1", "--outcome", "UNKNOWN",
        "--reason", "GATE_RESULT_UNCLASSIFIED", "--read-failed", "0",
        "--artifact-dir-set", "1", "--pytest-started", "1",
        "--cleanup-failed", "0", "--interrupted-signal", "0",
    ]) == 0
    assert capsys.readouterr().out.strip() == "UNKNOWN GATE_RESULT_UNCLASSIFIED 1"
    assert report.main([
        "resolve-final", "--status", "1", "--outcome", "", "--reason", "",
        "--read-failed", "1", "--artifact-dir-set", "1", "--pytest-started", "0",
        "--cleanup-failed", "0", "--interrupted-signal", "0",
    ]) == 0
    assert capsys.readouterr().out.strip() == (
        "ENVIRONMENT_FAILURE GATE_PREREQUISITE_FAILED 1"
    )


def test_native_diagnostic_plugin_and_reporter_sanitize_assertion_secrets(tmp_path, capsys):
    """A synthetic failing test's secret prose/assertion never persists."""
    case = tmp_path / "case"
    scripts = case / "scripts"
    tests_dir = case / "tests"
    scripts.mkdir(parents=True)
    tests_dir.mkdir()
    for module in (
        "fixture_gate.py",
        "fixture_e2e_diagnostics.py",
        "fixture_e2e_schema.py",
        "fixture_e2e_report.py",
        "fixture_child_diagnostics.py",
        "fixture_native_schema.py",
        "fixture_native_report.py",
    ):
        shutil.copyfile(ROOT / "scripts" / module, scripts / module)
    (case / "pytest.ini").write_text(
        "[pytest]\nmarkers =\n    native_fixture_cli: synthetic\n",
        encoding="utf-8",
    )
    (tests_dir / "test_gate_case.py").write_text(
        textwrap.dedent("""\
            def test_secret_assertion():
                print("raw-stdout-secret-sentinel")
                assert False, "secret-assertion-sentinel hidden"
        """),
        encoding="utf-8",
    )
    diagnostics = case / "diagnostics"
    diagnostics.mkdir(mode=0o700)
    diagnostics.chmod(0o700)
    junit = case / "junit.xml"
    environment = dict(os.environ)
    environment["PYTHONPATH"] = str(scripts)
    completed = subprocess.run(
        [
            sys.executable, "-m", "pytest", "-q", "-o", "addopts=",
            "-o", "junit_logging=no", "--show-capture=no",
            "--strict-markers", "-p", "fixture_gate",
            "-p", "fixture_e2e_diagnostics",
            "--fixture-diagnostic-dir", str(diagnostics),
            "--fixture-required-test", "tests/test_gate_case.py::test_secret_assertion",
            f"--junitxml={junit}", "tests/test_gate_case.py",
        ],
        cwd=case, env=environment, capture_output=True, text=True, timeout=60,
    )
    assert completed.returncode == 1
    assert "raw-stdout-secret-sentinel" not in completed.stdout + completed.stderr
    assert "secret-assertion-sentinel" not in completed.stdout + completed.stderr
    evidence = case / "evidence"
    evidence.mkdir(mode=0o700)
    evidence.chmod(0o700)
    observations = case / "observations"
    observations.mkdir(mode=0o700)
    observations.chmod(0o700)
    sidecar = _default_observation(CASE_NAMES[0], contract="SATISFIED")
    sidecar["case_id"] = "test_secret_assertion"
    _write_private_json(observations / "test_secret_assertion.json", sidecar)
    classification = case / "classification.json"
    assert report.main([
        "--diagnostics", str(diagnostics),
        "--observations", str(observations),
        "--classification", str(classification),
        str(evidence), str(junit), "1",
        "tests/test_gate_case.py::test_secret_assertion",
    ]) == 1
    assert json.loads(classification.read_text())["outcome"] == "TEST_FAILURE"
    reporter_output = capsys.readouterr()
    persisted = "\n".join(
        path.read_text(encoding="utf-8")
        for path in evidence.iterdir()
        if path.is_file()
    )
    for secret in (
        "raw-stdout-secret-sentinel",
        "secret-assertion-sentinel",
        "secret-failure",
    ):
        assert secret not in persisted
        assert secret not in reporter_output.out + reporter_output.err


def test_native_gate_script_declares_private_protocol_and_host_wiring():
    script = (ROOT / "scripts" / "qualify-native-coding-fixtures.sh").read_text(
        encoding="utf-8",
    )
    required = (
        "tests/test_fixture_native_cli.py::test_native_codex_positive_probe",
        "tests/test_fixture_native_cli.py::test_native_codex_missing_marker_fails_while_host_ready",
        "tests/test_fixture_native_cli.py::test_native_codex_network_denial_fails_while_host_ready",
        "tests/test_fixture_native_cli.py::test_native_pi_positive_probe",
        "tests/test_fixture_native_cli.py::test_native_pi_missing_marker_fails_while_host_ready",
        "tests/test_fixture_native_cli.py::test_native_pi_closed_port_fails_while_host_ready",
    )
    for nodeid in required:
        assert nodeid in script
    assert "[[ -v CODEGRINDER_CHECK_ARTIFACT_DIR ]]" in script
    assert "select-evidence --supplied-set 1 --supplied \"$artifact_dir\"" in script
    assert "select-evidence --supplied-set 0" in script
    assert script.index("[[ -v CODEGRINDER_CHECK_ARTIFACT_DIR ]]") < script.index(
        'command -v "$PODMAN"',
    )
    assert script.index("select-evidence --supplied-set 1") < script.index(
        'command -v "$PODMAN"',
    )
    assert script.index("unset CODEGRINDER_CHECK_ARTIFACT_DIR") < script.index(
        "uv run --no-sync pytest",
    )
    assert "export CODEGRINDER_CHECK_ARTIFACT_DIR" not in script
    assert "CODEGRINDER_NATIVE_OBSERVATION_DIR=\"$observations\"" in script
    for fragment in (
        "-o junit_logging=no",
        "--show-capture=no",
        "-p fixture_gate",
        "-p fixture_e2e_diagnostics",
        "--fixture-diagnostic-dir",
        "--junitxml=",
        "--diagnostics",
        "--observations",
        "fixture_native_report.py",
        "classification-read",
        "resolve-final",
        "final-result",
    ):
        assert fragment in script
    helper = (ROOT / "scripts" / "fixture_native_report.py").read_text(
        encoding="utf-8",
    )
    for reason in ("GATE_CLEANUP_FAILED", "GATE_PREREQUISITE_FAILED"):
        assert reason in helper
    assert "command -v codex >/dev/null 2>&1" in script
    assert "command -v pi >/dev/null 2>&1" in script
    assert "codex login status >/dev/null 2>&1" in script
    assert "pi auth check --provider deepseek --model deepseek-flash --json" in script
    assert "podman version 4.9.3" in script
    assert "69bd3c4d8d79b74723bfd68c9fbd9085155d4d4b44a5a136d87502f3075cc68c" in script


def test_native_reporter_rejects_malformed_sidecar_schema_and_diagnostics(tmp_path):
    target = CASE_NAMES[0]
    # Structurally valid JSON but closed schema violation.
    observation = _default_observation(target)
    observation["subcalls"][0]["command"] = "RAW_COMMAND_TEXT"
    evidence, work, diagnostics_dir, observations_dir, junit, classification = _prepare(
        tmp_path / "schema",
    )
    _write_private_json(observations_dir / f"{target}.json", observation)
    assert report.main([
        "--diagnostics", str(diagnostics_dir),
        "--observations", str(observations_dir),
        "--classification", str(classification),
        str(evidence), str(junit), "0", *REQUIRED,
    ]) == 1
    assert json.loads(classification.read_text()) == {
        "version": 1,
        "outcome": "ENVIRONMENT_FAILURE",
        "reason_code": "GATE_REPORT_FAILED",
    }
    # Malformed diagnostics record.
    evidence, work, diagnostics_dir, observations_dir, junit, classification = _prepare(
        tmp_path / "diag",
    )
    bad_diag = diagnostics_dir / f"{target}.call.json"
    bad_diag.write_text("{not-json\n", encoding="utf-8")
    bad_diag.chmod(0o600)
    assert report.main([
        "--diagnostics", str(diagnostics_dir),
        "--observations", str(observations_dir),
        "--classification", str(classification),
        str(evidence), str(junit), "0", *REQUIRED,
    ]) == 1
    assert json.loads(classification.read_text()) == {
        "version": 1,
        "outcome": "ENVIRONMENT_FAILURE",
        "reason_code": "GATE_REPORT_FAILED",
    }
