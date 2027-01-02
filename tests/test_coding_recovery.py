"""Recover an admitted coding failure with a real Git worktree and child process."""

from __future__ import annotations

import json
import os
import sys
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from codegrinder import cli, engine, publication, recovery_guidance
from codegrinder.adapters.codex_coding import CodexCodingAdapter
from codegrinder.adapters.pi import PiAdapter, PiCompletion, PiCompletionError
from codegrinder.config import GrindConfig, load_config
from codegrinder.coding_settings import BackoffSettings, CodingSettings
from codegrinder import provider_backoff
from codegrinder.interfaces import PreflightResult, WorkflowContext
from codegrinder.recovery import process_identity, process_status
from test_codex_coding import event, successful_stream
from test_coding_stream import failed_retry_events, good_events, line
from test_workflow_simulated import SAMPLE, VALID_PLAN, FakePlanner, FakeReviewer, completed

PID = "PR-001"
REPOSITORY = "example.invalid/owner/project"
URL = f"https://{REPOSITORY}/pull/173"
LEGACY = "PiCompletionError: PI_INCOMPLETE: RETRY_OR_RUN_PENDING"
FAILED = "PiCompletionError: PI_INCOMPLETE: RETRY_FAILED"
EMPTY = "PiAdapterError: CODING_REPORT_EMPTY"
CODEX_EMPTY = "CodexCodingError: CODEX_CODING_REPORT_MISSING"
CODEX_TURN_FAILED = "CodexCodingError: CODEX_CODING_TURN_FAILED"
ABORTED = "PiCompletionError: PI_INCOMPLETE: ABORTED"
PI_TIMEOUT = "PiAdapterError: PI_TIMEOUT"
ASSISTANT_FAILURE = "PiCompletionError: PI_INCOMPLETE: ASSISTANT_NOT_SUCCESSFUL"
CREDIT = "PiCompletionError: PROVIDER_CREDIT_EXHAUSTED: ASSISTANT_NOT_SUCCESSFUL"
BALANCE_ERROR = ('402: {"message":"Insufficient Balance (request_id: test-id)",'
                 '"type":"insufficient_balance_error","param":null,"code":"insufficient_balance_error"}')
CODEX_TIMEOUT = "CodexCodingError: CODEX_CODING_TIMEOUT"


class _LockedWorker(engine.DefaultOrchestrator):
    """Test caller that mirrors the CLI's single-runner lease for direct calls."""

    def _with_runner_lock(self, method, *args, **kwargs):
        from codegrinder import runner_lock

        try:
            runner_lock.require(self.state_dir)
        except Exception:
            with engine.single_runner(self.state_dir):
                return method(*args, **kwargs)
        return method(*args, **kwargs)

    def run(self, *args, **kwargs):
        return self._with_runner_lock(super().run, *args, **kwargs)

    def resume(self, *args, **kwargs):
        return self._with_runner_lock(super().resume, *args, **kwargs)

    def resume_ci(self, *args, **kwargs):
        return self._with_runner_lock(super().resume_ci, *args, **kwargs)

    def resume_base(self, *args, **kwargs):
        return self._with_runner_lock(super().resume_base, *args, **kwargs)

    def process(self, *args, **kwargs):
        return self._with_runner_lock(super().process, *args, **kwargs)

    def recover_interrupted(self) -> None:
        from codegrinder import runner_lock

        try:
            runner_lock.require(self.state_dir)
        except Exception:
            with engine.single_runner(self.state_dir):
                return super().recover_interrupted()
        return super().recover_interrupted()


class Scenario:
    """Use an isolated bare origin and the Pi adapter against a scripted executable."""

    def __init__(self, root, monkeypatch):
        repo, remote = root / "repo", root / "origin.git"
        repo.mkdir()
        engine.git(root, "init", "--bare", str(remote))
        engine.git(repo, "init", "-b", "main")
        engine.git(repo, "config", "user.email", "test@example.invalid")
        engine.git(repo, "config", "user.name", "Test")
        engine.git(repo, "remote", "add", "origin", str(remote))
        roadmap = repo / "roadmap.md"
        roadmap.write_text(SAMPLE.read_text().split("## PR-002:")[0].replace(
            "REPLACE_WITH_REAL_TEST_COMMAND", "test -s src/file.py"))
        engine.git(repo, "add", "roadmap.md")
        engine.git(repo, "commit", "-m", "Test roadmap")
        engine.git(repo, "push", "-u", "origin", "main")
        guide = root / "original-guide.md"
        guide.write_text("Original planning guide")
        self.context = WorkflowContext(
            repo, roadmap, root / "state", guide, recovery_cli_options=("--guide", str(guide)),
            coding_settings=CodingSettings(BackoffSettings(enabled=False)),
        )
        self.planner, self.reviewer = FakePlanner(), FakeReviewer()
        self.script = root / "pi"
        self.coder = PiAdapter(executable=str(self.script))
        self.planner.preflight = self.reviewer.preflight = Mock(return_value=PreflightResult.passed())
        monkeypatch.setattr(PiAdapter, "preflight", lambda *_: PreflightResult.passed())
        monkeypatch.setattr(CodexCodingAdapter, "preflight", lambda *_: PreflightResult.passed())
        self.created = False
        self.pr_state = "OPEN"
        self.local_run = engine.run
        monkeypatch.setattr(engine, "run", self.command)
        monkeypatch.setattr(publication, "origin_repository", lambda *_: REPOSITORY)
        self.workers = []

    def command(self, cmd, cwd, **kwargs):
        if cmd[0] != "gh":
            return self.local_run(cmd, cwd, **kwargs)
        if cmd[:3] == ["gh", "pr", "create"]:
            assert not self.created, "Never recreate the published PR"
            self.created = True
            return completed(cmd)
        if cmd[:2] == ["gh", "api"] and "/actions/runs?" in cmd[-1]:
            return completed(cmd, '{"workflow_runs": [], "total_count": 0}')
        if cmd[:3] == ["gh", "pr", "checks"]:
            return completed(cmd, '[{"name":"REPLACE_WITH_REAL_GITHUB_CHECK_NAME","bucket":"pass"}]')
        branch = f"prflow/{PID}"
        info = {"headRefOid": publication.remote_head(cwd, branch, engine.git), "headRefName": branch,
                "number": 173, "url": URL, "state": self.pr_state, "baseRefName": "main", "isCrossRepository": False}
        if cmd[:3] == ["gh", "pr", "list"]:
            return completed(cmd, json.dumps([info] if self.created else []))
        assert cmd[:4] == ["gh", "pr", "view", "173"]
        return completed(cmd, json.dumps({**info, "state": "MERGED", "mergedAt": "then",
                                         "mergeCommit": {"oid": "f" * 40}}))

    def worker(self):
        worker = _LockedWorker(self.context, planner=self.planner, coder=self.coder, reviewer=self.reviewer)
        self.workers.append(worker)
        return worker

    def script_agent(self, events, edit="", *, pause=0.25):
        self.script.write_text(
            f"#!{sys.executable}\n"
            "import sys, time\nfrom pathlib import Path\nsys.stdin.read()\n"
            "Path('src').mkdir(exist_ok=True)\n"
            f"edit = {edit!r}\nif edit:\n    with Path('src/file.py').open('a') as f:\n        f.write(edit)\n"
            f"sys.stdout.buffer.write({events!r})\n"
            "sys.stdout.buffer.flush()\n"
            # Keep the real child alive long enough for the launch callback to
            # capture its boot/start identity even under coverage/CPU load.
            f"time.sleep({pause!r})\n"
        )
        self.script.chmod(0o700)

    def stop(self, reason=FAILED, *, published=False, partial=False,
             failure_message="The turn was interrupted before completion"):
        if reason in (PI_TIMEOUT, CODEX_TIMEOUT):
            self.context = replace(self.context, coding_settings=replace(
                self.context.coding_settings, timeout_seconds=2,
            ))
        if reason in (CODEX_EMPTY, CODEX_TURN_FAILED, CODEX_TIMEOUT):
            self.coder = CodexCodingAdapter(executable=str(self.script))
            success = successful_stream()
        else:
            success = good_events(self.coder.model, self.coder.provider)
        worker = self.worker()
        self.reviewer.first_review_requires_changes = published
        if published:
            self.script_agent(success, "published\n")
            for stage in ("PLAN", "CODE", "VERIFY", "PUBLISH", "REVIEW", "WAIT_CI", "REPLAN"):
                assert worker.entry(PID)["stage"] == stage
                assert worker.advance(worker.config["prs"][0])
        if reason == EMPTY:
            events = (line({"type": "message_end", "message": {"role": "assistant", "stopReason": "stop", "content": []}})
                      + line({"type": "agent_settled", "aborted": False}))
        elif reason == CODEX_EMPTY:
            events = successful_stream("")
        elif reason == CODEX_TURN_FAILED:
            events = (event({"type": "thread.started", "thread_id": "failed-thread"})
                      + event({"type": "turn.started"})
                      + event({"type": "turn.failed", "error": {"message": failure_message}}))
        elif reason in (CREDIT, ASSISTANT_FAILURE):
            events = (line({"type": "message_end", "message": {
                "role": "assistant", "stopReason": "error", "provider": self.coder.provider,
                "model": self.coder.model, "errorMessage": failure_message,
            }}) + line({"type": "agent_settled", "aborted": False}))
        elif reason == ABORTED:
            events = line({"type": "agent_settled", "aborted": True})
        elif reason in (PI_TIMEOUT, CODEX_TIMEOUT):
            events = b""
        else:
            events = failed_retry_events()
        self.script_agent(events, "partial\n" if partial else "",
                          pause=60 if reason in (PI_TIMEOUT, CODEX_TIMEOUT) else 0)
        if reason == LEGACY:
            # Reproduce the old adapter's exception without editing any checkpoint.
            with patch.object(PiCompletion, "finish", side_effect=PiCompletionError("RETRY_OR_RUN_PENDING")):
                assert worker.run() == 2
        else:
            assert worker.run() == 2
        entry = worker.entry(PID)
        assert entry["stage"] == "STOPPED"
        assert entry["stopped_reason"] == reason
        record = entry["execution"]
        assert record["launch_state"] == "LAUNCHED" and process_status(record["process"]) == "EXITED"
        self.audit = worker._attempt_path(PID, record["id"])
        self.wt = worker.wt(PID)
        self.script_agent(success, "finished\n")
        return entry


