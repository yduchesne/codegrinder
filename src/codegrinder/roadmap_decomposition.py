"""Operator-approved decomposition and qualification refresh of an initial PLAN.

The manifest is an explicit scope transfer, not an agent-generated decision.
Historical contracts, attempt journals and original baselines remain immutable.
Only an authorized, pinned fast-forward may refresh the planning worktree.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

from . import publication
from .operator_resume import planning_resume_candidate, validate_prompt
from .prompt_artifacts import MAX_INPUT_BYTES, fingerprint, json_bytes, read_pinned, read_snapshot, write_once
from .recovery import worktree_snapshot
from .roadmap import roadmap_definition_sha256
from .selection import is_completed


class DecompositionError(ValueError):
    """A proposed decomposition or pending refresh cannot be proven."""


def _error(code: str) -> DecompositionError:
    return DecompositionError("ROADMAP_DECOMPOSITION_" + code)


def _text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _object(pairs: list[tuple[str, Any]]) -> dict:
    result: dict = {}
    for key, value in pairs:
        if key in result:
            raise _error("DUPLICATE_FIELD")
        result[key] = value
    return result


def _manifest(raw: bytes) -> dict:
    try:
        value = json.loads(validate_prompt(raw), object_pairs_hook=_object)
    except (ValueError, RecursionError) as exc:
        raise _error("MANIFEST_INVALID") from exc
    if (not isinstance(value, dict) or set(value) != {
        "version", "pr_id", "from_definition_sha256", "to_definition_sha256", "groups",
    } or type(value["version"]) is not int or value["version"] != 1
            or not isinstance(value["groups"], list)):
        raise _error("MANIFEST_INVALID")
    return value


def _semantic(pr: dict) -> dict:
    return {key: value for key, value in pr.items() if key != "status"}


def _initial_boundary(entry: dict) -> None:
    """No implementation, publication, approved plan or correction may exist."""
    record, context = entry.get("execution"), entry.get("active_blocker")
    counts, admissions = entry.get("step_attempt_counts"), entry.get("step_attempt_admissions")
    history, results = entry.get("history"), entry.get("step_results")
    if (not planning_resume_candidate(entry) or entry.get("superseded_by")
            or not isinstance(record, dict)
            or not (record.get("stage") == "PLAN" and context is None
                    or record.get("stage") == "BLOCKER" and isinstance(context, dict)
                    and context.get("source_stage") == "PLAN")
            or entry.get("fixups") != 0
            or any(entry.get(key) for key in ("active_plan", "active_feedback", "published_head", "accepted_head",
                                             "pr_number", "pr_url", "merge_requested", "coding_results",
                                             "latest_coding_attempt", "latest_verify_attempt", "handoff_artifacts"))
            or not isinstance(counts, dict) or any(type(n) is not int or n < 0 for n in counts.values())
            or counts.get("code") != 0 or counts.get("review") != 0
            or not isinstance(admissions, list)
            or any(not isinstance(a, dict) or a.get("stage") not in ("PLAN", "BLOCKER") for a in admissions)
            or not isinstance(history, list)
            or any(not isinstance(h, dict) or h.get("from") not in ("PLAN", "BLOCKER", "STOPPED")
                   or h.get("to") not in ("PLAN", "BLOCKER", "STOPPED") for h in history)
            or not isinstance(results, list)
            or any(not isinstance(s, dict) or s.get("stage") not in ("PLAN", "BLOCKER") for s in results)):
        raise _error("INITIAL_PLAN_REQUIRED")


def _mapping(group: dict, prior: dict, parts: list[dict], established: set[str]) -> None:
    """Require explicit acceptance transfer, retaining every ordered check."""
    by_id = {part["id"]: part for part in parts}
    mappings, deferred = group["acceptance_map"], group["deferred_checks"]
    if not isinstance(mappings, list) or not isinstance(deferred, list) or not _text(group["goal_rationale"]):
        raise _error("TRANSFER_INVALID")
    seen: set[int] = set()
    for mapping in mappings:
        if (not isinstance(mapping, dict) or set(mapping) != {"old", "targets", "rationale"}
                or type(mapping["old"]) is not int or not 1 <= mapping["old"] <= len(prior["acceptance"])
                or mapping["old"] in seen or not _text(mapping["rationale"])
                or not isinstance(mapping["targets"], list) or not mapping["targets"]):
            raise _error("ACCEPTANCE_TRANSFER_INVALID")
        seen.add(mapping["old"])
        targets: set[tuple[str, int]] = set()
        for target in mapping["targets"]:
            if (not isinstance(target, dict) or set(target) != {"pr", "acceptance"}
                    or not isinstance(target["pr"], str) or target["pr"] not in by_id
                    or type(target["acceptance"]) is not int
                    or not 1 <= target["acceptance"] <= len(by_id[target["pr"]]["acceptance"])):
                raise _error("ACCEPTANCE_TARGET_INVALID")
            pair = (target["pr"], target["acceptance"])
            if pair in targets:
                raise _error("ACCEPTANCE_TARGET_INVALID")
            targets.add(pair)
    if seen != set(range(1, len(prior["acceptance"]) + 1)):
        raise _error("ACCEPTANCE_TRANSFER_INCOMPLETE")

    positions = {part["id"]: index for index, part in enumerate(parts)}
    starts: dict[int, int] = {}
    for item in deferred:
        if (not isinstance(item, dict) or set(item) != {"old", "first_pr", "reason"}
                or type(item["old"]) is not int or not 1 <= item["old"] <= len(prior["checks"])
                or item["old"] in starts or not isinstance(item["first_pr"], str)
                or positions.get(item["first_pr"], 0) == 0 or not _text(item["reason"])
                or prior["checks"][item["old"] - 1] in established):
            raise _error("CHECK_DEFERRAL_INVALID")
        starts[item["old"]] = positions[item["first_pr"]]
    for index, part in enumerate(parts):
        required = [check for n, check in enumerate(prior["checks"], 1) if index >= starts.get(n, 0)]
        observed = [check for check in part["checks"] if check in required]
        if observed != required:
            raise _error("CHECK_TRANSFER_INCOMPLETE")


def validate(old: dict, new: dict, state: dict, pid: str, raw: bytes) -> dict:
    """Validate an ordered suffix decomposition; never infer semantic equivalence."""
    manifest = _manifest(raw)
    if (manifest["pr_id"] != pid
            or manifest["from_definition_sha256"] != roadmap_definition_sha256(old)
            or manifest["to_definition_sha256"] != roadmap_definition_sha256(new)):
        raise _error("DEFINITION_MISMATCH")
    excluded = {"prs", "merge_mode", "revision"}
    if {k: v for k, v in old.items() if k not in excluded} != {
        k: v for k, v in new.items() if k not in excluded
    }:
        raise _error("SHARED_CONTRACT_CHANGED")
    prior, current = old["prs"], new["prs"]
    ids = [p["id"] for p in prior]
    if pid not in ids:
        raise _error("INITIAL_PLAN_REQUIRED")
    start = ids.index(pid)
    entries = state["prs"]
    if pid not in entries:
        raise _error("INITIAL_PLAN_REQUIRED")
    _initial_boundary(entries[pid])
    if set(entries) - set(ids[:start + 1]):
        raise _error("STARTED_SUFFIX")
    if len(current) < len(prior):
        raise _error("PR_ORDER_CHANGED")
    terminal: dict[str, str] = {}
    established: set[str] = set()
    for previous, amended in zip(prior[:start], current[:start], strict=True):
        saved = entries.get(previous["id"], {})
        if (_semantic(previous) != _semantic(amended)
                or not is_completed(saved.get("stage")) or not saved.get("merged_at") or not saved.get("merge_commit")
                or amended.get("status") not in (previous.get("status"), "DONE")):
            raise _error("COMPLETED_PREFIX_CHANGED")
        terminal[previous["id"]] = previous["id"]
        established.update(previous["checks"])
    groups = manifest["groups"]
    if len(groups) != len(prior) - start:
        raise _error("GROUPS_INCOMPLETE")
    position = start
    split = False
    for previous, group in zip(prior[start:], groups, strict=True):
        if (not isinstance(group, dict) or set(group) != {
            "original", "parts", "goal_rationale", "acceptance_map", "deferred_checks",
        } or group["original"] != previous["id"] or not isinstance(group["parts"], list)
                or not group["parts"] or group["parts"][0] != previous["id"]
                or any(not isinstance(part, str) for part in group["parts"])
                or any(part in ids for part in group["parts"][1:])):
            raise _error("GROUP_INVALID")
        parts = current[position:position + len(group["parts"])]
        if [part["id"] for part in parts] != group["parts"]:
            raise _error("PR_ORDER_CHANGED")
        if is_completed(previous.get("status")) or previous.get("status") not in (None, "PENDING", "IN_PROGRESS"):
            raise _error("SUFFIX_STATUS_INVALID")
        split = split or len(parts) > 1
        dependencies = {terminal[dep] for dep in previous["depends_on"]}
        for index, part in enumerate(parts):
            if part.get("status") not in (None, "PENDING", "IN_PROGRESS" if part["id"] == pid else "PENDING"):
                raise _error("SUFFIX_STATUS_INVALID")
            if not set(part["allowed_paths"]) <= set(previous["allowed_paths"]):
                raise _error("SCOPE_EXPANDED")
            if part.get("fixtures", []) != previous.get("fixtures", []):
                raise _error("FIXTURES_CHANGED")
            required = dependencies if index == 0 else {parts[index - 1]["id"]}
            if not required <= set(part["depends_on"]):
                raise _error("DEPENDENCY_TRANSFER_INVALID")
        _mapping(group, previous, parts, established)
        established.update(previous["checks"])
        terminal[previous["id"]] = parts[-1]["id"]
        position += len(parts)
    if not split or position != len(current):
        raise _error("PR_ORDER_CHANGED")
    return manifest


def _blob(orch: Any, head: str) -> bytes:
    if not orch.roadmap.is_relative_to(orch.repo):
        raise _error("TRACKED_ROADMAP_REQUIRED")
    name = f"{head}:{orch.roadmap.relative_to(orch.repo).as_posix()}"
    size = subprocess.run(["git", "cat-file", "-s", name], cwd=orch.repo,
                          capture_output=True, timeout=30, check=False)
    if (size.returncode or not size.stdout.strip().isdigit()
            or not 0 < int(size.stdout.strip()) <= MAX_INPUT_BYTES):
        raise _error("COMMITTED_ROADMAP_UNAVAILABLE")
    result = subprocess.run(["git", "cat-file", "blob", name], cwd=orch.repo,
                            capture_output=True, timeout=30, check=False)
    if result.returncode or len(result.stdout) != int(size.stdout.strip()):
        raise _error("COMMITTED_ROADMAP_UNAVAILABLE")
    return result.stdout


def _current_base(orch: Any, wt: Path) -> str:
    from .engine import git

    base = orch.config["base_branch"]
    head = git(wt, "rev-parse", f"refs/remotes/origin/{base}")
    if not publication.sha_valid(head) or publication.remote_head(wt, base, git) != head:
        raise _error("PULL_BASE_REQUIRED: git pull --ff-only origin " + base)
    return head


def _prove_ancestry(wt: Path, ancestor: str, descendant: str) -> None:
    from .engine import git

    if git(wt, "merge-base", ancestor, descendant) != ancestor:
        raise _error("NON_FAST_FORWARD")


def prepare_refresh(orch: Any, pid: str, record: dict, raw: bytes, manifest: bytes, *,
                    required_ancestors: tuple[str, ...] = ()) -> dict:
    """Read-only proof plus immutable receipt; no branch change before admission."""
    from .engine import git

    wt = orch.wt(pid)
    baseline = record.get("baseline")
    if (record.get("stage") != "PLAN" or not isinstance(baseline, dict)
            or baseline.get("dirty") is not False or baseline.get("path_count") != 0
            or not publication.sha_valid(baseline.get("head"))
            or worktree_snapshot(wt, git) != baseline):
        raise _error("BASELINE_INVALID")
    target = _current_base(orch, wt)
    _prove_ancestry(wt, baseline["head"], target)
    for ancestor in required_ancestors:
        if not publication.sha_valid(ancestor):
            raise _error("COMPLETED_MERGE_INVALID")
        _prove_ancestry(wt, ancestor, target)
    if _blob(orch, target) != raw:
        raise _error("COMMITTED_ROADMAP_MISMATCH")
    # Original live resume admission proves the branch is unpublished and no
    # worker survives. Do not allow orphaned accepted plan artifacts either.
    if any(orch.artifact(pid).glob("plan*.md")):
        raise _error("EXISTING_PLAN")
    receipt = {
        "pr_id": pid, "source_attempt_id": record["id"], "baseline": baseline,
        "target_head": target, "worktree": str(wt),
        "roadmap": fingerprint(raw), "manifest": fingerprint(manifest),
        "definition": orch.definition_hash,
    }
    path = orch.state_dir / "roadmap-decompositions"
    manifest_pin = write_once(path / (receipt["manifest"]["sha256"] + ".json"), manifest)
    if manifest_pin != receipt["manifest"]:
        raise _error("MANIFEST_PIN_INVALID")
    pin = write_once(path / (record["id"] + ".json"), json_bytes(receipt))
    return {"source_attempt_id": record["id"], "receipt": pin, "target_head": target}


def read_refresh(orch: Any, pid: str, aid: str, pending: dict) -> dict:
    """Read an immutable planning refresh, including after the PLAN consumed it."""
    from .operator_resume import _attempt_id

    if (not _attempt_id(pid, aid) or not isinstance(pending, dict)
            or set(pending) != {"source_attempt_id", "receipt", "target_head"}
            or pending["source_attempt_id"] != aid):
        raise _error("REFRESH_INVALID")
    path = orch.state_dir / "roadmap-decompositions"
    receipt = json.loads(read_pinned(path / (aid + ".json"), pending["receipt"]))
    if (not isinstance(receipt, dict) or set(receipt) != {
        "pr_id", "source_attempt_id", "baseline", "target_head", "worktree", "roadmap", "manifest", "definition",
    } or receipt["pr_id"] != pid or receipt["source_attempt_id"] != aid
            or receipt["target_head"] != pending["target_head"] or not publication.sha_valid(receipt["target_head"])):
        raise _error("REFRESH_INVALID")
    from .prompt_artifacts import valid_fingerprint

    if not valid_fingerprint(receipt["manifest"]):
        raise _error("MANIFEST_PIN_INVALID")
    read_pinned(path / (receipt["manifest"]["sha256"] + ".json"), receipt["manifest"])
    return receipt


def _pending(orch: Any, pid: str, record: dict) -> dict | None:
    """Resolve an admitted refresh only against the same immutable PLAN source."""
    entry = orch.state["prs"][pid]
    pending = entry.get("decomposition_refresh")
    if pending is None:
        return None
    aid = record.get("id")
    if not isinstance(aid, str) or entry.get("stage") != "PLAN" or record.get("stage") != "PLAN":
        raise _error("REFRESH_INVALID")
    receipt = read_refresh(orch, pid, aid, pending)
    if (receipt["baseline"] != record.get("baseline") or receipt["worktree"] != record.get("worktree")
            or receipt["definition"] != orch.definition_hash
            or receipt["definition"] != orch.state.get("roadmap_definition_sha256")
            or receipt["roadmap"] != fingerprint(read_snapshot(orch.roadmap))):
        raise _error("REFRESH_INVALID")
    events = orch.state.get("roadmap_amendment_history", [])
    prompts = entry.get("resume_prompts", [])
    if (not isinstance(events, list) or not events or not isinstance(events[-1], dict)
            or events[-1].get("pr_id") != pid or events[-1].get("source_attempt_id") != aid
            or events[-1].get("decomposition_refresh") != pending
            or events[-1].get("to_definition_sha256") != receipt["definition"]
            or events[-1].get("to_sha256") != receipt["roadmap"]["sha256"]
            or not isinstance(prompts, list) or not prompts or not isinstance(prompts[-1], dict)
            or prompts[-1].get("attempt_id") != aid or prompts[-1].get("stage") != "PLAN"):
        raise _error("REFRESH_ADMISSION_UNPROVEN")
    return receipt


def snapshot_matches(orch: Any, pid: str, record: dict, current: dict) -> bool:
    """The original audit is unchanged; only the admitted target may differ."""
    receipt = _pending(orch, pid, record)
    baseline = record.get("baseline")
    if receipt is None:
        return current == baseline
    if not isinstance(baseline, dict):
        raise _error("BASELINE_INVALID")
    return current == baseline or current == dict(baseline, head=receipt["target_head"])


def refresh_pending(orch: Any, pid: str) -> None:
    """Revalidate the original blocked source, then fast-forward exactly once.

    A crash before the merge leaves the old clean baseline; a crash after it
    leaves the exact pinned target. Neither permits adopting a third state.
    """
    from .engine import git
    from .operator_resume import validate_resume

    entry = orch.state["prs"][pid]
    if entry.get("decomposition_refresh") is None:
        return
    _, record, stage, pending = validate_resume(orch, pid)
    if stage != "PLAN" or not pending:
        raise _error("REFRESH_ADMISSION_UNPROVEN")
    receipt = _pending(orch, pid, record)
    if receipt is None:
        raise _error("REFRESH_INVALID")
    wt, target = orch.wt(pid), receipt["target_head"]
    current_base = _current_base(orch, wt)
    _prove_ancestry(wt, receipt["baseline"]["head"], target)
    _prove_ancestry(wt, target, current_base)
    if _blob(orch, target) != read_snapshot(orch.roadmap):
        raise _error("COMMITTED_ROADMAP_MISMATCH")
    current = worktree_snapshot(wt, git)
    expected = dict(receipt["baseline"], head=target)
    if current == receipt["baseline"] and current != expected:
        # No reset, rebase, branch replacement, autostash or overwrite of
        # ignored local files. The locked runner owns this clean branch.
        git(wt, "-c", "core.hooksPath=/dev/null", "-c", "merge.autoStash=false",
            "merge", "--ff-only", "--no-edit", "--no-overwrite-ignore", target)
    if worktree_snapshot(wt, git) != expected or git(wt, "branch", "--show-current") != orch._branch(pid):
        raise _error("REFRESH_WORKTREE_CHANGED")
    orch.logs.emit("ROADMAP_BASE_REFRESHED", pr_id=pid, step="plan", state="PLAN", disposition="SUCCEEDED")
