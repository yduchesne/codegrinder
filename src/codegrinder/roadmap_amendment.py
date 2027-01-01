"""Reviewed roadmap changes during blocked planning or between completed PR cycles."""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .operator_resume import planning_resume_candidate
from .prompt_artifacts import MAX_INPUT_BYTES, json_bytes, read_snapshot, utf8, write_once
from .roadmap import (
    legacy_roadmap_definitions, parse_roadmap, roadmap_definition_sha256, check_command, is_host_only_check,
)
from .selection import HOLD_STATUSES, is_completed
from .fixture_spec import validate_fixture_id

_SHA = re.compile(r"[a-f0-9]{64}")


class RoadmapAmendmentError(ValueError):
    """The pinned definition or admissibility of an amendment cannot be proven."""


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _snapshot_path(state_dir: Path, digest: object) -> Path:
    if not isinstance(digest, str) or not _SHA.fullmatch(digest):
        raise RoadmapAmendmentError("ROADMAP_AMENDMENT_PIN_INVALID")
    path = state_dir / "roadmap-snapshots" / (digest + ".md")
    if path.resolve() != path:
        raise RoadmapAmendmentError("ROADMAP_AMENDMENT_SNAPSHOT_UNSAFE")
    return path


def preserve_snapshot(state_dir: Path, raw: bytes) -> str:
    """Save exact bytes privately before admitting a definition; never overwrite."""
    digest = _sha(raw)
    write_once(_snapshot_path(state_dir, digest), raw)
    return digest


def _parse(raw: bytes) -> dict:
    from .engine import validate_roadmap

    config = parse_roadmap(utf8(raw).replace("\r\n", "\n").replace("\r", "\n"))
    validate_roadmap(config)
    return config


def _prior_snapshot(orch: Any, pid: str) -> tuple[bytes, dict, str]:
    """Prove the old execution definition, including for pre-snapshot checkpoints."""
    from .publication import sha_valid

    pin = orch.state.get("roadmap_sha256")
    path = _snapshot_path(orch.state_dir, pin)
    if path.exists():
        raw = _read_prior(path, pin)
        source = "snapshot"
    else:
        # Older releases saved only the hashes. The stopped worktree's exact
        # journaled HEAD is a candidate source, not proof by itself.
        entry = orch.state["prs"][pid]
        record = entry.get("execution")
        baseline = record.get("baseline") if isinstance(record, dict) else None
        head = baseline.get("head") if isinstance(baseline, dict) else None
        if not sha_valid(head) or not orch.roadmap.is_relative_to(orch.repo):
            raise RoadmapAmendmentError(
                "ROADMAP_AMENDMENT_PRIOR_UNAVAILABLE: restore the original roadmap to seed its snapshot"
            )
        relative = orch.roadmap.relative_to(orch.repo).as_posix()
        object_name = f"{head}:{relative}"
        # Read a bounded, local Git object; no network, checkout or mutation.
        size = subprocess.run(["git", "cat-file", "-s", object_name], cwd=orch.repo,
                              capture_output=True, timeout=30, check=False)
        if (size.returncode or not size.stdout.strip().isdigit()
                or not 0 < int(size.stdout.strip()) <= MAX_INPUT_BYTES):
            raise RoadmapAmendmentError(
                "ROADMAP_AMENDMENT_PRIOR_UNAVAILABLE: restore the original roadmap to seed its snapshot"
            )
        result = subprocess.run(["git", "cat-file", "blob", object_name], cwd=orch.repo,
                                capture_output=True, timeout=30, check=False)
        if result.returncode or len(result.stdout) != int(size.stdout.strip()):
            raise RoadmapAmendmentError("ROADMAP_AMENDMENT_PRIOR_UNAVAILABLE")
        raw = result.stdout
        source = f"git:{head}"
    return raw, _prove_definition(orch.state, raw), source


def _read_prior(path: Path, pin: object) -> bytes:
    raw = read_snapshot(path)
    if _sha(raw) != pin:
        raise RoadmapAmendmentError("ROADMAP_AMENDMENT_SNAPSHOT_DIGEST_MISMATCH")
    return raw


