"""Selection, completion reconciliation, and Orchestrator contract tests."""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from codegrinder import engine
from codegrinder.interfaces import Orchestrator, WorkflowContext, PreflightResult
from codegrinder.roadmap import RoadmapFormatError, parse_roadmap, roadmap_definition_sha256
from codegrinder.selection import (
    PRSelectionError,
    SequentialPRSelector,
    is_completed,
    normalize_roadmap_status,
)

SAMPLE = Path(__file__).resolve().parents[1] / "examples" / "roadmap.v2.md"


def merged_evidence(pr_id: str = "PR-001", number: int = 12) -> dict:
    return {
        "number": number,
        "url": f"https://github.com/example/app/pull/{number}",
        "state": "MERGED",
        "mergedAt": "2026-11-16T00:00:00Z",
        "headRefName": f"prflow/{pr_id}",
        "headRefOid": f"reviewed-{pr_id}",
        "baseRefName": "main",
        "mergeCommit": {"oid": f"merge-{pr_id}"},
    }


class TestSelection(unittest.TestCase):
    def test_completed_aliases_are_case_insensitive_and_trimmed(self):
        for status in ("DONE", "done", "DoNe", " completed ", "CoMpLeTe",
                       "MERGED", " merged "):
            with self.subTest(status=status):
                self.assertTrue(is_completed(status))
                self.assertEqual("DONE", normalize_roadmap_status(status))
        for status in (None, "", "pending", "in_progress", "doing", 1, "completed-ish"):
            with self.subTest(status=status):
                self.assertFalse(is_completed(status))

    def test_roadmap_pending_aliases_and_unknown_status(self):
        for status in ("pending", "PLANNED", "todo", "to do", "not started", "not_started", "open"):
            self.assertEqual("PENDING", normalize_roadmap_status(status))
        for status in ("in progress", "IN_PROGRESS", "in-progress"):
            self.assertEqual("IN_PROGRESS", normalize_roadmap_status(status))
        for label, canonical in ((" blocked ", "BLOCKED"), ("FaIlEd", "FAILED"),
                                 ("STOPPED", "STOPPED"), ("aborted", "STOPPED")):
            self.assertEqual(canonical, normalize_roadmap_status(label))
        for status in ("done-ish", "review", "", "skipped", "cancelled", "deferred"):
            with self.assertRaises(PRSelectionError):
                normalize_roadmap_status(status)

    def test_sequential_selector_handles_aliases_for_dependencies(self):
        prs = [{"id": "A", "depends_on": []},
               {"id": "B", "depends_on": ["A"]}]
        selector = SequentialPRSelector()
        self.assertEqual("A", selector.next_pr(prs, {})["id"])
        for alias in ("DONE", " completed ", "merged", "CoMpLeTe"):
            with self.subTest(alias=alias):
                self.assertEqual("B", selector.next_pr(prs, {"A": {"stage": alias}})["id"])
        self.assertIsNone(selector.next_pr(prs, {
            "A": {"stage": "DONE"}, "B": {"stage": "completed"}
        }))
        with self.assertRaisesRegex(PRSelectionError, "DEPENDENCY_NOT_DONE"):
            selector.next_pr([prs[1]], {})

    def test_sequential_status_admission_is_fail_closed(self):
        selector = SequentialPRSelector()
        prs = [{"id": "A", "depends_on": []}, {"id": "B", "depends_on": ["A"]}]
        for status in ("BLOCKED", "FAILED", "STOPPED"):
            prs[0]["status"] = status
            for saved in ({}, {"A": {"stage": "PLAN"}}, {"A": {"stage": "REVIEW"}}):
                with self.subTest(status=status, saved=saved), self.assertRaisesRegex(
                    PRSelectionError, "ROADMAP_PR_HELD: A declared " + status
                ):
                    selector.next_pr(prs, saved)
            with self.assertRaisesRegex(PRSelectionError, "ROADMAP_STATUS_CONFLICT"):
                selector.next_pr(prs, {"A": {"stage": "DONE"}})
        prs[0]["status"] = "IN_PROGRESS"
        with self.assertRaisesRegex(PRSelectionError, "ROADMAP_IN_PROGRESS_UNTRACKED"):
            selector.next_pr(prs, {})
        self.assertEqual("A", selector.next_pr(prs, {"A": {"stage": "REVIEW"}})["id"])
        prs[0]["status"] = "DONE"
        with self.assertRaisesRegex(PRSelectionError, "ROADMAP_COMPLETION_UNVERIFIED"):
            selector.next_pr(prs, {})
        self.assertEqual("B", selector.next_pr(prs, {"A": {"stage": "DONE"}})["id"])

    def test_markdown_status_is_optional_and_normalized(self):
        raw = SAMPLE.read_text(encoding="utf-8")
        self.assertEqual("PENDING", parse_roadmap(raw)["prs"][0]["status"])
        self.assertNotIn("status", parse_roadmap(raw)["prs"][1])
        for label, canonical in (("DONE", "DONE"), ("  completed ", "DONE"), ("- mErGeD", "DONE"),
                                 ("- blocked", "BLOCKED"), ("failed", "FAILED"), ("aborted", "STOPPED"),
                                 ("in progress", "IN_PROGRESS")):
            with self.subTest(label=label):
                text = raw.replace("### Status\npending", "### Status\n" + label, 1)
                config = parse_roadmap(text)
                self.assertEqual(canonical, config["prs"][0]["status"])
                engine.validate_roadmap(config)
        without = raw.replace("### Status\npending\n\n", "", 1)
        self.assertNotIn("status", parse_roadmap(without)["prs"][0])

    def test_markdown_malformed_status_is_rejected(self):
        raw = SAMPLE.read_text(encoding="utf-8")
        for field in ("", "done\npending", "probably complete", "- "):
            with self.subTest(field=field):
                value = raw.replace("### Status\npending", "### Status\n" + field, 1)
                with self.assertRaises(RoadmapFormatError):
                    parse_roadmap(value)


