"""Bounded test-owned observer for the current public CLI invocation.

This module is qualification-only.  It never changes CLI/engine return values,
stops, exceptions, journals or fixture state.  It places a narrowly filtered
Python trace around the real public ``cli.main`` call plus pass-through wrappers
around four existing observation boundaries, then projects one small, safe,
version-1 record consumed by the child diagnostic and report pipeline.
"""
from __future__ import annotations

import hashlib
import inspect
import json
import os
import re
import secrets
import stat
import sys
from collections import deque
from pathlib import Path

from codegrinder import cli, engine
from codegrinder.config import load_config
from codegrinder.fixture_lifecycle import FixtureStore
from codegrinder.recovery_runner import RecoveryCoordinator
from codegrinder.run_logging import WorkflowEventLogger

from fixture_e2e_schema import (
    EXCEPTION_TYPES,
    FIXTURE_ERROR_CODES,
    FIXTURE_PHASES,
    PUBLIC_INVOCATION_ATTEMPT_STATUSES,
    PUBLIC_INVOCATION_CASES,
    PUBLIC_INVOCATION_EVENT_KINDS,
    PUBLIC_INVOCATION_EVENT_NAME,
    PUBLIC_INVOCATION_FIXTURE_ID,
    PUBLIC_INVOCATION_LAUNCH_STATES,
    PUBLIC_INVOCATION_MAX_EVENT_COUNT,
    PUBLIC_INVOCATION_MAX_FIXTURES,
    PUBLIC_INVOCATION_SITES,
    PUBLIC_INVOCATION_STAGES,
    PUBLIC_INVOCATION_UNAVAILABLE,
    WORKFLOW_STOP_CODES,
    public_invocation_attempt_valid,
    public_invocation_code_valid,
    validate_public_invocation,
)

MAX_FILE_BYTES = 4 * 1024 * 1024
MAX_STATE_BYTES = 1024 * 1024
MAX_AUDIT_BYTES = 1024 * 1024
MAX_EVENT_WINDOW_HALF = 6
MAX_DECISIONS_KEPT = 256
MAX_INSTANCE_RECORDS = 16
EXCEPTION_ONLY_SITES = frozenset({
    "RECOVERY_FIXTURE_RECONCILIATION",
    "RECOVERY_STAGE_RECONCILIATION",
})
PENDING_EXCEPTION_SITES = frozenset({
    "CLI_HANDLER_ERROR",
    "CLI_INTERRUPT",
    "RUN_HANDLER_ERROR",
    "PROCESS_SELECTION_REFUSAL",
    "PROCESS_SUSPENDED_REFUSAL",
    "PROCESS_BUDGET_REFUSAL",
    "PROCESS_PROVIDER_BACKOFF_EXHAUSTED",
    "PROCESS_PROVIDER_BACKOFF_REFUSAL",
    "PROCESS_AUTH_SUSPENSION",
    "PROCESS_PLANNING_BLOCKED",
    "PROCESS_OUTCOME_BLOCKED",
    "PROCESS_ADVANCE_PENDING_REFUSAL",
    "PROCESS_ADVANCE_STOP",
    "PROCESS_WAIT_BUDGET_EXHAUSTED",
    "RUN_AUTH_SUSPENSION",
})

