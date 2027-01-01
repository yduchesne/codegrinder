import unittest
from pathlib import Path

from codegrinder.roadmap import RoadmapFormatError, parse_roadmap, roadmap_definition_sha256
from codegrinder.engine import StopWorkflow, validate_roadmap


SAMPLE = Path(__file__).resolve().parents[1] / "examples" / "roadmap.v2.md"


class TestMarkdownRoadmap(unittest.TestCase):
    def test_versioned_markdown_converts_to_controller_contract(self):
        config = parse_roadmap(SAMPLE.read_text(encoding="utf-8"))
        self.assertEqual("v2", config["revision"])
        self.assertEqual(["PR-001", "PR-002"], [p["id"] for p in config["prs"]])
        self.assertEqual([], config["prs"][0]["depends_on"])
        self.assertEqual(["PR-001"], config["prs"][1]["depends_on"])
        validate_roadmap(config)

    def test_assessment_roadmap_contract(self):
        path = SAMPLE.parents[1] / "docs" / "roadmap" / "assessment" / "ROADMAP.md"
        config = parse_roadmap(path.read_text(encoding="utf-8"))
        validate_roadmap(config)
        self.assertEqual("assessment-r1", config["revision"])
        self.assertEqual("main", config["base_branch"])
        self.assertEqual("auto", config["merge_mode"])
        self.assertEqual(["quality"], config["required_checks"])
        ids = ["ASSESS-01", "ASSESS-02", "ASSESS-02-B", "ASSESS-03",
               "ASSESS-04", "ASSESS-05", "ASSESS-05-B"]
        self.assertEqual(ids, [pr["id"] for pr in config["prs"]])
        for index, pr in enumerate(config["prs"]):
            self.assertEqual([] if index == 0 else [ids[index - 1]], pr["depends_on"])
            self.assertEqual([
                "uv sync --locked --group dev",
                "uv run --no-sync pre-commit run --all-files",
                "uv run --no-sync pytest",
                "git diff --check",
            ], pr["checks"])
            self.assertNotIn("docs/roadmap/assessment/ROADMAP.md", pr["allowed_paths"])
            self.assertNotIn("docs/ASSESSMENT_ARCHITECTURE.md", pr["allowed_paths"])
            self.assertNotIn("docs/**", pr["allowed_paths"])
            self.assertNotIn("fixtures", pr)

    def test_unknown_metadata_is_rejected(self):
        with self.assertRaisesRegex(RoadmapFormatError, "unknown or duplicate metadata"):
            parse_roadmap(SAMPLE.read_text().replace("version: 2", "version: 2\nfoo: bar"))

    def test_missing_critical_field_is_rejected(self):
        with self.assertRaisesRegex(RoadmapFormatError, "unknown or duplicate PR field"):
            parse_roadmap(SAMPLE.read_text().replace("### Allowed Paths", "### Not Allowed", 1))

    def test_unsupported_version_is_rejected(self):
        with self.assertRaisesRegex(RoadmapFormatError, "supported version"):
            parse_roadmap(SAMPLE.read_text().replace("version: 2", "version: 3"))

    def test_legacy_v1_and_mixed_capitalization_refused(self):
        legacy = Path(__file__).resolve().parents[1] / "examples" / "roadmap.v1.md"
        with self.assertRaisesRegex(RoadmapFormatError, "ROADMAP_LEGACY_V1"):
            parse_roadmap(legacy.read_text(encoding="utf-8"))
        with self.assertRaisesRegex(RoadmapFormatError, "unexpected metadata line"):
            parse_roadmap(SAMPLE.read_text().replace("base-branch:", "Base-Branch:", 1))

    def test_invalid_ordered_dependency_stops(self):
        text = SAMPLE.read_text().replace("- none", "- PR-002", 1)
        with self.assertRaisesRegex(RoadmapFormatError, "line [0-9]+:.*dependencies must refer to earlier"):
            validate_roadmap(parse_roadmap(text))

    def test_missing_pr_heading_is_rejected(self):
        with self.assertRaisesRegex(RoadmapFormatError, "no PR headings"):
            parse_roadmap("# Roadmap\nversion: 2\n")

    def test_duplicate_required_checks_rejected(self):
        text = SAMPLE.read_text().replace("- REPLACE_WITH_REAL_GITHUB_CHECK_NAME", "- tests\n- tests", 1)
        with self.assertRaisesRegex(RoadmapFormatError, "duplicates"):
            parse_roadmap(text)

    def test_checks_must_be_one_bullet_per_command(self):
        text = SAMPLE.read_text().replace("- REPLACE_WITH_REAL_TEST_COMMAND", "```bash\npytest\n```", 1)
        with self.assertRaisesRegex(RoadmapFormatError, "requires '- item'"):
            parse_roadmap(text)

    def test_identifier_grammar_and_branch_safety(self):
        from codegrinder.pr_identifiers import validate_pr_identifier

        raw = SAMPLE.read_text(encoding="utf-8")
        for pid in ("A", "1", "BM-10", "PERF-07-F", "PR24P", "D01", "v0.2-D01",
                    "A_b.c-9", "X" * 64):
            with self.subTest(pid=pid):
                cfg = parse_roadmap(raw.replace("PR-001", pid))
                self.assertEqual(pid, cfg["prs"][0]["id"])
                self.assertEqual([pid], cfg["prs"][1]["depends_on"])
                self.assertEqual(pid, validate_pr_identifier(pid))
                validate_roadmap(cfg)
        for pid in ("", "A" * 65, "PR 001", "**PR-001**", ".hidden", "-bad", "_bad", "A/B",
                    "A..B", "A.", "A.lock", "A.LOCK", "PR-001-force-00000001",
                    "PR-001-FORCE-100000000", "NUL", "con.txt", "COM1", "é", "A@{B"):
            with self.subTest(pid=pid), self.assertRaisesRegex(RoadmapFormatError, "line [0-9]+: invalid PR"):
                parse_roadmap(raw.replace("PR-001", pid))
            with self.subTest(pid=pid), self.assertRaises(ValueError):
                validate_pr_identifier(pid)

    def test_duplicate_and_case_colliding_identifiers_are_rejected_at_both_boundaries(self):
        raw = SAMPLE.read_text(encoding="utf-8")
        for duplicate in ("PR-001", "pr-001"):
            with self.subTest(duplicate=duplicate):
                with self.assertRaisesRegex(RoadmapFormatError, "line [0-9]+: duplicate or case-colliding PR id"):
                    parse_roadmap(raw.replace("## PR-002:", f"## {duplicate}:"))
                config = parse_roadmap(raw)
                config["prs"][1]["id"] = duplicate
                with self.assertRaisesRegex(StopWorkflow, "duplicate or case-colliding PR id"):
                    validate_roadmap(config)

    def test_exact_dependencies_and_malformed_headings_fail_closed(self):
        raw = SAMPLE.read_text(encoding="utf-8")
        for header in ("## PR-001 — title", "## PR-001:title", "## **PR-001**: title", "## PR-001: ",
                       "##PR-001: title", "### PR-001: title"):
            with self.subTest(header=header), self.assertRaisesRegex(RoadmapFormatError, "line [0-9]+:"):
                parse_roadmap(raw.replace("## PR-001: Replace with the first real deliverable", header))
        with self.assertRaisesRegex(RoadmapFormatError, "line [0-9]+:.*earlier roadmap PRs exactly"):
            parse_roadmap(raw.replace("- PR-001", "- pr-001"))

    def test_context_aware_atx_headings_and_literal_goal_content(self):
        raw = SAMPLE.read_text(encoding="utf-8")
        goal = (
            "Implement the first complete, narrowly scoped deliverable.\n"
            "\x60\x60\x60markdown\n## FAKE: not a PR\n### Status\nblocked\n"
            "    literal indentation\n\n\x60\x60\x60\n"
            "~~~~\n## ANOTHER-FAKE: literal\n~~~\n### Status\n~~~~\n"
            "> ## QUOTED: not a PR\n    ## INDENTED: not a PR"
        )
        text = raw.replace("Implement the first complete, narrowly scoped deliverable.", goal)
        text = text.replace("## PR-002:", "<!--\n## COMMENTED: not a PR\n### Status\nDONE\n-->\n##\tPR-002:")
        text = text.replace("### Status\npending", "###\tStatus\npending")
        cfg = parse_roadmap(text)
        self.assertEqual(["PR-001", "PR-002"], [pr["id"] for pr in cfg["prs"]])
        self.assertEqual("PENDING", cfg["prs"][0]["status"])
        self.assertIn("## FAKE: not a PR\n### Status\nblocked", cfg["prs"][0]["goal"])
        self.assertIn("    literal indentation\n\n", cfg["prs"][0]["goal"])
        self.assertNotIn("status", cfg["prs"][1])
        validate_roadmap(cfg)

    def test_unclosed_or_unsupported_structure_has_source_line(self):
        raw = SAMPLE.read_text(encoding="utf-8")
        for extra in ("\n\x60\x60\x60markdown\n## PHANTOM: not a PR\n", "\n<!--\n## PHANTOM: not a PR\n",
                      "\n<div>\n", "\nText <!--\n", "\n# Another title\n",
                      "\nStatus: blocked\n", "\n**Status:** blocked\n", "\n  ## AMBIGUOUS: heading\n",
                      "\n- \x60\x60\x60\n  ## NESTED: heading\n"):
            with self.subTest(extra=extra), self.assertRaisesRegex(RoadmapFormatError, "line [0-9]+:"):
                parse_roadmap(raw.replace("### Dependencies", extra + "### Dependencies", 1))

    def test_list_values_are_not_interpreted_as_status_or_html_structure(self):
        raw = SAMPLE.read_text(encoding="utf-8")
        raw = raw.replace("- REPLACE_WITH_REAL_TEST_COMMAND", "- echo '<!-- marker -->'", 1)
        raw = raw.replace("- The first deliverable has independently verifiable acceptance evidence.",
                          "- Status: exposed to the caller.")
        config = parse_roadmap(raw)
        self.assertEqual(["echo '<!-- marker -->'"], config["prs"][0]["checks"])
        self.assertEqual(["Status: exposed to the caller."], config["prs"][0]["acceptance"])
        self.assertEqual("PENDING", config["prs"][0]["status"])

    def test_definition_digest_excludes_status_merge_policy_and_normalized_formatting(self):
        raw = SAMPLE.read_text(encoding="utf-8")
        baseline = roadmap_definition_sha256(parse_roadmap(raw))
        for text in (raw.replace("pending", "blocked", 1),
                     raw.replace("merge-mode: manual", "merge-mode: auto"),
                     raw.replace("### Status\npending\n\n", "", 1),
                     raw.replace("### Status\npending", "###\tStatus\n- COMPLETED"),
                     "\ufeff" + raw.replace("\n", "\r\n"),
                     raw.replace("## PR-002:", "<!-- ignored -->\n\n## PR-002:")):
            with self.subTest(text=text[:80]):
                self.assertEqual(baseline, roadmap_definition_sha256(parse_roadmap(text)))
        for text in (raw.replace("PR-001", "PR-003"), raw.replace("first real deliverable", "new deliverable"),
                     raw.replace("- PR-001", "- none"),
                     raw.replace("src/**", "other/**", 1),
                     raw.replace("independently verifiable", "different"),
                     raw.replace("REPLACE_WITH_REAL_TEST_COMMAND", "pytest", 1),
                     raw.replace("command-timeout-seconds: 3600", "command-timeout-seconds: 7200")):
            with self.subTest(text=text[:80]):
                self.assertNotEqual(baseline, roadmap_definition_sha256(parse_roadmap(text)))


    def test_host_only_check_marker_and_definition_pin(self):
        from codegrinder.roadmap import check_command, is_host_only_check

        raw = SAMPLE.read_text()
        old = parse_roadmap(raw)
        new = parse_roadmap(raw.replace("- REPLACE_WITH_REAL_TEST_COMMAND",
                                        "- host-only: bash scripts/qualify.sh", 1))
        validate_roadmap(new)
        item = new["prs"][0]["checks"][0]
        self.assertTrue(is_host_only_check(item))
        self.assertEqual("bash scripts/qualify.sh", check_command(item))
        self.assertNotEqual(roadmap_definition_sha256(old), roadmap_definition_sha256(new))
        for invalid in ("host-only:", "host-only:missing-space", "host-only: host-only: true",
                        "true\n- host-only: true"):
            with self.subTest(invalid=invalid), self.assertRaises(RoadmapFormatError):
                parse_roadmap(raw.replace("- REPLACE_WITH_REAL_TEST_COMMAND", "- " + invalid, 1))


