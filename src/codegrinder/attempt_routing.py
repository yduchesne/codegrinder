"""Strict, deterministic one-based adapter routing across PR Step Attempts.

Rules are prevalidated on TOML load; no eval, implicit provider inheritance
across adapter types, fallback, or dynamic expressions are permitted.
"""
from __future__ import annotations

import re
from typing import Any

from .adapters import CodexAdapter, PiAdapter
from .adapters.codex_coding import CodexCodingAdapter

CODEX_EFFORTS = frozenset({"low", "medium", "high", "xhigh"})
PI_EFFORTS = frozenset({"off", "minimal", "low", "medium", "high", "xhigh", "max"})
MODEL_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")
STEPS = ("plan", "code", "review", "blocker")
_DEFAULTS = {
    "plan": {"adapter": "codex", "model": "gpt-6-sol", "reasoning_effort": "high"},
    "code": {"adapter": "pi", "provider": "deepseek", "model": "deepseek-flash",
             "reasoning_effort": "high"},
    "review": {"adapter": "codex", "model": "gpt-6-sol", "reasoning_effort": "high"},
    "blocker": {"adapter": "codex", "model": "gpt-6-sol", "reasoning_effort": "high"},
}
MAX_ATTEMPTS = 100
EFFORT_ORDER = ("off", "minimal", "low", "medium", "high", "xhigh", "max")


def allowed_efforts(adapter: str) -> str:
    """Human-readable values in a fixed, documented order."""
    values = PI_EFFORTS if adapter == "pi" else CODEX_EFFORTS
    return ", ".join(repr(value) for value in EFFORT_ORDER if value in values)


def supported_adapters(step: str) -> str:
    return "'pi', 'codex'" if step == "code" else "'codex'"


def value_label(value: object) -> str:
    """Bound an untrusted configuration value in diagnostics."""
    rendered = repr(value)
    return rendered if len(rendered) <= 100 else rendered[:97] + "..."


class AttemptRoutingError(ValueError):
    """Unsafe or invalid attempt-specific adapter configuration."""


def defaults() -> dict[str, dict[str, str]]:
    return {step: dict(values) for step, values in _DEFAULTS.items()}


def validate_spec(step: str, spec: object, *, path: str) -> dict[str, str]:
    """Validate a complete adapter identity with precise field/value diagnostics."""
    if step not in STEPS:
        raise AttemptRoutingError(
            f"ROUTING_INVALID: {path}: unknown step {value_label(step)}; "
            f"supported steps: {', '.join(STEPS)}"
        )
    if not isinstance(spec, dict):
        raise AttemptRoutingError(
            f"ROUTING_INVALID: {path}: expected a TOML table / adapter identity"
        )
    if "adapter" not in spec:
        raise AttemptRoutingError(
            f"ROUTING_FIELDS_INVALID: {path}.adapter is required; "
            f"supported adapters for {step}: {supported_adapters(step)}"
        )
    name = spec["adapter"]
    if not isinstance(name, str) or name not in {"pi", "codex"} or (
        name == "pi" and step != "code"
    ):
        raise AttemptRoutingError(
            f"ROUTING_UNSUPPORTED_ADAPTER: {path}.adapter={value_label(name)}; "
            f"supported adapters for {step}: {supported_adapters(step)}"
        )
    required = {"adapter", "model", "reasoning_effort"}
    if name == "pi":
        required.add("provider")
    if name == "codex" and "provider" in spec:
        raise AttemptRoutingError(
            f"ROUTING_FIELDS_INVALID: {path}.provider is not supported for "
            f"adapter='codex'; 'provider' is only valid for adapter='pi' "
            f"on the code step. Codex fields: adapter, model, reasoning_effort"
        )
    missing, extra = sorted(required - set(spec)), sorted(set(spec) - required)
    if missing or extra:
        raise AttemptRoutingError(
            f"ROUTING_FIELDS_INVALID: {path} adapter={name!r}; "
            f"missing required fields: {missing or 'none'}; "
            f"unsupported fields: {extra or 'none'}; "
            f"allowed fields: {', '.join(sorted(required))}"
        )
    for key in ("adapter", "model", "provider", "reasoning_effort"):
        if key not in required:
            continue
        value = spec[key]
        if not isinstance(value, str) or not MODEL_ID.fullmatch(value):
            if key == "reasoning_effort":
                raise AttemptRoutingError(
                    f"ROUTING_EFFORT_UNSUPPORTED: {path}.reasoning_effort="
                    f"{value_label(value)} for adapter={name!r}; "
                    f"supported values: {allowed_efforts(name)}"
                )
            raise AttemptRoutingError(
                f"ROUTING_VALUE_INVALID: {path}.{key}={value_label(value)}; "
                f"expected a nonempty identifier using letters, numbers, "
                f". _ / or - with no whitespace"
            )
    efforts = PI_EFFORTS if name == "pi" else CODEX_EFFORTS
    if spec["reasoning_effort"] not in efforts:
        raise AttemptRoutingError(
            f"ROUTING_EFFORT_UNSUPPORTED: {path}.reasoning_effort="
            f"{value_label(spec['reasoning_effort'])} for adapter={name!r}; "
            f"supported values: {allowed_efforts(name)} "
            f"(model {spec['model']!r} may support a smaller subset, "
            f"checked by selected-model preflight)"
        )
    return dict(spec)


