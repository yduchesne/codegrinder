"""Deterministic negative controls for the host-only VERIFY case helpers."""
from __future__ import annotations

import copy
import json
import os
import shlex
import shutil
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from codegrinder import engine, fixture_lifecycle, fixture_podman
from codegrinder.adapters.pi import PiAdapter, PiAdapterError
from codegrinder.coding_reports import persist_report, report_path
from codegrinder.fixture_coding import build_fixture_child_environment
from codegrinder.fixture_compose import RestrictedComposeCompiler, TrustedBindingAllocator
from codegrinder.fixture_lifecycle import (
    FixtureManager,
    FixturePhase,
    FixtureRegistry,
    FixtureStore,
)
from codegrinder.fixture_podman import PodmanComposeFixtureProvider
from codegrinder.fixture_provider import FixtureConnection
from codegrinder.fixture_verify import probe_environment_base
from codegrinder.interfaces import CodingResult, CodingTask, FixtureQualificationTask
from codegrinder.recovery import process_identity, process_status

from fixture_native_agent_task import (
    FRAME_PREFIX,
    FRAME_SUFFIX,
    FIXTURE_HELPER_BOOTSTRAP_FAILED,
    FIXTURE_HELPER_EXECUTION_FAILED,
    FIXTURE_QUALIFICATION_FAILED,
    FIXTURE_VALIDATION_FAILED,
    HELPER_FAILURE_IDS,
    MAX_FAILURE_IDS,
    MAX_FRAME_BYTES,
    MAX_RECEIPT_BYTES,
    PI_PACKAGE_NAME,
    RECEIPT_MISSING_CODE,
    S3_TRANSPORT_FAILURE_CODE,
    AgentTaskError,
    HelperFrameError,
    HostWitness,
    _write_receipt_exclusive,
    encode_helper_frame,
    export_names as native_agent_export_names,
    parse_helper_frame,
    read_native_receipt,
    receipt_path as native_agent_receipt_path,
    resolve_installed_pi_witness,
    script_candidate_from_args,
    validate_native_agent_receipt,
)
from fixture_owned_coding_cli import (
    CHILD_RECEIPT_ENV,
    CODING_ORDINAL_ENV,
    CODING_PHASE_ENV,
    FIXTURE_SPECS_ENV,
    PROBE_RECEIPT_ENV,
    write_owned_coding_cli,
)
import fixture_runtime_support
from fixture_podman_support import FakePodman, make_repo, spec_for
import fixture_native_agent_task as native_module
from test_fixture_verify_e2e import (
    NativeHelperEvidence,
    _CodexHostWitnessObserver,
    _install_codex_witness_observer,
    _WorkflowCleanupError,
    _accept_and_persist_native_agent_evidence,
    _assert_native_no_preexisting_receipt,
    _assert_native_verify_pair,
    _assert_one_check_observation,
    _assert_verified_coding_report,
    _assert_owned_bucket_binding,
    _check_native_agent_receipt,
    _cleanup_workflow_after_case,
    _collect_native_helper_evidence,
    _native_agent_prompt,
    _native_helper_command,
    _observed_native_process_form,
    _persist_native_agent_receipt,
    _quiesce_exact_identity,
    _raise_preserving_primary,
    _read_native_agent_receipt,
    _require_native_helper_success,
    _s3_head_script,
    _s3_hold_script,
    _s3_negative_then_pass_script,
    _s3_script,
    _wait_for_worker_marker,
    _validated_process_form,
    _wait_workflow_launch_and_marker,
    _workflow_cleanup_target,
    _workflow_launch_observation,
)


CHECK_ARTIFACT_DIR_ENV = "CODEGRINDER_CHECK_ARTIFACT_DIR"
STALE_ARTIFACT_DIR = "/stale/codegrinder/check-artifacts"


def _owned_specs() -> dict:
    return {
        "rustfs": spec_for("rustfs", export_prefix="RUSTFS_"),
        "edge": spec_for("edge", export_prefix="EDGE_"),
    }


def _fixture_exports(
    prefix: str, endpoint: str, *, bucket: str, access: str, secret: str,
) -> dict[str, str]:
    return {
        prefix + "ENDPOINT": endpoint,
        prefix + "REGION": "us-east-1",
        prefix + "BUCKET": bucket,
        prefix + "ACCESS_KEY": access,
        prefix + "SECRET_KEY": secret,
    }


def _ambient_without_fixture_exports(
    specs: dict, controls: dict[str, str],
) -> dict[str, str]:
    ambient = dict(os.environ)
    for spec in specs.values():
        for name in spec.exports:
            ambient.pop(name, None)
    ambient.update(controls)
    return ambient


def _built_coding_environment(
    specs: dict,
    requirements: list[str],
    connections: list[FixtureConnection],
    controls: dict[str, str],
) -> dict[str, str]:
    ambient = _ambient_without_fixture_exports(specs, controls)
    assert ambient[CHECK_ARTIFACT_DIR_ENV] == STALE_ARTIFACT_DIR
    ambient_snapshot = dict(ambient)
    environment = build_fixture_child_environment(
        requirements, specs, connections, ambient,
    )
    assert ambient == ambient_snapshot
    assert ambient[CHECK_ARTIFACT_DIR_ENV] == STALE_ARTIFACT_DIR
    assert CHECK_ARTIFACT_DIR_ENV not in environment
    for name, value in controls.items():
        assert environment[name] == value
    return environment


def _run(
    path: Path, *, environment: dict[str, str] | None = None,
) -> subprocess.CompletedProcess:
    child_environment = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "PYTHONPATH": str(Path(__file__).resolve().parent),
    }
    if environment:
        child_environment.update(environment)
    return subprocess.run(
        [sys.executable, str(path)], capture_output=True, text=True,
        env=child_environment, timeout=60,
    )


class _BucketResponder:
    """Disposable local HTTP S3/health responder that records request paths."""

    def __init__(self, status: int = 200, delay: float = 0.0) -> None:
        self.requests: list[tuple[str, str]] = []
        self.status = status
        self.delay = delay
        responder = self

        class Handler(BaseHTTPRequestHandler):
            def _record(self) -> None:
                if responder.delay:
                    time.sleep(responder.delay)
                responder.requests.append((self.command, self.path))
                self.send_response(responder.status)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_PUT(self) -> None:
                self._record()

            def do_HEAD(self) -> None:
                self._record()

            def do_GET(self) -> None:
                self._record()

            def log_message(self, format: str, *args: object) -> None:
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def endpoint(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def __enter__(self) -> "_BucketResponder":
        self._thread.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


def test_unexpected_launch_is_detected_before_fixture_inputs_are_read(tmp_path):
    source = tmp_path / "check.py"
    marker = tmp_path / "started"
    result = tmp_path / "result"
    script = _s3_script(source, "FIXTURE_", result=result, start_marker=marker)
    assert script == source
    assert source != marker
    assert not marker.exists()
    assert not result.exists()
    original = source.read_bytes()
    completed = _run(source)
    assert completed.returncode != 0
    assert marker.read_text() == "started"
    assert not result.exists()
    assert source.read_bytes() == original


def test_create_and_head_sources_remain_byte_identical_across_invocations(tmp_path):
    create_source = tmp_path / "create.py"
    create_marker = tmp_path / "create-started"
    create_result = tmp_path / "create-result"
    _s3_script(
        create_source, "FIXTURE_", result=create_result, start_marker=create_marker,
    )
    head_source = tmp_path / "head.py"
    head_marker = tmp_path / "head-started"
    head_result = tmp_path / "head-result"
    _s3_head_script(
        head_source, "FIXTURE_", result=head_result, start_marker=head_marker,
    )
    for source in (create_source, head_source):
        original = source.read_bytes()
        assert _run(source).returncode != 0
        assert source.read_bytes() == original
        assert _run(source).returncode != 0
        assert source.read_bytes() == original
    assert not create_result.exists()
    assert not head_result.exists()


def test_worker_marker_wait_surfaces_a_typed_failure_before_timeout(tmp_path):
    errors: list[BaseException] = []

    def fail() -> None:
        try:
            raise ValueError("worker-typed-sentinel")
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=fail)
    thread.start()
    started = time.monotonic()
    with pytest.raises(ValueError, match="worker-typed-sentinel"):
        _wait_for_worker_marker(tmp_path / "missing", thread, errors, timeout=5)
    assert time.monotonic() - started < 5
    thread.join()


def test_worker_marker_wait_rejects_exit_without_marker_and_accepts_marker(tmp_path):
    thread = threading.Thread(target=lambda: None)
    thread.start()
    thread.join()
    with pytest.raises(AssertionError, match="worker stopped before creating"):
        _wait_for_worker_marker(tmp_path / "missing", thread, [], timeout=5)

    marker = tmp_path / "marker"
    marker.write_text("ready")
    _wait_for_worker_marker(marker, thread, [], timeout=5)


def test_generated_scripts_observe_owned_bucket_and_reject_wrong_binding(tmp_path):
    expected_instance = "a" * 32
    expected_bucket = "cg-" + expected_instance
    record = {
        "provider": "podman-compose",
        "namespace": None,
        "instance_id": expected_instance,
    }
    create_source = tmp_path / "create.py"
    head_source = tmp_path / "head.py"
    create_marker = tmp_path / "create-result"
    head_marker = tmp_path / "head-result"
    create_observation = tmp_path / "create-observed-bucket"
    head_observation = tmp_path / "head-observed-bucket"
    _s3_script(
        create_source, "RUSTFS_", result=create_marker,
        bucket_observation=create_observation,
    )
    _s3_head_script(
        head_source, "RUSTFS_", result=head_marker,
        bucket_observation=head_observation,
    )
    created_source = create_source.read_bytes()
    head_source_bytes = head_source.read_bytes()
    with _BucketResponder() as responder:
        environment = {
            "RUSTFS_ENDPOINT": responder.endpoint,
            "RUSTFS_REGION": "us-east-1",
            "RUSTFS_ACCESS_KEY": "CG" + "1" * 32,
            "RUSTFS_SECRET_KEY": "2" * 64,
            "RUSTFS_BUCKET": expected_bucket,
        }
        create = _run(create_source, environment=environment)
        head = _run(head_source, environment=environment)
        assert create.returncode == 0, create.stderr
        assert head.returncode == 0, head.stderr
        assert responder.requests == [
            ("PUT", "/" + expected_bucket),
            ("HEAD", "/" + expected_bucket),
        ]
        assert create_observation.read_text() == expected_bucket
        assert head_observation.read_text() == expected_bucket
        assert create_marker.read_text() == "200"
        assert head_marker.read_text() == "200"
        _assert_owned_bucket_binding(record, create_observation.read_text())
        _assert_owned_bucket_binding(record, head_observation.read_text())

        wrong_bucket = "cg-" + "b" * 32
        for path in (
            create_marker, head_marker, create_observation, head_observation,
        ):
            path.unlink()
        responder.requests.clear()
        wrong_environment = dict(environment, RUSTFS_BUCKET=wrong_bucket)
        create = _run(create_source, environment=wrong_environment)
        head = _run(head_source, environment=wrong_environment)
        assert create.returncode == 0, create.stderr
        assert head.returncode == 0, head.stderr
        assert responder.requests == [
            ("PUT", "/" + wrong_bucket),
            ("HEAD", "/" + wrong_bucket),
        ]
        assert create_observation.read_text() == wrong_bucket
        assert head_observation.read_text() == wrong_bucket
        assert create_marker.read_text() == "200"
        assert head_marker.read_text() == "200"
        with pytest.raises(AssertionError):
            _assert_owned_bucket_binding(record, create_observation.read_text())
        with pytest.raises(AssertionError):
            _assert_owned_bucket_binding(record, head_observation.read_text())
    assert create_source.read_bytes() == created_source
    assert head_source.read_bytes() == head_source_bytes


def test_two_completed_bucket_observations_reject_swapped_binding(tmp_path):
    records = [
        {
            "provider": "podman-compose",
            "namespace": None,
            "instance_id": character * 32,
        }
        for character in ("a", "b")
    ]
    expected_buckets = ["cg-" + record["instance_id"] for record in records]
    source_one = tmp_path / "create-one.py"
    source_two = tmp_path / "create-two.py"
    result_one = tmp_path / "result-one"
    result_two = tmp_path / "result-two"
    observation_one = tmp_path / "observed-one"
    observation_two = tmp_path / "observed-two"
    _s3_script(
        source_one, "ONE_", result=result_one, bucket_observation=observation_one,
    )
    _s3_script(
        source_two, "TWO_", result=result_two, bucket_observation=observation_two,
    )
    with _BucketResponder() as responder:
        base_environment = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "ONE_ENDPOINT": responder.endpoint,
            "ONE_REGION": "us-east-1",
            "ONE_ACCESS_KEY": "CG" + "1" * 32,
            "ONE_SECRET_KEY": "2" * 64,
            "ONE_BUCKET": expected_buckets[0],
            "TWO_ENDPOINT": responder.endpoint,
            "TWO_REGION": "us-east-1",
            "TWO_ACCESS_KEY": "CG" + "3" * 32,
            "TWO_SECRET_KEY": "4" * 64,
            "TWO_BUCKET": expected_buckets[1],
        }
        one = _run(source_one, environment=base_environment)
        two = _run(source_two, environment=base_environment)
        assert one.returncode == 0, one.stderr
        assert two.returncode == 0, two.stderr
        assert responder.requests == [
            ("PUT", "/" + expected_buckets[0]),
            ("PUT", "/" + expected_buckets[1]),
        ]
    assert result_one.read_text() in ("200", "204")
    assert result_two.read_text() in ("200", "204")
    assert observation_one.read_text() == expected_buckets[0]
    assert observation_two.read_text() == expected_buckets[1]
    for record, observation in zip(records, (
        observation_one.read_text(), observation_two.read_text(),
    )):
        _assert_owned_bucket_binding(record, observation)
    with pytest.raises(AssertionError, match="owned bucket mismatch"):
        _assert_owned_bucket_binding(records[0], observation_two.read_text())
    with pytest.raises(AssertionError, match="owned bucket mismatch"):
        _assert_owned_bucket_binding(records[1], observation_one.read_text())


def test_owned_native_cli_probe_requests_exact_health_url_and_reports_absence(
    tmp_path, monkeypatch,
):
    receipt_dir = tmp_path / "receipts"
    receipt_dir.mkdir(mode=0o700)
    probe_receipt = receipt_dir / "probe.jsonl"
    cli = write_owned_coding_cli(tmp_path / "owned-cli")
    adapter = PiAdapter(
        provider="test-provider", model="test-model", executable=str(cli),
    )
    monkeypatch.setenv(CHECK_ARTIFACT_DIR_ENV, STALE_ARTIFACT_DIR)
    specs = _owned_specs()
    ambient = dict(os.environ)
    ambient.update({
        PROBE_RECEIPT_ENV: str(probe_receipt),
        FIXTURE_SPECS_ENV: json.dumps([
            {"fixture_id": "rustfs", "prefix": "RUSTFS_"},
            {"fixture_id": "edge", "prefix": "EDGE_"},
        ], sort_keys=True),
    })
    for spec in specs.values():
        for name in spec.exports:
            ambient[name] = "stale-fixture-export"
    assert ambient[CHECK_ARTIFACT_DIR_ENV] == STALE_ARTIFACT_DIR
    environment = probe_environment_base(["rustfs", "edge"], specs, ambient)
    assert CHECK_ARTIFACT_DIR_ENV not in environment
    assert environment[PROBE_RECEIPT_ENV] == str(probe_receipt)
    assert environment[FIXTURE_SPECS_ENV] == ambient[FIXTURE_SPECS_ENV]
    assert ambient[CHECK_ARTIFACT_DIR_ENV] == STALE_ARTIFACT_DIR
    with _BucketResponder() as responder:
        task = FixtureQualificationTask(
            worktree=tmp_path,
            state_dir=tmp_path / "state",
            url=responder.endpoint + "/health",
            marker="owned-probe-marker",
            timeout_seconds=20,
            environment=environment,
        )
        adapter.qualify_fixture(task)
        assert responder.requests == [("GET", "/health")]
    records = [
        json.loads(line) for line in probe_receipt.read_text().splitlines()
        if line.strip()
    ]
    assert len(records) == 1
    assert records[0]["phase"] == "probe"
    assert records[0]["status"] == 200
    assert records[0]["request_path"] == "/health"
    assert records[0]["endpoint_identity"] == responder.endpoint
    assert len(records[0]["fixture_exports_absent"]) == 10
    assert all(records[0]["fixture_exports_absent"].values())
    assert all(records[0]["probe_controls_present"].values())
    assert records[0]["artifact_directory_absent"] is True
    assert probe_receipt.stat().st_mode & 0o077 == 0
    receipt_text = probe_receipt.read_text()
    assert STALE_ARTIFACT_DIR not in receipt_text
    assert "stale-fixture-export" not in receipt_text


def test_raw_probe_base_reports_stale_artifact_directory_after_health_request(
    tmp_path, monkeypatch,
):
    stale = "/stale/raw-probe-check-artifacts"
    monkeypatch.setenv(CHECK_ARTIFACT_DIR_ENV, stale)
    receipt_dir = tmp_path / "receipts"
    receipt_dir.mkdir(mode=0o700)
    probe_receipt = receipt_dir / "probe.jsonl"
    cli = write_owned_coding_cli(tmp_path / "owned-cli")
    adapter = PiAdapter(
        provider="test-provider", model="test-model", executable=str(cli),
    )
    ambient = dict(os.environ)
    ambient.update({
        PROBE_RECEIPT_ENV: str(probe_receipt),
        FIXTURE_SPECS_ENV: json.dumps([
            {"fixture_id": "rustfs", "prefix": "RUSTFS_"},
            {"fixture_id": "edge", "prefix": "EDGE_"},
        ], sort_keys=True),
    })
    assert ambient[CHECK_ARTIFACT_DIR_ENV] == stale
    # Deliberately bypass probe_environment_base: this disposable raw base is
    # the negative control proving the receipt observes the leaked variable.
    with _BucketResponder() as responder:
        task = FixtureQualificationTask(
            worktree=tmp_path,
            state_dir=tmp_path / "state",
            url=responder.endpoint + "/health",
            marker="raw-probe-marker",
            timeout_seconds=20,
            environment=ambient,
        )
        adapter.qualify_fixture(task)
        assert responder.requests == [("GET", "/health")]
    records = [
        json.loads(line) for line in probe_receipt.read_text().splitlines()
        if line.strip()
    ]
    assert len(records) == 1
    assert records[0]["phase"] == "probe"
    assert records[0]["status"] == 200
    assert records[0]["request_path"] == "/health"
    assert records[0]["endpoint_identity"] == responder.endpoint
    assert all(records[0]["probe_controls_present"].values())
    assert records[0]["artifact_directory_absent"] is False
    assert stale not in probe_receipt.read_text()


def _owned_coding_fixture(tmp_path: Path, label: str, *, specs: list[dict],
                          exports: dict[str, str], status: int = 200):
    case = tmp_path / label
    worktree = case / "worktree"
    artifacts = case / "artifacts"
    state = case / "state"
    receipts = case / "receipts"
    worktree.mkdir(parents=True)
    receipts.mkdir(mode=0o700)
    return case, worktree, artifacts, state, receipts


def test_owned_native_cli_coding_succeeds_and_rejects_bad_service_or_export(
    tmp_path, monkeypatch,
):
    monkeypatch.setenv(CHECK_ARTIFACT_DIR_ENV, STALE_ARTIFACT_DIR)
    cli = write_owned_coding_cli(tmp_path / "owned-cli")
    adapter = PiAdapter(
        provider="test-provider", model="test-model", executable=str(cli),
    )
    specs = _owned_specs()
    spec_list = [{"fixture_id": "rustfs", "prefix": "RUSTFS_"}]
    two_spec_list = [
        {"fixture_id": "rustfs", "prefix": "RUSTFS_"},
        {"fixture_id": "edge", "prefix": "EDGE_"},
    ]
    bucket = "cg-" + "a" * 32
    edge_bucket = "cg-" + "b" * 32
    access = "CG" + "1" * 32
    secret = "2" * 64
    edge_access = "CG" + "3" * 32
    edge_secret = "4" * 64

    def rustfs_connection(endpoint: str) -> FixtureConnection:
        exports = _fixture_exports(
            "RUSTFS_", endpoint, bucket=bucket, access=access, secret=secret,
        )
        assert set(exports) == set(specs["rustfs"].exports)
        return FixtureConnection(exports)

    def edge_connection(endpoint: str) -> FixtureConnection:
        exports = _fixture_exports(
            "EDGE_", endpoint, bucket=edge_bucket,
            access=edge_access, secret=edge_secret,
        )
        assert set(exports) == set(specs["edge"].exports)
        return FixtureConnection(exports)

    case, worktree, artifacts, state, receipts = _owned_coding_fixture(
        tmp_path, "positive", specs=spec_list, exports={},
    )
    receipt = receipts / "code.json"
    with _BucketResponder() as responder:
        environment = _built_coding_environment(
            specs, ["rustfs"], [rustfs_connection(responder.endpoint)],
            {
                CHILD_RECEIPT_ENV: str(receipt),
                PROBE_RECEIPT_ENV: str(receipts / "probe.jsonl"),
                CODING_PHASE_ENV: "code",
                CODING_ORDINAL_ENV: "0",
                FIXTURE_SPECS_ENV: json.dumps(spec_list, sort_keys=True),
            },
        )
        assert environment["RUSTFS_ENDPOINT"] == responder.endpoint
        assert environment["RUSTFS_REGION"] == "us-east-1"
        assert environment["RUSTFS_BUCKET"] == bucket
        assert environment["RUSTFS_ACCESS_KEY"] == access
        assert environment["RUSTFS_SECRET_KEY"] == secret
        assert not any(name in environment for name in specs["edge"].exports)
        task = CodingTask(
            worktree=worktree, pr_id="P1", phase="code", prompt="implement",
            artifacts=artifacts, state_dir=state, fixup_number=0,
            timeout_seconds=20, attempt_id="P1-00000001", environment=environment,
        )
        result = adapter.execute(task)
        assert responder.requests == [("PUT", "/" + bucket)]
    assert result.status == "COMPLETED"
    assert result.adapter == "pi"
    assert result.attempt_id == "P1-00000001"
    expected_report = report_path(
        artifacts, phase="code", fixup_number=0, attempt_id="P1-00000001",
    )
    assert result.final_report_path == str(expected_report)
    assert expected_report.read_text() == "Fixture coding completed."
    payload = json.loads(receipt.read_text())
    assert payload["completed"] is True
    assert payload["phase"] == "code"
    assert payload["ordinal"] == 0
    assert payload["fixtures"] == [{
        "fixture_id": "rustfs",
        "endpoint_identity": responder.endpoint,
        "bucket": bucket,
        "response_status": 200,
    }]
    observations = payload["observations"]
    assert observations["declared_exports_present"]["RUSTFS_BUCKET"] is True
    assert observations["declared_exports_nonempty"]["RUSTFS_SECRET_KEY"] is True
    assert observations["probe_controls_absent"] is True
    assert observations["artifact_directory_absent"] is True
    assert observations["distinct_buckets"] is True
    assert observations["credentials_absent_from_argv"] is True
    receipt_text = receipt.read_text()
    assert access not in receipt_text
    assert secret not in receipt_text
    assert STALE_ARTIFACT_DIR not in receipt_text

    wrong_case, wrong_worktree, wrong_artifacts, wrong_state, wrong_receipts = (
        _owned_coding_fixture(
            tmp_path, "wrong-service", specs=spec_list, exports={},
        )
    )
    wrong_receipt = wrong_receipts / "wrong.json"
    with _BucketResponder(status=403) as responder:
        environment = _built_coding_environment(
            specs, ["rustfs"], [rustfs_connection(responder.endpoint)],
            {
                CHILD_RECEIPT_ENV: str(wrong_receipt),
                CODING_PHASE_ENV: "code",
                CODING_ORDINAL_ENV: "0",
                FIXTURE_SPECS_ENV: json.dumps(spec_list, sort_keys=True),
            },
        )
        wrong_task = CodingTask(
            worktree=wrong_worktree, pr_id="P1", phase="code", prompt="implement",
            artifacts=wrong_artifacts, state_dir=wrong_state, fixup_number=0,
            timeout_seconds=20, attempt_id="P1-00000002", environment=environment,
        )
        with pytest.raises(PiAdapterError, match="PI_FAILED"):
            adapter.execute(wrong_task)
        assert responder.requests == [("PUT", "/" + bucket)]
    wrong_payload = json.loads(wrong_receipt.read_text())
    assert wrong_payload["completed"] is False
    assert wrong_payload["pid"] > 0
    assert wrong_payload["fixtures"][0]["response_status"] == 403
    assert wrong_payload["observations"]["artifact_directory_absent"] is True
    wrong_report = report_path(
        wrong_artifacts, phase="code", fixup_number=0, attempt_id="P1-00000002",
    )
    assert not wrong_report.exists()

    missing_case, missing_worktree, missing_artifacts, missing_state, missing_receipts = (
        _owned_coding_fixture(
            tmp_path, "missing-export", specs=two_spec_list, exports={},
        )
    )
    missing_receipt = missing_receipts / "missing.json"
    with _BucketResponder() as responder:
        environment = _built_coding_environment(
            specs, ["rustfs", "edge"],
            [
                rustfs_connection(responder.endpoint),
                edge_connection(responder.endpoint),
            ],
            {
                CHILD_RECEIPT_ENV: str(missing_receipt),
                CODING_PHASE_ENV: "code",
                CODING_ORDINAL_ENV: "0",
                FIXTURE_SPECS_ENV: json.dumps(two_spec_list, sort_keys=True),
            },
        )
        assert environment["EDGE_ENDPOINT"] == responder.endpoint
        assert environment["EDGE_BUCKET"] == edge_bucket
        assert environment["EDGE_ACCESS_KEY"] == edge_access
        assert environment["EDGE_SECRET_KEY"] == edge_secret
        # Launch with an otherwise complete child environment missing only one
        # required export so the child, not builder validation, is the oracle.
        del environment["EDGE_BUCKET"]
        assert "EDGE_BUCKET" not in environment
        missing_task = CodingTask(
            worktree=missing_worktree, pr_id="P1", phase="code", prompt="implement",
            artifacts=missing_artifacts, state_dir=missing_state, fixup_number=0,
            timeout_seconds=20, attempt_id="P1-00000003", environment=environment,
        )
        with pytest.raises(PiAdapterError, match="PI_FAILED"):
            adapter.execute(missing_task)
        assert responder.requests == []
    missing_payload = json.loads(missing_receipt.read_text())
    assert missing_payload["completed"] is False
    assert missing_payload["pid"] > 0
    assert missing_payload["fixtures"] == []
    assert missing_payload["observations"]["declared_exports_present"]["EDGE_BUCKET"] is False
    assert missing_payload["observations"]["artifact_directory_absent"] is True
    missing_report = report_path(
        missing_artifacts, phase="code", fixup_number=0, attempt_id="P1-00000003",
    )
    assert not missing_report.exists()


def test_raw_direct_adapter_reports_stale_artifact_directory_after_signed_put(
    tmp_path, monkeypatch,
):
    monkeypatch.setenv(CHECK_ARTIFACT_DIR_ENV, STALE_ARTIFACT_DIR)
    cli = write_owned_coding_cli(tmp_path / "owned-cli")
    adapter = PiAdapter(
        provider="test-provider", model="test-model", executable=str(cli),
    )
    specs = _owned_specs()
    spec_list = [{"fixture_id": "rustfs", "prefix": "RUSTFS_"}]
    bucket = "cg-" + "a" * 32
    access = "CG" + "1" * 32
    secret = "2" * 64
    case, worktree, artifacts, state, receipts = _owned_coding_fixture(
        tmp_path, "raw-direct", specs=spec_list, exports={},
    )
    receipt = receipts / "raw.json"
    with _BucketResponder() as responder:
        exports = _fixture_exports(
            "RUSTFS_", responder.endpoint,
            bucket=bucket, access=access, secret=secret,
        )
        environment = _built_coding_environment(
            specs, ["rustfs"], [FixtureConnection(exports)],
            {
                CHILD_RECEIPT_ENV: str(receipt),
                CODING_PHASE_ENV: "code",
                CODING_ORDINAL_ENV: "0",
                FIXTURE_SPECS_ENV: json.dumps(spec_list, sort_keys=True),
            },
        )
        # Deliberately reinsert after building: a disposable raw direct-adapter
        # negative control, not orchestrated fixture admission.
        environment[CHECK_ARTIFACT_DIR_ENV] = STALE_ARTIFACT_DIR
        task = CodingTask(
            worktree=worktree, pr_id="P1", phase="code", prompt="implement",
            artifacts=artifacts, state_dir=state, fixup_number=0,
            timeout_seconds=20, attempt_id="P1-00000001", environment=environment,
        )
        result = adapter.execute(task)
        assert responder.requests == [("PUT", "/" + bucket)]
    assert result.status == "COMPLETED"
    expected_report = report_path(
        artifacts, phase="code", fixup_number=0, attempt_id="P1-00000001",
    )
    assert result.final_report_path == str(expected_report)
    assert expected_report.read_text() == "Fixture coding completed."
    payload = json.loads(receipt.read_text())
    assert payload["completed"] is True
    assert payload["fixtures"] == [{
        "fixture_id": "rustfs",
        "endpoint_identity": responder.endpoint,
        "bucket": bucket,
        "response_status": 200,
    }]
    assert payload["observations"]["artifact_directory_absent"] is False
    receipt_text = receipt.read_text()
    assert STALE_ARTIFACT_DIR not in receipt_text
    assert access not in receipt_text
    assert secret not in receipt_text


