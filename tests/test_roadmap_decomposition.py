"""Real Git and deterministic agent tests for approved initial PLAN decomposition."""
from __future__ import annotations

import copy
import json
import subprocess
from unittest.mock import Mock, patch

import pytest

from codegrinder import engine, roadmap_amendment as amend, roadmap_decomposition as split, recovery_guidance
from codegrinder.interfaces import PreflightResult, WorkflowContext
from codegrinder.roadmap import parse_roadmap, roadmap_definition_sha256

PID = "PR-001"
PART = "PR-001-B"
HEAD = "a" * 40
BLOCK = "The two contracts require separate review."
PLAN = "## Scope\n" + "Precise and independently reviewable work. " * 16 + (
    "\n## Steps\n## Tests\n## Decision Matrix\n## Stop Conditions"
)
OLD = """# Example
version: 2
roadmap-revision: r1
base-branch: main
command-timeout-seconds: 60
merge-mode: auto
required-checks:
- quality

## PR-001: Combined subsystem

### Goal
Implement the contract and qualify the provider.

### Dependencies
- none

### Acceptance
- Establish the shared contract.
- Qualify the real provider.

### Allowed Paths
- src/**
- tests/**

### Checks
- python -m pytest
- bash scripts/runtime.sh

## PR-002: Integration

### Goal
Integrate the qualified provider.

### Dependencies
- PR-001

### Acceptance
- Integrate and retain provider qualification.

### Allowed Paths
- src/**
- tests/**

### Checks
- python -m pytest
- bash scripts/runtime.sh
"""
NEW = """# Example
version: 2
roadmap-revision: r2
base-branch: main
command-timeout-seconds: 60
merge-mode: auto
required-checks:
- quality

## PR-001: Shared contract

### Goal
Implement the shared contract; no provider effects.

### Dependencies
- none

### Acceptance
- Establish the shared contract.

### Allowed Paths
- src/**
- tests/**

### Checks
- python -m pytest

## PR-001-B: Provider

### Goal
Implement and qualify the real provider.

### Dependencies
- PR-001

### Acceptance
- Qualify the real provider.

### Allowed Paths
- src/**
- tests/**

### Checks
- python -m pytest
- bash scripts/runtime.sh

## PR-002: Integration

### Goal
Integrate the qualified provider.

### Dependencies
- PR-001-B

### Acceptance
- Integrate and retain provider qualification.

### Allowed Paths
- src/**
- tests/**

### Checks
- python -m pytest
- bash scripts/runtime.sh
"""


def approval(old=None, new=None):
    old = parse_roadmap(OLD) if old is None else old
    new = parse_roadmap(NEW) if new is None else new
    return {
        "version": 1, "pr_id": PID,
        "from_definition_sha256": roadmap_definition_sha256(old),
        "to_definition_sha256": roadmap_definition_sha256(new),
        "groups": [
            {"original": PID, "parts": [PID, PART],
             "goal_rationale": "Separate the contract from runtime implementation.",
             "acceptance_map": [
                 {"old": 1, "targets": [{"pr": PID, "acceptance": 1}], "rationale": "Retain the contract."},
                 {"old": 2, "targets": [{"pr": PART, "acceptance": 1}], "rationale": "Qualify in the provider PR."},
             ],
             "deferred_checks": [{"old": 2, "first_pr": PART, "reason": "Runtime script is introduced with provider."}]},
            {"original": "PR-002", "parts": ["PR-002"], "goal_rationale": "Preserve the integration contract.",
             "acceptance_map": [{"old": 1, "targets": [{"pr": "PR-002", "acceptance": 1}],
                                 "rationale": "Unchanged obligation."}], "deferred_checks": []},
        ],
    }


def encoded(value):
    return json.dumps(value).encode()


def stopped():
    return {"stage": "STOPPED", "stopped_reason": "PLANNING_BLOCKED: split required", "fixups": 0,
            "history": [{"from": "PLAN", "to": "STOPPED"}],
            "step_attempt_counts": {"plan": 1, "code": 0, "review": 0},
            "step_attempt_admissions": [{"stage": "PLAN"}], "step_results": [{"stage": "PLAN"}],
            "execution": {"stage": "PLAN", "status": "SUCCEEDED", "step_result": {
                "functional_outcome": "BLOCKED", "verdict": "BLOCKED", "execution_status": "SUCCEEDED",
            }}}


