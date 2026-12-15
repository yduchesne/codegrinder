"""Additive, per-PR-Cycle workflow fixture selection.

This module owns only the durable selection model and its validation. Fixture
definitions remain in :mod:`fixture_spec`; trusted source provenance remains in
:mod:`fixture_source`; provider effects remain in the lifecycle/runtime seam.
"""
from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .fixture_spec import FixtureSpecError, validate_fixture_id

KEY = "fixture_selection"
VERSION = 1
CLAIM_KEY = "fixture_operation_claim"
_LINK_KEYS = (
    CLAIM_KEY,
    "fixture_operation",
    "fixture_verify_admission",
    "fixture_verify_failure",
    "fixture_verify_pending_result",
    "fixture_pre_admission_failure",
)
_ATTEMPT_FIELD = "fixture_ids"


class FixtureSelectionError(ValueError):
    """The additive fixture selection is malformed or contradictory."""


def _invalid(detail: str) -> FixtureSelectionError:
    # Error text is fixed and bounded; never echo arbitrary operator input.
    return FixtureSelectionError("FIXTURE_SELECTION_INVALID: " + detail)


def _checked_id(value: object) -> str:
    try:
        return validate_fixture_id(value)
    except FixtureSpecError:
        raise _invalid("expected exact lowercase fixture identifiers") from None


def _id_list(value: object, *, label: str, allow_empty: bool = True) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise _invalid(f"saved {label} must be a list")
    if not allow_empty and not value:
        raise _invalid(f"saved {label} must not be empty")
    result: list[str] = []
    seen: set[str] = set()
    for item in value:
        checked = _checked_id(item)
        if checked in seen:
            raise _invalid(f"saved {label} contains duplicate identifiers")
        seen.add(checked)
        result.append(checked)
    return tuple(result)


def _sequence_ids(value: object, *, label: str) -> tuple[str, ...]:
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise _invalid(f"{label} must be an ordered list")
    result: list[str] = []
    seen: set[str] = set()
    for item in value:
        checked = _checked_id(item)
        if checked in seen:
            raise _invalid(f"{label} contains duplicate identifiers")
        seen.add(checked)
        result.append(checked)
    return tuple(result)


def normalize_cli_selection(value: object) -> tuple[str, ...]:
    """Validate one canonical ``--fixtures`` value without echoing input."""
    if value is None:
        return ()
    if isinstance(value, list):
        if not value:
            return ()
        if len(value) != 1:
            raise _invalid("--fixtures may be supplied only once")
        value = value[0]
    if not isinstance(value, str):
        raise _invalid("--fixtures expects one comma-separated list")
    if not value.strip():
        raise _invalid("--fixtures expects a nonempty comma-separated list")
    result: list[str] = []
    seen: set[str] = set()
    for raw in value.split(","):
        element = raw.strip()
        if not element:
            raise _invalid("--fixtures contains an empty element")
        checked = _checked_id(element)
        if checked not in seen:
            seen.add(checked)
            result.append(checked)
    return tuple(result)


def _roadmap_ids_for(pr: object) -> tuple[str, ...]:
    if not isinstance(pr, dict):
        raise _invalid("roadmap PR entry is malformed")
    raw = pr.get("fixtures", [])
    if not isinstance(raw, list):
        raise _invalid("roadmap fixture requirements must be a list")
    result: list[str] = []
    seen: set[str] = set()
    for item in raw:
        checked = _checked_id(item)
        if checked in seen:
            raise _invalid("roadmap fixture requirements contain duplicates")
        seen.add(checked)
        result.append(checked)
    return tuple(result)


def roadmap_ids(config: dict, pid: str) -> tuple[str, ...]:
    prs = config.get("prs")
    if not isinstance(prs, list):
        raise _invalid("roadmap PR list is malformed")
    matches = [pr for pr in prs if isinstance(pr, dict) and pr.get("id") == pid]
    if len(matches) != 1:
        raise _invalid("roadmap PR is missing or ambiguous")
    return _roadmap_ids_for(matches[0])


def union_ids(*groups: Sequence[str]) -> tuple[str, ...]:
    result: list[str] = []
    seen: set[str] = set()
    for group in groups:
        for raw in group:
            checked = _checked_id(raw)
            if checked not in seen:
                seen.add(checked)
                result.append(checked)
    return tuple(result)


