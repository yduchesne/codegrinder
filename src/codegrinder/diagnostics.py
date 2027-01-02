"""Read-only, selectively collected configuration and workflow diagnostics.

The overview and category renderers share one lazy local snapshot. No agents,
GitHub queries, workflow locks, checkpoints or artifact writes are performed.
"""
from __future__ import annotations

import hashlib
import platform
import re
import shutil
from collections import Counter
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import Sequence

from .config import GrindConfig
from .merge_policy import resolve_merge_policy
from .config_identity import configuration_input_status
from .authentication import AuthReport, format_report
from .engine import STAGES, StopWorkflow, validate_roadmap
from .roadmap import (RoadmapFormatError, parse_roadmap, roadmap_definition_sha256, roadmap_input_status,
                      legacy_roadmap_definitions)
from .selection import PRSelectionError, SequentialPRSelector, is_completed, roadmap_hold_reason
from .provider_backoff import waiting as provider_backoff_waiting
from .recovery import (preflight_retry_candidate, process_status, verification_retry_candidate, incomplete_check_index,
                       publication_recovery_candidate)
from .preflight import preflight_failure_reason, safe_preflight_code
from .step_results import StepResult
from . import fixture_selection, verification_recovery
from .operator_resume import planning_resume_candidate
from .hosted_ci import resume_candidate as ci_resume_candidate
from .recovery_guidance import RecoveryHint, entry_hint, manual, roadmap_amendment_hint, workflow_hint
from .prompt_artifacts import PromptArtifactError, read_snapshot, valid_fingerprint
from .prompt_templates import (
    PromptSelectionInfo, describe_prompt_inventory, describe_prompt_selections,
    inspect_prompt_selections, prompt_search_roots,
)
from .authoring_guides import (
    AuthoringGuideError, GuideSelection, guide_changed, resolve_authoring_guide, saved_guide_valid,
)
from .diagnostic_state import (
    _error_code,
    _read_state,
    _safe_pr_identifier,
    describe_state_inventory,
    review_response_details,
    safe_text,
)
from .fixture_diagnostics import FixtureDiagnosticView

CATEGORY_DESCRIPTIONS = {
    "config": "Configuration, agents, models and operational settings.",
    "roadmap": "Planned PRs, dependencies, statuses and selection.",
    "prompts": "Prompt layout, resolution and aggregation order.",
    "state": "Local state directory, checkpoints and execution artifacts.",
    "fixtures": "Fixture declarations, selections, recorded lifecycle evidence and advisory recovery.",
    "coding-host-checks": "Repository authorization, local KVM access and managed guest prerequisites.",
}
MAX_ROADMAP_BYTES = 16 * 1024 * 1024
MAX_PR_ROWS = 1000
_ATTEMPT_STATUSES = frozenset({
    "RUNNING", "SUCCEEDED", "FAILED", "INTERRUPTED", "RECOVERED", "SUPERSEDED",
})


def _path_label(path: Path | None) -> str:
    if path is None:
        return "N/A"
    try:
        exists = path.is_file()
    except OSError:
        return f"{safe_text(path)} (UNREADABLE)"
    return f"{safe_text(path)} ({'present' if exists else 'MISSING'})"


@dataclass(frozen=True)
class RoadmapSnapshot:
    config: dict | None
    status: str
    raw_sha256: str | None = None
    definition_sha256: str | None = None


def _read_roadmap(path: Path | None) -> RoadmapSnapshot:
    if path is None:
        return RoadmapSnapshot(None, "N/A (roadmap not configured)")
    try:
        if not path.is_file():
            return RoadmapSnapshot(None, "MISSING")
        raw = read_snapshot(path, limit=MAX_ROADMAP_BYTES)
        parsed = parse_roadmap(raw.decode("utf-8"))
        validate_roadmap(parsed)
        return RoadmapSnapshot(parsed, "VALID", hashlib.sha256(raw).hexdigest(),
                               roadmap_definition_sha256(parsed))
    except (OSError, UnicodeError, RoadmapFormatError, StopWorkflow, PromptArtifactError, RecursionError) as exc:
        return RoadmapSnapshot(None, f"INVALID ({safe_text(str(exc))!r})")


@dataclass
class DiagnosticSnapshot:
    config: GrindConfig
    repo: Path | None
    state_dir: Path | None
    roadmap: Path | None
    guide: Path | None
    trace_prompts: bool
    cli_merge_mode: str | None = None
    recovery_options: tuple[str, ...] = ()

    @cached_property
    def merge_policy(self):
        roadmap = self.roadmap_input.config
        return resolve_merge_policy(roadmap["merge_mode"] if roadmap else None,
                                    self.config.merge_mode, self.cli_merge_mode)

    @cached_property
    def state(self) -> tuple[dict | None, str]:
        return _read_state(self.state_dir)

    @cached_property
    def entries(self) -> dict:
        return self.state[0]["prs"] if self.state[0] is not None else {}

    @cached_property
    def roadmap_input(self) -> RoadmapSnapshot:
        return _read_roadmap(self.roadmap)

    @cached_property
    def roots(self) -> tuple[Path, ...]:
        return prompt_search_roots(self.config.prompt_directory, self.state_dir)

    @cached_property
    def selected_guide(self) -> tuple[GuideSelection | None, str | None]:
        try:
            return resolve_authoring_guide(
                self.guide, roots=self.roots, lookup=self.config.prompt_lookup,
                checkpoint=self.state[0] if self.guide is None else None,
            ), None
        except (AuthoringGuideError, OSError, RuntimeError) as exc:
            return None, safe_text(str(exc))

    @cached_property
    def prompt_selections(self) -> tuple[PromptSelectionInfo, ...]:
        return inspect_prompt_selections(self.roots, self.config.prompt_lookup, trace=self.trace_prompts)

    @cached_property
    def executable_paths(self) -> dict[str, str | None]:
        return {name: shutil.which(name) for name in ("git", "gh", "codex", "pi")}

    @cached_property
    def checkpoint(self) -> tuple[str, str, str, str]:
        return _last_checkpoint(self.entries)

    @cached_property
    def fixture_view(self) -> FixtureDiagnosticView:
        from .fixture_diagnostics import collect_fixture_view

        state, state_status = self.state
        roadmap = self.roadmap_input
        return collect_fixture_view(
            state_dir=self.state_dir,
            specs=self.config.fixtures,
            roadmap_config=roadmap.config,
            roadmap_status=roadmap.status,
            state=state,
            state_status=state_status,
        )


def _invalid_saved_pr_identifiers(entries: dict) -> int:
    return sum(1 for pid in entries if _safe_pr_identifier(pid) is None)


def _invalid_saved_pr_identifier_lines(entries: dict, *, indent: str = "  ") -> list[str]:
    count = _invalid_saved_pr_identifiers(entries)
    if not count:
        return []
    return [
        f"{indent}Invalid saved PR identifiers: {count} (redacted; reconciliation required)"
    ]


