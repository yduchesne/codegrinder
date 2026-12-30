"""Deterministic controls for native observation, receipts and sanitized sidecars."""
from __future__ import annotations

import ast
import http.server
import json
import os
import shlex
import signal
import socket
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from codegrinder.adapters import native_probe
from codegrinder.adapters import codex_coding as codex_coding_module
from codegrinder.adapters.native_probe import (
    FixtureProbeFailure,
    _observe_probe,
    run_probe_process,
)
from codegrinder.interfaces import (
    FIXTURE_PROBE_COMMAND,
    FIXTURE_PROBE_MARKER_ENV,
    FIXTURE_PROBE_URL_ENV,
)
from fixture_native_observation import (
    NativeCase,
    _evaluate_contract,
    _observed_host_health,
    analyze_native_stream,
    classify_request_receipt,
    new_invocation_id,
    receipt_environment,
)
from test_fixture_native_cli import (
    _host_health,
    _read_request_receipt,
    _validate_request_receipt,
)

ROOT = Path(__file__).resolve().parents[1]
SECRET = "secret-native-observation-sentinel"


def _events():
    collected: list[tuple[str, dict[str, object]]] = []
    return collected, lambda event, fields: collected.append((event, fields))


def _run_child(tmp_path: Path, source: str, *, timeout: int = 10, **kwargs):
    return run_probe_process(
        [sys.executable, "-c", source],
        cwd=tmp_path,
        input_text="",
        environment={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
        timeout_seconds=timeout,
        **kwargs,
    )


def _jsonl(*events: dict) -> str:
    return "".join(json.dumps(event) + "\n" for event in events)


def test_observation_seam_positive_zero_exit_is_unchanged(tmp_path):
    events, observer = _events()
    with _observe_probe(observer):
        output = _run_child(
            tmp_path,
            "import sys; sys.stdout.write('{\"type\":\"ok\"}\\n'); "
            "sys.stderr.write('ignored');",
        )
    assert output == '{"type":"ok"}\n'
    names = [name for name, _ in events]
    assert names.count("spawn_success") == 1
    assert "spawn_failure" not in names
    assert "stdout" in names
    assert names[-1] == "decode_success"
    returned = [fields for name, fields in events if name == "child_returned"]
    assert returned == [{"returncode": 0}]
    quiescent = [fields for name, fields in events if name == "quiescence"]
    assert quiescent == [{"proven": True}]
    chunks = b"".join(
        fields["data"] for name, fields in events
        if name == "stdout" and isinstance(fields.get("data"), bytes)
    )
    assert chunks == output.encode("utf-8")


def test_observation_seam_nonzero_retains_stdout_but_not_in_exception(tmp_path):
    events, observer = _events()
    body = _jsonl(
        {"type": "thread.started", "thread_id": "probe"},
        {"type": "item.started", "item": {
            "id": "probe-1", "type": "command_execution",
            "command": FIXTURE_PROBE_COMMAND,
        }},
        {"type": "item.completed", "item": {
            "id": "probe-1", "type": "command_execution",
            "status": "failed", "exit_code": 7, "output": SECRET,
        }},
        {"type": "turn.completed", "usage": {}},
    )
    script = (
        "import sys\n"
        f"sys.stdout.write({body!r})\n"
        "sys.exit(3)\n"
    )
    with _observe_probe(observer):
        with pytest.raises(FixtureProbeFailure) as excinfo:
            _run_child(tmp_path, script)
    failure = excinfo.value
    assert failure.code == "FIXTURE_QUALIFICATION_FAILED"
    assert failure.reason.name == "NONZERO_EXIT"
    assert failure.quiescent is True
    assert SECRET not in str(failure)
    assert not hasattr(failure, "output")
    names = [name for name, _ in events]
    assert names.count("spawn_success") == 1
    assert "nonzero_exit" in names
    assert names[-1] != "decode_success"
    returned = [fields for name, fields in events if name == "child_returned"]
    assert returned == [{"returncode": 3}]
    raw = b"".join(
        fields["data"] for name, fields in events
        if name == "stdout" and isinstance(fields.get("data"), bytes)
    )
    assert raw == body.encode("utf-8")
    analysis = analyze_native_stream("codex", raw, request_complete=True)
    assert analysis["stream"] == "COMPLETE"
    assert analysis["command"] == "EXACT_CONTROLLED"
    assert analysis["tool_exit"] == 7


def test_observation_seam_spawn_failure_records_no_process(tmp_path):
    events, observer = _events()
    with _observe_probe(observer):
        with pytest.raises(FixtureProbeFailure) as excinfo:
            run_probe_process(
                [str(tmp_path / "missing-binary")],
                cwd=tmp_path,
                input_text="",
                environment={},
                timeout_seconds=5,
            )
    assert excinfo.value.code == "FIXTURE_QUALIFICATION_FAILED"
    assert excinfo.value.quiescent is True
    assert events == [("spawn_failure", {"category": "LAUNCH_FAILED"})]


def test_observation_seam_timeout_overflow_signal_and_nonquiescence(tmp_path, monkeypatch):
    events, observer = _events()
    with _observe_probe(observer):
        with pytest.raises(FixtureProbeFailure) as excinfo:
            _run_child(tmp_path, "import time; time.sleep(5)", timeout=1)
    assert excinfo.value.code == "FIXTURE_TIMEOUT"
    assert excinfo.value.reason.name == "TIMEOUT"
    assert excinfo.value.quiescent is True
    assert any(name == "pump_failure" and fields.get("category") == "TIMEOUT"
               for name, fields in events)
    assert sum(name == "spawn_success" for name, _ in events) == 1

    monkeypatch.setattr(native_probe, "_MAX_STREAM_BYTES", 64)
    events, observer = _events()
    with _observe_probe(observer):
        with pytest.raises(FixtureProbeFailure) as excinfo:
            _run_child(tmp_path, "import os; os.write(1, b'A' * 512)")
    assert excinfo.value.quiescent is True
    assert excinfo.value.reason.name == "OUTPUT_LIMIT"
    assert any(name == "pump_failure" and fields.get("category") == "OVERFLOW"
               for name, fields in events)
    retained = b"".join(
        fields["data"] for name, fields in events
        if name == "stdout" and isinstance(fields.get("data"), bytes)
    )
    assert len(retained) <= 64

    monkeypatch.setattr(native_probe, "_MAX_STREAM_BYTES", 4 * 1024 * 1024)
    events, observer = _events()
    with _observe_probe(observer):
        with pytest.raises(FixtureProbeFailure):
            _run_child(
                tmp_path,
                "import os, signal; os.kill(os.getpid(), signal.SIGTERM)",
            )
    returned = [fields for name, fields in events if name == "child_returned"]
    assert returned and returned[0]["returncode"] == -signal.SIGTERM

    monkeypatch.setattr(
        native_probe, "_prove_group_exited",
        lambda _identity, *, grace=0.0: False,
    )
    events, observer = _events()
    with _observe_probe(observer):
        with pytest.raises(FixtureProbeFailure) as excinfo:
            _run_child(tmp_path, "import sys; sys.exit(0)")
    assert excinfo.value.code == "FIXTURE_WORKLOAD_UNKNOWN"
    assert excinfo.value.quiescent is False
    assert any(name == "quiescence" and fields.get("proven") is False
               for name, fields in events)


def test_observation_seam_decode_failure_and_observer_failure(tmp_path):
    events, observer = _events()
    with _observe_probe(observer):
        with pytest.raises(FixtureProbeFailure) as excinfo:
            _run_child(
                tmp_path,
                "import sys; sys.stdout.buffer.write(b'\\xff\\n')",
            )
    assert excinfo.value.quiescent is True
    assert any(name == "decode_failure" for name, _ in events)
    assert analyze_native_stream("codex", b"\xff\n", request_complete=False) == {
        "stream": "INVALID_UTF8",
        "command": "NOT_INSPECTED",
        "terminal": "NOT_INSPECTED",
        "tool_exit": None,
    }

    def broken(_event, _fields):
        raise RuntimeError(SECRET)

    with _observe_probe(broken):
        assert _run_child(tmp_path, "import sys; sys.stdout.write('ok')") == "ok"
    with _observe_probe(object()):
        assert _run_child(tmp_path, "import sys; sys.stdout.write('ok')") == "ok"
    with pytest.raises(FixtureProbeFailure):
        _run_child(tmp_path, "import sys; sys.stdout.write('bad'); sys.exit(2)")


@pytest.mark.parametrize(("adapter", "body", "request_complete", "expected_command", "expected_terminal"), [
    ("codex", b"{bad\n", False, "NOT_INSPECTED", "NOT_INSPECTED"),
    ("codex", b"[]\n", False, "NOT_INSPECTED", "NOT_INSPECTED"),
    ("codex", b'{"type":"thread.started","thread_id":"x"}\n', False,
     "NO_TOOL_TELEMETRY", "INCOMPLETE"),
    ("codex", b'{"type":"thread.started","thread_id":"x"}\n', True,
     "TOOL_TELEMETRY_UNAVAILABLE", "INCOMPLETE"),
    ("codex", _jsonl(
        {"type": "item.started", "item": {
            "id": "one", "type": "command_execution",
            "command": FIXTURE_PROBE_COMMAND,
        }},
    ).encode(), True, "UNPAIRED_COMMAND", "INCOMPLETE"),
    ("codex", _jsonl(
        {"type": "item.completed", "item": {
            "id": "one", "type": "command_execution",
            "command": FIXTURE_PROBE_COMMAND, "status": "completed",
            "exit_code": 0, "output": "x",
        }},
    ).encode(), True, "UNPAIRED_COMMAND", "INCOMPLETE"),
    ("codex", _jsonl(
        {"type": "item.started", "item": {
            "id": "one", "type": "command_execution",
            "command": FIXTURE_PROBE_COMMAND,
        }},
        {"type": "item.completed", "item": {
            "id": "one", "type": "command_execution",
            "command": FIXTURE_PROBE_COMMAND, "status": "completed",
            "exit_code": 0, "output": "x",
        }},
        {"type": "item.started", "item": {
            "id": "two", "type": "command_execution",
            "command": FIXTURE_PROBE_COMMAND,
        }},
        {"type": "item.completed", "item": {
            "id": "two", "type": "command_execution",
            "command": FIXTURE_PROBE_COMMAND, "status": "completed",
            "exit_code": 0, "output": "x",
        }},
        {"type": "turn.completed", "usage": {}},
    ).encode(), True, "MULTIPLE_COMMANDS", "SUCCESS"),
    ("codex", _jsonl(
        {"type": "item.started", "item": {
            "id": "one", "type": "command_execution",
            "command": FIXTURE_PROBE_COMMAND + " --altered",
        }},
        {"type": "item.completed", "item": {
            "id": "one", "type": "command_execution",
            "command": FIXTURE_PROBE_COMMAND + " --altered",
            "status": "completed", "exit_code": 0, "output": "x",
        }},
        {"type": "turn.completed", "usage": {}},
    ).encode(), True, "COMMAND_MISMATCH", "SUCCESS"),
    ("codex", _jsonl(
        {"type": "item.started", "item": {"id": "one", "type": "file_change"}},
        {"type": "item.completed", "item": {"id": "one", "type": "file_change"}},
        {"type": "turn.completed", "usage": {}},
    ).encode(), True, "UNKNOWN_TOOL_TELEMETRY", "SUCCESS"),
    ("codex", _jsonl(
        {"type": "item.started", "item": {
            "id": "one", "type": "command_execution",
            "command": FIXTURE_PROBE_COMMAND,
        }},
        {"type": "item.completed", "item": {
            "id": "one", "type": "command_execution",
            "command": FIXTURE_PROBE_COMMAND, "status": "completed",
            "exit_code": 0, "output": "x",
        }},
        {"type": "turn.completed", "usage": {}},
    ).encode(), True, "EXACT_CONTROLLED", "SUCCESS"),
    ("pi", _jsonl(
        {"type": "tool_execution_start", "toolCallId": "t1",
         "toolName": "bash", "args": {"command": FIXTURE_PROBE_COMMAND}},
        {"type": "tool_execution_end", "toolCallId": "t1",
         "toolName": "bash", "isError": False, "result": "x"},
        {"type": "agent_settled", "aborted": False},
    ).encode(), True, "EXACT_CONTROLLED", "SUCCESS"),
    ("pi", _jsonl(
        {"type": "tool_execution_start", "toolCallId": "t1",
         "toolName": "bash", "args": {"command": FIXTURE_PROBE_COMMAND + " --x"}},
        {"type": "tool_execution_end", "toolCallId": "t1",
         "toolName": "bash", "isError": False, "result": "x"},
        {"type": "agent_settled", "aborted": False},
    ).encode(), True, "COMMAND_MISMATCH", "SUCCESS"),
    ("pi", _jsonl(
        {"type": "tool_execution_start", "toolCallId": "t1",
         "toolName": "read", "args": {"command": FIXTURE_PROBE_COMMAND}},
        {"type": "agent_settled", "aborted": False},
    ).encode(), True, "UNKNOWN_TOOL_TELEMETRY", "SUCCESS"),
])
def test_native_stream_analysis_closed_categories(
    adapter, body, request_complete, expected_command, expected_terminal,
):
    result = analyze_native_stream(adapter, body, request_complete=request_complete)
    if body in (b"{bad\n", b"[]\n"):
        assert result["stream"] == ("INVALID_JSON" if body == b"{bad\n" else "MALFORMED_EVENT")
        assert result["command"] == "NOT_INSPECTED"
    else:
        assert result["stream"] == "COMPLETE"
        assert result["command"] == expected_command
        assert result["terminal"] == expected_terminal


def test_native_wrappers_delegate_once_and_report_phases(tmp_path):
    case = NativeCase(
        tmp_path, "test_native_codex_positive_probe",
        observation_directory=tmp_path / "obs",
    )
    subcall = case.prepare_subcall("codex", "POSITIVE", "http://127.0.0.1:1/health")
    calls = {"parse": 0, "validate": 0}
    original_parse = codex_coding_module.parse_probe_stream
    original_validate = codex_coding_module.validate_codex_probe

    def counting_parse(output):
        calls["parse"] += 1
        return original_parse(output)

    def counting_validate(events, marker):
        calls["validate"] += 1
        return original_validate(events, marker)

    with patch.object(codex_coding_module, "parse_probe_stream", counting_parse), \
            patch.object(codex_coding_module, "validate_codex_probe", counting_validate):
        with subcall.observe():
            parsed = codex_coding_module.parse_probe_stream('{"type":"x"}\n')
            with pytest.raises(FixtureProbeFailure):
                codex_coding_module.validate_codex_probe(parsed, "marker")
    assert calls == {"parse": 1, "validate": 1}
    assert subcall.phase == "VALIDATE"


class _LocalHealth:
    def __init__(self, status: int = 200):
        self.requests: list[str] = []
        requests = self.requests

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_args):
                return None

            def do_GET(self):  # noqa: N802
                requests.append(self.path)
                body = b"ok"
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def endpoint(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    @property
    def url(self) -> str:
        return self.endpoint + "/health"

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_exc):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


