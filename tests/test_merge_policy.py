"""Merge policy is operational, not an implementation or review waiver."""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from codegrinder import engine
from codegrinder.config import ConfigurationError, load_config
from codegrinder.config_identity import configuration_input_status
from codegrinder.interfaces import WorkflowContext
from codegrinder.merge_policy import resolve_merge_policy
from codegrinder.roadmap import parse_roadmap, roadmap_definition_sha256

SAMPLE = Path(__file__).resolve().parents[1] / "examples" / "roadmap.v2.md"


class TestMergePolicy(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        (self.repo / ".git").mkdir()
        self.roadmap = self.repo / "roadmap.md"
        self.roadmap.write_text(SAMPLE.read_text())
        self.guide = self.repo / "guide.md"
        self.guide.write_text("Planning guide")
        self.conf = self.repo / "grind.toml"
        self.original = '[steps.code]\nmax_attempts = 8\n'
        self.conf.write_text(self.original)
        self.state = self.root / "state"
        self.pid = "PR-001"

    def start(self, cli=None, *, legacy=False):
        config = load_config(cwd=self.repo)
        planner, coder, reviewer = config.adapters()
        worker = engine.DefaultOrchestrator(WorkflowContext(
            repo=self.repo, roadmap=self.roadmap, guide=self.guide, state_dir=self.state,
            configuration_sha256=config.sha256, attempt_limits=config.attempt_limits,
            attempt_routes=config.attempt_routes,
            configuration_definition_sha256=None if legacy else config.definition_sha256,
            configuration_legacy_prefix_sha256s=config.legacy_prefix_sha256s,
            configuration_definition_data=None if legacy else config.definition_data,
            configuration_merge_mode=config.merge_mode, cli_merge_mode=cli,
        ), planner=planner, coder=coder, reviewer=reviewer, blocker=config.blocker_adapter())
        self.addCleanup(worker.logs.close)
        return worker

    def policy(self, mode):
        self.conf.write_text(self.original + f'\n[workflow]\nmerge_mode = "{mode}"\n')

    def checkpoint(self, worker):
        ent = worker.entry(self.pid)
        ent.update(stage="WAIT_MERGE", pr_number=155, published_head="reviewed",
                   accepted_head="reviewed", fixups=2,
                   step_attempt_counts={"plan": 3, "code": 3, "review": 1, "blocker": 1})
        worker.save()
        return json.loads(json.dumps(ent))

    def test_precedence_and_validation(self):
        for roadmap, conf, cli, mode, source in (
            ("manual", None, None, "manual", "roadmap"),
            ("auto", None, None, "auto", "roadmap"),
            ("manual", "auto", None, "auto", "configuration"),
            ("auto", "manual", None, "manual", "configuration"),
            ("manual", "manual", "auto", "auto", "cli"),
            ("auto", "auto", "manual", "manual", "cli"),
            (None, None, None, None, "unresolved"),
        ):
            with self.subTest(roadmap=roadmap, conf=conf, cli=cli):
                selected = resolve_merge_policy(roadmap, conf, cli)
                self.assertEqual((mode, source), (selected.mode, selected.source))
        with self.assertRaisesRegex(ValueError, "MERGE_MODE_INVALID"):
            resolve_merge_policy("invalid", "manual", "auto")
        for text in ('workflow = "auto"', '[workflow]\nmode="auto"',
                     '[workflow]\nmerge_mode=true', '[workflow]\nmerge_mode=[]',
                     '[workflow]\nmerge_mode="AUTO"', '[workflow]\nmerge_mode=" auto "',
                     '[workflow.merge_mode]\nvalue="auto"'):
            with self.subTest(text=text):
                self.conf.write_text(text)
                with self.assertRaisesRegex(ConfigurationError, "CONFIG_INVALID"):
                    load_config(cwd=self.repo)

    def test_switch_modes_on_existing_checkpoint_without_reset(self):
        initial = self.start()
        entry = self.checkpoint(initial)
        self.policy("auto")
        resumed = self.start()
        self.assertEqual("auto", resumed.merge_policy.mode)
        self.assertEqual("manual", resumed.config["merge_mode"])
        self.assertEqual(entry, resumed.entry(self.pid))
        self.assertEqual(initial.attempt_limits, resumed.attempt_limits)
        self.assertEqual(initial.attempt_routes, resumed.attempt_routes)
        self.assertEqual(initial.agents, resumed.agents)
        self.assertEqual(initial.definition_hash, resumed.definition_hash)
        self.assertEqual(1, len(resumed.state["configuration_input_history"]))
        again = self.start("manual")
        self.assertEqual("manual", again.merge_policy.mode)
        self.assertEqual("cli", again.merge_policy.source)
        self.assertEqual(entry, again.entry(self.pid))
        self.assertEqual(3, len(again.state["merge_policy_history"]))
        self.assertEqual(again.state["merge_policy_history"], self.start("manual").state["merge_policy_history"])
        self.conf.write_text(self.original)
        self.roadmap.write_text(self.roadmap.read_text().replace("merge-mode: manual", "merge-mode: auto"))
        fallback = self.start()
        self.assertEqual(("auto", "roadmap"), (fallback.merge_policy.mode, fallback.merge_policy.source))
        self.assertEqual(entry, fallback.entry(self.pid))
        self.assertEqual(initial.definition_hash, fallback.definition_hash)
        self.assertEqual(2, len(fallback.state["configuration_input_history"]))
        self.assertEqual(1, len(fallback.state["roadmap_input_history"]))

    def test_legacy_appended_workflow_and_old_roadmap_hash_migrate(self):
        old = self.start(legacy=True)
        entry = self.checkpoint(old)
        old.state["roadmap_definition_sha256"] = roadmap_definition_sha256(old.config, legacy=True)
        old.state.pop("merge_policy", None)
        old.state.pop("merge_policy_history", None)
        old.save()
        self.assertNotIn("configuration_definition_sha256", old.state)
        self.policy("manual")
        self.roadmap.write_text(self.roadmap.read_text().replace("merge-mode: manual", "merge-mode: auto"))
        resumed = self.start()
        self.assertEqual(entry, resumed.entry(self.pid))
        self.assertEqual("manual", resumed.merge_policy.mode)
        self.assertEqual(roadmap_definition_sha256(resumed.config), resumed.state["roadmap_definition_sha256"])
        self.assertEqual(load_config(cwd=self.repo).definition_sha256, resumed.state["configuration_definition_sha256"])
        self.assertEqual(hashlib.sha256(self.original.encode()).hexdigest(),
                         resumed.state["configuration_input_history"][0]["from_sha256"])

    def test_legacy_configuration_changes_adopted_without_original_toml(self):
        old = self.start(legacy=True)
        entry = self.checkpoint(old)
        # Real pre-upgrade state had no configuration revisions.
        old.state.pop("configuration_revisions")
        old.save()
        self.conf.write_text('[workflow]\nmerge_mode="auto"\n' + self.original
                             + 'reasoning_effort="medium"\n')
        resumed = self.start()
        self.assertEqual(entry, resumed.entry(self.pid))
        self.assertEqual("auto", resumed.merge_policy.mode)
        history = resumed.state["configuration_revisions"]
        self.assertEqual("legacy_checkpoint", history[0]["source"])
        self.assertIsNone(history[0]["definition_data"])
        self.assertEqual("high", history[0]["agents"]["code"]["reasoning_effort"])
        self.assertEqual("medium", history[-1]["agents"]["code"]["reasoning_effort"])
        self.assertEqual(history, self.start().state["configuration_revisions"])

    def test_legacy_no_config_may_add_policy_only(self):
        self.conf.unlink()
        old = self.start(legacy=True)
        entry = self.checkpoint(old)
        self.conf.write_text('[workflow]\nmerge_mode="auto"\n')
        self.assertEqual(entry, self.start().entry(self.pid))

    def test_nonpolicy_changes_apply_and_roadmap_and_guide_still_pinned(self):
        worker = self.start()
        entry = self.checkpoint(worker)
        for configuration in (
            self.original.replace("8", "9"),
            self.original + 'reasoning_effort="medium"\n',
            self.original + '\n[logging]\nlevel="DEBUG"\n',
            self.original + '\n[prompts]\nlookup="cumulative"\n',
            self.original + '\n[authentication]\ncheck_interval_seconds=600\n',
            self.original + 'adapter="codex"\nmodel="gpt-6-sol"\nreasoning_effort="low"\n',
            self.original.replace("8", "2"),
        ):
            with self.subTest(configuration=configuration):
                self.conf.write_text(configuration)
                updated = self.start()
                self.assertEqual(entry, updated.entry(self.pid))
        self.assertEqual(2, updated.attempt_limits["code"])
        with self.assertRaisesRegex(engine.AttemptBudgetBlocked, "used=3 limit=2"):
            updated._check_attempt_budget(self.pid, "code")
        before = (self.state / "state.json").read_bytes()
        raw = self.roadmap.read_text()
        self.roadmap.write_text(raw.replace("REPLACE_WITH_REAL_TEST_COMMAND", "different-check", 1))
        with self.assertRaisesRegex(engine.StopWorkflow, "ROADMAP_CHANGED"):
            self.start()
        self.assertEqual(before, (self.state / "state.json").read_bytes())
        self.roadmap.write_text(raw)
        updated.state["configuration_definition_sha256"] = "invalid"
        updated.save()
        self.assertEqual(entry, self.start().entry(self.pid))

    def test_routing_changes_apply_to_next_attempt_and_preserve_history(self):
        from codegrinder.config_history import admission_identity_valid, historical_agent
        self.conf.write_text(self.original + '\n[[steps.code.overrides]]\nfrom_attempt=1\n'
                             'adapter="codex"\nmodel="gpt-6-sol"\nreasoning_effort="xhigh"\n')
        first = self.start()
        entry = first.entry(self.pid)
        entry["stage"] = "CODE"
        record = first._begin_attempt(self.pid, "CODE")
        _, selected, threshold = first._selected_adapter(self.pid, "code")
        first._admit_agent_attempt(self.pid, "code", selected=selected, matched_threshold=threshold)
        first._finish_attempt(self.pid, "SUCCEEDED")
        journal = first._attempt_path(self.pid, record["id"])
        original = journal.read_bytes()
        self.conf.write_text(self.original + 'reasoning_effort="medium"\n')
        next_worker = self.start()
        self.assertFalse(next_worker.routing_active)
        old_admission = next_worker.entry(self.pid)["step_attempt_admissions"][0]
        self.assertTrue(admission_identity_valid(next_worker.state, record, old_admission))
        self.assertEqual("xhigh", historical_agent(next_worker.state, record, "code")["reasoning_effort"])
        self.assertEqual("codex", historical_agent(next_worker.state, record, "code")["adapter"])
        self.assertFalse(admission_identity_valid(next_worker.state, {**record, "agent_identity": {}}, old_admission))
        fresh = next_worker._begin_attempt(self.pid, "CODE")
        adapter, selected, threshold = next_worker._selected_adapter(self.pid, "code")
        self.assertEqual("pi", adapter.identity()["adapter"])
        next_worker._admit_agent_attempt(self.pid, "code", selected=selected, matched_threshold=threshold)
        self.assertEqual(2, fresh["attempt_budget"]["number"])
        self.assertEqual("medium", fresh["agent_identity"]["reasoning_effort"])
        self.assertNotEqual(record["configuration_revision"], fresh["configuration_revision"])
        self.assertEqual(original, journal.read_bytes())
        self.assertTrue(admission_identity_valid(
            next_worker.state, fresh, next_worker.entry(self.pid)["step_attempt_admissions"][-1]))

    def test_configuration_identity_validates_legacy_hash_candidates(self):
        self.policy("auto")
        config = load_config(cwd=self.repo)
        exact = hashlib.sha256(self.original.encode()).hexdigest()
        self.assertEqual("COMPATIBLE_UPDATE", configuration_input_status(
            {"configuration_sha256": exact}, config.sha256, config.definition_sha256,
            config.legacy_prefix_sha256s))
        self.assertEqual("LEGACY_CHANGED", configuration_input_status(
            {"configuration_sha256": "f" * 64}, config.sha256, config.definition_sha256,
            config.legacy_prefix_sha256s))
        self.assertEqual("INVALID", configuration_input_status(
            {"configuration_sha256": "invalid"}, config.sha256, config.definition_sha256))
        self.assertEqual("DEFINITION_CHANGED", configuration_input_status(
            {"configuration_sha256": exact, "configuration_definition_sha256": "f" * 64},
            config.sha256, config.definition_sha256))

    def test_wait_merge_live_policy_switch_never_cancels_or_bypasses_ci(self):
        initial = self.start()
        self.checkpoint(initial)
        pr = parse_roadmap(self.roadmap.read_text())["prs"][0]
        commands = []
        info = {"state": "OPEN", "headRefOid": "reviewed", "baseRefName": "main", "autoMergeRequest": None}
        bucket = "pass"

        def fake_run(args, cwd, **kwargs):
            commands.append(args)
            if args[:3] == ["gh", "pr", "view"]:
                self.assertIn("autoMergeRequest", args[-1])
                result = info
            elif args[:3] == ["gh", "pr", "checks"]:
                result = [{"name": "REPLACE_WITH_REAL_GITHUB_CHECK_NAME", "bucket": bucket}]
            else:
                raise AssertionError(f"Unexpected command: {args!r}")
            return subprocess.CompletedProcess(args, 0, json.dumps(result), "")

        def wait(worker):
            commands.clear()
            with (patch.object(engine, "run", side_effect=fake_run),
                  patch.object(engine.merge_execution, "request", return_value=False) as request,
                  contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err):
                self.assertFalse(worker.wait_merge(pr, worker.wt(self.pid)))
                requested = (worker.merge_policy.mode == "auto" and bucket == "pass"
                             and info["autoMergeRequest"] is None)
                self.assertEqual(int(requested), request.call_count)
            return err.getvalue()

        self.assertEqual("", wait(initial))
        self.assertEqual(2, len(commands))
        self.policy("auto")
        auto = self.start()
        bucket = "pending"
        wait(auto)
        self.assertEqual(2, len(commands))
        bucket = "pass"
        wait(auto)
        self.assertEqual(2, len(commands))
        self.assertFalse(auto.entry(self.pid)["merge_requested"])
        info["autoMergeRequest"] = {"enabledAt": "now"}
        wait(auto)
        self.assertEqual(2, len(commands))
        manual = self.start("manual")
        self.assertIn("Manual mode does not cancel it", wait(manual))
        self.assertEqual(2, len(commands))
        info["autoMergeRequest"] = None  # Explicit operator cancellation.
        wait(manual)
        self.assertFalse(manual.entry(self.pid)["merge_requested"])
        wait(self.start())
        self.assertEqual(2, len(commands))
        info.pop("autoMergeRequest")
        with (patch.object(engine, "run", side_effect=fake_run),
              self.assertRaisesRegex(engine.StopWorkflow, "PR_AUTO_MERGE_STATUS_INVALID")):
            self.start().wait_merge(pr, self.repo)


if __name__ == "__main__":
    unittest.main()