def _last_checkpoint(entries: dict) -> tuple[str, str, str, str]:
    # The state category is independent of the current roadmap. Use saved
    # activity timestamps, with exact identifier ordering to break ties.
    valid_entries = {
        pid: entry for pid, entry in entries.items()
        if _safe_pr_identifier(pid) is not None
    }
    order = {pid: n for n, pid in enumerate(sorted(valid_entries))}
    known = [(pid, entry) for pid, entry in valid_entries.items() if isinstance(entry, dict)]
    if not known:
        return "N/A", "N/A", "N/A", "N/A"

    def last_activity(item: tuple[str, dict]) -> tuple[str, int]:
        pid, entry = item
        dates: list[str] = []
        history = entry.get("history")
        if isinstance(history, list):
            dates.extend(event["at"] for event in history
                         if isinstance(event, dict) and isinstance(event.get("at"), str))
        attempt = entry.get("execution")
        if isinstance(attempt, dict):
            for key in ("started_at", "finished_at"):
                if isinstance(attempt.get(key), str):
                    dates.append(attempt[key])
        # Input timestamps originate from the controller's UTC ISO-8601 clock.
        # Do not infer completion from their ordering.
        return max(dates, default=""), order[pid]

    pid, entry = max(known, key=last_activity)
    stage = entry.get("stage")
    if not isinstance(stage, str):
        return pid, "UNKNOWN", "UNKNOWN", "INVALID (saved stage)"
    previous_step = stage
    if is_completed(stage) or stage in {"STOPPED", "BLOCKED"}:
        history = entry.get("history")
        if isinstance(history, list) and history:
            event = history[-1]
            if isinstance(event, dict) and isinstance(event.get("from"), str):
                previous_step = event["from"]

    if is_completed(stage):
        outcome = (
            "SUCCEEDED (saved merge evidence, not rechecked)"
            if entry.get("merged_at") and entry.get("merge_commit")
            else "UNVERIFIED (no saved merge evidence)"
        )
    elif stage == "BLOCKED":
        outcome = ("BLOCKED / ATTEMPT_BUDGET_EXHAUSTED"
                   if _error_code(entry.get("blocked_reason")) == "MAX_ATTEMPTS_REACHED"
                   else "BLOCKED")
    elif stage == "STOPPED":
        recorded = entry.get("last_step_result")
        if isinstance(recorded, dict) and recorded.get("execution_status") == "SUCCEEDED":
            if recorded.get("functional_outcome") == "BLOCKED":
                outcome = "BLOCKED / STOPPED (valid step verdict)"
            elif recorded.get("functional_outcome") == "NEGATIVE":
                outcome = "NEGATIVE / STOPPED (workflow policy)"
            else:
                outcome = "FAILED / STOPPED"
        else:
            outcome = "FAILED / STOPPED"
    elif stage == "WAIT_CI":
        observation = entry.get("review_observation")
        verdict = observation.get("verdict") if isinstance(observation, dict) else None
        if verdict == "PASS":
            outcome = "INCOMPLETE (review passed; awaiting required hosted CI)"
        elif verdict == "CHANGES_REQUIRED":
            outcome = "INCOMPLETE (review rejected; reconciling CI diagnostics)"
        else:
            outcome = "INCOMPLETE (awaiting required hosted CI)"
    elif stage == "WAIT_MERGE":
        outcome = "INCOMPLETE (awaiting confirmed merge)"
    else:
        outcome = "INCOMPLETE (checkpoint only; step may have been interrupted)"
    return pid, previous_step, stage, outcome


def _effective_status(pr: dict, entry: dict) -> str:
    stage = entry.get("stage")
    if stage is not None and not isinstance(stage, str):
        return "RECONCILIATION_REQUIRED"
    if "roadmap_suspension" in entry:
        return "SUSPENDED"
    reason = roadmap_hold_reason(pr, entry)
    if reason:
        if reason.startswith("ROADMAP_PR_HELD:"):
            return f"{pr['status']} (roadmap hold)"
        return "RECONCILIATION_REQUIRED"
    if is_completed(stage):
        if entry.get("merged_at") and entry.get("merge_commit"):
            return "MERGED (saved evidence; not rechecked)"
        return "MERGE_UNVERIFIED"
    if pr.get("status") == "DONE":
        return "MERGE_UNVERIFIED"
    if stage in {"BLOCKED", "STOPPED"}:
        return stage
    if stage in {"CODE", "CODE_FIXUP", "VERIFY", "PUBLISH", "WAIT_CI", "REVIEW", "REPLAN", "BLOCKER", "WAIT_MERGE"}:
        return "IN_PROGRESS"
    if stage == "PLAN" and entry.get("execution"):
        return "IN_PROGRESS"
    return "PENDING" if stage in (None, "PLAN") else "RECONCILIATION_REQUIRED"


def _offline_next(prs: list[dict], entries: dict) -> str:
    for pr in prs:
        pid = pr["id"]
        entry = entries.get(pid, {})
        stage = entry.get("stage")
        if pid in entries and (not isinstance(stage, str) or
                               (stage not in STAGES and not is_completed(stage))):
            return f"N/A (invalid saved stage for {pid})"
        record = entry.get("execution")
        if record is not None and (not isinstance(record, dict)
                                   or record.get("status") not in
                                   ("RUNNING", "SUCCEEDED", "FAILED", "INTERRUPTED", "RECOVERED", "SUPERSEDED")):
            return f"N/A (invalid saved execution for {pid})"
        if (isinstance(record, dict) and record.get("status") == "FAILED"
                and stage == record.get("stage") and entry_hint(pid, entry).action == "manual"):
            return f"{pid} (RECOVERY_BLOCKED; failed attempt requires reconciliation)"
        if pr.get("status") == "DONE" and not is_completed(entry.get("stage")):
            return f"N/A (roadmap completion for {pid} needs GitHub reconciliation)"
        if is_completed(entry.get("stage")) and not (
            entry.get("merged_at") and entry.get("merge_commit")
        ):
            return f"N/A (saved completion for {pid} lacks merge evidence)"
    try:
        selected = SequentialPRSelector().next_pr(prs, entries)
    except (PRSelectionError, KeyError, TypeError) as exc:
        code = str(exc).split(":", 1)[0]
        if code.startswith("ROADMAP_"):
            return f"N/A ({str(exc)}; reconciliation required)"
        if not code.startswith("DEPENDENCY_"):
            code = "SELECTION_BLOCKED"
        return f"N/A ({code}; reconciliation required)"
    if selected is None:
        return "N/A (roadmap completed in saved state; merges not rechecked)"
    pid = selected["id"]
    record = entries.get(pid, {}).get("execution")
    if "roadmap_suspension" in entries.get(pid, {}):
        return f"{pid} (suspended; ordinary run must verify prerequisite merges before reactivation)"
    if "suspension_return" in entries.get(pid, {}):
        return f"{pid} (reactivation prepared, pending live planning admission)"
    if provider_backoff_waiting(entries.get(pid, {})):
        status = entries[pid]["provider_backoff"]["status"]
        code = "PROVIDER_BACKOFF_EXHAUSTED" if status == "EXHAUSTED" else "PROVIDER_BACKOFF_PENDING"
        return f"{pid} ({code}; run must verify recovery evidence)"
    if preflight_retry_candidate(entries.get(pid, {})):
        return f"{pid} (PREFLIGHT_RETRY_PENDING; run must verify recovery evidence)"
    if verification_recovery.investigation_candidate(entries.get(pid, {})):
        return f"{pid} (VERIFY_RETRY_PENDING; resume can request BLOCKER investigation after live validation)"
    if verification_retry_candidate(entries.get(pid, {})):
        return f"{pid} (VERIFY_RETRY_PENDING; run must verify recovery evidence)"
    if publication_recovery_candidate(entries.get(pid, {})):
        return f"{pid} (PUBLISH_RECONCILIATION_PENDING; run must verify publication evidence)"
    if isinstance(record, dict) and record.get("status") == "RUNNING":
        decision = record.get("recovery") or {}
        if isinstance(decision, dict) and decision.get("decision") == "MANUAL_REQUIRED":
            return f"{pid} (RECOVERY_BLOCKED; manual intervention required)"
        return f"{pid} (RECOVERY_PENDING; run must reconcile attempt)"
    if record is None and entries.get(pid, {}).get("stage") in {
        "CODE", "CODE_FIXUP", "VERIFY", "PUBLISH", "WAIT_CI", "REVIEW", "REPLAN", "BLOCKER",
    }:
        return f"{pid} (LEGACY_CHECKPOINT_UNSAFE; manual reconciliation required)"
    if entries.get(pid, {}).get("stage") == "BLOCKED":
        reason = ("attempt budget exhausted"
                  if _error_code(entries[pid].get("blocked_reason")) == "MAX_ATTEMPTS_REACHED"
                  else "manual reconciliation required")
        return f"{pid} (BLOCKED; {reason})"
    if entries.get(pid, {}).get("stage") == "STOPPED":
        if ci_resume_candidate(entries[pid]):
            return f"{pid} (STOPPED; grind resume --pr {pid} --ci may reconcile)"
        if planning_resume_candidate(entries[pid]):
            return f"{pid} (STOPPED; operator prompt may resume planning)"
        return f"{pid} (STOPPED; manual reconciliation required)"
    return f"{pid} (offline candidate; GitHub not queried)"



