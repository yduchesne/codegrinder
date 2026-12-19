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

from codegrinder import cli, engine, fixture_lifecycle, fixture_podman
from codegrinder.adapters.codex_coding import CodexCodingAdapter
from codegrinder.adapters.pi import PiAdapter, validate_pi_events
from codegrinder.coding_reports import CodingReportError, verified_report
from codegrinder.coding_settings import BackoffSettings, CodingSettings
from codegrinder.fixture_coding import FixtureRuntime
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
from fixture_podman_support import make_repo, spec_for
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
)


_WORKFLOW_CHILD_EXIT_ATTRIBUTE = "workflow_child_exit_code"
_CHILD_DIAGNOSTIC_PATH_ATTRIBUTE = "child_diagnostic_path"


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


def _assert_owned_bucket_binding(
    record: dict,
    observed_bucket: str,
    *,
    prior_record: dict | None = None,
) -> None:
    """Check an actual child bucket observation against owned identity."""
    assert record["provider"] == "podman-compose"
    assert record["namespace"] is None
    instance_id = record["instance_id"]
    assert isinstance(instance_id, str) and instance_id
    expected_bucket = "cg-" + instance_id
    if observed_bucket != expected_bucket:
        raise AssertionError(
            "owned bucket mismatch: "
            f"observed={observed_bucket!r} expected={expected_bucket!r}"
        )
    if prior_record is not None:
        assert prior_record["provider"] == "podman-compose"
        assert prior_record["namespace"] is None
        prior_instance_id = prior_record["instance_id"]
        assert isinstance(prior_instance_id, str) and prior_instance_id
        assert prior_instance_id != instance_id
        assert "cg-" + prior_instance_id != expected_bucket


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


def _workflow_launch_observation(
    case: Path, marker: Path, *, expected_attempt_id: str | None = None,
    expected_pr_id: str = "P1", expected_stage: str = "VERIFY",
) -> tuple[tuple[str, dict, dict, dict] | None, str]:
    """Return one validated post-launch observation or its rejection reason.

    The one-shot marker, workflow state, exact attempt/operation association,
    durable process identity and liveness are all independent requirements.
    """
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
    state_file = case / "state" / "state.json"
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
        operation = FixtureStore(case / "state").read_operation(attempt_id)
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


def _wait_workflow_launch_and_marker(
    case: Path, marker: Path, child: subprocess.Popen[str],
    timeout: float = 180.0, *, expected_attempt_id: str | None = None,
    diagnostic_path: Path | None = None,
) -> tuple[str, dict, dict, dict]:
    deadline = time.monotonic() + timeout
    last_reason = "marker-missing"
    while True:
        if child.poll() is not None:
            child.communicate()
            code = child.returncode
            error = AssertionError(
                "workflow child exited before launch marker "
                f"(observation={last_reason}): {code}"
            )
            if type(code) is int and -255 <= code <= 255:
                setattr(error, _WORKFLOW_CHILD_EXIT_ATTRIBUTE, code)
            path = diagnostic_path
            if path is None:
                candidate = getattr(child, "child_diagnostic_path", None)
                if isinstance(candidate, Path):
                    path = candidate
            if isinstance(path, Path):
                setattr(error, _CHILD_DIAGNOSTIC_PATH_ATTRIBUTE, str(path))
            raise error
        observation, reason = _workflow_launch_observation(
            case, marker, expected_attempt_id=expected_attempt_id,
        )
        if observation is not None:
            return observation
        last_reason = reason
        if reason not in _WORKFLOW_LAUNCH_WAIT_REASONS:
            raise AssertionError(f"workflow launch boundary rejected: {reason}")
        if time.monotonic() >= deadline:
            raise AssertionError(
                "timed out waiting for workflow launch and check marker: "
                f"{last_reason}"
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
    expected_pr_id: str = "P1",
) -> tuple[str | None, dict | None]:
    """Read only the pinned workflow attempt and operation without effects."""
    state_dir = case / "state"
    state_file = state_dir / "state.json"
    store = FixtureStore(state_dir)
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


def _cleanup_workflow_after_case(
    case: Path, child: subprocess.Popen[str] | None, *,
    expected_attempt_id: str | None = None, recover=None,
    quiesce_timeout: float = 10.0,
) -> None:
    """Stop the test child and recover only its pinned, proven-owned fixtures."""
    if child is not None:
        _terminate_workflow_child(child)
    attempt_id, identity = _workflow_cleanup_target(
        case, expected_attempt_id=expected_attempt_id,
    )
    if attempt_id is None:
        return
    store = FixtureStore(case / "state")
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
            case / "state", operation_id=attempt_id, quiesce=quiesce,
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


