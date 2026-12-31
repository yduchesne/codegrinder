"""Shared, stdlib-only allowlists for the fixture VERIFY end-to-end gate.

The pytest diagnostics producer and the report consumer must agree on the
bounded vocabulary they are willing to retain. Keeping it here avoids importing
pytest into the reporter, which is executed with the system Python.
"""
from __future__ import annotations

import re

DIAGNOSTIC_PHASES = ("setup", "call", "teardown")
DIAGNOSTIC_LOCATIONS = ("repository", "fallback")
DIAGNOSTIC_CAUSE_KEYS = frozenset({
    "exception_type", "reason", "location", "file", "line", "frames",
})
TEARDOWN_CONTEXTS = frozenset({
    "PRESENCE", "INSPECT", "CONSUMER_QUERY", "COMMAND", "PROOF",
})
TEARDOWN_RESOURCE_KINDS = frozenset({
    "container", "network", "volume", "UNKNOWN",
})
TEARDOWN_CAUSE_CODES = frozenset({
    "COMMAND_LAUNCH",
    "COMMAND_TIMEOUT",
    "COMMAND_SIGNALED",
    "COMMAND_NONZERO",
    "MALFORMED_OUTPUT",
    "CONSUMER_PRESENT",
    "UNPROVED_RESOURCE_PRESENT",
    "UNRESOLVED",
})
TEARDOWN_KEYS = frozenset({"context", "resource_kind", "cause_code"})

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

# Documented engine workflow stages. Public qualification diagnostics may retain
# one allowlisted stage to explain an otherwise unclassified missing transition.
WORKFLOW_STAGES = frozenset({
    "PLAN",
    "CODE",
    "VERIFY",
    "PUBLISH",
    "WAIT_CI",
    "REVIEW",
    "REPLAN",
    "CODE_FIXUP",
    "FIXUP",
    "WAIT_MERGE",
    "DONE",
    "STOPPED",
    "BLOCKED",
    "BLOCKER",
})
WORKFLOW_STAGE_UNCLASSIFIED = "UNCLASSIFIED"
WORKFLOW_STAGE_VALUES = WORKFLOW_STAGES | frozenset({WORKFLOW_STAGE_UNCLASSIFIED})
WORKFLOW_ATTEMPT_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}")


def workflow_attempt_id_valid(value: object) -> bool:
    return (
        isinstance(value, str)
        and WORKFLOW_ATTEMPT_ID_PATTERN.fullmatch(value) is not None
        and ".." not in value
        and not value.endswith(".")
        and not value.lower().endswith(".lock")
    )


