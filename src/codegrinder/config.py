"""Strict, optional TOML configuration for phase-specific agent adapters.

Configuration is loaded from ./grind.toml by default, or from an explicit
--conf path. An absent default file uses the documented default adapters.
"""
from __future__ import annotations

import hashlib
import re
from copy import deepcopy
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from .attempt_routing import (
    AttemptRoutingError, make_adapter, parse_step,
)
from .interfaces import PlanningStep, CodingStep, ReviewStep, BlockerStep
from .fixture_spec import FixtureSpec, FixtureSpecError, parse_fixture_specs
from .merge_policy import MERGE_MODES
from .config_identity import definition_sha256, legacy_prefix_hashes
from .convergence import DEFAULT_THRESHOLD, valid_threshold
from .run_logging import LoggingSettings
from .authentication import AuthenticationSettings
from .coding_settings import PreflightSettings, BackoffSettings, CodingSettings, DEFAULT_CODING_TIMEOUT_SECONDS
from .prompt_templates import DEFAULT_PROMPT_DIRECTORY, PROMPT_LOOKUP_MODES

DEFAULT_MAX_ATTEMPTS = {"plan": 3, "code": 3, "review": 3}
MAX_ATTEMPTS_BOUND = 100

DEFAULTS = {
    "plan": {"adapter": "codex", "model": "gpt-6-sol", "reasoning_effort": "high"},
    "code": {"adapter": "pi", "provider": "deepseek", "model": "deepseek-flash", "reasoning_effort": "high"},
    "review": {"adapter": "codex", "model": "gpt-6-sol", "reasoning_effort": "high"},
}


class ConfigurationError(ValueError):
    """Invalid configuration, refused without silent fallback."""


@dataclass(frozen=True)
class GrindConfig:
    source: Path | None
    sha256: str | None
    plan: dict[str, str]
    code: dict[str, str]
    review: dict[str, str]
    roadmap_path: Path | None
    guide_path: Path | None
    logging: LoggingSettings
    blocker: dict[str, str] = field(default_factory=lambda: dict(DEFAULTS["plan"]))
    blocker_inherited: bool = True
    attempt_limits: dict[str, int] = field(default_factory=lambda: dict(DEFAULT_MAX_ATTEMPTS))
    attempt_routes: dict[str, dict] = field(default_factory=dict)
    authentication: AuthenticationSettings = field(default_factory=AuthenticationSettings)
    prompt_directory: Path = field(default_factory=lambda: Path.cwd() / DEFAULT_PROMPT_DIRECTORY)
    prompt_lookup: str = "first"
    merge_mode: str | None = None
    definition_sha256: str | None = None
    legacy_prefix_sha256s: tuple[str, ...] = ()
    definition_data: dict | None = field(default=None, repr=False)
    fixtures: dict[str, FixtureSpec] = field(default_factory=dict)
    reassessment_after_cycles: int = DEFAULT_THRESHOLD
    coding_settings: CodingSettings = field(default_factory=CodingSettings)
    preflight_settings: PreflightSettings = field(default_factory=PreflightSettings)
    coding_host_additional_sources: tuple[str, ...] = ()

    def adapters(self) -> tuple[PlanningStep, CodingStep, ReviewStep]:
        """Construct phase adapters; the orchestration engine remains vendor-neutral."""
        if self.attempt_routes:
            identities = [
                self.attempt_routes[step]["default"] for step in ("plan", "code", "review")
            ]
        else:
            identities = [self.plan, self.code, self.review]
        return (
            make_adapter("plan", identities[0]),
            make_adapter("code", identities[1]),
            make_adapter("review", identities[2]),
        )


    def blocker_adapter(self) -> BlockerStep:
        """Construct a read-only blocker handler independently of the planner."""
        return make_adapter("blocker", self.blocker)


