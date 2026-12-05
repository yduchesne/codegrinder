"""Packaged prompt selection, rendering, validation and precedence tests."""
from __future__ import annotations

import tempfile
from unittest.mock import patch
import unittest
from pathlib import Path

from codegrinder.prompt_templates import (
    PROMPT_ROOT, PromptTemplateError, augment_prompt, describe_prompt_structure,
    prompt_search_roots, supplemental_prompt,
)


class TestPromptTemplates(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "prompts"

    def write(self, path: str, content: str) -> Path:
        destination = self.root / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(content, encoding="utf-8")
        return destination

    def values(self, step: str, state: str) -> dict[str, str]:
        data = {
            "STATE": state,
            "STEP": step,
            "PR_ID": "BM-01",
            "PATH_ROADMAP": "/tmp/Roadmaps/my roadmap.md",
            "PATH_AUTHORING_GUIDE": "/tmp/Guides/authoring guide.md",
        }
        if step == "plan":
            filename = "plan-fixup-1.md" if state == "REPLAN" else "plan.md"
            data["PATH_GENERATED_PLAN"] = f"/tmp/state/artifacts/BM-01/{filename}"
        elif step == "review":
            data["PATH_GENERATED_PLAN"] = "/tmp/state/artifacts/BM-01/review-plan-1.md"
        return data

    def render(self, step: str = "plan", state: str = "PLAN") -> str:
        return supplemental_prompt(root=self.root, step=step, state=state, variables=self.values(step, state))

    def test_packaged_general_plan_prompt_is_present(self):
        self.assertTrue((PROMPT_ROOT / "plan" / "general.prompt.txt").is_file())
        content = supplemental_prompt(
            step="plan", state="PLAN", variables=self.values("plan", "PLAN"),
        )
        self.assertIn("Provide a detailed plan for PR BM-01", content)
        self.assertIn("low-reasoning coding agent", content)
        self.assertIn("the host is idle and ready to run performance benchmarking", content)
        self.assertIn("/tmp/state/artifacts/BM-01/plan.md", content)
        self.assertIn("/tmp/Guides/authoring guide.md", content)
        self.assertIn("do not create or modify files", content)
        self.assertNotIn("{{", content)

    def test_packaged_replan_prompt_replaces_general_plan_prompt(self):
        template = PROMPT_ROOT / "plan/replan/general.prompt.txt"
        self.assertTrue(template.is_file())
        values = self.values("plan", "REPLAN")
        sources = []
        content = supplemental_prompt(
            step="plan", state="REPLAN", variables=values, sources=sources,
        )
        self.assertTrue(content.startswith("Provide a detailed plan for the fixes."))
        self.assertNotIn("Provide a detailed plan for PR", content)
        for token in ("plan_markdown", values["PATH_GENERATED_PLAN"],
                      values["PATH_AUTHORING_GUIDE"], "do not create or modify files",
                      "decision matrix", "low-reasoning coding agent",
                      "the host is idle and ready to run performance benchmarking"):
            self.assertIn(token, content)
        self.assertNotIn("{{", content)
        self.assertEqual([str(template)], [source["path"] for source in sources])

        local = self.write("plan/replan/general.prompt.txt", "LOCAL REPLAN")
        for lookup in ("first", "cumulative"):
            with self.subTest(lookup=lookup):
                sources = []
                self.assertEqual("LOCAL REPLAN", supplemental_prompt(
                    step="plan", state="REPLAN", variables=values, sources=sources,
                    roots=(self.root, PROMPT_ROOT), lookup=lookup,
                ))
                self.assertEqual([str(local)], [source["path"] for source in sources])

    def test_packaged_general_review_prompt_is_present(self):
        self.assertTrue((PROMPT_ROOT / "review" / "general.prompt.txt").is_file())
        content = supplemental_prompt(
            step="review", state="REVIEW", variables=self.values("review", "REVIEW"),
        )
        for token in ("plan_markdown", "/tmp/state/artifacts/BM-01/review-plan-1.md",
                      "/tmp/Guides/authoring guide.md", "do not create or modify files",
                      "decision matrix", "low-reasoning coding agent"):
            self.assertIn(token, content)
        self.assertNotIn("{{", content)
        values = self.values("review", "REVIEW")
        del values["PATH_GENERATED_PLAN"]
        with self.assertRaisesRegex(PromptTemplateError, "PROMPT_VARIABLES_INVALID"):
            supplemental_prompt(step="review", state="REVIEW", variables=values)

    def test_step_fallback_and_all_defined_variables(self):
        self.write("plan/01.prompt.txt", (
            "{{STATE}} | {{STEP}} | {{PR_ID}} | {{PATH_ROADMAP}} | "
            "{{PATH_AUTHORING_GUIDE}} | {{PATH_GENERATED_PLAN}}"
        ))
        result = self.render()
        self.assertEqual(
            "PLAN | plan | BM-01 | /tmp/Roadmaps/my roadmap.md | "
            "/tmp/Guides/authoring guide.md | /tmp/state/artifacts/BM-01/plan.md",
            result,
        )
        self.assertEqual(
            "REPLAN", self.render("plan", "REPLAN").split(" | ")[0],
        )

    def test_state_specific_overrides_general_without_merging(self):
        self.write("plan/general.prompt.txt", "STEP-GENERAL")
        self.write("plan/replan/02.prompt.txt", "STATE-SECOND")
        self.write("plan/replan/01.prompt.txt", "STATE-FIRST")
        self.assertEqual("STEP-GENERAL", self.render("plan", "PLAN"))
        self.assertEqual("STATE-FIRST\n\nSTATE-SECOND", self.render("plan", "REPLAN"))

    def test_existing_empty_state_directory_suppresses_general(self):
        self.write("plan/general.prompt.txt", "STEP-GENERAL")
        (self.root / "plan" / "replan").mkdir()
        self.assertEqual("", self.render("plan", "REPLAN"))

    def test_ordered_roots_and_modes(self):
        primary = self.root / "project"
        state = self.root / "workflow"
        package = self.root / "package"
        with patch("codegrinder.prompt_templates.PROMPT_ROOT", package):
            roots = prompt_search_roots(primary, state)
            self.assertEqual((primary, state / "prompts", package), roots)
            self.assertEqual((primary, package), prompt_search_roots(primary, None))
        self.write("package/plan/general.prompt.txt", "PACKAGE")
        self.write("workflow/prompts/plan/general.prompt.txt", "STATE")
        self.write("project/review/general.prompt.txt", "OTHER-STEP")
        self.write("project/plan/ignored.txt", "IGNORED")

        def render(lookup="first", phase="PLAN", sources=None):
            return supplemental_prompt(
                step="plan", state=phase, variables=self.values("plan", phase),
                roots=roots, lookup=lookup, sources=sources,
            )

        self.assertEqual("STATE", render())
        self.assertEqual("STATE", render("cumulative"))
        self.write("project/plan/z.prompt.txt", "PROJECT-Z")
        self.write("project/plan/a.prompt.txt", "PROJECT-A")
        sources = []
        self.assertEqual("PROJECT-A\n\nPROJECT-Z", render(sources=sources))
        self.assertEqual([str(primary / "plan" / name) for name in ("a.prompt.txt", "z.prompt.txt")],
                         [entry["path"] for entry in sources])
        sources = []
        self.assertEqual("PROJECT-A\n\nPROJECT-Z\n\nSTATE", render("cumulative", sources=sources))
        self.assertEqual(["supplemental_template"] * 3, [entry["role"] for entry in sources])
        self.assertEqual([str(primary / "plan/a.prompt.txt"), str(primary / "plan/z.prompt.txt"),
                          str(state / "prompts/plan/general.prompt.txt")], [entry["path"] for entry in sources])
        self.write("project/plan/replan/ignored.md", "IGNORED")
        self.write("workflow/prompts/plan/replan/specific.prompt.txt", "STATE-REPLAN")
        self.assertEqual("STATE-REPLAN", render(phase="REPLAN"))
        self.assertEqual("STATE-REPLAN\n\nPACKAGE", render("cumulative", "REPLAN"))
        self.write("project/plan/replan/empty.prompt.txt", " \n")
        self.assertEqual("", render(phase="REPLAN"))
        self.assertEqual("STATE-REPLAN\n\nPACKAGE", render("cumulative", "REPLAN"))
        self.write("package/plan/replan/bad.prompt.txt", "{{UNLISTED}}")
        self.assertEqual("", render(phase="REPLAN"))
        with self.assertRaisesRegex(PromptTemplateError, "PROMPT_UNKNOWN_VARIABLE"):
            render("cumulative", "REPLAN")

    def test_missing_roots_and_invalid_root_do_not_silently_fall_back(self):
        primary = self.root / "project"
        state = self.root / "workflow" / "prompts"
        package = self.root / "package"
        self.write("package/plan/general.prompt.txt", "PACKAGE")

        def render(lookup="first"):
            return supplemental_prompt(
                step="plan", state="PLAN", variables=self.values("plan", "PLAN"),
                roots=(primary, state, package), lookup=lookup,
            )

        self.assertEqual("PACKAGE", render())
        self.assertEqual("PACKAGE", render("cumulative"))
        primary.mkdir()
        self.assertEqual("PACKAGE", render())
        primary.rmdir()
        primary.symlink_to(package, target_is_directory=True)
        with self.assertRaisesRegex(PromptTemplateError, "PROMPT_DIRECTORY_SYMLINK"):
            render()
        primary.unlink()
        primary.write_text("not a directory")
        with self.assertRaisesRegex(PromptTemplateError, "PROMPT_NOT_DIRECTORY"):
            render()

    def test_cumulative_deduplicates_roots_and_enforces_aggregate_limit(self):
        a = self.root / "a"
        b = self.root / "b"
        self.write("a/plan/general.prompt.txt", "abc")
        self.write("b/plan/general.prompt.txt", "{{UNLISTED}}")
        self.write("b/plan/unique.prompt.txt", "def")

        def render(lookup, roots):
            return supplemental_prompt(
                step="plan", state="PLAN", variables=self.values("plan", "PLAN"),
                roots=roots, lookup=lookup,
            )

        self.assertEqual("abc\n\ndef", render("cumulative", (a, a / ".." / "a", b)))
        self.assertEqual("", render("cumulative", (self.root / "missing",)))
        with patch("codegrinder.prompt_templates._MAX_TOTAL_BYTES", 5):
            self.assertEqual("abc", render("first", (a, b)))
            with self.assertRaisesRegex(PromptTemplateError, "PROMPT_TOO_LARGE"):
                render("cumulative", (a, b))
        with self.assertRaisesRegex(PromptTemplateError, "PROMPT_LOOKUP_INVALID"):
            render("merge", (a, b))
        with self.assertRaisesRegex(PromptTemplateError, "PROMPT_ROOTS_CONFLICT"):
            supplemental_prompt(step="plan", state="PLAN", variables=self.values("plan", "PLAN"),
                                root=a, roots=(b,))

    def test_duplicate_names_shadow_across_state_and_general_directories(self):
        primary = self.root / "project"
        local = self.root / "workflow/prompts"
        package = self.root / "package"
        winner = self.write("project/plan/plan/shared.prompt.txt", "")
        self.write("project/plan/plan/a.prompt.txt", "PROJECT")
        self.write("workflow/prompts/plan/shared.prompt.txt", "{{UNLISTED}}")
        self.write("workflow/prompts/plan/local.prompt.txt", "LOCAL")
        self.write("package/plan/package.prompt.txt", "PACKAGE")
        duplicate = package / "plan/shared.prompt.txt"
        duplicate.symlink_to(winner)
        roots = (primary, local, package)
        sources = []
        result = supplemental_prompt(step="plan", state="PLAN", variables=self.values("plan", "PLAN"),
                                     roots=roots, lookup="cumulative", sources=sources)
        self.assertEqual("PROJECT\n\nLOCAL\n\nPACKAGE", result)
        self.assertEqual([
            str(primary / "plan/plan/a.prompt.txt"), str(winner),
            str(local / "plan/local.prompt.txt"), str(package / "plan/package.prompt.txt"),
        ], [entry["path"] for entry in sources])
        output = "\n".join(describe_prompt_structure(roots, "cumulative"))
        plan = output.split("    plan/PLAN:\n", 1)[1].split("    plan/REPLAN:", 1)[0]
        self.assertIn(f"SHADOWED: {local / 'plan/shared.prompt.txt'} (winner: {winner})", plan)
        self.assertIn(f"SHADOWED: {duplicate} (winner: {winner})", plan)
        self.assertNotIn("BLOCKED:", plan)
        self.assertIn("INVALID:", output)  # inventory still identifies the unsafe symlink
        # An invalid winning file must not be bypassed in favor of a duplicate.
        winner.write_text("{{UNLISTED}}")
        with self.assertRaisesRegex(PromptTemplateError, "PROMPT_UNKNOWN_VARIABLE"):
            supplemental_prompt(step="plan", state="PLAN", variables=self.values("plan", "PLAN"),
                                roots=roots, lookup="cumulative")

    def test_structure_reports_blocked_and_unreachable_roots(self):
        primary = self.root / "project"
        local = self.root / "workflow/prompts"
        package = self.root / "package"
        self.write("project/plan/general.prompt.txt", "ok")
        self.write("workflow/prompts/plan/general.prompt.txt", "ok")
        self.write("package/plan/general.prompt.txt", "ok")
        bad = local / "plan/bad.prompt.txt"
        bad.symlink_to(local / "plan/general.prompt.txt")
        roots = (primary, local, package)
        first = "\n".join(describe_prompt_structure(roots, "first"))
        plan = first.split("    plan/PLAN:\n", 1)[1].split("    plan/REPLAN:", 1)[0]
        self.assertIn(f"SELECTED: {primary}", plan)
        self.assertIn(f"SHADOWED (earlier root matched): {local}", plan)
        self.assertNotIn("RESULT: lookup would stop", plan)
        cumulative = "\n".join(describe_prompt_structure(roots, "cumulative"))
        plan = cumulative.split("    plan/PLAN:\n", 1)[1].split("    plan/REPLAN:", 1)[0]
        self.assertIn(f"BLOCKED: {local}", plan)
        self.assertIn("PROMPT_NOT_REGULAR_FILE", plan)
        self.assertIn(f"NOT REACHED (earlier lookup error): {package}", plan)
        self.assertIn("RESULT: lookup would stop", plan)
        self.assertIn("INVALID:", cumulative)
        bad.unlink()
        self.write("workflow/prompts/plan/unique.prompt.txt", "ok")
        with patch("codegrinder.prompt_templates._MAX_TOTAL_BYTES", 3):
            output = "\n".join(describe_prompt_structure(roots, "cumulative"))
            self.assertIn("PROMPT_TOO_LARGE: aggregate supplemental templates", output)

    def test_lowercase_directories_and_suffix_filter(self):
        self.write("code/general.prompt.txt", "CODE-GENERAL")
        self.write("code/CODE_FIXUP/ignored.prompt.txt", "WRONG-CASE")
        self.write("code/code_fixup/valid.prompt.txt", "{{STATE}} {{STEP}} {{PR_ID}}")
        self.write("code/code_fixup/not-a-prompt.txt", "IGNORED")
        self.assertEqual("CODE-GENERAL", self.render("code", "CODE"))
        self.assertEqual("CODE_FIXUP code BM-01", self.render("code", "CODE_FIXUP"))
        self.assertEqual("", self.render("review", "REVIEW"))
        self.write("review/review/guidance.prompt.txt", "REVIEW-ONLY")
        self.assertEqual("REVIEW-ONLY", self.render("review", "REVIEW"))

    def test_multiple_files_sorted_and_base_prompt_preserved(self):
        self.write("plan/z.prompt.txt", "second")
        self.write("plan/a.prompt.txt", "first")
        self.write("plan/wrong.txt", "ignored")
        self.assertEqual(
            "ORIGINAL\n\nfirst\n\nsecond",
            augment_prompt("ORIGINAL", root=self.root, step="plan", state="PLAN",
                           variables=self.values("plan", "PLAN")),
        )
        self.assertEqual(
            "ORIGINAL",
            augment_prompt("ORIGINAL", root=self.root, step="code", state="CODE",
                           variables=self.values("code", "CODE")),
        )

    def test_unknown_unavailable_and_malformed_variables_stop(self):
        for template in ("{{UNLISTED}}", "{{PATH_GENERATED_PLAN}}", "{{BROKEN", "{{ }}"):
            self.write("code/general.prompt.txt", template)
            with self.subTest(template=template), self.assertRaisesRegex(
                PromptTemplateError, "PROMPT_UNKNOWN_VARIABLE|PROMPT_MALFORMED_VARIABLE"
            ):
                self.render("code", "CODE")

    def test_wrong_step_state_or_values_stop(self):
        with self.assertRaisesRegex(PromptTemplateError, "PROMPT_INVALID_STEP_STATE"):
            self.render("code", "REVIEW")
        values = self.values("plan", "PLAN")
        del values["PATH_GENERATED_PLAN"]
        with self.assertRaisesRegex(PromptTemplateError, "PROMPT_VARIABLES_INVALID"):
            supplemental_prompt(root=self.root, step="plan", state="PLAN", variables=values)

    def test_unreadable_encoding_and_symlink_stop(self):
        bad = self.write("plan/bad.prompt.txt", "fine")
        bad.write_bytes(b"\xff\xfe")
        with self.assertRaisesRegex(PromptTemplateError, "PROMPT_UNREADABLE"):
            self.render()
        bad.unlink()
        outside = self.root.parent / "outside.prompt.txt"
        outside.write_text("UNTRUSTED")
        bad.symlink_to(outside)
        with self.assertRaisesRegex(PromptTemplateError, "PROMPT_NOT_REGULAR_FILE"):
            self.render()

    def test_state_specific_path_must_be_directory(self):
        self.write("plan/general.prompt.txt", "fine")
        self.write("plan/replan", "not a directory")
        with self.assertRaisesRegex(PromptTemplateError, "PROMPT_NOT_DIRECTORY"):
            self.render("plan", "REPLAN")


if __name__ == "__main__":
    unittest.main()