# Exact machine-readable stop tokens from the existing CLI/engine contract and
# fixture error vocabulary. Diagnostics retain only these bounded tokens.
WORKFLOW_STOP_CODES = frozenset("""
ACTIVE_PLAN_MISSING ADAPTER_IDENTITY_INVALID ADAPTER_PREFLIGHT_FAILED
ADAPTER_PREFLIGHT_INVALID ADAPTER_PREFLIGHT_UNSUPPORTED AGENT_NOT_CONFIGURED
ANOTHER_RUNNER_ACTIVE ASSISTANT_NOT_SUCCESSFUL ATTEMPT_ADMISSIONS_INVALID
ATTEMPT_ALREADY_ADMITTED ATTEMPT_COUNTS_INVALID ATTEMPT_COUNT_INVALID
ATTEMPT_LIMITS_INVALID ATTEMPT_LIMIT_HISTORY_INVALID ATTEMPT_LIMIT_STEPS_CHANGED
ATTEMPT_LIMIT_STEP_INVALID ATTEMPT_NOT_RUNNING ATTEMPT_ROUTING_COUNTER_INVALID
ATTEMPT_ROUTING_INVALID ATTEMPT_TERMINAL_INVALID AUTHENTICATION_CHECK_FAILED
AUTHENTICATION_CHECK_TIMEOUT AUTH_NOT_READY
BASE_RECONCILIATION_ALREADY_ADMITTED_USE_RUN BASE_RECONCILIATION_CHECKPOINT_INVALID
BASE_RECONCILIATION_NOT_NEXT_PR BASE_RECONCILIATION_OTHER_PR_ACTIVE
BASE_RECONCILIATION_SELECTION_INVALID BLOCKER_ARTIFACT_PATH_INVALID
BLOCKER_ATTEMPT_INVALID BLOCKER_ATTEMPT_NOT_COMPLETE BLOCKER_BASELINE_MISMATCH
BLOCKER_DECISION_UNCOMMITTED BLOCKER_DUPLICATE_FINALIZATION BLOCKER_HISTORY_INVALID
BLOCKER_NOT_CONFIGURED BLOCKER_NOT_DEFERRED BLOCKER_PROCESS_NOT_EXITED
BLOCKER_RECOVERY_INVALID BLOCKER_RESPONSE_INVALID BLOCKER_RESULT_INVALID
BLOCKER_RESULT_MISSING BLOCKER_RETURN_STAGE_INVALID BLOCKER_SOURCE_HISTORY_INVALID
BLOCKER_SOURCE_INVALID BLOCKER_WORKTREE_CHANGED CI_OPERATOR_REQUIRED
CI_PUBLICATION_IDENTITY_INVALID CI_STATUS_INVALID CI_STATUS_UNAVAILABLE
CODEX_CODING_DUPLICATE_THREAD CODEX_CODING_ENVIRONMENT_INVALID
CODEX_CODING_EVENTS_LIMIT CODEX_CODING_EVENT_AFTER_TERMINAL
CODEX_CODING_EVENT_INVALID CODEX_CODING_EVENT_TOO_LARGE CODEX_CODING_FAILED
CODEX_CODING_INCOMPLETE CODEX_CODING_ITEM_INVALID CODEX_CODING_JSONL_INVALID
CODEX_CODING_LAUNCH_FAILED CODEX_CODING_PHASE_INVALID
CODEX_CODING_PROCESS_ID_INVALID CODEX_CODING_REPORT_MISSING
CODEX_CODING_STDERR_LIMIT CODEX_CODING_STDOUT_LIMIT CODEX_CODING_STREAMS_MISSING
CODEX_CODING_TERMINAL_INVALID CODEX_CODING_TIMEOUT CODEX_CODING_TURN_FAILED
CODEX_FAILED CODEX_INVALID_JSON CODEX_MISSING_OUTPUT CODING_PROGRESS_INVALID
CODING_REPORT_CONTENT_INVALID CODING_REPORT_DIGEST_INVALID
CODING_REPORT_DIGEST_MISMATCH CODING_REPORT_EMPTY CODING_REPORT_ENCODING_INVALID
CODING_REPORT_FILE_INVALID CODING_REPORT_IDENTITY_INVALID
CODING_REPORT_IDENTITY_MISMATCH CODING_REPORT_INVALID_SIZE
CODING_REPORT_MESSAGE_INVALID CODING_REPORT_PATH_MISMATCH CODING_REPORT_TOO_LARGE
CODING_REPORT_UNREADABLE CODING_RESULT_ADAPTER_MISMATCH CODING_RESULT_INVALID
COMMAND_FAILED CONFIG_DEPRECATED_THINKING CONFIG_DUPLICATE CONFIG_INVALID
CONFIG_MISSING DEPENDENCY_MERGE_CONFLICT DEPENDENCY_NOT_DONE
EXECUTION_COUNTER_INVALID EXECUTION_RECORD_MISSING
FAILED_ATTEMPT_REQUIRES_RECONCILIATION FIXTURE_ADMISSION_FAILED
FIXTURE_AGENT_RECEIPT_MISSING FIXTURE_ATTEMPT_REQUIRED FIXTURE_CLEANUP_FAILED
FIXTURE_CLEANUP_INCOMPLETE FIXTURE_CLEANUP_UNCERTAIN FIXTURE_CONFIG_INVALID
FIXTURE_ENDPOINT_INVALID FIXTURE_EXECUTION_UNAVAILABLE FIXTURE_EXPORT_MISMATCH
FIXTURE_HELPER_BOOTSTRAP_FAILED FIXTURE_HELPER_EXECUTION_FAILED
FIXTURE_HELPER_OUTPUT_FAILED FIXTURE_HOST_PERSISTENCE_FAILED
FIXTURE_IDENTITY_MISMATCH FIXTURE_INTERRUPTED FIXTURE_LOCK_REQUIRED
FIXTURE_NATIVE_EVIDENCE_AMBIGUOUS FIXTURE_NATIVE_EVIDENCE_INCOMPLETE
FIXTURE_NATIVE_EVIDENCE_MISSING FIXTURE_NATIVE_WITNESS_INCOMPLETE
FIXTURE_OPERATION_ABORTED FIXTURE_OPERATION_EXISTS FIXTURE_OPERATION_NOT_FOUND
FIXTURE_OWNERSHIP_INVALID FIXTURE_PRE_ADMISSION_RETRY
FIXTURE_PROCESS_IDENTITY_INVALID FIXTURE_PROVIDER_UNAVAILABLE
FIXTURE_PROVISION_FAILED FIXTURE_QUALIFICATION_FAILED FIXTURE_QUIESCE_FAILED
FIXTURE_READINESS_FAILED FIXTURE_RECORD_INVALID FIXTURE_RECOVERY_REQUIRED
FIXTURE_S3_TRANSPORT_FAILURE FIXTURE_SESSION_STALE FIXTURE_SOURCE_INVALID
FIXTURE_SOURCE_UNAVAILABLE FIXTURE_SPEC_INVALID FIXTURE_TIMEOUT
FIXTURE_VALIDATION_FAILED FIXTURE_VERIFICATION_FAILED FIXTURE_WORKLOAD_ACTIVE
FIXTURE_WORKLOAD_LAUNCH_FAILED FIXTURE_WORKLOAD_UNKNOWN FIXUP_FEEDBACK_MISSING
FIXUP_PLAN_NOT_APPROVED FORCE_ATTEMPT_COUNTER_INVALID FORCE_BRANCH_EXISTS
FORCE_COUNTER_INVALID FORCE_EXISTING_TARGET_PR FORCE_JOURNAL_INVALID
FORCE_JOURNAL_MISMATCH FORCE_LEGACY_STATE_UNSAFE
FORCE_PREVIOUS_REMOTE_BRANCH_PRESENT FORCE_PROCESS_UNKNOWN
FORCE_REMOTE_BRANCH_EXISTS FORCE_REQUIRES_PR FORCE_STATUS_INVALID
FORCE_TARGET_BRANCH_INVALID FORCE_TARGET_REMOTE_BRANCH_PRESENT
FORCE_UNTRACKED_PROCESS FORCE_WORKTREE_EXISTS GUIDE_CHANGED GUIDE_EMPTY
GUIDE_HISTORY_INVALID GUIDE_INVALID GUIDE_LOOKUP_INVALID GUIDE_MISSING
GUIDE_TOO_LARGE HANDOFF_DIGEST_CONFLICT HANDOFF_NAME_INVALID HANDOFF_PINS_INVALID
HANDOFF_UNPINNED HARNESS_EXECUTION_FAILED HARNESS_NOT_INSTALLED
HEAD_CHANGED_DURING_REVIEW HEAD_CHANGED_SINCE_PUBLISH INIT_CONF_UNSUPPORTED
INIT_IO_FAILED INIT_PACKAGE_CONFIG_EMPTY INIT_PACKAGE_GUIDE_EMPTY
INIT_PACKAGE_PROMPTS_MISSING INIT_PACKAGE_RESOURCE_INVALID INIT_PATH_CONFLICT
INVALID_ABORT_FLAG INVALID_INTERNAL_STAGE INVALID_RETRY_FLAG
LEGACY_FIXUP_REQUIRES_REPLAN_MIGRATION LOGGING_CLOSED MAX_ATTEMPTS_REACHED
MAX_FIXUPS_REACHED MERGE_CAPABILITY_UNAVAILABLE MERGE_EVIDENCE_AMBIGUOUS_OR_MISSING
MERGE_EVIDENCE_CONFLICT MERGE_EVIDENCE_INVALID MERGE_INTENT_INVALID
MERGE_PR_IDENTITY_INVALID MERGE_QUALIFICATION_REQUIRED MERGE_REMOTE_HEAD_CHANGED
MERGE_REPOSITORY_IDENTITY_INVALID MERGE_SQUASH_DISABLED MERGE_STATUS_UNAVAILABLE
MERGE_WORKTREE_CHANGED MISSING_ASSISTANT MISSING_SETTLED MISSING_TERMINAL_EVIDENCE
MODEL_PROBE_FAILED MODEL_PROBE_INVALID_OUTPUT MODEL_PROBE_TIMEOUT
MODEL_PROBE_UNVERIFIED MODEL_SELECTION_MISMATCH MODEL_THINKING_MISMATCH NO_CHANGE
NO_COMMITS NO_REQUIRED_CI_CONFIGURED OPERATOR_RESUME_REQUIRED
PI_ENVIRONMENT_INVALID PI_EVENT_COUNT_LIMIT PI_EVENT_TOO_LARGE PI_FAILED
PI_INPUT_FILE_CLOSE_FAILED PI_INVALID_JSONL PI_LAUNCH_FAILED
PI_MISSING_OUTPUT_STREAM PI_MODEL_SELECTION_MISMATCH PI_PROBE_ABORTED
PI_PROBE_AFTER_SETTLED PI_PROBE_ASSISTANT_NOT_SUCCESSFUL
PI_PROBE_INVALID_ABORT_FLAG PI_PROBE_INVALID_RETRY_FLAG PI_PROBE_MISSING_ASSISTANT
PI_PROBE_MISSING_SETTLED PI_PROBE_MISSING_TERMINAL_EVIDENCE PI_PROBE_RETRY_FAILED
PI_PROBE_RETRY_OR_RUN_PENDING PI_PROCESS_ID_INVALID PI_STDERR_LIMIT PI_STDOUT_LIMIT
PI_TIMEOUT PLANNING_BLOCKED PLAN_REFERENCE_INVALID PLAN_SCHEMA_INVALID
PROMPT_ADAPTER_IDENTITY_INVALID PROMPT_ARTIFACT_DIGEST_MISMATCH
PROMPT_ARTIFACT_DIRECTORY_UNSAFE PROMPT_ARTIFACT_ENCODING_INVALID
PROMPT_ARTIFACT_INVALID_SIZE PROMPT_ARTIFACT_NOT_REGULAR
PROMPT_ARTIFACT_PATH_MISMATCH PROMPT_ARTIFACT_PERMISSIONS_UNSAFE
PROMPT_ARTIFACT_PIN_INVALID PROMPT_ARTIFACT_TOO_LARGE PROMPT_ARTIFACT_UNREADABLE
PROMPT_ARTIFACT_WRITE_FAILED PROMPT_ATTEMPT_ID_INVALID PROMPT_DIRECTORY_SYMLINK
PROMPT_EXAMPLES_INVALID PROMPT_EXAMPLES_STEP_INVALID
PROMPT_HEADER_DUPLICATE_INSTRUCTION PROMPT_HEADER_INVALID_ORDER
PROMPT_HEADER_MALFORMED PROMPT_HEADER_UNKNOWN_INSTRUCTION
PROMPT_HEADER_UNTERMINATED PROMPT_INVALID_STEP_STATE PROMPT_LOOKUP_INVALID
PROMPT_MALFORMED_VARIABLE PROMPT_MANIFEST_IDENTITY_MISMATCH PROMPT_MANIFEST_INVALID
PROMPT_NOT_DIRECTORY PROMPT_NOT_REGULAR_FILE PROMPT_PAYLOAD_MISMATCH
PROMPT_PLAN_PATH_REQUIRED PROMPT_ROOTS_CONFLICT PROMPT_TOO_LARGE
PROMPT_UNKNOWN_VARIABLE PROMPT_UNREADABLE PROMPT_VARIABLES_INVALID
PROVIDER_ASSESSMENT_FAILED PROVIDER_ASSESSMENT_IDENTITY_MISMATCH
PROVIDER_ASSESSMENT_INVALID PROVIDER_BACKOFF_EXHAUSTED PROVIDER_CONNECTION_FAILED
PROVIDER_CREDIT_EXHAUSTED PROVIDER_RATE_LIMITED PROVIDER_TIMEOUT
PROVIDER_UNAVAILABLE PR_ALREADY_COMPLETED PR_AUTO_MERGE_STATUS_INVALID
PR_BASE_CHANGED_AFTER_REVIEW PR_DEPENDENCIES_UNSATISFIED PR_DEPENDENCIES_UNVERIFIED
PR_HEAD_CHANGED_AFTER_REVIEW PR_MERGED_TO_WRONG_BASE PR_NOT_OPEN_OR_MERGED
PR_NOT_VERIFIED_MERGED PR_SELECTION_FOREIGN_STATE PR_SELECTION_INVALID_ID
PR_SELECTION_INVALID_STATE PR_SELECTION_NOT_FOUND PUBLISH_AUDIT_ID_INVALID
PUBLISH_AUDIT_INVALID PUBLISH_AUDIT_PATH_INVALID PUBLISH_CHECK_EVIDENCE_INVALID
PUBLISH_CLOSED_HISTORY_CONFLICT PUBLISH_COMMIT_TREE_MISMATCH
PUBLISH_CONFIRMATION_UNAVAILABLE PUBLISH_INTENT_MISMATCH
PUBLISH_INTENT_PARENT_MISMATCH PUBLISH_LEGACY_BASELINE_INVALID
PUBLISH_LEGACY_CANDIDATE_MISMATCH PUBLISH_LEGACY_DIFF_INVALID
PUBLISH_LEGACY_HEAD_INVALID PUBLISH_LEGACY_PARENT_MISMATCH
PUBLISH_LOCAL_HEAD_CHANGED PUBLISH_LOCAL_HEAD_INVALID PUBLISH_ORIGIN_AMBIGUOUS
PUBLISH_ORIGIN_INVALID PUBLISH_ORIGIN_PUSH_MISMATCH
PUBLISH_PREVIOUS_IDENTITY_MISMATCH PUBLISH_PRIOR_HEAD_MISMATCH PUBLISH_PR_AMBIGUOUS
PUBLISH_PR_REPOSITORY_MISMATCH PUBLISH_PR_RESPONSE_INVALID
PUBLISH_REMOTE_HEAD_MISMATCH PUBLISH_REMOTE_REF_INVALID PUBLISH_REMOTE_REF_MISSING
PUBLISH_STAGED_TREE_INVALID PUBLISH_VERIFIED_CANDIDATE_CHANGED
PUBLISH_VERIFY_EVIDENCE_MISMATCH PUBLISH_VERIFY_HISTORY_INVALID
PUBLISH_VERIFY_NOT_LATEST PUBLISH_VERIFY_ORDER_INVALID
PUBLISH_VERIFY_RESULT_INVALID PUBLISH_WORKTREE_INVALID PUBLISH_WORKTREE_NOT_CLEAN
PUBLISH_WRONG_BRANCH QUALIFICATION_PUBLICATION_INTERCEPTED
QUALIFICATION_PUBLICATION_REACHED RECOVERY_ATTEMPT_ID_INVALID
RECOVERY_ATTEMPT_INVALID RECOVERY_CODING_RETRY_REFUSED
RECOVERY_FAILED_ATTEMPT_REQUIRES_RECONCILIATION RECOVERY_FIXTURE_LOCK_REQUIRED
RECOVERY_FIXTURE_RECORD_INVALID RECOVERY_LEGACY_STATE_REQUIRES_RECONCILIATION
RECOVERY_PATH_ESCAPES_WORKTREE RECOVERY_PROTOCOL_RETRY_REFUSED
RECOVERY_PROVIDER_BACKOFF_REFUSED RECOVERY_PUBLISH_PRIOR_IDENTITY_INVALID
RECOVERY_PUBLISH_WORKTREE_CHANGED RECOVERY_STAGE_INVALID RECOVERY_STATUS_INVALID
RECOVERY_TOO_MANY_CHANGED_FILES RECOVERY_UNSAFE_PATH RECOVERY_UNSUPPORTED_FILE_TYPE
RECOVERY_VERIFY_CORRECTION_REFUSED REPLAN_CI_OBSERVATION_INVALID
REPLAN_FEEDBACK_EMPTY REPLAN_FEEDBACK_HISTORY_MISSING REPLAN_FEEDBACK_INVALID
REPLAN_FEEDBACK_MISSING REPLAN_FEEDBACK_REFERENCE_INVALID
REPLAN_PREVIOUS_PLAN_MISMATCH REPLAN_REVIEWED_HEAD_CHANGED
REPLAN_REVIEW_PLAN_REFERENCE_INVALID REPO_INVALID RESUME_ADMISSIONS_INVALID
RESUME_ALREADY_ACCEPTED RESUME_ATTEMPT_INVALID RESUME_AUDIT_MISMATCH
RESUME_AUTHORIZATION_MISSING RESUME_BLOCKED_ATTEMPT_REQUIRES_RECONCILIATION
RESUME_CODING_ROADMAP_AMENDMENT_UNSUPPORTED RESUME_FEEDBACK_INVALID
RESUME_HISTORY_CONFLICT RESUME_HISTORY_INVALID RESUME_NOT_BLOCKED_PLANNING
RESUME_NOT_ELIGIBLE RESUME_OTHER_PR_ACTIVE RESUME_PLAN_STATE_INVALID
RESUME_PROCESS_NOT_CONFIRMED_EXITED RESUME_PROMPT_CONFLICT
RESUME_PROMPT_EMPTY_OR_INVALID RESUME_PROMPT_ENCODING_INVALID
RESUME_PROMPT_EVIDENCE_MISSING RESUME_PROMPT_PATH_INVALID RESUME_PROMPT_REQUIRED
RESUME_PROMPT_SIZE_INVALID RESUME_PUBLICATION_MISMATCH RESUME_RESULT_INVALID
RESUME_ROUTING_EVIDENCE_INVALID RESUME_SELECTION_INVALID
RESUME_SELECTION_STATE_INVALID RESUME_STOP_UNPROVEN RESUME_UNRECORDED_PUBLICATION
RESUME_VERIFY_CORRECTION_ADMISSION_REQUIRED RESUME_VERIFY_CORRECTION_REQUIRED
RESUME_VERIFY_CORRECTION_STAGE_INVALID RESUME_VERIFY_ROADMAP_AMENDMENT_UNSUPPORTED
RESUME_VERIFY_STOP_INVALID RESUME_WORKTREE_CHANGED RETRY_FAILED
RETRY_OR_RUN_PENDING REVIEW_ATTEMPT_REQUIRED REVIEW_BLOCKER_NOT_DEFERRED
REVIEW_BLOCKER_OTHER_PR_ACTIVE REVIEW_BLOCKER_RESPONSE_INVALID
REVIEW_BLOCKER_RESPONSE_PATH_INVALID REVIEW_BLOCKER_RESULT_INVALID
REVIEW_BLOCKER_RETURN_INVALID REVIEW_BLOCKER_SOURCE_INVALID
REVIEW_BLOCKER_WORKTREE_CHANGED REVIEW_CODING_ATTEMPT_MISMATCH
REVIEW_CODING_RESULT_INVALID REVIEW_CODING_RESULT_MISSING REVIEW_INCONSISTENT
REVIEW_SCHEMA_INVALID ROADMAP_AMENDMENT_ACTIVE_CONTRACT_CHANGED
ROADMAP_AMENDMENT_CHANGED_DURING_ADMISSION ROADMAP_AMENDMENT_CHANGED_DURING_RESUME
ROADMAP_AMENDMENT_EXPLICIT_RESUME_REQUIRED ROADMAP_AMENDMENT_HISTORY_INVALID
ROADMAP_AMENDMENT_INVALID_FIXTURE_REQUIREMENTS ROADMAP_AMENDMENT_NOT_ADDITIVE
ROADMAP_AMENDMENT_NOT_BLOCKED_PLANNING ROADMAP_AMENDMENT_NO_COMPATIBLE_CHANGE
ROADMAP_AMENDMENT_PIN_INVALID ROADMAP_AMENDMENT_PRIOR_UNAVAILABLE
ROADMAP_AMENDMENT_PRIOR_UNPROVEN ROADMAP_AMENDMENT_PR_ORDER_CHANGED
ROADMAP_AMENDMENT_SHARED_CONTRACT_CHANGED
ROADMAP_AMENDMENT_SNAPSHOT_DIGEST_MISMATCH ROADMAP_AMENDMENT_SNAPSHOT_UNSAFE
ROADMAP_AMENDMENT_STARTED_OR_EARLIER_PR_CHANGED ROADMAP_CHANGED
ROADMAP_COMPLETION_CHECKPOINT_CONFLICT ROADMAP_COMPLETION_UNVERIFIED
ROADMAP_DECOMPOSITION_CI_UNSUPPORTED ROADMAP_DECOMPOSITION_INITIAL_PLAN_REQUIRED
ROADMAP_DECOMPOSITION_NO_CHANGE ROADMAP_DECOMPOSITION_REFRESH_INVALID
ROADMAP_FUTURE_CHECKS_CHANGED_DURING_ADMISSION
ROADMAP_FUTURE_CHECKS_HISTORY_INVALID ROADMAP_FUTURE_CHECKS_NO_CHANGE
ROADMAP_FUTURE_CHECKS_PRIOR_SNAPSHOT_REQUIRED
ROADMAP_FUTURE_CHECKS_PULL_REVIEWED_BASE_REQUIRED
ROADMAP_FUTURE_CHECKS_REQUIRE_COMPLETED_PREFIX
ROADMAP_FUTURE_CHECKS_SHARED_CONTRACT_CHANGED
ROADMAP_INITIAL_CHECKS_ALREADY_ADMITTED
ROADMAP_INITIAL_CHECKS_CHANGED_DURING_ADMISSION
ROADMAP_INITIAL_CHECKS_NO_ACTIVE_CHANGE
ROADMAP_INITIAL_CHECKS_PRIOR_SNAPSHOT_REQUIRED
ROADMAP_INITIAL_CHECKS_PR_ORDER_CHANGED
ROADMAP_INITIAL_CHECKS_REQUIRE_COMPLETED_PREFIX
ROADMAP_INITIAL_CHECKS_SHARED_CONTRACT_CHANGED ROADMAP_INVALID
ROADMAP_INVALID_STATUS ROADMAP_LEGACY_V1 ROADMAP_MISSING ROADMAP_SUSPENDED
ROADMAP_SUSPENSION_CHECKPOINT_NOT_ELIGIBLE ROADMAP_SUSPENSION_HEAD_CHANGED
ROADMAP_SUSPENSION_HISTORY_INVALID ROADMAP_SUSPENSION_INSERTION_REQUIRED
ROADMAP_SUSPENSION_TARGET_INVALID ROADMAP_SUSPENSION_UNTRACKED
ROADMAP_SUSPENSION_USE_ORDINARY_RUN ROADMAP_UNSPECIFIED ROUTING_ATTEMPT_INVALID
ROUTING_DEFAULT_INCOMPLETE ROUTING_EFFORT_UNSUPPORTED ROUTING_FIELDS_INVALID
ROUTING_INVALID ROUTING_INVALID_LIMIT ROUTING_OVERRIDES_INVALID
ROUTING_OVERRIDE_INVALID ROUTING_RULE_INVALID ROUTING_THRESHOLDS_NOT_INCREASING
ROUTING_THRESHOLD_INVALID ROUTING_UNKNOWN_FIELDS ROUTING_UNSUPPORTED_ADAPTER
ROUTING_VALUE_INVALID STATE_DIR_INSIDE_REPO STEP_RESULT_CONFLICT
STRUCTURED_RESPONSE_DIRECTORY_UNSAFE STRUCTURED_RESPONSE_INVALID
STRUCTURED_RESPONSE_PATH_INVALID UNKNOWN_AFTER_INTERRUPTION UNKNOWN_ERROR
UNRECONCILED_ATTEMPT VERIFY_ARTIFACT_DIRECTORY_UNSAFE VERIFY_ARTIFACT_PATH_INVALID
VERIFY_ATTEMPT_ID_INVALID VERIFY_BLOCKER_ADMISSION_REQUIRED
VERIFY_BLOCKER_BUDGET_EXHAUSTED VERIFY_BLOCKER_CORRECTION_REQUIRED
VERIFY_BLOCKER_DUPLICATE_ADMISSION VERIFY_BLOCKER_EVIDENCE_CHANGED
VERIFY_BLOCKER_NOT_DEFERRED VERIFY_BLOCKER_REPLAN_EVIDENCE_CHANGED
VERIFY_BLOCKER_REPLAN_INVALID VERIFY_BLOCKER_RETRY_INVALID
VERIFY_BLOCKER_SOURCE_INVALID VERIFY_BLOCKER_TRANSITION_INVALID
VERIFY_CHECK_PROTOCOL_INVALID VERIFY_CHECK_UNCLASSIFIED VERIFY_CORRECTION_ADMITTED
VERIFY_ENVIRONMENT_FAILURE VERIFY_OPERATOR_CORRECTION_ADMITTED
VERIFY_RESULT_RECONCILED VERIFY_RETRY_PENDING VERIFY_RUNNER_FAILED
WORKFLOW_ENTRY_INVALID WORKFLOW_OVERRIDE_PATH_INVALID WORKFLOW_STATE_INVALID
WORKTREE_NOT_CLEAN WRONG_BRANCH
""".split())
STOP_CODE_PATTERN = re.compile(r"[A-Z][A-Z0-9_]{0,79}")


