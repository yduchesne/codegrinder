"""Host-only real-service qualification for the fixture-aware VERIFY seam.

These cases run only through ``scripts/qualify-fixtures-e2e.sh``. They use the
real manager, provider, rootless Podman/RustFS and independent SigV4 client.
The ordinary deterministic suite is covered by ``tests/test_fixture_verify.py``.
"""
from __future__ import annotations

import http.client
import json
import os
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

from codegrinder import engine, fixture_podman
from codegrinder.fixture_coding import FixtureRuntime
from codegrinder.fixture_compose import RestrictedComposeCompiler, TrustedBindingAllocator
from codegrinder.fixture_external import ExternalFixtureProvider
from codegrinder.fixture_lifecycle import FixtureManager, FixturePhase, FixtureRegistry, FixtureStore
from codegrinder.fixture_podman import PodmanComposeFixtureProvider, SubprocessPodmanRunner
from codegrinder.recovery import process_status

from fixture_podman_support import make_repo, spec_for
from fixture_runtime_support import (
    FaultRunner,
    HarnessRustFS,
    IndependentS3,
    assert_runtime,
    capture_provider_proofs,
    cleanup_proved,
    external_spec,
    unique_ports,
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
)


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
                    bucket_observation: Path | None = None) -> Path:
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
        "status = client.head_bucket(bucket)",
    ])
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


def _marker_script(path: Path, start: Path, result: Path) -> Path:
    """Real fixture-aware check that proves it started before cleanup fails."""
    path.write_text("\n".join([
        "import os, pathlib",
        f"pathlib.Path({str(start)!r}).write_text('started')",
        "assert os.environ.get('RUSTFS_BUCKET', '').startswith('cg-')",
        f"pathlib.Path({str(result)!r}).write_text('passed')",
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
    assert observed_bucket == expected_bucket, (observed_bucket, expected_bucket)
    if prior_record is not None:
        assert prior_record["provider"] == "podman-compose"
        assert prior_record["namespace"] is None
        prior_instance_id = prior_record["instance_id"]
        assert isinstance(prior_instance_id, str) and prior_instance_id
        assert prior_instance_id != instance_id
        assert "cg-" + prior_instance_id != expected_bucket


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
    cases = [
        ("missing", "def test_present():\n    assert True\n", "test_absent", False),
        ("skip", "import pytest\n\ndef test_skips():\n    pytest.skip('not qualified')\n",
         "test_skips", False),
        ("xfail", "import pytest\n\n@pytest.mark.xfail\ndef test_xfails():\n    assert False\n",
         "test_xfails", False),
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