# Closed source-site table.  Each entry is anchored by exact source text inside
# the named function; startup resolves every anchor and rejects ambiguous or
# missing anchors instead of guessing a changed branch.  ``offset`` is the
# zero-based line delta from the anchor start line to the decision line.
DEFAULT_SITE_TABLE = (
    # CLI handler/interrupt/parse paths.
    ("cli_main", "CLI_PARSE_EXIT",
     "return code if isinstance(code, int) else 2", 0, None),
    ("cli_main", "CLI_HANDLER_ERROR",
     "except (StopWorkflow, RoadmapFormatError, ConfigurationError, FileNotFoundError, OSError, ValueError) as exc:",
     1, None),
    ("cli_main", "CLI_INTERRUPT",
     "except KeyboardInterrupt:", 1, None),
    # DefaultOrchestrator.run.
    ("engine_run", "RUN_HANDLER_ERROR",
     "except (StopWorkflow, SelectionOverrideError, AgentExecutionError,",
     2, None),
    ("engine_run", "RUN_AUTH_SUSPENSION",
     "except AuthenticationFailure as exc:\n            return self._suspend_authentication(exc, pr_id)",
     1, None),
    # DefaultOrchestrator.process.
    ("engine_process", "PROCESS_SELECTION_REFUSAL",
     "WORKFLOW_SELECTION_BLOCKED", 2, None),
    ("engine_process", "PROCESS_COMPLETE",
     'print("ROADMAP_COMPLETE: every PR confirmed merged")', 2, None),
    ("engine_process", "PROCESS_COMPLETE",
     "SELECTED_PR_COMPLETE", 1, None),
    ("engine_process", "PROCESS_COMPLETE",
     "ONE_PR_COMPLETE", 1, None),
    ("engine_process", "PROCESS_SUSPENDED_REFUSAL",
     "except (StopWorkflow, OutcomeBlocked, SelectionOverrideError, publication.PublicationError,",
     4, None),
    ("engine_process", "PROCESS_BUDGET_REFUSAL",
     "except (StopWorkflow, SelectionOverrideError, publication.PublicationError, RecoveryError,",
     4, None),
    ("engine_process", "PROCESS_PROVIDER_BACKOFF_EXHAUSTED",
     "STOP: PROVIDER_BACKOFF_EXHAUSTED", 2, None),
    ("engine_process", "PROCESS_AUTH_SUSPENSION",
     "                except AuthenticationFailure as exc:\n                    return self._suspend_authentication(exc, pid)\n                except (StopWorkflow, StepExecutionError, AgentExecutionError, publication.PublicationError,",
     1, None),
    ("engine_process", "PROCESS_PROVIDER_BACKOFF_REFUSAL",
     "                except (StopWorkflow, StepExecutionError, AgentExecutionError, publication.PublicationError,\n                        RecoveryError, FixtureLifecycleError, SelectionOverrideError, OSError, ValueError, KeyError,",
     5, None),
    ("engine_process", "PROCESS_STOPPED_CHECKPOINT",
     'if self.entry(pid)["stage"] in {"STOPPED", "BLOCKED"}:', 3, None),
    ("engine_process", "PROCESS_PLANNING_BLOCKED",
     "except PlanningBlocked as e:", 4, None),
    ("engine_process", "PROCESS_OUTCOME_BLOCKED",
     "except OutcomeBlocked as e:", 4, None),
    ("engine_process", "PROCESS_AUTH_SUSPENSION",
     "            except AuthenticationFailure as exc:\n                return self._suspend_authentication(exc, pid)\n            except PlanningBlocked as e:",
     1, None),
    ("engine_process", "PROCESS_ADVANCE_PENDING_REFUSAL",
     "# Keep admitted initial PLAN refresh or VERIFY correction", 4, None),
    ("engine_process", "PROCESS_ADVANCE_STOP",
     'self.stop(pid, f"{type(e).__name__}: {e}")', 1, None),
    ("engine_process", "PROCESS_WAIT_PENDING",
     "if not follow:", 1, None),
    ("engine_process", "PROCESS_WAIT_BUDGET_EXHAUSTED",
     "WAIT_BUDGET_EXHAUSTED: resume later; stage is durable", 2, None),
    # RecoveryCoordinator.reconcile.
    ("recovery_reconcile", "RECOVERY_FIXTURE_SELECTION_REFUSAL",
     "except fixture_selection.FixtureSelectionError as exc:", 3, None),
    ("recovery_reconcile", "RECOVERY_FIXTURE_RECONCILIATION",
     "self._reconcile_workflow_fixtures()", 0, None),
    ("recovery_reconcile", "RECOVERY_LEGACY_STATE_REFUSAL",
     "RECOVERY_LEGACY_STATE_REQUIRES_RECONCILIATION", 0, None),
    ("recovery_reconcile", "RECOVERY_PROVIDER_BACKOFF_REFUSAL",
     "RECOVERY_PROVIDER_BACKOFF_REFUSED", 0, None),
    ("recovery_reconcile", "RECOVERY_VERIFY_CORRECTION_REFUSAL",
     "RECOVERY_VERIFY_CORRECTION_REFUSED", 0, None),
    ("recovery_reconcile", "RECOVERY_CODING_RETRY_REFUSAL",
     "RECOVERY_CODING_RETRY_REFUSED", 0, None),
    ("recovery_reconcile", "RECOVERY_PROTOCOL_RETRY_REFUSAL",
     "RECOVERY_PROTOCOL_RETRY_REFUSED", 0, None),
    ("recovery_reconcile", "RECOVERY_FAILED_ATTEMPT_REFUSAL",
     "RECOVERY_FAILED_ATTEMPT_REQUIRES_RECONCILIATION", 0, None),
    ("recovery_reconcile", "RECOVERY_STAGE_RECONCILIATION",
     "roadmap_suspension.check_return(self.c, pid)", 0, None),
    ("recovery_reconcile", "RECOVERY_STAGE_RECONCILIATION",
     "base_reconciliation.prepare_pending(self.c, pid)", 0, None),
    ("recovery_reconcile", "RECOVERY_STAGE_RECONCILIATION",
     "if (base_reconciliation.publication_candidate(record)\n                    and record.get(\"status\") == \"FAILED\" and ent.get(base_reconciliation.KEY) is not None):\n                if pr.get(\"status\") != \"DONE\" and roadmap_hold_reason(pr, ent) is None:\n                    self.recover_failed_publication(pr, record)",
     3, None),
    ("recovery_reconcile", "RECOVERY_STAGE_RECONCILIATION",
     "if publication_recovery_candidate(ent):\n                if pr.get(\"status\") != \"DONE\" and roadmap_hold_reason(pr, ent) is None:\n                    self.recover_failed_publication(pr, record)",
     2, None),
    ("recovery_reconcile", "RECOVERY_STAGE_RECONCILIATION",
     "self.retry_failed_stage(pr, record)", 0, None),
    ("recovery_reconcile", "RECOVERY_STAGE_RECONCILIATION",
     "self._changed_stage(pid, record, stage)", 0, None),
    ("recovery_reconcile", "RECOVERY_STAGE_RECONCILIATION",
     "self._same_stage(pr, record)", 0, None),
    ("recovery_reconcile", "RECOVERY_BLOCK",
     "self.block(pid, str(exc))", 0, None),
    ("recovery_reconcile", "RECOVERY_BLOCK",
     'if not config_history.verify_live_admission(self.c, pid, record):\n                self.block(pid, "RECOVERY_ROUTING_EVIDENCE_MISMATCH")',
     1, "RECOVERY_ROUTING_EVIDENCE_MISMATCH"),
    ("recovery_reconcile", "RECOVERY_AUDIT_REFUSAL",
     'self.block(pid, "RECOVERY_AUDIT_MISSING")', 0, "RECOVERY_AUDIT_MISSING"),
    ("recovery_reconcile", "RECOVERY_AUDIT_REFUSAL",
     'self.block(pid, "RECOVERY_AUDIT_UNTRUSTED")', 0, "RECOVERY_AUDIT_UNTRUSTED"),
    ("recovery_reconcile", "RECOVERY_AUDIT_REFUSAL",
     'self.block(pid, "RECOVERY_AUDIT_MISMATCH")', 0, "RECOVERY_AUDIT_MISMATCH"),
    ("recovery_reconcile", "RECOVERY_AUDIT_REFUSAL",
     'self.block(pid, "RECOVERY_AUDIT_UNREADABLE")', 0, "RECOVERY_AUDIT_UNREADABLE"),
    ("recovery_reconcile", "RECOVERY_BLOCK",
     'self.block(pid, "RECOVERY_ROUTING_EVIDENCE_MISMATCH")',
     0, None),
    ("recovery_reconcile", "RECOVERY_BLOCK",
     'self.block(pid, "RECOVERY_PARALLEL_EVIDENCE_MISMATCH")',
     0, "RECOVERY_PARALLEL_EVIDENCE_MISMATCH"),
    ("recovery_reconcile", "RECOVERY_BLOCK",
     'self.block(pid, "RECOVERY_PUBLISH_AUDIT_MISMATCH")',
     0, "RECOVERY_PUBLISH_AUDIT_MISMATCH"),
    ("recovery_reconcile", "RECOVERY_BLOCK",
     'self.block(pid, "RECOVERY_MERGE_AUDIT_MISMATCH")',
     0, "RECOVERY_MERGE_AUDIT_MISMATCH"),
    ("recovery_reconcile", "RECOVERY_PROCESS_REFUSAL",
     'self.block(pid, "RECOVERY_PREVIOUS_PROCESS_ACTIVE")',
     0, "RECOVERY_PREVIOUS_PROCESS_ACTIVE"),
    ("recovery_reconcile", "RECOVERY_PROCESS_REFUSAL",
     'self.block(pid, "RECOVERY_PROCESS_IDENTITY_UNKNOWN")',
     0, "RECOVERY_PROCESS_IDENTITY_UNKNOWN"),
    ("recovery_reconcile", "RECOVERY_PROMPT_REFUSAL",
     'self.block(pid, "RECOVERY_PROMPT_JOURNAL_MISMATCH")',
     0, "RECOVERY_PROMPT_JOURNAL_MISMATCH"),
    ("recovery_reconcile", "RECOVERY_PROMPT_REFUSAL",
     'self.block(pid, "RECOVERY_PROMPT_EVIDENCE_INVALID")',
     0, "RECOVERY_PROMPT_EVIDENCE_INVALID"),
)

# The generic "self.block(pid, \"RECOVERY_ROUTING_EVIDENCE_MISMATCH\")" entry is
# resolved only when its multi-line contextual anchor above is not present, so
# it is omitted from the default table and supplied for compatibility tests.
DEFAULT_SITE_TABLE = tuple(
    entry for entry in DEFAULT_SITE_TABLE
    if entry[2] != 'self.block(pid, "RECOVERY_ROUTING_EVIDENCE_MISMATCH")'
)