def _configuration_summary(snapshot: DiagnosticSnapshot, *, details: bool, overview: bool = False) -> list[str]:
    config = snapshot.config
    lines = [
        f"  Python: {platform.python_version()}",
        f"  Repository: {safe_text(snapshot.repo) if snapshot.repo else 'N/A (not a Git checkout)'}",
        f"  Configuration: {safe_text(config.source) if config.source else 'N/A (built-in defaults)'}",
    ]
    lines.append(f"  Effective merge mode: {snapshot.merge_policy.describe()}")
    if not overview:
        preflight = config.preflight_settings
        policy = preflight.policy(config.coding_settings.backoff)
        lines.extend([
            f"  Roadmap: {_path_label(snapshot.roadmap)}",
            f"  TOML merge mode override: {config.merge_mode or 'N/A (inherit roadmap)'}",
            f"  Convergence reassessment after cycles: {config.reassessment_after_cycles or 'disabled'}",
            f"  Coding timeout: {config.coding_settings.timeout_seconds}s (CODE and CODE_FIXUP)",
            f"  Model preflight timeout: {preflight.timeout_seconds}s (also bounded by roadmap command timeout)",
            f"  Model preflight backoff: {'enabled' if policy.enabled else 'disabled'} "
            f"({'explicit override' if preflight.backoff is not None else 'inherited coding backoff policy'})",
            f"    Initial delay: {policy.initial_delay_seconds}s; multiplier: {policy.multiplier}",
            f"    Maximum delay: {policy.max_delay_seconds}s; window: {policy.max_elapsed_seconds}s; jitter: {policy.jitter}",
            f"  Coding provider backoff: {'enabled (supporting adapters)' if config.coding_settings.backoff.enabled else 'disabled'}",
            f"    Initial delay: {config.coding_settings.backoff.initial_delay_seconds}s; multiplier: {config.coding_settings.backoff.multiplier}",
            f"    Maximum delay: {config.coding_settings.backoff.max_delay_seconds}s; window: {config.coding_settings.backoff.max_elapsed_seconds}s; jitter: {config.coding_settings.backoff.jitter}",
            f"  Explicit authoring guide: {_path_label(snapshot.guide)}",
            f"  Prompt directory: {safe_text(config.prompt_directory)}",
            f"  Prompt lookup: {config.prompt_lookup}",
        ])
    lines.append("  Configured steps")
    for phase, settings in (("plan", config.plan), ("code", config.code), ("review", config.review),
                            ("blocker", config.blocker)):
        provider = f" provider={safe_text(settings['provider'])}" if "provider" in settings else ""
        lines.append(
            f"    {phase}: adapter={safe_text(settings['adapter'])}{provider} "
            f"model={safe_text(settings['model'])} reasoning_effort={safe_text(settings['reasoning_effort'])}"
            + (f" max_attempts={config.attempt_limits[phase]}" if details or not overview else "")
        )
        if phase == "blocker":
            lines.append("      Configuration source: " + ("inherited plan" if config.blocker_inherited else "steps.blocker"))
        route = config.attempt_routes.get(phase)
        if details and isinstance(route, dict):
            for rule in route.get("overrides", []):
                identity = rule["identity"]
                via = f" provider={safe_text(identity['provider'])}" if "provider" in identity else ""
                lines.append(
                    f"      from_attempt={rule['from_attempt']} (one-based): "
                    f"adapter={safe_text(identity['adapter'])}{via} model={safe_text(identity['model'])} "
                    f"reasoning_effort={safe_text(identity['reasoning_effort'])}"
                )
    if not overview or details:
        log_dir = config.logging.directory or (snapshot.state_dir / "logs" if snapshot.state_dir else None)
        lines.extend([
            "  Logging",
            f"    stdout={str(config.logging.stdout).lower()} files={str(config.logging.files).lower()} "
            f"level={config.logging.level}",
            f"    Directory: {safe_text(log_dir)}",
        ])
        if details:
            lines.extend([
                f"    max_bytes={config.logging.max_bytes} backup_count={config.logging.backup_count}",
                "  Authentication configuration",
                f"    Interval: {config.authentication.check_interval_seconds}s",
                f"    Timeout: {config.authentication.check_timeout_seconds}s",
                f"    Before each step: {str(config.authentication.check_before_each_step).lower()}",
                f"  Configuration SHA-256: {config.sha256 or 'N/A (built-in defaults)'}",
                f"  Configuration definition SHA-256: {config.definition_sha256 or 'N/A'}",
            ])
    if details:
        lines.append("  Installed CLIs (presence only; authentication and models not tested)")
        lines.extend(f"    {name}: {safe_text(path)}" for name, path in snapshot.executable_paths.items())
    else:
        missing = [name for name, path in snapshot.executable_paths.items() if path is None]
        lines.append("  CLI executables missing: " + (", ".join(missing) or "none (presence only)"))
    return lines


def _guide_summary(snapshot: DiagnosticSnapshot, *, details: bool, include_sources: bool) -> list[str]:
    selection, error = snapshot.selected_guide
    if selection is None:
        return [f"  Authoring guide: INVALID ({error!r})"]
    lines = [f"  Authoring guide lookup: {selection.mode}" +
             (" (explicit; exclusive)" if selection.explicit else " (automatic)")]
    if selection.explicit and snapshot.guide is None:
        lines.append("  Authoring guide selection: verified saved explicit guide")
    if len(selection.sources) == 1:
        lines.append(f"  Authoring guide: {safe_text(selection.sources[0].path)} (present)")
    elif snapshot.state_dir is not None:
        lines.append(f"  Authoring guide: {safe_text(selection.effective_path(snapshot.state_dir))} "
                     "(combined; materialized on run)")
    else:
        lines.append("  Authoring guide: cumulative (combined path requires workflow state)")
    lines.append(f"  Authoring guide sources: {len(selection.sources)}")
    if include_sources:
        for item in selection.sources:
            lines.append(f"    Selected guide: {safe_text(item.path)}")
            if details:
                lines.append(f"      {len(item.data)} bytes, sha256={hashlib.sha256(item.data).hexdigest()}")
    if details:
        lines.append(f"  Authoring guide SHA-256: {selection.sha256}")
        if snapshot.state_dir is not None:
            lines.append(f"  Effective frozen guide: {safe_text(selection.snapshot_path(snapshot.state_dir))} (materialized on run)")
    return lines


def _state_location(snapshot: DiagnosticSnapshot) -> list[str]:
    return [
        f"  State directory: {safe_text(snapshot.state_dir)}",
        f"  State file: {safe_text(snapshot.state_dir / 'state.json') if snapshot.state_dir else 'N/A'}",
        f"  State file status: {snapshot.state[1]}",
    ]


def _checkpoint_summary(snapshot: DiagnosticSnapshot) -> list[str]:
    pid, step, stage, disposition = snapshot.checkpoint
    return [
        f"  Last PR: {safe_text(pid)}",
        f"  Last step: {safe_text(step)}",
        f"  Last stage: {safe_text(stage)}",
        f"  Last disposition: {disposition}",
    ]


def _step_result(entry: dict) -> tuple[StepResult | None, bool]:
    raw = entry.get("last_step_result")
    if raw is None:
        return None, False
    try:
        if not isinstance(raw, dict):
            raise ValueError("invalid step result")
        return StepResult(**raw), False
    except (TypeError, ValueError):
        return None, True


