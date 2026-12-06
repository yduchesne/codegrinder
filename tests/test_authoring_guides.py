"""Guide discovery, exclusivity, immutable assembly and initialization regression tests."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from codegrinder.authoring_guides import (
    AuthoringGuideError, GUIDE_FILENAME, MAX_GUIDE_BYTES, resolve_authoring_guide,
)
from codegrinder.engine import StopWorkflow
from codegrinder.interfaces import WorkflowContext
from codegrinder.prompt_templates import prompt_search_roots
from codegrinder import prompt_templates
from codegrinder.diagnostics import explain
from codegrinder.config import load_config


SAMPLE = Path(__file__).resolve().parents[1] / "examples/roadmap.v2.md"


class TestAuthoringGuides(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.project = self.root / "project"
        self.project.mkdir()
        (self.project / ".git").mkdir()
        self.state = self.root / "state"
        self.package = self.root / "package"
        self.primary = self.project / ".codegrinder/prompts"
        self.roots = (self.primary, self.state / "prompts", self.package)

    def put(self, root, content):
        root.mkdir(parents=True, exist_ok=True)
        path = root / GUIDE_FILENAME
        path.write_bytes(content)
        return path

    def resolve(self, lookup="first", explicit=None):
        return resolve_authoring_guide(explicit, roots=self.roots, lookup=lookup)

    def test_first_uses_first_existing_guide_and_ignores_later_invalid_candidates(self):
        package = self.put(self.package, b"# Package")
        self.assertEqual(package, self.resolve().sources[0].path)
        workflow = self.put(self.roots[1], b"# Workflow")
        self.assertEqual(workflow, self.resolve().sources[0].path)
        project = self.put(self.primary, b"# Project")
        package.unlink()
        package.mkdir()
        guide = self.resolve()
        self.assertEqual(project, guide.sources[0].path)
        self.assertEqual(b"# Project", guide.data)
        self.assertEqual(project, guide.effective_path(self.state))
        self.assertEqual(project, guide.materialize(self.state))

    def test_cumulative_includes_every_guide_in_priority_order(self):
        paths = [self.put(root, content) for root, content in zip(
            self.roots, (b"# Project", b"# Workflow", b"# Package"),
        )]
        guide = self.resolve("cumulative")
        self.assertEqual(paths, [source.path for source in guide.sources])
        self.assertLess(guide.text.index("# Project"), guide.text.index("# Workflow"))
        self.assertLess(guide.text.index("# Workflow"), guide.text.index("# Package"))
        path = guide.effective_path(self.state)
        self.assertFalse(path.exists())
        self.assertEqual(path, guide.materialize(self.state))
        self.assertEqual(guide.data, path.read_bytes())
        before = path.stat().st_mtime_ns
        self.assertEqual(path, guide.materialize(self.state))
        self.assertEqual(before, path.stat().st_mtime_ns)
        self.assertEqual(0o600, path.stat().st_mode & 0o777)
        self.assertEqual(paths, [Path(entry["path"]) for entry in guide.manifest()])

    def test_explicit_is_exclusive_even_when_cumulative_and_other_roots_invalid(self):
        explicit = self.root / "chosen.md"
        explicit.write_bytes(b"# Chosen")
        self.primary.parent.mkdir(parents=True)
        self.primary.write_bytes(b"invalid root")
        guide = self.resolve("cumulative", explicit)
        self.assertTrue(guide.explicit)
        self.assertEqual("first", guide.mode)
        self.assertEqual(b"# Chosen", guide.data)
        with self.assertRaisesRegex(AuthoringGuideError, "GUIDE_MISSING"):
            self.resolve("cumulative", self.root / "missing.md")

    def test_missing_and_invalid_candidates_fail_closed(self):
        with self.assertRaisesRegex(AuthoringGuideError, "GUIDE_MISSING"):
            self.resolve()
        self.put(self.package, b"# Valid fallback")
        for content, code in ((b" \n", "GUIDE_EMPTY"), (b"\xff", "GUIDE_INVALID"),
                              (b"x" * (MAX_GUIDE_BYTES + 1), "GUIDE_INVALID")):
            self.put(self.primary, content)
            with self.subTest(code=code), self.assertRaisesRegex(AuthoringGuideError, code):
                self.resolve()
        path = self.primary / GUIDE_FILENAME
        path.unlink()
        path.symlink_to(self.package / GUIDE_FILENAME)
        with self.assertRaisesRegex(AuthoringGuideError, "GUIDE_INVALID"):
            self.resolve()
        path.unlink()
        path.mkdir()
        with self.assertRaisesRegex(AuthoringGuideError, "GUIDE_INVALID"):
            self.resolve()

    def test_cumulative_deduplicates_same_root_not_distinct_guides(self):
        self.put(self.primary, b"identical")
        self.put(self.package, b"identical")
        guide = resolve_authoring_guide(None, roots=(self.primary, self.primary, self.package),
                                        lookup="cumulative")
        self.assertEqual(2, len(guide.sources))
        self.assertEqual(2, guide.text.count("identical"))

    def test_engine_pins_guide_and_includes_sources_and_effective_path(self):
        self.put(self.primary, b"# Project rules")
        self.put(self.package, b"# Package rules")
        with patch.object(prompt_templates, "PROMPT_ROOT", self.package):
            context = WorkflowContext(
                repo=self.project, roadmap=SAMPLE, state_dir=self.state, guide=None,
                prompt_directory=self.primary, prompt_lookup="cumulative",
            )
            from codegrinder.engine import DefaultOrchestrator
            worker = DefaultOrchestrator(context)
            self.addCleanup(worker.logs.close)
            self.assertIn("# Project rules", worker.guide_text)
            self.assertIn("# Package rules", worker.guide_text)
            self.assertEqual(worker.guide_hash, worker.state["guide_sha256"])
            self.assertTrue(worker.guide.is_file())
            self.assertEqual(["roadmap", "authoring_guide", "authoring_guide", "effective_authoring_guide"],
                             [item["role"] for item in worker.workflow_sources])
            self.assertEqual(2, len(worker.state["guide_sources"]))
            self.assertEqual("cumulative", worker.state["guide_lookup"])
            original = worker.guide.read_bytes()
            self.put(self.package, b"# Changed package")
            with self.assertRaisesRegex(StopWorkflow, "GUIDE_CHANGED"):
                DefaultOrchestrator(context)
            self.assertEqual(original, worker.guide.read_bytes())

    def test_explain_resolves_without_materializing_composite(self):
        self.put(self.primary, b"# Local")
        self.put(self.package, b"# Package")
        conf = self.project / "grind.toml"
        conf.write_text('[prompts]\nlookup = "cumulative"\n')
        config = load_config(conf, cwd=self.project)
        with patch.object(prompt_templates, "PROMPT_ROOT", self.package):
            roots = prompt_search_roots(config.prompt_directory, self.state)
            selected = resolve_authoring_guide(None, roots=roots, lookup=config.prompt_lookup)
            result = explain(config, repo=self.project, state_dir=self.state, roadmap=SAMPLE,
                             categories=['prompts'], details=True)
        self.assertIn("Authoring guide lookup: cumulative (automatic)", result)
        self.assertIn(str(selected.effective_path(self.state)), result)
        self.assertIn(selected.sha256, result)
        self.assertFalse(self.state.exists())

    def test_default_packaged_guide_is_generic(self):
        guide = (prompt_templates.PROMPT_ROOT / GUIDE_FILENAME).read_text(encoding="utf-8")
        self.assertIn("Preauthorized Architectural Decisions and Exception-Handling Matrix", guide)
        self.assertIn("Cost-aware verification scheduling", guide)
        self.assertIn("## Decision Matrix", guide)
        self.assertIn("## Four decision categories", guide)
        self.assertIn("| **CONTINUE** |", guide)
        self.assertIn("### Termination admission and interrupted execution", guide)
        self.assertIn("A checkpoint is a persistence boundary, not an execution boundary", guide)
        self.assertIn("The negative readiness decision applies to the terminal gate, not to the execution session", guide)
        self.assertIn("All agent-owned authorized work", guide)
        self.assertIn("mandatory REPLAN", guide)
        for term in ("Quervant", "RustFS", "Lucene", "Tantivy", "QA_EXECUTION_POLICY.md"):
            self.assertNotIn(term, guide)


if __name__ == "__main__":
    unittest.main()