def test_negative_verify_script_completes_signed_s3_before_failure(tmp_path):
    counter = tmp_path / "counter"
    records = tmp_path / "records.jsonl"
    script = _s3_negative_then_pass_script(
        tmp_path / "check.py", "RUSTFS_", counter=counter, records=records,
        failure_stderr="AssertionError: initial negative check\n",
    )
    with _BucketResponder() as responder:
        for ordinal, character in ((1, "a"), (2, "b")):
            bucket = "cg-" + character * 32
            environment = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "RUSTFS_ENDPOINT": responder.endpoint,
                "RUSTFS_REGION": "us-east-1",
                "RUSTFS_ACCESS_KEY": "CG" + str(ordinal) * 32,
                "RUSTFS_SECRET_KEY": str(ordinal + 2) * 64,
                "RUSTFS_BUCKET": bucket,
            }
            completed = _run(script, environment=environment)
            observed = [
                json.loads(line) for line in records.read_text().splitlines()
                if line.strip()
            ]
            assert len(observed) == ordinal
            assert observed[-1] == {"attempt": ordinal, "bucket": bucket, "status": 200}
            if ordinal == 1:
                assert completed.returncode == 1
                assert "AssertionError: initial negative check" in completed.stderr
                assert counter.read_text() == "1"
            else:
                assert completed.returncode == 0, completed.stderr
                assert counter.read_text() == "12"
        assert responder.requests == [
            ("PUT", "/cg-" + "a" * 32),
            ("PUT", "/cg-" + "b" * 32),
        ]

