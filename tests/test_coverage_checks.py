"""Regression: distinguish actual coverage rejection from ambiguous output."""
from __future__ import annotations

import unittest

from codegrinder.coverage_checks import line_coverage_failure
from codegrinder.step_results import classify_check_failure, execution_error, StepExecutionError

# Reduced literal report from the failing all-features ObjectStore run.
COMMAND = ("cargo llvm-cov --locked -p quervant-objectstore "
           "--all-targets --all-features --no-cfg-coverage --fail-under-lines 85")
HEADER = ("Filename  Regions  Missed Regions  Cover  Functions  Missed Functions  "
          "Executed  Lines  Missed Lines  Cover  Branches  Missed Branches  Cover\n")
REPORT = (HEADER + "-----------------------\n"
          "s3.rs 1050 683 34.95% 68 43 36.76% 853 569 33.29% 0 0 -\n"
          "TOTAL 3153 875 72.25% 215 61 71.63% 2285 726 68.23% 0 0 -\n")


class TestCoverageChecks(unittest.TestCase):
    def test_observed_objectstore_shortfall(self):
        finding = line_coverage_failure(COMMAND, 1, REPORT, "test result: ok. 44 passed; 0 failed")
        self.assertIsNotNone(finding)
        self.assertEqual((1559, 2285, "68.23%", "85"),
                         (finding.covered_lines, finding.total_lines,
                          finding.reported_percent, finding.required_percent))
        self.assertEqual("NEGATIVE", classify_check_failure(1, REPORT, "", command=COMMAND))

    def test_compound_prerequisites_and_equals_form(self):
        command = ('cargo fetch --locked && PROTOC="$(python3 tests/etcd/protoc-path.py)" '
                   '&& export PROTOC && cargo llvm-cov --all-features --fail-under-lines=85.0')
        self.assertIsNotNone(line_coverage_failure(command, 1, "", REPORT))
        self.assertIsNotNone(line_coverage_failure(command, 1, "\x1b[32m" + REPORT + "\x1b[0m", ""))

    def test_exact_counts_not_region_or_function_coverage(self):
        report = HEADER + "TOTAL 100 90 10.00% 100 90 10.00% 100 15 85.00% 0 0 -\n"
        self.assertIsNone(line_coverage_failure(COMMAND, 1, report, ""))
        rounded = HEADER + "TOTAL 100 90 10.00% 100 90 10.00% 100001 15001 85.00% 0 0 -\n"
        self.assertIsNotNone(line_coverage_failure(COMMAND, 1, rounded, ""))

    def test_untrustworthy_report_or_command_is_not_negative(self):
        for cmd, rc, stdout, stderr in (
            (COMMAND, 2, REPORT, ""), (COMMAND, 0, REPORT, ""),
            ("pytest", 1, REPORT, ""), (COMMAND + " && other", 1, REPORT, ""),
            (COMMAND + " | cat", 1, REPORT, ""), (COMMAND + "\nfalse", 1, REPORT, ""),
            (COMMAND + " --fail-under-lines 90", 1, REPORT, ""),
            (COMMAND.replace("85", "bad"), 1, REPORT, ""),
            (COMMAND.replace("85", "101"), 1, REPORT, ""),
            (COMMAND.replace("85", "60"), 1, REPORT, ""),
            (COMMAND, 1, REPORT + REPORT, ""),
            (COMMAND, 1, REPORT, REPORT),
            (COMMAND, 1, REPORT.replace("68.23%", "99.00%"), ""),
            (COMMAND, 1, REPORT.replace("2285 726", "0 0"), ""),
            (COMMAND, 1, REPORT.replace("2285 726", "10 726"), ""),
            (COMMAND, 1, "TOTAL 3153 875 72.25% 215 61 71.63% 2285 726 68.23% 0 0 -", ""),
        ):
            with self.subTest(cmd=cmd, rc=rc):
                self.assertIsNone(line_coverage_failure(cmd, rc, stdout, stderr))
        self.assertEqual("ENVIRONMENT", classify_check_failure(1, REPORT, "No space left on device", command=COMMAND))
        self.assertEqual("UNKNOWN", classify_check_failure(1, "unrecognized output", "", command=COMMAND))

    def test_detailed_error_keeps_stable_machine_code(self):
        exc = StepExecutionError("VERIFY_CHECK_UNCLASSIFIED", "PROTOCOL", "CHECK-4 exit_code=1")
        self.assertIn("CHECK-4 exit_code=1", str(exc))
        self.assertEqual(("PROTOCOL", "VERIFY_CHECK_UNCLASSIFIED"), execution_error(exc))


if __name__ == "__main__":
    unittest.main()