def _validate_saved(entry: dict, roadmap: Sequence[str]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    if KEY not in entry:
        return (), union_ids(roadmap)
    record = entry[KEY]
    if not isinstance(record, dict) or set(record) != {"version", "cli_additions", "effective"}:
        raise _invalid("saved fixture selection has an invalid shape")
    if type(record.get("version")) is not int or record["version"] != VERSION:
        raise _invalid("saved fixture selection version is unsupported")
    cli = _id_list(record.get("cli_additions"), label="cli_additions")
    effective = _id_list(record.get("effective"), label="effective")
    if not cli and not roadmap:
        raise _invalid("saved fixture selection is forbidden for a fixture-free entry")
    expected = union_ids(roadmap, cli)
    if effective != expected:
        raise _invalid("saved effective fixture selection disagrees with roadmap and additions")
    return cli, effective


def validate_entry(entry: dict, roadmap: Sequence[str]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    if not isinstance(entry, dict):
        raise _invalid("saved PR entry is malformed")
    return _validate_saved(entry, roadmap)


def validated_effective(entry: dict, roadmap: Sequence[str]) -> tuple[str, ...]:
    return _validate_saved(entry, roadmap)[1]


def attempt_fixture_ids(record: object) -> tuple[str, ...] | None:
    if not isinstance(record, dict) or _ATTEMPT_FIELD not in record:
        return None
    return _id_list(record[_ATTEMPT_FIELD], label="attempt fixture_ids")


def attempt_or_claim_fixture_ids(entry: dict, record: object) -> tuple[str, ...] | None:
    """Return the immutable attempt list, then immutable claim list if present."""
    admitted = attempt_fixture_ids(record)
    if admitted is not None:
        return admitted
    if not isinstance(record, dict):
        return None
    claim = record.get(CLAIM_KEY)
    if claim is None:
        return None
    if not isinstance(claim, dict):
        raise _invalid("saved fixture claim is malformed")
    if "fixture_ids" not in claim:
        raise _invalid("saved fixture claim has no fixture identifiers")
    ids = _id_list(claim.get("fixture_ids"), label="claim fixture_ids")
    if not ids:
        raise _invalid("saved fixture claim has an empty fixture list")
    return ids


def is_fixture_linked(pr: dict, record: object) -> bool:
    """True when an attempt/claim proves fixture linkage (legacy ``pr.fixtures`` fallback)."""
    if not isinstance(record, dict):
        return bool(pr.get("fixtures"))
    admitted = attempt_fixture_ids(record)
    if admitted is not None:
        if admitted:
            return True
        return any(record.get(key) is not None for key in _LINK_KEYS)
    claim = record.get(CLAIM_KEY)
    if claim is not None:
        if not isinstance(claim, dict) or "fixture_ids" not in claim:
            raise _invalid("saved fixture claim is malformed")
        ids = _id_list(claim.get("fixture_ids"), label="claim fixture_ids")
        if ids:
            return True
    if any(record.get(key) is not None for key in _LINK_KEYS):
        return True
    return bool(pr.get("fixtures"))


def _validate_requirements(orch: Any, effective: Sequence[str]) -> None:
    if not effective:
        return
    from .engine import StopWorkflow
    from .fixture_coding import FixtureCodingError, plan_fixture_exports

    specs = orch.context.fixture_specs or {}
    if not isinstance(specs, Mapping):
        raise StopWorkflow("FIXTURE_CONFIG_INVALID: fixture specs are invalid")
    runtime = getattr(orch, "fixture_runtime", None)
    try:
        ambient = (dict(runtime.ambient()) if runtime is not None
                   else dict(os.environ))
        plan_fixture_exports(effective, specs, ambient)
    except FixtureCodingError as exc:
        raise StopWorkflow(str(exc)) from None


@dataclass(frozen=True)
class PreparedSelection:
    cli_additions: tuple[str, ...]
    effective: tuple[str, ...]

    def record(self) -> dict | None:
        if not self.effective:
            return None
        return {
            "version": VERSION,
            "cli_additions": list(self.cli_additions),
            "effective": list(self.effective),
        }


def prepare_for_transition(
    orch: Any,
    pid: str,
    *,
    old_config: dict | None = None,
    new_config: dict | None = None,
    cli_ids: Sequence[str] | None = None,
) -> PreparedSelection:
    """Read-only validation and computation for a same-save admission."""
    old = orch.config if old_config is None else old_config
    new = orch.config if new_config is None else new_config
    entry = orch.state.get("prs", {}).get(pid)
    if not isinstance(entry, dict):
        raise _invalid("saved PR entry is missing")
    old_roadmap = roadmap_ids(old, pid)
    new_roadmap = roadmap_ids(new, pid)
    raw_cli = orch.context.fixture_selection if cli_ids is None else cli_ids
    current_cli = _sequence_ids(raw_cli, label="current CLI selection")
    existing_cli, _existing_effective = _validate_saved(entry, old_roadmap)
    additions = union_ids(existing_cli, current_cli)
    effective = union_ids(new_roadmap, additions)
    if not effective and KEY in entry:
        raise _invalid("saved fixture selection is forbidden for a fixture-free entry")
    _validate_requirements(orch, effective)
    return PreparedSelection(additions, effective)


def apply_prepared(entry: dict, prepared: PreparedSelection) -> bool:
    desired = prepared.record()
    if entry.get(KEY) == desired:
        return False
    if desired is None:
        entry.pop(KEY, None)
    else:
        entry[KEY] = desired
    return True


def admit_selection(
    orch: Any,
    pid: str,
    *,
    old_config: dict | None = None,
    new_config: dict | None = None,
    cli_ids: Sequence[str] | None = None,
    save: bool = True,
) -> tuple[str, ...]:
    prepared = prepare_for_transition(
        orch, pid, old_config=old_config, new_config=new_config, cli_ids=cli_ids,
    )
    entry = orch.state["prs"][pid]
    changed = apply_prepared(entry, prepared)
    if changed and save:
        orch.save()
    return prepared.effective


def current_effective(orch: Any, pid: str) -> tuple[str, ...]:
    entry = orch.state.get("prs", {}).get(pid)
    if not isinstance(entry, dict):
        raise _invalid("saved PR entry is missing")
    roadmap = roadmap_ids(orch.config, pid)
    return validated_effective(entry, roadmap)


def selection_callback(orch: Any, pid: str, *, old_config: dict | None = None,
                       new_config: dict | None = None):
    """Return a same-save admission callback that revalidates before applying."""
    def callback(_record: dict | None = None) -> None:
        from .selection_override import selected_pr

        selected_pr(orch.config, orch.state, pid)
        prepared = prepare_for_transition(
            orch, pid, old_config=old_config, new_config=new_config,
        )
        apply_prepared(orch.entry(pid), prepared)
    return callback


def validate_orchestrator_state(orch: Any) -> None:
    """Validate all persisted selections against the appropriate pinned definition."""
    state = orch.state
    if not isinstance(state, dict):
        raise _invalid("workflow state is malformed")
    if KEY in state:
        raise _invalid("saved fixture selection is displaced outside a PR entry")
    prs = state.get("prs")
    if not isinstance(prs, dict):
        raise _invalid("workflow PR entries are malformed")
    pending = getattr(orch, "pending_roadmap_amendment", None)
    old_config = pending.old_config if pending is not None else None
    pending_pid = pending.pr_id if pending is not None else None
    for pid, entry in prs.items():
        if not isinstance(pid, str) or not isinstance(entry, dict):
            raise _invalid("saved PR entry is malformed")
        config = old_config if old_config is not None and pending_pid == pid else orch.config
        try:
            roadmap = roadmap_ids(config, pid)
        except FixtureSelectionError:
            # Unknown saved identifiers are reported by the existing state check.
            if not any(item.get("id") == pid for item in orch.config.get("prs", [])):
                continue
            raise
        validated_effective(entry, roadmap)
        record = entry.get("execution")
        attempt_fixture_ids(record)
    return None


def any_saved_effective(state: object) -> bool:
    if not isinstance(state, dict):
        return False
    prs = state.get("prs")
    if not isinstance(prs, dict):
        return False
    for entry in prs.values():
        if not isinstance(entry, dict):
            continue
        record = entry.get(KEY)
        if isinstance(record, dict) and record.get("effective"):
            return True
    return False


def saved_sets(entry: dict) -> tuple[tuple[str, ...], tuple[str, ...]] | None:
    if not isinstance(entry, dict) or KEY not in entry:
        return ((), ())
    record = entry[KEY]
    if not isinstance(record, dict) or set(record) != {"version", "cli_additions", "effective"}:
        return None
    if type(record.get("version")) is not int or record["version"] != VERSION:
        return None
    try:
        return (
            _id_list(record.get("cli_additions"), label="cli_additions"),
            _id_list(record.get("effective"), label="effective"),
        )
    except FixtureSelectionError:
        return None


def validate_attempt_selection(orch: Any, pid: str, requirements: Sequence[str]) -> None:
    """Require a fixture claim/attempt to match its admitted attempt list."""
    entry = orch.state.get("prs", {}).get(pid)
    if not isinstance(entry, dict):
        raise _invalid("saved PR entry is missing")
    record = entry.get("execution")
    admitted = attempt_or_claim_fixture_ids(entry, record)
    if admitted is not None and tuple(requirements) != admitted:
        raise _invalid("fixture requirements disagree with the admitted attempt list")


def fixture_link(orch: Any, pid: str, pr: dict, record: object) -> bool:
    """Recovery helper using immutable attempt/claim evidence when present."""
    if getattr(orch, "fixture_runtime", None) is None:
        return False
    entry = orch.state.get("prs", {}).get(pid, {})
    if isinstance(entry, dict) and isinstance(record, dict):
        admitted = attempt_or_claim_fixture_ids(entry, record)
        if admitted is not None:
            if admitted:
                return True
            return any(record.get(key) is not None for key in _LINK_KEYS)
    return is_fixture_linked(pr, record)