def test_exact_probe_command_forwards_get_then_fails_on_missing_marker(tmp_path):
    with _LocalHealth() as health:
        url = health.url
        invocation_id = new_invocation_id()
        receipt = tmp_path / "receipt" / "missing.jsonl"
        environment = receipt_environment(
            dict(os.environ), tmp_path / "tools-missing", receipt, url, invocation_id,
        )
        environment.pop(FIXTURE_PROBE_MARKER_ENV, None)
        environment[FIXTURE_PROBE_URL_ENV] = url
        completed = subprocess.run(
            shlex.split(FIXTURE_PROBE_COMMAND), cwd=tmp_path, env=environment,
            capture_output=True, text=True, timeout=15, check=False,
        )
        assert completed.returncode != 0
        assert health.requests == ["/health"]
        _validate_request_receipt(
            _read_request_receipt(receipt), url, {"status": 200}, invocation_id,
        )
        facts = classify_request_receipt(receipt, url, invocation_id)
        assert facts == {
            "completeness": "COMPLETE",
            "identity": "MATCH",
            "method": "GET",
            "url_match": "MATCH",
            "http_status": 200,
            "errno": None,
        }

        positive_id = new_invocation_id()
        positive_receipt = tmp_path / "receipt" / "positive.jsonl"
        positive = receipt_environment(
            dict(os.environ), tmp_path / "tools-positive",
            positive_receipt, url, positive_id,
        )
        positive[FIXTURE_PROBE_MARKER_ENV] = "native-positive-control"
        positive[FIXTURE_PROBE_URL_ENV] = url
        completed_ok = subprocess.run(
            shlex.split(FIXTURE_PROBE_COMMAND), cwd=tmp_path, env=positive,
            capture_output=True, text=True, timeout=15, check=False,
        )
        assert completed_ok.returncode == 0
        assert "RESULT:native-positive-control:200" in completed_ok.stdout
        _validate_request_receipt(
            _read_request_receipt(positive_receipt), url, {"status": 200}, positive_id,
        )


