"""Automatic investigation in a real Git worktree with a pinned base and simulated agents."""
from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from codegrinder import blocker_handler, engine, publication, verification_recovery
from test_base_reconciliation import blocked_checkpoint
from test_coding_recovery import PID, Scenario
from test_workflow_simulated import VALID_PLAN


@pytest.fixture
def investigation(tmp_path, monkeypatch):
    case = Scenario(tmp_path, monkeypatch)
    case.context = replace(case.context, attempt_limits=dict(plan=12, code=12, review=12, blocker=12))
    repo = case.context.repo
    roadmap = repo / "roadmap.md"
    roadmap.write_text(roadmap.read_text().rstrip() + "\n" + "".join(
        ("- test ! -f src/retained.py || grep -qx 'base contract' src/file.py\n"
         if i == 2 else f"- true {i}\n") for i in range(1, 7)
    ) + "- host-only: true final\n")
    engine.git(repo, "commit", "-am", "Require eight independent checks")
    engine.git(repo, "push", "origin", "main")
    _, pr, wt, old, target = blocked_checkpoint(case, monkeypatch)
    worker = case.worker()
    yield case, worker, pr, wt, old, target
    for instance in case.workers:
        instance.logs.close()


def failures(monkeypatch, outcome):
    command = engine.run
    checks = []

    def run(args, cwd, **kwargs):
        if args[:2] == ["bash", "-lc"] and kwargs.get("output_base"):
            checks.append(kwargs["output_base"])
            if len(checks) in (3, 7):
                status = "TEST_FAILURE" if len(checks) == 3 else outcome
                report = {"version": 1, "outcome": status, "exit_code": 101, "reason_code": "CASE_FAILED"}
                args = ["bash", "-lc", f"""umask 077
echo '{json.dumps(report)}' > "$CODEGRINDER_CHECK_ARTIFACT_DIR/result.json"
echo untrusted_raw_output >&2
exit 101"""]
        return command(args, cwd, **kwargs)

    monkeypatch.setattr(engine, "run", run)
    return checks


@pytest.mark.parametrize("outcome,action", [
    ("UNKNOWN", "unchanged"), ("ENVIRONMENT_FAILURE", "unchanged"),
    ("UNKNOWN", "repair"), ("UNKNOWN", "violation"),
])
def test_automatic_investigation_keeps_all_failures_and_scope(investigation, monkeypatch, outcome, action):
    case, worker, pr, wt, old, target = investigation
    if action == "repair":
        # The first coding turn drops an inherited requirement during reconciliation.
        case.script.write_text(case.script.read_text().replace("base contract", "broken contract"))
    checks = failures(monkeypatch, outcome)
    handler = worker.blocker.execute
    revise = case.planner.execute
    prompts = {}
    evidence = {}

    def investigate(task):
        assert len(checks) == 7
        prompts["blocker"] = task.prompt
        handler(task)
        source = worker.entry(PID)["active_blocker"]["source_attempt_id"]
        evidence["audit"] = worker._attempt_path(PID, source).read_bytes()
        return {"status": "MITIGATION_PROPOSED", "summary": "Two causes still unknown.",
                "resolution_prompt": "Use inherited instrumentation to observe both checks before any repair."}

    def conditional(task):
        if not checks:
            return revise(task)
        prompts["planner"] = task.prompt
        handler(task)  # Register the read-only child process.
        return {"status": "READY", "plan_markdown": VALID_PLAN
                + "\nObserve both checks on the unchanged tree. Only if the required contract line is "
                "missing in src/file.py, restore it there and rerun all unmarked checks."}

    coder = case.coder.execute

    def code(self, task):
        if checks:
            prompts["coder"] = task.prompt
            assert (wt / "base-only.txt").read_text() == "inherited base change\n"
            assert worker.entry(PID)["stage"] == "CODE_FIXUP"
            assert "Only if the required contract line" in task.prompt
            local = pr["checks"][:-1]
            assert pr["checks"][-1].startswith("host-only: ")
            observations = [engine.run(["bash", "-lc", local[i]], wt, check=False).returncode for i in (2, 6)]
            if action == "repair":
                assert observations == [1, 0]
                case.script.write_text(case.script.read_text().replace("broken contract", "base contract"))
            else:
                assert observations == [0, 0]
            if action == "violation":
                (wt / "base-only.txt").write_text("unauthorized edit\n")
            result = coder(task)
            for check in local:
                engine.run(["bash", "-lc", check], wt)
            return result
        return coder(task)

    monkeypatch.setattr(worker.blocker, "execute", investigate)
    monkeypatch.setattr(case.planner, "execute", conditional)
    monkeypatch.setattr(type(case.coder), "execute", code)
    with engine.single_runner(worker.state_dir):
        result = worker.resume_base(pr_id=PID)
    entry = worker.entry(PID)
    assert set(prompts) == {"blocker", "planner", "coder"}
    for prompt in prompts.values():
        assert "CHECK-2" in prompt and "check-6.json" in prompt
        assert "untrusted_raw_output" not in prompt
        assert "even outside Allowed Paths" in prompt and "no retries until green" in prompt
    for role in ("blocker", "planner"):
        assert "Prior coding report" in prompts[role] and ".report.md" in prompts[role]
    assert "bounded investigation" in prompts["blocker"]
    assert "Use inherited instrumentation" in prompts["planner"]
    assert "Observe both checks on the unchanged tree" in prompts["coder"]
    audit = json.loads(evidence["audit"])
    assert worker._attempt_path(PID, audit["id"]).read_bytes() == evidence["audit"]
    assert audit["status"] == "FAILED"
    expected = "UNKNOWN" if outcome == "UNKNOWN" else "ENVIRONMENT"
    assert [(item["index"], item["classification"]) for item in audit["verify_failed_checks"]] == [
        (2, "NEGATIVE"), (6, expected),
    ]
    if action == "violation":
        assert result == 2 and entry["stage"] == "STOPPED"
        assert "SCOPE_VIOLATION" in entry["stopped_reason"]
        assert len(checks) == 7 and publication.remote_head(wt, f"prflow/{PID}", engine.git) == old
    else:
        assert result == 0 and entry["stage"] == "DONE"
        assert engine.git(wt, "show", "HEAD:src/file.py") == "published\nbase contract"
        assert [path.name for path in checks[7:]] == [f"check-{n}" for n in range(8)]
        assert all(entry["latest_verify_attempt"] in str(path) for path in checks[7:])
        assert engine.git(wt, "rev-list", "--parents", "-n", "1", "HEAD").split()[1:] == [old, target]
        assert entry["review_observation"]["head"] == entry["hosted_ci"]["head"] == entry["published_head"]


