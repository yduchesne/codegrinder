"""End-to-end controller contract tests with fake agents and Git/GitHub boundaries.

These use the real roadmap/state machine; only process and external Git/GitHub
interactions are mocked. No real Codex, Pi, git push, or network is used.
"""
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

from codegrinder import engine, verification_prompts
from codegrinder.coding_reports import persist_report, report_path
from codegrinder.interfaces import CodingResult, CodingTask, StructuredTask, WorkflowContext

SAMPLE = Path(__file__).resolve().parents[1] / "examples" / "roadmap.v2.md"
VALID_PLAN = (
    "## Scope\n" + "Prepared implementation plan. " * 18
    + "\n## Steps\n## Tests\n## Decision Matrix\n## Stop Conditions"
)
REVIEW_PLAN = VALID_PLAN + "\nSimulated defect in src/file.py. Fix the simulated defect."


class FakePlanner:
    def __init__(self):
        self.calls: list[StructuredTask] = []

    def identity(self) -> dict[str, str]:
        return {"adapter": "fake-planner"}

    def execute(self, task: StructuredTask) -> dict:
        self.calls.append(task)
        return {"status": "READY", "plan_markdown": VALID_PLAN}


class FakeCoder:
    def __init__(self):
        self.calls: list[CodingTask] = []

    def identity(self) -> dict[str, str]:
        return {"adapter": "fake-coder"}

    def execute(self, task: CodingTask) -> CodingResult:
        self.calls.append(task)
        path = task.worktree / "src" / "file.py"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"# {task.pr_id}, {task.phase}, fixup {task.fixup_number}\n")
        if task.on_progress:
            from codegrinder.interfaces import CodingProgress
            task.on_progress(CodingProgress(task.pr_id, task.phase, 1, 0.0, "tool_finished", "edit"))
        report = report_path(
            task.artifacts, phase=task.phase,
            fixup_number=task.fixup_number, attempt_id=task.attempt_id,
        )
        text = f"Final implementation report for {task.pr_id}: phase={task.phase}, revision={task.fixup_number}"
        digest = persist_report(report, text)
        return CodingResult(
            task.pr_id, task.phase, "fake", "fake-model", "COMPLETED",
            0, 0.0, 4, 1, 0, None, "", "", "", task.attempt_id or None,
            str(report), digest,
        )


class FakeReviewer:
    def __init__(self, first_review_requires_changes: bool = True, failures_for_first_pr: int = 1):
        self.calls: list[StructuredTask] = []
        self.first_review_requires_changes = first_review_requires_changes
        self.failures_for_first_pr = failures_for_first_pr

    def identity(self) -> dict[str, str]:
        return {"adapter": "fake-reviewer"}

    def execute(self, task: StructuredTask) -> dict:
        self.calls.append(task)
        if (self.first_review_requires_changes and task.pr_id == "PR-001"
                and task.phase.startswith("review-")
                and int(task.phase.removeprefix("review-")) < self.failures_for_first_pr):
            return {"verdict": "CHANGES_REQUIRED", "plan_markdown": REVIEW_PLAN,
                    "summary": "Review found a simulated defect",
                    "findings": [{"id": "F1", "severity": "high", "file": "src/file.py", "line": 12,
                    "description": "Simulated defect in src/file.py", "required_fix": "Fix the simulated defect"}]}
        return {"verdict": "PASS", "plan_markdown": "", "summary": "Accepted by fake reviewer", "findings": []}


def completed(args, output="", returncode=0):
    return subprocess.CompletedProcess(args, returncode, output, "")


