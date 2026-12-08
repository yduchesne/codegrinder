"""Few-shot examples are executable response-contract fixtures, not just prose."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from jsonschema import Draft202012Validator

from codegrinder import engine, blocker_handler, structured_examples
from codegrinder.prompt_artifacts import PromptArtifactError, fingerprint


class TestStructuredExamples(unittest.TestCase):
    def test_all_example_responses_match_production_schema_and_semantics(self):
        schemas = engine.ROOT / "schemas"
        expected = {
            "PLAN": ("plan", {"READY", "BLOCKED"}),
            "REPLAN": ("plan", {"READY", "BLOCKED"}),
            "REVIEW": ("review", {"PASS", "CHANGES_REQUIRED", "STOP"}),
            "BLOCKER": ("blocker", {"MITIGATION_PROPOSED", "OPERATOR_REQUIRED"}),
        }
        self.assertEqual(set(expected), set(structured_examples.EXAMPLE_FILES))
        for state, (schema_name, dispositions) in expected.items():
            schema = json.loads((schemas / f"{schema_name}.schema.json").read_text(encoding="utf-8"))
            Draft202012Validator.check_schema(schema)
            validator = Draft202012Validator(schema)
            actual = set()
            examples = structured_examples.load_examples(state)
            for example in examples:
                with self.subTest(state=state, example=example["id"]):
                    response = example["response"]
                    validator.validate(response)
                    disposition = response["verdict"] if state == "REVIEW" else response["status"]
                    self.assertNotIn(disposition, actual)
                    actual.add(disposition)
                    if state in ("PLAN", "REPLAN"):
                        if disposition == "BLOCKED":
                            self.assertEqual("", response["plan_markdown"])
                            with self.assertRaisesRegex(engine.PlanningBlocked, "^PLANNING_BLOCKED:"):
                                engine.validate_plan(response)
                        else:
                            self.assertEqual("", response["blocker"])
                            self.assertEqual(response["plan_markdown"], engine.validate_plan(response))
                    elif state == "REVIEW":
                        if disposition == "STOP":
                            with self.assertRaisesRegex(engine.OutcomeBlocked, "^REVIEW_STOP:"):
                                engine.validate_review(response)
                        else:
                            self.assertEqual((disposition, response["plan_markdown"]), engine.validate_review(response))
                        if disposition == "CHANGES_REQUIRED":
                            for finding in response["findings"]:
                                self.assertIn(finding["id"], response["plan_markdown"])
                    else:
                        self.assertEqual(response, blocker_handler.validate_decision(response))
            self.assertEqual(dispositions, actual, state)

    def test_rendering_is_deterministic_and_records_exact_package_bytes(self):
        for state, filename in structured_examples.EXAMPLE_FILES.items():
            with self.subTest(state=state):
                sources = []
                prompt = structured_examples.append_examples("BASELINE", state=state, sources=sources)
                self.assertTrue(prompt.startswith("BASELINE\n\nCORE STRUCTURED RESPONSE EXAMPLES"))
                self.assertIn("not current PR evidence", prompt)
                self.assertIn("Return exactly one response matching the supplied production schema", prompt)
                self.assertTrue(prompt.endswith("Respond to the actual PR and actual evidence, not the examples."))
                self.assertEqual(prompt, structured_examples.append_examples("BASELINE", state=state))
                path = structured_examples.EXAMPLES_ROOT / filename
                self.assertEqual([{"role": "structured_examples", "path": str(path),
                                   **fingerprint(path.read_bytes())}], sources)
                for example in structured_examples.load_examples(state):
                    self.assertIn(example["input"], prompt)
                    self.assertIn(json.dumps(example["response"], indent=2, ensure_ascii=True), prompt)
                for other in structured_examples.EXAMPLE_FILES:
                    if other != state:
                        for example in structured_examples.load_examples(other):
                            self.assertNotIn(example["id"], prompt)
        for state in ("CODE", "CODE_FIXUP"):
            sources = []
            self.assertEqual("BASELINE", structured_examples.append_examples("BASELINE", state=state, sources=sources))
            self.assertEqual([], sources)

    def test_missing_invalid_or_oversized_examples_fail_closed(self):
        valid = {"version": 1, "state": "PLAN", "examples": [
            {"id": "A", "input": "An input", "response": {}},
            {"id": "B", "input": "Another input", "response": {}},
        ]}
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = root / "plan.json"
            with patch.object(structured_examples, "EXAMPLES_ROOT", root):
                with self.assertRaisesRegex(PromptArtifactError, "PROMPT_ARTIFACT_UNREADABLE"):
                    structured_examples.load_examples("PLAN")
                with self.assertRaisesRegex(PromptArtifactError, "PROMPT_EXAMPLES_UNKNOWN_STATE"):
                    structured_examples.load_examples("CODE")
                for invalid in (
                    "not JSON", "[]", json.dumps({**valid, "version": True}),
                    json.dumps({**valid, "state": "REVIEW"}),
                    json.dumps({**valid, "examples": []}),
                    json.dumps({**valid, "examples": [valid["examples"][0]] * 2}),
                    json.dumps({**valid, "examples": [valid["examples"][0], {"id": "B", "input": "", "response": {}}]}),
                    json.dumps({**valid, "examples": [valid["examples"][0], {"id": "B", "input": "x", "response": []}]}),
                ):
                    with self.subTest(invalid=invalid):
                        path.write_text(invalid, encoding="utf-8")
                        sources = []
                        with self.assertRaisesRegex(PromptArtifactError, "PROMPT_EXAMPLES_INVALID"):
                            structured_examples.append_examples("BASELINE", state="PLAN", sources=sources)
                        self.assertEqual([], sources)
                path.write_bytes(b"x" * (structured_examples.MAX_EXAMPLE_BYTES + 1))
                with self.assertRaisesRegex(PromptArtifactError, "PROMPT_ARTIFACT_TOO_LARGE"):
                    structured_examples.load_examples("PLAN")
                path.unlink()
                target = root / "outside.json"
                target.write_text(json.dumps(valid), encoding="utf-8")
                path.symlink_to(target)
                with self.assertRaisesRegex(PromptArtifactError, "PROMPT_ARTIFACT_UNREADABLE"):
                    structured_examples.load_examples("PLAN")
