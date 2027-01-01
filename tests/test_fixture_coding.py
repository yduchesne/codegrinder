"""Deterministic FIXTURE-04 native-coding boundary tests.

The provider, manager, session, journal and real child-process identity are
real. Only the model adapter is a deterministic local process. Actual installed
CLI qualification lives in ``test_fixture_native_cli.py``.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest

from codegrinder import check_artifacts, engine
from codegrinder.adapters import pi as pi_module
from codegrinder.adapters.codex_coding import CodexCodingAdapter, CodexCodingError, CodexPreSpawnError
from codegrinder.adapters.pi import PiAdapter, PiAdapterError, PiPreSpawnError
from codegrinder.adapters.native_probe import (
    FixtureProbeFailure,
    _MAX_STREAM_BYTES,
    parse_probe_stream,
    pi_tool_executions,
    probe_environment,
    run_probe_process,
    validate_codex_probe,
    validate_pi_probe,
)
from codegrinder.coding_reports import persist_report, report_path
from codegrinder.coding_settings import BackoffSettings, CodingSettings
from codegrinder.fixture_coding import (
    FixtureCodingError,
    FixtureRuntime,
    build_fixture_child_environment,
    cleaned_pre_admission_retry,
    fixture_health_urls,
    plan_fixture_exports,
    select_trusted_base,
    validate_fixture_connections,
)
from codegrinder.fixture_compose import RestrictedComposeCompiler, TrustedBindingAllocator
from codegrinder.fixture_lifecycle import (
    FixtureManager,
    FixturePhase,
    FixturePreparationError,
    FixtureRegistry,
    FixtureStore,
)
from codegrinder.fixture_provider import (
    FixtureConnection,
    FixtureHandle,
    FixtureOwnership,
)
from codegrinder.fixture_spec import parse_fixture_specs
from codegrinder.interfaces import (
    FIXTURE_PROBE_COMMAND,
    FIXTURE_PROBE_MARKER_ENV,
    FIXTURE_PROBE_URL_ENV,
    CodingPreSpawnFailure,
    CodingResult,
    CodingTask,
    FixtureQualificationTask,
    PreflightResult,
)
from codegrinder.recovery import process_status

from fixture_podman_support import make_repo


_F2_ADAPTERS = [
    (lambda executable: CodexCodingAdapter(executable=executable), "codex"),
    (lambda executable: PiAdapter(provider="test-provider", model="test-model",
                                  executable=executable), "pi"),
]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _spec(fixture_id: str = "rustfs", *, exports: dict | None = None,
          env: str = "FIXTURE_ENDPOINT") -> object:
    definition = {
        "provider": "external",
        "startup_timeout_seconds": 60,
        "settings": {
            "environment": ["FIXTURE_ENDPOINT", "FIXTURE_REGION",
                            "FIXTURE_ACCESS_KEY", "FIXTURE_SECRET_KEY"],
            "isolation": {"mode": "s3-bucket", "namespace_export": "FIXTURE_BUCKET"},
        },
        "readiness": {
            "type": "s3", "health_path": "/health",
            "endpoint": "${env.FIXTURE_ENDPOINT}",
            "region": "${env.FIXTURE_REGION}",
            "access_key": "${env.FIXTURE_ACCESS_KEY}",
            "secret_key": "${env.FIXTURE_SECRET_KEY}",
        },
        "exports": exports or {
            "FIXTURE_ENDPOINT": "${env.FIXTURE_ENDPOINT}",
            "FIXTURE_REGION": "${env.FIXTURE_REGION}",
            "FIXTURE_BUCKET": "${namespace}",
            "FIXTURE_ACCESS_KEY": "${env.FIXTURE_ACCESS_KEY}",
            "FIXTURE_SECRET_KEY": "${env.FIXTURE_SECRET_KEY}",
        },
    }
    return parse_fixture_specs({fixture_id: definition})[fixture_id]


def _reserved_artifact_namespace_spec():
    """Parse a valid external S3 declaration claiming the controller-owned name."""
    definition = {
        "provider": "external",
        "startup_timeout_seconds": 60,
        "settings": {
            "environment": ["FIXTURE_ENDPOINT", "FIXTURE_REGION",
                            "FIXTURE_ACCESS_KEY", "FIXTURE_SECRET_KEY"],
            "isolation": {
                "mode": "s3-bucket",
                "namespace_export": check_artifacts.ENV,
            },
        },
        "readiness": {
            "type": "s3", "health_path": "/health",
            "endpoint": "${env.FIXTURE_ENDPOINT}",
            "region": "${env.FIXTURE_REGION}",
            "access_key": "${env.FIXTURE_ACCESS_KEY}",
            "secret_key": "${env.FIXTURE_SECRET_KEY}",
        },
        "exports": {
            "FIXTURE_ENDPOINT": "${env.FIXTURE_ENDPOINT}",
            "FIXTURE_REGION": "${env.FIXTURE_REGION}",
            check_artifacts.ENV: "${namespace}",
            "FIXTURE_ACCESS_KEY": "${env.FIXTURE_ACCESS_KEY}",
            "FIXTURE_SECRET_KEY": "${env.FIXTURE_SECRET_KEY}",
        },
    }
    return parse_fixture_specs({"rustfs": definition})["rustfs"]


def _ambient(endpoint: str) -> dict[str, str]:
    return {
        "FIXTURE_ENDPOINT": endpoint,
        "FIXTURE_REGION": "us-east-1",
        "FIXTURE_ACCESS_KEY": "ambient-access-sentinel",
        "FIXTURE_SECRET_KEY": "ambient-secret-sentinel",
        "UNRELATED_SENTINEL": "unrelated-sentinel",
    }


class HealthServer:
    def __init__(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        self.requests: list[tuple[str, str]] = []
        requests = self.requests

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                return None

            def do_GET(self):  # noqa: N802 - stdlib hook
                requests.append((self.path, self.headers.get("Host", "")))
                body = b"ok"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def endpoint(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_exc):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


class FakeExternalProvider:
    def __init__(self):
        self.calls: list[tuple] = []
        self.fail_validate: Exception | None = None

    def validate(self, spec):
        self.calls.append(("validate", spec.fixture_id))
        if self.fail_validate is not None:
            raise self.fail_validate

    def provision(self, spec, context):
        self.calls.append(("provision", spec.fixture_id, context.instance_id))
        return FixtureHandle(
            spec.fixture_id, spec.provider, context.instance_id,
            FixtureOwnership.EXTERNAL, ("resource-" + context.instance_id,),
        )

    def await_ready(self, handle, context):
        self.calls.append(("ready", handle.fixture_id))
        assert context.resolved_inputs is not None
        return FixtureConnection(context.resolved_inputs.exports)

    def inspect(self, spec, context):
        return "ABSENT"

    def destroy(self, spec, context):
        self.calls.append(("destroy", spec.fixture_id))


class RecordingCoder:
    supports_provider_backoff = False

    def __init__(self, *, qualify: bool = True, fail_execute: Exception | None = None):
        self.tasks: list[CodingTask] = []
        self.qualifications: list[FixtureQualificationTask] = []
        self.qualify = qualify
        self.fail_execute = fail_execute
        self.child_pids: list[int] = []

    def identity(self) -> dict[str, str]:
        return {"adapter": "pi", "provider": "test-provider", "model": "test-model",
                "reasoning_effort": "high"}

    def preflight(self, task):
        return PreflightResult.passed()

    def qualify_fixture(self, task: FixtureQualificationTask) -> None:
        self.qualifications.append(task)
        if not self.qualify:
            raise FixtureProbeFailure()
        import urllib.request

        assert urllib.request.urlopen(task.url, timeout=5).status == 200

    def execute(self, task: CodingTask) -> CodingResult:
        self.tasks.append(task)
        child = subprocess.Popen(["true"], start_new_session=True)
        self.child_pids.append(child.pid)
        if task.on_process_started is not None:
            task.on_process_started(child.pid)
        child.wait()
        if self.fail_execute is not None:
            raise self.fail_execute
        final = report_path(
            task.artifacts, phase=task.phase,
            fixup_number=task.fixup_number, attempt_id=task.attempt_id,
        )
        digest = persist_report(final, "fixture coding report")
        return CodingResult(
            pr_id=task.pr_id, phase=task.phase, adapter="pi", model="test-model",
            status="COMPLETED", exit_code=0, duration_seconds=0.1,
            event_count=1, tool_calls=1, failed_tools=0, session_id=None,
            stdout_path=str(task.artifacts / "stdout"), stderr_path=str(task.artifacts / "stderr"),
            progress_path=str(task.artifacts / "progress"),
            attempt_id=task.attempt_id, final_report_path=str(final),
            final_report_sha256=digest,
        )


def _runtime(tmp_path: Path, gitrepo, provider: FakeExternalProvider, ambient: dict[str, str]):
    state = tmp_path / "state"
    registry = FixtureRegistry({"external": provider}, v2_only={"external"})
    manager = FixtureManager(state_dir=state, registry=registry)
    return FixtureRuntime(
        manager=manager,
        attestor=RestrictedComposeCompiler(),
        allocator=TrustedBindingAllocator(lambda variables: [45000 + index for index in range(len(variables))]),
        source_selector=lambda _repo, _base: gitrepo.selection(),
        ambient=lambda: dict(ambient),
        marker_factory=lambda: "fixture-marker-sentinel",
    )


ROADMAP = """# Fixture roadmap

version: 2
roadmap-revision: v1
base-branch: main
command-timeout-seconds: 60
merge-mode: manual
required-checks:
- tests

## P1: Fixture coding

### Goal
Prove native fixture coding.

### Dependencies
- none

### Acceptance
- Coding exports are validated.

