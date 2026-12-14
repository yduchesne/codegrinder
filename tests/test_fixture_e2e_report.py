"""Deterministic tests for the fixture VERIFY end-to-end gate reporter."""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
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


report = _load("fixture_e2e_report", "fixture_e2e_report.py")
diagnostics = _load("fixture_e2e_diagnostics", "fixture_e2e_diagnostics.py")

NODE_ONE = "tests/test_fixture_verify_e2e.py::test_e1_owned_verify_order_and_independence"
NODE_TWO = "tests/test_fixture_verify_e2e.py::test_e2_borrowed_fresh_namespace"
CLASSNAME = "tests.test_fixture_verify_e2e"
NAME_ONE = "test_e1_owned_verify_order_and_independence"
NAME_TWO = "test_e2_borrowed_fresh_namespace"
SOURCE_FILE = "tests/test_fixture_verify_e2e.py"
SANITIZER_SENTINEL = "secret-sanitizer-sentinel"


def _write_junit(path: Path, cases: list[tuple[str, str, float]]) -> None:
    body = []
    for name, state, seconds in cases:
        if state == "pass":
            content = ""
        elif state == "fail":
            content = '<failure message="boom">secret failure text</failure>'
        elif state == "error":
            content = '<error message="boom">secret failure text</error>'
        elif state == "skip":
            content = '<skipped type="pytest.skip" message="not qualified" />'
        elif state == "xfail":
            content = '<skipped type="pytest.xfail" message="" />'
        else:
            raise AssertionError(state)
        body.append(
            f'<testcase classname="{CLASSNAME}" name="{name}" time="{seconds}">'
            f"{content}</testcase>"
        )
    path.write_text(
        "<testsuites><testsuite>" + "".join(body) + "</testsuite></testsuites>",
        encoding="utf-8",
    )


def _diagnostic_body(
    base_node_id: str, base_phase: str, **overrides: object,
) -> dict[str, object]:
    case_id = base_node_id.rsplit("::", 1)[-1]
    body: dict[str, object] = {
        "case_id": case_id,
        "node_id": base_node_id,
        "phase": base_phase,
        "exception_type": "AssertionError" if base_phase == "call" else "RuntimeError",
        "reason": "assert value ==" if base_phase == "call" else "raise RuntimeError ( )",
        "location": "repository",
        "file": SOURCE_FILE,
        "line": 10,
        "frames": [{"file": SOURCE_FILE, "line": 10}],
        "fixture_phase": None,
        "error_code": None,
    }
    body.update(overrides)
    return body


def _write_body(directory: Path, name: str, body: dict[str, object]) -> Path:
    directory.mkdir(mode=0o700, exist_ok=True)
    directory.chmod(0o700)
    path = directory / name
    path.write_text(json.dumps(body, sort_keys=True) + "\n", encoding="utf-8")
    path.chmod(0o600)
    return path


def _write_diagnostic(
    directory: Path, node_id: str, phase: str, *, name: str | None = None,
    **overrides: object,
) -> Path:
    body = _diagnostic_body(node_id, phase, **overrides)
    return _write_body(
        directory, name or f"{body['case_id']}.{phase}.json", body,
    )


def _run_plugin(
    tmp_path: Path, source: str, required: list[str], *,
    diagnostic_dir: Path | None = None,
) -> tuple[subprocess.CompletedProcess[str], Path, Path]:
    test_file = tmp_path / "test_gate_case.py"
    test_file.write_text(source, encoding="utf-8")
    directory = diagnostic_dir or (tmp_path / "diagnostics")
    if directory == tmp_path / "diagnostics":
        directory.mkdir(mode=0o700)
        directory.chmod(0o700)
    junit = tmp_path / "junit.xml"
    environment = dict(os.environ)
    environment["PYTHONPATH"] = (
        str(SCRIPTS)
        + (os.pathsep + environment["PYTHONPATH"] if environment.get("PYTHONPATH") else "")
    )
    command = [
        sys.executable, "-m", "pytest", "-q", "-o", "addopts=",
        "-o", "junit_logging=no", "--show-capture=no", "--strict-markers",
        "-p", "fixture_gate", "-p", "fixture_e2e_diagnostics",
        "--fixture-diagnostic-dir", str(directory),
        "--junitxml", str(junit),
    ]
    for name in required:
        command.extend(["--fixture-required-test", f"test_gate_case.py::{name}"])
    command.append(str(test_file))
    result = subprocess.run(
        command, capture_output=True, text=True, cwd=tmp_path, env=environment,
        timeout=120,
    )
    return result, junit, directory


