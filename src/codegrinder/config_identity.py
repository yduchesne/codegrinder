"""TOML audit fingerprints and historical attempt-budget evidence.

Fingerprint comparisons are informational, never an execution admission gate.
"""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import re
import tomllib

_SHA = re.compile(r"[0-9a-f]{64}")
_WORKFLOW_HEADER = re.compile(rb"(?m)^[ \t]*\[workflow\][ \t]*(?:#[^\r\n]*)?\r?$")


def definition_sha256(data: dict) -> str:
    body = {key: value for key, value in data.items() if key != "workflow"}
    # Preserve old fingerprints for absent/merge-only workflow settings.
    workflow = data.get("workflow", {})
    if isinstance(workflow, dict):
        pinned = {key: workflow[key] for key in ("convergence", "preflight") if workflow.get(key)}
        if pinned:
            body["workflow"] = pinned
    return hashlib.sha256(json.dumps(body, sort_keys=True, ensure_ascii=True,
                                    separators=(",", ":"), allow_nan=False).encode("utf-8")).hexdigest()


_EMPTY = definition_sha256({})


def legacy_prefix_hashes(raw: bytes | None, definition: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    # Only the conventional appended table form is eligible. Do not attempt
    # to reconstruct arbitrary prior TOML, or scan an unbounded blank suffix.
    matches = list(_WORKFLOW_HEADER.finditer(raw))
    if len(matches) != 1:
        return ()
    prefix = raw[:matches[0].start()]
    try:
        parsed = tomllib.loads(prefix.decode("utf-8"))
        if "workflow" in parsed or definition_sha256(parsed) != definition:
            return ()
    except (UnicodeError, ValueError, TypeError):
        return ()
    candidates = [hashlib.sha256(prefix).hexdigest()]
    for _ in range(32):
        if prefix.endswith(b"\r\n"):
            prefix = prefix[:-2]
        elif prefix.endswith(b"\n"):
            prefix = prefix[:-1]
        else:
            break
        candidates.append(hashlib.sha256(prefix).hexdigest())
    return tuple(candidates)


def _valid_limits(value: object) -> bool:
    return (isinstance(value, dict) and set(value) in (
        {"plan", "code", "review"}, {"plan", "code", "review", "blocker"})
        and all(type(n) is int and 1 <= n <= 100 for n in value.values()))


def strictly_increased_limits(old: object, new: object) -> bool:
    return (isinstance(old, dict) and isinstance(new, dict) and _valid_limits(old) and _valid_limits(new)
            and set(old) == set(new) and all(new[k] >= v for k, v in old.items()) and old != new)


def _effective_limits(data: dict, phases: set[str]) -> dict:
    steps = data.get("steps", {})
    limits = {phase: steps.get(phase, {}).get("max_attempts", 3) for phase in ("plan", "code", "review")}
    if "blocker" in phases:
        limits["blocker"] = steps.get("blocker", {}).get("max_attempts", limits["plan"])
    return limits


def budget_increase_proven(state: dict, data: dict | None, new: dict | None) -> bool:
    """Prove only a monotone max_attempts edit against the OLD definition hash.

    The prior TOML need not have been copied into the state directory. Reverse
    only increased explicit budgets, trying the bounded alternatives for a
    previously omitted default/inherited limit or an absent empty table.
    The exact old non-policy definition must match; no model/routing/other
    setting is inferred or waived.
    """
    old = state.get("attempt_limits")
    pinned = state.get("configuration_definition_sha256")
    if (not isinstance(old, dict) or not isinstance(new, dict) or not strictly_increased_limits(old, new)
            or not isinstance(data, dict) or not isinstance(pinned, str) or not _SHA.fullmatch(pinned)):
        return False
    if _effective_limits(data, set(new)) != new:
        return False
    candidates = [deepcopy(data)]
    for phase in ("plan", "code", "review", "blocker"):
        if phase not in old or old[phase] == new[phase]:
            continue
        next_candidates: list[dict] = []
        for candidate in candidates:
            table = candidate.get("steps", {}).get(phase)
            if not isinstance(table, dict) or "max_attempts" not in table:
                # An inherited blocker limit changes along with the plan.
                next_candidates.append(candidate)
                continue
            explicit = deepcopy(candidate)
            explicit["steps"][phase]["max_attempts"] = old[phase]
            next_candidates.append(explicit)
            omitted = deepcopy(candidate)
            omitted["steps"][phase].pop("max_attempts")
            next_candidates.append(omitted)
            if not omitted["steps"][phase]:
                absent = deepcopy(omitted)
                absent["steps"].pop(phase)
                next_candidates.append(absent)
                if not absent["steps"]:
                    no_steps = deepcopy(absent)
                    no_steps.pop("steps")
                    next_candidates.append(no_steps)
        candidates = next_candidates
    return any(_effective_limits(candidate, set(old)) == old and definition_sha256(candidate) == pinned
               for candidate in candidates)


def historical_limits(state: dict, current: dict) -> list[dict]:
    """Validated limit history; historical journal limits are never rewritten."""
    events = state.get("attempt_limit_history", [])
    if not _valid_limits(current) or not isinstance(events, list):
        raise ValueError("ATTEMPT_LIMIT_HISTORY_INVALID")
    values: list[dict] = []
    for event in events:
        if not isinstance(event, dict):
            raise ValueError("ATTEMPT_LIMIT_HISTORY_INVALID")
        old, new = event.get("from"), event.get("to")
        if event.get("kind") == "operator_update":
            valid = (_valid_limits(old) and _valid_limits(new) and isinstance(old, dict)
                     and isinstance(new, dict) and set(old) == set(new) and old != new)
        elif event.get("kind") == "blocker_added":
            valid = (isinstance(old, dict) and isinstance(new, dict) and _valid_limits(old)
                     and set(old) == {"plan", "code", "review"}
                     and new == {**old, "blocker": old["plan"]})
        else:
            valid = strictly_increased_limits(old, new) and "kind" not in event
        if not valid or not isinstance(old, dict) or not isinstance(new, dict) or (values and old != values[-1]):
            raise ValueError("ATTEMPT_LIMIT_HISTORY_INVALID")
        if not values:
            values.append(old)
        values.append(new)
    if values and values[-1] != current:
        raise ValueError("ATTEMPT_LIMIT_HISTORY_INVALID")
    return values or [current]


def historical_budget_valid(state: dict, current: dict, budget: object, step: str, number: object) -> bool:
    if (not isinstance(budget, dict) or set(budget) != {"step", "number", "limit"}
            or budget.get("step") != step or type(number) is not int or budget.get("number") != number
            or type(budget.get("limit")) is not int or not 1 <= number <= budget["limit"]):
        return False
    try:
        return any(limits.get(step) == budget["limit"] for limits in historical_limits(state, current))
    except ValueError:
        return False


def configuration_input_status(state: dict, raw: str | None, definition: str | None,
                               legacy_prefixes: tuple[str, ...] = (), *,
                               current_data: dict | None = None, current_limits: dict | None = None) -> str:
    old_raw = state.get("configuration_sha256")
    # Compatibility for library callers supplying only a raw fingerprint.
    if definition is None:
        return "MATCH" if old_raw == raw else "DEFINITION_CHANGED"
    if not _SHA.fullmatch(definition) or any(
            value is not None and (not isinstance(value, str) or not _SHA.fullmatch(value))
            for value in (raw, old_raw)):
        return "INVALID"
    if "configuration_definition_sha256" not in state:
        if old_raw == raw:
            return "LEGACY_MATCH"
        if (old_raw is None and definition == _EMPTY) or old_raw in legacy_prefixes:
            return "COMPATIBLE_UPDATE"
        return "LEGACY_CHANGED"
    old_definition = state["configuration_definition_sha256"]
    if not isinstance(old_definition, str) or not _SHA.fullmatch(old_definition):
        return "INVALID"
    if old_definition != definition:
        if (current_data is not None and definition_sha256(current_data) == definition
                and budget_increase_proven(state, current_data, current_limits)):
            return "BUDGET_INCREASE"
        return "DEFINITION_CHANGED"
    return "MATCH" if old_raw == raw else "COMPATIBLE_UPDATE"
