"""Local, advisory diagnostics for a historical failed coding invocation.

Local inspection uses no model, runner, authentication refresh, worktree
command or recovery admission. An optional original-adapter advisory
assessment receives only the disclosed notice and non-operational metadata.
"""
from __future__ import annotations

import io
import json
import re
from pathlib import Path
from typing import Any

from . import config_history
from .diagnostic_state import (
    MAX_JOURNAL_BYTES, _artifact_label, _read_relative, _read_state, safe_text,
)
from .pr_identifiers import validate_pr_identifier
from .prompt_artifacts import MAX_INPUT_BYTES, fingerprint, valid_fingerprint
from .provider_diagnostics import (
    CYBER_NOTICE as CYBER_NOTICE, CYBER_NOTICE_FULL, POLICY_NOTICES, assess_security_notice,
    diagnostic_identity,
)

MAX_TRANSCRIPT_BYTES = 128 * 1024 * 1024
MAX_EVENT_BYTES = 4 * 1024 * 1024
MAX_EVENTS = 1_000_000
MAX_HISTORY = 10_000
CODING_STAGES = {"CODE", "CODE_FIXUP"}
# Recognize the explicitly disclosed provider message, not arbitrary tool
# output, assistant prose, or inferred policy criteria. Never echo a raw
# provider message containing potentially sensitive payloads.



