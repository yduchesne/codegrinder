"""Operational configuration revisions and historical agent evidence.

Configuration is mutable between invocations. An admitted attempt retains its
own identity, routing decision, and configuration revision.
"""
from __future__ import annotations

from copy import deepcopy
from typing import Any

from .authoring_guides import saved_guide


def saved_configuration(state: dict) -> dict:
    return {
        "raw_sha256": state.get("configuration_sha256"),
        "definition_sha256": state.get("configuration_definition_sha256"),
        "agents": deepcopy(state.get("agents")),
        "attempt_routes": deepcopy(state.get("attempt_routes")),
        "attempt_limits": deepcopy(state.get("attempt_limits")),
        "authoring_guide": deepcopy(saved_guide(state)),
        # Legacy checkpoints did not save the parsed TOML.
        "definition_data": None,
    }


def remember(state: dict, current: dict, *, previous: dict | None, at: str) -> tuple[int, bool]:
    revisions = state.setdefault("configuration_revisions", [])
    if not isinstance(revisions, list) or any(not isinstance(item, dict) for item in revisions):
        raise ValueError("CONFIGURATION_HISTORY_INVALID")
    if not revisions and previous is not None:
        revisions.append({"at": at, "source": "legacy_checkpoint", **deepcopy(previous)})
    if revisions and all(revisions[-1].get(key) == value for key, value in current.items()):
        return len(revisions) - 1, False
    revisions.append({"at": at, "source": "invocation", **deepcopy(current)})
    return len(revisions) - 1, previous is not None


def revision_for(state: dict, record: dict) -> dict:
    """An absent revision denotes pre-upgrade evidence, not current settings."""
    revisions = state.get("configuration_revisions")
    if revisions is None and "configuration_revision" not in record:
        return saved_configuration(state)
    index = record.get("configuration_revision", 0)
    if (not isinstance(revisions, list) or type(index) is not int
            or not 0 <= index < len(revisions) or not isinstance(revisions[index], dict)):
        raise ValueError("ATTEMPT_CONFIGURATION_REVISION_INVALID")
    return revisions[index]


def routed_attempt(state: dict, record: dict, admission: dict | None = None) -> bool:
    routes = revision_for(state, record).get("attempt_routes")
    configured = isinstance(routes, dict) and any(
        isinstance(route, dict) and route.get("overrides") for route in routes.values()
    )
    return bool(configured or "selected_adapter" in record or "matched_from_attempt" in record
                or (admission is not None and ("selected_adapter" in admission or "from_attempt" in admission)))


def admission_identity_valid(state: dict, record: dict, admission: dict) -> bool:
    try:
        revision = revision_for(state, record)
        if "configuration_revision" in record or "configuration_revision" in admission:
            if (type(record.get("configuration_revision")) is not int
                    or type(admission.get("configuration_revision")) is not int
                    or record["configuration_revision"] != admission["configuration_revision"]
                    or "agent_identity" not in record or "agent_identity" not in admission
                    or record["agent_identity"] != admission["agent_identity"]):
                return False
            agents = revision.get("agents")
            expected = record.get("selected_adapter") if "selected_adapter" in record else (
                agents.get(admission.get("step")) if isinstance(agents, dict) else None
            )
            if record["agent_identity"] != expected:
                return False
            routes = revision.get("attempt_routes")
            step = admission.get("step")
            if not isinstance(step, str):
                return False
            if isinstance(routes, dict) and isinstance(routes.get(step), dict) and routed_attempt(state, record, admission):
                from .attempt_routing import select

                route = routes[step]
                identity, threshold = select(step, admission["number"], route["default"], route["overrides"])
                if identity != record.get("selected_adapter") or threshold != record.get("matched_from_attempt"):
                    return False
        elif "agent_identity" in record or "agent_identity" in admission:
            return False
        if routed_attempt(state, record, admission):
            return (isinstance(record.get("selected_adapter"), dict)
                    and record["selected_adapter"] == admission.get("selected_adapter")
                    and "matched_from_attempt" in record and "from_attempt" in admission
                    and record["matched_from_attempt"] == admission["from_attempt"])
        return True
    except (KeyError, TypeError, ValueError):
        return False


def historical_agent(state: dict, record: dict, step: str) -> dict:
    revision = revision_for(state, record)
    if "agent_identity" in record:
        identity = record["agent_identity"]
    elif "selected_adapter" in record:
        identity = record["selected_adapter"]
    else:
        agents = revision.get("agents")
        identity = agents.get(step) if isinstance(agents, dict) else None
    if not isinstance(identity, dict) or (routed_attempt(state, record) and "selected_adapter" not in record):
        raise ValueError("ATTEMPT_AGENT_IDENTITY_UNAVAILABLE")
    return identity


def verify_live_admission(orch: Any, pid: str, record: dict) -> bool:
    if record.get("attempt_budget") is None:
        # Old unmetered journals still follow their existing recovery path.
        return not any(key in record for key in ("configuration_revision", "agent_identity", "selected_adapter"))
    admissions = orch.entry(pid).get("step_attempt_admissions", [])
    matched = [item for item in admissions if isinstance(item, dict) and item.get("attempt_id") == record["id"]] \
        if isinstance(admissions, list) else []
    budget = record["attempt_budget"]
    return (isinstance(budget, dict) and len(matched) == 1
            and matched[0].get("number") == budget.get("number")
            and matched[0].get("step") == budget.get("step")
            and matched[0].get("stage") == record.get("stage")
            and admission_identity_valid(orch.state, record, matched[0]))
