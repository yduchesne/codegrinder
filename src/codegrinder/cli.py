"""Codegrinder's stable, hierarchical command-line entry point."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, NoReturn

from .engine import DefaultOrchestrator, StopWorkflow, single_runner
from . import probe_authorization
from .interfaces import Orchestrator, WorkflowContext
from .config import load_config, ConfigurationError
from .merge_policy import MERGE_MODES
from .roadmap import RoadmapFormatError
from .diagnostics import CATEGORY_DESCRIPTIONS, explain
from .initialization import initialize_project
from .authentication import AuthenticationMonitor, format_report, targets_for
from .operator_resume import prompt_bytes
from .diagnostic_state import _read_state
from .coding_diagnostics import diagnose
from .recovery_guidance import infer_resume_pr, manual, rejected_command, workflow_hint
from .run_logging import safe_error_code
from .fixture_selection import normalize_cli_selection


class _FixtureSelectionAction(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        if getattr(namespace, self.dest, None) is not None:
            parser.error("FIXTURE_SELECTION_INVALID: --fixtures may be supplied only once")
        setattr(namespace, self.dest, values)


class GuidanceParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        print(f"{self.prog}: error: {message}", file=sys.stderr)
        if self.prog.endswith(" resume") or any(flag in message for flag in ("--ci", "--prompt", "--prompt-file")):
            print("Resume selects a unique stopped PR or requires --pr to disambiguate. "
                  "Use --ci for eligible review/CI stops and a correction prompt for planning or an eligible coding/VERIFY stop. "
                  "An ordinary interruption uses grind run. Inspect grind explain for the actual command.",
                  file=sys.stderr)
        print("Use grind --help, grind run --help or grind resume --help for valid options. "
              "Use grind explain to find the recovery command for the saved workflow.", file=sys.stderr)
        self.exit(2)


def parser() -> argparse.ArgumentParser:
    root = GuidanceParser(
        prog="grind",
        description="Run a versioned Markdown PR roadmap through Codex planning/review and Pi coding.",
        epilog="Run 'grind explain' to find the recommended recovery action."
    )
    root.add_argument("--conf", type=Path, metavar="PATH",
                      help="Optional TOML configuration (default: ./grind.toml when present)")
    commands = root.add_subparsers(dest="command", metavar="COMMAND", required=True)
    setup = commands.add_parser("setup", help="Prepare optional host tools outside a workflow",
                                 description="Install missing development VM tools and check KVM access. "
                                             "Only this command can ask for a sudo password.")
    operation = setup.add_mutually_exclusive_group(required=True)
    operation.add_argument("--coding-host-checks", "--coding-host-check", action="store_true",
                           help="Authorize this checkout, prepare tools and set or repair the QEMU resource profile. No guest build.")
    operation.add_argument("--revoke-coding-host-checks", action="store_true",
                           help="Remove the checkout grant and QEMU profile, keeping tools and workflow state.")
    setup.add_argument("--yes", action="store_true", help="Authorize without prompts. Only use noninteractive sudo.")
    setup.add_argument("--no-install", action="store_true",
                       help="Validate preinstalled prerequisites. Never install, change device access or use sudo.")
    init = commands.add_parser(
        "init", help="Seed a project with default configuration, prompts and authoring guide",
        description="Create missing configuration, prompts and authoring guide without replacing existing files.",
    )
    init.add_argument("--dir", type=Path, metavar="DIR", default=Path("."),
                      help="Target directory (default: current working directory)")
    run = commands.add_parser(
        "run", help="Execute or resume the full PR roadmap",
        description="Execute or recover the ordered roadmap. For a deliberate stop, follow the recovery hint in grind explain."
    )
    run.add_argument("--conf", dest="run_conf", type=Path, metavar="PATH",
                     help="Optional TOML configuration (also accepted before run)")
    run.add_argument("--merge-mode", choices=MERGE_MODES,
                     help="Override TOML and roadmap merge policy for this invocation")
    run.add_argument("--pr", metavar="PR_ID",
                     help="Run exactly one PR identified in the roadmap (exact ID, no spaces)")
    run.add_argument("--fixtures", metavar="IDS", action=_FixtureSelectionAction,
                     help="Add comma-separated fixture IDs to each PR Cycle admitted by this invocation")
    run.add_argument("-f", "--force", action="store_true",
                     help="With --pr only: supersede safe, stopped work and start a new isolated PLAN")
    run.add_argument("-g", "--guide", type=Path, metavar="PATH",
                     help="Optional exclusive authoring guide (overrides TOML and automatic lookup; relative paths use CWD)")
    run.add_argument("-r", "--roadmap", type=Path, metavar="PATH",
                     help="Versioned roadmap (overrides [plan.roadmap] path in TOML; relative paths use CWD)")
    resume = commands.add_parser(
        "resume", help="Continue stopped planning, correct an eligible coding/VERIFY stop or re-enter hosted CI",
        description="Resume the same PR after a blocked PLAN, REPLAN, eligible terminal coding or completed unclassified/environment-classified VERIFY failure, or review/CI stop. "
                    "Accepts compatible roadmap amendments on explicit planning resume. "
                    "Use resume without a prompt for read-only BLOCKER investigation of an eligible saved VERIFY "
                    "environment failure or stopped coding probe. A correction prompt requests fresh REPLAN "
                    "for eligible coding/VERIFY failures. "
                    "Preserves the branch, worktree, attempts and all review gates.",
    )
    for command in (run, resume):
        command.add_argument(
            "--skip-coding-host-checks", action="store_true",
            help="Disable roadmap-selected offline coding probes for this invocation only. VERIFY still runs every check.",
        )
    resume.add_argument("--pr", metavar="PR_ID",
                        help="Exact stopped roadmap PR identifier (default: the unique eligible stopped PR)")
    resume.add_argument("--fixtures", metavar="IDS", action=_FixtureSelectionAction,
                        help="Add comma-separated fixture IDs to the resumed PR Cycle")
    supplemental = resume.add_mutually_exclusive_group()
    supplemental.add_argument("--prompt", metavar="CONTENT", help="Supplemental planning instructions (optional for an additive scope amendment)")
    supplemental.add_argument("--prompt-file", type=Path, metavar="PATH", help="UTF-8 file with supplemental instructions")
    supplemental.add_argument(
        "--defer-historical-cause", nargs=4, metavar=("REVISION", "FINDING_ID", "REVIEWED_HEAD", "SCOPE"),
        help="Record a conditional maintainer disposition for one incomplete review finding and continue the "
             "saved PR. Requires --pr. Retain UNKNOWN causes, verify diagnostics and run all gates.",
    )
    supplemental.add_argument("--ci", action="store_true",
                              help="Reconcile an eligible REVIEW_STOP or CI stop and wait for hosted CI again")
    resume.add_argument("--quarantine-profraw", action="store_true",
                        help="Preserve untracked default LLVM profiles named by a pre-staging PUBLISH scope stop "
                             "outside the worktree and restore only the exact verified candidate. Requires --pr.")
    resume.add_argument("--reconcile-base", action="store_true",
                        help="Integrate the current base into an eligible published PR, including a stopped "
                             "blocked REPLAN or a failed VERIFY on a staged reconciliation (optional --prompt or --prompt-file)")
    resume.add_argument("--decomposition-file", type=Path, metavar="PATH",
                        help="Approve a blocked initial PLAN roadmap decomposition using a JSON transfer manifest")
    resume.add_argument("--merge-mode", choices=MERGE_MODES, help="Override merge policy for this invocation")
    resume.add_argument("--conf", dest="resume_conf", type=Path, metavar="PATH", help="Optional TOML configuration")
    resume.add_argument("-g", "--guide", type=Path, metavar="PATH", help="Use the original authoring guide")
    resume.add_argument("-r", "--roadmap", type=Path, metavar="PATH", help="Use the original roadmap path, including any compatible amendment")
    detail = commands.add_parser(
        "explain", help="Show read-only configuration and saved workflow status",
        description="Show the recommended recovery action, configuration and saved PR progress without executing agents or contacting GitHub.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=("Available categories:\n" + "\n".join(
            f"  {name:<8} {description}" for name, description in CATEGORY_DESCRIPTIONS.items()
        ) + "\n\nWithout category options, display a concise workflow overview.\n"
             "Use --details to expand the selected information."),
    )
    detail.add_argument("--merge-mode", choices=MERGE_MODES,
                        help="Inspect the effective policy for a run with this override")
    selection = detail.add_mutually_exclusive_group()
    selection.add_argument("-c", "--category", action="append", choices=(*CATEGORY_DESCRIPTIONS, "coding-host-check"),
                           metavar="CATEGORY", help="Select a diagnostic category (repeatable)")
    selection.add_argument("-a", "--all", action="store_true",
                           help="Display the overview and all diagnostic categories")
    detail.add_argument("-d", "--details", action="store_true",
                        help="Display additional information for the selected overview/categories")
    detail.add_argument("--conf", dest="explain_conf", type=Path, metavar="PATH",
                        help="Optional TOML configuration (also accepted before explain)")
    detail.add_argument("-g", "--guide", type=Path, metavar="PATH",
                        help="Optional exclusive authoring guide for diagnostics (overrides TOML and automatic lookup)")
    detail.add_argument("-r", "--roadmap", type=Path, metavar="PATH",
                        help="Roadmap path for diagnostics (overrides TOML)")
    diagnosis = commands.add_parser(
        "diagnose", help="Inspect a historical coding failure and assess disclosed safety notices",
        description="Read saved coding failure evidence and emit JSON. For a recognized safety notice, "
                    "request one advisory explanation from the historical supported adapter. Does not execute "
                    "the rejected request, modify state, or authorize resumption.",
    )
    diagnosis.add_argument("--pr", required=True, metavar="PR_ID", help="Exact saved roadmap PR identifier")
    diagnosis.add_argument("--attempt", metavar="ATTEMPT_ID",
                           help="Exact failed coding attempt (default: latest failed coding attempt for this PR)")
    diagnosis.add_argument("--local-only", action="store_true",
                           help="Do not contact a provider; inspect local evidence only")
    diagnosis.add_argument("--adapter", metavar="ADAPTER",
                           help="Optional advisory diagnostic adapter override (default: historical adapter)")
    diagnosis.add_argument("--provider", metavar="PROVIDER",
                           help="Optional diagnostic provider; codex selects the Codex adapter")
    diagnosis.add_argument("--model", metavar="MODEL",
                           help="Optional advisory diagnostic model override")
    diagnosis.add_argument("--reasoning-effort", "--reasoning_effort", dest="reasoning_effort",
                           metavar="EFFORT", help="Optional advisory diagnostic reasoning effort override")
    diagnosis.add_argument("--conf", dest="diagnose_conf", type=Path, metavar="PATH",
                           help="Original workflow's TOML configuration")
    diagnosis.add_argument("-r", "--roadmap", type=Path, metavar="PATH",
                           help="Original roadmap path (overrides TOML)")
    auth = commands.add_parser("auth", help="Inspect live CLI authentication")
    auth.add_argument("--conf", dest="auth_conf", type=Path, metavar="PATH",
                      help="Optional TOML configuration")
    auth_commands = auth.add_subparsers(dest="auth_command", required=True)
    check = auth_commands.add_parser("check", help="Check configured credentials without refreshing them")
    check.add_argument("--conf", dest="check_conf", type=Path, metavar="PATH",
                       help="Optional TOML configuration")
    fixtures = commands.add_parser(
        "fixtures", help="List and manage standalone operator fixture instances",
        description="List validated fixture declarations or run separate operator-owned standalone "
                    "fixture lifecycle actions.",
    )
    fixture_commands = fixtures.add_subparsers(dest="fixtures_command", required=True)
    fixture_list = fixture_commands.add_parser(
        "list", help="List validated fixture declarations without provisioning",
    )
    fixture_list.add_argument("--conf", dest="fixtures_conf", type=Path, metavar="PATH",
                              help="Optional TOML configuration")
    for name, help_text in (
        ("check", "Provision or borrow, qualify and clean up disposable fixture probes"),
        ("start", "Start persistent operator-owned fixture instances"),
        ("stop", "Stop only operator-owned standalone fixture instances"),
    ):
        leaf = fixture_commands.add_parser(name, help=help_text)
        leaf.add_argument("selection", metavar="IDS",
                          help="One required comma-separated list of exact fixture IDs")
        leaf.add_argument("--conf", dest="fixtures_conf", type=Path, metavar="PATH",
                          help="Optional TOML configuration")
    fixture_status = fixture_commands.add_parser(
        "status", help="Inspect saved standalone fixture phase and live provider availability",
    )
    fixture_status.add_argument("--conf", dest="fixtures_conf", type=Path, metavar="PATH",
                                help="Optional TOML configuration")
    return root


def _repo_root() -> Path:
    completed = subprocess.run(["git", "rev-parse", "--show-toplevel"],
                               capture_output=True, text=True, check=False)
    if completed.returncode or not completed.stdout.strip():
        raise StopWorkflow("REPO_INVALID: run 'grind' within the target Git checkout")
    return Path(completed.stdout.strip()).resolve()


def state_directory(repo: Path, roadmap: Path) -> Path:
    """Stable per-repo+roadmap state path under XDG_STATE_HOME or ~/.local/state."""
    home = Path(os.environ.get("XDG_STATE_HOME", str(Path.home() / ".local" / "state"))).expanduser()
    key = hashlib.sha256(f"{repo}\n{roadmap}".encode("utf-8")).hexdigest()[:20]
    return home / "codegrinder" / key


def standalone_state_directory(repo: Path) -> Path:
    """Repo-wide standalone operator state root (delegates to the fixture seam)."""
    from .fixture_standalone import standalone_state_directory as derive

    return derive(repo)


def _workflow_fixture_runtime(state_dir: Path) -> Any:
    """Construct the fixed production fixture dependency without effects.

    The construction itself reads no ambient inputs, acquires no lock, creates
    no state and invokes no provider. Only the existing per-attempt fixture
    lifecycle paths use the manager and providers after admission.
    """
    from .fixture_coding import FixtureRuntime
    from .fixture_compose import RestrictedComposeCompiler, TrustedBindingAllocator
    from .fixture_external import ExternalFixtureProvider
    from .fixture_lifecycle import FixtureManager, FixtureRegistry
    from .fixture_podman import PodmanComposeFixtureProvider

    registry = FixtureRegistry(
        {
            "podman-compose": PodmanComposeFixtureProvider(),
            "external": ExternalFixtureProvider(),
        },
        v2_only={"podman-compose", "external"},
    )
    manager = FixtureManager(state_dir=state_dir, registry=registry)
    return FixtureRuntime(
        manager=manager,
        attestor=RestrictedComposeCompiler(),
        allocator=TrustedBindingAllocator(),
    )


def _fixtures_command(args: argparse.Namespace, supplied_configs: list[Path]) -> int:
    """Execute one public standalone fixture command through the shared controller."""
    from .fixture_lifecycle import FixtureLifecycleError
    from .fixture_selection import FixtureSelectionError
    from .fixture_standalone import (
        StandaloneFixtureController,
        dispatch_standalone_command,
        format_internal_failure,
        render_fixture_diagnostic,
        render_status,
    )

    subcommand = args.fixtures_command
    if subcommand == "list":
        list_configuration = load_config(supplied_configs[0] if supplied_configs else None)
        for fixture_id in sorted(list_configuration.fixtures):
            spec = list_configuration.fixtures[fixture_id]
            print(f"{fixture_id}\t{spec.provider}")
        return 0
    selected_config = str(supplied_configs[0]) if supplied_configs else None
    selection: tuple[str, ...] = ()
    try:
        if subcommand in ("check", "start", "stop"):
            selection = normalize_cli_selection(args.selection)
        if subcommand in ("check", "start"):
            configuration = load_config(supplied_configs[0] if supplied_configs else None)
            try:
                repo = _repo_root()
            except StopWorkflow:
                raise FixtureLifecycleError(
                    "FIXTURE_SOURCE_UNAVAILABLE: target Git repository is unavailable",
                ) from None
            controller = StandaloneFixtureController.from_configuration(
                configuration,
                repository=repo,
                roadmap_path=configuration.roadmap_path,
                config_argument=selected_config,
            )
        else:
            try:
                repo = _repo_root()
            except StopWorkflow:
                raise FixtureLifecycleError(
                    "FIXTURE_SOURCE_UNAVAILABLE: target Git repository is unavailable",
                ) from None
            # Recovery commands derive authority solely from the saved
            # standalone journal; current TOML is never an admission input.
            controller = StandaloneFixtureController(
                state_dir=standalone_state_directory(repo),
                repository=repo,
                config_argument=selected_config,
            )
        result = dispatch_standalone_command(
            subcommand,
            controller=controller,
            selection=selection if subcommand != "status" else None,
        )
        if isinstance(result, dict):
            print(render_status(result), end="")
        else:
            for entry in result.fixtures:
                print(render_fixture_diagnostic(entry))
            print(f"STATUS: {result.status}")
        return 0
    except (FixtureLifecycleError, FixtureSelectionError, ConfigurationError,
            StopWorkflow, ValueError, OSError) as exc:
        print(format_internal_failure(
            exc, command=subcommand, fixture_ids=selection,
            config_argument=selected_config,
        ), file=sys.stderr)
        return 2


def run_fixtures_internal(argv: list[str], *, controller: Any, config_argument: str | None = None) -> int:
    """Compatibility wrapper around the shared internal fixture dispatcher."""
    from .fixture_standalone import run_internal_fixtures

    return run_internal_fixtures(
        argv, controller=controller, config_argument=config_argument,
    )


fixtures_internal = run_fixtures_internal


def main(argv: list[str] | None = None) -> int:
    try:
        args = parser().parse_args(argv)
    except SystemExit as exc:
        code = exc.code
        if code is None:
            return 0
        return code if isinstance(code, int) else 2
    state_dir: Path | None = None
    recovery_options: tuple[str, ...] = ()
    configured_limits: dict | None = None
    fixture_selection: tuple[str, ...] = ()
    try:
        if args.command in ("run", "resume"):
            fixture_selection = normalize_cli_selection(getattr(args, "fixtures", None))
        if args.command == "setup":
            if args.conf is not None:
                raise ConfigurationError("SETUP_CONF_UNSUPPORTED: setup is independent of project configuration")
            if args.revoke_coding_host_checks and (args.yes or args.no_install):
                raise ConfigurationError("SETUP_OPTIONS_INVALID: --yes and --no-install apply only to setup.")
            os.umask(0o077)
            probe_authorization.setup(_repo_root(), yes=args.yes, no_install=args.no_install,
                                      revoke=args.revoke_coding_host_checks)
            return 0
        if args.command == "init":
            if args.conf is not None:
                raise ConfigurationError("INIT_CONF_UNSUPPORTED: use grind init --dir DIR; init always seeds grind.toml")
            print(initialize_project(args.dir).render())
            return 0
        command_conf = getattr(args, f"{args.command}_conf", None)
        supplied_configs = [path for path in (args.conf, command_conf, getattr(args, "check_conf", None))
                            if path is not None]
        if len(supplied_configs) > 1:
            raise ConfigurationError("CONFIG_DUPLICATE: pass --conf only once")
        if args.command == "fixtures":
            return _fixtures_command(args, supplied_configs)
        if args.command in ("run", "resume", "explain"):
            options: list[str] = []
            if supplied_configs:
                options.extend(["--conf", str(supplied_configs[0])])
            for flag, value in (("--roadmap", args.roadmap), ("--guide", args.guide), ("--merge-mode", args.merge_mode)):
                if value is not None:
                    options.extend([flag, str(value)])
            if args.command in ("run", "resume") and getattr(args, "fixtures", None) is not None:
                options.extend(["--fixtures", ",".join(fixture_selection)])
            recovery_options = tuple(options)
        if args.command == "run" and args.force and args.pr is None:
            raise ConfigurationError("FORCE_REQUIRES_PR: -f/--force requires --pr")
        if args.command == "resume" and (args.defer_historical_cause or args.quarantine_profraw) and (
            args.pr is None or args.ci or args.prompt is not None or args.prompt_file is not None
            or args.reconcile_base or args.decomposition_file is not None or fixture_selection
        ):
            raise ConfigurationError("MAINTAINER_DISPOSITION_SELECTION_INVALID: use --pr without --prompt, "
                                     "--prompt-file, --ci, --fixtures, --reconcile-base or --decomposition-file")
        if args.command == "resume" and args.reconcile_base and (
            args.pr is None or args.ci or args.decomposition_file is not None
        ):
            raise ConfigurationError("BASE_RECONCILIATION_SELECTION_INVALID: use --pr PR_ID; "
                                     "incompatible with --ci and --decomposition-file")
        configuration = load_config(supplied_configs[0] if supplied_configs else None)
        configured_limits = configuration.attempt_limits
        if args.command == "auth":
            auth_repo = _repo_root()
            monitor = AuthenticationMonitor(auth_repo, configuration.authentication)
            identities = [configuration.plan, configuration.code, configuration.review, configuration.blocker]
            for route in configuration.attempt_routes.values():
                identities.extend(rule["identity"] for rule in route["overrides"])
            print("Authentication status (live; no refresh; LOCAL is not remote model authorization)")
            results = monitor.check(targets_for(identities), refresh=False, force=True)
            for result in results:
                print(format_report(result))
            return 0 if results and all(result.code == "READY" for result in results) else 2
        if args.command == "diagnose":
            diagnostic_roadmap = args.roadmap.expanduser().resolve() if args.roadmap is not None else configuration.roadmap_path
            if diagnostic_roadmap is None:
                raise ConfigurationError("ROADMAP_UNSPECIFIED: supply --roadmap/-r or [plan.roadmap] path in TOML")
            diagnostic_location = state_directory(_repo_root(), diagnostic_roadmap)
            diagnostic_overrides = {
                key: value for key in ("adapter", "provider", "model", "reasoning_effort")
                if (value := getattr(args, key)) is not None
            }
            report = diagnose(diagnostic_location, args.pr, attempt=args.attempt,
                              provider_assessment=not args.local_only,
                              assessment_overrides=diagnostic_overrides or None)
            print(json.dumps(report, indent=2, ensure_ascii=True))
            return 0
        guide = args.guide.expanduser().resolve() if args.guide is not None else configuration.guide_path
        roadmap = args.roadmap.expanduser().resolve() if args.roadmap is not None else configuration.roadmap_path
        if args.command == "explain":
            try:
                repo = _repo_root()
            except StopWorkflow:
                repo = None
            location = state_directory(repo, roadmap) if repo is not None and roadmap is not None else None
            print(explain(configuration, repo=repo, state_dir=location, roadmap=roadmap, guide=guide,
                          categories=args.category, all_categories=args.all, details=args.details,
                          cli_merge_mode=args.merge_mode, recovery_options=recovery_options),
                  end="")
            return 0
        os.umask(0o077)  # execution only; explain must not change process-wide umask
        if roadmap is None:
            raise ConfigurationError("ROADMAP_UNSPECIFIED: supply --roadmap/-r or [plan.roadmap] path in TOML")
        if guide is not None and not guide.is_file():
            raise StopWorkflow(f"GUIDE_MISSING: {guide}")
        if not roadmap.is_file():
            raise StopWorkflow(f"ROADMAP_MISSING: {roadmap}")
        repo = _repo_root()
        state_dir = state_directory(repo, roadmap)
        supplemental_input = (prompt_bytes(prompt=args.prompt, prompt_file=args.prompt_file)
                              if args.command == "resume" and (args.prompt is not None or args.prompt_file is not None) else None)
        decomposition = None
        if args.command == "resume" and args.decomposition_file is not None:
            if args.ci:
                raise ConfigurationError("ROADMAP_DECOMPOSITION_CI_UNSUPPORTED: use planning resume")
            decomposition = prompt_bytes(prompt_file=args.decomposition_file)
        planner, coder, reviewer = configuration.adapters()
        with single_runner(state_dir):
            if args.command == "resume" and args.pr is None:
                saved, status = _read_state(state_dir)
                if status.startswith("INVALID"):
                    raise StopWorkflow("RESUME_SELECTION_STATE_INVALID: saved state is unreadable")
                args.pr = infer_resume_pr(saved, ci=args.ci)
                print(f"Selected stopped PR: {args.pr}")
            context = WorkflowContext(
                repo=repo, roadmap=roadmap, state_dir=state_dir, guide=guide,
                configuration_sha256=configuration.sha256, logging=configuration.logging,
                attempt_limits=configuration.attempt_limits,
                attempt_routes=configuration.attempt_routes,
                prompt_directory=configuration.prompt_directory, prompt_lookup=configuration.prompt_lookup,
                configuration_definition_sha256=configuration.definition_sha256,
                configuration_legacy_prefix_sha256s=configuration.legacy_prefix_sha256s,
                configuration_definition_data=configuration.definition_data,
                fixture_specs=configuration.fixtures,
                fixture_selection=fixture_selection,
                reassessment_after_cycles=configuration.reassessment_after_cycles,
                coding_settings=configuration.coding_settings,
                preflight_settings=configuration.preflight_settings,
                configuration_merge_mode=configuration.merge_mode, cli_merge_mode=args.merge_mode,
                recovery_cli_options=recovery_options,
                roadmap_resume_pr=(args.pr if args.command == "resume" and not args.ci and not args.reconcile_base
                                   and not args.defer_historical_cause and not args.quarantine_profraw else None),
                roadmap_decomposition=decomposition,
                coding_host_scope=(() if args.pr is None or getattr(args, "reconcile_base", False) else (args.pr,)),
                coding_host_additional_sources=configuration.coding_host_additional_sources,
                skip_coding_host_checks=args.skip_coding_host_checks,
            )
            orchestrator: Orchestrator = DefaultOrchestrator(
                context=context, planner=planner, coder=coder, reviewer=reviewer,
                blocker=configuration.blocker_adapter(),
                authentication=AuthenticationMonitor(repo, configuration.authentication),
                fixture_runtime=_workflow_fixture_runtime(state_dir),
            )
            if args.command == "resume" and (args.defer_historical_cause or args.quarantine_profraw):
                return orchestrator.resume(
                    pr_id=args.pr, disposition=tuple(args.defer_historical_cause) if args.defer_historical_cause else None,
                    quarantine_profraw=args.quarantine_profraw,
                )
            if args.command == "resume" and args.reconcile_base:
                return orchestrator.resume_base(pr_id=args.pr, prompt=supplemental_input)
            if args.command == "resume" and args.ci:
                return orchestrator.resume_ci(pr_id=args.pr)
            if args.command == "resume":
                return orchestrator.resume(pr_id=args.pr, prompt=supplemental_input)
            if args.pr is not None:
                return orchestrator.run(pr_id=args.pr, force=args.force)
            return orchestrator.run()
    except (StopWorkflow, RoadmapFormatError, ConfigurationError, FileNotFoundError, OSError, ValueError) as exc:
        print(f"STOP: {exc}", file=sys.stderr)
        if args.command in ("run", "resume"):
            state, status = _read_state(state_dir)
            hint = (manual("INVALID_STATE", "Saved state is unreadable; reconcile it.")
                    if status.startswith("INVALID") else workflow_hint(state, requested_pr=args.pr, attempt_limits=configured_limits))
            requested = ("base" if args.command == "resume" and args.reconcile_base else
                         "ci" if args.command == "resume" and args.ci else "plan" if args.command == "resume" else "run")
            hint = rejected_command(hint, safe_error_code(exc), requested)
            if state_dir is None and hint.action == "run" and safe_error_code(exc) != "FORCE_REQUIRES_PR":
                hint = manual(safe_error_code(exc), "Correct the reported error and inspect the workflow before restarting.")
            print("\n".join(hint.lines(recovery_options)), file=sys.stderr)
        elif args.command == "fixtures":
            print("Use grind fixtures list or grind fixtures --help for valid options.", file=sys.stderr)
        else:
            print(f"Use grind {args.command} --help for valid options.", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("INTERRUPTED: execution was interrupted", file=sys.stderr)
        if args.command in ("run", "resume"):
            state, status = _read_state(state_dir)
            hint = (manual("INVALID_STATE", "Saved state is unreadable; reconcile it.")
                    if status.startswith("INVALID") else workflow_hint(state, requested_pr=args.pr, attempt_limits=configured_limits))
            print("\n".join(hint.lines(recovery_options)), file=sys.stderr)
        else:
            print("Repeat the read-only diagnostic or initialization command when ready.", file=sys.stderr)
        return 130