def _prove_definition(state: dict, raw: bytes) -> dict:
    old = _parse(raw)
    definition = state.get("roadmap_definition_sha256")
    if "roadmap_definition_sha256" not in state:
        matches = _sha(raw) == state.get("roadmap_sha256")
    else:
        matches = (isinstance(definition, str) and _SHA.fullmatch(definition) is not None
                   and definition in (roadmap_definition_sha256(old), *legacy_roadmap_definitions(old)))
    if not matches:
        raise RoadmapAmendmentError("ROADMAP_AMENDMENT_PRIOR_UNPROVEN: old roadmap must match the saved fingerprint")
    return old


def _semantic_pr(pr: dict) -> dict:
    return {key: value for key, value in pr.items() if key != "status"}


def _changed_fields(before: dict, after: dict) -> list[str]:
    # A new optional section has no key in the previous definition.
    return sorted(k for k in before.keys() | after.keys() if before.get(k) != after.get(k))


def _fixture_sequence(value: object) -> list[str]:
    if not isinstance(value, list):
        raise RoadmapAmendmentError("ROADMAP_AMENDMENT_INVALID_FIXTURE_REQUIREMENTS")
    result: list[str] = []
    seen: set[str] = set()
    for item in value:
        try:
            checked = validate_fixture_id(item)
        except ValueError as exc:
            raise RoadmapAmendmentError("ROADMAP_AMENDMENT_INVALID_FIXTURE_REQUIREMENTS") from exc
        if checked in seen:
            raise RoadmapAmendmentError("ROADMAP_AMENDMENT_INVALID_FIXTURE_REQUIREMENTS")
        seen.add(checked)
        result.append(checked)
    return result


def compatible_changes(old: dict, new: dict, state: dict, pid: str
                       ) -> tuple[list[str], list[str], dict[str, list[str]]]:
    """Allow additive scope/fixtures on the stopped PR and edits to untouched later PRs.

    Shared policy/checks, PR identifiers/order and started PR contracts remain
    unchanged. Existing fixture IDs keep their exact order and position.
    The normal parser has already checked dependency ordering.
    """
    if {k: v for k, v in old.items() if k not in {"prs", "merge_mode"}} != {
        k: v for k, v in new.items() if k not in {"prs", "merge_mode"}
    }:
        raise RoadmapAmendmentError("ROADMAP_AMENDMENT_SHARED_CONTRACT_CHANGED")
    if [p["id"] for p in old["prs"]] != [p["id"] for p in new["prs"]]:
        raise RoadmapAmendmentError("ROADMAP_AMENDMENT_PR_ORDER_CHANGED")
    entries = state["prs"]
    if pid not in entries or not planning_resume_candidate(entries[pid]) or entries[pid].get("superseded_by"):
        raise RoadmapAmendmentError("ROADMAP_AMENDMENT_NOT_BLOCKED_PLANNING")
    additions: list[str] = []
    added_fixtures: list[str] = []
    future: dict[str, list[str]] = {}
    seen_target = False
    for old_pr, new_pr in zip(old["prs"], new["prs"], strict=True):
        a, b = _semantic_pr(old_pr), _semantic_pr(new_pr)
        key = a["id"]
        if key == pid:
            seen_target = True
            old_paths, new_paths = a.pop("allowed_paths"), b.pop("allowed_paths")
            old_fixtures = _fixture_sequence(a.pop("fixtures", []))
            new_fixtures = _fixture_sequence(b.pop("fixtures", []))
            if a != b:
                raise RoadmapAmendmentError("ROADMAP_AMENDMENT_ACTIVE_CONTRACT_CHANGED")
            if len(set(new_paths)) != len(new_paths) or [p for p in new_paths if p in old_paths] != old_paths:
                raise RoadmapAmendmentError("ROADMAP_AMENDMENT_NOT_ADDITIVE")
            additions = [p for p in new_paths if p not in old_paths]
            if (len(new_fixtures) < len(old_fixtures)
                    or new_fixtures[:len(old_fixtures)] != old_fixtures):
                raise RoadmapAmendmentError("ROADMAP_AMENDMENT_NOT_ADDITIVE")
            added_fixtures = new_fixtures[len(old_fixtures):]
        elif a != b:
            if (not seen_target or key in entries or is_completed(old_pr.get("status"))
                    or is_completed(new_pr.get("status"))):
                raise RoadmapAmendmentError(f"ROADMAP_AMENDMENT_STARTED_OR_EARLIER_PR_CHANGED: {key}")
            future[key] = _changed_fields(a, b)
    if not seen_target or not (additions or added_fixtures or future):
        raise RoadmapAmendmentError("ROADMAP_AMENDMENT_NO_COMPATIBLE_CHANGE")
    return additions, added_fixtures, future


