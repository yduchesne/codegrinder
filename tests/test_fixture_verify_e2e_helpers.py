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

from codegrinder.adapters.pi import PiAdapter, PiAdapterError
from codegrinder.coding_reports import report_path
from codegrinder.fixture_coding import build_fixture_child_environment
from codegrinder.fixture_provider import FixtureConnection
from codegrinder.fixture_verify import probe_environment_base
from codegrinder.interfaces import CodingTask, FixtureQualificationTask

from fixture_owned_coding_cli import (
    CHILD_RECEIPT_ENV,
    CODING_ORDINAL_ENV,
    CODING_PHASE_ENV,
    FIXTURE_SPECS_ENV,
    PROBE_RECEIPT_ENV,
    write_owned_coding_cli,
)
from fixture_podman_support import spec_for
from test_fixture_verify_e2e import (
    _assert_owned_bucket_binding,
    _s3_head_script,
    _s3_negative_then_pass_script,
    _s3_script,
    _wait_for_worker_marker,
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
