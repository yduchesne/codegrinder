"""Host-only real-service qualification for the fixture-aware VERIFY seam.

These cases run only through ``scripts/qualify-fixtures-e2e.sh``. They use the
real manager, provider, rootless Podman/RustFS and independent SigV4 client.
The ordinary deterministic suite is covered by ``tests/test_fixture_verify.py``.
"""
from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import http.client
import io
import json
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

from codegrinder import check_artifacts, cli, engine, fixture_lifecycle, fixture_podman
from codegrinder.adapters.codex_coding import CodexCodingAdapter
from codegrinder.adapters.pi import PiAdapter, validate_pi_events
from codegrinder.coding_reports import CodingReportError, verified_report
from codegrinder.coding_settings import BackoffSettings, CodingSettings
from codegrinder.fixture_coding import FixtureRuntime, select_trusted_base
from codegrinder.fixture_compose import RestrictedComposeCompiler, TrustedBindingAllocator
from codegrinder.fixture_external import ExternalFixtureProvider
from codegrinder.fixture_lifecycle import (
    FixtureLifecycleError,
    FixtureManager,
    FixturePhase,
    FixtureRegistry,
    FixtureStore,
)
from codegrinder.fixture_workflow import validate_cleaned_operation
from codegrinder.fixture_podman import PodmanComposeFixtureProvider, PodmanResult, SubprocessPodmanRunner
from codegrinder.fixture_spec import parse_fixture_specs
from codegrinder.fixture_standalone import (
    PURPOSE_CHECK,
    PURPOSE_START,
    StandaloneFixtureController,
    StandaloneStore,
    render_status,
    standalone_state_directory,
)
from codegrinder.fixture_verify import PENDING_KEY
from codegrinder.interfaces import PreflightTask
from codegrinder.recovery import process_status
from codegrinder.recovery_runner import RecoveryCoordinator

from fixture_owned_coding_cli import (
    CHILD_RECEIPT_ENV,
    CODING_ORDINAL_ENV,
    CODING_PHASE_ENV,
    FIXTURE_SPECS_ENV,
    PROBE_RECEIPT_ENV,
    write_owned_coding_cli,
)
from fixture_native_agent_task import (
    FIXTURE_SPECS as NATIVE_AGENT_SPECS,
    HELPER_FAILURE_CODES,
    HELPER_FAILURE_IDS,
    MAX_FAILURE_IDS,
    MAX_NS_PID_LEVELS,
    MAX_WITNESS_PARENT_EDGES,
    MAX_WITNESS_PROCESSES,
    MAX_WITNESS_THREADS,
    S3_TRANSPORT_FAILURE_CODE,
    AgentTaskError,
    HelperFrameError,
    HostWitness,
    _decode_cmdline,
    _proc_cmdline_raw,
    _proc_cwd,
    _proc_exe,
    _proc_namespace,
    _proc_nspid,
    _proc_stat,
    _write_receipt_exclusive,
    parse_helper_frame,
    read_native_receipt,
    receipt_path as native_agent_receipt_path,
    resolve_installed_pi_witness,
    validate_native_agent_receipt,
)
from fixture_podman_support import GitRepo, make_repo, spec_for
from fixture_runtime_support import (
    FaultRunner,
    HarnessRustFS,
    IndependentS3,
    _real_ports,
    _recheck,
    assert_crash_child_reached_hook,
    assert_runtime,
    capture_provider_proofs,
    cleanup_proved,
    create_test_resource,
    exists,
    external_spec,
    free_port,
    image_identity,
    new_child_diagnostic_path,
    podman,
    run_crash_child,
    scratch_path,
    unique_ports,
    unique_suffix,
)
from fixture_e2e_schema import (
    FIXTURE_ERROR_CODES,
    PUBLIC_CHECK_REASONS,
    PUBLIC_INVOCATION_UNAVAILABLE,
    WORKFLOW_STOP_CODES,
    normalize_workflow_observation,
    parse_workflow_stop_code,
    validate_native_command_shape,
    validate_public_check_observation,
    validate_public_invocation,
    validate_public_workflow_failure,
    workflow_attempt_id_valid,
)
from fixture_public_invocation_observer import (
    PublicInvocationObserver,
    combine_parent_child_invocation,
    public_state_summary,
)
from fixture_child_diagnostics import (
    ChildDiagnosticError,
    read_child_diagnostic,
)
from test_fixture_verify import (
    _begin,
    _finish,
    _orchestrator,
    _patch_scope,
    _verify,
)

pytestmark = pytest.mark.fixture_verify_e2e

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "qualify-fixtures-e2e.sh"
REQUIRED_CASES = (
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


_WORKFLOW_CHILD_EXIT_ATTRIBUTE = "workflow_child_exit_code"
_WORKFLOW_OBSERVATION_ATTRIBUTE = "workflow_observation"
_WORKFLOW_ATTEMPT_ID_ATTRIBUTE = "workflow_attempt_id"
_CHILD_DIAGNOSTIC_PATH_ATTRIBUTE = "child_diagnostic_path"
_CHILD_DIAGNOSTIC_SNAPSHOT_ATTRIBUTE = "child_diagnostic_snapshot"
_PUBLIC_INVOCATION_ATTRIBUTE = "public_invocation"
_PUBLIC_INVOCATION_SNAPSHOT_ATTRIBUTE = "public_invocation_snapshot"


def _attach_public_invocation(error: BaseException, value: object) -> None:
    normalized = validate_public_invocation(value)
    if normalized is None:
        normalized = dict(PUBLIC_INVOCATION_UNAVAILABLE)
    setattr(error, _PUBLIC_INVOCATION_ATTRIBUTE, normalized)
    setattr(error, _PUBLIC_INVOCATION_SNAPSHOT_ATTRIBUTE, dict(normalized))


def _workflow_child_exit_error(
    code: object, diagnostic_path: Path | None = None,
) -> AssertionError:
    """Build a safe H14 assertion carrying only a bounded child return code."""
    error = AssertionError("workflow child returned an unexpected exit status")
    if type(code) is int and -255 <= code <= 255:
        setattr(error, _WORKFLOW_CHILD_EXIT_ATTRIBUTE, code)
    if isinstance(diagnostic_path, Path):
        setattr(error, _CHILD_DIAGNOSTIC_PATH_ATTRIBUTE, str(diagnostic_path))
    return error


def _require_public_workflow_interrupt(
    code: object, diagnostic_path: Path | None = None, *,
    expected_attempt_id: str | None = None,
    plan_state_dir: Path | None = None,
    plan_baseline: dict[str, object] | None = None,
) -> None:
    """Require the exact public CLI interrupt return with safe child evidence."""
    if type(code) is not int or code != 130:
        error = _workflow_child_exit_error(code, diagnostic_path)
        if plan_state_dir is not None or plan_baseline is not None:
            if isinstance(plan_state_dir, Path):
                failure = _public_plan_stop_failure_observation(
                    plan_state_dir, "P1", plan_baseline, code,
                    diagnostic_path,
                )
            else:
                failure = {
                    "correlation_status": "INVALID",
                    "workflow_stage": None,
                    "attempt_id": None,
                    "stop_code": None,
                    "step_stage": None,
                    "step_verdict": None,
                }
            setattr(error, _PUBLIC_FAILURE_ATTRIBUTE, failure)
        raise error
    if expected_attempt_id is None:
        return
    if not workflow_attempt_id_valid(expected_attempt_id):
        raise _workflow_child_exit_error(code, diagnostic_path)
    if not isinstance(diagnostic_path, Path):
        raise _workflow_child_exit_error(code, diagnostic_path)
    try:
        diagnostic = read_child_diagnostic(
            diagnostic_path, expected_exit_code=130,
        )
    except ChildDiagnosticError:
        raise _workflow_child_exit_error(code, diagnostic_path) from None
    if (
        diagnostic.status != "AVAILABLE"
        or diagnostic.record_type != "return"
        or diagnostic.attempt_id != expected_attempt_id
    ):
        raise _workflow_child_exit_error(code, diagnostic_path)


def _assert_no_check_metadata(verify_dir: Path) -> None:
    """Reject check metadata for an interrupted, unadmitted VERIFY attempt."""
    matches = sorted(verify_dir.glob("check-*.json"))
    assert not matches, "interrupted VERIFY attempt retained check metadata"


def _external_runtime(case: Path, repo, provider, ambient) -> FixtureRuntime:
    registry = FixtureRegistry({"external": provider}, v2_only={"external"})
    manager = FixtureManager(state_dir=case / "state", registry=registry)
    return FixtureRuntime(
        manager=manager,
        attestor=RestrictedComposeCompiler(),
        allocator=TrustedBindingAllocator(lambda variables: unique_ports(len(variables))),
        source_selector=lambda _repo, _base: repo.selection(),
        ambient=lambda: dict(ambient),
        marker_factory=lambda: "fixture-verify-e2e-marker",
    )


def _owned_runtime(case: Path, repo, provider) -> FixtureRuntime:
    registry = FixtureRegistry({"podman-compose": provider}, v2_only={"podman-compose"})
    manager = FixtureManager(state_dir=case / "state", registry=registry)
    return FixtureRuntime(
        manager=manager,
        attestor=RestrictedComposeCompiler(),
        allocator=TrustedBindingAllocator(lambda variables: unique_ports(len(variables))),
        source_selector=lambda _repo, _base: repo.selection(),
        ambient=lambda: dict(os.environ),
        marker_factory=lambda: "fixture-verify-e2e-marker",
    )


def _s3_script(path: Path, prefix: str, *, result: Path | None = None,
               start_marker: Path | None = None,
               wait_for: Path | None = None,
               sequence: Path | None = None, label: str = "",
               bucket_observation: Path | None = None) -> Path:
    """Write a stable create-bucket check source with separate observation files."""
    tests_dir = ROOT / "tests"
    lines = [
        "import os, pathlib, sys, time",
    ]
    if start_marker is not None:
        lines.append(f"pathlib.Path({str(start_marker)!r}).write_text('started')")
    lines.extend([
        f"sys.path.insert(0, {str(tests_dir)!r})",
        "from fixture_runtime_support import IndependentS3",
        f"prefix = {prefix!r}",
        "endpoint = os.environ[prefix + 'ENDPOINT']",
        "region = os.environ[prefix + 'REGION']",
        "access = os.environ[prefix + 'ACCESS_KEY']",
        "secret = os.environ[prefix + 'SECRET_KEY']",
        "bucket = os.environ[prefix + 'BUCKET']",
        "client = IndependentS3(endpoint, region, access, secret)",
        "status = client.create_bucket(bucket)",
    ])
    if bucket_observation is not None:
        lines.extend([
            "if status in (200, 204):",
            f"    pathlib.Path({str(bucket_observation)!r}).write_text(bucket)",
        ])
    if result is not None:
        lines.append(f"pathlib.Path({str(result)!r}).write_text(str(status))")
    if sequence is not None and label:
        lines.extend([
            f"with open({str(sequence)!r}, 'a', encoding='utf-8') as handle:",
            f"    handle.write({label!r})",
        ])
    if wait_for is not None:
        lines.extend([
            f"while not pathlib.Path({str(wait_for)!r}).exists():",
            "    time.sleep(0.05)",
        ])
    path.write_text("\n".join(lines) + "\n")
    return path


def _s3_head_script(path: Path, prefix: str, *, result: Path | None = None,
                    start_marker: Path | None = None,
                    sequence: Path | None = None, label: str = "",
                    bucket_observation: Path | None = None,
                    create_first: bool = False) -> Path:
    """Write a stable head-bucket check source with separate observation files."""
    tests_dir = ROOT / "tests"
    lines = [
        "import os, pathlib, sys",
    ]
    if start_marker is not None:
        lines.append(f"pathlib.Path({str(start_marker)!r}).write_text('started')")
    lines.extend([
        f"sys.path.insert(0, {str(tests_dir)!r})",
        "from fixture_runtime_support import IndependentS3",
        f"prefix = {prefix!r}",
        "bucket = os.environ[prefix + 'BUCKET']",
        "client = IndependentS3(",
        "    os.environ[prefix + 'ENDPOINT'], os.environ[prefix + 'REGION'],",
        "    os.environ[prefix + 'ACCESS_KEY'], os.environ[prefix + 'SECRET_KEY'],",
        ")",
    ])
    if create_first:
        lines.extend([
            "create_status = client.create_bucket(bucket)",
            "if create_status not in (200, 204):",
            "    raise SystemExit(23)",
        ])
    lines.append("status = client.head_bucket(bucket)")
    if bucket_observation is not None:
        lines.extend([
            "if status == 200:",
            f"    pathlib.Path({str(bucket_observation)!r}).write_text(bucket)",
        ])
    if result is not None:
        lines.append(f"pathlib.Path({str(result)!r}).write_text(str(status))")
    if sequence is not None and label:
        lines.extend([
            f"with open({str(sequence)!r}, 'a', encoding='utf-8') as handle:",
            f"    handle.write({label!r})",
        ])
    lines.extend([
        "if status != 200:",
        "    raise SystemExit(23)",
    ])
    path.write_text("\n".join(lines) + "\n")
    return path


def _s3_record_script(path: Path, prefix: str, records: Path) -> Path:
    """Stable create-bucket check that appends one observation per invocation."""
    tests_dir = ROOT / "tests"
    path.write_text("\n".join([
        "import json, os, pathlib, sys",
        f"sys.path.insert(0, {str(tests_dir)!r})",
        "from fixture_runtime_support import IndependentS3",
        f"prefix = {prefix!r}",
        "client = IndependentS3(",
        "    os.environ[prefix + 'ENDPOINT'], os.environ[prefix + 'REGION'],",
        "    os.environ[prefix + 'ACCESS_KEY'], os.environ[prefix + 'SECRET_KEY'],",
        ")",
        "bucket = os.environ[prefix + 'BUCKET']",
        "status = client.create_bucket(bucket)",
        f"with open({str(records)!r}, 'a', encoding='utf-8') as handle:",
        "    handle.write(json.dumps({'bucket': bucket, 'status': status}, sort_keys=True) + '\\n')",
        "if status not in (200, 204):",
        "    raise SystemExit(23)",
    ]) + "\n")
    return path


def _s3_negative_then_pass_script(
    path: Path,
    prefix: str,
    *,
    counter: Path,
    records: Path,
    failure_stderr: str,
) -> Path:
    """Run a signed S3 request before a deliberate first-invocation failure."""
    tests_dir = ROOT / "tests"
    path.write_text("\n".join([
        "import json, os, pathlib, sys",
        f"sys.path.insert(0, {str(tests_dir)!r})",
        "from fixture_runtime_support import IndependentS3",
        f"prefix = {prefix!r}",
        f"counter = pathlib.Path({str(counter)!r})",
        f"records = pathlib.Path({str(records)!r})",
        "first = not counter.exists()",
        "ordinal = 1 if first else 2",
        "client = IndependentS3(",
        "    os.environ[prefix + 'ENDPOINT'], os.environ[prefix + 'REGION'],",
        "    os.environ[prefix + 'ACCESS_KEY'], os.environ[prefix + 'SECRET_KEY'],",
        ")",
        "bucket = os.environ[prefix + 'BUCKET']",
        "status = client.create_bucket(bucket)",
        "with open(records, 'a', encoding='utf-8') as handle:",
        "    handle.write(json.dumps({",
        "        'attempt': ordinal, 'bucket': bucket, 'status': status,",
        "    }, sort_keys=True) + '\\n')",
        "if status not in (200, 204):",
        "    raise SystemExit(23)",
        "counter.write_text('1' if first else '12')",
        "if first:",
        f"    sys.stderr.write({failure_stderr!r})",
        "    sys.exit(1)",
        "print('verified')",
    ]) + "\n")
    return path


def _marker_script(path: Path, start: Path, result: Path) -> Path:
    """Real fixture-aware check that proves it started before cleanup fails."""
    path.write_text("\n".join([
        "import os, pathlib",
        f"pathlib.Path({str(start)!r}).write_text('started')",
        "assert os.environ.get('RUSTFS_BUCKET', '').startswith('cg-')",
        f"pathlib.Path({str(result)!r}).write_text('passed')",
    ]) + "\n")
    return path


def _s3_hold_script(
    path: Path, prefix: str, *, marker: Path, records: Path,
) -> Path:
    """Signed S3 request, one-shot private marker and a waiting check."""
    tests_dir = ROOT / "tests"
    path.write_text("\n".join([
        "import json, os, pathlib, sys, time",
        f"sys.path.insert(0, {str(tests_dir)!r})",
        "from fixture_runtime_support import IndependentS3",
        f"prefix = {prefix!r}",
        "client = IndependentS3(",
        "    os.environ[prefix + 'ENDPOINT'], os.environ[prefix + 'REGION'],",
        "    os.environ[prefix + 'ACCESS_KEY'], os.environ[prefix + 'SECRET_KEY'],",
        ")",
        "bucket = os.environ[prefix + 'BUCKET']",
        "status = client.create_bucket(bucket)",
        f"records = pathlib.Path({str(records)!r})",
        "with open(records, 'a', encoding='utf-8') as handle:",
        "    handle.write(json.dumps({'bucket': bucket, 'status': status}, sort_keys=True) + '\\n')",
        "if status not in (200, 204):",
        "    raise SystemExit(23)",
        f"marker_path = pathlib.Path({str(marker)!r})",
        "descriptor = os.open(marker_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)",
        "try:",
        "    os.write(descriptor, b'started')",
        "finally:",
        "    os.close(descriptor)",
        "while True:",
        "    time.sleep(0.2)",
    ]) + "\n")
    return path


def _health(endpoint: str) -> int:
    host_port, _, _path = endpoint.removeprefix("http://").partition("/")
    host, port = host_port.split(":")
    connection = http.client.HTTPConnection(host, int(port), timeout=5)
    try:
        connection.request("GET", "/health")
        response = connection.getresponse()
        response.read()
        return response.status
    finally:
        connection.close()


def _wait(path: Path, timeout: float = 180.0) -> None:
    deadline = time.monotonic() + timeout
    while not path.exists():
        if time.monotonic() >= deadline:
            raise AssertionError(f"timed out waiting for {path}")
        time.sleep(0.05)


def _wait_for_worker_marker(
    path: Path, thread: threading.Thread, errors: list[BaseException],
    timeout: float = 180.0,
) -> None:
    """Wait for a real check marker but surface a failed worker promptly."""
    deadline = time.monotonic() + timeout
    while not path.exists():
        if errors:
            raise errors[0]
        if not thread.is_alive():
            if path.exists():
                break
            raise AssertionError(f"worker stopped before creating {path.name}")
        if time.monotonic() >= deadline:
            raise AssertionError(f"timed out waiting for {path}")
        time.sleep(0.05)
    if errors:
        raise errors[0]


def _operation(state: Path, operation_id: str) -> tuple[dict, dict]:
    store = FixtureStore(state)
    operation = store.read_operation(operation_id)
    assert operation is not None
    instance_id = operation["instance_ids"][0]
    record = store.read_instance(instance_id)
    assert record is not None
    return operation, record


def _log_text(state: Path) -> str:
    return "\n".join(
        path.read_text(encoding="utf-8")
        for path in sorted((state / "logs").rglob("*.log"))
    )


def _assert_admission_blocked(orchestrator, case: Path, attempt_id: str, code: str) -> dict:
    entry = orchestrator.entry("P1")
    execution = entry["execution"]
    assert execution["launch_state"] == "NOT_STARTED"
    assert execution["process"] is None
    assert execution["fixture_verify_failure"]["code"] == code
    assert not any(
        item.get("verdict") == "CHECKS_PASSED" for item in entry.get("step_results", [])
    )
    assert all(item.get("to") != "PUBLISH" for item in entry.get("history", []))
    verify_dir = case / "state" / "artifacts" / "P1" / f"verify-{attempt_id}"
    assert not list(verify_dir.glob("check-*.json"))
    log_text = _log_text(case / "state")
    assert "CHECK_START" not in log_text
    assert "CHECK_FINISH" not in log_text
    return execution


def _owned_client(manager: FixtureManager, record: dict) -> IndependentS3:
    context = manager._context(record, record["context"]["timeout_seconds"])
    credentials = fixture_podman._read_credentials(context)
    port = next(
        entry for entry in record["binding"]["ports"] if entry["container_port"] == 9000
    )
    endpoint = f"http://{port['host_ip']}:{port['host_port']}"
    return IndependentS3(
        endpoint, "us-east-1", credentials.access_key, credentials.secret_key,
    )


_OWNED_INSTANCE_ID = re.compile(r"[0-9a-f]{32}")


def _owned_bucket_identity(record: dict) -> str:
    """Return the derived owned bucket for one valid owned record."""
    assert record["provider"] == "podman-compose"
    assert record["namespace"] is None
    instance_id = record["instance_id"]
    assert isinstance(instance_id, str) and _OWNED_INSTANCE_ID.fullmatch(instance_id)
    return "cg-" + instance_id


def _assert_owned_bucket_binding(
    record: dict,
    observed_bucket: str,
    *,
    prior_record: dict | None = None,
) -> None:
    """Check an actual child bucket observation against owned identity."""
    expected_bucket = _owned_bucket_identity(record)
    if observed_bucket != expected_bucket:
        raise AssertionError(
            "owned bucket mismatch: "
            f"observed={observed_bucket!r} expected={expected_bucket!r}"
        )
    if prior_record is not None:
        prior_bucket = _owned_bucket_identity(prior_record)
        assert prior_record["instance_id"] != record["instance_id"]
        assert prior_bucket != expected_bucket


def _owned_endpoint(record: dict) -> str:
    entries = [
        entry for entry in record["binding"]["ports"]
        if entry["container_port"] == 9000
    ]
    assert len(entries) == 1
    entry = entries[0]
    assert entry["host_ip"] == "127.0.0.1"
    return f"http://{entry['host_ip']}:{entry['host_port']}"


def _owned_binding_names(record: dict) -> dict[str, str]:
    binding = record["binding"]
    names = {
        "container": binding["container_name"],
        "network": binding["network_name"],
        "volume": binding["volume_name"],
    }
    assert all(isinstance(name, str) and name for name in names.values())
    return names


def _owned_port_values(record: dict) -> list[tuple[str, int, int]]:
    ports = record["binding"]["ports"]
    assert isinstance(ports, list) and ports
    values: list[tuple[str, int, int]] = []
    for entry in ports:
        assert isinstance(entry, dict)
        assert entry.get("host_ip") == "127.0.0.1"
        assert entry.get("protocol") == "tcp"
        variable = entry.get("variable")
        host_port = entry.get("host_port")
        container_port = entry.get("container_port")
        assert isinstance(variable, str) and variable
        assert type(host_port) is int and 0 < host_port <= 65535
        assert type(container_port) is int and 0 < container_port <= 65535
        values.append((variable, host_port, container_port))
    return values


def _assert_owned_operation_records(
    operation: dict,
    records: list[dict],
    expected_fixtures: list[str],
    *,
    stage: str,
) -> None:
    assert operation["stage"] == stage
    assert operation["phase"] == FixturePhase.CLEANED.value
    assert operation["instance_ids"] == [record["instance_id"] for record in records]
    assert operation["workload"]["launched"] is True
    assert process_status(operation["workload"]["process"]) == "EXITED"
    cleaned_ids = operation["cleanup"]["cleaned_instance_ids"]
    assert len(cleaned_ids) == len(operation["instance_ids"])
    assert set(cleaned_ids) == set(operation["instance_ids"])
    assert operation["cleanup"]["retained_instance_ids"] == []
    assert [record["fixture_id"] for record in records] == list(expected_fixtures)
    assert len(records) == len(expected_fixtures)
    instance_ids: list[str] = []
    all_names: list[str] = []
    all_host_ports: list[int] = []
    for record in records:
        assert record["provider"] == "podman-compose"
        assert record["namespace"] is None
        assert record["phase"] == FixturePhase.CLEANED.value
        instance_id = record["instance_id"]
        assert isinstance(instance_id, str) and instance_id
        instance_ids.append(instance_id)
        names = _owned_binding_names(record)
        assert names == {
            "container": f"cg-{instance_id}-rustfs",
            "network": f"cg-{instance_id}-net",
            "volume": f"cg-{instance_id}-rustfs-data",
        }
        all_names.extend(names.values())
        ports = _owned_port_values(record)
        all_host_ports.extend(host_port for _variable, host_port, _port in ports)
    assert len(set(instance_ids)) == len(instance_ids)
    assert len(set(all_names)) == len(all_names)
    assert len(set(all_host_ports)) == len(all_host_ports)


def _assert_public_owned_bucket_bindings(
    coding_records: list[dict],
    verify_records: list[dict],
    coding_buckets: list[str],
    verify_buckets: list[str],
) -> None:
    """Reusable owned CODE/VERIFY bucket, identity and binding oracle."""
    all_records = [*coding_records, *verify_records]
    assert all(isinstance(record, dict) for record in all_records)
    derived = [_owned_bucket_identity(record) for record in all_records]
    instance_ids = [record["instance_id"] for record in all_records]
    assert len(set(instance_ids)) == len(instance_ids)
    assert len(set(derived)) == len(derived)
    coding_ids = {record["instance_id"] for record in coding_records}
    verify_ids = {record["instance_id"] for record in verify_records}
    assert coding_ids.isdisjoint(verify_ids)
    assert len(coding_buckets) == len(coding_records)
    assert len(verify_buckets) == len(verify_records)
    assert all(
        isinstance(bucket, str) and bucket
        for bucket in [*coding_buckets, *verify_buckets]
    )
    assert len({*coding_buckets, *verify_buckets}) == len(all_records)
    for record, bucket in zip(coding_records, coding_buckets):
        _assert_owned_bucket_binding(record, bucket)
    for record, prior, bucket in zip(
        verify_records, coding_records, verify_buckets,
    ):
        _assert_owned_bucket_binding(record, bucket, prior_record=prior)


def _assert_public_owned_bucket_oracle_controls(
    coding_records: list[dict],
    verify_records: list[dict],
    coding_buckets: list[str],
    verify_buckets: list[str],
) -> None:
    """Synthetic negative controls: duplicate owned IDs and buckets must fail."""
    duplicate_id = dict(coding_records[1])
    duplicate_id["instance_id"] = coding_records[0]["instance_id"]
    duplicate_records = [coding_records[0], duplicate_id]
    with pytest.raises(AssertionError):
        _assert_public_owned_bucket_bindings(
            duplicate_records,
            [],
            ["cg-" + record["instance_id"] for record in duplicate_records],
            [],
        )
    with pytest.raises(AssertionError):
        _assert_public_owned_bucket_bindings(
            coding_records[:1],
            verify_records[:1],
            coding_buckets[:1],
            coding_buckets[:1],
        )
    with pytest.raises(AssertionError, match="owned bucket mismatch"):
        _assert_owned_bucket_binding(
            verify_records[0], verify_buckets[1] if len(verify_buckets) > 1 else coding_buckets[0],
        )


def _assert_owned_resources_absent(record: dict) -> None:
    names = _owned_binding_names(record)
    proofs = capture_provider_proofs(record)
    assert {proof.kind for proof in proofs} == {"container", "network", "volume"}
    assert {proof.kind: proof.name for proof in proofs} == names
    cleanup_proved(proofs)
    for proof in proofs:
        assert exists(proof.kind, proof.name) == 1, (
            f"{proof.kind} resource remains present: {proof.name}"
        )


def _capture_generated_secrets(provider, captured: list[str] | None = None) -> list[str]:
    target = captured if captured is not None else []
    original = provider.await_ready

    def await_ready(handle, context):
        connection = original(handle, context)
        for name, value in connection.environment.items():
            if name.endswith(("_ACCESS_KEY", "_SECRET_KEY")):
                assert isinstance(value, str) and value
                target.append(value)
        return connection

    provider.await_ready = await_ready
    return target


def _private_receipt_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.chmod(0o700)
    return path


def _read_jsonl_receipt(path: Path) -> list[dict]:
    return [
        json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _receipt_tree_text(directory: Path) -> str:
    return "\n".join(
        path.read_text(encoding="utf-8")
        for path in sorted(directory.rglob("*"))
        if path.is_file()
    )


def _assert_one_check_observation(marker: Path, records: Path) -> dict:
    assert marker.is_file(), "check invocation marker is missing"
    assert marker.stat().st_mode & 0o077 == 0
    observations = _read_jsonl_receipt(records)
    assert len(observations) == 1, (
        f"expected exactly one check invocation, observed {len(observations)}"
    )
    observation = observations[0]
    assert observation["status"] in (200, 204)
    assert isinstance(observation["bucket"], str) and observation["bucket"]
    return observation


def _assert_owned_child_receipt(
    receipt: dict,
    records: list[dict],
    *,
    phase: str,
    ordinal: int,
) -> None:
    assert receipt["phase"] == phase
    assert receipt["ordinal"] == ordinal
    assert receipt["completed"] is True
    assert type(receipt["pid"]) is int and receipt["pid"] > 0
    assert [item["fixture_id"] for item in receipt["fixtures"]] == [
        record["fixture_id"] for record in records
    ]
    observations = receipt["observations"]
    assert set(observations) == {
        "declared_exports_present",
        "declared_exports_nonempty",
        "probe_controls_absent",
        "artifact_directory_absent",
        "distinct_buckets",
        "credentials_absent_from_argv",
    }
    for key in ("declared_exports_present", "declared_exports_nonempty"):
        values = observations[key]
        assert isinstance(values, dict) and values
        assert all(type(value) is bool for value in values.values())
        assert all(values.values())
    for key in (
        "probe_controls_absent",
        "artifact_directory_absent",
        "distinct_buckets",
        "credentials_absent_from_argv",
    ):
        assert observations[key] is True
    for item, record in zip(receipt["fixtures"], records):
        assert set(item) == {
            "fixture_id", "endpoint_identity", "bucket", "response_status",
        }
        assert item["response_status"] in (200, 204)
        _assert_owned_bucket_binding(record, item["bucket"])
        assert item["endpoint_identity"] == _owned_endpoint(record)


def _assert_child_process_binding(
    receipt: dict, operation: dict, attempt: dict,
) -> None:
    pid = receipt["pid"]
    assert attempt["id"] == operation["operation_id"]
    assert attempt["launch_state"] == "LAUNCHED"
    assert attempt["process"] == operation["workload"]["process"]
    assert attempt["process"]["pid"] == pid
    assert process_status(operation["workload"]["process"]) == "EXITED"


def _assert_secrets_not_persisted(
    secrets: list[str], state_dir: Path, receipt_dir: Path,
) -> None:
    assert secrets
    state_text = _overall_state_text(state_dir)
    receipt_text = _receipt_tree_text(receipt_dir)
    for secret in secrets:
        assert secret not in state_text
        assert secret not in receipt_text


def _pin(data: bytes) -> dict[str, object]:
    return {"sha256": hashlib.sha256(data).hexdigest(), "size_bytes": len(data)}


def test_e1_owned_verify_order_and_independence(tmp_path, monkeypatch):
    assert_runtime()
    _patch_scope(monkeypatch)
    case = tmp_path / "e1"
    case.mkdir()
    repo = make_repo(case)
    provider = PodmanComposeFixtureProvider(runner=SubprocessPodmanRunner())
    runtime = _owned_runtime(case, repo, provider)
    spec = spec_for("rustfs", export_prefix="RUSTFS_")
    assert spec.fixture_id == "rustfs"
    first_source = case / "check-one.py"
    second_source = case / "check-two.py"
    marker_one = case / "result-one"
    marker_two = case / "result-two"
    first_observation = case / "bucket-one"
    second_observation = case / "bucket-two"
    release = case / "release"
    sequence = case / "sequence"
    first = _s3_script(
        first_source, "RUSTFS_", result=marker_one, wait_for=release,
        sequence=sequence, label="1", bucket_observation=first_observation,
    )
    second = _s3_head_script(
        second_source, "RUSTFS_", result=marker_two, sequence=sequence,
        label="2", bucket_observation=second_observation,
    )
    assert not marker_one.exists()
    assert not marker_two.exists()
    assert not first_observation.exists()
    assert not second_observation.exists()
    checks = [
        f"{sys.executable} {first}",
        f"{sys.executable} {second}",
    ]
    # A distinct preceding CODING allocation is prepared and cleanly aborted.
    with engine.single_runner(case / "state"):
        coding = runtime.manager.prepare_v2(
            operation_id="E1-CODING-OP",
            pr_id="E1",
            stage="CODE",
            fixture_ids=[spec.fixture_id],
            specs={spec.fixture_id: spec},
            selection=repo.selection(),
            attestor=runtime.attestor,
            allocator=runtime.allocator,
        )
        coding_operation, coding_record = _operation(case / "state", coding.operation_id)
        coding_session = coding
        coding_session.abort()
    orchestrator = _orchestrator(
        case, repo, spec, runtime, None, checks=checks, fixtures=True,
    )
    attempt_id = _begin(orchestrator, repo.root)
    errors: list[BaseException] = []

    def run_verify() -> None:
        try:
            _verify(orchestrator, repo.root)
        except BaseException as exc:  # pragma: no cover - reported by assertion
            errors.append(exc)

    thread = threading.Thread(target=run_verify)
    thread.start()
    try:
        _wait_for_worker_marker(marker_one, thread, errors)
        operation, record = _operation(case / "state", attempt_id)
        observed_bucket = first_observation.read_text()
        _assert_owned_bucket_binding(
            record, observed_bucket, prior_record=coding_record,
        )
        assert coding_operation["instance_ids"][0] != operation["instance_ids"][0]
        assert int(marker_one.read_text()) in (200, 204)
        assert not marker_two.exists()
        assert not second_observation.exists()
        client = _owned_client(runtime.manager, record)
        assert client.head_bucket(observed_bucket) == 200
        release.write_text("release")
        _wait_for_worker_marker(marker_two, thread, errors)
        assert second_observation.read_text() == observed_bucket
        _assert_owned_bucket_binding(
            record, second_observation.read_text(), prior_record=coding_record,
        )
        assert marker_two.read_text() == "200"
    finally:
        release.write_text("release")
        thread.join(timeout=300)
    assert not thread.is_alive()
    assert errors == []
    assert sequence.read_text() == "12"
    _finish(orchestrator)
    operation, record = _operation(case / "state", attempt_id)
    _assert_owned_bucket_binding(
        record, observed_bucket, prior_record=coding_record,
    )
    assert operation["phase"] == FixturePhase.CLEANED.value
    assert operation["stage"] == "VERIFY"
    assert coding_operation["instance_ids"][0] != operation["instance_ids"][0]
    cleanup_proved(
        capture_provider_proofs(record), workload=operation["workload"]["process"],
    )
    verify_dir = case / "state" / "artifacts" / "P1" / f"verify-{attempt_id}"
    for index in (0, 1):
        metadata = json.loads((verify_dir / f"check-{index}.json").read_text())
        assert metadata["index"] == index
        assert metadata["classification"] == "PASS"
    orchestrator.transition("P1", "PUBLISH", "verified")
    assert orchestrator.entry("P1")["latest_verify_attempt"] == attempt_id
    assert orchestrator.entry("P1")["stage"] == "PUBLISH"


def test_e2_borrowed_fresh_namespace(tmp_path, monkeypatch):
    assert_runtime()
    _patch_scope(monkeypatch)
    harness = HarnessRustFS()
    buckets: list[str] = []
    try:
        harness.start()
        ambient = {
            "FIXTURE_ENDPOINT": harness.endpoint,
            "FIXTURE_REGION": "us-east-1",
            "FIXTURE_ACCESS_KEY": harness.access_key,
            "FIXTURE_SECRET_KEY": harness.secret_key,
        }
        case = tmp_path / "e2"
        case.mkdir()
        repo = make_repo(case)
        provider = ExternalFixtureProvider()
        runtime = _external_runtime(case, repo, provider, ambient)
        spec = external_spec()
        source = case / "check.py"
        records = case / "records.jsonl"
        script = _s3_record_script(source, "FIXTURE_", records)
        assert not records.exists()
        orchestrator = _orchestrator(
            case, repo, spec, runtime, None,
            checks=[f"{sys.executable} {script}"], fixtures=True,
        )
        client = IndependentS3(
            harness.endpoint, "us-east-1", harness.access_key, harness.secret_key,
        )
        observations = []
        for index in range(2):
            attempt_id = _begin(orchestrator, repo.root)
            _verify(orchestrator, repo.root)
            _finish(orchestrator)
            orchestrator.transition("P1", "VERIFY", "second borrowed verify")
            operation, record = _operation(case / "state", attempt_id)
            buckets.append(record["namespace"])
            assert operation["phase"] == FixturePhase.CLEANED.value
            lines = [json.loads(line) for line in records.read_text().splitlines()]
            assert len(lines) == index + 1
            latest = lines[-1]
            assert latest["bucket"] == record["namespace"]
            assert latest["status"] in (200, 204)
            assert client.head_bucket(record["namespace"]) == 200
            observations.append((attempt_id, record["instance_id"], record["namespace"]))
        assert len({item[0] for item in observations}) == 2
        assert len({item[1] for item in observations}) == 2
        assert len({item[2] for item in observations}) == 2
        assert harness.alive()
    finally:
        if "client" in locals():
            for bucket in buckets:
                try:
                    client.delete_bucket(bucket)
                except AssertionError:
                    pass
        harness.cleanup()


def test_e3_missing_prerequisite_blocks_checks(tmp_path, monkeypatch):
    assert_runtime()
    _patch_scope(monkeypatch)
    harness = HarnessRustFS()
    try:
        harness.start()
        case = tmp_path / "e3"
        case.mkdir()
        repo = make_repo(case)
        provider = ExternalFixtureProvider()
        ambient = {
            "FIXTURE_ENDPOINT": harness.endpoint,
            "FIXTURE_REGION": "us-east-1",
            "FIXTURE_ACCESS_KEY": harness.access_key,
        }
        runtime = _external_runtime(case, repo, provider, ambient)
        source = case / "check.py"
        marker = case / "started"
        script = _s3_script(source, "FIXTURE_", start_marker=marker)
        assert not marker.exists()
        orchestrator = _orchestrator(
            case, repo, external_spec(), runtime, None,
            checks=[f"{sys.executable} {script}"], fixtures=True,
        )
        attempt_id = _begin(orchestrator, repo.root)
        with pytest.raises(engine.StepExecutionError):
            _verify(orchestrator, repo.root)
        assert not marker.exists()
        execution = _assert_admission_blocked(
            orchestrator, case, attempt_id, "FIXTURE_CONFIG_INVALID",
        )
        assert execution["fixture_verify_failure"]["phase"] is None
        assert FixtureStore(case / "state").read_operation(attempt_id) is None
        client = IndependentS3(
            harness.endpoint, "us-east-1", harness.access_key, harness.secret_key,
        )
        assert client.list_buckets() == ()
        assert harness.alive()
    finally:
        harness.cleanup()


def test_e4_occupied_namespace_blocks_checks(tmp_path, monkeypatch):
    assert_runtime()
    _patch_scope(monkeypatch)
    harness = HarnessRustFS()
    fixed = "4" * 32
    bucket = "cg-" + fixed
    try:
        harness.start()
        client = IndependentS3(
            harness.endpoint, "us-east-1", harness.access_key, harness.secret_key,
        )
        assert client.create_bucket(bucket) in (200, 204)
        assert client.head_bucket(bucket) == 200
        monkeypatch.setattr(
            FixtureStore, "new_instance_id", lambda self, reserved=None: fixed,
        )
        case = tmp_path / "e4"
        case.mkdir()
        repo = make_repo(case)
        provider = ExternalFixtureProvider()
        ambient = {
            "FIXTURE_ENDPOINT": harness.endpoint,
            "FIXTURE_REGION": "us-east-1",
            "FIXTURE_ACCESS_KEY": harness.access_key,
            "FIXTURE_SECRET_KEY": harness.secret_key,
        }
        runtime = _external_runtime(case, repo, provider, ambient)
        source = case / "check.py"
        marker = case / "started"
        script = _s3_script(source, "FIXTURE_", start_marker=marker)
        assert not marker.exists()
        orchestrator = _orchestrator(
            case, repo, external_spec(), runtime, None,
            checks=[f"{sys.executable} {script}"], fixtures=True,
        )
        attempt_id = _begin(orchestrator, repo.root)
        with pytest.raises(engine.StepExecutionError):
            _verify(orchestrator, repo.root)
        assert not marker.exists()
        execution = _assert_admission_blocked(
            orchestrator, case, attempt_id, "FIXTURE_READINESS_FAILED",
        )
        assert execution["fixture_verify_failure"]["phase"] == "PROVISIONED"
        operation = FixtureStore(case / "state").read_operation(attempt_id)
        assert operation is not None
        assert operation["phase"] == FixturePhase.CLEANED.value
        assert operation["workload"] == {"launched": False, "process": None}
        assert client.head_bucket(bucket) == 200
        assert set(client.list_buckets()) == {bucket}
        assert harness.alive()
    finally:
        if "client" in locals():
            try:
                client.delete_bucket(bucket)
            except AssertionError:
                pass
        harness.cleanup()


def test_e5_wrong_credentials_blocks_checks(tmp_path, monkeypatch):
    assert_runtime()
    _patch_scope(monkeypatch)
    harness = HarnessRustFS()
    try:
        harness.start()
        assert _health(harness.endpoint) == 200
        case = tmp_path / "e5"
        case.mkdir()
        repo = make_repo(case)
        provider = ExternalFixtureProvider()
        ambient = {
            "FIXTURE_ENDPOINT": harness.endpoint,
            "FIXTURE_REGION": "us-east-1",
            "FIXTURE_ACCESS_KEY": harness.access_key,
            "FIXTURE_SECRET_KEY": harness.secret_key + "wrong",
        }
        runtime = _external_runtime(case, repo, provider, ambient)
        source = case / "check.py"
        marker = case / "started"
        script = _s3_script(source, "FIXTURE_", start_marker=marker)
        assert not marker.exists()
        orchestrator = _orchestrator(
            case, repo, external_spec(), runtime, None,
            checks=[f"{sys.executable} {script}"], fixtures=True,
        )
        attempt_id = _begin(orchestrator, repo.root)
        with pytest.raises(engine.StepExecutionError):
            _verify(orchestrator, repo.root)
        assert not marker.exists()
        execution = _assert_admission_blocked(
            orchestrator, case, attempt_id, "FIXTURE_READINESS_FAILED",
        )
        assert execution["fixture_verify_failure"]["phase"] == "PROVISIONED"
        operation = FixtureStore(case / "state").read_operation(attempt_id)
        assert operation is not None
        assert operation["phase"] == FixturePhase.CLEANED.value
        assert operation["workload"] == {"launched": False, "process": None}
        correct = IndependentS3(
            harness.endpoint, "us-east-1", harness.access_key, harness.secret_key,
        )
        assert correct.list_buckets() == ()
        assert _health(harness.endpoint) == 200
        wrong = IndependentS3(
            harness.endpoint, "us-east-1", harness.access_key, harness.secret_key + "wrong",
        )
        assert wrong.request("GET", "/").status in (401, 403)
        assert harness.alive()
    finally:
        harness.cleanup()


def test_e6_cleanup_failure_propagates(tmp_path, monkeypatch):
    assert_runtime()
    _patch_scope(monkeypatch)
    case = tmp_path / "e6"
    case.mkdir()
    repo = make_repo(case)
    fault = FaultRunner(SubprocessPodmanRunner(), ("network", "rm"))
    provider = PodmanComposeFixtureProvider(runner=fault)
    runtime = _owned_runtime(case, repo, provider)
    spec = spec_for("rustfs", export_prefix="RUSTFS_")
    assert spec.fixture_id == "rustfs"
    source = case / "check.py"
    check_start = case / "check-started"
    check_result = case / "check-result"
    script = _marker_script(source, check_start, check_result)
    assert not check_start.exists()
    assert not check_result.exists()
    orchestrator = _orchestrator(
        case, repo, spec, runtime, None,
        checks=[f"{sys.executable} {script}"], fixtures=True,
    )
    attempt_id = _begin(orchestrator, repo.root)
    try:
        with pytest.raises(engine.StepExecutionError):
            _verify(orchestrator, repo.root)
        _finish(orchestrator, "FAILED")
        operation, record = _operation(case / "state", attempt_id)
        verify_dir = case / "state" / "artifacts" / "P1" / f"verify-{attempt_id}"
        metadata = json.loads((verify_dir / "check-0.json").read_text())
        assert metadata["index"] == 0
        assert metadata["classification"] == "PASS"
        assert metadata["exit_code"] == 0
        assert check_start.read_text() == "started"
        assert check_result.read_text() == "passed"
        assert fault.failures >= 1
        assert operation["phase"] != FixturePhase.CLEANED.value
        assert operation["phase"] in (
            FixturePhase.QUIESCING.value,
            FixturePhase.CLEANUP_PENDING.value,
            FixturePhase.UNCERTAIN.value,
        )
        assert operation["workload"]["launched"] is True
        assert process_status(operation["workload"]["process"]) == "EXITED"
        entry = orchestrator.entry("P1")
        assert entry["stage"] == "VERIFY"
        assert entry["execution"]["launch_state"] == "LAUNCHED"
        assert not any(
            item.get("verdict") == "CHECKS_PASSED" for item in entry.get("step_results", [])
        )
        assert all(item.get("to") != "PUBLISH" for item in entry.get("history", []))
    finally:
        store = FixtureStore(case / "state")
        retained = store.read_operation(attempt_id)
        if retained is not None:
            record = store.read_instance(retained["instance_ids"][0])
            if record is not None:
                cleanup_proved(
                    capture_provider_proofs(record),
                    workload=retained["workload"]["process"],
                )


def _run_gate(tmp_path: Path, source: str, required: str | None) -> subprocess.CompletedProcess:
    test_file = tmp_path / "test_gate_case.py"
    test_file.write_text(textwrap.dedent(source))
    environment = dict(os.environ)
    environment["PYTHONPATH"] = (
        str(ROOT / "scripts")
        + (os.pathsep + environment["PYTHONPATH"] if environment.get("PYTHONPATH") else "")
    )
    command = [
        sys.executable, "-m", "pytest", "-q", "-o", "addopts=",
        "--strict-markers", "-p", "fixture_gate",
    ]
    if required is not None:
        command.extend(["--fixture-required-test", f"test_gate_case.py::{required}"])
    command.append(str(test_file))
    return subprocess.run(
        command, capture_output=True, text=True, cwd=tmp_path, env=environment,
        timeout=120,
    )


def test_e7_gate_rejects_missing_skipped_xfailed_empty(tmp_path):
    assert_runtime()
    script = SCRIPT.read_text()
    for name in REQUIRED_CASES:
        assert f"test_fixture_verify_e2e.py::{name}" in script, name
    assert "scripts/fixture_e2e_report.py" in script
    assert "fixture_e2e_diagnostics" in script
    assert "--diagnostics" in script
    assert "command -v codex" in script and "command -v pi" in script
    assert "codex login status" in script
    assert "pi auth check --provider deepseek --model deepseek-flash --json" in script
    cases = [
        ("missing", "def test_present():\n    assert True\n", "test_absent", False),
        ("skip", "import pytest\n\ndef test_skips():\n    pytest.skip('not qualified')\n",
         "test_skips", False),
        ("xfail", "import pytest\n\n@pytest.mark.xfail\ndef test_xfails():\n    assert False\n",
         "test_xfails", False),
        ("error", "import pytest\n\n@pytest.fixture\ndef broken():\n"
         "    raise RuntimeError('setup failure')\n\ndef test_errors(broken):\n    assert True\n",
         "test_errors", False),
        ("failure", "def test_fails():\n    assert False\n", "test_fails", False),
        ("pass", "def test_passes():\n    assert True\n", "test_passes", True),
    ]
    for label, source, required, success in cases:
        case = tmp_path / label
        case.mkdir()
        result = _run_gate(case, source, required)
        if success:
            assert result.returncode == 0, (label, result.stdout, result.stderr)
        else:
            assert result.returncode != 0, (label, result.stdout, result.stderr)
    empty = tmp_path / "empty"
    empty.mkdir()
    result = _run_gate(empty, "def test_passes():\n    assert True\n", None)
    assert result.returncode != 0
    assert "no mandatory runtime cases were registered" in result.stdout + result.stderr


# ---------------------------------------------------------------------------
# FIXTURE-04-C workflow interruption, correction and cleanup qualification
# ---------------------------------------------------------------------------


_WORKFLOW_ROADMAP = """# Fixture workflow roadmap

version: 2
roadmap-revision: v1
base-branch: main
command-timeout-seconds: {timeout}
merge-mode: manual
required-checks:
- tests

## P1: Fixture workflow

### Goal
Prove fixture workflow recovery.

### Dependencies
- none

### Acceptance
- Fixture operations correlate with exact attempts and clean safely.

### Allowed Paths
- src/**

{fixtures}### Checks
{checks}
"""


def _workflow_orchestrator(case: Path, repo, specs: dict, runtime, coder,
                           checks: list[str], fixture_ids: list[str],
                           *, timeout: int = 120,
                           coding_settings: CodingSettings | None = None):
    guide = case / "guide.md"
    guide.write_text("# Guide\n")
    roadmap = case / "roadmap.md"
    declarations = "\n".join(f"- {check}" for check in checks)
    fixtures = ""
    if fixture_ids:
        fixtures = "### Fixtures\n" + "".join(f"- {item}\n" for item in fixture_ids) + "\n"
    roadmap.write_text(_WORKFLOW_ROADMAP.format(
        timeout=timeout, fixtures=fixtures, checks=declarations,
    ))
    context = engine.WorkflowContext(
        repo.root, roadmap, case / "state", guide=guide,
        fixture_specs=specs,
        coding_settings=coding_settings if coding_settings is not None else CodingSettings(),
    )
    return engine.DefaultOrchestrator(context, coder=coder, fixture_runtime=runtime)


def _fresh_owned_workflow(case: Path, repo, specs, coder, checks, fixture_ids):
    provider = PodmanComposeFixtureProvider(runner=SubprocessPodmanRunner())
    runtime = _owned_runtime(case, repo, provider)
    return _workflow_orchestrator(case, repo, specs, runtime, coder, checks, fixture_ids)


def _crash_owned_e2e(
    case: Path, fault: str, *, operation_id: str = "H11-OP",
    repo=None, launch_marker: Path | None = None,
):
    case.mkdir(parents=True, exist_ok=True)
    repo = repo or make_repo(case)
    state = case / "state"
    ports = [free_port(), free_port()]
    while ports[1] == ports[0]:
        ports[1] = free_port()
    extra = ["--launch-marker", str(launch_marker)] if launch_marker is not None else []
    diagnostic_path = new_child_diagnostic_path(case)
    result = run_crash_child(
        "owned", "--state", str(state), "--repo", str(repo.root),
        "--operation-id", operation_id, "--fault", fault,
        "--ports", ",".join(str(port) for port in ports), *extra,
        diagnostic_path=diagnostic_path,
    )
    assert_crash_child_reached_hook(result, fault, diagnostic_path=diagnostic_path)
    store = FixtureStore(state)
    operation = store.read_operation(operation_id)
    assert operation is not None
    record = store.read_instance(operation["instance_ids"][0])
    assert record is not None
    return repo, state, store, operation, record


def _recover_owned_e2e(state: Path, runner=None, *, operation_id: str | None = None,
                       quiesce=None, observe=None):
    provider = PodmanComposeFixtureProvider(
        runner=runner if runner is not None else SubprocessPodmanRunner()
    )
    registry = FixtureRegistry({"podman-compose": provider}, v2_only={"podman-compose"})
    kwargs = {"store": FixtureStore(state), "registry": registry}
    if observe is not None:
        kwargs["observe"] = observe
    with engine.single_runner(state):
        return fixture_lifecycle.FixtureRecovery(**kwargs).reconcile(
            operation_id=operation_id, quiesce=quiesce,
        )


def _overall_state_text(state_dir: Path) -> str:
    parts = []
    for path in state_dir.rglob("*"):
        if path.is_file():
            try:
                parts.append(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeError):
                continue
    return "\n".join(parts)


def _write_workflow_child_case(case: Path, repo, checks: list[str], fixture_ids=("rustfs",)):
    case.mkdir(parents=True, exist_ok=True)
    guide = case / "guide.md"
    guide.write_text("# Guide\n")
    declarations = "\n".join(f"- {check}" for check in checks)
    fixtures = "### Fixtures\n" + "".join(f"- {item}\n" for item in fixture_ids) + "\n"
    (case / "roadmap.md").write_text(_WORKFLOW_ROADMAP.format(
        timeout=120, fixtures=fixtures, checks=declarations,
    ))


def _run_workflow_child(case: Path, fault: str) -> subprocess.CompletedProcess:
    diagnostic_path = new_child_diagnostic_path(case)
    result = subprocess.run(
        [sys.executable, str(ROOT / "tests" / "fixture_workflow_e2e_child.py"),
         "--case", str(case), "--fault", fault,
         "--diagnostic-file", str(diagnostic_path)],
        cwd=ROOT, capture_output=True, text=True, timeout=600,
    )
    setattr(result, "child_diagnostic_path", diagnostic_path)
    return result


def _start_workflow_child(
    case: Path, fault: str, *, diagnostic_path: Path | None = None,
) -> subprocess.Popen[str]:
    diagnostic_path = diagnostic_path or new_child_diagnostic_path(case)
    child = subprocess.Popen(
        [sys.executable, str(ROOT / "tests" / "fixture_workflow_e2e_child.py"),
         "--case", str(case), "--fault", fault,
         "--diagnostic-file", str(diagnostic_path)],
        cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    setattr(child, "child_diagnostic_path", diagnostic_path)
    return child


_WORKFLOW_LAUNCH_OBSERVATION_PHASES = frozenset({
    FixturePhase.ACTIVE.value,
    FixturePhase.QUIESCING.value,
})
_WORKFLOW_LAUNCH_WAIT_REASONS = frozenset({
    "marker-missing",
    "state-missing",
    "operation-missing",
    "attempt-missing",
    "attempt-launch:NOT_STARTED",
    "attempt-launch:LAUNCHING",
    "operation-phase:READY",
    "operation-phase:LAUNCHING",
})


class _WorkflowCleanupError(AssertionError):
    """The test cannot prove safe test-owned cleanup and must retain evidence."""


def _workflow_state_snapshot(
    case: Path, pr_id: str, *, state_dir: Path | None = None,
) -> dict[str, object]:
    """Extract only bounded, allowlisted workflow/attempt/code fields."""
    location = state_dir if state_dir is not None else case / "state"
    snapshot: dict[str, object] = {
        "stage": None, "attempt_id": None, "codes": {},
    }
    try:
        state = json.loads(
            (location / "state.json").read_text(encoding="utf-8"),
        )
    except (OSError, ValueError, UnicodeError):
        return snapshot
    if not isinstance(state, dict):
        return snapshot
    prs = state.get("prs")
    entry = prs.get(pr_id) if isinstance(prs, dict) else None
    if not isinstance(entry, dict):
        return snapshot
    execution = entry.get("execution")
    stage: str | None = None
    for candidate in (
        execution.get("stage") if isinstance(execution, dict) else None,
        entry.get("stage"),
    ):
        if isinstance(candidate, str) and candidate in engine.STAGES:
            stage = candidate
            break
    attempt_id = None
    if isinstance(execution, dict):
        candidate = execution.get("id")
        if workflow_attempt_id_valid(candidate):
            attempt_id = candidate
    candidates: dict[str, object] = {}
    if isinstance(execution, dict):
        failure = execution.get("fixture_verify_failure")
        if isinstance(failure, dict):
            candidates["fixture_verify_failure"] = failure.get("code")
        pre_admission = execution.get("fixture_pre_admission_failure")
        if isinstance(pre_admission, dict):
            candidates["fixture_pre_admission_failure"] = pre_admission.get("code")
        candidates["reason_code"] = execution.get("reason_code")
        step_result = execution.get("step_result")
        if isinstance(step_result, dict):
            candidates["step_result_error_code"] = step_result.get("error_code")
        if isinstance(attempt_id, str) and attempt_id:
            try:
                operation = FixtureStore(location).read_operation(attempt_id)
            except Exception:
                operation = None
            if isinstance(operation, dict):
                failure = operation.get("error")
                if isinstance(failure, dict):
                    candidates["operation_error"] = failure.get("code")
    last_result = entry.get("last_step_result")
    if isinstance(last_result, dict):
        candidates["last_step_result_error_code"] = last_result.get("error_code")
    for field in ("stopped_reason", "blocked_reason"):
        raw_reason = entry.get(field)
        if not isinstance(raw_reason, str):
            continue
        token = raw_reason
        for prefix in ("StopWorkflow: ", "StepExecutionError: "):
            if token.startswith(prefix):
                token = token[len(prefix):]
        candidates[field] = token.split(":", 1)[0].strip()
    step_results = entry.get("step_results")
    if isinstance(step_results, list):
        for index, result in enumerate(step_results):
            if isinstance(result, dict) and result.get("error_code") is not None:
                candidates[f"step_result_{index}"] = result.get("error_code")
    codes: dict[str, str | None] = {}
    for key, candidate in candidates.items():
        codes[key] = (
            candidate
            if isinstance(candidate, str) and candidate in FIXTURE_ERROR_CODES
            else None
        )
    snapshot["stage"] = stage
    snapshot["attempt_id"] = attempt_id
    snapshot["codes"] = codes
    return snapshot


def _workflow_state_baseline(
    case: Path, pr_id: str = "P1", *, state_dir: Path | None = None,
) -> dict[str, object]:
    return _workflow_state_snapshot(case, pr_id, state_dir=state_dir)


def _workflow_launch_observation(
    case: Path, marker: Path, *, expected_attempt_id: str | None = None,
    expected_pr_id: str = "P1", expected_stage: str = "VERIFY",
    state_dir: Path | None = None,
) -> tuple[tuple[str, dict, dict, dict] | None, str]:
    """Return one validated post-launch observation or its rejection reason.

    The one-shot marker, workflow state, exact attempt/operation association,
    durable process identity and liveness are all independent requirements.
    """
    location = state_dir if state_dir is not None else case / "state"
    try:
        metadata = marker.lstat()
    except FileNotFoundError:
        return None, "marker-missing"
    except OSError:
        return None, "marker-invalid"
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
        return None, "marker-invalid"
    if metadata.st_mode & 0o077:
        return None, "marker-insecure"
    if metadata.st_nlink != 1:
        return None, "marker-duplicate"
    try:
        if marker.read_bytes() != b"started":
            return None, "marker-invalid"
    except OSError:
        return None, "marker-invalid"
    state_file = location / "state.json"
    try:
        state = json.loads(state_file.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, "state-missing"
    except (OSError, ValueError, UnicodeError):
        return None, "state-invalid"
    try:
        record = state["prs"][expected_pr_id]["execution"]
    except (TypeError, KeyError):
        return None, "attempt-missing"
    if not isinstance(record, dict):
        return None, "attempt-invalid"
    attempt_id = record.get("id")
    if not isinstance(attempt_id, str) or not attempt_id:
        return None, "attempt-invalid"
    if expected_attempt_id is not None and attempt_id != expected_attempt_id:
        return None, "attempt-mismatch"
    if record.get("stage") != expected_stage:
        return None, f"attempt-stage:{record.get('stage')}"
    if record.get("launch_state") != "LAUNCHED":
        return None, f"attempt-launch:{record.get('launch_state')}"
    process = record.get("process")
    if not isinstance(process, dict):
        return None, "process-invalid"
    try:
        operation = FixtureStore(location).read_operation(attempt_id)
    except fixture_lifecycle.FixtureLifecycleError:
        return None, "operation-invalid"
    if operation is None:
        return None, "operation-missing"
    if not isinstance(operation, dict):
        return None, "operation-invalid"
    if (
        operation.get("operation_id") != attempt_id
        or operation.get("pr_id") != expected_pr_id
        or operation.get("stage") != expected_stage
    ):
        return None, "operation-identity-mismatch"
    phase = operation.get("phase")
    if phase not in _WORKFLOW_LAUNCH_OBSERVATION_PHASES:
        return None, f"operation-phase:{phase}"
    if operation.get("workload") != {"launched": True, "process": process}:
        return None, "operation-workload-mismatch"
    status = process_status(process)
    if status != "ACTIVE":
        return None, f"process-{str(status).lower()}"
    return (attempt_id, process, operation, record), "ok"


def _workflow_early_exit_state_fields(
    case: Path, pr_id: str, *, state_dir: Path | None = None,
    baseline: dict[str, object] | None = None,
    child_diagnostic: object = None,
    expected_attempt_id: str | None = None,
) -> tuple[str | None, str | None, str | None]:
    """Return stage, current error code and current attempt identity.

    Historical saved fields never become the current cause unless they differ
    from the pre-invocation baseline or a validated current child record
    reports them.  ``stage`` is only allowlisted observation context.
    """
    current = _workflow_state_snapshot(case, pr_id, state_dir=state_dir)
    stage = current.get("stage") if isinstance(current.get("stage"), str) else None
    current_attempt = (
        current.get("attempt_id")
        if isinstance(current.get("attempt_id"), str) else None
    )
    attempt_id: str | None = None
    error_code: str | None = None
    if (
        child_diagnostic is not None
        and getattr(child_diagnostic, "status", None) == "AVAILABLE"
    ):
        child_attempt = getattr(child_diagnostic, "attempt_id", None)
        child_matches = (
            expected_attempt_id is None
            or child_attempt == expected_attempt_id
        )
        if child_matches:
            child_stage = getattr(child_diagnostic, "workflow_stage", None)
            if isinstance(child_stage, str) and child_stage in engine.STAGES:
                stage = child_stage
            if (
                isinstance(child_attempt, str)
                and workflow_attempt_id_valid(child_attempt)
            ):
                attempt_id = child_attempt
            child_code = getattr(child_diagnostic, "error_code", None)
            if isinstance(child_code, str) and child_code in FIXTURE_ERROR_CODES:
                error_code = child_code
    current_attempt_allowed = (
        expected_attempt_id is None
        or current_attempt == expected_attempt_id
    )
    if baseline is not None:
        if (
            attempt_id is None
            and current_attempt is not None
            and current_attempt != baseline.get("attempt_id")
            and current_attempt_allowed
        ):
            attempt_id = current_attempt
        if error_code is None and current_attempt_allowed:
            baseline_codes = baseline.get("codes")
            current_codes = current.get("codes")
            if isinstance(current_codes, dict):
                if not isinstance(baseline_codes, dict):
                    baseline_codes = {}
                for key, candidate in current_codes.items():
                    if (
                        isinstance(candidate, str)
                        and candidate in FIXTURE_ERROR_CODES
                        and baseline_codes.get(key) != candidate
                    ):
                        error_code = candidate
                        break
    return stage, error_code, attempt_id


def _wait_workflow_launch_and_marker(
    case: Path, marker: Path, child: subprocess.Popen[str],
    timeout: float = 180.0, *, expected_attempt_id: str | None = None,
    expected_pr_id: str = "P1", diagnostic_path: Path | None = None,
    state_dir: Path | None = None, baseline_state: dict[str, object] | None = None,
    public_invocation_id: str | None = None,
    public_invocation_fixtures: tuple[str, ...] = (),
    public_invocation_expected_next_id: str | None = None,
) -> tuple[str, dict, dict, dict]:
    deadline = time.monotonic() + timeout
    last_reason = "marker-missing"
    location = state_dir if state_dir is not None else case / "state"
    while True:
        if child.poll() is not None:
            try:
                child.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                try:
                    child.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
            code = child.returncode
            bounded_observation = normalize_workflow_observation(last_reason)
            error = AssertionError(
                "workflow child exited before launch marker "
                f"(observation={bounded_observation}): {code}"
            )
            if type(code) is int and -255 <= code <= 255:
                setattr(error, _WORKFLOW_CHILD_EXIT_ATTRIBUTE, code)
            setattr(
                error, _WORKFLOW_OBSERVATION_ATTRIBUTE, bounded_observation,
            )
            path = diagnostic_path
            if path is None:
                candidate = getattr(child, "child_diagnostic_path", None)
                if isinstance(candidate, Path):
                    path = candidate
            child_diagnostic = None
            if expected_attempt_id is not None:
                correlation, child_diagnostic = _read_public_child_correlation(
                    path if isinstance(path, Path) else None,
                    code if type(code) is int else 0,
                    expected_attempt_id,
                    expected_stage="VERIFY",
                )
                public_failure = _public_child_exit_failure_observation(
                    location, expected_pr_id, expected_attempt_id,
                    correlation, child_diagnostic, baseline_state,
                )
                setattr(error, _PUBLIC_FAILURE_ATTRIBUTE, public_failure)
                setattr(
                    error, _PUBLIC_CHECK_ATTRIBUTE,
                    _public_check_observation(
                        location, expected_pr_id, expected_attempt_id, index=0,
                    ),
                )
                if correlation in ("CURRENT", "STALE") and isinstance(path, Path):
                    setattr(
                        error, _CHILD_DIAGNOSTIC_PATH_ATTRIBUTE, str(path),
                    )
                    if (
                        child_diagnostic is not None
                        and getattr(child_diagnostic, "status", None) == "AVAILABLE"
                    ):
                        setattr(
                            error, _CHILD_DIAGNOSTIC_SNAPSHOT_ATTRIBUTE,
                            child_diagnostic.payload(),
                        )
                if public_invocation_id is not None:
                    marker_status = {
                        "marker-missing": "MISSING",
                        "marker-invalid": "INVALID",
                        "marker-insecure": "INVALID",
                        "marker-duplicate": "INVALID",
                    }.get(last_reason, "UNAVAILABLE")
                    revalidated = None
                    if isinstance(path, Path) and type(code) is int:
                        try:
                            revalidated = read_child_diagnostic(
                                path, expected_exit_code=code,
                            )
                        except ChildDiagnosticError:
                            revalidated = None
                    child_invocation = None
                    if revalidated is not None and revalidated.status == "AVAILABLE":
                        if (
                            child_diagnostic is not None
                            and getattr(child_diagnostic, "status", None) == "AVAILABLE"
                            and revalidated.payload() != child_diagnostic.payload()
                        ):
                            child_invocation = None
                        else:
                            child_invocation = revalidated.public_invocation
                    after_summary = public_state_summary(
                        location, expected_pr_id,
                        public_invocation_expected_next_id or expected_attempt_id,
                        tuple(public_invocation_fixtures),
                    )
                    combined = combine_parent_child_invocation(
                        child_invocation,
                        invocation_id=public_invocation_id,
                        actual_exit_code=code if type(code) is int else None,
                        after_summary=after_summary,
                        expected_fixtures=tuple(public_invocation_fixtures),
                        pr_id=expected_pr_id,
                        expected_next_attempt_id=(
                            public_invocation_expected_next_id
                            or expected_attempt_id
                        ),
                        marker_status=marker_status,
                        marker_attempt_id=None,
                        signal_sent=False,
                        signal_target_current=False,
                    )
                    _attach_public_invocation(error, combined)
                child_for_fields = (
                    child_diagnostic if correlation == "CURRENT" else None
                )
            else:
                if isinstance(path, Path):
                    setattr(
                        error, _CHILD_DIAGNOSTIC_PATH_ATTRIBUTE, str(path),
                    )
                    if type(code) is int:
                        try:
                            child_diagnostic = read_child_diagnostic(
                                path, expected_exit_code=code,
                            )
                        except ChildDiagnosticError:
                            child_diagnostic = None
                child_for_fields = child_diagnostic
            stage, error_code, attempt_id = _workflow_early_exit_state_fields(
                case, expected_pr_id, state_dir=location,
                baseline=baseline_state,
                child_diagnostic=child_for_fields,
                expected_attempt_id=expected_attempt_id,
            )
            if stage is not None:
                setattr(error, "workflow_stage", stage)
            if error_code is not None:
                setattr(error, "code", error_code)
            if (
                attempt_id is not None
                and (
                    expected_attempt_id is None
                    or attempt_id == expected_attempt_id
                )
            ):
                setattr(error, _WORKFLOW_ATTEMPT_ID_ATTRIBUTE, attempt_id)
            raise error
        observation, reason = _workflow_launch_observation(
            case, marker, expected_attempt_id=expected_attempt_id,
            expected_pr_id=expected_pr_id, state_dir=state_dir,
        )
        if observation is not None:
            return observation
        last_reason = reason
        bounded_last_reason = normalize_workflow_observation(last_reason)
        if reason not in _WORKFLOW_LAUNCH_WAIT_REASONS:
            raise AssertionError(
                "workflow launch boundary rejected: "
                f"{bounded_last_reason}"
            )
        if time.monotonic() >= deadline:
            raise AssertionError(
                "timed out waiting for workflow launch and check marker: "
                f"{bounded_last_reason}"
            )
        time.sleep(0.05)


def _terminate_workflow_child(
    child: subprocess.Popen[str], timeout: float = 10.0,
) -> None:
    if child.poll() is not None:
        return
    try:
        child.terminate()
        child.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        child.kill()
        try:
            child.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            raise _WorkflowCleanupError(
                "workflow child did not stop after bounded termination"
            ) from None
    except OSError as exc:
        if child.poll() is None:
            raise _WorkflowCleanupError(
                f"workflow child termination failed: {exc}"
            ) from None
    if child.poll() is None:
        raise _WorkflowCleanupError(
            "workflow child remains live after bounded termination"
        )


def _quiesce_exact_identity(identity: object, timeout: float = 10.0) -> str:
    """Terminate only one exact saved identity, bounded to ten seconds."""
    limit = min(max(float(timeout), 0.0), 10.0)
    status = process_status(identity)
    if status != "ACTIVE":
        return status
    assert isinstance(identity, dict)
    pid = identity["pid"]
    if type(pid) is not int or pid <= 0:
        return process_status(identity)

    def signal_group(number: int) -> bool:
        try:
            os.killpg(pid, number)
        except ProcessLookupError:
            return True
        except OSError:
            return False
        return True

    if not signal_group(signal.SIGTERM):
        return process_status(identity)
    deadline = time.monotonic() + limit
    while status == "ACTIVE" and time.monotonic() < deadline:
        time.sleep(0.05)
        status = process_status(identity)
    if status == "ACTIVE":
        if not signal_group(signal.SIGKILL):
            return process_status(identity)
        deadline = time.monotonic() + limit
        while status == "ACTIVE" and time.monotonic() < deadline:
            time.sleep(0.05)
            status = process_status(identity)
    return status


def _workflow_cleanup_target(
    case: Path, *, expected_attempt_id: str | None = None,
    expected_pr_id: str = "P1", state_dir: Path | None = None,
) -> tuple[str | None, dict | None]:
    """Read only the pinned workflow attempt and operation without effects."""
    location = state_dir if state_dir is not None else case / "state"
    state_file = location / "state.json"
    store = FixtureStore(location)
    try:
        operation_paths = store.operation_paths()
    except fixture_lifecycle.FixtureLifecycleError as exc:
        raise _WorkflowCleanupError(
            f"fixture journal cannot be inspected safely: {exc}"
        ) from None
    if not state_file.exists():
        if operation_paths:
            raise _WorkflowCleanupError(
                "fixture operations exist without pinned workflow state"
            )
        return None, None
    try:
        state = json.loads(state_file.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError) as exc:
        raise _WorkflowCleanupError(
            f"workflow state cannot be inspected safely: {exc}"
        ) from None
    try:
        record = state["prs"][expected_pr_id]["execution"]
    except (TypeError, KeyError):
        if operation_paths:
            raise _WorkflowCleanupError(
                "fixture operations exist without a pinned execution record"
            ) from None
        return None, None
    if not isinstance(record, dict):
        raise _WorkflowCleanupError("workflow execution record is malformed")
    attempt_id = record.get("id")
    if not isinstance(attempt_id, str) or not attempt_id:
        raise _WorkflowCleanupError("workflow attempt identity is missing")
    if expected_attempt_id is not None and attempt_id != expected_attempt_id:
        raise _WorkflowCleanupError(
            "workflow attempt identity conflicts with the pinned attempt"
        )
    if record.get("stage") != "VERIFY":
        raise _WorkflowCleanupError(
            f"workflow attempt stage is not VERIFY: {record.get('stage')}"
        )
    launch_state = record.get("launch_state")
    process = record.get("process")
    if launch_state == "LAUNCHED":
        if not isinstance(process, dict) or process_status(process) == "UNKNOWN":
            raise _WorkflowCleanupError(
                "workflow launched process identity is missing or unknown"
            )
        identity = process
    elif launch_state in ("NOT_STARTED", "LAUNCHING") and process is None:
        identity = None
    else:
        raise _WorkflowCleanupError(
            "workflow attempt launch evidence is inconsistent"
        )
    try:
        operation = store.read_operation(attempt_id)
    except fixture_lifecycle.FixtureLifecycleError as exc:
        raise _WorkflowCleanupError(
            f"pinned fixture operation cannot be read: {exc}"
        ) from None
    if operation is None:
        if identity is not None:
            raise _WorkflowCleanupError(
                "workflow launch has no matching pinned fixture operation"
            )
        return attempt_id, None
    if not isinstance(operation, dict):
        raise _WorkflowCleanupError("pinned fixture operation is malformed")
    if (
        operation.get("operation_id") != attempt_id
        or operation.get("pr_id") != expected_pr_id
        or operation.get("stage") != "VERIFY"
    ):
        raise _WorkflowCleanupError(
            "pinned fixture operation conflicts with the workflow attempt"
        )
    workload = operation.get("workload")
    if not isinstance(workload, dict) or set(workload) != {"launched", "process"}:
        raise _WorkflowCleanupError(
            "pinned fixture operation workload evidence is malformed"
        )
    launched, operation_process = workload["launched"], workload["process"]
    if type(launched) is not bool:
        raise _WorkflowCleanupError(
            "pinned fixture operation workload launch evidence is malformed"
        )
    if launched:
        if identity is None or operation_process != identity:
            raise _WorkflowCleanupError(
                "workflow attempt and fixture operation process identities conflict"
            )
    elif identity is not None or operation_process is not None:
        raise _WorkflowCleanupError(
            "workflow attempt and fixture operation launch evidence conflict"
        )
    return attempt_id, identity


def _uncertain_workflow_records(
    store: FixtureStore, operation: dict, attempt_id: str,
) -> list[dict]:
    instance_ids = operation.get("instance_ids")
    if not isinstance(instance_ids, list) or not instance_ids:
        raise _WorkflowCleanupError(
            f"manual workflow cleanup required for {attempt_id}: "
            "operation has no pinned fixture instances"
        )
    records: list[dict] = []
    for instance_id in instance_ids:
        if not isinstance(instance_id, str) or not instance_id:
            raise _WorkflowCleanupError(
                f"manual workflow cleanup required for {attempt_id}: "
                "operation instance identity is unavailable"
            )
        record = store.read_instance(instance_id)
        if record is None:
            raise _WorkflowCleanupError(
                f"manual workflow cleanup required for {attempt_id}: "
                f"fixture instance record is missing: {instance_id}"
            )
        if record.get("operation_id") != attempt_id:
            raise _WorkflowCleanupError(
                f"manual workflow cleanup required for {attempt_id}: "
                "fixture instance ownership differs from the pinned operation"
            )
        if record.get("provider") != "podman-compose" or record.get("namespace") is not None:
            raise _WorkflowCleanupError(
                f"manual workflow cleanup required for {attempt_id}: "
                "owned Podman resource proof is unavailable"
            )
        records.append(record)
    return records


def _cleanup_proven_uncertain_workflow(
    store: FixtureStore, operation: dict, attempt_id: str,
    identity: dict | None, quiesce_timeout: float,
) -> None:
    """Remove only independently proven test-owned resources for UNCERTAIN.

    The production journal is manual evidence and is never rewritten here.
    Provider deletion requires an exact saved workload that is proven exited
    plus fresh, untampered ownership proofs for every pinned resource.
    """
    operation_path = store.operation_path(attempt_id)
    try:
        operation_bytes = operation_path.read_bytes()
    except OSError:
        raise _WorkflowCleanupError(
            f"manual workflow cleanup required for {attempt_id}: "
            "pinned fixture operation cannot be read"
        ) from None
    if identity is None:
        if operation.get("workload") != {"launched": False, "process": None}:
            raise _WorkflowCleanupError(
                f"manual workflow cleanup required for {attempt_id}: "
                "workload identity is absent for a launched operation"
            )
        status = "EXITED"
    else:
        status = _quiesce_exact_identity(identity, quiesce_timeout)
    if status != "EXITED":
        raise _WorkflowCleanupError(
            f"manual workflow cleanup required for {attempt_id}: "
            f"workload process remains {status}; resources retained"
        )
    records = _uncertain_workflow_records(store, operation, attempt_id)
    captured = []
    for record in records:
        try:
            proofs = capture_provider_proofs(record)
        except BaseException as exc:
            raise _WorkflowCleanupError(
                f"manual workflow cleanup required for {attempt_id}: "
                f"owned resource proof capture failed: {type(exc).__name__}"
            ) from None
        try:
            expected_names = _owned_binding_names(record)
        except (AssertionError, KeyError, TypeError):
            raise _WorkflowCleanupError(
                f"manual workflow cleanup required for {attempt_id}: "
                "owned resource binding is malformed"
            ) from None
        if any(getattr(proof, "origin", None) != "provider" for proof in proofs):
            raise _WorkflowCleanupError(
                f"manual workflow cleanup required for {attempt_id}: "
                "resource proof is not provider-owned"
            )
        if (
            {proof.kind for proof in proofs} != {"container", "network", "volume"}
            or {proof.kind: proof.name for proof in proofs} != expected_names
        ):
            raise _WorkflowCleanupError(
                f"manual workflow cleanup required for {attempt_id}: "
                "owned resource proof is incomplete"
            )
        captured.append(proofs)
    for proofs in captured:
        try:
            cleanup_proved(proofs, workload=identity)
        except BaseException as exc:
            raise _WorkflowCleanupError(
                f"manual workflow cleanup required for {attempt_id}: "
                f"owned resource cleanup failed: {type(exc).__name__}"
            ) from None
    try:
        unchanged = operation_path.read_bytes() == operation_bytes
    except OSError:
        unchanged = False
    if not unchanged:
        raise _WorkflowCleanupError(
            f"manual workflow evidence changed during test teardown for {attempt_id}"
        )
    current = store.read_operation(attempt_id)
    if current is None or current.get("phase") != FixturePhase.UNCERTAIN.value:
        raise _WorkflowCleanupError(
            f"manual workflow evidence is not preserved for {attempt_id}"
        )


def _assert_no_fixture_lifecycle_evidence(location: Path) -> None:
    """Prove the fixture journal is absent or entirely empty without effects."""
    store = FixtureStore(location)
    try:
        operations = store.operation_paths()
        instances = store.instance_paths()
    except fixture_lifecycle.FixtureLifecycleError as exc:
        raise _WorkflowCleanupError(
            f"fixture journal cannot be inspected safely: {exc}"
        ) from None
    if operations or instances:
        raise _WorkflowCleanupError(
            "fixture lifecycle records require recovery before teardown"
        )
    root = location / "fixtures"
    try:
        info = root.lstat()
    except FileNotFoundError:
        return
    except OSError as exc:
        raise _WorkflowCleanupError(
            f"fixture lifecycle root cannot be inspected safely: {exc}"
        ) from None
    if (
        stat.S_ISLNK(info.st_mode)
        or not stat.S_ISDIR(info.st_mode)
        or info.st_mode & 0o077
    ):
        raise _WorkflowCleanupError("fixture lifecycle root is unsafe or malformed")
    try:
        entries = sorted(root.iterdir(), key=lambda item: item.name)
    except OSError as exc:
        raise _WorkflowCleanupError(
            f"fixture lifecycle root cannot be scanned safely: {exc}"
        ) from None
    for entry in entries:
        if entry.name not in {"operations", "instances", "private"}:
            raise _WorkflowCleanupError(
                "fixture lifecycle evidence requires recovery before teardown"
            )
        try:
            child_info = entry.lstat()
        except OSError as exc:
            raise _WorkflowCleanupError(
                f"fixture lifecycle directory cannot be inspected safely: {exc}"
            ) from None
        if (
            stat.S_ISLNK(child_info.st_mode)
            or not stat.S_ISDIR(child_info.st_mode)
            or child_info.st_mode & 0o077
        ):
            raise _WorkflowCleanupError(
                "fixture lifecycle directory is unsafe or malformed"
            )
        try:
            if any(entry.iterdir()):
                raise _WorkflowCleanupError(
                    "fixture lifecycle evidence requires recovery before teardown"
                )
        except OSError as exc:
            raise _WorkflowCleanupError(
                f"fixture lifecycle directory cannot be scanned safely: {exc}"
            ) from None


def _cleanup_completed_pre_verify_plan_stop(
    location: Path, *, expected_attempt_id: str | None = None,
) -> bool:
    """Allow only a proven completed blocked PLAN stop with no fixtures.

    Returns True when this exact P28-only condition is satisfied and the
    caller must not run fixture recovery. Returns False when the pinned
    execution is VERIFY so the existing strict cleanup path handles it.
    """
    state_file = location / "state.json"
    try:
        info = state_file.lstat()
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise _WorkflowCleanupError(
            f"workflow state cannot be inspected safely: {exc}"
        ) from None
    if (
        stat.S_ISLNK(info.st_mode)
        or not stat.S_ISREG(info.st_mode)
        or info.st_size > 1024 * 1024
    ):
        raise _WorkflowCleanupError("workflow state is unsafe or malformed")
    try:
        descriptor = os.open(
            state_file, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
        )
        try:
            raw = os.read(descriptor, 1024 * 1024 + 1)
        finally:
            os.close(descriptor)
        if len(raw) > 1024 * 1024:
            raise ValueError("state exceeds bound")
        state = json.loads(
            raw.decode("utf-8"), object_pairs_hook=_unique_json_object,
        )
    except (OSError, UnicodeError, ValueError, RecursionError):
        raise _WorkflowCleanupError(
            "workflow state cannot be inspected safely"
        ) from None
    if not isinstance(state, dict):
        raise _WorkflowCleanupError("workflow state is malformed")
    prs = state.get("prs")
    entry = prs.get("P1") if isinstance(prs, dict) else None
    if not isinstance(entry, dict):
        raise _WorkflowCleanupError(
            "workflow PR entry is missing or malformed"
        )
    execution = entry.get("execution")
    if not isinstance(execution, dict):
        raise _WorkflowCleanupError("workflow execution record is malformed")
    stage = execution.get("stage")
    if stage == "VERIFY":
        return False
    if stage != "PLAN":
        raise _WorkflowCleanupError(
            "workflow attempt stage is not a completed pre-VERIFY PLAN stop: "
            f"{stage}"
        )
    counter = entry.get("attempt_counter")
    if type(counter) is not int or counter < 1:
        raise _WorkflowCleanupError(
            "workflow attempt counter is missing or malformed"
        )
    attempt_id = execution.get("id")
    expected_id = f"P1-{counter:08d}"
    if (
        not workflow_attempt_id_valid(attempt_id)
        or attempt_id != expected_id
        or execution.get("pr_id") != "P1"
        or (
            expected_attempt_id is not None
            and attempt_id != expected_attempt_id
        )
    ):
        raise _WorkflowCleanupError(
            "workflow attempt identity conflicts with the completed PLAN attempt"
        )
    if execution.get("status") != "SUCCEEDED":
        raise _WorkflowCleanupError(
            "completed PLAN attempt status is not SUCCEEDED"
        )
    if entry.get("stage") != "STOPPED":
        raise _WorkflowCleanupError("completed PLAN attempt is not stopped")
    blocker = execution.get("planning_blocker")
    stopped_reason = entry.get("stopped_reason")
    if (
        not isinstance(blocker, str)
        or not blocker.startswith("PLANNING_BLOCKED:")
        or not isinstance(stopped_reason, str)
        or not stopped_reason.startswith("PLANNING_BLOCKED:")
    ):
        raise _WorkflowCleanupError(
            "completed PLAN stop evidence is missing or conflicting"
        )
    for key in (
        "fixture_verify_admission", PENDING_KEY, "fixture_verify_failure",
        "fixture_operation_claim", "fixture_operation",
        "fixture_pre_admission_failure",
    ):
        if key in execution:
            raise _WorkflowCleanupError(
                "VERIFY or fixture lifecycle evidence exists for the PLAN attempt"
            )
    launch_state = execution.get("launch_state")
    process = execution.get("process")
    if launch_state != "LAUNCHED" or not isinstance(process, dict):
        raise _WorkflowCleanupError(
            "saved planner process is missing or malformed"
        )
    status = process_status(process)
    if status != "EXITED":
        raise _WorkflowCleanupError(
            f"saved planner process is not proven exited: {status}"
        )
    verify_dir = location / "artifacts" / "P1" / f"verify-{attempt_id}"
    try:
        verify_dir.lstat()
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise _WorkflowCleanupError(
            "VERIFY evidence cannot be inspected safely"
        ) from exc
    else:
        raise _WorkflowCleanupError(
            "VERIFY artifacts exist for the stopped PLAN attempt"
        )
    audit_path = location / "attempts" / "P1" / f"{attempt_id}.json"
    try:
        audit_info = audit_path.lstat()
    except OSError:
        raise _WorkflowCleanupError(
            "PLAN attempt journal is missing or unreadable"
        ) from None
    if (
        stat.S_ISLNK(audit_info.st_mode)
        or not stat.S_ISREG(audit_info.st_mode)
        or audit_info.st_size > 1024 * 1024
    ):
        raise _WorkflowCleanupError(
            "PLAN attempt journal is unsafe or malformed"
        )
    result_status, step_stage, step_verdict = _public_attempt_step_result(
        location, "P1", attempt_id, require_current=True,
    )
    if (result_status, step_stage, step_verdict) != (
        "VALID", "PLAN", "BLOCKED",
    ):
        raise _WorkflowCleanupError(
            "completed PLAN step result does not agree with state and journal"
        )
    _assert_no_fixture_lifecycle_evidence(location)
    return True


def _cleanup_workflow_after_case(
    case: Path, child: subprocess.Popen[str] | None, *,
    expected_attempt_id: str | None = None, recover=None,
    quiesce_timeout: float = 10.0, state_dir: Path | None = None,
    allow_pre_verify_plan_stop: bool = False,
) -> None:
    """Stop the test child and recover only its pinned, proven-owned fixtures."""
    if child is not None:
        _terminate_workflow_child(child)
    location = state_dir if state_dir is not None else case / "state"
    if allow_pre_verify_plan_stop:
        if _cleanup_completed_pre_verify_plan_stop(
            location, expected_attempt_id=expected_attempt_id,
        ):
            return
    attempt_id, identity = _workflow_cleanup_target(
        case, expected_attempt_id=expected_attempt_id, state_dir=location,
    )
    if attempt_id is None:
        return
    store = FixtureStore(location)
    operation = store.read_operation(attempt_id)
    if operation is None:
        return
    if operation.get("phase") == FixturePhase.UNCERTAIN.value:
        _cleanup_proven_uncertain_workflow(
            store, operation, attempt_id, identity, quiesce_timeout,
        )
        return

    def quiesce(saved: object, _timeout: int) -> None:
        _quiesce_exact_identity(saved, quiesce_timeout)

    if recover is None:
        results = _recover_owned_e2e(
            location, operation_id=attempt_id, quiesce=quiesce,
        )
    else:
        results = recover(case, attempt_id, quiesce)
    if len(results) != 1 or results[0].operation_id != attempt_id:
        raise _WorkflowCleanupError(
            f"cleanup did not target the exact workflow operation {attempt_id}"
        )
    result = results[0]
    if not result.cleaned:
        raise _WorkflowCleanupError(
            f"manual workflow cleanup required for {attempt_id}: "
            f"phase={result.phase} code={result.code} "
            f"retained={list(result.retained_instance_ids)}"
        )
    try:
        cleaned = store.read_operation(attempt_id)
        if cleaned is None:
            raise _WorkflowCleanupError(
                f"cleaned workflow operation is missing: {attempt_id}"
            )
        validate_cleaned_operation(store, cleaned)
        records = []
        for instance_id in cleaned["instance_ids"]:
            record = store.read_instance(instance_id)
            if record is None:
                raise _WorkflowCleanupError(
                    f"cleaned workflow instance record is missing: {instance_id}"
                )
            records.append(record)
    except fixture_lifecycle.FixtureLifecycleError as exc:
        raise _WorkflowCleanupError(
            f"cleaned workflow evidence is invalid for {attempt_id}: {exc}"
        ) from None
    if identity is not None and process_status(identity) != "EXITED":
        raise _WorkflowCleanupError(
            f"workflow process remains {process_status(identity)} for {attempt_id}"
        )
    for record in records:
        if record.get("provider") != "podman-compose":
            continue
        try:
            _assert_owned_resources_absent(record)
        except BaseException as exc:
            raise _WorkflowCleanupError(
                f"owned resource absence check failed for {attempt_id}: {exc}"
            ) from None


def _workflow_fresh(case: Path, repo, checks: list[str]):
    specs = {"rustfs": spec_for("rustfs", export_prefix="RUSTFS_")}
    return _fresh_owned_workflow(
        case, repo, specs, None, checks, ["rustfs"],
    )


def _wait_exited(identity: object, timeout: float = 120.0) -> None:
    deadline = time.monotonic() + timeout
    while process_status(identity) != "EXITED":
        if time.monotonic() >= deadline:
            raise AssertionError(f"timed out waiting for process exit: {identity}")
        time.sleep(0.05)


def _forget_worktree(
    repo_root: Path, name: str, *, worktree: Path | None = None,
) -> None:
    wt = worktree if worktree is not None else repo_root.parent / "state" / "worktrees" / name
    if wt.exists():
        subprocess.run(
            ["git", "-C", str(repo_root), "worktree", "remove", "--force", str(wt)],
            capture_output=True,
        )


def test_h8_workflow_code_and_fresh_ordered_verify_two_owned_fixtures(tmp_path, monkeypatch):
    assert_runtime()
    _patch_scope(monkeypatch)
    case = tmp_path / "h8"
    case.mkdir()
    repo = make_repo(case)
    specs = {
        "rustfs": spec_for("rustfs", export_prefix="RUSTFS_"),
        "edge": spec_for("edge", export_prefix="EDGE_"),
    }
    provider = PodmanComposeFixtureProvider(runner=SubprocessPodmanRunner())
    secrets = _capture_generated_secrets(provider)
    runtime = _owned_runtime(case, repo, provider)
    receipts = _private_receipt_dir(case / "native-receipts")
    probe_receipt = receipts / "probe.jsonl"
    code_receipt_path = receipts / "code.json"
    cli = write_owned_coding_cli(case / "owned-native-coding-cli")
    coder = PiAdapter(
        provider="test-provider", model="test-model",
        executable=str(cli), reasoning_effort="high",
    )
    monkeypatch.setenv(PROBE_RECEIPT_ENV, str(probe_receipt))
    monkeypatch.setenv(CHILD_RECEIPT_ENV, str(code_receipt_path))
    monkeypatch.setenv(CODING_PHASE_ENV, "code")
    monkeypatch.setenv(CODING_ORDINAL_ENV, "0")
    monkeypatch.setenv(FIXTURE_SPECS_ENV, json.dumps([
        {"fixture_id": "rustfs", "prefix": "RUSTFS_"},
        {"fixture_id": "edge", "prefix": "EDGE_"},
    ], sort_keys=True))
    monkeypatch.setenv(
        "CODEGRINDER_CHECK_ARTIFACT_DIR", str(case / "stale-check-artifacts"),
    )
    first_bucket = case / "rustfs-bucket"
    second_bucket = case / "edge-bucket"
    first_result = case / "rustfs-result"
    second_result = case / "edge-result"
    sequence = case / "check-sequence"
    first_script = _s3_script(
        case / "check-rustfs.py", "RUSTFS_", result=first_result,
        sequence=sequence, label="1", bucket_observation=first_bucket,
    )
    second_script = _s3_script(
        case / "check-edge.py", "EDGE_", result=second_result,
        sequence=sequence, label="2", bucket_observation=second_bucket,
    )
    checks = [f"{sys.executable} {first_script}", f"{sys.executable} {second_script}"]
    settings = CodingSettings(backoff=BackoffSettings(enabled=False))
    orchestrator = _workflow_orchestrator(
        case, repo, specs, runtime, coder, checks, ["rustfs", "edge"],
        coding_settings=settings,
    )
    coding_id = _begin(orchestrator, repo.root, "CODE")
    with engine.single_runner(case / "state"):
        code_result = orchestrator._coding(repo.root, "P1", "code", "implement")
    code_attempt = orchestrator.entry("P1")["execution"]
    _finish(orchestrator)
    assert code_result.adapter == "pi"
    assert code_result.attempt_id == coding_id
    assert verified_report(
        code_result, orchestrator.artifact("P1"), pr_id="P1", phase="code",
        fixup_number=0, attempt_id=coding_id,
    ) == "Fixture coding completed."
    store = FixtureStore(case / "state")
    coding_op = store.read_operation(coding_id)
    assert coding_op is not None
    coding_records = [store.read_instance(item) for item in coding_op["instance_ids"]]
    assert all(record is not None for record in coding_records)
    _assert_owned_operation_records(
        coding_op, coding_records, ["rustfs", "edge"], stage="CODE",
    )
    for record in coding_records:
        _assert_owned_resources_absent(record)
    code_receipt = json.loads(code_receipt_path.read_text(encoding="utf-8"))
    _assert_owned_child_receipt(
        code_receipt, coding_records, phase="code", ordinal=0,
    )
    _assert_child_process_binding(code_receipt, coding_op, code_attempt)
    probes = _read_jsonl_receipt(probe_receipt)
    assert len(probes) == 2
    assert [probe["phase"] for probe in probes] == ["probe", "probe"]
    assert [probe["request_path"] for probe in probes] == ["/health", "/health"]
    assert [probe["endpoint_identity"] for probe in probes] == [
        _owned_endpoint(record) for record in coding_records
    ]
    assert all(probe["status"] == 200 for probe in probes)
    assert all(len(probe["fixture_exports_absent"]) == 10 for probe in probes)
    assert all(all(probe["fixture_exports_absent"].values()) for probe in probes)
    assert all(all(probe["probe_controls_present"].values()) for probe in probes)
    assert all(probe["artifact_directory_absent"] is True for probe in probes)
    code_observations = [item["bucket"] for item in code_receipt["fixtures"]]
    assert len(set(code_observations)) == 2
    with pytest.raises(AssertionError, match="owned bucket mismatch"):
        _assert_owned_bucket_binding(coding_records[0], code_observations[1])

    verify_id = _begin(orchestrator, repo.root, "VERIFY")
    _verify(orchestrator, repo.root)
    verify_attempt = orchestrator.entry("P1")["execution"]
    _finish(orchestrator)
    assert orchestrator.entry("P1")["stage"] == "PUBLISH"
    assert orchestrator.entry("P1")["latest_verify_attempt"] == verify_id
    verify_op = store.read_operation(verify_id)
    assert verify_op is not None
    verify_records = [store.read_instance(item) for item in verify_op["instance_ids"]]
    assert all(record is not None for record in verify_records)
    _assert_owned_operation_records(
        verify_op, verify_records, ["rustfs", "edge"], stage="VERIFY",
    )
    assert verify_attempt["id"] == verify_id
    assert verify_attempt["launch_state"] == "LAUNCHED"
    assert verify_attempt["process"] == verify_op["workload"]["process"]
    for record in verify_records:
        _assert_owned_resources_absent(record)
    assert sequence.read_text(encoding="utf-8") == "12"
    assert first_result.read_text(encoding="utf-8") in ("200", "204")
    assert second_result.read_text(encoding="utf-8") in ("200", "204")
    first_observed_bucket = first_bucket.read_text(encoding="utf-8")
    second_observed_bucket = second_bucket.read_text(encoding="utf-8")
    _assert_owned_bucket_binding(
        verify_records[0], first_observed_bucket, prior_record=coding_records[0],
    )
    _assert_owned_bucket_binding(
        verify_records[1], second_observed_bucket, prior_record=coding_records[1],
    )
    with pytest.raises(AssertionError, match="owned bucket mismatch"):
        _assert_owned_bucket_binding(
            verify_records[0], second_observed_bucket, prior_record=coding_records[0],
        )
    all_instance_ids = [
        record["instance_id"] for record in [*coding_records, *verify_records]
    ]
    assert len(set(all_instance_ids)) == 4
    assert len({
        *code_observations, first_observed_bucket, second_observed_bucket,
    }) == 4
    assert verify_op["operation_id"] == verify_id
    assert verify_id != coding_id
    for record in verify_records:
        assert record["instance_id"] not in coding_op["instance_ids"]
        assert "cg-" + record["instance_id"] not in code_observations
    verify_dir = case / "state" / "artifacts" / "P1" / f"verify-{verify_id}"
    for index in (0, 1):
        metadata = json.loads(
            (verify_dir / f"check-{index}.json").read_text(encoding="utf-8")
        )
        assert metadata["index"] == index
        assert metadata["classification"] == "PASS"
        assert metadata["exit_code"] == 0
    assert len(secrets) == 8
    assert len(set(secrets)) == 8
    _assert_secrets_not_persisted(secrets, case / "state", receipts)
    for path in (probe_receipt, code_receipt_path):
        assert path.stat().st_mode & 0o077 == 0


def test_h9_verify_negative_replan_fixup_and_fresh_verify(tmp_path, monkeypatch):
    assert_runtime()
    _patch_scope(monkeypatch)
    case = tmp_path / "h9"
    case.mkdir()
    repo = make_repo(case)
    spec = spec_for("rustfs", export_prefix="RUSTFS_")
    specs = {"rustfs": spec}
    counter = case / "verify-counter"
    check_records = case / "verify-records.jsonl"
    check_script = _s3_negative_then_pass_script(
        case / "check.py", "RUSTFS_", counter=counter, records=check_records,
        failure_stderr="AssertionError: initial negative check\n",
    )
    checks = [f"{sys.executable} {check_script}"]
    receipts = _private_receipt_dir(case / "native-receipts")
    probe_receipt = receipts / "probe.jsonl"
    code_receipt_path = receipts / "code.json"
    fixup_receipt_path = receipts / "fixup.json"
    cli = write_owned_coding_cli(case / "owned-native-coding-cli")
    monkeypatch.setenv(PROBE_RECEIPT_ENV, str(probe_receipt))
    monkeypatch.setenv(FIXTURE_SPECS_ENV, json.dumps([
        {"fixture_id": "rustfs", "prefix": "RUSTFS_"},
    ], sort_keys=True))
    monkeypatch.setenv(CHILD_RECEIPT_ENV, str(code_receipt_path))
    monkeypatch.setenv(CODING_PHASE_ENV, "code")
    monkeypatch.setenv(CODING_ORDINAL_ENV, "0")
    monkeypatch.setenv(
        "CODEGRINDER_CHECK_ARTIFACT_DIR", str(case / "stale-check-artifacts"),
    )
    provider = PodmanComposeFixtureProvider(runner=SubprocessPodmanRunner())
    secrets = _capture_generated_secrets(provider)
    runtime = _owned_runtime(case, repo, provider)
    settings = CodingSettings(backoff=BackoffSettings(enabled=False))
    coder = PiAdapter(
        provider="test-provider", model="test-model",
        executable=str(cli), reasoning_effort="high",
    )
    orchestrator = _workflow_orchestrator(
        case, repo, specs, runtime, coder, checks, ["rustfs"],
        coding_settings=settings,
    )
    plan1 = ("## Scope\n" + "Initial approved plan detail. " * 20 +
             "\n## Steps\n1. implement\n## Tests\n- tests\n"
             "## Decision Matrix\n| D | yes |\n## Stop Conditions\nSTOP\n")
    orchestrator._persist_handoff("P1", "plan.md", (plan1 + "\n").encode("utf-8"))
    orchestrator.entry("P1")["active_plan"] = "plan.md"
    orchestrator.save()
    code_id = _begin(orchestrator, repo.root, "CODE")
    with engine.single_runner(case / "state"):
        code_result = orchestrator._coding(repo.root, "P1", "code", "implement")
    code_attempt = orchestrator.entry("P1")["execution"]
    _finish(orchestrator)
    assert code_result.adapter == "pi" and code_result.attempt_id == code_id
    assert verified_report(
        code_result, orchestrator.artifact("P1"), pr_id="P1", phase="code",
        fixup_number=0, attempt_id=code_id,
    ) == "Fixture coding completed."
    store = FixtureStore(case / "state")
    coding_op = store.read_operation(code_id)
    assert coding_op is not None
    coding_record = store.read_instance(coding_op["instance_ids"][0])
    assert coding_record is not None
    _assert_owned_operation_records(
        coding_op, [coding_record], ["rustfs"], stage="CODE",
    )
    _assert_owned_resources_absent(coding_record)
    code_receipt = json.loads(code_receipt_path.read_text(encoding="utf-8"))
    _assert_owned_child_receipt(
        code_receipt, [coding_record], phase="code", ordinal=0,
    )
    _assert_child_process_binding(code_receipt, coding_op, code_attempt)
    code_entry = orchestrator.entry("P1")
    code_admissions = [
        item for item in code_entry["step_attempt_admissions"]
        if item["attempt_id"] == code_id
    ]
    assert len(code_admissions) == 1
    assert code_admissions[0]["agent_identity"] == coder.identity()
    assert code_entry["step_attempt_counts"]["code"] == 1
    assert code_entry["latest_coding_attempt"] == code_id
    probes = _read_jsonl_receipt(probe_receipt)
    assert len(probes) == 1
    assert probes[0]["status"] == 200
    assert probes[0]["request_path"] == "/health"
    assert probes[0]["endpoint_identity"] == _owned_endpoint(coding_record)
    assert all(probes[0]["fixture_exports_absent"].values())
    assert all(probes[0]["probe_controls_present"].values())
    assert probes[0]["artifact_directory_absent"] is True

    orchestrator.transition("P1", "VERIFY", "code done")
    verify_one = _begin(orchestrator, repo.root, "VERIFY")
    _verify(orchestrator, repo.root)
    _finish(orchestrator)
    assert orchestrator.entry("P1")["stage"] == "REPLAN"
    verify_one_entry = orchestrator.entry("P1")
    assert not any(
        item.get("verdict") == "CHECKS_PASSED"
        for item in verify_one_entry.get("step_results", [])
    )
    assert all(
        item.get("to") != "PUBLISH" for item in verify_one_entry.get("history", [])
    )
    verify_one_op = store.read_operation(verify_one)
    assert verify_one_op is not None
    verify_one_record = store.read_instance(verify_one_op["instance_ids"][0])
    assert verify_one_record is not None
    _assert_owned_operation_records(
        verify_one_op, [verify_one_record], ["rustfs"], stage="VERIFY",
    )
    _assert_owned_resources_absent(verify_one_record)
    first_records = _read_jsonl_receipt(check_records)
    assert len(first_records) == 1
    assert first_records[0]["attempt"] == 1
    assert first_records[0]["status"] in (200, 204)
    _assert_owned_bucket_binding(
        verify_one_record, first_records[0]["bucket"], prior_record=coding_record,
    )
    assert counter.read_text(encoding="utf-8") == "1"
    feedback_path = orchestrator.artifact("P1") / "feedback-1.json"
    feedback_bytes = feedback_path.read_bytes()
    feedback = json.loads(feedback_bytes)
    assert feedback["source"] == "deterministic_checks"
    assert feedback["previous_plan"] == "plan.md"
    assert feedback["findings"][0]["id"] == "CHECK-0"
    plan_bytes = (orchestrator.artifact("P1") / "plan.md").read_bytes()
    assert orchestrator.entry("P1")["handoff_artifacts"]["plan.md"] == _pin(plan_bytes)
    assert orchestrator.entry("P1")["handoff_artifacts"]["feedback-1.json"] == _pin(
        feedback_bytes
    )
    before = orchestrator.entry("P1")
    admissions_before = json.loads(json.dumps(before["step_attempt_admissions"]))
    results_before = json.loads(json.dumps(before["step_results"]))
    history_before = json.loads(json.dumps(before["history"]))
    handoffs_before = json.loads(json.dumps(before["handoff_artifacts"]))
    counts_before = json.loads(json.dumps(before["step_attempt_counts"]))
    # Fresh orchestrator from disk preserves all prior correction evidence.
    fresh_provider = PodmanComposeFixtureProvider(runner=SubprocessPodmanRunner())
    fresh_secrets = _capture_generated_secrets(fresh_provider)
    fresh = _workflow_orchestrator(
        case, repo, specs,
        _owned_runtime(case, repo, fresh_provider),
        PiAdapter(
            provider="test-provider", model="test-model",
            executable=str(cli), reasoning_effort="high",
        ),
        checks, ["rustfs"], coding_settings=settings,
    )
    restored = fresh.entry("P1")
    assert restored["step_attempt_admissions"] == admissions_before
    assert restored["step_results"] == results_before
    assert restored["history"] == history_before
    assert restored["handoff_artifacts"] == handoffs_before
    assert restored["step_attempt_counts"] == counts_before
    assert restored["active_feedback"] == "feedback-1.json"
    assert feedback_path.read_bytes() == feedback_bytes
    assert (fresh.artifact("P1") / "plan.md").read_bytes() == plan_bytes
    restored_verify_one_op = store.read_operation(verify_one)
    assert restored_verify_one_op == verify_one_op
    assert restored_verify_one_op["phase"] == FixturePhase.CLEANED.value
    _assert_owned_resources_absent(verify_one_record)
    assert len(_read_jsonl_receipt(check_records)) == 1

    plan2 = ("## Scope\n" + "Revised correction plan detail. " * 20 +
             "\n## Steps\n1. fix\n## Tests\n- tests\n"
             "## Decision Matrix\n| D | yes |\n## Stop Conditions\nSTOP\n")
    plan2_bytes = (plan2 + "\n").encode("utf-8")
    fresh._persist_handoff("P1", "plan-fixup-1.md", plan2_bytes)
    fresh.entry("P1")["active_plan"] = "plan-fixup-1.md"
    fresh.save()
    fresh._begin_attempt("P1", "REPLAN")
    fresh._capture_baseline("P1", repo.root)
    fresh._record_step_result("P1", stage="REPLAN", outcome="POSITIVE", verdict="READY")
    fresh.transition("P1", "CODE_FIXUP", "replanned")
    fresh._finish_attempt("P1", "SUCCEEDED")
    fixup_id = fresh.entry("P1")["execution"]["id"]
    fresh._begin_attempt("P1", "CODE_FIXUP")
    fresh._capture_baseline("P1", repo.root)
    fixup_attempt = fresh.entry("P1")["execution"]["id"]
    monkeypatch.setenv(CHILD_RECEIPT_ENV, str(fixup_receipt_path))
    monkeypatch.setenv(CODING_PHASE_ENV, "fixup")
    monkeypatch.setenv(CODING_ORDINAL_ENV, "1")
    with engine.single_runner(case / "state"):
        fixup_result = fresh._coding(repo.root, "P1", "fixup", "fix the failed check")
    fixup_attempt_record = fresh.entry("P1")["execution"]
    fresh._finish_attempt("P1", "SUCCEEDED")
    assert fixup_result.adapter == "pi" and fixup_result.attempt_id == fixup_attempt
    assert verified_report(
        fixup_result, fresh.artifact("P1"), pr_id="P1", phase="fixup",
        fixup_number=1, attempt_id=fixup_attempt,
    ) == "Fixture coding completed."
    fixup_op = store.read_operation(fixup_attempt)
    assert fixup_op is not None
    fixup_record = store.read_instance(fixup_op["instance_ids"][0])
    assert fixup_record is not None
    _assert_owned_operation_records(
        fixup_op, [fixup_record], ["rustfs"], stage="CODE_FIXUP",
    )
    _assert_owned_resources_absent(fixup_record)
    fixup_receipt = json.loads(fixup_receipt_path.read_text(encoding="utf-8"))
    _assert_owned_child_receipt(
        fixup_receipt, [fixup_record], phase="fixup", ordinal=1,
    )
    _assert_child_process_binding(fixup_receipt, fixup_op, fixup_attempt_record)
    assert fixup_receipt["pid"] != code_receipt["pid"]
    assert fixup_attempt != code_id
    assert fixup_attempt != fixup_id
    assert fixup_record["instance_id"] != coding_record["instance_id"]
    assert counter.read_text(encoding="utf-8") == "1"
    assert len(_read_jsonl_receipt(check_records)) == 1
    probes = _read_jsonl_receipt(probe_receipt)
    assert len(probes) == 2
    assert [probe["endpoint_identity"] for probe in probes] == [
        _owned_endpoint(coding_record), _owned_endpoint(fixup_record),
    ]
    assert all(probe["status"] == 200 for probe in probes)
    assert all(probe["request_path"] == "/health" for probe in probes)
    assert all(all(probe["fixture_exports_absent"].values()) for probe in probes)
    assert all(all(probe["probe_controls_present"].values()) for probe in probes)
    assert all(probe["artifact_directory_absent"] is True for probe in probes)
    fixup_entry = fresh.entry("P1")
    fixup_admissions = [
        item for item in fixup_entry["step_attempt_admissions"]
        if item["attempt_id"] == fixup_attempt
    ]
    assert len(fixup_admissions) == 1
    assert fixup_admissions[0]["agent_identity"] == fresh.coder.identity()
    code_after = [
        item for item in fixup_entry["step_attempt_admissions"]
        if item["attempt_id"] == code_id
    ]
    assert code_after == [
        item for item in admissions_before
        if item["attempt_id"] == code_id
    ]
    assert fixup_entry["step_attempt_counts"]["code"] == 2
    assert fixup_entry["latest_coding_attempt"] == fixup_attempt
    assert fixup_entry["handoff_artifacts"]["plan-fixup-1.md"] == _pin(plan2_bytes)

    fresh.transition("P1", "VERIFY", "fixup done")
    fresh._begin_attempt("P1", "VERIFY")
    fresh._capture_baseline("P1", repo.root)
    verify_two = fresh.entry("P1")["execution"]["id"]
    with engine.single_runner(case / "state"):
        fresh.verify(fresh.config["prs"][0], repo.root)
    fresh._finish_attempt("P1", "SUCCEEDED")
    assert fresh.entry("P1")["stage"] == "PUBLISH"
    assert fresh.entry("P1")["latest_verify_attempt"] == verify_two
    assert len({code_id, verify_one, fixup_id, fixup_attempt, verify_two}) == 5
    assert fresh.entry("P1")["step_attempt_counts"]["code"] == 2
    assert feedback_path.read_bytes() == feedback_bytes
    assert (fresh.artifact("P1") / "plan.md").read_bytes() == plan_bytes
    assert counter.read_text(encoding="utf-8") == "12"
    verify_two_op = store.read_operation(verify_two)
    assert verify_two_op is not None
    verify_two_record = store.read_instance(verify_two_op["instance_ids"][0])
    assert verify_two_record is not None
    _assert_owned_operation_records(
        verify_two_op, [verify_two_record], ["rustfs"], stage="VERIFY",
    )
    _assert_owned_resources_absent(verify_two_record)
    verify_records = _read_jsonl_receipt(check_records)
    assert len(verify_records) == 2
    assert [item["attempt"] for item in verify_records] == [1, 2]
    assert all(item["status"] in (200, 204) for item in verify_records)
    _assert_owned_bucket_binding(
        verify_one_record, verify_records[0]["bucket"], prior_record=coding_record,
    )
    _assert_owned_bucket_binding(
        verify_two_record, verify_records[1]["bucket"], prior_record=fixup_record,
    )
    assert len({
        coding_record["instance_id"], verify_one_record["instance_id"],
        fixup_record["instance_id"], verify_two_record["instance_id"],
    }) == 4
    assert len({verify_records[0]["bucket"], verify_records[1]["bucket"]}) == 2
    assert verify_one_record["instance_id"] != verify_two_record["instance_id"]
    for attempt_id in (code_id, verify_one, fixup_attempt, verify_two):
        operation = store.read_operation(attempt_id)
        assert operation is not None and operation["phase"] == FixturePhase.CLEANED.value
        record = store.read_instance(operation["instance_ids"][0])
        assert record is not None
        _assert_owned_operation_records(
            operation, [record], ["rustfs"], stage=operation["stage"],
        )
        _assert_owned_resources_absent(record)
    all_secrets = secrets + fresh_secrets
    assert len(all_secrets) == 8
    assert len(set(all_secrets)) == 8
    _assert_secrets_not_persisted(all_secrets, case / "state", receipts)
    for path in (probe_receipt, code_receipt_path, fixup_receipt_path):
        assert path.stat().st_mode & 0o077 == 0


def test_h10_cancellation_before_and_after_launch(tmp_path):
    assert_runtime()
    before_case = tmp_path / "before"
    repo, state, store, operation, record = _crash_owned_e2e(
        before_case, "before_admission", operation_id="H10-BEFORE",
    )
    assert operation["phase"] == FixturePhase.READY.value
    assert operation["workload"] == {"launched": False, "process": None}
    results = _recover_owned_e2e(state)
    assert results[0].cleaned
    assert store.read_operation("H10-BEFORE")["phase"] == FixturePhase.CLEANED.value
    cleanup_proved(capture_provider_proofs(record))

    after_case = tmp_path / "after"
    repo2, state2, store2, operation2, record2 = _crash_owned_e2e(
        after_case, "active_workload", operation_id="H10-AFTER",
    )
    identity = operation2["workload"]["process"]
    assert operation2["phase"] == FixturePhase.ACTIVE.value
    assert process_status(identity) == "ACTIVE"
    proofs = capture_provider_proofs(record2)
    # Positive ownership control: active workload refuses cleanup/destruction.
    retained = _recover_owned_e2e(state2)
    assert not retained[0].cleaned
    assert retained[0].phase == FixturePhase.ACTIVE.value
    assert process_status(identity) == "ACTIVE"
    assert store2.read_operation("H10-AFTER")["phase"] == FixturePhase.ACTIVE.value
    for proof in proofs:
        assert exists(proof.kind, proof.name) == 0
    # Independent cancellation of the real child group, then fresh recovery.
    try:
        os.killpg(identity["pid"], signal.SIGKILL)
    except ProcessLookupError:
        pass
    _wait_exited(identity)
    cleaned = _recover_owned_e2e(state2)
    assert cleaned[0].cleaned
    assert store2.read_operation("H10-AFTER")["phase"] == FixturePhase.CLEANED.value
    cleanup_proved(capture_provider_proofs(store2.read_instance(
        operation2["instance_ids"][0]
    )), workload=identity)


def test_h11_crash_restart_boundaries_and_foreign_control(tmp_path, monkeypatch):
    assert_runtime()
    _patch_scope(monkeypatch)
    faults = (
        "before_create_volume",
        "after_create_volume",
        "before_handle",
        "after_operation_ready",
        "before_remove_container",
        "after_remove_container",
        "before_remove_network",
        "after_remove_network",
        "before_remove_volume",
        "after_remove_volume",
        "before_cleanup_write",
    )
    for fault in faults:
        case = tmp_path / fault
        _, state, store, operation, record = _crash_owned_e2e(
            case, fault, operation_id=f"H11-{fault}",
        )
        assert operation["phase"] != FixturePhase.CLEANED.value
        results = _recover_owned_e2e(state)
        assert results[0].cleaned, (fault, results[0])
        cleaned = store.read_operation(f"H11-{fault}")
        assert cleaned is not None and cleaned["phase"] == FixturePhase.CLEANED.value
        cleanup_proved(capture_provider_proofs(record))

    # Foreign resources must remain untouched by owned recovery.
    foreign_case = tmp_path / "foreign"
    _, foreign_state, foreign_store, _, foreign_record = _crash_owned_e2e(
        foreign_case, "after_operation_ready", operation_id="H11-FOREIGN",
    )
    suffix = unique_suffix()
    foreign_volume = create_test_resource("volume", f"cg-foreign-{suffix}")
    foreign_network = create_test_resource("network", f"cg-foreign-{suffix}")
    try:
        results = _recover_owned_e2e(foreign_state)
        assert results[0].cleaned
        assert exists("volume", foreign_volume.name) == 0
        assert exists("network", foreign_network.name) == 0
        assert foreign_store.read_operation("H11-FOREIGN")["phase"] == FixturePhase.CLEANED.value
        cleanup_proved(capture_provider_proofs(foreign_record))
    finally:
        cleanup_proved([foreign_volume, foreign_network])

    # LAUNCHING before a durable process identity is retained as UNKNOWN.
    unbound_case = tmp_path / "unbound"
    marker = unbound_case / "launch-marker"
    _, unbound_state, unbound_store, unbound_op, unbound_record = _crash_owned_e2e(
        unbound_case, "after_launch_before_binding",
        operation_id="H11-UNBOUND", launch_marker=marker,
    )
    assert unbound_op["phase"] == FixturePhase.LAUNCHING.value
    assert marker.exists()
    unbound_identity = json.loads(marker.read_text())
    try:
        results = _recover_owned_e2e(unbound_state)
        assert not results[0].cleaned
        assert results[0].code == "FIXTURE_WORKLOAD_UNKNOWN"
        kept = unbound_store.read_operation("H11-UNBOUND")
        assert kept is not None and kept["phase"] == FixturePhase.LAUNCHING.value
        assert kept["workload"] == {"launched": False, "process": None}
        for proof in capture_provider_proofs(unbound_record):
            assert exists(proof.kind, proof.name) == 0
    finally:
        try:
            os.killpg(unbound_identity["pid"], signal.SIGKILL)
        except ProcessLookupError:
            pass
        _wait_exited(unbound_identity)
        cleanup_proved(capture_provider_proofs(unbound_record), workload=unbound_identity)

    # Workflow-owned LAUNCHING after identity and result boundaries.
    check_marker = tmp_path / "h11-result-marker"
    check_count = tmp_path / "h11-result-count"
    check_script = tmp_path / "h11-check.py"
    check_script.write_text("\n".join([
        "import os, pathlib, sys",
        f"count = pathlib.Path({str(check_count)!r})",
        "count.write_text(str(int(count.read_text()) + 1) if count.exists() else '1')",
        f"pathlib.Path({str(check_marker)!r}).write_text('started')",
        "assert os.environ.get('RUSTFS_BUCKET', '').startswith('cg-')",
        "print('ok')",
    ]) + "\n")
    checks = [f"{sys.executable} {check_script}"]
    launch_case = tmp_path / "launch-identity"
    repo = make_repo(launch_case)
    _write_workflow_child_case(launch_case, repo, checks)
    child = _run_workflow_child(launch_case, "after_launch_identity")
    assert_crash_child_reached_hook(
        child, "after_launch_identity",
        diagnostic_path=getattr(child, "child_diagnostic_path", None),
    )
    launch_state = json.loads((launch_case / "state" / "state.json").read_text())
    launch_attempt = launch_state["prs"]["P1"]["execution"]
    launch_store = FixtureStore(launch_case / "state")
    launch_op = launch_store.read_operation(launch_attempt["id"])
    assert launch_op is not None and launch_op["phase"] == FixturePhase.LAUNCHING.value
    _wait_exited(launch_attempt["process"])
    fresh = _workflow_fresh(launch_case, repo, checks)
    with engine.single_runner(launch_case / "state"):
        with pytest.raises(engine.StopWorkflow, match="RECOVERY_VERIFY_RESULT_UNPROVEN"):
            RecoveryCoordinator(fresh).reconcile()
    assert launch_store.read_operation(launch_attempt["id"])["phase"] == FixturePhase.CLEANED.value
    assert check_count.read_text() == "1"
    assert fresh.entry("P1")["stage"] == "VERIFY"

    admission_case = tmp_path / "admission-boundary"
    admission_repo = make_repo(admission_case)
    admission_marker = tmp_path / "h11-admission-marker"
    admission_script = tmp_path / "h11-admission-check.py"
    admission_script.write_text(
        "import pathlib\n"
        f"pathlib.Path({str(admission_marker)!r}).write_text('ran')\n"
        "print('ok')\n"
    )
    admission_checks = [f"{sys.executable} {admission_script}"]
    _write_workflow_child_case(admission_case, admission_repo, admission_checks)
    child = _run_workflow_child(admission_case, "after_admission_before_launch")
    assert_crash_child_reached_hook(
        child, "after_admission_before_launch",
        diagnostic_path=getattr(child, "child_diagnostic_path", None),
    )
    admission_state = json.loads((admission_case / "state" / "state.json").read_text())
    admission_try = admission_state["prs"]["P1"]["execution"]
    admission_id = admission_try["id"]
    admission_store = FixtureStore(admission_case / "state")
    admission_op = admission_store.read_operation(admission_id)
    assert admission_op is not None and admission_op["phase"] == FixturePhase.READY.value
    assert admission_try["launch_state"] == "LAUNCHING"
    admission_fresh = _workflow_fresh(admission_case, admission_repo, admission_checks)
    with engine.single_runner(admission_case / "state"):
        RecoveryCoordinator(admission_fresh).reconcile()
    admission_entry = admission_fresh.entry("P1")
    assert admission_entry["stage"] == "VERIFY"
    assert admission_entry["execution"]["status"] == "INTERRUPTED"
    assert admission_entry["execution"]["recovery"]["decision"] == "SAFE_STEP_RETRY"
    assert admission_store.read_operation(admission_id)["phase"] == FixturePhase.CLEANED.value
    assert not admission_marker.exists()

    result_case = tmp_path / "result-boundary"
    result_repo = make_repo(result_case)
    result_marker = tmp_path / "h11-pending-marker"
    result_count = tmp_path / "h11-pending-count"
    result_script = tmp_path / "h11-pending-check.py"
    result_script.write_text("\n".join([
        "import pathlib",
        f"count = pathlib.Path({str(result_count)!r})",
        "count.write_text(str(int(count.read_text()) + 1) if count.exists() else '1')",
        f"pathlib.Path({str(result_marker)!r}).write_text('started')",
        "print('ok')",
    ]) + "\n")
    result_checks = [f"{sys.executable} {result_script}"]
    _write_workflow_child_case(result_case, result_repo, result_checks)
    child = _run_workflow_child(result_case, "after_pending_before_cleanup")
    assert_crash_child_reached_hook(
        child, "after_pending_before_cleanup",
        diagnostic_path=getattr(child, "child_diagnostic_path", None),
    )
    fresh_result = _workflow_fresh(result_case, result_repo, result_checks)
    with engine.single_runner(result_case / "state"):
        RecoveryCoordinator(fresh_result).reconcile()
    assert fresh_result.entry("P1")["stage"] == "PUBLISH"
    assert result_count.read_text() == "1"
    result_state = json.loads((result_case / "state" / "state.json").read_text())
    result_id = result_state["prs"]["P1"]["execution"]["id"]
    result_store = FixtureStore(result_case / "state")
    result_op = result_store.read_operation(result_id)
    assert result_op is not None and result_op["phase"] == FixturePhase.CLEANED.value
    cleanup_proved(capture_provider_proofs(result_store.read_instance(
        result_op["instance_ids"][0]
    )))
    _forget_worktree(repo.root, "P1")
    _forget_worktree(admission_repo.root, "P1")
    _forget_worktree(result_repo.root, "P1")


def test_h12_verify_result_recovery_and_altered_evidence(tmp_path):
    assert_runtime()
    def _run_case(name: str, *, negative: bool, tamper: str | None = None):
        case = tmp_path / name
        case.mkdir()
        repo = make_repo(case)
        records = case / "records"
        count = case / "count"
        source = case / "check.py"
        if negative:
            script = "\n".join([
                "import os, pathlib, sys",
                f"counter = pathlib.Path({str(count)!r})",
                "counter.write_text(str(int(counter.read_text()) + 1) if counter.exists() else '1')",
                "assert os.environ.get('RUSTFS_BUCKET', '').startswith('cg-')",
                "sys.stderr.write('AssertionError: expected negative verify\\n')",
                "sys.exit(1)",
            ]) + "\n"
            source.write_text(script)
            checks = [f"{sys.executable} {source}"]
        else:
            _s3_record_script(source, "RUSTFS_", records)
            count.write_text("1")
            checks = [f"{sys.executable} {source}"]
        _write_workflow_child_case(case, repo, checks)
        child = _run_workflow_child(case, "after_pending_before_cleanup")
        assert_crash_child_reached_hook(
            child, "after_pending_before_cleanup",
            diagnostic_path=getattr(child, "child_diagnostic_path", None),
        )
        state_file = case / "state" / "state.json"
        state = json.loads(state_file.read_text())
        rec = state["prs"]["P1"]["execution"]
        attempt_id = rec["id"]
        if not negative:
            observations = [json.loads(line) for line in records.read_text().splitlines()]
            assert len(observations) == 1
            assert observations[0]["status"] in (200, 204)
        if tamper == "missing_pending":
            rec.pop(PENDING_KEY)
            state_file.write_text(json.dumps(state, sort_keys=True, indent=2) + "\n")
            audit = case / "state" / "attempts" / "P1" / f"{attempt_id}.json"
            data = json.loads(audit.read_text())
            data.pop(PENDING_KEY)
            audit.write_text(json.dumps(data, sort_keys=True, indent=2) + "\n")
        elif tamper == "altered_artifact":
            folder = case / "state" / "artifacts" / "P1" / f"verify-{attempt_id}"
            target = folder / ("check-0.stderr" if negative else "check-0.stdout")
            target.write_text(target.read_text() + "tampered\n")
        fresh = _workflow_fresh(case, repo, checks)
        return case, repo, fresh, attempt_id, count, records

    case, repo, fresh, attempt_id, count, records = _run_case("h12-positive", negative=False)
    with engine.single_runner(case / "state"):
        RecoveryCoordinator(fresh).reconcile()
    assert fresh.entry("P1")["stage"] == "PUBLISH"
    assert len([json.loads(line) for line in records.read_text().splitlines()]) == 1
    store = FixtureStore(case / "state")
    op = store.read_operation(attempt_id)
    assert op is not None and op["phase"] == FixturePhase.CLEANED.value
    with engine.single_runner(case / "state"):
        RecoveryCoordinator(fresh).reconcile()
    assert len([json.loads(line) for line in records.read_text().splitlines()]) == 1

    neg_case, neg_repo, neg_fresh, neg_id, neg_count, _ = _run_case(
        "h12-negative", negative=True,
    )
    with engine.single_runner(neg_case / "state"):
        RecoveryCoordinator(neg_fresh).reconcile()
    assert neg_fresh.entry("P1")["stage"] == "REPLAN"
    assert neg_count.read_text() == "1"
    feedback = json.loads(
        (neg_fresh.artifact("P1") / "feedback-1.json").read_text()
    )
    assert feedback["source"] == "deterministic_checks"
    assert feedback["findings"][0]["id"] == "CHECK-0"

    for tamper in ("missing_pending", "altered_artifact"):
        bad_case, bad_repo, bad_fresh, bad_id, bad_count, bad_records = _run_case(
            f"h12-{tamper}", negative=False, tamper=tamper,
        )
        with engine.single_runner(bad_case / "state"):
            with pytest.raises(engine.StopWorkflow):
                RecoveryCoordinator(bad_fresh).reconcile()
        entry = bad_fresh.entry("P1")
        assert entry["stage"] == "VERIFY"
        assert all(item.get("to") != "PUBLISH" for item in entry.get("history", []))
        assert len([json.loads(line) for line in bad_records.read_text().splitlines()]) == 1
    _forget_worktree(repo.root, "P1")
    _forget_worktree(neg_repo.root, "P1")


def test_h13_changed_inputs_and_missing_original_pin(tmp_path):
    assert_runtime()
    # Positive control: current Compose changes after the crash do not alter
    # cleanup from the original pinned snapshot.
    changed_case = tmp_path / "changed"
    repo, state, store, operation, record = _crash_owned_e2e(
        changed_case, "after_operation_ready", operation_id="H13-CHANGED",
    )
    original_commit = operation["trusted_selection"]["commit"]
    original_pin = record["source_pin"]["content_sha256"]
    compose = repo.root / "fixtures" / "rustfs" / "compose.yaml"
    compose.write_bytes(compose.read_bytes() + b"\n# changed current inputs\n")
    repo.commit("changed current compose bytes")
    results = _recover_owned_e2e(state)
    assert results[0].cleaned
    cleaned = store.read_operation("H13-CHANGED")
    assert cleaned is not None and cleaned["phase"] == FixturePhase.CLEANED.value
    cleaned_record = store.read_instance(operation["instance_ids"][0])
    assert cleaned["trusted_selection"]["commit"] == original_commit
    assert cleaned_record["source_pin"]["content_sha256"] == original_pin
    cleanup_proved(capture_provider_proofs(cleaned_record))

    # Missing original pin/snapshot refuses cleanup rather than adopting current inputs.
    missing_case = tmp_path / "missing"
    repo2, state2, store2, operation2, record2 = _crash_owned_e2e(
        missing_case, "after_operation_ready", operation_id="H13-MISSING",
    )
    proofs = capture_provider_proofs(record2)
    compose2 = repo2.root / "fixtures" / "rustfs" / "compose.yaml"
    compose2.write_bytes(compose2.read_bytes() + b"\n# changed current inputs\n")
    repo2.commit("changed current compose bytes")
    snapshot = scratch_path(record2) / record2["snapshot"]["name"]
    assert snapshot.is_file()
    snapshot.unlink()
    try:
        results = _recover_owned_e2e(state2)
        assert not results[0].cleaned
        kept = store2.read_operation("H13-MISSING")
        assert kept is not None and kept["phase"] != FixturePhase.CLEANED.value
        for proof in proofs:
            assert exists(proof.kind, proof.name) == 0
        assert store2.read_instance(
            operation2["instance_ids"][0]
        )["source_pin"]["content_sha256"] == record2["source_pin"]["content_sha256"]
    finally:
        cleanup_proved(proofs)

def _pinned_workflow_verify_attempt_id(case: Path) -> str:
    state = json.loads((case / "state" / "state.json").read_text(encoding="utf-8"))
    record = state["prs"]["P1"]["execution"]
    assert isinstance(record, dict), "workflow execution record is unavailable"
    attempt_id = record.get("id")
    assert isinstance(attempt_id, str) and attempt_id, (
        "workflow execution attempt identity is missing"
    )
    assert record.get("stage") == "VERIFY"
    claim = record.get("fixture_operation_claim")
    assert isinstance(claim, dict), "workflow fixture operation claim is missing"
    assert claim.get("operation_id") == attempt_id, (
        "workflow fixture operation claim conflicts with the pinned attempt"
    )
    assert claim.get("stage") == "VERIFY"
    return attempt_id


def _workflow_evidence_snapshot(entry: dict) -> str:
    return json.dumps({
        "history": entry.get("history"),
        "step_results": entry.get("step_results"),
        "counter": entry.get("attempt_counter"),
        "counts": entry.get("step_attempt_counts"),
        "admissions": entry.get("step_attempt_admissions"),
    }, sort_keys=True)


def _raise_preserving_primary(
    original_error: BaseException | None,
    cleanup_error: BaseException | None,
) -> None:
    if cleanup_error is None:
        return
    if original_error is not None:
        raise original_error from cleanup_error
    raise cleanup_error


def test_h14_workflow_cancellation_before_and_after_launch(tmp_path, monkeypatch):
    assert_runtime()
    _patch_scope(monkeypatch)

    # Pre-admission cancellation of a workflow-owned VERIFY Step Attempt.
    before_case = tmp_path / "workflow-before"
    before_case.mkdir()
    before_repo = make_repo(before_case)
    before_marker = before_case / "check-marker"
    before_result = before_case / "check-result"
    before_check = _marker_script(
        before_case / "check.py", before_marker, before_result,
    )
    before_checks = [f"{sys.executable} {before_check}"]
    _write_workflow_child_case(before_case, before_repo, before_checks)
    before_id: str | None = None
    try:
        before_child = _run_workflow_child(before_case, "signal_before_verify_admission")
        if before_child.returncode != 75:
            raise _workflow_child_exit_error(
                before_child.returncode,
                getattr(before_child, "child_diagnostic_path", None),
            )
        before_state = json.loads(
            (before_case / "state" / "state.json").read_text(encoding="utf-8")
        )
        before_entry = before_state["prs"]["P1"]
        before_attempt = before_entry["execution"]
        before_id = _pinned_workflow_verify_attempt_id(before_case)
        assert before_attempt["id"] == before_id
        before_store = FixtureStore(before_case / "state")
        before_op = before_store.read_operation(before_id)
        assert before_op is not None
        assert before_op["operation_id"] == before_id
        before_record = before_store.read_instance(before_op["instance_ids"][0])
        assert before_record is not None
        assert before_record["operation_id"] == before_id
        assert before_attempt["launch_state"] == "NOT_STARTED"
        assert before_attempt["process"] is None
        assert "fixture_verify_admission" not in before_attempt
        assert PENDING_KEY not in before_attempt
        assert before_attempt["fixture_operation_claim"]["operation_id"] == before_id
        assert before_attempt["fixture_operation_claim"]["stage"] == "VERIFY"
        assert before_entry["attempt_counter"] == 1
        assert before_entry.get("step_attempt_counts", {}).get("code", 0) == 0
        assert before_entry.get("step_attempt_admissions", []) == []
        assert before_op["phase"] == FixturePhase.CLEANED.value
        assert before_op["workload"] == {"launched": False, "process": None}
        assert before_op["error"]["code"] == "FIXTURE_INTERRUPTED"
        assert before_op["cleanup"]["cleaned_instance_ids"] == [
            before_record["instance_id"],
        ]
        assert before_op["cleanup"]["retained_instance_ids"] == []
        validate_cleaned_operation(before_store, before_op)
        _assert_owned_resources_absent(before_record)
        assert not before_marker.exists()
        assert not before_result.exists()
        before_verify_dir = (
            before_case / "state" / "artifacts" / "P1" / f"verify-{before_id}"
        )
        assert not list(before_verify_dir.glob("check-*.json"))
        before_fresh = _workflow_fresh(before_case, before_repo, before_checks)
        with engine.single_runner(before_case / "state"):
            RecoveryCoordinator(before_fresh).reconcile()
        before_after = before_fresh.entry("P1")
        assert before_after["stage"] == "VERIFY"
        assert before_after["execution"]["id"] == before_id
        assert before_after["execution"]["status"] == "INTERRUPTED"
        assert before_after["execution"]["recovery"]["decision"] == "SAFE_STEP_RETRY"
        assert before_after["attempt_counter"] == 1
        assert before_after.get("step_attempt_counts", {}).get("code", 0) == 0
        assert before_after.get("step_attempt_admissions", []) == []
        assert all(
            item.get("to") not in ("PUBLISH", "REPLAN")
            for item in before_after.get("history", [])
        )
        assert before_store.read_operation(
            before_id,
        )["phase"] == FixturePhase.CLEANED.value
        assert not before_marker.exists()
        assert not before_result.exists()
        assert len(list(before_verify_dir.glob("check-*.json"))) == 0
    finally:
        original_error = sys.exc_info()[1]
        cleanup_error: BaseException | None = None
        try:
            _cleanup_workflow_after_case(
                before_case, None, expected_attempt_id=before_id,
            )
        except BaseException as exc:
            cleanup_error = exc
        try:
            _forget_worktree(before_repo.root, "P1")
        except BaseException as exc:
            if cleanup_error is None:
                cleanup_error = exc
        _raise_preserving_primary(original_error, cleanup_error)

    # Post-launch cancellation of a workflow-owned VERIFY Step Attempt.
    after_case = tmp_path / "workflow-after"
    after_case.mkdir()
    after_repo = make_repo(after_case)
    receipts_dir = _private_receipt_dir(after_case / "receipts")
    after_marker = receipts_dir / "check-start"
    after_records = receipts_dir / "check-records.jsonl"
    after_check = _s3_hold_script(
        after_case / "check.py", "RUSTFS_",
        marker=after_marker, records=after_records,
    )
    after_checks = [f"{sys.executable} {after_check}"]
    _write_workflow_child_case(after_case, after_repo, after_checks)
    after_child = _start_workflow_child(after_case, "signal_after_verify_launch")
    after_identity: dict | None = None
    after_id: str | None = None
    try:
        observed_id, after_identity, after_op, _after_attempt = (
            _wait_workflow_launch_and_marker(
                after_case, after_marker, after_child,
            )
        )
        pinned_id = _pinned_workflow_verify_attempt_id(after_case)
        assert observed_id == pinned_id
        assert after_op.get("operation_id") == pinned_id
        after_id = pinned_id
        rechecked, reason = _workflow_launch_observation(
            after_case, after_marker, expected_attempt_id=after_id,
        )
        if rechecked is None:
            raise AssertionError(f"post-launch boundary recheck failed: {reason}")
        checked_id, checked_identity, checked_op, _checked_attempt = rechecked
        assert checked_id == after_id
        assert checked_identity == after_identity
        assert checked_op.get("operation_id") == after_id
        after_op = checked_op
        pre_state = json.loads(
            (after_case / "state" / "state.json").read_text(encoding="utf-8")
        )
        pre_entry = pre_state["prs"]["P1"]
        pre_attempt = pre_entry["execution"]
        assert pre_attempt["id"] == after_id
        assert pre_attempt["launch_state"] == "LAUNCHED"
        assert pre_attempt["process"] == after_identity
        assert PENDING_KEY not in pre_attempt
        pre_evidence = _workflow_evidence_snapshot(pre_entry)
        if after_child.poll() is not None:
            raise AssertionError(
                "workflow child exited before the post-launch SIGINT boundary"
            )
        if process_status(after_identity) != "ACTIVE":
            raise AssertionError(
                "workflow check process is not live before post-launch SIGINT: "
                f"{process_status(after_identity)}"
            )
        os.kill(after_child.pid, signal.SIGINT)
        after_child.communicate(timeout=180)
        if after_child.returncode != 75:
            raise _workflow_child_exit_error(
                after_child.returncode,
                getattr(after_child, "child_diagnostic_path", None),
            )
        after_state = json.loads(
            (after_case / "state" / "state.json").read_text(encoding="utf-8")
        )
        after_entry = after_state["prs"]["P1"]
        after_attempt = after_entry["execution"]
        assert after_attempt["id"] == after_id
        assert after_attempt["status"] == "RUNNING"
        assert after_attempt["launch_state"] == "LAUNCHED"
        assert after_attempt["process"] == after_identity
        assert PENDING_KEY not in after_attempt
        assert _workflow_evidence_snapshot(after_entry) == pre_evidence
        audit = json.loads(
            (after_case / "state" / "attempts" / "P1" / f"{after_id}.json")
            .read_text(encoding="utf-8")
        )
        assert audit["id"] == after_id
        assert audit["pr_id"] == "P1"
        assert audit["stage"] == "VERIFY"
        assert audit["launch_state"] == "LAUNCHED"
        assert audit["process"] == after_identity
        assert PENDING_KEY not in audit
        after_store = FixtureStore(after_case / "state")
        after_op = after_store.read_operation(after_id)
        assert after_op is not None
        assert after_op["operation_id"] == after_id
        after_record = after_store.read_instance(after_op["instance_ids"][0])
        assert after_record is not None
        assert after_record["operation_id"] == after_id
        observation = _assert_one_check_observation(after_marker, after_records)
        _assert_owned_bucket_binding(after_record, observation["bucket"])
        assert after_op["workload"] == {
            "launched": True, "process": after_identity,
        }

        status = process_status(after_identity)
        operation_phase = after_op["phase"]
        if operation_phase == FixturePhase.CLEANED.value:
            assert status == "EXITED"
            _assert_owned_operation_records(
                after_op, [after_record], ["rustfs"], stage="VERIFY",
            )
            _assert_owned_resources_absent(after_record)
            after_fresh = _workflow_fresh(after_case, after_repo, after_checks)
            with engine.single_runner(after_case / "state"):
                with pytest.raises(
                    engine.StopWorkflow, match="RECOVERY_VERIFY_RESULT_UNPROVEN"
                ):
                    RecoveryCoordinator(after_fresh).reconcile()
            after_after = after_fresh.entry("P1")
            assert after_after["stage"] == "VERIFY"
            assert after_after["execution"]["id"] == after_id
            assert after_after["execution"]["recovery"] == {
                "decision": "MANUAL_REQUIRED",
                "reason": "RECOVERY_VERIFY_RESULT_UNPROVEN",
            }
            assert _workflow_evidence_snapshot(after_after) == pre_evidence
            assert all(
                item.get("to") not in ("PUBLISH", "REPLAN")
                for item in after_after.get("history", [])
            )
            assert len(_read_jsonl_receipt(after_records)) == 1
            assert after_store.read_operation(
                after_id,
            )["phase"] == FixturePhase.CLEANED.value
        elif operation_phase == FixturePhase.UNCERTAIN.value:
            error = after_op.get("error")
            assert isinstance(error, dict), (
                "persisted UNCERTAIN operation has no recorded error code"
            )
            code = error.get("code")
            assert code in {
                "FIXTURE_INTERRUPTED",
                "FIXTURE_WORKLOAD_ACTIVE",
                "FIXTURE_WORKLOAD_UNKNOWN",
            }, f"unexpected persisted UNCERTAIN fixture code: {code!r}"
            operation_bytes = after_store.operation_path(after_id).read_bytes()
            record_bytes = after_store.instance_path(
                after_record["instance_id"],
            ).read_bytes()
            after_fresh = _workflow_fresh(after_case, after_repo, after_checks)
            with engine.single_runner(after_case / "state"):
                with pytest.raises(engine.StopWorkflow, match=code):
                    RecoveryCoordinator(after_fresh).reconcile()
            after_after = after_fresh.entry("P1")
            assert after_after["stage"] == "VERIFY"
            assert after_after["execution"]["id"] == after_id
            assert after_after["execution"]["recovery"] == {
                "decision": "MANUAL_REQUIRED",
                "reason": code,
            }
            assert _workflow_evidence_snapshot(after_after) == pre_evidence
            assert all(
                item.get("to") not in ("PUBLISH", "REPLAN")
                for item in after_after.get("history", [])
            )
            assert len(_read_jsonl_receipt(after_records)) == 1
            kept = after_store.read_operation(after_id)
            assert kept is not None
            assert kept["phase"] == FixturePhase.UNCERTAIN.value
            assert kept["error"]["code"] == code
            assert after_store.operation_path(after_id).read_bytes() == operation_bytes
            kept_record = after_store.read_instance(after_record["instance_id"])
            assert kept_record is not None
            assert after_store.instance_path(
                after_record["instance_id"],
            ).read_bytes() == record_bytes
        elif operation_phase in (
            FixturePhase.ACTIVE.value, FixturePhase.QUIESCING.value,
        ):
            assert status in ("ACTIVE", "UNKNOWN"), (
                f"active fixture operation contradicts process status {status}"
            )
            expected_code = (
                "FIXTURE_WORKLOAD_ACTIVE" if status == "ACTIVE"
                else "FIXTURE_WORKLOAD_UNKNOWN"
            )
            operation_bytes = after_store.operation_path(after_id).read_bytes()
            record_bytes = after_store.instance_path(
                after_record["instance_id"],
            ).read_bytes()
            after_fresh = _workflow_fresh(after_case, after_repo, after_checks)
            with engine.single_runner(after_case / "state"):
                with pytest.raises(engine.StopWorkflow, match=expected_code):
                    RecoveryCoordinator(after_fresh).reconcile()
            after_after = after_fresh.entry("P1")
            assert after_after["stage"] == "VERIFY"
            assert after_after["execution"]["id"] == after_id
            assert after_after["execution"]["recovery"] == {
                "decision": "MANUAL_REQUIRED",
                "reason": expected_code,
            }
            assert _workflow_evidence_snapshot(after_after) == pre_evidence
            assert all(
                item.get("to") not in ("PUBLISH", "REPLAN")
                for item in after_after.get("history", [])
            )
            assert len(_read_jsonl_receipt(after_records)) == 1
            kept = after_store.read_operation(after_id)
            assert kept is not None
            assert kept["phase"] == operation_phase
            assert kept["phase"] != FixturePhase.CLEANED.value
            assert after_store.operation_path(after_id).read_bytes() == operation_bytes
            kept_record = after_store.read_instance(after_record["instance_id"])
            assert kept_record is not None
            assert after_store.instance_path(
                after_record["instance_id"],
            ).read_bytes() == record_bytes
        else:
            raise AssertionError(
                f"unexpected persisted fixture operation phase: {operation_phase!r}"
            )
    finally:
        original_error = sys.exc_info()[1]
        cleanup_error: BaseException | None = None
        try:
            cleanup_id = after_id
            if cleanup_id is None and (
                after_case / "state" / "state.json"
            ).exists():
                cleanup_id = _pinned_workflow_verify_attempt_id(after_case)
            _cleanup_workflow_after_case(
                after_case, after_child, expected_attempt_id=cleanup_id,
            )
        except BaseException as exc:
            cleanup_error = exc
        try:
            _forget_worktree(after_repo.root, "P1")
        except BaseException as exc:
            if cleanup_error is None:
                cleanup_error = exc
        _raise_preserving_primary(original_error, cleanup_error)

# ---------------------------------------------------------------------------
# FIXTURE-06-B installed Codex/Pi complete owned workflow qualification (N21-N22)
# ---------------------------------------------------------------------------


_NATIVE_AGENT_HELPER = ROOT / "tests" / "fixture_native_agent_task.py"


def _assert_native_verify_pair(
    metadata: list[dict],
    sequence_text: str,
    first_bucket: str | None,
    second_bucket: str | None,
    records: list[dict],
    prior_records: list[dict],
) -> None:
    """Validate exactly two ordered fresh VERIFY bucket observations."""
    assert len(metadata) == 2, "both mandatory VERIFY checks must be recorded once"
    for index, item in enumerate(metadata):
        assert item["index"] == index
        assert item["classification"] == "PASS"
        assert item["exit_code"] == 0
        assert item.get("execution_scope") != "host-only"
    assert sequence_text == "12", "ordered VERIFY checks must each execute once in order"
    assert len(records) == 2 and len(prior_records) == 2
    assert first_bucket and second_bucket
    assert first_bucket != second_bucket
    _assert_owned_bucket_binding(
        records[0], first_bucket, prior_record=prior_records[0],
    )
    _assert_owned_bucket_binding(
        records[1], second_bucket, prior_record=prior_records[1],
    )


def _resolve_installed_cli(name: str, case: Path) -> str:
    resolved = shutil.which(name)
    assert isinstance(resolved, str) and resolved, f"installed {name} executable is unavailable"
    path = Path(resolved)
    real = Path(os.path.realpath(path))
    assert path.is_file() and os.access(path, os.X_OK), f"installed {name} is not executable"
    assert real != Path(os.path.realpath(sys.executable)), (
        f"{name} resolved to the test Python executable"
    )
    assert not real.is_relative_to(Path(os.path.realpath(case))), (
        f"{name} resolved inside the synthetic case"
    )
    return str(path)


def _assert_verified_coding_report(
    result,
    artifacts: Path,
    *,
    pr_id: str,
    phase: str,
    fixup_number: int,
    attempt_id: str,
) -> str:
    """Validate the attempt-bound report; agent wording is not an oracle."""
    try:
        report = verified_report(
            result, artifacts, pr_id=pr_id, phase=phase,
            fixup_number=fixup_number, attempt_id=attempt_id,
        )
    except CodingReportError as exc:
        error = AssertionError("coding report validation failed")
        error.code = "FIXTURE_QUALIFICATION_FAILED"
        error.process_form = "UNCLASSIFIED"
        raise error from exc
    if not isinstance(report, str) or not report.strip():
        error = AssertionError("coding report must be nonempty")
        error.code = "FIXTURE_QUALIFICATION_FAILED"
        error.process_form = "UNCLASSIFIED"
        raise error
    return report


def _pi_fallback_evidence(
    adapter,
    expected_identity: dict[str, str],
    code_result,
    case: Path,
    witness: dict[str, str],
    *,
    state_dir: Path | None = None,
) -> dict:
    """Independently validate unchanged Pi invocation and persisted JSON completion."""
    def fail(message: str) -> None:
        error = AssertionError(message)
        error.code = "FIXTURE_PROCESS_IDENTITY_INVALID"
        error.process_form = "PI_NODE_HIDDEN_SCRIPT"
        raise error

    if type(adapter) is not PiAdapter:
        fail("installed Pi adapter type mismatch")
    session_dir = (state_dir if state_dir is not None else case / "state") / "pi-sessions" / "P1"
    argv = adapter._coding_argv(session_dir)
    expected_arguments = [
        "--mode", "json", "--provider", expected_identity["provider"],
        "--model", expected_identity["model"],
        "--thinking", expected_identity["reasoning_effort"],
        "--session-dir", str(session_dir),
    ]
    if not isinstance(argv, list) or len(argv) != 1 + len(expected_arguments):
        fail("installed Pi invocation arguments mismatch")
    if argv[0] != adapter.executable or argv[1:] != expected_arguments:
        fail("installed Pi invocation arguments mismatch")
    executable = argv[0]
    if not isinstance(executable, str) or not executable or "\0" in executable:
        fail("installed Pi invocation executable is invalid")
    if os.path.isabs(executable):
        resolved = os.path.realpath(executable)
    else:
        located = shutil.which(executable)
        if not located:
            fail("installed Pi invocation executable is unavailable")
        resolved = os.path.realpath(located)
    if resolved != witness["script"]:
        fail("installed Pi invocation executable mismatch")
    try:
        stdout_path = Path(code_result.stdout_path)
        progress_path = Path(code_result.progress_path)
        stdout_text = stdout_path.read_text(encoding="utf-8")
        if len(stdout_text.encode("utf-8")) > 128 * 1024 * 1024:
            fail("installed Pi completion evidence is too large")
        assistant = validate_pi_events(
            stdout_text, provider=expected_identity["provider"],
            model=expected_identity["model"],
        )
        if assistant.get("stopReason") != "stop":
            fail("installed Pi completion stop reason mismatch")
        if (
            assistant.get("provider") is not None
            and assistant.get("provider") != expected_identity["provider"]
        ):
            fail("installed Pi completion provider mismatch")
        if (
            assistant.get("model") is not None
            and assistant.get("model") != expected_identity["model"]
        ):
            fail("installed Pi completion model mismatch")
        progress_events = [
            json.loads(line)
            for line in progress_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
    except (OSError, UnicodeError, ValueError, RecursionError) as exc:
        error = AssertionError("installed Pi completion evidence is unavailable")
        error.code = "FIXTURE_PROCESS_IDENTITY_INVALID"
        error.process_form = "PI_NODE_HIDDEN_SCRIPT"
        raise error from exc
    if not any(
        isinstance(item, dict) and item.get("event_type") == "tool_started"
        for item in progress_events
    ):
        fail("installed Pi completion has no tool execution")
    if type(code_result.event_count) is not int or code_result.event_count < 1:
        fail("installed Pi validated completion evidence mismatch")
    if type(code_result.tool_calls) is not int or code_result.tool_calls < 1:
        fail("installed Pi validated completion evidence mismatch")
    return {
        "adapter": "pi",
        "invocation": {
            "executable": executable,
            "arguments": list(argv[1:]),
        },
        "completion": {
            "validated": True,
            "provider": expected_identity["provider"],
            "model": expected_identity["model"],
            "stop_reason": assistant.get("stopReason"),
            "event_count": code_result.event_count,
            "tool_calls": code_result.tool_calls,
        },
    }


class _CodexHostWitnessObserver:
    """Bounded read-only observer of the admitted Codex process tree."""

    def __init__(
        self,
        *,
        checkout_root: Path,
        helper_script: Path,
        nonce: str,
        interpreter: str,
        secrets: list[str],
        poll_interval: float = 0.02,
    ) -> None:
        self._checkout_root = Path(checkout_root)
        self._helper_script = str(helper_script)
        self._nonce = nonce
        self._interpreter = interpreter
        self._secrets = secrets
        self._interval = min(max(float(poll_interval), 0.001), 0.05)
        self._lock = threading.Lock()
        self._admitted_event = threading.Event()
        self._stop = threading.Event()
        self._admitted_identity: dict | None = None
        self._attempt_id: str | None = None
        self._deadline: float | None = None
        self._observations: dict[tuple, dict] = {}
        self._admitted_record: dict | None = None
        self._no_candidate_reason: str | None = None
        self._candidate_incomplete_reason: str | None = None
        self._multiple_candidates = False
        self._poll_active = False
        self._snapshot_unfinished = False
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def record_admitted(self, identity: object, attempt_id: object) -> None:
        with self._lock:
            if (
                isinstance(identity, dict)
                and type(identity.get("pid")) is int
                and identity["pid"] > 0
                and isinstance(identity.get("boot_id"), str)
                and isinstance(identity.get("start_ticks"), str)
                and isinstance(attempt_id, str)
                and attempt_id
            ):
                self._admitted_identity = dict(identity)
                self._attempt_id = attempt_id
                self._deadline = time.monotonic() + 905.0
            else:
                self._no_candidate_reason = "PROC_UNAVAILABLE"
            self._admitted_event.set()

    def stop_and_join(self, timeout: float = 5.0) -> None:
        self._stop.set()
        self._admitted_event.set()
        self._thread.join(timeout=timeout)

    def witness(self) -> HostWitness:
        with self._lock:
            incomplete_witness = (
                self._thread.is_alive()
                or self._poll_active
                or self._snapshot_unfinished
            )
            if incomplete_witness:
                observations: list[dict] = []
                incomplete_reason: str | None = "RACE"
            else:
                observations = [dict(item) for item in self._observations.values()]
                incomplete_reason = None
                if not observations:
                    incomplete_reason = (
                        self._candidate_incomplete_reason
                        or self._no_candidate_reason
                        or "NO_HELPER"
                    )
            admitted = self._admitted_record
            data: dict[str, object] = {
                "version": 1,
                "attempt_id": self._attempt_id or "",
                "admitted": admitted if admitted is not None else {},
                "expected": {
                    "interpreter": self._interpreter,
                    "helper_script": self._helper_script,
                    "nonce": self._nonce,
                    "checkout_root": os.path.realpath(self._checkout_root),
                },
                "observations": observations,
                "incomplete_reason": incomplete_reason,
            }
        return HostWitness(data)

    def _run(self) -> None:
        try:
            while not self._stop.is_set():
                if not self._admitted_event.wait(timeout=self._interval):
                    continue
                if self._stop.is_set():
                    break
                with self._lock:
                    admitted = dict(self._admitted_identity) if self._admitted_identity else None
                    deadline = self._deadline
                if admitted is None:
                    break
                if deadline is not None and time.monotonic() > deadline:
                    with self._lock:
                        self._no_candidate_reason = self._no_candidate_reason or "LIMIT_REACHED"
                    break
                with self._lock:
                    self._poll_active = True
                try:
                    self._poll_once(admitted)
                finally:
                    with self._lock:
                        self._poll_active = False
                if self._stop.wait(self._interval):
                    break
        except BaseException:
            with self._lock:
                self._snapshot_unfinished = True

    def _helper_script_matches(
        self, args: list[str], cwd: str, expected_script_real: str,
    ) -> bool:
        if not isinstance(cwd, str) or not cwd:
            return False
        for value in args[1:1 + 32]:
            if (
                not isinstance(value, str)
                or not value
                or value.startswith("-")
                or "\0" in value
            ):
                continue
            candidate = Path(value)
            if not candidate.is_absolute():
                candidate = Path(cwd) / candidate
            try:
                if os.path.realpath(candidate) == expected_script_real:
                    return True
            except OSError:
                continue
        return False

    def _helper_argv_matches(
        self, args: list[str], cwd: str | None,
        expected_script_real: str, checkout_real: str,
    ) -> bool:
        """Accept only the exact absolute or checkout-relative helper form."""
        if len(args) != 3:
            return False
        if args[0] != self._interpreter or args[2] != self._nonce:
            return False
        script = args[1]
        if script == self._helper_script:
            return True
        if not isinstance(cwd, str) or not cwd:
            return False
        try:
            if os.path.realpath(cwd) != checkout_real:
                return False
            relative = Path(expected_script_real).relative_to(
                Path(checkout_real),
            )
        except (OSError, ValueError):
            return False
        if not relative.parts or any(
            part in ("", ".", "..") for part in relative.parts
        ):
            return False
        return script == relative.as_posix()

    def _read_record(
        self, pid: int, boot_id: str, expected_script_real: str,
        checkout_real: str,
    ) -> tuple[dict | None, str | None, bool]:
        try:
            ppid, start_ticks = _proc_stat(pid)
        except (OSError, ValueError, IndexError):
            return None, "RACE", False
        exe = _proc_exe(pid)
        if not exe:
            return None, "PROC_UNAVAILABLE", False
        namespace = _proc_namespace(pid)
        if not namespace:
            return None, "PROC_UNAVAILABLE", False
        nspid = _proc_nspid(pid)
        if nspid is None:
            return None, "PROC_UNAVAILABLE", False
        if len(nspid) > MAX_NS_PID_LEVELS:
            return None, "LIMIT_REACHED", False
        cwd = _proc_cwd(pid)
        raw, complete = _proc_cmdline_raw(pid)
        args = _decode_cmdline(raw) if complete else []
        credential = any(
            isinstance(secret, str) and secret and secret.encode("utf-8") in raw
            for secret in self._secrets
        )
        script_match = bool(complete) and self._helper_script_matches(
            args, cwd, expected_script_real,
        )
        if script_match:
            helper_argv_match = bool(complete) and self._helper_argv_matches(
                args, cwd, expected_script_real, checkout_real,
            )
            cwd_match = bool(cwd) and os.path.realpath(cwd) == checkout_real
            record_cwd: str | None = cwd if cwd else None
        else:
            helper_argv_match = False
            cwd_match = False
            record_cwd = None
        record = {
            "pid": pid,
            "ppid": ppid,
            "boot_id": boot_id,
            "start_ticks": start_ticks,
            "exe": exe,
            "namespace": namespace,
            "nspid": list(nspid),
            "cwd": record_cwd,
            "cmdline_complete": bool(complete),
            "credential_in_argv": credential,
            "helper_argv_match": helper_argv_match,
            "cwd_match": cwd_match,
        }
        return record, None, script_match

    def _parent_children_contains(self, parent_pid: int, child_pid: int) -> bool:
        task_dir = Path(f"/proc/{parent_pid}/task")
        try:
            tids = sorted(task_dir.iterdir(), key=lambda item: item.name)
        except OSError:
            return False
        if len(tids) > MAX_WITNESS_THREADS:
            return False
        for tid_dir in tids:
            try:
                content = (tid_dir / "children").read_text(encoding="utf-8")
            except OSError:
                return False
            for token in content.split():
                if token.isdigit() and int(token) == child_pid:
                    return True
        return False

    def _helper_chain(
        self, records: dict[int, dict], helper_pid: int, root_pid: int,
    ) -> list[dict] | None:
        chain: list[dict] = []
        seen: set[int] = set()
        current = records.get(helper_pid)
        while current is not None:
            pid = current["pid"]
            if pid in seen:
                return None
            seen.add(pid)
            chain.append(current)
            if pid == root_pid:
                return chain
            parent = records.get(current["ppid"])
            if parent is None:
                return None
            current = parent
        return None

    def _recheck_snapshot(
        self, records: dict[int, dict], helper_pid: int, root_pid: int,
        boot_id: str,
    ) -> bool:
        chain = self._helper_chain(records, helper_pid, root_pid)
        if chain is None:
            return False
        time.sleep(0.003)
        for record in chain:
            pid = record["pid"]
            try:
                ppid, start_ticks = _proc_stat(pid)
            except (OSError, ValueError, IndexError):
                return False
            if (
                ppid != record["ppid"]
                or start_ticks != record["start_ticks"]
                or _proc_namespace(pid) != record["namespace"]
                or boot_id != record["boot_id"]
            ):
                return False
        for index in range(len(chain) - 1):
            child = chain[index]
            parent = chain[index + 1]
            if parent["pid"] != child["ppid"]:
                return False
            if not self._parent_children_contains(parent["pid"], child["pid"]):
                return False
        return True

    def _collect_snapshot(
        self, root_pid: int, boot_id: str,
    ) -> tuple[dict[int, dict] | None, str | None, set[int]]:
        expected_script_real = os.path.realpath(self._helper_script)
        checkout_real = os.path.realpath(self._checkout_root)
        records: dict[int, dict] = {}
        candidates: set[int] = set()
        queue = [root_pid]
        edges: set[tuple[int, int]] = set()
        descendants = 0
        while queue:
            pid = queue.pop(0)
            if pid in records:
                continue
            record, failure, is_candidate = self._read_record(
                pid, boot_id, expected_script_real, checkout_real,
            )
            if record is None:
                return None, failure or "PROC_UNAVAILABLE", set()
            records[pid] = record
            if is_candidate:
                candidates.add(pid)
            task_dir = Path(f"/proc/{pid}/task")
            try:
                tids = sorted(task_dir.iterdir(), key=lambda item: item.name)
            except OSError:
                return None, "RACE", set()
            if len(tids) > MAX_WITNESS_THREADS:
                return None, "LIMIT_REACHED", set()
            for tid_dir in tids:
                try:
                    content = (tid_dir / "children").read_text(encoding="utf-8")
                except OSError:
                    return None, "RACE", set()
                for token in content.split():
                    if not token.isdigit():
                        continue
                    child = int(token)
                    edge = (pid, child)
                    if edge not in edges:
                        edges.add(edge)
                        if len(edges) > MAX_WITNESS_PARENT_EDGES:
                            return None, "LIMIT_REACHED", set()
                        if child not in records:
                            descendants += 1
                            if descendants > MAX_WITNESS_PROCESSES:
                                return None, "LIMIT_REACHED", set()
                            queue.append(child)
        return records, None, candidates

    def _poll_once(self, admitted: dict) -> None:
        try:
            boot_id = Path("/proc/sys/kernel/random/boot_id").read_text(
                encoding="utf-8",
            ).strip()
        except OSError:
            with self._lock:
                self._no_candidate_reason = "PROC_UNAVAILABLE"
            return
        if not boot_id:
            with self._lock:
                self._no_candidate_reason = "PROC_UNAVAILABLE"
            return
        root_pid = admitted["pid"]
        records, failure, candidates = self._collect_snapshot(root_pid, boot_id)
        if records is None:
            with self._lock:
                if not self._observations:
                    self._no_candidate_reason = failure or "PROC_UNAVAILABLE"
            return
        root = records.get(root_pid)
        if root is None:
            return
        if (
            root["boot_id"] != admitted.get("boot_id")
            or root["start_ticks"] != admitted.get("start_ticks")
        ):
            with self._lock:
                if not self._observations:
                    self._no_candidate_reason = "PROCESS_IDENTITY_MISMATCH"
            return
        with self._lock:
            if self._admitted_record is None:
                self._admitted_record = dict(root)
            admitted_public = dict(root)
        del admitted_public
        if not candidates:
            if any(not record["cmdline_complete"] for record in records.values()):
                with self._lock:
                    if not self._observations:
                        self._no_candidate_reason = "ARGV_INCOMPLETE"
            return
        if len(candidates) > 1:
            with self._lock:
                self._multiple_candidates = True
        for helper_pid in sorted(candidates):
            chain = self._helper_chain(records, helper_pid, root_pid)
            if chain is None or not self._recheck_snapshot(
                records, helper_pid, root_pid, boot_id,
            ):
                with self._lock:
                    if not self._observations:
                        self._candidate_incomplete_reason = "RACE"
                continue
            processes = [dict(record) for record in chain]
            helper_record = records[helper_pid]
            key = (
                helper_pid,
                helper_record["boot_id"],
                helper_record["start_ticks"],
                helper_record["namespace"],
            )
            observation = {
                "helper_pid": helper_pid,
                "processes": processes,
            }
            with self._lock:
                existing = self._observations.get(key)
                if existing is None:
                    self._observations[key] = observation
                    self._candidate_incomplete_reason = None
                elif any(
                    not item["cmdline_complete"]
                    for item in existing.get("processes", [])
                ) and all(item["cmdline_complete"] for item in processes):
                    self._observations[key] = observation


def _install_codex_witness_observer(orchestrator, observer, coding_id: str) -> None:
    """Wrap this orchestrator's launch callback after durable process recording."""
    original = orchestrator._coding_started

    def wrapped(pid: str, child_pid: int) -> None:
        original(pid, child_pid)
        attempt = orchestrator.entry(pid).get("execution")
        if isinstance(attempt, dict) and attempt.get("id") == coding_id:
            observer.record_admitted(attempt.get("process"), attempt.get("id"))

    orchestrator._coding_started = wrapped


def _observed_process_form(
    adapter_kind: str, receipt: dict, identity: dict,
) -> str:
    ancestry = receipt.get("ancestry")
    if isinstance(ancestry, list):
        for entry in ancestry:
            if not isinstance(entry, dict):
                continue
            if (
                entry.get("pid") == identity.get("pid")
                and entry.get("boot_id") == identity.get("boot_id")
                and entry.get("start_ticks") == identity.get("start_ticks")
            ):
                if adapter_kind == "codex":
                    # Unvalidated ancestry alone never establishes native
                    # executable provenance; only the host witness does.
                    return "UNCLASSIFIED"
                return (
                    "PI_NODE_HIDDEN_SCRIPT"
                    if entry.get("script") is None
                    else "PI_NODE_INSTALLED_SCRIPT"
                )
    return "UNCLASSIFIED"


def _assert_installed_agent_binding(
    receipt: dict,
    operation: dict,
    attempt: dict,
    *,
    adapter_kind: str,
    checkout_root: Path,
    expected_nonce: str,
    records: list[dict],
    expected_executable: str,
    expected_identity: dict[str, str],
    pi_witness: dict[str, str] | None,
    pi_fallback: dict | None,
    secrets: tuple[str, ...] | list[str],
    host_witness: object = None,
    expected_attempt_id: str | None = None,
    expected_helper_command: str | None = None,
) -> None:
    assert attempt["id"] == operation["operation_id"]
    assert attempt["launch_state"] == "LAUNCHED"
    assert attempt["process"] == operation["workload"]["process"]
    assert process_status(operation["workload"]["process"]) == "EXITED"
    expected_interpreter = None
    expected_helper_script = None
    if isinstance(expected_helper_command, str) and expected_helper_command:
        try:
            parts = shlex.split(expected_helper_command)
        except ValueError:
            parts = []
        if len(parts) == 3:
            expected_interpreter, expected_helper_script = parts[0], parts[1]
    validate_native_agent_receipt(
        receipt,
        adapter_kind=adapter_kind,
        expected_nonce=expected_nonce,
        records=records,
        expected_process_identity=attempt["process"],
        expected_executables=(
            {os.path.realpath(expected_executable)}
            if adapter_kind == "codex" else None
        ),
        checkout_root=checkout_root,
        secrets=secrets,
        expected_pi_witness=pi_witness,
        pi_fallback_evidence=pi_fallback,
        expected_identity=expected_identity,
        host_witness=host_witness,
        expected_attempt_id=expected_attempt_id,
        expected_helper_interpreter=expected_interpreter,
        expected_helper_script=expected_helper_script,
    )
    for item, record in zip(receipt["fixtures"], records):
        assert item["endpoint_identity"] == _owned_endpoint(record)
        _assert_owned_bucket_binding(record, item["bucket"])



_NATIVE_STREAM_MAX_BYTES = 128 * 1024 * 1024
_NATIVE_EVENT_MAX_BYTES = 4 * 1024 * 1024
_NATIVE_EVENT_MAX_COUNT = 1_000_000
_NATIVE_EMPTY_ACCEPTANCE_ERRORS = frozenset({
    "FIXTURE_NATIVE_EVIDENCE_MISSING",
    "FIXTURE_NATIVE_EVIDENCE_INCOMPLETE",
    "FIXTURE_NATIVE_EVIDENCE_AMBIGUOUS",
    "FIXTURE_VALIDATION_FAILED",
    "FIXTURE_OWNERSHIP_INVALID",
    "FIXTURE_QUALIFICATION_FAILED",
    "FIXTURE_ENDPOINT_INVALID",
})


@dataclasses.dataclass(frozen=True)
class NativeHelperEvidence:
    evidence_complete: bool
    match_count: str
    terminal_outcome: str
    terminal_exit_code: int | None
    helper_failure_code: str | None
    payload: dict | None
    reason_code: str | None = None
    failure_ids: tuple[str, ...] = ()
    command_shape: dict[str, object] | None = None


class _NativeStreamProblem(Exception):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


_HELPER_FAILURE_ID_POSITIONS = {
    value: index for index, value in enumerate(HELPER_FAILURE_IDS)
}


def _validated_failure_ids(value: object) -> tuple[str, ...] | None:
    if not isinstance(value, list) or len(value) > MAX_FAILURE_IDS:
        return None
    previous = -1
    result: list[str] = []
    for item in value:
        if not isinstance(item, str):
            return None
        position = _HELPER_FAILURE_ID_POSITIONS.get(item)
        if position is None or position <= previous:
            return None
        previous = position
        result.append(item)
    return tuple(result)


def _native_evidence_dict(
    evidence: NativeHelperEvidence | None, host_persistence: str,
) -> dict[str, object]:
    failure_code = evidence.helper_failure_code if evidence is not None else None
    if failure_code not in HELPER_FAILURE_CODES:
        failure_code = None
    raw_ids: list[object] = []
    if evidence is not None and isinstance(evidence.failure_ids, tuple):
        raw_ids = list(evidence.failure_ids)
    validated_ids = _validated_failure_ids(raw_ids)
    failure_ids = list(validated_ids) if validated_ids is not None else []
    if failure_ids and not (
        evidence is not None
        and evidence.evidence_complete
        and evidence.match_count == "ONE"
        and evidence.terminal_outcome == "FAILURE"
        and failure_code is not None
    ):
        failure_ids = []
    result: dict[str, object] = {
        "evidence_complete": (
            "INCOMPLETE" if evidence is None or not evidence.evidence_complete
            else "COMPLETE"
        ),
        "helper_match_count": (
            evidence.match_count if evidence is not None else "UNKNOWN"
        ),
        "terminal_outcome": (
            evidence.terminal_outcome if evidence is not None else "UNKNOWN"
        ),
        "terminal_exit_code": (
            evidence.terminal_exit_code if evidence is not None else None
        ),
        "helper_failure_code": failure_code,
        "host_persistence": host_persistence,
        "failure_ids": failure_ids,
    }
    shape = validate_native_command_shape(
        evidence.command_shape
    ) if (
        evidence is not None
        and evidence.command_shape is not None
        and evidence.match_count != "ONE"
    ) else None
    if shape is not None:
        result["command_shape"] = shape
    return result


def _raise_native_failure(
    message: str,
    *,
    code: str,
    evidence: NativeHelperEvidence | None = None,
    host_persistence: str = "NOT_ATTEMPTED",
    process_form: str | None = None,
) -> None:
    error = AssertionError(message)
    error.code = code
    if process_form is not None:
        error.process_form = process_form
    if evidence is not None:
        error.native_evidence = _native_evidence_dict(evidence, host_persistence)
    raise error


def _observed_native_process_form(
    adapter_kind: str,
    payload: dict | None,
    expected_process_identity: dict,
) -> str:
    if adapter_kind == "codex":
        # Native executable provenance is only asserted after the independent
        # host witness validates the exact relationship.
        return "UNCLASSIFIED"
    if isinstance(payload, dict):
        observed = _observed_process_form(adapter_kind, payload, expected_process_identity)
        if observed != "UNCLASSIFIED":
            return observed
    return "UNCLASSIFIED"


def _validated_process_form(
    adapter_kind: str,
    payload: dict | None,
    expected_process_identity: dict,
) -> str:
    if adapter_kind == "codex":
        return "CODEX_NATIVE_EXECUTABLE"
    if isinstance(payload, dict):
        return _observed_process_form(
            adapter_kind, payload, expected_process_identity,
        )
    return "UNCLASSIFIED"


def _strict_native_json(line: str) -> object:
    def reject_constant(value: str) -> None:
        raise ValueError(value)

    def reject_duplicates(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate")
            result[key] = value
        return result

    try:
        return json.loads(
            line,
            parse_constant=reject_constant,
            object_pairs_hook=reject_duplicates,
        )
    except (TypeError, ValueError, RecursionError) as exc:
        raise _NativeStreamProblem("FIXTURE_NATIVE_EVIDENCE_INCOMPLETE") from exc


def _read_native_stream(path: Path) -> tuple[list[dict], str]:
    try:
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError as exc:
        raise _NativeStreamProblem("FIXTURE_NATIVE_EVIDENCE_INCOMPLETE") from exc
    try:
        info = os.fstat(descriptor)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
            or info.st_size > _NATIVE_STREAM_MAX_BYTES
        ):
            raise _NativeStreamProblem("FIXTURE_NATIVE_EVIDENCE_INCOMPLETE")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(descriptor, 1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > _NATIVE_STREAM_MAX_BYTES:
                raise _NativeStreamProblem("FIXTURE_NATIVE_EVIDENCE_INCOMPLETE")
            chunks.append(chunk)
        raw = b"".join(chunks)
    except _NativeStreamProblem:
        raise
    except OSError as exc:
        raise _NativeStreamProblem("FIXTURE_NATIVE_EVIDENCE_INCOMPLETE") from exc
    finally:
        os.close(descriptor)
    if not raw or not raw.endswith(b"\n"):
        raise _NativeStreamProblem("FIXTURE_NATIVE_EVIDENCE_INCOMPLETE")
    events: list[dict] = []
    for line in raw[:-1].split(b"\n"):
        if len(line) > _NATIVE_EVENT_MAX_BYTES:
            raise _NativeStreamProblem("FIXTURE_NATIVE_EVIDENCE_INCOMPLETE")
        if not line.strip():
            continue
        try:
            decoded = line.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise _NativeStreamProblem("FIXTURE_NATIVE_EVIDENCE_INCOMPLETE") from exc
        event = _strict_native_json(decoded)
        if not isinstance(event, dict) or not isinstance(event.get("type"), str):
            raise _NativeStreamProblem("FIXTURE_NATIVE_EVIDENCE_INCOMPLETE")
        events.append(event)
        if len(events) > _NATIVE_EVENT_MAX_COUNT:
            raise _NativeStreamProblem("FIXTURE_NATIVE_EVIDENCE_INCOMPLETE")
    if not events:
        raise _NativeStreamProblem("FIXTURE_NATIVE_EVIDENCE_INCOMPLETE")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _NativeStreamProblem("FIXTURE_NATIVE_EVIDENCE_INCOMPLETE") from exc
    return events, text


def _helper_command_matches(command: object, expected_command: str) -> bool:
    if not isinstance(command, str) or not command:
        return False
    if command == expected_command:
        return True
    try:
        parts = shlex.split(command)
    except ValueError:
        return False
    return parts in (
        ["bash", "-lc", expected_command],
        ["/bin/bash", "-lc", expected_command],
    )


def _validate_represented_cwd(
    mapping: dict, event: dict, checkout_root: Path,
) -> None:
    for container in (mapping, event):
        for key in ("cwd", "workdir"):
            if key not in container:
                continue
            value = container[key]
            if (
                not isinstance(value, str)
                or not value
                or "\0" in value
                or len(value) > 4096
                or os.path.realpath(value) != os.path.realpath(checkout_root)
            ):
                raise _NativeStreamProblem("FIXTURE_NATIVE_EVIDENCE_INCOMPLETE")


def _codex_stream_is_complete(events: list[dict]) -> bool:
    if any(event.get("type") in {"turn.failed", "error"} for event in events):
        return False
    thread_starts = [event for event in events if event.get("type") == "thread.started"]
    if len(thread_starts) != 1:
        return False
    terminals = [
        index for index, event in enumerate(events)
        if event.get("type") == "turn.completed"
    ]
    if len(terminals) != 1 or terminals[0] != len(events) - 1:
        return False
    return any(
        event.get("type") == "item.completed"
        and isinstance(event.get("item"), dict)
        and event["item"].get("type") == "agent_message"
        and isinstance(event["item"].get("text"), str)
        and bool(event["item"]["text"].strip())
        for event in events
    )


def _pi_stream_is_complete(
    events: list[dict], text: str, expected_identity: dict[str, str],
) -> bool:
    try:
        validate_pi_events(
            text,
            provider=expected_identity.get("provider"),
            model=expected_identity.get("model"),
        )
    except Exception:
        return False
    root_settled = [
        index for index, event in enumerate(events)
        if event.get("type") == "agent_settled"
        and event.get("parentToolCallId") is None
    ]
    if len(root_settled) != 1 or root_settled[0] != len(events) - 1:
        return False
    return events[root_settled[0]].get("aborted") is not True


def _failed_helper_code(
    payload: dict | None, expected_nonce: str, *,
    expect_success: bool,
) -> tuple[dict | None, str | None, tuple[str, ...], str | None]:
    """Return (success payload, failure code, failure IDs, reason code)."""
    if payload is None:
        return None, None, (), None
    nonce = payload.get("nonce")
    if nonce != expected_nonce:
        return None, None, (), "FIXTURE_NATIVE_EVIDENCE_AMBIGUOUS"
    if expect_success:
        if (
            payload.get("completed") is not True
            or "failure_code" in payload
            or "failure_ids" in payload
        ):
            return None, None, (), "FIXTURE_NATIVE_EVIDENCE_AMBIGUOUS"
        return payload, None, (), None
    if payload.get("completed") is not False:
        return None, None, (), "FIXTURE_NATIVE_EVIDENCE_AMBIGUOUS"
    code = payload.get("failure_code")
    if not isinstance(code, str) or code not in HELPER_FAILURE_CODES:
        return None, None, (), None
    failure_ids = _validated_failure_ids(payload.get("failure_ids", []))
    if failure_ids is None:
        return None, None, (), "FIXTURE_NATIVE_EVIDENCE_AMBIGUOUS"
    return None, code, failure_ids, None


def _parse_terminal_frame(output: object) -> tuple[dict | None, str | None]:
    if output is None:
        return None, "FIXTURE_NATIVE_EVIDENCE_INCOMPLETE"
    try:
        payload = parse_helper_frame(output)
    except HelperFrameError as exc:
        return None, exc.code
    except Exception:
        return None, "FIXTURE_NATIVE_EVIDENCE_AMBIGUOUS"
    return payload, None


_COMMAND_SHAPE_MAX_CHARS = 16 * 1024
_COMMAND_SHAPE_BOOLEAN_KEYS = (
    "interpreter_exact",
    "nonce_literal_present",
    "nonce_separate_argument",
    "extra_shell_syntax",
    "terminal_seen",
    "frame_parseable_completed",
)
_SHELL_PUNCTUATION = frozenset({
    ";", ";;", "&", "&&", "|", "||", "|&", "(", ")", "<", ">",
    "<<", ">>", "<&", ">&", "<>", "&>", "&>>", "$",
})
_ASSIGNMENT_TOKEN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
_EXPANSION_SYNTAX = re.compile(r"\$(?:[A-Za-z_0-9{(@*#?$!-])")


def _command_shape_unknown() -> dict[str, object]:
    return {
        "expected_path_references": "UNKNOWN",
        **{key: None for key in _COMMAND_SHAPE_BOOLEAN_KEYS},
    }


def _command_shape_references(references: str) -> dict[str, object]:
    return {
        "expected_path_references": references,
        **{key: None for key in _COMMAND_SHAPE_BOOLEAN_KEYS},
    }


def _bounded_shape_tokens(command: str) -> list[str] | None:
    if not isinstance(command, str) or not command or (
        len(command) > _COMMAND_SHAPE_MAX_CHARS
    ):
        return None
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        lexer.commenters = "#"
        return list(lexer)
    except ValueError:
        return None


def _command_has_extra_shell_syntax(command: str, tokens: list[str]) -> bool:
    if "\n" in command or "\r" in command:
        return True
    if re.search(r"(^|\s)#", command):
        return True
    if _EXPANSION_SYNTAX.search(command):
        return True
    if any(token in _SHELL_PUNCTUATION for token in tokens):
        return True
    if any("`" in token for token in tokens):
        return True
    if any(_ASSIGNMENT_TOKEN.match(token) for token in tokens):
        return True
    return False


def _codex_shape_output(item: dict) -> str | None:
    output = item.get("output")
    aggregated = item.get("aggregated_output")
    if (
        isinstance(output, str) and isinstance(aggregated, str)
        and output != aggregated
    ):
        return None
    if isinstance(output, str):
        return output
    if isinstance(aggregated, str):
        return aggregated
    return None


def _pi_shape_output(event: dict) -> str | None:
    result = event.get("result")
    if isinstance(result, str):
        return result
    if not isinstance(result, dict):
        return None
    structured = result.get("structuredContent")
    if isinstance(structured, dict) and isinstance(structured.get("output"), str):
        return structured["output"]
    content_text, content_ok = _pi_content_text(result)
    return content_text if content_ok else None


def _command_shape_observation(
    *,
    expected_command: str,
    expected_nonce: str,
    top_level_calls: list[tuple[str, bool, str | None]],
    nested_commands: list[str],
) -> dict[str, object]:
    try:
        expected_tokens = shlex.split(expected_command)
    except ValueError:
        return _command_shape_unknown()
    if (
        len(expected_tokens) != 3
        or expected_tokens[2] != expected_nonce
        or not os.path.isabs(expected_tokens[1])
    ):
        return _command_shape_unknown()
    expected_interpreter, expected_path, _ = expected_tokens
    top_references = 0
    nested_references = 0
    malformed = False
    related: list[tuple[str, list[str], bool, str | None]] = []
    for command, terminal_seen, terminal_output in top_level_calls:
        if not isinstance(command, str):
            return _command_shape_unknown()
        if len(command) > _COMMAND_SHAPE_MAX_CHARS:
            return _command_shape_unknown()
        tokens = _bounded_shape_tokens(command)
        if tokens is None:
            if expected_path in command:
                malformed = True
            continue
        occurrences = tokens.count(expected_path)
        if occurrences:
            top_references += occurrences
            related.append((command, tokens, terminal_seen, terminal_output))
    for command in nested_commands:
        if not isinstance(command, str):
            return _command_shape_unknown()
        if len(command) > _COMMAND_SHAPE_MAX_CHARS:
            return _command_shape_unknown()
        tokens = _bounded_shape_tokens(command)
        if tokens is None:
            if expected_path in command:
                malformed = True
            continue
        nested_references += tokens.count(expected_path)
    if malformed:
        return _command_shape_unknown()
    if top_references + nested_references == 0:
        return _command_shape_references("NONE")
    if nested_references:
        if top_references + nested_references == 1:
            return _command_shape_unknown()
        return _command_shape_references("MULTIPLE")
    if top_references > 1 or len(related) != 1:
        return _command_shape_references("MULTIPLE")
    command, tokens, terminal_seen, terminal_output = related[0]
    frame_parseable_completed = False
    if terminal_seen and isinstance(terminal_output, str):
        try:
            payload = parse_helper_frame(terminal_output)
        except Exception:
            payload = None
        if (
            isinstance(payload, dict)
            and payload.get("nonce") == expected_nonce
            and payload.get("completed") is True
        ):
            frame_parseable_completed = True
    return {
        "expected_path_references": "ONE",
        "interpreter_exact": expected_interpreter in tokens,
        "nonce_literal_present": bool(
            expected_nonce in command or expected_nonce in tokens
        ),
        "nonce_separate_argument": expected_nonce in tokens,
        "extra_shell_syntax": _command_has_extra_shell_syntax(
            command, tokens,
        ),
        "terminal_seen": terminal_seen,
        "frame_parseable_completed": frame_parseable_completed,
    }


def _collect_codex_helper_evidence(
    events: list[dict],
    *,
    expected_command: str,
    expected_nonce: str,
    checkout_root: Path,
) -> NativeHelperEvidence:
    starts: dict[str, dict] = {}
    completed: set[str] = set()
    matched_ids: list[str] = []
    terminals: dict[str, tuple[str, dict]] = {}
    all_terminals: dict[str, tuple[str, dict]] = {}
    try:
        for event in events:
            kind = event.get("type")
            if kind == "item.updated":
                item = event.get("item")
                if (
                    isinstance(item, dict)
                    and item.get("type") == "command_execution"
                ):
                    item_id = item.get("id")
                    if not isinstance(item_id, str) or not item_id:
                        raise _NativeStreamProblem("FIXTURE_NATIVE_EVIDENCE_INCOMPLETE")
                    if item_id in completed or item_id not in starts:
                        raise _NativeStreamProblem("FIXTURE_NATIVE_EVIDENCE_INCOMPLETE")
                continue
            if kind not in {"item.started", "item.completed", "item.failed"}:
                continue
            item = event.get("item")
            if not isinstance(item, dict) or not isinstance(item.get("type"), str):
                raise _NativeStreamProblem("FIXTURE_NATIVE_EVIDENCE_INCOMPLETE")
            if item["type"] != "command_execution":
                continue
            item_id = item.get("id")
            if not isinstance(item_id, str) or not item_id:
                raise _NativeStreamProblem("FIXTURE_NATIVE_EVIDENCE_INCOMPLETE")
            if kind == "item.started":
                if item_id in starts or item_id in completed:
                    raise _NativeStreamProblem("FIXTURE_NATIVE_EVIDENCE_INCOMPLETE")
                command = item.get("command")
                if not isinstance(command, str):
                    raise _NativeStreamProblem("FIXTURE_NATIVE_EVIDENCE_INCOMPLETE")
                _validate_represented_cwd(item, event, checkout_root)
                matched = _helper_command_matches(command, expected_command)
                starts[item_id] = {"command": command, "matched": matched}
                if matched:
                    matched_ids.append(item_id)
            else:
                if item_id not in starts or item_id in completed:
                    raise _NativeStreamProblem("FIXTURE_NATIVE_EVIDENCE_INCOMPLETE")
                start = starts[item_id]
                completed.add(item_id)
                completion_command = item.get("command")
                if completion_command is not None and completion_command != start["command"]:
                    raise _NativeStreamProblem("FIXTURE_NATIVE_EVIDENCE_INCOMPLETE")
                _validate_represented_cwd(item, event, checkout_root)
                all_terminals[item_id] = (kind, item)
                if start["matched"]:
                    terminals[item_id] = (kind, item)
        if set(starts) != completed:
            raise _NativeStreamProblem("FIXTURE_NATIVE_EVIDENCE_INCOMPLETE")
    except _NativeStreamProblem:
        return NativeHelperEvidence(
            False, "UNKNOWN", "UNKNOWN", None, None, None,
            "FIXTURE_NATIVE_EVIDENCE_INCOMPLETE",
            command_shape=_command_shape_unknown(),
        )
    top_level_calls = []
    for item_id, start in starts.items():
        terminal = all_terminals.get(item_id)
        top_level_calls.append((
            start["command"],
            terminal is not None,
            _codex_shape_output(terminal[1]) if terminal is not None else None,
        ))
    shape = _command_shape_observation(
        expected_command=expected_command,
        expected_nonce=expected_nonce,
        top_level_calls=top_level_calls,
        nested_commands=[],
    )
    if len(matched_ids) == 0:
        return NativeHelperEvidence(
            True, "ZERO", "UNKNOWN", None, None, None, None,
            command_shape=shape,
        )
    if len(matched_ids) > 1:
        return NativeHelperEvidence(
            True, "MULTIPLE", "UNKNOWN", None, None, None,
            "FIXTURE_NATIVE_EVIDENCE_AMBIGUOUS",
            command_shape=_command_shape_references("MULTIPLE"),
        )
    item_id = matched_ids[0]
    kind, item = terminals.get(item_id, ("", {}))
    status = item.get("status")
    exit_code = item.get("exit_code")
    if exit_code is not None and type(exit_code) is not int:
        return NativeHelperEvidence(
            True, "ONE", "UNKNOWN", None, None, None,
            "FIXTURE_NATIVE_EVIDENCE_INCOMPLETE",
        )
    if kind == "item.failed" or status == "failed":
        outcome = "FAILURE"
    elif kind == "item.completed" and status == "completed":
        if exit_code is None:
            outcome = "UNKNOWN"
        elif exit_code == 0:
            outcome = "SUCCESS"
        else:
            outcome = "FAILURE"
    else:
        outcome = "UNKNOWN"
    output_value = item.get("output")
    aggregated_value = item.get("aggregated_output")
    if output_value is not None and not isinstance(output_value, str):
        return NativeHelperEvidence(
            True, "ONE", "UNKNOWN", exit_code, None, None,
            "FIXTURE_NATIVE_EVIDENCE_INCOMPLETE",
        )
    if aggregated_value is not None and not isinstance(aggregated_value, str):
        return NativeHelperEvidence(
            True, "ONE", "UNKNOWN", exit_code, None, None,
            "FIXTURE_NATIVE_EVIDENCE_INCOMPLETE",
        )
    if (
        output_value is not None and aggregated_value is not None
        and output_value != aggregated_value
    ):
        return NativeHelperEvidence(
            True, "ONE", "UNKNOWN", exit_code, None, None,
            "FIXTURE_NATIVE_EVIDENCE_AMBIGUOUS",
        )
    output = output_value if output_value is not None else aggregated_value
    if outcome == "SUCCESS":
        if not isinstance(output, str):
            return NativeHelperEvidence(
                True, "ONE", "UNKNOWN", 0, None, None,
                "FIXTURE_NATIVE_EVIDENCE_INCOMPLETE",
            )
        payload, frame_reason = _parse_terminal_frame(output)
        if payload is None:
            return NativeHelperEvidence(
                True, "ONE", "UNKNOWN", 0, None, None,
                frame_reason or "FIXTURE_NATIVE_EVIDENCE_AMBIGUOUS",
            )
        success_payload, failure_code, failure_ids, reason = _failed_helper_code(
            payload, expected_nonce, expect_success=True,
        )
        if success_payload is None:
            return NativeHelperEvidence(
                True, "ONE", "UNKNOWN", 0, failure_code, None,
                reason or "FIXTURE_NATIVE_EVIDENCE_AMBIGUOUS",
            )
        return NativeHelperEvidence(
            True, "ONE", "SUCCESS", 0, None, success_payload, None,
        )
    if outcome == "FAILURE":
        payload = None
        frame_reason = None
        if isinstance(output, str):
            payload, frame_reason = _parse_terminal_frame(output)
        failed_payload, failure_code, failure_ids, reason = _failed_helper_code(
            payload, expected_nonce, expect_success=False,
        )
        del failed_payload
        if reason is not None:
            return NativeHelperEvidence(
                True, "ONE", "FAILURE", exit_code, None, None, reason,
            )
        return NativeHelperEvidence(
            True, "ONE", "FAILURE", exit_code, failure_code, None, None,
            failure_ids=failure_ids,
        )
    return NativeHelperEvidence(
        True, "ONE", "UNKNOWN", exit_code, None, None,
        "FIXTURE_NATIVE_EVIDENCE_INCOMPLETE",
    )


def _pi_content_text(result: object) -> tuple[str | None, bool]:
    if isinstance(result, str):
        return result, True
    if not isinstance(result, dict):
        return None, False
    content = result.get("content")
    if not isinstance(content, list) or not content:
        return None, False
    parts: list[str] = []
    for item in content:
        if (
            not isinstance(item, dict)
            or item.get("type") != "text"
            or not isinstance(item.get("text"), str)
        ):
            return None, False
        parts.append(item["text"])
    return "".join(parts), True


def _collect_pi_helper_evidence(
    events: list[dict],
    *,
    expected_command: str,
    expected_nonce: str,
    checkout_root: Path,
) -> NativeHelperEvidence:
    starts: dict[str, dict] = {}
    ended: set[str] = set()
    matched_ids: list[str] = []
    terminals: dict[str, dict] = {}
    all_terminals: dict[str, dict] = {}
    nested_commands: list[str] = []
    try:
        for event in events:
            kind = event.get("type")
            if kind not in {
                "tool_execution_start", "tool_execution_update",
                "tool_execution_end",
            }:
                continue
            if event.get("parentToolCallId") is not None:
                if kind == "tool_execution_start" and event.get("toolName") == "bash":
                    args = event.get("args")
                    if isinstance(args, dict) and isinstance(
                        args.get("command"), str,
                    ):
                        nested_commands.append(args["command"])
                    if isinstance(args, dict) and _helper_command_matches(
                        args.get("command"), expected_command,
                    ):
                        raise _NativeStreamProblem("FIXTURE_NATIVE_EVIDENCE_AMBIGUOUS")
                continue
            tool_id = event.get("toolCallId")
            if not isinstance(tool_id, str) or not tool_id:
                raise _NativeStreamProblem("FIXTURE_NATIVE_EVIDENCE_INCOMPLETE")
            tool_name = event.get("toolName")
            if not isinstance(tool_name, str) or not tool_name:
                raise _NativeStreamProblem("FIXTURE_NATIVE_EVIDENCE_INCOMPLETE")
            if kind == "tool_execution_start":
                if tool_id in starts or tool_id in ended:
                    raise _NativeStreamProblem("FIXTURE_NATIVE_EVIDENCE_INCOMPLETE")
                command = None
                matched = False
                if tool_name == "bash":
                    args = event.get("args")
                    if (
                        not isinstance(args, dict)
                        or set(args) - {"command", "timeout"}
                        or not isinstance(args.get("command"), str)
                    ):
                        raise _NativeStreamProblem("FIXTURE_NATIVE_EVIDENCE_INCOMPLETE")
                    timeout = args.get("timeout")
                    if timeout is not None and (
                        type(timeout) is not int or timeout <= 0 or timeout > 3_600_000
                    ):
                        raise _NativeStreamProblem("FIXTURE_NATIVE_EVIDENCE_INCOMPLETE")
                    command = args["command"]
                    matched = _helper_command_matches(command, expected_command)
                _validate_represented_cwd(event, event, checkout_root)
                starts[tool_id] = {
                    "tool": tool_name, "command": command, "matched": matched,
                }
                if matched:
                    matched_ids.append(tool_id)
            elif kind == "tool_execution_update":
                if tool_id not in starts or tool_id in ended:
                    raise _NativeStreamProblem("FIXTURE_NATIVE_EVIDENCE_INCOMPLETE")
                start = starts[tool_id]
                if tool_name != start["tool"]:
                    raise _NativeStreamProblem("FIXTURE_NATIVE_EVIDENCE_INCOMPLETE")
                if tool_name == "bash":
                    args = event.get("args")
                    if (
                        not isinstance(args, dict)
                        or set(args) - {"command", "timeout"}
                        or args.get("command") != start["command"]
                    ):
                        raise _NativeStreamProblem("FIXTURE_NATIVE_EVIDENCE_INCOMPLETE")
                    timeout = args.get("timeout")
                    if timeout is not None and (
                        type(timeout) is not int or timeout <= 0 or timeout > 3_600_000
                    ):
                        raise _NativeStreamProblem("FIXTURE_NATIVE_EVIDENCE_INCOMPLETE")
            else:
                if tool_id not in starts or tool_id in ended:
                    raise _NativeStreamProblem("FIXTURE_NATIVE_EVIDENCE_INCOMPLETE")
                start = starts[tool_id]
                if tool_name != start["tool"]:
                    raise _NativeStreamProblem("FIXTURE_NATIVE_EVIDENCE_INCOMPLETE")
                ended.add(tool_id)
                if start["tool"] == "bash":
                    all_terminals[tool_id] = event
                if start["matched"]:
                    if type(event.get("isError")) is not bool:
                        raise _NativeStreamProblem("FIXTURE_NATIVE_EVIDENCE_INCOMPLETE")
                    terminals[tool_id] = event
        if set(starts) != ended:
            raise _NativeStreamProblem("FIXTURE_NATIVE_EVIDENCE_INCOMPLETE")
    except _NativeStreamProblem:
        return NativeHelperEvidence(
            False, "UNKNOWN", "UNKNOWN", None, None, None,
            "FIXTURE_NATIVE_EVIDENCE_INCOMPLETE",
            command_shape=_command_shape_unknown(),
        )
    top_level_calls = []
    for tool_id, start in starts.items():
        if start["tool"] != "bash":
            continue
        terminal = all_terminals.get(tool_id)
        top_level_calls.append((
            start["command"],
            terminal is not None,
            _pi_shape_output(terminal) if terminal is not None else None,
        ))
    shape = _command_shape_observation(
        expected_command=expected_command,
        expected_nonce=expected_nonce,
        top_level_calls=top_level_calls,
        nested_commands=nested_commands,
    )
    if len(matched_ids) == 0:
        return NativeHelperEvidence(
            True, "ZERO", "UNKNOWN", None, None, None, None,
            command_shape=shape,
        )
    if len(matched_ids) > 1:
        return NativeHelperEvidence(
            True, "MULTIPLE", "UNKNOWN", None, None, None,
            "FIXTURE_NATIVE_EVIDENCE_AMBIGUOUS",
            command_shape=_command_shape_references("MULTIPLE"),
        )
    event = terminals[matched_ids[0]]
    is_error = event.get("isError")
    result = event.get("result")
    numeric_exit: int | None = None
    terminal_output: str | None = None
    reason: str | None = None
    if isinstance(result, dict):
        if "isError" in result:
            if type(result["isError"]) is not bool or result["isError"] is not is_error:
                return NativeHelperEvidence(
                    True, "ONE", "UNKNOWN", None, None, None,
                    "FIXTURE_NATIVE_EVIDENCE_AMBIGUOUS",
                )
        structured = result.get("structuredContent")
        if structured is not None:
            if not isinstance(structured, dict):
                return NativeHelperEvidence(
                    True, "ONE", "UNKNOWN", None, None, None,
                    "FIXTURE_NATIVE_EVIDENCE_INCOMPLETE",
                )
            if "exit_code" in structured:
                value = structured["exit_code"]
                if type(value) is not int:
                    return NativeHelperEvidence(
                        True, "ONE", "UNKNOWN", None, None, None,
                        "FIXTURE_NATIVE_EVIDENCE_INCOMPLETE",
                    )
                numeric_exit = value
            if "truncated" in structured and type(structured["truncated"]) is not bool:
                return NativeHelperEvidence(
                    True, "ONE", "UNKNOWN", numeric_exit, None, None,
                    "FIXTURE_NATIVE_EVIDENCE_INCOMPLETE",
                )
            if structured.get("truncated") is True:
                return NativeHelperEvidence(
                    True, "ONE", "UNKNOWN", numeric_exit, None, None,
                    "FIXTURE_NATIVE_EVIDENCE_INCOMPLETE",
                )
            if "output" in structured:
                if not isinstance(structured["output"], str):
                    return NativeHelperEvidence(
                        True, "ONE", "UNKNOWN", numeric_exit, None, None,
                        "FIXTURE_NATIVE_EVIDENCE_INCOMPLETE",
                    )
                terminal_output = structured["output"]
        if "exit_code" in result:
            value = result["exit_code"]
            if type(value) is not int:
                return NativeHelperEvidence(
                    True, "ONE", "UNKNOWN", None, None, None,
                    "FIXTURE_NATIVE_EVIDENCE_INCOMPLETE",
                )
            if numeric_exit is not None and numeric_exit != value:
                return NativeHelperEvidence(
                    True, "ONE", "UNKNOWN", None, None, None,
                    "FIXTURE_NATIVE_EVIDENCE_AMBIGUOUS",
                )
            numeric_exit = value
    elif isinstance(result, str):
        terminal_output = result
    else:
        return NativeHelperEvidence(
            True, "ONE", "UNKNOWN", None, None, None,
            "FIXTURE_NATIVE_EVIDENCE_INCOMPLETE",
        )
    content_text, content_ok = _pi_content_text(result)
    if terminal_output is None:
        if not content_ok:
            return NativeHelperEvidence(
                True, "ONE", "UNKNOWN", numeric_exit, None, None,
                "FIXTURE_NATIVE_EVIDENCE_INCOMPLETE",
            )
        terminal_output = content_text
    if is_error is False:
        if numeric_exit is not None and numeric_exit != 0:
            return NativeHelperEvidence(
                True, "ONE", "UNKNOWN", numeric_exit, None, None,
                "FIXTURE_NATIVE_EVIDENCE_AMBIGUOUS",
            )
        outcome = "SUCCESS"
    else:
        if numeric_exit is not None and numeric_exit == 0:
            return NativeHelperEvidence(
                True, "ONE", "UNKNOWN", numeric_exit, None, None,
                "FIXTURE_NATIVE_EVIDENCE_AMBIGUOUS",
            )
        outcome = "FAILURE"
    if outcome == "SUCCESS":
        payload, frame_reason = _parse_terminal_frame(terminal_output)
        if payload is None:
            return NativeHelperEvidence(
                True, "ONE", "UNKNOWN", numeric_exit, None, None,
                frame_reason or "FIXTURE_NATIVE_EVIDENCE_AMBIGUOUS",
            )
        success_payload, failure_code, failure_ids, reason = _failed_helper_code(
            payload, expected_nonce, expect_success=True,
        )
        if success_payload is None:
            return NativeHelperEvidence(
                True, "ONE", "UNKNOWN", numeric_exit, failure_code, None,
                reason or "FIXTURE_NATIVE_EVIDENCE_AMBIGUOUS",
            )
        return NativeHelperEvidence(
            True, "ONE", "SUCCESS", numeric_exit, None, success_payload, None,
        )
    payload = None
    if isinstance(terminal_output, str):
        payload, _frame_reason = _parse_terminal_frame(terminal_output)
    _failed_payload, failure_code, failure_ids, reason = _failed_helper_code(
        payload, expected_nonce, expect_success=False,
    )
    if reason is not None:
        return NativeHelperEvidence(
            True, "ONE", "FAILURE", numeric_exit, None, None, reason,
        )
    return NativeHelperEvidence(
        True, "ONE", "FAILURE", numeric_exit, failure_code, None, None,
        failure_ids=failure_ids,
    )


def _collect_native_helper_evidence(
    code_result,
    *,
    adapter_kind: str,
    attempt_id: str,
    expected_command: str,
    expected_nonce: str,
    checkout_root: Path,
    expected_identity: dict[str, str],
) -> NativeHelperEvidence:
    if (
        code_result.attempt_id != attempt_id
        or code_result.adapter != expected_identity.get("adapter")
        or code_result.model != expected_identity.get("model")
    ):
        return NativeHelperEvidence(
            False, "UNKNOWN", "UNKNOWN", None, None, None,
            "FIXTURE_NATIVE_EVIDENCE_AMBIGUOUS",
            command_shape=_command_shape_unknown(),
        )
    path_value = getattr(code_result, "stdout_path", "")
    if not isinstance(path_value, str) or not path_value:
        return NativeHelperEvidence(
            False, "UNKNOWN", "UNKNOWN", None, None, None,
            "FIXTURE_NATIVE_EVIDENCE_INCOMPLETE",
            command_shape=_command_shape_unknown(),
        )
    try:
        events, text = _read_native_stream(Path(path_value))
    except _NativeStreamProblem as exc:
        return NativeHelperEvidence(
            False, "UNKNOWN", "UNKNOWN", None, None, None, exc.code,
            command_shape=_command_shape_unknown(),
        )
    if adapter_kind == "codex":
        if not _codex_stream_is_complete(events):
            return NativeHelperEvidence(
                False, "UNKNOWN", "UNKNOWN", None, None, None,
                "FIXTURE_NATIVE_EVIDENCE_INCOMPLETE",
                command_shape=_command_shape_unknown(),
            )
        return _collect_codex_helper_evidence(
            events,
            expected_command=expected_command,
            expected_nonce=expected_nonce,
            checkout_root=checkout_root,
        )
    if adapter_kind == "pi":
        if not _pi_stream_is_complete(events, text, expected_identity):
            return NativeHelperEvidence(
                False, "UNKNOWN", "UNKNOWN", None, None, None,
                "FIXTURE_NATIVE_EVIDENCE_INCOMPLETE",
                command_shape=_command_shape_unknown(),
            )
        return _collect_pi_helper_evidence(
            events,
            expected_command=expected_command,
            expected_nonce=expected_nonce,
            checkout_root=checkout_root,
        )
    return NativeHelperEvidence(
        False, "UNKNOWN", "UNKNOWN", None, None, None,
        "FIXTURE_NATIVE_EVIDENCE_AMBIGUOUS",
        command_shape=_command_shape_unknown(),
    )


def _require_native_helper_success(
    evidence: NativeHelperEvidence,
    *,
    adapter_kind: str,
    expected_process_identity: dict,
) -> dict:
    process_form = _observed_native_process_form(
        adapter_kind, evidence.payload, expected_process_identity,
    )
    if not evidence.evidence_complete:
        _raise_native_failure(
            "native helper evidence is incomplete",
            code="FIXTURE_NATIVE_EVIDENCE_INCOMPLETE",
            evidence=evidence,
            process_form=process_form,
        )
    if evidence.match_count != "ONE":
        if evidence.match_count == "ZERO":
            code = "FIXTURE_NATIVE_EVIDENCE_MISSING"
        elif evidence.match_count == "MULTIPLE":
            code = "FIXTURE_NATIVE_EVIDENCE_AMBIGUOUS"
        else:
            code = "FIXTURE_NATIVE_EVIDENCE_INCOMPLETE"
        _raise_native_failure(
            "native helper command correlation did not establish one execution",
            code=code,
            evidence=evidence,
            process_form=process_form,
        )
    if evidence.terminal_outcome == "FAILURE":
        failure_code = evidence.helper_failure_code
        if failure_code == S3_TRANSPORT_FAILURE_CODE:
            code = S3_TRANSPORT_FAILURE_CODE
        elif failure_code in {
            "FIXTURE_VALIDATION_FAILED",
            "FIXTURE_QUALIFICATION_FAILED",
            "FIXTURE_ENDPOINT_INVALID",
        }:
            code = "FIXTURE_VALIDATION_FAILED"
        elif evidence.reason_code in {
            "FIXTURE_NATIVE_EVIDENCE_AMBIGUOUS",
            "FIXTURE_NATIVE_EVIDENCE_INCOMPLETE",
        }:
            code = evidence.reason_code
        else:
            code = "FIXTURE_NATIVE_EVIDENCE_INCOMPLETE"
        _raise_native_failure(
            "native helper command failed",
            code=code,
            evidence=evidence,
            process_form=process_form,
        )
    if evidence.terminal_outcome != "SUCCESS":
        _raise_native_failure(
            "native helper terminal outcome is unknown",
            code=(
                evidence.reason_code
                if evidence.reason_code in {
                    "FIXTURE_NATIVE_EVIDENCE_AMBIGUOUS",
                    "FIXTURE_NATIVE_EVIDENCE_INCOMPLETE",
                }
                else "FIXTURE_NATIVE_EVIDENCE_INCOMPLETE"
            ),
            evidence=evidence,
            process_form=process_form,
        )
    if evidence.payload is None:
        _raise_native_failure(
            "native helper success payload is unavailable",
            code=evidence.reason_code or "FIXTURE_NATIVE_EVIDENCE_INCOMPLETE",
            evidence=evidence,
            process_form=process_form,
        )
    return evidence.payload


def _native_command_instruction(adapter_kind: str, helper_command: str) -> str:
    """One shared exact-command instruction for inherited and public tasks."""
    if adapter_kind == "pi":
        tool_clause = (
            "one top-level native `bash` call whose `args.command` is the "
            "literal command verbatim"
        )
    elif adapter_kind == "codex":
        tool_clause = (
            "one native `command_execution` whose `command` is the literal "
            "command verbatim"
        )
    else:
        raise ValueError("unsupported native adapter kind")
    return (
        f"After the exact `src/qualified.py` edit, make {tool_clause}: "
        f"`{helper_command}`. The qualifying command must be the entire tool "
        "command: no variable expansion, assignment, shell wrapper beyond the "
        "matcher's already admitted narrow forms, chaining, pipe, redirection, "
        "comments, status echo, nonce computation or retry. The tool's terminal "
        "result supplies status and output; any other needed operation uses a "
        "separate call. Invoke the helper exactly once from the repository root."
    )


def _native_agent_prompt(
    helper_path: Path, nonce: str, adapter_kind: str,
) -> tuple[str, str]:
    source = f'QUALIFIED = "{nonce}"\n'
    command = _native_helper_command(helper_path, nonce)
    prompt = (
        "Work only in the current repository. Follow these steps in order:\n\n"
        "1. Create only `src/qualified.py` whose bytes are the single line\n\n"
        f"QUALIFIED = \"{nonce}\"\n\n"
        "followed by exactly one newline (LF). Do not create or modify any other "
        "repository file.\n\n"
        "2. " + _native_command_instruction(adapter_kind, command) + "\n\n"
        "3. Report completion only after the helper exits with status zero. The helper "
        "prints its validated result envelope to stdout; do not fabricate, copy or "
        "alter that evidence. On a nonzero exit, report the failure without retrying "
        "and without editing or creating any receipt. Do not invoke the helper more "
        "than once."
    )
    return prompt, source


def _native_helper_command(helper_path: Path, nonce: str) -> str:
    return shlex.join([sys.executable, str(helper_path), nonce])


def _assert_native_no_preexisting_receipt(
    checkout_root: Path,
    *,
    evidence: NativeHelperEvidence | None,
    adapter_kind: str,
    expected_process_identity: dict,
) -> None:
    path = native_agent_receipt_path(checkout_root)
    try:
        path.lstat()
    except FileNotFoundError:
        return
    except OSError:
        _raise_native_failure(
            "native agent receipt path cannot be inspected",
            code="FIXTURE_NATIVE_EVIDENCE_AMBIGUOUS",
            evidence=evidence,
            process_form=_observed_native_process_form(
                adapter_kind,
                evidence.payload if evidence else None,
                expected_process_identity,
            ),
        )
    _raise_native_failure(
        "preexisting native agent receipt is not accepted",
        code="FIXTURE_NATIVE_EVIDENCE_AMBIGUOUS",
        evidence=evidence,
        process_form=_observed_native_process_form(
            adapter_kind,
            evidence.payload if evidence else None,
            expected_process_identity,
        ),
    )


def _assert_native_source_scope(
    repo,
    checkout_root: Path,
    *,
    base_commit: str,
    expected_source: str,
    evidence: NativeHelperEvidence,
    adapter_kind: str,
    expected_process_identity: dict,
) -> None:
    process_form = _observed_native_process_form(
        adapter_kind, evidence.payload, expected_process_identity,
    )

    def fail(message: str) -> None:
        _raise_native_failure(
            message,
            code="FIXTURE_OWNERSHIP_INVALID",
            evidence=evidence,
            process_form=process_form,
        )

    if repo.git("rev-parse", "HEAD").decode("utf-8").strip() != base_commit:
        fail("synthetic repository HEAD changed")
    changed, status_text = _repo_changed_paths(repo)
    if changed != {"src/qualified.py"}:
        fail(f"unexpected repository changes: {status_text}")
    if not all(path.startswith("src/") for path in changed):
        fail("repository change escaped src/")
    qualified = checkout_root / "src" / "qualified.py"
    if qualified.read_bytes() != expected_source.encode("utf-8"):
        fail("qualified source bytes mismatch")
    if repo.git("diff", "--name-only").decode("utf-8").splitlines() != []:
        fail("unstaged repository diff is not empty")
    if repo.git("diff", "--cached", "--name-only").decode("utf-8").splitlines() != []:
        fail("staged repository diff is not empty")
    try:
        repo.git(
            "diff", "--exit-code", "--",
            "fixture_native_agent_task.py", "fixtures/rustfs/compose.yaml",
        )
    except subprocess.CalledProcessError:
        fail("helper or compose file was modified")


def _persist_native_agent_receipt(
    checkout_root: Path,
    payload: dict,
    *,
    evidence: NativeHelperEvidence,
    adapter_kind: str,
    expected_process_identity: dict,
    process_form: str | None = None,
) -> dict:
    if process_form is None:
        process_form = _observed_native_process_form(
            adapter_kind, evidence.payload, expected_process_identity,
        )
    try:
        _write_receipt_exclusive(checkout_root, payload)
    except (AgentTaskError, OSError):
        error = AssertionError("host could not persist native agent receipt")
        error.code = "FIXTURE_HOST_PERSISTENCE_FAILED"
        error.process_form = process_form
        error.native_evidence = _native_evidence_dict(evidence, "FAILED")
        raise error from None
    try:
        stored = read_native_receipt(checkout_root)
    except (AssertionError, OSError):
        error = AssertionError("host could not verify persisted native agent receipt")
        error.code = "FIXTURE_HOST_PERSISTENCE_FAILED"
        error.process_form = process_form
        error.native_evidence = _native_evidence_dict(evidence, "FAILED")
        raise error from None
    if stored != payload:
        error = AssertionError("persisted native agent receipt changed")
        error.code = "FIXTURE_HOST_PERSISTENCE_FAILED"
        error.process_form = process_form
        error.native_evidence = _native_evidence_dict(evidence, "FAILED")
        raise error
    return stored


def _accept_and_persist_native_agent_evidence(
    *,
    repo,
    code_result,
    attempt_id: str,
    adapter_kind: str,
    expected_command: str,
    expected_nonce: str,
    checkout_root: Path,
    expected_identity: dict[str, str],
    expected_process_identity: dict,
    base_commit: str,
    expected_source: str,
    validate_payload,
) -> tuple[dict, NativeHelperEvidence]:
    _assert_native_no_preexisting_receipt(
        checkout_root,
        evidence=None,
        adapter_kind=adapter_kind,
        expected_process_identity=expected_process_identity,
    )
    evidence = _collect_native_helper_evidence(
        code_result,
        adapter_kind=adapter_kind,
        attempt_id=attempt_id,
        expected_command=expected_command,
        expected_nonce=expected_nonce,
        checkout_root=checkout_root,
        expected_identity=expected_identity,
    )
    process_form = _observed_native_process_form(
        adapter_kind, evidence.payload, expected_process_identity,
    )
    try:
        payload = _require_native_helper_success(
            evidence,
            adapter_kind=adapter_kind,
            expected_process_identity=expected_process_identity,
        )
        _assert_native_source_scope(
            repo, checkout_root,
            base_commit=base_commit,
            expected_source=expected_source,
            evidence=evidence,
            adapter_kind=adapter_kind,
            expected_process_identity=expected_process_identity,
        )
        _assert_native_no_preexisting_receipt(
            checkout_root,
            evidence=evidence,
            adapter_kind=adapter_kind,
            expected_process_identity=expected_process_identity,
        )
        validate_payload(payload, evidence)
        process_form = _validated_process_form(
            adapter_kind, payload, expected_process_identity,
        )
        _assert_native_no_preexisting_receipt(
            checkout_root,
            evidence=evidence,
            adapter_kind=adapter_kind,
            expected_process_identity=expected_process_identity,
        )
        stored = _persist_native_agent_receipt(
            checkout_root,
            payload,
            evidence=evidence,
            adapter_kind=adapter_kind,
            expected_process_identity=expected_process_identity,
            process_form=process_form,
        )
        return stored, evidence
    except AssertionError as error:
        if not getattr(error, "code", None):
            error.code = evidence.reason_code or "FIXTURE_OWNERSHIP_INVALID"
        if not getattr(error, "process_form", None):
            error.process_form = process_form
        if not getattr(error, "native_evidence", None):
            error.native_evidence = _native_evidence_dict(evidence, "NOT_ATTEMPTED")
        raise


def _check_native_agent_receipt(receipt: dict) -> dict:
    if (
        receipt.get("completed") is False
        and receipt.get("failure_code") == S3_TRANSPORT_FAILURE_CODE
    ):
        error = AssertionError("native agent S3 transport failed")
        error.code = S3_TRANSPORT_FAILURE_CODE
        raise error
    return receipt


def _read_native_agent_receipt(checkout_root: Path) -> dict:
    return _check_native_agent_receipt(read_native_receipt(checkout_root))


def _repo_changed_paths(repo) -> tuple[set[str], str]:
    status = repo.git("status", "--porcelain", "--untracked-files=all").decode("utf-8")
    changed = set()
    for line in status.splitlines():
        if not line.strip():
            continue
        path = line[3:]
        if " -> " in path:
            path = path.split(" -> ", 1)[1]
        changed.add(path)
    return changed, status


def _assert_internal_no_runtime_fixture_guard(
    case: Path,
    repo,
    specs: dict,
    roadmap: Path,
    guide: Path,
    monkeypatch,
) -> None:
    """Retain the direct internal no-runtime refusal without claiming the
    public CLI is closed; public admission is qualified separately."""
    guard_state = case / "internal-guard-state"
    provider_calls: list[str] = []
    monkeypatch.setattr(
        FixtureManager, "prepare_v2",
        lambda *args, **kwargs: provider_calls.append("prepare"),
    )
    for method in ("provision", "await_ready", "destroy"):
        monkeypatch.setattr(
            PodmanComposeFixtureProvider, method,
            lambda *args, _method=method, **kwargs: provider_calls.append(_method),
        )
    with pytest.raises(engine.StopWorkflow, match="FIXTURE_EXECUTION_UNAVAILABLE"):
        engine.DefaultOrchestrator(engine.WorkflowContext(
            repo.root, roadmap, guard_state, guide=guide, fixture_specs=specs,
        ))
    with pytest.raises(engine.StopWorkflow, match="FIXTURE_EXECUTION_UNAVAILABLE"):
        engine.DefaultOrchestrator(engine.WorkflowContext(
            repo.root, roadmap, guard_state, guide=guide,
            fixture_selection=("rustfs",),
        ))
    assert not guard_state.exists()
    assert provider_calls == []


def _run_installed_agent_workflow(
    tmp_path: Path,
    monkeypatch,
    *,
    name: str,
    adapter,
    expected_identity: dict[str, str],
) -> None:
    context = {
        "code": "FIXTURE_QUALIFICATION_FAILED",
        "process_form": "UNCLASSIFIED",
    }
    try:
        _run_installed_agent_workflow_body(
            tmp_path, monkeypatch, name=name, adapter=adapter,
            expected_identity=expected_identity, context=context,
        )
    except AssertionError as error:
        if not getattr(error, "code", None):
            error.code = context["code"]
        if not getattr(error, "process_form", None):
            error.process_form = context["process_form"]
        raise


def _run_installed_agent_workflow_body(
    tmp_path: Path,
    monkeypatch,
    *,
    name: str,
    adapter,
    expected_identity: dict[str, str],
    context: dict[str, str],
) -> None:
    assert_runtime()
    _patch_scope(monkeypatch)
    adapter_kind = expected_identity["adapter"]
    assert adapter_kind in {"codex", "pi"}
    assert adapter.identity() == expected_identity
    assert [item for item in NATIVE_AGENT_SPECS] == [
        ("rustfs", "RUSTFS_"), ("edge", "EDGE_"),
    ]
    case = tmp_path / name
    case.mkdir()
    repo = make_repo(case)
    shutil.copyfile(_NATIVE_AGENT_HELPER, repo.root / "fixture_native_agent_task.py")
    (repo.root / "fixture_native_agent_task.py").chmod(0o644)
    repo.commit("add native agent qualification task helper")
    base_commit = repo.git("rev-parse", "HEAD").decode("utf-8").strip()

    specs = {
        "rustfs": spec_for("rustfs", export_prefix="RUSTFS_"),
        "edge": spec_for("edge", export_prefix="EDGE_"),
    }
    for spec in specs.values():
        for export_name in spec.exports:
            monkeypatch.delenv(export_name, raising=False)
    for control in ("CODEGRINDER_FIXTURE_PROBE_MARKER", "CODEGRINDER_FIXTURE_PROBE_URL"):
        monkeypatch.delenv(control, raising=False)
    monkeypatch.setenv(
        "PYTHONPATH",
        os.pathsep.join([str(ROOT / "tests"), str(ROOT / "src")]),
    )
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")
    monkeypatch.setenv(
        "CODEGRINDER_CHECK_ARTIFACT_DIR", str(case / "stale-check-artifacts"),
    )

    installed_executable = _resolve_installed_cli(adapter.executable, case)
    pi_witness = None
    if adapter_kind == "pi":
        pi_witness = resolve_installed_pi_witness(installed_executable)
    preflight = adapter.preflight(PreflightTask(
        repo=repo.root, phase="code", timeout_seconds=90,
    ))
    assert preflight.ok, f"installed {adapter.executable} preflight failed: {preflight.code}"

    provider = PodmanComposeFixtureProvider(runner=SubprocessPodmanRunner())
    secrets = _capture_generated_secrets(provider)
    runtime = _owned_runtime(case, repo, provider)
    nonce = os.urandom(16).hex()
    helper_path = repo.root / "fixture_native_agent_task.py"
    expected_command = _native_helper_command(helper_path, nonce)
    _assert_native_no_preexisting_receipt(
        repo.root, evidence=None, adapter_kind=adapter_kind,
        expected_process_identity={},
    )
    prompt, expected_source = _native_agent_prompt(
        helper_path, nonce, adapter_kind,
    )
    first_bucket = case / "verify-rustfs-bucket"
    second_bucket = case / "verify-edge-bucket"
    first_result = case / "verify-rustfs-result"
    second_result = case / "verify-edge-result"
    sequence = case / "verify-sequence"
    first_script = _s3_script(
        case / "check-rustfs.py", "RUSTFS_", result=first_result,
        sequence=sequence, label="1", bucket_observation=first_bucket,
    )
    second_script = _s3_head_script(
        case / "check-edge.py", "EDGE_", result=second_result,
        sequence=sequence, label="2", bucket_observation=second_bucket,
        create_first=True,
    )
    checks = [f"{sys.executable} {first_script}", f"{sys.executable} {second_script}"]
    settings = CodingSettings(
        timeout_seconds=900, backoff=BackoffSettings(enabled=False),
    )
    orchestrator = _workflow_orchestrator(
        case, repo, specs, runtime, adapter, checks, ["rustfs", "edge"],
        coding_settings=settings,
    )
    coding_id = _begin(orchestrator, repo.root, "CODE")
    observer = None
    host_witness = None
    try:
        if adapter_kind == "codex":
            observer = _CodexHostWitnessObserver(
                checkout_root=repo.root,
                helper_script=helper_path,
                nonce=nonce,
                interpreter=sys.executable,
                secrets=secrets,
            )
            _install_codex_witness_observer(orchestrator, observer, coding_id)
        with engine.single_runner(case / "state"):
            code_result = orchestrator._coding(repo.root, "P1", "code", prompt)
    finally:
        if observer is not None:
            observer.stop_and_join()
            host_witness = observer.witness()
    code_attempt = orchestrator.entry("P1")["execution"]
    _finish(orchestrator)

    context["code"] = "FIXTURE_QUALIFICATION_FAILED"
    assert code_result.adapter == expected_identity["adapter"]
    assert code_result.model == expected_identity["model"]
    assert code_result.status == "COMPLETED" and code_result.exit_code == 0
    assert code_result.attempt_id == coding_id
    _assert_verified_coding_report(
        code_result, orchestrator.artifact("P1"), pr_id="P1", phase="code",
        fixup_number=0, attempt_id=coding_id,
    )
    assert code_result.tool_calls >= 1, "installed agent must perform a tool call"
    context["code"] = "FIXTURE_PROCESS_IDENTITY_INVALID"
    entry = orchestrator.entry("P1")
    admissions = [
        item for item in entry["step_attempt_admissions"]
        if item["attempt_id"] == coding_id
    ]
    assert len(admissions) == 1
    assert admissions[0]["stage"] == "CODE"
    assert admissions[0]["step"] == "code"
    assert admissions[0]["number"] == 1
    assert admissions[0]["agent_identity"] == expected_identity
    assert entry["step_attempt_counts"]["code"] == 1
    assert code_attempt["id"] == coding_id
    assert code_attempt["agent_identity"] == expected_identity
    assert code_attempt["launch_state"] == "LAUNCHED"

    context["code"] = "FIXTURE_OWNERSHIP_INVALID"
    store = FixtureStore(case / "state")
    coding_op = store.read_operation(coding_id)
    assert coding_op is not None
    coding_records = [store.read_instance(item) for item in coding_op["instance_ids"]]
    assert all(record is not None for record in coding_records)
    _assert_owned_operation_records(
        coding_op, coding_records, ["rustfs", "edge"], stage="CODE",
    )
    for record in coding_records:
        _assert_owned_resources_absent(record)

    def validate_payload(payload, _evidence):
        context["process_form"] = "UNCLASSIFIED"
        pi_fallback = None
        if adapter_kind == "pi":
            pi_fallback = _pi_fallback_evidence(
                adapter, expected_identity, code_result, case, pi_witness,
            )
        context["code"] = "FIXTURE_PROCESS_IDENTITY_INVALID"
        _assert_installed_agent_binding(
            payload, coding_op, code_attempt,
            adapter_kind=adapter_kind,
            checkout_root=repo.root, expected_nonce=nonce,
            records=coding_records, expected_executable=installed_executable,
            expected_identity=expected_identity, pi_witness=pi_witness,
            pi_fallback=pi_fallback,
            secrets=secrets,
            host_witness=host_witness,
            expected_attempt_id=coding_id,
            expected_helper_command=expected_command,
        )
        context["process_form"] = _validated_process_form(
            adapter_kind, payload, code_attempt["process"],
        )

    agent_receipt, native_evidence = _accept_and_persist_native_agent_evidence(
        repo=repo,
        code_result=code_result,
        attempt_id=coding_id,
        adapter_kind=adapter_kind,
        expected_command=expected_command,
        expected_nonce=nonce,
        checkout_root=repo.root,
        expected_identity=expected_identity,
        expected_process_identity=code_attempt["process"],
        base_commit=base_commit,
        expected_source=expected_source,
        validate_payload=validate_payload,
    )
    del native_evidence
    context["process_form"] = _validated_process_form(
        adapter_kind, agent_receipt, code_attempt["process"],
    )
    _check_native_agent_receipt(agent_receipt)
    context["code"] = "FIXTURE_PROCESS_IDENTITY_INVALID"
    receipt_file = native_agent_receipt_path(repo.root)
    assert receipt_file.stat().st_mode & 0o077 == 0
    assert receipt_file.parent.stat().st_mode & 0o077 == 0
    context["code"] = "FIXTURE_OWNERSHIP_INVALID"
    code_observations = [item["bucket"] for item in agent_receipt["fixtures"]]
    assert len(set(code_observations)) == 2
    with pytest.raises(AssertionError, match="owned bucket mismatch"):
        _assert_owned_bucket_binding(coding_records[0], code_observations[1])

    verify_id = _begin(orchestrator, repo.root, "VERIFY")
    _verify(orchestrator, repo.root)
    verify_attempt = orchestrator.entry("P1")["execution"]
    _finish(orchestrator)
    assert orchestrator.entry("P1")["stage"] == "PUBLISH"
    assert orchestrator.entry("P1")["latest_verify_attempt"] == verify_id
    assert verify_id != coding_id
    verify_op = store.read_operation(verify_id)
    assert verify_op is not None
    verify_records = [store.read_instance(item) for item in verify_op["instance_ids"]]
    assert all(record is not None for record in verify_records)
    _assert_owned_operation_records(
        verify_op, verify_records, ["rustfs", "edge"], stage="VERIFY",
    )
    assert verify_attempt["id"] == verify_id
    assert verify_attempt["launch_state"] == "LAUNCHED"
    assert verify_attempt["process"] == verify_op["workload"]["process"]
    assert process_status(verify_op["workload"]["process"]) == "EXITED"
    for record in verify_records:
        _assert_owned_resources_absent(record)

    verify_dir = case / "state" / "artifacts" / "P1" / f"verify-{verify_id}"
    metadata_paths = sorted(verify_dir.glob("check-*.json"))
    assert [path.name for path in metadata_paths] == ["check-0.json", "check-1.json"]
    metadata = [json.loads(path.read_text(encoding="utf-8")) for path in metadata_paths]
    first_observed = first_bucket.read_text(encoding="utf-8")
    second_observed = second_bucket.read_text(encoding="utf-8")
    _assert_native_verify_pair(
        metadata, sequence.read_text(encoding="utf-8"),
        first_observed, second_observed, verify_records, coding_records,
    )
    assert first_result.read_text(encoding="utf-8") in ("200", "204")
    assert second_result.read_text(encoding="utf-8") == "200"
    with pytest.raises(AssertionError, match="owned bucket mismatch"):
        _assert_owned_bucket_binding(
            verify_records[0], second_observed, prior_record=coding_records[0],
        )
    with pytest.raises(AssertionError, match="owned bucket mismatch"):
        _assert_native_verify_pair(
            metadata, sequence.read_text(encoding="utf-8"),
            second_observed, first_observed, verify_records, coding_records,
        )
    all_instance_ids = [
        record["instance_id"] for record in [*coding_records, *verify_records]
    ]
    assert len(set(all_instance_ids)) == 4
    assert len({*code_observations, first_observed, second_observed}) == 4
    assert verify_op["operation_id"] == verify_id
    for record in verify_records:
        assert record["instance_id"] not in coding_op["instance_ids"]
        assert "cg-" + record["instance_id"] not in code_observations

    assert len(secrets) == 8
    assert len(set(secrets)) == 8
    _assert_secrets_not_persisted(
        secrets, case / "state", repo.root / ".git" / "codegrinder-agent",
    )
    for secret in secrets:
        assert secret not in (repo.root / "src" / "qualified.py").read_text(encoding="utf-8")
    for path in (case / "state").rglob("*"):
        if path.is_file():
            assert path.stat().st_mode & 0o077 == 0, f"state file is not private: {path}"

    _assert_internal_no_runtime_fixture_guard(
        case, repo, specs, case / "roadmap.md", case / "guide.md", monkeypatch,
    )


def test_n21_installed_codex_complete_owned_workflow(tmp_path, monkeypatch):
    _run_installed_agent_workflow(
        tmp_path, monkeypatch,
        name="n21-codex",
        adapter=CodexCodingAdapter(),
        expected_identity={
            "adapter": "codex", "model": "gpt-6-sol", "reasoning_effort": "high",
        },
    )


def test_n22_installed_pi_complete_owned_workflow(tmp_path, monkeypatch):
    _run_installed_agent_workflow(
        tmp_path, monkeypatch,
        name="n22-pi",
        adapter=PiAdapter(),
        expected_identity={
            "adapter": "pi", "provider": "deepseek",
            "model": "deepseek-flash", "reasoning_effort": "high",
        },
    )


# ---------------------------------------------------------------------------
# FIXTURE-06-C public native fixture admission qualification (P23-P29)
# ---------------------------------------------------------------------------


def _public_disposable_repo(case: Path, *, with_helper: bool = True):
    """Create a disposable trusted repo with a local origin/main remote.

    The file URL host is a parseable repository host while Git still resolves
    the local bare path; publication is intercepted only at PUBLISH.
    """
    case.mkdir(parents=True, exist_ok=True)
    repo = make_repo(case)
    if with_helper:
        shutil.copyfile(_NATIVE_AGENT_HELPER, repo.root / "fixture_native_agent_task.py")
        (repo.root / "fixture_native_agent_task.py").chmod(0o644)
        (repo.root / "src").mkdir()
        (repo.root / "src" / ".gitkeep").write_bytes(b"")
        repo.commit("add native agent qualification helper")
    remote = Path("/tmp") / f"cg-fixture-e2e-{unique_suffix()}.git"
    subprocess.run(["git", "init", "--bare", "-q", str(remote)], check=True)
    repo.git("branch", "-M", "main")
    repo.git("remote", "add", "origin", f"file://github.com{remote}")
    repo.git("push", "-q", "-u", "origin", "main")
    repo.git("fetch", "-q", "origin", "main")
    return repo, remote


def _public_workflow_paths(repo_root: Path, roadmap: Path) -> tuple[Path, Path]:
    """Derive public state/worktree paths without creating state or worktrees."""
    state = cli.state_directory(
        Path(os.path.realpath(repo_root)), roadmap.resolve(),
    )
    return state, state / "worktrees" / "P1"


def _public_native_helper_command(worktree: Path, nonce: str) -> str:
    """Canonical absolute helper invocation for the public managed checkout."""
    return _native_helper_command(
        worktree / "fixture_native_agent_task.py", nonce,
    )


def _public_input_digests(paths: list[Path]) -> dict[str, str]:
    return {
        str(path): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(paths)
    }


def _public_prompt_files(prompts: Path) -> list[Path]:
    return sorted(path for path in prompts.rglob("*") if path.is_file())


def _public_fixture_tables(fixtures: list[tuple[str, str]]) -> list[str]:
    lines: list[str] = []
    for fixture_id, prefix in fixtures:
        lines.extend([
            f"[fixtures.{fixture_id}]",
            'provider = "podman-compose"',
            "startup_timeout_seconds = 120",
            f"[fixtures.{fixture_id}.settings]",
            'compose_file = "fixtures/rustfs/compose.yaml"',
            'service = "rustfs"',
            f"[fixtures.{fixture_id}.settings.ports]",
            "RUSTFS_PORT = 9000",
            "RUSTFS_CONSOLE_PORT = 9001",
            f"[fixtures.{fixture_id}.settings.generated_env]",
            'RUSTFS_ACCESS_KEY = "access-key"',
            'RUSTFS_SECRET_KEY = "random-secret"',
            f"[fixtures.{fixture_id}.readiness]",
            'type = "s3"',
            'health_path = "/health"',
            'endpoint = "${endpoint.RUSTFS_PORT}"',
            'region = "us-east-1"',
            'access_key = "${generated.RUSTFS_ACCESS_KEY}"',
            'secret_key = "${generated.RUSTFS_SECRET_KEY}"',
            f"[fixtures.{fixture_id}.exports]",
            f'{prefix}ENDPOINT = "${{endpoint.RUSTFS_PORT}}"',
            f'{prefix}REGION = "us-east-1"',
            f'{prefix}BUCKET = "${{namespace}}"',
            f'{prefix}ACCESS_KEY = "${{generated.RUSTFS_ACCESS_KEY}}"',
            f'{prefix}SECRET_KEY = "${{generated.RUSTFS_SECRET_KEY}}"',
            "",
        ])
    return lines


def _write_public_config(
    path: Path,
    *,
    fixtures: list[tuple[str, str]],
    code_identity: dict[str, str],
    prompts_dir: Path | None = None,
    roadmap_path: Path | None = None,
) -> None:
    lines = ["[authentication]", "check_before_each_step = false"]
    if roadmap_path is not None:
        lines.extend([
            "[plan.roadmap]",
            f"path = {json.dumps(str(roadmap_path))}",
        ])
    if prompts_dir is not None:
        lines.extend([
            "[prompts]",
            f"directory = {json.dumps(str(prompts_dir))}",
            'lookup = "first"',
        ])
    lines.extend(["[steps.code]", f'adapter = {json.dumps(code_identity["adapter"])}'])
    if "provider" in code_identity:
        lines.append(f'provider = {json.dumps(code_identity["provider"])}')
    lines.extend([
        f'model = {json.dumps(code_identity["model"])}',
        f'reasoning_effort = {json.dumps(code_identity["reasoning_effort"])}',
    ])
    lines.extend(_public_fixture_tables(fixtures))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


_PUBLIC_CHECK_MODE_TWO = "TWO_ORDERED_CHECKS"
_PUBLIC_CHECK_MODE_HELD = "ONE_HELD_CHECK"
_PUBLIC_CHECK_MODES = frozenset({
    _PUBLIC_CHECK_MODE_TWO, _PUBLIC_CHECK_MODE_HELD,
})


def _public_check_mode_count(check_mode: object) -> int:
    if check_mode == _PUBLIC_CHECK_MODE_TWO:
        return 2
    if check_mode == _PUBLIC_CHECK_MODE_HELD:
        return 1
    raise ValueError("public check mode is invalid")


def _write_public_roadmap(
    path: Path,
    *,
    adapter_kind: str,
    nonce: str,
    helper_command: str,
    fixtures: list[str],
    checks: list[str],
    check_mode: str,
) -> None:
    expected_count = _public_check_mode_count(check_mode)
    if len(checks) != expected_count:
        raise ValueError(
            "public check mode requires exactly "
            f"{expected_count} roadmap checks"
        )
    fixture_section = ""
    if fixtures:
        fixture_section = (
            "### Fixtures\n"
            + "".join(f"- {item}\n" for item in fixtures)
            + "\n"
        )
    checks_section = "".join(f"- {item}\n" for item in checks)
    acceptance = (
        "- The single listed mandatory check executes in order with fresh owned fixtures."
        if check_mode == _PUBLIC_CHECK_MODE_HELD
        else "- Both mandatory checks execute in order with fresh owned fixtures."
    )
    path.write_text(
        "\n".join([
            "# Public fixture qualification roadmap",
            "",
            "version: 2",
            "roadmap-revision: public-fixture-e2e",
            "base-branch: main",
            "command-timeout-seconds: 1800",
            "merge-mode: manual",
            "required-checks:",
            "- tests",
            "",
            "## P1: Public fixture qualification",
            "",
            "### Goal",
            f"Create only `src/qualified.py` with exact content `QUALIFIED = \"{nonce}\"` plus one newline. "
            f"{_native_command_instruction(adapter_kind, helper_command)}",
            "",
            "### Dependencies",
            "- none",
            "",
            "### Acceptance",
            f"- `src/qualified.py` contains exactly `QUALIFIED = \"{nonce}\"` plus one newline.",
            acceptance,
            "",
            "### Allowed Paths",
            "- src/**",
            "",
            fixture_section + "### Checks",
            checks_section,
        ]),
        encoding="utf-8",
    )


_CHECK_SCRIPT_TEMPLATE = """\
import http.client, json, os, pathlib, stat, sys, time, uuid

sys.path.insert(0, __TESTS__)
from fixture_runtime_support import IndependentS3

EXPECTED_SOURCE = __EXPECTED_SOURCE__
FIXTURE_ID = __FIXTURE_ID__
PREFIX = __PREFIX__
CODING_RECORDS = pathlib.Path(__RECORDS__)
CODING_SEQUENCE = pathlib.Path(__SEQUENCE__)
ORDINAL = __ORDINAL__
LABEL = __LABEL__
HOLD_MARKER = __HOLD_MARKER__
RESULT_MAX_BYTES = 16 * 1024
EXPORT_SUFFIXES = ("ENDPOINT", "REGION", "BUCKET", "ACCESS_KEY", "SECRET_KEY")


class CheckOutcome(Exception):
    def __init__(self, outcome, exit_code, reason_code):
        super().__init__(reason_code)
        self.outcome = outcome
        self.exit_code = exit_code
        self.reason_code = reason_code


def _artifact_error(reason_code):
    return CheckOutcome("ENVIRONMENT_FAILURE", 125, reason_code)


def _open_private_directory(path, *, require_empty):
    raw = str(path)
    if not raw or not os.path.isabs(raw) or "\\0" in raw:
        raise _artifact_error("ARTIFACT_DIRECTORY_INVALID")
    if os.path.realpath(raw) != raw:
        raise _artifact_error("ARTIFACT_DIRECTORY_INVALID")
    try:
        info = os.lstat(raw)
    except OSError:
        raise _artifact_error("ARTIFACT_DIRECTORY_INVALID") from None
    if (
        stat.S_ISLNK(info.st_mode)
        or not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_mode & 0o077
    ):
        raise _artifact_error("ARTIFACT_DIRECTORY_INVALID")
    if require_empty:
        try:
            entries = os.listdir(raw)
        except OSError:
            raise _artifact_error("ARTIFACT_DIRECTORY_INVALID") from None
        if entries:
            raise _artifact_error("ARTIFACT_DIRECTORY_NOT_EMPTY")
    try:
        return os.open(
            raw,
            os.O_RDONLY
            | getattr(os, "O_DIRECTORY", 0)
            | getattr(os, "O_NOFOLLOW", 0),
        )
    except OSError:
        raise _artifact_error("ARTIFACT_DIRECTORY_INVALID") from None


def _validate_artifact_directory(path):
    descriptor = _open_private_directory(path, require_empty=True)
    os.close(descriptor)


def _write_private_file(directory, name, payload):
    descriptor = _open_private_directory(directory, require_empty=False)
    temporary = f".{name}.{uuid.uuid4().hex}.tmp"
    created = False
    try:
        try:
            os.stat(name, dir_fd=descriptor, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise _artifact_error("ARTIFACT_ENTRY_EXISTS")
        try:
            descriptor_file = os.open(
                temporary,
                os.O_WRONLY
                | os.O_CREAT
                | os.O_EXCL
                | getattr(os, "O_NOFOLLOW", 0),
                0o600,
                dir_fd=descriptor,
            )
            created = True
            try:
                os.fchmod(descriptor_file, 0o600)
                offset = 0
                while offset < len(payload):
                    offset += os.write(descriptor_file, payload[offset:])
                os.fsync(descriptor_file)
            finally:
                os.close(descriptor_file)
            os.replace(
                temporary,
                name,
                src_dir_fd=descriptor,
                dst_dir_fd=descriptor,
            )
            created = False
            os.fsync(descriptor)
        finally:
            if created:
                try:
                    os.unlink(temporary, dir_fd=descriptor)
                except OSError:
                    pass
    except CheckOutcome:
        raise
    except OSError:
        raise _artifact_error("EVIDENCE_WRITE_FAILED") from None
    finally:
        os.close(descriptor)


def _append_private(path, payload):
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        descriptor = os.open(
            str(path),
            os.O_WRONLY
            | os.O_CREAT
            | os.O_APPEND
            | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
    except OSError:
        raise _artifact_error("EVIDENCE_WRITE_FAILED") from None
    try:
        try:
            info = os.fstat(descriptor)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or info.st_nlink != 1
            ):
                raise _artifact_error("EVIDENCE_WRITE_FAILED")
            os.fchmod(descriptor, 0o600)
            offset = 0
            while offset < len(payload):
                offset += os.write(descriptor, payload[offset:])
            os.fsync(descriptor)
        except CheckOutcome:
            raise
        except OSError:
            raise _artifact_error("EVIDENCE_WRITE_FAILED") from None
    finally:
        os.close(descriptor)


def _run_check(artifact_dir):
    source = pathlib.Path("src/qualified.py")
    try:
        content = source.read_bytes()
    except FileNotFoundError:
        raise CheckOutcome("TEST_FAILURE", 21, "SOURCE_MISSING") from None
    except OSError:
        raise CheckOutcome("ENVIRONMENT_FAILURE", 26, "SOURCE_UNAVAILABLE") from None
    if content != EXPECTED_SOURCE.encode("utf-8"):
        raise CheckOutcome("TEST_FAILURE", 21, "SOURCE_CONTENT_MISMATCH")
    values = {}
    for suffix in EXPORT_SUFFIXES:
        value = os.environ.get(PREFIX + suffix)
        if not isinstance(value, str) or not value:
            raise CheckOutcome(
                "ENVIRONMENT_FAILURE", 24, "FIXTURE_EXPORT_MISSING",
            )
        values[suffix] = value
    try:
        client = IndependentS3(
            values["ENDPOINT"],
            values["REGION"],
            values["ACCESS_KEY"],
            values["SECRET_KEY"],
        )
    except (OSError, ValueError, AssertionError, http.client.HTTPException):
        raise CheckOutcome(
            "ENVIRONMENT_FAILURE", 25, "S3_TRANSPORT_FAILURE",
        ) from None
    bucket = values["BUCKET"]
    try:
        created = client.create_bucket(bucket)
    except (OSError, ValueError, AssertionError, http.client.HTTPException):
        raise CheckOutcome(
            "ENVIRONMENT_FAILURE", 25, "S3_TRANSPORT_FAILURE",
        ) from None
    if created not in (200, 204):
        raise CheckOutcome("TEST_FAILURE", 22, "BUCKET_CREATE_FAILED")
    try:
        head = client.head_bucket(bucket)
    except (OSError, ValueError, AssertionError, http.client.HTTPException):
        raise CheckOutcome(
            "ENVIRONMENT_FAILURE", 25, "S3_TRANSPORT_FAILURE",
        ) from None
    if head != 200:
        raise CheckOutcome("TEST_FAILURE", 23, "BUCKET_HEAD_FAILED")
    observation = {
        "fixture_id": FIXTURE_ID,
        "bucket": bucket,
        "status": head,
        "create_status": created,
        "head_status": head,
        "ordinal": ORDINAL,
    }
    encoded = (
        json.dumps(observation, sort_keys=True, separators=(",", ":")) + "\\n"
    ).encode("utf-8")
    if artifact_dir is not None:
        _write_private_file(artifact_dir, "observation.json", encoded)
        if HOLD_MARKER is not None:
            marker = pathlib.Path(HOLD_MARKER)
            _write_private_file(
                str(marker.parent), marker.name, b"started",
            )
            while True:
                time.sleep(0.2)
    else:
        _append_private(CODING_RECORDS, encoded)
        _append_private(CODING_SEQUENCE, LABEL.encode("utf-8"))
    return "PASS", 0, "SOURCE_AND_BUCKET_VERIFIED"


def _main():
    supplied = "CODEGRINDER_CHECK_ARTIFACT_DIR" in os.environ
    artifact_dir = None
    try:
        if supplied:
            raw = os.environ.get("CODEGRINDER_CHECK_ARTIFACT_DIR", "")
            if not raw or not os.path.isabs(raw) or "\\0" in raw:
                raise _artifact_error("ARTIFACT_DIRECTORY_INVALID")
            artifact_dir = pathlib.Path(raw)
            _validate_artifact_directory(artifact_dir)
        try:
            outcome, exit_code, reason_code = _run_check(artifact_dir)
        except CheckOutcome as exc:
            outcome, exit_code, reason_code = (
                exc.outcome, exc.exit_code, exc.reason_code,
            )
        except Exception:
            outcome, exit_code, reason_code = (
                "UNKNOWN", 1, "UNEXPECTED_CHECK_FAILURE",
            )
        if artifact_dir is not None:
            report = {
                "version": 1,
                "outcome": outcome,
                "exit_code": exit_code,
                "reason_code": reason_code,
            }
            payload = (
                json.dumps(report, sort_keys=True, separators=(",", ":")) + "\\n"
            ).encode("utf-8")
            if len(payload) > RESULT_MAX_BYTES:
                print(
                    "FIXTURE_CHECK_FAILED reason=RESULT_TOO_LARGE",
                    file=sys.stderr,
                )
                return 125
            try:
                _write_private_file(artifact_dir, "result.json", payload)
            except CheckOutcome:
                print(
                    "FIXTURE_CHECK_FAILED reason=EVIDENCE_WRITE_FAILED",
                    file=sys.stderr,
                )
                return 125
        if outcome == "PASS":
            print(
                "FIXTURE_CHECK_PASSED "
                f"fixture_id={FIXTURE_ID} reason={reason_code}"
            )
        else:
            print(
                "FIXTURE_CHECK_FAILED "
                f"fixture_id={FIXTURE_ID} outcome={outcome} "
                f"reason={reason_code}",
                file=sys.stderr,
            )
        return exit_code
    except CheckOutcome as exc:
        print(
            "FIXTURE_CHECK_FAILED "
            f"outcome={exc.outcome} reason={exc.reason_code}",
            file=sys.stderr,
        )
        return exc.exit_code


if __name__ == "__main__":
    raise SystemExit(_main())
"""


def _public_check_script(
    path: Path,
    *,
    fixture_id: str,
    prefix: str,
    nonce: str,
    records: Path,
    sequence: Path,
    label: str,
    check_mode: str,
    hold_marker: Path | None = None,
) -> Path:
    expected_count = _public_check_mode_count(check_mode)
    if expected_count == 1 and hold_marker is None:
        raise ValueError("held check mode requires a hold marker")
    if expected_count == 2 and hold_marker is not None:
        raise ValueError("two-check mode does not accept a hold marker")
    expected_source = f'QUALIFIED = "{nonce}"\n'
    replacements = {
        "__TESTS__": repr(str(ROOT / "tests")),
        "__EXPECTED_SOURCE__": repr(expected_source),
        "__FIXTURE_ID__": repr(fixture_id),
        "__PREFIX__": repr(prefix),
        "__RECORDS__": repr(str(records)),
        "__SEQUENCE__": repr(str(sequence)),
        "__ORDINAL__": str(int(label)),
        "__LABEL__": repr(label),
        "__HOLD_MARKER__": repr(str(hold_marker)) if hold_marker is not None else "None",
    }
    text = _CHECK_SCRIPT_TEMPLATE
    for key, value in replacements.items():
        text = text.replace(key, value)
    path.write_text(text, encoding="utf-8")
    return path


def _publish_public_check_scripts(
    repo, scripts: list[Path],
) -> None:
    assert scripts and all(path.is_file() for path in scripts)
    repo.commit("add public check scripts")
    repo.git("push", "-q", "origin", "main")
    repo.git("fetch", "-q", "origin", "main")


def _assert_public_roadmap_scripts(
    roadmap: Path, worktree: Path, scripts: list[tuple[str, Path]],
) -> None:
    checks_section = roadmap.read_text(encoding="utf-8").split(
        "### Checks\n", 1,
    )[1].strip().splitlines()
    assert checks_section == [
        f"- {sys.executable} {name}" for name, _source in scripts
    ]
    for name, source in scripts:
        target = worktree / name
        info = target.lstat()
        assert not stat.S_ISLNK(info.st_mode) and stat.S_ISREG(info.st_mode)
        assert target.read_bytes() == source.read_bytes()


def _write_public_prompt_templates(
    prompts: Path,
    *,
    adapter_kind: str,
    nonce: str,
    helper_command: str,
    plan_ready: bool = True,
    check_mode: str,
) -> None:
    _public_check_mode_count(check_mode)
    plan_dir = prompts / "plan"
    code_dir = prompts / "code"
    blocker_dir = prompts / "blocker"
    for directory in (plan_dir, code_dir, blocker_dir):
        directory.mkdir(parents=True, exist_ok=True)
    expected = f'QUALIFIED = "{nonce}"\n'
    if check_mode == _PUBLIC_CHECK_MODE_HELD:
        plan_check_step = (
            "3. Execute the single listed mandatory RustFS check once in the listed order.\n"
        )
        plan_effects = (
            "The plan must state that, aside from src/qualified.py, the only permitted filesystem effects are "
            "the listed RustFS check running once during ordinary coding without CODEGRINDER_CHECK_ARTIFACT_DIR "
            "creating or appending only its already implemented private test-owned standalone observation and "
            "order receipts outside the repository; during independent VERIFY the orchestrator supplies the "
            "private artifact directory and the held check writes its own private observation.json there, writes "
            "the existing private one-shot hold marker outside the repository, and then remains live until P28 "
            "delivers SIGINT. An intentionally interrupted invocation has no completed result.json and is not a "
            "passed check; any completed failure follows the check's existing result protocol. The plan must forbid "
            "the worker from creating or editing those receipts or the hold marker directly, modifying any other "
            "repository file besides src/qualified.py, altering workflow state, committing, pushing or bypassing a "
            "check. "
        )
        code_check_step = (
            "3. Run the single listed mandatory RustFS check once in the listed order.\n"
        )
        code_effects = (
            "If CODEGRINDER_CHECK_ARTIFACT_DIR is absent, the listed RustFS check runs once during ordinary "
            "coding and may create or append only its already implemented private test-owned standalone "
            "observation and order receipts outside the repository; do not create or edit those receipts or the "
            "hold marker directly. During independent VERIFY the orchestrator supplies the private artifact "
            "directory and the held check writes its own private observation.json there, writes the existing "
            "private one-shot hold marker outside the repository, and then remains live until P28 delivers "
            "SIGINT. An intentionally interrupted invocation has no completed result.json and is not a passed "
            "check; any completed failure follows the check's existing result protocol. "
        )
    else:
        plan_check_step = (
            "3. Execute every mandatory roadmap check in the listed order.\n"
        )
        plan_effects = (
            "The plan must state that, aside from src/qualified.py, the only permitted filesystem effects are the two "
            "listed mandatory checks running during coding without CODEGRINDER_CHECK_ARTIFACT_DIR creating or "
            "appending only their already implemented private test-owned standalone observation and order receipts "
            "outside the repository; during independent VERIFY those checks write their own supplied-directory "
            "private observation.json and result.json. The plan must forbid the worker from creating or editing those "
            "receipts directly, modifying any other repository file besides src/qualified.py, altering workflow state, "
            "committing, pushing or bypassing a check. "
        )
        code_check_step = "3. Run every mandatory roadmap check in the listed order.\n"
        code_effects = (
            "If CODEGRINDER_CHECK_ARTIFACT_DIR is absent, the two listed mandatory checks may create or append only "
            "their already implemented private test-owned standalone observation and order receipts outside the "
            "repository; do not create or edit those receipts directly. During independent VERIFY the checks write "
            "their own supplied-directory private observation.json and result.json. "
        )
    if plan_ready:
        plan_body = (
            "Return only one JSON object conforming to the supplied plan schema.\n"
            "For P1 return status READY, an empty blocker string, and a plan_markdown of at least 300 characters "
            "with the exact sections ## Scope, ## Steps, ## Tests, ## Decision Matrix and ## Stop Conditions.\n"
            "The Steps section must require exactly these actions:\n"
            f"1. Create only src/qualified.py whose exact bytes are {expected!r}; do not modify any other repository file.\n"
            f"2. {_native_command_instruction(adapter_kind, helper_command)}\n"
            + plan_check_step
            + plan_effects
            + "Include deterministic decision rules and stop conditions in the remaining sections so the low-reasoning "
            "coding worker can complete the work without improvising. Do not create or modify any files.\n"
        )
    else:
        plan_body = (
            "Return only one JSON object conforming to the supplied plan schema.\n"
            "For P1 return status BLOCKED, blocker exactly "
            '"operator correction required for public resume qualification", and an empty plan_markdown string. '
            "Do not create or modify any files.\n"
        )
    (plan_dir / "general.prompt.txt").write_text(plan_body, encoding="utf-8")
    (blocker_dir / "general.prompt.txt").write_text(
        "Return only one JSON object conforming to the supplied blocker schema.\n"
        'Return status OPERATOR_REQUIRED, summary "Operator correction is required before planning can proceed.", '
        'and resolution_prompt as an empty string. Do not create or modify any files.\n',
        encoding="utf-8",
    )
    (code_dir / "general.prompt.txt").write_text(
        "Return a concise completion report after performing these exact actions only:\n"
        f"1. Create only src/qualified.py whose exact bytes are {expected!r}. Do not create or modify any other "
        "repository file.\n"
        f"2. {_native_command_instruction(adapter_kind, helper_command)}\n"
        + code_check_step
        + code_effects
        + "Do not create commits or pushes, modify any other repository file besides src/qualified.py, alter "
        "workflow state, create or edit any other receipt or state file, or bypass a check. On any failure stop "
        "and report it without retrying or editing unrelated files.\n",
        encoding="utf-8",
    )


def _p25_initial_run_command(
    config: Path, roadmap: Path, guide: Path,
) -> list[str]:
    return [
        "run", "--pr", "P1", "--fixtures", "edge",
        "--conf", str(config), "-r", str(roadmap), "-g", str(guide),
    ]


def _p25_crash_continuation_command(
    config: Path, roadmap: Path, guide: Path,
) -> list[str]:
    # Ordinary continuation reconciles the interrupted VERIFY before selecting
    # the next roadmap PR; explicit --pr would refuse the unresolved attempt.
    return [
        "run", "--conf", str(config),
        "-r", str(roadmap), "-g", str(guide),
    ]


def _public_child_command(
    config: Path, roadmap: Path, guide: Path, *,
    fault: str = "none", marker: Path | None = None,
    diagnostic_path: Path | None = None, sentinel: Path | None = None,
    fixtures: str | None = None, invocation_id: str | None = None,
    invocation_fixtures: str | None = None, ordinary_run: bool = False,
) -> list[str]:
    command = [
        sys.executable, str(ROOT / "tests" / "fixture_public_workflow_child.py"),
        "--config", str(config), "--roadmap", str(roadmap),
        "--guide", str(guide), "--fault", fault,
    ]
    if ordinary_run:
        command.append("--ordinary-run")
    if marker is not None:
        command.extend(["--marker", str(marker)])
    if diagnostic_path is not None:
        command.extend(["--diagnostic-file", str(diagnostic_path)])
    if sentinel is not None:
        command.extend(["--publication-sentinel", str(sentinel)])
    if fixtures is not None:
        command.extend(["--fixtures", fixtures])
    if invocation_id is not None:
        command.extend(["--invocation-id", invocation_id])
    if invocation_fixtures is not None:
        command.extend(["--invocation-fixtures", invocation_fixtures])
    return command


def _public_child_environment(
    base: dict[str, str] | None = None,
) -> dict[str, str]:
    environment = dict(os.environ if base is None else base)
    entries = [str(ROOT / "tests"), str(ROOT / "src"), str(ROOT / "scripts")]
    existing = environment.get("PYTHONPATH")
    if existing:
        entries.append(existing)
    environment["PYTHONPATH"] = os.pathsep.join(entries)
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    return environment


def _run_public_child(
    repo_root: Path, config: Path, roadmap: Path, guide: Path, *,
    fault: str = "none", marker: Path | None = None,
    diagnostic_path: Path | None = None, sentinel: Path | None = None,
    fixtures: str | None = None, timeout: float = 1800.0,
) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        _public_child_command(
            config, roadmap, guide, fault=fault, marker=marker,
            diagnostic_path=diagnostic_path, sentinel=sentinel,
            fixtures=fixtures,
        ),
        cwd=repo_root, env=_public_child_environment(),
        capture_output=True, text=True, timeout=timeout,
    )
    setattr(result, "child_diagnostic_path", diagnostic_path)
    return result


def _start_public_child(
    repo_root: Path, config: Path, roadmap: Path, guide: Path, *,
    diagnostic_path: Path, sentinel: Path | None = None,
    fixtures: str | None = None, invocation_id: str | None = None,
    invocation_fixtures: str | None = None, ordinary_run: bool = False,
) -> subprocess.Popen[str]:
    child = subprocess.Popen(
        _public_child_command(
            config, roadmap, guide, diagnostic_path=diagnostic_path,
            sentinel=sentinel, fixtures=fixtures,
            invocation_id=invocation_id,
            invocation_fixtures=invocation_fixtures,
            ordinary_run=ordinary_run,
        ),
        cwd=repo_root, env=_public_child_environment(),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    setattr(child, "child_diagnostic_path", diagnostic_path)
    if invocation_id is not None:
        setattr(child, "invocation_id", invocation_id)
    return child


class _BoundedCapture:
    def __init__(self, limit: int = 32 * 1024) -> None:
        self._limit = limit
        self._text = ""
        self._truncated = False

    def write(self, value: object) -> int:
        text = value if isinstance(value, str) else str(value)
        combined = self._text + text
        if len(combined) > self._limit:
            self._truncated = True
            self._text = combined[-self._limit:]
        else:
            self._text = combined
        return len(text)

    def flush(self) -> None:
        return None

    def getvalue(self) -> str:
        return self._text

    def truncated(self) -> bool:
        return self._truncated


def _extract_exact_cli_code(output: str, allowed: set[str]) -> str | None:
    token = parse_workflow_stop_code(output)
    return token if token is not None and token in allowed else None


_PUBLIC_FAILURE_ATTRIBUTE = "public_workflow_failure"
_PUBLIC_CHECK_ATTRIBUTE = "public_check_observation"


def _unique_json_object(pairs: list[tuple[str, object]]) -> dict:
    value: dict = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate key")
        value[key] = item
    return value


def _public_state_snapshot(state_dir: Path, pr_id: str = "P1") -> dict[str, object]:
    state_file = Path(state_dir) / "state.json"
    empty: dict[str, object] = {
        "status": "ABSENT", "attempt_counter": 0, "attempt_id": None,
        "stage": None, "entry": None, "execution": None,
    }
    try:
        info = state_file.lstat()
    except FileNotFoundError:
        return empty
    except OSError:
        return {**empty, "status": "INVALID"}
    if (
        stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode)
        or info.st_size > 1024 * 1024
    ):
        return {**empty, "status": "INVALID"}
    try:
        descriptor = os.open(
            state_file, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
        )
        try:
            raw = os.read(descriptor, 1024 * 1024 + 1)
        finally:
            os.close(descriptor)
        if len(raw) > 1024 * 1024:
            raise ValueError("state exceeds bound")
        data = json.loads(
            raw.decode("utf-8"), object_pairs_hook=_unique_json_object,
        )
    except (OSError, UnicodeError, ValueError, RecursionError):
        return {**empty, "status": "INVALID"}
    if not isinstance(data, dict):
        return {**empty, "status": "INVALID"}
    prs = data.get("prs")
    if not isinstance(prs, dict):
        return {**empty, "status": "INVALID"}
    entry = prs.get(pr_id)
    if entry is None:
        return empty
    if not isinstance(entry, dict):
        return {**empty, "status": "INVALID"}
    execution = entry.get("execution")
    if execution is not None and not isinstance(execution, dict):
        return {**empty, "status": "INVALID"}
    counter = entry.get("attempt_counter")
    if counter is not None and (type(counter) is not int or counter < 0):
        return {**empty, "status": "INVALID"}
    attempt_id = execution.get("id") if isinstance(execution, dict) else None
    if attempt_id is not None and not isinstance(attempt_id, str):
        return {**empty, "status": "INVALID"}
    stage = None
    for candidate in (
        entry.get("stage"),
        execution.get("stage") if isinstance(execution, dict) else None,
    ):
        if isinstance(candidate, str) and candidate in engine.STAGES:
            stage = candidate
            break
    return {
        "status": "PRESENT",
        "attempt_counter": counter if counter is not None else 0,
        "attempt_id": attempt_id,
        "stage": stage,
        "entry": entry,
        "execution": execution,
    }


def _public_workflow_baseline(
    state_dir: Path, pr_id: str = "P1",
) -> dict[str, object]:
    return _public_state_snapshot(state_dir, pr_id)


def _public_attempt_step_result(
    state_dir: Path, pr_id: str, attempt_id: str, *,
    snapshot: dict[str, object] | None = None,
    require_current: bool = True,
    fallback_stage: str | None = None,
) -> tuple[str, str | None, str | None]:
    current = snapshot or _public_state_snapshot(state_dir, pr_id)
    status = current.get("status")
    entry = current.get("entry")
    execution = current.get("execution")
    if status == "ABSENT":
        if require_current:
            return "INVALID", None, None
        entry, execution = None, None
    elif status != "PRESENT" or not isinstance(entry, dict):
        return "INVALID", None, None
    stage: str | None = None
    if isinstance(execution, dict) and execution.get("id") == attempt_id:
        candidate = execution.get("stage")
        if not isinstance(candidate, str) or candidate not in engine.STAGES:
            return "INVALID", None, None
        stage = candidate
    elif require_current:
        return "INVALID", None, None
    candidates: list[object] = []
    if isinstance(entry, dict):
        rows = entry.get("step_results")
        if rows is not None:
            if not isinstance(rows, list):
                return "INVALID", None, None
            for row in rows:
                if not isinstance(row, dict):
                    continue
                if row.get("attempt_id") != attempt_id:
                    continue
                row_stage = row.get("stage")
                if not isinstance(row_stage, str) or row_stage not in engine.STAGES:
                    return "INVALID", None, None
                if stage is None:
                    stage = row_stage
                elif row_stage != stage:
                    return "INVALID", None, None
                candidates.append(row)
    audit = None
    audit_path = Path(state_dir) / "attempts" / pr_id / f"{attempt_id}.json"
    try:
        info = audit_path.lstat()
    except FileNotFoundError:
        pass
    except OSError:
        return "INVALID", None, None
    else:
        if (
            stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode)
            or info.st_size > 1024 * 1024
        ):
            return "INVALID", None, None
        try:
            descriptor = os.open(
                audit_path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
            )
            try:
                raw = os.read(descriptor, 1024 * 1024 + 1)
            finally:
                os.close(descriptor)
            if len(raw) > 1024 * 1024:
                raise ValueError("audit exceeds bound")
            audit = json.loads(
                raw.decode("utf-8"), object_pairs_hook=_unique_json_object,
            )
        except (OSError, UnicodeError, ValueError, RecursionError):
            return "INVALID", None, None
        if not isinstance(audit, dict):
            return "INVALID", None, None
        if (
            audit.get("id") != attempt_id or audit.get("pr_id") != pr_id
            or audit.get("stage") not in engine.STAGES
        ):
            return "INVALID", None, None
        audit_stage = audit.get("stage")
        if stage is None:
            stage = audit_stage
        elif audit_stage != stage:
            return "INVALID", None, None
        if "step_result" in audit and audit.get("step_result") is not None:
            candidates.append(audit["step_result"])
    if isinstance(execution, dict) and execution.get("id") == attempt_id:
        if "step_result" in execution and execution.get("step_result") is not None:
            candidates.append(execution["step_result"])
    if stage is None:
        if fallback_stage is not None and fallback_stage in engine.STAGES:
            stage = fallback_stage
    if not candidates:
        return "ABSENT", None, None
    if stage is None:
        return "INVALID", None, None
    verdicts: set[str | None] = set()
    for candidate in candidates:
        if not isinstance(candidate, dict):
            return "INVALID", None, None
        if candidate.get("attempt_id") != attempt_id:
            return "INVALID", None, None
        if candidate.get("stage") != stage:
            return "INVALID", None, None
        verdict = candidate.get("verdict")
        if verdict is not None and (
            not isinstance(verdict, str)
            or re.fullmatch(r"[A-Z][A-Z0-9_]{0,79}", verdict) is None
        ):
            return "INVALID", None, None
        verdicts.add(verdict)
    if len(verdicts) != 1:
        return "INVALID", None, None
    if require_current and stage in ("CODE", "CODE_FIXUP") and any(
        row.get("execution_status") == "FAILED" for row in candidates
    ):
        # A null verdict alone cannot establish agreement between two failures.
        # Bind the diagnostic to this execution and its immutable attempt journal.
        if not isinstance(execution, dict) or not isinstance(audit, dict):
            return "INVALID", None, None
        result = execution.get("step_result")
        if (
            execution.get("pr_id") != pr_id or execution.get("status") != "FAILED"
            or any(audit.get(key) != execution.get(key) for key in (
                "status", "launch_state", "reason_code", "fixture_probe_failure", "step_result",
            ))
            or not isinstance(result, dict) or any(row != result for row in candidates)
            or result.get("step") != "code" or result.get("functional_outcome") is not None
            or result.get("verdict") is not None
            or ("fixture_probe_failure" in execution and execution.get("launch_state") != "NOT_STARTED")
        ):
            return "INVALID", None, None
    return "VALID", stage, next(iter(verdicts))


def _public_workflow_failure_observation(
    state_dir: Path, pr_id: str, baseline: dict[str, object],
    output: str, *, truncated: bool = False,
) -> dict[str, object]:
    def record(
        correlation: str, stage: str | None = None,
        attempt_id: str | None = None, stop_code: str | None = None,
        step_stage: str | None = None, step_verdict: str | None = None,
    ) -> dict[str, object]:
        value = {
            "correlation_status": correlation,
            "workflow_stage": stage,
            "attempt_id": attempt_id,
            "stop_code": stop_code,
            "step_stage": step_stage,
            "step_verdict": step_verdict,
        }
        assert validate_public_workflow_failure(value) is not None
        return value

    stop_code = parse_workflow_stop_code(output, truncated=truncated)
    current = _public_state_snapshot(state_dir, pr_id)
    if current.get("status") == "ABSENT":
        return record("ABSENT", stop_code=stop_code)
    if current.get("status") != "PRESENT":
        return record("INVALID", stop_code=stop_code)
    stage = current.get("stage") if isinstance(current.get("stage"), str) else None
    if not isinstance(baseline, dict) or baseline.get("status") not in (
        "PRESENT", "ABSENT",
    ):
        return record("INVALID", stage, stop_code=stop_code)
    if baseline.get("status") == "PRESENT":
        baseline_counter = baseline.get("attempt_counter")
        baseline_attempt = baseline.get("attempt_id")
        if type(baseline_counter) is not int or baseline_counter < 0:
            return record("INVALID", stage, stop_code=stop_code)
        if baseline_attempt is not None and not isinstance(baseline_attempt, str):
            return record("INVALID", stage, stop_code=stop_code)
    else:
        baseline_counter = 0
        baseline_attempt = None
    post_counter = current.get("attempt_counter")
    post_attempt = current.get("attempt_id")
    if type(post_counter) is not int or post_counter < 0:
        return record("INVALID", stage, stop_code=stop_code)
    if post_attempt is not None and not workflow_attempt_id_valid(post_attempt):
        return record("INVALID", stage, stop_code=stop_code)
    if post_counter == baseline_counter:
        if post_attempt == baseline_attempt:
            return record("STALE", stage, stop_code=stop_code)
        return record("INVALID", stage, stop_code=stop_code)
    if post_counter < baseline_counter:
        return record("INVALID", stage, stop_code=stop_code)
    expected_id = f"{pr_id}-{post_counter:08d}"
    if post_attempt != expected_id:
        return record("INVALID", stage, stop_code=stop_code)
    result_status, step_stage, step_verdict = _public_attempt_step_result(
        state_dir, pr_id, expected_id, snapshot=current, require_current=True,
    )
    if result_status == "INVALID":
        return record("INVALID", stage, stop_code=stop_code)
    failure = record(
        "CURRENT", stage, expected_id, stop_code, step_stage, step_verdict,
    )
    execution = current.get("execution")
    if step_stage in ("CODE", "CODE_FIXUP") and isinstance(execution, dict):
        result = execution.get("step_result")
        if isinstance(result, dict) and result.get("execution_status") == "FAILED":
            # A CLI stop token and a durable failure have different provenance.
            # Never derive either from the exception text or from an older step.
            failure["execution_failure"] = {
                "execution_status": "FAILED",
                "failure_category": result.get("failure_category"),
                "error_code": result.get("error_code"),
                "reason_code": execution.get("reason_code"),
                "probe": execution.get("fixture_probe_failure"),
            }
            if validate_public_workflow_failure(failure) is None:
                return record("INVALID", stage, stop_code=stop_code)
    return failure


def _read_public_child_correlation(
    path: Path | None, expected_exit_code: int,
    expected_attempt_id: str | None, *,
    expected_stage: str | None = None,
) -> tuple[str, object | None]:
    if not isinstance(path, Path):
        return "ABSENT", None
    try:
        path.lstat()
    except FileNotFoundError:
        return "ABSENT", None
    except OSError:
        return "INVALID", None
    try:
        diagnostic = read_child_diagnostic(
            path, expected_exit_code=expected_exit_code,
        )
    except ChildDiagnosticError:
        return "INVALID", None
    if diagnostic.status != "AVAILABLE":
        return "INVALID", None
    if expected_attempt_id is None:
        return "CURRENT", diagnostic
    if diagnostic.attempt_id is None:
        return "ABSENT", None
    if not workflow_attempt_id_valid(diagnostic.attempt_id):
        return "INVALID", None
    if (
        expected_stage is not None and diagnostic.workflow_stage is not None
        and diagnostic.workflow_stage != expected_stage
    ):
        return "INVALID", None
    if diagnostic.attempt_id != expected_attempt_id:
        return "STALE", diagnostic
    return "CURRENT", diagnostic


def _public_child_exit_failure_observation(
    state_dir: Path, pr_id: str, expected_attempt_id: str,
    correlation: str, diagnostic: object,
    baseline: dict[str, object] | None = None,
) -> dict[str, object]:
    def record(
        status: str, stage: str | None = None,
        attempt_id: str | None = None, stop_code: str | None = None,
        step_stage: str | None = None, step_verdict: str | None = None,
    ) -> dict[str, object]:
        value = {
            "correlation_status": status,
            "workflow_stage": stage,
            "attempt_id": attempt_id,
            "stop_code": stop_code,
            "step_stage": step_stage,
            "step_verdict": step_verdict,
        }
        assert validate_public_workflow_failure(value) is not None
        return value

    current = _public_state_snapshot(state_dir, pr_id)
    stage = current.get("stage") if isinstance(current.get("stage"), str) else None
    child_stage = (
        getattr(diagnostic, "workflow_stage", None)
        if diagnostic is not None else None
    )
    stop_code = None
    if (
        diagnostic is not None
        and getattr(diagnostic, "status", None) == "AVAILABLE"
        and getattr(diagnostic, "record_type", None) == "return"
    ):
        candidate = getattr(diagnostic, "stop_code", None)
        if isinstance(candidate, str) and candidate in WORKFLOW_STOP_CODES:
            stop_code = candidate
    if correlation != "CURRENT" or diagnostic is None:
        status = correlation if correlation != "CURRENT" else "INVALID"
        return record(status, stage, stop_code=stop_code)
    if isinstance(child_stage, str) and child_stage in engine.STAGES:
        stage = child_stage
    result_status, step_stage, step_verdict = _public_attempt_step_result(
        state_dir, pr_id, expected_attempt_id, snapshot=current,
        require_current=False, fallback_stage=stage,
    )
    if result_status == "INVALID":
        return record("INVALID", stage, stop_code=stop_code)
    return record(
        "CURRENT", stage, expected_attempt_id, stop_code,
        step_stage if result_status == "VALID" else None,
        step_verdict if result_status == "VALID" else None,
    )


def _public_plan_stop_failure_observation(
    state_dir: Path, pr_id: str, baseline: dict[str, object] | None,
    code: object, diagnostic_path: object,
) -> dict[str, object]:
    """Correlate one early checkpoint PLAN stop with current private evidence."""
    def record(
        status: str, stage: str | None = None,
        attempt_id: str | None = None, stop_code: str | None = None,
        step_stage: str | None = None, step_verdict: str | None = None,
    ) -> dict[str, object]:
        value = {
            "correlation_status": status,
            "workflow_stage": stage,
            "attempt_id": attempt_id,
            "stop_code": stop_code,
            "step_stage": step_stage,
            "step_verdict": step_verdict,
        }
        assert validate_public_workflow_failure(value) is not None
        return value

    stop_code: str | None = None
    child_status = "ABSENT"
    child_attempt: str | None = None
    diagnostic = None
    if isinstance(diagnostic_path, Path):
        try:
            diagnostic_path.lstat()
        except FileNotFoundError:
            child_status = "ABSENT"
        except OSError:
            child_status = "INVALID"
        else:
            child_status = "INVALID"
            if type(code) is int and -255 <= code <= 255:
                try:
                    diagnostic = read_child_diagnostic(
                        diagnostic_path, expected_exit_code=code,
                    )
                except ChildDiagnosticError:
                    diagnostic = None
            if (
                diagnostic is not None
                and diagnostic.status == "AVAILABLE"
                and diagnostic.record_type == "return"
            ):
                raw_stop = diagnostic.stop_code
                if isinstance(raw_stop, str) and raw_stop in WORKFLOW_STOP_CODES:
                    stop_code = raw_stop
                raw_stage = diagnostic.workflow_stage
                raw_attempt = diagnostic.attempt_id
                if (
                    raw_stage == "PLAN"
                    and stop_code is not None
                ):
                    if raw_attempt is None:
                        child_status = "ABSENT"
                    elif not workflow_attempt_id_valid(raw_attempt):
                        child_status = "INVALID"
                    else:
                        child_status = "VALID"
                        child_attempt = raw_attempt

    current = _public_state_snapshot(state_dir, pr_id)
    stage = current.get("stage") if isinstance(current.get("stage"), str) else None
    if current.get("status") == "ABSENT":
        return record("ABSENT", stop_code=stop_code)
    if current.get("status") != "PRESENT":
        return record("INVALID", stop_code=stop_code)
    if not isinstance(baseline, dict) or baseline.get("status") not in (
        "PRESENT", "ABSENT",
    ):
        return record("INVALID", stage, stop_code=stop_code)
    if baseline.get("status") == "PRESENT":
        baseline_counter = baseline.get("attempt_counter")
        baseline_attempt = baseline.get("attempt_id")
        if type(baseline_counter) is not int or baseline_counter < 0:
            return record("INVALID", stage, stop_code=stop_code)
        if baseline_attempt is not None and not isinstance(baseline_attempt, str):
            return record("INVALID", stage, stop_code=stop_code)
    else:
        baseline_counter = 0
        baseline_attempt = None
    post_counter = current.get("attempt_counter")
    post_attempt = current.get("attempt_id")
    if type(post_counter) is not int or post_counter < 0:
        return record("INVALID", stage, stop_code=stop_code)
    if post_attempt is not None and not workflow_attempt_id_valid(post_attempt):
        return record("INVALID", stage, stop_code=stop_code)
    if post_counter == baseline_counter:
        if post_attempt == baseline_attempt:
            return record("STALE", stage, stop_code=stop_code)
        return record("INVALID", stage, stop_code=stop_code)
    if post_counter < baseline_counter:
        return record("INVALID", stage, stop_code=stop_code)
    expected_id = f"{pr_id}-{post_counter:08d}"
    if post_attempt != expected_id:
        return record("INVALID", stage, stop_code=stop_code)
    if child_status == "INVALID":
        return record("INVALID", stage, stop_code=stop_code)
    if child_status == "ABSENT":
        return record("ABSENT", stage, stop_code=stop_code)
    if child_attempt != expected_id:
        return record("STALE", stage, stop_code=stop_code)
    result_status, step_stage, step_verdict = _public_attempt_step_result(
        state_dir, pr_id, expected_id, snapshot=current, require_current=True,
    )
    if result_status == "ABSENT":
        return record("ABSENT", "PLAN", stop_code=stop_code)
    if result_status == "INVALID":
        return record("INVALID", "PLAN", stop_code=stop_code)
    if step_stage != "PLAN" or step_verdict != "BLOCKED":
        return record("INVALID", "PLAN", stop_code=stop_code)
    return record(
        "CURRENT", "PLAN", expected_id, stop_code, "PLAN", "BLOCKED",
    )


def _private_observation_directory(path: Path) -> bool | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    except OSError:
        return False
    if (
        stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid() or info.st_mode & 0o077
    ):
        return False
    try:
        if path.resolve() != path:
            return False
    except OSError:
        return False
    return True


def _read_private_observation_file(path: Path, limit: int) -> bytes:
    info = path.lstat()
    if (
        stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid() or info.st_nlink != 1
        or info.st_mode & 0o077 or info.st_size > limit
    ):
        raise ValueError("unsafe observation file")
    if path.resolve() != path:
        raise ValueError("non-canonical observation file")
    descriptor = os.open(
        path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
    )
    try:
        body = os.read(descriptor, limit + 1)
    finally:
        os.close(descriptor)
    if len(body) > limit:
        raise ValueError("observation file exceeds bound")
    return body


def _public_check_observation(
    state_dir: Path, pr_id: str, attempt_id: str, *, index: int = 0,
) -> dict[str, object]:
    def empty(status: str) -> dict[str, object]:
        value = {
            "status": status,
            "index": None,
            "exit_code": None,
            "classification": None,
            "reason": None,
            "report_outcome": None,
            "report_reason_code": None,
        }
        assert validate_public_check_observation(value) is not None
        return value

    def incomplete(
        index_value: int | None = None, exit_code: int | None = None,
        classification: str | None = None, reason: str | None = None,
    ) -> dict[str, object]:
        value = {
            "status": "INCOMPLETE",
            "index": index_value,
            "exit_code": exit_code,
            "classification": classification,
            "reason": reason,
            "report_outcome": None,
            "report_reason_code": None,
        }
        assert validate_public_check_observation(value) is not None
        return value

    state_root = Path(state_dir)
    if not state_root.is_absolute():
        return empty("INVALID")
    verify_dir = (
        state_root / "artifacts" / pr_id / f"verify-{attempt_id}"
    )
    directory_state = _private_observation_directory(verify_dir)
    if directory_state is None:
        return empty("ABSENT")
    if not directory_state:
        return empty("INVALID")
    metadata_path = verify_dir / f"check-{index}.json"
    try:
        metadata_info = metadata_path.lstat()
    except FileNotFoundError:
        artifact_dir = verify_dir / f"check-{index}-artifacts"
        artifact_state = _private_observation_directory(artifact_dir)
        if artifact_state is None:
            return empty("ABSENT")
        if not artifact_state:
            return empty("INVALID")
        try:
            (artifact_dir / "result.json").lstat()
        except FileNotFoundError:
            return incomplete(index, None)
        except OSError:
            return empty("INVALID")
        return empty("INVALID")
    except OSError:
        return empty("INVALID")
    if (
        stat.S_ISLNK(metadata_info.st_mode)
        or not stat.S_ISREG(metadata_info.st_mode)
        or metadata_info.st_uid != os.getuid()
        or metadata_info.st_nlink != 1
        or metadata_info.st_mode & 0o077
        or metadata_info.st_size > 64 * 1024
    ):
        return empty("INVALID")
    try:
        body = _read_private_observation_file(metadata_path, 64 * 1024)
        metadata = json.loads(
            body.decode("utf-8"), object_pairs_hook=_unique_json_object,
        )
    except (OSError, UnicodeError, ValueError, RecursionError):
        return empty("INVALID")
    if not isinstance(metadata, dict):
        return empty("INVALID")
    base_keys = {
        "index", "command", "exit_code", "classification", "reason",
        "stdout_path", "stderr_path",
    }
    complete_keys = base_keys | {"artifact_dir", "check_protocol"}
    allowed_keys = complete_keys | {"execution_scope"}
    keys = set(metadata)
    if not base_keys <= keys or keys - allowed_keys:
        return empty("INVALID")
    if "execution_scope" in metadata and metadata["execution_scope"] != "host-only":
        return empty("INVALID")
    if type(metadata.get("index")) is not int or metadata.get("index") != index:
        return empty("INVALID")
    classification = metadata.get("classification")
    reason = metadata.get("reason")
    if (
        not isinstance(classification, str)
        or classification not in {"PASS", "NEGATIVE", "ENVIRONMENT", "UNKNOWN"}
        or not isinstance(reason, str) or reason not in PUBLIC_CHECK_REASONS
    ):
        return empty("INVALID")
    command = metadata.get("command")
    if not isinstance(command, str) or not command or len(command) > 65536:
        return empty("INVALID")
    for key in ("stdout_path", "stderr_path"):
        value = metadata.get(key)
        if not isinstance(value, str) or not value:
            return empty("INVALID")
        path_value = Path(value)
        if not path_value.is_absolute() or path_value.parent != verify_dir:
            return empty("INVALID")
        try:
            if path_value.resolve() != path_value:
                return empty("INVALID")
            path_value.relative_to(verify_dir)
        except (OSError, ValueError):
            return empty("INVALID")
    exit_code = metadata.get("exit_code")
    if exit_code is None:
        if not complete_keys <= keys:
            keys = keys | {"artifact_dir", "check_protocol"}
        if classification != "ENVIRONMENT" or reason not in (
            "VERIFY_RUNNER_FAILED", "VERIFY_ENVIRONMENT_FAILURE",
        ):
            return empty("INVALID")
        if complete_keys <= set(metadata):
            expected_artifact_dir = (
                verify_dir / f"check-{index}-artifacts"
            )
            if metadata.get("artifact_dir") != str(expected_artifact_dir):
                return empty("INVALID")
            if metadata.get("check_protocol") != {"status": "ABSENT"}:
                return empty("INVALID")
        return incomplete(index, None, classification, reason)
    if type(exit_code) is not int or not -255 <= exit_code <= 255:
        return empty("INVALID")
    if not complete_keys <= keys:
        return empty("INVALID")
    expected_artifact_dir = verify_dir / f"check-{index}-artifacts"
    if metadata.get("artifact_dir") != str(expected_artifact_dir):
        return empty("INVALID")
    if not isinstance(metadata.get("check_protocol"), dict):
        return empty("INVALID")
    try:
        protocol = check_artifacts.result(expected_artifact_dir, exit_code)
    except (OSError, ValueError, RuntimeError):
        return empty("INVALID")
    if protocol.get("status") == "INVALID":
        return empty("INVALID")
    if protocol != metadata.get("check_protocol"):
        return empty("INVALID")
    report_outcome = None
    report_reason = None
    if protocol.get("status") == "VALID":
        report = protocol.get("report")
        if not isinstance(report, dict):
            return empty("INVALID")
        report_outcome = report.get("outcome")
        report_reason = report.get("reason_code")
        expected_classification = {
            "PASS": "PASS",
            "TEST_FAILURE": "NEGATIVE",
            "ENVIRONMENT_FAILURE": "ENVIRONMENT",
            "UNKNOWN": "UNKNOWN",
        }.get(report_outcome)
        if expected_classification != classification:
            return empty("INVALID")
    elif protocol.get("status") != "ABSENT":
        return empty("INVALID")
    value = {
        "status": "VALID",
        "index": index,
        "exit_code": exit_code,
        "classification": classification,
        "reason": reason,
        "report_outcome": report_outcome,
        "report_reason_code": report_reason,
    }
    if validate_public_check_observation(value) is None:
        return empty("INVALID")
    return value


def _assert_public_boundary_marker(
    marker: Path, *, expected_attempt_id: str, expected_pr_id: str = "P1",
) -> dict:
    info = marker.lstat()
    assert not stat.S_ISLNK(info.st_mode) and stat.S_ISREG(info.st_mode)
    assert info.st_uid == os.getuid() and info.st_nlink == 1
    assert info.st_mode & 0o077 == 0
    assert info.st_size <= 1024
    payload = json.loads(marker.read_text(encoding="utf-8"))
    assert payload == {
        "version": 1,
        "boundary": "before_verify_admission",
        "pr_id": expected_pr_id,
        "attempt_id": expected_attempt_id,
        "stage": "VERIFY",
        "operation_id": expected_attempt_id,
        "operation_phase": "READY",
        "workload_launched": False,
    }
    return payload


def _intercept_public_publication(monkeypatch) -> dict[str, object]:
    observation: dict[str, object] = {"invoked": 0, "calls": []}
    calls: list[dict] = []

    def publish(self, pr, wt, branch):
        entry = self.entry(pr["id"])
        observation["invoked"] = int(observation["invoked"]) + 1
        calls.append({
            "stage": entry.get("stage"),
            "published_head": entry.get("published_head"),
            "pr_number": entry.get("pr_number"),
        })
        observation["calls"] = calls
        raise engine.publication.PublicationError(
            "QUALIFICATION_PUBLICATION_INTERCEPTED"
        )
    monkeypatch.setattr(engine.DefaultOrchestrator, "publish", publish)
    return observation


def _capture_public_owned_secrets(monkeypatch) -> list[str]:
    captured: list[str] = []
    original = PodmanComposeFixtureProvider.await_ready

    def await_ready(provider, handle, context):
        connection = original(provider, handle, context)
        for name, value in connection.environment.items():
            if name.endswith(("_ACCESS_KEY", "_SECRET_KEY")):
                assert isinstance(value, str) and value
                captured.append(value)
        return connection

    monkeypatch.setattr(PodmanComposeFixtureProvider, "await_ready", await_ready)
    return captured


@contextlib.contextmanager
def _observe_public_native_workflow(monkeypatch, *, observer=None):
    """Test-only observation around the real public CLI; no production seam."""
    observed: dict[str, object] = {
        "orchestrator": None,
        "coder": None,
        "results": [],
        "started": [],
    }
    original_coding = engine.DefaultOrchestrator._coding_with_fixtures
    original_started = engine.DefaultOrchestrator._coding_started

    def coding(self, *args, **kwargs):
        observed["orchestrator"] = self
        observed["coder"] = self.coder
        result = original_coding(self, *args, **kwargs)
        observed["results"].append(result)
        return result

    def started(self, pid, child_pid):
        original_started(self, pid, child_pid)
        attempt = self.entry(pid).get("execution")
        if isinstance(attempt, dict) and attempt.get("stage") == "CODE":
            observed["started"].append(
                (attempt.get("id"), attempt.get("process")),
            )
            if observer is not None:
                observer.record_admitted(attempt.get("process"), attempt.get("id"))

    monkeypatch.setattr(engine.DefaultOrchestrator, "_coding_with_fixtures", coding)
    monkeypatch.setattr(engine.DefaultOrchestrator, "_coding_started", started)
    try:
        yield observed
    finally:
        monkeypatch.setattr(
            engine.DefaultOrchestrator, "_coding_with_fixtures", original_coding,
        )
        monkeypatch.setattr(
            engine.DefaultOrchestrator, "_coding_started", original_started,
        )


def _public_code_evidence(
    observed: dict[str, object],
    *,
    worktree: Path,
    nonce: str,
    helper_command: str,
    identity: dict[str, str],
) -> NativeHelperEvidence | None:
    results = observed.get("results")
    if not isinstance(results, list) or not results:
        return None
    code_result = results[-1]
    try:
        return _collect_native_helper_evidence(
            code_result,
            adapter_kind=identity["adapter"],
            attempt_id=getattr(code_result, "attempt_id", "") or "",
            expected_command=helper_command,
            expected_nonce=nonce,
            checkout_root=worktree,
            expected_identity=identity,
        )
    except Exception:
        return NativeHelperEvidence(
            False, "UNKNOWN", "UNKNOWN", None, None, None,
            "FIXTURE_NATIVE_EVIDENCE_AMBIGUOUS",
        )


def _public_workflow_unclassified_failure(
    *,
    entry: dict,
    evidence: NativeHelperEvidence | None,
    public_failure: dict[str, object] | None = None,
) -> AssertionError:
    """Bounded unclassified failure carrying only safe stage/native evidence."""
    stage = entry.get("stage") if isinstance(entry, dict) else None
    error = AssertionError(
        "public workflow did not record the required durable PUBLISH transition",
    )
    error.workflow_stage = (
        stage if isinstance(stage, str) and stage in engine.STAGES
        else "UNCLASSIFIED"
    )
    if evidence is not None:
        error.native_evidence = _native_evidence_dict(evidence, "NOT_ATTEMPTED")
    if public_failure is not None:
        setattr(error, _PUBLIC_FAILURE_ATTRIBUTE, public_failure)
    return error


def _assert_public_publication_boundary(
    *,
    entry: dict,
    publication_observation: dict[str, object],
    observed: dict[str, object],
    worktree: Path,
    nonce: str,
    helper_command: str,
    identity: dict[str, str],
    state_dir: Path | None = None,
    baseline: dict[str, object] | None = None,
    output: str = "",
    stderr_truncated: bool = False,
    pr_id: str = "P1",
) -> None:
    history = entry.get("history", []) if isinstance(entry, dict) else []
    has_publish = isinstance(history, list) and any(
        isinstance(item, dict) and item.get("to") == "PUBLISH"
        for item in history
    )
    invoked = publication_observation.get("invoked")
    calls = publication_observation.get("calls")
    proper_interception = (
        invoked == 1
        and isinstance(calls, list)
        and len(calls) == 1
        and isinstance(calls[0], dict)
        and calls[0].get("stage") == "PUBLISH"
        and calls[0].get("published_head") is None
        and calls[0].get("pr_number") is None
    )
    if not has_publish or not proper_interception:
        evidence = _public_code_evidence(
            observed, worktree=worktree, nonce=nonce,
            helper_command=helper_command, identity=identity,
        )
        public_failure = None
        if state_dir is not None and baseline is not None:
            public_failure = _public_workflow_failure_observation(
                state_dir, pr_id, baseline, output,
                truncated=stderr_truncated,
            )
        raise _public_workflow_unclassified_failure(
            entry=entry, evidence=evidence,
            public_failure=public_failure,
        )
    assert isinstance(entry, dict)
    assert entry.get("stage") == "STOPPED", (
        "publication boundary must end with top-level STOPPED"
    )
    assert entry.get("stopped_reason") == (
        "PublicationError: QUALIFICATION_PUBLICATION_INTERCEPTED"
    ), "publication boundary must retain the interception stop reason"
    transitions = [item for item in history if isinstance(item, dict)]
    publish_transitions = [
        item for item in transitions if item.get("to") == "PUBLISH"
    ]
    assert len(publish_transitions) == 1, (
        "publication boundary requires exactly one PUBLISH transition"
    )
    final_transition = history[-1] if history else None
    assert (
        isinstance(final_transition, dict)
        and final_transition.get("from") == "PUBLISH"
        and final_transition.get("to") == "STOPPED"
        and final_transition.get("reason") == (
            "PublicationError: QUALIFICATION_PUBLICATION_INTERCEPTED"
        )
    ), (
        "publication boundary requires a final PUBLISH-to-STOPPED "
        "transition for the interception"
    )
    execution = entry.get("execution")
    assert isinstance(execution, dict), (
        "publication boundary requires the retained execution record"
    )
    assert execution.get("stage") == "PUBLISH", (
        "publication boundary must retain the PUBLISH execution stage"
    )
    assert execution.get("status") == "FAILED", (
        "publication boundary must retain a FAILED PUBLISH execution"
    )
    assert parse_workflow_stop_code(
        output, truncated=stderr_truncated,
    ) == "QUALIFICATION_PUBLICATION_INTERCEPTED", (
        "publication boundary requires one exact untruncated interception STOP"
    )
    assert entry.get("published_head") is None, (
        "publication boundary must not record published_head"
    )
    assert entry.get("pr_number") is None, (
        "publication boundary must not record pr_number"
    )


def _validate_public_native_acceptance(
    *,
    case: Path,
    repo,
    state: Path,
    entry: dict,
    coding_id: str,
    coding_op: dict,
    coding_records: list[dict],
    expected_source: str,
    expected_identity: dict[str, str],
    nonce: str,
    helper_command: str,
    observed: dict[str, object],
    installed_executable: str,
    pi_witness: dict[str, str] | None,
    host_witness: object,
    secrets: list[str],
    base_commit: str,
) -> dict:
    results = observed.get("results")
    assert isinstance(results, list) and len(results) == 1
    code_result = results[0]
    assert code_result.attempt_id == coding_id
    assert code_result.adapter == expected_identity["adapter"]
    assert code_result.model == expected_identity["model"]
    assert code_result.status == "COMPLETED" and code_result.exit_code == 0
    assert code_result.tool_calls >= 1
    audit = json.loads(
        (state / "attempts" / "P1" / f"{coding_id}.json").read_text(
            encoding="utf-8",
        )
    )
    assert audit["id"] == coding_id
    assert audit["stage"] == "CODE"
    assert audit["launch_state"] == "LAUNCHED"
    assert audit["process"] == coding_op["workload"]["process"]
    assert process_status(audit["process"]) == "EXITED"
    admissions = [
        item for item in entry.get("step_attempt_admissions", [])
        if isinstance(item, dict) and item.get("attempt_id") == coding_id
    ]
    assert len(admissions) == 1
    assert admissions[0]["stage"] == "CODE"
    assert admissions[0]["step"] == "code"
    assert admissions[0]["number"] == 1
    assert admissions[0]["agent_identity"] == expected_identity
    assert entry.get("step_attempt_counts", {}).get("code") == 1
    assert any(
        isinstance(item, dict)
        and item.get("attempt_id") == coding_id
        and item.get("adapter") == expected_identity["adapter"]
        and item.get("model") == expected_identity["model"]
        for item in entry.get("coding_results", [])
    )
    worktree = state / "worktrees" / "P1"
    evidence = _collect_native_helper_evidence(
        code_result,
        adapter_kind=expected_identity["adapter"],
        attempt_id=coding_id,
        expected_command=helper_command,
        expected_nonce=nonce,
        checkout_root=worktree,
        expected_identity=expected_identity,
    )
    process_form = _observed_native_process_form(
        expected_identity["adapter"], evidence.payload, audit["process"],
    )
    try:
        payload = _require_native_helper_success(
            evidence,
            adapter_kind=expected_identity["adapter"],
            expected_process_identity=audit["process"],
        )
        _assert_native_source_scope(
            GitRepo(worktree), worktree,
            base_commit=base_commit,
            expected_source=expected_source,
            evidence=evidence,
            adapter_kind=expected_identity["adapter"],
            expected_process_identity=audit["process"],
        )
        assert repo.git("rev-parse", "HEAD").decode("utf-8").strip() == base_commit
        repo.git(
            "diff", "--exit-code", "--",
            "fixture_native_agent_task.py", "fixtures/rustfs/compose.yaml",
        )
        pi_fallback = None
        if expected_identity["adapter"] == "pi":
            pi_fallback = _pi_fallback_evidence(
                observed.get("coder"), expected_identity, code_result,
                case, pi_witness, state_dir=state,
            )
        validate_native_agent_receipt(
            payload,
            adapter_kind=expected_identity["adapter"],
            expected_nonce=nonce,
            records=coding_records,
            expected_process_identity=audit["process"],
            expected_executables=(
                {os.path.realpath(installed_executable)}
                if expected_identity["adapter"] == "codex" else None
            ),
            checkout_root=worktree,
            secrets=secrets,
            expected_pi_witness=pi_witness,
            pi_fallback_evidence=pi_fallback,
            expected_identity=expected_identity,
            host_witness=host_witness,
            expected_attempt_id=coding_id,
            expected_helper_interpreter=sys.executable,
            expected_helper_script=str(worktree / "fixture_native_agent_task.py"),
        )
        for item, record in zip(payload["fixtures"], coding_records):
            assert item["fixture_id"] == record["fixture_id"]
            assert item["endpoint_identity"] == _owned_endpoint(record)
            _assert_owned_bucket_binding(record, item["bucket"])
        return payload
    except AssertionError as error:
        if not getattr(error, "code", None):
            error.code = evidence.reason_code or "FIXTURE_OWNERSHIP_INVALID"
        if not getattr(error, "process_form", None):
            error.process_form = process_form
        if not getattr(error, "native_evidence", None):
            error.native_evidence = _native_evidence_dict(
                evidence, "NOT_ATTEMPTED",
            )
        raise


_PUBLIC_OBSERVATION_KEYS = frozenset({
    "fixture_id", "bucket", "status", "create_status", "head_status",
    "ordinal",
})
_PUBLIC_REASON_TOKEN = re.compile(r"[A-Z][A-Z0-9_]{0,79}")


def _assert_public_code_observations(
    observations: list[dict], sequence_text: str, fixture_ids: list[str],
) -> list[str]:
    """Validate only the ordered coding-agent check observations."""
    assert len(observations) == len(fixture_ids), (
        "exactly one coding check observation per mandatory check is required"
    )
    assert [item.get("fixture_id") for item in observations] == fixture_ids
    assert [item.get("ordinal") for item in observations] == list(
        range(1, len(fixture_ids) + 1)
    )
    assert sequence_text == "".join(
        str(index) for index in range(1, len(fixture_ids) + 1)
    )
    buckets: list[str] = []
    for item in observations:
        assert set(item) == _PUBLIC_OBSERVATION_KEYS
        assert item["create_status"] in (200, 204)
        assert item["head_status"] == 200
        assert item["status"] == item["head_status"]
        bucket = item["bucket"]
        assert isinstance(bucket, str) and bucket and "\0" not in bucket
        buckets.append(bucket)
    assert len(set(buckets)) == len(buckets)
    return buckets


def _assert_private_verify_artifact_dir(directory: Path) -> None:
    assert directory.is_absolute()
    assert str(directory) == os.path.realpath(directory)
    info = directory.lstat()
    assert not stat.S_ISLNK(info.st_mode) and stat.S_ISDIR(info.st_mode)
    assert info.st_uid == os.getuid()
    assert info.st_mode & 0o077 == 0


def _read_public_verify_observation(
    metadata: dict,
    *,
    index: int,
    expected_fixture_id: str,
    verify_dir: Path,
) -> dict:
    """Read one VERIFY observation only from its pinned check artifact dir."""
    assert metadata.get("index") == index
    assert metadata.get("classification") == "PASS"
    assert type(metadata.get("exit_code")) is int
    assert metadata["exit_code"] == 0
    raw_dir = metadata.get("artifact_dir")
    assert isinstance(raw_dir, str) and raw_dir
    artifact_dir = Path(raw_dir)
    assert artifact_dir == verify_dir / f"check-{index}-artifacts"
    _assert_private_verify_artifact_dir(artifact_dir)
    protocol = check_artifacts.result(artifact_dir, metadata["exit_code"])
    assert protocol.get("status") == "VALID"
    report = protocol.get("report")
    assert isinstance(report, dict)
    assert set(report) == {"version", "outcome", "exit_code", "reason_code"}
    assert type(report["version"]) is int and report["version"] == 1
    assert report["outcome"] == "PASS"
    assert type(report["exit_code"]) is int and report["exit_code"] == 0
    assert isinstance(report["reason_code"], str)
    assert _PUBLIC_REASON_TOKEN.fullmatch(report["reason_code"])
    observation_path = artifact_dir / "observation.json"
    info = observation_path.lstat()
    assert not stat.S_ISLNK(info.st_mode) and stat.S_ISREG(info.st_mode)
    assert info.st_uid == os.getuid()
    assert info.st_nlink == 1
    assert info.st_mode & 0o077 == 0
    assert info.st_size <= 16384
    observation = json.loads(observation_path.read_text(encoding="utf-8"))
    assert isinstance(observation, dict)
    assert set(observation) == _PUBLIC_OBSERVATION_KEYS
    assert observation["fixture_id"] == expected_fixture_id
    assert observation["ordinal"] == index + 1
    assert observation["create_status"] in (200, 204)
    assert observation["head_status"] == 200
    assert observation["status"] == observation["head_status"]
    bucket = observation["bucket"]
    assert isinstance(bucket, str) and bucket and "\0" not in bucket
    entries = sorted(path.name for path in artifact_dir.iterdir())
    assert entries == ["observation.json", "result.json"]
    return observation


def _read_public_verify_observations(
    verify_dir: Path, metadata_paths: list[Path], fixture_ids: list[str],
) -> list[dict]:
    assert [path.name for path in metadata_paths] == [
        f"check-{index}.json" for index in range(len(fixture_ids))
    ]
    observations: list[dict] = []
    for index, (path, fixture_id) in enumerate(
        zip(metadata_paths, fixture_ids),
    ):
        metadata = json.loads(path.read_text(encoding="utf-8"))
        observations.append(_read_public_verify_observation(
            metadata, index=index, expected_fixture_id=fixture_id,
            verify_dir=verify_dir,
        ))
    return observations


def _assert_public_phase_observations(
    *,
    fixture_ids: list[str],
    coding_records_path: Path,
    coding_sequence_path: Path,
    verify_dir: Path,
) -> tuple[list[str], list[str], list[dict]]:
    """Validate CODE and VERIFY observations independently by provenance."""
    coding_observations = _read_jsonl_receipt(coding_records_path)
    coding_buckets = _assert_public_code_observations(
        coding_observations,
        coding_sequence_path.read_text(encoding="utf-8"),
        fixture_ids,
    )
    metadata_paths = sorted(verify_dir.glob("check-*.json"))
    verify_observations = _read_public_verify_observations(
        verify_dir, metadata_paths, fixture_ids,
    )
    verify_buckets = [item["bucket"] for item in verify_observations]
    return coding_buckets, verify_buckets, verify_observations


def _assert_public_fixture_effects(
    *,
    case: Path,
    repo,
    state: Path,
    entry: dict,
    records_path: Path,
    sequence: Path,
    fixture_ids: list[str],
    expected_source: str,
    expected_identity: dict[str, str],
    secrets: list[str],
    native_validate,
) -> tuple[str, str]:
    history = entry.get("history", [])
    assert any(item.get("to") == "PUBLISH" for item in history)
    assert entry.get("published_head") is None
    assert entry.get("pr_number") is None
    coding_id = entry.get("latest_coding_attempt")
    verify_id = entry.get("latest_verify_attempt")
    assert isinstance(coding_id, str) and isinstance(verify_id, str)
    assert coding_id != verify_id
    store = FixtureStore(state)
    coding_op = store.read_operation(coding_id)
    verify_op = store.read_operation(verify_id)
    assert coding_op is not None and verify_op is not None
    assert coding_op["operation_id"] == coding_id
    assert verify_op["operation_id"] == verify_id
    coding_records = [store.read_instance(item) for item in coding_op["instance_ids"]]
    verify_records = [store.read_instance(item) for item in verify_op["instance_ids"]]
    assert all(record is not None for record in [*coding_records, *verify_records])
    _assert_owned_operation_records(
        coding_op, coding_records, fixture_ids, stage="CODE",
    )
    _assert_owned_operation_records(
        verify_op, verify_records, fixture_ids, stage="VERIFY",
    )
    for record in [*coding_records, *verify_records]:
        _assert_owned_resources_absent(record)
    assert set(coding_op["instance_ids"]).isdisjoint(verify_op["instance_ids"])

    agent_receipt = native_validate(
        coding_id=coding_id,
        coding_op=coding_op,
        coding_records=coding_records,
    )
    assert isinstance(agent_receipt, dict)
    coding_observations = agent_receipt.get("fixtures")
    assert isinstance(coding_observations, list)
    assert [item.get("fixture_id") for item in coding_observations] == fixture_ids
    coding_buckets: list[str] = []
    for item in coding_observations:
        assert item.get("create_status") in (200, 204)
        assert item.get("head_status") == 200
        bucket = item.get("bucket")
        assert isinstance(bucket, str) and bucket
        coding_buckets.append(bucket)
    verify_dir = state / "artifacts" / "P1" / f"verify-{verify_id}"
    coding_check_buckets, verify_buckets, _verify_observations = (
        _assert_public_phase_observations(
            fixture_ids=fixture_ids,
            coding_records_path=records_path,
            coding_sequence_path=sequence,
            verify_dir=verify_dir,
        )
    )
    assert coding_check_buckets == coding_buckets
    _assert_public_owned_bucket_bindings(
        coding_records, verify_records, coding_buckets, verify_buckets,
    )
    _assert_public_owned_bucket_oracle_controls(
        coding_records, verify_records, coding_buckets, verify_buckets,
    )

    worktree = state / "worktrees" / "P1"
    assert (worktree / "src" / "qualified.py").read_bytes() == expected_source.encode("utf-8")
    assert len(secrets) == 4 * len(fixture_ids)
    assert len(set(secrets)) == len(secrets)
    _assert_secrets_not_persisted(
        secrets, state, _private_receipt_dir(case / "public-receipts"),
    )
    return coding_id, verify_id


def _run_public_installed_workflow(
    tmp_path: Path,
    monkeypatch,
    *,
    name: str,
    identity: dict[str, str],
) -> None:
    assert_runtime()
    case = tmp_path / name
    repo, remote = _public_disposable_repo(case)
    try:
        specs = {
            "rustfs": spec_for("rustfs", export_prefix="RUSTFS_"),
            "edge": spec_for("edge", export_prefix="EDGE_"),
        }
        for spec in specs.values():
            for export_name in spec.exports:
                monkeypatch.delenv(export_name, raising=False)
        for control in ("CODEGRINDER_FIXTURE_PROBE_MARKER", "CODEGRINDER_FIXTURE_PROBE_URL"):
            monkeypatch.delenv(control, raising=False)
        monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(ROOT / "tests"), str(ROOT / "src")]))
        monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")
        stale_artifacts = case / "stale-check-artifacts"
        monkeypatch.setenv("CODEGRINDER_CHECK_ARTIFACT_DIR", str(stale_artifacts))
        state_home = case / "state-home"
        monkeypatch.setenv("XDG_STATE_HOME", str(state_home))

        config = case / "grind.toml"
        roadmap = case / "roadmap.md"
        guide = case / "guide.md"
        state, worktree = _public_workflow_paths(repo.root, roadmap)
        assert not worktree.exists() and not (state / "state.json").exists()
        nonce = os.urandom(16).hex()
        expected_source = f'QUALIFIED = "{nonce}"\n'
        helper_command = _public_native_helper_command(worktree, nonce)
        records = case / "public-check-records.jsonl"
        sequence = case / "public-check-sequence"
        checks = []
        roadmap_scripts: list[tuple[str, Path]] = []
        for index, (fixture_id, prefix) in enumerate(
            (("rustfs", "RUSTFS_"), ("edge", "EDGE_")), start=1,
        ):
            script_name = f"check-{fixture_id}.py"
            script = _public_check_script(
                repo.root / script_name, fixture_id=fixture_id, prefix=prefix,
                nonce=nonce, records=records, sequence=sequence, label=str(index),
                check_mode=_PUBLIC_CHECK_MODE_TWO,
            )
            roadmap_scripts.append((script_name, script))
            checks.append(f"{sys.executable} {script_name}")
        _publish_public_check_scripts(
            repo, [script for _name, script in roadmap_scripts],
        )
        prompts = case / "prompts"
        _write_public_prompt_templates(
            prompts, adapter_kind=identity["adapter"], nonce=nonce,
            helper_command=helper_command, plan_ready=True,
            check_mode=_PUBLIC_CHECK_MODE_TWO,
        )
        guide.write_text("Follow the roadmap and supplemental prompt templates exactly.\n", encoding="utf-8")
        _write_public_config(
            config, fixtures=[("rustfs", "RUSTFS_"), ("edge", "EDGE_")],
            code_identity=identity, prompts_dir=prompts,
        )
        _write_public_roadmap(
            roadmap, adapter_kind=identity["adapter"], nonce=nonce,
            helper_command=helper_command, fixtures=["rustfs", "edge"],
            checks=checks, check_mode=_PUBLIC_CHECK_MODE_TWO,
        )
        base_commit = repo.git("rev-parse", "HEAD").decode("utf-8").strip()
        installed_executable = _resolve_installed_cli(identity["adapter"], case)
        pi_witness = (
            resolve_installed_pi_witness(installed_executable)
            if identity["adapter"] == "pi" else None
        )
        publication_observation = _intercept_public_publication(monkeypatch)
        secrets = _capture_public_owned_secrets(monkeypatch)
        observer = None
        if identity["adapter"] == "codex":
            observer = _CodexHostWitnessObserver(
                checkout_root=worktree,
                helper_script=worktree / "fixture_native_agent_task.py",
                nonce=nonce,
                interpreter=sys.executable,
                secrets=secrets,
            )
        host_witness = None
        observed = None
        monkeypatch.chdir(repo.root)
        run_baseline = _public_workflow_baseline(state, "P1")
        try:
            with _observe_public_native_workflow(monkeypatch, observer=observer) as observed:
                stdout, stderr = _BoundedCapture(), _BoundedCapture()
                with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                    result = cli.main([
                        "run", "--pr", "P1", "--conf", str(config),
                        "-r", str(roadmap), "-g", str(guide),
                    ])
                run_stderr = stderr.getvalue()
                run_stderr_truncated = stderr.truncated()
        finally:
            if observer is not None:
                observer.stop_and_join()
                host_witness = observer.witness()
        state_file = state / "state.json"
        entry = (
            json.loads(state_file.read_text(encoding="utf-8"))["prs"]["P1"]
            if state_file.is_file() else {}
        )
        _assert_public_publication_boundary(
            entry=entry, publication_observation=publication_observation,
            observed=observed, worktree=worktree, nonce=nonce,
            helper_command=helper_command, identity=identity,
            state_dir=state, baseline=run_baseline, output=run_stderr,
            stderr_truncated=run_stderr_truncated, pr_id="P1",
        )
        assert result == 2, "public run must stop at the intercepted publication boundary"
        assert isinstance(observed, dict)
        _assert_public_roadmap_scripts(roadmap, worktree, roadmap_scripts)

        def native_validate(*, coding_id, coding_op, coding_records):
            return _validate_public_native_acceptance(
                case=case, repo=repo, state=state, entry=entry,
                coding_id=coding_id, coding_op=coding_op,
                coding_records=coding_records,
                expected_source=expected_source, expected_identity=identity,
                nonce=nonce, helper_command=helper_command, observed=observed,
                installed_executable=installed_executable,
                pi_witness=pi_witness, host_witness=host_witness,
                secrets=secrets, base_commit=base_commit,
            )

        _assert_public_fixture_effects(
            case=case, repo=repo, state=state, entry=entry,
            records_path=records, sequence=sequence,
            fixture_ids=["rustfs", "edge"], expected_source=expected_source,
            expected_identity=identity, secrets=secrets,
            native_validate=native_validate,
        )
    finally:
        shutil.rmtree(remote, ignore_errors=True)


def test_p23_public_run_installed_codex(tmp_path, monkeypatch):
    _run_public_installed_workflow(
        tmp_path, monkeypatch, name="p23-codex",
        identity={
            "adapter": "codex", "model": "gpt-6-sol", "reasoning_effort": "high",
        },
    )


def test_p24_public_run_installed_pi(tmp_path, monkeypatch):
    _run_public_installed_workflow(
        tmp_path, monkeypatch, name="p24-pi",
        identity={
            "adapter": "pi", "provider": "deepseek",
            "model": "deepseek-flash", "reasoning_effort": "high",
        },
    )


def test_p25_public_resume_retained_and_crash_continuation(tmp_path, monkeypatch):
    assert_runtime()
    case = tmp_path / "p25"
    repo, remote = _public_disposable_repo(case)
    try:
        specs = {
            "rustfs": spec_for("rustfs", export_prefix="RUSTFS_"),
            "edge": spec_for("edge", export_prefix="EDGE_"),
        }
        for spec in specs.values():
            for export_name in spec.exports:
                monkeypatch.delenv(export_name, raising=False)
        for control in ("CODEGRINDER_FIXTURE_PROBE_MARKER", "CODEGRINDER_FIXTURE_PROBE_URL"):
            monkeypatch.delenv(control, raising=False)
        monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(ROOT / "tests"), str(ROOT / "src")]))
        monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")
        monkeypatch.setenv(
            "CODEGRINDER_CHECK_ARTIFACT_DIR", str(case / "stale-check-artifacts"),
        )
        monkeypatch.setenv("XDG_STATE_HOME", str(case / "state-home"))
        identity = {
            "adapter": "codex", "model": "gpt-6-sol", "reasoning_effort": "high",
        }
        config = case / "grind.toml"
        roadmap = case / "roadmap.md"
        guide = case / "guide.md"
        state, worktree = _public_workflow_paths(repo.root, roadmap)
        assert not worktree.exists() and not (state / "state.json").exists()
        nonce = os.urandom(16).hex()
        expected_source = f'QUALIFIED = "{nonce}"\n'
        helper_command = _public_native_helper_command(worktree, nonce)
        records = case / "resume-check-records.jsonl"
        sequence = case / "resume-check-sequence"
        checks = []
        roadmap_scripts: list[tuple[str, Path]] = []
        for index, (fixture_id, prefix) in enumerate(
            (("rustfs", "RUSTFS_"), ("edge", "EDGE_")), start=1,
        ):
            script_name = f"check-{fixture_id}.py"
            script = _public_check_script(
                repo.root / script_name, fixture_id=fixture_id,
                prefix=prefix, nonce=nonce, records=records, sequence=sequence,
                label=str(index), check_mode=_PUBLIC_CHECK_MODE_TWO,
            )
            roadmap_scripts.append((script_name, script))
            checks.append(f"{sys.executable} {script_name}")
        _publish_public_check_scripts(
            repo, [script for _name, script in roadmap_scripts],
        )
        prompts = case / "prompts"
        _write_public_prompt_templates(
            prompts, adapter_kind=identity["adapter"], nonce=nonce,
            helper_command=helper_command, plan_ready=False,
            check_mode=_PUBLIC_CHECK_MODE_TWO,
        )
        guide.write_text("Follow the roadmap and supplemental prompt templates exactly.\n", encoding="utf-8")
        _write_public_config(
            config, fixtures=[("rustfs", "RUSTFS_"), ("edge", "EDGE_")],
            code_identity=identity, prompts_dir=prompts,
        )
        _write_public_roadmap(
            roadmap, adapter_kind=identity["adapter"], nonce=nonce,
            helper_command=helper_command, fixtures=["rustfs"], checks=checks,
            check_mode=_PUBLIC_CHECK_MODE_TWO,
        )
        base_commit = repo.git("rev-parse", "HEAD").decode("utf-8").strip()
        installed_executable = _resolve_installed_cli(identity["adapter"], case)
        publication_observation = _intercept_public_publication(monkeypatch)
        original_lookup = engine.publication.lookup_pr
        monkeypatch.setattr(engine.publication, "lookup_pr", lambda *a, **k: None)
        secrets = _capture_public_owned_secrets(monkeypatch)
        observer = _CodexHostWitnessObserver(
            checkout_root=worktree,
            helper_script=worktree / "fixture_native_agent_task.py",
            nonce=nonce,
            interpreter=sys.executable,
            secrets=secrets,
        )
        host_witness = None
        observed = None
        monkeypatch.chdir(repo.root)
        try:
            with _observe_public_native_workflow(monkeypatch, observer=observer) as observed:
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    first = cli.main(
                        _p25_initial_run_command(config, roadmap, guide),
                    )
                assert first == 2
                entry = json.loads(
                    (state / "state.json").read_text(encoding="utf-8"),
                )["prs"]["P1"]
                assert entry["stage"] == "STOPPED"
                assert str(entry.get("stopped_reason", "")).startswith("PLANNING_BLOCKED:")
                assert entry["fixture_selection"] == {
                    "version": 1, "cli_additions": ["edge"],
                    "effective": ["rustfs", "edge"],
                }
                assert not entry.get("latest_coding_attempt")

                _write_public_prompt_templates(
                    prompts, adapter_kind=identity["adapter"], nonce=nonce,
                    helper_command=helper_command, plan_ready=True,
                    check_mode=_PUBLIC_CHECK_MODE_TWO,
                )
                resume_baseline = _public_workflow_baseline(state, "P1")
                resume_stdout = _BoundedCapture()
                resume_stderr = _BoundedCapture()
                with contextlib.redirect_stdout(resume_stdout), contextlib.redirect_stderr(resume_stderr):
                    resumed = cli.main([
                        "resume", "--pr", "P1",
                        "--prompt",
                        "Correct the plan and proceed with the qualified implementation. The initial "
                        "--fixtures edge addition was durably admitted for this PR Cycle; the authoritative "
                        "fixture requirements block in the planner prompt supplies the validated current selection.",
                        "--conf", str(config), "-r", str(roadmap), "-g", str(guide),
                    ])
                resume_stderr_output = resume_stderr.getvalue()
                resume_stderr_truncated = resume_stderr.truncated()
        finally:
            observer.stop_and_join()
            host_witness = observer.witness()
        entry = json.loads((state / "state.json").read_text(encoding="utf-8"))["prs"]["P1"]
        _assert_public_publication_boundary(
            entry=entry, publication_observation=publication_observation,
            observed=observed, worktree=worktree, nonce=nonce,
            helper_command=helper_command, identity=identity,
            state_dir=state, baseline=resume_baseline,
            output=resume_stderr_output,
            stderr_truncated=resume_stderr_truncated, pr_id="P1",
        )
        assert resumed == 2
        _assert_public_roadmap_scripts(roadmap, worktree, roadmap_scripts)
        assert entry["fixture_selection"] == {
            "version": 1, "cli_additions": ["edge"],
            "effective": ["rustfs", "edge"],
        }
        assert any(
            isinstance(item, dict) and item.get("stage") == "PLAN"
            for item in entry.get("resume_prompts", [])
        )
        assert isinstance(observed, dict)

        def native_validate_p25(*, coding_id, coding_op, coding_records):
            return _validate_public_native_acceptance(
                case=case, repo=repo, state=state, entry=entry,
                coding_id=coding_id, coding_op=coding_op,
                coding_records=coding_records,
                expected_source=expected_source, expected_identity=identity,
                nonce=nonce, helper_command=helper_command, observed=observed,
                installed_executable=installed_executable,
                pi_witness=None, host_witness=host_witness,
                secrets=secrets, base_commit=base_commit,
            )

        _assert_public_fixture_effects(
            case=case, repo=repo, state=state, entry=entry,
            records_path=records, sequence=sequence,
            fixture_ids=["rustfs", "edge"], expected_source=expected_source,
            expected_identity=identity, secrets=secrets,
            native_validate=native_validate_p25,
        )
        monkeypatch.setattr(engine.publication, "lookup_pr", original_lookup)
    finally:
        shutil.rmtree(remote, ignore_errors=True)

    # Separate ordinary run continuation after a durable public interruption:
    # the crashed VERIFY attempt is reconciled and continued by public ``run``.
    crash_case = tmp_path / "p25-crash"
    crash_repo, crash_remote = _public_disposable_repo(
        crash_case, with_helper=True,
    )
    crash_state: Path | None = None
    crash_worktree: Path | None = None
    old_id: str | None = None
    public_invocation: dict[str, object] | None = None
    try:
        specs = {
            "rustfs": spec_for("rustfs", export_prefix="RUSTFS_"),
            "edge": spec_for("edge", export_prefix="EDGE_"),
        }
        for spec in specs.values():
            for export_name in spec.exports:
                monkeypatch.delenv(export_name, raising=False)
        for control in ("CODEGRINDER_FIXTURE_PROBE_MARKER", "CODEGRINDER_FIXTURE_PROBE_URL"):
            monkeypatch.delenv(control, raising=False)
        monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(ROOT / "tests"), str(ROOT / "src")]))
        monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")
        monkeypatch.setenv(
            "CODEGRINDER_CHECK_ARTIFACT_DIR",
            str(crash_case / "stale-check-artifacts"),
        )
        monkeypatch.setenv("XDG_STATE_HOME", str(crash_case / "state-home"))
        identity = {
            "adapter": "codex", "model": "gpt-6-sol", "reasoning_effort": "high",
        }
        crash_config = crash_case / "grind.toml"
        crash_roadmap = crash_case / "roadmap.md"
        crash_guide = crash_case / "guide.md"
        crash_state, crash_worktree = _public_workflow_paths(
            crash_repo.root, crash_roadmap,
        )
        assert not crash_worktree.exists() and not (crash_state / "state.json").exists()
        nonce = os.urandom(16).hex()
        expected_source = f'QUALIFIED = "{nonce}"\n'
        helper_command = _public_native_helper_command(crash_worktree, nonce)
        receipts = _private_receipt_dir(crash_case / "receipts")
        records = receipts / "check-records.jsonl"
        sequence = receipts / "check-sequence"
        checks: list[str] = []
        check_paths: list[Path] = []
        roadmap_scripts: list[tuple[str, Path]] = []
        for index, (fixture_id, prefix) in enumerate(
            (("rustfs", "RUSTFS_"), ("edge", "EDGE_")), start=1,
        ):
            script_name = f"check-{fixture_id}.py"
            script = _public_check_script(
                crash_repo.root / script_name, fixture_id=fixture_id,
                prefix=prefix, nonce=nonce, records=records, sequence=sequence,
                label=str(index), check_mode=_PUBLIC_CHECK_MODE_TWO,
            )
            check_paths.append(script)
            roadmap_scripts.append((script_name, script))
            checks.append(f"{sys.executable} {script_name}")
        _publish_public_check_scripts(crash_repo, check_paths)
        prompts = crash_case / "prompts"
        _write_public_prompt_templates(
            prompts, adapter_kind=identity["adapter"], nonce=nonce,
            helper_command=helper_command, plan_ready=True,
            check_mode=_PUBLIC_CHECK_MODE_TWO,
        )
        crash_guide.write_text(
            "Follow the roadmap and supplemental prompt templates exactly.\n",
            encoding="utf-8",
        )
        _write_public_config(
            crash_config, fixtures=[("rustfs", "RUSTFS_"), ("edge", "EDGE_")],
            code_identity=identity, prompts_dir=prompts,
        )
        _write_public_roadmap(
            crash_roadmap, adapter_kind=identity["adapter"], nonce=nonce,
            helper_command=helper_command, fixtures=["rustfs", "edge"],
            checks=checks, check_mode=_PUBLIC_CHECK_MODE_TWO,
        )
        base_commit = crash_repo.git("rev-parse", "HEAD").decode("utf-8").strip()
        input_paths = [
            crash_config, crash_roadmap, crash_guide,
            *_public_prompt_files(prompts), *check_paths,
        ]
        before_inputs = _public_input_digests(input_paths)
        remote_refs_before = subprocess.run(
            ["git", "-C", str(crash_remote), "for-each-ref"],
            capture_output=True, text=True, check=True,
        ).stdout

        boundary_marker = receipts / "before-verify-admission"
        checkpoint_diagnostic = new_child_diagnostic_path(crash_case)
        child = _run_public_child(
            crash_repo.root, crash_config, crash_roadmap, crash_guide,
            fault="signal_before_verify_admission",
            marker=boundary_marker, diagnostic_path=checkpoint_diagnostic,
        )
        _require_public_workflow_interrupt(child.returncode, checkpoint_diagnostic)
        checkpoint_state = json.loads(
            (crash_state / "state.json").read_text(encoding="utf-8"),
        )
        checkpoint_entry = checkpoint_state["prs"]["P1"]
        old_execution = checkpoint_entry["execution"]
        old_id = old_execution["id"]
        _assert_public_boundary_marker(
            boundary_marker, expected_attempt_id=old_id,
        )
        _require_public_workflow_interrupt(
            child.returncode, checkpoint_diagnostic,
            expected_attempt_id=old_id,
        )
        assert old_execution["stage"] == "VERIFY"
        assert old_execution["status"] == "RUNNING"
        assert old_execution["launch_state"] == "NOT_STARTED"
        assert old_execution["process"] is None
        assert "fixture_verify_admission" not in old_execution
        assert PENDING_KEY not in old_execution
        assert checkpoint_entry["attempt_counter"] == 3
        assert all(
            item.get("to") != "PUBLISH"
            for item in checkpoint_entry.get("history", [])
        )
        assert checkpoint_entry.get("published_head") is None
        assert checkpoint_entry.get("pr_number") is None
        _assert_no_check_metadata(
            crash_state / "artifacts" / "P1" / f"verify-{old_id}",
        )
        assert (crash_worktree / "src" / "qualified.py").read_bytes() == (
            expected_source.encode("utf-8")
        )
        changed, _status = _repo_changed_paths(GitRepo(crash_worktree))
        assert changed == {"src/qualified.py"}
        _assert_public_roadmap_scripts(
            crash_roadmap, crash_worktree, roadmap_scripts,
        )
        crash_store = FixtureStore(crash_state)
        old_operation = crash_store.read_operation(old_id)
        assert isinstance(old_operation, dict)
        assert old_operation["operation_id"] == old_id
        assert old_operation["stage"] == "VERIFY"
        assert old_operation["phase"] == FixturePhase.CLEANED.value
        assert old_operation["workload"] == {"launched": False, "process": None}
        assert old_operation["error"]["code"] == "FIXTURE_INTERRUPTED"
        old_records = [
            crash_store.read_instance(item)
            for item in old_operation["instance_ids"]
        ]
        assert all(isinstance(record, dict) for record in old_records)
        validate_cleaned_operation(crash_store, old_operation)
        for record in old_records:
            _assert_owned_resources_absent(record)
        # CODE ran first and its two mandatory checks completed as ordinary
        # coding observations before the interrupted VERIFY admission.
        coding_before = _read_jsonl_receipt(records)
        assert len(coding_before) == 2
        assert sequence.read_text(encoding="utf-8") == "12"
        assert _public_input_digests(input_paths) == before_inputs
        assert crash_repo.git("rev-parse", "HEAD").decode("utf-8").strip() == base_commit

        publication_observation = _intercept_public_publication(monkeypatch)
        original_lookup = engine.publication.lookup_pr
        monkeypatch.setattr(engine.publication, "lookup_pr", lambda *a, **k: None)
        monkeypatch.setenv(
            "CODEGRINDER_CHECK_ARTIFACT_DIR",
            str(crash_case / "stale-check-artifacts"),
        )
        monkeypatch.chdir(crash_repo.root)
        continued_baseline = _public_workflow_baseline(crash_state, "P1")
        bounded_out = _BoundedCapture()
        bounded_err = _BoundedCapture()
        invocation_observer = PublicInvocationObserver(
            case="P25", subcase="CRASH_CONTINUATION", command="RUN", pr_id="P1",
            config_path=crash_config, roadmap_path=crash_roadmap,
            guide_path=crash_guide, expected_state_dir=crash_state,
            expected_repo=crash_repo.root,
            expected_fixtures=("rustfs", "edge"),
        )
        try:
            with contextlib.redirect_stdout(bounded_out), contextlib.redirect_stderr(bounded_err):
                with invocation_observer:
                    continued = cli.main(
                        _p25_crash_continuation_command(
                            crash_config, crash_roadmap, crash_guide,
                        ),
                    )
                    invocation_observer.record_return(continued)
            public_invocation = invocation_observer.payload_or_unavailable()
        except BaseException as exc:
            public_invocation = invocation_observer.payload_or_unavailable()
            _attach_public_invocation(exc, public_invocation)
            raise
        finally:
            monkeypatch.setattr(engine.publication, "lookup_pr", original_lookup)
        assert continued == 2
        continued_stderr = bounded_err.getvalue()
        continued_stderr_truncated = bounded_err.truncated()
        exact_code = parse_workflow_stop_code(
            continued_stderr, truncated=continued_stderr_truncated,
        )
        assert _public_input_digests(input_paths) == before_inputs
        final = json.loads(
            (crash_state / "state.json").read_text(encoding="utf-8"),
        )
        final_entry = final["prs"]["P1"]
        try:
            _assert_public_publication_boundary(
                entry=final_entry, publication_observation=publication_observation,
                observed={}, worktree=crash_worktree, nonce=nonce,
                helper_command=helper_command, identity=identity,
                state_dir=crash_state, baseline=continued_baseline,
                output=continued_stderr,
                stderr_truncated=continued_stderr_truncated, pr_id="P1",
            )
        except AssertionError as exc:
            if exact_code in FIXTURE_ERROR_CODES and not getattr(exc, "code", None):
                setattr(exc, "code", exact_code)
            raise
        assert exact_code == "QUALIFICATION_PUBLICATION_INTERCEPTED"
        assert final_entry.get("published_head") is None
        assert final_entry.get("pr_number") is None
        assert subprocess.run(
            ["git", "-C", str(crash_remote), "for-each-ref"],
            capture_output=True, text=True, check=True,
        ).stdout == remote_refs_before
        assert crash_repo.git("rev-parse", "HEAD").decode("utf-8").strip() == base_commit
        assert GitRepo(crash_worktree).git(
            "rev-parse", "HEAD",
        ).decode("utf-8").strip() == base_commit

        coding_id = final_entry.get("latest_coding_attempt")
        verify_id = final_entry.get("latest_verify_attempt")
        assert isinstance(coding_id, str) and coding_id != old_id
        assert isinstance(verify_id, str) and verify_id != old_id
        assert verify_id != coding_id
        publish_execution = final_entry.get("execution")
        assert isinstance(publish_execution, dict)
        publish_id = publish_execution.get("id")
        assert isinstance(publish_id, str) and publish_id
        assert publish_execution.get("stage") == "PUBLISH"
        assert publish_execution.get("status") == "FAILED"
        assert publish_id not in {old_id, coding_id, verify_id}
        publish_audit = json.loads(
            (crash_state / "attempts" / "P1" / f"{publish_id}.json")
            .read_text(encoding="utf-8"),
        )
        assert publish_audit == publish_execution
        assert publish_audit.get("id") == publish_id
        assert publish_audit.get("stage") == "PUBLISH"
        assert publish_audit.get("status") == "FAILED"
        publish_result = publish_audit.get("step_result")
        assert isinstance(publish_result, dict)
        assert publish_result.get("attempt_id") == publish_id
        assert publish_result.get("stage") == "PUBLISH"
        assert publish_result.get("execution_status") == "FAILED"
        assert publish_result.get("functional_outcome") is None
        assert publish_result.get("verdict") is None
        assert publish_result.get("failure_category") == "PROTOCOL"
        assert publish_result.get("error_code") == (
            "QUALIFICATION_PUBLICATION_INTERCEPTED"
        )
        assert publish_audit.get("reason_code") == (
            "QUALIFICATION_PUBLICATION_INTERCEPTED"
        )
        assert final_entry.get("last_step_result") == publish_result
        assert [
            item for item in final_entry.get("step_results", [])
            if isinstance(item, dict) and item.get("attempt_id") == publish_id
        ] == [publish_result]
        old_audit = json.loads(
            (crash_state / "attempts" / "P1" / f"{old_id}.json")
            .read_text(encoding="utf-8"),
        )
        assert old_audit["id"] == old_id
        assert old_audit["stage"] == "VERIFY"
        assert old_audit["status"] == "INTERRUPTED"
        assert old_audit["recovery"]["decision"] == "SAFE_STEP_RETRY"
        assert old_audit["launch_state"] == "NOT_STARTED"
        assert old_audit["process"] is None
        _assert_no_check_metadata(
            crash_state / "artifacts" / "P1" / f"verify-{old_id}",
        )
        assert old_operation == crash_store.read_operation(old_id)
        verify_operations = []
        for path in crash_store.operation_paths():
            operation = json.loads(path.read_text(encoding="utf-8"))
            if operation.get("stage") == "VERIFY":
                verify_operations.append(operation["operation_id"])
        assert sorted(verify_operations) == sorted([old_id, verify_id])

        coding_operation = crash_store.read_operation(coding_id)
        verify_operation = crash_store.read_operation(verify_id)
        assert isinstance(coding_operation, dict)
        assert isinstance(verify_operation, dict)
        coding_records = [
            crash_store.read_instance(item)
            for item in coding_operation["instance_ids"]
        ]
        verify_records = [
            crash_store.read_instance(item)
            for item in verify_operation["instance_ids"]
        ]
        assert all(
            isinstance(record, dict)
            for record in [*coding_records, *verify_records]
        )
        _assert_owned_operation_records(
            coding_operation, coding_records, ["rustfs", "edge"], stage="CODE",
        )
        _assert_owned_operation_records(
            verify_operation, verify_records, ["rustfs", "edge"], stage="VERIFY",
        )
        assert set(coding_operation["instance_ids"]).isdisjoint(
            verify_operation["instance_ids"],
        )
        assert set(coding_operation["instance_ids"]).isdisjoint(
            old_operation["instance_ids"],
        )
        for record in [*coding_records, *verify_records]:
            _assert_owned_resources_absent(record)
        verify_dir = crash_state / "artifacts" / "P1" / f"verify-{verify_id}"
        coding_buckets, verify_buckets, _verify_observations = (
            _assert_public_phase_observations(
                fixture_ids=["rustfs", "edge"],
                coding_records_path=records,
                coding_sequence_path=sequence,
                verify_dir=verify_dir,
            )
        )
        assert sequence.read_text(encoding="utf-8") == "12"
        _assert_public_owned_bucket_bindings(
            coding_records, verify_records, coding_buckets, verify_buckets,
        )
        _assert_public_owned_bucket_oracle_controls(
            coding_records, verify_records, coding_buckets, verify_buckets,
        )
        assert (crash_worktree / "src" / "qualified.py").read_bytes() == (
            expected_source.encode("utf-8")
        )
        final_changed, _final_status = _repo_changed_paths(GitRepo(crash_worktree))
        assert final_changed == {"src/qualified.py"}
        _assert_public_roadmap_scripts(
            crash_roadmap, crash_worktree, roadmap_scripts,
        )
    finally:
        original_error = sys.exc_info()[1]
        if (
            isinstance(original_error, BaseException)
            and public_invocation is not None
            and not hasattr(original_error, _PUBLIC_INVOCATION_ATTRIBUTE)
        ):
            _attach_public_invocation(original_error, public_invocation)
        cleanup_error: BaseException | None = None
        try:
            if crash_state is not None and (crash_state / "state.json").exists():
                saved_state = json.loads(
                    (crash_state / "state.json").read_text(encoding="utf-8"),
                )
                saved_entry = saved_state.get("prs", {}).get("P1", {})
                if saved_entry.get("stage") == "VERIFY":
                    _cleanup_workflow_after_case(
                        crash_case, None, expected_attempt_id=old_id,
                        state_dir=crash_state,
                    )
        except BaseException as exc:
            cleanup_error = exc
        try:
            if crash_worktree is not None:
                _forget_worktree(
                    crash_repo.root, "P1", worktree=crash_worktree,
                )
        except BaseException as exc:
            if cleanup_error is None:
                cleanup_error = exc
        shutil.rmtree(crash_remote, ignore_errors=True)
        _raise_preserving_primary(original_error, cleanup_error)


def _external_bucket_toml(fixture_id: str, prefix: str) -> list[str]:
    names = [prefix + suffix for suffix in ("ENDPOINT", "REGION", "ACCESS_KEY", "SECRET_KEY")]
    return [
        f"[fixtures.{fixture_id}]",
        'provider = "external"',
        "startup_timeout_seconds = 60",
        f"[fixtures.{fixture_id}.settings]",
        "environment = [" + ", ".join(json.dumps(name) for name in names) + "]",
        f'isolation = {{ mode = "s3-bucket", namespace_export = "{prefix}BUCKET" }}',
        f"[fixtures.{fixture_id}.readiness]",
        'type = "s3"',
        'health_path = "/health"',
        f'endpoint = "${{env.{prefix}ENDPOINT}}"',
        f'region = "${{env.{prefix}REGION}}"',
        f'access_key = "${{env.{prefix}ACCESS_KEY}}"',
        f'secret_key = "${{env.{prefix}SECRET_KEY}}"',
        f"[fixtures.{fixture_id}.exports]",
        f'{prefix}ENDPOINT = "${{env.{prefix}ENDPOINT}}"',
        f'{prefix}REGION = "${{env.{prefix}REGION}}"',
        f'{prefix}BUCKET = "${{namespace}}"',
        f'{prefix}ACCESS_KEY = "${{env.{prefix}ACCESS_KEY}}"',
        f'{prefix}SECRET_KEY = "${{env.{prefix}SECRET_KEY}}"',
        "",
    ]


def _minimal_roadmap(path: Path) -> None:
    path.write_text(
        "\n".join([
            "# Public standalone qualification roadmap",
            "",
            "version: 2",
            "roadmap-revision: standalone-e2e",
            "base-branch: main",
            "command-timeout-seconds: 120",
            "merge-mode: manual",
            "required-checks:",
            "- tests",
            "",
            "## P1: Standalone qualification",
            "",
            "### Goal",
            "Standalone fixture qualification.",
            "",
            "### Dependencies",
            "- none",
            "",
            "### Acceptance",
            "- Standalone commands remain separate from workflow state.",
            "",
            "### Allowed Paths",
            "- src/**",
            "",
            "### Checks",
            "- true",
            "",
        ]),
        encoding="utf-8",
    )


def test_p26_public_borrowed_rustfs_fresh_namespace_and_controls(tmp_path, monkeypatch):
    assert_runtime()
    harness = HarnessRustFS()
    try:
        harness.start()
        case = tmp_path / "p26"
        repo, remote = _public_disposable_repo(case, with_helper=False)
        try:
            roadmap = case / "roadmap.md"
            _minimal_roadmap(roadmap)
            config = case / "grind.toml"
            config.write_text(
                "[plan.roadmap]\npath = " + json.dumps(str(roadmap)) + "\n"
                + "\n".join(_external_bucket_toml("borrowed", "P26_")),
                encoding="utf-8",
            )
            ambient = {
                "P26_ENDPOINT": harness.endpoint,
                "P26_REGION": "us-east-1",
                "P26_ACCESS_KEY": harness.access_key,
                "P26_SECRET_KEY": harness.secret_key,
            }
            for name, value in ambient.items():
                monkeypatch.setenv(name, value)
            state_home = case / "standalone-home"
            monkeypatch.setenv("XDG_STATE_HOME", str(state_home))
            monkeypatch.chdir(repo.root)
            namespaces = []
            store = StandaloneStore(standalone_state_directory(repo.root))
            for _index in range(2):
                before_paths = set(store.operation_paths())
                out = io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                    assert cli.main(["fixtures", "check", "borrowed", "--conf", str(config)]) == 0
                assert "STATUS: CHECKED" in out.getvalue()
                new_paths = set(store.operation_paths()) - before_paths
                assert len(new_paths) == 1
                operation = json.loads(next(iter(new_paths)).read_text(encoding="utf-8"))
                record = store.read_instance(operation["instance_ids"][0])
                assert operation["purpose"] == PURPOSE_CHECK
                assert operation["phase"] == "CLEANED"
                assert record["cleanup"]["disposition"] == "BORROWED_RELEASED"
                assert record["namespace"].startswith("cg-")
                namespaces.append(record["namespace"])
            assert len(set(namespaces)) == 2
            client = IndependentS3(
                harness.endpoint, "us-east-1", harness.access_key, harness.secret_key,
            )
            assert client.list_buckets() == ()
            service_proofs = tuple(harness.proofs)
            for proof in service_proofs:
                assert _recheck(proof) is not None

            # Wrong credentials fail closed without administering the service.
            secret = "wrong-" + "0" * 40
            monkeypatch.setenv("P26_SECRET_KEY", secret)
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                assert cli.main(["fixtures", "check", "borrowed", "--conf", str(config)]) == 2
            assert "FIXTURE_READINESS_FAILED" in err.getvalue()
            assert secret not in err.getvalue()
            for path in store.operation_paths() + store.instance_paths():
                if path.is_file():
                    assert secret not in path.read_text(encoding="utf-8")
            assert client.list_buckets() == ()
            for proof in service_proofs:
                assert _recheck(proof) is not None

            # Occupied namespace control with real borrowed RustFS: a proven
            # existing bucket refuses readiness and is never destroyed.
            monkeypatch.setenv("P26_SECRET_KEY", ambient["P26_SECRET_KEY"])
            occupied = "cg-" + "a" * 32
            assert client.create_bucket(occupied) in (200, 204)
            spec = parse_fixture_specs({
                "borrowed": {
                    "provider": "external",
                    "settings": {
                        "environment": ["P26_ENDPOINT", "P26_REGION", "P26_ACCESS_KEY", "P26_SECRET_KEY"],
                        "isolation": {"mode": "s3-bucket", "namespace_export": "P26_BUCKET"},
                    },
                    "readiness": {
                        "type": "s3", "health_path": "/health",
                        "endpoint": "${env.P26_ENDPOINT}",
                        "region": "${env.P26_REGION}",
                        "access_key": "${env.P26_ACCESS_KEY}",
                        "secret_key": "${env.P26_SECRET_KEY}",
                    },
                    "exports": {
                        "P26_ENDPOINT": "${env.P26_ENDPOINT}",
                        "P26_REGION": "${env.P26_REGION}",
                        "P26_BUCKET": "${namespace}",
                        "P26_ACCESS_KEY": "${env.P26_ACCESS_KEY}",
                        "P26_SECRET_KEY": "${env.P26_SECRET_KEY}",
                    },
                },
            })["borrowed"]
            occupied_state = case / "occupied-state"
            provider = ExternalFixtureProvider()
            registry = FixtureRegistry({"external": provider}, v2_only={"external"})
            manager = FixtureManager(state_dir=occupied_state, registry=registry)
            monkeypatch.setattr(manager.store, "new_instance_id", lambda reserved=None: "a" * 32)
            with engine.single_runner(occupied_state):
                with pytest.raises(FixtureLifecycleError) as exc:
                    manager.prepare_v2(
                        operation_id="P26-OCCUPIED-CODE", pr_id="P26", stage="CODE",
                        fixture_ids=["borrowed"], specs={"borrowed": spec},
                        selection=repo.selection(), ambient=dict(ambient),
                    )
            assert exc.value.code == "FIXTURE_READINESS_FAILED"
            assert client.head_bucket(occupied) == 200
            assert harness.alive()
            for proof in service_proofs:
                assert _recheck(proof) is not None
        finally:
            shutil.rmtree(remote, ignore_errors=True)
    finally:
        harness.cleanup()


def test_p27_public_standalone_owned_lifecycle_and_noninterference(tmp_path, monkeypatch):
    assert_runtime()
    case = tmp_path / "p27"
    repo, remote = _public_disposable_repo(case, with_helper=False)
    started_operation = None
    try:
        roadmap = case / "roadmap.md"
        _minimal_roadmap(roadmap)
        config = case / "grind.toml"
        config.write_text(
            "[plan.roadmap]\npath = " + json.dumps(str(roadmap)) + "\n"
            + "\n".join(_public_fixture_tables([("rustfs", "RUSTFS_")])),
            encoding="utf-8",
        )
        state_home = case / "standalone-home"
        monkeypatch.setenv("XDG_STATE_HOME", str(state_home))
        monkeypatch.chdir(repo.root)

        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            assert cli.main(["fixtures", "check", "rustfs", "--conf", str(config)]) == 0
        assert "STATUS: CHECKED" in out.getvalue()
        check_store = StandaloneStore(standalone_state_directory(repo.root))
        check_paths = check_store.operation_paths()
        check_op = json.loads(check_paths[-1].read_text(encoding="utf-8"))
        check_record = check_store.read_instance(check_op["instance_ids"][0])
        assert check_op["purpose"] == PURPOSE_CHECK
        assert check_op["phase"] == "CLEANED"
        _assert_owned_resources_absent(check_record)

        store = StandaloneStore(standalone_state_directory(repo.root))
        before_start_paths = set(store.operation_paths())
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            assert cli.main(["fixtures", "start", "rustfs", "--conf", str(config)]) == 0
        assert "STATUS: STARTED" in out.getvalue()
        new_start_paths = set(store.operation_paths()) - before_start_paths
        assert len(new_start_paths) == 1
        start_op = json.loads(next(iter(new_start_paths)).read_text(encoding="utf-8"))
        started_operation = start_op["operation_id"]
        start_record = store.read_instance(start_op["instance_ids"][0])
        assert start_op["purpose"] == PURPOSE_START
        assert start_op["phase"] == "READY"
        binding = start_record["binding"]
        names = [
            ("container", binding["container_name"]),
            ("network", binding["network_name"]),
            ("volume", binding["volume_name"]),
        ]
        for kind, name in names:
            assert exists(kind, name) == 0

        # A fresh public status observes saved/live state without acquiring a
        # lease or mutating the journal.
        operation_paths = store.operation_paths()
        before = {path: path.read_bytes() for path in operation_paths}
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            assert cli.main(["fixtures", "status", "--conf", str(config)]) == 0
        assert "fixture=rustfs" in out.getvalue()
        assert "saved_phase=READY" in out.getvalue()
        assert "live=READY" in out.getvalue()
        assert {path: path.read_bytes() for path in store.operation_paths()} == before
        assert not (state_home / "workflow").exists()

        # Restart through the public CLI with edited current TOML: saved pins
        # still authorize status and stop.
        config.write_text(
            "[plan.roadmap]\npath = " + json.dumps(str(roadmap)) + "\n"
            + "\n".join(_public_fixture_tables([("rustfs", "RUSTFS_")]))
            .replace("RUSTFS_BUCKET", "EDITED_RUSTFS_BUCKET"),
            encoding="utf-8",
        )
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            assert cli.main(["fixtures", "status", "--conf", str(config)]) == 0
        assert "saved_phase=READY" in out.getvalue()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            assert cli.main(["fixtures", "stop", "rustfs", "--conf", str(config)]) == 0
        assert store.read_operation(started_operation)["phase"] == "CLEANED"
        assert store.read_instance(start_record["instance_id"])["phase"] == "CLEANED"
        first_operation_id = started_operation
        first_instance_id = start_record["instance_id"]
        first_operation_bytes = store.operation_path(first_operation_id).read_bytes()
        first_instance_bytes = store.instance_path(first_instance_id).read_bytes()
        started_operation = None
        for kind, name in names:
            assert exists(kind, name) == 1
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            assert cli.main(["fixtures", "stop", "rustfs", "--conf", str(config)]) == 0

        # Restore valid config and start a second owned instance, then make
        # current TOML malformed. Admission commands refuse without a new
        # operation while public status/stop still use saved pins.
        config.write_text(
            "[plan.roadmap]\npath = " + json.dumps(str(roadmap)) + "\n"
            + "\n".join(_public_fixture_tables([("rustfs", "RUSTFS_")])),
            encoding="utf-8",
        )
        before_second_paths = set(store.operation_paths())
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            assert cli.main(["fixtures", "start", "rustfs", "--conf", str(config)]) == 0
        assert "STATUS: STARTED" in out.getvalue()
        second_paths = set(store.operation_paths()) - before_second_paths
        assert len(second_paths) == 1
        second_op = json.loads(next(iter(second_paths)).read_text(encoding="utf-8"))
        second_operation_id = second_op["operation_id"]
        started_operation = second_operation_id
        second_record = store.read_instance(second_op["instance_ids"][0])
        second_instance_id = second_record["instance_id"]
        assert second_op["purpose"] == PURPOSE_START
        assert second_op["phase"] == "READY"
        assert second_operation_id != first_operation_id
        assert second_instance_id != first_instance_id
        second_names = list(_owned_binding_names(second_record).items())
        for kind, name in names:
            assert exists(kind, name) == 1
        for kind, name in second_names:
            assert exists(kind, name) == 0

        config.write_text("[fixtures.bad\nprovider = ", encoding="utf-8")
        expected_paths = set(store.operation_paths())
        for command in (
            ["fixtures", "check", "rustfs", "--conf", str(config)],
            ["fixtures", "start", "rustfs", "--conf", str(config)],
        ):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                assert cli.main(command) == 2
            assert "CONFIG_INVALID" in err.getvalue()
            assert set(store.operation_paths()) == expected_paths
            for kind, name in names:
                assert exists(kind, name) == 1
            for kind, name in second_names:
                assert exists(kind, name) == 0

        before = {path: path.read_bytes() for path in store.operation_paths()}
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            assert cli.main(["fixtures", "status", "--conf", str(config)]) == 0
        rendered = out.getvalue()
        assert "fixture=rustfs" in rendered
        assert "saved_phase=READY" in rendered
        assert "live=READY" in rendered
        assert f"instance={second_instance_id}" in rendered
        assert {path: path.read_bytes() for path in store.operation_paths()} == before
        assert not (state_home / "workflow").exists()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            assert cli.main(["fixtures", "stop", "rustfs", "--conf", str(config)]) == 0
        assert store.read_operation(second_operation_id)["phase"] == "CLEANED"
        assert store.read_instance(second_instance_id)["phase"] == "CLEANED"
        assert store.operation_path(first_operation_id).read_bytes() == first_operation_bytes
        assert store.instance_path(first_instance_id).read_bytes() == first_instance_bytes
        assert store.read_operation(first_operation_id)["phase"] == "CLEANED"
        started_operation = None
        for kind, name in names:
            assert exists(kind, name) == 1
        for kind, name in second_names:
            assert exists(kind, name) == 1
        assert sorted(path.name for path in (state_home / "codegrinder").iterdir()) == [
            "standalone",
        ]
    finally:
        if started_operation is not None:
            try:
                store = StandaloneStore(standalone_state_directory(repo.root))
                operation = store.read_operation(started_operation)
                if operation is not None:
                    for instance_id in operation["instance_ids"]:
                        record = store.read_instance(instance_id)
                        if record is not None:
                            cleanup_proved(capture_provider_proofs(record))
            except Exception:
                pass
        shutil.rmtree(remote, ignore_errors=True)


def _p28_public_standalone_cancellation(
    tmp_path: Path, monkeypatch, *, label: str, fault: str,
) -> None:
    case = tmp_path / label
    repo, remote = _public_disposable_repo(case, with_helper=False)
    foreign = None
    try:
        roadmap = case / "roadmap.md"
        _minimal_roadmap(roadmap)
        config = case / "grind.toml"
        config.write_text(
            "[plan.roadmap]\npath = " + json.dumps(str(roadmap)) + "\n"
            + "\n".join(_public_fixture_tables([("rustfs", "RUSTFS_")])),
            encoding="utf-8",
        )
        state_home = case / "standalone-home"
        monkeypatch.setenv("XDG_STATE_HOME", str(state_home))
        foreign = create_test_resource(
            "volume", f"cg-foreign-p28-{label}-{unique_suffix()}",
        )
        child_script = case / "public-cancel-child.py"
        child_script.write_text(textwrap.dedent(f"""\
            import os, signal, sys
            sys.path.insert(0, {str(ROOT / "tests")!r})
            sys.path.insert(0, {str(ROOT / "src")!r})
            from codegrinder import cli
            from codegrinder.fixture_podman import PodmanComposeFixtureProvider
            from codegrinder.fixture_standalone import StandaloneStore
            fault = sys.argv[1]
            if fault == "before_provider_effect":
                def provision(self, spec, context):
                    os.kill(os.getpid(), signal.SIGINT)
                    raise AssertionError("cancellation was not delivered")
                PodmanComposeFixtureProvider.provision = provision
            elif fault == "after_owned_start":
                original = StandaloneStore.write_operation
                def write_operation(self, operation):
                    original(self, operation)
                    if (
                        operation.get("purpose") == "STANDALONE_START"
                        and operation.get("phase") == "READY"
                    ):
                        os.kill(os.getpid(), signal.SIGINT)
                        raise AssertionError("cancellation was not delivered")
                StandaloneStore.write_operation = write_operation
            raise SystemExit(cli.main([
                "fixtures", "start", "rustfs", "--conf", {str(config)!r},
            ]))
        """), encoding="utf-8")
        environment = dict(os.environ)
        environment["XDG_STATE_HOME"] = str(state_home)
        environment["PYTHONPATH"] = os.pathsep.join([
            str(ROOT / "tests"), str(ROOT / "src"),
        ])
        environment["PYTHONDONTWRITEBYTECODE"] = "1"
        child = subprocess.run(
            [sys.executable, str(child_script), fault],
            cwd=repo.root, env=environment,
            capture_output=True, text=True, timeout=300,
        )
        assert child.returncode == 130, (
            child.returncode, child.stdout[-500:], child.stderr[-1000:],
        )
        store = StandaloneStore(standalone_state_directory(repo.root))
        paths = store.operation_paths()
        assert len(paths) == 1
        operation = json.loads(paths[0].read_text(encoding="utf-8"))
        record = store.read_instance(operation["instance_ids"][0])
        assert operation["purpose"] == PURPOSE_START
        binding = _owned_binding_names(record)
        if fault == "before_provider_effect":
            assert operation["phase"] == FixturePhase.CLEANED.value
            assert operation["error"]["code"] == "FIXTURE_INTERRUPTED"
            assert record["phase"] == FixturePhase.CLEANED.value
            for kind, name in binding.items():
                assert exists(kind, name) == 1
        else:
            assert operation["phase"] == FixturePhase.READY.value
            assert record["phase"] == FixturePhase.READY.value
            for kind, name in binding.items():
                assert exists(kind, name) == 0
            monkeypatch.chdir(repo.root)
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                assert cli.main(["fixtures", "status", "--conf", str(config)]) == 0
            assert "saved_phase=READY" in out.getvalue()
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                assert cli.main(["fixtures", "stop", "rustfs", "--conf", str(config)]) == 0
            assert store.read_operation(operation["operation_id"])["phase"] == FixturePhase.CLEANED.value
            assert store.read_instance(record["instance_id"])["phase"] == FixturePhase.CLEANED.value
            for kind, name in binding.items():
                assert exists(kind, name) == 1
        children = sorted(path.name for path in (state_home / "codegrinder").iterdir())
        assert children == ["standalone"], children
        assert _recheck(foreign) is not None
    finally:
        cleanup_error: BaseException | None = None
        if foreign is not None:
            try:
                cleanup_proved((foreign,))
            except BaseException as exc:
                cleanup_error = exc
        shutil.rmtree(remote, ignore_errors=True)
        if cleanup_error is not None:
            raise cleanup_error


def _p28_parent_public_invocation(
    *, invocation_id: str, state: Path, expected_next_id: str,
    diagnostic_path: Path, actual_exit_code: object,
    marker_status: str, marker_attempt_id: str | None,
    signal_sent: bool, signal_target_current: bool,
) -> dict[str, object]:
    child_invocation = None
    if type(actual_exit_code) is int and -255 <= actual_exit_code <= 255:
        try:
            first = read_child_diagnostic(
                diagnostic_path, expected_exit_code=actual_exit_code,
            )
            second = read_child_diagnostic(
                diagnostic_path, expected_exit_code=actual_exit_code,
            )
        except ChildDiagnosticError:
            first = second = None
        if (
            first is not None and second is not None
            and first.status == "AVAILABLE"
            and second.status == "AVAILABLE"
            and first.payload() == second.payload()
        ):
            child_invocation = second.public_invocation
    after_summary = public_state_summary(
        state, "P1", expected_next_id, ("rustfs", "edge"),
    )
    return combine_parent_child_invocation(
        child_invocation,
        invocation_id=invocation_id,
        actual_exit_code=actual_exit_code,
        after_summary=after_summary,
        expected_fixtures=("rustfs", "edge"),
        pr_id="P1",
        expected_next_attempt_id=expected_next_id,
        marker_status=marker_status,
        marker_attempt_id=marker_attempt_id,
        signal_sent=signal_sent,
        signal_target_current=signal_target_current,
    )


def _p28_public_workflow_cancellation(
    tmp_path: Path, monkeypatch, *, label: str,
) -> None:
    case = tmp_path / label
    repo, remote = _public_disposable_repo(case, with_helper=True)
    foreign = None
    child = None
    attempt_id: str | None = None
    state: Path | None = None
    worktree: Path | None = None
    invocation_id: str | None = None
    expected_new_id: str | None = None
    diagnostic_path: Path | None = None
    signal_sent = False
    post_signal_public_invocation: dict[str, object] | None = None
    try:
        specs = {
            "rustfs": spec_for("rustfs", export_prefix="RUSTFS_"),
            "edge": spec_for("edge", export_prefix="EDGE_"),
        }
        for spec in specs.values():
            for export_name in spec.exports:
                monkeypatch.delenv(export_name, raising=False)
        for control in ("CODEGRINDER_FIXTURE_PROBE_MARKER", "CODEGRINDER_FIXTURE_PROBE_URL"):
            monkeypatch.delenv(control, raising=False)
        monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(ROOT / "tests"), str(ROOT / "src")]))
        monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")
        monkeypatch.setenv("XDG_STATE_HOME", str(case / "state-home"))
        monkeypatch.setenv(
            "CODEGRINDER_CHECK_ARTIFACT_DIR", str(case / "stale-check-artifacts"),
        )
        identity = {
            "adapter": "codex", "model": "gpt-6-sol", "reasoning_effort": "high",
        }
        config = case / "grind.toml"
        roadmap = case / "roadmap.md"
        guide = case / "guide.md"
        state, worktree = _public_workflow_paths(repo.root, roadmap)
        assert not worktree.exists() and not (state / "state.json").exists()
        nonce = os.urandom(16).hex()
        expected_source = f'QUALIFIED = "{nonce}"\n'
        helper_command = _public_native_helper_command(worktree, nonce)
        receipts = _private_receipt_dir(case / "receipts")
        marker = receipts / "check-start"
        records = receipts / "check-records.jsonl"
        sequence = receipts / "check-sequence"
        boundary_marker = receipts / "before-verify-admission"
        check = _public_check_script(
            repo.root / "check.py", fixture_id="rustfs", prefix="RUSTFS_",
            nonce=nonce, records=records, sequence=sequence, label="1",
            check_mode=_PUBLIC_CHECK_MODE_HELD, hold_marker=marker,
        )
        _publish_public_check_scripts(repo, [check])
        checks = [f"{sys.executable} check.py"]
        prompts = case / "prompts"
        _write_public_prompt_templates(
            prompts, adapter_kind=identity["adapter"], nonce=nonce,
            helper_command=helper_command, plan_ready=True,
            check_mode=_PUBLIC_CHECK_MODE_HELD,
        )
        guide.write_text(
            "Follow the roadmap and supplemental prompt templates exactly.\n",
            encoding="utf-8",
        )
        _write_public_config(
            config, fixtures=[("rustfs", "RUSTFS_"), ("edge", "EDGE_")],
            code_identity=identity, prompts_dir=prompts,
        )
        _write_public_roadmap(
            roadmap, adapter_kind=identity["adapter"], nonce=nonce,
            helper_command=helper_command, fixtures=["rustfs", "edge"],
            checks=checks, check_mode=_PUBLIC_CHECK_MODE_HELD,
        )
        base_commit = repo.git("rev-parse", "HEAD").decode("utf-8").strip()
        input_paths = [
            config, roadmap, guide, check, *_public_prompt_files(prompts),
        ]
        before_inputs = _public_input_digests(input_paths)

        checkpoint_diagnostic = new_child_diagnostic_path(case)
        checkpoint_baseline = _public_workflow_baseline(state, "P1")
        checkpoint_child = _run_public_child(
            repo.root, config, roadmap, guide,
            fault="signal_before_verify_admission",
            marker=boundary_marker, diagnostic_path=checkpoint_diagnostic,
        )
        _require_public_workflow_interrupt(
            checkpoint_child.returncode, checkpoint_diagnostic,
            plan_state_dir=state, plan_baseline=checkpoint_baseline,
        )
        initial = json.loads((state / "state.json").read_text(encoding="utf-8"))
        initial_entry = initial["prs"]["P1"]
        old_execution = initial_entry["execution"]
        old_id = old_execution["id"]
        _assert_public_boundary_marker(
            boundary_marker, expected_attempt_id=old_id,
        )
        _require_public_workflow_interrupt(
            checkpoint_child.returncode, checkpoint_diagnostic,
            expected_attempt_id=old_id,
        )
        assert initial_entry["attempt_counter"] == 3
        assert old_execution["stage"] == "VERIFY"
        assert old_execution["status"] == "RUNNING"
        assert old_execution["launch_state"] == "NOT_STARTED"
        assert old_execution["process"] is None
        assert "fixture_verify_admission" not in old_execution
        assert PENDING_KEY not in old_execution
        assert all(
            item.get("to") != "PUBLISH"
            for item in initial_entry.get("history", [])
        )
        assert not marker.exists()
        assert (worktree / "src" / "qualified.py").read_bytes() == (
            expected_source.encode("utf-8")
        )
        changed, _status = _repo_changed_paths(GitRepo(worktree))
        assert changed == {"src/qualified.py"}
        _assert_public_roadmap_scripts(roadmap, worktree, [("check.py", check)])
        store = FixtureStore(state)
        coding_id = initial_entry.get("latest_coding_attempt")
        assert isinstance(coding_id, str) and coding_id != old_id
        coding_operation = store.read_operation(coding_id)
        assert isinstance(coding_operation, dict)
        coding_records = [
            store.read_instance(item)
            for item in coding_operation["instance_ids"]
        ]
        assert all(isinstance(record, dict) for record in coding_records)
        _assert_owned_operation_records(
            coding_operation, coding_records, ["rustfs", "edge"], stage="CODE",
        )
        for record in coding_records:
            _assert_owned_resources_absent(record)
        coding_observations = _read_jsonl_receipt(records)
        assert len(coding_observations) == 1
        assert sequence.read_text(encoding="utf-8") == "1"
        _assert_owned_bucket_binding(
            coding_records[0], coding_observations[0]["bucket"],
        )
        old_operation = store.read_operation(old_id)
        assert isinstance(old_operation, dict)
        assert old_operation["operation_id"] == old_id
        assert old_operation["stage"] == "VERIFY"
        assert old_operation["phase"] == FixturePhase.CLEANED.value
        assert old_operation["workload"] == {"launched": False, "process": None}
        assert old_operation["error"]["code"] == "FIXTURE_INTERRUPTED"
        old_records = [
            store.read_instance(item)
            for item in old_operation["instance_ids"]
        ]
        assert all(isinstance(record, dict) for record in old_records)
        validate_cleaned_operation(store, old_operation)
        for record in old_records:
            _assert_owned_resources_absent(record)
        _assert_no_check_metadata(state / "artifacts" / "P1" / f"verify-{old_id}")
        assert _public_input_digests(input_paths) == before_inputs
        assert repo.git("rev-parse", "HEAD").decode("utf-8").strip() == base_commit

        foreign = create_test_resource(
            "volume", f"cg-foreign-p28-workflow-{unique_suffix()}",
        )
        sentinel = case / "publication-sentinel"
        diagnostic_path = new_child_diagnostic_path(case)
        baseline = _workflow_state_baseline(case, state_dir=state)
        assert not marker.exists()
        expected_new_id = f"P1-{initial_entry['attempt_counter'] + 1:08d}"
        invocation_id = os.urandom(16).hex()
        child = _start_public_child(
            repo.root, config, roadmap, guide,
            diagnostic_path=diagnostic_path, sentinel=sentinel,
            invocation_id=invocation_id,
            invocation_fixtures="rustfs,edge",
            ordinary_run=True,
        )
        observed_id, process_identity_value, operation, record = (
            _wait_workflow_launch_and_marker(
                case, marker, child, timeout=300.0,
                expected_attempt_id=expected_new_id,
                state_dir=state, baseline_state=baseline,
                public_invocation_id=invocation_id,
                public_invocation_fixtures=("rustfs", "edge"),
                public_invocation_expected_next_id=expected_new_id,
            )
        )
        attempt_id = observed_id
        assert observed_id == expected_new_id and observed_id != old_id
        entry = json.loads((state / "state.json").read_text(encoding="utf-8"))["prs"]["P1"]
        assert entry["attempt_counter"] == initial_entry["attempt_counter"] + 1
        assert entry["execution"]["id"] == observed_id
        assert entry["execution"]["launch_state"] == "LAUNCHED"
        assert entry["execution"]["process"] == process_identity_value
        assert operation["operation_id"] == observed_id
        assert operation["stage"] == "VERIFY"
        assert operation["workload"] == {
            "launched": True, "process": process_identity_value,
        }
        assert process_status(process_identity_value) == "ACTIVE"
        assert all(
            item.get("to") != "PUBLISH" for item in entry.get("history", [])
        )
        assert not sentinel.exists()
        assert not entry.get("published_head")
        assert _recheck(foreign) is not None
        verify_operation = store.read_operation(observed_id)
        assert isinstance(verify_operation, dict)
        verify_records = [
            store.read_instance(item)
            for item in verify_operation["instance_ids"]
        ]
        assert all(isinstance(item, dict) for item in verify_records)
        verify_rustfs = next(
            item for item in verify_records if item["fixture_id"] == "rustfs"
        )
        verify_dir = state / "artifacts" / "P1" / f"verify-{observed_id}"
        artifact_dir = verify_dir / "check-0-artifacts"
        observation_path = artifact_dir / "observation.json"
        info = observation_path.lstat()
        assert not stat.S_ISLNK(info.st_mode) and stat.S_ISREG(info.st_mode)
        assert info.st_uid == os.getuid() and info.st_nlink == 1
        assert info.st_mode & 0o077 == 0 and info.st_size <= 16384
        verify_observation = json.loads(
            observation_path.read_text(encoding="utf-8"),
        )
        assert set(verify_observation) == _PUBLIC_OBSERVATION_KEYS
        assert verify_observation["fixture_id"] == "rustfs"
        assert verify_observation["ordinal"] == 1
        assert verify_observation["create_status"] in (200, 204)
        assert verify_observation["head_status"] == 200
        assert verify_observation["status"] == verify_observation["head_status"]
        _assert_owned_bucket_binding(
            verify_rustfs, verify_observation["bucket"],
            prior_record=coding_records[0],
        )
        assert not (artifact_dir / "result.json").exists()
        assert len(_read_jsonl_receipt(records)) == 1
        assert sequence.read_text(encoding="utf-8") == "1"
        assert _public_input_digests(input_paths) == before_inputs

        os.kill(child.pid, signal.SIGINT)
        signal_sent = True
        child.communicate(timeout=180)
        post_signal_public_invocation = _p28_parent_public_invocation(
            invocation_id=invocation_id,
            state=state,
            expected_next_id=expected_new_id,
            diagnostic_path=diagnostic_path,
            actual_exit_code=child.returncode,
            marker_status="FRESH_LIVE",
            marker_attempt_id=attempt_id,
            signal_sent=signal_sent,
            signal_target_current=signal_sent and attempt_id is not None,
        )
        _require_public_workflow_interrupt(
            child.returncode, diagnostic_path,
            expected_attempt_id=attempt_id,
        )
        assert not sentinel.exists()
        child_diagnostic = read_child_diagnostic(
            diagnostic_path, expected_exit_code=130,
        )
        assert child_diagnostic.status == "AVAILABLE"
        assert child_diagnostic.record_type == "return"
        assert child_diagnostic.child_exit_code == 130
        assert child_diagnostic.workflow_stage == "VERIFY"
        assert child_diagnostic.attempt_id == attempt_id
        entry_after = json.loads(
            (state / "state.json").read_text(encoding="utf-8"),
        )["prs"]["P1"]
        assert entry_after["execution"]["id"] == attempt_id
        assert entry_after["execution"]["status"] == "RUNNING"
        assert entry_after["execution"]["launch_state"] == "LAUNCHED"
        assert entry_after["execution"]["process"] == process_identity_value
        assert entry_after["attempt_counter"] == entry["attempt_counter"]
        assert all(
            item.get("to") != "PUBLISH" for item in entry_after.get("history", [])
        )
        assert not entry_after.get("published_head")
        assert not entry_after.get("pr_number")
        operation_after = store.read_operation(attempt_id)
        assert operation_after is not None
        assert operation_after["operation_id"] == attempt_id
        assert operation_after["workload"] == {
            "launched": True, "process": process_identity_value,
        }
        records_after = [
            store.read_instance(item)
            for item in operation_after["instance_ids"]
        ]
        assert all(isinstance(item, dict) for item in records_after)
        rustfs_after = next(
            item for item in records_after if item["fixture_id"] == "rustfs"
        )
        status = process_status(process_identity_value)
        if operation_after["phase"] == FixturePhase.CLEANED.value:
            assert status == "EXITED"
            _assert_owned_operation_records(
                operation_after, records_after, ["rustfs", "edge"],
                stage="VERIFY",
            )
            for item in records_after:
                _assert_owned_resources_absent(item)
        else:
            assert operation_after["phase"] in {
                FixturePhase.UNCERTAIN.value,
                FixturePhase.CLEANUP_PENDING.value,
                FixturePhase.ACTIVE.value,
                FixturePhase.QUIESCING.value,
            }
            assert status in {"EXITED", "ACTIVE", "UNKNOWN"}
            if status == "ACTIVE":
                assert operation_after["phase"] in {
                    FixturePhase.ACTIVE.value, FixturePhase.QUIESCING.value,
                }
        assert observation_path.is_file()
        assert not (artifact_dir / "result.json").exists()
        assert len(_read_jsonl_receipt(records)) == 1
        assert sequence.read_text(encoding="utf-8") == "1"
        _assert_owned_bucket_binding(
            rustfs_after, verify_observation["bucket"],
            prior_record=coding_records[0],
        )
        assert _public_input_digests(input_paths) == before_inputs
        assert _recheck(foreign) is not None
    finally:
        original_error = sys.exc_info()[1]
        if (
            isinstance(original_error, BaseException)
            and not hasattr(original_error, _PUBLIC_INVOCATION_ATTRIBUTE)
            and invocation_id is not None
            and state is not None
            and diagnostic_path is not None
            and expected_new_id is not None
            and child is not None
            and child.poll() is not None
        ):
            if post_signal_public_invocation is None:
                post_signal_public_invocation = _p28_parent_public_invocation(
                    invocation_id=invocation_id,
                    state=state,
                    expected_next_id=expected_new_id,
                    diagnostic_path=diagnostic_path,
                    actual_exit_code=child.returncode,
                    marker_status=(
                        "FRESH_LIVE" if attempt_id is not None else "MISSING"
                    ),
                    marker_attempt_id=attempt_id,
                    signal_sent=signal_sent and attempt_id is not None,
                    signal_target_current=signal_sent and attempt_id is not None,
                )
            _attach_public_invocation(
                original_error, post_signal_public_invocation,
            )
        cleanup_error: BaseException | None = None
        try:
            if (
                state is not None
                and state.joinpath("state.json").exists()
            ):
                _cleanup_workflow_after_case(
                    case, child, expected_attempt_id=attempt_id,
                    state_dir=state, allow_pre_verify_plan_stop=True,
                )
        except BaseException as exc:
            cleanup_error = exc
        try:
            if worktree is not None:
                _forget_worktree(
                    repo.root, "P1", worktree=worktree,
                )
        except BaseException as exc:
            if cleanup_error is None:
                cleanup_error = exc
        if foreign is not None:
            try:
                cleanup_proved((foreign,))
            except BaseException as exc:
                if cleanup_error is None:
                    cleanup_error = exc
        shutil.rmtree(remote, ignore_errors=True)
        _raise_preserving_primary(original_error, cleanup_error)


def test_p28_public_cancellation_crash_reconciliation_refusals(tmp_path, monkeypatch):
    assert_runtime()
    case = tmp_path / "p28"
    repo, remote = _public_disposable_repo(case, with_helper=False)
    foreign_id: str | None = None
    owned_proofs = None
    try:
        roadmap = case / "roadmap.md"
        _minimal_roadmap(roadmap)
        config = case / "grind.toml"
        config.write_text(
            "[plan.roadmap]\npath = " + json.dumps(str(roadmap)) + "\n"
            + "\n".join(_public_fixture_tables([("rustfs", "RUSTFS_")])),
            encoding="utf-8",
        )
        state_home = case / "standalone-home"
        monkeypatch.setenv("XDG_STATE_HOME", str(state_home))
        state = standalone_state_directory(repo.root)
        ports = unique_ports(2)
        child = subprocess.run(
            [
                sys.executable,
                str(ROOT / "tests" / "fixture_standalone_crash_child.py"),
                "--state", str(state), "--repo", str(repo.root),
                "--fixture-id", "rustfs", "--fault", "receipt",
                "--ports", ",".join(str(port) for port in ports),
            ],
            cwd=ROOT, capture_output=True, text=True, timeout=300,
        )
        assert child.returncode == 73
        store = StandaloneStore(state)
        crashed_path = store.operation_paths()[-1]
        crashed = json.loads(crashed_path.read_text(encoding="utf-8"))
        crashed_id = crashed["operation_id"]
        crashed_record = store.read_instance(crashed["instance_ids"][0])
        assert crashed["phase"] in {"INTENT", "READY", "CLEANUP_PENDING", "UNCERTAIN"} or crashed_record["phase"] in {
            "PROVISIONED", "READY", "INTENT",
        }

        # Public start reconciles the crashed operation, then starts a fresh
        # independent instance.
        monkeypatch.chdir(repo.root)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            assert cli.main(["fixtures", "start", "rustfs", "--conf", str(config)]) == 0
        assert "STATUS: STARTED" in out.getvalue()
        old = store.read_operation(crashed_id)
        assert old is not None and old["phase"] == "CLEANED"
        assert store.read_instance(crashed_record["instance_id"])["phase"] == "CLEANED"
        _assert_owned_resources_absent(store.read_instance(crashed_record["instance_id"]))
        new_paths = set(store.operation_paths()) - {crashed_path}
        assert len(new_paths) == 1
        new_operation = json.loads(next(iter(new_paths)).read_text(encoding="utf-8"))
        new_id = new_operation["operation_id"]
        new_record = store.read_instance(new_operation["instance_ids"][0])
        assert new_id != crashed_id
        assert new_record["operation_id"] == new_id
        assert crashed_record["operation_id"] == crashed_id
        assert new_record["instance_id"] != crashed_record["instance_id"]
        assert new_record["instance_id"] not in old["instance_ids"]
        assert crashed_record["instance_id"] not in new_operation["instance_ids"]
        assert new_record["phase"] == "READY"
        assert new_record["namespace"] is None
        assert crashed_record["namespace"] is None
        _assert_owned_bucket_binding(
            new_record, "cg-" + new_record["instance_id"],
            prior_record=crashed_record,
        )
        old_binding = _owned_binding_names(crashed_record)
        new_binding = _owned_binding_names(new_record)
        assert new_binding == {
            "container": f"cg-{new_record['instance_id']}-rustfs",
            "network": f"cg-{new_record['instance_id']}-net",
            "volume": f"cg-{new_record['instance_id']}-rustfs-data",
        }
        assert old_binding == {
            "container": f"cg-{crashed_record['instance_id']}-rustfs",
            "network": f"cg-{crashed_record['instance_id']}-net",
            "volume": f"cg-{crashed_record['instance_id']}-rustfs-data",
        }
        assert set(new_binding.values()).isdisjoint(old_binding.values())
        with pytest.raises(AssertionError):
            _assert_public_owned_bucket_bindings(
                [new_record, dict(new_record)],
                [],
                [
                    "cg-" + new_record["instance_id"],
                    "cg-" + new_record["instance_id"],
                ],
                [],
            )
        for kind, name in new_binding.items():
            assert exists(kind, name) == 0, f"new owned {kind} is not present"
        owned_proofs = capture_provider_proofs(new_record)
        binding = new_record["binding"]
        foreign_name = f"cg-foreign-p28-{unique_suffix()}-container"
        image_id = image_identity()["Id"]
        created = podman(
            "create", "--name", foreign_name,
            "--network", binding["network_name"],
            "--volume", f"{binding['volume_name']}:/data/rustfs0",
            "--label", "codegrinder.test.fixture=p28-foreign",
            "--label", "codegrinder.test.kind=container",
            image_id,
        )
        foreign_id = created.stdout.strip()
        assert foreign_id
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            assert cli.main(["fixtures", "stop", "rustfs", "--conf", str(config)]) == 2
        assert "FIXTURE_" in err.getvalue()
        saved = store.read_instance(new_record["instance_id"])
        assert saved["phase"] in {"UNCERTAIN", "CLEANUP_PENDING"}
        assert saved["phase"] != "CLEANED"
        assert exists("container", foreign_id) == 0
        assert exists("container", binding["container_name"]) == 0
        assert exists("network", binding["network_name"]) == 0
        assert exists("volume", binding["volume_name"]) == 0

        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            assert cli.main([
                "fixtures", "stop", "missing", "--conf", str(config),
            ]) == 2
        assert "FIXTURE_OPERATION_NOT_FOUND" in err.getvalue()
    finally:
        if foreign_id is not None:
            podman("rm", "-f", foreign_id, check=False)
        if owned_proofs is not None:
            cleanup_proved(owned_proofs)
        shutil.rmtree(remote, ignore_errors=True)

    _p28_public_standalone_cancellation(
        tmp_path, monkeypatch, label="p28-cancel-before-effect",
        fault="before_provider_effect",
    )
    _p28_public_standalone_cancellation(
        tmp_path, monkeypatch, label="p28-cancel-after-start",
        fault="after_owned_start",
    )
    _p28_public_workflow_cancellation(
        tmp_path, monkeypatch, label="p28-cancel-workflow",
    )


def test_p29_public_fail_closed_guards_and_secret_free_diagnostics(tmp_path, monkeypatch):
    assert_runtime()
    harness = HarnessRustFS()
    try:
        harness.start()
        case = tmp_path / "p29"
        repo, remote = _public_disposable_repo(case, with_helper=False)
        try:
            roadmap = case / "roadmap.md"
            _minimal_roadmap(roadmap)
            state_home = case / "standalone-home"
            monkeypatch.setenv("XDG_STATE_HOME", str(state_home))
            monkeypatch.chdir(repo.root)

            # Unsupported provider configuration fails before any state.
            bad_conf = case / "bad-provider.toml"
            bad_conf.write_text(
                "[plan.roadmap]\npath = " + json.dumps(str(roadmap)) + "\n"
                '[fixtures.bad]\nprovider = "unsupported"\n',
                encoding="utf-8",
            )
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                assert cli.main(["fixtures", "check", "bad", "--conf", str(bad_conf)]) == 2
            assert "FIXTURE_CONFIG_INVALID" in err.getvalue()
            assert not state_home.exists()

            # Missing declaration is refused before source selection or effects.
            good_conf = case / "good.toml"
            good_conf.write_text(
                "[plan.roadmap]\npath = " + json.dumps(str(roadmap)) + "\n"
                + "\n".join(_public_fixture_tables([("rustfs", "RUSTFS_")])),
                encoding="utf-8",
            )
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                assert cli.main(["fixtures", "check", "missing", "--conf", str(good_conf)]) == 2
            assert "FIXTURE_CONFIG_INVALID" in err.getvalue()
            assert not state_home.exists()

            # Export collision is refused before source selection or effects.
            collision_conf = case / "collision.toml"
            collision_conf.write_text(
                "[plan.roadmap]\npath = " + json.dumps(str(roadmap)) + "\n"
                + "\n".join(_external_bucket_toml("one", "P29_"))
                + "\n".join(_external_bucket_toml("two", "P29_")),
                encoding="utf-8",
            )
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                assert cli.main(["fixtures", "check", "one,two", "--conf", str(collision_conf)]) == 2
            assert "FIXTURE_CONFIG_INVALID" in err.getvalue()
            assert not state_home.exists()

            # External start/stop are refused and legacy external checks
            # without isolation are refused before effects.
            probe_conf = case / "probe.toml"
            probe_conf.write_text(
                "[plan.roadmap]\npath = " + json.dumps(str(roadmap)) + "\n"
                + "\n".join(_external_bucket_toml("borrowed", "P29_")),
                encoding="utf-8",
            )
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                assert cli.main(["fixtures", "start", "borrowed", "--conf", str(probe_conf)]) == 2
            assert "FIXTURE_CONFIG_INVALID" in err.getvalue()
            assert not state_home.exists()

            legacy_conf = case / "legacy.toml"
            legacy_conf.write_text(
                "[plan.roadmap]\npath = " + json.dumps(str(roadmap)) + "\n"
                '[fixtures.legacy]\nprovider = "external"\n'
                '[fixtures.legacy.settings]\nenvironment = ["LEGACY_ENDPOINT"]\n'
                '[fixtures.legacy.readiness]\ntype = "http"\n'
                'endpoint = "${env.LEGACY_ENDPOINT}"\n'
                '[fixtures.legacy.exports]\nLEGACY_ENDPOINT = "${env.LEGACY_ENDPOINT}"\n',
                encoding="utf-8",
            )
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                assert cli.main(["fixtures", "check", "legacy", "--conf", str(legacy_conf)]) == 2
            assert "FIXTURE_CONFIG_INVALID" in err.getvalue()
            assert not state_home.exists()

            # Stale trusted source fails before any operation or ambient read.
            old_commit = repo.git("rev-parse", "HEAD").decode().strip()
            (repo.root / "src").mkdir(exist_ok=True)
            (repo.root / "src" / "advance.py").write_text("ADVANCE = True\n", encoding="utf-8")
            new_commit = repo.commit("advance remote")
            repo.git("push", "-q", "origin", "main")
            repo.git("update-ref", "refs/remotes/origin/main", old_commit)
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                assert cli.main(["fixtures", "check", "rustfs", "--conf", str(good_conf)]) == 2
            assert "FIXTURE_SOURCE_INVALID" in err.getvalue()
            assert not state_home.exists()

            # Restore only the temporary stale fetched ref in the disposable
            # repository, then prove trusted source selection admits it.
            repo.git("fetch", "-q", "origin", "main")
            remote_main = GitRepo(remote).git(
                "rev-parse", "refs/heads/main",
            ).decode("utf-8").strip()
            fetched_main = repo.git(
                "rev-parse", "refs/remotes/origin/main",
            ).decode("utf-8").strip()
            assert remote_main == new_commit
            assert fetched_main == remote_main
            assert repo.git("rev-parse", "HEAD").decode("utf-8").strip() == remote_main
            trusted = select_trusted_base(repo.root, "main")
            assert trusted.commit == remote_main

            # Secret-bearing borrowed diagnostics stay allowlisted and never
            # expose credentials on stdout, stderr or journal records.
            secret = "p29-secret-" + "z" * 32
            ambient = {
                "P29_ENDPOINT": harness.endpoint,
                "P29_REGION": "us-east-1",
                "P29_ACCESS_KEY": harness.access_key,
                "P29_SECRET_KEY": secret,
            }
            for name, value in ambient.items():
                monkeypatch.setenv(name, value)
            store = StandaloneStore(standalone_state_directory(repo.root))
            before_paths = set(store.operation_paths())
            before_bytes = {path: path.read_bytes() for path in before_paths}
            service_proofs = tuple(harness.proofs)
            correct_client = IndependentS3(
                harness.endpoint, "us-east-1",
                harness.access_key, harness.secret_key,
            )
            before_buckets = correct_client.list_buckets()
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                assert cli.main(["fixtures", "check", "borrowed", "--conf", str(probe_conf)]) == 2
            assert "FIXTURE_READINESS_FAILED" in err.getvalue()
            assert "FIXTURE_SOURCE_INVALID" not in err.getvalue()
            after_paths = set(store.operation_paths())
            new_paths = after_paths - before_paths
            assert len(new_paths) == 1
            assert {path: path.read_bytes() for path in before_paths} == before_bytes
            operation = json.loads(next(iter(new_paths)).read_text(encoding="utf-8"))
            record = store.read_instance(operation["instance_ids"][0])
            assert operation["purpose"] == PURPOSE_CHECK
            assert operation["fixture_ids"] == ["borrowed"]
            assert operation["error"]["code"] == "FIXTURE_READINESS_FAILED"
            assert operation["error"]["phase"] == FixturePhase.PROVISIONED.value
            assert operation["phase"] == FixturePhase.CLEANED.value
            assert record["operation_id"] == operation["operation_id"]
            assert record["provider"] == "external"
            assert record["namespace"].startswith("cg-")
            assert record["error"]["code"] == "FIXTURE_READINESS_FAILED"
            assert record["cleanup"]["disposition"] == "BORROWED_RELEASED"
            assert correct_client.head_bucket(record["namespace"]) == 404
            assert correct_client.list_buckets() == before_buckets
            surfaces = out.getvalue() + err.getvalue()
            for path in store.operation_paths() + store.instance_paths():
                if path.is_file():
                    surfaces += path.read_text(encoding="utf-8")
            for credential in (
                secret, harness.access_key, harness.secret_key,
            ):
                assert credential not in surfaces
            assert harness.alive()
            for proof in service_proofs:
                assert _recheck(proof) is not None
        finally:
            shutil.rmtree(remote, ignore_errors=True)
    finally:
        harness.cleanup()


# ---------------------------------------------------------------------------
# FIXTURE-05-B standalone lifecycle host qualification (S15-S20)
# ---------------------------------------------------------------------------


def _standalone_controller(
    case: Path,
    repo,
    specs: dict,
    providers: dict,
    *,
    state: Path | None = None,
    ambient=None,
) -> StandaloneFixtureController:
    state_root = state or (case / "standalone-state")
    return StandaloneFixtureController(
        state_dir=state_root,
        repository=repo.root,
        base_branch="main",
        specs=specs,
        registry=FixtureRegistry(providers, v2_only=set(providers)),
        attestor=RestrictedComposeCompiler(),
        allocator=TrustedBindingAllocator(_real_ports),
        source_selector=lambda _root, _branch: repo.selection(),
        ambient=ambient,
    )


def _probe_only_external_spec():
    return parse_fixture_specs({"probe": {
        "provider": "external",
        "startup_timeout_seconds": 60,
        "settings": {
            "environment": [
                "PROBE_ENDPOINT",
                "PROBE_REGION",
                "PROBE_ACCESS_KEY",
                "PROBE_SECRET_KEY",
            ],
            "isolation": {"mode": "probe-only"},
        },
        "readiness": {
            "type": "s3",
            "health_path": "/health",
            "endpoint": "${env.PROBE_ENDPOINT}",
            "region": "${env.PROBE_REGION}",
            "access_key": "${env.PROBE_ACCESS_KEY}",
            "secret_key": "${env.PROBE_SECRET_KEY}",
        },
        "exports": {},
    }})["probe"]


def test_s15_standalone_owned_check_and_cleanup(tmp_path):
    assert_runtime()
    case = tmp_path / "s15"
    case.mkdir()
    repo = make_repo(case)
    spec = spec_for("rustfs", export_prefix="RUSTFS_")
    provider = PodmanComposeFixtureProvider(runner=SubprocessPodmanRunner())
    observed: list[tuple[str, str, str]] = []
    original_ready = provider.await_ready

    def ready(handle, context):
        connection = original_ready(handle, context)
        values = {}
        for line in (context.private_directory / "fixture-env").read_text().splitlines():
            key, separator, value = line.partition("=")
            if separator:
                values[key] = value
        port = next(
            entry["host_port"] for entry in context.binding["ports"]
            if entry["variable"] == "RUSTFS_PORT"
        )
        endpoint = f"http://127.0.0.1:{port}"
        client = IndependentS3(
            endpoint, "us-east-1",
            values["RUSTFS_ACCESS_KEY"], values["RUSTFS_SECRET_KEY"],
        )
        assert client.list_buckets() == ()
        receipt = json.loads(
            (context.private_directory / "fixture-receipt.json").read_text()
        )
        assert receipt["version"] == 3
        assert receipt["purpose"] == PURPOSE_CHECK
        assert receipt["ownership"] == "OPERATOR"
        expected_exports = {
            "RUSTFS_ENDPOINT": endpoint,
            "RUSTFS_REGION": "us-east-1",
            "RUSTFS_BUCKET": receipt["namespace"],
            "RUSTFS_ACCESS_KEY": values["RUSTFS_ACCESS_KEY"],
            "RUSTFS_SECRET_KEY": values["RUSTFS_SECRET_KEY"],
        }
        assert set(spec.exports) == set(expected_exports)
        assert dict(connection.environment) == expected_exports
        observed.append((handle.instance_id, context.binding["container_name"], endpoint))
        return connection

    provider.await_ready = ready  # type: ignore[method-assign]
    controller = _standalone_controller(
        case, repo, {"rustfs": spec}, {"podman-compose": provider},
    )
    result = controller.check(["rustfs"])
    assert result.status == "CHECKED"
    assert len(observed) == 1
    operation = StandaloneStore(case / "standalone-state").read_operation(result.operation_id)
    record = StandaloneStore(case / "standalone-state").read_instance(
        operation["instance_ids"][0]
    )
    assert operation["phase"] == "CLEANED"
    assert operation["error"] is None
    assert record["phase"] == "CLEANED"
    assert record["cleanup"] == {
        "kind": "OWNED", "destroyed": True, "disposition": "DESTROYED",
    }
    assert record["handle"]["ownership"] == "OPERATOR"
    assert len(record["handle"]["resource_ids"]) == 3
    binding = record["binding"]
    for kind, name in (
        ("container", binding["container_name"]),
        ("network", binding["network_name"]),
        ("volume", binding["volume_name"]),
    ):
        assert exists(kind, name) == 1
    for kind, resource_id in zip(
        ("container", "network", "volume"), record["handle"]["resource_ids"],
    ):
        assert exists(kind, resource_id) == 1
    assert set(spec.exports) == {
        "RUSTFS_ENDPOINT",
        "RUSTFS_REGION",
        "RUSTFS_BUCKET",
        "RUSTFS_ACCESS_KEY",
        "RUSTFS_SECRET_KEY",
    }
    assert observed[0][0] == record["instance_id"]


def test_s16_standalone_start_status_restart_stop(tmp_path):
    assert_runtime()
    case = tmp_path / "s16"
    case.mkdir()
    repo = make_repo(case)
    spec = spec_for("rustfs", export_prefix="RUSTFS_")
    provider = PodmanComposeFixtureProvider(runner=SubprocessPodmanRunner())
    controller = _standalone_controller(
        case, repo, {"rustfs": spec}, {"podman-compose": provider},
    )
    started = controller.start(["rustfs"])
    state = case / "standalone-state"
    store = StandaloneStore(state)
    operation = store.read_operation(started.operation_id)
    assert operation["phase"] == "READY"
    record = store.read_instance(operation["instance_ids"][0])
    assert record["phase"] == "READY"
    assert record["purpose"] == PURPOSE_START
    receipt = json.loads(
        (scratch_path(record) / "fixture-receipt.json").read_text()
    )
    assert receipt["version"] == 3
    assert receipt["purpose"] == PURPOSE_START
    binding = record["binding"]
    names = [
        ("container", binding["container_name"]),
        ("network", binding["network_name"]),
        ("volume", binding["volume_name"]),
    ]
    for kind, name in names:
        assert exists(kind, name) == 0
    secret_values = []
    for line in (scratch_path(record) / "fixture-env").read_text().splitlines():
        key, separator, value = line.partition("=")
        if separator and key in ("RUSTFS_ACCESS_KEY", "RUSTFS_SECRET_KEY"):
            secret_values.append(value)
    assert len(secret_values) == 2

    # A fresh controller with edited current declarations reads saved pins.
    new_provider = PodmanComposeFixtureProvider(runner=SubprocessPodmanRunner())
    restarted = _standalone_controller(
        case, repo, {"rustfs": spec_for("rustfs", export_prefix="EDITED_RUSTFS_")},
        {"podman-compose": new_provider}, state=state,
    )
    status = restarted.status()
    assert status["fixtures"][0]["saved_phase"] == "READY"
    assert status["fixtures"][0]["live_status"] == "READY"
    rendered = render_status(status)
    state_text = "\n".join(
        path.read_text(encoding="utf-8")
        for path in state.rglob("*")
        if path.is_file() and path.name != "fixture-env"
    )
    for secret in secret_values:
        assert secret not in rendered
        assert secret not in state_text
    assert not (case / "state").exists()

    stopped = restarted.stop(["rustfs"])
    assert stopped.status == "STOPPED"
    cleaned = store.read_operation(started.operation_id)
    assert cleaned["phase"] == "CLEANED"
    cleaned_record = store.read_instance(record["instance_id"])
    assert cleaned_record["phase"] == "CLEANED"
    assert cleaned_record["cleanup"]["disposition"] == "DESTROYED"
    for kind, name in names:
        assert exists(kind, name) == 1
    assert restarted.stop(["rustfs"]).status == "ALREADY_STOPPED"


def test_s17_standalone_multi_failure_and_recovery(tmp_path):
    assert_runtime()
    case = tmp_path / "s17"
    case.mkdir()
    repo = make_repo(case)
    specs = {
        "rustfs": spec_for("rustfs", export_prefix="RUSTFS_"),
        "edge": spec_for("edge", export_prefix="EDGE_"),
    }

    class FailSecondCreateRunner:
        def __init__(self, inner):
            self.inner = inner
            self.creates = 0

        def run(self, argv, *, deadline: float):
            if tuple(argv)[:1] == ("create",):
                self.creates += 1
                if self.creates == 2:
                    return PodmanResult(125)
            return self.inner.run(argv, deadline=deadline)

    class RecordingDestroyProvider(PodmanComposeFixtureProvider):
        def __init__(self):
            super().__init__(runner=FailSecondCreateRunner(SubprocessPodmanRunner()))
            self.destroy_order: list[str] = []

        def destroy(self, spec, context):
            self.destroy_order.append(spec.fixture_id)
            return super().destroy(spec, context)

    provider = RecordingDestroyProvider()
    state = case / "standalone-state"
    controller = _standalone_controller(
        case, repo, specs, {"podman-compose": provider}, state=state,
    )
    with pytest.raises(FixtureLifecycleError) as exc:
        controller.start(["rustfs", "edge"])
    assert exc.value.code == "FIXTURE_PROVISION_FAILED"
    operation_id = exc.value.operation_id
    assert operation_id is not None
    store = StandaloneStore(state)
    operation = store.read_operation(operation_id)
    records = [store.read_instance(item) for item in operation["instance_ids"]]
    assert operation["phase"] == "CLEANED"
    assert operation["error"]["code"] == "FIXTURE_PROVISION_FAILED"
    assert provider.destroy_order == ["edge", "rustfs"]
    assert all(record["phase"] == "CLEANED" for record in records)
    for record in records:
        binding = record["binding"]
        for kind, name in (
            ("container", binding["container_name"]),
            ("network", binding["network_name"]),
            ("volume", binding["volume_name"]),
        ):
            assert exists(kind, name) == 1

    retry_provider = PodmanComposeFixtureProvider(runner=SubprocessPodmanRunner())
    retry = _standalone_controller(
        case, repo, specs, {"podman-compose": retry_provider}, state=state,
    )
    reconciled = retry.reconcile()
    assert reconciled and all(result.cleaned for result in reconciled)
    retried = retry.start(["rustfs", "edge"])
    assert retried.operation_id != operation_id
    retried_operation = store.read_operation(retried.operation_id)
    assert retried_operation["phase"] == "READY"
    assert set(retried_operation["instance_ids"]).isdisjoint(operation["instance_ids"])
    for instance_id in retried_operation["instance_ids"]:
        record = store.read_instance(instance_id)
        for kind, key in (
            ("container", "container_name"),
            ("network", "network_name"),
            ("volume", "volume_name"),
        ):
            assert exists(kind, record["binding"][key]) == 0
    retry.stop(["rustfs", "edge"])
    assert store.read_operation(retried.operation_id)["phase"] == "CLEANED"


def test_s18_standalone_workflow_noninterference(tmp_path):
    assert_runtime()
    case = tmp_path / "s18"
    case.mkdir()
    repo = make_repo(case)
    spec = spec_for("rustfs", export_prefix="RUSTFS_")

    def prepare_workflow(state: Path, operation_id: str):
        provider = PodmanComposeFixtureProvider(runner=SubprocessPodmanRunner())
        manager = FixtureManager(
            state_dir=state,
            registry=FixtureRegistry(
                {"podman-compose": provider}, v2_only={"podman-compose"},
            ),
        )
        with engine.single_runner(state):
            session = manager.prepare_v2(
                operation_id=operation_id,
                pr_id="S18",
                stage="VERIFY",
                fixture_ids=["rustfs"],
                specs={"rustfs": spec},
                selection=repo.selection(),
                attestor=RestrictedComposeCompiler(),
                allocator=TrustedBindingAllocator(_real_ports),
            )
        store = FixtureStore(state)
        operation = store.read_operation(operation_id)
        record = store.read_instance(operation["instance_ids"][0])
        return provider, session, store, operation, record

    workflow_state = case / "workflow-state"
    workflow_provider, workflow_session, workflow_store, workflow_op, workflow_record = (
        prepare_workflow(workflow_state, "S18-WORKFLOW")
    )
    workflow_proofs = capture_provider_proofs(workflow_record)
    workflow_names = {
        key: workflow_record["binding"][key]
        for key in ("container_name", "network_name", "volume_name")
    }
    standalone_state = case / "standalone-state"
    first_standalone_provider = PodmanComposeFixtureProvider(
        runner=SubprocessPodmanRunner()
    )
    standalone = _standalone_controller(
        case, repo, {"rustfs": spec},
        {"podman-compose": first_standalone_provider}, state=standalone_state,
    )
    workflow_aborted = False
    standalone_started: str | None = None
    try:
        # A workflow-owned logical ID is not visible as standalone ownership.
        with pytest.raises(FixtureLifecycleError) as exc:
            standalone.stop(["rustfs"])
        assert exc.value.code == "FIXTURE_OPERATION_NOT_FOUND"
        assert capture_provider_proofs(workflow_record) == workflow_proofs

        # Standalone starts allocate distinct identities beside the workflow
        # resource and stop only their own resources.
        started = standalone.start(["rustfs"])
        standalone_started = started.operation_id
        store = StandaloneStore(standalone_state)
        standalone_op = store.read_operation(started.operation_id)
        standalone_record = store.read_instance(standalone_op["instance_ids"][0])
        assert standalone_record["instance_id"] != workflow_record["instance_id"]
        assert standalone_record["binding"]["container_name"] != workflow_names["container_name"]
        assert capture_provider_proofs(workflow_record) == workflow_proofs
        for kind, name in (
            ("container", workflow_names["container_name"]),
            ("network", workflow_names["network_name"]),
            ("volume", workflow_names["volume_name"]),
        ):
            assert exists(kind, name) == 0
        standalone.stop(["rustfs"])
        standalone_started = None
        assert capture_provider_proofs(workflow_record) == workflow_proofs
        assert workflow_store.read_operation("S18-WORKFLOW")["phase"] == "READY"

        with engine.single_runner(workflow_state):
            workflow_session.abort()
        workflow_aborted = True
        for kind, name in (
            ("container", workflow_names["container_name"]),
            ("network", workflow_names["network_name"]),
            ("volume", workflow_names["volume_name"]),
        ):
            assert exists(kind, name) == 1
        assert workflow_store.read_operation("S18-WORKFLOW")["phase"] == "CLEANED"

        # A fresh VERIFY operation never borrows an active standalone start.
        restarted = standalone.start(["rustfs"])
        standalone_started = restarted.operation_id
        restarted_op = store.read_operation(restarted.operation_id)
        restarted_record = store.read_instance(restarted_op["instance_ids"][0])
        restarted_proofs = capture_provider_proofs(restarted_record)
        fresh_state = case / "workflow-state-fresh"
        fresh_provider, fresh_session, fresh_store, fresh_op, fresh_record = (
            prepare_workflow(fresh_state, "S18-FRESH")
        )
        try:
            assert fresh_op["stage"] == "VERIFY"
            assert fresh_record["instance_id"] != restarted_record["instance_id"]
            for key in ("container_name", "network_name", "volume_name"):
                assert fresh_record["binding"][key] != restarted_record["binding"][key]
            assert capture_provider_proofs(restarted_record) == restarted_proofs
            fresh_proofs = capture_provider_proofs(fresh_record)
            with engine.single_runner(fresh_state):
                fresh_session.abort()
            assert capture_provider_proofs(restarted_record) == restarted_proofs
            cleanup_proved(fresh_proofs)
            assert fresh_store.read_operation("S18-FRESH")["phase"] == "CLEANED"
            assert store.read_operation(restarted.operation_id)["phase"] == "READY"
            # Namespace/IDs never cross into the workflow journal.
            assert workflow_store.read_operation(restarted.operation_id) is None
        finally:
            if fresh_store.read_operation("S18-FRESH")["phase"] != "CLEANED":
                with engine.single_runner(fresh_state):
                    fresh_session.abort()
        standalone.stop(["rustfs"])
        standalone_started = None
    finally:
        if not workflow_aborted:
            with engine.single_runner(workflow_state):
                workflow_session.abort()
        if standalone_started is not None:
            try:
                standalone.stop(["rustfs"])
            except Exception:
                pass
            store = StandaloneStore(standalone_state)
            operation = store.read_operation(standalone_started)
            if operation is not None and operation["phase"] != "CLEANED":
                for instance_id in operation["instance_ids"]:
                    record = store.read_instance(instance_id)
                    if record is not None:
                        cleanup_proved(capture_provider_proofs(record))
        cleanup_proved(workflow_proofs)


def test_s19_standalone_external_probe_only(tmp_path):
    assert_runtime()
    harness = HarnessRustFS()
    try:
        harness.start()
        case = tmp_path / "s19"
        case.mkdir()
        repo = make_repo(case)
        spec = _probe_only_external_spec()
        ambient = {
            "PROBE_ENDPOINT": harness.endpoint,
            "PROBE_REGION": "us-east-1",
            "PROBE_ACCESS_KEY": harness.access_key,
            "PROBE_SECRET_KEY": harness.secret_key,
        }
        provider = ExternalFixtureProvider()
        state = case / "standalone-state"
        controller = _standalone_controller(
            case, repo, {"probe": spec}, {"external": provider},
            state=state, ambient=lambda: dict(ambient),
        )
        client = IndependentS3(
            harness.endpoint, "us-east-1", harness.access_key, harness.secret_key,
        )
        assert client.list_buckets() == ()
        result = controller.check(["probe"])
        assert result.status == "CHECKED"
        store = StandaloneStore(state)
        operation = store.read_operation(result.operation_id)
        record = store.read_instance(operation["instance_ids"][0])
        assert operation["phase"] == "CLEANED"
        assert operation["error"] is None
        assert record["cleanup"] == {
            "kind": "EXTERNAL", "destroyed": False, "disposition": "BORROWED_RELEASED",
        }
        assert client.list_buckets() == ()
        assert harness.alive()
        service_proofs = tuple(harness.proofs)
        for proof in service_proofs:
            assert _recheck(proof) is not None

        # Wrong credentials fail closed without service administration.
        ambient["PROBE_SECRET_KEY"] = "wrong-" + "0" * 40
        with pytest.raises(FixtureLifecycleError) as exc:
            controller.check(["probe"])
        assert exc.value.code == "FIXTURE_READINESS_FAILED"
        failed = store.read_operation(exc.value.operation_id)
        failed_record = store.read_instance(failed["instance_ids"][0])
        assert failed["error"]["code"] == "FIXTURE_READINESS_FAILED"
        assert failed_record["cleanup"]["disposition"] == "BORROWED_RELEASED"
        assert client.list_buckets() == ()
        assert harness.alive()
        for proof in service_proofs:
            assert _recheck(proof) is not None

        operations_before = len(store.operation_paths())
        with pytest.raises(FixtureLifecycleError) as start_exc:
            controller.start(["probe"])
        assert start_exc.value.code == "FIXTURE_CONFIG_INVALID"
        assert len(store.operation_paths()) == operations_before
        with pytest.raises(FixtureLifecycleError) as stop_exc:
            controller.stop(["probe"])
        assert stop_exc.value.code in {
            "FIXTURE_OWNERSHIP_INVALID", "FIXTURE_OPERATION_NOT_FOUND",
        }
        for proof in service_proofs:
            assert _recheck(proof) is not None
        assert client.list_buckets() == ()
    finally:
        harness.cleanup()


def test_s20_standalone_crash_and_foreign_refusal(tmp_path):
    assert_runtime()
    foreign_network = create_test_resource(
        "network", f"cg-foreign-s20-{unique_suffix()}-net",
    )
    foreign_volume = create_test_resource(
        "volume", f"cg-foreign-s20-{unique_suffix()}-data",
    )
    foreign_proofs = [foreign_network, foreign_volume]
    try:
        expected = {
            "intent": ("INTENT", "INTENT"),
            "resource-create": ("INTENT", "PROVISIONING"),
            "receipt": ("INTENT", "PROVISIONED"),
            "cleanup": ("READY", "CLEANUP_PENDING"),
        }
        for fault, (op_phase, record_phase) in expected.items():
            case = tmp_path / f"s20-{fault}"
            case.mkdir()
            repo = make_repo(case)
            state = case / "standalone-state"
            ports = unique_ports(2)
            child = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "tests" / "fixture_standalone_crash_child.py"),
                    "--state", str(state),
                    "--repo", str(repo.root),
                    "--fixture-id", "rustfs",
                    "--fault", fault,
                    "--ports", ",".join(str(port) for port in ports),
                ],
                cwd=ROOT, capture_output=True, text=True, timeout=300,
            )
            assert child.returncode == 73, (fault, child.returncode)
            store = StandaloneStore(state)
            operation_paths = store.operation_paths()
            assert len(operation_paths) == 1
            operation_snapshot = json.loads(operation_paths[0].read_text())
            operation_id = operation_snapshot["operation_id"]
            operation = store.read_operation(operation_id)
            record = store.read_instance(operation["instance_ids"][0])
            assert operation["phase"] == op_phase, (fault, operation["phase"])
            assert record["phase"] == record_phase, (fault, record["phase"])

            provider = PodmanComposeFixtureProvider(
                runner=SubprocessPodmanRunner(),
            )
            controller = _standalone_controller(
                case, repo, {"rustfs": spec_for("rustfs", export_prefix="RUSTFS_")},
                {"podman-compose": provider}, state=state,
            )
            results = controller.reconcile()
            assert results and any(result.cleaned for result in results), (fault, results)
            cleaned = store.read_operation(operation_id)
            cleaned_record = store.read_instance(record["instance_id"])
            assert cleaned["phase"] == "CLEANED", (fault, cleaned["phase"])
            assert cleaned_record["phase"] == "CLEANED", (fault, cleaned_record["phase"])
            binding = cleaned_record["binding"]
            for kind, name in (
                ("container", binding["container_name"]),
                ("network", binding["network_name"]),
                ("volume", binding["volume_name"]),
            ):
                assert exists(kind, name) == 1, (fault, kind)
            for proof in foreign_proofs:
                assert _recheck(proof) is not None

        # Fail-closed foreign attachment retention: the owned resources and
        # the foreign identity remain untouched while the claim is uncertain.
        case = tmp_path / "s20-foreign"
        case.mkdir()
        repo = make_repo(case)
        state = case / "standalone-state"
        provider = PodmanComposeFixtureProvider(runner=SubprocessPodmanRunner())
        controller = _standalone_controller(
            case, repo, {"rustfs": spec_for("rustfs", export_prefix="RUSTFS_")},
            {"podman-compose": provider}, state=state,
        )
        started = controller.start(["rustfs"])
        store = StandaloneStore(state)
        operation = store.read_operation(started.operation_id)
        record = store.read_instance(operation["instance_ids"][0])
        binding = record["binding"]
        owned_proofs = capture_provider_proofs(record)
        foreign_name = f"cg-foreign-s20-{unique_suffix()}-container"
        image_id = image_identity()["Id"]
        created = podman(
            "create", "--name", foreign_name,
            "--network", binding["network_name"],
            "--volume", f"{binding['volume_name']}:/data/rustfs0",
            "--label", "codegrinder.test.fixture=s20-foreign",
            "--label", "codegrinder.test.kind=container",
            image_id,
        )
        foreign_id = created.stdout.strip()
        assert foreign_id
        try:
            with pytest.raises(FixtureLifecycleError):
                controller.stop(["rustfs"])
            saved = store.read_instance(record["instance_id"])
            assert saved["phase"] in {"UNCERTAIN", "CLEANUP_PENDING"}
            assert saved["phase"] != "CLEANED"
            assert exists("container", foreign_id) == 0
            assert exists("container", binding["container_name"]) == 0
            assert exists("network", binding["network_name"]) == 0
            assert exists("volume", binding["volume_name"]) == 0
            for proof in foreign_proofs:
                assert _recheck(proof) is not None
        finally:
            podman("rm", "-f", foreign_id, check=False)
            cleanup_proved(owned_proofs)
        assert exists("container", foreign_id) == 1
        for proof in foreign_proofs:
            assert _recheck(proof) is not None
    finally:
        cleanup_proved(foreign_proofs)


# ---------------------------------------------------------------------------
# FIXTURE-07-C durable attempt observations (C30-C33)
# ---------------------------------------------------------------------------


def _c_observation_identity(orchestrator, pr_id="P1"):
    from codegrinder import attempt_observation

    record = orchestrator.entry(pr_id)["execution"]
    return attempt_observation.identity_from_marker(
        orchestrator.state_dir, record["attempt_observation"],
        pr_id=pr_id, stage=record["stage"], attempt_id=record["id"],
    )


def _c_assert_attempt_observations(orchestrator, stage, *, check_indices=()):
    from codegrinder import attempt_observation

    record = orchestrator.entry("P1")["execution"]
    attempt_id = record["id"]
    assert record["stage"] == stage
    identity = _c_observation_identity(orchestrator)
    directory = orchestrator.state_dir / "attempt-observations" / "P1" / attempt_id
    for component in (
        orchestrator.state_dir / "attempt-observations",
        orchestrator.state_dir / "attempt-observations" / "P1",
        directory,
    ):
        info = component.lstat()
        assert stat.S_ISDIR(info.st_mode)
        assert stat.S_IMODE(info.st_mode) == 0o700
    for path in directory.iterdir():
        info = path.lstat()
        assert stat.S_ISREG(info.st_mode)
        assert stat.S_IMODE(info.st_mode) == 0o600
        assert info.st_nlink == 1
    baseline, baseline_pin = attempt_observation.read_snapshot(
        orchestrator.state_dir, identity, "attempt-baseline.json",
    )
    assert baseline["phase"] == "BASELINE"
    assert baseline["visibility"] == "PRIVATE"
    assert record["attempt_observation"]["baseline"] == baseline_pin
    final, final_pin = attempt_observation.read_snapshot(
        orchestrator.state_dir, identity, "attempt-final.json",
    )
    assert final["phase"] == "FINAL"
    assert record["attempt_observation"]["final"] == final_pin
    comparison, _ = attempt_observation.read_comparison(
        orchestrator.state_dir, identity, "attempt-comparison.json",
        baseline, baseline_pin, final, final_pin,
    )
    assert comparison["phase"] == "COMPARISON"
    assert comparison["baseline_pin"] == baseline_pin
    assert comparison["final_pin"] == final_pin
    for index in check_indices:
        check_identity = attempt_observation.check_identity(identity, index)
        check_baseline, check_bpin = attempt_observation.read_snapshot(
            orchestrator.state_dir, check_identity,
            attempt_observation.attempt_name("baseline", index),
        )
        check_final, check_fpin = attempt_observation.read_snapshot(
            orchestrator.state_dir, check_identity,
            attempt_observation.attempt_name("final", index),
        )
        attempt_observation.read_comparison(
            orchestrator.state_dir, check_identity,
            attempt_observation.attempt_name("comparison", index),
            check_baseline, check_bpin, check_final, check_fpin,
        )
        assert check_baseline["check_index"] == index
        assert check_final["check_index"] == index
    return baseline_pin, final_pin


_C_OBSERVATION_PLAN = (
    "## Scope\n" + ("Verified durable observation design. " * 12)
    + "\n## Steps\n## Tests\n## Decision Matrix\n## Stop Conditions\n"
)


def _c_seed_planned_workflow(orchestrator) -> None:
    pid = "P1"
    orchestrator._begin_attempt(pid, "PLAN")
    orchestrator._admit_agent_attempt(pid, "plan")
    orchestrator._persist_handoff(
        pid, "plan.md", (_C_OBSERVATION_PLAN + "\n").encode("utf-8"),
    )
    orchestrator.entry(pid)["active_plan"] = "plan.md"
    orchestrator._record_step_result(
        pid, stage="PLAN", outcome="POSITIVE", verdict="READY",
    )
    orchestrator.transition(pid, "CODE", "test")
    orchestrator._finish_attempt(pid, "SUCCEEDED")


def _c_enter_fixup(orchestrator) -> None:
    orchestrator.entry("P1")["fixups"] = 1
    orchestrator._persist_handoff(
        "P1", "plan-fixup-1.md", (_C_OBSERVATION_PLAN + "\n").encode("utf-8"),
    )
    orchestrator._persist_handoff("P1", "feedback-1.json", b'{"findings":[]}\n')
    orchestrator.entry("P1")["active_plan"] = "plan-fixup-1.md"
    orchestrator.transition("P1", "CODE_FIXUP", "test")


def _c_next_attempt_id(orchestrator) -> str:
    counter = orchestrator.entry("P1").get("attempt_counter", 0)
    return f"P1-{counter + 1:08d}"


def test_c30_fixture_free_attempt_capture(tmp_path, monkeypatch):
    from codegrinder.adapters.pi import PiAdapter
    from codegrinder.coding_settings import BackoffSettings, CodingSettings

    assert_runtime()
    _patch_scope(monkeypatch)
    case = tmp_path / "c30"
    case.mkdir()
    repo = make_repo(case)
    state_dir = case / "state"
    cli = write_owned_coding_cli(case / "owned-native-coding-cli", fixture_free=True)
    coder = PiAdapter(
        provider="test-provider", model="test-model",
        executable=str(cli), reasoning_effort="high",
    )
    check_witness = case / "check-witness.json"
    check_script = case / "check-fixture-free.py"
    check_script.write_text(
        "import json, os, pathlib\n"
        f"state = pathlib.Path({str(state_dir)!r})\n"
        "record = json.loads((state / 'state.json').read_text())['prs']['P1']['execution']\n"
        "attempt_id = record['id']\n"
        "directory = state / 'attempt-observations' / 'P1' / attempt_id\n"
        "baseline = (directory / 'attempt-baseline.json').is_file()\n"
        "check_baseline = (directory / 'check-0-baseline.json').is_file()\n"
        "final_absent = not (directory / 'attempt-final.json').exists()\n"
        f"pathlib.Path({str(check_witness)!r}).write_text(json.dumps({{"
        "'attempt_id': attempt_id, 'baseline': baseline, "
        "'check_baseline': check_baseline, 'final_absent': final_absent}))\n"
        "assert baseline and check_baseline and final_absent\n",
        encoding="utf-8",
    )
    check = f"{sys.executable} {check_script}"
    settings = CodingSettings(backoff=BackoffSettings(enabled=False))
    orchestrator = _workflow_orchestrator(
        case, repo, {}, None, coder, [check], [],
        coding_settings=settings,
    )
    monkeypatch.setattr(orchestrator, "prepare", lambda pid: (repo.root, "prflow/P1"))
    monkeypatch.setenv("CG_TEST_STATE_DIR", str(state_dir))
    code_receipt = case / "code-receipt.json"
    fixup_receipt = case / "fixup-receipt.json"
    monkeypatch.setenv(CHILD_RECEIPT_ENV, str(code_receipt))
    monkeypatch.setenv(CODING_PHASE_ENV, "code")
    monkeypatch.setenv(CODING_ORDINAL_ENV, "0")
    _c_seed_planned_workflow(orchestrator)
    pr = orchestrator.config["prs"][0]

    # CODE through the native advance boundary with a real coding child.
    assert _c_next_attempt_id(orchestrator) == "P1-00000002"
    monkeypatch.setenv("CG_TEST_EXPECT_ATTEMPT_ID", _c_next_attempt_id(orchestrator))
    with engine.single_runner(state_dir):
        orchestrator.advance(pr)
    code_record = orchestrator.entry("P1")["execution"]
    code_id = code_record["id"]
    assert code_id == "P1-00000002"
    assert code_record["stage"] == "CODE"
    assert code_record["status"] == "SUCCEEDED"
    receipt = json.loads(code_receipt.read_text(encoding="utf-8"))
    assert receipt["phase"] == "code" and receipt["ordinal"] == 0
    observations = receipt["observations"]
    assert set(observations) == {
        "fixture_free", "baseline_present", "artifact_directory_absent",
    }
    assert observations["fixture_free"] is True
    assert observations["baseline_present"] is True
    assert observations["artifact_directory_absent"] is True
    assert code_record["process"]["pid"] == receipt["pid"]
    assert process_status(code_record["process"]) == "EXITED"
    _c_assert_attempt_observations(orchestrator, "CODE")
    code_journal = orchestrator._attempt_path("P1", code_id).read_bytes()
    code_counts = json.loads(json.dumps(orchestrator.entry("P1")["step_attempt_counts"]))

    # CODE_FIXUP through the same native boundary with a fresh owned child.
    _c_enter_fixup(orchestrator)
    fixup_receipt_env = fixup_receipt
    monkeypatch.setenv(CHILD_RECEIPT_ENV, str(fixup_receipt_env))
    monkeypatch.setenv(CODING_PHASE_ENV, "fixup")
    monkeypatch.setenv(CODING_ORDINAL_ENV, "1")
    monkeypatch.setenv("CG_TEST_EXPECT_ATTEMPT_ID", _c_next_attempt_id(orchestrator))
    with engine.single_runner(state_dir):
        orchestrator.advance(pr)
    fixup_record = orchestrator.entry("P1")["execution"]
    fixup_id = fixup_record["id"]
    assert fixup_id == "P1-00000003"
    assert fixup_record["stage"] == "CODE_FIXUP"
    assert fixup_record["status"] == "SUCCEEDED"
    fixup_data = json.loads(fixup_receipt.read_text(encoding="utf-8"))
    assert fixup_data["phase"] == "fixup" and fixup_data["ordinal"] == 1
    fixup_observations = fixup_data["observations"]
    assert set(fixup_observations) == {
        "fixture_free", "baseline_present", "artifact_directory_absent",
    }
    assert fixup_observations["fixture_free"] is True
    assert fixup_observations["baseline_present"] is True
    assert fixup_observations["artifact_directory_absent"] is True
    assert fixup_record["process"]["pid"] == fixup_data["pid"]
    _c_assert_attempt_observations(orchestrator, "CODE_FIXUP")
    fixup_journal = orchestrator._attempt_path("P1", fixup_id).read_bytes()
    assert orchestrator._attempt_path("P1", code_id).read_bytes() == code_journal

    # VERIFY with a real check subprocess and check-index association.
    monkeypatch.setenv("CG_TEST_EXPECT_ATTEMPT_ID", _c_next_attempt_id(orchestrator))
    with engine.single_runner(state_dir):
        orchestrator.advance(pr)
    verify_record = orchestrator.entry("P1")["execution"]
    verify_id = verify_record["id"]
    assert verify_id == "P1-00000004"
    assert verify_record["stage"] == "VERIFY"
    assert verify_record["status"] == "SUCCEEDED"
    assert orchestrator.entry("P1")["stage"] == "PUBLISH"
    assert verify_id != code_id and verify_id != fixup_id
    witness = json.loads(check_witness.read_text(encoding="utf-8"))
    assert witness == {
        "attempt_id": verify_id,
        "baseline": True,
        "check_baseline": True,
        "final_absent": True,
    }
    _c_assert_attempt_observations(orchestrator, "VERIFY", check_indices=(0,))
    assert orchestrator._attempt_path("P1", code_id).read_bytes() == code_journal
    assert orchestrator._attempt_path("P1", fixup_id).read_bytes() == fixup_journal
    assert orchestrator.entry("P1")["attempt_counter"] == 4
    assert orchestrator.entry("P1")["step_attempt_counts"]["code"] >= code_counts["code"]
    for attempt_id in (code_id, fixup_id, verify_id):
        journal = json.loads(
            orchestrator._attempt_path("P1", attempt_id).read_text(encoding="utf-8"),
        )
        assert journal["id"] == attempt_id
        assert "fixture_operation" not in journal
        assert "fixture_ids" not in journal
    assert not (state_dir / "fixtures").exists()


def test_c31_fixture_attempt_capture(tmp_path, monkeypatch):
    from codegrinder.adapters.pi import PiAdapter
    from codegrinder.coding_settings import BackoffSettings, CodingSettings

    assert_runtime()
    _patch_scope(monkeypatch)
    case = tmp_path / "c31"
    case.mkdir()
    repo = make_repo(case)
    spec = spec_for("rustfs", export_prefix="RUSTFS_")
    specs = {"rustfs": spec}
    provider = PodmanComposeFixtureProvider(runner=SubprocessPodmanRunner())
    secrets = _capture_generated_secrets(provider)
    runtime = _owned_runtime(case, repo, provider)
    receipts = _private_receipt_dir(case / "native-receipts")
    probe_receipt = receipts / "probe.jsonl"
    code_receipt = receipts / "code.json"
    fixup_receipt = receipts / "fixup.json"
    cli = write_owned_coding_cli(case / "owned-native-coding-cli")
    coder = PiAdapter(
        provider="test-provider", model="test-model",
        executable=str(cli), reasoning_effort="high",
    )
    monkeypatch.setenv(PROBE_RECEIPT_ENV, str(probe_receipt))
    monkeypatch.setenv(CHILD_RECEIPT_ENV, str(code_receipt))
    monkeypatch.setenv(CODING_PHASE_ENV, "code")
    monkeypatch.setenv(CODING_ORDINAL_ENV, "0")
    monkeypatch.setenv(FIXTURE_SPECS_ENV, json.dumps([
        {"fixture_id": "rustfs", "prefix": "RUSTFS_"},
    ], sort_keys=True))
    monkeypatch.setenv(
        "CODEGRINDER_CHECK_ARTIFACT_DIR", str(case / "stale-check-artifacts"),
    )
    check_result = case / "check-result"
    sequence = case / "check-sequence"
    check_script = _s3_script(
        case / "check-rustfs.py", "RUSTFS_", result=check_result,
        sequence=sequence, label="1",
    )
    second_marker = case / "check-2-ran"
    second_script = case / "check-env.py"
    second_script.write_text(
        "import os, pathlib\n"
        "assert os.environ.get('RUSTFS_BUCKET')\n"
        "assert os.environ.get('CODEGRINDER_CHECK_ARTIFACT_DIR')\n"
        f"pathlib.Path({str(second_marker)!r}).write_text('ran')\n"
        f"with open({str(sequence)!r}, 'a', encoding='utf-8') as handle:\n"
        "    handle.write('2')\n",
        encoding="utf-8",
    )
    checks = [
        f"{sys.executable} {check_script}",
        f"{sys.executable} {second_script}",
    ]
    settings = CodingSettings(backoff=BackoffSettings(enabled=False))
    orchestrator = _workflow_orchestrator(
        case, repo, specs, runtime, coder, checks, ["rustfs"],
        coding_settings=settings,
    )
    monkeypatch.setattr(orchestrator, "prepare", lambda pid: (repo.root, "prflow/P1"))
    events: list[tuple[str, str]] = []
    original_prepare = runtime.manager.prepare_v2

    def prepare_checked(**kwargs):
        record = orchestrator.entry("P1")["execution"]
        attempt_id = record["id"]
        assert record["attempt_observation"]["baseline"] is not None
        assert (
            case / "state" / "attempt-observations" / "P1" / attempt_id /
            "attempt-baseline.json"
        ).is_file()
        events.append(("prepare", attempt_id))
        return original_prepare(**kwargs)

    original_destroy = provider.destroy

    def destroy_checked(specification, context):
        record = orchestrator.entry("P1")["execution"]
        attempt_id = record["id"]
        assert not (
            case / "state" / "attempt-observations" / "P1" / attempt_id /
            "attempt-final.json"
        ).exists()
        events.append(("destroy", attempt_id))
        return original_destroy(specification, context)

    monkeypatch.setattr(runtime.manager, "prepare_v2", prepare_checked)
    monkeypatch.setattr(provider, "destroy", destroy_checked)
    _c_seed_planned_workflow(orchestrator)
    pr = orchestrator.config["prs"][0]

    # CODE with real rootless Podman/RustFS setup and teardown through advance().
    with engine.single_runner(case / "state"):
        orchestrator.advance(pr)
    code_record = orchestrator.entry("P1")["execution"]
    code_id = code_record["id"]
    assert code_record["stage"] == "CODE"
    assert code_record["status"] == "SUCCEEDED"
    assert ("prepare", code_id) in events and ("destroy", code_id) in events
    assert events.index(("prepare", code_id)) < events.index(("destroy", code_id))
    _c_assert_attempt_observations(orchestrator, "CODE")
    store = FixtureStore(case / "state")
    code_op = store.read_operation(code_id)
    assert code_op is not None and code_op["phase"] == FixturePhase.CLEANED.value
    code_records = [store.read_instance(item) for item in code_op["instance_ids"]]
    assert all(record is not None for record in code_records)
    code_child = json.loads(code_receipt.read_text(encoding="utf-8"))
    _assert_owned_child_receipt(
        code_child, code_records, phase="code", ordinal=0,
    )
    _assert_child_process_binding(code_child, code_op, code_record)
    _assert_owned_resources_absent(code_records[0])
    code_journal = orchestrator._attempt_path("P1", code_id).read_bytes()

    # CODE_FIXUP with a fresh real fixture operation and owned child.
    _c_enter_fixup(orchestrator)
    monkeypatch.setenv(CHILD_RECEIPT_ENV, str(fixup_receipt))
    monkeypatch.setenv(CODING_PHASE_ENV, "fixup")
    monkeypatch.setenv(CODING_ORDINAL_ENV, "1")
    with engine.single_runner(case / "state"):
        orchestrator.advance(pr)
    fixup_record = orchestrator.entry("P1")["execution"]
    fixup_id = fixup_record["id"]
    assert fixup_id != code_id
    assert fixup_record["stage"] == "CODE_FIXUP"
    assert fixup_record["status"] == "SUCCEEDED"
    assert ("prepare", fixup_id) in events and ("destroy", fixup_id) in events
    assert events.index(("prepare", fixup_id)) < events.index(("destroy", fixup_id))
    _c_assert_attempt_observations(orchestrator, "CODE_FIXUP")
    fixup_op = store.read_operation(fixup_id)
    assert fixup_op is not None and fixup_op["phase"] == FixturePhase.CLEANED.value
    fixup_records = [store.read_instance(item) for item in fixup_op["instance_ids"]]
    assert all(record is not None for record in fixup_records)
    fixup_child = json.loads(fixup_receipt.read_text(encoding="utf-8"))
    _assert_owned_child_receipt(
        fixup_child, fixup_records, phase="fixup", ordinal=1,
    )
    _assert_child_process_binding(fixup_child, fixup_op, fixup_record)
    _assert_owned_resources_absent(fixup_records[0])
    fixup_journal = orchestrator._attempt_path("P1", fixup_id).read_bytes()
    assert orchestrator._attempt_path("P1", code_id).read_bytes() == code_journal

    # VERIFY with fresh real fixture operation, production worker and two checks.
    with engine.single_runner(case / "state"):
        orchestrator.advance(pr)
    verify_record = orchestrator.entry("P1")["execution"]
    verify_id = verify_record["id"]
    assert verify_id not in (code_id, fixup_id)
    assert verify_record["stage"] == "VERIFY"
    assert verify_record["status"] == "SUCCEEDED"
    assert orchestrator.entry("P1")["stage"] == "PUBLISH"
    assert second_marker.exists()
    assert sequence.read_text(encoding="utf-8") == "12"
    assert ("prepare", verify_id) in events and ("destroy", verify_id) in events
    assert events.index(("prepare", verify_id)) < events.index(("destroy", verify_id))
    _c_assert_attempt_observations(orchestrator, "VERIFY", check_indices=(0, 1))
    verify_op = store.read_operation(verify_id)
    assert verify_op is not None and verify_op["phase"] == FixturePhase.CLEANED.value
    verify_records = [store.read_instance(item) for item in verify_op["instance_ids"]]
    assert all(record is not None for record in verify_records)
    _assert_owned_resources_absent(verify_records[0])
    for attempt_id in (code_id, fixup_id, verify_id):
        operation = store.read_operation(attempt_id)
        assert operation is not None
        assert operation["phase"] == FixturePhase.CLEANED.value
        records = [store.read_instance(item) for item in operation["instance_ids"]]
        assert all(record is not None for record in records)
        _assert_owned_resources_absent(records[0])
    assert orchestrator._attempt_path("P1", code_id).read_bytes() == code_journal
    assert orchestrator._attempt_path("P1", fixup_id).read_bytes() == fixup_journal
    assert len({code_id, fixup_id, verify_id}) == 3
    _assert_secrets_not_persisted(secrets, case / "state", receipts)
    assert all(path.stat().st_mode & 0o077 == 0 for path in receipts.iterdir())


def _c32_child(case: Path, action: str, *, fixture: bool = False,
               fault: str = "",
               environment_extra: dict[str, str] | None = None,
               ) -> subprocess.CompletedProcess[str]:
    environment = dict(os.environ)
    environment["PYTHONPATH"] = os.pathsep.join([
        str(ROOT / "tests"), str(ROOT / "src"),
        environment.get("PYTHONPATH", ""),
    ])
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    environment.pop("CG_OBSERVATION_SCAN_LOG", None)
    environment.pop("CG_OBSERVATION_EVENT_LOG", None)
    if fault:
        environment["CG_OBSERVATION_RECOVERY_FAULT"] = fault
    else:
        environment.pop("CG_OBSERVATION_RECOVERY_FAULT", None)
    if environment_extra:
        environment.update(environment_extra)
    command = [
        sys.executable, str(ROOT / "tests" / "fixture_observation_child.py"),
        "--case", str(case), "--action", action,
    ]
    if fixture:
        command.append("--fixture")
    return subprocess.run(
        command, cwd=ROOT, env=environment, capture_output=True, text=True, timeout=300,
    )


def _c32_state_record(case: Path) -> tuple[dict, dict]:
    state = json.loads((case / "state" / "state.json").read_text(encoding="utf-8"))
    attempt = state["prs"]["P1"]["execution"]
    journal = json.loads(
        (case / "state" / "attempts" / "P1" / f"{attempt['id']}.json").read_text(
            encoding="utf-8",
        )
    )
    return attempt, journal


def _c32_recovery_directory(case: Path) -> tuple[dict, dict, Path]:
    attempt, journal = _c32_state_record(case)
    directory = case / "state" / "attempt-observations" / "P1" / attempt["id"]
    return attempt, journal, directory


def _c32_pr_entry_snapshot(case: Path, attempt_id: str) -> tuple[int, dict, list]:
    state = json.loads((case / "state" / "state.json").read_text(encoding="utf-8"))
    entry = state["prs"]["P1"]
    execution = entry.get("execution")
    assert isinstance(execution, dict)
    assert execution.get("id") == attempt_id
    journal = json.loads(
        (case / "state" / "attempts" / "P1" / f"{attempt_id}.json").read_text(
            encoding="utf-8",
        )
    )
    assert journal.get("id") == attempt_id
    stage = execution.get("stage")
    assert isinstance(stage, str) and stage
    assert journal.get("stage") == stage
    counter = entry.get("attempt_counter")
    assert type(counter) is int and counter > 0
    counts = entry.get("step_attempt_counts")
    assert isinstance(counts, dict)
    admissions = entry.get("step_attempt_admissions")
    assert isinstance(admissions, list)
    return (
        counter,
        json.loads(json.dumps(counts)),
        json.loads(json.dumps(admissions)),
    )


def _c32_kill_pid_group(pid: int) -> None:
    try:
        os.killpg(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except OSError:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def test_c32_capture_restart_and_second_interruption(tmp_path):
    from codegrinder import attempt_observation

    assert_runtime()
    # Prelaunch crash: full locked recovery captures one recovery final and
    # comparison, then reuses it without recapture on a second pass.
    prelaunch = tmp_path / "prelaunch"
    make_repo(prelaunch, name="trusted")
    result = _c32_child(prelaunch, "prelaunch")
    assert result.returncode == 73, (result.stdout[-1000:], result.stderr[-2000:])
    before, before_journal, directory = _c32_recovery_directory(prelaunch)
    assert before["launch_state"] == "NOT_STARTED" and before["process"] is None
    count_before = _c32_pr_entry_snapshot(prelaunch, before["id"])
    baseline_path = directory / "attempt-baseline.json"
    baseline_bytes = baseline_path.read_bytes()
    recover = _c32_child(prelaunch, "recover")
    assert recover.returncode == 0, recover.stderr[-2000:]
    after, after_journal, _ = _c32_recovery_directory(prelaunch)
    assert after["id"] == before["id"]
    assert after_journal["id"] == before_journal["id"]
    assert _c32_pr_entry_snapshot(prelaunch, before["id"]) == count_before
    assert baseline_path.read_bytes() == baseline_bytes
    final_path = directory / "attempt-recovery-final.json"
    comparison_path = directory / "attempt-comparison.json"
    assert final_path.is_file() and comparison_path.is_file()
    final_bytes = final_path.read_bytes()
    comparison_bytes = comparison_path.read_bytes()
    second = _c32_child(prelaunch, "recover")
    assert second.returncode == 0, second.stderr[-2000:]
    assert _c32_pr_entry_snapshot(prelaunch, before["id"]) == count_before
    assert final_path.read_bytes() == final_bytes
    assert comparison_path.read_bytes() == comparison_bytes

    # Spawn-before-callback crash: real child spawned, but no durable launch
    # callback. Recovery records launch uncertainty, no final or comparison.
    launched = tmp_path / "launched"
    make_repo(launched, name="trusted")
    result = _c32_child(launched, "launched")
    assert result.returncode == 73, (result.stdout[-1000:], result.stderr[-2000:])
    assert (launched / "launched-child-pid").is_file()
    before, _before_journal, directory = _c32_recovery_directory(launched)
    assert before["launch_state"] == "LAUNCHING" and before["process"] is None
    count_before = _c32_pr_entry_snapshot(launched, before["id"])
    recover = _c32_child(launched, "recover")
    assert recover.returncode != 0
    assert "RECOVERY_CODING_PROCESS_UNKNOWN" in recover.stderr
    after, _after_journal, _ = _c32_recovery_directory(launched)
    assert after["id"] == before["id"]
    assert _c32_pr_entry_snapshot(launched, before["id"]) == count_before
    assert not (directory / "attempt-recovery-final.json").exists()
    assert not (directory / "attempt-final.json").exists()
    assert not (directory / "attempt-comparison.json").exists()
    identity = attempt_observation.identity_from_marker(
        launched / "state", before["attempt_observation"],
        pr_id="P1", stage="CODE", attempt_id=before["id"],
    )
    incomplete = attempt_observation.read_incomplete(
        launched / "state", identity, "attempt-recovery-final.json",
    )
    assert incomplete is not None
    assert incomplete["reason_code"] == "ATTEMPT_LAUNCH_UNCERTAIN"

    # Baseline publication-before-pin: fixed incomplete, no recovery final.
    persistence = tmp_path / "persistence"
    make_repo(persistence, name="trusted")
    result = _c32_child(persistence, "persistence")
    assert result.returncode == 73, (result.stdout[-1000:], result.stderr[-2000:])
    before, before_journal, directory = _c32_recovery_directory(persistence)
    counts = _c32_pr_entry_snapshot(persistence, before["id"])
    state_before = (persistence / "state" / "state.json").read_bytes()
    journal_before = (
        persistence / "state" / "attempts" / "P1" / f"{before['id']}.json"
    ).read_bytes()
    recover = _c32_child(persistence, "recover")
    assert recover.returncode == 0, recover.stderr[-2000:]
    assert (directory / "attempt-baseline.json").is_file()
    assert (directory / "attempt-baseline-incomplete.json").is_file()
    assert not (directory / "attempt-recovery-final.json").exists()
    assert not (directory / "attempt-comparison.json").exists()
    assert (persistence / "state" / "state.json").read_bytes() != b""
    still, still_journal, _ = _c32_recovery_directory(persistence)
    assert still["id"] == before["id"]
    assert still_journal["id"] == before_journal["id"]
    assert _c32_pr_entry_snapshot(persistence, before["id"]) == counts
    assert (directory / "attempt-baseline-incomplete.json").is_file()
    assert state_before and journal_before

    # Final publication-before-pin and before-comparison: exact final bytes are
    # reused and one comparison is published after full locked reconciliation.
    for action in ("final_publication", "before_comparison"):
        case = tmp_path / action
        make_repo(case, name="trusted")
        result = _c32_child(case, action)
        assert result.returncode == 73, (action, result.stderr[-2000:])
        before, before_journal, directory = _c32_recovery_directory(case)
        final_path = directory / "attempt-final.json"
        assert final_path.is_file()
        final_bytes = final_path.read_bytes()
        count_before = _c32_pr_entry_snapshot(case, before["id"])
        recover = _c32_child(case, "recover")
        assert recover.returncode == 0, (action, recover.stderr[-2000:])
        after, after_journal, _ = _c32_recovery_directory(case)
        assert after["id"] == before["id"]
        assert after_journal["id"] == before_journal["id"]
        assert _c32_pr_entry_snapshot(case, before["id"]) == count_before
        final_path = directory / "attempt-final.json"
        comparison_path = directory / "attempt-comparison.json"
        assert final_path.read_bytes() == final_bytes
        assert comparison_path.is_file()
        assert not (directory / "attempt-recovery-final.json").exists()
        comparison_bytes = comparison_path.read_bytes()
        second = _c32_child(case, "recover")
        assert second.returncode == 0, (action, second.stderr[-2000:])
        assert _c32_pr_entry_snapshot(case, before["id"]) == count_before
        assert final_path.read_bytes() == final_bytes
        assert comparison_path.read_bytes() == comparison_bytes

    # Fixture teardown crash: existing fixture reconciliation runs first and
    # the recovery final uses the original pinned baseline after cleanup.
    teardown = tmp_path / "teardown"
    make_repo(teardown, name="trusted")
    result = _c32_child(teardown, "teardown", fixture=True)
    assert result.returncode == 73, (result.stdout[-1000:], result.stderr[-2000:])
    assert (teardown / "teardown-child").is_file()
    attempt_before, _, directory = _c32_recovery_directory(teardown)
    counts = _c32_pr_entry_snapshot(teardown, attempt_before["id"])
    baseline_bytes = (directory / "attempt-baseline.json").read_bytes()
    operation = FixtureStore(teardown / "state").read_operation(attempt_before["id"])
    assert operation is not None and operation["phase"] != FixturePhase.CLEANED.value
    recover = _c32_child(teardown, "recover", fixture=True)
    assert recover.returncode != 0
    assert "RECOVERY_CODING_OUTCOME_UNKNOWN" in recover.stderr
    assert (directory / "attempt-recovery-final.json").is_file()
    assert (directory / "attempt-comparison.json").is_file()
    assert (directory / "attempt-baseline.json").read_bytes() == baseline_bytes
    assert _c32_pr_entry_snapshot(teardown, attempt_before["id"]) == counts
    operation = FixtureStore(teardown / "state").read_operation(attempt_before["id"])
    assert operation is not None and operation["phase"] == FixturePhase.CLEANED.value
    records = [FixtureStore(teardown / "state").read_instance(item)
               for item in operation["instance_ids"]]
    assert all(record is not None for record in records)

    # Second interruption during recovery final publication: evidence is
    # retained and the next recovery reuses it without a second scan.
    for fault, has_final in (("before_final", False), ("after_final", True)):
        interrupted = tmp_path / f"second-{fault}"
        make_repo(interrupted, name="trusted")
        result = _c32_child(interrupted, "prelaunch")
        assert result.returncode == 73
        before_interruption, _, _ = _c32_recovery_directory(interrupted)
        attempt_id = before_interruption["id"]
        counts = _c32_pr_entry_snapshot(interrupted, attempt_id)
        first = _c32_child(interrupted, "recover", fault=fault)
        assert first.returncode == 73, first.stderr[-2000:]
        attempt, _, directory = _c32_recovery_directory(interrupted)
        assert attempt["id"] == attempt_id
        assert _c32_pr_entry_snapshot(interrupted, attempt_id) == counts
        recovery_final = directory / "attempt-recovery-final.json"
        comparison = directory / "attempt-comparison.json"
        assert recovery_final.is_file() is has_final
        assert not comparison.exists()
        recovery_bytes = recovery_final.read_bytes() if has_final else None
        second = _c32_child(interrupted, "recover")
        assert second.returncode == 0, second.stderr[-2000:]
        assert _c32_pr_entry_snapshot(interrupted, attempt_id) == counts
        assert recovery_final.is_file()
        assert comparison.is_file()
        if recovery_bytes is not None:
            assert recovery_final.read_bytes() == recovery_bytes

    # Active saved process refuses before any final/comparison; after it exits
    # (quiescence) full locked recovery produces one recovery final.
    active = tmp_path / "active"
    make_repo(active, name="trusted")
    result = _c32_child(active, "active")
    assert result.returncode == 0, result.stderr[-2000:]
    pid_path = active / "active-pid"
    pid = int(pid_path.read_text(encoding="utf-8"))
    try:
        attempt_before, before_journal, directory = _c32_recovery_directory(active)
        assert process_status(attempt_before["process"]) == "ACTIVE"
        count_before = _c32_pr_entry_snapshot(active, attempt_before["id"])
        recover = _c32_child(active, "recover")
        assert recover.returncode != 0
        assert "RECOVERY_PREVIOUS_PROCESS_ACTIVE" in recover.stderr
        assert not (directory / "attempt-recovery-final.json").exists()
        assert not (directory / "attempt-comparison.json").exists()
        after, _after_journal, _ = _c32_recovery_directory(active)
        assert after["id"] == attempt_before["id"]
        assert _c32_pr_entry_snapshot(active, attempt_before["id"]) == count_before
        _c32_kill_pid_group(pid)
        deadline = time.monotonic() + 10
        while process_status(attempt_before["process"]) != "EXITED":
            assert time.monotonic() < deadline
            time.sleep(0.05)
        recover = _c32_child(active, "recover")
        assert recover.returncode != 0
        assert "RECOVERY_CODING_OUTCOME_UNKNOWN" in recover.stderr
        assert (directory / "attempt-recovery-final.json").is_file()
        assert (directory / "attempt-comparison.json").is_file()
        assert _c32_pr_entry_snapshot(active, attempt_before["id"]) == count_before
    finally:
        _c32_kill_pid_group(pid)

    # Unknown saved process identity refuses before any observation write.
    unknown = tmp_path / "unknown"
    make_repo(unknown, name="trusted")
    result = _c32_child(unknown, "unknown")
    assert result.returncode == 0, result.stderr[-2000:]
    before, _, directory = _c32_recovery_directory(unknown)
    counts = _c32_pr_entry_snapshot(unknown, before["id"])
    recover = _c32_child(unknown, "recover")
    assert recover.returncode != 0
    assert "RECOVERY_PROCESS_IDENTITY_UNKNOWN" in recover.stderr
    assert not (directory / "attempt-recovery-final.json").exists()
    assert not (directory / "attempt-comparison.json").exists()
    after, _, _ = _c32_recovery_directory(unknown)
    assert after["id"] == before["id"]
    assert _c32_pr_entry_snapshot(unknown, before["id"]) == counts

    # Native VERIFY check crash/restart in fixture-free and fixture-aware modes.
    for mode, fixture in (("free", False), ("fixture", True)):
        case = tmp_path / f"verify-{mode}"
        make_repo(case, name="trusted")
        action = "verify_fixture" if fixture else "verify_free"
        saved_pid: int | None = None
        saved_process: dict | None = None
        try:
            result = _c32_child(case, action, fixture=fixture)
            assert result.returncode == 73, (
                mode, result.stdout[-1000:], result.stderr[-2000:],
            )
            witness = json.loads(
                (case / "verify-check-witness.json").read_text(encoding="utf-8"),
            )
            attempt, journal, directory = _c32_recovery_directory(case)
            attempt_id = attempt["id"]
            assert attempt["stage"] == "VERIFY" and attempt["status"] == "RUNNING"
            assert journal["id"] == attempt_id and journal["stage"] == "VERIFY"
            counts = _c32_pr_entry_snapshot(case, attempt_id)
            _counter, entry_counts, admissions = counts
            plan_admissions = [
                item for item in admissions
                if isinstance(item, dict) and item.get("stage") == "PLAN"
                and item.get("step") == "plan"
            ]
            code_admissions = [
                item for item in admissions
                if isinstance(item, dict) and item.get("stage") == "CODE"
                and item.get("step") == "code"
            ]
            assert plan_admissions and entry_counts.get("plan", 0) >= 1
            assert code_admissions and entry_counts.get("code", 0) >= 1
            assert all(
                item.get("attempt_id") != attempt_id
                for item in admissions if isinstance(item, dict)
            )
            assert not any(
                item.get("stage") == "VERIFY"
                for item in admissions if isinstance(item, dict)
            )
            assert witness["attempt_id"] == attempt_id
            assert witness["check_index"] == 0
            assert type(witness["pid"]) is int and witness["pid"] > 0
            saved_process = attempt.get("process")
            assert isinstance(saved_process, dict)
            saved_pid = saved_process["pid"]
            assert saved_pid in witness["ancestors"]
            if fixture:
                assert saved_pid != witness["pid"]
            assert process_status(saved_process) == "ACTIVE"
            identity = attempt_observation.identity_from_marker(
                case / "state", attempt["attempt_observation"],
                pr_id="P1", stage="VERIFY", attempt_id=attempt_id,
            )
            check_identity = attempt_observation.check_identity(identity, 0)
            baseline_path = directory / "check-0-baseline.json"
            baseline_bytes = baseline_path.read_bytes()
            baseline, baseline_pin = attempt_observation.read_snapshot(
                case / "state", check_identity, "check-0-baseline.json",
                expected_phases={attempt_observation.PHASE_BASELINE},
            )
            worktree = case / "state" / "worktrees" / "P1"
            artifact_folder = (
                case / "state" / "artifacts" / "P1" / f"verify-{attempt_id}"
            )
            check_dir = check_artifacts.path_for(artifact_folder / "check-0")
            expected_targets = [
                {"kind": "WORKTREE", "path": str(worktree)},
                {"kind": "CHECK_DIR", "path": str(check_dir)},
            ]
            assert attempt_observation.snapshot_targets_match(
                baseline, expected_targets,
            )
            manifest_path = artifact_folder / "checks.json"
            manifest_bytes = None
            if fixture:
                manifest_bytes = manifest_path.read_bytes()
                manifest = json.loads(manifest_bytes)
                assert manifest["worktree"] == str(worktree)
                entry = manifest["observation"]["checks"]["0"]
                assert manifest["observation"]["attempt_id"] == attempt_id
                assert attempt_observation._bind_manifest_observation(
                    manifest_path, manifest, expected_identity=identity,
                ) is not None
                assert entry["baseline"] == baseline_pin
                assert entry["final"] is None
                assert entry["launched"] is True
                assert entry["launch_state"] == "LAUNCHED"
            else:
                entry = attempt["attempt_observation"]["checks"]["0"]
                assert entry["baseline"] == baseline_pin
                assert entry["final"] is None
                assert entry["launched"] is True
                assert entry["launch_state"] == "LAUNCHED"
            pending_paths = (
                artifact_folder / "check-0.json",
                artifact_folder / "result.json",
                artifact_folder / "check-0.stdout",
                artifact_folder / "check-0.stderr",
            )
            pending_bytes = {
                path: path.read_bytes() for path in pending_paths
                if path.exists()
            }
            assert not (artifact_folder / "check-0.json").exists()
            assert not (artifact_folder / "result.json").exists()

            # Locked restart while the real saved process is active refuses without
            # publishing any check final or comparison.
            recover_active = _c32_child(case, "recover", fixture=fixture)
            assert recover_active.returncode != 0
            refusal = (
                "FIXTURE_WORKLOAD_ACTIVE" if fixture
                else "RECOVERY_PREVIOUS_PROCESS_ACTIVE"
            )
            assert refusal in recover_active.stderr, (
                mode, recover_active.stderr[-2000:],
            )
            for name in (
                "check-0-final.json", "check-0-recovery-final.json",
                "check-0-comparison.json",
            ):
                assert not (directory / name).exists()
            active_attempt, active_journal, _ = _c32_recovery_directory(case)
            assert active_attempt["id"] == attempt_id
            assert active_journal["id"] == attempt_id
            assert _c32_pr_entry_snapshot(case, attempt_id) == counts
            assert baseline_path.read_bytes() == baseline_bytes
            if manifest_bytes is not None:
                assert manifest_path.read_bytes() == manifest_bytes
            for path, data in pending_bytes.items():
                assert path.read_bytes() == data

            # Kill only the disposable saved process group and wait for quiescence.
            _c32_kill_pid_group(saved_pid)
            deadline = time.monotonic() + 10
            while process_status(saved_process) != "EXITED":
                assert time.monotonic() < deadline
                time.sleep(0.05)

            scan_log = case / f"scan-{mode}.log"
            event_log = case / f"event-{mode}.log"
            recovery_environment = {
                "CG_OBSERVATION_SCAN_LOG": str(scan_log),
                "CG_OBSERVATION_EVENT_LOG": str(event_log),
            }
            recover = _c32_child(
                case, "recover", fixture=fixture,
                environment_extra=recovery_environment,
            )
            if fixture:
                assert recover.returncode != 0
                assert "RECOVERY_VERIFY_RESULT_UNPROVEN" in recover.stderr, (
                    mode, recover.stderr[-2000:],
                )
            else:
                assert recover.returncode == 0, (mode, recover.stderr[-2000:])
            after, after_journal, _ = _c32_recovery_directory(case)
            assert after["id"] == attempt_id
            assert after_journal["id"] == attempt_id
            assert _c32_pr_entry_snapshot(case, attempt_id) == counts
            assert baseline_path.read_bytes() == baseline_bytes
            if manifest_bytes is not None:
                assert manifest_path.read_bytes() == manifest_bytes
            for path, data in pending_bytes.items():
                assert path.read_bytes() == data
            assert not (artifact_folder / "check-0.json").exists()
            assert not (artifact_folder / "result.json").exists()
            final_path = directory / "check-0-recovery-final.json"
            comparison_path = directory / "check-0-comparison.json"
            assert final_path.is_file() and comparison_path.is_file()
            final_snapshot, final_pin = attempt_observation.read_snapshot(
                case / "state", check_identity, "check-0-recovery-final.json",
                expected_phases={attempt_observation.PHASE_RECOVERY_FINAL},
            )
            assert final_snapshot["linux"]["targets"] == baseline["linux"]["targets"]
            assert attempt_observation.snapshot_targets_match(
                final_snapshot, expected_targets,
            )
            attempt_observation.read_comparison(
                case / "state", check_identity, "check-0-comparison.json",
                baseline, baseline_pin, final_snapshot, final_pin,
            )
            scan_lines = (
                scan_log.read_text(encoding="utf-8").splitlines()
                if scan_log.exists() else []
            )
            assert all(line.startswith("SCAN:") for line in scan_lines), (
                mode, scan_lines,
            )
            assert "SCAN:WORKTREE,CHECK_DIR" in scan_lines, (mode, scan_lines)
            if fixture:
                events = event_log.read_text(encoding="utf-8").splitlines()
                assert "CLEANUP" in events
                cleanup_index = events.index("CLEANUP")
                check_capture = "CAPTURE:check-0-recovery-final.json"
                assert events.count(check_capture) == 1, (mode, events)
                assert cleanup_index < events.index(check_capture), (mode, events)
                operation = FixtureStore(case / "state").read_operation(attempt_id)
                assert operation is not None
                assert operation["phase"] == FixturePhase.CLEANED.value
            final_bytes = final_path.read_bytes()
            comparison_bytes = comparison_path.read_bytes()
            scan_before_second = (
                scan_log.read_text(encoding="utf-8").count("SCAN")
                if scan_log.exists() else 0
            )
            event_before_second = (
                event_log.read_text(encoding="utf-8")
                if event_log.exists() else ""
            )

            second = _c32_child(
                case, "recover", fixture=fixture,
                environment_extra=recovery_environment,
            )
            if fixture:
                assert second.returncode != 0
            else:
                assert second.returncode == 0, second.stderr[-2000:]
            assert _c32_pr_entry_snapshot(case, attempt_id) == counts
            assert final_path.read_bytes() == final_bytes
            assert comparison_path.read_bytes() == comparison_bytes
            scan_after_second = (
                scan_log.read_text(encoding="utf-8").count("SCAN")
                if scan_log.exists() else 0
            )
            assert scan_after_second == scan_before_second
            event_after_second = (
                event_log.read_text(encoding="utf-8")
                if event_log.exists() else ""
            )
            assert event_after_second == event_before_second
            assert baseline_path.read_bytes() == baseline_bytes
            if manifest_bytes is not None:
                assert manifest_path.read_bytes() == manifest_bytes
        finally:
            if saved_pid is None or saved_process is None:
                try:
                    state = json.loads(
                        (case / "state" / "state.json").read_text(encoding="utf-8"),
                    )
                    process = state["prs"]["P1"]["execution"].get("process")
                except (OSError, ValueError, KeyError, TypeError):
                    process = None
                if isinstance(process, dict) and type(process.get("pid")) is int:
                    saved_process = process
                    saved_pid = process["pid"]
            if saved_pid is not None and saved_process is not None:
                try:
                    status = process_status(saved_process)
                except Exception:
                    status = "UNKNOWN"
                if status != "EXITED":
                    _c32_kill_pid_group(saved_pid)
                    deadline = time.monotonic() + 10
                    while process_status(saved_process) != "EXITED":
                        if time.monotonic() >= deadline:
                            break
                        time.sleep(0.05)

    # Fixture-aware corrupt manifest after a real check witness and durable
    # LAUNCHED/baseline evidence: after bounded quiescence and fixture cleanup,
    # full locked restart records check INCOMPLETE without a check final or
    # comparison and preserves the disposable manifest and baseline bytes.
    corrupt_case = tmp_path / "verify-fixture-corrupt-manifest"
    make_repo(corrupt_case, name="trusted")
    saved_pid = None
    saved_process = None
    try:
        result = _c32_child(corrupt_case, "verify_fixture", fixture=True)
        assert result.returncode == 73, (
            result.stdout[-1000:], result.stderr[-2000:],
        )
        witness = json.loads(
            (corrupt_case / "verify-check-witness.json").read_text(encoding="utf-8"),
        )
        attempt, journal, directory = _c32_recovery_directory(corrupt_case)
        attempt_id = attempt["id"]
        assert attempt["stage"] == "VERIFY" and attempt["status"] == "RUNNING"
        assert journal["id"] == attempt_id and journal["stage"] == "VERIFY"
        counts = _c32_pr_entry_snapshot(corrupt_case, attempt_id)
        _counter, entry_counts, admissions = counts
        plan_admissions = [
            item for item in admissions
            if isinstance(item, dict) and item.get("stage") == "PLAN"
            and item.get("step") == "plan"
        ]
        code_admissions = [
            item for item in admissions
            if isinstance(item, dict) and item.get("stage") == "CODE"
            and item.get("step") == "code"
        ]
        assert plan_admissions and entry_counts.get("plan", 0) >= 1
        assert code_admissions and entry_counts.get("code", 0) >= 1
        assert admissions
        assert all(
            item.get("attempt_id") != attempt_id
            for item in admissions if isinstance(item, dict)
        )
        assert not any(
            item.get("stage") == "VERIFY"
            for item in admissions if isinstance(item, dict)
        )
        assert witness["attempt_id"] == attempt_id
        assert witness["check_index"] == 0
        saved_process = attempt.get("process")
        assert isinstance(saved_process, dict)
        saved_pid = saved_process["pid"]
        assert saved_pid in witness["ancestors"]
        assert saved_pid != witness["pid"]
        assert process_status(saved_process) == "ACTIVE"
        identity = attempt_observation.identity_from_marker(
            corrupt_case / "state", attempt["attempt_observation"],
            pr_id="P1", stage="VERIFY", attempt_id=attempt_id,
        )
        check_identity = attempt_observation.check_identity(identity, 0)
        baseline_path = directory / "check-0-baseline.json"
        baseline_bytes = baseline_path.read_bytes()
        _baseline, baseline_pin = attempt_observation.read_snapshot(
            corrupt_case / "state", check_identity, "check-0-baseline.json",
            expected_phases={attempt_observation.PHASE_BASELINE},
        )
        artifact_folder = (
            corrupt_case / "state" / "artifacts" / "P1" / f"verify-{attempt_id}"
        )
        manifest_path = artifact_folder / "checks.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        entry = manifest["observation"]["checks"]["0"]
        assert entry["baseline"] == baseline_pin
        assert entry["launched"] is True
        assert entry["launch_state"] == "LAUNCHED"
        _c32_kill_pid_group(saved_pid)
        deadline = time.monotonic() + 10
        while process_status(saved_process) != "EXITED":
            assert time.monotonic() < deadline
            time.sleep(0.05)
        corrupt_bytes = b"{corrupt-manifest\n"
        manifest_path.write_bytes(corrupt_bytes)
        manifest_path.chmod(0o600)
        worktree = corrupt_case / "state" / "worktrees" / "P1"
        assert manifest["worktree"] == str(worktree)
        metadata_path = artifact_folder / "check-0.json"
        result_path = artifact_folder / "result.json"
        metadata_before = (
            metadata_path.read_bytes() if metadata_path.exists() else None
        )
        result_before = (
            result_path.read_bytes() if result_path.exists() else None
        )
        attempt_baseline_path = directory / "attempt-baseline.json"
        attempt_baseline_bytes = attempt_baseline_path.read_bytes()
        attempt_baseline, attempt_baseline_pin = attempt_observation.read_snapshot(
            corrupt_case / "state", identity, "attempt-baseline.json",
            expected_phases={attempt_observation.PHASE_BASELINE},
        )
        expected_attempt_targets = [{"kind": "WORKTREE", "path": str(worktree)}]
        assert attempt_observation.snapshot_targets_match(
            attempt_baseline, expected_attempt_targets,
        )
        state_path = corrupt_case / "state" / "state.json"
        journal_path = (
            corrupt_case / "state" / "attempts" / "P1" / f"{attempt_id}.json"
        )
        scan_log = corrupt_case / "scan-corrupt.log"
        event_log = corrupt_case / "event-corrupt.log"
        recovery_environment = {
            "CG_OBSERVATION_SCAN_LOG": str(scan_log),
            "CG_OBSERVATION_EVENT_LOG": str(event_log),
        }
        recover = _c32_child(
            corrupt_case, "recover", fixture=True,
            environment_extra=recovery_environment,
        )
        assert recover.returncode != 0, recover.stderr[-2000:]
        events = event_log.read_text(encoding="utf-8").splitlines()
        assert "CLEANUP" in events
        cleanup_index = events.index("CLEANUP")
        attempt_capture = "CAPTURE:attempt-recovery-final.json"
        check_capture = "CAPTURE:check-0-recovery-final.json"
        assert events.count(attempt_capture) == 1, events
        assert cleanup_index < events.index(attempt_capture), events
        assert check_capture not in events, events
        assert not any(
            line.startswith("CAPTURE:check-") and line.endswith("-recovery-final.json")
            for line in events
        ), events
        scan_lines = (
            scan_log.read_text(encoding="utf-8").splitlines()
            if scan_log.exists() else []
        )
        assert scan_lines == ["SCAN:WORKTREE"], scan_lines
        after, after_journal, _ = _c32_recovery_directory(corrupt_case)
        assert after["id"] == attempt_id
        assert after_journal["id"] == attempt_id
        assert after["attempt_observation"] == attempt["attempt_observation"]
        assert after_journal["attempt_observation"] == (
            attempt["attempt_observation"]
        )
        after_counts = _c32_pr_entry_snapshot(corrupt_case, attempt_id)
        assert after_counts == counts
        assert after_counts[2] == admissions
        state_after_first = state_path.read_bytes()
        journal_after_first = journal_path.read_bytes()
        assert attempt_baseline_path.read_bytes() == attempt_baseline_bytes
        attempt_final_path = directory / "attempt-recovery-final.json"
        attempt_comparison_path = directory / "attempt-comparison.json"
        assert attempt_final_path.is_file()
        assert attempt_comparison_path.is_file()
        attempt_final, attempt_final_pin = attempt_observation.read_snapshot(
            corrupt_case / "state", identity, "attempt-recovery-final.json",
            expected_phases={attempt_observation.PHASE_RECOVERY_FINAL},
        )
        assert attempt_observation.snapshot_targets_match(
            attempt_final, expected_attempt_targets,
        )
        assert attempt_final["linux"]["targets"] == (
            attempt_baseline["linux"]["targets"]
        )
        attempt_observation.read_comparison(
            corrupt_case / "state", identity, "attempt-comparison.json",
            attempt_baseline, attempt_baseline_pin,
            attempt_final, attempt_final_pin,
        )
        assert baseline_path.read_bytes() == baseline_bytes
        assert manifest_path.read_bytes() == corrupt_bytes
        if metadata_before is None:
            assert not metadata_path.exists()
        else:
            assert metadata_path.read_bytes() == metadata_before
        if result_before is None:
            assert not result_path.exists()
        else:
            assert result_path.read_bytes() == result_before
        assert not (directory / "check-0-final.json").exists()
        assert not (directory / "check-0-recovery-final.json").exists()
        assert not (directory / "check-0-comparison.json").exists()
        incomplete = attempt_observation.read_incomplete(
            corrupt_case / "state", check_identity, "check-0-final.json",
        )
        assert incomplete is not None
        assert incomplete["reason_code"] == "EVIDENCE_INVALID"
        incomplete_path = directory / "check-0-final-incomplete.json"
        incomplete_bytes = incomplete_path.read_bytes()
        operation = FixtureStore(corrupt_case / "state").read_operation(attempt_id)
        assert operation is not None
        assert operation["phase"] == FixturePhase.CLEANED.value
        attempt_final_bytes = attempt_final_path.read_bytes()
        attempt_comparison_bytes = attempt_comparison_path.read_bytes()
        scan_before_second = (
            scan_log.read_text(encoding="utf-8") if scan_log.exists() else ""
        )
        event_before_second = (
            event_log.read_text(encoding="utf-8") if event_log.exists() else ""
        )
        second = _c32_child(
            corrupt_case, "recover", fixture=True,
            environment_extra=recovery_environment,
        )
        assert second.returncode != 0, second.stderr[-2000:]
        assert incomplete_path.read_bytes() == incomplete_bytes
        assert attempt_final_path.read_bytes() == attempt_final_bytes
        assert attempt_comparison_path.read_bytes() == attempt_comparison_bytes
        assert manifest_path.read_bytes() == corrupt_bytes
        assert baseline_path.read_bytes() == baseline_bytes
        assert attempt_baseline_path.read_bytes() == attempt_baseline_bytes
        assert state_path.read_bytes() == state_after_first
        assert journal_path.read_bytes() == journal_after_first
        assert (
            scan_log.read_text(encoding="utf-8") if scan_log.exists() else ""
        ) == scan_before_second
        assert (
            event_log.read_text(encoding="utf-8") if event_log.exists() else ""
        ) == event_before_second
        if metadata_before is None:
            assert not metadata_path.exists()
        else:
            assert metadata_path.read_bytes() == metadata_before
        if result_before is None:
            assert not result_path.exists()
        else:
            assert result_path.read_bytes() == result_before
        after_second, after_second_journal, _ = _c32_recovery_directory(
            corrupt_case,
        )
        assert after_second["id"] == attempt_id
        assert after_second_journal["id"] == attempt_id
        after_second_counts = _c32_pr_entry_snapshot(corrupt_case, attempt_id)
        assert after_second_counts == counts
        assert after_second_counts[2] == admissions
        assert not (directory / "check-0-final.json").exists()
        assert not (directory / "check-0-recovery-final.json").exists()
        assert not (directory / "check-0-comparison.json").exists()
    finally:
        if saved_pid is None or saved_process is None:
            try:
                state = json.loads(
                    (corrupt_case / "state" / "state.json").read_text(encoding="utf-8"),
                )
                process = state["prs"]["P1"]["execution"].get("process")
            except (OSError, ValueError, KeyError, TypeError):
                process = None
            if isinstance(process, dict) and type(process.get("pid")) is int:
                saved_process = process
                saved_pid = process["pid"]
        if saved_pid is not None and saved_process is not None:
            try:
                status = process_status(saved_process)
            except Exception:
                status = "UNKNOWN"
            if status != "EXITED":
                _c32_kill_pid_group(saved_pid)
                deadline = time.monotonic() + 10
                while process_status(saved_process) != "EXITED":
                    if time.monotonic() >= deadline:
                        break
                    time.sleep(0.05)


def test_c33_capture_evidence_refusals(tmp_path, monkeypatch):
    from codegrinder import attempt_observation
    from codegrinder.recovery import process_identity
    from test_fixture_coding import RecordingCoder, _spec

    assert_runtime()
    _patch_scope(monkeypatch)
    case = tmp_path / "c33"
    case.mkdir()
    repo = make_repo(case)
    orchestrator = _orchestrator(
        case, repo, _spec(), None, RecordingCoder(), checks=["true"], fixtures=False,
    )
    monkeypatch.setattr(orchestrator, "wt", lambda pid: repo.root)
    orchestrator.transition("P1", "CODE", "test")
    orchestrator._begin_attempt("P1", "CODE")
    orchestrator._capture_baseline("P1", repo.root)
    orchestrator._capture_attempt_observation_baseline("P1", repo.root)
    orchestrator._capture_attempt_observation_final("P1", repo.root)
    orchestrator._finish_attempt("P1", "FAILED", "TEST_OBSERVATION_FAILURE")
    record = orchestrator.entry("P1")["execution"]
    attempt_id = record["id"]
    identity = _c_observation_identity(orchestrator)
    directory = (
        case / "state" / "attempt-observations" / "P1" / attempt_id
    )
    baseline_path = directory / "attempt-baseline.json"
    final_path = directory / "attempt-final.json"
    comparison_path = directory / "attempt-comparison.json"
    baseline_bytes = baseline_path.read_bytes()
    final_bytes = final_path.read_bytes()
    comparison_bytes = comparison_path.read_bytes()
    state_file = case / "state" / "state.json"
    state_before = state_file.read_bytes()
    journal_path = orchestrator._attempt_path("P1", attempt_id)
    journal_before = journal_path.read_bytes()

    def reconcile_full():
        with engine.single_runner(case / "state"):
            with pytest.raises(
                engine.StopWorkflow,
                match="RECOVERY_FAILED_ATTEMPT_REQUIRES_RECONCILIATION",
            ):
                RecoveryCoordinator(orchestrator).reconcile()

    # Missing baseline -> fixed INCOMPLETE and no comparison scan.
    baseline_path.rename(directory / "baseline.displaced")
    comparison_path.unlink()
    reconcile_full()
    assert (directory / "attempt-baseline-incomplete.json").is_file()
    assert not comparison_path.exists()
    assert state_file.read_bytes() == state_before
    assert journal_path.read_bytes() == journal_before
    (directory / "baseline.displaced").rename(baseline_path)

    # Foreign identity evidence is refused without replacing prior bytes.
    comparison_path.write_bytes(comparison_bytes)
    comparison_path.chmod(0o600)
    foreign_final = json.loads(final_bytes)
    foreign_final["attempt_id"] = "P1-99999999"
    final_path.write_text(
        json.dumps(foreign_final, sort_keys=True) + "\n", encoding="utf-8",
    )
    final_path.chmod(0o600)
    reconcile_full()
    assert (directory / "attempt-final-incomplete.json").is_file()
    assert comparison_path.read_bytes() == comparison_bytes
    assert state_file.read_bytes() == state_before
    assert journal_path.read_bytes() == journal_before
    (directory / "attempt-final-incomplete.json").unlink()

    # Corrupt/stale evidence is refused without replacing prior bytes.
    final_path.write_bytes(baseline_bytes)
    final_path.chmod(0o600)
    reconcile_full()
    assert (directory / "attempt-final-incomplete.json").is_file()
    assert comparison_path.read_bytes() == comparison_bytes
    assert state_file.read_bytes() == state_before
    assert journal_path.read_bytes() == journal_before
    # Restore intact control: full reconcile revalidates the published pair.
    final_path.unlink()
    final_path.write_bytes(final_bytes)
    final_path.chmod(0o600)
    reconcile_full()
    baseline, bpin = attempt_observation.read_snapshot(
        case / "state", identity, "attempt-baseline.json",
    )
    final, fpin = attempt_observation.read_snapshot(
        case / "state", identity, "attempt-final.json",
    )
    attempt_observation.read_comparison(
        case / "state", identity, "attempt-comparison.json",
        baseline, bpin, final, fpin,
    )
    assert comparison_path.read_bytes() == comparison_bytes
    assert state_file.read_bytes() == state_before
    assert journal_path.read_bytes() == journal_before

    # Unrelated pre-existing control and absent Podman runtime are observations
    # only: no ownership, no cleanup and no clean runtime assertion.
    control = subprocess.Popen(["sleep", "30"], start_new_session=True)
    try:
        control_identity = process_identity(control.pid)
        control_case = tmp_path / "c33-control"
        control_case.mkdir()
        control_repo = make_repo(control_case)
        control_orchestrator = _orchestrator(
            control_case, control_repo, _spec(), None, RecordingCoder(),
            checks=["true"], fixtures=False,
        )
        monkeypatch.setattr(
            control_orchestrator, "wt", lambda pid: control_repo.root,
        )
        control_orchestrator.transition("P1", "CODE", "test")
        control_orchestrator._begin_attempt("P1", "CODE")
        control_orchestrator._capture_baseline("P1", control_repo.root)
        control_orchestrator._capture_attempt_observation_baseline(
            "P1", control_repo.root,
        )
        control_orchestrator._capture_attempt_observation_final(
            "P1", control_repo.root,
        )
        control_orchestrator._finish_attempt(
            "P1", "FAILED", "TEST_OBSERVATION_FAILURE",
        )
        control_record = control_orchestrator.entry("P1")["execution"]
        control_dir = (
            control_case / "state" / "attempt-observations" / "P1" /
            control_record["id"]
        )
        control_state_file = control_case / "state" / "state.json"
        control_state_before = control_state_file.read_bytes()
        control_journal = control_orchestrator._attempt_path(
            "P1", control_record["id"],
        )
        control_journal_before = control_journal.read_bytes()
        with engine.single_runner(control_case / "state"):
            with pytest.raises(
                engine.StopWorkflow,
                match="RECOVERY_FAILED_ATTEMPT_REQUIRES_RECONCILIATION",
            ):
                RecoveryCoordinator(control_orchestrator).reconcile()
        control_identity_obs = _c_observation_identity(control_orchestrator)
        baseline, bpin = attempt_observation.read_snapshot(
            control_case / "state", control_identity_obs, "attempt-baseline.json",
        )
        final, fpin = attempt_observation.read_snapshot(
            control_case / "state", control_identity_obs, "attempt-final.json",
        )
        comparison, _ = attempt_observation.read_comparison(
            control_case / "state", control_identity_obs,
            "attempt-comparison.json", baseline, bpin, final, fpin,
        )
        assert comparison["podman_comparison"]["coverage"] in (
            "NOT_APPLICABLE", "PARTIAL", "COMPLETE", "UNAVAILABLE",
        )
        assert process_status(control_identity) == "ACTIVE"
        assert all(
            "ownership" not in path.name and "cleanup" not in path.name
            for path in control_dir.iterdir()
        )
        assert control_state_file.read_bytes() == control_state_before
        assert control_journal.read_bytes() == control_journal_before
        state_after = json.loads(state_file.read_text(encoding="utf-8"))
        execution_after = state_after["prs"]["P1"]["execution"]
        assert "fixture_operation" not in execution_after
        assert json.loads(journal_before)["id"] == attempt_id
    finally:
        try:
            os.killpg(control.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        control.wait(timeout=10)