def test_cross_subcall_receipts_and_incomplete_observations_never_borrow(tmp_path):
    url = "http://127.0.0.1:9/health"
    first_id = new_invocation_id()
    second_id = new_invocation_id()
    first_receipt = tmp_path / "first.jsonl"
    second_receipt = tmp_path / "second.jsonl"
    for receipt, invocation_id in (
        (first_receipt, first_id), (second_receipt, second_id),
    ):
        receipt.write_text(
            json.dumps({
                "event": "attempt", "id": invocation_id, "url": url, "method": "GET",
            }, sort_keys=True) + "\n" + json.dumps({
                "event": "outcome", "id": invocation_id, "status": 200,
            }, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    records_first = _read_request_receipt(first_receipt)
    _validate_request_receipt(records_first, url, {"status": 200}, first_id)
    with pytest.raises(AssertionError):
        _validate_request_receipt(records_first, url, {"status": 200}, second_id)
    stale = classify_request_receipt(first_receipt, url, second_id)
    assert stale["completeness"] == "COMPLETE"
    assert stale["identity"] == "MISMATCH"
    # Duplicate/partial/malformed records are rejected by the strict oracle.
    broken = tmp_path / "broken.jsonl"
    broken.write_text(json.dumps(records_first[0]) + "\n", encoding="utf-8")
    with pytest.raises(AssertionError):
        _validate_request_receipt(_read_request_receipt(broken), url, {"status": 200}, first_id)
    broken.write_text(
        "\n".join(json.dumps(item) for item in (records_first[0], records_first[1], records_first[1])) + "\n",
        encoding="utf-8",
    )
    with pytest.raises(AssertionError):
        _validate_request_receipt(_read_request_receipt(broken), url, {"status": 200}, first_id)
    broken.write_text("{not-json\n", encoding="utf-8")
    with pytest.raises((AssertionError, ValueError, json.JSONDecodeError)):
        _validate_request_receipt(_read_request_receipt(broken), url, {"status": 200}, first_id)
    assert classify_request_receipt(broken, url, first_id)["completeness"] == "MALFORMED"


def test_missing_marker_empty_ledger_contract_is_unknown_not_satisfied(tmp_path):
    observation_dir = tmp_path / "observations"
    observation_dir.mkdir(mode=0o700)
    with NativeCase(
        tmp_path, "test_native_codex_missing_marker_fails_while_host_ready",
        observation_directory=observation_dir,
    ) as case:
        subcall = case.prepare_subcall(
            "codex", "MISSING_MARKER", "http://127.0.0.1:9/health",
        )
        subcall.record_environment({
            FIXTURE_PROBE_URL_ENV: subcall.expected_url,
        }, subcall.expected_url)
        failure = FixtureProbeFailure(quiescent=True)
        with subcall.observe(install_adapter=False):
            subcall.record_failure(failure)
        assert subcall.failure_code == "FIXTURE_QUALIFICATION_FAILED"
    payload = json.loads(
        (observation_dir / "test_native_codex_missing_marker_fails_while_host_ready.json").read_text()
    )
    assert payload["contract"] == "UNKNOWN"
    assert payload["subcalls"][0]["request"]["completeness"] == "ABSENT"
    assert payload["subcalls"][0]["forwarder"]["health_requests"] == 0
    assert _evaluate_contract(
        "test_native_codex_missing_marker_fails_while_host_ready",
        payload["subcalls"],
    ) == "UNKNOWN"


def test_failure_retention_privacy_and_not_checked_host(tmp_path):
    observation_dir = tmp_path / "observations"
    observation_dir.mkdir(mode=0o700)

    class _EmptyForwarder:
        requests: list[str] = []

        def snapshot(self):
            return {"health_requests": 0, "unexpected": False}

    secret_url = f"http://127.0.0.1:1/health?token={SECRET}"
    child_stream = _jsonl(
        {"type": "thread.started", "thread_id": "probe"},
        {"type": "item.completed", "item": {
            "type": "agent_message", "text": SECRET,
        }},
    )
    script = (
        "import sys\n"
        f"sys.stdout.write({child_stream!r})\n"
        "sys.stderr.write('" + SECRET + "')\n"
        "sys.exit(5)\n"
    )
    with pytest.raises(AssertionError, match="ledger assertion"):
        with NativeCase(
            tmp_path, "test_native_codex_missing_marker_fails_while_host_ready",
            forwarder=_EmptyForwarder(), observation_directory=observation_dir,
        ) as case:
            subcall = case.prepare_subcall("codex", "MISSING_MARKER", secret_url)
            environment = receipt_environment(
                dict(os.environ), subcall.receipt_tools, subcall.receipt_path,
                secret_url, subcall.invocation_id,
            )
            environment["SECRET_ENV"] = SECRET
            environment[FIXTURE_PROBE_URL_ENV] = secret_url
            subcall.record_environment(environment, secret_url)
            with subcall.observe(install_adapter=False):
                with pytest.raises(FixtureProbeFailure) as excinfo:
                    _run_child(tmp_path, script)
                subcall.record_failure(excinfo.value)
            assert False, "ledger assertion " + SECRET
    sidecar = observation_dir / "test_native_codex_missing_marker_fails_while_host_ready.json"
    payload = json.loads(sidecar.read_text(encoding="utf-8"))
    subcall = payload["subcalls"][0]
    assert subcall["launch"] == "LAUNCHED"
    assert subcall["process_exit"] == 5
    assert subcall["stream"] == "COMPLETE"
    assert subcall["failure_code"] == "FIXTURE_QUALIFICATION_FAILED"
    assert subcall["request"]["completeness"] == "ABSENT"
    assert subcall["forwarder"] == {"health_requests": 0, "unexpected": False}
    assert subcall["host_health"] == {"state": "NOT_CHECKED", "status": None}
    assert payload["contract"] == "UNKNOWN"
    persisted = sidecar.read_text(encoding="utf-8")
    assert SECRET not in persisted
    assert str(tmp_path) not in persisted
    for transient in (subcall, payload):
        assert SECRET not in json.dumps(transient, sort_keys=True)

    # Prose alone is never converted into command/denial evidence.
    prose = analyze_native_stream(
        "codex", f"PermissionError: {SECRET}".encode(), request_complete=False,
    )
    assert prose["stream"] == "INVALID_JSON"
    assert prose["command"] == "NOT_INSPECTED"
    assert prose["terminal"] == "NOT_INSPECTED"


def test_sidecar_diagnostic_unavailable_when_no_evidence(tmp_path):
    observation_dir = tmp_path / "observations"
    observation_dir.mkdir(mode=0o700)
    with NativeCase(
        tmp_path, "test_native_pi_positive_probe",
        observation_directory=observation_dir,
    ) as case:
        case.mark_diagnostic_unavailable()
    payload = json.loads(
        (observation_dir / "test_native_pi_positive_probe.json").read_text(encoding="utf-8")
    )
    assert payload == {
        "version": 1,
        "case_id": "test_native_pi_positive_probe",
        "status": "DIAGNOSTIC_UNAVAILABLE",
        "contract": "UNKNOWN",
        "subcalls": [],
    }


def test_pi_stream_analysis_edge_cases_are_closed_and_never_infer_from_prose():
    no_tool = analyze_native_stream(
        "pi", b'{"type":"agent_settled","aborted":false}\n',
        request_complete=True,
    )
    assert no_tool["command"] == "TOOL_TELEMETRY_UNAVAILABLE"
    assert no_tool["terminal"] == "SUCCESS"
    unpaired = analyze_native_stream(
        "pi",
        _jsonl(
            {"type": "tool_execution_start", "toolCallId": "t1",
             "toolName": "bash", "args": {"command": FIXTURE_PROBE_COMMAND}},
        ).encode(),
        request_complete=True,
    )
    assert unpaired["command"] == "UNPAIRED_COMMAND"
    multiple = analyze_native_stream(
        "pi",
        _jsonl(
            {"type": "tool_execution_start", "toolCallId": "t1",
             "toolName": "bash", "args": {"command": FIXTURE_PROBE_COMMAND}},
            {"type": "tool_execution_end", "toolCallId": "t1",
             "toolName": "bash", "isError": False, "result": "x"},
            {"type": "tool_execution_start", "toolCallId": "t2",
             "toolName": "bash", "args": {"command": FIXTURE_PROBE_COMMAND}},
            {"type": "tool_execution_end", "toolCallId": "t2",
             "toolName": "bash", "isError": False, "result": "x"},
            {"type": "agent_settled", "aborted": False},
        ).encode(),
        request_complete=True,
    )
    assert multiple["command"] == "MULTIPLE_COMMANDS"
    subagent = analyze_native_stream(
        "pi",
        _jsonl(
            {"type": "tool_execution_start", "parentToolCallId": "root",
             "toolCallId": "t1", "toolName": "bash",
             "args": {"command": FIXTURE_PROBE_COMMAND}},
            {"type": "agent_settled", "aborted": False},
        ).encode(),
        request_complete=True,
    )
    assert subagent["command"] == "UNKNOWN_TOOL_TELEMETRY"
    aborted = analyze_native_stream(
        "pi", b'{"type":"agent_settled","aborted":true}\n',
        request_complete=False,
    )
    assert aborted["terminal"] == "FAILURE"



def test_observation_context_resets_after_failure_and_marks_sidecar_unavailable(tmp_path):
    events, observer = _events()
    with pytest.raises(RuntimeError):
        with _observe_probe(observer):
            raise RuntimeError("boom")
    with _observe_probe(None):
        assert _run_child(tmp_path, "import sys; sys.stdout.write('ok')") == "ok"
    assert events == []

    observation_dir = tmp_path / "observations"
    observation_dir.mkdir(mode=0o700)
    case = NativeCase(
        tmp_path, "test_native_pi_positive_probe",
        observation_directory=observation_dir,
    )
    with case:
        subcall = case.prepare_subcall("pi", "POSITIVE", "http://127.0.0.1:1/health")
        subcall._apply_probe = lambda *_args: (_ for _ in ()).throw(RuntimeError("fail"))
        with pytest.raises(RuntimeError):
            subcall._on_probe("spawn_success", {})
    payload = json.loads(
        (observation_dir / "test_native_pi_positive_probe.json").read_text()
    )
    assert payload["status"] == "DIAGNOSTIC_UNAVAILABLE"
    assert payload["subcalls"] == []


def _write_observed_receipt(subcall, outcome):
    subcall.receipt_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    subcall.receipt_path.parent.chmod(0o700)
    records = [
        {
            "event": "attempt", "id": subcall.invocation_id,
            "url": subcall.expected_url, "method": "GET",
        },
        {
            "event": "outcome", "id": subcall.invocation_id, **outcome,
        },
    ]
    subcall.receipt_path.write_text(
        "\n".join(json.dumps(item, sort_keys=True) for item in records) + "\n",
        encoding="utf-8",
    )
    subcall.receipt_path.chmod(0o600)


def test_pi_sibling_missing_marker_and_closed_port_contract_controls(tmp_path):
    class _Forwarder:
        def __init__(self, snapshot):
            self._snapshot = snapshot

        def snapshot(self):
            return dict(self._snapshot)

    missing_dir = tmp_path / "missing-obs"
    missing_dir.mkdir(mode=0o700)
    url = "http://127.0.0.1:9/health"
    with NativeCase(
        tmp_path / "missing", "test_native_pi_missing_marker_fails_while_host_ready",
        forwarder=_Forwarder({"health_requests": 1, "unexpected": False}),
        observation_directory=missing_dir,
    ) as case:
        subcall = case.prepare_subcall("pi", "MISSING_MARKER", url)
        subcall.record_environment({"CODEGRINDER_FIXTURE_PROBE_URL": url}, url)
        _write_observed_receipt(subcall, {"status": 200})
        with subcall.observe(install_adapter=False):
            subcall.record_failure(FixtureProbeFailure(quiescent=True))
        case.record_host_health(200)
    missing = json.loads(
        (missing_dir / "test_native_pi_missing_marker_fails_while_host_ready.json")
        .read_text(encoding="utf-8")
    )
    assert missing["contract"] == "SATISFIED"

    closed_dir = tmp_path / "closed-obs"
    closed_dir.mkdir(mode=0o700)
    with NativeCase(
        tmp_path / "closed", "test_native_pi_closed_port_fails_while_host_ready",
        forwarder=_Forwarder({"health_requests": 0, "unexpected": False}),
        observation_directory=closed_dir,
    ) as case:
        subcall = case.prepare_subcall("pi", "CLOSED_PORT", url)
        subcall.record_environment({
            "CODEGRINDER_FIXTURE_PROBE_MARKER": "present",
            "CODEGRINDER_FIXTURE_PROBE_URL": url,
        }, url)
        _write_observed_receipt(subcall, {"errno": 111})
        with subcall.observe(install_adapter=False):
            subcall.record_failure(FixtureProbeFailure(quiescent=True))
        case.record_host_health(200)
    closed = json.loads(
        (closed_dir / "test_native_pi_closed_port_fails_while_host_ready.json")
        .read_text(encoding="utf-8")
    )
    assert closed["contract"] == "SATISFIED"


def _actual_observed_host_health_calls():
    source_path = ROOT / "tests" / "test_fixture_native_cli.py"
    source = source_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(source_path))
    imported = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.ImportFrom)
            and node.module == "fixture_native_observation"
        ):
            for alias in node.names:
                if (alias.asname or alias.name) == "_observed_host_health":
                    imported.append(node)
    assert len(imported) == 1
    shadowed = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if node.name == "_observed_host_health":
                shadowed.append(node)
        elif isinstance(node, ast.arg) and node.arg == "_observed_host_health":
            shadowed.append(node)
        elif (
            isinstance(node, ast.Name)
            and isinstance(node.ctx, ast.Store)
            and node.id == "_observed_host_health"
        ):
            shadowed.append(node)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                if (
                    (alias.asname or alias.name) == "_observed_host_health"
                    and node is not imported[0]
                ):
                    shadowed.append(node)
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            if "_observed_host_health" in node.names:
                shadowed.append(node)
    assert shadowed == []
    calls = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "_observed_host_health"
    ]
    assert len(calls) == 7
    loads = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Name)
        and isinstance(node.ctx, ast.Load)
        and node.id == "_observed_host_health"
    ]
    assert len(loads) == 7
    assert {id(node) for node in loads} == {id(call.func) for call in calls}
    parents = {
        child: parent
        for parent in ast.walk(tree)
        for child in ast.iter_child_nodes(parent)
    }
    for call in calls:
        assert len(call.args) == 2 and not call.keywords
        assert not any(isinstance(arg, ast.Starred) for arg in call.args)
        compare = parents.get(call)
        assert isinstance(compare, ast.Compare)
        assert compare.left is call
        assert len(compare.ops) == 1 and isinstance(compare.ops[0], ast.Eq)
        assert len(compare.comparators) == 1
        comparator = compare.comparators[0]
        assert isinstance(comparator, ast.Constant) and comparator.value == 200
        assertion = parents.get(compare)
        assert isinstance(assertion, ast.Assert) and assertion.test is compare
    calls.sort(key=lambda node: (node.lineno, node.col_offset))
    return source_path, calls