def _safe_exception_type(exc: BaseException) -> str:
    name = type(exc).__name__
    return name if name in EXCEPTION_TYPES else "OTHER_EXCEPTION"


_CODE_TOKEN = re.compile(r"^([A-Z][A-Z0-9_]{1,79})(?=[:;\s]|$)")


def safe_exception_code(exc: BaseException) -> str | None:
    """Return only one allowlisted machine code from the actual exception."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        for attribute in ("code", "error_code"):
            try:
                value = getattr(current, attribute, None)
            except Exception:
                value = None
            if public_invocation_code_valid(value):
                return str(value)
        try:
            text = str(current)
        except Exception:
            text = ""
        match = _CODE_TOKEN.match(text)
        if match is not None:
            token = match.group(1)
            if (
                token in FIXTURE_ERROR_CODES or token in WORKFLOW_STOP_CODES
            ):
                return token
        current = getattr(current, "__cause__", None) or getattr(
            current, "__context__", None,
        )
        if not isinstance(current, BaseException):
            return None
    return None


def _safe_digest(path: object) -> str | None:
    if not isinstance(path, (str, os.PathLike)):
        return None
    try:
        target = Path(os.fspath(path))
        info = target.lstat()
        if (
            stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode)
            or info.st_size > MAX_FILE_BYTES
        ):
            return None
        descriptor = os.open(
            target, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
        )
        try:
            opened = os.fstat(descriptor)
            if (
                not stat.S_ISREG(opened.st_mode)
                or opened.st_size > MAX_FILE_BYTES
            ):
                return None
            chunks: list[bytes] = []
            total = 0
            while True:
                block = os.read(descriptor, 65536)
                if not block:
                    break
                total += len(block)
                if total > MAX_FILE_BYTES:
                    return None
                chunks.append(block)
        finally:
            os.close(descriptor)
        return hashlib.sha256(b"".join(chunks)).hexdigest()
    except OSError:
        return None


def _safe_resolve(path: object) -> str | None:
    if not isinstance(path, (str, os.PathLike)):
        return None
    try:
        return os.path.realpath(os.fspath(path))
    except (OSError, ValueError, TypeError):
        return None


def _read_bounded_private_json(path: Path, limit: int) -> tuple[str, dict | None]:
    """Return (status, document) with explicit missing/invalid outcomes."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return "ABSENT", None
    except OSError:
        return "INVALID", None
    if (
        stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid() or info.st_nlink != 1
        or info.st_mode & 0o077 or info.st_size > limit
    ):
        return "INVALID", None
    try:
        descriptor = os.open(
            path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
        )
        try:
            body = os.read(descriptor, limit + 1)
        finally:
            os.close(descriptor)
        if len(body) > limit:
            return "INVALID", None
        data = json.loads(body.decode("utf-8"))
    except (OSError, UnicodeError, ValueError, RecursionError):
        return "INVALID", None
    if not isinstance(data, dict):
        return "INVALID", None
    return "PRESENT", data


def _audit_status(
    state_dir: Path, pr_id: str, attempt_id: str | None,
    *, missing_as_absent: bool = False,
) -> str:
    if attempt_id is None:
        return "ABSENT"
    if not public_invocation_attempt_valid(attempt_id):
        return "INVALID"
    path = state_dir / "attempts" / pr_id / f"{attempt_id}.json"
    status, document = _read_bounded_private_json(path, MAX_AUDIT_BYTES)
    if status == "ABSENT":
        return "ABSENT" if missing_as_absent else "MISSING"
    if status != "PRESENT" or document is None:
        return "INVALID"
    if (
        document.get("id") != attempt_id
        or document.get("pr_id") != pr_id
        or document.get("stage") not in PUBLIC_INVOCATION_STAGES
    ):
        return "INVALID"
    return "MATCH"


def _operation_summary(
    state_dir: Path, pr_id: str, attempt_id: str | None,
    expected_fixtures: tuple[str, ...],
) -> tuple[str, str | None, bool | None, bool | None, bool | None, bool | None, str | None]:
    if attempt_id is None:
        return "ABSENT", None, None, None, None, None, None
    if not public_invocation_attempt_valid(attempt_id):
        return "INVALID", None, None, None, None, None, None
    store = FixtureStore(state_dir)
    try:
        operation = store.read_operation(attempt_id)
    except Exception:
        return "INVALID", None, None, None, None, None, None
    if operation is None:
        return "MISSING", None, None, None, None, None, None
    if (
        not isinstance(operation, dict)
        or operation.get("operation_id") != attempt_id
        or operation.get("pr_id") != pr_id
        or operation.get("stage") not in PUBLIC_INVOCATION_STAGES
    ):
        return "INVALID", None, None, None, None, None, None
    phase = operation.get("phase")
    if not isinstance(phase, str) or phase not in FIXTURE_PHASES:
        return "INVALID", None, None, None, None, None, None
    operation_error = None
    error = operation.get("error")
    if isinstance(error, dict) and public_invocation_code_valid(error.get("code")):
        operation_error = str(error["code"])
    workload = operation.get("workload")
    workload_launched = None
    if isinstance(workload, dict):
        if type(workload.get("launched")) is bool:
            workload_launched = workload["launched"]
    instance_ids = operation.get("instance_ids")
    if not isinstance(instance_ids, list) or len(instance_ids) > MAX_INSTANCE_RECORDS:
        return "INVALID", phase, None, None, workload_launched, None, operation_error
    ownership_match: bool | None = True if instance_ids else None
    fixture_ids: list[str] = []
    process_match: bool | None = None
    records: list[dict] = []
    for instance_id in instance_ids:
        try:
            record = store.read_instance(instance_id)
        except Exception:
            return "INVALID", phase, None, None, workload_launched, None, operation_error
        if not isinstance(record, dict):
            return "INVALID", phase, None, None, workload_launched, None, operation_error
        if (
            record.get("instance_id") != instance_id
            or record.get("operation_id") != attempt_id
        ):
            ownership_match = False
        ownership = record.get("ownership")
        if ownership not in ("ATTEMPT", "EXTERNAL", "OPERATOR"):
            ownership_match = False
        elif operation.get("stage") in ("CODE", "CODE_FIXUP", "VERIFY"):
            provider = record.get("provider")
            if provider == "podman-compose" and ownership != "ATTEMPT":
                ownership_match = False
            elif provider == "external" and ownership != "EXTERNAL":
                ownership_match = False
        fixture_id = record.get("fixture_id")
        if isinstance(fixture_id, str):
            fixture_ids.append(fixture_id)
        else:
            ownership_match = False
        records.append(record)
    fixture_match: bool | None = None
    if expected_fixtures:
        fixture_match = tuple(fixture_ids) == tuple(expected_fixtures)
    elif instance_ids:
        fixture_match = len(set(fixture_ids)) == len(fixture_ids)
    process_match = None
    return (
        "MATCH", phase, ownership_match, fixture_match,
        workload_launched, process_match, operation_error,
    )


