"""Read-only configuration, environment and durable roadmap diagnostics.

Never instantiates agent adapters, invokes GitHub, starts workflow workers,
creates directories, or alters the persisted orchestration state.
"""
from __future__ import annotations

import hashlib
import json
import platform
import shutil
from pathlib import Path

from .config import GrindConfig
from .authentication import AuthReport, format_report
from .engine import StopWorkflow, validate_roadmap
from .roadmap import RoadmapFormatError, parse_roadmap, roadmap_definition_sha256, roadmap_input_status
from .selection import PRSelectionError, SequentialPRSelector, is_completed, roadmap_hold_reason
from .recovery import process_status
from .step_results import StepResult
from .prompt_artifacts import valid_fingerprint
from .prompt_templates import describe_prompt_structure, prompt_search_roots
from .authoring_guides import AuthoringGuideError, GuideSelection, resolve_authoring_guide

MAX_STATE_BYTES = 16 * 1024 * 1024


def _path_label(path: Path | None) -> str:
    if path is None:
        return "N/A"
    try:
        exists = path.is_file()
    except OSError:
        return f"{path} (UNREADABLE)"
    return f"{path} ({'present' if exists else 'MISSING'})"


def _file_sha256(path: Path | None) -> str | None:
    if path is None or not path.is_file():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _read_state(directory: Path | None) -> tuple[dict | None, str]:
    if directory is None:
        return None, "N/A (no repository or roadmap)"
    filename = directory / "state.json"
    try:
        if not filename.exists():
            return None, "NOT_STARTED"
        size = filename.stat().st_size
        if size > MAX_STATE_BYTES:
            return None, "INVALID (state exceeds size limit)"
        if size == 0:
            return None, "INVALID (empty state)"
        state = json.loads(filename.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return None, "INVALID (state unreadable)"
    if not isinstance(state, dict) or not isinstance(state.get("prs"), dict):
        return None, "INVALID (state structure)"
    if any(not isinstance(k, str) or not isinstance(v, dict)
           for k, v in state["prs"].items()):
        return None, "INVALID (PR entries)"
    return state, "PRESENT"


def _last_checkpoint(prs: list[dict], entries: dict) -> tuple[str, str, str, str]:
    order = {pr["id"]: n for n, pr in enumerate(prs)}
    known = [(pid, entry) for pid, entry in entries.items()
             if pid in order and isinstance(entry, dict)]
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
        outcome = "BLOCKED / ATTEMPT_BUDGET_EXHAUSTED"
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
    elif stage == "WAIT_MERGE":
        outcome = "INCOMPLETE (awaiting confirmed merge)"
    else:
        outcome = "INCOMPLETE (checkpoint only; step may have been interrupted)"
    return pid, previous_step, stage, outcome


def _effective_status(pr: dict, entry: dict) -> str:
    stage = entry.get("stage")
    if stage is not None and not isinstance(stage, str):
        return "RECONCILIATION_REQUIRED"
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
    if stage in {"CODE", "CODE_FIXUP", "VERIFY", "PUBLISH", "REVIEW", "REPLAN", "WAIT_MERGE"}:
        return "IN_PROGRESS"
    if stage == "PLAN" and entry.get("execution"):
        return "IN_PROGRESS"
    return "PENDING" if stage in (None, "PLAN") else "RECONCILIATION_REQUIRED"


def _offline_next(prs: list[dict], entries: dict) -> str:
    for pr in prs:
        pid = pr["id"]
        entry = entries.get(pid, {})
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
    if isinstance(record, dict) and record.get("status") == "RUNNING":
        decision = record.get("recovery") or {}
        if isinstance(decision, dict) and decision.get("decision") == "MANUAL_REQUIRED":
            return f"{pid} (RECOVERY_BLOCKED; manual intervention required)"
        return f"{pid} (RECOVERY_PENDING; run must reconcile attempt)"
    if record is None and entries.get(pid, {}).get("stage") in {
        "CODE", "CODE_FIXUP", "VERIFY", "PUBLISH", "REVIEW", "REPLAN",
    }:
        return f"{pid} (LEGACY_CHECKPOINT_UNSAFE; manual reconciliation required)"
    if entries.get(pid, {}).get("stage") == "BLOCKED":
        return f"{pid} (BLOCKED; attempt budget exhausted)"
    if entries.get(pid, {}).get("stage") == "STOPPED":
        return f"{pid} (STOPPED; manual reconciliation required)"
    return f"{pid} (offline candidate; GitHub not queried)"


def explain(
    config: GrindConfig, *, repo: Path | None, state_dir: Path | None,
    roadmap: Path | None = None, guide: Path | None = None,
) -> str:
    """Explain configuration and saved progress without changing the environment."""
    roadmap = config.roadmap_path if roadmap is None else roadmap
    guide = config.guide_path if guide is None else guide
    roots = prompt_search_roots(config.prompt_directory, state_dir)
    guide_selection: GuideSelection | None = None
    guide_error: str | None = None
    try:
        guide_selection = resolve_authoring_guide(guide, roots=roots, lookup=config.prompt_lookup)
    except AuthoringGuideError as exc:
        guide_error = str(exc)
    lines = [
        "Codegrinder environment",
        f"  Python: {platform.python_version()}",
        f"  Repository: {repo if repo else 'N/A (not a Git checkout)'}",
        f"  Configuration: {config.source or 'N/A (built-in defaults)'}",
        "",
        "Configured steps",
    ]
    for phase, settings in (("plan", config.plan), ("code", config.code), ("review", config.review)):
        provider = f" provider={settings['provider']}" if "provider" in settings else ""
        effort = settings["reasoning_effort"]
        lines.append(
            f"  {phase}: adapter={settings['adapter']}{provider} "
            f"model={settings['model']} reasoning_effort={effort} "
            f"max_attempts={config.attempt_limits[phase]}"
        )
        route = config.attempt_routes.get(phase)
        if isinstance(route, dict):
            for rule in route.get("overrides", []):
                identity = rule["identity"]
                via = f" provider={identity['provider']}" if "provider" in identity else ""
                lines.append(
                    f"    from_attempt={rule['from_attempt']} (one-based): "
                    f"adapter={identity['adapter']}{via} model={identity['model']} "
                    f"reasoning_effort={identity['reasoning_effort']}"
                )
    lines.extend([
        "",
        "Plan inputs",
        f"  Roadmap: {_path_label(roadmap)}",
    ])
    if guide_selection is None:
        lines.append(f"  Authoring guide: INVALID ({guide_error!r})")
    else:
        lines.append(f"  Authoring guide lookup: {guide_selection.mode}" +
                     (" (explicit; exclusive)" if guide_selection.explicit else " (automatic)"))
        for item in guide_selection.sources:
            lines.append(f"    Selected guide: {item.path}")
        if len(guide_selection.sources) == 1:
            lines.append(f"  Authoring guide: {_path_label(guide_selection.sources[0].path)}")
        elif state_dir is not None:
            lines.append(f"  Authoring guide: {guide_selection.effective_path(state_dir)} (combined; materialized on run)")
        else:
            lines.append("  Authoring guide: cumulative (combined path requires workflow state)")
        lines.append(f"  Authoring guide SHA-256: {guide_selection.sha256}")
    lines.extend([
        "",
        "Supplemental prompt search (selected headers inspected; bodies not rendered)",
        f"  Lookup mode: {config.prompt_lookup}",
    ])
    lines.extend([
        f"  1. Project/configured: {roots[0]}",
        f"  2. Workflow state: {roots[1] if state_dir is not None else 'N/A (no repository or roadmap)'}",
        f"  3. Package fallback: {roots[-1]}",
    ])
    lines.extend(describe_prompt_structure(roots, config.prompt_lookup))
    lines.extend([
        "",
        "Installed CLIs (presence only; authentication and models not tested)",
    ])
    for executable in ("git", "gh", "codex", "pi"):
        lines.append(f"  {executable}: {shutil.which(executable) or 'N/A'}")
    log_dir = (
        config.logging.directory if config.logging.directory else
        state_dir / "logs" if state_dir else None
    )
    lines.extend([
        "",
        "Logging",
        f"  stdout={str(config.logging.stdout).lower()} files={str(config.logging.files).lower()} "
        f"level={config.logging.level}",
        f"  Directory: {log_dir or 'N/A'}",
        "",
        "Workflow status (saved checkpoints; read-only)",
        f"  State directory: {state_dir or 'N/A'}",
        f"  State file: {state_dir / 'state.json' if state_dir else 'N/A'}",
    ])
    state, state_status = _read_state(state_dir)
    lines.append(f"  State file status: {state_status}")
    lines.extend([
        "", "Authentication (saved evidence only; use grind auth check for a live probe)",
        f"  Interval: {config.authentication.check_interval_seconds}s",
        f"  Timeout: {config.authentication.check_timeout_seconds}s",
    ])
    if state is not None:
        checks = state.get("authentication_checks", {})
        if isinstance(checks, dict):
            for item in checks.values():
                if not isinstance(item, dict):
                    continue
                try:
                    lines.append("  " + format_report(AuthReport(**item)))
                except (TypeError, ValueError, AttributeError):
                    lines.append("  INVALID saved authentication report")
        if not checks:
            lines.append("  Last checks: N/A")
        suspension = state.get("authentication_suspension")
        if isinstance(suspension, dict):
            lines.append(f"  Suspension: {suspension.get('target')} {suspension.get('code')} "
                         f"(PR={suspension.get('pr_id') or 'N/A'}, stage={suspension.get('stage')})")
    else:
        lines.append("  Last checks: N/A")
    if state is not None:
        overrides = state.get("override_events")
        if isinstance(overrides, list) and overrides:
            previous = overrides[-1]
            if (isinstance(previous, dict) and
                    isinstance(previous.get("pr_id"), str) and
                    isinstance(previous.get("branch"), str)):
                raw_superseded = previous.get("superseded_prs", [])
                superseded = (
                    ", ".join(raw_superseded) or "none"
                    if isinstance(raw_superseded, list) and all(
                        isinstance(item, str) for item in raw_superseded
                    ) else "INVALID (saved override metadata)"
                )
                lines.extend([
                    f"  Last PR selection override: {previous['pr_id']}",
                    f"  Forced branch: {previous['branch']}",
                    f"  Superseded PRs: {superseded}",
                    "  Force safety: NOT_EVALUATED (requires exclusive lock and live Git/process checks)",
                ])
    if roadmap is None:
        lines.extend([
            "  Last PR: N/A", "  Last step: N/A", "  Last stage: N/A",
            "  Last disposition: N/A", "  Next PR: N/A (roadmap not configured)",
        ])
        return "\n".join(lines) + "\n"
    if not roadmap.is_file():
        lines.extend([
            "  Last PR: N/A", "  Last step: N/A", "  Last stage: N/A",
            "  Last disposition: N/A", "  Next PR: N/A (roadmap missing)",
        ])
        return "\n".join(lines) + "\n"
    try:
        roadmap_bytes = roadmap.read_bytes()
        roadmap_config = parse_roadmap(roadmap_bytes.decode("utf-8"))
        validate_roadmap(roadmap_config)
    except (OSError, UnicodeError, RoadmapFormatError, StopWorkflow) as exc:
        lines.extend([
            f"  Roadmap parsing: INVALID ({str(exc)!r})", "  Last PR: N/A", "  Last step: N/A",
            "  Last stage: N/A", "  Last disposition: N/A",
            "  Next PR: N/A (invalid roadmap)",
        ])
        return "\n".join(lines) + "\n"
    prs = roadmap_config["prs"]
    lines.append(f"  Roadmap PRs: {len(prs)}")
    if state is None and state_status.startswith("INVALID"):
        lines.extend([
            "  Last PR: N/A", "  Last step: N/A", "  Last stage: N/A",
            "  Last disposition: N/A", "  Next PR: N/A (invalid saved state)",
        ])
        return "\n".join(lines) + "\n"
    entries = state["prs"] if state else {}
    lines.append("  PR status (roadmap | saved execution stage | offline effective status)")
    for pr in prs:
        entry = entries.get(pr["id"], {})
        declared = pr.get("status", "UNSPECIFIED")
        stage = entry.get("stage", "N/A")
        # Saved values are not trusted terminal control sequences.
        stage_text = str(stage)
        if not stage_text.isprintable():
            stage_text = repr(stage_text)
        lines.append(f"    {pr['id']} | {declared} | {stage_text} | {_effective_status(pr, entry)}")
    last_id, last_step, last_stage, outcome = _last_checkpoint(prs, entries)
    lines.extend([
        f"  Last PR: {last_id}",
        f"  Last step: {last_step}",
        f"  Last stage: {last_stage}",
        f"  Last disposition: {outcome}",
    ])
    if last_id != "N/A":
        entry = entries.get(last_id, {})
        raw_step = entry.get("last_step_result")
        if raw_step is not None:
            try:
                if not isinstance(raw_step, dict):
                    raise ValueError("INVALID_STEP_RESULT")
                step_result = StepResult(**raw_step)
            except (TypeError, ValueError):
                lines.extend([
                    "  Last recorded step result: INVALID (reconciliation required)",
                    "  Next PR: N/A (invalid saved step result)",
                ])
                return "\n".join(lines) + "\n"
            lines.extend([
                f"  Last recorded step: {step_result.stage} "
                f"(attempt {step_result.attempt_id or 'N/A'})",
                f"  Step execution status: {step_result.execution_status}",
                f"  Functional outcome: {step_result.functional_outcome or 'N/A'}",
                f"  Step verdict: {step_result.verdict or 'N/A'}",
                f"  Failure category: {step_result.failure_category or 'N/A'}",
                f"  Failure code: {step_result.error_code or 'N/A'}",
            ])
        else:
            lines.append("  Last recorded step result: N/A (legacy or not started)")
        counts = entry.get("step_attempt_counts")
        if isinstance(counts, dict):
            for phase in ("plan", "code", "review"):
                value = counts.get(phase)
                if type(value) is int and value >= 0:
                    lines.append(
                        f"  Step attempts {phase}: {value}/{config.attempt_limits[phase]}"
                    )
        if entry.get("stage") == "BLOCKED":
            lines.append(
                f"  Blocked reason: {entry.get('blocked_reason', 'UNKNOWN')}"
            )
        record = entry.get("execution")
        if isinstance(record, dict):
            status = record.get("status")
            recovery = record.get("recovery") or {}
            decision = recovery.get("decision", "N/A") if isinstance(recovery, dict) else "N/A"
            lines.extend([
                f"  Attempt: {record.get('id', 'UNKNOWN')}",
                f"  Attempt step: {record.get('stage', 'UNKNOWN')}",
                f"  Execution status: {status or 'UNKNOWN'}",
                f"  Recovery disposition: {decision}",
            ])
            prompt_input = record.get("prompt_input")
            if isinstance(prompt_input, dict) and valid_fingerprint({
                "sha256": prompt_input.get("sha256"), "size_bytes": prompt_input.get("size_bytes"),
            }) and isinstance(prompt_input.get("path"), str) and isinstance(prompt_input.get("manifest_path"), str):
                lines.extend([
                    f"  Prompt size (bytes): {prompt_input['size_bytes']}",
                    f"  Prompt SHA-256: {prompt_input['sha256']}",
                    f"  Prompt artifact: {prompt_input['path']}",
                    f"  Prompt manifest: {prompt_input['manifest_path']}",
                    "  Prompt evidence: saved metadata, not reverified",
                ])
            elif prompt_input is not None:
                lines.append("  Prompt evidence: INVALID (reconciliation required)")
            else:
                lines.append("  Prompt evidence: N/A (not generated or legacy attempt)")
            if status == "RUNNING":
                identity = record.get("process")
                observed = process_status(identity) if identity else "NOT_RECORDED"
                lines.append(f"  Previous process: {observed}")
                lines.append("  Can resume: NO (reconcile interrupted attempt first)")
            elif status == "FAILED":
                lines.append("  Can resume: NO (failed attempt needs reconciliation)")
            elif decision == "MANUAL_REQUIRED":
                lines.append("  Can resume: NO (manual recovery required)")
            else:
                lines.append("  Can resume: subject to normal preflight and merge checks")
        elif entry.get("stage") in {
            "CODE", "CODE_FIXUP", "VERIFY", "PUBLISH", "REVIEW", "REPLAN",
        }:
            lines.extend([
                "  Execution status: UNKNOWN (legacy checkpoint)",
                "  Can resume: NO (missing execution journal)",
            ])
    if state is not None:
        extra = set(entries) - {pr["id"] for pr in prs}
        if extra:
            lines.extend([
                "  Input consistency: INVALID (unknown saved PR identifiers)",
                "  Next PR: N/A (state reconciliation required)",
            ])
            return "\n".join(lines) + "\n"
        try:
            input_status = roadmap_input_status(
                state, hashlib.sha256(roadmap_bytes).hexdigest(), roadmap_definition_sha256(roadmap_config),
            )
            inputs = (
                ("guide_sha256", guide_selection.sha256 if guide_selection is not None else None),
                ("configuration_sha256", config.sha256),
            )
        except OSError:
            lines.append("  Input consistency: INVALID (file unreadable)")
            lines.append("  Next PR: N/A (state reconciliation required)")
            return "\n".join(lines) + "\n"
        changed = [name.removesuffix("_sha256") for name, digest in inputs
                   if state.get(name) != digest]
        if input_status in {"LEGACY_CHANGED", "DEFINITION_CHANGED", "INVALID"}:
            changed.insert(0, "roadmap")
            if input_status == "LEGACY_CHANGED":
                lines.append("  Roadmap fingerprint: legacy checkpoint needs exact original bytes before migration")
            elif input_status == "INVALID":
                lines.append("  Roadmap fingerprint: INVALID")
        elif input_status == "COMPATIBLE_UPDATE":
            lines.append("  Roadmap fingerprint: definition MATCH; status/format changed (reconcile on run)")
        elif input_status == "LEGACY_MATCH":
            lines.append("  Roadmap fingerprint: legacy exact match (migrate on run)")
        if changed:
            lines.append("  Input consistency: CHANGED (" + ", ".join(changed) + ")")
            lines.append("  Next PR: N/A (state reconciliation required)")
            return "\n".join(lines) + "\n"
        lines.append("  Input consistency: MATCH")
    if guide_selection is None:
        lines.append("  Next PR: N/A (invalid authoring guide)")
    elif repo is None:
        lines.append("  Next PR: N/A (not a Git checkout)")
    else:
        lines.append(f"  Next PR: {_offline_next(prs, entries)}")
    lines.append("  Note: no agent execution or GitHub merge verification was performed.")
    return "\n".join(lines) + "\n"
