"""Safe, reason-specific diagnostics for adapter preflight failures."""

from __future__ import annotations

import re

_TOKEN = re.compile(r"[A-Z][A-Z0-9_]{0,63}")

_HINTS = {
    "HARNESS_NOT_INSTALLED": "The configured CLI executable was not found; check PATH and installation.",
    "HARNESS_EXECUTION_FAILED": "The CLI subprocess could not be executed; check executable permissions and the local environment.",
    "AUTH_NOT_READY": "The CLI authentication check did not report ready; inspect authentication with grind auth check.",
    "AUTHENTICATION_CHECK_TIMEOUT": "The authentication check timed out before the model probe was started.",
    "AUTHENTICATION_CHECK_FAILED": "The authentication check did not produce a usable result; inspect the CLI authentication check.",
    "MODEL_PROBE_TIMEOUT": "The model probe timed out; inspect CLI responsiveness, connectivity and provider availability.",
    "MODEL_PROBE_FAILED": "The model probe subprocess exited unsuccessfully; reproduce the probe with the configured CLI to inspect its exit status and diagnostics.",
    "MODEL_PROBE_UNVERIFIED": "The model probe completed without the exact expected response; inspect the probe response.",
    "MODEL_PROBE_INVALID_OUTPUT": "The model probe returned invalid JSON/event output; inspect the CLI's JSON protocol and installed version.",
    "MODEL_SELECTION_MISMATCH": "The responding provider or model did not match the selected identity; inspect the CLI's actual model selection.",
    "MODEL_THINKING_MISMATCH": "The responding CLI reported a thinking level different from the selected level; inspect the CLI's effective reasoning configuration.",
    "PI_PROBE_MISSING_SETTLED": "Pi's event stream ended without agent_settled; inspect CLI protocol compatibility or incomplete execution.",
    "PI_PROBE_ABORTED": "Pi explicitly reported that the probe was aborted.",
    "PI_PROBE_RETRY_OR_RUN_PENDING": "Pi's terminal event conflicts with unfinished agent work or a pending retry.",
    "PROVIDER_CREDIT_EXHAUSTED": "Replenish the selected provider account balance, then run again; waiting will not restore credits.",
    "PROVIDER_UNAVAILABLE": "The selected provider returned a transient server error.",
    "PROVIDER_RATE_LIMITED": "The selected provider reported temporary rate limiting.",
    "PROVIDER_TIMEOUT": "The selected provider reported a request timeout.",
    "PROVIDER_CONNECTION_FAILED": "The selected provider reported a transient connection failure.",
    "PI_PROBE_RETRY_FAILED": "Pi's automatic retry failed. Check provider availability before trying again.",
    "PI_PROBE_MISSING_TERMINAL_EVIDENCE": "Pi omitted the abort flag without a final agent_end carrying willRetry=false.",
    "PI_PROBE_MISSING_ASSISTANT": "Pi settled without a final assistant message.",
    "PI_PROBE_ASSISTANT_NOT_SUCCESSFUL": "Pi's final assistant message did not report stopReason=stop.",
    "PI_PROBE_INVALID_ABORT_FLAG": "Pi supplied a non-boolean abort flag; inspect its JSON protocol.",
    "PI_PROBE_INVALID_RETRY_FLAG": "Pi supplied invalid retry metadata; inspect its JSON protocol.",
    "PI_PROBE_AFTER_SETTLED": "Pi emitted further root-agent activity after its terminal event.",
}
_PROTOCOL = frozenset({
    "MODEL_PROBE_INVALID_OUTPUT", "MODEL_PROBE_UNVERIFIED",
    "MODEL_SELECTION_MISMATCH", "MODEL_THINKING_MISMATCH",
})


def safe_preflight_code(value: object) -> str:
    return value if isinstance(value, str) and _TOKEN.fullmatch(value) else "UNKNOWN_ERROR"


def preflight_failure_message(step: str, identity: dict, code: str) -> str:
    code = safe_preflight_code(code)
    provider = f" provider={identity['provider']}" if "provider" in identity else ""
    hint = _HINTS.get(code, "Inspect the selected CLI's preflight result; the cause has not been established.")
    return (
        f"ADAPTER_PREFLIGHT_FAILED: phase={step} adapter={identity.get('adapter', '<unknown>')}"
        f"{provider} model={identity.get('model', '<unknown>')}"
        f" reasoning_effort={identity.get('reasoning_effort', '<unknown>')} reason={code}; {hint}"
    )


def preflight_failure_reason(message: object) -> str | None:
    """Extract only the bounded machine code, including legacy wrapped stops."""
    if not isinstance(message, str):
        return None
    message = message.removeprefix("StopWorkflow: ")
    if not message.startswith("ADAPTER_PREFLIGHT_FAILED: "):
        return None
    match = re.search(r"(?:^| )reason=([A-Z][A-Z0-9_]{0,63})(?=;|$)", message)
    return match.group(1) if match else None


def preflight_failure_category(code: str) -> str:
    if code in _PROTOCOL or code.startswith("PI_PROBE_"):
        return "PROTOCOL"
    return "ENVIRONMENT"