def test_reporter_maps_exact_junit_ids_and_preserves_individual_pass(tmp_path):
    junit = tmp_path / "junit.xml"
    _write_junit(junit, [(NAME_ONE, "pass", 1.5), (NAME_TWO, "fail", 2.0)])
    outcomes, duplicates = report.read_outcomes(junit, (NODE_ONE, NODE_TWO))
    assert duplicates == set()
    assert outcomes[NODE_ONE] == ("pass", 1.5)
    assert outcomes[NODE_TWO] == ("fail", 2.0)
    receipts = report.build_receipts((NODE_ONE, NODE_TWO), outcomes, duplicates, 1)
    assert [receipt.status for receipt in receipts] == ["pass", "fail"]
    assert receipts[1].diagnostic_unavailable
    assert not report.gate_passed(receipts, 1)


def test_reporter_propagates_nonzero_aggregate_even_when_all_cases_pass(tmp_path):
    junit = tmp_path / "junit.xml"
    _write_junit(junit, [(NAME_ONE, "pass", 1.0), (NAME_TWO, "pass", 1.0)])
    outcomes, duplicates = report.read_outcomes(junit, (NODE_ONE, NODE_TWO))
    receipts = report.build_receipts((NODE_ONE, NODE_TWO), outcomes, duplicates, 1)
    assert [receipt.status for receipt in receipts] == ["pass", "pass"]
    assert not report.gate_passed(receipts, 1)
    assert report.gate_passed(receipts, 0)


@pytest.mark.parametrize(("state", "expected"), [
    ("skip", "skip"),
    ("xfail", "xfail"),
    ("error", "error"),
    ("fail", "fail"),
])
def test_reporter_never_treats_non_passing_results_as_pass(tmp_path, state, expected):
    junit = tmp_path / "junit.xml"
    _write_junit(junit, [(NAME_ONE, state, 1.0)])
    outcomes, duplicates = report.read_outcomes(junit, (NODE_ONE,))
    receipts = report.build_receipts((NODE_ONE,), outcomes, duplicates, 0)
    assert receipts[0].status == expected
    assert not report.gate_passed(receipts, 0)


def test_reporter_reports_missing_duplicate_and_bounded_cases(tmp_path):
    junit = tmp_path / "junit.xml"
    _write_junit(junit, [(NAME_ONE, "pass", 999999), (NAME_ONE, "pass", 1.0)])
    outcomes, duplicates = report.read_outcomes(junit, (NODE_ONE, NODE_TWO))
    assert duplicates == {NODE_ONE}
    assert outcomes[NODE_ONE][1] == report.MAX_DURATION_SECONDS
    receipts = report.build_receipts((NODE_ONE, NODE_TWO), outcomes, duplicates, 0)
    assert [receipt.status for receipt in receipts] == ["duplicate", "not-run"]
    assert all(receipt.diagnostic_unavailable for receipt in receipts)
    assert not report.gate_passed(receipts, 0)