def test_hold_marker_suppression_and_duplicate_invocation_fail_closed(tmp_path):
    environment_base = {
        "RUSTFS_REGION": "us-east-1",
        "RUSTFS_ACCESS_KEY": "CG" + "1" * 32,
        "RUSTFS_SECRET_KEY": "2" * 64,
        "RUSTFS_BUCKET": "cg-" + "a" * 32,
    }
    with _BucketResponder() as responder:
        environment = {
            **environment_base,
            "RUSTFS_ENDPOINT": responder.endpoint,
        }
        missing_marker = tmp_path / "missing-dir" / "marker"
        missing_records = tmp_path / "missing-records.jsonl"
        missing_source = tmp_path / "missing-marker.py"
        _s3_hold_script(
            missing_source, "RUSTFS_",
            marker=missing_marker, records=missing_records,
        )
        suppressed = _run(missing_source, environment=environment)
        assert suppressed.returncode != 0
        assert not missing_marker.exists()
        with pytest.raises(AssertionError, match="marker is missing"):
            _assert_one_check_observation(missing_marker, missing_records)

        marker = tmp_path / "marker"
        records = tmp_path / "records.jsonl"
        source = tmp_path / "duplicate.py"
        _s3_hold_script(source, "RUSTFS_", marker=marker, records=records)
        child_environment = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "PYTHONPATH": str(Path(__file__).resolve().parent),
            **environment,
        }
        first = subprocess.Popen(
            [sys.executable, str(source)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            env=child_environment,
        )
        deadline = time.monotonic() + 10
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert marker.exists()
        second = subprocess.run(
            [sys.executable, str(source)],
            capture_output=True, text=True, env=child_environment, timeout=30,
        )
        try:
            assert second.returncode != 0
            assert "FileExistsError" in second.stderr
            assert len([
                line for line in records.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]) == 2
            with pytest.raises(AssertionError, match="expected exactly one"):
                _assert_one_check_observation(marker, records)
        finally:
            first.kill()
            first.wait(timeout=10)


# ---------------------------------------------------------------------------
# H14 disposable launch observation and failure-cleanup controls
# ---------------------------------------------------------------------------


def _live_sleep_process(*, text: bool = False) -> subprocess.Popen:
    command = [sys.executable, "-c", "import time; time.sleep(60)"]
    if text:
        return subprocess.Popen(
            command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, start_new_session=True,
        )
    return subprocess.Popen(
        command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def _stop_process(process: subprocess.Popen) -> None:
    if process.poll() is None:
        process.kill()
        process.wait(timeout=10)


def _orphaned_sleep_identity() -> dict:
    script = (
        "import subprocess, sys; "
        "p = subprocess.Popen([sys.executable, '-c', "
        "'import time; time.sleep(60)'], start_new_session=True, "
        "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); "
        "print(p.pid, flush=True)"
    )
    wrapper = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True,
        timeout=10, check=True,
    )
    identity = process_identity(int(wrapper.stdout.strip()))
    assert process_status(identity) == "ACTIVE"
    return identity


def _stop_identity(identity: dict) -> None:
    if process_status(identity) != "ACTIVE":
        return
    try:
        os.killpg(identity["pid"], 9)
    except ProcessLookupError:
        return
    deadline = time.monotonic() + 10
    while process_status(identity) == "ACTIVE" and time.monotonic() < deadline:
        time.sleep(0.05)


def test_quiesce_exact_identity_stops_only_exact_saved_process(tmp_path):
    target_identity = _orphaned_sleep_identity()
    unrelated = _live_sleep_process()
    try:
        unrelated_identity = process_identity(unrelated.pid)
        assert process_status(target_identity) == "ACTIVE"
        assert _quiesce_exact_identity(target_identity, 2.0) == "EXITED"
        assert process_status(unrelated_identity) == "ACTIVE"
        assert _quiesce_exact_identity(target_identity, 2.0) == "EXITED"
        unknown = {
            "pid": unrelated_identity["pid"],
            "boot_id": None,
            "start_ticks": None,
        }
        assert _quiesce_exact_identity(unknown, 1.0) == "UNKNOWN"
        assert process_status(unrelated_identity) == "ACTIVE"
    finally:
        _stop_identity(target_identity)
        _stop_process(unrelated)


def _write_launch_case(
    case: Path,
    *,
    identity: dict,
    phase: str = "QUIESCING",
    marker: bool = True,
    attempt_id: str = "P1-00000001",
    record_overrides: dict | None = None,
    operation_overrides: dict | None = None,
) -> Path:
    state_dir = case / "state"
    store = FixtureStore(state_dir)
    store._ensure_root()
    marker_path = case / "marker"
    if marker:
        marker_path.write_bytes(b"started")
        marker_path.chmod(0o600)
    record = {
        "id": attempt_id,
        "pr_id": "P1",
        "stage": "VERIFY",
        "launch_state": "LAUNCHED",
        "process": identity,
    }
    if record_overrides:
        record.update(record_overrides)
    (state_dir / "state.json").write_text(
        json.dumps({"prs": {"P1": {"execution": record}}}),
        encoding="utf-8",
    )
    operation = {
        "schema": "codegrinder.fixture.lifecycle/2",
        "operation_id": attempt_id,
        "pr_id": "P1",
        "stage": "VERIFY",
        "purpose": "workflow",
        "instance_ids": ["a" * 32],
        "phase": phase,
        "workload": {"launched": True, "process": identity},
        "error": None,
    }
    if operation_overrides:
        operation.update(operation_overrides)
    path = store.operation_path(attempt_id)
    path.write_text(json.dumps(operation), encoding="utf-8")
    path.chmod(0o600)
    return marker_path


@pytest.mark.parametrize("phase", ["ACTIVE", "QUIESCING"])
def test_workflow_launch_waiter_accepts_active_and_quiescing(tmp_path, phase):
    process = _live_sleep_process()
    try:
        identity = process_identity(process.pid)
        marker = _write_launch_case(tmp_path, identity=identity, phase=phase)
        observation, reason = _workflow_launch_observation(tmp_path, marker)
        assert reason == "ok"
        assert observation is not None
        attempt_id, observed_identity, operation, record = observation
        assert attempt_id == "P1-00000001"
        assert observed_identity == identity == record["process"]
        assert operation["phase"] == phase
        assert process_status(identity) == "ACTIVE"
        started = time.monotonic()
        waited = _wait_workflow_launch_and_marker(
            tmp_path, marker, process, timeout=2.0,
        )
        assert time.monotonic() - started < 2.0
        assert waited[0] == attempt_id
        assert waited[1] == identity
        assert waited[2]["phase"] == phase
    finally:
        _stop_process(process)


def test_workflow_launch_observation_rejects_absent_and_duplicate_marker(tmp_path):
    process = _live_sleep_process()
    try:
        identity = process_identity(process.pid)
        marker = _write_launch_case(tmp_path, identity=identity, marker=False)
        assert not marker.exists()
        assert process_status(identity) == "ACTIVE"
        observation, reason = _workflow_launch_observation(tmp_path, marker)
        assert observation is None and reason == "marker-missing"
        with pytest.raises(AssertionError, match="marker-missing"):
            _wait_workflow_launch_and_marker(
                tmp_path, marker, process, timeout=0.15,
            )
        # Independently prove the state, exact binding and live process were
        # valid; only the absent marker rejected the observation.
        store = FixtureStore(tmp_path / "state")
        operation = store.read_operation("P1-00000001")
        assert operation is not None
        assert operation["workload"] == {"launched": True, "process": identity}
        assert process_status(identity) == "ACTIVE"

        marker.write_bytes(b"started")
        marker.chmod(0o600)
        duplicate = tmp_path / "marker-duplicate"
        os.link(marker, duplicate)
        assert marker.stat().st_nlink == 2
        observation, reason = _workflow_launch_observation(tmp_path, marker)
        assert observation is None and reason == "marker-duplicate"
        with pytest.raises(AssertionError, match="marker-duplicate"):
            _wait_workflow_launch_and_marker(
                tmp_path, marker, process, timeout=1.0,
            )
        assert process_status(identity) == "ACTIVE"
    finally:
        _stop_process(process)


def test_workflow_launch_observation_rejects_mismatched_binding_and_exited_process(
    tmp_path,
):
    process = _live_sleep_process()
    other = _live_sleep_process()
    try:
        identity = process_identity(process.pid)
        other_identity = process_identity(other.pid)
        marker = _write_launch_case(
            tmp_path, identity=identity,
            operation_overrides={"workload": {
                "launched": True, "process": other_identity,
            }},
        )
        assert marker.is_file()
        assert process_status(identity) == "ACTIVE"
        assert process_status(other_identity) == "ACTIVE"
        observation, reason = _workflow_launch_observation(tmp_path, marker)
        assert observation is None and reason == "operation-workload-mismatch"
        with pytest.raises(AssertionError, match="operation-workload-mismatch"):
            _wait_workflow_launch_and_marker(
                tmp_path, marker, process, timeout=1.0,
            )
        assert process_status(identity) == "ACTIVE"
        assert process_status(other_identity) == "ACTIVE"

        marker = _write_launch_case(
            tmp_path, identity=identity,
            operation_overrides={"stage": "CODE"},
        )
        observation, reason = _workflow_launch_observation(tmp_path, marker)
        assert observation is None and reason == "operation-identity-mismatch"

        marker = _write_launch_case(tmp_path, identity=identity)
        observation, reason = _workflow_launch_observation(
            tmp_path, marker, expected_attempt_id="P1-00000002",
        )
        assert observation is None and reason == "attempt-mismatch"

        exited = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(0.3)"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        exited_identity = process_identity(exited.pid)
        exited.wait(timeout=10)
        assert process_status(exited_identity) == "EXITED"
        marker = _write_launch_case(tmp_path, identity=exited_identity)
        assert marker.is_file()
        observation, reason = _workflow_launch_observation(tmp_path, marker)
        assert observation is None and reason == "process-exited"
        with pytest.raises(AssertionError, match="process-exited"):
            _wait_workflow_launch_and_marker(
                tmp_path, marker, process, timeout=1.0,
            )
        assert process_status(identity) == "ACTIVE"
        assert process_status(other_identity) == "ACTIVE"
    finally:
        _stop_process(process)
        _stop_process(other)


def test_workflow_launch_waiter_rejects_workflow_child_exit(tmp_path):
    process = _live_sleep_process()
    child = subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.exit(3)"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        identity = process_identity(process.pid)
        marker = _write_launch_case(tmp_path, identity=identity, phase="ACTIVE")
        child.wait(timeout=10)
        with pytest.raises(
            AssertionError, match="workflow child exited before launch marker",
        ):
            _wait_workflow_launch_and_marker(
                tmp_path, marker, child, timeout=1.0,
            )
        assert process_status(identity) == "ACTIVE"
    finally:
        _stop_process(child)
        _stop_process(process)


@pytest.mark.parametrize(
    "phase", ["READY", "LAUNCHING", "UNCERTAIN", "CLEANUP_PENDING", "CLEANED"],
)
def test_workflow_launch_observation_rejects_forbidden_phase(tmp_path, phase):
    process = _live_sleep_process()
    try:
        identity = process_identity(process.pid)
        marker = _write_launch_case(tmp_path, identity=identity, phase=phase)
        assert marker.is_file()
        assert process_status(identity) == "ACTIVE"
        state = json.loads(
            (tmp_path / "state" / "state.json").read_text(encoding="utf-8")
        )
        operation = FixtureStore(tmp_path / "state").read_operation("P1-00000001")
        assert operation is not None
        assert state["prs"]["P1"]["execution"]["process"] == identity
        assert operation["workload"] == {"launched": True, "process": identity}
        observation, reason = _workflow_launch_observation(tmp_path, marker)
        assert observation is None
        assert reason == f"operation-phase:{phase}"
        with pytest.raises(AssertionError) as raised:
            _wait_workflow_launch_and_marker(
                tmp_path, marker, process, timeout=0.15,
            )
        assert f"operation-phase:{phase}" in str(raised.value)
        if phase in ("READY", "LAUNCHING"):
            assert "timed out" in str(raised.value)
        else:
            assert "boundary rejected" in str(raised.value)
        assert process_status(identity) == "ACTIVE"
    finally:
        _stop_process(process)


def _external_launched_case(tmp_path, monkeypatch):
    from test_fixture_workflow_recovery import _direct_recovery_case

    case, repo, orchestrator, runtime, provider, store, attempt_id, _ = (
        _direct_recovery_case(tmp_path, monkeypatch, FixturePhase.READY.value)
    )
    identity = _orphaned_sleep_identity()
    with engine.single_runner(case / "state"):
        operation = store.read_operation(attempt_id)
        assert operation is not None
        store.write_operation({
            **operation,
            "phase": FixturePhase.ACTIVE.value,
            "workload": {"launched": True, "process": identity},
        })
    orchestrator._update_attempt("P1", launch_state="LAUNCHED", process=identity)
    return case, repo, runtime, provider, store, attempt_id, identity


def _external_recover(case: Path, runtime, attempt_id: str, quiesce):
    with engine.single_runner(case / "state"):
        return fixture_lifecycle.FixtureRecovery(
            store=FixtureStore(case / "state"),
            registry=runtime.manager.registry,
        ).reconcile(operation_id=attempt_id, quiesce=quiesce)


def test_workflow_waiter_failure_cleanup_is_bounded_and_owner_scoped(
    tmp_path, monkeypatch,
):
    case, _repo, runtime, _provider, store, attempt_id, identity = (
        _external_launched_case(tmp_path, monkeypatch)
    )
    marker = case / "marker"
    marker.write_bytes(b"started")
    marker.chmod(0o600)
    workflow_child = _live_sleep_process(text=True)
    unrelated = _live_sleep_process()
    unrelated_identity = process_identity(unrelated.pid)
    try:
        observation, reason = _workflow_launch_observation(
            case, marker, expected_attempt_id="P1-99999999",
        )
        assert observation is None and reason == "attempt-mismatch"
        with pytest.raises(AssertionError, match="attempt-mismatch"):
            _wait_workflow_launch_and_marker(
                case, marker, workflow_child, timeout=0.5,
                expected_attempt_id="P1-99999999",
            )
        assert marker.is_file()
        assert process_status(identity) == "ACTIVE"
        started = time.monotonic()
        _cleanup_workflow_after_case(
            case, workflow_child, expected_attempt_id=None,
            recover=lambda target, attempt, quiesce: _external_recover(
                target, runtime, attempt, quiesce,
            ),
            quiesce_timeout=2.0,
        )
        assert time.monotonic() - started < 10.0
        assert workflow_child.poll() is not None
        assert process_status(identity) == "EXITED"
        assert process_status(unrelated_identity) == "ACTIVE"
        assert marker.is_file()
        cleaned = store.read_operation(attempt_id)
        assert cleaned is not None
        assert cleaned["phase"] == FixturePhase.CLEANED.value
        record = store.read_instance(cleaned["instance_ids"][0])
        assert record is not None
        assert record["phase"] == FixturePhase.CLEANED.value
    finally:
        _stop_process(workflow_child)
        _stop_identity(identity)
        _stop_process(unrelated)


def test_workflow_cleanup_refuses_conflicting_identity_without_effects(
    tmp_path, monkeypatch,
):
    case, _repo, runtime, _provider, store, attempt_id, identity = (
        _external_launched_case(tmp_path, monkeypatch)
    )
    unrelated = _live_sleep_process()
    unrelated_identity = process_identity(unrelated.pid)
    with engine.single_runner(case / "state"):
        operation = store.read_operation(attempt_id)
        assert operation is not None
        store.write_operation({
            **operation,
            "workload": {"launched": True, "process": unrelated_identity},
        })
    operation_bytes = store.operation_path(attempt_id).read_bytes()
    state_bytes = (case / "state" / "state.json").read_bytes()
    workflow_child = _live_sleep_process(text=True)

    def forbidden_recover(*_args):
        raise AssertionError("recovery must not be invoked for conflicting identity")

    try:
        with pytest.raises(
            _WorkflowCleanupError, match="identities conflict",
        ):
            _cleanup_workflow_after_case(
                case, workflow_child, expected_attempt_id=attempt_id,
                recover=forbidden_recover,
            )
        assert workflow_child.poll() is not None
        assert process_status(identity) == "ACTIVE"
        assert process_status(unrelated_identity) == "ACTIVE"
        assert store.operation_path(attempt_id).read_bytes() == operation_bytes
        assert (case / "state" / "state.json").read_bytes() == state_bytes
        with pytest.raises(_WorkflowCleanupError, match="identities conflict"):
            _workflow_cleanup_target(case)
    finally:
        _stop_process(workflow_child)
        _stop_identity(identity)
        _stop_process(unrelated)


def test_workflow_cleanup_retains_unknown_and_live_evidence_for_manual_refusal(
    tmp_path, monkeypatch,
):
    case, _repo, runtime, _provider, store, attempt_id, identity = (
        _external_launched_case(tmp_path, monkeypatch)
    )
    unrelated = _live_sleep_process()
    unrelated_identity = process_identity(unrelated.pid)
    workflow_child = _live_sleep_process(text=True)
    operation_bytes = store.operation_path(attempt_id).read_bytes()
    state_bytes = (case / "state" / "state.json").read_bytes()

    def forbidden_recover(*_args):
        raise AssertionError("recovery must not be invoked for unknown identity")

    try:
        real_process_status = process_status
        monkeypatch.setattr(
            "test_fixture_verify_e2e.process_status",
            lambda _identity: "UNKNOWN",
        )
        with pytest.raises(
            _WorkflowCleanupError, match="missing or unknown",
        ):
            _cleanup_workflow_after_case(
                case, workflow_child, expected_attempt_id=attempt_id,
                recover=forbidden_recover,
            )
        monkeypatch.setattr(
            "test_fixture_verify_e2e.process_status", real_process_status,
        )
        assert workflow_child.poll() is not None
        assert process_status(identity) == "ACTIVE"
        assert process_status(unrelated_identity) == "ACTIVE"
        assert store.operation_path(attempt_id).read_bytes() == operation_bytes
        assert (case / "state" / "state.json").read_bytes() == state_bytes

        with engine.single_runner(case / "state"):
            operation = store.read_operation(attempt_id)
            assert operation is not None
            store.write_operation({
                **operation, "phase": FixturePhase.UNCERTAIN.value,
            })
        uncertain_bytes = store.operation_path(attempt_id).read_bytes()
        provider_calls = len(_provider.calls)
        live_child = _live_sleep_process(text=True)
        try:
            with pytest.raises(
                _WorkflowCleanupError,
                match="owned Podman resource proof is unavailable",
            ):
                _cleanup_workflow_after_case(
                    case, live_child, expected_attempt_id=attempt_id,
                    recover=lambda target, attempt, quiesce: _external_recover(
                        target, runtime, attempt, quiesce,
                    ),
                )
            assert live_child.poll() is not None
            assert process_status(identity) == "EXITED"
            assert process_status(unrelated_identity) == "ACTIVE"
            assert len(_provider.calls) == provider_calls
            assert store.operation_path(attempt_id).read_bytes() == uncertain_bytes
            assert store.read_operation(attempt_id)["phase"] == FixturePhase.UNCERTAIN.value
        finally:
            _stop_process(live_child)
    finally:
        _stop_process(workflow_child)
        _stop_identity(identity)
        _stop_process(unrelated)

def _fake_podman_command(fake: FakePodman):
    def command(*args: str, check: bool = True):
        result = fake.run(args, deadline=time.monotonic() + 30)
        stdout = result.stdout.decode("utf-8") if isinstance(result.stdout, bytes) else result.stdout
        stderr = result.stderr.decode("utf-8") if isinstance(result.stderr, bytes) else result.stderr
        if check and result.returncode != 0:
            raise subprocess.CalledProcessError(
                result.returncode, args, output=stdout, stderr=stderr,
            )
        return subprocess.CompletedProcess(args, result.returncode, stdout, stderr)
    return command


def _exited_identity() -> dict:
    process = subprocess.Popen(
        [sys.executable, "-c", "pass"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    identity = process_identity(process.pid)
    process.wait(timeout=10)
    assert process_status(identity) == "EXITED"
    return identity


def _podman_uncertain_case(
    tmp_path: Path,
    monkeypatch,
    *,
    identity: dict,
    state_identity: dict | None = None,
    error_code: str = "FIXTURE_INTERRUPTED",
    record_mutation=None,
):
    monkeypatch.setattr(fixture_podman, "probe_health", lambda *args, **kwargs: None)
    monkeypatch.setattr(fixture_podman, "probe_s3_list", lambda *args, **kwargs: None)
    monkeypatch.setattr(fixture_podman, "probe_s3_head_absent", lambda *args, **kwargs: None)
    case = tmp_path / "case"
    case.mkdir()
    repo = make_repo(case)
    fake = FakePodman()
    provider = PodmanComposeFixtureProvider(runner=fake)
    registry = FixtureRegistry({"podman-compose": provider}, v2_only={"podman-compose"})
    state = case / "state"
    manager = FixtureManager(state_dir=state, registry=registry)
    attempt_id = "P1-00000001"
    spec = spec_for("rustfs", export_prefix="RUSTFS_")
    ports = [35100 + index * 10 for index in range(2)]
    with engine.single_runner(state):
        manager.prepare_v2(
            operation_id=attempt_id,
            pr_id="P1",
            stage="VERIFY",
            fixture_ids=["rustfs"],
            specs={"rustfs": spec},
            selection=repo.selection(),
            attestor=RestrictedComposeCompiler(),
            allocator=TrustedBindingAllocator(lambda _variables: list(ports)),
        )
        store = FixtureStore(state)
        operation = store.read_operation(attempt_id)
        assert operation is not None
        operation["phase"] = FixturePhase.UNCERTAIN.value
        operation["workload"] = {"launched": True, "process": identity}
        operation["error"] = {"code": error_code, "phase": "QUIESCING"}
        store.write_operation(operation)
        record = store.read_instance(operation["instance_ids"][0])
        assert record is not None
        record["phase"] = FixturePhase.UNCERTAIN.value
        record["cleanup"] = None
        record["error"] = {"code": error_code, "phase": "QUIESCING"}
        if record_mutation is not None:
            record_mutation(record)
        store.write_instance(record)
    effective_state_identity = state_identity if state_identity is not None else identity
    (state / "state.json").write_text(json.dumps({
        "prs": {"P1": {"execution": {
            "id": attempt_id,
            "pr_id": "P1",
            "stage": "VERIFY",
            "launch_state": "LAUNCHED",
            "process": effective_state_identity,
            "fixture_operation_claim": {
                "operation_id": attempt_id,
                "stage": "VERIFY",
            },
        }}},
    }), encoding="utf-8")
    monkeypatch.setattr(
        fixture_runtime_support, "podman", _fake_podman_command(fake),
    )
    return case, fake, store, attempt_id


def test_uncertain_exited_proof_teardown_preserves_manual_journal(tmp_path, monkeypatch):
    identity = _exited_identity()
    case, fake, store, attempt_id = _podman_uncertain_case(
        tmp_path, monkeypatch, identity=identity,
    )
    fake.add_unrelated_resources("guard")
    operation_path = store.operation_path(attempt_id)
    operation_bytes = operation_path.read_bytes()
    state_bytes = (case / "state" / "state.json").read_bytes()
    workflow_child = _live_sleep_process(text=True)
    unrelated = _live_sleep_process()
    unrelated_identity = process_identity(unrelated.pid)
    recover_calls: list[tuple] = []

    def forbidden_recover(*args):
        recover_calls.append(args)
        raise AssertionError("UNCERTAIN teardown must not call recovery")

    try:
        assert process_status(identity) == "EXITED"
        _cleanup_workflow_after_case(
            case, workflow_child, expected_attempt_id=attempt_id,
            recover=forbidden_recover, quiesce_timeout=2.0,
        )
        assert recover_calls == []
        assert workflow_child.poll() is not None
        assert process_status(unrelated_identity) == "ACTIVE"
        assert operation_path.read_bytes() == operation_bytes
        assert (case / "state" / "state.json").read_bytes() == state_bytes
        operation = store.read_operation(attempt_id)
        assert operation is not None
        assert operation["phase"] == FixturePhase.UNCERTAIN.value
        assert operation["error"]["code"] == "FIXTURE_INTERRUPTED"
        assert "cg-unrelated-guard" in fake.volumes
        assert "cg-unrelated-guard" in fake.networks
        assert "cg-unrelated-guard" in fake.containers
        owned = set(fake.volumes) | set(fake.networks) | set(fake.containers)
        assert owned == {"cg-unrelated-guard"}
    finally:
        _stop_process(workflow_child)
        _stop_process(unrelated)


def test_uncertain_live_identity_is_quiesced_and_proof_cleaned(tmp_path, monkeypatch):
    identity = _orphaned_sleep_identity()
    case, fake, store, attempt_id = _podman_uncertain_case(
        tmp_path, monkeypatch, identity=identity,
    )
    fake.add_unrelated_resources("guard")
    operation_bytes = store.operation_path(attempt_id).read_bytes()
    workflow_child = _live_sleep_process(text=True)
    unrelated = _live_sleep_process()
    unrelated_identity = process_identity(unrelated.pid)
    try:
        assert process_status(identity) == "ACTIVE"
        _cleanup_workflow_after_case(
            case, workflow_child, expected_attempt_id=attempt_id,
            recover=lambda *args: (_ for _ in ()).throw(
                AssertionError("UNCERTAIN teardown must not call recovery")
            ),
            quiesce_timeout=2.0,
        )
        assert workflow_child.poll() is not None
        assert process_status(identity) == "EXITED"
        assert process_status(unrelated_identity) == "ACTIVE"
        assert store.operation_path(attempt_id).read_bytes() == operation_bytes
        assert store.read_operation(attempt_id)["phase"] == FixturePhase.UNCERTAIN.value
        assert set(fake.volumes) | set(fake.networks) | set(fake.containers) == {
            "cg-unrelated-guard",
        }
    finally:
        _stop_process(workflow_child)
        _stop_identity(identity)
        _stop_process(unrelated)


@pytest.mark.parametrize("kind", ["unknown", "conflict", "foreign"])
def test_uncertain_teardown_retains_resources_without_exact_proof(
    tmp_path, monkeypatch, kind,
):
    unrelated_process = _live_sleep_process()
    unrelated_identity = process_identity(unrelated_process.pid)
    target_process = _live_sleep_process()
    target_identity = process_identity(target_process.pid)
    other_process = _live_sleep_process()
    other_identity = process_identity(other_process.pid)
    try:
        if kind == "unknown":
            identity = {
                "pid": unrelated_identity["pid"],
                "boot_id": None,
                "start_ticks": None,
            }
            assert process_status(identity) == "UNKNOWN"
            case, fake, store, attempt_id = _podman_uncertain_case(
                tmp_path, monkeypatch, identity=identity,
            )
        elif kind == "conflict":
            identity = target_identity
            case, fake, store, attempt_id = _podman_uncertain_case(
                tmp_path, monkeypatch, identity=identity,
                state_identity=other_identity,
            )
        else:
            identity = _exited_identity()
            case, fake, store, attempt_id = _podman_uncertain_case(
                tmp_path, monkeypatch, identity=identity,
                record_mutation=lambda record: record.__setitem__(
                    "fixture_id", "foreign-fixture",
                ),
            )
        fake.add_unrelated_resources("guard")
        operation_bytes = store.operation_path(attempt_id).read_bytes()
        state_bytes = (case / "state" / "state.json").read_bytes()
        owned_names = {
            *(name for name in fake.volumes if name != "cg-unrelated-guard"),
            *(name for name in fake.networks if name != "cg-unrelated-guard"),
            *(name for name in fake.containers if name != "cg-unrelated-guard"),
        }
        assert owned_names
        workflow_child = _live_sleep_process(text=True)
        started_calls = len(fake.calls)
        try:
            with pytest.raises(_WorkflowCleanupError):
                _cleanup_workflow_after_case(
                    case, workflow_child,
                    expected_attempt_id=attempt_id,
                    recover=lambda *args: (_ for _ in ()).throw(
                        AssertionError("UNCERTAIN teardown must not call recovery")
                    ),
                    quiesce_timeout=2.0,
                )
            assert workflow_child.poll() is not None
            destructive = [
                call for call in fake.calls[started_calls:]
                if call[:2] in (
                    ("container", "rm"), ("network", "rm"), ("volume", "rm"),
                )
            ]
            assert destructive == []
            if kind == "unknown":
                assert process_status(unrelated_identity) == "ACTIVE"
                assert process_status(target_identity) == "ACTIVE"
            elif kind == "conflict":
                assert process_status(target_identity) == "ACTIVE"
                assert process_status(other_identity) == "ACTIVE"
            else:
                assert process_status(identity) == "EXITED"
            assert store.operation_path(attempt_id).read_bytes() == operation_bytes
            assert (case / "state" / "state.json").read_bytes() == state_bytes
            remaining = set(fake.volumes) | set(fake.networks) | set(fake.containers)
            assert owned_names <= remaining
            assert "cg-unrelated-guard" in remaining
        finally:
            _stop_process(workflow_child)
    finally:
        _stop_process(unrelated_process)
        _stop_process(target_process)
        _stop_process(other_process)

def test_raise_preserving_primary_attaches_cleanup_as_explicit_cause():
    primary = AssertionError("primary assertion")
    cleanup = RuntimeError("cleanup failure")
    with pytest.raises(AssertionError) as raised:
        _raise_preserving_primary(primary, cleanup)
    assert raised.value is primary
    assert raised.value.__cause__ is cleanup
    with pytest.raises(RuntimeError) as cleanup_only:
        _raise_preserving_primary(None, cleanup)
    assert cleanup_only.value is cleanup
    assert cleanup_only.value.__cause__ is None
    _raise_preserving_primary(None, None)


# ---------------------------------------------------------------------------
# FIXTURE-06-B native installed-agent helper and witness controls
# ---------------------------------------------------------------------------

_ROOT = Path(__file__).resolve().parents[1]
_NATIVE_HELPER_SOURCE = _ROOT / "tests" / "fixture_native_agent_task.py"
_NATIVE_BOOT_ID = "11111111-1111-1111-1111-111111111111"
_NATIVE_NAMESPACE = "pid:[4026532221]"


def _native_records() -> list[dict]:
    return [
        {
            "fixture_id": "rustfs", "provider": "podman-compose",
            "namespace": None, "instance_id": "a" * 32,
        },
        {
            "fixture_id": "edge", "provider": "podman-compose",
            "namespace": None, "instance_id": "b" * 32,
        },
    ]


def _native_credentials() -> tuple[str, str, str, str]:
    return (
        "CG" + "1" * 32,
        "2" * 64,
        "CG" + "3" * 32,
        "4" * 64,
    )


def _native_helper_environment(endpoint: str) -> tuple[dict[str, str], list[str]]:
    records = _native_records()
    access_one, secret_one, access_two, secret_two = _native_credentials()
    environment = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "PYTHONPATH": os.pathsep.join([
            str(_ROOT / "tests"), str(_ROOT / "src"),
        ]),
    }
    values = [
        ("RUSTFS_", records[0]["instance_id"], access_one, secret_one),
        ("EDGE_", records[1]["instance_id"], access_two, secret_two),
    ]
    for prefix, instance_id, access, secret in values:
        environment[prefix + "ENDPOINT"] = endpoint
        environment[prefix + "REGION"] = "us-east-1"
        environment[prefix + "BUCKET"] = "cg-" + instance_id
        environment[prefix + "ACCESS_KEY"] = access
        environment[prefix + "SECRET_KEY"] = secret
    secrets = [access_one, secret_one, access_two, secret_two]
    return environment, secrets


def _native_checkout(tmp_path: Path, label: str) -> tuple[Path, Path, Path]:
    case = tmp_path / label
    checkout = case / "trusted"
    checkout.mkdir(parents=True)
    (checkout / ".git").mkdir()
    helper = checkout / "fixture_native_agent_task.py"
    shutil.copyfile(_NATIVE_HELPER_SOURCE, helper)
    return case, checkout, helper


def _write_agent_launcher(
    path: Path, helper: Path, nonce: str,
) -> tuple[Path, list[str]]:
    """Copy a real native executable so the witness observes an exact exe path."""
    path.parent.mkdir(parents=True, exist_ok=True)
    shell = os.path.realpath(shutil.which("sh") or "/bin/sh")
    shutil.copyfile(shell, path)
    path.chmod(0o755)
    command = shlex.join([sys.executable, str(helper), nonce])
    return path, [str(path), "-c", command]


def _synthetic_native_receipt(
    tmp_path: Path,
    nonce: str,
    *,
    agent_exe: str | None = None,
    agent_script: str | None = None,
    pid: int = 4242,
    start_ticks: str = "200",
):
    records = _native_records()
    observations = {
        "declared_exports_present": {
            name: True for name in native_agent_export_names()
        },
        "declared_exports_nonempty": {
            name: True for name in native_agent_export_names()
        },
        "probe_controls_absent": True,
        "artifact_directory_absent": True,
        "distinct_buckets": True,
        "credentials_absent_from_argv": True,
        "unexpected_exports_absent": True,
    }
    exe = agent_exe or str(tmp_path / "install" / "bin" / "codex")
    exe_path = Path(exe)
    if not exe_path.exists():
        exe_path.parent.mkdir(parents=True, exist_ok=True)
        exe_path.write_bytes(b"#!/bin/sh\n")
        exe_path.chmod(0o755)
    payload = {
        "version": 1,
        "nonce": nonce,
        "pid": 4343,
        "completed": True,
        "fixtures": [
            {
                "fixture_id": record["fixture_id"],
                "endpoint_identity": "http://127.0.0.1:9000",
                "bucket": "cg-" + record["instance_id"],
                "create_status": 200,
                "head_status": 200,
            }
            for record in records
        ],
        "observations": observations,
        "ancestry": [
            {
                "pid": 4343,
                "ppid": pid,
                "boot_id": _NATIVE_BOOT_ID,
                "start_ticks": "100",
                "exe": sys.executable,
                "script": None,
                "namespace": _NATIVE_NAMESPACE,
            },
            {
                "pid": pid,
                "ppid": 0,
                "boot_id": _NATIVE_BOOT_ID,
                "start_ticks": start_ticks,
                "exe": exe,
                "script": agent_script,
                "namespace": _NATIVE_NAMESPACE,
            },
        ],
    }
    identity = {
        "pid": pid,
        "boot_id": _NATIVE_BOOT_ID,
        "start_ticks": start_ticks,
    }
    return payload, records, identity, exe


def _witness_process(
    pid: int,
    ppid: int,
    *,
    start_ticks: str = "100",
    exe: str = "/bin/true",
    namespace: str = _NATIVE_NAMESPACE,
    nspid: list[int] | None = None,
    boot_id: str = _NATIVE_BOOT_ID,
    cwd: str | None = None,
    cmdline_complete: bool = True,
    credential_in_argv: bool = False,
    helper_argv_match: bool = False,
    cwd_match: bool = False,
) -> dict:
    return {
        "pid": pid,
        "ppid": ppid,
        "boot_id": boot_id,
        "start_ticks": start_ticks,
        "exe": exe,
        "namespace": namespace,
        "nspid": list(nspid) if nspid is not None else [pid],
        "cwd": cwd,
        "cmdline_complete": cmdline_complete,
        "credential_in_argv": credential_in_argv,
        "helper_argv_match": helper_argv_match,
        "cwd_match": cwd_match,
    }


def _synthetic_host_witness(
    tmp_path: Path,
    nonce: str,
    receipt: dict,
    *,
    checkout_root: Path,
    exe: str | None = None,
    interpreter: str | None = None,
    helper_script: str | None = None,
    attempt_id: str = "P1-00000001",
    admitted_pid: int | None = None,
    processes: list[dict] | None = None,
    helper_pid: int | None = None,
    observations: list[dict] | None = None,
    incomplete_reason: str | None = None,
    expected_overrides: dict | None = None,
    admitted_overrides: dict | None = None,
) -> HostWitness:
    interpreter = interpreter or sys.executable
    helper_script = helper_script or str(
        checkout_root / "fixture_native_agent_task.py",
    )
    ancestry = receipt.get("ancestry", [])
    helper_entry = ancestry[0]
    agent_entry = ancestry[-1]
    admitted_pid = admitted_pid or agent_entry.get("pid", 4242)
    if processes is None:
        processes = []
        for index, entry in enumerate(ancestry):
            is_helper = index == 0
            processes.append(_witness_process(
                entry["pid"],
                entry.get("ppid", 0),
                start_ticks=entry["start_ticks"],
                exe=(interpreter if is_helper else entry["exe"]),
                namespace=entry["namespace"],
                boot_id=entry["boot_id"],
                cwd=(str(checkout_root) if is_helper else None),
                helper_argv_match=is_helper,
                cwd_match=is_helper,
            ))
    admitted_record = next(
        (record for record in processes if record["pid"] == admitted_pid),
        processes[-1],
    )
    if admitted_overrides:
        admitted_record = dict(admitted_record)
        admitted_record.update(admitted_overrides)
        processes = [
            admitted_record if record["pid"] == admitted_record["pid"] else record
            for record in processes
        ]
    if observations is None:
        observations = [{
            "helper_pid": helper_pid or helper_entry["pid"],
            "processes": processes,
        }]
    expected = {
        "interpreter": interpreter,
        "helper_script": helper_script,
        "nonce": nonce,
        "checkout_root": os.path.realpath(checkout_root),
    }
    if expected_overrides:
        expected.update(expected_overrides)
    data = {
        "version": 1,
        "attempt_id": attempt_id,
        "admitted": admitted_record,
        "expected": expected,
        "observations": observations,
        "incomplete_reason": incomplete_reason,
    }
    return HostWitness(data)


def test_native_agent_task_valid_receipt_positive_control_and_duplicate_refusal(
    tmp_path,
):
    case, checkout, helper = _native_checkout(tmp_path, "native-positive")
    nonce = "a" * 32
    launcher, launch_command = _write_agent_launcher(
        tmp_path / "install" / "bin" / "codex", helper, nonce,
    )
    records = _native_records()
    with _BucketResponder() as responder:
        environment, secrets = _native_helper_environment(responder.endpoint)
        completed = subprocess.run(
            launch_command, cwd=checkout, env=environment,
            capture_output=True, text=True, timeout=60,
        )
        assert completed.returncode == 0, completed.stderr
        assert completed.stderr == ""
        assert responder.requests == [
            ("PUT", "/cg-" + "a" * 32),
            ("HEAD", "/cg-" + "a" * 32),
            ("PUT", "/cg-" + "b" * 32),
            ("HEAD", "/cg-" + "b" * 32),
        ]
    assert not native_agent_receipt_path(checkout).exists()
    assert completed.stdout.startswith(FRAME_PREFIX)
    assert completed.stdout.endswith(FRAME_SUFFIX + "\n")
    assert len(completed.stdout.encode("utf-8")) <= MAX_FRAME_BYTES
    receipt = parse_helper_frame(completed.stdout)
    assert set(receipt) == {
        "version", "nonce", "pid", "completed", "fixtures",
        "observations", "ancestry",
    }
    assert receipt["completed"] is True
    assert receipt["nonce"] == nonce
    assert all(secret not in completed.stdout for secret in secrets)
    agent = next(
        entry for entry in receipt["ancestry"]
        if entry["exe"] == os.path.realpath(launcher)
    )
    identity = {
        "pid": agent["pid"],
        "boot_id": agent["boot_id"],
        "start_ticks": agent["start_ticks"],
    }
    witness = _synthetic_host_witness(
        tmp_path, nonce, receipt, checkout_root=checkout,
        exe=str(launcher), interpreter=sys.executable,
        helper_script=str(helper),
    )
    validate_native_agent_receipt(
        receipt, adapter_kind="codex", expected_nonce=nonce, records=records,
        expected_process_identity=identity,
        expected_executables={os.path.realpath(launcher)},
        checkout_root=checkout, secrets=secrets,
        host_witness=witness, expected_attempt_id="P1-00000001",
        expected_helper_interpreter=sys.executable,
        expected_helper_script=str(helper),
    )
    # Only the host persists the private receipt, exclusively.
    _write_receipt_exclusive(checkout, receipt)
    receipt_file = native_agent_receipt_path(checkout)
    assert receipt_file.stat().st_mode & 0o077 == 0
    assert receipt_file.parent.stat().st_mode & 0o077 == 0
    assert read_native_receipt(checkout) == receipt
    before = receipt_file.read_bytes()
    with pytest.raises(FileExistsError):
        _write_receipt_exclusive(checkout, receipt)
    assert receipt_file.read_bytes() == before


def test_native_agent_task_refuses_missing_or_duplicate_exports_and_bad_s3(tmp_path):
    nonce = "b" * 32
    # Missing export fails before any HTTP effect and emits a safe failure frame.
    case, checkout, helper = _native_checkout(tmp_path, "missing-export")
    _launcher, launch_command = _write_agent_launcher(
        tmp_path / "install-missing" / "bin" / "codex", helper, nonce,
    )
    with _BucketResponder() as responder:
        environment, secrets = _native_helper_environment(responder.endpoint)
        del environment["EDGE_ENDPOINT"]
        completed = subprocess.run(
            launch_command, cwd=checkout, env=environment,
            capture_output=True, text=True, timeout=60,
        )
        assert completed.returncode == 23
        assert responder.requests == []
    missing_receipt = parse_helper_frame(completed.stdout)
    assert not native_agent_receipt_path(checkout).exists()
    assert missing_receipt["completed"] is False
    assert missing_receipt["failure_code"] == FIXTURE_VALIDATION_FAILED
    assert all(secret not in completed.stdout for secret in secrets)

    # Duplicate fixture buckets fail before any HTTP effect.
    case, checkout, helper = _native_checkout(tmp_path, "duplicate-bucket")
    _launcher, launch_command = _write_agent_launcher(
        tmp_path / "install-duplicate" / "bin" / "codex", helper, nonce,
    )
    with _BucketResponder() as responder:
        environment, secrets = _native_helper_environment(responder.endpoint)
        environment["EDGE_BUCKET"] = environment["RUSTFS_BUCKET"]
        completed = subprocess.run(
            launch_command, cwd=checkout, env=environment,
            capture_output=True, text=True, timeout=60,
        )
        assert completed.returncode == 23
        assert responder.requests == []
    duplicate_receipt = parse_helper_frame(completed.stdout)
    assert not native_agent_receipt_path(checkout).exists()
    assert duplicate_receipt["completed"] is False
    assert duplicate_receipt["failure_code"] == FIXTURE_VALIDATION_FAILED
    assert duplicate_receipt["observations"]["distinct_buckets"] is False
    assert all(secret not in completed.stdout for secret in secrets)

    # A wrong S3 status is not treated as a successful helper invocation.
    case, checkout, helper = _native_checkout(tmp_path, "wrong-status")
    _launcher, launch_command = _write_agent_launcher(
        tmp_path / "install-status" / "bin" / "codex", helper, nonce,
    )
    with _BucketResponder(status=403) as responder:
        environment, _secrets = _native_helper_environment(responder.endpoint)
        completed = subprocess.run(
            launch_command, cwd=checkout, env=environment,
            capture_output=True, text=True, timeout=60,
        )
        assert completed.returncode == 23
        assert responder.requests == [
            ("PUT", "/cg-" + "a" * 32),
            ("HEAD", "/cg-" + "a" * 32),
        ]
    status_receipt = parse_helper_frame(completed.stdout)
    assert not native_agent_receipt_path(checkout).exists()
    assert status_receipt["completed"] is False
    assert status_receipt["failure_code"] == FIXTURE_QUALIFICATION_FAILED
    assert "failure_ids" not in status_receipt
    assert status_receipt["fixtures"][0]["create_status"] == 403
    assert status_receipt["fixtures"][0]["head_status"] == 403


def test_native_agent_task_refuses_absent_or_controlled_ancestor(tmp_path):
    nonce = "c" * 32
    # Invoked directly under pytest, there is no admitted agent ancestor.
    case, checkout, helper = _native_checkout(tmp_path, "direct-helper")
    with _BucketResponder() as responder:
        environment, secrets = _native_helper_environment(responder.endpoint)
        completed = subprocess.run(
            [sys.executable, str(helper), nonce], cwd=checkout, env=environment,
            capture_output=True, text=True, timeout=60,
        )
        assert completed.returncode == 23
        assert responder.requests == []
    direct = parse_helper_frame(completed.stdout)
    assert not native_agent_receipt_path(checkout).exists()
    assert direct["completed"] is False
    assert direct["failure_code"] == FIXTURE_VALIDATION_FAILED
    assert all(secret not in completed.stdout for secret in secrets)

    # The pre-existing H8-style controlled executable is refused before S3.
    case, checkout, helper = _native_checkout(tmp_path, "controlled-helper")
    controlled, controlled_command = _write_agent_launcher(
        case / "owned-native-coding-cli", helper, nonce,
    )
    with _BucketResponder() as responder:
        environment, secrets = _native_helper_environment(responder.endpoint)
        completed = subprocess.run(
            controlled_command, cwd=checkout, env=environment,
            capture_output=True, text=True, timeout=60,
        )
        assert completed.returncode == 23
        assert responder.requests == []
    controlled_payload = parse_helper_frame(completed.stdout)
    assert not native_agent_receipt_path(checkout).exists()
    assert controlled_payload["completed"] is False
    assert controlled_payload["failure_code"] == FIXTURE_VALIDATION_FAILED
    assert all(secret not in completed.stdout for secret in secrets)


def test_native_agent_witness_rejects_h8_controlled_path_while_positive_passes(
    tmp_path,
):
    case, checkout, helper = _native_checkout(tmp_path, "witness")
    nonce = "d" * 32
    receipt, records, identity, exe = _synthetic_native_receipt(tmp_path, nonce)
    witness = _synthetic_host_witness(
        tmp_path, nonce, receipt, checkout_root=checkout, exe=exe,
    )
    validate_native_agent_receipt(
        receipt, adapter_kind="codex", expected_nonce=nonce, records=records,
        expected_process_identity=identity,
        expected_executables={exe}, checkout_root=checkout,
        host_witness=witness, expected_attempt_id="P1-00000001",
        expected_helper_interpreter=sys.executable,
        expected_helper_script=str(checkout / "fixture_native_agent_task.py"),
    )
    controlled = write_owned_coding_cli(case / "owned-native-coding-cli")
    controlled_receipt, records, identity, controlled_exe = _synthetic_native_receipt(
        tmp_path, nonce, agent_exe=str(controlled),
    )
    controlled_witness = _synthetic_host_witness(
        tmp_path, nonce, controlled_receipt, checkout_root=checkout,
        exe=str(controlled_exe),
    )
    with pytest.raises(AssertionError) as controlled_failure:
        validate_native_agent_receipt(
            controlled_receipt, adapter_kind="codex", expected_nonce=nonce,
            records=records, expected_process_identity=identity,
            expected_executables={os.path.realpath(controlled_exe)},
            checkout_root=checkout,
            host_witness=controlled_witness,
            expected_attempt_id="P1-00000001",
            expected_helper_interpreter=sys.executable,
            expected_helper_script=str(checkout / "fixture_native_agent_task.py"),
        )
    assert controlled_failure.value.code == "FIXTURE_PROCESS_IDENTITY_INVALID"
    assert controlled_failure.value.native_witness == {
        "status": "CONTRADICTORY",
        "namespace_mode": "UNKNOWN",
        "reason_code": "EXECUTABLE_MISMATCH",
    }


@pytest.mark.parametrize("kind", ["wrong-pid", "stale-start"])
def test_native_agent_witness_rejects_wrong_or_stale_process_identity(
    tmp_path, kind,
):
    case, checkout, helper = _native_checkout(tmp_path, f"identity-{kind}")
    nonce = "e" * 32
    receipt, records, identity, exe = _synthetic_native_receipt(tmp_path, nonce)
    if kind == "wrong-pid":
        identity = dict(identity, pid=9999)
    else:
        identity = dict(identity, start_ticks="999")
    witness = _synthetic_host_witness(
        tmp_path, nonce, receipt, checkout_root=checkout, exe=exe,
    )
    with pytest.raises(AssertionError) as identity_failure:
        validate_native_agent_receipt(
            receipt, adapter_kind="codex", expected_nonce=nonce,
            records=records, expected_process_identity=identity,
            expected_executables={exe}, checkout_root=checkout,
            host_witness=witness, expected_attempt_id="P1-00000001",
            expected_helper_interpreter=sys.executable,
            expected_helper_script=str(checkout / "fixture_native_agent_task.py"),
        )
    assert identity_failure.value.code == "FIXTURE_PROCESS_IDENTITY_INVALID"
    assert identity_failure.value.native_witness["reason_code"] == "PROCESS_IDENTITY_MISMATCH"


def test_native_agent_receipt_and_verify_evidence_negative_controls(tmp_path):
    case, checkout, helper = _native_checkout(tmp_path, "negative-controls")
    nonce = "f" * 32
    receipt, records, identity, exe = _synthetic_native_receipt(tmp_path, nonce)
    with pytest.raises(AssertionError, match="receipt is unavailable"):
        read_native_receipt(case / "other-checkout")

    swapped = json.loads(json.dumps(receipt))
    swapped["fixtures"][0]["bucket"], swapped["fixtures"][1]["bucket"] = (
        swapped["fixtures"][1]["bucket"], swapped["fixtures"][0]["bucket"],
    )
    def witness_for(value):
        return _synthetic_host_witness(
            tmp_path, nonce, value, checkout_root=checkout, exe=exe,
        )
    witness_extra = dict(
        host_witness=witness_for(swapped),
        expected_attempt_id="P1-00000001",
        expected_helper_interpreter=sys.executable,
        expected_helper_script=str(checkout / "fixture_native_agent_task.py"),
    )
    with pytest.raises(AssertionError, match="owned bucket mismatch"):
        validate_native_agent_receipt(
            swapped, adapter_kind="codex", expected_nonce=nonce,
            records=records, expected_process_identity=identity,
            expected_executables={exe}, checkout_root=checkout,
            **witness_extra,
        )
    with pytest.raises(AssertionError, match="credential persisted"):
        validate_native_agent_receipt(
            receipt, adapter_kind="codex", expected_nonce=nonce,
            records=records, expected_process_identity=identity,
            expected_executables={exe}, checkout_root=checkout,
            secrets=(receipt["fixtures"][0]["bucket"],),
            **{**witness_extra, "host_witness": witness_for(receipt)},
        )
    missing_second = json.loads(json.dumps(receipt))
    missing_second["fixtures"] = missing_second["fixtures"][:1]
    with pytest.raises(AssertionError):
        validate_native_agent_receipt(
            missing_second, adapter_kind="codex", expected_nonce=nonce,
            records=records, expected_process_identity=identity,
            expected_executables={exe}, checkout_root=checkout,
            **{**witness_extra, "host_witness": witness_for(missing_second)},
        )

    verify_records = [
        {
            "provider": "podman-compose", "namespace": None,
            "instance_id": character * 32,
        }
        for character in ("c", "d")
    ]
    prior_records = [
        {
            "provider": "podman-compose", "namespace": None,
            "instance_id": character * 32,
        }
        for character in ("e", "f")
    ]
    metadata = [
        {"index": 0, "classification": "PASS", "exit_code": 0},
        {"index": 1, "classification": "PASS", "exit_code": 0},
    ]
    first_bucket = "cg-" + "c" * 32
    second_bucket = "cg-" + "d" * 32
    _assert_native_verify_pair(
        metadata, "12", first_bucket, second_bucket,
        verify_records, prior_records,
    )
    with pytest.raises(AssertionError, match="both mandatory VERIFY checks"):
        _assert_native_verify_pair(
            metadata[:1], "1", first_bucket, None,
            verify_records, prior_records,
        )
    with pytest.raises(AssertionError, match="ordered VERIFY checks"):
        _assert_native_verify_pair(
            metadata, "1", first_bucket, second_bucket,
            verify_records, prior_records,
        )
    with pytest.raises(AssertionError, match="owned bucket mismatch"):
        _assert_native_verify_pair(
            metadata, "12", second_bucket, first_bucket,
            verify_records, prior_records,
        )


def test_native_agent_prompt_uses_numbered_sequence_without_exact_sentence():
    helper = Path("/tmp/synthetic-checkout/fixture_native_agent_task.py")
    nonce = "0123456789abcdef" * 2
    prompt, source = _native_agent_prompt(helper, nonce)
    command = shlex.join([sys.executable, str(helper), nonce])
    assert source == f'QUALIFIED = "{nonce}"\n'
    for expected in (
        "Follow these steps in order",
        "src/qualified.py",
        nonce,
        command,
        "exactly once",
        "status zero",
        "nonzero exit",
        "without retrying",
        "without editing or creating any receipt",
        "do not fabricate",
        "validated result envelope",
    ):
        assert expected in prompt
    positions = [prompt.index(f"{number}.") for number in ("1", "2", "3")]
    assert positions == sorted(positions)
    assert prompt.index("src/qualified.py") < prompt.index(command)
    assert prompt.index(command) < prompt.index("status zero")
    assert "reply with exactly" not in prompt.lower()
    assert "Fixture agent workflow completed." not in prompt


def test_source_only_completed_work_without_receipt_fails_missing_code(tmp_path):
    nonce = "1" * 32
    case, checkout, _helper = _native_checkout(
        tmp_path, "source-only-missing-receipt",
    )
    src = checkout / "src"
    src.mkdir()
    (src / "qualified.py").write_bytes(f'QUALIFIED = "{nonce}"\n'.encode("utf-8"))
    assert not (checkout / ".git" / "codegrinder-agent").exists()
    with pytest.raises(AssertionError) as missing_parent:
        _read_native_agent_receipt(checkout)
    assert missing_parent.value.code == RECEIPT_MISSING_CODE

    receipt_dir = checkout / ".git" / "codegrinder-agent"
    receipt_dir.mkdir(mode=0o700)
    with pytest.raises(AssertionError) as missing_file:
        _read_native_agent_receipt(checkout)
    assert missing_file.value.code == RECEIPT_MISSING_CODE


def test_native_agent_receipt_preserves_private_regular_json_checks(tmp_path):
    nonce = "2" * 32
    base = {
        "version": 1, "nonce": nonce, "pid": 4343, "completed": True,
        "fixtures": [], "observations": {}, "ancestry": [],
    }

    def checkout_with(label: str) -> tuple[Path, Path]:
        _case, checkout, _helper = _native_checkout(tmp_path, label)
        directory = checkout / ".git" / "codegrinder-agent"
        directory.mkdir(mode=0o700)
        path = directory / "receipt.json"
        path.write_text(json.dumps(base) + "\n", encoding="utf-8")
        path.chmod(0o600)
        return checkout, path

    checkout, path = checkout_with("receipt-valid")
    assert read_native_receipt(checkout) == base

    checkout, path = checkout_with("receipt-parent-mode")
    path.parent.chmod(0o755)
    with pytest.raises(AssertionError, match="receipt directory is not private"):
        read_native_receipt(checkout)

    checkout, path = checkout_with("receipt-mode")
    path.chmod(0o644)
    with pytest.raises(AssertionError, match="receipt is not private"):
        read_native_receipt(checkout)

    checkout, path = checkout_with("receipt-hardlink")
    os.link(path, path.with_name("second-link"))
    with pytest.raises(AssertionError, match="one link"):
        read_native_receipt(checkout)

    checkout, path = checkout_with("receipt-symlink")
    target = path.with_name("target.json")
    path.rename(target)
    path.symlink_to(target)
    with pytest.raises(AssertionError):
        read_native_receipt(checkout)

    checkout, path = checkout_with("receipt-malformed")
    path.write_text("{not-json", encoding="utf-8")
    with pytest.raises(AssertionError, match="receipt is malformed"):
        read_native_receipt(checkout)

    checkout, path = checkout_with("receipt-oversized")
    path.write_text(" " * MAX_RECEIPT_BYTES + "\n", encoding="utf-8")
    path.chmod(0o600)
    with pytest.raises(AssertionError):
        read_native_receipt(checkout)


def test_native_agent_task_transport_failure_writes_safe_failed_receipt(tmp_path):
    nonce = "3" * 32
    case, checkout, helper = _native_checkout(tmp_path, "transport-unreachable")
    _launcher, launch_command = _write_agent_launcher(
        tmp_path / "install-transport" / "bin" / "codex", helper, nonce,
    )
    closed_port = fixture_runtime_support.free_port()
    endpoint = f"http://127.0.0.1:{closed_port}"
    environment, secrets = _native_helper_environment(endpoint)
    completed = subprocess.run(
        launch_command, cwd=checkout, env=environment,
        capture_output=True, text=True, timeout=60,
    )
    assert completed.returncode == 23
    assert completed.stderr == ""
    assert not native_agent_receipt_path(checkout).exists()
    receipt = parse_helper_frame(completed.stdout)
    assert set(receipt) == {
        "version", "nonce", "pid", "completed", "fixtures",
        "observations", "ancestry", "failure_code",
    }
    assert receipt["completed"] is False
    assert receipt["failure_code"] == S3_TRANSPORT_FAILURE_CODE
    assert receipt["fixtures"] == []
    assert receipt["nonce"] == nonce
    raw = completed.stdout
    for secret in secrets:
        assert secret not in raw
    assert endpoint not in raw
    assert "Connection" not in raw
    assert "Traceback" not in raw
    for forbidden in ("OSError", "HTTPException", "RemoteDisconnected"):
        assert forbidden not in raw
    with pytest.raises(AssertionError) as transport:
        _check_native_agent_receipt(receipt)
    assert transport.value.code == S3_TRANSPORT_FAILURE_CODE
    with pytest.raises(AssertionError):
        validate_native_agent_receipt(
            receipt, adapter_kind="codex", expected_nonce=nonce,
            records=_native_records(),
            expected_process_identity={
                "pid": 1, "boot_id": _NATIVE_BOOT_ID, "start_ticks": "1",
            },
            expected_executables={str(tmp_path / "install-transport" / "bin" / "codex")},
            checkout_root=checkout,
        )


def test_native_agent_task_http_transport_failure_retains_completed_fixture(tmp_path):
    nonce = "4" * 32
    first_bucket = "cg-" + "a" * 32

    class TransportHandler(BaseHTTPRequestHandler):
        def _respond(self) -> None:
            if self.path == "/" + first_bucket:
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()
            else:
                self.wfile.write(b"NOT-HTTP\r\n\r\n")
                self.wfile.flush()

        do_PUT = _respond
        do_HEAD = _respond

        def log_message(self, format: str, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), TransportHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = server.server_address[:2]
        endpoint = f"http://{host}:{port}"
        case, checkout, helper = _native_checkout(tmp_path, "transport-http")
        _launcher, launch_command = _write_agent_launcher(
            tmp_path / "install-transport-http" / "bin" / "codex", helper, nonce,
        )
        environment, secrets = _native_helper_environment(endpoint)
        completed = subprocess.run(
            launch_command, cwd=checkout, env=environment,
            capture_output=True, text=True, timeout=60,
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    assert completed.returncode == 23
    assert not native_agent_receipt_path(checkout).exists()
    receipt = parse_helper_frame(completed.stdout)
    assert receipt["completed"] is False
    assert receipt["failure_code"] == S3_TRANSPORT_FAILURE_CODE
    assert "failure_ids" not in receipt
    assert [item["fixture_id"] for item in receipt["fixtures"]] == ["rustfs"]
    assert receipt["fixtures"][0]["create_status"] == 200
    assert receipt["fixtures"][0]["head_status"] == 200
    raw = completed.stdout
    for secret in secrets:
        assert secret not in raw
    assert "NOT-HTTP" not in raw
    with pytest.raises(AssertionError) as transport:
        _check_native_agent_receipt(receipt)
    assert transport.value.code == S3_TRANSPORT_FAILURE_CODE


def test_native_agent_task_unexpected_exception_fails_closed_without_receipt(
    tmp_path,
):
    nonce = "5" * 32
    case, checkout, helper = _native_checkout(tmp_path, "unexpected-helper")
    shadow = tmp_path / "shadow-support"
    shadow.mkdir()
    (shadow / "fixture_runtime_support.py").write_text(
        "class IndependentS3:\n"
        "    def __init__(self, *args):\n"
        "        pass\n"
        "    def create_bucket(self, bucket):\n"
        "        raise ValueError('secret-raw-helper-message')\n"
        "    def head_bucket(self, bucket):\n"
        "        raise ValueError('secret-raw-helper-message')\n",
        encoding="utf-8",
    )
    _launcher, launch_command = _write_agent_launcher(
        tmp_path / "install-unexpected" / "bin" / "codex", helper, nonce,
    )
    with _BucketResponder() as responder:
        environment, _secrets = _native_helper_environment(responder.endpoint)
        environment["PYTHONPATH"] = os.pathsep.join([
            str(shadow), environment["PYTHONPATH"],
        ])
        completed = subprocess.run(
            launch_command, cwd=checkout, env=environment,
            capture_output=True, text=True, timeout=60,
        )
        assert responder.requests == []
    assert completed.returncode == 24
    assert "secret-raw-helper-message" not in completed.stdout + completed.stderr
    assert not native_agent_receipt_path(checkout).exists()
    receipt = parse_helper_frame(completed.stdout)
    assert receipt["completed"] is False
    assert receipt["failure_code"] == FIXTURE_HELPER_EXECUTION_FAILED


def test_native_helper_frame_bounds_and_parser_rejections(tmp_path):
    nonce = "6" * 32
    payload, _records, _identity, _exe = _synthetic_native_receipt(tmp_path, nonce)
    frame = encode_helper_frame(payload)
    assert frame.startswith(FRAME_PREFIX.encode("utf-8"))
    assert frame.endswith(FRAME_SUFFIX.encode("utf-8") + b"\n")
    assert len(frame) <= MAX_FRAME_BYTES
    assert parse_helper_frame(frame) == payload
    assert parse_helper_frame(frame.decode("utf-8").rstrip("\n")) == payload
    for bad in (
        b"", b"not-a-frame\n",
        frame[:-4],
        frame.replace(FRAME_SUFFIX.encode(), b"other" + FRAME_SUFFIX.encode()),
        frame[:len(FRAME_PREFIX)] + b"{bad}" + FRAME_SUFFIX.encode() + b"\n",
        frame + b"extra\n",
        frame + frame,
        FRAME_PREFIX.encode() + b'{"version":1,' + FRAME_SUFFIX.encode() + b"\n",
    ):
        with pytest.raises(HelperFrameError):
            parse_helper_frame(bad)
    duplicate = (
        FRAME_PREFIX.encode() + b'{"version":1,"version":1}' + FRAME_SUFFIX.encode() + b"\n"
    )
    with pytest.raises(HelperFrameError):
        parse_helper_frame(duplicate)
    oversized = (
        FRAME_PREFIX.encode() + b"{" + b" " * (MAX_RECEIPT_BYTES + 1) + b"}"
        + FRAME_SUFFIX.encode() + b"\n"
    )
    with pytest.raises(HelperFrameError):
        parse_helper_frame(oversized)
    invalid_secret_payload = json.loads(json.dumps(payload))
    invalid_secret_payload["observations"]["extra"] = True
    with pytest.raises(AgentTaskError):
        encode_helper_frame(invalid_secret_payload)


def test_native_helper_unwritable_git_metadata_emits_frame_without_receipt(tmp_path):
    nonce = "7" * 32
    case, checkout, helper = _native_checkout(tmp_path, "unwritable-git")
    _launcher, launch_command = _write_agent_launcher(
        tmp_path / "install-unwritable-git" / "bin" / "codex", helper, nonce,
    )
    checkout.joinpath(".git").chmod(0o555)
    try:
        with _BucketResponder() as responder:
            environment, secrets = _native_helper_environment(responder.endpoint)
            completed = subprocess.run(
                launch_command, cwd=checkout, env=environment,
                capture_output=True, text=True, timeout=60,
            )
            assert completed.returncode == 0, completed.stderr
            assert responder.requests == [
                ("PUT", "/cg-" + "a" * 32),
                ("HEAD", "/cg-" + "a" * 32),
                ("PUT", "/cg-" + "b" * 32),
                ("HEAD", "/cg-" + "b" * 32),
            ]
        assert completed.stderr == ""
        assert not native_agent_receipt_path(checkout).exists()
        payload = parse_helper_frame(completed.stdout)
        assert payload["completed"] is True
        assert all(secret not in completed.stdout for secret in secrets)
    finally:
        checkout.joinpath(".git").chmod(0o755)
    # Host persistence runs in its own writable context.
    _write_receipt_exclusive(checkout, payload)
    assert read_native_receipt(checkout) == payload


def test_native_helper_bootstrap_import_failure_and_secret_refusal(tmp_path):
    nonce = "8" * 32
    case, checkout, helper = _native_checkout(tmp_path, "bootstrap-failure")
    shadow = tmp_path / "shadow-bootstrap"
    shadow.mkdir()
    (shadow / "fixture_runtime_support.py").write_text(
        "raise ImportError('secret-bootstrap-raw-message')\n",
        encoding="utf-8",
    )
    _launcher, launch_command = _write_agent_launcher(
        tmp_path / "install-bootstrap" / "bin" / "codex", helper, nonce,
    )
    with _BucketResponder() as responder:
        environment, secrets = _native_helper_environment(responder.endpoint)
        environment["PYTHONPATH"] = os.pathsep.join([
            str(shadow), environment["PYTHONPATH"],
        ])
        completed = subprocess.run(
            launch_command, cwd=checkout, env=environment,
            capture_output=True, text=True, timeout=60,
        )
        assert responder.requests == []
    assert completed.returncode == 24
    assert "secret-bootstrap-raw-message" not in completed.stdout + completed.stderr
    assert not native_agent_receipt_path(checkout).exists()
    payload = parse_helper_frame(completed.stdout)
    assert payload["completed"] is False
    assert payload["failure_code"] == FIXTURE_HELPER_BOOTSTRAP_FAILED
    assert "failure_ids" not in payload
    assert all(secret not in completed.stdout for secret in secrets)

    # Credentials that would enter the frame refuse emission with status 26.
    case, checkout, helper = _native_checkout(tmp_path, "secret-refusal")
    probe_env, secrets = _native_helper_environment("http://127.0.0.1:9")
    launcher, launch_command = _write_agent_launcher(
        tmp_path / secrets[0] / "bin" / "codex", helper, nonce,
    )
    with _BucketResponder() as responder:
        environment, secrets = _native_helper_environment(responder.endpoint)
        environment["PYTHONPATH"] = probe_env["PYTHONPATH"]
        # Missing export makes the failure payload contain only provenance;
        # the launcher path embeds one generated secret in ancestry.
        del environment["EDGE_ENDPOINT"]
        completed = subprocess.run(
            launch_command, cwd=checkout, env=environment,
            capture_output=True, text=True, timeout=60,
        )
        assert responder.requests == []
    assert completed.returncode == 26
    assert completed.stdout == ""
    assert completed.stderr == ""
    assert not native_agent_receipt_path(checkout).exists()


def test_native_helper_output_failure_fails_closed_without_frame(tmp_path):
    nonce = "9" * 32
    case, checkout, helper = _native_checkout(tmp_path, "output-failure")
    launcher = tmp_path / "install-output" / "bin" / "codex"
    launcher.parent.mkdir(parents=True)
    shell = os.path.realpath(shutil.which("sh") or "/bin/sh")
    shutil.copyfile(shell, launcher)
    launcher.chmod(0o755)
    wrapper = (
        "import sys\n"
        f"sys.path.insert(0, {str(checkout)!r})\n"
        "import fixture_native_agent_task as helper_module\n"
        "def fail_emit(_frame):\n"
        "    raise OSError('secret-output-raw-message')\n"
        "helper_module._emit_frame = fail_emit\n"
        "raise SystemExit(helper_module.main([sys.argv[1]]))\n"
    )
    command = [str(launcher), "-c", shlex.join([sys.executable, "-c", wrapper, nonce])]
    environment = dict(os.environ)
    environment["PYTHONPATH"] = os.pathsep.join([
        str(_ROOT / "tests"), str(_ROOT / "src"),
    ])
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    completed = subprocess.run(
        command, cwd=checkout, env=environment,
        capture_output=True, text=True, timeout=60,
    )
    assert completed.returncode == 24
    assert completed.stdout == ""
    assert "secret-output-raw-message" not in completed.stdout + completed.stderr
    assert not native_agent_receipt_path(checkout).exists()


def test_native_helper_failure_ids_for_pre_effect_guards(tmp_path):
    nonce = "a4" * 16

    def missing_rustfs_endpoint(environment):
        del environment["RUSTFS_ENDPOINT"]

    def empty_edge_region(environment):
        environment["EDGE_REGION"] = ""

    def ordered_multiple(environment):
        del environment["RUSTFS_SECRET_KEY"]
        environment["EDGE_ACCESS_KEY"] = ""
        environment["CODEGRINDER_FIXTURE_PROBE_MARKER"] = "1"

    def probe_control(environment):
        environment["CODEGRINDER_FIXTURE_PROBE_MARKER"] = "1"

    def artifact_directory(environment):
        environment[CHECK_ARTIFACT_DIR_ENV] = "/tmp/not-allowed"

    def duplicate_bucket(environment):
        environment["EDGE_BUCKET"] = environment["RUSTFS_BUCKET"]

    def unexpected_export(environment):
        environment["RUSTFS_EXTRA"] = "1"

    cases = (
        ("missing-export", missing_rustfs_endpoint, ["RUSTFS_ENDPOINT_MISSING"], False),
        ("empty-export", empty_edge_region, ["EDGE_REGION_EMPTY"], False),
        (
            "ordered-multiple", ordered_multiple,
            [
                "RUSTFS_SECRET_KEY_MISSING",
                "EDGE_ACCESS_KEY_EMPTY",
                "PROBE_CONTROL_PRESENT",
            ],
            False,
        ),
        ("probe-control", probe_control, ["PROBE_CONTROL_PRESENT"], False),
        (
            "artifact-directory", artifact_directory,
            ["ARTIFACT_DIRECTORY_PRESENT"], False,
        ),
        ("duplicate-bucket", duplicate_bucket, ["BUCKETS_NOT_DISTINCT"], False),
        (
            "unexpected-export", unexpected_export,
            ["UNEXPECTED_FIXTURE_EXPORT"], False,
        ),
        (
            "absent-ancestry", lambda _environment: None,
            ["INSTALLED_AGENT_ANCESTRY_NOT_ESTABLISHED"], True,
        ),
    )
    with _BucketResponder() as responder:
        for label, mutate, expected_ids, direct in cases:
            case, checkout, helper = _native_checkout(tmp_path, f"guard-{label}")
            environment, secrets = _native_helper_environment(responder.endpoint)
            mutate(environment)
            if direct:
                command = [sys.executable, str(helper), nonce]
            else:
                _launcher, command = _write_agent_launcher(
                    tmp_path / f"install-{label}" / "bin" / "codex",
                    helper, nonce,
                )
            completed = subprocess.run(
                command, cwd=checkout, env=environment,
                capture_output=True, text=True, timeout=60,
            )
            assert completed.returncode == 23, label
            assert completed.stderr == "", label
            assert responder.requests == [], label
            assert not native_agent_receipt_path(checkout).exists(), label
            payload = parse_helper_frame(completed.stdout)
            assert payload["completed"] is False, label
            assert payload["failure_code"] == FIXTURE_VALIDATION_FAILED, label
            assert payload["failure_ids"] == expected_ids, label
            for secret in secrets:
                assert secret not in completed.stdout + completed.stderr, label


def test_native_helper_failure_ids_distinguish_incomplete_argv_and_credential_match(
    tmp_path,
):
    nonce = "b4" * 16
    with _BucketResponder() as responder:
        for mode, expected_ids in (
            ("incomplete", ["ARGV_INSPECTION_INCOMPLETE"]),
            ("empty", ["ARGV_INSPECTION_INCOMPLETE"]),
            ("unterminated", ["ARGV_INSPECTION_INCOMPLETE"]),
            ("credential", ["CREDENTIAL_IN_ARGV"]),
        ):
            case, checkout, helper = _native_checkout(tmp_path, f"argv-{mode}")
            launcher = tmp_path / f"install-argv-{mode}" / "bin" / "codex"
            launcher.parent.mkdir(parents=True)
            shell = os.path.realpath(shutil.which("sh") or "/bin/sh")
            shutil.copyfile(shell, launcher)
            launcher.chmod(0o755)
            wrapper = (
                "import io, os, sys\n"
                f"sys.path.insert(0, {str(checkout)!r})\n"
                "import fixture_native_agent_task as helper_module\n"
                f"mode = {mode!r}\n"
                "if mode == 'incomplete':\n"
                "    helper_module._proc_cmdline_raw = lambda pid: (b'', False)\n"
                "elif mode in ('empty', 'unterminated'):\n"
                "    import builtins\n"
                "    real_open = builtins.open\n"
                "    payload = b'' if mode == 'empty' else b'python3\\0helper'\n"
                "    def fake_open(path, *args, **kwargs):\n"
                "        text = str(path)\n"
                "        if text.startswith('/proc/') and text.endswith('/cmdline'):\n"
                "            return io.BytesIO(payload)\n"
                "        return real_open(path, *args, **kwargs)\n"
                "    helper_module.open = fake_open\n"
                "else:\n"
                "    original = helper_module._proc_cmdline_raw\n"
                "    injected = os.environ['RUSTFS_ACCESS_KEY'].encode('utf-8')\n"
                "    def raw_with_secret(pid):\n"
                "        raw, _complete = original(pid)\n"
                "        return raw + b'\\0' + injected + b'\\0', True\n"
                "    helper_module._proc_cmdline_raw = raw_with_secret\n"
                "raise SystemExit(helper_module.main([sys.argv[1]]))\n"
            )
            command = [
                str(launcher), "-c",
                shlex.join([sys.executable, "-c", wrapper, nonce]),
            ]
            environment, secrets = _native_helper_environment(responder.endpoint)
            completed = subprocess.run(
                command, cwd=checkout, env=environment,
                capture_output=True, text=True, timeout=60,
            )
            assert completed.returncode == 23, mode
            assert completed.stderr == "", mode
            assert responder.requests == [], mode
            assert not native_agent_receipt_path(checkout).exists(), mode
            payload = parse_helper_frame(completed.stdout)
            assert payload["completed"] is False, mode
            assert payload["failure_code"] == FIXTURE_VALIDATION_FAILED, mode
            assert payload["failure_ids"] == expected_ids, mode
            for secret in secrets:
                assert secret not in completed.stdout + completed.stderr, mode


def test_native_helper_per_fixture_failure_ids_and_payload_fallback(tmp_path):
    nonce = "c4" * 16
    with _BucketResponder() as responder:
        for label, mutate, failure_code, expected_ids in (
            (
                "endpoint-invalid",
                lambda environment: environment.__setitem__(
                    "RUSTFS_ENDPOINT", "not-a-url",
                ),
                "FIXTURE_ENDPOINT_INVALID",
                ["RUSTFS_ENDPOINT_INVALID"],
            ),
            (
                "bucket-invalid",
                lambda environment: environment.__setitem__(
                    "RUSTFS_BUCKET", "not-cg",
                ),
                FIXTURE_VALIDATION_FAILED,
                ["RUSTFS_BUCKET_INVALID"],
            ),
        ):
            case, checkout, helper = _native_checkout(tmp_path, f"check-{label}")
            _launcher, command = _write_agent_launcher(
                tmp_path / f"install-check-{label}" / "bin" / "codex",
                helper, nonce,
            )
            environment, secrets = _native_helper_environment(responder.endpoint)
            mutate(environment)
            completed = subprocess.run(
                command, cwd=checkout, env=environment,
                capture_output=True, text=True, timeout=60,
            )
            assert completed.returncode == 23, label
            assert completed.stderr == "", label
            assert responder.requests == [], label
            assert not native_agent_receipt_path(checkout).exists(), label
            payload = parse_helper_frame(completed.stdout)
            assert payload["completed"] is False, label
            assert payload["failure_code"] == failure_code, label
            assert payload["failure_ids"] == expected_ids, label
            for secret in secrets:
                assert secret not in completed.stdout + completed.stderr, label

        # A frame construction failure falls back only to PAYLOAD_VALIDATION_FAILED.
        case, checkout, helper = _native_checkout(tmp_path, "fallback-once")
        launcher = tmp_path / "install-fallback" / "bin" / "codex"
        launcher.parent.mkdir(parents=True)
        shell = os.path.realpath(shutil.which("sh") or "/bin/sh")
        shutil.copyfile(shell, launcher)
        launcher.chmod(0o755)
        wrapper = (
            "import sys\n"
            f"sys.path.insert(0, {str(checkout)!r})\n"
            "import fixture_native_agent_task as helper_module\n"
            "real_encode = helper_module.encode_helper_frame\n"
            "state = {'calls': 0}\n"
            "def flaky(payload):\n"
            "    state['calls'] += 1\n"
            "    if state['calls'] == 1:\n"
            "        raise OSError('secret-fallback-encode-message')\n"
            "    return real_encode(payload)\n"
            "helper_module.encode_helper_frame = flaky\n"
            "raise SystemExit(helper_module.main([sys.argv[1]]))\n"
        )
        command = [
            str(launcher), "-c",
            shlex.join([sys.executable, "-c", wrapper, nonce]),
        ]
        environment, secrets = _native_helper_environment(responder.endpoint)
        del environment["EDGE_ENDPOINT"]
        completed = subprocess.run(
            command, cwd=checkout, env=environment,
            capture_output=True, text=True, timeout=60,
        )
        assert completed.returncode == 24
        assert responder.requests == []
        assert not native_agent_receipt_path(checkout).exists()
        payload = parse_helper_frame(completed.stdout)
        assert payload["completed"] is False
        assert payload["failure_code"] == FIXTURE_VALIDATION_FAILED
        assert payload["failure_ids"] == ["PAYLOAD_VALIDATION_FAILED"]
        assert "secret-fallback-encode-message" not in completed.stdout + completed.stderr
        for secret in secrets:
            assert secret not in completed.stdout + completed.stderr

        # If the fallback cannot be emitted either, no partial frame is written.
        case, checkout, helper = _native_checkout(tmp_path, "fallback-twice")
        launcher = tmp_path / "install-fallback-twice" / "bin" / "codex"
        launcher.parent.mkdir(parents=True)
        shutil.copyfile(shell, launcher)
        launcher.chmod(0o755)
        wrapper = (
            "import sys\n"
            f"sys.path.insert(0, {str(checkout)!r})\n"
            "import fixture_native_agent_task as helper_module\n"
            "def fail_encode(_payload):\n"
            "    raise OSError('secret-fallback-twice-message')\n"
            "helper_module.encode_helper_frame = fail_encode\n"
            "raise SystemExit(helper_module.main([sys.argv[1]]))\n"
        )
        command = [
            str(launcher), "-c",
            shlex.join([sys.executable, "-c", wrapper, nonce]),
        ]
        environment, _secrets = _native_helper_environment(responder.endpoint)
        del environment["EDGE_ENDPOINT"]
        completed = subprocess.run(
            command, cwd=checkout, env=environment,
            capture_output=True, text=True, timeout=60,
        )
        assert completed.returncode == 24
        assert completed.stdout == ""
        assert completed.stderr == ""
        assert responder.requests == []
        assert not native_agent_receipt_path(checkout).exists()


def _write_native_stream(path: Path, events: list[dict] | str) -> Path:
    if isinstance(events, str):
        text = events
    else:
        text = "".join(json.dumps(event, sort_keys=True) + "\n" for event in events)
    path.write_text(text, encoding="utf-8")
    path.chmod(0o600)
    return path


def _native_coding_result(
    path: Path, *, attempt_id: str = "P1-00000001",
    adapter: str = "codex", model: str = "gpt-6-sol",
) -> CodingResult:
    return CodingResult(
        pr_id="P1", phase="code", adapter=adapter, model=model,
        status="COMPLETED", exit_code=0, duration_seconds=0.5,
        event_count=5, tool_calls=2, failed_tools=0, session_id=None,
        stdout_path=str(path), stderr_path="", progress_path="",
        attempt_id=attempt_id, final_report_path="", final_report_sha256="",
    )


def _codex_helper_events(
    command: str, output: object, *,
    terminal_kind: str = "item.completed",
    status: str = "completed",
    exit_code: object = 0,
    include_start: bool = True,
    include_terminal: bool = True,
    extra_events: list[dict] | None = None,
    output_key: str = "output",
    aggregated: object = None,
    cwd: str | None = None,
) -> list[dict]:
    events = [{"type": "thread.started", "thread_id": "thread-1"}]
    start_item: dict = {
        "id": "cmd-1", "type": "command_execution", "command": command,
    }
    if cwd is not None:
        start_item["cwd"] = cwd
    if include_start:
        events.append({"type": "item.started", "item": start_item})
    if extra_events:
        events.extend(extra_events)
    if include_terminal:
        terminal_item = {
            "id": "cmd-1", "type": "command_execution",
            "command": command, "status": status,
        }
        if exit_code is not None:
            terminal_item["exit_code"] = exit_code
        if output is not None:
            terminal_item[output_key] = output
        if aggregated is not None:
            terminal_item["aggregated_output"] = aggregated
        if cwd is not None:
            terminal_item["cwd"] = cwd
        events.append({"type": terminal_kind, "item": terminal_item})
    events.extend([
        {"type": "item.completed", "item": {
            "type": "agent_message", "text": "Completed the bounded task.",
        }},
        {"type": "turn.completed", "usage": {}},
    ])
    return events


def _pi_helper_events(
    command: str,
    output: object,
    *,
    is_error: bool = False,
    structured: dict | None | bool = True,
    include_start: bool = True,
    include_end: bool = True,
    updates: list[dict] | None = None,
    result_override: object = None,
    assistant_text: str = "Completed the bounded task.",
    extra_events: list[dict] | None = None,
) -> list[dict]:
    events = [
        {"type": "session", "id": "session-1"},
        {"type": "agent_start"},
    ]
    if include_start:
        events.append({
            "type": "tool_execution_start", "toolCallId": "call-1",
            "toolName": "bash", "args": {"command": command},
        })
    if updates:
        events.extend(updates)
    if extra_events:
        events.extend(extra_events)
    if include_end:
        if result_override is not None:
            result = result_override
        elif isinstance(output, dict):
            result = output
        else:
            result: dict = {
                "content": [{"type": "text", "text": str(output)}],
                "details": {},
            }
            if structured is True:
                result["structuredContent"] = {
                    "output": str(output), "truncated": False,
                    "exit_code": 0 if not is_error else 1,
                    "wall_time_seconds": 0.1,
                }
            elif isinstance(structured, dict):
                result["structuredContent"] = structured
        events.append({
            "type": "tool_execution_end", "toolCallId": "call-1",
            "toolName": "bash", "result": result, "isError": is_error,
        })
    events.extend([
        {"type": "message_end", "message": {
            "role": "assistant", "content": [{"type": "text", "text": assistant_text}],
            "stopReason": "stop", "provider": "deepseek", "model": "deepseek-flash",
        }},
        {"type": "agent_settled", "aborted": False},
    ])
    return events


def _valid_native_frame_payload(tmp_path: Path, nonce: str) -> dict:
    payload, _records, _identity, _exe = _synthetic_native_receipt(tmp_path, nonce)
    return payload


def _failed_helper_payload(
    tmp_path: Path, nonce: str, failure_ids: list[str], *,
    failure_code: str = FIXTURE_VALIDATION_FAILED,
) -> dict:
    payload = json.loads(json.dumps(_valid_native_frame_payload(tmp_path, nonce)))
    payload["completed"] = False
    payload["fixtures"] = []
    payload["failure_code"] = failure_code
    payload["failure_ids"] = list(failure_ids)
    return payload


def test_native_collector_valid_codex_and_pi_terminal_shapes(tmp_path):
    nonce = "a1" * 16
    expected_command = _native_helper_command(tmp_path / "helper.py", nonce)
    payload = _valid_native_frame_payload(tmp_path, nonce)
    frame_text = encode_helper_frame(payload).decode("utf-8")
    identity = {
        "adapter": "codex", "model": "gpt-6-sol", "reasoning_effort": "high",
    }
    for command in (
        expected_command,
        shlex.join(["bash", "-lc", expected_command]),
        shlex.join(["/bin/bash", "-lc", expected_command]),
    ):
        stream = _write_native_stream(
            tmp_path / "codex.stdout",
            _codex_helper_events(command, frame_text, cwd=str(tmp_path)),
        )
        result = _native_coding_result(stream)
        evidence = _collect_native_helper_evidence(
            result, adapter_kind="codex", attempt_id=result.attempt_id,
            expected_command=expected_command, expected_nonce=nonce,
            checkout_root=tmp_path, expected_identity=identity,
        )
        assert evidence.evidence_complete is True
        assert evidence.match_count == "ONE"
        assert evidence.terminal_outcome == "SUCCESS"
        assert evidence.terminal_exit_code == 0
        assert evidence.payload == payload
        assert evidence.helper_failure_code is None

    pi_identity = {
        "adapter": "pi", "provider": "deepseek",
        "model": "deepseek-flash", "reasoning_effort": "high",
    }
    pi_stream = _write_native_stream(
        tmp_path / "pi.stdout",
        _pi_helper_events(expected_command, frame_text),
    )
    pi_result = _native_coding_result(
        pi_stream, adapter="pi", model="deepseek-flash",
    )
    pi_evidence = _collect_native_helper_evidence(
        pi_result, adapter_kind="pi", attempt_id=pi_result.attempt_id,
        expected_command=expected_command, expected_nonce=nonce,
        checkout_root=tmp_path, expected_identity=pi_identity,
    )
    assert pi_evidence.evidence_complete is True
    assert pi_evidence.match_count == "ONE"
    assert pi_evidence.terminal_outcome == "SUCCESS"
    assert pi_evidence.terminal_exit_code == 0
    assert pi_evidence.payload == payload

    # Installed Pi fallback when structuredContent is absent: isError false
    # establishes successful child exit under the built-in bash semantics.
    fallback_stream = _write_native_stream(
        tmp_path / "pi-fallback.stdout",
        _pi_helper_events(expected_command, frame_text, structured=False),
    )
    fallback_result = _native_coding_result(
        fallback_stream, adapter="pi", model="deepseek-flash",
    )
    fallback = _collect_native_helper_evidence(
        fallback_result, adapter_kind="pi", attempt_id=fallback_result.attempt_id,
        expected_command=expected_command, expected_nonce=nonce,
        checkout_root=tmp_path, expected_identity=pi_identity,
    )
    assert fallback.match_count == "ONE"
    assert fallback.terminal_outcome == "SUCCESS"
    assert fallback.terminal_exit_code is None
    assert fallback.payload == payload


def test_native_collector_rejects_missing_unrelated_narration_and_retries(tmp_path):
    nonce = "b1" * 16
    expected_command = _native_helper_command(tmp_path / "helper.py", nonce)
    payload = _valid_native_frame_payload(tmp_path, nonce)
    frame_text = encode_helper_frame(payload).decode("utf-8")
    codex_identity = {
        "adapter": "codex", "model": "gpt-6-sol", "reasoning_effort": "high",
    }
    # A completed report/source edit with no helper command, while narration
    # and an unrelated command contain receipt-like frame text.
    unrelated = {
        "type": "item.completed", "item": {
            "id": "edit-1", "type": "file_change", "status": "completed",
        },
    }
    other_command = {
        "type": "item.started", "item": {
            "id": "cmd-2", "type": "command_execution",
            "command": "printf '%s' " + shlex.quote(frame_text),
        },
    }
    other_command_end = {
        "type": "item.completed", "item": {
            "id": "cmd-2", "type": "command_execution",
            "command": other_command["item"]["command"],
            "status": "completed", "exit_code": 0, "output": frame_text,
        },
    }
    events = [
        {"type": "thread.started", "thread_id": "t"},
        unrelated,
        other_command,
        other_command_end,
        {"type": "item.completed", "item": {
            "type": "agent_message", "text": frame_text + "\\nDone",
        }},
        {"type": "turn.completed", "usage": {}},
    ]
    stream = _write_native_stream(tmp_path / "missing.stdout", events)
    result = _native_coding_result(stream)
    evidence = _collect_native_helper_evidence(
        result, adapter_kind="codex", attempt_id=result.attempt_id,
        expected_command=expected_command, expected_nonce=nonce,
        checkout_root=tmp_path, expected_identity=codex_identity,
    )
    assert evidence.evidence_complete is True
    assert evidence.match_count == "ZERO"
    assert evidence.terminal_outcome == "UNKNOWN"
    assert evidence.payload is None

    # Wrong nonce, extra shell concatenation and unsupported wrapper do not match.
    for bad_command in (
        expected_command.replace(nonce, "c" * 32),
        expected_command + " && true",
        shlex.join(["bash", "-c", expected_command]),
        shlex.join(["sh", "-lc", expected_command]),
        shlex.join([sys.executable, str(tmp_path / "modified_helper.py"), nonce]),
    ):
        bad_stream = _write_native_stream(
            tmp_path / "bad-command.stdout",
            _codex_helper_events(bad_command, frame_text),
        )
        bad_result = _native_coding_result(bad_stream)
        bad = _collect_native_helper_evidence(
            bad_result, adapter_kind="codex", attempt_id=bad_result.attempt_id,
            expected_command=expected_command, expected_nonce=nonce,
            checkout_root=tmp_path, expected_identity=codex_identity,
        )
        assert bad.evidence_complete is True
        assert bad.match_count == "ZERO"
        assert bad.payload is None

    # Failure followed by success is still two complete helper executions.
    retry_events = _codex_helper_events(expected_command, "failed", status="failed", exit_code=1)
    retry_events = retry_events[:-2] + [
        {"type": "item.started", "item": {
            "id": "cmd-2", "type": "command_execution",
            "command": expected_command,
        }},
        {"type": "item.completed", "item": {
            "id": "cmd-2", "type": "command_execution",
            "command": expected_command, "status": "completed",
            "exit_code": 0, "output": frame_text,
        }},
        retry_events[-2], retry_events[-1],
    ]
    retry_stream = _write_native_stream(tmp_path / "retry.stdout", retry_events)
    retry_result = _native_coding_result(retry_stream)
    retry = _collect_native_helper_evidence(
        retry_result, adapter_kind="codex", attempt_id=retry_result.attempt_id,
        expected_command=expected_command, expected_nonce=nonce,
        checkout_root=tmp_path, expected_identity=codex_identity,
    )
    assert retry.evidence_complete is True
    assert retry.match_count == "MULTIPLE"
    assert retry.payload is None


def test_native_collector_updates_and_terminal_contradictions(tmp_path):
    nonce = "c1" * 16
    expected_command = _native_helper_command(tmp_path / "helper.py", nonce)
    payload = _valid_native_frame_payload(tmp_path, nonce)
    frame_text = encode_helper_frame(payload).decode("utf-8")
    codex_identity = {
        "adapter": "codex", "model": "gpt-6-sol", "reasoning_effort": "high",
    }
    # Pi updates carry receipt-like text but never count as executions or results.
    update = {
        "type": "tool_execution_update", "toolCallId": "call-1",
        "toolName": "bash", "args": {"command": expected_command},
        "partialResult": {"content": [{"type": "text", "text": frame_text}]},
    }
    pi_stream = _write_native_stream(
        tmp_path / "pi-update.stdout",
        _pi_helper_events(expected_command, frame_text, updates=[update]),
    )
    pi_result = _native_coding_result(pi_stream, adapter="pi", model="deepseek-flash")
    pi_identity = {
        "adapter": "pi", "provider": "deepseek",
        "model": "deepseek-flash", "reasoning_effort": "high",
    }
    evidence = _collect_native_helper_evidence(
        pi_result, adapter_kind="pi", attempt_id=pi_result.attempt_id,
        expected_command=expected_command, expected_nonce=nonce,
        checkout_root=tmp_path, expected_identity=pi_identity,
    )
    assert evidence.match_count == "ONE"
    assert evidence.terminal_outcome == "SUCCESS"
    assert evidence.payload == payload

    cases = [
        ("missing-exit", _codex_helper_events(expected_command, frame_text, exit_code=None), "UNKNOWN", None),
        ("nonzero", _codex_helper_events(expected_command, "failed", status="failed", exit_code=1), "FAILURE", 1),
        ("failed-success-frame", _codex_helper_events(expected_command, frame_text, status="failed", exit_code=1), "FAILURE", 1),
        ("output-mismatch", _codex_helper_events(expected_command, frame_text, aggregated="different"), "UNKNOWN", None),
    ]
    for label, events, outcome, exit_code in cases:
        stream = _write_native_stream(tmp_path / f"{label}.stdout", events)
        result = _native_coding_result(stream)
        collected = _collect_native_helper_evidence(
            result, adapter_kind="codex", attempt_id=result.attempt_id,
            expected_command=expected_command, expected_nonce=nonce,
            checkout_root=tmp_path, expected_identity=codex_identity,
        )
        assert collected.terminal_outcome == outcome, label
        if exit_code is not None:
            assert collected.terminal_exit_code == exit_code
        if label == "failed-success-frame":
            assert collected.reason_code == "FIXTURE_NATIVE_EVIDENCE_AMBIGUOUS"

    # Pi contradictory numeric exits and truncated results are rejected.
    pi_failures = [
        (_pi_helper_events(expected_command, frame_text, is_error=False,
                           structured={"output": frame_text, "truncated": False,
                                       "exit_code": 1}), "UNKNOWN"),
        (_pi_helper_events(expected_command, frame_text, is_error=True,
                           structured={"output": frame_text, "truncated": False,
                                       "exit_code": 0}), "UNKNOWN"),
        (_pi_helper_events(expected_command, frame_text, is_error=False,
                           structured={"output": frame_text, "truncated": True,
                                       "exit_code": 0}), "UNKNOWN"),
        (_pi_helper_events(expected_command, frame_text, is_error=False,
                           structured={"output": frame_text,
                                       "exit_code": "0"}), "UNKNOWN"),
        (_pi_helper_events(expected_command, frame_text, is_error=True), "FAILURE"),
    ]
    for index, (events, outcome) in enumerate(pi_failures):
        stream = _write_native_stream(tmp_path / f"pi-bad-{index}.stdout", events)
        result = _native_coding_result(stream, adapter="pi", model="deepseek-flash")
        collected = _collect_native_helper_evidence(
            result, adapter_kind="pi", attempt_id=result.attempt_id,
            expected_command=expected_command, expected_nonce=nonce,
            checkout_root=tmp_path, expected_identity=pi_identity,
        )
        assert collected.terminal_outcome == outcome, index
        assert collected.payload is None
        if index == 4:
            # Correlated failure frame carries the allowlisted safe code only.
            assert collected.helper_failure_code == FIXTURE_VALIDATION_FAILED or collected.helper_failure_code is None


def test_native_collector_rejects_incomplete_malformed_and_oversized_streams(tmp_path):
    nonce = "d1" * 16
    expected_command = _native_helper_command(tmp_path / "helper.py", nonce)
    payload = _valid_native_frame_payload(tmp_path, nonce)
    frame_text = encode_helper_frame(payload).decode("utf-8")
    identity = {
        "adapter": "codex", "model": "gpt-6-sol", "reasoning_effort": "high",
    }
    base_events = _codex_helper_events(expected_command, frame_text)

    cases = [
        ("missing-terminal", base_events[:-1]),
        ("missing-command-terminal", [e for e in base_events if not (
            isinstance(e.get("item"), dict)
            and e["item"].get("type") == "command_execution"
            and e["type"] == "item.completed"
        )]),
    ]
    for label, events in cases:
        stream = _write_native_stream(tmp_path / f"{label}.stdout", events)
        result = _native_coding_result(stream)
        collected = _collect_native_helper_evidence(
            result, adapter_kind="codex", attempt_id=result.attempt_id,
            expected_command=expected_command, expected_nonce=nonce,
            checkout_root=tmp_path, expected_identity=identity,
        )
        assert collected.evidence_complete is False
        assert collected.match_count == "UNKNOWN"
        assert collected.payload is None

    valid_text = "".join(json.dumps(e) + "\n" for e in base_events)
    raw_cases = {
        "empty": "",
        "no-newline": valid_text.rstrip("\n"),
        "truncated": valid_text[:-12],
        "malformed": valid_text.replace('"thread.started"', '"thread.started"', 1) + "{bad\n",
        "duplicate-json": '{"type":"thread.started","type":"thread.started"}\n',
        "no-tool": json.dumps({"type": "thread.started"}) + "\n",
    }
    for label, text in raw_cases.items():
        stream = _write_native_stream(tmp_path / f"raw-{label}.stdout", text)
        result = _native_coding_result(stream)
        collected = _collect_native_helper_evidence(
            result, adapter_kind="codex", attempt_id=result.attempt_id,
            expected_command=expected_command, expected_nonce=nonce,
            checkout_root=tmp_path, expected_identity=identity,
        )
        assert collected.evidence_complete is False, label
        assert collected.match_count == "UNKNOWN", label

    # Unsafe modes, symlinks and bounds fail closed as incomplete evidence.
    nonprivate = _write_native_stream(tmp_path / "nonprivate.stdout", base_events)
    nonprivate.chmod(0o644)
    link = tmp_path / "link.stdout"
    link.symlink_to(nonprivate)
    for path in (nonprivate, link, tmp_path / "missing.stdout"):
        result = _native_coding_result(path)
        collected = _collect_native_helper_evidence(
            result, adapter_kind="codex", attempt_id=result.attempt_id,
            expected_command=expected_command, expected_nonce=nonce,
            checkout_root=tmp_path, expected_identity=identity,
        )
        assert collected.evidence_complete is False
        assert collected.match_count == "UNKNOWN"

    oversized_line = _write_native_stream(
        tmp_path / "oversized-line.stdout",
        json.dumps({"type": "item.completed", "pad": "x" * (4 * 1024 * 1024)}) + "\n",
    )
    result = _native_coding_result(oversized_line)
    assert _collect_native_helper_evidence(
        result, adapter_kind="codex", attempt_id=result.attempt_id,
        expected_command=expected_command, expected_nonce=nonce,
        checkout_root=tmp_path, expected_identity=identity,
    ).match_count == "UNKNOWN"

    sparse = tmp_path / "oversized-stream.stdout"
    with sparse.open("wb") as handle:
        handle.truncate(128 * 1024 * 1024 + 1)
    sparse.chmod(0o600)
    result = _native_coding_result(sparse)
    assert _collect_native_helper_evidence(
        result, adapter_kind="codex", attempt_id=result.attempt_id,
        expected_command=expected_command, expected_nonce=nonce,
        checkout_root=tmp_path, expected_identity=identity,
    ).match_count == "UNKNOWN"

    # Wrong attempt, adapter/model, represented cwd and modified helper binding.
    valid = _write_native_stream(tmp_path / "valid.stdout", base_events)
    wrong_attempt = _native_coding_result(valid)
    assert _collect_native_helper_evidence(
        wrong_attempt, adapter_kind="codex", attempt_id="P1-00000002",
        expected_command=expected_command, expected_nonce=nonce,
        checkout_root=tmp_path, expected_identity=identity,
    ).evidence_complete is False
    wrong_cwd = _write_native_stream(
        tmp_path / "wrong-cwd.stdout",
        _codex_helper_events(expected_command, frame_text, cwd=str(tmp_path / "elsewhere")),
    )
    result = _native_coding_result(wrong_cwd)
    wrong = _collect_native_helper_evidence(
        result, adapter_kind="codex", attempt_id=result.attempt_id,
        expected_command=expected_command, expected_nonce=nonce,
        checkout_root=tmp_path, expected_identity=identity,
    )
    assert wrong.evidence_complete is False
    assert wrong.match_count == "UNKNOWN"


def test_native_collector_failure_payloads_and_host_persistence_boundaries(tmp_path, monkeypatch):
    nonce = "e1" * 16
    expected_command = _native_helper_command(tmp_path / "helper.py", nonce)
    payload = _valid_native_frame_payload(tmp_path, nonce)
    identity = {
        "adapter": "codex", "model": "gpt-6-sol", "reasoning_effort": "high",
    }
    failed_payload = dict(payload)
    failed_payload["completed"] = False
    failed_payload["failure_code"] = S3_TRANSPORT_FAILURE_CODE
    failed_payload["fixtures"] = []
    failed_frame = encode_helper_frame(failed_payload).decode("utf-8")
    failed_stream = _write_native_stream(
        tmp_path / "failed.stdout",
        _codex_helper_events(expected_command, failed_frame, status="failed", exit_code=23),
    )
    failed_result = _native_coding_result(failed_stream)
    failed = _collect_native_helper_evidence(
        failed_result, adapter_kind="codex", attempt_id=failed_result.attempt_id,
        expected_command=expected_command, expected_nonce=nonce,
        checkout_root=tmp_path, expected_identity=identity,
    )
    assert failed.match_count == "ONE"
    assert failed.terminal_outcome == "FAILURE"
    assert failed.terminal_exit_code == 23
    assert failed.helper_failure_code == S3_TRANSPORT_FAILURE_CODE
    assert failed.payload is None
    with pytest.raises(AssertionError) as failure:
        _require_native_helper_success(
            failed, adapter_kind="codex",
            expected_process_identity={"pid": 1, "boot_id": "b", "start_ticks": "1"},
        )
    assert failure.value.code == S3_TRANSPORT_FAILURE_CODE
    assert failure.value.native_evidence["host_persistence"] == "NOT_ATTEMPTED"

    # Wrong nonce in the frame rejects the success payload.
    wrong_nonce_payload = dict(payload)
    wrong_nonce_payload["nonce"] = "f" * 32
    wrong_nonce_frame = encode_helper_frame(wrong_nonce_payload).decode("utf-8")
    wrong_stream = _write_native_stream(
        tmp_path / "wrong-nonce.stdout",
        _codex_helper_events(expected_command, wrong_nonce_frame),
    )
    wrong_result = _native_coding_result(wrong_stream)
    wrong = _collect_native_helper_evidence(
        wrong_result, adapter_kind="codex", attempt_id=wrong_result.attempt_id,
        expected_command=expected_command, expected_nonce=nonce,
        checkout_root=tmp_path, expected_identity=identity,
    )
    assert wrong.payload is None
    assert wrong.terminal_outcome == "UNKNOWN"

    # Host persistence succeeds privately and refuses preexisting receipts.
    case, checkout, helper = _native_checkout(tmp_path, "host-persist")
    evidence = NativeHelperEvidence(
        True, "ONE", "SUCCESS", 0, None, payload, None,
    )
    _assert_native_no_preexisting_receipt(
        checkout, evidence=None, adapter_kind="codex",
        expected_process_identity={},
    )
    stored = _persist_native_agent_receipt(
        checkout, payload, evidence=evidence, adapter_kind="codex",
        expected_process_identity={},
    )
    assert stored == payload
    receipt_file = native_agent_receipt_path(checkout)
    assert receipt_file.stat().st_mode & 0o077 == 0
    assert receipt_file.parent.stat().st_mode & 0o077 == 0
    assert receipt_file.stat().st_nlink == 1
    before = receipt_file.read_bytes()
    with pytest.raises(AssertionError) as preexisting:
        _assert_native_no_preexisting_receipt(
            checkout, evidence=evidence, adapter_kind="codex",
            expected_process_identity={},
        )
    assert preexisting.value.code == "FIXTURE_NATIVE_EVIDENCE_AMBIGUOUS"
    assert receipt_file.read_bytes() == before

    # Host write failures are environmental persistence failures, with no retry.
    case, checkout, helper = _native_checkout(tmp_path, "host-write-fail")
    calls = []
    def fail_write(*args, **kwargs):
        calls.append(args)
        raise OSError("secret-host-write-error")
    monkeypatch.setattr(
        "test_fixture_verify_e2e._write_receipt_exclusive", fail_write,
    )
    with pytest.raises(AssertionError) as write_failure:
        _persist_native_agent_receipt(
            checkout, payload, evidence=evidence, adapter_kind="codex",
            expected_process_identity={},
        )
    assert write_failure.value.code == "FIXTURE_HOST_PERSISTENCE_FAILED"
    assert write_failure.value.native_evidence["host_persistence"] == "FAILED"
    assert len(calls) == 1
    assert not native_agent_receipt_path(checkout).exists()
    assert "secret-host-write-error" not in str(write_failure.value)


def test_native_collector_failed_frames_transfer_ordered_ids_without_admission(
    tmp_path,
):
    nonce = "d4" * 16
    expected_command = _native_helper_command(tmp_path / "helper.py", nonce)
    expected_ids = ("RUSTFS_ENDPOINT_MISSING", "PROBE_CONTROL_PRESENT")
    failed_payload = _failed_helper_payload(tmp_path, nonce, list(expected_ids))
    failed_frame = encode_helper_frame(failed_payload).decode("utf-8")
    codex_identity = {
        "adapter": "codex", "model": "gpt-6-sol", "reasoning_effort": "high",
    }
    codex_cases = (
        (
            "item.failed",
            _codex_helper_events(
                expected_command, failed_frame,
                terminal_kind="item.failed", status="failed", exit_code=23,
            ),
            23,
        ),
        (
            "no-exit",
            _codex_helper_events(
                expected_command, failed_frame,
                terminal_kind="item.failed", status="failed", exit_code=None,
            ),
            None,
        ),
    )
    for label, events, expected_exit in codex_cases:
        stream = _write_native_stream(tmp_path / f"failed-{label}.stdout", events)
        result = _native_coding_result(stream)
        evidence = _collect_native_helper_evidence(
            result, adapter_kind="codex", attempt_id=result.attempt_id,
            expected_command=expected_command, expected_nonce=nonce,
            checkout_root=tmp_path, expected_identity=codex_identity,
        )
        assert evidence.evidence_complete is True, label
        assert evidence.match_count == "ONE", label
        assert evidence.terminal_outcome == "FAILURE", label
        assert evidence.terminal_exit_code == expected_exit, label
        assert evidence.helper_failure_code == FIXTURE_VALIDATION_FAILED, label
        assert evidence.payload is None, label
        assert evidence.failure_ids == expected_ids, label
        with pytest.raises(AssertionError) as failure:
            _require_native_helper_success(
                evidence, adapter_kind="codex",
                expected_process_identity={
                    "pid": 1, "boot_id": "b", "start_ticks": "1",
                },
            )
        assert failure.value.code == FIXTURE_VALIDATION_FAILED
        assert failure.value.native_evidence["failure_ids"] == list(expected_ids)
        assert failure.value.native_evidence["host_persistence"] == "NOT_ATTEMPTED"

    pi_identity = {
        "adapter": "pi", "provider": "deepseek",
        "model": "deepseek-flash", "reasoning_effort": "high",
    }
    pi_cases = (
        (
            "numeric-exit",
            _pi_helper_events(
                expected_command, failed_frame, is_error=True,
                structured={
                    "output": failed_frame, "truncated": False,
                    "exit_code": 23,
                },
            ),
            23,
        ),
        (
            "no-exit",
            _pi_helper_events(
                expected_command, failed_frame, is_error=True,
                structured=False,
            ),
            None,
        ),
    )
    for label, events, expected_exit in pi_cases:
        stream = _write_native_stream(tmp_path / f"pi-failed-{label}.stdout", events)
        result = _native_coding_result(
            stream, adapter="pi", model="deepseek-flash",
        )
        evidence = _collect_native_helper_evidence(
            result, adapter_kind="pi", attempt_id=result.attempt_id,
            expected_command=expected_command, expected_nonce=nonce,
            checkout_root=tmp_path, expected_identity=pi_identity,
        )
        assert evidence.match_count == "ONE", label
        assert evidence.terminal_outcome == "FAILURE", label
        assert evidence.terminal_exit_code == expected_exit, label
        assert evidence.helper_failure_code == FIXTURE_VALIDATION_FAILED, label
        assert evidence.payload is None, label
        assert evidence.failure_ids == expected_ids, label

    # The correlated failed frame remains ineligible for host persistence.
    case, repo, helper, base_commit = _acceptance_repo(tmp_path, "failed-accept")
    acceptance_command = _native_helper_command(helper, nonce)
    stream = _write_native_stream(
        tmp_path / "failed-accept.stdout",
        _codex_helper_events(
            acceptance_command, failed_frame,
            terminal_kind="item.failed", status="failed", exit_code=23,
        ),
    )
    result = _native_coding_result(stream)
    validate_calls: list[object] = []

    def validate(payload, _evidence):
        validate_calls.append(payload)

    with pytest.raises(AssertionError) as rejected:
        _accept_and_persist_native_agent_evidence(
            repo=repo, code_result=result, attempt_id=result.attempt_id,
            adapter_kind="codex", expected_command=acceptance_command,
            expected_nonce=nonce, checkout_root=repo.root,
            expected_identity=codex_identity,
            expected_process_identity={
                "pid": 1, "boot_id": "b", "start_ticks": "1",
            },
            base_commit=base_commit, expected_source="unused\n",
            validate_payload=validate,
        )
    assert rejected.value.code == FIXTURE_VALIDATION_FAILED
    assert rejected.value.native_evidence["failure_ids"] == list(expected_ids)
    assert validate_calls == []
    assert not native_agent_receipt_path(repo.root).exists()


def test_native_collector_failed_frame_negative_controls_retain_no_ids(tmp_path):
    nonce = "e4" * 16
    expected_command = _native_helper_command(tmp_path / "helper.py", nonce)
    expected_ids = ("RUSTFS_ENDPOINT_MISSING",)
    failed_payload = _failed_helper_payload(tmp_path, nonce, list(expected_ids))
    failed_frame = encode_helper_frame(failed_payload).decode("utf-8")
    codex_identity = {
        "adapter": "codex", "model": "gpt-6-sol", "reasoning_effort": "high",
    }

    counter = {"value": 0}

    def collect_codex(events, *, expected_nonce=nonce, attempt_id=None):
        counter["value"] += 1
        stream = _write_native_stream(
            tmp_path / f"negative-{counter['value']}.stdout", events,
        )
        result = _native_coding_result(stream)
        return _collect_native_helper_evidence(
            result, adapter_kind="codex",
            attempt_id=attempt_id or result.attempt_id,
            expected_command=expected_command, expected_nonce=expected_nonce,
            checkout_root=tmp_path, expected_identity=codex_identity,
        )

    # Wrong nonce inside an otherwise valid failed frame.
    wrong_nonce_payload = _failed_helper_payload(tmp_path, "f" * 32, list(expected_ids))
    wrong_nonce_frame = encode_helper_frame(wrong_nonce_payload).decode("utf-8")
    wrong_nonce = collect_codex(_codex_helper_events(
        expected_command, wrong_nonce_frame,
        terminal_kind="item.failed", status="failed", exit_code=23,
    ))
    assert wrong_nonce.failure_ids == ()
    assert wrong_nonce.reason_code == "FIXTURE_NATIVE_EVIDENCE_AMBIGUOUS"

    # Wrong command, wrong attempt and an unrelated tool result.
    other_command = _native_helper_command(tmp_path / "other.py", nonce)
    wrong_command = collect_codex(_codex_helper_events(
        other_command, failed_frame,
        terminal_kind="item.failed", status="failed", exit_code=23,
    ))
    assert wrong_command.match_count == "ZERO"
    assert wrong_command.failure_ids == ()
    wrong_attempt = collect_codex(
        _codex_helper_events(
            expected_command, failed_frame,
            terminal_kind="item.failed", status="failed", exit_code=23,
        ),
        attempt_id="P1-00000002",
    )
    assert wrong_attempt.evidence_complete is False
    assert wrong_attempt.failure_ids == ()
    narrative_events = [
        {"type": "thread.started", "thread_id": "t"},
        {
            "type": "item.completed",
            "item": {"id": "edit-1", "type": "file_change", "status": "completed"},
        },
        {
            "type": "item.started",
            "item": {
                "id": "cmd-2", "type": "command_execution",
                "command": "printf '%s' " + shlex.quote(failed_frame),
            },
        },
        {
            "type": "item.completed",
            "item": {
                "id": "cmd-2", "type": "command_execution",
                "command": "printf '%s' " + shlex.quote(failed_frame),
                "status": "completed", "exit_code": 0, "output": failed_frame,
            },
        },
        {
            "type": "item.completed",
            "item": {"type": "agent_message", "text": failed_frame + "\nDone"},
        },
        {"type": "turn.completed", "usage": {}},
    ]
    narrated = collect_codex(narrative_events)
    assert narrated.match_count == "ZERO"
    assert narrated.failure_ids == ()

    # Duplicate/retried helper executions remain ambiguous without IDs.
    retried = collect_codex([
        {"type": "thread.started", "thread_id": "t"},
        {"type": "item.started", "item": {
            "id": "cmd-1", "type": "command_execution",
            "command": expected_command,
        }},
        {"type": "item.failed", "item": {
            "id": "cmd-1", "type": "command_execution",
            "command": expected_command, "status": "failed",
            "exit_code": 23, "output": failed_frame,
        }},
        {"type": "item.started", "item": {
            "id": "cmd-2", "type": "command_execution",
            "command": expected_command,
        }},
        {"type": "item.failed", "item": {
            "id": "cmd-2", "type": "command_execution",
            "command": expected_command, "status": "failed",
            "exit_code": 23, "output": failed_frame,
        }},
        {"type": "item.completed", "item": {
            "type": "agent_message", "text": "Completed the bounded task.",
        }},
        {"type": "turn.completed", "usage": {}},
    ])
    assert retried.match_count == "MULTIPLE"
    assert retried.failure_ids == ()

    # Malformed frame output cannot supply IDs.
    malformed = collect_codex(_codex_helper_events(
        expected_command, "not-a-frame",
        terminal_kind="item.failed", status="failed", exit_code=23,
    ))
    assert malformed.payload is None
    assert malformed.helper_failure_code is None
    assert malformed.failure_ids == ()

    # Duplicate, out-of-order, over-limit and unknown IDs are rejected by both
    # the encoder and the parser, and never salvaged from raw frame text.
    invalid_id_lists = (
        ["PROBE_CONTROL_PRESENT", "PROBE_CONTROL_PRESENT"],
        ["PROBE_CONTROL_PRESENT", "RUSTFS_ENDPOINT_MISSING"],
        [HELPER_FAILURE_IDS[0]] * (MAX_FAILURE_IDS + 1),
        ["SECRET_FAILURE_ID"],
    )
    for index, invalid_ids in enumerate(invalid_id_lists):
        invalid_payload = _failed_helper_payload(
            tmp_path, nonce, invalid_ids,
        )
        with pytest.raises(AgentTaskError):
            encode_helper_frame(invalid_payload)
        raw_frame = (
            FRAME_PREFIX
            + json.dumps(invalid_payload, sort_keys=True, separators=(",", ":"))
            + FRAME_SUFFIX + "\n"
        )
        invalid = collect_codex(_codex_helper_events(
            expected_command, raw_frame,
            terminal_kind="item.failed", status="failed", exit_code=23,
        ))
        assert invalid.payload is None, index
        assert invalid.failure_ids == (), index

    # Truncated stream and contradictory terminal outcomes yield no IDs.
    truncated_events = _codex_helper_events(
        expected_command, failed_frame,
        terminal_kind="item.failed", status="failed", exit_code=23,
    )[:-1]
    truncated = collect_codex(truncated_events)
    assert truncated.evidence_complete is False
    assert truncated.failure_ids == ()
    contradictory = collect_codex(_codex_helper_events(
        expected_command, failed_frame, status="completed", exit_code=0,
    ))
    assert contradictory.terminal_outcome == "UNKNOWN"
    assert contradictory.payload is None
    assert contradictory.failure_ids == ()

    pi_identity = {
        "adapter": "pi", "provider": "deepseek",
        "model": "deepseek-flash", "reasoning_effort": "high",
    }
    pi_stream = _write_native_stream(
        tmp_path / "pi-contradictory.stdout",
        _pi_helper_events(
            expected_command, failed_frame, is_error=True,
            structured={
                "output": failed_frame, "truncated": False, "exit_code": 0,
            },
        ),
    )
    pi_result = _native_coding_result(
        pi_stream, adapter="pi", model="deepseek-flash",
    )
    pi_evidence = _collect_native_helper_evidence(
        pi_result, adapter_kind="pi", attempt_id=pi_result.attempt_id,
        expected_command=expected_command, expected_nonce=nonce,
        checkout_root=tmp_path, expected_identity=pi_identity,
    )
    assert pi_evidence.terminal_outcome == "UNKNOWN"
    assert pi_evidence.failure_ids == ()


def _acceptance_repo(tmp_path: Path, label: str):
    case = tmp_path / label
    case.mkdir()
    repo = make_repo(case)
    helper = repo.root / "fixture_native_agent_task.py"
    shutil.copyfile(_NATIVE_HELPER_SOURCE, helper)
    helper.chmod(0o644)
    repo.commit("add helper")
    base_commit = repo.git("rev-parse", "HEAD").decode("utf-8").strip()
    return case, repo, helper, base_commit


def test_native_acceptance_missing_helper_or_terminal_fails_without_receipt(tmp_path):
    nonce = "a2" * 16
    codex_identity = {
        "adapter": "codex", "model": "gpt-6-sol", "reasoning_effort": "high",
    }
    case, repo, helper, base_commit = _acceptance_repo(tmp_path, "accept-negative")
    expected_command = _native_helper_command(helper, nonce)
    expected_source = f'QUALIFIED = "{nonce}"\n'
    (repo.root / "src").mkdir()
    (repo.root / "src" / "qualified.py").write_bytes(expected_source.encode("utf-8"))
    payload = _valid_native_frame_payload(tmp_path, nonce)
    frame_text = encode_helper_frame(payload).decode("utf-8")
    records = _native_records()
    calls: list[dict] = []
    def validate(payload_arg, _evidence):
        calls.append(payload_arg)
        witness = _synthetic_host_witness(
            tmp_path, nonce, payload_arg, checkout_root=repo.root,
            exe=str(tmp_path / "install" / "bin" / "codex"),
        )
        validate_native_agent_receipt(
            payload_arg, adapter_kind="codex", expected_nonce=nonce,
            records=records, expected_process_identity={
                "pid": 4242, "boot_id": _NATIVE_BOOT_ID, "start_ticks": "200",
            },
            expected_executables={os.path.realpath(str(tmp_path / "install" / "bin" / "codex"))},
            checkout_root=repo.root,
            host_witness=witness, expected_attempt_id="P1-00000001",
            expected_helper_interpreter=sys.executable,
            expected_helper_script=str(repo.root / "fixture_native_agent_task.py"),
        )

    def run(events, label):
        stream = _write_native_stream(tmp_path / f"{label}.stdout", events)
        result = _native_coding_result(stream)
        return _accept_and_persist_native_agent_evidence(
            repo=repo, code_result=result, attempt_id=result.attempt_id,
            adapter_kind="codex", expected_command=expected_command,
            expected_nonce=nonce, checkout_root=repo.root,
            expected_identity=codex_identity,
            expected_process_identity={
                "pid": 4242, "boot_id": _NATIVE_BOOT_ID, "start_ticks": "200",
            },
            base_commit=base_commit, expected_source=expected_source,
            validate_payload=validate,
        )

    # Missing helper command but a valid edit, report and narration frame.
    missing_events = [
        {"type": "thread.started", "thread_id": "t"},
        {"type": "item.completed", "item": {
            "id": "edit-1", "type": "file_change", "status": "completed",
        }},
        {"type": "item.completed", "item": {
            "type": "agent_message", "text": frame_text,
        }},
        {"type": "turn.completed", "usage": {}},
    ]
    with pytest.raises(AssertionError) as missing:
        run(missing_events, "missing-helper")
    assert missing.value.code == "FIXTURE_NATIVE_EVIDENCE_MISSING"
    assert missing.value.native_evidence["helper_match_count"] == "ZERO"
    assert missing.value.native_evidence["host_persistence"] == "NOT_ATTEMPTED"
    assert calls == []
    assert not native_agent_receipt_path(repo.root).exists()

    # Matched helper start without a terminal event.
    no_terminal = [
        e for e in _codex_helper_events(expected_command, frame_text)
        if not (
            isinstance(e.get("item"), dict)
            and e["item"].get("type") == "command_execution"
            and e["type"] == "item.completed"
        )
    ]
    with pytest.raises(AssertionError) as incomplete:
        run(no_terminal, "missing-terminal")
    assert incomplete.value.code == "FIXTURE_NATIVE_EVIDENCE_INCOMPLETE"
    assert incomplete.value.native_evidence["evidence_complete"] == "INCOMPLETE"
    assert incomplete.value.native_evidence["helper_match_count"] == "UNKNOWN"
    assert calls == []
    assert not native_agent_receipt_path(repo.root).exists()


def test_native_acceptance_host_persistence_and_write_failure(tmp_path, monkeypatch):
    nonce = "a3" * 16
    codex_identity = {
        "adapter": "codex", "model": "gpt-6-sol", "reasoning_effort": "high",
    }
    case, repo, helper, base_commit = _acceptance_repo(tmp_path, "accept-positive")
    expected_command = _native_helper_command(helper, nonce)
    expected_source = f'QUALIFIED = "{nonce}"\n'
    (repo.root / "src").mkdir()
    (repo.root / "src" / "qualified.py").write_bytes(expected_source.encode("utf-8"))
    payload = _valid_native_frame_payload(tmp_path, nonce)
    frame_text = encode_helper_frame(payload).decode("utf-8")
    records = _native_records()
    calls: list[dict] = []
    def validate(payload_arg, _evidence):
        calls.append(payload_arg)
        witness = _synthetic_host_witness(
            tmp_path, nonce, payload_arg, checkout_root=repo.root,
            exe=str(tmp_path / "install" / "bin" / "codex"),
        )
        validate_native_agent_receipt(
            payload_arg, adapter_kind="codex", expected_nonce=nonce,
            records=records, expected_process_identity={
                "pid": 4242, "boot_id": _NATIVE_BOOT_ID, "start_ticks": "200",
            },
            expected_executables={os.path.realpath(str(tmp_path / "install" / "bin" / "codex"))},
            checkout_root=repo.root,
            host_witness=witness, expected_attempt_id="P1-00000001",
            expected_helper_interpreter=sys.executable,
            expected_helper_script=str(repo.root / "fixture_native_agent_task.py"),
        )
    stream = _write_native_stream(
        tmp_path / "accept.stdout",
        _codex_helper_events(expected_command, frame_text),
    )
    result = _native_coding_result(stream)
    arguments = dict(
        repo=repo, code_result=result, attempt_id=result.attempt_id,
        adapter_kind="codex", expected_command=expected_command,
        expected_nonce=nonce, checkout_root=repo.root,
        expected_identity=codex_identity,
        expected_process_identity={
            "pid": 4242, "boot_id": _NATIVE_BOOT_ID, "start_ticks": "200",
        },
        base_commit=base_commit, expected_source=expected_source,
        validate_payload=validate,
    )
    monkeypatch.setattr(
        "test_fixture_verify_e2e._write_receipt_exclusive",
        lambda *a, **k: (_ for _ in ()).throw(OSError("secret-host-failure")),
    )
    with pytest.raises(AssertionError) as failed_write:
        _accept_and_persist_native_agent_evidence(**arguments)
    assert failed_write.value.code == "FIXTURE_HOST_PERSISTENCE_FAILED"
    assert failed_write.value.native_evidence["host_persistence"] == "FAILED"
    assert len(calls) == 1
    assert not native_agent_receipt_path(repo.root).exists()
    assert "secret-host-failure" not in str(failed_write.value)

    monkeypatch.undo()
    stored, evidence = _accept_and_persist_native_agent_evidence(**arguments)
    assert stored == payload
    assert evidence.payload == payload
    assert len(calls) == 2
    receipt_file = native_agent_receipt_path(repo.root)
    assert receipt_file.stat().st_mode & 0o077 == 0
    assert receipt_file.parent.stat().st_mode & 0o077 == 0
    assert read_native_receipt(repo.root) == payload

    # A modified helper or extra source change fails before host persistence.
    native_agent_receipt_path(repo.root).unlink()
    native_agent_receipt_path(repo.root).parent.rmdir()
    other = repo.root / "fixture_native_agent_task.py"
    original = other.read_bytes()
    other.write_bytes(original + b"# modified\n")
    try:
        with pytest.raises(AssertionError) as source_failure:
            _accept_and_persist_native_agent_evidence(**arguments)
        assert source_failure.value.code == "FIXTURE_OWNERSHIP_INVALID"
    finally:
        other.write_bytes(original)


def _pi_installation(
    root: Path,
    label: str,
    *,
    package_name: str = PI_PACKAGE_NAME,
    bin_name: str = "pi",
    bin_target: str = "dist/bundle/cli.js",
    shebang: str | None = None,
    create_manifest: bool = True,
) -> tuple[Path, Path, Path, Path, Path, Path]:
    install = root / f"{label}-install"
    node = install / "bin" / "node"
    node.parent.mkdir(parents=True, exist_ok=True)
    node.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    node.chmod(0o755)
    package_root = (
        install / "lib" / "node_modules" / "@earendil-works"
        / "pi-coding-agent"
    )
    script = package_root / bin_target
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(
        (shebang or f"#!{node}") + "\n// installed Pi launcher\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    manifest = package_root / "package.json"
    if create_manifest:
        manifest.write_text(
            json.dumps({"name": package_name, "bin": {bin_name: bin_target}})
            + "\n",
            encoding="utf-8",
        )
    launcher = install / "bin" / "pi"
    launcher.symlink_to(os.path.relpath(script, launcher.parent))
    return install, launcher, script, node, manifest, package_root


def _pi_expected_identity() -> dict[str, str]:
    return {
        "adapter": "pi", "provider": "test-provider",
        "model": "test-model", "reasoning_effort": "high",
    }


def _synthetic_pi_fallback(
    install: Path, tmp_path: Path, identity: dict[str, str],
) -> dict:
    return {
        "adapter": "pi",
        "invocation": {
            "executable": str(install / "bin" / "pi"),
            "arguments": [
                "--mode", "json", "--provider", identity["provider"],
                "--model", identity["model"],
                "--thinking", identity["reasoning_effort"],
                "--session-dir", str(tmp_path / "state" / "pi-sessions" / "P1"),
            ],
        },
        "completion": {
            "validated": True,
            "provider": identity["provider"],
            "model": identity["model"],
            "stop_reason": "stop",
            "event_count": 4,
            "tool_calls": 2,
        },
    }


def test_node_option_before_script_pre_fix_miss_and_revised_match(tmp_path):
    script = tmp_path / "cli.js"
    script.write_text("#!/usr/bin/env node\n", encoding="utf-8")
    script.chmod(0o755)
    args = ["node", "--no-warnings", str(script), "--mode", "json"]

    def old_positional_parser(values: list[str]) -> str | None:
        if len(values) < 2:
            return None
        value = values[1]
        if not isinstance(value, str) or not value or value.startswith("-"):
            return None
        candidate = Path(value)
        if not candidate.is_absolute():
            candidate = tmp_path / candidate
        if candidate.is_file():
            return os.path.realpath(candidate)
        return None

    # The pre-fix positional parser fails specifically to identify the script.
    assert old_positional_parser(args) is None
    assert old_positional_parser(args) != os.path.realpath(script)
    assert script_candidate_from_args(args, tmp_path) == os.path.realpath(script)
    relative_args = ["node", "--no-warnings", "cli.js", "--mode", "json"]
    assert (
        script_candidate_from_args(relative_args, tmp_path)
        == os.path.realpath(script)
    )


def test_pi_witness_resolves_env_node_package_bin_and_rejects_mismatches(
    tmp_path, monkeypatch,
):
    install, launcher, script, node, manifest, _root = _pi_installation(
        tmp_path, "pi-env", shebang="#!/usr/bin/env node",
    )
    monkeypatch.setenv(
        "PATH", f"{install / 'bin'}{os.pathsep}{os.environ.get('PATH', '')}",
    )
    witness = resolve_installed_pi_witness(launcher)
    assert witness["package_name"] == PI_PACKAGE_NAME
    assert witness["bin_name"] == "pi"
    assert witness["bin_target"] == "dist/bundle/cli.js"
    assert witness["manifest"] == os.path.realpath(manifest)
    assert witness["script"] == os.path.realpath(script)
    assert witness["interpreter"] == os.path.realpath(node)

    wrong_name = _pi_installation(
        tmp_path, "pi-wrong-name", package_name="not-pi-coding-agent",
    )
    with pytest.raises(AssertionError, match="package name mismatch"):
        resolve_installed_pi_witness(wrong_name[1])

    missing_manifest = _pi_installation(
        tmp_path, "pi-no-manifest", create_manifest=False,
    )
    with pytest.raises(AssertionError, match="package manifest is missing"):
        resolve_installed_pi_witness(missing_manifest[1])

    wrong_mapping = _pi_installation(tmp_path, "pi-wrong-bin")
    wrong_manifest = json.loads(wrong_mapping[4].read_text(encoding="utf-8"))
    wrong_manifest["bin"]["pi"] = "dist/bundle/other.js"
    wrong_mapping[4].write_text(json.dumps(wrong_manifest) + "\n", encoding="utf-8")
    with pytest.raises(AssertionError, match="bin mapping mismatch"):
        resolve_installed_pi_witness(wrong_mapping[1])

    wrong_bin_name = _pi_installation(
        tmp_path, "pi-wrong-bin-name", bin_name="other",
    )
    with pytest.raises(AssertionError, match="bin mapping is invalid"):
        resolve_installed_pi_witness(wrong_bin_name[1])


def test_pi_native_script_witness_positive_and_mismatch_negatives(tmp_path):
    case, checkout, _helper = _native_checkout(tmp_path, "pi-script")
    install, launcher, script, node, _manifest, _root = _pi_installation(
        tmp_path, "pi-script",
    )
    witness = resolve_installed_pi_witness(launcher)
    nonce = "1" * 32
    identity_expected = _pi_expected_identity()
    receipt, records, identity, _exe = _synthetic_native_receipt(
        tmp_path / "receipts", nonce,
        agent_exe=witness["interpreter"], agent_script=witness["script"],
    )
    validate_native_agent_receipt(
        receipt, adapter_kind="pi", expected_nonce=nonce, records=records,
        expected_process_identity=identity,
        expected_pi_witness=witness,
        expected_identity=identity_expected,
        checkout_root=checkout,
    )

    wrong_interpreter, records, identity, _ = _synthetic_native_receipt(
        tmp_path / "receipts-i", nonce,
        agent_exe=str(tmp_path / "other-node"),
        agent_script=witness["script"],
    )
    with pytest.raises(AssertionError, match="interpreter identity mismatch"):
        validate_native_agent_receipt(
            wrong_interpreter, adapter_kind="pi", expected_nonce=nonce,
            records=records, expected_process_identity=identity,
            expected_pi_witness=witness,
            expected_identity=identity_expected,
            checkout_root=checkout,
        )

    other_script = tmp_path / "other-launcher.js"
    other_script.write_text("#!/usr/bin/env node\n", encoding="utf-8")
    other_script.chmod(0o755)
    wrong_script, records, identity, _ = _synthetic_native_receipt(
        tmp_path / "receipts-s", nonce,
        agent_exe=witness["interpreter"], agent_script=str(other_script),
    )
    with pytest.raises(AssertionError, match="launcher script identity mismatch"):
        validate_native_agent_receipt(
            wrong_script, adapter_kind="pi", expected_nonce=nonce,
            records=records, expected_process_identity=identity,
            expected_pi_witness=witness,
            expected_identity=identity_expected,
            checkout_root=checkout,
        )

    controlled_case = tmp_path / "pi-controlled-case"
    controlled_checkout = controlled_case / "trusted"
    controlled_checkout.mkdir(parents=True)
    (controlled_checkout / ".git").mkdir()
    controlled_install, controlled_launcher, controlled_script, _, _, _ = (
        _pi_installation(controlled_case, "pi-local")
    )
    controlled_witness = resolve_installed_pi_witness(controlled_launcher)
    controlled_receipt, records, identity, _ = _synthetic_native_receipt(
        tmp_path / "receipts-c", nonce,
        agent_exe=controlled_witness["interpreter"],
        agent_script=controlled_witness["script"],
    )
    with pytest.raises(AssertionError, match="controlled executable"):
        validate_native_agent_receipt(
            controlled_receipt, adapter_kind="pi", expected_nonce=nonce,
            records=records, expected_process_identity=identity,
            expected_pi_witness=controlled_witness,
            expected_identity=identity_expected,
            checkout_root=controlled_checkout,
        )


def test_pi_hidden_script_requires_package_interpreter_invocation_and_completion(
    tmp_path,
):
    case, checkout, _helper = _native_checkout(tmp_path, "pi-hidden")
    install, launcher, script, node, _manifest, _root = _pi_installation(
        tmp_path, "pi-hidden",
    )
    witness = resolve_installed_pi_witness(launcher)
    nonce = "2" * 32
    expected_identity = _pi_expected_identity()
    fallback = _synthetic_pi_fallback(install, tmp_path, expected_identity)
    receipt, records, identity, _ = _synthetic_native_receipt(
        tmp_path / "receipts-hidden", nonce,
        agent_exe=witness["interpreter"], agent_script=None,
    )
    validate_native_agent_receipt(
        receipt, adapter_kind="pi", expected_nonce=nonce, records=records,
        expected_process_identity=identity,
        expected_pi_witness=witness,
        pi_fallback_evidence=fallback,
        expected_identity=expected_identity,
        checkout_root=checkout,
    )

    with pytest.raises(AssertionError, match="fallback evidence is invalid"):
        validate_native_agent_receipt(
            receipt, adapter_kind="pi", expected_nonce=nonce, records=records,
            expected_process_identity=identity,
            expected_pi_witness=witness,
            pi_fallback_evidence=None,
            expected_identity=expected_identity,
            checkout_root=checkout,
        )
    for missing_key in ("invocation", "completion"):
        mutated = json.loads(json.dumps(fallback))
        del mutated[missing_key]
        with pytest.raises(AssertionError, match="fallback evidence is invalid"):
            validate_native_agent_receipt(
                receipt, adapter_kind="pi", expected_nonce=nonce,
                records=records, expected_process_identity=identity,
                expected_pi_witness=witness,
                pi_fallback_evidence=mutated,
                expected_identity=expected_identity,
                checkout_root=checkout,
            )
    bad_completion = json.loads(json.dumps(fallback))
    bad_completion["completion"]["tool_calls"] = 0
    with pytest.raises(AssertionError, match="validated completion evidence mismatch"):
        validate_native_agent_receipt(
            receipt, adapter_kind="pi", expected_nonce=nonce, records=records,
            expected_process_identity=identity,
            expected_pi_witness=witness,
            pi_fallback_evidence=bad_completion,
            expected_identity=expected_identity,
            checkout_root=checkout,
        )
    bad_invocation = json.loads(json.dumps(fallback))
    bad_invocation["invocation"]["arguments"][3] = "foreign-provider"
    with pytest.raises(AssertionError, match="invocation arguments mismatch"):
        validate_native_agent_receipt(
            receipt, adapter_kind="pi", expected_nonce=nonce, records=records,
            expected_process_identity=identity,
            expected_pi_witness=witness,
            pi_fallback_evidence=bad_invocation,
            expected_identity=expected_identity,
            checkout_root=checkout,
        )
    wrong_executable = json.loads(json.dumps(fallback))
    other_install, *_ = _pi_installation(tmp_path, "pi-other-exec")
    wrong_executable["invocation"]["executable"] = str(other_install / "bin" / "pi")
    with pytest.raises(AssertionError, match="invocation executable mismatch"):
        validate_native_agent_receipt(
            receipt, adapter_kind="pi", expected_nonce=nonce, records=records,
            expected_process_identity=identity,
            expected_pi_witness=witness,
            pi_fallback_evidence=wrong_executable,
            expected_identity=expected_identity,
            checkout_root=checkout,
        )
    # Removing the interpreter identity or package identity also refuses the
    # hidden-script branch even with otherwise complete fallback evidence.
    wrong_interpreter, records, identity, _ = _synthetic_native_receipt(
        tmp_path / "receipts-hidden-i", nonce,
        agent_exe=str(tmp_path / "foreign-node"), agent_script=None,
    )
    with pytest.raises(AssertionError, match="interpreter identity mismatch"):
        validate_native_agent_receipt(
            wrong_interpreter, adapter_kind="pi", expected_nonce=nonce,
            records=records, expected_process_identity=identity,
            expected_pi_witness=witness,
            pi_fallback_evidence=fallback,
            expected_identity=expected_identity,
            checkout_root=checkout,
        )
    broken_witness = json.loads(json.dumps(witness))
    broken_witness["manifest"] = str(tmp_path / "missing-package.json")
    with pytest.raises(AssertionError, match="witness revalidation"):
        validate_native_agent_receipt(
            receipt, adapter_kind="pi", expected_nonce=nonce, records=records,
            expected_process_identity=identity,
            expected_pi_witness=broken_witness,
            pi_fallback_evidence=fallback,
            expected_identity=expected_identity,
            checkout_root=checkout,
        )


def test_n21_report_criterion_accepts_differently_worded_and_rejects_invalid(
    tmp_path,
):
    artifacts = tmp_path / "artifacts"
    attempt = "P1-00000001"
    path = report_path(
        artifacts, phase="code", fixup_number=0, attempt_id=attempt,
    )
    text = "Completed the bounded edit and verified the helper result."
    digest = persist_report(path, text)
    result = CodingResult(
        pr_id="P1", phase="code", adapter="codex", model="gpt-6-sol",
        status="COMPLETED", exit_code=0, duration_seconds=0.5,
        event_count=4, tool_calls=2, failed_tools=0, session_id=None,
        stdout_path="", stderr_path="", progress_path="",
        attempt_id=attempt, final_report_path=str(path),
        final_report_sha256=digest,
    )
    assert _assert_verified_coding_report(
        result, artifacts, pr_id="P1", phase="code",
        fixup_number=0, attempt_id=attempt,
    ) == text
    # The old suggested sentence is not special; a different nonempty report
    # is accepted while the independent effects remain the acceptance oracle.
    assert _assert_verified_coding_report(
        result, artifacts, pr_id="P1", phase="code",
        fixup_number=0, attempt_id=attempt,
    ) != "Fixture agent workflow completed."

    # Empty report file.
    path.write_bytes(b"")
    import hashlib
    empty_result = CodingResult(
        **{
            **result.__dict__,
            "final_report_sha256": hashlib.sha256(b"").hexdigest(),
        }
    )
    with pytest.raises(AssertionError, match="coding report validation failed") as empty:
        _assert_verified_coding_report(
            empty_result, artifacts, pr_id="P1", phase="code",
            fixup_number=0, attempt_id=attempt,
        )
    assert empty.value.code == "FIXTURE_QUALIFICATION_FAILED"

    # Wrong digest after content tampering.
    path.write_text(text + " tampered", encoding="utf-8")
    with pytest.raises(AssertionError, match="coding report validation failed") as digest_err:
        _assert_verified_coding_report(
            result, artifacts, pr_id="P1", phase="code",
            fixup_number=0, attempt_id=attempt,
        )
    assert digest_err.value.code == "FIXTURE_QUALIFICATION_FAILED"

    # Correctly pinned report but wrong attempt identity.
    digest = persist_report(path, "Different but valid final report.")
    valid_result = CodingResult(
        **{
            **result.__dict__,
            "final_report_sha256": digest,
        }
    )
    with pytest.raises(AssertionError, match="coding report validation failed") as attempt_err:
        _assert_verified_coding_report(
            valid_result, artifacts, pr_id="P1", phase="code",
            fixup_number=0, attempt_id="P1-00000002",
        )
    assert attempt_err.value.code == "FIXTURE_QUALIFICATION_FAILED"


def test_codex_process_form_requires_host_validation_before_assertion():
    identity = {
        "pid": 1000, "boot_id": _NATIVE_BOOT_ID, "start_ticks": "50",
    }
    payload = {
        "ancestry": [{
            "pid": 1000, "ppid": 0, "boot_id": _NATIVE_BOOT_ID,
            "start_ticks": "50", "exe": "/tmp/install/bin/codex",
            "script": None, "namespace": _NATIVE_NAMESPACE,
        }],
    }
    assert _observed_native_process_form(
        "codex", payload, identity,
    ) == "UNCLASSIFIED"
    assert _validated_process_form(
        "codex", payload, identity,
    ) == "CODEX_NATIVE_EXECUTABLE"


# ---------------------------------------------------------------------------
# FIXTURE-06-B namespace-aware process provenance regression controls
# ---------------------------------------------------------------------------


def test_pre_fix_pid_one_omission_negative_control_and_corrected_ancestry(
    tmp_path, monkeypatch,
):
    case, checkout, _helper = _native_checkout(tmp_path, "pid-one")
    install = tmp_path / "pid-one-install" / "bin" / "codex"
    install.parent.mkdir(parents=True)
    install.write_bytes(b"#!/bin/sh\n")
    install.chmod(0o755)

    stats = {2: (1, "100"), 1: (0, "200")}
    cmdlines = {
        2: b"/usr/bin/python3\0helper.py\0nonce\0",
        1: str(install).encode("utf-8") + b"\0",
    }
    exes = {2: sys.executable, 1: str(install)}
    monkeypatch.setattr(native_module.os, "getpid", lambda: 2)
    monkeypatch.setattr(
        native_module, "_proc_stat", lambda pid: stats[pid],
    )
    monkeypatch.setattr(
        native_module, "_proc_cmdline_raw",
        lambda pid: (cmdlines[pid], True),
    )
    monkeypatch.setattr(
        native_module, "_proc_exe", lambda pid: exes[pid],
    )
    monkeypatch.setattr(
        native_module, "_proc_namespace", lambda pid: _NATIVE_NAMESPACE,
    )
    monkeypatch.setattr(
        native_module, "_script_from_args", lambda pid, args: None,
    )

    # Pre-fix negative control: the old while pid > 1 loop excludes PID 1.
    legacy_pids = []
    legacy_seen = set()
    pid = 2
    while pid > 1 and len(legacy_pids) < native_module.MAX_ANCESTRY and pid not in legacy_seen:
        legacy_seen.add(pid)
        legacy_pids.append(pid)
        pid = stats[pid][0]
    assert legacy_pids == [2]
    assert 1 not in legacy_pids

    entries, _cmdlines, pytest_index, ancestry_complete, argv_complete, candidates = (
        native_module._collect_ancestry(checkout)
    )
    assert [entry["pid"] for entry in entries] == [2, 1]
    assert [entry["ppid"] for entry in entries] == [1, 0]
    assert all(entry["namespace"] == _NATIVE_NAMESPACE for entry in entries)
    assert pytest_index is None
    assert ancestry_complete is True
    assert argv_complete is True
    assert candidates == [False, True]
    assert native_module._has_installed_agent_ancestor(candidates, pytest_index)

    # PID 1 is not unconditionally an agent.
    exes[1] = "/usr/bin/sleep"
    entries, _cmdlines, pytest_index, ancestry_complete, argv_complete, candidates = (
        native_module._collect_ancestry(checkout)
    )
    assert ancestry_complete is True
    assert [entry["pid"] for entry in entries] == [2, 1]
    assert candidates == [False, False]
    assert not native_module._has_installed_agent_ancestor(candidates, pytest_index)

    # The helper itself is never treated as the admitted agent.
    assert not native_module._has_installed_agent_ancestor([True])


def test_pid_ancestry_pytest_boundary_cycle_truncation_and_unreadable(
    tmp_path, monkeypatch,
):
    case, checkout, _helper = _native_checkout(tmp_path, "ancestry-shapes")
    install = tmp_path / "ancestry-agent" / "bin" / "codex"
    install.parent.mkdir(parents=True)
    install.write_bytes(b"#!/bin/sh\n")
    install.chmod(0o755)

    def configure(stats, cmdlines, exes):
        monkeypatch.setattr(native_module.os, "getpid", lambda: 2)
        monkeypatch.setattr(
            native_module, "_proc_stat",
            lambda pid: stats[pid] if pid in stats else (_ for _ in ()).throw(OSError()),
        )
        monkeypatch.setattr(
            native_module, "_proc_cmdline_raw",
            lambda pid: (cmdlines.get(pid, b"python3\0"), True),
        )
        monkeypatch.setattr(
            native_module, "_proc_exe", lambda pid: exes.get(pid, sys.executable),
        )
        monkeypatch.setattr(
            native_module, "_proc_namespace",
            lambda pid: _NATIVE_NAMESPACE,
        )
        monkeypatch.setattr(
            native_module, "_script_from_args", lambda pid, args: None,
        )

    # Pytest boundary stops before including the outer pytest process.
    configure(
        {2: (3, "100"), 3: (4, "200"), 4: (5, "300"), 5: (0, "400")},
        {
            2: b"python3\0helper.py\0nonce\0",
            3: str(install).encode("utf-8") + b"\0",
            4: b"/usr/bin/python3\0-m\0pytest\0tests/x.py\0",
            5: b"/usr/bin/other-agent\0",
        },
        {2: sys.executable, 3: str(install), 4: sys.executable, 5: str(install)},
    )
    entries, _cmdlines, pytest_index, complete, argv_complete, candidates = (
        native_module._collect_ancestry(checkout)
    )
    assert [entry["pid"] for entry in entries] == [2, 3]
    assert pytest_index == 2
    assert complete is True and argv_complete is True
    assert candidates == [False, True]

    # Missing parent /proc read is incomplete, not a normal PID-0 root.
    configure(
        {2: (3, "100")},
        {2: b"python3\0helper.py\0nonce\0"},
        {2: sys.executable},
    )
    entries, _cmdlines, _pytest, complete, argv_complete, _candidates = (
        native_module._collect_ancestry(checkout)
    )
    assert [entry["pid"] for entry in entries] == [2]
    assert complete is False
    assert argv_complete is True

    # A parent cycle is detected and marked incomplete.
    configure(
        {2: (3, "100"), 3: (2, "200")},
        {2: b"python3\0helper.py\0nonce\0", 3: str(install).encode("utf-8") + b"\0"},
        {2: sys.executable, 3: str(install)},
    )
    entries, _cmdlines, _pytest, complete, argv_complete, _candidates = (
        native_module._collect_ancestry(checkout)
    )
    assert [entry["pid"] for entry in entries] == [2, 3]
    assert complete is False

    # Depth truncation is bounded and explicitly incomplete.
    stats = {pid: (pid + 1, str(pid)) for pid in range(2, 80)}
    stats[80] = (0, "80")
    cmdlines = {pid: b"python3\0x\0" for pid in range(2, 81)}
    configure(stats, cmdlines, {})
    entries, _cmdlines, _pytest, complete, _argv, _candidates = (
        native_module._collect_ancestry(checkout)
    )
    assert len(entries) == native_module.MAX_ANCESTRY
    assert complete is False

    # Unreadable PID namespace is incomplete and never filled from expectation.
    monkeypatch.setattr(native_module, "_proc_namespace", lambda pid: "")
    configure(
        {2: (1, "100"), 1: (0, "200")},
        {2: b"python3\0helper.py\0nonce\0", 1: str(install).encode("utf-8") + b"\0"},
        {2: sys.executable, 1: str(install)},
    )
    monkeypatch.setattr(native_module, "_proc_namespace", lambda pid: "")
    entries, _cmdlines, _pytest, complete, _argv, _candidates = (
        native_module._collect_ancestry(checkout)
    )
    assert entries == []
    assert complete is False


def test_proc_cmdline_raw_requires_complete_nonempty_nul_terminated_vector(
    monkeypatch,
):
    import builtins

    limit = native_module.MAX_CMDLINE_BYTES
    cases = {
        10: (b"", False),
        11: (b"python3\0helper", False),
        12: (b"python3\0helper\0", True),
        13: (b"a" * (limit - 1) + b"\0", True),
        14: (b"a" * limit, False),
        15: (b"a" * limit, False),
    }

    class _CmdlineHandle:
        def __init__(self, data):
            self._data = data

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, count):
            return self._data[:count]

    def fake_open(path, mode="r", *args, **kwargs):
        text = str(path)
        if text.startswith("/proc/") and text.endswith("/cmdline"):
            pid = int(text.split("/")[2])
            if pid not in cases:
                raise OSError("unreadable")
            return _CmdlineHandle(cases[pid][0])
        return builtins.open(path, mode, *args, **kwargs)

    monkeypatch.setattr(native_module, "open", fake_open, raising=False)
    for pid, (expected_raw, expected_complete) in cases.items():
        raw, complete = native_module._proc_cmdline_raw(pid)
        assert complete is expected_complete, pid
        assert raw == expected_raw, pid
        assert len(raw) <= limit, pid
    assert native_module._proc_cmdline_raw(99) == (b"", False)


def test_incomplete_cmdline_blocks_ancestry_candidates_and_host_observer(
    tmp_path, monkeypatch,
):
    import builtins
    import test_fixture_verify_e2e as e2e_module

    case, checkout, helper = _native_checkout(tmp_path, "incomplete-argv")
    install = tmp_path / "incomplete-install" / "bin" / "codex"
    install.parent.mkdir(parents=True)
    install.write_bytes(b"#!/bin/sh\n")
    install.chmod(0o755)

    class _Handle:
        def __init__(self, data):
            self.data = data

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, count):
            return self.data[:count]

    raw_by_pid = {
        2: b"/usr/bin/python3\0" + str(install).encode("utf-8"),
        1: str(install).encode("utf-8"),
        50: b"/usr/bin/python3\0" + str(helper).encode("utf-8") + b"\0secret-value",
    }

    def fake_open(path, mode="r", *args, **kwargs):
        text = str(path)
        if text.startswith("/proc/") and text.endswith("/cmdline"):
            pid = int(text.split("/")[2])
            return _Handle(raw_by_pid.get(pid, b""))
        return builtins.open(path, mode, *args, **kwargs)

    monkeypatch.setattr(native_module, "open", fake_open, raising=False)
    monkeypatch.setattr(native_module.os, "getpid", lambda: 2)
    stats = {2: (1, "100"), 1: (0, "200")}
    exes = {2: sys.executable, 1: sys.executable}
    monkeypatch.setattr(native_module, "_proc_stat", lambda pid: stats[pid])
    monkeypatch.setattr(native_module, "_proc_exe", lambda pid: exes[pid])
    monkeypatch.setattr(
        native_module, "_proc_namespace", lambda pid: _NATIVE_NAMESPACE,
    )
    monkeypatch.setattr(
        native_module, "_script_from_args", lambda pid, args: None,
    )
    entries, _cmdlines, pytest_index, complete, argv_complete, candidates = (
        native_module._collect_ancestry(checkout)
    )
    assert [entry["pid"] for entry in entries] == [2, 1]
    assert all(entry["script"] is None for entry in entries)
    assert complete is True
    assert argv_complete is False
    assert candidates == [False, False]

    # The host observer uses the same reader semantics: an unterminated vector
    # cannot become a helper candidate or establish credential absence.
    monkeypatch.setattr(
        e2e_module, "_proc_cmdline_raw", native_module._proc_cmdline_raw,
    )
    monkeypatch.setattr(e2e_module, "_proc_stat", lambda pid: (1, "100"))
    monkeypatch.setattr(e2e_module, "_proc_exe", lambda pid: sys.executable)
    monkeypatch.setattr(
        e2e_module, "_proc_namespace", lambda pid: _NATIVE_NAMESPACE,
    )
    monkeypatch.setattr(e2e_module, "_proc_nspid", lambda pid: [50])
    monkeypatch.setattr(e2e_module, "_proc_cwd", lambda pid: str(checkout))
    observer = object.__new__(e2e_module._CodexHostWitnessObserver)
    observer._checkout_root = checkout
    observer._helper_script = str(helper)
    observer._secrets = ["secret-value"]
    record, failure, candidate = observer._read_record(
        50, _NATIVE_BOOT_ID, os.path.realpath(helper), os.path.realpath(checkout),
    )
    assert failure is None
    assert record is not None
    assert record["cmdline_complete"] is False
    assert record["credential_in_argv"] is True
    assert record["helper_argv_match"] is False
    assert record["cwd_match"] is False
    assert candidate is False


def test_ancestry_schema_requires_ppid_parent_edges_and_bounded_namespace():
    nonce = "9" * 32
    base = {
        "version": 1,
        "nonce": nonce,
        "pid": 2,
        "completed": True,
        "fixtures": [
            {
                "fixture_id": "rustfs",
                "endpoint_identity": "http://127.0.0.1:9000",
                "bucket": "cg-" + "a" * 32,
                "create_status": 200,
                "head_status": 200,
            },
            {
                "fixture_id": "edge",
                "endpoint_identity": "http://127.0.0.1:9000",
                "bucket": "cg-" + "b" * 32,
                "create_status": 200,
                "head_status": 200,
            },
        ],
        "observations": {
            "declared_exports_present": {
                name: True for name in native_agent_export_names()
            },
            "declared_exports_nonempty": {
                name: True for name in native_agent_export_names()
            },
            "probe_controls_absent": True,
            "artifact_directory_absent": True,
            "distinct_buckets": True,
            "credentials_absent_from_argv": True,
            "unexpected_exports_absent": True,
        },
        "ancestry": [
            {
                "pid": 2, "ppid": 1, "boot_id": _NATIVE_BOOT_ID,
                "start_ticks": "100", "exe": sys.executable, "script": None,
                "namespace": _NATIVE_NAMESPACE,
            },
            {
                "pid": 1, "ppid": 0, "boot_id": _NATIVE_BOOT_ID,
                "start_ticks": "200", "exe": "/bin/codex", "script": None,
                "namespace": _NATIVE_NAMESPACE,
            },
        ],
    }
    assert native_module.encode_helper_frame(base).startswith(
        native_module.FRAME_PREFIX.encode(),
    )
    for mutate in (
        lambda p: p["ancestry"][0].__setitem__("ppid", -1),
        lambda p: p["ancestry"][0].__setitem__("namespace", "pid:abc"),
        lambda p: p["ancestry"][0].__setitem__("namespace", "pid:[]"),
        lambda p: p["ancestry"][0].__setitem__("namespace", "pid:[1"),
        lambda p: p["ancestry"][0].__setitem__("ppid", 3),
        lambda p: p["ancestry"][0].pop("ppid"),
        lambda p: p["ancestry"][0].pop("namespace"),
    ):
        candidate = copy.deepcopy(base)
        mutate(candidate)
        with pytest.raises(AgentTaskError):
            native_module.encode_helper_frame(candidate)


def test_native_helper_frame_exact_byte_bounds(tmp_path):
    nonce = "7" * 32
    payload, _records, _identity, _exe = _synthetic_native_receipt(
        tmp_path, nonce,
    )
    compact = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
    ).encode("utf-8")
    needed = MAX_RECEIPT_BYTES - len(compact)
    assert needed > 0
    # Pad only bounded schema fields, respecting MAX_PATH_CHARS.
    entry = payload["ancestry"][0]
    exe_room = native_module.MAX_PATH_CHARS - len(entry["exe"])
    exe_pad = min(needed, exe_room)
    entry["exe"] = entry["exe"] + "a" * exe_pad
    needed -= exe_pad
    # Replacing JSON null with a quoted string adds two bytes.
    script_length = needed + 2
    assert 0 <= script_length <= native_module.MAX_PATH_CHARS
    entry["script"] = "b" * script_length
    compact = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
    ).encode("utf-8")
    assert len(compact) == MAX_RECEIPT_BYTES
    frame = native_module.encode_helper_frame(payload)
    assert len(frame) - len(compact) <= native_module.MAX_FRAME_OVERHEAD
    assert len(frame) <= MAX_FRAME_BYTES
    entry["script"] = entry["script"] + "b"
    with pytest.raises(AgentTaskError, match="RECEIPT_TOO_LARGE"):
        native_module.encode_helper_frame(payload)


