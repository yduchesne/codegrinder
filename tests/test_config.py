"""Configuration discovery, strict validation, and adapter mapping."""
import tempfile
import unittest
from pathlib import Path

from codegrinder.config import load_config, ConfigurationError


class TestConfig(unittest.TestCase):
    def test_missing_default_uses_canonical_models(self):
        with tempfile.TemporaryDirectory() as d:
            c = load_config(cwd=Path(d))
            self.assertIsNone(c.source)
            self.assertIsNone(c.sha256)
            self.assertEqual(14400, c.coding_settings.timeout_seconds)
            plan, code, review = c.adapters()
            self.assertEqual("gpt-6-sol", plan.identity()["model"])
            self.assertEqual("deepseek-flash", code.identity()["model"])
            self.assertEqual("high", code.identity()["reasoning_effort"])
            self.assertEqual("gpt-6-sol", review.identity()["model"])

    def test_implicit_grind_toml_in_cwd(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d, "grind.toml")
            path.write_text('[steps.code]\nmodel = "deepseek-flash"\n')
            c = load_config(cwd=Path(d))
            self.assertEqual(path.resolve(), c.source)
            self.assertIsNotNone(c.sha256)

    def test_explicit_custom_filename_takes_precedence(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "grind.toml").write_text('[steps.plan]\nmodel="gpt-6-luna"\n')
            custom = Path(d, "my-config.toml")
            custom.write_text('[steps.plan]\nmodel="gpt-6-sol"\nreasoning_effort="high"\n')
            c = load_config(custom, cwd=Path(d))
            self.assertEqual(custom.resolve(), c.source)
            self.assertEqual("gpt-6-sol", c.plan["model"])

    def test_coding_timeout_configuration(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            path = root / "grind.toml"
            for timeout in (1, 14400, 28800, 86400):
                path.write_text(f"[steps.code]\ntimeout_seconds = {timeout}\n"
                                "[steps.code.backoff]\nenabled = false\n")
                config = load_config(cwd=root)
                self.assertEqual(timeout, config.coding_settings.timeout_seconds)
                self.assertFalse(config.coding_settings.backoff.enabled)
                self.assertNotIn("timeout_seconds", config.code)
                self.assertNotIn("timeout_seconds", config.attempt_routes["code"]["default"])
            path.write_text("[steps.code]\nmax_attempts = 5\n")
            self.assertEqual(14400, load_config(cwd=root).coding_settings.timeout_seconds)
            for value in ("0", "-1", "86401", "true", "1.5", '"14400"'):
                with self.subTest(value=value):
                    path.write_text(f"[steps.code]\ntimeout_seconds = {value}\n")
                    with self.assertRaisesRegex(ConfigurationError, "steps.code.timeout_seconds"):
                        load_config(cwd=root)
            path.write_text("[steps.plan]\ntimeout_seconds = 14400\n")
            with self.assertRaises(ConfigurationError):
                load_config(cwd=root)

    def test_explicit_missing_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaisesRegex(ConfigurationError, "CONFIG_MISSING"):
                load_config(Path(d, "absent.toml"))

    def test_unknown_keys_fail_closed(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d, "grind.toml")
            p.write_text('[steps.review]\nadaptor="codex"\n')
            with self.assertRaisesRegex(ConfigurationError, "ROUTING_UNKNOWN_FIELDS: steps.review"):
                load_config(cwd=Path(d))

    def test_invalid_model_and_adapter_fail_closed(self):
        for src in ('[steps.plan]\nmodel="gpt 6 sol"\n',
                    '[steps.code]\nadapter="codex"\n',
                    '[steps.code]\nreasoning_effort="super"\n',
                    '[steps.review]\nmodel=10\n'):
            with self.subTest(src=src), tempfile.TemporaryDirectory() as d:
                Path(d, "grind.toml").write_text(src)
                with self.assertRaises(ConfigurationError):
                    load_config(cwd=Path(d))


    def test_reasoning_effort_is_uniform_for_all_steps(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "grind.toml").write_text(
                '[steps.plan]\nreasoning_effort = "xhigh"\n'
                '[steps.code]\nreasoning_effort = "max"\n'
                '[steps.review]\nreasoning_effort = "low"\n'
            )
            config = load_config(cwd=Path(d))
            self.assertEqual("xhigh", config.plan["reasoning_effort"])
            self.assertEqual("max", config.code["reasoning_effort"])
            self.assertEqual("low", config.review["reasoning_effort"])
            plan, code, review = config.adapters()
            self.assertEqual("xhigh", plan.identity()["reasoning_effort"])
            self.assertEqual("max", code.identity()["reasoning_effort"])
            self.assertEqual("low", review.identity()["reasoning_effort"])
            self.assertNotIn("thinking", code.identity())
            self.assertNotIn("thinking", config.code)

    def test_legacy_thinking_key_is_refused_with_migration_guidance(self):
        for extra in (
            '[steps.code]\nthinking = "high"\n',
            '[steps.code]\nreasoning_effort = "medium"\nthinking = "high"\n',
        ):
            with self.subTest(extra=extra), tempfile.TemporaryDirectory() as d:
                Path(d, "grind.toml").write_text(extra)
                with self.assertRaisesRegex(
                    ConfigurationError, "CONFIG_DEPRECATED_THINKING.*steps.code.reasoning_effort"
                ):
                    load_config(cwd=Path(d))

    def test_supported_levels_remain_adapter_specific(self):
        for phase, effort, valid in (
            ("plan", "max", False),
            ("review", "off", False),
            ("plan", "xhigh", True),
            ("code", "off", True),
            ("code", "max", True),
            ("code", "xhigh", True),
        ):
            with self.subTest(phase=phase, effort=effort), tempfile.TemporaryDirectory() as d:
                Path(d, "grind.toml").write_text(
                    f'[steps.{phase}]\nreasoning_effort = "{effort}"\n'
                )
                if valid:
                    self.assertEqual(
                        effort, load_config(cwd=Path(d)).adapters()[
                            {"plan": 0, "code": 1, "review": 2}[phase]
                        ].identity()["reasoning_effort"],
                    )
                else:
                    with self.assertRaisesRegex(ConfigurationError, "ROUTING_EFFORT_UNSUPPORTED"):
                        load_config(cwd=Path(d))

    def test_prompt_directory_and_lookup_defaults_and_overrides(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            defaults = load_config(cwd=root)
            self.assertEqual(root / ".codegrinder/prompts", defaults.prompt_directory)
            self.assertEqual("first", defaults.prompt_lookup)
            cfg_dir = root / "elsewhere"
            cfg_dir.mkdir()
            config = cfg_dir / "settings.toml"
            config.write_text('[prompts]\nlookup="cumulative"\n')
            loaded = load_config(config, cwd=root)
            self.assertEqual(root / ".codegrinder/prompts", loaded.prompt_directory)
            self.assertEqual("cumulative", loaded.prompt_lookup)
            config.write_text('[prompts]\ndirectory="custom/prompts"\nlookup="first"\n')
            loaded = load_config(config, cwd=root)
            self.assertEqual(root / "custom/prompts", loaded.prompt_directory)
            self.assertEqual("first", loaded.prompt_lookup)
            absolute = root / "absolute/prompts"
            config.write_text(f'[prompts]\ndirectory="{absolute}"\n')
            self.assertEqual(absolute, load_config(config, cwd=cfg_dir).prompt_directory)

    def test_prompt_settings_fail_closed_on_invalid_keys_and_types(self):
        for content in (
            'prompts="invalid"',
            '[prompts]\nextra="unexpected"',
            '[prompts]\ndirectory=""',
            '[prompts]\ndirectory=42',
            '[prompts]\nlookup="FIRST"',
            '[prompts]\nlookup="other"',
            '[prompts]\nlookup=true',
            '[prompts]\nlookup=[]',
        ):
            with self.subTest(content=content), tempfile.TemporaryDirectory() as d:
                Path(d, "grind.toml").write_text(content)
                with self.assertRaisesRegex(ConfigurationError, "CONFIG_INVALID"):
                    load_config(cwd=Path(d))

    def test_plan_paths_relative_to_cwd_not_config_location(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            config_dir = root / "elsewhere"
            config_dir.mkdir()
            config = config_dir / "custom.toml"
            config.write_text('[plan.roadmap]\npath="docs/roadmap.md"\n[plan.guide]\npath="docs/guide.md"\n')
            loaded = load_config(config, cwd=root)
            self.assertEqual((root / "docs/roadmap.md").resolve(), loaded.roadmap_path)
            self.assertEqual((root / "docs/guide.md").resolve(), loaded.guide_path)

    def test_absolute_plan_paths_are_preserved(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            config_dir = root / "configuration"
            config_dir.mkdir()
            roadmap = root / "roadmap.md"
            guide = root / "guide.md"
            config = config_dir / "settings.toml"
            config.write_text(f'[plan.roadmap]\npath="{roadmap}"\n[plan.guide]\npath="{guide}"\n')
            loaded = load_config(config, cwd=root / "another-directory")
            self.assertEqual(roadmap.resolve(), loaded.roadmap_path)
            self.assertEqual(guide.resolve(), loaded.guide_path)

    def test_plan_path_entries_optional(self):
        with tempfile.TemporaryDirectory() as d:
            loaded = load_config(cwd=Path(d))
            self.assertIsNone(loaded.roadmap_path)
            self.assertIsNone(loaded.guide_path)

    def test_plan_paths_strict_validation(self):
        samples = (
            '[plan.guide]\nlocation="guide.md"\n',
            '[plan.roadmap]\npath=""\n',
            '[plan.roadmap]\npath=42\n',
            '[plan.guide]\npath="guide.md"\nother="ignored"\n',
            '[plan.other]\npath="unexpected"\n',
            'plan="wrong"\n',
        )
        for content in samples:
            with self.subTest(content=content), tempfile.TemporaryDirectory() as d:
                Path(d, "grind.toml").write_text(content)
                with self.assertRaisesRegex(ConfigurationError, "CONFIG_INVALID"):
                    load_config(cwd=Path(d))

    def test_per_step_max_attempts_defaults_and_overrides(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            self.assertEqual(
                {"plan": 3, "code": 3, "review": 3, "blocker": 3},
                load_config(cwd=root).attempt_limits,
            )
            (root / "grind.toml").write_text(
                "[steps.plan]\nmax_attempts=5\n"
                "[steps.code]\nmax_attempts=2\n"
                "[steps.review]\nmax_attempts=7\n"
            )
            loaded = load_config(cwd=root)
            self.assertEqual({"plan": 5, "code": 2, "review": 7, "blocker": 5}, loaded.attempt_limits)
            self.assertEqual("gpt-6-sol", loaded.plan["model"])
            self.assertNotIn("max_attempts", loaded.plan)
            self.assertEqual("pi", loaded.code["adapter"])

    def test_max_attempts_rejects_ambiguous_or_invalid_types(self):
        for sample in ("0", "-1", "101", "true", '"3"', "1.5", "[]"):
            with self.subTest(value=sample), tempfile.TemporaryDirectory() as d:
                Path(d, "grind.toml").write_text(f"[steps.plan]\nmax_attempts={sample}\n")
                with self.assertRaisesRegex(ConfigurationError, "max_attempts"):
                    load_config(cwd=Path(d))
        with tempfile.TemporaryDirectory() as d:
            Path(d, "grind.toml").write_text("[steps.plan]\nmax-attempts=3\n")
            with self.assertRaisesRegex(ConfigurationError, "ROUTING_UNKNOWN_FIELDS: steps.plan"):
                load_config(cwd=Path(d))

    def test_bad_toml_fails(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "grind.toml").write_text('[steps.plan\n')
            with self.assertRaisesRegex(ConfigurationError, "cannot parse TOML"):
                load_config(cwd=Path(d))


class TestBudgetConfigurationIdentity(unittest.TestCase):
    def test_proves_increases_to_default_explicit_and_inherited_limits(self):
        from codegrinder.config_identity import configuration_input_status, definition_sha256
        for old, new, old_limits, new_limits in (
            ({}, {"steps": {"plan": {"max_attempts": 9}}},
             {"plan": 3, "code": 3, "review": 3, "blocker": 3},
             {"plan": 9, "code": 3, "review": 3, "blocker": 9}),
            ({"steps": {"plan": {"max_attempts": 8}, "code": {"max_attempts": 8},
                        "review": {"max_attempts": 8}}},
             {"steps": {"plan": {"max_attempts": 9}, "code": {"max_attempts": 10},
                        "review": {"max_attempts": 8}}},
             {"plan": 8, "code": 8, "review": 8, "blocker": 8},
             {"plan": 9, "code": 10, "review": 8, "blocker": 9}),
        ):
            with self.subTest(new=new):
                state = {"configuration_sha256": "a" * 64,
                         "configuration_definition_sha256": definition_sha256(old),
                         "attempt_limits": old_limits}
                self.assertEqual("BUDGET_INCREASE", configuration_input_status(
                    state, "b" * 64, definition_sha256(new), current_data=new, current_limits=new_limits))
                self.assertEqual(old_limits, state["attempt_limits"])
                self.assertEqual("DEFINITION_CHANGED", configuration_input_status(
                    state, "b" * 64, definition_sha256(new), current_data=new,
                    current_limits={**new_limits, "code": 1}))
                changed = {**new, "logging": {"stdout": False}}
                self.assertEqual("DEFINITION_CHANGED", configuration_input_status(
                    state, "b" * 64, definition_sha256(changed), current_data=changed, current_limits=new_limits))

    def test_historical_limits_remain_valid_but_unrecorded_limits_do_not(self):
        from codegrinder.config_identity import historical_budget_valid, historical_limits
        old = {"plan": 8, "code": 8, "review": 8, "blocker": 8}
        new = {**old, "plan": 10, "blocker": 10}
        state = {"attempt_limit_history": [{"from": old, "to": new}]}
        self.assertEqual([old, new], historical_limits(state, new))
        for limit, valid in ((8, True), (9, False), (10, True), (7, False), (11, False)):
            self.assertEqual(valid, historical_budget_valid(
                state, new, {"step": "plan", "number": 8, "limit": limit}, "plan", 8))
        with self.assertRaisesRegex(ValueError, "ATTEMPT_LIMIT_HISTORY_INVALID"):
            historical_limits(state, old)


if __name__ == "__main__":
    unittest.main()


def test_convergence_configuration(tmp_path):
    path = tmp_path / "grind.toml"
    default = load_config(cwd=tmp_path)
    assert default.reassessment_after_cycles == 5
    path.write_text('[workflow]\nmerge_mode="auto"\n')
    merge_only = load_config(cwd=tmp_path)
    assert merge_only.definition_sha256 == default.definition_sha256
    for value in (0, 1, 5, 100):
        path.write_text(f'[workflow]\nmerge_mode="auto"\n[workflow.convergence]\nreassessment_after_cycles={value}\n')
        config = load_config(cwd=tmp_path)
        assert config.reassessment_after_cycles == value
        assert config.merge_mode == "auto"
        assert config.definition_sha256 != merge_only.definition_sha256


def test_convergence_invalid_configuration(tmp_path):
    import pytest

    path = tmp_path / "grind.toml"
    for suffix in (
        "reassessment_after_cycles=-1", "reassessment_after_cycles=101",
        "reassessment_after_cycles=true", "reassessment_after_cycles=1.5",
        'reassessment_after_cycles="5"', "unknown=5",
    ):
        path.write_text("[workflow.convergence]\n" + suffix + "\n")
        with pytest.raises(ConfigurationError, match="CONFIG_INVALID: workflow.convergence"):
            load_config(cwd=tmp_path)
    path.write_text("[workflow]\nconvergence=true\n")
    with pytest.raises(ConfigurationError, match="CONFIG_INVALID: workflow.convergence"):
        load_config(cwd=tmp_path)
