"""Authoritative roadmap PR identifier and generated-name namespace contract."""
from __future__ import annotations

import re

PR_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_FORCE_SUFFIX = re.compile(r"-force-[0-9]{8,}$", re.IGNORECASE)
_WINDOWS_DEVICE = re.compile(r"(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\.|$)", re.IGNORECASE)


def validate_pr_identifier(value: object) -> str:
    """Return the original ID; reject unsafe or reserved names, never normalize."""
    if not isinstance(value, str) or PR_ID_PATTERN.fullmatch(value) is None:
        raise ValueError("expected 1–64 ASCII letters/digits/dots/underscores/hyphens, starting alphanumeric")
    if ".." in value or value.endswith(".") or value.lower().endswith(".lock"):
        raise ValueError("not a safe Git ref component ('..', trailing '.' or '.lock')")
    if _FORCE_SUFFIX.search(value):
        raise ValueError("reserved forced-execution suffix '-force-NNNNNNNN'")
    if _WINDOWS_DEVICE.match(value):
        raise ValueError("reserved filesystem device name")
    return value


def pr_identifier_key(value: object) -> str:
    """Portable collision key only; logical identifier matching remains exact."""
    return validate_pr_identifier(value).lower()