def _state_error_codes(entry: dict, operation_code: str | None) -> str | None:
    execution = entry.get("execution")
    candidates: list[object] = []
    if isinstance(execution, dict):
        failure = execution.get("fixture_verify_failure")
        if isinstance(failure, dict):
            candidates.append(failure.get("code"))
        pre = execution.get("fixture_pre_admission_failure")
        if isinstance(pre, dict):
            candidates.append(pre.get("code"))
        candidates.append(execution.get("reason_code"))
        step_result = execution.get("step_result")
        if isinstance(step_result, dict):
            candidates.append(step_result.get("error_code"))
    candidates.append(operation_code)
    last_result = entry.get("last_step_result")
    if isinstance(last_result, dict):
        candidates.append(last_result.get("error_code"))
    for field in ("stopped_reason", "blocked_reason"):
        raw = entry.get(field)
        if not isinstance(raw, str):
            continue
        token = raw
        for prefix in ("StopWorkflow: ", "StepExecutionError: "):
            if token.startswith(prefix):
                token = token[len(prefix):]
        candidates.append(token.split(":", 1)[0].strip())
    step_results = entry.get("step_results")
    if isinstance(step_results, list):
        for item in step_results:
            if isinstance(item, dict) and item.get("error_code") is not None:
                candidates.append(item.get("error_code"))
    for candidate in candidates:
        if isinstance(candidate, str) and candidate in FIXTURE_ERROR_CODES:
            return candidate
    return None


def public_state_summary(
    state_dir: Path, pr_id: str, expected_next_attempt_id: str | None,
    expected_fixtures: tuple[str, ...] = (), *,
    expected_process: object = None,
) -> list[object]:
    """Read one bounded, allowlisted state/attempt/journal summary."""
    location = Path(state_dir)
    empty: list[object] = [
        "ABSENT", None, 0, None, None, None, "ABSENT",
        "ABSENT", "ABSENT", None, None, None, None, None, None,
    ]
    if expected_next_attempt_id is None:
        empty[7] = "UNAVAILABLE"
    else:
        empty[7] = _audit_status(
            location, pr_id, expected_next_attempt_id, missing_as_absent=True,
        )
    if not location.is_absolute():
        empty[0] = "INVALID"
        return empty
    state_path = location / "state.json"
    status, document = _read_bounded_private_json(state_path, MAX_STATE_BYTES)
    if status == "ABSENT":
        return empty
    if status != "PRESENT" or document is None:
        empty[0] = "INVALID"
        return empty
    prs = document.get("prs")
    entry = prs.get(pr_id) if isinstance(prs, dict) else None
    if entry is None:
        return empty
    if not isinstance(entry, dict):
        empty[0] = "INVALID"
        return empty
    execution = entry.get("execution")
    if execution is not None and not isinstance(execution, dict):
        empty[0] = "INVALID"
        return empty
    counter = entry.get("attempt_counter")
    if type(counter) is not int or counter < 0:
        empty[0] = "INVALID"
        return empty
    attempt_id = execution.get("id") if isinstance(execution, dict) else None
    if attempt_id is not None and not public_invocation_attempt_valid(attempt_id):
        empty[0] = "INVALID"
        return empty
    stage = None
    for candidate in (
        execution.get("stage") if isinstance(execution, dict) else None,
        entry.get("stage"),
    ):
        if isinstance(candidate, str) and candidate in PUBLIC_INVOCATION_STAGES:
            stage = candidate
            break
    attempt_status = None
    if isinstance(execution, dict):
        candidate = execution.get("status")
        if candidate in PUBLIC_INVOCATION_ATTEMPT_STATUSES:
            attempt_status = candidate
        elif candidate is not None:
            attempt_status = "UNKNOWN"
    launch_state = None
    if isinstance(execution, dict):
        candidate = execution.get("launch_state")
        if candidate in PUBLIC_INVOCATION_LAUNCH_STATES:
            launch_state = candidate
        elif candidate is not None:
            launch_state = "UNKNOWN"
    audit = _audit_status(location, pr_id, attempt_id)
    next_audit = (
        _audit_status(
            location, pr_id, expected_next_attempt_id,
            missing_as_absent=True,
        )
        if expected_next_attempt_id is not None else "UNAVAILABLE"
    )
    (
        operation, operation_phase, ownership, fixture_match,
        workload_launched, process_match, operation_code,
    ) = _operation_summary(location, pr_id, attempt_id, expected_fixtures)
    if operation == "MATCH" and isinstance(execution, dict):
        operation_record = None
        try:
            operation_record = FixtureStore(location).read_operation(attempt_id)
        except Exception:
            operation_record = None
        if isinstance(operation_record, dict):
            workload = operation_record.get("workload")
            op_process = workload.get("process") if isinstance(workload, dict) else None
            state_process = execution.get("process")
            if expected_process is not None:
                process_match = op_process == expected_process and state_process == expected_process
            elif op_process != state_process:
                process_match = False
            elif workload_launched is not None:
                process_match = True
    error_code = _state_error_codes(entry, operation_code)
    return [
        "PRESENT", stage, counter, attempt_id, attempt_status, launch_state,
        audit, next_audit, operation, operation_phase, ownership, fixture_match,
        workload_launched, process_match, error_code,
    ]


def _summary_attempt_id(summary: list[object]) -> str | None:
    value = summary[3]
    return value if isinstance(value, str) else None


def derive_admission(
    before: list[object], after: list[object],
    expected_next_attempt_id: str | None, events: list[list[object]],
) -> str:
    before_counter = before[2]
    after_counter = after[2]
    if (
        type(before_counter) is not int or type(after_counter) is not int
        or expected_next_attempt_id is None
    ):
        return "UNKNOWN"
    if (
        before[0] not in ("PRESENT", "ABSENT")
        or after[0] not in ("PRESENT", "ABSENT")
        or before[6] == "INVALID" or after[6] == "INVALID"
        or before[8] == "INVALID" or after[8] == "INVALID"
        or before[10] is False or before[11] is False
        or after[10] is False or after[11] is False
    ):
        return "UNKNOWN"
    if (
        after_counter == before_counter + 1
        and after[3] == expected_next_attempt_id
        and after[6] == "MATCH"
        and any(
            event[1] == "ADMISSION" and event[4] == expected_next_attempt_id
            for event in events
        )
    ):
        return "ADMITTED"
    if (
        after_counter == before_counter
        and before[3] == after[3]
        and after[7] == "ABSENT"
        and not any(event[1] == "ADMISSION" for event in events)
    ):
        return "NOT_ADMITTED"
    return "UNKNOWN"


