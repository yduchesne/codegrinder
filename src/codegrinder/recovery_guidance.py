"""Advisory recovery commands shared by execution errors and read-only explain.

Never acquire the runner lock, edit state, or authorize recovery here. The
existing orchestrator admission/reconciliation checks remain authoritative.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
import re
import shlex

from .hosted_ci import failed_poll_code, resume_candidate as ci_resume_candidate
from . import (base_reconciliation, budget_recovery, coding_recovery, merge_execution, probe_cleanup, probe_recovery, protocol_retry, provider_backoff,
               verification_recovery, blocker_handler)
from .operator_resume import planning_resume_candidate
from .pr_identifiers import validate_pr_identifier
from .recovery import (
    preflight_retry_candidate, process_status, publication_recovery_candidate,
    incomplete_check_index, verification_retry_candidate, initial_publication_retry_candidate,
)
from .selection import is_completed, roadmap_hold_reason
from .step_results import StepResult
from . import fixture_selection, profile_recovery

ACTIVE_STAGES = frozenset({
    "PLAN", "CODE", "VERIFY", "PUBLISH", "WAIT_CI", "REVIEW", "REPLAN",
    "CODE_FIXUP", "BLOCKER", "WAIT_MERGE",
})
STATUSES = frozenset({"RUNNING", "SUCCEEDED", "FAILED", "INTERRUPTED", "RECOVERED", "SUPERSEDED"})
DIAGNOSE_OPTIONS = frozenset({"--conf", "--roadmap"})
INSPECT_OPTIONS = frozenset({"--conf", "--roadmap", "--guide", "--merge-mode"})


def _select_options(options: tuple[str, ...], allowed: frozenset[str]) -> list[str]:
    """Keep complete canonical (flag, value) pairs accepted by one target parser."""
    return [value for index in range(0, len(options) - 1, 2)
            if options[index] in allowed
            for value in options[index:index + 2]]


@dataclass(frozen=True)
class RecoveryHint:
    action: str
    code: str
    message: str
    pid: str | None = None
    stage: str | None = None
    eligibility: str = "NO (manual reconciliation required)"
    fixture_cli_additions: tuple[str, ...] = ()
    fixture_effective: tuple[str, ...] = ()

    def command(self, options: tuple[str, ...] = ()) -> str | None:
        if self.action == "setup":
            return "grind setup --coding-host-checks"
        if self.action == "run":
            args = ["grind", "run"]
        elif self.action == "budget" and self.pid is not None:
            args = ["grind", "run", "--pr", self.pid]
        elif self.action in ("plan", "ci", "amend", "coding", "base", "investigate") and self.pid is not None:
            args = ["grind", "resume", "--pr", self.pid]
            if self.action in ("plan", "coding"):
                args.extend(["--prompt-file", "correction.md"])
            elif self.action == "ci":
                args.append("--ci")
            elif self.action == "base":
                args.append("--reconcile-base")
        else:
            return None
        return shlex.join([*args, *options])

    def lines(self, options: tuple[str, ...] = ()) -> list[str]:
        lines = [f"Recovery: {self.code}"]
        if self.pid is not None:
            lines.append(f"  PR: {self.pid}" + (f" | Stage: {self.stage}" if self.stage else ""))
        lines.append(f"  Next action: {self.message}")
        if self.fixture_cli_additions:
            lines.append("  Saved CLI fixture additions: " + ", ".join(self.fixture_cli_additions))
        if self.fixture_effective:
            lines.append("  Saved effective fixture requirements: " + ", ".join(self.fixture_effective))
        command = self.command(options)
        if self.action == "setup":
            return [*lines, f"  Recommended command: {command}", "  Inspect: grind explain -c coding-host-checks -d"]
        if command is not None:
            lines.extend([f"  Recommended command: {command}",
                          "  Advisory guidance only: live admission, the runner lock and saved evidence checks remain authoritative.",
                          "  Use the original checkout and roadmap; retain necessary CLI overrides. TOML and the selected authoring guide may be updated."])
            if self.action == "run":
                lines.append("  Normal run reconciles saved work and follows roadmap order; it does not force a restart.")
            elif self.action == "budget":
                lines.append("  This command continues the same PR and preserves consumed attempts; do not use --force.")
            lines.append("  Recovery remains subject to the runner lock and live evidence checks.")
        elif self.action != "none":
            lines.append("  No automatic execution command recommended until this condition is resolved.")
        if self.pid is not None and self.code in ("CODING_OPERATOR_CORRECTION_REQUIRED", "CODING_RECOVERY_PENDING"):
            diagnostic_options = _select_options(options, DIAGNOSE_OPTIONS)
            lines.append("  Diagnose failed coding: " + shlex.join(
                ["grind", "diagnose", "--pr", self.pid, *diagnostic_options]))
        if self.action != "none":
            lines.append("  Inspect: " + shlex.join(
                ["grind", "explain", "-c", "state", "-d", *_select_options(options, INSPECT_OPTIONS)]))
        # Even trusted operator-selected paths may contain terminal controls.
        return ["".join(c if c.isprintable() else ascii(c)[1:-1] for c in line) for line in lines]


def manual(code: str, message: str, pid: str | None = None, stage: str | None = None) -> RecoveryHint:
    return RecoveryHint("manual", code, message, pid, stage)


def roadmap_amendment_hint(hint: RecoveryHint) -> RecoveryHint:
    """Advisory only: the old definition and live evidence must still be proven."""
    if hint.action != "plan" or hint.pid is None:
        return manual("ROADMAP_CHANGED", "Restore pinned inputs or reconcile the roadmap before continuing.")
    return replace(hint, action="amend", code="ROADMAP_AMENDMENT_PENDING",
                   message="Explicitly resume the stopped PR for a reviewed additive scope correction or initial PLAN "
                           "qualification amendment. During a roadmap suspension, only the first unfinished "
                           "prerequisite can accept new checks and appended acceptance criteria. "
                           "Keep the suspended PR and all other entries unchanged. "
                           "Add --prompt-file correction.md for optional instructions. "
                           "Outside suspension, a blocked initial PLAN split requires --decomposition-file.",
                   eligibility="PENDING (roadmap amendment and live admission not verified)")


def _stop_code(entry: dict) -> str:
    reason = entry.get("stopped_reason")
    code = failed_poll_code(reason)
    if code is not None:
        return code
    if isinstance(reason, str):
        match = re.match(r"^([A-Z][A-Z0-9_]{2,79})(?=:|$)",
                         reason.removeprefix("StopWorkflow: ").removeprefix("StepExecutionError: "))
        if match:
            return match.group(1)
    return "STOPPED"


def _valid_result(raw: object) -> bool:
    if raw is None:
        return True
    if not isinstance(raw, dict):
        return False
    try:
        StepResult(**raw)
    except (TypeError, ValueError):
        return False
    return True


def _admitted_ci(entry: dict, record: dict) -> bool:
    history = entry.get("history")
    if (entry.get("stage") != "WAIT_CI" or record.get("stage") != "WAIT_CI"
            or record.get("status") != "FAILED"
            or not isinstance(record.get("id"), str)
            or not isinstance(history, list) or len(history) < 2
            or not all(isinstance(event, dict) for event in history[-2:])):
        return False
    stop, admission = history[-2:]
    code = failed_poll_code(stop.get("reason"))
    return (stop.get("from") == "WAIT_CI" and stop.get("to") == "STOPPED"
            and code is not None and record.get("reason_code") == code
            and admission.get("from") == "STOPPED" and admission.get("to") == "WAIT_CI"
            and admission.get("reason") == "OPERATOR_RESUME_CI: " + record["id"])


def _entry_hint(pid: str, entry: dict, *, observed: str | None = None,
                attempt_limits: dict | None = None) -> RecoveryHint:
    """Describe a local candidate, never assert that live admission will pass."""
    try:
        validate_pr_identifier(pid)
    except ValueError:
        return manual("INVALID_PR_ID", "Saved PR identifier is invalid; inspect the checkpoint.")
    raw_stage = entry.get("stage", "PLAN")
    if not isinstance(raw_stage, str) or (raw_stage not in ACTIVE_STAGES | {"STOPPED", "BLOCKED", "FIXUP"}
                                        and not is_completed(raw_stage)):
        return manual("INVALID_STAGE", "Saved stage is invalid; reconcile the checkpoint.", pid)
    stage = raw_stage
    if "roadmap_suspension" in entry or "suspension_return" in entry:
        return RecoveryHint("run", "ROADMAP_SUSPENDED" if "roadmap_suspension" in entry else "ROADMAP_RETURN_PENDING",
                            "Use ordinary run to finish the corrective prerequisites and revalidate the retained PR.",
                            pid, stage, "PENDING (live checks required)")
    record = entry.get("execution")
    if record is not None and (not isinstance(record, dict) or not isinstance(record.get("status"), str)
                               or record.get("status") not in STATUSES
                               or not _valid_result(record.get("step_result"))):
        return manual("INVALID_ATTEMPT", "Saved attempt evidence is invalid; reconcile it.", pid, stage)
    if not _valid_result(entry.get("last_step_result")):
        return manual("INVALID_STEP_RESULT", "Saved step result is invalid; reconcile it.", pid, stage)
    if isinstance(record, dict):
        recovery = record.get("recovery")
        if isinstance(recovery, dict) and recovery.get("decision") == "MANUAL_REQUIRED":
            return manual("RECOVERY_BLOCKED", "Resolve the recorded recovery refusal before restarting.", pid, stage)
    if isinstance(record, dict) and record.get("status") == "RUNNING":
        if stage in ("STOPPED", "BLOCKED") or is_completed(stage):
            return manual("RECOVERY_BLOCKED", "Terminal stage conflicts with a running attempt.", pid, stage)
        identity = record.get("process")
        if identity is not None:
            observation = observed if observed is not None else process_status(identity)
            if observation == "ACTIVE":
                return RecoveryHint("wait", "PREVIOUS_PROCESS_ACTIVE",
                                    "Wait for the existing runner and worker to exit; then inspect again.", pid, stage,
                                    "NO (previous process active)")
            if observation != "EXITED":
                return manual("RECOVERY_BLOCKED", "Previous worker identity is uncertain; reconcile it.", pid, stage)
        elif record.get("launch_state") in ("LAUNCHING", "LAUNCHED"):
            return manual("RECOVERY_BLOCKED", "The worker may have launched without a recorded identity.", pid, stage)
        return RecoveryHint("run", "RECOVERY_PENDING",
                            "Once the previous runner has exited, let Codegrinder reconcile the interrupted attempt.",
                            pid, stage, "PENDING (run must reconcile interrupted attempt)")
    if entry.get("superseded_by"):
        return RecoveryHint("none", "SUPERSEDED", "This checkpoint was superseded; do not resume it.", pid, stage,
                            "NO (superseded)")
    if stage == "BLOCKED":
        stop = budget_recovery.candidate(pid, entry)
        if stop is not None:
            limits = attempt_limits if attempt_limits is not None else entry["blocked_attempt_limits"]
            missing = budget_recovery.missing_limits(stop, limits)
            if any(n > 100 for n in missing.values()):
                return manual("ATTEMPT_BUDGET_EXHAUSTED", "The required limit exceeds the supported maximum of 100.", pid, stage)
            if missing:
                settings = ", ".join(f"steps.{step}.max_attempts = {n} (or higher)" for step, n in missing.items())
                message = ("Increase the following limits in grind.toml (or your --conf file): " + settings
                           + ". Then run the command below. Existing attempts and feedback are preserved.")
            else:
                message = "The configured limits permit continuation. Run the command below to reconcile the saved stop."
            return RecoveryHint("budget", "ATTEMPT_BUDGET_EXHAUSTED" if missing else "ATTEMPT_BUDGET_RESUME_READY",
                                message, pid, stage, "PENDING (budget increase and live reconciliation required)")
        return manual("ATTEMPT_BUDGET_EXHAUSTED" if str(entry.get("blocked_reason", "")).startswith(
            "MAX_ATTEMPTS_REACHED:") else "BLOCKED",
            "Resolve the recorded block; neither run nor resume bypasses attempt budgets.", pid, stage)
    if stage == "FIXUP":
        return manual("LEGACY_CHECKPOINT_UNSAFE", "Legacy FIXUP requires reconciliation.", pid, stage)
    if is_completed(stage):
        if not (entry.get("merged_at") and entry.get("merge_commit")):
            return manual("MERGE_UNVERIFIED", "Saved completion lacks merge evidence.", pid, stage)
        return RecoveryHint("none", "COMPLETED", "This PR is saved as merged; no PR recovery is required.", pid, stage,
                            "N/A (completed)")
    if stage == "PLAN" and entry.get("decomposition_refresh") is not None:
        return RecoveryHint("run", "ROADMAP_DECOMPOSITION_REFRESH_PENDING",
                            "The operator-approved initial PLAN amendment is admitted. Reconcile the pinned planning base "
                            "and continue the same roadmap; preserve the original worktree and attempt journals.",
                            pid, stage, "PENDING (live base and original resume evidence required)")
    ref = entry.get(base_reconciliation.KEY)
    if isinstance(ref, dict) and ref.get("phase") == "PREPARED":
        return RecoveryHint("run", "BASE_RECONCILIATION_PREPARED",
                            "Continue the admitted base reconciliation without resetting the worktree.",
                            pid, stage, "PENDING (pinned base and candidate must be revalidated)")
    if base_reconciliation.candidate(entry):
        return RecoveryHint("base", base_reconciliation.STOP,
                            "The published PR conflicts with its base. Stop the runner and reconcile the same "
                            "PR; optional --prompt or --prompt-file supplies planning instructions.",
                            pid, stage, "PENDING (live branch, process, PR and budget checks required)")
    if base_reconciliation.publication_candidate(record) and isinstance(ref, dict):
        if isinstance(record, dict) and record.get("status") == "FAILED":
            return RecoveryHint("run", "BASE_RECONCILIATION_PUBLICATION_PENDING",
                                "Reconcile the exact journaled merge commit and existing PR; do not push manually.",
                                pid, stage, "PENDING (live publication evidence required)")
    if (stage == "STOPPED" and isinstance(record, dict) and record.get("stage") == "PUBLISH"
            and record.get("status") == "FAILED" and record.get("reason_code") == "SCOPE_VIOLATION"
            and "publication" not in record and entry.get("published_head")
            and profile_recovery.paths(entry.get("stopped_reason"))):
        return manual("PUBLISH_PROFILE_SCOPE_STOP",
                      "Inspect the listed files. If all are disposable LLVM coverage output, preserve them "
                      "outside the worktree with grind resume --pr " + pid + " --quarantine-profraw "
                      "and the original options. The restored candidate must match VERIFY exactly.", pid, stage)
    if profile_recovery.KEY in entry and stage == "PUBLISH":
        return RecoveryHint("run", "PUBLISH_PROFILE_QUARANTINE_PENDING",
                            "Continue the admitted profile moves and revalidate the original VERIFY snapshot.",
                            pid, stage, "PENDING (live checks required)")
    if planning_resume_candidate(entry):
        message = ("Resolve the planning blocker, create correction.md with supplemental instructions, "
                   "then explicitly continue the same PR.")
        if ref is None and base_reconciliation.blocked_replan(entry):
            message += " If the published PR needs a change merged into the base, add --reconcile-base."
        return RecoveryHint("plan", "PLANNING_BLOCKED", message, pid, stage,
                            "PENDING (grind resume with supplemental prompt; live admission required)")
    if ci_resume_candidate(entry):
        context = entry.get("active_blocker")
        message = (
            "Inspect the review blocker decision.json, resolve the indispensable operator input, then resume CI and fresh review. "
            "The previous STOP is not converted into PASS."
            if isinstance(context, dict) and context.get("source_stage") == "REVIEW"
            else "Inspect and resolve the reported review or CI stop, then explicitly re-enter hosted CI. "
                 "The previous STOP is not converted into PASS."
        )
        return RecoveryHint("ci", _stop_code(entry), message, pid, stage,
                            "PENDING (grind resume --ci; live admission required)")
    if provider_backoff.waiting(entry):
        backoff = entry["provider_backoff"]
        exhausted = backoff["status"] == "EXHAUSTED"
        return RecoveryHint("run", "PROVIDER_BACKOFF_EXHAUSTED" if exhausted else "PROVIDER_BACKOFF_PENDING",
                            "Run again to start a fresh bounded recovery window." if exhausted else
                            "Run again to continue the saved provider wait. Preserve state and the worktree.",
                            pid, stage, "PENDING (provider availability and normal recovery checks required)")
    if (stage == "STOPPED" and entry.get("stopped_reason") == "RECURRING_REVIEW_FINDINGS"
            and isinstance(entry.get("active_blocker"), dict)
            and entry["active_blocker"].get("source_stage") == "WAIT_CI"):
        return RecoveryHint("plan", "RECURRING_REVIEW_OPERATOR_REQUIRED",
                            "Inspect the BLOCKER decision and pinned feedback. Supply new evidence or a bounded "
                            "repair direction. Only for missing historical evidence, a maintainer may instead use "
                            "--defer-historical-cause REVISION FINDING_ID REVIEWED_HEAD SCOPE with --pr.",
                            pid, stage, "PENDING (explicit maintainer input required)")
    if probe_recovery.candidate(entry):
        if probe_cleanup.legacy(entry["execution"]):
            return RecoveryHint("run", "PROBE_CLEANUP_RECONCILIATION",
                                "Preserve the request and worktree. Ordinary run must prove VM exit and guest "
                                "failure before admitting prerequisites or a read-only investigation.",
                                pid, stage, "PENDING (live evidence required)")
        if entry["execution"]["development_stop"] in ("HOST_CHECK_GUEST_CLEANUP_FAILED",
                                                      "HOST_CHECK_GUEST_CLEANUP_INVALID"):
            return RecoveryHint("investigate", "PROBE_INVESTIGATION_PENDING",
                                "Inspect the guest failure and cleanup evidence. Resume for BLOCKER investigation.",
                                pid, stage, "PENDING (live probe evidence and budgets required)")
        if entry["execution"]["development_stop"] == "HOST_CHECK_GUEST_FAILED":
            return RecoveryHint("investigate", "PROBE_INVESTIGATION_PENDING",
                                "The probe VM failed. Check the QEMU profile with grind explain -c coding-host-checks -d. "
                                "Resume for read-only BLOCKER investigation without a correction file.",
                                pid, stage, "PENDING (live probe evidence and budgets required)")
        return RecoveryHint("investigate", "PROBE_INVESTIGATION_PENDING",
                            "Check coding.host_checks.additional_sources for omitted repository dependencies. "
                            "Resume for read-only BLOCKER investigation of the saved guest failure.",
                            pid, stage, "PENDING (live probe evidence and budgets required)")
    if probe_recovery.deferred(entry):
        return RecoveryHint("coding", "PROBE_OPERATOR_REQUIRED",
                            "Inspect the BLOCKER decision, resolve the prerequisite and supply scoped instructions.",
                            pid, stage, "PENDING (explicit correction required)")
    if probe_recovery.active(entry) and stage in ("BLOCKER", "REPLAN"):
        return RecoveryHint("run", "PROBE_INVESTIGATION_ACTIVE",
                            "Continue the admitted coding probe investigation and independent planning.",
                            pid, stage, "PENDING (live admission required)")
    if coding_recovery.operator_candidate(entry):
        if entry["execution"].get("development_stop"):
            return RecoveryHint("coding", "CODING_OPERATOR_CORRECTION_REQUIRED",
                                "Inspect the development request and guest receipts. Resolve the stop and supply "
                                "scoped planning instructions. Inspect grind explain -c coding-host-checks -d.",
                                pid, stage, "PENDING (explicit correction and live evidence required)")
        return RecoveryHint("coding", "CODING_OPERATOR_CORRECTION_REQUIRED",
                            "Inspect the terminal failure. Resolve provider restrictions through the authorized "
                            "process; supply revised legitimate planning instructions in correction.md. "
                            "The same PR will replan; no unchanged coding replay or automatic failover.",
                            pid, stage, "PENDING (explicit corrected planning handoff; live admission required)")
    if coding_recovery.candidate(entry):
        if entry["execution"].get("reason_code") == "CODING_HOST_SETUP_FAILED":
            return RecoveryHint("run", "CODING_RECOVERY_PENDING",
                                "Guest preparation failed before the check ran. Resolve the reported prerequisite and "
                                "retry the original command. For host setup use grind setup --coding-host-checks.",
                                pid, stage, "PENDING (live admission required)")
        message = ("After resolving the coding failure, run again. Preserve the worktree and state. "
                   "Codegrinder retries coding against the same plan or replans partial edits.")
        if coding_recovery.credit_failure(entry):
            return RecoveryHint("run", "PROVIDER_CREDIT_EXHAUSTED",
                                "Replenish the provider balance, then run again. Preserve state and the worktree; "
                                "the original terminal evidence must be revalidated. No automatic backoff.",
                                pid, stage, "PENDING (live coding recovery checks required)")
        if isinstance(record, dict) and record.get("reason_code") in ("PI_TIMEOUT", "CODEX_CODING_TIMEOUT"):
            message = ("The coding invocation exceeded its local deadline. Inspect the retained failure; "
                       "if needed increase steps.code.timeout_seconds in grind.toml (or your --conf file), "
                       "then run again. Keep the pinned roadmap, worktree and state. "
                       "Codegrinder retries the same plan or replans partial edits; no provider failover.")
        return RecoveryHint("run", "CODING_RECOVERY_PENDING", message,
                            pid, stage, "PENDING (run must verify the failed coding attempt, PR and worktree)")
    if coding_recovery.legacy_credit_candidate(entry):
        return manual("PI_TERMINAL_EVIDENCE_REQUIRED",
                      "Inspect the private terminal evidence. If it explicitly reports insufficient provider balance, "
                      "replenish credits and run again; ordinary run validates the exact historical transcript before "
                      "admitting recovery. Unknown failures remain stopped.", pid, stage)
    if protocol_retry.candidate(entry):
        return RecoveryHint("run", "PROTOCOL_RETRY_PENDING",
                            "Retry normal execution; the rejected structured response is preserved and the same stage is revalidated.",
                            pid, stage, "PENDING (run must prove the failed read-only attempt and unchanged worktree)")
    if protocol_retry.is_failure(record) and protocol_retry.failure_count(entry) > protocol_retry.MAX_PROTOCOL_RETRIES:
        return manual("PROTOCOL_RETRY_EXHAUSTED", "Automatic structured-output retries exhausted; inspect the retained responses and reconcile the failure.", pid, stage)
    if preflight_retry_candidate(entry):
        return RecoveryHint("run", "PREFLIGHT_RETRY_PENDING",
                            "Correct the reported preflight failure, then retry normal execution.", pid, stage,
                            "PENDING (run must verify unlaunched preflight recovery evidence)")
    if verification_recovery.KEY in entry:
        return RecoveryHint("run", "VERIFY_CORRECTION_ADMITTED",
                            "Continue the admitted corrective plan; Codegrinder revalidates the failed attempt and correction.",
                            pid, stage, "PENDING (live correction evidence required)")
    if blocker_handler.verify_context(entry):
        if blocker_handler.verify_deferred(entry):
            if entry.get("stopped_reason") == "NO_CHANGE":
                return RecoveryHint("coding", "VERIFY_BLOCKER_DEFERRED",
                                    "Inspect the failed tool evidence and resume with an in-scope correction.",
                                    pid, stage, "PENDING (live source and decision validation required)")
            return RecoveryHint("run", "VERIFY_BLOCKER_DEFERRED",
                                "Inspect the BLOCKER decision. Fix the environment and run, or use resume with an in-scope investigation or repair prompt.",
                                pid, stage, "PENDING (live source and decision validation required)")
        if stage in ("BLOCKER", "REPLAN", "VERIFY"):
            return RecoveryHint("run", "VERIFY_BLOCKER_PENDING",
                                "Continue the admitted verification investigation or correction; preserve the candidate and artifacts.",
                                pid, stage, "PENDING (live source and decision validation required)")
    index = incomplete_check_index(entry)
    if index is not None and record is not None:
        if record.get("process") is not None:
            status = observed if observed is not None else process_status(record["process"])
            if status == "ACTIVE":
                return RecoveryHint("wait", "PREVIOUS_PROCESS_ACTIVE",
                                    "Wait for the previous check process group to exit, then inspect again.", pid, stage)
            if status != "EXITED":
                return manual("RECOVERY_BLOCKED", "Reconcile the previous check process identity.", pid, stage)
        return RecoveryHint("run", "VERIFY_RETRY_PENDING",
                            f"Inspect CHECK-{index} ({record['reason_code']}) and confirm no check is still running. "
                            "Normal run revalidates the unchanged candidate and repeats every check from the start.",
                            pid, stage, "PENDING (locked incomplete-check reconciliation required)")
    if verification_retry_candidate(entry):
        investigate = verification_recovery.investigation_candidate(entry)
        if investigate:
            message = ("Resume without a prompt for read-only BLOCKER investigation of the saved failure. "
                       "After environment repair use ordinary grind run.")
        else:
            message = "Correct the verification environment or diagnose the failed check, then retry normal execution."
        if verification_recovery.operator_candidate(entry):
            message += (" For a bounded investigation or established in-scope repair, use grind resume --prompt-file correction.md "
                        "with the original options (and --pr if selection is ambiguous).")
        if base_reconciliation.refresh_candidate(entry):
            message += (" The staged reconciliation remains pinned. If a required upstream fix has merged "
                        "since then, use grind resume --pr " + pid + " --reconcile-base with the original options "
                        "before retrying.")
        if investigate:
            return RecoveryHint("investigate", "VERIFY_RETRY_PENDING", message,
                                pid, stage, "PENDING (live evidence, budgets and repeat guard required)")
        return RecoveryHint("run", "VERIFY_RETRY_PENDING", message,
                            pid, stage, "PENDING (run must verify completed-check recovery evidence)")
    if merge_execution.recovery_candidate(entry):
        return RecoveryHint("run", "MERGE_RECONCILIATION_PENDING",
                            "Reconcile the failed merge request against the original qualified HEAD and live GitHub PR. "
                            "Correct repository merge settings or permissions if needed; continue the same roadmap.",
                            pid, stage, "PENDING (run must verify merge qualification and failed attempt evidence)")
    if initial_publication_retry_candidate(entry):
        return RecoveryHint("run", "PUBLISH_RECONCILIATION_PENDING",
                            "Normal run can retry initial publication if the exact verified candidate is intact, "
                            "the previous PR history is exclusively closed/unmerged and the remote branch is absent.",
                            pid, stage, "PENDING (live publication reconciliation required)")
    if publication_recovery_candidate(entry):
        return RecoveryHint("run", "PUBLISH_RECONCILIATION_PENDING",
                            "Resolve the publication confirmation issue; normal run verifies the existing publication.",
                            pid, stage, "PENDING (run must verify publication evidence)")
    if stage == "STOPPED":
        return manual(_stop_code(entry), "Inspect the recorded stop; there is no supported automatic continuation for it.", pid, stage)
    if isinstance(record, dict) and record.get("status") == "FAILED":
        reconciliation = entry.get("publication_reconciliation")
        if (stage in ("REVIEW", "WAIT_CI") and isinstance(reconciliation, dict)
                and reconciliation.get("attempt_id") == record.get("id")
                and reconciliation.get("head") == entry.get("published_head")) or _admitted_ci(entry, record):
            return RecoveryHint("run", "RECOVERY_ADMITTED", "Continuation is already admitted; use normal run.",
                                pid, stage, "PENDING (run must reconcile admitted continuation)")
        return manual("RECOVERY_BLOCKED", "The failed attempt requires reconciliation before another invocation.", pid, stage)
    if isinstance(record, dict) and budget_recovery.unlaunched_admitted(entry, record):
        return RecoveryHint("budget", "RECOVERY_ADMITTED", "Budget continuation already admitted; continue the same PR.",
                            pid, stage, "PENDING (ordinary run; live reconciliation required)")
    if isinstance(record, dict) and record.get("status") == "SUPERSEDED":
        return manual("INVALID_ATTEMPT", "Superseded attempt lacks a corresponding checkpoint marker.", pid, stage)
    if record is None and stage in ACTIVE_STAGES - {"PLAN", "WAIT_MERGE"}:
        return manual("LEGACY_CHECKPOINT_UNSAFE", "Required attempt journal is missing; reconcile the checkpoint.", pid, stage)
    if (isinstance(record, dict) and record.get("status") in ("SUCCEEDED", "RECOVERED")
            and record.get("stage") == stage and stage not in ("WAIT_CI", "WAIT_MERGE", "BLOCKER")):
        result = record.get("step_result")
        if (stage == "REVIEW" and isinstance(result, dict) and result.get("verdict") == "STOP"
                and isinstance(record.get("review_stop"), str) and record["review_stop"].startswith("REVIEW_STOP:")):
            return RecoveryHint("run", "REVIEW_BLOCKER_PENDING",
                                "Continue the completed review STOP into bounded blocker handling after the runner exits.",
                                pid, stage, "PENDING (ordinary run; live admission required)")
        if not (stage in ("PLAN", "REPLAN") and isinstance(result, dict) and result.get("verdict") == "BLOCKED"):
            return manual("RECOVERY_BLOCKED", "A successful attempt did not advance; reconcile its outcome.", pid, stage)
    if stage in ("WAIT_CI", "WAIT_MERGE"):
        subject = "required hosted CI" if stage == "WAIT_CI" else "the GitHub merge"
        message = f"If the runner is no longer active, continue waiting for {subject}."
        review_observation = entry.get("review_observation")
        if stage == "WAIT_CI" and isinstance(review_observation, dict):
            if review_observation.get("verdict") == "PASS":
                message = "Independent review passed; continue waiting for required hosted CI after the runner exits."
            elif review_observation.get("verdict") == "CHANGES_REQUIRED":
                message = "Review requires changes; resume CI diagnostic collection and corrective planning after the runner exits."
        return RecoveryHint("run", stage, message,
                            pid, stage, "PENDING (ordinary run)")
    if stage == "PLAN" and record is None:
        return RecoveryHint("run", "READY_TO_RUN", "Start or continue the next eligible roadmap PR.", pid, stage,
                            "PENDING (ordinary run)")
    return RecoveryHint("run", "CHECKPOINT_PENDING", "Continue the saved workflow with normal run after the runner exits.",
                        pid, stage, "PENDING (ordinary run; live reconciliation required)")


def entry_hint(pid: str, entry: dict, *, observed: str | None = None,
               attempt_limits: dict | None = None) -> RecoveryHint:
    hint = _entry_hint(pid, entry, observed=observed, attempt_limits=attempt_limits)
    sets = fixture_selection.saved_sets(entry) if isinstance(entry, dict) else ((), ())
    if sets is None:
        return hint
    cli, effective = sets
    if cli or effective:
        return replace(hint, fixture_cli_additions=cli, fixture_effective=effective)
    return hint


def workflow_hint(state: dict | None, prs: list[dict] | None = None, *,
                  requested_pr: str | None = None, attempt_limits: dict | None = None) -> RecoveryHint:
    """Prioritize unfinished work over historical completed/superseded entries.

    The state-only view intentionally does not read the roadmap or guide.
    """
    entries = {} if state is None else state.get("prs")
    if not isinstance(entries, dict) or any(not isinstance(k, str) or not isinstance(v, dict)
                                           for k, v in entries.items()):
        return manual("INVALID_STATE", "Saved workflow state is invalid; reconcile it.")
    if prs is not None:
        if set(entries) - {pr["id"] for pr in prs}:
            return manual("INVALID_STATE", "Saved PR identifiers do not match the configured roadmap.")
        ordered = [pr["id"] for pr in prs]
    else:
        ordered = sorted(entries)
    hints = {pid: entry_hint(pid, entries[pid], attempt_limits=attempt_limits) for pid in ordered if pid in entries}
    if prs is not None:
        for pr in prs:
            pid = pr["id"]
            entry = entries.get(pid, {})
            hold = roadmap_hold_reason(pr, entry)
            if hold is not None:
                hints[pid] = manual("ROADMAP_HOLD", "Resolve the declared roadmap hold or inconsistent status.", pid)
            elif pr.get("status") == "DONE" and not is_completed(entry.get("stage")):
                hints[pid] = manual("MERGE_UNVERIFIED", "Reconcile the declared completion with GitHub.", pid)
    # A live or unreconciled worker anywhere in the workflow takes precedence.
    attention = [h for h in hints.values() if h.action in ("manual", "wait", "plan", "ci", "budget", "coding", "base")
                 or h.code in ("PROBE_INVESTIGATION_PENDING", "PROBE_INVESTIGATION_ACTIVE", "RECOVERY_PENDING", "PREFLIGHT_RETRY_PENDING", "VERIFY_RETRY_PENDING", "VERIFY_CORRECTION_ADMITTED", "VERIFY_BLOCKER_PENDING", "VERIFY_BLOCKER_DEFERRED",
                               "PUBLISH_RECONCILIATION_PENDING", "MERGE_RECONCILIATION_PENDING",
                               "PROTOCOL_RETRY_PENDING", "CODING_RECOVERY_PENDING",
                               "PROVIDER_BACKOFF_PENDING", "PROVIDER_BACKOFF_EXHAUSTED", "RECOVERY_ADMITTED", "CHECKPOINT_PENDING",
                               "WAIT_CI", "WAIT_MERGE", "ROADMAP_DECOMPOSITION_REFRESH_PENDING",
                               "BASE_RECONCILIATION_PREPARED", "BASE_RECONCILIATION_PUBLICATION_PENDING")]
    if len(attention) > 1:
        hint = manual("MULTIPLE_CHECKPOINTS",
                      "Multiple unfinished checkpoints need attention; inspect the detailed state before selecting a PR.")
    elif attention:
        hint = attention[0]
    elif requested_pr is not None and requested_pr in hints and hints[requested_pr].action != "none":
        hint = hints[requested_pr]
    elif prs is not None:
        next_pr = next((pr for pr in prs if not is_completed(entries.get(pr["id"], {}).get("stage"))
                        and not entries.get(pr["id"], {}).get("superseded_by")), None)
        if next_pr is None:
            hint = RecoveryHint("none", "ROADMAP_COMPLETE", "No unfinished PR in saved roadmap state.")
        else:
            hint = entry_hint(next_pr["id"], entries.get(next_pr["id"], {}))
    else:
        hint = next((h for h in hints.values() if h.action != "none"),
                    RecoveryHint("run", "READY_TO_RUN", "Use normal run to select the next eligible PR.",
                                 eligibility="PENDING (ordinary run)"))
    if isinstance(state, dict) and isinstance(state.get("authentication_suspension"), dict):
        hint = replace(hint, code="AUTHENTICATION_SUSPENDED",
                       message="Restore the affected CLI authentication (grind auth check), then: " + hint.message)
    return hint


def infer_resume_pr(state: dict | None, *, ci: bool = False) -> str:
    """Select a unique stopped resume candidate, never authorize its admission.

    The CLI calls this under the runner lock, before constructing the
    orchestrator (which may need the chosen PR to reconcile a roadmap).
    Count candidates across both modes; never resolve ambiguity by guessing.
    """
    entries = {} if state is None else state.get("prs")
    if not isinstance(entries, dict) or any(not isinstance(k, str) or not isinstance(v, dict)
                                           for k, v in entries.items()):
        raise ValueError("RESUME_SELECTION_STATE_INVALID: inspect grind explain -c state -d")
    candidates: list[RecoveryHint] = []
    for pid, entry in entries.items():
        try:
            validate_pr_identifier(pid)
        except ValueError as exc:
            raise ValueError("RESUME_SELECTION_STATE_INVALID: invalid saved PR identifier") from exc
        if entry.get("stage") != "STOPPED" or "roadmap_suspension" in entry:
            continue
        hint = entry_hint(pid, entry)
        if hint.action in ("plan", "ci", "coding"):
            candidates.append(hint)
        elif (probe_recovery.candidate(entry) or verification_recovery.operator_candidate(entry)
              or blocker_handler.verify_deferred(entry)):
            candidates.append(replace(hint, action="coding"))
    if not candidates:
        raise ValueError("RESUME_SELECTION_NONE: no eligible stopped PR; inspect grind explain")
    if len(candidates) != 1:
        identifiers = ", ".join(sorted(h.pid for h in candidates if h.pid is not None))
        raise ValueError(f"RESUME_SELECTION_AMBIGUOUS: multiple stopped PRs ({identifiers}); specify --pr PR_ID")
    candidate = candidates[0]
    if candidate.action not in (("ci",) if ci else ("plan", "coding")):
        raise ValueError("RESUME_SELECTION_MODE_MISMATCH: use the resume mode shown by grind explain")
    assert candidate.pid is not None
    return candidate.pid


def rejected_command(hint: RecoveryHint, code: str, requested: str) -> RecoveryHint:
    """Explain refusals without advertising an action the same live check rejected."""
    if code.startswith(("HOST_CHECK_AUTHORIZATION_", "HOST_CHECK_PROFILE_")) or code in (
        "HOST_CHECK_PREFLIGHT_FAILED", "HOST_CHECK_ADMIN_AUTH_REQUIRED", "HOST_CHECK_ADMIN_APPROVAL_REQUIRED",
        "HOST_CHECK_HOST_INSTALL_FAILED", "HOST_CHECK_SUDO_UNAVAILABLE",
    ):
        return RecoveryHint("setup", code, "Prepare the KVM host as the normal user, then retry the original "
                            "command with its options. The workflow has not advanced.")
    if code == "ANOTHER_RUNNER_ACTIVE":
        return RecoveryHint("wait", code, "Wait for the existing runner to exit; do not start another runner.")
    if code == "FORCE_REQUIRES_PR":
        return replace(hint, message="Remove --force for ordinary recovery. "
                       "A deliberately fresh cycle requires an exact --pr and separate safety checks. " + hint.message)
    if code == "ROADMAP_CHANGED" and requested == "run" and hint.action == "plan":
        return roadmap_amendment_hint(hint)
    if code == "RESUME_SELECTION_AMBIGUOUS":
        return manual(code, "Multiple stopped PRs qualify for selection; inspect the state and specify --pr PR_ID.")
    if code == "RESUME_SELECTION_STATE_INVALID":
        return manual(code, "Inspect the saved state; do not repair it by resetting or guessing the PR.")
    if code == "CONFIG_DUPLICATE":
        return manual(code, "Pass --conf only once, either before or after the command.")
    if code.startswith(("CONFIG_", "ROADMAP_", "GUIDE_", "AGENT_CONFIG_", "ATTEMPT_LIMITS_",
                        "ATTEMPT_ROUTING_", "DEPENDENCY_", "PR_SELECTION_INVALID", "PR_SELECTION_NOT_FOUND",
                        "PR_DEPENDENCIES_", "PR_ALREADY_COMPLETED", "FORCE_")):
        return manual(code, "Correct the reported inputs or selection. Use grind explain to identify the eligible PR.")
    if code == "RESUME_VERIFY_CORRECTION_REQUIRED" and hint.code == "VERIFY_RETRY_PENDING":
        return replace(hint, action="coding", message="Supply correction.md identifying the diagnosed defect; "
                       "the same candidate will enter corrective planning after live validation.")
    if code.startswith("RESUME_VERIFY_BLOCKER_"):
        return manual(code, "Inspect the saved failure and BLOCKER history. Check evidence and attempt limits. "
                      "An unchanged candidate and check cannot receive a second investigation. "
                      "After environment repair use ordinary grind run, or provide an in-scope correction.",
                      hint.pid, hint.stage)
    if code == "RESUME_CODING_CORRECTION_REQUIRED" and hint.action == "coding":
        return hint
    if code == "MAX_ATTEMPTS_REACHED" and hint.code in (
        "CODING_RECOVERY_PENDING", "CODING_OPERATOR_CORRECTION_REQUIRED",
        "PROVIDER_BACKOFF_PENDING", "PROVIDER_BACKOFF_EXHAUSTED",
    ):
        return replace(hint, message="Increase max_attempts for the exhausted step in the TOML configuration "
                       "before retrying. The failed coding attempt and partial edits are retained.")
    if code == "BASE_RECONCILIATION_REPLAN_BLOCKED" and hint.action == "plan":
        return replace(hint, message="The base is already prepared. " + hint.message)
    if requested == "base" and hint.action == "plan":
        # A plain prompt would continue on the old base after a refused admission.
        message = ("Increase max_attempts for the exhausted step" if code == "MAX_ATTEMPTS_REACHED"
                   else "Resolve the reported checkpoint or evidence error")
        return manual(code, message + " before retrying the same --reconcile-base command.", hint.pid, hint.stage)
    if code == "MAX_ATTEMPTS_REACHED" and (requested == "base" or hint.code == "BASE_RECONCILIATION_PREPARED"):
        return replace(hint, message="Increase max_attempts for the exhausted step and retry the same command; "
                       "the original worktree and attempts are retained.")
    if code == "BASE_RECONCILIATION_ALREADY_ADMITTED_USE_RUN":
        return replace(hint, action="run", message="The base reconciliation is already admitted; continue with grind run.")
    if code.startswith("BASE_RECONCILIATION_") and code != base_reconciliation.STOP:
        return manual(code, "Reconcile the reported base/PR/worktree evidence; do not reset or force-push.",
                      hint.pid, hint.stage)
    if code.startswith("BUDGET_RECOVERY_"):
        return manual(code, "Budget recovery evidence could not be verified; reconcile the reported cause.", hint.pid, hint.stage)
    if code.startswith("RECOVERY_") and code != "RECOVERY_REQUIRED":
        return manual(code, "A recovery safety check refused execution. Resolve the reported evidence conflict.",
                      hint.pid, hint.stage)
    if requested in ("plan", "ci"):
        if requested == "plan" and hint.action == "coding":
            requested = "coding"
        if code in ("RESUME_OTHER_PR_ACTIVE", "CI_RESUME_OTHER_PR_ACTIVE"):
            return replace(hint, message="Another PR requires attention before this continuation. " + hint.message)
        if hint.action != requested and hint.action in ("plan", "ci", "run", "wait", "budget", "coding", "base"):
            return replace(hint, message="The requested resume mode does not match the saved checkpoint. " + hint.message)
        if code.startswith(("RESUME_", "CI_RESUME_", "PROMPT_", "PUBLISH_", "SCOPE_", "MAX_ATTEMPTS_")):
            return manual(code, "The requested continuation was refused. Resolve the reported cause before retrying.",
                          hint.pid, hint.stage)
    if code in ("PR_SELECTION_CONFLICT", "RECOVERY_REQUIRED"):
        return replace(hint, message="Explicit PR selection conflicts with existing work. " + hint.message)
    if code == "ADAPTER_PREFLIGHT_FAILED":
        return replace(hint, message="Correct the reported adapter preflight failure first. " + hint.message)
    if code == "OPERATOR_RESUME_REQUIRED":
        return hint
    if hint.action == "run" and requested == "run":
        return manual(code, "Correct the reported execution error before restarting; inspect the saved state.",
                      hint.pid, hint.stage)
    return hint