class TestOrchestrator(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        self.repo = base / "repo"
        self.repo.mkdir()
        (self.repo / ".git").mkdir()
        self.roadmap = base / "roadmap.md"
        self.roadmap.write_text(SAMPLE.read_text(encoding="utf-8"), encoding="utf-8")
        self.guide = base / "guide.md"
        self.guide.write_text("Guide text", encoding="utf-8")
        self.state_dir = base / "state"
        self.context = WorkflowContext(self.repo, self.roadmap, self.state_dir, self.guide)
        self.planner = Mock()
        self.coder = Mock()
        self.reviewer = Mock()
        self.planner.identity.return_value = {"adapter": "mock-plan"}
        self.coder.identity.return_value = {"adapter": "mock-code"}
        self.reviewer.identity.return_value = {"adapter": "mock-review"}
        for adapter in (self.planner, self.coder, self.reviewer):
            adapter.preflight.return_value = PreflightResult.passed()

    def make_orchestrator(self, completed: bool = False):
        if completed:
            text = self.roadmap.read_text(encoding="utf-8")
            self.roadmap.write_text(
                text.replace("### Status\npending", "### Status\nCoMpLeTeD", 1),
                encoding="utf-8",
            )
        return engine.DefaultOrchestrator(
            self.context, planner=self.planner, coder=self.coder, reviewer=self.reviewer,
        )

    def test_preflight_invoked_for_all_three_phases_before_process(self):
        worker = self.make_orchestrator()
        calls: list[str] = []
        for phase, adapter in (
            ("plan", self.planner), ("code", self.coder), ("review", self.reviewer)
        ):
            def check(task, name=phase):
                self.assertEqual(name, task.phase)
                self.assertEqual(self.repo, task.repo)
                calls.append(name)
                return PreflightResult.passed()
            adapter.preflight.side_effect = check
        with patch.object(worker, "process", return_value=0) as process:
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(0, worker.run())
        self.assertEqual(["plan", "code", "review"], calls)
        process.assert_called_once()

    def test_mock_adapter_failure_stops_before_process_or_merge_reconciliation(self):
        worker = self.make_orchestrator()
        self.coder.preflight.return_value = PreflightResult.failed("MODEL_PROBE_FAILED")
        with patch.object(worker, "process") as process, \
             patch.object(worker, "reconcile_completed") as reconcile, \
             contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(2, worker.run())
        self.assertIn("phase=code", err.getvalue())
        self.assertIn("MODEL_PROBE_FAILED", err.getvalue())
        process.assert_not_called()
        reconcile.assert_not_called()
        self.planner.preflight.assert_called_once()
        self.coder.preflight.assert_called_once()
        self.reviewer.preflight.assert_not_called()
        self.planner.execute.assert_not_called()
        self.coder.execute.assert_not_called()
        self.reviewer.execute.assert_not_called()

    def test_missing_or_malformed_preflight_contract_fails_closed(self):
        worker = self.make_orchestrator()
        self.planner.preflight.return_value = {"ok": True}
        with contextlib.redirect_stderr(io.StringIO()) as error:
            self.assertEqual(2, worker.run())
        self.assertIn("ADAPTER_PREFLIGHT_INVALID", error.getvalue())
        self.planner.preflight.return_value = PreflightResult.passed()
        worker.coder = object()
        with contextlib.redirect_stderr(io.StringIO()) as error:
            self.assertEqual(2, worker.run())
        self.assertIn("ADAPTER_PREFLIGHT_UNSUPPORTED", error.getvalue())

    def test_review_adapter_preflight_failure_blocks_same_pr(self):
        worker = self.make_orchestrator()
        self.reviewer.preflight.return_value = PreflightResult.failed("AUTH_NOT_READY")
        with patch.object(worker, "process") as process, \
             contextlib.redirect_stderr(io.StringIO()) as error:
            self.assertEqual(2, worker.run())
        self.assertIn("phase=review", error.getvalue())
        self.assertIn("AUTH_NOT_READY", error.getvalue())
        process.assert_not_called()

    def test_default_orchestrator_implements_protocol_and_injects_steps(self):
        worker = self.make_orchestrator()
        self.assertIsInstance(worker, Orchestrator)
        self.assertIs(worker.planner, self.planner)
        self.assertIs(worker.coder, self.coder)
        self.assertIs(worker.reviewer, self.reviewer)
        self.assertIsInstance(worker.selector, SequentialPRSelector)
        self.assertEqual("PR-001", worker.next_pr()["id"])
        with patch.object(worker, "process", return_value=0) as process:
            self.assertEqual(0, worker.run())
        process.assert_called_once_with(follow=True, max_wait_minutes=None)

    def test_reconcile_completed_roadmap_status_and_resume_next_pr(self):
        worker = self.make_orchestrator(completed=True)
        with patch.object(worker, "_verified_merge", return_value=merged_evidence()) as verify:
            with patch.object(worker, "process", return_value=0):
                self.assertEqual(0, worker.run())
        verify.assert_called_once()
        entry = worker.entry("PR-001")
        self.assertEqual("DONE", entry["stage"])
        self.assertEqual("merge-PR-001", entry["merge_commit"])
        self.assertEqual(12, entry["pr_number"])
        self.assertEqual("PR-002", worker.next_pr()["id"])
        self.assertEqual("DONE", json.loads((self.state_dir / "state.json").read_text())
                         ["prs"]["PR-001"]["stage"])

    def test_missing_merge_fails_closed_before_workers(self):
        worker = self.make_orchestrator(completed=True)
        with patch.object(worker, "_verified_merge", side_effect=engine.StopWorkflow("PR_NOT_VERIFIED_MERGED")), \
             patch.object(worker, "process") as process, \
             contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(2, worker.run())
        self.assertIn("PR_NOT_VERIFIED_MERGED", err.getvalue())
        process.assert_not_called()
        self.planner.execute.assert_not_called()
        self.coder.execute.assert_not_called()

    def test_persisted_completion_alias_is_reconciled(self):
        worker = self.make_orchestrator()
        worker.entry("PR-001")["stage"] = " completed "
        worker.save()
        resumed = self.make_orchestrator()
        with patch.object(resumed, "_verified_merge", return_value=merged_evidence()):
            resumed.reconcile_completed()
        self.assertEqual("DONE", resumed.entry("PR-001")["stage"])
        self.assertEqual("PR-002", resumed.next_pr()["id"])

    def test_merge_evidence_conflict_fails_closed(self):
        worker = self.make_orchestrator(completed=True)
        worker.entry("PR-001")["pr_number"] = 100
        worker.save()
        with patch.object(worker, "_verified_merge", return_value=merged_evidence()):
            with self.assertRaisesRegex(engine.StopWorkflow, "MERGE_EVIDENCE_CONFLICT"):
                worker.reconcile_completed()

    def test_reviewed_head_conflict_fails_closed(self):
        worker = self.make_orchestrator(completed=True)
        worker.entry("PR-001")["accepted_head"] = "another-head"
        worker.save()
        with patch.object(worker, "_verified_merge", return_value=merged_evidence()):
            with self.assertRaisesRegex(engine.StopWorkflow, "accepted_head"):
                worker.reconcile_completed()

    def test_completed_persisted_state_without_complete_roadmap_label_rechecks_merge(self):
        worker = self.make_orchestrator()
        worker.entry("PR-001")["stage"] = "DONE"
        worker.save()
        with patch.object(worker, "_verified_merge", return_value=merged_evidence()) as verify:
            worker.reconcile_completed()
        verify.assert_called_once()
        self.assertEqual("merge-PR-001", worker.entry("PR-001")["merge_commit"])

    def test_merged_dependent_without_completed_parent_stops(self):
        worker = self.make_orchestrator()
        worker.entry("PR-002")["stage"] = "DONE"
        worker.save()
        with patch.object(worker, "_verified_merge", return_value=merged_evidence("PR-002")):
            with self.assertRaisesRegex(engine.StopWorkflow, "DEPENDENCY_MERGE_CONFLICT"):
                worker.reconcile_completed()

    def test_fresh_pending_roadmap_does_not_query_gh(self):
        worker = self.make_orchestrator()
        with patch.object(worker, "_verified_merge") as verify:
            worker.reconcile_completed()
        verify.assert_not_called()

    def test_merge_lookup_rejects_missing_ambiguous_unmerged_and_wrong_base(self):
        worker = self.make_orchestrator()
        pr = worker.config["prs"][0]
        cases = [
            ([], "MERGE_EVIDENCE_AMBIGUOUS_OR_MISSING"),
            ([merged_evidence(), dict(merged_evidence(number=13), state="OPEN")], "PR_NOT_VERIFIED_MERGED"),
            ([dict(merged_evidence(), state="OPEN"), merged_evidence(number=13)],
             "MERGE_EVIDENCE_AMBIGUOUS_OR_MISSING"),
            ([merged_evidence(), merged_evidence()], "MERGE_EVIDENCE_INVALID"),
            ([merged_evidence(), dict(merged_evidence(number=13), number=True)], "MERGE_EVIDENCE_INVALID"),
            ([merged_evidence(), dict(merged_evidence(number=13), state="CLOSED")], "PR_NOT_VERIFIED_MERGED"),
            ([merged_evidence(), dict(merged_evidence(number=13), baseRefName="develop")],
             "PR_MERGED_TO_WRONG_BASE"),
            ([merged_evidence(number=i + 1) for i in range(100)], "MERGE_EVIDENCE_AMBIGUOUS_OR_MISSING"),
            ([dict(merged_evidence(), state="OPEN")], "PR_NOT_VERIFIED_MERGED"),
            ([dict(merged_evidence(), mergedAt=None)], "PR_NOT_VERIFIED_MERGED"),
            ([dict(merged_evidence(), baseRefName="develop")], "PR_MERGED_TO_WRONG_BASE"),
            ([dict(merged_evidence(), mergeCommit=None)], "PR_NOT_VERIFIED_MERGED"),
        ]
        for evidence, message in cases:
            with self.subTest(message=message, evidence=evidence), \
                 patch.object(engine, "run", return_value=subprocess.CompletedProcess(
                     [], 0, json.dumps(evidence), ""
                 )):
                with self.assertRaisesRegex(engine.StopWorkflow, message):
                    worker._verified_merge(pr)

    def test_merge_lookup_selects_latest_regardless_of_order(self):
        worker = self.make_orchestrator()
        pr = worker.config["prs"][0]
        latest = merged_evidence(number=13)
        for older in (dict(merged_evidence(), state="CLOSED", mergedAt=None, mergeCommit=None),
                      merged_evidence()):
            for rows in ([older, latest], [latest, older]):
                with patch.object(engine, "run", return_value=subprocess.CompletedProcess(
                        [], 0, json.dumps(rows), "")):
                    self.assertEqual(latest, worker._verified_merge(pr))

    def test_restart_reconciles_completed_dependency_with_closed_predecessor(self):
        worker = self.make_orchestrator()
        latest = merged_evidence(number=13)
        older = dict(merged_evidence(), state="CLOSED", mergedAt=None, mergeCommit=None)
        worker.entry("PR-001").update(
            stage="DONE", pr_number=13, pr_url=latest["url"],
            merged_at=latest["mergedAt"], merge_commit=latest["mergeCommit"]["oid"],
            accepted_head=latest["headRefOid"],
        )
        worker.entry("PR-002").update(stage="WAIT_CI", pr_number=14, fixups=1,
                                      published_head="published-PR-002")
        worker.save()
        resumed = self.make_orchestrator()
        before = json.loads(json.dumps(resumed.entry("PR-002")))
        with patch.object(engine, "run", return_value=subprocess.CompletedProcess(
                [], 0, json.dumps([older, latest]), "")):
            resumed.reconcile_completed()
        self.assertEqual("DONE", resumed.entry("PR-001")["stage"])
        self.assertEqual(13, resumed.entry("PR-001")["pr_number"])
        self.assertEqual(before, resumed.entry("PR-002"))
        self.assertEqual("PR-002", resumed.next_pr()["id"])

    def test_latest_merge_never_replaces_pinned_identity(self):
        worker = self.make_orchestrator()
        old, latest = merged_evidence(), merged_evidence(number=13)
        worker.entry("PR-001").update(stage="DONE", pr_number=old["number"],
                                      pr_url=old["url"], merge_commit=old["mergeCommit"]["oid"])
        worker.save()
        with patch.object(engine, "run", return_value=subprocess.CompletedProcess(
                [], 0, json.dumps([old, latest]), "")):
            with self.assertRaisesRegex(engine.StopWorkflow, "MERGE_EVIDENCE_CONFLICT: PR-001: pr_number"):
                worker.reconcile_completed()
        self.assertEqual(old["number"], worker.entry("PR-001")["pr_number"])

    def test_merge_lookup_checks_exact_branch_and_json(self):
        worker = self.make_orchestrator()
        pr = worker.config["prs"][0]
        matching = merged_evidence()
        other = merged_evidence("UNRELATED")
        with patch.object(engine, "run", return_value=subprocess.CompletedProcess(
            [], 0, json.dumps([other, matching]), ""
        )) as command:
            result = worker._verified_merge(pr)
            self.assertEqual(12, result["number"])
            self.assertIn("prflow/PR-001", command.call_args.args[0])
        with patch.object(engine, "run", return_value=subprocess.CompletedProcess([], 0, "{}", "")):
            with self.assertRaisesRegex(engine.StopWorkflow, "MERGE_EVIDENCE_INVALID"):
                worker._verified_merge(pr)

    def set_status(self, status):
        raw = self.roadmap.read_text(encoding="utf-8")
        start = raw.index("### Status\n") + len("### Status\n")
        end = raw.index("\n", start)
        self.roadmap.write_text(raw[:start] + status + raw[end:], encoding="utf-8")

    def test_status_hold_preserves_checkpoint_and_blocks_all_entry_points(self):
        worker = self.make_orchestrator()
        entry = worker.entry("PR-001")
        before = dict(entry)
        worker.save()
        self.set_status("blocked")
        resumed = self.make_orchestrator()
        self.assertEqual(before, resumed.entry("PR-001"))
        with patch.object(resumed, "prepare") as prepare, \
             patch.object(resumed, "preflight") as preflight, \
             patch.object(resumed, "_check_authentication"), \
             contextlib.redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(2, resumed.process(follow=False))
            with self.assertRaisesRegex(engine.StopWorkflow, "ROADMAP_PR_HELD"):
                resumed.advance(resumed.config["prs"][0])
            self.assertEqual(2, resumed.run())
            self.assertEqual(2, resumed.run(pr_id="PR-001"))
            self.assertEqual(2, resumed.run(pr_id="PR-001", force=True))
            prepare.assert_not_called()
            preflight.assert_not_called()
        self.assertIn("ROADMAP_PR_HELD: PR-001 declared BLOCKED", errors.getvalue())
        self.assertEqual(before, resumed.entry("PR-001"))
        self.planner.execute.assert_not_called()
        self.coder.execute.assert_not_called()
        self.reviewer.execute.assert_not_called()

    def test_releasing_roadmap_hold_does_not_reset_a_runtime_stop(self):
        self.set_status("blocked")
        worker = self.make_orchestrator()
        entry = worker.entry("PR-001")
        entry["stage"] = "BLOCKED"
        entry["stopped_reason"] = "MAX_ATTEMPTS_REACHED"
        entry["step_attempt_counts"]["plan"] = 3
        worker.save()
        self.set_status("pending")
        resumed = self.make_orchestrator()
        self.assertEqual("BLOCKED", resumed.entry("PR-001")["stage"])
        self.assertEqual(3, resumed.entry("PR-001")["step_attempt_counts"]["plan"])
        with patch.object(resumed, "advance") as advance:
            self.assertEqual(2, resumed.process())
            advance.assert_not_called()

    def test_status_only_edit_keeps_definition_and_pins_new_raw_input(self):
        worker = self.make_orchestrator()
        entry = worker.entry("PR-001")
        entry["stage"] = "REVIEW"
        worker.save()
        original = worker.state["roadmap_sha256"]
        definition = worker.state["roadmap_definition_sha256"]
        self.set_status("in-progress")
        new = hashlib.sha256(self.roadmap.read_bytes()).hexdigest()
        resumed = self.make_orchestrator()
        self.assertEqual(definition, resumed.state["roadmap_definition_sha256"])
        self.assertEqual(new, resumed.state["roadmap_sha256"])
        self.assertNotEqual(original, new)
        history = resumed.state["roadmap_input_history"]
        self.assertEqual(1, len(history))
        self.assertEqual((original, new), (history[0]["from_sha256"], history[0]["to_sha256"]))
        self.assertEqual("REVIEW", resumed.entry("PR-001")["stage"])
        self.assertEqual("PR-001", resumed.next_pr()["id"])
        source = next(x for x in resumed.workflow_sources if x["role"] == "roadmap")
        self.assertEqual(new, source["sha256"])
        self.assertEqual(history, self.make_orchestrator().state["roadmap_input_history"])

    def test_legacy_pin_migrates_only_from_exact_original_bytes(self):
        worker = self.make_orchestrator()
        worker.state.pop("roadmap_definition_sha256")
        worker.state.pop("roadmap_input_history")
        worker.save()
        original = self.roadmap.read_bytes()
        before = (self.state_dir / "state.json").read_bytes()
        self.set_status("completed")
        with self.assertRaisesRegex(engine.StopWorkflow, "ROADMAP_CHANGED: legacy checkpoint"):
            self.make_orchestrator()
        self.assertEqual(before, (self.state_dir / "state.json").read_bytes())
        self.roadmap.write_bytes(original)
        resumed = self.make_orchestrator()
        self.assertEqual(roadmap_definition_sha256(resumed.config),
                         resumed.state["roadmap_definition_sha256"])
        self.set_status("completed")
        final = self.make_orchestrator()
        with patch.object(final, "_verified_merge", return_value=merged_evidence()):
            final.reconcile_completed()
        self.assertEqual("DONE", final.entry("PR-001")["stage"])

    def test_definition_change_and_bad_pin_fail_without_state_mutation(self):
        worker = self.make_orchestrator()
        before = (self.state_dir / "state.json").read_bytes()
        raw = self.roadmap.read_text(encoding="utf-8")
        self.roadmap.write_text(raw.replace("command-timeout-seconds: 3600", "command-timeout-seconds: 7200"))
        with self.assertRaisesRegex(engine.StopWorkflow, "ROADMAP_CHANGED"):
            self.make_orchestrator()
        self.assertEqual(before, (self.state_dir / "state.json").read_bytes())
        self.roadmap.write_text(raw)
        worker.state["roadmap_definition_sha256"] = "invalid"
        worker.save()
        with self.assertRaisesRegex(engine.StopWorkflow, "ROADMAP_CHANGED"):
            self.make_orchestrator()

    def test_completion_cannot_bypass_a_saved_coding_checkpoint(self):
        worker = self.make_orchestrator()
        worker.entry("PR-001")["stage"] = "CODE"
        worker.save()
        self.set_status("done")
        resumed = self.make_orchestrator()
        with patch.object(resumed, "_verified_merge", return_value=merged_evidence()):
            with self.assertRaisesRegex(engine.StopWorkflow, "ROADMAP_COMPLETION_CHECKPOINT_CONFLICT"):
                resumed.reconcile_completed()
        self.assertEqual("CODE", resumed.entry("PR-001")["stage"])

    def test_completion_with_matching_reviewed_head_reconciles_wait_merge(self):
        worker = self.make_orchestrator()
        worker.entry("PR-001").update(stage="WAIT_MERGE", accepted_head="reviewed-PR-001")
        worker.save()
        self.set_status("completed")
        resumed = self.make_orchestrator()
        with patch.object(resumed, "_verified_merge", return_value=merged_evidence()):
            resumed.reconcile_completed()
        self.assertEqual("DONE", resumed.entry("PR-001")["stage"])
        self.assertEqual("PR-002", resumed.next_pr()["id"])


if __name__ == "__main__":
    unittest.main()
