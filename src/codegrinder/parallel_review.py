"""Join an immutable reviewer verdict with asynchronous GitHub Actions evidence.

Only the orchestrator requests cancellation, after collecting available failures
and proving a run belongs exclusively to the exact PR and published HEAD.
"""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from . import publication, config_history
from .authentication import AuthenticationFailure
from .config_identity import historical_budget_valid
from .prompt_artifacts import json_bytes, read_pinned, validate_prompt_input, write_once
from .step_results import StepExecutionError, StepResult, classify_check_failure

MAX_RUNS = 12
MAX_JOBS = 100
MAX_FINDINGS = 24
MAX_LOG_TAIL = 12000
ACTIVE_RUN_STATUSES = frozenset({"queued", "in_progress", "requested", "waiting", "pending"})
FAILED_JOB_CONCLUSIONS = frozenset({"failure", "timed_out", "action_required", "startup_failure"})


def _decision_path(orch: Any, pid: str, aid: str) -> Path:
    if not re.fullmatch(re.escape(pid) + r"-[0-9]{8,}", aid):
        raise ValueError("REVIEW_OBSERVATION_ID_INVALID")
    path = orch.artifact(pid) / "review-decisions" / (aid + ".json")
    if path.resolve() != path:
        raise ValueError("REVIEW_OBSERVATION_PATH_INVALID")
    return path


def record_decision(orch: Any, pid: str, head: str, data: dict) -> None:
    """Pin the complete validated review before committing its stage transition."""
    from .engine import validate_review
    verdict, _ = validate_review(data)
    record = orch.entry(pid)["execution"]
    aid = record["id"]
    if not publication.sha_valid(head) or record.get("stage") != "REVIEW" or record.get("status") != "RUNNING":
        raise ValueError("REVIEW_OBSERVATION_INVALID")
    observation = {"attempt_id": aid, "head": head, "verdict": verdict,
                   "pin": write_once(_decision_path(orch, pid, aid), json_bytes(data))}
    orch._update_attempt(pid, review_observation=observation)


def _decision(orch: Any, pid: str, head: str, record: dict, *, terminal: bool) -> dict:
    from .engine import validate_review
    obs = record.get("review_observation")
    if (not isinstance(obs, dict) or not isinstance(obs.get("attempt_id"), str)
            or record.get("id") != obs["attempt_id"] or record.get("pr_id") != pid
            or record.get("stage") != "REVIEW" or obs.get("head") != head
            or not publication.sha_valid(head)):
        raise ValueError("REVIEW_OBSERVATION_INVALID")
    if terminal and (record.get("status") not in ("SUCCEEDED", "RECOVERED") or record.get("stage_after") != "WAIT_CI"):
        raise ValueError("REVIEW_OBSERVATION_NOT_TERMINAL")
    if not terminal and record.get("status") != "RUNNING":
        raise ValueError("REVIEW_OBSERVATION_NOT_RUNNING")
    admissions = orch.entry(pid).get("step_attempt_admissions")
    budget = record.get("attempt_budget")
    matched = [a for a in admissions if isinstance(a, dict) and a.get("attempt_id") == record["id"]] if isinstance(admissions, list) else []
    if (len(matched) != 1 or matched[0].get("step") != "review" or matched[0].get("stage") != "REVIEW"
            or not historical_budget_valid(orch.state, orch.attempt_limits, budget, "review", matched[0].get("number"))
            or not config_history.admission_identity_valid(orch.state, record, matched[0])
            or record.get("prompt_provenance_version") != 1):
        raise ValueError("REVIEW_OBSERVATION_ADMISSION_INVALID")
    validate_prompt_input(orch._input_dir(pid), attempt_id=obs["attempt_id"], pr_id=pid,
                          stage="REVIEW", raw=record.get("prompt_input"))
    data = json.loads(read_pinned(_decision_path(orch, pid, obs["attempt_id"]), obs.get("pin")))
    verdict, _ = validate_review(data, allow_legacy=True)
    if verdict != obs.get("verdict"):
        raise ValueError("REVIEW_OBSERVATION_VERDICT_MISMATCH")
    raw = record.get("step_result")
    if raw is not None or terminal:
        if not isinstance(raw, dict):
            raise ValueError("REVIEW_OBSERVATION_RESULT_INVALID")
        try:
            result = StepResult(**raw)
        except (TypeError, ValueError) as exc:
            raise ValueError("REVIEW_OBSERVATION_RESULT_INVALID") from exc
        outcome = "POSITIVE" if verdict == "PASS" else "NEGATIVE"
        if (result.attempt_id != record["id"] or result.stage != "REVIEW" or result.step != "review"
                or (result.execution_status, result.functional_outcome, result.verdict) != ("SUCCEEDED", outcome, verdict)
                or [row for row in orch.entry(pid).get("step_results", [])
                    if row.get("attempt_id") == record["id"]] != [raw]):
            raise ValueError("REVIEW_OBSERVATION_RESULT_INVALID")
    return data


