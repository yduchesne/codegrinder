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
    "FIXTURE_AGENT_RECEIPT_MISSING",
    "FIXTURE_ENDPOINT_INVALID",
    "FIXTURE_CLEANUP_FAILED",
    "FIXTURE_CLEANUP_INCOMPLETE",
    "FIXTURE_CLEANUP_UNCERTAIN",
    "FIXTURE_CONFIG_INVALID",
    "FIXTURE_EXPORT_MISMATCH",
    "FIXTURE_HELPER_BOOTSTRAP_FAILED",
    "FIXTURE_HELPER_EXECUTION_FAILED",
    "FIXTURE_HELPER_OUTPUT_FAILED",
    "FIXTURE_HOST_PERSISTENCE_FAILED",
    "FIXTURE_IDENTITY_MISMATCH",
    "FIXTURE_INTERRUPTED",
    "FIXTURE_LOCK_REQUIRED",
    "FIXTURE_NATIVE_EVIDENCE_AMBIGUOUS",
    "FIXTURE_NATIVE_EVIDENCE_INCOMPLETE",
    "FIXTURE_NATIVE_EVIDENCE_MISSING",
    "FIXTURE_NATIVE_WITNESS_INCOMPLETE",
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
    "FIXTURE_S3_TRANSPORT_FAILURE",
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

PROCESS_FORMS = frozenset({
    "UNCLASSIFIED",
    "CODEX_NATIVE_EXECUTABLE",
    "PI_NODE_INSTALLED_SCRIPT",
    "PI_NODE_HIDDEN_SCRIPT",
})

NATIVE_EVIDENCE_COMPLETENESS = frozenset({"COMPLETE", "INCOMPLETE"})
NATIVE_HELPER_MATCH_COUNTS = frozenset({"ZERO", "ONE", "MULTIPLE", "UNKNOWN"})
NATIVE_TERMINAL_OUTCOMES = frozenset({"SUCCESS", "FAILURE", "UNKNOWN"})
NATIVE_PERSISTENCE_STATES = frozenset({"SUCCEEDED", "FAILED", "NOT_ATTEMPTED"})
NATIVE_EVIDENCE_KEYS = frozenset({
    "evidence_complete",
    "helper_match_count",
    "terminal_outcome",
    "terminal_exit_code",
    "helper_failure_code",
    "host_persistence",
    "failure_ids",
})
NATIVE_WITNESS_KEYS = frozenset({
    "status", "namespace_mode", "reason_code",
})
NATIVE_WITNESS_STATUSES = frozenset({
    "CONFIRMED", "MISSING", "INCOMPLETE", "CONTRADICTORY",
})
NATIVE_WITNESS_NAMESPACE_MODES = frozenset({"SAME", "NESTED", "UNKNOWN"})
NATIVE_WITNESS_REASON_CODES = frozenset({
    "NONE",
    "NO_HELPER",
    "PROC_UNAVAILABLE",
    "LIMIT_REACHED",
    "RACE",
    "MULTIPLE",
    "COMMAND_MISMATCH",
    "CWD_MISMATCH",
    "PID_NAMESPACE_MISMATCH",
    "PARENT_CHAIN_MISMATCH",
    "PROCESS_IDENTITY_MISMATCH",
    "EXECUTABLE_MISMATCH",
    "ARGV_INCOMPLETE",
    "CREDENTIAL_IN_ARGV",
})
NATIVE_WITNESS_CONFIRMED_MODES = frozenset({"SAME", "NESTED"})
NATIVE_WITNESS_INCOMPLETE_REASONS = frozenset({
    "PROC_UNAVAILABLE",
    "LIMIT_REACHED",
    "RACE",
    "ARGV_INCOMPLETE",
})
NATIVE_WITNESS_CONTRADICTORY_REASONS = frozenset({
    "MULTIPLE",
    "COMMAND_MISMATCH",
    "CWD_MISMATCH",
    "PID_NAMESPACE_MISMATCH",
    "PARENT_CHAIN_MISMATCH",
    "PROCESS_IDENTITY_MISMATCH",
    "EXECUTABLE_MISMATCH",
    "CREDENTIAL_IN_ARGV",
})