@pytest.fixture
def scenario(tmp_path, monkeypatch):
    case = Scenario(tmp_path, monkeypatch)
    yield case
    for worker in case.workers:
        worker.logs.close()


@pytest.mark.parametrize("reason,published,partial", [
    (LEGACY, True, False), (LEGACY, True, True), (FAILED, False, False),
    (EMPTY, True, True), (EMPTY, False, True), (CODEX_EMPTY, False, False),
])
def test_run_continues_same_pr(scenario, reason, published, partial):
    before = scenario.stop(reason, published=published, partial=partial)
    old_audit = scenario.audit.read_bytes()
    assert json.loads(old_audit)["coding_timeout_seconds"] == 14400
    old_plan = before["active_plan"]
    hint = recovery_guidance.entry_hint(PID, before)
    assert hint.code == "CODING_RECOVERY_PENDING"
    assert hint.command(scenario.context.recovery_cli_options) == f"grind run --guide {scenario.context.guide}"
    if reason == EMPTY:
        scenario.context = replace(scenario.context, guide=None, recovery_cli_options=())
    again = scenario.worker()
    assert again.guide_text == "Original planning guide"
    assert again.run() == 0
    entry = again.entry(PID)
    assert (entry["stage"], entry["pr_number"], entry["pr_url"]) == ("DONE", 173, URL)
    assert scenario.audit.read_bytes() == old_audit
    assert entry["step_attempt_counts"]["code"] == before["step_attempt_counts"]["code"] + 1
    assert entry["step_attempt_counts"]["plan"] == before["step_attempt_counts"]["plan"] + int(partial)
    assert entry["fixups"] == before["fixups"] + int(partial)
    if partial:
        assert old_plan in scenario.planner.calls[-1].prompt
        feedback = json.loads((again.artifact(PID) / entry["active_feedback"]).read_text())
        assert feedback["previous_plan"] == old_plan
    else:
        assert entry["active_plan"] == old_plan
    results = entry["step_results"][len(before["step_results"]):]
    assert [r["stage"] for r in results] == (["REPLAN"] if partial else []) + [
        "CODE_FIXUP" if published or partial else "CODE", "VERIFY", "PUBLISH", "REVIEW", "WAIT_CI", "WAIT_MERGE"]
    expected = (["published"] if published else []) + (["partial"] if partial else []) + ["finished"]
    assert (scenario.wt / "src/file.py").read_text().splitlines() == expected
    if published:
        assert engine.git(scenario.wt, "rev-parse", "HEAD^") == before["published_head"]


@pytest.mark.parametrize("legacy,published,partial", [
    (False, False, False), (False, True, True), (True, True, False), (True, True, True),
])
def test_provider_credit_exhaustion_recovery(scenario, legacy, published, partial):
    # Model the actual previous adapter version, without rewriting its audit.
    scenario.context = replace(scenario.context, coding_settings=CodingSettings(BackoffSettings(enabled=True)))
    if legacy:
        with patch("codegrinder.adapters.pi.classify_provider_error", return_value=None):
            before = scenario.stop(ASSISTANT_FAILURE, published=published, partial=partial,
                                   failure_message=BALANCE_ERROR)
    else:
        before = scenario.stop(CREDIT, published=published, partial=partial,
                               failure_message=BALANCE_ERROR)
    record = before["execution"]
    assert "provider_backoff" not in before
    assert record["reason_code"] == ("PI_INCOMPLETE" if legacy else "PROVIDER_CREDIT_EXHAUSTED")
    assert record["step_result"]["failure_category"] == ("PROTOCOL" if legacy else "ENVIRONMENT")
    hint = recovery_guidance.entry_hint(PID, before)
    if legacy:
        assert record.get("provider_failure") is None
        assert hint.code == "PI_TERMINAL_EVIDENCE_REQUIRED"
    else:
        assert record["provider_failure"]["code"] == "PROVIDER_CREDIT_EXHAUSTED"
        assert hint.code == "PROVIDER_CREDIT_EXHAUSTED"
        assert hint.command() == "grind run"
    from codegrinder.coding_diagnostics import diagnose
    diagnostic = diagnose(scenario.context.state_dir, PID)
    assert diagnostic["classification"] == "PROVIDER_CREDIT_EXHAUSTED"
    assert diagnostic["admission"] == "NO_AUTHORIZATION"
    assert diagnostic["provider_notice"] is None
    assert "test-id" not in json.dumps(diagnostic)
    audit = scenario.audit.read_bytes()
    # Even with exponential backoff enabled, billing recovery must never sleep/probe in a backoff window.
    scenario.context = replace(scenario.context, coding_settings=CodingSettings(BackoffSettings(enabled=True)))
    again = scenario.worker()
    with patch.object(provider_backoff, "await_provider", side_effect=AssertionError("billing backoff")):
        assert again.run() == 0
    entry = again.entry(PID)
    assert entry["stage"] == "DONE"
    assert scenario.audit.read_bytes() == audit
    assert entry["step_attempt_counts"]["code"] == before["step_attempt_counts"]["code"] + 1
    assert entry["step_attempt_counts"]["plan"] == before["step_attempt_counts"]["plan"] + int(partial)
    assert [r["stage"] for r in entry["step_results"][len(before["step_results"]):]] == (
        (["REPLAN"] if partial else []) + ["CODE_FIXUP" if published else "CODE",
                                          "VERIFY", "PUBLISH", "REVIEW", "WAIT_CI", "WAIT_MERGE"])
    expected = (["published"] if published else []) + (["partial"] if partial else []) + ["finished"]
    assert (scenario.wt / "src/file.py").read_text().splitlines() == expected


