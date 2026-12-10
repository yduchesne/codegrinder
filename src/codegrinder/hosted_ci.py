"""SHA-bound hosted qualification, bounded CI recovery and explicit continuation."""
from __future__ import annotations

import json
import re
import subprocess
import time
from pathlib import Path
from typing import Any

from . import publication, parallel_review, ci_retry
from .operator_resume import _validate_admissions
from .prompt_artifacts import read_snapshot, source_entry, validate_prompt_input
from .recovery import process_status, worktree_snapshot
from .selection_override import selected_pr, selection_conflicts
from .step_results import StepExecutionError, StepResult

BUCKETS = frozenset({"pass", "fail", "pending", "cancel", "skipping"})
MAX_FAILED_JOBS = 12
QUERY_ATTEMPTS = 3


def _identity(orch: Any, pid: str, wt: Path) -> tuple[str, str]:
    from .engine import git, run, require_clean, StopWorkflow
    entry = orch.entry(pid)
    head, number, url = (entry.get(k) for k in ("published_head", "pr_number", "pr_url"))
    if (not publication.sha_valid(head) or type(number) is not int or number < 1
            or not isinstance(url, str) or entry.get("accepted_head") is not None
            or entry.get("merge_requested")):
        raise StopWorkflow("CI_PUBLICATION_IDENTITY_INVALID")
    require_clean(wt)
    repository = publication.origin_repository(wt, git)
    publication.confirm(wt, sha=head, branch=orch._branch(pid), base=orch.config["base_branch"],
                        number=number, url=url, prior_head=None, git_fn=git, run_fn=run)
    return repository, head


def _required_rows(raw: object, required: list[str]) -> list[dict]:
    if not required or len(set(required)) != len(required):
        raise ValueError("CI_REQUIRED_CHECKS_INVALID")
    if not isinstance(raw, list) or any(not isinstance(row, dict) for row in raw):
        raise ValueError("CI_STATUS_INVALID")
    rows = []
    for name in required:
        matches = [row for row in raw if row.get("name") == name]
        if len(matches) > 1:
            raise ValueError("CI_CHECK_NAME_AMBIGUOUS")
        if not matches:
            rows.append({"name": name, "bucket": "pending", "link": ""})
            continue
        item = matches[0]
        bucket, link = item.get("bucket"), item.get("link", "")
        if not isinstance(bucket, str) or bucket not in BUCKETS or not isinstance(link, str) or len(link) > 2048:
            raise ValueError("CI_STATUS_INVALID")
        rows.append({"name": name, "bucket": bucket, "link": link})
    return rows


def _query(orch: Any, pid: str, wt: Path, repo: str) -> list[dict]:
    from .engine import run, StopWorkflow
    required = orch.config["required_checks"]
    if not required:
        raise StopWorkflow("NO_REQUIRED_CI_CONFIGURED: specify required_checks before publication")
    for attempt in range(QUERY_ATTEMPTS):
        try:
            result = run(["gh", "pr", "checks", str(orch.entry(pid)["pr_number"]), "--repo", repo,
                          "--json", "name,bucket,link"], wt, timeout=30, check=False)
            # gh returns 8 for pending and 1 for failed checks. Accept only a
            # complete, valid JSON response, not stderr or an exit code alone.
            if (result.returncode == 1 and not result.stdout.strip()
                    and re.fullmatch(r"no checks reported on the .+ branch", result.stderr.strip(), re.IGNORECASE)):
                return _required_rows([], required)
            if result.returncode in (0, 1, 8) and result.stdout.strip():
                try:
                    raw = json.loads(result.stdout)
                except ValueError:
                    raw = None
                if raw is not None:
                    return _required_rows(raw, required)
        except (OSError, subprocess.TimeoutExpired):
            pass
        if attempt + 1 < QUERY_ATTEMPTS:
            time.sleep(2)
    raise StepExecutionError("CI_STATUS_UNAVAILABLE", "ENVIRONMENT", "bounded hosted CI query retries exhausted")