def test_complete_transfer_and_rejections():
    old, new = parse_roadmap(OLD), parse_roadmap(NEW)
    state = {"prs": {PID: stopped()}}
    good = approval(old, new)
    assert split.validate(old, new, state, PID, encoded(good)) == good
    for change, code in (
        (lambda m: m["groups"][0]["acceptance_map"].pop(), "ACCEPTANCE_TRANSFER_INCOMPLETE"),
        (lambda m: m["groups"][0]["acceptance_map"][0]["targets"][0].update(acceptance=99),
         "ACCEPTANCE_TARGET_INVALID"),
        (lambda m: m["groups"][0]["deferred_checks"].clear(), "CHECK_TRANSFER_INCOMPLETE"),
        (lambda m: m["groups"][0]["parts"].reverse(), "GROUP_INVALID"),
        (lambda m: m["groups"].pop(), "GROUPS_INCOMPLETE"),
        (lambda m: m.update(from_definition_sha256="a" * 64), "DEFINITION_MISMATCH"),
        (lambda m: m.update(version=True), "MANIFEST_INVALID"),
    ):
        bad = copy.deepcopy(good)
        change(bad)
        with pytest.raises(split.DecompositionError, match=code):
            split.validate(old, new, state, PID, encoded(bad))
    with pytest.raises(split.DecompositionError, match="MANIFEST_INVALID"):
        split.validate(old, new, state, PID, encoded(good).replace(b'"version": 1', b'"version": 1, "version": 1'))
    for change, code in (
        (lambda n: n["prs"][2].update(depends_on=[PID]), "DEPENDENCY_TRANSFER_INVALID"),
        (lambda n: n["prs"][1].update(depends_on=[]), "DEPENDENCY_TRANSFER_INVALID"),
        (lambda n: n["prs"][1]["allowed_paths"].append("other/**"), "SCOPE_EXPANDED"),
        (lambda n: n["prs"][1].update(status="DONE"), "SUFFIX_STATUS_INVALID"),
        (lambda n: n.update(required_checks=["different"]), "SHARED_CONTRACT_CHANGED"),
        (lambda n: n["prs"][2]["checks"].pop(), "CHECK_TRANSFER_INCOMPLETE"),
    ):
        bad = copy.deepcopy(new)
        change(bad)
        with pytest.raises(split.DecompositionError, match=code):
            split.validate(old, bad, state, PID, encoded(approval(old, bad)))
    for key, value in (("fixups", 1), ("published_head", HEAD), ("active_plan", "plan.md"),
                       ("step_attempt_counts", {"plan": 1, "code": 1, "review": 0})):
        changed = {"prs": {PID: {**stopped(), key: value}}}
        with pytest.raises(split.DecompositionError, match="INITIAL_PLAN_REQUIRED"):
            split.validate(old, new, changed, PID, encoded(good))
    with pytest.raises(split.DecompositionError, match="STARTED_SUFFIX"):
        split.validate(old, new, {"prs": {PID: stopped(), "PR-002": {"stage": "PLAN"}}}, PID, encoded(good))


def test_completed_prefix_and_established_check_cannot_be_deferred():
    old, new = parse_roadmap(OLD), parse_roadmap(NEW)
    previous = copy.deepcopy(old["prs"][0])
    previous.update(id="PR-000", depends_on=[], checks=["bash scripts/runtime.sh"], status="DONE")
    old["prs"].insert(0, copy.deepcopy(previous))
    new["prs"].insert(0, copy.deepcopy(previous))
    old["prs"][1]["depends_on"] = ["PR-000"]
    new["prs"][1]["depends_on"] = ["PR-000"]
    state = {"prs": {"PR-000": {"stage": "DONE", "merged_at": "then", "merge_commit": HEAD}, PID: stopped()}}
    with pytest.raises(split.DecompositionError, match="CHECK_DEFERRAL_INVALID"):
        split.validate(old, new, state, PID, encoded(approval(old, new)))
    new["prs"][0]["goal"] = "Different completed goal."
    with pytest.raises(split.DecompositionError, match="COMPLETED_PREFIX_CHANGED"):
        split.validate(old, new, state, PID, encoded(approval(old, new)))