def test_deferred_environment_stop_and_changed_prior_log(investigation, monkeypatch):
    _, worker, pr, _, _, _ = investigation
    checks = failures(monkeypatch, "ENVIRONMENT_FAILURE")
    with engine.single_runner(worker.state_dir):
        assert worker.resume_base(pr_id=PID) == 2
        entry = worker.entry(PID)
        assert blocker_handler.verify_deferred(entry)
        assert entry["stopped_reason"] == verification_recovery.ENVIRONMENT_CODE
        context = entry["active_blocker"]
        previous, = context["verify_evidence"]["earlier_failures"]
        assert Path(previous["paths"]["stderr"]) == checks[2].with_suffix(".stderr")
        checks[2].with_suffix(".stderr").write_text("changed")
        with pytest.raises(ValueError, match="EVIDENCE_CHANGED"):
            blocker_handler.resume_verify(worker, PID, b"Investigate both failures within scope.")
        assert len(checks) == 7 and entry["stage"] == "STOPPED"


@pytest.mark.parametrize("scope", ["host-only", "agent", "unrecognized"])
@pytest.mark.parametrize("exit_code", [1, 2, 123, 124, 125, 126, 127, -9, None])
def test_environment_investigation_requires_known_scope_and_completed_exit(scope, exit_code):
    code = verification_recovery.ENVIRONMENT_CODE
    record = {
        "stage": "VERIFY", "stage_after": "VERIFY", "status": "FAILED", "reason_code": code,
        "finished_at": "now", "step_result": {"failure_category": "ENVIRONMENT"},
        "verify_failure": {"index": 0, "reason": code, "exit_code": exit_code},
    }
    assert not verification_recovery.blocker_source(record)
    record["verify_failed_checks"] = [{"scope": scope}]
    eligible = scope in ("host-only", "agent") and exit_code in (1, 2, 123)
    assert verification_recovery.blocker_source(record) is eligible


@pytest.mark.parametrize("saved", [False, True])
@pytest.mark.parametrize("index", [1, 7])
def test_environment_investigation_in_both_scopes(investigation, monkeypatch, saved, index):
    case, worker, pr, wt, old, target = investigation
    command = engine.run
    checks = []
    prior = worker.entry(PID)["step_attempt_counts"]["blocker"]

    def fail(args, cwd, **kwargs):
        if args[:2] == ["bash", "-lc"] and kwargs.get("output_base"):
            checks.append(kwargs["output_base"])
            if len(checks) == index + 1:
                args = ["bash", "-lc", "echo 'Permission denied' >&2; exit 13"]
        return command(args, cwd, **kwargs)

    monkeypatch.setattr(engine, "run", fail)
    with monkeypatch.context() as previous:
        if saved:
            previous.setattr(blocker_handler, "schedule", lambda *_: False)
        with engine.single_runner(worker.state_dir):
            assert worker.resume_base(pr_id=PID) == 2
    if saved:
        assert worker.entry(PID)["stage"] == "STOPPED"
        worker = case.worker()
        with engine.single_runner(worker.state_dir):
            assert worker.resume(pr_id=PID) == 2  # handler deferral
    entry = worker.entry(PID)
    assert blocker_handler.verify_deferred(entry)
    assert len(checks) == index + 1
    assert entry["step_attempt_counts"]["blocker"] == prior + 1
    # A deferral is final for this candidate and check. Prompt-free resume
    # cannot re-dispatch the handler or silently retry the check.
    again = case.worker()
    with engine.single_runner(again.state_dir):
        assert again.resume(pr_id=PID) == 2
    assert again.entry(PID) == entry
    assert len(checks) == index + 1


