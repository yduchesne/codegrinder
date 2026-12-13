"""The checked-in fixture decomposition must satisfy the production amendment validator."""
from pathlib import Path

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
    new = parse_roadmap((ROOT / "ROADMAP.md").read_text(encoding="utf-8"))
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
