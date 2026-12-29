"""Closed schema for bounded native CLI qualification observations.

The native qualification tests write one private sidecar per required case
containing only sanitized, closed-category facts from the current invocation.
This module is shared by the test-owned observer and the native gate reporter;
it never imports pytest and never contains raw command, URL, marker, output or
environment values.
"""
from __future__ import annotations

import re

NATIVE_OBSERVATION_VERSION = 1
NATIVE_OBSERVATION_MAX_BYTES = 16384
NATIVE_CASE_RECEIPT_MAX_BYTES = 32768
NATIVE_SUMMARY_MAX_BYTES = 16384
NATIVE_MAX_SUBCALLS = 8
NATIVE_FAILURE_EXIT_MIN = -255
NATIVE_FAILURE_EXIT_MAX = 255

NATIVE_CASE_ID = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")
NATIVE_FAILURE_CODE = re.compile(r"[A-Z][A-Z0-9_]{0,79}")

NATIVE_OBSERVATION_KEYS = frozenset({
    "version", "case_id", "status", "contract", "subcalls",
})
NATIVE_SUBCALL_KEYS = frozenset({
    "subcall", "adapter", "kind", "marker", "url_match", "launch",
    "phase", "stream", "command", "terminal", "quiescence",
    "process_exit", "tool_exit", "failure_code", "request",
    "forwarder", "host_health",
})
NATIVE_REQUEST_KEYS = frozenset({
    "completeness", "identity", "method", "url_match",
    "http_status", "errno",
})
NATIVE_FORWARDER_KEYS = frozenset({"health_requests", "unexpected"})
NATIVE_HOST_HEALTH_KEYS = frozenset({"state", "status"})

NATIVE_OBSERVATION_STATUSES = frozenset({"AVAILABLE", "DIAGNOSTIC_UNAVAILABLE"})
NATIVE_CONTRACTS = frozenset({"SATISFIED", "VIOLATED", "UNKNOWN"})
NATIVE_ADAPTERS = frozenset({"codex", "pi"})
NATIVE_SUBCALL_KINDS = frozenset({
    "POSITIVE", "MISSING_MARKER", "NETWORK_APPROVED",
    "NETWORK_DENIED", "CLOSED_PORT",
})
NATIVE_MARKER_STATES = frozenset({"PRESENT", "ABSENT", "UNKNOWN"})
NATIVE_MATCH_STATES = frozenset({"MATCH", "MISMATCH", "UNKNOWN"})
NATIVE_LAUNCH_STATES = frozenset({"LAUNCHED", "LAUNCH_FAILED", "UNKNOWN"})
NATIVE_PHASE_STATES = frozenset({
    "SPAWN", "PUMP", "PARSE", "VALIDATE", "TERMINAL", "QUALIFIED", "UNKNOWN",
})
NATIVE_STREAM_STATES = frozenset({
    "COMPLETE", "TIMEOUT", "OVERFLOW", "CAPTURE_IO", "SIGNALED",
    "INVALID_UTF8", "INVALID_JSON", "MALFORMED_EVENT", "UNKNOWN",
})
NATIVE_COMMAND_STATES = frozenset({
    "EXACT_CONTROLLED", "TOOL_TELEMETRY_UNAVAILABLE", "NO_TOOL_TELEMETRY",
    "COMMAND_MISMATCH", "MULTIPLE_COMMANDS", "UNPAIRED_COMMAND",
    "UNKNOWN_TOOL_TELEMETRY", "NOT_INSPECTED", "UNKNOWN",
})
NATIVE_TERMINAL_STATES = frozenset({
    "SUCCESS", "FAILURE", "INVALID", "INCOMPLETE", "NOT_INSPECTED", "UNKNOWN",
})
NATIVE_QUIESCENCE_STATES = frozenset({"PROVEN", "UNPROVEN", "UNKNOWN"})
NATIVE_REQUEST_COMPLETENESS = frozenset({
    "COMPLETE", "PARTIAL", "ABSENT", "MALFORMED", "INVALID", "UNKNOWN",
})
NATIVE_REQUEST_IDENTITY = frozenset({"MATCH", "MISMATCH", "UNAVAILABLE"})
NATIVE_METHOD_STATES = frozenset({"GET", "OTHER", "UNAVAILABLE"})
NATIVE_REQUEST_URL_STATES = frozenset({"MATCH", "MISMATCH", "UNAVAILABLE"})
NATIVE_ERRNO = frozenset({
    "EPERM", "EACCES", "ECONNREFUSED", "ENETUNREACH", "EHOSTUNREACH",
    "ENETDOWN", "ETIMEDOUT",
})
NATIVE_HOST_HEALTH_STATES = frozenset({"CHECKED", "NOT_CHECKED", "ERROR"})
NATIVE_FAILURE_CODES = frozenset({
    "ASSERTION_FAILED",
    "EXCEPTION_RAISED",
})
NATIVE_SIDECAR_FAILURE_CODES = frozenset({
    "FIXTURE_ENDPOINT_INVALID",
    "FIXTURE_HOST_PERSISTENCE_FAILED",
    "FIXTURE_INTERRUPTED",
    "FIXTURE_PROVIDER_UNAVAILABLE",
    "FIXTURE_QUALIFICATION_FAILED",
    "FIXTURE_S3_TRANSPORT_FAILURE",
    "FIXTURE_SOURCE_UNAVAILABLE",
    "FIXTURE_TIMEOUT",
    "FIXTURE_WORKLOAD_LAUNCH_FAILED",
    "FIXTURE_WORKLOAD_UNKNOWN",
})


