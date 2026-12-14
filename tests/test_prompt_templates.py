"""Packaged prompt selection, rendering, validation and precedence tests."""
from __future__ import annotations

import hashlib
import tempfile
from unittest.mock import patch
import unittest
from pathlib import Path

from codegrinder.prompt_templates import (
    PROMPT_ROOT, PromptTemplateError, augment_prompt, describe_prompt_structure,
    parse_prompt_header, prompt_search_roots, supplemental_prompt,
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
        self.assertIn("CODEGRINDER_CHECK_ARTIFACT_DIR", content)
        self.assertIn("coding agent", content)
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
                      "the host is idle and ready to run performance benchmarking",
                      "CODEGRINDER_CHECK_ARTIFACT_DIR", "coding agent"):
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


    def test_packaged_blocker_prompt_preserves_read_only_script_migration(self):
        content = supplemental_prompt(
            step="blocker", state="BLOCKER", variables=self.values("blocker", "BLOCKER"),
        )
        self.assertIn("CODEGRINDER_CHECK_ARTIFACT_DIR", content)
        self.assertIn("result.json", content)
        self.assertIn("Do not edit or implement", content)
        self.assertIn("REPLAN", content)
        self.assertIn("coding agent", content)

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

    def test_header_is_removed_before_substitution_and_defaults_to_zero(self):
        path = self.write("plan/example.prompt.txt", (
            "\ufeff<# \r\n# General comment {{UNKNOWN_VARIABLE}}\r\n"
            "## Note: {{BROKEN\r\n#\r\n#>\r\n"
            "Plan {{PR_ID}}.\r\n"
        ))
        self.assertEqual("Plan BM-01.", self.render())
        self.assertEqual((0, "Plan {{PR_ID}}.\n"),
                         parse_prompt_header(path.read_text(encoding="utf-8"), path=path))
        for value, order in (("-100", -100), ("+12", 12), ("0003", 3), ("-0", 0)):
            with self.subTest(value=value):
                self.assertEqual((order, "Body"), parse_prompt_header(
                    f"<#\n# prompt-order: {value}\n#>\nBody", path=path,
                ))
        self.assertEqual((0, "Body\n<#\n# prompt-order: -1\n#>"), parse_prompt_header(
            "Body\n<#\n# prompt-order: -1\n#>", path=path,
        ))
        self.assertEqual((0, ""), parse_prompt_header("<#\n#>", path=path))
        self.assertEqual((0, "plain"), parse_prompt_header("plain", path=path))

    def test_invalid_headers_fail_closed_with_line_numbers(self):
        for header, error, line in (
            ("<#\n# comment\n", "PROMPT_HEADER_UNTERMINATED", 1),
            ("<#\nBare text\n#>\nBody", "PROMPT_HEADER_MALFORMED", 2),
            ("<#\n<#\n#>\nBody", "PROMPT_HEADER_MALFORMED", 2),
            ("<#\n# Prompt-order: 1\n#>\nBody", "PROMPT_HEADER_MALFORMED", 2),
            ("<#\n# Note: this is a comment\n#>\nBody", "PROMPT_HEADER_MALFORMED", 2),
            ("<#\n# prompt-oder: 1\n#>\nBody", "PROMPT_HEADER_UNKNOWN_INSTRUCTION", 2),
            ("<#\n# prompt-order: 1\n# prompt-order: 1\n#>\nBody",
             "PROMPT_HEADER_DUPLICATE_INSTRUCTION", 3),
        ):
            with self.subTest(header=header):
                self.write("plan/bad.prompt.txt", header)
                with self.assertRaisesRegex(PromptTemplateError, rf"{error}: .*bad\.prompt\.txt: line {line}"):
                    self.render()
        for value in ("", "1.0", "1e2", "0x10", "true", "--1", "1_000", "１２", "{{STATE}}",
                      "1 # comment", "9" * 5000):
            with self.subTest(value=value[:40]):
                self.write("plan/bad.prompt.txt", f"<#\n# prompt-order: {value}\n#>\nBody")
                with self.assertRaisesRegex(PromptTemplateError, "PROMPT_HEADER_INVALID_ORDER"):
                    self.render()

    def test_order_is_global_after_lookup_and_ties_are_stable(self):
        primary, state, package = (self.root / name for name in ("project", "state", "package"))
        winner = self.write("project/plan/plan/shared.prompt.txt", "<#\n# prompt-order: 20\n#>\nWINNER")
        tied_a = self.write("project/plan/plan/a.prompt.txt", "TIE-A")
        tied_z = self.write("project/plan/plan/z.prompt.txt", "<#\n# prompt-order: 0\n#>\nTIE-Z")
        state_tie = self.write("state/plan/a-state.prompt.txt", "<#\n# comment\n#>\nTIE-STATE")
        state_first = self.write("state/plan/z-early.prompt.txt", "<#\n# prompt-order: -1\n#>\nEARLY")
        package_first = self.write("package/plan/z-first.prompt.txt", "<#\n# prompt-order: -10\n#>\nFIRST")
        package_tie = self.write("package/plan/a-package.prompt.txt", "TIE-PACKAGE")
        shadowed = self.write("package/plan/shared.prompt.txt", "<#\n# prompt-order: -1000\n#>\nLOSER")
        self.write("state/plan/shared.prompt.txt", "<#\n# invalid-header: 1\n")  # also shadowed
        roots = (primary, state, package)
        sources = []
        result = supplemental_prompt(
            step="plan", state="PLAN", variables=self.values("plan", "PLAN"),
            roots=roots, lookup="cumulative", sources=sources,
        )
        self.assertEqual("FIRST\n\nEARLY\n\nTIE-A\n\nTIE-Z\n\nTIE-STATE\n\nTIE-PACKAGE\n\nWINNER", result)
        expected = [package_first, state_first, tied_a, tied_z, state_tie, package_tie, winner]
        self.assertEqual([str(path) for path in expected], [entry["path"] for entry in sources])
        for source, path in zip(sources, expected):
            raw = path.read_bytes()
            self.assertEqual(hashlib.sha256(raw).hexdigest(), source["sha256"])
            self.assertEqual(len(raw), source["size_bytes"])
        self.assertNotIn(str(shadowed), [entry["path"] for entry in sources])

        result = supplemental_prompt(
            step="plan", state="PLAN", variables=self.values("plan", "PLAN"),
            roots=roots, lookup="first",
        )
        self.assertEqual("TIE-A\n\nTIE-Z\n\nWINNER", result)
        output = "\n".join(describe_prompt_structure(roots, "cumulative"))
        plan = output.split("    plan/PLAN:\n", 1)[1].split("    plan/REPLAN:\n", 1)[0]
        aggregation = plan.split("Aggregation order (ascending prompt-order):\n", 1)[1]
        self.assertEqual([
            f"{index}. prompt-order={order} {path}" for index, (order, path)
            in enumerate(zip((-10, -1, 0, 0, 0, 0, 20), expected), 1)
        ], [line.strip() for line in aggregation.splitlines()])
        self.assertIn(f"SHADOWED: {shadowed} (winner: {winner})", plan)
        self.assertNotIn("BLOCKED:", plan)

    def test_header_only_file_is_a_match_and_raw_header_bytes_count(self):
        primary, package = self.root / "project", self.root / "package"
        empty = self.write("project/plan/shared.prompt.txt", "<#\n# prompt-order: -1\n#>\n")
        self.write("package/plan/shared.prompt.txt", "<#\n# invalid-header: 1\n")
        self.write("package/plan/unique.prompt.txt", "FALLBACK")
        def render(lookup, sources=None):
            return supplemental_prompt(
                step="plan", state="PLAN", variables=self.values("plan", "PLAN"),
                roots=(primary, package), lookup=lookup, sources=sources,
            )
        sources = []
        self.assertEqual("", render("first", sources))
        self.assertEqual([str(empty)], [entry["path"] for entry in sources])
        self.assertEqual("FALLBACK", render("cumulative"))
        with patch("codegrinder.prompt_templates._MAX_FILE_BYTES", empty.stat().st_size - 1):
            with self.assertRaisesRegex(PromptTemplateError, "PROMPT_TOO_LARGE"):
                render("first")
        with patch("codegrinder.prompt_templates._MAX_TOTAL_BYTES", empty.stat().st_size):
            self.assertEqual("", render("first"))
            with self.assertRaisesRegex(PromptTemplateError, "PROMPT_TOO_LARGE"):
                render("cumulative")

    def test_invalid_winning_header_blocks_even_when_lower_copy_is_valid(self):
        primary, package = self.root / "project", self.root / "package"
        self.write("project/plan/shared.prompt.txt", "<#\n# prompt-order: nope\n#>\nSECRET")
        self.write("package/plan/shared.prompt.txt", "VALID")
        for mode in ("first", "cumulative"):
            with self.subTest(mode=mode):
                with self.assertRaisesRegex(PromptTemplateError, "PROMPT_HEADER_INVALID_ORDER"):
                    supplemental_prompt(step="plan", state="PLAN", variables=self.values("plan", "PLAN"),
                                        roots=(primary, package), lookup=mode)
                output = "\n".join(describe_prompt_structure((primary, package), mode))
                self.assertIn("PROMPT_HEADER_INVALID_ORDER", output)
                self.assertIn("RESULT: lookup would stop", output)
                self.assertNotIn("SECRET", output)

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
