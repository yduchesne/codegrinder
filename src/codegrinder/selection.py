"""Pure, dependency-aware PR selection and status normalization.

Completion labels are only scheduling hints until reconciled against GitHub by
the orchestrator. A selector never authorizes a merge or marks work complete.
"""
from __future__ import annotations

from typing import Protocol, runtime_checkable


COMPLETED_ALIASES = frozenset({"done", "complete", "completed", "merged"})
PENDING_ALIASES = frozenset({
    "pending", "planned", "todo", "to do", "not started", "not_started",
    "open",
})
IN_PROGRESS_ALIASES = frozenset({"in progress", "in_progress", "in-progress"})
HOLD_STATUSES = frozenset({"BLOCKED", "FAILED", "STOPPED"})
ROADMAP_STATUSES = frozenset({"DONE", "PENDING", "IN_PROGRESS", "SUSPENDED"}) | HOLD_STATUSES


class PRSelectionError(ValueError):
    """A roadmap PR cannot be safely selected."""


def is_completed(value: object) -> bool:
    """Recognize supported completion aliases, case-insensitively."""
    return isinstance(value, str) and value.strip().casefold() in COMPLETED_ALIASES


def normalize_roadmap_status(value: str) -> str:
    """Validate a user-supplied Markdown status and normalize its meaning."""
    normalized = value.strip().casefold()
    if normalized in COMPLETED_ALIASES:
        return "DONE"
    if normalized in PENDING_ALIASES:
        return "PENDING"
    if normalized in IN_PROGRESS_ALIASES:
        return "IN_PROGRESS"
    if normalized in {"blocked", "failed", "stopped", "aborted", "suspended"}:
        return "STOPPED" if normalized == "aborted" else normalized.upper()
    raise PRSelectionError(f"ROADMAP_INVALID_STATUS: {value!r}")


def roadmap_hold_reason(pr: dict, entry: dict) -> str | None:
    """A roadmap hold is operator intent, not a mutation of execution state."""
    status, stage, pid = pr.get("status"), entry.get("stage"), pr["id"]
    if (status == "SUSPENDED" and not entry.get("roadmap_suspension")
            and not entry.get("suspension_history") and not is_completed(stage)):
        return f"ROADMAP_SUSPENSION_UNTRACKED: {pid} requires a reviewed prerequisite insertion"
    if status in HOLD_STATUSES:
        if is_completed(stage):
            return f"ROADMAP_STATUS_CONFLICT: {pid} declared {status} but saved as complete"
        return f"ROADMAP_PR_HELD: {pid} declared {status}"
    if status == "IN_PROGRESS" and stage is None:
        return f"ROADMAP_IN_PROGRESS_UNTRACKED: {pid} requires a saved checkpoint or reconciliation"
    return None


@runtime_checkable
class PRSelector(Protocol):
    """Choose a PR without modifying roadmap or persistent state."""

    def next_pr(self, prs: list[dict], entries: dict[str, dict]) -> dict | None: ...


class SequentialPRSelector:
    """Take the first unfinished PR and reject unsatisfied dependencies."""

    def next_pr(self, prs: list[dict], entries: dict[str, dict]) -> dict | None:
        for pr in prs:
            pid = pr["id"]
            entry = entries.get(pid, {})
            reason = roadmap_hold_reason(pr, entry)
            if reason is not None:
                raise PRSelectionError(reason)
            if is_completed(entry.get("stage")):
                continue
            if pr.get("status") == "DONE":
                raise PRSelectionError(f"ROADMAP_COMPLETION_UNVERIFIED: {pid} requires GitHub reconciliation")
            for dependency in pr["depends_on"]:
                if not is_completed(entries.get(dependency, {}).get("stage")):
                    raise PRSelectionError(
                        f"DEPENDENCY_NOT_DONE: {pid} depends on {dependency}"
                    )
            return pr
        return None
