"""Real Git and attempt journals, with a scripted coding agent and simulated GitHub."""
from __future__ import annotations

import json
import subprocess
import sys
from unittest.mock import patch

import pytest

from codegrinder import blocker_handler, diagnostics, engine, publication, roadmap_suspension as suspension
from codegrinder.config import load_config
from test_coding_recovery import PID, REPOSITORY, Scenario, completed, good_events
from test_workflow_simulated import FakePlanner, VALID_PLAN


class Deferred(FakePlanner):
    def execute(self, task):
        with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(.1)"]) as child:
            task.on_process_started(child.pid)
        return {"status": "OPERATOR_REQUIRED", "resolution_prompt": "", "summary": "Investigate failed service."}


def amended(raw, fixes=("FIX-A", "FIX-B")):
    prefix, part = raw.split("## PR-001:", 1)
    previous = "none"
    for fix in fixes:
        prefix += f"## {fix}:" + part.replace("- none", "- " + previous).replace("src/file.py", "src/" + fix)
        previous = fix
    return prefix + "## PR-001:" + part.replace("pending", "SUSPENDED").replace("- none", "- " + previous)


class Workflow(Scenario):
    def __init__(self, tmp_path, monkeypatch):
        super().__init__(tmp_path, monkeypatch)
        self.repo = self.context.repo
        self.roadmap = self.repo / "roadmap.md"
        self.original = self.roadmap.read_text()
        self.rows = {}
        self.reviewer.first_review_requires_changes = False
        self.handler = Deferred()
        self.handler.preflight = self.planner.preflight
        self.fail = True
        self.script_agent(good_events(self.coder.model, self.coder.provider), "retained\n")

    def worker(self):
        worker = engine.DefaultOrchestrator(self.context, planner=self.planner, coder=self.coder,
                                            reviewer=self.reviewer, blocker=self.handler)
        self.workers.append(worker)
        return worker

    def commit(self, raw):
        self.roadmap.write_text(raw)
        engine.git(self.repo, "commit", "-am", "Amend roadmap")
        engine.git(self.repo, "push", "origin", "main")

    def command(self, cmd, cwd, **kwargs):
        if cmd[0] != "gh":
            if self.fail and kwargs.get("output_base") and cmd[0] == "bash":
                cmd = ["bash", "-c", "exit 3"]
            return self.local_run(cmd, cwd, **kwargs)
        if cmd[:3] == ["gh", "pr", "list"]:
            branch = cmd[cmd.index("--head") + 1]
            if branch in self.rows and self.rows[branch]["state"] == "OPEN":
                self.rows[branch]["headRefOid"] = publication.remote_head(cwd, branch, engine.git)
            return completed(cmd, json.dumps([self.rows[branch]] if branch in self.rows else []))
        if cmd[:3] == ["gh", "pr", "create"]:
            branch = cmd[cmd.index("--head") + 1]
            assert branch not in self.rows
            number = 1 + len(self.rows)
            self.rows[branch] = dict(number=number, url=f"https://{REPOSITORY}/pull/{number}", state="OPEN",
                                     headRefName=branch, baseRefName="main", isCrossRepository=False,
                                     headRefOid=publication.remote_head(cwd, branch, engine.git),
                                     autoMergeRequest=None, mergeable="MERGEABLE", mergeStateStatus="CLEAN")
            return completed(cmd)
        if cmd[:3] == ["gh", "pr", "view"]:
            row = next(r for r in self.rows.values() if r["number"] == int(cmd[3]))
            head = publication.remote_head(cwd, row["headRefName"], engine.git)
            row["headRefOid"] = head
            if "mergedAt" in cmd[cmd.index("--json") + 1] and row["state"] != "MERGED":
                engine.git(self.repo, "merge", "--ff-only", head)
                engine.git(self.repo, "push", "origin", "main")
                row.update(state="MERGED", mergedAt="then", mergeCommit={"oid": head})
            return completed(cmd, json.dumps(row))
        return super().command(cmd, cwd, **kwargs)

    def blocked(self):
        worker = self.worker()
        with engine.single_runner(worker.state_dir):
            assert worker.run() == 2
        entry = worker.entry(PID)
        assert blocker_handler.verify_deferred(entry)
        self.fail = False
        self.wt = worker.wt(PID)
        self.audit = worker._attempt_path(PID, entry["execution"]["id"])
        self.commit(amended(self.original))
        return entry

    def corrective_agent(self):
        self.script_agent(good_events(self.coder.model, self.coder.provider), "finished\n")
        self.script.write_text(self.script.read_text().replace(
            "Path('src/file.py')", "(Path('src') / ('file.py' if Path.cwd().name == 'PR-001' else Path.cwd().name))"))

        def plan(task):
            self.planner.calls.append(task)
            return {"status": "READY", "plan_markdown": VALID_PLAN + "\nReassess " + task.phase}

        self.planner.execute = plan