@pytest.mark.parametrize("payload", [
    "",
    "<testsuites>",
    "<testsuites />",
    '<testsuites><testsuite><testcase classname="tests.module" time="1" />'
    "</testsuite></testsuites>",
])
def test_reporter_rejects_unusable_junit_documents(tmp_path, payload):
    junit = tmp_path / "junit.xml"
    junit.write_text(payload, encoding="utf-8")
    with pytest.raises(report.ReportError):
        report.read_outcomes(junit, (NODE_ONE,))


def test_reporter_rejects_an_empty_required_set(tmp_path):
    junit = tmp_path / "junit.xml"
    _write_junit(junit, [(NAME_ONE, "pass", 1.0)])
    with pytest.raises(report.ReportError):
        report.read_outcomes(junit, ())


def test_reporter_cli_retains_safe_diagnostics_and_never_copies_junit_text(
    tmp_path, capsys,
):
    evidence = tmp_path / "evidence"
    diagnostics_dir = tmp_path / "diagnostics"
    junit = tmp_path / "junit.xml"
    _write_junit(junit, [(NAME_ONE, "pass", 1.25), (NAME_TWO, "fail", 2.5)])
    _write_diagnostic(diagnostics_dir, NODE_TWO, "call")
    result = report.main([
        "--diagnostics", str(diagnostics_dir),
        str(evidence), str(junit), "1", NODE_ONE, NODE_TWO,
    ])
    assert result == 1
    assert sorted(path.name for path in evidence.iterdir()) == [
        "case-01.json", "case-02.json", "summary.json",
    ]
    first = json.loads((evidence / "case-01.json").read_text())
    second = json.loads((evidence / "case-02.json").read_text())
    summary = json.loads((evidence / "summary.json").read_text())
    assert first == {
        "case_id": NAME_ONE, "status": "pass", "duration_seconds": 1.25,
    }
    assert second["case_id"] == NAME_TWO
    assert second["status"] == "fail"
    assert second["duration_seconds"] == 2.5
    assert second["diagnostic"] == {
        "status": "AVAILABLE",
        "phase": "call",
        "exception_type": "AssertionError",
        "reason": "assert value ==",
        "location": "repository",
        "file": SOURCE_FILE,
        "line": 10,
        "frames": [{"file": SOURCE_FILE, "line": 10}],
        "fixture_phase": None,
        "error_code": None,
    }
    assert [item["status"] for item in summary] == ["pass", "fail"]
    retained = "\n".join(
        path.read_text(encoding="utf-8") for path in evidence.iterdir()
    )
    assert "secret" not in retained
    assert "failure" not in retained
    assert all(path.stat().st_mode & 0o077 == 0 for path in evidence.iterdir())
    captured = capsys.readouterr()
    assert "diagnostic=phase=call" in captured.out
    assert "secret" not in captured.out


def test_reporter_cli_returns_nonzero_without_junit(tmp_path):
    evidence = tmp_path / "evidence"
    diagnostics_dir = tmp_path / "diagnostics"
    diagnostics_dir.mkdir(mode=0o700)
    diagnostics_dir.chmod(0o700)
    result = report.main([
        "--diagnostics", str(diagnostics_dir),
        str(evidence), str(tmp_path / "missing.xml"), "0", NODE_ONE,
    ])
    assert result == 1
    receipt = json.loads((evidence / "case-01.json").read_text())
    assert receipt["status"] == "not-run"
    assert receipt["diagnostic"] == {"status": "DIAGNOSTIC_UNAVAILABLE"}


def test_reporter_requires_diagnostics_and_fails_closed(tmp_path, capsys):
    evidence = tmp_path / "evidence"
    junit = tmp_path / "junit.xml"
    _write_junit(junit, [(NAME_ONE, "pass", 1.0)])
    assert report.main([str(evidence), str(junit), "0", NODE_ONE]) == 1
    assert "diagnostic directory is unavailable" in capsys.readouterr().err
    assert json.loads((evidence / "case-01.json").read_text())["status"] == "pass"