def workflow_stop_code_valid(value: object) -> bool:
    return isinstance(value, str) and value in WORKFLOW_STOP_CODES


_WORKFLOW_STOP_LINE = re.compile(
    r"STOP: ([A-Z][A-Z0-9_]{0,79})(?::.*)?"
)
_PUBLICATION_INTERCEPT_STOP_LINE = (
    "STOP: PublicationError: QUALIFICATION_PUBLICATION_INTERCEPTED"
)


def parse_workflow_stop_code(
    output: object, *, truncated: bool = False,
) -> str | None:
    """Retain exactly one complete allowlisted ``STOP:`` token from output.

    A truncated capture, multiple STOP-bearing lines, malformed prefixes,
    unknown tokens, trailing non-colon words or non-string input yield no token.
    The detail after the colon is never retained. The one exact engine-produced
    publication interception line is accepted and mapped to its allowlisted
    token; only the complete anchored line is accepted.
    """
    if truncated or not isinstance(output, str):
        return None
    stop_lines: list[str] = []
    for line in output.splitlines():
        stripped = line.strip()
        if "STOP:" in line:
            stop_lines.append(stripped)
    if len(stop_lines) != 1:
        return None
    candidate = stop_lines[0]
    if not candidate.startswith("STOP:") or candidate.count("STOP:") != 1:
        return None
    if candidate == _PUBLICATION_INTERCEPT_STOP_LINE:
        token = "QUALIFICATION_PUBLICATION_INTERCEPTED"
        return token if token in WORKFLOW_STOP_CODES else None
    match = _WORKFLOW_STOP_LINE.fullmatch(candidate)
    if match is None:
        return None
    token = match.group(1)
    return token if token in WORKFLOW_STOP_CODES else None


PUBLIC_WORKFLOW_CORRELATION_STATUSES = frozenset({
    "CURRENT", "STALE", "ABSENT", "INVALID",
})
PUBLIC_WORKFLOW_FAILURE_KEYS = frozenset({
    "correlation_status",
    "workflow_stage",
    "attempt_id",
    "stop_code",
    "step_stage",
    "step_verdict",
})
PUBLIC_WORKFLOW_FAILURE_INVALID = {
    "correlation_status": "INVALID",
    "workflow_stage": None,
    "attempt_id": None,
    "stop_code": None,
    "step_stage": None,
    "step_verdict": None,
}

# Standalone reporters cannot import the candidate package. Keep this vocabulary
# synchronized with ProbeFailureReason via the deterministic schema test.
PROBE_FAILURE_REASONS = frozenset("""
UNSPECIFIED LAUNCH_FAILED TIMEOUT OUTPUT_LIMIT CAPTURE_IO QUIESCENCE_UNPROVEN
NONZERO_EXIT INVALID_UTF8 INVALID_STREAM INVALID_MARKER INVALID_TOOL_EVENTS
NO_TOOL_EXECUTION MULTIPLE_TOOL_EXECUTIONS COMMAND_MISMATCH TOOL_FAILED
INVALID_TOOL_RESULT INVALID_ASSISTANT_RESULT INVALID_TERMINAL
""".split())