def _failure_findings(wt: Path, repo: str, head: str, rows: list[dict], *,
                      include_nonqualifying: bool = False) -> tuple[list[dict], bool]:
    """Collect all bounded observations from exact-HEAD failed required runs.

    A missing job log or infrastructure error must not erase independently
    actionable failures from other jobs. Without any verified actionable
    diagnostic, however, the required gate still stops for reconciliation.
    """
    from .engine import run
    from .authentication import AuthenticationFailure
    runs: dict[int, list[tuple[int, str, str]]] = {}
    findings: list[dict] = []
    required_failures = [row for row in rows if row["bucket"] == "fail"
                         or (include_nonqualifying and row["bucket"] in {"cancel", "skipping"})]

    def unavailable(name: str, index: int, reason: str) -> dict:
        return {"id": f"CI-REQUIRED-{index}", "severity": "high", "file": "<hosted-ci>",
                "description": f"Required check {name} failed at {head}",
                "required_fix": "Investigate the failed check; diagnostic evidence was incomplete. "
                                "Do not infer a source defect from status alone or weaken the check.",
                "classification": "UNKNOWN", "diagnostics": reason, "log_tail": ""}

    for index, row in enumerate(required_failures):
        match = re.fullmatch(r"https://" + re.escape(repo) + r"/actions/runs/([0-9]+)/job/([0-9]+)",
                             row["link"], flags=re.IGNORECASE)
        if match is None:
            if row["bucket"] == "fail":
                findings.append(unavailable(row["name"], index, "RUN_ID_UNAVAILABLE"))
            continue
        run_id, job_id = map(int, match.groups())
        runs.setdefault(run_id, []).append((job_id, row["name"], row["bucket"]))
    observed: set[tuple[int, int]] = set()
    job_count = 0
    for run_id, expected in sorted(runs.items())[:parallel_review.MAX_RUNS]:
        try:
            response = run(["gh", "run", "view", str(run_id), "--repo", repo,
                            "--json", "databaseId,headSha,status,conclusion,jobs,url,event"],
                           wt, timeout=60, check=False)
            data = json.loads(response.stdout)
        except (OSError, subprocess.TimeoutExpired, ValueError, AuthenticationFailure):
            continue
        if (response.returncode or not isinstance(data, dict) or data.get("databaseId") != run_id
                or data.get("headSha") != head or data.get("event") != "pull_request"
                or not isinstance(data.get("url"), str)
                or data["url"].lower() != f"https://{repo}/actions/runs/{run_id}".lower()
                or not isinstance(data.get("jobs"), list)):
            continue
        jobs = data["jobs"]
        if any(not isinstance(j, dict) or type(j.get("databaseId")) is not int or j["databaseId"] < 1
               or not isinstance(j.get("name"), str) or not isinstance(j.get("status"), str)
               or (j.get("conclusion") is not None and not isinstance(j.get("conclusion"), str))
               for j in jobs) or len({j["databaseId"] for j in jobs}) != len(jobs):
            continue
        failed = [j for j in jobs if j["status"] == "completed"
                  and j.get("conclusion") in parallel_review.FAILED_JOB_CONCLUSIONS]
        conclusions = {"fail": parallel_review.FAILED_JOB_CONCLUSIONS,
                       "cancel": {"cancelled"}, "skipping": {"skipped", "neutral"}}
        if not all(any(j["databaseId"] == jid and j["name"] == name and j["status"] == "completed"
                       and j.get("conclusion") in conclusions[bucket] for j in jobs)
                   for jid, name, bucket in expected):
            continue
        # Diagnose completed children even when another job keeps the run
        # active. No need to wait for non-required jobs after the gate fails.
        remaining = max(0, MAX_FAILED_JOBS - job_count)
        for job in failed[:remaining]:
            findings.append(parallel_review._failed_job(wt, repo, head, run_id, job))
            observed.add((run_id, job["databaseId"]))
            job_count += 1
        if len(failed) > remaining:
            # The required check placeholders below also preserve unresolved
            # required failures; this marker covers omitted non-required children.
            findings.append({"id": f"CI-TRUNCATED-{run_id}", "severity": "high", "file": "<hosted-ci>",
                             "description": f"Additional failed jobs in run {run_id} exceed the diagnostic bound",
                             "required_fix": "Inspect remaining failed jobs for actionable failures.",
                             "classification": "UNKNOWN", "diagnostics": "TRUNCATED", "log_tail": ""})
    for index, row in enumerate(required_failures):
        match = re.fullmatch(r"https://" + re.escape(repo) + r"/actions/runs/([0-9]+)/job/([0-9]+)",
                             row["link"], flags=re.IGNORECASE)
        if row["bucket"] == "fail" and match and (int(match[1]), int(match[2])) not in observed:
            findings.append(unavailable(row["name"], index, "JOB_DIAGNOSTICS_UNAVAILABLE"))
    return findings, any(f["classification"] == "NEGATIVE" for f in findings)


