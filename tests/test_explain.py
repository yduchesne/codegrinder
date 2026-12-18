"""Read-only explain diagnostics, including persisted state path and PR checkpoints."""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from codegrinder import cli

SAMPLE = Path(__file__).resolve().parents[1] / "examples" / "roadmap.v2.md"


class TestExplain(unittest.TestCase):
    def setUp(self):
        scope = tempfile.TemporaryDirectory()
        self.addCleanup(scope.cleanup)
        self.root = Path(scope.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        (self.repo / ".git").mkdir()
        self.roadmap = self.repo / "roadmap.md"
        self.roadmap.write_text(SAMPLE.read_text(encoding="utf-8"), encoding="utf-8")
        self.guide = self.repo / "guide.md"
        self.guide.write_text("Detailed authoring guide version 1", encoding="utf-8")
        self.conf = self.repo / "grind.toml"
        self.conf.write_text(
            '[plan.roadmap]\npath = "roadmap.md"\n'
            '[plan.guide]\npath = "guide.md"\n'
            '[steps.plan]\nmodel = "custom-plan-model"\nreasoning_effort = "medium"\n'
            '[steps.code]\nprovider = "another-provider"\nmodel = "model-123"\nreasoning_effort = "high"\n'
            '[logging]\nstdout = false\nfiles = true\n',
            encoding="utf-8",
        )
        self.state = self.root / "state"
        self.previous_cwd = Path.cwd()
        os.chdir(self.repo)
        self.addCleanup(os.chdir, self.previous_cwd)

    def saved(self, entries: dict, *, changes: dict | None = None):
        def digest(p: Path) -> str:
            return hashlib.sha256(p.read_bytes()).hexdigest()
        payload = {
            "roadmap_sha256": digest(self.roadmap),
            "guide_sha256": digest(self.guide),
            "configuration_sha256": digest(self.conf),
            "prs": entries,
        }
        if changes:
            payload.update(changes)
        self.state.mkdir(exist_ok=True)
        (self.state / "state.json").write_text(json.dumps(payload), encoding="utf-8")

    def run_explain(self, *args, has_repo=True):
        output = io.StringIO()
        with patch.object(cli, "_repo_root", return_value=self.repo if has_repo else None), \
             patch.object(cli, "state_directory", return_value=self.state), \
             patch.object(cli, "DefaultOrchestrator") as orchestrator, \
             patch.object(cli, "single_runner") as lock, \
             contextlib.redirect_stdout(output):
            self.assertEqual(0, cli.main(["explain", *args]))
        orchestrator.assert_not_called()
        lock.assert_not_called()
        return output.getvalue()

    def test_recovery_action_is_prominent_without_details(self):
        result = {"stage": "REVIEW", "step": "review", "attempt_id": "PR-001-00000004",
                  "execution_status": "SUCCEEDED", "functional_outcome": "BLOCKED", "verdict": "STOP"}
        self.saved({"PR-001": {"stage": "STOPPED", "stopped_reason": "REVIEW_STOP: private details",
                               "execution": {"stage": "REVIEW", "status": "SUCCEEDED", "step_result": result},
                               "last_step_result": result}})
        before = (self.state / "state.json").read_bytes()
        for args in ((), ("-c", "state"), ("-c", "roadmap"), ("-a", "-d")):
            with self.subTest(args=args):
                output = self.run_explain(*args)
                self.assertEqual(1, output.count("Recommended command: grind resume --pr PR-001 --ci"))
                self.assertLess(output.index("Recovery: REVIEW_STOP"), output.index("Last PR:"))
                self.assertIn("PR: PR-001 | Stage: STOPPED", output)
                self.assertNotIn("private details", output)
        self.assertEqual(before, (self.state / "state.json").read_bytes())

    def test_state_details_show_last_review_even_after_ci_and_replan(self):
        from codegrinder.prompt_artifacts import fingerprint
        pid, aid = "PR-001", "PR-001-00000004"
        result = {"stage": "REVIEW", "step": "review", "attempt_id": aid,
                  "execution_status": "SUCCEEDED", "functional_outcome": "NEGATIVE", "verdict": "CHANGES_REQUIRED"}
        self.saved({pid: {"stage": "REPLAN", "step_results": [result],
                          "execution": {"stage": "WAIT_CI", "status": "SUCCEEDED"}}})
        response = self.state / "artifacts" / pid / "review-attempts" / aid / "response.json"
        response.parent.mkdir(parents=True)
        response.write_text(json.dumps({"verdict": "CHANGES_REQUIRED", "summary": "Repair test contract",
                                        "plan_markdown": "PRIVATE PLAN BODY"}))
        journal = self.state / "attempts" / pid / (aid + ".json")
        journal.parent.mkdir(parents=True)
        journal.write_text(json.dumps({"id": aid, "pr_id": pid, "stage": "REVIEW", "step_result": result,
                                       "structured_response": {"phase": "review-0",
                                                               "pin": fingerprint(response.read_bytes())}}))
        before = response.read_bytes()
        output = self.run_explain("-c", "state", "-d")
        self.assertIn("Last review verdict: CHANGES_REQUIRED", output)
        self.assertIn("Last review summary: Repair test contract", output)
        self.assertIn("Last review response: " + str(response), output)
        self.assertNotIn("PRIVATE PLAN BODY", output)
        self.assertNotIn("Repair test contract", self.run_explain())
        self.assertEqual(before, response.read_bytes())

    def test_explain_budget_increase_guidance_before_and_after_edit(self):
        from codegrinder.config import load_config
        from codegrinder.config_identity import definition_sha256
        old = load_config(self.conf, cwd=self.repo)
        pid, aid = "PR-001", "PR-001-00000004"
        reason = "MAX_ATTEMPTS_REACHED: PR=PR-001 step=plan used=3 limit=3"
        counts = {"plan": 3, "code": 1, "review": 1, "blocker": 0}
        result = {"stage": "REVIEW", "step": "review", "attempt_id": aid,
                  "execution_status": "SUCCEEDED", "functional_outcome": "NEGATIVE", "verdict": "CHANGES_REQUIRED"}
        self.saved({pid: {"stage": "BLOCKED", "blocked_reason": reason, "stopped_reason": reason,
                          "blocked_attempt_limits": old.attempt_limits, "blocked_attempt_counts": counts,
                          "step_attempt_counts": counts, "attempt_counter": 4,
                          "history": [{"from": "REVIEW", "to": "BLOCKED", "reason": reason}],
                          "execution": {"id": aid, "pr_id": pid, "stage": "REVIEW", "stage_after": "REVIEW",
                                        "status": "SUCCEEDED", "finished_at": "now", "step_result": result},
                          "last_step_result": result}},
                   changes={"attempt_limits": old.attempt_limits,
                            "configuration_definition_sha256": old.definition_sha256})
        before = (self.state / "state.json").read_bytes()
        output = self.run_explain("--merge-mode", "auto")
        self.assertIn("steps.plan.max_attempts = 4 (or higher)", output)
        self.assertIn("Recommended command: grind run --pr PR-001 --merge-mode auto", output)
        self.conf.write_text(self.conf.read_text().replace(
            '[steps.plan]\n', '[steps.plan]\nmax_attempts = 4\n'))
        new = load_config(self.conf, cwd=self.repo)
        self.assertNotEqual(old.definition_sha256, definition_sha256(new.definition_data))
        output = self.run_explain("--merge-mode", "auto")
        self.assertIn("Recovery: ATTEMPT_BUDGET_RESUME_READY", output)
        self.assertIn("compatible max_attempts increase", output)
        self.assertIn("Recommended command: grind run --pr PR-001 --merge-mode auto", output)
        self.assertEqual(before, (self.state / "state.json").read_bytes())

    def test_explain_recovery_command_retains_supplied_options(self):
        self.saved({"PR-001": {"stage": "WAIT_MERGE"}})
        output = self.run_explain("--merge-mode", "auto", "-r", str(self.roadmap))
        self.assertIn(f"Recommended command: grind run --roadmap {self.roadmap} --merge-mode auto", output)

    def test_changed_toml_is_informational_not_a_recovery_blocker(self):
        self.saved({"PR-001": {"stage": "WAIT_MERGE"}})
        before = (self.state / "state.json").read_bytes()
        self.conf.write_text(self.conf.read_text().replace('reasoning_effort = "high"', 'reasoning_effort = "medium"'))
        output = self.run_explain()
        self.assertIn("Configuration fingerprint: CHANGED", output)
        self.assertIn("Input consistency: MATCH", output)
        self.assertIn("Recommended command: grind run", output)
        self.assertNotIn("Recovery: INPUTS_CHANGED", output)
        self.assertEqual(before, (self.state / "state.json").read_bytes())

    def test_explain_changed_valid_guide_is_not_a_recovery_blocker(self):
        self.saved({"PR-001": {"stage": "WAIT_MERGE"}})
        before = (self.state / "state.json").read_bytes()
        self.guide.write_text("Updated authoring guide")
        output = self.run_explain()
        self.assertIn("Authoring guide fingerprint: CHANGED", output)
        self.assertIn("Input consistency: MATCH", output)
        self.assertIn("Recommended command: grind run", output)
        self.assertEqual(before, (self.state / "state.json").read_bytes())
        self.assertFalse((self.state / "guide-inputs").exists())

    def test_explain_changed_inputs_and_unknown_state_do_not_recommend_execution(self):
        self.saved({"PR-001": {"stage": "WAIT_MERGE"}}, changes={"guide_sha256": "different"})
        output = self.run_explain()
        self.assertIn("Recovery: INPUTS_CHANGED", output)
        self.assertNotIn("Recommended command:", output)
        self.saved({"PR-001": {"stage": "BLOCKED", "blocked_reason": "MAX_ATTEMPTS_REACHED: budget"}})
        output = self.run_explain()
        self.assertIn("Recovery: ATTEMPT_BUDGET_EXHAUSTED", output)
        self.assertNotIn("Recommended command:", output)

    def test_merge_mode_explain_uses_precedence_and_does_not_mutate_state(self):
        self.saved({"PR-001": {"stage": "WAIT_MERGE"}}, changes={
            "merge_policy": {"mode": "manual", "source": "roadmap"},
        })
        before = (self.state / "state.json").read_bytes()
        self.assertIn("Effective merge mode: manual (source: roadmap", self.run_explain())
        self.conf.write_text(self.conf.read_text() + '\n[workflow]\nmerge_mode = "auto"\n')
        self.assertIn("Effective merge mode: auto (source: TOML", self.run_explain("-c", "config"))
        self.assertIn("Effective merge mode: manual (source: command line",
                      self.run_explain("-c", "roadmap", "--merge-mode", "manual"))
        self.assertIn("Input consistency: MATCH", self.run_explain("-c", "roadmap"))
        self.assertIn("Last applied merge mode (saved): manual", self.run_explain("-c", "state", "-d"))
        self.assertEqual(before, (self.state / "state.json").read_bytes())

    def test_explain_identifies_legacy_preflight_stop_without_claiming_verified_recovery(self):
        self.saved({"PR-001": {
            "stage": "STOPPED",
            "stopped_reason": ("StopWorkflow: ADAPTER_PREFLIGHT_FAILED: phase=code adapter=pi "
                               "model=deepseek-flash reason=MODEL_PROBE_INVALID_OUTPUT; old hint"),
            "execution": {"id": "PR-001-00000002", "stage": "CODE", "status": "FAILED",
                          "reason_code": "ADAPTER_PREFLIGHT_FAILED", "launch_state": "NOT_STARTED"},
        }})
        before = (self.state / "state.json").read_bytes()
        output = self.run_explain("-c", "state", "-d")
        self.assertIn("Stopped reason: ADAPTER_PREFLIGHT_FAILED", output)
        self.assertIn("Preflight failure reason: MODEL_PROBE_INVALID_OUTPUT", output)
        self.assertIn("Can resume: PENDING (run must verify", output)
        self.assertIn("PREFLIGHT_RETRY_PENDING", self.run_explain("-c", "roadmap"))
        self.assertEqual(before, (self.state / "state.json").read_bytes())

    def test_explain_indicates_failed_verify_retry_candidate_and_exact_check(self):
        self.saved({"PR-001": {
            "stage": "STOPPED", "stopped_reason": "StepExecutionError: VERIFY_CHECK_UNCLASSIFIED",
            "execution": {"id": "PR-001-00000004", "stage": "VERIFY", "status": "FAILED",
                          "reason_code": "VERIFY_CHECK_UNCLASSIFIED", "launch_state": "NOT_STARTED",
                          "verify_failure": {"index": 4, "exit_code": 1, "reason": "VERIFY_CHECK_UNCLASSIFIED"}},
        }})
        before = (self.state / "state.json").read_bytes()
        output = self.run_explain("-c", "state", "-d")
        self.assertIn("Stopped reason: VERIFY_CHECK_UNCLASSIFIED", output)
        self.assertIn("Failed verification: CHECK-4 exit_code=1", output)
        self.assertIn("Can resume: PENDING (run must verify completed-check recovery evidence)", output)
        self.assertIn("VERIFY_RETRY_PENDING", self.run_explain("-c", "roadmap"))
        self.assertEqual(before, (self.state / "state.json").read_bytes())

    def test_explain_displays_prompt_search_roots_and_lookup_mode(self):
        from codegrinder.prompt_templates import PROMPT_ROOT
        output = self.run_explain("-c", "prompts")
        self.assertIn("Lookup mode: first", output)
        self.assertIn(f"1. Project/configured: {self.repo / '.codegrinder/prompts'}", output)
        self.assertIn(f"2. Workflow state: {self.state / 'prompts'}", output)
        self.assertIn(f"3. Package fallback: {PROMPT_ROOT}", output)
        self.conf.write_text(self.conf.read_text() + '\n[prompts]\ndirectory="elsewhere"\nlookup="cumulative"\n')
        output = self.run_explain("-c", "prompts")
        self.assertIn("Lookup mode: cumulative", output)
        self.assertIn(f"1. Project/configured: {self.repo / 'elsewhere'}", output)
        self.assertFalse(self.state.exists())

    def test_explain_lists_template_structure_and_order_without_rendering_bodies(self):
        project = self.repo / ".codegrinder/prompts"
        local = self.state / "prompts"
        package = self.root / "packaged"
        for root, name, data in (
            (project, "plan/general.prompt.txt", b"secret content"),
            (project, "plan/plan/b.prompt.txt", b"<#\n# prompt-order: -2\n#>\n{{UNKNOWN_VARIABLE}}"),
            (project, "plan/plan/a.prompt.txt", b"A"),
            (local, "plan/general.prompt.txt", b"state"),
            (package, "plan/general.prompt.txt", b"package"),
        ):
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        with (
            patch("codegrinder.prompt_templates.PROMPT_ROOT", package),
            patch("codegrinder.prompt_templates._VARIABLE",
                  side_effect=AssertionError("must not expand template variables")),
        ):
            output = self.run_explain("-c", "prompts", "-d")
            self.assertIn("Prompt file structure", output)
            self.assertIn("plan/plan/", output)
            self.assertIn("a.prompt.txt (1 bytes)", output)
            self.assertIn("plan/replan/ (missing)", output)
            plan = output.split("    plan/PLAN:\n", 1)[1].split("    plan/REPLAN:", 1)[0]
            self.assertIn(f"SELECTED: {project}", plan)
            self.assertIn(f"SHADOWED (earlier root matched): {local}", plan)
            self.assertIn(f"SHADOWED (earlier root matched): {package}", plan)
            self.assertNotIn(str(project / "plan/general.prompt.txt"), plan)
            self.assertLess(plan.index("a.prompt.txt"), plan.index("b.prompt.txt"))
            aggregation = plan.split("Aggregation order (ascending prompt-order):\n", 1)[1]
            self.assertIn(f"1. prompt-order=-2 {project / 'plan/plan/b.prompt.txt'}", aggregation)
            self.assertIn("sha256=" + hashlib.sha256((project / "plan/plan/b.prompt.txt").read_bytes()).hexdigest(), aggregation)
            self.assertIn(f"2. prompt-order=0 {project / 'plan/plan/a.prompt.txt'}", aggregation)
            self.assertNotIn("secret content", output)
            self.assertNotIn("UNKNOWN_VARIABLE", output)
            self.conf.write_text(self.conf.read_text() + '\n[prompts]\nlookup="cumulative"\n')
            output = self.run_explain("-c", "prompts", "-d")
            plan = output.split("    plan/PLAN:\n", 1)[1].split("    plan/REPLAN:", 1)[0]
            self.assertEqual(2, plan.count("SELECTED:"))
            self.assertIn(f"SHADOWED (duplicate filenames): {package}", plan)
            self.assertIn(f"SHADOWED: {package / 'plan/general.prompt.txt'} "
                          f"(winner: {local / 'plan/general.prompt.txt'})", plan)
            self.assertLess(plan.index(str(project)), plan.index(str(local)))
            self.assertLess(plan.index(str(local)), plan.index(str(package)))
            aggregation = plan.split("Aggregation order (ascending prompt-order):\n", 1)[1]
            self.assertIn(f"3. prompt-order=0 {local / 'plan/general.prompt.txt'}", aggregation)
            (project / "plan/plan/a.prompt.txt").write_bytes(b"\xff")
            output = self.run_explain("-c", "prompts", "-d")
            plan = output.split("    plan/PLAN:\n", 1)[1].split("    plan/REPLAN:\n", 1)[0]
            self.assertIn("PROMPT_UNREADABLE", plan)
            self.assertIn("RESULT: lookup would stop", plan)
        self.assertFalse((self.state / "state.json").exists())

    def test_explain_displays_prompt_metadata_without_reading_payload(self):
        self.saved({"PR-001": {
            "stage": "CODE", "execution": {
                "id": "PR-001-00000001", "stage": "CODE", "status": "RUNNING",
                "prompt_input": {
                    "sha256": "a" * 64, "size_bytes": 320000,
                    "path": "/not/read/attempt.prompt.md",
                    "manifest_path": "/not/read/attempt.manifest.json",
                },
            },
        }})
        output = self.run_explain("-c", "state", "-d")
        self.assertIn("Prompt size (bytes): 320000", output)
        self.assertIn("Prompt artifact: /not/read/attempt.prompt.md", output)
        self.assertIn("Prompt evidence: saved metadata, not reverified", output)

    def test_explain_displays_one_based_routing_without_running_an_agent(self):
        self.conf.write_text(
            self.conf.read_text(encoding="utf-8")
            + '\n[[steps.code.overrides]]\nfrom_attempt = 2\n'
              'adapter = "codex"\nmodel = "gpt-6-sol"\nreasoning_effort = "high"\n',
            encoding="utf-8",
        )
        output = self.run_explain("-c", "config", "-d")
        self.assertIn("from_attempt=2 (one-based): adapter=codex", output)
        self.assertIn("model=gpt-6-sol reasoning_effort=high", output)

    def test_explain_fixtures_category_help_and_lazy_collection(self):
        self.conf.write_text(
            self.conf.read_text(encoding="utf-8")
            + '\n[fixtures.probe]\nprovider = "external"\n'
              '[fixtures.probe.settings]\nenvironment = ["PROBE_URL"]\n'
              '[fixtures.probe.readiness]\ntype = "http"\nendpoint = "${env.PROBE_URL}"\n',
            encoding="utf-8",
        )
        output = self.run_explain("-c", "fixtures", "-d")
        self.assertIn("Fixture diagnostics (fixtures)", output)
        self.assertIn("Definitions: 1 validated declaration(s)", output)
        self.assertIn("probe | provider=external", output)
        self.assertIn("Live fixture observation: NOT_PERFORMED", output)
        self.assertFalse((self.state / "fixtures").exists())
        with patch("codegrinder.fixture_diagnostics.collect_fixture_view",
                   side_effect=AssertionError("must not collect fixture view")):
            self.assertIn("Workflow overview", self.run_explain())
            self.assertIn("Configuration diagnostics (config)", self.run_explain("-c", "config"))
        with self.assertRaises(SystemExit), contextlib.redirect_stdout(io.StringIO()) as help_output:
            cli.parser().parse_args(["explain", "--help"])
        self.assertIn("fixtures", help_output.getvalue())
        all_views = self.run_explain("--all", "-d")
        self.assertEqual(1, all_views.count("Fixture diagnostics (fixtures)"))
        self.assertLess(all_views.index("State diagnostics (state)"),
                        all_views.index("Fixture diagnostics (fixtures)"))

    def test_root_and_explain_help(self):
        for tokens in (["--help"], ["explain", "--help"], ["explain", "-h"]):
            with self.subTest(tokens=tokens), \
                 self.assertRaises(SystemExit) as raised, \
                 contextlib.redirect_stdout(io.StringIO()) as output:
                cli.parser().parse_args(tokens)
            self.assertEqual(0, raised.exception.code)
            self.assertIn("explain", output.getvalue())
            if tokens[0] == "explain":
                for option in ("--category", "--details", "--all", "Available categories:",
                               "config", "roadmap", "prompts", "state"):
                    self.assertIn(option, output.getvalue())

    def test_category_cli_composition_and_invalid_options(self):
        for args in (["-a", "-c", "state"], ["-c", "state", "-a"],
                     ["-c", "unknown"], ["help"], ["-c"]):
            with self.subTest(args=args), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exc:
                cli.parser().parse_args(["explain", *args])
            self.assertEqual(2, exc.exception.code)
        normal = self.run_explain()
        self.assertIn("Workflow overview", normal)
        self.assertNotIn("Prompt file structure", normal)
        self.assertNotIn("Aggregation order (ascending prompt-order)", normal)
        self.assertNotIn("State directory layout", normal)
        self.assertNotIn("PR status (roadmap", normal)
        self.assertNotIn("Configuration diagnostics (config)", normal)
        expanded = self.run_explain("-d")
        self.assertIn("Configuration SHA-256:", expanded)
        self.assertNotIn("State directory layout", expanded)
        self.assertNotIn("Prompt file structure", expanded)
        prompts = self.run_explain("--category", "prompts")
        self.assertIn("Prompt diagnostics (prompts)", prompts)
        self.assertIn("Aggregation order", prompts)
        self.assertIn("Layout:", prompts)
        self.assertNotIn("Prompt file structure", prompts)
        self.assertNotIn("State diagnostics (state)", prompts)
        self.assertNotIn("Workflow overview", prompts)
        self.assertNotIn("Configured steps", prompts)
        combined = self.run_explain("-c", "state", "--category", "prompts", "-c", "state")
        self.assertEqual(1, combined.count("State diagnostics (state)"))
        self.assertLess(combined.index("State diagnostics (state)"), combined.index("Prompt diagnostics (prompts)"))
        self.assertNotIn("Workflow overview", combined)
        all_views = self.run_explain("--all")
        headings = ("Workflow overview", "Configuration diagnostics (config)", "Roadmap diagnostics (roadmap)",
                    "Prompt diagnostics (prompts)", "State diagnostics (state)")
        self.assertEqual(sorted(all_views.index(heading) for heading in headings),
                         [all_views.index(heading) for heading in headings])
        self.assertNotIn("Prompt file structure", all_views)
        self.assertNotIn("PR status (roadmap", all_views)
        detailed = self.run_explain("--all", "--details")
        self.assertIn("Prompt file structure", detailed)
        self.assertIn("PR status (roadmap", detailed)
        self.assertIn("State directory layout", detailed)
        self.assertIn("Inventory scope:", detailed)

    def test_selective_collection_and_fault_isolation(self):
        from codegrinder import diagnostics
        with (
            patch.object(diagnostics, "_read_state", side_effect=AssertionError("must not read state")),
            patch.object(diagnostics, "_read_roadmap", side_effect=AssertionError("must not read roadmap")),
            patch.object(diagnostics, "describe_state_inventory", side_effect=AssertionError("must not inventory state")),
        ):
            self.assertIn("Prompt diagnostics (prompts)", self.run_explain("-c", "prompts", "-d"))
        with (
            patch.object(diagnostics, "inspect_prompt_selections", side_effect=AssertionError("must not inspect prompts")),
            patch.object(diagnostics, "resolve_authoring_guide", side_effect=AssertionError("must not resolve guide")),
            patch.object(diagnostics, "_read_roadmap", side_effect=AssertionError("must not read roadmap")),
        ):
            self.assertIn("State diagnostics (state)", self.run_explain("-c", "state", "-d"))
        self.roadmap.write_text("invalid roadmap")
        self.saved({"PR-001": {"stage": "STOPPED"}})
        self.guide.write_text("")
        self.assertIn("Last PR: PR-001", self.run_explain("-c", "state"))
        self.assertIn("Roadmap parsing: INVALID", self.run_explain("-c", "roadmap"))
        self.assertIn("Authoring guide: INVALID", self.run_explain("-c", "prompts"))
        report = self.run_explain("-a")
        self.assertIn("State diagnostics (state)", report)
        self.assertIn("Prompt diagnostics (prompts)", report)
        self.assertIn("Roadmap parsing: INVALID", report)

    def test_all_shares_local_snapshot_without_recollecting(self):
        from codegrinder import diagnostics
        with (
            patch.object(diagnostics, "_read_state", wraps=diagnostics._read_state) as state,
            patch.object(diagnostics, "_read_roadmap", wraps=diagnostics._read_roadmap) as roadmap,
            patch.object(diagnostics, "resolve_authoring_guide", wraps=diagnostics.resolve_authoring_guide) as guide,
            patch.object(diagnostics, "inspect_prompt_selections", wraps=diagnostics.inspect_prompt_selections) as prompts,
        ):
            self.run_explain("-a", "-d")
        for collector in (state, roadmap, guide, prompts):
            collector.assert_called_once()

    def test_overview_reports_prompt_errors_without_full_inventory(self):
        path = self.repo / ".codegrinder/prompts/plan/general.prompt.txt"
        path.parent.mkdir(parents=True)
        path.write_text("<#\n# prompt-order: invalid\n#>\nprivate body")
        result = self.run_explain()
        self.assertIn("Prompt resolution: BLOCKED", result)
        self.assertIn("PROMPT_HEADER_INVALID_ORDER", result)
        self.assertNotIn("private body", result)
        self.assertNotIn("Prompt file structure", result)
        self.assertIn("State diagnostics (state)", self.run_explain("-c", "state"))

    def test_explain_config_and_missing_state_file_location(self):
        with patch.object(cli.os, "umask") as umask:
            data = self.run_explain()
        umask.assert_not_called()
        self.assertIn("model=custom-plan-model reasoning_effort=medium", data)
        self.assertIn("provider=another-provider model=model-123 reasoning_effort=high", data)
        self.assertIn("review: adapter=codex", data)
        self.assertIn(f"Roadmap: {self.roadmap}", data)
        self.assertIn(f"Authoring guide: {self.guide}", data)
        self.assertIn(f"State directory: {self.state}", data)
        self.assertIn(f"State file: {self.state / 'state.json'}", data)
        self.assertIn("State file status: NOT_STARTED", data)
        self.assertIn("Next PR: PR-001 (offline candidate", data)
        self.assertFalse(self.state.exists(), "explain must not create a state directory")

    def test_saved_checkpoint_and_disposition_on_interrupted_review(self):
        self.saved({
            "PR-001": {"stage": "DONE", "merged_at": "2026-11-17T12:00:00Z",
                       "merge_commit": "confirmed-historical-sha"},
            "PR-002": {"stage": "REVIEW", "fixups": 1, "history": [
                {"at": "2026-11-17T12:01:00+00:00", "from": "PUBLISH",
                 "to": "REVIEW", "reason": "published"},
            ]},
        })
        before = (self.state / "state.json").read_bytes()
        data = self.run_explain()
        self.assertIn("Last PR: PR-002", data)
        self.assertIn("Last step: REVIEW", data)
        self.assertIn("Last stage: REVIEW", data)
        self.assertIn("Last disposition: INCOMPLETE", data)
        self.assertIn("Next PR: PR-002 (LEGACY_CHECKPOINT_UNSAFE", data)
        self.assertIn(f"State file: {self.state / 'state.json'}", data)
        self.assertIn("State file status: PRESENT", data)
        self.assertEqual(before, (self.state / "state.json").read_bytes())

    def test_stop_and_failed_step(self):
        self.saved({"PR-001": {"stage": "STOPPED", "stopped_reason": "ERROR_CODE",
                  "history": [{"at": "2026-11-17T00:01:00+00:00",
                               "from": "REPLAN", "to": "STOPPED"}]}})
        data = self.run_explain()
        self.assertIn("Last PR: PR-001", data)
        self.assertIn("Last step: REPLAN", data)
        self.assertIn("Last stage: STOPPED", data)
        self.assertIn("Last disposition: FAILED / STOPPED", data)
        self.assertIn("Next PR: PR-001 (STOPPED;", data)

    def test_unconfigured_roadmap_and_automatic_guide(self):
        conf = self.repo / "other.toml"
        conf.write_text('[steps.plan]\nmodel="custom-plan-model"\n')
        output = io.StringIO()
        with patch.object(cli, "_repo_root", return_value=self.repo), \
             patch.object(cli, "DefaultOrchestrator") as worker, \
             contextlib.redirect_stdout(output):
            self.assertEqual(0, cli.main(["--conf", str(conf), "explain"]))
        worker.assert_not_called()
        data = output.getvalue()
        self.assertIn("Roadmap: N/A", data)
        from codegrinder.authoring_guides import GUIDE_FILENAME
        from codegrinder.prompt_templates import PROMPT_ROOT
        self.assertIn(f"Authoring guide: {PROMPT_ROOT / GUIDE_FILENAME} (present)", data)
        self.assertIn("State file: N/A", data)
        self.assertIn("Next PR: N/A (roadmap not configured)", data)

    def test_relocated_config_and_cli_override_paths(self):
        config = self.root / "custom.toml"
        config.write_text('[plan.roadmap]\npath="missing-roadmap.md"\n[plan.guide]\npath="missing-guide.md"\n')
        out = io.StringIO()
        with patch.object(cli, "_repo_root", return_value=self.repo), \
             patch.object(cli, "state_directory", return_value=self.state), \
             contextlib.redirect_stdout(out):
            self.assertEqual(0, cli.main([
                "explain", "--conf", str(config), "-r", str(self.roadmap),
                "-g", str(self.guide),
            ]))
        data = out.getvalue()
        self.assertIn(f"Roadmap: {self.roadmap} (present)", data)
        self.assertIn(f"Authoring guide: {self.guide} (present)", data)

    def test_conflicts_and_unverified_done_are_not_claimed_completed(self):
        self.saved({"PR-001": {"stage": "DONE"}})
        data = self.run_explain()
        self.assertIn("Last disposition: UNVERIFIED", data)
        self.assertIn("Next PR: N/A (saved completion for PR-001 lacks merge evidence)", data)
        self.saved({"PR-001": {"stage": "DONE", "merged_at": "now",
                                "merge_commit": "sha"}},
                   changes={"roadmap_sha256": "stale"})
        self.assertIn("Input consistency: CHANGED (roadmap)", self.run_explain())
        self.assertIn("Next PR: N/A (state reconciliation required)", self.run_explain())

    def test_explain_includes_execution_recovery_checkpoint(self):
        self.saved({
            "PR-001": {
                "stage": "CODE",
                "execution": {
                    "id": "PR-001-00000004", "pr_id": "PR-001", "stage": "CODE",
                    "status": "RUNNING", "started_at": "2026-11-17T00:00:00Z",
                    "baseline": {"head": "abc", "dirty": True, "fingerprint": "hash"},
                    "launch_state": "LAUNCHED", "process": None,
                    "recovery": {"decision": "MANUAL_REQUIRED",
                                 "reason": "RECOVERY_CODING_PROCESS_UNKNOWN"},
                },
            },
        })
        diagnostic = self.run_explain("-a", "-d")
        self.assertIn("Attempt: PR-001-00000004", diagnostic)
        self.assertIn("Attempt step: CODE", diagnostic)
        self.assertIn("Execution status: RUNNING", diagnostic)
        self.assertIn("Recovery disposition: MANUAL_REQUIRED", diagnostic)
        self.assertIn("Can resume: NO", diagnostic)
        self.assertIn("Next PR: PR-001 (RECOVERY_BLOCKED", diagnostic)

    def test_explain_displays_two_dimensional_step_result_without_executing_agents(self):
        self.saved({
            "PR-001": {
                "stage": "STOPPED",
                "history": [{"at": "2026-11-17T12:00:00Z",
                             "from": "REVIEW", "to": "STOPPED"}],
                "last_step_result": {
                    "stage": "REVIEW", "step": "review",
                    "attempt_id": "PR-001-00000004", "execution_status": "SUCCEEDED",
                    "functional_outcome": "BLOCKED", "verdict": "STOP",
                    "failure_category": None, "error_code": None,
                },
            },
        })
        prior = (self.state / "state.json").read_bytes()
        output = self.run_explain("-a", "-d")
        self.assertIn("Last recorded step: REVIEW (attempt PR-001-00000004)", output)
        self.assertIn("Step execution status: SUCCEEDED", output)
        self.assertIn("Functional outcome: BLOCKED", output)
        self.assertIn("Last disposition: BLOCKED / STOPPED (valid step verdict)", output)
        self.assertIn("Step verdict: STOP", output)
        self.assertIn("Failure category: N/A", output)
        self.assertEqual(prior, (self.state / "state.json").read_bytes())

    def test_explain_shows_saved_force_pr_selection_without_claiming_safety(self):
        self.saved({
            "PR-001": {"stage": "STOPPED", "superseded_by": {"pr_id": "PR-002"}},
            "PR-002": {"stage": "PLAN"},
        }, changes={
            "override_counter": 1,
            "override_events": [{
                "pr_id": "PR-002", "generation": 1,
                "branch": "prflow/PR-002-force-00000001",
                "worktree_name": "PR-002-force-00000001",
                "at": "2026-11-18T00:00:00Z",
                "prior_target_sha256": None, "superseded_prs": ["PR-001"],
            }],
        })
        before = (self.state / "state.json").read_bytes()
        output = self.run_explain("-c", "state", "-d")
        self.assertIn("Last PR selection override: PR-002", output)
        self.assertIn("Forced branch: prflow/PR-002-force-00000001", output)
        self.assertIn("Superseded PRs: PR-001", output)
        self.assertIn("Force safety: NOT_EVALUATED", output)
        self.assertEqual(before, (self.state / "state.json").read_bytes())

    def test_explain_shows_attempt_budgets_and_terminal_blocked_state(self):
        self.saved({"PR-001": {
            "stage": "BLOCKED",
            "blocked_reason": "MAX_ATTEMPTS_REACHED: PR=PR-001 step=plan used=3 limit=3",
            "step_attempt_counts": {"plan": 3, "code": 3, "review": 3},
            "history": [{"at": "2026-11-17T12:00:00Z",
                         "from": "REVIEW", "to": "BLOCKED"}],
        }})
        output = self.run_explain("-a", "-d")
        self.assertIn("plan: adapter=codex", output)
        self.assertIn("max_attempts=3", output)
        self.assertIn("Last stage: BLOCKED", output)
        self.assertIn("Last disposition: BLOCKED / ATTEMPT_BUDGET_EXHAUSTED", output)
        self.assertIn("Step attempts plan: 3/3", output)
        self.assertIn("Blocked reason: MAX_ATTEMPTS_REACHED", output)
        self.assertIn("Next PR: PR-001 (BLOCKED; attempt budget exhausted)", output)

    def test_invalid_saved_step_result_stops_offline_selection(self):
        self.saved({"PR-001": {
            "stage": "REVIEW",
            "last_step_result": {"stage": "REVIEW", "step": "review",
                                 "attempt_id": "PR-001-00000003",
                                 "execution_status": "SUCCEEDED",
                                 "functional_outcome": "NEGATIVE", "verdict": None},
        }})
        output = self.run_explain()
        self.assertIn("Last recorded step result: INVALID", output)
        self.assertIn("Next PR: N/A (invalid saved step result)", output)

    def test_legacy_in_progress_checkpoint_requires_manual_recovery(self):
        self.saved({"PR-001": {"stage": "CODE"}})
        diagnostic = self.run_explain("-a", "-d")
        self.assertIn("Execution status: UNKNOWN (legacy checkpoint)", diagnostic)
        self.assertIn("Next PR: PR-001 (LEGACY_CHECKPOINT_UNSAFE", diagnostic)

    def test_last_attempt_timestamp_is_used_when_no_transition_history_exists(self):
        self.saved({
            "PR-001": {
                "stage": "DONE",
                "merge_commit": "sha1",
                "merged_at": "2026-11-16T18:00:00Z",
                "history": [{
                    "at": "2026-11-16T18:00:00+00:00",
                    "from": "WAIT_MERGE", "to": "DONE",
                }],
            },
            "PR-002": {
                "stage": "PLAN",
                "history": [],
                "execution": {
                    "id": "PR-002-00000001", "stage": "PLAN",
                    "status": "RUNNING",
                    "started_at": "2026-11-17T00:00:00+00:00",
                    "pr_id": "PR-002",
                },
            },
        })
        report = self.run_explain("-a", "-d")
        self.assertIn("Last PR: PR-002", report)
        self.assertIn("Attempt: PR-002-00000001", report)
        self.assertIn("Recovery disposition: N/A", report)
        self.assertIn("Next PR: PR-002 (RECOVERY_PENDING", report)

    def test_invalid_state_is_reported_not_overwritten(self):
        self.state.mkdir(exist_ok=True)
        path = self.state / "state.json"
        path.write_text("{bad-json")
        before = path.read_bytes()
        output = self.run_explain()
        self.assertIn("State file status: INVALID", output)
        self.assertIn("Next PR: N/A (invalid saved state)", output)
        self.assertEqual(before, path.read_bytes())

    def test_unknown_pr_and_invalid_roadmap_are_safe(self):
        self.saved({"OTHER": {"stage": "REVIEW"}})
        self.assertIn("unknown saved PR identifiers", self.run_explain())
        self.roadmap.write_text("This is not a roadmap")
        output = self.run_explain()
        self.assertIn("Roadmap parsing: INVALID", output)
        self.assertIn("Next PR: N/A (invalid roadmap)", output)

    def test_git_checkout_unavailable_keeps_diagnostics_operational(self):
        with patch.object(cli, "_repo_root", side_effect=cli.StopWorkflow("REPO_INVALID")), \
             contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(0, cli.main(["explain"]))
        data = output.getvalue()
        self.assertIn("Repository: N/A", data)
        self.assertIn("State file: N/A", data)
        self.assertIn("Next PR: N/A (not a Git checkout)", data)

    def test_explain_reports_declared_status_effective_status_and_compatible_input_update(self):
        from codegrinder.roadmap import parse_roadmap, roadmap_definition_sha256

        definition = roadmap_definition_sha256(parse_roadmap(self.roadmap.read_text()))
        self.saved({"PR-001": {"stage": "PLAN"}},
                   changes={"roadmap_definition_sha256": definition})
        before = (self.state / "state.json").read_bytes()
        self.roadmap.write_text(self.roadmap.read_text().replace("### Status\npending", "### Status\nblocked"))
        output = self.run_explain("-c", "roadmap", "-d")
        self.assertIn("PR-001 | BLOCKED | PLAN | BLOCKED (roadmap hold)", output)
        self.assertIn("Roadmap fingerprint: definition MATCH; status/format changed", output)
        self.assertIn("Next PR: N/A (ROADMAP_PR_HELD: PR-001 declared BLOCKED", output)
        self.assertEqual(before, (self.state / "state.json").read_bytes())
        self.roadmap.write_text(self.roadmap.read_text().replace("## PR-001:", "## PR..001:"))
        output = self.run_explain("-c", "roadmap", "-d")
        self.assertIn("Roadmap parsing: INVALID", output)
        self.assertRegex(output, "line [0-9]+: invalid PR identifier")
        self.assertEqual(before, (self.state / "state.json").read_bytes())


    def test_repro_invalid_saved_pr_identifiers_redacted_across_views(self):
        sentinel = "SAVED-PR-SENTINEL..BAD"
        reserved = "SAVED-PR-SENTINEL-force-12345678"
        unsafe = "ATTEMPTS/PR-SENTINEL"
        self.saved({
            "PR-001": {"stage": "PLAN"},
            sentinel: {
                "stage": "STOPPED",
                "branch": "INVALID-ROW-DETAIL-SENTINEL",
                "history": [{"at": "2026-12-17T12:00:00Z",
                             "from": "REVIEW", "to": "STOPPED"}],
            },
            reserved: {"stage": "STOPPED", "branch": "INVALID-RESERVED-DETAIL"},
            unsafe: {"stage": "STOPPED", "branch": "INVALID-UNSAFE-DETAIL"},
        })
        attempts = self.state / "attempts"
        attempts.mkdir(parents=True)
        bad = attempts / "ATTEMPTS-PR-SENTINEL..BAD"
        bad.mkdir()
        (bad / "INVALID-CHILD-SENTINEL.json").write_text("{}", encoding="utf-8")
        bad_reserved = attempts / "ATTEMPTS-PR-SENTINEL-force-12345678"
        bad_reserved.mkdir()
        (bad_reserved / "INVALID-RESERVED-CHILD.json").write_text("{}", encoding="utf-8")
        good = attempts / "PR-001"
        good.mkdir()
        (good / "PR-001-00000001.json").write_text(
            json.dumps({
                "id": "PR-001-00000001", "pr_id": "PR-001", "stage": "PLAN",
                "status": "RUNNING",
            }), encoding="utf-8")
        for args in ((), ("-d",), ("-c", "state"), ("-c", "state", "-d"),
                     ("-a", "-d")):
            with self.subTest(args=args):
                output = self.run_explain(*args)
                for forbidden in (
                    sentinel, reserved, "ATTEMPTS-PR-SENTINEL", "ATTEMPTS/PR-SENTINEL",
                    "INVALID-ROW-DETAIL-SENTINEL", "INVALID-RESERVED-DETAIL",
                    "INVALID-UNSAFE-DETAIL", "INVALID-CHILD-SENTINEL",
                    "INVALID-RESERVED-CHILD",
                ):
                    self.assertNotIn(forbidden, output)
                self.assertIn(
                    "Invalid saved PR identifiers: 3 (redacted; reconciliation required)",
                    output,
                )
                self.assertIn("PR-001", output)
        detailed = self.run_explain("-c", "state", "-d")
        self.assertIn("INVALID (saved PR identifier): DIRECTORY (present)", detailed)
        self.assertNotIn("INVALID-CHILD-SENTINEL", detailed)
        self.assertNotIn("INVALID-RESERVED-CHILD", detailed)
        self.assertIn("PR-001-00000001.json", detailed)
        self.assertIn("Last PR: PR-001", detailed)


if __name__ == "__main__":
    unittest.main()
