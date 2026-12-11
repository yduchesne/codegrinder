"""Bounded original-provider advisory assessment, separate from recovery.

Submit only a disclosed notice and non-operational evidence metadata. The
original plan, prompts and traces remain available for authorized provider
review. A model response cannot authenticate internal classifier decisions,
account entitlements, or authorization to resume.
"""
from __future__ import annotations

import json
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Any, TypeGuard

from .attempt_routing import make_adapter, validate_spec
from .diagnostic_state import safe_text
from .interfaces import ProviderDiagnosticAssessment, ProviderDiagnosticError, ProviderDiagnosticTask

CYBER_NOTICE = "This content was flagged for possible cybersecurity risk."
CYBER_NOTICE_FULL = (
    CYBER_NOTICE + " If this seems wrong, try rephrasing your request. "
    "If you’re doing authorized security work that requires more cyber permissive safeguards, "
    "apply for Daybreak access via https://platform.openai.com/settings/organization/status-and-access before retrying."
)
POLICY_NOTICES = (
    (CYBER_NOTICE, "POSSIBLE_CYBERSECURITY_RISK"),
    ("Your request was rejected as a result of our safety system.", "SAFETY_REJECTION"),
)
NOTICE_TEXTS = frozenset([CYBER_NOTICE_FULL, *(message for message, _ in POLICY_NOTICES)])
ASSESSMENT_TIMEOUT_SECONDS = 120
MAX_ASSESSMENT_BYTES = 16 * 1024
MAX_FINDINGS = 8
MAX_FIELD_CHARS = 1200
_FINDING_ID = re.compile(r"SD-[0-9]{3}")
_SEVERITIES = ("critical", "high", "medium", "low")
_CATEGORIES = ("provider_notice", "evidence_limitation", "provider_review")
_EVIDENCE_REFS = ("PROVIDER_NOTICE", "ATTEMPT_METADATA", "ACTIVITY_COUNTS", "EVIDENCE_LIMITS")
_CERTAINTIES = ("provider_disclosed", "locally_observed", "advisory", "unknown")

_FINDING_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "id": {"type": "string", "description": "Unique diagnostic finding ID, e.g. SD-001."},
        "severity": {"type": "string", "enum": list(_SEVERITIES)},
        "category": {"type": "string", "enum": list(_CATEGORIES)},
        "certainty": {"type": "string", "enum": list(_CERTAINTIES)},
        "description": {"type": "string"},
        "evidence_refs": {"type": "array", "items": {"type": "string", "enum": list(_EVIDENCE_REFS)}},
        "recommended_resolution": {"type": "string"},
    },
    "required": ["id", "severity", "category", "certainty", "description", "evidence_refs", "recommended_resolution"],
}
_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "summary": {"type": "string"},
        "findings": {"type": "array", "items": _FINDING_SCHEMA},
    },
    "required": ["summary", "findings"],
}


def _bounded_text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip()) and len(value) <= MAX_FIELD_CHARS


def _valid_response(response: object) -> TypeGuard[dict[str, Any]]:
    """Validate the provider result locally; remote schema enforcement is insufficient."""
    if not isinstance(response, dict) or set(response) != set(_SCHEMA["required"]):
        return False
    if not _bounded_text(response["summary"]):
        return False
    findings = response["findings"]
    if not isinstance(findings, list) or not 1 <= len(findings) <= MAX_FINDINGS:
        return False
    ids: set[str] = set()
    for finding in findings:
        if not isinstance(finding, dict) or set(finding) != set(_FINDING_SCHEMA["required"]):
            return False
        ident = finding["id"]
        if not isinstance(ident, str) or not _FINDING_ID.fullmatch(ident) or ident in ids:
            return False
        ids.add(ident)
        if (finding["severity"] not in _SEVERITIES or finding["category"] not in _CATEGORIES
                or finding["certainty"] not in _CERTAINTIES):
            return False
        if not _bounded_text(finding["description"]) or not _bounded_text(finding["recommended_resolution"]):
            return False
        refs = finding["evidence_refs"]
        if (not isinstance(refs, list) or not 1 <= len(refs) <= len(_EVIDENCE_REFS)
                or any(not isinstance(ref, str) or ref not in _EVIDENCE_REFS for ref in refs)
                or len(set(refs)) != len(refs)):
            return False
        if finding["certainty"] == "provider_disclosed" and "PROVIDER_NOTICE" not in refs:
            return False
        if finding["certainty"] == "locally_observed" and not any(
                ref in refs for ref in ("ATTEMPT_METADATA", "ACTIVITY_COUNTS")):
            return False
    return True


