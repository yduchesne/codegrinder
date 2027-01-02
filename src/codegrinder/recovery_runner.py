"""Fail-closed restart reconciliation for durable Codegrinder attempts.

This controller helper never restarts a coding worker based solely on the
workflow stage. It verifies process identity, worktree fingerprints, unique
attempt artifacts and, for published work, the GitHub PR before advancing.
"""
from __future__ import annotations

import json
import re
import subprocess
from dataclasses import asdict
from pathlib import Path
from typing import Any, NoReturn

from .interfaces import CodingResult
from . import (
    attempt_observation, base_reconciliation, blocker_handler, coding_recovery, config_history, hosted_ci, merge_execution,
    parallel_review, protocol_retry, provider_backoff, publication, verification_recovery, roadmap_suspension,
)
from .coding_reports import CodingReportError, verified_report
from .fixture_coding import cleaned_pre_admission_retry
from . import fixture_selection
from .fixture_lifecycle import (
    SCHEMA_V2, FixtureLifecycleError, FixturePhase, FixtureRecovery,
)
from .fixture_verify import PENDING_KEY, FixtureVerifyError, classify_check_artifact
from .fixture_workflow import (
    CLAIM_KEY, RECOVERY_KEY, audit_is_lag_compatible, correlate_v2_operation,
    persist_launch_binding, validate_cleaned_operation,
)
from .step_results import StepResult, StepExecutionError
from .prompt_artifacts import PromptArtifactError, read_snapshot, validate_prompt_input
from .preflight import preflight_failure_reason, safe_preflight_code
from .selection import roadmap_hold_reason
from .recovery import (
    RecoveryError, preflight_retry_candidate, process_status, validate_attempt, worktree_snapshot,
    verification_retry_candidate, publication_recovery_candidate, initial_publication_retry_candidate,
    incomplete_check_index,
)


def _leading_stop_code(reason: object) -> str | None:
    if not isinstance(reason, str):
        return None
    text = reason
    for prefix in ("StepExecutionError: ", "FixturePreparationError: ", "StopWorkflow: "):
        if text.startswith(prefix):
            text = text.removeprefix(prefix)
    match = re.match(r"^([A-Z][A-Z0-9_]{2,79})(?=[:;\s]|$)", text)
    return match.group(1) if match else None


