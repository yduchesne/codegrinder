"""Private VERIFY artifacts and the versioned check-result protocol."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from codegrinder import check_artifacts as artifacts, engine


class TestCheckArtifacts(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.parent = Path(self.tmp.name).resolve()
        self.base = self.parent / "check-0"
        self.directory = artifacts.create(self.base)
        self.result = self.directory / "result.json"

    def write(self, value):
        self.result.write_text(json.dumps(value))
        self.result.chmod(0o600)

    def report(self, outcome, rc, **extra):
        return {"version": 1, "outcome": outcome, "exit_code": rc,
                "reason_code": "CHECK_RESULT", **extra}

    def test_directory_private_distinct_and_not_reused(self):
        self.assertEqual(0o700, self.directory.stat().st_mode & 0o777)
        self.assertEqual(self.parent / "check-0-artifacts", self.directory)
        self.assertNotEqual(self.directory, artifacts.create(self.parent / "check-1"))
        with self.assertRaises(FileExistsError):
            artifacts.create(self.base)
        self.assertEqual({"status": "ABSENT"}, artifacts.result(self.directory, 1))

    def test_results_and_classification(self):
        for outcome, rc, classification in (
            ("PASS", 0, "PASS"), ("TEST_FAILURE", 1, "NEGATIVE"),
            ("ENVIRONMENT_FAILURE", 1, "ENVIRONMENT"), ("UNKNOWN", 1, "UNKNOWN"),
        ):
            with self.subTest(outcome=outcome):
                value = self.report(outcome, rc)
                self.write(value)
                fields = artifacts.fields(self.base, rc)
                self.assertEqual(str(self.directory), fields["artifact_dir"])
                protocol = fields["check_protocol"]
                self.assertEqual("VALID", protocol["status"])
                self.assertEqual(value, protocol["report"])
                self.assertEqual(classification, artifacts.classify(rc, protocol, "", "", command="check"))
        absent = {"status": "ABSENT"}
        self.assertEqual("PASS", artifacts.classify(0, absent, "", "", command="check"))
        self.assertEqual("ENVIRONMENT", artifacts.classify(127, absent, "", "", command="check"))
        self.assertEqual("UNKNOWN", artifacts.classify(2, absent, "ambiguous", "", command="check"))

    def test_bad_or_contradictory_result_never_passes(self):
        for value, rc in (
            (self.report("PASS", 1), 1), (self.report("PASS", 0), 1),
            (self.report("TEST_FAILURE", 0), 0), (self.report("UNKNOWN", 124), 124),
            (self.report("TEST_FAILURE", 1, version=True), 1),
            (self.report("TEST_FAILURE", 1, reason_code="raw sensitive string"), 1),
            (self.report("TEST_FAILURE", 1, extra="not supported"), 1),
        ):
            with self.subTest(value=value):
                self.write(value)
                result = artifacts.result(self.directory, rc)
                self.assertEqual({"status": "INVALID"}, result)
                expected = "ENVIRONMENT" if rc == 124 else "UNKNOWN"
                self.assertEqual(expected, artifacts.classify(rc, result, "", "", command="check"))
        self.result.write_text('{"version":1,"version":1}')
        self.assertEqual({"status": "INVALID"}, artifacts.result(self.directory, 1))
        self.result.write_bytes(b"x" * (artifacts.MAX_RESULT_BYTES + 1))
        self.assertEqual({"status": "INVALID"}, artifacts.result(self.directory, 1))

    def test_reject_symlink_and_nonprivate_result(self):
        self.write(self.report("TEST_FAILURE", 1))
        self.result.chmod(0o644)
        self.assertEqual({"status": "INVALID"}, artifacts.result(self.directory, 1))
        self.result.unlink()
        outside = self.parent / "outside"
        outside.write_text("sensitive")
        self.result.symlink_to(outside)
        self.assertEqual({"status": "INVALID"}, artifacts.result(self.directory, 1))

    def test_real_subprocess_receives_only_explicit_directory_override(self):
        completed = engine.run(["bash", "-c", 'printf %s "$CODEGRINDER_CHECK_ARTIFACT_DIR"'],
                               self.parent, env={artifacts.ENV: str(self.directory)})
        self.assertEqual(str(self.directory), completed.stdout)
