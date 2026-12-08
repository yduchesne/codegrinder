"""The shipped demonstrations must be accepted by the actual response contracts."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from jsonschema import Draft202012Validator

from codegrinder import blocker_handler, engine, structured_examples
from codegrinder.prompt_artifacts import PromptArtifactError, fingerprint


class TestStructuredExamples(unittest.TestCase):
    def test_all_examples_match_production_schema_and_semantics(self):
        schema_root = Path(engine.__file__).resolve().parent / "schemas"
        expected = {
            "plan": {"READY", "BLOCKED"},
            "replan": {"READY", "BLOCKED"},
            "review": {"PASS", "CHANGES_REQUIRED", "STOP"},
            "blocker": {"MITIGATION_PROPOSED", "OPERATOR_REQUIRED"},
        }
        self.assertEqual(set(expected), set(structured_examples.EXAMPLE_STEPS))
        for step, outcomes in expected.items():
            schema_step = "plan" if step == "replan" else step
            schema = json.loads((schema_root / (schema_step + ".schema.json")).read_text(encoding="utf-8"))
            Draft202012Validator.check_schema(schema)
            validator = Draft202012Validator(schema)
            bundle, _ = structured_examples.load_bundle(step)
            observed = set()
            for case in bundle["examples"]:
                with self.subTest(step=step, case=case["id"]):
                    response = case["response"]
                    validator.validate(response)
                    outcome = response["verdict"] if step == "review" else response["status"]
                    self.assertNotIn(outcome, observed)
                    observed.add(outcome)
                    if step in {"plan", "replan"}:
                        if outcome == "BLOCKED":
                            self.assertEqual("", response["plan_markdown"])
                            with self.assertRaisesRegex(engine.PlanningBlocked, "PLANNING_BLOCKED:"):
                                engine.validate_plan(response)
                        else:
                            self.assertEqual("", response["blocker"])
                            self.assertEqual(response["plan_markdown"], engine.validate_plan(response))
                    elif step == "review":
                        if outcome == "STOP":
                            with self.assertRaisesRegex(engine.OutcomeBlocked, "REVIEW_STOP:"):
                                engine.validate_review(response)
                        else:
                            self.assertEqual((outcome, response["plan_markdown"]), engine.validate_review(response))
                        if outcome == "CHANGES_REQUIRED":
                            for finding in response["findings"]:
                                self.assertIn(finding["id"], response["plan_markdown"])
                    else:
                        self.assertEqual(response, blocker_handler.validate_decision(response))
            self.assertEqual(outcomes, observed, step)

    def test_render_preserves_input_and_records_exact_package_bytes(self):
        for step in structured_examples.EXAMPLE_STEPS:
            with self.subTest(step=step):
                sources = [{"role": "existing_source"}]
                prompt = structured_examples.append_examples("ACTUAL TASK", step, sources)
                self.assertTrue(prompt.startswith("ACTUAL TASK\n\n"))
                self.assertIn("ILLUSTRATIVE STRUCTURED RESPONSE EXAMPLES — " + step.upper(), prompt)
                self.assertIn("Do not copy example paths", prompt)
                self.assertIn("Return one structured response", prompt)
                self.assertIn("takes precedence over supplemental template instructions", prompt)
                self.assertIn("Do not treat any example disposition as a default", prompt)
                self.assertEqual(prompt, structured_examples.append_examples("ACTUAL TASK", step, []))
                bundle, source = structured_examples.load_bundle(step)
                self.assertEqual(step.upper(), bundle["state"])
                for other in structured_examples.EXAMPLE_STEPS:
                    if other != step:
                        other_bundle, _ = structured_examples.load_bundle(other)
                        for case in other_bundle["examples"]:
                            self.assertNotIn(json.dumps(case["id"]), prompt)
                self.assertIn(json.dumps(bundle["examples"], indent=2, ensure_ascii=True), prompt)
                self.assertEqual([{"role": "existing_source"}, source], sources)
                self.assertEqual("structured_examples", source["role"])
                self.assertEqual(step + ".json", Path(source["path"]).name)
                self.assertEqual(fingerprint(Path(source["path"]).read_bytes()),
                                 {key: source[key] for key in ("sha256", "size_bytes")})

    def test_invalid_or_missing_bundle_is_not_silently_ignored(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(structured_examples, "EXAMPLE_ROOT", Path(tmp)):
            path = Path(tmp) / "plan.json"
            with self.assertRaisesRegex(PromptArtifactError, "PROMPT_ARTIFACT_UNREADABLE"):
                structured_examples.load_bundle("plan")
            case = {"id": "example", "scenario": "Fictional case", "response": {}}
            second = {**case, "id": "second"}
            valid = {"version": 1, "state": "PLAN", "examples": [case, second]}
            for invalid in (
                "not JSON", "[]", json.dumps({**valid, "version": True}),
                json.dumps({**valid, "version": 2}),
                json.dumps({**valid, "state": "REVIEW"}),
                json.dumps({k: v for k, v in valid.items() if k != "state"}),
                json.dumps({**valid, "examples": []}),
                json.dumps({**valid, "examples": [case]}),
                json.dumps({**valid, "examples": [case, case]}),
                json.dumps({**valid, "examples": [case, {**second, "response": []}]}),
                json.dumps({**valid, "examples": [case, {**second, "scenario": " "}]}),
            ):
                with self.subTest(value=invalid[:80]):
                    path.write_text(invalid, encoding="utf-8")
                    sources = []
                    with self.assertRaisesRegex(PromptArtifactError, "PROMPT_EXAMPLES_INVALID"):
                        structured_examples.append_examples("ACTUAL TASK", "plan", sources)
                    self.assertEqual([], sources)
            path.write_bytes(b"x" * (structured_examples.MAX_EXAMPLE_BYTES + 1))
            with self.assertRaisesRegex(PromptArtifactError, "PROMPT_ARTIFACT_TOO_LARGE"):
                structured_examples.load_bundle("plan")
            path.unlink()
            target = Path(tmp) / "outside.json"
            target.write_text(json.dumps(valid), encoding="utf-8")
            path.symlink_to(target)
            with self.assertRaisesRegex(PromptArtifactError, "PROMPT_ARTIFACT_UNREADABLE"):
                structured_examples.load_bundle("plan")
            with self.assertRaisesRegex(PromptArtifactError, "PROMPT_EXAMPLES_STEP_INVALID"):
                structured_examples.load_bundle("../other")