def _resolve_site_table(
    code_objects: dict[str, object],
    site_table: tuple[tuple[str, str, str, int, str | None], ...] | None = None,
) -> tuple[dict[str, dict[int, tuple[str, str | None]]], bool]:
    table = DEFAULT_SITE_TABLE if site_table is None else site_table
    resolved: dict[str, dict[int, tuple[str, str | None]]] = {
        key: {} for key in code_objects
    }
    complete = True
    for function_key, site, anchor, offset, static_code in table:
        code = code_objects.get(function_key)
        if code is None or site not in PUBLIC_INVOCATION_SITES:
            complete = False
            continue
        try:
            lines, start = inspect.getsourcelines(code)
        except (OSError, TypeError, IndentationError):
            complete = False
            continue
        source = "".join(lines)
        positions = [
            match.start() for match in re.finditer(re.escape(anchor), source)
        ]
        if len(positions) != 1:
            complete = False
            continue
        position = positions[0]
        anchor_line_offset = source[:position].count("\n")
        line_number = start + anchor_line_offset + offset
        if not start <= line_number < start + len(lines):
            complete = False
            continue
        existing = resolved[function_key].get(line_number)
        if existing is not None and existing[0] != site:
            complete = False
            continue
        resolved[function_key][line_number] = (site, static_code)
    return resolved, complete