def poll(orch: Any, pr: dict, wt: Path) -> bool:
    from .engine import OutcomeBlocked
    pid = pr["id"]
    repo, head = _identity(orch, pid, wt)
    entry = orch.entry(pid)
    record = entry["execution"]
    decision = parallel_review.current_decision(orch, pid, head)
    if decision is not None and decision["verdict"] == "CHANGES_REQUIRED":
        return parallel_review.rejected_review(orch, pr, wt, repo, head, decision)
    rows = _query(orch, pid, wt, repo)
    if _identity(orch, pid, wt) != (repo, head):
        raise ValueError("CI_HEAD_CHANGED")
    evidence = {"attempt_id": record["id"], "head": head, "checks": rows}
    orch._update_attempt(pid, hosted_ci=evidence)
    if any(row["bucket"] == "pending" for row in rows):
        orch._record_step_result(pid, stage="WAIT_CI", outcome="PENDING", verdict="CI_PENDING")
        print(f"[{pid}] " + ("Independent review passed. " if decision is not None else "")
              + "Waiting for required hosted CI.")
        return False
    if all(row["bucket"] == "pass" for row in rows):
        orch.logs.ci_summary(pid, [], passed=True)
        orch._record_step_result(pid, stage="WAIT_CI", outcome="POSITIVE", verdict="CI_PASSED")
        entry["hosted_ci"] = evidence
        if decision is None:
            # A legacy pre-review WAIT_CI checkpoint (or an explicit resume
            # from REVIEW_STOP) still needs a fresh independent review.
            orch.transition(pid, "REVIEW", "required hosted CI passed for published HEAD; review required")
        else:
            entry["accepted_head"] = head
            orch.transition(pid, "WAIT_MERGE", "independent review and required hosted CI passed for published HEAD")
        return True
    findings: list[dict] = []
    actionable = False
    review_passed = decision is not None and decision["verdict"] == "PASS"
    if any(row["bucket"] == "fail" for row in rows) or review_passed:
        findings, actionable = _failure_findings(wt, repo, head, rows, include_nonqualifying=review_passed)
    for index, row in enumerate(rows):
        if row["bucket"] in ("cancel", "skipping"):
            findings.append({"id": f"CI-NONQUALIFYING-{index}", "severity": "high", "file": "<hosted-ci>",
                             "description": f"Required check {row['name']} was {row['bucket']} at {head}",
                             "required_fix": "Investigate the missing qualification; do not treat cancellation "
                                             "or skipping as a source failure or waive the required check.",
                             "classification": "UNKNOWN", "diagnostics": "UNAVAILABLE", "log_tail": ""})
    if _identity(orch, pid, wt) != (repo, head):
        raise ValueError("CI_HEAD_CHANGED")
    orch._update_attempt(pid, hosted_ci_findings=findings)
    if not actionable and review_passed and ci_retry.recover(orch, pid, wt, repo, head, rows):
        orch._record_step_result(pid, stage="WAIT_CI", outcome="PENDING", verdict="CI_PENDING")
        return False
    orch.logs.ci_summary(pid, findings)
    if not actionable:
        orch._record_step_result(pid, stage="WAIT_CI", outcome="BLOCKED", verdict="CI_OPERATOR_REQUIRED")
        raise OutcomeBlocked("CI_OPERATOR_REQUIRED: cancelled, skipped, unavailable or unclassified required CI")
    orch._record_step_result(pid, stage="WAIT_CI", outcome="NEGATIVE", verdict="CI_FAILED")
    orch._start_replan(pid, source="hosted_ci", findings=findings, reviewed_head=head,
                       summary="Required hosted CI failed; independently diagnose the pinned job observations")
    return True