def test_reporter_missing_and_malformed_diagnostics_are_unavailable(tmp_path):
    junit = tmp_path / "junit.xml"
    _write_junit(junit, [(NAME_ONE, "fail", 1.0)])
    empty = tmp_path / "empty"
    empty.mkdir(mode=0o700)
    empty.chmod(0o700)
    outcomes, duplicates = report.read_outcomes(junit, (NODE_ONE,))
    receipts = report.build_receipts((NODE_ONE,), outcomes, duplicates, 1, {})
    assert receipts[0].diagnostic is None
    assert receipts[0].diagnostic_unavailable

    malformed = tmp_path / "malformed"
    _write_body(
        malformed, "bad.json",
        _diagnostic_body(NODE_ONE, "call", phase="not-a-phase"),
    )
    with pytest.raises(report.ReportError):
        report.read_diagnostics(malformed, (NODE_ONE,))
    evidence = tmp_path / "evidence"
    assert report.main([
        "--diagnostics", str(malformed), str(evidence), str(junit), "1", NODE_ONE,
    ]) == 1
    receipt = json.loads((evidence / "case-01.json").read_text())
    assert receipt["diagnostic"] == {"status": "DIAGNOSTIC_UNAVAILABLE"}


@pytest.mark.parametrize(("name", "overrides"), [
    ("foreign.json", {"node_id": "tests/other.py::test_other"}),
    ("path.json", {"file": "../secret.py"}),
    ("root.json", {"file": "private/secret.py"}),
    ("type.json", {"exception_type": "SecretException"}),
    ("phase.json", {"fixture_phase": "NOT_A_PHASE"}),
    ("code.json", {"error_code": "SECRET_CODE"}),
    ("line.json", {"line": 0}),
    ("frames.json", {"frames": []}),
    ("reason.json", {"reason": "line\nwith\nnewline"}),
])
def test_reporter_rejects_malformed_or_foreign_diagnostics(tmp_path, name, overrides):
    diagnostics_dir = tmp_path / "diagnostics"
    _write_body(
        diagnostics_dir, name, _diagnostic_body(NODE_ONE, "call", **overrides),
    )
    with pytest.raises(report.ReportError):
        report.read_diagnostics(diagnostics_dir, (NODE_ONE,))


def test_reporter_rejects_duplicate_unsafe_and_nonprivate_records(tmp_path):
    duplicate = tmp_path / "duplicate"
    _write_diagnostic(duplicate, NODE_ONE, "call")
    _write_diagnostic(duplicate, NODE_ONE, "call", name="copy.json")
    with pytest.raises(report.ReportError):
        report.read_diagnostics(duplicate, (NODE_ONE,))

    symlinked = tmp_path / "symlinked"
    symlinked.mkdir(mode=0o700)
    symlinked.chmod(0o700)
    target = _write_diagnostic(tmp_path / "target", NODE_ONE, "call")
    (symlinked / "link.json").symlink_to(target)
    with pytest.raises(report.ReportError):
        report.read_diagnostics(symlinked, (NODE_ONE,))

    nonprivate = tmp_path / "nonprivate"
    path = _write_diagnostic(nonprivate, NODE_ONE, "call")
    path.chmod(0o644)
    with pytest.raises(report.ReportError):
        report.read_diagnostics(nonprivate, (NODE_ONE,))


def test_reporter_propagates_timeout_aggregate_status(tmp_path):
    evidence = tmp_path / "evidence"
    diagnostics_dir = tmp_path / "diagnostics"
    diagnostics_dir.mkdir(mode=0o700)
    diagnostics_dir.chmod(0o700)
    junit = tmp_path / "junit.xml"
    _write_junit(junit, [(NAME_ONE, "pass", 1.0)])
    result = report.main([
        "--diagnostics", str(diagnostics_dir),
        str(evidence), str(junit), "124", NODE_ONE,
    ])
    assert result == 124
    assert json.loads((evidence / "case-01.json").read_text())["status"] == "pass"