def _nested_codex_fixture(tmp_path: Path, label: str = "nested"):
    case, checkout, helper = _native_checkout(tmp_path, label)
    nonce = "5" * 32
    receipt, records, _identity, exe = _synthetic_native_receipt(tmp_path, nonce)
    nested_namespace = "pid:[4026533333]"
    host_namespace = "pid:[4026532221]"
    receipt["pid"] = 2
    receipt["ancestry"] = [
        {
            "pid": 2, "ppid": 1, "boot_id": _NATIVE_BOOT_ID,
            "start_ticks": "100", "exe": sys.executable, "script": None,
            "namespace": nested_namespace,
        },
        {
            "pid": 1, "ppid": 0, "boot_id": _NATIVE_BOOT_ID,
            "start_ticks": "200", "exe": exe, "script": None,
            "namespace": nested_namespace,
        },
    ]
    admitted = _witness_process(
        1000, 999, start_ticks="50", exe=exe, namespace=host_namespace,
        nspid=[1000],
    )
    subordinate = _witness_process(
        1001, 1000, start_ticks="200", exe=exe, namespace=nested_namespace,
        nspid=[1001, 1],
    )
    helper_process = _witness_process(
        1002, 1001, start_ticks="100", exe=sys.executable,
        namespace=nested_namespace, nspid=[1002, 2],
        cwd=str(checkout), helper_argv_match=True, cwd_match=True,
    )
    data = {
        "version": 1,
        "attempt_id": "P1-00000001",
        "admitted": admitted,
        "expected": {
            "interpreter": sys.executable,
            "helper_script": str(helper),
            "nonce": nonce,
            "checkout_root": os.path.realpath(checkout),
        },
        "observations": [{
            "helper_pid": 1002,
            "processes": [admitted, subordinate, helper_process],
        }],
        "incomplete_reason": None,
    }
    identity = {
        "pid": 1000, "boot_id": _NATIVE_BOOT_ID, "start_ticks": "50",
    }
    return {
        "case": case,
        "checkout": checkout,
        "helper": helper,
        "nonce": nonce,
        "receipt": receipt,
        "records": records,
        "exe": exe,
        "data": data,
        "identity": identity,
    }


