"""Deterministic loopback protocol server for FIXTURE-03-B tests.

The server independently verifies AWS SigV4, records redacted request facts
and exposes explicit response controls. It is a test oracle for protocol
conformance only; it is not a RustFS substitute.
"""
from __future__ import annotations

import hashlib
import hmac
import re
import ssl
import subprocess
import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()
_AUTHORIZATION = re.compile(
    r"AWS4-HMAC-SHA256 Credential=(?P<access>[^/]+)/(?P<date>[0-9]{8})/"
    r"(?P<region>[^/]+)/s3/aws4_request, "
    r"SignedHeaders=(?P<signed>[^,]+), Signature=(?P<signature>[0-9a-f]{64})"
)


@dataclass
class ProtocolState:
    access_key: str = "AKIDEXAMPLE"
    secret_key: str = "fixture-secret-sentinel"
    region: str = "us-east-1"
    health_path: str = "/health"
    health_status: int = 200
    health_body: bytes = b"ok"
    health_delay: float = 0.0
    list_status: int = 200
    list_body: bytes | None = None
    list_delay: float = 0.0
    head_status: int = 404
    head_delay: float = 0.0
    buckets: tuple[str, ...] = ()
    redirect_target: str = "/redirected"
    require_valid_signature: bool = True
    expected_host: str | None = None
    records: list[dict] = field(default_factory=list)

    def list_document(self) -> bytes:
        if self.list_body is not None:
            return self.list_body
        entries = "".join(
            f"<Bucket><Name>{name}</Name><CreationDate>2024-01-01T00:00:00Z</CreationDate></Bucket>"
            for name in self.buckets
        )
        return (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<ListAllMyBucketsResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
            f"<Owner><ID>fixture</ID><DisplayName>fixture</DisplayName></Owner>"
            f"<Buckets>{entries}</Buckets>"
            "</ListAllMyBucketsResult>"
        ).encode()


def _signature_valid(
    method: str,
    path: str,
    host: str,
    authorization: str,
    amz_date: str,
    payload_hash: str,
    state: ProtocolState,
) -> tuple[bool, str]:
    match = _AUTHORIZATION.fullmatch(authorization)
    if match is None or not host or not amz_date or not payload_hash:
        return False, ""
    access, date, region, signed_headers, signature = match.group(
        "access", "date", "region", "signed", "signature"
    )
    if (
        access != state.access_key
        or region != state.region
        or signed_headers != "host;x-amz-content-sha256;x-amz-date"
        or payload_hash != EMPTY_SHA256
        or date != amz_date[:8]
    ):
        return False, access
    canonical_headers = (
        f"host:{host}\n"
        f"x-amz-content-sha256:{payload_hash}\n"
        f"x-amz-date:{amz_date}\n"
    )
    canonical_request = "\n".join(
        [method, path, "", canonical_headers, signed_headers, payload_hash]
    )
    scope = f"{date}/{region}/s3/aws4_request"
    string_to_sign = "\n".join(
        [
            "AWS4-HMAC-SHA256",
            amz_date,
            scope,
            hashlib.sha256(canonical_request.encode()).hexdigest(),
        ]
    )

    def sign(key: bytes, message: str) -> bytes:
        return hmac.new(key, message.encode(), hashlib.sha256).digest()

    key = sign(("AWS4" + state.secret_key).encode(), date)
    key = sign(key, region)
    key = sign(key, "s3")
    key = sign(key, "aws4_request")
    expected = hmac.new(key, string_to_sign.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature), access


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):  # noqa: ARG002 - silence TLS test noise
        return None


