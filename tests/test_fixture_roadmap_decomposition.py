"""The checked-in fixture decomposition must satisfy the production amendment validator."""
import copy
import json
from pathlib import Path

import pytest

from codegrinder import roadmap_amendment as amend
from codegrinder.engine import validate_roadmap
from codegrinder.roadmap import parse_roadmap, roadmap_definition_sha256
from codegrinder.roadmap_decomposition import validate

ROOT = Path(__file__).resolve().parents[1] / "docs" / "roadmap" / "fixtures"


def test_fixture_r2_decomposition_manifest():
    old = parse_roadmap((ROOT / "ROADMAP.fixtures-r1.md").read_text(encoding="utf-8"))
    new = parse_roadmap((ROOT / "ROADMAP.fixtures-r2.md").read_text(encoding="utf-8"))
    validate_roadmap(old)
    validate_roadmap(new)
    # Model the initial PLAN/OPERATOR_REQUIRED boundary. This is not an
    # assertion about any operator's live state or merge evidence.
    state = {"prs": {
        pid: {"stage": "DONE", "merged_at": "fixture-test", "merge_commit": "a" * 40}
        for pid in ("FIXTURE-01", "FIXTURE-02")
    }}
    state["prs"]["FIXTURE-03"] = {
        "stage": "STOPPED", "stopped_reason": "PLANNING_BLOCKED: decomposition required",
        "fixups": 0,
        "step_attempt_counts": {"plan": 1, "code": 0, "review": 0, "blocker": 1},
        "step_attempt_admissions": [{"stage": "PLAN"}, {"stage": "BLOCKER"}],
        "history": [{"from": "PLAN", "to": "BLOCKER"}, {"from": "BLOCKER", "to": "STOPPED"}],
        "step_results": [{"stage": "PLAN"}, {"stage": "BLOCKER"}],
        "execution": {"stage": "BLOCKER", "status": "SUCCEEDED", "step_result": {
            "execution_status": "SUCCEEDED", "functional_outcome": "BLOCKED", "verdict": "OPERATOR_REQUIRED",
        }},
        "active_blocker": {"source_stage": "PLAN"},
    }
    # Status annotations may legitimately change after the r2 approval.
    # The semantic digests still bind the exact implementation definitions.
    for index, pr in enumerate(new["prs"]):
        pr["status"] = "DONE" if index < 2 else "PENDING"
    approval = validate(old, new, state, "FIXTURE-03", (ROOT / "decomposition.json").read_bytes())
    assert approval["from_definition_sha256"] == roadmap_definition_sha256(old)
    assert approval["to_definition_sha256"] == roadmap_definition_sha256(new)
    assert [p["id"] for p in new["prs"]] == [
        "FIXTURE-01", "FIXTURE-02", "FIXTURE-03", "FIXTURE-03-B", "FIXTURE-03-C",
        "FIXTURE-03-D", "FIXTURE-03-E", "FIXTURE-04", "FIXTURE-04-B", "FIXTURE-04-C",
        "FIXTURE-05", "FIXTURE-05-B", "FIXTURE-06", "FIXTURE-06-B",
    ]
    assert all(
        p["depends_on"] == [new["prs"][i - 1]["id"]]
        for i, p in enumerate(new["prs"]) if i > 0
    )
    assert all(("bash scripts/test-fixtures.sh" in p["checks"]) == (i >= 5)
               for i, p in enumerate(new["prs"]))
    assert new["required_checks"] == old["required_checks"] == ["quality"]


def test_future_fixture_checks_preserve_active_contract_and_accumulate():
    old = parse_roadmap((ROOT / "ROADMAP.fixtures-r2.md").read_text(encoding="utf-8"))
    new = parse_roadmap((ROOT / "ROADMAP.fixtures-r2-host-gates.md").read_text(encoding="utf-8"))
    validate_roadmap(new)
    assert [p["id"] for p in old["prs"]] == [p["id"] for p in new["prs"]]
    assert new["prs"][:8] == old["prs"][:8]
    for before, after in zip(old["prs"][8:], new["prs"][8:], strict=True):
        assert after["checks"] == before["checks"][:3] + [
            "host-only: bash scripts/test-fixtures.sh",
            "host-only: bash scripts/qualify-native-coding-fixtures.sh",
            "host-only: bash scripts/qualify-fixtures-e2e.sh",
            "git diff --check",
        ]
        assert after["acceptance"][:len(before["acceptance"])] == before["acceptance"]
        assert {k: v for k, v in before.items() if k not in {"acceptance", "checks"}} == {
            k: v for k, v in after.items() if k not in {"acceptance", "checks"}
        }
    assert new["required_checks"] == old["required_checks"] == ["quality"]