### Allowed Paths
- src/**

{fixtures}### Checks
- true
"""


def _orchestrator(tmp_path: Path, gitrepo, spec, runtime, coder, *, fixtures: bool):
    guide = tmp_path / "guide.md"
    guide.write_text("# Guide\n")
    roadmap = tmp_path / "roadmap.md"
    roadmap.write_text(ROADMAP.format(fixtures="### Fixtures\n- rustfs\n\n" if fixtures else ""))
    context = engine.WorkflowContext(
        gitrepo.root, roadmap, tmp_path / "state", guide=guide,
        fixture_specs={"rustfs": spec} if fixtures else {},
    )
    return engine.DefaultOrchestrator(context, coder=coder, fixture_runtime=runtime)


# ---------------------------------------------------------------------------
# T2: environment validation before provisioning
# ---------------------------------------------------------------------------


def test_exports_reject_reserved_duplicates_and_ambient_collisions():
    ambient = {"PATH": "/usr/bin", "FIXTURE_ENDPOINT": "http://ambient"}
    reserved = parse_fixture_specs({"unsafe": {
        "provider": "external",
        "settings": {"environment": ["PATH"]},
        "readiness": {"type": "http", "endpoint": "${env.PATH}"},
        "exports": {"PATH": "${env.PATH}"},
    }})["unsafe"]
    with pytest.raises(FixtureCodingError, match="reserved"):
        plan_fixture_exports(["unsafe"], {"unsafe": reserved}, ambient)
    duplicate = _spec()
    other = _spec("other")
    with pytest.raises(FixtureCodingError, match="collide"):
        plan_fixture_exports(["rustfs", "other"], {"rustfs": duplicate, "other": other},
                             _ambient("http://127.0.0.1:1"))
    with pytest.raises(FixtureCodingError, match="override ambient"):
        plan_fixture_exports(
            ["rustfs"], {"rustfs": duplicate}, {**ambient, "FIXTURE_BUCKET": "cg-ambient"},
        )


@pytest.mark.parametrize("artifact_ambient", [None, "stale-artifacts"])
def test_controller_artifact_directory_export_is_reserved_before_any_effect(
    tmp_path, artifact_ambient,
):
    spec = _reserved_artifact_namespace_spec()
    assert spec.isolation is not None
    assert spec.isolation.namespace_export == check_artifacts.ENV
    assert spec.exports[check_artifacts.ENV] == "${namespace}"
    ambient = _ambient("http://127.0.0.1:1")
    if artifact_ambient is not None:
        ambient[check_artifacts.ENV] = str(tmp_path / artifact_ambient)
    with pytest.raises(FixtureCodingError, match="reserved") as excinfo:
        plan_fixture_exports(["rustfs"], {"rustfs": spec}, ambient)
    assert excinfo.value.code == "FIXTURE_CONFIG_INVALID"

    normal = _spec()
    origins = plan_fixture_exports(["rustfs"], {"rustfs": normal}, ambient)
    assert {origin.name for origin in origins} == set(normal.exports)
    assert normal.isolation is not None
    assert normal.isolation.namespace_export == "FIXTURE_BUCKET"


@pytest.mark.parametrize(("stage", "kind"), [("CODE", "code"), ("CODE_FIXUP", "fixup")])
def test_controller_artifact_directory_declaration_refused_before_coding_effects(
    tmp_path, stage, kind,
):
    secret = "controller-artifact-coding-secret-sentinel"
    spec = _reserved_artifact_namespace_spec()
    ambient = {
        **_ambient("http://127.0.0.1:1"),
        "FIXTURE_SECRET_KEY": secret,
        check_artifacts.ENV: str(tmp_path / "ambient-artifacts"),
    }
    provider = FakeExternalProvider()
    gitrepo = make_repo(tmp_path)
    runtime = _runtime(tmp_path, gitrepo, provider, ambient)
    coder = RecordingCoder()
    orchestrator = _orchestrator(
        tmp_path, gitrepo, spec, runtime, coder, fixtures=True,
    )
    orchestrator.transition("P1", stage, "test")
    orchestrator._begin_attempt("P1", stage)
    attempt_id = orchestrator.entry("P1")["execution"]["id"]
    with engine.single_runner(tmp_path / "state"):
        with pytest.raises(FixtureCodingError, match="reserved") as excinfo:
            orchestrator._coding(gitrepo.root, "P1", kind, "implement")
    assert excinfo.value.code == "FIXTURE_CONFIG_INVALID"
    assert provider.calls == []
    assert coder.qualifications == []
    assert coder.tasks == []
    entry = orchestrator.entry("P1")
    assert entry["step_attempt_counts"]["code"] == 0
    assert entry["step_attempt_admissions"] == []
    assert FixtureStore(tmp_path / "state").read_operation(attempt_id) is None
    execution = entry["execution"]
    assert "fixture_operation" not in execution
    assert "fixture_pre_admission_failure" not in execution
    assert "coding_results" not in entry
    assert secret not in json.dumps(entry)
    for path in (tmp_path / "state").rglob("*"):
        if path.is_file():
            try:
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeError):
                continue
            assert secret not in text


def test_probe_control_exports_are_reserved_before_any_effect(tmp_path):
    for name in (FIXTURE_PROBE_MARKER_ENV, FIXTURE_PROBE_URL_ENV):
        work = tmp_path / name
        work.mkdir()
        base = _spec()
        spec = replace(
            base,
            settings={
                **base.settings,
                "environment": [*base.settings["environment"], name],
            },
            exports={**base.exports, name: "${env.FIXTURE_ENDPOINT}"},
        )
        ambient = {**_ambient("http://127.0.0.1:1"), name: "http://127.0.0.1:1"}
        with pytest.raises(FixtureCodingError, match="reserved"):
            plan_fixture_exports(["rustfs"], {"rustfs": spec}, ambient)

        provider = FakeExternalProvider()
        gitrepo = make_repo(work)
        runtime = _runtime(work, gitrepo, provider, ambient)
        coder = RecordingCoder()
        orchestrator = _orchestrator(
            work, gitrepo, spec, runtime, coder, fixtures=True,
        )
        orchestrator.transition("P1", "CODE", "test")
        orchestrator._begin_attempt("P1", "CODE")
        with engine.single_runner(work / "state"):
            with pytest.raises(FixtureCodingError, match="reserved"):
                orchestrator._coding(gitrepo.root, "P1", "code", "implement")
        assert provider.calls == []
        assert coder.qualifications == []
        assert coder.tasks == []
        assert orchestrator.entry("P1")["step_attempt_counts"]["code"] == 0
        assert orchestrator.entry("P1")["step_attempt_admissions"] == []


def test_external_ambient_equality_exception_and_namespace_are_exact(tmp_path):
    spec = _spec()
    ambient = _ambient("http://127.0.0.1:1")
    provider = FakeExternalProvider()
    gitrepo = make_repo(tmp_path)
    runtime = _runtime(tmp_path, gitrepo, provider, ambient)
    with engine.single_runner(tmp_path / "state"):
        session = runtime.manager.prepare_v2(
            operation_id="OP-EQUAL", pr_id="P1", stage="CODE",
            fixture_ids=["rustfs"], specs={"rustfs": spec},
            selection=gitrepo.selection(), ambient=ambient,
        )
        origins = validate_fixture_connections(
            ["rustfs"], {"rustfs": spec}, session.connections, ambient,
        )
        assert {origin.name for origin in origins} == set(spec.exports)
        environment = build_fixture_child_environment(
            ["rustfs"], {"rustfs": spec}, session.connections, ambient,
        )
        assert environment["FIXTURE_ENDPOINT"] == ambient["FIXTURE_ENDPOINT"]
        assert environment["UNRELATED_SENTINEL"] == "unrelated-sentinel"
        assert environment["FIXTURE_BUCKET"] == session.connections[0].environment["FIXTURE_BUCKET"]
        # An altered value is not the declared ambient input.
        altered = FixtureConnection(dict(session.connections[0].environment,
                                         FIXTURE_ENDPOINT="http://altered"))
        with pytest.raises(FixtureCodingError, match="does not match"):
            validate_fixture_connections(["rustfs"], {"rustfs": spec}, [altered], ambient)
        # The allocated namespace may never be supplied by ambient input.
        namespace = session.connections[0].environment["FIXTURE_BUCKET"]
        with pytest.raises(FixtureCodingError, match="collide|override ambient"):
            plan_fixture_exports(
                ["rustfs"], {"rustfs": spec}, {**ambient, "FIXTURE_BUCKET": namespace},
            )
        session.abort()


def test_health_url_is_derived_only_from_validated_exports():
    spec = _spec()
    endpoint = "http://127.0.0.1:49321"
    connection = FixtureConnection({
        "FIXTURE_ENDPOINT": endpoint,
        "FIXTURE_REGION": "us-east-1",
        "FIXTURE_BUCKET": "cg-abc",
        "FIXTURE_ACCESS_KEY": "access-secret",
        "FIXTURE_SECRET_KEY": "secret-value",
    })
    assert fixture_health_urls(["rustfs"], {"rustfs": spec}, [connection]) == (
        endpoint + "/health",
    )
    missing = FixtureConnection({
        "FIXTURE_REGION": "us-east-1", "FIXTURE_BUCKET": "cg-abc",
        "FIXTURE_ACCESS_KEY": "a", "FIXTURE_SECRET_KEY": "s",
    })
    with pytest.raises(FixtureCodingError, match="EXPORT_MISMATCH"):
        fixture_health_urls(["rustfs"], {"rustfs": spec}, [missing])


# ---------------------------------------------------------------------------
# T3: trusted base selection
# ---------------------------------------------------------------------------


def _git_outputs(root: Path, common: Path, local: str, remote: list[str]):
    def run(_root: Path, args: list[str]) -> bytes:
        if args[:2] == ["rev-parse", "--show-toplevel"]:
            return (str(root) + "\n").encode()
        if args[:2] == ["rev-parse", "--git-common-dir"]:
            return (str(common) + "\n").encode()
        if args[:2] == ["rev-parse", "--verify"]:
            return (local + "\n").encode()
        if args[:3] == ["ls-remote", "--exit-code", "origin"]:
            return ("\n".join(remote) + ("\n" if remote else "")).encode()
        raise AssertionError(args)

    return run


def test_trusted_base_requires_exact_remote_match(tmp_path, monkeypatch):
    import codegrinder.fixture_coding as module
    monkeypatch.setattr(module, "validate_selection", lambda selection: selection)
    root = tmp_path / "repo"
    root.mkdir()
    common = root / ".git"
    common.mkdir()
    local = "a" * 40
    selector = select_trusted_base(
        root, "main", run_git=_git_outputs(root, common, local, [local + "\trefs/heads/main"]),
    )
    assert selector.commit == local
    assert selector.repository_root == root.resolve()
    for remote in ([], ["b" * 40 + "\trefs/heads/main"],
                   [local + "\trefs/heads/other"]):
        with pytest.raises(FixtureCodingError, match="SOURCE_INVALID"):
            select_trusted_base(root, "main", run_git=_git_outputs(root, common, local, remote))


def test_trusted_base_real_git_uses_fetched_origin_not_candidate_head(tmp_path):
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", "-q", str(remote)], check=True)
    repo = make_repo(tmp_path)
    subprocess.run(["git", "-C", str(repo.root), "remote", "add", "origin", str(remote)], check=True)
    subprocess.run(["git", "-C", str(repo.root), "push", "-q", "origin", "HEAD:main"], check=True)
    subprocess.run(["git", "-C", str(repo.root), "fetch", "-q", "origin"], check=True)
    selection = select_trusted_base(repo.root, "main")
    assert selection.commit == subprocess.run(
        ["git", "-C", str(repo.root), "rev-parse", "origin/main"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    # A candidate-only commit does not change the confirmed base selection.
    # Use the deterministic test identity supplied by GitRepo, not ambient
    # developer/CI Git configuration.
    (repo.root / "candidate-only").write_text("candidate")
    candidate = repo.commit("candidate")
    fetched_base = repo.git("rev-parse", "origin/main").decode().strip()
    assert candidate != fetched_base
    assert selection.commit == fetched_base
    assert select_trusted_base(repo.root, "main").commit == fetched_base


# ---------------------------------------------------------------------------
# T5/T6/T8/T11: engine-native path, delivery and cleanup
# ---------------------------------------------------------------------------


def test_fixture_coding_uses_and_journals_configured_deadline(tmp_path):
    with HealthServer() as health:
        provider = FakeExternalProvider()
        gitrepo = make_repo(tmp_path)
        runtime = _runtime(tmp_path, gitrepo, provider, _ambient(health.endpoint))
        coder = RecordingCoder()
        orchestrator = _orchestrator(tmp_path, gitrepo, _spec(), runtime, coder, fixtures=True)
        orchestrator.context = replace(
            orchestrator.context,
            coding_settings=CodingSettings(
                backoff=BackoffSettings(enabled=False), timeout_seconds=7,
            ),
        )
        assert orchestrator.config["command_timeout_seconds"] == 60
        orchestrator._begin_attempt("P1", "CODE")
        orchestrator._capture_baseline("P1", gitrepo.root)
        with engine.single_runner(tmp_path / "state"):
            result = orchestrator._coding(gitrepo.root, "P1", "code", "implement")
        execution = orchestrator.entry("P1")["execution"]
        assert result.status == "COMPLETED"
        assert len(coder.qualifications) == 1
        assert [path for path, _host in health.requests] == ["/health"]
        assert orchestrator.entry("P1")["step_attempt_counts"]["code"] == 1
        assert len(orchestrator.entry("P1")["step_attempt_admissions"]) == 1
        assert coder.tasks[0].timeout_seconds == 7
        assert execution["coding_timeout_seconds"] == 7


def test_engine_fixture_coding_delivers_exact_environment_and_cleans(tmp_path):
    with HealthServer() as health:
        ambient = _ambient(health.endpoint)
        provider = FakeExternalProvider()
        gitrepo = make_repo(tmp_path)
        runtime = _runtime(tmp_path, gitrepo, provider, ambient)
        coder = RecordingCoder()
        spec = _spec()
        orchestrator = _orchestrator(tmp_path, gitrepo, spec, runtime, coder, fixtures=True)
        orchestrator._begin_attempt("P1", "CODE")
        orchestrator._capture_baseline("P1", gitrepo.root)
        with engine.single_runner(tmp_path / "state"):
            result = orchestrator._coding(gitrepo.root, "P1", "code", "implement")
        assert result.status == "COMPLETED"
        assert provider.calls[0][0] == "validate"
        assert provider.calls[-1][0] == "ready"
        task = coder.tasks[0]
        assert task.environment is not None
        assert task.environment["FIXTURE_SECRET_KEY"] == ambient["FIXTURE_SECRET_KEY"]
        assert task.environment["UNRELATED_SENTINEL"] == "unrelated-sentinel"
        assert "FIXTURE_SECRET_KEY" not in " ".join(task.prompt.split())
        execution = orchestrator.entry("P1")["execution"]
        assert execution["fixture_operation"]["phase"] == FixturePhase.CLEANED.value
        assert execution["fixture_operation"]["operation_id"] == execution["id"]
        assert execution["fixture_operation"]["source_revision"] == gitrepo.selection().commit
        serialized = json.dumps(execution["fixture_operation"])
        assert ambient["FIXTURE_SECRET_KEY"] not in serialized
        assert ambient["FIXTURE_ACCESS_KEY"] not in serialized
        assert orchestrator.entry("P1")["step_attempt_counts"]["code"] == 1
        assert len([item for item in orchestrator.entry("P1")["step_attempt_admissions"]
                    if item["attempt_id"] == execution["id"]]) == 1
        assert health.requests and health.requests[0][0] == "/health"
        assert coder.qualifications and coder.qualifications[0].marker == "fixture-marker-sentinel"
        probe_environment = coder.qualifications[0].environment
        assert probe_environment is not None
        assert ambient["FIXTURE_SECRET_KEY"] not in probe_environment.values()
        assert ambient["FIXTURE_ACCESS_KEY"] not in probe_environment.values()
        assert probe_environment["UNRELATED_SENTINEL"] == "unrelated-sentinel"


def test_engine_coding_probe_strips_inherited_artifact_directory(tmp_path):
    stale = str(tmp_path / "stale-coding-artifacts")
    with HealthServer() as health:
        ambient = {**_ambient(health.endpoint), check_artifacts.ENV: stale}
        provider = FakeExternalProvider()
        gitrepo = make_repo(tmp_path)
        runtime = _runtime(tmp_path, gitrepo, provider, ambient)
        coder = RecordingCoder()
        orchestrator = _orchestrator(
            tmp_path, gitrepo, _spec(), runtime, coder, fixtures=True,
        )
        orchestrator._begin_attempt("P1", "CODE")
        orchestrator._capture_baseline("P1", gitrepo.root)
        with engine.single_runner(tmp_path / "state"):
            result = orchestrator._coding(gitrepo.root, "P1", "code", "implement")
        assert result.status == "COMPLETED"
        assert [path for path, _host in health.requests] == ["/health"]
        assert len(coder.qualifications) == 1
        assert len(coder.tasks) == 1
        probe_environment = coder.qualifications[0].environment
        assert probe_environment is not None
        assert check_artifacts.ENV not in probe_environment
        assert probe_environment["UNRELATED_SENTINEL"] == "unrelated-sentinel"
        assert ambient["FIXTURE_SECRET_KEY"] not in probe_environment.values()
        assert ambient["FIXTURE_ACCESS_KEY"] not in probe_environment.values()
        task = coder.tasks[0]
        assert task.environment is not None
        assert check_artifacts.ENV not in task.environment
        assert task.environment["UNRELATED_SENTINEL"] == "unrelated-sentinel"
        assert task.environment["FIXTURE_BUCKET"]
        assert stale not in json.dumps(orchestrator.entry("P1"))
        assert orchestrator.entry("P1")["execution"]["fixture_operation"]["phase"] == (
            FixturePhase.CLEANED.value
        )


def test_fixture_free_coding_has_no_preparation_or_exports(tmp_path, monkeypatch):
    stale = str(tmp_path / "stale-fixture-free-artifacts")
    monkeypatch.setenv(check_artifacts.ENV, stale)
    monkeypatch.setenv("CG_FIXTURE_FREE_AMBIENT", "ordinary-ambient-value")
    provider = FakeExternalProvider()
    gitrepo = make_repo(tmp_path)
    runtime = _runtime(tmp_path, gitrepo, provider, _ambient("http://127.0.0.1:1"))
    coder = RecordingCoder()
    orchestrator = _orchestrator(tmp_path, gitrepo, _spec(), runtime, coder, fixtures=False)
    orchestrator._begin_attempt("P1", "CODE")
    with engine.single_runner(tmp_path / "state"):
        result = orchestrator._coding(gitrepo.root, "P1", "code", "implement")
    assert result.status == "COMPLETED"
    assert provider.calls == []
    environment = coder.tasks[0].environment
    assert environment is not None
    assert environment is not os.environ
    assert check_artifacts.ENV not in environment
    assert environment["CG_FIXTURE_FREE_AMBIENT"] == "ordinary-ambient-value"
    expected = dict(os.environ)
    expected.pop(check_artifacts.ENV, None)
    assert environment == expected
    assert os.environ[check_artifacts.ENV] == stale
    assert "fixture_operation" not in orchestrator.entry("P1")["execution"]


@pytest.mark.parametrize(("adapter_factory", "adapter_name"), _F2_ADAPTERS)
def test_fixture_free_advance_filters_inherited_artifact_directory(
    tmp_path, monkeypatch, adapter_factory, adapter_name,
):
    stale = str(tmp_path / "synthetic-inherited-artifacts")
    monkeypatch.setenv(check_artifacts.ENV, stale)
    monkeypatch.setenv("CG_FIXTURE_FREE_AMBIENT", "ordinary-ambient-value")
    monkeypatch.setenv("CG_TEST_STATE_DIR", str(tmp_path / "state"))
    probe_receipt = tmp_path / "probe-receipt.json"
    code_receipt = tmp_path / "code-receipt.json"
    fixup_receipt = tmp_path / "fixup-receipt.json"
    monkeypatch.setenv(_PROBE_RECEIPT_ENV, str(probe_receipt))
    monkeypatch.setenv(_CHILD_RECEIPT_ENV, str(code_receipt))
    repo = make_repo(tmp_path)
    cli = tmp_path / f"{adapter_name}-fixture-free-native"
    _fake_native_coding_cli(
        cli, adapter=adapter_name, endpoint="http://127.0.0.1:1",
        ambient=_ambient("http://127.0.0.1:1"), fixture_free=True,
    )
    orchestrator = _orchestrator(
        tmp_path, repo, _spec(), None, adapter_factory(str(cli)), fixtures=False,
    )
    orchestrator.context = replace(
        orchestrator.context,
        coding_settings=CodingSettings(backoff=BackoffSettings(enabled=False)),
    )
    monkeypatch.setattr(
        engine.base_reconciliation, "check_candidate", lambda *a, **k: None,
    )
    monkeypatch.setattr(
        engine.base_reconciliation, "modified_paths", lambda *a, **k: {"src/file.py"},
    )
    monkeypatch.setattr(engine, "validate_paths", lambda *a, **k: None)
    monkeypatch.setattr(orchestrator, "prepare", lambda pid: (repo.root, "prflow/P1"))
    plan = (
        "## Scope\n" + ("Fixture-free environment boundary. " * 12)
        + "\n## Steps\n## Tests\n## Decision Matrix\n## Stop Conditions\n"
    )
    orchestrator._begin_attempt("P1", "PLAN")
    orchestrator._admit_agent_attempt("P1", "plan")
    orchestrator._persist_handoff("P1", "plan.md", (plan + "\n").encode("utf-8"))
    entry = orchestrator.entry("P1")
    entry["active_plan"] = "plan.md"
    orchestrator._record_step_result(
        "P1", stage="PLAN", outcome="POSITIVE", verdict="READY",
    )
    orchestrator.transition("P1", "CODE", "test")
    orchestrator._finish_attempt("P1", "SUCCEEDED")
    pr = orchestrator.config["prs"][0]

    def assert_child(receipt_path: Path, record: dict) -> dict:
        data = json.loads(receipt_path.read_text(encoding="utf-8"))
        assert data["phase"] == "coding"
        assert type(data["pid"]) is int and data["pid"] > 0
        assert data["baseline_present"] is True
        assert data["artifact_directory_absent"] is True
        assert data["ordinary_ambient_equal"] is True
        assert record["launch_state"] == "LAUNCHED"
        assert record["process"]["pid"] == data["pid"]
        assert process_status(record["process"]) == "EXITED"
        return data

    expected_code_id = f"P1-{orchestrator.entry('P1')['attempt_counter'] + 1:08d}"
    monkeypatch.setenv("CG_TEST_EXPECT_ATTEMPT_ID", expected_code_id)
    with engine.single_runner(tmp_path / "state"):
        orchestrator.advance(pr)
    code_record = orchestrator.entry("P1")["execution"]
    code_id = code_record["id"]
    assert code_id == expected_code_id
    assert code_record["stage"] == "CODE"
    assert code_record["status"] == "SUCCEEDED"
    assert code_record["result"]["status"] == "COMPLETED"
    assert code_record["result"]["adapter"] == adapter_name
    assert code_record["result"]["attempt_id"] == code_id
    assert_child(code_receipt, code_record)
    code_journal = orchestrator._attempt_path("P1", code_id).read_bytes()
    assert json.loads(code_journal)["result"]["attempt_id"] == code_id
    baseline = (
        tmp_path / "state" / "attempt-observations" / "P1" / code_id
        / "attempt-baseline.json"
    )
    assert baseline.is_file()
    entry = orchestrator.entry("P1")
    code_counts = json.loads(json.dumps(entry["step_attempt_counts"]))
    assert code_counts["code"] == 1
    code_admissions = [
        item for item in entry["step_attempt_admissions"]
        if item["attempt_id"] == code_id
    ]
    assert len(code_admissions) == 1
    code_results = json.loads(json.dumps(entry["step_results"]))

    entry = orchestrator.entry("P1")
    entry["fixups"] = 1
    orchestrator._persist_handoff(
        "P1", "plan-fixup-1.md", (plan + "\n").encode("utf-8"),
    )
    orchestrator._persist_handoff("P1", "feedback-1.json", b'{"findings":[]}\n')
    entry["active_plan"] = "plan-fixup-1.md"
    orchestrator.transition("P1", "CODE_FIXUP", "test")
    monkeypatch.setenv(_CHILD_RECEIPT_ENV, str(fixup_receipt))
    expected_fixup_id = f"P1-{orchestrator.entry('P1')['attempt_counter'] + 1:08d}"
    monkeypatch.setenv("CG_TEST_EXPECT_ATTEMPT_ID", expected_fixup_id)
    with engine.single_runner(tmp_path / "state"):
        orchestrator.advance(pr)
    fixup_record = orchestrator.entry("P1")["execution"]
    fixup_id = fixup_record["id"]
    assert fixup_id == expected_fixup_id and fixup_id != code_id
    assert fixup_record["stage"] == "CODE_FIXUP"
    assert fixup_record["status"] == "SUCCEEDED"
    assert fixup_record["result"]["status"] == "COMPLETED"
    assert fixup_record["result"]["adapter"] == adapter_name
    assert fixup_record["result"]["attempt_id"] == fixup_id
    assert_child(fixup_receipt, fixup_record)
    fixup_journal = orchestrator._attempt_path("P1", fixup_id).read_bytes()
    assert json.loads(fixup_journal)["result"]["attempt_id"] == fixup_id
    assert orchestrator._attempt_path("P1", code_id).read_bytes() == code_journal
    entry = orchestrator.entry("P1")
    assert entry["step_attempt_counts"]["code"] == 2
    assert entry["step_attempt_counts"]["plan"] == code_counts["plan"]
    assert [
        item for item in entry["step_attempt_admissions"]
        if item["attempt_id"] == code_id
    ] == code_admissions
    assert json.loads(json.dumps(entry["step_results"][:len(code_results)])) == code_results
    assert any(item.get("attempt_id") == fixup_id for item in entry["step_results"])
    assert not (tmp_path / "state" / "fixtures").exists()
    assert not probe_receipt.exists()
    assert os.environ[check_artifacts.ENV] == stale


def test_qualification_failure_is_cleaned_before_admission_and_budget(tmp_path):
    with HealthServer() as health:
        ambient = _ambient(health.endpoint)
        provider = FakeExternalProvider()
        gitrepo = make_repo(tmp_path)
        runtime = _runtime(tmp_path, gitrepo, provider, ambient)
        coder = RecordingCoder(qualify=False)
        orchestrator = _orchestrator(tmp_path, gitrepo, _spec(), runtime, coder, fixtures=True)
        orchestrator._begin_attempt("P1", "CODE")
        orchestrator._capture_baseline("P1", gitrepo.root)
        with engine.single_runner(tmp_path / "state"):
            with pytest.raises(Exception, match="FIXTURE_QUALIFICATION_FAILED"):
                orchestrator._coding(gitrepo.root, "P1", "code", "implement")
        entry = orchestrator.entry("P1")
        assert entry["step_attempt_counts"]["code"] == 0
        assert entry["step_attempt_admissions"] == []
        assert coder.tasks == []
        execution = entry["execution"]
        assert execution["fixture_probe_failure"] == {"target_index": 1, "reason": "UNSPECIFIED"}
        assert execution["fixture_pre_admission_failure"]["cleanup_phase"] == "CLEANED"
        operation = FixtureStore(tmp_path / "state").read_operation(execution["id"])
        assert operation["phase"] == FixturePhase.CLEANED.value
        assert execution["fixture_operation"]["phase"] == FixturePhase.CLEANED.value


@pytest.mark.parametrize("failure", ["environment", "url", "marker"])
def test_engine_post_prepare_failures_clean_and_never_admit(tmp_path, monkeypatch, failure):
    with HealthServer() as health:
        ambient = _ambient(health.endpoint)
        provider = FakeExternalProvider()
        gitrepo = make_repo(tmp_path)
        runtime = _runtime(tmp_path, gitrepo, provider, ambient)
        if failure == "marker":
            runtime = replace(runtime, marker_factory=lambda: "bad\nmarker")
        coder = RecordingCoder()
        orchestrator = _orchestrator(tmp_path, gitrepo, _spec(), runtime, coder, fixtures=True)
        orchestrator._begin_attempt("P1", "CODE")
        orchestrator._capture_baseline("P1", gitrepo.root)
        if failure == "environment":
            monkeypatch.setattr(
                engine, "build_fixture_child_environment",
                lambda *_args: (_ for _ in ()).throw(
                    RuntimeError("secret caller environment text")
                ),
            )
        elif failure == "url":
            monkeypatch.setattr(
                engine, "fixture_health_urls",
                lambda *_args: (_ for _ in ()).throw(
                    FixtureCodingError("FIXTURE_EXPORT_MISMATCH: bad health URL")
                ),
            )
        expected = (
            "FIXTURE_EXPORT_MISMATCH" if failure == "url"
            else "FIXTURE_QUALIFICATION_FAILED"
        )
        with engine.single_runner(tmp_path / "state"):
            with pytest.raises(FixturePreparationError, match=expected):
                orchestrator._coding(gitrepo.root, "P1", "code", "implement")
        entry = orchestrator.entry("P1")
        assert entry["step_attempt_counts"]["code"] == 0
        assert entry["step_attempt_admissions"] == []
        assert coder.tasks == []
        execution = entry["execution"]
        assert "fixture_probe_failure" not in execution
        assert execution["fixture_pre_admission_failure"]["cleanup_phase"] == "CLEANED"
        operation = FixtureStore(tmp_path / "state").read_operation(execution["id"])
        assert operation["phase"] == FixturePhase.CLEANED.value
        assert "secret caller" not in json.dumps(entry)


@pytest.mark.parametrize(("stage", "kind"), [("CODE", "code"), ("CODE_FIXUP", "fixup")])
def test_engine_step_start_failure_after_ready_is_cleaned_before_admission(
    tmp_path, monkeypatch, stage, kind,
):
    """A STEP_START emission failure is owned by the READY session.

    The logger observes the exact intended boundary: the operation is READY,
    nothing has been admitted, and no qualifier or coding task exists. After
    repair the failure is cleaned before admission and a normal locked retry
    remains possible.
    """
    from codegrinder.recovery_runner import RecoveryCoordinator

    sentinel = "private-logger-sentinel-5f7a"
    raised_at_start = {"value": False}

    class InjectedLoggingFailure(RuntimeError):
        pass

    with HealthServer() as health:
        ambient = _ambient(health.endpoint)
        provider = FakeExternalProvider()
        gitrepo = make_repo(tmp_path)
        runtime = _runtime(tmp_path, gitrepo, provider, ambient)
        coder = RecordingCoder()
        orchestrator = _orchestrator(tmp_path, gitrepo, _spec(), runtime, coder, fixtures=True)
        worktree = orchestrator.wt("P1")
        worktree.parent.mkdir(parents=True, exist_ok=True)
        worktree.symlink_to(gitrepo.root, target_is_directory=True)
        orchestrator.transition("P1", stage, "test")
        orchestrator._begin_attempt("P1", stage)
        orchestrator._capture_baseline("P1", worktree)
        original = orchestrator.logs.emit

        def emit(event, **fields):
            if event == "STEP_START" and not raised_at_start["value"]:
                execution = orchestrator.entry("P1")["execution"]
                operation = FixtureStore(tmp_path / "state").read_operation(execution["id"])
                assert operation["phase"] == FixturePhase.READY.value
                assert execution["launch_state"] == "NOT_STARTED"
                assert execution["process"] is None
                assert orchestrator.entry("P1")["step_attempt_admissions"] == []
                raised_at_start["value"] = True
                raise InjectedLoggingFailure(sentinel)
            return original(event, **fields)

        monkeypatch.setattr(orchestrator.logs, "emit", emit)
        with engine.single_runner(tmp_path / "state"):
            with pytest.raises(
                FixturePreparationError, match="FIXTURE_QUALIFICATION_FAILED"
            ):
                orchestrator._coding(worktree, "P1", kind, "implement")
            assert raised_at_start["value"]
            entry = orchestrator.entry("P1")
            execution = entry["execution"]
            attempt_id = execution["id"]
            assert entry["step_attempt_counts"]["code"] == 0
            assert entry["step_attempt_admissions"] == []
            assert coder.qualifications == []
            assert coder.tasks == []
            assert coder.child_pids == []
            assert [call[0] for call in provider.calls] == [
                "validate", "provision", "ready",
            ]
            assert execution["status"] == "RUNNING"
            assert execution["launch_state"] == "NOT_STARTED"
            assert execution["process"] is None
            assert execution["result"] is None
            marker = execution["fixture_pre_admission_failure"]
            assert marker["operation_id"] == attempt_id
            assert marker["cleanup_phase"] == "CLEANED"
            assert marker["code"] == "FIXTURE_QUALIFICATION_FAILED"
            operation = FixtureStore(tmp_path / "state").read_operation(attempt_id)
            assert operation["phase"] == FixturePhase.CLEANED.value
            assert operation["error"]["code"] == "FIXTURE_QUALIFICATION_FAILED"
            assert operation["workload"] == {"launched": False, "process": None}
            serialized = json.dumps(entry)
            assert sentinel not in serialized
            assert ambient["FIXTURE_SECRET_KEY"] not in serialized
            assert ambient["FIXTURE_ACCESS_KEY"] not in serialized
            state_text = (tmp_path / "state" / "state.json").read_text()
            log_text = "".join(
                path.read_text() for path in (tmp_path / "state" / "logs").rglob("*.log")
            )
            for text in (state_text, log_text):
                assert sentinel not in text
                assert ambient["FIXTURE_SECRET_KEY"] not in text
                assert ambient["FIXTURE_ACCESS_KEY"] not in text

            # Preserve the failed journal and permit exactly the existing
            # single locked retry after the attempt is finalized unchanged.
            orchestrator._record_step_result(
                "P1", stage=stage, execution_status="FAILED",
                failure_category="CONFIGURATION",
                error_code="FIXTURE_QUALIFICATION_FAILED",
            )
            orchestrator._finish_attempt("P1", "FAILED", "FIXTURE_QUALIFICATION_FAILED")
            audit = json.loads(orchestrator._attempt_path("P1", attempt_id).read_text())
            assert audit["fixture_pre_admission_failure"] == marker
            RecoveryCoordinator(orchestrator).reconcile()
            assert orchestrator._failed_attempt_retries["P1"] == attempt_id
            orchestrator._begin_attempt("P1", stage)
            second = orchestrator.entry("P1")["execution"]["id"]
            assert second != attempt_id
            assert orchestrator.entry("P1")["step_attempt_counts"]["code"] == 0
            assert any(
                item.get("attempt_id") == attempt_id
                for item in orchestrator.entry("P1").get("step_results", [])
            )


@pytest.mark.parametrize(("stage", "kind"), [("CODE", "code"), ("CODE_FIXUP", "fixup")])
def test_engine_step_start_control_admits_executes_and_cleans(tmp_path, stage, kind):
    with HealthServer() as health:
        ambient = _ambient(health.endpoint)
        provider = FakeExternalProvider()
        gitrepo = make_repo(tmp_path)
        runtime = _runtime(tmp_path, gitrepo, provider, ambient)
        coder = RecordingCoder()
        orchestrator = _orchestrator(tmp_path, gitrepo, _spec(), runtime, coder, fixtures=True)
        orchestrator._begin_attempt("P1", stage)
        orchestrator._capture_baseline("P1", gitrepo.root)
        with engine.single_runner(tmp_path / "state"):
            result = orchestrator._coding(gitrepo.root, "P1", kind, "implement")
        assert result.status == "COMPLETED"
        assert len(coder.qualifications) == 1
        assert len(coder.tasks) == 1
        assert coder.tasks[0].phase == kind
        entry = orchestrator.entry("P1")
        attempt_id = entry["execution"]["id"]
        assert entry["step_attempt_counts"]["code"] == 1
        assert len([
            item for item in entry["step_attempt_admissions"]
            if item["attempt_id"] == attempt_id
        ]) == 1
        operation = FixtureStore(tmp_path / "state").read_operation(attempt_id)
        assert operation["phase"] == FixturePhase.CLEANED.value
        assert entry["execution"]["fixture_operation"]["phase"] == FixturePhase.CLEANED.value


def test_engine_absent_or_changed_baseline_refuses_before_admission(tmp_path):
    for mutate in (False, True):
        case = tmp_path / f"case-{mutate}"
        case.mkdir()
        with HealthServer() as health:
            ambient = _ambient(health.endpoint)
            provider = FakeExternalProvider()
            gitrepo = make_repo(case)
            runtime = _runtime(case, gitrepo, provider, ambient)
            coder = RecordingCoder()
            orchestrator = _orchestrator(
                case, gitrepo, _spec(), runtime, coder, fixtures=True,
            )
            orchestrator._begin_attempt("P1", "CODE")
            if mutate:
                orchestrator._capture_baseline("P1", gitrepo.root)
                original = coder.qualify_fixture

                def mutating(task, original=original):
                    original(task)
                    (gitrepo.root / "changed-after-probe").write_text("changed")

                coder.qualify_fixture = mutating
            with engine.single_runner(case / "state"):
                with pytest.raises(
                    FixturePreparationError, match="FIXTURE_QUALIFICATION_FAILED"
                ):
                    orchestrator._coding(gitrepo.root, "P1", "code", "implement")
            entry = orchestrator.entry("P1")
            assert entry["step_attempt_counts"]["code"] == 0
            assert entry["step_attempt_admissions"] == []
            assert coder.tasks == []
            execution = entry["execution"]
            assert execution["fixture_pre_admission_failure"]["cleanup_phase"] == "CLEANED"
            assert FixtureStore(
                case / "state"
            ).read_operation(execution["id"])["phase"] == FixturePhase.CLEANED.value


def test_pre_admission_retry_requires_clean_unchanged_operation():
    attempt = {
        "id": "P1-00000001", "pr_id": "P1", "stage": "CODE", "status": "FAILED",
        "launch_state": "NOT_STARTED", "process": None, "result": None,
        "fixture_pre_admission_failure": {"operation_id": "P1-00000001",
                                          "cleanup_phase": "CLEANED", "code": "X"},
    }
    operation = {
        "operation_id": "P1-00000001", "pr_id": "P1", "stage": "CODE",
        "phase": "CLEANED", "workload": {"launched": False, "process": None},
    }
    assert cleaned_pre_admission_retry(
        operation=operation, attempt=attempt, admissions=[], worktree_unchanged=True,
    )
    assert not cleaned_pre_admission_retry(
        operation={**operation, "phase": "UNCERTAIN"}, attempt=attempt,
        admissions=[], worktree_unchanged=True,
    )
    assert not cleaned_pre_admission_retry(
        operation=operation, attempt=attempt, admissions=[{"attempt_id": "P1-00000001"}],
        worktree_unchanged=True,
    )
    assert not cleaned_pre_admission_retry(
        operation=operation, attempt={**attempt, "process": {"pid": 1}},
        admissions=[], worktree_unchanged=True,
    )
    assert not cleaned_pre_admission_retry(
        operation=operation, attempt=attempt, admissions=[], worktree_unchanged=False,
    )


# ---------------------------------------------------------------------------
# Deterministic native adapter probes (T8)
# ---------------------------------------------------------------------------


def _fake_codex_cli(path: Path, *, mode: str) -> None:
    script = f"""#!{sys.executable}
import json, os, urllib.request
from codegrinder.interfaces import FIXTURE_PROBE_COMMAND
mode = {mode!r}
marker = os.environ["CODEGRINDER_FIXTURE_PROBE_MARKER"]
url = os.environ["CODEGRINDER_FIXTURE_PROBE_URL"]
command = FIXTURE_PROBE_COMMAND
if mode == "wrong-url":
    url = "http://127.0.0.1:1/health"
try:
    status = urllib.request.urlopen(url, timeout=5).status
    result = "RESULT:" + marker + ":" + str(status)
except Exception:
    result = "RESULT:" + marker + ":FAILED"
print(json.dumps({{"type": "thread.started", "thread_id": "probe-thread"}}))
print(json.dumps({{"type": "turn.started"}}))
if mode != "no-tool":
    print(json.dumps({{"type": "item.started", "item": {{
        "id": "probe-1", "type": "command_execution", "command": command}}}}))
    exit_code = 1 if mode == "failed" else 0
    status_value = "failed" if mode == "failed" else "completed"
    output = result if mode != "wrong-marker" else "RESULT:wrong:" + str(status)
    if mode == "unrelated-token":
        output = ""
    print(json.dumps({{"type": "item.completed", "item": {{
        "id": "probe-1", "type": "command_execution", "status": status_value,
        "exit_code": exit_code, "output": output}}}}))
    if mode == "unrelated-token":
        print(json.dumps({{"type": "unrelated", "payload": result}}))
text = result if mode != "wrong-marker" else "RESULT:wrong:" + str(status)
print(json.dumps({{"type": "item.completed", "item": {{"type": "agent_message", "text": text}}}}))
print(json.dumps({{"type": "turn.completed", "usage": {{}}}}))
"""
    path.write_text(script)
    path.chmod(0o755)


def _fake_pi_cli(path: Path, *, mode: str) -> None:
    script = f"""#!{sys.executable}
import json, os, urllib.request
from codegrinder.interfaces import FIXTURE_PROBE_COMMAND
mode = {mode!r}
marker = os.environ["CODEGRINDER_FIXTURE_PROBE_MARKER"]
url = os.environ["CODEGRINDER_FIXTURE_PROBE_URL"]
command = FIXTURE_PROBE_COMMAND
if mode == "wrong-url":
    url = "http://127.0.0.1:1/health"
try:
    status = urllib.request.urlopen(url, timeout=5).status
    result = "RESULT:" + marker + ":" + str(status)
except Exception:
    result = "RESULT:" + marker + ":FAILED"
print(json.dumps({{"type": "session", "id": "probe-session"}}))
if mode != "no-tool":
    print(json.dumps({{"type": "tool_execution_start", "toolCallId": "call-1",
                       "toolName": "bash", "args": {{"command": command, "timeout": 30}}}}))
    if mode == "root-update":
        for partial in ("partial", "partial-again"):
            print(json.dumps({{"type": "tool_execution_update", "toolCallId": "call-1",
                               "toolName": "bash",
                               "args": {{"command": command, "timeout": 30}},
                               "partialResult": {{"content": [{{"type": "text",
                                                               "text": partial}}]}}}}))
    if mode == "unrelated-update":
        print(json.dumps({{"type": "tool_execution_update", "toolCallId": "call-2",
                           "toolName": "bash",
                           "args": {{"command": "echo unrelated", "timeout": 30}},
                           "partialResult": {{"content": [{{"type": "text",
                                                           "text": result}}]}}}}))
    if mode == "child-tool":
        child = {{"toolCallId": "child-1", "parentToolCallId": "call-1",
                  "toolName": "bash"}}
        print(json.dumps({{**child, "type": "tool_execution_start",
                           "args": {{"command": "echo child"}}}}))
        print(json.dumps({{**child, "type": "tool_execution_update",
                           "args": {{"command": "echo child"}}}}))
        print(json.dumps({{**child, "type": "tool_execution_end", "isError": False,
                           "result": {{"content": [{{"type": "text",
                                                   "text": "child"}}]}}}}))
    output = result if mode != "wrong-marker" else "RESULT:wrong:" + str(status)
    if mode == "unrelated-token":
        output = ""
    print(json.dumps({{"type": "tool_execution_end", "toolCallId": "call-1",
                       "toolName": "bash", "isError": mode == "failed",
                       "result": {{"content": [{{"type": "text", "text": output}}]}}}}))
    if mode == "unrelated-token":
        print(json.dumps({{"type": "unrelated", "payload": result}}))
text = result if mode != "wrong-marker" else "RESULT:wrong:" + str(status)
print(json.dumps({{"type": "message_end", "message": {{
    "role": "assistant", "stopReason": "stop", "provider": "test-provider",
    "model": "test-model", "content": [{{"type": "text", "text": text}}]}}}}))
print(json.dumps({{"type": "agent_settled", "aborted": False}}))
"""
    path.write_text(script)
    path.chmod(0o755)


_PROBE_RECEIPT_ENV = "CG_TEST_PROBE_RECEIPT"
_CHILD_RECEIPT_ENV = "CG_TEST_CHILD_RECEIPT"


def _fake_native_coding_cli(
    path: Path, *, adapter: str, endpoint: str, ambient: dict[str, str],
    coding_hold_seconds: int = 0, fixture_free: bool = False,
) -> None:
    """One real executable with adapter-specific probe and coding branches."""
    expected = {
        "FIXTURE_ENDPOINT": endpoint,
        "FIXTURE_REGION": ambient["FIXTURE_REGION"],
        "FIXTURE_ACCESS_KEY": ambient["FIXTURE_ACCESS_KEY"],
        "FIXTURE_SECRET_KEY": ambient["FIXTURE_SECRET_KEY"],
    }
    template = r'''#!__PYTHON__
import json, os, sys, time, urllib.parse, urllib.request
from pathlib import Path
from codegrinder.interfaces import (
    FIXTURE_PROBE_COMMAND, FIXTURE_PROBE_MARKER_ENV, FIXTURE_PROBE_URL_ENV,
)
adapter = __ADAPTER__
FIXTURE_FREE = __FIXTURE_FREE__
expected = __EXPECTED__
all_names = [*expected, "FIXTURE_BUCKET"]
probe_controls = [FIXTURE_PROBE_MARKER_ENV, FIXTURE_PROBE_URL_ENV]
sys.stdin.buffer.read()
probe_receipt_path = os.environ["CG_TEST_PROBE_RECEIPT"]
child_receipt_path = os.environ["CG_TEST_CHILD_RECEIPT"]
if (not FIXTURE_FREE) and FIXTURE_PROBE_MARKER_ENV in os.environ:
    marker = os.environ[FIXTURE_PROBE_MARKER_ENV]
    url = os.environ[FIXTURE_PROBE_URL_ENV]
    try:
        status = urllib.request.urlopen(url, timeout=5).status
        result = "RESULT:" + marker + ":" + str(status)
    except Exception:
        status = None
        result = "RESULT:" + marker + ":FAILED"
    with open(probe_receipt_path, "w", encoding="utf-8") as handle:
        json.dump({
            "phase": "probe",
            "request_path": urllib.parse.urlsplit(url).path,
            "status": status,
            "fixture_exports_absent": {
                name: name not in os.environ for name in all_names
            },
            "probe_controls_present": {
                name: name in os.environ for name in probe_controls
            },
        }, handle, sort_keys=True)
    if adapter == "codex":
        print(json.dumps({"type": "thread.started", "thread_id": "probe-thread"}))
        print(json.dumps({"type": "turn.started"}))
        print(json.dumps({"type": "item.started", "item": {
            "id": "probe-1", "type": "command_execution",
            "command": FIXTURE_PROBE_COMMAND}}))
        print(json.dumps({"type": "item.completed", "item": {
            "id": "probe-1", "type": "command_execution",
            "status": "completed", "exit_code": 0, "output": result}}))
        print(json.dumps({"type": "item.completed", "item": {
            "type": "agent_message", "text": result}}))
        print(json.dumps({"type": "turn.completed", "usage": {}}))
    else:
        print(json.dumps({"type": "session", "id": "probe-session"}))
        print(json.dumps({"type": "tool_execution_start", "toolCallId": "call-1",
                          "toolName": "bash",
                          "args": {"command": FIXTURE_PROBE_COMMAND,
                                   "timeout": 30}}))
        print(json.dumps({"type": "tool_execution_end", "toolCallId": "call-1",
                          "toolName": "bash", "isError": False,
                          "result": {"content": [{"type": "text",
                                                  "text": result}]}}))
        print(json.dumps({"type": "message_end", "message": {
            "role": "assistant", "stopReason": "stop",
            "provider": "test-provider", "model": "test-model",
            "content": [{"type": "text", "text": result}]}}))
        print(json.dumps({"type": "agent_settled", "aborted": False}))
    raise SystemExit(0)
state_dir = os.environ.get("CG_TEST_STATE_DIR")
attempt_id = os.environ.get("CG_TEST_EXPECT_ATTEMPT_ID")
baseline_present = False
if isinstance(state_dir, str) and state_dir and isinstance(attempt_id, str) and attempt_id:
    baseline_present = Path(
        state_dir, "attempt-observations", "P1", attempt_id,
        "attempt-baseline.json",
    ).is_file()
with open(child_receipt_path, "w", encoding="utf-8") as handle:
    json.dump({
        "phase": "coding",
        "pid": os.getpid(),
        "export_present": {name: name in os.environ for name in all_names},
        "export_equal": {
            name: os.environ.get(name) == value
            for name, value in expected.items()
        },
        "ambient_equal": os.environ.get("UNRELATED_SENTINEL") == "unrelated-sentinel",
        "artifact_directory_absent": (
            "CODEGRINDER_CHECK_ARTIFACT_DIR" not in os.environ
        ),
        "ordinary_ambient_equal": (
            os.environ.get("CG_FIXTURE_FREE_AMBIENT") == "ordinary-ambient-value"
        ),
        "baseline_present": baseline_present,
        "probe_controls_absent": {
            name: name not in os.environ for name in probe_controls
        },
        "undeclared_fixture_names": sorted(
            name for name in os.environ
            if name.startswith("FIXTURE_") and name not in all_names
        ),
        "bucket": os.environ.get("FIXTURE_BUCKET"),
        "probe_receipt_present": os.path.exists(probe_receipt_path),
    }, handle, sort_keys=True)
if FIXTURE_FREE:
    if adapter == "codex":
        print(json.dumps({"type": "thread.started", "thread_id": "fixture-free-thread"}))
        print(json.dumps({"type": "turn.started"}))
        print(json.dumps({"type": "item.completed", "item": {
            "type": "agent_message", "text": "Fixture-free coding completed."}}))
        print(json.dumps({"type": "turn.completed", "usage": {}}))
    else:
        print(json.dumps({"type": "session", "id": "fixture-free-session"}))
        print(json.dumps({"type": "message_end", "message": {
            "role": "assistant", "stopReason": "stop",
            "provider": "test-provider", "model": "test-model",
            "content": [{"type": "text", "text": "Fixture-free coding completed."}]}}))
        print(json.dumps({"type": "agent_settled", "aborted": False}))
    raise SystemExit(0)
if "FIXTURE_BUCKET" not in os.environ:
    raise SystemExit(23)
time.sleep(__CODING_HOLD__)
if adapter == "codex":
    print(json.dumps({"type": "thread.started", "thread_id": "coding-thread"}))
    print(json.dumps({"type": "turn.started"}))
    print(json.dumps({"type": "item.completed", "item": {
        "type": "agent_message", "text": "Fixture coding completed."}}))
    print(json.dumps({"type": "turn.completed", "usage": {}}))
else:
    print(json.dumps({"type": "session", "id": "coding-session"}))
    print(json.dumps({"type": "message_end", "message": {
        "role": "assistant", "stopReason": "stop",
        "provider": "test-provider", "model": "test-model",
        "content": [{"type": "text", "text": "Fixture coding completed."}]}}))
    print(json.dumps({"type": "agent_settled", "aborted": False}))
'''
    script = (
        template.replace("__PYTHON__", sys.executable)
        .replace("__ADAPTER__", repr(adapter))
        .replace("__FIXTURE_FREE__", repr(bool(fixture_free)))
        .replace("__EXPECTED__", repr(expected))
        .replace("__CODING_HOLD__", repr(coding_hold_seconds))
    )
    path.write_text(script)
    path.chmod(0o755)


def _fake_pi_close_fault_cli(
    path: Path, *, endpoint: str, ambient: dict[str, str],
) -> None:
    """Pi-shaped CLI: probe normally, then hold a real coding child open."""
    expected = {
        "FIXTURE_ENDPOINT": endpoint,
        "FIXTURE_REGION": ambient["FIXTURE_REGION"],
        "FIXTURE_ACCESS_KEY": ambient["FIXTURE_ACCESS_KEY"],
        "FIXTURE_SECRET_KEY": ambient["FIXTURE_SECRET_KEY"],
    }
    template = r'''#!__PYTHON__
import json, os, time, urllib.parse, urllib.request
from codegrinder.interfaces import (
    FIXTURE_PROBE_COMMAND, FIXTURE_PROBE_MARKER_ENV, FIXTURE_PROBE_URL_ENV,
)
expected = __EXPECTED__
all_names = [*expected, "FIXTURE_BUCKET"]
probe_controls = [FIXTURE_PROBE_MARKER_ENV, FIXTURE_PROBE_URL_ENV]
probe_receipt_path = os.environ["CG_TEST_PROBE_RECEIPT"]
child_receipt_path = os.environ["CG_TEST_CHILD_RECEIPT"]
if FIXTURE_PROBE_MARKER_ENV in os.environ:
    sys_stdin = __import__("sys").stdin
    sys_stdin.buffer.read()
    marker = os.environ[FIXTURE_PROBE_MARKER_ENV]
    url = os.environ[FIXTURE_PROBE_URL_ENV]
    try:
        status = urllib.request.urlopen(url, timeout=5).status
        result = "RESULT:" + marker + ":" + str(status)
    except Exception:
        status = None
        result = "RESULT:" + marker + ":FAILED"
    with open(probe_receipt_path, "w", encoding="utf-8") as handle:
        json.dump({
            "phase": "probe",
            "request_path": urllib.parse.urlsplit(url).path,
            "status": status,
            "fixture_exports_absent": {
                name: name not in os.environ for name in all_names
            },
            "probe_controls_present": {
                name: name in os.environ for name in probe_controls
            },
        }, handle, sort_keys=True)
    print(json.dumps({"type": "session", "id": "probe-session"}))
    print(json.dumps({"type": "tool_execution_start", "toolCallId": "call-1",
                      "toolName": "bash",
                      "args": {"command": FIXTURE_PROBE_COMMAND,
                               "timeout": 30}}))
    print(json.dumps({"type": "tool_execution_end", "toolCallId": "call-1",
                      "toolName": "bash", "isError": False,
                      "result": {"content": [{"type": "text",
                                              "text": result}]}}))
    print(json.dumps({"type": "message_end", "message": {
        "role": "assistant", "stopReason": "stop",
        "provider": "test-provider", "model": "test-model",
        "content": [{"type": "text", "text": result}]}}))
    print(json.dumps({"type": "agent_settled", "aborted": False}))
    raise SystemExit(0)
with open(child_receipt_path, "w", encoding="utf-8") as handle:
    json.dump({
        "phase": "coding",
        "pid": os.getpid(),
        "pgrp": os.getpgrp(),
        "export_present": {name: name in os.environ for name in all_names},
        "export_equal": {
            name: os.environ.get(name) == value
            for name, value in expected.items()
        },
        "ambient_equal": os.environ.get("UNRELATED_SENTINEL") == "unrelated-sentinel",
        "probe_controls_absent": {
            name: name not in os.environ for name in probe_controls
        },
        "undeclared_fixture_names": sorted(
            name for name in os.environ
            if name.startswith("FIXTURE_") and name not in all_names
        ),
        "bucket": os.environ.get("FIXTURE_BUCKET"),
    }, handle, sort_keys=True)
# The parent injects the close fault before this process can exit naturally.
time.sleep(60)
'''
    script = template.replace("__PYTHON__", sys.executable).replace(
        "__EXPECTED__", repr(expected)
    )
    path.write_text(script)
    path.chmod(0o755)


class _InjectedCloseFault:
    """Wrap a real temporary file and fail only on its post-spawn close."""

    def __init__(self, real, before_fault):
        self._real = real
        self._before_fault = before_fault
        self._faulted = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def __getattr__(self, name):
        return getattr(self._real, name)

    def close(self):
        if not self._faulted:
            self._faulted = True
            self._before_fault()
            self._real.close()
            raise OSError("injected input-file close failure")
        self._real.close()


def _install_close_fault(monkeypatch, before_fault) -> None:
    original = pi_module.tempfile.TemporaryFile

    def temporary_file(*args, **kwargs):
        return _InjectedCloseFault(original(*args, **kwargs), before_fault)

    monkeypatch.setattr(pi_module.tempfile, "TemporaryFile", temporary_file)


def _wait_for_receipt(path: Path, timeout: float = 5.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            try:
                return json.loads(path.read_text())
            except (OSError, json.JSONDecodeError):
                pass
        time.sleep(0.01)
    assert path.exists(), f"missing real child receipt: {path}"
    return json.loads(path.read_text())


@pytest.mark.parametrize(("adapter_factory", "writer", "argv0", "modes"), [
    (lambda executable: CodexCodingAdapter(executable=executable), _fake_codex_cli, "codex",
     ("ok", "no-tool", "wrong-url", "wrong-marker", "unrelated-token", "failed")),
    (lambda executable: PiAdapter(provider="test-provider", model="test-model",
                                  executable=executable), _fake_pi_cli, "pi",
     ("ok", "no-tool", "wrong-url", "wrong-marker", "unrelated-token", "failed",
      "root-update", "unrelated-update")),
])
def test_native_probe_positive_and_negative_controls(
    tmp_path, adapter_factory, writer, argv0, modes,
):
    with HealthServer() as health:
        for mode in modes:
            cli = tmp_path / f"{argv0}-{mode}"
            writer(cli, mode=mode)
            adapter = adapter_factory(str(cli))
            task = FixtureQualificationTask(
                worktree=tmp_path, state_dir=tmp_path / "state",
                url=health.endpoint + "/health", marker="marker-" + mode,
                timeout_seconds=20,
            )
            if mode in ("ok", "root-update"):
                adapter.qualify_fixture(task)
            else:
                with pytest.raises(FixtureProbeFailure) as failed:
                    adapter.qualify_fixture(task)
                assert failed.value.reason.name == {
                    "no-tool": "NO_TOOL_EXECUTION",
                    "failed": "TOOL_FAILED",
                    "wrong-marker": "INVALID_TOOL_RESULT",
                    "wrong-url": "INVALID_TOOL_RESULT",
                    "unrelated-token": "INVALID_TOOL_RESULT",
                    "unrelated-update": "INVALID_TOOL_EVENTS",
                }[mode]
        assert health.requests


def test_second_codex_probe_failure_is_attempt_bound_and_secret_free(tmp_path, monkeypatch, capsys):
    with HealthServer() as health:
        ambient = _ambient(health.endpoint)
        gitrepo = make_repo(tmp_path)
        runtime = _runtime(tmp_path, gitrepo, FakeExternalProvider(), ambient)
        coder = RecordingCoder()
        orchestrator = _orchestrator(tmp_path, gitrepo, _spec(), runtime, coder, fixtures=True)
        orchestrator.transition("P1", "CODE", "test")
        monkeypatch.setattr(orchestrator, "prepare", lambda pid: (gitrepo.root, "test"))
        monkeypatch.setattr(orchestrator, "coding_prompt", lambda *args, **kwargs: "implement")
        monkeypatch.setattr(engine, "fixture_health_urls", lambda *_: (
            health.endpoint + "/first", health.endpoint + "/private-probe-path",
        ))

        def qualify(task):
            coder.qualifications.append(task)
            events = _codex_probe_events(task.marker)
            if len(coder.qualifications) == 2:
                events[2]["item"]["command"] = "secret-command"
            validate_codex_probe(tuple(events), task.marker)

        coder.qualify_fixture = qualify
        with engine.single_runner(tmp_path / "state"):
            with pytest.raises(FixturePreparationError) as failed:
                orchestrator.advance({"id": "P1"})
            orchestrator.stop("P1", failed.value)
        entry = orchestrator.entry("P1")
        assert entry["stopped_reason"] == f"FixturePreparationError: {failed.value}"
        execution = entry["execution"]
        audit = json.loads(orchestrator._attempt_path("P1", execution["id"]).read_text())
        assert audit["step_result"] == execution["step_result"]
        assert audit["step_result"]["error_code"] == audit["reason_code"] == "FIXTURE_QUALIFICATION_FAILED"
        assert audit["step_result"]["failure_category"] == "ENVIRONMENT"
        assert audit["step_result"]["verdict"] is None
        captured = capsys.readouterr()
        assert any("event=WORKFLOW_STOPPED " in line and "error_code=FIXTURE_QUALIFICATION_FAILED" in line
                   for line in captured.out.splitlines())
        assert execution["fixture_probe_failure"] == audit["fixture_probe_failure"] == {
            "target_index": 2, "reason": "COMMAND_MISMATCH",
        }
        assert execution["fixture_pre_admission_failure"]["cleanup_phase"] == "CLEANED"
        assert execution["launch_state"] == "NOT_STARTED"
        assert not coder.tasks and not entry["step_attempt_admissions"]
        for secret in ("secret-command", "private-probe-path", coder.qualifications[-1].marker,
                       ambient["FIXTURE_SECRET_KEY"], ambient["FIXTURE_ACCESS_KEY"]):
            assert secret not in json.dumps([entry, audit]) + captured.out + captured.err


def test_pi_adapter_and_engine_reject_subagent_tool_before_admission(tmp_path):
    with HealthServer() as health:
        ambient = _ambient(health.endpoint)
        provider = FakeExternalProvider()
        gitrepo = make_repo(tmp_path)
        runtime = _runtime(tmp_path, gitrepo, provider, ambient)
        cli = tmp_path / "pi-child-tool"
        _fake_pi_cli(cli, mode="child-tool")
        adapter = PiAdapter(
            provider="test-provider", model="test-model", executable=str(cli),
        )
        direct = FixtureQualificationTask(
            worktree=tmp_path, state_dir=tmp_path / "direct",
            url=health.endpoint + "/health", marker="child-marker",
            timeout_seconds=20,
        )
        with pytest.raises(FixtureProbeFailure):
            adapter.qualify_fixture(direct)
        assert health.requests

        coder = RecordingCoder()
        coder.qualify_fixture = adapter.qualify_fixture
        orchestrator = _orchestrator(
            tmp_path, gitrepo, _spec(), runtime, coder, fixtures=True,
        )
        orchestrator._begin_attempt("P1", "CODE")
        orchestrator._capture_baseline("P1", gitrepo.root)
        with engine.single_runner(tmp_path / "state"):
            with pytest.raises(
                FixturePreparationError, match="FIXTURE_QUALIFICATION_FAILED"
            ):
                orchestrator._coding(gitrepo.root, "P1", "code", "implement")
        assert coder.tasks == []
        assert orchestrator.entry("P1")["step_attempt_counts"]["code"] == 0
        assert orchestrator.entry("P1")["step_attempt_admissions"] == []


@pytest.mark.parametrize(("stage", "kind"), [("CODE", "code"), ("CODE_FIXUP", "fixup")])
def test_pi_and_engine_reject_unrelated_root_update_before_admission(
    tmp_path, stage, kind,
):
    """The shared Pi parser, adapter and both engine coding stages refuse an
    otherwise valid controlled probe that carries an unrelated root update.

    The fake CLI performs its successful controlled HTTP request and emits a
    fully valid result, final answer and settlement; only the extra root
    ``tool_execution_update`` distinguishes the rejected stream.
    """
    with HealthServer() as health:
        ambient = _ambient(health.endpoint)
        provider = FakeExternalProvider()
        gitrepo = make_repo(tmp_path)
        runtime = _runtime(tmp_path, gitrepo, provider, ambient)
        cli = tmp_path / f"pi-unrelated-update-{kind}"
        _fake_pi_cli(cli, mode="unrelated-update")
        adapter = PiAdapter(
            provider="test-provider", model="test-model", executable=str(cli),
        )
        direct = FixtureQualificationTask(
            worktree=tmp_path, state_dir=tmp_path / "direct",
            url=health.endpoint + "/health", marker="unrelated-update-marker",
            timeout_seconds=20,
        )
        with pytest.raises(FixtureProbeFailure):
            adapter.qualify_fixture(direct)
        # The CLI reached the controlled probe and answered with HTTP 200, so
        # the failure is the update parser, not bad fake-CLI output or HTTP.
        assert health.requests and health.requests[0][0] == "/health"

        coder = RecordingCoder()

        def qualify(task):
            coder.qualifications.append(task)
            adapter.qualify_fixture(task)

        coder.qualify_fixture = qualify
        orchestrator = _orchestrator(
            tmp_path, gitrepo, _spec(), runtime, coder, fixtures=True,
        )
        orchestrator._begin_attempt("P1", stage)
        orchestrator._capture_baseline("P1", gitrepo.root)
        with engine.single_runner(tmp_path / "state"):
            with pytest.raises(
                FixturePreparationError, match="FIXTURE_QUALIFICATION_FAILED"
            ):
                orchestrator._coding(gitrepo.root, "P1", kind, "implement")
        entry = orchestrator.entry("P1")
        assert coder.tasks == []
        assert coder.child_pids == []
        assert len(coder.qualifications) == 1
        assert coder.qualifications[0].marker == "fixture-marker-sentinel"
        assert entry["step_attempt_counts"]["code"] == 0
        assert entry["step_attempt_admissions"] == []
        # External fixtures are not provider-destroyed; the validated session
        # still releases its operation record with zero admission.
        assert [call[0] for call in provider.calls] == [
            "validate", "provision", "ready",
        ]
        execution = entry["execution"]
        assert execution["fixture_probe_failure"] == {"target_index": 1, "reason": "INVALID_TOOL_EVENTS"}
        assert execution["status"] == "RUNNING"
        assert execution["launch_state"] == "NOT_STARTED"
        assert execution["process"] is None
        assert execution["fixture_pre_admission_failure"]["cleanup_phase"] == "CLEANED"
        operation = FixtureStore(tmp_path / "state").read_operation(execution["id"])
        assert operation["phase"] == FixturePhase.CLEANED.value
        assert operation["error"]["code"] == "FIXTURE_QUALIFICATION_FAILED"
        assert operation["workload"] == {"launched": False, "process": None}
        serialized = json.dumps(execution)
        assert ambient["FIXTURE_SECRET_KEY"] not in serialized
        assert ambient["FIXTURE_ACCESS_KEY"] not in serialized


@pytest.mark.parametrize(("stage", "kind"), [("CODE", "code"), ("CODE_FIXUP", "fixup")])
def test_engine_admits_matching_root_update_stream_once(tmp_path, stage, kind):
    """A matching streaming update is valid evidence and admits exactly once."""
    with HealthServer() as health:
        ambient = _ambient(health.endpoint)
        provider = FakeExternalProvider()
        gitrepo = make_repo(tmp_path)
        runtime = _runtime(tmp_path, gitrepo, provider, ambient)
        cli = tmp_path / f"pi-root-update-{kind}"
        _fake_pi_cli(cli, mode="root-update")
        adapter = PiAdapter(
            provider="test-provider", model="test-model", executable=str(cli),
        )
        coder = RecordingCoder()

        def qualify(task):
            coder.qualifications.append(task)
            adapter.qualify_fixture(task)

        coder.qualify_fixture = qualify
        orchestrator = _orchestrator(
            tmp_path, gitrepo, _spec(), runtime, coder, fixtures=True,
        )
        orchestrator._begin_attempt("P1", stage)
        orchestrator._capture_baseline("P1", gitrepo.root)
        with engine.single_runner(tmp_path / "state"):
            result = orchestrator._coding(gitrepo.root, "P1", kind, "implement")
        assert result.status == "COMPLETED"
        assert len(coder.tasks) == 1
        task = coder.tasks[0]
        assert task.phase == kind
        assert task.environment is not None
        expected = {
            "FIXTURE_ENDPOINT": ambient["FIXTURE_ENDPOINT"],
            "FIXTURE_REGION": ambient["FIXTURE_REGION"],
            "FIXTURE_ACCESS_KEY": ambient["FIXTURE_ACCESS_KEY"],
            "FIXTURE_SECRET_KEY": ambient["FIXTURE_SECRET_KEY"],
            "UNRELATED_SENTINEL": "unrelated-sentinel",
        }
        for name, value in expected.items():
            assert task.environment[name] == value
        assert task.environment["FIXTURE_BUCKET"]
        for reserved in (FIXTURE_PROBE_MARKER_ENV, FIXTURE_PROBE_URL_ENV):
            assert reserved not in task.environment
        assert set(task.environment) == {*expected, "FIXTURE_BUCKET"}
        assert coder.qualifications
        assert coder.qualifications[0].marker == "fixture-marker-sentinel"
        entry = orchestrator.entry("P1")
        assert entry["step_attempt_counts"]["code"] == 1
        attempt_id = entry["execution"]["id"]
        admissions = [
            item for item in entry["step_attempt_admissions"]
            if item["attempt_id"] == attempt_id
        ]
        assert len(admissions) == 1
        assert entry["execution"]["fixture_operation"]["phase"] == FixturePhase.CLEANED.value
        # External fixtures are not provider-destroyed; the validated session
        # still releases its operation record with zero admission.
        assert [call[0] for call in provider.calls] == [
            "validate", "provision", "ready",
        ]


@pytest.mark.parametrize(("adapter_factory", "error_type", "expected"), [
    (lambda executable: CodexCodingAdapter(executable=executable),
     CodexPreSpawnError, "CODEX_CODING_LAUNCH_FAILED"),
    (lambda executable: PiAdapter(
        provider="test-provider", model="test-model", executable=executable,
    ), PiPreSpawnError, "PI_LAUNCH_FAILED"),
])
def test_coding_adapters_type_real_pre_spawn_spawn_failures_without_child(
    tmp_path, adapter_factory, error_type, expected,
):
    receipt = tmp_path / "never-started.json"
    adapter = adapter_factory(str(tmp_path / "missing-native-executable"))
    task = CodingTask(
        worktree=tmp_path, pr_id="P1", phase="code", prompt="implement",
        artifacts=tmp_path / "artifacts", state_dir=tmp_path / "state",
        fixup_number=0, timeout_seconds=5,
        environment={"PATH": "/usr/bin", _CHILD_RECEIPT_ENV: str(receipt)},
    )
    with pytest.raises(error_type, match=expected) as caught:
        adapter.execute(task)
    assert isinstance(caught.value, CodingPreSpawnFailure)
    assert not receipt.exists()


@pytest.mark.parametrize(("adapter_factory", "module", "error_type", "expected"), [
    (lambda: CodexCodingAdapter(executable="codex"),
     "codegrinder.adapters.codex_coding", CodexPreSpawnError,
     "CODEX_CODING_ENVIRONMENT_INVALID"),
    (lambda: PiAdapter(provider="test-provider", model="test-model"),
     "codegrinder.adapters.pi", PiPreSpawnError, "PI_ENVIRONMENT_INVALID"),
])
def test_coding_adapters_type_invalid_environment_before_spawn(
    tmp_path, monkeypatch, adapter_factory, module, error_type, expected,
):
    spawned: list[object] = []

    async def spawn(*args, **kwargs):
        spawned.append((args, kwargs))
        raise AssertionError("invalid environment must not spawn")

    monkeypatch.setattr(module + ".asyncio.create_subprocess_exec", spawn)
    task = CodingTask(
        worktree=tmp_path, pr_id="P1", phase="code", prompt="implement",
        artifacts=tmp_path / "artifacts", state_dir=tmp_path / "state",
        fixup_number=0, timeout_seconds=5, environment=[],
    )
    with pytest.raises(error_type, match=expected) as caught:
        adapter_factory().execute(task)
    assert isinstance(caught.value, CodingPreSpawnFailure)
    assert spawned == []


@pytest.mark.parametrize("failure", ["create", "write", "seek"])
def test_pi_pre_spawn_input_file_faults_are_typed_without_child(
    tmp_path, monkeypatch, failure,
):
    receipt = tmp_path / "never-started.json"
    executable = tmp_path / "pi-would-run"
    executable.write_text(
        "#!" + sys.executable + "\n"
        "import json, os, pathlib\n"
        f"pathlib.Path({str(receipt)!r}).write_text(json.dumps({{'pid': os.getpid()}}))\n"
    )
    executable.chmod(0o755)
    spawned: list[object] = []

    async def spawn(*args, **kwargs):
        spawned.append((args, kwargs))
        raise AssertionError("pre-spawn file fault must not spawn")

    monkeypatch.setattr(pi_module.asyncio, "create_subprocess_exec", spawn)
    original = pi_module.tempfile.TemporaryFile

    if failure == "create":
        def temporary_file(*args, **kwargs):
            raise OSError("injected create failure")
    else:
        class FaultyFile:
            def __init__(self, real):
                self._real = real

            def write(self, data):
                if failure == "write":
                    raise OSError("injected write failure")
                return self._real.write(data)

            def seek(self, *args):
                if failure == "seek":
                    raise OSError("injected seek failure")
                return self._real.seek(*args)

            def close(self):
                return self._real.close()

            def __getattr__(self, name):
                return getattr(self._real, name)

        def temporary_file(*args, **kwargs):
            return FaultyFile(original(*args, **kwargs))

    monkeypatch.setattr(pi_module.tempfile, "TemporaryFile", temporary_file)
    adapter = PiAdapter(
        provider="test-provider", model="test-model", executable=str(executable),
    )
    task = CodingTask(
        worktree=tmp_path, pr_id="P1", phase="code", prompt="implement",
        artifacts=tmp_path / "artifacts", state_dir=tmp_path / "state",
        fixup_number=0, timeout_seconds=5,
        environment={"PATH": "/usr/bin", _CHILD_RECEIPT_ENV: str(receipt)},
    )
    with pytest.raises(PiPreSpawnError, match="PI_LAUNCH_FAILED") as caught:
        adapter.execute(task)
    assert isinstance(caught.value, CodingPreSpawnFailure)
    assert spawned == []
    assert not receipt.exists()


def test_pi_callback_oserror_is_post_spawn_and_terminates_real_child(
    tmp_path, monkeypatch,
):
    receipt = tmp_path / "callback-child.json"
    executable = tmp_path / "pi-callback-child"
    executable.write_text(
        "#!" + sys.executable + "\n"
        "import json, os, pathlib, time\n"
        f"pathlib.Path({str(receipt)!r}).write_text(json.dumps({{'pid': os.getpid()}}))\n"
        "time.sleep(60)\n"
    )
    executable.chmod(0o755)
    callbacks: list[int] = []
    child_pid = None

    def started(pid):
        nonlocal child_pid
        child_pid = _wait_for_receipt(receipt)["pid"]
        assert pid == child_pid
        callbacks.append(pid)
        raise OSError("injected callback failure")

    adapter = PiAdapter(
        provider="test-provider", model="test-model", executable=str(executable),
    )
    task = CodingTask(
        worktree=tmp_path, pr_id="P1", phase="code", prompt="implement",
        artifacts=tmp_path / "artifacts", state_dir=tmp_path / "state",
        fixup_number=0, timeout_seconds=5,
        environment={"PATH": "/usr/bin"}, on_process_started=started,
    )
    try:
        with pytest.raises(OSError, match="injected callback failure") as caught:
            adapter.execute(task)
        assert not isinstance(caught.value, CodingPreSpawnFailure)
        assert callbacks == [child_pid]
        with pytest.raises(ProcessLookupError):
            os.killpg(child_pid, 0)
    finally:
        if child_pid is not None:
            try:
                os.killpg(child_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


def test_pi_invalid_pid_is_post_spawn_without_identity(tmp_path, monkeypatch):
    class InvalidPidProcess:
        pid = 0
        stdout = object()
        stderr = object()
        returncode = None

        def terminate(self):
            self.returncode = -15

        def kill(self):
            self.returncode = -9

        async def wait(self):
            return self.returncode

    process = InvalidPidProcess()
    callbacks: list[int] = []

    async def spawn(*args, **kwargs):
        return process

    monkeypatch.setattr(pi_module.asyncio, "create_subprocess_exec", spawn)
    adapter = PiAdapter(provider="test-provider", model="test-model")
    task = CodingTask(
        worktree=tmp_path, pr_id="P1", phase="code", prompt="implement",
        artifacts=tmp_path / "artifacts", state_dir=tmp_path / "state",
        fixup_number=0, timeout_seconds=5, on_process_started=callbacks.append,
    )
    with pytest.raises(PiAdapterError, match="PI_PROCESS_ID_INVALID") as caught:
        adapter.execute(task)
    assert not isinstance(caught.value, CodingPreSpawnFailure)
    assert callbacks == []
    assert process.returncode == -15


def test_pi_post_spawn_stream_failure_is_not_pre_spawn(tmp_path, monkeypatch):
    class StreamlessProcess:
        pid = 4242
        stdout = None
        stderr = None
        returncode = None

        def terminate(self):
            self.returncode = -15

        def kill(self):
            self.returncode = -9

        async def wait(self):
            return self.returncode

    process = StreamlessProcess()
    callbacks: list[int] = []

    async def spawn(*args, **kwargs):
        return process

    async def terminate(candidate):
        candidate.terminate()

    monkeypatch.setattr(pi_module.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(pi_module, "_terminate_process", terminate)
    adapter = PiAdapter(provider="test-provider", model="test-model")
    task = CodingTask(
        worktree=tmp_path, pr_id="P1", phase="code", prompt="implement",
        artifacts=tmp_path / "artifacts", state_dir=tmp_path / "state",
        fixup_number=0, timeout_seconds=5, on_process_started=callbacks.append,
    )
    with pytest.raises(PiAdapterError, match="PI_MISSING_OUTPUT_STREAM") as caught:
        adapter.execute(task)
    assert not isinstance(caught.value, CodingPreSpawnFailure)
    assert callbacks == [4242]
    assert process.returncode == -15


@pytest.mark.parametrize(("stage", "kind"), [("CODE", "code"), ("CODE_FIXUP", "fixup")])
def test_engine_pi_close_failure_after_spawn_requires_observed_exit(
    tmp_path, monkeypatch, stage, kind,
):
    """A real Pi child is journaled before its input-file close can fail.

    The close fault is injected only after the child receipt exists. The
    adapter must have invoked the engine callback (saving LAUNCHED identity)
    before the failure, and the session may clean only after an independent
    observation of that identity's exit.
    """
    with HealthServer() as health:
        probe_receipt = tmp_path / f"close-{kind}-probe.json"
        child_receipt = tmp_path / f"close-{kind}-child.json"
        ambient = {
            **_ambient(health.endpoint),
            _PROBE_RECEIPT_ENV: str(probe_receipt),
            _CHILD_RECEIPT_ENV: str(child_receipt),
        }
        provider = FakeExternalProvider()
        gitrepo = make_repo(tmp_path)
        runtime = _runtime(tmp_path, gitrepo, provider, ambient)
        cli = tmp_path / f"pi-close-{kind}"
        _fake_pi_close_fault_cli(cli, endpoint=health.endpoint, ambient=ambient)
        adapter = PiAdapter(
            provider="test-provider", model="test-model", executable=str(cli),
        )
        orchestrator = _orchestrator(
            tmp_path, gitrepo, _spec(), runtime, adapter, fixtures=True,
        )
        orchestrator.context = replace(
            orchestrator.context,
            coding_settings=CodingSettings(backoff=BackoffSettings(enabled=False)),
        )
        orchestrator._begin_attempt("P1", stage)
        orchestrator._capture_baseline("P1", gitrepo.root)
        captured: dict[str, object] = {}

        def before_fault():
            child = _wait_for_receipt(child_receipt)
            execution = orchestrator.entry("P1")["execution"]
            admissions = [
                item for item in orchestrator.entry("P1").get("step_attempt_admissions", [])
                if item.get("attempt_id") == execution["id"]
            ]
            captured.update(
                child=child,
                launch_state=execution["launch_state"],
                process=execution["process"],
                admissions=len(admissions),
            )

        _install_close_fault(monkeypatch, before_fault)
        with engine.single_runner(tmp_path / "state"):
            with pytest.raises(PiAdapterError, match="PI_INPUT_FILE_CLOSE_FAILED") as caught:
                orchestrator._coding(gitrepo.root, "P1", kind, "implement")

        assert not isinstance(caught.value, CodingPreSpawnFailure)
        child = captured["child"]
        assert captured["launch_state"] == "LAUNCHED"
        assert captured["process"]["pid"] == child["pid"]
        assert captured["admissions"] == 1
        entry = orchestrator.entry("P1")
        execution = entry["execution"]
        attempt_id = execution["id"]
        assert entry["step_attempt_counts"]["code"] == 1
        assert len([
            item for item in entry["step_attempt_admissions"]
            if item["attempt_id"] == attempt_id
        ]) == 1
        assert execution["launch_state"] == "LAUNCHED"
        assert execution["process"]["pid"] == child["pid"]
        assert execution["result"] is None
        assert "coding_results" not in entry
        assert probe_receipt.exists()
        assert json.loads(probe_receipt.read_text())["status"] == 200
        operation = FixtureStore(tmp_path / "state").read_operation(attempt_id)
        assert operation["phase"] == FixturePhase.CLEANED.value
        assert operation["error"]["code"] == "FIXTURE_WORKLOAD_LAUNCH_FAILED"
        assert operation["workload"]["launched"] is True
        assert operation["workload"]["process"]["pid"] == child["pid"]
        assert process_status(operation["workload"]["process"]) == "EXITED"
        report = report_path(
            orchestrator.artifact("P1"), phase=kind,
            fixup_number=entry["fixups"], attempt_id=attempt_id,
        )
        assert not report.exists()


@pytest.mark.parametrize(("adapter_factory", "adapter_name"), _F2_ADAPTERS)
@pytest.mark.parametrize(("stage", "kind"), [("CODE", "code"), ("CODE_FIXUP", "fixup")])
def test_engine_real_native_child_obeys_coding_deadline(
    tmp_path, adapter_factory, adapter_name, stage, kind,
):
    with HealthServer() as health:
        probe_receipt = tmp_path / f"{adapter_name}-{kind}-probe.json"
        child_receipt = tmp_path / f"{adapter_name}-{kind}-child.json"
        ambient = {
            **_ambient(health.endpoint),
            _PROBE_RECEIPT_ENV: str(probe_receipt),
            _CHILD_RECEIPT_ENV: str(child_receipt),
        }
        provider = FakeExternalProvider()
        gitrepo = make_repo(tmp_path)
        runtime = _runtime(tmp_path, gitrepo, provider, ambient)
        cli = tmp_path / f"{adapter_name}-{kind}-deadline"
        _fake_native_coding_cli(
            cli, adapter=adapter_name, endpoint=health.endpoint,
            ambient=ambient, coding_hold_seconds=60,
        )
        orchestrator = _orchestrator(
            tmp_path, gitrepo, _spec(), runtime, adapter_factory(str(cli)), fixtures=True,
        )
        orchestrator.context = replace(
            orchestrator.context,
            coding_settings=CodingSettings(
                backoff=BackoffSettings(enabled=False), timeout_seconds=2,
            ),
        )
        orchestrator._begin_attempt("P1", stage)
        orchestrator._capture_baseline("P1", gitrepo.root)
        child = None
        try:
            error_type = CodexCodingError if adapter_name == "codex" else PiAdapterError
            error_code = "CODEX_CODING_TIMEOUT" if adapter_name == "codex" else "PI_TIMEOUT"
            with engine.single_runner(tmp_path / "state"):
                with pytest.raises(error_type, match=error_code):
                    orchestrator._coding(gitrepo.root, "P1", kind, "implement")
            child = _wait_for_receipt(child_receipt)
            entry = orchestrator.entry("P1")
            execution = entry["execution"]
            attempt_id = execution["id"]
            assert json.loads(probe_receipt.read_text())["status"] == 200
            assert [path for path, _host in health.requests] == ["/health"]
            assert entry["step_attempt_counts"]["code"] == 1
            assert len([item for item in entry["step_attempt_admissions"]
                        if item["attempt_id"] == attempt_id]) == 1
            assert execution["coding_timeout_seconds"] == 2
            assert execution["launch_state"] == "LAUNCHED"
            assert execution["process"]["pid"] == child["pid"]
            assert execution["result"] is None
            assert "coding_results" not in entry
            assert "provider_backoff" not in entry
            operation = FixtureStore(tmp_path / "state").read_operation(attempt_id)
            assert process_status(operation["workload"]["process"]) == "EXITED"
            assert operation["phase"] == FixturePhase.CLEANED.value
            assert operation["error"]["code"] == "FIXTURE_WORKLOAD_LAUNCH_FAILED"
            assert not report_path(
                orchestrator.artifact("P1"), phase=kind,
                fixup_number=entry["fixups"], attempt_id=attempt_id,
            ).exists()
        finally:
            if child is None and child_receipt.exists():
                child = json.loads(child_receipt.read_text())
            if child is not None:
                identity = orchestrator.entry("P1")["execution"].get("process")
                if identity and process_status(identity) == "ACTIVE":
                    os.killpg(child["pid"], signal.SIGKILL)


@pytest.mark.parametrize(("adapter_factory", "adapter_name"), _F2_ADAPTERS)
@pytest.mark.parametrize(("stage", "kind"), [("CODE", "code"), ("CODE_FIXUP", "fixup")])
def test_engine_real_native_coding_child_receives_validated_exports(
    tmp_path, adapter_factory, adapter_name, stage, kind,
):
    """Production adapters launch a real coding child with only validated exports."""
    with HealthServer() as health:
        probe_receipt = tmp_path / f"{adapter_name}-{kind}-probe.json"
        child_receipt = tmp_path / f"{adapter_name}-{kind}-child.json"
        ambient = {
            **_ambient(health.endpoint),
            _PROBE_RECEIPT_ENV: str(probe_receipt),
            _CHILD_RECEIPT_ENV: str(child_receipt),
        }
        provider = FakeExternalProvider()
        gitrepo = make_repo(tmp_path)
        runtime = _runtime(tmp_path, gitrepo, provider, ambient)
        cli = tmp_path / f"{adapter_name}-{kind}-native"
        _fake_native_coding_cli(
            cli, adapter=adapter_name, endpoint=health.endpoint, ambient=ambient,
        )
        adapter = adapter_factory(str(cli))
        orchestrator = _orchestrator(tmp_path, gitrepo, _spec(), runtime, adapter, fixtures=True)
        orchestrator.context = replace(
            orchestrator.context,
            coding_settings=CodingSettings(backoff=BackoffSettings(enabled=False)),
        )
        orchestrator._begin_attempt("P1", stage)
        orchestrator._capture_baseline("P1", gitrepo.root)
        with engine.single_runner(tmp_path / "state"):
            result = orchestrator._coding(gitrepo.root, "P1", kind, "implement")

        assert result.status == "COMPLETED"
        entry = orchestrator.entry("P1")
        execution = entry["execution"]
        attempt_id = execution["id"]
        assert result.attempt_id == attempt_id
        assert entry["step_attempt_counts"]["code"] == 1
        assert len([
            item for item in entry["step_attempt_admissions"]
            if item["attempt_id"] == attempt_id
        ]) == 1
        operation = FixtureStore(tmp_path / "state").read_operation(attempt_id)
        assert operation["phase"] == FixturePhase.CLEANED.value
        assert operation["error"] is None
        assert operation["workload"]["launched"] is True
        instance_id = operation["instance_ids"][0]
        namespace = FixtureStore(tmp_path / "state").read_instance(instance_id)["namespace"]
        assert execution["fixture_operation"]["phase"] == FixturePhase.CLEANED.value

        probe = json.loads(probe_receipt.read_text())
        child = json.loads(child_receipt.read_text())
        assert probe["phase"] == "probe"
        assert probe["request_path"] == "/health"
        assert probe["status"] == 200
        assert all(probe["fixture_exports_absent"].values())
        assert all(probe["probe_controls_present"].values())
        assert child["phase"] == "coding"
        assert child["probe_receipt_present"] is True
        assert all(child["export_present"].values())
        assert all(child["export_equal"].values())
        assert child["ambient_equal"] is True
        assert all(child["probe_controls_absent"].values())
        assert child["undeclared_fixture_names"] == []
        assert child["bucket"] == namespace
        assert [path for path, _host in health.requests] == ["/health"]
        assert execution["process"]["pid"] == child["pid"]
        assert operation["workload"]["process"]["pid"] == child["pid"]
        assert Path(result.final_report_path).read_text() == "Fixture coding completed."
        serialized_result = json.dumps(result.__dict__)
        ordinary = [
            json.dumps(entry), serialized_result,
            Path(result.final_report_path).read_text(),
            Path(result.progress_path).read_text(),
            (tmp_path / "state" / "state.json").read_text(),
            "".join(
                path.read_text() for path in (tmp_path / "state" / "logs").rglob("*.log")
            ),
        ]
        for text in ordinary:
            assert ambient["FIXTURE_SECRET_KEY"] not in text
            assert ambient["FIXTURE_ACCESS_KEY"] not in text


@pytest.mark.parametrize(("adapter_factory", "adapter_name"), _F2_ADAPTERS)
@pytest.mark.parametrize(("stage", "kind"), [("CODE", "code"), ("CODE_FIXUP", "fixup")])
def test_engine_real_child_detects_dropped_export_after_successful_probe(
    tmp_path, monkeypatch, adapter_factory, adapter_name, stage, kind,
):
    """The coding child itself proves a validated export was dropped.

    Only the adapter's coding environment conversion is mutated; the probe,
    probe environment and process creation remain production paths. The probe
    succeeds, the child records the missing bucket and exits with a distinct
    controlled status, and cleanup follows the proven child exit.
    """
    with HealthServer() as health:
        probe_receipt = tmp_path / f"{adapter_name}-{kind}-negative-probe.json"
        child_receipt = tmp_path / f"{adapter_name}-{kind}-negative-child.json"
        ambient = {
            **_ambient(health.endpoint),
            _PROBE_RECEIPT_ENV: str(probe_receipt),
            _CHILD_RECEIPT_ENV: str(child_receipt),
        }
        provider = FakeExternalProvider()
        gitrepo = make_repo(tmp_path)
        runtime = _runtime(tmp_path, gitrepo, provider, ambient)
        cli = tmp_path / f"{adapter_name}-{kind}-negative-native"
        _fake_native_coding_cli(
            cli, adapter=adapter_name, endpoint=health.endpoint, ambient=ambient,
        )
        adapter = adapter_factory(str(cli))
        original_environment = type(adapter)._environment

        def drop_bucket(environment):
            converted = original_environment(environment)
            if isinstance(converted, dict):
                converted.pop("FIXTURE_BUCKET", None)
            return converted

        monkeypatch.setattr(
            type(adapter), "_environment", staticmethod(drop_bucket),
        )
        orchestrator = _orchestrator(tmp_path, gitrepo, _spec(), runtime, adapter, fixtures=True)
        orchestrator.context = replace(
            orchestrator.context,
            coding_settings=CodingSettings(backoff=BackoffSettings(enabled=False)),
        )
        orchestrator._begin_attempt("P1", stage)
        orchestrator._capture_baseline("P1", gitrepo.root)
        with engine.single_runner(tmp_path / "state"):
            with pytest.raises(Exception) as raised:
                orchestrator._coding(gitrepo.root, "P1", kind, "implement")
        assert "(23)" in str(raised.value)

        entry = orchestrator.entry("P1")
        execution = entry["execution"]
        attempt_id = execution["id"]
        assert entry["step_attempt_counts"]["code"] == 1
        assert len([
            item for item in entry["step_attempt_admissions"]
            if item["attempt_id"] == attempt_id
        ]) == 1
        assert "fixture_pre_admission_failure" not in execution
        assert execution["launch_state"] == "LAUNCHED"
        assert execution.get("result") is None
        assert "coding_results" not in entry

        probe = json.loads(probe_receipt.read_text())
        child = json.loads(child_receipt.read_text())
        assert probe["phase"] == "probe"
        assert probe["request_path"] == "/health"
        assert probe["status"] == 200
        assert all(probe["fixture_exports_absent"].values())
        assert child["phase"] == "coding"
        assert child["probe_receipt_present"] is True
        assert [name for name, present in child["export_present"].items() if not present] == [
            "FIXTURE_BUCKET"
        ]
        assert all(child["export_equal"].values())
        assert child["ambient_equal"] is True
        assert child["bucket"] is None
        assert execution["process"]["pid"] == child["pid"]
        report = report_path(
            orchestrator.artifact("P1"), phase=kind,
            fixup_number=entry["fixups"], attempt_id=attempt_id,
        )
        assert not report.exists()
        operation = FixtureStore(tmp_path / "state").read_operation(attempt_id)
        assert operation["phase"] == FixturePhase.CLEANED.value
        assert operation["error"]["code"] == "FIXTURE_WORKLOAD_LAUNCH_FAILED"
        assert operation["workload"]["launched"] is True
        assert operation["workload"]["process"]["pid"] == child["pid"]


def _codex_probe_events(marker: str, overrides=None):
    token = f"RESULT:{marker}:200"
    start = {
        "type": "item.started",
        "item": {"id": "probe-1", "type": "command_execution",
                 "command": FIXTURE_PROBE_COMMAND},
    }
    completed = {
        "type": "item.completed",
        "item": {"id": "probe-1", "type": "command_execution",
                 "status": "completed", "exit_code": 0,
                 "output": token + "\n"},
    }
    final = {
        "type": "item.completed",
        "item": {"type": "agent_message", "text": token},
    }
    events = [
        {"type": "thread.started", "thread_id": "probe"},
        {"type": "turn.started"},
        start,
        completed,
        final,
        {"type": "turn.completed", "usage": {}},
    ]
    for index, replacement in (overrides or {}).items():
        events[index] = replacement
    return events


def _pi_probe_events(marker: str, overrides=None):
    token = f"RESULT:{marker}:200"
    events = [
        {"type": "session", "id": "probe"},
        {"type": "tool_execution_start", "toolCallId": "call-1",
         "toolName": "bash",
         "args": {"command": FIXTURE_PROBE_COMMAND, "timeout": 30}},
        {"type": "tool_execution_end", "toolCallId": "call-1",
         "toolName": "bash", "isError": False,
         "result": {"content": [{"type": "text", "text": token + "\n"}]}},
        {"type": "message_end", "message": {
            "role": "assistant", "content": [{"type": "text", "text": token}],
        }},
        {"type": "agent_settled", "aborted": False},
    ]
    for index, replacement in (overrides or {}).items():
        events[index] = replacement
    return events


def _pi_update(**overrides):
    event = {
        "type": "tool_execution_update", "toolCallId": "call-1",
        "toolName": "bash",
        "args": {"command": FIXTURE_PROBE_COMMAND, "timeout": 30},
    }
    event.update(overrides)
    return event


def _pi_insert_update(events, update, index=2):
    return events[:index] + [update] + events[index:]


def test_native_probes_reject_unbound_altered_and_malformed_evidence():
    marker = "structured-marker"
    token = f"RESULT:{marker}:200"
    validate_codex_probe(tuple(_codex_probe_events(marker)), marker)
    validate_pi_probe(tuple(_pi_probe_events(marker)), marker)
    # Pi includes the optional timeout key with a null value when the model
    # omits it; that remains the exact controlled command.
    validate_pi_probe(tuple(_pi_probe_events(marker, {1: {
        "type": "tool_execution_start", "toolCallId": "call-1",
        "toolName": "bash",
        "args": {"command": FIXTURE_PROBE_COMMAND, "timeout": None},
    }})), marker)

    codex_negative = [
        _codex_probe_events(marker, {2: {
            "type": "item.started",
            "item": {"id": "probe-1", "type": "command_execution",
                     "command": FIXTURE_PROBE_COMMAND + " extra"},
        }}),
        _codex_probe_events(marker, {3: {
            "type": "item.completed",
            "item": {"id": "other", "type": "command_execution",
                     "status": "completed", "exit_code": 0,
                     "output": token},
        }}),
        _codex_probe_events(marker, {3: {
            "type": "item.completed",
            "item": {"id": "probe-1", "type": "command_execution",
                     "status": "failed", "exit_code": 1,
                     "output": token},
        }}),
        _codex_probe_events(marker, {3: {
            "type": "item.completed",
            "item": {"id": "probe-1", "type": "command_execution",
                     "status": "completed", "exit_code": 0, "output": ""},
        }, 2: {"type": "unrelated", "payload": token}}),
        _codex_probe_events(marker)[:2] + [
            {"type": "item.completed",
             "item": {"type": "agent_message", "text": token}},
            {"type": "turn.completed", "usage": {}},
        ],
        _codex_probe_events(marker)[:3] + [
            {"type": "item.started",
             "item": {"id": "extra", "type": "command_execution",
                      "command": FIXTURE_PROBE_COMMAND}},
            _codex_probe_events(marker)[3],
            _codex_probe_events(marker)[4],
            {"type": "turn.completed", "usage": {}},
        ],
    ]
    for events in codex_negative:
        with pytest.raises(FixtureProbeFailure):
            validate_codex_probe(tuple(events), marker)
    with pytest.raises(FixtureProbeFailure):
        parse_probe_stream('{"type": "item.completed"\n')

    pi_negative = [
        _pi_probe_events(marker, {1: {
            "type": "tool_execution_start", "toolCallId": "call-1",
            "toolName": "bash",
            "args": {"command": FIXTURE_PROBE_COMMAND, "timeout": 30,
                     "workdir": "/tmp"},
        }}),
        _pi_probe_events(marker, {2: {
            "type": "tool_execution_end", "toolCallId": "other",
            "toolName": "bash", "isError": False,
            "result": {"content": [{"type": "text", "text": token}]},
        }}),
        _pi_probe_events(marker, {2: {
            "type": "tool_execution_end", "toolCallId": "call-1",
            "toolName": "bash", "isError": True,
            "result": {"content": [{"type": "text", "text": token}]},
        }}),
        _pi_probe_events(marker, {1: {
            "type": "tool_execution_start", "toolCallId": "call-1",
            "toolName": "bash",
            "args": {"command": FIXTURE_PROBE_COMMAND, "timeout": 0},
        }}),
        _pi_probe_events(marker, {1: {
            "type": "tool_execution_start", "toolCallId": "call-1",
            "toolName": "bash",
            "args": {"command": FIXTURE_PROBE_COMMAND, "timeout": 3601},
        }}),
        _pi_probe_events(marker, {1: {
            "type": "tool_execution_start", "toolCallId": "call-1",
            "toolName": "bash",
            "args": {"command": FIXTURE_PROBE_COMMAND, "timeout": "30"},
        }}),
        _pi_probe_events(marker, {3: {
            "type": "message_end", "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": "prose " + token}],
            },
        }}),
        _pi_probe_events(marker, {4: {"type": "agent_settled", "aborted": True}}),
    ]
    for events in pi_negative:
        with pytest.raises(FixtureProbeFailure):
            validate_pi_probe(tuple(events), marker)


def test_native_probes_reject_early_fenced_and_subagent_evidence():
    marker = "structured-marker"
    token = f"RESULT:{marker}:200"

    # A final answer before the tool completes is not qualification evidence.
    codex_early = _codex_probe_events(marker)
    codex_early.insert(3, {
        "type": "item.completed",
        "item": {"type": "agent_message", "text": token},
    })
    with pytest.raises(FixtureProbeFailure):
        validate_codex_probe(tuple(codex_early), marker)
    # A Markdown fence around the result line is extra prose, not an exact line.
    with pytest.raises(FixtureProbeFailure):
        validate_codex_probe(tuple(_codex_probe_events(marker, {4: {
            "type": "item.completed",
            "item": {"type": "agent_message", "text": f"```\n{token}\n```"},
        }})), marker)
    # A different tool execution type is rejected even if it succeeds.
    with pytest.raises(FixtureProbeFailure):
        validate_codex_probe(tuple(_codex_probe_events(marker, {4: {
            "type": "item.completed",
            "item": {"type": "agent_message", "text": token},
        }})[:4] + [
            {"type": "item.started", "item": {
                "id": "file-1", "type": "file_change", "path": "x",
            }},
        ] + _codex_probe_events(marker)[4:]), marker)

    # Pi: a subagent may not supply the root execution evidence.
    subagent_only = _pi_probe_events(marker)
    subagent_only[1] = dict(subagent_only[1], parentToolCallId="root-call")
    subagent_only[2] = dict(subagent_only[2], parentToolCallId="root-call")
    with pytest.raises(FixtureProbeFailure):
        validate_pi_probe(tuple(subagent_only), marker)
    # Pi: any subagent tool start/end/update is extra execution, not evidence.
    root = _pi_probe_events(marker)
    child_events = (
        {"type": "tool_execution_start", "toolCallId": "child-1",
         "parentToolCallId": "call-1", "toolName": "bash",
         "args": {"command": "echo child"}},
        {"type": "tool_execution_update", "toolCallId": "child-1",
         "parentToolCallId": "call-1", "toolName": "bash",
         "args": {"command": "echo child"}},
        {"type": "tool_execution_end", "toolCallId": "child-1",
         "parentToolCallId": "call-1", "toolName": "bash",
         "isError": False,
         "result": {"content": [{"type": "text", "text": "child"}]}},
    )
    for child in child_events:
        with pytest.raises(FixtureProbeFailure):
            validate_pi_probe(tuple(root[:2] + [child] + root[2:]), marker)
    # Pi: final answer before the tool completes and a fenced answer are refused.
    pi_early = _pi_probe_events(marker)
    pi_early.insert(2, {
        "type": "message_end", "message": {
            "role": "assistant", "content": [{"type": "text", "text": token}],
        },
    })
    with pytest.raises(FixtureProbeFailure):
        validate_pi_probe(tuple(pi_early), marker)
    with pytest.raises(FixtureProbeFailure):
        validate_pi_probe(tuple(_pi_probe_events(marker, {3: {
            "type": "message_end", "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": f"```\n{token}\n```"}],
            },
        }})), marker)
    # Pi: settlement must be the successful final root event.
    with pytest.raises(FixtureProbeFailure):
        validate_pi_probe(tuple(_pi_probe_events(marker)[:-1]), marker)


def test_pi_root_update_is_bound_to_the_sole_controlled_call():
    marker = "update-marker"
    token = f"RESULT:{marker}:200"
    base = _pi_probe_events(marker)
    validate_pi_probe(tuple(base), marker)

    forged = _pi_update(
        partialResult={"content": [{"type": "text", "text": token}]},
    )
    # Absent, single and repeated matching streaming updates belong to the one
    # active call; an update's ``partialResult`` is never success evidence.
    validate_pi_probe(tuple(_pi_insert_update(base, forged)), marker)
    validate_pi_probe(
        tuple(_pi_insert_update(_pi_insert_update(base, forged), dict(forged))), marker,
    )
    validate_pi_probe(
        tuple(_pi_insert_update(base, _pi_update(
            partialResult={"content": [{"type": "text", "text": "noise"}]},
        ))), marker,
    )
    null_start = _pi_probe_events(marker, {1: {
        "type": "tool_execution_start", "toolCallId": "call-1",
        "toolName": "bash",
        "args": {"command": FIXTURE_PROBE_COMMAND, "timeout": None},
    }})
    validate_pi_probe(tuple(_pi_insert_update(null_start, _pi_update(
        args={"command": FIXTURE_PROBE_COMMAND},
    ))), marker)
    absent_start = _pi_probe_events(marker, {1: {
        "type": "tool_execution_start", "toolCallId": "call-1",
        "toolName": "bash", "args": {"command": FIXTURE_PROBE_COMMAND},
    }})
    validate_pi_probe(tuple(_pi_insert_update(absent_start, _pi_update(
        args={"command": FIXTURE_PROBE_COMMAND, "timeout": None},
    ))), marker)

    # Each negative differs from the valid stream only by its root update, so
    # the failure is attributable to the update accounting itself.
    negatives = [
        _pi_update(toolCallId="call-2"),
        _pi_update(toolCallId=""),
        _pi_update(toolCallId=None),
        _pi_update(toolName="read"),
        _pi_update(args={"command": FIXTURE_PROBE_COMMAND + " ", "timeout": 30}),
        _pi_update(args={"command": FIXTURE_PROBE_COMMAND, "timeout": 5}),
        _pi_update(args={"command": FIXTURE_PROBE_COMMAND, "timeout": "30"}),
        _pi_update(args={"command": FIXTURE_PROBE_COMMAND, "timeout": 30,
                         "workdir": "/tmp"}),
        _pi_update(args={"timeout": 30}),
        _pi_update(args=None),
    ]
    for update in negatives:
        with pytest.raises(FixtureProbeFailure):
            pi_tool_executions(tuple(_pi_insert_update(base, update)))
    # An update before the start, after the paired end, or from a child call is
    # refused even when every other event in the stream is valid evidence.
    for events in (
        base[:1] + [forged] + base[1:],
        base[:3] + [forged] + base[3:],
        base[:3] + [_pi_update(args={"command": FIXTURE_PROBE_COMMAND})] + base[3:],
        base[:3] + [_pi_update(args={"timeout": 30})] + base[3:],
        _pi_insert_update(base, {**forged, "parentToolCallId": "call-1"}),
    ):
        with pytest.raises(FixtureProbeFailure):
            pi_tool_executions(tuple(events))
    # While two root calls exist, neither may carry streaming updates. The
    # balanced two-call stream is otherwise accepted by the pairing parser.
    other_start = {
        "type": "tool_execution_start", "toolCallId": "call-2", "toolName": "bash",
        "args": {"command": FIXTURE_PROBE_COMMAND, "timeout": 30},
    }
    other_end = {
        "type": "tool_execution_end", "toolCallId": "call-2", "toolName": "bash",
        "isError": False, "result": {"content": [{"type": "text", "text": "other"}]},
    }
    assert len(pi_tool_executions(tuple(
        base[:2] + [other_start, other_end] + base[2:]
    ))) == 2
    with pytest.raises(FixtureProbeFailure):
        pi_tool_executions(tuple(
            base[:2] + [other_start, forged, other_end] + base[2:]
        ))
    # A forged ``partialResult`` cannot substitute for the paired end result.
    altered = _pi_insert_update(base, forged)
    altered[3] = {
        "type": "tool_execution_end", "toolCallId": "call-1",
        "toolName": "bash", "isError": False,
        "result": {"content": [{"type": "text", "text": "RESULT:forged:200"}]},
    }
    assert len(pi_tool_executions(tuple(altered))) == 1
    with pytest.raises(FixtureProbeFailure):
        validate_pi_probe(tuple(altered), marker)


def test_probe_process_reports_quiescence_and_terminates_on_timeout(tmp_path):
    marker_file = tmp_path / "probe-pid"
    sleeper = (
        "import os, subprocess, sys, time; "
        "open(sys.argv[1], 'w').write(str(os.getpid())); "
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
        "time.sleep(30)"
    )
    environment = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    try:
        with pytest.raises(FixtureProbeFailure) as timeout:
            run_probe_process(
                [sys.executable, "-c", sleeper, str(marker_file)],
                cwd=tmp_path, input_text="", environment=environment,
                timeout_seconds=1,
            )
        assert timeout.value.code == "FIXTURE_TIMEOUT"
        assert timeout.value.quiescent is True
        pid = int(marker_file.read_text())
        with pytest.raises(ProcessLookupError):
            os.killpg(pid, 0)
    finally:
        if marker_file.exists():
            try:
                os.killpg(int(marker_file.read_text()), 9)
            except (ProcessLookupError, ValueError):
                pass

    # A direct child that returns while a descendant survives is not quiescent.
    lingering_file = tmp_path / "lingering-pid"
    linger = (
        "import os, subprocess, sys; "
        "open(sys.argv[1], 'w').write(str(os.getpid())); "
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)"
    )
    try:
        with pytest.raises(FixtureProbeFailure) as unknown:
            run_probe_process(
                [sys.executable, "-c", linger, str(lingering_file)],
                cwd=tmp_path, input_text="", environment=environment,
                timeout_seconds=10,
            )
        assert unknown.value.code == "FIXTURE_WORKLOAD_UNKNOWN"
        assert unknown.value.quiescent is False
    finally:
        if lingering_file.exists():
            try:
                os.killpg(int(lingering_file.read_text()), 9)
            except (ProcessLookupError, ValueError):
                pass


def _stream_writer_script(stream: str, total: int, pid_file: str) -> list[str]:
    script = (
        "import os, sys, time; "
        f"stream = sys.{stream}.buffer; "
        f"open({pid_file!r}, 'w').write(str(os.getpid())); "
        f"total = {total}; "
        "chunk = b'x' * 65536; "
        "left = total\n"
        "while left > 0:\n"
        "    part = chunk[:min(left, len(chunk))]\n"
        "    stream.write(part); stream.flush(); left -= len(part)\n"
        "open(" + repr(pid_file) + " + '.done', 'w').write('done')\n"
        "time.sleep(30)\n"
    )
    return [sys.executable, "-c", script]


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_probe_process_accepts_each_stream_exactly_at_byte_cap(tmp_path, stream):
    pid_file = str(tmp_path / f"{stream}-cap-pid")
    script = (
        "import os, sys; "
        f"stream = sys.{stream}.buffer; "
        f"open({pid_file!r}, 'w').write(str(os.getpid())); "
        f"stream.write(b'x' * {_MAX_STREAM_BYTES}); stream.flush(); "
        f"open({pid_file!r} + '.done', 'w').write('done')"
    )
    output = run_probe_process(
        [sys.executable, "-c", script], cwd=tmp_path, input_text="",
        environment={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
        timeout_seconds=60,
    )
    if stream == "stdout":
        assert len(output.encode("utf-8")) == _MAX_STREAM_BYTES
    else:
        assert output == ""
    assert Path(pid_file + ".done").read_text() == "done"
    with pytest.raises(ProcessLookupError):
        os.killpg(int(Path(pid_file).read_text()), 0)


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_probe_process_rejects_each_stream_one_byte_over_cap_while_alive(
    tmp_path, stream
):
    pid_file = str(tmp_path / f"{stream}-overflow-pid")
    argv = _stream_writer_script(stream, _MAX_STREAM_BYTES + 1, pid_file)
    started = time.monotonic()
    try:
        with pytest.raises(FixtureProbeFailure) as overflow:
            run_probe_process(
                argv, cwd=tmp_path, input_text="",
                environment={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
                timeout_seconds=30,
            )
        elapsed = time.monotonic() - started
        assert overflow.value.code == "FIXTURE_QUALIFICATION_FAILED"
        assert overflow.value.quiescent is True
        # A post-communicate length check would not report this before the
        # producer's own 30-second lifetime elapsed.
        assert elapsed < 20
        assert Path(pid_file).exists()
        with pytest.raises(ProcessLookupError):
            os.killpg(int(Path(pid_file).read_text()), 0)
    finally:
        if Path(pid_file).exists():
            try:
                os.killpg(int(Path(pid_file).read_text()), 9)
            except (ProcessLookupError, ValueError):
                pass


def test_probe_process_deadline_bounds_a_blocked_stdin_write(tmp_path):
    script = "import time; time.sleep(30)"
    with pytest.raises(FixtureProbeFailure) as timeout:
        run_probe_process(
            [sys.executable, "-c", script], cwd=tmp_path,
            input_text="x" * (2 * 1024 * 1024),
            environment={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
            timeout_seconds=1,
        )
    assert timeout.value.code == "FIXTURE_TIMEOUT"
    assert timeout.value.quiescent is True


def test_probe_process_overflow_is_uncertain_when_absence_is_unproven(
    tmp_path, monkeypatch
):
    import codegrinder.adapters.native_probe as native_probe

    pid_file = str(tmp_path / "uncertain-overflow-pid")
    argv = _stream_writer_script("stdout", _MAX_STREAM_BYTES + 1, pid_file)
    monkeypatch.setattr(
        native_probe, "_prove_group_exited", lambda identity, grace=0: False,
    )
    try:
        with pytest.raises(FixtureProbeFailure) as overflow:
            run_probe_process(
                argv, cwd=tmp_path, input_text="",
                environment={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
                timeout_seconds=30,
            )
        assert overflow.value.code == "FIXTURE_QUALIFICATION_FAILED"
        assert overflow.value.quiescent is False
    finally:
        if Path(pid_file).exists():
            try:
                os.killpg(int(Path(pid_file).read_text()), 9)
            except (ProcessLookupError, ValueError):
                pass


def test_probe_process_feeds_bounded_stdin_and_closes_it(tmp_path):
    script = (
        "import sys; data = sys.stdin.buffer.read(); "
        "sys.stdout.buffer.write(data); sys.stdout.buffer.flush()"
    )
    prompt = "controlled prompt\n" * 4096
    output = run_probe_process(
        [sys.executable, "-c", script], cwd=tmp_path, input_text=prompt,
        environment={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
        timeout_seconds=20,
    )
    assert output == prompt


@pytest.mark.parametrize(("argv", "prompt"), [
    ([sys.executable, "-c", "import sys; sys.exit(23)"], "probe"),
    ([sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'\\xff')"], "probe"),
    (["/no-such-codegrinder-probe-executable"], "probe"),
    ([sys.executable, "-c", "pass"], "\ud800"),
])
def test_probe_process_rejects_nonzero_malformed_and_unlaunched_children(
    tmp_path, argv, prompt,
):
    with pytest.raises(FixtureProbeFailure) as failure:
        run_probe_process(
            argv, cwd=tmp_path, input_text=prompt,
            environment={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
            timeout_seconds=5,
        )
    assert failure.value.quiescent is True


def test_probe_process_capture_failure_reaps_real_child(tmp_path, monkeypatch):
    import codegrinder.adapters.native_probe as native_probe

    pid_file = tmp_path / "probe-pid"
    script = (
        "import os, sys, time; "
        "open(sys.argv[1], 'w').write(str(os.getpid())); "
        "time.sleep(30)"
    )
    original = native_probe._pump_probe_pipes

    def fail_after_child_receipt(process, input_bytes, timeout_seconds):
        deadline = time.monotonic() + 5
        while not pid_file.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert pid_file.exists()
        raise native_probe._ProbeCaptureIO()

    monkeypatch.setattr(native_probe, "_pump_probe_pipes", fail_after_child_receipt)
    try:
        with pytest.raises(FixtureProbeFailure) as failure:
            run_probe_process(
                [sys.executable, "-c", script, str(pid_file)], cwd=tmp_path,
                input_text="probe", environment=dict(os.environ), timeout_seconds=5,
            )
        assert failure.value.quiescent is True
        with pytest.raises(ProcessLookupError):
            os.killpg(int(pid_file.read_text()), 0)
    finally:
        monkeypatch.setattr(native_probe, "_pump_probe_pipes", original)
        if pid_file.exists():
            try:
                os.killpg(int(pid_file.read_text()), signal.SIGKILL)
            except ProcessLookupError:
                pass


def test_unknown_probe_process_retains_uncertain_without_cleanup_or_retry(tmp_path):
    with HealthServer() as health:
        ambient = _ambient(health.endpoint)
        provider = FakeExternalProvider()
        gitrepo = make_repo(tmp_path)
        runtime = _runtime(tmp_path, gitrepo, provider, ambient)
        coder = RecordingCoder()

        def unknown_probe(_task):
            raise FixtureProbeFailure("FIXTURE_WORKLOAD_UNKNOWN", quiescent=False)

        coder.qualify_fixture = unknown_probe
        orchestrator = _orchestrator(tmp_path, gitrepo, _spec(), runtime, coder, fixtures=True)
        orchestrator._begin_attempt("P1", "CODE")
        orchestrator._capture_baseline("P1", gitrepo.root)
        with engine.single_runner(tmp_path / "state"):
            with pytest.raises(FixturePreparationError, match="FIXTURE_WORKLOAD_UNKNOWN"):
                orchestrator._coding(gitrepo.root, "P1", "code", "implement")
        entry = orchestrator.entry("P1")
        assert entry["step_attempt_counts"]["code"] == 0
        assert entry["step_attempt_admissions"] == []
        assert coder.tasks == []
        execution = entry["execution"]
        assert "fixture_pre_admission_failure" not in execution
        assert ("destroy", "rustfs") not in provider.calls
        operation = FixtureStore(tmp_path / "state").read_operation(execution["id"])
        assert operation["phase"] == FixturePhase.UNCERTAIN.value
        assert operation["error"]["code"] == "FIXTURE_WORKLOAD_UNKNOWN"
        assert not cleaned_pre_admission_retry(
            operation=operation, attempt=execution, admissions=[],
            worktree_unchanged=True,
        )


def test_fixture_probe_command_rejects_redirect_before_following():
    import http.server
    import threading

    requests: list[str] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_args):
            return None

        def do_GET(self):  # noqa: N802 - stdlib hook
            requests.append(self.path)
            if self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", "/health")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        endpoint = f"http://127.0.0.1:{server.server_address[1]}"
        environment = {
            **os.environ,
            FIXTURE_PROBE_MARKER_ENV: "redirect-marker",
            FIXTURE_PROBE_URL_ENV: endpoint + "/redirect",
        }
        redirected = subprocess.run(
            ["bash", "-lc", FIXTURE_PROBE_COMMAND], env=environment,
            capture_output=True, text=True, timeout=10, check=False,
        )
        assert redirected.returncode != 0
        assert "RESULT:redirect-marker:200" not in redirected.stdout
        assert requests == ["/redirect"]
        environment[FIXTURE_PROBE_URL_ENV] = endpoint + "/health"
        exact = subprocess.run(
            ["bash", "-lc", FIXTURE_PROBE_COMMAND], env=environment,
            capture_output=True, text=True, timeout=10, check=False,
        )
        assert exact.returncode == 0, exact.stderr
        assert exact.stdout.strip() == "RESULT:redirect-marker:200"
        assert requests == ["/redirect", "/health"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_adapter_environment_is_passed_and_not_in_argv(tmp_path):
    environment = {"PATH": os.environ["PATH"], "FIXTURE_SENTINEL": "secret-value"}
    task = CodingTask(
        tmp_path, "P1", "code", "prompt", tmp_path / "artifacts",
        tmp_path / "state", 0, 5, environment=environment,
    )
    adapter = PiAdapter(provider="test-provider", model="test-model",
                        executable="/bin/false")
    with pytest.raises(Exception):
        adapter.execute(task)
    # The production argv builder never embeds environment values.
    assert all("secret-value" not in argument for argument in adapter._coding_argv(tmp_path))
    codex = CodexCodingAdapter(executable="/bin/false")
    assert all("secret-value" not in argument for argument in codex._argv())
    assert probe_environment({"BASE": "1"}, "m", "http://u")[
        "CODEGRINDER_FIXTURE_PROBE_MARKER"
    ] == "m"


def test_engine_pre_admission_failure_allows_one_locked_retry(tmp_path):
    from codegrinder.recovery_runner import RecoveryCoordinator

    with HealthServer() as health:
        ambient = _ambient(health.endpoint)
        provider = FakeExternalProvider()
        gitrepo = make_repo(tmp_path)
        runtime = _runtime(tmp_path, gitrepo, provider, ambient)
        coder = RecordingCoder(qualify=False)
        orchestrator = _orchestrator(tmp_path, gitrepo, _spec(), runtime, coder, fixtures=True)
        worktree = orchestrator.wt("P1")
        worktree.parent.mkdir(parents=True, exist_ok=True)
        worktree.symlink_to(gitrepo.root, target_is_directory=True)
        orchestrator.transition("P1", "CODE", "test")
        orchestrator._begin_attempt("P1", "CODE")
        orchestrator._capture_baseline("P1", worktree)
        with engine.single_runner(tmp_path / "state"):
            with pytest.raises(Exception, match="FIXTURE_QUALIFICATION_FAILED"):
                orchestrator._coding(worktree, "P1", "code", "implement")
            orchestrator._record_step_result(
                "P1", stage="CODE", execution_status="FAILED",
                failure_category="CONFIGURATION", error_code="FIXTURE_QUALIFICATION_FAILED",
            )
            orchestrator._finish_attempt("P1", "FAILED", "FIXTURE_QUALIFICATION_FAILED")
            first = orchestrator.entry("P1")["execution"]["id"]
            assert orchestrator.entry("P1")["step_attempt_counts"]["code"] == 0
            RecoveryCoordinator(orchestrator).reconcile()
            assert orchestrator._failed_attempt_retries["P1"] == first
            orchestrator._begin_attempt("P1", "CODE")
            second = orchestrator.entry("P1")["execution"]["id"]
            assert second != first
            assert orchestrator.entry("P1")["step_attempt_counts"]["code"] == 0
            assert any(item.get("attempt_id") == first for item in
                       orchestrator.entry("P1").get("step_results", []))


def test_export_validation_rejects_malformed_selection_and_connections(tmp_path):
    spec = _spec()
    with pytest.raises(FixtureCodingError, match="ordered list"):
        plan_fixture_exports("rustfs", {"rustfs": spec}, {})
    with pytest.raises(FixtureCodingError, match="specs must be a mapping"):
        plan_fixture_exports(["rustfs"], [], {})
    with pytest.raises(FixtureCodingError, match="identity is invalid"):
        plan_fixture_exports(["", "rustfs"], {"rustfs": spec}, {})
    with pytest.raises(FixtureCodingError, match="definition is missing"):
        plan_fixture_exports(["missing"], {"rustfs": spec}, {})
    with pytest.raises(FixtureCodingError, match="connection count"):
        validate_fixture_connections(["rustfs"], {"rustfs": spec}, [], {})
    with pytest.raises(FixtureCodingError, match="connection is invalid"):
        validate_fixture_connections(["rustfs"], {"rustfs": spec}, [object()], {})
    with pytest.raises(FixtureCodingError, match="exports are incomplete"):
        validate_fixture_connections(
            ["rustfs"], {"rustfs": spec},
            [FixtureConnection({"FIXTURE_ENDPOINT": "http://ok"})], {},
        )
    with pytest.raises(FixtureCodingError, match="export is invalid"):
        validate_fixture_connections(
            ["rustfs"], {"rustfs": spec},
            [FixtureConnection(dict(spec.exports, FIXTURE_REGION=""))], {},
        )


def test_health_urls_reject_invalid_shapes():
    spec = _spec()
    connection = FixtureConnection({
        "FIXTURE_ENDPOINT": "http://127.0.0.1:1", "FIXTURE_REGION": "r",
        "FIXTURE_BUCKET": "b", "FIXTURE_ACCESS_KEY": "a", "FIXTURE_SECRET_KEY": "s",
    })
    with pytest.raises(FixtureCodingError, match="connection count"):
        fixture_health_urls([], {}, [connection])
    with pytest.raises(FixtureCodingError, match="definition is missing"):
        fixture_health_urls(["missing"], {}, [connection])
    http_spec = parse_fixture_specs({"http": {
        "provider": "external", "settings": {"environment": ["URL"]},
        "readiness": {"type": "http", "endpoint": "${env.URL}"},
    }})["http"]
    with pytest.raises(FixtureCodingError, match="no health endpoint"):
        fixture_health_urls(["http"], {"http": http_spec},
                            [FixtureConnection({"URL": "http://x"})])
    bad_reference = parse_fixture_specs({"bad": {
        "provider": "external",
        "settings": {"environment": ["URL", "REGION", "AK", "SK"]},
        "readiness": {
            "type": "s3", "endpoint": "${env.URL}", "region": "${env.REGION}",
            "access_key": "${env.AK}", "secret_key": "${env.SK}",
        },
        "exports": {
            "OTHER_URL": "literal", "REGION": "${env.REGION}",
            "AK": "${env.AK}", "SK": "${env.SK}",
        },
    }})["bad"]
    with pytest.raises(FixtureCodingError, match="endpoint is not exported"):
        fixture_health_urls(["bad"], {"bad": bad_reference}, [connection])
    for endpoint in ("ftp://127.0.0.1:1", "http://127.0.0.1:1\n"):
        bad = FixtureConnection(dict(connection.environment, FIXTURE_ENDPOINT=endpoint))
        with pytest.raises(FixtureCodingError, match="endpoint is invalid"):
            fixture_health_urls(["rustfs"], {"rustfs": spec}, [bad])
    bad_spec = _spec()
    object.__setattr__(bad_spec, "readiness", {**bad_spec.readiness, "health_path": "//bad"})
    with pytest.raises(FixtureCodingError, match="health path is invalid"):
        fixture_health_urls(["rustfs"], {"rustfs": bad_spec}, [connection])


def test_trusted_base_rejects_malformed_evidence(tmp_path, monkeypatch):
    import codegrinder.fixture_coding as module
    from codegrinder.fixture_source import FixtureSourceError

    root = tmp_path / "repo"
    root.mkdir()
    common = root / ".git"
    common.mkdir()
    local = "a" * 40
    with pytest.raises(FixtureCodingError, match="base branch"):
        select_trusted_base(root, "", run_git=_git_outputs(root, common, local, []))
    with pytest.raises(FixtureCodingError, match="unavailable"):
        select_trusted_base(tmp_path / "missing", "main")
    with pytest.raises(FixtureCodingError, match="top level"):
        select_trusted_base(
            root, "main",
            run_git=_git_outputs(tmp_path / "other", common, local,
                                 [local + "\trefs/heads/main"]),
        )

    def malformed(_root, _args):
        raise UnicodeError("bad")

    with pytest.raises(FixtureCodingError, match="unavailable"):
        select_trusted_base(root, "main", run_git=malformed)

    def source_error(_root, _args):
        raise FixtureSourceError("FIXTURE_SOURCE_INVALID", "rejected")

    with pytest.raises(FixtureCodingError, match="rejected"):
        select_trusted_base(root, "main", run_git=source_error)
    with pytest.raises(FixtureCodingError, match="malformed"):
        select_trusted_base(
            root, "main",
            run_git=_git_outputs(root, common, local, [local + "\trefs/heads/other"]),
        )
    monkeypatch.setattr(module, "validate_selection", lambda _s: (_ for _ in ()).throw(
        FixtureSourceError("FIXTURE_SOURCE_INVALID", "selection rejected")
    ))
    with pytest.raises(FixtureCodingError, match="selection rejected"):
        select_trusted_base(
            root, "main",
            run_git=_git_outputs(root, common, local, [local + "\trefs/heads/main"]),
        )


def test_runtime_and_redaction_helpers_reject_invalid_inputs(tmp_path):
    from codegrinder.fixture_coding import (
        preparation_failure_evidence,
        redacted_operation_record,
    )
    from codegrinder.fixture_source import TrustedSourceSelection

    with pytest.raises(FixtureCodingError, match="FixtureManager"):
        FixtureRuntime(manager=object(), attestor=object(), allocator=object())
    provider = FakeExternalProvider()
    gitrepo = make_repo(tmp_path)
    runtime = _runtime(tmp_path, gitrepo, provider, _ambient("http://x"))
    with pytest.raises(FixtureCodingError, match="topology attestor"):
        FixtureRuntime(manager=runtime.manager, attestor=object(), allocator=runtime.allocator)
    with pytest.raises(FixtureCodingError, match="binding allocator"):
        FixtureRuntime(manager=runtime.manager, attestor=runtime.attestor, allocator=object())
    with pytest.raises(FixtureCodingError, match="source selector"):
        FixtureRuntime(manager=runtime.manager, attestor=runtime.attestor,
                       allocator=runtime.allocator, source_selector=None)
    with pytest.raises(FixtureCodingError, match="ambient snapshot"):
        FixtureRuntime(manager=runtime.manager, attestor=runtime.attestor,
                       allocator=runtime.allocator, ambient=None)
    with pytest.raises(FixtureCodingError, match="marker factory"):
        FixtureRuntime(manager=runtime.manager, attestor=runtime.attestor,
                       allocator=runtime.allocator, marker_factory=None)
    assert redacted_operation_record(object()) is None

    class Broken:
        def redacted(self):
            raise RuntimeError("private")

    assert redacted_operation_record(Broken()) is None
    assert redacted_operation_record(type("S", (), {"redacted": lambda self: []})()) is None
    assert preparation_failure_evidence(RuntimeError("not fixture")) is None
    selection = TrustedSourceSelection(gitrepo.root, gitrepo.root / ".git",
                                       gitrepo.selection().commit)
    assert selection.commit in repr(selection)


def test_cleaned_retry_rejects_every_unproven_field():
    base_attempt = {
        "id": "P1-1", "pr_id": "P1", "stage": "CODE", "status": "FAILED",
        "launch_state": "NOT_STARTED", "process": None, "result": None,
        "fixture_pre_admission_failure": {"cleanup_phase": "CLEANED"},
    }
    base_operation = {
        "operation_id": "P1-1", "pr_id": "P1", "stage": "CODE", "phase": "CLEANED",
        "workload": {"launched": False, "process": None},
    }
    assert cleaned_pre_admission_retry(
        operation=base_operation, attempt=base_attempt, admissions=[],
        worktree_unchanged=True,
    )
    for attempt, operation in (
        ({"id": "P1-1"}, base_operation),
        ({**base_attempt, "fixture_pre_admission_failure": {"cleanup_phase": "UNCERTAIN"}},
         base_operation),
        ({**base_attempt, "status": "RUNNING"}, base_operation),
        ({**base_attempt, "stage": "PLAN"}, base_operation),
        ({**base_attempt, "launch_state": "LAUNCHED"}, base_operation),
        ({**base_attempt, "result": {}}, base_operation),
        ({**base_attempt, "id": None}, base_operation),
        (base_attempt, object()),
        (base_attempt, {**base_operation, "operation_id": "other"}),
        (base_attempt, {**base_operation, "phase": "UNCERTAIN"}),
        (base_attempt, {**base_operation, "workload": {"launched": True, "process": {}}}),
        (base_attempt, {**base_operation, "pr_id": "other"}),
        (base_attempt, {**base_operation, "stage": "CODE_FIXUP"}),
    ):
        assert not cleaned_pre_admission_retry(
            operation=operation, attempt=attempt, admissions=[], worktree_unchanged=True,
        )


def test_engine_rejects_unsafe_exports_before_provider_effects(tmp_path):
    unsafe = parse_fixture_specs({"rustfs": {
        "provider": "external",
        "settings": {"environment": ["PATH"]},
        "readiness": {"type": "http", "endpoint": "${env.PATH}"},
        "exports": {"PATH": "${env.PATH}"},
    }})["rustfs"]
    provider = FakeExternalProvider()
    gitrepo = make_repo(tmp_path)
    runtime = _runtime(tmp_path, gitrepo, provider, {"PATH": "/usr/bin"})
    coder = RecordingCoder()
    orchestrator = _orchestrator(tmp_path, gitrepo, unsafe, runtime, coder, fixtures=True)
    orchestrator.transition("P1", "CODE", "test")
    orchestrator._begin_attempt("P1", "CODE")
    with engine.single_runner(tmp_path / "state"):
        with pytest.raises(FixtureCodingError, match="reserved"):
            orchestrator._coding(gitrepo.root, "P1", "code", "implement")
    assert provider.calls == []
    assert coder.tasks == []
    assert orchestrator.entry("P1")["step_attempt_counts"]["code"] == 0
    assert orchestrator.entry("P1")["step_attempt_admissions"] == []


def test_engine_rejects_untrusted_base_before_provider_effects(tmp_path):
    provider = FakeExternalProvider()
    gitrepo = make_repo(tmp_path)
    runtime = _runtime(tmp_path, gitrepo, provider, _ambient("http://127.0.0.1:1"))
    runtime = FixtureRuntime(
        manager=runtime.manager, attestor=runtime.attestor, allocator=runtime.allocator,
        source_selector=lambda _repo, _base: (_ for _ in ()).throw(
            FixtureCodingError("FIXTURE_SOURCE_INVALID: base is not confirmed")
        ),
        ambient=runtime.ambient, marker_factory=runtime.marker_factory,
    )
    coder = RecordingCoder()
    orchestrator = _orchestrator(tmp_path, gitrepo, _spec(), runtime, coder, fixtures=True)
    orchestrator.transition("P1", "CODE", "test")
    orchestrator._begin_attempt("P1", "CODE")
    with engine.single_runner(tmp_path / "state"):
        with pytest.raises(FixtureCodingError, match="not confirmed"):
            orchestrator._coding(gitrepo.root, "P1", "code", "implement")
    assert provider.calls == []
    assert coder.tasks == []
    assert orchestrator.entry("P1")["step_attempt_counts"]["code"] == 0