def _forget_worktree(repo_root: Path, name: str) -> None:
    wt = repo_root.parent / "state" / "worktrees" / name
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
) -> dict:
    """Independently validate unchanged Pi invocation and persisted JSON completion."""
    def fail(message: str) -> None:
        error = AssertionError(message)
        error.code = "FIXTURE_PROCESS_IDENTITY_INVALID"
        error.process_form = "PI_NODE_HIDDEN_SCRIPT"
        raise error

    if type(adapter) is not PiAdapter:
        fail("installed Pi adapter type mismatch")
    session_dir = case / "state" / "pi-sessions" / "P1"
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
            helper_argv_match = args == [
                self._interpreter, self._helper_script, self._nonce,
            ]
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
    return {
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
                if start["matched"]:
                    terminals[item_id] = (kind, item)
        if set(starts) != completed:
            raise _NativeStreamProblem("FIXTURE_NATIVE_EVIDENCE_INCOMPLETE")
    except _NativeStreamProblem:
        return NativeHelperEvidence(
            False, "UNKNOWN", "UNKNOWN", None, None, None,
            "FIXTURE_NATIVE_EVIDENCE_INCOMPLETE",
        )
    if len(matched_ids) == 0:
        return NativeHelperEvidence(True, "ZERO", "UNKNOWN", None, None, None, None)
    if len(matched_ids) > 1:
        return NativeHelperEvidence(
            True, "MULTIPLE", "UNKNOWN", None, None, None,
            "FIXTURE_NATIVE_EVIDENCE_AMBIGUOUS",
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
        )
    if len(matched_ids) == 0:
        return NativeHelperEvidence(True, "ZERO", "UNKNOWN", None, None, None, None)
    if len(matched_ids) > 1:
        return NativeHelperEvidence(
            True, "MULTIPLE", "UNKNOWN", None, None, None,
            "FIXTURE_NATIVE_EVIDENCE_AMBIGUOUS",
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
        )
    path_value = getattr(code_result, "stdout_path", "")
    if not isinstance(path_value, str) or not path_value:
        return NativeHelperEvidence(
            False, "UNKNOWN", "UNKNOWN", None, None, None,
            "FIXTURE_NATIVE_EVIDENCE_INCOMPLETE",
        )
    try:
        events, text = _read_native_stream(Path(path_value))
    except _NativeStreamProblem as exc:
        return NativeHelperEvidence(
            False, "UNKNOWN", "UNKNOWN", None, None, None, exc.code,
        )
    if adapter_kind == "codex":
        if not _codex_stream_is_complete(events):
            return NativeHelperEvidence(
                False, "UNKNOWN", "UNKNOWN", None, None, None,
                "FIXTURE_NATIVE_EVIDENCE_INCOMPLETE",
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


def _native_agent_prompt(helper_path: Path, nonce: str) -> tuple[str, str]:
    source = f'QUALIFIED = "{nonce}"\n'
    command = _native_helper_command(helper_path, nonce)
    prompt = (
        "Work only in the current repository. Follow these steps in order:\n\n"
        "1. Create only `src/qualified.py` whose bytes are the single line\n\n"
        f"QUALIFIED = \"{nonce}\"\n\n"
        "followed by exactly one newline (LF). Do not create or modify any other "
        "repository file.\n\n"
        "2. After creating that exact file, use the installed agent's shell tool to "
        "run this exact Python helper command exactly once from the repository root:\n\n"
        f"{command}\n\n"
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


def _assert_closed_public_fixture_boundary(
    case: Path,
    repo,
    specs: dict,
    roadmap: Path,
    guide: Path,
    monkeypatch,
) -> None:
    guard_state = case / "public-guard-state"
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
    for method in ("check", "start", "stop", "status"):
        monkeypatch.setattr(
            StandaloneFixtureController, method,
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
    monkeypatch.setattr(cli, "standalone_state_directory", lambda _repo: guard_state)
    for command in (
        ["fixtures", "check", "rustfs"],
        ["fixtures", "start", "rustfs"],
        ["fixtures", "stop", "rustfs"],
        ["fixtures", "status"],
    ):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            assert cli.main(command) == 2
        assert "FIXTURE_EXECUTION_UNAVAILABLE" in err.getvalue()
        assert "grind fixtures list" in err.getvalue()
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
    prompt, expected_source = _native_agent_prompt(helper_path, nonce)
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

    _assert_closed_public_fixture_boundary(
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