class Scenario:
    """A real Git checkout, bare remote and real state; no live agent or GitHub mutation."""

    def __init__(self, root, *, blocker):
        self.root = root
        self.repo, self.remote = root / "repo", root / "origin.git"
        self.repo.mkdir()
        self.git(root, "init", "--bare", str(self.remote))
        self.git(self.repo, "init", "-b", "main")
        self.git(self.repo, "config", "user.name", "Fixture Test")
        self.git(self.repo, "config", "user.email", "fixture@example.invalid")
        self.git(self.repo, "remote", "add", "origin", str(self.remote))
        self.roadmap = self.repo / "roadmap.md"
        self.roadmap.write_text(OLD)
        self.guide = root / "guide.md"
        self.guide.write_text("Binding guide")
        self.git(self.repo, "add", "roadmap.md")
        self.git(self.repo, "commit", "-m", "Original roadmap")
        self.git(self.repo, "push", "-u", "origin", "main")
        self.state = root / "state"
        self.planner, self.coder, self.reviewer, self.blocker = (Mock() for _ in range(4))
        for phase, adapter in (("plan", self.planner), ("code", self.coder),
                               ("review", self.reviewer), ("plan", self.blocker)):
            adapter.identity.return_value = {"adapter": "fake", "model": phase}
            adapter.preflight.return_value = PreflightResult.passed()
        self.planner.execute.side_effect = self.blocked
        self.blocker.execute.side_effect = self.deferred
        self.enabled = blocker
        self.workers = []
        self.worker = self.new_worker()
        self.wt, self.branch = self.worker.prepare(PID)
        self.old_head = self.git(self.wt, "rev-parse", "HEAD")

    @staticmethod
    def git(cwd, *args):
        return subprocess.check_output(["git", *args], cwd=cwd, text=True).strip()

    def new_worker(self, *, approved=False):
        worker = engine.DefaultOrchestrator(
            WorkflowContext(self.repo, self.roadmap, self.state, self.guide,
                            roadmap_resume_pr=PID if approved else None,
                            roadmap_decomposition=encoded(approval()) if approved else None),
            planner=self.planner, coder=self.coder, reviewer=self.reviewer,
            blocker=self.blocker if self.enabled else None,
        )
        self.workers.append(worker)
        return worker

    @staticmethod
    def respond(task, result):
        if task.on_process_started:
            task.on_process_started(123)
        return result

    def blocked(self, task):
        return self.respond(task, {"status": "BLOCKED", "blocker": BLOCK, "plan_markdown": ""})

    def deferred(self, task):
        return self.respond(task, {"status": "OPERATOR_REQUIRED", "summary": BLOCK, "resolution_prompt": ""})

    def ready(self, task):
        assert self.git(task.worktree, "rev-parse", "HEAD") == self.target
        assert (task.worktree / "roadmap.md").read_text() == NEW
        assert "The operator explicitly approved decomposition" in task.prompt
        return self.respond(task, {"status": "READY", "blocker": "", "plan_markdown": PLAN})

    def amend(self):
        self.roadmap.write_text(NEW)
        self.git(self.repo, "add", "roadmap.md")
        self.git(self.repo, "commit", "-m", "Approved decomposition")
        self.git(self.repo, "push", "origin", "main")
        self.target = self.git(self.repo, "rev-parse", "HEAD")
        assert self.git(self.wt, "rev-parse", "HEAD") == self.old_head