def test_diagnostics_plugin_retains_safe_failure_and_reporter_consumes_it(
    tmp_path, capsys,
):
    source = (
        "def test_passes():\n"
        "    assert True\n"
        "\n"
        "def test_fails():\n"
        "    secret_local = 'secret-sentinel-local'\n"
        "    print('secret-sentinel-stdout')\n"
        "    assert secret_local == 'secret-sentinel-message'\n"
    )
    result, junit, diagnostics_dir = _run_plugin(
        tmp_path, source, ["test_passes", "test_fails"],
    )
    assert result.returncode != 0
    assert "secret-sentinel" not in result.stdout
    assert "secret-sentinel" not in result.stderr
    assert "secret-sentinel" not in junit.read_text(encoding="utf-8")
    record = json.loads(
        (diagnostics_dir / "test_fails.call.json").read_text(encoding="utf-8")
    )
    assert record["case_id"] == "test_fails"
    assert record["phase"] == "call"
    assert record["exception_type"] == "AssertionError"
    assert record["location"] == "fallback"
    assert record["file"] == "test_gate_case.py"
    assert record["line"] > 0
    assert "secret-sentinel" not in json.dumps(record)

    evidence = tmp_path / "evidence"
    required = [
        "test_gate_case.py::test_passes",
        "test_gate_case.py::test_fails",
    ]
    report_result = report.main([
        "--diagnostics", str(diagnostics_dir),
        str(evidence), str(junit), str(result.returncode), *required,
    ])
    assert report_result != 0
    passing = json.loads((evidence / "case-01.json").read_text())
    failing = json.loads((evidence / "case-02.json").read_text())
    assert passing["status"] == "pass"
    assert "diagnostic" not in passing
    assert failing["status"] == "fail"
    assert failing["diagnostic"]["status"] == "AVAILABLE"
    assert "diagnostic" not in json.loads(  # the old status-only receipt shape
        json.dumps({key: value for key, value in failing.items() if key != "diagnostic"})
    )
    captured = capsys.readouterr()
    assert "DIAGNOSTIC_UNAVAILABLE" not in captured.out
    assert "diagnostic=phase=call" in captured.out
    assert "secret-sentinel" not in captured.out
    retained = "\n".join(
        path.read_text(encoding="utf-8") for path in evidence.iterdir()
    )
    assert "secret-sentinel" not in retained


def test_diagnostics_plugin_reports_each_failed_phase(tmp_path):
    source = (
        "import pytest\n"
        "\n"
        "@pytest.fixture\n"
        "def broken_setup():\n"
        "    raise ValueError('secret-setup-message')\n"
        "\n"
        "@pytest.fixture\n"
        "def broken_teardown():\n"
        "    yield\n"
        "    raise RuntimeError('secret-teardown-message')\n"
        "\n"
        "def test_setup(broken_setup):\n"
        "    assert True\n"
        "\n"
        "def test_call():\n"
        "    assert False, 'secret-call-message'\n"
        "\n"
        "def test_teardown(broken_teardown):\n"
        "    assert True\n"
    )
    required = ["test_setup", "test_call", "test_teardown"]
    result, junit, diagnostics_dir = _run_plugin(tmp_path, source, required)
    assert result.returncode != 0
    assert "secret-" not in result.stdout
    assert "secret-" not in result.stderr
    junit_text = junit.read_text(encoding="utf-8")
    assert "secret-" not in junit_text
    assert "<failure" in junit_text
    assert "<error" in junit_text
    records = {
        path.name: json.loads(path.read_text(encoding="utf-8"))
        for path in diagnostics_dir.iterdir()
    }
    assert records["test_setup.setup.json"]["phase"] == "setup"
    assert records["test_call.call.json"]["phase"] == "call"
    assert records["test_teardown.teardown.json"]["phase"] == "teardown"
    assert all("secret-" not in json.dumps(record) for record in records.values())