@pytest.mark.parametrize("modify", [False, True])
def test_interrupted_credit_admission_revalidates_transcript(scenario, modify):
    with patch("codegrinder.adapters.pi.classify_provider_error", return_value=None):
        before = scenario.stop(ASSISTANT_FAILURE, published=True, partial=True, failure_message=BALANCE_ERROR)
    audit = scenario.audit.read_bytes()
    admitted = scenario.worker()
    admitted.recover_interrupted()
    assert admitted.entry(PID)["stage"] == "REPLAN"
    receipt = admitted.entry(PID)["pending_coding_recovery"]["credit_exhaustion"]
    transcript = admitted.artifact(PID) / f"fixup-1-{before['execution']['id']}.stdout"
    assert receipt["transcript"]["size_bytes"] == transcript.stat().st_size
    if modify:
        # Still valid terminal evidence, but no longer the bytes already admitted.
        with transcript.open("ab") as output:
            output.write(b"\n")
    again = scenario.worker()
    assert again.run() == (2 if modify else 0)
    assert again.entry(PID)["step_attempt_counts"]["code"] == before["step_attempt_counts"]["code"] + int(not modify)
    assert scenario.audit.read_bytes() == audit


@pytest.mark.parametrize("failure", [
    '402: {"type":"policy_violation","message":"Insufficient Balance"}',
    '402: {"type":"insufficient_balance_error","message":"This content was flagged for possible cybersecurity risk."}',
    "unknown error",
])
def test_unproven_legacy_credit_failure_cannot_resume(scenario, failure):
    before = scenario.stop(ASSISTANT_FAILURE, failure_message=failure)
    audit = scenario.audit.read_bytes()
    again = scenario.worker()
    assert again.run() == 2
    assert again.entry(PID)["stage"] == "STOPPED"
    assert again.entry(PID)["step_attempt_counts"] == before["step_attempt_counts"]
    assert scenario.audit.read_bytes() == audit


def test_legacy_credit_missing_transcript_cannot_resume(scenario):
    with patch("codegrinder.adapters.pi.classify_provider_error", return_value=None):
        before = scenario.stop(ASSISTANT_FAILURE, failure_message=BALANCE_ERROR)
    worker = scenario.workers[-1]
    (worker.artifact(PID) / f"code-0-{before['execution']['id']}.stdout").unlink()
    audit = scenario.audit.read_bytes()
    again = scenario.worker()
    assert again.run() == 2
    assert again.entry(PID)["stage"] == "STOPPED"
    assert again.entry(PID)["step_attempt_counts"] == before["step_attempt_counts"]
    assert scenario.audit.read_bytes() == audit


@pytest.mark.parametrize("reason,published,partial,legacy", [
    (PI_TIMEOUT, True, True, True),
    (PI_TIMEOUT, False, False, False),
    (CODEX_TIMEOUT, True, True, False),
    (CODEX_TIMEOUT, False, False, True),
])
def test_coding_deadline_recovers_with_new_timeout(scenario, reason, published, partial, legacy):
    # Exercise the real adapter timeout against a disposable child process.
    # Older journals lacked the deadline field; Codex used PROTOCOL.
    update_attempt = engine.DefaultOrchestrator._update_attempt
    execution_error = engine.execution_error

    def update_without_deadline(self, pid, **fields):
        if legacy:
            fields.pop("coding_timeout_seconds", None)
        return update_attempt(self, pid, **fields)

    def historical_classification(exc):
        if legacy and str(exc) == "CODEX_CODING_TIMEOUT":
            return "PROTOCOL", "CODEX_CODING_TIMEOUT"
        return execution_error(exc)

    with (patch.object(engine.DefaultOrchestrator, "_update_attempt", update_without_deadline),
          patch.object(engine, "execution_error", side_effect=historical_classification)):
        before = scenario.stop(reason, published=published, partial=partial)
    old = before["execution"]
    expected_category = "PROTOCOL" if legacy and reason == CODEX_TIMEOUT else "ENVIRONMENT"
    assert old["step_result"]["failure_category"] == expected_category
    if legacy:
        assert "coding_timeout_seconds" not in old
    else:
        assert old["coding_timeout_seconds"] == 2
    audit = scenario.audit.read_bytes()
    hint = recovery_guidance.entry_hint(PID, before)
    assert hint.code == "CODING_RECOVERY_PENDING"
    assert "steps.code.timeout_seconds" in hint.message
    assert hint.command() == "grind run"
    roadmap = scenario.context.roadmap.read_bytes()
    # New deadline applies only to the new invocation. Preserve old inputs.
    scenario.context = replace(scenario.context, coding_settings=replace(
        scenario.context.coding_settings, timeout_seconds=30,
    ))
    again = scenario.worker()
    seen = []
    execute = scenario.coder.execute

    def capture(task):
        seen.append(task.timeout_seconds)
        return execute(task)

    with patch.object(type(scenario.coder), "execute", side_effect=capture):
        assert again.run() == 0
    assert seen == [30]
    after = again.entry(PID)
    assert after["stage"] == "DONE"
    assert after["pr_number"] == 173
    assert after["step_attempt_counts"]["code"] == before["step_attempt_counts"]["code"] + 1
    assert after["fixups"] == before["fixups"] + int(partial)
    assert "provider_backoff" not in after
    assert scenario.audit.read_bytes() == audit
    assert scenario.context.roadmap.read_bytes() == roadmap
    assert all(task.timeout_seconds == again.config["command_timeout_seconds"]
               for task in scenario.planner.calls + scenario.reviewer.calls)
    expected = (["published"] if published else []) + (["partial"] if partial else []) + ["finished"]
    assert (scenario.wt / "src/file.py").read_text().splitlines() == expected
    new_coding = json.loads(again._attempt_path(PID, after["latest_coding_attempt"]).read_text())
    assert new_coding["coding_timeout_seconds"] == 30
    assert after["latest_coding_attempt"] != old["id"]


