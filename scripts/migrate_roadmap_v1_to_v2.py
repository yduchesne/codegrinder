#!/usr/bin/env python3
"""Explicit, non-destructive migration from roadmap v1 to v2.

Writes a separate v2 file, never mutates a persisted workflow or configuration.
Existing attempts remain pinned to the previous roadmap/hash.
"""
from __future__ import annotations

import argparse
import re
from pathlib import Path

from codegrinder.roadmap import parse_roadmap


MAPPING = {
    "Version": "version",
    "Roadmap-Revision": "roadmap-revision",
    "Base-Branch": "base-branch",
    "Command-Timeout-Seconds": "command-timeout-seconds",
    "Merge-Mode": "merge-mode",
    "Required-Checks": "required-checks",
}


def migrate(text: str) -> tuple[str, int]:
    if not re.search(r"(?m)^Version: 1\s*$", text):
        raise ValueError("ROADMAP_MIGRATION_REQUIRES_V1: expected exact 'Version: 1' metadata")
    lines = text.splitlines(keepends=True)
    seen: dict[str, int] = {}
    previous_fixups: int | None = None
    output: list[str] = []
    for line in lines:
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
                number = raw_value.strip()
                if not number.isdecimal() or int(number) < 1:
                    raise ValueError("ROADMAP_MIGRATION_INVALID_MAX_FIXUPS")
                previous_fixups = int(number)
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


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path, help="Existing v1 Markdown roadmap")
    parser.add_argument("output", type=Path, help="New v2 roadmap path; must not exist")
    args = parser.parse_args()
    if args.input.resolve() == args.output.resolve() or args.output.exists():
        parser.error("output must be a different, nonexistent file")
    try:
        converted, fixups = migrate(args.input.read_text(encoding="utf-8"))
        with args.output.open("x", encoding="utf-8") as stream:
            stream.write(converted)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(f"Wrote {args.output} (roadmap format v2).")
    print(f"Old Max-Fixups: {fixups}. Configure [steps.plan] max_attempts = {fixups + 1} "
          "in grind.toml to retain the prior initial-plan + correction-round budget.")
    print("Also set steps.code and steps.review max_attempts to at least "
          f"{fixups + 1} if that many correction rounds are desired.")
    print("The old state is not migrated or erased. Reconcile/complete old work, "
          "and use a new roadmap path or deliberately migrate its pinned state.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