@pytest.mark.parametrize("blocker,after_refresh", [(False, False), (True, False), (True, True)])
def test_real_resume_preserves_history_and_refreshes_base(tmp_path, blocker, after_refresh):
    scenario = Scenario(tmp_path, blocker=blocker)
    try:
        with (patch.object(engine, "process_identity", return_value={"pid": 123, "boot_id": "test", "start_ticks": "1"}),
              patch("codegrinder.operator_resume.process_status", return_value="EXITED"),
              patch("codegrinder.blocker_handler.process_status", return_value="EXITED"),
              patch("codegrinder.publication.origin_repository", return_value="github.com/test/project"),
              patch("codegrinder.publication.lookup_pr", return_value=None)):
            assert scenario.worker.process(follow=False) == 2
            entry = scenario.worker.entry(PID)
            assert entry["stage"] == "STOPPED"
            counts = dict(entry["step_attempt_counts"])
            audits = {p: p.read_bytes() for p in (scenario.state / "attempts" / PID).glob("*.json")}
            old_pin = scenario.worker.state["roadmap_definition_sha256"]
            scenario.amend()
            with pytest.raises(engine.StopWorkflow, match="ROADMAP_CHANGED"):
                scenario.new_worker()
            worker = scenario.new_worker(approved=True)
            assert worker.state["roadmap_definition_sha256"] == old_pin
            with patch.object(worker, "process", return_value=0):
                assert worker.resume(pr_id=PID) == 0
            assert worker.entry(PID)["stage"] == "PLAN"
            assert worker.entry(PID)["step_attempt_counts"] == counts
            assert scenario.git(scenario.wt, "rev-parse", "HEAD") == scenario.old_head
            assert recovery_guidance.entry_hint(PID, worker.entry(PID)).code == "ROADMAP_DECOMPOSITION_REFRESH_PENDING"
            assert worker.state["roadmap_revision"] == "r2"
            assert worker.state["roadmap_definition_sha256"] == roadmap_definition_sha256(parse_roadmap(NEW))
            if after_refresh:
                # resume() closed its invocation logger when the stubbed
                # process() returned. Start a fresh runner, then interrupt
                # after the actual fast-forward and before PLAN allocation.
                assert worker.logs.closed
                worker = scenario.new_worker()
                split.refresh_pending(worker, PID)
                assert scenario.git(scenario.wt, "rev-parse", "HEAD") == scenario.target
                worker.logs.close()
            # Simulate process loss after admission (and optionally after FF).
            worker = scenario.new_worker()
            scenario.planner.execute.side_effect = scenario.ready
            assert worker.advance(worker.config["prs"][0])
            assert worker.entry(PID)["stage"] == "CODE"
            assert worker.entry(PID)["execution"]["baseline"]["head"] == scenario.target
            assert worker.entry(PID)["step_attempt_counts"]["plan"] == counts["plan"] + 1
            assert "decomposition_refresh" not in worker.entry(PID)
            assert all(p.read_bytes() == data for p, data in audits.items())
            scenario.coder.execute.assert_not_called()
            # A confirmed retained PR must lead to the inserted PR, not skip it.
            worker.entry(PID).update(stage="DONE", merged_at="then", merge_commit="b" * 40)
            assert worker.next_pr()["id"] == PART
    finally:
        for worker in scenario.workers:
            worker.logs.close()


def test_refresh_rejects_dirty_and_divergent_worktree(tmp_path):
    scenario = Scenario(tmp_path, blocker=False)
    try:
        with (patch.object(engine, "process_identity", return_value={"pid": 123, "boot_id": "test", "start_ticks": "1"}),
              patch("codegrinder.operator_resume.process_status", return_value="EXITED"),
              patch("codegrinder.publication.origin_repository", return_value="github.com/test/project"),
              patch("codegrinder.publication.lookup_pr", return_value=None)):
            assert scenario.worker.process(follow=False) == 2
            scenario.amend()
            worker = scenario.new_worker(approved=True)
            with patch.object(worker, "process", return_value=0):
                assert worker.resume(pr_id=PID) == 0
            (scenario.wt / "untracked.txt").write_text("Preserve")
            with pytest.raises(ValueError, match="RESUME_WORKTREE_CHANGED"):
                split.refresh_pending(worker, PID)
            assert (scenario.wt / "untracked.txt").read_text() == "Preserve"
            (scenario.wt / "untracked.txt").unlink()
            scenario.git(scenario.wt, "commit", "--allow-empty", "-m", "Unapproved extra commit")
            with pytest.raises(ValueError, match="RESUME_WORKTREE_CHANGED"):
                split.refresh_pending(worker, PID)
            assert worker.entry(PID)["decomposition_refresh"]
            assert worker.entry(PID)["stage"] == "PLAN"
            scenario.coder.execute.assert_not_called()
    finally:
        for worker in scenario.workers:
            worker.logs.close()