def _valid_execution_failure(value: object) -> bool:
    if not isinstance(value, dict) or set(value) != {
        "execution_status", "failure_category", "error_code", "reason_code", "probe",
    }:
        return False
    if value["execution_status"] != "FAILED" or value["failure_category"] not in (
        "CONFIGURATION", "ENVIRONMENT", "PROTOCOL", "RECOVERY",
    ):
        return False
    code, reason = value["error_code"], value["reason_code"]
    if not workflow_stop_code_valid(code) and code != "UNCLASSIFIED_EXCEPTION":
        return False
    if reason is not None and not workflow_stop_code_valid(reason):
        return False
    probe = value["probe"]
    if probe is None:
        return True
    return (
        isinstance(probe, dict) and set(probe) == {"target_index", "reason"}
        and type(probe["target_index"]) is int and 1 <= probe["target_index"] <= 2
        and isinstance(probe["reason"], str) and probe["reason"] in PROBE_FAILURE_REASONS
        and code == reason and code in (
            "FIXTURE_QUALIFICATION_FAILED", "FIXTURE_TIMEOUT",
            "FIXTURE_WORKLOAD_UNKNOWN", "FIXTURE_CLEANUP_INCOMPLETE",
        )
    )


def execution_failure_summary(failure: dict | None) -> str:
    if failure is None:
        return ""
    summary = (
        f",execution_status={failure['execution_status']},failure_category={failure['failure_category']}"
        f",error_code={failure['error_code']},reason_code={failure['reason_code']}"
    )
    probe = failure["probe"]
    if probe is not None:
        summary += f",probe_target={probe['target_index']},probe_reason={probe['reason']}"
    return summary


# This reporter also runs under the system Python without Codegrinder installed.
NO_CHANGE_SIGNALS = frozenset({
    "UNKNOWN", "MISSING_DIRECTORY", "PATH_NOT_FOUND", "PERMISSION_DENIED", "READ_ONLY",
    "COMMAND_NOT_FOUND", "DISK_FULL", "TIMEOUT", "CONNECTION_REFUSED", "PATCH_FAILED",
})
_NO_CHANGE_FIELDS = ("coding_attempt_id", "adapter", "tool_calls", "failed_tools", "report_signal", "source_parent")
_TOOL_FIELDS = ("tool", "exit_code", "tool_signal")


def _valid_tool_failure(data: object, adapter: str) -> bool:
    if not isinstance(data, dict) or set(data) != set(_TOOL_FIELDS):
        return False
    code = data["exit_code"]
    return (
        data["tool"] in (("COMMAND", "FILE_CHANGE", "MCP") if adapter == "codex"
                         else ("COMMAND", "FILE_CHANGE", "READ", "OTHER"))
        and (code is None or (type(code) is int and -128 <= code <= 255))
        and isinstance(data["tool_signal"], str) and data["tool_signal"] in NO_CHANGE_SIGNALS
    )


def _valid_no_change(data: object, attempt: str) -> bool:
    if not isinstance(data, dict) or set(data) != set(_NO_CHANGE_FIELDS) | {"failures"}:
        return False
    if not re.fullmatch(r"P1-[0-9]{8}", attempt) or int(attempt[3:]) < 2:
        return False
    return (
        data["coding_attempt_id"] == f"P1-{int(attempt[3:]) - 1:08d}"
        and data["source_parent"] in ("ABSENT", "DIRECTORY", "UNKNOWN")
        and data["adapter"] in ("pi", "codex")
        and type(data["tool_calls"]) is int and type(data["failed_tools"]) is int
        and 0 < data["failed_tools"] <= data["tool_calls"] <= 20_000
        and isinstance(data["report_signal"], str) and data["report_signal"] in NO_CHANGE_SIGNALS
        and isinstance(data["failures"], list) and len(data["failures"]) == min(4, data["failed_tools"])
        and all(_valid_tool_failure(row, data["adapter"]) for row in data["failures"])
    )


def no_change_summary(data: dict | None) -> str:
    if data is None:
        return ""
    summary = ",no_change=" + ",".join(f"{k}={data[k]}" for k in _NO_CHANGE_FIELDS)
    for row in data["failures"]:
        summary += "," + ",".join(f"{k}={row[k]}" for k in _TOOL_FIELDS)
    return summary


def validate_public_workflow_failure(value: object) -> dict[str, object] | None:
    if not isinstance(value, dict) or set(value) not in (
        PUBLIC_WORKFLOW_FAILURE_KEYS, PUBLIC_WORKFLOW_FAILURE_KEYS | {"execution_failure"},
        PUBLIC_WORKFLOW_FAILURE_KEYS | {"no_change"},
    ):
        return None
    correlation = value["correlation_status"]
    if not isinstance(correlation, str) or correlation not in PUBLIC_WORKFLOW_CORRELATION_STATUSES:
        return None
    stage = value["workflow_stage"]
    if stage is not None and (
        not isinstance(stage, str) or stage not in WORKFLOW_STAGE_VALUES
    ):
        return None
    attempt_id = value["attempt_id"]
    stop_code = value["stop_code"]
    step_stage = value["step_stage"]
    step_verdict = value["step_verdict"]
    if "no_change" in value and (
        correlation != "CURRENT" or stage != "STOPPED" or stop_code != "NO_CHANGE"
        or step_stage != "VERIFY" or step_verdict is not None or not isinstance(attempt_id, str)
        or not _valid_no_change(value["no_change"], attempt_id)
    ):
        return None
    if "execution_failure" in value and (
        correlation != "CURRENT" or step_stage not in ("CODE", "CODE_FIXUP")
        or step_verdict is not None or not _valid_execution_failure(value["execution_failure"])
    ):
        return None
    if stop_code is not None and not workflow_stop_code_valid(stop_code):
        return None
    if correlation != "CURRENT":
        if any(item is not None for item in (attempt_id, step_stage, step_verdict)):
            return None
        return {
            "correlation_status": correlation,
            "workflow_stage": stage,
            "attempt_id": None,
            "stop_code": stop_code,
            "step_stage": None,
            "step_verdict": None,
        }
    if not workflow_attempt_id_valid(attempt_id):
        return None
    if step_stage is not None and (
        not isinstance(step_stage, str) or step_stage not in WORKFLOW_STAGES
    ):
        return None
    if step_verdict is not None and (
        not isinstance(step_verdict, str)
        or STOP_CODE_PATTERN.fullmatch(step_verdict) is None
    ):
        return None
    if step_verdict is not None and step_stage is None:
        return None
    return dict(value)


PUBLIC_CHECK_OBSERVATION_STATUSES = frozenset({
    "VALID", "INCOMPLETE", "ABSENT", "INVALID",
})
PUBLIC_CHECK_OBSERVATION_KEYS = frozenset({
    "status", "index", "exit_code", "classification", "reason",
    "report_outcome", "report_reason_code",
})
PUBLIC_CHECK_CLASSIFICATIONS = frozenset({
    "PASS", "NEGATIVE", "ENVIRONMENT", "UNKNOWN",
})
PUBLIC_CHECK_REASONS = frozenset({
    "CHECK_PASSED",
    "CHECK_FAILED",
    "COVERAGE_BELOW_THRESHOLD",
    "VERIFY_ENVIRONMENT_FAILURE",
    "VERIFY_CHECK_UNCLASSIFIED",
    "VERIFY_RUNNER_FAILED",
})
PUBLIC_CHECK_REPORT_OUTCOMES = frozenset({
    "PASS", "TEST_FAILURE", "ENVIRONMENT_FAILURE", "UNKNOWN",
})
PUBLIC_CHECK_OBSERVATION_INVALID = {
    "status": "INVALID",
    "index": None,
    "exit_code": None,
    "classification": None,
    "reason": None,
    "report_outcome": None,
    "report_reason_code": None,
}


def validate_public_check_observation(value: object) -> dict[str, object] | None:
    if not isinstance(value, dict) or set(value) != PUBLIC_CHECK_OBSERVATION_KEYS:
        return None
    status = value["status"]
    if status not in PUBLIC_CHECK_OBSERVATION_STATUSES:
        return None
    index = value["index"]
    if index is not None and (
        type(index) is not int or not 0 <= index <= 10_000
    ):
        return None
    exit_code = value["exit_code"]
    if exit_code is not None and (
        type(exit_code) is not int or not -255 <= exit_code <= 255
    ):
        return None
    classification = value["classification"]
    if classification is not None and (
        not isinstance(classification, str)
        or classification not in PUBLIC_CHECK_CLASSIFICATIONS
    ):
        return None
    reason = value["reason"]
    if reason is not None and (
        not isinstance(reason, str) or reason not in PUBLIC_CHECK_REASONS
    ):
        return None
    report_outcome = value["report_outcome"]
    if report_outcome is not None and (
        not isinstance(report_outcome, str)
        or report_outcome not in PUBLIC_CHECK_REPORT_OUTCOMES
    ):
        return None
    report_reason = value["report_reason_code"]
    if report_reason is not None and (
        not isinstance(report_reason, str)
        or STOP_CODE_PATTERN.fullmatch(report_reason) is None
    ):
        return None
    if status == "VALID":
        if index != 0 or type(exit_code) is not int:
            return None
        if classification is None or reason is None:
            return None
        if (report_outcome is None) != (report_reason is None):
            return None
        if classification == "PASS" and exit_code != 0:
            return None
        if report_outcome is not None:
            expected_classification = {
                "PASS": "PASS",
                "TEST_FAILURE": "NEGATIVE",
                "ENVIRONMENT_FAILURE": "ENVIRONMENT",
                "UNKNOWN": "UNKNOWN",
            }[report_outcome]
            if classification != expected_classification:
                return None
            if report_outcome == "PASS" and exit_code != 0:
                return None
            if report_outcome in ("TEST_FAILURE", "UNKNOWN") and not 1 <= exit_code <= 123:
                return None
            if report_outcome == "ENVIRONMENT_FAILURE" and exit_code == 0:
                return None
    elif status == "INCOMPLETE":
        if index not in (None, 0) or exit_code is not None:
            return None
        if report_outcome is not None or report_reason is not None:
            return None
        if (classification is None) != (reason is None):
            return None
        if classification == "PASS":
            return None
    else:
        if any(
            item is not None
            for item in (
                index, exit_code, classification, reason,
                report_outcome, report_reason,
            )
        ):
            return None
    return {
        "status": status,
        "index": index,
        "exit_code": exit_code,
        "classification": classification,
        "reason": reason,
        "report_outcome": report_outcome,
        "report_reason_code": report_reason,
    }

