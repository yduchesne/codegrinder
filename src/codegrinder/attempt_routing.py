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
STEPS = ("plan", "code", "review")
_DEFAULTS = {
    "plan": {"adapter": "codex", "model": "gpt-6-sol", "reasoning_effort": "high"},
    "code": {"adapter": "pi", "provider": "deepseek", "model": "deepseek-flash",
             "reasoning_effort": "high"},
    "review": {"adapter": "codex", "model": "gpt-6-sol", "reasoning_effort": "high"},
}
MAX_ATTEMPTS = 100


class AttemptRoutingError(ValueError):
    """Unsafe or invalid attempt-specific adapter configuration."""


def defaults() -> dict[str, dict[str, str]]:
    return {step: dict(values) for step, values in _DEFAULTS.items()}


def validate_spec(step: str, spec: object, *, path: str) -> dict[str, str]:
    """Only complete, compatible adapter identities are accepted."""
    if step not in STEPS or not isinstance(spec, dict):
        raise AttemptRoutingError(f"ROUTING_INVALID: {path}: invalid step or specification")
    name = spec.get("adapter")
    if "adapter" not in spec:
        raise AttemptRoutingError(f"ROUTING_FIELDS_INVALID: {path}: adapter is required")
    if not isinstance(name, str) or name not in {"pi", "codex"} or (
        name == "pi" and step != "code"
    ):
        raise AttemptRoutingError(f"ROUTING_UNSUPPORTED_ADAPTER: {path}.adapter")
    required = {"adapter", "model", "reasoning_effort"}
    if name == "pi":
        required.add("provider")
    if set(spec) != required:
        raise AttemptRoutingError(
            f"ROUTING_FIELDS_INVALID: {path}: expected exactly {sorted(required)}"
        )
    for key in required:
        value = spec[key]
        if not isinstance(value, str) or not MODEL_ID.fullmatch(value):
            raise AttemptRoutingError(f"ROUTING_VALUE_INVALID: {path}.{key}")
    efforts = PI_EFFORTS if name == "pi" else CODEX_EFFORTS
    if spec["reasoning_effort"] not in efforts:
        raise AttemptRoutingError(f"ROUTING_EFFORT_UNSUPPORTED: {path}.reasoning_effort")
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
        raise AttemptRoutingError(f"ROUTING_INVALID_LIMIT: steps.{step}.max_attempts")
    if "thinking" in supplied:
        raise AttemptRoutingError(
            f"CONFIG_DEPRECATED_THINKING: steps.{step}.thinking; use reasoning_effort"
        )
    allowed = {"adapter", "model", "reasoning_effort", "max_attempts", "overrides"}
    if step == "code":
        allowed.add("provider")
    extra = set(supplied) - allowed
    if extra:
        raise AttemptRoutingError(
            f"ROUTING_UNKNOWN_FIELDS: steps.{step}: {sorted(extra)}"
        )
    values = dict(_DEFAULTS[step])
    selected_adapter = supplied.get("adapter", values["adapter"])
    if not isinstance(selected_adapter, str) or selected_adapter not in {"pi", "codex"} or (
        selected_adapter == "pi" and step != "code"
    ):
        raise AttemptRoutingError(f"ROUTING_UNSUPPORTED_ADAPTER: steps.{step}.adapter")
    if selected_adapter != values["adapter"]:
        # For a new provider, never inherit a Pi model or provider.
        needed = {"adapter", "model", "reasoning_effort"}
        if selected_adapter == "pi":
            needed.add("provider")
        if not needed.issubset(supplied):
            raise AttemptRoutingError(f"ROUTING_DEFAULT_INCOMPLETE: steps.{step}")
        values = {}
    for key in ("adapter", "model", "provider", "reasoning_effort"):
        if key in supplied:
            values[key] = supplied[key]
    default = validate_spec(step, values, path=f"steps.{step}")
    raw = supplied.get("overrides", [])
    if not isinstance(raw, list):
        raise AttemptRoutingError(f"ROUTING_OVERRIDES_INVALID: steps.{step}.overrides")
    rules: list[dict[str, Any]] = []
    prior = 0
    for i, item in enumerate(raw):
        path = f"steps.{step}.overrides[{i}]"
        if not isinstance(item, dict):
            raise AttemptRoutingError(f"ROUTING_OVERRIDE_INVALID: {path}")
        threshold = item.get("from_attempt")
        if type(threshold) is not int or not 1 <= threshold <= max_attempts:
            raise AttemptRoutingError(f"ROUTING_THRESHOLD_INVALID: {path}.from_attempt")
        if threshold <= prior:
            raise AttemptRoutingError(f"ROUTING_THRESHOLDS_NOT_INCREASING: {path}")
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