QUALIFIED = OLD.replace(
    "- bash scripts/runtime.sh",
    "- host-only: bash scripts/runtime.sh\n- host-only: bash scripts/qualify.sh",
).replace(
    "- Qualify the real provider.",
    "- Qualify the real provider.\n- Pass the new host gate.",
)


@pytest.mark.parametrize("already_on_new_base,after_refresh", [(False, False), (False, True), (True, False)])
def test_initial_plan_check_resume(tmp_path, already_on_new_base, after_refresh):
    """Exercise the real Git/state/PLAN/BLOCKER boundary with no live agents."""
    scenario = Scenario(tmp_path, blocker=True)
    try:
        def merge_roadmap():
            scenario.roadmap.write_text(QUALIFIED)
            scenario.git(scenario.repo, "add", "roadmap.md")
            scenario.git(scenario.repo, "commit", "-m", "Reviewed host qualification")
            scenario.git(scenario.repo, "push", "origin", "main")
            scenario.target = scenario.git(scenario.repo, "rev-parse", "HEAD")

        with (engine.single_runner(scenario.state),
              patch.object(engine, "process_identity", return_value={"pid": 123, "boot_id": "test", "start_ticks": "1"}),
              patch("codegrinder.operator_resume.process_status", return_value="EXITED"),
              patch("codegrinder.blocker_handler.process_status", return_value="EXITED"),
              patch("codegrinder.publication.origin_repository", return_value="github.com/test/project"),
              patch("codegrinder.publication.lookup_pr", return_value=None)):
            if already_on_new_base:
                # Reproduce a stale roadmap in the primary checkout even
                # though the managed branch already sees the amended base.
                merge_roadmap()
                scenario.git(scenario.wt, "merge", "--ff-only", scenario.target)
                scenario.roadmap.write_text(OLD)
            assert scenario.worker.process(follow=False) == 2
            entry = scenario.worker.entry(PID)
            assert entry["stage"] == "STOPPED"
            assert entry["step_attempt_counts"]["code"] == 0
            counts = dict(entry["step_attempt_counts"])
            old_pin = scenario.worker.state["roadmap_definition_sha256"]
            audits = {p: p.read_bytes() for p in (scenario.state / "attempts" / PID).glob("*.json")}
            if already_on_new_base:
                scenario.roadmap.write_text(QUALIFIED)
            else:
                merge_roadmap()
            with pytest.raises(engine.StopWorkflow, match="ROADMAP_CHANGED"):
                scenario.new_worker()
            worker = engine.DefaultOrchestrator(
                WorkflowContext(scenario.repo, scenario.roadmap, scenario.state, scenario.guide,
                                roadmap_resume_pr=PID),
                planner=scenario.planner, coder=scenario.coder, reviewer=scenario.reviewer,
                blocker=scenario.blocker,
            )
            scenario.workers.append(worker)
            assert worker.state["roadmap_definition_sha256"] == old_pin
            assert worker.pending_roadmap_amendment.qualification is not None
            original_head = scenario.git(scenario.wt, "rev-parse", "HEAD")
            with patch.object(worker, "process", return_value=0):
                assert worker.resume(pr_id=PID) == 0
            assert worker.entry(PID)["stage"] == "PLAN"
            assert worker.entry(PID)["step_attempt_counts"] == counts
            assert worker.state["roadmap_amendment_history"][-1]["kind"] == "initial_plan_checks"
            assert worker.state["roadmap_definition_sha256"] == roadmap_definition_sha256(parse_roadmap(QUALIFIED))
            assert scenario.git(scenario.wt, "rev-parse", "HEAD") == original_head
            if after_refresh:
                worker = scenario.new_worker()
                split.refresh_pending(worker, PID)
                assert scenario.git(scenario.wt, "rev-parse", "HEAD") == scenario.target
                worker.logs.close()

            def ready(task):
                assert scenario.git(task.worktree, "rev-parse", "HEAD") == scenario.target
                assert (task.worktree / "roadmap.md").read_text() == QUALIFIED
                assert "explicitly approved additive verification changes" in task.prompt
                assert "host-only: bash scripts/qualify.sh" in task.prompt
                return scenario.respond(task, {"status": "READY", "blocker": "", "plan_markdown": PLAN})

            worker = scenario.new_worker()
            scenario.planner.execute.side_effect = ready
            assert worker.advance(worker.config["prs"][0])
            assert worker.entry(PID)["stage"] == "CODE"
            assert worker.entry(PID)["execution"]["baseline"]["head"] == scenario.target
            assert worker.entry(PID)["step_attempt_counts"]["plan"] == counts["plan"] + 1
            assert "decomposition_refresh" not in worker.entry(PID)
            assert all(p.read_bytes() == data for p, data in audits.items())
            scenario.coder.execute.assert_not_called()
    finally:
        for worker in scenario.workers:
            worker.logs.close()