# Bounded launch-wait observation codes safe to retain for an exited workflow
# child. Dynamic suffixes are limited to the documented stage/phase/state sets.
WORKFLOW_OBSERVATION_UNCLASSIFIED = "UNCLASSIFIED"
WORKFLOW_LAUNCH_BASE_OBSERVATIONS = frozenset({
    "marker-missing",
    "marker-invalid",
    "marker-insecure",
    "marker-duplicate",
    "state-missing",
    "state-invalid",
    "attempt-missing",
    "attempt-invalid",
    "attempt-mismatch",
    "process-invalid",
    "operation-invalid",
    "operation-missing",
    "operation-identity-mismatch",
    "operation-workload-mismatch",
})
WORKFLOW_LAUNCH_STATES = frozenset({"NOT_STARTED", "LAUNCHING", "LAUNCHED"})
WORKFLOW_LAUNCH_PROCESS_CODES = frozenset({
    "process-active", "process-exited", "process-unknown",
})


def workflow_observation_valid(value: object) -> bool:
    if not isinstance(value, str) or not value or len(value) > 80:
        return False
    if value in WORKFLOW_LAUNCH_BASE_OBSERVATIONS:
        return True
    if value in WORKFLOW_LAUNCH_PROCESS_CODES:
        return True
    for prefix, allowed in (
        ("attempt-stage:", WORKFLOW_STAGES),
        ("operation-phase:", FIXTURE_PHASES),
        ("attempt-launch:", WORKFLOW_LAUNCH_STATES),
    ):
        if value.startswith(prefix):
            return value[len(prefix):] in allowed
    return False


def normalize_workflow_observation(value: object) -> str:
    if workflow_observation_valid(value):
        assert isinstance(value, str)
        return value
    return WORKFLOW_OBSERVATION_UNCLASSIFIED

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
NATIVE_EVIDENCE_OPTIONAL_KEYS = frozenset({"command_shape"})
NATIVE_COMMAND_SHAPE_KEYS = frozenset({
    "expected_path_references",
    "interpreter_exact",
    "nonce_literal_present",
    "nonce_separate_argument",
    "extra_shell_syntax",
    "terminal_seen",
    "frame_parseable_completed",
})
NATIVE_COMMAND_SHAPE_BOOLEAN_KEYS = (
    "interpreter_exact",
    "nonce_literal_present",
    "nonce_separate_argument",
    "extra_shell_syntax",
    "terminal_seen",
    "frame_parseable_completed",
)
NATIVE_EXPECTED_PATH_REFERENCES = frozenset({
    "NONE", "ONE", "MULTIPLE", "UNKNOWN",
})


def validate_native_command_shape(value: object) -> dict[str, object] | None:
    """Validate the bounded shape-only observation for rejected native calls."""
    if not isinstance(value, dict) or set(value) != NATIVE_COMMAND_SHAPE_KEYS:
        return None
    references = value["expected_path_references"]
    if (
        not isinstance(references, str)
        or references not in NATIVE_EXPECTED_PATH_REFERENCES
    ):
        return None
    flags: dict[str, bool | None] = {}
    for key in NATIVE_COMMAND_SHAPE_BOOLEAN_KEYS:
        item = value[key]
        if item is not None and type(item) is not bool:
            return None
        flags[key] = item
    if references != "ONE":
        if any(item is not None for item in flags.values()):
            return None
    else:
        if any(type(item) is not bool for item in flags.values()):
            return None
        if (
            flags["nonce_separate_argument"] is True
            and flags["nonce_literal_present"] is not True
        ):
            return None
        if (
            flags["frame_parseable_completed"] is True
            and flags["terminal_seen"] is not True
        ):
            return None
    return {
        "expected_path_references": references,
        **flags,
    }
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


# ---------------------------------------------------------------------------
# Bounded R14 Podman-observation failure context (FIXTURE-07-B diagnostic)
# ---------------------------------------------------------------------------
# These sets mirror the fixed vocabulary of codegrinder.podman_audit without
# importing the runtime package into the stdlib-only reporter schema.
R14_STAGE_VALUES = frozenset({"BASELINE", "FINAL", "UNKNOWN"})
R14_RUNTIME_VALUES = frozenset({
    "AVAILABLE", "ABSENT", "UNSUPPORTED", "NON_ROOTLESS", "FAILED",
    "INACCESSIBLE", "PARTIAL", "TRUNCATED", "UNKNOWN",
})
R14_COVERAGE_VALUES = frozenset({
    "COMPLETE", "PARTIAL", "UNAVAILABLE", "NOT_APPLICABLE", "UNKNOWN",
})
R14_PHASE_NAMES = (
    "version",
    "info",
    "containers",
    "container_inspect",
    "networks",
    "volumes",
)
R14_PHASE_NAME_VALUES = frozenset(R14_PHASE_NAMES)
R14_PHASE_STATUS_VALUES = frozenset({
    "OK", "PARTIAL", "FAILED", "INACCESSIBLE", "TRUNCATED", "SKIPPED",
    "NOT_APPLICABLE", "UNAVAILABLE", "UNKNOWN",
})
R14_CONTRACT_REASON_CODES = frozenset({
    "ELAPSED_LIMIT",
    "AGGREGATE_BYTE_LIMIT",
    "COMMAND_BYTE_LIMIT",
    "OUTPUT_BYTE_LIMIT",
    "COMMAND_LAUNCH_FAILED",
    "COMMAND_PERMISSION_DENIED",
    "COMMAND_TIMEOUT",
    "COMMAND_NONZERO",
    "COMMAND_FAILED",
    "MALFORMED_OUTPUT",
    "UNSUPPORTED_VERSION",
    "NON_ROOTLESS",
    "DUPLICATE_ID",
    "CONTRADICTORY_ID",
    "INVALID_ID",
    "MALFORMED_RECORD",
    "INVALID_PID",
    "MISSING_PID",
    "INVALID_CONTAINER_STATE",
    "MISSING_NETWORK_FIELDS",
    "NETWORK_MEMBERSHIP_MALFORMED",
    "NETWORK_UNRESOLVED",
    "STALE_NETWORK_ID",
    "NETWORK_CONTRADICTION",
    "DUPLICATE_NETWORK_NAME",
    "MISSING_MOUNT_FIELDS",
    "VOLUME_MOUNT_MALFORMED",
    "VOLUME_NOT_LISTED",
    "CONTAINER_RECORD_LIMIT",
    "NETWORK_RECORD_LIMIT",
    "VOLUME_RECORD_LIMIT",
    "HELPER_RECORD_LIMIT",
    "LINK_LIMIT",
    "INSPECT_FAILED",
    "INSPECT_INACCESSIBLE",
    "INSPECT_TRUNCATED",
    "INSPECT_MALFORMED",
    "PID_NOT_OBSERVED",
    "PID_AMBIGUOUS",
    "LINUX_RELATIONSHIPS_INCOMPLETE",
    "PROCESS_RELATIONSHIP_AMBIGUOUS",
    "VOLUME_WEAK_IDENTITY",
    "EXECUTABLE_RESOLVE_FAILED",
    "OTHER",
})
R14_REASON_CODES = R14_CONTRACT_REASON_CODES | frozenset({"UNKNOWN"})
R14_TARGET_CODES = frozenset({
    "UNKNOWN",
    "OBSERVATION_INVALID",
    "RUNTIME_NOT_ADMISSIBLE",
    "COVERAGE_NOT_ADMISSIBLE",
    "PHASE_NOT_OK",
    "NON_RELATIONSHIP_OMISSION",
    "OBSERVATION_INCONSISTENT",
    "TARGET_ID_INVALID",
    "CONTROL_RECORD_MISSING",
    "CONTROL_RECORD_NOT_UNIQUE",
    "CONTROL_NOT_PREEXISTING",
    "CONTROL_NOT_SURVIVING",
    "SERVICE_RECORD_MISSING",
    "SERVICE_RECORD_NOT_UNIQUE",
    "SERVICE_NOT_NEWLY_OBSERVED",
    "NETWORK_TARGET_RECORD_MISSING",
    "NETWORK_TARGET_MEMBERSHIP_MISSING",
    "NETWORK_TARGET_LINK_MISSING",
    "NETWORK_TARGET_UNRESOLVED",
    "VOLUME_TARGET_RECORD_MISSING",
    "VOLUME_TARGET_MOUNT_MISSING",
    "VOLUME_TARGET_LINK_MISSING",
    "VOLUME_TARGET_UNRESOLVED",
    "PROCESS_LINK_MISSING",
    "PROCESS_LINK_DUPLICATE",
    "PROCESS_LINK_MISMATCH",
    "PROCESS_LINK_UNEXPECTED",
    "FORBIDDEN_ACTION_FIELD",
    "INCONCLUSIVE_OBSERVATION",
    "PREREQUISITE_FAILED",
})
R14_CONTEXT_KEYS = frozenset({
    "stage", "runtime", "coverage", "phase", "phase_status",
    "reason_code", "target_code", "omissions",
})
R14_OMISSION_KEYS = frozenset({"reason_code", "count"})
MAX_R14_OMISSIONS = 32
MAX_R14_OMISSION_COUNT = 1_000_000_000
R14_CONTEXT_UNAVAILABLE = {
    "stage": "UNKNOWN",
    "runtime": "UNKNOWN",
    "coverage": "UNKNOWN",
    "phase": None,
    "phase_status": None,
    "reason_code": None,
    "target_code": None,
    "omissions": [],
}


def validate_r14_context(value: object) -> dict[str, object] | None:
    """Validate one bounded, allowlisted R14 failure-context record."""
    if not isinstance(value, dict) or set(value) != R14_CONTEXT_KEYS:
        return None
    stage = value["stage"]
    runtime = value["runtime"]
    coverage = value["coverage"]
    phase = value["phase"]
    phase_status = value["phase_status"]
    reason_code = value["reason_code"]
    target_code = value["target_code"]
    if stage not in R14_STAGE_VALUES or runtime not in R14_RUNTIME_VALUES:
        return None
    if coverage not in R14_COVERAGE_VALUES:
        return None
    if phase is not None and (
        not isinstance(phase, str) or phase not in R14_PHASE_NAME_VALUES
    ):
        return None
    if phase_status is not None and (
        not isinstance(phase_status, str)
        or phase_status not in R14_PHASE_STATUS_VALUES
    ):
        return None
    if reason_code is not None and (
        not isinstance(reason_code, str)
        or reason_code not in R14_REASON_CODES
    ):
        return None
    if target_code is not None and (
        not isinstance(target_code, str)
        or target_code not in R14_TARGET_CODES
    ):
        return None
    raw_omissions = value["omissions"]
    if (
        not isinstance(raw_omissions, list)
        or len(raw_omissions) > MAX_R14_OMISSIONS
    ):
        return None
    omissions: list[dict[str, object]] = []
    codes: list[str] = []
    for entry in raw_omissions:
        if not isinstance(entry, dict) or set(entry) != R14_OMISSION_KEYS:
            return None
        code = entry["reason_code"]
        count = entry["count"]
        if not isinstance(code, str) or code not in R14_REASON_CODES:
            return None
        if type(count) is not int or not 1 <= count <= MAX_R14_OMISSION_COUNT:
            return None
        codes.append(code)
        omissions.append({"reason_code": code, "count": count})
    if codes != sorted(set(codes)):
        return None
    return {
        "stage": stage,
        "runtime": runtime,
        "coverage": coverage,
        "phase": phase,
        "phase_status": phase_status,
        "reason_code": reason_code,
        "target_code": target_code,
        "omissions": omissions,
    }


