"""Deterministic negative controls for the host-only VERIFY case helpers."""
from __future__ import annotations

import contextlib
import copy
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
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from codegrinder import check_artifacts, cli, engine, fixture_lifecycle, fixture_podman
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
from codegrinder.run_logging import WorkflowEventLogger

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
import fixture_child_diagnostics as child_diagnostics
from fixture_public_invocation_observer import (
    PublicInvocationObserver,
    public_state_summary,
)
from fixture_podman_support import FakePodman, GitRepo, make_repo, spec_for
import fixture_native_agent_task as native_module
from test_fixture_verify_e2e import (
    NativeHelperEvidence,
    _p25_crash_continuation_command,
    _p25_initial_run_command,
    _p28_parent_public_invocation,
    _PUBLIC_CHECK_MODE_HELD,
    _PUBLIC_CHECK_MODE_TWO,
    _CodexHostWitnessObserver,
    _install_codex_witness_observer,
    _WorkflowCleanupError,
    _accept_and_persist_native_agent_evidence,
    _assert_native_no_preexisting_receipt,
    _assert_native_verify_pair,
    _assert_no_check_metadata,
    _assert_one_check_observation,
    _assert_public_boundary_marker,
    _assert_public_code_observations,
    _assert_public_owned_bucket_bindings,
    _assert_public_phase_observations,
    _assert_public_publication_boundary,
    _assert_verified_coding_report,
    _extract_exact_cli_code,
    _helper_command_matches,
    _assert_owned_bucket_binding,
    _check_native_agent_receipt,
    _cleanup_workflow_after_case,
    _collect_native_helper_evidence,
    _NATIVE_AGENT_HELPER,
    _native_agent_prompt,
    _native_command_instruction,
    _native_helper_command,
    _observed_native_process_form,
    _persist_native_agent_receipt,
    _quiesce_exact_identity,
    _raise_preserving_primary,
    _read_native_agent_receipt,
    _repo_changed_paths,
    _public_check_observation,
    _public_check_script,
    _public_child_command,
    _public_disposable_repo,
    _run_public_child,
    _start_public_child,
    _public_input_digests,
    _public_native_helper_command,
    _public_workflow_baseline,
    _public_workflow_failure_observation,
    _public_workflow_paths,
    _require_native_helper_success,
    _require_public_workflow_interrupt,
    _s3_head_script,
    _s3_hold_script,
    _s3_negative_then_pass_script,
    _s3_script,
    _wait_for_worker_marker,
    _validated_process_form,
    _wait_workflow_launch_and_marker,
    _workflow_cleanup_target,
    _workflow_launch_observation,
    _workflow_state_baseline,
    _write_public_config,
    _write_public_prompt_templates,
    _write_public_roadmap,
    _write_workflow_child_case,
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
    cwd: Path | None = None,
) -> subprocess.CompletedProcess:
    child_environment = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "PYTHONPATH": str(Path(__file__).resolve().parent),
    }
    if environment:
        child_environment.update(environment)
    return subprocess.run(
        [sys.executable, str(path)], capture_output=True, text=True,
        env=child_environment, timeout=60, cwd=cwd,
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


def test_p28_early_child_exit_retains_safe_state_and_observation_code(tmp_path):
    import fixture_child_diagnostics as child_diagnostics

    process = _live_sleep_process()
    try:
        identity = process_identity(process.pid)
        marker = _write_launch_case(tmp_path, identity=identity, phase="READY")
        state_file = tmp_path / "state" / "state.json"
        state = json.loads(state_file.read_text(encoding="utf-8"))
        state["prs"]["P1"]["stage"] = "VERIFY"
        state["prs"]["P1"]["execution"]["fixture_verify_failure"] = {
            "code": "FIXTURE_PROVIDER_UNAVAILABLE",
            "phase": "READY",
        }
        state_file.write_text(json.dumps(state), encoding="utf-8")
        diagnostic_path = fixture_runtime_support.new_child_diagnostic_path(tmp_path)
        child_error = RuntimeError("secret-p28-early-message")
        child_error.code = "FIXTURE_PROVIDER_UNAVAILABLE"
        assert child_diagnostics.emit_child_diagnostic(
            diagnostic_path, child_error,
            state_dir=tmp_path / "state" / "fixtures",
            operation_id="P1-00000001", child_exit_code=7,
        )
        child = subprocess.Popen(
            [
                sys.executable, "-c",
                "import sys, time; time.sleep(0.2); sys.exit(7)",
            ],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        setattr(child, "child_diagnostic_path", diagnostic_path)
        started = time.monotonic()
        with pytest.raises(AssertionError) as raised:
            _wait_workflow_launch_and_marker(
                tmp_path, marker, child, timeout=5.0,
            )
        assert time.monotonic() - started < 5.0
        error = raised.value
        assert error.workflow_child_exit_code == 7
        assert error.workflow_observation == "operation-phase:READY"
        assert error.workflow_stage == "VERIFY"
        assert error.code == "FIXTURE_PROVIDER_UNAVAILABLE"
        assert error.child_diagnostic_path == str(diagnostic_path)
        assert "operation-phase:READY" in str(error)
        assert "secret-p28-early-message" not in str(error)
        parsed = child_diagnostics.read_child_diagnostic(
            diagnostic_path, expected_exit_code=7,
        )
        assert parsed.status == "AVAILABLE"
        assert parsed.error_code == "FIXTURE_PROVIDER_UNAVAILABLE"
        assert parsed.operation_phase == "READY"
        assert "secret-p28-early-message" not in json.dumps(parsed.payload())

        # Hostile saved state fields are never copied into the exception.
        hostile = tmp_path / "hostile"
        hostile.mkdir()
        marker = _write_launch_case(
            hostile, identity=identity, phase="READY", marker=False,
        )
        hostile_state = {
            "prs": {
                "P1": {
                    "stage": "SECRET_STAGE_SENTINEL",
                    "execution": {
                        "id": "P1-00000001",
                        "stage": "SECRET_STAGE_SENTINEL",
                        "status": "RUNNING",
                        "fixture_verify_failure": {
                            "code": "SECRET_CODE_SENTINEL",
                        },
                    },
                },
            },
        }
        (hostile / "state" / "state.json").write_text(
            json.dumps(hostile_state), encoding="utf-8",
        )
        hostile_child = subprocess.Popen(
            [sys.executable, "-c", "import time, sys; time.sleep(0.1); sys.exit(9)"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        with pytest.raises(AssertionError) as hostile_raised:
            _wait_workflow_launch_and_marker(
                hostile, marker, hostile_child, timeout=5.0,
            )
        hostile_error = hostile_raised.value
        assert hostile_error.workflow_child_exit_code == 9
        assert hostile_error.workflow_observation == "marker-missing"
        assert not hasattr(hostile_error, "workflow_stage")
        assert not hasattr(hostile_error, "code")
        assert "SECRET_STAGE_SENTINEL" not in str(hostile_error)
        assert "SECRET_CODE_SENTINEL" not in str(hostile_error)
    finally:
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
    command = shlex.join([sys.executable, str(helper), nonce])
    for adapter_kind, tool_phrase, other_tool in (
        ("codex", "`command_execution`", "`args.command`"),
        ("pi", "`args.command`", "`command_execution`"),
    ):
        prompt, source = _native_agent_prompt(helper, nonce, adapter_kind)
        assert source == f'QUALIFIED = "{nonce}"\n'
        instruction = _native_command_instruction(adapter_kind, command)
        assert instruction in prompt
        assert tool_phrase in prompt and other_tool not in prompt
        for expected in (
            "Follow these steps in order",
            "src/qualified.py",
            nonce,
            command,
            instruction,
            "exactly once",
            "entire tool command",
            "separate call",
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


def test_observer_accepts_exact_relative_helper_argv_only(
    tmp_path, monkeypatch,
):
    import test_fixture_verify_e2e as e2e_module

    fixture = _nested_codex_fixture(tmp_path, "relative-helper-argv")
    checkout = fixture["checkout"]
    helper = fixture["helper"]
    nonce = fixture["nonce"]
    helper_process = fixture["data"]["observations"][0]["processes"][2]
    helper_pid = helper_process["pid"]
    relative = os.path.relpath(helper, checkout)
    assert relative == helper.name
    observer = _observer_stub(checkout, helper, nonce=nonce)

    args = [sys.executable, relative, nonce]
    # Pre-fix witness predicate compared only the absolute helper spelling;
    # the valid relative command was rejected as COMMAND_MISMATCH.
    assert args != [sys.executable, str(helper), nonce]
    pre_fix = copy.deepcopy(fixture["data"])
    pre_fix["observations"][0]["processes"][2]["helper_argv_match"] = False
    with pytest.raises(AssertionError) as rejected:
        _validate_nested_fixture(
            fixture, data=pre_fix, witness=HostWitness(pre_fix),
        )
    assert rejected.value.code == "FIXTURE_PROCESS_IDENTITY_INVALID"
    assert rejected.value.native_witness == {
        "status": "CONTRADICTORY",
        "namespace_mode": "UNKNOWN",
        "reason_code": "COMMAND_MISMATCH",
    }

    def read_record(command, cwd):
        raw = b"\0".join(item.encode("utf-8") for item in command) + b"\0"
        monkeypatch.setattr(
            e2e_module, "_proc_stat", lambda pid: (1001, "100"),
        )
        monkeypatch.setattr(
            e2e_module, "_proc_exe", lambda pid: sys.executable,
        )
        monkeypatch.setattr(
            e2e_module, "_proc_namespace",
            lambda pid: helper_process["namespace"],
        )
        monkeypatch.setattr(
            e2e_module, "_proc_nspid",
            lambda pid: list(helper_process["nspid"]),
        )
        monkeypatch.setattr(e2e_module, "_proc_cwd", lambda pid: cwd)
        monkeypatch.setattr(
            e2e_module, "_proc_cmdline_raw", lambda pid: (raw, True),
        )
        return observer._read_record(
            helper_pid, _NATIVE_BOOT_ID, os.path.realpath(helper),
            os.path.realpath(checkout),
        )

    def witness_data(record):
        data = copy.deepcopy(fixture["data"])
        data["observations"][0]["processes"][2] = copy.deepcopy(record)
        return data

    # The fixed observer accepts the exact checkout-relative command.
    record, failure, candidate = read_record(args, str(checkout))
    assert failure is None
    assert record is not None and candidate is True
    assert record["helper_argv_match"] is True
    assert record["cwd_match"] is True
    fixed = witness_data(record)
    witness = HostWitness(copy.deepcopy(fixed))
    _validate_nested_fixture(fixture, data=fixed, witness=witness)
    assert witness.consumed is True

    # The existing absolute spelling remains accepted.
    absolute_record, failure, candidate = read_record(
        [sys.executable, str(helper), nonce], str(checkout),
    )
    assert failure is None
    assert absolute_record is not None and candidate is True
    assert absolute_record["helper_argv_match"] is True
    absolute_witness = HostWitness(witness_data(absolute_record))
    _validate_nested_fixture(
        fixture, data=witness_data(absolute_record), witness=absolute_witness,
    )
    assert absolute_witness.consumed is True

    # Exact three-item command forms reject every argument mutation.
    command_mismatch = "COMMAND_MISMATCH"
    hostile = [
        ([sys.executable, relative, nonce, "extra"], command_mismatch),
        ([sys.executable, relative, "f" * 32], command_mismatch),
        (["/bin/sh", relative, nonce], command_mismatch),
        ([sys.executable, "./" + relative, nonce], command_mismatch),
        (
            [
                sys.executable,
                os.path.join("..", checkout.name, helper.name),
                nonce,
            ],
            command_mismatch,
        ),
        ([sys.executable, "-c", relative, nonce], command_mismatch),
        ([sys.executable, "other.py", nonce], None),
    ]
    for command, expected_reason in hostile:
        mutated, failure, candidate = read_record(command, str(checkout))
        assert failure is None and mutated is not None, command
        assert mutated["helper_argv_match"] is False, command
        if expected_reason is None:
            assert candidate is False, command
            continue
        assert candidate is True, command
        data = witness_data(mutated)
        witness = HostWitness(copy.deepcopy(data))
        with pytest.raises(AssertionError) as rejected:
            _validate_nested_fixture(fixture, data=data, witness=witness)
        assert rejected.value.native_witness["reason_code"] == expected_reason
        assert witness.consumed is False

    # A checkout-relative alias cannot escape to another directory even when
    # the observed cwd is otherwise the checkout.
    foreign = tmp_path / "foreign-cwd"
    foreign.mkdir()
    shutil.copyfile(helper, foreign / helper.name)
    escaped, failure, candidate = read_record(
        [sys.executable, relative, nonce], str(foreign),
    )
    assert failure is None and escaped is not None
    assert escaped["helper_argv_match"] is False
    assert candidate is False

    # The absolute spelling still requires the observed cwd to be the
    # checkout; a valid absolute command with a foreign cwd is CWD_MISMATCH.
    wrong_cwd, failure, candidate = read_record(
        [sys.executable, str(helper), nonce], str(foreign),
    )
    assert failure is None and wrong_cwd is not None
    assert candidate is True
    assert wrong_cwd["helper_argv_match"] is True
    assert wrong_cwd["cwd_match"] is False
    data = witness_data(wrong_cwd)
    witness = HostWitness(copy.deepcopy(data))
    with pytest.raises(AssertionError) as rejected:
        _validate_nested_fixture(fixture, data=data, witness=witness)
    assert rejected.value.native_witness["reason_code"] == "CWD_MISMATCH"

    # A helper outside the checkout never acquires a relative spelling.
    outside = tmp_path / "outside-helper.py"
    shutil.copyfile(helper, outside)
    outside_observer = _observer_stub(checkout, outside, nonce=nonce)
    assert outside_observer._helper_argv_matches(
        [sys.executable, outside.name, nonce], str(checkout),
        os.path.realpath(outside), os.path.realpath(checkout),
    ) is False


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


# ---------------------------------------------------------------------------
# FIXTURE-06-C public check artifact/result protocol and phase separation
# ---------------------------------------------------------------------------


class _MethodStatusResponder:
    def __init__(self, statuses: dict[str, int]) -> None:
        self.statuses = dict(statuses)
        self.requests: list[tuple[str, str]] = []
        responder = self

        class Handler(BaseHTTPRequestHandler):
            def _respond(self) -> None:
                responder.requests.append((self.command, self.path))
                self.send_response(responder.statuses.get(self.command, 200))
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_PUT(self) -> None:
                self._respond()

            def do_HEAD(self) -> None:
                self._respond()

            def log_message(self, format: str, *args: object) -> None:
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(
            target=self._server.serve_forever, daemon=True,
        )

    @property
    def endpoint(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def __enter__(self) -> "_MethodStatusResponder":
        self._thread.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


def _public_protocol_workspace(
    tmp_path: Path, name: str = "public-protocol",
):
    case = tmp_path / name
    work = case / "work"
    (work / "src").mkdir(parents=True)
    nonce = "c1" * 16
    expected_source = f'QUALIFIED = "{nonce}"\n'
    (work / "src" / "qualified.py").write_text(
        expected_source, encoding="utf-8",
    )
    script = _public_check_script(
        case / "check.py", fixture_id="rustfs", prefix="RUSTFS_",
        nonce=nonce, records=case / "coding-records.jsonl",
        sequence=case / "coding-sequence", label="1",
        check_mode=_PUBLIC_CHECK_MODE_TWO,
    )
    return case, work, script, nonce, expected_source


def _public_protocol_environment(endpoint: str, bucket: str) -> dict[str, str]:
    return {
        "RUSTFS_ENDPOINT": endpoint,
        "RUSTFS_REGION": "us-east-1",
        "RUSTFS_BUCKET": bucket,
        "RUSTFS_ACCESS_KEY": "access-public-check-sentinel",
        "RUSTFS_SECRET_KEY": "secret-public-check-sentinel",
    }


def _public_private_artifact_dir(case: Path, name: str = "check-0-artifacts") -> Path:
    directory = case / name
    directory.mkdir(mode=0o700)
    directory.chmod(0o700)
    return directory


def _read_public_result_file(artifact_dir: Path) -> dict:
    result_path = artifact_dir / "result.json"
    info = result_path.lstat()
    assert not stat.S_ISLNK(info.st_mode) and stat.S_ISREG(info.st_mode)
    assert info.st_uid == os.getuid() and info.st_nlink == 1
    assert info.st_mode & 0o077 == 0
    assert info.st_size <= 16384
    data = json.loads(result_path.read_text(encoding="utf-8"))
    assert set(data) == {"version", "outcome", "exit_code", "reason_code"}
    assert type(data["version"]) is int and data["version"] == 1
    assert isinstance(data["outcome"], str)
    assert data["outcome"] in {
        "PASS", "TEST_FAILURE", "ENVIRONMENT_FAILURE", "UNKNOWN",
    }
    assert type(data["exit_code"]) is int
    assert isinstance(data["reason_code"], str)
    assert re.fullmatch(r"[A-Z][A-Z0-9_]{0,79}", data["reason_code"])
    return data


def _assert_public_protocol_result(
    artifact_dir: Path, *, outcome: str, exit_code: int, reason_code: str,
) -> dict:
    result = _read_public_result_file(artifact_dir)
    assert result == {
        "version": 1,
        "outcome": outcome,
        "exit_code": exit_code,
        "reason_code": reason_code,
    }
    return result


def test_public_check_script_pass_protocol_standalone_and_no_overwrite(tmp_path):
    case, work, script, _nonce, _expected = _public_protocol_workspace(tmp_path)
    bucket = "cg-" + "a" * 32
    artifact_dir = _public_private_artifact_dir(case, "verify-artifact-dir")
    with _BucketResponder() as responder:
        environment = _public_protocol_environment(responder.endpoint, bucket)
        completed = _run(
            script,
            environment={
                **environment,
                CHECK_ARTIFACT_DIR_ENV: str(artifact_dir),
            },
            cwd=work,
        )
        assert completed.returncode == 0, completed.stderr
        assert responder.requests == [
            ("PUT", "/" + bucket),
            ("HEAD", "/" + bucket),
        ]
        _assert_public_protocol_result(
            artifact_dir, outcome="PASS", exit_code=0,
            reason_code="SOURCE_AND_BUCKET_VERIFIED",
        )
        observation_path = artifact_dir / "observation.json"
        info = observation_path.lstat()
        assert not stat.S_ISLNK(info.st_mode) and stat.S_ISREG(info.st_mode)
        assert info.st_uid == os.getuid() and info.st_nlink == 1
        assert info.st_mode & 0o077 == 0 and info.st_size <= 16384
        assert json.loads(observation_path.read_text(encoding="utf-8")) == {
            "fixture_id": "rustfs",
            "bucket": bucket,
            "status": 200,
            "create_status": 200,
            "head_status": 200,
            "ordinal": 1,
        }
        assert sorted(path.name for path in artifact_dir.iterdir()) == [
            "observation.json", "result.json",
        ]
        # Supplied VERIFY provenance takes precedence over coding evidence.
        assert not (case / "coding-records.jsonl").exists()
        assert not (case / "coding-sequence").exists()
        retained = "\n".join([
            completed.stdout, completed.stderr,
            *[
                path.read_text(encoding="utf-8")
                for path in artifact_dir.iterdir()
            ],
        ])
        assert "access-public-check-sentinel" not in retained
        assert "secret-public-check-sentinel" not in retained
        assert "RUSTFS_SECRET_KEY" not in retained
        assert responder.endpoint not in retained

        # A completed invocation preserves its own evidence on replay.
        before = {
            path.name: (path.read_bytes(), path.lstat().st_mode)
            for path in artifact_dir.iterdir()
        }
        replay = _run(
            script,
            environment={
                **environment,
                CHECK_ARTIFACT_DIR_ENV: str(artifact_dir),
            },
            cwd=work,
        )
        assert replay.returncode == 125
        assert "ARTIFACT_DIRECTORY_NOT_EMPTY" in replay.stderr
        assert {
            path.name: (path.read_bytes(), path.lstat().st_mode)
            for path in artifact_dir.iterdir()
        } == before

        # Standalone/coding invocation writes private coding evidence only,
        # without creating or guessing an orchestrator artifact directory.
        standalone = _run(script, environment=environment, cwd=work)
        assert standalone.returncode == 0, standalone.stderr
        records = case / "coding-records.jsonl"
        sequence = case / "coding-sequence"
        assert records.stat().st_mode & 0o077 == 0
        assert sequence.stat().st_mode & 0o077 == 0
        observed = json.loads(records.read_text(encoding="utf-8"))
        assert observed == {
            "fixture_id": "rustfs",
            "bucket": bucket,
            "status": 200,
            "create_status": 200,
            "head_status": 200,
            "ordinal": 1,
        }
        assert sequence.read_text(encoding="utf-8") == "1"
        assert not list(case.glob("check-*-artifacts"))
        assert "secret-public-check-sentinel" not in (
            records.read_text(encoding="utf-8")
            + sequence.read_text(encoding="utf-8")
            + standalone.stdout
            + standalone.stderr
        )


def test_public_check_script_all_result_outcomes_and_fail_closed_directories(
    tmp_path,
):
    case, work, script, _nonce, _expected = _public_protocol_workspace(tmp_path)
    bucket = "cg-" + "b" * 32
    source = work / "src" / "qualified.py"
    original_source = source.read_bytes()

    with _BucketResponder() as responder:
        environment = _public_protocol_environment(responder.endpoint, bucket)

        def run_with(directory: Path, env: dict[str, str]):
            return _run(
                script,
                environment={**env, CHECK_ARTIFACT_DIR_ENV: str(directory)},
                cwd=work,
            )

        # Missing source content is a proved implementation defect.
        source.unlink()
        artifact = _public_private_artifact_dir(case, "missing-source")
        completed = run_with(artifact, environment)
        assert completed.returncode == 21
        _assert_public_protocol_result(
            artifact, outcome="TEST_FAILURE", exit_code=21,
            reason_code="SOURCE_MISSING",
        )
        assert not (artifact / "observation.json").exists()
        source.write_bytes(b"QUALIFIED = wrong\n")
        artifact = _public_private_artifact_dir(case, "wrong-source")
        completed = run_with(artifact, environment)
        assert completed.returncode == 21
        _assert_public_protocol_result(
            artifact, outcome="TEST_FAILURE", exit_code=21,
            reason_code="SOURCE_CONTENT_MISMATCH",
        )
        source.write_bytes(original_source)

        # Missing export is an environment prerequisite failure.
        for missing in ("ENDPOINT", "REGION", "BUCKET", "ACCESS_KEY", "SECRET_KEY"):
            artifact = _public_private_artifact_dir(case, f"missing-{missing}")
            incomplete = dict(environment)
            incomplete.pop("RUSTFS_" + missing)
            completed = run_with(artifact, incomplete)
            assert completed.returncode == 24
            _assert_public_protocol_result(
                artifact, outcome="ENVIRONMENT_FAILURE", exit_code=24,
                reason_code="FIXTURE_EXPORT_MISSING",
            )
            assert not (artifact / "observation.json").exists()

        # Transport failure is an environment prerequisite failure.
        closed_endpoint = f"http://127.0.0.1:{fixture_runtime_support.free_port()}"
        artifact = _public_private_artifact_dir(case, "transport")
        completed = run_with(
            artifact,
            {**environment, "RUSTFS_ENDPOINT": closed_endpoint},
        )
        assert completed.returncode == 25
        _assert_public_protocol_result(
            artifact, outcome="ENVIRONMENT_FAILURE", exit_code=25,
            reason_code="S3_TRANSPORT_FAILURE",
        )
        assert "secret-public-check-sentinel" not in (
            completed.stdout + completed.stderr
        )

        # Source read failure other than absence is environmental.
        source.unlink()
        source.mkdir()
        artifact = _public_private_artifact_dir(case, "source-unavailable")
        completed = run_with(artifact, environment)
        assert completed.returncode == 26
        _assert_public_protocol_result(
            artifact, outcome="ENVIRONMENT_FAILURE", exit_code=26,
            reason_code="SOURCE_UNAVAILABLE",
        )
        source.rmdir()
        source.write_bytes(original_source)

    # Bucket create/head assertion defects are test failures.
    with _MethodStatusResponder({"PUT": 500}) as responder:
        environment = _public_protocol_environment(responder.endpoint, bucket)
        artifact = _public_private_artifact_dir(case, "create-failure")
        completed = _run(
            script,
            environment={
                **environment, CHECK_ARTIFACT_DIR_ENV: str(artifact),
            },
            cwd=work,
        )
        assert completed.returncode == 22
        _assert_public_protocol_result(
            artifact, outcome="TEST_FAILURE", exit_code=22,
            reason_code="BUCKET_CREATE_FAILED",
        )
        assert responder.requests == [("PUT", "/" + bucket)]
    with _MethodStatusResponder({"PUT": 200, "HEAD": 500}) as responder:
        environment = _public_protocol_environment(responder.endpoint, bucket)
        artifact = _public_private_artifact_dir(case, "head-failure")
        completed = _run(
            script,
            environment={
                **environment, CHECK_ARTIFACT_DIR_ENV: str(artifact),
            },
            cwd=work,
        )
        assert completed.returncode == 23
        _assert_public_protocol_result(
            artifact, outcome="TEST_FAILURE", exit_code=23,
            reason_code="BUCKET_HEAD_FAILED",
        )
        assert responder.requests == [
            ("PUT", "/" + bucket), ("HEAD", "/" + bucket),
        ]

    # An unexpected ordinary exception is explicitly UNKNOWN, not a guessed
    # source defect, and the exception text never enters persistent evidence.
    unknown_script = case / "check-unknown.py"
    content = script.read_text(encoding="utf-8").replace(
        "created = client.create_bucket(bucket)",
        "raise RuntimeError('secret-unexpected-check-sentinel')",
        1,
    )
    unknown_script.write_text(content, encoding="utf-8")
    with _BucketResponder() as responder:
        environment = _public_protocol_environment(responder.endpoint, bucket)
        artifact = _public_private_artifact_dir(case, "unknown")
        completed = _run(
            unknown_script,
            environment={
                **environment, CHECK_ARTIFACT_DIR_ENV: str(artifact),
            },
            cwd=work,
        )
    assert completed.returncode == 1
    _assert_public_protocol_result(
        artifact, outcome="UNKNOWN", exit_code=1,
        reason_code="UNEXPECTED_CHECK_FAILURE",
    )
    assert "secret-unexpected-check-sentinel" not in (
        completed.stdout
        + completed.stderr
        + "\n".join(
            path.read_text(encoding="utf-8") for path in artifact.iterdir()
        )
    )

    # Supplied-but-invalid directories fail closed without falling back to
    # coding evidence or writing outside the supplied path.
    records = case / "coding-records.jsonl"
    sequence = case / "coding-sequence"
    for label, raw, expected_reason, env in (
        ("empty", "", "ARTIFACT_DIRECTORY_INVALID", {}),
        ("relative", "relative-artifacts", "ARTIFACT_DIRECTORY_INVALID", {}),
        ("missing", str(case / "missing-artifacts"), "ARTIFACT_DIRECTORY_INVALID", {}),
        (
            "nonprivate", str(case / "nonprivate-artifacts"),
            "ARTIFACT_DIRECTORY_INVALID", {},
        ),
        (
            "symlink", str(case / "symlink-artifacts"),
            "ARTIFACT_DIRECTORY_INVALID", {},
        ),
        (
            "nonempty", str(case / "nonempty-artifacts"),
            "ARTIFACT_DIRECTORY_NOT_EMPTY", {},
        ),
    ):
        if label == "nonprivate":
            target = case / "nonprivate-artifacts"
            target.mkdir(mode=0o755)
            target.chmod(0o755)
        elif label == "symlink":
            target = case / "symlink-artifacts"
            real = _public_private_artifact_dir(case, "symlink-target")
            target.symlink_to(real, target_is_directory=True)
        elif label == "nonempty":
            target = case / "nonempty-artifacts"
            target.mkdir(mode=0o700)
            target.chmod(0o700)
            (target / "earlier.json").write_text(
                '{"case":"earlier"}\n', encoding="utf-8",
            )
        completed = _run(
            script,
            environment={
                **environment, CHECK_ARTIFACT_DIR_ENV: raw, **env,
            },
            cwd=work,
        )
        assert completed.returncode == 125, label
        assert expected_reason in completed.stderr, label
        assert "secret-public-check-sentinel" not in completed.stderr
        assert not records.exists() and not sequence.exists(), label
    retained = case / "nonempty-artifacts" / "earlier.json"
    assert retained.read_text(encoding="utf-8") == '{"case":"earlier"}\n'

    # A supplied directory that cannot be written yields no false PASS.
    with _BucketResponder() as responder:
        environment = _public_protocol_environment(responder.endpoint, bucket)
        read_only = _public_private_artifact_dir(case, "read-only")
        read_only.chmod(0o500)
        try:
            completed = _run(
                script,
                environment={
                    **environment, CHECK_ARTIFACT_DIR_ENV: str(read_only),
                },
                cwd=work,
            )
        finally:
            read_only.chmod(0o700)
        assert completed.returncode == 125
        assert "EVIDENCE_WRITE_FAILED" in completed.stderr
        assert not (read_only / "result.json").exists()


def test_p25_prompt_instructions_match_generated_standalone_check_receipts(tmp_path):
    nonce = "9b" * 16
    command = _native_helper_command(
        tmp_path / "worktree" / "fixture_native_agent_task.py", nonce,
    )
    prompts = tmp_path / "prompts"
    _write_public_prompt_templates(
        prompts, adapter_kind="codex", nonce=nonce,
        helper_command=command, plan_ready=True,
        check_mode=_PUBLIC_CHECK_MODE_TWO,
    )
    expected = f'QUALIFIED = "{nonce}"\n'
    plan_text = (prompts / "plan" / "general.prompt.txt").read_text(
        encoding="utf-8",
    )
    code_text = (prompts / "code" / "general.prompt.txt").read_text(
        encoding="utf-8",
    )
    for label, text in (("plan", plan_text), ("code", code_text)):
        assert "no other files, commits, pushes, receipts or state edits" not in text, label
        assert "Do not create commits, pushes, receipts or state files" not in text, label
        assert "CODEGRINDER_CHECK_ARTIFACT_DIR" in text, label
        assert "two listed mandatory checks" in text, label
        assert (
            "private test-owned standalone observation and order receipts outside the repository"
            in text
        ), label
        assert "receipts directly" in text, label
        assert "observation.json" in text and "result.json" in text, label
        assert (
            "any other repository file besides src/qualified.py" in text
        ), label
        assert "workflow state" in text, label
        assert "commit" in text and "push" in text and "bypass" in text, label
        assert expected.rstrip("\n") in text, label
        assert text.count(command) == 1, label
        assert "src/qualified.py" in text, label

    case = tmp_path / "p25-generated"
    work = case / "work"
    (work / "src").mkdir(parents=True)
    source = work / "src" / "qualified.py"
    source.write_bytes(expected.encode("utf-8"))
    records = case / "standalone-receipts" / "coding-records.jsonl"
    sequence = case / "standalone-receipts" / "coding-sequence"
    checks = []
    for index, (fixture_id, prefix) in enumerate(
        (("rustfs", "RUSTFS_"), ("edge", "EDGE_")), start=1,
    ):
        checks.append((
            fixture_id, prefix,
            _public_check_script(
                case / f"check-{fixture_id}.py", fixture_id=fixture_id,
                prefix=prefix, nonce=nonce, records=records,
                sequence=sequence, label=str(index),
                check_mode=_PUBLIC_CHECK_MODE_TWO,
            ),
        ))
    before_work = {
        str(path.relative_to(work)): path.read_bytes()
        for path in work.rglob("*") if path.is_file()
    }

    def exports(prefix: str, endpoint: str, bucket: str) -> dict[str, str]:
        return {
            prefix + "ENDPOINT": endpoint,
            prefix + "REGION": "us-east-1",
            prefix + "BUCKET": bucket,
            prefix + "ACCESS_KEY": "access-p25-sentinel",
            prefix + "SECRET_KEY": "secret-p25-sentinel",
        }

    with _BucketResponder() as responder:
        buckets = {"rustfs": "cg-" + "a" * 32, "edge": "cg-" + "b" * 32}
        for fixture_id, prefix, script in checks:
            completed = _run(
                script,
                environment=exports(
                    prefix, responder.endpoint, buckets[fixture_id],
                ),
                cwd=work,
            )
            assert completed.returncode == 0, completed.stderr
        observations = [
            json.loads(line)
            for line in records.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        assert _assert_public_code_observations(
            observations, sequence.read_text(encoding="utf-8"),
            ["rustfs", "edge"],
        ) == [buckets["rustfs"], buckets["edge"]]
        assert records.stat().st_mode & 0o077 == 0
        assert sequence.stat().st_mode & 0o077 == 0
        assert source.read_bytes() == expected.encode("utf-8")
        assert {
            str(path.relative_to(work)): path.read_bytes()
            for path in work.rglob("*") if path.is_file()
        } == before_work
        assert not (work / "observation.json").exists()
        assert not (work / "result.json").exists()
        retained_records = records.read_bytes()
        retained_sequence = sequence.read_bytes()

        # Supplied private VERIFY directories take precedence; the coding
        # standalone observation/order receipts remain byte-identical.
        for index, (fixture_id, prefix, script) in enumerate(checks):
            artifact_dir = _public_private_artifact_dir(case, f"verify-{index}")
            completed = _run(
                script,
                environment={
                    **exports(
                        prefix, responder.endpoint, buckets[fixture_id],
                    ),
                    CHECK_ARTIFACT_DIR_ENV: str(artifact_dir),
                },
                cwd=work,
            )
            assert completed.returncode == 0, completed.stderr
            _assert_public_protocol_result(
                artifact_dir, outcome="PASS", exit_code=0,
                reason_code="SOURCE_AND_BUCKET_VERIFIED",
            )
            observation = json.loads(
                (artifact_dir / "observation.json").read_text(encoding="utf-8"),
            )
            assert observation["fixture_id"] == fixture_id
            assert observation["ordinal"] == index + 1
        assert records.read_bytes() == retained_records
        assert sequence.read_bytes() == retained_sequence
        assert source.read_bytes() == expected.encode("utf-8")

        # Wrong source bytes fail before any receipt is appended.
        source.write_bytes(b'QUALIFIED = "wrong"\n')
        failed = _run(
            checks[0][2],
            environment=exports(
                "RUSTFS_", responder.endpoint, buckets["rustfs"],
            ),
            cwd=work,
        )
        assert failed.returncode == 21
        assert "SOURCE_CONTENT_MISMATCH" in failed.stderr
        assert records.read_bytes() == retained_records
        source.write_bytes(expected.encode("utf-8"))

        # Reversed and missing mandatory checks fail the ordered oracle.
        reversed_records = case / "reversed" / "records"
        reversed_sequence = case / "reversed" / "sequence"
        reversed_checks = []
        for index, (fixture_id, prefix) in enumerate(
            (("rustfs", "RUSTFS_"), ("edge", "EDGE_")), start=1,
        ):
            reversed_checks.append((
                fixture_id, prefix,
                _public_check_script(
                    case / f"reversed-{fixture_id}.py",
                    fixture_id=fixture_id, prefix=prefix, nonce=nonce,
                    records=reversed_records, sequence=reversed_sequence,
                    label=str(index), check_mode=_PUBLIC_CHECK_MODE_TWO,
                ),
            ))
        for fixture_id, prefix, script in reversed(reversed_checks):
            completed = _run(
                script,
                environment=exports(
                    prefix, responder.endpoint, buckets[fixture_id],
                ),
                cwd=work,
            )
            assert completed.returncode == 0, completed.stderr
        reversed_observations = [
            json.loads(line)
            for line in reversed_records.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        with pytest.raises(AssertionError):
            _assert_public_code_observations(
                reversed_observations,
                reversed_sequence.read_text(encoding="utf-8"),
                ["rustfs", "edge"],
            )
        missing_records = case / "missing" / "records"
        missing_sequence = case / "missing" / "sequence"
        missing_script = _public_check_script(
            case / "missing-check.py", fixture_id="rustfs", prefix="RUSTFS_",
            nonce=nonce, records=missing_records, sequence=missing_sequence,
            label="1", check_mode=_PUBLIC_CHECK_MODE_TWO,
        )
        completed = _run(
            missing_script,
            environment=exports(
                "RUSTFS_", responder.endpoint, buckets["rustfs"],
            ),
            cwd=work,
        )
        assert completed.returncode == 0, completed.stderr
        missing_observations = [
            json.loads(line)
            for line in missing_records.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        with pytest.raises(AssertionError):
            _assert_public_code_observations(
                missing_observations,
                missing_sequence.read_text(encoding="utf-8"),
                ["rustfs", "edge"],
            )

        # Agent-written receipts are not accepted as provenance: a preexisting
        # forged row makes the two-check observation count fail.
        forged_records = case / "forged" / "records"
        forged_records.parent.mkdir(mode=0o700)
        forged_records.write_text(
            json.dumps({
                "fixture_id": "rustfs", "bucket": "cg-" + "f" * 32,
                "status": 200, "create_status": 200, "head_status": 200,
                "ordinal": 1,
            }) + "\n",
            encoding="utf-8",
        )
        forged_records.chmod(0o600)
        forged_sequence = case / "forged" / "sequence"
        forged_checks = []
        for index, (fixture_id, prefix) in enumerate(
            (("rustfs", "RUSTFS_"), ("edge", "EDGE_")), start=1,
        ):
            forged_checks.append((
                fixture_id, prefix,
                _public_check_script(
                    case / f"forged-{fixture_id}.py",
                    fixture_id=fixture_id, prefix=prefix, nonce=nonce,
                    records=forged_records, sequence=forged_sequence,
                    label=str(index), check_mode=_PUBLIC_CHECK_MODE_TWO,
                ),
            ))
        for fixture_id, prefix, script in forged_checks:
            completed = _run(
                script,
                environment=exports(
                    prefix, responder.endpoint, buckets[fixture_id],
                ),
                cwd=work,
            )
            assert completed.returncode == 0, completed.stderr
        forged_observations = [
            json.loads(line)
            for line in forged_records.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        with pytest.raises(AssertionError):
            _assert_public_code_observations(
                forged_observations,
                forged_sequence.read_text(encoding="utf-8"),
                ["rustfs", "edge"],
            )

        # A preexisting VERIFY artifact is preserved and never overwritten.
        nonempty_dir = _public_private_artifact_dir(case, "nonempty-verify")
        (nonempty_dir / "result.json").write_bytes(b'{"prior":true}\n')
        completed = _run(
            checks[0][2],
            environment={
                **exports(
                    "RUSTFS_", responder.endpoint, buckets["rustfs"],
                ),
                CHECK_ARTIFACT_DIR_ENV: str(nonempty_dir),
            },
            cwd=work,
        )
        assert completed.returncode == 125
        assert "ARTIFACT_DIRECTORY_NOT_EMPTY" in completed.stderr
        assert (nonempty_dir / "result.json").read_bytes() == b'{"prior":true}\n'
        assert source.read_bytes() == expected.encode("utf-8")


def test_public_roadmap_relative_check_commands_resolve_in_managed_worktree(
    tmp_path,
):
    case = tmp_path / "relative-check-control"
    case.mkdir()
    repo = make_repo(case)
    nonce = "e7" * 16
    expected_source = f'QUALIFIED = "{nonce}"\n'
    receipts = case / "receipts"
    receipts.mkdir(mode=0o700)
    receipts.chmod(0o700)
    records = receipts / "check-records.jsonl"
    sequence = receipts / "check-sequence"
    check_paths: list[Path] = []
    roadmap_scripts: list[tuple[str, Path]] = []
    for index, (fixture_id, prefix) in enumerate(
        (("rustfs", "RUSTFS_"), ("edge", "EDGE_")), start=1,
    ):
        script_name = f"check-{fixture_id}.py"
        script = _public_check_script(
            repo.root / script_name, fixture_id=fixture_id, prefix=prefix,
            nonce=nonce, records=records, sequence=sequence,
            label=str(index), check_mode=_PUBLIC_CHECK_MODE_TWO,
        )
        check_paths.append(script)
        roadmap_scripts.append((script_name, script))
    repo.commit("add public check scripts")
    base_commit = repo.git("rev-parse", "HEAD").decode("utf-8").strip()
    roadmap = case / "roadmap.md"
    commands = [
        f"{sys.executable} {script_name}"
        for script_name, _script in roadmap_scripts
    ]
    _write_public_roadmap(
        roadmap, adapter_kind="codex", nonce=nonce,
        helper_command=_native_helper_command(
            case / "fixture_native_agent_task.py", nonce,
        ),
        fixtures=["rustfs", "edge"], checks=commands,
        check_mode=_PUBLIC_CHECK_MODE_TWO,
    )
    worktree = case / "worktrees" / "P1"
    worktree.parent.mkdir(parents=True)
    repo.git(
        "worktree", "add", "-q", "--detach", str(worktree), base_commit,
    )
    try:
        checks_section = roadmap.read_text(encoding="utf-8").split(
            "### Checks\n", 1,
        )[1].strip().splitlines()
        assert checks_section == [f"- {command}" for command in commands]
        for script_name, source in roadmap_scripts:
            target = worktree / script_name
            info = target.lstat()
            assert not stat.S_ISLNK(info.st_mode)
            assert stat.S_ISREG(info.st_mode)
            assert target.read_bytes() == source.read_bytes()
        assert {
            Path(path).name: digest
            for path, digest in _public_input_digests(
                [worktree / name for name, _source in roadmap_scripts],
            ).items()
        } == {
            Path(path).name: digest
            for path, digest in _public_input_digests(check_paths).items()
        }

        # The observed case-directory typo is absent and fails at launch
        # before any coding receipt is appended.
        typo_target = worktree / "reTAINED0" / "check-edge.py"
        assert not typo_target.exists()
        child_environment = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "PYTHONPATH": str(Path(__file__).resolve().parent),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        typo = subprocess.run(
            [sys.executable, "reTAINED0/check-edge.py"],
            cwd=worktree, capture_output=True, text=True, timeout=60,
            env=child_environment,
        )
        assert typo.returncode == 2
        assert "No such file or directory" in typo.stderr
        assert not records.exists() and not sequence.exists()

        # Both listed relative commands resolve and record ordered receipts
        # without dirtying any extra repository path.
        (worktree / "src").mkdir()
        (worktree / "src" / "qualified.py").write_text(
            expected_source, encoding="utf-8",
        )
        changed, status = _repo_changed_paths(GitRepo(worktree))
        assert changed == {"src/qualified.py"}, status
        buckets = {"rustfs": "cg-" + "a" * 32, "edge": "cg-" + "b" * 32}
        prefixes = {"rustfs": "RUSTFS_", "edge": "EDGE_"}
        with _BucketResponder() as responder:
            for fixture_id in ("rustfs", "edge"):
                prefix = prefixes[fixture_id]
                environment = {
                    **child_environment,
                    prefix + "ENDPOINT": responder.endpoint,
                    prefix + "REGION": "us-east-1",
                    prefix + "BUCKET": buckets[fixture_id],
                    prefix + "ACCESS_KEY": "access-relative-control",
                    prefix + "SECRET_KEY": "secret-relative-control",
                }
                completed = subprocess.run(
                    [sys.executable, f"check-{fixture_id}.py"],
                    cwd=worktree, capture_output=True, text=True,
                    timeout=60, env=environment,
                )
                assert completed.returncode == 0, completed.stderr
        observations = [
            json.loads(line)
            for line in records.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        assert _assert_public_code_observations(
            observations, sequence.read_text(encoding="utf-8"),
            ["rustfs", "edge"],
        ) == [buckets["rustfs"], buckets["edge"]]
        assert sequence.read_text(encoding="utf-8") == "12"
        changed_after, status_after = _repo_changed_paths(GitRepo(worktree))
        assert changed_after == {"src/qualified.py"}, status_after
        assert not (worktree / "observation.json").exists()
        assert not (worktree / "result.json").exists()

        # The existing P25 oracle still rejects missing or duplicate receipts.
        with pytest.raises(AssertionError):
            _assert_public_code_observations(
                observations[:1], "1", ["rustfs", "edge"],
            )
        with pytest.raises(AssertionError):
            _assert_public_code_observations(
                [observations[0], observations[0]], "11",
                ["rustfs", "edge"],
            )
    finally:
        repo.git("worktree", "remove", "--force", str(worktree))


def test_public_disposable_old_helper_baseline_rejects_direct_source_write(
    tmp_path,
):
    case = tmp_path / "old-helper-baseline"
    case.mkdir()
    repo = make_repo(case)
    shutil.copyfile(
        _NATIVE_AGENT_HELPER, repo.root / "fixture_native_agent_task.py",
    )
    (repo.root / "fixture_native_agent_task.py").chmod(0o644)
    base_commit = repo.commit("add native agent qualification helper")
    receipts = case / "receipts"
    receipts.mkdir(mode=0o700)
    receipts.chmod(0o700)
    records = receipts / "check-records.jsonl"
    sequence = receipts / "check-sequence"
    worktree = case / "worktrees" / "P1"
    worktree.parent.mkdir(parents=True)
    repo.git(
        "worktree", "add", "-q", "--detach", str(worktree), base_commit,
    )
    try:
        changed, status = _repo_changed_paths(GitRepo(worktree))
        assert changed == set() and status == ""
        assert not (worktree / "src").exists()
        assert not (worktree / "src" / "qualified.py").exists()
        nonce = "a1" * 16
        expected_source = f'QUALIFIED = "{nonce}"\n'
        with pytest.raises(FileNotFoundError) as error:
            (worktree / "src" / "qualified.py").write_text(
                expected_source, encoding="utf-8",
            )
        assert error.value.filename == str(
            worktree / "src" / "qualified.py",
        )
        assert _repo_changed_paths(GitRepo(worktree))[0] == set()
        assert not native_agent_receipt_path(worktree).exists()
        assert not records.exists() and not sequence.exists()
        assert list(receipts.iterdir()) == []
    finally:
        repo.git("worktree", "remove", "--force", str(worktree))
        shutil.rmtree(case, ignore_errors=True)


def test_public_disposable_helper_baseline_allows_direct_source_write(
    tmp_path,
):
    case = tmp_path / "helper-baseline"
    repo, remote = _public_disposable_repo(case, with_helper=True)
    base_commit = repo.git("rev-parse", "HEAD").decode("utf-8").strip()
    worktree = case / "worktrees" / "P1"
    worktree.parent.mkdir(parents=True)
    try:
        repo.git(
            "worktree", "add", "-q", "--detach", str(worktree),
            base_commit,
        )
        tracked = repo.git(
            "ls-tree", "-r", "--name-only", base_commit,
        ).decode("utf-8").splitlines()
        assert "fixtures/rustfs/compose.yaml" in tracked
        assert "fixture_native_agent_task.py" in tracked
        assert "src/.gitkeep" in tracked
        assert repo.git("rev-parse", "origin/main").decode(
            "utf-8",
        ).strip() == base_commit
        remote_head = subprocess.run(
            ["git", "--git-dir", str(remote), "rev-parse", "refs/heads/main"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()
        assert remote_head == base_commit
        changed, status = _repo_changed_paths(GitRepo(worktree))
        assert changed == set() and status == ""
        assert (worktree / "src").is_dir()
        assert (worktree / "src" / ".gitkeep").is_file()
        assert (worktree / "src" / ".gitkeep").read_bytes() == b""
        assert not (worktree / "src" / "qualified.py").exists()
        nonce = "b2" * 16
        expected_source = f'QUALIFIED = "{nonce}"\n'
        (worktree / "src" / "qualified.py").write_text(
            expected_source, encoding="utf-8",
        )
        changed_after, status_after = _repo_changed_paths(GitRepo(worktree))
        assert changed_after == {"src/qualified.py"}, status_after
        assert (worktree / "src" / "qualified.py").read_bytes() == (
            expected_source.encode("utf-8")
        )
        assert (worktree / "src" / ".gitkeep").read_bytes() == b""
    finally:
        try:
            if worktree.exists():
                repo.git("worktree", "remove", "--force", str(worktree))
        finally:
            shutil.rmtree(remote, ignore_errors=True)
            shutil.rmtree(case, ignore_errors=True)


def test_public_disposable_helper_free_baseline_has_no_source_placeholder(
    tmp_path,
):
    case = tmp_path / "helper-free-baseline"
    repo, remote = _public_disposable_repo(case, with_helper=False)
    base_commit = repo.git("rev-parse", "HEAD").decode("utf-8").strip()
    worktree = case / "worktrees" / "P1"
    worktree.parent.mkdir(parents=True)
    try:
        tracked = repo.git(
            "ls-tree", "-r", "--name-only", base_commit,
        ).decode("utf-8").splitlines()
        assert tracked == ["fixtures/rustfs/compose.yaml"]
        assert "src/.gitkeep" not in tracked
        assert not (repo.root / "src").exists()
        repo.git(
            "worktree", "add", "-q", "--detach", str(worktree),
            base_commit,
        )
        assert not (worktree / "src").exists()
        assert not (worktree / "src" / ".gitkeep").exists()
        changed, status = _repo_changed_paths(GitRepo(worktree))
        assert changed == set() and status == ""
    finally:
        try:
            if worktree.exists():
                repo.git("worktree", "remove", "--force", str(worktree))
        finally:
            shutil.rmtree(remote, ignore_errors=True)
            shutil.rmtree(case, ignore_errors=True)


def test_public_phase_oracle_rejects_mixed_code_rows_and_pins_verify_artifacts(
    tmp_path,
):
    fixture_ids = ["rustfs", "edge"]
    prefixes = {"rustfs": "RUSTFS_", "edge": "EDGE_"}
    buckets = {
        "rustfs": "cg-" + "c" * 32,
        "edge": "cg-" + "d" * 32,
    }
    case = tmp_path / "phase"
    case.mkdir()
    work = case / "work"
    (work / "src").mkdir(parents=True)
    nonce = "d2" * 16
    expected_source = f'QUALIFIED = "{nonce}"\n'
    (work / "src" / "qualified.py").write_text(
        expected_source, encoding="utf-8",
    )
    coding_records = case / "records.jsonl"
    coding_sequence = case / "sequence"
    scripts: list[Path] = []
    for index, fixture_id in enumerate(fixture_ids, start=1):
        scripts.append(_public_check_script(
            case / f"check-{fixture_id}.py", fixture_id=fixture_id,
            prefix=prefixes[fixture_id], nonce=nonce,
            records=coding_records, sequence=coding_sequence,
            label=str(index), check_mode=_PUBLIC_CHECK_MODE_TWO,
        ))
    verify_dir = case / "verify"
    verify_dir.mkdir(mode=0o700)
    verify_dir.chmod(0o700)
    metadata_paths: list[Path] = []
    with _BucketResponder() as responder:
        for index, fixture_id in enumerate(fixture_ids):
            environment = {
                "ENDPOINT": responder.endpoint,
                "REGION": "us-east-1",
                "ACCESS_KEY": "access-phase-sentinel",
                "SECRET_KEY": "secret-phase-sentinel",
                "BUCKET": buckets[fixture_id],
            }
            prefix = prefixes[fixture_id]
            exports = {prefix + key: value for key, value in environment.items()}
            # Coding-agent check invocation has no artifact directory.
            coding = _run(
                scripts[index], environment=exports, cwd=work,
            )
            assert coding.returncode == 0, coding.stderr
            artifact_dir = _public_private_artifact_dir(
                verify_dir, f"check-{index}-artifacts",
            )
            verified = _run(
                scripts[index],
                environment={
                    **exports, CHECK_ARTIFACT_DIR_ENV: str(artifact_dir),
                },
                cwd=work,
            )
            assert verified.returncode == 0, verified.stderr
            metadata_path = verify_dir / f"check-{index}.json"
            metadata_path.write_text(json.dumps({
                "index": index,
                "classification": "PASS",
                "exit_code": 0,
                "artifact_dir": str(artifact_dir),
            }), encoding="utf-8")
            metadata_paths.append(metadata_path)
    coding_buckets, verify_buckets, observations = (
        _assert_public_phase_observations(
            fixture_ids=fixture_ids,
            coding_records_path=coding_records,
            coding_sequence_path=coding_sequence,
            verify_dir=verify_dir,
        )
    )
    assert coding_buckets == [buckets[fixture_id] for fixture_id in fixture_ids]
    assert verify_buckets == [buckets[fixture_id] for fixture_id in fixture_ids]
    assert [item["ordinal"] for item in observations] == [1, 2]

    coding_rows = [
        json.loads(line)
        for line in coding_records.read_text(encoding="utf-8").splitlines()
    ]
    # The old shared-log oracle expected exactly two rows but the mixed
    # CODE+VERIFY log contained four; model that pre-fix failure explicitly.
    mixed_rows = coding_rows + coding_rows
    assert len(coding_rows) == len(fixture_ids)
    assert len(mixed_rows) == 4
    assert len(mixed_rows) != len(fixture_ids)
    with pytest.raises(AssertionError, match="exactly one coding check"):
        _assert_public_code_observations(mixed_rows, "1212", fixture_ids)
    with pytest.raises(AssertionError, match="exactly one coding check"):
        _assert_public_code_observations(coding_rows, "12", fixture_ids[:1])

    # Missing, duplicate, reordered and wrong-directory VERIFY metadata fail.
    with pytest.raises(AssertionError):
        _assert_public_phase_observations(
            fixture_ids=fixture_ids,
            coding_records_path=coding_records,
            coding_sequence_path=coding_sequence,
            verify_dir=case / "missing-verify",
        )
    duplicate_dir = case / "duplicate-verify"
    duplicate_dir.mkdir(mode=0o700)
    duplicate_dir.chmod(0o700)
    for name in ("check-0-artifacts", "check-1-artifacts"):
        source_dir = verify_dir / name
        target_dir = duplicate_dir / name
        shutil.copytree(source_dir, target_dir)
        target_dir.chmod(0o700)
    (duplicate_dir / "check-0.json").write_text(
        (verify_dir / "check-0.json").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    (duplicate_dir / "check-1.json").write_text(
        (verify_dir / "check-0.json").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    with pytest.raises(AssertionError):
        _assert_public_phase_observations(
            fixture_ids=fixture_ids,
            coding_records_path=coding_records,
            coding_sequence_path=coding_sequence,
            verify_dir=duplicate_dir,
        )
    reordered_dir = case / "reordered-verify"
    reordered_dir.mkdir(mode=0o700)
    reordered_dir.chmod(0o700)
    for name in ("check-0-artifacts", "check-1-artifacts"):
        target_dir = reordered_dir / name
        shutil.copytree(verify_dir / name, target_dir)
        target_dir.chmod(0o700)
    for index in (0, 1):
        source_metadata = json.loads(
            (verify_dir / f"check-{index}.json").read_text(encoding="utf-8"),
        )
        source_metadata["artifact_dir"] = str(
            reordered_dir / f"check-{index}-artifacts",
        )
        (reordered_dir / f"check-{index}.json").write_text(
            json.dumps(source_metadata), encoding="utf-8",
        )
    swapped = json.loads(
        (reordered_dir / "check-0-artifacts" / "observation.json").read_text(
            encoding="utf-8",
        )
    )
    other = json.loads(
        (reordered_dir / "check-1-artifacts" / "observation.json").read_text(
            encoding="utf-8",
        )
    )
    swapped["fixture_id"], other["fixture_id"] = (
        other["fixture_id"], swapped["fixture_id"],
    )
    (reordered_dir / "check-0-artifacts" / "observation.json").write_text(
        json.dumps(swapped), encoding="utf-8",
    )
    (reordered_dir / "check-1-artifacts" / "observation.json").write_text(
        json.dumps(other), encoding="utf-8",
    )
    with pytest.raises(AssertionError):
        _assert_public_phase_observations(
            fixture_ids=fixture_ids,
            coding_records_path=coding_records,
            coding_sequence_path=coding_sequence,
            verify_dir=reordered_dir,
        )
    wrong_dir_dir = case / "wrong-dir-verify"
    wrong_dir_dir.mkdir(mode=0o700)
    wrong_dir_dir.chmod(0o700)
    for name in ("check-0-artifacts", "check-1-artifacts"):
        target_dir = wrong_dir_dir / name
        shutil.copytree(verify_dir / name, target_dir)
        target_dir.chmod(0o700)
    for index in (0, 1):
        metadata = json.loads(
            (verify_dir / f"check-{index}.json").read_text(encoding="utf-8"),
        )
        metadata["artifact_dir"] = str(
            wrong_dir_dir / f"check-{index}-artifacts",
        )
        (wrong_dir_dir / f"check-{index}.json").write_text(
            json.dumps(metadata), encoding="utf-8",
        )
    metadata0 = json.loads(
        (wrong_dir_dir / "check-0.json").read_text(encoding="utf-8"),
    )
    metadata0["artifact_dir"] = str(
        wrong_dir_dir / "check-1-artifacts",
    )
    (wrong_dir_dir / "check-0.json").write_text(
        json.dumps(metadata0), encoding="utf-8",
    )
    with pytest.raises(AssertionError):
        _assert_public_phase_observations(
            fixture_ids=fixture_ids,
            coding_records_path=coding_records,
            coding_sequence_path=coding_sequence,
            verify_dir=wrong_dir_dir,
        )
    # Wrong-bucket / duplicate identity rows still fail the owned binding oracle.
    coding_owned = [
        {
            "provider": "podman-compose", "namespace": None,
            "instance_id": "e" * 32,
        },
        {
            "provider": "podman-compose", "namespace": None,
            "instance_id": "f" * 32,
        },
    ]
    verify_owned = [
        {
            "provider": "podman-compose", "namespace": None,
            "instance_id": "1" * 32,
        },
        {
            "provider": "podman-compose", "namespace": None,
            "instance_id": "2" * 32,
        },
    ]
    with pytest.raises(AssertionError):
        _assert_public_owned_bucket_bindings(
            coding_owned, verify_owned,
            ["cg-" + item["instance_id"] for item in coding_owned],
            ["cg-" + item["instance_id"] for item in reversed(verify_owned)],
        )


# ---------------------------------------------------------------------------
# FIXTURE-06-C public native command, checkpoint continuity and P28 controls
# ---------------------------------------------------------------------------


def test_public_native_helper_command_is_canonical_absolute_for_prompt_and_collector(
    tmp_path, monkeypatch,
):
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    roadmap = tmp_path / "roadmap.md"
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state-home"))
    state, worktree = _public_workflow_paths(repo_root, roadmap)
    assert not state.exists() and not worktree.exists()
    nonce = "a7" * 16
    helper = worktree / "fixture_native_agent_task.py"
    command = _public_native_helper_command(worktree, nonce)
    assert command == _native_helper_command(helper, nonce)
    assert os.path.isabs(str(helper)) and str(helper) in command
    legacy_relative = shlex.join([
        sys.executable, "fixture_native_agent_task.py", nonce,
    ])
    assert legacy_relative != command
    assert not _helper_command_matches(legacy_relative, command)
    assert _helper_command_matches(command, command)

    prompts = tmp_path / "prompts"
    _write_public_prompt_templates(
        prompts, adapter_kind="codex", nonce=nonce,
        helper_command=command, plan_ready=True,
        check_mode=_PUBLIC_CHECK_MODE_TWO,
    )
    plan_text = (prompts / "plan" / "general.prompt.txt").read_text(encoding="utf-8")
    code_text = (prompts / "code" / "general.prompt.txt").read_text(encoding="utf-8")
    assert command in plan_text and command in code_text
    assert legacy_relative not in plan_text and legacy_relative not in code_text
    roadmap_path = tmp_path / "public-roadmap.md"
    _write_public_roadmap(
        roadmap_path, adapter_kind="codex", nonce=nonce,
        helper_command=command, fixtures=["rustfs"],
        checks=["true", "true"], check_mode=_PUBLIC_CHECK_MODE_TWO,
    )
    roadmap_text = roadmap_path.read_text(encoding="utf-8")
    assert command in roadmap_text and legacy_relative not in roadmap_text
    # Pre-fix source-level control: the old relative prompt representation
    # differs from the canonical absolute checkout command and cannot match it.
    legacy_prompts = tmp_path / "legacy-prompts"
    _write_public_prompt_templates(
        legacy_prompts, adapter_kind="codex", nonce=nonce,
        helper_command=legacy_relative, plan_ready=True,
        check_mode=_PUBLIC_CHECK_MODE_TWO,
    )
    legacy_plan = (
        legacy_prompts / "plan" / "general.prompt.txt"
    ).read_text(encoding="utf-8")
    legacy_code = (
        legacy_prompts / "code" / "general.prompt.txt"
    ).read_text(encoding="utf-8")
    assert legacy_relative in legacy_plan and command not in legacy_plan
    assert legacy_relative in legacy_code and command not in legacy_code

    checkout = tmp_path / "checkout"
    checkout.mkdir()
    helper = checkout / "fixture_native_agent_task.py"
    canonical = _public_native_helper_command(checkout, nonce)
    payload = _valid_native_frame_payload(tmp_path, nonce)
    frame_text = encode_helper_frame(payload).decode("utf-8")
    codex_identity = {
        "adapter": "codex", "model": "gpt-6-sol", "reasoning_effort": "high",
    }
    pi_identity = {
        "adapter": "pi", "provider": "deepseek",
        "model": "deepseek-flash", "reasoning_effort": "high",
    }
    bad_commands = [
        legacy_relative,
        canonical.replace(nonce, "b" * 32),
        _native_helper_command(checkout / "other-helper.py", nonce),
        shlex.join([sys.executable + "-wrong", str(helper), nonce]),
        canonical + " && true",
    ]
    for command_value, expected_match in [
        (canonical, "ONE"),
        *((item, "ZERO") for item in bad_commands),
    ]:
        codex_stream = _write_native_stream(
            tmp_path / "public-codex.stdout",
            _codex_helper_events(
                command_value, frame_text, cwd=str(checkout),
            ),
        )
        codex_result = _native_coding_result(codex_stream)
        codex_evidence = _collect_native_helper_evidence(
            codex_result, adapter_kind="codex",
            attempt_id=codex_result.attempt_id,
            expected_command=canonical, expected_nonce=nonce,
            checkout_root=checkout, expected_identity=codex_identity,
        )
        assert codex_evidence.evidence_complete is True
        assert codex_evidence.match_count == expected_match
        pi_stream = _write_native_stream(
            tmp_path / "public-pi.stdout",
            _pi_helper_events(command_value, frame_text),
        )
        pi_result = _native_coding_result(
            pi_stream, adapter="pi", model="deepseek-flash",
        )
        pi_evidence = _collect_native_helper_evidence(
            pi_result, adapter_kind="pi", attempt_id=pi_result.attempt_id,
            expected_command=canonical, expected_nonce=nonce,
            checkout_root=checkout, expected_identity=pi_identity,
        )
        assert pi_evidence.evidence_complete is True
        assert pi_evidence.match_count == expected_match
    # Wrong cwd remains incomplete even with the exact command.
    wrong_cwd_stream = _write_native_stream(
        tmp_path / "public-wrong-cwd.stdout",
        _codex_helper_events(
            canonical, frame_text, cwd=str(tmp_path / "elsewhere"),
        ),
    )
    wrong_cwd_result = _native_coding_result(wrong_cwd_stream)
    assert _collect_native_helper_evidence(
        wrong_cwd_result, adapter_kind="codex",
        attempt_id=wrong_cwd_result.attempt_id,
        expected_command=canonical, expected_nonce=nonce,
        checkout_root=checkout, expected_identity=codex_identity,
    ).evidence_complete is False


def test_native_task_instruction_is_consistent_for_codex_pi_and_public_producers(
    tmp_path,
):
    nonce = "5e" * 16
    for adapter_kind, tool_phrase, other_tool in (
        ("codex", "one native `command_execution`", "`args.command`"),
        ("pi", "one top-level native `bash` call", "`command_execution`"),
    ):
        case = tmp_path / adapter_kind
        worktree = case / "state" / "worktrees" / "P1"
        helper = worktree / "fixture_native_agent_task.py"
        command = _public_native_helper_command(worktree, nonce)
        assert command == _native_helper_command(helper, nonce)
        assert os.path.isabs(str(helper)) and str(helper) in command
        prompt, source = _native_agent_prompt(helper, nonce, adapter_kind)
        assert source == f'QUALIFIED = "{nonce}"\n'
        prompts = case / "prompts"
        _write_public_prompt_templates(
            prompts, adapter_kind=adapter_kind, nonce=nonce,
            helper_command=command, plan_ready=True,
            check_mode=_PUBLIC_CHECK_MODE_TWO,
        )
        plan_text = (
            prompts / "plan" / "general.prompt.txt"
        ).read_text(encoding="utf-8")
        code_text = (
            prompts / "code" / "general.prompt.txt"
        ).read_text(encoding="utf-8")
        roadmap = case / "roadmap.md"
        _write_public_roadmap(
            roadmap, adapter_kind=adapter_kind, nonce=nonce,
            helper_command=command, fixtures=["rustfs"],
            checks=["true", "true"], check_mode=_PUBLIC_CHECK_MODE_TWO,
        )
        roadmap_text = roadmap.read_text(encoding="utf-8")
        instruction = _native_command_instruction(adapter_kind, command)
        legacy_relative = shlex.join([
            sys.executable, "fixture_native_agent_task.py", nonce,
        ])
        wrong_interpreter = _native_helper_command(helper, nonce).replace(
            sys.executable, sys.executable + "-wrong", 1,
        )
        wrong_nonce = command.replace(nonce, "6f" * 16)
        wrong_path = _native_helper_command(worktree / "other.py", nonce)
        for label, text in (
            ("inherited-prompt", prompt),
            ("public-plan", plan_text),
            ("public-code", code_text),
            ("public-roadmap", roadmap_text),
        ):
            assert command in text, label
            assert instruction in text, label
            assert text.count(command) == 1, label
            assert tool_phrase in text, label
            assert other_tool not in text, label
            assert "entire tool command" in text, label
            assert "no variable expansion" in text, label
            assert "separate call" in text, label
            assert legacy_relative not in text, label
            assert wrong_interpreter not in text, label
            assert wrong_nonce not in text, label
            assert wrong_path not in text, label
            assert "then run exactly once from the repository root:" not in text, label
            assert "Run exactly once from the repository root:" not in text, label
            assert text.index("src/qualified.py") < text.index(command), label
        assert instruction == _native_command_instruction(adapter_kind, command)


def test_noncanonical_native_helper_shape_is_bounded_and_never_qualifies(
    tmp_path,
):
    nonce = "7a" * 16
    helper = tmp_path / "fixture_native_agent_task.py"
    expected_command = _native_helper_command(helper, nonce)
    payload = _valid_native_frame_payload(tmp_path, nonce)
    frame_text = encode_helper_frame(payload).decode("utf-8")
    pi_identity = {
        "adapter": "pi", "provider": "deepseek",
        "model": "deepseek-flash", "reasoning_effort": "high",
    }
    codex_identity = {
        "adapter": "codex", "model": "gpt-6-sol", "reasoning_effort": "high",
    }
    bad_command = f"X=1 ; {expected_command} ; echo $?"
    assert len(shlex.split(bad_command)) == 8
    bad_shape = {
        "expected_path_references": "ONE",
        "interpreter_exact": True,
        "nonce_literal_present": True,
        "nonce_separate_argument": True,
        "extra_shell_syntax": True,
        "terminal_seen": True,
        "frame_parseable_completed": True,
    }
    pi_stream = _write_native_stream(
        tmp_path / "noncanonical-pi.stdout",
        _pi_helper_events(bad_command, frame_text),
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
    assert pi_evidence.match_count == "ZERO"
    assert pi_evidence.terminal_outcome == "UNKNOWN"
    assert pi_evidence.terminal_exit_code is None
    assert pi_evidence.payload is None
    assert pi_evidence.command_shape == bad_shape
    with pytest.raises(AssertionError) as missing:
        _require_native_helper_success(
            pi_evidence, adapter_kind="pi", expected_process_identity={},
        )
    assert missing.value.code == "FIXTURE_NATIVE_EVIDENCE_MISSING"
    native = missing.value.native_evidence
    assert native["helper_match_count"] == "ZERO"
    assert native["terminal_outcome"] == "UNKNOWN"
    assert native["host_persistence"] == "NOT_ATTEMPTED"
    assert native["command_shape"] == bad_shape
    serialized = json.dumps(native)
    assert nonce not in serialized
    assert str(helper) not in serialized
    assert sys.executable not in serialized
    assert frame_text not in serialized

    # The same noncanonical completed call cannot persist a host receipt.
    case, repo, repo_helper, base_commit = _acceptance_repo(
        tmp_path, "pi-shape-rejected",
    )
    expected_source = f'QUALIFIED = "{nonce}"\n'
    (repo.root / "src").mkdir()
    (repo.root / "src" / "qualified.py").write_bytes(
        expected_source.encode("utf-8"),
    )
    repo_command = _native_helper_command(repo_helper, nonce)
    repo_bad = f"X=1 ; {repo_command} ; echo $?"
    repo_stream = _write_native_stream(
        tmp_path / "repo-bad-pi.stdout",
        _pi_helper_events(repo_bad, frame_text),
    )
    repo_result = _native_coding_result(
        repo_stream, adapter="pi", model="deepseek-flash",
    )
    calls: list[dict] = []

    def validate(payload_arg, _evidence):
        calls.append(payload_arg)

    with pytest.raises(AssertionError) as rejected:
        _accept_and_persist_native_agent_evidence(
            repo=repo, code_result=repo_result,
            attempt_id=repo_result.attempt_id, adapter_kind="pi",
            expected_command=repo_command, expected_nonce=nonce,
            checkout_root=repo.root, expected_identity=pi_identity,
            expected_process_identity={}, base_commit=base_commit,
            expected_source=expected_source, validate_payload=validate,
        )
    assert rejected.value.code == "FIXTURE_NATIVE_EVIDENCE_MISSING"
    assert rejected.value.native_evidence["helper_match_count"] == "ZERO"
    assert rejected.value.native_evidence["host_persistence"] == "NOT_ATTEMPTED"
    assert rejected.value.native_evidence["command_shape"] == bad_shape
    assert calls == []
    assert not native_agent_receipt_path(repo.root).exists()

    # Codex retains the same bounded shape observation only.
    codex_stream = _write_native_stream(
        tmp_path / "noncanonical-codex.stdout",
        _codex_helper_events(bad_command, frame_text, cwd=str(tmp_path)),
    )
    codex_result = _native_coding_result(codex_stream)
    codex_evidence = _collect_native_helper_evidence(
        codex_result, adapter_kind="codex", attempt_id=codex_result.attempt_id,
        expected_command=expected_command, expected_nonce=nonce,
        checkout_root=tmp_path, expected_identity=codex_identity,
    )
    assert codex_evidence.match_count == "ZERO"
    assert codex_evidence.command_shape == bad_shape

    # Absent, wrong path, wrong interpreter and wrong nonce stay distinguishable.
    absent_events = [
        {"type": "thread.started", "thread_id": "t"},
        {"type": "item.completed", "item": {
            "type": "agent_message", "text": frame_text,
        }},
        {"type": "turn.completed", "usage": {}},
    ]
    absent_stream = _write_native_stream(tmp_path / "absent.stdout", absent_events)
    absent_result = _native_coding_result(absent_stream)
    absent = _collect_native_helper_evidence(
        absent_result, adapter_kind="codex",
        attempt_id=absent_result.attempt_id,
        expected_command=expected_command, expected_nonce=nonce,
        checkout_root=tmp_path, expected_identity=codex_identity,
    )
    assert absent.match_count == "ZERO"
    assert absent.command_shape == {
        "expected_path_references": "NONE",
        "interpreter_exact": None,
        "nonce_literal_present": None,
        "nonce_separate_argument": None,
        "extra_shell_syntax": None,
        "terminal_seen": None,
        "frame_parseable_completed": None,
    }
    for label, command_text, expected_flags in (
        (
            "wrong-path",
            _native_helper_command(tmp_path / "other.py", nonce),
            {"expected_path_references": "NONE"},
        ),
        (
            "wrong-interpreter",
            shlex.join([sys.executable + "-wrong", str(helper), nonce]),
            {"interpreter_exact": False, "extra_shell_syntax": False},
        ),
        (
            "wrong-nonce",
            shlex.join([sys.executable, str(helper), "c" * 32]),
            {
                "nonce_literal_present": False,
                "nonce_separate_argument": False,
                "extra_shell_syntax": False,
            },
        ),
    ):
        stream = _write_native_stream(
            tmp_path / f"{label}.stdout",
            _codex_helper_events(command_text, frame_text, cwd=str(tmp_path)),
        )
        result = _native_coding_result(stream)
        evidence = _collect_native_helper_evidence(
            result, adapter_kind="codex", attempt_id=result.attempt_id,
            expected_command=expected_command, expected_nonce=nonce,
            checkout_root=tmp_path, expected_identity=codex_identity,
        )
        assert evidence.match_count == "ZERO"
        shape = evidence.command_shape
        assert isinstance(shape, dict)
        for key, value in expected_flags.items():
            assert shape[key] == value, (label, key)
        if "expected_path_references" not in expected_flags:
            assert shape["expected_path_references"] == "ONE"
            assert shape["terminal_seen"] is True
            assert shape["frame_parseable_completed"] is True

    # Multiple top-level related calls are ambiguous, not a qualifying match.
    multiple_events = [
        {"type": "thread.started", "thread_id": "t"},
        {"type": "item.started", "item": {
            "id": "cmd-1", "type": "command_execution",
            "command": bad_command,
        }},
        {"type": "item.completed", "item": {
            "id": "cmd-1", "type": "command_execution",
            "command": bad_command, "status": "completed",
            "exit_code": 0, "output": frame_text,
        }},
        {"type": "item.started", "item": {
            "id": "cmd-2", "type": "command_execution",
            "command": bad_command,
        }},
        {"type": "item.completed", "item": {
            "id": "cmd-2", "type": "command_execution",
            "command": bad_command, "status": "completed",
            "exit_code": 0, "output": frame_text,
        }},
        {"type": "item.completed", "item": {
            "type": "agent_message", "text": "done",
        }},
        {"type": "turn.completed", "usage": {}},
    ]
    multiple_stream = _write_native_stream(
        tmp_path / "multiple.stdout", multiple_events,
    )
    multiple_result = _native_coding_result(multiple_stream)
    multiple = _collect_native_helper_evidence(
        multiple_result, adapter_kind="codex",
        attempt_id=multiple_result.attempt_id,
        expected_command=expected_command, expected_nonce=nonce,
        checkout_root=tmp_path, expected_identity=codex_identity,
    )
    assert multiple.match_count == "ZERO"
    assert multiple.command_shape == {
        "expected_path_references": "MULTIPLE",
        **{key: None for key in bad_shape if key != "expected_path_references"},
    }

    # A nested reference is never qualifying and cannot produce shape ONE.
    nested_events = _pi_helper_events(
        "echo unrelated",
        "done",
        extra_events=[
            {
                "type": "tool_execution_start", "toolCallId": "nested-1",
                "parentToolCallId": "call-1", "toolName": "bash",
                "args": {"command": bad_command},
            },
            {
                "type": "tool_execution_end", "toolCallId": "nested-1",
                "parentToolCallId": "call-1", "toolName": "bash",
                "result": {"content": [{"type": "text", "text": "done"}]},
                "isError": False,
            },
        ],
    )
    nested_stream = _write_native_stream(
        tmp_path / "nested.stdout", nested_events,
    )
    nested_result = _native_coding_result(
        nested_stream, adapter="pi", model="deepseek-flash",
    )
    nested = _collect_native_helper_evidence(
        nested_result, adapter_kind="pi", attempt_id=nested_result.attempt_id,
        expected_command=expected_command, expected_nonce=nonce,
        checkout_root=tmp_path, expected_identity=pi_identity,
    )
    assert nested.match_count == "ZERO"
    assert nested.command_shape == {
        "expected_path_references": "UNKNOWN",
        **{key: None for key in bad_shape if key != "expected_path_references"},
    }

    # Nested exact command is ambiguous incomplete evidence, never qualified.
    nested_exact_events = _pi_helper_events(
        "echo unrelated", "done",
        extra_events=[{
            "type": "tool_execution_start", "toolCallId": "nested-1",
            "parentToolCallId": "call-1", "toolName": "bash",
            "args": {"command": expected_command},
        }],
    )
    nested_exact_stream = _write_native_stream(
        tmp_path / "nested-exact.stdout", nested_exact_events,
    )
    nested_exact_result = _native_coding_result(
        nested_exact_stream, adapter="pi", model="deepseek-flash",
    )
    nested_exact = _collect_native_helper_evidence(
        nested_exact_result, adapter_kind="pi",
        attempt_id=nested_exact_result.attempt_id,
        expected_command=expected_command, expected_nonce=nonce,
        checkout_root=tmp_path, expected_identity=pi_identity,
    )
    assert nested_exact.evidence_complete is False
    assert nested_exact.match_count == "UNKNOWN"
    assert nested_exact.command_shape == {
        "expected_path_references": "UNKNOWN",
        **{key: None for key in bad_shape if key != "expected_path_references"},
    }

    # Incomplete terminal and malformed streams stay incomplete with null flags.
    incomplete_events = [
        event for event in _codex_helper_events(
            bad_command, frame_text, cwd=str(tmp_path),
        )
        if not (
            isinstance(event.get("item"), dict)
            and event["item"].get("id") == "cmd-1"
            and event.get("type") == "item.completed"
        )
    ]
    incomplete_stream = _write_native_stream(
        tmp_path / "incomplete.stdout", incomplete_events,
    )
    incomplete_result = _native_coding_result(incomplete_stream)
    incomplete = _collect_native_helper_evidence(
        incomplete_result, adapter_kind="codex",
        attempt_id=incomplete_result.attempt_id,
        expected_command=expected_command, expected_nonce=nonce,
        checkout_root=tmp_path, expected_identity=codex_identity,
    )
    assert incomplete.evidence_complete is False
    assert incomplete.match_count == "UNKNOWN"
    assert incomplete.command_shape == {
        "expected_path_references": "UNKNOWN",
        **{key: None for key in bad_shape if key != "expected_path_references"},
    }
    malformed_stream = _write_native_stream(
        tmp_path / "malformed.stdout",
        "{bad-json\n",
    )
    malformed_result = _native_coding_result(malformed_stream)
    malformed = _collect_native_helper_evidence(
        malformed_result, adapter_kind="codex",
        attempt_id=malformed_result.attempt_id,
        expected_command=expected_command, expected_nonce=nonce,
        checkout_root=tmp_path, expected_identity=codex_identity,
    )
    assert malformed.evidence_complete is False
    assert malformed.match_count == "UNKNOWN"
    assert malformed.command_shape == {
        "expected_path_references": "UNKNOWN",
        **{key: None for key in bad_shape if key != "expected_path_references"},
    }

    # A malformed frame remains distinct from a completed nonce-matching frame.
    bad_frame_stream = _write_native_stream(
        tmp_path / "bad-frame.stdout",
        _codex_helper_events(bad_command, "not-a-frame", cwd=str(tmp_path)),
    )
    bad_frame_result = _native_coding_result(bad_frame_stream)
    bad_frame = _collect_native_helper_evidence(
        bad_frame_result, adapter_kind="codex",
        attempt_id=bad_frame_result.attempt_id,
        expected_command=expected_command, expected_nonce=nonce,
        checkout_root=tmp_path, expected_identity=codex_identity,
    )
    assert bad_frame.match_count == "ZERO"
    assert bad_frame.command_shape["frame_parseable_completed"] is False
    assert bad_frame.command_shape["terminal_seen"] is True


def test_p25_private_public_input_discontinuity_and_change_detection(
    tmp_path, monkeypatch,
):
    from codegrinder import cli

    old_case = tmp_path / "old-private"
    old_case.mkdir()
    old_repo = make_repo(old_case)
    _write_workflow_child_case(
        old_case, old_repo, ["true"], fixture_ids=("rustfs",),
    )
    old_spec = spec_for("rustfs", export_prefix="RUSTFS_")
    old_roadmap = (old_case / "roadmap.md").read_text(encoding="utf-8")
    assert old_spec.startup_timeout_seconds == 60
    assert "command-timeout-seconds: 120" in old_roadmap
    assert not (old_case / "grind.toml").exists()

    new_case = tmp_path / "new-public"
    new_case.mkdir()
    config = new_case / "grind.toml"
    roadmap = new_case / "roadmap.md"
    guide = new_case / "guide.md"
    prompts = new_case / "prompts"
    identity = {
        "adapter": "codex", "model": "gpt-6-sol", "reasoning_effort": "high",
    }
    _write_public_config(
        config, fixtures=[("rustfs", "RUSTFS_")],
        code_identity=identity, prompts_dir=prompts,
    )
    _write_public_prompt_templates(
        prompts, adapter_kind="codex", nonce="c1" * 16,
        helper_command="helper", plan_ready=True,
        check_mode=_PUBLIC_CHECK_MODE_TWO,
    )
    _write_public_roadmap(
        roadmap, adapter_kind="codex", nonce="c1" * 16,
        helper_command="helper", fixtures=["rustfs"],
        checks=["true", "true"], check_mode=_PUBLIC_CHECK_MODE_TWO,
    )
    guide.write_text("# Guide\n", encoding="utf-8")
    loaded = cli.load_config(config)
    assert loaded.fixtures["rustfs"].startup_timeout_seconds == 120
    assert isinstance(loaded.definition_sha256, str) and loaded.definition_sha256

    def normalized_old() -> dict[str, object]:
        return {
            "config_definition": None,
            "roadmap_text": old_roadmap,
            "selection": ["rustfs"],
            "startup_timeout_seconds": old_spec.startup_timeout_seconds,
        }

    def normalized_new() -> dict[str, object]:
        return {
            "config_definition": loaded.definition_sha256,
            "roadmap_text": roadmap.read_text(encoding="utf-8"),
            "selection": ["rustfs"],
            "startup_timeout_seconds": loaded.fixtures[
                "rustfs"
            ].startup_timeout_seconds,
        }

    assert normalized_old() != normalized_new()
    paths = [config, roadmap, guide, *sorted(prompts.rglob("*.txt"))]
    before = _public_input_digests(paths)
    # A changed public configuration, fixture definition or selection pin is
    # detected by the same digest/snapshot control used around continuation.
    config.write_text(
        config.read_text(encoding="utf-8").replace(
            "RUSTFS_PORT = 9000", "RUSTFS_PORT = 9002",
        ),
        encoding="utf-8",
    )
    assert _public_input_digests(paths) != before
    assert _public_input_digests([roadmap, guide]) == {
        str(path): before[str(path)] for path in [roadmap, guide]
    }
    changed_definition = cli.load_config(config).definition_sha256
    assert changed_definition != loaded.definition_sha256
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state-home"))
    state, worktree = _public_workflow_paths(old_repo.root, roadmap)
    assert not state.exists() and not worktree.exists()


def test_p25_publication_boundary_requires_specific_interception_not_exit_code(
    tmp_path,
):
    worktree = tmp_path / "worktree"
    helper_command = _public_native_helper_command(worktree, "d1" * 16)
    identity = {
        "adapter": "codex", "model": "gpt-6-sol", "reasoning_effort": "high",
    }
    reason = "PublicationError: QUALIFICATION_PUBLICATION_INTERCEPTED"
    interception_stop = f"STOP: {reason}\n"

    def proper_entry():
        return {
            "stage": "STOPPED",
            "stopped_reason": reason,
            "history": [
                {
                    "from": "VERIFY", "to": "PUBLISH",
                    "reason": "all configured checks passed",
                },
                {"from": "PUBLISH", "to": "STOPPED", "reason": reason},
            ],
            "execution": {
                "id": "P1-00000005", "pr_id": "P1",
                "stage": "PUBLISH", "status": "FAILED",
            },
            "published_head": None,
            "pr_number": None,
        }

    def proper_observation():
        return {
            "invoked": 1,
            "calls": [{
                "stage": "PUBLISH", "published_head": None,
                "pr_number": None,
            }],
        }

    def assert_boundary(
        *, entry=None, observation=None, output=interception_stop,
        truncated=False,
    ):
        _assert_public_publication_boundary(
            entry=proper_entry() if entry is None else entry,
            publication_observation=(
                proper_observation() if observation is None else observation
            ),
            observed={}, worktree=worktree, nonce="d1" * 16,
            helper_command=helper_command, identity=identity,
            output=output, stderr_truncated=truncated,
        )

    assert_boundary()

    def reject_unclassified(entry, observation):
        with pytest.raises(AssertionError) as raised:
            assert_boundary(entry=entry, observation=observation)
        assert "required durable PUBLISH transition" in str(raised.value)
        assert getattr(raised.value, "workflow_stage", None) in {
            "STOPPED", "UNCLASSIFIED",
        }

    missing_history = proper_entry()
    missing_history["history"] = []
    reject_unclassified(missing_history, proper_observation())
    reject_unclassified(proper_entry(), {"invoked": 0, "calls": []})
    duplicate_interception = proper_observation()
    duplicate_interception["invoked"] = 2
    duplicate_interception["calls"].append({
        "stage": "PUBLISH", "published_head": None, "pr_number": None,
    })
    reject_unclassified(proper_entry(), duplicate_interception)
    wrong_stage_interception = proper_observation()
    wrong_stage_interception["calls"][0]["stage"] = "VERIFY"
    reject_unclassified(proper_entry(), wrong_stage_interception)
    published_interception = proper_observation()
    published_interception["calls"][0]["published_head"] = "a" * 40
    reject_unclassified(proper_entry(), published_interception)

    def reject_boundary(
        *, entry=None, observation=None, output=interception_stop,
        truncated=False, message="",
    ):
        with pytest.raises(AssertionError) as raised:
            assert_boundary(
                entry=entry, observation=observation, output=output,
                truncated=truncated,
            )
        assert message in str(raised.value)
        assert not getattr(raised.value, "workflow_stage", None)

    entry = proper_entry()
    entry["stage"] = "PUBLISH"
    reject_boundary(entry=entry, message="top-level STOPPED")
    entry = proper_entry()
    entry["stopped_reason"] = "StopWorkflow: OTHER"
    reject_boundary(entry=entry, message="interception stop reason")
    entry = proper_entry()
    entry["history"].insert(1, {
        "from": "VERIFY", "to": "PUBLISH", "reason": "duplicate",
    })
    reject_boundary(entry=entry, message="exactly one PUBLISH transition")
    entry = proper_entry()
    entry["history"] = [
        {
            "from": "VERIFY", "to": "PUBLISH",
            "reason": "all configured checks passed",
        },
    ]
    reject_boundary(
        entry=entry,
        message="final PUBLISH-to-STOPPED transition",
    )
    entry = proper_entry()
    entry["history"][-1]["reason"] = "StopWorkflow: OTHER"
    reject_boundary(
        entry=entry,
        message="final PUBLISH-to-STOPPED transition",
    )
    entry = proper_entry()
    entry["history"][-1]["from"] = "VERIFY"
    reject_boundary(
        entry=entry,
        message="final PUBLISH-to-STOPPED transition",
    )
    entry = proper_entry()
    entry.pop("execution")
    reject_boundary(entry=entry, message="retained execution record")
    entry = proper_entry()
    entry["execution"]["stage"] = "VERIFY"
    reject_boundary(entry=entry, message="PUBLISH execution stage")
    entry = proper_entry()
    entry["execution"]["status"] = "SUCCEEDED"
    reject_boundary(entry=entry, message="FAILED PUBLISH execution")
    entry = proper_entry()
    entry["published_head"] = "a" * 40
    reject_boundary(entry=entry, message="published_head")
    entry = proper_entry()
    entry["pr_number"] = 7
    reject_boundary(entry=entry, message="pr_number")

    for output, truncated in [
        ("", False),
        (interception_stop * 2, False),
        ("STOP: PLANNING_BLOCKED: old-stop\n", False),
        ("STOP: PLANNING_BLOCKED: old-stop\n" + interception_stop, False),
        ("STOP: PublicationError:QUALIFICATION_PUBLICATION_INTERCEPTED\n", False),
        (interception_stop, True),
    ]:
        reject_boundary(
            output=output, truncated=truncated,
            message="one exact untruncated interception STOP",
        )

    assert _extract_exact_cli_code(
        "STOP: QUALIFICATION_PUBLICATION_INTERCEPTED\n",
        {"QUALIFICATION_PUBLICATION_INTERCEPTED"},
    ) == "QUALIFICATION_PUBLICATION_INTERCEPTED"
    assert _extract_exact_cli_code(
        "secret QUALIFICATION_PUBLICATION_INTERCEPTED\n",
        {"QUALIFICATION_PUBLICATION_INTERCEPTED"},
    ) is None


def test_p28_early_child_exit_never_inherits_stale_interrupted_code(
    tmp_path,
):
    case = tmp_path / "early"
    case.mkdir()
    process = _live_sleep_process()
    try:
        identity = process_identity(process.pid)
        marker = _write_launch_case(
            case, identity=identity, phase="READY", marker=False,
            attempt_id="P1-00000003",
        )
        state_file = case / "state" / "state.json"
        state = json.loads(state_file.read_text(encoding="utf-8"))
        state["prs"]["P1"]["stage"] = "VERIFY"
        state["prs"]["P1"]["execution"]["fixture_verify_failure"] = {
            "code": "FIXTURE_INTERRUPTED", "phase": "READY",
        }
        state_file.write_text(json.dumps(state), encoding="utf-8")
        baseline = _workflow_state_baseline(case)
        diagnostic_directory = tmp_path / "private-return"
        diagnostic_directory.mkdir(mode=0o700)
        diagnostic_directory.chmod(0o700)
        diagnostic_path = diagnostic_directory / "child.json"
        assert child_diagnostics.emit_child_return(
            diagnostic_path, child_exit_code=2, error_code=None,
            workflow_stage="VERIFY", attempt_id="P1-00000003",
        )
        child = subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.exit(2)"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        setattr(child, "child_diagnostic_path", diagnostic_path)
        with pytest.raises(AssertionError) as raised:
            _wait_workflow_launch_and_marker(
                case, marker, child, timeout=5.0,
                baseline_state=baseline,
            )
        error = raised.value
        assert error.workflow_child_exit_code == 2
        assert error.workflow_observation == "marker-missing"
        assert error.workflow_stage == "VERIFY"
        assert error.workflow_attempt_id == "P1-00000003"
        assert not hasattr(error, "code"), "stale interrupted code was attached"
        parsed = child_diagnostics.read_child_diagnostic(
            diagnostic_path, expected_exit_code=2,
        )
        assert parsed.record_type == "return"
        assert parsed.child_exit_code == 2
        assert parsed.error_code is None
        assert "FIXTURE_INTERRUPTED" not in json.dumps(parsed.payload())
        # A fresh durable transition on this invocation is still accepted.
        state["prs"]["P1"]["execution"]["fixture_verify_failure"] = {
            "code": "FIXTURE_PROVIDER_UNAVAILABLE", "phase": "READY",
        }
        state_file.write_text(json.dumps(state), encoding="utf-8")
        stage, code, attempt_id = __import__(
            "test_fixture_verify_e2e", fromlist=["_workflow_early_exit_state_fields"],
        )._workflow_early_exit_state_fields(
            case, "P1", baseline=baseline,
        )
        assert stage == "VERIFY"
        assert code == "FIXTURE_PROVIDER_UNAVAILABLE"
        assert attempt_id is None
    finally:
        _stop_process(process)


def test_check_metadata_absence_guard_consumes_glob_and_blocks_continuation(
    tmp_path,
):
    empty = tmp_path / "empty"
    empty.mkdir()
    # Pre-fix behavior: an unconsumed generator is always truthy, so the old
    # predicate failed even with zero matching metadata files.
    with pytest.raises(AssertionError):
        assert not empty.glob("check-*.json")

    def continue_after_guard(verify_dir: Path) -> list[str]:
        _assert_no_check_metadata(verify_dir)
        return ["launch", "publication"]

    assert _assert_no_check_metadata(empty) is None
    assert continue_after_guard(empty) == ["launch", "publication"]

    absent = tmp_path / "absent"
    assert _assert_no_check_metadata(absent) is None
    assert continue_after_guard(absent) == ["launch", "publication"]

    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()
    (unrelated / "check-0.txt").write_text("not metadata", encoding="utf-8")
    (unrelated / "observation.json").write_text("{}", encoding="utf-8")
    assert _assert_no_check_metadata(unrelated) is None
    assert continue_after_guard(unrelated) == ["launch", "publication"]

    metadata = tmp_path / "metadata"
    metadata.mkdir()
    (metadata / "check-0.json").write_text("{}", encoding="utf-8")
    with pytest.raises(AssertionError):
        continue_after_guard(metadata)
    advanced: list[str] = []
    with pytest.raises(AssertionError):
        _assert_no_check_metadata(metadata)
        advanced.append("launch")
    assert advanced == []


def test_p25_checkpoint_assertion_rejects_unexpected_exit_with_safe_evidence(
    tmp_path,
):
    secret = "secret-p25-checkpoint-child"
    diagnostic_path = fixture_runtime_support.new_child_diagnostic_path(tmp_path)
    assert child_diagnostics.emit_child_return(
        diagnostic_path, child_exit_code=2,
        error_code="FIXTURE_PROVIDER_UNAVAILABLE",
        workflow_stage="VERIFY", attempt_id="P1-00000003",
    )
    parsed = child_diagnostics.read_child_diagnostic(
        diagnostic_path, expected_exit_code=2,
    )
    assert parsed.status == "AVAILABLE"
    assert parsed.record_type == "return"
    assert secret not in json.dumps(parsed.payload())

    with pytest.raises(AssertionError) as raised:
        _require_public_workflow_interrupt(2, diagnostic_path)
    error = raised.value
    assert error.workflow_child_exit_code == 2
    assert error.child_diagnostic_path == str(diagnostic_path)
    assert str(error) == "workflow child returned an unexpected exit status"
    assert secret not in str(error)

    # The exact interrupted return remains the only accepted checkpoint exit.
    assert _require_public_workflow_interrupt(130, diagnostic_path) is None
    for value in (True, 130.0, "130", None, 1, -2, 129, 131, 255):
        with pytest.raises(AssertionError):
            _require_public_workflow_interrupt(value, diagnostic_path)


def test_p25_checkpoint_requires_valid_marker_and_state_with_interrupt_control(
    tmp_path,
):
    diagnostic_path = fixture_runtime_support.new_child_diagnostic_path(tmp_path)
    assert child_diagnostics.emit_child_return(
        diagnostic_path, child_exit_code=130,
        workflow_stage="VERIFY", attempt_id="P1-00000003",
    )
    expected_attempt_id = "P1-00000003"
    marker = tmp_path / "before-verify-admission"
    marker.write_text(json.dumps({
        "version": 1,
        "boundary": "before_verify_admission",
        "pr_id": "P1",
        "attempt_id": expected_attempt_id,
        "stage": "VERIFY",
        "operation_id": expected_attempt_id,
        "operation_phase": "READY",
        "workload_launched": False,
    }), encoding="utf-8")
    marker.chmod(0o600)
    state = {
        "prs": {
            "P1": {
                "execution": {
                    "id": expected_attempt_id,
                    "stage": "VERIFY",
                    "status": "RUNNING",
                    "launch_state": "NOT_STARTED",
                    "process": None,
                },
            },
        },
    }

    def accept_checkpoint(returncode: object) -> bool:
        _require_public_workflow_interrupt(returncode, diagnostic_path)
        _assert_public_boundary_marker(
            marker, expected_attempt_id=expected_attempt_id,
        )
        execution = state["prs"]["P1"]["execution"]
        assert execution["id"] == expected_attempt_id
        assert execution["stage"] == "VERIFY"
        assert execution["status"] == "RUNNING"
        assert execution["launch_state"] == "NOT_STARTED"
        assert execution["process"] is None
        return True

    assert accept_checkpoint(130) is True
    # A valid marker and state never turn an ordinary child exit into an
    # accepted interruption.
    with pytest.raises(AssertionError):
        accept_checkpoint(2)

    wrong_attempt_marker = tmp_path / "wrong-attempt"
    wrong_attempt_marker.write_text(marker.read_text(encoding="utf-8"), encoding="utf-8")
    wrong_attempt_marker.chmod(0o600)
    with pytest.raises(AssertionError):
        _assert_public_boundary_marker(
            wrong_attempt_marker, expected_attempt_id="P1-00000004",
        )
    marker.write_text(json.dumps({
        "version": 1,
        "boundary": "before_verify_admission",
        "pr_id": "P1",
        "attempt_id": expected_attempt_id,
        "stage": "VERIFY",
        "operation_id": expected_attempt_id,
        "operation_phase": "READY",
        "workload_launched": True,
    }), encoding="utf-8")
    marker.chmod(0o600)
    with pytest.raises(AssertionError):
        accept_checkpoint(130)
    state["prs"]["P1"]["execution"]["stage"] = "PLAN"
    marker.write_text(json.dumps({
        "version": 1,
        "boundary": "before_verify_admission",
        "pr_id": "P1",
        "attempt_id": expected_attempt_id,
        "stage": "VERIFY",
        "operation_id": expected_attempt_id,
        "operation_phase": "READY",
        "workload_launched": False,
    }), encoding="utf-8")
    marker.chmod(0o600)
    with pytest.raises(AssertionError):
        accept_checkpoint(130)


def test_public_check_script_verify_hold_never_reports_pass(tmp_path):
    case = tmp_path / "hold"
    work = case / "work"
    (work / "src").mkdir(parents=True)
    nonce = "e1" * 16
    expected_source = f'QUALIFIED = "{nonce}"\n'
    source = work / "src" / "qualified.py"
    source.write_text(expected_source, encoding="utf-8")
    receipts = tmp_path / "receipts"
    receipts.mkdir(mode=0o700)
    receipts.chmod(0o700)
    marker = receipts / "check-start"
    records = receipts / "records.jsonl"
    sequence = receipts / "sequence"
    script = _public_check_script(
        case / "check.py", fixture_id="rustfs", prefix="RUSTFS_",
        nonce=nonce, records=records, sequence=sequence, label="1",
        check_mode=_PUBLIC_CHECK_MODE_HELD, hold_marker=marker,
    )
    bucket = "cg-" + "a" * 32
    with _BucketResponder() as responder:
        environment = _public_protocol_environment(responder.endpoint, bucket)
        # Ordinary CODE/standalone invocation completes and records only the
        # private coding observation; it never creates the hold marker.
        coding = _run(script, environment=environment, cwd=work)
        assert coding.returncode == 0, coding.stderr
        assert not marker.exists()
        rows = [
            json.loads(line)
            for line in records.read_text(encoding="utf-8").splitlines()
        ]
        assert len(rows) == 1 and rows[0]["fixture_id"] == "rustfs"
        assert sequence.read_text(encoding="utf-8") == "1"

        artifact = _public_private_artifact_dir(case, "verify-artifacts")
        child_environment = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "PYTHONPATH": str(Path(__file__).resolve().parent),
            **environment,
            CHECK_ARTIFACT_DIR_ENV: str(artifact),
        }
        child = subprocess.Popen(
            [sys.executable, str(script)], cwd=work,
            env=child_environment,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            deadline = time.monotonic() + 10
            while not marker.exists() and time.monotonic() < deadline:
                if child.poll() is not None:
                    break
                time.sleep(0.02)
            assert marker.is_file(), "VERIFY hold did not create launch marker"
            info = marker.lstat()
            assert info.st_mode & 0o077 == 0 and info.st_nlink == 1
            assert marker.read_bytes() == b"started"
            observation_path = artifact / "observation.json"
            assert observation_path.is_file()
            assert json.loads(observation_path.read_text(encoding="utf-8"))[
                "fixture_id"
            ] == "rustfs"
            assert not (artifact / "result.json").exists()
            # VERIFY did not append to the coding observation log.
            assert len([
                line for line in records.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]) == 1
            assert sequence.read_text(encoding="utf-8") == "1"
            child.kill()
            child.wait(timeout=10)
            assert child.returncode != 0
            assert not (artifact / "result.json").exists()
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=10)

        # A replay cannot reuse the one-shot marker and cannot report PASS.
        replay_artifact = _public_private_artifact_dir(case, "verify-replay")
        replay = _run(
            script,
            environment={
                **environment, CHECK_ARTIFACT_DIR_ENV: str(replay_artifact),
            },
            cwd=work,
        )
        assert replay.returncode == 125
        _assert_public_protocol_result(
            replay_artifact, outcome="ENVIRONMENT_FAILURE", exit_code=125,
            reason_code="ARTIFACT_ENTRY_EXISTS",
        )
        assert (replay_artifact / "result.json").is_file()

        # Source mismatch still fails before any marker or PASS result.
        source.write_text("QUALIFIED = wrong\n", encoding="utf-8")
        failed_marker = receipts / "second-marker"
        failed_script = _public_check_script(
            case / "check-failed.py", fixture_id="rustfs", prefix="RUSTFS_",
            nonce=nonce, records=records, sequence=sequence, label="1",
            check_mode=_PUBLIC_CHECK_MODE_HELD, hold_marker=failed_marker,
        )
        failed_artifact = _public_private_artifact_dir(case, "verify-failed")
        failed = _run(
            failed_script,
            environment={
                **environment, CHECK_ARTIFACT_DIR_ENV: str(failed_artifact),
            },
            cwd=work,
        )
        assert failed.returncode == 21
        _assert_public_protocol_result(
            failed_artifact, outcome="TEST_FAILURE", exit_code=21,
            reason_code="SOURCE_CONTENT_MISMATCH",
        )
        assert not failed_marker.exists()
        assert not (failed_artifact / "observation.json").exists()


def test_public_workflow_child_emits_distinct_return_and_exception_records(
    tmp_path, monkeypatch,
):
    import fixture_public_workflow_child as public_child

    case = tmp_path / "public-child"
    case.mkdir()
    repo = make_repo(case)
    roadmap = case / "roadmap.md"
    roadmap.write_text("# synthetic\n", encoding="utf-8")
    config = case / "grind.toml"
    config.write_text("", encoding="utf-8")
    guide = case / "guide.md"
    guide.write_text("# Guide\n", encoding="utf-8")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state-home"))
    monkeypatch.chdir(repo.root)
    state_dir, _worktree = _public_workflow_paths(repo.root, roadmap)
    state_dir.mkdir(parents=True, mode=0o700)
    (state_dir / "state.json").write_text(json.dumps({
        "prs": {"P1": {"stage": "VERIFY", "execution": {
            "id": "P1-00000005", "stage": "VERIFY", "status": "RUNNING",
        }}},
    }), encoding="utf-8")
    directory = tmp_path / "child-records"
    directory.mkdir(mode=0o700)
    directory.chmod(0o700)

    def normal_return(_argv):
        print("secret-public-child-stdout")
        print(
            "STOP: FIXTURE_PROVIDER_UNAVAILABLE: secret-public-child-stderr",
            file=sys.stderr,
        )
        return 2

    monkeypatch.setattr(public_child.cli, "main", normal_return)
    return_path = directory / "return.json"
    status = public_child.main([
        "--config", str(config), "--roadmap", str(roadmap),
        "--guide", str(guide), "--diagnostic-file", str(return_path),
    ])
    assert status == 2
    record = child_diagnostics.read_child_diagnostic(
        return_path, expected_exit_code=2,
    )
    assert record.status == "AVAILABLE"
    assert record.record_type == "return"
    assert record.child_exit_code == 2
    assert record.error_code == "FIXTURE_PROVIDER_UNAVAILABLE"
    assert record.workflow_stage == "VERIFY"
    assert record.attempt_id == "P1-00000005"
    retained = return_path.read_text(encoding="utf-8")
    assert "secret-public-child" not in retained
    assert "artifact_kind" not in retained

    # An escaping exception remains a distinct exception record, never a
    # fabricated normal-return record.
    def failing(_argv):
        raise RuntimeError("secret-public-child-exception")

    monkeypatch.setattr(public_child.cli, "main", failing)
    exception_path = directory / "exception.json"
    status = public_child.main([
        "--config", str(config), "--roadmap", str(roadmap),
        "--guide", str(guide), "--diagnostic-file", str(exception_path),
    ])
    assert status == 1
    exception = child_diagnostics.read_child_diagnostic(
        exception_path, expected_exit_code=1,
    )
    assert exception.status == "AVAILABLE"
    assert exception.record_type is None
    assert exception.exception_type == "RuntimeError"
    assert exception.child_exit_code == 1
    assert exception.workflow_stage == "VERIFY"
    assert exception.attempt_id == "P1-00000005"
    assert "secret-public-child-exception" not in exception_path.read_text(
        encoding="utf-8",
    )
    assert public_child.parse_cli_error_code(
        "STOP: FIXTURE_CONFIG_INVALID: secret",
    ) == "FIXTURE_CONFIG_INVALID"
    assert public_child.parse_cli_error_code(
        "secret STOP: FIXTURE_CONFIG_INVALID",
    ) is None
    assert public_child.parse_cli_error_code(
        "STOP: SECRET_UNALLOWLISTED_CODE: x",
    ) is None


def test_p25_changed_fixture_selection_pin_refuses_and_preserves_evidence(
    tmp_path,
):
    from types import SimpleNamespace
    from codegrinder import fixture_selection

    entry = {
        "stage": "VERIFY",
        "fixture_selection": {
            "version": 1,
            "cli_additions": [],
            "effective": ["rustfs", "edge"],
        },
        "execution": {
            "id": "P1-00000003", "stage": "VERIFY", "status": "RUNNING",
            "fixture_ids": ["rustfs", "edge"],
        },
    }
    state = {"prs": {"P1": copy.deepcopy(entry)}}
    before = json.dumps(state, sort_keys=True)
    changed_roadmap = SimpleNamespace(
        state=state,
        config={"prs": [{"id": "P1", "fixtures": ["rustfs"]}]},
    )
    with pytest.raises(fixture_selection.FixtureSelectionError):
        fixture_selection.validate_orchestrator_state(changed_roadmap)
    assert json.dumps(state, sort_keys=True) == before
    unchanged = SimpleNamespace(
        state=state,
        config={"prs": [{"id": "P1", "fixtures": ["rustfs", "edge"]}]},
    )
    fixture_selection.validate_orchestrator_state(unchanged)
    assert json.dumps(state, sort_keys=True) == before
    # A displaced or corrupted saved selection pin is also refused without
    # rewriting or deleting the prior checkpoint evidence.
    broken = {"prs": {"P1": {
        "stage": "VERIFY",
        "fixture_selection": {
            "version": 1, "cli_additions": [],
            "effective": ["rustfs"],
        },
        "execution": copy.deepcopy(entry["execution"]),
    }}}
    broken_before = json.dumps(broken, sort_keys=True)
    with pytest.raises(fixture_selection.FixtureSelectionError):
        fixture_selection.validate_orchestrator_state(SimpleNamespace(
            state=broken,
            config={"prs": [{"id": "P1", "fixtures": ["rustfs", "edge"]}]},
        ))
    assert json.dumps(broken, sort_keys=True) == broken_before


def test_p25_public_run_commands_preserve_selection_only_for_initial_fresh_run(
    tmp_path,
):
    config = tmp_path / "grind.toml"
    roadmap = tmp_path / "roadmap.md"
    guide = tmp_path / "guide.md"
    initial = _p25_initial_run_command(config, roadmap, guide)
    assert initial == [
        "run", "--pr", "P1", "--fixtures", "edge",
        "--conf", str(config), "-r", str(roadmap), "-g", str(guide),
    ]
    continuation = _p25_crash_continuation_command(
        config, roadmap, guide,
    )
    assert continuation == [
        "run", "--conf", str(config),
        "-r", str(roadmap), "-g", str(guide),
    ]
    assert "--pr" not in continuation
    assert "P1" not in continuation
    assert not any(
        item in ("--force", "-f", "--fixtures", "resume")
        for item in continuation
    )
    legacy_selected = [
        "run", "--pr", "P1", "--conf", str(config),
        "-r", str(roadmap), "-g", str(guide),
    ]
    assert continuation != legacy_selected


def test_p28_child_command_uses_private_ordinary_mode_only_for_continuation(
    tmp_path, monkeypatch,
):
    import inspect
    import types
    import test_fixture_verify_e2e as e2e

    config = tmp_path / "grind.toml"
    roadmap = tmp_path / "roadmap.md"
    guide = tmp_path / "guide.md"
    marker = tmp_path / "before-verify-admission"
    diagnostic_path = tmp_path / "child.json"

    initial_fault = _public_child_command(
        config, roadmap, guide,
        fault="signal_before_verify_admission", marker=marker,
    )
    assert "--ordinary-run" not in initial_fault
    default = _public_child_command(config, roadmap, guide)
    assert "--ordinary-run" not in default
    ordinary = _public_child_command(
        config, roadmap, guide, ordinary_run=True,
        invocation_id="ab" * 16, invocation_fixtures="rustfs,edge",
    )
    assert "--ordinary-run" in ordinary
    for forbidden in ("--pr", "--fixtures", "--force", "-f"):
        assert forbidden not in ordinary

    captured: dict[str, list[str]] = {}
    original_popen = e2e.subprocess.Popen

    def fake_popen(command, **_kwargs):
        captured["popen"] = list(command)
        return types.SimpleNamespace(
            child_diagnostic_path=None, invocation_id=None,
        )

    monkeypatch.setattr(e2e.subprocess, "Popen", fake_popen)
    try:
        child = _start_public_child(
            tmp_path, config, roadmap, guide,
            diagnostic_path=diagnostic_path, invocation_id="ab" * 16,
            invocation_fixtures="rustfs,edge", ordinary_run=True,
        )
        assert child is not None
        assert "--ordinary-run" in captured["popen"]
        assert "--pr" not in captured["popen"]
        _start_public_child(
            tmp_path, config, roadmap, guide,
            diagnostic_path=diagnostic_path,
        )
        assert "--ordinary-run" not in captured["popen"]
        assert "--pr" not in captured["popen"]
    finally:
        monkeypatch.setattr(e2e.subprocess, "Popen", original_popen)

    def fake_run(command, **_kwargs):
        captured["run"] = list(command)
        return subprocess.CompletedProcess(command, 130, "", "")

    monkeypatch.setattr(e2e.subprocess, "run", fake_run)
    try:
        _run_public_child(
            tmp_path, config, roadmap, guide,
            fault="signal_before_verify_admission",
            marker=marker, diagnostic_path=diagnostic_path,
        )
        assert "--ordinary-run" not in captured["run"]
    finally:
        monkeypatch.undo()

    source = inspect.getsource(e2e._p28_public_workflow_cancellation)
    assert source.count("ordinary_run=True") == 1
    assert source.count("_start_public_child(") == 1


# ---------------------------------------------------------------------------
# FIXTURE-06-C cycle 6 bounded public-failure observation and P28 check evidence
# ---------------------------------------------------------------------------


def _private_child_directory(tmp_path: Path, name: str) -> Path:
    directory = tmp_path / name
    directory.mkdir(mode=0o700, parents=True)
    directory.chmod(0o700)
    return directory


def _write_private_child_file(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(0o600)


def _public_probe_state(tmp_path: Path, name: str = "public-state") -> Path:
    state = tmp_path / name
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    state.chmod(0o700)
    return state


def _write_public_probe_entry(
    state: Path,
    pr_id: str = "P1",
    *,
    counter: int = 1,
    attempt_id: str | None = None,
    stage: str = "PLAN",
    entry_stage: str | None = None,
    step_result: dict | None = None,
    include_audit: bool = True,
    audit_step_result: object = "same",
    step_results: list | None = None,
) -> dict:
    attempt = attempt_id or f"{pr_id}-{counter:08d}"
    entry: dict[str, object] = {
        "attempt_counter": counter,
        "stage": entry_stage if entry_stage is not None else stage,
        "execution": {
            "id": attempt,
            "pr_id": pr_id,
            "stage": stage,
            "status": "SUCCEEDED",
            "step_result": step_result,
        },
    }
    if step_results is None:
        entry["step_results"] = [step_result] if step_result is not None else []
    else:
        entry["step_results"] = step_results
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    state.chmod(0o700)
    state_file = state / "state.json"
    state_file.write_text(
        json.dumps({"prs": {pr_id: entry}}, sort_keys=True),
        encoding="utf-8",
    )
    state_file.chmod(0o600)
    if include_audit:
        attempts = state / "attempts" / pr_id
        attempts.mkdir(mode=0o700, parents=True, exist_ok=True)
        attempts.chmod(0o700)
        audit = {
            "id": attempt,
            "pr_id": pr_id,
            "stage": stage,
            "status": "SUCCEEDED",
        }
        if audit_step_result == "same":
            if step_result is not None:
                audit["step_result"] = step_result
        elif audit_step_result is not None:
            audit["step_result"] = audit_step_result
        audit_path = attempts / f"{attempt}.json"
        audit_path.write_text(json.dumps(audit, sort_keys=True), encoding="utf-8")
        audit_path.chmod(0o600)
    return entry


def _plan_blocked_result(attempt_id: str) -> dict[str, object]:
    return {
        "stage": "PLAN",
        "step": "plan",
        "attempt_id": attempt_id,
        "execution_status": "SUCCEEDED",
        "functional_outcome": "BLOCKED",
        "verdict": "BLOCKED",
        "failure_category": None,
        "error_code": None,
    }


def _public_boundary_identities():
    identity = {
        "adapter": "codex", "model": "gpt-6-sol", "reasoning_effort": "high",
    }
    return identity, "ab" * 16, "helper-command"


def _raise_public_boundary(
    state: Path, baseline: dict, output: str, *,
    entry: dict | None = None,
) -> AssertionError:
    identity, nonce, helper = _public_boundary_identities()
    if entry is None:
        entry = json.loads(
            (state / "state.json").read_text(encoding="utf-8"),
        )["prs"]["P1"]
    with pytest.raises(AssertionError) as raised:
        _assert_public_publication_boundary(
            entry=entry,
            publication_observation={"invoked": 0, "calls": []},
            observed={},
            worktree=Path("/nonexistent/public-worktree"),
            nonce=nonce,
            helper_command=helper,
            identity=identity,
            state_dir=state,
            baseline=baseline,
            output=output,
        )
    return raised.value


def test_public_failure_current_resume_retains_only_allowlisted_stop_and_step(
    tmp_path,
):
    state = _public_probe_state(tmp_path)
    _write_public_probe_entry(
        state, counter=2, attempt_id="P1-00000002", stage="BLOCKER",
        entry_stage="STOPPED",
    )
    baseline = _public_workflow_baseline(state, "P1")
    result = _plan_blocked_result("P1-00000003")
    _write_public_probe_entry(
        state, counter=3, attempt_id="P1-00000003", stage="PLAN",
        entry_stage="STOPPED", step_result=result,
    )
    secret = "secret-public-resume-detail"
    error = _raise_public_boundary(
        state, baseline,
        f"STOP: PLANNING_BLOCKED: {secret}\nmore raw output {secret}\n",
    )
    failure = error.public_workflow_failure
    assert failure == {
        "correlation_status": "CURRENT",
        "workflow_stage": "STOPPED",
        "attempt_id": "P1-00000003",
        "stop_code": "PLANNING_BLOCKED",
        "step_stage": "PLAN",
        "step_verdict": "BLOCKED",
    }
    assert secret not in repr(failure)
    assert secret not in str(error)

    # The exact test-stop token is allowlisted independently of fixture codes.
    state2 = _public_probe_state(tmp_path, "public-state-2")
    _write_public_probe_entry(
        state2, counter=1, attempt_id="P1-00000001", stage="PLAN",
        entry_stage="STOPPED",
    )
    baseline2 = _public_workflow_baseline(state2, "P1")
    result2 = _plan_blocked_result("P1-00000002")
    _write_public_probe_entry(
        state2, counter=2, attempt_id="P1-00000002", stage="PLAN",
        entry_stage="STOPPED", step_result=result2,
    )
    error2 = _raise_public_boundary(
        state2, baseline2,
        "STOP: QUALIFICATION_PUBLICATION_INTERCEPTED: secret-detail\n",
    )
    assert error2.public_workflow_failure["stop_code"] == (
        "QUALIFICATION_PUBLICATION_INTERCEPTED"
    )
    assert "secret-detail" not in json.dumps(error2.public_workflow_failure)


@pytest.mark.parametrize("legacy", [True, False])
def test_p25_failed_code_preserves_attempt_reason_without_inventing_stop_or_verdict(tmp_path, legacy):
    state = _public_probe_state(tmp_path)
    _write_public_probe_entry(state, counter=2, stage="BLOCKER", entry_stage="STOPPED")
    baseline = _public_workflow_baseline(state, "P1")
    code = "FIXTURE_QUALIFICATION_FAILED"
    result = {
        "attempt_id": "P1-00000004", "step": "code", "stage": "CODE",
        "execution_status": "FAILED", "functional_outcome": None, "verdict": None,
        "error_code": "UNCLASSIFIED_EXCEPTION" if legacy else code,
        "failure_category": "PROTOCOL" if legacy else "ENVIRONMENT",
    }
    entry = _write_public_probe_entry(
        state, counter=4, stage="CODE", entry_stage="STOPPED", step_result=result,
    )
    execution = entry["execution"]
    execution.update(status="FAILED", reason_code=code, launch_state="NOT_STARTED")
    if not legacy:
        execution["fixture_probe_failure"] = {"reason": "INVALID_TOOL_RESULT", "target_index": 2}
    entry["stopped_reason"] = "private detail"
    (state / "state.json").write_text(json.dumps({"prs": {"P1": entry}}))
    audit = state / "attempts/P1/P1-00000004.json"
    audit.write_text(json.dumps(execution))
    output = "STOP: FixturePreparationError: FIXTURE_QUALIFICATION_FAILED; operation: private detail"
    failure = _raise_public_boundary(state, baseline, output).public_workflow_failure
    assert failure == {
        "correlation_status": "CURRENT", "workflow_stage": "STOPPED",
        "attempt_id": "P1-00000004", "step_stage": "CODE", "step_verdict": None, "stop_code": None,
        "execution_failure": {
            "execution_status": "FAILED", "failure_category": result["failure_category"],
            "error_code": result["error_code"], "reason_code": code,
            "probe": execution.get("fixture_probe_failure"),
        },
    }
    stale = _public_workflow_failure_observation(state, "P1", _public_workflow_baseline(state), output)
    assert stale["correlation_status"] == "STALE" and "execution_failure" not in stale
    for conflict in (
        {"reason_code": "FIXTURE_TIMEOUT"},
        {"step_result": result | {"error_code": "FIXTURE_TIMEOUT"}},
        {"fixture_probe_failure": {"reason": "SECRET", "target_index": 1}},
        {"status": "SUCCEEDED"},
    ):
        audit.write_text(json.dumps(execution | conflict))
        invalid = _public_workflow_failure_observation(state, "P1", baseline, output)
        assert invalid["correlation_status"] == "INVALID"
        assert "execution_failure" not in invalid
    audit.unlink()
    assert "execution_failure" not in _public_workflow_failure_observation(state, "P1", baseline, output)


def test_public_failure_stale_absent_invalid_and_privacy_controls(tmp_path):
    # Unchanged stopped PLANNING_BLOCKED state (same counter/attempt) is STALE
    # even when the current CLI prints a matching stop token.
    stale_state = _public_probe_state(tmp_path, "stale")
    _write_public_probe_entry(
        stale_state, counter=2, attempt_id="P1-00000002", stage="PLAN",
        entry_stage="STOPPED", step_result=_plan_blocked_result("P1-00000002"),
    )
    stale_baseline = _public_workflow_baseline(stale_state, "P1")
    stale = _raise_public_boundary(
        stale_state, stale_baseline, "STOP: PLANNING_BLOCKED: old cause\n",
    ).public_workflow_failure
    assert stale == {
        "correlation_status": "STALE",
        "workflow_stage": "STOPPED",
        "attempt_id": None,
        "stop_code": "PLANNING_BLOCKED",
        "step_stage": None,
        "step_verdict": None,
    }
    # Without a current invocation STOP line, old saved state alone yields
    # no token even though the stale durable state remains explainable.
    saved_only = _public_workflow_failure_observation(
        stale_state, "P1", stale_baseline, "",
    )
    assert saved_only["correlation_status"] == "STALE"
    assert saved_only["stop_code"] is None

    # Missing state is ABSENT; the current invocation STOP token is retained
    # independently of attempt correlation, but no current cause is inferred.
    missing_state = tmp_path / "missing-state"
    missing_baseline = {
        "status": "ABSENT", "attempt_counter": 0, "attempt_id": None,
        "stage": None, "entry": None, "execution": None,
    }
    missing = _public_workflow_failure_observation(
        missing_state, "P1", missing_baseline,
        "STOP: PLANNING_BLOCKED: secret-detail\n",
    )
    assert missing["correlation_status"] == "ABSENT"
    assert missing["stop_code"] == "PLANNING_BLOCKED"
    assert missing["attempt_id"] is None
    assert "secret-detail" not in json.dumps(missing)

    # Wrong PR has no matching durable state entry.
    wrong_pr = _public_workflow_failure_observation(
        stale_state, "P2", stale_baseline, "STOP: PLANNING_BLOCKED\n",
    )
    assert wrong_pr["correlation_status"] == "ABSENT"
    assert wrong_pr["stop_code"] == "PLANNING_BLOCKED"
    assert wrong_pr["attempt_id"] is None

    # Same counter with a different attempt identity is ambiguous/INVALID.
    def new_attempt_case(
        label: str, *, counter: int = 3, attempt_id: str = "P1-00000003",
        step_result: object = None, audit_step_result: object = "same",
        step_results: list | None = None,
        output: str = "STOP: PLANNING_BLOCKED\n",
    ) -> dict:
        state = _public_probe_state(tmp_path, f"case-{label}")
        _write_public_probe_entry(
            state, counter=2, attempt_id="P1-00000002", stage="PLAN",
            entry_stage="STOPPED",
        )
        baseline = _public_workflow_baseline(state, "P1")
        result = (
            _plan_blocked_result(attempt_id)
            if step_result is None and attempt_id.startswith("P1-")
            else step_result
        )
        _write_public_probe_entry(
            state, counter=counter, attempt_id=attempt_id, stage="PLAN",
            entry_stage="STOPPED", step_result=result,
            audit_step_result=audit_step_result,
            step_results=step_results,
        )
        return _public_workflow_failure_observation(
            state, "P1", baseline, output,
        )

    same_counter = new_attempt_case(
        "same-counter", counter=2, attempt_id="P1-00000099",
    )
    assert same_counter["correlation_status"] == "INVALID"
    wrong_attempt = new_attempt_case(
        "wrong-attempt", counter=3, attempt_id="P1-00000009",
    )
    assert wrong_attempt["correlation_status"] == "INVALID"
    malformed_result = new_attempt_case(
        "malformed-result",
        step_result={
            "stage": "PLAN", "step": "plan", "attempt_id": "P1-00000003",
            "execution_status": "SUCCEEDED", "functional_outcome": "BLOCKED",
            "verdict": "secret verdict with spaces",
            "failure_category": None, "error_code": None,
        },
    )
    assert malformed_result["correlation_status"] == "INVALID"
    wrong_result_attempt = new_attempt_case(
        "wrong-result-attempt",
        step_result=_plan_blocked_result("P1-00000002"),
    )
    assert wrong_result_attempt["correlation_status"] == "INVALID"
    conflicting_audit = new_attempt_case(
        "conflicting-audit",
        audit_step_result=_plan_blocked_result("P1-00000003") | {
            "verdict": "READY",
        },
    )
    assert conflicting_audit["correlation_status"] == "INVALID"
    for invalid in (
        same_counter, wrong_attempt, malformed_result,
        wrong_result_attempt, conflicting_audit,
    ):
        assert invalid["attempt_id"] is None
        assert invalid["stop_code"] == "PLANNING_BLOCKED"
        assert invalid["step_stage"] is None
        assert invalid["step_verdict"] is None

    # Non-allowlisted tokens and secret-bearing text never become stop codes.
    unlisted = new_attempt_case(
        "unlisted", output="STOP: SECRET_UNLISTED_TOKEN: secret-detail\n",
    )
    assert unlisted["correlation_status"] == "CURRENT"
    assert unlisted["stop_code"] is None
    assert "secret" not in json.dumps(unlisted)


def test_public_workflow_failure_schema_decouples_stop_token_and_attempt():
    from fixture_e2e_schema import validate_public_workflow_failure

    stale_with_stop = {
        "correlation_status": "STALE",
        "workflow_stage": "VERIFY",
        "attempt_id": None,
        "stop_code": "PLANNING_BLOCKED",
        "step_stage": None,
        "step_verdict": None,
    }
    assert validate_public_workflow_failure(stale_with_stop) == stale_with_stop
    for invalid in (
        {**stale_with_stop, "attempt_id": "P1-00000004"},
        {**stale_with_stop, "step_stage": "PLAN"},
        {**stale_with_stop, "step_verdict": "BLOCKED"},
        {**stale_with_stop, "stop_code": "SECRET_UNLISTED_TOKEN"},
        {**stale_with_stop, "stop_code": "secret-detail"},
        {**stale_with_stop, "extra": "secret-extra"},
        {
            "correlation_status": "ABSENT", "workflow_stage": None,
            "attempt_id": None, "stop_code": "PLANNING_BLOCKED",
            "step_stage": None, "step_verdict": None,
        } | {"stop_code": 7},
        {k: v for k, v in stale_with_stop.items() if k != "stop_code"},
    ):
        assert validate_public_workflow_failure(invalid) is None
    current_with_stop = {
        "correlation_status": "CURRENT",
        "workflow_stage": "STOPPED",
        "attempt_id": "P1-00000003",
        "stop_code": "PLANNING_BLOCKED",
        "step_stage": "PLAN",
        "step_verdict": "BLOCKED",
    }
    assert validate_public_workflow_failure(current_with_stop) == current_with_stop
    malformed = {**current_with_stop, "stop_code": "SECRET_UNLISTED_TOKEN"}
    assert validate_public_workflow_failure(malformed) is None


def _write_public_check_case(
    state: Path,
    attempt_id: str = "P1-00000004",
    *,
    metadata: dict | None = None,
    metadata_bytes: bytes | None = None,
    result: object = None,
    result_exit: int = 1,
    create_metadata: bool = True,
    create_result: bool = True,
    symlink_metadata: bool = False,
    symlink_result: bool = False,
    extra_metadata: dict | None = None,
) -> tuple[Path, Path, Path]:
    verify_dir = state / "artifacts" / "P1" / f"verify-{attempt_id}"
    for directory in (
        state / "artifacts", state / "artifacts" / "P1", verify_dir,
    ):
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory.chmod(0o700)
    artifact_dir = verify_dir / "check-0-artifacts"
    artifact_dir.mkdir(mode=0o700, exist_ok=True)
    artifact_dir.chmod(0o700)
    if create_result:
        report = result if result is not None else {
            "version": 1,
            "outcome": "TEST_FAILURE",
            "exit_code": result_exit,
            "reason_code": "ASSERTION_FAILED",
        }
        payload = (
            report if isinstance(report, bytes)
            else (json.dumps(report, sort_keys=True) + "\n").encode("utf-8")
        )
        result_path = artifact_dir / "result.json"
        if symlink_result:
            target = artifact_dir / "target-result.json"
            target.write_bytes(payload)
            target.chmod(0o600)
            result_path.symlink_to(target)
        else:
            result_path.write_bytes(payload)
            result_path.chmod(0o600)
    protocol = check_artifacts.result(artifact_dir, result_exit)
    stored = metadata
    if stored is None:
        stored = {
            "index": 0,
            "command": "python check.py",
            "exit_code": result_exit,
            "classification": "NEGATIVE",
            "reason": "CHECK_FAILED",
            "stdout_path": str(verify_dir / "check-0.stdout"),
            "stderr_path": str(verify_dir / "check-0.stderr"),
            "artifact_dir": str(artifact_dir),
            "check_protocol": protocol,
        }
    if extra_metadata:
        stored = {**stored, **extra_metadata}
    metadata_path = verify_dir / "check-0.json"
    if create_metadata:
        body = metadata_bytes if metadata_bytes is not None else (
            json.dumps(stored, sort_keys=True) + "\n"
        ).encode("utf-8")
        if symlink_metadata:
            target = verify_dir / "target-check.json"
            target.write_bytes(body)
            target.chmod(0o600)
            metadata_path.symlink_to(target)
        else:
            metadata_path.write_bytes(body)
            metadata_path.chmod(0o600)
    return verify_dir, artifact_dir, metadata_path


def test_public_check_observation_current_validation_and_negative_controls(
    tmp_path,
):
    # Valid current failed result retains exact bounded metadata and report.
    state = _public_probe_state(tmp_path, "check-valid")
    _write_public_check_case(state)
    observation = _public_check_observation(
        state, "P1", "P1-00000004", index=0,
    )
    assert observation == {
        "status": "VALID",
        "index": 0,
        "exit_code": 1,
        "classification": "NEGATIVE",
        "reason": "CHECK_FAILED",
        "report_outcome": "TEST_FAILURE",
        "report_reason_code": "ASSERTION_FAILED",
    }

    # Valid environment result.
    environment = _public_probe_state(tmp_path, "check-environment")
    env_verify = environment / "artifacts" / "P1" / "verify-P1-00000004"
    env_artifact = env_verify / "check-0-artifacts"
    _write_public_check_case(
        environment,
        result={
            "version": 1,
            "outcome": "ENVIRONMENT_FAILURE",
            "exit_code": 2,
            "reason_code": "FIXTURE_EXPORT_MISSING",
        },
        result_exit=2,
        create_metadata=False,
    )
    env_metadata = env_verify / "check-0.json"
    env_metadata.write_text(json.dumps({
        "index": 0,
        "command": "python check.py",
        "exit_code": 2,
        "classification": "ENVIRONMENT",
        "reason": "VERIFY_ENVIRONMENT_FAILURE",
        "stdout_path": str(env_verify / "check-0.stdout"),
        "stderr_path": str(env_verify / "check-0.stderr"),
        "artifact_dir": str(env_artifact),
        "check_protocol": check_artifacts.result(env_artifact, 2),
    }, sort_keys=True) + "\n", encoding="utf-8")
    env_metadata.chmod(0o600)
    assert env_verify.is_dir()
    assert _public_check_observation(environment, "P1", "P1-00000004") == {
        "status": "VALID",
        "index": 0,
        "exit_code": 2,
        "classification": "ENVIRONMENT",
        "reason": "VERIFY_ENVIRONMENT_FAILURE",
        "report_outcome": "ENVIRONMENT_FAILURE",
        "report_reason_code": "FIXTURE_EXPORT_MISSING",
    }

    # Absent metadata and absent state directory are explicit ABSENT.
    absent = _public_probe_state(tmp_path, "check-absent")
    verify_dir, artifact_dir, _ = _write_public_check_case(
        absent, create_metadata=False, create_result=False,
    )
    artifact_dir.rmdir()
    assert _public_check_observation(absent, "P1", "P1-00000004")["status"] == "ABSENT"
    verify_dir.rmdir()
    (absent / "artifacts" / "P1").rmdir()
    (absent / "artifacts").rmdir()
    assert _public_check_observation(absent, "P1", "P1-00000004")["status"] == "ABSENT"
    assert _public_check_observation(
        tmp_path / "no-such-state", "P1", "P1-00000004",
    )["status"] == "ABSENT"

    # Incomplete launched check: metadata with null exit and artifacts-only.
    incomplete = _public_probe_state(tmp_path, "check-incomplete")
    _write_public_check_case(
        incomplete,
        create_result=False,
        metadata={
            "index": 0,
            "command": "python check.py",
            "exit_code": None,
            "classification": "ENVIRONMENT",
            "reason": "VERIFY_RUNNER_FAILED",
            "stdout_path": str(
                incomplete / "artifacts" / "P1" / "verify-P1-00000004" / "check-0.stdout"
            ),
            "stderr_path": str(
                incomplete / "artifacts" / "P1" / "verify-P1-00000004" / "check-0.stderr"
            ),
        },
    )
    assert _public_check_observation(
        incomplete, "P1", "P1-00000004",
    ) == {
        "status": "INCOMPLETE",
        "index": 0,
        "exit_code": None,
        "classification": "ENVIRONMENT",
        "reason": "VERIFY_RUNNER_FAILED",
        "report_outcome": None,
        "report_reason_code": None,
    }
    artifacts_only = _public_probe_state(tmp_path, "check-artifacts-only")
    _, artifact_only_dir, _ = _write_public_check_case(
        artifacts_only, create_metadata=False, create_result=False,
    )
    (artifact_only_dir / "observation.json").write_text("{}", encoding="utf-8")
    (artifact_only_dir / "observation.json").chmod(0o600)
    assert _public_check_observation(
        artifacts_only, "P1", "P1-00000004",
    )["status"] == "INCOMPLETE"

    # Orphan result without matching metadata is INVALID, never a verdict.
    orphan = _public_probe_state(tmp_path, "check-orphan")
    _write_public_check_case(orphan, create_metadata=False)
    assert _public_check_observation(orphan, "P1", "P1-00000004")["status"] == "INVALID"

    # Wrong index, stale directory, symlink, oversize, extra fields and exit
    # mismatch all fail closed as INVALID without leaking values.
    wrong_index = _public_probe_state(tmp_path, "check-index")
    _write_public_check_case(wrong_index, metadata={
        "index": 1,
        "command": "python check.py",
        "exit_code": 1,
        "classification": "NEGATIVE",
        "reason": "CHECK_FAILED",
        "stdout_path": str(
            wrong_index / "artifacts" / "P1" / "verify-P1-00000004" / "check-0.stdout"
        ),
        "stderr_path": str(
            wrong_index / "artifacts" / "P1" / "verify-P1-00000004" / "check-0.stderr"
        ),
        "artifact_dir": str(
            wrong_index / "artifacts" / "P1" / "verify-P1-00000004" / "check-0-artifacts"
        ),
        "check_protocol": check_artifacts.result(
            wrong_index / "artifacts" / "P1" / "verify-P1-00000004" / "check-0-artifacts",
            1,
        ),
    })
    assert _public_check_observation(wrong_index, "P1", "P1-00000004")["status"] == "INVALID"

    # Stale directory: valid evidence for the old attempt is never adopted.
    stale = _public_probe_state(tmp_path, "check-stale")
    _write_public_check_case(stale, attempt_id="P1-00000003")
    assert _public_check_observation(stale, "P1", "P1-00000004")["status"] == "ABSENT"

    symlink_metadata = _public_probe_state(tmp_path, "check-symlink-metadata")
    _write_public_check_case(symlink_metadata, symlink_metadata=True)
    assert _public_check_observation(
        symlink_metadata, "P1", "P1-00000004",
    )["status"] == "INVALID"
    symlink_result = _public_probe_state(tmp_path, "check-symlink-result")
    _write_public_check_case(symlink_result, symlink_result=True)
    assert _public_check_observation(
        symlink_result, "P1", "P1-00000004",
    )["status"] == "INVALID"

    oversize_metadata = _public_probe_state(tmp_path, "check-oversize-metadata")
    _write_public_check_case(
        oversize_metadata, metadata_bytes=b"{" + b" " * (64 * 1024) + b"}",
    )
    assert _public_check_observation(
        oversize_metadata, "P1", "P1-00000004",
    )["status"] == "INVALID"
    oversize_result = _public_probe_state(tmp_path, "check-oversize-result")
    _write_public_check_case(
        oversize_result,
        result={
            "version": 1,
            "outcome": "TEST_FAILURE",
            "exit_code": 1,
            "reason_code": "ASSERTION_FAILED",
            "extra": "secret-oversize",
        },
    )
    assert _public_check_observation(
        oversize_result, "P1", "P1-00000004",
    )["status"] == "INVALID"

    extra_metadata = _public_probe_state(tmp_path, "check-extra")
    _write_public_check_case(
        extra_metadata, extra_metadata={"secret": "secret-extra-field"},
    )
    assert _public_check_observation(
        extra_metadata, "P1", "P1-00000004",
    )["status"] == "INVALID"

    mismatch = _public_probe_state(tmp_path, "check-exit-mismatch")
    _write_public_check_case(
        mismatch,
        result={
            "version": 1,
            "outcome": "TEST_FAILURE",
            "exit_code": 2,
            "reason_code": "ASSERTION_FAILED",
        },
        result_exit=1,
    )
    assert _public_check_observation(mismatch, "P1", "P1-00000004")["status"] == "INVALID"


def test_p28_early_exit_stale_child_attempt_is_not_attributed_current(tmp_path):
    case = tmp_path / "p28-stale"
    case.mkdir()
    process = _live_sleep_process()
    try:
        identity = process_identity(process.pid)
        marker = _write_launch_case(
            case, identity=identity, phase="READY", marker=False,
            attempt_id="P1-00000003",
        )
        state_file = case / "state" / "state.json"
        state = json.loads(state_file.read_text(encoding="utf-8"))
        state["prs"]["P1"]["attempt_counter"] = 3
        state["prs"]["P1"]["stage"] = "VERIFY"
        state_file.write_text(json.dumps(state), encoding="utf-8")
        baseline = _workflow_state_baseline(case)
        directory = _private_child_directory(tmp_path, "p28-stale-child")
        diagnostic_path = directory / "child.json"
        assert child_diagnostics.emit_child_return(
            diagnostic_path, child_exit_code=2, error_code=None,
            workflow_stage="VERIFY", attempt_id="P1-00000003",
            stop_code="PLANNING_BLOCKED",
        )
        child = subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.exit(2)"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        setattr(child, "child_diagnostic_path", diagnostic_path)
        with pytest.raises(AssertionError) as raised:
            _wait_workflow_launch_and_marker(
                case, marker, child, timeout=5.0,
                expected_attempt_id="P1-00000004",
                state_dir=case / "state",
                baseline_state=baseline,
                diagnostic_path=diagnostic_path,
            )
        error = raised.value
        assert error.workflow_child_exit_code == 2
        assert error.workflow_observation == "marker-missing"
        assert error.public_workflow_failure == {
            "correlation_status": "STALE",
            "workflow_stage": "VERIFY",
            "attempt_id": None,
            "stop_code": "PLANNING_BLOCKED",
            "step_stage": None,
            "step_verdict": None,
        }
        assert error.public_check_observation["status"] == "ABSENT"
        assert not hasattr(error, "workflow_attempt_id")
        assert not hasattr(error, "code")
        assert error.child_diagnostic_path == str(diagnostic_path)
        assert error.child_diagnostic_snapshot["attempt_id"] == "P1-00000003"
        assert error.child_diagnostic_snapshot["stop_code"] == "PLANNING_BLOCKED"
        parsed = child_diagnostics.read_child_diagnostic(
            diagnostic_path, expected_exit_code=2,
        )
        assert parsed.attempt_id == "P1-00000003"
        assert parsed.stop_code == "PLANNING_BLOCKED"
    finally:
        _stop_process(process)


def test_p28_early_exit_matching_child_retains_safe_current_fields(tmp_path):
    case = tmp_path / "p28-current"
    case.mkdir()
    process = _live_sleep_process()
    try:
        identity = process_identity(process.pid)
        marker = _write_launch_case(
            case, identity=identity, phase="READY", marker=False,
            attempt_id="P1-00000003",
        )
        state_file = case / "state" / "state.json"
        state = json.loads(state_file.read_text(encoding="utf-8"))
        state["prs"]["P1"]["attempt_counter"] = 3
        state["prs"]["P1"]["stage"] = "VERIFY"
        state_file.write_text(json.dumps(state), encoding="utf-8")
        baseline = _workflow_state_baseline(case)
        directory = _private_child_directory(tmp_path, "p28-current-child")
        diagnostic_path = directory / "child.json"
        assert child_diagnostics.emit_child_return(
            diagnostic_path, child_exit_code=2,
            error_code="FIXTURE_PROVIDER_UNAVAILABLE",
            workflow_stage="VERIFY", attempt_id="P1-00000004",
            stop_code="PLANNING_BLOCKED",
        )
        child = subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.exit(2)"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        setattr(child, "child_diagnostic_path", diagnostic_path)
        with pytest.raises(AssertionError) as raised:
            _wait_workflow_launch_and_marker(
                case, marker, child, timeout=5.0,
                expected_attempt_id="P1-00000004",
                state_dir=case / "state",
                baseline_state=baseline,
                diagnostic_path=diagnostic_path,
            )
        error = raised.value
        assert error.workflow_child_exit_code == 2
        assert error.workflow_observation == "marker-missing"
        assert error.workflow_stage == "VERIFY"
        assert error.workflow_attempt_id == "P1-00000004"
        assert error.code == "FIXTURE_PROVIDER_UNAVAILABLE"
        assert error.public_workflow_failure == {
            "correlation_status": "CURRENT",
            "workflow_stage": "VERIFY",
            "attempt_id": "P1-00000004",
            "stop_code": "PLANNING_BLOCKED",
            "step_stage": None,
            "step_verdict": None,
        }
        assert error.public_check_observation["status"] == "ABSENT"
        assert error.child_diagnostic_path == str(diagnostic_path)
        # Still fails without a marker; this is not accepted cancellation.
        assert marker.exists() is False
    finally:
        _stop_process(process)


@pytest.mark.parametrize(
    "variant, expected_correlation",
    [
        ("missing", "ABSENT"),
        ("malformed", "INVALID"),
        ("wrong-exit", "INVALID"),
        ("wrong-stage", "INVALID"),
        ("secret-bearing", "INVALID"),
        ("symlink", "INVALID"),
        ("unsafe-permissions", "INVALID"),
        ("oversized", "INVALID"),
        ("extra-field", "INVALID"),
    ],
)
def test_p28_early_exit_child_record_variants_fail_closed(
    tmp_path, variant, expected_correlation,
):
    case = tmp_path / f"p28-{variant}"
    case.mkdir()
    process = _live_sleep_process()
    try:
        identity = process_identity(process.pid)
        marker = _write_launch_case(
            case, identity=identity, phase="READY", marker=False,
            attempt_id="P1-00000003",
        )
        state_file = case / "state" / "state.json"
        state = json.loads(state_file.read_text(encoding="utf-8"))
        state["prs"]["P1"]["attempt_counter"] = 3
        state["prs"]["P1"]["stage"] = "VERIFY"
        state_file.write_text(json.dumps(state), encoding="utf-8")
        baseline = _workflow_state_baseline(case)
        directory = _private_child_directory(tmp_path, f"p28-{variant}-child")
        diagnostic_path = directory / "child.json"
        if variant == "malformed":
            _write_private_child_file(
                diagnostic_path, "{not-json secret-p28-variant",
            )
        elif variant == "wrong-exit":
            assert child_diagnostics.emit_child_return(
                diagnostic_path, child_exit_code=3, error_code=None,
                workflow_stage="VERIFY", attempt_id="P1-00000004",
            )
        elif variant == "wrong-stage":
            assert child_diagnostics.emit_child_return(
                diagnostic_path, child_exit_code=2, error_code=None,
                workflow_stage="PLAN", attempt_id="P1-00000004",
            )
        elif variant == "secret-bearing":
            _write_private_child_file(
                diagnostic_path,
                json.dumps({
                    "version": 1, "status": "AVAILABLE",
                    "record_type": "return", "child_exit_code": 2,
                    "error_code": None, "workflow_stage": "VERIFY",
                    "attempt_id": "P1-00000004",
                    "stop_code": "SECRET_UNLISTED_TOKEN",
                }),
            )
        elif variant == "symlink":
            target = directory / "target.json"
            assert child_diagnostics.emit_child_return(
                target, child_exit_code=2, error_code=None,
                workflow_stage="VERIFY", attempt_id="P1-00000004",
                stop_code="PLANNING_BLOCKED",
            )
            diagnostic_path.symlink_to(target)
        elif variant == "unsafe-permissions":
            assert child_diagnostics.emit_child_return(
                diagnostic_path, child_exit_code=2, error_code=None,
                workflow_stage="VERIFY", attempt_id="P1-00000004",
                stop_code="PLANNING_BLOCKED",
            )
            diagnostic_path.chmod(0o644)
        elif variant == "oversized":
            _write_private_child_file(
                diagnostic_path,
                "{" + " " * (
                    child_diagnostics.MAX_CHILD_DIAGNOSTIC_BYTES + 1
                ) + "}",
            )
        elif variant == "extra-field":
            _write_private_child_file(
                diagnostic_path,
                json.dumps({
                    "version": 1, "status": "AVAILABLE",
                    "record_type": "return", "child_exit_code": 2,
                    "error_code": None, "workflow_stage": "VERIFY",
                    "attempt_id": "P1-00000004",
                    "stop_code": "PLANNING_BLOCKED",
                    "extra": "secret-p28-variant",
                }),
            )
        child = subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.exit(2)"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        setattr(child, "child_diagnostic_path", diagnostic_path)
        with pytest.raises(AssertionError) as raised:
            _wait_workflow_launch_and_marker(
                case, marker, child, timeout=5.0,
                expected_attempt_id="P1-00000004",
                state_dir=case / "state",
                baseline_state=baseline,
                diagnostic_path=diagnostic_path,
            )
        error = raised.value
        assert error.workflow_child_exit_code == 2
        assert error.workflow_observation == "marker-missing"
        assert error.public_workflow_failure["correlation_status"] == expected_correlation
        assert error.public_workflow_failure["attempt_id"] is None
        assert error.public_workflow_failure["stop_code"] is None
        assert "secret-p28-variant" not in repr(error.public_workflow_failure)
        assert not hasattr(error, "workflow_attempt_id")
        assert not hasattr(error, "code")
    finally:
        _stop_process(process)


def test_p28_early_exit_check_observation_attaches_before_cleanup(tmp_path):
    case = tmp_path / "p28-check-evidence"
    case.mkdir()
    state = _public_probe_state(case, "state")
    process = _live_sleep_process()
    try:
        identity = process_identity(process.pid)
        marker = _write_launch_case(
            case, identity=identity, phase="READY", marker=False,
            attempt_id="P1-00000003",
        )
        state_file = state / "state.json"
        state_data = json.loads(state_file.read_text(encoding="utf-8"))
        state_data["prs"]["P1"]["attempt_counter"] = 3
        state_data["prs"]["P1"]["stage"] = "VERIFY"
        state_file.write_text(json.dumps(state_data), encoding="utf-8")
        baseline = _workflow_state_baseline(case)
        _write_public_check_case(state, attempt_id="P1-00000004")
        directory = _private_child_directory(tmp_path, "p28-check-child")
        diagnostic_path = directory / "child.json"
        assert child_diagnostics.emit_child_return(
            diagnostic_path, child_exit_code=2,
            error_code=None, workflow_stage="VERIFY",
            attempt_id="P1-00000003", stop_code="PLANNING_BLOCKED",
        )
        child = subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.exit(2)"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        setattr(child, "child_diagnostic_path", diagnostic_path)
        with pytest.raises(AssertionError) as raised:
            _wait_workflow_launch_and_marker(
                case, marker, child, timeout=5.0,
                expected_attempt_id="P1-00000004",
                state_dir=state, baseline_state=baseline,
                diagnostic_path=diagnostic_path,
            )
        error = raised.value
        assert error.public_workflow_failure["correlation_status"] == "STALE"
        assert error.public_check_observation == {
            "status": "VALID",
            "index": 0,
            "exit_code": 1,
            "classification": "NEGATIVE",
            "reason": "CHECK_FAILED",
            "report_outcome": "TEST_FAILURE",
            "report_reason_code": "ASSERTION_FAILED",
        }
        assert not hasattr(error, "workflow_attempt_id")
        assert not hasattr(error, "code")
    finally:
        _stop_process(process)


def test_genuine_marker_launch_with_expected_id_accepts_signal_control(
    tmp_path,
):
    process = _live_sleep_process()
    child = subprocess.Popen(
        [
            sys.executable, "-c",
            "import signal, time; signal.signal(signal.SIGINT, signal.SIG_DFL); time.sleep(30)",
        ],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        identity = process_identity(process.pid)
        marker = _write_launch_case(
            tmp_path, identity=identity, phase="ACTIVE",
            attempt_id="P1-00000004",
        )
        attempt_id, observed_identity, _operation, _record = (
            _wait_workflow_launch_and_marker(
                tmp_path, marker, process, timeout=2.0,
                expected_attempt_id="P1-00000004",
            )
        )
        assert attempt_id == "P1-00000004"
        assert observed_identity == identity
        os.kill(child.pid, signal.SIGINT)
        assert child.wait(timeout=5) == -signal.SIGINT
    finally:
        _stop_process(child)
        _stop_process(process)


def test_public_workflow_child_stop_code_uses_only_current_allowlisted_output(
    tmp_path, monkeypatch,
):
    import fixture_public_workflow_child as public_child

    case = tmp_path / "public-child-stop"
    case.mkdir()
    repo = make_repo(case)
    roadmap = case / "roadmap.md"
    roadmap.write_text("# synthetic\n", encoding="utf-8")
    config = case / "grind.toml"
    config.write_text("", encoding="utf-8")
    guide = case / "guide.md"
    guide.write_text("# Guide\n", encoding="utf-8")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state-home"))
    monkeypatch.chdir(repo.root)
    state_dir, _worktree = _public_workflow_paths(repo.root, roadmap)
    state_dir.mkdir(parents=True, mode=0o700)
    state_dir.chmod(0o700)
    state_file = state_dir / "state.json"
    state_file.write_text(json.dumps({
        "prs": {"P1": {
            "stage": "STOPPED",
            "stopped_reason": "PLANNING_BLOCKED: old-state-cause-secret",
            "execution": {
                "id": "P1-00000005", "stage": "PLAN", "status": "SUCCEEDED",
            },
        }},
    }), encoding="utf-8")
    state_file.chmod(0o600)
    directory = _private_child_directory(tmp_path, "child-records")

    secret = "secret-public-child-stop-output"
    def named_stop(_argv):
        print(secret)
        print(
            f"STOP: PLANNING_BLOCKED: {secret}",
            file=sys.stderr,
        )
        return 2

    monkeypatch.setattr(public_child.cli, "main", named_stop)
    path = directory / "named.json"
    assert public_child.main([
        "--config", str(config), "--roadmap", str(roadmap),
        "--guide", str(guide), "--diagnostic-file", str(path),
    ]) == 2
    record = child_diagnostics.read_child_diagnostic(path, expected_exit_code=2)
    assert record.error_code is None
    assert record.stop_code == "PLANNING_BLOCKED"
    assert record.workflow_stage == "PLAN"
    assert record.attempt_id == "P1-00000005"
    retained = path.read_text(encoding="utf-8")
    assert secret not in retained
    assert "old-state-cause-secret" not in retained

    # No current STOP output means no stop token, even with old state text.
    def silent_stop(_argv):
        return 2

    monkeypatch.setattr(public_child.cli, "main", silent_stop)
    silent_path = directory / "silent.json"
    assert public_child.main([
        "--config", str(config), "--roadmap", str(roadmap),
        "--guide", str(guide), "--diagnostic-file", str(silent_path),
    ]) == 2
    silent = child_diagnostics.read_child_diagnostic(
        silent_path, expected_exit_code=2,
    )
    assert silent.stop_code is None
    assert silent.error_code is None
    assert "old-state-cause-secret" not in silent_path.read_text(encoding="utf-8")

    # Unrecognized tokens are dropped, while fixture error_code stays separate.
    def unlisted(_argv):
        print(f"STOP: SECRET_UNLISTED: {secret}", file=sys.stderr)
        return 2

    monkeypatch.setattr(public_child.cli, "main", unlisted)
    unlisted_path = directory / "unlisted.json"
    assert public_child.main([
        "--config", str(config), "--roadmap", str(roadmap),
        "--guide", str(guide), "--diagnostic-file", str(unlisted_path),
    ]) == 2
    unlisted_record = child_diagnostics.read_child_diagnostic(
        unlisted_path, expected_exit_code=2,
    )
    assert unlisted_record.stop_code is None
    assert unlisted_record.error_code is None
    assert secret not in unlisted_path.read_text(encoding="utf-8")

    # Fixture error_code and workflow stop_code are retained independently.
    def fixture_stop(_argv):
        print("STOP: FIXTURE_CONFIG_INVALID: secret-detail", file=sys.stderr)
        return 2

    monkeypatch.setattr(public_child.cli, "main", fixture_stop)
    fixture_path = directory / "fixture.json"
    assert public_child.main([
        "--config", str(config), "--roadmap", str(roadmap),
        "--guide", str(guide), "--diagnostic-file", str(fixture_path),
    ]) == 2
    fixture_record = child_diagnostics.read_child_diagnostic(
        fixture_path, expected_exit_code=2,
    )
    assert fixture_record.error_code == "FIXTURE_CONFIG_INVALID"
    assert fixture_record.stop_code == "FIXTURE_CONFIG_INVALID"
    assert "secret-detail" not in fixture_path.read_text(encoding="utf-8")

    def publication_intercept(_argv):
        print(
            "STOP: PublicationError: QUALIFICATION_PUBLICATION_INTERCEPTED",
            file=sys.stderr,
        )
        return 2

    monkeypatch.setattr(public_child.cli, "main", publication_intercept)
    intercept_path = directory / "publication-intercept.json"
    assert public_child.main([
        "--config", str(config), "--roadmap", str(roadmap),
        "--guide", str(guide), "--diagnostic-file", str(intercept_path),
    ]) == 2
    intercept_record = child_diagnostics.read_child_diagnostic(
        intercept_path, expected_exit_code=2,
    )
    assert intercept_record.stop_code == (
        "QUALIFICATION_PUBLICATION_INTERCEPTED"
    )
    assert intercept_record.error_code is None

    # STDERR-only strict parsing: stdout spoofing never supplies a STOP token.
    def stdout_spoof(_argv):
        print("STOP: PLANNING_BLOCKED: " + secret)
        return 2

    monkeypatch.setattr(public_child.cli, "main", stdout_spoof)
    spoof_path = directory / "spoof.json"
    assert public_child.main([
        "--config", str(config), "--roadmap", str(roadmap),
        "--guide", str(guide), "--diagnostic-file", str(spoof_path),
    ]) == 2
    spoof_record = child_diagnostics.read_child_diagnostic(
        spoof_path, expected_exit_code=2,
    )
    assert spoof_record.stop_code is None
    assert spoof_record.error_code is None
    assert secret not in spoof_path.read_text(encoding="utf-8")

    def interception_spoof(_argv):
        print("STOP: PublicationError: QUALIFICATION_PUBLICATION_INTERCEPTED")
        return 2

    monkeypatch.setattr(public_child.cli, "main", interception_spoof)
    interception_spoof_path = directory / "interception-spoof.json"
    assert public_child.main([
        "--config", str(config), "--roadmap", str(roadmap),
        "--guide", str(guide),
        "--diagnostic-file", str(interception_spoof_path),
    ]) == 2
    interception_spoof_record = child_diagnostics.read_child_diagnostic(
        interception_spoof_path, expected_exit_code=2,
    )
    assert interception_spoof_record.stop_code is None
    assert interception_spoof_record.error_code is None

    from fixture_e2e_schema import parse_workflow_stop_code

    assert parse_workflow_stop_code(
        "STOP: PLANNING_BLOCKED: detail\n",
    ) == "PLANNING_BLOCKED"
    assert parse_workflow_stop_code("STOP: PLANNING_BLOCKED") == (
        "PLANNING_BLOCKED"
    )
    assert parse_workflow_stop_code(
        "STOP: PLANNING_BLOCKED\nSTOP: QUALIFICATION_PUBLICATION_INTERCEPTED\n",
    ) is None
    assert parse_workflow_stop_code(
        "STOP: PLANNING_BLOCKED\n", truncated=True,
    ) is None
    assert parse_workflow_stop_code(
        "STOP: PLANNING_BLOCKED extra words\n",
    ) is None
    assert parse_workflow_stop_code("STOP: PLANNING_BLOCKED_WRAP\n") is None
    assert parse_workflow_stop_code("STOP:PLANNING_BLOCKED\n") is None
    assert parse_workflow_stop_code(
        "secret STOP: PLANNING_BLOCKED\n",
    ) is None
    assert parse_workflow_stop_code("secret PLANNING_BLOCKED") is None
    assert parse_workflow_stop_code(
        f"STOP: SECRET_UNLISTED: {secret}\n",
    ) is None
    publication_line = (
        "STOP: PublicationError: QUALIFICATION_PUBLICATION_INTERCEPTED"
    )
    assert parse_workflow_stop_code(
        publication_line + "\n",
    ) == "QUALIFICATION_PUBLICATION_INTERCEPTED"
    assert parse_workflow_stop_code(
        publication_line,
    ) == "QUALIFICATION_PUBLICATION_INTERCEPTED"
    assert parse_workflow_stop_code(
        publication_line + "\n" + publication_line + "\n",
    ) is None
    assert parse_workflow_stop_code(
        "STOP: PLANNING_BLOCKED\n" + publication_line + "\n",
    ) is None
    assert parse_workflow_stop_code(
        publication_line + "\nSTOP:BROKEN\n",
    ) is None
    assert parse_workflow_stop_code(
        publication_line + "\n", truncated=True,
    ) is None
    for rejected in (
        "prefix " + publication_line + "\n",
        "STOP: PublicationError: OTHER_CODE\n",
        "STOP: ValueError: QUALIFICATION_PUBLICATION_INTERCEPTED\n",
        publication_line + ": secret-detail\n",
        publication_line + " extra\n",
        publication_line + "!\n",
        "STOP: PublicationError:QUALIFICATION_PUBLICATION_INTERCEPTED\n",
        "STOP: publicationerror: QUALIFICATION_PUBLICATION_INTERCEPTED\n",
        "STOP: PublicationError: qualification_publication_intercepted\n",
    ):
        assert parse_workflow_stop_code(rejected) is None, rejected
    assert public_child.parse_workflow_stop_code(
        "STOP: PLANNING_BLOCKED: detail",
    ) == "PLANNING_BLOCKED"
    buffer = public_child._BoundedBuffer(16)
    buffer.write("x" * 10)
    assert not buffer.truncated()
    buffer.write("y" * 10)
    assert buffer.truncated()
    assert len(buffer.text()) == 16


# ---------------------------------------------------------------------------
# FIXTURE-06-C cycle 8 current public-invocation observer controls
# ---------------------------------------------------------------------------

_OBSERVER_ROADMAP = """# Observer public roadmap

version: 2
roadmap-revision: observer-v1
base-branch: main
command-timeout-seconds: 120
merge-mode: manual
required-checks:
- tests

## P1: Observer synthetic PR

### Goal
Prove current public invocation diagnostics.

### Dependencies
- none

### Acceptance
- The observer never alters public behavior.

### Allowed Paths
- src/**

### Checks
- true
"""


def _observer_public_repo(tmp_path: Path, name: str):
    case = tmp_path / name
    case.mkdir(mode=0o700, parents=True)
    repo = make_repo(case)
    roadmap = case / "roadmap.md"
    roadmap.write_text(_OBSERVER_ROADMAP, encoding="utf-8")
    config = case / "grind.toml"
    config.write_text(
        "[plan.roadmap]\npath = " + json.dumps(str(roadmap)) + "\n",
        encoding="utf-8",
    )
    guide = case / "guide.md"
    guide.write_text("# Guide\n", encoding="utf-8")
    return case, repo, config, roadmap, guide


def _observer_initialize_state(repo, config, roadmap, guide) -> Path:
    loaded = cli.load_config(config)
    state = cli.state_directory(
        Path(os.path.realpath(repo.root)), roadmap.resolve(),
    )
    context = engine.WorkflowContext(
        repo=Path(os.path.realpath(repo.root)),
        roadmap=roadmap.resolve(),
        state_dir=state.resolve(),
        guide=guide.resolve(),
        configuration_sha256=loaded.sha256,
        logging=loaded.logging,
        attempt_limits=loaded.attempt_limits,
        attempt_routes=loaded.attempt_routes,
        prompt_directory=loaded.prompt_directory,
        prompt_lookup=loaded.prompt_lookup,
        configuration_definition_sha256=loaded.definition_sha256,
        configuration_legacy_prefix_sha256s=loaded.legacy_prefix_sha256s,
        configuration_definition_data=loaded.definition_data,
        fixture_specs=loaded.fixtures,
        fixture_selection=(),
        reassessment_after_cycles=loaded.reassessment_after_cycles,
        coding_settings=loaded.coding_settings,
        preflight_settings=loaded.preflight_settings,
        configuration_merge_mode=loaded.merge_mode,
        cli_merge_mode=None,
        recovery_cli_options=(),
    )
    planner, coder, reviewer = loaded.adapters()
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        engine.DefaultOrchestrator(
            context=context, planner=planner, coder=coder, reviewer=reviewer,
            blocker=loaded.blocker_adapter(), authentication=None,
            fixture_runtime=None,
        )
    return state


def _observer_write_file(path: Path, body: str, mode: int = 0o600) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.parent.chmod(0o700)
    path.write_text(body, encoding="utf-8")
    path.chmod(mode)


def _observer_prior_state(
    state: Path, *,
    counter: int = 3,
    old_id: str = "P1-00000003",
    entry_stage: str = "VERIFY",
    execution_stage: str = "VERIFY",
    execution_status: str = "INTERRUPTED",
    launch_state: str = "NOT_STARTED",
    stopped_reason: str | None = None,
    audit_mode: str = "match",
    operation_mode: str = "match",
    instance_mode: str = "match",
) -> dict:
    state_file = state / "state.json"
    data = json.loads(state_file.read_text(encoding="utf-8"))
    limits = data.get("attempt_limits", {"plan": 3, "code": 3, "review": 3, "blocker": 3})
    execution = {
        "id": old_id,
        "pr_id": "P1",
        "stage": execution_stage,
        "status": execution_status,
        "launch_state": launch_state,
        "process": None,
        "started_at": "2026-01-01T00:00:00+00:00",
    }
    if execution_status in ("FAILED", "INTERRUPTED"):
        execution["reason_code"] = "FIXTURE_INTERRUPTED"
    entry = {
        "stage": entry_stage,
        "fixups": 0,
        "history": [],
        "step_attempt_counts": {key: 0 for key in limits},
        "step_attempt_admissions": [],
        "attempt_counter": counter,
        "execution": execution,
    }
    if stopped_reason is not None:
        entry["stopped_reason"] = stopped_reason
    data["prs"] = {"P1": entry}
    _observer_write_file(state_file, json.dumps(data, sort_keys=True))
    audit_path = state / "attempts" / "P1" / f"{old_id}.json"
    if audit_mode == "match":
        _observer_write_file(audit_path, json.dumps({
            "id": old_id, "pr_id": "P1", "stage": execution_stage,
            "status": execution_status,
        }, sort_keys=True))
    elif audit_mode == "mismatch":
        _observer_write_file(audit_path, json.dumps({
            "id": "P1-99999999", "pr_id": "P1", "stage": execution_stage,
            "status": execution_status,
        }, sort_keys=True))
    elif audit_mode == "symlink":
        target = state / "target-audit.json"
        _observer_write_file(target, json.dumps({
            "id": old_id, "pr_id": "P1", "stage": execution_stage,
        }))
        audit_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        audit_path.parent.chmod(0o700)
        audit_path.symlink_to(target)
    elif audit_mode == "oversize":
        _observer_write_file(audit_path, "{" + " " * (1024 * 1024 + 1) + "}")
    elif audit_mode == "unsafe":
        _observer_write_file(audit_path, json.dumps({
            "id": old_id, "pr_id": "P1", "stage": execution_stage,
        }), mode=0o644)
    store = FixtureStore(state)
    store._ensure_root()
    instance_id = "a" * 32
    operation_path = store.operation_path(old_id)
    if operation_mode == "match":
        operation = {
            "schema": "codegrinder.fixture.lifecycle/2",
            "operation_id": old_id,
            "pr_id": "P1",
            "stage": execution_stage,
            "phase": FixturePhase.CLEANED.value,
            "instance_ids": [instance_id],
            "workload": {"launched": False, "process": None},
            "error": {"code": "FIXTURE_INTERRUPTED", "phase": "READY"},
        }
        _observer_write_file(operation_path, json.dumps(operation, sort_keys=True))
    elif operation_mode == "invalid_phase":
        operation = {
            "schema": "codegrinder.fixture.lifecycle/2",
            "operation_id": old_id,
            "pr_id": "P1",
            "stage": execution_stage,
            "phase": "NOT_A_PHASE",
            "instance_ids": [instance_id],
            "workload": {"launched": False, "process": None},
            "error": None,
        }
        _observer_write_file(operation_path, json.dumps(operation, sort_keys=True))
    elif operation_mode == "mismatch":
        operation = {
            "schema": "codegrinder.fixture.lifecycle/2",
            "operation_id": old_id,
            "pr_id": "P2",
            "stage": execution_stage,
            "phase": FixturePhase.CLEANED.value,
            "instance_ids": [instance_id],
            "workload": {"launched": False, "process": None},
            "error": None,
        }
        _observer_write_file(operation_path, json.dumps(operation, sort_keys=True))
    elif operation_mode == "symlink":
        target = state / "target-operation.json"
        _observer_write_file(target, json.dumps({
            "schema": "codegrinder.fixture.lifecycle/2",
            "operation_id": old_id,
            "pr_id": "P1",
            "stage": execution_stage,
            "phase": FixturePhase.CLEANED.value,
            "instance_ids": [instance_id],
        }))
        operation_path.symlink_to(target)
    elif operation_mode == "oversize":
        _observer_write_file(operation_path, "{" + " " * (1024 * 1024 + 1) + "}")
    elif operation_mode == "unsafe":
        _observer_write_file(operation_path, json.dumps({
            "schema": "codegrinder.fixture.lifecycle/2",
            "operation_id": old_id,
            "pr_id": "P1",
            "stage": execution_stage,
            "phase": FixturePhase.CLEANED.value,
            "instance_ids": [instance_id],
        }), mode=0o644)
    if operation_mode in ("match", "mismatch"):
        instance = {
            "schema": "codegrinder.fixture.lifecycle/2",
            "instance_id": instance_id,
            "operation_id": (
                "P1-99999999" if instance_mode == "mismatch" else old_id
            ),
            "fixture_id": "rustfs",
            "ownership": "ATTEMPT",
            "provider": "podman-compose",
            "phase": FixturePhase.CLEANED.value,
        }
        instance_path = store.instance_path(instance_id)
        if instance_mode != "missing":
            _observer_write_file(
                instance_path, json.dumps(instance, sort_keys=True),
            )
    return entry


def _observer_cli_error_payload(tmp_path: Path, monkeypatch, *, name="observer-cli"):
    case, repo, config, roadmap, guide = _observer_public_repo(tmp_path, name)
    monkeypatch.setenv("XDG_STATE_HOME", str(case / "state-home"))
    monkeypatch.chdir(repo.root)
    state = _observer_initialize_state(repo, config, roadmap, guide)
    _observer_prior_state(state)
    baseline = _public_workflow_baseline(state, "P1")
    roadmap.unlink()
    observer = PublicInvocationObserver(
        case="P25", subcase="CRASH_CONTINUATION", command="RUN", pr_id="P1",
        config_path=config, roadmap_path=roadmap, guide_path=guide,
        expected_state_dir=state, expected_repo=repo.root,
        expected_fixtures=("rustfs",),
    )
    out = io.StringIO()
    err = io.StringIO()
    trace_before = sys.gettrace()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        with observer:
            code = cli.main([
                "run", "--pr", "P1", "--conf", str(config),
                "-r", str(roadmap), "-g", str(guide),
            ])
            observer.record_return(code)
    payload = observer.payload_or_unavailable()
    return {
        "case": case, "repo": repo, "config": config,
        "roadmap": roadmap, "guide": guide, "state": state,
        "baseline": baseline, "observer": observer,
        "payload": payload, "code": code, "err": err.getvalue(),
        "trace_before": trace_before,
    }


def _observer_valid_record(value: object) -> dict:
    from fixture_e2e_schema import validate_public_invocation

    normalized = validate_public_invocation(value)
    assert isinstance(normalized, dict)
    return normalized


def test_public_invocation_observer_cli_refusal_captures_current_branch_not_stale_code(
    tmp_path, monkeypatch,
):
    result = _observer_cli_error_payload(tmp_path, monkeypatch)
    payload = _observer_valid_record(result["payload"])
    assert result["code"] == 2
    assert sys.gettrace() is result["trace_before"]
    assert payload["terminal"] == {
        "exit_kind": "RETURN", "exit_code": 2,
        "site": "CLI_HANDLER_ERROR", "code": "ROADMAP_MISSING",
        "exception_type": "OTHER_EXCEPTION", "decision_count": 1,
    }
    assert payload["admission"] == "NOT_ADMITTED"
    assert payload["inputs"]["context"] == "NOT_CONSTRUCTED"
    assert payload["inputs"]["context_mismatch"] == "NOT_APPLICABLE"
    assert payload["inputs"]["state_location"] == "MATCH"
    assert payload["evidence_status"] == "LIMITED"
    assert payload["prior_attempt_id"] == "P1-00000003"
    assert payload["expected_next_attempt_id"] == "P1-00000004"
    assert payload["before"][0:7] == [
        "PRESENT", "VERIFY", 3, "P1-00000003", "INTERRUPTED",
        "NOT_STARTED", "MATCH",
    ]
    assert payload["after"][0:7] == payload["before"][0:7]
    assert payload["before"][7] == "ABSENT"
    assert payload["after"][7] == "ABSENT"
    assert payload["before"][8:15] == [
        "MATCH", "CLEANED", True, True, False, True, "FIXTURE_INTERRUPTED",
    ]
    assert payload["after"] == payload["before"]
    assert payload["terminal"]["code"] != payload["before"][14]
    assert payload["marker"] == {
        "status": "NOT_APPLICABLE", "attempt_id": None,
    }
    assert payload["signal"] == {"sent": None, "target_current": None}
    # The old state/output-only capture has no current code; the observer
    # attributes the actual current branch/code without adopting stale state.
    old_failure = _public_workflow_failure_observation(
        result["state"], "P1", result["baseline"], "",
    )
    assert old_failure["correlation_status"] == "STALE"
    assert old_failure["stop_code"] is None
    assert old_failure["attempt_id"] is None
    # No new attempt audit, operation or PUBLISH transition was manufactured.
    assert not (
        result["state"] / "attempts" / "P1" / "P1-00000004.json"
    ).exists()
    assert not (result["state"] / "fixtures" / "operations").joinpath(
        FixtureStore(result["state"]).operation_path("P1-00000004").name,
    ).exists()
    saved = json.loads(
        (result["state"] / "state.json").read_text(encoding="utf-8"),
    )["prs"]["P1"]
    assert saved["attempt_counter"] == 3
    assert saved["execution"]["id"] == "P1-00000003"
    assert all(item.get("to") != "PUBLISH" for item in saved.get("history", []))
    assert "ROADMAP_MISSING" in result["err"]
    assert "secret" not in json.dumps(payload).lower()


def test_public_invocation_observer_engine_saved_stop_refusal_separates_prior_state(
    tmp_path, monkeypatch,
):
    case, repo, config, roadmap, guide = _observer_public_repo(
        tmp_path, "observer-engine-stop",
    )
    monkeypatch.setenv("XDG_STATE_HOME", str(case / "state-home"))
    monkeypatch.chdir(repo.root)
    state = _observer_initialize_state(repo, config, roadmap, guide)
    _observer_prior_state(
        state, entry_stage="STOPPED", execution_stage="VERIFY",
        execution_status="INTERRUPTED",
        stopped_reason="OPERATOR_REQUIRED: old stop",
        operation_mode="missing",
    )
    baseline = _public_workflow_baseline(state, "P1")
    monkeypatch.setattr(
        engine.DefaultOrchestrator, "_check_authentication",
        lambda self, *args, **kwargs: None,
    )
    monkeypatch.setattr(
        engine.DefaultOrchestrator, "preflight",
        lambda self, *args, **kwargs: None,
    )
    observer = PublicInvocationObserver(
        case="P25", subcase="CRASH_CONTINUATION", command="RUN", pr_id="P1",
        config_path=config, roadmap_path=roadmap, guide_path=guide,
        expected_state_dir=state, expected_repo=repo.root,
        expected_fixtures=(),
    )
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        with observer:
            code = cli.main([
                "run", "--conf", str(config),
                "-r", str(roadmap), "-g", str(guide),
            ])
            observer.record_return(code)
    payload = _observer_valid_record(observer.payload_or_unavailable())
    assert code == 2
    assert payload["terminal"]["exit_kind"] == "RETURN"
    assert payload["terminal"]["exit_code"] == 2
    assert payload["terminal"]["site"] == "PROCESS_STOPPED_CHECKPOINT"
    assert payload["terminal"]["code"] is None
    assert payload["admission"] == "NOT_ADMITTED"
    assert payload["inputs"]["context"] == "MATCH"
    assert payload["inputs"]["context_mismatch"] == "NONE"
    assert payload["inputs"]["repository"] == "MATCH"
    assert payload["inputs"]["state_location"] == "MATCH"
    assert payload["before"][14] == "FIXTURE_INTERRUPTED"
    assert payload["after"][14] == "FIXTURE_INTERRUPTED"
    assert payload["terminal"]["code"] != payload["before"][14]
    assert payload["before"][2:4] == [3, "P1-00000003"]
    assert payload["after"][2:4] == [3, "P1-00000003"]
    assert payload["evidence_status"] in ("AVAILABLE", "LIMITED")
    old_failure = _public_workflow_failure_observation(
        state, "P1", baseline, "",
    )
    assert old_failure["correlation_status"] == "STALE"
    assert old_failure["stop_code"] is None
    saved = json.loads((state / "state.json").read_text(encoding="utf-8"))["prs"]["P1"]
    assert saved["attempt_counter"] == 3
    assert saved["execution"]["id"] == "P1-00000003"
    assert not (
        state / "attempts" / "P1" / "P1-00000004.json"
    ).exists()


def test_public_invocation_observer_exit_kinds_sites_and_trace_restoration(
    tmp_path, monkeypatch,
):
    case, repo, config, roadmap, guide = _observer_public_repo(
        tmp_path, "observer-exits",
    )
    monkeypatch.setenv("XDG_STATE_HOME", str(case / "state-home"))
    monkeypatch.chdir(repo.root)
    state = cli.state_directory(
        Path(os.path.realpath(repo.root)), roadmap.resolve(),
    )
    original = {
        "emit": WorkflowEventLogger.emit,
        "_begin_attempt": engine.DefaultOrchestrator._begin_attempt,
        "transition": engine.DefaultOrchestrator.transition,
        "write_operation": FixtureStore.write_operation,
    }
    trace_before = sys.gettrace()

    def run_observed(argv):
        observer = PublicInvocationObserver(
            case="P25", subcase="CRASH_CONTINUATION", command="RUN",
            config_path=config, roadmap_path=roadmap, guide_path=guide,
            expected_state_dir=state, expected_repo=repo.root,
            expected_fixtures=(),
        )
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            try:
                with observer:
                    try:
                        code = cli.main(argv)
                    except SystemExit:
                        raise
                    observer.record_return(code)
            except BaseException as exc:
                payload = observer.payload_or_unavailable()
                return exc, payload
        return code, observer.payload_or_unavailable()

    # Normal return (argparse --help is converted by cli.main).
    code, payload = run_observed(["--help"])
    payload = _observer_valid_record(payload)
    assert code == 0
    assert payload["terminal"]["exit_kind"] == "RETURN"
    assert payload["terminal"]["exit_code"] == 0
    assert payload["terminal"]["site"] in ("CLI_PARSE_EXIT", "UNAVAILABLE")
    assert sys.gettrace() is trace_before

    # Caught CLI handler error.
    roadmap.unlink()
    code, payload = run_observed([
        "run", "--pr", "P1", "--conf", str(config),
        "-r", str(roadmap), "-g", str(guide),
    ])
    payload = _observer_valid_record(payload)
    assert code == 2
    assert payload["terminal"]["exit_kind"] == "RETURN"
    assert payload["terminal"]["exit_code"] == 2
    assert payload["terminal"]["site"] == "CLI_HANDLER_ERROR"
    assert payload["terminal"]["code"] == "ROADMAP_MISSING"
    assert sys.gettrace() is trace_before

    # Caught engine run-handler error from a saved unfinished execution.
    roadmap.write_text(_OBSERVER_ROADMAP, encoding="utf-8")
    state = _observer_initialize_state(repo, config, roadmap, guide)
    _observer_prior_state(state)
    monkeypatch.setattr(
        engine.DefaultOrchestrator, "_check_authentication",
        lambda self, *args, **kwargs: None,
    )
    monkeypatch.setattr(
        engine.DefaultOrchestrator, "preflight",
        lambda self, *args, **kwargs: None,
    )
    code, payload = run_observed([
        "run", "--pr", "P1", "--conf", str(config),
        "-r", str(roadmap), "-g", str(guide),
    ])
    payload = _observer_valid_record(payload)
    assert code == 2
    assert payload["terminal"]["site"] == "RUN_HANDLER_ERROR"
    assert payload["admission"] == "NOT_ADMITTED"

    # Numeric SystemExit and raised exception escape unchanged as distinct kinds.
    monkeypatch.setattr(cli, "load_config", lambda *a, **k: (_ for _ in ()).throw(SystemExit(7)))
    exc, payload = run_observed(["run", "--conf", str(config)])
    assert isinstance(exc, SystemExit) and exc.code == 7
    payload = _observer_valid_record(payload)
    assert payload["terminal"]["exit_kind"] == "SYSTEM_EXIT"
    assert payload["terminal"]["exit_code"] == 7
    assert payload["terminal"]["exception_type"] == "SystemExit"
    assert sys.gettrace() is trace_before

    secret = "secret-observer-raised-detail"
    monkeypatch.setattr(
        cli, "load_config",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError(secret)),
    )
    exc, payload = run_observed(["run", "--conf", str(config)])
    assert isinstance(exc, RuntimeError)
    payload = _observer_valid_record(payload)
    assert payload["terminal"]["exit_kind"] == "EXCEPTION"
    assert payload["terminal"]["exit_code"] == 1
    assert payload["terminal"]["exception_type"] == "RuntimeError"
    assert secret not in json.dumps(payload)
    assert sys.gettrace() is trace_before

    # Caught KeyboardInterrupt returns 130 at the CLI interrupt branch.
    monkeypatch.setattr(
        cli, "load_config",
        lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt()),
    )
    code, payload = run_observed(["run", "--conf", str(config)])
    payload = _observer_valid_record(payload)
    assert code == 130
    assert payload["terminal"]["exit_kind"] == "RETURN"
    assert payload["terminal"]["exit_code"] == 130
    assert payload["terminal"]["site"] == "CLI_INTERRUPT"

    # Escaping interruption remains a distinct signal exit kind.
    monkeypatch.setattr(
        cli, "parser",
        lambda: (_ for _ in ()).throw(KeyboardInterrupt()),
    )
    exc, payload = run_observed([])
    assert isinstance(exc, KeyboardInterrupt)
    payload = _observer_valid_record(payload)
    assert payload["terminal"]["exit_kind"] == "SIGNAL"
    assert payload["terminal"]["exit_code"] == 130
    assert payload["terminal"]["site"] == "UNAVAILABLE"
    assert payload["evidence_status"] == "LIMITED"
    for attribute, original_value in original.items():
        if attribute == "write_operation":
            assert FixtureStore.write_operation is original_value
        elif attribute == "_begin_attempt":
            assert engine.DefaultOrchestrator._begin_attempt is original_value
        elif attribute == "transition":
            assert engine.DefaultOrchestrator.transition is original_value
        else:
            assert WorkflowEventLogger.emit is original_value
    assert sys.gettrace() is trace_before


def test_public_invocation_observer_wrappers_delegate_once_and_restore(
    tmp_path, monkeypatch,
):
    from fixture_public_invocation_observer import PublicInvocationObserver

    case, repo, config, roadmap, guide = _observer_public_repo(
        tmp_path, "observer-delegation",
    )
    monkeypatch.setenv("XDG_STATE_HOME", str(case / "state-home"))
    monkeypatch.chdir(repo.root)
    state = cli.state_directory(
        Path(os.path.realpath(repo.root)), roadmap.resolve(),
    )
    calls: list[tuple[str, tuple, dict]] = []
    emit_sentinel = object()
    begin_sentinel = {"id": "P1-00000001", "stage": "VERIFY"}
    transition_sentinel = object()
    write_sentinel = object()

    def fake_emit(self, event, **kwargs):
        calls.append(("emit", (event,), kwargs))
        return emit_sentinel

    def fake_begin(self, pid, stage):
        calls.append(("begin", (pid, stage), {}))
        return begin_sentinel

    def fake_transition(self, pid, stage, reason="", *, disposition=None):
        calls.append(("transition", (pid, stage, reason), {"disposition": disposition}))
        return transition_sentinel

    def fake_write(self, record):
        calls.append(("write", (record,), {}))
        return write_sentinel

    monkeypatch.setattr(WorkflowEventLogger, "emit", fake_emit)
    monkeypatch.setattr(engine.DefaultOrchestrator, "_begin_attempt", fake_begin)
    monkeypatch.setattr(engine.DefaultOrchestrator, "transition", fake_transition)
    monkeypatch.setattr(FixtureStore, "write_operation", fake_write)
    observer = PublicInvocationObserver(
        case="P25", subcase="CRASH_CONTINUATION", command="RUN",
        config_path=config, roadmap_path=roadmap, guide_path=guide,
        expected_state_dir=state, expected_repo=repo.root,
        expected_fixtures=(),
    )
    with observer:
        assert WorkflowEventLogger.emit is not fake_emit
        assert engine.DefaultOrchestrator._begin_attempt is not fake_begin
        assert engine.DefaultOrchestrator.transition is not fake_transition
        assert FixtureStore.write_operation is not fake_write
        assert WorkflowEventLogger.emit(object(), "WORKFLOW_START", state="PREFLIGHT") is emit_sentinel
        assert engine.DefaultOrchestrator._begin_attempt(object(), "P1", "VERIFY") is begin_sentinel
        assert engine.DefaultOrchestrator.transition(object(), "P1", "VERIFY") is transition_sentinel
        record = {"operation_id": "P1-00000001", "stage": "VERIFY", "phase": "READY"}
        assert FixtureStore.write_operation(object(), record) is write_sentinel
        observer.record_return(2)
    assert calls == [
        ("emit", ("WORKFLOW_START",), {"state": "PREFLIGHT"}),
        ("begin", ("P1", "VERIFY"), {}),
        ("transition", ("P1", "VERIFY", ""), {"disposition": None}),
        ("write", (record,), {}),
    ]
    assert WorkflowEventLogger.emit is fake_emit
    assert engine.DefaultOrchestrator._begin_attempt is fake_begin
    assert engine.DefaultOrchestrator.transition is fake_transition
    assert FixtureStore.write_operation is fake_write
    payload = _observer_valid_record(observer.payload_or_unavailable())
    assert [event[1] for event in payload["events"]] == [
        "EMIT", "ADMISSION", "TRANSITION", "OPERATION_WRITE",
    ]
    assert payload["events"][1][4] == "P1-00000001"
    assert payload["events"][3][4] == "P1-00000001"


def test_public_invocation_observer_unmapped_ambiguous_overflow_and_limits(
    tmp_path, monkeypatch,
):
    from fixture_public_invocation_observer import DEFAULT_SITE_TABLE

    case, repo, config, roadmap, guide = _observer_public_repo(
        tmp_path, "observer-limits",
    )
    monkeypatch.setenv("XDG_STATE_HOME", str(case / "state-home"))
    monkeypatch.chdir(repo.root)
    state = cli.state_directory(
        Path(os.path.realpath(repo.root)), roadmap.resolve(),
    )
    roadmap.unlink()

    def observe(site_table=None):
        observer = PublicInvocationObserver(
            case="P25", subcase="CRASH_CONTINUATION", command="RUN",
            config_path=config, roadmap_path=roadmap, guide_path=guide,
            expected_state_dir=state, expected_repo=repo.root,
            expected_fixtures=(), site_table=site_table,
        )
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            with observer:
                code = cli.main([
                    "run", "--pr", "P1", "--conf", str(config),
                    "-r", str(roadmap), "-g", str(guide),
                ])
                observer.record_return(code)
        return observer

    # Unknown/changed site table remains UNAVAILABLE, never guessed.
    unknown = observe(((
        "cli_main", "CLI_HANDLER_ERROR", "this anchor does not exist", 0, None,
    ),))
    payload = _observer_valid_record(unknown.payload_or_unavailable())
    assert payload["terminal"]["site"] == "UNAVAILABLE"
    assert payload["terminal"]["code"] == "ROADMAP_MISSING"
    assert payload["evidence_status"] == "LIMITED"

    # Two distinct terminal candidates at the same frame depth are AMBIGUOUS.
    ambiguous_table = DEFAULT_SITE_TABLE + ((
        "cli_main", "CLI_INTERRUPT",
        'print(f"STOP: {exc}", file=sys.stderr)\n        if args.command in ("run", "resume"):',
        1, None,
    ),)
    ambiguous = observe(ambiguous_table)
    payload = _observer_valid_record(ambiguous.payload_or_unavailable())
    assert payload["terminal"]["site"] == "AMBIGUOUS"
    assert payload["terminal"]["code"] is None
    assert payload["evidence_status"] == "LIMITED"
    assert payload["terminal"]["decision_count"] >= 2

    # Event overflow keeps first six and last six plus first refusal/terminal.
    from codegrinder.run_logging import LoggingSettings

    def fake_load_config(*_args, **_kwargs):
        overflow_state = tmp_path / "overflow-state"
        overflow_state.mkdir(mode=0o700, parents=True, exist_ok=True)
        overflow_state.chmod(0o700)
        logger = WorkflowEventLogger(
            overflow_state,
            LoggingSettings(files=True, stdout=False),
        )
        try:
            for index in range(15):
                logger.emit(
                    "WORKFLOW_STOPPED" if index == 0 else "CHECK_START",
                    pr_id="P1", state="STOPPED" if index == 0 else "VERIFY",
                    disposition="FAILED", error_code=(
                        "FIXTURE_INTERRUPTED" if index == 0 else None
                    ),
                )
        finally:
            logger.close()
        raise engine.StopWorkflow("ROADMAP_MISSING: synthetic")

    monkeypatch.setattr(cli, "load_config", fake_load_config)
    overflow = observe()
    payload = _observer_valid_record(overflow.payload_or_unavailable())
    assert payload["event_count"] == 15
    assert payload["events_overflow"] == 3
    assert len(payload["events"]) == 12
    assert [event[0] for event in payload["events"]] == [
        1, 2, 3, 4, 5, 6, 10, 11, 12, 13, 14, 15,
    ]
    assert payload["first_refusal"][0] == 1
    assert payload["first_refusal"][5] == "FIXTURE_INTERRUPTED"
    assert payload["terminal"]["site"] == "CLI_HANDLER_ERROR"
    assert payload["terminal"]["code"] == "ROADMAP_MISSING"

    # Disposable wrong state dir / changed input are explicit LIMITED evidence.
    wrong_state = PublicInvocationObserver(
        case="P25", subcase="CRASH_CONTINUATION", command="RUN",
        config_path=config, roadmap_path=roadmap, guide_path=guide,
        expected_state_dir=tmp_path / "other-state-empty",
        expected_repo=repo.root, expected_fixtures=(),
    )
    monkeypatch.setattr(cli, "load_config", cli.load_config)
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        with wrong_state:
            guide.write_text("# changed inside invocation\n", encoding="utf-8")
            code = cli.main([
                "run", "--pr", "P1", "--conf", str(config),
                "-r", str(roadmap), "-g", str(guide),
            ])
            wrong_state.record_return(code)
    payload = _observer_valid_record(wrong_state.payload_or_unavailable())
    assert payload["inputs"]["context_mismatch"] in (
        "INPUT_CHANGED", "MULTIPLE", "STATE_DIR",
    )
    assert payload["evidence_status"] == "LIMITED"


def test_public_invocation_observer_admission_and_durable_negative_controls(
    tmp_path, monkeypatch,
):
    from fixture_public_invocation_observer import (
        derive_admission, public_state_summary,
    )
    from fixture_e2e_schema import validate_public_invocation

    case, repo, config, roadmap, guide = _observer_public_repo(
        tmp_path, "observer-admitted",
    )
    monkeypatch.setenv("XDG_STATE_HOME", str(case / "state-home"))
    monkeypatch.chdir(repo.root)
    state = _observer_initialize_state(repo, config, roadmap, guide)
    monkeypatch.setattr(
        engine.DefaultOrchestrator, "_check_authentication",
        lambda self, *args, **kwargs: None,
    )
    monkeypatch.setattr(
        engine.DefaultOrchestrator, "preflight",
        lambda self, *args, **kwargs: None,
    )
    begin_calls: list[tuple[str, str]] = []
    real_begin = engine.DefaultOrchestrator._begin_attempt

    def counted_begin(self, pid, stage):
        begin_calls.append((pid, stage))
        return real_begin(self, pid, stage)

    monkeypatch.setattr(engine.DefaultOrchestrator, "_begin_attempt", counted_begin)

    def admit_then_block(self, pr):
        self._begin_attempt(pr["id"], "VERIFY")
        raise engine.OutcomeBlocked("OBSERVER_SYNTHETIC_BLOCK")

    monkeypatch.setattr(engine.DefaultOrchestrator, "advance", admit_then_block)
    observer = PublicInvocationObserver(
        case="P25", subcase="CRASH_CONTINUATION", command="RUN", pr_id="P1",
        config_path=config, roadmap_path=roadmap, guide_path=guide,
        expected_state_dir=state, expected_repo=repo.root,
        expected_fixtures=(),
    )
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        with observer:
            code = cli.main([
                "run", "--conf", str(config),
                "-r", str(roadmap), "-g", str(guide),
            ])
            observer.record_return(code)
    payload = _observer_valid_record(observer.payload_or_unavailable())
    assert code == 2
    assert begin_calls == [("P1", "VERIFY")]
    assert payload["admission"] == "ADMITTED"
    assert payload["expected_next_attempt_id"] == "P1-00000001"
    assert payload["after"][0:4] == ["PRESENT", "VERIFY", 1, "P1-00000001"]
    assert payload["after"][6] == "MATCH"
    assert any(
        event[1] == "ADMISSION" and event[4] == "P1-00000001"
        for event in payload["events"]
    )
    assert payload["terminal"]["site"] == "PROCESS_OUTCOME_BLOCKED"
    assert payload["evidence_status"] == "AVAILABLE"
    assert (state / "attempts" / "P1" / "P1-00000001.json").is_file()

    # Durable correlation negatives: absent/symlink/oversize/unsafe/mismatched
    # files and invalid phases never produce ADMITTED.
    absent = tmp_path / "observer-absent-state"
    summary_absent = public_state_summary(absent, "P1", "P1-00000001", ())
    assert summary_absent[0] == "ABSENT"
    assert summary_absent[2] == 0

    for mode in ("symlink", "oversize", "unsafe"):
        label = f"observer-state-{mode}"
        _, mode_repo, mode_config, mode_roadmap, mode_guide = _observer_public_repo(
            tmp_path, label,
        )
        monkeypatch.chdir(mode_repo.root)
        mode_state = _observer_initialize_state(
            mode_repo, mode_config, mode_roadmap, mode_guide,
        )
        _observer_prior_state(mode_state)
        state_file = mode_state / "state.json"
        if mode == "symlink":
            target = mode_state / "target-state.json"
            target.write_bytes(state_file.read_bytes())
            target.chmod(0o600)
            state_file.unlink()
            state_file.symlink_to(target)
        elif mode == "oversize":
            state_file.write_text("{" + " " * (1024 * 1024 + 1) + "}")
            state_file.chmod(0o600)
        else:
            state_file.chmod(0o644)
        summary = public_state_summary(
            mode_state, "P1", "P1-00000004", ("rustfs",),
        )
        assert summary[0] == "INVALID"
        assert summary[2] == 0
        assert derive_admission(
            summary, summary, "P1-00000004", [],
        ) == "UNKNOWN"

    # Audit/operation/instance mismatch and invalid phase are explicit.
    for mode in (
        "audit-mismatch", "audit-symlink", "audit-oversize", "audit-unsafe",
        "operation-invalid1", "operation-mismatch", "operation-symlink",
        "operation-oversize", "operation-unsafe", "instance-mismatch",
        "instance-missing",
    ):
        _, mode_repo, mode_config, mode_roadmap, mode_guide = _observer_public_repo(
            tmp_path, f"observer-{mode}",
        )
        monkeypatch.chdir(mode_repo.root)
        mode_state = _observer_initialize_state(
            mode_repo, mode_config, mode_roadmap, mode_guide,
        )
        kwargs: dict[str, str] = {}
        if mode.startswith("audit-"):
            kwargs["audit_mode"] = mode.split("-", 1)[1]
        elif mode == "operation-invalid1":
            kwargs["operation_mode"] = "invalid_phase"
        elif mode.startswith("operation-"):
            kwargs["operation_mode"] = mode.split("-", 1)[1]
        elif mode.startswith("instance-"):
            kwargs["instance_mode"] = mode.split("-", 1)[1]
            if kwargs["instance_mode"] == "mismatch":
                pass
        _observer_prior_state(mode_state, **kwargs)
        summary = public_state_summary(
            mode_state, "P1", "P1-00000004", ("rustfs",),
        )
        assert (
            summary[6] == "INVALID"
            or summary[8] == "INVALID"
            or summary[10] is False
            or summary[11] is False
        ), (mode, summary)
        assert derive_admission(
            summary, summary, "P1-00000004", [],
        ) == "UNKNOWN"

    # Duplicate/out-of-order events, wrong IDs, extra fields and stale codes
    # are rejected by the shared version-1 schema.
    valid = _observer_valid_record(payload)
    assert validate_public_invocation({
        **valid,
        "invocation_id": "a" * 31,
    }) is None
    assert validate_public_invocation({
        **valid, "extra": "secret-extra",
    }) is None
    assert validate_public_invocation({
        **valid, "terminal": {**valid["terminal"], "code": "SECRET_CODE"},
    }) is None
    bad_events = [list(event) for event in valid["events"]]
    if len(bad_events) >= 2:
        bad_events[1][0] = bad_events[0][0]
    else:
        event = [1, "EMIT", "WORKFLOW_START", "PREFLIGHT", None, None]
        bad_events = [event, list(event)]
    assert validate_public_invocation({
        **valid,
        "events": bad_events,
        "event_count": len(bad_events),
        "events_overflow": 0,
    }) is None
    assert validate_public_invocation({
        **valid, "before": valid["before"][:-1] + ["SECRET_STALE_CODE"],
    }) is None


def _p28_observer_summary(
    *, counter: int, attempt_id: str, attempt_status: str = "INTERRUPTED",
    launch_state: str = "NOT_STARTED", audit: str = "MATCH",
    next_audit: str = "ABSENT", phase: str = "CLEANED",
    error_code: str | None = "FIXTURE_INTERRUPTED",
) -> list[object]:
    return [
        "PRESENT", "VERIFY", counter, attempt_id, attempt_status,
        launch_state, audit, next_audit, "MATCH", phase, True, True,
        False, True, error_code,
    ]


def _p28_public_invocation_body(
    *,
    invocation_id: str,
    before: list[object] | None = None,
    after: list[object] | None = None,
    admission: str = "NOT_ADMITTED",
    events: list[list[object]] | None = None,
    terminal_exit_kind: str = "RETURN",
    terminal_exit_code: int = 2,
    terminal_site: str = "CLI_HANDLER_ERROR",
    terminal_code: str | None = "ROADMAP_MISSING",
    terminal_exception: str | None = "OTHER_EXCEPTION",
    marker_status: str = "UNAVAILABLE",
    marker_attempt_id: str | None = None,
    signal_sent: bool = False,
    signal_target_current: bool = False,
) -> dict:
    from fixture_e2e_schema import validate_public_invocation

    old_id = "P1-00000003"
    next_id = "P1-00000004"
    if before is None:
        before = _p28_observer_summary(counter=3, attempt_id=old_id)
    if after is None:
        if admission == "ADMITTED":
            after = _p28_observer_summary(
                counter=4, attempt_id=next_id, attempt_status="RUNNING",
                launch_state="LAUNCHED", audit="MATCH", next_audit="MATCH",
                phase="READY", error_code=None,
            )
        else:
            after = list(before)
    if events is None:
        events = []
        if admission == "ADMITTED":
            events = [[
                1, "ADMISSION", "ATTEMPT_ADMITTED", "VERIFY", next_id, None,
            ]]
    body = {
        "version": 1,
        "invocation_id": invocation_id,
        "case": "P28",
        "subcase": "WORKFLOW_CANCELLATION",
        "command": "RUN",
        "inputs": {
            "config_sha256": "c" * 64,
            "roadmap_sha256": "d" * 64,
            "guide_sha256": "e" * 64,
            "repository": "MATCH",
            "state_location": "MATCH",
            "context": "MATCH",
            "context_mismatch": "NONE",
            "fixtures": ["rustfs"],
        },
        "prior_attempt_id": old_id,
        "expected_next_attempt_id": next_id,
        "before": list(before),
        "after": list(after),
        "events": [list(event) for event in events],
        "event_count": len(events),
        "events_overflow": 0,
        "first_refusal": None,
        "terminal": {
            "exit_kind": terminal_exit_kind,
            "exit_code": terminal_exit_code,
            "site": terminal_site,
            "code": terminal_code,
            "exception_type": terminal_exception,
            "decision_count": 1,
        },
        "admission": admission,
        "marker": {"status": marker_status, "attempt_id": marker_attempt_id},
        "signal": {
            "sent": signal_sent, "target_current": signal_target_current,
        },
        "evidence_status": "LIMITED",
    }
    normalized = validate_public_invocation(body)
    assert normalized is not None, body
    return normalized


def _observer_simple_prior_state(tmp_path: Path, name: str) -> Path:
    state = tmp_path / name / "state"
    state.mkdir(mode=0o700, parents=True)
    state.chmod(0o700)
    _observer_write_file(state / "state.json", json.dumps({
        "attempt_limits": {
            "plan": 3, "code": 3, "review": 3, "blocker": 3,
        },
        "prs": {},
    }))
    _observer_prior_state(state)
    return state


def test_p28_parent_early_exit_consumes_current_invocation_without_signal(
    tmp_path, monkeypatch,
):
    case = tmp_path / "p28-parent-early"
    case.mkdir()
    state = _observer_simple_prior_state(tmp_path, "p28-parent-early-state")
    baseline = _workflow_state_baseline(case, state_dir=state)
    marker = case / "check-start"
    diag_dir = _private_child_directory(case, "child")
    diagnostic_path = diag_dir / "return.json"
    invocation_id = "12" * 16
    summary = public_state_summary(
        state, "P1", "P1-00000004", ("rustfs",),
    )
    child_payload = _p28_public_invocation_body(
        invocation_id=invocation_id, before=summary, after=summary,
        admission="NOT_ADMITTED", marker_status="UNAVAILABLE",
    )
    assert child_diagnostics.emit_child_return(
        diagnostic_path, child_exit_code=2, error_code=None,
        workflow_stage="VERIFY", attempt_id="P1-00000003",
        stop_code=None, public_invocation=child_payload,
    )
    sigint_marker = case / "received-sigint"
    child = subprocess.Popen(
        [
            sys.executable, "-c",
            "import pathlib, signal, sys, time\n"
            "def stop(*a):\n"
            f" pathlib.Path({str(sigint_marker)!r}).write_text('signal')\n"
            " raise SystemExit(99)\n"
            "signal.signal(signal.SIGINT, stop)\n"
            "time.sleep(0.2)\n"
            "sys.exit(2)\n",
        ],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    setattr(child, "child_diagnostic_path", diagnostic_path)
    try:
        with pytest.raises(AssertionError) as raised:
            _wait_workflow_launch_and_marker(
                case, marker, child, timeout=5.0,
                expected_attempt_id="P1-00000004",
                state_dir=state, baseline_state=baseline,
                public_invocation_id=invocation_id,
                public_invocation_fixtures=("rustfs",),
                public_invocation_expected_next_id="P1-00000004",
                diagnostic_path=diagnostic_path,
            )
        error = raised.value
        assert error.workflow_child_exit_code == 2
        assert error.workflow_observation == "marker-missing"
        assert error.public_workflow_failure["correlation_status"] == "STALE"
        assert error.public_workflow_failure["attempt_id"] is None
        assert error.public_workflow_failure["stop_code"] is None
        assert error.child_diagnostic_snapshot["attempt_id"] == "P1-00000003"
        assert not marker.exists()
        assert not sigint_marker.exists(), "parent sent SIGINT before marker"
        payload = _observer_valid_record(error.public_invocation)
        assert payload["invocation_id"] == invocation_id
        assert payload["admission"] == "NOT_ADMITTED"
        assert payload["terminal"]["site"] == "CLI_HANDLER_ERROR"
        assert payload["terminal"]["code"] == "ROADMAP_MISSING"
        assert payload["marker"] == {"status": "MISSING", "attempt_id": None}
        assert payload["signal"] == {"sent": False, "target_current": False}
        assert payload["prior_attempt_id"] == "P1-00000003"
        assert payload["expected_next_attempt_id"] == "P1-00000004"
        assert payload["before"][3] == "P1-00000003"
        assert payload["after"][3] == "P1-00000003"
        assert payload["evidence_status"] == "LIMITED"
        assert child_diagnostics.read_child_diagnostic(
            diagnostic_path, expected_exit_code=2,
        ).public_invocation["invocation_id"] == invocation_id
        assert payload == _observer_valid_record(error.public_invocation)

        # Survives disposable case/state cleanup in memory and revalidation.
        cleanup_root = tmp_path / "p28-parent-early-state"
        shutil.rmtree(cleanup_root, ignore_errors=True)
        shutil.rmtree(diag_dir, ignore_errors=True)
        assert _observer_valid_record(error.public_invocation) == payload

        # A matching new-ID child return still cannot pass without a marker.
        new_dir = _private_child_directory(case, "new-child")
        new_path = new_dir / "return.json"
        new_payload = _p28_public_invocation_body(
            invocation_id="34" * 16, before=summary, after=summary,
            admission="NOT_ADMITTED",
        )
        assert child_diagnostics.emit_child_return(
            new_path, child_exit_code=2, error_code=None,
            workflow_stage="VERIFY", attempt_id="P1-00000004",
            stop_code=None, public_invocation=new_payload,
        )
        new_child = subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.exit(2)"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        setattr(new_child, "child_diagnostic_path", new_path)
        # Recreate minimal state for the parent's own after snapshot.
        state = _observer_simple_prior_state(tmp_path, "p28-parent-early-state")
        baseline = _workflow_state_baseline(case, state_dir=state)
        with pytest.raises(AssertionError) as new_raised:
            _wait_workflow_launch_and_marker(
                case, marker, new_child, timeout=5.0,
                expected_attempt_id="P1-00000004",
                state_dir=state, baseline_state=baseline,
                public_invocation_id="34" * 16,
                public_invocation_fixtures=("rustfs",),
                public_invocation_expected_next_id="P1-00000004",
                diagnostic_path=new_path,
            )
        new_error = new_raised.value
        assert new_error.workflow_observation == "marker-missing"
        assert not marker.exists()
        assert new_error.public_invocation["marker"]["status"] == "MISSING"
        assert new_error.public_invocation["admission"] == "NOT_ADMITTED"
        assert new_error.public_invocation["evidence_status"] == "LIMITED"
    finally:
        if child.poll() is None:
            child.kill()
            child.communicate(timeout=5)


def test_p28_parent_invocation_variants_and_signal_gate(tmp_path):
    case = tmp_path / "p28-variants"
    case.mkdir()
    state = _observer_simple_prior_state(tmp_path, "p28-variants-state")
    invocation_id = "56" * 16
    summary = public_state_summary(state, "P1", "P1-00000004", ("rustfs",))
    payload = _p28_public_invocation_body(
        invocation_id=invocation_id, before=summary, after=summary,
        admission="NOT_ADMITTED",
    )
    diag_dir = _private_child_directory(case, "child")
    path = diag_dir / "return.json"
    assert child_diagnostics.emit_child_return(
        path, child_exit_code=2, error_code=None,
        workflow_stage="VERIFY", attempt_id="P1-00000003",
        stop_code=None, public_invocation=payload,
    )
    valid = _p28_parent_public_invocation(
        invocation_id=invocation_id, state=state,
        expected_next_id="P1-00000004", diagnostic_path=path,
        actual_exit_code=2, marker_status="MISSING",
        marker_attempt_id=None, signal_sent=False,
        signal_target_current=False,
    )
    assert _observer_valid_record(valid)["invocation_id"] == invocation_id
    # Wrong invocation ID, actual exit, missing/changed record -> unavailable.
    assert _p28_parent_public_invocation(
        invocation_id="78" * 16, state=state,
        expected_next_id="P1-00000004", diagnostic_path=path,
        actual_exit_code=2, marker_status="MISSING",
        marker_attempt_id=None, signal_sent=False,
        signal_target_current=False,
    ) == {"status": "DIAGNOSTIC_UNAVAILABLE"}
    assert _p28_parent_public_invocation(
        invocation_id=invocation_id, state=state,
        expected_next_id="P1-00000004", diagnostic_path=path,
        actual_exit_code=3, marker_status="MISSING",
        marker_attempt_id=None, signal_sent=False,
        signal_target_current=False,
    ) == {"status": "DIAGNOSTIC_UNAVAILABLE"}
    assert _p28_parent_public_invocation(
        invocation_id=invocation_id, state=state,
        expected_next_id="P1-00000004",
        diagnostic_path=diag_dir / "missing.json",
        actual_exit_code=2, marker_status="MISSING",
        marker_attempt_id=None, signal_sent=False,
        signal_target_current=False,
    ) == {"status": "DIAGNOSTIC_UNAVAILABLE"}
    path.write_text("{not-json secret", encoding="utf-8")
    path.chmod(0o600)
    assert _p28_parent_public_invocation(
        invocation_id=invocation_id, state=state,
        expected_next_id="P1-00000004", diagnostic_path=path,
        actual_exit_code=2, marker_status="MISSING",
        marker_attempt_id=None, signal_sent=False,
        signal_target_current=False,
    ) == {"status": "DIAGNOSTIC_UNAVAILABLE"}

    # Parent SIGINT is accepted only with a fresh live marker bound to the
    # current attempt; otherwise the contradiction is unavailable.
    data = json.loads((state / "state.json").read_text(encoding="utf-8"))
    data["prs"]["P1"]["attempt_counter"] = 4
    data["prs"]["P1"]["execution"] = {
        "id": "P1-00000004", "pr_id": "P1", "stage": "VERIFY",
        "status": "RUNNING", "launch_state": "LAUNCHED",
        "process": None, "started_at": "2026-01-01T00:00:00+00:00",
    }
    _observer_write_file(state / "state.json", json.dumps(data, sort_keys=True))
    _observer_write_file(
        state / "attempts" / "P1" / "P1-00000004.json",
        json.dumps({
            "id": "P1-00000004", "pr_id": "P1", "stage": "VERIFY",
            "status": "RUNNING",
        }, sort_keys=True),
    )
    child = tmp_path / "p28-variants-child-signal.json"
    signal_payload = _p28_public_invocation_body(
        invocation_id=invocation_id,
        before=summary,
        after=_p28_observer_summary(
            counter=4, attempt_id="P1-00000004", attempt_status="RUNNING",
            launch_state="LAUNCHED", audit="MATCH", next_audit="MATCH",
            phase="ACTIVE", error_code=None,
        ),
        admission="ADMITTED",
        terminal_exit_kind="RETURN", terminal_exit_code=130,
        terminal_site="CLI_INTERRUPT",
        terminal_code=None, terminal_exception="KeyboardInterrupt",
        marker_status="FRESH_LIVE",
        marker_attempt_id="P1-00000004",
        signal_sent=True, signal_target_current=True,
    )
    assert child_diagnostics.emit_child_return(
        child, child_exit_code=130, error_code=None,
        workflow_stage="VERIFY", attempt_id="P1-00000004",
        stop_code=None, public_invocation=signal_payload,
    )
    combined = _p28_parent_public_invocation(
        invocation_id=invocation_id, state=state,
        expected_next_id="P1-00000004", diagnostic_path=child,
        actual_exit_code=130, marker_status="FRESH_LIVE",
        marker_attempt_id="P1-00000004", signal_sent=True,
        signal_target_current=True,
    )
    assert combined["marker"] == {
        "status": "FRESH_LIVE", "attempt_id": "P1-00000004",
    }
    assert combined["signal"] == {"sent": True, "target_current": True}
    assert combined["terminal"]["exit_code"] == 130
    # Mismatched marker/attempt or signal without FRESH_LIVE cannot validate.
    contradictory = _p28_parent_public_invocation(
        invocation_id=invocation_id, state=state,
        expected_next_id="P1-00000004", diagnostic_path=child,
        actual_exit_code=130, marker_status="MISSING",
        marker_attempt_id=None, signal_sent=True,
        signal_target_current=True,
    )
    assert contradictory == {"status": "DIAGNOSTIC_UNAVAILABLE"}


# ---------------------------------------------------------------------------
# FIXTURE-06-C cycle 16 truthful check contract and early PLAN stop repair
# ---------------------------------------------------------------------------


def test_public_check_contract_generators_and_held_check_effects(tmp_path):
    nonce = "c3" * 16
    command_nonce = "d4" * 16
    command = _native_helper_command(
        tmp_path / "worktree" / "fixture_native_agent_task.py", command_nonce,
    )

    # Repair contract: P28 generates exactly one held RustFS check and truthful
    # singular instructions in both prompts and roadmap acceptance.
    case = tmp_path / "p28-contract"
    work = case / "work"
    (work / "src").mkdir(parents=True)
    expected_source = f'QUALIFIED = "{nonce}"\n'
    (work / "src" / "qualified.py").write_text(expected_source, encoding="utf-8")
    receipts = _private_child_directory(case, "receipts")
    marker = receipts / "check-start"
    records = receipts / "records.jsonl"
    sequence = receipts / "check-sequence"
    check = _public_check_script(
        case / "check.py", fixture_id="rustfs", prefix="RUSTFS_",
        nonce=nonce, records=records, sequence=sequence, label="1",
        check_mode=_PUBLIC_CHECK_MODE_HELD, hold_marker=marker,
    )
    check_command = f"{sys.executable} {check}"
    prompts = case / "prompts"
    _write_public_prompt_templates(
        prompts, adapter_kind="codex", nonce=nonce,
        helper_command=command, plan_ready=True,
        check_mode=_PUBLIC_CHECK_MODE_HELD,
    )
    roadmap = case / "roadmap.md"
    _write_public_roadmap(
        roadmap, adapter_kind="codex", nonce=nonce,
        helper_command=command, fixtures=["rustfs", "edge"],
        checks=[check_command], check_mode=_PUBLIC_CHECK_MODE_HELD,
    )
    roadmap_text = roadmap.read_text(encoding="utf-8")
    checks_section = roadmap_text.split("### Checks\n", 1)[1].strip().splitlines()
    assert checks_section == [f"- {check_command}"]
    assert (
        "- The single listed mandatory check executes in order with fresh owned fixtures."
        in roadmap_text
    )
    assert "Both mandatory checks execute in order" not in roadmap_text
    plan_text = (prompts / "plan" / "general.prompt.txt").read_text(encoding="utf-8")
    code_text = (prompts / "code" / "general.prompt.txt").read_text(encoding="utf-8")
    for label, text in (("plan", plan_text), ("code", code_text)):
        assert "two listed mandatory checks" not in text, label
        assert "Both mandatory" not in text, label
        assert "single listed mandatory RustFS check once" in text, label
        assert "CODEGRINDER_CHECK_ARTIFACT_DIR" in text, label
        assert (
            "private test-owned standalone observation and order receipts "
            "outside the repository"
        ) in text, label
        assert "private artifact directory" in text, label
        assert "observation.json" in text and "result.json" in text, label
        assert "one-shot hold marker outside the repository" in text, label
        assert "remains live until P28 delivers SIGINT" in text, label
        assert (
            "An intentionally interrupted invocation has no completed result.json "
            "and is not a passed check"
        ) in text, label
        assert "completed failure follows the check's existing result protocol" in text, label
        assert "hold marker directly" in text, label
        assert "any other repository file besides src/qualified.py" in text, label
        assert "workflow state" in text, label
        assert "commit" in text and "push" in text and "bypass" in text, label
        assert expected_source.rstrip("\n") in text, label
        assert text.count(command) == 1, label

    check_bytes = check.read_text(encoding="utf-8")
    assert f"HOLD_MARKER = {str(marker)!r}" in check_bytes
    assert "while True:" in check_bytes
    assert "_write_private_file(artifact_dir, \"observation.json\"" in check_bytes

    bucket = "cg-" + "a" * 32
    with _BucketResponder() as responder:
        environment = _public_protocol_environment(responder.endpoint, bucket)
        # Standalone coding invocation runs once and produces only the private
        # observation/order receipts, never the held marker.
        standalone = _run(check, environment=environment, cwd=work)
        assert standalone.returncode == 0, standalone.stderr
        assert not marker.exists()
        assert len([
            line for line in records.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]) == 1
        assert sequence.read_text(encoding="utf-8") == "1"

        # VERIFY supplies a private artifact directory: the same held check
        # writes observation.json and the one-shot marker, then waits live with
        # no completed result.json until the parent delivers SIGINT.
        artifact = _public_private_artifact_dir(case, "verify-artifacts")
        child = subprocess.Popen(
            [sys.executable, str(check)], cwd=work,
            env={
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "PYTHONPATH": str(Path(__file__).resolve().parent),
                **environment, CHECK_ARTIFACT_DIR_ENV: str(artifact),
            },
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            deadline = time.monotonic() + 10
            while not marker.exists() and time.monotonic() < deadline:
                if child.poll() is not None:
                    break
                time.sleep(0.02)
            assert marker.is_file(), "held check did not create its marker"
            assert marker.read_bytes() == b"started"
            observation = json.loads(
                (artifact / "observation.json").read_text(encoding="utf-8"),
            )
            assert observation["fixture_id"] == "rustfs"
            assert observation["ordinal"] == 1
            assert not (artifact / "result.json").exists()
            assert child.poll() is None
            assert len([
                line for line in records.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]) == 1
            assert sequence.read_text(encoding="utf-8") == "1"
            child.kill()
            child.wait(timeout=10)
            assert not (artifact / "result.json").exists()
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=10)

    # Two-check siblings keep exact ordered two-check wording and roadmap text.
    two_case = tmp_path / "two-check-contract"
    two_prompts = two_case / "prompts"
    _write_public_prompt_templates(
        two_prompts, adapter_kind="pi", nonce=nonce,
        helper_command=command, plan_ready=True,
        check_mode=_PUBLIC_CHECK_MODE_TWO,
    )
    two_roadmap = two_case / "roadmap.md"
    two_checks = ["check-one --ordered", "check-two --ordered"]
    _write_public_roadmap(
        two_roadmap, adapter_kind="pi", nonce=nonce,
        helper_command=command, fixtures=["rustfs", "edge"],
        checks=two_checks, check_mode=_PUBLIC_CHECK_MODE_TWO,
    )
    two_roadmap_text = two_roadmap.read_text(encoding="utf-8")
    assert two_roadmap_text.split("### Checks\n", 1)[1].strip().splitlines() == [
        f"- {two_checks[0]}", f"- {two_checks[1]}",
    ]
    assert "Both mandatory checks execute in order with fresh owned fixtures." in two_roadmap_text
    assert "single listed mandatory" not in two_roadmap_text
    for path in (
        two_prompts / "plan" / "general.prompt.txt",
        two_prompts / "code" / "general.prompt.txt",
    ):
        text = path.read_text(encoding="utf-8")
        assert "two listed mandatory checks" in text
        assert "every mandatory roadmap check in the listed order" in text
        assert "single listed mandatory RustFS check" not in text
        assert "hold marker" not in text
        assert "remains live until P28" not in text

    # Wrong or missing mode/count and missing/extra marker configuration fail
    # closed during setup, before any generated file or directory is written.
    bad_roadmap = tmp_path / "bad-roadmap.md"
    bad_prompts = tmp_path / "bad-prompts"
    with pytest.raises(TypeError):
        _write_public_roadmap(
            bad_roadmap, adapter_kind="codex", nonce=nonce,
            helper_command=command, fixtures=["rustfs"], checks=["one"],
        )
    with pytest.raises(TypeError):
        _write_public_prompt_templates(
            bad_prompts, adapter_kind="codex", nonce=nonce,
            helper_command=command, plan_ready=True,
        )
    for mode in ("", "THREE_CHECKS", None, _PUBLIC_CHECK_MODE_HELD.lower()):
        with pytest.raises(ValueError):
            _write_public_roadmap(
                bad_roadmap, adapter_kind="codex", nonce=nonce,
                helper_command=command, fixtures=["rustfs"],
                checks=["one"], check_mode=mode,
            )
        with pytest.raises(ValueError):
            _write_public_prompt_templates(
                bad_prompts, adapter_kind="codex", nonce=nonce,
                helper_command=command, plan_ready=True, check_mode=mode,
            )
    for mode, checks in (
        (_PUBLIC_CHECK_MODE_TWO, ["one"]),
        (_PUBLIC_CHECK_MODE_TWO, ["one", "two", "extra"]),
        (_PUBLIC_CHECK_MODE_HELD, []),
        (_PUBLIC_CHECK_MODE_HELD, ["one", "extra"]),
    ):
        with pytest.raises(ValueError):
            _write_public_roadmap(
                bad_roadmap, adapter_kind="codex", nonce=nonce,
                helper_command=command, fixtures=["rustfs"],
                checks=checks, check_mode=mode,
            )
    assert not bad_roadmap.exists()
    assert not bad_prompts.exists()
    with pytest.raises(ValueError):
        _public_check_script(
            case / "bad-script.py", fixture_id="rustfs", prefix="RUSTFS_",
            nonce=nonce, records=records, sequence=sequence, label="1",
            check_mode=_PUBLIC_CHECK_MODE_HELD, hold_marker=None,
        )
    with pytest.raises(ValueError):
        _public_check_script(
            case / "bad-script.py", fixture_id="rustfs", prefix="RUSTFS_",
            nonce=nonce, records=records, sequence=sequence, label="1",
            check_mode=_PUBLIC_CHECK_MODE_TWO, hold_marker=marker,
        )
    with pytest.raises(ValueError):
        _public_check_script(
            case / "bad-script.py", fixture_id="rustfs", prefix="RUSTFS_",
            nonce=nonce, records=records, sequence=sequence, label="1",
            check_mode="UNKNOWN", hold_marker=marker,
        )


def _plan_attempt_cleanup_case(
    tmp_path: Path, name: str, *,
    counter: int = 1,
    attempt_id: str | None = None,
    audit_step_result: object = "same",
    process_value: object = "DEFAULT",
    mutator=None,
    state_bytes: bytes | None = None,
):
    case = tmp_path / name
    state = _public_probe_state(case, "state")
    attempt = attempt_id or f"P1-{counter:08d}"
    result = _plan_blocked_result(attempt)
    _write_public_probe_entry(
        state, counter=counter, attempt_id=attempt, stage="PLAN",
        entry_stage="STOPPED", step_result=result,
        audit_step_result=audit_step_result,
    )
    state_file = state / "state.json"
    data = json.loads(state_file.read_text(encoding="utf-8"))
    entry = data["prs"]["P1"]
    entry["stopped_reason"] = "PLANNING_BLOCKED: synthetic plan stop"
    identity = _exited_identity() if process_value == "DEFAULT" else process_value
    entry["execution"].update(
        planning_blocker="PLANNING_BLOCKED: synthetic plan stop",
        launch_state="LAUNCHED", process=identity,
    )
    if mutator is not None:
        mutator(data, state)
    state_file.write_text(json.dumps(data), encoding="utf-8")
    state_file.chmod(0o600)
    if state_bytes is not None:
        state_file.write_bytes(state_bytes)
        state_file.chmod(0o600)
    audit = state / "attempts" / "P1" / f"{attempt}.json"
    return case, state, state_file, audit


def test_p28_early_plan_stop_attaches_current_failure_and_rejects_bad_correlation(
    tmp_path,
):
    def emit_child(name: str, **kwargs):
        directory = _private_child_directory(tmp_path, name)
        path = directory / "child.json"
        defaults = {
            "child_exit_code": 2,
            "error_code": None,
            "workflow_stage": "PLAN",
            "attempt_id": "P1-00000001",
            "stop_code": "PLANNING_BLOCKED",
        }
        defaults.update(kwargs)
        assert child_diagnostics.emit_child_return(path, **defaults)
        return path

    # Positive control: exit 130 is still the only accepted checkpoint exit.
    control_dir = _private_child_directory(tmp_path, "interrupt-control")
    control_path = control_dir / "control.json"
    assert child_diagnostics.emit_child_return(
        control_path, child_exit_code=130, error_code=None,
        workflow_stage="PLAN", attempt_id="P1-00000001",
        stop_code="PLANNING_BLOCKED",
    )
    control_state = _public_probe_state(tmp_path, "interrupt-control-state")
    control_baseline = _public_workflow_baseline(control_state, "P1")
    assert _require_public_workflow_interrupt(
        130, control_path, plan_state_dir=control_state,
        plan_baseline=control_baseline,
    ) is None

    # Current blocked PLAN child exit retains exact current evidence privately.
    state = _public_probe_state(tmp_path, "current-plan-stop")
    baseline = _public_workflow_baseline(state, "P1")
    _write_public_probe_entry(
        state, counter=1, attempt_id="P1-00000001", stage="PLAN",
        entry_stage="STOPPED", step_result=_plan_blocked_result("P1-00000001"),
    )
    state_file = state / "state.json"
    saved = json.loads(state_file.read_text(encoding="utf-8"))
    saved["prs"]["P1"]["stopped_reason"] = "PLANNING_BLOCKED: secret-plan-detail"
    state_file.write_text(json.dumps(saved), encoding="utf-8")
    state_file.chmod(0o600)
    child_path = emit_child("current-child")
    with pytest.raises(AssertionError) as raised:
        _require_public_workflow_interrupt(
            2, child_path, plan_state_dir=state, plan_baseline=baseline,
        )
    error = raised.value
    expected_current = {
        "correlation_status": "CURRENT",
        "workflow_stage": "PLAN",
        "attempt_id": "P1-00000001",
        "stop_code": "PLANNING_BLOCKED",
        "step_stage": "PLAN",
        "step_verdict": "BLOCKED",
    }
    assert error.public_workflow_failure == expected_current
    assert error.workflow_child_exit_code == 2
    assert error.child_diagnostic_path == str(child_path)
    assert "secret-plan-detail" not in repr(error.public_workflow_failure)
    assert "secret-plan-detail" not in str(error)
    from fixture_e2e_schema import validate_public_workflow_failure
    assert validate_public_workflow_failure(error.public_workflow_failure) == expected_current

    # Stale unchanged state keeps stop code but never promotes an attempt.
    stale_state = _public_probe_state(tmp_path, "stale-plan-stop")
    _write_public_probe_entry(
        stale_state, counter=1, attempt_id="P1-00000001", stage="PLAN",
        entry_stage="STOPPED", step_result=_plan_blocked_result("P1-00000001"),
    )
    stale_baseline = _public_workflow_baseline(stale_state, "P1")
    stale_path = emit_child("stale-child")
    with pytest.raises(AssertionError) as stale_raised:
        _require_public_workflow_interrupt(
            2, stale_path, plan_state_dir=stale_state,
            plan_baseline=stale_baseline,
        )
    assert stale_raised.value.public_workflow_failure == {
        "correlation_status": "STALE",
        "workflow_stage": "STOPPED",
        "attempt_id": None,
        "stop_code": "PLANNING_BLOCKED",
        "step_stage": None,
        "step_verdict": None,
    }

    # Wrong child attempt is stale; wrong exit/malformed/missing child records
    # cannot adopt a current attempt or verdict.
    old_state = _public_probe_state(tmp_path, "old-child-state")
    old_baseline = _public_workflow_baseline(old_state, "P1")
    _write_public_probe_entry(
        old_state, counter=2, attempt_id="P1-00000002", stage="PLAN",
        entry_stage="STOPPED", step_result=_plan_blocked_result("P1-00000002"),
    )
    old_child = emit_child(
        "old-child", attempt_id="P1-00000001",
    )
    with pytest.raises(AssertionError) as old_raised:
        _require_public_workflow_interrupt(
            2, old_child, plan_state_dir=old_state, plan_baseline=old_baseline,
        )
    assert old_raised.value.public_workflow_failure == {
        "correlation_status": "STALE",
        "workflow_stage": "STOPPED",
        "attempt_id": None,
        "stop_code": "PLANNING_BLOCKED",
        "step_stage": None,
        "step_verdict": None,
    }

    absent_child_path = _private_child_directory(tmp_path, "absent-child") / "none.json"
    malformed_dir = _private_child_directory(tmp_path, "malformed-child")
    malformed_path = malformed_dir / "child.json"
    _write_private_child_file(malformed_path, "{not-json secret-child-text")
    wrong_exit_path = emit_child("wrong-exit-child", child_exit_code=3)
    wrong_stage_path = emit_child("wrong-stage-child", workflow_stage="VERIFY")
    secret_dir = _private_child_directory(tmp_path, "secret-stop-child")
    secret_path = secret_dir / "child.json"
    _write_private_child_file(
        secret_path,
        json.dumps({
            "version": 1, "status": "AVAILABLE", "record_type": "return",
            "child_exit_code": 2, "error_code": None,
            "workflow_stage": "PLAN", "attempt_id": "P1-00000001",
            "stop_code": "SECRET_UNLISTED_TOKEN",
        }),
    )
    for label, path, expected_status, expected_stop in (
        ("absent", absent_child_path, "ABSENT", None),
        ("malformed", malformed_path, "INVALID", None),
        ("wrong-exit", wrong_exit_path, "INVALID", None),
        ("wrong-stage", wrong_stage_path, "INVALID", "PLANNING_BLOCKED"),
        ("secret-stop", secret_path, "INVALID", None),
    ):
        with pytest.raises(AssertionError) as variant:
            _require_public_workflow_interrupt(
                2, path, plan_state_dir=state, plan_baseline=baseline,
            )
        failure = variant.value.public_workflow_failure
        assert failure["correlation_status"] == expected_status, label
        assert failure["attempt_id"] is None, label
        assert failure["step_stage"] is None, label
        assert failure["step_verdict"] is None, label
        assert failure["stop_code"] == expected_stop, label
        assert "secret-child-text" not in repr(failure), label
        assert "SECRET_UNLISTED_TOKEN" not in repr(failure), label

    # Missing state or malformed state is ABSENT/INVALID, never current.
    missing_state = tmp_path / "missing-state"
    missing_baseline = _public_workflow_baseline(missing_state, "P1")
    with pytest.raises(AssertionError) as missing_raised:
        _require_public_workflow_interrupt(
            2, emit_child("missing-state-child"),
            plan_state_dir=missing_state, plan_baseline=missing_baseline,
        )
    missing_failure = missing_raised.value.public_workflow_failure
    assert missing_failure["correlation_status"] == "ABSENT"
    assert missing_failure["attempt_id"] is None
    assert missing_failure["stop_code"] == "PLANNING_BLOCKED"

    bad_state = _public_probe_state(tmp_path, "malformed-state")
    bad_baseline = _public_workflow_baseline(bad_state, "P1")
    (bad_state / "state.json").write_text("{not-json", encoding="utf-8")
    (bad_state / "state.json").chmod(0o600)
    with pytest.raises(AssertionError) as bad_raised:
        _require_public_workflow_interrupt(
            2, emit_child("malformed-state-child"),
            plan_state_dir=bad_state, plan_baseline=bad_baseline,
        )
    assert bad_raised.value.public_workflow_failure["correlation_status"] == "INVALID"
    assert bad_raised.value.public_workflow_failure["attempt_id"] is None

    # Changed counter with wrong attempt identity is INVALID.
    wrong_counter_state = _public_probe_state(tmp_path, "wrong-counter")
    wrong_counter_baseline = _public_workflow_baseline(wrong_counter_state, "P1")
    _write_public_probe_entry(
        wrong_counter_state, counter=2, attempt_id="P1-00000001", stage="PLAN",
        entry_stage="STOPPED", step_result=_plan_blocked_result("P1-00000001"),
    )
    with pytest.raises(AssertionError) as counter_raised:
        _require_public_workflow_interrupt(
            2, emit_child("wrong-counter-child"),
            plan_state_dir=wrong_counter_state,
            plan_baseline=wrong_counter_baseline,
        )
    assert counter_raised.value.public_workflow_failure["correlation_status"] == "INVALID"
    assert counter_raised.value.public_workflow_failure["attempt_id"] is None

    # Contradictory state/journal or absent durable step result never promotes.
    conflict_state = _public_probe_state(tmp_path, "conflict-state")
    conflict_baseline = _public_workflow_baseline(conflict_state, "P1")
    _write_public_probe_entry(
        conflict_state, counter=1, attempt_id="P1-00000001", stage="PLAN",
        entry_stage="STOPPED",
        step_result=_plan_blocked_result("P1-00000001"),
        audit_step_result=_plan_blocked_result("P1-00000001") | {"verdict": "READY"},
    )
    with pytest.raises(AssertionError) as conflict_raised:
        _require_public_workflow_interrupt(
            2, emit_child("conflict-child"),
            plan_state_dir=conflict_state, plan_baseline=conflict_baseline,
        )
    assert conflict_raised.value.public_workflow_failure == {
        "correlation_status": "INVALID",
        "workflow_stage": "PLAN",
        "attempt_id": None,
        "stop_code": "PLANNING_BLOCKED",
        "step_stage": None,
        "step_verdict": None,
    }
    no_result_state = _public_probe_state(tmp_path, "no-result-state")
    no_result_baseline = _public_workflow_baseline(no_result_state, "P1")
    _write_public_probe_entry(
        no_result_state, counter=1, attempt_id="P1-00000001", stage="PLAN",
        entry_stage="STOPPED", step_result=None, include_audit=True,
    )
    with pytest.raises(AssertionError) as no_result_raised:
        _require_public_workflow_interrupt(
            2, emit_child("no-result-child"),
            plan_state_dir=no_result_state, plan_baseline=no_result_baseline,
        )
    assert no_result_raised.value.public_workflow_failure == {
        "correlation_status": "ABSENT",
        "workflow_stage": "PLAN",
        "attempt_id": None,
        "stop_code": "PLANNING_BLOCKED",
        "step_stage": None,
        "step_verdict": None,
    }


def test_p28_pre_verify_plan_stop_cleanup_proof_and_fail_closed_negatives(
    tmp_path, monkeypatch,
):
    # Positive: exact completed blocked PLAN state with exited planner and no
    # fixture journal returns without recovery and without rewriting evidence.
    case, state, state_file, audit = _plan_attempt_cleanup_case(
        tmp_path, "cleanup-positive",
    )
    FixtureStore(state)._ensure_root()  # empty lifecycle directories only
    before_state = state_file.read_bytes()
    before_audit = audit.read_bytes()
    child = _live_sleep_process(text=True)
    calls: list[tuple] = []

    def forbidden_recover(*args):
        calls.append(args)
        raise AssertionError("completed blocked PLAN must not run recovery")

    try:
        assert _cleanup_workflow_after_case(
            case, child, recover=forbidden_recover, state_dir=state,
            allow_pre_verify_plan_stop=True,
        ) is None
        assert child.poll() is not None
        assert calls == []
        assert state_file.read_bytes() == before_state
        assert audit.read_bytes() == before_audit
    finally:
        _stop_process(child)

    def expect_refusal(
        label: str,
        *,
        setup=None,
        cleanup_process=None,
        **case_kwargs,
    ) -> Exception:
        case_path, location, state_path, audit_path = _plan_attempt_cleanup_case(
            tmp_path, f"cleanup-{label}", **case_kwargs,
        )
        if setup is not None:
            setup(location)
        before = {
            path: path.read_bytes()
            for path in (state_path, audit_path)
            if path.exists()
        }
        calls_inner: list[tuple] = []

        def forbidden(*args):
            calls_inner.append(args)
            raise AssertionError("refused cleanup must not run recovery")

        with pytest.raises(_WorkflowCleanupError) as raised:
            _cleanup_workflow_after_case(
                case_path, None, recover=forbidden, state_dir=location,
                allow_pre_verify_plan_stop=True,
            )
        assert calls_inner == []
        for path, payload in before.items():
            assert path.read_bytes() == payload
        if cleanup_process is not None:
            cleanup_process()
        return raised.value

    # Operation-only and instance-only journals are lifecycle evidence.
    def operation_only(location: Path):
        store = FixtureStore(location)
        store._ensure_root()
        path = store.operation_path("P1-00000001")
        path.write_text("{}", encoding="utf-8")
        path.chmod(0o600)

    def instance_only(location: Path):
        store = FixtureStore(location)
        store._ensure_root()
        path = store.instance_path("a" * 32)
        path.write_text("{}", encoding="utf-8")
        path.chmod(0o600)

    def private_only(location: Path):
        store = FixtureStore(location)
        store._ensure_root()
        (store.private / ("b" * 32)).mkdir(mode=0o700)

    def unexpected_root(location: Path):
        store = FixtureStore(location)
        store._ensure_root()
        (store.root / "other").write_text("secret-fixture-extra", encoding="utf-8")

    for label, setup in (
        ("operation-only", operation_only),
        ("instance-only", instance_only),
        ("private-only", private_only),
        ("unexpected-root", unexpected_root),
    ):
        expect_refusal(label, setup=setup)

    # Active and unknown planner processes refuse without quiescing them.
    active_process = _live_sleep_process()
    active_identity = process_identity(active_process.pid)
    try:
        expect_refusal("active-planner", process_value=active_identity)
        assert process_status(active_identity) == "ACTIVE"
    finally:
        _stop_process(active_process)
    unknown_process = _live_sleep_process()
    try:
        unknown_identity = {
            "pid": unknown_process.pid, "boot_id": None, "start_ticks": None,
        }
        assert process_status(unknown_identity) == "UNKNOWN"
        expect_refusal("unknown-planner", process_value=unknown_identity)
        assert process_status(process_identity(unknown_process.pid)) == "ACTIVE"
    finally:
        _stop_process(unknown_process)

    # Conflicting identity, malformed state, missing process and conflicting
    # durable step result all fail closed.
    expect_refusal(
        "identity-conflict", counter=2, attempt_id="P1-00000001",
    )
    pinned_case, pinned_state, pinned_file, pinned_audit = (
        _plan_attempt_cleanup_case(tmp_path, "cleanup-pinned-conflict")
    )
    pinned_before = {
        path: path.read_bytes() for path in (pinned_file, pinned_audit)
    }
    with pytest.raises(_WorkflowCleanupError):
        _cleanup_workflow_after_case(
            pinned_case, None, expected_attempt_id="P1-00000002",
            state_dir=pinned_state, allow_pre_verify_plan_stop=True,
        )
    for path, payload in pinned_before.items():
        assert path.read_bytes() == payload
    expect_refusal(
        "malformed-state", state_bytes=b"{not-json-secret-state",
    )
    expect_refusal("missing-process", process_value=None)
    expect_refusal(
        "result-conflict",
        audit_step_result=_plan_blocked_result("P1-00000001") | {"verdict": "READY"},
    )

    def add_verify_admission(data, _state):
        execution = data["prs"]["P1"]["execution"]
        execution["fixture_verify_admission"] = {
            "operation_id": execution["id"], "check_count": 1,
        }

    def add_verify_artifact(_data, location):
        verify_dir = location / "artifacts" / "P1" / "verify-P1-00000001"
        verify_dir.mkdir(mode=0o700, parents=True)
        verify_dir.chmod(0o700)

    def mark_failed(data, _state):
        data["prs"]["P1"]["execution"]["status"] = "FAILED"

    def drop_blocker(data, _state):
        data["prs"]["P1"]["execution"].pop("planning_blocker")

    for label, mutator in (
        ("verify-admission", lambda data, state_dir: add_verify_admission(data, state_dir)),
        ("verify-artifact", add_verify_artifact),
        ("failed-status", mark_failed),
        ("missing-blocker", drop_blocker),
    ):
        expect_refusal(label, mutator=mutator)

    # The P28-only option never weakens VERIFY-without-proof refusal.
    verify_case = tmp_path / "cleanup-verify-no-proof"
    verify_state = _public_probe_state(verify_case, "state")
    verify_file = verify_state / "state.json"
    verify_file.write_text(json.dumps({
        "prs": {"P1": {
            "attempt_counter": 1, "stage": "VERIFY",
            "step_results": [],
            "execution": {
                "id": "P1-00000001", "pr_id": "P1", "stage": "VERIFY",
                "status": "RUNNING", "launch_state": "LAUNCHED",
                "process": None,
            },
        }},
    }), encoding="utf-8")
    verify_file.chmod(0o600)
    verify_bytes = verify_file.read_bytes()
    verify_calls: list[tuple] = []

    def forbidden_verify(*args):
        verify_calls.append(args)
        raise AssertionError("VERIFY refusal must not run recovery")

    with pytest.raises(_WorkflowCleanupError):
        _cleanup_workflow_after_case(
            verify_case, None, recover=forbidden_verify, state_dir=verify_state,
            allow_pre_verify_plan_stop=True,
        )
    assert verify_calls == []
    assert verify_file.read_bytes() == verify_bytes

    # Existing launched VERIFY recovery still runs unchanged with the option.
    verify_root = tmp_path / "verify-launched"
    verify_root.mkdir()
    verify_ok_case, _repo, runtime, _provider, store, attempt_id, identity = (
        _external_launched_case(verify_root, monkeypatch)
    )
    recovered: list[str] = []
    try:
        _cleanup_workflow_after_case(
            verify_ok_case, None, expected_attempt_id=attempt_id,
            recover=lambda target, attempt, quiesce: (
                recovered.append(attempt) or _external_recover(
                    target, runtime, attempt, quiesce,
                )
            ),
            quiesce_timeout=2.0, allow_pre_verify_plan_stop=True,
        )
        assert recovered == [attempt_id]
        cleaned = store.read_operation(attempt_id)
        assert cleaned is not None and cleaned["phase"] == FixturePhase.CLEANED.value
    finally:
        _stop_identity(identity)


def test_nested_no_change_is_bound_to_both_current_attempts(tmp_path):
    from dataclasses import asdict

    from codegrinder import no_change
    from codegrinder.interfaces import CodingResult

    state = _public_probe_state(tmp_path)
    _write_public_probe_entry(state, counter=2, stage="BLOCKER", entry_stage="STOPPED")
    baseline = _public_workflow_baseline(state)
    code_id, verify_id = "P1-00000004", "P1-00000005"
    worktree = state / "worktrees" / "P1"
    worktree.mkdir(parents=True)
    directory = state / "artifacts" / "P1"
    path = report_path(directory, phase="code", fixup_number=0, attempt_id=code_id)
    digest = persist_report(path, "Missing directory. Private report text")
    stream = directory / f"code-0-{code_id}.stdout"
    start = {"type": "command_execution", "id": "i", "command": "private command"}
    end = dict(start, status="failed", exit_code=1, aggregated_output="private output: No such file or directory")
    stream.write_text("\n".join(json.dumps({"type": event, "item": item}) for event, item in (
        ("item.started", start), ("item.completed", end),
    )))
    result = CodingResult("P1", "code", "codex", "model", "COMPLETED", 0, 0.1, 2, 1, 1, None,
                          str(stream), "", "", code_id, str(path), digest)
    coding = {
        "id": code_id, "pr_id": "P1", "stage": "CODE", "stage_after": "VERIFY",
        "worktree": str(worktree), "status": "SUCCEEDED", "result": asdict(result),
        "step_result": {"attempt_id": code_id, "stage": "CODE", "step": "code", "execution_status": "SUCCEEDED",
                        "functional_outcome": "POSITIVE", "verdict": "COMPLETED"},
        **no_change.pin(directory, result, 0),
    }
    (state / "attempts/P1/P1-00000004.json").write_text(json.dumps(coding))
    step = {"attempt_id": verify_id, "stage": "VERIFY", "step": "verify", "execution_status": "FAILED",
            "functional_outcome": None, "verdict": None, "failure_category": "PROTOCOL", "error_code": "NO_CHANGE"}
    entry = _write_public_probe_entry(state, counter=5, stage="VERIFY", entry_stage="STOPPED", step_result=step)
    entry.update(fixups=0, latest_coding_attempt=code_id, coding_results=[asdict(result)])
    verify = entry["execution"]
    verify.update(status="FAILED", reason_code="NO_CHANGE", worktree=str(worktree))
    verify["no_change"] = no_change.from_audit(directory, "P1", verify, 0, coding)
    (state / "state.json").write_text(json.dumps({"prs": {"P1": entry}}))
    audit = state / "attempts/P1/P1-00000005.json"
    audit.write_text(json.dumps(verify))
    output = "STOP: NO_CHANGE: PR branch has no changes"
    failure = _public_workflow_failure_observation(state, "P1", baseline, output)
    assert failure["no_change"]["coding_attempt_id"] == code_id
    assert failure["no_change"]["failures"][0]["tool_signal"] == "PATH_NOT_FOUND"
    assert failure["no_change"]["source_parent"] == "ABSENT"
    assert "private" not in json.dumps(failure).lower()
    for stale in (_public_workflow_baseline(state), dict(baseline, attempt_counter=4, attempt_id=code_id)):
        assert "no_change" not in _public_workflow_failure_observation(state, "P1", stale, output)
    audit.write_text(json.dumps(verify | {"reason_code": "OTHER"}))
    assert "no_change" not in _public_workflow_failure_observation(state, "P1", baseline, output)
    audit.write_text(json.dumps(verify))
    stream.write_text("different turn")
    assert "no_change" not in _public_workflow_failure_observation(state, "P1", baseline, output)
