"""Deterministic tests for the fixture VERIFY end-to-end gate reporter."""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import textwrap
import types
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
child_diagnostics = _load("fixture_child_diagnostics", "fixture_child_diagnostics.py")

NODE_ONE = "tests/test_fixture_verify_e2e.py::test_e1_owned_verify_order_and_independence"
NODE_TWO = "tests/test_fixture_verify_e2e.py::test_e2_borrowed_fresh_namespace"
CLASSNAME = "tests.test_fixture_verify_e2e"
NAME_ONE = "test_e1_owned_verify_order_and_independence"
NAME_TWO = "test_e2_borrowed_fresh_namespace"
SOURCE_FILE = "tests/test_fixture_verify_e2e.py"
SANITIZER_SENTINEL = "secret-sanitizer-sentinel"
REQUIRED_CASE_NAMES = (
    "test_e1_owned_verify_order_and_independence",
    "test_e2_borrowed_fresh_namespace",
    "test_e3_missing_prerequisite_blocks_checks",
    "test_e4_occupied_namespace_blocks_checks",
    "test_e5_wrong_credentials_blocks_checks",
    "test_e6_cleanup_failure_propagates",
    "test_e7_gate_rejects_missing_skipped_xfailed_empty",
    "test_h8_workflow_code_and_fresh_ordered_verify_two_owned_fixtures",
    "test_h9_verify_negative_replan_fixup_and_fresh_verify",
    "test_h10_cancellation_before_and_after_launch",
    "test_h11_crash_restart_boundaries_and_foreign_control",
    "test_h12_verify_result_recovery_and_altered_evidence",
    "test_h13_changed_inputs_and_missing_original_pin",
    "test_h14_workflow_cancellation_before_and_after_launch",
    "test_s15_standalone_owned_check_and_cleanup",
    "test_s16_standalone_start_status_restart_stop",
    "test_s17_standalone_multi_failure_and_recovery",
    "test_s18_standalone_workflow_noninterference",
    "test_s19_standalone_external_probe_only",
    "test_s20_standalone_crash_and_foreign_refusal",
    "test_n21_installed_codex_complete_owned_workflow",
    "test_n22_installed_pi_complete_owned_workflow",
    "test_p23_public_run_installed_codex",
    "test_p24_public_run_installed_pi",
    "test_p25_public_resume_retained_and_crash_continuation",
    "test_p26_public_borrowed_rustfs_fresh_namespace_and_controls",
    "test_p27_public_standalone_owned_lifecycle_and_noninterference",
    "test_p28_public_cancellation_crash_reconciliation_refusals",
    "test_p29_public_fail_closed_guards_and_secret_free_diagnostics",
    "test_c30_fixture_free_attempt_capture",
    "test_c31_fixture_attempt_capture",
    "test_c32_capture_restart_and_second_interruption",
    "test_c33_capture_evidence_refusals",
)
REQUIRED_NODE_IDS = tuple(
    f"tests/test_fixture_verify_e2e.py::{name}" for name in REQUIRED_CASE_NAMES
)


def _raise_repository_cause():
    secret_cause_value = "secret-cause-repository-literal"
    raise RuntimeError(secret_cause_value)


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


def _cause_body(**overrides: object) -> dict[str, object]:
    body: dict[str, object] = {
        "exception_type": "RuntimeError",
        "reason": "raise RuntimeError",
        "location": "repository",
        "file": SOURCE_FILE,
        "line": 20,
        "frames": [{"file": SOURCE_FILE, "line": 20}],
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


@pytest.mark.parametrize("value", [
    "", "-0", "+0", "00", "01", " 0", "0 ", "0x0", "\u0662", "256",
])
def test_reporter_cli_rejects_noncanonical_aggregate_status(
    tmp_path, capsys, value,
):
    evidence = tmp_path / "evidence"
    diagnostics_dir = tmp_path / "diagnostics"
    diagnostics_dir.mkdir(mode=0o700)
    diagnostics_dir.chmod(0o700)
    junit = tmp_path / "junit.xml"
    _write_junit(junit, [(NAME_ONE, "pass", 1.0)])
    classification = tmp_path / "classification.json"
    result = report.main([
        "--diagnostics", str(diagnostics_dir),
        "--classification", str(classification),
        str(evidence), str(junit), value, NODE_ONE,
    ])
    assert result == 1
    assert (
        "GATE REPORT FAILED: aggregate status is malformed"
        in capsys.readouterr().err
    )
    assert not evidence.exists()
    assert not classification.exists()


def test_reporter_cli_rejects_duplicate_and_missing_report_options(
    tmp_path, capsys,
):
    evidence = tmp_path / "evidence"
    diagnostics_dir = tmp_path / "diagnostics"
    diagnostics_dir.mkdir(mode=0o700)
    diagnostics_dir.chmod(0o700)
    junit = tmp_path / "junit.xml"
    _write_junit(junit, [(NAME_ONE, "pass", 1.0)])
    classification = tmp_path / "classification.json"
    duplicate_options = (
        ["--diagnostics", str(diagnostics_dir),
         "--diagnostics", str(diagnostics_dir)],
        [f"--diagnostics={diagnostics_dir}",
         "--diagnostics", str(diagnostics_dir)],
        ["--diagnostics", str(diagnostics_dir),
         "--classification", str(classification),
         "--classification", str(classification)],
    )
    for options in duplicate_options:
        result = report.main([
            *options, str(evidence), str(junit), "0", NODE_ONE,
        ])
        assert result == 1
        assert "GATE REPORT FAILED" in capsys.readouterr().err
        assert not evidence.exists()
        assert not classification.exists()
    for args in (
        ["--diagnostics", str(diagnostics_dir), str(evidence), str(junit)],
        ["--diagnostics", str(diagnostics_dir), str(evidence), str(junit), "0"],
    ):
        assert report.main(args) == 1
        assert "GATE REPORT FAILED" in capsys.readouterr().err
        assert not evidence.exists()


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


def test_33_case_registry_is_required_unique_and_rejects_every_nonpass_state(
    tmp_path,
):
    script = (ROOT / "scripts" / "qualify-fixtures-e2e.sh").read_text()
    assert len(REQUIRED_NODE_IDS) == 33
    assert len(set(REQUIRED_NODE_IDS)) == 33
    for node in REQUIRED_NODE_IDS:
        assert script.count(f'"{node}"') == 1
    junit = tmp_path / "junit.xml"
    _write_real_junit(junit, None)
    outcomes, duplicates = report.read_outcomes(junit, REQUIRED_NODE_IDS)
    assert len(outcomes) == 33 and duplicates == set()
    receipts = report.build_receipts(
        REQUIRED_NODE_IDS, outcomes, duplicates, 0, {},
    )
    assert len(receipts) == 33
    assert report.gate_passed(receipts, 0)
    for status in ("skip", "xfail", "error", "fail"):
        bad = tmp_path / f"junit-{status}.xml"
        first = REQUIRED_CASE_NAMES[0]
        cases = [
            (name, status if name == first else "pass", 0.1)
            for name in REQUIRED_CASE_NAMES
        ]
        _write_junit(bad, cases)
        bad_outcomes, bad_duplicates = report.read_outcomes(bad, REQUIRED_NODE_IDS)
        bad_receipts = report.build_receipts(
            REQUIRED_NODE_IDS, bad_outcomes, bad_duplicates, 1, {},
        )
        assert len(bad_receipts) == 33
        assert bad_receipts[0].status == status
        assert not report.gate_passed(bad_receipts, 1)
        assert not report.gate_passed(bad_receipts, 0)
    duplicate = tmp_path / "junit-duplicate.xml"
    cases = [
        (REQUIRED_CASE_NAMES[0], "pass", 0.1),
        *[(name, "pass", 0.1) for name in REQUIRED_CASE_NAMES],
    ]
    _write_junit(duplicate, cases)
    dup_outcomes, dup_duplicates = report.read_outcomes(duplicate, REQUIRED_NODE_IDS)
    assert dup_duplicates == {REQUIRED_NODE_IDS[0]}
    dup_receipts = report.build_receipts(
        REQUIRED_NODE_IDS, dup_outcomes, dup_duplicates, 0, {},
    )
    assert dup_receipts[0].status == "duplicate"
    assert not report.gate_passed(dup_receipts, 0)
    missing = tmp_path / "junit-missing.xml"
    _write_junit(missing, [(REQUIRED_CASE_NAMES[0], "pass", 0.1)])
    missing_outcomes, missing_duplicates = report.read_outcomes(
        missing, REQUIRED_NODE_IDS,
    )
    missing_receipts = report.build_receipts(
        REQUIRED_NODE_IDS, missing_outcomes, missing_duplicates, 0, {},
    )
    assert sum(item.status == "not-run" for item in missing_receipts) == 32
    assert not report.gate_passed(missing_receipts, 0)


def test_reporter_preserves_earlier_unrelated_receipt_evidence(tmp_path):
    evidence = _protocol_dir(tmp_path, "evidence")
    earlier = evidence / "earlier.json"
    earlier.write_text('{"sentinel":"earlier"}\n', encoding="utf-8")
    earlier.chmod(0o600)
    earlier_bytes = earlier.read_bytes()
    diagnostics_dir = tmp_path / "diagnostics"
    diagnostics_dir.mkdir(mode=0o700)
    diagnostics_dir.chmod(0o700)
    junit = tmp_path / "junit.xml"
    _write_junit(junit, [(NAME_ONE, "pass", 1.0)])
    assert report.main([
        "--diagnostics", str(diagnostics_dir),
        str(evidence), str(junit), "0", NODE_ONE,
    ]) == 0
    assert earlier.read_bytes() == earlier_bytes
    assert earlier.stat().st_mode & 0o077 == 0
    assert json.loads((evidence / "case-01.json").read_text())["status"] == "pass"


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
    ("process_form.json", {"process_form": "SECRET_PROCESS_FORM"}),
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


def test_diagnostics_plugin_retains_primary_assertion_and_separate_cleanup_cause(
    tmp_path, capsys,
):
    source = (
        "def test_primary_with_cleanup_cause():\n"
        "    primary = None\n"
        "    try:\n"
        "        secret_primary = 'secret-primary-expected'\n"
        "        assert secret_primary == 'secret-primary-actual'\n"
        "    except AssertionError as exc:\n"
        "        primary = exc\n"
        "    try:\n"
        "        raise RuntimeError('secret-cleanup-message')\n"
        "    except RuntimeError as cleanup:\n"
        "        assert primary is not None\n"
        "        raise primary from cleanup\n"
    )
    required = ["test_primary_with_cleanup_cause"]
    result, junit, diagnostics_dir = _run_plugin(tmp_path, source, required)
    assert result.returncode != 0
    record = json.loads(
        (diagnostics_dir / "test_primary_with_cleanup_cause.call.json").read_text(
            encoding="utf-8",
        )
    )
    assert record["exception_type"] == "AssertionError"
    assert record["reason"] == "ASSERTION_FAILED"
    assert record["cause"] == {
        "exception_type": "RuntimeError",
        "reason": "EXCEPTION_RAISED",
        "location": "fallback",
        "file": "test_gate_case.py",
        "line": record["cause"]["line"],
        "frames": [{
            "file": "test_gate_case.py",
            "line": record["cause"]["line"],
        }],
    }
    assert record["cause"]["line"] > 0
    serialized = json.dumps(record)
    assert "secret-" not in serialized
    assert "secret-" not in result.stdout + result.stderr
    assert "secret-" not in junit.read_text(encoding="utf-8")

    evidence = _protocol_dir(tmp_path, "evidence")
    work = _protocol_dir(tmp_path, "work")
    classification = work / "classification.json"
    report_result = report.main([
        "--diagnostics", str(diagnostics_dir),
        "--classification", str(classification),
        str(evidence), str(junit), str(result.returncode),
        "test_gate_case.py::test_primary_with_cleanup_cause",
    ])
    assert report_result != 0
    receipt = json.loads((evidence / "case-01.json").read_text(encoding="utf-8"))
    assert receipt["status"] == "fail"
    diagnostic = receipt["diagnostic"]
    assert diagnostic["exception_type"] == "AssertionError"
    assert diagnostic["reason"] == "ASSERTION_FAILED"
    assert diagnostic["cause"] == record["cause"]
    assert json.loads(classification.read_text(encoding="utf-8")) == {
        "version": 1,
        "outcome": "TEST_FAILURE",
        "reason_code": "REQUIRED_CASE_ASSERTION_FAILED",
    }
    captured = capsys.readouterr()
    assert "cause_exception=RuntimeError" in captured.out
    assert "cause_reason=EXCEPTION_RAISED" in captured.out
    assert "cause_location=fallback:test_gate_case.py:" in captured.out
    assert "secret-" not in captured.out


def test_diagnostics_cause_uses_repository_relative_sanitized_statement():
    try:
        _raise_repository_cause()
    except RuntimeError as cause:
        caught_cause = cause
    else:  # pragma: no cover - the helper always raises
        raise AssertionError("repository cause helper did not raise")
    outer = AssertionError("primary")
    outer.__cause__ = caught_cause
    body = diagnostics._cause_record(None, outer)
    assert body is not None
    assert body["exception_type"] == "RuntimeError"
    assert body["location"] == "repository"
    assert body["file"] == "tests/test_fixture_e2e_report.py"
    assert body["reason"] == "raise RuntimeError ( secret_cause_value )"
    assert body["line"] > 0
    assert "secret-cause-repository-literal" not in json.dumps(body)
    assert diagnostics._cause_record(None, AssertionError("no cause")) is None


@pytest.mark.parametrize(("name", "overrides"), [
    ("cause-type.json", {"cause": "not-a-dict"}),
    ("cause-missing.json", {"cause": {"exception_type": "RuntimeError"}}),
    ("cause-extra.json", {"cause": {**_cause_body(), "extra": True}}),
    ("cause-exception.json", {"cause": _cause_body(exception_type="SecretCause")}),
    ("cause-path.json", {"cause": _cause_body(file="../secret.py")}),
    ("cause-root.json", {"cause": _cause_body(file="private/secret.py")}),
    ("cause-line.json", {"cause": _cause_body(line=0)}),
    ("cause-reason.json", {"cause": _cause_body(reason="line\nwith\nnewline")}),
    ("cause-frames.json", {"cause": _cause_body(frames=[])}),
    ("cause-location.json", {"cause": _cause_body(location="elsewhere")}),
    ("cause-frame-mismatch.json", {"cause": _cause_body(
        frames=[{"file": SOURCE_FILE, "line": 21}],
    )}),
])
def test_reporter_rejects_malformed_or_foreign_cause_diagnostics(
    tmp_path, name, overrides,
):
    diagnostics_dir = tmp_path / "diagnostics"
    _write_body(
        diagnostics_dir, name, _diagnostic_body(NODE_ONE, "call", **overrides),
    )
    with pytest.raises(report.ReportError):
        report.read_diagnostics(diagnostics_dir, (NODE_ONE,))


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


def _protocol_dir(tmp_path: Path, name: str = "artifacts") -> Path:
    parent = tmp_path / f"{name}-parent"
    parent.mkdir(mode=0o700)
    parent.chmod(0o700)
    directory = parent / name
    directory.mkdir(mode=0o700)
    directory.chmod(0o700)
    return directory


def _assertion_receipts() -> list:
    diagnostic = report.Diagnostic(
        node_id=NODE_TWO, case_id=NAME_TWO, phase="call",
        exception_type="AssertionError", reason="assert value ==",
        location="repository", file=SOURCE_FILE, line=10,
        frames=((SOURCE_FILE, 10),), fixture_phase=None, error_code=None,
    )
    return [
        report.CaseReceipt(NAME_ONE, "pass", 1.0),
        report.CaseReceipt(NAME_TWO, "fail", 1.0, diagnostic),
    ]


def _pass_receipts() -> list:
    return [
        report.CaseReceipt(NAME_ONE, "pass", 1.0),
        report.CaseReceipt(NAME_TWO, "pass", 1.0),
    ]


def test_classification_maps_exit_and_receipts_to_fixed_outcomes():
    assert report.classify_gate(_pass_receipts(), 0) == report.GateClassification(
        "PASS", "ALL_REQUIRED_CASES_PASSED",
    )
    assert report.classify_gate(_assertion_receipts(), 1) == report.GateClassification(
        "TEST_FAILURE", "REQUIRED_CASE_ASSERTION_FAILED",
    )
    assert report.classify_gate(_pass_receipts(), 1) == report.GateClassification(
        "UNKNOWN", "GATE_RESULT_UNCLASSIFIED",
    )
    assert report.classify_gate(_pass_receipts(), 0) == report.GateClassification(
        "PASS", "ALL_REQUIRED_CASES_PASSED",
    )
    assert report.classify_gate(_assertion_receipts(), 0) == report.GateClassification(
        "ENVIRONMENT_FAILURE", "GATE_EVIDENCE_INVALID",
    )
    assert report.classify_gate(_assertion_receipts(), 123) == report.GateClassification(
        "TEST_FAILURE", "REQUIRED_CASE_ASSERTION_FAILED",
    )
    assert report.classify_gate(_assertion_receipts(), 124) == report.GateClassification(
        "ENVIRONMENT_FAILURE", "GATE_TIMEOUT",
    )
    for status, code in ((125, "GATE_PROCESS_FAILURE"), (126, "GATE_PROCESS_FAILURE"),
                         (127, "GATE_PROCESS_FAILURE"), (128, "GATE_SIGNALED"),
                         (130, "GATE_SIGNALED"), (143, "GATE_SIGNALED"),
                         (255, "GATE_SIGNALED"), (-9, "GATE_SIGNALED"),
                         (256, "GATE_PROCESS_FAILURE")):
        assert report.classify_gate(_assertion_receipts(), status) == report.GateClassification(
            "ENVIRONMENT_FAILURE", code,
        )
    for error, ok in (("bad junit", True), (None, False)):
        assert report.classify_gate(
            _pass_receipts(), 0, report_error=error, reporting_ok=ok,
        ) == report.GateClassification("ENVIRONMENT_FAILURE", "GATE_REPORT_FAILED")


@pytest.mark.parametrize("status", ["skip", "xfail", "error", "duplicate", "not-run"])
def test_classification_does_not_promote_nonassertion_or_incomplete_evidence(status):
    receipts = [
        report.CaseReceipt(NAME_ONE, "pass", 1.0),
        report.CaseReceipt(NAME_TWO, status, 1.0),
    ]
    assert report.classify_gate(receipts, 1) == report.GateClassification(
        "UNKNOWN", "GATE_RESULT_UNCLASSIFIED",
    )


@pytest.mark.parametrize("exception_type", ["RuntimeError", "FixtureLifecycleError"])
def test_classification_requires_verified_call_assertion_diagnostic(exception_type):
    diagnostic = report.Diagnostic(
        node_id=NODE_TWO, case_id=NAME_TWO, phase="call",
        exception_type=exception_type, reason="raise RuntimeError ( )",
        location="repository", file=SOURCE_FILE, line=10,
        frames=((SOURCE_FILE, 10),), fixture_phase=None, error_code=None,
    )
    receipts = [
        report.CaseReceipt(NAME_ONE, "pass", 1.0),
        report.CaseReceipt(NAME_TWO, "fail", 1.0, diagnostic),
    ]
    assert report.classify_gate(receipts, 1) == report.GateClassification(
        "UNKNOWN", "GATE_RESULT_UNCLASSIFIED",
    )


def _write_real_junit(path: Path, failing: str | None) -> None:
    cases = [
        (name, "fail" if name == failing else "pass", 0.5)
        for name in REQUIRED_CASE_NAMES
    ]
    _write_junit(path, cases)


@pytest.mark.parametrize((
    "label", "failing", "error_code", "aggregate_exit", "outcome", "reason_code",
), [
    (
        "pass", None, None, 0,
        "PASS", "ALL_REQUIRED_CASES_PASSED",
    ),
    (
        "missing", "test_n21_installed_codex_complete_owned_workflow",
        "FIXTURE_AGENT_RECEIPT_MISSING", 1,
        "UNKNOWN", "GATE_RESULT_UNCLASSIFIED",
    ),
    (
        "transport", "test_n21_installed_codex_complete_owned_workflow",
        "FIXTURE_S3_TRANSPORT_FAILURE", 1,
        "ENVIRONMENT_FAILURE", "GATE_PREREQUISITE_FAILED",
    ),
    (
        "ownership", "test_n21_installed_codex_complete_owned_workflow",
        "FIXTURE_OWNERSHIP_INVALID", 1,
        "TEST_FAILURE", "REQUIRED_CASE_ASSERTION_FAILED",
    ),
])
def test_29_case_report_classifies_agent_receipt_outcomes(
    tmp_path, capsys, label, failing, error_code, aggregate_exit, outcome,
    reason_code,
):
    script = (ROOT / "scripts" / "qualify-fixtures-e2e.sh").read_text()
    assert len(REQUIRED_NODE_IDS) == 33
    for node in REQUIRED_NODE_IDS:
        assert f'"{node}"' in script
    evidence = _protocol_dir(tmp_path, f"evidence-{label}")
    diagnostics_dir = tmp_path / f"diagnostics-{label}"
    diagnostics_dir.mkdir(mode=0o700)
    diagnostics_dir.chmod(0o700)
    junit = tmp_path / f"junit-{label}.xml"
    _write_real_junit(junit, failing)
    if failing is not None and error_code is not None:
        node = f"tests/test_fixture_verify_e2e.py::{failing}"
        _write_diagnostic(
            diagnostics_dir, node, "call",
            error_code=error_code,
            reason="assert native agent receipt",
        )
    outcomes, duplicates = report.read_outcomes(junit, REQUIRED_NODE_IDS)
    parsed = report.read_diagnostics(diagnostics_dir, REQUIRED_NODE_IDS)
    receipts = report.build_receipts(
        REQUIRED_NODE_IDS, outcomes, duplicates, aggregate_exit, parsed,
    )
    assert len(receipts) == 33
    assert report.classify_gate(receipts, aggregate_exit) == (
        report.GateClassification(outcome, reason_code)
    )
    work = _protocol_dir(tmp_path, f"work-{label}")
    classification = work / "classification.json"
    result = report.main([
        "--diagnostics", str(diagnostics_dir),
        "--classification", str(classification),
        str(evidence), str(junit), str(aggregate_exit), *REQUIRED_NODE_IDS,
    ])
    assert result == aggregate_exit
    assert classification.stat().st_mode & 0o077 == 0
    assert json.loads(classification.read_text(encoding="utf-8")) == {
        "version": 1, "outcome": outcome, "reason_code": reason_code,
    }
    capsys.readouterr()
    assert report.main([
        "classification-read", "--file", str(classification),
    ]) == 0
    assert capsys.readouterr().out.strip() == f"{outcome} {reason_code}"
    assert len(list(evidence.glob("case-*.json"))) == 33
    summary = json.loads((evidence / "summary.json").read_text(encoding="utf-8"))
    assert len(summary) == 33
    if failing is not None:
        index = REQUIRED_CASE_NAMES.index(failing) + 1
        receipt = json.loads(
            (evidence / f"case-{index:02d}.json").read_text(encoding="utf-8"),
        )
        assert receipt["status"] == "fail"
        assert receipt["diagnostic"]["status"] == "AVAILABLE"
        assert receipt["diagnostic"]["error_code"] == error_code
        assert receipt["diagnostic"]["location"] == "repository"
        assert receipt["diagnostic"]["file"] == SOURCE_FILE
        assert "secret" not in json.dumps(receipt)
    assert report.main([
        "final-result", "--directory", str(evidence),
        "--outcome", outcome, "--reason-code", reason_code,
        "--exit-code", str(aggregate_exit),
    ]) == 0
    _assert_copied_final_result(
        evidence, outcome=outcome, reason_code=reason_code,
        exit_code=aggregate_exit,
    )


@pytest.mark.parametrize(("error_code", "expected_outcome", "expected_reason"), [
    (
        "FIXTURE_AGENT_RECEIPT_MISSING",
        "UNKNOWN", "GATE_RESULT_UNCLASSIFIED",
    ),
    (
        "FIXTURE_S3_TRANSPORT_FAILURE",
        "ENVIRONMENT_FAILURE", "GATE_PREREQUISITE_FAILED",
    ),
])
def test_pre_fix_broad_assertion_rule_misclassified_receipt_failures(
    error_code, expected_outcome, expected_reason,
):
    diagnostic = report.Diagnostic(
        node_id=NODE_TWO, case_id=NAME_TWO, phase="call",
        exception_type="AssertionError", reason="raise AssertionError ( )",
        location="repository", file=SOURCE_FILE, line=10,
        frames=((SOURCE_FILE, 10),), fixture_phase=None, error_code=error_code,
    )
    receipts = [
        report.CaseReceipt(NAME_ONE, "pass", 1.0),
        report.CaseReceipt(NAME_TWO, "fail", 1.0, diagnostic),
    ]
    # The pre-fix classifier had no environment mapping for either new code
    # and fell through to the broad call-assertion rule, which would have
    # wrongly returned TEST_FAILURE.  The predicate still matches if reached
    # before the safe code mappings.
    pre_fix_environment_codes = {
        code: reason
        for code, reason in report._ENVIRONMENT_DIAGNOSTIC_CODES.items()
        if code != "FIXTURE_S3_TRANSPORT_FAILURE"
    }
    assert error_code not in pre_fix_environment_codes
    assert report._verified_assertion_failure(receipts) is True
    assert report.classify_gate(receipts, 1) == report.GateClassification(
        expected_outcome, expected_reason,
    )
    assert report.classify_gate(receipts, 0) == report.GateClassification(
        "ENVIRONMENT_FAILURE", "GATE_EVIDENCE_INVALID",
    )


@pytest.mark.parametrize(("error_code", "outcome", "reason_code"), [
    (
        "FIXTURE_AGENT_RECEIPT_MISSING",
        "UNKNOWN", "GATE_RESULT_UNCLASSIFIED",
    ),
    (
        "FIXTURE_S3_TRANSPORT_FAILURE",
        "ENVIRONMENT_FAILURE", "GATE_PREREQUISITE_FAILED",
    ),
])
def test_diagnostics_plugin_and_reporter_preserve_agent_receipt_codes(
    tmp_path, capsys, error_code, outcome, reason_code,
):
    secret = "secret-agent-receipt-sentinel"
    source = (
        "def test_agent_failure():\n"
        f"    error = AssertionError({secret!r})\n"
        f"    error.code = {error_code!r}\n"
        "    raise error\n"
    )
    result, junit, diagnostics_dir = _run_plugin(
        tmp_path, source, ["test_agent_failure"],
    )
    assert result.returncode != 0
    assert secret not in result.stdout + result.stderr
    record = json.loads(
        (diagnostics_dir / "test_agent_failure.call.json").read_text(
            encoding="utf-8",
        )
    )
    assert record["error_code"] == error_code
    assert secret not in json.dumps(record)
    evidence = _protocol_dir(tmp_path, "evidence")
    work = _protocol_dir(tmp_path, "work")
    classification = work / "classification.json"
    node = "test_gate_case.py::test_agent_failure"
    assert report.main([
        "--diagnostics", str(diagnostics_dir),
        "--classification", str(classification),
        str(evidence), str(junit), str(result.returncode), node,
    ]) != 0
    capsys.readouterr()
    assert json.loads(classification.read_text(encoding="utf-8")) == {
        "version": 1, "outcome": outcome, "reason_code": reason_code,
    }
    receipt = json.loads(
        (evidence / "case-01.json").read_text(encoding="utf-8"),
    )
    assert receipt["diagnostic"]["error_code"] == error_code
    assert secret not in json.dumps(receipt)


def test_report_cli_emits_private_classification_and_finalizer_accepts_it(
    tmp_path, capsys,
):
    from codegrinder import check_artifacts

    evidence = _protocol_dir(tmp_path, "evidence")
    diagnostics_dir = tmp_path / "diagnostics"
    diagnostics_dir.mkdir(mode=0o700)
    diagnostics_dir.chmod(0o700)
    junit = tmp_path / "junit.xml"
    _write_junit(junit, [(NAME_ONE, "pass", 1.0), (NAME_TWO, "fail", 1.0)])
    _write_diagnostic(diagnostics_dir, NODE_TWO, "call")
    work = _protocol_dir(tmp_path, "work")
    classification = work / "classification.json"
    result = report.main([
        "--diagnostics", str(diagnostics_dir),
        "--classification", str(classification),
        str(evidence), str(junit), "1", NODE_ONE, NODE_TWO,
    ])
    assert result == 1
    assert classification.stat().st_mode & 0o077 == 0
    value = json.loads(classification.read_text(encoding="utf-8"))
    assert value == {
        "version": 1,
        "outcome": "TEST_FAILURE",
        "reason_code": "REQUIRED_CASE_ASSERTION_FAILED",
    }
    assert check_artifacts.result(evidence, 1)["status"] == "ABSENT"
    capsys.readouterr()
    assert report.main([
        "classification-read", "--file", str(classification),
    ]) == 0
    assert capsys.readouterr().out.strip() == (
        "TEST_FAILURE REQUIRED_CASE_ASSERTION_FAILED"
    )
    assert report.main([
        "final-result", "--directory", str(evidence),
        "--outcome", "TEST_FAILURE",
        "--reason-code", "REQUIRED_CASE_ASSERTION_FAILED",
        "--exit-code", "1",
    ]) == 0
    oracle = check_artifacts.result(evidence, 1)
    assert oracle["status"] == "VALID"
    assert oracle["report"] == {
        "version": 1, "outcome": "TEST_FAILURE",
        "exit_code": 1, "reason_code": "REQUIRED_CASE_ASSERTION_FAILED",
    }
    assert check_artifacts.result(evidence, 0)["status"] == "INVALID"


@pytest.mark.parametrize(("outcome", "reason_code", "exit_code"), [
    ("PASS", "ALL_REQUIRED_CASES_PASSED", 0),
    ("TEST_FAILURE", "REQUIRED_CASE_ASSERTION_FAILED", 1),
    ("UNKNOWN", "GATE_RESULT_UNCLASSIFIED", 2),
    ("UNKNOWN", "GATE_RESULT_UNCLASSIFIED", 123),
    ("ENVIRONMENT_FAILURE", "GATE_PREREQUISITE_FAILED", 1),
    ("ENVIRONMENT_FAILURE", "GATE_REPORT_FAILED", 1),
    ("ENVIRONMENT_FAILURE", "GATE_TIMEOUT", 124),
    ("ENVIRONMENT_FAILURE", "GATE_SIGNALED", 130),
    ("ENVIRONMENT_FAILURE", "GATE_CLEANUP_FAILED", 1),
])
def test_final_result_writer_emits_exact_valid_four_field_report(
    tmp_path, outcome, reason_code, exit_code,
):
    from codegrinder import check_artifacts

    directory = _protocol_dir(tmp_path, "artifacts")
    assert report.main([
        "final-result", "--directory", str(directory),
        "--outcome", outcome, "--reason-code", reason_code,
        "--exit-code", str(exit_code),
    ]) == 0
    path = directory / "result.json"
    assert path.is_file()
    assert path.stat().st_mode & 0o077 == 0
    assert path.stat().st_size < 16 * 1024
    assert sorted(item.name for item in directory.iterdir()) == ["result.json"]
    body = json.loads(path.read_text(encoding="utf-8"))
    assert set(body) == {"version", "outcome", "exit_code", "reason_code"}
    assert body == {
        "version": 1, "outcome": outcome,
        "exit_code": exit_code, "reason_code": reason_code,
    }
    oracle = check_artifacts.result(directory, exit_code)
    assert oracle["status"] == "VALID"
    assert oracle["report"] == body
    assert check_artifacts.result(directory, exit_code + 1)["status"] == "INVALID"


@pytest.mark.parametrize("arguments", [
    ["--outcome", "PASS", "--reason-code", "ALL_REQUIRED_CASES_PASSED", "--exit-code", "1"],
    ["--outcome", "PASS", "--reason-code", "GATE_REPORT_FAILED", "--exit-code", "0"],
    ["--outcome", "TEST_FAILURE", "--reason-code", "REQUIRED_CASE_ASSERTION_FAILED", "--exit-code", "0"],
    ["--outcome", "TEST_FAILURE", "--reason-code", "REQUIRED_CASE_ASSERTION_FAILED", "--exit-code", "124"],
    ["--outcome", "TEST_FAILURE", "--reason-code", "REQUIRED_CASE_ASSERTION_FAILED", "--exit-code", "130"],
    ["--outcome", "UNKNOWN", "--reason-code", "GATE_RESULT_UNCLASSIFIED", "--exit-code", "0"],
    ["--outcome", "UNKNOWN", "--reason-code", "GATE_RESULT_UNCLASSIFIED", "--exit-code", "124"],
    ["--outcome", "ENVIRONMENT_FAILURE", "--reason-code", "GATE_REPORT_FAILED", "--exit-code", "0"],
    ["--outcome", "ENVIRONMENT_FAILURE", "--reason-code", "GATE_REPORT_FAILED", "--exit-code", "-1"],
    ["--outcome", "ENVIRONMENT_FAILURE", "--reason-code", "GATE_REPORT_FAILED", "--exit-code", "256"],
    ["--outcome", "ENVIRONMENT_FAILURE", "--reason-code", "lowercase", "--exit-code", "1"],
    ["--outcome", "ENVIRONMENT_FAILURE", "--reason-code", "ALL_REQUIRED_CASES_PASSED", "--exit-code", "1"],
    ["--outcome", "OTHER", "--reason-code", "GATE_REPORT_FAILED", "--exit-code", "1"],
    ["--outcome", "ENVIRONMENT_FAILURE", "--reason-code", "GATE_REPORT_FAILED", "--exit-code", "x"],
    ["--outcome", "ENVIRONMENT_FAILURE", "--reason-code", "GATE_REPORT_FAILED", "--exit-code", "1", "--extra", "x"],
    ["--outcome", "ENVIRONMENT_FAILURE", "--reason-code", "GATE_REPORT_FAILED"],
])
def test_final_result_rejects_unsupported_or_contradictory_values(tmp_path, arguments):
    from codegrinder import check_artifacts

    directory = _protocol_dir(tmp_path, "artifacts")
    command = ["final-result", "--directory", str(directory), *arguments]
    assert report.main(command) == 1
    assert not (directory / "result.json").exists()
    assert check_artifacts.result(directory, 0)["status"] == "ABSENT"


def test_final_result_writer_failure_leaves_no_report_and_cleans_temporary(
    tmp_path, monkeypatch, capsys,
):
    from codegrinder import check_artifacts

    directory = _protocol_dir(tmp_path, "artifacts")
    def fail_replace(*args, **kwargs):
        raise OSError("replace failed")
    monkeypatch.setattr(report.os, "replace", fail_replace)
    assert report.main([
        "final-result", "--directory", str(directory),
        "--outcome", "PASS",
        "--reason-code", "ALL_REQUIRED_CASES_PASSED", "--exit-code", "0",
    ]) == 1
    assert list(directory.iterdir()) == []
    assert check_artifacts.result(directory, 0)["status"] == "ABSENT"
    assert "GATE RESULT FAILED" in capsys.readouterr().err


def test_final_result_refuses_unsafe_or_nonprivate_directories(tmp_path):
    target = _protocol_dir(tmp_path, "target")
    target_file = target / "keep"
    target_file.write_text("keep")
    target_file.chmod(0o600)

    link = tmp_path / "artifacts-link"
    link.symlink_to(target)
    assert report.main([
        "final-result", "--directory", str(link), "--outcome", "PASS",
        "--reason-code", "ALL_REQUIRED_CASES_PASSED", "--exit-code", "0",
    ]) == 1
    assert not (target / "result.json").exists()

    nonprivate = tmp_path / "nonprivate"
    nonprivate.mkdir()
    nonprivate.chmod(0o755)
    assert report.main([
        "final-result", "--directory", str(nonprivate), "--outcome", "PASS",
        "--reason-code", "ALL_REQUIRED_CASES_PASSED", "--exit-code", "0",
    ]) == 1
    assert not (nonprivate / "result.json").exists()

    regular = tmp_path / "regular"
    regular.write_text("not a directory")
    for directory in (regular, tmp_path / "missing"):
        assert report.main([
            "final-result", "--directory", str(directory), "--outcome", "PASS",
            "--reason-code", "ALL_REQUIRED_CASES_PASSED", "--exit-code", "0",
        ]) == 1
    assert report.main([
        "final-result", "--directory", "relative/artifacts", "--outcome", "PASS",
        "--reason-code", "ALL_REQUIRED_CASES_PASSED", "--exit-code", "0",
    ]) == 1


def test_report_cli_classification_writer_failure_is_nonzero(tmp_path, capsys):
    evidence = _protocol_dir(tmp_path, "evidence")
    diagnostics_dir = tmp_path / "diagnostics"
    diagnostics_dir.mkdir(mode=0o700)
    diagnostics_dir.chmod(0o700)
    junit = tmp_path / "junit.xml"
    _write_junit(junit, [(NAME_ONE, "pass", 1.0)])
    result = report.main([
        "--diagnostics", str(diagnostics_dir),
        "--classification", str(tmp_path / "missing" / "classification.json"),
        str(evidence), str(junit), "0", NODE_ONE,
    ])
    assert result == 1
    assert "GATE REPORT FAILED" in capsys.readouterr().err


def test_classification_read_rejects_missing_linked_and_malformed_files(tmp_path):
    work = _protocol_dir(tmp_path, "work")
    missing = work / "missing.json"
    assert report.main(["classification-read", "--file", str(missing)]) == 1
    malicious = work / "malformed.json"
    malicious.write_text('{"version":1,"outcome":"PASS","reason_code":"GATE_REPORT_FAILED"}')
    malicious.chmod(0o600)
    assert report.main(["classification-read", "--file", str(malicious)]) == 1
    linked = work / "linked.json"
    linked.symlink_to(malicious)
    assert report.main(["classification-read", "--file", str(linked)]) == 1


def _script_environment(tmp_path: Path, artifact: Path | None, **extra: str) -> dict[str, str]:
    environment = dict(os.environ)
    environment.pop("CODEGRINDER_CHECK_ARTIFACT_DIR", None)
    environment.pop("CODEGRINDER_FIXTURE_VERIFY_E2E_EVIDENCE", None)
    if artifact is not None:
        environment["CODEGRINDER_CHECK_ARTIFACT_DIR"] = str(artifact)
    environment.update(extra)
    return environment


def test_gate_script_protocol_writes_environment_failure_on_prerequisite(tmp_path):
    from codegrinder import check_artifacts

    artifact = _protocol_dir(tmp_path, "artifacts")
    standalone = tmp_path / "standalone-not-created"
    environment = _script_environment(
        tmp_path, artifact,
        CODEGRINDER_FIXTURE_VERIFY_E2E_EVIDENCE=str(standalone),
        CODEGRINDER_PODMAN=str(tmp_path / "missing-podman"),
    )
    result = subprocess.run(
        ["bash", str(ROOT / "scripts" / "qualify-fixtures-e2e.sh")],
        cwd=ROOT, env=environment, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 1, (result.stdout, result.stderr)
    assert "podman is not installed" in result.stderr
    assert not standalone.exists()
    oracle = check_artifacts.result(artifact, 1)
    assert oracle["status"] == "VALID"
    assert oracle["report"] == {
        "version": 1,
        "outcome": "ENVIRONMENT_FAILURE",
        "exit_code": 1,
        "reason_code": "GATE_PREREQUISITE_FAILED",
    }
    assert sorted(item.name for item in artifact.iterdir()) == ["result.json"]


@pytest.mark.parametrize("kind", [
    "empty", "missing", "symlink", "nonprivate", "nonempty", "relative",
    "unwritable",
])
def test_gate_script_invalid_supplied_artifact_dir_fails_closed(
    tmp_path, kind,
):
    from codegrinder import check_artifacts

    if kind == "unwritable" and os.geteuid() == 0:
        pytest.skip("root ignores directory write permissions")
    standalone = _protocol_dir(tmp_path, "standalone")
    if kind == "empty":
        artifact_value = ""
    elif kind == "missing":
        artifact_value = str(tmp_path / "missing-artifacts")
    elif kind == "relative":
        artifact_value = "relative/artifacts"
    elif kind == "symlink":
        target = _protocol_dir(tmp_path, "target")
        link = tmp_path / "link-artifacts"
        link.symlink_to(target)
        artifact_value = str(link)
    elif kind == "nonprivate":
        directory = tmp_path / "nonprivate-artifacts"
        directory.mkdir()
        directory.chmod(0o755)
        artifact_value = str(directory)
    elif kind == "unwritable":
        directory = _protocol_dir(tmp_path, "unwritable-artifacts")
        directory.chmod(0o500)
        artifact_value = str(directory)
    else:
        directory = _protocol_dir(tmp_path, "nonempty")
        (directory / "existing").write_text("occupied")
        artifact_value = str(directory)
    environment = _script_environment(
        tmp_path, None,
        CODEGRINDER_CHECK_ARTIFACT_DIR=artifact_value,
        CODEGRINDER_FIXTURE_VERIFY_E2E_EVIDENCE=str(standalone),
        CODEGRINDER_PODMAN=str(tmp_path / "missing-podman"),
    )
    result = subprocess.run(
        ["bash", str(ROOT / "scripts" / "qualify-fixtures-e2e.sh")],
        cwd=ROOT, env=environment, capture_output=True, text=True, timeout=60,
    )
    try:
        assert result.returncode != 0
        assert "supplied check artifact directory" in result.stderr
        assert not (standalone / "result.json").exists()
        assert check_artifacts.result(standalone, 1)["status"] == "ABSENT"
        if kind not in ("empty", "missing", "relative"):
            assert not (Path(artifact_value) / "result.json").exists()
    finally:
        if kind == "unwritable":
            Path(artifact_value).chmod(0o700)


def test_gate_script_reports_cleanup_failure_as_environment_failure(tmp_path):
    from codegrinder import check_artifacts

    artifact = _protocol_dir(tmp_path, "artifacts")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    real_timeout = shutil.which("timeout")
    real_python = shutil.which("python3")
    assert real_timeout and real_python
    podman = bin_dir / "podman"
    podman.write_text(
        "#!/usr/bin/env bash\n"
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
        "esac\n"
    )
    podman.chmod(0o755)
    _write_agent_precheck_stubs(bin_dir)
    uv = bin_dir / "uv"
    uv.write_text(
        "#!/usr/bin/env bash\n"
        "if [[ \"$1\" == sync ]]; then exit 0; fi\n"
        "if [[ \"$1\" == run ]] && [[ \"$*\" == *' -c '* ]]; then exit 0; fi\n"
        "exit 1\n"
    )
    uv.chmod(0o755)
    timeout_log = tmp_path / "timeout-rm.log"
    timeout_wrapper = bin_dir / "timeout"
    timeout_wrapper.write_text(
        f"#!/usr/bin/env bash\n"
        f"if [[ \"$*\" == *' rm -rf -- '* ]]; then\n"
        f"  printf '%s\\n' \"$*\" >> {str(timeout_log)!r}\n"
        f"  # Remove the actual transient workdir but report failure to the gate.\n"
        f"  {real_timeout} \"$@\"\n"
        f"  exit 1\n"
        f"fi\n"
        f"exec {real_timeout} \"$@\"\n"
    )
    timeout_wrapper.chmod(0o755)
    environment = _script_environment(
        tmp_path, artifact,
        PATH=f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '/usr/bin:/bin')}",
        CODEGRINDER_PODMAN=str(podman),
    )
    result = subprocess.run(
        ["bash", str(ROOT / "scripts" / "qualify-fixtures-e2e.sh")],
        cwd=ROOT, env=environment, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 1, (result.stdout, result.stderr)
    assert "transient evidence cleanup failed" in result.stderr
    assert timeout_log.exists()
    oracle = check_artifacts.result(artifact, 1)
    assert oracle["status"] == "VALID"
    assert oracle["report"] == {
        "version": 1,
        "outcome": "ENVIRONMENT_FAILURE",
        "exit_code": 1,
        "reason_code": "GATE_CLEANUP_FAILED",
    }


def test_gate_script_writer_failure_leaves_no_report_and_nonzero(tmp_path):
    from codegrinder import check_artifacts

    artifact = _protocol_dir(tmp_path, "artifacts")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    podman = bin_dir / "podman"
    podman.write_text(
        "#!/usr/bin/env bash\n"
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
        "esac\n"
    )
    podman.chmod(0o755)
    _write_agent_precheck_stubs(bin_dir)
    uv = bin_dir / "uv"
    uv.write_text(
        "#!/usr/bin/env bash\n"
        "if [[ \"$1\" == sync ]]; then exit 0; fi\n"
        "if [[ \"$1\" == run ]] && [[ \"$*\" == *' -c '* ]]; then exit 0; fi\n"
        f"if [[ \"$*\" == *'pytest'* ]]; then chmod 500 {str(artifact)!r}; exit 1; fi\n"
        "exit 1\n"
    )
    uv.chmod(0o755)
    environment = _script_environment(
        tmp_path, artifact,
        PATH=f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '/usr/bin:/bin')}",
        CODEGRINDER_PODMAN=str(podman),
    )
    try:
        result = subprocess.run(
            ["bash", str(ROOT / "scripts" / "qualify-fixtures-e2e.sh")],
            cwd=ROOT, env=environment, capture_output=True, text=True, timeout=60,
        )
    finally:
        artifact.chmod(0o700)
    assert result.returncode != 0, (result.stdout, result.stderr)
    assert "check result report could not be written" in result.stderr
    assert not (artifact / "result.json").exists()
    assert check_artifacts.result(artifact, 1)["status"] == "ABSENT"