def _active_checks_changed(old: dict, new: dict, pid: str) -> bool:
    before = next((p for p in old["prs"] if p["id"] == pid), None)
    after = next((p for p in new["prs"] if p["id"] == pid), None)
    return before is not None and after is not None and (
        before["checks"] != after["checks"] or before["acceptance"] != after["acceptance"]
    )


def _additive_checks(before: dict, after: dict, *, error: str) -> dict:
    """Retain command order and all acceptance; permit only tighter ownership."""
    a, b = _semantic_pr(before), _semantic_pr(after)
    old_checks, new_checks = a.pop("checks"), b.pop("checks")
    old_probes, new_probes = a.pop("coding_host_checks", []), b.pop("coding_host_checks", [])
    old_acceptance, new_acceptance = a.pop("acceptance"), b.pop("acceptance")
    if a != b or new_acceptance[:len(old_acceptance)] != old_acceptance or old_checks == new_checks:
        raise RoadmapAmendmentError(error + "_NOT_ADDITIVE: " + before["id"])
    old_commands = [check_command(item) for item in old_checks]
    new_commands = [check_command(item) for item in new_checks]
    # New gates may opt in. Existing command permissions are pinned, including VERIFY-only.
    if [cmd for cmd in new_probes if cmd in old_commands] != old_probes:
        raise RoadmapAmendmentError(error + "_CODING_HOST_CHECKS_CHANGED: " + before["id"])
    if ([item for item in new_commands if item in old_commands] != old_commands
            or any(is_host_only_check(item) and item not in new_checks for item in old_checks)):
        raise RoadmapAmendmentError(error + "_REMOVED_OR_REORDERED: " + before["id"])
    delta = {"old_checks": old_checks, "new_checks": new_checks,
             "added_acceptance": new_acceptance[len(old_acceptance):]}
    if new_probes != old_probes:
        delta["added_coding_host_checks"] = [cmd for cmd in new_probes if cmd not in old_probes]
    return delta


def _check_manifest(old: dict, new: dict, pid: str, changes: dict) -> bytes:
    ids = [pr["id"] for pr in old["prs"]]
    return json_bytes({
        "version": 1, "kind": "initial_plan_checks", "pr_id": pid,
        "from_definition_sha256": roadmap_definition_sha256(old),
        "to_definition_sha256": roadmap_definition_sha256(new),
        "completed_prefix": ids[:ids.index(pid)], "changes": changes,
    })