def commit_review(orch: Any, pid: str, record: dict) -> None:
    entry = orch.entry(pid)
    head = entry.get("published_head")
    data = _decision(orch, pid, head, record, terminal=False)
    verdict = data["verdict"]
    orch.logs.review_summary(pid, data)
    orch._record_step_result(pid, stage="REVIEW", outcome="POSITIVE" if verdict == "PASS" else "NEGATIVE",
                             verdict=verdict)
    entry["review_observation"] = record["review_observation"]
    # Do not assign accepted_head before the independent CI gate passes.
    orch.transition(pid, "WAIT_CI", "independent review " + verdict + "; reconcile hosted CI")
    if verdict == "PASS":
        print(f"[{pid}] Independent review passed; checking hosted CI.")
    else:
        print(f"[{pid}] Review requires changes; collect available CI failures and cancel obsolete runs.")


def validate_review_transition(orch: Any, pid: str, record: dict) -> None:
    entry = orch.entry(pid)
    _decision(orch, pid, entry.get("published_head"), record, terminal=False)
    if record.get("step_result") is None or entry.get("review_observation") != record.get("review_observation"):
        raise ValueError("REVIEW_OBSERVATION_TRANSITION_INVALID")


def current_decision(orch: Any, pid: str, head: str) -> dict | None:
    entry = orch.entry(pid)
    obs = entry.get("review_observation")
    if obs is None:
        return None
    if not isinstance(obs, dict) or not isinstance(obs.get("attempt_id"), str):
        raise ValueError("REVIEW_OBSERVATION_INVALID")
    aid = obs["attempt_id"]
    record = publication.read_audit(orch, pid, aid)
    if obs != record.get("review_observation"):
        raise ValueError("REVIEW_OBSERVATION_AUDIT_MISMATCH")
    return _decision(orch, pid, head, record, terminal=True)


def require_merge_qualification(orch: Any, pid: str) -> None:
    from .hosted_ci import _valid_pass
    entry = orch.entry(pid)
    head = entry.get("published_head")
    decision = current_decision(orch, pid, head)
    evidence = entry.get("hosted_ci")
    if (decision is None or decision["verdict"] != "PASS" or entry.get("accepted_head") != head
            or not isinstance(evidence, dict) or not isinstance(evidence.get("attempt_id"), str)):
        raise ValueError("CI_REVIEW_QUALIFICATION_INVALID")
    record = publication.read_audit(orch, pid, evidence["attempt_id"])
    _valid_pass(orch, entry, record, head)
    if (record.get("status") not in ("SUCCEEDED", "RECOVERED") or record.get("stage_after") != "WAIT_MERGE"
            or [r for r in entry.get("step_results", []) if r.get("attempt_id") == record["id"]]
                != [record["step_result"]]):
        raise ValueError("CI_REVIEW_QUALIFICATION_INVALID")


def _api(wt: Path, repo: str, suffix: str) -> object | None:
    from .engine import run
    host, name = repo.split("/", 1)
    try:
        result = run(["gh", "api", "--hostname", host, f"repos/{name}/{suffix}"],
                     wt, timeout=30, check=False)
        return json.loads(result.stdout) if result.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired, ValueError, AuthenticationFailure):
        return None