def _entry_details(pid: str, entry: dict, config: GrindConfig, state_dir: Path | None = None) -> list[str]:
    """Render allowlisted checkpoint metadata and the bounded last review summary."""
    lines: list[str] = []
    parked = entry.get("roadmap_suspension")
    if isinstance(parked, dict) and isinstance(parked.get("prerequisites"), list):
        lines.append("  SUSPENDED pending verified merges: " + ", ".join(
            _safe_pr_identifier(k) or "INVALID" for k in parked["prerequisites"][:MAX_PR_ROWS]))
        if "parent" in parked:
            lines.append("  Suspended parent: " + (_safe_pr_identifier(parked["parent"]) or "INVALID"))
        if "prepared" in parked:
            lines.append("  Reactivation prepared; use ordinary grind run to verify the worktree.")
    if isinstance(entry.get("suspension_history"), list) and entry["suspension_history"]:
        lines.append(f"  Roadmap reactivations: {len(entry['suspension_history'])}")
    result, invalid = _step_result(entry)
    if invalid:
        lines.append("  Last recorded step result: INVALID (reconciliation required)")
    elif result is not None:
        lines.extend([
            f"  Last recorded step: {safe_text(result.stage)} (attempt {safe_text(result.attempt_id)})",
            f"  Step execution status: {safe_text(result.execution_status)}",
            f"  Functional outcome: {safe_text(result.functional_outcome)}",
            f"  Step verdict: {safe_text(result.verdict)}",
            f"  Failure category: {safe_text(result.failure_category)}",
            f"  Failure code: {safe_text(result.error_code)}",
        ])
    else:
        lines.append("  Last recorded step result: N/A (legacy or not started)")
    fixture_sets = fixture_selection.saved_sets(entry)
    if fixture_sets is None:
        lines.append("  Saved fixture selection: INVALID (reconciliation required)")
    elif any(fixture_sets):
        cli_ids, effective_ids = fixture_sets
        lines.append("  Saved CLI fixture additions: " + (", ".join(cli_ids) or "none"))
        lines.append("  Saved effective fixture requirements: " + (", ".join(effective_ids) or "none"))
    counts = entry.get("step_attempt_counts")
    if isinstance(counts, dict):
        for phase in ("plan", "code", "review", "blocker"):
            value = counts.get(phase, 0) if phase == "blocker" else counts.get(phase)
            if type(value) is int and value >= 0:
                lines.append(f"  Step attempts {phase}: {value}/{config.attempt_limits[phase]}")
    for key, label in (("fixups", "Correction cycles"), ("attempt_counter", "Attempt counter"),
                       ("pr_number", "GitHub PR number"), ("branch", "Branch"),
                       ("worktree_name", "Worktree label"), ("artifacts_name", "Artifact label"),
                       ("published_head", "Published head"), ("accepted_head", "Accepted head"),
                       ("merged_at", "Merged at (saved)"), ("merge_commit", "Merge commit (saved)")):
        if key in entry:
            lines.append(f"  {label}: {safe_text(entry[key])}")
    cycles = entry.get("fixups")
    if (type(cycles) is int and config.reassessment_after_cycles > 0
            and cycles >= config.reassessment_after_cycles and entry.get("stage") != "DONE"):
        lines.append("  Convergence reassessment: threshold reached (required at next REPLAN)")
    for key, label in (("blocked_reason", "Blocked reason"), ("stopped_reason", "Stopped reason")):
        if key in entry:
            lines.append(f"  {label}: {_error_code(entry[key])}")
    reconciliation = entry.get("base_reconciliation")
    if isinstance(reconciliation, dict):
        lines.append(f"  Base reconciliation: {safe_text(reconciliation.get('phase'))} (saved; not reverified)")
        lines.append(f"    Source attempt: {safe_text(reconciliation.get('source_attempt_id'))}")
        lines.append("    Receipt: artifacts/<worktree label>/base-reconciliations/<source attempt>.json (private)")
    history = entry.get("base_reconciliation_history")
    if isinstance(history, list) and history:
        lines.append(f"  Published base reconciliations: {len(history)} (saved; not reverified)")
    backoff = entry.get("provider_backoff")
    if isinstance(backoff, dict):
        lines.append(f"  Provider backoff status: {safe_text(backoff.get('status'))}")
        for key, label in (("source_attempt", "source attempt"), ("stage", "source stage"),
                           ("code", "reason"), ("probes", "probe count"),
                           ("started_at", "started (UTC epoch)"), ("deadline", "deadline (UTC epoch)"),
                           ("next_probe_at", "next probe (UTC epoch)")):
            lines.append(f"    {label}: {safe_text(backoff.get(key))}")
    observation = entry.get("review_observation")
    if isinstance(observation, dict) and observation.get("verdict") in ("PASS", "CHANGES_REQUIRED"):
        lines.append(f"  Independent review: {observation['verdict']} (saved; not reverified)")
        lines.append(f"  Reviewed head: {safe_text(observation.get('head'))}")
        lines.append(f"  Review decision attempt: {safe_text(observation.get('attempt_id'))}")
    lines.extend(review_response_details(state_dir, pid, entry))
    blocker_results = entry.get("blocker_results")
    if isinstance(blocker_results, list) and blocker_results:
        last = blocker_results[-1]
        if isinstance(last, dict) and last.get("verdict") in ("MITIGATION_PROPOSED", "OPERATOR_REQUIRED"):
            lines.append(f"  Blocker decisions: {len(blocker_results)}; latest={last['verdict']}")
            lines.append(f"  Blocker decision attempt: {safe_text(last.get('attempt_id'))} (saved metadata)")
            context = last.get("context")
            if isinstance(context, dict):
                lines.append(f"  Blocker source stage: {safe_text(context.get('source_stage'))}")
                lines.append(f"  Blocker source attempt: {safe_text(context.get('source_attempt_id'))}")
            lines.append("  Blocker artifacts: artifacts/<worktree label>/blockers/ (private; not reverified)")
    decisions = entry.get("maintainer_decisions")
    if isinstance(decisions, list) and decisions:
        lines.append(f"  Maintainer decisions: {len(decisions)} (private, not reverified)")
        lines.append("  Decision artifacts: artifacts/<worktree label>/maintainer-decisions/")
    resume_prompts = entry.get("resume_prompts")
    if isinstance(resume_prompts, list) and resume_prompts:
        lines.append(f"  Operator supplemental prompts: {len(resume_prompts)} (saved metadata, not reverified)")
    record = entry.get("execution")
    if isinstance(record, dict):
        status = record.get("status")
        raw_id = record.get("id")
        if raw_id is None:
            attempt_label = "UNKNOWN"
        elif (isinstance(raw_id, str)
              and re.fullmatch(re.escape(pid) + r"-[0-9]{8,}", raw_id) is not None):
            attempt_label = safe_text(raw_id)
        else:
            attempt_label = "INVALID (saved attempt)"
        raw_stage = record.get("stage")
        stage_label = (
            safe_text(raw_stage)
            if isinstance(raw_stage, str) and raw_stage in STAGES
            else ("UNKNOWN" if raw_stage is None else "INVALID (saved attempt)")
        )
        if status is None:
            status_label = "UNKNOWN"
        elif isinstance(status, str) and status in _ATTEMPT_STATUSES:
            status_label = safe_text(status)
        else:
            status_label = "INVALID (saved record)"
        recovery = record.get("recovery") or {}
        decision = recovery.get("decision", "N/A") if isinstance(recovery, dict) else "N/A"
        lines.extend([
            f"  Attempt: {attempt_label}",
            f"  Attempt step: {stage_label}",
            f"  Execution status: {status_label}",
            f"  Recovery disposition: {safe_text(decision)}",
        ])
        if isinstance(recovery, dict) and recovery.get("reason") is not None:
            lines.append(f"  Recovery reason: {_error_code(recovery['reason'])}")
        for key, label in (("started_at", "Attempt started"), ("finished_at", "Attempt finished"),
                           ("launch_state", "Launch state")):
            if key in record:
                lines.append(f"  {label}: {safe_text(record[key])}")
        prompt_input = record.get("prompt_input")
        if isinstance(prompt_input, dict) and valid_fingerprint({
            "sha256": prompt_input.get("sha256"), "size_bytes": prompt_input.get("size_bytes"),
        }) and isinstance(prompt_input.get("path"), str) and isinstance(prompt_input.get("manifest_path"), str):
            lines.extend([
                f"  Prompt size (bytes): {prompt_input['size_bytes']}",
                f"  Prompt SHA-256: {prompt_input['sha256']}",
                f"  Prompt artifact: {safe_text(prompt_input['path'])}",
                f"  Prompt manifest: {safe_text(prompt_input['manifest_path'])}",
                "  Prompt evidence: saved metadata, not reverified",
            ])
        elif prompt_input is not None:
            lines.append("  Prompt evidence: INVALID (reconciliation required)")
        else:
            lines.append("  Prompt evidence: N/A (not generated or legacy attempt)")
        observed = None
        if status == "RUNNING":
            identity = record.get("process")
            observed = process_status(identity) if identity else "NOT_RECORDED"
            lines.append(f"  Previous process: {observed}")
        if preflight_retry_candidate(entry):
            code = record.get("preflight_reason") or preflight_failure_reason(entry.get("stopped_reason"))
            if code:
                lines.append(f"  Preflight failure reason: {safe_preflight_code(code)}")
        if verification_retry_candidate(entry):
            evidence = record.get("verify_failure")
            index = incomplete_check_index(entry)
            if index is not None:
                lines.append(f"  Incomplete verification: CHECK-{index} {record['reason_code']} exit_code=N/A")
            elif isinstance(evidence, dict) and type(evidence.get("index")) is int and type(evidence.get("exit_code")) is int:
                lines.append(f"  Failed verification: CHECK-{evidence['index']} exit_code={evidence['exit_code']}")
        hint = entry_hint(pid, entry, observed=observed)
    else:
        if record is not None:
            lines.append("  Execution status: INVALID (saved record)")
        elif entry.get("stage") in ("CODE", "CODE_FIXUP", "VERIFY", "PUBLISH", "WAIT_CI", "REVIEW", "REPLAN", "BLOCKER"):
            lines.append("  Execution status: UNKNOWN (legacy checkpoint)")
        hint = entry_hint(pid, entry)
    lines.append(f"  Can resume: {hint.eligibility}")
    return lines