@pytest.mark.parametrize("problem", ["active", "scope", "category", "provider"])
def test_timeout_recovery_refuses_unproven_evidence(scenario, problem):
    before = scenario.stop(PI_TIMEOUT, published=True, partial=True)
    worker = scenario.workers[-1]
    record = before["execution"]
    if problem == "active":
        record["process"] = process_identity(os.getpid())
        worker._save_attempt(PID)
    elif problem == "scope":
        (scenario.wt / "unauthorized").write_text("preserve")
    elif problem == "category":
        record["step_result"]["failure_category"] = "PROTOCOL"
        before["last_step_result"] = record["step_result"].copy()
        before["step_results"][-1] = record["step_result"].copy()
        worker._save_attempt(PID)
    else:
        record["provider_failure"] = {"code": "PROVIDER_TIMEOUT"}
        worker._save_attempt(PID)
    audit = scenario.audit.read_bytes()
    again = scenario.worker()
    assert again.run() == 2
    assert again.entry(PID)["stage"] == "STOPPED"
    assert again.entry(PID)["step_attempt_counts"] == before["step_attempt_counts"]
    assert scenario.audit.read_bytes() == audit


@pytest.mark.parametrize("problem", [
    "audit", "active", "plan", "prompt", "scope", "branch", "closed", "head", "feedback",
    "result.json", "report.md", "rename",
])
def test_refuse_unsafe_recovery_without_consuming_another_attempt(scenario, problem, capsys):
    before = scenario.stop(published=problem in ("closed", "feedback"))
    record = before["execution"]
    if problem == "audit":
        scenario.audit.write_text("{}")
    elif problem == "active":
        record["process"] = process_identity(os.getpid())
        scenario.workers[-1]._save_attempt(PID)
    elif problem == "plan":
        (scenario.workers[-1].artifact(PID) / before["active_plan"]).write_text("tampered")
    elif problem == "prompt":
        Path(record["prompt_input"]["path"]).write_text("tampered")
    elif problem == "scope":
        (scenario.wt / "unauthorized").write_text("preserve")
    elif problem == "rename":
        engine.git(scenario.wt, "mv", "roadmap.md", "src/moved.md")
    elif problem == "feedback":
        (scenario.workers[-1].artifact(PID) / before["active_feedback"]).write_text("{}")
    elif problem in ("result.json", "report.md"):
        (scenario.workers[-1].artifact(PID) / f"code-0-{record['id']}.{problem}").write_text("conflict")
    elif problem == "branch":
        engine.git(scenario.wt, "switch", "-c", "unexpected")
    elif problem == "closed":
        scenario.pr_state = "CLOSED"
    elif problem == "head":
        engine.git(scenario.wt, "commit", "--allow-empty", "-m", "unexpected")
    again = scenario.worker()
    assert again.run() == 2
    expected_refusal = (
        "RECOVERY_ATTEMPT_OBSERVATION_INVALID"
        if problem == "audit" else "RECOVERY_CODING_RETRY_REFUSED"
    )
    assert expected_refusal in capsys.readouterr().err
    assert again.entry(PID)["stage"] == "STOPPED"
    assert again.entry(PID)["step_attempt_admissions"] == before["step_attempt_admissions"]
    assert again.entry(PID)["execution"] == record


def test_budget_exhaustion_keeps_failed_attempt_available_for_limit_increase(scenario):
    scenario.context = replace(scenario.context, attempt_limits={"code": 1, "plan": 3, "review": 3})
    before = scenario.stop()
    again = scenario.worker()
    assert again.run() == 2
    assert again.entry(PID)["step_attempt_counts"] == before["step_attempt_counts"]
    scenario.context = replace(scenario.context, attempt_limits={"code": 2, "plan": 3, "review": 3})
    assert scenario.worker().run() == 0


def test_new_invocation_obeys_attempt_route_and_preserves_old_identity(scenario):
    codex = CodexCodingAdapter(executable=str(scenario.script))
    scenario.planner.identity = scenario.reviewer.identity = codex.identity
    scenario.context = replace(scenario.context, attempt_routes={
        "plan": {"default": codex.identity(), "overrides": []},
        "review": {"default": codex.identity(), "overrides": []},
        "code": {"default": scenario.coder.identity(), "overrides": [{"from_attempt": 2, "identity": codex.identity()}]},
    })
    scenario.stop()
    scenario.script_agent(successful_stream(), "finished\n")
    again = scenario.worker()
    with patch.object(engine, "make_adapter", return_value=codex):
        assert again.run() == 0
    attempts = [a for a in again.entry(PID)["step_attempt_admissions"] if a["step"] == "code"]
    assert [(a["number"], a["selected_adapter"]["adapter"], a["from_attempt"]) for a in attempts] == [
        (1, "pi", None), (2, "codex", 2)]
    assert json.loads(scenario.audit.read_text())["agent_identity"] == scenario.coder.identity()


def _apply_toml(scenario, *, limit, threshold):
    path = scenario.context.repo / "grind.toml"
    path.write_text(
        '[steps.plan]\nmax_attempts = 12\n'
        '[steps.review]\nmax_attempts = 12\n'
        '[steps.code]\nadapter = "pi"\nprovider = "deepseek"\nmodel = "deepseek-flash"\n'
        'reasoning_effort = "high"\n'
        f'max_attempts = {limit}\n'
        '[[steps.code.overrides]]\n'
        f'from_attempt = {threshold}\nadapter = "codex"\nmodel = "gpt-6-sol"\nreasoning_effort = "high"\n'
        '[steps.code.backoff]\nenabled = false\n'
    )
    conf = load_config(path)
    scenario.context = replace(
        scenario.context, attempt_routes=conf.attempt_routes,
        attempt_limits={key: conf.attempt_limits[key] for key in ("plan", "code", "review")},
        configuration_sha256=conf.sha256, configuration_definition_sha256=conf.definition_sha256,
        configuration_definition_data=conf.definition_data,
    )
    return conf


def test_changed_toml_applies_only_to_future_coding_attempts(scenario):
    # Real parsed TOML. Keep the old routed Codex audit even though the next
    # attempt resolves under Pi and the limit/override threshold both change.
    codex = CodexCodingAdapter(executable=str(scenario.script))
    pi = PiAdapter(executable=str(scenario.script))
    scenario.planner.identity = scenario.reviewer.identity = codex.identity
    old = _apply_toml(scenario, limit=5, threshold=1)
    scenario.stop(CODEX_EMPTY, published=True)
    for _ in range(3):
        scenario.script_agent(successful_stream(""))
        assert scenario.worker().run() == 2
    failed = scenario.workers[-1]
    before = failed.entry(PID)
    assert before["step_attempt_counts"]["code"] == 5
    old_attempt = before["execution"]
    audit = failed._attempt_path(PID, old_attempt["id"])
    saved = audit.read_bytes()
    new = _apply_toml(scenario, limit=12, threshold=10)
    scenario.coder = pi
    scenario.script_agent(good_events(pi.model, pi.provider), "finished\n")
    again = scenario.worker()
    assert again.run() == 0
    entry = again.entry(PID)
    attempts = [item for item in entry["step_attempt_admissions"] if item["step"] == "code"]
    assert len(attempts) == 6
    assert attempts[4]["selected_adapter"] == codex.identity()
    assert attempts[4]["from_attempt"] == 1
    assert attempts[5]["selected_adapter"] == pi.identity()
    assert attempts[5]["from_attempt"] is None
    assert attempts[4]["configuration_revision"] != attempts[5]["configuration_revision"]
    revisions = again.state["configuration_revisions"]
    assert revisions[attempts[4]["configuration_revision"]]["raw_sha256"] == old.sha256
    assert revisions[attempts[5]["configuration_revision"]]["raw_sha256"] == new.sha256
    assert old_attempt["attempt_budget"]["limit"] == 5
    assert entry["pr_number"] == 173 and entry["stage"] == "DONE"
    assert audit.read_bytes() == saved


