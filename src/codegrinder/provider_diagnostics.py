"""Bounded original-provider advisory assessment, separate from recovery.

Submit only a disclosed notice and non-operational evidence metadata. The
original plan, prompts and traces remain available for authorized provider
review. A model response cannot authenticate internal classifier decisions,
account entitlements, or authorization to resume.
"""
from __future__ import annotations

import json
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from .attempt_routing import validate_spec
from .diagnostic_state import safe_text
from .prompt_artifacts import read_snapshot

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

_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "interpretation": {"type": "string"},
        "limitations": {"type": "string"},
        "recommended_resolution": {"type": "string"},
    },
    "required": ["interpretation", "limitations", "recommended_resolution"],
}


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
        "Return the requested JSON object."
    )


def assess_security_notice(identity: dict, notice: str, evidence: dict) -> dict[str, Any]:
    """Ask the original supported adapter once; never fall back on failure."""
    adapter = identity.get("adapter")
    report: dict[str, Any] = {
        "status": "UNAVAILABLE",
        "adapter": safe_text(adapter),
        "model": safe_text(identity.get("model")),
        "authority": "MODEL_ADVISORY_ONLY",
        "trigger": "UNKNOWN",
        "scope": "UNKNOWN",
        "authorization": "NONE",
        "context": assessment_context(evidence),
    }
    if notice not in NOTICE_TEXTS:
        report["status"] = "UNRECOGNIZED_NOTICE"
        return report
    if adapter != "codex":
        report["status"] = "ADAPTER_ASSESSMENT_UNSUPPORTED"
        return report
    try:
        spec = validate_spec("code", identity, path="historical diagnostic adapter")
    except ValueError:
        report["status"] = "HISTORICAL_IDENTITY_INVALID"
        return report
    # Historical model/adapter, not current routing. The operator's current
    # provider account configuration applies. No workflow files in scratch.
    try:
        with tempfile.TemporaryDirectory(prefix="grind-provider-diagnostic-") as scratch:
            root = Path(scratch)
            schema = root / "schema.json"
            answer = root / "assessment.json"
            schema.write_text(json.dumps(_SCHEMA), encoding="utf-8")
            result = subprocess.run(
                [
                    "codex", "exec", "--ephemeral", "--skip-git-repo-check",
                    "--sandbox", "read-only", "-c", 'approval_policy="never"',
                    "--model", spec["model"], "-c", f'model_reasoning_effort={spec["reasoning_effort"]}',
                    "--output-schema", str(schema), "-o", str(answer), "-",
                ],
                cwd=root, input=_assessment_prompt(notice, evidence), text=True,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=ASSESSMENT_TIMEOUT_SECONDS, check=False,
            )
            if result.returncode:
                report["status"] = "PROVIDER_ASSESSMENT_FAILED"
                return report
            response = json.loads(read_snapshot(answer, limit=MAX_ASSESSMENT_BYTES))
    except subprocess.TimeoutExpired:
        report["status"] = "PROVIDER_ASSESSMENT_TIMEOUT"
        return report
    except (OSError, ValueError, RecursionError):
        report["status"] = "PROVIDER_ASSESSMENT_UNAVAILABLE"
        return report
    fields = set(_SCHEMA["required"])
    if (not isinstance(response, dict) or set(response) != fields
            or any(not isinstance(response[key], str) or not response[key].strip()
                   or len(response[key]) > 3000 for key in fields)):
        report["status"] = "PROVIDER_ASSESSMENT_INVALID"
        return report
    report["status"] = "AVAILABLE"
    report["assessment"] = {key: safe_text(response[key], limit=3000) for key in sorted(fields)}
    return report
