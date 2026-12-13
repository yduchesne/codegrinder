"""Actual installed Codex/Pi native fixture-boundary qualification.

This is a separate local gate, never hosted CI and never an ordinary unit run.
Every case uses a real owned RustFS health endpoint and the real CLI binary.
Only non-secret generated markers and health URLs enter the probe environment.
"""
from __future__ import annotations

import errno
import http.client
import http.server
import json
import os
import shlex
import socket
import subprocess
import threading
from dataclasses import replace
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
from fixture_runtime_support import HarnessRustFS, assert_runtime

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
    assert "CODEGRINDER_FIXTURE_PROBE_MARKER" not in environment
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


_DENIAL_RECEIPT_LIMIT = 8192
_DENIAL_ERRNOS = frozenset({
    errno.EPERM, errno.EACCES, errno.ENETUNREACH, errno.EHOSTUNREACH,
    errno.ENETDOWN,
})


def _receipt_environment(
    base: dict[str, str], directory: Path, receipt: Path, url: str
):
    """Instrument the exact command's Python process with a private receipt.

    Codex 0.174.0 sometimes omits command_execution events while still running
    the command. The test-only ``sitecustomize`` wrapper activates only when
    /proc/self/cmdline proves the exact controlled ``-c`` code started. It
    records the exact Request attempt and then the terminal HTTP or socket
    outcome of that same ``open`` call. A startup-only marker is not evidence
    that any request was attempted.
    """
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "sitecustomize.py").write_text(
        "import json, os, urllib.error, urllib.request\n"
        "_path = os.environ.get('CODEGRINDER_DENIAL_RECEIPT')\n"
        "_command = os.environ.get('CODEGRINDER_DENIAL_COMMAND')\n"
        "_url = os.environ.get('CODEGRINDER_DENIAL_URL')\n"
        "def _exact():\n"
        "    try:\n"
        "        raw = open('/proc/self/cmdline', 'rb').read().split(b'\\0')\n"
        "        args = [part.decode('utf-8', 'replace') for part in raw if part]\n"
        "    except OSError:\n"
        "        return False\n"
        "    return args[1:] == ['-c', _command]\n"
        "def _write(record):\n"
        "    try:\n"
        "        if os.path.getsize(_path) > 8192:\n"
        "            return\n"
        "    except OSError:\n"
        "        pass\n"
        "    line = json.dumps(record, sort_keys=True, separators=(',', ':'))\n"
        "    with open(_path, 'a', encoding='utf-8') as handle:\n"
        "        handle.write(line + '\\n')\n"
        "if _path and _command and _url and _exact():\n"
        "    _original_open = urllib.request.OpenerDirector.open\n"
        "    def _open(self, fullurl, data=None, *args, **kwargs):\n"
        "        if isinstance(fullurl, urllib.request.Request):\n"
        "            url = fullurl.full_url\n"
        "            method = fullurl.get_method()\n"
        "        else:\n"
        "            url = fullurl\n"
        "            method = 'GET'\n"
        "        _write({'event': 'attempt', 'url': url, 'method': method})\n"
        "        try:\n"
        "            response = _original_open(self, fullurl, data, *args, **kwargs)\n"
        "        except urllib.error.URLError as exc:\n"
        "            reason = exc.reason\n"
        "            if isinstance(reason, TimeoutError):\n"
        "                _write({'event': 'outcome', 'timeout': True})\n"
        "            elif isinstance(reason, OSError):\n"
        "                _write({'event': 'outcome', 'errno': reason.errno})\n"
        "            else:\n"
        "                _write({'event': 'outcome', 'error': type(reason).__name__})\n"
        "            raise\n"
        "        except TimeoutError:\n"
        "            _write({'event': 'outcome', 'timeout': True})\n"
        "            raise\n"
        "        except BaseException:\n"
        "            _write({'event': 'outcome', 'error': 'OTHER'})\n"
        "            raise\n"
        "        _write({'event': 'outcome', 'status': getattr(response, 'status', None)})\n"
        "        return response\n"
        "    urllib.request.OpenerDirector.open = _open\n"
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
    environment["CODEGRINDER_DENIAL_URL"] = url
    return environment


def _read_request_receipt(receipt: Path) -> list[dict]:
    raw = receipt.read_bytes()
    assert raw
    assert len(raw) <= _DENIAL_RECEIPT_LIMIT
    records = []
    for line in raw.decode("utf-8").splitlines():
        assert line
        record = json.loads(line)
        assert isinstance(record, dict)
        records.append(record)
    return records


def _validate_request_receipt(records: list[dict], url: str, outcome: dict) -> None:
    """Require the exact controlled GET and its one terminal outcome."""
    assert records == [
        {"event": "attempt", "url": url, "method": "GET"},
        {"event": "outcome", **outcome},
    ]


def _validate_denial_receipt(records: list[dict], url: str) -> None:
    """Require one exact GET attempt and one recognized denial outcome."""
    assert len(records) == 2
    attempt, outcome = records
    assert attempt == {"event": "attempt", "url": url, "method": "GET"}
    assert outcome.get("event") == "outcome"
    assert set(outcome) == {"event", "errno"}
    assert outcome.get("errno") in _DENIAL_ERRNOS


def _validate_codex_denial(
    output: str, marker: str, *, forwarded: list[str],
    receipt_records: list[dict], url: str,
) -> None:
    """Require executed denial evidence and an empty policy ledger.

    Codex 0.174.0 may omit command events or report multiple failed records
    while running one command. The independent process receipt proves the
    exact controlled request was attempted and denied; final assistant prose
    is never the oracle. The loopback ledger proves the same approved-policy
    request is forwarded while the denial invocation forwards none.
    """
    events = parse_probe_stream(output)
    executions = codex_tool_executions(events)
    final_text = _codex_final_text(events)
    assert result_token(marker) not in final_text
    assert events[-1].get("type") == "turn.completed"
    assert not any(event.get("type") in {"turn.failed", "error"} for event in events)
    for execution in executions:
        assert codex_command_is_controlled(execution.command)
        assert execution.failed is True
        if execution.exit_code is not None:
            assert type(execution.exit_code) is int and execution.exit_code != 0
        assert result_token(marker) not in execution.output
    _validate_denial_receipt(receipt_records, url)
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


@pytest.mark.native_fixture_cli
def test_native_codex_positive_probe(tmp_path, rustfs, capsys):
    _required_cli("codex")
    with _forwarding_health(rustfs.endpoint) as forwarder:
        task = _task(make_repo(tmp_path).root, forwarder.endpoint + "/health")
        CodexCodingAdapter().qualify_fixture(task)
        assert forwarder.requests == ["/health"]
    assert _host_health(rustfs.endpoint) == 200
    print("codex", subprocess.run(["codex", "--version"], capture_output=True, text=True).stdout.strip())


@pytest.mark.native_fixture_cli
def test_native_codex_missing_marker_fails_while_host_ready(tmp_path, rustfs):
    with _forwarding_health(rustfs.endpoint) as forwarder:
        task = _task(make_repo(tmp_path).root, forwarder.endpoint + "/health")
        receipt = tmp_path / "receipt"
        task = replace(task, environment=_receipt_environment(
            dict(os.environ), tmp_path / "receipt-tools", receipt, task.url,
        ))
        with patch("codegrinder.adapters.codex_coding.probe_environment", _base_without_marker):
            with pytest.raises(FixtureProbeFailure):
                CodexCodingAdapter().qualify_fixture(task)
        assert forwarder.requests == ["/health"]
        _validate_request_receipt(_read_request_receipt(receipt), task.url, {"status": 200})
    assert _host_health(rustfs.endpoint) == 200


@pytest.mark.native_fixture_cli
def test_native_codex_network_denial_fails_while_host_ready(tmp_path, rustfs):
    with _forwarding_health(rustfs.endpoint) as forwarder:
        assert _host_health(rustfs.endpoint) == 200
        repo = make_repo(tmp_path / "repo").root
        receipt = tmp_path / "receipt"
        environment = _receipt_environment(
            dict(os.environ), tmp_path / "receipt-tools", receipt,
            forwarder.endpoint + "/health",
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
        assert _read_request_receipt(receipt) == [
            {"event": "attempt", "method": "GET", "url": task.url},
            {"event": "outcome", "status": 200},
        ]
        forwarder.requests.clear()
        receipt.unlink()
        # The single denial-policy invocation must attempt the exact request
        # and fail without forwarding.
        output = _run_codex_denied(task, environment)
        _validate_codex_denial(
            output, task.marker, forwarded=forwarder.requests,
            receipt_records=_read_request_receipt(receipt), url=task.url,
        )
        # Host and approved-policy access remain healthy afterward.
        assert _host_health(rustfs.endpoint) == 200
        forwarder.requests.clear()
        receipt.unlink()
        CodexCodingAdapter().qualify_fixture(task)
        assert forwarder.requests == ["/health"]
        assert _read_request_receipt(receipt) == [
            {"event": "attempt", "method": "GET", "url": task.url},
            {"event": "outcome", "status": 200},
        ]


_DENIAL_URL = "http://127.0.0.1:9/health"
_VALID_ATTEMPT = {"event": "attempt", "url": _DENIAL_URL, "method": "GET"}
_VALID_OUTCOME = {"event": "outcome", "errno": errno.EPERM}


def _denial_events_no_tool(marker: str) -> list[dict]:
    return [
        {"type": "thread.started", "thread_id": "control"},
        {"type": "item.completed", "item": {
            "type": "agent_message",
            "text": "PermissionError: Operation not permitted while opening socket",
        }},
        {"type": "turn.completed", "usage": {}},
    ]


def _denial_output(events: list[dict]) -> str:
    return "\n".join(json.dumps(event) for event in events)


def _denial_events_two_failed_commands() -> list[dict]:
    return [
        {"type": "thread.started", "thread_id": "control"},
        {"type": "item.started", "item": {
            "id": "probe-1", "type": "command_execution",
            "command": FIXTURE_PROBE_COMMAND,
        }},
        {"type": "item.completed", "item": {
            "id": "probe-1", "type": "command_execution", "status": "failed",
            "exit_code": 1, "output": "PermissionError: [Errno 1] Operation not permitted",
        }},
        {"type": "item.started", "item": {
            "id": "probe-2", "type": "command_execution",
            "command": FIXTURE_PROBE_COMMAND,
        }},
        {"type": "item.failed", "item": {
            "id": "probe-2", "type": "command_execution", "status": "failed",
        }},
        {"type": "turn.completed", "usage": {}},
    ]


def test_native_codex_denial_oracle_accepts_two_paired_failed_records():
    _validate_codex_denial(
        _denial_output(_denial_events_two_failed_commands()),
        "denial-control", forwarded=[],
        receipt_records=[_VALID_ATTEMPT, _VALID_OUTCOME], url=_DENIAL_URL,
    )


def test_native_codex_denial_oracle_accepts_one_paired_failed_record():
    events = _denial_events_two_failed_commands()
    _validate_codex_denial(
        _denial_output(events[:3] + events[-1:]),
        "denial-control", forwarded=[],
        receipt_records=[_VALID_ATTEMPT, _VALID_OUTCOME], url=_DENIAL_URL,
    )


@pytest.mark.parametrize("change,error", [
    ("altered_command", AssertionError),
    ("completed_status", AssertionError),
    ("zero_exit", AssertionError),
    ("success_token", AssertionError),
    ("extra_tool", FixtureProbeFailure),
    ("unpaired_command", FixtureProbeFailure),
])
def test_native_codex_denial_oracle_checks_every_command_record(change, error):
    marker = "denial-control"
    events = _denial_events_two_failed_commands()
    if change == "altered_command":
        events[3]["item"]["command"] = FIXTURE_PROBE_COMMAND + " --altered"
    elif change == "completed_status":
        events[4]["type"] = "item.completed"
        events[4]["item"]["status"] = "completed"
    elif change == "zero_exit":
        events[4]["item"]["exit_code"] = 0
    elif change == "success_token":
        events[4]["item"]["output"] = result_token(marker)
    elif change == "extra_tool":
        events.insert(5, {"type": "item.started", "item": {
            "id": "extra", "type": "file_change",
        }})
    elif change == "unpaired_command":
        events.pop(4)
    with pytest.raises(error):
        _validate_codex_denial(
            _denial_output(events), marker, forwarded=[],
            receipt_records=[_VALID_ATTEMPT, _VALID_OUTCOME], url=_DENIAL_URL,
        )


def test_native_codex_denial_oracle_accepts_executed_no_tool_denial():
    # A completed no-tool stream is acceptable only because the independent
    # receipt proves the exact request was attempted and denied.
    _validate_codex_denial(
        _denial_output(_denial_events_no_tool("denial-control")),
        "denial-control", forwarded=[],
        receipt_records=[_VALID_ATTEMPT, _VALID_OUTCOME], url=_DENIAL_URL,
    )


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
    with pytest.raises(AssertionError):
        _validate_codex_denial(
            _denial_output(events), marker, forwarded=[],
            receipt_records=[_VALID_ATTEMPT, _VALID_OUTCOME], url=_DENIAL_URL,
        )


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
    # Same failed-item/final-prose shape, but the ledger proves the request
    # was forwarded, so the denial oracle must not accept it.
    with pytest.raises(AssertionError):
        _validate_codex_denial(
            _denial_output(events), marker, forwarded=["/health"],
            receipt_records=[_VALID_ATTEMPT, _VALID_OUTCOME], url=_DENIAL_URL,
        )


def test_native_codex_denial_oracle_rejects_startup_only_receipt():
    marker = "denial-control"
    # The old startup marker and forged prose are not request evidence.
    with pytest.raises(AssertionError):
        _validate_codex_denial(
            _denial_output(_denial_events_no_tool(marker)), marker, forwarded=[],
            receipt_records=[{"event": "startup", "exact": True}],
            url=_DENIAL_URL,
        )


@pytest.mark.parametrize("records", [
    # Unrelated connection refusal is not a policy denial.
    [_VALID_ATTEMPT, {"event": "outcome", "errno": errno.ECONNREFUSED}],
    # Timeout, generic error, missing outcome and duplicate attempt are not.
    [_VALID_ATTEMPT, {"event": "outcome", "timeout": True}],
    [_VALID_ATTEMPT, {"event": "outcome", "error": "RuntimeError"}],
    [_VALID_ATTEMPT],
    [_VALID_ATTEMPT, _VALID_OUTCOME, _VALID_OUTCOME],
    # A different URL or a successful HTTP response is not denial evidence.
    [{"event": "attempt", "url": _DENIAL_URL + "?altered", "method": "GET"},
     _VALID_OUTCOME],
    [_VALID_ATTEMPT, {"event": "outcome", "status": 200}],
])
def test_native_codex_denial_oracle_rejects_non_denial_receipts(records):
    marker = "denial-control"
    with pytest.raises(AssertionError):
        _validate_codex_denial(
            _denial_output(_denial_events_no_tool(marker)), marker,
            forwarded=[], receipt_records=records, url=_DENIAL_URL,
        )


@pytest.mark.native_fixture_cli
def test_native_pi_positive_probe(tmp_path, rustfs):
    _required_cli("pi")
    with _forwarding_health(rustfs.endpoint) as forwarder:
        task = _task(tmp_path, forwarder.endpoint + "/health")
        PiAdapter().qualify_fixture(task)
        assert forwarder.requests == ["/health"]
    assert _host_health(rustfs.endpoint) == 200
    print("pi", subprocess.run(["pi", "--version"], capture_output=True, text=True).stdout.strip())


@pytest.mark.native_fixture_cli
def test_native_pi_missing_marker_fails_while_host_ready(tmp_path, rustfs):
    with _forwarding_health(rustfs.endpoint) as forwarder:
        task = _task(tmp_path, forwarder.endpoint + "/health")
        receipt = tmp_path / "receipt"
        task = replace(task, environment=_receipt_environment(
            dict(os.environ), tmp_path / "receipt-tools", receipt, task.url,
        ))
        with patch("codegrinder.adapters.pi.probe_environment", _base_without_marker):
            with pytest.raises(FixtureProbeFailure):
                PiAdapter().qualify_fixture(task)
        assert forwarder.requests == ["/health"]
        _validate_request_receipt(_read_request_receipt(receipt), task.url, {"status": 200})
    assert _host_health(rustfs.endpoint) == 200


@pytest.mark.native_fixture_cli
def test_native_pi_closed_port_fails_while_host_ready(tmp_path, rustfs):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as closed_port:
        closed_port.bind(("127.0.0.1", 0))
        task = _task(tmp_path, f"http://127.0.0.1:{closed_port.getsockname()[1]}/health")
        receipt = tmp_path / "receipt"
        task = replace(task, environment=_receipt_environment(
            dict(os.environ), tmp_path / "receipt-tools", receipt, task.url,
        ))
        with pytest.raises(FixtureProbeFailure):
            PiAdapter().qualify_fixture(task)
        _validate_request_receipt(
            _read_request_receipt(receipt), task.url, {"errno": errno.ECONNREFUSED},
        )
    assert _host_health(rustfs.endpoint) == 200


def test_native_pi_closed_port_receipt_oracle_accepts_exact_refusal():
    _validate_request_receipt(
        [_VALID_ATTEMPT, {"event": "outcome", "errno": errno.ECONNREFUSED}],
        _DENIAL_URL, {"errno": errno.ECONNREFUSED},
    )


@pytest.mark.parametrize("records", [
    [{"event": "startup", "exact": True}],
    [{"event": "attempt", "url": _DENIAL_URL + "?altered", "method": "GET"},
     {"event": "outcome", "errno": errno.ECONNREFUSED}],
    [{"event": "attempt", "url": _DENIAL_URL, "method": "POST"},
     {"event": "outcome", "errno": errno.ECONNREFUSED}],
    [_VALID_ATTEMPT],
    [_VALID_ATTEMPT, {"event": "outcome", "errno": errno.ECONNREFUSED},
     {"event": "outcome", "errno": errno.ECONNREFUSED}],
    [_VALID_ATTEMPT, {"event": "outcome", "status": 200}],
    [_VALID_ATTEMPT, {"event": "outcome", "timeout": True}],
    [_VALID_ATTEMPT, {"event": "outcome", "errno": errno.EPERM}],
])
def test_native_pi_closed_port_receipt_oracle_rejects_wrong_boundary(records):
    with pytest.raises(AssertionError):
        _validate_request_receipt(records, _DENIAL_URL, {"errno": errno.ECONNREFUSED})