@pytest.mark.parametrize("partial", [False, True])
def test_terminal_turn_failure_requires_explicit_revised_plan(scenario, partial):
    before = scenario.stop(CODEX_TURN_FAILED, published=True, partial=partial)
    saved = scenario.audit.read_bytes()
    hint = recovery_guidance.entry_hint(PID, before)
    assert hint.action == "coding"
    assert recovery_guidance.infer_resume_pr(scenario.workers[-1].state) == PID
    assert scenario.worker().run() == 2
    assert scenario.worker().resume(pr_id=PID) == 2
    assert scenario.audit.read_bytes() == saved
    correction = b"Correct the remaining test fixture; retain the existing authorized scope."
    corrected = VALID_PLAN + "\nCorrect the remaining test fixture."
    with patch.object(scenario.planner, "execute", return_value={
        "status": "READY", "plan_markdown": corrected,
    }) as planning:
        again = scenario.worker()
        assert again.resume(pr_id=PID, prompt=correction) == 0
    assert planning.call_count == 1
    assert correction.decode() in planning.call_args.args[0].prompt
    entry = again.entry(PID)
    assert entry["pr_number"] == 173 and entry["stage"] == "DONE"
    assert entry["fixups"] == before["fixups"] + 1
    assert entry["step_attempt_counts"]["code"] == before["step_attempt_counts"]["code"] + 1
    assert entry["active_plan"] != before["active_plan"]
    assert scenario.audit.read_bytes() == saved
    feedback = json.loads((again.artifact(PID) / entry["active_feedback"]).read_text())
    assert feedback["source"] == "operator_coding_recovery"
    assert correction.decode() in feedback["findings"][0]["required_fix"]
    expected = ["published"] + (["partial"] if partial else []) + ["finished"]
    assert (scenario.wt / "src/file.py").read_text().splitlines() == expected


def test_policy_rejection_is_not_an_automatic_retry(scenario):
    before = scenario.stop(CODEX_TURN_FAILED,
                           failure_message="This content was flagged for possible cybersecurity risk.")
    saved = scenario.audit.read_bytes()
    again = scenario.worker()
    assert again.run() == 2
    assert again.entry(PID) == before
    assert scenario.audit.read_bytes() == saved


def test_corrected_plan_cannot_replay_unchanged_plan(scenario):
    before = scenario.stop(CODEX_TURN_FAILED)
    saved = scenario.audit.read_bytes()
    again = scenario.worker()
    # FakePlanner normally returns the original plan. It must not be accepted
    # as a correction, even though it meets the normal structural schema.
    assert again.resume(pr_id=PID, prompt=b"Investigate the failure and revise the scope.") == 2
    assert again.entry(PID)["step_attempt_counts"]["code"] == before["step_attempt_counts"]["code"]
    assert scenario.audit.read_bytes() == saved


def test_explicit_coding_recovery_revalidates_pending_handoff(scenario):
    from codegrinder import coding_recovery

    before = scenario.stop(CODEX_TURN_FAILED, published=True, partial=True)
    saved = scenario.audit.read_bytes()
    admitted = scenario.worker()
    coding_recovery.admit(admitted, admitted.config["prs"][0],
                          correction=b"Correct the remaining test fixture.")
    assert admitted.entry(PID)["stage"] == "REPLAN"
    assert admitted.entry(PID)["step_attempt_counts"] == before["step_attempt_counts"]
    (scenario.wt / "src/file.py").write_text("changed after admission\n")
    again = scenario.worker()
    assert again.run() == 2
    assert again.entry(PID)["step_attempt_counts"] == before["step_attempt_counts"]
    assert scenario.audit.read_bytes() == saved


@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("modify", [False, True])
def test_interruption_after_admission_rechecks_snapshot_without_repeating_transition(scenario, partial, modify):
    before = scenario.stop(LEGACY, published=True, partial=partial)
    admitted = scenario.worker()
    admitted.recover_interrupted()
    target = "REPLAN" if partial else "CODE_FIXUP"
    assert admitted.entry(PID)["stage"] == target
    assert admitted.entry(PID)["step_attempt_counts"] == before["step_attempt_counts"]
    revision = before["fixups"] + int(partial)
    assert admitted.entry(PID)["fixups"] == revision
    admitted.logs.close()
    if modify:
        (scenario.wt / "src/file.py").write_text("changed after admission\n")
    again = scenario.worker()
    assert again.run() == (2 if modify else 0)
    final = again.entry(PID)
    assert final["fixups"] == revision
    assert final["step_attempt_counts"]["code"] == before["step_attempt_counts"]["code"] + int(not modify)
    assert len([e for e in final["history"] if e["from"] == "STOPPED" and e["to"] == target]) == 1
    if modify:
        assert final["step_attempt_admissions"] == before["step_attempt_admissions"]
        assert (scenario.wt / "src/file.py").read_text() == "changed after admission\n"
    else:
        assert "pending_coding_recovery" not in final


@pytest.mark.parametrize("hold", [False, True])
def test_unrelated_abort_or_held_roadmap_cannot_trigger_recovery(scenario, hold):
    before = scenario.stop(FAILED if hold else ABORTED)
    if hold:
        roadmap = scenario.context.roadmap
        roadmap.write_text(roadmap.read_text().replace("pending", "blocked"))
    else:
        assert recovery_guidance.entry_hint(PID, before).action == "manual"
    again = scenario.worker()
    assert again.run() == 2
    assert again.entry(PID) == before


def test_existing_unpublished_verification_edits_are_part_of_the_fixup_baseline(scenario):
    roadmap = scenario.context.roadmap
    roadmap.write_text(roadmap.read_text().replace(
        "test -s src/file.py", 'grep -q finished src/file.py || { echo "test failed"; exit 1; }'))
    scenario.reviewer.first_review_requires_changes = False
    scenario.script_agent(good_events(scenario.coder.model, scenario.coder.provider), "incomplete\n")
    worker = scenario.worker()
    for stage in ("PLAN", "CODE", "VERIFY", "REPLAN"):
        assert worker.entry(PID)["stage"] == stage
        assert worker.advance(worker.config["prs"][0])
    scenario.script_agent(failed_retry_events())
    assert worker.run() == 2
    record = worker.entry(PID)["execution"]
    assert record["stage"] == "CODE_FIXUP" and record["baseline"]["dirty"]
    scenario.script_agent(good_events(scenario.coder.model, scenario.coder.provider), "finished\n")
    again = scenario.worker()
    assert again.run() == 0
    assert again.entry(PID)["fixups"] == 1
    assert (again.wt(PID) / "src/file.py").read_text() == "incomplete\nfinished\n"


