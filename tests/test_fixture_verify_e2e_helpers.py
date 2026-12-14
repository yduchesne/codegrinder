"""Deterministic negative controls for the host-only VERIFY case helpers."""
from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from test_fixture_verify_e2e import (
    _assert_owned_bucket_binding,
    _s3_head_script,
    _s3_script,
    _wait_for_worker_marker,
)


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
    """Disposable local HTTP S3 responder that records request paths."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, str]] = []
        responder = self

        class Handler(BaseHTTPRequestHandler):
            def _record(self) -> None:
                responder.requests.append((self.command, self.path))
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_PUT(self) -> None:
                self._record()

            def do_HEAD(self) -> None:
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
