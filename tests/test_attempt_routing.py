"""Contract and error-boundary tests for one-based deterministic adapter routing."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from codegrinder.attempt_routing import (
    AttemptRoutingError, defaults, make_adapter, parse_step, select, validate_spec,
)
from codegrinder.config import ConfigurationError, load_config
from codegrinder.adapters.codex import CodexAdapter
from codegrinder.adapters.codex_coding import CodexCodingAdapter
from codegrinder.adapters.pi import PiAdapter


PI = {"adapter": "pi", "provider": "deepseek", "model": "deepseek-flash",
      "reasoning_effort": "high"}
CODEX = {"adapter": "codex", "model": "gpt-6-sol",
         "reasoning_effort": "high"}
HIGHER = {"adapter": "codex", "model": "gpt-6-sol",
          "reasoning_effort": "xhigh"}


class TestAttemptRouting(unittest.TestCase):
    def test_no_overrides_uses_default_at_each_one_based_attempt(self):
        for step in ("plan", "code", "review"):
            base, rules = parse_step(step, {}, 3)
            self.assertEqual([], rules)
            for attempt in (1, 2, 3):
                with self.subTest(step=step, attempt=attempt):
                    self.assertEqual((base, None), select(step, attempt, base, rules))
        items = defaults()
        self.assertEqual(CODEX, items["plan"])
        self.assertEqual(PI, items["code"])
        items["plan"]["model"] = "mutated"
        self.assertEqual("gpt-6-sol", defaults()["plan"]["model"])

    def test_two_thresholds_highest_qualifying_rule_wins(self):
        original = dict(PI)
        supplied = {
            **original, "max_attempts": 5, "overrides": [
                {"from_attempt": 2, **CODEX},
                {"from_attempt": 4, **HIGHER},
            ],
        }
        base, rules = parse_step("code", supplied, 5)
        self.assertEqual(original, base)
        self.assertEqual([2, 4], [r["from_attempt"] for r in rules])
        expected = [
            (PI, None), (CODEX, 2), (CODEX, 2),
            (HIGHER, 4), (HIGHER, 4),
        ]
        for attempt, outcome in enumerate(expected, start=1):
            with self.subTest(attempt=attempt):
                self.assertEqual(outcome, select("code", attempt, base, rules))
        self.assertEqual("high", original["reasoning_effort"])

    def test_from_attempt_one_is_permitted_and_uses_override(self):
        base, rules = parse_step(
            "plan", {"overrides": [{"from_attempt": 1, **HIGHER}]}, 3,
        )
        self.assertEqual((HIGHER, 1), select("plan", 1, base, rules))
        self.assertEqual((HIGHER, 1), select("plan", 3, base, rules))

    def test_model_only_and_provider_only_overrides_are_not_accepted(self):
        for override in (
            {"from_attempt": 2, "model": "gpt-6-sol"},
            {"from_attempt": 2, "reasoning_effort": "xhigh"},
            {"from_attempt": 2, "adapter": "codex", "model": "gpt-6-sol"},
            {"from_attempt": 2, **CODEX, "provider": "deepseek"},
            {"from_attempt": 2, "adapter": "pi", "model": "deepseek-flash",
             "reasoning_effort": "high"},
            {"from_attempt": 2, **PI, "unexpected": "test"},
        ):
            with self.subTest(override=override), self.assertRaisesRegex(
                AttemptRoutingError, "ROUTING_FIELDS_INVALID"
            ):
                parse_step("code", {"overrides": [override]}, 3)

    def test_thresholds_must_be_strictly_increasing_and_within_max_attempts(self):
        for thresholds, code in (
            ([0], "ROUTING_THRESHOLD_INVALID"),
            ([-1], "ROUTING_THRESHOLD_INVALID"),
            ([4], "ROUTING_THRESHOLD_INVALID"),
            ([True], "ROUTING_THRESHOLD_INVALID"),
            (["2"], "ROUTING_THRESHOLD_INVALID"),
            ([1.5], "ROUTING_THRESHOLD_INVALID"),
            ([2, 2], "ROUTING_THRESHOLDS_NOT_INCREASING"),
            ([3, 2], "ROUTING_THRESHOLDS_NOT_INCREASING"),
        ):
            with self.subTest(thresholds=thresholds), self.assertRaisesRegex(
                AttemptRoutingError, code
            ):
                parse_step("code", {
                    "overrides": [{"from_attempt": t, **CODEX} for t in thresholds],
                }, 3)

    def test_non_array_overrides_or_bad_items_are_rejected(self):
        for overrides in ({}, "attempt >= 2", [7], [None], [True]):
            with self.subTest(overrides=overrides), self.assertRaisesRegex(
                AttemptRoutingError, "ROUTING_OVERRIDES_INVALID|ROUTING_OVERRIDE_INVALID"
            ):
                parse_step("plan", {"overrides": overrides}, 3)

    def test_invalid_default_adapter_or_bad_inherited_values_fail_closed(self):
        for step, overrides, error in (
            ("plan", {"adapter": "pi"}, "ROUTING_UNSUPPORTED_ADAPTER"),
            ("code", {"adapter": "codex"}, "ROUTING_DEFAULT_INCOMPLETE"),
            ("review", {"adapter": "pi", "model": "x",
                        "reasoning_effort": "high"}, "ROUTING_UNSUPPORTED_ADAPTER"),
            ("code", {"adapter": "codex", "model": "gpt-6-sol",
                      "reasoning_effort": "high", "provider": "deepseek"},
             "ROUTING_FIELDS_INVALID"),
            ("code", {"provider": ""}, "ROUTING_VALUE_INVALID"),
            ("plan", {"model": "bad model"}, "ROUTING_VALUE_INVALID"),
            ("plan", {"reasoning_effort": "max"}, "ROUTING_EFFORT_UNSUPPORTED"),
            ("code", {"reasoning_effort": "invalid"}, "ROUTING_EFFORT_UNSUPPORTED"),
            ("code", {"adapter": "ghost"}, "ROUTING_UNSUPPORTED_ADAPTER"),
        ):
            with self.subTest(step=step, values=overrides), self.assertRaisesRegex(
                AttemptRoutingError, error
            ):
                parse_step(step, overrides, 3)

    def test_codex_rejects_provider_with_clear_pi_only_explanation(self):
        invalid = {
            **CODEX, "provider": "deepseek",
        }
        with self.assertRaises(AttemptRoutingError) as base:
            parse_step("code", invalid, 3)
        self.assertIn("ROUTING_FIELDS_INVALID", str(base.exception))
        self.assertIn("steps.code.provider", str(base.exception))
        self.assertIn("only valid for adapter='pi'", str(base.exception))
        self.assertIn("adapter, model, reasoning_effort", str(base.exception))

        with self.assertRaises(AttemptRoutingError) as override:
            parse_step("code", {
                "overrides": [{"from_attempt": 2, **invalid}],
            }, 3)
        self.assertIn("steps.code.overrides[0].provider", str(override.exception))
        self.assertIn("Codex fields: adapter, model, reasoning_effort",
                      str(override.exception))

    def test_pi_override_missing_provider_lists_all_required_fields(self):
        with self.assertRaises(AttemptRoutingError) as caught:
            parse_step("code", {
                "overrides": [
                    {"from_attempt": 2, "adapter": "pi",
                     "model": "deepseek-flash", "reasoning_effort": "high"}
                ],
            }, 3)
        message = str(caught.exception)
        self.assertIn("ROUTING_FIELDS_INVALID", message)
        self.assertIn("steps.code.overrides[0]", message)
        self.assertIn("missing required fields: ['provider']", message)
        self.assertIn("allowed fields: adapter, model, provider, reasoning_effort",
                      message)

    def test_unsupported_effort_reports_adapter_path_value_and_permitted_values(self):
        cases = (
            ("plan", {"reasoning_effort": "max"}, "'low'", "'xhigh'"),
            ("code", {"reasoning_effort": "extra-high"}, "'off'", "'max'"),
            ("code", {"adapter": "codex", "model": "gpt-6-sol",
                      "reasoning_effort": "max"}, "'low'", "'xhigh'"),
        )
        for step, supplied, first, last in cases:
            with self.subTest(step=step, supplied=supplied):
                with self.assertRaises(AttemptRoutingError) as caught:
                    parse_step(step, supplied, 3)
                message = str(caught.exception)
                self.assertIn("ROUTING_EFFORT_UNSUPPORTED", message)
                self.assertIn(f"steps.{step}.reasoning_effort", message)
                self.assertIn(f"={supplied['reasoning_effort']!r}", message)
                self.assertIn("supported values:", message)
                self.assertIn(first, message)
                self.assertIn(last, message)
                self.assertIn("checked by selected-model preflight", message)

    def test_wrong_adapter_and_threshold_errors_list_valid_alternatives(self):
        with self.assertRaises(AttemptRoutingError) as wrong_adapter:
            parse_step("review", {"adapter": "pi"}, 3)
        self.assertIn("steps.review.adapter='pi'", str(wrong_adapter.exception))
        self.assertIn("supported adapters for review: 'codex'",
                      str(wrong_adapter.exception))

        with self.assertRaises(AttemptRoutingError) as bad_number:
            parse_step("code", {
                "overrides": [{"from_attempt": 0, **CODEX}],
            }, 3)
        self.assertIn("from_attempt=0", str(bad_number.exception))
        self.assertIn("ONE-BASED integer between 1 and max_attempts (3)",
                      str(bad_number.exception))

        with self.assertRaises(AttemptRoutingError) as order:
            parse_step("code", {
                "overrides": [
                    {"from_attempt": 2, **CODEX},
                    {"from_attempt": 2, **CODEX},
                ],
            }, 3)
        self.assertIn("previous threshold 2", str(order.exception))
        self.assertIn("strictly increasing", str(order.exception))

    def test_arbitrary_model_uses_adapter_level_validation_not_guessed_capability(self):
        identity, rules = parse_step("code", {
            "adapter": "codex", "model": "new-unlisted-model",
            "reasoning_effort": "xhigh",
        }, 3)
        self.assertEqual([], rules)
        self.assertEqual("new-unlisted-model", identity["model"])
        self.assertEqual("xhigh", identity["reasoning_effort"])

    def test_validation_of_injected_route_data_rejects_bad_runtime_shape(self):
        for step, attempt in (("plan", 0), ("plan", -1), ("code", True),
                              ("review", "2"), ("other", 1)):
            with self.subTest(step=step, attempt=attempt), self.assertRaisesRegex(
                AttemptRoutingError, "ROUTING_ATTEMPT_INVALID"
            ):
                select(step, attempt, CODEX, [])
        for rules in (
            [False], [{"from_attempt": 0, "identity": CODEX}],
            [{"from_attempt": 2, "identity": CODEX},
             {"from_attempt": 1, "identity": CODEX}],
            [{"from_attempt": 1, "identity": {"adapter": "codex"}}],
        ):
            with self.subTest(rules=rules), self.assertRaises(AttemptRoutingError):
                select("plan", 2, CODEX, rules)
        for spec in (None, [], {}, {"adapter": "missing", "model": "x",
                                    "reasoning_effort": "high"}):
            with self.subTest(spec=spec), self.assertRaises(AttemptRoutingError):
                validate_spec("code", spec, path="test")
        with self.assertRaisesRegex(AttemptRoutingError, "ROUTING_INVALID_LIMIT"):
            parse_step("code", {}, True)

    def test_adapter_factory_validates_each_phase_and_identity(self):
        self.assertIsInstance(make_adapter("plan", CODEX), CodexAdapter)
        self.assertIsInstance(make_adapter("review", HIGHER), CodexAdapter)
        adapter = make_adapter("code", PI)
        self.assertIsInstance(adapter, PiAdapter)
        self.assertEqual(PI, adapter.identity())
        codex_coder = make_adapter("code", CODEX)
        self.assertIsInstance(codex_coder, CodexCodingAdapter)
        self.assertEqual(CODEX, codex_coder.identity())
        with self.assertRaisesRegex(AttemptRoutingError, "ROUTING_UNSUPPORTED_ADAPTER"):
            make_adapter("plan", PI)

    def test_toml_routing_resolves_default_and_subsequent_coding_models(self):
        with tempfile.TemporaryDirectory() as scope:
            config_file = Path(scope) / "grind.toml"
            config_file.write_text(
                '[steps.code]\nmax_attempts = 3\n'
                'adapter = "pi"\nprovider = "deepseek"\n'
                'model = "deepseek-flash"\nreasoning_effort = "high"\n'
                '[[steps.code.overrides]]\nfrom_attempt = 2\n'
                'adapter = "codex"\nmodel = "gpt-6-sol"\n'
                'reasoning_effort = "high"\n'
            )
            config = load_config(cwd=Path(scope))
            self.assertEqual(PI, config.attempt_routes["code"]["default"])
            rules = config.attempt_routes["code"]["overrides"]
            for attempt, adapter_type in ((1, "pi"), (2, "codex"), (3, "codex")):
                with self.subTest(attempt=attempt):
                    identity, _ = select("code", attempt, PI, rules)
                    self.assertEqual(adapter_type, identity["adapter"])
            self.assertEqual(3, config.attempt_limits["code"])

    def test_toml_invalid_or_ambiguous_routes_are_rejected(self):
        samples = (
            ('from_attempt = 0\n' + "adapter = \"codex\"\n" +
             'model = "gpt-6-sol"\nreasoning_effort = "high"\n',
             "ROUTING_THRESHOLD_INVALID"),
            ('from_attempt = 2\nadapter = "codex"\nmodel = "gpt-6-sol"\n',
             "ROUTING_FIELDS_INVALID"),
            ('from_attempt = 2\nadapter = "codex"\nmodel = "gpt-6-sol"\n'
             'reasoning_effort = "high"\nprovider = "deepseek"\n',
             "ROUTING_FIELDS_INVALID"),
        )
        for override, code in samples:
            with self.subTest(code=code), tempfile.TemporaryDirectory() as d:
                Path(d, "grind.toml").write_text(
                    '[steps.code]\nmax_attempts = 3\n'
                    '[[steps.code.overrides]]\n' + override
                )
                with self.assertRaisesRegex(ConfigurationError, code):
                    load_config(cwd=Path(d))


if __name__ == "__main__":
    unittest.main()
