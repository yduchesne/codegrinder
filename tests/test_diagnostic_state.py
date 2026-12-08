"""Read-only bounded inventory tests, including hostile filesystem entries."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from codegrinder import diagnostic_state
from codegrinder.prompt_artifacts import fingerprint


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

    def review_fixture(self, *, layout="current", verdict="CHANGES_REQUIRED",
                       structured=False, invalid_findings=False):
        pid, aid = "PR-001", "PR-001-00000007"
        outcome = {"PASS": "POSITIVE", "CHANGES_REQUIRED": "NEGATIVE", "STOP": "BLOCKED"}[verdict]
        result = {"stage": "REVIEW", "step": "review", "attempt_id": aid,
                  "execution_status": "SUCCEEDED", "functional_outcome": outcome, "verdict": verdict}
        record = {"id": aid, "pr_id": pid, "stage": "REVIEW", "status": "SUCCEEDED",
                  "step_result": result, "baseline": {"head": "a" * 40}}
        response = {"verdict": verdict, "summary": "Review summary\n\u001b[31m",
                    "plan_markdown": "PRIVATE CORRECTIVE PLAN" if verdict == "CHANGES_REQUIRED" else ""}
        if structured:
            response["findings"] = ([{
                "id": "F1", "severity": "high", "file": "src/private.py", "line": 1,
                "description": "PRIVATE FINDING", "required_fix": "PRIVATE FIX",
            }] if verdict != "PASS" else [])
            if verdict == "CHANGES_REQUIRED":
                response["plan_markdown"] = (
                    "## Scope\n" + "PRIVATE CORRECTIVE PLAN " * 20
                    + "\n## Steps\n## Tests\n## Decision Matrix\n## Stop Conditions"
                )
            if invalid_findings:
                response["findings"] = [{"description": "PRIVATE INVALID FINDING"}]
        data = json.dumps(response)
        if layout == "current":
            path = self.write(f"artifacts/{pid}/review-attempts/{aid}/response.json", data)
            record["structured_response"] = {"phase": "review-2", "pin": fingerprint(path.read_bytes())}
        elif layout == "decision":
            path = self.write(f"artifacts/{pid}/review-decisions/{aid}.json", data)
            record["review_observation"] = {"attempt_id": aid, "pin": fingerprint(path.read_bytes())}
        else:
            manifest = self.write(f"inputs/{pid}/{aid}.manifest.json", json.dumps({
                "pr_id": pid, "attempt_id": aid, "stage": "REVIEW", "phase": "review-2",
            }))
            pin = fingerprint(manifest.read_bytes())
            record["prompt_input"] = {"manifest_sha256": pin["sha256"], "manifest_size_bytes": pin["size_bytes"]}
            prefix = f"artifacts/{pid}/review-attempts/{aid}" if layout == "attempt" else f"artifacts/{pid}"
            path = self.write(prefix + "/review-2.json", data)
        self.write(f"attempts/{pid}/{aid}.json", json.dumps(record))
        entry = {"stage": "WAIT_CI", "step_results": [
            {"stage": "REVIEW", "step": "review", "execution_status": "SUCCEEDED", "functional_outcome": "POSITIVE",
             "verdict": "PASS", "attempt_id": pid + "-00000001"},
            result, {"stage": "WAIT_CI", "step": "wait_ci", "execution_status": "SUCCEEDED",
                     "functional_outcome": "PENDING", "verdict": "CI_PENDING"},
        ]}
        return pid, entry, path

    def test_review_details_current_and_legacy_layouts(self):
        for layout, verdict, expected in (
            ("current", "CHANGES_REQUIRED", "attempt-pinned"),
            ("decision", "PASS", "attempt-pinned decision"),
            ("attempt", "STOP", "legacy attempt file; unpinned"),
            ("flat", "CHANGES_REQUIRED", "legacy phase file; unpinned, may have been replaced"),
        ):
            with self.subTest(layout=layout):
                pid, entry, path = self.review_fixture(layout=layout, verdict=verdict)
                before = path.read_bytes()
                output = "\n".join(diagnostic_state.review_response_details(self.state, pid, entry))
                self.assertIn("Last review verdict: " + verdict, output)
                self.assertIn("Last review summary: Review summary", output)
                self.assertIn(str(path), output)
                self.assertIn(expected, output)
                self.assertNotIn("PRIVATE CORRECTIVE PLAN", output)
                self.assertNotIn("\x1b", output)
                self.assertEqual(before, path.read_bytes())
                path.unlink()

    def test_review_details_accept_structured_responses_without_exposing_findings(self):
        for layout, verdict in (("current", "STOP"), ("decision", "PASS"), ("decision", "CHANGES_REQUIRED")):
            with self.subTest(layout=layout, verdict=verdict):
                pid, entry, path = self.review_fixture(layout=layout, verdict=verdict, structured=True)
                before = path.read_bytes()
                output = "\n".join(diagnostic_state.review_response_details(self.state, pid, entry))
                self.assertIn("Last review verdict: " + verdict, output)
                self.assertIn("Last review summary: Review summary", output)
                self.assertIn(str(path), output)
                self.assertNotIn("PRIVATE", output)
                self.assertEqual(before, path.read_bytes())
                path.unlink()

    def test_review_details_refuse_invalid_structured_findings_even_when_pinned(self):
        pid, entry, _ = self.review_fixture(structured=True, invalid_findings=True)
        output = "\n".join(diagnostic_state.review_response_details(self.state, pid, entry))
        self.assertIn("Last review summary: unavailable", output)
        self.assertNotIn("PRIVATE", output)

    def test_review_details_refuse_tampered_missing_or_symlinked_response(self):
        pid, entry, path = self.review_fixture()
        path.write_text("modified")
        for mode in ("tampered", "missing", "symlink"):
            with self.subTest(mode=mode):
                if mode == "missing":
                    path.unlink()
                elif mode == "symlink":
                    path.symlink_to(self.outside / "private-file")
                output = "\n".join(diagnostic_state.review_response_details(self.state, pid, entry))
                self.assertIn("Last review verdict: CHANGES_REQUIRED", output)
                self.assertIn("Last review summary: unavailable", output)
                self.assertNotIn("PRIVATE CONTENT", output)
        self.assertIn("no recorded reviewer verdict", "\n".join(
            diagnostic_state.review_response_details(self.state, pid, {})))

    def test_review_details_refuse_parent_symlink_and_invalid_override(self):
        pid, entry, path = self.review_fixture()
        parent = path.parent
        moved = self.outside / "review"
        parent.rename(moved)
        parent.symlink_to(moved, target_is_directory=True)
        output = "\n".join(diagnostic_state.review_response_details(self.state, pid, entry))
        self.assertIn("Last review summary: unavailable", output)
        self.assertNotIn("Review summary", output)
        entry["artifacts_name"] = "../outside"
        self.assertIn("response: unavailable", "\n".join(
            diagnostic_state.review_response_details(self.state, pid, entry)))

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