@pytest.fixture
def workflow(tmp_path, monkeypatch):
    case = Workflow(tmp_path, monkeypatch)
    yield case
    for worker in case.workers:
        worker.logs.close()


def test_deferred_verify_returns_after_corrective_merges(workflow):
    before = workflow.blocked()
    original = workflow.audit.read_bytes()
    workflow.corrective_agent()
    worker = workflow.worker()
    with engine.single_runner(worker.state_dir):
        assert worker.run() == 0
    assert list(workflow.rows) == ["prflow/FIX-A", "prflow/FIX-B", "prflow/PR-001"]
    assert all(e["stage"] == "DONE" for e in worker.state["prs"].values())
    entry = worker.entry(PID)
    assert entry["suspension_history"][0]["source_attempt_id"] == before["execution"]["id"]
    assert workflow.audit.read_bytes() == original
    assert entry["step_attempt_counts"]["code"] == 2
    assert (workflow.repo / "src/file.py").read_text() == "retained\nfinished\n"
    assert [task.pr_id for task in workflow.reviewer.calls] == ["FIX-A", "FIX-B", PID]


@pytest.mark.parametrize("window", ["applied", "planning"])
def test_return_after_crash_preserves_unpublished_candidate(workflow, window):
    old = workflow.blocked()
    workflow.corrective_agent()
    worker = workflow.worker()
    apply = suspension._apply

    def crash(*args):
        apply(*args)
        raise KeyboardInterrupt

    interruption = (patch.object(suspension, "_apply", crash) if window == "applied"
                    else patch.object(suspension, "check_return", side_effect=KeyboardInterrupt))
    with engine.single_runner(worker.state_dir), interruption, pytest.raises(KeyboardInterrupt):
        worker.run()
    if window == "applied":
        assert "prepared" in worker.entry(PID)[suspension.KEY]
        assert worker.entry(PID)["execution"] == old["execution"]
    else:
        assert suspension.RETURN in worker.entry(PID)
        assert "reactivation prepared" in diagnostics._offline_next(worker.config["prs"], worker.state["prs"])
    again = workflow.worker()
    with engine.single_runner(again.state_dir):
        assert again.run() == 0
    assert len(again.entry(PID)["suspension_history"]) == 1
    assert len(again.state["roadmap_amendment_history"]) == 1
    assert len(workflow.reviewer.calls) == 3


def test_existing_pr_is_updated_with_two_parents(workflow):
    workflow.fail = False
    workflow.stop(published=True, partial=True)
    old = workflow.rows["prflow/PR-001"]["headRefOid"]
    workflow.commit(amended(workflow.original, ("FIX-A",)))
    workflow.corrective_agent()
    worker = workflow.worker()
    with engine.single_runner(worker.state_dir):
        assert worker.run() == 0
    assert worker.entry(PID)["pr_number"] == 1
    assert engine.git(workflow.repo, "rev-parse", "HEAD^1") == old
    assert engine.git(workflow.repo, "rev-parse", "HEAD^2") == worker.entry("FIX-A")["merge_commit"]
    assert (workflow.repo / "src/file.py").read_text() == "published\npartial\nfinished\n"


def test_unreviewed_edit_never_changes_pins_or_starts_work(workflow):
    before = workflow.blocked()
    workflow.roadmap.write_text(workflow.roadmap.read_text() + "\n")
    worker = workflow.worker()
    old = worker.state["roadmap_sha256"]
    with engine.single_runner(worker.state_dir):
        assert worker.run() == 2
    assert worker.entry(PID) == before
    assert old == worker.state["roadmap_sha256"] != worker.hash
    assert not workflow.rows


