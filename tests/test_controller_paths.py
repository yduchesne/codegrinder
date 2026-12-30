"""Unit coverage for the deterministic controller, without real agent or GitHub calls."""
import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from codegrinder import engine
from codegrinder.coding_reports import persist_report, report_path
from codegrinder.roadmap import parse_roadmap
from codegrinder.interfaces import CodingResult

SAMPLE = Path(__file__).resolve().parents[1] / "examples" / "roadmap.v2.md"
VALID_PLAN = "## Scope\n" + "x" * 310 + "\n## Steps\n## Tests\n## Decision Matrix\n## Stop Conditions"


def completed(stdout="", returncode=0, stderr=""):
    return subprocess.CompletedProcess(["test"], returncode, stdout, stderr)


class ControllerFixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        (self.repo / ".git").mkdir()
        self.roadmap = self.root / "roadmap.md"
        self.roadmap.write_text(SAMPLE.read_text(encoding="utf-8"), encoding="utf-8")
        self.guide = self.root / "guide.md"
        self.guide.write_text("Authoring guide for plans.", encoding="utf-8")
        self.state = self.root / "state"
        self.controller = engine.Controller(self.repo, self.roadmap, self.state, self.guide)
        self.pr = self.controller.config["prs"][0]
        self.pid = self.pr["id"]
        self.wt = self.root / "worktree"
        self.wt.mkdir()

    def test_new_adapter_identity_does_not_reset_checkpoint(self):
        entry = self.controller.entry(self.pid)
        self.controller.transition(self.pid, "CODE", "ready")
        adapter = Mock()
        adapter.identity.return_value = {"name": "different"}
        updated = engine.Controller(self.repo, self.roadmap, self.state, self.guide, planner=adapter)
        self.addCleanup(updated.logs.close)
        self.assertEqual(entry, updated.entry(self.pid))
        self.assertEqual({"name": "different"}, updated.agents["plan"])
        self.assertIsNone(updated.state["configuration_revisions"][0]["agents"]["plan"])
        self.assertEqual({"name": "different"}, updated.state["configuration_revisions"][-1]["agents"]["plan"])

    def test_init_rejects_no_repo_nested_state_and_empty_guide(self):
        with self.assertRaisesRegex(engine.StopWorkflow, "REPO_INVALID"):
            engine.Controller(self.root, self.roadmap, self.root / "no-state", self.guide)
        with self.assertRaisesRegex(engine.StopWorkflow, "STATE_DIR_INSIDE_REPO"):
            engine.Controller(self.repo, self.roadmap, self.repo / "state", self.guide)
        self.guide.write_text("   ")
        with self.assertRaisesRegex(engine.StopWorkflow, "GUIDE_EMPTY"):
            engine.Controller(self.repo, self.roadmap, self.root / "other", self.guide)

    def test_state_entry_transition_stop_and_helpers(self):
        entry = self.controller.entry(self.pid)
        self.assertEqual("PLAN", entry["stage"])
        self.assertEqual(entry, self.controller.entry(self.pid))
        self.assertEqual(self.state / "worktrees" / self.pid, self.controller.wt(self.pid))
        self.assertTrue(self.controller.artifact(self.pid).exists())
        self.controller.transition(self.pid, "CODE", "ready")
        self.assertEqual("CODE", entry["stage"])
        self.assertEqual("PLAN", entry["history"][0]["from"])
        with self.assertRaisesRegex(engine.StopWorkflow, "INVALID_INTERNAL_STAGE"):
            self.controller.transition(self.pid, "NOT_A_STAGE")
        with contextlib.redirect_stderr(io.StringIO()) as stderr:
            self.controller.stop(self.pid, "test stop")
        self.assertIn("test stop", stderr.getvalue())
        self.assertEqual("STOPPED", entry["stage"])
        self.assertEqual("test stop", entry["stopped_reason"])

    def test_prepare_creates_new_worktree_and_reuses_known_branch(self):
        git = Mock(side_effect=["", "", "", "prflow/PR-001"])
        with patch.object(engine, "git", git):
            wt, branch = self.controller.prepare(self.pid)
        self.assertEqual("prflow/PR-001", branch)
        self.assertEqual(self.controller.wt(self.pid), wt)
        self.assertEqual("fetch", git.call_args_list[0].args[1])
        self.assertEqual("-b", git.call_args_list[2].args[3])
        git = Mock(side_effect=["", "known", "", "prflow/PR-001"])
        with patch.object(engine, "git", git):
            self.controller.prepare(self.pid)
        self.assertNotIn("-b", git.call_args_list[2].args)
        with patch.object(engine, "git", return_value="wrong-branch"):
            with self.assertRaisesRegex(engine.StopWorkflow, "WRONG_BRANCH"):
                self.controller.prepare(self.pid)

    def test_agent_phase_contracts_and_errors(self):
        with self.assertRaisesRegex(engine.StopWorkflow, "AGENT_NOT_CONFIGURED"):
            self.controller._structured(None, self.wt, self.pid, "plan", "prompt", self.guide)
        with self.assertRaisesRegex(engine.StopWorkflow, "AGENT_NOT_CONFIGURED"):
            self.controller._coding(self.wt, self.pid, "code", "prompt")
        planner = Mock()
        planner.execute.return_value = {"status": "READY", "plan_markdown": VALID_PLAN}
        self.controller.planner = planner
        with patch.object(engine, "require_clean"):
            self.controller.plan(self.pr, self.wt)
        self.assertEqual("CODE", self.controller.entry(self.pid)["stage"])
        self.assertIn("## Decision Matrix", (self.controller.artifact(self.pid) / "plan.md").read_text())
        self.assertIn("Authoring guide", planner.execute.call_args.args[0].prompt)
        self.assertEqual("plan", planner.execute.call_args.args[0].phase)
        coder = Mock()
        report = report_path(self.controller.artifact(self.pid), phase="code", fixup_number=0, attempt_id="")
        digest = persist_report(report, "Coding completed; changes verified by reviewer.")
        coder.execute.return_value = CodingResult(
            self.pid, "code", "mock", "mock-model", "COMPLETED",
            0, 0.0, 3, 0, 0, None, "", "", "", None, str(report), digest,
        )
        self.controller.coder = coder
        self.controller._coding(self.wt, self.pid, "code", "execute")
        self.assertEqual("code", coder.execute.call_args.args[0].phase)
        self.assertEqual(0, coder.execute.call_args.args[0].fixup_number)
        self.assertEqual(1, len(self.controller.entry(self.pid)["coding_results"]))
        self.assertEqual("COMPLETED", self.controller.entry(self.pid)["coding_results"][0]["status"])
        self.assertIn("FROZEN PLAN", self.controller.coding_prompt(self.pr, False))
        finding = {
            "id": "F-1", "severity": "high", "file": "src/file.py",
            "description": "Observed bug", "required_fix": "Repair under revised plan",
        }
        self.controller._start_replan(
            self.pid, source="codex_review", findings=[finding],
            reviewed_head="mock-head",
        )
        with patch.object(engine, "require_clean"), \
             patch.object(engine, "git", return_value="mock-head"):
            self.controller.replan(self.pr, self.wt)
        self.assertEqual("CODE_FIXUP", self.controller.entry(self.pid)["stage"])
        self.assertIn("fix only", self.controller.coding_prompt(self.pr, True).lower())
        self.assertIn("Observed bug", planner.execute.call_args.args[0].prompt)
        self.assertEqual("replan-1", planner.execute.call_args.args[0].phase)

    def test_verify_passes_and_logs_failing_checks(self):
        changed = {"src/file.py"}
        with patch.object(engine, "modified_paths", return_value=changed), patch.object(engine, "run", return_value=completed()):
            self.controller.verify(self.pr, self.wt)
        self.assertEqual("PUBLISH", self.controller.entry(self.pid)["stage"])
        with patch.object(engine, "modified_paths", return_value=changed), patch.object(engine, "run", return_value=completed(returncode=4, stderr="failed")):
            self.controller.verify(self.pr, self.wt)
        self.assertEqual("REPLAN", self.controller.entry(self.pid)["stage"])
        self.assertEqual(1, self.controller.entry(self.pid)["fixups"])
        step_result = self.controller.entry(self.pid)["last_step_result"]
        self.assertEqual(("SUCCEEDED", "NEGATIVE", "CHECKS_FAILED"),
                         (step_result["execution_status"], step_result["functional_outcome"],
                          step_result["verdict"]))
        failure = json.loads((self.controller.artifact(self.pid) / "feedback-1.json").read_text())
        self.assertEqual("deterministic_checks", failure["source"])
        self.assertEqual("CHECK-0", failure["findings"][0]["id"])
        with patch.object(engine, "modified_paths", return_value=set()):
            with self.assertRaisesRegex(engine.StopWorkflow, "NO_CHANGE"):
                self.controller.verify(self.pr, self.wt)
        with patch.object(engine, "modified_paths", return_value={".github/workflows/ci.yml"}):
            with self.assertRaisesRegex(engine.StopWorkflow, "SCOPE_VIOLATION"):
                self.controller.verify(self.pr, self.wt)

    def test_publish_existing_or_new_pr(self):
        branch = "prflow/PR-001"
        heads = ["a" * 40, "b" * 40, "c" * 40, "d" * 40]
        current, remote = heads[0], None
        created = False
        stale_once = False
        pushes = []
        creates = []
        mismatch = False

        def fake_git(_wt, *args, **kwargs):
            nonlocal current, remote, stale_once
            if args == ("branch", "--show-current"):
                return branch
            if args[:2] == ("remote", "get-url"):
                return "https://example.invalid/owner/repo.git"
            if args == ("rev-parse", "HEAD"):
                return current
            if args == ("write-tree",) or args == ("rev-parse", "HEAD^{tree}"):
                return "f" * 40
            if args[:4] == ("rev-list", "--parents", "-n", "1"):
                return current + " " + heads[heads.index(current) - 1]
            if args[:3] == ("ls-remote", "--heads", "origin"):
                return f"{remote}\trefs/heads/{branch}" if remote else ""
            if args[:3] == ("diff", "--cached", "--name-only"):
                return "src/file.py"
            if args[:2] == ("diff", "--name-only"):
                return "src/file.py"
            if args[:2] == ("commit", "-m"):
                current = heads[heads.index(current) + 1]
            if args[:2] == ("push", "--set-upstream"):
                stale_once = created
                remote = current
                pushes.append(current)
            return ""

        def fake_run(args, _wt, **kwargs):
            nonlocal created, stale_once
            if args[:3] == ["gh", "pr", "create"]:
                self.assertFalse(created)
                created = True
                creates.append(current)
                # The create response can be lost even though the PR exists.
                return completed(returncode=1)
            self.assertEqual(["gh", "pr", "list"], args[:3])
            if not created:
                return completed("[]")
            observed = remote
            if stale_once:
                observed = "e" * 40 if mismatch else heads[heads.index(current) - 1]
                stale_once = False
            return completed(json.dumps([{
                "number": 3, "url": "https://example.invalid/owner/repo/pull/3",
                "headRefOid": observed, "baseRefName": "main", "headRefName": branch,
                "state": "OPEN", "isCrossRepository": False,
            }]))

        with (patch.object(engine, "modified_paths", return_value={"src/file.py"}),
              patch.object(engine, "git", side_effect=fake_git),
              patch.object(engine, "run", side_effect=fake_run),
              patch("codegrinder.publication.sleep") as delay):
            self.controller.publish(self.pr, self.wt, branch)
            self.assertEqual("REVIEW", self.controller.entry(self.pid)["stage"])
            self.assertEqual(3, self.controller.entry(self.pid)["pr_number"])
            self.assertTrue((self.controller.artifact(self.pid) / "pr-body.md").is_file())
            self.controller.transition(self.pid, "PUBLISH")
            self.controller.publish(self.pr, self.wt, branch)
            delay.assert_called_once()
            self.assertEqual(heads[2], self.controller.entry(self.pid)["published_head"])
            self.assertEqual([heads[1]], creates)
            self.controller.transition(self.pid, "PUBLISH")
            mismatch = True
            with self.assertRaisesRegex(engine.StopWorkflow, "PUBLISHED_SHA_OR_BASE_MISMATCH: .*observed_head=" + "e" * 40):
                self.controller.publish(self.pr, self.wt, branch)
            self.assertEqual(heads[2], self.controller.entry(self.pid)["published_head"])
        self.assertEqual(heads[1:], pushes)
        self.assertEqual([heads[1]], creates)

    def test_review_accepts_or_requests_fixup(self):
        self.controller.entry(self.pid)["published_head"] = "abc"
        self.controller._persist_handoff(self.pid, "plan.md", VALID_PLAN.encode("utf-8"))
        report = report_path(
            self.controller.artifact(self.pid), phase="code",
            fixup_number=0, attempt_id="PR-001-00000001",
        )
        digest = persist_report(report, "Coding summary to verify independently.")
        self.controller.entry(self.pid)["latest_coding_attempt"] = "PR-001-00000001"
        self.controller.entry(self.pid)["coding_results"] = [
            CodingResult(
                self.pid, "code", "mock", "mock-model", "COMPLETED",
                0, 1.0, 3, 0, 0, None, "", "", "",
                "PR-001-00000001", str(report), digest,
            ).__dict__,
        ]
        with (patch.object(engine, "git", return_value="abc"), patch.object(engine, "require_clean"),
              patch.object(self.controller, "_structured", return_value={"verdict": "PASS", "plan_markdown": "", "summary": "done", "findings": []})):
            self.controller.review(self.pr, self.wt)
        self.assertEqual("WAIT_MERGE", self.controller.entry(self.pid)["stage"])
        self.assertEqual("abc", self.controller.entry(self.pid)["accepted_head"])
        self.assertIn("Coding summary to verify independently.", self.controller._review_coding_report(self.pid))
        # Tampering must be caught before invoking Codex while REVIEW remains
        # the active step; do not simulate reviewing after REPLAN has begun.
        report.write_text("tampered after successful coding", encoding="utf-8")
        with (
            patch.object(engine, "git", return_value="abc"),
            patch.object(engine, "require_clean"),
            patch.object(self.controller, "_structured") as codex,
        ):
            with self.assertRaisesRegex(ValueError, "CODING_REPORT_DIGEST_MISMATCH"):
                self.controller.review(self.pr, self.wt)
            codex.assert_not_called()
        persist_report(report, "Coding summary to verify independently.")
        with (patch.object(engine, "git", return_value="abc"), patch.object(engine, "require_clean"),
              patch.object(self.controller, "_structured", return_value={
                  "verdict": "CHANGES_REQUIRED", "summary": "bug", "plan_markdown": VALID_PLAN,
                  "findings": [{"id": "F1", "severity": "high", "file": "src/file.py", "line": 12,
                    "description": "Simulated defect in src/file.py", "required_fix": "Fix the simulated defect"}]})):
            self.controller.review(self.pr, self.wt)
        self.assertEqual("REPLAN", self.controller.entry(self.pid)["stage"])
        self.assertEqual("codex_review", json.loads(
            (self.controller.artifact(self.pid) / "feedback-1.json").read_text()
        )["source"])
        review_plan = self.controller.artifact(self.pid) / "review-plan-1.md"
        self.assertEqual(VALID_PLAN + "\n", review_plan.read_text())
        with patch.object(self.controller, "_structured") as planner:
            review_plan.unlink()
            with self.assertRaisesRegex(ValueError, "PROMPT_ARTIFACT_UNREADABLE"):
                self.controller.replan(self.pr, self.wt)
            review_plan.write_text("tampered", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "PROMPT_ARTIFACT_DIGEST_MISMATCH"):
                self.controller.replan(self.pr, self.wt)
            planner.assert_not_called()
        self.controller.entry(self.pid)["published_head"] = "old"
        with patch.object(engine, "git", return_value="abc"), patch.object(engine, "require_clean"):
            with self.assertRaisesRegex(engine.StopWorkflow, "HEAD_CHANGED_SINCE_PUBLISH"):
                self.controller.review(self.pr, self.wt)

    def test_wait_merge_success_ci_pending_failure_and_auto(self):
        ent = self.controller.entry(self.pid)
        ent.update({"accepted_head": "sha", "pr_number": 5})
        base = {"state": "OPEN", "headRefOid": "sha", "baseRefName": "main", "autoMergeRequest": None}
        def wait(info, checks=None, code=0):
            responses = [completed(json.dumps(info)), completed(json.dumps(checks or []), code)]
            with patch.object(engine, "run", side_effect=responses) as runner:
                return self.controller.wait_merge(self.pr, self.wt), runner
        self.assertFalse(wait(base, [{"name": "REPLACE_WITH_REAL_GITHUB_CHECK_NAME", "bucket": "pending"}])[0])
        self.assertFalse(wait(base, [{"name": "REPLACE_WITH_REAL_GITHUB_CHECK_NAME", "bucket": "pass"}])[0])
        with self.assertRaisesRegex(engine.StopWorkflow, "REQUIRED_CI_FAILED"):
            wait(base, [{"name": "REPLACE_WITH_REAL_GITHUB_CHECK_NAME", "bucket": "fail"}])
        with self.assertRaisesRegex(engine.StopWorkflow, "PR_HEAD_CHANGED_AFTER_REVIEW"):
            wait(dict(base, headRefOid="wrong"))
        with self.assertRaisesRegex(engine.StopWorkflow, "PR_BASE_CHANGED_AFTER_REVIEW"):
            wait(dict(base, baseRefName="other"))
        with self.assertRaisesRegex(engine.StopWorkflow, "PR_NOT_OPEN_OR_MERGED"):
            wait(dict(base, state="CLOSED"))
        with self.assertRaisesRegex(engine.StopWorkflow, "CI_STATUS_INVALID"):
            with patch.object(engine, "run", side_effect=[completed(json.dumps(base)), completed("invalid")]):
                self.controller.wait_merge(self.pr, self.wt)
        self.controller.merge_policy = engine.resolve_merge_policy("auto")
        checks = [{"name": "REPLACE_WITH_REAL_GITHUB_CHECK_NAME", "bucket": "pass"}]
        # An old checkpoint with no pinned review/CI pair must not gain
        # automatic mutation authority from a merge policy change.
        with self.assertRaisesRegex(engine.StopWorkflow, "MERGE_QUALIFICATION_REQUIRED"):
            wait(base, checks)
        self.assertTrue(wait(dict(base, state="MERGED", mergedAt="today", mergeCommit={"oid": "merged-sha"}))[0])
        self.assertEqual("DONE", ent["stage"])

    def test_failed_github_required_ci_is_blocked_verdict_not_runner_failure(self):
        entry = self.controller.entry(self.pid)
        entry.update({"stage": "WAIT_MERGE", "pr_number": 8, "accepted_head": "sha"})
        info = {"state": "OPEN", "headRefOid": "sha", "baseRefName": "main", "autoMergeRequest": None}

        def fake_run(cmd, cwd, **kwargs):
            if cmd[:3] == ["gh", "pr", "view"]:
                return completed(json.dumps(info))
            if cmd[:3] == ["gh", "pr", "checks"]:
                return completed(json.dumps([
                    {"name": "REPLACE_WITH_REAL_GITHUB_CHECK_NAME", "bucket": "fail"},
                ]))
            raise AssertionError(f"unexpected subprocess call: {cmd}")

        with (
            patch.object(self.controller, "prepare", return_value=(self.wt, "branch")),
            patch.object(engine, "run", side_effect=fake_run),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(2, self.controller.process(follow=False))
        self.assertEqual("STOPPED", entry["stage"])
        self.assertEqual("SUCCEEDED", entry["execution"]["status"])
        last = entry["last_step_result"]
        self.assertEqual(
            ("SUCCEEDED", "BLOCKED", "REQUIRED_CI_FAILED"),
            (last["execution_status"], last["functional_outcome"], last["verdict"]),
        )

    def test_next_pr_dependency_and_completion(self):
        self.assertEqual("PR-001", self.controller.next_pr()["id"])
        self.controller.entry("PR-001")["stage"] = "DONE"
        self.assertEqual("PR-002", self.controller.next_pr()["id"])
        self.controller.entry("PR-002")["stage"] = "DONE"
        self.assertIsNone(self.controller.next_pr())
        self.controller.entry("PR-001")["stage"] = "CODE"
        self.controller.config["prs"] = [self.controller.config["prs"][1]]
        self.controller.entry("PR-002")["stage"] = "PLAN"
        with self.assertRaisesRegex(engine.StopWorkflow, "DEPENDENCY_NOT_DONE"):
            self.controller.next_pr()

    def test_dispatch_all_stages(self):
        with patch.object(self.controller, "prepare", return_value=(self.wt, "branch")):
            for stage, method in [("PLAN", "plan"), ("CODE", "_coding"), ("VERIFY", "verify"),
                                  ("PUBLISH", "publish"), ("WAIT_CI", "wait_ci"),
                                  ("REVIEW", "review"), ("WAIT_MERGE", "wait_merge")]:
                with self.subTest(stage=stage), patch.object(self.controller, method) as mocked:
                    self.controller.entry(self.pid)["stage"] = stage
                    if stage == "CODE":
                        self.controller._persist_handoff(self.pid, "plan.md", VALID_PLAN.encode("utf-8"))
                    self.controller.advance(self.pr)
                    mocked.assert_called_once()
            self.controller.entry(self.pid)["stage"] = "FIXUP"
            with self.assertRaisesRegex(engine.StopWorkflow, "LEGACY_FIXUP_REQUIRES_REPLAN"):
                self.controller.advance(self.pr)
            self.controller.entry(self.pid)["stage"] = "REPLAN"
            with patch.object(self.controller, "replan") as replanner:
                self.controller.advance(self.pr)
            replanner.assert_called_once()
            self.controller.entry(self.pid)["stage"] = "CODE_FIXUP"
            self.controller.entry(self.pid)["fixups"] = 1
            self.controller.entry(self.pid)["active_plan"] = "plan-fixup-1.md"
            self.controller._persist_handoff(self.pid, "plan-fixup-1.md", VALID_PLAN.encode("utf-8"))
            self.controller._persist_handoff(self.pid, "feedback-1.json", b'{"findings":[{"id":"F1"}]}')
            with (patch.object(self.controller, "_coding") as coder,
                  patch.object(engine, "modified_paths", return_value={"src/file.py"}) as changed):
                self.controller.advance(self.pr)
            coder.assert_called_once()
            changed.assert_called_once_with(self.wt, self.controller.config["base_branch"])
            self.assertEqual("VERIFY", self.controller.entry(self.pid)["stage"])
            for stage in ("DONE", "STOPPED"):
                self.controller.entry(self.pid)["stage"] = stage
                self.assertFalse(self.controller.advance(self.pr))
            self.controller.entry(self.pid)["stage"] = "UNKNOWN"
            with self.assertRaisesRegex(engine.StopWorkflow, "UNKNOWN_STAGE"):
                self.controller.advance(self.pr)

    def test_process_success_stop_and_wait(self):
        with patch.object(self.controller, "next_pr", return_value=None):
            self.assertEqual(0, self.controller.process())
        self.controller.entry(self.pid)["stage"] = "STOPPED"
        with patch.object(self.controller, "next_pr", return_value=self.pr):
            self.assertEqual(2, self.controller.process())
        self.controller.entry(self.pid)["stage"] = "PLAN"
        with (patch.object(self.controller, "next_pr", return_value=self.pr),
              patch.object(self.controller, "advance", side_effect=engine.StopWorkflow("blocked"))):
            self.assertEqual(2, self.controller.process())
        self.assertEqual("STOPPED", self.controller.entry(self.pid)["stage"])
        self.controller.entry(self.pid)["stage"] = "WAIT_MERGE"
        with (patch.object(self.controller, "next_pr", return_value=self.pr),
              patch.object(self.controller, "advance", return_value=False)):
            self.assertEqual(3, self.controller.process(follow=False))
            with patch.object(engine.time, "sleep"), patch.object(engine.time, "monotonic", side_effect=[0.0, 600.0]):
                self.assertEqual(3, self.controller.process(follow=True, max_wait_minutes=1))


class ValidationEdges(unittest.TestCase):
    def test_roadmap_invalid_fields(self):
        src = parse_roadmap(SAMPLE.read_text())
        cases = [
            ("version", 3), ("prs", []), ("base_branch", "../bad"), ("merge_mode", "skip"),
            ("command_timeout_seconds", 0), ("required_checks", [5]),
        ]
        for key, value in cases:
            with self.subTest(key=key):
                bad = dict(src, **{key: value})
                with self.assertRaises(engine.StopWorkflow):
                    engine.validate_roadmap(bad)
        cases = [
            ("id", "bad id"), ("title", ""), ("goal", ""), ("acceptance", []),
            ("allowed_paths", ["../escapes"]), ("checks", [""]), ("depends_on", ["missing"]),
        ]
        for key, value in cases:
            with self.subTest(key=key):
                bad = json.loads(json.dumps(src))
                bad["prs"][0][key] = value
                with self.assertRaises(engine.StopWorkflow):
                    engine.validate_roadmap(bad)

    def test_plan_review_and_pi_error_edges(self):
        for plan in ({}, {"status": "READY"}, {"status": "READY", "plan_markdown": "x" * 310}):
            with self.assertRaises(engine.StopWorkflow):
                engine.validate_plan(plan)
        for review in ({}, {"verdict": "PASS", "plan_markdown": VALID_PLAN, "summary": "fine"},
                       {"verdict": "STOP", "plan_markdown": "", "summary": "blocked"},
                       {"verdict": "CHANGES_REQUIRED", "plan_markdown": "", "summary": "bug"}):
            with self.assertRaises(engine.StopWorkflow):
                engine.validate_review(review)
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "events"
            p.write_text("invalid-json\n")
            with self.assertRaisesRegex(engine.StopWorkflow, "PI_INVALID_JSONL"):
                engine.check_pi_events(p)
            # A message arriving after settlement is a distinct protocol error.
            settled = {"type": "agent_settled", "aborted": False}
            failed_message = {"type": "message_end", "message": {"role": "assistant", "stopReason": "error"}}
            p.write_text('\n'.join(map(json.dumps, (settled, failed_message))))
            with self.assertRaisesRegex(engine.StopWorkflow, "PI_MESSAGE_AFTER_SETTLED"):
                engine.check_pi_events(p)
            # In-order but unsuccessful assistant completion remains invalid.
            p.write_text('\n'.join(map(json.dumps, (failed_message, settled))))
            with self.assertRaisesRegex(engine.StopWorkflow, "PI_INCOMPLETE: ASSISTANT_NOT_SUCCESSFUL"):
                engine.check_pi_events(p)

    def test_run_paths_and_require_clean(self):
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d)
            with patch.object(engine.subprocess, "run", return_value=completed("ok")):
                result = engine.run(["cmd"], folder, output_base=folder / "artifacts" / "check")
                self.assertEqual("ok", result.stdout)
                self.assertEqual("ok", (folder / "artifacts" / "check.stdout").read_text())
            with patch.object(engine.subprocess, "run", return_value=completed(returncode=3, stderr="oops")):
                with self.assertRaisesRegex(engine.StopWorkflow, "COMMAND_FAILED"):
                    engine.run(["cmd"], folder)
            with patch.object(engine, "git", return_value=" M src/x.py"):
                with self.assertRaisesRegex(engine.StopWorkflow, "WORKTREE_NOT_CLEAN"):
                    engine.require_clean(folder)
            with patch.object(engine, "git", return_value=""):
                engine.require_clean(folder)
            with patch.object(engine, "git", side_effect=["src/head.py", "src/worktree.py", "src/staged.py", "src/untracked.py"]):
                changed = engine.modified_paths(folder, "main")
            self.assertEqual(4, len(changed))
            with engine.single_runner(folder / "lock-folder"):
                with self.assertRaisesRegex(engine.StopWorkflow, "ANOTHER_RUNNER_ACTIVE"):
                    with engine.single_runner(folder / "lock-folder"):
                        pass


if __name__ == "__main__":
    unittest.main()