def test_staged_rename_cannot_hide_out_of_scope_source(tmp_path, monkeypatch):
    case = Scenario(tmp_path, monkeypatch)
    repo = case.context.repo
    (repo / "src").mkdir()
    engine.git(repo, "mv", "roadmap.md", "src/moved.md")
    changed = engine.modified_paths(repo, "main")
    assert changed == {"roadmap.md", "src/moved.md"}
    with pytest.raises(engine.StopWorkflow, match="SCOPE_VIOLATION: roadmap.md"):
        engine.validate_paths(changed, ["src/**"])


def test_real_worktree_empty_diff_replans_and_requires_fresh_verification(tmp_path, monkeypatch):
    from codegrinder.adapters.codex_coding import CodexCodingAdapter
    from test_codex_coding import event, successful_stream
    from test_roadmap_suspension import Deferred

    case = Scenario(tmp_path, monkeypatch)
    case.reviewer.first_review_requires_changes = False
    blocker = Deferred()
    blocker.preflight = case.planner.preflight
    coder = CodexCodingAdapter(executable=str(case.script))
    worker = engine.DefaultOrchestrator(case.context, planner=case.planner, coder=coder,
                                        reviewer=case.reviewer, blocker=blocker)
    calls = []
    script = [json.loads(row) for row in successful_stream("Parent directory is missing").splitlines()]
    script[3]["item"].update(status="failed", exit_code=1, aggregated_output="private: No such file or directory")
    case.script_agent(b"".join(map(event, script)))
    execute, plan = blocker.execute, case.planner.execute

    def investigate(task):
        calls.append(task.prompt)
        execute(task)
        assert not case.created
        assert not list(worker.artifact(PID).glob("verify-*/check-*"))
        return {"status": "MITIGATION_PROPOSED", "summary": "Check source directory.",
                "resolution_prompt": "Check the write precondition and restore the intended file."}

    def replan(task):
        response = plan(task)
        if task.phase.startswith("replan-"):
            assert "NO_CHANGE" in task.prompt and "PATH_NOT_FOUND" in task.prompt
            assert not case.created
            response["plan_markdown"] += "\nCreate the intended src/file.py and run the mandatory check."
            case.script_agent(successful_stream(), "verified\n")
        return response

    monkeypatch.setattr(blocker, "execute", investigate)
    monkeypatch.setattr(case.planner, "execute", replan)
    try:
        with engine.single_runner(worker.state_dir):
            assert worker.run() == 0
        entry = worker.entry(PID)
        assert len(calls) == 1 and "PATH_NOT_FOUND" in calls[0]
        assert "private:" not in calls[0] and "CONFIDENTIAL_PARAMETERS" not in calls[0]
        assert entry["stage"] == "DONE" and entry["fixups"] == 1
        assert entry["step_attempt_counts"]["code"] == 2
        assert (worker.artifact(PID) / f"verify-{entry['latest_verify_attempt']}/check-0.json").is_file()
        assert engine.git(worker.wt(PID), "show", "HEAD:src/file.py") == "verified"
    finally:
        worker.logs.close()


def test_failed_tools_match_ids_and_bound_disclosure():
    from codegrinder import no_change
    from codegrinder.interfaces import CodingResult

    items = [{"type": "command_execution", "id": str(i)} for i in range(6)]
    starts = [{"type": "item.started", "item": item} for item in items]
    ends = [{"type": "item.completed", "item": dict(
        item, status="failed", exit_code=i + 1, aggregated_output="untrusted command output",
    )} for i, item in enumerate(items)]
    result = CodingResult(PID, "code", "codex", "model", "COMPLETED", 0, 0.1, 12, 6, 6, None, "", "", "")

    def stream(events):
        return "\n".join(map(json.dumps, events)).encode()

    transcript = stream(starts + ends[::-1])
    rows = no_change._failed_tools(transcript, result)
    assert [row["exit_code"] for row in rows] == [4, 3, 2, 1]
    assert all(row["tool_signal"] == "UNKNOWN" for row in rows)
    assert "untrusted" not in json.dumps(rows)
    assert no_change._signal("The directory `src/` does not exist.") == "MISSING_DIRECTORY"
    for data in (stream(starts + ends[:-1]), stream(starts + ends[:-1] + ends[:1]),
                 stream(starts[:1] + starts), stream(ends + starts), b'{"type":"one","type":"two"}'):
        with pytest.raises(ValueError):
            no_change._failed_tools(data, result)
    for changes in ({"tool_calls": 7}, {"failed_tools": False}, {"event_count": 20001}):
        with pytest.raises(ValueError):
            no_change._failed_tools(transcript, replace(result, **changes))
