"""Publication confirmation and verified-candidate reconciliation.

GitHub PR metadata may lag a successful push. Only read-side confirmation
is retried; a conflicting PR identity, base or remote ref is never adopted.
"""
from __future__ import annotations

import json
import re
import subprocess
from time import sleep
from pathlib import Path
from typing import Callable, TypeGuard
from urllib.parse import urlsplit

from .prompt_artifacts import read_snapshot
from .recovery import changed_snapshot, worktree_snapshot
from .step_results import StepResult
from .roadmap import check_command, is_host_only_check
from .pr_history import PRHistoryError, latest_pr

CONFIRM_ATTEMPTS = 6
CONFIRM_DELAY_SECONDS = 2
FIELDS = "number,url,state,headRefName,headRefOid,baseRefName,isCrossRepository"
_SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
# Legacy snapshots can only be reconstructed for unambiguous ordinary paths.
_SIMPLE_PATH = re.compile(r"[A-Za-z0-9_./+@-]+")
_MAX_AUDIT_BYTES = 1024 * 1024


class PublicationError(RuntimeError):
    """Only controlled reason codes and sanitized identity observations."""


def sha_valid(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and _SHA.fullmatch(value) is not None


def _token(value: object) -> str:
    if value is None:
        return "N/A"
    if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_./+-]{1,256}", value):
        return value
    if type(value) is int and value > 0:
        return str(value)
    return "INVALID"


def identity_detail(sha: str, branch: str, base: str, number: int | None,
                    observed: dict | None) -> str:
    observed = observed or {}
    return (
        f"expected_head={_token(sha)} observed_head={_token(observed.get('headRefOid'))} "
        f"expected_branch={_token(branch)} observed_branch={_token(observed.get('headRefName'))} "
        f"expected_base={_token(base)} observed_base={_token(observed.get('baseRefName'))} "
        f"expected_pr={_token(number)} observed_pr={_token(observed.get('number'))} "
        f"observed_state={_token(observed.get('state'))}"
    )


def remote_head(wt: Path, branch: str, git_fn: Callable) -> str | None:
    ref = "refs/heads/" + branch
    output = git_fn(wt, "ls-remote", "--heads", "origin", ref)
    if not output:
        return None
    parts = output.split("\t")
    if len(parts) != 2 or parts[1] != ref or not sha_valid(parts[0]):
        raise PublicationError("PUBLISH_REMOTE_REF_INVALID")
    return parts[0]


def origin_repository(wt: Path, git_fn: Callable) -> str:
    """Bind PR queries and creation to the same repository as origin."""
    def parse(value: str) -> str:
        if "://" in value:
            parsed = urlsplit(value)
            host, path = parsed.hostname, parsed.path.strip("/")
        else:
            match = re.fullmatch(r"(?:[^@/\s]+@)?([A-Za-z0-9.-]+):([^:\s]+)", value)
            if match is None:
                raise PublicationError("PUBLISH_ORIGIN_INVALID")
            host, path = match.groups()
            path = path.strip("/")
        path = path.removesuffix(".git")
        if (not host or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]*", host)
                or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", path)
                or any(part in (".", "..") for part in path.split("/"))):
            raise PublicationError("PUBLISH_ORIGIN_INVALID")
        return f"{host.lower()}/{path}"
    fetch_urls = git_fn(wt, "remote", "get-url", "--all", "origin").splitlines()
    push_urls = git_fn(wt, "remote", "get-url", "--push", "--all", "origin").splitlines()
    if len(fetch_urls) != 1 or len(push_urls) != 1:
        raise PublicationError("PUBLISH_ORIGIN_AMBIGUOUS")
    origin = parse(fetch_urls[0])
    if parse(push_urls[0]).lower() != origin.lower():
        raise PublicationError("PUBLISH_ORIGIN_PUSH_MISMATCH")
    return origin