def test_actual_observed_host_health_callers_supply_zero_argument_checker(tmp_path):
    source_path, calls = _actual_observed_host_health_calls()
    endpoint = "http://127.0.0.1:9"
    statuses = [200, 503, 201, 202, 203, 204, 205]
    observed_endpoints = []

    def counting_host_health(endpoint_value):
        observed_endpoints.append(endpoint_value)
        return statuses[len(observed_endpoints) - 1]

    case = NativeCase(tmp_path, "test_native_codex_positive_probe")
    namespace = {
        "_observed_host_health": _observed_host_health,
        "_host_health": counting_host_health,
        "case": case,
        "rustfs": SimpleNamespace(endpoint=endpoint),
    }
    returned = []
    for call in calls:
        before = len(observed_endpoints)
        expression = ast.Expression(body=call)
        ast.fix_missing_locations(expression)
        returned.append(eval(
            compile(expression, str(source_path), "eval"), namespace,
        ))
        assert len(observed_endpoints) == before + 1
    assert observed_endpoints == [endpoint] * 7
    assert returned == statuses
    assert case.pending_host == ("CHECKED", statuses[-1])
    assert case.subcalls == []

    # The helper's non-callable guard remains intact and records nothing.
    with pytest.raises(TypeError):
        _observed_host_health(case, endpoint)
    assert case.pending_host == ("CHECKED", statuses[-1])