def normalize_r14_context(value: object) -> dict[str, object]:
    """Project untrusted R14 context onto fixed enums or UNKNOWN sentinels."""
    if not isinstance(value, dict):
        return {**R14_CONTEXT_UNAVAILABLE, "omissions": []}

    def pick(key: str, allowed: frozenset[str], *, nullable: bool = False):
        raw = value.get(key)
        if raw is None and nullable:
            return None
        if isinstance(raw, str) and raw in allowed:
            return raw
        return "UNKNOWN"

    stage = pick("stage", R14_STAGE_VALUES)
    runtime = pick("runtime", R14_RUNTIME_VALUES)
    coverage = pick("coverage", R14_COVERAGE_VALUES)
    raw_phase = value.get("phase")
    phase = (
        raw_phase
        if isinstance(raw_phase, str) and raw_phase in R14_PHASE_NAME_VALUES
        else None
    )
    phase_status = pick(
        "phase_status", R14_PHASE_STATUS_VALUES, nullable=True,
    )
    reason_code = pick("reason_code", R14_REASON_CODES, nullable=True)
    target_code = pick("target_code", R14_TARGET_CODES, nullable=True)
    raw_omissions = value.get("omissions")
    counts: dict[str, int] = {}
    if isinstance(raw_omissions, list):
        for entry in raw_omissions[:MAX_R14_OMISSIONS]:
            if not isinstance(entry, dict):
                continue
            code = entry.get("reason_code")
            if not isinstance(code, str) or code not in R14_REASON_CODES:
                code = "UNKNOWN"
            count = entry.get("count")
            if type(count) is not int or count < 1:
                continue
            count = min(count, MAX_R14_OMISSION_COUNT)
            prior = counts.get(code, 0)
            counts[code] = min(prior + count, MAX_R14_OMISSION_COUNT)
    omissions = [
        {"reason_code": code, "count": counts[code]}
        for code in sorted(counts)[:MAX_R14_OMISSIONS]
    ]
    return {
        "stage": stage,
        "runtime": runtime,
        "coverage": coverage,
        "phase": phase,
        "phase_status": phase_status,
        "reason_code": reason_code,
        "target_code": target_code,
        "omissions": omissions,
    }


# ---------------------------------------------------------------------------
# Bounded R14 failure aggregation (FIXTURE-07-B cleanup diagnostics)
# ---------------------------------------------------------------------------
R14_FAILURE_STAGE_VALUES = frozenset({
    "CONTROL_SETUP", "BASELINE", "SERVICE_SETUP", "FINAL",
    "INJECTED_FAILURE", "UNKNOWN",
})
R14_FAILURE_KIND_VALUES = frozenset({
    "PREREQUISITE", "ASSERTION", "INCONCLUSIVE", "TEARDOWN",
    "OTHER", "UNKNOWN",
})
R14_CLEANUP_HARNESS_VALUES = frozenset({"SERVICE", "CONTROL", "UNKNOWN"})
R14_CLEANUP_CONTEXT_VALUES = TEARDOWN_CONTEXTS | frozenset({"UNKNOWN"})
R14_SETUP_POINTS = (
    "NETWORK_CREATE",
    "NETWORK_PROOF",
    "VOLUME_CREATE",
    "VOLUME_PROOF",
    "IMAGE_INSPECT",
    "IMAGE_ID",
    "CONTAINER_CREATE",
    "CREATE_ACK",
    "CONTAINER_INSPECT",
    "CONTAINER_ID",
    "CONTAINER_NAME",
    "CREATE_ID",
    "CONTAINER_PROOF",
    "CONTAINER_START",
    "HEALTH",
    "S3_READY",
)
R14_SETUP_CAUSES = (
    "COMMAND_LAUNCH",
    "COMMAND_TIMEOUT",
    "COMMAND_SIGNALED",
    "COMMAND_NONZERO",
    "MALFORMED_OUTPUT",
    "IDENTITY_MISMATCH",
    "PROOF_UNAVAILABLE",
    "UNRESOLVED",
)
R14_SETUP_CODE_VALUES = frozenset(
    f"R14_SETUP_{point}_{cause}"
    for point in R14_SETUP_POINTS
    for cause in R14_SETUP_CAUSES
)
R14_AGGREGATE_CODE_VALUES = (
    FIXTURE_ERROR_CODES
    | R14_REASON_CODES
    | R14_TARGET_CODES
    | TEARDOWN_CAUSE_CODES
    | R14_SETUP_CODE_VALUES
)
R14_PRECEDING_KEYS = frozenset({"stage", "failure_kind", "code"})
R14_CLEANUP_FAILURE_KEYS = frozenset({
    "harness", "context", "resource_kind", "cause_code",
})
R14_AGGREGATE_KEYS = frozenset({"preceding", "cleanup_failures"})
MAX_R14_CLEANUP_FAILURES = 2
_R14_AGGREGATE_SCAN_LIMIT = 8
_R14_HARNESS_ORDER = {"SERVICE": 0, "CONTROL": 1, "UNKNOWN": 2}
R14_AGGREGATE_UNAVAILABLE = {
    "preceding": None,
    "cleanup_failures": [],
}


def _validate_r14_preceding(value: object) -> dict[str, object] | None:
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) != R14_PRECEDING_KEYS:
        return None
    stage = value["stage"]
    failure_kind = value["failure_kind"]
    code = value["code"]
    if stage not in R14_FAILURE_STAGE_VALUES:
        return None
    if failure_kind not in R14_FAILURE_KIND_VALUES:
        return None
    if code is not None and (
        not isinstance(code, str) or code not in R14_AGGREGATE_CODE_VALUES
    ):
        return None
    return {"stage": stage, "failure_kind": failure_kind, "code": code}


def _validate_r14_cleanup_failure(value: object) -> dict[str, object] | None:
    if not isinstance(value, dict) or set(value) != R14_CLEANUP_FAILURE_KEYS:
        return None
    harness = value["harness"]
    context = value["context"]
    resource_kind = value["resource_kind"]
    cause_code = value["cause_code"]
    if harness not in R14_CLEANUP_HARNESS_VALUES:
        return None
    if context not in R14_CLEANUP_CONTEXT_VALUES:
        return None
    if resource_kind not in TEARDOWN_RESOURCE_KINDS:
        return None
    if cause_code not in TEARDOWN_CAUSE_CODES:
        return None
    return {
        "harness": harness,
        "context": context,
        "resource_kind": resource_kind,
        "cause_code": cause_code,
    }


def validate_r14_aggregate(value: object) -> dict[str, object] | None:
    """Validate one bounded R14 preceding-failure/cleanup aggregation."""
    if not isinstance(value, dict) or set(value) != R14_AGGREGATE_KEYS:
        return None
    preceding = _validate_r14_preceding(value["preceding"])
    if value["preceding"] is not None and preceding is None:
        return None
    raw_cleanup = value["cleanup_failures"]
    if (
        not isinstance(raw_cleanup, list)
        or len(raw_cleanup) > MAX_R14_CLEANUP_FAILURES
    ):
        return None
    cleanup: list[dict[str, object]] = []
    seen: set[str] = set()
    last_rank = -1
    for entry in raw_cleanup:
        normalized = _validate_r14_cleanup_failure(entry)
        if normalized is None:
            return None
        harness = str(normalized["harness"])
        rank = _R14_HARNESS_ORDER[harness]
        if harness in seen or rank < last_rank:
            return None
        seen.add(harness)
        last_rank = rank
        cleanup.append(normalized)
    return {"preceding": preceding, "cleanup_failures": cleanup}


def _normalize_r14_preceding(value: object) -> dict[str, object] | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        return {"stage": "UNKNOWN", "failure_kind": "UNKNOWN", "code": None}
    stage = value.get("stage")
    if not isinstance(stage, str) or stage not in R14_FAILURE_STAGE_VALUES:
        stage = "UNKNOWN"
    failure_kind = value.get("failure_kind")
    if (
        not isinstance(failure_kind, str)
        or failure_kind not in R14_FAILURE_KIND_VALUES
    ):
        failure_kind = "UNKNOWN"
    code = value.get("code")
    if code is None:
        normalized_code: str | None = None
    elif isinstance(code, str) and code in R14_AGGREGATE_CODE_VALUES:
        normalized_code = code
    else:
        normalized_code = "UNRESOLVED"
    return {
        "stage": stage,
        "failure_kind": failure_kind,
        "code": normalized_code,
    }