def lookup_pr(wt: Path, branch: str, repository: str, run_fn: Callable, *,
              ignore_closed_history: bool = False) -> dict | None:
    """Select the latest PR by repository-assigned number, not response order.

    Closed historical rows do not hide a newer open PR. Multiple live PRs
    or a truncated result remain unsafe. Only a fresh publication may
    disregard an entirely closed, unmerged history.
    """
    # An unsuccessful list is NOT evidence of absence.
    result = run_fn(["gh", "pr", "list", "--repo", repository, "--state", "all", "--head", branch,
                     "--json", FIELDS, "--limit", "100"], wt, timeout=30, check=False)
    if result.returncode:
        raise PublicationError("PUBLISH_CONFIRMATION_UNAVAILABLE")
    try:
        rows = json.loads(result.stdout)
    except (TypeError, ValueError) as exc:
        raise PublicationError("PUBLISH_PR_RESPONSE_INVALID") from exc
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise PublicationError("PUBLISH_PR_RESPONSE_INVALID")
    # A full page may hide an older live or merged PR. Refuse rather
    # than treating a partial history as a definitive absence.
    if len(rows) >= 100:
        raise PublicationError("PUBLISH_PR_AMBIGUOUS")
    if not rows:
        return None
    numbers: set[int] = set()
    for row in rows:
        if (type(row.get("number")) is not int or row["number"] < 1
                or row["number"] in numbers
                or not isinstance(row.get("url"), str) or not row["url"].startswith("https://")
                or not sha_valid(row.get("headRefOid"))
                or not isinstance(row.get("baseRefName"), str)
                or not isinstance(row.get("headRefName"), str)
                or row.get("state") not in ("OPEN", "CLOSED", "MERGED")
                or type(row.get("isCrossRepository")) is not bool):
            raise PublicationError("PUBLISH_PR_RESPONSE_INVALID")
        numbers.add(row["number"])
        expected_url = f"https://{repository}/pull/{row['number']}"
        if row["url"].lower() != expected_url.lower():
            raise PublicationError("PUBLISH_PR_REPOSITORY_MISMATCH")
    try:
        latest = latest_pr(rows)
    except PRHistoryError as exc:
        code = "PUBLISH_PR_AMBIGUOUS" if str(exc) == "AMBIGUOUS" else "PUBLISH_PR_RESPONSE_INVALID"
        raise PublicationError(code) from exc
    if latest is None:
        return None
    if latest["state"] == "CLOSED":
        # Do not create a duplicate of previously merged work, or infer
        # ownership of a fork's closed PR from a matching branch name.
        if any(row["state"] != "CLOSED" or row["isCrossRepository"]
               or row["headRefName"] != branch for row in rows):
            raise PublicationError("PUBLISH_PR_AMBIGUOUS")
        if ignore_closed_history:
            return None
    return latest


def closed_history_reusable(info: dict | None, *, branch: str, base: str) -> TypeGuard[dict]:
    """The latest row represents exclusively closed same-repo history."""
    return bool(info is not None and info["state"] == "CLOSED"
                and info["headRefName"] == branch and info["baseRefName"] == base
                and not info["isCrossRepository"])


def check_identity(info: dict, *, sha: str, branch: str, base: str,
                   number: int | None, url: str | None) -> None:
    if (info["headRefName"] != branch or info["baseRefName"] != base
            or info["state"] != "OPEN" or info["isCrossRepository"]
            or (number is not None and info["number"] != number)
            or (url is not None and info["url"] != url)):
        raise PublicationError("PUBLISH_PR_IDENTITY_MISMATCH: "
                               + identity_detail(sha, branch, base, number, info))


