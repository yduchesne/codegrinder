"""Bounded HTTP and authenticated S3 readiness probes (FIXTURE-03-B).

The parent performs endpoint and input validation, then delegates exactly one
request operation to a short-lived isolated worker. The worker receives
credential material only through its private stdin pipe and emits a fixed
success/failure result, so no credential enters argv, the environment, logs,
ordinary journal records or exception text.

This module deliberately uses only the Python standard library. A loopback
protocol server tests the exact request/response contract; real RustFS
qualification belongs to FIXTURE-03-D.
"""
from __future__ import annotations

import hashlib
import hmac
import http.client
import ipaddress
import json
import os
import re
import signal
import ssl
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import urlsplit
from xml.parsers import expat

_MAX_REQUEST_BYTES = 64 * 1024
_MAX_RESULT_BYTES = 4 * 1024
_MAX_HEALTH_BODY_BYTES = 64 * 1024
_MAX_S3_BODY_BYTES = 1024 * 1024
_MAX_HEADER_BYTES = 64 * 1024
_MAX_WORKER_SECONDS = 3600.0
_EMPTY_PAYLOAD_SHA256 = hashlib.sha256(b"").hexdigest()
_AWS_ALGORITHM = "AWS4-HMAC-SHA256"
_S3_NAMESPACE = "http://s3.amazonaws.com/doc/2006-03-01/"
_ACCESS_KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_REGION = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
_BUCKET = re.compile(r"[a-z0-9][a-z0-9.-]{0,61}[a-z0-9]")
_HOST_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")
_RESULT_KEYS = frozenset({"version", "ok", "code"})
_SAFE_CODES = frozenset({"OK", "FIXTURE_READINESS_FAILED", "FIXTURE_TIMEOUT"})


class FixtureProbeError(RuntimeError):
    """A probe failed closed; its text never includes credentials or bodies."""

    def __init__(self, code: str = "FIXTURE_READINESS_FAILED"):
        self.code = code if code in _SAFE_CODES and code != "OK" else "FIXTURE_READINESS_FAILED"
        super().__init__(self.code)


@dataclass(frozen=True)
class Endpoint:
    """Validated explicit HTTP(S) origin with an explicit port."""

    scheme: str
    host: str
    port: int
    host_header: str


def _invalid_endpoint() -> FixtureProbeError:
    return FixtureProbeError()


def parse_endpoint(value: object) -> Endpoint:
    """Accept only an explicit origin; never normalize an invalid endpoint."""
    if not isinstance(value, str) or not value:
        raise _invalid_endpoint()
    if value.startswith("http://"):
        scheme = "http"
    elif value.startswith("https://"):
        scheme = "https"
    else:
        raise _invalid_endpoint()
    if any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise _invalid_endpoint()
    if any(character.isspace() or character == "\\" for character in value):
        raise _invalid_endpoint()
    # Reject suffix delimiters before urlsplit can discard an empty query or
    # fragment. Their parsed values being empty does not make them an origin.
    if "?" in value or "#" in value:
        raise _invalid_endpoint()
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        raise _invalid_endpoint() from None
    if (
        parts.scheme != scheme
        or not parts.netloc
        or "@" in parts.netloc
        or parts.path not in ("", "/")
        or parts.query
        or parts.fragment
        or port is None
        or not 1 <= port <= 65535
    ):
        raise _invalid_endpoint()
    try:
        hostname = parts.hostname
    except ValueError:
        raise _invalid_endpoint() from None
    if not isinstance(hostname, str) or not hostname:
        raise _invalid_endpoint()
    if ":" in hostname:
        try:
            ipaddress.IPv6Address(hostname)
        except ValueError:
            raise _invalid_endpoint() from None
        host_header = f"[{hostname}]:{port}"
    else:
        labels = hostname.split(".")
        if len(hostname) > 253 or any(not _HOST_LABEL.fullmatch(label) for label in labels):
            raise _invalid_endpoint()
        host_header = f"{hostname}:{port}"
    return Endpoint(scheme, hostname, port, host_header)


def _validate_health_path(value: object) -> str:
    if (
        not isinstance(value, str)
        or not value.startswith("/")
        or value.startswith("//")
        or "$" in value
        or "\\" in value
        or "?" in value
        or "#" in value
        or any(character.isspace() for character in value)
        or any(ord(character) < 32 or ord(character) == 127 for character in value)
    ):
        raise FixtureProbeError()
    return value


def _validate_signing_inputs(region: object, access_key: object, secret_key: object) -> None:
    if not isinstance(access_key, str) or not _ACCESS_KEY.fullmatch(access_key):
        raise FixtureProbeError()
    if not isinstance(region, str) or not _REGION.fullmatch(region):
        raise FixtureProbeError()
    if not isinstance(secret_key, str) or not secret_key:
        raise FixtureProbeError()


