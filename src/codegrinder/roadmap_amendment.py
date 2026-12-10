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
from .prompt_artifacts import MAX_INPUT_BYTES, read_snapshot, utf8, write_once
from .roadmap import legacy_roadmap_definitions, parse_roadmap, roadmap_definition_sha256
from .selection import is_completed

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


def compatible_changes(old: dict, new: dict, state: dict, pid: str) -> tuple[list[str], dict[str, list[str]]]:
    """Allow scope additions on the stopped PR and edits to untouched later PRs.

    Shared policy/checks, PR identifiers/order and started PR contracts remain
    unchanged. The normal parser has already checked dependency ordering.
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
    future: dict[str, list[str]] = {}
    seen_target = False
    for old_pr, new_pr in zip(old["prs"], new["prs"], strict=True):
        a, b = _semantic_pr(old_pr), _semantic_pr(new_pr)
        key = a["id"]
        if key == pid:
            seen_target = True
            old_paths, new_paths = a.pop("allowed_paths"), b.pop("allowed_paths")
            if a != b:
                raise RoadmapAmendmentError("ROADMAP_AMENDMENT_ACTIVE_CONTRACT_CHANGED")
            if len(set(new_paths)) != len(new_paths) or [p for p in new_paths if p in old_paths] != old_paths:
                raise RoadmapAmendmentError("ROADMAP_AMENDMENT_NOT_ADDITIVE")
            additions = [p for p in new_paths if p not in old_paths]
        elif a != b:
            if (not seen_target or key in entries or is_completed(old_pr.get("status"))
                    or is_completed(new_pr.get("status"))):
                raise RoadmapAmendmentError(f"ROADMAP_AMENDMENT_STARTED_OR_EARLIER_PR_CHANGED: {key}")
            future[key] = sorted(k for k in a if a[k] != b[k])
    if not seen_target or not (additions or future):
        raise RoadmapAmendmentError("ROADMAP_AMENDMENT_NO_COMPATIBLE_CHANGE")
    return additions, future


@dataclass(frozen=True)
class Amendment:
    pr_id: str
    prior_raw: bytes
    current_raw: bytes
    old_config: dict
    proof: str
    additions: list[str]
    future: dict[str, list[str]]
    decomposition: bytes | None = None

    def supplemental_prompt(self) -> bytes:
        if self.decomposition is not None:
            return (
                b"The operator explicitly approved decomposition of this blocked initial PLAN. "
                b"The amended roadmap and source revision are binding. Implement only the retained "
                b"PR's new goal, acceptance and allowed paths. Do not implement transferred work early. "
                b"The following approved mapping preserves obligations in subsequent dependent PRs. "
                b"Preserve all unchanged safety contracts and mandatory checks; return BLOCKED for "
                b"any unresolved decision.\n" + self.decomposition
            )
        if not self.additions:
            raise RoadmapAmendmentError(
                "RESUME_PROMPT_REQUIRED: future roadmap edits alone do not resolve the stopped PR; supply --prompt or --prompt-file"
            )
        return (
            "The operator explicitly resumed after amending the roadmap. The amended roadmap is the "
            "binding scope. Reinvestigate the recorded planning blocker using the added allowed paths "
            "listed below. Preserve every unchanged goal, dependency, acceptance criterion, mandatory "
            "check and safety invariant. Do not assume the blocker is resolved; return BLOCKED if it remains.\n"
            + json.dumps(self.additions, ensure_ascii=True, indent=2)
        ).encode("utf-8")


def prepare(orch: Any, pid: str, raw: bytes, *, decomposition: bytes | None = None) -> Amendment:
    entry = orch.state["prs"].get(pid)
    if not isinstance(entry, dict) or not planning_resume_candidate(entry) or entry.get("superseded_by"):
        raise RoadmapAmendmentError("ROADMAP_AMENDMENT_NOT_BLOCKED_PLANNING")
    prior, old, proof = _prior_snapshot(orch, pid)
    if decomposition is None:
        additions, future = compatible_changes(old, orch.config, orch.state, pid)
    else:
        from . import roadmap_decomposition

        roadmap_decomposition.validate(old, orch.config, orch.state, pid, decomposition)
        additions, future = [], {}
    history = orch.state.get("roadmap_amendment_history", [])
    if not isinstance(history, list) or any(not isinstance(event, dict) for event in history):
        raise RoadmapAmendmentError("ROADMAP_AMENDMENT_HISTORY_INVALID")
    if not isinstance(orch.state.get("roadmap_input_history", []), list):
        raise RoadmapAmendmentError("ROADMAP_AMENDMENT_HISTORY_INVALID")
    return Amendment(pid, prior, raw, old, proof, additions, future, decomposition)


def commit(orch: Any, amendment: Amendment, record: dict) -> None:
    """Stage the new pins in memory for the SAME atomic save as resume admission."""
    from .engine import utcnow

    if read_snapshot(orch.roadmap) != amendment.current_raw:
        raise RoadmapAmendmentError("ROADMAP_AMENDMENT_CHANGED_DURING_RESUME")
    refresh = None
    if amendment.decomposition is not None:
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
        "added_allowed_paths": amendment.additions, "future_pr_fields": amendment.future,
    }
    if refresh is not None:
        event["decomposition_refresh"] = refresh
        event["kind"] = "decomposition"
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