class TestSimulatedRoadmap(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.repo = root / "repo"
        self.repo.mkdir()
        (self.repo / ".git").mkdir()
        self.roadmap = root / "roadmap.md"
        self.roadmap.write_text(SAMPLE.read_text())
        self.guide = root / "authoring-guide.md"
        self.guide.write_text("Guide for the fake planner")
        self.state = root / "state"
        self.planner = FakePlanner()
        self.coder = FakeCoder()
        self.reviewer = FakeReviewer()
        self.controller = engine.DefaultOrchestrator(
            WorkflowContext(self.repo, self.roadmap, self.state, self.guide,
                            prompt_directory=self.repo / ".codegrinder/prompts"),
            planner=self.planner, coder=self.coder, reviewer=self.reviewer,
        )
        self.sha_versions = {"PR-001": 0, "PR-002": 0}
        self.repos_by_number = {1: "PR-001", 2: "PR-002"}
        self.merged = {"PR-001": True, "PR-002": True}
        self.published: list[str] = []
        self.remote_heads: dict[str, str] = {}
        self.created_prs: set[str] = set()
        self.operations: list[tuple[str, str]] = []

    def prepare(self, pid: str):
        wt = self.state / "worktrees" / pid
        wt.mkdir(parents=True, exist_ok=True)
        return wt, f"prflow/{pid}"

    def sha(self, pid, version=None):
        value = self.sha_versions[pid] if version is None else version
        return hashlib.sha1(f"{pid}:{value}".encode(), usedforsecurity=False).hexdigest()

    def mock_git(self, cwd, *args, **kwargs):
        pid = Path(cwd).name
        if args[:3] == ("diff", "--cached", "--name-only"):
            return "src/file.py"
        if args[:2] == ("diff", "--name-only"):
            return "src/file.py"
        if args[:2] == ("rev-parse", "HEAD"):
            return self.sha(pid)
        if args == ("branch", "--show-current"):
            return f"prflow/{pid}"
        if args[:2] == ("remote", "get-url"):
            return "https://example.invalid/owner/repo.git"
        if args == ("write-tree",) or args == ("rev-parse", "HEAD^{tree}"):
            return "f" * 40
        if args[:4] == ("rev-list", "--parents", "-n", "1"):
            return f"{self.sha(pid)} {self.sha(pid, self.sha_versions[pid] - 1)}"
        if args[:3] == ("ls-remote", "--heads", "origin"):
            remote = self.remote_heads.get(pid)
            return f"{remote}\trefs/heads/prflow/{pid}" if remote else ""
        if args[:2] == ("commit", "-m"):
            self.sha_versions[pid] += 1
            self.operations.append(("commit", pid))
        if args[:2] == ("push", "--set-upstream"):
            self.published.append(pid)
            self.remote_heads[pid] = self.sha(pid)
        return ""

    def mock_run(self, command, cwd, **kwargs):
        if command[:2] == ["bash", "-lc"]:
            self.operations.append(("verify", Path(cwd).name))
            return completed(command)
        if command[:3] == ["gh", "pr", "list"]:
            branch = command[command.index("--head") + 1]
            pid = branch.removeprefix("prflow/")
            number = 1 if pid == "PR-001" else 2
            if pid not in self.created_prs:
                return completed(command, "[]")
            return completed(command, json.dumps([{
                "number": number, "url": f"https://example.invalid/owner/repo/pull/{number}",
                "headRefOid": self.remote_heads[pid], "baseRefName": "main",
                "headRefName": branch, "state": "OPEN", "isCrossRepository": False,
            }]))
        if command[:3] == ["gh", "pr", "create"]:
            pid = command[command.index("--head") + 1].removeprefix("prflow/")
            if pid in self.created_prs:
                raise AssertionError("duplicate PR create")
            self.created_prs.add(pid)
            return completed(command)
        if command[:3] == ["gh", "pr", "view"]:
            pid = self.repos_by_number[int(command[3])]
            return completed(command, json.dumps({
                "state": "MERGED" if self.merged[pid] else "OPEN",
                "mergedAt": "2026-11-16T20:00:00Z" if self.merged[pid] else None,
                "headRefOid": self.sha(pid),
                "baseRefName": "main", "mergeCommit": {"oid": f"merged-{pid}"},
                "autoMergeRequest": None, "number": int(command[3]),
                "url": f"https://example.invalid/owner/repo/pull/{command[3]}",
                "headRefName": f"prflow/{pid}", "isCrossRepository": False,
            }))
        if command[:2] == ["gh", "api"] and "/actions/runs?" in command[-1]:
            return completed(command, json.dumps({"workflow_runs": [], "total_count": 0}))
        if command[:3] == ["gh", "pr", "checks"]:
            return completed(command, json.dumps([
                {"name": "REPLACE_WITH_REAL_GITHUB_CHECK_NAME", "bucket": "pass"}
            ]))
        raise AssertionError(f"Unexpected subprocess call: {command!r}")

    def test_one_based_routing_escalates_code_and_recovers_frozen_identity(self):
        from dataclasses import replace
        from codegrinder.recovery_runner import RecoveryCoordinator

        pi = {"adapter": "pi", "provider": "deepseek",
              "model": "deepseek-flash", "reasoning_effort": "high"}
        codex = {"adapter": "codex", "model": "gpt-6-sol",
                 "reasoning_effort": "high"}
        self.controller.attempt_routes = {
            "plan": {"default": codex, "overrides": []},
            "code": {"default": pi, "overrides": [
                {"from_attempt": 2, "identity": codex}
            ]},
            "review": {"default": codex, "overrides": []},
        }
        self.controller.routing_active = True

        class RoutedCoder(FakeCoder):
            def __init__(self, spec):
                super().__init__()
                self.spec = spec

            def identity(self):
                return dict(self.spec)

            def execute(self, task):
                result = super().execute(task)
                return replace(result, adapter=self.spec["adapter"],
                               model=self.spec["model"])

        pi_coder, codex_coder = RoutedCoder(pi), RoutedCoder(codex)

        def adapter_for(step, identity):
            if step == "plan":
                return self.planner
            if step == "review":
                return self.reviewer
            return codex_coder if identity["adapter"] == "codex" else pi_coder

        with (
            patch.object(self.controller, "prepare", side_effect=self.prepare),
            patch.object(self.controller, "_preflight_selected"),
            patch.object(engine, "make_adapter", side_effect=adapter_for),
            patch.object(engine, "git", side_effect=self.mock_git),
            patch.object(engine, "modified_paths", return_value={"src/file.py"}),
            patch.object(engine, "require_clean"),
            patch.object(engine, "run", side_effect=self.mock_run),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(0, self.controller.process(follow=False))

        self.assertEqual(["PR-001", "PR-002"],
                         [task.pr_id for task in pi_coder.calls])
        self.assertEqual(["PR-001"], [task.pr_id for task in codex_coder.calls])
        first = self.controller.entry("PR-001")
        coding = [x for x in first["step_attempt_admissions"] if x["step"] == "code"]
        self.assertEqual([1, 2], [x["number"] for x in coding])
        self.assertEqual(["pi", "codex"],
                         [x["selected_adapter"]["adapter"] for x in coding])
        self.assertEqual([None, 2], [x["from_attempt"] for x in coding])
        old = json.loads(self.controller._attempt_path(
            "PR-001", coding[-1]["attempt_id"],
        ).read_text())
        self.assertEqual(codex, old["selected_adapter"])
        self.assertEqual("CODE_FIXUP", old["stage"])
        self.assertEqual(2, old["matched_from_attempt"])
        self.assertEqual("codex", RecoveryCoordinator(self.controller)
                         .completed_coding("PR-001", old).adapter)
        second = self.controller.entry("PR-002")
        next_code = [x for x in second["step_attempt_admissions"]
                     if x["step"] == "code"]
        self.assertEqual([1], [x["number"] for x in next_code])
        self.assertEqual("pi", next_code[0]["selected_adapter"]["adapter"])

    def test_routed_preflight_failure_does_not_consume_attempt(self):
        codex = {"adapter": "codex", "model": "gpt-6-sol",
                 "reasoning_effort": "high"}
        pi = {"adapter": "pi", "provider": "deepseek",
              "model": "deepseek-flash", "reasoning_effort": "high"}
        self.controller.attempt_routes = {
            "plan": {"default": codex, "overrides": [
                {"from_attempt": 1, "identity": codex}
            ]},
            "code": {"default": pi, "overrides": []},
            "review": {"default": codex, "overrides": []},
        }
        self.controller.routing_active = True
        with (
            patch.object(self.controller, "prepare", side_effect=self.prepare),
            patch.object(self.controller, "_preflight_selected",
                         side_effect=engine.StopWorkflow("MODEL_PROBE_FAILED")),
            patch.object(engine, "make_adapter", return_value=self.planner),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(2, self.controller.process(follow=False))
        item = self.controller.entry("PR-001")
        self.assertEqual(0, item["step_attempt_counts"]["plan"])
        self.assertEqual([], item["step_attempt_admissions"])
        self.assertEqual([], self.planner.calls)

    def test_complete_two_pr_roadmap_with_review_fixup(self):
        with (
            patch.object(self.controller, "prepare", side_effect=self.prepare),
            patch.object(engine, "git", side_effect=self.mock_git),
            patch.object(engine, "modified_paths", return_value={"src/file.py"}),
            patch.object(engine, "require_clean"),
            patch.object(engine, "run", side_effect=self.mock_run),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            result = self.controller.process(follow=False)
        self.assertEqual(0, result)
        self.assertEqual(
            [("PR-001", "plan"), ("PR-001", "replan-1"), ("PR-002", "plan")],
            [(t.pr_id, t.phase) for t in self.planner.calls],
        )
        self.assertIn("Simulated defect", self.planner.calls[1].prompt)
        self.assertIn("PREVIOUS PLAN", self.planner.calls[1].prompt)
        self.assertIn("Review found a simulated defect", self.planner.calls[1].prompt)
        self.assertIn("Fix the simulated defect", self.planner.calls[1].prompt)
        artifacts = self.controller.artifact("PR-001")
        replan_prompt = self.planner.calls[1].prompt
        current, _ = json.JSONDecoder().raw_decode(
            replan_prompt.split("CURRENT REVIEW/TEST OBSERVATIONS:\n", 1)[1],
        )
        self.assertEqual("Review found a simulated defect", current["summary"])
        self.assertEqual(REVIEW_PLAN + "\n", current["plan_markdown"])
        self.assertEqual("review-plan-1.md", current["review_plan"])
        self.assertIn("Provide a detailed plan for the fixes.", replan_prompt)
        self.assertNotIn("Provide a detailed plan for PR PR-001", replan_prompt)
        self.assertIn(str(artifacts / "plan-fixup-1.md"), replan_prompt)
        self.assertIn(str(self.guide), replan_prompt)
        self.assertEqual(REVIEW_PLAN + "\n", (artifacts / "review-plan-1.md").read_text())
        feedback = json.loads((artifacts / "feedback-1.json").read_text())
        self.assertEqual("review-plan-1.md", feedback["review_plan"])
        self.assertEqual([], feedback["findings"])
        self.assertEqual([{"id": "F1", "severity": "high", "file": "src/file.py", "line": 12,
                    "description": "Simulated defect in src/file.py", "required_fix": "Fix the simulated defect"}], feedback["review_findings"])
        self.assertEqual(feedback["review_findings"], current["review_findings"])
        self.assertNotIn("plan_markdown", feedback)
        operational_log = "\n".join(p.read_text() for p in (self.state / "logs" / "PR-001").glob("*.log"))
        self.assertIn("Found 1 issue to fix:", operational_log)
        self.assertIn("  - Simulated defect in src/file.py", operational_log)
        self.assertIn("The review found no issues.", operational_log)
        self.assertIn(str(artifacts / "review-plan-1.md"), self.reviewer.calls[0].prompt)
        self.assertNotIn("review-plan-2.md", {p.name for p in artifacts.iterdir()})
        # Structured findings may be provided as context, just as CI findings
        # are; the rejected review's proposed design must never reach coding
        # as an alternative to the approved revised plan.
        coding_prompt = self.coder.calls[1].prompt
        self.assertIn("Simulated defect in src/file.py", coding_prompt)
        self.assertIn("feedback below is context, not an alternative design authority", coding_prompt)
        self.assertNotIn(REVIEW_PLAN, coding_prompt)
        self.assertNotIn("Simulated defect in src/file.py. Fix the simulated defect.", coding_prompt)
        self.assertIn("FROZEN PLAN (plan-fixup-1.md):", coding_prompt)
        self.assertTrue((self.controller.artifact("PR-001") / "plan-fixup-1.md").exists())
        self.assertEqual(
            [("PR-001", "code", 0), ("PR-001", "fixup", 1), ("PR-002", "code", 0)],
            [(t.pr_id, t.phase, t.fixup_number) for t in self.coder.calls],
        )
        self.assertEqual(
            [("PR-001", "review-0"), ("PR-001", "review-1"), ("PR-002", "review-0")],
            [(t.pr_id, t.phase) for t in self.reviewer.calls],
        )
        self.assertEqual(["PR-001", "PR-001", "PR-002"], self.published)
        self.assertIn(
            "Final implementation report for PR-001: phase=code, revision=0",
            self.reviewer.calls[0].prompt,
        )
        self.assertIn(
            "Final implementation report for PR-001: phase=fixup, revision=1",
            self.reviewer.calls[1].prompt,
        )
        self.assertNotIn("phase=code, revision=0", self.reviewer.calls[1].prompt)
        self.assertIn("UNTRUSTED CODING AGENT FINAL REPORT", self.reviewer.calls[1].prompt)
        self.assertEqual("DONE", self.controller.entry("PR-001")["stage"])
        self.assertEqual("DONE", self.controller.entry("PR-002")["stage"])
        self.assertEqual(1, self.controller.entry("PR-001")["fixups"])
        results = self.controller.entry("PR-001")["step_results"]
        review_verdicts = [
            (item["execution_status"], item["functional_outcome"], item["verdict"])
            for item in results if item["stage"] == "REVIEW"
        ]
        self.assertEqual(
            [("SUCCEEDED", "NEGATIVE", "CHANGES_REQUIRED"), ("SUCCEEDED", "POSITIVE", "PASS")],
            review_verdicts,
        )
        self.assertTrue(any(
            item["stage"] == "VERIFY" and item["functional_outcome"] == "POSITIVE"
            and item["verdict"] == "CHECKS_PASSED" for item in results
        ))
        self.assertIsNone(self.controller.next_pr())
        transitions = [item["to"] for item in self.controller.entry("PR-001")["history"]]
        self.assertIn("REPLAN", transitions)
        self.assertIn("CODE_FIXUP", transitions)
        self.assertEqual(2, transitions.count("WAIT_CI"))
        self.assertLess(transitions.index("REVIEW"), transitions.index("WAIT_CI"))
        self.assertLess(transitions.index("REPLAN"), transitions.index("CODE_FIXUP"))
        self.assertEqual("DONE", transitions[-1])
        persisted = json.loads((self.state / "state.json").read_text())
        self.assertEqual("DONE", persisted["prs"]["PR-002"]["stage"])
        tasks = self.planner.calls + self.coder.calls + self.reviewer.calls
        seen = set()
        for task in tasks:
            item = task.prompt_input
            self.assertIsNotNone(item)
            self.assertNotIn(item.path, seen)
            seen.add(item.path)
            payload = Path(item.path).read_bytes()
            self.assertEqual(task.prompt.encode("utf-8"), payload)
            self.assertEqual(hashlib.sha256(payload).hexdigest(), item.sha256)
            self.assertEqual(len(payload), item.size_bytes)
            self.assertEqual(0o600, Path(item.path).stat().st_mode & 0o777)
            manifest_bytes = Path(item.manifest_path).read_bytes()
            self.assertEqual(hashlib.sha256(manifest_bytes).hexdigest(), item.manifest_sha256)
            self.assertEqual(0o600, Path(item.manifest_path).stat().st_mode & 0o777)
            manifest = json.loads(manifest_bytes)
            self.assertEqual(task.pr_id, manifest["pr_id"])
            self.assertEqual(task.attempt_id, manifest["attempt_id"])
            self.assertEqual(task.phase, manifest["phase"])
            self.assertEqual(item.sha256, manifest["prompt"]["sha256"])
            self.assertEqual(len(payload), manifest["prompt"]["size_bytes"])
            roles = {source["role"] for source in manifest["sources"]}
            self.assertTrue({"roadmap", "authoring_guide"} <= roles)
            example_sources = [source for source in manifest["sources"] if source["role"] == "structured_examples"]
            example_step = ("plan" if task.phase == "plan" else
                            "replan" if task.phase.startswith("replan-") else
                            "review" if task.phase.startswith("review-") else None)
            if example_step is not None:
                self.assertEqual(1, len(example_sources))
                self.assertTrue(example_sources[0]["path"].endswith("/prompt_examples/" + example_step + ".json"))
                self.assertIn("ILLUSTRATIVE STRUCTURED RESPONSE EXAMPLES — " + example_step.upper(), task.prompt)
            else:
                self.assertEqual([], example_sources)
                self.assertNotIn("ILLUSTRATIVE STRUCTURED RESPONSE EXAMPLES", task.prompt)
            if task.phase != "plan":
                self.assertIn("active_plan", roles)
            if task.phase == "fixup" or task.phase.startswith("replan-"):
                self.assertIn("current_feedback", roles)
            if task.phase == "replan-1":
                self.assertIn("review_plan", roles)
                supplemental = [source for source in manifest["sources"]
                                if source["role"] == "supplemental_template"]
                self.assertEqual(1, len(supplemental))
                self.assertTrue(supplemental[0]["path"].endswith("/plan/replan/general.prompt.txt"))
            if task.phase.startswith("review-"):
                self.assertIn("coding_report", roles)
                self.assertNotIn("hosted_ci", roles)  # New publications do not wait for CI before review.
                self.assertIn("HOSTED CI EVIDENCE", task.prompt)
            journal = json.loads(self.controller._attempt_path(task.pr_id, task.attempt_id).read_text())
            self.assertEqual(item.sha256, journal["prompt_input"]["sha256"])
            self.assertEqual(1, journal["prompt_provenance_version"])
            if task.phase == "plan" or task.phase.startswith(("replan-", "review-")):
                response = journal["structured_response"]
                step = "review" if task.phase.startswith("review-") else "plan"
                self.assertEqual(task.artifacts.parent.name, step + "-attempts")
                self.assertEqual(task.attempt_id, task.artifacts.name)
                self.assertEqual(task.phase, response["phase"])
                raw = (task.artifacts / "response.json").read_bytes()
                self.assertEqual(hashlib.sha256(raw).hexdigest(), response["pin"]["sha256"])
                self.assertEqual(len(raw), response["pin"]["size_bytes"])
                self.assertEqual(0o600, (task.artifacts / "response.json").stat().st_mode & 0o777)
            for source in manifest["sources"]:
                if source["role"] not in {"check_stdout", "check_stderr"}:
                    self.assertEqual(hashlib.sha256(Path(source["path"]).read_bytes()).hexdigest(),
                                     source["sha256"])
        self.assertEqual(len(tasks), len(seen))
        entry = persisted["prs"]["PR-001"]
        for name in ("plan.md", "feedback-1.json", "review-plan-1.md", "plan-fixup-1.md"):
            raw = (self.controller.artifact("PR-001") / name).read_bytes()
            self.assertEqual(hashlib.sha256(raw).hexdigest(), entry["handoff_artifacts"][name]["sha256"])
        self.assertIn("prompt_bytes=", "\n".join(
            p.read_text() for p in (self.state / "logs" / "PR-001").glob("*.log")
        ))

    def test_prompts_selected_by_step_and_state_during_real_orchestration(self):
        from codegrinder import prompt_templates

        prompts = Path(self.temp.name) / "package-prompts"
        for name, body in {
            "plan/general.prompt.txt": (
                "GENERAL-{{STATE}}-{{STEP}}-{{PR_ID}}\n"
                "{{PATH_ROADMAP}}\n{{PATH_AUTHORING_GUIDE}}\n{{PATH_GENERATED_PLAN}}"
            ),
            "plan/replan/replan.prompt.txt": "ONLY-REPLAN-{{PR_ID}}-{{PATH_GENERATED_PLAN}}",
            "code/general.prompt.txt": "GENERAL-CODE-{{STATE}}",
            "code/code_fixup/override.prompt.txt": "ONLY-FIXUP-{{STATE}}",
            "review/general.prompt.txt": "GENERAL-REVIEW-{{STATE}}-{{PATH_GENERATED_PLAN}}",
        }.items():
            file = prompts / name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(body, encoding="utf-8")

        with (
            patch.object(prompt_templates, "PROMPT_ROOT", prompts),
            patch.object(self.controller, "prepare", side_effect=self.prepare),
            patch.object(engine, "git", side_effect=self.mock_git),
            patch.object(engine, "modified_paths", return_value={"src/file.py"}),
            patch.object(engine, "require_clean"),
            patch.object(engine, "run", side_effect=self.mock_run),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(0, self.controller.process(follow=False))

        initial = self.planner.calls[0].prompt
        revised = self.planner.calls[1].prompt
        self.assertIn("GENERAL-PLAN-plan-PR-001", initial)
        self.assertIn(str(self.roadmap.resolve()), initial)
        self.assertIn(str(self.guide.resolve()), initial)
        self.assertIn(str(self.state / "artifacts" / "PR-001" / "plan.md"), initial)
        self.assertIn("ONLY-REPLAN-PR-001-", revised)
        self.assertIn(str(self.state / "artifacts" / "PR-001" / "plan-fixup-1.md"), revised)
        self.assertNotIn("GENERAL-", revised)
        self.assertIn("GENERAL-CODE-CODE", self.coder.calls[0].prompt)
        self.assertIn("ONLY-FIXUP-CODE_FIXUP", self.coder.calls[1].prompt)
        self.assertNotIn("GENERAL-CODE", self.coder.calls[1].prompt)
        self.assertIn("GENERAL-REVIEW-REVIEW-" + str(self.state / "artifacts" / "PR-001" / "review-plan-1.md"),
                      self.reviewer.calls[0].prompt)
        self.assertIn("INDEPENDENT READ-ONLY REVIEWER", self.reviewer.calls[0].prompt)
        self.assertIn("ILLUSTRATIVE STRUCTURED RESPONSE EXAMPLES — PLAN", initial)
        self.assertIn("ILLUSTRATIVE STRUCTURED RESPONSE EXAMPLES — REPLAN", revised)
        self.assertIn("ILLUSTRATIVE STRUCTURED RESPONSE EXAMPLES — REVIEW", self.reviewer.calls[0].prompt)
        self.assertNotIn("ILLUSTRATIVE STRUCTURED RESPONSE EXAMPLES", self.coder.calls[0].prompt)
        # Project/package supplemental overrides cannot suppress the core
        # verification script contract or change ownership of file edits.
        for task in self.planner.calls:
            self.assertIn(verification_prompts.CONTRACT, task.prompt)
            self.assertIn(verification_prompts.READ_ONLY, task.prompt)
            self.assertIn(verification_prompts.PLANNING, task.prompt)
            self.assertNotIn(verification_prompts.CODING, task.prompt)
        for task in self.coder.calls:
            self.assertIn(verification_prompts.CONTRACT, task.prompt)
            self.assertIn(verification_prompts.CODING, task.prompt)
            self.assertNotIn(verification_prompts.READ_ONLY, task.prompt)
        self.assertTrue(any(task.phase == "fixup" for task in self.coder.calls))

    def test_cumulative_templates_reach_agent_and_provenance(self):
        from dataclasses import replace
        from codegrinder import prompt_templates

        project = self.repo / ".codegrinder/prompts"
        local = self.state / "prompts"
        package = Path(self.temp.name) / "package-prompts"
        for root, name, text in (
            (project, "plan/plan/project.prompt.txt", "<#\n# prompt-order: 20\n#>\nPROJECT-PLAN"),
            (project, "plan/general.prompt.txt", "PROJECT-GENERAL"),
            (local, "plan/general.prompt.txt", "<#\n# prompt-order: 10\n#>\nSTATE-GENERAL"),
            (package, "plan/general.prompt.txt", "<#\n# invalid-instruction: secret\n#>\nPACKAGE-GENERAL"),
            (package, "plan/unique.prompt.txt", "<#\n# prompt-order: -20\n# hidden {{UNKNOWN}}\n#>\nPACKAGE-UNIQUE"),
        ):
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        self.controller.context = replace(self.controller.context, prompt_lookup="cumulative")
        pr = self.controller.config["prs"][0]
        with (
            patch.object(prompt_templates, "PROMPT_ROOT", package),
            patch.object(self.controller, "prepare", side_effect=self.prepare),
            patch.object(engine, "require_clean"),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.controller.advance(pr)
        task = self.planner.calls[0]
        actual, marker, examples = task.prompt.partition("\n\nILLUSTRATIVE STRUCTURED RESPONSE EXAMPLES — PLAN")
        self.assertTrue(actual.endswith("PACKAGE-UNIQUE\n\nSTATE-GENERAL\n\nPROJECT-PLAN"))
        self.assertTrue(marker)
        self.assertIn("plan-ready", examples)
        self.assertNotIn("prompt-order:", task.prompt)
        self.assertNotIn("hidden {{UNKNOWN}}", task.prompt)
        self.assertNotIn("PROJECT-GENERAL", task.prompt)
        self.assertNotIn("PACKAGE-GENERAL", task.prompt)
        manifest = json.loads(Path(task.prompt_input.manifest_path).read_text())
        sources = [entry for entry in manifest["sources"] if entry["role"] == "supplemental_template"]
        self.assertEqual([str(package / "plan/unique.prompt.txt"),
                          str(local / "plan/general.prompt.txt"),
                          str(project / "plan/plan/project.prompt.txt")],
                         [entry["path"] for entry in sources])
        for entry in sources:
            raw = Path(entry["path"]).read_bytes()
            self.assertEqual(hashlib.sha256(raw).hexdigest(), entry["sha256"])
            self.assertEqual(len(raw), entry["size_bytes"])

    def test_invalid_supplemental_prompt_blocks_agent_execution(self):
        from codegrinder import prompt_templates

        prompts = Path(self.temp.name) / "invalid-prompts"
        prompt_file = prompts / "plan" / "general.prompt.txt"
        prompt_file.parent.mkdir(parents=True)
        prompt_file.write_text("Do {{SOMETHING_UNDEFINED}}", encoding="utf-8")
        with (
            patch.object(prompt_templates, "PROMPT_ROOT", prompts),
            patch.object(self.controller, "prepare", side_effect=self.prepare),
            patch.object(engine, "require_clean"),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(2, self.controller.process(follow=False))
        self.assertEqual("STOPPED", self.controller.entry("PR-001")["stage"])
        self.assertIn("PROMPT_UNKNOWN_VARIABLE", self.controller.entry("PR-001")["stopped_reason"])
        self.assertEqual([], self.planner.calls)

    def test_missing_planner_command_is_execution_failure_not_negative_plan(self):
        with (
            patch.object(self.controller, "prepare", side_effect=self.prepare),
            patch.object(self.planner, "execute", side_effect=FileNotFoundError("codex")),
            patch.object(engine, "require_clean"),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(2, self.controller.process(follow=False))
        entry = self.controller.entry("PR-001")
        self.assertEqual("STOPPED", entry["stage"])
        result = entry["last_step_result"]
        self.assertEqual("FAILED", result["execution_status"])
        self.assertIsNone(result["functional_outcome"])
        self.assertEqual("ENVIRONMENT", result["failure_category"])
        self.assertEqual("COMMAND_NOT_FOUND", result["error_code"])
        self.assertEqual("FAILED", entry["execution"]["status"])
        self.assertEqual(0, len(self.coder.calls))

    def test_core_prompts_require_local_checks_before_each_coding_handoff(self):
        with (
            patch.object(self.controller, "prepare", side_effect=self.prepare),
            patch.object(engine, "git", side_effect=self.mock_git),
            patch.object(engine, "modified_paths", return_value={"src/file.py"}),
            patch.object(engine, "require_clean"),
            patch.object(engine, "run", side_effect=self.mock_run),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(0, self.controller.process(follow=False))
        for task in self.planner.calls:
            self.assertIn("mandatory", task.prompt.lower())
            self.assertIn("coverage", task.prompt.lower())
            self.assertIn("same-invocation", task.prompt)
        self.assertTrue(any(task.phase == "fixup" for task in self.coder.calls))
        for task in self.coder.calls:
            pr = next(p for p in self.controller.config["prs"] if p["id"] == task.pr_id)
            self.assertIn(json.dumps(pr["checks"], indent=2), task.prompt)
            self.assertIn("SAME coding invocation", task.prompt)
            self.assertIn("coverage threshold is met", task.prompt)
            self.assertIn("Never lower thresholds", task.prompt)
            self.assertIn("independently", task.prompt)
        # A coding claim cannot replace VERIFY: each initial/fixup coding
        # invocation is followed by the actual orchestrator check commands.
        self.assertEqual(sum(len(next(p for p in self.controller.config["prs"] if p["id"] == t.pr_id)["checks"])
                             for t in self.coder.calls),
                         sum(op[0] == "verify" for op in self.operations))

    def test_verify_infrastructure_and_ambiguous_checks_never_start_replan(self):
        for rc, stderr, category, code in (
            (127, "bash: uv: command not found", "ENVIRONMENT", "VERIFY_ENVIRONMENT_FAILURE"),
            (1, "No space left on device", "ENVIRONMENT", "VERIFY_ENVIRONMENT_FAILURE"),
            (2, "Unexpected test harness output", "PROTOCOL", "VERIFY_CHECK_UNCLASSIFIED"),
        ):
            with self.subTest(rc=rc, stderr=stderr):
                self.setUp()
                def fake_run(command, cwd, **kwargs):
                    if command[:2] == ["bash", "-lc"]:
                        return subprocess.CompletedProcess(command, rc, "", stderr)
                    return self.mock_run(command, cwd, **kwargs)
                with (
                    patch.object(self.controller, "prepare", side_effect=self.prepare),
                    patch.object(engine, "git", side_effect=self.mock_git),
                    patch.object(engine, "modified_paths", return_value={"src/file.py"}),
                    patch.object(engine, "require_clean"),
                    patch.object(engine, "run", side_effect=fake_run),
                    contextlib.redirect_stdout(io.StringIO()),
                    contextlib.redirect_stderr(io.StringIO()),
                ):
                    self.assertEqual(2, self.controller.process(follow=False))
                entry = self.controller.entry("PR-001")
                self.assertEqual("STOPPED", entry["stage"])
                self.assertEqual(0, entry["fixups"])
                result = entry["last_step_result"]
                self.assertEqual("VERIFY", result["stage"])
                self.assertEqual("FAILED", result["execution_status"])
                self.assertIsNone(result["functional_outcome"])
                self.assertEqual(category, result["failure_category"])
                self.assertEqual(code, result["error_code"])
                failure = entry["execution"]["verify_failure"]
                self.assertEqual({"index": 0, "exit_code": rc, "reason": code}, failure)
                check = self.controller.artifact("PR-001") / f"verify-{entry['execution']['id']}" / "check-0.json"
                evidence = json.loads(check.read_text())
                self.assertEqual(self.controller.config["prs"][0]["checks"][0], evidence["command"])
                self.assertEqual(rc, evidence["exit_code"])
                self.assertEqual([], self.reviewer.calls)

    def test_two_review_rejections_force_two_replans_before_next_pr(self):
        self.reviewer.failures_for_first_pr = 2
        from dataclasses import replace

        self.controller.context = replace(self.controller.context, reassessment_after_cycles=2)
        with (
            patch.object(self.controller, "prepare", side_effect=self.prepare),
            patch.object(engine, "git", side_effect=self.mock_git),
            patch.object(engine, "modified_paths", return_value={"src/file.py"}),
            patch.object(engine, "require_clean"),
            patch.object(engine, "run", side_effect=self.mock_run),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(0, self.controller.process(follow=False))
        self.assertEqual(
            [("PR-001", "plan"), ("PR-001", "replan-1"),
             ("PR-001", "replan-2"), ("PR-002", "plan")],
            [(task.pr_id, task.phase) for task in self.planner.calls],
        )
        self.assertEqual(
            [("PR-001", "code"), ("PR-001", "fixup"),
             ("PR-001", "fixup"), ("PR-002", "code")],
            [(task.pr_id, task.phase) for task in self.coder.calls],
        )
        self.assertEqual(
            [("PR-001", "review-0"), ("PR-001", "review-1"),
             ("PR-001", "review-2"), ("PR-002", "review-0")],
            [(task.pr_id, task.phase) for task in self.reviewer.calls],
        )
        entry = self.controller.entry("PR-001")
        self.assertEqual(2, entry["fixups"])
        for number in (1, 2):
            artifacts = self.controller.artifact("PR-001")
            self.assertTrue((artifacts / f"plan-fixup-{number}.md").is_file())
            feedback = json.loads((artifacts / f"feedback-{number}.json").read_text())
            self.assertEqual("codex_review", feedback["source"])
            self.assertEqual(f"review-plan-{number}.md", feedback["review_plan"])
            self.assertEqual(REVIEW_PLAN + "\n", (artifacts / feedback["review_plan"]).read_text())
            prompt = self.planner.calls[number].prompt
            self.assertIn("Simulated defect", prompt)
            history, _ = json.JSONDecoder().raw_decode(
                prompt.split("FEEDBACK HISTORY (prior cycles; compact index):\n", 1)[1],
            )
            self.assertEqual(list(range(1, number)), [item["revision"] for item in history])
            self.assertTrue(all("plan_markdown" not in item for item in history))
            current, _ = json.JSONDecoder().raw_decode(
                prompt.split("CURRENT REVIEW/TEST OBSERVATIONS:\n", 1)[1],
            )
            self.assertEqual(REVIEW_PLAN + "\n", current["plan_markdown"])
            self.assertEqual(number >= 2, "CONVERGENCE REASSESSMENT REQUIRED:" in prompt)
            self.assertIn("DEFECT-CLASS CLOSURE", prompt)
            self.assertIn("TEST ORACLE CONTRACT", self.coder.calls[number].prompt)
            if history:
                self.assertEqual("review-1:F1", history[0]["review_findings"][0]["reference"])
                self.assertIn("review-1:F1", self.reviewer.calls[number].prompt)
                self.assertEqual("Fix the simulated defect", history[0]["review_findings"][0]["required_fix"])
        self.assertEqual("DONE", self.controller.entry("PR-002")["stage"])
        logs = "\n".join(p.read_text() for p in (self.state / "logs" / "PR-001").glob("*.log"))
        self.assertIn("event=CONVERGENCE_REASSESSMENT", logs)
        self.assertIn("correction_cycle=2", logs)
        stages = [item["to"] for item in entry["history"]]
        self.assertEqual(2, stages.count("REPLAN"))
        self.assertEqual(2, stages.count("CODE_FIXUP"))

    def test_repeated_review_rejection_stops_before_next_pr(self):
        self.reviewer.failures_for_first_pr = 3
        with (
            patch.object(self.controller, "prepare", side_effect=self.prepare),
            patch.object(engine, "git", side_effect=self.mock_git),
            patch.object(engine, "modified_paths", return_value={"src/file.py"}),
            patch.object(engine, "require_clean"),
            patch.object(engine, "run", side_effect=self.mock_run),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(2, self.controller.process(follow=False))
        self.assertEqual("BLOCKED", self.controller.entry("PR-001")["stage"])
        self.assertIn("MAX_ATTEMPTS_REACHED", self.controller.entry("PR-001")["stopped_reason"])
        self.assertIn("step=plan", self.controller.entry("PR-001")["blocked_reason"])
        self.assertEqual({"plan": 3, "code": 3, "review": 3},
                         self.controller.entry("PR-001")["step_attempt_counts"])
        last_review = [
            result for result in self.controller.entry("PR-001")["step_results"]
            if result["stage"] == "REVIEW"
        ][-1]
        self.assertEqual(("SUCCEEDED", "NEGATIVE", "CHANGES_REQUIRED"),
                         (last_review["execution_status"], last_review["functional_outcome"],
                          last_review["verdict"]))
        self.assertEqual("SUCCEEDED", self.controller.entry("PR-001")["execution"]["status"])
        self.assertEqual(
            ["plan", "replan-1", "replan-2"],
            [task.phase for task in self.planner.calls],
        )
        self.assertEqual([], [task for task in self.coder.calls if task.pr_id == "PR-002"])

    def test_budget_counts_initial_and_correction_cycles_and_recovery_cannot_reset(self):
        self.reviewer.failures_for_first_pr = 3
        with (
            patch.object(self.controller, "prepare", side_effect=self.prepare),
            patch.object(engine, "git", side_effect=self.mock_git),
            patch.object(engine, "modified_paths", return_value={"src/file.py"}),
            patch.object(engine, "require_clean"),
            patch.object(engine, "run", side_effect=self.mock_run),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(2, self.controller.process(follow=False))
        entry = self.controller.entry("PR-001")
        self.assertEqual("BLOCKED", entry["stage"])
        self.assertEqual(3, len([
            a for a in entry["step_attempt_admissions"] if a["step"] == "plan"
        ]))
        self.assertEqual(3, len([
            a for a in entry["step_attempt_admissions"] if a["step"] == "review"
        ]))
        self.assertEqual(3, entry["step_attempt_counts"]["code"])
        self.assertEqual(2, entry["fixups"])
        self.assertEqual(3, len({
            a["attempt_id"] for a in entry["step_attempt_admissions"] if a["step"] == "plan"
        }))
        self.assertEqual("MAX_ATTEMPTS_REACHED", entry["blocked_reason"].split(":")[0])
        self.assertEqual(2, self.controller.process(follow=False))
        self.assertEqual(3, entry["step_attempt_counts"]["plan"])

    def test_code_budget_blocks_before_a_second_correction_round(self):
        self.controller.attempt_limits["code"] = 1
        self.reviewer.failures_for_first_pr = 1
        with (
            patch.object(self.controller, "prepare", side_effect=self.prepare),
            patch.object(engine, "git", side_effect=self.mock_git),
            patch.object(engine, "modified_paths", return_value={"src/file.py"}),
            patch.object(engine, "require_clean"),
            patch.object(engine, "run", side_effect=self.mock_run),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(2, self.controller.process(follow=False))
        entry = self.controller.entry("PR-001")
        self.assertEqual("BLOCKED", entry["stage"])
        self.assertIn("step=code", entry["blocked_reason"])
        self.assertEqual(0, entry["fixups"])
        self.assertEqual(["code"], [x.phase for x in self.coder.calls])
        self.assertEqual(["plan"], [x.phase for x in self.planner.calls])

    def test_review_budget_blocks_before_an_unreviewable_fixup(self):
        self.controller.attempt_limits["review"] = 1
        self.reviewer.failures_for_first_pr = 1
        with (
            patch.object(self.controller, "prepare", side_effect=self.prepare),
            patch.object(engine, "git", side_effect=self.mock_git),
            patch.object(engine, "modified_paths", return_value={"src/file.py"}),
            patch.object(engine, "require_clean"),
            patch.object(engine, "run", side_effect=self.mock_run),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(2, self.controller.process(follow=False))
        entry = self.controller.entry("PR-001")
        self.assertEqual("BLOCKED", entry["stage"])
        self.assertIn("step=review", entry["blocked_reason"])
        self.assertEqual(1, entry["step_attempt_counts"]["review"])
        self.assertEqual(0, entry["fixups"])

    def test_review_stop_is_blocked_outcome_not_execution_failure(self):
        def stop_review(task: StructuredTask) -> dict:
            self.reviewer.calls.append(task)
            return {"verdict": "STOP", "summary": "Manual decision required", "plan_markdown": "", "findings": []}

        with (
            patch.object(self.reviewer, "execute", side_effect=stop_review),
            patch.object(self.controller, "prepare", side_effect=self.prepare),
            patch.object(engine, "git", side_effect=self.mock_git),
            patch.object(engine, "modified_paths", return_value={"src/file.py"}),
            patch.object(engine, "require_clean"),
            patch.object(engine, "run", side_effect=self.mock_run),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(2, self.controller.process(follow=False))
        entry = self.controller.entry("PR-001")
        self.assertEqual("STOPPED", entry["stage"])
        self.assertEqual("SUCCEEDED", entry["execution"]["status"])
        result = entry["last_step_result"]
        self.assertEqual(("SUCCEEDED", "BLOCKED", "STOP"),
                         (result["execution_status"], result["functional_outcome"], result["verdict"]))
        self.assertIsNone(result["failure_category"])
        self.assertEqual([], [t for t in self.coder.calls if t.pr_id == "PR-002"])

    def test_replanning_blocked_stops_without_another_coding_invocation(self):
        def planner_with_blocked_revision(task: StructuredTask) -> dict:
            self.planner.calls.append(task)
            if task.phase == "replan-1":
                return {"status": "BLOCKED", "blocker": "review observations conflict"}
            return {"status": "READY", "plan_markdown": VALID_PLAN}

        with (
            patch.object(self.planner, "execute", side_effect=planner_with_blocked_revision),
            patch.object(self.controller, "prepare", side_effect=self.prepare),
            patch.object(engine, "git", side_effect=self.mock_git),
            patch.object(engine, "modified_paths", return_value={"src/file.py"}),
            patch.object(engine, "require_clean"),
            patch.object(engine, "run", side_effect=self.mock_run),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(2, self.controller.process(follow=False))
        self.assertEqual("STOPPED", self.controller.entry("PR-001")["stage"])
        self.assertEqual(
            [("PR-001", "code")],
            [(task.pr_id, task.phase) for task in self.coder.calls],
        )
        self.assertNotIn("PR-002", [task.pr_id for task in self.planner.calls])

    def test_resume_wait_for_merge_without_rerunning_agents(self):
        self.reviewer.first_review_requires_changes = False
        self.merged = {"PR-001": False, "PR-002": False}
        with (
            patch.object(self.controller, "prepare", side_effect=self.prepare),
            patch.object(engine, "git", side_effect=self.mock_git),
            patch.object(engine, "modified_paths", return_value={"src/file.py"}),
            patch.object(engine, "require_clean"),
            patch.object(engine, "run", side_effect=self.mock_run),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(3, self.controller.process(follow=False))
            self.assertEqual("WAIT_MERGE", self.controller.entry("PR-001")["stage"])
            self.assertEqual(1, len(self.planner.calls))
            self.assertEqual(1, len(self.coder.calls))
            self.assertEqual(1, len(self.reviewer.calls))
            self.merged["PR-001"] = True
            resumed = engine.DefaultOrchestrator(
                WorkflowContext(self.repo, self.roadmap, self.state, self.guide,
                            prompt_directory=self.repo / ".codegrinder/prompts"),
                planner=self.planner, coder=self.coder, reviewer=self.reviewer,
            )
            with patch.object(resumed, "prepare", side_effect=self.prepare):
                self.assertEqual(3, resumed.process(follow=False))
            self.assertEqual("DONE", resumed.entry("PR-001")["stage"])
            self.assertEqual("WAIT_MERGE", resumed.entry("PR-002")["stage"])
            self.assertEqual(2, len(self.planner.calls))
            self.assertEqual(2, len(self.coder.calls))
            self.assertEqual(2, len(self.reviewer.calls))

    def test_blocked_planner_stops_before_coding(self):
        def blocked(task):
            self.planner.calls.append(task)
            return {"status": "BLOCKED", "blocker": "missing acceptance contract"}

        with (
            patch.object(self.planner, "execute", side_effect=blocked),
            patch.object(self.controller, "prepare", side_effect=self.prepare),
            patch.object(engine, "require_clean"),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(2, self.controller.process(follow=False))
        self.assertEqual("STOPPED", self.controller.entry("PR-001")["stage"])
        self.assertEqual([], self.coder.calls)
        self.assertEqual([], self.reviewer.calls)
        last = self.controller.entry("PR-001")["last_step_result"]
        self.assertEqual(("SUCCEEDED", "BLOCKED", "BLOCKED"),
                         (last["execution_status"], last["functional_outcome"], last["verdict"]))
        self.assertEqual("SUCCEEDED", self.controller.entry("PR-001")["execution"]["status"])


if __name__ == "__main__":
    unittest.main()