def parse_step(
    step: str, supplied: object, max_attempts: int,
) -> tuple[dict[str, str], list[dict[str, Any]]]:
    """Build the complete default spec and sorted routing thresholds.

    The default applies when no override matches. Threshold 1 is allowed
    (and redundant), thresholds must be strictly increasing in source order.
    """
    if step not in STEPS or not isinstance(supplied, dict):
        raise AttemptRoutingError(f"ROUTING_INVALID: steps.{step} must be a TOML table")
    if type(max_attempts) is not int or not 1 <= max_attempts <= MAX_ATTEMPTS:
        raise AttemptRoutingError(
            f"ROUTING_INVALID_LIMIT: steps.{step}.max_attempts="
            f"{value_label(max_attempts)}; expected an integer 1..{MAX_ATTEMPTS}"
        )
    if "thinking" in supplied:
        raise AttemptRoutingError(
            f"CONFIG_DEPRECATED_THINKING: steps.{step}.thinking is not a "
            f"Codegrinder TOML setting; use steps.{step}.reasoning_effort. "
            f"Supported values depend on the selected adapter."
        )
    allowed = {"adapter", "model", "reasoning_effort", "max_attempts", "overrides"}
    if step == "code":
        allowed.add("provider")
    extra = set(supplied) - allowed
    if extra:
        provider_note = (
            " 'provider' is Pi-only and does not apply to Codex."
            if "provider" in extra else ""
        )
        raise AttemptRoutingError(
            f"ROUTING_UNKNOWN_FIELDS: steps.{step}: unsupported keys {sorted(extra)}; "
            f"allowed keys: {', '.join(sorted(allowed))}.{provider_note}"
        )
    values = dict(_DEFAULTS[step])
    selected_adapter = supplied.get("adapter", values["adapter"])
    if not isinstance(selected_adapter, str) or selected_adapter not in {"pi", "codex"} or (
        selected_adapter == "pi" and step != "code"
    ):
        raise AttemptRoutingError(
            f"ROUTING_UNSUPPORTED_ADAPTER: steps.{step}.adapter="
            f"{value_label(selected_adapter)}; supported adapters for {step}: "
            f"{supported_adapters(step)}"
        )
    if selected_adapter != values["adapter"]:
        # For a new provider, never inherit a Pi model or provider.
        needed = {"adapter", "model", "reasoning_effort"}
        if selected_adapter == "pi":
            needed.add("provider")
        if not needed.issubset(supplied):
            raise AttemptRoutingError(
                f"ROUTING_DEFAULT_INCOMPLETE: steps.{step} switches to "
                f"adapter={selected_adapter!r} but is missing "
                f"{sorted(needed - set(supplied))}; supply a complete default "
                f"configuration with: {', '.join(sorted(needed))}"
            )
        values = {}
    for key in ("adapter", "model", "provider", "reasoning_effort"):
        if key in supplied:
            values[key] = supplied[key]
    default = validate_spec(step, values, path=f"steps.{step}")
    raw = supplied.get("overrides", [])
    if not isinstance(raw, list):
        raise AttemptRoutingError(
            f"ROUTING_OVERRIDES_INVALID: steps.{step}.overrides must be an "
            f"array of TOML tables ([[steps.{step}.overrides]])"
        )
    rules: list[dict[str, Any]] = []
    prior = 0
    for i, item in enumerate(raw):
        path = f"steps.{step}.overrides[{i}]"
        if not isinstance(item, dict):
            raise AttemptRoutingError(
                f"ROUTING_OVERRIDE_INVALID: {path} must be a complete TOML table"
            )
        threshold = item.get("from_attempt")
        if type(threshold) is not int or not 1 <= threshold <= max_attempts:
            raise AttemptRoutingError(
                f"ROUTING_THRESHOLD_INVALID: {path}.from_attempt="
                f"{value_label(threshold)}; expected a ONE-BASED integer "
                f"between 1 and max_attempts ({max_attempts})"
            )
        if threshold <= prior:
            raise AttemptRoutingError(
                f"ROUTING_THRESHOLDS_NOT_INCREASING: {path}.from_attempt="
                f"{threshold}; must be greater than previous threshold "
                f"{prior} (strictly increasing, one-based)"
            )
        prior = threshold
        spec = validate_spec(
            step, {k: v for k, v in item.items() if k != "from_attempt"},
            path=path,
        )
        rules.append({"from_attempt": threshold, "identity": spec})
    return default, rules


def select(
    step: str, attempt: int,
    default: dict[str, str], overrides: list[dict[str, Any]],
) -> tuple[dict[str, str], int | None]:
    """Resolve the highest qualifying threshold; attempt numbering is ONE-based."""
    if step not in STEPS or type(attempt) is not int or attempt < 1:
        raise AttemptRoutingError("ROUTING_ATTEMPT_INVALID")
    identity = validate_spec(step, default, path=f"steps.{step}")
    matched: int | None = None
    previous = 0
    for rule in overrides:
        if not isinstance(rule, dict):
            raise AttemptRoutingError("ROUTING_RULE_INVALID")
        threshold = rule.get("from_attempt")
        if type(threshold) is not int or threshold <= previous:
            raise AttemptRoutingError("ROUTING_RULE_INVALID")
        previous = threshold
        candidate = validate_spec(step, rule.get("identity"), path="route")
        if attempt >= threshold:
            identity, matched = candidate, threshold
    return identity, matched


def make_adapter(step: str, identity: dict[str, str]):
    spec = validate_spec(step, identity, path=f"steps.{step}")
    if spec["adapter"] == "pi":
        return PiAdapter(
            provider=spec["provider"], model=spec["model"],
            reasoning_effort=spec["reasoning_effort"],
        )
    if step == "code":
        return CodexCodingAdapter(
            model=spec["model"], reasoning_effort=spec["reasoning_effort"],
        )
    return CodexAdapter(
        model=spec["model"], reasoning_effort=spec["reasoning_effort"],
    )