def test_fixture_04_b_stopped_initial_plan_admits_exact_reviewed_gate_delta():
    """Model the real fixture roadmap change at the pre-coding checkpoint."""
    old = parse_roadmap((ROOT / "ROADMAP.fixtures-r2.md").read_text(encoding="utf-8"))
    new = parse_roadmap((ROOT / "ROADMAP.fixtures-r2-host-gates.md").read_text(encoding="utf-8"))
    pid = "FIXTURE-04-B"
    state = {"prs": {
        pr["id"]: {"stage": "DONE", "merged_at": "fixture-test", "merge_commit": "a" * 40,
                   "pr_number": index + 1, "pr_url": "https://example.invalid/pr/" + str(index + 1)}
        for index, pr in enumerate(old["prs"][:8])
    }}
    state["prs"][pid] = {
        "stage": "STOPPED", "stopped_reason": "PLANNING_BLOCKED: stale roadmap",
        "fixups": 0,
        "step_attempt_counts": {"plan": 1, "code": 0, "review": 0, "blocker": 1},
        "step_attempt_admissions": [{"stage": "PLAN"}, {"stage": "BLOCKER"}],
        "history": [{"from": "PLAN", "to": "BLOCKER"}, {"from": "BLOCKER", "to": "STOPPED"}],
        "step_results": [{"stage": "PLAN"}, {"stage": "BLOCKER"}],
        "execution": {"stage": "BLOCKER", "status": "SUCCEEDED", "step_result": {
            "execution_status": "SUCCEEDED", "functional_outcome": "BLOCKED", "verdict": "OPERATOR_REQUIRED",
        }},
        "active_blocker": {"source_stage": "PLAN"},
    }
    saved = copy.deepcopy(state)
    future, manifest = amend.initial_check_changes(old, new, state, pid)
    assert set(future) == {pr["id"] for pr in new["prs"][9:]}
    approval = json.loads(manifest)
    assert approval["completed_prefix"] == [pr["id"] for pr in old["prs"][:8]]
    assert approval["changes"][pid]["new_checks"] == new["prs"][8]["checks"]
    assert state == saved
    invalid = copy.deepcopy(new)
    invalid["prs"][7]["checks"].append("false")
    with pytest.raises(amend.RoadmapAmendmentError, match="COMPLETED_PREFIX_CHANGED"):
        amend.initial_check_changes(old, invalid, state, pid)
    invalid = copy.deepcopy(state)
    invalid["prs"]["FIXTURE-04"]["stage"] = "WAIT_MERGE"
    with pytest.raises(amend.RoadmapAmendmentError, match="COMPLETED_PREFIX_CHANGED"):
        amend.initial_check_changes(old, new, invalid, pid)


def test_fixture_r3_decomposition_manifest_and_live_roadmap():
    """Qualify the checked-in transfer, without claiming live operator evidence."""
    old = parse_roadmap((ROOT / "ROADMAP.fixtures-r2-host-gates.md").read_text(encoding="utf-8"))
    new = parse_roadmap((ROOT / "ROADMAP.fixtures-r3.md").read_text(encoding="utf-8"))
    live = parse_roadmap((ROOT / "ROADMAP.md").read_text(encoding="utf-8"))
    for roadmap in (old, new, live):
        validate_roadmap(roadmap)

    pid = "FIXTURE-06-B"
    prefix = old["prs"][:-1]
    state = {"prs": {
        pr["id"]: {"stage": "DONE", "merged_at": "fixture-test", "merge_commit": "a" * 40}
        for pr in prefix
    }}
    state["prs"][pid] = {
        "stage": "STOPPED", "stopped_reason": "PLANNING_BLOCKED: decomposition required",
        "fixups": 0,
        "step_attempt_counts": {"plan": 1, "code": 0, "review": 0, "blocker": 1},
        "step_attempt_admissions": [{"stage": "PLAN"}, {"stage": "BLOCKER"}],
        "history": [{"from": "PLAN", "to": "BLOCKER"}, {"from": "BLOCKER", "to": "STOPPED"}],
        "step_results": [{"stage": "PLAN"}, {"stage": "BLOCKER"}],
        "execution": {"stage": "BLOCKER", "status": "SUCCEEDED", "step_result": {
            "execution_status": "SUCCEEDED", "functional_outcome": "BLOCKED", "verdict": "OPERATOR_REQUIRED",
        }},
        "active_blocker": {"source_stage": "PLAN"},
    }
    saved = copy.deepcopy(state)
    approval = validate(old, new, state, pid, (ROOT / "decomposition-06-b.json").read_bytes())
    assert approval["from_definition_sha256"] == roadmap_definition_sha256(old)
    assert approval["to_definition_sha256"] == roadmap_definition_sha256(new) == roadmap_definition_sha256(live)
    assert state == saved
    assert [pr["id"] for pr in new["prs"]] == [pr["id"] for pr in prefix] + [pid, "FIXTURE-06-C"]
    assert [pr["status"] for pr in new["prs"]] == ["DONE"] * len(prefix) + ["PENDING", "PENDING"]
    assert all(pr["status"] == "DONE" for pr in live["prs"][:len(prefix)])
    assert all(pr["depends_on"] == [new["prs"][i - 1]["id"]] for i, pr in enumerate(new["prs"]) if i)
    assert approval["groups"][0]["deferred_checks"] == []
    for part in new["prs"][-2:]:
        assert part["checks"] == old["prs"][-1]["checks"]
        assert part["allowed_paths"] == old["prs"][-1]["allowed_paths"]
    assert live["required_checks"] == old["required_checks"] == ["quality"]
