"""Actual installed Codex/Pi native fixture-boundary qualification.

This is a separate local gate, never hosted CI and never an ordinary unit run.
Every case uses a real owned RustFS health endpoint and the real CLI binary.
Only non-secret generated markers and health URLs enter the probe environment.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from codegrinder.adapters.codex_coding import CodexCodingAdapter
from codegrinder.adapters.native_probe import (
    FixtureProbeFailure,
    probe_environment,
    probe_prompt,
    result_token,
)
from codegrinder.adapters.pi import PiAdapter
from codegrinder.interfaces import FixtureQualificationTask

from fixture_podman_support import make_repo
from fixture_runtime_support import HarnessRustFS, assert_runtime, free_port

pytestmark = pytest.mark.native_fixture_cli

ROOT = Path(__file__).resolve().parents[1]


def _required_cli(name: str) -> str:
    executable = os.environ.get(name.upper(), name)
    result = subprocess.run([executable, "--version"], capture_output=True, text=True, check=False)
    assert result.returncode == 0, f"{executable} is unavailable"
    return executable


def _task(tmp_path: Path, url: str) -> FixtureQualificationTask:
    return FixtureQualificationTask(
        worktree=tmp_path, state_dir=tmp_path / "state", url=url,
        marker="native-" + os.urandom(8).hex(), timeout_seconds=120,
    )


def _host_health(endpoint: str) -> int:
    import http.client

    host, port = endpoint.removeprefix("http://").split(":")
    connection = http.client.HTTPConnection(host, int(port), timeout=5)
    try:
        connection.request("GET", "/health")
        response = connection.getresponse()
        response.read()
        return response.status
    finally:
        connection.close()


def _base_without_marker(base, marker, url):
    environment = probe_environment(base, marker, url)
    environment.pop("CODEGRINDER_FIXTURE_PROBE_MARKER", None)
    return environment


def _run_codex_denied(task: FixtureQualificationTask) -> str:
    adapter = CodexCodingAdapter()
    args = adapter._argv()
    args[args.index("-"): args.index("-")] = [
        "-c", "sandbox_workspace_write.network_access=false", "-",
    ]
    environment = probe_environment(os.environ, task.marker, task.url)
    completed = subprocess.run(
        args, cwd=str(task.worktree), input=probe_prompt(), text=True,
        capture_output=True, timeout=task.timeout_seconds, check=False, env=environment,
    )
    return completed.stdout


@pytest.fixture
def rustfs():
    assert_runtime()
    harness = HarnessRustFS()
    try:
        harness.start()
    except BaseException:
        try:
            harness.cleanup()
        except BaseException:
            pass
        raise
    try:
        yield harness
    finally:
        harness.cleanup()


def test_native_codex_positive_probe(tmp_path, rustfs, capsys):
    _required_cli("codex")
    task = _task(make_repo(tmp_path).root, rustfs.endpoint + "/health")
    CodexCodingAdapter().qualify_fixture(task)
    assert _host_health(rustfs.endpoint) == 200
    print("codex", subprocess.run(["codex", "--version"], capture_output=True, text=True).stdout.strip())


def test_native_codex_missing_marker_fails_while_host_ready(tmp_path, rustfs):
    task = _task(make_repo(tmp_path).root, rustfs.endpoint + "/health")
    with patch("codegrinder.adapters.codex_coding.probe_environment", _base_without_marker):
        with pytest.raises(FixtureProbeFailure):
            CodexCodingAdapter().qualify_fixture(task)
    assert _host_health(rustfs.endpoint) == 200


def test_native_codex_network_denial_fails_while_host_ready(tmp_path, rustfs):
    task = _task(make_repo(tmp_path).root, rustfs.endpoint + "/health")
    output = _run_codex_denied(task)
    assert result_token(task.marker) not in output
    assert _host_health(rustfs.endpoint) == 200


def test_native_pi_positive_probe(tmp_path, rustfs):
    _required_cli("pi")
    task = _task(tmp_path, rustfs.endpoint + "/health")
    PiAdapter().qualify_fixture(task)
    assert _host_health(rustfs.endpoint) == 200
    print("pi", subprocess.run(["pi", "--version"], capture_output=True, text=True).stdout.strip())


def test_native_pi_missing_marker_fails_while_host_ready(tmp_path, rustfs):
    task = _task(tmp_path, rustfs.endpoint + "/health")
    with patch("codegrinder.adapters.pi.probe_environment", _base_without_marker):
        with pytest.raises(FixtureProbeFailure):
            PiAdapter().qualify_fixture(task)
    assert _host_health(rustfs.endpoint) == 200


def test_native_pi_closed_port_fails_while_host_ready(tmp_path, rustfs):
    task = _task(tmp_path, f"http://127.0.0.1:{free_port()}/health")
    with pytest.raises(FixtureProbeFailure):
        PiAdapter().qualify_fixture(task)
    assert _host_health(rustfs.endpoint) == 200