def _scoped_run(data: object, repo: str, head: str, branch: str, base: str, number: int) -> bool:
    """Require explicit exclusive PR association, not just a matching SHA."""
    if not isinstance(data, dict):
        return False
    _, name = repo.split("/", 1)
    prs = data.get("pull_requests")
    repository, head_repository = data.get("repository"), data.get("head_repository")
    if (type(data.get("id")) is not int or data["id"] < 1 or data.get("head_sha") != head
            or data.get("head_branch") != branch or data.get("event") != "pull_request"
            or not isinstance(repository, dict) or repository.get("full_name") != name
            or not isinstance(head_repository, dict) or head_repository.get("full_name") != name
            or not isinstance(prs, list) or len(prs) != 1 or not isinstance(prs[0], dict)):
        return False
    pr = prs[0]
    ph, pb = pr.get("head"), pr.get("base")
    if pr.get("number") != number or not isinstance(ph, dict) or not isinstance(pb, dict):
        return False
    hr, br = ph.get("repo"), pb.get("repo")
    return bool(ph.get("sha") == head and ph.get("ref") == branch and pb.get("ref") == base
                and isinstance(hr, dict) and isinstance(br, dict)
                and hr.get("id") == repository.get("id") == br.get("id")
                and type(repository.get("id")) is int)


def _run_ids(rows: list[dict], repo: str) -> set[int]:
    ids: set[int] = set()
    for row in rows:
        link = row.get("link")
        if not isinstance(link, str):
            continue
        match = re.fullmatch(r"https://" + re.escape(repo) + r"/actions/runs/([0-9]+)/job/([0-9]+)",
                             link, flags=re.IGNORECASE)
        if match:
            ids.add(int(match[1]))
    return ids


def _discover(wt: Path, repo: str, head: str, branch: str, base: str, number: int) -> tuple[list[int], str]:
    suffix = "actions/runs?" + urlencode({"head_sha": head, "branch": branch, "event": "pull_request",
                                         "per_page": MAX_RUNS})
    data = _api(wt, repo, suffix)
    if not isinstance(data, dict) or not isinstance(data.get("workflow_runs"), list):
        return [], "UNAVAILABLE"
    runs = data["workflow_runs"]
    scoped = sorted({r["id"] for r in runs[:MAX_RUNS] if _scoped_run(r, repo, head, branch, base, number)})
    total = data.get("total_count")
    return scoped, ("TRUNCATED" if type(total) is not int or total > MAX_RUNS or len(runs) > MAX_RUNS
                    else "AVAILABLE")


def _failed_job(wt: Path, repo: str, head: str, run_id: int, job: dict) -> dict:
    from .engine import run
    job_id = job["databaseId"]
    output = ""
    try:
        result = run(["gh", "run", "view", str(run_id), "--repo", repo, "--job", str(job_id),
                      "--log-failed"], wt, timeout=60, check=False)
        if result.returncode == 0:
            output = result.stdout
        if not output.strip():
            host, name = repo.split("/", 1)
            result = run(["gh", "api", "--hostname", host, f"repos/{name}/actions/jobs/{job_id}/logs"],
                         wt, timeout=30, check=False)
            if result.returncode == 0:
                output = result.stdout
    except (OSError, subprocess.TimeoutExpired, AuthenticationFailure):
        pass
    # Keep the actual observed failure even if GitHub has not exposed its logs.
    tail = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", output[-MAX_LOG_TAIL:])
    classification = classify_check_failure(1, tail, "") if tail.strip() else "UNKNOWN"
    return {"id": f"CI-{run_id}-{job_id}", "severity": "high", "file": "<hosted-ci>",
            "description": f"Hosted job {job['name']} concluded {job['conclusion']} at {head}",
            "required_fix": "Independently diagnose this CI observation within scope; reproduce and repair "
                            "actionable failures. Missing diagnostics or infrastructure failure are not proof "
                            "of a source defect; never weaken checks.",
            "run_id": run_id, "job_id": job_id, "classification": classification,
            "diagnostics": "AVAILABLE" if tail.strip() else "UNAVAILABLE",
            "log_tail": tail}