def recover_failed_poll(orch: Any, pr: dict, wt: Path, record: dict) -> bool:
    """Finish an already journaled CI-failure handoff without requerying."""
    result = record.get("step_result")
    if not isinstance(result, dict) or result.get("verdict") != "CI_FAILED":
        return False
    pid = pr["id"]
    _, head = _identity(orch, pid, wt)
    evidence, findings = record.get("hosted_ci"), record.get("hosted_ci_findings")
    step = StepResult(**result)
    if (not isinstance(evidence, dict) or evidence.get("head") != head
            or evidence.get("attempt_id") != record["id"] or not isinstance(findings, list) or not findings
            or not all(isinstance(f, dict) for f in findings)
            or (step.stage, step.step, step.attempt_id, step.execution_status, step.functional_outcome)
                != ("WAIT_CI", "wait_ci", record["id"], "SUCCEEDED", "NEGATIVE")
            or [r for r in orch.entry(pid).get("step_results", []) if r.get("attempt_id") == record["id"]] != [result]):
        raise ValueError("CI_FAILURE_EVIDENCE_INVALID")
    rows = _required_rows(evidence.get("checks"), orch.config["required_checks"])
    if (rows != evidence["checks"] or not any(row["bucket"] in {"fail", "cancel", "skipping"} for row in rows)
            or not any(f.get("classification") == "NEGATIVE" for f in findings)):
        raise ValueError("CI_FAILURE_EVIDENCE_INVALID")
    decision = parallel_review.current_decision(orch, pid, head)
    if decision is not None and decision["verdict"] != "PASS":
        raise ValueError("CI_REVIEW_QUALIFICATION_INVALID")
    orch._start_replan(pid, source="hosted_ci", findings=findings, reviewed_head=head,
                       summary="Required hosted CI failed; independently diagnose the pinned job observations")
    return True


def _valid_pass(orch: Any, entry: dict, record: dict, head: str) -> dict:
    evidence = entry.get("hosted_ci")
    if (not isinstance(evidence, dict) or evidence != record.get("hosted_ci")
            or evidence.get("head") != head or evidence.get("attempt_id") != record.get("id")
            or record.get("stage") != "WAIT_CI"):
        raise ValueError("CI_PASS_EVIDENCE_INVALID")
    rows = _required_rows(evidence.get("checks"), orch.config["required_checks"])
    result = StepResult(**record["step_result"])
    if (rows != evidence["checks"] or not all(row["bucket"] == "pass" for row in rows)
            or result.attempt_id != record["id"] or result.stage != "WAIT_CI" or result.step != "wait_ci"
            or (result.execution_status, result.functional_outcome, result.verdict)
                != ("SUCCEEDED", "POSITIVE", "CI_PASSED")):
        raise ValueError("CI_PASS_EVIDENCE_INVALID")
    return evidence


def review_evidence(orch: Any, pid: str, head: str, sources: list[dict]) -> dict | None:
    entry = orch.entry(pid)
    evidence = entry.get("hosted_ci")
    if evidence is None:
        # Normally CI is still running. A previously qualified legacy
        # checkpoint may supply evidence, but absence is not a reviewer STOP.
        return None
    if not isinstance(evidence, dict):
        raise ValueError("CI_PASS_EVIDENCE_INVALID")
    aid = evidence.get("attempt_id")
    if not isinstance(aid, str) or not aid:
        raise ValueError("CI_PASS_EVIDENCE_INVALID")
    record = publication.read_audit(orch, pid, aid)
    result = _valid_pass(orch, entry, record, head)
    if record.get("status") not in ("SUCCEEDED", "RECOVERED") or record.get("stage_after") != "REVIEW":
        raise ValueError("CI_PASS_EVIDENCE_INVALID")
    if [item for item in entry.get("step_results", []) if item.get("attempt_id") == aid] != [record["step_result"]]:
        raise ValueError("CI_PASS_EVIDENCE_INVALID")
    path = orch._attempt_path(pid, aid)
    payload = read_snapshot(path)
    if json.loads(payload) != record:
        raise ValueError("CI_PASS_EVIDENCE_INVALID")
    sources.append(source_entry("hosted_ci", path, payload))
    return result


