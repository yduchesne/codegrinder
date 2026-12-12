"""Non-destructive project initialization and versioned seed-file policy."""
from __future__ import annotations

import contextlib
import io
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from codegrinder import cli, initialization, prompt_templates
from codegrinder.config import load_config
from codegrinder.initialization import InitializationError, initialize_project


class TestInitialization(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def command(self, args, cwd):
        output = io.StringIO()
        error = io.StringIO()
        with (
            contextlib.chdir(cwd),
            patch.object(cli, "_repo_root", side_effect=AssertionError("no Git checkout needed")),
            patch.object(cli, "state_directory", side_effect=AssertionError("no workflow state")),
            patch.object(cli, "load_config", side_effect=AssertionError("do not read existing configuration")),
            patch.object(cli.subprocess, "run", side_effect=AssertionError("no external CLI")),
            patch.object(cli, "DefaultOrchestrator", side_effect=AssertionError("no orchestrator")),
            contextlib.redirect_stdout(output),
            contextlib.redirect_stderr(error),
        ):
            result = cli.main(args)
        return result, output.getvalue(), error.getvalue()

    def test_default_current_directory_and_packaged_bytes(self):
        target = self.root / "project"
        target.mkdir()
        code, output, error = self.command(["init"], target)
        self.assertEqual(0, code, error)
        self.assertIn(str(target), output)
        self.assertIn("CREATED: grind.toml", output)
        self.assertIn("CREATED: .codegrinder/prompts", output)
        self.assertIn("COPIED: .codegrinder/prompts/plan/general.prompt.txt", output)
        self.assertIn("Initialization successful.", output)
        self.assertEqual(initialization.DEFAULT_CONFIG_TEMPLATE.read_bytes(),
                         (target / "grind.toml").read_bytes())
        from codegrinder.authoring_guides import GUIDE_FILENAME
        guide = target / ".codegrinder/prompts" / GUIDE_FILENAME
        self.assertIn(f"COPIED: .codegrinder/prompts/{GUIDE_FILENAME}", output)
        self.assertEqual((prompt_templates.PROMPT_ROOT / GUIDE_FILENAME).read_bytes(), guide.read_bytes())
        self.assertEqual(0o600, guide.stat().st_mode & 0o777)
        package_file = prompt_templates.PROMPT_ROOT / "plan/general.prompt.txt"
        local_file = target / ".codegrinder/prompts/plan/general.prompt.txt"
        self.assertEqual(package_file.read_bytes(), local_file.read_bytes())
        replan_file = prompt_templates.PROMPT_ROOT / "plan/replan/general.prompt.txt"
        self.assertIn("COPIED: .codegrinder/prompts/plan/replan/general.prompt.txt", output)
        self.assertEqual(replan_file.read_bytes(),
                         (target / ".codegrinder/prompts/plan/replan/general.prompt.txt").read_bytes())
        review_file = prompt_templates.PROMPT_ROOT / "review/general.prompt.txt"
        self.assertIn("COPIED: .codegrinder/prompts/review/general.prompt.txt", output)
        self.assertEqual(review_file.read_bytes(),
                         (target / ".codegrinder/prompts/review/general.prompt.txt").read_bytes())
        self.assertEqual((prompt_templates.PROMPT_ROOT / "blocker/general.prompt.txt").read_bytes(),
                         (target / ".codegrinder/prompts/blocker/general.prompt.txt").read_bytes())
        self.assertEqual({"grind.toml", ".codegrinder"}, {p.name for p in target.iterdir()})
        self.assertFalse((target / ".codegrinder/prompts/plan/plan").exists())
        self.assertFalse((target / ".codegrinder/prompts/code").exists())
        self.assertEqual(0o600, local_file.stat().st_mode & 0o777)
        config = load_config(cwd=target)
        self.assertEqual("first", config.prompt_lookup)
        self.assertIsNone(config.roadmap_path)
        self.assertIsNone(config.guide_path)
        self.assertEqual(target / ".codegrinder/prompts", config.prompt_directory)

    def test_seeded_project_inputs_are_not_gitignored(self):
        # Use a disposable Git repository with the shipped ignore rules;
        # --no-index also detects exclusions for already tracked paths.
        repository = Path(__file__).resolve().parents[1]
        target = self.root / "versioned-project"
        initialize_project(target)
        (target / ".gitignore").write_bytes((repository / ".gitignore").read_bytes())
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)

        def git(*args):
            return subprocess.run(
                ["git", "-c", f"core.excludesFile={os.devnull}", *args],
                cwd=target, env=env, capture_output=True, text=True, check=False,
            )

        created = git("init", "--quiet", "--template=")
        self.assertEqual(0, created.returncode, created.stderr)
        prompt_root = target / ".codegrinder/prompts"
        seeds = ["grind.toml", *sorted(
            path.relative_to(target).as_posix()
            for path in prompt_root.rglob("*") if path.is_file()
        )]
        self.assertGreater(len(seeds), 1)
        visible = git("check-ignore", "--no-index", "--", *seeds)
        self.assertEqual(1, visible.returncode, visible.stdout + visible.stderr)
        staged = git("add", "--", *seeds)
        self.assertEqual(0, staged.returncode, staged.stderr)
        indexed = git("ls-files")
        self.assertEqual(0, indexed.returncode, indexed.stderr)
        self.assertEqual(set(seeds), set(indexed.stdout.splitlines()))

        # Preserve the existing protection for runtime output and secrets,
        # even inside the now-trackable project directory.
        private = ["codegrinder-state/state.json", ".local-state/state.json",
                   ".codegrinder/prompts/.env", ".codegrinder/prompts/private.key",
                   ".codegrinder/prompts/run.log"]
        ignored = git("check-ignore", "--no-index", "--", *private)
        self.assertEqual(0, ignored.returncode, ignored.stderr)
        self.assertEqual(set(private), set(ignored.stdout.splitlines()))

    def test_target_paths_and_idempotent_preservation(self):
        target = self.root / "nested" / "my project"
        code, output, error = self.command(["init", "--dir", "nested/my project"], self.root)
        self.assertEqual(0, code, error)
        self.assertIn(str(target), output)
        config = target / "grind.toml"
        plan = target / ".codegrinder/prompts/plan/general.prompt.txt"
        extra = plan.with_name("custom.prompt.txt")
        guide = plan.parent.parent / "pr_planning_authoring_guide.md"
        guide.write_bytes(b"# Custom guide\r\nProject-specific instructions.\r\n")
        replan = plan.parent / "replan/general.prompt.txt"
        replan.write_bytes(b"custom corrective planning prompt")
        config.write_bytes(b"arbitrary existing config, not parsed")
        plan.write_bytes(b"locally customized\n")
        extra.write_bytes(b"additional custom prompt")
        before = {path: (path.read_bytes(), path.stat().st_mtime_ns)
                  for path in (config, plan, extra, replan, guide)}
        code, output, error = self.command(["init", "--dir", str(target)], self.root)
        self.assertEqual(0, code, error)
        self.assertIn("PRESERVED: grind.toml", output)
        self.assertIn("PRESERVED: .codegrinder/prompts", output)
        self.assertIn("PRESERVED: .codegrinder/prompts/plan/general.prompt.txt", output)
        self.assertIn("PRESERVED: .codegrinder/prompts/plan/replan/general.prompt.txt", output)
        self.assertIn("PRESERVED: .codegrinder/prompts/pr_planning_authoring_guide.md", output)
        self.assertNotIn("COPIED:", output)
        for path, expected in before.items():
            self.assertEqual(expected, (path.read_bytes(), path.stat().st_mtime_ns))
        self.assertFalse((self.root / "grind.toml").exists())

    def test_upgrade_copies_only_missing_supported_templates(self):
        target = self.root / "project"
        package = self.root / "package"
        for rel, data in (
            ("pr_planning_authoring_guide.md", b"# New packaged guide\n"),
            ("plan/general.prompt.txt", b"new package version"),
            ("plan/replan/special.prompt.txt", b"<#\r\n# prompt-order: -2\r\n#>\r\nnon-ASCII: \xc3\xa9\r\n"),
            ("code/code_fixup/empty.prompt.txt", b""),
            ("review/review/review.prompt.txt", b"review"),
            ("plan/unrelated.txt", b"not a template"),
            ("plan/nested/ignored.prompt.txt", b"not supported"),
        ):
            path = package / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        (package / "plan/plan").mkdir()
        initialize_project(target)
        existing = target / ".codegrinder/prompts/plan/general.prompt.txt"
        existing.write_bytes(b"custom local")
        guide = target / ".codegrinder/prompts/pr_planning_authoring_guide.md"
        guide.unlink()  # Existing installation predates the packaged guide.
        with patch.object(prompt_templates, "PROMPT_ROOT", package):
            report = initialize_project(target)
        self.assertEqual(b"custom local", existing.read_bytes())
        for rel in ("pr_planning_authoring_guide.md", "plan/replan/special.prompt.txt", "code/code_fixup/empty.prompt.txt",
                    "review/review/review.prompt.txt"):
            self.assertEqual((package / rel).read_bytes(), (target / ".codegrinder/prompts" / rel).read_bytes())
            self.assertIn((Path(".codegrinder/prompts") / rel, "COPIED"), report.entries)
        for rel in ("plan/plan", "plan/unrelated.txt", "plan/nested"):
            self.assertFalse((target / ".codegrinder/prompts" / rel).exists())

    def test_init_preflight_refuses_symlink_components_and_file_conflicts(self):
        outside = self.root / "outside"
        outside.mkdir()
        for kind, rel in (
            ("link", ".codegrinder"), ("link", ".codegrinder/prompts"),
            ("link", ".codegrinder/prompts/plan"), ("link", "grind.toml"),
            ("link", ".codegrinder/prompts/plan/general.prompt.txt"),
            ("link", ".codegrinder/prompts/pr_planning_authoring_guide.md"),
            ("directory", ".codegrinder/prompts/pr_planning_authoring_guide.md"),
            ("directory", "grind.toml"), ("file", ".codegrinder/prompts"),
            ("directory", ".codegrinder/prompts/plan/general.prompt.txt"),
        ):
            with self.subTest(kind=kind, path=rel):
                target = Path(tempfile.mkdtemp(dir=self.root))
                path = target / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                if kind == "link":
                    path.symlink_to(outside)
                elif kind == "directory":
                    path.mkdir()
                else:
                    path.write_bytes(b"preserve")
                with self.assertRaisesRegex(InitializationError, "INIT_PATH_CONFLICT"):
                    initialize_project(target)
                if rel != "grind.toml":
                    self.assertFalse((target / "grind.toml").exists())
                self.assertEqual([], list(outside.iterdir()))
        link = self.root / "link"
        link.symlink_to(outside, target_is_directory=True)
        for target in (link, link / "child"):
            with self.assertRaisesRegex(InitializationError, "INIT_PATH_CONFLICT"):
                initialize_project(target)
        self.assertEqual([], list(outside.iterdir()))

    def test_invalid_packaged_resources_stop_before_writes(self):
        target = self.root / "target"
        with patch.object(initialization, "DEFAULT_CONFIG_TEMPLATE", self.root / "absent"):
            with self.assertRaisesRegex(InitializationError, "INIT_PACKAGE_RESOURCE_INVALID"):
                initialize_project(target)
        empty = self.root / "empty"
        empty.write_bytes(b"")
        with patch.object(initialization, "DEFAULT_CONFIG_TEMPLATE", empty):
            with self.assertRaisesRegex(InitializationError, "INIT_PACKAGE_CONFIG_EMPTY"):
                initialize_project(target)
        with patch.object(prompt_templates, "PROMPT_ROOT", self.root / "absent"):
            with self.assertRaisesRegex(InitializationError, "INIT_PACKAGE_PROMPTS_MISSING"):
                initialize_project(target)
        package = self.root / "packaged"
        (package / "plan").mkdir(parents=True)
        (package / "pr_planning_authoring_guide.md").write_bytes(b"# Generic guide")
        (package / "plan/general.prompt.txt").symlink_to(empty)
        with patch.object(prompt_templates, "PROMPT_ROOT", package):
            with self.assertRaisesRegex(InitializationError, "INIT_PACKAGE_RESOURCE_INVALID"):
                initialize_project(target)
        self.assertFalse(target.exists())

    def test_concurrent_regular_destination_wins_without_clobber(self):
        path = self.root / "grind.toml"

        def racing_link(src, dst, *, src_dir_fd, dst_dir_fd, follow_symlinks):
            fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=dst_dir_fd)
            with os.fdopen(fd, "wb") as writer:
                writer.write(b"racing custom file")
            raise FileExistsError(dst)

        with patch.object(initialization.os, "link", side_effect=racing_link):
            self.assertFalse(initialization._create_file(path, b"default"))
        self.assertEqual(b"racing custom file", path.read_bytes())
        self.assertEqual([path], list(self.root.iterdir()))

    def test_io_failure_is_explicit_and_retry_safe(self):
        target = self.root / "target"
        original = initialization._create_file

        def fail_prompt(path, data):
            if path.name.endswith(".prompt.txt"):
                raise OSError("simulated write failure")
            return original(path, data)

        with patch.object(initialization, "_create_file", side_effect=fail_prompt):
            with self.assertRaisesRegex(InitializationError, "INIT_IO_FAILED"):
                initialize_project(target)
        config = target / "grind.toml"
        self.assertTrue(config.is_file())
        config.write_bytes(b"new local config")
        initialize_project(target)
        self.assertEqual(b"new local config", config.read_bytes())
        self.assertTrue((target / ".codegrinder/prompts/plan/general.prompt.txt").is_file())

    def test_init_help_conf_rejection_and_error_exit(self):
        for args in (["--help"], ["init", "--help"]):
            with contextlib.redirect_stdout(io.StringIO()) as output, self.assertRaises(SystemExit) as exc:
                cli.parser().parse_args(args)
            self.assertEqual(0, exc.exception.code)
            self.assertIn("init" if args[0] == "--help" else "--dir", output.getvalue())
        code, output, error = self.command(["--conf", "alternate.toml", "init"], self.root)
        self.assertEqual(2, code)
        self.assertIn("INIT_CONF_UNSUPPORTED", error)
        self.assertFalse((self.root / "grind.toml").exists())
        (self.root / "grind.toml").mkdir()
        code, output, error = self.command(["init"], self.root)
        self.assertEqual(2, code)
        self.assertIn("INIT_PATH_CONFLICT", error)
        self.assertNotIn("Initialization successful", output)
        self.assertFalse((self.root / ".codegrinder").exists())