def test_plain_run_reopens_legacy_explicit_guide_under_the_runner_lock(scenario, monkeypatch):
    context = scenario.context
    monkeypatch.chdir(context.repo)
    monkeypatch.setenv("XDG_STATE_HOME", str(context.state_dir))
    monkeypatch.setattr(cli, "AuthenticationMonitor", lambda *_: None)
    monkeypatch.setattr(GrindConfig, "adapters", lambda _: (scenario.planner, scenario.coder, scenario.reviewer))
    (context.repo / "grind.toml").write_text(
        '[plan.roadmap]\npath = "roadmap.md"\n[steps.code.backoff]\nenabled = false\n'
    )
    scenario.reviewer.first_review_requires_changes = False
    scenario.script_agent(failed_retry_events(), "partial\n")
    mask = os.umask(0o077)
    try:
        with patch.object(PiCompletion, "finish", side_effect=PiCompletionError("RETRY_OR_RUN_PENDING")):
            assert cli.main(["run", "--guide", str(context.guide)]) == 2
        state = cli.state_directory(context.repo, context.roadmap) / "state.json"
        checkpoint = json.loads(state.read_text())
        assert checkpoint["prs"][PID]["stopped_reason"] == LEGACY
        # Pre-upgrade checkpoints retained the source and digest only.
        checkpoint.pop("guide_explicit", None)
        state.write_text(json.dumps(checkpoint))
        scenario.script_agent(good_events(scenario.coder.model, scenario.coder.provider), "finished\n")
        assert cli.main(["run"]) == 0
        saved = json.loads(state.read_text())
        assert saved["prs"][PID]["stage"] == "DONE"
        assert saved["guide_sha256"] == checkpoint["guide_sha256"]
        assert "Original planning guide" in scenario.planner.calls[-1].prompt
    finally:
        os.umask(mask)


def test_coding_recovery_adopts_new_guide_without_rewriting_old_attempt(scenario):
    before = scenario.stop(EMPTY, published=True, partial=True)
    first = scenario.workers[-1]
    record = before["execution"]
    old_audit = scenario.audit.read_bytes()
    old_plan = first.artifact(PID) / before["active_plan"]
    old_plan_bytes = old_plan.read_bytes()
    old_prompt = Path(record["prompt_input"]["path"])
    old_manifest = Path(record["prompt_input"]["manifest_path"])
    prompt_bytes, manifest_bytes = old_prompt.read_bytes(), old_manifest.read_bytes()
    old_revision = first.state["configuration_revisions"][record["configuration_revision"]]
    # Select the project's version-controlled guide, as with [plan.guide].path.
    project_guide = scenario.context.repo / "detailed-guide.md"
    project_guide.write_text("Updated project planning guide")
    scenario.context = replace(scenario.context, guide=project_guide)
    again = scenario.worker()
    assert again.guide_hash != first.guide_hash
    assert again.run() == 0
    assert again.entry(PID)["stage"] == "DONE"
    assert again.entry(PID)["pr_number"] == before["pr_number"]
    assert "Updated project planning guide" in scenario.planner.calls[-1].prompt
    assert "Updated project planning guide" in scenario.reviewer.calls[-1].prompt
    assert "Original planning guide" not in scenario.planner.calls[-1].prompt
    assert old_plan.read_bytes() == old_plan_bytes
    assert scenario.audit.read_bytes() == old_audit
    assert old_prompt.read_bytes() == prompt_bytes
    assert old_manifest.read_bytes() == manifest_bytes
    assert first.guide_snapshot.read_bytes() == b"Original planning guide"
    assert again.guide_snapshot.read_bytes() == b"Updated project planning guide"
    assert again.state["configuration_revisions"][record["configuration_revision"]] == old_revision
    for task in (scenario.planner.calls[-1], scenario.reviewer.calls[-1]):
        manifest = json.loads(Path(task.prompt_input.manifest_path).read_text())
        guides = [source for source in manifest["sources"] if source["role"] == "effective_authoring_guide"]
        assert len(guides) == 1
        assert guides[0]["sha256"] == again.guide_hash
        assert guides[0]["path"] == str(again.guide_snapshot)
        audit = json.loads(again._attempt_path(PID, task.attempt_id).read_text())
        revision = again.state["configuration_revisions"][audit["configuration_revision"]]
        assert revision["authoring_guide"]["sha256"] == again.guide_hash


def test_diagnose_historical_coding_failure_after_replan(scenario, monkeypatch, capsys):
    from codegrinder.coding_diagnostics import CYBER_NOTICE, diagnose

    before = scenario.stop(CODEX_TURN_FAILED, published=True, partial=True,
                           failure_message=CYBER_NOTICE + " private-provider-detail")
    original = scenario.workers[-1]
    aid = before["execution"]["id"]
    saved_audit = scenario.audit.read_bytes()
    # The planner's identical plan blocks recovery; the latest checkpoint is
    # no longer the failed coding attempt. Its historical evidence persists.
    again = scenario.worker()
    assert again.resume(pr_id=PID, prompt=b"Review the remaining authorized requirements.") == 2
    assert again.entry(PID)["execution"]["id"] != aid
    before_bytes = again.state_file.read_bytes()
    report = diagnose(scenario.context.state_dir, PID)
    assert report["attempt_id"] == aid
    assert report["failed_stage"] == "CODE_FIXUP"
    assert report["current_stage"] == "STOPPED"
    assert report["historical_agent"]["adapter"] == "codex"
    assert report["classification"] == "POSSIBLE_CYBERSECURITY_RISK"
    assert report["provider_notice"] == CYBER_NOTICE
    assert report["trigger"] == report["scope"] == "UNKNOWN"
    assert report["admission"] == "NO_AUTHORIZATION"
    assert report["evidence_status"] == "LOCAL_TRANSCRIPT_OBSERVED"
    assert Path(report["inputs"]["plan"]).name == "plan-fixup-1.md"
    assert Path(report["stdout"]).name == f"fixup-1-{aid}.stdout"
    assert "private-provider-detail" not in json.dumps(report)
    assert diagnose(scenario.context.state_dir, PID, attempt=aid) == report
    monkeypatch.setattr(cli, "_repo_root", lambda: scenario.context.repo)
    monkeypatch.setattr(cli, "state_directory", lambda *_: scenario.context.state_dir)
    monkeypatch.setattr(cli, "DefaultOrchestrator", Mock(side_effect=AssertionError("no orchestrator")))
    monkeypatch.setattr(GrindConfig, "adapters", Mock(side_effect=AssertionError("no adapters")))
    conf = scenario.context.repo / "diagnostic.toml"
    conf.write_text("")
    capsys.readouterr()
    assert cli.main(["diagnose", "--pr", PID, "--attempt", aid, "--local-only", "--conf", str(conf),
                     "--roadmap", str(scenario.context.roadmap)]) == 0
    assert json.loads(capsys.readouterr().out) == report
    assessor = Mock(return_value={"status": "AVAILABLE", "authority": "MODEL_ADVISORY_ONLY"})
    monkeypatch.setattr("codegrinder.coding_diagnostics.assess_security_notice", assessor)
    assert cli.main(["diagnose", "--pr", PID, "--attempt", aid, "--conf", str(conf),
                     "--roadmap", str(scenario.context.roadmap)]) == 0
    assessed = json.loads(capsys.readouterr().out)
    assert assessed["provider_assessment"]["status"] == "AVAILABLE"
    assert assessed["admission"] == "NO_AUTHORIZATION"
    assert assessed["trigger"] == "UNKNOWN"
    assessor.assert_called_once()
    identity, notice, evidence = assessor.call_args.args
    assert identity == original.coder.identity()
    assert notice == CYBER_NOTICE
    assert evidence["failed_stage"] == "CODE_FIXUP"
    assert evidence["inputs"]["provenance"] == "VERIFIED_LOCAL_PINS"
    assert assessed["provider_assessment"]["identity_source"] == "HISTORICAL"
    assert cli.main(["diagnose", "--pr", PID, "--attempt", aid, "--conf", str(conf),
                     "--roadmap", str(scenario.context.roadmap), "--provider", "codex",
                     "--reasoning_effort", "xhigh"]) == 0
    overridden = json.loads(capsys.readouterr().out)
    assert overridden["historical_agent"] == report["historical_agent"]
    assert overridden["provider_assessment"]["identity_source"] == "EXPLICIT_OVERRIDE"
    requested = overridden["provider_assessment"]["requested_identity"]
    assert requested == {**identity, "reasoning_effort": "xhigh"}
    assert assessor.call_args.args[0] == requested
    assert overridden["admission"] == "NO_AUTHORIZATION"
    assert again.state_file.read_bytes() == before_bytes
    assert scenario.audit.read_bytes() == saved_audit
    assert original.entry(PID)["execution"]["id"] == aid


