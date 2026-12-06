"""Pure strict converter from legacy roadmap format v1 to lowercase v2."""
from __future__ import annotations

import re

from .roadmap import _scan, parse_roadmap


MAPPING = {
    "Version": "version",
    "Roadmap-Revision": "roadmap-revision",
    "Base-Branch": "base-branch",
    "Command-Timeout-Seconds": "command-timeout-seconds",
    "Merge-Mode": "merge-mode",
    "Required-Checks": "required-checks",
}


def migrate(text: str) -> tuple[str, int]:
    metadata_lines: dict[int, str] = {}
    for scanned in _scan(text):
        if scanned.heading is not None and scanned.heading[0] == 2:
            break
        if not scanned.literal and scanned.heading is None:
            metadata_lines[scanned.number] = scanned.text
    if not any(re.fullmatch(r"Version: 1[ \t]*", line) for line in metadata_lines.values()):
        raise ValueError("ROADMAP_MIGRATION_REQUIRES_V1: expected exact 'Version: 1' metadata")
    lines = text.splitlines(keepends=True)
    seen: dict[str, int] = {}
    previous_fixups: int | None = None
    output: list[str] = []
    for number, line in enumerate(lines, 1):
        if number not in metadata_lines:
            output.append(line)
            continue
        match = re.fullmatch(r"([A-Za-z][A-Za-z-]*):(.*?)(\r?\n)?", line)
        if not match:
            output.append(line)
            continue
        key, raw_value, ending = match.groups()
        if key in MAPPING or key == "Max-Fixups":
            seen[key] = seen.get(key, 0) + 1
            if seen[key] != 1:
                raise ValueError(f"ROADMAP_MIGRATION_DUPLICATE: {key}")
            if key == "Max-Fixups":
                budget_text = raw_value.strip()
                if not budget_text.isdecimal() or int(budget_text) < 1:
                    raise ValueError("ROADMAP_MIGRATION_INVALID_MAX_FIXUPS")
                previous_fixups = int(budget_text)
                continue
            value = " 2" if key == "Version" else raw_value
            if key == "Roadmap-Revision" and value.strip() == "v1":
                value = " v2"
            output.append(f"{MAPPING[key]}:{value}{ending or ''}")
            continue
        output.append(line)
    if set(seen) != set(MAPPING) | {"Max-Fixups"}:
        raise ValueError("ROADMAP_MIGRATION_INCOMPLETE: missing/invalid v1 metadata")
    if previous_fixups is None:
        raise ValueError("ROADMAP_MIGRATION_MAX_FIXUPS_MISSING")
    converted = "".join(output)
    parse_roadmap(converted)  # Refuse an invalid v2 output before writing.
    return converted, previous_fixups