class PublicInvocationObserver:
    """Bounded, pass-through observer around one real public CLI call."""

    def __init__(
        self, *, case: str, subcase: str, command: str = "RUN",
        invocation_id: str | None = None, pr_id: str = "P1",
        config_path: object, roadmap_path: object, guide_path: object,
        expected_state_dir: object, expected_repo: object = None,
        expected_fixtures: tuple[str, ...] = (),
        expected_cli_fixtures: tuple[str, ...] = (),
        site_table: tuple[tuple[str, str, str, int, str | None], ...] | None = None,
    ) -> None:
        if case not in PUBLIC_INVOCATION_CASES:
            raise ValueError("public invocation case is invalid")
        expected_subcase, expected_command = PUBLIC_INVOCATION_CASES[case]
        if subcase != expected_subcase or command != expected_command:
            raise ValueError("public invocation subcase or command is invalid")
        if len(expected_fixtures) > PUBLIC_INVOCATION_MAX_FIXTURES:
            raise ValueError("public invocation fixture selection is too large")
        for fixture in expected_fixtures:
            if (
                not isinstance(fixture, str)
                or PUBLIC_INVOCATION_FIXTURE_ID.fullmatch(fixture) is None
            ):
                raise ValueError("public invocation fixture selection is invalid")
        if invocation_id is None:
            invocation_id = secrets.token_hex(16)
        if (
            not isinstance(invocation_id, str)
            or re.fullmatch(r"[0-9a-f]{32}", invocation_id) is None
        ):
            raise ValueError("public invocation ID is invalid")
        self.case = case
        self.subcase = subcase
        self.command = command
        self.invocation_id = invocation_id
        self.pr_id = pr_id
        self.config_path = Path(config_path)
        self.roadmap_path = Path(roadmap_path)
        self.guide_path = Path(guide_path)
        self.expected_state_dir = (
            Path(os.path.abspath(os.fspath(expected_state_dir)))
            if expected_state_dir is not None else None
        )
        self.expected_repo = (
            Path(os.path.realpath(os.fspath(expected_repo)))
            if expected_repo is not None else None
        )
        self.expected_fixtures = tuple(expected_fixtures)
        self.expected_cli_fixtures = tuple(expected_cli_fixtures)
        self._site_table = site_table
        self._expected_definition: str | None = None
        self._inputs_before: dict[str, object] = {}
        self._before: list[object] = []
        self._after: list[object] = []
        self._expected_next: str | None = None
        self._prior: str | None = None
        self._context: str = "UNAVAILABLE"
        self._context_mismatch: str = "UNAVAILABLE"
        self._context_checked = False
        self._events: list[list[object]] = []
        self._first_window: list[list[object]] = []
        self._tail_window: deque[list[object]] = deque(
            maxlen=MAX_EVENT_WINDOW_HALF,
        )
        self._event_total = 0
        self._first_refusal: list[object] | None = None
        self._decisions: list[dict[str, object]] = []
        self._target_stack: list[object] = []
        self._pending_exceptions: dict[int, tuple[str | None, str]] = {}
        self._exit_kind = "UNAVAILABLE"
        self._exit_code: int | None = None
        self._escaping_exception_type: str | None = None
        self._escaping_code: str | None = None
        self._trace_exception: tuple[int, str | None, str] | None = None
        self._resolved_sites: dict[str, dict[int, tuple[str, str | None]]] = {}
        self._table_complete = False
        self._code_objects: dict[str, object] = {}
        self._entered = False
        self._finished = False
        self._payload: dict[str, object] | None = None
        self._previous_trace = None
        self._previous_wrappers: dict[tuple[object, str], object] = {}

    def invocation_id_matches(self, candidate: object) -> bool:
        return candidate == self.invocation_id

    def __enter__(self) -> "PublicInvocationObserver":
        if self._entered:
            raise RuntimeError("public invocation observer already entered")
        self._entered = True
        self._prepare_baseline()
        self._install_wrappers()
        code_objects = {
            "cli_main": cli.main.__code__,
            "engine_run": engine.DefaultOrchestrator.run.__code__,
            "engine_process": engine.DefaultOrchestrator.process.__code__,
            "recovery_reconcile": RecoveryCoordinator.reconcile.__code__,
        }
        self._code_objects = code_objects
        self._resolved_sites, self._table_complete = _resolve_site_table(
            code_objects, self._site_table,
        )
        self._previous_trace = sys.gettrace()
        sys.settrace(self._trace)
        return self

    def __exit__(self, exc_type, exc, traceback) -> bool:
        try:
            sys.settrace(self._previous_trace)
        finally:
            self._restore_wrappers()
        if exc_type is SystemExit:
            code = getattr(exc, "code", None)
            if type(code) is int:
                self._exit_kind, self._exit_code = "SYSTEM_EXIT", code
            elif code is None:
                self._exit_kind, self._exit_code = "SYSTEM_EXIT", 0
            else:
                self._exit_kind, self._exit_code = "SYSTEM_EXIT", 1
            self._escaping_exception_type = "SystemExit"
        elif exc_type is KeyboardInterrupt:
            self._exit_kind, self._exit_code = "SIGNAL", 130
            self._escaping_exception_type = "KeyboardInterrupt"
        elif exc is not None:
            self._exit_kind, self._exit_code = "EXCEPTION", 1
            self._escaping_exception_type = _safe_exception_type(exc)
            self._escaping_code = safe_exception_code(exc)
        elif self._exit_kind == "UNAVAILABLE":
            self._exit_kind, self._exit_code = "UNAVAILABLE", None
        self._finish()
        return False

    def record_return(self, value: object) -> None:
        if type(value) is int:
            self._exit_kind, self._exit_code = "RETURN", int(value)
        else:
            self._exit_kind, self._exit_code = "UNAVAILABLE", None

    def record_system_exit(self, exc: SystemExit) -> None:
        code = exc.code
        if type(code) is int:
            self._exit_kind, self._exit_code = "SYSTEM_EXIT", code
        elif code is None:
            self._exit_kind, self._exit_code = "SYSTEM_EXIT", 0
        else:
            self._exit_kind, self._exit_code = "SYSTEM_EXIT", 1
        self._escaping_exception_type = "SystemExit"

    def payload(self) -> dict[str, object] | None:
        if self._payload is not None:
            return validate_public_invocation(self._payload)
        if not self._finished:
            return None
        return None

    def payload_or_unavailable(self) -> dict[str, object]:
        value = self.payload()
        if value is None:
            return dict(PUBLIC_INVOCATION_UNAVAILABLE)
        return value

    # -- baseline and wrappers ------------------------------------------------

    def _prepare_baseline(self) -> None:
        config_digest = _safe_digest(self.config_path)
        roadmap_digest = _safe_digest(self.roadmap_path)
        guide_digest = _safe_digest(self.guide_path)
        try:
            loaded = load_config(self.config_path)
            self._expected_definition = loaded.definition_sha256
        except Exception:
            self._expected_definition = None
        if self.expected_state_dir is None:
            try:
                repo_path = Path(os.path.realpath(
                    _safe_resolve(self.expected_repo) or cli._repo_root()
                ))
                state_dir = Path(os.path.realpath(
                    cli.state_directory(repo_path, self.roadmap_path.resolve()),
                ))
            except Exception:
                state_dir = Path("/nonexistent-public-invocation-state")
        else:
            state_dir = self.expected_state_dir
        self._state_dir = state_dir
        before = public_state_summary(
            state_dir, self.pr_id, None, self.expected_fixtures,
        )
        counter = before[2]
        if type(counter) is int:
            self._expected_next = f"{self.pr_id}-{counter + 1:08d}"
        else:
            self._expected_next = None
        self._prior = _summary_attempt_id(before)
        self._before = public_state_summary(
            state_dir, self.pr_id, self._expected_next,
            self.expected_fixtures,
        )
        self._inputs_before = {
            "config_sha256": config_digest,
            "roadmap_sha256": roadmap_digest,
            "guide_sha256": guide_digest,
            "fixtures": list(self.expected_fixtures),
        }

    def _install_wrappers(self) -> None:
        observer = self
        original_emit = WorkflowEventLogger.emit

        def emit(wrapper_self, event, **kwargs):
            result = original_emit(wrapper_self, event, **kwargs)
            name = event if (
                isinstance(event, str)
                and PUBLIC_INVOCATION_EVENT_NAME.fullmatch(event)
            ) else "UNSPECIFIED"
            state = kwargs.get("state")
            stage = state if (
                isinstance(state, str) and state in PUBLIC_INVOCATION_STAGES
            ) else None
            code = kwargs.get("error_code")
            if not public_invocation_code_valid(code):
                code = None
            observer._record_event(
                "EMIT", name, stage, None, code,
            )
            return result

        original_begin = engine.DefaultOrchestrator._begin_attempt

        def begin_attempt(wrapper_self, pid, stage):
            result = original_begin(wrapper_self, pid, stage)
            attempt = result.get("id") if isinstance(result, dict) else None
            record_stage = result.get("stage") if isinstance(result, dict) else None
            observer._record_event(
                "ADMISSION", "ATTEMPT_ADMITTED",
                record_stage if record_stage in PUBLIC_INVOCATION_STAGES else None,
                attempt if public_invocation_attempt_valid(attempt) else None,
                None,
            )
            return result

        original_transition = engine.DefaultOrchestrator.transition

        def transition(wrapper_self, pid, stage, reason="", *, disposition=None):
            result = original_transition(
                wrapper_self, pid, stage, reason, disposition=disposition,
            )
            attempt = None
            try:
                entry = wrapper_self.entry(pid)
                execution = entry.get("execution") if isinstance(entry, dict) else None
                candidate = execution.get("id") if isinstance(execution, dict) else None
                if public_invocation_attempt_valid(candidate):
                    attempt = candidate
            except Exception:
                attempt = None
            observer._record_event(
                "TRANSITION", "STATE_TRANSITION",
                stage if stage in PUBLIC_INVOCATION_STAGES else None,
                attempt, None,
            )
            return result

        original_write_operation = FixtureStore.write_operation

        def write_operation(wrapper_self, record):
            result = original_write_operation(wrapper_self, record)
            name = "FIXTURE_OPERATION_WRITE"
            stage = record.get("stage") if isinstance(record, dict) else None
            attempt = record.get("operation_id") if isinstance(record, dict) else None
            code = None
            if isinstance(record, dict):
                error = record.get("error")
                if isinstance(error, dict) and public_invocation_code_valid(error.get("code")):
                    code = error.get("code")
            observer._record_event(
                "OPERATION_WRITE", name,
                stage if stage in PUBLIC_INVOCATION_STAGES else None,
                attempt if public_invocation_attempt_valid(attempt) else None,
                code,
            )
            return result

        for owner, attribute, replacement in (
            (WorkflowEventLogger, "emit", emit),
            (engine.DefaultOrchestrator, "_begin_attempt", begin_attempt),
            (engine.DefaultOrchestrator, "transition", transition),
            (FixtureStore, "write_operation", write_operation),
        ):
            key = (owner, attribute)
            self._previous_wrappers[key] = getattr(owner, attribute)
            setattr(owner, attribute, replacement)

    def _restore_wrappers(self) -> None:
        for (owner, attribute), original in self._previous_wrappers.items():
            setattr(owner, attribute, original)
        self._previous_wrappers.clear()

    # -- bounded event window -------------------------------------------------

    def _record_event(
        self, kind: str, name: str, stage: object,
        attempt: object, code: object,
    ) -> None:
        if kind not in PUBLIC_INVOCATION_EVENT_KINDS:
            return
        if not isinstance(name, str) or PUBLIC_INVOCATION_EVENT_NAME.fullmatch(name) is None:
            name = "UNSPECIFIED"
        if not isinstance(stage, str) or stage not in PUBLIC_INVOCATION_STAGES:
            stage = None
        if not public_invocation_attempt_valid(attempt):
            attempt = None
        if not public_invocation_code_valid(code):
            code = None
        self._event_total += 1
        if self._event_total > PUBLIC_INVOCATION_MAX_EVENT_COUNT:
            self._event_total = PUBLIC_INVOCATION_MAX_EVENT_COUNT
            return
        event: list[object] = [
            self._event_total, kind, name, stage, attempt, code,
        ]
        if self._event_total <= MAX_EVENT_WINDOW_HALF:
            self._first_window.append(event)
        else:
            self._tail_window.append(event)
        if self._first_refusal is None and (
            code is not None or stage in ("STOPPED", "BLOCKED")
            or name in (
                "WORKFLOW_STOPPED", "WORKFLOW_SELECTION_BLOCKED",
                "RECOVERY_BLOCKED", "STRUCTURED_PROTOCOL_RETRY_REFUSED",
            )
        ):
            self._first_refusal = list(event)

    def _retained_events(self) -> list[list[object]]:
        if self._event_total <= MAX_EVENT_WINDOW_HALF:
            return [list(item) for item in self._first_window]
        tail = [list(item) for item in self._tail_window]
        return [list(item) for item in self._first_window] + tail

    # -- narrow trace ---------------------------------------------------------

    def _check_context(self, frame) -> None:
        if self._context_checked:
            return
        context = frame.f_locals.get("context")
        if context is None:
            orchestrator = frame.f_locals.get("self")
            context = getattr(orchestrator, "context", None)
        if context is None:
            return
        self._context_checked = True
        mismatches: list[str] = []
        expected_repo = _safe_resolve(self.expected_repo) if self.expected_repo else None
        if expected_repo is None:
            mismatches.append("REPOSITORY")
        elif _safe_resolve(getattr(context, "repo", None)) != expected_repo:
            mismatches.append("REPOSITORY")
        expected_roadmap = _safe_resolve(self.roadmap_path)
        if expected_roadmap is None:
            mismatches.append("ROADMAP")
        elif _safe_resolve(getattr(context, "roadmap", None)) != expected_roadmap:
            mismatches.append("ROADMAP")
        expected_state = _safe_resolve(self.expected_state_dir)
        if expected_state is None:
            mismatches.append("STATE_DIR")
        elif _safe_resolve(getattr(context, "state_dir", None)) != expected_state:
            mismatches.append("STATE_DIR")
        definition = getattr(context, "configuration_definition_sha256", None)
        config_sha = getattr(context, "configuration_sha256", None)
        baseline_config = self._inputs_before.get("config_sha256")
        if (
            self._expected_definition is None
            or definition != self._expected_definition
            or baseline_config is None
            or config_sha != baseline_config
        ):
            mismatches.append("CONFIG_DEFINITION")
        if tuple(getattr(context, "fixture_selection", ()) or ()) != self.expected_cli_fixtures:
            mismatches.append("FIXTURE_SELECTION")
        if not mismatches:
            self._context = "MATCH"
            self._context_mismatch = "NONE"
        else:
            self._context = "MISMATCH"
            if len(mismatches) == 1:
                self._context_mismatch = mismatches[0]
            else:
                self._context_mismatch = "MULTIPLE"

    def _decision_depth(self) -> int:
        return len(self._target_stack)

    def _add_decision(
        self, frame, site: str, static_code: str | None,
        pending_code: str | None, pending_type: str | None,
    ) -> None:
        if len(self._decisions) >= MAX_DECISIONS_KEPT:
            return
        code = pending_code if pending_code is not None else static_code
        if self._decisions:
            previous = self._decisions[-1]
            if (
                previous["frame"] == id(frame)
                and previous["line"] == frame.f_lineno
                and previous["site"] == site
            ):
                if previous["code"] is None and code is not None:
                    previous["code"] = code
                if (
                    previous["exception_type"] is None
                    and pending_type is not None
                ):
                    previous["exception_type"] = pending_type
                return
        self._decisions.append({
            "frame": id(frame),
            "line": frame.f_lineno,
            "depth": self._decision_depth(),
            "site": site,
            "code": code,
            "exception_type": pending_type,
        })

    def _trace(self, frame, event, arg):
        function_key = None
        code = frame.f_code
        for key, code_object in self._code_objects.items():
            if code is code_object:
                function_key = key
                break
        if function_key is None:
            return None
        if event == "call":
            self._target_stack.append(frame)
            if function_key in ("engine_run", "engine_process"):
                self._check_context(frame)
            return self._trace
        if event == "line":
            if function_key == "cli_main" and not self._context_checked:
                self._check_context(frame)
            entry = self._resolved_sites.get(function_key, {}).get(frame.f_lineno)
            if entry is not None and entry[0] not in EXCEPTION_ONLY_SITES:
                pending = None
                if entry[0] in PENDING_EXCEPTION_SITES:
                    pending = self._pending_exceptions.pop(id(frame), None)
                pending_code, pending_type = (
                    (pending[0], pending[1]) if pending is not None else (None, None)
                )
                self._add_decision(
                    frame, entry[0], entry[1], pending_code, pending_type,
                )
            return self._trace
        if event == "exception":
            exc = arg[1] if isinstance(arg, tuple) and len(arg) > 1 else None
            if isinstance(exc, BaseException):
                exception_type = _safe_exception_type(exc)
                exception_code = safe_exception_code(exc)
                self._pending_exceptions[id(frame)] = (
                    exception_code, exception_type,
                )
                matched = None
                for decision in reversed(self._decisions):
                    if (
                        decision["frame"] == id(frame)
                        and decision["line"] == frame.f_lineno
                        and (
                            decision["code"] is None
                            or decision["site"] in PENDING_EXCEPTION_SITES
                        )
                    ):
                        matched = decision
                        break
                if matched is not None:
                    if matched["code"] is None:
                        matched["code"] = exception_code
                    if matched["exception_type"] is None:
                        matched["exception_type"] = exception_type
                entry = self._resolved_sites.get(function_key, {}).get(frame.f_lineno)
                if entry is not None and entry[0] in EXCEPTION_ONLY_SITES:
                    self._add_decision(
                        frame, entry[0], entry[1], exception_code, exception_type,
                    )
                depth = self._decision_depth()
                if (
                    self._trace_exception is None
                    or depth >= self._trace_exception[0]
                ):
                    self._trace_exception = (
                        depth, exception_code, exception_type,
                    )
            return self._trace
        if event == "return":
            self._pending_exceptions.pop(id(frame), None)
            if self._target_stack and self._target_stack[-1] is frame:
                self._target_stack.pop()
            return None
        return self._trace

    # -- record finalization --------------------------------------------------

    def _terminal(self) -> dict[str, object]:
        if self._exit_kind == "UNAVAILABLE":
            return {
                "exit_kind": "UNAVAILABLE",
                "exit_code": None,
                "site": "UNAVAILABLE",
                "code": None,
                "exception_type": None,
                "decision_count": 0,
            }
        if not self._decisions:
            trace_code = self._trace_exception[1] if self._trace_exception else None
            trace_type = self._trace_exception[2] if self._trace_exception else None
            return {
                "exit_kind": self._exit_kind,
                "exit_code": self._exit_code,
                "site": "UNAVAILABLE",
                "code": self._escaping_code or trace_code,
                "exception_type": self._escaping_exception_type or trace_type,
                "decision_count": 0,
            }
        max_depth = max(int(item["depth"]) for item in self._decisions)
        candidates = [
            item for item in self._decisions
            if int(item["depth"]) == max_depth
        ]
        distinct = {
            (item["site"], item["code"], item["exception_type"])
            for item in candidates
        }
        if len(distinct) == 1:
            chosen = candidates[-1]
            site = str(chosen["site"])
            code = chosen["code"]
            exception_type = chosen["exception_type"]
        else:
            site = "AMBIGUOUS"
            code = None
            exception_type = None
        if code is None:
            code = self._escaping_code if self._exit_kind in (
                "EXCEPTION", "SYSTEM_EXIT",
            ) else None
        if exception_type is None and self._exit_kind == "EXCEPTION":
            exception_type = self._escaping_exception_type
        if not public_invocation_code_valid(code):
            code = None
        return {
            "exit_kind": self._exit_kind,
            "exit_code": self._exit_code,
            "site": site,
            "code": code,
            "exception_type": exception_type,
            "decision_count": min(len(self._decisions), 1000),
        }

    def _finish(self) -> None:
        if self._finished:
            return
        self._finished = True
        if self._context == "UNAVAILABLE" and not self._context_checked:
            self._context = "NOT_CONSTRUCTED"
            self._context_mismatch = "NOT_APPLICABLE"
        inputs_changed = any(
            _safe_digest(path) != self._inputs_before.get(field)
            for path, field in (
                (self.config_path, "config_sha256"),
                (self.roadmap_path, "roadmap_sha256"),
                (self.guide_path, "guide_sha256"),
            )
        )
        if inputs_changed:
            self._context = "MISMATCH"
            self._context_mismatch = "INPUT_CHANGED"
        after = public_state_summary(
            self._state_dir, self.pr_id, self._expected_next,
            self.expected_fixtures,
        )
        self._after = after
        retained = self._retained_events()
        admission = derive_admission(
            self._before, self._after, self._expected_next, retained,
        )
        terminal = self._terminal()
        events_count = self._event_total
        overflow = max(0, events_count - len(retained))
        inputs = {
            "config_sha256": self._inputs_before.get("config_sha256"),
            "roadmap_sha256": self._inputs_before.get("roadmap_sha256"),
            "guide_sha256": self._inputs_before.get("guide_sha256"),
            "repository": (
                "MATCH" if self._context != "UNAVAILABLE" and not inputs_changed
                else "UNAVAILABLE"
            ),
            "state_location": (
                "MATCH" if self.expected_state_dir is not None
                and _safe_resolve(self.expected_state_dir) == _safe_resolve(self._state_dir)
                else "UNAVAILABLE"
            ),
            "context": self._context,
            "context_mismatch": self._context_mismatch,
            "fixtures": list(self.expected_fixtures),
        }
        # Repository match reflects the actual context comparison when one was
        # available; an unmatchable expectation remains UNAVAILABLE.
        if self._context == "MATCH":
            inputs["repository"] = "MATCH"
        elif self._context == "MISMATCH" and self._context_mismatch in (
            "REPOSITORY", "MULTIPLE",
        ):
            inputs["repository"] = "MISMATCH"
        elif self._context == "NOT_CONSTRUCTED":
            inputs["repository"] = "UNAVAILABLE"
        if not self._table_complete and terminal["site"] != "UNAVAILABLE":
            pass
        if terminal["site"] == "UNAVAILABLE" and self._exit_kind != "UNAVAILABLE":
            site_limited = True
        else:
            site_limited = False
        evidence = "AVAILABLE"
        if (
            terminal["exit_kind"] == "UNAVAILABLE"
            or terminal["site"] in ("UNAVAILABLE", "AMBIGUOUS")
            or site_limited
            or admission == "UNKNOWN"
            or inputs["context"] != "MATCH"
            or inputs["context_mismatch"] not in ("NONE", "NOT_APPLICABLE")
            or inputs["repository"] != "MATCH"
            or inputs["state_location"] != "MATCH"
            or self._before[0] in ("INVALID", "UNAVAILABLE")
            or self._after[0] in ("INVALID", "UNAVAILABLE")
            or self._before[6] == "INVALID" or self._after[6] == "INVALID"
            or self._before[8] == "INVALID" or self._after[8] == "INVALID"
        ):
            evidence = "LIMITED"
        if terminal["exit_kind"] == "UNAVAILABLE":
            evidence = "UNAVAILABLE"
        marker_status = (
            "NOT_APPLICABLE" if self.case == "P25" else "UNAVAILABLE"
        )
        candidate = {
            "version": 1,
            "invocation_id": self.invocation_id,
            "case": self.case,
            "subcase": self.subcase,
            "command": self.command,
            "inputs": inputs,
            "prior_attempt_id": self._prior,
            "expected_next_attempt_id": self._expected_next,
            "before": list(self._before),
            "after": list(after),
            "events": retained,
            "event_count": events_count,
            "events_overflow": overflow,
            "first_refusal": (
                list(self._first_refusal)
                if self._first_refusal is not None else None
            ),
            "terminal": terminal,
            "admission": admission,
            "marker": {"status": marker_status, "attempt_id": None},
            "signal": {"sent": None, "target_current": None},
            "evidence_status": evidence,
        }
        self._payload = validate_public_invocation(candidate)

    def payload_for_parent(
        self, *, marker_status: str, marker_attempt_id: str | None,
        signal_sent: bool | None, signal_target_current: bool | None,
    ) -> dict[str, object]:
        """Re-finalize the observer record with parent-observed facts."""
        self._finish()
        if self._payload is None:
            return dict(PUBLIC_INVOCATION_UNAVAILABLE)
        record = dict(self._payload)
        record["marker"] = {
            "status": marker_status,
            "attempt_id": marker_attempt_id,
        }
        record["signal"] = {
            "sent": signal_sent,
            "target_current": signal_target_current,
        }
        evidence = record["evidence_status"]
        if (
            marker_status not in ("FRESH_LIVE", "NOT_APPLICABLE")
            and evidence == "AVAILABLE"
        ):
            evidence = "LIMITED"
        record["evidence_status"] = evidence
        normalized = validate_public_invocation(record)
        self._payload = normalized
        return (
            normalized if normalized is not None
            else dict(PUBLIC_INVOCATION_UNAVAILABLE)
        )