def _observe_run(wt: Path, repo: str, head: str, run_id: int, *, limit: int = MAX_FINDINGS,
                 known: set[str] | None = None) -> tuple[list[dict], str]:
    from .engine import run
    try:
        response = run(["gh", "run", "view", str(run_id), "--repo", repo,
                        "--json", "databaseId,headSha,status,conclusion,jobs,url,event"],
                       wt, timeout=60, check=False)
        data = json.loads(response.stdout)
    except (OSError, subprocess.TimeoutExpired, ValueError, AuthenticationFailure):
        return [], "UNAVAILABLE"
    if (response.returncode or not isinstance(data, dict) or data.get("databaseId") != run_id
            or data.get("headSha") != head or data.get("event") not in ("pull_request", "push")
            or not isinstance(data.get("url"), str)
            or data["url"].lower() != f"https://{repo}/actions/runs/{run_id}".lower()
            or not isinstance(data.get("jobs"), list)):
        return [], "UNVERIFIED"
    jobs = data["jobs"]
    if any(not isinstance(j, dict) or type(j.get("databaseId")) is not int or j["databaseId"] < 1
           or not isinstance(j.get("name"), str) or not isinstance(j.get("status"), str)
           or (j.get("conclusion") is not None and not isinstance(j.get("conclusion"), str))
           for j in jobs) or len({j["databaseId"] for j in jobs}) != len(jobs):
        return [], "UNVERIFIED"
    failed = [j for j in jobs if j["status"] == "completed" and j.get("conclusion") in FAILED_JOB_CONCLUSIONS]
    unseen = [j for j in failed if f"CI-{run_id}-{j['databaseId']}" not in (known or set())]
    findings = [_failed_job(wt, repo, head, run_id, j) for j in unseen[:max(0, limit)]]
    return findings, "TRUNCATED" if len(jobs) > MAX_JOBS or len(unseen) > limit else "AVAILABLE"


def _merge_findings(existing: list[dict], new: list[dict]) -> list[dict]:
    # Stable order, no duplicate jobs. Prefer available diagnostics over an
    # earlier metadata-only observation.
    merged = {f["id"]: f for f in existing}
    for item in new:
        if item["id"] not in merged or item.get("diagnostics") == "AVAILABLE":
            merged[item["id"]] = item
    # Required-check placeholders are retained separately from bounded job logs.
    return list(merged.values())


def _collect(orch: Any, pid: str, wt: Path, repo: str, head: str) -> dict:
    from .hosted_ci import _query
    try:
        rows = _query(orch, pid, wt, repo)
        check_status = "AVAILABLE"
    except (StepExecutionError, ValueError, AuthenticationFailure):
        rows, check_status = [], "UNAVAILABLE"
    entry = orch.entry(pid)
    scoped, discovery = _discover(wt, repo, head, orch._branch(pid), orch.config["base_branch"], entry["pr_number"])
    linked = _run_ids(rows, repo)
    ids = sorted(set(scoped) | linked)
    findings: list[dict] = []
    observations = []
    for run_id in ids[:MAX_RUNS]:
        new, status = _observe_run(wt, repo, head, run_id, limit=MAX_FINDINGS - len(findings))
        findings = _merge_findings(findings, new)
        observations.append({"run_id": run_id, "diagnostics": status,
                             "cancellation_scope": "CANDIDATE" if run_id in scoped else "UNVERIFIED"})
    # Never silently discard an observed failed required check whose job
    # log/identity was unavailable. It is evidence to investigate, not proof
    # of a source failure, and is not a basis for cancellation.
    for index, row in enumerate(rows):
        if row["bucket"] != "fail":
            continue
        match = re.fullmatch(r"https://" + re.escape(repo) + r"/actions/runs/([0-9]+)/job/([0-9]+)",
                             row["link"], flags=re.IGNORECASE)
        if match and any(f.get("run_id") == int(match[1]) and f.get("job_id") == int(match[2]) for f in findings):
            continue
        findings.append({"id": f"CI-CHECK-{index}", "severity": "high", "file": "<hosted-ci>",
                         "description": f"Required check {row['name']} failed at {head}",
                         "required_fix": "Inspect the failed check and reproduce actionable errors; "
                                         "detailed job diagnostics were not available.",
                         "classification": "UNKNOWN", "diagnostics": "UNAVAILABLE", "log_tail": ""})
    return {"head": head, "review_attempt": entry["review_observation"]["attempt_id"],
            "checks": rows, "check_query": check_status,
            "discovery": "TRUNCATED" if len(ids) > MAX_RUNS else discovery,
            "runs": observations, "cancel_candidates": scoped[:MAX_RUNS],
            "cancellation": {}, "findings": findings}


