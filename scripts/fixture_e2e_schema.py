"""Shared, stdlib-only allowlists for the fixture VERIFY end-to-end gate.

The pytest diagnostics producer and the report consumer must agree on the
bounded vocabulary they are willing to retain. Keeping it here avoids importing
pytest into the reporter, which is executed with the system Python.
"""
from __future__ import annotations

DIAGNOSTIC_PHASES = ("setup", "call", "teardown")
DIAGNOSTIC_LOCATIONS = ("repository", "fallback")
DIAGNOSTIC_CAUSE_KEYS = frozenset({
    "exception_type", "reason", "location", "file", "line", "frames",
})

EXCEPTION_TYPES = frozenset({
    "AssertionError",
    "Exception",
    "BaseException",
    "SystemExit",
    "KeyboardInterrupt",
    "KeyError",
    "IndexError",
    "ValueError",
    "TypeError",
    "RuntimeError",
    "OSError",
    "IOError",
    "FileNotFoundError",
    "PermissionError",
    "TimeoutError",
    "TimeoutExpired",
    "JSONDecodeError",
    "FixtureLifecycleError",
    "FixturePreparationError",
    "FixtureExecutionError",
    "FixtureCleanupError",
    "FixtureRecordError",
    "FixtureVerifyError",
    "FixtureCodingError",
    "FixtureSpecError",
    "FixtureProbeError",
    "FixtureProbeFailure",
    "StepExecutionError",
    "OTHER_EXCEPTION",
})

FIXTURE_PHASES = frozenset({
    "INTENT",
    "PROVISIONING",
    "PROVISIONED",
    "READY",
    "LAUNCHING",
    "ACTIVE",
    "QUIESCING",
    "CLEANUP_PENDING",
    "CLEANED",
    "UNCERTAIN",
})

FIXTURE_ERROR_CODES = frozenset({
    "FIXTURE_ADMISSION_FAILED",
    "FIXTURE_CLEANUP_FAILED",
    "FIXTURE_CLEANUP_INCOMPLETE",
    "FIXTURE_CLEANUP_UNCERTAIN",
    "FIXTURE_CONFIG_INVALID",
    "FIXTURE_EXPORT_MISMATCH",
    "FIXTURE_IDENTITY_MISMATCH",
    "FIXTURE_INTERRUPTED",
    "FIXTURE_LOCK_REQUIRED",
    "FIXTURE_OPERATION_ABORTED",
    "FIXTURE_OPERATION_EXISTS",
    "FIXTURE_OPERATION_NOT_FOUND",
    "FIXTURE_OWNERSHIP_INVALID",
    "FIXTURE_PROCESS_IDENTITY_INVALID",
    "FIXTURE_PROVIDER_UNAVAILABLE",
    "FIXTURE_PROVISION_FAILED",
    "FIXTURE_QUALIFICATION_FAILED",
    "FIXTURE_QUIESCE_FAILED",
    "FIXTURE_READINESS_FAILED",
    "FIXTURE_RECORD_INVALID",
    "FIXTURE_RECOVERY_REQUIRED",
    "FIXTURE_SESSION_STALE",
    "FIXTURE_SOURCE_INVALID",
    "FIXTURE_SOURCE_UNAVAILABLE",
    "FIXTURE_SPEC_INVALID",
    "FIXTURE_TIMEOUT",
    "FIXTURE_VALIDATION_FAILED",
    "FIXTURE_WORKLOAD_ACTIVE",
    "FIXTURE_WORKLOAD_LAUNCH_FAILED",
    "FIXTURE_WORKLOAD_UNKNOWN",
})

REPOSITORY_ROOTS = ("tests", "src", "scripts")
MAX_GATE_SECONDS = 7200
MAX_FRAMES = 6
MAX_REASON_CHARS = 200
MAX_DIAGNOSTIC_BYTES = 8192
MAX_SOURCE_LINE = 10_000_000
MAX_RECEIPT_SUMMARY_CHARS = 240