def test_gate_script_declares_installed_agent_prerequisites():
    script = (ROOT / "scripts" / "qualify-fixtures-e2e.sh").read_text()
    for name in (
        "test_n21_installed_codex_complete_owned_workflow",
        "test_n22_installed_pi_complete_owned_workflow",
    ):
        assert f"test_fixture_verify_e2e.py::{name}" in script
    assert 'command -v codex >/dev/null 2>&1' in script
    assert 'command -v pi >/dev/null 2>&1' in script
    assert 'run_bounded codex login status >/dev/null 2>&1' in script
    assert (
        'run_bounded pi auth check --provider deepseek --model deepseek-flash --json '
        '>/dev/null 2>&1'
    ) in script
    assert 'fail "codex authentication is unavailable"' in script
    assert 'fail "pi authentication/model is unavailable"' in script


@pytest.mark.parametrize(("variable", "message"), [
    ("E2E_CODEX_LOGIN_EXIT", "codex authentication is unavailable"),
    ("E2E_PI_AUTH_EXIT", "pi authentication/model is unavailable"),
])
def test_copied_e2e_gate_missing_authenticated_model_fails_before_pytest(
    tmp_path, variable, message,
):
    case = _make_e2e_gate_case(tmp_path)
    artifact = _protocol_dir(tmp_path, "artifacts")
    pytest_marker = case / "pytest-entered"
    precheck_log = case / "agent-prechecks.log"
    result = _run_copied_e2e_gate(
        case, artifact=artifact,
        E2E_PYTEST_MARKER=str(pytest_marker),
        E2E_AGENT_PRECHECK_LOG=str(precheck_log),
        **{variable: "1"},
    )
    assert result.returncode == 1, (result.stdout, result.stderr)
    assert message in result.stderr
    assert not pytest_marker.exists()
    assert sorted(item.name for item in artifact.iterdir()) == ["result.json"]
    _assert_copied_final_result(
        artifact, outcome="ENVIRONMENT_FAILURE",
        reason_code="GATE_PREREQUISITE_FAILED", exit_code=1,
    )
    logged = precheck_log.read_text(encoding="utf-8").splitlines()
    assert "codex login status" in logged
    pi_line = "pi auth check --provider deepseek --model deepseek-flash --json"
    if variable == "E2E_PI_AUTH_EXIT":
        assert pi_line in logged
    else:
        assert pi_line not in logged


def test_copied_e2e_gate_authenticated_prechecks_precede_passing_pytest(tmp_path):
    case = _make_e2e_gate_case(tmp_path)
    artifact = _protocol_dir(tmp_path, "artifacts")
    pytest_marker = case / "pytest-entered"
    precheck_log = case / "agent-prechecks.log"
    result = _run_copied_e2e_gate(
        case, artifact=artifact,
        E2E_PYTEST_MARKER=str(pytest_marker),
        E2E_AGENT_PRECHECK_LOG=str(precheck_log),
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert pytest_marker.exists()
    _assert_copied_final_result(
        artifact, outcome="PASS", reason_code="ALL_REQUIRED_CASES_PASSED",
        exit_code=0,
    )
    logged = precheck_log.read_text(encoding="utf-8").splitlines()
    assert "codex login status" in logged
    assert "pi auth check --provider deepseek --model deepseek-flash --json" in logged


def test_gate_script_declares_protocol_environment_and_finalizer():
    script = (ROOT / "scripts" / "qualify-fixtures-e2e.sh").read_text()
    assert "CODEGRINDER_CHECK_ARTIFACT_DIR" in script
    assert "[[ -v CODEGRINDER_CHECK_ARTIFACT_DIR ]]" in script
    assert "private_supplied_evidence" in script
    assert "private_evidence" in script
    assert "--classification" in script
    assert "classification-read" in script
    assert "final-result" in script
    assert "GATE_CLEANUP_FAILED" in script
    assert "GATE_PREREQUISITE_FAILED" in script


def test_gate_script_strips_artifact_directory_before_children():
    script = (ROOT / "scripts" / "qualify-fixtures-e2e.sh").read_text()
    assert script.count("unset CODEGRINDER_CHECK_ARTIFACT_DIR") == 1
    assert "export CODEGRINDER_CHECK_ARTIFACT_DIR" not in script
    validation = script.index("private_supplied_evidence")
    unset = script.index("unset CODEGRINDER_CHECK_ARTIFACT_DIR")
    assert validation < unset
    for later in (
        'command -v "$PODMAN"',
        "run_bounded uv sync",
        "run_bounded_reserved",
    ):
        assert unset < script.index(later), later


def test_copied_e2e_gate_strips_artifact_directory_from_pytest(tmp_path):
    case = _make_e2e_gate_case(tmp_path)
    artifact = _protocol_dir(tmp_path, "artifacts")
    witness = tmp_path / "pytest-witness.json"
    result = _run_copied_e2e_gate(
        case, artifact=artifact,
        E2E_PYTEST_WITNESS=str(witness),
        E2E_AMBIENT_SENTINEL="ambient-ok",
        E2E_UV_SECRET="secret-e2e-witness-sentinel",
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
    info = witness.lstat()
    assert witness.is_file() and not witness.is_symlink()
    assert info.st_mode & 0o777 == 0o600
    assert json.loads(witness.read_text(encoding="utf-8")) == {
        "pytest_branch_ran": True,
        "artifact_variable_present": False,
        "ordinary_ambient_present": True,
    }
    _assert_copied_final_result(
        artifact, outcome="PASS", reason_code="ALL_REQUIRED_CASES_PASSED",
        exit_code=0,
    )
    assert {item.name for item in artifact.iterdir()} == {
        "case-01.json", "summary.json", "result.json",
    }
    receipt = json.loads((artifact / "case-01.json").read_text(encoding="utf-8"))
    assert receipt["status"] == "pass"
    retained = "\n".join(
        path.read_text(encoding="utf-8") for path in artifact.iterdir()
    )
    assert "secret-e2e-witness-sentinel" not in result.stdout + result.stderr + retained


def test_copied_e2e_gate_standalone_strips_artifact_directory_from_pytest(tmp_path):
    case = _make_e2e_gate_case(tmp_path)
    standalone = _protocol_dir(tmp_path, "standalone")
    witness = tmp_path / "standalone-witness.json"
    result = _run_copied_e2e_gate(
        case, artifact=None,
        CODEGRINDER_FIXTURE_VERIFY_E2E_EVIDENCE=str(standalone),
        E2E_PYTEST_WITNESS=str(witness),
        E2E_AMBIENT_SENTINEL="ambient-ok",
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
    info = witness.lstat()
    assert witness.is_file() and not witness.is_symlink()
    assert info.st_mode & 0o777 == 0o600
    assert json.loads(witness.read_text(encoding="utf-8")) == {
        "pytest_branch_ran": True,
        "artifact_variable_present": False,
        "ordinary_ambient_present": True,
    }
    assert {item.name for item in standalone.iterdir()} == {
        "case-01.json", "summary.json",
    }
    assert not (standalone / "result.json").exists()
    receipt = json.loads((standalone / "case-01.json").read_text(encoding="utf-8"))
    assert receipt["status"] == "pass"

def test_final_result_refuses_actual_unwritable_directory(tmp_path):
    from codegrinder import check_artifacts

    if os.geteuid() == 0:
        pytest.skip("root ignores directory write permissions")
    directory = _protocol_dir(tmp_path, "unwritable")
    directory.chmod(0o500)
    try:
        assert report.main([
            "final-result", "--directory", str(directory),
            "--outcome", "PASS",
            "--reason-code", "ALL_REQUIRED_CASES_PASSED", "--exit-code", "0",
        ]) == 1
        assert not (directory / "result.json").exists()
        assert check_artifacts.result(directory, 0)["status"] == "ABSENT"
    finally:
        directory.chmod(0o700)


def test_classification_read_rejects_malformed_oversized_and_nonprivate(
    tmp_path,
):
    work = _protocol_dir(tmp_path, "work")
    malformed = work / "malformed.json"
    malformed.write_text("{not json", encoding="utf-8")
    malformed.chmod(0o600)
    assert report.main(["classification-read", "--file", str(malformed)]) == 1
    oversized = work / "oversized.json"
    oversized.write_text("x" * (report.MAX_CLASSIFICATION_BYTES + 1), encoding="utf-8")
    oversized.chmod(0o600)
    assert report.main(["classification-read", "--file", str(oversized)]) == 1
    nonprivate = work / "nonprivate.json"
    nonprivate.write_text(
        '{"version":1,"outcome":"PASS","reason_code":"ALL_REQUIRED_CASES_PASSED"}',
        encoding="utf-8",
    )
    nonprivate.chmod(0o644)
    assert report.main(["classification-read", "--file", str(nonprivate)]) == 1


def test_report_cli_classifies_missing_junit_as_environment_failure(tmp_path):
    evidence = _protocol_dir(tmp_path, "evidence")
    diagnostics_dir = tmp_path / "diagnostics"
    diagnostics_dir.mkdir(mode=0o700)
    diagnostics_dir.chmod(0o700)
    work = _protocol_dir(tmp_path, "work")
    classification = work / "classification.json"
    assert report.main([
        "--diagnostics", str(diagnostics_dir),
        "--classification", str(classification),
        str(evidence), str(tmp_path / "missing.xml"), "0", NODE_ONE,
    ]) == 1
    assert json.loads(classification.read_text(encoding="utf-8")) == {
        "version": 1,
        "outcome": "ENVIRONMENT_FAILURE",
        "reason_code": "GATE_REPORT_FAILED",
    }


def _fake_podman_uv(tmp_path: Path, pytest_body: str) -> tuple[Path, Path]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    podman = bin_dir / "podman"
    podman.write_text(
        "#!/usr/bin/env bash\n"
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
        "esac\n"
    )
    podman.chmod(0o755)
    _write_agent_precheck_stubs(bin_dir)
    uv = bin_dir / "uv"
    uv.write_text(
        "#!/usr/bin/env bash\n"
        "if [[ \"$1\" == sync ]]; then exit 0; fi\n"
        "if [[ \"$1\" == run ]] && [[ \"$*\" == *' -c '* ]]; then exit 0; fi\n"
        "if [[ -n \"${E2E_UV_SECRET:-}\" ]]; then printf '%s\\n' \"$E2E_UV_SECRET\"; fi\n"
        "if [[ -n \"${E2E_PYTEST_MARKER:-}\" ]]; then printf 'pytest entered\\n' > \"$E2E_PYTEST_MARKER\"; fi\n"
        f"{pytest_body}\n"
    )
    uv.chmod(0o755)
    return bin_dir, podman


def test_gate_script_absent_variable_retains_standalone_evidence(tmp_path):
    from codegrinder import check_artifacts

    standalone = _protocol_dir(tmp_path, "standalone")
    bin_dir, podman = _fake_podman_uv(tmp_path, "exit 1")
    precheck_log = tmp_path / "agent-prechecks.log"
    pytest_marker = tmp_path / "pytest-entered"
    secret = "secret-e2e-standalone-sentinel"
    environment = _script_environment(
        tmp_path, None,
        PATH=f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '/usr/bin:/bin')}",
        CODEGRINDER_FIXTURE_VERIFY_E2E_EVIDENCE=str(standalone),
        CODEGRINDER_PODMAN=str(podman),
        E2E_AGENT_PRECHECK_LOG=str(precheck_log),
        E2E_AGENT_AUTH_OUTPUT=secret,
        E2E_UV_SECRET=secret,
        E2E_PYTEST_MARKER=str(pytest_marker),
    )
    result = subprocess.run(
        ["bash", str(ROOT / "scripts" / "qualify-fixtures-e2e.sh")],
        cwd=ROOT, env=environment, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 1, (result.stdout, result.stderr)
    logged = precheck_log.read_text(encoding="utf-8").splitlines()
    assert "codex login status" in logged
    assert "pi auth check --provider deepseek --model deepseek-flash --json" in logged
    assert pytest_marker.exists()
    names = sorted(item.name for item in standalone.iterdir())
    assert "case-01.json" in names
    assert "summary.json" in names
    assert "result.json" not in names
    assert "classification.json" not in names
    first = json.loads((standalone / "case-01.json").read_text(encoding="utf-8"))
    assert first["status"] == "not-run"
    assert check_artifacts.result(standalone, 1)["status"] == "ABSENT"
    retained = "\n".join(
        path.read_text(encoding="utf-8") for path in standalone.iterdir()
    )
    assert secret not in result.stdout + result.stderr + retained


def test_gate_script_timeout_exit_emits_exact_124_report(tmp_path):
    from codegrinder import check_artifacts

    artifact = _protocol_dir(tmp_path, "artifacts")
    bin_dir, podman = _fake_podman_uv(tmp_path, "exit 124")
    precheck_log = tmp_path / "agent-prechecks.log"
    pytest_marker = tmp_path / "pytest-entered"
    secret = "secret-e2e-timeout-sentinel"
    environment = _script_environment(
        tmp_path, artifact,
        PATH=f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '/usr/bin:/bin')}",
        CODEGRINDER_PODMAN=str(podman),
        E2E_AGENT_PRECHECK_LOG=str(precheck_log),
        E2E_AGENT_AUTH_OUTPUT=secret,
        E2E_UV_SECRET=secret,
        E2E_PYTEST_MARKER=str(pytest_marker),
    )
    result = subprocess.run(
        ["bash", str(ROOT / "scripts" / "qualify-fixtures-e2e.sh")],
        cwd=ROOT, env=environment, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 124, (result.stdout, result.stderr)
    logged = precheck_log.read_text(encoding="utf-8").splitlines()
    assert "codex login status" in logged
    assert "pi auth check --provider deepseek --model deepseek-flash --json" in logged
    assert pytest_marker.exists()
    oracle = check_artifacts.result(artifact, 124)
    assert oracle["status"] == "VALID"
    assert oracle["report"] == {
        "version": 1,
        "outcome": "ENVIRONMENT_FAILURE",
        "exit_code": 124,
        "reason_code": "GATE_TIMEOUT",
    }
    receipts = [
        json.loads(path.read_text(encoding="utf-8"))
        for path in sorted(artifact.glob("case-*.json"))
    ]
    assert receipts
    assert all(receipt["status"] != "pass" for receipt in receipts)
    assert "PASS " not in result.stdout + result.stderr
    retained = "\n".join(
        path.read_text(encoding="utf-8") for path in artifact.iterdir()
    )
    assert secret not in result.stdout + result.stderr + retained

def _fake_success_tools(
    tmp_path: Path, artifact: Path, *, fail_report_write: bool = False,
) -> tuple[Path, Path]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    podman = bin_dir / "podman"
    podman.write_text(
        "#!/usr/bin/env bash\n"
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
        "esac\n"
    )
    podman.chmod(0o755)
    _write_agent_precheck_stubs(bin_dir)
    uv = bin_dir / "uv"
    uv.write_text(
        f"#!{sys.executable}\n"
        "import os, pathlib, sys\n"
        "args = sys.argv[1:]\n"
        "if args[:1] == ['sync']:\n"
        "    sys.exit(0)\n"
        "if args[:2] == ['run', '--no-sync'] and ' -c ' in ' ' + ' '.join(args) + ' ':\n"
        "    sys.exit(0)\n"
        "if 'pytest' in args:\n"
        "    marker = os.environ.get('E2E_PYTEST_MARKER')\n"
        "    if marker:\n"
        "        pathlib.Path(marker).write_text('pytest entered', encoding='utf-8')\n"
        "    secret = os.environ.get('E2E_UV_SECRET')\n"
        "    if secret:\n"
        "        print(secret)\n"
        "    junit = next(a.split('=', 1)[1] for a in args if a.startswith('--junitxml='))\n"
        "    required = []\n"
        "    index = 0\n"
        "    while index < len(args):\n"
        "        if args[index] == '--fixture-required-test':\n"
        "            required.append(args[index + 1]); index += 2\n"
        "        else:\n"
        "            index += 1\n"
        "    cases = []\n"
        "    for nodeid in required:\n"
        "        file_part, rest = nodeid.split('::', 1)\n"
        "        symbols = rest.split('::')\n"
        "        module = file_part[:-3].replace('/', '.')\n"
        "        classname = '.'.join([module, *symbols[:-1]])\n"
        "        cases.append(f'<testcase classname=\"{classname}\" name=\"{symbols[-1]}\" time=\"0.01\" />')\n"
        "    pathlib.Path(junit).write_text('<testsuites><testsuite>' + ''.join(cases) + '</testsuite></testsuites>', encoding='utf-8')\n"
        "    sys.exit(0)\n"
        "sys.exit(0)\n"
    )
    uv.chmod(0o755)
    if not fail_report_write:
        return bin_dir, podman
    real_python = shutil.which("python3")
    assert real_python
    wrapper = bin_dir / "python3"
    wrapper.write_text(
        "#!/usr/bin/env bash\n"
        f"{real_python!r} \"$@\"\n"
        "status=$?\n"
        "if [[ \"$*\" == *fixture_e2e_report.py* && \"$*\" != *classification-read* && \"$*\" != *final-result* ]]; then\n"
        f"  chmod 500 {str(artifact)!r}\n"
        "fi\n"
        "exit $status\n"
    )
    wrapper.chmod(0o755)
    return bin_dir, podman


def test_gate_script_success_writes_pass_result_exit_zero(tmp_path):
    from codegrinder import check_artifacts

    artifact = _protocol_dir(tmp_path, "artifacts")
    bin_dir, podman = _fake_success_tools(tmp_path, artifact)
    precheck_log = tmp_path / "agent-prechecks.log"
    pytest_marker = tmp_path / "pytest-entered"
    secret = "secret-e2e-success-sentinel"
    environment = _script_environment(
        tmp_path, artifact,
        PATH=f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '/usr/bin:/bin')}",
        CODEGRINDER_PODMAN=str(podman),
        E2E_AGENT_PRECHECK_LOG=str(precheck_log),
        E2E_AGENT_AUTH_OUTPUT=secret,
        E2E_UV_SECRET=secret,
        E2E_PYTEST_MARKER=str(pytest_marker),
    )
    result = subprocess.run(
        ["bash", str(ROOT / "scripts" / "qualify-fixtures-e2e.sh")],
        cwd=ROOT, env=environment, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
    logged = precheck_log.read_text(encoding="utf-8").splitlines()
    assert "codex login status" in logged
    assert "pi auth check --provider deepseek --model deepseek-flash --json" in logged
    assert pytest_marker.exists()
    names = {item.name for item in artifact.iterdir()}
    assert "summary.json" in names
    expected_cases = {f"case-{index:02d}.json" for index in range(1, 34)}
    assert expected_cases <= names
    summary = json.loads((artifact / "summary.json").read_text(encoding="utf-8"))
    assert len(summary) == 33
    assert all(item["status"] == "pass" for item in summary)
    oracle = check_artifacts.result(artifact, 0)
    assert oracle["status"] == "VALID"
    assert oracle["report"] == {
        "version": 1,
        "outcome": "PASS",
        "exit_code": 0,
        "reason_code": "ALL_REQUIRED_CASES_PASSED",
    }
    retained = "\n".join(
        path.read_text(encoding="utf-8") for path in artifact.iterdir()
    )
    assert secret not in result.stdout + result.stderr + retained


def test_gate_script_zero_exit_report_write_failure_is_nonzero_without_report(tmp_path):
    from codegrinder import check_artifacts

    artifact = _protocol_dir(tmp_path, "artifacts")
    bin_dir, podman = _fake_success_tools(tmp_path, artifact, fail_report_write=True)
    precheck_log = tmp_path / "agent-prechecks.log"
    pytest_marker = tmp_path / "pytest-entered"
    secret = "secret-e2e-report-sentinel"
    environment = _script_environment(
        tmp_path, artifact,
        PATH=f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '/usr/bin:/bin')}",
        CODEGRINDER_PODMAN=str(podman),
        E2E_AGENT_PRECHECK_LOG=str(precheck_log),
        E2E_AGENT_AUTH_OUTPUT=secret,
        E2E_UV_SECRET=secret,
        E2E_PYTEST_MARKER=str(pytest_marker),
    )
    try:
        result = subprocess.run(
            ["bash", str(ROOT / "scripts" / "qualify-fixtures-e2e.sh")],
            cwd=ROOT, env=environment, capture_output=True, text=True, timeout=60,
        )
        assert result.returncode != 0, (result.stdout, result.stderr)
        assert "check result report could not be written" in result.stderr
        logged = precheck_log.read_text(encoding="utf-8").splitlines()
        assert "codex login status" in logged
        assert "pi auth check --provider deepseek --model deepseek-flash --json" in logged
        assert pytest_marker.exists()
        assert "case-01.json" in {item.name for item in artifact.iterdir()}
        assert "summary.json" in {item.name for item in artifact.iterdir()}
        summary = json.loads((artifact / "summary.json").read_text(encoding="utf-8"))
        assert len(summary) == 33
        assert all(item["status"] == "pass" for item in summary)
        assert not (artifact / "result.json").exists()
        assert check_artifacts.result(artifact, 0)["status"] == "ABSENT"
        retained = "\n".join(
            path.read_text(encoding="utf-8") for path in artifact.iterdir()
        )
        assert secret not in result.stdout + result.stderr + retained
    finally:
        artifact.chmod(0o700)



E2E_MODULES = (
    "fixture_gate.py",
    "fixture_e2e_diagnostics.py",
    "fixture_e2e_schema.py",
    "fixture_e2e_report.py",
    "fixture_child_diagnostics.py",
)


def _write_agent_precheck_stubs(bin_dir: Path) -> None:
    """Install deterministic authenticated CLI stubs for synthetic gate tests."""
    for name in ("codex", "pi"):
        script = bin_dir / name
        script.write_text(textwrap.dedent(f"""\
            #!{sys.executable}
            import os, sys
            args = sys.argv[1:]
            log = os.environ.get('E2E_AGENT_PRECHECK_LOG')
            if log:
                with open(log, 'a', encoding='utf-8') as handle:
                    handle.write({name!r} + ' ' + ' '.join(args) + '\\n')
            auth_output = os.environ.get('E2E_AGENT_AUTH_OUTPUT')
            if auth_output:
                sys.stdout.write(auth_output + '\\n')
            if {name!r} == 'codex' and args == ['login', 'status']:
                sys.exit(int(os.environ.get('E2E_CODEX_LOGIN_EXIT', '0')))
            if {name!r} == 'pi' and args == [
                'auth', 'check', '--provider', 'deepseek',
                '--model', 'deepseek-flash', '--json',
            ]:
                sys.exit(int(os.environ.get('E2E_PI_AUTH_EXIT', '0')))
            sys.exit(1)
        """), encoding="utf-8")
        script.chmod(0o755)


def test_agent_precheck_stubs_require_exact_probes_and_reject_unexpected_calls(
    tmp_path,
):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _write_agent_precheck_stubs(bin_dir)
    log = tmp_path / "agent-prechecks.log"
    environment = dict(os.environ)
    environment["E2E_AGENT_PRECHECK_LOG"] = str(log)
    environment.pop("E2E_CODEX_LOGIN_EXIT", None)
    environment.pop("E2E_PI_AUTH_EXIT", None)
    environment["E2E_AGENT_AUTH_OUTPUT"] = "secret-e2e-auth-sentinel"

    expected = (
        ("codex", ["login", "status"]),
        ("pi", [
            "auth", "check", "--provider", "deepseek",
            "--model", "deepseek-flash", "--json",
        ]),
    )
    for name, args in expected:
        result = subprocess.run(
            [str(bin_dir / name), *args], env=environment,
            capture_output=True, text=True, timeout=30,
        )
        assert result.returncode == 0
    for name, args in (
        ("codex", ["login", "status", "--extra"]),
        ("codex", ["exec", "hello"]),
        ("pi", ["auth", "check", "--provider", "other"]),
        ("pi", ["auth", "check", "--provider", "deepseek"]),
    ):
        result = subprocess.run(
            [str(bin_dir / name), *args], env=environment,
            capture_output=True, text=True, timeout=30,
        )
        assert result.returncode != 0
    assert log.read_text(encoding="utf-8").splitlines() == [
        "codex login status",
        "pi auth check --provider deepseek --model deepseek-flash --json",
        "codex login status --extra",
        "codex exec hello",
        "pi auth check --provider other",
        "pi auth check --provider deepseek",
    ]
    for variable, name, args in (
        ("E2E_CODEX_LOGIN_EXIT", *expected[0]),
        ("E2E_PI_AUTH_EXIT", *expected[1]),
    ):
        failing = dict(environment)
        failing[variable] = "1"
        result = subprocess.run(
            [str(bin_dir / name), *args], env=failing,
            capture_output=True, text=True, timeout=30,
        )
        assert result.returncode == 1


def _make_e2e_gate_case(base: Path) -> Path:
    case = base / "e2e-gate"
    for directory in (case / "scripts", case / "tests", case / "bin"):
        directory.mkdir(parents=True, exist_ok=True)
    script = case / "scripts" / "qualify-fixtures-e2e.sh"
    shutil.copyfile(ROOT / "scripts" / "qualify-fixtures-e2e.sh", script)
    for module in E2E_MODULES:
        shutil.copyfile(ROOT / "scripts" / module, case / "scripts" / module)
    copied = script.read_text(encoding="utf-8")
    head, rest = copied.split("required_tests=(", 1)
    _, tail = rest.split(")", 1)
    script.write_text(
        head
        + "required_tests=(\n"
        + '  "tests/test_fixture_verify_e2e.py::test_mini_case"\n'
        + ")\n"
        + tail,
        encoding="utf-8",
    )
    (case / "pytest.ini").write_text(
        "[pytest]\nmarkers =\n    fixture_verify_e2e: synthetic gate\n",
        encoding="utf-8",
    )
    (case / "tests" / "test_fixture_verify_e2e.py").write_text(
        "def test_mini_case():\n    assert True\n", encoding="utf-8",
    )
    podman = case / "bin" / "podman"
    podman.write_text(textwrap.dedent(f"""\
        #!{sys.executable}
        import os, sys
        args = sys.argv[1:]
        log = os.environ.get('E2E_PREFLIGHT_LOG')
        if log:
            with open(log, 'a', encoding='utf-8') as handle:
                handle.write(' '.join(args) + '\\n')
        if args[:1] == ['--version']:
            print('podman version 4.9.3')
        elif args[:1] == ['info']:
            joined = ' '.join(args)
            if 'Rootless' in joined:
                print('true')
            elif 'NetworkBackend' in joined:
                print('netavark')
            elif 'OCIRuntime' in joined:
                print('crun')
        elif args[:1] == ['image']:
            if args[1:2] == ['exists']:
                sys.exit(0)
            if args[1:2] == ['inspect']:
                print('sha256:69bd3c4d8d79b74723bfd68c9fbd9085155d4d4b44a5a136d87502f3075cc68c')
                sys.exit(0)
            sys.exit(1)
        else:
            sys.exit(1)
    """), encoding="utf-8")
    podman.chmod(0o755)
    uv = case / "bin" / "uv"
    uv.write_text(textwrap.dedent(f"""\
        #!{sys.executable}
        import json, os, pathlib, sys
        args = sys.argv[1:]
        log = os.environ.get('E2E_UV_LOG')
        if log:
            with open(log, 'a', encoding='utf-8') as handle:
                handle.write(' '.join(args) + '\\n')
        if args[:1] == ['sync']:
            sys.exit(0)
        if args[:1] == ['run'] and '-c' in args:
            sys.exit(0)
        if 'pytest' not in args:
            sys.exit(0)

        def option(name):
            for index, item in enumerate(args):
                if item == name and index + 1 < len(args):
                    return args[index + 1]
                if item.startswith(name + '='):
                    return item.split('=', 1)[1]
            return None

        required = []
        for index, item in enumerate(args):
            if item == '--fixture-required-test':
                required.append(args[index + 1])
        status = int(os.environ.get('E2E_UV_PYTEST_EXIT', '0'))
        if status:
            sys.exit(status)
        marker = os.environ.get('E2E_PYTEST_MARKER')
        if marker:
            pathlib.Path(marker).write_text('pytest entered', encoding='utf-8')
        witness = os.environ.get('E2E_PYTEST_WITNESS')
        if witness:
            payload = json.dumps({{
                'pytest_branch_ran': True,
                'artifact_variable_present': (
                    'CODEGRINDER_CHECK_ARTIFACT_DIR' in os.environ
                ),
                'ordinary_ambient_present': (
                    os.environ.get('E2E_AMBIENT_SENTINEL') == 'ambient-ok'
                ),
            }}, sort_keys=True) + '\\n'
            descriptor = os.open(
                witness, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600,
            )
            try:
                os.write(descriptor, payload.encode('utf-8'))
            finally:
                os.close(descriptor)
        secret = os.environ.get('E2E_UV_SECRET')
        if secret:
            print(secret)
        mode = os.environ.get('E2E_UV_MODE', 'pass')
        junit_path = pathlib.Path(option('--junitxml'))
        diagnostic_dir = option('--fixture-diagnostic-dir')

        def case_xml(nodeid, state):
            file_part, rest = nodeid.split('::', 1)
            symbols = rest.split('::')
            module = file_part[:-3].replace('/', '.')
            classname = '.'.join([module, *symbols[:-1]])
            content = ''
            if state == 'fail':
                content = '<failure message="secret-e2e-failure">secret-e2e-failure</failure>'
            elif state == 'error':
                content = '<error message="secret-e2e-error">secret-e2e-error</error>'
            return f'<testcase classname="{{classname}}" name="{{symbols[-1]}}" time="0.01">{{content}}</testcase>'

        if mode == 'assertion':
            nodeid = required[0]
            case_id = nodeid.rsplit('::', 1)[-1]
            record = {{
                'case_id': case_id,
                'node_id': nodeid,
                'phase': 'call',
                'exception_type': 'AssertionError',
                'reason': 'assert value ==',
                'location': 'repository',
                'file': 'tests/test_fixture_verify_e2e.py',
                'line': 1,
                'frames': [{{'file': 'tests/test_fixture_verify_e2e.py', 'line': 1}}],
                'fixture_phase': None,
                'error_code': None,
            }}
            path = pathlib.Path(diagnostic_dir) / f'{{case_id}}.call.json'
            path.write_text(json.dumps(record, sort_keys=True) + '\\n', encoding='utf-8')
            path.chmod(0o600)
            cases = [case_xml(nodeid, 'fail')]
            junit_path.write_text(
                '<testsuites><testsuite>' + ''.join(cases) + '</testsuite></testsuites>',
                encoding='utf-8',
            )
            sys.exit(1)
        if mode == 'unknown':
            cases = [case_xml(nodeid, 'pass') for nodeid in required]
            junit_path.write_text(
                '<testsuites><testsuite>' + ''.join(cases) + '</testsuite></testsuites>',
                encoding='utf-8',
            )
            sys.exit(7)
        cases = [case_xml(nodeid, 'pass') for nodeid in required]
        junit_path.write_text(
            '<testsuites><testsuite>' + ''.join(cases) + '</testsuite></testsuites>',
            encoding='utf-8',
        )
        sys.exit(0)
    """), encoding="utf-8")
    uv.chmod(0o755)
    _write_agent_precheck_stubs(case / "bin")
    return case