def validate_transition(orch: Any, pid: str, record: dict, stage: str) -> None:
    entry = orch.entry(pid)
    head = entry.get("published_head")
    if stage in ("REVIEW", "WAIT_MERGE"):
        _valid_pass(orch, entry, record, head)
        if stage == "WAIT_MERGE":
            decision = parallel_review.current_decision(orch, pid, head)
            if decision is None or decision["verdict"] != "PASS" or entry.get("accepted_head") != head:
                raise ValueError("CI_REVIEW_QUALIFICATION_INVALID")
    elif stage == "REPLAN":
        if record.get("rejected_ci") is not None:
            parallel_review.validate_replan_transition(orch, pid, record)
            return
        result = StepResult(**record["step_result"])
        feedback = orch._load_feedback(pid, entry["fixups"], role="current_feedback")
        if (result.attempt_id != record["id"] or result.stage != "WAIT_CI"
                or (result.execution_status, result.functional_outcome, result.verdict)
                    != ("SUCCEEDED", "NEGATIVE", "CI_FAILED")
                or feedback.get("source") != "hosted_ci" or feedback.get("reviewed_head") != head
                or feedback.get("findings") != record.get("hosted_ci_findings")):
            raise ValueError("CI_FAILURE_EVIDENCE_INVALID")


def resume_candidate(entry: dict) -> bool:
    record = entry.get("execution")
    reason = entry.get("stopped_reason")
    if entry.get("stage") != "STOPPED" or not isinstance(record, dict) or not isinstance(reason, str):
        return False
    context = entry.get("active_blocker")
    result = record.get("step_result")
    return bool(
        (record.get("stage") == "REVIEW" and record.get("status") == "SUCCEEDED"
         and reason.startswith("REVIEW_STOP:"))
        or (record.get("stage") == "BLOCKER" and record.get("status") == "SUCCEEDED"
            and reason.startswith("REVIEW_STOP:") and isinstance(context, dict)
            and context.get("source_stage") == "REVIEW" and isinstance(result, dict)
            and result.get("execution_status") == "SUCCEEDED"
            and result.get("functional_outcome") == "BLOCKED"
            and result.get("verdict") == "OPERATOR_REQUIRED")
        or (record.get("stage") == "WAIT_CI" and (
            (record.get("status") == "SUCCEEDED" and reason.startswith("CI_OPERATOR_REQUIRED:"))
            or (record.get("status") == "FAILED" and reason.startswith("StepExecutionError: CI_STATUS_UNAVAILABLE:"))
        ))
    )