def test_suspension_cannot_be_forced_or_edited(workflow):
    old = workflow.blocked()
    worker = workflow.worker()
    with engine.single_runner(worker.state_dir):
        assert worker.run(pr_id=PID, force=True) == 2
        assert worker.entry(PID) == old
        worker = workflow.worker()
        suspension.admit(worker, worker.pending_suspension)
        parked = workflow.worker()
        assert parked.run(pr_id=PID) == 2
        assert parked.run(pr_id="FIX-B", force=True) == 2
        with pytest.raises(ValueError, match="MERGES_REQUIRED"):
            suspension.reactivate(parked, parked.config["prs"][-1])
        parked.entry(PID)["fixups"] += 1
        with pytest.raises(ValueError, match="CHECKPOINT_CHANGED"):
            suspension.suspended(parked)
    workflow.roadmap.write_text(workflow.roadmap.read_text().replace("SUSPENDED", "pending"))
    with pytest.raises(engine.StopWorkflow, match="restore the admitted suspension"):
        workflow.worker()
    assert not workflow.rows


@pytest.mark.parametrize("field,code", [
    ("checks", "CONTRACT_CHANGED"), ("allowed_paths", "CONTRACT_CHANGED"),
    ("goal", "CONTRACT_CHANGED"), ("depends_on", "DEPENDENCIES_CHANGED"),
    ("status", "STATUS_INVALID"),
])
def test_no_contract_drift(workflow, field, code):
    parse = suspension.amend._parse
    old = parse(workflow.original.encode())
    new = parse(amended(workflow.original).encode())
    new["prs"][-1][field] = None
    with pytest.raises(ValueError, match=code):
        suspension._shape(old, new, PID)


def test_initial_plan_deferred_returns_to_plan(workflow):
    def blocked(task):
        with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(.1)"]) as child:
            task.on_process_started(child.pid)
        return {"status": "BLOCKED", "blocker": "A prerequisite must be implemented first.", "plan_markdown": ""}

    workflow.fail = False
    workflow.planner.execute = blocked
    initial = workflow.worker()
    with engine.single_runner(initial.state_dir):
        assert initial.run() == 2
    assert initial.entry(PID)["stopped_reason"].startswith("PLANNING_BLOCKED")
    workflow.commit(amended(workflow.original, ("FIX-A",)))
    workflow.corrective_agent()
    worker = workflow.worker()
    with engine.single_runner(worker.state_dir):
        assert worker.run() == 0
    assert worker.entry(PID)["fixups"] == 0
    assert worker.entry(PID)["step_attempt_counts"]["plan"] == 2
    assert worker.entry(PID)["step_attempt_counts"]["code"] == 1


def test_changed_candidate_never_overwritten(workflow):
    old = workflow.blocked()
    workflow.corrective_agent()
    worker = workflow.worker()
    with engine.single_runner(worker.state_dir):
        suspension.admit(worker, worker.pending_suspension)
        path = workflow.wt / "src/file.py"
        path.write_text("manual edit\n")
        again = workflow.worker()
        assert again.run() == 2
    assert path.read_text() == "manual edit\n"
    assert again.entry(PID)["execution"] == old["execution"]
    assert suspension.KEY in again.entry(PID)
    assert "prflow/PR-001" not in workflow.rows


def test_conflicting_correction_requires_resolution(workflow):
    before = workflow.blocked()
    workflow.corrective_agent()
    workflow.script.write_text(workflow.script.read_text().replace(
        "sys.stdout.buffer.write(",
        """path = Path("src/file.py")
if Path.cwd().name == "FIX-A":
    path.write_text("corrective\\n")
elif Path.cwd().name == "PR-001":
    assert "<<<<<<<" in path.read_text()
    path.write_text("corrective\\nretained\\n")
sys.stdout.buffer.write("""))
    worker = workflow.worker()
    with engine.single_runner(worker.state_dir):
        assert worker.run() == 0
    assert (workflow.repo / "src/file.py").read_text() == "corrective\nretained\n"
    original = "refs/codegrinder/suspensions/" + before["execution"]["id"]
    assert engine.git(workflow.repo, "show", f"{original}:src/file.py") == "retained"
    assert "src/file.py" in workflow.planner.calls[-1].prompt


def test_status_alone_or_no_checkpoint_cannot_park(workflow):
    workflow.commit(amended(workflow.original))
    with pytest.raises(engine.StopWorkflow, match="UNTRACKED"):
        workflow.worker()
    workflow.commit(workflow.original)
    workflow.blocked()
    workflow.commit(workflow.original.replace("pending", "SUSPENDED"))
    with pytest.raises(engine.StopWorkflow, match="INSERTION_REQUIRED"):
        workflow.worker()