def _cancel(orch: Any, pid: str, wt: Path, repo: str, head: str, snapshot: dict) -> None:
    from .engine import run
    from .hosted_ci import _identity
    entry = orch.entry(pid)
    decisions = snapshot["cancellation"]
    for run_id in snapshot["cancel_candidates"]:
        key = str(run_id)
        if key in decisions:
            # A crash during the command leaves an uncertain mutation. Never
            # repeat it just because its response was lost.
            if decisions[key] == "INTENT":
                decisions[key] = "UNKNOWN_AFTER_INTERRUPTION"
                orch._update_attempt(pid, rejected_ci=snapshot)
            continue
        if _identity(orch, pid, wt) != (repo, head):
            raise ValueError("CI_HEAD_CHANGED")
        info = _api(wt, repo, f"actions/runs/{run_id}")
        if (not isinstance(info, dict) or info.get("id") != run_id
                or not _scoped_run(info, repo, head, orch._branch(pid), orch.config["base_branch"], entry["pr_number"])):
            decisions[key] = "NOT_CANCELLED_IDENTITY_UNVERIFIED"
            orch._update_attempt(pid, rejected_ci=snapshot)
            continue
        # A child may have finished between collection and cancellation.
        observed = snapshot["findings"]
        known = {f["id"] for f in observed if f.get("diagnostics") == "AVAILABLE"}
        count = sum(f.get("job_id") is not None for f in observed)
        new, status = _observe_run(wt, repo, head, run_id, limit=max(0, MAX_FINDINGS - count), known=known)
        snapshot["findings"] = _merge_findings(observed, new)
        snapshot["runs"].append({"run_id": run_id, "diagnostics_before_cancel": status})
        if info.get("status") == "completed":
            decisions[key] = "ALREADY_COMPLETED"
        elif not isinstance(info.get("status"), str) or info["status"] not in ACTIVE_RUN_STATUSES:
            decisions[key] = "NOT_CANCELLED_STATUS_UNVERIFIED"
        elif status != "AVAILABLE" or any(f.get("run_id") == run_id and f.get("diagnostics") != "AVAILABLE"
                                         for f in snapshot["findings"]):
            # Do not discard potential diagnostics by cancelling a run we
            # could not inspect. The review rejection remains actionable.
            decisions[key] = "NOT_CANCELLED_DIAGNOSTICS_INCOMPLETE"
        else:
            decisions[key] = "INTENT"
            orch._update_attempt(pid, rejected_ci=snapshot)
            try:
                result = run(["gh", "run", "cancel", str(run_id), "--repo", repo], wt, timeout=30, check=False)
                decisions[key] = "REQUESTED" if result.returncode == 0 else "REQUEST_FAILED"
            except (OSError, subprocess.TimeoutExpired, AuthenticationFailure):
                decisions[key] = "REQUEST_UNKNOWN"
        orch._update_attempt(pid, rejected_ci=snapshot)
    if (snapshot["discovery"] != "AVAILABLE"
            or any(r.get("cancellation_scope") == "UNVERIFIED" for r in snapshot["runs"])
            or any(v not in ("REQUESTED", "ALREADY_COMPLETED") for v in decisions.values())):
        print(f"[{pid}] Some obsolete CI cancellations could not be confirmed; see private attempt journal.")