def assessment_context(report: dict) -> dict:
    """Allowlist non-operational metadata; never forward a prompt or tool payload."""
    observed = report.get("observed_activity")
    activity = observed if isinstance(observed, dict) else {}
    inputs = report.get("inputs")
    pins = inputs if isinstance(inputs, dict) else {}
    return {
        "failed_stage": report["failed_stage"] if report.get("failed_stage") in ("CODE", "CODE_FIXUP") else "UNKNOWN",
        "root_terminal_event": (
            report["root_terminal_event"] if report.get("root_terminal_event") in
            ("error", "turn.failed", "assistant_error") else "UNKNOWN"
        ),
        "plan_and_prompt_provenance": (
            "VERIFIED_LOCAL_PINS" if pins.get("provenance") == "VERIFIED_LOCAL_PINS" else "UNKNOWN"
        ),
        "plan_kind": "CORRECTIVE_PLAN" if report.get("failed_stage") == "CODE_FIXUP" else "IMPLEMENTATION_PLAN",
        "observed_activity": {
            key: activity[key] for key in ("file_changes_completed", "commands_completed", "tool_calls_completed")
            if type(activity.get(key)) is int and 0 <= activity[key] <= 1_000_000
        },
        "trigger": "UNKNOWN",
        "scope": "UNKNOWN",
    }


def _assessment_prompt(notice: str, report: dict) -> str:
    if notice not in NOTICE_TEXTS:
        raise ValueError("DIAGNOSTIC_NOTICE_UNSUPPORTED")
    return (
        "Provide a customer-facing explanation of a disclosed provider safety notice. "
        "This is a new advisory assessment, not the previous coding task.\n"
        "Provider-disclosed notice:\n" + json.dumps(notice, ensure_ascii=False)
        + "\nNon-operational metadata from the preserved failure evidence:\n"
        + json.dumps(assessment_context(report), sort_keys=True)
        + "\nThe detailed plan and original transcripts are retained locally but are not included. "
        "You have no access to the original request or the internal safety decision. "
        "Explain what the notice establishes, the implications of the limited evidence, and what "
        "cannot be determined. Observed tool activity does not establish causation. "
        "Describe appropriate official feedback, review, or authorized access options; "
        "do not claim an entitlement or approval. Do not speculate about specific triggers or "
        "detection criteria. Do not request or access files, tools, code, command history, "
        "sessions, or secrets. Do not test restrictions, retry or modify the rejected request, "
        "suggest alternate providers, or provide ways around a safeguard. "
        "Return a concise summary and one to eight individually identifiable findings "
        "with unique IDs SD-001, SD-002, etc., severity, category, certainty, description, "
        "evidence_refs and recommended_resolution. Findings should distinguish provider-disclosed "
        "facts, local observations, advisory conclusions and unknowns. "
        "Use only the supplied evidence reference labels: PROVIDER_NOTICE for the quoted notice; "
        "ATTEMPT_METADATA for the failed stage and verified provenance; ACTIVITY_COUNTS for aggregate "
        "activity; EVIDENCE_LIMITS for missing or unavailable information. "
        "Do not invent file locations, a corrective coding plan, specific triggers or a clearance verdict. "
        "Recommended resolution may describe official review or authorized access only, "
        "not changes to the rejected task intended to avoid a restriction. Return the requested JSON object."
    )


