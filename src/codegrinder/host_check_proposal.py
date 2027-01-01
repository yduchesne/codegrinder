"""Suggest a narrow development policy from literal paths and image pins. No installation here."""
from __future__ import annotations

import base64
import json
from pathlib import Path
import re
import shlex
from typing import Any

from . import host_check_builder as builder, host_check_deps as deps, host_check_vm as vm
from .roadmap import check_command, is_host_only_check


def _root(command: str) -> str:
    words = shlex.split(command)
    if not words:
        raise vm.CheckRefused("HOST_CHECK_EXTERNAL_POLICY_REQUIRED")
    if words[0] in ("python", "python3", "bash", "sh"):
        words = words[1:]
    if (not words or not re.fullmatch(r"(?:[.]/)?[A-Za-z0-9_][a-zA-Z0-9_./+-]*[.](?:py|sh)", words[0])
            or any(p in ("", "..", ".", ".git") for p in words[0].removeprefix("./").split("/"))):
        raise vm.CheckRefused("HOST_CHECK_EXTERNAL_POLICY_REQUIRED")
    path = Path(words[0])
    return str(path.parent if path.parent != Path(".") else path)


def _pins(source: bytes) -> tuple[str, ...]:
    # Inspect only literal declarations, including split quoted strings. Do
    # not evaluate imports, shell syntax, variables or configuration values.
    found: set[str] = set()
    for name, _, encoded in json.loads(source):
        if not name.endswith((".py", ".sh", ".toml", ".yaml", ".yml", ".json")) or len(encoded) > 2 * 1024**2:
            continue
        content = base64.b64decode(encoded).decode(errors="replace")
        content = re.sub(r"""@['"]\s*['"](?=sha256:)""", "@", content)
        for token in re.findall(r"(?<![a-zA-Z0-9_./:-])[a-zA-Z0-9_./:-]{1,300}@sha256:[0-9a-f]{64}(?![a-zA-Z0-9])", content):
            if builder.IMAGE.fullmatch(token):
                if builder.canonical(token).split("/")[0] not in {"docker.io", "ghcr.io", "quay.io"}:
                    raise vm.CheckRefused("HOST_CHECK_EXTERNAL_POLICY_REQUIRED")
                found.add(token)
                if len(found) > 16:
                    raise vm.CheckRefused("HOST_CHECK_PRELOAD_LIMIT")
    return tuple(sorted(found))


def propose(orch: Any, pr: dict):
    from .coding_host_checks import Policy

    checks = tuple((i, check_command(text)) for i, text in enumerate(pr["checks"]) if is_host_only_check(text))
    if not checks:
        return None
    if len(checks) > 8 or pr.get("fixtures") or orch._fixture_requirements(pr["id"]):
        raise vm.CheckRefused("HOST_CHECK_EXTERNAL_POLICY_REQUIRED")
    roots = tuple(sorted({_root(cmd) for _, cmd in checks}))
    wt = orch.wt(pr["id"])
    pins = _pins(vm.snapshot(wt if wt.exists() else orch.repo, roots))
    display = {"PR": pr["id"], "repeatable checks": dict(checks), "source paths": roots,
               "offline lookups and public pulls": builder.preloads(pins)}
    if not deps.confirm("Approve these exact repeatable checks for this invocation?\n"
                        + json.dumps(display, indent=2, ensure_ascii=True)
                        + "\nStartup may install missing VM tools or grant this UID /dev/kvm access. "
                          "Only noninteractive sudo is allowed. Guest creation waits for the first request."):
        raise vm.CheckRefused("HOST_CHECK_POLICY_NOT_APPROVED")
    return Policy(pr["id"], "", "", roots, checks, managed=True, preload=pins, allow_install=True)