def _valid_int(value: object, low: int, high: int) -> bool:
    return type(value) is int and low <= value <= high


def _validate_request(value: object) -> dict[str, object] | None:
    if not isinstance(value, dict) or set(value) != NATIVE_REQUEST_KEYS:
        return None
    completeness = value["completeness"]
    identity = value["identity"]
    method = value["method"]
    url_match = value["url_match"]
    http_status = value["http_status"]
    errno = value["errno"]
    if completeness not in NATIVE_REQUEST_COMPLETENESS:
        return None
    if identity not in NATIVE_REQUEST_IDENTITY:
        return None
    if method not in NATIVE_METHOD_STATES:
        return None
    if url_match not in NATIVE_REQUEST_URL_STATES:
        return None
    if http_status is not None and not _valid_int(http_status, 100, 599):
        return None
    if errno is not None and (
        not isinstance(errno, str) or errno not in NATIVE_ERRNO
    ):
        return None
    if completeness != "COMPLETE":
        if identity != "UNAVAILABLE" or method not in ("UNAVAILABLE",):
            return None
        if url_match != "UNAVAILABLE":
            return None
        if http_status is not None or errno is not None:
            return None
    elif identity == "UNAVAILABLE":
        return None
    return {
        "completeness": completeness,
        "identity": identity,
        "method": method,
        "url_match": url_match,
        "http_status": http_status,
        "errno": errno,
    }


def _validate_forwarder(value: object) -> dict[str, object] | None:
    if not isinstance(value, dict) or set(value) != NATIVE_FORWARDER_KEYS:
        return None
    requests = value["health_requests"]
    unexpected = value["unexpected"]
    if not _valid_int(requests, 0, 64):
        return None
    if type(unexpected) is not bool:
        return None
    return {"health_requests": requests, "unexpected": unexpected}


def _validate_host_health(value: object) -> dict[str, object] | None:
    if not isinstance(value, dict) or set(value) != NATIVE_HOST_HEALTH_KEYS:
        return None
    state = value["state"]
    status = value["status"]
    if state not in NATIVE_HOST_HEALTH_STATES:
        return None
    if status is not None and not _valid_int(status, 100, 599):
        return None
    if state == "NOT_CHECKED" and status is not None:
        return None
    if state == "CHECKED" and status is None:
        return None
    return {"state": state, "status": status}