def initial_check_changes(old: dict, new: dict, state: dict, pid: str) -> tuple[dict[str, list[str]], bytes]:
    """Approve only additive verification changes before any implementation."""
    from . import roadmap_decomposition, roadmap_suspension

    if {k: v for k, v in old.items() if k not in {"prs", "merge_mode"}} != {
        k: v for k, v in new.items() if k not in {"prs", "merge_mode"}
    }:
        raise RoadmapAmendmentError("ROADMAP_INITIAL_CHECKS_SHARED_CONTRACT_CHANGED")
    ids = [pr["id"] for pr in old["prs"]]
    if ids != [pr["id"] for pr in new["prs"]] or pid not in ids:
        raise RoadmapAmendmentError("ROADMAP_INITIAL_CHECKS_PR_ORDER_CHANGED")
    start = ids.index(pid)
    entries = state["prs"]
    parked = roadmap_suspension.qualification_target(old, new, state, pid)
    expected = set(ids[:start + 1])
    if parked is not None:
        expected.add(parked)
    if set(entries) != expected:
        raise RoadmapAmendmentError("ROADMAP_INITIAL_CHECKS_REQUIRE_COMPLETED_PREFIX")
    entry = entries[pid]
    # Reuse the stricter pre-implementation boundary used for decomposition,
    # including the finalized initial PLAN BLOCKER deferral.
    roadmap_decomposition._initial_boundary(entry)
    if (entry.get("decomposition_refresh") is not None
            or any(entry.get(key) for key in ("merged_at", "merge_commit", "base_reconciliation"))):
        raise RoadmapAmendmentError("ROADMAP_INITIAL_CHECKS_ALREADY_ADMITTED")
    future: dict[str, list[str]] = {}
    changes: dict[str, dict] = {}
    for index, (before, after) in enumerate(zip(old["prs"], new["prs"], strict=True)):
        key = before["id"]
        if key == parked:
            # This separate, unchanged checkpoint is revalidated under the lock.
            continue
        if index < start:
            saved = entries[key]
            if (_semantic_pr(before) != _semantic_pr(after) or not is_completed(saved.get("stage"))
                    or after.get("status") not in (before.get("status"), "DONE")
                    or after.get("status") in HOLD_STATUSES
                    or type(saved.get("pr_number")) is not int or saved["pr_number"] < 1
                    or any(not isinstance(saved.get(k), str) or not saved[k]
                           for k in ("pr_url", "merged_at", "merge_commit"))
                    or (isinstance(saved.get("execution"), dict)
                        and saved["execution"].get("status") == "RUNNING")):
                raise RoadmapAmendmentError("ROADMAP_INITIAL_CHECKS_COMPLETED_PREFIX_CHANGED: " + key)
            continue
        statuses = (None, "PENDING", "IN_PROGRESS") if index == start else (None, "PENDING")
        if before.get("status") not in statuses or after.get("status") not in statuses:
            raise RoadmapAmendmentError("ROADMAP_INITIAL_CHECKS_STATUS_INVALID: " + key)
        fields = _changed_fields(_semantic_pr(before), _semantic_pr(after))
        if not fields:
            continue
        changes[key] = _additive_checks(before, after, error="ROADMAP_INITIAL_CHECKS")
        if index > start:
            future[key] = fields
    if pid not in changes:
        raise RoadmapAmendmentError("ROADMAP_INITIAL_CHECKS_NO_ACTIVE_CHANGE")
    return future, _check_manifest(old, new, pid, changes)


@dataclass(frozen=True)
class Amendment:
    pr_id: str
    prior_raw: bytes
    current_raw: bytes
    old_config: dict
    proof: str
    additions: list[str]
    added_fixtures: list[str]
    future: dict[str, list[str]]
    decomposition: bytes | None = None
    qualification: bytes | None = None

    def supplemental_prompt(self) -> bytes:
        if self.qualification is not None:
            return (
                b"The operator explicitly approved additive verification changes during blocked initial PLAN. "
                b"The reviewed amended roadmap and refreshed base are binding. Reinvestigate the blocker "
                b"under that definition. Preserve every existing acceptance obligation and check; "
                b"implement host-only gates but leave their execution to orchestrator VERIFY. "
                b"Do not assume qualification passed or weaken any policy. Return BLOCKED for any "
                b"unresolved indispensable prerequisite. Approved changes:\n" + self.qualification
            )
        if self.decomposition is not None:
            return (
                b"The operator explicitly approved decomposition of this blocked initial PLAN. "
                b"The amended roadmap and source revision are binding. Implement only the retained "
                b"PR's new goal, acceptance and allowed paths. Do not implement transferred work early. "
                b"The following approved mapping preserves obligations in subsequent dependent PRs. "
                b"Preserve all unchanged safety contracts and mandatory checks; return BLOCKED for "
                b"any unresolved decision.\n" + self.decomposition
            )
        if not self.additions and not self.added_fixtures:
            raise RoadmapAmendmentError(
                "RESUME_PROMPT_REQUIRED: future roadmap edits alone do not resolve the stopped PR; supply --prompt or --prompt-file"
            )
        if self.additions and self.added_fixtures:
            scope = "added allowed paths and fixture requirements"
            payload: object = {"allowed_paths": self.additions, "fixtures": self.added_fixtures}
        elif self.added_fixtures:
            scope = "added fixture requirements"
            payload = self.added_fixtures
        else:
            scope = "added allowed paths"
            payload = self.additions
        return (
            "The operator explicitly resumed after amending the roadmap. The amended roadmap is the "
            f"binding scope. Reinvestigate the recorded planning blocker using the {scope} "
            "listed below. Preserve every unchanged goal, dependency, acceptance criterion, mandatory "
            "check and safety invariant. Do not assume the blocker is resolved; return BLOCKED if it remains.\n"
            + json.dumps(payload, ensure_ascii=True, indent=2)
        ).encode("utf-8")