def test_observed_host_health_real_http_boundary(tmp_path):
    with _LocalHealth(status=200) as health:
        case = NativeCase(tmp_path / "ok", "test_native_codex_positive_probe")
        assert _observed_host_health(
            case, lambda: _host_health(health.endpoint),
        ) == 200
        assert health.requests == ["/health"]
        assert case.pending_host == ("CHECKED", 200)
    with _LocalHealth(status=503) as health:
        case = NativeCase(tmp_path / "503", "test_native_codex_positive_probe")
        with pytest.raises(AssertionError):
            assert _observed_host_health(
                case, lambda: _host_health(health.endpoint),
            ) == 200
        assert health.requests == ["/health"]
        assert case.pending_host == ("CHECKED", 503)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as unserved:
        unserved.bind(("127.0.0.1", 0))
        endpoint = f"http://127.0.0.1:{unserved.getsockname()[1]}"
        case = NativeCase(tmp_path / "error", "test_native_codex_positive_probe")
        with pytest.raises(OSError):
            _observed_host_health(case, lambda: _host_health(endpoint))
        assert case.pending_host == ("ERROR", None)


def _positive_contract_subcall(host_health):
    return {
        "subcall": 1,
        "adapter": "codex",
        "kind": "POSITIVE",
        "marker": "PRESENT",
        "url_match": "MATCH",
        "launch": "LAUNCHED",
        "phase": "QUALIFIED",
        "stream": "COMPLETE",
        "command": "EXACT_CONTROLLED",
        "terminal": "SUCCESS",
        "quiescence": "PROVEN",
        "process_exit": 0,
        "tool_exit": 0,
        "failure_code": None,
        "request": {
            "completeness": "COMPLETE",
            "identity": "MATCH",
            "method": "GET",
            "url_match": "MATCH",
            "http_status": 200,
            "errno": None,
        },
        "forwarder": {"health_requests": 1, "unexpected": False},
        "host_health": host_health,
    }