def confirm(wt: Path, *, sha: str, branch: str, base: str,
            number: int | None, url: str | None, prior_head: str | None,
            git_fn: Callable, run_fn: Callable, on_retry: Callable | None = None) -> dict:
    """Confirm local, origin and same-repository OPEN PR identities.

    Only absent/stale PR metadata or a read-side command failure is retryable.
    An unrelated head or changed identity is a genuine conflict, not a race.
    For initial PRs there is no prior published head to admit as stale.
    """
    repository = origin_repository(wt, git_fn)
    observed = None
    for attempt in range(CONFIRM_ATTEMPTS):
        local = git_fn(wt, "rev-parse", "HEAD")
        if local != sha or git_fn(wt, "branch", "--show-current") != branch:
            raise PublicationError("PUBLISH_LOCAL_HEAD_CHANGED")
        remote = remote_head(wt, branch, git_fn)
        if remote != sha:
            raise PublicationError(f"PUBLISH_REMOTE_HEAD_MISMATCH: expected_head={sha} observed_head={_token(remote)}")
        try:
            observed = lookup_pr(wt, branch, repository, run_fn,
                                 ignore_closed_history=number is None and prior_head is None)
        except (subprocess.TimeoutExpired, OSError):
            observed = None
        except PublicationError as exc:
            if str(exc) != "PUBLISH_CONFIRMATION_UNAVAILABLE":
                raise
            observed = None
        if observed is not None:
            check_identity(observed, sha=sha, branch=branch, base=base, number=number, url=url)
            if observed["headRefOid"] == sha:
                return observed
            if observed["headRefOid"] != prior_head:
                raise PublicationError("PUBLISHED_SHA_OR_BASE_MISMATCH: "
                                       + identity_detail(sha, branch, base, number, observed))
        if attempt + 1 < CONFIRM_ATTEMPTS:
            if on_retry is not None:
                on_retry(attempt + 1, observed)
            sleep(CONFIRM_DELAY_SECONDS)
    raise PublicationError("PUBLISH_CONFIRMATION_TIMEOUT: "
                           + identity_detail(sha, branch, base, number, observed))


def read_audit(orch, pid: str, attempt_id: str) -> dict:
    if not isinstance(attempt_id, str) or not re.fullmatch(re.escape(pid) + r"-[0-9]{8,}", attempt_id):
        raise PublicationError("PUBLISH_AUDIT_ID_INVALID")
    path = orch._attempt_path(pid, attempt_id)
    if path.resolve() != path:
        raise PublicationError("PUBLISH_AUDIT_PATH_INVALID")
    data = json.loads(read_snapshot(path, limit=_MAX_AUDIT_BYTES))
    if (not isinstance(data, dict) or data.get("id") != attempt_id
            or data.get("pr_id") != pid):
        raise PublicationError("PUBLISH_AUDIT_INVALID")
    return data


def verified_baseline(orch, pr: dict, record: dict) -> tuple[str, dict]:
    """Match the last successful VERIFY journal to the pre-publish snapshot."""
    return match_verified_snapshot(orch, pr, record, record.get("baseline"))