def _handler(state: ProtocolState):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format, *args):  # noqa: A002 - stdlib signature
            return None

        def _host_state(self) -> tuple[list[str], bool]:
            hosts = self.headers.get_all("Host") or []
            expected = state.expected_host
            valid = (
                len(hosts) == 1
                and bool(hosts[0])
                and (expected is None or hosts[0] == expected)
            )
            return hosts, valid

        def _record(self, signed: bool, valid: bool, access: str) -> None:
            hosts, host_valid = self._host_state()
            state.records.append(
                {
                    "method": self.command,
                    "path": self.path,
                    "signed": signed,
                    "signature_valid": valid,
                    "access_key": access,
                    "host_count": len(hosts),
                    "host": hosts[0] if len(hosts) == 1 else None,
                    "host_valid": host_valid,
                }
            )

        def _host_refused(self, *, head: bool = False) -> bool:
            _hosts, host_valid = self._host_state()
            if host_valid:
                return False
            self._respond(400, head=head)
            return True

        def _respond(
            self,
            status: int,
            body: bytes = b"",
            *,
            content_length: int | None = None,
            location: str | None = None,
            head: bool = False,
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Length", str(len(body) if content_length is None else content_length))
            self.send_header("Content-Type", "application/xml")
            if location is not None:
                self.send_header("Location", location)
            self.end_headers()
            if not head and body:
                self.wfile.write(body)
                self.wfile.flush()

        def _signed_request(self) -> tuple[bool, bool, str]:
            hosts, host_valid = self._host_state()
            host = hosts[0] if len(hosts) == 1 else ""
            authorization = self.headers.get("Authorization", "")
            valid, access = _signature_valid(
                self.command,
                self.path,
                host,
                authorization,
                self.headers.get("x-amz-date", ""),
                self.headers.get("x-amz-content-sha256", ""),
                state,
            )
            return bool(authorization), valid and host_valid, access

        def do_GET(self):  # noqa: N802 - stdlib hook
            if self.path == state.health_path:
                self._record(False, False, "")
                if self._host_refused():
                    return
                if state.health_delay:
                    threading.Event().wait(state.health_delay)
                location = state.redirect_target if state.health_status in (301, 302, 303, 307, 308) else None
                self._respond(state.health_status, state.health_body, location=location)
                return
            if self.path == "/":
                signed, valid, access = self._signed_request()
                self._record(signed, valid, access)
                if self._host_refused():
                    return
                if state.list_delay:
                    threading.Event().wait(state.list_delay)
                if state.require_valid_signature and not valid:
                    self._respond(403)
                    return
                location = state.redirect_target if state.list_status in (301, 302, 303, 307, 308) else None
                self._respond(state.list_status, state.list_document(), location=location)
                return
            self._record(False, False, "")
            self._respond(404)

        def do_HEAD(self):  # noqa: N802 - stdlib hook
            if self.path.startswith("/") and self.path != "/":
                signed, valid, access = self._signed_request()
                self._record(signed, valid, access)
                if self._host_refused(head=True):
                    return
                if state.head_delay:
                    threading.Event().wait(state.head_delay)
                if state.require_valid_signature and not valid:
                    self._respond(403, head=True)
                    return
                location = state.redirect_target if state.head_status in (301, 302, 303, 307, 308) else None
                self._respond(state.head_status, location=location, head=True)
                return
            self._record(False, False, "")
            self._respond(404, head=True)

        def do_POST(self):  # noqa: N802 - stdlib hook
            self._record(False, False, "")
            self._respond(405)

        do_PUT = do_POST
        do_DELETE = do_POST

    return Handler


class ProtocolServer:
    def __init__(
        self,
        state: ProtocolState | None = None,
        *,
        certfile: Path | None = None,
        keyfile: Path | None = None,
    ):
        self.state = state or ProtocolState()
        self.httpd = _Server(("127.0.0.1", 0), _handler(self.state))
        self.state.expected_host = f"127.0.0.1:{self.httpd.server_port}"
        self.scheme = "http"
        if certfile is not None and keyfile is not None:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(certfile, keyfile)
            self.httpd.socket = context.wrap_socket(self.httpd.socket, server_side=True)
            self.scheme = "https"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def endpoint(self) -> str:
        return f"{self.scheme}://127.0.0.1:{self.httpd.server_port}"

    def __enter__(self) -> ProtocolServer:
        self.thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)

    def paths(self) -> list[str]:
        return [record["path"] for record in self.state.records]

    def signed_records(self) -> list[dict]:
        return [record for record in self.state.records if record["signed"]]


def make_self_signed(tmp_path: Path) -> tuple[Path, Path]:
    certificate = tmp_path / "certificate.pem"
    key = tmp_path / "key.pem"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(key),
            "-out",
            str(certificate),
            "-days",
            "1",
            "-subj",
            "/CN=127.0.0.1",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
        ],
        check=True,
        capture_output=True,
    )
    return certificate, key