def test_observed_host_health_subcall_association_and_contract(tmp_path):
    url = "http://127.0.0.1:9/health"
    invocations = []

    def counting_checker(status):
        def check():
            invocations.append(status)
            return status
        return check

    case = NativeCase(
        tmp_path / "association",
        "test_native_codex_network_denial_fails_while_host_ready",
    )
    with case:
        assert _observed_host_health(case, counting_checker(200)) == 200
        assert invocations == [200]
        first = case.prepare_subcall("codex", "NETWORK_APPROVED", url)
        first.finish()
        assert first.host_health == {"state": "CHECKED", "status": 200}
        assert case.pending_host is None
        denied = case.prepare_subcall("codex", "NETWORK_DENIED", url)
        denied.finish()
        assert denied.host_health == {"state": "NOT_CHECKED", "status": None}
        assert _observed_host_health(case, counting_checker(200)) == 200
        assert invocations == [200, 200]
        assert denied.host_health == {"state": "CHECKED", "status": 200}
        second = case.prepare_subcall("codex", "NETWORK_APPROVED", url)
        second.finish()
        assert second.host_health == {"state": "NOT_CHECKED", "status": None}
        assert len(case.subcalls) == 3

    non_200 = NativeCase(
        tmp_path / "non-200", "test_native_codex_positive_probe",
    )
    with non_200:
        assert _observed_host_health(non_200, counting_checker(503)) == 503
        subcall = non_200.prepare_subcall("codex", "POSITIVE", url)
        subcall.finish()
        assert subcall.host_health == {"state": "CHECKED", "status": 503}
        assert len(non_200.subcalls) == 1

    baseline = _positive_contract_subcall({"state": "CHECKED", "status": 200})
    assert _evaluate_contract(
        "test_native_codex_positive_probe", [baseline],
    ) == "SATISFIED"
    for host_health in (
        {"state": "CHECKED", "status": 503},
        {"state": "ERROR", "status": None},
        {"state": "NOT_CHECKED", "status": None},
    ):
        rejected = _positive_contract_subcall(host_health)
        assert _evaluate_contract(
            "test_native_codex_positive_probe", [rejected],
        ) != "SATISFIED"