def _validate_bucket(value: object) -> str:
    if not isinstance(value, str) or not _BUCKET.fullmatch(value):
        raise FixtureProbeError()
    return value


def _remaining(deadline: float, clock: Callable[[], float]) -> float:
    try:
        remaining = float(deadline) - float(clock())
    except (TypeError, ValueError):
        raise FixtureProbeError() from None
    if not remaining > 0:
        raise FixtureProbeError("FIXTURE_TIMEOUT")
    return min(remaining, _MAX_WORKER_SECONDS)


def _kill_and_reap(process: subprocess.Popen[bytes]) -> None:
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except OSError:
        try:
            process.kill()
        except OSError:
            pass
    try:
        process.communicate(timeout=5)
    except BaseException:
        # Reaping is best-effort here, but the caller still refuses success.
        try:
            process.wait(timeout=5)
        except BaseException:
            pass


def _run_worker(
    request: dict[str, object],
    *,
    deadline: float,
    clock: Callable[[], float],
) -> None:
    """Run one operation in the isolated worker and accept only a full result."""
    remaining = _remaining(deadline, clock)
    payload = json.dumps(
        dict(request, timeout_seconds=remaining), sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    if len(payload) > _MAX_REQUEST_BYTES:
        raise FixtureProbeError()
    environment = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
    }
    try:
        process = subprocess.Popen(
            [sys.executable, "-I", "-m", "codegrinder.fixture_probe_worker"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=environment,
            cwd="/",
            close_fds=True,
            start_new_session=True,
        )
    except (OSError, ValueError):
        raise FixtureProbeError() from None
    try:
        try:
            remaining = _remaining(deadline, clock)
        except FixtureProbeError:
            _kill_and_reap(process)
            raise
        try:
            stdout, _stderr = process.communicate(payload, timeout=remaining)
        except subprocess.TimeoutExpired:
            _kill_and_reap(process)
            raise FixtureProbeError("FIXTURE_TIMEOUT") from None
        except BaseException:
            _kill_and_reap(process)
            raise
        try:
            _remaining(deadline, clock)
        except FixtureProbeError:
            raise FixtureProbeError("FIXTURE_TIMEOUT") from None
        if process.returncode != 0 or len(stdout) > _MAX_RESULT_BYTES:
            raise FixtureProbeError()
        try:
            result = json.loads(stdout.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
            raise FixtureProbeError() from None
        if (
            type(result) is not dict
            or set(result) != _RESULT_KEYS
            or result.get("version") != 1
            or result.get("ok") is not True
            or result.get("code") != "OK"
        ):
            if (
                type(result) is dict
                and set(result) == _RESULT_KEYS
                and result.get("version") == 1
                and result.get("ok") is False
                and isinstance(result.get("code"), str)
                and result.get("code") in _SAFE_CODES
            ):
                raise FixtureProbeError(result["code"])
            raise FixtureProbeError()
    finally:
        if process.poll() is None:
            _kill_and_reap(process)


def probe_health(
    endpoint: object,
    health_path: object,
    *,
    deadline: float,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    """Send one unauthenticated GET to the exact configured health path."""
    parsed = parse_endpoint(endpoint)
    path = _validate_health_path(health_path)
    _run_worker(
        {
            "version": 1,
            "operation": "health",
            "endpoint": f"{parsed.scheme}://{parsed.host_header}/",
            "path": path,
        },
        deadline=deadline,
        clock=clock,
    )


def probe_s3_list(
    endpoint: object,
    region: object,
    access_key: object,
    secret_key: object,
    *,
    forbidden: object = None,
    deadline: float,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    """Require a signed, well-formed ListBuckets result without a listed name."""
    parsed = parse_endpoint(endpoint)
    _validate_signing_inputs(region, access_key, secret_key)
    forbidden_name = None if forbidden is None else _validate_bucket(forbidden)
    _run_worker(
        {
            "version": 1,
            "operation": "s3-list",
            "endpoint": f"{parsed.scheme}://{parsed.host_header}/",
            "region": region,
            "access_key": access_key,
            "secret_key": secret_key,
            "forbidden": forbidden_name,
        },
        deadline=deadline,
        clock=clock,
    )


def probe_s3_head_absent(
    endpoint: object,
    region: object,
    access_key: object,
    secret_key: object,
    bucket: object,
    *,
    deadline: float,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    """Admit only a signed HeadBucket response with exact HTTP 404."""
    parsed = parse_endpoint(endpoint)
    _validate_signing_inputs(region, access_key, secret_key)
    name = _validate_bucket(bucket)
    _run_worker(
        {
            "version": 1,
            "operation": "s3-head",
            "endpoint": f"{parsed.scheme}://{parsed.host_header}/",
            "region": region,
            "access_key": access_key,
            "secret_key": secret_key,
            "bucket": name,
        },
        deadline=deadline,
        clock=clock,
    )


# ---------------------------------------------------------------------------
# Worker-side request execution
# ---------------------------------------------------------------------------


def _require_keys(request: dict, expected: frozenset[str]) -> None:
    if set(request) != expected or request.get("version") != 1:
        raise FixtureProbeError()


def _request_timeout(request: dict) -> float:
    value = request.get("timeout_seconds")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise FixtureProbeError()
    timeout = float(value)
    if not 0 < timeout <= _MAX_WORKER_SECONDS:
        raise FixtureProbeError("FIXTURE_TIMEOUT")
    return timeout


def _connection(endpoint: Endpoint, timeout: float) -> http.client.HTTPConnection:
    if endpoint.scheme == "https":
        context = ssl.create_default_context()
        return http.client.HTTPSConnection(
            endpoint.host, endpoint.port, timeout=timeout, context=context
        )
    return http.client.HTTPConnection(endpoint.host, endpoint.port, timeout=timeout)


def _check_headers(response: http.client.HTTPResponse) -> None:
    total = 0
    for name, value in response.getheaders():
        total += len(name) + len(value) + 4
        if total > _MAX_HEADER_BYTES:
            raise FixtureProbeError()


def _read_body(response: http.client.HTTPResponse, limit: int, *, method: str) -> bytes:
    length_header = response.getheader("Content-Length")
    expected: int | None = None
    if length_header is not None:
        try:
            expected = int(length_header)
        except ValueError:
            raise FixtureProbeError() from None
        if expected < 0:
            raise FixtureProbeError()
        if method != "HEAD" and expected > limit:
            raise FixtureProbeError()
    if method == "HEAD":
        if response.read(1):
            raise FixtureProbeError()
        return b""
    try:
        body = response.read(limit + 1)
    except (OSError, http.client.HTTPException):
        raise FixtureProbeError() from None
    if len(body) > limit:
        raise FixtureProbeError()
    if expected is not None and len(body) != expected:
        raise FixtureProbeError()
    return body


def _http_request(
    endpoint: Endpoint,
    method: str,
    path: str,
    headers: dict[str, str],
    *,
    body_limit: int,
    timeout: float,
) -> tuple[int, bytes]:
    connection = _connection(endpoint, timeout)
    try:
        connection.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        for name, value in headers.items():
            connection.putheader(name, value)
        connection.endheaders()
        response = connection.getresponse()
        _check_headers(response)
        body = _read_body(response, body_limit, method=method)
        return response.status, body
    except FixtureProbeError:
        raise
    except (OSError, http.client.HTTPException, ssl.SSLError):
        raise FixtureProbeError() from None
    finally:
        connection.close()


def _sign_headers(
    method: str,
    path: str,
    host_header: str,
    region: str,
    access_key: str,
    secret_key: str,
) -> dict[str, str]:
    now = time.gmtime()
    amz_date = time.strftime("%Y%m%dT%H%M%SZ", now)
    date = amz_date[:8]
    canonical_headers = (
        f"host:{host_header}\n"
        f"x-amz-content-sha256:{_EMPTY_PAYLOAD_SHA256}\n"
        f"x-amz-date:{amz_date}\n"
    )
    signed_headers = "host;x-amz-content-sha256;x-amz-date"
    canonical_request = "\n".join(
        [
            method,
            path,
            "",
            canonical_headers,
            signed_headers,
            _EMPTY_PAYLOAD_SHA256,
        ]
    )
    scope = f"{date}/{region}/s3/aws4_request"
    string_to_sign = "\n".join(
        [
            _AWS_ALGORITHM,
            amz_date,
            scope,
            hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
        ]
    )

    def sign(key: bytes, message: str) -> bytes:
        return hmac.new(key, message.encode("utf-8"), hashlib.sha256).digest()

    date_key = sign(("AWS4" + secret_key).encode("utf-8"), date)
    region_key = sign(date_key, region)
    service_key = sign(region_key, "s3")
    signing_key = sign(service_key, "aws4_request")
    signature = hmac.new(
        signing_key, string_to_sign.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return {
        "Host": host_header,
        "x-amz-content-sha256": _EMPTY_PAYLOAD_SHA256,
        "x-amz-date": amz_date,
        "Authorization": (
            f"{_AWS_ALGORITHM} Credential={access_key}/{scope}, "
            f"SignedHeaders={signed_headers}, Signature={signature}"
        ),
        "Connection": "close",
    }


def _local_name(tag: object) -> tuple[str, str]:
    if not isinstance(tag, str):
        raise FixtureProbeError()
    if tag.startswith("{"):
        namespace, _, local = tag[1:].partition("}")
        if namespace != _S3_NAMESPACE:
            raise FixtureProbeError()
        return namespace, local
    return "", tag


def _parse_list_buckets(body: bytes) -> tuple[str, ...]:
    # Reject every DTD before tree construction. Expat detects the document
    # encoding itself, so an encoded DTD cannot hide behind a raw-byte scan.
    def reject_doctype(*_args: object) -> None:
        raise FixtureProbeError()

    try:
        preparser = expat.ParserCreate()
        preparser.StartDoctypeDeclHandler = reject_doctype
        preparser.Parse(body, True)
    except FixtureProbeError:
        raise
    except (expat.ExpatError, ValueError):
        raise FixtureProbeError() from None
    try:
        # The body is size-bounded and has already passed the DTD pre-parse; a
        # defusedxml runtime dependency is deliberately not introduced here.
        root = ET.fromstring(body)  # nosec B314
    except (ET.ParseError, ValueError):
        raise FixtureProbeError() from None
    _namespace, root_name = _local_name(root.tag)
    if root_name != "ListAllMyBucketsResult":
        raise FixtureProbeError()
    buckets_nodes = [child for child in root if _local_name(child.tag)[1] == "Buckets"]
    if len(buckets_nodes) != 1:
        raise FixtureProbeError()
    for element in root.iter():
        local = _local_name(element.tag)[1]
        if local == "IsTruncated":
            if (element.text or "").strip().lower() != "false":
                raise FixtureProbeError()
        elif local in {
            "NextMarker",
            "NextContinuationToken",
            "ContinuationToken",
        }:
            raise FixtureProbeError()
    names: list[str] = []
    for bucket in buckets_nodes[0]:
        if _local_name(bucket.tag)[1] != "Bucket":
            raise FixtureProbeError()
        name_nodes = [child for child in bucket if _local_name(child.tag)[1] == "Name"]
        if len(name_nodes) != 1 or not name_nodes[0].text:
            raise FixtureProbeError()
        name = name_nodes[0].text
        if name != name.strip() or any(ord(character) < 32 for character in name):
            raise FixtureProbeError()
        names.append(name)
    return tuple(names)


def _perform_request(request: object) -> None:
    """Execute exactly one bounded operation; used only inside the worker."""
    if type(request) is not dict:
        raise FixtureProbeError()
    operation = request.get("operation")
    timeout = _request_timeout(request)
    if operation == "health":
        _require_keys(
            request,
            frozenset({"version", "operation", "endpoint", "path", "timeout_seconds"}),
        )
        endpoint = parse_endpoint(request["endpoint"])
        path = _validate_health_path(request["path"])
        status, _body = _http_request(
            endpoint,
            "GET",
            path,
            {"Host": endpoint.host_header, "Connection": "close"},
            body_limit=_MAX_HEALTH_BODY_BYTES,
            timeout=timeout,
        )
        if not 200 <= status < 300:
            raise FixtureProbeError()
        return
    if operation == "s3-list":
        _require_keys(
            request,
            frozenset({
                "version", "operation", "endpoint", "region", "access_key",
                "secret_key", "forbidden", "timeout_seconds",
            }),
        )
        endpoint = parse_endpoint(request["endpoint"])
        region = request["region"]
        access_key = request["access_key"]
        secret_key = request["secret_key"]
        _validate_signing_inputs(region, access_key, secret_key)
        forbidden = request["forbidden"]
        if forbidden is not None:
            forbidden = _validate_bucket(forbidden)
        headers = _sign_headers(
            "GET", "/", endpoint.host_header, region, access_key, secret_key
        )
        status, body = _http_request(
            endpoint,
            "GET",
            "/",
            headers,
            body_limit=_MAX_S3_BODY_BYTES,
            timeout=timeout,
        )
        if status != 200:
            raise FixtureProbeError()
        names = _parse_list_buckets(body)
        if forbidden is not None and forbidden in names:
            raise FixtureProbeError()
        return
    if operation == "s3-head":
        _require_keys(
            request,
            frozenset({
                "version", "operation", "endpoint", "region", "access_key",
                "secret_key", "bucket", "timeout_seconds",
            }),
        )
        endpoint = parse_endpoint(request["endpoint"])
        region = request["region"]
        access_key = request["access_key"]
        secret_key = request["secret_key"]
        _validate_signing_inputs(region, access_key, secret_key)
        bucket = _validate_bucket(request["bucket"])
        headers = _sign_headers(
            "HEAD", "/" + bucket, endpoint.host_header, region, access_key, secret_key
        )
        status, _body = _http_request(
            endpoint,
            "HEAD",
            "/" + bucket,
            headers,
            body_limit=0,
            timeout=timeout,
        )
        if status != 404:
            raise FixtureProbeError()
        return
    raise FixtureProbeError()
