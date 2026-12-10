"""Bounded, publication-scoped recovery of cancelled GitHub Actions runs.

Only a pinned passing review may admit a retry. The state journal is written
before the remote mutation: an uncertain response cannot admit it twice.
"""
from __future__ import annotations

import copy
import re
import subprocess
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from . import parallel_review
from .authentication import AuthenticationFailure

MAX_RERUN_REQUESTS = 2  # per published HEAD, independent of agent budgets
MAX_STALE_POLLS = 12
MAX_JOBS = 100
_REQUEST_STATES = {"INTENT", "REQUESTED", "UNKNOWN"}


def _read(wt: Path, repo: str, suffix: str) -> object | None:
    # Read-only metadata queries can be retried; a rerun mutation cannot.
    for attempt in range(3):
        result = parallel_review._api(wt, repo, suffix)
        if result is not None:
            return result
        if attempt < 2:
            time.sleep(2)
    return None


def _scope(orch: Any, pid: str, wt: Path, repo: str, head: str, run_id: int) -> dict | None:
    info = _read(wt, repo, f"actions/runs/{run_id}")
    if (not isinstance(info, dict)
            or not parallel_review._scoped_run(info, repo, head, orch._branch(pid),
                                       orch.config["base_branch"], orch.entry(pid)["pr_number"])
            or info["id"] != run_id
            or any(type(info.get(key)) is not int or info[key] < 1
                   for key in ("run_attempt", "workflow_id", "run_number"))):
        return None
    return info


def _replacement(orch: Any, pid: str, wt: Path, repo: str, head: str,
                 info: dict) -> tuple[bool, bool]:
    """Return (discovery_verified, newer_same_workflow_exists).

    Do not mutate if discovery was incomplete or another exact-PR run supersedes
    the linked run. gh pr checks must eventually report the current evidence.
    """
    branch = orch._branch(pid)
    query = urlencode({"head_sha": head, "branch": branch, "event": "pull_request",
                       "per_page": parallel_review.MAX_RUNS})
    data = _read(wt, repo, "actions/runs?" + query)
    if (not isinstance(data, dict) or not isinstance(data.get("workflow_runs"), list)
            or type(data.get("total_count")) is not int
            or data["total_count"] != len(data["workflow_runs"])
            or len(data["workflow_runs"]) > parallel_review.MAX_RUNS):
        return False, False
    runs = data["workflow_runs"]
    if any(not isinstance(r, dict) for r in runs):
        return False, False
    same = [r for r in runs if r.get("workflow_id") == info["workflow_id"]]
    if (not any(r.get("id") == info["id"] and r.get("run_attempt") == info["run_attempt"]
                and r.get("status") == info.get("status")
                and r.get("conclusion") == info.get("conclusion") for r in same)
            or any(type(r.get("run_number")) is not int or type(r.get("id")) is not int
                   for r in same)):
        return False, False
    newer = [r for r in same if r["run_number"] > info["run_number"]]
    if any(not parallel_review._scoped_run(r, repo, head, branch, orch.config["base_branch"],
                                           orch.entry(pid)["pr_number"]) for r in newer):
        return False, False
    return True, bool(newer)


def _current_jobs(wt: Path, repo: str, info: dict) -> dict[int, dict] | None:
    data = _read(
        wt, repo, f"actions/runs/{info['id']}/attempts/{info['run_attempt']}/jobs?per_page={MAX_JOBS}")
    if (not isinstance(data, dict) or not isinstance(data.get("jobs"), list)
            or type(data.get("total_count")) is not int or data["total_count"] != len(data["jobs"])
            or len(data["jobs"]) > MAX_JOBS):
        return None
    jobs = data["jobs"]
    if any(not isinstance(j, dict) or type(j.get("id")) is not int or j["id"] < 1
           or j.get("run_id") != info["id"] or j.get("head_sha") != info["head_sha"]
           or not isinstance(j.get("name"), str) or j.get("status") != "completed"
           or not isinstance(j.get("conclusion"), str) for j in jobs):
        return None
    if len({j["id"] for j in jobs}) != len(jobs):
        return None
    return {j["id"]: j for j in jobs}


def _journal(orch: Any, pid: str, repo: str, head: str) -> dict:
    entry = orch.entry(pid)
    journal = entry.get("ci_retry")
    identity = {"head": head, "repo": repo, "pr_number": entry["pr_number"]}
    if journal is not None and (not isinstance(journal, dict) or not isinstance(journal.get("head"), str)):
        raise ValueError("CI_RETRY_JOURNAL_INVALID")
    if journal is None or journal["head"] != head:
        return {**identity, "requests": [], "stale_polls": 0}
    requests, waits = journal.get("requests"), journal.get("stale_polls")
    if (any(journal.get(k) != v for k, v in identity.items())
            or type(waits) is not int or not 0 <= waits <= MAX_STALE_POLLS
            or not isinstance(requests, list) or len(requests) > MAX_RERUN_REQUESTS
            or any(not isinstance(r, dict)
                   or any(type(r.get(k)) is not int or r[k] < 1 for k in ("run_id", "run_attempt"))
                   or r.get("state") not in _REQUEST_STATES
                   or not isinstance(r.get("attempt_id"), str) for r in requests)):
        raise ValueError("CI_RETRY_JOURNAL_INVALID")
    if len({(r["run_id"], r["run_attempt"]) for r in requests}) != len(requests):
        raise ValueError("CI_RETRY_JOURNAL_INVALID")
    return copy.deepcopy(journal)


def _save(orch: Any, pid: str, journal: dict) -> None:
    orch.entry(pid)["ci_retry"] = copy.deepcopy(journal)
    orch._update_attempt(pid, ci_retry=copy.deepcopy(journal))