class RecoveryCoordinator:
    def __init__(self, orchestrator: Any):
        self.c = orchestrator

    def block(self, pid: str, code: str) -> NoReturn:
        from .engine import StopWorkflow
        record = self.c.entry(pid)["execution"]
        record["recovery"] = {"decision": "MANUAL_REQUIRED", "reason": code}
        self.c._save_attempt(pid)
        self.c.logs.emit("RECOVERY_BLOCKED", pr_id=pid, step=record["stage"],
                         state=self.c.entry(pid)["stage"], disposition="FAILED",
                         level="ERROR", error_code=code,
                         execution_status="FAILED", failure_category="RECOVERY")
        raise StopWorkflow(f"{code}: {pid} requires manual reconciliation")

    def resolved(self, pid: str, decision: str, *, retry: bool) -> None:
        record = self.c.entry(pid)["execution"]
        prior = record.get("step_result")
        if prior is not None:
            try:
                result = StepResult(**prior)
            except (TypeError, ValueError):
                self.block(pid, "RECOVERY_STEP_RESULT_INVALID")
            if result.attempt_id != record["id"] or result.stage != record["stage"]:
                self.block(pid, "RECOVERY_STEP_RESULT_MISMATCH")
        else:
            # Recovery itself is not an agent verdict. An interrupted invocation
            # has no meaningful functional result unless terminal stage-specific
            # evidence proves that it completed.
            stage = record["stage"]
            success = decision in {
                "COMMITTED_TRANSITION_RECONCILED", "CODING_RESULT_RECONCILED",
                "PUBLISHED_PR_RECONCILED",
            } and not (
                stage in {"CODE", "CODE_FIXUP"} and self.c.entry(pid)["stage"] == "REPLAN"
            )
            if success:
                next_stage = self.c.entry(pid)["stage"]
                mapping = {
                    "PLAN": ("POSITIVE", "READY"),
                    "REPLAN": ("POSITIVE", "READY"),
                    "CODE": ("POSITIVE", "COMPLETED"),
                    "CODE_FIXUP": ("POSITIVE", "COMPLETED"),
                    "VERIFY": ("NEGATIVE", "CHECKS_FAILED") if next_stage == "REPLAN"
                              else ("POSITIVE", "CHECKS_PASSED"),
                    "REVIEW": ("NEGATIVE", "CHANGES_REQUIRED") if next_stage == "REPLAN"
                              else ("POSITIVE", "PASS"),
                    "PUBLISH": ("POSITIVE", "PUBLISHED"),
                    "WAIT_CI": ("NEGATIVE", "CI_FAILED") if next_stage == "REPLAN"
                               else ("POSITIVE", "CI_PASSED"),
                    "WAIT_MERGE": ("POSITIVE", "MERGED"),
                }
                outcome, verdict = mapping[stage]
                self.c._record_step_result(
                    pid, stage=stage, outcome=outcome, verdict=verdict,
                )
            else:
                self.c._record_step_result(
                    pid, stage=stage, execution_status="INTERRUPTED",
                    failure_category="RECOVERY", error_code=decision,
                )
        record["recovery"] = {"decision": decision}
        self.c._finish_attempt(pid, "INTERRUPTED" if retry else "RECOVERED", decision)

    def snapshot(self, pid: str) -> dict:
        from .engine import git, StopWorkflow
        wt = self.c.wt(pid)
        if not (wt / ".git").exists():
            self.block(pid, "RECOVERY_WORKTREE_MISSING")
        try:
            return worktree_snapshot(wt, git)
        except (RecoveryError, OSError, ValueError, StopWorkflow):
            self.block(pid, "RECOVERY_WORKTREE_UNREADABLE")

    def completed_coding(self, pid: str, record: dict) -> CodingResult | None:
        from .engine import load_json
        data = record.get("result")
        if data is None:
            history = self.c.entry(pid).get("coding_results", [])
            if not isinstance(history, list):
                self.block(pid, "RECOVERY_RESULT_HISTORY_INVALID")
            matches = [
                item for item in history if isinstance(item, dict)
                and item.get("attempt_id") == record["id"]
            ]
            if len(matches) > 1:
                self.block(pid, "RECOVERY_RESULT_AMBIGUOUS")
            if len(matches) == 1:
                data = matches[0]
        if data is None:
            phase = "code" if record["stage"] == "CODE" else "fixup"
            number = self.c.entry(pid).get("fixups", 0)
            path = self.c.artifact(pid) / f"{phase}-{number}-{record['id']}.result.json"
            if not path.exists():
                return None
            try:
                if path.stat().st_size > 32768:
                    self.block(pid, "RECOVERY_RESULT_TOO_LARGE")
                data = load_json(path)
            except (OSError, ValueError, TypeError):
                self.block(pid, "RECOVERY_RESULT_INVALID")
        if not isinstance(data, dict):
            self.block(pid, "RECOVERY_RESULT_INVALID")
        try:
            result = CodingResult(**data)
        except (TypeError, ValueError):
            self.block(pid, "RECOVERY_RESULT_INVALID")
        try:
            if not config_history.verify_live_admission(self.c, pid, record):
                self.block(pid, "RECOVERY_ROUTING_EVIDENCE_MISMATCH")
            code_agent = config_history.historical_agent(self.c.state, record, "code")
            routed = config_history.routed_attempt(self.c.state, record)
        except ValueError:
            self.block(pid, "RECOVERY_ROUTING_EVIDENCE_MISMATCH")
        phase = "code" if record["stage"] == "CODE" else "fixup"
        if (result.attempt_id != record["id"] or result.pr_id != pid or
                result.phase != phase or result.status != "COMPLETED" or
                result.exit_code != 0 or result.event_count < 1 or
                result.model != code_agent.get("model") or
                ((routed or code_agent.get("adapter") in ("pi", "codex")) and
                 result.adapter != code_agent.get("adapter"))):
            self.block(pid, "RECOVERY_RESULT_MISMATCH")
        try:
            verified_report(
                result, self.c.artifact(pid), pr_id=pid, phase=phase,
                fixup_number=self.c.entry(pid).get("fixups", 0),
                attempt_id=record["id"],
            )
        except CodingReportError:
            self.block(pid, "RECOVERY_CODING_REPORT_INVALID")
        return result

    def confirmed_publication(self, pr: dict, record: dict) -> tuple[dict, str]:
        """Read-only proof shared by failed and interrupted publication."""
        from .engine import git, run, modified_paths, validate_paths, StopWorkflow
        pid = pr["id"]
        ent = self.c.entry(pid)
        wt = self.c.wt(pid)
        if base_reconciliation.publication_candidate(record):
            return base_reconciliation.complete_publication(self.c, pr, record)
        sha, previous = publication.prove_publication(self.c, pr, record, git_fn=git)
        validate_paths(modified_paths(wt, self.c.config["base_branch"]), pr["allowed_paths"])
        intent = record.get("publication") or {}
        number = ent.get("pr_number") or intent.get("pr_number")
        url = ent.get("pr_url") or intent.get("pr_url")
        if (number is not None or url is not None or ent.get("published_head") is not None) and (
                type(number) is not int or number < 1 or not isinstance(url, str)):
            raise StopWorkflow("RECOVERY_PUBLISH_PRIOR_IDENTITY_INVALID")
        info = publication.confirm(
            wt, sha=sha, branch=self.c._branch(pid), base=self.c.config["base_branch"],
            number=number, url=url, prior_head=previous, git_fn=git, run_fn=run,
        )
        if worktree_snapshot(wt, git)["dirty"]:
            raise StopWorkflow("RECOVERY_PUBLISH_WORKTREE_CHANGED")
        return info, sha

    def reconcile_publish(self, pid: str) -> None:
        """Adopt an existing confirmed PR, never repeat an uncertain mutation."""
        from .engine import StopWorkflow
        ent = self.c.entry(pid)
        record = ent["execution"]
        pr = next(item for item in self.c.config["prs"] if item["id"] == pid)
        try:
            info, sha = self.confirmed_publication(pr, record)
        except (publication.PublicationError, RecoveryError, PromptArtifactError,
                OSError, ValueError, TypeError, KeyError, StopWorkflow) as exc:
            # Preserve precise safe publication reason for the operator.
            code = str(exc).split(":", 1)[0]
            if not re.fullmatch(r"[A-Z][A-Z0-9_]{1,79}", code):
                code = "PUBLISH_EVIDENCE_UNAVAILABLE"
            self.block(pid, "RECOVERY_" + code)
        ent.update({"pr_number": info["number"], "pr_url": info["url"], "published_head": sha})
        base_reconciliation.finish(self.c, pid, sha)
        if ent["stage"] != "REVIEW":
            ent.pop("hosted_ci", None)
            ent.pop("review_observation", None)
            ent.pop("accepted_head", None)
            self.c.transition(pid, "REVIEW", "recovered confirmed published PR")
        else:
            self.c.save()

    def recover_failed_publication(self, pr: dict, record: dict) -> None:
        """Adopt a completed legacy/new failed publication; preserve FAILED audit."""
        from .engine import StopWorkflow
        pid = pr["id"]
        ent = self.c.entry(pid)
        attempt_id = record.get("id")

        def refuse(code: str) -> NoReturn:
            self.c.logs.emit("RECOVERY_BLOCKED", pr_id=pid, step="publish",
                             state=ent["stage"], disposition="FAILED", level="ERROR", error_code=code)
            raise StopWorkflow(f"{code}: {pid} requires manual publication reconciliation")

        counter = ent.get("attempt_counter")
        if (type(counter) is not int or counter < 1
                or attempt_id != f"{pid}-{counter:08d}" or record.get("pr_id") != pid
                or record.get("stage_after") != "PUBLISH"
                or record.get("launch_state") != "NOT_STARTED"
                or not {"process", "result", "recovery"}.issubset(record)
                or any(record.get(key) is not None for key in ("process", "result", "recovery"))
                or any(key in record for key in ("attempt_budget", "prompt_input", "selected_adapter"))):
            refuse("RECOVERY_PUBLISH_ATTEMPT_INVALID")
        try:
            audited = publication.read_audit(self.c, pid, attempt_id)
            step = StepResult(**record["step_result"])
        except (publication.PublicationError, PromptArtifactError, OSError, ValueError, TypeError, KeyError):
            refuse("RECOVERY_PUBLISH_AUDIT_INVALID")
        if audited != record:
            refuse("RECOVERY_PUBLISH_AUDIT_MISMATCH")
        history = ent.get("step_results")
        admissions = ent.get("step_attempt_admissions")
        if (step.stage != "PUBLISH" or step.step != "publish" or step.attempt_id != attempt_id
                or step.execution_status != "FAILED" or step.error_code != record["reason_code"]
                or ent.get("last_step_result") != record["step_result"]
                or not isinstance(history, list) or any(not isinstance(x, dict) for x in history)
                or [x for x in history if x.get("attempt_id") == attempt_id] != [record["step_result"]]
                or not isinstance(admissions, list)
                or any(not isinstance(x, dict) or x.get("attempt_id") == attempt_id for x in admissions)):
            refuse("RECOVERY_PUBLISH_RESULT_INVALID")
        transitions = ent.get("history")
        last = transitions[-1] if isinstance(transitions, list) and transitions else None
        if ent["stage"] == "STOPPED":
            reason = ent.get("stopped_reason")
            if (not isinstance(last, dict) or last.get("from") != "PUBLISH" or last.get("to") != "STOPPED"
                    or last.get("reason") != reason or not isinstance(reason, str)
                    or reason.removeprefix("StopWorkflow: ").split(":", 1)[0] != record["reason_code"]):
                refuse("RECOVERY_PUBLISH_STOP_UNPROVEN")
        elif ent["stage"] != "PUBLISH" or ent.get("stopped_reason") is not None:
            refuse("RECOVERY_PUBLISH_STOP_UNPROVEN")
        if initial_publication_retry_candidate(ent):
            # The former lookup rejected historical CLOSED rows before
            # staging or pushing. Re-admit only the exact verified candidate
            # and only if the live branch is absent and its PR history is
            # exclusively closed/unmerged. The normal PUBLISH owns all
            # mutations and repeats identity/scope checks.
            from .engine import git, run
            try:
                wt = self.c.wt(pid)
                branch = self.c._branch(pid)
                base = self.c.config["base_branch"]
                if (wt.resolve() != wt or not (wt / ".git").exists()
                        or git(wt, "branch", "--show-current") != branch):
                    raise publication.PublicationError("PUBLISH_WORKTREE_INVALID")
                verify_id, baseline = publication.verified_baseline(self.c, pr, record)
                if worktree_snapshot(wt, git) != baseline:
                    raise publication.PublicationError("PUBLISH_VERIFIED_CANDIDATE_CHANGED")
                repository = publication.origin_repository(wt, git)
                observed = publication.lookup_pr(wt, branch, repository, run)
                if (not publication.closed_history_reusable(observed, branch=branch, base=base)
                        or publication.remote_head(wt, branch, git) is not None):
                    raise publication.PublicationError("PUBLISH_CLOSED_HISTORY_CONFLICT")
                if worktree_snapshot(wt, git) != baseline:
                    raise publication.PublicationError("PUBLISH_VERIFIED_CANDIDATE_CHANGED")
            except (publication.PublicationError, RecoveryError, PromptArtifactError,
                    OSError, ValueError, TypeError, KeyError, StopWorkflow, subprocess.TimeoutExpired) as exc:
                code = str(exc).split(":", 1)[0]
                if not re.fullmatch(r"[A-Z][A-Z0-9_]{1,79}", code):
                    code = "PUBLISH_EVIDENCE_UNAVAILABLE"
                refuse("RECOVERY_" + code)
            ent["initial_publication_reconciliation"] = {
                "attempt_id": attempt_id, "verify_attempt": verify_id,
                "prior_closed_pr": observed["number"], "branch": branch, "base": base,
            }
            if ent["stage"] == "STOPPED":
                ent.pop("stopped_reason", None)
                self.c.transition(pid, "PUBLISH", f"RECOVERY_PUBLISH_CLOSED_HISTORY: {attempt_id}")
            else:
                self.c.save()
            self.c._failed_attempt_retries[pid] = attempt_id
            self.c.logs.emit("RECOVERY_PUBLISH_CLOSED_HISTORY", pr_id=pid, step="publish",
                             state="PUBLISH", disposition="SUCCEEDED")
            return
        try:
            info, sha = self.confirmed_publication(pr, record)
        except (publication.PublicationError, RecoveryError, PromptArtifactError,
                OSError, ValueError, TypeError, KeyError, StopWorkflow) as exc:
            code = str(exc).split(":", 1)[0]
            if not re.fullmatch(r"[A-Z][A-Z0-9_]{1,79}", code):
                code = "PUBLISH_EVIDENCE_UNAVAILABLE"
            refuse("RECOVERY_" + code)
        # One atomic state transition. Preserve the exact historical failed
        # attempt and step result; the reconciliation is a separate fact.
        ent["publication_reconciliation"] = {
            "attempt_id": attempt_id, "previous_head": ent.get("published_head"),
            "head": sha, "pr_number": info["number"], "verify_attempt": ent.get("latest_verify_attempt"),
        }
        ent.update({"pr_number": info["number"], "pr_url": info["url"], "published_head": sha})
        base_reconciliation.finish(self.c, pid, sha)
        ent.pop("stopped_reason", None)
        ent.pop("hosted_ci", None)
        ent.pop("review_observation", None)
        ent.pop("accepted_head", None)
        self.c.transition(pid, "REVIEW", f"RECOVERY_PUBLISH_RECONCILED: {attempt_id}")
        self.c.logs.emit("RECOVERY_PUBLISH_RECONCILED", pr_id=pid, step="publish",
                         state="REVIEW", disposition="SUCCEEDED")

    def _changed_stage(self, pid: str, record: dict, stage: str) -> None:
        ent = self.c.entry(pid)
        previous = record["stage"]
        allowed = {
            "PLAN": {"CODE"}, "REPLAN": {"CODE_FIXUP"},
            "CODE": {"VERIFY", "REPLAN"}, "CODE_FIXUP": {"VERIFY", "REPLAN"},
            "VERIFY": {"PUBLISH", "REPLAN"},
            "PUBLISH": {"WAIT_CI", "REVIEW"}, "WAIT_CI": {"REVIEW", "REPLAN", "WAIT_MERGE"},
            "REVIEW": {"WAIT_CI", "WAIT_MERGE", "REPLAN"},
            "WAIT_MERGE": {"DONE"},
        }
        if stage not in allowed.get(previous, set()):
            self.block(pid, "RECOVERY_STAGE_CONFLICT")
        if previous in {"PLAN", "REPLAN", "CODE", "CODE_FIXUP", "VERIFY", "WAIT_CI", "REVIEW"}:
            snapshot = self.snapshot(pid)
            baseline = record.get("baseline")
            if not isinstance(baseline, dict) or snapshot["head"] != baseline.get("head"):
                self.block(pid, "RECOVERY_TRANSITION_HEAD_CHANGED")
            if previous in {"PLAN", "REPLAN", "VERIFY", "WAIT_CI", "REVIEW"} and (
                snapshot["dirty"] != baseline.get("dirty")
                or snapshot["fingerprint"] != baseline.get("fingerprint")
            ):
                self.block(pid, "RECOVERY_TRANSITION_WORKTREE_CHANGED")
            if previous in {"CODE", "CODE_FIXUP"}:
                from .engine import validate_paths, StopWorkflow
                pr = next(item for item in self.c.config["prs"] if item["id"] == pid)
                try:
                    validate_paths(
                        base_reconciliation.modified_paths(self.c, pid, self.c.wt(pid)),
                        pr["allowed_paths"],
                    )
                except StopWorkflow:
                    self.block(pid, "RECOVERY_SCOPE_VIOLATION")
        if previous in {"PLAN", "REPLAN"}:
            filename = "plan.md" if previous == "PLAN" else f"plan-fixup-{ent['fixups']}.md"
            path = self.c.artifact(pid) / filename
            if ent.get("active_plan") != filename or not path.is_file():
                self.block(pid, "RECOVERY_PLAN_EVIDENCE_MISSING")
            # Recovered transitions must prove the same pinned plan bytes.
            from .engine import StopWorkflow
            try:
                _, text = self.c._active_plan(pid)
            except (StopWorkflow, PromptArtifactError):
                self.block(pid, "RECOVERY_PLAN_EVIDENCE_INVALID")
            if len(text) < 300 or not all(
                heading in text for heading in (
                    "## Scope", "## Steps", "## Tests",
                    "## Decision Matrix", "## Stop Conditions",
                )
            ):
                self.block(pid, "RECOVERY_PLAN_EVIDENCE_INVALID")
        if previous in {"CODE", "CODE_FIXUP"}:
            self._require_fixture_cleaned(pid, record)
            if stage == "VERIFY":
                result = self.completed_coding(pid, record)
                if result is None:
                    self.block(pid, "RECOVERY_CODING_EVIDENCE_MISSING")
                ent.pop("provider_backoff", None)
                ent["latest_coding_attempt"] = record["id"]
                if not any(
                    item.get("attempt_id") == record["id"]
                    for item in ent.get("coding_results", [])
                ):
                    ent.setdefault("coding_results", []).append(asdict(result))
                self.c.save()
            elif not ent.get("active_feedback"):
                self.block(pid, "RECOVERY_CONTINUATION_FEEDBACK_MISSING")
        if previous == "VERIFY":
            pr = next(item for item in self.c.config["prs"] if item["id"] == pid)
            if self._fixture_verify_linked(pid, pr, record):
                self._require_fixture_cleaned(pid, record)
                self._validate_pending_changed_verify(pr, record, ent)
        if previous == "PUBLISH":
            if not ent.get("pr_number") or not ent.get("published_head"):
                self.block(pid, "RECOVERY_PUBLISH_EVIDENCE_MISSING")
            self.reconcile_publish(pid)
        if previous == "WAIT_CI":
            from .engine import StopWorkflow
            try:
                hosted_ci.validate_transition(self.c, pid, record, stage)
            except (ValueError, OSError, RuntimeError, KeyError, TypeError, StopWorkflow):
                self.block(pid, "RECOVERY_CI_EVIDENCE_INVALID")
        if previous == "REVIEW":
            if stage == "WAIT_CI":
                from .engine import StopWorkflow
                try:
                    parallel_review.validate_review_transition(self.c, pid, record)
                except (ValueError, OSError, RuntimeError, KeyError, TypeError, StopWorkflow):
                    self.block(pid, "RECOVERY_REVIEW_EVIDENCE_INVALID")
            if stage == "WAIT_MERGE" and not ent.get("accepted_head"):
                self.block(pid, "RECOVERY_REVIEW_EVIDENCE_MISSING")
            if stage == "REPLAN" and not ent.get("active_feedback"):
                self.block(pid, "RECOVERY_REVIEW_EVIDENCE_MISSING")
        if stage == "REPLAN":
            from .engine import StopWorkflow
            try:
                feedback_name = ent.get("active_feedback")
                if feedback_name != f"feedback-{ent.get('fixups')}.json":
                    self.block(pid, "RECOVERY_FEEDBACK_EVIDENCE_INVALID")
                self.c._load_feedback(pid, ent["fixups"], role="current_feedback")
            except (StopWorkflow, PromptArtifactError, TypeError):
                self.block(pid, "RECOVERY_FEEDBACK_EVIDENCE_INVALID")
        if previous == "WAIT_MERGE" and not (ent.get("merged_at") and ent.get("merge_commit")):
            self.block(pid, "RECOVERY_MERGE_EVIDENCE_MISSING")
        self.resolved(pid, "COMMITTED_TRANSITION_RECONCILED", retry=False)

    def _same_stage(self, pr: dict, record: dict) -> None:
        from .engine import validate_paths, StopWorkflow
        pid = pr["id"]
        original = record["stage"]
        baseline = record.get("baseline")
        if baseline is None:
            if record.get("launch_state") != "NOT_STARTED":
                self.block(pid, "RECOVERY_BASELINE_UNKNOWN")
            self.resolved(pid, "PREPARATION_RETRY", retry=True)
            return
        current = self.snapshot(pid)
        if current["head"] != baseline.get("head") and original != "PUBLISH":
            self.block(pid, "RECOVERY_HEAD_CHANGED")
        if original in {"CODE", "CODE_FIXUP"}:
            self._require_fixture_cleaned(pid, record)
            result = self.completed_coding(pid, record)
            if result is not None:
                if current["head"] != baseline.get("head"):
                    self.block(pid, "RECOVERY_CODING_HEAD_CHANGED")
                try:
                    validate_paths(
                        base_reconciliation.modified_paths(self.c, pid, self.c.wt(pid)),
                        pr["allowed_paths"],
                    )
                except StopWorkflow:
                    self.block(pid, "RECOVERY_SCOPE_VIOLATION")
                ent = self.c.entry(pid)
                ent.pop("provider_backoff", None)
                ent["latest_coding_attempt"] = record["id"]
                if not any(item.get("attempt_id") == record["id"]
                           for item in ent.get("coding_results", [])):
                    ent.setdefault("coding_results", []).append(asdict(result))
                    self.c.save()
                self.c.transition(pid, "VERIFY", "recovered completed coding result")
                self.resolved(pid, "CODING_RESULT_RECONCILED", retry=False)
                return
            if record.get("launch_state") == "NOT_STARTED" and current == baseline:
                self.resolved(pid, "CODING_NOT_LAUNCHED_RETRY", retry=True)
                return
            if record.get("process") is None:
                self.block(pid, "RECOVERY_CODING_PROCESS_UNKNOWN")
            if (current["dirty"] == baseline.get("dirty") and
                    current["fingerprint"] == baseline.get("fingerprint")):
                self.block(pid, "RECOVERY_CODING_OUTCOME_UNKNOWN")
            try:
                validate_paths(
                    base_reconciliation.modified_paths(self.c, pid, self.c.wt(pid)),
                    pr["allowed_paths"],
                )
            except StopWorkflow:
                self.block(pid, "RECOVERY_SCOPE_VIOLATION")
            self.c._start_replan(
                pid, source="interrupted_coding",
                summary=f"Interrupted {original} attempt {record['id']}; partial edits preserved",
                findings=[{
                    "id": "RECOVERY-001", "severity": "high", "file": "<worktree>",
                    "description": "Coding process exited without a valid terminal result. "
                                   "The worktree differs from its recorded baseline.",
                    "required_fix": "Inspect the partial edits and produce a bounded "
                                    "continuation plan, with tests and stop conditions.",
                }],
            )
            self.resolved(pid, "PARTIAL_CODING_REPLAN", retry=False)
            return
        if original in {"PLAN", "REPLAN", "REVIEW", "VERIFY", "BLOCKER"}:
            if (current["fingerprint"] != baseline.get("fingerprint")
                    or current["dirty"] != baseline.get("dirty")):
                self.block(pid, "RECOVERY_WORKTREE_CHANGED")
            if original == "VERIFY" and self._fixture_verify_linked(pid, pr, record):
                self._same_stage_verify_fixture(pr, record)
                return
            if original in {"PLAN", "REVIEW"} and current["dirty"]:
                self.block(pid, "RECOVERY_READONLY_STEP_DIRTY")
            if record.get("launch_state") in {"LAUNCHING", "LAUNCHED"} and record.get("process") is None:
                self.block(pid, "RECOVERY_AGENT_PROCESS_UNKNOWN")
            if original == "REVIEW" and record.get("review_observation") is not None:
                try:
                    parallel_review.commit_review(self.c, pid, record)
                except (ValueError, OSError, RuntimeError, KeyError, TypeError, StopWorkflow):
                    self.block(pid, "RECOVERY_REVIEW_EVIDENCE_INVALID")
                self.resolved(pid, "COMMITTED_TRANSITION_RECONCILED", retry=False)
                return
            try:
                if blocker_handler.recover_completed(self.c, pid, record):
                    return
            except (RecoveryError, ValueError, OSError, RuntimeError):
                self.block(pid, "RECOVERY_BLOCKER_EVIDENCE_INVALID")
            self.resolved(pid, "SAFE_STEP_RETRY", retry=True)
            return
        if original == "PUBLISH":
            if (base_reconciliation.KEY in self.c.entry(pid) and record.get("publication") is None):
                # The verified index is already staged; no commit/ref/push can
                # have occurred before the reconciliation publication intent.
                if current != baseline:
                    self.block(pid, "RECOVERY_BASE_RECONCILIATION_CANDIDATE_CHANGED")
                try:
                    publication.verified_baseline(self.c, pr, record)
                    base_reconciliation.check_candidate(self.c, pid, self.c.wt(pid), resolved=True)
                except (ValueError, OSError, RuntimeError, StopWorkflow):
                    self.block(pid, "RECOVERY_BASE_RECONCILIATION_VERIFY_INVALID")
                self.resolved(pid, "BASE_RECONCILIATION_PUBLISH_RETRY", retry=True)
                return
            self.reconcile_publish(pid)
            self.resolved(pid, "PUBLISHED_PR_RECONCILED", retry=False)
            return
        if original == "WAIT_CI":
            if current != baseline or current["dirty"] or record.get("launch_state") != "NOT_STARTED":
                self.block(pid, "RECOVERY_CI_WORKTREE_CHANGED")
            from .engine import OutcomeBlocked
            if record.get("rejected_ci") is not None:
                try:
                    repo, head = hosted_ci._identity(self.c, pid, self.c.wt(pid))
                    decision = parallel_review.current_decision(self.c, pid, head)
                    if decision is None or decision["verdict"] != "CHANGES_REQUIRED":
                        raise ValueError("CI_REVIEW_QUALIFICATION_INVALID")
                    parallel_review.rejected_review(self.c, pr, self.c.wt(pid), repo, head, decision)
                except OutcomeBlocked as exc:
                    self.c._finish_attempt(pid, "SUCCEEDED")
                    self.c.stop(pid, str(exc), blocked=True)
                    return
                except (ValueError, OSError, RuntimeError, KeyError, TypeError, StopWorkflow):
                    self.block(pid, "RECOVERY_CI_EVIDENCE_INVALID")
                self.resolved(pid, "COMMITTED_TRANSITION_RECONCILED", retry=False)
                return
            try:
                if hosted_ci.recover_failed_poll(self.c, pr, self.c.wt(pid), record):
                    self.resolved(pid, "COMMITTED_TRANSITION_RECONCILED", retry=False)
                    return
            except OutcomeBlocked as exc:
                self.c._finish_attempt(pid, "SUCCEEDED")
                self.c.stop(pid, str(exc), blocked=True)
                return
            except (ValueError, OSError, RuntimeError, KeyError, TypeError, StopWorkflow):
                self.block(pid, "RECOVERY_CI_EVIDENCE_INVALID")
            self.resolved(pid, "CI_QUERY_RETRY", retry=True)
            return
        if original == "WAIT_MERGE":
            if record.get("merge_intent") is not None:
                try:
                    merge_execution.validate_candidate(self.c, pr, record)
                except (ValueError, OSError, RuntimeError, KeyError, TypeError):
                    self.block(pid, "RECOVERY_MERGE_EVIDENCE_INVALID")
            self.resolved(pid, "MERGE_QUERY_RETRY", retry=True)
            return
        self.block(pid, "RECOVERY_UNSUPPORTED_STAGE")

    def retry_failed_stage(self, pr: dict, record: dict, *, verify_correction: bool = False,
                           verify_source: dict | None = None, proof_only: bool = False,
                           verify_refresh: dict | None = None) -> None:
        """Retry unlaunched preflight or completed nonzero deterministic checks.

        The old FAILED result remains historical truth. A crash after the
        restored stage is saved but before a fresh attempt is admitted must
        repeat these checks. Authorization is in-memory, not a durable bypass.
        """
        from .engine import StopWorkflow, git, validate_plan
        pid = pr["id"]
        entry = self.c.entry(pid)
        stage = record.get("stage")
        attempt_id = record.get("id")
        steps = {"PLAN": "plan", "REPLAN": "plan", "CODE": "code",
                 "CODE_FIXUP": "code", "REVIEW": "review", "BLOCKER": "blocker"}
        if verify_correction:
            entry = verification_recovery.source_view(entry)
            if not verification_recovery.operator_candidate(entry):
                raise StopWorkflow("RESUME_VERIFY_STOP_INVALID")
        if verify_source is not None:
            entry = verify_source
            if not verification_recovery.blocker_source(record) or entry.get("execution") != record:
                raise StopWorkflow("VERIFY_BLOCKER_SOURCE_INVALID")
        verify_retry = verification_retry_candidate(entry)
        incomplete = incomplete_check_index(entry) if verify_retry else None
        retry_code = record["reason_code"]
        timed_out = incomplete is not None and retry_code == "VERIFY_CHECK_TIMEOUT"
        retry_event = "RECOVERY_VERIFY_RETRY" if verify_retry else "RECOVERY_PREFLIGHT_RETRY"

        def refuse(code: str) -> NoReturn:
            if verify_retry:
                code = code.replace("RECOVERY_PREFLIGHT_", "RECOVERY_VERIFY_", 1)
            # Do not overwrite the failed attempt to explain why it is unsafe.
            self.c.logs.emit("RECOVERY_BLOCKED", pr_id=pid, state=entry["stage"],
                             disposition="FAILED", level="ERROR", error_code=code)
            raise StopWorkflow(f"{code}: {pid}; failed-stage retry requires manual reconciliation")

        counter = entry.get("attempt_counter")
        if ((stage not in steps and not verify_retry) or type(counter) is not int or counter < 1
                or attempt_id != f"{pid}-{counter:08d}" or record.get("pr_id") != pid
                or record.get("stage_after") != stage
                or record.get("launch_state") != ("LAUNCHED" if timed_out else "NOT_STARTED")
                or not {"process", "result", "recovery"}.issubset(record)
                or (record.get("process") is not None) != timed_out or record.get("result") is not None
                or record.get("recovery") is not None
                or any(key in record for key in ("attempt_budget", "selected_adapter",
                                                 "matched_from_attempt", "prompt_input",
                                                 "prompt_provenance_version"))):
            refuse("RECOVERY_PREFLIGHT_LAUNCH_UNPROVEN")
        # An operator stop/hold is not automatically converted into a retry.
        history = entry.get("history")
        if not isinstance(history, list) or any(not isinstance(event, dict) for event in history):
            refuse("RECOVERY_PREFLIGHT_STOP_UNPROVEN")
        if entry.get("stage") == "STOPPED":
            last = history[-1] if history else None
            if (not isinstance(last, dict) or last.get("from") != stage
                    or last.get("to") != "STOPPED"
                    or last.get("reason") != entry.get("stopped_reason")):
                refuse("RECOVERY_PREFLIGHT_STOP_UNPROVEN")
            if verify_retry:
                reason = last.get("reason")
                if (not isinstance(reason, str)
                        or reason.removeprefix("StepExecutionError: ").split(":", 1)[0] != retry_code):
                    refuse("RECOVERY_PREFLIGHT_STOP_UNPROVEN")
            elif (preflight_failure_reason(last.get("reason")) is None
                    or ("preflight_reason" in record and
                        record["preflight_reason"] != preflight_failure_reason(last.get("reason")))):
                refuse("RECOVERY_PREFLIGHT_STOP_UNPROVEN")
        elif entry.get("stage") != stage or entry.get("stopped_reason") is not None:
            refuse("RECOVERY_PREFLIGHT_STOP_UNPROVEN")
        if ("preflight_reason" in record and
                safe_preflight_code(record["preflight_reason"]) != record["preflight_reason"]):
            refuse("RECOVERY_PREFLIGHT_STOP_UNPROVEN")
        # Require the full failed record, not merely its ID or stage, to agree.
        audit = self.c._attempt_path(pid, attempt_id)
        try:
            if audit.resolve() != audit:
                refuse("RECOVERY_PREFLIGHT_AUDIT_INVALID")
            audited = json.loads(read_snapshot(audit, limit=1024 * 1024))
        except (PromptArtifactError, OSError, ValueError, RuntimeError):
            refuse("RECOVERY_PREFLIGHT_AUDIT_INVALID")
        if audited != record:
            refuse("RECOVERY_PREFLIGHT_AUDIT_MISMATCH")
        try:
            result = StepResult(**record["step_result"])
        except (KeyError, TypeError, ValueError):
            refuse("RECOVERY_PREFLIGHT_RESULT_INVALID")
        history_results = entry.get("step_results")
        if (result.stage != stage or result.step != ("verify" if verify_retry else steps[stage])
                or result.attempt_id != attempt_id or result.execution_status != "FAILED"
                or result.error_code != retry_code
                or entry.get("last_step_result") != record["step_result"]
                or not isinstance(history_results, list)
                or any(not isinstance(item, dict) for item in history_results)
                or [item for item in history_results if item.get("attempt_id") == attempt_id]
                    != [record["step_result"]]):
            refuse("RECOVERY_PREFLIGHT_RESULT_INVALID")
        counts = entry.get("step_attempt_counts")
        admissions = entry.get("step_attempt_admissions")
        if (not isinstance(counts, dict) or set(counts) != set(self.c.attempt_limits)
                or any(type(n) is not int or n < 0 for n in counts.values())
                or not isinstance(admissions, list)):
            refuse("RECOVERY_PREFLIGHT_ADMISSION_UNPROVEN")
        seen: set[str] = set()
        actual = {step: 0 for step in self.c.attempt_limits}
        for admission in admissions:
            if not isinstance(admission, dict):
                refuse("RECOVERY_PREFLIGHT_ADMISSION_UNPROVEN")
            admitted_id = admission.get("attempt_id")
            phase = admission.get("step")
            if (not isinstance(admitted_id, str) or admitted_id == attempt_id
                    or admitted_id in seen or phase not in actual
                    or not isinstance(admission.get("stage"), str)
                    or admission["stage"] not in steps
                    or steps[admission["stage"]] != phase):
                refuse("RECOVERY_PREFLIGHT_ADMISSION_UNPROVEN")
            seen.add(admitted_id)
            actual[phase] += 1
            if type(admission.get("number")) is not int or admission["number"] != actual[phase]:
                refuse("RECOVERY_PREFLIGHT_ADMISSION_UNPROVEN")
        if counts != actual:
            refuse("RECOVERY_PREFLIGHT_ADMISSION_UNPROVEN")
        if verify_retry and incomplete is None:
            # Legacy unclassified stops have no saved exit status. A legacy
            # environment stop could represent signal/timeout termination, so
            # do not infer a repeatable completed command from that alone.
            if "verify_failure" in record or retry_code == "VERIFY_ENVIRONMENT_FAILURE":
                evidence = record.get("verify_failure")
                if (not isinstance(evidence, dict) or evidence.get("reason") != retry_code
                        or type(evidence.get("index")) is not int
                        or not 0 <= evidence["index"] < len(pr["checks"])
                        or type(evidence.get("exit_code")) is not int
                        or not 1 <= evidence["exit_code"] <= 127 or evidence["exit_code"] == 124):
                    refuse("RECOVERY_VERIFY_CHECK_EVIDENCE_INVALID")
        wt = self.c.wt(pid)
        baseline = record.get("baseline")
        if not isinstance(baseline, dict) or record.get("worktree") != str(wt):
            refuse("RECOVERY_PREFLIGHT_BASELINE_UNPROVEN")
        try:
            path_ok = wt.resolve() == wt and (wt / ".git").exists()
        except (OSError, RuntimeError):
            refuse("RECOVERY_PREFLIGHT_WORKTREE_UNREADABLE")
        if not path_ok:
            refuse("RECOVERY_PREFLIGHT_BASELINE_UNPROVEN")
        try:
            current_branch = git(wt, "branch", "--show-current")
            snapshot = worktree_snapshot(wt, git)
        except (RecoveryError, StopWorkflow, OSError, ValueError):
            refuse("RECOVERY_PREFLIGHT_WORKTREE_UNREADABLE")
        # Only a previously admitted operator refresh may have replaced the
        # failed staged tree. Its exact pinned result is the sole alternative.
        refreshed = (verify_correction and verify_refresh is not None
                     and verify_refresh["baseline"] == baseline and verify_refresh["source_attempt_id"] == attempt_id
                     and base_reconciliation._prepared(wt, verify_refresh))
        if current_branch != self.c._branch(pid) or (snapshot != baseline and not refreshed):
            refuse("RECOVERY_PREFLIGHT_WORKTREE_CHANGED")
        if stage in ("PLAN", "REVIEW") and baseline.get("dirty") is not False:
            refuse("RECOVERY_PREFLIGHT_WORKTREE_CHANGED")
        # No persisted prompt/manifest for this invocation may exist: the
        # routed preflight precedes prompt persistence and agent admission.
        for suffix in (".prompt.md", ".manifest.json"):
            path = self.c._input_dir(pid) / (attempt_id + suffix)
            if path.exists() or path.is_symlink():
                refuse("RECOVERY_PREFLIGHT_ADMISSION_UNPROVEN")
        coding_results = entry.get("coding_results", [])
        if (not isinstance(coding_results, list)
                or any(not isinstance(item, dict) or item.get("attempt_id") == attempt_id
                       for item in coding_results)
                or entry.get("latest_coding_attempt") == attempt_id):
            refuse("RECOVERY_PREFLIGHT_ADMISSION_UNPROVEN")
        if stage == "BLOCKER":
            try:
                blocker_handler.validate_active_source(self.c, pid)
            except (StopWorkflow, PromptArtifactError, OSError, ValueError, RuntimeError):
                refuse("RECOVERY_PREFLIGHT_BLOCKER_SOURCE_INVALID")
        elif stage != "PLAN":
            revision = entry.get("fixups")
            if type(revision) is not int or revision < 0:
                refuse("RECOVERY_PREFLIGHT_PLAN_INVALID")
            plan_revision = revision - 1 if stage == "REPLAN" else revision
            if plan_revision < 0 or (stage == "CODE" and revision != 0) or (
                    stage == "CODE_FIXUP" and revision == 0):
                refuse("RECOVERY_PREFLIGHT_PLAN_INVALID")
            expected = "plan.md" if plan_revision == 0 else f"plan-fixup-{plan_revision}.md"
            try:
                name, markdown = self.c._active_plan(pid)
                if entry.get("active_plan") != expected or name != expected:
                    refuse("RECOVERY_PREFLIGHT_PLAN_INVALID")
                validate_plan({"status": "READY", "plan_markdown": markdown})
                if stage in ("REPLAN", "CODE_FIXUP"):
                    if entry.get("active_feedback") != f"feedback-{revision}.json":
                        refuse("RECOVERY_PREFLIGHT_PLAN_INVALID")
                    self.c._load_feedback(pid, revision, role="current_feedback")
            except (StopWorkflow, PromptArtifactError, OSError, ValueError):
                refuse("RECOVERY_PREFLIGHT_PLAN_INVALID")
        if verify_retry:
            # A completed coding step and report must still be independently
            # supported by the previous durable attempt. Never recode or
            # substitute an earlier report merely to get to VERIFY.
            coding_id = entry.get("latest_coding_attempt")
            code_stage = "CODE_FIXUP" if entry.get("fixups") else "CODE"
            if (not isinstance(coding_id, str) or coding_id not in seen
                    or not re.fullmatch(re.escape(pid) + r"-[0-9]{8,}", coding_id)
                    or int(coding_id.rsplit("-", 1)[1]) >= counter
                    or not coding_results or coding_results[-1].get("attempt_id") != coding_id
                    or not any(item.get("attempt_id") == coding_id and item.get("stage") == code_stage
                               for item in admissions)):
                refuse("RECOVERY_VERIFY_CODING_EVIDENCE_INVALID")
            try:
                coding_audit_path = self.c._attempt_path(pid, coding_id)
                if coding_audit_path.resolve() != coding_audit_path:
                    refuse("RECOVERY_VERIFY_CODING_EVIDENCE_INVALID")
                coding_audit = json.loads(read_snapshot(coding_audit_path, limit=1024 * 1024))
                if (not isinstance(coding_audit, dict)
                        or coding_audit.get("id") != coding_id or coding_audit.get("pr_id") != pid
                        or coding_audit.get("stage") != code_stage
                        or coding_audit.get("stage_after") != "VERIFY"
                        or coding_audit.get("status") not in ("SUCCEEDED", "RECOVERED")):
                    refuse("RECOVERY_VERIFY_CODING_EVIDENCE_INVALID")
                saved_result = coding_audit.get("result")
                if ((coding_audit["status"] == "SUCCEEDED" or saved_result is not None)
                        and saved_result != coding_results[-1]):
                    refuse("RECOVERY_VERIFY_CODING_EVIDENCE_INVALID")
                code_result = StepResult(**coding_audit["step_result"])
                if (code_result.stage != code_stage or code_result.step != "code"
                        or code_result.attempt_id != coding_id
                        or (code_result.execution_status, code_result.functional_outcome, code_result.verdict)
                            != ("SUCCEEDED", "POSITIVE", "COMPLETED")
                        or [item for item in history_results if item.get("attempt_id") == coding_id]
                            != [coding_audit["step_result"]]):
                    refuse("RECOVERY_VERIFY_CODING_EVIDENCE_INVALID")
                if verify_correction or verify_source is not None:
                    self.c._review_coding_report(pid, revision=entry["fixups"])
                else:
                    self.c._review_coding_report(pid)
            except (CodingReportError, PromptArtifactError, StopWorkflow, OSError, ValueError,
                    TypeError, KeyError, RuntimeError):
                refuse("RECOVERY_VERIFY_CODING_EVIDENCE_INVALID")
            if incomplete is not None:
                try:
                    verification_recovery.validate_incomplete(self.c, pr, record, incomplete)
                except (OSError, RuntimeError, TypeError, KeyError, ValueError, subprocess.TimeoutExpired):
                    refuse("RECOVERY_VERIFY_CHECK_EVIDENCE_INVALID")
            # Never trust old coverage output as a current verdict. Re-run all
            # configured checks on the unchanged candidate under a new attempt.
        if verify_correction or verify_source is not None or proof_only:
            return  # Read-only proof; the correction or blocker owns the transition.
        if verify_retry and base_reconciliation.KEY in entry and incomplete is None:
            base_reconciliation.verify_tree(self.c, pr, record)
            if verification_recovery.blocker_source(record):
                verification_recovery._evidence(self.c, pr, record)
        # Restore stage atomically with transition history, retaining the old
        # failed result and journal. No counter, branch or plan is reset.
        if entry["stage"] == "STOPPED":
            entry.pop("stopped_reason", None)
            self.c.transition(pid, stage, f"{retry_event}: {attempt_id}")
        self.c._failed_attempt_retries[pid] = attempt_id
        self.c.logs.emit(retry_event, pr_id=pid, step=stage, state=stage,
                         disposition="SUCCEEDED", error_code=retry_code)

    def _fixture_hard_stop(self, pid: str, code: str) -> NoReturn:
        from .engine import StopWorkflow

        safe = code if re.fullmatch(r"[A-Z][A-Z0-9_]{2,79}", code) else "FIXTURE_RECORD_INVALID"
        entry = self.c.state.get("prs", {}).get(pid)
        record = entry.get("execution") if isinstance(entry, dict) else None
        if isinstance(record, dict):
            self.block(pid, safe)
        raise StopWorkflow(f"{safe}: {pid} requires manual fixture reconciliation")

    def _fixture_pr_for_operation(self, operation: dict) -> str | None:
        pid = operation.get("pr_id")
        if isinstance(pid, str) and any(pr["id"] == pid for pr in self.c.config["prs"]):
            return pid
        if not isinstance(pid, str):
            return None
        for pr in self.c.config["prs"]:
            entry = self.c.state.get("prs", {}).get(pr["id"], {})
            execution = entry.get("execution") if isinstance(entry, dict) else None
            if isinstance(execution, dict) and execution.get("id") == operation.get("operation_id"):
                return pr["id"]
        return None

    def _reconcile_workflow_fixtures(self) -> None:
        """Validate every fixture journal association before any recovery effect."""
        runtime = getattr(self.c, "fixture_runtime", None)
        if runtime is None:
            return
        store = runtime.manager.store
        try:
            operation_paths = store.operation_paths()
            instance_paths = store.instance_paths()
        except FixtureLifecycleError as exc:
            raise self.c_stop(f"RECOVERY_FIXTURE_RECORD_INVALID: {exc.code}") from None
        if not operation_paths and not instance_paths:
            return
        try:
            from . import runner_lock

            runner_lock.require(self.c.state_dir)
        except Exception as exc:
            from .engine import StopWorkflow

            raise StopWorkflow(f"RECOVERY_FIXTURE_LOCK_REQUIRED: {exc}") from None
        try:
            scan = FixtureRecovery._scan_journal(store)
        except FixtureLifecycleError as exc:
            from .engine import StopWorkflow

            raise StopWorkflow(f"RECOVERY_FIXTURE_RECORD_INVALID: {exc.code}") from None
        if scan.anomalies or scan.affected:
            pids: set[str] = set()
            for result in scan.anomalies:
                if isinstance(result.operation_id, str):
                    operation = scan.operations.get(result.operation_id)
                    if operation is not None:
                        pid = self._fixture_pr_for_operation(operation)
                        if pid is not None:
                            pids.add(pid)
            for operation_id in scan.affected:
                operation = scan.operations.get(operation_id)
                if operation is not None:
                    pid = self._fixture_pr_for_operation(operation)
                    if pid is not None:
                        pids.add(pid)
                for pr in self.c.config["prs"]:
                    execution = self.c.state.get("prs", {}).get(pr["id"], {}).get("execution")
                    if isinstance(execution, dict) and execution.get("id") == operation_id:
                        pids.add(pr["id"])
            if pids:
                self._fixture_hard_stop(sorted(pids)[0], "FIXTURE_RECORD_INVALID")
            from .engine import StopWorkflow

            raise StopWorkflow(
                "RECOVERY_FIXTURE_RECORD_INVALID: fixture journal contains a displaced, "
                "duplicate or malformed claim"
            )

        correlations: dict[str, dict] = {}
        loaded_correlations: dict[str, dict] = {}
        for operation_id in sorted(scan.operations):
            operation = scan.operations[operation_id]
            if operation.get("schema") != SCHEMA_V2:
                continue
            records = scan.instances.get(operation_id, [])
            try:
                correlated = correlate_v2_operation(
                    store, operation, records, state=self.c.state,
                )
            except FixtureLifecycleError as exc:
                pid = self._fixture_pr_for_operation(operation)
                if pid is not None:
                    self._fixture_hard_stop(pid, exc.code)
                from .engine import StopWorkflow

                raise StopWorkflow(f"RECOVERY_FIXTURE_RECORD_INVALID: {exc.code}") from None
            assert correlated is not None
            correlations[operation_id] = correlated[0]
            loaded_correlations[operation_id] = correlated[1]

        recovery = FixtureRecovery(store=store, registry=runtime.manager.registry)
        for operation_id in sorted(scan.operations):
            operation = scan.operations[operation_id]
            records = scan.instances.get(operation_id, [])
            if operation.get("schema") == SCHEMA_V2:
                correlation = correlations[operation_id]
                # Ready operations must prove no launch; LAUNCHING binds only
                # exact attempt evidence inside FixtureRecovery.
                if operation.get("phase") == FixturePhase.READY.value:
                    attempt = loaded_correlations[operation_id]["attempt"]
                    if (
                        attempt.get("launch_state") == "LAUNCHED"
                        or attempt.get("process") is not None
                    ):
                        self._fixture_hard_stop(
                            correlation["pr_id"], "FIXTURE_RECORD_INVALID"
                        )
                if operation.get("phase") == FixturePhase.LAUNCHING.value:
                    loaded = loaded_correlations[operation_id]
                    attempt, audit = loaded["attempt"], loaded["audit"]
                    if (
                        loaded["from_state"]
                        and attempt.get("launch_state") == "LAUNCHED"
                        and attempt.get("process") is not None
                    ):
                        if audit is None:
                            # Missing audit cannot prove the binding; leave
                            # the operation LAUNCHING so recovery retains UNKNOWN.
                            pass
                        elif not audit_is_lag_compatible(audit, attempt):
                            self._fixture_hard_stop(
                                correlation["pr_id"], "FIXTURE_RECORD_INVALID"
                            )
                        else:
                            try:
                                current = store.read_operation(operation_id)
                                if current is None:
                                    raise FixtureLifecycleError("FIXTURE_OPERATION_NOT_FOUND")
                                persist_launch_binding(store, current, attempt["process"])
                            except FixtureLifecycleError as exc:
                                self._fixture_hard_stop(correlation["pr_id"], exc.code)
                try:
                    results = recovery.reconcile(operation_id=operation_id)
                except FixtureLifecycleError as exc:
                    pid = self._fixture_pr_for_operation(operation)
                    if pid is not None:
                        self._fixture_hard_stop(pid, exc.code)
                    from .engine import StopWorkflow

                    raise StopWorkflow(f"RECOVERY_FIXTURE_RECORD_INVALID: {exc.code}") from None
                result = results[0]
                if not result.cleaned:
                    pid = self._fixture_pr_for_operation(operation)
                    code = result.code or "FIXTURE_RECOVERY_REQUIRED"
                    if pid is not None:
                        self._fixture_hard_stop(pid, code)
                    from .engine import StopWorkflow

                    raise StopWorkflow(f"{code}: fixture operation {operation_id} is unreconciled")
                try:
                    current = store.read_operation(operation_id)
                    if current is None:
                        raise FixtureLifecycleError("FIXTURE_OPERATION_NOT_FOUND")
                    validate_cleaned_operation(store, current)
                    fresh_records = []
                    for instance_id in current["instance_ids"]:
                        record = store.read_instance(instance_id)
                        if record is None:
                            raise FixtureLifecycleError("FIXTURE_RECORD_INVALID")
                        fresh_records.append(record)
                    corroborated = correlate_v2_operation(
                        store, current, fresh_records, state=self.c.state,
                    )
                    assert corroborated is not None
                    public, _loaded = corroborated
                except FixtureLifecycleError as exc:
                    pid = self._fixture_pr_for_operation(operation)
                    if pid is not None:
                        self._fixture_hard_stop(pid, exc.code)
                    from .engine import StopWorkflow

                    raise StopWorkflow(f"RECOVERY_FIXTURE_RECORD_INVALID: {exc.code}") from None
                attempt = self._fixture_current_attempt(public["pr_id"], operation_id)
                if isinstance(attempt, dict):
                    try:
                        redacted = store.redacted_operation(operation_id)
                    except FixtureLifecycleError as exc:
                        self._fixture_hard_stop(public["pr_id"], exc.code)
                    attempt[RECOVERY_KEY] = {
                        **public,
                        "phase": FixturePhase.CLEANED.value,
                        "disposition": "CLEANED",
                        "cleaned_instance_ids": list(result.cleaned_instance_ids),
                        "retained_instance_ids": [],
                    }
                    attempt["fixture_operation"] = redacted
                    try:
                        self.c._save_attempt(public["pr_id"])
                    except Exception as exc:
                        self._fixture_hard_stop(
                            public["pr_id"],
                            "FIXTURE_RECORD_INVALID" if not isinstance(exc, FixtureLifecycleError)
                            else exc.code,
                        )
            else:
                try:
                    results = recovery.reconcile(operation_id=operation_id)
                except FixtureLifecycleError as exc:
                    from .engine import StopWorkflow

                    raise StopWorkflow(f"RECOVERY_FIXTURE_RECORD_INVALID: {exc.code}") from None
                result = results[0]
                if not result.cleaned:
                    pid = self._fixture_pr_for_operation(operation)
                    code = result.code or "FIXTURE_RECOVERY_REQUIRED"
                    if pid is not None:
                        self._fixture_hard_stop(pid, code)
                    from .engine import StopWorkflow

                    raise StopWorkflow(f"{code}: fixture operation {operation_id} is unreconciled")

    def _fixture_current_attempt(self, pid: str, attempt_id: str) -> dict | None:
        entry = self.c.state.get("prs", {}).get(pid)
        if not isinstance(entry, dict):
            return None
        record = entry.get("execution")
        if isinstance(record, dict) and record.get("id") == attempt_id:
            return record
        return None

    def c_stop(self, message: str) -> Exception:
        from .engine import StopWorkflow

        return StopWorkflow(message)

    def _require_fixture_cleaned(self, pid: str, record: dict) -> dict | None:
        runtime = getattr(self.c, "fixture_runtime", None)
        if runtime is None:
            return None
        attempt_id = record.get("id")
        if not isinstance(attempt_id, str) or not attempt_id:
            return None
        claimed = any(
            record.get(key) is not None
            for key in (
                CLAIM_KEY, "fixture_operation", "fixture_pre_admission_failure",
                "fixture_verify_failure", "fixture_verify_admission", PENDING_KEY,
            )
        )
        try:
            operation = self.c._fixture_operation_cleaned(
                pid, attempt_id, require_claimed=False,
            )
        except FixtureLifecycleError as exc:
            self._fixture_hard_stop(pid, exc.code)
        if operation is None:
            if claimed:
                pre_effect = (
                    record.get(CLAIM_KEY) is not None
                    and record.get("launch_state") == "NOT_STARTED"
                    and record.get("process") is None
                    and record.get("result") is None
                    and record.get("fixture_pre_admission_failure") is None
                    and record.get("fixture_verify_failure") is None
                    and record.get("fixture_verify_admission") is None
                    and PENDING_KEY not in record
                )
                if not pre_effect:
                    self._fixture_hard_stop(pid, "FIXTURE_OPERATION_NOT_FOUND")
            return None
        return operation

    def _fixture_verify_linked(self, pid: str, pr: dict, record: dict) -> bool:
        if getattr(self.c, "fixture_runtime", None) is None:
            return False
        try:
            return fixture_selection.fixture_link(self.c, pid, pr, record)
        except fixture_selection.FixtureSelectionError as exc:
            from .engine import StopWorkflow

            raise StopWorkflow(str(exc)) from None

    def _validate_pending_changed_verify(self, pr: dict, record: dict, entry: dict) -> None:
        pid = pr["id"]
        pending = record.get(PENDING_KEY)
        if pending is None:
            self._fixture_hard_stop(pid, "RECOVERY_VERIFY_RESULT_UNPROVEN")
        try:
            artifacts, summary = self.c._validate_pending_verify_result(
                pr, self.c.wt(pid), record, pending,
            )
        except (FixtureLifecycleError, FixtureVerifyError) as exc:
            code = getattr(exc, "code", "FIXTURE_VALIDATION_FAILED")
            self._fixture_hard_stop(pid, code if isinstance(code, str) else "FIXTURE_VALIDATION_FAILED")
        classes = [classify_check_artifact(artifact)[0] for artifact in artifacts]
        if summary.get("status") == "FAILED" or any(
            item in ("ENVIRONMENT", "UNKNOWN") for item in classes
        ):
            self._fixture_hard_stop(pid, "RECOVERY_VERIFY_RESULT_CONFLICT")
        expected_negative = any(item == "NEGATIVE" for item in classes) or summary.get("status") == "FAILED"
        result = record.get("step_result")
        if not isinstance(result, dict):
            self._fixture_hard_stop(pid, "RECOVERY_STEP_RESULT_INVALID")
        try:
            parsed = StepResult(**result)
        except (TypeError, ValueError):
            self._fixture_hard_stop(pid, "RECOVERY_STEP_RESULT_INVALID")
        stage_after = entry.get("stage")
        if expected_negative:
            valid = (
                stage_after == "REPLAN"
                and parsed.stage == "VERIFY"
                and parsed.execution_status == "SUCCEEDED"
                and parsed.functional_outcome == "NEGATIVE"
                and parsed.verdict == "CHECKS_FAILED"
            )
        else:
            valid = (
                stage_after == "PUBLISH"
                and parsed.stage == "VERIFY"
                and parsed.execution_status == "SUCCEEDED"
                and parsed.functional_outcome == "POSITIVE"
                and parsed.verdict == "CHECKS_PASSED"
            )
        if not valid:
            self._fixture_hard_stop(pid, "RECOVERY_VERIFY_RESULT_CONFLICT")

    def _same_stage_verify_fixture(self, pr: dict, record: dict) -> None:
        pid = pr["id"]
        operation = self._require_fixture_cleaned(pid, record)
        process = record.get("process")
        launched_attempt = record.get("launch_state") == "LAUNCHED" or process is not None
        op_launched = isinstance(operation, dict) and (
            (operation.get("workload") or {}).get("launched") is True
        )
        if launched_attempt or op_launched:
            if record.get(PENDING_KEY) is None:
                self._fixture_hard_stop(pid, "RECOVERY_VERIFY_RESULT_UNPROVEN")
            try:
                failed = self.c._recover_verify_pending_result(pr, record)
            except FixtureVerifyError:
                self._fixture_hard_stop(pid, "RECOVERY_VERIFY_RESULT_INVALID")
            except FixtureLifecycleError as exc:
                self._fixture_hard_stop(pid, exc.code)
            except StepExecutionError as exc:
                self.c._record_step_result(
                    pid, stage="VERIFY", execution_status="FAILED",
                    failure_category=exc.failure_category, error_code=exc.code,
                )
                self.c._finish_attempt(pid, "FAILED", exc.code)
                self.c.stop(pid, f"StepExecutionError: {exc}")
                return
            if record.get("step_result") is not None:
                self._fixture_hard_stop(pid, "RECOVERY_VERIFY_RESULT_CONFLICT")
            self.c._finalize_verify(pid, record["id"], failed)
            self.resolved(pid, "VERIFY_RESULT_RECONCILED", retry=False)
            return
        if record.get("launch_state") in {"LAUNCHING", "LAUNCHED"} and process is None:
            self.resolved(pid, "SAFE_STEP_RETRY", retry=True)
            return
        if record.get("launch_state") == "NOT_STARTED" and process is None:
            self.resolved(pid, "SAFE_STEP_RETRY", retry=True)
            return
        self.block(pid, "RECOVERY_AGENT_PROCESS_UNKNOWN")

    def _fixture_verify_prelaunch_retry(self, pid: str, record: dict) -> bool:
        from .engine import StopWorkflow, git

        runtime = getattr(self.c, "fixture_runtime", None)
        if runtime is None or record.get("stage") != "VERIFY":
            return False
        entry = self.c.entry(pid)
        if (
            record.get("status") != "FAILED"
            or record.get("launch_state") != "NOT_STARTED"
            or record.get("process") is not None
            or record.get("result") is not None
            or record.get("recovery") is not None
            or not isinstance(record.get("fixture_verify_failure"), dict)
            or entry.get("published_head") is not None
            or entry.get("superseded_by") is not None
        ):
            return False
        aid = record.get("id")
        counter = entry.get("attempt_counter")
        if (
            not isinstance(aid, str)
            or type(counter) is not int
            or counter < 1
            or aid != f"{pid}-{counter:08d}"
            or record.get("pr_id") != pid
            or record.get("stage_after") != "VERIFY"
        ):
            return False
        history = entry.get("history")
        if not isinstance(history, list) or any(not isinstance(item, dict) for item in history):
            return False
        if entry.get("stage") == "STOPPED":
            last = history[-1] if history else None
            reason = entry.get("stopped_reason")
            if (
                not isinstance(last, dict)
                or last.get("from") != "VERIFY"
                or last.get("to") != "STOPPED"
                or last.get("reason") != reason
                or not isinstance(reason, str)
                or _leading_stop_code(reason) != record.get("reason_code")
            ):
                return False
        elif entry.get("stage") != "VERIFY" or entry.get("stopped_reason") is not None:
            return False
        audit = self.c._attempt_path(pid, aid)
        try:
            audited = json.loads(read_snapshot(audit, limit=1024 * 1024))
        except (PromptArtifactError, OSError, ValueError, RuntimeError):
            return False
        if audited != record:
            return False
        try:
            result = StepResult(**record["step_result"])
        except (KeyError, TypeError, ValueError):
            return False
        history_results = entry.get("step_results")
        if (
            result.stage != "VERIFY"
            or result.step != "verify"
            or result.attempt_id != aid
            or result.execution_status != "FAILED"
            or result.error_code != record.get("reason_code")
            or entry.get("last_step_result") != record["step_result"]
            or not isinstance(history_results, list)
            or any(not isinstance(item, dict) for item in history_results)
            or [item for item in history_results if item.get("attempt_id") == aid]
                != [record["step_result"]]
        ):
            return False
        failure = record.get("fixture_verify_failure")
        if not isinstance(failure, dict) or failure.get("operation_id") not in (None, aid):
            return False
        # Require the linked operation (if any) to be fully cleaned.
        self._require_fixture_cleaned(pid, record)
        baseline = record.get("baseline")
        wt = self.c.wt(pid)
        if not isinstance(baseline, dict) or record.get("worktree") != str(wt):
            return False
        try:
            if wt.resolve() != wt or not (wt / ".git").exists():
                return False
            if git(wt, "branch", "--show-current") != self.c._branch(pid):
                return False
            if worktree_snapshot(wt, git) != baseline:
                return False
        except (RecoveryError, OSError, ValueError, StopWorkflow):
            return False
        if entry.get("stage") == "STOPPED":
            entry.pop("stopped_reason", None)
            self.c.transition(pid, "VERIFY", f"RECOVERY_VERIFY_PRELAUNCH_RETRY: {aid}")
        self.c._failed_attempt_retries[pid] = aid
        self.c.logs.emit("RECOVERY_VERIFY_PRELAUNCH_RETRY", pr_id=pid, step="verify",
                         state="VERIFY", disposition="SUCCEEDED")
        return True

    def _fixture_pre_admission_retry(self, pid: str, record: dict) -> bool:
        """Allow a normal locked retry only after a CLEANED fixture preparation.

        No admission, result, process or worktree change may exist. A changed
        definition, unknown cleanup or published work never takes this path.
        """
        from .engine import git

        runtime = getattr(self.c, "fixture_runtime", None)
        if runtime is None:
            return False
        entry = self.c.entry(pid)
        if (entry.get("published_head") is not None or entry.get("pending_coding_recovery") is not None
                or entry.get("superseded_by") is not None):
            return False
        if record.get("status") != "FAILED" or record.get("recovery") is not None:
            return False
        marker = record.get("fixture_pre_admission_failure")
        if not isinstance(marker, dict):
            return False
        operation_id = marker.get("operation_id")
        if not isinstance(operation_id, str) or operation_id != record.get("id"):
            return False
        if record.get("stage") not in ("CODE", "CODE_FIXUP"):
            return False
        if entry.get("stage") == "STOPPED":
            history = entry.get("history")
            last = history[-1] if isinstance(history, list) and history else None
            reason = entry.get("stopped_reason")
            if (
                not isinstance(last, dict)
                or last.get("from") != record.get("stage")
                or last.get("to") != "STOPPED"
                or last.get("reason") != reason
                or not isinstance(reason, str)
                or _leading_stop_code(reason) != record.get("reason_code")
            ):
                return False
        elif entry.get("stage") != record.get("stage") or entry.get("stopped_reason") is not None:
            return False
        store = runtime.manager.store
        try:
            operation = store.read_operation(operation_id)
            if operation is None:
                return False
            records = []
            for instance_id in operation.get("instance_ids", []):
                item = store.read_instance(instance_id)
                if item is None:
                    return False
                records.append(item)
            if operation.get("schema") == SCHEMA_V2:
                correlated = correlate_v2_operation(
                    store, operation, records, state=self.c.state,
                )
                if correlated is None:
                    return False
                validate_cleaned_operation(store, operation)
            elif operation.get("phase") != FixturePhase.CLEANED.value:
                return False
        except (OSError, ValueError, RuntimeError):
            return False
        baseline = record.get("baseline")
        if not isinstance(baseline, dict):
            return False
        try:
            current = worktree_snapshot(self.c.wt(pid), git)
        except (RecoveryError, OSError, ValueError):
            return False
        admissions = entry.get("step_attempt_admissions", [])
        if not isinstance(admissions, list):
            return False
        if not cleaned_pre_admission_retry(
            operation=operation,
            attempt=record,
            admissions=admissions,
            worktree_unchanged=current == baseline,
        ):
            return False
        if entry.get("stage") == "STOPPED":
            entry.pop("stopped_reason", None)
            self.c.transition(pid, record["stage"],
                              f"FIXTURE_PRE_ADMISSION_RETRY: {record['id']}")
        self.c._failed_attempt_retries[pid] = record["id"]
        self.c.logs.emit("FIXTURE_PRE_ADMISSION_RETRY", pr_id=pid, step=record.get("stage", ""),
                         state=entry.get("stage", ""), disposition="SUCCEEDED")
        return True

    def _observation_attempt_targets(self, pid: str) -> list[dict[str, str]]:
        return [{"kind": "WORKTREE", "path": str(self.c.wt(pid))}]

    def _observation_artifact_dir(self, pid: str) -> Path:
        work_name = (
            self.c._work_name(pid)
            if hasattr(self.c, "_work_name") else pid
        )
        return Path(self.c.state_dir) / "artifacts" / work_name

    def _empty_observation_check(self) -> dict:
        return {
            "baseline": None, "final": None, "launched": False,
            "launch_state": None, "launch_mode": "AMBIGUOUS",
            "has_launch": False, "conflict": False,
        }

    @staticmethod
    def _observation_launch_mode(value: dict) -> str:
        launch_state = value.get("launch_state")
        if launch_state == "PREPARED":
            return "NOT_STARTED"
        if launch_state == "LAUNCHING":
            return "CHECK_LAUNCH_UNCERTAIN"
        if launch_state == "LAUNCHED":
            return "LAUNCHED"
        if value.get("launched"):
            return "LAUNCHED"
        return "AMBIGUOUS"

    def _merge_observation_check(
        self, checks: dict[int, dict], index: int, value: dict,
        conflict_code: str = "EVIDENCE_CONFLICT",
    ) -> None:
        entry = checks.setdefault(index, self._empty_observation_check())
        for field in ("baseline", "final"):
            candidate = value.get(field)
            if candidate is None:
                continue
            if entry.get(field) is not None and entry[field] != candidate:
                entry["conflict"] = True
                entry.setdefault("conflict_code", conflict_code)
                entry[f"{field}_conflict"] = True
            else:
                entry[field] = candidate
        mode = self._observation_launch_mode(value)
        if entry.get("has_launch"):
            if entry.get("launch_mode") != mode:
                entry["conflict"] = True
                entry.setdefault("conflict_code", conflict_code)
                entry["launch_conflict"] = True
                entry["launch_mode"] = "AMBIGUOUS"
        else:
            entry["launch_mode"] = mode
            entry["launch_state"] = value.get("launch_state")
            entry["launched"] = bool(value.get("launched", False))
            entry["has_launch"] = True

    def _mark_observation_conflict(
        self, checks: dict[int, dict], index: int, code: str,
        *, field: str = "baseline",
    ) -> None:
        entry = checks.setdefault(index, self._empty_observation_check())
        entry["conflict"] = True
        entry.setdefault("conflict_code", code)
        entry[f"{field}_conflict"] = True

    @staticmethod
    def _valid_recovery_manifest_shape(
        manifest: object, *, folder: Path, configured_entries: object,
    ) -> bool:
        from .fixture_verify import MANIFEST_VERSION, RESULT_NAME

        if not isinstance(manifest, dict):
            return False
        required = {
            "version", "pr_id", "attempt_id", "worktree", "result_path",
            "timeout_seconds", "redact_names", "checks",
        }
        allowed = required | {"observation"}
        if not required <= set(manifest) or not set(manifest) <= allowed:
            return False
        if (
            type(manifest.get("version")) is not int
            or manifest["version"] != MANIFEST_VERSION
        ):
            return False
        if (
            not isinstance(manifest.get("pr_id"), str)
            or not isinstance(manifest.get("attempt_id"), str)
            or not isinstance(manifest.get("worktree"), str)
        ):
            return False
        result_path = manifest.get("result_path")
        if not isinstance(result_path, str) or result_path != str(folder / RESULT_NAME):
            return False
        timeout = manifest.get("timeout_seconds")
        if type(timeout) is not int or not 1 <= timeout <= 3600:
            return False
        redact = manifest.get("redact_names")
        if not isinstance(redact, list) or not all(isinstance(name, str) for name in redact):
            return False
        if not isinstance(configured_entries, list) or manifest.get("checks") != configured_entries:
            return False
        return True

    def _observation_check_locations(
        self, pid: str, attempt_id: str, selected_worktree: str,
    ) -> dict[int, dict]:
        """Return per-check observation metadata from marker/manifest sources."""
        checks: dict[int, dict] = {}
        record = self.c.state.get("prs", {}).get(pid, {}).get("execution")
        marker = record.get(attempt_observation.MARKER_KEY) if isinstance(record, dict) else None
        stage = record.get("stage") if isinstance(record, dict) else None
        marker_identity: dict | None = None
        configured_pr: dict | None = None
        for pr in self.c.config.get("prs", []):
            if isinstance(pr, dict) and pr.get("id") == pid:
                configured_pr = pr
                break
        checks_config = configured_pr.get("checks") if isinstance(configured_pr, dict) else None
        expected_count = len(checks_config) if isinstance(checks_config, list) else None
        if marker is not None and isinstance(stage, str):
            try:
                validated = attempt_observation.validate_marker(
                    marker, state_dir=self.c.state_dir, pr_id=pid,
                    stage=stage, attempt_id=attempt_id,
                )
            except (ValueError, TypeError):
                validated = None
            if validated is not None:
                marker_identity = attempt_observation.identity_from_marker(
                    self.c.state_dir, marker, pr_id=pid, stage=stage,
                    attempt_id=attempt_id,
                )
                for key, value in validated.get("checks", {}).items():
                    index = int(key)
                    self._merge_observation_check(checks, index, value)
        manifest_conflict: str | None = None
        configured_entries: list[dict] | None = None
        try:
            from .fixture_verify import MANIFEST_NAME, MAX_MANIFEST_BYTES, _read_json

            manifest_path = (
                self._observation_artifact_dir(pid) / f"verify-{attempt_id}" /
                MANIFEST_NAME
            )
            manifest_present = manifest_path.exists() or manifest_path.is_symlink()
            if manifest_present:
                folder = manifest_path.parent
                if isinstance(configured_pr, dict):
                    try:
                        configured_entries = self.c._fixture_check_entries(
                            pid, configured_pr, attempt_id,
                        )
                    except Exception:
                        configured_entries = None
                manifest: object = None
                if manifest_path.is_symlink() or not manifest_path.is_file():
                    manifest_conflict = "EVIDENCE_INVALID"
                else:
                    try:
                        manifest = _read_json(manifest_path, MAX_MANIFEST_BYTES)
                    except Exception:
                        manifest_conflict = "EVIDENCE_INVALID"
                if manifest_conflict is None and not self._valid_recovery_manifest_shape(
                    manifest, folder=folder,
                    configured_entries=configured_entries,
                ):
                    manifest_conflict = "EVIDENCE_INVALID"
                if manifest_conflict is None:
                    assert isinstance(manifest, dict)
                    if marker_identity is None:
                        manifest_conflict = "IDENTITY_INVALID"
                    else:
                        try:
                            bound = attempt_observation._bind_manifest_observation(
                                manifest_path, manifest,
                                expected_identity=marker_identity,
                            )
                            if bound is None:
                                raise ValueError("IDENTITY_INVALID")
                            state_dir, checked = bound
                        except (ValueError, TypeError):
                            manifest_conflict = "IDENTITY_INVALID"
                        else:
                            if state_dir != Path(self.c.state_dir).resolve():
                                manifest_conflict = "IDENTITY_INVALID"
                            elif manifest.get("worktree") != selected_worktree:
                                manifest_conflict = "TARGET_MISMATCH"
                            else:
                                directories: list[Path] = []
                                try:
                                    from . import check_artifacts

                                    for item in manifest["checks"]:
                                        base = Path(item["metadata_path"]).with_suffix("")
                                        directories.append(check_artifacts.path_for(base))
                                except Exception:
                                    manifest_conflict = "EVIDENCE_INVALID"
                                else:
                                    for key, value in checked.get("checks", {}).items():
                                        index = int(key)
                                        self._merge_observation_check(checks, index, value)
                                    for position, check_dir in enumerate(directories):
                                        entry = checks.setdefault(
                                            position, self._empty_observation_check(),
                                        )
                                        entry["directory"] = str(check_dir)
        except Exception:
            if expected_count is not None:
                manifest_conflict = manifest_conflict or "EVIDENCE_INVALID"
        # Directory discovery is only a clue for which slots may exist; it is
        # never launch proof or a baseline/final pin source.
        try:
            directory = attempt_observation.evidence_directory(
                self.c.state_dir, pid, attempt_id, create=False,
            )
            if directory.exists() and not directory.is_symlink():
                for item in directory.iterdir():
                    match = re.fullmatch(
                        r"check-([0-9]{1,12})-(?:baseline|final|recovery-final|comparison)\.json",
                        item.name,
                    )
                    if match:
                        index = int(match.group(1))
                        entry = checks.setdefault(
                            index, self._empty_observation_check(),
                        )
                        if expected_count is not None and index >= expected_count:
                            entry["conflict"] = True
                            entry.setdefault("conflict_code", "IDENTITY_INVALID")
                            entry["baseline_conflict"] = True
        except Exception:
            pass
        if expected_count is not None:
            for index, entry in checks.items():
                if index < 0 or index >= expected_count:
                    entry["conflict"] = True
                    entry.setdefault("conflict_code", "IDENTITY_INVALID")
                    entry["baseline_conflict"] = True
        if manifest_conflict is not None:
            affected: set[int] = set()
            if configured_entries is not None:
                affected.update(
                    item["index"] for item in configured_entries
                    if isinstance(item, dict) and type(item.get("index")) is int
                )
            elif expected_count is not None:
                affected.update(range(expected_count))
            affected.update(
                index for index in checks
                if isinstance(index, int)
                and index >= 0
                and (expected_count is None or index < expected_count)
            )
            for index in sorted(affected):
                self._mark_observation_conflict(
                    checks, index, manifest_conflict, field="launch",
                )
        return checks

    def _observation_check_directory(
        self, pid: str, attempt_id: str, index: int, entry: dict,
    ) -> Path:
        directory = entry.get("directory")
        if isinstance(directory, str):
            return Path(directory)
        from . import check_artifacts

        base = (
            self._observation_artifact_dir(pid) / f"verify-{attempt_id}" /
            f"check-{index}"
        )
        return check_artifacts.path_for(base)

    def _require_observation_lock(self) -> None:
        try:
            from . import runner_lock

            runner_lock.require(self.c.state_dir)
        except Exception as exc:
            from .engine import StopWorkflow

            raise StopWorkflow(
                f"{attempt_observation.LOCK_CODE}: {exc}"
            ) from None

    def _observation_attempt_capture_eligibility(
        self, pid: str, record: dict,
    ) -> tuple[bool, str | None]:
        process = record.get("process")
        launch_state = record.get("launch_state")
        if process is not None:
            if process_status(process) != "EXITED":
                # Existing recovery guards refuse ACTIVE/UNKNOWN processes;
                # observation reconciliation must not publish a final while
                # the saved workload is still active or its state is unknown.
                return False, None
        operation = None
        runtime = getattr(self.c, "fixture_runtime", None)
        if runtime is not None:
            attempt_id = record.get("id")
            if isinstance(attempt_id, str):
                try:
                    operation = self.c._fixture_operation_cleaned(
                        pid, attempt_id, require_claimed=False,
                    )
                except Exception:
                    return False, None
            claimed = any(
                record.get(key) is not None
                for key in (
                    CLAIM_KEY, "fixture_operation",
                    "fixture_pre_admission_failure", "fixture_verify_failure",
                    "fixture_verify_admission", PENDING_KEY,
                )
            )
            if operation is None and claimed:
                pre_effect = (
                    record.get(CLAIM_KEY) is not None
                    and launch_state == "NOT_STARTED"
                    and process is None
                    and record.get("result") is None
                    and record.get("fixture_pre_admission_failure") is None
                    and record.get("fixture_verify_failure") is None
                    and record.get("fixture_verify_admission") is None
                    and PENDING_KEY not in record
                )
                if not pre_effect:
                    return False, None
        if process is None:
            if launch_state == "NOT_STARTED":
                return True, None
            if (
                isinstance(operation, dict)
                and (operation.get("workload") or {}).get("launched") is False
            ):
                return True, None
            return False, "ATTEMPT_LAUNCH_UNCERTAIN"
        return True, None

    def _reconcile_one_observation_slot(
        self,
        pid: str,
        attempt_id: str,
        identity: dict,
        *,
        check_index: int | None,
        baseline_pin: object,
        final_pin_hint: object,
        targets: list[dict[str, str]],
        target_error: bool,
        capture_allowed: bool,
        capture_block_code: str | None,
        launch_mode: str | None = None,
        launched: bool = False,
    ) -> None:
        baseline_name = attempt_observation.attempt_name("baseline", check_index)
        final_name = attempt_observation.attempt_name("final", check_index)
        recovery_name = attempt_observation.attempt_name("recovery-final", check_index)
        comparison_name = attempt_observation.attempt_name("comparison", check_index)
        is_attempt = check_index is None

        def incomplete(filename: str, code: str) -> None:
            try:
                attempt_observation.write_incomplete(
                    self.c.state_dir, identity, filename, code,
                )
            except Exception:
                pass

        baseline_result = None
        baseline_error: str | None = None
        try:
            baseline_result = attempt_observation.read_snapshot(
                self.c.state_dir, identity, baseline_name,
                expected_phases={attempt_observation.PHASE_BASELINE},
            )
        except attempt_observation.ObservationError:
            baseline_result = None
            baseline_error = "BASELINE_INVALID"
        except Exception:
            baseline_result = None
            baseline_error = "BASELINE_INVALID"
        if baseline_result is None:
            if baseline_error is not None:
                incomplete(baseline_name, baseline_error)
            else:
                try:
                    raw = attempt_observation._read_private_file(
                        self.c.state_dir, identity, baseline_name,
                        limit=attempt_observation.MAX_SNAPSHOT_BYTES,
                    )
                except Exception:
                    raw = None
                if raw is not None:
                    incomplete(baseline_name, "BASELINE_PIN_MISSING")
                else:
                    incomplete(baseline_name, "BASELINE_MISSING")
            if is_attempt:
                return
            if attempt_observation.read_incomplete(
                self.c.state_dir, identity, final_name,
            ) is None:
                if launch_mode == "NOT_STARTED":
                    incomplete(final_name, "CHECK_NOT_STARTED")
                elif launch_mode != "LAUNCHED":
                    incomplete(final_name, "CHECK_LAUNCH_UNCERTAIN")
            return
        baseline_value, actual_baseline_pin = baseline_result
        assert isinstance(baseline_value, dict)
        if baseline_pin is None:
            incomplete(baseline_name, "BASELINE_PIN_MISSING")
            return
        try:
            expected_baseline = attempt_observation._pin(baseline_pin)
        except attempt_observation.ObservationError:
            incomplete(baseline_name, "BASELINE_PIN_INVALID")
            return
        if expected_baseline != actual_baseline_pin:
            incomplete(baseline_name, "BASELINE_PIN_INVALID")
            return
        if target_error or not attempt_observation.snapshot_targets_match(
            baseline_value, targets,
        ):
            incomplete(baseline_name, "TARGET_MISMATCH")
            return

        final_value = None
        actual_final_pin = None
        final_phase_name = None
        final_result = None
        try:
            final_result = attempt_observation.read_snapshot(
                self.c.state_dir, identity, final_name,
                expected_phases={attempt_observation.PHASE_FINAL},
            )
        except attempt_observation.ObservationError:
            incomplete(final_name, "FINAL_INVALID")
            return
        except Exception:
            incomplete(final_name, "FINAL_INVALID")
            return
        if final_result is not None:
            if not is_attempt and launch_mode != "LAUNCHED":
                if launch_mode == "NOT_STARTED":
                    incomplete(final_name, "EVIDENCE_CONFLICT")
                else:
                    incomplete(final_name, "CHECK_LAUNCH_UNCERTAIN")
                return
            final_value, actual_final_pin = final_result
            final_phase_name = final_name
            if final_pin_hint is not None:
                try:
                    expected_final = attempt_observation._pin(final_pin_hint)
                except attempt_observation.ObservationError:
                    incomplete(final_name, "FINAL_PIN_INVALID")
                    return
                if expected_final != actual_final_pin:
                    incomplete(final_name, "FINAL_PIN_INVALID")
                    return
            if not attempt_observation.snapshot_targets_match(final_value, targets):
                incomplete(final_name, "TARGET_MISMATCH")
                return
        else:
            if final_pin_hint is not None:
                incomplete(final_name, "FINAL_MISSING")
                return
            if not is_attempt:
                if launch_mode == "NOT_STARTED":
                    incomplete(final_name, "CHECK_NOT_STARTED")
                    return
                if launch_mode != "LAUNCHED":
                    incomplete(final_name, "CHECK_LAUNCH_UNCERTAIN")
                    return
            try:
                recovery_result = attempt_observation.read_snapshot(
                    self.c.state_dir, identity, recovery_name,
                    expected_phases={attempt_observation.PHASE_RECOVERY_FINAL},
                )
            except attempt_observation.ObservationError:
                incomplete(recovery_name, "RECOVERY_FINAL_INVALID")
                return
            except Exception:
                incomplete(recovery_name, "RECOVERY_FINAL_INVALID")
                return
            if recovery_result is not None:
                final_value, actual_final_pin = recovery_result
                final_phase_name = recovery_name
                if not attempt_observation.snapshot_targets_match(
                    final_value, targets,
                ):
                    incomplete(recovery_name, "TARGET_MISMATCH")
                    return
            else:
                if not capture_allowed:
                    code = capture_block_code
                    if code is None:
                        if is_attempt:
                            return
                        code = "CHECK_LAUNCH_UNCERTAIN"
                    incomplete(recovery_name if is_attempt else final_name, code)
                    return
                try:
                    actual_final_pin, _envelope = (
                        attempt_observation.capture_and_write_snapshot(
                            self.c.state_dir, identity, recovery_name,
                            attempt_observation.PHASE_RECOVERY_FINAL, targets,
                        )
                    )
                    final_read = attempt_observation.read_snapshot(
                        self.c.state_dir, identity, recovery_name,
                        expected_phases={attempt_observation.PHASE_RECOVERY_FINAL},
                    )
                    if final_read is None:
                        raise attempt_observation.ObservationError(
                            "RECOVERY_FINAL_INVALID",
                        )
                    final_value, _pin = final_read
                    final_phase_name = recovery_name
                except (KeyboardInterrupt, SystemExit):
                    raise
                except attempt_observation.ObservationError as exc:
                    incomplete(recovery_name, exc.code)
                    return
                except Exception:
                    incomplete(recovery_name, "RECOVERY_FINAL_INVALID")
                    return
        if final_value is None or actual_final_pin is None or final_phase_name is None:
            return

        comparison_path = None
        try:
            directory = attempt_observation.evidence_directory(
                self.c.state_dir, pid, attempt_id, create=False,
            )
            comparison_path = directory / comparison_name
        except Exception:
            comparison_path = None
        if comparison_path is not None and (
            comparison_path.exists() or comparison_path.is_symlink()
        ):
            try:
                attempt_observation.read_comparison(
                    self.c.state_dir, identity, comparison_name,
                    baseline_value, actual_baseline_pin,
                    final_value, actual_final_pin,
                )
            except attempt_observation.ObservationError as exc:
                code = (
                    "COMPARISON_PIN_MISMATCH"
                    if exc.code == "COMPARISON_PIN_MISMATCH"
                    else "COMPARISON_INVALID"
                )
                incomplete(comparison_name, code)
            except Exception:
                incomplete(comparison_name, "COMPARISON_INVALID")
            return
        if attempt_observation.read_incomplete(
            self.c.state_dir, identity, comparison_name,
        ) is not None:
            return
        try:
            attempt_observation.publish_comparison(
                self.c.state_dir, identity, comparison_name,
                baseline_name, final_phase_name,
                baseline_pin=actual_baseline_pin, final_pin=actual_final_pin,
            )
        except (KeyboardInterrupt, SystemExit):
            raise
        except attempt_observation.ObservationError as exc:
            incomplete(comparison_name, exc.code)
        except Exception:
            incomplete(comparison_name, "COMPARISON_INVALID")

    def _observation_refusal(self, pid: str):
        from .engine import StopWorkflow

        return StopWorkflow(f"RECOVERY_ATTEMPT_OBSERVATION_INVALID: {pid}")

    def _observation_artifacts_name(self, pid: str) -> str:
        try:
            return self.c._work_name(pid)
        except Exception:
            return pid

    def _validate_observation_admission(
        self, pid: str, record: object,
    ) -> dict | None:
        if not isinstance(record, dict):
            return None
        stage = record.get("stage")
        if not isinstance(stage, str) or stage not in attempt_observation.COVERED_STAGES:
            return None
        attempt_id = record.get("id")
        if not isinstance(attempt_id, str) or not attempt_id:
            raise self._observation_refusal(pid)
        try:
            _status, marker = attempt_observation.validate_admitted_marker(
                self.c.state_dir, record, pr_id=pid, stage=stage,
                attempt_id=attempt_id,
                artifacts_name=self._observation_artifacts_name(pid),
            )
        except (ValueError, TypeError):
            raise self._observation_refusal(pid) from None
        return marker

    def _preflight_current_attempt_observations(self) -> None:
        """Read-only consistency check before fixture recovery can rewrite a journal."""
        for pr in self.c.config["prs"]:
            pid = pr["id"]
            entry = self.c.state.get("prs", {}).get(pid)
            record = entry.get("execution") if isinstance(entry, dict) else None
            if not isinstance(record, dict):
                continue
            stage = record.get("stage")
            if not isinstance(stage, str) or stage not in attempt_observation.COVERED_STAGES:
                continue
            self._validate_observation_admission(pid, record)

    def _observation_has_pending(self, pid: str, record: dict) -> bool:
        if not isinstance(record, dict):
            return False
        stage = record.get("stage")
        if not isinstance(stage, str) or stage not in attempt_observation.COVERED_STAGES:
            return False
        marker = self._validate_observation_admission(pid, record)
        if marker is None:
            return False
        attempt_id = record.get("id")
        if not isinstance(attempt_id, str) or not attempt_id:
            raise self._observation_refusal(pid)
        baseline = marker.get("baseline") or marker.get("baseline_pin")
        if baseline is not None:
            return True
        try:
            directory = attempt_observation.evidence_directory(
                self.c.state_dir, pid, attempt_id, create=False,
            )
            return directory.exists() or directory.is_symlink()
        except (ValueError, TypeError):
            return True

    def _reconcile_attempt_observation(self, pid: str, record: dict) -> None:
        self._require_observation_lock()
        if not isinstance(record, dict):
            return
        stage = record.get("stage")
        if not isinstance(stage, str) or stage not in attempt_observation.COVERED_STAGES:
            return
        marker = self._validate_observation_admission(pid, record)
        if marker is None:
            return
        attempt_id = record.get("id")
        if not isinstance(attempt_id, str) or not attempt_id:
            raise self._observation_refusal(pid)
        validated = marker
        attempt_identity = attempt_observation.identity_from_marker(
            self.c.state_dir, marker, pr_id=pid,
            stage=stage, attempt_id=attempt_id,
        )
        capture_allowed, capture_block = (
            self._observation_attempt_capture_eligibility(pid, record)
        )
        if not capture_allowed and capture_block is None:
            # Actively running or unknown saved process: existing recovery
            # guards own the refusal and no observation is published.
            return
        selected_worktree = str(self.c.wt(pid))
        saved_worktree = record.get("worktree")
        target_error = (
            "worktree" in record
            and saved_worktree is not None
            and saved_worktree != selected_worktree
        )
        targets = [{"kind": "WORKTREE", "path": selected_worktree}]
        try:
            self._reconcile_one_observation_slot(
                pid, attempt_id, attempt_identity,
                check_index=None,
                baseline_pin=validated.get("baseline"),
                final_pin_hint=validated.get("final"),
                targets=targets,
                target_error=target_error,
                capture_allowed=capture_allowed,
                capture_block_code=capture_block,
            )
        except (KeyboardInterrupt, SystemExit):
            raise
        except Exception:
            pass
        # Check-level observations, including fixture-aware worker captures.
        try:
            checks = self._observation_check_locations(
                pid, attempt_id, selected_worktree,
            )
        except Exception:
            checks = {}
        for index in sorted(checks):
            entry = checks[index]
            if entry.get("conflict"):
                try:
                    identity = attempt_observation.check_identity(
                        attempt_identity, index,
                    )
                    code = entry.get("conflict_code") or "EVIDENCE_CONFLICT"
                    filename = attempt_observation.attempt_name(
                        "baseline" if entry.get("baseline_conflict") else "final",
                        index,
                    )
                    attempt_observation.write_incomplete(
                        self.c.state_dir, identity, filename, code,
                    )
                except Exception:
                    pass
                continue
            try:
                identity = attempt_observation.check_identity(
                    attempt_identity, index,
                )
            except (ValueError, TypeError):
                continue
            worktree = selected_worktree
            directory = self._observation_check_directory(
                pid, attempt_id, index, entry,
            )
            check_targets = [
                {"kind": "WORKTREE", "path": worktree},
                {"kind": "CHECK_DIR", "path": str(directory)},
            ]
            launch_mode = entry.get("launch_mode", "AMBIGUOUS")
            if launch_mode == "LAUNCHED":
                check_capture_allowed = capture_allowed
                check_block = capture_block or "CHECK_LAUNCH_UNCERTAIN"
            elif launch_mode == "NOT_STARTED":
                check_capture_allowed = False
                check_block = None
            else:
                check_capture_allowed = False
                check_block = "CHECK_LAUNCH_UNCERTAIN"
            try:
                self._reconcile_one_observation_slot(
                    pid, attempt_id, identity,
                    check_index=index,
                    baseline_pin=entry.get("baseline"),
                    final_pin_hint=entry.get("final"),
                    targets=check_targets,
                    target_error=target_error,
                    capture_allowed=check_capture_allowed,
                    capture_block_code=check_block,
                    launch_mode=launch_mode,
                    launched=bool(entry.get("launched")),
                )
            except (KeyboardInterrupt, SystemExit):
                raise
            except Exception:
                pass

    def _reconcile_attempt_observations(self) -> None:
        """Finish bounded observations for current covered attempts only."""
        self._require_observation_lock()
        for pr in self.c.config["prs"]:
            pid = pr["id"]
            entry = self.c.state.get("prs", {}).get(pid)
            record = entry.get("execution") if isinstance(entry, dict) else None
            if not isinstance(record, dict):
                continue
            if record.get("stage") not in attempt_observation.COVERED_STAGES:
                continue
            if not self._observation_has_pending(pid, record):
                # Admission marker only: no baseline pin or evidence was ever
                # published, so there is no unfinished capture to reconcile.
                continue
            self._reconcile_attempt_observation(pid, record)

    def reconcile(self) -> None:
        """No agent is invoked until all RUNNING attempts have been resolved."""
        try:
            fixture_selection.validate_orchestrator_state(self.c)
        except fixture_selection.FixtureSelectionError as exc:
            from .engine import StopWorkflow

            raise StopWorkflow(str(exc)) from None
        parked = roadmap_suspension.suspended(self.c)
        self._preflight_current_attempt_observations()
        self._reconcile_workflow_fixtures()
        for pr in self.c.config["prs"]:
            pid = pr["id"]
            ent = self.c.state["prs"].get(pid, {})
            record = ent.get("execution")
            if parked and pid == parked[0].pid:
                continue
            if (
                isinstance(record, dict)
                and record.get("status") == "FAILED"
                and record.get("stage") in attempt_observation.COVERED_STAGES
                and self._observation_has_pending(pid, record)
            ):
                # Current failed covered attempt: reconcile evidence only
                # after the existing fixture pass, before any retry/admission.
                self._reconcile_attempt_observation(pid, record)
            if roadmap_suspension.RETURN in ent:
                roadmap_suspension.check_return(self.c, pid)
                continue
            ref = ent.get(base_reconciliation.KEY)
            if isinstance(ref, dict) and ref.get("phase") == "PREPARED":
                base_reconciliation.prepare_pending(self.c, pid)
                continue
            if (base_reconciliation.publication_candidate(record)
                    and record.get("status") == "FAILED" and ent.get(base_reconciliation.KEY) is not None):
                if pr.get("status") != "DONE" and roadmap_hold_reason(pr, ent) is None:
                    self.recover_failed_publication(pr, record)
                continue
            if record is None and ent.get("stage") in {
                "CODE", "CODE_FIXUP", "VERIFY", "PUBLISH", "WAIT_CI", "REVIEW", "REPLAN", "BLOCKER",
            }:
                # Old versions have no per-invocation evidence. Never execute
                # a potentially repeated step merely because its stage exists.
                from .engine import StopWorkflow
                raise StopWorkflow(f"RECOVERY_LEGACY_STATE_REQUIRES_RECONCILIATION: {pid}")
            if ("provider_backoff" in ent or isinstance(record, dict) and record.get("provider_failure") is not None):
                if pr.get("status") != "DONE" and roadmap_hold_reason(pr, ent) is None:
                    from .engine import StopWorkflow
                    try:
                        if provider_backoff.ensure_pending(self.c, pr):
                            continue
                    except (ValueError, OSError, RuntimeError, KeyError, TypeError,
                            subprocess.TimeoutExpired) as exc:
                        raise StopWorkflow(f"RECOVERY_PROVIDER_BACKOFF_REFUSED: {pid}: {exc}") from exc
            if publication_recovery_candidate(ent):
                if pr.get("status") != "DONE" and roadmap_hold_reason(pr, ent) is None:
                    self.recover_failed_publication(pr, record)
                continue
            if verification_recovery.KEY in ent:
                if pr.get("status") != "DONE" and roadmap_hold_reason(pr, ent) is None:
                    from .engine import StopWorkflow
                    try:
                        verification_recovery.admit(self.c, pr)
                    except (ValueError, OSError, RuntimeError, KeyError, TypeError, subprocess.TimeoutExpired) as exc:
                        raise StopWorkflow(f"RECOVERY_VERIFY_CORRECTION_REFUSED: {pid}: {exc}") from exc
                continue
            if blocker_handler.verify_deferred(ent):
                if pr.get("status") != "DONE" and roadmap_hold_reason(pr, ent) is None:
                    blocker_handler.retry_deferred_verify(self.c, pid)
                continue
            if preflight_retry_candidate(ent) or verification_retry_candidate(ent):
                if pr.get("status") != "DONE" and roadmap_hold_reason(pr, ent) is None:
                    if (ent.get("stage") == "VERIFY" and verification_recovery.blocker_source(record)
                            and blocker_handler.schedule(self.c, pid, record["reason_code"])):
                        continue
                    self.retry_failed_stage(pr, record)
                continue
            if (coding_recovery.candidate(ent) or coding_recovery.legacy_credit_candidate(ent)
                    or "pending_coding_recovery" in ent):
                if pr.get("status") != "DONE" and roadmap_hold_reason(pr, ent) is None:
                    from .engine import AttemptBudgetBlocked, StopWorkflow
                    try:
                        coding_recovery.admit(self.c, pr)
                    except AttemptBudgetBlocked:
                        raise
                    except (StopWorkflow, ValueError, OSError, RuntimeError, KeyError, TypeError,
                            subprocess.TimeoutExpired) as exc:
                        raise StopWorkflow(f"RECOVERY_CODING_RETRY_REFUSED: {pid}: {exc}") from exc
                continue
            if protocol_retry.candidate(ent):
                if pr.get("status") != "DONE" and roadmap_hold_reason(pr, ent) is None:
                    try:
                        protocol_retry.admit(self.c, pr)
                    except (ValueError, OSError, RuntimeError, KeyError, TypeError) as exc:
                        from .engine import StopWorkflow
                        raise StopWorkflow(f"RECOVERY_PROTOCOL_RETRY_REFUSED: {pid}: {exc}") from exc
                continue
            if merge_execution.recovery_candidate(ent):
                if pr.get("status") != "DONE" and roadmap_hold_reason(pr, ent) is None:
                    merge_execution.recover_failed(self.c, pr, record)
                continue
            if hosted_ci.retry_authorized_poll(self.c, pr, record):
                continue
            if isinstance(record, dict) and record.get("status") == "FAILED":
                if self._fixture_pre_admission_retry(pid, record):
                    continue
                if self._fixture_verify_prelaunch_retry(pid, record):
                    continue
                if ent.get("stage") == record.get("stage"):
                    from .engine import StopWorkflow
                    raise StopWorkflow(f"RECOVERY_FAILED_ATTEMPT_REQUIRES_RECONCILIATION: {pid}")
            if not isinstance(record, dict) or record.get("status") != "RUNNING":
                continue
            try:
                record = validate_attempt(record, pid)
            except RecoveryError as exc:
                self.block(pid, str(exc))
            if not config_history.verify_live_admission(self.c, pid, record):
                self.block(pid, "RECOVERY_ROUTING_EVIDENCE_MISMATCH")
            path = self.c._attempt_path(pid, record["id"])
            try:
                if not path.is_file():
                    self.block(pid, "RECOVERY_AUDIT_MISSING")
                if path.is_symlink() or path.stat().st_size > 1024 * 1024:
                    self.block(pid, "RECOVERY_AUDIT_UNTRUSTED")
                audited = json.loads(path.read_text(encoding="utf-8"))
                if (not isinstance(audited, dict) or audited.get("id") != record["id"]
                        or audited.get("stage") != record["stage"]):
                    self.block(pid, "RECOVERY_AUDIT_MISMATCH")
            except (OSError, ValueError, TypeError):
                self.block(pid, "RECOVERY_AUDIT_UNREADABLE")
            if any(record.get(key) != audited.get(key) for key in (
                    "configuration_revision", "agent_identity", "selected_adapter", "matched_from_attempt")):
                self.block(pid, "RECOVERY_ROUTING_EVIDENCE_MISMATCH")
            if record["stage"] in ("REVIEW", "WAIT_CI") and any(
                    record.get(key) != audited.get(key) for key in ("review_observation", "review_stop", "rejected_ci", "hosted_ci", "hosted_ci_findings", "structured_response", "pending_replan")):
                self.block(pid, "RECOVERY_PARALLEL_EVIDENCE_MISMATCH")
            if (record["stage"] == "VERIFY" and not self._fixture_verify_linked(pid, pr, record)
                    and any(record.get(key) != audited.get(key) for key in ("launch_state", "process"))):
                self.block(pid, "RECOVERY_VERIFY_PROCESS_MISMATCH")
            if record["stage"] == "PUBLISH" and (
                    record.get("baseline") != audited.get("baseline")
                    or record.get("worktree") != audited.get("worktree")
                    or record.get("publication") != audited.get("publication")):
                self.block(pid, "RECOVERY_PUBLISH_AUDIT_MISMATCH")
            if record["stage"] == "WAIT_MERGE" and any(
                    record.get(key) != audited.get(key) for key in ("baseline", "worktree", "merge_intent", "merge_returncode")):
                self.block(pid, "RECOVERY_MERGE_AUDIT_MISMATCH")
            process = record.get("process")
            if process is not None:
                status = process_status(process)
                if status == "ACTIVE":
                    self.block(pid, "RECOVERY_PREVIOUS_PROCESS_ACTIVE")
                if status == "UNKNOWN":
                    self.block(pid, "RECOVERY_PROCESS_IDENTITY_UNKNOWN")
            if ("prompt_input" in record or "prompt_provenance_version" in record
                    or "prompt_input" in audited or "prompt_provenance_version" in audited):
                if (record.get("prompt_provenance_version") != 1
                        or audited.get("prompt_provenance_version") != 1
                        or record.get("prompt_input") != audited.get("prompt_input")):
                    self.block(pid, "RECOVERY_PROMPT_JOURNAL_MISMATCH")
                try:
                    validate_prompt_input(
                        self.c._input_dir(pid), attempt_id=record["id"], pr_id=pid,
                        stage=record["stage"], raw=record.get("prompt_input"),
                    )
                except PromptArtifactError:
                    self.block(pid, "RECOVERY_PROMPT_EVIDENCE_INVALID")
            stage = ent.get("stage")
            if (
                record["stage"] in attempt_observation.COVERED_STAGES
                and self._observation_has_pending(pid, record)
            ):
                self._reconcile_attempt_observation(pid, record)
            if stage != record["stage"]:
                self._changed_stage(pid, record, stage)
            else:
                self._same_stage(pr, record)
