"""Codegrinder's stable, hierarchical command-line entry point."""
from __future__ import annotations

import argparse
import hashlib
import os
import subprocess
import sys
from pathlib import Path

from .engine import DefaultOrchestrator, StopWorkflow, single_runner
from .interfaces import Orchestrator, WorkflowContext
from .config import load_config, ConfigurationError
from .merge_policy import MERGE_MODES
from .roadmap import RoadmapFormatError
from .diagnostics import CATEGORY_DESCRIPTIONS, explain
from .initialization import initialize_project
from .authentication import AuthenticationMonitor, format_report, targets_for
from .operator_resume import prompt_bytes


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(
        prog="grind",
        description="Run a versioned Markdown PR roadmap through Codex planning/review and Pi coding.",
        epilog="Run 'grind run --help' for execution options."
    )
    root.add_argument("--conf", type=Path, metavar="PATH",
                      help="Optional TOML configuration (default: ./grind.toml when present)")
    commands = root.add_subparsers(dest="command", metavar="COMMAND", required=True)
    init = commands.add_parser(
        "init", help="Seed a project with default configuration, prompts and authoring guide",
        description="Create missing configuration, prompts and authoring guide without replacing existing files.",
    )
    init.add_argument("--dir", type=Path, metavar="DIR", default=Path("."),
                      help="Target directory (default: current working directory)")
    run = commands.add_parser(
        "run", help="Execute or resume the full PR roadmap",
        description="Execute the complete, ordered roadmap. State is retained outside the Git checkout."
    )
    run.add_argument("--conf", dest="run_conf", type=Path, metavar="PATH",
                     help="Optional TOML configuration (also accepted before run)")
    run.add_argument("--merge-mode", choices=MERGE_MODES,
                     help="Override TOML and roadmap merge policy for this invocation")
    run.add_argument("--pr", metavar="PR_ID",
                     help="Run exactly one PR identified in the roadmap (exact ID, no spaces)")
    run.add_argument("-f", "--force", action="store_true",
                     help="With --pr only: supersede safe, stopped work and start a new isolated PLAN")
    run.add_argument("-g", "--guide", type=Path, metavar="PATH",
                     help="Optional exclusive authoring guide (overrides TOML and automatic lookup; relative paths use CWD)")
    run.add_argument("-r", "--roadmap", type=Path, metavar="PATH",
                     help="Versioned roadmap (overrides [plan.roadmap] path in TOML; relative paths use CWD)")
    resume = commands.add_parser(
        "resume", help="Continue stopped planning or re-enter hosted CI",
        description="Resume the same PR after a blocked PLAN, REPLAN or eligible review/CI stop. "
                    "Preserves the branch, worktree, attempts and all review gates.",
    )
    resume.add_argument("--pr", required=True, metavar="PR_ID", help="Exact stopped roadmap PR identifier")
    supplemental = resume.add_mutually_exclusive_group(required=True)
    supplemental.add_argument("--prompt", metavar="CONTENT", help="Supplemental planning instructions")
    supplemental.add_argument("--prompt-file", type=Path, metavar="PATH", help="UTF-8 file with supplemental instructions")
    supplemental.add_argument("--ci", action="store_true",
                              help="Reconcile an eligible REVIEW_STOP or CI stop and wait for hosted CI again")
    resume.add_argument("--merge-mode", choices=MERGE_MODES, help="Override merge policy for this invocation")
    resume.add_argument("--conf", dest="resume_conf", type=Path, metavar="PATH", help="Optional TOML configuration")
    resume.add_argument("-g", "--guide", type=Path, metavar="PATH", help="Use the original authoring guide")
    resume.add_argument("-r", "--roadmap", type=Path, metavar="PATH", help="Use the original roadmap")
    detail = commands.add_parser(
        "explain", help="Show read-only configuration and saved workflow status",
        description="Report configuration and saved PR progress without executing agents or contacting GitHub.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=("Available categories:\n" + "\n".join(
            f"  {name:<8} {description}" for name, description in CATEGORY_DESCRIPTIONS.items()
        ) + "\n\nWithout category options, display a concise workflow overview.\n"
             "Use --details to expand the selected information."),
    )
    detail.add_argument("--merge-mode", choices=MERGE_MODES,
                        help="Inspect the effective policy for a run with this override")
    selection = detail.add_mutually_exclusive_group()
    selection.add_argument("-c", "--category", action="append", choices=tuple(CATEGORY_DESCRIPTIONS),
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
    auth = commands.add_parser("auth", help="Inspect live CLI authentication")
    auth.add_argument("--conf", dest="auth_conf", type=Path, metavar="PATH",
                      help="Optional TOML configuration")
    auth_commands = auth.add_subparsers(dest="auth_command", required=True)
    check = auth_commands.add_parser("check", help="Check configured credentials without refreshing them")
    check.add_argument("--conf", dest="check_conf", type=Path, metavar="PATH",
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


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        if args.command == "init":
            if args.conf is not None:
                raise ConfigurationError("INIT_CONF_UNSUPPORTED: use grind init --dir DIR; init always seeds grind.toml")
            print(initialize_project(args.dir).render())
            return 0
        command_conf = getattr(args, f"{args.command}_conf")
        supplied_configs = [path for path in (args.conf, command_conf, getattr(args, "check_conf", None))
                            if path is not None]
        if len(supplied_configs) > 1:
            raise ConfigurationError("CONFIG_DUPLICATE: pass --conf only once")
        if args.command == "run" and args.force and args.pr is None:
            raise ConfigurationError("FORCE_REQUIRES_PR: -f/--force requires --pr")
        configuration = load_config(supplied_configs[0] if supplied_configs else None)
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
                          cli_merge_mode=args.merge_mode),
                  end="")
            return 0
        os.umask(0o077)  # execution only; explain must not change process-wide umask
        if roadmap is None:
            raise ConfigurationError("ROADMAP_UNSPECIFIED: supply --roadmap/-r or [plan.roadmap] path in TOML")
        if guide is not None and not guide.is_file():
            raise StopWorkflow(f"GUIDE_MISSING: {guide}")
        if not roadmap.is_file():
            raise StopWorkflow(f"ROADMAP_MISSING: {roadmap}")
        supplemental_input = (prompt_bytes(prompt=args.prompt, prompt_file=args.prompt_file)
                              if args.command == "resume" and not args.ci else None)
        repo = _repo_root()
        planner, coder, reviewer = configuration.adapters()
        state_dir = state_directory(repo, roadmap)
        with single_runner(state_dir):
            context = WorkflowContext(
                repo=repo, roadmap=roadmap, state_dir=state_dir, guide=guide,
                configuration_sha256=configuration.sha256, logging=configuration.logging,
                attempt_limits=configuration.attempt_limits,
                attempt_routes=configuration.attempt_routes,
                prompt_directory=configuration.prompt_directory, prompt_lookup=configuration.prompt_lookup,
                configuration_definition_sha256=configuration.definition_sha256,
                configuration_legacy_prefix_sha256s=configuration.legacy_prefix_sha256s,
                configuration_merge_mode=configuration.merge_mode, cli_merge_mode=args.merge_mode,
            )
            orchestrator: Orchestrator = DefaultOrchestrator(
                context=context, planner=planner, coder=coder, reviewer=reviewer,
                blocker=configuration.blocker_adapter(),
                authentication=AuthenticationMonitor(repo, configuration.authentication),
            )
            if args.command == "resume" and args.ci:
                return orchestrator.resume_ci(pr_id=args.pr)
            if supplemental_input is not None:
                return orchestrator.resume(pr_id=args.pr, prompt=supplemental_input)
            if args.pr is not None:
                return orchestrator.run(pr_id=args.pr, force=args.force)
            return orchestrator.run()
    except (StopWorkflow, RoadmapFormatError, ConfigurationError, FileNotFoundError, OSError, ValueError) as exc:
        print(f"STOP: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("INTERRUPTED: resume by running the same command", file=sys.stderr)
        return 130
