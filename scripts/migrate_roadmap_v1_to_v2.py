#!/usr/bin/env python3
"""Explicit, non-destructive migration from roadmap v1 to v2.

Writes a separate v2 file, never mutates a persisted workflow or configuration.
Existing attempts remain pinned to the previous roadmap/hash.
"""
from __future__ import annotations

import argparse
from pathlib import Path

from codegrinder.roadmap_migration import migrate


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
