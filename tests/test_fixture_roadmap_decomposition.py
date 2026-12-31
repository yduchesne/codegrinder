"""The checked-in fixture decomposition must satisfy the production amendment validator."""
import copy
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from codegrinder import roadmap_amendment as amend
from codegrinder.engine import StopWorkflow, validate_paths, validate_roadmap
from codegrinder.roadmap import is_host_only_check, parse_roadmap, roadmap_definition_sha256
from codegrinder.roadmap_decomposition import DecompositionError, validate
from codegrinder.selection import SequentialPRSelector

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


def blocked_initial_plan(prefix, pid):
    """Model an operator-deferred PLAN without claiming any live merge evidence."""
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
    return state


def test_fixture_r3_decomposition_and_r4_prefix():
    """Qualify the checked-in transfer, without claiming live operator evidence."""
    old = parse_roadmap((ROOT / "ROADMAP.fixtures-r2-host-gates.md").read_text(encoding="utf-8"))
    new = parse_roadmap((ROOT / "ROADMAP.fixtures-r3.md").read_text(encoding="utf-8"))
    r4 = parse_roadmap((ROOT / "ROADMAP.fixtures-r4.md").read_text(encoding="utf-8"))
    for roadmap in (old, new, r4):
        validate_roadmap(roadmap)

    pid = "FIXTURE-06-B"
    prefix = old["prs"][:-1]
    state = blocked_initial_plan(prefix, pid)
    saved = copy.deepcopy(state)
    approval = validate(old, new, state, pid, (ROOT / "decomposition-06-b.json").read_bytes())
    assert approval["from_definition_sha256"] == roadmap_definition_sha256(old)
    # The approved r3 contract must still match every entry through 06-C.
    # Only the revision name and the two follow-up entries are new in r4.
    assert r4["revision"] == "fixtures-r4"
    assert r4["merge_mode"] == new["merge_mode"]
    historical = dict(r4, revision=new["revision"], prs=r4["prs"][:-2])
    assert approval["to_definition_sha256"] == roadmap_definition_sha256(new) == roadmap_definition_sha256(historical)
    assert state == saved
    assert [pr["id"] for pr in new["prs"]] == [pr["id"] for pr in prefix] + [pid, "FIXTURE-06-C"]
    assert [pr["status"] for pr in new["prs"]] == ["DONE"] * len(prefix) + ["PENDING", "PENDING"]
    assert all(pr["status"] == "DONE" for pr in r4["prs"][:len(prefix)])
    assert all(pr["depends_on"] == [new["prs"][i - 1]["id"]] for i, pr in enumerate(new["prs"]) if i)
    assert approval["groups"][0]["deferred_checks"] == []
    for part in new["prs"][-2:]:
        assert part["checks"] == old["prs"][-1]["checks"]
        assert part["allowed_paths"] == old["prs"][-1]["allowed_paths"]
    assert r4["required_checks"] == old["required_checks"] == ["quality"]


def test_fixture_r4_followups_preserve_gates_and_wait_for_verified_predecessors():
    r4 = parse_roadmap((ROOT / "ROADMAP.fixtures-r4.md").read_text(encoding="utf-8"))
    validate_roadmap(r4)
    admission, audit, recovery = r4["prs"][-3:]
    assert [pr["id"] for pr in (admission, audit, recovery)] == ["FIXTURE-06-C", "FIXTURE-07", "FIXTURE-08"]
    assert audit["depends_on"] == [admission["id"]]
    assert recovery["depends_on"] == [audit["id"]]
    for pr in (audit, recovery):
        assert pr["checks"] == admission["checks"]
        assert sum(map(is_host_only_check, pr["checks"])) == 3
        assert not pr.get("fixtures")
        for protected in ("docs/roadmap/fixtures/ROADMAP.md", "docs/FIXTURE_ARCHITECTURE.md", "grind.toml"):
            with pytest.raises(StopWorkflow, match="SCOPE_VIOLATION"):
                validate_paths({protected}, pr["allowed_paths"])

    # Simulate scheduling after merge reconciliation, independent of the
    # current status annotations. The runner rechecks real evidence at run time.
    prs = copy.deepcopy(r4["prs"])
    for pr in prs[-3:]:
        pr["status"] = "PENDING"
    entries = {pr["id"]: {"stage": "DONE"} for pr in prs[:-3]}
    selector = SequentialPRSelector()
    for pr in prs[-3:]:
        assert selector.next_pr(prs, entries) == pr
        entries[pr["id"]] = {"stage": "WAIT_MERGE"}
        assert selector.next_pr(prs, entries) == pr
        entries[pr["id"]] = {"stage": "DONE"}
    assert selector.next_pr(prs, entries) is None


