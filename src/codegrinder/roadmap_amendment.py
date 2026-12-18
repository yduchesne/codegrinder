"""Explicit blocked-planning continuation with narrowly compatible roadmap edits."""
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
        raw = read_snapshot(path)
        if _sha(raw) != pin:
            raise RoadmapAmendmentError("ROADMAP_AMENDMENT_SNAPSHOT_DIGEST_MISMATCH")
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
    old = _parse(raw)
    definition = orch.state.get("roadmap_definition_sha256")
    if "roadmap_definition_sha256" not in orch.state:
        matches = _sha(raw) == pin
    else:
        matches = (isinstance(definition, str) and _SHA.fullmatch(definition) is not None
                   and definition in (roadmap_definition_sha256(old), *legacy_roadmap_definitions(old)))
    if not matches:
        raise RoadmapAmendmentError("ROADMAP_AMENDMENT_PRIOR_UNPROVEN: old roadmap must match the saved fingerprint")
    return raw, old, source


def _semantic_pr(pr: dict) -> dict:
    return {key: value for key, value in pr.items() if key != "status"}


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
            future[key] = sorted(k for k in a if a[k] != b[k])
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
    old_acceptance, new_acceptance = a.pop("acceptance"), b.pop("acceptance")
    if a != b or new_acceptance[:len(old_acceptance)] != old_acceptance or old_checks == new_checks:
        raise RoadmapAmendmentError(error + "_NOT_ADDITIVE: " + before["id"])
    old_commands = [check_command(item) for item in old_checks]
    new_commands = [check_command(item) for item in new_checks]
    if ([item for item in new_commands if item in old_commands] != old_commands
            or any(is_host_only_check(item) and item not in new_checks for item in old_checks)):
        raise RoadmapAmendmentError(error + "_REMOVED_OR_REORDERED: " + before["id"])
    return {"old_checks": old_checks, "new_checks": new_checks,
            "added_acceptance": new_acceptance[len(old_acceptance):]}


def initial_check_changes(old: dict, new: dict, state: dict, pid: str) -> tuple[dict[str, list[str]], bytes]:
    """Approve only additive verification changes before any implementation."""
    from . import roadmap_decomposition

    if {k: v for k, v in old.items() if k not in {"prs", "merge_mode"}} != {
        k: v for k, v in new.items() if k not in {"prs", "merge_mode"}
    }:
        raise RoadmapAmendmentError("ROADMAP_INITIAL_CHECKS_SHARED_CONTRACT_CHANGED")
    ids = [pr["id"] for pr in old["prs"]]
    if ids != [pr["id"] for pr in new["prs"]] or pid not in ids:
        raise RoadmapAmendmentError("ROADMAP_INITIAL_CHECKS_PR_ORDER_CHANGED")
    start = ids.index(pid)
    entries = state["prs"]
    if set(entries) != set(ids[:start + 1]):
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
        if _semantic_pr(before) == _semantic_pr(after):
            continue
        changes[key] = _additive_checks(before, after, error="ROADMAP_INITIAL_CHECKS")
        if index > start:
            future[key] = sorted(k for k in _semantic_pr(before)
                                 if before[k] != after[k])
    if pid not in changes:
        raise RoadmapAmendmentError("ROADMAP_INITIAL_CHECKS_NO_ACTIVE_CHANGE")
    return future, json_bytes({
        "version": 1, "kind": "initial_plan_checks", "pr_id": pid,
        "from_definition_sha256": roadmap_definition_sha256(old),
        "to_definition_sha256": roadmap_definition_sha256(new),
        "completed_prefix": ids[:start], "changes": changes,
    })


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
    entry = orch.state["prs"].get(pid)
    if not isinstance(entry, dict) or not planning_resume_candidate(entry) or entry.get("superseded_by"):
        raise RoadmapAmendmentError("ROADMAP_AMENDMENT_NOT_BLOCKED_PLANNING")
    prior, old, proof = _prior_snapshot(orch, pid)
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
    if amendment.qualification is None and amendment.decomposition is None:
        additions, added_fixtures, future = compatible_changes(
            amendment.old_config, orch.config, orch.state, amendment.pr_id,
        )
        if (additions != amendment.additions or added_fixtures != amendment.added_fixtures
                or future != amendment.future):
            raise RoadmapAmendmentError("ROADMAP_AMENDMENT_CHANGED_DURING_ADMISSION")
    if amendment.qualification is not None:
        from . import roadmap_decomposition, runner_lock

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
class FutureChecksAmendment:
    prior_raw: bytes
    current_raw: bytes
    completed: tuple[str, ...]
    future: tuple[str, ...]