def test_diagnose_refuses_tampered_prompt_without_fabricating_classification(scenario):
    from codegrinder.coding_diagnostics import CYBER_NOTICE, diagnose

    before = scenario.stop(CODEX_TURN_FAILED, failure_message=CYBER_NOTICE)
    path = Path(before["execution"]["prompt_input"]["path"])
    path.write_text("tampered")
    report = diagnose(scenario.context.state_dir, PID)
    assert report["evidence_status"] == "MISSING_INVALID_OR_UNSAFE_EVIDENCE"
    assert report["classification"] == "RESTRICTION_UNDETERMINED"


class BackoffClock:
    """A deterministic wall/monotonic clock; no test waits for a real outage."""

    def __init__(self):
        self.now = 1000.0
        self.delays = []

    def time(self):
        return self.now

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.delays.append(seconds)
        self.now += seconds


def enable_backoff(scenario, monkeypatch, *, window=30):
    clock = BackoffClock()
    monkeypatch.setattr(provider_backoff, "time", clock)
    scenario.context = replace(
        scenario.context, coding_settings=CodingSettings(BackoffSettings(
            initial_delay_seconds=2, max_delay_seconds=8, max_elapsed_seconds=window, jitter=False,
        )),
    )
    return clock


@pytest.mark.parametrize("partial", [False, True])
def test_provider_backoff_reuses_failed_attempt_and_existing_pr(scenario, monkeypatch, partial):
    before = scenario.stop(FAILED, published=True, partial=partial)
    old = scenario.audit.read_bytes()
    clock = enable_backoff(scenario, monkeypatch)
    responses = iter([PreflightResult.failed("PROVIDER_UNAVAILABLE"),
                      PreflightResult.failed("PROVIDER_RATE_LIMITED"), PreflightResult.passed(),
                      PreflightResult.passed()])
    monkeypatch.setattr(PiAdapter, "preflight", lambda *_: next(responses))
    restarted = scenario.worker()
    assert restarted.run() == 0
    after = restarted.entry(PID)
    assert after["stage"] == "DONE"
    assert after["pr_number"] == before["pr_number"]
    assert after["step_attempt_counts"]["code"] == before["step_attempt_counts"]["code"] + 1
    assert after["fixups"] == before["fixups"] + int(partial)
    assert "provider_backoff" not in after
    assert scenario.audit.read_bytes() == old
    assert clock.delays == [2.0, 4.0, 8.0]


def test_provider_backoff_exhaustion_restarts_same_checkpoint(scenario, monkeypatch):
    before = scenario.stop(FAILED, published=True, partial=True)
    old = scenario.audit.read_bytes()
    clock = enable_backoff(scenario, monkeypatch, window=10)
    monkeypatch.setattr(PiAdapter, "preflight", lambda *_: PreflightResult.failed("PROVIDER_UNAVAILABLE"))
    first = scenario.worker()
    assert first.run() == 2
    after = first.entry(PID)
    assert after["stage"] == "STOPPED"
    assert after["provider_backoff"]["status"] == "EXHAUSTED"
    assert after["provider_backoff"]["deadline"] == 1010.0
    assert after["step_attempt_counts"] == before["step_attempt_counts"]
    assert after["fixups"] == before["fixups"]
    assert recovery_guidance.entry_hint(PID, after).code == "PROVIDER_BACKOFF_EXHAUSTED"
    assert clock.now <= 1010.0
    monkeypatch.setattr(PiAdapter, "preflight", lambda *_: PreflightResult.passed())
    assert scenario.worker().run() == 0
    assert scenario.audit.read_bytes() == old


def test_interrupt_during_wait_preserves_original_deadline(scenario, monkeypatch):
    before = scenario.stop(FAILED, published=True)
    clock = enable_backoff(scenario, monkeypatch)
    first = scenario.worker()
    first.recover_interrupted()
    saved = dict(first.entry(PID)["provider_backoff"])
    original_sleep = clock.sleep

    def interrupted(seconds):
        clock.now += 1
        raise KeyboardInterrupt

    monkeypatch.setattr(clock, "sleep", interrupted)
    with pytest.raises(KeyboardInterrupt):
        first.process()
    monkeypatch.setattr(clock, "sleep", original_sleep)
    monkeypatch.setattr(PiAdapter, "preflight", lambda *_: PreflightResult.passed())
    again = scenario.worker()
    assert again.entry(PID)["provider_backoff"] == saved
    assert again.run() == 0
    assert clock.delays == [1.0]
    assert again.entry(PID)["step_attempt_counts"]["code"] == before["step_attempt_counts"]["code"] + 1


def test_selected_preflight_outage_waits_without_consuming_coding_attempt(scenario, monkeypatch):
    clock = enable_backoff(scenario, monkeypatch)
    scenario.reviewer.first_review_requires_changes = False
    scenario.script_agent(good_events(scenario.coder.model, scenario.coder.provider), "finished\n")
    responses = iter([PreflightResult.failed("PROVIDER_UNAVAILABLE"),
                      PreflightResult.passed(), PreflightResult.passed()])
    monkeypatch.setattr(PiAdapter, "preflight", lambda *_: next(responses))
    worker = scenario.worker()
    assert worker.run() == 0
    assert worker.entry(PID)["step_attempt_counts"]["code"] == 1
    assert worker.entry(PID)["fixups"] == 0
    assert clock.delays == [2.0]
    results = [r for r in worker.entry(PID)["step_results"] if r["stage"] == "CODE"]
    assert [r["execution_status"] for r in results] == ["FAILED", "SUCCEEDED"]


def test_repeated_outage_after_probe_keeps_deadline(scenario, monkeypatch):
    scenario.context = replace(scenario.context, attempt_limits={"code": 8, "plan": 8, "review": 8})
    before = scenario.stop(FAILED, published=True)
    clock = enable_backoff(scenario, monkeypatch, window=10)
    scenario.script_agent(failed_retry_events())
    responses = iter([PreflightResult.passed(), PreflightResult.passed(),
                      PreflightResult.failed("PROVIDER_UNAVAILABLE")])
    monkeypatch.setattr(PiAdapter, "preflight", lambda *_: next(responses))
    worker = scenario.worker()
    assert worker.run() == 2
    after = worker.entry(PID)
    assert after["provider_backoff"]["status"] == "EXHAUSTED"
    assert after["provider_backoff"]["deadline"] == 1010.0
    assert after["step_attempt_counts"]["code"] == before["step_attempt_counts"]["code"] + 1
    assert clock.now <= 1010.0