def test_completed_prefix_and_downstream_retain_order(workflow):
    header, body = workflow.original.split("## PR-001:")
    prefix = header + "## FIRST:" + body.replace("src/file.py", "src/FIRST")
    suffix = "## LAST:" + body.replace("src/file.py", "src/LAST").replace("- none", "- PR-001")
    original = prefix + "## PR-001:" + body.replace("- none", "- FIRST") + suffix
    workflow.commit(original)
    workflow.corrective_agent()
    workflow.fail = False
    initial = workflow.worker()
    with engine.single_runner(initial.state_dir):
        assert initial.run(pr_id="FIRST") == 0
    workflow.fail = True
    initial = workflow.worker()
    with engine.single_runner(initial.state_dir):
        assert initial.run() == 2
    assert blocker_handler.verify_deferred(initial.entry(PID))
    amended_prefix = prefix.replace("pending", "done") + "## FIX-A:" + body.replace(
        "src/file.py", "src/FIX-A").replace("- none", "- FIRST")
    workflow.commit(amended_prefix + "## PR-001:" + body.replace(
        "- none", "- FIX-A").replace("pending", "suspended") + suffix)
    workflow.fail = False
    worker = workflow.worker()
    with engine.single_runner(worker.state_dir):
        assert worker.run() == 0
    assert list(workflow.rows) == ["prflow/FIRST", "prflow/FIX-A", "prflow/PR-001", "prflow/LAST"]
    assert worker.entry("FIRST")["merge_commit"] == initial.entry("FIRST")["merge_commit"]


def test_return_rejects_changed_merge_evidence(workflow):
    old = workflow.blocked()
    workflow.corrective_agent()
    worker = workflow.worker()
    verified = worker._verified_merge

    def changed(pr):
        result = verified(pr)
        return {**result, "mergeCommit": {"oid": "f" * 40}}

    with engine.single_runner(worker.state_dir), patch.object(worker, "_verified_merge", changed):
        assert worker.run() == 2
    assert worker.entry(PID)["execution"] == old["execution"]
    assert "prepared" not in worker.entry(PID)[suspension.KEY]
    assert "prflow/PR-001" not in workflow.rows
    assert (workflow.wt / "src/file.py").read_text() == "retained\n"


def test_verify_without_handler_preserves_source(workflow):
    workflow.handler = None
    initial = workflow.worker()
    with engine.single_runner(initial.state_dir):
        assert initial.run() == 2
    assert initial.entry(PID)["execution"]["stage"] == "VERIFY"
    workflow.commit(amended(workflow.original, ("FIX-A",)))
    worker = workflow.worker()
    with engine.single_runner(worker.state_dir):
        suspension.admit(worker, worker.pending_suspension)
    assert worker.entry(PID)["execution"] == initial.entry(PID)["execution"]


def test_adjacent_insertions_are_the_only_repeated_trigger(workflow):
    current = suspension.amend._parse(amended(workflow.original).encode())
    state = {"prs": {PID: {"suspension_history": [{"prerequisites": ["FIX-A", "FIX-B"]}]}}}
    assert suspension.requested(current, state) == []
    repeated = suspension.amend._parse(amended(workflow.original, ("FIX-A", "FIX-B", "FIX-C")).encode())
    assert suspension.requested(repeated, state) == [PID]
    assert suspension._shape(current, repeated, PID) == (("FIX-A", "FIX-B"), ("FIX-C",))


def test_explain_distinguishes_proposed_and_admitted_suspension(workflow):
    workflow.blocked()
    worker = workflow.worker()

    def snapshot():
        return diagnostics.DiagnosticSnapshot(load_config(cwd=workflow.repo), workflow.repo,
                                              worker.state_dir, workflow.roadmap, workflow.context.guide, False)

    assert "ROADMAP_SUSPENSION_PROPOSED" in "\n".join(diagnostics._recovery_summary(snapshot(), full=True))
    with engine.single_runner(worker.state_dir):
        suspension.admit(worker, worker.pending_suspension)
    state_path = worker.state_dir / "state.json"
    saved = state_path.read_bytes()
    with patch.object(engine, "run", side_effect=AssertionError("offline only")):
        assert "PR-001 | SUSPENDED | STOPPED | SUSPENDED" in "\n".join(
            diagnostics._roadmap_summary(snapshot(), details=True))
        assert "SUSPENDED pending verified merges: FIX-A, FIX-B" in "\n".join(
            diagnostics._state_category(snapshot(), details=True))
    assert state_path.read_bytes() == saved