def _validate_subcall(value: object, expected_index: int) -> dict[str, object] | None:
    if not isinstance(value, dict) or set(value) != NATIVE_SUBCALL_KEYS:
        return None
    if value["subcall"] != expected_index:
        return None
    if value["adapter"] not in NATIVE_ADAPTERS:
        return None
    if value["kind"] not in NATIVE_SUBCALL_KINDS:
        return None
    if value["marker"] not in NATIVE_MARKER_STATES:
        return None
    if value["url_match"] not in NATIVE_MATCH_STATES:
        return None
    if value["launch"] not in NATIVE_LAUNCH_STATES:
        return None
    if value["phase"] not in NATIVE_PHASE_STATES:
        return None
    if value["stream"] not in NATIVE_STREAM_STATES:
        return None
    if value["command"] not in NATIVE_COMMAND_STATES:
        return None
    if value["terminal"] not in NATIVE_TERMINAL_STATES:
        return None
    if value["quiescence"] not in NATIVE_QUIESCENCE_STATES:
        return None
    for key in ("process_exit", "tool_exit"):
        raw = value[key]
        if raw is not None and not _valid_int(
            raw, NATIVE_FAILURE_EXIT_MIN, NATIVE_FAILURE_EXIT_MAX,
        ):
            return None
    failure_code = value["failure_code"]
    if failure_code is not None and (
        not isinstance(failure_code, str)
        or failure_code not in NATIVE_SIDECAR_FAILURE_CODES
    ):
        return None
    request = _validate_request(value["request"])
    forwarder = _validate_forwarder(value["forwarder"])
    host_health = _validate_host_health(value["host_health"])
    if request is None or forwarder is None or host_health is None:
        return None
    return {
        "subcall": expected_index,
        "adapter": value["adapter"],
        "kind": value["kind"],
        "marker": value["marker"],
        "url_match": value["url_match"],
        "launch": value["launch"],
        "phase": value["phase"],
        "stream": value["stream"],
        "command": value["command"],
        "terminal": value["terminal"],
        "quiescence": value["quiescence"],
        "process_exit": value["process_exit"],
        "tool_exit": value["tool_exit"],
        "failure_code": failure_code,
        "request": request,
        "forwarder": forwarder,
        "host_health": host_health,
    }


def validate_native_observation(
    value: object, *, expected_case_id: str | None = None,
) -> dict[str, object] | None:
    """Validate one complete private native observation sidecar."""
    if not isinstance(value, dict) or set(value) != NATIVE_OBSERVATION_KEYS:
        return None
    if value["version"] != NATIVE_OBSERVATION_VERSION:
        return None
    case_id = value["case_id"]
    if (
        not isinstance(case_id, str)
        or NATIVE_CASE_ID.fullmatch(case_id) is None
        or (expected_case_id is not None and case_id != expected_case_id)
    ):
        return None
    status = value["status"]
    contract = value["contract"]
    if status not in NATIVE_OBSERVATION_STATUSES:
        return None
    if contract not in NATIVE_CONTRACTS:
        return None
    raw_subcalls = value["subcalls"]
    if not isinstance(raw_subcalls, list):
        return None
    if status == "DIAGNOSTIC_UNAVAILABLE":
        if raw_subcalls or contract != "UNKNOWN":
            return None
        return {
            "version": NATIVE_OBSERVATION_VERSION,
            "case_id": case_id,
            "status": status,
            "contract": contract,
            "subcalls": [],
        }
    if not 1 <= len(raw_subcalls) <= NATIVE_MAX_SUBCALLS:
        return None
    subcalls = []
    for index, raw in enumerate(raw_subcalls, start=1):
        subcall = _validate_subcall(raw, index)
        if subcall is None:
            return None
        subcalls.append(subcall)
    return {
        "version": NATIVE_OBSERVATION_VERSION,
        "case_id": case_id,
        "status": status,
        "contract": contract,
        "subcalls": subcalls,
    }


def receipt_failure_code(value: object) -> bool:
    return (
        isinstance(value, str)
        and NATIVE_FAILURE_CODE.fullmatch(value) is not None
        and (
            value in NATIVE_SIDECAR_FAILURE_CODES
            or value in NATIVE_FAILURE_CODES
        )
    )