def test_diagnostics_plugin_retains_only_validated_fixture_lifecycle_fields(tmp_path):
    source = (
        "class FixtureCleanupError(RuntimeError):\n"
        "    def __init__(self):\n"
        "        self.code = 'FIXTURE_CLEANUP_INCOMPLETE'\n"
        "        self.phase = 'QUIESCING'\n"
        "        super().__init__('secret-typed-message')\n"
        "\n"
        "def test_typed_failure():\n"
        "    raise FixtureCleanupError()\n"
        "\n"
        "class SecretFailure(RuntimeError):\n"
        "    def __init__(self):\n"
        "        self.code = 'SECRET_ERROR_CODE'\n"
        "        self.phase = 'SECRET_PHASE'\n"
        "        super().__init__('secret-typed-message')\n"
        "\n"
        "def test_unlisted_failure():\n"
        "    raise SecretFailure()\n"
    )
    required = ["test_typed_failure", "test_unlisted_failure"]
    result, junit, diagnostics_dir = _run_plugin(tmp_path, source, required)
    assert result.returncode != 0
    typed = json.loads(
        (diagnostics_dir / "test_typed_failure.call.json").read_text(encoding="utf-8")
    )
    unlisted = json.loads(
        (diagnostics_dir / "test_unlisted_failure.call.json").read_text(encoding="utf-8")
    )
    assert typed["fixture_phase"] == "QUIESCING"
    assert typed["error_code"] == "FIXTURE_CLEANUP_INCOMPLETE"
    assert unlisted["exception_type"] == "OTHER_EXCEPTION"
    assert unlisted["fixture_phase"] is None
    assert unlisted["error_code"] is None
    assert "SECRET_" not in json.dumps([typed, unlisted])
    assert "secret-typed-message" not in junit.read_text(encoding="utf-8")


def test_diagnostics_producer_failure_stays_a_safe_failed_gate(tmp_path):
    source = "def test_fails():\n    raise AssertionError('secret-producer-message')\n"
    blocked = tmp_path / "not-a-directory"
    blocked.write_text("occupied", encoding="utf-8")
    result, _junit, _directory = _run_plugin(
        tmp_path, source, ["test_fails"], diagnostic_dir=blocked,
    )
    assert result.returncode != 0
    assert "DIAGNOSTIC_PRODUCER_FAILED" in result.stdout + result.stderr
    assert "secret-producer-message" not in result.stdout + result.stderr


def test_sanitized_statement_removes_literals_and_ignores_locals():
    source_lines = (ROOT / "tests" / "test_fixture_e2e_report.py").read_text(
        encoding="utf-8",
    ).splitlines()
    line_number = next(
        index for index, line in enumerate(source_lines, start=1)
        if line.startswith("SANITIZER_SENTINEL = ")
    )
    reason = diagnostics._sanitized_statement(
        "tests/test_fixture_e2e_report.py", line_number,
    )
    assert reason is not None
    assert "SANITIZER_SENTINEL" in reason
    assert SANITIZER_SENTINEL not in reason


def test_gate_script_declares_private_diagnostics_and_bounded_runtime():
    script = (ROOT / "scripts" / "qualify-fixtures-e2e.sh").read_text()
    assert "MAX_OVERRIDE_SECONDS=7100" in script
    assert "gate_limit <= MAX_OVERRIDE_SECONDS" in script
    assert "run_bounded_reserved" in script
    assert "-p fixture_e2e_diagnostics" in script
    assert "--fixture-diagnostic-dir" in script
    assert "--diagnostics" in script
    assert "junit_logging=no" in script
    assert "--show-capture=no" in script
    assert "private_evidence" in script
    assert "the evidence directory must be empty" in script
    assert 'find "$target" -mindepth 1 -maxdepth 1' in script
    assert 'rm -f "$evidence"/case-' not in script
    assert 'timeout --kill-after=5 "$MAX_PHASE_SECONDS"' in script
