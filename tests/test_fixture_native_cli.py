"""Actual installed Codex/Pi native fixture-boundary qualification.

This is a separate local gate, never hosted CI and never an ordinary unit run.
Every case uses a real owned RustFS health endpoint and the real CLI binary.
Only non-secret generated markers and health URLs enter the probe environment.
"""
from __future__ import annotations

import http.client
import http.server
import json
import os
import shlex
import subprocess
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

from codegrinder.adapters.codex_coding import CodexCodingAdapter
from codegrinder.adapters.native_probe import (
    FixtureProbeFailure,
    codex_command_is_controlled,
    codex_tool_executions,
    parse_probe_stream,
    probe_environment,
    probe_prompt,
    result_token,
)
from codegrinder.adapters.pi import PiAdapter
from codegrinder.interfaces import FIXTURE_PROBE_COMMAND, FixtureQualificationTask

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


def _denial_argv() -> list[str]:
    args = CodexCodingAdapter()._argv()
    assert args[-1] == "-"
    assert args.count("-") == 1
    args[-1:-1] = ["-c", "sandbox_workspace_write.network_access=false"]
    assert args[-1] == "-"
    assert args.count("-") == 1
    return args


def _forwarding_health(upstream_endpoint: str):
    """Instrumented loopback forwarder with an independent request ledger."""

    class ForwardingHealth:
        def __init__(self):
            self.requests: list[str] = []
            requests = self.requests
            upstream = upstream_endpoint.removeprefix("http://")
            host, port = upstream.split(":")

            class Handler(http.server.BaseHTTPRequestHandler):
                def log_message(self, *_args):
                    return None

                def do_GET(self):  # noqa: N802 - stdlib hook
                    requests.append(self.path)
                    connection = http.client.HTTPConnection(host, int(port), timeout=5)
                    try:
                        connection.request("GET", self.path)
                        response = connection.getresponse()
                        body = response.read()
                        status = response.status
                    finally:
                        connection.close()
                    self.send_response(status)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

            self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

        @property
        def endpoint(self) -> str:
            return f"http://127.0.0.1:{self.server.server_address[1]}"

        def __enter__(self):
            self.thread.start()
            return self

        def __exit__(self, *_exc):
            self.server.shutdown()
            self.server.server_close()
            self.thread.join(timeout=5)

    return ForwardingHealth()


def _codex_final_text(events) -> str:
    texts = []
    for event in events:
        if event.get("type") != "item.completed":
            continue
        item = event.get("item")
        if isinstance(item, dict) and item.get("type") == "agent_message":
            text = item.get("text")
            if isinstance(text, str):
                texts.append(text)
    return texts[-1] if texts else ""


def _receipt_environment(base: dict[str, str], directory: Path, receipt: Path):
    """Instrument the exact command's Python process with a private receipt.

    Codex 0.174.0 sometimes omits command_execution events while still running
    the command. The receipt is written by sitecustomize only when
    /proc/self/cmdline proves the exact controlled ``-c`` code started.
    """
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "sitecustomize.py").write_text(
        "import os\n"
        "p = os.environ.get('CODEGRINDER_DENIAL_RECEIPT')\n"
        "e = os.environ.get('CODEGRINDER_DENIAL_COMMAND')\n"
        "if p and e:\n"
        "    try:\n"
        "        raw = open('/proc/self/cmdline', 'rb').read().split(b'\\0')\n"
        "        args = [part.decode('utf-8', 'replace') for part in raw if part]\n"
        "    except OSError:\n"
        "        args = []\n"
        "    if args[1:] == ['-c', e]:\n"
        "        with open(p, 'w') as handle:\n"
        "            handle.write('EXACT')\n"
    )
    environment = dict(base)
    existing = environment.get("PYTHONPATH")
    environment["PYTHONPATH"] = (
        str(directory) + (":" + existing if existing else "")
    )
    environment["CODEGRINDER_DENIAL_RECEIPT"] = str(receipt)
    environment["CODEGRINDER_DENIAL_COMMAND"] = shlex.split(
        FIXTURE_PROBE_COMMAND
    )[2]
    return environment


def _validate_codex_denial(
    output: str, marker: str, *, forwarded: list[str], execution_receipt: bool
) -> None:
    """Require executed denial evidence and an empty policy ledger.

    Codex 0.174.0 may omit command events while still running the command. The
    independent process receipt proves the exact controlled ``-c`` code
    started; final assistant prose is never the oracle. The loopback ledger
    proves the same approved-policy request is forwarded while the denial
    invocation forwards none.
    """
    events = parse_probe_stream(output)
    executions = codex_tool_executions(events)
    final_text = _codex_final_text(events)
    assert result_token(marker) not in final_text
    assert events[-1].get("type") == "turn.completed"
    assert not any(event.get("type") in {"turn.failed", "error"} for event in events)
    if executions:
        assert len(executions) == 1
        execution = executions[0]
        assert codex_command_is_controlled(execution.command)
        assert execution.failed is True
        if execution.exit_code is not None:
            assert type(execution.exit_code) is int and execution.exit_code != 0
        assert result_token(marker) not in execution.output
    else:
        assert execution_receipt is True
    # The independent differential observation, not prose, establishes that
    # the executed command was denied by the test policy.
    assert forwarded == []