def _validate_nested_fixture(fixture: dict, *, data: dict | None = None, receipt: dict | None = None, identity: dict | None = None, witness: HostWitness | None = None, expected_helper_script: str | None = None):
    receipt = receipt if receipt is not None else fixture["receipt"]
    data = data if data is not None else fixture["data"]
    identity = identity if identity is not None else fixture["identity"]
    if witness is None:
        witness = HostWitness(copy.deepcopy(data))
    validate_native_agent_receipt(
        receipt,
        adapter_kind="codex",
        expected_nonce=fixture["nonce"],
        records=fixture["records"],
        expected_process_identity=identity,
        expected_executables={fixture["exe"]},
        checkout_root=fixture["checkout"],
        host_witness=witness,
        expected_attempt_id="P1-00000001",
        expected_helper_interpreter=sys.executable,
        expected_helper_script=(
            expected_helper_script
            if expected_helper_script is not None
            else str(fixture["helper"])
        ),
    )


def test_host_witness_nested_mapping_positive_and_direct_equality_control(tmp_path):
    fixture = _nested_codex_fixture(tmp_path)
    receipt = fixture["receipt"]
    data = fixture["data"]
    # The old direct equality check compared local namespace PIDs with the
    # admitted host PID and could not match this valid nested topology.
    local_pids = {entry["pid"] for entry in receipt["ancestry"]}
    host_pids = {
        data["admitted"]["pid"],
        *[record["pid"] for record in data["observations"][0]["processes"]],
    }
    assert local_pids == {2, 1}
    assert local_pids.isdisjoint(host_pids)
    old_direct_matches = [
        entry for entry in receipt["ancestry"]
        if entry["pid"] == fixture["identity"]["pid"]
        and entry["boot_id"] == fixture["identity"]["boot_id"]
        and entry["start_ticks"] == fixture["identity"]["start_ticks"]
    ]
    assert old_direct_matches == []
    witness = HostWitness(copy.deepcopy(data))
    assert witness.consumed is False
    _validate_nested_fixture(fixture, witness=witness)
    assert witness.consumed is True

    # Replaying the consumed witness is rejected.
    with pytest.raises(AssertionError) as replay:
        _validate_nested_fixture(fixture, witness=witness)
    assert replay.value.code == "FIXTURE_PROCESS_IDENTITY_INVALID"
    assert replay.value.native_witness == {
        "status": "CONTRADICTORY",
        "namespace_mode": "UNKNOWN",
        "reason_code": "PROCESS_IDENTITY_MISMATCH",
    }