def match_verified_snapshot(orch, pr: dict, record: dict, snapshot: object) -> tuple[str, dict]:
    """Require byte-for-byte agreement with the original successful VERIFY input."""
    pid = pr["id"]
    entry = orch.entry(pid)
    verify_id = entry.get("latest_verify_attempt")
    history = entry.get("step_results")
    if not isinstance(history, list) or any(not isinstance(item, dict) for item in history):
        raise PublicationError("PUBLISH_VERIFY_HISTORY_INVALID")
    if verify_id is None:
        # Pre-attempt-scoped verification logs have no saved pointer.
        candidates = [item for item in history if item.get("stage") == "VERIFY"]
        verify_id = candidates[-1].get("attempt_id") if candidates else None
    verify = read_audit(orch, pid, verify_id)
    try:
        result = StepResult(**verify["step_result"])
    except (KeyError, TypeError, ValueError) as exc:
        raise PublicationError("PUBLISH_VERIFY_RESULT_INVALID") from exc
    if (verify.get("stage") != "VERIFY" or verify.get("stage_after") != "PUBLISH"
            or verify.get("status") not in ("SUCCEEDED", "RECOVERED")
            or result.attempt_id != verify_id or result.stage != "VERIFY" or result.step != "verify"
            or (result.execution_status, result.functional_outcome, result.verdict)
                != ("SUCCEEDED", "POSITIVE", "CHECKS_PASSED")
            or [item for item in history if item.get("attempt_id") == verify_id] != [verify["step_result"]]
            or not isinstance(snapshot, dict)
            or verify.get("baseline") != snapshot
            or verify.get("worktree") != record.get("worktree")
            or record.get("worktree") != str(orch.wt(pid))):
        raise PublicationError("PUBLISH_VERIFY_EVIDENCE_MISMATCH")
    # There must not be a later agent or verification result after the
    # qualifying VERIFY (except publication itself).
    index = history.index(verify["step_result"])
    if any(item.get("stage") != "PUBLISH" for item in history[index + 1:]):
        raise PublicationError("PUBLISH_VERIFY_NOT_LATEST")
    if int(verify_id.rsplit("-", 1)[1]) >= int(record["id"].rsplit("-", 1)[1]):
        raise PublicationError("PUBLISH_VERIFY_ORDER_INVALID")
    if entry.get("latest_verify_attempt") is None and any(is_host_only_check(item) for item in pr["checks"]):
        raise PublicationError("PUBLISH_CHECK_EVIDENCE_INVALID")
    if entry.get("latest_verify_attempt") is not None:
        for n, declaration in enumerate(pr["checks"]):
            command = check_command(declaration)
            scope = "host-only" if is_host_only_check(declaration) else None
            path = orch.artifact(pid) / f"verify-{verify_id}" / f"check-{n}.json"
            if path.resolve() != path:
                raise PublicationError("PUBLISH_CHECK_EVIDENCE_INVALID")
            metadata = json.loads(read_snapshot(path, limit=_MAX_AUDIT_BYTES))
            if (not isinstance(metadata, dict) or metadata.get("index") != n
                    or metadata.get("command") != command or metadata.get("execution_scope") != scope
                    or type(metadata.get("exit_code")) is not int
                    or metadata["exit_code"] != 0 or metadata.get("classification") != "PASS"):
                raise PublicationError("PUBLISH_CHECK_EVIDENCE_INVALID")
    return verify_id, snapshot


def prove_legacy_commit(wt: Path, baseline: dict, sha: str, git_fn: Callable) -> None:
    """Read-only reconstruction of the exact saved pre-commit fingerprint.

    Old journals didn't pin a commit tree. Admit only one direct child of
    the baseline, with ordinary paths and a fingerprint reproduced by its
    committed candidate. Unstaged and all-staged forms are tested; ambiguous
    mixed staging, renames or special path quoting fail closed. No reset,
    temporary index, checkout, or modification of the real worktree.
    """
    parent = baseline.get("head")
    if not sha_valid(parent) or not sha_valid(sha):
        raise PublicationError("PUBLISH_LEGACY_HEAD_INVALID")
    if sha == parent and worktree_snapshot(wt, git_fn) == baseline:
        return
    if git_fn(wt, "rev-list", "--parents", "-n", "1", sha).split() != [sha, parent]:
        raise PublicationError("PUBLISH_LEGACY_PARENT_MISMATCH")
    if baseline.get("dirty") is not True:
        raise PublicationError("PUBLISH_LEGACY_BASELINE_INVALID")
    fields = git_fn(wt, "diff-tree", "--no-commit-id", "--no-renames", "-r",
                    "--name-status", "-z", parent, sha).split("\0")
    if not fields or fields[-1] != "":
        raise PublicationError("PUBLISH_LEGACY_DIFF_INVALID")
    fields.pop()
    if len(fields) % 2 or not fields:
        raise PublicationError("PUBLISH_LEGACY_DIFF_INVALID")
    rows = list(zip(fields[::2], fields[1::2]))
    if (any(kind not in ("A", "M", "D", "T") or not _SIMPLE_PATH.fullmatch(name)
            or name.startswith("/") or ".." in Path(name).parts for kind, name in rows)
            or len({name for _, name in rows}) != len(rows)):
        raise PublicationError("PUBLISH_LEGACY_DIFF_INVALID")
    rows.sort(key=lambda row: row[1])
    paths = [name for _, name in rows]
    # Legacy fingerprints describe working-file bytes, not the Git index.
    # Reject filtered blobs, symlinks, submodules and ambiguous mode changes
    # rather than infer an exact verified commit from those snapshots.
    for kind, name in rows:
        if kind == "T":
            raise PublicationError("PUBLISH_LEGACY_DIFF_INVALID")
        old = git_fn(wt, "ls-tree", parent, "--", name)
        new = git_fn(wt, "ls-tree", sha, "--", name)
        def mode(row: str) -> str | None:
            if not row:
                return None
            match = re.fullmatch(r"(100644|100755) blob [0-9a-f]{40,64}\t" + re.escape(name), row)
            if not match:
                raise PublicationError("PUBLISH_LEGACY_DIFF_INVALID")
            return match[1]
        old_mode, new_mode = mode(old), mode(new)
        if ((kind == "M" and (old_mode is None or old_mode != new_mode))
                or (kind == "A" and (old_mode is not None or new_mode != "100644"))
                or (kind == "D" and (old_mode is None or new_mode is not None))):
            raise PublicationError("PUBLISH_LEGACY_DIFF_INVALID")
        if kind != "D":
            if git_fn(wt, "hash-object", "--no-filters", "--", name) != git_fn(wt, "rev-parse", f"{sha}:{name}"):
                raise PublicationError("PUBLISH_LEGACY_CANDIDATE_MISMATCH")
    unstaged = "\n".join([f" {kind} {name}" for kind, name in rows if kind != "A"]
                         + [f"?? {name}" for kind, name in rows if kind == "A"]).strip()
    staged = "\n".join(f"{kind}  {name}" for kind, name in rows).strip()
    if not any(changed_snapshot(wt, parent, porcelain, paths) == baseline
               for porcelain in (unstaged, staged)):
        raise PublicationError("PUBLISH_LEGACY_CANDIDATE_MISMATCH")