def _saved_authentication(snapshot: DiagnosticSnapshot, *, details: bool) -> list[str]:
    state = snapshot.state[0] or {}
    lines: list[str] = []
    suspension = state.get("authentication_suspension")
    if isinstance(suspension, dict):
        raw_pr = suspension.get("pr_id")
        pr_label = (
            "N/A" if raw_pr is None
            else _safe_pr_identifier(raw_pr) or "INVALID (saved PR identifier)"
        )
        lines.append(f"  Suspension: {safe_text(suspension.get('target'))} "
                     f"{safe_text(suspension.get('code'))} "
                     f"(PR={pr_label}, stage={safe_text(suspension.get('stage'))}; "
                     "saved evidence only)")
    if details:
        lines.append("  Authentication (saved evidence only; use grind auth check for a live probe)")
        checks = state.get("authentication_checks")
        if isinstance(checks, dict) and checks:
            for key in sorted(checks)[:MAX_PR_ROWS]:
                item = checks[key]
                try:
                    if not isinstance(item, dict):
                        raise ValueError("invalid report")
                    lines.append("    " + format_report(AuthReport(**item)))
                except (TypeError, ValueError, AttributeError):
                    lines.append("    INVALID saved authentication report")
            if len(checks) > MAX_PR_ROWS:
                lines.append("    TRUNCATED (saved authentication reports)")
        else:
            lines.append("    Last checks: N/A")
    return lines


def _saved_override(snapshot: DiagnosticSnapshot) -> list[str]:
    overrides = (snapshot.state[0] or {}).get("override_events")
    if not isinstance(overrides, list) or not overrides:
        return []
    previous = overrides[-1]
    if not isinstance(previous, dict):
        return ["  Last PR selection override: INVALID"]
    override_pr = _safe_pr_identifier(previous.get("pr_id"))
    if override_pr is None:
        return ["  Last PR selection override: INVALID (saved PR identifier)"]
    raw = previous.get("superseded_prs", [])
    if isinstance(raw, list) and all(isinstance(pid, str) for pid in raw):
        checked = [_safe_pr_identifier(pid) for pid in raw[:MAX_PR_ROWS]]
        superseded = (
            "INVALID (saved PR identifier)" if any(pid is None for pid in checked)
            else ", ".join(pid for pid in checked if pid is not None) or "none"
        )
    else:
        superseded = "INVALID (saved override metadata)"
    if isinstance(raw, list) and len(raw) > MAX_PR_ROWS:
        superseded += ", ... (truncated)"
    return [
        f"  Last PR selection override: {override_pr}",
        f"  Forced branch: {safe_text(previous.get('branch'))}",
        f"  Superseded PRs: {superseded}",
        "  Force safety: NOT_EVALUATED (requires exclusive lock and live Git/process checks)",
    ]


def _input_consistency(snapshot: DiagnosticSnapshot) -> tuple[list[str], bool]:
    state = snapshot.state[0]
    roadmap = snapshot.roadmap_input
    if state is None:
        return ["  Input consistency: N/A (no saved checkpoint)"], True
    if roadmap.config is None or roadmap.raw_sha256 is None or roadmap.definition_sha256 is None:
        return ["  Input consistency: INVALID (roadmap unavailable)"], False
    extra = set(snapshot.entries) - {pr["id"] for pr in roadmap.config["prs"]}
    if extra:
        return ["  Input consistency: INVALID (unknown saved PR identifiers)"], False
    status = roadmap_input_status(state, roadmap.raw_sha256, roadmap.definition_sha256,
                                  legacy_roadmap_definitions(roadmap.config))
    selection, _ = snapshot.selected_guide
    changed = ["guide"] if selection is None or not saved_guide_valid(state) else []
    config_status = configuration_input_status(
        state, snapshot.config.sha256, snapshot.config.definition_sha256,
        snapshot.config.legacy_prefix_sha256s,
        current_data=snapshot.config.definition_data, current_limits=snapshot.config.attempt_limits,
    )
    lines: list[str] = []
    if changed:
        lines.append("  Authoring guide fingerprint: INVALID (saved digest or current source)")
    elif selection is not None and guide_changed(state, selection):
        lines.append("  Authoring guide fingerprint: CHANGED (current valid guide applies to future attempts)")
        lines.append(f"    Saved SHA-256: {safe_text(state.get('guide_sha256'))}")
        lines.append(f"    Current SHA-256: {selection.sha256}")
    if config_status in {"DEFINITION_CHANGED", "INVALID", "LEGACY_CHANGED"}:
        lines.append("  Configuration fingerprint: CHANGED (current validated settings apply to future attempts)")
    elif config_status == "BUDGET_INCREASE":
        lines.append("  Configuration fingerprint: compatible max_attempts increase (apply on run)")
    elif config_status == "COMPATIBLE_UPDATE":
        lines.append("  Configuration fingerprint: definition MATCH; merge policy/format changed (record on run)")
    elif config_status == "LEGACY_MATCH":
        lines.append("  Configuration fingerprint: legacy exact match (record current settings on run)")
    if status in {"LEGACY_CHANGED", "DEFINITION_CHANGED", "INVALID"}:
        changed.insert(0, "roadmap")
        if status == "LEGACY_CHANGED":
            lines.append("  Roadmap fingerprint: legacy checkpoint needs exact original bytes before migration")
        elif status == "INVALID":
            lines.append("  Roadmap fingerprint: INVALID")
    elif status == "COMPATIBLE_UPDATE":
        lines.append("  Roadmap fingerprint: definition MATCH; status/format changed or merge policy changed (reconcile on run)")
    elif status == "LEGACY_MATCH":
        lines.append("  Roadmap fingerprint: legacy exact match (migrate on run)")
    if changed:
        return [*lines, "  Input consistency: CHANGED (" + ", ".join(changed) + ")"], False
    return [*lines, "  Input consistency: MATCH"], True


def _roadmap_summary(snapshot: DiagnosticSnapshot, *, details: bool, overview: bool = False) -> list[str]:
    roadmap = snapshot.roadmap_input
    lines = [f"  Roadmap: {_path_label(snapshot.roadmap)}"]
    if roadmap.config is None:
        lines.append(f"  Roadmap parsing: {roadmap.status}")
        reason = ("roadmap not configured" if snapshot.roadmap is None else
                  "roadmap missing" if roadmap.status == "MISSING" else "invalid roadmap")
        return [*lines, f"  Next PR: N/A ({reason})"]
    config = roadmap.config
    prs = config["prs"]
    entries = snapshot.entries
    lines.extend([f"  Roadmap revision: {safe_text(config['revision'])}",
                  f"  Roadmap PRs: {len(prs)}"])
    if not overview:
        lines.extend([f"  Base branch: {safe_text(config['base_branch'])}",
                      f"  Roadmap merge mode: {config['merge_mode']}",
                      f"  Effective merge mode: {snapshot.merge_policy.describe()}",
                      f"  Command timeout: {config['command_timeout_seconds']}s"])
        if details:
            lines.append("  Required GitHub checks: " + ", ".join(safe_text(check) for check in config["required_checks"]))
            lines.extend([f"  Roadmap SHA-256: {roadmap.raw_sha256}",
                          f"  Roadmap definition SHA-256: {roadmap.definition_sha256}"])
    if snapshot.state[1].startswith("INVALID"):
        return [*lines, "  Progress: N/A (invalid saved state)",
                "  Next PR: N/A (invalid saved state)"]
    statuses = Counter(_effective_status(pr, entries.get(pr["id"], {})) for pr in prs)
    merged = statuses["MERGED (saved evidence; not rechecked)"]
    lines.append(f"  Completed PRs: {merged}/{len(prs)} (saved merge evidence; not rechecked)")
    if not overview:
        lines.append("  Effective status counts: " + "; ".join(
            f"{status}={count}" for status, count in sorted(statuses.items())
        ))
    if details and not overview:
        lines.append("  PR status (roadmap | saved execution stage | offline effective status)")
        for pr in prs[:MAX_PR_ROWS]:
            entry = entries.get(pr["id"], {})
            declared = pr.get("status", "UNSPECIFIED")
            stage = entry.get("stage", "N/A")
            lines.append(f"    {pr['id']} | {declared} | {safe_text(stage)} | {_effective_status(pr, entry)}")
            lines.append(f"      Title: {safe_text(pr['title'])}")
            lines.append("      Dependencies: " + (", ".join(pr["depends_on"]) or "none"))
            if entry.get("merged_at") and entry.get("merge_commit"):
                lines.append(f"      Merge evidence: {safe_text(entry['merged_at'])} "
                             f"commit={safe_text(entry['merge_commit'])} (saved; not rechecked)")
            elif is_completed(stage) or declared == "DONE":
                lines.append("      Merge evidence: UNVERIFIED")
            hold_reason = roadmap_hold_reason(pr, entry)
            if hold_reason:
                lines.append(f"      Selection: {safe_text(hold_reason)}")
        if len(prs) > MAX_PR_ROWS:
            lines.append(f"    TRUNCATED (first {MAX_PR_ROWS} PR rows)")
    consistency, compatible = _input_consistency(snapshot)
    lines.extend(consistency)
    invalid_step = any(_step_result(entry)[1] for entry in entries.values())
    if invalid_step:
        lines.extend(["  Last recorded step result: INVALID (reconciliation required)",
                      "  Next PR: N/A (invalid saved step result)"])
    elif not compatible:
        lines.append("  Next PR: N/A (state reconciliation required)")
    elif snapshot.selected_guide[0] is None:
        lines.append("  Next PR: N/A (invalid authoring guide)")
    elif snapshot.repo is None:
        lines.append("  Next PR: N/A (not a Git checkout)")
    else:
        lines.append(f"  Next PR: {_offline_next(prs, entries)}")
    return lines