def _snapshot_valid(snapshot: object, head: str, review_attempt: str) -> bool:
    if (not isinstance(snapshot, dict) or snapshot.get("head") != head
            or snapshot.get("review_attempt") != review_attempt
            or not isinstance(snapshot.get("findings"), list) or not isinstance(snapshot.get("checks"), list)
            or not isinstance(snapshot.get("runs"), list) or not isinstance(snapshot.get("cancel_candidates"), list)
            or not isinstance(snapshot.get("cancellation"), dict)):
        return False
    ids = snapshot["cancel_candidates"]
    return (len(ids) <= MAX_RUNS and all(type(i) is int and i > 0 for i in ids)
            and len(set(ids)) == len(ids) and set(snapshot["cancellation"]) <= {str(i) for i in ids}
            and all(isinstance(f, dict) and isinstance(f.get("id"), str) for f in snapshot["findings"]))


def _feedback_context(snapshot: dict) -> dict:
    return {key: value for key, value in snapshot.items() if key != "findings"}


def rejected_review(orch: Any, pr: dict, wt: Path, repo: str, head: str, decision: dict) -> bool:
    from .hosted_ci import _identity
    pid = pr["id"]
    entry = orch.entry(pid)
    record = entry["execution"]
    snapshot = record.get("rejected_ci")
    aid = entry["review_observation"]["attempt_id"]
    if snapshot is None:
        snapshot = _collect(orch, pid, wt, repo, head)
        if _identity(orch, pid, wt) != (repo, head):
            raise ValueError("CI_HEAD_CHANGED")
        orch._update_attempt(pid, rejected_ci=snapshot)
    elif not _snapshot_valid(snapshot, head, aid):
        raise ValueError("CI_REJECTION_EVIDENCE_INVALID")
    _cancel(orch, pid, wt, repo, head, snapshot)
    if _identity(orch, pid, wt) != (repo, head):
        raise ValueError("CI_HEAD_CHANGED")
    orch.logs.ci_summary(pid, snapshot["findings"])
    orch._record_step_result(pid, stage="WAIT_CI", outcome="NEGATIVE", verdict="REVIEW_REJECTED")
    orch._start_replan(pid, source="codex_review", review_markdown=decision["plan_markdown"],
                       summary=decision["summary"], reviewed_head=head, findings=snapshot["findings"],
                       ci_observation=_feedback_context(snapshot), review_findings=decision.get("findings"))
    return True


def validate_replan_transition(orch: Any, pid: str, record: dict) -> None:
    entry = orch.entry(pid)
    head = entry.get("published_head")
    decision = current_decision(orch, pid, head)
    snapshot = record.get("rejected_ci")
    result = StepResult(**record["step_result"])
    if (decision is None or decision["verdict"] != "CHANGES_REQUIRED"
            or not isinstance(snapshot, dict)
            or not _snapshot_valid(snapshot, head, entry["review_observation"]["attempt_id"])
            or result.attempt_id != record["id"] or result.stage != "WAIT_CI"
            or (result.execution_status, result.functional_outcome, result.verdict)
                != ("SUCCEEDED", "NEGATIVE", "REVIEW_REJECTED")):
        raise ValueError("CI_REJECTION_EVIDENCE_INVALID")
    feedback = orch._load_feedback(pid, entry["fixups"], role="current_feedback")
    if (feedback.get("source") != "codex_review" or feedback.get("reviewed_head") != head
            or feedback.get("summary") != decision["summary"]
            or feedback.get("plan_markdown") != decision["plan_markdown"] + "\n"
            or feedback.get("findings") != snapshot["findings"]
            or feedback.get("review_findings") != decision.get("findings")
            or feedback.get("ci_observation") != _feedback_context(snapshot)):
        raise ValueError("CI_REJECTION_FEEDBACK_INVALID")