def _normalize_r14_cleanup_failure(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        return {
            "harness": "UNKNOWN",
            "context": "UNKNOWN",
            "resource_kind": "UNKNOWN",
            "cause_code": "UNRESOLVED",
        }
    harness = value.get("harness")
    if (
        not isinstance(harness, str)
        or harness not in R14_CLEANUP_HARNESS_VALUES
    ):
        harness = "UNKNOWN"
    context = value.get("context")
    if (
        not isinstance(context, str)
        or context not in R14_CLEANUP_CONTEXT_VALUES
    ):
        context = "UNKNOWN"
    resource_kind = value.get("resource_kind")
    if (
        not isinstance(resource_kind, str)
        or resource_kind not in TEARDOWN_RESOURCE_KINDS
    ):
        resource_kind = "UNKNOWN"
    cause_code = value.get("cause_code")
    if (
        not isinstance(cause_code, str)
        or cause_code not in TEARDOWN_CAUSE_CODES
    ):
        cause_code = "UNRESOLVED"
    return {
        "harness": harness,
        "context": context,
        "resource_kind": resource_kind,
        "cause_code": cause_code,
    }


def normalize_r14_aggregate(value: object) -> dict[str, object]:
    """Project untrusted R14 failure aggregation onto fixed bounded enums."""
    if not isinstance(value, dict):
        return {
            "preceding": {
                "stage": "UNKNOWN",
                "failure_kind": "UNKNOWN",
                "code": None,
            },
            "cleanup_failures": [],
        }
    raw_preceding = value.get("preceding")
    preceding = _normalize_r14_preceding(raw_preceding)
    raw_cleanup = value.get("cleanup_failures")
    normalized: list[dict[str, object]] = []
    if isinstance(raw_cleanup, list):
        for entry in raw_cleanup[:_R14_AGGREGATE_SCAN_LIMIT]:
            candidate = _normalize_r14_cleanup_failure(entry)
            if any(
                item["harness"] == candidate["harness"]
                for item in normalized
            ):
                continue
            normalized.append(candidate)
    else:
        normalized.append(_normalize_r14_cleanup_failure(None))
    normalized.sort(
        key=lambda entry: _R14_HARNESS_ORDER[str(entry["harness"])],
    )
    return {
        "preceding": preceding,
        "cleanup_failures": normalized[:MAX_R14_CLEANUP_FAILURES],
    }


# ---------------------------------------------------------------------------
# Current public-invocation observation schema (FIXTURE-06-C diagnostic)
# ---------------------------------------------------------------------------

PUBLIC_INVOCATION_VERSION = 1
PUBLIC_INVOCATION_CASES = {
    "P25": ("CRASH_CONTINUATION", "RUN"),
    "P28": ("WORKFLOW_CANCELLATION", "RUN"),
}
PUBLIC_INVOCATION_INVOCATION_ID = re.compile(r"[0-9a-f]{32}")
PUBLIC_INVOCATION_SHA256 = re.compile(r"[0-9a-f]{64}")
PUBLIC_INVOCATION_ATTEMPT_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,23}")
PUBLIC_INVOCATION_TOKEN = re.compile(r"[A-Z][A-Z0-9_]{0,39}")
PUBLIC_INVOCATION_EVENT_NAME = re.compile(r"[A-Z][A-Z0-9_]{0,32}")
PUBLIC_INVOCATION_EVENT_KINDS = frozenset({
    "EMIT", "ADMISSION", "TRANSITION", "OPERATION_WRITE",
})
PUBLIC_INVOCATION_FIXTURE_ID = re.compile(r"[a-z][a-z0-9-]{0,23}")
PUBLIC_INVOCATION_STATES = frozenset({
    "ABSENT", "PRESENT", "INVALID", "UNAVAILABLE",
})
PUBLIC_INVOCATION_ATTEMPT_STATUSES = frozenset({
    "RUNNING", "SUCCEEDED", "FAILED", "INTERRUPTED", "RECOVERED", "UNKNOWN",
})
PUBLIC_INVOCATION_LAUNCH_STATES = frozenset({
    "NOT_STARTED", "LAUNCHING", "LAUNCHED", "UNKNOWN",
})
PUBLIC_INVOCATION_AUDIT_STATUSES = frozenset({
    "MATCH", "MISSING", "INVALID", "ABSENT", "UNAVAILABLE",
})
PUBLIC_INVOCATION_OPERATION_STATUSES = frozenset({
    "MATCH", "MISSING", "INVALID", "ABSENT", "UNAVAILABLE",
})
PUBLIC_INVOCATION_MATCH_VALUES = frozenset({
    "MATCH", "MISMATCH", "UNAVAILABLE",
})
PUBLIC_INVOCATION_CONTEXT_VALUES = frozenset({
    "MATCH", "MISMATCH", "NOT_CONSTRUCTED", "UNAVAILABLE",
})
PUBLIC_INVOCATION_MISMATCH_VALUES = frozenset({
    "NONE", "NOT_APPLICABLE", "REPOSITORY", "ROADMAP", "STATE_DIR",
    "CONFIG_DEFINITION", "FIXTURE_SELECTION", "INPUT_CHANGED", "MULTIPLE",
    "UNAVAILABLE",
})
PUBLIC_INVOCATION_STAGES = WORKFLOW_STAGES | frozenset({
    "PREFLIGHT", "AUTHENTICATION_SUSPENDED",
})
PUBLIC_INVOCATION_EXIT_KINDS = frozenset({
    "RETURN", "SYSTEM_EXIT", "EXCEPTION", "SIGNAL", "UNAVAILABLE",
})
PUBLIC_INVOCATION_ADMISSIONS = frozenset({
    "ADMITTED", "NOT_ADMITTED", "UNKNOWN",
})
PUBLIC_INVOCATION_EVIDENCE_STATUSES = frozenset({
    "AVAILABLE", "LIMITED", "UNAVAILABLE",
})
PUBLIC_INVOCATION_MARKER_STATUSES = frozenset({
    "FRESH_LIVE", "MISSING", "INVALID", "NOT_APPLICABLE", "UNAVAILABLE",
})
PUBLIC_INVOCATION_SITES = frozenset({
    # CLI-level decisions.
    "CLI_PARSE_EXIT",
    "CLI_HANDLER_ERROR",
    "CLI_INTERRUPT",
    # DefaultOrchestrator.run decisions.
    "RUN_HANDLER_ERROR",
    "RUN_AUTH_SUSPENSION",
    # DefaultOrchestrator.process decisions.
    "PROCESS_SELECTION_REFUSAL",
    "PROCESS_COMPLETE",
    "PROCESS_SUSPENDED_REFUSAL",
    "PROCESS_BUDGET_REFUSAL",
    "PROCESS_PROVIDER_BACKOFF_EXHAUSTED",
    "PROCESS_PROVIDER_BACKOFF_REFUSAL",
    "PROCESS_AUTH_SUSPENSION",
    "PROCESS_STOPPED_CHECKPOINT",
    "PROCESS_PLANNING_BLOCKED",
    "PROCESS_OUTCOME_BLOCKED",
    "PROCESS_ADVANCE_PENDING_REFUSAL",
    "PROCESS_ADVANCE_STOP",
    "PROCESS_WAIT_PENDING",
    "PROCESS_WAIT_BUDGET_EXHAUSTED",
    # RecoveryCoordinator.reconcile decisions.
    "RECOVERY_FIXTURE_SELECTION_REFUSAL",
    "RECOVERY_FIXTURE_RECONCILIATION",
    "RECOVERY_STAGE_RECONCILIATION",
    "RECOVERY_LEGACY_STATE_REFUSAL",
    "RECOVERY_PROVIDER_BACKOFF_REFUSAL",
    "RECOVERY_VERIFY_CORRECTION_REFUSAL",
    "RECOVERY_CODING_RETRY_REFUSAL",
    "RECOVERY_PROTOCOL_RETRY_REFUSAL",
    "RECOVERY_FAILED_ATTEMPT_REFUSAL",
    "RECOVERY_BLOCK",
    "RECOVERY_AUDIT_REFUSAL",
    "RECOVERY_PROCESS_REFUSAL",
    "RECOVERY_PROMPT_REFUSAL",
    # Explicit sentinels for limited evidence.
    "AMBIGUOUS",
    "UNAVAILABLE",
})
PUBLIC_INVOCATION_KEYS = frozenset({
    "version", "invocation_id", "case", "subcase", "command", "inputs",
    "prior_attempt_id", "expected_next_attempt_id", "before", "after",
    "events", "event_count", "events_overflow", "first_refusal",
    "terminal", "admission", "marker", "signal", "evidence_status",
})
PUBLIC_INVOCATION_INPUTS_KEYS = frozenset({
    "config_sha256", "roadmap_sha256", "guide_sha256", "repository",
    "state_location", "context", "context_mismatch", "fixtures",
})
# Compact positional summary layout keeps the bound small enough for both the
# 4096-byte child record and the 8192-byte report receipt.
PUBLIC_INVOCATION_SUMMARY_FIELDS = (
    "state_status", "stage", "attempt_counter", "attempt_id",
    "attempt_status", "launch_state", "audit", "next_audit", "operation",
    "operation_phase", "ownership_match", "fixture_match",
    "workload_launched", "process_match", "error_code",
)
PUBLIC_INVOCATION_TERMINAL_KEYS = frozenset({
    "exit_kind", "exit_code", "site", "code", "exception_type",
    "decision_count",
})
PUBLIC_INVOCATION_MARKER_KEYS = frozenset({"status", "attempt_id"})
PUBLIC_INVOCATION_SIGNAL_KEYS = frozenset({"sent", "target_current"})
PUBLIC_INVOCATION_EVENT_FIELDS = (
    "ordinal", "kind", "name", "stage", "attempt", "code",
)
PUBLIC_INVOCATION_MAX_EVENTS = 12
PUBLIC_INVOCATION_MAX_FIXTURES = 4
PUBLIC_INVOCATION_MAX_EVENT_COUNT = 100_000
PUBLIC_INVOCATION_MAX_DECISIONS = 1_000
PUBLIC_INVOCATION_UNAVAILABLE = {"status": "DIAGNOSTIC_UNAVAILABLE"}


def public_invocation_attempt_valid(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) <= 24
        and workflow_attempt_id_valid(value)
        and PUBLIC_INVOCATION_ATTEMPT_PATTERN.fullmatch(value) is not None
    )


def public_invocation_code_valid(value: object) -> bool:
    return (
        isinstance(value, str)
        and (
            value in FIXTURE_ERROR_CODES
            or value in WORKFLOW_STOP_CODES
        )
    )


def public_invocation_inputs_valid(value: object) -> bool:
    if not isinstance(value, dict) or set(value) != PUBLIC_INVOCATION_INPUTS_KEYS:
        return False
    for field in ("config_sha256", "roadmap_sha256", "guide_sha256"):
        digest = value[field]
        if digest is not None and (
            not isinstance(digest, str)
            or PUBLIC_INVOCATION_SHA256.fullmatch(digest) is None
        ):
            return False
    if value["repository"] not in PUBLIC_INVOCATION_MATCH_VALUES:
        return False
    if value["state_location"] not in PUBLIC_INVOCATION_MATCH_VALUES:
        return False
    if value["context"] not in PUBLIC_INVOCATION_CONTEXT_VALUES:
        return False
    if value["context_mismatch"] not in PUBLIC_INVOCATION_MISMATCH_VALUES:
        return False
    fixtures = value["fixtures"]
    if not isinstance(fixtures, list) or len(fixtures) > PUBLIC_INVOCATION_MAX_FIXTURES:
        return False
    if len(set(fixtures)) != len(fixtures):
        return False
    for fixture in fixtures:
        if (
            not isinstance(fixture, str)
            or PUBLIC_INVOCATION_FIXTURE_ID.fullmatch(fixture) is None
        ):
            return False
    return True


