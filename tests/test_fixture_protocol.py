"""FIXTURE-03-B bounded HTTP/S3 protocol conformance tests.

The loopback server independently verifies SigV4 and records request facts.
These tests exercise the real worker subprocess, but they do not claim real
RustFS or network-boundary qualification.
"""
from __future__ import annotations

import codecs
import time

import pytest

from codegrinder import fixture_probes
from codegrinder.fixture_probes import (
    FixtureProbeError,
    parse_endpoint,
    probe_health,
    probe_s3_head_absent,
    probe_s3_list,
)
from fixture_server_support import ProtocolServer, ProtocolState, make_self_signed

SECRET = "fixture-" + "sentinel-" + "protocol"
ACCESS = "AKIDEXAMPLE"
REGION = "us-east-1"
NAMESPACE = "cg-" + "a" * 32


def deadline(seconds: float = 5.0) -> float:
    return time.monotonic() + seconds


def signed_state(**overrides) -> ProtocolState:
    return ProtocolState(
        access_key=ACCESS, secret_key=SECRET, region=REGION, **overrides
    )


def list_document_text(
    *,
    dtd: bool = False,
    entity: bool = False,
    comment_marker: bool = False,
) -> str:
    """Return a well-formed ListBuckets document with optional DTD controls."""
    doctype = ""
    if dtd:
        if entity:
            doctype = (
                '<!DOCTYPE ListAllMyBucketsResult ['
                '<!ENTITY harmless "fixture">]>'
            )
        else:
            doctype = "<!DOCTYPE ListAllMyBucketsResult>"
    owner = "&harmless;" if entity else "fixture"
    comment = (
        "<!-- literal <!DOCTYPE and <!ENTITY markers are inert -->"
        if comment_marker
        else ""
    )
    return (
        doctype
        + '<ListAllMyBucketsResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
        + comment
        + f"<Owner><ID>{owner}</ID></Owner>"
        + "<Buckets><Bucket><Name>one</Name></Bucket></Buckets>"
        + "</ListAllMyBucketsResult>"
    )


def encoded_document(text: str, encoding: str) -> bytes:
    if encoding == "utf-16":
        return text.encode("utf-16")
    if encoding == "utf-16-le":
        return codecs.BOM_UTF16_LE + text.encode("utf-16-le")
    if encoding == "utf-16-be":
        return codecs.BOM_UTF16_BE + text.encode("utf-16-be")
    return text.encode("utf-8")


def assert_no_administration(server: ProtocolServer) -> None:
    assert {record["method"] for record in server.state.records} <= {"GET", "HEAD"}


@pytest.mark.parametrize(
    "value",
    [
        None,
        "",
        "ftp://127.0.0.1:9000",
        "HTTP://127.0.0.1:9000",
        "http://127.0.0.1",
        "http://127.0.0.1:0",
        "http://127.0.0.1:70000",
        "http://user@127.0.0.1:9000",
        "http://127.0.0.1:9000/path",
        "http://127.0.0.1:9000/?query=1",
        "http://127.0.0.1:9000/#fragment",
        "http://127.0.0.1:9000?query=1",
        "http://127.0.0.1:9000#fragment",
        "http://127.0.0.1:9000?",
        "http://127.0.0.1:9000#",
        "http://127.0.0.1:9000/?",
        "http://127.0.0.1:9000/#",
        "http://127.0.0.1:9000\\bad",
        "http://127.0.0.1:not-a-port",
        "http://bad_host:9000",
        "http://127.0.0.1:9000\n",
    ],
)
def test_p4_invalid_endpoints_are_refused(value):
    with pytest.raises(FixtureProbeError):
        parse_endpoint(value)


def test_p4_valid_endpoint_is_not_rewritten():
    parsed = parse_endpoint("https://127.0.0.1:9443")
    assert (parsed.scheme, parsed.host, parsed.port, parsed.host_header) == (
        "https", "127.0.0.1", 9443, "127.0.0.1:9443"
    )
    ipv6 = parse_endpoint("http://[::1]:9000/")
    assert (ipv6.host, ipv6.port, ipv6.host_header) == ("::1", 9000, "[::1]:9000")
    assert parse_endpoint("http://127.0.0.1:9000/").host_header == "127.0.0.1:9000"