class TestCodingHostChecks(unittest.TestCase):
    command = "python3 qa/storage.py --mode offline"
    checks = f"true\n- host-only: bash qa/native.sh\n- host-only: {command}"
    base = SAMPLE.read_text().replace("REPLACE_WITH_REAL_TEST_COMMAND", checks, 1)
    selected = base.replace(checks, checks + f"\n\n### Coding Host Checks\n- {command}", 1)

    def test_optional_selection_is_pinned_separately_from_verify_commands(self):
        from codegrinder.host_check_proposal import eligible

        old, new = parse_roadmap(self.base), parse_roadmap(self.selected)
        self.assertNotIn("coding_host_checks", old["prs"][0])
        self.assertEqual((), eligible(old["prs"][0]))
        validate_roadmap(new)
        self.assertEqual([self.command], new["prs"][0]["coding_host_checks"])
        self.assertEqual(old["prs"][0]["checks"], new["prs"][0]["checks"])
        self.assertEqual(((2, self.command, "qa"),), eligible(new["prs"][0]))
        self.assertNotEqual(roadmap_definition_sha256(old), roadmap_definition_sha256(new))
        del new["prs"][0]["coding_host_checks"]
        self.assertEqual(old, new)

    def test_exact_references_only(self):
        for item in ("", "- none", "- true", "- bash unknown.sh", "- host-only: " + self.command,
                     "- " + self.command + " extra", f"- {self.command}\n- {self.command}",
                     f"- {self.command}\n### Fixtures\n- db", f"- {self.command}\n### Coding Host Checks\n- {self.command}"):
            text = self.base.replace(self.checks, self.checks + "\n\n### Coding Host Checks\n" + item, 1)
            with self.subTest(item=item), self.assertRaises(RoadmapFormatError):
                parse_roadmap(text)
        for cmd in ("bash ../outside.sh", "sh /tmp/tool.sh", "bash run.sh && true", "python3 -c pass",
                    "bash run.sh $VARIABLE", "sh qa/run.sh > out", "echo example"):
            with self.subTest(cmd=cmd), self.assertRaisesRegex(RoadmapFormatError, "Coding Host Checks"):
                parse_roadmap(self.selected.replace(self.command, cmd))

    def test_programmatic_validation_and_limit(self):
        config = parse_roadmap(self.selected)
        pr = config["prs"][0]
        scripts = [f"bash qa/test{i}.sh" for i in range(9)]
        pr["checks"] += ["host-only: " + cmd for cmd in scripts]
        for malformed in (None, [], self.command, [{}], ["true"], [self.command] * 2, scripts):
            pr["coding_host_checks"] = malformed
            with self.subTest(value=malformed), self.assertRaisesRegex(StopWorkflow, "Coding Host Checks"):
                validate_roadmap(config)
        pr["coding_host_checks"] = scripts[:8]
        validate_roadmap(config)

    def test_additive_amendment_cannot_change_existing_permissions(self):
        from codegrinder.roadmap_amendment import _additive_checks, RoadmapAmendmentError

        old = parse_roadmap(self.selected)["prs"][0]
        new = dict(old, checks=old["checks"] + ["host-only: bash qa/new.sh"])
        for changed in ([], [self.command, "bash qa/native.sh"]):
            with self.subTest(changed=changed), self.assertRaisesRegex(RoadmapAmendmentError, "CODING_HOST_CHECKS"):
                _additive_checks(old, dict(new, coding_host_checks=changed), error="TEST")
        self.assertNotIn("added_coding_host_checks", _additive_checks(old, new, error="TEST"))
        new["coding_host_checks"] = [self.command, "bash qa/new.sh"]
        self.assertEqual(["bash qa/new.sh"], _additive_checks(old, new, error="TEST")["added_coding_host_checks"])


if __name__ == "__main__":
    unittest.main()