def public_invocation_summary_valid(value: object) -> bool:
    if not isinstance(value, list) or len(value) != len(PUBLIC_INVOCATION_SUMMARY_FIELDS):
        return False
    (
        state_status, stage, counter, attempt_id, attempt_status, launch_state,
        audit, next_audit, operation, operation_phase, ownership, fixture,
        workload, process, error_code,
    ) = value
    if state_status not in PUBLIC_INVOCATION_STATES:
        return False
    if stage is not None and (
        not isinstance(stage, str) or stage not in PUBLIC_INVOCATION_STAGES
    ):
        return False
    if counter is not None and (
        type(counter) is not int or not 0 <= counter <= 10_000_000
    ):
        return False
    if attempt_id is not None and not public_invocation_attempt_valid(attempt_id):
        return False
    if attempt_status is not None and attempt_status not in PUBLIC_INVOCATION_ATTEMPT_STATUSES:
        return False
    if launch_state is not None and launch_state not in PUBLIC_INVOCATION_LAUNCH_STATES:
        return False
    if audit not in PUBLIC_INVOCATION_AUDIT_STATUSES:
        return False
    if next_audit not in PUBLIC_INVOCATION_AUDIT_STATUSES:
        return False
    if operation not in PUBLIC_INVOCATION_OPERATION_STATUSES:
        return False
    if operation_phase is not None and operation_phase not in FIXTURE_PHASES:
        return False
    for item in (ownership, fixture, workload, process):
        if item is not None and type(item) is not bool:
            return False
    if error_code is not None and (
        not isinstance(error_code, str) or error_code not in FIXTURE_ERROR_CODES
    ):
        return False
    return True


def public_invocation_event_valid(value: object) -> bool:
    if not isinstance(value, list) or len(value) != len(PUBLIC_INVOCATION_EVENT_FIELDS):
        return False
    ordinal, kind, name, stage, attempt, code = value
    if type(ordinal) is not int or not 1 <= ordinal <= PUBLIC_INVOCATION_MAX_EVENT_COUNT:
        return False
    if kind not in PUBLIC_INVOCATION_EVENT_KINDS:
        return False
    if not isinstance(name, str) or PUBLIC_INVOCATION_EVENT_NAME.fullmatch(name) is None:
        return False
    if stage is not None and (
        not isinstance(stage, str) or stage not in PUBLIC_INVOCATION_STAGES
    ):
        return False
    if attempt is not None and not public_invocation_attempt_valid(attempt):
        return False
    if code is not None and not public_invocation_code_valid(code):
        return False
    return True


def validate_public_invocation(value: object) -> dict[str, object] | None:
    """Validate one bounded version-1 current public-invocation record."""
    if not isinstance(value, dict) or set(value) != PUBLIC_INVOCATION_KEYS:
        return None
    if type(value.get("version")) is not int or value.get("version") != 1:
        return None
    invocation_id = value["invocation_id"]
    if (
        not isinstance(invocation_id, str)
        or PUBLIC_INVOCATION_INVOCATION_ID.fullmatch(invocation_id) is None
    ):
        return None
    case = value["case"]
    if case not in PUBLIC_INVOCATION_CASES:
        return None
    expected_subcase, expected_command = PUBLIC_INVOCATION_CASES[case]
    if value["subcase"] != expected_subcase or value["command"] != expected_command:
        return None
    inputs = value["inputs"]
    if not public_invocation_inputs_valid(inputs):
        return None
    prior = value["prior_attempt_id"]
    expected_next = value["expected_next_attempt_id"]
    if prior is not None and not public_invocation_attempt_valid(prior):
        return None
    if expected_next is not None and not public_invocation_attempt_valid(expected_next):
        return None
    before = value["before"]
    after = value["after"]
    if not public_invocation_summary_valid(before):
        return None
    if not public_invocation_summary_valid(after):
        return None
    events = value["events"]
    if not isinstance(events, list) or len(events) > PUBLIC_INVOCATION_MAX_EVENTS:
        return None
    previous = 0
    for event in events:
        if not public_invocation_event_valid(event):
            return None
        if event[0] <= previous:
            return None
        previous = event[0]
    event_count = value["event_count"]
    if (
        type(event_count) is not int
        or not len(events) <= event_count <= PUBLIC_INVOCATION_MAX_EVENT_COUNT
    ):
        return None
    overflow = value["events_overflow"]
    if type(overflow) is not int or overflow != event_count - len(events):
        return None
    first_refusal = value["first_refusal"]
    if first_refusal is not None:
        if not public_invocation_event_valid(first_refusal):
            return None
        if first_refusal[0] > event_count:
            return None
    terminal = value["terminal"]
    if not isinstance(terminal, dict) or set(terminal) != PUBLIC_INVOCATION_TERMINAL_KEYS:
        return None
    exit_kind = terminal["exit_kind"]
    exit_code = terminal["exit_code"]
    site = terminal["site"]
    code = terminal["code"]
    exception_type = terminal["exception_type"]
    decision_count = terminal["decision_count"]
    if exit_kind not in PUBLIC_INVOCATION_EXIT_KINDS:
        return None
    if exit_code is not None and (
        type(exit_code) is not int or not -255 <= exit_code <= 255
    ):
        return None
    if exit_kind in ("RETURN", "SYSTEM_EXIT") and type(exit_code) is not int:
        return None
    if exit_kind == "UNAVAILABLE" and exit_code is not None:
        return None
    if site not in PUBLIC_INVOCATION_SITES:
        return None
    if code is not None and not public_invocation_code_valid(code):
        return None
    if exception_type is not None and (
        not isinstance(exception_type, str) or exception_type not in EXCEPTION_TYPES
    ):
        return None
    if (
        type(decision_count) is not int
        or not 0 <= decision_count <= PUBLIC_INVOCATION_MAX_DECISIONS
    ):
        return None
    if exit_kind == "UNAVAILABLE" and (site != "UNAVAILABLE" or decision_count != 0):
        return None
    if site == "AMBIGUOUS" and code is not None:
        return None
    admission = value["admission"]
    if admission not in PUBLIC_INVOCATION_ADMISSIONS:
        return None
    if admission == "ADMITTED":
        if (
            type(before[2]) is not int or type(after[2]) is not int
            or after[2] != before[2] + 1
            or not public_invocation_attempt_valid(after[3])
            or after[6] != "MATCH"
        ):
            return None
    elif admission == "NOT_ADMITTED":
        if (
            type(before[2]) is not int or type(after[2]) is not int
            or after[2] != before[2]
            or before[3] != after[3]
            or after[7] != "ABSENT"
        ):
            return None
        if any(event[1] == "ADMISSION" for event in events):
            return None
    marker = value["marker"]
    if not isinstance(marker, dict) or set(marker) != PUBLIC_INVOCATION_MARKER_KEYS:
        return None
    if marker["status"] not in PUBLIC_INVOCATION_MARKER_STATUSES:
        return None
    marker_attempt = marker["attempt_id"]
    if marker_attempt is not None and not public_invocation_attempt_valid(marker_attempt):
        return None
    if marker["status"] == "FRESH_LIVE":
        if marker_attempt is None:
            return None
        if after[0] == "PRESENT" and after[3] != marker_attempt:
            return None
    if marker["status"] == "NOT_APPLICABLE" and marker_attempt is not None:
        return None
    signal = value["signal"]
    if not isinstance(signal, dict) or set(signal) != PUBLIC_INVOCATION_SIGNAL_KEYS:
        return None
    sent = signal["sent"]
    target_current = signal["target_current"]
    if sent is not None and type(sent) is not bool:
        return None
    if target_current is not None and type(target_current) is not bool:
        return None
    if sent is True:
        if target_current is not True or marker["status"] != "FRESH_LIVE":
            return None
    if target_current is True and sent is not True:
        return None
    evidence = value["evidence_status"]
    if evidence not in PUBLIC_INVOCATION_EVIDENCE_STATUSES:
        return None
    if evidence == "AVAILABLE":
        if (
            exit_kind == "UNAVAILABLE"
            or site in ("UNAVAILABLE", "AMBIGUOUS")
            or admission == "UNKNOWN"
            or inputs["repository"] != "MATCH"
            or inputs["state_location"] != "MATCH"
            or inputs["context"] != "MATCH"
            or inputs["context_mismatch"] not in ("NONE", "NOT_APPLICABLE")
            or before[0] in ("INVALID", "UNAVAILABLE")
            or after[0] in ("INVALID", "UNAVAILABLE")
            or before[6] == "INVALID" or after[6] == "INVALID"
            or before[8] == "INVALID" or after[8] == "INVALID"
        ):
            return None
    return {
        "version": 1,
        "invocation_id": invocation_id,
        "case": case,
        "subcase": expected_subcase,
        "command": expected_command,
        "inputs": {
            **{field: inputs[field] for field in (
                "config_sha256", "roadmap_sha256", "guide_sha256",
                "repository", "state_location", "context", "context_mismatch",
            )},
            "fixtures": list(inputs["fixtures"]),
        },
        "prior_attempt_id": prior,
        "expected_next_attempt_id": expected_next,
        "before": list(before),
        "after": list(after),
        "events": [list(event) for event in events],
        "event_count": event_count,
        "events_overflow": overflow,
        "first_refusal": list(first_refusal) if first_refusal is not None else None,
        "terminal": {field: terminal[field] for field in (
            "exit_kind", "exit_code", "site", "code", "exception_type",
            "decision_count",
        )},
        "admission": admission,
        "marker": {
            "status": marker["status"],
            "attempt_id": marker_attempt,
        },
        "signal": {"sent": sent, "target_current": target_current},
        "evidence_status": evidence,
    }


def public_invocation_summary(value: object) -> str:
    """Return one concise, sanitized summary for receipts and stdout."""
    record = validate_public_invocation(value)
    if record is None:
        return "public_invocation=DIAGNOSTIC_UNAVAILABLE"
    inputs = record["inputs"]
    before = record["before"]
    after = record["after"]
    terminal = record["terminal"]
    marker = record["marker"]
    signal = record["signal"]
    first_refusal = record["first_refusal"]
    first_text = "NONE"
    if first_refusal is not None:
        first_text = (
            f"{first_refusal[0]}:{first_refusal[1]}:{first_refusal[2]}"
            f":{first_refusal[5] or 'NONE'}"
        )
    return (
        "public_invocation="
        f"id={record['invocation_id']},"
        f"case={record['case']},subcase={record['subcase']},"
        f"exit={terminal['exit_kind']}/{terminal['exit_code']},"
        f"site={terminal['site']},code={terminal['code'] or 'NONE'},"
        f"exception={terminal['exception_type'] or 'NONE'},"
        f"decisions={terminal['decision_count']},"
        f"admission={record['admission']},"
        f"prior={record['prior_attempt_id'] or 'NONE'},"
        f"next={record['expected_next_attempt_id'] or 'NONE'},"
        f"before={before[0]}/{before[1]}/{before[2]}/{before[3] or 'NONE'},"
        f"after={after[0]}/{after[1]}/{after[2]}/{after[3] or 'NONE'},"
        f"audit={before[6]}->{after[6]},"
        f"operation={before[8]}/{before[9] or 'NONE'}"
        f"->{after[8]}/{after[9] or 'NONE'},"
        f"context={inputs['context']}/{inputs['context_mismatch']},"
        f"marker={marker['status']}/{marker['attempt_id'] or 'NONE'},"
        f"signal={signal['sent']}/{signal['target_current']},"
        f"evidence={record['evidence_status']},"
        f"events={len(record['events'])}/{record['event_count']},"
        f"first_refusal={first_text}"
    )
