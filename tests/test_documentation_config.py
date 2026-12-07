"""Protect user-facing TOML examples against drifting from the strict loader."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from codegrinder.attempt_routing import select
from codegrinder.config import load_config


ROOT = Path(__file__).resolve().parents[1]


def fenced_toml(path: Path, heading: str) -> str:
    doc = path.read_text(encoding="utf-8")
    section = doc.split(heading + "\n", 1)[1]
    return section.split("```toml\n", 1)[1].split("\n```", 1)[0]


class TestDocumentedConfiguration(unittest.TestCase):
    def load(self, text: str):
        with tempfile.TemporaryDirectory() as directory:
            cwd = Path(directory)
            (cwd / "grind.toml").write_text(text, encoding="utf-8")
            return load_config(cwd=cwd)

    def test_product_roadmap_document_example_is_valid(self):
        from codegrinder.engine import validate_roadmap
        from codegrinder.roadmap import parse_roadmap

        doc = (ROOT / "docs" / "ROADMAP.md").read_text(encoding="utf-8")
        section = doc.split("### Complete example: ROADMAP_v01.md\n", 1)[1]
        example = section.split("```markdown\n", 1)[1].split("\n```", 1)[0]
        config = parse_roadmap(example)
        validate_roadmap(config)
        self.assertEqual(2, config["version"])
        self.assertEqual("v01-r1", config["revision"])
        self.assertEqual(["V01-01", "V01-02"], [pr["id"] for pr in config["prs"]])
        self.assertEqual(["V01-01"], config["prs"][1]["depends_on"])
        self.assertEqual(["PENDING", "PENDING"], [pr["status"] for pr in config["prs"]])

    def test_complete_configuration_example_is_accepted(self):
        sample = fenced_toml(
            ROOT / "docs" / "CONFIGURATION.md", "## Complete TOML structure",
        )
        conf = self.load(sample)
        self.assertEqual("pi", conf.code["adapter"])
        self.assertEqual({"plan": 3, "code": 3, "review": 3, "blocker": 3}, conf.attempt_limits)
        self.assertEqual("first", conf.prompt_lookup)
        self.assertEqual(Path(".codegrinder/prompts"), Path(*conf.prompt_directory.parts[-2:]))

    def test_one_based_escalation_example_is_accepted(self):
        sample = fenced_toml(
            ROOT / "docs" / "CONFIGURATION.md",
            "## Attempt routing: choose an agent by attempt number",
        )
        conf = self.load(sample)
        rules = conf.attempt_routes["code"]["overrides"]
        self.assertEqual([2], [item["from_attempt"] for item in rules])
        first = select("code", 1, conf.code, rules)[0]
        second = select("code", 2, conf.code, rules)[0]
        third = select("code", 3, conf.code, rules)[0]
        self.assertEqual("pi", first["adapter"])
        self.assertEqual("codex", second["adapter"])
        self.assertEqual(second, third)

    def test_adapter_specific_documentation_and_alternative_coding_configs(self):
        doc = (ROOT / "docs" / "CONFIGURATION.md").read_text(encoding="utf-8")
        section = doc.split("## Adapter-specific settings and accepted values\n", 1)[1]
        section = section.split("## Attempt routing:", 1)[0]
        self.assertIn("`provider` is Pi-only", section)
        self.assertIn("invalid for Codex", section)
        self.assertIn("`extra-high`", section.replace('"extra-high"', 'extra-high'))
        self.assertIn("Per-model compatibility", section.replace("**", ""))
        blocks = section.split("```toml\n")[1:]
        self.assertEqual(2, len(blocks))
        pi = self.load(blocks[0].split("\n```", 1)[0])
        codex = self.load(blocks[1].split("\n```", 1)[0])
        self.assertEqual("pi", pi.code["adapter"])
        self.assertEqual("deepseek", pi.code["provider"])
        self.assertEqual("codex", codex.code["adapter"])
        self.assertNotIn("provider", codex.code)

    def test_packaged_seed_matches_repository_example_and_builtin_defaults(self):
        from codegrinder.initialization import DEFAULT_CONFIG_TEMPLATE
        example = ROOT / "grind.toml.example"
        self.assertEqual(example.read_bytes(), DEFAULT_CONFIG_TEMPLATE.read_bytes())
        seeded = self.load(example.read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as directory:
            defaults = load_config(cwd=Path(directory))
        for attr in ("plan", "code", "review", "blocker", "attempt_limits", "attempt_routes",
                     "logging", "authentication", "prompt_lookup"):
            self.assertEqual(getattr(defaults, attr), getattr(seeded, attr), attr)
        self.assertIsNone(seeded.roadmap_path)
        self.assertIsNone(seeded.guide_path)
        self.assertEqual(Path(".codegrinder/prompts"), Path(*seeded.prompt_directory.parts[-2:]))

    def test_shipped_toml_example_is_accepted(self):
        conf = self.load(
            (ROOT / "grind.toml.example").read_text(encoding="utf-8"),
        )
        self.assertEqual("pi", conf.code["adapter"])
        self.assertEqual([], conf.attempt_routes["code"]["overrides"])


if __name__ == "__main__":
    unittest.main()