def validate_resume(orch: Any, pid: str, *, pending: bool = False) -> dict:
    """Prove the exact stopped attempt and unchanged publication under the lock."""
    from .engine import git, modified_paths, validate_paths
    pr = selected_pr(orch.config, orch.state, pid)
    if any(c["pr_id"] != pid for c in selection_conflicts(orch.config, orch.state, pid)):
        raise ValueError("CI_RESUME_OTHER_PR_ACTIVE")
    entry = orch.state["prs"].get(pid, {})
    record = entry.get("execution")
    if entry.get("superseded_by") or not isinstance(record, dict):
        raise ValueError("CI_RESUME_NOT_ELIGIBLE")
    history = entry.get("history")
    aid, counter = record.get("id"), entry.get("attempt_counter")
    if (type(counter) is not int or counter < 1 or aid != f"{pid}-{counter:08d}"
            or record.get("pr_id") != pid or record.get("stage_after") != record.get("stage")
            or not record.get("finished_at") or record.get("recovery") is not None
            or not isinstance(history, list) or not history or any(not isinstance(h, dict) for h in history)):
        raise ValueError("CI_RESUME_ATTEMPT_INVALID")
    if pending:
        if (entry.get("stage") != "WAIT_CI" or len(history) < 2
                or history[-1].get("from") != "STOPPED" or history[-1].get("to") != "WAIT_CI"
                or history[-1].get("reason") != f"OPERATOR_RESUME_CI: {aid}"):
            raise ValueError("CI_RESUME_NOT_ELIGIBLE")
        stop = history[-2]
        candidate = dict(entry, stage="STOPPED", stopped_reason=stop.get("reason"))
    else:
        stop = history[-1]
        candidate = entry
    if (not resume_candidate(candidate) or stop.get("from") != record["stage"]
            or stop.get("to") != "STOPPED" or stop.get("reason") != candidate["stopped_reason"]):
        raise ValueError("CI_RESUME_STOP_UNPROVEN")
    if publication.read_audit(orch, pid, aid) != record:
        raise ValueError("CI_RESUME_AUDIT_MISMATCH")
    if record["stage"] == "BLOCKER":
        # The immutable source STOP is distinct from the handler's decision.
        # Validate both, including the publication, before manual continuation.
        from .blocker_handler import deferred_review_source

        source, event = deferred_review_source(orch, pid)
        if (stop.get("handler_attempt_id") != event["attempt_id"]
                or stop.get("source_attempt_id") != source["id"]
                or stop.get("source_stage") != "REVIEW"
                or candidate["stopped_reason"] != source["review_stop"]):
            raise ValueError("CI_RESUME_REVIEW_BLOCKER_INVALID")
        return record
    result = StepResult(**record["step_result"])
    if (result.attempt_id != aid or result.stage != record["stage"]
            or entry.get("last_step_result") != record["step_result"]
            or [item for item in entry.get("step_results", []) if item.get("attempt_id") == aid] != [record["step_result"]]):
        raise ValueError("CI_RESUME_RESULT_INVALID")
    if record["stage"] == "REVIEW":
        if (result.step != "review" or (result.execution_status, result.functional_outcome, result.verdict)
                != ("SUCCEEDED", "BLOCKED", "STOP") or record.get("launch_state") != "LAUNCHED"
                or process_status(record.get("process")) != "EXITED"
                or record.get("prompt_provenance_version") != 1):
            raise ValueError("CI_RESUME_REVIEW_EVIDENCE_INVALID")
        _validate_admissions(orch, pid, entry, record, source_step="review", require_remaining=False)
        validate_prompt_input(orch._input_dir(pid), attempt_id=aid, pr_id=pid,
                              stage="REVIEW", raw=record.get("prompt_input"))
    else:
        if (result.step != "wait_ci" or record.get("launch_state") != "NOT_STARTED"
                or record.get("process") is not None or record.get("attempt_budget") is not None
                or any(a.get("attempt_id") == aid for a in entry.get("step_attempt_admissions", []))):
            raise ValueError("CI_RESUME_POLL_EVIDENCE_INVALID")
        if record["status"] == "FAILED":
            if (result.execution_status != "FAILED" or result.error_code != "CI_STATUS_UNAVAILABLE"
                    or record.get("reason_code") != "CI_STATUS_UNAVAILABLE"):
                raise ValueError("CI_RESUME_RESULT_INVALID")
        elif (result.execution_status, result.functional_outcome, result.verdict) != (
                "SUCCEEDED", "BLOCKED", "CI_OPERATOR_REQUIRED"):
            raise ValueError("CI_RESUME_RESULT_INVALID")
    wt = orch.wt(pid)
    baseline = record.get("baseline")
    if (not isinstance(baseline, dict) or baseline.get("dirty") is not False
            or baseline.get("head") != entry.get("published_head") or record.get("worktree") != str(wt)
            or wt.resolve() != wt or not (wt / ".git").exists()
            or worktree_snapshot(wt, git) != baseline):
        raise ValueError("CI_RESUME_WORKTREE_CHANGED")
    validate_paths(modified_paths(wt, orch.config["base_branch"]), pr["allowed_paths"])
    _identity(orch, pid, wt)
    orch._active_plan(pid)
    orch._review_coding_report(pid)
    return record


def admit_resume(orch: Any, pid: str) -> None:
    record = validate_resume(orch, pid)
    entry = orch.entry(pid)
    entry.pop("stopped_reason", None)
    entry.pop("hosted_ci", None)
    # A stopped reviewer never becomes a PASS. A CI-only stop retains an
    # already pinned review verdict for the unchanged published HEAD.
    if record["stage"] in ("REVIEW", "BLOCKER"):
        entry.pop("review_observation", None)
    # A deferred review-blocker context survives until the first WAIT_CI
    # attempt is admitted; advance() re-proves the continuation after restart.
    orch.transition(pid, "WAIT_CI", f"OPERATOR_RESUME_CI: {record['id']}")


def retry_authorized_poll(orch: Any, pr: dict, record: object) -> bool:
    """Crash-safe retry authorization for a failed read-only CI query."""
    if not isinstance(record, dict) or record.get("stage") != "WAIT_CI" or record.get("status") != "FAILED":
        return False
    pid = pr["id"]
    if orch.entry(pid).get("stage") != "WAIT_CI":
        return False
    validate_resume(orch, pid, pending=True)
    orch._failed_attempt_retries[pid] = record["id"]
    return True
