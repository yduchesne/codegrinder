"""Read-only bounded inventory tests, including hostile filesystem entries."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from codegrinder import diagnostic_state


class TestStateInventory(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.state = self.root / "state"
        self.state.mkdir()
        self.outside = self.root / "outside"
        self.outside.mkdir()
        (self.outside / "private-file").write_text("PRIVATE CONTENT")

    def write(self, path, data):
        file = self.state / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(data, encoding="utf-8")
        return file

    def describe(self, details=True):
        return "\n".join(diagnostic_state.describe_state_inventory(self.state, details=details))

    def test_expected_and_observed_paths_and_metadata(self):
        state_file = self.write("state.json", json.dumps({"prs": {}}))
        self.write("artifacts/PR-001/plan.md", "SECRET PLAN")
        self.write("inputs/PR-001/attempt.prompt.md", "SECRET PROMPT")
        self.write("logs/_run/agent.log", "SECRET LOG")
        self.write("worktrees/PR-001/src/private-source.py", "SECRET SOURCE")
        self.write("unexpected/deep/secret", "SECRET UNKNOWN")
        record = {"id": "PR-001-00000001", "pr_id": "PR-001", "stage": "CODE", "status": "RUNNING",
                  "recovery": {"decision": "MANUAL_REQUIRED", "reason": "RECOVERY_TEST: PRIVATE REASON"},
                  "result": {"stdout": "SECRET RESULT"}}
        journal = self.write("attempts/PR-001/PR-001-00000001.json", json.dumps(record))
        before = {file: (file.read_bytes(), file.stat().st_mtime_ns) for file in (state_file, journal)}
        summary = self.describe(details=False)
        self.assertIn("artifacts: DIRECTORY (present)", summary)
        self.assertIn("runner.lock: MISSING (expected file)", summary)
        self.assertNotIn("plan.md:", summary)
        detail = self.describe()
        self.assertIn("plan.md: FILE (present), 11 bytes", detail)
        self.assertIn("attempt.prompt.md:", detail)
        self.assertIn("agent.log:", detail)
        self.assertIn("PR-001-00000001.json:", detail)
        self.assertIn("Journal: stage=CODE status=RUNNING recovery=MANUAL_REQUIRED reason=RECOVERY_TEST", detail)
        self.assertIn("unexpected: DIRECTORY (present), unexpected path", detail)
        for absent in ("private-source.py", "deep:", "SECRET", "PRIVATE REASON"):
            self.assertNotIn(absent, detail)
        for file, expected in before.items():
            self.assertEqual(expected, (file.read_bytes(), file.stat().st_mtime_ns))

    def test_symlinks_and_special_files_are_not_read(self):
        (self.state / "artifacts").symlink_to(self.outside, target_is_directory=True)
        (self.state / "state.json").symlink_to(self.outside / "private-file")
        attempts = self.state / "attempts/PR-001"
        attempts.mkdir(parents=True)
        (attempts / "PR-001-00000001.json").symlink_to(self.outside / "private-file")
        os.mkfifo(attempts / "PR-001-00000002.json")
        self.assertIn("INVALID", diagnostic_state._read_state(self.state)[1])
        output = self.describe()
        self.assertIn("artifacts: SYMLINK (not followed)", output)
        self.assertIn("state.json: SYMLINK (not followed)", output)
        self.assertIn("PR-001-00000001.json: SYMLINK (not followed)", output)
        self.assertIn("SPECIAL FILE", output)
        self.assertNotIn("PRIVATE CONTENT", output)
        self.assertNotIn("private-file", output)
        linked = self.root / "linked-state"
        linked.symlink_to(self.outside, target_is_directory=True)
        self.assertIn("INVALID", diagnostic_state._read_state(linked)[1])
        self.assertIn("Directory: INVALID", "\n".join(diagnostic_state.describe_state_inventory(linked, details=True)))

    def test_missing_empty_and_oversized_state(self):
        self.assertEqual("NOT_STARTED", diagnostic_state._read_state(self.state)[1])
        path = self.write("state.json", "")
        self.assertIn("INVALID", diagnostic_state._read_state(self.state)[1])
        path.write_text(json.dumps({"prs": {"PR-001": {"stage": "PLAN"}}}))
        self.assertEqual("PRESENT", diagnostic_state._read_state(self.state)[1])
        with patch.object(diagnostic_state, "MAX_STATE_BYTES", 1):
            self.assertIn("INVALID", diagnostic_state._read_state(self.state)[1])
        self.assertIn("N/A", diagnostic_state._read_state(None)[1])
        missing = self.root / "missing"
        result = "\n".join(diagnostic_state.describe_state_inventory(missing, details=False))
        self.assertIn("Directory: MISSING", result)
        self.assertFalse(missing.exists())

    def test_invalid_journal_and_inventory_limits(self):
        self.write("attempts/PR-001/PR-001-00000001.json", "not-json")
        self.write("attempts/PR-001/PR-001-00000002.json", json.dumps({
            "id": "PR-999-00000002", "pr_id": "PR-999", "stage": "CODE", "status": "RUNNING",
        }))
        self.assertEqual(2, self.describe().count("Journal: INVALID"))
        with patch.object(diagnostic_state, "MAX_JOURNAL_BYTES", 1):
            self.assertEqual(2, self.describe().count("Journal: INVALID"))
        with patch.object(diagnostic_state, "MAX_DIRECTORY_ENTRIES", 1):
            self.assertIn("TRUNCATED (directory exceeds 1 entries)", self.describe())
        with patch.object(diagnostic_state, "MAX_INVENTORY_ENTRIES", 1):
            self.assertIn("TRUNCATED (inventory limit 1 entries reached)", self.describe())


if __name__ == "__main__":
    unittest.main()