@pytest.mark.parametrize("suffix", ["?", "#", "?query=1", "#fragment"])
def test_f3_parent_probes_refuse_suffixes_before_launch(monkeypatch, suffix):
    launches: list[object] = []

    def no_popen(*args, **kwargs):
        launches.append((args, kwargs))
        raise AssertionError("an invalid endpoint must not launch a worker")

    monkeypatch.setattr(fixture_probes.subprocess, "Popen", no_popen)
    with ProtocolServer(signed_state()) as server:
        for base in (server.endpoint, server.endpoint + "/"):
            endpoint = base + suffix
            with pytest.raises(FixtureProbeError):
                probe_health(endpoint, "/health", deadline=deadline())
            with pytest.raises(FixtureProbeError):
                probe_s3_list(endpoint, REGION, ACCESS, SECRET, deadline=deadline())
            with pytest.raises(FixtureProbeError):
                probe_s3_head_absent(
                    endpoint, REGION, ACCESS, SECRET, NAMESPACE, deadline=deadline()
                )
        assert server.state.records == []
    assert launches == []


def test_p1_health_accepts_only_2xx_and_sends_one_unauthenticated_get():
    with ProtocolServer(signed_state(health_status=204, health_body=b"")) as server:
        probe_health(server.endpoint, "/health", deadline=deadline())
        assert server.paths() == ["/health"]
        assert server.state.records[0]["signed"] is False
    with ProtocolServer(signed_state(health_status=500)) as server:
        with pytest.raises(FixtureProbeError):
            probe_health(server.endpoint, "/health", deadline=deadline())
        assert server.paths() == ["/health"]


def test_p4_health_redirect_is_not_followed():
    with ProtocolServer(signed_state(health_status=302)) as server:
        with pytest.raises(FixtureProbeError):
            probe_health(server.endpoint, "/health", deadline=deadline())
        assert server.paths() == ["/health"]


def test_p4_health_rejects_oversized_headers_body_and_truncation():
    with ProtocolServer(signed_state(health_body=b"x" * (64 * 1024 + 1))) as server:
        with pytest.raises(FixtureProbeError):
            probe_health(server.endpoint, "/health", deadline=deadline())
    with ProtocolServer(signed_state(health_body=b"short")) as server:
        # A declared length longer than the emitted body is truncation.
        def truncated_respond(self, status, body=b"", *, content_length=None, location=None, head=False):
            self.send_response(status)
            self.send_header("Content-Length", "100")
            self.end_headers()
            if body and not head:
                self.wfile.write(body)

        handler = server.httpd.RequestHandlerClass
        old = handler._respond
        handler._respond = truncated_respond
        try:
            with pytest.raises(FixtureProbeError):
                probe_health(server.endpoint, "/health", deadline=deadline())
        finally:
            handler._respond = old


def test_p4_expired_deadline_and_slow_response_are_bounded():
    with ProtocolServer(signed_state()) as server:
        before = len(server.state.records)
        with pytest.raises(FixtureProbeError, match="FIXTURE_TIMEOUT"):
            probe_health(server.endpoint, "/health", deadline=time.monotonic() - 1)
        assert len(server.state.records) == before
    with ProtocolServer(signed_state(health_delay=1.0)) as server:
        started = time.monotonic()
        with pytest.raises(FixtureProbeError, match="FIXTURE_TIMEOUT"):
            probe_health(server.endpoint, "/health", deadline=deadline(0.2))
        assert time.monotonic() - started < 0.9
        assert server.paths() == ["/health"]


def test_p4_bad_tls_certificate_is_refused(tmp_path):
    certificate, key = make_self_signed(tmp_path)
    with ProtocolServer(signed_state(), certfile=certificate, keyfile=key) as server:
        with pytest.raises(FixtureProbeError):
            probe_health(server.endpoint, "/health", deadline=deadline())