def test_host_witness_rejects_raw_dictionary_witness_and_replay(tmp_path):
    fixture = _nested_codex_fixture(tmp_path, "raw-dict-witness")
    raw_failure = None
    with pytest.raises(AssertionError) as raw_failure_caught:
        _validate_nested_fixture(fixture, witness=fixture["data"])
    raw_failure = raw_failure_caught.value
    assert raw_failure.code == "FIXTURE_NATIVE_WITNESS_INCOMPLETE"
    assert raw_failure.native_witness == {
        "status": "INCOMPLETE",
        "namespace_mode": "UNKNOWN",
        "reason_code": "PROC_UNAVAILABLE",
    }
    assert not native_agent_receipt_path(fixture["checkout"]).exists()

    witness = HostWitness(copy.deepcopy(fixture["data"]))
    _validate_nested_fixture(fixture, witness=witness)
    assert witness.consumed is True
    with pytest.raises(AssertionError) as replay:
        _validate_nested_fixture(fixture, witness=witness)
    assert replay.value.code == "FIXTURE_PROCESS_IDENTITY_INVALID"
    assert replay.value.native_witness == {
        "status": "CONTRADICTORY",
        "namespace_mode": "UNKNOWN",
        "reason_code": "PROCESS_IDENTITY_MISMATCH",
    }
    assert not native_agent_receipt_path(fixture["checkout"]).exists()