def prove_publication(orch, pr: dict, record: dict, *, git_fn: Callable) -> tuple[str, str | None]:
    """Reconcile the exact verified candidate without changing Git state."""
    pid = pr["id"]
    wt = orch.wt(pid)
    if wt.resolve() != wt or not (wt / ".git").exists():
        raise PublicationError("PUBLISH_WORKTREE_INVALID")
    if git_fn(wt, "branch", "--show-current") != orch._branch(pid):
        raise PublicationError("PUBLISH_WRONG_BRANCH")
    current = worktree_snapshot(wt, git_fn)
    sha = current["head"]
    if not sha_valid(sha) or current["dirty"]:
        raise PublicationError("PUBLISH_WORKTREE_NOT_CLEAN")
    verify_id, baseline = verified_baseline(orch, pr, record)
    entry = orch.entry(pid)
    prior = entry.get("published_head")
    intent = record.get("publication")
    if intent is not None:
        if (not isinstance(intent, dict) or intent.get("head") != sha
                or intent.get("tree") != git_fn(wt, "rev-parse", "HEAD^{tree}")
                or intent.get("branch") != orch._branch(pid)
                or intent.get("base") != orch.config["base_branch"]
                or intent.get("verify_attempt") != verify_id
                or intent.get("previous_head") not in (None, baseline.get("head"))
                or prior not in (intent.get("previous_head"), sha)
                or intent.get("repository") != origin_repository(wt, git_fn)
                or (intent.get("pr_number") is not None and entry.get("pr_number") not in (None, intent["pr_number"]))
                or (intent.get("pr_url") is not None and entry.get("pr_url") not in (None, intent["pr_url"]))):
            raise PublicationError("PUBLISH_INTENT_MISMATCH")
        parent = baseline.get("head")
        if not sha_valid(parent) or (sha != parent and git_fn(
                wt, "rev-list", "--parents", "-n", "1", sha).split() != [sha, parent]):
            raise PublicationError("PUBLISH_INTENT_PARENT_MISMATCH")
        previous = intent.get("previous_head")
    else:
        if prior not in (None, baseline.get("head"), sha):
            raise PublicationError("PUBLISH_PRIOR_HEAD_MISMATCH")
        prove_legacy_commit(wt, baseline, sha, git_fn)
        previous = baseline["head"] if prior is not None else None
    return sha, previous