def _proposed_append(snapshot: DiagnosticSnapshot) -> bool:
    """Use the runner's local proof without inspecting Git or contacting GitHub."""
    from . import roadmap_amendment, roadmap_suspension

    state, _ = snapshot.state
    roadmap = snapshot.roadmap_input
    if (snapshot.state_dir is None or state is None or roadmap.config is None or roadmap.raw_sha256 is None
            or any(roadmap_suspension.KEY in e or roadmap_suspension.RETURN in e for e in snapshot.entries.values())):
        return False
    try:
        change = roadmap_amendment.prepare_between_cycles(
            snapshot.state_dir, state, roadmap.config, roadmap.raw_sha256,
        )
    except (OSError, ValueError, StopWorkflow, RecursionError):
        return False
    return isinstance(change, roadmap_amendment.RoadmapAppend)


def _recovery_summary(snapshot: DiagnosticSnapshot, *, full: bool) -> list[str]:
    state, status = snapshot.state
    if status.startswith("INVALID"):
        hint = manual("INVALID_STATE", "Saved state is invalid; inspect it without overwriting it.")
    elif status.startswith("N/A"):
        hint = manual("INPUTS_UNAVAILABLE", "Run from the target checkout with its configured roadmap.")
    elif full and (snapshot.repo is None or snapshot.roadmap_input.config is None
                   or snapshot.selected_guide[0] is None):
        hint = manual("INPUTS_UNAVAILABLE", "Correct the checkout, roadmap or authoring guide before executing.")
    elif full and not _input_consistency(snapshot)[1]:
        consistency, _ = _input_consistency(snapshot)
        roadmap = snapshot.roadmap_input
        if (state is not None and roadmap.config is not None and roadmap.raw_sha256 is not None
                and roadmap.definition_sha256 is not None
                and "  Input consistency: CHANGED (roadmap)" in consistency
                and roadmap_input_status(state, roadmap.raw_sha256, roadmap.definition_sha256,
                                         legacy_roadmap_definitions(roadmap.config))
                    in {"DEFINITION_CHANGED", "LEGACY_CHANGED"}):
            candidate = workflow_hint(state, roadmap.config["prs"], attempt_limits=snapshot.config.attempt_limits)
            from .roadmap_suspension import requested
            targets = requested(roadmap.config, state)
            if len(targets) == 1 and targets[0] in state["prs"]:
                hint = RecoveryHint("run", "ROADMAP_SUSPENSION_PROPOSED",
                                    "Use ordinary run to validate the reviewed prerequisite insertion.", targets[0],
                                    eligibility="PENDING (live checks required)")
            elif not targets and _proposed_append(snapshot):
                hint = RecoveryHint("run", "ROADMAP_APPEND_PROPOSED",
                                    "Use ordinary run to verify prior merges and the appended PRs on the base branch.",
                                    eligibility="PENDING (live checks required)")
            else:
                hint = (roadmap_amendment_hint(candidate) if candidate.action == "plan"
                        else manual("INPUTS_CHANGED", "Restore the pinned inputs or reconcile their changes before executing."))
        else:
            hint = manual("INPUTS_CHANGED", "Restore the pinned inputs or reconcile their changes before executing.")
    else:
        parsed_roadmap = snapshot.roadmap_input.config if full else None
        hint = workflow_hint(state, parsed_roadmap["prs"] if parsed_roadmap is not None else None,
                             attempt_limits=snapshot.config.attempt_limits)
    lines = hint.lines(snapshot.recovery_options)
    if not full:
        lines.append("  Saved-state indication only; use plain grind explain to compare current inputs.")
    return lines


def _overview(snapshot: DiagnosticSnapshot, *, details: bool) -> list[str]:
    lines = ["Codegrinder — Workflow overview"]
    lines.extend(_configuration_summary(snapshot, details=details, overview=True))
    lines.extend(_guide_summary(snapshot, details=details, include_sources=False))
    lines.append(f"  Prompt lookup: {snapshot.config.prompt_lookup}")
    errors = [(item.state, item.error) for item in snapshot.prompt_selections if item.error is not None]
    if errors:
        lines.append("  Prompt resolution: BLOCKED (see prompts category)")
        lines.extend(f"    {stage}: {safe_text(error)}" for stage, error in errors)
    else:
        lines.append("  Prompt resolution: selected headers valid (bodies not rendered)")
    lines.extend(_state_location(snapshot))
    lines.extend(_checkpoint_summary(snapshot))
    lines.extend(_invalid_saved_pr_identifier_lines(snapshot.entries))
    lines.extend(_saved_authentication(snapshot, details=False))
    if details:
        lines.extend(_saved_override(snapshot))
        pid = snapshot.checkpoint[0]
        if _safe_pr_identifier(pid) is not None and pid in snapshot.entries:
            lines.extend(_entry_details(pid, snapshot.entries[pid], snapshot.config, snapshot.state_dir))
    lines.extend(_roadmap_summary(snapshot, details=False, overview=True))
    return lines


def _config_category(snapshot: DiagnosticSnapshot, *, details: bool) -> list[str]:
    return ["Configuration diagnostics (config)", *_configuration_summary(snapshot, details=details)]


def _roadmap_category(snapshot: DiagnosticSnapshot, *, details: bool) -> list[str]:
    return ["Roadmap diagnostics (roadmap)", *_checkpoint_summary(snapshot),
            *_roadmap_summary(snapshot, details=details)]


def _prompts_category(snapshot: DiagnosticSnapshot, *, details: bool) -> list[str]:
    roots = snapshot.roots
    lines = [
        "Prompt diagnostics (prompts)",
        f"  Lookup mode: {snapshot.config.prompt_lookup}",
        f"  1. Project/configured: {safe_text(roots[0])}",
        f"  2. Workflow state: {safe_text(roots[1]) if snapshot.state_dir is not None else 'N/A (no repository or roadmap)'}",
        f"  3. Package fallback: {safe_text(roots[-1])}",
        "  Layout: <root>/<step>/[<state>/]*.prompt.txt; authoring guide at root",
    ]
    lines.extend(_guide_summary(snapshot, details=details, include_sources=True))
    if details:
        lines.extend(describe_prompt_inventory(roots))
    lines.extend(describe_prompt_selections(snapshot.prompt_selections, details=details, fingerprints=details))
    return lines


