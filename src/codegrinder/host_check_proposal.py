"""Derive per-PR development policies from authorized roadmap declarations."""
from __future__ import annotations

import base64
import json
from pathlib import Path
import re
import shlex
import subprocess
from typing import Any

from . import host_check_builder as builder, host_check_vm as vm, managed_guest, probe_authorization, runner_lock
from .selection import HOLD_STATUSES, is_completed
from .roadmap import check_command, is_host_only_check


def _root(command: str) -> str | None:
    # Only literal script invocations. Shell programs, redirections and substitutions
    # are still mandatory in VERIFY but never become development requests.
    if not re.fullmatch(r"[a-zA-Z0-9_./:=@+, -]+", command):
        return None
    words = shlex.split(command)
    if not words:
        return None
    if words[0] in ("python", "python3", "bash", "sh"):
        words = words[1:]
    if (not words or not re.fullmatch(r"(?:[.]/)?[A-Za-z0-9_][a-zA-Z0-9_./+-]*[.](?:py|sh)", words[0])
            or any(p in ("", "..", ".", ".git") for p in words[0].removeprefix("./").split("/"))):
        return None
    path = Path(words[0])
    return str(path.parent if path.parent != Path(".") else path)


def _pins(source: bytes, scripts: tuple[str, ...] = ()) -> tuple[str, ...]:
    # Inspect only literal declarations, including split quoted strings. Do
    # not evaluate imports, shell syntax, variables or configuration values.
    found: set[str] = set()
    for name, _, encoded in json.loads(source):
        if scripts and not any(name == root or name.startswith(root + "/") for root in scripts):
            continue
        if not name.endswith((".py", ".sh", ".toml", ".yaml", ".yml", ".json")) or len(encoded) > 2 * 1024**2:
            continue
        content = base64.b64decode(encoded).decode(errors="replace")
        content = re.sub(r"""@['"]\s*['"](?=sha256:)""", "@", content)
        for token in re.findall(r"(?<![a-zA-Z0-9_./:-])[a-zA-Z0-9_./:-]{1,300}@sha256:[0-9a-f]{64}(?![a-zA-Z0-9])", content):
            if builder.IMAGE.fullmatch(token):
                if builder.canonical(token).split("/")[0] not in {"docker.io", "ghcr.io", "quay.io"}:
                    raise vm.CheckRefused("HOST_CHECK_REGISTRY_UNSUPPORTED")
                found.add(token)
                if len(found) > 16:
                    raise vm.CheckRefused("HOST_CHECK_PRELOAD_LIMIT")
    return tuple(sorted(found))


def eligible(pr: dict) -> tuple[tuple[int, str, str], ...]:
    if pr.get("fixtures"):
        return ()
    result = []
    for index, text in enumerate(pr["checks"]):
        if is_host_only_check(text):
            command = check_command(text)
            root = _root(command)
            if root:
                result.append((index, command, root))
    return tuple(result)


def pending(prs: list[dict], entries: dict, scope: tuple[str, ...] = ()) -> list[dict]:
    """An empty scope means the entire run. Explicit selection and resume target one PR."""
    return [pr for pr in prs if (not scope or pr["id"] in scope)
            and not is_completed(pr.get("status")) and pr.get("status") not in HOLD_STATUSES
            and not is_completed(entries.get(pr["id"], {}).get("stage")) and eligible(pr)]


def propose(orch: Any, pr: dict):
    from .coding_host_checks import Policy

    items = eligible(pr)
    if not items or orch._fixture_requirements(pr["id"]):
        return None
    if len(items) > 8:
        raise vm.CheckRefused("HOST_CHECK_LIMIT: At most eight development commands per PR.")
    scripts = tuple(sorted({root for _, _, root in items}))
    extra = orch.context.coding_host_additional_sources
    roots = tuple(sorted(set(scripts).union(extra)))
    wt = orch.wt(pr["id"])
    source = wt if wt.exists() else orch.repo
    # A later PR may create the script itself. Never broaden the source roots
    # or let the coding turn add public network pulls to the startup policy.
    pins: tuple[str, ...] = ()
    if extra or any((source / root).exists() for root in scripts):
        pins = _pins(vm.snapshot(source, roots, extra), scripts)
    checks = tuple((i, cmd) for i, cmd, _ in items)
    return Policy(pr["id"], "", "", roots, checks, managed=True, preload=pins)


def admit(orch: Any, scope: tuple[str, ...]) -> dict:
    """Under the runner lock, before saving new workflow inputs or reconciling attempts."""
    if orch.context.fixture_selection:
        return {}
    targets = pending(orch.config["prs"], orch.state["prs"], scope)
    targets = [pr for pr in targets if not orch._fixture_requirements(pr["id"])]
    if not targets:
        return {}
    runner_lock.require(orch.state_dir)
    from .run_logging import safe_error_code

    orch.logs.emit("CODING_HOST_PREFLIGHT", state="PREFLIGHT", disposition="STARTED", level="WARNING")
    try:
        policies = _admit(orch, targets)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        orch.logs.emit("CODING_HOST_PREFLIGHT", state="PREFLIGHT", disposition="FAILED",
                       level="ERROR", error_code=safe_error_code(exc))
        raise
    orch.logs.emit("CODING_HOST_PREFLIGHT", state="PREFLIGHT", disposition="SUCCEEDED")
    return policies


def _admit(orch: Any, targets: list[dict]) -> dict:
    probe_authorization.require(orch.repo)
    policies = {}
    validated = set()
    for pr in targets:
        try:
            policy = propose(orch, pr)
            if policy is None:
                continue
            policy.validate(pr)
            if policy.preload not in validated:
                managed_guest.startup(policy.preload, repo=orch.repo, state_dir=orch.state_dir)
                validated.add(policy.preload)
            policies[pr["id"]] = policy
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            detail = str(exc) if isinstance(exc, vm.CheckRefused) else "Cannot inspect source or guest cache."
            raise vm.CheckRefused(
                f"HOST_CHECK_PREFLIGHT_FAILED: {pr['id']} {detail} "
                "Check source permissions and ~/.cache/codegrinder/managed-guests. "
                "For missing tools or KVM access run " + probe_authorization.SETUP + ". " + probe_authorization.BYPASS
            ) from exc
    return policies