def _run_codex_denied(
    task: FixtureQualificationTask, environment: dict[str, str] | None = None
) -> str:
    environment = probe_environment(
        os.environ if environment is None else environment, task.marker, task.url
    )
    completed = subprocess.run(
        _denial_argv(), cwd=str(task.worktree), input=probe_prompt(), text=True,
        capture_output=True, timeout=task.timeout_seconds, check=False,
        env=environment,
    )
    # A CLI/config/auth failure is not a policy denial.
    assert completed.returncode == 0, completed.stderr
    lowered = completed.stderr.lower()
    assert not any(part in lowered for part in (
        "not logged in", "authentication", "login required", "invalid config",
    ))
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
    with _forwarding_health(rustfs.endpoint) as forwarder:
        task = _task(make_repo(tmp_path).root, forwarder.endpoint + "/health")
        CodexCodingAdapter().qualify_fixture(task)
        assert forwarder.requests == ["/health"]
    assert _host_health(rustfs.endpoint) == 200
    print("codex", subprocess.run(["codex", "--version"], capture_output=True, text=True).stdout.strip())


def test_native_codex_missing_marker_fails_while_host_ready(tmp_path, rustfs):
    task = _task(make_repo(tmp_path).root, rustfs.endpoint + "/health")
    with patch("codegrinder.adapters.codex_coding.probe_environment", _base_without_marker):
        with pytest.raises(FixtureProbeFailure):
            CodexCodingAdapter().qualify_fixture(task)
    assert _host_health(rustfs.endpoint) == 200


def test_native_codex_network_denial_fails_while_host_ready(tmp_path, rustfs):
    with _forwarding_health(rustfs.endpoint) as forwarder:
        assert _host_health(rustfs.endpoint) == 200
        repo = make_repo(tmp_path / "repo").root
        receipt = tmp_path / "receipt"
        environment = _receipt_environment(
            dict(os.environ), tmp_path / "receipt-tools", receipt,
        )
        marker = "native-" + os.urandom(8).hex()
        task = FixtureQualificationTask(
            worktree=repo, state_dir=tmp_path / "state",
            url=forwarder.endpoint + "/health", marker=marker,
            timeout_seconds=120, environment=environment,
        )
        # Approved policy at the same forwarded endpoint must succeed and run
        # the exact command from the same worktree and environment.
        CodexCodingAdapter().qualify_fixture(task)
        assert forwarder.requests == ["/health"]
        assert receipt.read_text() == "EXACT"
        forwarder.requests.clear()
        receipt.unlink()
        # The single denial-policy invocation must run the exact command and
        # fail without forwarding.
        output = _run_codex_denied(task, environment)
        assert receipt.exists() and receipt.read_text() == "EXACT"
        _validate_codex_denial(
            output, task.marker, forwarded=forwarder.requests,
            execution_receipt=receipt.exists(),
        )
        # Host and approved-policy access remain healthy afterward.
        assert _host_health(rustfs.endpoint) == 200
        forwarder.requests.clear()
        receipt.unlink()
        CodexCodingAdapter().qualify_fixture(task)
        assert forwarder.requests == ["/health"]


def test_native_codex_denial_oracle_rejects_malformed_argv_evidence():
    marker = "denial-control"
    command = CodexCodingAdapter()._argv()
    events = [
        {"type": "thread.started", "thread_id": "control"},
        {"type": "item.started", "item": {
            "id": "probe-1", "type": "command_execution",
            "command": "python3 --malformed " + " ".join(command),
        }},
        {"type": "item.completed", "item": {
            "id": "probe-1", "type": "command_execution", "status": "failed",
            "exit_code": 1,
            "output": "PermissionError: [Errno 1] Operation not permitted in socket",
        }},
        {"type": "turn.completed", "usage": {}},
    ]
    output = "\n".join(json.dumps(event) for event in events)
    with pytest.raises(AssertionError):
        _validate_codex_denial(output, marker, forwarded=[], execution_receipt=False)


def test_native_codex_denial_oracle_rejects_prose_only_evidence():
    marker = "denial-control"
    events = [
        {"type": "thread.started", "thread_id": "control"},
        {"type": "item.started", "item": {
            "id": "probe-1", "type": "command_execution",
            "command": FIXTURE_PROBE_COMMAND,
        }},
        {"type": "item.failed", "item": {
            "id": "probe-1", "type": "command_execution", "status": "failed",
        }},
        {"type": "item.completed", "item": {
            "type": "agent_message",
            "text": "PermissionError: Operation not permitted while opening socket",
        }},
        {"type": "turn.completed", "usage": {}},
    ]
    output = "\n".join(json.dumps(event) for event in events)
    # Same failed-item/final-prose shape, but the ledger proves the request
    # was forwarded, so the denial oracle must not accept it.
    with pytest.raises(AssertionError):
        _validate_codex_denial(output, marker, forwarded=["/health"], execution_receipt=False)


def test_native_codex_denial_oracle_rejects_missing_tool_evidence():
    marker = "denial-control"
    events = [
        {"type": "thread.started", "thread_id": "control"},
        {"type": "item.completed", "item": {
            "type": "agent_message",
            "text": "PermissionError: Operation not permitted while opening socket",
        }},
        {"type": "turn.completed", "usage": {}},
    ]
    output = "\n".join(json.dumps(event) for event in events)
    with pytest.raises(AssertionError):
        _validate_codex_denial(output, marker, forwarded=[], execution_receipt=False)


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
