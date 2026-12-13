"""Proof and scope policy for operator-authorized roadmap amendments."""
from __future__ import annotations

import copy
import hashlib
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from codegrinder import roadmap_amendment as amend
from codegrinder.operator_resume import planning_resume_candidate
from codegrinder.roadmap import parse_roadmap, roadmap_definition_sha256

SAMPLE = Path(__file__).resolve().parents[1] / "examples" / "roadmap.v2.md"
PID = "PR-001"


def stopped() -> dict:
    return {
        "stage": "STOPPED", "stopped_reason": "PLANNING_BLOCKED: scope",
        "execution": {"stage": "PLAN", "status": "SUCCEEDED", "step_result": {
            "functional_outcome": "BLOCKED", "verdict": "BLOCKED", "execution_status": "SUCCEEDED",
        }},
    }


class TestRoadmapAmendment(unittest.TestCase):
    def setUp(self):
        self.old = parse_roadmap(SAMPLE.read_text())
        self.new = copy.deepcopy(self.old)
        self.new["prs"][0]["allowed_paths"].append("catalog/codec.py")
        self.state = {"prs": {PID: stopped()}}
        self.assertTrue(planning_resume_candidate(self.state["prs"][PID]))

    def test_additive_scope_and_unstarted_future_contract(self):
        future = self.new["prs"][1]
        future["goal"] += " Revised future goal."
        self.assertEqual((["catalog/codec.py"], {future["id"]: ["goal"]}),
                         amend.compatible_changes(self.old, self.new, self.state, PID))

    def test_refuse_contract_removal_shared_changes_and_started_work(self):
        for change, expected in (
            (lambda n: n["prs"][0]["allowed_paths"].pop(0), "NOT_ADDITIVE"),
            (lambda n: n["prs"][0]["acceptance"].append("Different criterion"), "ACTIVE_CONTRACT_CHANGED"),
            (lambda n: n["prs"][0]["checks"].append("false"), "ACTIVE_CONTRACT_CHANGED"),
            (lambda n: n["prs"][0].update(goal="Changed goal"), "ACTIVE_CONTRACT_CHANGED"),
            (lambda n: n.update(command_timeout_seconds=1), "SHARED_CONTRACT_CHANGED"),
            (lambda n: n["prs"].reverse(), "PR_ORDER_CHANGED"),
        ):
            new = copy.deepcopy(self.new)
            change(new)
            with self.subTest(expected=expected), self.assertRaisesRegex(amend.RoadmapAmendmentError, expected):
                amend.compatible_changes(self.old, new, self.state, PID)
        self.new["prs"][1]["goal"] += " Changed."
        self.state["prs"][self.new["prs"][1]["id"]] = {"stage": "DONE"}
        with self.assertRaisesRegex(amend.RoadmapAmendmentError, "STARTED_OR_EARLIER_PR_CHANGED"):
            amend.compatible_changes(self.old, self.new, self.state, PID)
        self.state["prs"][PID]["stage"] = "CODE"
        with self.assertRaisesRegex(amend.RoadmapAmendmentError, "NOT_BLOCKED_PLANNING"):
            amend.compatible_changes(self.old, self.new, self.state, PID)

    def test_legacy_prior_roadmap_proven_from_recorded_git_head(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            repo = root / "repo"
            repo.mkdir()

            def git(*args):
                return subprocess.check_output(["git", *args], cwd=repo).decode().strip()

            git("init")
            path = repo / "roadmap.md"
            raw = SAMPLE.read_bytes()
            path.write_bytes(raw)
            git("add", "roadmap.md")
            git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-m", "old roadmap")
            head = git("rev-parse", "HEAD")
            current = raw.replace(b"### Allowed Paths\n", b"### Allowed Paths\n- catalog/codec.py\n", 1)
            path.write_bytes(current)
            self.state.update(roadmap_sha256=hashlib.sha256(raw).hexdigest(),
                              roadmap_definition_sha256=roadmap_definition_sha256(self.old))
            self.state["prs"][PID]["execution"]["baseline"] = {"head": head}
            orch = SimpleNamespace(state=self.state, repo=repo, roadmap=path, state_dir=root / "state",
                                   config=parse_roadmap(current.decode()))
            candidate = amend.prepare(orch, PID, current)
            self.assertEqual(raw, candidate.prior_raw)
            self.assertEqual("git:" + head, candidate.proof)
            self.assertEqual(["catalog/codec.py"], candidate.additions)
            self.assertIn(b"catalog/codec.py", candidate.supplemental_prompt())
            # A hash that cannot be proved must never be replaced.
            self.state["roadmap_definition_sha256"] = "a" * 64
            with self.assertRaisesRegex(amend.RoadmapAmendmentError, "PRIOR_UNPROVEN"):
                amend.prepare(orch, PID, current)
            self.state["roadmap_definition_sha256"] = roadmap_definition_sha256(self.old)
            digest = amend.preserve_snapshot(orch.state_dir, raw)
            self.assertEqual("snapshot", amend.prepare(orch, PID, current).proof)
            snapshot = orch.state_dir / "roadmap-snapshots" / (digest + ".md")
            self.assertEqual(0o600, snapshot.stat().st_mode & 0o777)
            snapshot.write_bytes(b"tampered")
            with self.assertRaisesRegex(amend.RoadmapAmendmentError, "DIGEST_MISMATCH"):
                amend.prepare(orch, PID, current)

    def test_future_checks_requires_completed_prefix_and_preserves_prior_contract(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            raw = SAMPLE.read_bytes()
            self.state = {
                "roadmap_sha256": amend.preserve_snapshot(root, raw),
                "roadmap_definition_sha256": roadmap_definition_sha256(self.old),
                "prs": {PID: {"stage": "DONE", "pr_number": 1, "pr_url": "https://example.invalid/pull/1",
                              "merged_at": "then", "merge_commit": "a" * 40}},
            }
            new = copy.deepcopy(self.old)
            future = new["prs"][1]
            future["checks"].append("host-only: bash scripts/qualify.sh")
            future["acceptance"].append("The host qualification gate passes.")
            orch = SimpleNamespace(state=self.state, config=new, state_dir=root)
            candidate = amend.prepare_future_checks(orch, b"new roadmap")
            self.assertEqual((PID,), candidate.completed)
            self.assertEqual((future["id"],), candidate.future)
            self.assertEqual(raw, candidate.prior_raw)
            self.assertEqual(roadmap_definition_sha256(self.old), self.state["roadmap_definition_sha256"])
            for stage in ("VERIFY", "STOPPED"):
                self.state["prs"][PID]["stage"] = stage
                with self.assertRaisesRegex(amend.RoadmapAmendmentError, "REQUIRE_COMPLETED_PREFIX"):
                    amend.prepare_future_checks(orch, b"new roadmap")
            self.state["prs"][PID]["stage"] = "DONE"
            new["prs"][0]["checks"].append("false")
            with self.assertRaisesRegex(amend.RoadmapAmendmentError, "STARTED_PR_CHANGED"):
                amend.prepare_future_checks(orch, b"new roadmap")
            new["prs"][0]["checks"].pop()
            future["checks"].pop(0)
            with self.assertRaisesRegex(amend.RoadmapAmendmentError, "REMOVED_OR_REORDERED"):
                amend.prepare_future_checks(orch, b"new roadmap")