def _run_copied_e2e_gate(
    case: Path, *, artifact: Path | None = None,
    timeout_value: str | None = None, **extra: str,
) -> subprocess.CompletedProcess[str]:
    environment = dict(os.environ)
    for name in (
        "CODEGRINDER_CHECK_ARTIFACT_DIR",
        "CODEGRINDER_FIXTURE_VERIFY_E2E_EVIDENCE",
        "CODEGRINDER_FIXTURE_VERIFY_E2E_TIMEOUT",
        "PYTHONPATH",
    ):
        environment.pop(name, None)
    environment["PATH"] = (
        str(case / "bin")
        + os.pathsep
        + environment.get("PATH", "/usr/bin:/bin")
    )
    environment["CODEGRINDER_PODMAN"] = str(case / "bin" / "podman")
    if artifact is not None:
        environment["CODEGRINDER_CHECK_ARTIFACT_DIR"] = str(artifact)
    if timeout_value is not None:
        environment["CODEGRINDER_FIXTURE_VERIFY_E2E_TIMEOUT"] = timeout_value
    environment.update(extra)
    return subprocess.run(
        ["bash", str(case / "scripts" / "qualify-fixtures-e2e.sh")],
        cwd=case, env=environment, capture_output=True, text=True, timeout=120,
    )


def _assert_copied_final_result(
    directory: Path, *, outcome: str, reason_code: str, exit_code: int,
) -> dict[str, object]:
    from codegrinder import check_artifacts

    path = directory / "result.json"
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
        "reason_code": reason_code,
    }
    oracle = check_artifacts.result(directory, exit_code)
    assert oracle["status"] == "VALID"
    assert oracle["report"] == body
    return body


def _directory_state(directory: Path):
    root = directory.lstat()
    entries = {}
    for path in sorted(directory.rglob("*")):
        info = path.lstat()
        payload = path.read_bytes() if path.is_file() else b""
        entries[path.relative_to(directory).as_posix()] = (
            info.st_mode, info.st_uid, info.st_gid,
            info.st_size, info.st_mtime_ns, payload,
        )
    return ((root.st_mode, root.st_uid, root.st_gid, root.st_mtime_ns), entries)