def combine_parent_child_invocation(
    child_record: object, *,
    invocation_id: str,
    actual_exit_code: object,
    after_summary: list[object],
    expected_fixtures: tuple[str, ...],
    pr_id: str,
    expected_next_attempt_id: str | None,
    marker_status: str,
    marker_attempt_id: str | None,
    signal_sent: bool | None,
    signal_target_current: bool | None,
) -> dict[str, object]:
    """Revalidate a child record and attach the parent's own after snapshot."""
    child = validate_public_invocation(child_record)
    if child is None:
        return dict(PUBLIC_INVOCATION_UNAVAILABLE)
    if (
        child["case"] != "P28"
        or child["invocation_id"] != invocation_id
    ):
        return dict(PUBLIC_INVOCATION_UNAVAILABLE)
    terminal = child["terminal"]
    if terminal["exit_kind"] == "UNAVAILABLE":
        return dict(PUBLIC_INVOCATION_UNAVAILABLE)
    if type(actual_exit_code) is not int or terminal["exit_code"] != actual_exit_code:
        return dict(PUBLIC_INVOCATION_UNAVAILABLE)
    record = dict(child)
    before = list(record["before"])
    record["after"] = list(after_summary)
    events = [list(event) for event in record["events"]]
    admission = derive_admission(
        before, after_summary, expected_next_attempt_id, events,
    )
    record["admission"] = admission
    record["marker"] = {
        "status": marker_status,
        "attempt_id": marker_attempt_id,
    }
    record["signal"] = {
        "sent": signal_sent,
        "target_current": signal_target_current,
    }
    evidence = record["evidence_status"]
    if (
        after_summary != child["after"]
        or admission != child["admission"]
        or marker_status != "FRESH_LIVE"
        or admission == "UNKNOWN"
    ):
        if evidence == "AVAILABLE":
            evidence = "LIMITED"
    record["evidence_status"] = evidence
    normalized = validate_public_invocation(record)
    return (
        normalized if normalized is not None
        else dict(PUBLIC_INVOCATION_UNAVAILABLE)
    )
