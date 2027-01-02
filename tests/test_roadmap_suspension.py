"""Real Git and attempt journals, with a scripted coding agent and simulated GitHub."""
from __future__ import annotations

import json
import subprocess
import sys
from copy import deepcopy
from dataclasses import replace
from unittest.mock import patch

import pytest

from codegrinder import blocker_handler, diagnostics, engine, publication, recovery_guidance, roadmap_suspension as suspension
from codegrinder.config import load_config
from codegrinder.selection_override import selection_conflicts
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

    def worker(self, *, resume=None):
        context = replace(self.context, roadmap_resume_pr=resume)
        worker = engine.DefaultOrchestrator(context, planner=self.planner, coder=self.coder,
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


def blocked_prerequisite(workflow, *, extra_checks="- host-only: test -f src/FIX-B"):
    """Retain an open PR, merge one prerequisite and defer the next PLAN to the operator."""
    workflow.fail = False
    workflow.stop(published=True, partial=True)
    workflow.commit(amended(workflow.original, ("FIX-A", "FIX-B", "FIX-C")))
    workflow.corrective_agent()
    ready = workflow.planner.execute

    def plan(task):
        if task.pr_id != "FIX-B":
            return ready(task)
        with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(.1)"]) as child:
            task.on_process_started(child.pid)
        return {"status": "BLOCKED", "blocker": "Missing host check", "plan_markdown": ""}

    workflow.planner.execute = plan
    worker = workflow.worker()
    with engine.single_runner(worker.state_dir):
        assert worker.run() == 2
    assert worker.entry("FIX-A")["stage"] == "DONE"
    assert worker.entry("FIX-B")["active_blocker"]["source_stage"] == "PLAN"
    assert worker.entry("FIX-B")["execution"]["id"] == "FIX-B-00000002"
    workflow.planner.execute = ready
    raw = workflow.roadmap.read_text()
    start = raw.index("## FIX-B:")
    updated = raw[:start] + raw[start:].replace(
        "### Allowed Paths", "- Verify the filesystem limit.\n\n### Allowed Paths", 1
    ).replace("- test -s src/FIX-B", "- test -s src/FIX-B\n" + extra_checks, 1)
    workflow.commit(updated)
    return worker


def test_prompt_free_investigation_with_parked_pr(workflow, monkeypatch):
    """Reproduce a pre-upgrade ninth check failure after a PLAN amendment."""
    probe = "python3 tests/fixture/qualify_storage.py --runtime podman"
    extra = "".join(f"- true {i}\n" for i in range(1, 8)) + "- host-only: " + probe
    before = blocked_prerequisite(workflow, extra_checks=extra)
    parked = deepcopy(before.entry(PID))
    parked_audit = workflow.audit.read_bytes()
    original = engine.run
    checks = []

    def verify(args, cwd, **kwargs):
        if args[:2] == ["bash", "-lc"] and kwargs.get("output_base"):
            checks.append(kwargs["output_base"])
            if args[-1] == probe:
                assert checks[-1].name == "check-8"
                # Simulate both independent gate outcomes without a container runtime.
                args = ["bash", "-c", """umask 077
echo '{"version":1,"outcome":"ENVIRONMENT_FAILURE","exit_code":2,"reason_code":"UNSUPPORTED_IMAGE_INSPECT"}' > "$CODEGRINDER_CHECK_ARTIFACT_DIR/result.json"
echo 'phase=runtime_prerequisite' >&2
exit 2""" if len(checks) == 9 else "true"]
        return original(args, cwd, **kwargs)

    monkeypatch.setattr(engine, "run", verify)
    stopped = workflow.worker(resume="FIX-B")
    with engine.single_runner(stopped.state_dir), patch.object(blocker_handler, "schedule", return_value=False):
        assert stopped.resume(pr_id="FIX-B") == 2
    entry = stopped.entry("FIX-B")
    assert entry["execution"]["id"] == "FIX-B-00000005"
    assert entry["execution"]["verify_failed_checks"][-1]["scope"] == "host-only"
    assert recovery_guidance.infer_resume_pr(stopped.state) == "FIX-B"
    hint = recovery_guidance.workflow_hint(stopped.state, stopped.config["prs"])
    assert hint.command(("--conf", "out/grind.toml")) == "grind resume --pr FIX-B --conf out/grind.toml"
    audit = stopped._attempt_path("FIX-B", entry["execution"]["id"])
    failed = audit.read_bytes()
    saved = {p: p.read_bytes() for p in checks[-1].parent.rglob("*") if p.is_file()}
    counts = dict(entry["step_attempt_counts"])
    observed = []
    handler = workflow.handler.execute

    def investigate(task):
        assert len(checks) == 9
        assert "UNSUPPORTED_IMAGE_INSPECT" in task.prompt and "check-8.stderr" in task.prompt
        assert "Do not rerun host-only checks" in task.prompt
        assert "Separate proven causes from hypotheses" in task.prompt
        assert "regression test or" in task.prompt and "operator decisions" in task.prompt
        observed.append(task.attempt_id)
        handler(task)
        return {"status": "MITIGATION_PROPOSED", "summary": "Check the parser against the contract.",
                "resolution_prompt": "Compare the documented format with the parser and add scoped regression tests."}

    monkeypatch.setattr(workflow.handler, "execute", investigate)
    resumed = workflow.worker(resume="FIX-B")
    with engine.single_runner(resumed.state_dir):
        assert resumed.resume(pr_id="FIX-B") == 0
    final = resumed.entry("FIX-B")
    assert observed == ["FIX-B-00000006"]
    assert final["stage"] == "DONE" and final["fixups"] == 1
    assert final["step_attempt_counts"] == {key: value + 1 for key, value in counts.items()}
    assert final["blocker_results"][-1]["context"]["source_attempt_id"] == "FIX-B-00000005"
    assert "Compare the documented format" in workflow.planner.calls[-1].prompt
    assert "Independently reassess any BLOCKER proposal" in workflow.planner.calls[-1].prompt
    assert [p.name for p in checks] == [f"check-{i}" for i in range(9)] * 2
    assert audit.read_bytes() == failed and json.loads(failed)["step_result"]["failure_category"] == "ENVIRONMENT"
    assert all(path.read_bytes() == content for path, content in saved.items())
    assert resumed.entry(PID) == parked and workflow.audit.read_bytes() == parked_audit
    assert workflow.rows["prflow/PR-001"]["state"] == "OPEN"
    assert "FIX-C" not in resumed.state["prs"]


def test_qualify_blocked_prerequisite_and_return_to_published_pr(workflow):
    stopped = blocked_prerequisite(workflow)
    parked = deepcopy(stopped.entry(PID))
    audit = workflow.audit.read_bytes()
    counts = dict(stopped.entry("FIX-B")["step_attempt_counts"])
    old_head = engine.git(workflow.wt, "rev-parse", "HEAD")
    target = engine.git(workflow.repo, "rev-parse", "HEAD")
    with pytest.raises(engine.StopWorkflow, match="ROADMAP_CHANGED"):
        workflow.worker()
    snapshot = diagnostics.DiagnosticSnapshot(load_config(cwd=workflow.repo), workflow.repo,
                                              stopped.state_dir, workflow.roadmap, workflow.context.guide, False)
    guidance = "\n".join(diagnostics._recovery_summary(snapshot, full=True))
    assert "grind resume --pr FIX-B" in guidance
    assert "Keep the suspended PR" in guidance
    worker = workflow.worker(resume="FIX-B")
    with engine.single_runner(worker.state_dir):
        assert worker.resume(pr_id="FIX-B") == 0
    assert worker.entry("FIX-B")["stage"] == "DONE"
    assert worker.entry("FIX-B")["step_attempt_counts"]["plan"] == counts["plan"] + 1
    assert worker.entry(PID) == parked
    assert workflow.audit.read_bytes() == audit
    assert engine.git(workflow.wt, "rev-parse", "HEAD") == old_head
    assert workflow.rows["prflow/PR-001"]["state"] == "OPEN"
    assert "FIX-C" not in worker.state["prs"]
    plan = next(t for t in workflow.planner.calls if t.pr_id == "FIX-B")
    assert "host-only: test -f src/FIX-B" in plan.prompt
    assert "Verify the filesystem limit." in plan.prompt
    assert engine.git(workflow.repo, "rev-parse", "HEAD^") == target
    again = workflow.worker()
    with engine.single_runner(again.state_dir):
        assert again.run() == 0
    assert again.entry(PID)["pr_number"] == 1
    assert engine.git(workflow.repo, "rev-parse", "HEAD^1") == old_head
    assert engine.git(workflow.repo, "rev-parse", "HEAD^2") == again.entry("FIX-C")["merge_commit"]
    assert workflow.audit.read_bytes() == audit


def test_qualification_restart_requires_unbroken_suspension_evidence(workflow):
    stopped = blocked_prerequisite(workflow)
    parked = deepcopy(stopped.entry(PID))
    before = engine.git(stopped.wt("FIX-B"), "rev-parse", "HEAD")
    worker = workflow.worker(resume="FIX-B")
    with (engine.single_runner(worker.state_dir), patch.object(worker, "process", side_effect=KeyboardInterrupt),
          pytest.raises(KeyboardInterrupt)):
        worker.resume(pr_id="FIX-B")
    restart = workflow.worker()
    assert restart.entry(PID) == parked
    assert engine.git(restart.wt("FIX-B"), "rev-parse", "HEAD") == before
    assert restart.entry("FIX-B")["stage"] == "PLAN"
    history = restart.state["roadmap_amendment_history"]
    assert history[0] == parked[suspension.KEY]
    assert history[1]["kind"] == "initial_plan_checks"
    assert history[1]["from_sha256"] == history[0]["to_sha256"]
    for key in ("suspension", "from_sha256", "to_definition_sha256", "pr_id", "decomposition_refresh"):
        with patch.dict(history[1], {key: None}), pytest.raises(ValueError):
            suspension.suspended(restart)
    with patch.dict(restart.state, roadmap_amendment_history=history[:1]), pytest.raises(ValueError):
        suspension.suspended(restart)
    assert suspension.suspended(restart)[0].new == workflow.roadmap.read_bytes()
    with engine.single_runner(restart.state_dir):
        assert restart.run() == 0
    assert all(entry["stage"] == "DONE" for entry in restart.state["prs"].values())
    assert len(restart.entry("FIX-B")["resume_prompts"]) == 1
    assert len(restart.entry(PID)["suspension_history"]) == 1


def test_qualification_rejects_other_edits_and_changed_parked_work(workflow):
    stopped = blocked_prerequisite(workflow)
    state = deepcopy(stopped.state)
    before = stopped.config
    after = suspension.amend._parse(workflow.roadmap.read_bytes())
    check = suspension.amend.initial_check_changes
    for target in ("FIX-A", "FIX-C", PID):
        changed = deepcopy(after)
        next(p for p in changed["prs"] if p["id"] == target)["checks"].append("other check")
        with pytest.raises(ValueError, match="QUALIFICATION_SCOPE_CHANGED"):
            check(before, changed, state, "FIX-B")
    for field in ("allowed_paths", "depends_on", "status"):
        changed = deepcopy(after)
        changed["prs"][1][field] = None
        with pytest.raises(ValueError, match="QUALIFICATION_SCOPE_CHANGED"):
            check(before, changed, state, "FIX-B")
    with patch.dict(state["prs"], {"FIX-C": {"stage": "PLAN"}}), pytest.raises(ValueError, match="PREFIX"):
        check(before, after, state, "FIX-B")
    with patch.dict(state["prs"][PID][suspension.KEY], prepared={}), pytest.raises(ValueError, match="ADMISSION"):
        check(before, after, state, "FIX-B")
    with pytest.raises(ValueError, match="NOT_BLOCKED_PLANNING"):
        workflow.worker(resume="FIX-C")
    changed_path = workflow.wt / "src/file.py"
    changed_path.write_text("manual edit\n")
    worker = workflow.worker(resume="FIX-B")
    with engine.single_runner(worker.state_dir):
        with pytest.raises(engine.StopWorkflow, match="EXPLICIT_RESUME_REQUIRED"):
            worker.process(follow=False)
        assert worker.resume(pr_id="FIX-B") == 2
    saved = json.loads(worker.state_file.read_bytes())
    assert saved["roadmap_sha256"] == state["roadmap_sha256"]
    assert saved["roadmap_amendment_history"] == state["roadmap_amendment_history"]
    assert saved["prs"] == state["prs"]
    assert changed_path.read_text() == "manual edit\n"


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


def nested_amendment(raw):
    before, child = raw.split("## FIX-B:", 1)
    fix = before[before.index("## FIX-A:"):].replace("FIX-A", "SYNC-B").replace("- none", "- FIX-A")
    child = child.replace("pending", "SUSPENDED", 1).replace("- FIX-A", "- SYNC-B", 1)
    return (before + fix + "## FIX-B:" + child).replace("roadmap-revision: v2", "roadmap-revision: v3")


def pause_corrective(workflow, checkpoint="verify"):
    workflow.context = replace(workflow.context, attempt_limits={"plan": 6, "code": 5, "review": 3})
    before = blocked_prerequisite(workflow)
    worker = workflow.worker(resume="FIX-B")
    parent = deepcopy(before.entry(PID))
    original = engine.run
    advance = worker.advance
    update = worker._update_attempt
    planner = workflow.planner.execute

    def plan(task):
        if checkpoint == "live-replan" and worker.entry("FIX-B")["stage"] == "REPLAN":
            with subprocess.Popen([sys.executable, "-c", "import time;time.sleep(.1)"]) as child:
                task.on_process_started(child.pid)
                raise KeyboardInterrupt
        return planner(task)

    def verify(args, cwd, **kwargs):
        if kwargs.get("output_base") and args[-1] == "test -f src/FIX-B":
            args = ["bash", "-c", """umask 077
echo '{"version":1,"outcome":"TEST_FAILURE","exit_code":1,"reason_code":"TEST_CASE_FAILED"}' > "$CODEGRINDER_CHECK_ARTIFACT_DIR/result.json"
exit 1"""]
        return original(args, cwd, **kwargs)

    def pause(pr):
        if checkpoint == "negative" and worker.entry("FIX-B")["stage"] == "REPLAN":
            raise KeyboardInterrupt
        return advance(pr)

    def after_save(pid, **kwargs):
        update(pid, **kwargs)
        stage = worker.entry(pid)["stage"]
        if checkpoint == "verify" and stage == "VERIFY" and kwargs.get("launch_state") == "NOT_STARTED":
            raise KeyboardInterrupt
        if (checkpoint == "fixup" and worker.entry(pid)["fixups"] > 0
                and stage == "VERIFY" and kwargs.get("launch_state") == "LAUNCHED"):
            raise KeyboardInterrupt
        if checkpoint == "replan" and stage == "REPLAN" and "baseline" in kwargs:
            raise KeyboardInterrupt

    with (engine.single_runner(worker.state_dir), patch.object(engine, "run", verify),
          patch.object(workflow.planner, "execute", plan), patch.object(worker, "advance", pause),
          patch.object(worker, "_update_attempt", after_save),
          pytest.raises(KeyboardInterrupt)):
        worker.resume(pr_id="FIX-B")
    assert worker.entry(PID) == parent
    assert worker.entry("FIX-B")["stage"] == ("VERIFY" if checkpoint in ("verify", "fixup") else "REPLAN")
    workflow.commit(nested_amendment(workflow.roadmap.read_text()))
    workflow.context.guide.write_text("Require observable progress and a bounded watchdog.")
    return worker


@pytest.mark.parametrize("checkpoint", ["verify", "negative", "replan", "live-replan", "fixup"])
def test_nested_return_keeps_both_worktrees_and_prior_qualification(workflow, checkpoint):
    prior = pause_corrective(workflow, checkpoint)
    pid = "FIX-B"
    old = deepcopy(prior.entry(pid))
    outer = deepcopy(prior.entry(PID))
    audit = workflow.audit.read_bytes()
    root = prior.wt(pid) / "src/FIX-B"
    content = root.read_bytes()
    worker = workflow.worker()
    with engine.single_runner(worker.state_dir):
        suspension.admit(worker, worker.pending_suspension)
    assert worker.entry(PID) == outer and workflow.audit.read_bytes() == audit
    assert root.read_bytes() == content
    assert worker.entry(pid)["step_attempt_counts"] == old["step_attempt_counts"]
    if checkpoint == "fixup":
        assert old["fixups"] == 1 and old["execution"]["process"]
        previous_planner = workflow.planner.execute

        def revise(task):
            result = previous_planner(task)
            result["plan_markdown"] += " Incorporate the verified changes."
            return result

        workflow.planner.execute = revise
    record = worker.entry(pid)["execution"]
    assert record["id"] == old["execution"]["id"]
    assert record["status"] == ("SUCCEEDED" if checkpoint == "negative" else "INTERRUPTED")
    original = worker._attempt_path(pid, record["id"]).read_bytes()
    restart = workflow.worker()
    with engine.single_runner(restart.state_dir):
        assert restart.run() == 0
    assert list(workflow.rows) == ["prflow/PR-001", "prflow/FIX-A", "prflow/SYNC-B", "prflow/FIX-B", "prflow/FIX-C"]
    assert all(e["stage"] == "DONE" for e in restart.state["prs"].values())
    assert restart.entry(PID)["pr_number"] == 1 and workflow.audit.read_bytes() == audit
    assert restart._attempt_path(pid, record["id"]).read_bytes() == original
    assert restart.entry(pid)["step_attempt_counts"]["code"] == old["step_attempt_counts"]["code"] + 1
    assert (workflow.repo / "src/FIX-B").read_bytes().startswith(content)
    assert restart.entry(pid)["suspension_history"][0]["target"] == restart.entry("SYNC-B")["merge_commit"]
    assert restart.entry(PID)["suspension_history"][0]["target"] == restart.entry("FIX-C")["merge_commit"]
    assert "Require observable progress" in next(t.prompt for t in workflow.planner.calls if t.pr_id == "SYNC-B")


def test_nested_admission_requires_exact_checkpoints_and_an_idle_worker(workflow):
    before = pause_corrective(workflow)
    pid = "FIX-B"
    worker = workflow.worker()
    change = worker.pending_suspension
    pins = (worker.state["roadmap_sha256"], worker.state["roadmap_definition_sha256"])
    origin = deepcopy(worker.state["prs"])
    record = worker.entry(pid)["execution"]
    assert change.parent == PID and change.prerequisites == ("SYNC-B",)
    with engine.single_runner(before.state_dir):
        assert workflow.worker().run(pr_id=pid, force=True) == 2
        for key in (PID, pid):
            path = worker.wt(key) / ("src/file.py" if key == PID else "src/FIX-B")
            original = path.read_bytes()
            path.write_bytes(b"outside edit")
            with pytest.raises((engine.StopWorkflow, ValueError)):
                suspension.admit(worker, change)
            assert path.read_bytes() == b"outside edit"
            path.write_bytes(original)
        journal = worker._attempt_path(pid, record["id"])
        original = journal.read_bytes()
        journal.write_bytes(b"{}")
        with pytest.raises(publication.PublicationError, match="PUBLISH_AUDIT_INVALID"):
            suspension.admit(worker, change)
        journal.write_bytes(original)
        real_status = suspension.process_status
        for status in ("ACTIVE", "UNKNOWN"):
            def observed(process):
                return status if process == {"pid": 12} else real_status(process)

            with (patch.dict(record, launch_state="LAUNCHED", process={"pid": 12}),
                  patch.object(suspension, "process_status", observed)):
                journal.write_text(json.dumps(record))
                with pytest.raises(ValueError, match="ATTEMPT_UNPROVEN"):
                    suspension.admit(worker, change)
            journal.write_bytes(original)
        assert pins == (worker.state["roadmap_sha256"], worker.state["roadmap_definition_sha256"])
        assert worker.state["prs"] == origin
        suspension.admit(worker, change)
        again = workflow.worker()
        assert "  Suspended parent: PR-001" in diagnostics._entry_details(
            pid, again.entry(pid), load_config(cwd=workflow.repo))
        assert not selection_conflicts(again.config, again.state, "SYNC-B")
        for target in (PID, pid, "FIX-C"):
            with pytest.raises(ValueError, match="USE_ORDINARY_RUN"):
                suspension.guard(again, target, False)
        with patch.dict(again.entry(pid)[suspension.KEY], parent_pin={}):
            assert selection_conflicts(again.config, again.state, "SYNC-B")
            with pytest.raises(ValueError, match="ADMISSION_CHANGED"):
                suspension.suspended(again)
        with patch.dict(again.entry(PID), fixups=200):
            with pytest.raises(ValueError, match="CHECKPOINT_CHANGED"):
                suspension.suspended(again)
        assert suspension.suspended(again)[0].pid == pid


@pytest.mark.parametrize("window", ["result", "admission", "applied", "planning"])
def test_nested_crash_restarts_in_order(workflow, window):
    pause_corrective(workflow)
    worker = workflow.worker()
    apply = suspension._apply
    original = worker._finish_attempt

    def interrupt_apply(*args):
        apply(*args)
        raise KeyboardInterrupt

    def interrupt_admission(*args, **kwargs):
        original(*args, **kwargs)
        raise KeyboardInterrupt

    hooks = {"result": patch.object(worker, "_finish_attempt", side_effect=KeyboardInterrupt),
             "admission": patch.object(worker, "_finish_attempt", interrupt_admission),
             "applied": patch.object(suspension, "_apply", interrupt_apply),
             "planning": patch.object(suspension, "check_return", side_effect=KeyboardInterrupt)}
    with engine.single_runner(worker.state_dir), hooks[window], pytest.raises(KeyboardInterrupt):
        worker.run()
    assert suspension.KEY in worker.entry(PID)
    again = workflow.worker()
    with engine.single_runner(again.state_dir):
        assert again.run() == 0
    assert all(e["stage"] == "DONE" for e in again.state["prs"].values())
    assert len(again.entry("FIX-B")["suspension_history"]) == len(again.entry(PID)["suspension_history"]) == 1
    assert [t.pr_id for t in workflow.reviewer.calls].count("SYNC-B") == 1


@pytest.mark.parametrize("profile_stop", [False, True, "interrupted"])
def test_nested_disposition_reconciles_verify_before_returning_to_both_parents(workflow, profile_stop):
    pause_corrective(workflow)
    worker = workflow.worker()
    original = workflow.reviewer.execute
    update = worker._update_attempt

    def review(task):
        if task.pr_id != "SYNC-B" or task.phase not in ("review-0", "review-1"):
            return original(task)
        repeated = task.phase == "review-1"
        finding = {"id": "F2", "severity": "high", "file": "<repository>", "line": None,
                   "description": "Historical listener failure is UNKNOWN", "required_fix": "Retain observations",
                   "relationship": "incomplete_prior_fix" if repeated else "new",
                   "related_findings": ["review-1:F2"] if repeated else [],
                   "defect_class": "unexplained-gate-failure", "relationship_evidence": "Same failed listener"}
        return {"verdict": "CHANGES_REQUIRED", "plan_markdown": VALID_PLAN,
                "summary": "Retain listener evidence", "findings": [finding]}

    def pause(pid, **kwargs):
        update(pid, **kwargs)
        entry = worker.entry(pid)
        if (pid == "SYNC-B" and entry["fixups"] == 2 and entry["stage"] == "VERIFY"
                and kwargs.get("launch_state") == "NOT_STARTED"):
            if not profile_stop:
                raise KeyboardInterrupt
            folder = worker.wt(pid) / "crates" / "example"
            folder.mkdir(parents=True, exist_ok=True)
            for index in range(3):
                (folder / f"default_15715681563352405723_0_{index}.profraw").write_bytes(bytes([index]))

    with (engine.single_runner(worker.state_dir), patch.object(workflow.reviewer, "execute", review),
          patch.object(worker, "_update_attempt", pause)):
        if profile_stop:
            assert worker.run() == 2
            stopped = worker.entry("SYNC-B")
            assert stopped["execution"]["reason_code"] == "SCOPE_VIOLATION"
            assert recovery_guidance.entry_hint("SYNC-B", stopped).code == "PUBLISH_PROFILE_SCOPE_STOP"
        else:
            with pytest.raises(KeyboardInterrupt):
                worker.run()
    parents = {pid: deepcopy(worker.entry(pid)) for pid in (PID, "FIX-B")}
    head = worker.entry("SYNC-B")["published_head"]
    disposition = ("2", "F2", head, "Historical listener rebind only")
    restarted = workflow.worker()
    with engine.single_runner(restarted.state_dir):
        if profile_stop:
            wt = restarted.wt("SYNC-B")
            extra = wt / "extra"
            extra.write_text("unrelated file")
            assert restarted.resume(pr_id="SYNC-B", disposition=disposition, quarantine_profraw=True) == 2
            assert restarted.entry("SYNC-B") == stopped
            assert len(list(wt.rglob("*.profraw"))) == 3
            extra.unlink()
        if profile_stop == "interrupted":
            from pathlib import Path

            rename = Path.rename

            def interrupt(src, dst):
                rename(src, dst)
                raise KeyboardInterrupt

            with patch.object(Path, "rename", interrupt), pytest.raises(KeyboardInterrupt):
                restarted.resume(pr_id="SYNC-B", disposition=disposition, quarantine_profraw=True)
            assert len(list(wt.rglob("*.profraw"))) == 2
            restarted = workflow.worker()
            moved, = restarted.artifact("SYNC-B").glob("profiles-*/*.profraw")
            saved = moved.read_bytes()
            moved.write_bytes(b"modified")
            with pytest.raises(engine.StopWorkflow, match="PROFILE_QUARANTINE_RECONCILIATION_REFUSED"):
                restarted.recover_interrupted()
            assert len(list(wt.rglob("*.profraw"))) == 2
            moved.write_bytes(saved)
            assert restarted.process(follow=True, selected_pr_id="SYNC-B") == 0
        else:
            assert restarted.resume(pr_id="SYNC-B", disposition=disposition, quarantine_profraw=profile_stop) == 0
        if profile_stop:
            assert not list(wt.rglob("*.profraw"))
            outputs = sorted(restarted.artifact("SYNC-B").glob("profiles-*/*.profraw"))
            assert [f.read_bytes() for f in outputs] == [bytes([n]) for n in range(3)]
            audit = restarted._attempt_path("SYNC-B", stopped["execution"]["id"])
            assert json.loads(audit.read_bytes()) == stopped["execution"]
    assert restarted.entry("SYNC-B")["stage"] == "DONE"
    assert restarted.entry("SYNC-B")["fixups"] == 2
    assert all(restarted.entry(pid) == old for pid, old in parents.items())
    assert disposition[-1] in workflow.reviewer.calls[-1].prompt
    after = workflow.worker()
    with engine.single_runner(after.state_dir):
        assert after.run() == 0
    assert all(entry["stage"] == "DONE" for entry in after.state["prs"].values())
    assert all(disposition[-1] not in task.prompt for task in workflow.reviewer.calls if task.pr_id != "SYNC-B")
