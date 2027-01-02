"""Tool-agnostic contracts for the agent-driven workflow phases.

The controller must depend on these protocols, never on a particular agent CLI.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Mapping, Protocol, runtime_checkable

if TYPE_CHECKING:
    from .coding_host_checks import Policy

from .run_logging import LoggingSettings
from .prompt_artifacts import PromptInput
from .fixture_spec import FixtureSpec
from .convergence import DEFAULT_THRESHOLD
from .coding_settings import PreflightSettings, CodingSettings


@dataclass(frozen=True)
class WorkflowContext:
    """Immutable orchestration inputs. Paths must be resolved by the CLI."""

    repo: Path
    roadmap: Path
    state_dir: Path
    guide: Path | None = None
    configuration_sha256: str | None = None
    logging: LoggingSettings | None = None
    attempt_limits: dict[str, int] | None = None
    attempt_routes: dict[str, dict] | None = None
    prompt_directory: Path | None = None
    prompt_lookup: str = "first"
    configuration_definition_sha256: str | None = None
    configuration_legacy_prefix_sha256s: tuple[str, ...] = ()
    configuration_merge_mode: str | None = None
    cli_merge_mode: str | None = None
    recovery_cli_options: tuple[str, ...] = ()  # presentation only; never part of execution identity
    configuration_definition_data: dict | None = None  # validated TOML; not persisted
    roadmap_resume_pr: str | None = None  # explicit planning resume selection, not execution identity
    fixture_specs: dict[str, FixtureSpec] | None = None
    # Normalized invocation --fixtures selection, applied to each newly admitted PR Cycle.
    fixture_selection: tuple[str, ...] = ()
    reassessment_after_cycles: int = DEFAULT_THRESHOLD
    roadmap_decomposition: bytes | None = None  # explicit, immutable operator approval input
    coding_settings: CodingSettings = field(default_factory=CodingSettings)
    preflight_settings: PreflightSettings = field(default_factory=PreflightSettings)
    coding_host_checks: Policy | None = None
    # CLI supplies () for a full run or one PR for an explicit selection.
    # Embedded callers can still supply their own fixed policy.
    coding_host_scope: tuple[str, ...] | None = None
    skip_coding_host_checks: bool = False
    coding_host_additional_sources: tuple[str, ...] = ()


@runtime_checkable
class Orchestrator(Protocol):
    """Public contract for an executable, resumable roadmap workflow."""

    def run(self, *, pr_id: str | None = None, force: bool = False) -> int: ...
    def resume(self, *, pr_id: str, prompt: bytes | None = None,
               disposition: tuple[str, ...] | None = None, quarantine_profraw: bool = False) -> int: ...
    def resume_ci(self, *, pr_id: str) -> int: ...
    def resume_base(self, *, pr_id: str, prompt: bytes | None = None) -> int: ...


class AgentExecutionError(RuntimeError):
    """Shared failure type for pluggable step implementations."""

    provider_failure: str | None = None


class CodingPreSpawnFailure(AgentExecutionError):
    """Typed proof that a coding adapter failed before creating its child.

    Only an adapter may raise this marker after directly observing that no
    subprocess object exists. Cleanup must never infer this phase from message
    text or another exception attribute.
    """


class ProviderDiagnosticError(AgentExecutionError):
    """A failed advisory invocation, with a non-sensitive diagnostic code."""


@dataclass(frozen=True)
class ProviderDiagnosticTask:
    """One advisory request with no workflow worktree or original coding payload."""

    directory: Path
    prompt: str
    schema: dict
    timeout_seconds: int
    max_response_bytes: int


@runtime_checkable
class ProviderDiagnosticAssessment(Protocol):
    """Optional capability of the historically selected coding adapter.

    Implementations use their own CLI/provider and exact model settings,
    without coding tools, session reuse or fallback where supported.
    """

    def assess_provider_notice(self, task: ProviderDiagnosticTask) -> object: ...
    def identity(self) -> dict[str, str]: ...


@dataclass(frozen=True)
class PreflightTask:
    """Preflight context; never includes credentials or a mutable worktree."""

    repo: Path
    phase: str
    timeout_seconds: int


@dataclass(frozen=True)
class PreflightResult:
    """Standard adapter-level status without sensitive process output."""

    ok: bool
    code: str

    @classmethod
    def passed(cls) -> PreflightResult:
        return cls(ok=True, code="READY")

    @classmethod
    def failed(cls, code: str) -> PreflightResult:
        return cls(ok=False, code=code)


@runtime_checkable
class PreflightCheck(Protocol):
    """Check the configured harness/model, without changing repository state."""

    def preflight(self, task: PreflightTask) -> PreflightResult: ...


@dataclass(frozen=True)
class StructuredTask:
    worktree: Path
    pr_id: str
    phase: str
    prompt: str
    schema: Path
    artifacts: Path
    timeout_seconds: int
    attempt_id: str = ""
    on_process_started: ProcessCallback | None = None
    on_health_check: Callable[[], None] | None = None
    health_interval_seconds: int = 300
    prompt_input: PromptInput | None = None


@dataclass(frozen=True)
class CodingProgress:
    """Sanitized, model-agnostic activity event emitted during coding."""

    pr_id: str
    phase: str
    sequence: int
    elapsed_seconds: float
    event_type: str
    tool_name: str | None = None


@dataclass(frozen=True)
class CodingResult:
    """Terminal evidence for one coding invocation; the Git diff remains authoritative."""

    pr_id: str
    phase: str
    adapter: str
    model: str
    status: str
    exit_code: int
    duration_seconds: float
    event_count: int
    tool_calls: int
    failed_tools: int
    session_id: str | None
    stdout_path: str
    stderr_path: str
    progress_path: str
    attempt_id: str | None = None
    final_report_path: str = ""
    final_report_sha256: str = ""


ProcessCallback = Callable[[int], None]
ProgressCallback = Callable[[CodingProgress], None]


@dataclass(frozen=True)
class CodingTask:
    worktree: Path
    pr_id: str
    phase: str
    prompt: str
    artifacts: Path
    state_dir: Path
    fixup_number: int
    timeout_seconds: int
    on_progress: ProgressCallback | None = None
    attempt_id: str = ""
    on_process_started: ProcessCallback | None = None
    on_health_check: Callable[[], None] | None = None
    health_interval_seconds: int = 300
    prompt_input: PromptInput | None = None
    # Internal fixture seam: a complete, detached environment. When omitted the
    # adapter inherits the parent environment exactly as before.
    environment: Mapping[str, str] | None = field(default=None, repr=False)


FIXTURE_PROBE_MARKER_ENV = "CODEGRINDER_FIXTURE_PROBE_MARKER"
FIXTURE_PROBE_URL_ENV = "CODEGRINDER_FIXTURE_PROBE_URL"
FIXTURE_PROBE_COMMAND = (
    "python3 -c 'import os, urllib.request; "
    'u=os.environ["CODEGRINDER_FIXTURE_PROBE_URL"]; '
    'n=type("N",(urllib.request.HTTPRedirectHandler,),{"redirect_request":'
    'lambda s,*a:(_ for _ in ()).throw(RuntimeError("redirect refused"))}); '
    'r=urllib.request.build_opener(n).open(urllib.request.Request(u),timeout=5); '
    'assert r.geturl()==u and r.status==200; '
    'print("RESULT:"+os.environ["CODEGRINDER_FIXTURE_PROBE_MARKER"]+":"+str(r.status))\''
)


@dataclass(frozen=True)
class FixtureQualificationTask:
    """Non-secret native-boundary probe input; never carries fixture exports."""

    worktree: Path
    state_dir: Path
    url: str = field(repr=False)
    marker: str = field(repr=False)
    timeout_seconds: int = 90
    # Sanitized baseline environment. When omitted the adapter reads the
    # current process environment, exactly as the legacy probe tests expect.
    environment: Mapping[str, str] | None = field(default=None, repr=False)


@runtime_checkable
class PlanningStep(PreflightCheck, Protocol):
    """Produce a schema-constrained, read-only plan response."""
    def execute(self, task: StructuredTask) -> dict: ...
    def identity(self) -> dict[str, str]: ...


@runtime_checkable
class CodingStep(PreflightCheck, Protocol):
    """Execute a frozen plan within the supplied worktree."""
    def execute(self, task: CodingTask) -> CodingResult: ...
    def identity(self) -> dict[str, str]: ...


@runtime_checkable
class ReviewStep(PreflightCheck, Protocol):
    """Produce a schema-constrained, read-only review response."""
    def execute(self, task: StructuredTask) -> dict: ...
    def identity(self) -> dict[str, str]: ...


@runtime_checkable
class BlockerStep(PreflightCheck, Protocol):
    """Investigate a completed blocked plan without mutating the worktree."""
    def execute(self, task: StructuredTask) -> dict: ...
    def identity(self) -> dict[str, str]: ...