def _state_category(snapshot: DiagnosticSnapshot, *, details: bool) -> list[str]:
    lines = ["State diagnostics (state)", *_state_location(snapshot),
             *_checkpoint_summary(snapshot),
             *_invalid_saved_pr_identifier_lines(snapshot.entries),
             *_saved_authentication(snapshot, details=details)]
    if details:
        lines.extend(_saved_override(snapshot))
        state = snapshot.state[0]
        if state is not None:
            lines.append("  Saved input fingerprints (not compared to current sources)")
            for key in ("roadmap_sha256", "roadmap_definition_sha256", "guide_sha256",
                        "configuration_sha256", "configuration_definition_sha256"):
                lines.append(f"    {key}: {safe_text(state.get(key))}")
            revisions = state.get("configuration_revisions")
            if isinstance(revisions, list) and revisions:
                lines.append(f"  Recorded configuration revisions: {len(revisions)} (latest index {len(revisions) - 1})")
            appends = state.get("roadmap_append_history")
            if isinstance(appends, list) and appends:
                lines.append(f"  Recorded roadmap appends: {len(appends)}")
            guide_history = state.get("guide_input_history", [])
            if isinstance(guide_history, list):
                lines.append(f"  Recorded authoring guide changes: {len(guide_history)}")
                if guide_history and isinstance(guide_history[-1], dict):
                    change = guide_history[-1]
                    for label, key in (("Previous", "from"), ("Current", "to")):
                        revision = change.get(key)
                        if isinstance(revision, dict):
                            lines.append(f"    {label} guide SHA-256: {safe_text(revision.get('sha256'))}")
                            sources = revision.get("sources")
                            if isinstance(sources, list):
                                for source in sources:
                                    if isinstance(source, dict):
                                        lines.append(f"      {safe_text(source.get('path'))}")
            policy = state.get("merge_policy")
            if isinstance(policy, dict):
                lines.append(f"  Last applied merge mode (saved): {safe_text(policy.get('mode'))} "
                             f"(source: {safe_text(policy.get('source'))})")
            lines.append("  Saved PR checkpoints")
            valid_pids = [
                pid for pid in sorted(snapshot.entries)
                if _safe_pr_identifier(pid) is not None
            ]
            for pid in valid_pids[:MAX_PR_ROWS]:
                entry = snapshot.entries[pid]
                lines.append(f"    {safe_text(pid)}: stage={safe_text(entry.get('stage'))}")
                lines.extend("    " + line for line in _entry_details(pid, entry, snapshot.config, snapshot.state_dir))
            if len(valid_pids) > MAX_PR_ROWS:
                lines.append(f"    TRUNCATED (first {MAX_PR_ROWS} saved PR rows)")
    lines.extend(describe_state_inventory(snapshot.state_dir, details=details))
    return lines


def _fixture_names(names: Sequence[str]) -> str:
    return ", ".join(names) if names else "none"


def _saved_selection_summary(view: FixtureDiagnosticView) -> str:
    statuses = [pr.saved_selection_status for pr in view.prs]
    if view.saved_state_status.startswith("INVALID"):
        return "INVALID (saved workflow state)"
    if view.invalid_pr_identifiers:
        return "INVALID (invalid saved PR identifier)"
    if any(status.startswith("INVALID") for status in statuses):
        return "INVALID (malformed or unavailable saved selection)"
    if view.pr_rows_truncated:
        return (
            f"TRUNCATED (first {MAX_PR_ROWS} PR rows; "
            "omitted PR evidence not summarized)"
        )
    if not statuses or all(status.startswith("N/A (no saved") for status in statuses):
        if view.malformed_saved_attempt:
            return "UNCERTAIN (recorded operation has invalid saved attempt evidence)"
        if view.missing_association:
            return "UNCERTAIN (recorded operation lacks saved attempt evidence)"
        return "N/A (no saved fixture selections)"
    return f"PRESENT ({len(statuses)} PR row(s))"


def _fixtures_category(snapshot: DiagnosticSnapshot, *, details: bool) -> list[str]:
    view = snapshot.fixture_view
    lines = [
        "Fixture diagnostics (fixtures)",
        "  Fixture guidance: advisory only; explain never changes workflow or standalone state.",
        f"  Definitions: {len(view.definitions)} validated declaration(s)",
        f"  Current roadmap fixture requirements: {view.current_roadmap_status}",
        f"  Workflow fixture journal: {view.journal_status}",
        f"  Workflow operations: {len(view.operations)} recorded; "
        f"instances: {len(view.instances)} recorded; anomalies: {view.issues}; "
        f"truncation: {'TRUNCATED' if view.truncated else 'none'}",
        f"  Saved PR fixture selections: {_saved_selection_summary(view)}",
        "  Live fixture observation: NOT_PERFORMED (offline diagnostic; saved phases are historical records)",
    ]
    if view.invalid_pr_identifiers:
        lines.append(
            f"  Invalid saved PR identifiers: {view.invalid_pr_identifiers} "
            "(redacted; reconciliation required)"
        )
    if view.issues:
        lines.append(
            f"  Anomalies: {view.issues} invalid fixture record(s) (FIXTURE_RECORD_INVALID)"
        )
    if view.requires_reconciliation:
        lines.append(
            "  WARNING: manual reconciliation required for fixture evidence; preserve the private "
            "fixture journal and reconcile through the documented workflow/provider contract. "
            "This warning does not authorize run, resume, cleanup or stop."
        )
    if any(operation.phase == "READY" for operation in view.operations):
        lines.append(
            "  Saved READY phase is recorded evidence only; no live provider observation or admission "
            "is implied."
        )
    if any(operation.error_code for operation in view.operations):
        lines.append(
            "  Saved fixture failures retain their recorded phase and error code only; follow the "
            "existing advisory workflow Recovery guidance for workflow continuation and do not infer "
            "missing live evidence."
        )
    lines.append(
        "  Standalone fixture evidence: separate repo-wide journal, not inspected by this workflow "
        "diagnostic; saved standalone records cannot prove workflow ownership."
    )
    if details:
        lines.append("  Fixture definitions (current validated declarations)")
        if not view.definitions:
            lines.append("    N/A (no fixture declarations)")
        for item in view.definitions:
            lines.append(
                f"    {safe_text(item.fixture_id)} | provider={safe_text(item.provider)} "
                f"timeout={item.startup_timeout_seconds}s readiness={safe_text(item.readiness_type)} "
                f"isolation={safe_text(item.isolation_mode)} "
                f"exports={len(item.export_names)} names=[{_fixture_names(item.export_names)}] "
                f"environment={len(item.environment_names)} names=[{_fixture_names(item.environment_names)}]"
            )
        lines.append("  Current and saved PR fixture evidence (distinct facts)")
        if not view.prs:
            if view.saved_state_status.startswith("INVALID"):
                lines.append("    INVALID (saved workflow state; PR rows unavailable)")
            else:
                lines.append("    N/A (no roadmap or saved PR rows)")
        for pr in view.prs:
            lines.append(f"    {safe_text(pr.pr_id)}")
            if pr.current_requirement is not None:
                requirement = ", ".join(pr.current_requirement) or "none"
                lines.append(f"      Current roadmap requirement: {requirement}")
            else:
                lines.append(f"      Current roadmap requirement: {pr.current_status}")
            if pr.saved_selection_status == "VALID":
                lines.append(
                    "      Saved PR-cycle selection: "
                    f"additions=[{', '.join(pr.saved_cli_additions) or 'none'}] "
                    f"effective=[{', '.join(pr.saved_effective) or 'none'}]"
                )
            else:
                lines.append(f"      Saved PR-cycle selection: {pr.saved_selection_status}")
            if pr.attempt_status == "VALID":
                lines.append(
                    "      Attempt recorded fixture IDs: "
                    f"[{', '.join(pr.attempt_fixture_ids) or 'none'}]"
                )
            else:
                lines.append(f"      Attempt recorded fixture IDs: {pr.attempt_status}")
            operation_line = f"      Recorded fixture operation: {pr.operation_status}"
            if pr.operation_phase is not None:
                operation_line += f" (recorded phase={pr.operation_phase}"
                if pr.operation_error_code is not None:
                    operation_line += f", error_code={pr.operation_error_code}"
                operation_line += ")"
            lines.append(operation_line)
        if view.pr_rows_truncated:
            lines.append(f"    TRUNCATED (first {MAX_PR_ROWS} PR rows)")
        lines.append("  Recorded workflow fixture operations (saved evidence; not live)")
        if not view.operations:
            lines.append("    No workflow fixture operation records.")
        for operation in view.operations:
            lines.append(f"    Operation {safe_text(operation.operation_id)}")
            lines.append(
                f"      PR: {safe_text(operation.pr_id)} | Stage: {safe_text(operation.stage)} | "
                f"Schema: {safe_text(operation.schema)}"
            )
            ownerships = ", ".join(operation.ownerships) if operation.ownerships else "N/A"
            lines.append(f"      Ownership: {ownerships}")
            lines.append(f"      Saved phase: {operation.phase} (recorded; not live)")
            lines.append(f"      Error code: {operation.error_code or 'N/A'}")
            launched = (
                "N/A" if operation.workload_launched is None
                else str(operation.workload_launched).lower()
            )
            lines.append(f"      Workload launched: {launched}")
            if operation.cleanup_cleaned is not None or operation.cleanup_retained is not None:
                lines.append(
                    f"      Cleanup disposition: cleaned={operation.cleanup_cleaned} "
                    f"retained={operation.cleanup_retained}"
                )
            else:
                lines.append("      Cleanup disposition: N/A (not recorded)")
            if operation.schema == "codegrinder.fixture.lifecycle/1":
                lines.append(
                    f"      Provenance: provenance_sha256={safe_text(operation.provenance_sha256)}"
                )
                lines.append("      Topology: N/A (v1)")
            elif operation.schema == "codegrinder.fixture.lifecycle/2":
                if operation.provenance_sha256 is None:
                    lines.append("      Provenance: UNAVAILABLE (record uncertain)")
                else:
                    lines.append(
                        f"      Provenance: commit={safe_text(operation.source_commit)} "
                        f"provenance_sha256={safe_text(operation.provenance_sha256)}"
                    )
                if operation.topology_recorded:
                    lines.append("      Topology: recorded (validated per-instance digests below)")
                else:
                    lines.append("      Topology: N/A (no owned topology recorded)")
            else:
                lines.append("      Provenance: N/A (record uncertain)")
                lines.append("      Topology: N/A")
            if operation.uncertain:
                lines.append("      Recorded issues: 1 (FIXTURE_RECORD_INVALID)")
            for instance in operation.instances:
                cleanup = instance.cleanup_disposition or "N/A"
                lines.append(
                    f"      Instance fixture={safe_text(instance.fixture_id)} "
                    f"provider={safe_text(instance.provider)} instance={safe_text(instance.instance_id)} "
                    f"ownership={safe_text(instance.ownership)} phase={instance.phase} "
                    f"cleanup={cleanup} error_code={instance.error_code or 'N/A'}"
                )
                if instance.schema == "codegrinder.fixture.lifecycle/1":
                    lines.append(
                        "        Provenance: "
                        f"provenance_sha256={safe_text(instance.provenance_sha256)} "
                        "topology=N/A (v1) source_path=[redacted]"
                    )
                elif instance.schema == "codegrinder.fixture.lifecycle/2":
                    if instance.provider == "podman-compose":
                        lines.append(
                            "        Provenance: "
                            f"commit={safe_text(instance.source_commit)} "
                            f"source_content_sha256={safe_text(instance.source_content_sha256)} "
                            f"blob_oid={safe_text(instance.blob_oid)} "
                            f"spec_sha256={safe_text(instance.spec_sha256)} "
                            f"topology_digest={safe_text(instance.topology_digest)} "
                            f"binding_digest={safe_text(instance.binding_digest)} "
                            "source_path=[redacted]"
                        )
                    else:
                        namespace = "[redacted]" if instance.namespace_recorded else "N/A"
                        lines.append(
                            "        Provenance: "
                            f"isolation={safe_text(instance.isolation_mode)} "
                            f"namespace={namespace} spec_sha256={safe_text(instance.spec_sha256)} "
                            "topology=N/A (borrowed external)"
                        )
                elif instance.schema is not None:
                    lines.append("        Provenance: N/A (record uncertain)")
    return lines