def _wait(orch: Any, pid: str, journal: dict, reason: str) -> bool:
    if journal["stale_polls"] >= MAX_STALE_POLLS:
        print(f"[{pid}] CI retry reconciliation limit reached; inspect hosted CI.")
        return False
    journal["stale_polls"] += 1
    _save(orch, pid, journal)
    print(f"[{pid}] {reason}; waiting for refreshed required checks "
          f"({journal['stale_polls']}/{MAX_STALE_POLLS}).")
    return True


def recover(orch: Any, pid: str, wt: Path, repo: str, head: str, rows: list[dict]) -> bool:
    """Return True only to remain WAIT_CI, never to qualify a publication."""
    from .engine import run
    from .hosted_ci import _identity

    decision = parallel_review.current_decision(orch, pid, head)
    if decision is None or decision["verdict"] != "PASS":
        return False
    linked: dict[int, list[tuple[int, str, str]]] = {}
    for row in rows:
        if row["bucket"] == "pass":
            continue
        match = re.fullmatch(r"https://" + re.escape(repo) + r"/actions/runs/([0-9]+)/job/([0-9]+)",
                             row["link"], flags=re.IGNORECASE)
        if not match or row["bucket"] not in {"fail", "cancel", "skipping"}:
            return False
        linked.setdefault(int(match[1]), []).append((int(match[2]), row["name"], row["bucket"]))
    if not linked or len(linked) > parallel_review.MAX_RUNS:
        return False
    journal = _journal(orch, pid, repo, head)
    candidates = []
    waiting = False
    for run_id, required in sorted(linked.items()):
        info = _scope(orch, pid, wt, repo, head, run_id)
        if info is None:
            return False
        verified, newer = _replacement(orch, pid, wt, repo, head, info)
        if not verified:
            return False
        if newer or info.get("status") in parallel_review.ACTIVE_RUN_STATUSES:
            waiting = True
            continue
        if info.get("status") != "completed":
            return False
        jobs = _current_jobs(wt, repo, info)
        if jobs is None:
            return False
        # A rerun changes job IDs. Never replay a stale cancellation row.
        if any(job_id not in jobs for job_id, _, _ in required):
            waiting = True
            continue
        if info.get("conclusion") != "cancelled":
            return False
        conclusions = {"cancel": {"cancelled"}, "fail": parallel_review.FAILED_JOB_CONCLUSIONS,
                       "skipping": {"skipped", "neutral"}}
        if any(jobs[job_id]["name"] != name or jobs[job_id]["conclusion"] not in conclusions[bucket]
               for job_id, name, bucket in required):
            return False
        # Preserve genuine failures even when the only required row is cancelled.
        # A cancelled run with unknown diagnostic evidence may be rerun; a verified
        # negative diagnostic must be handled by the correction path instead.
        failed = [j for j in jobs.values() if j["conclusion"] in parallel_review.FAILED_JOB_CONCLUSIONS]
        if len(failed) > parallel_review.MAX_FINDINGS:
            return False
        for job in failed:
            finding = parallel_review._failed_job(
                wt, repo, head, run_id, {"databaseId": job["id"], "name": job["name"],
                                        "conclusion": job["conclusion"]})
            if finding["classification"] == "NEGATIVE":
                return False
        if any((r["run_id"], r["run_attempt"]) == (run_id, info["run_attempt"])
               for r in journal["requests"]):
            waiting = True
            continue
        candidates.append(info)
    if waiting:
        return _wait(orch, pid, journal, "CI run superseded, rerun active or prior request being reconciled")
    if not candidates or len(journal["requests"]) + len(candidates) > MAX_RERUN_REQUESTS:
        print(f"[{pid}] Automatic CI rerun budget exhausted ({MAX_RERUN_REQUESTS} requests per HEAD).")
        return False
    # One mutation per WAIT_CI invocation; re-discover on the next poll.
    info = candidates[0]
    run_id = info["id"]
    if _identity(orch, pid, wt) != (repo, head):
        raise ValueError("CI_HEAD_CHANGED")
    current = parallel_review.current_decision(orch, pid, head)
    if current is None or current["verdict"] != "PASS":
        return False
    fresh = _scope(orch, pid, wt, repo, head, run_id)
    if fresh is None or any(fresh.get(k) != info.get(k)
                            for k in ("run_attempt", "workflow_id", "run_number", "status", "conclusion")):
        return _wait(orch, pid, journal, "CI run changed before rerun admission")
    verified, newer = _replacement(orch, pid, wt, repo, head, fresh)
    if not verified:
        return False
    if newer:
        return _wait(orch, pid, journal, "CI run superseded before rerun admission")
    request = {"run_id": run_id, "run_attempt": info["run_attempt"], "state": "INTENT",
               "attempt_id": orch.entry(pid)["execution"]["id"]}
    journal["requests"].append(request)
    _save(orch, pid, journal)
    try:
        result = run(["gh", "run", "rerun", str(run_id), "--repo", repo], wt, timeout=30, check=False)
        request["state"] = "REQUESTED" if result.returncode == 0 else "UNKNOWN"
    except (OSError, subprocess.TimeoutExpired, AuthenticationFailure):
        request["state"] = "UNKNOWN"
    _save(orch, pid, journal)
    print(f"[{pid}] CI rerun {request['state'].lower()} for run {run_id}, "
          f"attempt {info['run_attempt']} ({len(journal['requests'])}/{MAX_RERUN_REQUESTS}); "
          "waiting for fresh hosted qualification.")
    return True
