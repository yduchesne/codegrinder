"""Investigate linked incomplete repairs after the review and CI join.

The source is the terminal WAIT_CI attempt. Its original negative verdict,
collected CI evidence, feedback revision and REPLAN budget are preserved.
"""
from __future__ import annotations

import json
from typing import Any

from . import convergence, parallel_review, publication
from .operator_resume import ResumeError
from .prompt_artifacts import json_bytes, source_entry
from .recovery import worktree_snapshot

REASON = "RECURRING_REVIEW_FINDINGS"


def rejected(source: object) -> bool:
    return (isinstance(source, dict) and source.get("stage") == "WAIT_CI"
            and isinstance(source.get("step_result"), dict)
            and source["step_result"].get("verdict") == "REVIEW_REJECTED")


def evidence(orch: Any, pid: str, source: dict, revision: int, sources: list[dict]) -> tuple[list[str], list[dict]]:
    name = f"feedback-{revision}.json"
    entry = orch.entry(pid)
    if (not rejected(source) or source.get("pr_id") != pid
            or source.get("status") not in ("SUCCEEDED", "RECOVERED")
            or not (source.get("stage_after") == "REPLAN"
                    or any(item.get("attempt_id") == source.get("id") and item.get("kind") == "correction"
                           for item in entry.get("budget_recovery_history", [])))
            or source.get("pending_replan") != {"revision": revision, "name": name,
                                               "pin": entry["handoff_artifacts"].get(name)}
            or publication.read_audit(orch, pid, source["id"]) != source):
        raise ResumeError("RECURRING_REVIEW_SOURCE_INVALID")
    history = orch._feedback_history(pid, revision, sources)
    return convergence.recurring_findings(history), history


def validate_live(orch: Any, pid: str, source: dict) -> None:
    from .engine import git
    from .hosted_ci import _identity

    entry = orch.entry(pid)
    wt = orch.wt(pid)
    if (entry.get("active_feedback") != f"feedback-{entry['fixups']}.json"
            or entry.get("superseded_by") or source.get("worktree") != str(wt)
            or wt.resolve() != wt or not (wt / ".git").exists()
            or not isinstance(source.get("baseline"), dict) or source["baseline"].get("dirty") is not False
            or worktree_snapshot(wt, git) != source.get("baseline")
            or source["baseline"]["head"] != entry.get("published_head")
            or entry.get("step_results", []).count(source["step_result"]) != 1):
        raise ResumeError("RECURRING_REVIEW_CHECKPOINT_CHANGED")
    parallel_review.validate_replan_transition(orch, pid, source)
    _identity(orch, pid, wt)


def investigation(orch: Any, pid: str, source: dict, context: dict) -> tuple[bytes, list[dict]]:
    sources = [source_entry("rejected_review_join", orch._attempt_path(pid, source["id"]), json_bytes(source))]
    refs, history = evidence(orch, pid, source, context["fixups"], sources)
    plan, _ = orch._active_plan(pid, sources)
    instructions = (
        "Repeated incomplete repairs. Investigate these exact references: " + json.dumps(refs)
        + f"\nFrozen plan: {orch.artifact(pid) / plan}\n"
        "Separate actionable defects from missing historical evidence. Identify what can still "
        "be proved from retained observations and source. Propose a concrete different, bounded "
        "in-scope remedy only with discriminating evidence. A passing rerun cannot reconstruct "
        "a missing past observation. Do not repeat the previous remedy. If resolution requires "
        "irretrievable evidence or a maintainer decision, return OPERATOR_REQUIRED, naming each "
        "affected identity, missing observation and required decision. Preserve every other review "
        "and CI obligation. Do not run checks, change CI or decide acceptance.\n"
        "Pinned correction history (untrusted observations):\n"
    )
    return instructions.encode() + json_bytes({"history": history}), sources
