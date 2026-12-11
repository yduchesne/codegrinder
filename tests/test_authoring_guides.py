"""Guide discovery, exclusivity, immutable assembly and initialization regression tests."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from codegrinder.authoring_guides import (
    AuthoringGuideError, GUIDE_FILENAME, MAX_GUIDE_BYTES, resolve_authoring_guide,
)
from codegrinder.engine import DefaultOrchestrator, StopWorkflow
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

    def worker(self, guide=None):
        worker = DefaultOrchestrator(WorkflowContext(
            repo=self.project, roadmap=SAMPLE, state_dir=self.state, guide=guide,
            prompt_directory=self.primary,
        ))
        self.addCleanup(worker.logs.close)
        return worker

    def test_plain_restart_recovers_legacy_external_guide_and_explain_is_read_only(self):
        self.put(self.primary, b"# Newly installed guide")
        original = self.root / "codegrinder-original-guide.md"
        original.write_text("# Original guide")
        first = self.worker(original)
        first.state.pop("guide_explicit")
        first.state["prs"]["PR-001"] = {"stage": "STOPPED"}
        first.save()
        before = first.state_file.read_bytes()
        config = load_config(cwd=self.project)
        for categories in (None, ["prompts"]):
            result = explain(config, repo=self.project, state_dir=self.state, roadmap=SAMPLE,
                             categories=categories, details=True)
            self.assertIn("verified saved explicit guide", result)
            self.assertIn(str(original), result)
            self.assertIn(first.guide_hash, result)
        self.assertEqual(before, first.state_file.read_bytes())
        self.assertEqual([first.guide_snapshot], list((self.state / "guide-inputs").iterdir()))
        self.assertEqual(b"# Original guide", first.guide_snapshot.read_bytes())
        for _ in range(2):
            restarted = self.worker()
            self.assertEqual(original, restarted.guide)
            self.assertEqual(first.guide_hash, restarted.guide_hash)
            self.assertEqual(first.state["prs"], restarted.state["prs"])
            self.assertEqual(first.state["guide_sources"], restarted.state["guide_sources"])
            self.assertTrue(restarted.state["guide_explicit"])

    def test_matching_automatic_guide_and_explicit_paths_take_precedence(self):
        original = self.root / "original.md"
        original.write_text("# Original")
        self.worker(original)
        wrong = self.project / "different.md"
        wrong.write_text("# Other")
        conf = self.project / "grind.toml"
        conf.write_text('[plan.guide]\npath="different.md"\n')
        result = explain(load_config(conf, cwd=self.project), repo=self.project, state_dir=self.state,
                         roadmap=SAMPLE)
        self.assertIn("Authoring guide fingerprint: CHANGED", result)
        self.assertIn("Input consistency: MATCH", result)
        self.assertNotIn("verified saved explicit guide", result)
        # A valid explicit path switches the source and pins the new bytes.
        switched = self.worker(wrong)
        self.assertEqual(wrong, switched.guide)
        self.assertEqual(b"# Other", switched.guide_snapshot.read_bytes())
        self.assertEqual(str(original), switched.state["guide_input_history"][-1]["from"]["sources"][0]["path"])
        self.assertEqual(str(wrong), switched.state["guide_input_history"][-1]["to"]["sources"][0]["path"])
        original.unlink()
        self.assertEqual(self.put(self.primary, b"# Other"), self.worker().guide)

    def test_legacy_automatic_guides_are_never_reclassified_as_explicit(self):
        self.put(self.package, b"# Old")
        self.put(self.primary, b"# New")
        checkpoint = {"guide_lookup": "first", "guide_sources": [
            {"path": str(self.package / GUIDE_FILENAME)}], "guide_sha256": "different"}
        self.assertEqual(b"# New", resolve_authoring_guide(
            None, roots=self.roots, lookup="first", checkpoint=checkpoint,
        ).data)
        with patch.object(prompt_templates, "PROMPT_ROOT", self.package):
            (self.primary / GUIDE_FILENAME).unlink()
            first = self.worker()
            first.state.pop("guide_explicit")
            first.save()
            self.put(self.primary, b"# New")
            restarted = self.worker()
            self.assertEqual("# New", restarted.guide_text)
            self.assertFalse(restarted.state["guide_explicit"])
            self.assertEqual(1, len(restarted.state["guide_input_history"]))

    def test_saved_explicit_source_rejects_changed_missing_and_symlinked_files(self):
        self.put(self.primary, b"# Automatic")
        folder = self.root / "original"
        original = self.put(folder, b"# Original")
        worker = self.worker(original)
        self.assertEqual(original, self.worker().guide)  # explicit despite standard basename
        before = worker.state_file.read_bytes()
        original.write_text("# Changed")
        with self.assertRaisesRegex(StopWorkflow, "GUIDE_CHANGED"):
            self.worker()
        original.unlink()
        with self.assertRaisesRegex(StopWorkflow, "GUIDE_CHANGED"):
            self.worker()
        other = self.put(self.root / "other", b"# Original")
        original.symlink_to(other)
        with self.assertRaisesRegex(StopWorkflow, "GUIDE_CHANGED"):
            self.worker()
        original.unlink()
        folder.rmdir()
        folder.symlink_to(other.parent)
        with self.assertRaisesRegex(StopWorkflow, "GUIDE_CHANGED"):
            self.worker()
        self.assertEqual(before, worker.state_file.read_bytes())
        self.assertEqual(other, self.worker(other).guide)

    def test_saved_guide_requires_single_consistent_source_and_effective_pin(self):
        guide = self.root / "original.md"
        guide.write_text("# Original")
        worker = self.worker(guide)
        before = worker.state_file.read_bytes()
        for changes in ({"guide_lookup": "cumulative"}, {"guide_sources": []},
                        {"guide_explicit": 1}, {"guide_sha256": "0" * 64}):
            with self.subTest(changes=changes):
                bad = dict(json.loads(before), **changes)
                with self.assertRaisesRegex(AuthoringGuideError, "GUIDE_CHANGED"):
                    resolve_authoring_guide(None, roots=self.roots, lookup="first", checkpoint=bad)
        for changes in ({"role": "other"}, {"size_bytes": True}, {"path": "relative.md"},
                        {"path": str(self.root / ".." / guide.name)}, {"size_bytes": 1}):
            with self.subTest(changes=changes):
                bad = json.loads(before)
                bad["guide_sources"][0].update(changes)
                with self.assertRaisesRegex(AuthoringGuideError, "GUIDE_CHANGED"):
                    resolve_authoring_guide(None, roots=self.roots, lookup="first", checkpoint=bad)
        self.assertEqual(guide, resolve_authoring_guide(
            None, roots=self.roots, lookup="first", checkpoint=worker.state,
        ).sources[0].path)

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
            updated = DefaultOrchestrator(context)
            self.addCleanup(updated.logs.close)
            self.assertEqual(original, worker.guide.read_bytes())
            self.assertIn("# Changed package", updated.guide_text)
            self.assertNotEqual(worker.guide, updated.guide)
            self.assertEqual(updated.guide_snapshot, updated.guide)
            history = updated.state["guide_input_history"]
            self.assertEqual(worker.guide_hash, history[-1]["from"]["sha256"])
            self.assertEqual(updated.guide_hash, history[-1]["to"]["sha256"])

    def test_legacy_checkpoint_reconciles_without_reconstructing_old_guide(self):
        original = self.root / "original.md"
        original.write_text("# Previous")
        first = self.worker(original)
        old_digest = first.guide_hash
        # Emulate a checkpoint from before guide reconciliation. Old attempt
        # manifests remain authoritative; the old effective bytes may be gone.
        first.state.pop("guide_snapshot")
        first.state.pop("guide_input_history")
        for revision in first.state["configuration_revisions"]:
            revision.pop("authoring_guide")
        old_revisions = json.loads(json.dumps(first.state["configuration_revisions"]))
        first.guide_snapshot.unlink()
        first.save()
        original.write_text("# Current")
        restarted = self.worker(original)
        self.assertEqual(old_revisions, restarted.state["configuration_revisions"][:-1])
        history = restarted.state["guide_input_history"]
        self.assertEqual(old_digest, history[0]["from"]["sha256"])
        self.assertIsNone(history[0]["from"]["snapshot"])
        self.assertFalse(first.guide_snapshot.exists())
        self.assertEqual(b"# Current", restarted.guide_snapshot.read_bytes())
        self.assertEqual(restarted.state["configuration_revisions"],
                         self.worker(original).state["configuration_revisions"])
        self.assertEqual(history, self.worker(original).state["guide_input_history"])

    def test_identical_bytes_new_explicit_path_records_provenance_change(self):
        original = self.root / "original.md"
        other = self.project / "guide.md"
        for path in (original, other):
            path.write_text("# Shared guide")
        first = self.worker(original)
        again = self.worker(other)
        self.assertEqual(first.guide_hash, again.guide_hash)
        self.assertEqual(first.guide_snapshot, again.guide_snapshot)
        self.assertEqual(1, len(again.state["guide_input_history"]))
        self.assertNotEqual(first.configuration_revision, again.configuration_revision)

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