def prepare_future_checks(orch: Any, raw: bytes) -> FutureChecksAmendment:
    """Stage only additive qualification changes at a completed-prefix boundary.

    No started PR, receipt or historical attempt can receive a new definition.
    This deliberately does not support arbitrary future roadmap editing.
    """
    entries = orch.state["prs"]
    ids = [pr["id"] for pr in orch.config["prs"]]
    completed = tuple(ids[:len(entries)])
    if (not completed or set(completed) != set(entries)
            or any(not is_completed(entry.get("stage"))
                   or type(entry.get("pr_number")) is not int or entry["pr_number"] < 1
                   or any(not isinstance(entry.get(key), str) or not entry[key]
                          for key in ("pr_url", "merged_at", "merge_commit"))
                   or (isinstance(entry.get("execution"), dict)
                       and entry["execution"].get("status") == "RUNNING")
                   for entry in entries.values())):
        raise RoadmapAmendmentError("ROADMAP_FUTURE_CHECKS_REQUIRE_COMPLETED_PREFIX")
    # Unlike stopped-planning amendment, this narrow path needs an actual saved
    # snapshot. Do not guess the old definition from an arbitrary merged tree.
    if not _snapshot_path(orch.state_dir, orch.state.get("roadmap_sha256")).exists():
        raise RoadmapAmendmentError("ROADMAP_FUTURE_CHECKS_PRIOR_SNAPSHOT_REQUIRED")
    prior, old, _ = _prior_snapshot(orch, completed[-1])
    new = orch.config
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
    return FutureChecksAmendment(prior, raw, completed, tuple(changed))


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


def admit_future_checks(orch: Any, amendment: FutureChecksAmendment) -> None:
    """Pin reviewed future checks only on ordinary run, before scheduling."""
    from . import publication, runner_lock
    from .engine import git, utcnow
    from .roadmap_decomposition import _blob

    runner_lock.require(orch.state_dir)
    if (read_snapshot(orch.roadmap) != amendment.current_raw
            or _parse(amendment.current_raw) != orch.config
            or prepare_future_checks(orch, amendment.current_raw) != amendment):
        raise RoadmapAmendmentError("ROADMAP_FUTURE_CHECKS_CHANGED_DURING_ADMISSION")
    base = orch.config["base_branch"]
    head = git(orch.repo, "rev-parse", f"refs/remotes/origin/{base}")
    if (not publication.sha_valid(head)
            or publication.remote_head(orch.repo, base, git) != head
            or _blob(orch, head) != amendment.current_raw):
        raise RoadmapAmendmentError("ROADMAP_FUTURE_CHECKS_PULL_REVIEWED_BASE_REQUIRED")
    verify_completed(orch, amendment.completed, head, "ROADMAP_FUTURE_CHECKS")
    if (read_snapshot(orch.roadmap) != amendment.current_raw
            or publication.remote_head(orch.repo, base, git) != head):
        raise RoadmapAmendmentError("ROADMAP_FUTURE_CHECKS_CHANGED_DURING_ADMISSION")
    history = orch.state.get("roadmap_future_check_history", [])
    inputs = orch.state.get("roadmap_input_history", [])
    if (not isinstance(history, list) or any(not isinstance(event, dict) for event in history)
            or not isinstance(inputs, list) or any(not isinstance(event, dict) for event in inputs)):
        raise RoadmapAmendmentError("ROADMAP_FUTURE_CHECKS_HISTORY_INVALID")
    old_raw = preserve_snapshot(orch.state_dir, amendment.prior_raw)
    new_raw = preserve_snapshot(orch.state_dir, amendment.current_raw)
    now = utcnow()
    history.append({
        "at": now, "from_sha256": old_raw, "to_sha256": new_raw,
        "from_definition_sha256": orch.state["roadmap_definition_sha256"],
        "to_definition_sha256": orch.definition_hash, "base": head,
        "completed": list(amendment.completed), "future": list(amendment.future),
    })
    inputs.append({"at": now, "from_sha256": old_raw, "to_sha256": new_raw})
    orch.state.update(roadmap_future_check_history=history, roadmap_input_history=inputs,
                      roadmap_sha256=new_raw, roadmap_definition_sha256=orch.definition_hash)
    orch.save()