def test_host_witness_accepts_same_namespace_codex_through_host_proof(tmp_path):
    case, checkout, helper = _native_checkout(tmp_path, "same-witness")
    nonce = "6" * 32
    receipt, records, _identity, exe = _synthetic_native_receipt(tmp_path, nonce)
    host_namespace = _NATIVE_NAMESPACE
    receipt["pid"] = 2003
    receipt["ancestry"] = [
        {
            "pid": 2003, "ppid": 2002, "boot_id": _NATIVE_BOOT_ID,
            "start_ticks": "100", "exe": sys.executable, "script": None,
            "namespace": host_namespace,
        },
        {
            "pid": 2002, "ppid": 2001, "boot_id": _NATIVE_BOOT_ID,
            "start_ticks": "150", "exe": "/bin/bash", "script": None,
            "namespace": host_namespace,
        },
        {
            "pid": 2001, "ppid": 1500, "boot_id": _NATIVE_BOOT_ID,
            "start_ticks": "200", "exe": exe, "script": None,
            "namespace": host_namespace,
        },
    ]
    helper_process = _witness_process(
        2003, 2002, start_ticks="100", exe=sys.executable,
        namespace=host_namespace, nspid=[2003], cwd=str(checkout),
        helper_argv_match=True, cwd_match=True,
    )
    shell = _witness_process(
        2002, 2001, start_ticks="150", exe="/bin/bash",
        namespace=host_namespace, nspid=[2002],
    )
    admitted = _witness_process(
        2001, 1500, start_ticks="200", exe=exe,
        namespace=host_namespace, nspid=[2001],
    )
    data = {
        "version": 1,
        "attempt_id": "P1-00000001",
        "admitted": admitted,
        "expected": {
            "interpreter": sys.executable,
            "helper_script": str(helper),
            "nonce": nonce,
            "checkout_root": os.path.realpath(checkout),
        },
        "observations": [{
            "helper_pid": 2003,
            "processes": [helper_process, shell, admitted],
        }],
        "incomplete_reason": None,
    }
    fixture = {
        "case": case, "checkout": checkout, "helper": helper, "nonce": nonce,
        "receipt": receipt, "records": records, "exe": exe, "data": data,
        "identity": {"pid": 2001, "boot_id": _NATIVE_BOOT_ID, "start_ticks": "200"},
    }
    witness = HostWitness(copy.deepcopy(data))
    validate_native_agent_receipt(
        receipt, adapter_kind="codex", expected_nonce=nonce, records=records,
        expected_process_identity=fixture["identity"],
        expected_executables={exe}, checkout_root=checkout,
        host_witness=witness, expected_attempt_id="P1-00000001",
        expected_helper_interpreter=sys.executable,
        expected_helper_script=str(helper),
    )
    assert witness.consumed is True


def _mutate_nested_data(mutator):
    def apply(fixture, payload):
        return mutator(fixture, payload)
    return apply


@pytest.mark.parametrize(("mutation", "status", "reason", "code"), [
    (
        "parent-gap",
        "CONTRADICTORY", "PARENT_CHAIN_MISMATCH",
        "FIXTURE_PROCESS_IDENTITY_INVALID",
    ),
    (
        "reparent",
        "CONTRADICTORY", "PARENT_CHAIN_MISMATCH",
        "FIXTURE_PROCESS_IDENTITY_INVALID",
    ),
    (
        "namespace",
        "CONTRADICTORY", "PID_NAMESPACE_MISMATCH",
        "FIXTURE_PROCESS_IDENTITY_INVALID",
    ),
    (
        "wrong-admitted-pid",
        "CONTRADICTORY", "PROCESS_IDENTITY_MISMATCH",
        "FIXTURE_PROCESS_IDENTITY_INVALID",
    ),
    (
        "wrong-admitted-start",
        "CONTRADICTORY", "PROCESS_IDENTITY_MISMATCH",
        "FIXTURE_PROCESS_IDENTITY_INVALID",
    ),
    (
        "wrong-helper-start",
        "CONTRADICTORY", "PROCESS_IDENTITY_MISMATCH",
        "FIXTURE_PROCESS_IDENTITY_INVALID",
    ),
    (
        "wrong-subordinate-exe",
        "CONTRADICTORY", "EXECUTABLE_MISMATCH",
        "FIXTURE_PROCESS_IDENTITY_INVALID",
    ),
    (
        "wrong-admitted-exe",
        "CONTRADICTORY", "EXECUTABLE_MISMATCH",
        "FIXTURE_PROCESS_IDENTITY_INVALID",
    ),
    (
        "competing-mapping",
        "CONTRADICTORY", "MULTIPLE",
        "FIXTURE_PROCESS_IDENTITY_INVALID",
    ),
    (
        "missing-mapping",
        "CONTRADICTORY", "PROCESS_IDENTITY_MISMATCH",
        "FIXTURE_PROCESS_IDENTITY_INVALID",
    ),
    (
        "wrong-attempt",
        "CONTRADICTORY", "PROCESS_IDENTITY_MISMATCH",
        "FIXTURE_PROCESS_IDENTITY_INVALID",
    ),
    (
        "wrong-nonce",
        "CONTRADICTORY", "COMMAND_MISMATCH",
        "FIXTURE_PROCESS_IDENTITY_INVALID",
    ),
    (
        "wrong-command",
        "CONTRADICTORY", "COMMAND_MISMATCH",
        "FIXTURE_PROCESS_IDENTITY_INVALID",
    ),
    (
        "wrong-cwd",
        "CONTRADICTORY", "CWD_MISMATCH",
        "FIXTURE_PROCESS_IDENTITY_INVALID",
    ),
    (
        "credential",
        "CONTRADICTORY", "CREDENTIAL_IN_ARGV",
        "FIXTURE_PROCESS_IDENTITY_INVALID",
    ),
    (
        "argv-incomplete",
        "INCOMPLETE", "ARGV_INCOMPLETE",
        "FIXTURE_NATIVE_WITNESS_INCOMPLETE",
    ),
    (
        "race",
        "INCOMPLETE", "RACE",
        "FIXTURE_NATIVE_WITNESS_INCOMPLETE",
    ),
    (
        "missing-helper",
        "MISSING", "NO_HELPER",
        "FIXTURE_NATIVE_WITNESS_INCOMPLETE",
    ),
    (
        "limit-processes",
        "INCOMPLETE", "LIMIT_REACHED",
        "FIXTURE_NATIVE_WITNESS_INCOMPLETE",
    ),
    (
        "limit-nspid",
        "INCOMPLETE", "LIMIT_REACHED",
        "FIXTURE_NATIVE_WITNESS_INCOMPLETE",
    ),
    (
        "malformed-witness",
        "INCOMPLETE", "PROC_UNAVAILABLE",
        "FIXTURE_NATIVE_WITNESS_INCOMPLETE",
    ),
])
def test_host_witness_nested_negative_controls(
    tmp_path, mutation, status, reason, code,
):
    fixture = _nested_codex_fixture(tmp_path, f"neg-{mutation}")
    data = copy.deepcopy(fixture["data"])
    processes = data["observations"][0]["processes"]
    admitted, subordinate, helper_process = processes
    identity = dict(fixture["identity"])
    if mutation == "parent-gap":
        subordinate["ppid"] = 9999
    elif mutation == "reparent":
        helper_process["ppid"] = admitted["pid"]
    elif mutation == "namespace":
        helper_process["namespace"] = "pid:[4026534444]"
    elif mutation == "wrong-admitted-pid":
        identity["pid"] = 9999
    elif mutation == "wrong-admitted-start":
        identity["start_ticks"] = "999"
    elif mutation == "wrong-helper-start":
        helper_process["start_ticks"] = "101"
    elif mutation == "wrong-subordinate-exe":
        subordinate["exe"] = sys.executable
    elif mutation == "wrong-admitted-exe":
        admitted["exe"] = sys.executable
        data["admitted"] = admitted
    elif mutation == "competing-mapping":
        duplicate = copy.deepcopy(subordinate)
        duplicate["pid"] = 1003
        processes.append(duplicate)
    elif mutation == "missing-mapping":
        helper_process["nspid"] = [1002, 9]
    elif mutation == "wrong-attempt":
        data["attempt_id"] = "P1-00000002"
    elif mutation == "wrong-nonce":
        data["expected"]["nonce"] = "f" * 32
    elif mutation == "wrong-command":
        helper_process["helper_argv_match"] = False
    elif mutation == "wrong-cwd":
        helper_process["cwd"] = str(tmp_path / "foreign")
        helper_process["cwd_match"] = True
    elif mutation == "credential":
        admitted["credential_in_argv"] = True
    elif mutation == "argv-incomplete":
        helper_process["cmdline_complete"] = False
    elif mutation == "race":
        data["observations"] = []
        data["incomplete_reason"] = "RACE"
    elif mutation == "missing-helper":
        data["observations"] = []
        data["incomplete_reason"] = "NO_HELPER"
    elif mutation == "limit-processes":
        data["observations"][0]["processes"] = processes + [
            copy.deepcopy(helper_process) for _ in range(513)
        ]
    elif mutation == "limit-nspid":
        helper_process["nspid"] = list(range(1, 18))
    elif mutation == "malformed-witness":
        data = {"version": 1, "observations": []}
    else:
        raise AssertionError(mutation)
    if mutation == "limit-processes":
        witness = HostWitness(data)
        with pytest.raises(AssertionError) as failure:
            _validate_nested_fixture(fixture, data=data, identity=identity, witness=witness)
    else:
        witness = HostWitness(data)
        with pytest.raises(AssertionError) as failure:
            _validate_nested_fixture(fixture, data=data, identity=identity, witness=witness)
    assert failure.value.code == code
    assert failure.value.native_witness == {
        "status": status,
        "namespace_mode": "UNKNOWN",
        "reason_code": reason,
    }