def test_observed_host_health_error_before_and_after_subcall_creation(tmp_path):
    url = "http://127.0.0.1:9/health"

    def failing():
        raise RuntimeError(SECRET)

    early_dir = tmp_path / "early"
    early_dir.mkdir(mode=0o700)
    early_id = "test_native_codex_network_denial_fails_while_host_ready"
    with pytest.raises(RuntimeError):
        with NativeCase(
            tmp_path / "early-case", early_id,
            observation_directory=early_dir,
        ) as case:
            _observed_host_health(case, failing)
    assert case.subcalls == []
    assert case.pending_host == ("ERROR", None)
    early_text = (early_dir / f"{early_id}.json").read_text(encoding="utf-8")
    assert json.loads(early_text) == {
        "version": 1,
        "case_id": early_id,
        "status": "DIAGNOSTIC_UNAVAILABLE",
        "contract": "UNKNOWN",
        "subcalls": [],
    }
    assert SECRET not in early_text
    assert _evaluate_contract(early_id, []) == "UNKNOWN"

    after_dir = tmp_path / "after"
    after_dir.mkdir(mode=0o700)
    after_id = "test_native_codex_positive_probe"
    with pytest.raises(RuntimeError):
        with NativeCase(
            tmp_path / "after-case", after_id,
            observation_directory=after_dir,
        ) as case:
            subcall = case.prepare_subcall("codex", "POSITIVE", url)
            _observed_host_health(case, failing)
    assert subcall.host_health == {"state": "ERROR", "status": None}
    assert subcall.launch == "UNKNOWN"
    assert len(case.subcalls) == 1
    after_text = (after_dir / f"{after_id}.json").read_text(encoding="utf-8")
    payload = json.loads(after_text)
    assert payload["status"] == "AVAILABLE"
    assert payload["contract"] == "VIOLATED"
    assert payload["subcalls"][0]["launch"] == "UNKNOWN"
    assert payload["subcalls"][0]["host_health"] == {
        "state": "ERROR", "status": None,
    }
    assert SECRET not in after_text
