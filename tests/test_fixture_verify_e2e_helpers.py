"""Deterministic negative controls for the host-only VERIFY case helpers."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from codegrinder import engine, fixture_lifecycle, fixture_podman
from codegrinder.adapters.pi import PiAdapter, PiAdapterError
from codegrinder.coding_reports import report_path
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
from codegrinder.interfaces import CodingTask, FixtureQualificationTask
from codegrinder.recovery import process_identity, process_status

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
from test_fixture_verify_e2e import (
    _WorkflowCleanupError,
    _assert_one_check_observation,
    _assert_owned_bucket_binding,
    _cleanup_workflow_after_case,
    _quiesce_exact_identity,
    _raise_preserving_primary,
    _s3_head_script,
    _s3_hold_script,
    _s3_negative_then_pass_script,
    _s3_script,
    _wait_for_worker_marker,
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

    def __init__(self, status: int = 200) -> None:
        self.requests: list[tuple[str, str]] = []
        self.status = status
        responder = self

        class Handler(BaseHTTPRequestHandler):
            def _record(self) -> None:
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