def test_p2_signed_list_buckets_succeeds_after_health(monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    with ProtocolServer(signed_state(buckets=("existing",))) as server:
        probe_health(server.endpoint, "/health", deadline=deadline())
        probe_s3_list(
            server.endpoint, REGION, ACCESS, SECRET,
            forbidden=NAMESPACE, deadline=deadline(),
        )
        assert server.paths() == ["/health", "/"]
        list_record = server.state.records[-1]
        assert list_record["signed"] is True
        assert list_record["signature_valid"] is True
        assert list_record["access_key"] == ACCESS
        assert_no_administration(server)


def test_p3_health_success_with_wrong_s3_credentials_fails():
    with ProtocolServer(signed_state()) as server:
        probe_health(server.endpoint, "/health", deadline=deadline())
        with pytest.raises(FixtureProbeError):
            probe_s3_list(
                server.endpoint, REGION, ACCESS, "wrong-secret",
                deadline=deadline(),
            )
        assert server.paths() == ["/health", "/"]
        assert server.state.records[-1]["signed"] is True
        assert server.state.records[-1]["signature_valid"] is False


def test_p2_signature_oracle_detects_an_unsigned_accepting_server():
    with ProtocolServer(signed_state(require_valid_signature=False)) as server:
        # A server that ignores authentication cannot hide a broken client:
        # the recorded signature still fails the independent positive oracle.
        probe_s3_list(
            server.endpoint, REGION, ACCESS, "wrong-secret", deadline=deadline()
        )
        assert server.state.records[-1]["signed"] is True
        assert server.state.records[-1]["signature_valid"] is False


@pytest.mark.parametrize(
    "body",
    [
        b"not xml",
        b"<ListBucketResult/>",
        b"<ListAllMyBucketsResult><Owner/></ListAllMyBucketsResult>",
        b"<ListAllMyBucketsResult><Buckets><Bucket></Bucket></Buckets></ListAllMyBucketsResult>",
        b"<ListAllMyBucketsResult><Buckets></Buckets><IsTruncated>true</IsTruncated></ListAllMyBucketsResult>",
        b"<ListAllMyBucketsResult><Buckets/><NextContinuationToken>x</NextContinuationToken></ListAllMyBucketsResult>",
        b"<!DOCTYPE x [<!ENTITY y 'z'>]><ListAllMyBucketsResult><Buckets/></ListAllMyBucketsResult>",
        b"<ListAllMyBucketsResult><Buckets>",
    ],
)
def test_p4_malformed_unrelated_or_paginated_list_xml_is_refused(body):
    with ProtocolServer(signed_state(list_body=body)) as server:
        with pytest.raises(FixtureProbeError):
            probe_s3_list(
                server.endpoint, REGION, ACCESS, SECRET, deadline=deadline()
            )
        assert server.paths() == ["/"]


def test_f1_encoded_dtd_signed_list_response_is_refused_at_parser_stage():
    body = encoded_document(
        list_document_text(dtd=True, entity=True), "utf-16"
    )
    with ProtocolServer(signed_state(list_body=body)) as server:
        with pytest.raises(FixtureProbeError):
            probe_s3_list(
                server.endpoint, REGION, ACCESS, SECRET, deadline=deadline()
            )
        assert server.paths() == ["/"]
        record = server.state.records[-1]
        assert record["signed"] is True
        assert record["signature_valid"] is True
        assert record["access_key"] == ACCESS


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16", "utf-16-le", "utf-16-be"])
def test_p4_dtd_free_encoded_list_responses_are_accepted(encoding):
    body = encoded_document(list_document_text(), encoding)
    with ProtocolServer(signed_state(list_body=body)) as server:
        probe_s3_list(
            server.endpoint, REGION, ACCESS, SECRET, deadline=deadline()
        )
        assert server.paths() == ["/"]
        record = server.state.records[-1]
        assert record["signed"] is True
        assert record["signature_valid"] is True
        assert record["access_key"] == ACCESS


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16-le", "utf-16-be"])
@pytest.mark.parametrize("entity", [False, True])
def test_p4_encoded_dtd_list_responses_are_refused(encoding, entity):
    body = encoded_document(
        list_document_text(dtd=True, entity=entity), encoding
    )
    with ProtocolServer(signed_state(list_body=body)) as server:
        with pytest.raises(FixtureProbeError):
            probe_s3_list(
                server.endpoint, REGION, ACCESS, SECRET, deadline=deadline()
            )
        assert server.paths() == ["/"]
        record = server.state.records[-1]
        assert record["signed"] is True
        assert record["signature_valid"] is True


def test_p4_literal_dtd_markers_in_comment_remain_a_valid_document():
    body = encoded_document(list_document_text(comment_marker=True), "utf-8")
    with ProtocolServer(signed_state(list_body=body)) as server:
        probe_s3_list(
            server.endpoint, REGION, ACCESS, SECRET, deadline=deadline()
        )
        assert server.paths() == ["/"]
        record = server.state.records[-1]
        assert record["signed"] is True
        assert record["signature_valid"] is True


@pytest.mark.parametrize(
    "body",
    [
        b'<?xml version="1.0" encoding="UTF-16"?><ListAllMyBucketsResult/>',
        codecs.BOM_UTF16_BE + list_document_text().encode("utf-16-le"),
    ],
)
def test_p4_malformed_or_inconsistent_encoding_is_refused(body):
    with ProtocolServer(signed_state(list_body=body)) as server:
        with pytest.raises(FixtureProbeError):
            probe_s3_list(
                server.endpoint, REGION, ACCESS, SECRET, deadline=deadline()
            )
        assert server.paths() == ["/"]
        assert server.state.records[-1]["signed"] is True


def test_p4_oversized_and_redirected_list_results_are_refused():
    with ProtocolServer(signed_state(list_body=b"x" * (1024 * 1024 + 1))) as server:
        with pytest.raises(FixtureProbeError):
            probe_s3_list(server.endpoint, REGION, ACCESS, SECRET, deadline=deadline())
    with ProtocolServer(signed_state(list_status=301)) as server:
        with pytest.raises(FixtureProbeError):
            probe_s3_list(server.endpoint, REGION, ACCESS, SECRET, deadline=deadline())
        assert server.paths() == ["/"]


def test_p4_list_bucket_validation_rejects_unsafe_inputs():
    with ProtocolServer(signed_state()) as server:
        with pytest.raises(FixtureProbeError):
            probe_s3_list(server.endpoint, "us_east_1", ACCESS, SECRET, deadline=deadline())
        with pytest.raises(FixtureProbeError):
            probe_s3_list(server.endpoint, REGION, "bad key", SECRET, deadline=deadline())
        with pytest.raises(FixtureProbeError):
            probe_s3_list(server.endpoint, REGION, ACCESS, "", deadline=deadline())
        with pytest.raises(FixtureProbeError):
            probe_s3_head_absent(
                server.endpoint, REGION, ACCESS, SECRET, "../bucket", deadline=deadline()
            )
        assert server.state.records == []


def test_p8_signed_head_404_for_exact_namespace_admits():
    with ProtocolServer(signed_state()) as server:
        probe_s3_list(server.endpoint, REGION, ACCESS, SECRET, deadline=deadline())
        probe_s3_head_absent(
            server.endpoint, REGION, ACCESS, SECRET, NAMESPACE, deadline=deadline()
        )
        assert server.paths() == ["/", "/" + NAMESPACE]
        assert server.state.records[-1]["signature_valid"] is True
        assert_no_administration(server)


@pytest.mark.parametrize("status", [200, 301, 400, 403, 405])
def test_p9_p11_occupied_forbidden_or_uncertain_head_refuses(status):
    with ProtocolServer(signed_state(head_status=status)) as server:
        probe_s3_list(server.endpoint, REGION, ACCESS, SECRET, deadline=deadline())
        with pytest.raises(FixtureProbeError):
            probe_s3_head_absent(
                server.endpoint, REGION, ACCESS, SECRET, NAMESPACE, deadline=deadline()
            )
        assert server.paths() == ["/", "/" + NAMESPACE]
        assert_no_administration(server)


def test_p11_listed_namespace_refuses_before_head():
    with ProtocolServer(signed_state(buckets=(NAMESPACE,))) as server:
        with pytest.raises(FixtureProbeError):
            probe_s3_list(
                server.endpoint, REGION, ACCESS, SECRET,
                forbidden=NAMESPACE, deadline=deadline(),
            )
        assert server.paths() == ["/"]


def test_worker_receives_secrets_only_through_private_stdin(monkeypatch):
    recorded: list[object] = []
    real_popen = fixture_probes.subprocess.Popen

    class RecordingPopen:
        def __init__(self, *args, **kwargs):
            self.args = args
            self.kwargs = kwargs
            self._process = real_popen(*args, **kwargs)
            self.stdout = b""
            self.stderr = b""
            recorded.append(self)

        def communicate(self, *args, **kwargs):
            self.stdout, self.stderr = self._process.communicate(*args, **kwargs)
            return self.stdout, self.stderr

        def __getattr__(self, name):
            return getattr(self._process, name)

    monkeypatch.setattr(fixture_probes.subprocess, "Popen", RecordingPopen)
    with ProtocolServer(signed_state()) as server:
        probe_s3_list(server.endpoint, REGION, ACCESS, SECRET, deadline=deadline())
    assert len(recorded) == 1
    worker = recorded[0]
    command = worker.args[0]
    environment = worker.kwargs["env"]
    assert SECRET not in " ".join(command)
    assert SECRET not in " ".join(environment.values())
    assert set(environment) == {"PATH", "LANG", "LC_ALL"}
    assert SECRET.encode() not in worker.stdout
    assert SECRET.encode() not in worker.stderr
    assert b'"ok":true' in worker.stdout


def test_worker_timeout_is_killed_and_reaped(monkeypatch):
    recorded: list[object] = []
    real_popen = fixture_probes.subprocess.Popen

    class RecordingPopen:
        def __init__(self, *args, **kwargs):
            self._process = real_popen(*args, **kwargs)
            recorded.append(self)

        def __getattr__(self, name):
            return getattr(self._process, name)

    monkeypatch.setattr(fixture_probes.subprocess, "Popen", RecordingPopen)
    with ProtocolServer(signed_state(health_delay=1.0)) as server:
        with pytest.raises(FixtureProbeError, match="FIXTURE_TIMEOUT"):
            probe_health(server.endpoint, "/health", deadline=deadline(0.2))
    assert len(recorded) == 1
    assert recorded[0].poll() is not None


def test_health_path_validation_and_request_shape():
    with ProtocolServer(signed_state()) as server:
        for path in ("health", "//health", "/health?x=1", "/health#x", "/health\\x", "/health\x01"):
            with pytest.raises(FixtureProbeError):
                probe_health(server.endpoint, path, deadline=deadline())
        assert server.state.records == []
    with ProtocolServer(signed_state(health_path="/")) as server:
        probe_health(server.endpoint, "/", deadline=deadline())
        assert server.paths() == ["/"]


# Direct worker-side execution tests cover the code that normally runs in the
# isolated child process. The subprocess tests above remain the behavioural
# oracle; these tests exercise the same fixed request parser and response
# bounds without launching another interpreter.

from codegrinder import fixture_probe_worker  # noqa: E402
from codegrinder.fixture_probes import (  # noqa: E402
    _perform_request,
    _remaining,
    _run_worker,
    _sign_headers,
)


class ManualClock:
    def __init__(self, value: float = 1000.0):
        self.value = value

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


class FakeWorkerProcess:
    def __init__(
        self,
        clock: ManualClock,
        *,
        startup_advance: float = 0.0,
        communication_advance: float = 0.0,
        result: bytes = b'{"code":"OK","ok":true,"version":1}',
    ):
        self.clock = clock
        self.result = result
        self.pid = 2**31 - 1
        self.returncode: int | None = None
        self.killed = False
        self.reaped = False
        self.communications: list[tuple[object, object]] = []
        self.startup_advance = startup_advance
        self.communication_advance = communication_advance
        clock.advance(startup_advance)

    def communicate(self, input=None, timeout=None):
        self.communications.append((input, timeout))
        if self.killed:
            self.returncode = -9
            self.reaped = True
            return b"", b""
        self.clock.advance(self.communication_advance)
        self.returncode = 0
        return self.result, b""

    def poll(self):
        return self.returncode

    def kill(self):
        self.killed = True
        self.returncode = -9

    def wait(self, timeout=None):
        self.reaped = True
        return self.returncode


def _direct(server: ProtocolServer, operation: str, **fields) -> None:
    request = {
        "version": 1,
        "operation": operation,
        "endpoint": server.endpoint,
        "timeout_seconds": 5.0,
        **fields,
    }
    _perform_request(request)


def test_worker_direct_executes_health_list_and_head():
    with ProtocolServer(signed_state()) as server:
        _direct(server, "health", path="/health")
        _direct(
            server, "s3-list", region=REGION, access_key=ACCESS,
            secret_key=SECRET, forbidden=NAMESPACE,
        )
        _direct(
            server, "s3-head", region=REGION, access_key=ACCESS,
            secret_key=SECRET, bucket=NAMESPACE,
        )
        assert server.paths() == ["/health", "/", "/" + NAMESPACE]
        assert all(record["signature_valid"] for record in server.signed_records())


def test_worker_direct_rejects_bad_requests_without_network():
    with ProtocolServer(signed_state()) as server:
        with pytest.raises(FixtureProbeError):
            _perform_request(None)
        with pytest.raises(FixtureProbeError):
            _perform_request({"version": 1, "operation": "unknown", "timeout_seconds": 1})
        with pytest.raises(FixtureProbeError):
            _perform_request({"version": 1, "operation": "health", "timeout_seconds": 1})
        with pytest.raises(FixtureProbeError):
            _direct(server, "health", path="health")
        with pytest.raises(FixtureProbeError):
            _direct(
                server, "s3-list", region=REGION, access_key=ACCESS,
                secret_key=SECRET, forbidden="Bad",
            )
        with pytest.raises(FixtureProbeError):
            _direct(
                server, "s3-head", region=REGION, access_key=ACCESS,
                secret_key=SECRET, bucket="../bad",
            )
        assert server.state.records == []


@pytest.mark.parametrize("suffix", ["?", "#", "?query=1", "#fragment"])
def test_f3_worker_rejects_query_and_fragment_suffixes_without_network(suffix):
    with ProtocolServer(signed_state()) as server:
        requests = []
        for base in (server.endpoint, server.endpoint + "/"):
            endpoint = base + suffix
            requests.extend([
                {
                    "version": 1, "operation": "health", "endpoint": endpoint,
                    "path": "/health", "timeout_seconds": 5.0,
                },
                {
                    "version": 1, "operation": "s3-list", "endpoint": endpoint,
                    "region": REGION, "access_key": ACCESS, "secret_key": SECRET,
                    "forbidden": NAMESPACE, "timeout_seconds": 5.0,
                },
                {
                    "version": 1, "operation": "s3-head", "endpoint": endpoint,
                    "region": REGION, "access_key": ACCESS, "secret_key": SECRET,
                    "bucket": NAMESPACE, "timeout_seconds": 5.0,
                },
            ])
        for request in requests:
            with pytest.raises(FixtureProbeError):
                _perform_request(request)
        assert server.state.records == []


def test_f2_each_probe_sends_exactly_one_expected_host():
    with ProtocolServer(signed_state()) as server:
        _direct(server, "health", path="/health")
        _direct(
            server, "s3-list", region=REGION, access_key=ACCESS,
            secret_key=SECRET, forbidden=NAMESPACE,
        )
        _direct(
            server, "s3-head", region=REGION, access_key=ACCESS,
            secret_key=SECRET, bucket=NAMESPACE,
        )
        assert server.paths() == ["/health", "/", "/" + NAMESPACE]
        assert [record["host_count"] for record in server.state.records] == [1, 1, 1]
        assert {record["host"] for record in server.state.records} == {
            f"127.0.0.1:{server.httpd.server_port}"
        }
        assert all(record["host_valid"] for record in server.state.records)
        assert all(record["signature_valid"] for record in server.signed_records())


def test_f1b_worker_startup_overrun_is_killed_before_communicate(monkeypatch):
    clock = ManualClock()
    deadline = clock() + 1.0
    process = FakeWorkerProcess(clock)

    def popen(*args, **kwargs):
        clock.advance(2.0)
        return process

    monkeypatch.setattr(fixture_probes.subprocess, "Popen", popen)
    with pytest.raises(FixtureProbeError, match="FIXTURE_TIMEOUT"):
        _run_worker({}, deadline=deadline, clock=clock)
    assert process.killed is True
    assert process.reaped is True
    assert all(payload is None for payload, _timeout in process.communications)


def test_f1b_worker_late_complete_success_is_refused(monkeypatch):
    clock = ManualClock()
    process = FakeWorkerProcess(clock, communication_advance=2.0)
    monkeypatch.setattr(
        fixture_probes.subprocess, "Popen", lambda *args, **kwargs: process
    )
    with pytest.raises(FixtureProbeError, match="FIXTURE_TIMEOUT"):
        _run_worker({}, deadline=clock() + 1.0, clock=clock)
    assert process.returncode == 0
    assert process.communications and process.communications[0][0] is not None


def test_f1b_worker_timely_complete_success_is_accepted(monkeypatch):
    clock = ManualClock()
    process = FakeWorkerProcess(clock)
    monkeypatch.setattr(
        fixture_probes.subprocess, "Popen", lambda *args, **kwargs: process
    )
    _run_worker({}, deadline=clock() + 1.0, clock=clock)
    assert process.killed is False
    assert process.communications and process.communications[0][0] is not None


def test_worker_result_decoder_depth_failure_is_safe_probe_error(monkeypatch):
    clock = ManualClock()
    valid = b'{"code":"OK","ok":true,"version":1}'
    process = FakeWorkerProcess(clock, result=valid)
    monkeypatch.setattr(
        fixture_probes.subprocess, "Popen", lambda *args, **kwargs: process
    )
    _run_worker({}, deadline=clock() + 1.0, clock=clock)
    assert process.returncode == 0

    payload = b'{"code":"OK","ok":true,"version":1,"sentinel":"fixture-deep-secret"}'
    assert len(payload) <= fixture_probes._MAX_RESULT_BYTES
    original_loads = fixture_probes.json.loads
    seen: list[str] = []
    payload_text = payload.decode("utf-8")

    def result_recursion(value):
        if value == payload_text:
            seen.append(value)
            raise RecursionError("synthetic worker depth")
        return original_loads(value)

    monkeypatch.setattr(fixture_probes.json, "loads", result_recursion)
    failed = FakeWorkerProcess(clock, result=payload)
    monkeypatch.setattr(
        fixture_probes.subprocess, "Popen", lambda *args, **kwargs: failed
    )
    with pytest.raises(FixtureProbeError) as caught:
        _run_worker({}, deadline=clock() + 1.0, clock=clock)
    assert caught.value.code == "FIXTURE_READINESS_FAILED"
    assert seen == [payload_text]
    assert "fixture-deep-secret" not in str(caught.value)
    assert "fixture-deep-secret" not in repr(caught.value)
    assert failed.returncode == 0


@pytest.mark.parametrize("timeout", [True, "5", 0, -1, 4000])
def test_worker_request_timeout_bounds(timeout):
    with pytest.raises(FixtureProbeError):
        _perform_request({
            "version": 1, "operation": "health", "endpoint": "http://127.0.0.1:1/",
            "path": "/health", "timeout_seconds": timeout,
        })


def test_worker_direct_status_and_response_negatives():
    with ProtocolServer(signed_state(health_status=500)) as server:
        with pytest.raises(FixtureProbeError):
            _direct(server, "health", path="/health")
    with ProtocolServer(signed_state(list_status=500)) as server:
        with pytest.raises(FixtureProbeError):
            _direct(
                server, "s3-list", region=REGION, access_key=ACCESS,
                secret_key=SECRET, forbidden=None,
            )
    with ProtocolServer(signed_state(list_body=b"<bad/>")) as server:
        with pytest.raises(FixtureProbeError):
            _direct(
                server, "s3-list", region=REGION, access_key=ACCESS,
                secret_key=SECRET, forbidden=None,
            )
    with ProtocolServer(signed_state(head_status=200)) as server:
        with pytest.raises(FixtureProbeError):
            _direct(
                server, "s3-head", region=REGION, access_key=ACCESS,
                secret_key=SECRET, bucket=NAMESPACE,
            )


def test_worker_direct_https_verification_failure(tmp_path):
    certificate, key = make_self_signed(tmp_path)
    with ProtocolServer(signed_state(), certfile=certificate, keyfile=key) as server:
        with pytest.raises(FixtureProbeError):
            _direct(server, "health", path="/health")


def test_list_xml_parser_accepts_minimal_document():
    body = (
        b"<ListAllMyBucketsResult><Buckets>"
        b"<Bucket><Name>one</Name></Bucket>"
        b"</Buckets></ListAllMyBucketsResult>"
    )
    with ProtocolServer(signed_state(list_body=body)) as server:
        _direct(
            server, "s3-list", region=REGION, access_key=ACCESS,
            secret_key=SECRET, forbidden=NAMESPACE,
        )


def test_list_xml_parser_rejects_foreign_namespace_and_unknown_bucket_fields():
    bodies = [
        b"<x:ListAllMyBucketsResult xmlns:x='urn:other'><Buckets/></x:ListAllMyBucketsResult>",
        b"<ListAllMyBucketsResult><Buckets><Other/></Buckets></ListAllMyBucketsResult>",
        b"<ListAllMyBucketsResult><Buckets><Bucket><Name> bad </Name></Bucket></Buckets></ListAllMyBucketsResult>",
        b"<ListAllMyBucketsResult><Buckets><Bucket><Name>bad\x01</Name></Bucket></Buckets></ListAllMyBucketsResult>",
    ]
    for body in bodies:
        with ProtocolServer(signed_state(list_body=body)) as server:
            with pytest.raises(FixtureProbeError):
                _direct(
                    server, "s3-list", region=REGION, access_key=ACCESS,
                    secret_key=SECRET, forbidden=None,
                )


def test_sign_headers_is_stable_and_has_bounded_shape():
    headers = _sign_headers("HEAD", "/" + NAMESPACE, "127.0.0.1:9000", REGION, ACCESS, SECRET)
    assert set(headers) == {
        "Host", "x-amz-content-sha256", "x-amz-date", "Authorization", "Connection",
    }
    assert headers["Authorization"].startswith(
        "AWS4-HMAC-SHA256 Credential=" + ACCESS + "/"
    )
    assert len(headers["Authorization"].rsplit("Signature=", 1)[1]) == 64


def test_remaining_and_worker_launch_failures(monkeypatch):
    with pytest.raises(FixtureProbeError, match="FIXTURE_TIMEOUT"):
        _remaining(1.0, lambda: 2.0)
    with pytest.raises(FixtureProbeError):
        _remaining(object(), lambda: 1.0)
    assert _remaining(10_000.0, lambda: 0.0) == 3600.0

    def fail_popen(*args, **kwargs):
        raise OSError("unavailable")

    monkeypatch.setattr(fixture_probes.subprocess, "Popen", fail_popen)
    with pytest.raises(FixtureProbeError):
        probe_health("http://127.0.0.1:9000", "/health", deadline=deadline())


def test_worker_main_fixed_success_and_failure_shapes(monkeypatch):
    class Input:
        def __init__(self, payload: bytes):
            import io

            self.buffer = io.BytesIO(payload)

    class Output:
        def __init__(self):
            self.value = ""

        def write(self, value):
            self.value += value

        def flush(self):
            return None

    monkeypatch.setattr(fixture_probe_worker, "_perform_request", lambda request: None)
    monkeypatch.setattr(fixture_probe_worker.sys, "stdin", Input(b'{"version":1}'))
    output = Output()
    monkeypatch.setattr(fixture_probe_worker.sys, "stdout", output)
    assert fixture_probe_worker.main() == 0
    assert output.value == '{"code":"OK","ok":true,"version":1}'

    def timeout_request(request):
        raise FixtureProbeError("FIXTURE_TIMEOUT")

    monkeypatch.setattr(fixture_probe_worker, "_perform_request", timeout_request)
    monkeypatch.setattr(fixture_probe_worker.sys, "stdin", Input(b'{"version":1}'))
    output = Output()
    monkeypatch.setattr(fixture_probe_worker.sys, "stdout", output)
    assert fixture_probe_worker.main() == 1
    assert '"code":"FIXTURE_TIMEOUT"' in output.value

    monkeypatch.setattr(fixture_probe_worker.sys, "stdin", Input(b"not json"))
    output = Output()
    monkeypatch.setattr(fixture_probe_worker.sys, "stdout", output)
    assert fixture_probe_worker.main() == 1
    assert '"code":"FIXTURE_READINESS_FAILED"' in output.value

    monkeypatch.setattr(
        fixture_probe_worker.sys, "stdin", Input(b"x" * (fixture_probes._MAX_REQUEST_BYTES + 1))
    )
    output = Output()
    monkeypatch.setattr(fixture_probe_worker.sys, "stdout", output)
    assert fixture_probe_worker.main() == 1
