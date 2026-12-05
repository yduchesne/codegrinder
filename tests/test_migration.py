"""Non-destructive roadmap format migration tests."""
from __future__ import annotations

import unittest
from pathlib import Path

from codegrinder.roadmap import RoadmapFormatError, parse_roadmap
from scripts.migrate_roadmap_v1_to_v2 import migrate


ROOT = Path(__file__).resolve().parents[1]


class TestRoadmapV2Migration(unittest.TestCase):
    def test_legacy_example_converts_to_valid_v2_without_fixup_budget(self):
        original = (ROOT / "examples" / "roadmap.v1.md").read_text(encoding="utf-8")
        converted, limit = migrate(original)
        self.assertEqual(2, limit)
        self.assertEqual("version: 2", converted.splitlines()[2])
        self.assertIn("roadmap-revision: v2", converted)
        self.assertIn("required-checks:", converted)
        self.assertNotIn("Max-Fixups:", converted)
        self.assertIn("### Allowed Paths", converted)
        result = parse_roadmap(converted)
        self.assertEqual(2, result["version"])
        self.assertNotIn("max_fixups", result)
        self.assertEqual(["PR-001", "PR-002"], [pr["id"] for pr in result["prs"]])
        self.assertIn("Max-Fixups:", original)

    def test_non_v1_and_ambiguous_migration_inputs_fail_closed(self):
        original = (ROOT / "examples" / "roadmap.v1.md").read_text(encoding="utf-8")
        for changed, reason in (
            (original.replace("Version: 1", "version: 2"), "ROADMAP_MIGRATION_REQUIRES_V1"),
            (original.replace("Max-Fixups: 2", "Max-Fixups: 0"), "ROADMAP_MIGRATION_INVALID_MAX_FIXUPS"),
            (original.replace("Max-Fixups: 2", "Max-Fixups: x"), "ROADMAP_MIGRATION_INVALID_MAX_FIXUPS"),
            (original.replace("Max-Fixups: 2", ""), "ROADMAP_MIGRATION_INCOMPLETE"),
            (original.replace("Max-Fixups: 2", "Max-Fixups: 2\nMax-Fixups: 2"), "ROADMAP_MIGRATION_DUPLICATE"),
        ):
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, reason):
                migrate(changed)
        with self.assertRaisesRegex(RoadmapFormatError, "ROADMAP_LEGACY_V1"):
            parse_roadmap(original)


if __name__ == "__main__":
    unittest.main()