def _coding_host_check_category(snapshot: DiagnosticSnapshot, *, details: bool) -> list[str]:
    from . import host_check_deps, host_check_proposal, managed_guest, probe_authorization as auth

    config = snapshot.roadmap_input.config
    targets = host_check_proposal.pending(config["prs"], snapshot.entries) if config else None
    # Explicit diagnostics also serve operators preparing a host before opting in.
    advise_setup = targets is None or bool(targets)
    lines = host_check_deps.readiness(details=details, advise_setup=advise_setup)
    if details:
        lines.append("  Additional guest sources  " + (", ".join(snapshot.config.coding_host_additional_sources) or "none"))
    if targets is not None:
        lines.append(f"  Outstanding PRs with eligible checks: {len(targets)}")
        if not targets:
            lines.append("  No coding host checks selected. No setup required.")
        if details:
            for pr in targets[:MAX_PR_ROWS]:
                indices = ", ".join(f"CHECK-{i}" for i, _, _ in host_check_proposal.eligible(pr))
                lines.append(f"    {pr['id']}  {indices}")
    if snapshot.repo is None:
        lines.append("  Repository authorization  N/A (outside a checkout)")
        return lines
    try:
        profile_state = auth.profile_status(snapshot.repo)
        lines.append("  QEMU resource profile  " + profile_state)
        if details:
            from .host_check_launch import profile
            lines.append("    Required " + " ".join(f"{k}={v}" for k, v in profile().items()))
            lines.append(f"    {auth.profile_path(snapshot.repo)}")
        if profile_state != "READY" and (not config or targets):
            lines.append("  WARNING Refresh the QEMU profile with " + auth.SETUP + ".")
        try:
            host_check_deps.vm.check_limits(provisioning=False)
        except host_check_deps.vm.CheckRefused as exc:
            lines.append(f"  WARNING {exc}")
        status = auth.status(snapshot.repo)
        lines.append("  Repository authorization  " + status)
        if details:
            lines.append(f"    {auth.location(snapshot.repo)}")
        if advise_setup and status != "AUTHORIZED":
            lines.append("  WARNING Authorize this checkout with " + auth.SETUP + ".")
        managed_guest.check_resources(snapshot.repo)
        lines.append("  Guest cache and memory  READY for runtime")
    except (OSError, ValueError, RuntimeError) as exc:
        if advise_setup:
            lines.append(f"  WARNING {exc}. Inspect local state and cache permissions, then run {auth.SETUP}.")
        else:
            lines.append(f"  Optional guest readiness unavailable ({exc}).")
    return lines


_RENDERERS = {
    "config": _config_category,
    "roadmap": _roadmap_category,
    "prompts": _prompts_category,
    "state": _state_category,
    "fixtures": _fixtures_category,
    "coding-host-checks": _coding_host_check_category,
}


def explain(
    config: GrindConfig, *, repo: Path | None, state_dir: Path | None,
    roadmap: Path | None = None, guide: Path | None = None,
    categories: Sequence[str] | None = None, all_categories: bool = False,
    details: bool = False, cli_merge_mode: str | None = None,
    recovery_options: tuple[str, ...] = (),
) -> str:
    """Compose only the selected read-only diagnostic views, using lazy shared inputs."""
    if all_categories and categories:
        raise ValueError("EXPLAIN_SELECTION_CONFLICT: --all and --category are mutually exclusive")
    selected = tuple(CATEGORY_DESCRIPTIONS) if all_categories else tuple(dict.fromkeys(categories or ()))
    selected = tuple(dict.fromkeys("coding-host-checks" if c == "coding-host-check" else c for c in selected))
    if any(category not in CATEGORY_DESCRIPTIONS for category in selected):
        raise ValueError("EXPLAIN_CATEGORY_INVALID: expected " + ", ".join(CATEGORY_DESCRIPTIONS))
    snapshot = DiagnosticSnapshot(
        config, repo, state_dir, config.roadmap_path if roadmap is None else roadmap,
        config.guide_path if guide is None else guide, trace_prompts=details and "prompts" in selected,
        cli_merge_mode=cli_merge_mode, recovery_options=recovery_options,
    )
    sections: list[list[str]] = []
    shown_recovery = False
    if not selected or all_categories:
        overview = _overview(snapshot, details=details)
        overview[1:1] = _recovery_summary(snapshot, full=True)
        if not all_categories and snapshot.roadmap_input.config:
            from . import host_check_proposal, probe_authorization as auth
            if host_check_proposal.pending(snapshot.roadmap_input.config["prs"], snapshot.entries):
                checks = _coding_host_check_category(snapshot, details=details)
                if any("WARNING" in line for line in checks):
                    overview.append(f"  WARNING {auth.WARNING} Run {auth.SETUP}. "
                                    "Inspect with grind explain -c coding-host-checks -d.")
        sections.append(overview)
        shown_recovery = True
    for category in selected:
        section = _RENDERERS[category](snapshot, details=details)
        if category in ("state", "roadmap", "fixtures") and not shown_recovery:
            section[1:1] = _recovery_summary(
                snapshot, full="roadmap" in selected or "fixtures" in selected
            )
            shown_recovery = True
        sections.append(section)
    sections.append(["Note: read-only local diagnostics; no agent execution or GitHub merge verification was performed."])
    # Saved paths, labels and error strings may contain terminal control
    # characters. Escape them at the final output boundary as well.
    return "\n\n".join("\n".join("".join(c if c.isprintable() else ascii(c)[1:-1] for c in line)
                               for line in section) for section in sections) + "\n"