def prepare(orch: Any, pid: str, raw: bytes, *, decomposition: bytes | None = None) -> Amendment:
    from . import roadmap_suspension

    entry = orch.state["prs"].get(pid)
    if not isinstance(entry, dict) or not planning_resume_candidate(entry) or entry.get("superseded_by"):
        raise RoadmapAmendmentError("ROADMAP_AMENDMENT_NOT_BLOCKED_PLANNING")
    prior, old, proof = _prior_snapshot(orch, pid)
    if any(roadmap_suspension.KEY in e or roadmap_suspension.RETURN in e for e in orch.state["prs"].values()):
        if decomposition is not None or not _active_checks_changed(old, orch.config, pid):
            raise RoadmapAmendmentError("ROADMAP_SUSPENSION_QUALIFICATION_REQUIRED")
    qualification = None
    if decomposition is None:
        if _active_checks_changed(old, orch.config, pid):
            if proof != "snapshot":
                raise RoadmapAmendmentError("ROADMAP_INITIAL_CHECKS_PRIOR_SNAPSHOT_REQUIRED")
            future, qualification = initial_check_changes(old, orch.config, orch.state, pid)
            additions: list[str] = []
            added_fixtures: list[str] = []
        else:
            additions, added_fixtures, future = compatible_changes(old, orch.config, orch.state, pid)
    else:
        from . import roadmap_decomposition

        roadmap_decomposition.validate(old, orch.config, orch.state, pid, decomposition)
        additions, added_fixtures, future = [], [], {}
    history = orch.state.get("roadmap_amendment_history", [])
    if not isinstance(history, list) or any(not isinstance(event, dict) for event in history):
        raise RoadmapAmendmentError("ROADMAP_AMENDMENT_HISTORY_INVALID")
    if not isinstance(orch.state.get("roadmap_input_history", []), list):
        raise RoadmapAmendmentError("ROADMAP_AMENDMENT_HISTORY_INVALID")
    return Amendment(pid, prior, raw, old, proof, additions, added_fixtures, future, decomposition, qualification)