@pytest.mark.parametrize(("timeout_value", "message"), [
    ("0", "gate timeout must be a positive integer"),
    ("abc", "gate timeout must be a positive integer"),
    ("7101", "gate timeout must be at most 7100 seconds"),
    ("7200", "gate timeout must be at most 7100 seconds"),
    ("9" * 80, "gate timeout must be at most 7100 seconds"),
])
def test_copied_e2e_gate_invalid_timeout_reports_prerequisite_before_preflight(
    tmp_path, timeout_value, message,
):
    secret = "secret-e2e-timeout-sentinel"
    case = _make_e2e_gate_case(tmp_path)
    artifact = _protocol_dir(tmp_path, "artifacts")
    preflight = case / "preflight.log"
    uv_log = case / "uv.log"
    pytest_marker = case / "pytest-entered"
    result = _run_copied_e2e_gate(
        case, artifact=artifact, timeout_value=timeout_value,
        E2E_PREFLIGHT_LOG=str(preflight),
        E2E_UV_LOG=str(uv_log),
        E2E_PYTEST_MARKER=str(pytest_marker),
        E2E_UV_SECRET=secret,
    )
    assert result.returncode == 1, (result.stdout, result.stderr)
    assert message in result.stderr
    assert not preflight.exists()
    assert not uv_log.exists()
    assert not pytest_marker.exists()
    assert sorted(item.name for item in artifact.iterdir()) == ["result.json"]
    _assert_copied_final_result(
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
def test_copied_e2e_gate_timeout_boundaries_accept_supported_values(
    tmp_path, timeout_value, outcome, reason_code, exit_code,
):
    secret = "secret-e2e-boundary-sentinel"
    case = _make_e2e_gate_case(tmp_path)
    artifact = _protocol_dir(tmp_path, "artifacts")
    pytest_marker = case / "pytest-entered"
    result = _run_copied_e2e_gate(
        case, artifact=artifact, timeout_value=timeout_value,
        E2E_PREFLIGHT_LOG=str(case / "preflight.log"),
        E2E_UV_LOG=str(case / "uv.log"),
        E2E_PYTEST_MARKER=str(pytest_marker),
        E2E_UV_SECRET=secret,
    )
    assert result.returncode == exit_code, (result.stdout, result.stderr)
    assert "gate timeout must" not in result.stderr
    _assert_copied_final_result(
        artifact, outcome=outcome, reason_code=reason_code, exit_code=exit_code,
    )
    if outcome == "PASS":
        assert pytest_marker.exists()
        assert {
            item.name for item in artifact.iterdir()
        } == {"case-01.json", "summary.json", "result.json"}
    else:
        assert not pytest_marker.exists()
        assert sorted(item.name for item in artifact.iterdir()) == ["result.json"]
    retained = "\n".join(
        path.read_text(encoding="utf-8") for path in artifact.iterdir()
    )
    assert secret not in result.stdout + result.stderr + retained


def test_copied_e2e_gate_reserve_exhaustion_is_prerequisite_without_pytest_or_reporter(
    tmp_path,
):
    secret = "secret-e2e-reserve-sentinel"
    case = _make_e2e_gate_case(tmp_path)
    artifact = _protocol_dir(tmp_path, "artifacts")
    preflight = case / "preflight.log"
    uv_log = case / "uv.log"
    pytest_marker = case / "pytest-entered"
    result = _run_copied_e2e_gate(
        case, artifact=artifact, timeout_value="90",
        E2E_PREFLIGHT_LOG=str(preflight),
        E2E_UV_LOG=str(uv_log),
        E2E_PYTEST_MARKER=str(pytest_marker),
        E2E_UV_SECRET=secret,
    )
    assert result.returncode == 1, (result.stdout, result.stderr)
    assert "gate timeout must" not in result.stderr
    assert "--version" in preflight.read_text(encoding="utf-8")
    uv_calls = uv_log.read_text(encoding="utf-8").splitlines()
    assert uv_calls
    assert not any("-m fixture_verify_e2e" in line for line in uv_calls)
    assert not pytest_marker.exists()
    assert sorted(item.name for item in artifact.iterdir()) == ["result.json"]
    _assert_copied_final_result(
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
def test_copied_e2e_gate_launched_process_status_is_environment_failure(
    tmp_path, status, reason_code,
):
    case = _make_e2e_gate_case(tmp_path)
    artifact = _protocol_dir(tmp_path, "artifacts")
    pytest_marker = case / "pytest-entered"
    result = _run_copied_e2e_gate(
        case, artifact=artifact,
        E2E_PYTEST_MARKER=str(pytest_marker),
        E2E_UV_PYTEST_EXIT=str(status),
    )
    assert result.returncode == status, (result.stdout, result.stderr)
    _assert_copied_final_result(
        artifact, outcome="ENVIRONMENT_FAILURE",
        reason_code=reason_code, exit_code=status,
    )
    assert not pytest_marker.exists()
    assert "PASS test_mini_case" not in result.stdout
    for path in artifact.iterdir():
        if path.name.startswith("case-"):
            receipt = json.loads(path.read_text(encoding="utf-8"))
            assert receipt["status"] != "pass"


@pytest.mark.parametrize(("mode", "exit_code", "outcome", "reason_code"), [
    ("assertion", 1, "TEST_FAILURE", "REQUIRED_CASE_ASSERTION_FAILED"),
    ("unknown", 7, "UNKNOWN", "GATE_RESULT_UNCLASSIFIED"),
])
def test_copied_e2e_gate_classifies_reported_assertion_and_unknown_exit(
    tmp_path, mode, exit_code, outcome, reason_code,
):
    secret = "secret-e2e-result-sentinel"
    case = _make_e2e_gate_case(tmp_path)
    artifact = _protocol_dir(tmp_path, "artifacts")
    result = _run_copied_e2e_gate(
        case, artifact=artifact,
        E2E_PYTEST_MARKER=str(case / "pytest-entered"),
        E2E_UV_SECRET=secret,
        E2E_UV_MODE=mode,
    )
    assert result.returncode == exit_code, (result.stdout, result.stderr)
    _assert_copied_final_result(
        artifact, outcome=outcome, reason_code=reason_code, exit_code=exit_code,
    )
    if mode == "assertion":
        receipt = json.loads((artifact / "case-01.json").read_text(encoding="utf-8"))
        assert receipt["status"] == "fail"
        assert receipt["diagnostic"]["status"] == "AVAILABLE"
    retained = "\n".join(
        path.read_text(encoding="utf-8") for path in artifact.iterdir()
    )
    for value in (secret, "secret-e2e-failure"):
        assert value not in result.stdout + result.stderr + retained


@pytest.mark.parametrize("kind", ["populated", "invalid-timeout"])
def test_copied_e2e_gate_directory_validation_precedes_invalid_timeout(
    tmp_path, kind,
):
    secret = "secret-e2e-evidence-sentinel"
    case = _make_e2e_gate_case(tmp_path)
    sentinel_dir = _protocol_dir(tmp_path, "supplied")
    if kind == "populated":
        sentinel = sentinel_dir / "prior.json"
        sentinel.write_text('{"sentinel":"prior evidence"}\n', encoding="utf-8")
        sentinel.chmod(0o600)
        artifact_value = str(sentinel_dir)
        expected = "supplied check artifact directory must be empty"
    else:
        artifact_value = "relative/artifacts"
        expected = "the supplied check artifact directory must be a nonempty absolute path"
    before = _directory_state(sentinel_dir)
    standalone = tmp_path / "standalone-parent" / "standalone"
    preflight = case / "preflight.log"
    pytest_marker = case / "pytest-entered"
    result = _run_copied_e2e_gate(
        case, timeout_value="invalid",
        CODEGRINDER_CHECK_ARTIFACT_DIR=artifact_value,
        CODEGRINDER_FIXTURE_VERIFY_E2E_EVIDENCE=str(standalone),
        E2E_PREFLIGHT_LOG=str(preflight),
        E2E_UV_LOG=str(case / "uv.log"),
        E2E_PYTEST_MARKER=str(pytest_marker),
        E2E_UV_SECRET=secret,
    )
    assert result.returncode != 0, (result.stdout, result.stderr)
    assert expected in result.stderr
    assert "gate timeout must" not in result.stderr
    assert _directory_state(sentinel_dir) == before
    assert not (sentinel_dir / "result.json").exists()
    assert not standalone.exists()
    assert not preflight.exists()
    assert not (case / "uv.log").exists()
    assert not pytest_marker.exists()
    assert secret not in result.stdout + result.stderr


H14_NAME = "test_h14_workflow_cancellation_before_and_after_launch"
H14_NODE = f"tests/test_fixture_verify_e2e.py::{H14_NAME}"


def _raise_h14_workflow_child_attribute(code: object):
    secret_child_output = "secret-h14-child-output"
    error = AssertionError(secret_child_output)
    error.workflow_child_exit_code = code
    raise error


@pytest.mark.parametrize(("code", "expected"), [
    (0, "WORKFLOW_CHILD_EXIT_0"),
    (1, "WORKFLOW_CHILD_EXIT_1"),
    (75, "WORKFLOW_CHILD_EXIT_75"),
    (255, "WORKFLOW_CHILD_EXIT_255"),
    (-9, "WORKFLOW_CHILD_EXIT_NEG_9"),
    (-255, "WORKFLOW_CHILD_EXIT_NEG_255"),
])
def test_h14_validated_child_exit_reason_survives_receipt_and_output(
    tmp_path, capsys, code, expected,
):
    source = (
        f"def {H14_NAME}():\n"
        "    secret_child_output = 'secret-h14-child-output'\n"
        "    print(secret_child_output)\n"
        "    error = AssertionError(secret_child_output)\n"
        f"    error.workflow_child_exit_code = {code!r}\n"
        "    raise error\n"
    )
    required = [f"test_gate_case.py::{H14_NAME}"]
    result, junit, diagnostics_dir = _run_plugin(tmp_path, source, [H14_NAME])
    assert result.returncode != 0
    assert "secret-h14-child-output" not in result.stdout + result.stderr
    assert "secret-h14-child-output" not in junit.read_text(encoding="utf-8")
    record = json.loads(
        (diagnostics_dir / f"{H14_NAME}.call.json").read_text(encoding="utf-8")
    )
    assert record["exception_type"] == "AssertionError"
    assert record["reason"] == expected
    assert "secret-h14-child-output" not in json.dumps(record)

    evidence = _protocol_dir(tmp_path, "evidence")
    work = _protocol_dir(tmp_path, "work")
    classification = work / "classification.json"
    report_result = report.main([
        "--diagnostics", str(diagnostics_dir),
        "--classification", str(classification),
        str(evidence), str(junit), str(result.returncode), *required,
    ])
    assert report_result != 0
    receipt = json.loads((evidence / "case-01.json").read_text(encoding="utf-8"))
    assert receipt["status"] == "fail"
    assert receipt["diagnostic"]["reason"] == expected
    assert receipt["diagnostic"]["child"] == {"status": "DIAGNOSTIC_UNAVAILABLE"}
    assert json.loads(classification.read_text(encoding="utf-8")) == {
        "version": 1,
        "outcome": "UNKNOWN",
        "reason_code": "GATE_RESULT_UNCLASSIFIED",
    }
    captured = capsys.readouterr()
    assert f"reason={expected}" in captured.out
    assert "child=DIAGNOSTIC_UNAVAILABLE" in captured.out
    assert "secret-h14-child-output" not in captured.out
    retained = "\n".join(
        path.read_text(encoding="utf-8") for path in evidence.iterdir()
    )
    assert "secret-h14-child-output" not in retained


@pytest.mark.parametrize("assignment", [
    "pass",
    "error.workflow_child_exit_code = 'secret-h14-child-output'",
    "error.workflow_child_exit_code = '75'",
    "error.workflow_child_exit_code = 256",
    "error.workflow_child_exit_code = -256",
    "error.workflow_child_exit_code = 999999999999",
    "error.workflow_child_exit_code = -999999999999",
    "error.workflow_child_exit_code = True",
    "error.workflow_child_exit_code = 75.0",
    "error.workflow_child_exit_code = ['secret-h14-child-output']",
])
def test_h14_malformed_or_secret_attributes_fall_back_to_generic_reason(
    tmp_path, assignment,
):
    source = (
        f"def {H14_NAME}():\n"
        "    secret_child_output = 'secret-h14-child-output'\n"
        "    print(secret_child_output)\n"
        "    error = AssertionError(secret_child_output)\n"
        f"    {assignment}\n"
        "    raise error\n"
    )
    result, junit, diagnostics_dir = _run_plugin(tmp_path, source, [H14_NAME])
    assert result.returncode != 0
    assert "secret-h14-child-output" not in result.stdout + result.stderr
    assert "secret-h14-child-output" not in junit.read_text(encoding="utf-8")
    record = json.loads(
        (diagnostics_dir / f"{H14_NAME}.call.json").read_text(encoding="utf-8")
    )
    assert record["reason"] == "ASSERTION_FAILED"
    assert "secret-h14-child-output" not in json.dumps(record)


def test_h14_attribute_access_error_falls_back_to_generic_reason(tmp_path):
    source = (
        "class SecretAttribute(AssertionError):\n"
        "    @property\n"
        "    def workflow_child_exit_code(self):\n"
        "        raise RuntimeError('secret-h14-child-output')\n"
        "\n"
        f"def {H14_NAME}():\n"
        "    raise SecretAttribute('secret-h14-child-output')\n"
    )
    result, junit, diagnostics_dir = _run_plugin(tmp_path, source, [H14_NAME])
    assert result.returncode != 0
    record = json.loads(
        (diagnostics_dir / f"{H14_NAME}.call.json").read_text(encoding="utf-8")
    )
    assert record["reason"] == "ASSERTION_FAILED"
    assert "secret-h14-child-output" not in json.dumps(record)
    assert "secret-h14-child-output" not in result.stdout + result.stderr
    assert "secret-h14-child-output" not in junit.read_text(encoding="utf-8")


def test_h14_repository_relative_location_and_receipt_retain_only_code(
    tmp_path, capsys,
):
    try:
        _raise_h14_workflow_child_attribute(75)
    except AssertionError as caught:
        error = caught
    else:  # pragma: no cover - helper always raises
        raise AssertionError("H14 helper did not raise")
    item = types.SimpleNamespace(
        nodeid=H14_NODE,
        funcargs={},
        path=ROOT / "tests" / "test_fixture_verify_e2e.py",
        location=("tests/test_fixture_verify_e2e.py", 0, H14_NAME),
    )
    report_object = types.SimpleNamespace(nodeid=H14_NODE, when="call")
    excinfo = types.SimpleNamespace(value=error, tb=error.__traceback__)
    record = diagnostics._build_record(item, report_object, excinfo)
    assert record["reason"] == "WORKFLOW_CHILD_EXIT_75"
    assert record["location"] == "repository"
    assert record["file"] == "tests/test_fixture_e2e_report.py"
    assert record["line"] > 0
    assert "secret-h14-child-output" not in json.dumps(record)

    evidence = _protocol_dir(tmp_path, "evidence")
    work = _protocol_dir(tmp_path, "work")
    diagnostics_dir = tmp_path / "diagnostics"
    diagnostics_dir.mkdir(mode=0o700, exist_ok=True)
    diagnostics_dir.chmod(0o700)
    _write_body(diagnostics_dir, f"{H14_NAME}.call.json", record)
    junit = tmp_path / "junit.xml"
    _write_junit(junit, [(H14_NAME, "fail", 1.0)])
    classification = work / "classification.json"
    result = report.main([
        "--diagnostics", str(diagnostics_dir),
        "--classification", str(classification),
        str(evidence), str(junit), "1", H14_NODE,
    ])
    assert result == 1
    receipt = json.loads((evidence / "case-01.json").read_text(encoding="utf-8"))
    assert receipt["diagnostic"]["reason"] == "WORKFLOW_CHILD_EXIT_75"
    assert receipt["diagnostic"]["location"] == "repository"
    assert receipt["diagnostic"]["file"] == "tests/test_fixture_e2e_report.py"
    assert receipt["diagnostic"]["line"] > 0
    assert receipt["diagnostic"]["child"] == {"status": "DIAGNOSTIC_UNAVAILABLE"}
    assert json.loads(classification.read_text(encoding="utf-8")) == {
        "version": 1,
        "outcome": "UNKNOWN",
        "reason_code": "GATE_RESULT_UNCLASSIFIED",
    }
    captured = capsys.readouterr()
    assert "reason=WORKFLOW_CHILD_EXIT_75" in captured.out
    assert "location=repository:tests/test_fixture_e2e_report.py:" in captured.out
    assert "child=DIAGNOSTIC_UNAVAILABLE" in captured.out
    assert "secret-h14-child-output" not in captured.out


def test_h14_child_exit_helper_bounds_the_attribute():
    from test_fixture_verify_e2e import _workflow_child_exit_error

    for value in (0, 1, 75, 255, -1, -9, -255):
        error = _workflow_child_exit_error(value)
        assert isinstance(error, AssertionError)
        assert error.workflow_child_exit_code == value
        assert str(error) == "workflow child returned an unexpected exit status"
    for value in (True, False, 256, -256, 1000000, -1000000, "75", 75.0, None):
        error = _workflow_child_exit_error(value)
        assert isinstance(error, AssertionError)
        assert not hasattr(error, "workflow_child_exit_code")


# ---------------------------------------------------------------------------
# Child-process diagnostic evidence
# ---------------------------------------------------------------------------


def _child_raise_inner(secret: str) -> None:
    raise ValueError(secret)


def _child_raise_outer(secret: str) -> None:
    try:
        _child_raise_inner(secret)
    except ValueError as cause:
        try:
            raise KeyError(secret)
        except KeyError as suppressed:
            error = RuntimeError(secret)
            error.code = "FIXTURE_READINESS_FAILED"
            error.__cause__ = cause
            error.__context__ = suppressed
            error.__suppress_context__ = True
            raise error


def _raises_child_outer():
    try:
        _child_raise_outer("secret-child-exception-message")
    except RuntimeError as caught:
        return caught
    raise AssertionError("expected RuntimeError")


def _private_child_directory(tmp_path: Path, name: str = "child-diagnostics") -> Path:
    directory = tmp_path / name
    directory.mkdir(mode=0o700, parents=True)
    directory.chmod(0o700)
    return directory


def _write_operation_phase(state: Path, operation_id: str, phase: str) -> None:
    operations = state / "operations"
    operations.mkdir(parents=True, mode=0o700, exist_ok=True)
    path = operations / "op.json"
    path.write_text(
        json.dumps({"operation_id": operation_id, "phase": phase}),
        encoding="utf-8",
    )
    path.chmod(0o600)


def test_child_diagnostic_retains_complete_safe_chain_phase_and_provider_fields(tmp_path):
    secret = "secret-child-exception-message"
    state = tmp_path / "state"
    _write_operation_phase(state, "OP-1", "PROVISIONING")
    error = _raises_child_outer()
    record = child_diagnostics.build_child_record(
        error,
        state_dir=state,
        operation_id="OP-1",
        child_exit_code=1,
        provider_stage="volume_create",
        provider_return_code=1,
    )
    assert record["version"] == 1
    assert record["status"] == "AVAILABLE"
    assert record["exception_type"] == "RuntimeError"
    assert record["location"] == "repository"
    assert record["file"] == "tests/test_fixture_e2e_report.py"
    assert record["line"] > 0
    assert len(record["frames"]) >= 2
    assert all(
        frame["file"] == "tests/test_fixture_e2e_report.py"
        for frame in record["frames"]
    )
    assert [entry["relation"] for entry in record["chain"]] == [
        "exception", "cause", "context",
    ]
    assert [entry["exception_type"] for entry in record["chain"]] == [
        "RuntimeError", "ValueError", "KeyError",
    ]
    assert all(entry["frames"] for entry in record["chain"])
    assert record["operation_phase"] == "PROVISIONING"
    assert record["error_code"] == "FIXTURE_READINESS_FAILED"
    assert record["child_exit_code"] == 1
    assert record["provider_stage"] == "volume_create"
    assert record["provider_return_code"] == 1
    text = json.dumps(record)
    assert secret not in text
    assert "secret-child-exception-message" not in text

    directory = _private_child_directory(tmp_path)
    destination = directory / "child.json"
    assert child_diagnostics.emit_child_diagnostic(
        destination,
        error,
        state_dir=state,
        operation_id="OP-1",
        child_exit_code=1,
        provider_stage="volume_create",
        provider_return_code=1,
    )
    assert destination.is_file()
    assert destination.stat().st_mode & 0o077 == 0
    assert destination.stat().st_nlink == 1
    assert secret.encode() not in destination.read_bytes()
    parsed = child_diagnostics.read_child_diagnostic(
        destination, expected_exit_code=1,
    )
    assert parsed.status == "AVAILABLE"
    assert parsed.exception_type == "RuntimeError"
    assert parsed.chain[0]["reason"] == record["reason"]
    assert parsed.operation_phase == "PROVISIONING"
    assert parsed.provider_stage == "volume_create"
    assert parsed.provider_return_code == 1
    with pytest.raises(child_diagnostics.ChildDiagnosticError):
        child_diagnostics.read_child_diagnostic(destination, expected_exit_code=2)
    previous = destination.read_bytes()
    assert not child_diagnostics.emit_child_diagnostic(
        destination, error, child_exit_code=1,
    )
    assert destination.read_bytes() == previous


def test_child_diagnostic_marks_incomplete_when_bounds_are_exceeded(tmp_path):
    secret = "secret-overflow-message"

    def recurse(depth: int) -> None:
        if depth:
            return recurse(depth - 1)
        raise RuntimeError(secret)

    try:
        recurse(10)
    except RuntimeError as caught:
        complete = caught
    complete_record = child_diagnostics.build_child_record(complete, child_exit_code=1)
    assert complete_record["status"] == "AVAILABLE"
    assert len(complete_record["frames"]) >= 11
    assert secret not in json.dumps(complete_record)

    try:
        recurse(child_diagnostics.MAX_CHILD_FRAMES + 5)
    except RuntimeError as caught:
        deep = caught
    record = child_diagnostics.build_child_record(deep, child_exit_code=1)
    assert record == {"version": 1, "status": "INCOMPLETE"}
    assert secret not in json.dumps(record)

    chain = RuntimeError(secret)
    pointer = chain
    for _ in range(child_diagnostics.MAX_CHILD_CHAIN + 1):
        cause = ValueError(secret)
        pointer.__cause__ = cause
        pointer = cause
    assert child_diagnostics.build_child_record(chain, child_exit_code=1) == {
        "version": 1,
        "status": "INCOMPLETE",
    }

    directory = _private_child_directory(tmp_path, "incomplete-dir")
    destination = directory / "child.json"
    assert child_diagnostics.emit_child_diagnostic(destination, deep, child_exit_code=1)
    parsed = child_diagnostics.read_child_diagnostic(destination, expected_exit_code=1)
    assert parsed.status == "INCOMPLETE"
    assert parsed.payload() == {"status": "INCOMPLETE"}
    assert secret.encode() not in destination.read_bytes()


def test_child_diagnostic_rejects_unsafe_missing_and_malformed_evidence(tmp_path):
    error = _raises_child_outer()
    record = child_diagnostics.build_child_record(error, child_exit_code=1)
    directory = _private_child_directory(tmp_path)
    valid = directory / "valid.json"
    valid.write_text(json.dumps(record, sort_keys=True) + "\n", encoding="utf-8")
    valid.chmod(0o600)
    assert child_diagnostics.read_child_diagnostic(valid, expected_exit_code=1).status == "AVAILABLE"

    with pytest.raises(child_diagnostics.ChildDiagnosticError):
        child_diagnostics.read_child_diagnostic(directory / "missing.json")
    with pytest.raises(child_diagnostics.ChildDiagnosticError):
        child_diagnostics.read_child_diagnostic("relative/child.json")

    symlink = directory / "symlink.json"
    symlink.symlink_to(valid)
    with pytest.raises(child_diagnostics.ChildDiagnosticError):
        child_diagnostics.read_child_diagnostic(symlink)
    hardlink = directory / "hardlink.json"
    os.link(valid, hardlink)
    with pytest.raises(child_diagnostics.ChildDiagnosticError):
        child_diagnostics.read_child_diagnostic(hardlink)
    hardlink.unlink()
    nonprivate = directory / "nonprivate.json"
    nonprivate.write_bytes(valid.read_bytes())
    nonprivate.chmod(0o644)
    with pytest.raises(child_diagnostics.ChildDiagnosticError):
        child_diagnostics.read_child_diagnostic(nonprivate)
    oversized = directory / "oversized.json"
    oversized.write_bytes(b"x" * (child_diagnostics.MAX_CHILD_DIAGNOSTIC_BYTES + 1))
    oversized.chmod(0o600)
    with pytest.raises(child_diagnostics.ChildDiagnosticError):
        child_diagnostics.read_child_diagnostic(oversized)
    open_directory = directory / "open-parent"
    open_directory.mkdir()
    open_directory.chmod(0o755)
    open_file = open_directory / "child.json"
    open_file.write_text(json.dumps(record), encoding="utf-8")
    open_file.chmod(0o600)
    with pytest.raises(child_diagnostics.ChildDiagnosticError):
        child_diagnostics.read_child_diagnostic(open_file)

    mutations = [
        {"version": True},
        {"version": 2},
        {"status": "UNKNOWN"},
        {"extra": "secret"},
        {"exception_type": "SecretException"},
        {"reason": "line\nsecret"},
        {"file": "/etc/passwd.py"},
        {"file": "../secret.py"},
        {"location": "fallback", "file": "private/secret.py"},
        {"line": 0},
        {"frames": []},
        {"child_exit_code": 256},
        {"operation_phase": "NOT_A_PHASE"},
        {"error_code": "SECRET_CODE"},
        {"provider_stage": "secret-stage"},
        {"provider_stage": None, "provider_return_code": 1},
    ]
    for index, mutation in enumerate(mutations):
        body = dict(record)
        body.update(mutation)
        bad = directory / f"bad-{index}.json"
        bad.write_text(json.dumps(body), encoding="utf-8")
        bad.chmod(0o600)
        with pytest.raises(child_diagnostics.ChildDiagnosticError):
            child_diagnostics.read_child_diagnostic(bad)


def _child_payload_body(**overrides: object) -> dict[str, object]:
    entry = {
        "relation": "exception",
        "exception_type": "RuntimeError",
        "reason": "raise RuntimeError",
        "location": "repository",
        "file": SOURCE_FILE,
        "line": 30,
        "frames": [{"file": SOURCE_FILE, "line": 30}],
    }
    body: dict[str, object] = {
        "status": "AVAILABLE",
        "exception_type": "RuntimeError",
        "reason": "raise RuntimeError",
        "location": "repository",
        "file": SOURCE_FILE,
        "line": 30,
        "frames": [{"file": SOURCE_FILE, "line": 30}],
        "chain": [entry],
        "operation_phase": "PROVISIONING",
        "error_code": None,
        "child_exit_code": 1,
        "provider_stage": "volume_create",
        "provider_return_code": 1,
    }
    body.update(overrides)
    return body


def test_reporter_accepts_valid_child_evidence_and_rejects_malformed(tmp_path):
    diagnostics_dir = tmp_path / "diagnostics"
    _write_body(
        diagnostics_dir, "good.json",
        _diagnostic_body(
            NODE_ONE, "call", reason="RUNTIME_CHILD_EXIT_1",
            child=_child_payload_body(),
        ),
    )
    parsed = report.read_diagnostics(diagnostics_dir, (NODE_ONE,))
    child = parsed[NODE_ONE]["call"].child
    assert child is not None
    assert child.status == "AVAILABLE"
    assert child.provider_stage == "volume_create"
    assert child.operation_phase == "PROVISIONING"

    bad_children = [
        "not-a-dict",
        {"status": "OTHER"},
        _child_payload_body(status="INCOMPLETE"),
        _child_payload_body(file="private/secret.py"),
        _child_payload_body(provider_stage="secret-stage"),
        _child_payload_body(frames=[{"file": SOURCE_FILE, "line": 30}, {"file": "../x.py", "line": 1}]),
        {**_child_payload_body(), "extra": "secret"},
    ]
    for index, child in enumerate(bad_children):
        directory = tmp_path / f"bad-{index}"
        _write_body(
            directory, "bad.json",
            _diagnostic_body(
                NODE_ONE, "call", reason="RUNTIME_CHILD_EXIT_1", child=child,
            ),
        )
        with pytest.raises(report.ReportError):
            report.read_diagnostics(directory, (NODE_ONE,))
    missing = tmp_path / "missing-child"
    _write_body(
        missing, "bad.json",
        _diagnostic_body(NODE_ONE, "call", reason="RUNTIME_CHILD_EXIT_1"),
    )
    with pytest.raises(report.ReportError):
        report.read_diagnostics(missing, (NODE_ONE,))


def test_plugin_retains_validated_child_record_for_runtime_exit_marker(
    tmp_path, capsys,
):
    child_error = _raises_child_outer()
    record = child_diagnostics.build_child_record(
        child_error, child_exit_code=1,
        provider_stage="volume_create", provider_return_code=1,
    )
    directory = _private_child_directory(tmp_path, "child-evidence")
    child_path = directory / "child.json"
    child_path.write_text(json.dumps(record, sort_keys=True) + "\n", encoding="utf-8")
    child_path.chmod(0o600)
    source = (
        "def test_r9_like_child_exit():\n"
        "    secret = 'secret-runtime-child-output'\n"
        "    print(secret)\n"
        "    error = AssertionError(secret)\n"
        "    error.runtime_child_exit_code = 1\n"
        f"    error.child_diagnostic_path = {str(child_path)!r}\n"
        "    raise error\n"
    )
    required = ["test_gate_case.py::test_r9_like_child_exit"]
    result, junit, diagnostics_dir = _run_plugin(
        tmp_path, source, ["test_r9_like_child_exit"],
    )
    assert result.returncode != 0
    assert "secret-runtime-child-output" not in result.stdout + result.stderr
    assert "secret-runtime-child-output" not in junit.read_text(encoding="utf-8")
    saved = json.loads(
        (diagnostics_dir / "test_r9_like_child_exit.call.json").read_text(
            encoding="utf-8",
        )
    )
    assert saved["reason"] == "RUNTIME_CHILD_EXIT_1"
    assert saved["child"]["status"] == "AVAILABLE"
    assert saved["child"]["child_exit_code"] == 1
    assert saved["child"]["exception_type"] == "RuntimeError"
    assert saved["child"]["operation_phase"] is None
    assert saved["child"]["provider_stage"] == "volume_create"
    assert saved["child"]["provider_return_code"] == 1
    assert saved["child"]["frames"]
    assert "secret-runtime-child-output" not in json.dumps(saved)

    evidence = _protocol_dir(tmp_path, "evidence")
    work = _protocol_dir(tmp_path, "work")
    classification = work / "classification.json"
    assert report.main([
        "--diagnostics", str(diagnostics_dir),
        "--classification", str(classification),
        str(evidence), str(junit), str(result.returncode), *required,
    ]) != 0
    receipt = json.loads((evidence / "case-01.json").read_text(encoding="utf-8"))
    assert receipt["diagnostic"]["reason"] == "RUNTIME_CHILD_EXIT_1"
    assert receipt["diagnostic"]["child"]["status"] == "AVAILABLE"
    assert receipt["diagnostic"]["child"]["child_exit_code"] == 1
    assert json.loads(classification.read_text(encoding="utf-8")) == {
        "version": 1,
        "outcome": "UNKNOWN",
        "reason_code": "GATE_RESULT_UNCLASSIFIED",
    }
    captured = capsys.readouterr()
    assert "reason=RUNTIME_CHILD_EXIT_1" in captured.out
    assert "child_exit=1" in captured.out
    assert "child_provider_stage=volume_create" in captured.out
    assert "secret-runtime-child-output" not in captured.out


def test_plugin_marks_absent_or_malformed_child_record_unavailable(tmp_path, capsys):
    malformed = _private_child_directory(tmp_path, "bad-child")
    malformed_path = malformed / "child.json"
    malformed_path.write_text("{not-json", encoding="utf-8")
    malformed_path.chmod(0o600)
    for label, path_value in (
        ("missing", None),
        ("malformed", str(malformed_path)),
    ):
        source = (
            "def test_r9_like_child_exit():\n"
            "    secret = 'secret-runtime-child-output'\n"
            "    error = AssertionError(secret)\n"
            "    error.runtime_child_exit_code = 1\n"
            + (
                f"    error.child_diagnostic_path = {path_value!r}\n"
                if path_value is not None else ""
            )
            + "    raise error\n"
        )
        case = tmp_path / label
        case.mkdir()
        result, junit, diagnostics_dir = _run_plugin(
            case, source, ["test_r9_like_child_exit"],
        )
        assert result.returncode != 0
        saved = json.loads(
            (diagnostics_dir / "test_r9_like_child_exit.call.json").read_text(
                encoding="utf-8",
            )
        )
        assert saved["reason"] == "RUNTIME_CHILD_EXIT_1"
        assert saved["child"] == {"status": "DIAGNOSTIC_UNAVAILABLE"}
        evidence = _protocol_dir(case, "evidence")
        work = _protocol_dir(case, "work")
        classification = work / "classification.json"
        assert report.main([
            "--diagnostics", str(diagnostics_dir),
            "--classification", str(classification),
            str(evidence), str(junit), str(result.returncode),
            "test_gate_case.py::test_r9_like_child_exit",
        ]) != 0
        receipt = json.loads((evidence / "case-01.json").read_text(encoding="utf-8"))
        assert receipt["diagnostic"]["child"] == {"status": "DIAGNOSTIC_UNAVAILABLE"}
        assert json.loads(classification.read_text(encoding="utf-8"))["outcome"] == "UNKNOWN"
        captured = capsys.readouterr()
        assert "child=DIAGNOSTIC_UNAVAILABLE" in captured.out
        assert "secret-runtime-child-output" not in captured.out


def test_classification_maps_evidenced_environment_diagnostic_codes():
    for code, reason in (
        ("FIXTURE_PROVIDER_UNAVAILABLE", "GATE_PREREQUISITE_FAILED"),
        ("FIXTURE_SOURCE_UNAVAILABLE", "GATE_PREREQUISITE_FAILED"),
        ("FIXTURE_CONFIG_INVALID", "GATE_PREREQUISITE_FAILED"),
        ("FIXTURE_WORKLOAD_LAUNCH_FAILED", "GATE_PROCESS_FAILURE"),
        ("FIXTURE_TIMEOUT", "GATE_TIMEOUT"),
    ):
        diagnostic = report.Diagnostic(
            node_id=NODE_TWO, case_id=NAME_TWO, phase="call",
            exception_type="FixtureLifecycleError", reason="raise FixtureLifecycleError",
            location="repository", file=SOURCE_FILE, line=10,
            frames=((SOURCE_FILE, 10),), fixture_phase="READY", error_code=code,
        )
        receipts = [
            report.CaseReceipt(NAME_ONE, "pass", 1.0),
            report.CaseReceipt(NAME_TWO, "fail", 1.0, diagnostic),
        ]
        assert report.classify_gate(receipts, 1) == report.GateClassification(
            "ENVIRONMENT_FAILURE", reason,
        )


def test_reporter_accepts_and_prints_allowlisted_agent_process_form(tmp_path):
    diagnostics_dir = tmp_path / "diagnostics"
    _write_body(
        diagnostics_dir, "agent.json",
        _diagnostic_body(
            NODE_TWO, "call",
            reason="assert installed Pi interpreter identity mismatch",
            error_code="FIXTURE_PROCESS_IDENTITY_INVALID",
            process_form="PI_NODE_HIDDEN_SCRIPT",
        ),
    )
    parsed = report.read_diagnostics(diagnostics_dir, (NODE_ONE, NODE_TWO))
    diagnostic = parsed[NODE_TWO]["call"]
    assert diagnostic.error_code == "FIXTURE_PROCESS_IDENTITY_INVALID"
    assert diagnostic.process_form == "PI_NODE_HIDDEN_SCRIPT"
    evidence = _protocol_dir(tmp_path, "evidence")
    junit = tmp_path / "junit.xml"
    _write_junit(junit, [(NAME_ONE, "pass", 1.0), (NAME_TWO, "fail", 1.0)])
    assert report.main([
        "--diagnostics", str(diagnostics_dir),
        str(evidence), str(junit), "1", NODE_ONE, NODE_TWO,
    ]) == 1
    receipt = json.loads((evidence / "case-02.json").read_text(encoding="utf-8"))
    assert receipt["diagnostic"]["error_code"] == "FIXTURE_PROCESS_IDENTITY_INVALID"
    assert receipt["diagnostic"]["process_form"] == "PI_NODE_HIDDEN_SCRIPT"


def test_diagnostics_plugin_retains_safe_agent_code_and_process_form(tmp_path):
    source = (
        "def test_agent_failure():\n"
        "    secret = 'secret-agent-message'\n"
        "    error = AssertionError(secret)\n"
        "    error.code = 'FIXTURE_PROCESS_IDENTITY_INVALID'\n"
        "    error.process_form = 'PI_NODE_HIDDEN_SCRIPT'\n"
        "    raise error\n"
        "\n"
        "def test_invalid_metadata_is_dropped():\n"
        "    error = AssertionError('secret-invalid-message')\n"
        "    error.code = 'SECRET_CODE'\n"
        "    error.process_form = 'SECRET_PROCESS_FORM'\n"
        "    raise error\n"
    )
    required = ["test_agent_failure", "test_invalid_metadata_is_dropped"]
    result, junit, diagnostics_dir = _run_plugin(tmp_path, source, required)
    assert result.returncode != 0
    assert "secret-" not in result.stdout + result.stderr
    agent = json.loads(
        (diagnostics_dir / "test_agent_failure.call.json").read_text(
            encoding="utf-8",
        )
    )
    invalid = json.loads(
        (diagnostics_dir / "test_invalid_metadata_is_dropped.call.json").read_text(
            encoding="utf-8",
        )
    )
    assert agent["error_code"] == "FIXTURE_PROCESS_IDENTITY_INVALID"
    assert agent["process_form"] == "PI_NODE_HIDDEN_SCRIPT"
    assert invalid["error_code"] is None
    assert invalid["process_form"] is None
    assert "SECRET_" not in json.dumps([agent, invalid])
    assert "secret-" not in json.dumps([agent, invalid])
    evidence = _protocol_dir(tmp_path, "evidence")
    work = _protocol_dir(tmp_path, "work")
    classification = work / "classification.json"
    required_nodes = [f"test_gate_case.py::{name}" for name in required]
    assert report.main([
        "--diagnostics", str(diagnostics_dir),
        "--classification", str(classification),
        str(evidence), str(junit), str(result.returncode), *required_nodes,
    ]) != 0
    receipt = json.loads((evidence / "case-01.json").read_text(encoding="utf-8"))
    assert receipt["diagnostic"]["error_code"] == "FIXTURE_PROCESS_IDENTITY_INVALID"
    assert receipt["diagnostic"]["process_form"] == "PI_NODE_HIDDEN_SCRIPT"
    assert json.loads(classification.read_text(encoding="utf-8")) == {
        "version": 1,
        "outcome": "TEST_FAILURE",
        "reason_code": "REQUIRED_CASE_ASSERTION_FAILED",
    }


def _native_evidence_body(**overrides: object) -> dict[str, object]:
    body: dict[str, object] = {
        "evidence_complete": "COMPLETE",
        "helper_match_count": "ONE",
        "terminal_outcome": "SUCCESS",
        "terminal_exit_code": 0,
        "helper_failure_code": None,
        "host_persistence": "NOT_ATTEMPTED",
        "failure_ids": [],
    }
    body.update(overrides)
    return body


def test_reporter_accepts_and_prints_allowlisted_native_evidence(tmp_path, capsys):
    evidence = _protocol_dir(tmp_path, "evidence")
    diagnostics_dir = tmp_path / "diagnostics"
    junit = tmp_path / "junit.xml"
    _write_junit(junit, [(NAME_ONE, "pass", 1.0), (NAME_TWO, "fail", 1.0)])
    body = _native_evidence_body(
        helper_failure_code="FIXTURE_S3_TRANSPORT_FAILURE",
        terminal_outcome="FAILURE",
        terminal_exit_code=23,
        host_persistence="FAILED",
    )
    _write_diagnostic(
        diagnostics_dir, NODE_TWO, "call",
        error_code="FIXTURE_HOST_PERSISTENCE_FAILED",
        native_evidence=body,
    )
    parsed = report.read_diagnostics(diagnostics_dir, (NODE_ONE, NODE_TWO))
    native = parsed[NODE_TWO]["call"].native_evidence
    assert native == report.NativeEvidence(
        evidence_complete="COMPLETE",
        helper_match_count="ONE",
        terminal_outcome="FAILURE",
        terminal_exit_code=23,
        helper_failure_code="FIXTURE_S3_TRANSPORT_FAILURE",
        host_persistence="FAILED",
    )
    result = report.main([
        "--diagnostics", str(diagnostics_dir),
        str(evidence), str(junit), "1", NODE_ONE, NODE_TWO,
    ])
    assert result == 1
    receipt = json.loads((evidence / "case-02.json").read_text(encoding="utf-8"))
    assert receipt["diagnostic"]["native_evidence"] == body
    assert receipt["diagnostic"]["error_code"] == "FIXTURE_HOST_PERSISTENCE_FAILED"
    out = capsys.readouterr().out
    assert (
        "native_evidence=COMPLETE,ONE,FAILURE,exit=23,"
        "helper=FIXTURE_S3_TRANSPORT_FAILURE,persistence=FAILED"
    ) in out
    assert "secret" not in out


@pytest.mark.parametrize(("name", "overrides"), [
    ("missing-key.json", {"evidence_complete": "COMPLETE"}),
    ("extra-key.json", {**_native_evidence_body(), "extra": True}),
    ("complete.json", {"evidence_complete": "MAYBE"}),
    ("count.json", {"helper_match_count": "TWO"}),
    ("terminal.json", {"terminal_outcome": "PASS"}),
    ("persistence.json", {"host_persistence": "UNKNOWN"}),
    ("exit-bool.json", {"terminal_exit_code": True}),
    ("exit-range.json", {"terminal_exit_code": 999}),
    ("helper.json", {"helper_failure_code": "SECRET_HELPER_CODE"}),
    (
        "ids-on-success.json",
        {"failure_ids": ["RUSTFS_ENDPOINT_MISSING"]},
    ),
    (
        "ids-incomplete.json",
        {
            "evidence_complete": "INCOMPLETE", "terminal_outcome": "FAILURE",
            "terminal_exit_code": 23,
            "helper_failure_code": "FIXTURE_VALIDATION_FAILED",
            "failure_ids": ["RUSTFS_ENDPOINT_MISSING"],
        },
    ),
    (
        "ids-no-code.json",
        {
            "terminal_outcome": "FAILURE", "terminal_exit_code": 23,
            "helper_failure_code": None,
            "failure_ids": ["RUSTFS_ENDPOINT_MISSING"],
        },
    ),
])
def test_reporter_rejects_malformed_native_evidence(tmp_path, name, overrides):
    diagnostics_dir = tmp_path / "diagnostics"
    value = dict(overrides)
    if name == "missing-key.json":
        value = _native_evidence_body()
        value.pop("helper_match_count")
    _write_body(
        diagnostics_dir, name,
        _diagnostic_body(NODE_ONE, "call", native_evidence=value),
    )
    with pytest.raises(report.ReportError):
        report.read_diagnostics(diagnostics_dir, (NODE_ONE,))


@pytest.mark.parametrize(("error_code", "outcome", "reason_code"), [
    ("FIXTURE_NATIVE_EVIDENCE_MISSING", "UNKNOWN", "GATE_RESULT_UNCLASSIFIED"),
    ("FIXTURE_NATIVE_EVIDENCE_INCOMPLETE", "UNKNOWN", "GATE_RESULT_UNCLASSIFIED"),
    ("FIXTURE_NATIVE_EVIDENCE_AMBIGUOUS", "UNKNOWN", "GATE_RESULT_UNCLASSIFIED"),
    ("FIXTURE_HOST_PERSISTENCE_FAILED", "ENVIRONMENT_FAILURE", "GATE_REPORT_FAILED"),
    ("FIXTURE_S3_TRANSPORT_FAILURE", "ENVIRONMENT_FAILURE", "GATE_PREREQUISITE_FAILED"),
    ("FIXTURE_OWNERSHIP_INVALID", "TEST_FAILURE", "REQUIRED_CASE_ASSERTION_FAILED"),
])
def test_29_case_report_classifies_native_evidence_outcomes(
    tmp_path, capsys, error_code, outcome, reason_code,
):
    evidence = _protocol_dir(tmp_path, f"evidence-{error_code}")
    diagnostics_dir = tmp_path / f"diagnostics-{error_code}"
    diagnostics_dir.mkdir(mode=0o700)
    diagnostics_dir.chmod(0o700)
    junit = tmp_path / f"junit-{error_code}.xml"
    failing = "test_n21_installed_codex_complete_owned_workflow"
    _write_real_junit(junit, failing)
    node = f"tests/test_fixture_verify_e2e.py::{failing}"
    _write_diagnostic(
        diagnostics_dir, node, "call",
        error_code=error_code,
        reason="assert native helper evidence",
        native_evidence=_native_evidence_body(),
    )
    outcomes, duplicates = report.read_outcomes(junit, REQUIRED_NODE_IDS)
    parsed = report.read_diagnostics(diagnostics_dir, REQUIRED_NODE_IDS)
    receipts = report.build_receipts(
        REQUIRED_NODE_IDS, outcomes, duplicates, 1, parsed,
    )
    assert len(receipts) == 33
    assert report.classify_gate(receipts, 1) == (
        report.GateClassification(outcome, reason_code)
    )
    assert report.main([
        "--diagnostics", str(diagnostics_dir),
        str(evidence), str(junit), "1", *REQUIRED_NODE_IDS,
    ]) == 1
    index = REQUIRED_CASE_NAMES.index(failing) + 1
    receipt = json.loads(
        (evidence / f"case-{index:02d}.json").read_text(encoding="utf-8"),
    )
    assert receipt["diagnostic"]["native_evidence"]["helper_match_count"] == "ONE"
    assert receipt["diagnostic"]["error_code"] == error_code
    capsys.readouterr()


def test_diagnostics_plugin_retains_only_allowlisted_native_evidence(tmp_path):
    source = (
        "def test_valid_native_evidence():\n"
        "    error = AssertionError('secret-native-message')\n"
        "    error.code = 'FIXTURE_NATIVE_EVIDENCE_MISSING'\n"
        "    error.native_evidence = {\n"
        "        'evidence_complete': 'COMPLETE',\n"
        "        'helper_match_count': 'ZERO',\n"
        "        'terminal_outcome': 'UNKNOWN',\n"
        "        'terminal_exit_code': None,\n"
        "        'helper_failure_code': None,\n"
        "        'host_persistence': 'NOT_ATTEMPTED',\n"
        "        'failure_ids': [],\n"
        "    }\n"
        "    raise error\n"
        "\n"
        "def test_invalid_native_evidence():\n"
        "    error = AssertionError('secret-native-message')\n"
        "    error.code = 'FIXTURE_NATIVE_EVIDENCE_MISSING'\n"
        "    error.native_evidence = {\n"
        "        'evidence_complete': 'COMPLETE',\n"
        "        'helper_match_count': 'secret-unbounded-value',\n"
        "        'terminal_outcome': 'UNKNOWN',\n"
        "        'terminal_exit_code': None,\n"
        "        'helper_failure_code': 'SECRET_FAILURE_CODE',\n"
        "        'host_persistence': 'NOT_ATTEMPTED',\n"
        "        'failure_ids': [],\n"
        "    }\n"
        "    raise error\n"
    )
    required = ["test_valid_native_evidence", "test_invalid_native_evidence"]
    result, junit, diagnostics_dir = _run_plugin(tmp_path, source, required)
    assert result.returncode != 0
    valid = json.loads(
        (diagnostics_dir / "test_valid_native_evidence.call.json").read_text(
            encoding="utf-8",
        )
    )
    invalid = json.loads(
        (diagnostics_dir / "test_invalid_native_evidence.call.json").read_text(
            encoding="utf-8",
        )
    )
    assert valid["native_evidence"] == _native_evidence_body(
        helper_match_count="ZERO", terminal_outcome="UNKNOWN",
        terminal_exit_code=None,
    )
    assert "native_evidence" not in invalid
    retained = json.dumps([valid, invalid])
    assert "secret-" not in retained
    assert "secret-" not in result.stdout + result.stderr
    assert "secret-" not in junit.read_text(encoding="utf-8")


def _command_shape_body(**overrides: object) -> dict[str, object]:
    body: dict[str, object] = {
        "expected_path_references": "ONE",
        "interpreter_exact": True,
        "nonce_literal_present": True,
        "nonce_separate_argument": True,
        "extra_shell_syntax": True,
        "terminal_seen": True,
        "frame_parseable_completed": True,
    }
    body.update(overrides)
    return body


def _native_shape_evidence_body(**overrides: object) -> dict[str, object]:
    body = _native_evidence_body(
        helper_match_count="ZERO", terminal_outcome="UNKNOWN",
        terminal_exit_code=None, command_shape=_command_shape_body(),
    )
    body.update(overrides)
    return body


def test_reporter_retains_bounded_native_command_shape_without_commands(
    tmp_path, capsys,
):
    diagnostics_dir = _protocol_dir(tmp_path, "shape-diagnostics")
    evidence = _protocol_dir(tmp_path, "shape-evidence")
    junit = tmp_path / "shape-junit.xml"
    _write_junit(junit, [(NAME_ONE, "pass", 1.0), (NAME_TWO, "fail", 1.0)])
    body = _native_shape_evidence_body()
    _write_diagnostic(
        diagnostics_dir, NODE_TWO, "call",
        error_code="FIXTURE_NATIVE_EVIDENCE_MISSING",
        native_evidence=body,
    )
    parsed = report.read_diagnostics(diagnostics_dir, (NODE_ONE, NODE_TWO))
    native = parsed[NODE_TWO]["call"].native_evidence
    assert native is not None
    assert native.command_shape == report.NativeCommandShape(
        expected_path_references="ONE",
        interpreter_exact=True,
        nonce_literal_present=True,
        nonce_separate_argument=True,
        extra_shell_syntax=True,
        terminal_seen=True,
        frame_parseable_completed=True,
    )
    assert report.main([
        "--diagnostics", str(diagnostics_dir),
        str(evidence), str(junit), "1", NODE_ONE, NODE_TWO,
    ]) == 1
    receipt_path = evidence / "case-02.json"
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert receipt["diagnostic"]["native_evidence"] == body
    assert receipt["diagnostic"]["error_code"] == "FIXTURE_NATIVE_EVIDENCE_MISSING"
    assert receipt_path.stat().st_mode & 0o077 == 0
    out = capsys.readouterr().out
    assert (
        "native_evidence=COMPLETE,ZERO,UNKNOWN,exit=None,"
        "helper=None,persistence=NOT_ATTEMPTED,failure_ids=NONE"
    ) in out
    assert (
        "command_shape=ONE,interpreter=True,nonce_literal=True,"
        "nonce_arg=True,extra_syntax=True,terminal=True,frame=True"
    ) in out
    assert "secret" not in out
    # A zero-match shape never classifies as a source-defect TEST_FAILURE.
    outcomes, duplicates = report.read_outcomes(junit, (NODE_ONE, NODE_TWO))
    receipts = report.build_receipts(
        (NODE_ONE, NODE_TWO), outcomes, duplicates, 1, parsed,
    )
    assert report.classify_gate(receipts, 1) == report.GateClassification(
        "UNKNOWN", "GATE_RESULT_UNCLASSIFIED",
    )


@pytest.mark.parametrize(("name", "overrides"), [
    ("shape-not-object", {"command_shape": ["secret-shape"]}),
    ("shape-extra-key", {"command_shape": {
        **_command_shape_body(), "command": "secret-command",
    }}),
    ("shape-unknown-refs", {"command_shape": _command_shape_body(
        expected_path_references="TWO",
    )}),
    ("shape-bad-bool", {"command_shape": _command_shape_body(
        extra_shell_syntax=1,
    )}),
    ("shape-one-null", {"command_shape": _command_shape_body(
        terminal_seen=None,
    )}),
    ("shape-none-flags", {"command_shape": {
        **{key: None for key in _command_shape_body()},
        "expected_path_references": "NONE",
        "interpreter_exact": True,
    }}),
    ("shape-nonce-contradiction", {"command_shape": _command_shape_body(
        nonce_separate_argument=True, nonce_literal_present=False,
    )}),
    ("shape-frame-contradiction", {"command_shape": _command_shape_body(
        frame_parseable_completed=True, terminal_seen=False,
    )}),
    ("shape-with-one-match", {
        "helper_match_count": "ONE", "terminal_outcome": "SUCCESS",
        "terminal_exit_code": 0,
        "command_shape": _command_shape_body(),
    }),
])
def test_reporter_rejects_malformed_native_command_shape(
    tmp_path, name, overrides,
):
    diagnostics_dir = tmp_path / "diagnostics"
    value = _native_shape_evidence_body()
    value.update(overrides)
    _write_body(
        diagnostics_dir, name,
        _diagnostic_body(NODE_ONE, "call", native_evidence=value),
    )
    with pytest.raises(report.ReportError):
        report.read_diagnostics(diagnostics_dir, (NODE_ONE,))


def test_native_command_shape_receipt_survives_source_cleanup_and_stays_private(
    tmp_path, capsys,
):
    secret = "secret-native-command-shape-token"
    shape = _command_shape_body()
    source = (
        "import sys\n"
        f"sys.path.insert(0, {str(SCRIPTS)!r})\n"
        "from fixture_e2e_schema import validate_native_command_shape\n"
        "def test_native_shape_failure():\n"
        f"    command = {secret!r}\n"
        "    error = AssertionError(command)\n"
        "    error.code = 'FIXTURE_NATIVE_EVIDENCE_MISSING'\n"
        "    error.native_evidence = {\n"
        "        'evidence_complete': 'COMPLETE',\n"
        "        'helper_match_count': 'ZERO',\n"
        "        'terminal_outcome': 'UNKNOWN',\n"
        "        'terminal_exit_code': None,\n"
        "        'helper_failure_code': None,\n"
        "        'host_persistence': 'NOT_ATTEMPTED',\n"
        "        'failure_ids': [],\n"
        f"        'command_shape': {shape!r},\n"
        "    }\n"
        "    assert validate_native_command_shape(error.native_evidence['command_shape']) is not None\n"
        "    raise error\n"
    )
    result, junit, diagnostics_dir = _run_plugin(
        tmp_path, source, ["test_native_shape_failure"],
    )
    assert result.returncode != 0
    # Remove the disposable test source and record before reporting; the
    # bounded private case receipt must still retain only safe shape flags.
    (tmp_path / "test_gate_case.py").unlink()
    evidence = _protocol_dir(tmp_path, "shape-cleanup-evidence")
    work = _protocol_dir(tmp_path, "shape-cleanup-work")
    classification = work / "classification.json"
    assert report.main([
        "--diagnostics", str(diagnostics_dir),
        "--classification", str(classification),
        str(evidence), str(junit), str(result.returncode),
        "test_gate_case.py::test_native_shape_failure",
    ]) != 0
    receipt_path = evidence / "case-01.json"
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert receipt["status"] == "fail"
    assert receipt["diagnostic"]["error_code"] == "FIXTURE_NATIVE_EVIDENCE_MISSING"
    native = receipt["diagnostic"]["native_evidence"]
    assert native["helper_match_count"] == "ZERO"
    assert native["terminal_outcome"] == "UNKNOWN"
    assert native["host_persistence"] == "NOT_ATTEMPTED"
    assert native["command_shape"] == shape
    assert json.loads(classification.read_text(encoding="utf-8")) == {
        "version": 1,
        "outcome": "UNKNOWN",
        "reason_code": "GATE_RESULT_UNCLASSIFIED",
    }
    serialized = json.dumps(receipt)
    assert secret not in serialized
    assert secret not in capsys.readouterr().out + capsys.readouterr().err


def test_diagnostics_plugin_rejects_invalid_native_command_shape(tmp_path):
    secret = "secret-invalid-shape"
    valid_shape = _command_shape_body()
    invalid_shape = _command_shape_body(
        nonce_separate_argument=True, nonce_literal_present=False,
    )
    source = (
        "def test_valid_shape():\n"
        f"    error = AssertionError({secret!r})\n"
        "    error.code = 'FIXTURE_NATIVE_EVIDENCE_MISSING'\n"
        "    error.native_evidence = {\n"
        "        'evidence_complete': 'COMPLETE',\n"
        "        'helper_match_count': 'ZERO',\n"
        "        'terminal_outcome': 'UNKNOWN',\n"
        "        'terminal_exit_code': None,\n"
        "        'helper_failure_code': None,\n"
        "        'host_persistence': 'NOT_ATTEMPTED',\n"
        "        'failure_ids': [],\n"
        f"        'command_shape': {valid_shape!r},\n"
        "    }\n"
        "    raise error\n"
        "\n"
        "def test_invalid_shape():\n"
        f"    error = AssertionError('secret-message')\n"
        "    error.code = 'FIXTURE_NATIVE_EVIDENCE_MISSING'\n"
        "    error.native_evidence = {\n"
        "        'evidence_complete': 'COMPLETE',\n"
        "        'helper_match_count': 'ZERO',\n"
        "        'terminal_outcome': 'UNKNOWN',\n"
        "        'terminal_exit_code': None,\n"
        "        'helper_failure_code': None,\n"
        "        'host_persistence': 'NOT_ATTEMPTED',\n"
        "        'failure_ids': [],\n"
        f"        'command_shape': {invalid_shape!r},\n"
        "    }\n"
        "    raise error\n"
    )
    required = ["test_valid_shape", "test_invalid_shape"]
    result, junit, diagnostics_dir = _run_plugin(tmp_path, source, required)
    assert result.returncode != 0
    valid = json.loads(
        (diagnostics_dir / "test_valid_shape.call.json").read_text(
            encoding="utf-8",
        )
    )
    invalid = json.loads(
        (diagnostics_dir / "test_invalid_shape.call.json").read_text(
            encoding="utf-8",
        )
    )
    assert valid["native_evidence"]["command_shape"] == valid_shape
    assert "native_evidence" not in invalid
    retained = json.dumps([valid, invalid])
    assert secret not in retained
    assert secret not in result.stdout + result.stderr
    assert secret not in junit.read_text(encoding="utf-8")


def test_failure_id_vocabulary_matches_helper_producer():
    import fixture_e2e_schema as schema

    spec = importlib.util.spec_from_file_location(
        "fixture_native_agent_task_vocabulary_probe",
        ROOT / "tests" / "fixture_native_agent_task.py",
    )
    assert spec is not None and spec.loader is not None
    producer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(producer)
    assert tuple(schema.HELPER_FAILURE_IDS) == tuple(producer.HELPER_FAILURE_IDS)
    assert schema.MAX_FAILURE_IDS == producer.MAX_FAILURE_IDS
    assert len(schema.HELPER_FAILURE_IDS) <= schema.MAX_FAILURE_IDS


@pytest.mark.parametrize("failing", REQUIRED_CASE_NAMES[20:22])
def test_29_case_failed_helper_ids_classify_unknown_and_retain_private_report(
    tmp_path, capsys, failing,
):
    from codegrinder import check_artifacts

    evidence = _protocol_dir(tmp_path, f"ids-evidence-{failing}")
    diagnostics_dir = tmp_path / f"ids-diagnostics-{failing}"
    diagnostics_dir.mkdir(mode=0o700)
    diagnostics_dir.chmod(0o700)
    junit = tmp_path / f"ids-junit-{failing}.xml"
    _write_real_junit(junit, failing)
    node = f"tests/test_fixture_verify_e2e.py::{failing}"
    failure_ids = ["RUSTFS_ENDPOINT_MISSING", "PROBE_CONTROL_PRESENT"]
    secret = "secret-native-frame-command-and-credential"
    _write_diagnostic(
        diagnostics_dir, node, "call",
        error_code="FIXTURE_VALIDATION_FAILED",
        reason="raise AssertionError ( )",
        native_evidence=_native_evidence_body(
            terminal_outcome="FAILURE",
            terminal_exit_code=23,
            helper_failure_code="FIXTURE_VALIDATION_FAILED",
            failure_ids=failure_ids,
        ),
    )
    outcomes, duplicates = report.read_outcomes(junit, REQUIRED_NODE_IDS)
    parsed = report.read_diagnostics(diagnostics_dir, REQUIRED_NODE_IDS)
    receipts = report.build_receipts(
        REQUIRED_NODE_IDS, outcomes, duplicates, 1, parsed,
    )
    assert len(receipts) == 33
    assert report.classify_gate(receipts, 1) == report.GateClassification(
        "UNKNOWN", "GATE_RESULT_UNCLASSIFIED",
    )
    work = _protocol_dir(tmp_path, f"ids-work-{failing}")
    classification = work / "classification.json"
    assert report.main([
        "--diagnostics", str(diagnostics_dir),
        "--classification", str(classification),
        str(evidence), str(junit), "1", *REQUIRED_NODE_IDS,
    ]) == 1
    assert json.loads(classification.read_text(encoding="utf-8")) == {
        "version": 1,
        "outcome": "UNKNOWN",
        "reason_code": "GATE_RESULT_UNCLASSIFIED",
    }
    index = REQUIRED_CASE_NAMES.index(failing) + 1
    receipt_path = evidence / f"case-{index:02d}.json"
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert receipt["status"] == "fail"
    assert receipt["diagnostic"]["error_code"] == "FIXTURE_VALIDATION_FAILED"
    assert receipt["diagnostic"]["native_evidence"]["failure_ids"] == failure_ids
    serialized = json.dumps(receipt)
    for forbidden in (secret, "RUSTFS_ACCESS_KEY", "python ", "/bin", "Traceback"):
        assert forbidden not in serialized
    captured = capsys.readouterr()
    assert f"FAIL {failing}" in captured.out
    assert (
        "failure_ids=RUSTFS_ENDPOINT_MISSING,PROBE_CONTROL_PRESENT"
        in captured.out
    )
    assert secret not in captured.out + captured.err
    assert report.main([
        "final-result", "--directory", str(evidence),
        "--outcome", "UNKNOWN", "--reason-code", "GATE_RESULT_UNCLASSIFIED",
        "--exit-code", "1",
    ]) == 0
    oracle = check_artifacts.result(evidence, 1)
    assert oracle["status"] == "VALID"
    assert oracle["report"] == {
        "version": 1,
        "outcome": "UNKNOWN",
        "exit_code": 1,
        "reason_code": "GATE_RESULT_UNCLASSIFIED",
    }


@pytest.mark.parametrize((
    "label", "error_code", "native_overrides", "expected",
), [
    (
        "validation", "FIXTURE_VALIDATION_FAILED",
        {
            "terminal_outcome": "FAILURE", "terminal_exit_code": 23,
            "helper_failure_code": "FIXTURE_VALIDATION_FAILED",
            "failure_ids": ["RUSTFS_ENDPOINT_MISSING"],
        },
        ("UNKNOWN", "GATE_RESULT_UNCLASSIFIED"),
    ),
    (
        "qualification", "FIXTURE_QUALIFICATION_FAILED",
        {
            "terminal_outcome": "FAILURE", "terminal_exit_code": 23,
            "helper_failure_code": "FIXTURE_QUALIFICATION_FAILED",
            "failure_ids": [],
        },
        ("UNKNOWN", "GATE_RESULT_UNCLASSIFIED"),
    ),
    (
        "endpoint", "FIXTURE_ENDPOINT_INVALID",
        {
            "terminal_outcome": "FAILURE", "terminal_exit_code": 23,
            "helper_failure_code": "FIXTURE_ENDPOINT_INVALID",
            "failure_ids": ["RUSTFS_ENDPOINT_INVALID"],
        },
        ("UNKNOWN", "GATE_RESULT_UNCLASSIFIED"),
    ),
    (
        "bootstrap", "FIXTURE_HELPER_BOOTSTRAP_FAILED",
        {
            "terminal_outcome": "FAILURE", "terminal_exit_code": 24,
            "helper_failure_code": "FIXTURE_HELPER_BOOTSTRAP_FAILED",
            "failure_ids": [],
        },
        ("UNKNOWN", "GATE_RESULT_UNCLASSIFIED"),
    ),
    (
        "ownership-post-success", "FIXTURE_OWNERSHIP_INVALID",
        {
            "terminal_outcome": "SUCCESS", "terminal_exit_code": 0,
            "helper_failure_code": None, "failure_ids": [],
        },
        ("TEST_FAILURE", "REQUIRED_CASE_ASSERTION_FAILED"),
    ),
    (
        "process-post-success", "FIXTURE_PROCESS_IDENTITY_INVALID",
        {
            "terminal_outcome": "SUCCESS", "terminal_exit_code": 0,
            "helper_failure_code": None, "failure_ids": [],
        },
        ("TEST_FAILURE", "REQUIRED_CASE_ASSERTION_FAILED"),
    ),
    (
        "s3-transport", "FIXTURE_S3_TRANSPORT_FAILURE",
        {
            "terminal_outcome": "FAILURE", "terminal_exit_code": 23,
            "helper_failure_code": "FIXTURE_S3_TRANSPORT_FAILURE",
            "failure_ids": [],
        },
        ("ENVIRONMENT_FAILURE", "GATE_PREREQUISITE_FAILED"),
    ),
    (
        "host-persistence", "FIXTURE_HOST_PERSISTENCE_FAILED",
        {
            "terminal_outcome": "SUCCESS", "terminal_exit_code": 0,
            "helper_failure_code": None, "host_persistence": "FAILED",
            "failure_ids": [],
        },
        ("ENVIRONMENT_FAILURE", "GATE_REPORT_FAILED"),
    ),
])
def test_29_case_reporter_classifies_helper_failure_vs_independent_evidence(
    tmp_path, capsys, label, error_code, native_overrides, expected,
):
    failing = "test_n21_installed_codex_complete_owned_workflow"
    evidence = _protocol_dir(tmp_path, f"classify-evidence-{label}")
    diagnostics_dir = tmp_path / f"classify-diagnostics-{label}"
    diagnostics_dir.mkdir(mode=0o700)
    diagnostics_dir.chmod(0o700)
    junit = tmp_path / f"classify-junit-{label}.xml"
    _write_real_junit(junit, failing)
    node = f"tests/test_fixture_verify_e2e.py::{failing}"
    _write_diagnostic(
        diagnostics_dir, node, "call",
        error_code=error_code,
        reason="raise AssertionError ( )",
        native_evidence=_native_evidence_body(**native_overrides),
    )
    outcomes, duplicates = report.read_outcomes(junit, REQUIRED_NODE_IDS)
    parsed = report.read_diagnostics(diagnostics_dir, REQUIRED_NODE_IDS)
    receipts = report.build_receipts(
        REQUIRED_NODE_IDS, outcomes, duplicates, 1, parsed,
    )
    assert len(receipts) == 33
    assert report.classify_gate(receipts, 1) == report.GateClassification(*expected)
    work = _protocol_dir(tmp_path, f"classify-work-{label}")
    classification = work / "classification.json"
    assert report.main([
        "--diagnostics", str(diagnostics_dir),
        "--classification", str(classification),
        str(evidence), str(junit), "1", *REQUIRED_NODE_IDS,
    ]) == 1
    assert json.loads(classification.read_text(encoding="utf-8")) == {
        "version": 1, "outcome": expected[0], "reason_code": expected[1],
    }
    capsys.readouterr()


@pytest.mark.parametrize("bad_ids", [
    "RUSTFS_ENDPOINT_MISSING",
    ["PROBE_CONTROL_PRESENT", "RUSTFS_ENDPOINT_MISSING"],
    ["PROBE_CONTROL_PRESENT", "PROBE_CONTROL_PRESENT"],
    ["SECRET_FAILURE_ID"],
    [123],
    ["RUSTFS_ENDPOINT_MISSING"] * 41,
])
def test_reporter_rejects_malformed_failure_ids(tmp_path, bad_ids):
    diagnostics_dir = tmp_path / "diagnostics"
    _write_body(
        diagnostics_dir, "bad-ids.json",
        _diagnostic_body(
            NODE_ONE, "call",
            native_evidence=_native_evidence_body(failure_ids=bad_ids),
        ),
    )
    with pytest.raises(report.ReportError):
        report.read_diagnostics(diagnostics_dir, (NODE_ONE,))


def test_reporter_rejects_missing_failure_ids_key(tmp_path):
    diagnostics_dir = tmp_path / "diagnostics"
    value = _native_evidence_body()
    value.pop("failure_ids")
    _write_body(
        diagnostics_dir, "missing-ids.json",
        _diagnostic_body(NODE_ONE, "call", native_evidence=value),
    )
    with pytest.raises(report.ReportError):
        report.read_diagnostics(diagnostics_dir, (NODE_ONE,))


def test_diagnostics_plugin_retains_only_validated_failure_ids(tmp_path):
    source = (
        "def test_valid_failure_ids():\n"
        "    error = AssertionError('secret-failure-ids')\n"
        "    error.code = 'FIXTURE_VALIDATION_FAILED'\n"
        "    error.native_evidence = {\n"
        "        'evidence_complete': 'COMPLETE',\n"
        "        'helper_match_count': 'ONE',\n"
        "        'terminal_outcome': 'FAILURE',\n"
        "        'terminal_exit_code': 23,\n"
        "        'helper_failure_code': 'FIXTURE_VALIDATION_FAILED',\n"
        "        'host_persistence': 'NOT_ATTEMPTED',\n"
        "        'failure_ids': [\n"
        "            'RUSTFS_ENDPOINT_MISSING',\n"
        "            'PROBE_CONTROL_PRESENT',\n"
        "        ],\n"
        "    }\n"
        "    raise error\n"
        "\n"
        "def test_invalid_failure_ids():\n"
        "    error = AssertionError('secret-failure-ids')\n"
        "    error.code = 'FIXTURE_VALIDATION_FAILED'\n"
        "    error.native_evidence = {\n"
        "        'evidence_complete': 'COMPLETE',\n"
        "        'helper_match_count': 'ONE',\n"
        "        'terminal_outcome': 'FAILURE',\n"
        "        'terminal_exit_code': 23,\n"
        "        'helper_failure_code': 'FIXTURE_VALIDATION_FAILED',\n"
        "        'host_persistence': 'NOT_ATTEMPTED',\n"
        "        'failure_ids': [\n"
        "            'PROBE_CONTROL_PRESENT',\n"
        "            'RUSTFS_ENDPOINT_MISSING',\n"
        "        ],\n"
        "    }\n"
        "    raise error\n"
    )
    required = ["test_valid_failure_ids", "test_invalid_failure_ids"]
    result, junit, diagnostics_dir = _run_plugin(tmp_path, source, required)
    assert result.returncode != 0
    valid = json.loads(
        (diagnostics_dir / "test_valid_failure_ids.call.json").read_text(
            encoding="utf-8",
        )
    )
    invalid = json.loads(
        (diagnostics_dir / "test_invalid_failure_ids.call.json").read_text(
            encoding="utf-8",
        )
    )
    assert valid["native_evidence"]["failure_ids"] == [
        "RUSTFS_ENDPOINT_MISSING", "PROBE_CONTROL_PRESENT",
    ]
    assert "native_evidence" not in invalid
    retained = json.dumps([valid, invalid])
    assert "secret-failure-ids" not in retained
    assert "secret-failure-ids" not in result.stdout + result.stderr
    assert "secret-failure-ids" not in junit.read_text(encoding="utf-8")


def _native_witness_body(
    *,
    status: str = "INCOMPLETE",
    namespace_mode: str = "UNKNOWN",
    reason_code: str = "RACE",
) -> dict[str, object]:
    return {
        "status": status,
        "namespace_mode": namespace_mode,
        "reason_code": reason_code,
    }


def test_reporter_accepts_prints_and_persists_allowlisted_native_witness(
    tmp_path, capsys,
):
    evidence = _protocol_dir(tmp_path, "evidence")
    diagnostics_dir = tmp_path / "diagnostics"
    junit = tmp_path / "junit.xml"
    _write_junit(junit, [(NAME_ONE, "pass", 1.0), (NAME_TWO, "fail", 1.0)])
    witness = _native_witness_body(
        status="INCOMPLETE", namespace_mode="UNKNOWN", reason_code="RACE",
    )
    _write_diagnostic(
        diagnostics_dir, NODE_TWO, "call",
        error_code="FIXTURE_NATIVE_WITNESS_INCOMPLETE",
        native_evidence=_native_evidence_body(),
        native_witness=witness,
    )
    result = report.main([
        "--diagnostics", str(diagnostics_dir),
        str(evidence), str(junit), "1", NODE_ONE, NODE_TWO,
    ])
    assert result == 1
    captured = capsys.readouterr()
    assert "native_witness=INCOMPLETE,UNKNOWN,RACE" in captured.out
    receipt = json.loads(
        (evidence / "case-02.json").read_text(encoding="utf-8"),
    )
    assert receipt["diagnostic"]["native_witness"] == witness


@pytest.mark.parametrize(("name", "witness"), [
    ("extra.json", {**_native_witness_body(), "extra": "secret-witness"}),
    ("missing.json", {"status": "CONFIRMED", "namespace_mode": "SAME"}),
    ("status.json", _native_witness_body(status="SECRET_STATUS")),
    ("mode.json", _native_witness_body(namespace_mode="SECRET_MODE")),
    ("reason.json", _native_witness_body(reason_code="SECRET_REASON")),
    ("type.json", _native_witness_body(status="CONFIRMED") | {"reason_code": 1}),
    ("confirmed-mode.json", _native_witness_body(
        status="CONFIRMED", namespace_mode="UNKNOWN", reason_code="NONE",
    )),
    ("confirmed-reason.json", _native_witness_body(
        status="CONFIRMED", namespace_mode="SAME", reason_code="RACE",
    )),
    ("confirmed-unknown-mode.json", _native_witness_body(
        status="CONFIRMED", namespace_mode="UNKNOWN", reason_code="NONE",
    )),
    ("missing-mode.json", _native_witness_body(
        status="MISSING", namespace_mode="SAME", reason_code="NO_HELPER",
    )),
    ("missing-reason.json", _native_witness_body(
        status="MISSING", namespace_mode="UNKNOWN", reason_code="RACE",
    )),
    ("incomplete-mode.json", _native_witness_body(
        status="INCOMPLETE", namespace_mode="NESTED", reason_code="RACE",
    )),
    ("incomplete-reason.json", _native_witness_body(
        status="INCOMPLETE", namespace_mode="UNKNOWN",
        reason_code="COMMAND_MISMATCH",
    )),
    ("incomplete-none.json", _native_witness_body(
        status="INCOMPLETE", namespace_mode="UNKNOWN", reason_code="NONE",
    )),
    ("contradictory-mode.json", _native_witness_body(
        status="CONTRADICTORY", namespace_mode="NESTED",
        reason_code="PARENT_CHAIN_MISMATCH",
    )),
    ("contradictory-reason.json", _native_witness_body(
        status="CONTRADICTORY", namespace_mode="UNKNOWN", reason_code="RACE",
    )),
    ("contradictory-none.json", _native_witness_body(
        status="CONTRADICTORY", namespace_mode="UNKNOWN", reason_code="NONE",
    )),
])
def test_reporter_rejects_malformed_native_witness(tmp_path, name, witness):
    diagnostics_dir = tmp_path / "diagnostics"
    _write_body(
        diagnostics_dir, name,
        _diagnostic_body(NODE_ONE, "call", native_witness=witness),
    )
    with pytest.raises(report.ReportError):
        report.read_diagnostics(diagnostics_dir, (NODE_ONE,))


@pytest.mark.parametrize(("status", "mode", "reason"), [
    ("CONFIRMED", "SAME", "NONE"),
    ("CONFIRMED", "NESTED", "NONE"),
    ("MISSING", "UNKNOWN", "NO_HELPER"),
    ("INCOMPLETE", "UNKNOWN", "PROC_UNAVAILABLE"),
    ("INCOMPLETE", "UNKNOWN", "LIMIT_REACHED"),
    ("INCOMPLETE", "UNKNOWN", "RACE"),
    ("INCOMPLETE", "UNKNOWN", "ARGV_INCOMPLETE"),
    ("CONTRADICTORY", "UNKNOWN", "MULTIPLE"),
    ("CONTRADICTORY", "UNKNOWN", "COMMAND_MISMATCH"),
    ("CONTRADICTORY", "UNKNOWN", "CWD_MISMATCH"),
    ("CONTRADICTORY", "UNKNOWN", "PID_NAMESPACE_MISMATCH"),
    ("CONTRADICTORY", "UNKNOWN", "PARENT_CHAIN_MISMATCH"),
    ("CONTRADICTORY", "UNKNOWN", "PROCESS_IDENTITY_MISMATCH"),
    ("CONTRADICTORY", "UNKNOWN", "EXECUTABLE_MISMATCH"),
    ("CONTRADICTORY", "UNKNOWN", "CREDENTIAL_IN_ARGV"),
])
def test_reporter_accepts_valid_native_witness_combinations(
    tmp_path, status, mode, reason,
):
    diagnostics_dir = tmp_path / f"diagnostics-{status}-{mode}-{reason}"
    witness = _native_witness_body(
        status=status, namespace_mode=mode, reason_code=reason,
    )
    _write_body(
        diagnostics_dir, f"{status}-{reason}.json",
        _diagnostic_body(NODE_ONE, "call", native_witness=witness),
    )
    parsed = report.read_diagnostics(diagnostics_dir, (NODE_ONE,))
    retained = parsed[NODE_ONE]["call"].native_witness
    assert retained == report.NativeWitness(status, mode, reason)


def test_diagnostics_plugin_retains_only_allowlisted_native_witness(tmp_path):
    source = (
        "def test_valid_native_witness():\n"
        "    error = AssertionError('secret-witness-message')\n"
        "    error.code = 'FIXTURE_NATIVE_WITNESS_INCOMPLETE'\n"
        "    error.native_witness = {\n"
        "        'status': 'CONTRADICTORY',\n"
        "        'namespace_mode': 'UNKNOWN',\n"
        "        'reason_code': 'PARENT_CHAIN_MISMATCH',\n"
        "    }\n"
        "    raise error\n"
        "\n"
        "def test_invalid_native_witness():\n"
        "    error = AssertionError('secret-witness-message')\n"
        "    error.code = 'FIXTURE_NATIVE_WITNESS_INCOMPLETE'\n"
        "    error.native_witness = {\n"
        "        'status': 'CONFIRMED',\n"
        "        'namespace_mode': 'NESTED',\n"
        "        'reason_code': 'SECRET_REASON',\n"
        "        'raw_cmdline': ['secret-raw-command'],\n"
        "    }\n"
        "    raise error\n"
        "\n"
        "def test_invalid_native_witness_combination():\n"
        "    error = AssertionError('secret-witness-message')\n"
        "    error.code = 'FIXTURE_NATIVE_WITNESS_INCOMPLETE'\n"
        "    error.native_witness = {\n"
        "        'status': 'CONTRADICTORY',\n"
        "        'namespace_mode': 'NESTED',\n"
        "        'reason_code': 'PARENT_CHAIN_MISMATCH',\n"
        "    }\n"
        "    raise error\n"
    )
    required = [
        "test_valid_native_witness", "test_invalid_native_witness",
        "test_invalid_native_witness_combination",
    ]
    result, junit, diagnostics_dir = _run_plugin(tmp_path, source, required)
    assert result.returncode != 0
    valid = json.loads(
        (diagnostics_dir / "test_valid_native_witness.call.json").read_text(
            encoding="utf-8",
        )
    )
    invalid = json.loads(
        (diagnostics_dir / "test_invalid_native_witness.call.json").read_text(
            encoding="utf-8",
        )
    )
    combination = json.loads(
        (diagnostics_dir / "test_invalid_native_witness_combination.call.json")
        .read_text(encoding="utf-8")
    )
    assert valid["native_witness"] == {
        "status": "CONTRADICTORY",
        "namespace_mode": "UNKNOWN",
        "reason_code": "PARENT_CHAIN_MISMATCH",
    }
    assert "native_witness" not in invalid
    assert "native_witness" not in combination
    retained = json.dumps([valid, invalid]) + result.stdout + result.stderr
    assert "secret-witness-message" not in retained
    assert "secret-raw-command" not in retained
    assert "SECRET_REASON" not in retained
    assert "secret-witness-message" not in junit.read_text(encoding="utf-8")


@pytest.mark.parametrize("failing", REQUIRED_CASE_NAMES[20:22])
def test_29_case_incomplete_host_witness_stays_unknown(tmp_path, capsys, failing):
    evidence = _protocol_dir(tmp_path, f"witness-evidence-{failing}")
    diagnostics_dir = tmp_path / f"witness-diagnostics-{failing}"
    diagnostics_dir.mkdir(mode=0o700)
    diagnostics_dir.chmod(0o700)
    junit = tmp_path / f"witness-junit-{failing}.xml"
    _write_real_junit(junit, failing)
    node = f"tests/test_fixture_verify_e2e.py::{failing}"
    _write_diagnostic(
        diagnostics_dir, node, "call",
        error_code="FIXTURE_NATIVE_WITNESS_INCOMPLETE",
        reason="assert installed Codex host process provenance is not established",
        native_evidence=_native_evidence_body(),
        native_witness=_native_witness_body(
            status="INCOMPLETE", namespace_mode="UNKNOWN", reason_code="RACE",
        ),
    )
    outcomes, duplicates = report.read_outcomes(junit, REQUIRED_NODE_IDS)
    parsed = report.read_diagnostics(diagnostics_dir, REQUIRED_NODE_IDS)
    receipts = report.build_receipts(
        REQUIRED_NODE_IDS, outcomes, duplicates, 1, parsed,
    )
    assert len(receipts) == 33
    assert report.classify_gate(receipts, 1) == report.GateClassification(
        "UNKNOWN", "GATE_RESULT_UNCLASSIFIED",
    )
    classification = _protocol_dir(tmp_path, f"witness-work-{failing}") / "classification.json"
    assert report.main([
        "--diagnostics", str(diagnostics_dir),
        "--classification", str(classification),
        str(evidence), str(junit), "1", *REQUIRED_NODE_IDS,
    ]) == 1
    assert json.loads(classification.read_text(encoding="utf-8")) == {
        "version": 1,
        "outcome": "UNKNOWN",
        "reason_code": "GATE_RESULT_UNCLASSIFIED",
    }
    assert "diagnostic=" in capsys.readouterr().out


@pytest.mark.parametrize("failing", REQUIRED_CASE_NAMES[20:22])
def test_29_case_contradictory_host_witness_is_test_failure(
    tmp_path, capsys, failing,
):
    evidence = _protocol_dir(tmp_path, f"contradict-evidence-{failing}")
    diagnostics_dir = tmp_path / f"contradict-diagnostics-{failing}"
    diagnostics_dir.mkdir(mode=0o700)
    diagnostics_dir.chmod(0o700)
    junit = tmp_path / f"contradict-junit-{failing}.xml"
    _write_real_junit(junit, failing)
    node = f"tests/test_fixture_verify_e2e.py::{failing}"
    _write_diagnostic(
        diagnostics_dir, node, "call",
        error_code="FIXTURE_PROCESS_IDENTITY_INVALID",
        reason="assert installed Codex host process provenance is not established",
        native_evidence=_native_evidence_body(),
        native_witness=_native_witness_body(
            status="CONTRADICTORY", namespace_mode="UNKNOWN",
            reason_code="EXECUTABLE_MISMATCH",
        ),
    )
    outcomes, duplicates = report.read_outcomes(junit, REQUIRED_NODE_IDS)
    parsed = report.read_diagnostics(diagnostics_dir, REQUIRED_NODE_IDS)
    receipts = report.build_receipts(
        REQUIRED_NODE_IDS, outcomes, duplicates, 1, parsed,
    )
    assert report.classify_gate(receipts, 1) == report.GateClassification(
        "TEST_FAILURE", "REQUIRED_CASE_ASSERTION_FAILED",
    )
    assert report.main([
        "--diagnostics", str(diagnostics_dir),
        str(evidence), str(junit), "1", *REQUIRED_NODE_IDS,
    ]) == 1
    index = REQUIRED_CASE_NAMES.index(failing) + 1
    receipt = json.loads(
        (evidence / f"case-{index:02d}.json").read_text(encoding="utf-8"),
    )
    assert receipt["diagnostic"]["native_witness"]["status"] == "CONTRADICTORY"
    capsys.readouterr()


@pytest.mark.parametrize("failing", REQUIRED_CASE_NAMES[20:22])
def test_29_case_correlated_failed_helper_stays_unknown_with_witness(
    tmp_path, capsys, failing,
):
    evidence = _protocol_dir(tmp_path, f"failed-helper-evidence-{failing}")
    diagnostics_dir = tmp_path / f"failed-helper-diagnostics-{failing}"
    diagnostics_dir.mkdir(mode=0o700)
    diagnostics_dir.chmod(0o700)
    junit = tmp_path / f"failed-helper-junit-{failing}.xml"
    _write_real_junit(junit, failing)
    node = f"tests/test_fixture_verify_e2e.py::{failing}"
    _write_diagnostic(
        diagnostics_dir, node, "call",
        error_code="FIXTURE_VALIDATION_FAILED",
        reason="assert native helper command failed",
        native_evidence=_native_evidence_body(
            terminal_outcome="FAILURE",
            terminal_exit_code=23,
            helper_failure_code="FIXTURE_VALIDATION_FAILED",
            failure_ids=["INSTALLED_AGENT_ANCESTRY_NOT_ESTABLISHED"],
        ),
        native_witness=_native_witness_body(
            status="MISSING", namespace_mode="UNKNOWN", reason_code="NO_HELPER",
        ),
    )
    outcomes, duplicates = report.read_outcomes(junit, REQUIRED_NODE_IDS)
    parsed = report.read_diagnostics(diagnostics_dir, REQUIRED_NODE_IDS)
    receipts = report.build_receipts(
        REQUIRED_NODE_IDS, outcomes, duplicates, 1, parsed,
    )
    assert report.classify_gate(receipts, 1) == report.GateClassification(
        "UNKNOWN", "GATE_RESULT_UNCLASSIFIED",
    )
    assert report.main([
        "--diagnostics", str(diagnostics_dir),
        str(evidence), str(junit), "1", *REQUIRED_NODE_IDS,
    ]) == 1
    capsys.readouterr()


@pytest.mark.parametrize("failing", REQUIRED_CASE_NAMES[20:22])
@pytest.mark.parametrize(("error_code", "outcome", "reason_code"), [
    (
        "FIXTURE_S3_TRANSPORT_FAILURE",
        "ENVIRONMENT_FAILURE", "GATE_PREREQUISITE_FAILED",
    ),
    (
        "FIXTURE_HOST_PERSISTENCE_FAILED",
        "ENVIRONMENT_FAILURE", "GATE_REPORT_FAILED",
    ),
])
def test_29_case_validated_environment_failures_with_witness(
    tmp_path, failing, error_code, outcome, reason_code,
):
    diagnostics_dir = tmp_path / f"env-diagnostics-{failing}-{error_code}"
    diagnostics_dir.mkdir(mode=0o700)
    diagnostics_dir.chmod(0o700)
    junit = tmp_path / f"env-junit-{failing}-{error_code}.xml"
    _write_real_junit(junit, failing)
    node = f"tests/test_fixture_verify_e2e.py::{failing}"
    _write_diagnostic(
        diagnostics_dir, node, "call",
        error_code=error_code,
        native_evidence=_native_evidence_body(
            terminal_outcome=(
                "FAILURE" if error_code == "FIXTURE_S3_TRANSPORT_FAILURE"
                else "SUCCESS"
            ),
            terminal_exit_code=(
                23 if error_code == "FIXTURE_S3_TRANSPORT_FAILURE" else 0
            ),
            helper_failure_code=(
                error_code if error_code == "FIXTURE_S3_TRANSPORT_FAILURE"
                else None
            ),
            host_persistence=(
                "FAILED"
                if error_code == "FIXTURE_HOST_PERSISTENCE_FAILED"
                else "NOT_ATTEMPTED"
            ),
        ),
        native_witness=_native_witness_body(
            status="CONFIRMED", namespace_mode="NESTED", reason_code="NONE",
        ),
    )
    outcomes, duplicates = report.read_outcomes(junit, REQUIRED_NODE_IDS)
    parsed = report.read_diagnostics(diagnostics_dir, REQUIRED_NODE_IDS)
    receipts = report.build_receipts(
        REQUIRED_NODE_IDS, outcomes, duplicates, 1, parsed,
    )
    assert report.classify_gate(receipts, 1) == report.GateClassification(
        outcome, reason_code,
    )


# ---------------------------------------------------------------------------
# FIXTURE-06-C bounded workflow-stage diagnostics and unclassified outcomes
# ---------------------------------------------------------------------------


def test_workflow_stage_vocabulary_matches_engine_documented_stages():
    from codegrinder import engine

    assert report.WORKFLOW_STAGE_VALUES == engine.STAGES | {"UNCLASSIFIED"}


@pytest.mark.parametrize("stage", sorted(report.WORKFLOW_STAGE_VALUES - {"UNCLASSIFIED"}))
def test_reporter_accepts_allowlisted_workflow_stage(tmp_path, stage):
    diagnostics_dir = tmp_path / f"stage-diagnostics-{stage}"
    body = _diagnostic_body(NODE_ONE, "call", workflow_stage=stage)
    _write_body(diagnostics_dir, "stage.json", body)
    parsed = report.read_diagnostics(diagnostics_dir, (NODE_ONE,))
    assert parsed[NODE_ONE]["call"].workflow_stage == stage


def test_reporter_accepts_unclassified_workflow_stage(tmp_path):
    diagnostics_dir = _protocol_dir(tmp_path, "stage-unclassified")
    body = _diagnostic_body(
        NODE_ONE, "call", workflow_stage="UNCLASSIFIED",
    )
    _write_body(diagnostics_dir, "stage.json", body)
    parsed = report.read_diagnostics(diagnostics_dir, (NODE_ONE,))
    assert parsed[NODE_ONE]["call"].workflow_stage == "UNCLASSIFIED"


@pytest.mark.parametrize("hostile", [
    "secret-stage-sentinel",
    "VERIFY; rm -rf /",
    "UNKNOWN_STAGE",
    "publish",
    None,
    7,
    ["VERIFY"],
    {"stage": "VERIFY"},
])
def test_reporter_normalizes_hostile_or_malformed_workflow_stage(
    tmp_path, hostile,
):
    diagnostics_dir = tmp_path / "hostile-stage"
    body = _diagnostic_body(NODE_ONE, "call", workflow_stage=hostile)
    _write_body(diagnostics_dir, "stage.json", body)
    parsed = report.read_diagnostics(diagnostics_dir, (NODE_ONE,))
    diagnostic = parsed[NODE_ONE]["call"]
    assert diagnostic.workflow_stage == "UNCLASSIFIED"
    assert "secret-stage-sentinel" not in repr(diagnostic)


def test_diagnostics_plugin_retains_allowlisted_and_sanitized_workflow_stage(
    tmp_path,
):
    secret = "secret-workflow-stage-sentinel"
    source = (
        "def test_valid_stage():\n"
        "    error = AssertionError('secret-message')\n"
        f"    error.workflow_stage = 'VERIFY'\n"
        "    raise error\n"
        "\n"
        "def test_hostile_stage():\n"
        "    error = AssertionError('secret-message')\n"
        f"    error.workflow_stage = {secret!r}\n"
        "    raise error\n"
        "\n"
        "def test_absent_stage():\n"
        "    raise AssertionError('secret-message')\n"
    )
    required = ["test_valid_stage", "test_hostile_stage", "test_absent_stage"]
    result, junit, diagnostics_dir = _run_plugin(tmp_path, source, required)
    assert result.returncode != 0
    valid = json.loads(
        (diagnostics_dir / "test_valid_stage.call.json").read_text(
            encoding="utf-8",
        )
    )
    hostile = json.loads(
        (diagnostics_dir / "test_hostile_stage.call.json").read_text(
            encoding="utf-8",
        )
    )
    absent = json.loads(
        (diagnostics_dir / "test_absent_stage.call.json").read_text(
            encoding="utf-8",
        )
    )
    assert valid["workflow_stage"] == "VERIFY"
    assert hostile["workflow_stage"] == "UNCLASSIFIED"
    assert "workflow_stage" not in absent
    retained = json.dumps([valid, hostile, absent])
    assert secret not in retained
    assert secret not in result.stdout + result.stderr
    assert secret not in junit.read_text(encoding="utf-8")
    assert "workflow_stage=VERIFY" in result.stdout
    assert "workflow_stage=UNCLASSIFIED" in result.stdout


def test_workflow_stage_missing_native_evidence_remains_unknown(
    tmp_path, capsys,
):
    evidence = _protocol_dir(tmp_path, "stage-evidence")
    diagnostics_dir = _protocol_dir(tmp_path, "stage-diagnostics")
    junit = tmp_path / "stage-junit.xml"
    failing = "test_p23_public_run_installed_codex"
    _write_real_junit(junit, failing)
    node = f"tests/test_fixture_verify_e2e.py::{failing}"
    _write_diagnostic(
        diagnostics_dir, node, "call",
        reason="raise AssertionError ( )",
        workflow_stage="VERIFY",
    )
    outcomes, duplicates = report.read_outcomes(junit, REQUIRED_NODE_IDS)
    parsed = report.read_diagnostics(diagnostics_dir, REQUIRED_NODE_IDS)
    receipts = report.build_receipts(
        REQUIRED_NODE_IDS, outcomes, duplicates, 1, parsed,
    )
    assert report.classify_gate(receipts, 1) == report.GateClassification(
        "UNKNOWN", "GATE_RESULT_UNCLASSIFIED",
    )
    assert report.main([
        "--diagnostics", str(diagnostics_dir),
        str(evidence), str(junit), "1", *REQUIRED_NODE_IDS,
    ]) == 1
    receipt = json.loads(
        (evidence / "case-23.json").read_text(encoding="utf-8"),
    )
    assert receipt["diagnostic"]["workflow_stage"] == "VERIFY"
    assert "native_evidence" not in receipt["diagnostic"]
    captured = capsys.readouterr().out
    assert "workflow_stage=VERIFY" in captured
    assert "FAILED test_p23" not in captured


def test_mixed_known_and_unknown_workflow_failures_classify_specifically(
    tmp_path, capsys,
):
    failing_one = "test_p23_public_run_installed_codex"
    failing_two = "test_p24_public_run_installed_pi"

    def run_case(label: str, second_overrides: dict[str, object]):
        evidence = _protocol_dir(tmp_path, f"mixed-evidence-{label}")
        diagnostics_dir = _protocol_dir(tmp_path, f"mixed-diagnostics-{label}")
        junit = tmp_path / f"mixed-{label}.xml"
        _write_junit(junit, [
            (name, "fail" if name in {failing_one, failing_two} else "pass", 0.5)
            for name in REQUIRED_CASE_NAMES
        ])
        _write_diagnostic(
            diagnostics_dir,
            f"tests/test_fixture_verify_e2e.py::{failing_one}",
            "call", reason="raise AssertionError ( )", workflow_stage="VERIFY",
        )
        _write_diagnostic(
            diagnostics_dir,
            f"tests/test_fixture_verify_e2e.py::{failing_two}",
            "call", reason="raise AssertionError ( )", **second_overrides,
        )
        outcomes, duplicates = report.read_outcomes(junit, REQUIRED_NODE_IDS)
        parsed = report.read_diagnostics(diagnostics_dir, REQUIRED_NODE_IDS)
        receipts = report.build_receipts(
            REQUIRED_NODE_IDS, outcomes, duplicates, 1, parsed,
        )
        return report.classify_gate(receipts, 1), evidence, diagnostics_dir, junit

    # A known assertion mixed with an unclassified required failure remains
    # UNKNOWN rather than promoting the incomplete evidence to TEST_FAILURE.
    classification, *_ = run_case("assertion", {})
    assert classification == report.GateClassification(
        "UNKNOWN", "GATE_RESULT_UNCLASSIFIED",
    )
    # A proven missing prerequisite establishes ENVIRONMENT_FAILURE.
    classification, *_ = run_case(
        "environment", {"error_code": "FIXTURE_S3_TRANSPORT_FAILURE"},
    )
    assert classification == report.GateClassification(
        "ENVIRONMENT_FAILURE", "GATE_PREREQUISITE_FAILED",
    )
    # A second unclassified workflow failure remains UNKNOWN.
    classification, evidence, diagnostics_dir, junit = run_case(
        "unknown", {"workflow_stage": "UNCLASSIFIED"},
    )
    assert classification == report.GateClassification(
        "UNKNOWN", "GATE_RESULT_UNCLASSIFIED",
    )
    assert report.main([
        "--diagnostics", str(diagnostics_dir),
        str(evidence), str(junit), "1", *REQUIRED_NODE_IDS,
    ]) == 1
    capsys.readouterr()


def test_public_owned_bucket_oracle_rejects_duplicate_identity_and_bucket():
    from test_fixture_verify_e2e import (
        _assert_owned_bucket_binding,
        _assert_public_owned_bucket_bindings,
        _assert_public_owned_bucket_oracle_controls,
    )

    coding = [
        {
            "provider": "podman-compose", "namespace": None,
            "instance_id": "a" * 32,
        },
        {
            "provider": "podman-compose", "namespace": None,
            "instance_id": "b" * 32,
        },
    ]
    verify = [
        {
            "provider": "podman-compose", "namespace": None,
            "instance_id": "c" * 32,
        },
        {
            "provider": "podman-compose", "namespace": None,
            "instance_id": "d" * 32,
        },
    ]
    coding_buckets = ["cg-" + record["instance_id"] for record in coding]
    verify_buckets = ["cg-" + record["instance_id"] for record in verify]
    _assert_public_owned_bucket_bindings(
        coding, verify, coding_buckets, verify_buckets,
    )
    _assert_public_owned_bucket_oracle_controls(
        coding, verify, coding_buckets, verify_buckets,
    )
    duplicate_id = [coding[0], dict(coding[1], instance_id=coding[0]["instance_id"])]
    with pytest.raises(AssertionError):
        _assert_public_owned_bucket_bindings(
            duplicate_id, [], [coding_buckets[0], coding_buckets[0]], [],
        )
    with pytest.raises(AssertionError):
        _assert_public_owned_bucket_bindings(
            coding[:1], verify[:1], coding_buckets[:1], coding_buckets[:1],
        )
    with pytest.raises(AssertionError, match="owned bucket mismatch"):
        _assert_owned_bucket_binding(coding[0], verify_buckets[0])


# ---------------------------------------------------------------------------
# FIXTURE-06-C P28 bounded early-exit diagnostics and outcome classification
# ---------------------------------------------------------------------------

P28_NAME = "test_p28_public_cancellation_crash_reconciliation_refusals"
P28_NODE = f"tests/test_fixture_verify_e2e.py::{P28_NAME}"


def _write_p28_child_diagnostic(
    tmp_path: Path, *, error_code: str | None,
) -> Path:
    directory = _private_child_directory(tmp_path, "p28-child")
    path = directory / "child.json"
    error = RuntimeError("secret-p28-child-message")
    if error_code is not None:
        error.code = error_code
    record = child_diagnostics.build_child_record(
        error, child_exit_code=7,
    )
    path.write_text(
        json.dumps(record, sort_keys=True) + "\n", encoding="utf-8",
    )
    path.chmod(0o600)
    return path


def _run_p28_plugin_case(
    tmp_path: Path,
    *,
    child_path: Path | None = None,
    error_code: str | None = None,
    observation: str = "operation-phase:READY",
    stage: str = "VERIFY",
    child_exit: bool = True,
):
    secret = "secret-p28-early-output"
    attributes = []
    if child_exit:
        attributes.extend([
            "    error.workflow_child_exit_code = 7\n",
            f"    error.workflow_observation = {observation!r}\n",
            f"    error.workflow_stage = {stage!r}\n",
        ])
        if child_path is not None:
            attributes.append(
                f"    error.child_diagnostic_path = {str(child_path)!r}\n"
            )
    if error_code is not None:
        attributes.append(f"    error.code = {error_code!r}\n")
    source = (
        f"def {P28_NAME}():\n"
        "    secret = 'secret-p28-early-output'\n"
        "    print(secret)\n"
        "    error = AssertionError(secret)\n"
        + "".join(attributes)
        + "    raise error\n"
    )
    result, junit, diagnostics_dir = _run_plugin(
        tmp_path, source, [P28_NAME],
    )
    assert result.returncode != 0
    assert secret not in result.stdout + result.stderr
    assert secret not in junit.read_text(encoding="utf-8")
    saved = json.loads(
        (diagnostics_dir / f"{P28_NAME}.call.json").read_text(encoding="utf-8")
    )
    return result, junit, diagnostics_dir, saved


def test_p28_early_exit_unknown_env_and_specific_defect_classification(
    tmp_path, capsys,
):
    # Unclassified early exit with an available child record remains UNKNOWN.
    unknown_case = tmp_path / "unknown"
    unknown_case.mkdir()
    child_path = _write_p28_child_diagnostic(unknown_case, error_code=None)
    result, junit, diagnostics_dir, saved = _run_p28_plugin_case(
        unknown_case, child_path=child_path,
    )
    assert saved["reason"] == "WORKFLOW_CHILD_EXIT_7"
    assert saved["workflow_observation"] == "operation-phase:READY"
    assert saved["workflow_stage"] == "VERIFY"
    assert saved["child"]["status"] == "AVAILABLE"
    assert saved["child"]["child_exit_code"] == 7
    assert saved["child"]["exception_type"] == "RuntimeError"
    assert "secret-p28-child-message" not in json.dumps(saved)
    assert "secret-p28-early-output" not in json.dumps(saved)
    evidence = _protocol_dir(unknown_case, "evidence")
    work = _protocol_dir(unknown_case, "work")
    classification = work / "classification.json"
    assert report.main([
        "--diagnostics", str(diagnostics_dir),
        "--classification", str(classification),
        str(evidence), str(junit), str(result.returncode),
        f"test_gate_case.py::{P28_NAME}",
    ]) != 0
    receipt = json.loads((evidence / "case-01.json").read_text(encoding="utf-8"))
    assert receipt["diagnostic"]["reason"] == "WORKFLOW_CHILD_EXIT_7"
    assert receipt["diagnostic"]["workflow_observation"] == "operation-phase:READY"
    assert receipt["diagnostic"]["workflow_stage"] == "VERIFY"
    assert receipt["diagnostic"]["child"]["status"] == "AVAILABLE"
    assert json.loads(classification.read_text(encoding="utf-8")) == {
        "version": 1,
        "outcome": "UNKNOWN",
        "reason_code": "GATE_RESULT_UNCLASSIFIED",
    }
    captured = capsys.readouterr().out
    assert "workflow_observation=operation-phase:READY" in captured
    assert "workflow_stage=VERIFY" in captured
    assert "child_exit=7" in captured
    assert "secret-p28" not in captured

    # An unavailable child diagnostic is explicitly stated and stays UNKNOWN.
    unavailable_case = tmp_path / "unavailable"
    unavailable_case.mkdir()
    _result, junit, diagnostics_dir, saved = _run_p28_plugin_case(
        unavailable_case, child_path=unavailable_case / "missing-child.json",
    )
    assert saved["child"] == {"status": "DIAGNOSTIC_UNAVAILABLE"}
    evidence = _protocol_dir(unavailable_case, "evidence")
    work = _protocol_dir(unavailable_case, "work")
    classification = work / "classification.json"
    assert report.main([
        "--diagnostics", str(diagnostics_dir),
        "--classification", str(classification),
        str(evidence), str(junit), "1",
        f"test_gate_case.py::{P28_NAME}",
    ]) != 0
    receipt = json.loads((evidence / "case-01.json").read_text(encoding="utf-8"))
    assert receipt["diagnostic"]["child"] == {"status": "DIAGNOSTIC_UNAVAILABLE"}
    assert json.loads(classification.read_text(encoding="utf-8"))["outcome"] == "UNKNOWN"
    assert "child=DIAGNOSTIC_UNAVAILABLE" in capsys.readouterr().out

    # A proved prerequisite/launch failure in the child yields ENVIRONMENT_FAILURE.
    env_case = tmp_path / "environment"
    env_case.mkdir()
    child_path = _write_p28_child_diagnostic(
        env_case, error_code="FIXTURE_PROVIDER_UNAVAILABLE",
    )
    _result, junit, diagnostics_dir, saved = _run_p28_plugin_case(
        env_case, child_path=child_path,
    )
    assert saved["child"]["error_code"] == "FIXTURE_PROVIDER_UNAVAILABLE"
    evidence = _protocol_dir(env_case, "evidence")
    work = _protocol_dir(env_case, "work")
    classification = work / "classification.json"
    assert report.main([
        "--diagnostics", str(diagnostics_dir),
        "--classification", str(classification),
        str(evidence), str(junit), "1",
        f"test_gate_case.py::{P28_NAME}",
    ]) != 0
    assert json.loads(classification.read_text(encoding="utf-8")) == {
        "version": 1,
        "outcome": "ENVIRONMENT_FAILURE",
        "reason_code": "GATE_PREREQUISITE_FAILED",
    }
    capsys.readouterr()

    # A specific ordinary assertion defect without the child-exit marker is
    # still TEST_FAILURE.
    defect_case = tmp_path / "defect"
    defect_case.mkdir()
    _result, junit, diagnostics_dir, saved = _run_p28_plugin_case(
        defect_case, child_exit=False,
    )
    assert saved["reason"] == "ASSERTION_FAILED"
    evidence = _protocol_dir(defect_case, "evidence")
    work = _protocol_dir(defect_case, "work")
    classification = work / "classification.json"
    assert report.main([
        "--diagnostics", str(diagnostics_dir),
        "--classification", str(classification),
        str(evidence), str(junit), "1",
        f"test_gate_case.py::{P28_NAME}",
    ]) != 0
    assert json.loads(classification.read_text(encoding="utf-8")) == {
        "version": 1,
        "outcome": "TEST_FAILURE",
        "reason_code": "REQUIRED_CASE_ASSERTION_FAILED",
    }
    capsys.readouterr()


def test_p28_mixed_known_and_unknown_failures_remain_unknown(tmp_path, capsys):
    evidence = _protocol_dir(tmp_path, "mixed-p28-evidence")
    diagnostics_dir = _protocol_dir(tmp_path, "mixed-p28-diagnostics")
    junit = tmp_path / "mixed-p28.xml"
    _write_junit(junit, [
        (name, "fail" if name in {P28_NAME, NAME_ONE} else "pass", 0.5)
        for name in REQUIRED_CASE_NAMES
    ])
    _write_diagnostic(
        diagnostics_dir, P28_NODE, "call", reason="WORKFLOW_CHILD_EXIT_7",
        workflow_observation="operation-phase:READY",
        workflow_stage="VERIFY",
        child={"status": "DIAGNOSTIC_UNAVAILABLE"},
    )
    _write_diagnostic(
        diagnostics_dir, NODE_ONE, "call", reason="raise AssertionError ( )",
    )
    outcomes, duplicates = report.read_outcomes(junit, REQUIRED_NODE_IDS)
    parsed = report.read_diagnostics(diagnostics_dir, REQUIRED_NODE_IDS)
    receipts = report.build_receipts(
        REQUIRED_NODE_IDS, outcomes, duplicates, 1, parsed,
    )
    assert report.classify_gate(receipts, 1) == report.GateClassification(
        "UNKNOWN", "GATE_RESULT_UNCLASSIFIED",
    )
    assert report.main([
        "--diagnostics", str(diagnostics_dir),
        str(evidence), str(junit), "1", *REQUIRED_NODE_IDS,
    ]) != 0
    index = REQUIRED_CASE_NAMES.index(P28_NAME) + 1
    receipt = json.loads(
        (evidence / f"case-{index:02d}.json").read_text(encoding="utf-8"),
    )
    assert receipt["diagnostic"]["workflow_observation"] == "operation-phase:READY"
    capsys.readouterr()


@pytest.mark.parametrize("hostile", [
    "secret-observation-sentinel",
    "operation-phase:SECRET",
    "attempt-stage:VERIFY; rm -rf /",
    "process-secret",
    "marker-missing extra",
    None,
    7,
    ["marker-missing"],
])
def test_reporter_and_plugin_normalize_hostile_workflow_observation(
    tmp_path, hostile,
):
    diagnostics_dir = tmp_path / "hostile-observation"
    body = _diagnostic_body(
        P28_NODE, "call", reason="WORKFLOW_CHILD_EXIT_7",
        workflow_observation=hostile,
        child={"status": "DIAGNOSTIC_UNAVAILABLE"},
    )
    _write_body(diagnostics_dir, "observation.json", body)
    parsed = report.read_diagnostics(diagnostics_dir, (P28_NODE,))
    diagnostic = parsed[P28_NODE]["call"]
    assert diagnostic.workflow_observation == "UNCLASSIFIED"
    assert "secret-observation-sentinel" not in repr(diagnostic)

    case = tmp_path / "plugin-hostile"
    case.mkdir()
    _result, _junit, plugin_dir, saved = _run_p28_plugin_case(
        case, observation=hostile if isinstance(hostile, str) else "SECRET",
    )
    assert saved["workflow_observation"] == "UNCLASSIFIED"
    assert "secret-observation-sentinel" not in json.dumps(saved)


def _return_child_diagnostic(
    exit_code: int, *, error_code: str | None = None,
    workflow_stage: str | None = "VERIFY",
    attempt_id: str | None = "P1-00000002",
) -> dict[str, object]:
    record = child_diagnostics.build_child_return_record(
        child_exit_code=exit_code, error_code=error_code,
        workflow_stage=workflow_stage, attempt_id=attempt_id,
    )
    assert record["record_type"] == "return"
    return {
        "record_type": "return",
        "status": "AVAILABLE",
        "child_exit_code": exit_code,
        "error_code": error_code,
        "workflow_stage": workflow_stage,
        "attempt_id": attempt_id,
        "stop_code": None,
    }


def _interrupted_receipt(child: dict[str, object] | None = None):
    embedded = None
    if child is not None:
        embedded = child_diagnostics.validate_embedded_child(child)
    diagnostic = report.Diagnostic(
        node_id=NODE_TWO, case_id=NAME_TWO, phase="call",
        exception_type="AssertionError", reason="WORKFLOW_CHILD_EXIT_2",
        location="repository", file=SOURCE_FILE, line=10,
        frames=((SOURCE_FILE, 10),), fixture_phase="READY",
        error_code="FIXTURE_INTERRUPTED", child=embedded,
        workflow_stage="VERIFY",
    )
    return [
        report.CaseReceipt(NAME_ONE, "pass", 1.0),
        report.CaseReceipt(NAME_TWO, "fail", 1.0, diagnostic),
    ]


def test_interrupted_code_requires_current_signal_evidence():
    # Saved/historical interrupted label alone is not proof of a current
    # gate signal.  A normal exit 2 with no fresh cause remains UNKNOWN.
    assert report.classify_gate(_interrupted_receipt(), 1) == (
        report.GateClassification("UNKNOWN", "GATE_RESULT_UNCLASSIFIED")
    )
    normal_return = _return_child_diagnostic(2)
    assert report.classify_gate(
        _interrupted_receipt(normal_return), 1,
    ) == report.GateClassification("UNKNOWN", "GATE_RESULT_UNCLASSIFIED")
    # A validated current return record from an actually interrupted public
    # CLI (exit 130) is current signal evidence.
    interrupted_return = _return_child_diagnostic(130)
    assert report.classify_gate(
        _interrupted_receipt(interrupted_return), 1,
    ) == report.GateClassification("ENVIRONMENT_FAILURE", "GATE_SIGNALED")
    # Outer signaled aggregate exit also remains GATE_SIGNALED.
    assert report.classify_gate(_interrupted_receipt(), 130) == (
        report.GateClassification("ENVIRONMENT_FAILURE", "GATE_SIGNALED")
    )
    # A proved current prerequisite code on an ordinary return is environment.
    prerequisite = _return_child_diagnostic(
        2, error_code="FIXTURE_PROVIDER_UNAVAILABLE",
    )
    assert report.classify_gate(
        _interrupted_receipt(prerequisite), 1,
    ) == report.GateClassification(
        "ENVIRONMENT_FAILURE", "GATE_PREREQUISITE_FAILED",
    )


def test_return_record_reports_safe_child_fields_and_unknown_code(
    tmp_path, capsys,
):
    directory = _private_child_directory(tmp_path, "return-child")
    path = directory / "child.json"
    assert child_diagnostics.emit_child_return(
        path, child_exit_code=2, error_code=None,
        workflow_stage="VERIFY", attempt_id="P1-00000002",
    )
    source = (
        f"def {P28_NAME}():\n"
        "    secret = 'secret-return-child-output'\n"
        "    error = AssertionError(secret)\n"
        "    error.workflow_child_exit_code = 2\n"
        "    error.workflow_observation = 'marker-missing'\n"
        "    error.workflow_stage = 'VERIFY'\n"
        "    error.workflow_attempt_id = 'P1-00000002'\n"
        f"    error.child_diagnostic_path = {str(path)!r}\n"
        "    raise error\n"
    )
    case = tmp_path / "case"
    case.mkdir()
    result, junit, diagnostics_dir = _run_plugin(
        case, source, [P28_NAME],
    )
    assert result.returncode != 0
    saved = json.loads(
        (diagnostics_dir / f"{P28_NAME}.call.json").read_text(encoding="utf-8")
    )
    assert saved["reason"] == "WORKFLOW_CHILD_EXIT_2"
    assert saved["workflow_attempt_id"] == "P1-00000002"
    assert saved["child"]["record_type"] == "return"
    assert saved["child"]["child_exit_code"] == 2
    assert saved["child"]["workflow_stage"] == "VERIFY"
    assert saved["child"]["attempt_id"] == "P1-00000002"
    assert "secret-return-child-output" not in json.dumps(saved)
    evidence = _protocol_dir(tmp_path, "return-evidence")
    work = _protocol_dir(tmp_path, "return-work")
    classification = work / "classification.json"
    assert report.main([
        "--diagnostics", str(diagnostics_dir),
        "--classification", str(classification),
        str(evidence), str(junit), "1", f"test_gate_case.py::{P28_NAME}",
    ]) != 0
    receipt = json.loads((evidence / "case-01.json").read_text(encoding="utf-8"))
    assert receipt["diagnostic"]["workflow_attempt_id"] == "P1-00000002"
    assert receipt["diagnostic"]["child"]["record_type"] == "return"
    assert json.loads(classification.read_text(encoding="utf-8")) == {
        "version": 1, "outcome": "UNKNOWN",
        "reason_code": "GATE_RESULT_UNCLASSIFIED",
    }
    captured = capsys.readouterr().out
    assert "workflow_attempt_id=P1-00000002" in captured
    assert "child_exit=2" in captured
    assert "child_record=return" in captured
    assert "secret-return-child-output" not in captured

    # Hostile attempt identity and child record fields are sanitized/omitted.
    hostile_source = (
        f"def {P28_NAME}():\n"
        "    error = AssertionError('secret-hostile-attempt')\n"
        "    error.workflow_attempt_id = 'P1-00000002; rm -rf /'\n"
        "    raise error\n"
    )
    hostile_case = tmp_path / "hostile-attempt"
    hostile_case.mkdir()
    _result, _junit, hostile_dir = _run_plugin(
        hostile_case, hostile_source, [P28_NAME],
    )
    hostile = json.loads(
        (hostile_dir / f"{P28_NAME}.call.json").read_text(encoding="utf-8")
    )
    assert "workflow_attempt_id" not in hostile
    assert "secret-hostile-attempt" not in json.dumps(hostile)


P25_NAME = "test_p25_public_resume_retained_and_crash_continuation"
P25_NODE = f"tests/test_fixture_verify_e2e.py::{P25_NAME}"
P25_SECRET = "secret-p25-child-output"


def _write_private_child_file(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(0o600)


def _run_p25_child_exit_plugin_case(
    case: Path, path: Path | None, *, code: int = 2,
    secret: str = P25_SECRET,
):
    attributes = [f"    error.workflow_child_exit_code = {code!r}\n"]
    if path is not None:
        attributes.append(
            f"    error.child_diagnostic_path = {str(path)!r}\n"
        )
    source = (
        f"def {P25_NAME}():\n"
        f"    secret = {secret!r}\n"
        "    print(secret)\n"
        "    error = AssertionError(secret)\n"
        + "".join(attributes)
        + "    raise error\n"
    )
    result, junit, diagnostics_dir = _run_plugin(case, source, [P25_NAME])
    assert result.returncode != 0
    assert secret not in result.stdout + result.stderr
    assert secret not in junit.read_text(encoding="utf-8")
    saved = json.loads(
        (diagnostics_dir / f"{P25_NAME}.call.json").read_text(encoding="utf-8")
    )
    return result, junit, diagnostics_dir, saved


def test_p25_child_exit_diagnostics_retain_validated_return_and_classify_unknown(
    tmp_path, capsys,
):
    directory = _private_child_directory(tmp_path, "p25-child")
    path = directory / "return.json"
    assert child_diagnostics.emit_child_return(
        path, child_exit_code=2, error_code=None,
        workflow_stage="VERIFY", attempt_id="P1-00000002",
    )
    case = tmp_path / "case"
    case.mkdir()
    result, junit, diagnostics_dir, saved = _run_p25_child_exit_plugin_case(
        case, path,
    )
    expected_child = {
        "record_type": "return", "status": "AVAILABLE",
        "child_exit_code": 2, "error_code": None,
        "workflow_stage": "VERIFY", "attempt_id": "P1-00000002",
        "stop_code": None,
    }
    assert saved["reason"] == "WORKFLOW_CHILD_EXIT_2"
    assert saved["child"] == expected_child
    assert P25_SECRET not in json.dumps(saved)
    evidence = _protocol_dir(case, "evidence")
    work = _protocol_dir(case, "work")
    classification = work / "classification.json"
    assert report.main([
        "--diagnostics", str(diagnostics_dir),
        "--classification", str(classification),
        str(evidence), str(junit), str(result.returncode),
        f"test_gate_case.py::{P25_NAME}",
    ]) != 0
    receipt = json.loads((evidence / "case-01.json").read_text(encoding="utf-8"))
    assert receipt["diagnostic"]["reason"] == "WORKFLOW_CHILD_EXIT_2"
    assert receipt["diagnostic"]["child"] == expected_child
    assert json.loads(classification.read_text(encoding="utf-8")) == {
        "version": 1, "outcome": "UNKNOWN",
        "reason_code": "GATE_RESULT_UNCLASSIFIED",
    }
    captured = capsys.readouterr().out
    assert "child_exit=2" in captured
    assert "child_record=return" in captured
    assert "child_workflow_stage=VERIFY" in captured
    assert "child_attempt_id=P1-00000002" in captured
    assert P25_SECRET not in captured


def test_p25_checkpoint_assertion_reaches_validated_diagnostic_producer(tmp_path):
    from test_fixture_verify_e2e import _require_public_workflow_interrupt

    directory = _private_child_directory(tmp_path, "p25-checkpoint")
    path = directory / "return.json"
    assert child_diagnostics.emit_child_return(
        path, child_exit_code=2, error_code="FIXTURE_PROVIDER_UNAVAILABLE",
        workflow_stage="VERIFY", attempt_id="P1-00000003",
    )
    with pytest.raises(AssertionError) as raised:
        _require_public_workflow_interrupt(2, path)
    error = raised.value
    item = types.SimpleNamespace(
        nodeid=P25_NODE,
        funcargs={},
        path=ROOT / "tests" / "test_fixture_verify_e2e.py",
        location=("tests/test_fixture_verify_e2e.py", 0, P25_NAME),
    )
    report_object = types.SimpleNamespace(nodeid=P25_NODE, when="call")
    excinfo = types.SimpleNamespace(value=error, tb=error.__traceback__)
    record = diagnostics._build_record(item, report_object, excinfo)
    assert record["reason"] == "WORKFLOW_CHILD_EXIT_2"
    assert record["exception_type"] == "AssertionError"
    assert record["child"] == {
        "record_type": "return", "status": "AVAILABLE",
        "child_exit_code": 2, "error_code": "FIXTURE_PROVIDER_UNAVAILABLE",
        "workflow_stage": "VERIFY", "attempt_id": "P1-00000003",
        "stop_code": None,
    }
    assert P25_SECRET not in json.dumps(record)
    assert _require_public_workflow_interrupt(130, path) is None


@pytest.mark.parametrize("variant", [
    "missing", "malformed", "mismatched-exit", "stale-attempt",
    "secret-bearing",
])
def test_p25_invalid_child_evidence_is_safe_and_never_signal(
    tmp_path, capsys, variant,
):
    from test_fixture_verify_e2e import _require_public_workflow_interrupt

    case = tmp_path / variant
    case.mkdir()
    directory = _private_child_directory(case, "child")
    path = directory / "return.json"
    if variant == "malformed":
        _write_private_child_file(path, "{not-json " + P25_SECRET)
    elif variant == "mismatched-exit":
        assert child_diagnostics.emit_child_return(
            path, child_exit_code=3, error_code=None,
            workflow_stage="VERIFY", attempt_id="P1-00000002",
        )
    elif variant == "stale-attempt":
        assert child_diagnostics.emit_child_return(
            path, child_exit_code=2, error_code="FIXTURE_INTERRUPTED",
            workflow_stage="VERIFY", attempt_id="P1-00000001",
        )
    elif variant == "secret-bearing":
        _write_private_child_file(path, json.dumps({
            "version": 1, "status": "AVAILABLE",
            "record_type": "return", "child_exit_code": 2,
            "error_code": P25_SECRET,
            "workflow_stage": "VERIFY", "attempt_id": "P1-00000002",
        }))
    with pytest.raises(AssertionError) as raised:
        _require_public_workflow_interrupt(2, path)
    assert raised.value.workflow_child_exit_code == 2
    result, junit, diagnostics_dir, saved = _run_p25_child_exit_plugin_case(
        case, path,
    )
    assert saved["reason"] == "WORKFLOW_CHILD_EXIT_2"
    if variant == "stale-attempt":
        assert saved["child"]["attempt_id"] == "P1-00000001"
        assert saved["child"]["error_code"] == "FIXTURE_INTERRUPTED"
        assert saved["child"]["child_exit_code"] == 2
    else:
        assert saved["child"] == {"status": "DIAGNOSTIC_UNAVAILABLE"}
    assert P25_SECRET not in json.dumps(saved)
    evidence = _protocol_dir(case, "evidence")
    work = _protocol_dir(case, "work")
    classification = work / "classification.json"
    assert report.main([
        "--diagnostics", str(diagnostics_dir),
        "--classification", str(classification),
        str(evidence), str(junit), str(result.returncode),
        f"test_gate_case.py::{P25_NAME}",
    ]) != 0
    assert json.loads(classification.read_text(encoding="utf-8")) == {
        "version": 1, "outcome": "UNKNOWN",
        "reason_code": "GATE_RESULT_UNCLASSIFIED",
    }
    retained = "\n".join(
        path_.read_text(encoding="utf-8") for path_ in evidence.iterdir()
    )
    assert P25_SECRET not in retained
    assert "GATE_SIGNALED" not in retained
    capsys.readouterr()


def test_p25_current_signal_return_130_classifies_signaled(tmp_path, capsys):
    directory = _private_child_directory(tmp_path, "p25-signal")
    path = directory / "return.json"
    assert child_diagnostics.emit_child_return(
        path, child_exit_code=130, error_code=None,
        workflow_stage="VERIFY", attempt_id="P1-00000002",
    )
    case = tmp_path / "case"
    case.mkdir()
    result, junit, diagnostics_dir, saved = _run_p25_child_exit_plugin_case(
        case, path, code=130,
    )
    assert saved["reason"] == "WORKFLOW_CHILD_EXIT_130"
    assert saved["child"]["child_exit_code"] == 130
    assert saved["child"]["record_type"] == "return"
    assert P25_SECRET not in json.dumps(saved)
    evidence = _protocol_dir(case, "evidence")
    work = _protocol_dir(case, "work")
    classification = work / "classification.json"
    assert report.main([
        "--diagnostics", str(diagnostics_dir),
        "--classification", str(classification),
        str(evidence), str(junit), "1",
        f"test_gate_case.py::{P25_NAME}",
    ]) != 0
    assert json.loads(classification.read_text(encoding="utf-8")) == {
        "version": 1, "outcome": "ENVIRONMENT_FAILURE",
        "reason_code": "GATE_SIGNALED",
    }
    receipt = json.loads((evidence / "case-01.json").read_text(encoding="utf-8"))
    assert receipt["diagnostic"]["child"]["child_exit_code"] == 130
    assert P25_SECRET not in json.dumps(receipt)
    capsys.readouterr()


def test_p25_false_metadata_predicate_remains_test_failure(tmp_path, capsys):
    case = tmp_path / "metadata"
    case.mkdir()
    verify_dir = case / "verify-old"
    verify_dir.mkdir()
    (verify_dir / "check-0.json").write_text("{}", encoding="utf-8")
    source = (
        "from pathlib import Path\n"
        f"def {P25_NAME}():\n"
        f"    verify_dir = Path({str(verify_dir)!r})\n"
        "    assert not list(verify_dir.glob('check-*.json'))\n"
    )
    result, junit, diagnostics_dir = _run_plugin(case, source, [P25_NAME])
    assert result.returncode != 0
    saved = json.loads(
        (diagnostics_dir / f"{P25_NAME}.call.json").read_text(encoding="utf-8")
    )
    assert saved["exception_type"] == "AssertionError"
    assert "child" not in saved
    evidence = _protocol_dir(case, "evidence")
    work = _protocol_dir(case, "work")
    classification = work / "classification.json"
    assert report.main([
        "--diagnostics", str(diagnostics_dir),
        "--classification", str(classification),
        str(evidence), str(junit), str(result.returncode),
        f"test_gate_case.py::{P25_NAME}",
    ]) != 0
    assert json.loads(classification.read_text(encoding="utf-8")) == {
        "version": 1, "outcome": "TEST_FAILURE",
        "reason_code": "REQUIRED_CASE_ASSERTION_FAILED",
    }
    capsys.readouterr()


@pytest.mark.parametrize("hostile", [
    "secret/attempt/sentinel",
    "P1; rm -rf /",
    "../P1-00000001",
    "P1-00000001\nsecret",
    None, 7, ["P1-00000001"],
])
def test_reporter_normalizes_hostile_workflow_attempt_id(
    tmp_path, hostile,
):
    diagnostics_dir = tmp_path / "hostile-attempt"
    body = _diagnostic_body(
        NODE_ONE, "call", workflow_attempt_id=hostile,
    )
    _write_body(diagnostics_dir, "attempt.json", body)
    parsed = report.read_diagnostics(diagnostics_dir, (NODE_ONE,))
    diagnostic = parsed[NODE_ONE]["call"]
    assert diagnostic.workflow_attempt_id is None
    assert "secret-attempt-sentinel" not in repr(diagnostic)


# ---------------------------------------------------------------------------
# FIXTURE-06-C bounded test-teardown diagnostics and safe classification
# ---------------------------------------------------------------------------


def test_reporter_accepts_prints_and_persists_allowlisted_teardown_evidence(
    tmp_path, capsys,
):
    evidence = _protocol_dir(tmp_path, "teardown-evidence")
    diagnostics_dir = _protocol_dir(tmp_path, "teardown-diagnostics")
    junit = tmp_path / "teardown-junit.xml"
    _write_junit(junit, [(NAME_ONE, "fail", 1.0)])
    _write_diagnostic(
        diagnostics_dir, NODE_ONE, "call",
        exception_type="OTHER_EXCEPTION",
        reason="raise TeardownError",
        teardown={
            "context": "CONSUMER_QUERY",
            "resource_kind": "network",
            "cause_code": "COMMAND_NONZERO",
        },
    )
    work = _protocol_dir(tmp_path, "teardown-work")
    classification = work / "classification.json"
    result = report.main([
        "--diagnostics", str(diagnostics_dir),
        "--classification", str(classification),
        str(evidence), str(junit), "1", NODE_ONE,
    ])
    assert result == 1
    receipt = json.loads((evidence / "case-01.json").read_text(encoding="utf-8"))
    assert receipt["diagnostic"]["teardown"] == {
        "context": "CONSUMER_QUERY",
        "resource_kind": "network",
        "cause_code": "COMMAND_NONZERO",
    }
    assert json.loads(classification.read_text(encoding="utf-8")) == {
        "version": 1,
        "outcome": "UNKNOWN",
        "reason_code": "GATE_RESULT_UNCLASSIFIED",
    }
    captured = capsys.readouterr().out
    assert "teardown=CONSUMER_QUERY,network,COMMAND_NONZERO" in captured


@pytest.mark.parametrize(("name", "teardown"), [
    ("missing-key", {
        "context": "CONSUMER_QUERY", "resource_kind": "network",
    }),
    ("extra-key", {
        "context": "CONSUMER_QUERY", "resource_kind": "network",
        "cause_code": "COMMAND_NONZERO", "secret": "leak",
    }),
    ("non-dict", "CONSUMER_QUERY,network,COMMAND_NONZERO"),
    ("context", {
        "context": "secret-context", "resource_kind": "network",
        "cause_code": "COMMAND_NONZERO",
    }),
    ("kind", {
        "context": "CONSUMER_QUERY", "resource_kind": "secret-kind",
        "cause_code": "COMMAND_NONZERO",
    }),
    ("cause", {
        "context": "CONSUMER_QUERY", "resource_kind": "network",
        "cause_code": "SECRET_CAUSE",
    }),
    ("type", {
        "context": ["CONSUMER_QUERY"], "resource_kind": "network",
        "cause_code": "COMMAND_NONZERO",
    }),
])
def test_reporter_rejects_malformed_or_foreign_teardown_evidence(
    tmp_path, name, teardown,
):
    diagnostics_dir = tmp_path / "diagnostics"
    _write_body(
        diagnostics_dir, name,
        _diagnostic_body(NODE_ONE, "call", teardown=teardown),
    )
    with pytest.raises(report.ReportError):
        report.read_diagnostics(diagnostics_dir, (NODE_ONE,))


def test_reporter_rejects_oversized_teardown_diagnostic_record(tmp_path):
    diagnostics_dir = _protocol_dir(tmp_path, "oversized-diagnostic")
    path = diagnostics_dir / "oversized.json"
    path.write_text("x" * (report.MAX_DIAGNOSTIC_BYTES + 1), encoding="utf-8")
    path.chmod(0o600)
    with pytest.raises(report.ReportError):
        report.read_diagnostics(diagnostics_dir, (NODE_ONE,))


def test_diagnostics_plugin_retains_only_validated_teardown_evidence(
    tmp_path, capsys,
):
    secret = "secret-teardown-plugin-sentinel"
    tests_path = str(ROOT / "tests")
    source = (
        "import sys\n"
        f"sys.path.insert(0, {tests_path!r})\n"
        "from fixture_runtime_support import TeardownError, TeardownEvidence\n"
        "\n"
        "def test_teardown_valid():\n"
        "    error = TeardownError(\n"
        f"        'network consumer failed {secret}',\n"
        "        evidence=TeardownEvidence(\n"
        "            'CONSUMER_QUERY', 'network', 'COMMAND_NONZERO',\n"
        "        ),\n"
        "    )\n"
        f"    print({secret!r})\n"
        "    raise error\n"
        "\n"
        "def test_teardown_foreign_exception():\n"
        "    error = RuntimeError('secret-foreign-message')\n"
        "    error.teardown_evidence = (\n"
        "        'CONSUMER_QUERY', 'network', 'COMMAND_NONZERO',\n"
        "    )\n"
        "    raise error\n"
        "\n"
        "def test_teardown_invalid_values():\n"
        "    error = TeardownError(\n"
        f"        {secret!r},\n"
        f"        evidence=TeardownEvidence({secret!r}, 'network', 'COMMAND_NONZERO'),\n"
        "    )\n"
        "    raise error\n"
        "\n"
        "def test_teardown_invalid_shape():\n"
        "    error = TeardownError('malformed shape')\n"
        "    error.teardown_evidence = {\n"
        "        'context': 'CONSUMER_QUERY',\n"
        "        'resource_kind': 'network',\n"
        "        'cause_code': 'COMMAND_NONZERO',\n"
        "        'extra': 'secret-extra',\n"
        "    }\n"
        "    raise error\n"
    )
    required = [
        "test_teardown_valid",
        "test_teardown_foreign_exception",
        "test_teardown_invalid_values",
        "test_teardown_invalid_shape",
    ]
    result, junit, diagnostics_dir = _run_plugin(tmp_path, source, required)
    assert result.returncode != 0
    records = {
        name: json.loads(
            (diagnostics_dir / f"{name}.call.json").read_text(encoding="utf-8"),
        )
        for name in required
    }
    assert records["test_teardown_valid"]["teardown"] == {
        "context": "CONSUMER_QUERY",
        "resource_kind": "network",
        "cause_code": "COMMAND_NONZERO",
    }
    for name in required[1:]:
        assert "teardown" not in records[name]
    retained = (
        json.dumps(records)
        + result.stdout
        + result.stderr
        + junit.read_text(encoding="utf-8")
    )
    assert secret not in retained
    assert "teardown=CONSUMER_QUERY,network,COMMAND_NONZERO" in result.stdout

    evidence = _protocol_dir(tmp_path, "teardown-plugin-evidence")
    work = _protocol_dir(tmp_path, "teardown-plugin-work")
    classification = work / "classification.json"
    nodes = [f"test_gate_case.py::{name}" for name in required]
    assert report.main([
        "--diagnostics", str(diagnostics_dir),
        "--classification", str(classification),
        str(evidence), str(junit), str(result.returncode), *nodes,
    ]) != 0
    receipt = json.loads((evidence / "case-01.json").read_text(encoding="utf-8"))
    assert receipt["diagnostic"]["teardown"] == records["test_teardown_valid"]["teardown"]
    assert json.loads(classification.read_text(encoding="utf-8")) == {
        "version": 1,
        "outcome": "UNKNOWN",
        "reason_code": "GATE_RESULT_UNCLASSIFIED",
    }
    captured = capsys.readouterr().out
    assert "teardown=CONSUMER_QUERY,network,COMMAND_NONZERO" in captured
    assert secret not in captured
    report_retained = "\n".join(
        path.read_text(encoding="utf-8") for path in evidence.iterdir()
    )
    assert secret not in report_retained


@pytest.mark.parametrize(("cause_code", "outcome", "reason_code"), [
    ("COMMAND_LAUNCH", "ENVIRONMENT_FAILURE", "GATE_PROCESS_FAILURE"),
    ("COMMAND_TIMEOUT", "ENVIRONMENT_FAILURE", "GATE_TIMEOUT"),
    ("COMMAND_SIGNALED", "ENVIRONMENT_FAILURE", "GATE_SIGNALED"),
    ("COMMAND_NONZERO", "UNKNOWN", "GATE_RESULT_UNCLASSIFIED"),
    ("MALFORMED_OUTPUT", "UNKNOWN", "GATE_RESULT_UNCLASSIFIED"),
    ("CONSUMER_PRESENT", "UNKNOWN", "GATE_RESULT_UNCLASSIFIED"),
    ("UNRESOLVED", "UNKNOWN", "GATE_RESULT_UNCLASSIFIED"),
])
def test_classification_maps_validated_teardown_causes(
    cause_code, outcome, reason_code,
):
    diagnostic = report.Diagnostic(
        node_id=NODE_TWO, case_id=NAME_TWO, phase="call",
        exception_type="OTHER_EXCEPTION", reason="raise TeardownError",
        location="repository", file=SOURCE_FILE, line=10,
        frames=((SOURCE_FILE, 10),), fixture_phase=None, error_code=None,
        teardown=report.TeardownDiagnostic(
            "CONSUMER_QUERY", "network", cause_code,
        ),
    )
    receipts = [
        report.CaseReceipt(NAME_ONE, "pass", 1.0),
        report.CaseReceipt(NAME_TWO, "fail", 1.0, diagnostic),
    ]
    assert report.classify_gate(receipts, 1) == report.GateClassification(
        outcome, reason_code,
    )


@pytest.mark.parametrize(("cause_code", "expected"), [
    (
        "COMMAND_NONZERO",
        report.GateClassification("UNKNOWN", "GATE_RESULT_UNCLASSIFIED"),
    ),
    (
        "COMMAND_TIMEOUT",
        report.GateClassification("ENVIRONMENT_FAILURE", "GATE_TIMEOUT"),
    ),
])
def test_mixed_teardown_and_assertion_failures_classify_conservatively(
    cause_code, expected,
):
    teardown_diagnostic = report.Diagnostic(
        node_id=NODE_TWO, case_id=NAME_TWO, phase="call",
        exception_type="OTHER_EXCEPTION", reason="raise TeardownError",
        location="repository", file=SOURCE_FILE, line=10,
        frames=((SOURCE_FILE, 10),), fixture_phase=None, error_code=None,
        teardown=report.TeardownDiagnostic(
            "CONSUMER_QUERY", "network", cause_code,
        ),
    )
    assertion_diagnostic = report.Diagnostic(
        node_id=NODE_ONE, case_id=NAME_ONE, phase="call",
        exception_type="AssertionError", reason="assert value ==",
        location="repository", file=SOURCE_FILE, line=10,
        frames=((SOURCE_FILE, 10),), fixture_phase=None, error_code=None,
    )
    receipts = [
        report.CaseReceipt(NAME_ONE, "fail", 1.0, assertion_diagnostic),
        report.CaseReceipt(NAME_TWO, "fail", 1.0, teardown_diagnostic),
    ]
    assert report.classify_gate(receipts, 1) == expected
    assert report.classify_gate(_assertion_receipts(), 1) == (
        report.GateClassification(
            "TEST_FAILURE", "REQUIRED_CASE_ASSERTION_FAILED",
        )
    )


# ---------------------------------------------------------------------------
# FIXTURE-06-C cycle 6 bounded public-failure and check observations
# ---------------------------------------------------------------------------


def _public_failure_body(**overrides: object) -> dict[str, object]:
    body: dict[str, object] = {
        "correlation_status": "CURRENT",
        "workflow_stage": "STOPPED",
        "attempt_id": "P1-00000003",
        "stop_code": "PLANNING_BLOCKED",
        "step_stage": "PLAN",
        "step_verdict": "BLOCKED",
    }
    body.update(overrides)
    return body


def _public_check_body(**overrides: object) -> dict[str, object]:
    body: dict[str, object] = {
        "status": "VALID",
        "index": 0,
        "exit_code": 1,
        "classification": "NEGATIVE",
        "reason": "CHECK_FAILED",
        "report_outcome": "TEST_FAILURE",
        "report_reason_code": "ASSERTION_FAILED",
    }
    body.update(overrides)
    return body


def test_reporter_retains_public_failure_and_check_observation_privately(
    tmp_path, capsys,
):
    evidence = _protocol_dir(tmp_path, "public-observation-evidence")
    diagnostics_dir = _protocol_dir(tmp_path, "public-observation-diagnostics")
    junit = tmp_path / "public-observation.xml"
    _write_real_junit(junit, P28_NAME)
    _write_diagnostic(
        diagnostics_dir, P28_NODE, "call",
        reason="WORKFLOW_CHILD_EXIT_2",
        workflow_stage="VERIFY",
        workflow_observation="marker-missing",
        child={
            "record_type": "return", "status": "AVAILABLE",
            "child_exit_code": 2, "error_code": None,
            "workflow_stage": "VERIFY", "attempt_id": "P1-00000004",
            "stop_code": "PLANNING_BLOCKED",
        },
        public_workflow_failure=_public_failure_body(
            workflow_stage="VERIFY", attempt_id="P1-00000004",
            step_stage=None, step_verdict=None,
        ),
        public_check_observation=_public_check_body(),
    )
    parsed = report.read_diagnostics(diagnostics_dir, REQUIRED_NODE_IDS)
    diagnostic = parsed[P28_NODE]["call"]
    assert diagnostic.public_workflow_failure is not None
    assert diagnostic.public_workflow_failure.correlation_status == "CURRENT"
    assert diagnostic.public_workflow_failure.stop_code == "PLANNING_BLOCKED"
    assert diagnostic.public_check_observation is not None
    assert diagnostic.public_check_observation.report_reason_code == "ASSERTION_FAILED"
    assert diagnostic.child is not None
    assert diagnostic.child.stop_code == "PLANNING_BLOCKED"
    assert report.main([
        "--diagnostics", str(diagnostics_dir),
        str(evidence), str(junit), "1", *REQUIRED_NODE_IDS,
    ]) != 0
    index = REQUIRED_CASE_NAMES.index(P28_NAME) + 1
    receipt = json.loads(
        (evidence / f"case-{index:02d}.json").read_text(encoding="utf-8"),
    )
    assert receipt["diagnostic"]["public_workflow_failure"] == _public_failure_body(
        workflow_stage="VERIFY", attempt_id="P1-00000004",
        step_stage=None, step_verdict=None,
    )
    assert receipt["diagnostic"]["public_check_observation"] == _public_check_body()
    assert receipt["diagnostic"]["child"]["stop_code"] == "PLANNING_BLOCKED"
    captured = capsys.readouterr().out
    assert "public_failure=correlation_status=CURRENT" in captured
    assert "stop_code=PLANNING_BLOCKED" in captured
    assert "public_check=status=VALID" in captured
    assert "report_reason_code=ASSERTION_FAILED" in captured
    assert "child_stop_code=PLANNING_BLOCKED" in captured
    assert "secret-extra" not in captured


@pytest.mark.parametrize("failure", [
    {**_public_failure_body(), "extra": "secret-extra"},
    {k: v for k, v in _public_failure_body().items() if k != "step_verdict"},
    _public_failure_body(correlation_status="STALE"),
    _public_failure_body(correlation_status="ABSENT"),
    _public_failure_body(stop_code="SECRET_UNLISTED_TOKEN"),
    _public_failure_body(attempt_id="../secret"),
    _public_failure_body(workflow_stage="SECRET_STAGE"),
    _public_failure_body(step_stage="SECRET_STAGE"),
    _public_failure_body(step_verdict="secret verdict"),
    _public_failure_body(step_stage=None),
    _public_failure_body(correlation_status="CURRENT", attempt_id=None),
    _public_failure_body(stop_code=7),
    None,
    "secret-failure-string",
])
def test_reporter_rejects_malformed_public_workflow_failure(
    tmp_path, failure,
):
    diagnostics_dir = _protocol_dir(
        tmp_path, f"invalid-failure-{abs(hash(repr(failure))) % 100000}",
    )
    body = _diagnostic_body(
        P28_NODE, "call", workflow_stage="VERIFY",
        public_workflow_failure=failure,
    )
    _write_body(diagnostics_dir, "failure.json", body)
    with pytest.raises(report.ReportError):
        report.read_diagnostics(diagnostics_dir, (P28_NODE,))


@pytest.mark.parametrize("observation", [
    {**_public_check_body(), "extra": "secret-extra"},
    {k: v for k, v in _public_check_body().items() if k != "reason"},
    _public_check_body(status="SECRET_STATUS"),
    _public_check_body(index=1),
    _public_check_body(index=None),
    _public_check_body(exit_code=None),
    _public_check_body(classification="PASS"),
    _public_check_body(reason="SECRET_REASON"),
    _public_check_body(report_outcome="PASS", report_reason_code="CHECK_PASSED"),
    _public_check_body(report_reason_code="secret reason"),
    _public_check_body(report_outcome="ENVIRONMENT_FAILURE"),
    _public_check_body(status="STALE"),
    _public_check_body(
        status="INCOMPLETE", index=0, exit_code=None,
        classification="PASS", reason="CHECK_PASSED",
        report_outcome=None, report_reason_code=None,
    ),
    _public_check_body(
        status="INCOMPLETE", index=0, exit_code=1,
        classification="ENVIRONMENT", reason="VERIFY_RUNNER_FAILED",
        report_outcome=None, report_reason_code=None,
    ),
    None,
])
def test_reporter_rejects_malformed_public_check_observation(
    tmp_path, observation,
):
    diagnostics_dir = _protocol_dir(
        tmp_path, f"invalid-check-{abs(hash(repr(observation))) % 100000}",
    )
    body = _diagnostic_body(
        P28_NODE, "call", workflow_stage="VERIFY",
        public_check_observation=observation,
    )
    _write_body(diagnostics_dir, "check.json", body)
    with pytest.raises(report.ReportError):
        report.read_diagnostics(diagnostics_dir, (P28_NODE,))


@pytest.mark.parametrize("with_check", [False, True])
def test_public_boundary_observations_alone_remain_unknown(tmp_path, with_check):
    overrides: dict[str, object] = {
        "workflow_stage": "VERIFY",
        "public_workflow_failure": _public_failure_body(
            workflow_stage="VERIFY", attempt_id="P1-00000004",
            step_stage=None, step_verdict=None,
        ),
    }
    if with_check:
        overrides["public_check_observation"] = _public_check_body()
    diagnostics_dir = _protocol_dir(tmp_path, f"unknown-{with_check}-diagnostics")
    evidence = _protocol_dir(tmp_path, f"unknown-{with_check}-evidence")
    junit = tmp_path / f"unknown-{with_check}.xml"
    _write_real_junit(junit, P28_NAME)
    _write_diagnostic(
        diagnostics_dir, P28_NODE, "call",
        reason="raise AssertionError ( )", **overrides,
    )
    outcomes, duplicates = report.read_outcomes(junit, REQUIRED_NODE_IDS)
    parsed = report.read_diagnostics(diagnostics_dir, REQUIRED_NODE_IDS)
    receipts = report.build_receipts(
        REQUIRED_NODE_IDS, outcomes, duplicates, 1, parsed,
    )
    assert report.classify_gate(receipts, 1) == report.GateClassification(
        "UNKNOWN", "GATE_RESULT_UNCLASSIFIED",
    )
    assert report.main([
        "--diagnostics", str(diagnostics_dir),
        str(evidence), str(junit), "1", *REQUIRED_NODE_IDS,
    ]) != 0


def _p25_execution_failure():
    return _public_failure_body(
        step_stage="CODE", step_verdict=None, stop_code=None, attempt_id="P1-00000004",
        execution_failure={
            "execution_status": "FAILED", "failure_category": "ENVIRONMENT",
            "error_code": "FIXTURE_QUALIFICATION_FAILED", "reason_code": "FIXTURE_QUALIFICATION_FAILED",
            "probe": {"target_index": 2, "reason": "NO_TOOL_EXECUTION"},
        },
    )


def _p25_no_change():
    return _public_failure_body(
        step_stage="VERIFY", step_verdict=None, stop_code="NO_CHANGE", attempt_id="P1-00000005",
        no_change={
            "coding_attempt_id": "P1-00000004", "adapter": "codex", "tool_calls": 1,
            "failed_tools": 1, "failures": [{"tool": "COMMAND", "exit_code": 1, "tool_signal": "PATH_NOT_FOUND"}],
            "report_signal": "MISSING_DIRECTORY", "source_parent": "ABSENT",
        },
    )


def test_no_change_rejects_foreign_malformed_and_unsafe_evidence():
    from codegrinder import no_change
    from fixture_e2e_schema import NO_CHANGE_SIGNALS, validate_public_workflow_failure

    assert NO_CHANGE_SIGNALS == set(no_change.SIGNALS) | {"UNKNOWN"}
    failure = _p25_no_change()
    row = failure["no_change"]["failures"][0]
    for update in (
        {"correlation_status": "STALE"}, {"stop_code": "OTHER"}, {"step_stage": "CODE"},
        {"step_verdict": "COMPLETED"}, {"attempt_id": "P1-00000007"}, {"workflow_stage": "PUBLISH"},
        *({"no_change": failure["no_change"] | delta} for delta in (
            {"coding_attempt_id": "P2-00000004"}, {"failed_tools": True}, {"tool_calls": 0},
            {"tool_calls": 20001}, {"failed_tools": 2}, {"failures": []}, {"failures": [row] * 5},
            {"adapter": "pi", "failures": [row | {"tool": "MCP"}]}, {"source_parent": P25_SECRET},
            {"report_signal": ["UNKNOWN"]}, {"command": P25_SECRET},
            *({"failures": [row | field]} for field in (
                {"tool": P25_SECRET}, {"tool_signal": P25_SECRET}, {"exit_code": True}, {"exit_code": 256},
                {"command": P25_SECRET},
            )),
        )),
    ):
        assert validate_public_workflow_failure(failure | update) is None


@pytest.mark.parametrize("empty_diff", [True, False])
def test_p25_private_execution_failure_round_trip_preserves_unknown(tmp_path, capsys, empty_diff):
    from codegrinder.adapters.native_probe import ProbeFailureReason
    from fixture_e2e_schema import PROBE_FAILURE_REASONS

    assert PROBE_FAILURE_REASONS == {reason.name for reason in ProbeFailureReason}
    failure = _p25_no_change() if empty_diff else _p25_execution_failure()
    source = (
        f"def {P25_NAME}():\n"
        f"    error = AssertionError({P25_SECRET!r})\n"
        "    error.workflow_stage = 'STOPPED'\n"
        f"    error.public_workflow_failure = {failure!r}\n"
        "    raise error\n"
    )
    result, _, directory = _run_plugin(tmp_path, source, [P25_NAME])
    assert result.returncode == 1
    saved = json.loads((directory / f"{P25_NAME}.call.json").read_text())
    assert saved["public_workflow_failure"] == failure
    assert P25_SECRET not in result.stdout + result.stderr + json.dumps(saved)
    expected = "source_parent=ABSENT" if empty_diff else "probe_reason=NO_TOOL_EXECUTION"
    assert expected in diagnostics._safe_summary(saved)

    # Replay the validated observation in a full-size all-other-cases-pass gate.
    junit = tmp_path / "complete.xml"
    _write_real_junit(junit, P25_NAME)
    diagnostics_dir = _protocol_dir(tmp_path, "all-diagnostics")
    _write_diagnostic(
        diagnostics_dir, P25_NODE, "call", workflow_stage="STOPPED",
        public_workflow_failure=saved["public_workflow_failure"],
    )
    evidence = _protocol_dir(tmp_path, "evidence")
    classification = _protocol_dir(tmp_path, "work") / "classification.json"
    assert report.main([
        "--diagnostics", str(diagnostics_dir), "--classification", str(classification),
        str(evidence), str(junit), "1", *REQUIRED_NODE_IDS,
    ]) != 0
    path = evidence / "case-25.json"
    assert not path.stat().st_mode & 0o077
    assert json.loads(path.read_text())["diagnostic"]["public_workflow_failure"] == failure
    assert json.loads(classification.read_text()) == {
        "version": 1, "outcome": "UNKNOWN", "reason_code": "GATE_RESULT_UNCLASSIFIED",
    }
    summary = capsys.readouterr().out
    if empty_diff:
        assert "tool_signal=PATH_NOT_FOUND" in summary and "source_parent=ABSENT" in summary
    else:
        assert "reason_code=FIXTURE_QUALIFICATION_FAILED" in summary
        assert "probe_target=2,probe_reason=NO_TOOL_EXECUTION" in summary
    assert P25_SECRET not in summary + path.read_text()


def test_public_execution_failure_rejects_stale_contradictory_and_unbounded_fields():
    from fixture_e2e_schema import PUBLIC_WORKFLOW_FAILURE_INVALID, validate_public_workflow_failure

    failure = _p25_execution_failure()
    details = failure["execution_failure"]
    for patch in (
        {"correlation_status": "STALE", "attempt_id": None, "step_stage": None},
        {"step_stage": "PLAN"}, {"step_verdict": "BLOCKED"},
        {"execution_failure": None},
        *({"execution_failure": details | change} for change in (
            {"execution_status": "SUCCEEDED"}, {"failure_category": "PRIVATE"},
            {"error_code": "PRIVATE"}, {"reason_code": "PRIVATE"},
            {"reason_code": "FIXTURE_CONFIG_INVALID"}, {"extra": P25_SECRET},
            {"probe": {"target_index": True, "reason": "NO_TOOL_EXECUTION"}},
            {"probe": {"target_index": 3, "reason": "NO_TOOL_EXECUTION"}},
            {"probe": {"target_index": 1, "reason": "PRIVATE"}},
            {"probe": details["probe"] | {"stderr": P25_SECRET}},
        )),
    ):
        error = AssertionError()
        error.public_workflow_failure = failure | patch
        assert validate_public_workflow_failure(error.public_workflow_failure) is None
        assert diagnostics._public_workflow_failure_evidence(error) == PUBLIC_WORKFLOW_FAILURE_INVALID
        with pytest.raises(report.ReportError):
            report._validate_public_workflow_failure(error.public_workflow_failure)


def test_diagnostics_plugin_retains_public_observations_and_sanitizes_hostile(
    tmp_path,
):
    secret = "secret-public-observation-attr"
    valid_failure = {
        "correlation_status": "STALE",
        "workflow_stage": "VERIFY",
        "attempt_id": None,
        "stop_code": None,
        "step_stage": None,
        "step_verdict": None,
    }
    valid_check = {
        "status": "VALID",
        "index": 0,
        "exit_code": 1,
        "classification": "NEGATIVE",
        "reason": "CHECK_FAILED",
        "report_outcome": "TEST_FAILURE",
        "report_reason_code": "ASSERTION_FAILED",
    }
    source = (
        f"def {P28_NAME}():\n"
        f"    print({secret!r})\n"
        f"    error = AssertionError({secret!r})\n"
        "    error.workflow_stage = 'VERIFY'\n"
        "    error.workflow_observation = 'marker-missing'\n"
        f"    error.public_workflow_failure = {valid_failure!r}\n"
        f"    error.public_check_observation = {valid_check!r}\n"
        "    raise error\n"
    )
    case = tmp_path / "valid-plugin"
    case.mkdir()
    result, junit, diagnostics_dir = _run_plugin(case, source, [P28_NAME])
    assert result.returncode != 0
    saved = json.loads(
        (diagnostics_dir / f"{P28_NAME}.call.json").read_text(encoding="utf-8"),
    )
    assert saved["public_workflow_failure"] == valid_failure
    assert saved["public_check_observation"] == valid_check
    assert secret not in json.dumps(saved)
    assert secret not in result.stdout + result.stderr
    evidence = _protocol_dir(case, "evidence")
    work = _protocol_dir(case, "work")
    classification = work / "classification.json"
    assert report.main([
        "--diagnostics", str(diagnostics_dir),
        "--classification", str(classification),
        str(evidence), str(junit), str(result.returncode),
        f"test_gate_case.py::{P28_NAME}",
    ]) != 0
    assert json.loads(classification.read_text(encoding="utf-8")) == {
        "version": 1, "outcome": "UNKNOWN",
        "reason_code": "GATE_RESULT_UNCLASSIFIED",
    }
    receipt = json.loads((evidence / "case-01.json").read_text(encoding="utf-8"))
    assert receipt["diagnostic"]["public_workflow_failure"] == valid_failure
    assert receipt["diagnostic"]["public_check_observation"] == valid_check

    hostile_source = (
        f"def {P28_NAME}():\n"
        "    error = AssertionError('secret-hostile-message')\n"
        "    error.public_workflow_failure = {\n"
        "        'correlation_status': 'CURRENT',\n"
        "        'workflow_stage': 'VERIFY',\n"
        "        'attempt_id': 'P1-00000004',\n"
        f"        'stop_code': {secret!r},\n"
        "        'step_stage': 'PLAN',\n"
        "        'step_verdict': 'BLOCKED',\n"
        "    }\n"
        "    error.public_check_observation = {\n"
        "        'status': 'VALID', 'index': 0, 'exit_code': 1,\n"
        f"        'classification': 'NEGATIVE', 'reason': {secret!r},\n"
        "        'report_outcome': 'TEST_FAILURE',\n"
        "        'report_reason_code': 'ASSERTION_FAILED',\n"
        "    }\n"
        "    raise error\n"
    )
    hostile_case = tmp_path / "hostile-plugin"
    hostile_case.mkdir()
    _result, _junit, hostile_dir = _run_plugin(
        hostile_case, hostile_source, [P28_NAME],
    )
    hostile = json.loads(
        (hostile_dir / f"{P28_NAME}.call.json").read_text(encoding="utf-8"),
    )
    assert hostile["public_workflow_failure"] == {
        "correlation_status": "INVALID",
        "workflow_stage": None,
        "attempt_id": None,
        "stop_code": None,
        "step_stage": None,
        "step_verdict": None,
    }
    assert hostile["public_check_observation"] == {
        "status": "INVALID",
        "index": None,
        "exit_code": None,
        "classification": None,
        "reason": None,
        "report_outcome": None,
        "report_reason_code": None,
    }
    assert secret not in json.dumps(hostile)


def test_reporter_retains_stale_child_return_with_stop_token_but_no_current_cause(
    tmp_path, capsys,
):
    evidence = _protocol_dir(tmp_path, "stale-public-evidence")
    diagnostics_dir = _protocol_dir(tmp_path, "stale-public-diagnostics")
    junit = tmp_path / "stale-public.xml"
    _write_real_junit(junit, P28_NAME)
    stale_failure = _public_failure_body(
        correlation_status="STALE", workflow_stage="VERIFY",
        attempt_id=None, stop_code="PLANNING_BLOCKED",
        step_stage=None, step_verdict=None,
    )
    child = {
        "record_type": "return", "status": "AVAILABLE",
        "child_exit_code": 2, "error_code": None,
        "workflow_stage": "VERIFY", "attempt_id": "P1-00000003",
        "stop_code": "PLANNING_BLOCKED",
    }
    _write_diagnostic(
        diagnostics_dir, P28_NODE, "call",
        reason="WORKFLOW_CHILD_EXIT_2",
        workflow_stage="VERIFY",
        workflow_observation="marker-missing",
        child=child,
        public_workflow_failure=stale_failure,
        public_check_observation=_public_check_body(
            status="ABSENT", index=None, exit_code=None, classification=None,
            reason=None, report_outcome=None, report_reason_code=None,
        ),
    )
    diagnostics_text = (
        diagnostics_dir / f"{P28_NAME}.call.json"
    ).read_text(encoding="utf-8")
    assert "secret" not in diagnostics_text
    outcomes, duplicates = report.read_outcomes(junit, REQUIRED_NODE_IDS)
    parsed = report.read_diagnostics(diagnostics_dir, REQUIRED_NODE_IDS)
    diagnostic = parsed[P28_NODE]["call"]
    assert diagnostic.public_workflow_failure is not None
    assert diagnostic.public_workflow_failure.correlation_status == "STALE"
    assert diagnostic.public_workflow_failure.attempt_id is None
    assert diagnostic.public_workflow_failure.stop_code == "PLANNING_BLOCKED"
    assert diagnostic.workflow_attempt_id is None
    assert diagnostic.child is not None
    assert diagnostic.child.attempt_id == "P1-00000003"
    assert diagnostic.child.stop_code == "PLANNING_BLOCKED"
    receipts = report.build_receipts(
        REQUIRED_NODE_IDS, outcomes, duplicates, 1, parsed,
    )
    assert report.classify_gate(receipts, 1) == report.GateClassification(
        "UNKNOWN", "GATE_RESULT_UNCLASSIFIED",
    )
    assert report.main([
        "--diagnostics", str(diagnostics_dir),
        str(evidence), str(junit), "1", *REQUIRED_NODE_IDS,
    ]) != 0
    index = REQUIRED_CASE_NAMES.index(P28_NAME) + 1
    receipt = json.loads(
        (evidence / f"case-{index:02d}.json").read_text(encoding="utf-8"),
    )
    assert receipt["diagnostic"]["public_workflow_failure"] == stale_failure
    assert receipt["diagnostic"]["child"] == child
    assert "workflow_attempt_id" not in receipt["diagnostic"]
    assert receipt["diagnostic"]["error_code"] is None
    captured = capsys.readouterr().out
    assert "public_failure=correlation_status=STALE" in captured
    assert "stop_code=PLANNING_BLOCKED" in captured
    assert "child_attempt_id=P1-00000003" in captured
    assert "child_stop_code=PLANNING_BLOCKED" in captured


def test_stale_public_failure_never_promotes_child_signal_or_environment():
    stale_failure = report.PublicWorkflowFailure(
        "STALE", "VERIFY", None, "PLANNING_BLOCKED", None, None,
    )
    for error_code, exit_code in (
        ("FIXTURE_PROVIDER_UNAVAILABLE", 130),
        ("FIXTURE_INTERRUPTED", 130),
        (None, 130),
    ):
        child = child_diagnostics.validate_embedded_child({
            "record_type": "return", "status": "AVAILABLE",
            "child_exit_code": exit_code,
            "error_code": error_code,
            "workflow_stage": "VERIFY", "attempt_id": "P1-00000003",
            "stop_code": "PLANNING_BLOCKED",
        })
        diagnostic = report.Diagnostic(
            node_id=P28_NODE, case_id=P28_NAME, phase="call",
            exception_type="AssertionError",
            reason=f"WORKFLOW_CHILD_EXIT_{exit_code}",
            location="repository", file=SOURCE_FILE, line=10,
            frames=((SOURCE_FILE, 10),), fixture_phase=None,
            error_code=None, child=child, workflow_stage="VERIFY",
            public_workflow_failure=stale_failure,
        )
        receipts = [
            report.CaseReceipt(NAME_ONE, "pass", 1.0),
            report.CaseReceipt(P28_NAME, "fail", 1.0, diagnostic),
        ]
        assert report.classify_gate(receipts, 1) == report.GateClassification(
            "UNKNOWN", "GATE_RESULT_UNCLASSIFIED",
        )
    # A genuinely matching current attempt with verified exit 130 remains a
    # positive current-signal control even when the stop token is retained.
    current_failure = report.PublicWorkflowFailure(
        "CURRENT", "VERIFY", "P1-00000004", "PLANNING_BLOCKED", None, None,
    )
    current_child = child_diagnostics.validate_embedded_child({
        "record_type": "return", "status": "AVAILABLE",
        "child_exit_code": 130, "error_code": None,
        "workflow_stage": "VERIFY", "attempt_id": "P1-00000004",
        "stop_code": "PLANNING_BLOCKED",
    })
    current_diagnostic = report.Diagnostic(
        node_id=P28_NODE, case_id=P28_NAME, phase="call",
        exception_type="AssertionError", reason="WORKFLOW_CHILD_EXIT_130",
        location="repository", file=SOURCE_FILE, line=10,
        frames=((SOURCE_FILE, 10),), fixture_phase=None,
        error_code=None, child=current_child, workflow_stage="VERIFY",
        public_workflow_failure=current_failure,
    )
    assert report.classify_gate([
        report.CaseReceipt(NAME_ONE, "pass", 1.0),
        report.CaseReceipt(P28_NAME, "fail", 1.0, current_diagnostic),
    ], 1) == report.GateClassification(
        "ENVIRONMENT_FAILURE", "GATE_SIGNALED",
    )


def test_plugin_revalidates_child_snapshot_and_rejects_changed_contents(
    tmp_path, capsys,
):
    for changed in (False, True):
        case = tmp_path / f"snapshot-{changed}"
        case.mkdir()
        directory = _private_child_directory(case, "child")
        path = directory / "return.json"
        assert child_diagnostics.emit_child_return(
            path, child_exit_code=2, error_code=None,
            workflow_stage="VERIFY", attempt_id="P1-00000003",
            stop_code="PLANNING_BLOCKED",
        )
        snapshot = child_diagnostics.read_child_diagnostic(
            path, expected_exit_code=2,
        ).payload()
        if changed:
            mutated = dict(snapshot)
            mutated["attempt_id"] = "P1-00000004"
            path.write_text(
                json.dumps({"version": 1, "status": "AVAILABLE", **mutated})
                + "\n",
                encoding="utf-8",
            )
            path.chmod(0o600)
        source = (
            f"def {P25_NAME}():\n"
            "    error = AssertionError('secret-snapshot-output')\n"
            "    error.workflow_child_exit_code = 2\n"
            f"    error.child_diagnostic_path = {str(path)!r}\n"
            f"    error.child_diagnostic_snapshot = {snapshot!r}\n"
            "    raise error\n"
        )
        result, junit, diagnostics_dir = _run_plugin(
            case, source, [P25_NAME],
        )
        assert result.returncode != 0
        saved = json.loads(
            (diagnostics_dir / f"{P25_NAME}.call.json").read_text(
                encoding="utf-8",
            ),
        )
        assert saved["reason"] == "WORKFLOW_CHILD_EXIT_2"
        if changed:
            assert saved["child"] == {"status": "DIAGNOSTIC_UNAVAILABLE"}
        else:
            assert saved["child"]["status"] == "AVAILABLE"
            assert saved["child"]["attempt_id"] == "P1-00000003"
            assert saved["child"]["stop_code"] == "PLANNING_BLOCKED"
        assert "secret-snapshot-output" not in json.dumps(saved)
        capsys.readouterr()


# ---------------------------------------------------------------------------
# FIXTURE-06-C cycle 8 public invocation report and plugin controls
# ---------------------------------------------------------------------------


def _public_invocation_body(**overrides):
    from fixture_e2e_schema import validate_public_invocation

    att = "P1-00000003"
    summary = [
        "PRESENT", "VERIFY", 3, att, "INTERRUPTED", "NOT_STARTED",
        "MATCH", "ABSENT", "MATCH", "CLEANED", True, True, False, True,
        "FIXTURE_INTERRUPTED",
    ]
    body = {
        "version": 1,
        "invocation_id": "ab" * 16,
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
        "events": [[1, "EMIT", "WORKFLOW_START", "PREFLIGHT", None, None]],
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
    assert normalized is not None, body
    return normalized


def _max_public_invocation_body():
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


def test_reporter_retains_validated_public_invocation_and_sanitizes_summary(
    tmp_path, capsys,
):
    from fixture_e2e_schema import public_invocation_summary

    body = _public_invocation_body()
    evidence = _protocol_dir(tmp_path, "public-invocation-evidence")
    diagnostics_dir = _protocol_dir(tmp_path, "public-invocation-diagnostics")
    junit = tmp_path / "public-invocation.xml"
    _write_real_junit(junit, P25_NAME)
    _write_diagnostic(
        diagnostics_dir, P25_NODE, "call",
        reason="assert value ==",
        workflow_stage="VERIFY",
        public_invocation=body,
    )
    parsed = report.read_diagnostics(diagnostics_dir, REQUIRED_NODE_IDS)
    diagnostic = parsed[P25_NODE]["call"]
    assert diagnostic.public_invocation == body
    assert report.main([
        "--diagnostics", str(diagnostics_dir),
        str(evidence), str(junit), "1", *REQUIRED_NODE_IDS,
    ]) != 0
    index = REQUIRED_CASE_NAMES.index(P25_NAME) + 1
    receipt = json.loads(
        (evidence / f"case-{index:02d}.json").read_text(encoding="utf-8"),
    )
    assert receipt["diagnostic"]["public_invocation"] == body
    captured = capsys.readouterr().out
    assert "public_invocation=id=" in captured
    assert "site=CLI_HANDLER_ERROR" in captured
    assert "code=ROADMAP_MISSING" in captured
    assert "admission=NOT_ADMITTED" in captured
    assert "before=PRESENT/VERIFY/3/P1-00000003" in captured
    assert "after=PRESENT/VERIFY/3/P1-00000003" in captured
    assert "first_refusal=NONE" in captured
    # The summary helper itself is bounded and sanitized.
    summary = public_invocation_summary(body)
    assert len(summary) <= 800
    assert "secret" not in summary


@pytest.mark.parametrize("invalid", [
    "secret-string",
    {**_public_invocation_body(), "extra": "secret-extra"},
    {**_public_invocation_body(), "invocation_id": "a" * 31},
    {
        **_public_invocation_body(),
        "terminal": {
            **_public_invocation_body()["terminal"],
            "code": "SECRET_UNLISTED",
        },
    },
    {
        **_public_invocation_body(),
        "marker": {"status": "FRESH_LIVE", "attempt_id": "P1-00000099"},
    },
    {
        **_public_invocation_body(),
        "signal": {"sent": True, "target_current": True},
    },
    {
        **_public_invocation_body(),
        "events": [
            [1, "EMIT", "WORKFLOW_START", "PREFLIGHT", None, None],
            [1, "ADMISSION", "ATTEMPT_ADMITTED", "VERIFY", None, None],
        ],
        "event_count": 2,
        "events_overflow": 0,
    },
])
def test_reporter_rejects_malformed_public_invocation(tmp_path, invalid):
    diagnostics_dir = _protocol_dir(
        tmp_path, f"invalid-invocation-{abs(hash(repr(invalid))) % 100000}",
    )
    body = _diagnostic_body(
        P25_NODE, "call", workflow_stage="VERIFY",
        public_invocation=invalid,
    )
    _write_body(diagnostics_dir, "invocation.json", body)
    with pytest.raises(report.ReportError):
        report.read_diagnostics(diagnostics_dir, (P25_NODE,))


def test_reporter_retains_unavailable_marker_and_mismatched_child_identity(
    tmp_path, capsys,
):
    evidence = _protocol_dir(tmp_path, "invocation-unavailable-evidence")
    diagnostics_dir = _protocol_dir(tmp_path, "invocation-unavailable-diag")
    junit = tmp_path / "invocation-unavailable.xml"
    _write_real_junit(junit, P28_NAME)
    child = {
        "record_type": "return", "status": "AVAILABLE",
        "child_exit_code": 2, "error_code": None,
        "workflow_stage": "VERIFY", "attempt_id": "P1-00000003",
        "stop_code": None,
    }
    _write_diagnostic(
        diagnostics_dir, P28_NODE, "call",
        reason="WORKFLOW_CHILD_EXIT_2",
        workflow_stage="VERIFY",
        workflow_observation="marker-missing",
        child=child,
        public_invocation=dict(
            report.PUBLIC_INVOCATION_UNAVAILABLE
            if hasattr(report, "PUBLIC_INVOCATION_UNAVAILABLE")
            else {"status": "DIAGNOSTIC_UNAVAILABLE"},
        ),
    )
    assert report.main([
        "--diagnostics", str(diagnostics_dir),
        str(evidence), str(junit), "1", *REQUIRED_NODE_IDS,
    ]) != 0
    index = REQUIRED_CASE_NAMES.index(P28_NAME) + 1
    receipt = json.loads(
        (evidence / f"case-{index:02d}.json").read_text(encoding="utf-8"),
    )
    assert receipt["diagnostic"]["public_invocation"] == {
        "status": "DIAGNOSTIC_UNAVAILABLE",
    }
    captured = capsys.readouterr().out
    assert "public_invocation=DIAGNOSTIC_UNAVAILABLE" in captured

    # A child embedded invocation with a different invocation ID makes the
    # record explicitly unavailable rather than promoting stale/foreign data.
    mismatch_dir = _protocol_dir(tmp_path, "invocation-mismatch-diag")
    child_with_invocation = {
        **child,
        "public_invocation": _public_invocation_body(invocation_id="cd" * 16),
    }
    _write_diagnostic(
        mismatch_dir, P28_NODE, "call",
        reason="WORKFLOW_CHILD_EXIT_2",
        workflow_stage="VERIFY",
        workflow_observation="marker-missing",
        child=child_with_invocation,
        public_invocation=_public_invocation_body(invocation_id="ef" * 16),
    )
    parsed = report.read_diagnostics(mismatch_dir, (P28_NODE,))
    diagnostic = parsed[P28_NODE]["call"]
    assert diagnostic.public_invocation == {
        "status": "DIAGNOSTIC_UNAVAILABLE",
    }


def test_diagnostics_plugin_retains_public_invocation_and_bounds_max_record(
    tmp_path, capsys,
):
    from fixture_e2e_schema import public_invocation_summary

    valid = _public_invocation_body()
    source = (
        f"def {P25_NAME}():\n"
        "    secret = 'secret-invocation-plugin-output'\n"
        "    print(secret)\n"
        "    error = AssertionError(secret)\n"
        "    error.workflow_stage = 'VERIFY'\n"
        f"    error.public_invocation = {valid!r}\n"
        f"    error.public_invocation_snapshot = {valid!r}\n"
        "    raise error\n"
    )
    case = tmp_path / "invocation-plugin"
    case.mkdir()
    result, junit, diagnostics_dir = _run_plugin(case, source, [P25_NAME])
    assert result.returncode != 0
    saved_path = diagnostics_dir / f"{P25_NAME}.call.json"
    assert saved_path.stat().st_size <= report.MAX_DIAGNOSTIC_BYTES
    saved = json.loads(saved_path.read_text(encoding="utf-8"))
    assert saved["public_invocation"] == valid
    assert "secret-invocation-plugin-output" not in json.dumps(saved)
    evidence = _protocol_dir(case, "evidence")
    work = _protocol_dir(case, "work")
    classification = work / "classification.json"
    assert report.main([
        "--diagnostics", str(diagnostics_dir),
        "--classification", str(classification),
        str(evidence), str(junit), str(result.returncode),
        f"test_gate_case.py::{P25_NAME}",
    ]) != 0
    receipt = json.loads((evidence / "case-01.json").read_text(encoding="utf-8"))
    assert receipt["diagnostic"]["public_invocation"] == valid
    assert "public_invocation=" in capsys.readouterr().out
    # A known public branch without a source-defect proof cannot become
    # TEST_FAILURE merely from diagnostic presence.
    assert json.loads(classification.read_text(encoding="utf-8")) == {
        "version": 1, "outcome": "UNKNOWN",
        "reason_code": "GATE_RESULT_UNCLASSIFIED",
    }

    # Hostile/malformed/secret-bearing attributes become DIAGNOSTIC_UNAVAILABLE.
    hostile_source = (
        f"def {P25_NAME}():\n"
        "    error = AssertionError('secret-invocation-hostile')\n"
        "    error.public_invocation = {\n"
        "        'version': 1,\n"
        f"        'invocation_id': {'ab' * 16!r},\n"
        "        'case': 'P25',\n"
        "        'subcase': 'CRASH_CONTINUATION',\n"
        "        'command': 'RUN',\n"
        "        'extra': 'secret-invocation-hostile',\n"
        "    }\n"
        "    raise error\n"
    )
    hostile_case = tmp_path / "invocation-hostile"
    hostile_case.mkdir()
    _result, _junit, hostile_dir = _run_plugin(
        hostile_case, hostile_source, [P25_NAME],
    )
    hostile = json.loads(
        (hostile_dir / f"{P25_NAME}.call.json").read_text(encoding="utf-8"),
    )
    assert hostile["public_invocation"] == {
        "status": "DIAGNOSTIC_UNAVAILABLE",
    }
    assert "secret-invocation-hostile" not in json.dumps(hostile)

    # Changed file after an in-memory snapshot is also unavailable.
    snapshot_source = (
        f"def {P25_NAME}():\n"
        "    error = AssertionError('secret-invocation-snapshot')\n"
        f"    error.public_invocation = {valid!r}\n"
        f"    error.public_invocation_snapshot = {_public_invocation_body(invocation_id='cd' * 16)!r}\n"
        "    raise error\n"
    )
    snapshot_case = tmp_path / "invocation-snapshot"
    snapshot_case.mkdir()
    _result, _junit, snapshot_dir = _run_plugin(
        snapshot_case, snapshot_source, [P25_NAME],
    )
    snapshot = json.loads(
        (snapshot_dir / f"{P25_NAME}.call.json").read_text(encoding="utf-8"),
    )
    assert snapshot["public_invocation"] == {
        "status": "DIAGNOSTIC_UNAVAILABLE",
    }

    # Maximum valid record plus maximum report metadata remains within 8192.
    maximal = _max_public_invocation_body()
    max_source = (
        "import json\n"
        f"def {P25_NAME}():\n"
        "    error = AssertionError('x' * 190)\n"
        "    error.workflow_stage = 'UNCLASSIFIED'\n"
        f"    error.public_invocation = json.loads({json.dumps(maximal)!r})\n"
        f"    error.public_invocation_snapshot = json.loads({json.dumps(maximal)!r})\n"
        "    raise error\n"
    )
    max_case = tmp_path / "invocation-max"
    max_case.mkdir()
    _result, max_junit, max_diag = _run_plugin(
        max_case, max_source, [P25_NAME],
    )
    max_path = max_diag / f"{P25_NAME}.call.json"
    assert max_path.stat().st_size <= report.MAX_DIAGNOSTIC_BYTES
    max_saved = json.loads(max_path.read_text(encoding="utf-8"))
    assert max_saved["public_invocation"]["terminal"] == maximal["terminal"]
    max_evidence = _protocol_dir(max_case, "evidence")
    assert report.main([
        "--diagnostics", str(max_diag),
        str(max_evidence), str(max_junit), "1",
        f"test_gate_case.py::{P25_NAME}",
    ]) != 0
    max_receipt = json.loads(
        (max_evidence / "case-01.json").read_text(encoding="utf-8"),
    )
    assert max_receipt["diagnostic"]["public_invocation"] == maximal
    assert len(public_invocation_summary(maximal)) <= 800
    capsys.readouterr()


def test_p25_public_invocation_survives_disposable_cleanup_into_failed_receipt(
    tmp_path, capsys,
):
    disposable = tmp_path / "disposable-p25"
    disposable.mkdir()
    marker = disposable / "ephemeral.txt"
    marker.write_text("temporary", encoding="utf-8")
    case = tmp_path / "p25-cleanup"
    case.mkdir()
    payload = _public_invocation_body(invocation_id="99" * 16)
    source = (
        f"from pathlib import Path\n"
        f"def {P25_NAME}():\n"
        f"    assert Path({str(marker)!r}).read_text(encoding='utf-8') == 'temporary'\n"
        "    error = AssertionError('secret-p25-cleanup')\n"
        "    error.workflow_stage = 'VERIFY'\n"
        f"    error.public_invocation = {payload!r}\n"
        f"    error.public_invocation_snapshot = {payload!r}\n"
        "    raise error\n"
    )
    result, junit, diagnostics_dir = _run_plugin(case, source, [P25_NAME])
    assert result.returncode != 0
    shutil.rmtree(disposable)
    assert not marker.exists()
    evidence = _protocol_dir(case, "evidence")
    work = _protocol_dir(case, "work")
    classification = work / "classification.json"
    assert report.main([
        "--diagnostics", str(diagnostics_dir),
        "--classification", str(classification),
        str(evidence), str(junit), str(result.returncode),
        f"test_gate_case.py::{P25_NAME}",
    ]) != 0
    receipt = json.loads((evidence / "case-01.json").read_text(encoding="utf-8"))
    assert receipt["status"] == "fail"
    assert receipt["diagnostic"]["public_invocation"] == payload
    assert json.loads(classification.read_text(encoding="utf-8")) == {
        "version": 1, "outcome": "UNKNOWN",
        "reason_code": "GATE_RESULT_UNCLASSIFIED",
    }
    assert "public_invocation=id=" in capsys.readouterr().out


def test_public_invocation_does_not_change_signal_or_environment_classification():
    # Stale child exit 130 and a prior FIXTURE_INTERRUPTED never become a
    # current signal or environment classification merely because the new
    # public-invocation record is present.
    stale_failure = report.PublicWorkflowFailure(
        "STALE", "VERIFY", None, None, None, None,
    )
    child = child_diagnostics.validate_embedded_child({
        "record_type": "return", "status": "AVAILABLE",
        "child_exit_code": 130, "error_code": "FIXTURE_INTERRUPTED",
        "workflow_stage": "VERIFY", "attempt_id": "P1-00000003",
        "stop_code": None,
    })
    attribution = _public_invocation_body()
    diagnostic = report.Diagnostic(
        node_id=P28_NODE, case_id=P28_NAME, phase="call",
        exception_type="AssertionError", reason="WORKFLOW_CHILD_EXIT_130",
        location="repository", file=SOURCE_FILE, line=10,
        frames=((SOURCE_FILE, 10),), fixture_phase=None,
        error_code=None, child=child, workflow_stage="VERIFY",
        public_workflow_failure=stale_failure,
        public_invocation=attribution,
    )
    receipts = [
        report.CaseReceipt(NAME_ONE, "pass", 1.0),
        report.CaseReceipt(P28_NAME, "fail", 1.0, diagnostic),
    ]
    assert report.classify_gate(receipts, 1) == report.GateClassification(
        "UNKNOWN", "GATE_RESULT_UNCLASSIFIED",
    )
    # An independently proved prerequisite failure retains classification.
    prerequisite = report.Diagnostic(
        node_id=P28_NODE, case_id=P28_NAME, phase="call",
        exception_type="RuntimeError", reason="raise RuntimeError",
        location="repository", file=SOURCE_FILE, line=10,
        frames=((SOURCE_FILE, 10),), fixture_phase=None,
        error_code="FIXTURE_S3_TRANSPORT_FAILURE",
        public_invocation=attribution,
    )
    assert report.classify_gate([
        report.CaseReceipt(NAME_ONE, "pass", 1.0),
        report.CaseReceipt(P28_NAME, "fail", 1.0, prerequisite),
    ], 1) == report.GateClassification(
        "ENVIRONMENT_FAILURE", "GATE_PREREQUISITE_FAILED",
    )
    # Existing 29-case registration remains complete and unique.
    assert len(REQUIRED_CASE_NAMES) == 33
    assert len(set(REQUIRED_CASE_NAMES)) == 33


def test_reporter_and_plugin_retain_current_plan_stop_privately_non_pass(
    tmp_path, capsys,
):
    evidence = _protocol_dir(tmp_path, "plan-stop-evidence")
    diagnostics_dir = _protocol_dir(tmp_path, "plan-stop-diagnostics")
    junit = tmp_path / "plan-stop.xml"
    _write_real_junit(junit, P28_NAME)
    failure = _public_failure_body(
        correlation_status="CURRENT",
        workflow_stage="PLAN",
        attempt_id="P1-00000001",
        stop_code="PLANNING_BLOCKED",
        step_stage="PLAN",
        step_verdict="BLOCKED",
    )
    child = {
        "record_type": "return", "status": "AVAILABLE",
        "child_exit_code": 2, "error_code": None,
        "workflow_stage": "PLAN", "attempt_id": "P1-00000001",
        "stop_code": "PLANNING_BLOCKED",
    }
    _write_diagnostic(
        diagnostics_dir, P28_NODE, "call",
        reason="WORKFLOW_CHILD_EXIT_2", workflow_stage="PLAN",
        child=child, public_workflow_failure=failure,
    )
    parsed = report.read_diagnostics(diagnostics_dir, REQUIRED_NODE_IDS)
    diagnostic = parsed[P28_NODE]["call"]
    assert diagnostic.public_workflow_failure is not None
    assert diagnostic.public_workflow_failure.correlation_status == "CURRENT"
    assert diagnostic.public_workflow_failure.workflow_stage == "PLAN"
    assert diagnostic.public_workflow_failure.attempt_id == "P1-00000001"
    assert diagnostic.public_workflow_failure.step_stage == "PLAN"
    assert diagnostic.public_workflow_failure.step_verdict == "BLOCKED"
    outcomes, duplicates = report.read_outcomes(junit, REQUIRED_NODE_IDS)
    receipts = report.build_receipts(
        REQUIRED_NODE_IDS, outcomes, duplicates, 1, parsed,
    )
    assert report.classify_gate(receipts, 1) == report.GateClassification(
        "UNKNOWN", "GATE_RESULT_UNCLASSIFIED",
    )
    assert report.main([
        "--diagnostics", str(diagnostics_dir),
        str(evidence), str(junit), "1", *REQUIRED_NODE_IDS,
    ]) != 0
    index = REQUIRED_CASE_NAMES.index(P28_NAME) + 1
    receipt = json.loads(
        (evidence / f"case-{index:02d}.json").read_text(encoding="utf-8"),
    )
    assert receipt["status"] == "fail"
    assert receipt["diagnostic"]["public_workflow_failure"] == failure
    assert receipt["diagnostic"]["child"] == child
    captured = capsys.readouterr().out
    assert "public_failure=correlation_status=CURRENT" in captured
    assert "attempt_id=P1-00000001" in captured
    assert "stop_code=PLANNING_BLOCKED" in captured
    assert "step_stage=PLAN" in captured
    assert "step_verdict=BLOCKED" in captured
    assert "child_stop_code=PLANNING_BLOCKED" in captured

    secret = "secret-current-plan-stop"
    source = (
        f"def {P28_NAME}():\n"
        f"    print({secret!r})\n"
        f"    error = AssertionError({secret!r})\n"
        "    error.workflow_child_exit_code = 2\n"
        f"    error.public_workflow_failure = {failure!r}\n"
        "    raise error\n"
    )
    case = tmp_path / "plan-stop-plugin"
    case.mkdir()
    result, plugin_junit, plugin_dir = _run_plugin(case, source, [P28_NAME])
    assert result.returncode != 0
    saved = json.loads(
        (plugin_dir / f"{P28_NAME}.call.json").read_text(encoding="utf-8"),
    )
    assert saved["reason"] == "WORKFLOW_CHILD_EXIT_2"
    assert saved["public_workflow_failure"] == failure
    assert secret not in json.dumps(saved)
    assert secret not in result.stdout + result.stderr
    plugin_evidence = _protocol_dir(case, "evidence")
    plugin_work = _protocol_dir(case, "work")
    classification = plugin_work / "classification.json"
    assert report.main([
        "--diagnostics", str(plugin_dir),
        "--classification", str(classification),
        str(plugin_evidence), str(plugin_junit), str(result.returncode),
        f"test_gate_case.py::{P28_NAME}",
    ]) != 0
    assert json.loads(classification.read_text(encoding="utf-8")) == {
        "version": 1, "outcome": "UNKNOWN",
        "reason_code": "GATE_RESULT_UNCLASSIFIED",
    }
    plugin_receipt = json.loads(
        (plugin_evidence / "case-01.json").read_text(encoding="utf-8"),
    )
    assert plugin_receipt["diagnostic"]["public_workflow_failure"] == failure


# ---------------------------------------------------------------------------
# FIXTURE-07-B bounded R14 failure diagnostic context
# ---------------------------------------------------------------------------


def _r14_context_body(**overrides: object) -> dict[str, object]:
    body: dict[str, object] = {
        "stage": "FINAL",
        "runtime": "PARTIAL",
        "coverage": "PARTIAL",
        "phase": None,
        "phase_status": None,
        "reason_code": "LINUX_RELATIONSHIPS_INCOMPLETE",
        "target_code": "PROCESS_LINK_MISMATCH",
        "omissions": [{
            "reason_code": "LINUX_RELATIONSHIPS_INCOMPLETE", "count": 2,
        }],
    }
    body.update(overrides)
    return body


def test_reporter_retains_valid_r14_context_privately(tmp_path, capsys):
    evidence = _protocol_dir(tmp_path, "r14-evidence")
    diagnostics_dir = _protocol_dir(tmp_path, "r14-diagnostics")
    junit = tmp_path / "r14-junit.xml"
    _write_junit(junit, [(NAME_ONE, "fail", 1.0)])
    context = _r14_context_body()
    _write_diagnostic(
        diagnostics_dir, NODE_ONE, "call",
        exception_type="AssertionError",
        r14_context=context,
    )
    parsed = report.read_diagnostics(diagnostics_dir, (NODE_ONE,))
    diagnostic = parsed[NODE_ONE]["call"]
    assert diagnostic.r14_context == context
    assert report.main([
        "--diagnostics", str(diagnostics_dir),
        str(evidence), str(junit), "1", NODE_ONE,
    ]) == 1
    receipt = json.loads((evidence / "case-01.json").read_text(encoding="utf-8"))
    assert receipt["diagnostic"]["r14_context"] == context
    captured = capsys.readouterr().out
    assert (
        "r14=stage=FINAL,runtime=PARTIAL,coverage=PARTIAL,"
        "phase=NONE,phase_status=NONE,"
        "reason=LINUX_RELATIONSHIPS_INCOMPLETE,"
        "target=PROCESS_LINK_MISMATCH,"
        "omissions=LINUX_RELATIONSHIPS_INCOMPLETE:2"
    ) in captured


@pytest.mark.parametrize("context", [
    {**_r14_context_body(), "extra": "secret-extra"},
    {k: v for k, v in _r14_context_body().items() if k != "target_code"},
    _r14_context_body(stage="SECRET_STAGE"),
    _r14_context_body(runtime="SECRET_RUNTIME"),
    _r14_context_body(coverage="SECRET_COVERAGE"),
    _r14_context_body(phase="secret-phase"),
    _r14_context_body(phase_status="SECRET_STATUS"),
    _r14_context_body(reason_code="SECRET_REASON"),
    _r14_context_body(target_code="SECRET_TARGET"),
    _r14_context_body(omissions=[{
        "reason_code": "SECRET_OMISSION", "count": 1,
    }]),
    _r14_context_body(omissions=[{
        "reason_code": "LINUX_RELATIONSHIPS_INCOMPLETE", "count": 0,
    }]),
    _r14_context_body(omissions=[{
        "reason_code": "LINUX_RELATIONSHIPS_INCOMPLETE", "count": 10**9 + 1,
    }]),
    _r14_context_body(omissions=[{
        "reason_code": "LINUX_RELATIONSHIPS_INCOMPLETE", "count": True,
    }]),
    _r14_context_body(omissions=[{
        "reason_code": "LINUX_RELATIONSHIPS_INCOMPLETE", "count": 1,
        "extra": "secret",
    }]),
    _r14_context_body(omissions=[
        {"reason_code": "PID_NOT_OBSERVED", "count": 1},
        {"reason_code": "LINUX_RELATIONSHIPS_INCOMPLETE", "count": 1},
    ]),
    _r14_context_body(omissions="LINUX_RELATIONSHIPS_INCOMPLETE"),
    _r14_context_body(omissions=[
        {"reason_code": "LINUX_RELATIONSHIPS_INCOMPLETE", "count": 1},
    ] * 33),
    None,
    "secret-context-string",
])
def test_reporter_rejects_malformed_r14_context(tmp_path, context):
    diagnostics_dir = _protocol_dir(
        tmp_path, f"r14-invalid-{abs(hash(repr(context))) % 100000}",
    )
    body = _diagnostic_body(NODE_ONE, "call", r14_context=context)
    _write_body(diagnostics_dir, "r14.json", body)
    with pytest.raises(report.ReportError):
        report.read_diagnostics(diagnostics_dir, (NODE_ONE,))


def test_diagnostics_plugin_normalizes_and_redacts_r14_context(tmp_path):
    secret = "secret-r14-plugin-sentinel"
    valid_context = _r14_context_body()
    source = (
        "def test_r14_valid():\n"
        f"    print({secret!r})\n"
        f"    error = AssertionError({secret!r})\n"
        f"    error.r14_context = {valid_context!r}\n"
        "    raise error\n"
        "\n"
        "def test_r14_hostile():\n"
        f"    error = AssertionError({secret!r})\n"
        "    error.r14_context = {\n"
        f"        'stage': {secret!r}, 'runtime': {secret!r},\n"
        f"        'coverage': {secret!r}, 'phase': {secret!r},\n"
        f"        'phase_status': {secret!r}, 'reason_code': {secret!r},\n"
        f"        'target_code': {secret!r},\n"
        f"        'omissions': [{{'reason_code': {secret!r}, 'count': 3}}],\n"
        f"        'extra': {secret!r},\n"
        "    }\n"
        "    raise error\n"
        "\n"
        "def test_r14_wrong_shape():\n"
        f"    error = AssertionError({secret!r})\n"
        f"    error.r14_context = {secret!r}\n"
        "    raise error\n"
    )
    required = [
        "test_r14_valid", "test_r14_hostile", "test_r14_wrong_shape",
    ]
    result, junit, diagnostics_dir = _run_plugin(tmp_path, source, required)
    assert result.returncode != 0
    records = {
        name: json.loads(
            (diagnostics_dir / f"{name}.call.json").read_text(encoding="utf-8"),
        )
        for name in required
    }
    assert records["test_r14_valid"]["r14_context"] == valid_context
    assert records["test_r14_hostile"]["r14_context"] == {
        "stage": "UNKNOWN",
        "runtime": "UNKNOWN",
        "coverage": "UNKNOWN",
        "phase": None,
        "phase_status": "UNKNOWN",
        "reason_code": "UNKNOWN",
        "target_code": "UNKNOWN",
        "omissions": [{"reason_code": "UNKNOWN", "count": 3}],
    }
    assert records["test_r14_wrong_shape"]["r14_context"] == {
        "stage": "UNKNOWN",
        "runtime": "UNKNOWN",
        "coverage": "UNKNOWN",
        "phase": None,
        "phase_status": None,
        "reason_code": None,
        "target_code": None,
        "omissions": [],
    }
    retained = (
        json.dumps(records)
        + result.stdout
        + result.stderr
        + junit.read_text(encoding="utf-8")
    )
    assert secret not in retained
    assert "r14=stage=FINAL,runtime=PARTIAL" in result.stdout
    assert "r14=stage=UNKNOWN,runtime=UNKNOWN" in result.stdout

    evidence = _protocol_dir(tmp_path, "r14-plugin-evidence")
    work = _protocol_dir(tmp_path, "r14-plugin-work")
    classification = work / "classification.json"
    nodes = [f"test_gate_case.py::{name}" for name in required]
    assert report.main([
        "--diagnostics", str(diagnostics_dir),
        "--classification", str(classification),
        str(evidence), str(junit), str(result.returncode), *nodes,
    ]) != 0
    receipt = json.loads((evidence / "case-01.json").read_text(encoding="utf-8"))
    assert receipt["diagnostic"]["r14_context"] == valid_context
    assert json.loads(classification.read_text(encoding="utf-8")) == {
        "version": 1,
        "outcome": "TEST_FAILURE",
        "reason_code": "REQUIRED_CASE_ASSERTION_FAILED",
    }
    report_retained = "\n".join(
        path.read_text(encoding="utf-8") for path in evidence.iterdir()
    )
    assert secret not in report_retained


@pytest.mark.parametrize("target_code", [
    "NETWORK_TARGET_RECORD_MISSING",
    "NETWORK_TARGET_MEMBERSHIP_MISSING",
    "NETWORK_TARGET_LINK_MISSING",
    "NETWORK_TARGET_UNRESOLVED",
    "VOLUME_TARGET_RECORD_MISSING",
    "VOLUME_TARGET_MOUNT_MISSING",
    "VOLUME_TARGET_LINK_MISSING",
    "VOLUME_TARGET_UNRESOLVED",
])
def test_reporter_accepts_bounded_target_resource_r14_codes(
    tmp_path, target_code,
):
    diagnostics_dir = _protocol_dir(tmp_path, f"r14-target-{target_code}")
    context = _r14_context_body(
        phase="networks",
        phase_status="PARTIAL",
        reason_code="NETWORK_RECORD_LIMIT",
        target_code=target_code,
        omissions=[{"reason_code": "NETWORK_RECORD_LIMIT", "count": 2}],
    )
    _write_diagnostic(
        diagnostics_dir, NODE_ONE, "call",
        exception_type="AssertionError",
        r14_context=context,
    )
    parsed = report.read_diagnostics(diagnostics_dir, (NODE_ONE,))
    assert parsed[NODE_ONE]["call"].r14_context == context


# ---------------------------------------------------------------------------
# FIXTURE-07-B bounded R14 failure-aggregation diagnostics
# ---------------------------------------------------------------------------


def _r14_aggregate_body(**overrides: object) -> dict[str, object]:
    body: dict[str, object] = {
        "preceding": {
            "stage": "SERVICE_SETUP",
            "failure_kind": "PREREQUISITE",
            "code": "FIXTURE_PROVIDER_UNAVAILABLE",
        },
        "cleanup_failures": [
            {
                "harness": "SERVICE",
                "context": "PROOF",
                "resource_kind": "container",
                "cause_code": "UNPROVED_RESOURCE_PRESENT",
            },
            {
                "harness": "CONTROL",
                "context": "PRESENCE",
                "resource_kind": "network",
                "cause_code": "COMMAND_NONZERO",
            },
        ],
    }
    body.update(overrides)
    return body


def test_reporter_retains_r14_aggregate_and_classifies_proof_refusal_unknown(
    tmp_path, capsys,
):
    evidence = _protocol_dir(tmp_path, "r14-agg-evidence")
    diagnostics_dir = _protocol_dir(tmp_path, "r14-agg-diagnostics")
    junit = tmp_path / "r14-agg-junit.xml"
    _write_junit(junit, [(NAME_ONE, "fail", 1.0)])
    aggregate = _r14_aggregate_body()
    _write_diagnostic(
        diagnostics_dir, NODE_ONE, "call",
        exception_type="OTHER_EXCEPTION",
        reason="raise TeardownError",
        teardown={
            "context": "PROOF",
            "resource_kind": "container",
            "cause_code": "UNPROVED_RESOURCE_PRESENT",
        },
        r14_aggregate=aggregate,
    )
    work = _protocol_dir(tmp_path, "r14-agg-work")
    classification = work / "classification.json"
    assert report.main([
        "--diagnostics", str(diagnostics_dir),
        "--classification", str(classification),
        str(evidence), str(junit), "1", NODE_ONE,
    ]) == 1
    receipt = json.loads((evidence / "case-01.json").read_text(encoding="utf-8"))
    assert receipt["diagnostic"]["r14_aggregate"] == aggregate
    assert receipt["diagnostic"]["teardown"] == {
        "context": "PROOF",
        "resource_kind": "container",
        "cause_code": "UNPROVED_RESOURCE_PRESENT",
    }
    assert json.loads(classification.read_text(encoding="utf-8")) == {
        "version": 1,
        "outcome": "UNKNOWN",
        "reason_code": "GATE_RESULT_UNCLASSIFIED",
    }
    captured = capsys.readouterr().out
    assert (
        "r14_aggregate=preceding=SERVICE_SETUP/PREREQUISITE/"
        "FIXTURE_PROVIDER_UNAVAILABLE,"
        "cleanup=SERVICE:PROOF/container/UNPROVED_RESOURCE_PRESENT,"
        "CONTROL:PRESENCE/network/COMMAND_NONZERO"
    ) in captured


@pytest.mark.parametrize("aggregate", [
    {**_r14_aggregate_body(), "extra": "secret-extra"},
    {"preceding": _r14_aggregate_body()["preceding"]},
    {"cleanup_failures": []},
    "secret-aggregate-string",
    _r14_aggregate_body(preceding="secret-preceding"),
    _r14_aggregate_body(preceding={
        "stage": "SERVICE_SETUP", "failure_kind": "PREREQUISITE",
        "code": "FIXTURE_PROVIDER_UNAVAILABLE", "extra": "secret",
    }),
    _r14_aggregate_body(preceding={
        "stage": "SERVICE_SETUP", "failure_kind": "PREREQUISITE",
    }),
    _r14_aggregate_body(preceding={
        "stage": "SECRET_STAGE", "failure_kind": "PREREQUISITE",
        "code": "FIXTURE_PROVIDER_UNAVAILABLE",
    }),
    _r14_aggregate_body(preceding={
        "stage": "SERVICE_SETUP", "failure_kind": "SECRET_KIND",
        "code": "FIXTURE_PROVIDER_UNAVAILABLE",
    }),
    _r14_aggregate_body(preceding={
        "stage": "SERVICE_SETUP", "failure_kind": "PREREQUISITE",
        "code": "SECRET_CODE",
    }),
    _r14_aggregate_body(cleanup_failures="secret-cleanup"),
    _r14_aggregate_body(cleanup_failures=[
        {
            "harness": "SERVICE", "context": "PROOF",
            "resource_kind": "container",
            "cause_code": "UNPROVED_RESOURCE_PRESENT",
        },
    ] * 3),
    _r14_aggregate_body(cleanup_failures=[
        {
            "harness": "CONTROL", "context": "PROOF",
            "resource_kind": "container",
            "cause_code": "UNPROVED_RESOURCE_PRESENT",
        },
        {
            "harness": "SERVICE", "context": "PROOF",
            "resource_kind": "container",
            "cause_code": "UNPROVED_RESOURCE_PRESENT",
        },
    ]),
    _r14_aggregate_body(cleanup_failures=[
        {
            "harness": "SERVICE", "context": "PROOF",
            "resource_kind": "container",
            "cause_code": "UNPROVED_RESOURCE_PRESENT",
        },
        {
            "harness": "SERVICE", "context": "PRESENCE",
            "resource_kind": "network",
            "cause_code": "COMMAND_NONZERO",
        },
    ]),
    _r14_aggregate_body(cleanup_failures=[
        "secret-cleanup-entry",
    ]),
    _r14_aggregate_body(cleanup_failures=[{
        "harness": "SECRET_HARNESS", "context": "PROOF",
        "resource_kind": "container",
        "cause_code": "UNPROVED_RESOURCE_PRESENT",
    }]),
    _r14_aggregate_body(cleanup_failures=[{
        "harness": "SERVICE", "context": "SECRET_CONTEXT",
        "resource_kind": "container",
        "cause_code": "UNPROVED_RESOURCE_PRESENT",
    }]),
    _r14_aggregate_body(cleanup_failures=[{
        "harness": "SERVICE", "context": "PROOF",
        "resource_kind": "secret-kind",
        "cause_code": "UNPROVED_RESOURCE_PRESENT",
    }]),
    _r14_aggregate_body(cleanup_failures=[{
        "harness": "SERVICE", "context": "PROOF",
        "resource_kind": "container",
        "cause_code": "SECRET_CAUSE",
    }]),
    _r14_aggregate_body(cleanup_failures=[{
        "harness": "SERVICE", "context": "PROOF",
        "resource_kind": "container",
        "cause_code": "UNPROVED_RESOURCE_PRESENT",
        "extra": "secret-extra",
    }]),
])
def test_reporter_rejects_malformed_r14_aggregate(tmp_path, aggregate):
    diagnostics_dir = _protocol_dir(
        tmp_path, f"r14-agg-invalid-{abs(hash(repr(aggregate))) % 100000}",
    )
    body = _diagnostic_body(NODE_ONE, "call", r14_aggregate=aggregate)
    _write_body(diagnostics_dir, "r14.json", body)
    with pytest.raises(report.ReportError):
        report.read_diagnostics(diagnostics_dir, (NODE_ONE,))


def test_diagnostics_plugin_normalizes_and_redacts_r14_aggregate(tmp_path):
    secret = "secret-r14-aggregate-plugin-sentinel"
    valid_aggregate = _r14_aggregate_body()
    reversed_aggregate = _r14_aggregate_body(cleanup_failures=list(
        reversed(_r14_aggregate_body()["cleanup_failures"]),
    ))
    source = (
        "def test_aggregate_valid():\n"
        f"    print({secret!r})\n"
        f"    error = AssertionError({secret!r})\n"
        f"    error.r14_failure_aggregate = {valid_aggregate!r}\n"
        "    raise error\n"
        "\n"
        "def test_aggregate_hostile():\n"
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
        "\n"
        "def test_aggregate_wrong_shape():\n"
        f"    error = AssertionError({secret!r})\n"
        f"    error.r14_failure_aggregate = [{secret!r}]\n"
        "    raise error\n"
        "\n"
        "def test_aggregate_reordered():\n"
        f"    error = AssertionError({secret!r})\n"
        f"    error.r14_failure_aggregate = {reversed_aggregate!r}\n"
        "    raise error\n"
    )
    required = [
        "test_aggregate_valid", "test_aggregate_hostile",
        "test_aggregate_wrong_shape", "test_aggregate_reordered",
    ]
    result, junit, diagnostics_dir = _run_plugin(tmp_path, source, required)
    assert result.returncode != 0
    records = {
        name: json.loads(
            (diagnostics_dir / f"{name}.call.json").read_text(encoding="utf-8"),
        )
        for name in required
    }
    assert records["test_aggregate_valid"]["r14_aggregate"] == valid_aggregate
    assert records["test_aggregate_hostile"]["r14_aggregate"] == {
        "preceding": {
            "stage": "UNKNOWN", "failure_kind": "UNKNOWN",
            "code": "UNRESOLVED",
        },
        "cleanup_failures": [{
            "harness": "UNKNOWN", "context": "UNKNOWN",
            "resource_kind": "UNKNOWN", "cause_code": "UNRESOLVED",
        }],
    }
    assert records["test_aggregate_wrong_shape"]["r14_aggregate"] == {
        "preceding": {
            "stage": "UNKNOWN", "failure_kind": "UNKNOWN", "code": None,
        },
        "cleanup_failures": [],
    }
    assert records["test_aggregate_reordered"]["r14_aggregate"] == (
        valid_aggregate
    )
    retained = (
        json.dumps(records)
        + result.stdout
        + result.stderr
        + junit.read_text(encoding="utf-8")
    )
    assert secret not in retained
    assert "r14_aggregate=preceding=SERVICE_SETUP/PREREQUISITE" in result.stdout
    assert "r14_aggregate=preceding=UNKNOWN/UNKNOWN/UNRESOLVED" in result.stdout

    evidence = _protocol_dir(tmp_path, "r14-agg-plugin-evidence")
    work = _protocol_dir(tmp_path, "r14-agg-plugin-work")
    classification = work / "classification.json"
    nodes = [f"test_gate_case.py::{name}" for name in required]
    assert report.main([
        "--diagnostics", str(diagnostics_dir),
        "--classification", str(classification),
        str(evidence), str(junit), str(result.returncode), *nodes,
    ]) != 0
    receipt = json.loads((evidence / "case-01.json").read_text(encoding="utf-8"))
    assert receipt["diagnostic"]["r14_aggregate"] == valid_aggregate
    assert json.loads(classification.read_text(encoding="utf-8")) == {
        "version": 1,
        "outcome": "UNKNOWN",
        "reason_code": "GATE_RESULT_UNCLASSIFIED",
    }
    report_retained = "\n".join(
        path.read_text(encoding="utf-8") for path in evidence.iterdir()
    )
    assert secret not in report_retained


def _aggregate_diagnostic(
    *, teardown: report.TeardownDiagnostic | None = None,
    aggregate: dict[str, object] | None = None,
    exception_type: str = "AssertionError",
    error_code: str | None = None,
) -> report.Diagnostic:
    return report.Diagnostic(
        node_id=NODE_TWO, case_id=NAME_TWO, phase="call",
        exception_type=exception_type,
        reason="raise TeardownError",
        location="repository", file=SOURCE_FILE, line=10,
        frames=((SOURCE_FILE, 10),), fixture_phase=None,
        error_code=error_code, teardown=teardown,
        r14_aggregate=aggregate,
    )


@pytest.mark.parametrize(("cause_code", "outcome", "reason_code"), [
    ("UNPROVED_RESOURCE_PRESENT", "UNKNOWN", "GATE_RESULT_UNCLASSIFIED"),
    ("COMMAND_LAUNCH", "ENVIRONMENT_FAILURE", "GATE_PROCESS_FAILURE"),
    ("COMMAND_TIMEOUT", "ENVIRONMENT_FAILURE", "GATE_TIMEOUT"),
    ("COMMAND_SIGNALED", "ENVIRONMENT_FAILURE", "GATE_SIGNALED"),
    ("COMMAND_NONZERO", "UNKNOWN", "GATE_RESULT_UNCLASSIFIED"),
    ("UNRESOLVED", "UNKNOWN", "GATE_RESULT_UNCLASSIFIED"),
])
def test_classification_maps_r14_aggregate_cleanup_causes(
    cause_code, outcome, reason_code,
):
    aggregate = _r14_aggregate_body(
        preceding={
            "stage": "INJECTED_FAILURE",
            "failure_kind": "ASSERTION",
            "code": "FIXTURE_PROVIDER_UNAVAILABLE",
        },
        cleanup_failures=[{
            "harness": "SERVICE",
            "context": "PROOF",
            "resource_kind": "container",
            "cause_code": cause_code,
        }],
    )
    diagnostic = _aggregate_diagnostic(
        teardown=report.TeardownDiagnostic(
            "PROOF", "container", "UNPROVED_RESOURCE_PRESENT",
        ) if cause_code == "UNPROVED_RESOURCE_PRESENT" else None,
        aggregate=aggregate,
    )
    receipts = [
        report.CaseReceipt(NAME_ONE, "pass", 1.0),
        report.CaseReceipt(NAME_TWO, "fail", 1.0, diagnostic),
    ]
    assert report.classify_gate(receipts, 1) == report.GateClassification(
        outcome, reason_code,
    )


@pytest.mark.parametrize(("cause_code", "outcome", "reason_code"), [
    ("UNPROVED_RESOURCE_PRESENT", "UNKNOWN", "GATE_RESULT_UNCLASSIFIED"),
    ("COMMAND_LAUNCH", "ENVIRONMENT_FAILURE", "GATE_PROCESS_FAILURE"),
    ("COMMAND_TIMEOUT", "ENVIRONMENT_FAILURE", "GATE_TIMEOUT"),
    ("COMMAND_SIGNALED", "ENVIRONMENT_FAILURE", "GATE_SIGNALED"),
    ("COMMAND_NONZERO", "UNKNOWN", "GATE_RESULT_UNCLASSIFIED"),
])
def test_classification_maps_primary_proof_refusal_without_preceding_leak(
    cause_code, outcome, reason_code,
):
    aggregate = _r14_aggregate_body(
        preceding={
            "stage": "BASELINE",
            "failure_kind": "PREREQUISITE",
            "code": "FIXTURE_PROVIDER_UNAVAILABLE",
        },
        cleanup_failures=[{
            "harness": "CONTROL",
            "context": "PROOF",
            "resource_kind": "container",
            "cause_code": cause_code,
        }],
    )
    diagnostic = _aggregate_diagnostic(
        teardown=report.TeardownDiagnostic(
            "PROOF", "container", cause_code,
        ),
        aggregate=aggregate,
        exception_type="OTHER_EXCEPTION",
    )
    receipts = [
        report.CaseReceipt(NAME_ONE, "pass", 1.0),
        report.CaseReceipt(NAME_TWO, "fail", 1.0, diagnostic),
    ]
    assert report.classify_gate(receipts, 1) == report.GateClassification(
        outcome, reason_code,
    )


def test_classification_keeps_body_classification_without_cleanup_failure():
    assertion = _aggregate_diagnostic(
        aggregate=_r14_aggregate_body(
            preceding={
                "stage": "INJECTED_FAILURE",
                "failure_kind": "ASSERTION",
                "code": None,
            },
            cleanup_failures=[],
        ),
    )
    receipts = [
        report.CaseReceipt(NAME_ONE, "pass", 1.0),
        report.CaseReceipt(NAME_TWO, "fail", 1.0, assertion),
    ]
    assert report.classify_gate(receipts, 1) == report.GateClassification(
        "TEST_FAILURE", "REQUIRED_CASE_ASSERTION_FAILED",
    )

    prerequisite = _aggregate_diagnostic(
        exception_type="OTHER_EXCEPTION",
        error_code="FIXTURE_PROVIDER_UNAVAILABLE",
        aggregate=_r14_aggregate_body(
            cleanup_failures=[],
        ),
    )
    receipts = [
        report.CaseReceipt(NAME_ONE, "pass", 1.0),
        report.CaseReceipt(NAME_TWO, "fail", 1.0, prerequisite),
    ]
    assert report.classify_gate(receipts, 1) == report.GateClassification(
        "ENVIRONMENT_FAILURE", "GATE_PREREQUISITE_FAILED",
    )


def test_classification_does_not_use_preceding_prerequisite_or_assertion():
    diagnostic = _aggregate_diagnostic(
        aggregate=_r14_aggregate_body(
            preceding={
                "stage": "BASELINE",
                "failure_kind": "PREREQUISITE",
                "code": "FIXTURE_PROVIDER_UNAVAILABLE",
            },
            cleanup_failures=[{
                "harness": "SERVICE",
                "context": "UNKNOWN",
                "resource_kind": "UNKNOWN",
                "cause_code": "UNRESOLVED",
            }],
        ),
    )
    receipts = [
        report.CaseReceipt(NAME_ONE, "pass", 1.0),
        report.CaseReceipt(NAME_TWO, "fail", 1.0, diagnostic),
    ]
    assert report.classify_gate(receipts, 1) == report.GateClassification(
        "UNKNOWN", "GATE_RESULT_UNCLASSIFIED",
    )


@pytest.mark.parametrize("code", [
    "R14_SETUP_NETWORK_CREATE",
    "R14_SETUP_UNKNOWN_POINT_COMMAND_TIMEOUT",
    "R14_SETUP_NETWORK_CREATE_secret",
    "r14_setup_network_create_command_timeout",
    "R14_SETUP_NETWORK_CREATE_COMMAND_TIMEOUT_EXTRA",
])
def test_reporter_rejects_unknown_r14_setup_code_variants(tmp_path, code):
    diagnostics_dir = _protocol_dir(tmp_path, "r14-setup-invalid")
    body = _diagnostic_body(
        NODE_ONE, "call",
        r14_aggregate=_r14_aggregate_body(
            preceding={
                "stage": "SERVICE_SETUP",
                "failure_kind": "TEARDOWN",
                "code": code,
            },
            cleanup_failures=[],
        ),
    )
    _write_body(diagnostics_dir, "r14.json", body)
    with pytest.raises(report.ReportError):
        report.read_diagnostics(diagnostics_dir, (NODE_ONE,))


def test_diagnostics_plugin_retains_setup_code_relative_source_and_classifies(
    tmp_path,
):
    secret = "secret-r14-setup-plugin-sentinel"
    aggregate = _r14_aggregate_body(
        preceding={
            "stage": "SERVICE_SETUP",
            "failure_kind": "TEARDOWN",
            "code": "R14_SETUP_CONTAINER_START_COMMAND_TIMEOUT",
        },
        cleanup_failures=[],
    )
    source = (
        "def test_setup_timeout():\n"
        f"    print({secret!r})\n"
        f"    error = AssertionError({secret!r})\n"
        f"    error.r14_failure_aggregate = {aggregate!r}\n"
        "    raise error\n"
    )
    required = ["test_setup_timeout"]
    result, junit, diagnostics_dir = _run_plugin(tmp_path, source, required)
    assert result.returncode != 0
    record = json.loads(
        (diagnostics_dir / "test_setup_timeout.call.json").read_text(
            encoding="utf-8",
        ),
    )
    assert record["r14_aggregate"] == aggregate
    assert record["location"] == "fallback"
    assert record["file"] == "test_gate_case.py"
    assert not record["file"].startswith("/")
    retained = (
        json.dumps(record)
        + result.stdout
        + result.stderr
        + junit.read_text(encoding="utf-8")
    )
    assert secret not in retained
    assert (
        "r14_aggregate=preceding=SERVICE_SETUP/TEARDOWN/"
        "R14_SETUP_CONTAINER_START_COMMAND_TIMEOUT,cleanup=NONE"
    ) in result.stdout

    evidence = _protocol_dir(tmp_path, "r14-setup-plugin-evidence")
    work = _protocol_dir(tmp_path, "r14-setup-plugin-work")
    classification = work / "classification.json"
    nodes = [f"test_gate_case.py::{name}" for name in required]
    assert report.main([
        "--diagnostics", str(diagnostics_dir),
        "--classification", str(classification),
        str(evidence), str(junit), str(result.returncode), *nodes,
    ]) != 0
    receipt = json.loads((evidence / "case-01.json").read_text(encoding="utf-8"))
    assert receipt["diagnostic"]["r14_aggregate"] == aggregate
    assert json.loads(classification.read_text(encoding="utf-8")) == {
        "version": 1,
        "outcome": "ENVIRONMENT_FAILURE",
        "reason_code": "GATE_TIMEOUT",
    }
    report_retained = "\n".join(
        path.read_text(encoding="utf-8") for path in evidence.iterdir()
    )
    assert secret not in report_retained


@pytest.mark.parametrize(("point", "cause", "outcome", "reason_code"), [
    ("NETWORK_CREATE", "COMMAND_LAUNCH", "ENVIRONMENT_FAILURE", "GATE_PROCESS_FAILURE"),
    ("CONTAINER_INSPECT", "COMMAND_TIMEOUT", "ENVIRONMENT_FAILURE", "GATE_TIMEOUT"),
    ("HEALTH", "COMMAND_SIGNALED", "ENVIRONMENT_FAILURE", "GATE_SIGNALED"),
    ("CONTAINER_NAME", "COMMAND_NONZERO", "UNKNOWN", "GATE_RESULT_UNCLASSIFIED"),
    ("CONTAINER_NAME", "IDENTITY_MISMATCH", "UNKNOWN", "GATE_RESULT_UNCLASSIFIED"),
    ("CREATE_ACK", "MALFORMED_OUTPUT", "UNKNOWN", "GATE_RESULT_UNCLASSIFIED"),
    ("CONTAINER_PROOF", "PROOF_UNAVAILABLE", "UNKNOWN", "GATE_RESULT_UNCLASSIFIED"),
    ("S3_READY", "UNRESOLVED", "UNKNOWN", "GATE_RESULT_UNCLASSIFIED"),
])
def test_classification_maps_tagged_setup_causes_conservatively(
    point, cause, outcome, reason_code,
):
    aggregate = _r14_aggregate_body(
        preceding={
            "stage": "SERVICE_SETUP",
            "failure_kind": "ASSERTION",
            "code": f"R14_SETUP_{point}_{cause}",
        },
        cleanup_failures=[],
    )
    diagnostic = _aggregate_diagnostic(
        aggregate=aggregate,
        exception_type="AssertionError",
    )
    receipts = [
        report.CaseReceipt(NAME_ONE, "pass", 1.0),
        report.CaseReceipt(NAME_TWO, "fail", 1.0, diagnostic),
    ]
    assert report.classify_gate(receipts, 1) == report.GateClassification(
        outcome, reason_code,
    )


def test_classification_cleanup_masks_preceding_setup_command_cause():
    masked_unknown = _r14_aggregate_body(
        preceding={
            "stage": "SERVICE_SETUP",
            "failure_kind": "TEARDOWN",
            "code": "R14_SETUP_CONTAINER_START_COMMAND_TIMEOUT",
        },
        cleanup_failures=[{
            "harness": "SERVICE",
            "context": "PROOF",
            "resource_kind": "container",
            "cause_code": "UNPROVED_RESOURCE_PRESENT",
        }],
    )
    diagnostic = _aggregate_diagnostic(
        teardown=report.TeardownDiagnostic(
            "PROOF", "container", "UNPROVED_RESOURCE_PRESENT",
        ),
        aggregate=masked_unknown,
        exception_type="OTHER_EXCEPTION",
    )
    receipts = [
        report.CaseReceipt(NAME_ONE, "pass", 1.0),
        report.CaseReceipt(NAME_TWO, "fail", 1.0, diagnostic),
    ]
    assert report.classify_gate(receipts, 1) == report.GateClassification(
        "UNKNOWN", "GATE_RESULT_UNCLASSIFIED",
    )

    cleanup_launch = _r14_aggregate_body(
        preceding={
            "stage": "SERVICE_SETUP",
            "failure_kind": "TEARDOWN",
            "code": "R14_SETUP_CONTAINER_START_COMMAND_TIMEOUT",
        },
        cleanup_failures=[{
            "harness": "SERVICE",
            "context": "COMMAND",
            "resource_kind": "container",
            "cause_code": "COMMAND_LAUNCH",
        }],
    )
    diagnostic = _aggregate_diagnostic(
        teardown=report.TeardownDiagnostic(
            "COMMAND", "container", "COMMAND_LAUNCH",
        ),
        aggregate=cleanup_launch,
        exception_type="OTHER_EXCEPTION",
    )
    receipts = [
        report.CaseReceipt(NAME_ONE, "pass", 1.0),
        report.CaseReceipt(NAME_TWO, "fail", 1.0, diagnostic),
    ]
    assert report.classify_gate(receipts, 1) == report.GateClassification(
        "ENVIRONMENT_FAILURE", "GATE_PROCESS_FAILURE",
    )
