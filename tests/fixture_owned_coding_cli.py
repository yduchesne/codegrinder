"""Controlled Pi-shaped executable for owned-fixture host qualification.

The generated executable is only a deterministic substitute for model
nondeterminism. It speaks the production Pi JSON event protocol and performs
real signed S3 requests with the fixture exports supplied only through the
child environment. Receipts contain structural identity and booleans, never
credential values.
"""
from __future__ import annotations

import sys
from pathlib import Path

PROBE_RECEIPT_ENV = "CG_TEST_PROBE_RECEIPT"
CHILD_RECEIPT_ENV = "CG_TEST_CHILD_RECEIPT"
CODING_PHASE_ENV = "CG_TEST_CODING_PHASE"
CODING_ORDINAL_ENV = "CG_TEST_CODING_ORDINAL"
FIXTURE_SPECS_ENV = "CG_TEST_FIXTURE_SPECS"


def write_owned_coding_cli(
    path: Path,
    *,
    provider: str = "test-provider",
    model: str = "test-model",
    python: str = sys.executable,
    tests_dir: Path | None = None,
    fixture_free: bool = False,
) -> Path:
    """Write one executable with controlled probe and real-S3 coding branches."""
    tests = tests_dir if tests_dir is not None else Path(__file__).resolve().parent
    template = r'''#!__PYTHON__
import json
import os
import sys
import urllib.parse
import urllib.request
from pathlib import Path

from codegrinder.interfaces import (
    FIXTURE_PROBE_COMMAND,
    FIXTURE_PROBE_MARKER_ENV,
    FIXTURE_PROBE_URL_ENV,
)

sys.path.insert(0, __TESTS_DIR__)
from fixture_runtime_support import IndependentS3

PROVIDER = __PROVIDER__
MODEL = __MODEL__
FIXTURE_FREE = __FIXTURE_FREE__
EXPORT_SUFFIXES = ("ENDPOINT", "REGION", "BUCKET", "ACCESS_KEY", "SECRET_KEY")


def _control(name):
    value = os.environ.get(name)
    if not isinstance(value, str) or not value:
        raise SystemExit(24)
    return value


def _fixture_specs():
    value = _control(__SPECS_ENV__)
    try:
        raw = json.loads(value)
    except ValueError:
        raise SystemExit(24) from None
    if not isinstance(raw, list) or not raw:
        raise SystemExit(24)
    specs = []
    for item in raw:
        if not isinstance(item, dict) or set(item) != {"fixture_id", "prefix"}:
            raise SystemExit(24)
        fixture_id, prefix = item.get("fixture_id"), item.get("prefix")
        if (not isinstance(fixture_id, str) or not fixture_id
                or not isinstance(prefix, str) or not prefix):
            raise SystemExit(24)
        specs.append((fixture_id, prefix))
    return specs


def _export_names(specs):
    return [
        prefix + suffix
        for _fixture_id, prefix in specs
        for suffix in EXPORT_SUFFIXES
    ]


def _write_json_append(path, record):
    payload = (json.dumps(record, sort_keys=True) + "\n").encode("utf-8")
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.fchmod(descriptor, 0o600)
        os.write(descriptor, payload)
    finally:
        os.close(descriptor)


def _write_json_once(path, record):
    payload = (json.dumps(record, sort_keys=True, indent=2) + "\n").encode("utf-8")
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(descriptor, 0o600)
        os.write(descriptor, payload)
    finally:
        os.close(descriptor)


def _endpoint_identity(endpoint):
    parsed = urllib.parse.urlsplit(endpoint)
    if (parsed.scheme not in ("http", "https") or not parsed.hostname
            or not parsed.port or parsed.username or parsed.password
            or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
        raise SystemExit(24)
    return parsed.scheme + "://" + parsed.netloc


def _probe(specs, marker, url):
    status = None
    try:
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *args):
                raise RuntimeError("redirect refused")

        request = urllib.request.Request(url)
        response = urllib.request.build_opener(NoRedirect()).open(request, timeout=5)
        if response.geturl() != url or response.status != 200:
            raise RuntimeError("unexpected probe response")
        status = response.status
        result = "RESULT:" + marker + ":" + str(status)
    except Exception:
        result = "RESULT:" + marker + ":FAILED"
    parsed = urllib.parse.urlsplit(url)
    _write_json_append(_control(__PROBE_ENV__), {
        "phase": "probe",
        "pid": os.getpid(),
        "request_path": parsed.path,
        "endpoint_identity": parsed.scheme + "://" + parsed.netloc,
        "status": status,
        "fixture_exports_absent": {
            name: name not in os.environ for name in _export_names(specs)
        },
        "artifact_directory_absent": "CODEGRINDER_CHECK_ARTIFACT_DIR" not in os.environ,
        "probe_controls_present": {
            FIXTURE_PROBE_MARKER_ENV: FIXTURE_PROBE_MARKER_ENV in os.environ,
            FIXTURE_PROBE_URL_ENV: FIXTURE_PROBE_URL_ENV in os.environ,
        },
    })
    print(json.dumps({"type": "session", "id": "probe-session"}))
    print(json.dumps({
        "type": "tool_execution_start", "toolCallId": "call-1",
        "toolName": "bash",
        "args": {"command": FIXTURE_PROBE_COMMAND, "timeout": 30},
    }))
    print(json.dumps({
        "type": "tool_execution_end", "toolCallId": "call-1",
        "toolName": "bash", "isError": False,
        "result": {"content": [{"type": "text", "text": result}]},
    }))
    print(json.dumps({
        "type": "message_end",
        "message": {
            "role": "assistant", "stopReason": "stop",
            "provider": PROVIDER, "model": MODEL,
            "content": [{"type": "text", "text": result}],
        },
    }))
    print(json.dumps({"type": "agent_settled", "aborted": False}))
    raise SystemExit(0)


def _coding(specs):
    child_receipt = _control(__CHILD_ENV__)
    phase = _control(__PHASE_ENV__)
    try:
        ordinal = int(_control(__ORDINAL_ENV__))
    except ValueError:
        raise SystemExit(24) from None
    if ordinal < 0:
        raise SystemExit(24)
    export_names = _export_names(specs)
    all_present = all(os.environ.get(name) for name in export_names)
    buckets = [os.environ.get(prefix + "BUCKET") for _fixture_id, prefix in specs]
    credentials = [
        os.environ.get(prefix + suffix)
        for _fixture_id, prefix in specs
        for suffix in ("ACCESS_KEY", "SECRET_KEY")
    ]
    try:
        argv = Path("/proc/self/cmdline").read_bytes()
    except OSError:
        argv = b""
    observations = {
        "declared_exports_present": {
            name: name in os.environ for name in export_names
        },
        "declared_exports_nonempty": {
            name: bool(os.environ.get(name)) for name in export_names
        },
        "probe_controls_absent": (
            FIXTURE_PROBE_MARKER_ENV not in os.environ
            and FIXTURE_PROBE_URL_ENV not in os.environ
        ),
        "artifact_directory_absent": "CODEGRINDER_CHECK_ARTIFACT_DIR" not in os.environ,
        "distinct_buckets": (
            all(isinstance(bucket, str) and bucket for bucket in buckets)
            and len(set(buckets)) == len(buckets)
        ),
        "credentials_absent_from_argv": all(
            isinstance(value, str) and value and value.encode("utf-8") not in argv
            for value in credentials
        ),
    }
    fixtures = []
    failure = not all_present
    for fixture_id, prefix in specs:
        if failure:
            break
        endpoint = os.environ.get(prefix + "ENDPOINT")
        region = os.environ.get(prefix + "REGION")
        bucket = os.environ.get(prefix + "BUCKET")
        access = os.environ.get(prefix + "ACCESS_KEY")
        secret = os.environ.get(prefix + "SECRET_KEY")
        if not all(isinstance(value, str) and value for value in (
            endpoint, region, bucket, access, secret,
        )):
            failure = True
            break
        try:
            identity = _endpoint_identity(endpoint)
        except SystemExit:
            failure = True
            break
        if not bucket.startswith("cg-"):
            failure = True
            break
        status = IndependentS3(endpoint, region, access, secret).create_bucket(bucket)
        fixtures.append({
            "fixture_id": fixture_id,
            "endpoint_identity": identity,
            "bucket": bucket,
            "response_status": status,
        })
        if status not in (200, 204):
            failure = True
            break
    _write_json_once(child_receipt, {
        "pid": os.getpid(),
        "phase": phase,
        "ordinal": ordinal,
        "fixtures": fixtures,
        "observations": observations,
        "completed": not failure,
    })
    if failure:
        raise SystemExit(23)
    print(json.dumps({"type": "session", "id": "coding-session"}))
    print(json.dumps({
        "type": "message_end",
        "message": {
            "role": "assistant", "stopReason": "stop",
            "provider": PROVIDER, "model": MODEL,
            "content": [{"type": "text", "text": "Fixture coding completed."}],
        },
    }))
    print(json.dumps({"type": "agent_settled", "aborted": False}))
    raise SystemExit(0)


def _coding_free():
    child_receipt = _control(__CHILD_ENV__)
    phase = _control(__PHASE_ENV__)
    try:
        ordinal = int(_control(__ORDINAL_ENV__))
    except ValueError:
        raise SystemExit(24) from None
    if ordinal < 0:
        raise SystemExit(24)
    state_dir = os.environ.get("CG_TEST_STATE_DIR")
    attempt_id = os.environ.get("CG_TEST_EXPECT_ATTEMPT_ID")
    baseline_present = False
    if isinstance(state_dir, str) and state_dir and isinstance(attempt_id, str) and attempt_id:
        baseline_present = Path(
            state_dir, "attempt-observations", "P1", attempt_id,
            "attempt-baseline.json",
        ).is_file()
    _write_json_once(child_receipt, {
        "pid": os.getpid(),
        "phase": phase,
        "ordinal": ordinal,
        "fixtures": [],
        "observations": {
            "fixture_free": True,
            "baseline_present": baseline_present,
            "artifact_directory_absent": "CODEGRINDER_CHECK_ARTIFACT_DIR" not in os.environ,
        },
        "completed": True,
    })
    print(json.dumps({"type": "session", "id": "coding-session"}))
    print(json.dumps({
        "type": "message_end",
        "message": {
            "role": "assistant", "stopReason": "stop",
            "provider": PROVIDER, "model": MODEL,
            "content": [{"type": "text", "text": "Fixture-free coding completed."}],
        },
    }))
    print(json.dumps({"type": "agent_settled", "aborted": False}))
    raise SystemExit(0)


sys.stdin.buffer.read()
if FIXTURE_FREE:
    _coding_free()
else:
    SPECS = _fixture_specs()
    if FIXTURE_PROBE_MARKER_ENV in os.environ:
        _probe(
            SPECS,
            os.environ[FIXTURE_PROBE_MARKER_ENV],
            os.environ[FIXTURE_PROBE_URL_ENV],
        )
    _coding(SPECS)
'''
    script = (
        template.replace("__PYTHON__", python)
        .replace("__TESTS_DIR__", repr(str(tests)))
        .replace("__PROVIDER__", repr(provider))
        .replace("__MODEL__", repr(model))
        .replace("__FIXTURE_FREE__", repr(bool(fixture_free)))
        .replace("__SPECS_ENV__", repr(FIXTURE_SPECS_ENV))
        .replace("__PROBE_ENV__", repr(PROBE_RECEIPT_ENV))
        .replace("__CHILD_ENV__", repr(CHILD_RECEIPT_ENV))
        .replace("__PHASE_ENV__", repr(CODING_PHASE_ENV))
        .replace("__ORDINAL_ENV__", repr(CODING_ORDINAL_ENV))
    )
    path.write_text(script)
    path.chmod(0o755)
    return path
