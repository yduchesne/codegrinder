import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from codegrinder import cli, engine
from codegrinder.engine import Controller, StopWorkflow


SAMPLE = Path(__file__).resolve().parents[1] / "examples" / "roadmap.v2.md"


class TestCli(unittest.TestCase):
    def setUp(self):
        # The source checkout now includes a real self-hosting grind.toml.
        # CLI tests that omit --conf must not pick up live project settings.
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        previous = Path.cwd()
        os.chdir(directory.name)
        self.addCleanup(os.chdir, previous)

    def test_state_directory_id_is_stable_lowercase_hex_without_spaces(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "My Project"
            roadmap = root / "Plan With Spaces.md"
            alternate_roadmap = root / "another-plan.md"
            state_home = root / "local state"
            with patch.dict(os.environ, {"XDG_STATE_HOME": str(state_home)}):
                state = cli.state_directory(repo, roadmap)
                self.assertEqual(state, cli.state_directory(repo, roadmap))
                self.assertEqual(state.parent, state_home / "codegrinder")
                self.assertRegex(state.name, r"^[0-9a-f]{20}$")
                self.assertNotIn(" ", state.name)
                self.assertNotEqual(state, cli.state_directory(repo, alternate_roadmap))
                self.assertNotEqual(state, cli.state_directory(root / "Other Project", roadmap))

    def test_root_help_lists_run(self):
        with self.assertRaises(SystemExit) as result, contextlib.redirect_stdout(io.StringIO()) as out:
            cli.parser().parse_args(["--help"])
        self.assertEqual(0, result.exception.code)
        self.assertIn("run", out.getvalue())
        self.assertIn("grind", out.getvalue())

    def test_run_help_documents_both_path_flags(self):
        with self.assertRaises(SystemExit) as result, contextlib.redirect_stdout(io.StringIO()) as out:
            cli.parser().parse_args(["run", "--help"])
        self.assertEqual(0, result.exception.code)
        for option in ("--guide", "-g", "--roadmap", "-r", "--conf", "--pr", "-f", "--force", "--merge-mode"):
            self.assertIn(option, out.getvalue())

    def test_merge_mode_cli_override_is_passed_separately_from_toml(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "grind.toml"
            config.write_text('[workflow]\nmerge_mode = "manual"\n')
            guide = root / "guide.md"
            guide.write_text("Guide")
            with (patch.object(cli, "_repo_root", return_value=root),
                  patch.object(cli, "state_directory", return_value=root / "state"),
                  patch.object(cli, "DefaultOrchestrator") as controller):
                controller.return_value.run.return_value = 0
                self.assertEqual(0, cli.main(["run", "--conf", str(config), "-r", str(SAMPLE),
                                              "-g", str(guide), "--merge-mode", "auto"]))
                ctx = controller.call_args.kwargs["context"]
                self.assertEqual("manual", ctx.configuration_merge_mode)
                self.assertEqual("auto", ctx.cli_merge_mode)
                self.assertIsNotNone(ctx.configuration_definition_sha256)
        for command in ("run", "explain"):
            with self.subTest(command=command), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    cli.parser().parse_args([command, "--merge-mode", "invalid"])

    def test_root_help_includes_config(self):
        with self.assertRaises(SystemExit) as result, contextlib.redirect_stdout(io.StringIO()) as out:
            cli.parser().parse_args(["--help"])
        self.assertEqual(0, result.exception.code)
        self.assertIn("--conf", out.getvalue())

    def test_conf_before_or_after_run(self):
        for args in (["--conf", "example.toml", "run", "-g", "a", "-r", "b"],
                     ["run", "--conf", "example.toml", "-g", "a", "-r", "b"]):
            parsed = cli.parser().parse_args(args)
            self.assertEqual(Path("example.toml"), parsed.conf or parsed.run_conf)

    def test_guide_and_roadmap_are_optional_parser_arguments(self):
        args = cli.parser().parse_args(["run"])
        self.assertIsNone(args.guide)
        self.assertIsNone(args.roadmap)
        args = cli.parser().parse_args(["run", "-r", "roadmap.md"])
        self.assertEqual(Path("roadmap.md"), args.roadmap)
        self.assertIsNone(args.guide)

    def test_inconsistent_syntax_includes_discovery_guidance(self):
        for args in (["resume", "--pr"], ["run", "--ci"],
                     ["resume", "--pr", "PR-001", "--ci", "--prompt", "x"]):
            with self.subTest(args=args), contextlib.redirect_stderr(io.StringIO()) as err:
                with self.assertRaises(SystemExit) as exc:
                    cli.parser().parse_args(args)
                self.assertEqual(2, exc.exception.code)
                self.assertIn("grind explain", err.getvalue())
                self.assertIn("grind resume --help", err.getvalue())

    def test_promptless_resume_routes_only_to_explicit_resume(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            guide = root / "guide.md"
            guide.write_text("Guide")
            with (
                patch.object(cli, "_repo_root", return_value=root),
                patch.object(cli, "state_directory", return_value=root / "state"),
                patch.object(cli, "DefaultOrchestrator") as controller,
            ):
                controller.return_value.resume.return_value = 0
                self.assertEqual(0, cli.main(["resume", "--pr", "PR-001", "-r", str(SAMPLE), "-g", str(guide)]))
                controller.return_value.resume.assert_called_once_with(pr_id="PR-001", prompt=None)
                controller.return_value.run.assert_not_called()
                self.assertEqual("PR-001", controller.call_args.kwargs["context"].roadmap_resume_pr)

    def test_implicit_resume_selects_saved_stopped_pr_before_orchestrator_construction(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            guide = root / "guide.md"
            guide.write_text("Guide")
            directory = root / "state"
            directory.mkdir(mode=0o700)
            state_file = directory / "state.json"
            config = root / "grind.toml"
            config.write_text("")
            result = {
                "stage": "BLOCKER", "step": "blocker", "attempt_id": "PR-002-00000002",
                "execution_status": "SUCCEEDED", "functional_outcome": "BLOCKED", "verdict": "OPERATOR_REQUIRED",
            }
            entry = {
                "stage": "STOPPED", "stopped_reason": "PLANNING_BLOCKED: scope",
                "active_blocker": {}, "execution": {"stage": "BLOCKER", "status": "SUCCEEDED", "step_result": result},
            }
            state_file.write_text(json.dumps({"prs": {"PR-001": {"stage": "DONE"}, "PR-002": entry}}))
            original = state_file.read_bytes()
            args = ["resume", "--conf", str(config), "--merge-mode", "auto", "-r", str(SAMPLE), "-g", str(guide)]
            with (
                patch.object(cli, "_repo_root", return_value=root),
                patch.object(cli, "state_directory", return_value=directory),
                patch.object(cli, "DefaultOrchestrator") as controller,
                contextlib.redirect_stdout(io.StringIO()) as out,
            ):
                controller.return_value.resume.return_value = 0
                self.assertEqual(0, cli.main(args))
                controller.return_value.resume.assert_called_once_with(pr_id="PR-002", prompt=None)
                controller.return_value.run.assert_not_called()
                self.assertEqual("PR-002", controller.call_args.kwargs["context"].roadmap_resume_pr)
                self.assertEqual("auto", controller.call_args.kwargs["context"].cli_merge_mode)
                self.assertIn("Selected stopped PR: PR-002", out.getvalue())
            self.assertEqual(original, state_file.read_bytes())

    def test_implicit_resume_refuses_ambiguous_missing_or_invalid_checkpoint(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            guide = root / "guide.md"
            guide.write_text("Guide")
            directory = root / "state"
            directory.mkdir(mode=0o700)
            state_file = directory / "state.json"
            result = {
                "stage": "PLAN", "step": "plan", "attempt_id": "PR-001-00000001",
                "execution_status": "SUCCEEDED", "functional_outcome": "BLOCKED", "verdict": "BLOCKED",
            }
            entry = {
                "stage": "STOPPED", "stopped_reason": "PLANNING_BLOCKED: scope",
                "execution": {"stage": "PLAN", "status": "SUCCEEDED", "step_result": result},
            }
            args = ["resume", "-r", str(SAMPLE), "-g", str(guide)]
            for raw, code in (
                (json.dumps({"prs": {"PR-001": entry, "PR-002": entry}}), "RESUME_SELECTION_AMBIGUOUS"),
                (json.dumps({"prs": {"PR-001": {"stage": "PLAN"}}}), "RESUME_SELECTION_NONE"),
                ("not JSON", "RESUME_SELECTION_STATE_INVALID"),
            ):
                state_file.write_text(raw)
                with (
                    self.subTest(code=code),
                    patch.object(cli, "_repo_root", return_value=root),
                    patch.object(cli, "state_directory", return_value=directory),
                    patch.object(cli, "DefaultOrchestrator") as controller,
                    contextlib.redirect_stderr(io.StringIO()) as err,
                ):
                    self.assertEqual(2, cli.main(args))
                    self.assertIn(code, err.getvalue())
                    controller.assert_not_called()
                    if code == "RESUME_SELECTION_AMBIGUOUS":
                        self.assertIn("--pr PR_ID", err.getvalue())
                        self.assertNotIn("Recommended command:", err.getvalue())
                self.assertEqual(raw, state_file.read_text())

    def test_unknown_subcommand(self):
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                cli.parser().parse_args(["status"])

    def test_run_invokes_full_roadmap(self):
        with tempfile.TemporaryDirectory() as tmp:
            guide = Path(tmp, "guide.md")
            guide.write_text("# Design guide\nPredefine each step.\n")
            with (patch.object(cli, "_repo_root", return_value=Path(tmp)),
                  patch.object(cli, "state_directory", return_value=Path(tmp) / "state"),
                  patch.object(cli, "DefaultOrchestrator") as controller):
                controller.return_value.run.return_value = 0
                result = cli.main(["run", "-g", str(guide), "-r", str(SAMPLE)])
                self.assertEqual(0, result)
                controller.return_value.run.assert_called_once_with()

    def test_explicit_pr_is_passed_to_orchestrator_and_force_requires_pr(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            guide = root / "guide.md"
            guide.write_text("Guide")
            with (
                patch.object(cli, "_repo_root", return_value=root),
                patch.object(cli, "state_directory", return_value=root / "state"),
                patch.object(cli, "DefaultOrchestrator") as controller,
            ):
                controller.return_value.run.return_value = 0
                for args, expected in (
                    (["--pr", "PR-001"], {"pr_id": "PR-001", "force": False}),
                    (["--pr", "PR-002", "-f"], {"pr_id": "PR-002", "force": True}),
                    (["--pr", "PR-002", "--force"], {"pr_id": "PR-002", "force": True}),
                ):
                    with self.subTest(args=args):
                        controller.return_value.run.reset_mock()
                        self.assertEqual(0, cli.main([
                            "run", "-g", str(guide), "-r", str(SAMPLE), *args,
                        ]))
                        controller.return_value.run.assert_called_once_with(**expected)
                controller.return_value.run.reset_mock()
                with contextlib.redirect_stderr(io.StringIO()) as errors:
                    self.assertEqual(2, cli.main([
                        "run", "-g", str(guide), "-r", str(SAMPLE), "-f",
                    ]))
                self.assertIn("FORCE_REQUIRES_PR", errors.getvalue())
                controller.return_value.run.assert_not_called()

    def test_config_only_execution_uses_both_toml_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_dir = root / "configuration"
            cfg_dir.mkdir()
            guide = root / "guide.md"
            guide.write_text("Authoring guide")
            roadmap = root / "roadmap.md"
            roadmap.write_text(SAMPLE.read_text())
            config = cfg_dir / "custom.toml"
            config.write_text('[plan.guide]\npath = "guide.md"\n[plan.roadmap]\npath = "roadmap.md"\n'
                              '[prompts]\ndirectory = "custom/prompts"\nlookup = "cumulative"\n')
            with (patch.object(cli, "_repo_root", return_value=root),
                  patch.object(cli, "state_directory", return_value=root / "state"),
                  patch.object(cli, "DefaultOrchestrator") as controller):
                controller.return_value.run.return_value = 0
                original_cwd = Path.cwd()
                try:
                    os.chdir(root)
                    result = cli.main(["--conf", str(config), "run"])
                finally:
                    os.chdir(original_cwd)
                self.assertEqual(0, result)
                self.assertEqual(roadmap.resolve(), controller.call_args.kwargs["context"].roadmap)
                self.assertEqual(guide.resolve(), controller.call_args.kwargs["context"].guide)
                self.assertEqual(root / "custom/prompts", controller.call_args.kwargs["context"].prompt_directory)
                self.assertEqual("cumulative", controller.call_args.kwargs["context"].prompt_lookup)

    def test_each_cli_path_overrides_only_corresponding_toml_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_dir = root / "config"
            cfg_dir.mkdir()
            guide = root / "default-guide.md"
            guide.write_text("Default guide")
            roadmap = root / "default-roadmap.md"
            roadmap.write_text(SAMPLE.read_text())
            override_guide = root / "override-guide.md"
            override_guide.write_text("Override guide")
            override_roadmap = root / "override-roadmap.md"
            override_roadmap.write_text(SAMPLE.read_text())
            config = cfg_dir / "custom.toml"
            config.write_text('[plan.guide]\npath="default-guide.md"\n[plan.roadmap]\npath="default-roadmap.md"\n')
            cases = [
                (["-g", str(override_guide)], roadmap.resolve(), override_guide.resolve()),
                (["-r", str(override_roadmap)], override_roadmap.resolve(), guide.resolve()),
                (["-g", str(override_guide), "-r", str(override_roadmap)],
                 override_roadmap.resolve(), override_guide.resolve()),
            ]
            for flags, expected_roadmap, expected_guide in cases:
                with self.subTest(flags=flags), patch.object(cli, "_repo_root", return_value=root), \
                     patch.object(cli, "state_directory", return_value=root / "state"), \
                     patch.object(cli, "DefaultOrchestrator") as controller:
                    controller.return_value.run.return_value = 0
                    original_cwd = Path.cwd()
                    try:
                        os.chdir(root)
                        self.assertEqual(0, cli.main(["run", "--conf", str(config), *flags]))
                    finally:
                        os.chdir(original_cwd)
                    self.assertEqual(expected_roadmap, controller.call_args.kwargs["context"].roadmap)
                    self.assertEqual(expected_guide, controller.call_args.kwargs["context"].guide)

    def test_relative_cli_flags_use_cwd_with_config_elsewhere(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            conf_dir = root / "elsewhere"
            conf_dir.mkdir()
            config = conf_dir / "settings.toml"
            config.write_text('[plan.guide]\npath="missing-guide.md"\n[plan.roadmap]\npath="missing-roadmap.md"\n')
            guide = root / "guide.md"
            roadmap = root / "roadmap.md"
            guide.write_text("Guide")
            roadmap.write_text(SAMPLE.read_text())
            previous = Path.cwd()
            try:
                os.chdir(root)
                with (patch.object(cli, "_repo_root", return_value=root),
                      patch.object(cli, "state_directory", return_value=root / "state"),
                      patch.object(cli, "DefaultOrchestrator") as controller):
                    controller.return_value.run.return_value = 0
                    self.assertEqual(0, cli.main(["--conf", str(config), "run", "-g", "guide.md", "-r", "roadmap.md"]))
                    self.assertEqual(guide.resolve(), controller.call_args.kwargs["context"].guide)
                    self.assertEqual(roadmap.resolve(), controller.call_args.kwargs["context"].roadmap)
            finally:
                os.chdir(previous)

    def test_missing_unconfigured_roadmap_stops(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"XDG_STATE_HOME": str(Path(tmp) / "state")}), \
                 patch.object(cli, "_repo_root") as repo_root, \
                 patch.object(cli, "load_config", wraps=cli.load_config) as load:
                cwd = os.getcwd()
                try:
                    os.chdir(tmp)
                    with contextlib.redirect_stderr(io.StringIO()) as err:
                        result = cli.main(["run"])
                    self.assertEqual(2, result)
                    self.assertIn("ROADMAP_UNSPECIFIED", err.getvalue())
                    repo_root.assert_not_called()
                    load.assert_called_once()
                finally:
                    os.chdir(cwd)

    def test_run_without_explicit_guide_uses_discovery_context(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "grind.toml"
            config.write_text('[prompts]\nlookup = "cumulative"\n')
            with (patch.object(cli, "_repo_root", return_value=root),
                  patch.object(cli, "state_directory", return_value=root / "state"),
                  patch.object(cli, "DefaultOrchestrator") as controller):
                controller.return_value.run.return_value = 0
                self.assertEqual(0, cli.main(["run", "--conf", str(config), "-r", str(SAMPLE)]))
                context = controller.call_args.kwargs["context"]
                self.assertIsNone(context.guide)
                self.assertEqual("cumulative", context.prompt_lookup)

    def test_cli_override_ignores_nonexistent_toml_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            guide = root / "real-guide.md"
            guide.write_text("Guide")
            roadmap = root / "real-roadmap.md"
            roadmap.write_text(SAMPLE.read_text())
            config = root / "grind.toml"
            config.write_text('[plan.guide]\npath="missing.md"\n[plan.roadmap]\npath="missing-roadmap.md"\n')
            with (patch.object(cli, "_repo_root", return_value=root),
                  patch.object(cli, "state_directory", return_value=root / "state"),
                  patch.object(cli, "DefaultOrchestrator") as controller):
                controller.return_value.run.return_value = 0
                self.assertEqual(0, cli.main(["run", "--conf", str(config), "-g", str(guide), "-r", str(roadmap)]))

    def test_config_fingerprint_change_is_audited_not_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp, "repo")
            repo.mkdir()
            (repo / ".git").mkdir()
            guide = Path(tmp, "guide.md")
            guide.write_text("guide")
            state = Path(tmp, "state")
            first = Controller(repo, SAMPLE, state, guide, configuration_sha256="hash-v1")
            self.addCleanup(first.logs.close)
            second = Controller(repo, SAMPLE, state, guide, configuration_sha256="hash-v2")
            self.addCleanup(second.logs.close)
            self.assertEqual("hash-v2", second.state["configuration_sha256"])
            self.assertEqual(["hash-v1", "hash-v2"],
                             [r["raw_sha256"] for r in second.state["configuration_revisions"]])

    def test_guide_change_applies_to_future_attempts(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp, "repo")
            repo.mkdir()
            (repo / ".git").mkdir()
            guide = Path(tmp, "guide.md")
            guide.write_text("Authoring guide v1")
            state = Path(tmp, "state")
            original = Controller(repo, SAMPLE, state, guide)
            self.addCleanup(original.logs.close)
            guide.write_text("Authoring guide v2")
            resumed = Controller(repo, SAMPLE, state, guide)
            self.addCleanup(resumed.logs.close)
            self.assertEqual("Authoring guide v2", resumed.guide_text)
            self.assertEqual(b"Authoring guide v1", original.guide_snapshot.read_bytes())
            self.assertEqual(b"Authoring guide v2", resumed.guide_snapshot.read_bytes())
            self.assertEqual(original.guide_hash, resumed.state["guide_input_history"][0]["from"]["sha256"])
            self.assertEqual(resumed.guide_hash, resumed.state["guide_input_history"][0]["to"]["sha256"])
            self.assertEqual(original.guide_hash,
                             resumed.state["configuration_revisions"][0]["authoring_guide"]["sha256"])

    def test_roadmap_definition_change_prohibits_resume_but_format_change_is_allowed(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp, "repo")
            repo.mkdir()
            (repo / ".git").mkdir()
            guide = Path(tmp, "guide.md")
            guide.write_text("guide")
            roadmap = Path(tmp, "roadmap.md")
            roadmap.write_text(SAMPLE.read_text())
            state = Path(tmp, "state")
            original = Controller(repo, roadmap, state, guide)
            self.addCleanup(original.logs.close)
            roadmap.write_text(SAMPLE.read_text() + "\n")
            resumed = Controller(repo, roadmap, state, guide)
            self.addCleanup(resumed.logs.close)
            self.assertEqual(original.definition_hash, resumed.definition_hash)
            self.assertNotEqual(original.hash, resumed.hash)
            roadmap.write_text(SAMPLE.read_text().replace("merge-mode: manual", "merge-mode: auto"))
            switched = Controller(repo, roadmap, state, guide)
            self.addCleanup(switched.logs.close)
            self.assertEqual("auto", switched.merge_policy.mode)
            self.assertEqual(original.definition_hash, switched.definition_hash)
            roadmap.write_text(SAMPLE.read_text().replace("command-timeout-seconds: 3600", "command-timeout-seconds: 7200"))
            with self.assertRaisesRegex(StopWorkflow, "ROADMAP_CHANGED"):
                Controller(repo, roadmap, state, guide)


    def test_public_workflow_fixture_runtime_assembly_and_resume_forms(self):
        from codegrinder.fixture_coding import FixtureRuntime
        from codegrinder.fixture_lifecycle import FixtureManager

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".git").mkdir()
            guide = root / "guide.md"
            guide.write_text("Guide")
            state = root / "state"
            runtime = cli._workflow_fixture_runtime(state)
            self.assertIsInstance(runtime, FixtureRuntime)
            self.assertIsInstance(runtime.manager, FixtureManager)
            self.assertEqual(runtime.manager.store.state_dir, state.resolve())
            self.assertEqual(
                runtime.manager.registry.names(), ("external", "podman-compose"),
            )
            self.assertEqual(
                runtime.manager.registry.v2_only(), ("external", "podman-compose"),
            )
            self.assertEqual(runtime.attestor.__class__.__name__, "RestrictedComposeCompiler")
            self.assertEqual(runtime.allocator.__class__.__name__, "TrustedBindingAllocator")
            self.assertFalse(state.exists())

            config = root / "grind.toml"
            config.write_text("")
            commands = (
                (["run"], "run"),
                (["resume", "--pr", "PR-001"], "resume"),
                (["resume", "--pr", "PR-001", "--ci"], "resume_ci"),
                (
                    ["resume", "--pr", "PR-001", "--reconcile-base"],
                    "resume_base",
                ),
            )
            for flags, method in commands:
                with self.subTest(flags=flags), patch.object(
                    cli, "_repo_root", return_value=root,
                ), patch.object(
                    cli, "state_directory", return_value=state,
                ), patch.object(cli, "DefaultOrchestrator") as controller:
                    getattr(controller.return_value, method).return_value = 0
                    self.assertEqual(0, cli.main([
                        flags[0], "--conf", str(config), "-r", str(SAMPLE),
                        "-g", str(guide), *flags[1:],
                    ]))
                    supplied = controller.call_args.kwargs["fixture_runtime"]
                    self.assertIsInstance(supplied, FixtureRuntime)
                    self.assertEqual(supplied.manager.store.state_dir, state.resolve())
                    self.assertEqual(
                        supplied.manager.registry.names(),
                        ("external", "podman-compose"),
                    )

    def test_public_fixture_free_run_with_unused_declarations_has_no_provider_effects(self):
        from codegrinder.fixture_lifecycle import FixtureManager
        from codegrinder.fixture_podman import PodmanComposeFixtureProvider
        import contextlib as _contextlib

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            (repo / ".git").mkdir()
            guide = root / "guide.md"
            guide.write_text("Guide")
            roadmap = root / "roadmap.md"
            roadmap.write_text(SAMPLE.read_text())
            config = root / "grind.toml"
            config.write_text(
                "[fixtures.unused]\n"
                'provider = "podman-compose"\n'
                "startup_timeout_seconds = 60\n"
                "[fixtures.unused.settings]\n"
                'compose_file = "fixtures/rustfs/compose.yaml"\n'
                'service = "rustfs"\n'
                "[fixtures.unused.settings.ports]\n"
                "RUSTFS_PORT = 9000\n"
                "RUSTFS_CONSOLE_PORT = 9001\n"
                "[fixtures.unused.settings.generated_env]\n"
                'RUSTFS_ACCESS_KEY = "access-key"\n'
                'RUSTFS_SECRET_KEY = "random-secret"\n'
                "[fixtures.unused.readiness]\n"
                'type = "s3"\n'
                "endpoint = \"${endpoint.RUSTFS_PORT}\"\n"
                'region = "us-east-1"\n'
                'access_key = "${generated.RUSTFS_ACCESS_KEY}"\n'
                'secret_key = "${generated.RUSTFS_SECRET_KEY}"\n'
                "[fixtures.unused.exports]\n"
                'RUSTFS_ENDPOINT = "${endpoint.RUSTFS_PORT}"\n'
                'RUSTFS_REGION = "us-east-1"\n'
                'RUSTFS_BUCKET = "${namespace}"\n'
                'RUSTFS_ACCESS_KEY = "${generated.RUSTFS_ACCESS_KEY}"\n'
                'RUSTFS_SECRET_KEY = "${generated.RUSTFS_SECRET_KEY}"\n',
            )
            state = root / "state"
            provider_calls = []

            def forbidden(*args, **kwargs):
                provider_calls.append("called")
                raise AssertionError("unused fixture provider was invoked")

            def advance_stage(self, pr, wt, branch, stage):
                if stage == "PLAN":
                    self.transition(pr["id"], "DONE", "qualified")
                return True

            with (
                patch.object(cli, "_repo_root", return_value=repo),
                patch.object(cli, "state_directory", return_value=state),
                patch.object(cli, "AuthenticationMonitor", lambda *_: None),
                patch.object(FixtureManager, "prepare_v2", forbidden),
                patch.object(PodmanComposeFixtureProvider, "provision", forbidden),
                patch.object(PodmanComposeFixtureProvider, "await_ready", forbidden),
                patch.object(PodmanComposeFixtureProvider, "destroy", forbidden),
                patch.object(PodmanComposeFixtureProvider, "inspect", forbidden),
                patch.object(engine.DefaultOrchestrator, "preflight", lambda self: None),
                patch.object(
                    engine.DefaultOrchestrator, "prepare",
                    lambda self, pid: (repo, "branch"),
                ),
                patch.object(
                    engine.DefaultOrchestrator, "_capture_baseline",
                    lambda self, pid, wt: None,
                ),
                patch.object(engine.DefaultOrchestrator, "_advance_stage", advance_stage),
                _contextlib.redirect_stdout(io.StringIO()),
                _contextlib.redirect_stderr(io.StringIO()),
            ):
                self.assertEqual(0, cli.main([
                    "run", "--pr", "PR-001", "--conf", str(config),
                    "-r", str(roadmap), "-g", str(guide),
                ]))
            self.assertEqual(provider_calls, [])
            self.assertFalse((state / "fixtures").exists())
            saved = json.loads((state / "state.json").read_text(encoding="utf-8"))
            entry = saved["prs"]["PR-001"]
            self.assertEqual(entry["stage"], "DONE")
            self.assertNotIn("fixture_selection", entry)
            self.assertNotIn("fixture_operation", entry.get("execution", {}))


if __name__ == "__main__":
    unittest.main()