def test_witness_callback_records_only_after_durable_launch_identity():
    order: list[str] = []
    recorded: list[tuple[dict, str]] = []

    class Orchestrator:
        def __init__(self):
            self.execution = {"id": "P1-00000001", "process": None}

        def entry(self, pid):
            assert pid == "P1"
            return {"execution": self.execution}

        def _coding_started(self, pid, child_pid):
            order.append("original")
            self.execution["process"] = process_identity(child_pid)

    class Observer:
        def record_admitted(self, identity, attempt_id):
            order.append("observer")
            recorded.append((identity, attempt_id))

    orchestrator = Orchestrator()
    orchestrator.execution["process"] = process_identity(os.getpid())
    observer = Observer()
    _install_codex_witness_observer(orchestrator, observer, "P1-00000001")
    orchestrator._coding_started("P1", os.getpid())
    assert order == ["original", "observer"]
    assert recorded == [(orchestrator.execution["process"], "P1-00000001")]


class _InactiveThread:
    def is_alive(self) -> bool:
        return False


def _observer_stub(
    checkout: Path,
    helper: Path,
    *,
    nonce: str = "5" * 32,
    secrets: list[str] | None = None,
) -> _CodexHostWitnessObserver:
    observer = object.__new__(_CodexHostWitnessObserver)
    observer._checkout_root = checkout
    observer._helper_script = str(helper)
    observer._nonce = nonce
    observer._interpreter = sys.executable
    observer._secrets = list(secrets or [])
    observer._interval = 0.001
    observer._lock = threading.Lock()
    observer._admitted_event = threading.Event()
    observer._stop = threading.Event()
    observer._admitted_identity = None
    observer._attempt_id = "P1-00000001"
    observer._deadline = None
    observer._observations = {}
    observer._admitted_record = None
    observer._no_candidate_reason = None
    observer._candidate_incomplete_reason = None
    observer._multiple_candidates = False
    observer._poll_active = False
    observer._snapshot_unfinished = False
    observer._thread = _InactiveThread()
    return observer


def _install_fake_proc_path(
    monkeypatch, *, boot_id: str, children: dict[int, list[int]],
    threads: dict[int, list[str]] | None = None,
    unreadable_children: set[int] | None = None,
    unreadable_tasks: set[int] | None = None,
):
    import test_fixture_verify_e2e as e2e_module

    real_path = e2e_module.Path
    threads = threads or {}
    unreadable_children = unreadable_children or set()
    unreadable_tasks = unreadable_tasks or set()

    class _FakePath:
        def __init__(self, value: str):
            self._value = value
            self.name = Path(value).name

        def iterdir(self):
            prefix = "/proc/"
            if (
                self._value.startswith(prefix)
                and self._value.endswith("/task")
            ):
                pid = int(self._value[len(prefix):-len("/task")])
                if pid in unreadable_tasks:
                    raise OSError("task unreadable")
                tids = threads.get(pid, [str(pid)])
                return [_FakePath(self._value + "/" + tid) for tid in tids]
            return real_path(self._value).iterdir()

        def __truediv__(self, other):
            return _FakePath(self._value.rstrip("/") + "/" + str(other))

        def read_text(self, encoding="utf-8"):
            if self._value == "/proc/sys/kernel/random/boot_id":
                return boot_id + "\n"
            if self._value.endswith("/children"):
                parts = self._value.split("/")
                if len(parts) >= 6 and parts[1] == "proc":
                    pid = int(parts[2])
                    if pid in unreadable_children:
                        raise OSError("children unreadable")
                    return " ".join(str(child) for child in children.get(pid, []))
            return real_path(self._value).read_text(encoding=encoding)

    monkeypatch.setattr(
        e2e_module, "Path", lambda value: _FakePath(str(value)),
    )


def test_recheck_snapshot_ignores_unrelated_sibling_exit_but_rejects_chain_races(
    tmp_path, monkeypatch,
):
    import test_fixture_verify_e2e as e2e_module

    case, checkout, helper = _native_checkout(tmp_path, "recheck-chain")
    observer = _observer_stub(checkout, helper)
    records = {
        100: {
            "pid": 100, "ppid": 9, "boot_id": _NATIVE_BOOT_ID,
            "start_ticks": "10", "namespace": _NATIVE_NAMESPACE,
        },
        200: {
            "pid": 200, "ppid": 100, "boot_id": _NATIVE_BOOT_ID,
            "start_ticks": "20", "namespace": _NATIVE_NAMESPACE,
        },
        300: {
            "pid": 300, "ppid": 200, "boot_id": _NATIVE_BOOT_ID,
            "start_ticks": "30", "namespace": _NATIVE_NAMESPACE,
        },
        400: {
            "pid": 400, "ppid": 100, "boot_id": _NATIVE_BOOT_ID,
            "start_ticks": "40", "namespace": _NATIVE_NAMESPACE,
        },
    }
    chain_edges: list[tuple[int, int]] = []

    def configure(
        *,
        exited: int | None = None,
        reparent: int | None = None,
        missing_edge: tuple[int, int] | None = None,
    ):
        stats = {
            100: (9, "10"),
            200: (100, "20"),
            300: (200, "30"),
        }

        def fake_stat(pid):
            if pid == exited or pid not in stats:
                raise OSError("process exited")
            if pid == reparent:
                parent, ticks = stats[pid]
                return 99, ticks
            return stats[pid]

        def parent_children(parent, child):
            chain_edges.append((parent, child))
            return (parent, child) != missing_edge

        monkeypatch.setattr(e2e_module, "_proc_stat", fake_stat)
        monkeypatch.setattr(
            e2e_module, "_proc_namespace", lambda pid: _NATIVE_NAMESPACE,
        )
        observer._parent_children_contains = parent_children
        chain_edges.clear()

    # The unrelated sibling 400 is already absent; the stable chain passes.
    configure(exited=400)
    assert observer._recheck_snapshot(records, 300, 100, _NATIVE_BOOT_ID) is True
    assert chain_edges == [(200, 300), (100, 200)]

    for kwargs in (
        {"exited": 300},
        {"exited": 200},
        {"exited": 100},
        {"reparent": 200, "exited": 400},
        {"missing_edge": (200, 300), "exited": 400},
    ):
        configure(**kwargs)
        assert observer._recheck_snapshot(
            records, 300, 100, _NATIVE_BOOT_ID,
        ) is False, kwargs

    cycle_records = copy.deepcopy(records)
    cycle_records[300]["ppid"] = 300
    configure(exited=400)
    assert observer._recheck_snapshot(
        cycle_records, 300, 100, _NATIVE_BOOT_ID,
    ) is False


def test_observer_poll_stores_only_bounded_chain_and_requires_stable_identity(
    tmp_path, monkeypatch,
):
    import test_fixture_verify_e2e as e2e_module

    fixture = _nested_codex_fixture(tmp_path, "observer-poll-chain")
    checkout = fixture["checkout"]
    helper_pid = fixture["data"]["observations"][0]["helper_pid"]
    processes = copy.deepcopy(fixture["data"]["observations"][0]["processes"])
    sibling = _witness_process(
        1003, 1000, start_ticks="300", exe=sys.executable,
        namespace=fixture["data"]["admitted"]["namespace"],
        nspid=[1003, 3],
    )
    records = {record["pid"]: record for record in [*processes, sibling]}
    children = {1000: [1001, 1003], 1001: [1002], 1002: [], 1003: []}
    admitted_identity = dict(fixture["identity"])
    _install_fake_proc_path(
        monkeypatch, boot_id=_NATIVE_BOOT_ID, children=children,
    )

    def make_observer():
        observer = _observer_stub(
            checkout, fixture["helper"], nonce=fixture["nonce"],
        )
        monkeypatch.setattr(
            observer, "_read_record",
            lambda pid, boot, script, root: (
                copy.deepcopy(records[pid]), None, pid == helper_pid,
            ),
        )
        checked_edges: list[tuple[int, int]] = []
        observer._parent_children_contains = (
            lambda parent, child: checked_edges.append((parent, child)) or True
        )
        observer.checked_edges = checked_edges
        return observer

    # A sibling exits before recheck; the helper chain remains stable and the
    # stored observation retains only chain records, not the unrelated sibling.
    sibling_exit_stats = {
        1000: (999, "50"),
        1001: (1000, "200"),
        1002: (1001, "100"),
    }

    def fake_stat(pid):
        if pid not in sibling_exit_stats:
            raise OSError("sibling exited")
        return sibling_exit_stats[pid]

    monkeypatch.setattr(e2e_module, "_proc_stat", fake_stat)
    monkeypatch.setattr(
        e2e_module, "_proc_namespace",
        lambda pid: records[pid]["namespace"] if pid in records else "",
    )
    observer = make_observer()
    observer._poll_once(admitted_identity)
    witness = observer.witness()
    data = witness.data()
    assert data["observations"]
    observation = data["observations"][0]
    assert observation["helper_pid"] == helper_pid
    observed_pids = {record["pid"] for record in observation["processes"]}
    assert observed_pids == {1000, 1001, 1002}
    assert 1003 not in observed_pids
    assert observer.checked_edges == [(1001, 1002), (1000, 1001)]
    validate_native_agent_receipt(
        fixture["receipt"], adapter_kind="codex",
        expected_nonce=fixture["nonce"], records=fixture["records"],
        expected_process_identity=fixture["identity"],
        expected_executables={fixture["exe"]}, checkout_root=checkout,
        host_witness=witness, expected_attempt_id="P1-00000001",
        expected_helper_interpreter=sys.executable,
        expected_helper_script=str(fixture["helper"]),
    )
    assert witness.consumed is True
    assert not native_agent_receipt_path(checkout).exists()

    # Chain exit or reparenting remains a raced, unusable witness with no
    # receipt or VERIFY admission.
    for mutation in ("helper-exit", "ancestor-exit", "reparent"):
        observer = make_observer()
        mutated_stats = dict(sibling_exit_stats)

        def mutated_stat(pid, mutation=mutation, stats=mutated_stats):
            if mutation == "helper-exit" and pid == 1002:
                raise OSError("helper exited")
            if mutation == "ancestor-exit" and pid == 1001:
                raise OSError("ancestor exited")
            if mutation == "reparent" and pid == 1001:
                return 9999, "200"
            if pid not in stats:
                raise OSError("sibling exited")
            return stats[pid]

        monkeypatch.setattr(e2e_module, "_proc_stat", mutated_stat)
        observer._poll_once(admitted_identity)
        witness = observer.witness()
        data = witness.data()
        assert data["observations"] == [], mutation
        assert data["incomplete_reason"] == "RACE", mutation
        with pytest.raises(AssertionError) as failure:
            validate_native_agent_receipt(
                fixture["receipt"], adapter_kind="codex",
                expected_nonce=fixture["nonce"], records=fixture["records"],
                expected_process_identity=fixture["identity"],
                expected_executables={fixture["exe"]}, checkout_root=checkout,
                host_witness=witness, expected_attempt_id="P1-00000001",
                expected_helper_interpreter=sys.executable,
                expected_helper_script=str(fixture["helper"]),
            )
        assert failure.value.code == "FIXTURE_NATIVE_WITNESS_INCOMPLETE"
        assert failure.value.native_witness == {
            "status": "INCOMPLETE",
            "namespace_mode": "UNKNOWN",
            "reason_code": "RACE",
        }
        assert witness.consumed is False
        assert not native_agent_receipt_path(checkout).exists()


def test_observer_keeps_duplicate_helper_lifetimes_contradictory(
    tmp_path, monkeypatch,
):
    import test_fixture_verify_e2e as e2e_module

    fixture = _nested_codex_fixture(tmp_path, "observer-duplicate-helper")
    checkout = fixture["checkout"]
    base_processes = copy.deepcopy(
        fixture["data"]["observations"][0]["processes"],
    )
    duplicate = _witness_process(
        1004, 1001, start_ticks="101", exe=sys.executable,
        namespace=fixture["data"]["admitted"]["namespace"],
        nspid=[1004, 4], cwd=str(checkout),
        helper_argv_match=True, cwd_match=True,
    )
    records = {
        record["pid"]: record for record in [*base_processes, duplicate]
    }
    children = {1000: [1001], 1001: [1002, 1004], 1002: [], 1004: []}
    _install_fake_proc_path(
        monkeypatch, boot_id=_NATIVE_BOOT_ID, children=children,
    )
    observer = _observer_stub(
        checkout, fixture["helper"], nonce=fixture["nonce"],
    )

    def read_record(pid, boot, script, root):
        record = copy.deepcopy(records[pid])
        return record, None, pid in {1002, 1004}

    monkeypatch.setattr(observer, "_read_record", read_record)
    observer._parent_children_contains = lambda parent, child: True

    stats = {
        pid: (record["ppid"], record["start_ticks"])
        for pid, record in records.items()
    }

    def fake_stat(pid):
        if pid not in stats:
            raise OSError("gone")
        return stats[pid]

    monkeypatch.setattr(e2e_module, "_proc_stat", fake_stat)
    monkeypatch.setattr(
        e2e_module, "_proc_namespace",
        lambda pid: records[pid]["namespace"] if pid in records else "",
    )
    observer._poll_once(dict(fixture["identity"]))
    witness = observer.witness()
    data = witness.data()
    assert len(data["observations"]) == 2
    assert {
        observation["helper_pid"]
        for observation in data["observations"]
    } == {1002, 1004}
    with pytest.raises(AssertionError) as failure:
        validate_native_agent_receipt(
            fixture["receipt"], adapter_kind="codex",
            expected_nonce=fixture["nonce"], records=fixture["records"],
            expected_process_identity=fixture["identity"],
            expected_executables={fixture["exe"]}, checkout_root=checkout,
            host_witness=witness, expected_attempt_id="P1-00000001",
            expected_helper_interpreter=sys.executable,
            expected_helper_script=str(fixture["helper"]),
        )
    assert failure.value.code == "FIXTURE_PROCESS_IDENTITY_INVALID"
    assert failure.value.native_witness == {
        "status": "CONTRADICTORY",
        "namespace_mode": "UNKNOWN",
        "reason_code": "MULTIPLE",
    }
    assert witness.consumed is False
    assert not native_agent_receipt_path(checkout).exists()


def test_observer_discovery_fails_closed_on_unreadable_and_exceeded_limits(
    tmp_path, monkeypatch,
):
    case, checkout, helper = _native_checkout(tmp_path, "observer-discovery")
    records = {
        1000: _witness_process(1000, 999, start_ticks="10"),
        1001: _witness_process(1001, 1000, start_ticks="20"),
    }

    def make_observer():
        observer = _observer_stub(checkout, helper)
        monkeypatch.setattr(
            observer, "_read_record",
            lambda pid, boot, script, root: (
                dict(records[pid]), None, False,
            ),
        )
        return observer

    observer = make_observer()
    _install_fake_proc_path(
        monkeypatch, boot_id=_NATIVE_BOOT_ID,
        children={1000: [1001], 1001: []},
        unreadable_children={1001},
    )
    result, failure, candidates = observer._collect_snapshot(
        1000, _NATIVE_BOOT_ID,
    )
    assert result is None
    assert failure == "RACE"
    assert candidates == set()

    # Exceeded thread limit fails closed as LIMIT_REACHED.
    big_threads = {
        1000: [str(index) for index in range(native_module.MAX_WITNESS_THREADS + 1)],
    }
    observer = make_observer()
    _install_fake_proc_path(
        monkeypatch, boot_id=_NATIVE_BOOT_ID,
        children={1000: []}, threads=big_threads,
    )
    result, failure, candidates = observer._collect_snapshot(
        1000, _NATIVE_BOOT_ID,
    )
    assert result is None
    assert failure == "LIMIT_REACHED"
    assert candidates == set()

    # Exceeded parent-edge bound fails closed as LIMIT_REACHED without
    # retaining a partial descendant snapshot.
    many_children = list(range(2000, 2000 + native_module.MAX_WITNESS_PARENT_EDGES + 1))
    expanded = dict(records)
    for child in many_children:
        expanded[child] = _witness_process(child, 1000, start_ticks="30")
    observer = _observer_stub(checkout, helper)
    monkeypatch.setattr(
        observer, "_read_record",
        lambda pid, boot, script, root: (
            dict(expanded[pid]), None, False,
        ),
    )
    _install_fake_proc_path(
        monkeypatch, boot_id=_NATIVE_BOOT_ID,
        children={1000: many_children, **{child: [] for child in many_children}},
    )
    result, failure, candidates = observer._collect_snapshot(
        1000, _NATIVE_BOOT_ID,
    )
    assert result is None
    assert failure == "LIMIT_REACHED"
    assert candidates == set()

    # An unreadable task directory during discovery is also incomplete.
    observer = make_observer()
    _install_fake_proc_path(
        monkeypatch, boot_id=_NATIVE_BOOT_ID,
        children={1000: [1001], 1001: []},
        unreadable_tasks={1001},
    )
    result, failure, candidates = observer._collect_snapshot(
        1000, _NATIVE_BOOT_ID,
    )
    assert result is None
    assert failure == "RACE"
    assert candidates == set()


def test_observer_unjoined_or_unfinished_snapshot_returns_race(tmp_path):
    case, checkout, helper = _native_checkout(tmp_path, "observer-unjoined")
    entered = threading.Event()
    release = threading.Event()
    observer = _CodexHostWitnessObserver(
        checkout_root=checkout, helper_script=helper,
        nonce="5" * 32, interpreter=sys.executable, secrets=[],
        poll_interval=0.001,
    )

    def blocked_poll(_admitted):
        entered.set()
        release.wait(timeout=5)

    observer._poll_once = blocked_poll
    try:
        observer.record_admitted(
            {"pid": os.getpid(), "boot_id": _NATIVE_BOOT_ID, "start_ticks": "1"},
            "P1-00000001",
        )
        assert entered.wait(timeout=2)
        observer.stop_and_join(timeout=0.001)
        assert observer._thread.is_alive()
        witness = observer.witness()
        data = witness.data()
        assert data["observations"] == []
        assert data["incomplete_reason"] == "RACE"
        assert witness.consumed is False
    finally:
        release.set()
        observer.stop_and_join()

    failed_entered = threading.Event()
    failed = _CodexHostWitnessObserver(
        checkout_root=checkout, helper_script=helper,
        nonce="5" * 32, interpreter=sys.executable, secrets=[],
        poll_interval=0.001,
    )

    def failing_poll(_admitted):
        failed_entered.set()
        raise RuntimeError("snapshot aborted")

    failed._poll_once = failing_poll
    try:
        failed.record_admitted(
            {"pid": os.getpid(), "boot_id": _NATIVE_BOOT_ID, "start_ticks": "1"},
            "P1-00000001",
        )
        assert failed_entered.wait(timeout=2)
    finally:
        failed.stop_and_join()
    data = failed.witness().data()
    assert data["observations"] == []
    assert data["incomplete_reason"] == "RACE"


def test_live_same_namespace_host_witness_observes_real_child_process(tmp_path):
    nonce = "8" * 32
    case, checkout, helper = _native_checkout(tmp_path, "live-witness")
    fake_codex = tmp_path / "live-install" / "bin" / "codex"
    fake_codex.parent.mkdir(parents=True)
    shell = os.path.realpath(shutil.which("sh") or "/bin/sh")
    shutil.copyfile(shell, fake_codex)
    fake_codex.chmod(0o755)
    records = _native_records()
    with _BucketResponder(delay=0.05) as responder:
        environment, secrets = _native_helper_environment(responder.endpoint)
        observer = _CodexHostWitnessObserver(
            checkout_root=checkout,
            helper_script=helper,
            nonce=nonce,
            interpreter=sys.executable,
            secrets=secrets,
            poll_interval=0.005,
        )
        command = [
            str(fake_codex), "-c",
            shlex.join([sys.executable, str(helper), nonce]),
        ]
        process = subprocess.Popen(
            command, cwd=checkout, env=environment,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            identity = process_identity(process.pid)
            observer.record_admitted(identity, "P1-00000001")
            stdout, stderr = process.communicate(timeout=60)
        finally:
            observer.stop_and_join()
    assert process.returncode == 0, stderr
    assert stderr == ""
    witness = observer.witness()
    witness_data = witness.data()
    assert witness_data["observations"], "observer did not capture the live helper"
    assert all(secret not in json.dumps(witness_data) for secret in secrets)
    receipt = parse_helper_frame(stdout)
    assert receipt["completed"] is True
    assert not native_agent_receipt_path(checkout).exists()
    validate_native_agent_receipt(
        receipt, adapter_kind="codex", expected_nonce=nonce, records=records,
        expected_process_identity=identity,
        expected_executables={os.path.realpath(str(fake_codex))},
        checkout_root=checkout, secrets=secrets,
        host_witness=witness, expected_attempt_id="P1-00000001",
        expected_helper_interpreter=sys.executable,
        expected_helper_script=str(helper),
    )
    assert witness.consumed is True


def test_host_witness_is_consumed_before_exclusive_persistence(
    tmp_path, monkeypatch,
):
    import test_fixture_verify_e2e as e2e_module

    nonce = "a5" * 16
    codex_identity = {
        "adapter": "codex", "model": "gpt-6-sol", "reasoning_effort": "high",
    }
    case, repo, helper, base_commit = _acceptance_repo(tmp_path, "consume")
    expected_command = _native_helper_command(helper, nonce)
    expected_source = f'QUALIFIED = "{nonce}"\n'
    (repo.root / "src").mkdir()
    (repo.root / "src" / "qualified.py").write_bytes(expected_source.encode("utf-8"))
    payload = _valid_native_frame_payload(tmp_path, nonce)
    frame_text = encode_helper_frame(payload).decode("utf-8")
    records = _native_records()
    holders: dict[str, HostWitness] = {}

    def validate(payload_arg, _evidence):
        witness = _synthetic_host_witness(
            tmp_path, nonce, payload_arg, checkout_root=repo.root,
            exe=str(tmp_path / "install" / "bin" / "codex"),
        )
        holders["witness"] = witness
        validate_native_agent_receipt(
            payload_arg, adapter_kind="codex", expected_nonce=nonce,
            records=records, expected_process_identity={
                "pid": 4242, "boot_id": _NATIVE_BOOT_ID, "start_ticks": "200",
            },
            expected_executables={
                os.path.realpath(str(tmp_path / "install" / "bin" / "codex")),
            },
            checkout_root=repo.root,
            host_witness=witness, expected_attempt_id="P1-00000001",
            expected_helper_interpreter=sys.executable,
            expected_helper_script=str(repo.root / "fixture_native_agent_task.py"),
        )

    stream = _write_native_stream(
        tmp_path / "consume.stdout",
        _codex_helper_events(expected_command, frame_text),
    )
    result = _native_coding_result(stream)
    observed: list[bool] = []
    original = e2e_module._write_receipt_exclusive

    def recording_write(checkout_root, body):
        observed.append(holders["witness"].consumed)
        return original(checkout_root, body)

    monkeypatch.setattr(e2e_module, "_write_receipt_exclusive", recording_write)
    stored, _evidence = _accept_and_persist_native_agent_evidence(
        repo=repo, code_result=result, attempt_id=result.attempt_id,
        adapter_kind="codex", expected_command=expected_command,
        expected_nonce=nonce, checkout_root=repo.root,
        expected_identity=codex_identity,
        expected_process_identity={
            "pid": 4242, "boot_id": _NATIVE_BOOT_ID, "start_ticks": "200",
        },
        base_commit=base_commit, expected_source=expected_source,
        validate_payload=validate,
    )
    assert stored == payload
    assert observed == [True]
    assert native_agent_receipt_path(repo.root).exists()


def test_incomplete_host_witness_never_persists_receipt(tmp_path):
    nonce = "a6" * 16
    codex_identity = {
        "adapter": "codex", "model": "gpt-6-sol", "reasoning_effort": "high",
    }
    case, repo, helper, base_commit = _acceptance_repo(tmp_path, "incomplete-witness")
    expected_command = _native_helper_command(helper, nonce)
    expected_source = f'QUALIFIED = "{nonce}"\n'
    (repo.root / "src").mkdir()
    (repo.root / "src" / "qualified.py").write_bytes(expected_source.encode("utf-8"))
    payload = _valid_native_frame_payload(tmp_path, nonce)
    frame_text = encode_helper_frame(payload).decode("utf-8")
    records = _native_records()
    calls: list[object] = []

    def validate(payload_arg, _evidence):
        calls.append(payload_arg)
        witness = _synthetic_host_witness(
            tmp_path, nonce, payload_arg, checkout_root=repo.root,
            exe=str(tmp_path / "install" / "bin" / "codex"),
            observations=[], incomplete_reason="RACE",
        )
        validate_native_agent_receipt(
            payload_arg, adapter_kind="codex", expected_nonce=nonce,
            records=records, expected_process_identity={
                "pid": 4242, "boot_id": _NATIVE_BOOT_ID, "start_ticks": "200",
            },
            expected_executables={
                os.path.realpath(str(tmp_path / "install" / "bin" / "codex")),
            },
            checkout_root=repo.root,
            host_witness=witness, expected_attempt_id="P1-00000001",
            expected_helper_interpreter=sys.executable,
            expected_helper_script=str(repo.root / "fixture_native_agent_task.py"),
        )

    stream = _write_native_stream(
        tmp_path / "incomplete.stdout",
        _codex_helper_events(expected_command, frame_text),
    )
    result = _native_coding_result(stream)
    with pytest.raises(AssertionError) as failure:
        _accept_and_persist_native_agent_evidence(
            repo=repo, code_result=result, attempt_id=result.attempt_id,
            adapter_kind="codex", expected_command=expected_command,
            expected_nonce=nonce, checkout_root=repo.root,
            expected_identity=codex_identity,
            expected_process_identity={
                "pid": 4242, "boot_id": _NATIVE_BOOT_ID, "start_ticks": "200",
            },
            base_commit=base_commit, expected_source=expected_source,
            validate_payload=validate,
        )
    assert failure.value.code == "FIXTURE_NATIVE_WITNESS_INCOMPLETE"
    assert failure.value.native_witness == {
        "status": "INCOMPLETE",
        "namespace_mode": "UNKNOWN",
        "reason_code": "RACE",
    }
    assert failure.value.native_evidence["host_persistence"] == "NOT_ATTEMPTED"
    assert len(calls) == 1
    assert not native_agent_receipt_path(repo.root).exists()