def test_initial_plan_check_amendment_records_new_coding_permissions():
    command = "bash scripts/qualify.sh"
    proposed = QUALIFIED.replace(f"- host-only: {command}", f"- host-only: {command}\n\n### Coding Host Checks\n- {command}")
    state = {"prs": {PID: stopped()}}
    future, manifest = amend.initial_check_changes(parse_roadmap(OLD), parse_roadmap(proposed), state, PID)
    assert future == {"PR-002": ["checks", "coding_host_checks"]}
    changes = json.loads(manifest)["changes"]
    for pid in (PID, "PR-002"):
        assert changes[pid]["added_coding_host_checks"] == [command]


def test_initial_plan_check_amendment_rejects_nonadditive_changes():
    old, new = parse_roadmap(OLD), parse_roadmap(QUALIFIED)
    state = {"prs": {PID: stopped()}}
    future, manifest = amend.initial_check_changes(old, new, state, PID)
    assert future == {"PR-002": ["checks"]}
    assert json.loads(manifest)["changes"][PID]["added_acceptance"] == ["Pass the new host gate."]
    for change, code in (
        (lambda n: n["prs"][0]["checks"].pop(0), "REMOVED_OR_REORDERED"),
        (lambda n: n["prs"][0]["checks"].reverse(), "REMOVED_OR_REORDERED"),
        (lambda n: n["prs"][0]["acceptance"].pop(0), "NOT_ADDITIVE"),
        (lambda n: n["prs"][0]["allowed_paths"].append("other/**"), "NOT_ADDITIVE"),
        (lambda n: n["prs"][0].update(goal="Change the goal"), "NOT_ADDITIVE"),
        (lambda n: n["prs"][1].update(goal="Unrelated future change"), "NOT_ADDITIVE"),
        (lambda n: n["prs"].reverse(), "PR_ORDER_CHANGED"),
        (lambda n: n.update(command_timeout_seconds=99), "SHARED_CONTRACT_CHANGED"),
    ):
        invalid = copy.deepcopy(new)
        change(invalid)
        with pytest.raises(amend.RoadmapAmendmentError, match=code):
            amend.initial_check_changes(old, invalid, state, PID)
    previously_host = copy.deepcopy(old)
    previously_host["prs"][0]["checks"][0] = "host-only: python -m pytest"
    with pytest.raises(amend.RoadmapAmendmentError, match="REMOVED_OR_REORDERED"):
        amend.initial_check_changes(previously_host, new, state, PID)
    for key, value in (
        ("fixups", 1),
        ("published_head", HEAD),
        ("active_plan", "plan.md"),
        ("step_attempt_counts", {"plan": 1, "code": 1, "review": 0}),
    ):
        invalid = copy.deepcopy(state)
        invalid["prs"][PID][key] = value
        with pytest.raises(split.DecompositionError, match="INITIAL_PLAN_REQUIRED"):
            amend.initial_check_changes(old, new, invalid, PID)
    invalid = copy.deepcopy(state)
    invalid["prs"]["PR-002"] = {"stage": "PLAN"}
    with pytest.raises(amend.RoadmapAmendmentError, match="REQUIRE_COMPLETED_PREFIX"):
        amend.initial_check_changes(old, new, invalid, PID)