def commit(orch: Any, amendment: Amendment, record: dict) -> None:
    """Stage the new pins in memory for the SAME atomic save as resume admission."""
    from .engine import utcnow

    if (read_snapshot(orch.roadmap) != amendment.current_raw
            or _parse(amendment.current_raw) != orch.config):
        raise RoadmapAmendmentError("ROADMAP_AMENDMENT_CHANGED_DURING_RESUME")
    refresh = None
    suspension = None
    if amendment.qualification is None and amendment.decomposition is None:
        additions, added_fixtures, future = compatible_changes(
            amendment.old_config, orch.config, orch.state, amendment.pr_id,
        )
        if (additions != amendment.additions or added_fixtures != amendment.added_fixtures
                or future != amendment.future):
            raise RoadmapAmendmentError("ROADMAP_AMENDMENT_CHANGED_DURING_ADMISSION")
    if amendment.qualification is not None:
        from . import roadmap_decomposition, roadmap_suspension, runner_lock

        runner_lock.require(orch.state_dir)
        prior, old, proof = _prior_snapshot(orch, amendment.pr_id)
        future, approval = initial_check_changes(old, orch.config, orch.state, amendment.pr_id)
        if (prior != amendment.prior_raw or proof != "snapshot" or old != amendment.old_config
                or _parse(amendment.current_raw) != orch.config
                or future != amendment.future or approval != amendment.qualification):
            raise RoadmapAmendmentError("ROADMAP_INITIAL_CHECKS_CHANGED_DURING_ADMISSION")
        # Normal resume reconciles all completed PRs against GitHub first.
        # The clean base refresh must also contain every completed merge.
        ancestors = tuple(orch.state["prs"][p["id"]]["merge_commit"]
                          for p in old["prs"][:[p["id"] for p in old["prs"]].index(amendment.pr_id)])
        suspension = roadmap_suspension.verify_qualification(orch, amendment)
        if suspension is not None:
            ancestors += (suspension["base"],)
        refresh = roadmap_decomposition.prepare_refresh(
            orch, amendment.pr_id, record, amendment.current_raw, approval,
            required_ancestors=ancestors,
        )
    elif amendment.decomposition is not None:
        from . import roadmap_decomposition

        roadmap_decomposition.validate(amendment.old_config, orch.config, orch.state,
                                       amendment.pr_id, amendment.decomposition)
        refresh = roadmap_decomposition.prepare_refresh(
            orch, amendment.pr_id, record, amendment.current_raw, amendment.decomposition,
        )
    old_snapshot = preserve_snapshot(orch.state_dir, amendment.prior_raw)
    new_snapshot = preserve_snapshot(orch.state_dir, amendment.current_raw)
    old_raw = orch.state["roadmap_sha256"]
    old_definition = orch.state.get("roadmap_definition_sha256")
    now = utcnow()
    event = {
        "at": now, "pr_id": amendment.pr_id, "source_attempt_id": record["id"],
        "from_sha256": old_raw, "to_sha256": new_snapshot,
        "from_definition_sha256": old_definition, "to_definition_sha256": orch.definition_hash,
        "prior_snapshot_sha256": old_snapshot, "prior_source": amendment.proof,
        "added_allowed_paths": amendment.additions, "added_fixtures": amendment.added_fixtures,
        "future_pr_fields": amendment.future,
    }
    if refresh is not None:
        if suspension is not None:
            from .prompt_artifacts import fingerprint

            event["suspension"] = fingerprint(json_bytes(suspension))
        event["decomposition_refresh"] = refresh
        # Preserve the existing refresh receipt format and restart path.
        event["kind"] = "initial_plan_checks" if amendment.qualification is not None else "decomposition"
        event["from_revision"] = amendment.old_config["revision"]
        event["to_revision"] = orch.config["revision"]
        orch.entry(amendment.pr_id)["decomposition_refresh"] = refresh
        orch.state["roadmap_revision"] = orch.config["revision"]
    orch.state.setdefault("roadmap_amendment_history", []).append(event)
    orch.state.setdefault("roadmap_input_history", []).append({
        "at": now, "from_sha256": old_raw, "to_sha256": new_snapshot,
    })
    orch.state["roadmap_sha256"] = new_snapshot
    orch.state["roadmap_definition_sha256"] = orch.definition_hash


@dataclass(frozen=True)
class CycleAmendment:
    prior_raw: bytes
    current_sha256: str
    completed: tuple[str, ...]


@dataclass(frozen=True)
class FutureChecksAmendment(CycleAmendment):
    code = "ROADMAP_FUTURE_CHECKS"
    history_key = "roadmap_future_check_history"
    future: tuple[str, ...]


@dataclass(frozen=True)
class RoadmapAppend(CycleAmendment):
    code = "ROADMAP_APPEND"
    history_key = "roadmap_append_history"
    prior_revision: str
    appended: tuple[str, ...]


def _appended_ids(old: dict, new: dict, completed: tuple[str, ...]) -> tuple[str, ...]:
    """Only the revision label and a nonempty pending suffix may extend the definition."""
    boundary = len(old["prs"])
    if len(completed) > boundary:
        raise RoadmapAmendmentError("ROADMAP_APPEND_UNEXPECTED_CHECKPOINT")
    if {k: v for k, v in old.items() if k not in {"prs", "revision"}} != {
        k: v for k, v in new.items() if k not in {"prs", "revision"}
    }:
        raise RoadmapAmendmentError("ROADMAP_APPEND_SHARED_CONTRACT_CHANGED")
    for before, after in zip(old["prs"], new["prs"][:boundary], strict=True):
        pid = before["id"]
        if _semantic_pr(before) != _semantic_pr(after):
            raise RoadmapAmendmentError("ROADMAP_APPEND_EXISTING_PR_CHANGED: " + pid)
        # A confirmed merge may also be annotated DONE. No hold may be
        # cleared, or new completion claimed, as part of an append.
        if pid in completed:
            if before.get("status") in HOLD_STATUSES or after.get("status") not in (before.get("status"), "DONE"):
                raise RoadmapAmendmentError("ROADMAP_APPEND_STATUS_INVALID: " + pid)
        elif before.get("status") not in (None, "PENDING") or after.get("status") != before.get("status"):
            raise RoadmapAmendmentError("ROADMAP_APPEND_STATUS_INVALID: " + pid)
    appended = new["prs"][boundary:]
    for pr in appended:
        if pr.get("status") not in (None, "PENDING"):
            raise RoadmapAmendmentError("ROADMAP_APPEND_STATUS_INVALID: " + pr["id"])
    return tuple(pr["id"] for pr in appended)