@pytest.mark.parametrize("stage", ["PLAN", "CODE", "REVIEW", "REPLAN", "CODE_FIXUP"])
def test_model_probe_timeout_retries_selected_stage_without_agent_admission(scenario, monkeypatch, stage):
    clock = enable_backoff(scenario, monkeypatch)
    scenario.planner.supports_preflight_backoff = True
    scenario.reviewer.supports_preflight_backoff = True
    scenario.reviewer.first_review_requires_changes = stage in ("REPLAN", "CODE_FIXUP")
    scenario.script_agent(good_events(scenario.coder.model, scenario.coder.provider), "qualified\n")
    worker = scenario.worker()
    failed = []
    wait_counts = []
    phase = provider_backoff.AGENT_STEPS[stage]
    probes = []

    def preflight(task):
        current = worker.entry(PID)
        if task.phase == phase and current["stage"] == stage and not failed:
            failed.append(dict(current["step_attempt_counts"]))
            return PreflightResult.failed("MODEL_PROBE_TIMEOUT")
        if current["stage"] == "STOPPED":
            probes.append(task)
            wait_counts.append(dict(current["step_attempt_counts"]))
        return PreflightResult.passed()

    scenario.planner.preflight.side_effect = preflight
    scenario.reviewer.preflight.side_effect = preflight
    monkeypatch.setattr(PiAdapter, "preflight", lambda self, task: preflight(task))
    assert worker.run() == 0
    entry = worker.entry(PID)
    assert len(failed) == 1 and wait_counts == failed
    assert len(probes) == 1 and probes[0].phase == phase
    assert clock.delays == [2.0]
    results = [r for r in entry["step_results"] if r["stage"] == stage]
    failure = next(r for r in results if r["execution_status"] == "FAILED")
    audit = json.loads(worker._attempt_path(PID, failure["attempt_id"]).read_text())
    assert audit["launch_state"] == "NOT_STARTED"
    assert audit["preflight_reason"] == "MODEL_PROBE_TIMEOUT"
    assert not any(x["attempt_id"] == audit["id"] for x in entry["step_attempt_admissions"])
    assert "provider_backoff" not in entry


def test_plan_probe_interrupt_and_restart_preserves_wait(scenario, monkeypatch):
    clock = enable_backoff(scenario, monkeypatch)
    scenario.planner.supports_preflight_backoff = True
    scenario.reviewer.first_review_requires_changes = False
    scenario.script_agent(good_events(scenario.coder.model, scenario.coder.provider), "qualified\n")
    scenario.planner.preflight.return_value = PreflightResult.failed("MODEL_PROBE_TIMEOUT")
    first = scenario.worker()
    original_sleep = clock.sleep

    def interrupted(seconds):
        clock.now += 1
        raise KeyboardInterrupt

    with monkeypatch.context() as patcher:
        patcher.setattr(clock, "sleep", interrupted)
        with pytest.raises(KeyboardInterrupt):
            first.process()
    entry = first.entry(PID)
    saved = dict(entry["provider_backoff"])
    failed_audit = first._attempt_path(PID, entry["execution"]["id"])
    original_audit = failed_audit.read_bytes()
    assert saved["stage"] == "PLAN"
    assert entry["step_attempt_counts"]["plan"] == 0
    assert scenario.planner.calls == []
    monkeypatch.setattr(clock, "sleep", original_sleep)
    scenario.planner.preflight.return_value = PreflightResult.passed()
    second = scenario.worker()
    assert second.entry(PID)["provider_backoff"] == saved
    assert second.run() == 0
    assert clock.delays == [1.0]
    assert second.entry(PID)["step_attempt_counts"]["plan"] == 1
    assert failed_audit.read_bytes() == original_audit


def test_plan_probe_exhaustion_and_nontransient_failure(scenario, monkeypatch):
    clock = enable_backoff(scenario, monkeypatch, window=10)
    scenario.planner.supports_preflight_backoff = True
    scenario.reviewer.preflight = Mock(return_value=PreflightResult.passed())
    scenario.planner.preflight.return_value = PreflightResult.failed("MODEL_PROBE_TIMEOUT")
    first = scenario.worker()
    assert first.run() == 2
    entry = first.entry(PID)
    assert entry["provider_backoff"]["status"] == "EXHAUSTED"
    assert entry["provider_backoff"]["deadline"] == 1010
    assert clock.now <= 1010
    assert entry["step_attempt_counts"]["plan"] == 0
    assert scenario.planner.calls == []
    assert recovery_guidance.entry_hint(PID, entry).code == "PROVIDER_BACKOFF_EXHAUSTED"
    scenario.planner.preflight.return_value = PreflightResult.failed("MODEL_PROBE_UNVERIFIED")
    second = scenario.worker()
    calls = scenario.planner.preflight.call_count
    assert second.run() == 2
    assert scenario.planner.preflight.call_count == calls + 1
    assert second.entry(PID)["step_attempt_counts"]["plan"] == 0


def test_interrupted_recovery_model_probe_retains_probe_count_and_schedule(scenario, monkeypatch):
    clock = enable_backoff(scenario, monkeypatch)
    scenario.planner.supports_preflight_backoff = True
    scenario.reviewer.preflight = Mock(return_value=PreflightResult.passed())
    scenario.reviewer.first_review_requires_changes = False
    scenario.script_agent(good_events(scenario.coder.model, scenario.coder.provider), "qualified\n")
    scenario.planner.preflight.side_effect = [
        PreflightResult.failed("MODEL_PROBE_TIMEOUT"), KeyboardInterrupt(),
    ]
    first = scenario.worker()
    with pytest.raises(KeyboardInterrupt):
        first.process()
    saved = dict(first.entry(PID)["provider_backoff"])
    assert saved["probes"] == 1
    assert saved["next_probe_at"] == 1006
    assert saved["deadline"] == 1030
    assert first.entry(PID)["step_attempt_counts"]["plan"] == 0
    scenario.planner.preflight.side_effect = None
    scenario.planner.preflight.return_value = PreflightResult.passed()
    second = scenario.worker()
    assert second.entry(PID)["provider_backoff"] == saved
    assert second.run() == 0
    assert clock.delays == [2.0, 4.0]


def test_preflight_wait_refuses_tampered_source_before_new_probe(scenario, monkeypatch):
    clock = enable_backoff(scenario, monkeypatch)
    scenario.planner.supports_preflight_backoff = True
    scenario.reviewer.preflight = Mock(return_value=PreflightResult.passed())
    scenario.planner.preflight.return_value = PreflightResult.failed("MODEL_PROBE_TIMEOUT")
    first = scenario.worker()
    with monkeypatch.context() as patcher:
        patcher.setattr(clock, "sleep", Mock(side_effect=KeyboardInterrupt()))
        with pytest.raises(KeyboardInterrupt):
            first.process()
    entry = first.entry(PID)
    audit = first._attempt_path(PID, entry["execution"]["id"])
    record = json.loads(audit.read_text())
    audit.write_text(json.dumps({**record, "finished_at": "tampered"}))
    calls = scenario.planner.preflight.call_count
    second = scenario.worker()
    assert second.run() == 2
    assert scenario.planner.preflight.call_count == calls
    assert second.entry(PID)["stage"] == "STOPPED"
    assert second.entry(PID)["step_attempt_counts"]["plan"] == 0
    assert scenario.planner.calls == []