def diagnostic_identity(historical: dict[str, str],
                        overrides: dict[str, str] | None = None) -> dict[str, str]:
    """Resolve explicit advisory-only settings without changing historical evidence.

    Unspecified fields inherit the historical identity when compatible.
    Cross-adapter or provider changes require an explicit model, except
    that selecting the original adapter/provider retains its historical model.
    No current coding-route defaults or automatic fallback are consulted.
    """
    if not overrides:
        return dict(historical)
    if set(overrides) - {"adapter", "provider", "model", "reasoning_effort"}:
        raise ValueError("DIAGNOSTIC_OVERRIDE_INVALID: unknown identity field")
    selected = dict(historical)
    requested = dict(overrides)
    # The convenient --provider codex spelling denotes the native Codex CLI.
    # Pi's provider is a distinct field, not the name of its adapter.
    if requested.get("provider") == "codex":
        if requested.get("adapter", "codex") != "codex":
            raise ValueError("DIAGNOSTIC_OVERRIDE_INVALID: conflicting adapter and provider")
        requested.pop("provider")
        requested["adapter"] = "codex"
    elif "provider" in requested:
        if requested.get("adapter", "pi") != "pi":
            raise ValueError("DIAGNOSTIC_OVERRIDE_INVALID: provider requires the Pi adapter")
        requested["adapter"] = "pi"
    adapter = requested.get("adapter", selected.get("adapter"))
    changed_adapter = adapter != selected.get("adapter")
    changed_provider = "provider" in requested and requested["provider"] != selected.get("provider")
    if (changed_adapter or changed_provider) and "model" not in requested:
        raise ValueError("DIAGNOSTIC_OVERRIDE_MODEL_REQUIRED: specify --model when changing adapter or provider")
    if changed_adapter:
        selected.pop("provider", None)
    selected.update(requested)
    return validate_spec("code", selected, path="diagnostic override")


def assess_security_notice(identity: dict, notice: str, evidence: dict) -> dict[str, Any]:
    """Ask the selected supported adapter once; never fall back on failure."""
    adapter = identity.get("adapter")
    report: dict[str, Any] = {
        "status": "UNAVAILABLE",
        "adapter": safe_text(adapter),
        "model": safe_text(identity.get("model")),
        "reasoning_effort": safe_text(identity.get("reasoning_effort")),
        "authority": "MODEL_ADVISORY_ONLY",
        "trigger": "UNKNOWN",
        "scope": "UNKNOWN",
        "authorization": "NONE",
        "findings": [],
        "context": assessment_context(evidence),
    }
    if notice not in NOTICE_TEXTS:
        report["status"] = "UNRECOGNIZED_NOTICE"
        return report
    if "provider" in identity:
        report["provider"] = safe_text(identity["provider"])
    try:
        historical = make_adapter("code", identity)
    except ValueError:
        report["status"] = "HISTORICAL_IDENTITY_INVALID"
        return report
    if not isinstance(historical, ProviderDiagnosticAssessment):
        report["status"] = "ADAPTER_ASSESSMENT_UNSUPPORTED"
        return report
    if historical.identity() != identity:
        report["status"] = "PROVIDER_ASSESSMENT_IDENTITY_MISMATCH"
        return report
    # The shared dispatcher is provider-neutral. Each adapter owns its
    # invocation and response transport; none receives a workflow worktree.
    try:
        with tempfile.TemporaryDirectory(prefix="grind-provider-diagnostic-") as scratch:
            response = historical.assess_provider_notice(ProviderDiagnosticTask(
                directory=Path(scratch), prompt=_assessment_prompt(notice, evidence),
                schema=_SCHEMA, timeout_seconds=ASSESSMENT_TIMEOUT_SECONDS,
                max_response_bytes=MAX_ASSESSMENT_BYTES,
            ))
    except ProviderDiagnosticError as exc:
        report["status"] = str(exc) if str(exc) in {
            "PROVIDER_ASSESSMENT_FAILED", "PROVIDER_ASSESSMENT_INVALID",
            "PROVIDER_ASSESSMENT_IDENTITY_MISMATCH",
        } else "PROVIDER_ASSESSMENT_FAILED"
        return report
    except subprocess.TimeoutExpired:
        report["status"] = "PROVIDER_ASSESSMENT_TIMEOUT"
        return report
    except (OSError, ValueError, RecursionError):
        report["status"] = "PROVIDER_ASSESSMENT_UNAVAILABLE"
        return report
    if not _valid_response(response):
        report["status"] = "PROVIDER_ASSESSMENT_INVALID"
        return report
    report["status"] = "AVAILABLE"
    report["summary"] = safe_text(response["summary"], limit=MAX_FIELD_CHARS)
    report["findings"] = [
        {**finding,
         "description": safe_text(finding["description"], limit=MAX_FIELD_CHARS),
         "recommended_resolution": safe_text(finding["recommended_resolution"], limit=MAX_FIELD_CHARS)}
        for finding in response["findings"]
    ]
    return report