def test_fixture_r5_approval_preserves_both_original_groups(tmp_path):
    previous = (ROOT / "ROADMAP.fixtures-r4.md").read_bytes()
    # Exact roadmap bytes on main at da8acea, including both confirmed status edits.
    assert hashlib.sha256(previous).hexdigest() == "ba0473472aef073d85e6fb3120a15e82949067f9314ef3a2d5d9be0a2d75f4d5"
    current = (ROOT / "ROADMAP.fixtures-r5.md").read_bytes()
    old, new = (parse_roadmap(raw.decode()) for raw in (previous, current))
    live = parse_roadmap((ROOT / "ROADMAP.md").read_text(encoding="utf-8"))
    for roadmap in (old, new, live):
        validate_roadmap(roadmap)
    assert new["revision"] == "fixtures-r5"
    # The blocked FIXTURE-07-C plan needs to register each new mandatory case.
    # Keep the approved r5 snapshot intact for the manifest checks below.
    expected_live = copy.deepcopy(new)
    capture = next(pr for pr in expected_live["prs"] if pr["id"] == "FIXTURE-07-C")
    paths = capture["allowed_paths"]
    paths.insert(paths.index("tests/**") + 1, "scripts/qualify-fixtures-e2e.sh")
    assert roadmap_definition_sha256(live) == roadmap_definition_sha256(expected_live)
    assert live["merge_mode"] == new["merge_mode"] == old["merge_mode"]
    assert live["required_checks"] == old["required_checks"] == ["quality"]
    prefix = old["prs"][:-2]
    assert new["prs"][:len(prefix)] == prefix
    assert len(prefix) == 15 and all(p["status"] == "DONE" for p in prefix)

    pid = "FIXTURE-07"
    state = blocked_initial_plan(prefix, pid)
    state.update(roadmap_sha256=amend.preserve_snapshot(tmp_path, previous),
                 roadmap_definition_sha256=roadmap_definition_sha256(old))
    before = copy.deepcopy(state)
    manifest = (ROOT / "decomposition-07.json").read_bytes()
    approval = validate(old, new, state, pid, manifest)
    orch = SimpleNamespace(state=state, config=new, state_dir=tmp_path)
    candidate = amend.prepare(orch, pid, current, decomposition=manifest)
    assert candidate.supplemental_prompt().endswith(manifest)
    assert candidate.prior_raw == previous and candidate.current_raw == current
    assert state == before

    groups = approval["groups"]
    assert [group["parts"] for group in groups] == [
        [pid, "FIXTURE-07-B", "FIXTURE-07-C", "FIXTURE-07-D"],
        ["FIXTURE-08", "FIXTURE-08-B", "FIXTURE-08-C"],
    ]
    by_id = {pr["id"]: pr for pr in new["prs"]}
    predecessor = "FIXTURE-06-C"
    entries = copy.deepcopy(state["prs"])
    del entries[pid]
    selector = SequentialPRSelector()
    for original, group in zip(old["prs"][-2:], groups, strict=True):
        assert group["deferred_checks"] == []
        assert len(group["acceptance_map"]) == len(original["acceptance"]) == 5
        targets = {(t["pr"], t["acceptance"]) for m in group["acceptance_map"] for t in m["targets"]}
        assert targets == {(part, n) for part in group["parts"]
                           for n in range(1, len(by_id[part]["acceptance"]) + 1)}
        for part in group["parts"]:
            pr = by_id[part]
            assert pr["depends_on"] == [predecessor]
            assert pr["status"] == "PENDING" and not pr.get("fixtures")
            assert pr["checks"] == original["checks"] and len(pr["checks"]) == 7
            assert sum(map(is_host_only_check, pr["checks"])) == 3
            assert set(pr["allowed_paths"]) <= set(original["allowed_paths"])
            for protected in ("docs/roadmap/fixtures/ROADMAP.md", "docs/roadmap/fixtures/decomposition-07.json",
                              "docs/FIXTURE_ARCHITECTURE.md", "grind.toml"):
                with pytest.raises(StopWorkflow, match="SCOPE_VIOLATION"):
                    validate_paths({protected}, pr["allowed_paths"])
            assert selector.next_pr(new["prs"], entries) == pr
            entries[part] = {"stage": "WAIT_MERGE"}
            assert selector.next_pr(new["prs"], entries) == pr
            entries[part] = {"stage": "DONE"}
            predecessor = part
    assert selector.next_pr(new["prs"], entries) is None


@pytest.mark.parametrize("defect, reason", [
    ("started", "STARTED_SUFFIX"),
    ("bypass", "DEPENDENCY_TRANSFER_INVALID"),
    ("defer", "CHECK_DEFERRAL_INVALID"),
    ("missing", "ACCEPTANCE_TRANSFER_INCOMPLETE"),
])
def test_fixture_r5_rejects_unsafe_follow_up(defect, reason):
    old, new = (parse_roadmap((ROOT / f"ROADMAP.fixtures-r{n}.md").read_text(encoding="utf-8")) for n in (4, 5))
    approval = json.loads((ROOT / "decomposition-07.json").read_bytes())
    state = blocked_initial_plan(old["prs"][:-2], "FIXTURE-07")
    recovery = approval["groups"][1]
    if defect == "started":
        state["prs"]["FIXTURE-08"] = {"stage": "PLAN"}
    elif defect == "bypass":
        new["prs"][-3]["depends_on"] = ["FIXTURE-07"]
        approval["to_definition_sha256"] = roadmap_definition_sha256(new)
    elif defect == "defer":
        recovery["deferred_checks"] = [{"old": 6, "first_pr": "FIXTURE-08-B", "reason": "Wait for inspection."}]
    else:
        recovery["acceptance_map"].pop()
    with pytest.raises(DecompositionError, match=reason):
        validate(old, new, state, "FIXTURE-07", json.dumps(approval).encode())