def _attempt_id(pid: str, value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(re.escape(pid) + r"-[0-9]{8,}", value) is not None


def _select_failure(entry: dict, pid: str, attempt: str | None) -> dict:
    rows = entry.get("step_results")
    if not isinstance(rows, list) or len(rows) > MAX_HISTORY:
        raise ValueError("DIAGNOSTIC_HISTORY_UNAVAILABLE: no bounded step-result history")
    if attempt is not None and not _attempt_id(pid, attempt):
        raise ValueError("DIAGNOSTIC_ATTEMPT_INVALID")
    candidates = [
        row for row in rows
        if isinstance(row, dict) and row.get("step") == "code"
        and row.get("stage") in CODING_STAGES and row.get("execution_status") == "FAILED"
        and _attempt_id(pid, row.get("attempt_id"))
        and (attempt is None or row["attempt_id"] == attempt)
    ]
    if not candidates:
        raise ValueError("DIAGNOSTIC_FAILURE_NOT_FOUND: no matching failed coding attempt")
    if attempt is None:
        attempt = candidates[-1]["attempt_id"]
    matching = [row for row in rows if isinstance(row, dict) and row.get("attempt_id") == attempt]
    if len(matching) != 1:
        raise ValueError("DIAGNOSTIC_ATTEMPT_AMBIGUOUS")
    return matching[0]


def _journal(directory: Path, state: dict, entry: dict, pid: str, row: dict) -> tuple[dict, dict]:
    aid = row["attempt_id"]
    record = json.loads(_read_relative(directory, ("attempts", pid, aid + ".json"), MAX_JOURNAL_BYTES))
    if (not isinstance(record, dict) or record.get("id") != aid or record.get("pr_id") != pid
            or record.get("status") != "FAILED" or record.get("stage") != row["stage"]
            or record.get("step_result") != row or record.get("reason_code") != row.get("error_code")
            or not isinstance(record.get("finished_at"), str)):
        raise ValueError("DIAGNOSTIC_JOURNAL_MISMATCH")
    # A preflight failure has no admitted worker, no historical prompt and
    # no terminal transcript. Do not substitute the current TOML identity.
    if record.get("launch_state") != "LAUNCHED":
        return record, {}
    admissions = entry.get("step_attempt_admissions")
    if not isinstance(admissions, list) or len(admissions) > MAX_HISTORY:
        raise ValueError("DIAGNOSTIC_ADMISSION_UNAVAILABLE")
    matches = [a for a in admissions if isinstance(a, dict) and a.get("attempt_id") == aid]
    budget = record.get("attempt_budget")
    if (len(matches) != 1 or not isinstance(budget, dict)
            or matches[0].get("number") != budget.get("number")
            or matches[0].get("stage") != record["stage"] or matches[0].get("step") != "code"
            or not config_history.admission_identity_valid(state, record, matches[0])):
        raise ValueError("DIAGNOSTIC_ADMISSION_MISMATCH")
    identity = config_history.historical_agent(state, record, "code")
    return record, identity


def _prompt_evidence(directory: Path, label: str, pid: str, record: dict, identity: dict) -> tuple[dict, str]:
    aid = record["id"]
    raw = record.get("prompt_input")
    if record.get("prompt_provenance_version") != 1 or not isinstance(raw, dict):
        raise ValueError("DIAGNOSTIC_PROMPT_UNAVAILABLE")
    parts = ("inputs", label)
    paths = {key: directory.joinpath(*parts, aid + suffix) for key, suffix in (
        ("path", ".prompt.md"), ("manifest_path", ".manifest.json"),
    )}
    for key, prefix in (("path", ""), ("manifest_path", "manifest_")):
        pin = {"sha256": raw.get(prefix + "sha256"), "size_bytes": raw.get(prefix + "size_bytes")}
        if raw.get(key) != str(paths[key]) or not valid_fingerprint(pin):
            raise ValueError("DIAGNOSTIC_PROMPT_PIN_INVALID")
        data = _read_relative(directory, (*parts, paths[key].name), MAX_INPUT_BYTES)
        if fingerprint(data) != pin:
            raise ValueError("DIAGNOSTIC_PROMPT_DIGEST_MISMATCH")
        if key == "manifest_path":
            manifest = json.loads(data)
    phase = "fixup" if record["stage"] == "CODE_FIXUP" else "code"
    if (not isinstance(manifest, dict) or manifest.get("version") != 1
            or manifest.get("pr_id") != pid or manifest.get("attempt_id") != aid
            or manifest.get("stage") != record["stage"] or manifest.get("phase") != phase
            or manifest.get("adapter") != identity
            or manifest.get("prompt") != {"path": raw["path"], "sha256": raw["sha256"],
                                          "size_bytes": raw["size_bytes"]}
            or not isinstance(manifest.get("sources"), list)):
        raise ValueError("DIAGNOSTIC_MANIFEST_MISMATCH")
    plans = [source for source in manifest["sources"]
             if isinstance(source, dict) and source.get("role") == "active_plan"]
    if len(plans) != 1 or not isinstance(plans[0].get("path"), str):
        raise ValueError("DIAGNOSTIC_PLAN_UNAVAILABLE")
    name = Path(plans[0]["path"]).name
    match = re.fullmatch(r"plan-fixup-([1-9][0-9]{0,7})\.md", name)
    if phase == "code" and name == "plan.md":
        revision = "0"
    elif phase == "fixup" and match:
        revision = match[1]
    else:
        raise ValueError("DIAGNOSTIC_PLAN_MISMATCH")
    plan_path = directory / "artifacts" / label / name
    if plans[0]["path"] != str(plan_path):
        raise ValueError("DIAGNOSTIC_PLAN_PATH_INVALID")
    plan_pin = {"sha256": plans[0].get("sha256"), "size_bytes": plans[0].get("size_bytes")}
    if not valid_fingerprint(plan_pin):
        raise ValueError("DIAGNOSTIC_PLAN_PIN_INVALID")
    # Verify the frozen plan, but neither return nor execute its contents.
    if fingerprint(_read_relative(directory, ("artifacts", label, name), MAX_INPUT_BYTES)) != plan_pin:
        raise ValueError("DIAGNOSTIC_PLAN_DIGEST_MISMATCH")
    return {
        "prompt": str(paths["path"]), "manifest": str(paths["manifest_path"]),
        "plan": str(plan_path), "plan_sha256": plan_pin["sha256"],
        "prompt_sha256": raw["sha256"], "provenance": "VERIFIED_LOCAL_PINS",
    }, f"{phase}-{revision}-{aid}"


def _terminal_notice(adapter: str, raw: bytes) -> dict:
    """Report only root terminal evidence and aggregate activity, never tool payloads."""
    count = malformed = 0
    terminal_kind = None
    terminal_message: object = None
    activities = {"file_changes_completed": 0, "commands_completed": 0, "tool_calls_completed": 0}
    for line in io.BytesIO(raw):
        if not line.strip():
            continue
        count += 1
        if count > MAX_EVENTS or len(line) > MAX_EVENT_BYTES:
            raise ValueError("DIAGNOSTIC_TRANSCRIPT_LIMIT")
        try:
            event = json.loads(line)
        except (ValueError, UnicodeError, RecursionError):
            malformed += 1
            continue
        if not isinstance(event, dict):
            malformed += 1
            continue
        kind = event.get("type")
        if adapter == "codex":
            if kind in ("error", "turn.failed"):
                detail = event.get("error")
                terminal_kind = kind
                terminal_message = detail.get("message") if isinstance(detail, dict) else event.get("message")
                # The adapter stops on the first such root event; bytes after
                # it are not additional accepted execution evidence.
                break
            if kind == "item.completed":
                item = event.get("item")
                if isinstance(item, dict):
                    if item.get("type") == "file_change":
                        activities["file_changes_completed"] += 1
                    elif item.get("type") == "command_execution":
                        activities["commands_completed"] += 1
        elif adapter == "pi" and event.get("parentToolCallId") is None:
            if kind == "agent_start":
                terminal_kind = terminal_message = None
            elif kind == "message_end":
                message = event.get("message")
                if isinstance(message, dict) and message.get("role") == "assistant":
                    terminal_kind = "assistant_error" if message.get("stopReason") == "error" else None
                    terminal_message = message.get("errorMessage") if terminal_kind else None
            elif kind == "tool_execution_end":
                activities["tool_calls_completed"] += 1
    notice = None
    classification = "RESTRICTION_UNDETERMINED"
    if malformed == 0 and terminal_kind is not None and isinstance(terminal_message, str):
        for message, code in POLICY_NOTICES:
            if terminal_message.startswith(message):
                classification = code
                notice = CYBER_NOTICE_FULL if terminal_message.startswith(CYBER_NOTICE_FULL) else message
                break
    return {
        "classification": classification, "provider_notice": notice,
        "root_terminal_event": terminal_kind, "events_examined": count,
        "malformed_events": malformed, "observed_activity": activities,
        "trigger": "UNKNOWN",
        "scope": "UNKNOWN",
    }


def diagnose(directory: Path, pid: str, *, attempt: str | None = None,
             provider_assessment: bool = False,
             assessment_overrides: dict[str, str] | None = None) -> dict[str, Any]:
    """Inspect the original failed coding evidence, even after REPLAN/BLOCKER."""
    if assessment_overrides and not provider_assessment:
        raise ValueError("DIAGNOSTIC_OVERRIDE_WITH_LOCAL_ONLY")
    validate_pr_identifier(pid)
    directory = directory.absolute()
    state, status = _read_state(directory)
    if state is None or status != "PRESENT" or pid not in state["prs"]:
        raise ValueError("DIAGNOSTIC_STATE_UNAVAILABLE: use the original checkout and roadmap")
    entry = state["prs"][pid]
    label = _artifact_label(pid, entry)
    row = _select_failure(entry, pid, attempt)
    record, identity = _journal(directory, state, entry, pid, row)
    report: dict[str, Any] = {
        "version": 1, "pr_id": pid, "attempt_id": record["id"],
        "failed_stage": record["stage"], "current_stage": safe_text(entry.get("stage")),
        "error_code": safe_text(record.get("reason_code")),
        "failure_category": safe_text(row.get("failure_category")),
        "finished_at": safe_text(record["finished_at"]),
        "historical_agent": {key: safe_text(identity[key]) for key in
                             ("adapter", "provider", "model", "reasoning_effort") if key in identity},
        "configuration_revision": record.get("configuration_revision"),
        "journal": str(directory / "attempts" / pid / (record["id"] + ".json")),
        "classification": "RESTRICTION_UNDETERMINED", "trigger": "UNKNOWN", "scope": "UNKNOWN",
        "provider_notice": None, "evidence_status": "UNAVAILABLE",
        "provider_assessment": {"status": "NOT_APPLICABLE"},
        "qualification": "NOT_ESTABLISHED_BY_DIAGNOSTICS",
        "admission": "NO_AUTHORIZATION",
        "limitations": [
            "The provider's internal decision and specific trigger are not exposed by this diagnostic.",
            "Observed activity is not evidence of causation. No blocked request is replayed or probed.",
            "Resolve provider restrictions through the provider's approved process; this report does not authorize coding.",
            "Raw prompts, commands, outputs and arbitrary provider text are not included. Inspect private artifacts locally.",
        ],
    }
    if not identity:
        report["evidence_status"] = "WORKER_NOT_LAUNCHED"
        return report
    if identity.get("adapter") not in ("codex", "pi"):
        report["evidence_status"] = "ADAPTER_UNSUPPORTED"
        return report
    try:
        evidence, stem = _prompt_evidence(directory, label, pid, record, identity)
        report["inputs"] = evidence
        report["stdout"] = str(directory / "artifacts" / label / (stem + ".stdout"))
        report["stderr"] = str(directory / "artifacts" / label / (stem + ".stderr"))
        report["progress"] = str(directory / "artifacts" / label / (stem + ".progress.jsonl"))
        raw = _read_relative(directory, ("artifacts", label, stem + ".stdout"), MAX_TRANSCRIPT_BYTES)
        report.update(_terminal_notice(identity["adapter"], raw))
        if identity["adapter"] == "pi" and report["classification"] == "RESTRICTION_UNDETERMINED":
            from .adapters.pi import credit_failure_from_transcript
            if credit_failure_from_transcript(raw, provider=identity["provider"], model=identity["model"]):
                report["classification"] = "PROVIDER_CREDIT_EXHAUSTED"
        report["evidence_status"] = "LOCAL_TRANSCRIPT_OBSERVED"
    except (OSError, ValueError, TypeError, RecursionError):
        report["evidence_status"] = "MISSING_INVALID_OR_UNSAFE_EVIDENCE"
    notice = report.get("provider_notice")
    if report["evidence_status"] == "LOCAL_TRANSCRIPT_OBSERVED" and isinstance(notice, str):
        if provider_assessment:
            selected_identity = diagnostic_identity(identity, assessment_overrides)
            report["provider_assessment"] = assess_security_notice(selected_identity, notice, report)
            report["provider_assessment"]["identity_source"] = (
                "EXPLICIT_OVERRIDE" if assessment_overrides else "HISTORICAL"
            )
            report["provider_assessment"]["requested_identity"] = selected_identity
        else:
            report["provider_assessment"] = {"status": "SKIPPED_LOCAL_ONLY"}
    return report