def native_witness_combination_valid(
    status: object, namespace_mode: object, reason_code: object,
) -> bool:
    if status == "CONFIRMED":
        return (
            namespace_mode in NATIVE_WITNESS_CONFIRMED_MODES
            and reason_code == "NONE"
        )
    if status == "MISSING":
        return namespace_mode == "UNKNOWN" and reason_code == "NO_HELPER"
    if status == "INCOMPLETE":
        return (
            namespace_mode == "UNKNOWN"
            and reason_code in NATIVE_WITNESS_INCOMPLETE_REASONS
        )
    if status == "CONTRADICTORY":
        return (
            namespace_mode == "UNKNOWN"
            and reason_code in NATIVE_WITNESS_CONTRADICTORY_REASONS
        )
    return False
HELPER_FAILURE_IDS = (
    "RUSTFS_ENDPOINT_MISSING",
    "RUSTFS_ENDPOINT_EMPTY",
    "RUSTFS_REGION_MISSING",
    "RUSTFS_REGION_EMPTY",
    "RUSTFS_BUCKET_MISSING",
    "RUSTFS_BUCKET_EMPTY",
    "RUSTFS_ACCESS_KEY_MISSING",
    "RUSTFS_ACCESS_KEY_EMPTY",
    "RUSTFS_SECRET_KEY_MISSING",
    "RUSTFS_SECRET_KEY_EMPTY",
    "EDGE_ENDPOINT_MISSING",
    "EDGE_ENDPOINT_EMPTY",
    "EDGE_REGION_MISSING",
    "EDGE_REGION_EMPTY",
    "EDGE_BUCKET_MISSING",
    "EDGE_BUCKET_EMPTY",
    "EDGE_ACCESS_KEY_MISSING",
    "EDGE_ACCESS_KEY_EMPTY",
    "EDGE_SECRET_KEY_MISSING",
    "EDGE_SECRET_KEY_EMPTY",
    "PROBE_CONTROL_PRESENT",
    "ARTIFACT_DIRECTORY_PRESENT",
    "BUCKETS_NOT_DISTINCT",
    "ARGV_INSPECTION_INCOMPLETE",
    "CREDENTIAL_IN_ARGV",
    "UNEXPECTED_FIXTURE_EXPORT",
    "INSTALLED_AGENT_ANCESTRY_NOT_ESTABLISHED",
    "RUSTFS_ENDPOINT_INVALID",
    "RUSTFS_VALUE_INVALID",
    "RUSTFS_BUCKET_INVALID",
    "EDGE_ENDPOINT_INVALID",
    "EDGE_VALUE_INVALID",
    "EDGE_BUCKET_INVALID",
    "PAYLOAD_VALIDATION_FAILED",
)
HELPER_FAILURE_ID_POSITIONS = {
    value: index for index, value in enumerate(HELPER_FAILURE_IDS)
}
MAX_FAILURE_IDS = 40
HELPER_FAILURE_CODES = frozenset({
    "FIXTURE_ENDPOINT_INVALID",
    "FIXTURE_HELPER_BOOTSTRAP_FAILED",
    "FIXTURE_HELPER_EXECUTION_FAILED",
    "FIXTURE_HELPER_OUTPUT_FAILED",
    "FIXTURE_OWNERSHIP_INVALID",
    "FIXTURE_PROCESS_IDENTITY_INVALID",
    "FIXTURE_QUALIFICATION_FAILED",
    "FIXTURE_S3_TRANSPORT_FAILURE",
    "FIXTURE_VALIDATION_FAILED",
})
NATIVE_EXIT_CODE_MIN = -255
NATIVE_EXIT_CODE_MAX = 255

REPOSITORY_ROOTS = ("tests", "src", "scripts")
MAX_GATE_SECONDS = 7200
MAX_FRAMES = 6
MAX_REASON_CHARS = 200
MAX_DIAGNOSTIC_BYTES = 8192
MAX_SOURCE_LINE = 10_000_000
MAX_RECEIPT_SUMMARY_CHARS = 240
