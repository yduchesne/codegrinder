"""Regression tests for immutable prompt and inter-step artifact evidence."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import patch

from codegrinder import engine
from codegrinder.prompt_artifacts import (
    MAX_INPUT_BYTES, PromptArtifactError, fingerprint, json_bytes,
    persist_prompt, read_pinned, read_snapshot, source_entry, utf8,
    valid_fingerprint, validate_prompt_input, verified_prompt, write_once,
)


class TestPromptArtifacts(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.directory = self.root / "inputs"
        self.attempt = "PR-001-00000001"

    def persist(self, prompt="A detailed implementation plan — café."):
        guide = self.root / "guide.md"
        guide.write_bytes(b"frozen guide")
        return persist_prompt(
            self.directory, attempt_id=self.attempt, pr_id="PR-001",
            stage="CODE", phase="code", adapter={"adapter": "pi", "model": "test"},
            prompt=prompt, sources=[source_entry("authoring_guide", guide, b"frozen guide")],
            baseline={"head": "abc123"},
        )

    def validate(self, item, **kwargs):
        fields = {"attempt_id": self.attempt, "pr_id": "PR-001", "stage": "CODE"}
        fields.update(kwargs)
        return validate_prompt_input(self.directory, raw=asdict(item), **fields)

    def test_roundtrip_manifest_exact_bytes_and_permissions(self):
        prompt = "αβγ\nLarge plan.\n" * 20000
        item = self.persist(prompt)
        self.assertEqual(prompt, verified_prompt(prompt, item))
        self.assertEqual(item, self.validate(item))
        self.assertEqual(fingerprint(prompt.encode("utf-8")), item.prompt_pin())
        self.assertEqual(self.persist(prompt), item)
        manifest = json.loads(Path(item.manifest_path).read_bytes())
        self.assertEqual("utf-8", manifest["encoding"])
        self.assertEqual({"adapter": "pi", "model": "test"}, manifest["adapter"])
        self.assertEqual({"head": "abc123"}, manifest["worktree_baseline"])
        self.assertEqual("authoring_guide", manifest["sources"][0]["role"])
        self.assertEqual(0o700, self.directory.stat().st_mode & 0o777)
        for path in (item.path, item.manifest_path):
            self.assertEqual(0o600, Path(path).stat().st_mode & 0o777)
        self.assertEqual("direct caller", verified_prompt("direct caller", None))
        with self.assertRaisesRegex(PromptArtifactError, "PROMPT_PAYLOAD_MISMATCH"):
            verified_prompt("different payload", item)
        with self.assertRaisesRegex(PromptArtifactError, "PROMPT_MANIFEST_IDENTITY_MISMATCH"):
            self.validate(item, stage="REVIEW")
        with self.assertRaisesRegex(PromptArtifactError, "PROMPT_ARTIFACT_PATH_MISMATCH"):
            self.validate(replace(item, path=str(self.root / "foreign.md")))

    def test_conflicts_tampering_and_missing_files_stop(self):
        item = self.persist()
        with self.assertRaisesRegex(PromptArtifactError, "PROMPT_ARTIFACT_DIGEST_MISMATCH"):
            self.persist("A changed implementation plan")
        Path(item.path).write_text("modified", encoding="utf-8")
        with self.assertRaisesRegex(PromptArtifactError, "PROMPT_ARTIFACT_DIGEST_MISMATCH"):
            self.validate(item)
        with self.assertRaisesRegex(PromptArtifactError, "PROMPT_ARTIFACT_DIGEST_MISMATCH"):
            verified_prompt("A detailed implementation plan — café.", item)
        Path(item.path).unlink()
        with self.assertRaisesRegex(PromptArtifactError, "PROMPT_ARTIFACT_UNREADABLE"):
            self.validate(item)

    def test_manifest_digest_and_invalid_json(self):
        item = self.persist()
        path = Path(item.manifest_path)
        path.write_bytes(b"{broken")
        with self.assertRaisesRegex(PromptArtifactError, "PROMPT_ARTIFACT_DIGEST_MISMATCH"):
            self.validate(item)
        pin = fingerprint(path.read_bytes())
        with self.assertRaisesRegex(PromptArtifactError, "PROMPT_MANIFEST_INVALID"):
            self.validate(replace(item, manifest_sha256=pin["sha256"], manifest_size_bytes=pin["size_bytes"]))
        with self.assertRaisesRegex(PromptArtifactError, "PROMPT_MANIFEST_INVALID"):
            validate_prompt_input(
                self.directory, attempt_id=self.attempt, pr_id="PR-001", stage="CODE", raw=None,
            )
        with self.assertRaisesRegex(PromptArtifactError, "PROMPT_ATTEMPT_ID_INVALID"):
            self.validate(item, attempt_id="../escape")

    def test_bounds_regular_file_and_permissions(self):
        path = self.directory / "plan.md"
        self.assertEqual(fingerprint(b"valid"), write_once(path, b"valid"))
        self.assertEqual(b"valid", read_pinned(path, fingerprint(b"valid")))
        self.assertFalse(valid_fingerprint({"sha256": "b" * 64, "size_bytes": True}))
        self.assertFalse(valid_fingerprint({"sha256": "b" * 64, "size_bytes": MAX_INPUT_BYTES + 1}))
        self.assertFalse(valid_fingerprint({"sha256": "bad", "size_bytes": 4}))
        with self.assertRaisesRegex(PromptArtifactError, "PROMPT_ARTIFACT_PIN_INVALID"):
            read_pinned(path, None)
        with self.assertRaisesRegex(PromptArtifactError, "PROMPT_ARTIFACT_TOO_LARGE"):
            read_snapshot(path, limit=2)
        with self.assertRaisesRegex(PromptArtifactError, "PROMPT_ARTIFACT_INVALID_SIZE"):
            write_once(self.directory / "empty.md", b"")
        with self.assertRaisesRegex(PromptArtifactError, "PROMPT_ARTIFACT_INVALID_SIZE"):
            verified_prompt("", None)
        with self.assertRaisesRegex(PromptArtifactError, "PROMPT_ARTIFACT_ENCODING_INVALID"):
            utf8(b"\xff")
        link = self.directory / "link.md"
        link.symlink_to(path)
        with self.assertRaisesRegex(PromptArtifactError, "PROMPT_ARTIFACT_UNREADABLE"):
            read_snapshot(link)
        fifo = self.directory / "fifo"
        os.mkfifo(fifo)
        with self.assertRaisesRegex(PromptArtifactError, "PROMPT_ARTIFACT_NOT_REGULAR"):
            read_snapshot(fifo)
        path.chmod(0o644)
        with self.assertRaisesRegex(PromptArtifactError, "PROMPT_ARTIFACT_PERMISSIONS_UNSAFE"):
            write_once(path, b"valid")
        self.directory.chmod(0o755)
        with self.assertRaisesRegex(PromptArtifactError, "PROMPT_ARTIFACT_DIRECTORY_UNSAFE"):
            write_once(self.directory / "other.md", b"valid")

    def test_invalid_adapter_identity(self):
        with self.assertRaisesRegex(PromptArtifactError, "PROMPT_ADAPTER_IDENTITY_INVALID"):
            persist_prompt(
                self.directory, attempt_id=self.attempt, pr_id="PR-001",
                stage="CODE", phase="code", adapter={}, prompt="test", sources=[], baseline=None,
            )

    def test_handoff_corruption_and_unpinned_legacy_refused_before_coding(self):
        repo = self.root / "repo"
        repo.mkdir()
        (repo / ".git").mkdir()
        roadmap = self.root / "roadmap.md"
        sample = Path(__file__).resolve().parents[1] / "examples" / "roadmap.v2.md"
        roadmap.write_bytes(sample.read_bytes())
        guide = self.root / "guide.md"
        guide.write_text("Guide", encoding="utf-8")
        controller = engine.Controller(repo, roadmap, self.root / "state", guide)
        self.addCleanup(controller.logs.close)
        pr = controller.config["prs"][0]
        pid = pr["id"]
        plan = controller.artifact(pid) / "plan.md"
        plan.write_bytes(b"legacy")
        with self.assertRaisesRegex(engine.StopWorkflow, "HANDOFF_UNPINNED"):
            controller.coding_prompt(pr, False)
        plan.unlink()
        controller._persist_handoff(pid, "plan.md", b"original plan")
        self.assertIn("original plan", controller.coding_prompt(pr, False))
        with self.assertRaisesRegex(engine.StopWorkflow, "HANDOFF_DIGEST_CONFLICT"):
            controller._persist_handoff(pid, "plan.md", b"new plan")
        plan.write_bytes(b"replaced plan")
        with self.assertRaisesRegex(PromptArtifactError, "PROMPT_ARTIFACT_DIGEST_MISMATCH"):
            controller.coding_prompt(pr, False)
        controller._persist_handoff(pid, "plan-fixup-1.md", b"corrective plan")
        controller._persist_handoff(pid, "feedback-1.json", json_bytes({"findings": ["original"]}))
        controller.entry(pid).update(active_plan="plan-fixup-1.md", active_feedback="feedback-1.json", fixups=1)
        self.assertIn("original", controller.coding_prompt(pr, True))
        (controller.artifact(pid) / "feedback-1.json").write_text('{"findings":["changed"]}', encoding="utf-8")
        with self.assertRaisesRegex(PromptArtifactError, "PROMPT_ARTIFACT_DIGEST_MISMATCH"):
            controller.coding_prompt(pr, True)
        with patch.object(controller, "_structured") as planner:
            with self.assertRaisesRegex(PromptArtifactError, "PROMPT_ARTIFACT_DIGEST_MISMATCH"):
                controller.replan(pr, repo)
            planner.assert_not_called()
        with self.assertRaisesRegex(engine.StopWorkflow, "HANDOFF_NAME_INVALID"):
            controller._persist_handoff(pid, "../escape", b"test")


if __name__ == "__main__":
    unittest.main()