def _completed_prefix(entries: dict, ids: list[str], code: str) -> tuple[str, ...]:
    completed = tuple(ids[:len(entries)])
    if not completed or set(completed) != set(entries):
        raise RoadmapAmendmentError(f"{code}_REQUIRE_COMPLETED_PREFIX")
    for entry in entries.values():
        record = entry.get("execution")
        if (not is_completed(entry.get("stage"))
                or type(entry.get("pr_number")) is not int or entry["pr_number"] < 1
                or any(not isinstance(entry.get(key), str) or not entry[key]
                       for key in ("pr_url", "merged_at", "merge_commit"))
                or (record is not None and (not isinstance(record, dict) or record.get("status") == "RUNNING"))):
            raise RoadmapAmendmentError(f"{code}_REQUIRE_COMPLETED_PREFIX")
    return completed


def prepare_between_cycles(
    state_dir: Path, state: dict, new: dict, current_sha256: str,
) -> FutureChecksAmendment | RoadmapAppend:
    """Classify a parsed, validated roadmap locally. Only locked run can admit it."""
    # No fallback to the stopped planning worktree or to an arbitrary merged tree.
    pin = state.get("roadmap_sha256")
    path = _snapshot_path(state_dir, pin)
    if not path.exists() or "roadmap_definition_sha256" not in state:
        raise RoadmapAmendmentError("ROADMAP_AMENDMENT_PRIOR_SNAPSHOT_REQUIRED")
    prior = _read_prior(path, pin)
    old = _prove_definition(state, prior)
    entries = state["prs"]
    ids = [pr["id"] for pr in new["prs"]]
    if len(new["prs"]) > len(old["prs"]):
        completed = _completed_prefix(entries, ids, RoadmapAppend.code)
        appended = _appended_ids(old, new, completed)
        _check_history(state, RoadmapAppend)
        return RoadmapAppend(prior, current_sha256, completed, old["revision"], appended)

    completed = _completed_prefix(entries, ids, FutureChecksAmendment.code)
    if ({k: v for k, v in old.items() if k not in {"prs", "merge_mode"}}
            != {k: v for k, v in new.items() if k not in {"prs", "merge_mode"}}
            or [pr["id"] for pr in old["prs"]] != ids):
        raise RoadmapAmendmentError("ROADMAP_FUTURE_CHECKS_SHARED_CONTRACT_CHANGED")
    changed = []
    for before, after in zip(old["prs"], new["prs"], strict=True):
        pid = before["id"]
        a, b = _semantic_pr(before), _semantic_pr(after)
        if pid in entries:
            if a != b or after.get("status") in HOLD_STATUSES:
                raise RoadmapAmendmentError("ROADMAP_FUTURE_CHECKS_STARTED_PR_CHANGED: " + pid)
            continue
        if before.get("status") not in (None, "PENDING") or after.get("status") not in (None, "PENDING"):
            raise RoadmapAmendmentError("ROADMAP_FUTURE_CHECKS_STATUS_INVALID: " + pid)
        if a == b:
            continue
        _additive_checks(before, after, error="ROADMAP_FUTURE_CHECKS")
        changed.append(pid)
    if not changed:
        raise RoadmapAmendmentError("ROADMAP_FUTURE_CHECKS_NO_CHANGE")
    _check_history(state, FutureChecksAmendment)
    return FutureChecksAmendment(prior, current_sha256, completed, tuple(changed))


def _check_history(state: dict, kind: type[FutureChecksAmendment] | type[RoadmapAppend]) -> None:
    for key in (kind.history_key, "roadmap_input_history"):
        history = state.get(key, [])
        if not isinstance(history, list) or any(not isinstance(event, dict) for event in history):
            raise RoadmapAmendmentError(f"{kind.code}_HISTORY_INVALID")