def _nonempty_str(value: object, path: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ConfigurationError(f"CONFIG_INVALID: {path} must be a non-empty string without surrounding whitespace")
    return value


def load_config(path: Path | None = None, *, cwd: Path | None = None) -> GrindConfig:
    """Load optional CWD grind.toml, or require an explicit --conf file."""
    working_dir = (cwd if cwd is not None else Path.cwd()).resolve()
    explicit = path is not None
    source = (path.expanduser() if path is not None else working_dir / "grind.toml").resolve()
    if not source.is_file():
        if explicit:
            raise ConfigurationError(f"CONFIG_MISSING: {source}")
        data: dict = {}
        raw: bytes | None = None
        source_path: Path | None = None
    else:
        try:
            raw = source.read_bytes()
            data = tomllib.loads(raw.decode("utf-8"))
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
            raise ConfigurationError(f"CONFIG_INVALID: cannot parse TOML {source}: {exc}") from exc
        source_path = source
    allowed_top_level = {"steps", "plan", "logging", "authentication", "prompts", "workflow", "fixtures", "coding"}
    if set(data) - allowed_top_level:
        raise ConfigurationError(f"CONFIG_INVALID: unknown top-level keys: {sorted(set(data) - allowed_top_level)}")
    coding = data.get("coding", {})
    if not isinstance(coding, dict) or set(coding) - {"host_checks"}:
        raise ConfigurationError("CONFIG_INVALID: coding accepts only host_checks")
    host = coding.get("host_checks", {})
    if not isinstance(host, dict) or set(host) - {"additional_sources"}:
        raise ConfigurationError("CONFIG_INVALID: coding.host_checks accepts only additional_sources")
    extra = host.get("additional_sources", [])
    if (not isinstance(extra, list) or len(extra) > 64
            or any(not isinstance(path, str) or not re.fullmatch(r"[A-Za-z0-9_.+/-]{1,512}", path)
                   or any(part in ("", ".", "..", ".git") for part in path.split("/"))
                   for path in extra)
            or len(set(extra)) != len(extra)):
        raise ConfigurationError("CONFIG_INVALID: coding.host_checks.additional_sources requires "
                                 "up to 64 unique literal repository-relative paths")
    try:
        fixtures = parse_fixture_specs(data.get("fixtures", {}))
    except FixtureSpecError as exc:
        raise ConfigurationError(str(exc)) from exc
    workflow = data.get("workflow", {})
    if not isinstance(workflow, dict) or set(workflow) - {"merge_mode", "convergence", "preflight"}:
        raise ConfigurationError("CONFIG_INVALID: workflow must contain only merge_mode, convergence and preflight")
    preflight = workflow.get("preflight", {})
    if not isinstance(preflight, dict) or set(preflight) - {"timeout_seconds", "backoff"}:
        raise ConfigurationError("CONFIG_INVALID: workflow.preflight must contain only timeout_seconds and backoff")
    preflight_backoff = preflight.get("backoff")
    if preflight_backoff is not None and not isinstance(preflight_backoff, dict):
        raise ConfigurationError("CONFIG_INVALID: workflow.preflight.backoff must be a TOML table")
    try:
        preflight_settings = PreflightSettings(
            timeout_seconds=preflight.get("timeout_seconds", 90),
            backoff=None if preflight_backoff is None else BackoffSettings(**preflight_backoff),
        )
    except (TypeError, ValueError) as exc:
        raise ConfigurationError(f"CONFIG_INVALID: workflow.preflight: {exc}") from exc
    convergence = workflow.get("convergence", {})
    if not isinstance(convergence, dict) or set(convergence) - {"reassessment_after_cycles"}:
        raise ConfigurationError("CONFIG_INVALID: workflow.convergence must contain only reassessment_after_cycles")
    reassessment_after_cycles = convergence.get("reassessment_after_cycles", DEFAULT_THRESHOLD)
    if not valid_threshold(reassessment_after_cycles):
        raise ConfigurationError("CONFIG_INVALID: workflow.convergence.reassessment_after_cycles must be an integer 0..100")
    merge_mode = workflow.get("merge_mode")
    if "merge_mode" in workflow and merge_mode not in MERGE_MODES:
        raise ConfigurationError("CONFIG_INVALID: workflow.merge_mode must be 'manual' or 'auto'")
    plan_files = data.get("plan", {})
    if not isinstance(plan_files, dict):
        raise ConfigurationError("CONFIG_INVALID: plan must be a TOML table")
    if set(plan_files) - {"roadmap", "guide"}:
        raise ConfigurationError(f"CONFIG_INVALID: unknown plan settings: {sorted(set(plan_files) - {'roadmap', 'guide'})}")

    def plan_path(name: str) -> Path | None:
        entry = plan_files.get(name)
        if entry is None:
            return None
        if not isinstance(entry, dict) or set(entry) != {"path"}:
            raise ConfigurationError(f"CONFIG_INVALID: plan.{name} must contain only a path string")
        value = _nonempty_str(entry["path"], f"plan.{name}.path")
        candidate = Path(value).expanduser()
        if not candidate.is_absolute():
            candidate = working_dir / candidate
        return candidate.resolve()

    roadmap_path = plan_path("roadmap")
    guide_path = plan_path("guide")
    prompt_data = data.get("prompts", {})
    if not isinstance(prompt_data, dict) or set(prompt_data) - {"directory", "lookup"}:
        raise ConfigurationError("CONFIG_INVALID: prompts must be a TOML table containing only directory and lookup")
    prompt_lookup = prompt_data.get("lookup", "first")
    if not isinstance(prompt_lookup, str) or prompt_lookup not in PROMPT_LOOKUP_MODES:
        raise ConfigurationError("CONFIG_INVALID: prompts.lookup must be 'first' or 'cumulative'")
    prompt_directory = working_dir / DEFAULT_PROMPT_DIRECTORY
    if "directory" in prompt_data:
        value = _nonempty_str(prompt_data["directory"], "prompts.directory")
        prompt_directory = Path(value).expanduser()
        if not prompt_directory.is_absolute():
            prompt_directory = working_dir / prompt_directory
        # Do not resolve the final symlink; the template loader rejects it.

    log_data = data.get("logging", {})
    if not isinstance(log_data, dict):
        raise ConfigurationError("CONFIG_INVALID: logging must be a TOML table")
    log_keys = {"directory", "level", "max_bytes", "backup_count", "stdout", "files"}
    if set(log_data) - log_keys:
        raise ConfigurationError(
            f"CONFIG_INVALID: unknown logging keys: {sorted(set(log_data) - log_keys)}"
        )
    log_path: Path | None = None
    if "directory" in log_data:
        value = _nonempty_str(log_data["directory"], "logging.directory")
        log_path = Path(value).expanduser()
        if not log_path.is_absolute():
            log_path = working_dir / log_path
        log_path = log_path.resolve()
    log_level = log_data.get("level", "INFO")
    if not isinstance(log_level, str):
        raise ConfigurationError("CONFIG_INVALID: logging.level must be a string")
    try:
        logging_settings = LoggingSettings(
            directory=log_path,
            level=log_level,
            max_bytes=log_data.get("max_bytes", 10 * 1024 * 1024),
            backup_count=log_data.get("backup_count", 5),
            stdout=log_data.get("stdout", True),
            files=log_data.get("files", True),
        )
    except ValueError as exc:
        raise ConfigurationError(f"CONFIG_INVALID: {exc}") from exc
    auth_data = data.get("authentication", {})
    if not isinstance(auth_data, dict) or set(auth_data) - {
        "check_interval_seconds", "check_timeout_seconds", "check_before_each_step",
    }:
        raise ConfigurationError("CONFIG_INVALID: invalid authentication table or unknown keys")
    try:
        authentication = AuthenticationSettings(**auth_data)
    except ValueError as exc:
        raise ConfigurationError(f"CONFIG_INVALID: {exc}") from exc
    steps = data.get("steps", {})
    if not isinstance(steps, dict):
        raise ConfigurationError("CONFIG_INVALID: steps must be a TOML table")
    known_steps = set(DEFAULTS) | {"blocker"}
    if set(steps) - known_steps:
        raise ConfigurationError(f"CONFIG_INVALID: unknown phases: {sorted(set(steps) - known_steps)}")
    coding_settings = CodingSettings()
    resolved: dict[str, dict[str, str]] = {}
    attempt_limits: dict[str, int] = {}
    attempt_routes: dict[str, dict] = {}
    for phase in DEFAULTS:
        supplied = steps.get(phase, {})
        if not isinstance(supplied, dict):
            raise ConfigurationError(f"CONFIG_INVALID: steps.{phase} must be a TOML table")
        if phase == "code":
            supplied = dict(supplied)
            backoff = supplied.pop("backoff", {})
            timeout = supplied.pop("timeout_seconds", DEFAULT_CODING_TIMEOUT_SECONDS)
            if not isinstance(backoff, dict):
                raise ConfigurationError("CONFIG_INVALID: steps.code.backoff must be a TOML table")
            try:
                backoff_settings = BackoffSettings(**backoff)
            except (TypeError, ValueError) as exc:
                raise ConfigurationError(f"CONFIG_INVALID: steps.code.backoff: {exc}") from exc
            try:
                coding_settings = CodingSettings(backoff_settings, timeout_seconds=timeout)
            except ValueError as exc:
                raise ConfigurationError(f"CONFIG_INVALID: {exc}") from exc
        if "thinking" in supplied:
            raise ConfigurationError(
                "CONFIG_DEPRECATED_THINKING: steps.code.thinking is no longer supported; "
                "use steps.code.reasoning_effort instead. Stop the runner, edit the TOML, "
                "and continue normally; historical attempts retain their settings."
            )
        limit = supplied.get("max_attempts", DEFAULT_MAX_ATTEMPTS[phase])
        if type(limit) is not int or not 1 <= limit <= MAX_ATTEMPTS_BOUND:
            raise ConfigurationError(
                f"CONFIG_INVALID: steps.{phase}.max_attempts={limit!r}; "
                f"supported values: integers from 1 through {MAX_ATTEMPTS_BOUND} "
                f"(one-based Step Attempts)"
            )
        try:
            identity, rules = parse_step(phase, supplied, limit)
        except AttemptRoutingError as exc:
            raise ConfigurationError(str(exc)) from exc
        attempt_limits[phase] = limit
        resolved[phase] = identity
        attempt_routes[phase] = {"default": identity, "overrides": rules}
    # An omitted blocker table inherits the *effective* planner, including
    # its independent one-based routing schedule and limit. Explicit tables
    # inherit scalar planner defaults but define their own override schedule.
    inherited = "blocker" not in steps
    if inherited:
        resolved["blocker"] = dict(resolved["plan"])
        attempt_limits["blocker"] = attempt_limits["plan"]
        attempt_routes["blocker"] = deepcopy(attempt_routes["plan"])
    else:
        supplied = steps["blocker"]
        if not isinstance(supplied, dict):
            raise ConfigurationError("CONFIG_INVALID: steps.blocker must be a TOML table")
        limit = supplied.get("max_attempts", attempt_limits["plan"])
        if type(limit) is not int or not 1 <= limit <= MAX_ATTEMPTS_BOUND:
            raise ConfigurationError("CONFIG_INVALID: steps.blocker.max_attempts must be an integer 1..100")
        try:
            identity, rules = parse_step("blocker", {**resolved["plan"], **supplied}, limit)
        except AttemptRoutingError as exc:
            raise ConfigurationError(str(exc)) from exc
        resolved["blocker"] = identity
        attempt_limits["blocker"] = limit
        attempt_routes["blocker"] = {"default": identity, "overrides": rules}
    definition = definition_sha256(data)
    return GrindConfig(
        source=source_path, coding_host_additional_sources=tuple(extra),
        sha256=hashlib.sha256(raw).hexdigest() if raw is not None else None,
        plan=resolved["plan"], code=resolved["code"], review=resolved["review"],
        blocker=resolved["blocker"], blocker_inherited=inherited,
        roadmap_path=roadmap_path, guide_path=guide_path,
        logging=logging_settings, attempt_limits=attempt_limits,
        attempt_routes=attempt_routes, authentication=authentication,
        prompt_directory=prompt_directory, prompt_lookup=prompt_lookup,
        merge_mode=merge_mode, definition_sha256=definition,
        legacy_prefix_sha256s=legacy_prefix_hashes(raw, definition), definition_data=data,
        fixtures=fixtures, reassessment_after_cycles=reassessment_after_cycles,
        coding_settings=coding_settings, preflight_settings=preflight_settings,
    )
