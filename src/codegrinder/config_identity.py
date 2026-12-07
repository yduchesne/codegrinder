"""Compare TOML execution definitions while allowing operational merge policy edits.

Old checkpoints pinned only raw TOML bytes. They can be migrated from an exact
match, an absent prior config with no non-policy settings, or proof of an exact
old byte prefix before an appended [workflow] table. Never guess a prior hash.
"""
from __future__ import annotations

import hashlib
import json
import re
import tomllib

_SHA = re.compile(r"[0-9a-f]{64}")
_WORKFLOW_HEADER = re.compile(rb"(?m)^[ \t]*\[workflow\][ \t]*(?:#[^\r\n]*)?\r?$")


def definition_sha256(data: dict) -> str:
    body = {key: value for key, value in data.items() if key != "workflow"}
    return hashlib.sha256(json.dumps(body, sort_keys=True, ensure_ascii=True,
                                    separators=(",", ":"), allow_nan=False).encode("utf-8")).hexdigest()


_EMPTY = definition_sha256({})


def legacy_prefix_hashes(raw: bytes | None, definition: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    # Only the conventional appended table form is eligible. Do not attempt
    # to reconstruct arbitrary prior TOML, or scan an unbounded blank suffix.
    matches = list(_WORKFLOW_HEADER.finditer(raw))
    if len(matches) != 1:
        return ()
    prefix = raw[:matches[0].start()]
    try:
        parsed = tomllib.loads(prefix.decode("utf-8"))
        if "workflow" in parsed or definition_sha256(parsed) != definition:
            return ()
    except (UnicodeError, ValueError, TypeError):
        return ()
    candidates = [hashlib.sha256(prefix).hexdigest()]
    for _ in range(32):
        if prefix.endswith(b"\r\n"):
            prefix = prefix[:-2]
        elif prefix.endswith(b"\n"):
            prefix = prefix[:-1]
        else:
            break
        candidates.append(hashlib.sha256(prefix).hexdigest())
    return tuple(candidates)


def configuration_input_status(state: dict, raw: str | None, definition: str | None,
                               legacy_prefixes: tuple[str, ...] = ()) -> str:
    old_raw = state.get("configuration_sha256")
    # Compatibility for library callers supplying only a raw fingerprint.
    if definition is None:
        return "MATCH" if old_raw == raw else "DEFINITION_CHANGED"
    if not _SHA.fullmatch(definition) or any(
            value is not None and (not isinstance(value, str) or not _SHA.fullmatch(value))
            for value in (raw, old_raw)):
        return "INVALID"
    if "configuration_definition_sha256" not in state:
        if old_raw == raw:
            return "LEGACY_MATCH"
        if (old_raw is None and definition == _EMPTY) or old_raw in legacy_prefixes:
            return "COMPATIBLE_UPDATE"
        return "LEGACY_CHANGED"
    old_definition = state["configuration_definition_sha256"]
    if not isinstance(old_definition, str) or not _SHA.fullmatch(old_definition):
        return "INVALID"
    if old_definition != definition:
        return "DEFINITION_CHANGED"
    return "MATCH" if old_raw == raw else "COMPATIBLE_UPDATE"