def verify_completed(orch: Any, completed: tuple[str, ...], head: str, code: str) -> None:
    """Reprove saved GitHub identity and merge ancestry on the reviewed base."""
    from . import publication
    from .engine import run

    for pid in completed:
        pr = next(item for item in orch.config["prs"] if item["id"] == pid)
        evidence = orch._verified_merge(pr)
        entry = orch.state["prs"][pid]
        if (not publication.sha_valid(entry.get("merge_commit"))
                or entry.get("pr_number") != evidence["number"] or entry.get("pr_url") != evidence["url"]
                or entry.get("merged_at") != evidence["mergedAt"]
                or entry["merge_commit"] != evidence["mergeCommit"]["oid"]
                or (entry.get("accepted_head") is not None and entry["accepted_head"] != evidence.get("headRefOid"))
                or run(["git", "merge-base", "--is-ancestor", entry["merge_commit"], head],
                       orch.repo, timeout=120, check=False).returncode != 0):
            raise RoadmapAmendmentError(f"{code}_MERGE_EVIDENCE_CHANGED: {pid}")


def admit_between_cycles(orch: Any, amendment: FutureChecksAmendment | RoadmapAppend) -> None:
    """Pin a reviewed amendment on ordinary run only, before scheduling."""
    from . import publication, runner_lock
    from .engine import atomic_json, git, utcnow
    from .roadmap_decomposition import _blob

    code = amendment.code
    runner_lock.require(orch.state_dir)
    current = read_snapshot(orch.roadmap)
    if (_sha(current) != amendment.current_sha256 or _parse(current) != orch.config
            or roadmap_definition_sha256(orch.config) != orch.definition_hash
            or prepare_between_cycles(orch.state_dir, orch.state, orch.config, orch.hash) != amendment):
        raise RoadmapAmendmentError(f"{code}_CHANGED_DURING_ADMISSION")
    base = orch.config["base_branch"]
    ref = f"refs/remotes/origin/{base}"
    head = git(orch.repo, "rev-parse", ref)
    if (not publication.sha_valid(head)
            or publication.remote_head(orch.repo, base, git) != head
            or _blob(orch, head) != current):
        raise RoadmapAmendmentError(f"{code}_PULL_REVIEWED_BASE_REQUIRED")
    verify_completed(orch, amendment.completed, head, code)
    if (publication.remote_head(orch.repo, base, git) != head
            or git(orch.repo, "rev-parse", ref) != head
            or read_snapshot(orch.roadmap) != current
            or prepare_between_cycles(orch.state_dir, orch.state, orch.config, orch.hash) != amendment):
        raise RoadmapAmendmentError(f"{code}_CHANGED_DURING_ADMISSION")
    runner_lock.require(orch.state_dir)
    old_raw = preserve_snapshot(orch.state_dir, amendment.prior_raw)
    new_raw = preserve_snapshot(orch.state_dir, current)
    now = utcnow()
    event = {
        "at": now, "from_sha256": old_raw, "to_sha256": new_raw,
        "from_definition_sha256": orch.state["roadmap_definition_sha256"],
        "to_definition_sha256": orch.definition_hash, "base": head,
        "completed": list(amendment.completed),
    }
    if isinstance(amendment, RoadmapAppend):
        event.update(from_revision=amendment.prior_revision, to_revision=orch.config["revision"],
                     appended=list(amendment.appended))
    else:
        event["future"] = list(amendment.future)
    change = {"at": now, "from_sha256": old_raw, "to_sha256": new_raw}
    # Publish all pins and history together. A failed write must not let a
    # subsequent save on this same runner accidentally admit the new inputs.
    updates = {
        amendment.history_key: [*orch.state.get(amendment.history_key, []), event],
        "roadmap_input_history": [*orch.state.get("roadmap_input_history", []), change],
        "roadmap_revision": orch.config["revision"],
        "roadmap_sha256": new_raw,
        "roadmap_definition_sha256": orch.definition_hash,
    }
    atomic_json(orch.state_file, {**orch.state, **updates})
    orch.state.update(updates)
