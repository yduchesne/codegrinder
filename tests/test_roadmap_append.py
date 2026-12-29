"""Reviewed appends must preserve the original checkout and completed PR evidence."""
from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from codegrinder import diagnostics, engine, publication, roadmap_amendment as amend, runner_lock
from codegrinder.config import load_config
from codegrinder.roadmap import RoadmapFormatError, parse_roadmap, roadmap_definition_sha256

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "docs/roadmap/fixtures"
SAMPLE = (ROOT / "examples/roadmap.v2.md").read_bytes()
FIRST = SAMPLE.split(b"## PR-002:")[0]


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def checkpoint(folder, raw, count=1):
    config = parse_roadmap(raw.decode())
    return {
        "roadmap_sha256": amend.preserve_snapshot(folder, raw),
        "roadmap_definition_sha256": roadmap_definition_sha256(config),
        "prs": {p["id"]: {"stage": "DONE", "pr_number": i, "pr_url": f"https://example.invalid/pull/{i}",
                          "merged_at": "then", "merge_commit": "a" * 40}
                for i, p in enumerate(config["prs"][:count], 1)},
    }


def test_unchanged_pending_tail_and_same_revision_keep_original_order(tmp_path):
    state = checkpoint(tmp_path, SAMPLE)
    third = SAMPLE[SAMPLE.index(b"## PR-002:"):].replace(b"PR-002", b"PR-003").replace(b"PR-001", b"PR-002")
    raw = SAMPLE + b"\n" + third
    config = parse_roadmap(raw.decode())
    change = amend.prepare_between_cycles(tmp_path, state, config, digest(raw))
    assert isinstance(change, amend.RoadmapAppend)
    assert change.appended == ("PR-003",)
    assert change.completed == ("PR-001",)
    assert config["revision"] == change.prior_revision
    config["prs"][1]["checks"].append("new check")
    with pytest.raises(amend.RoadmapAmendmentError, match="EXISTING_PR_CHANGED"):
        amend.prepare_between_cycles(tmp_path, state, config, digest(raw))


@pytest.mark.parametrize("case, reason", [
    ("stage", "REQUIRE_COMPLETED_PREFIX"), ("running", "REQUIRE_COMPLETED_PREFIX"),
    ("hole", "REQUIRE_COMPLETED_PREFIX"), ("missing", "PRIOR_SNAPSHOT_REQUIRED"),
    ("digest", "DIGEST_MISMATCH"), ("definition", "PRIOR_UNPROVEN"),
    ("new checkpoint", "UNEXPECTED_CHECKPOINT"), ("checks", "EXISTING_PR_CHANGED"),
    ("rename", "REQUIRE_COMPLETED_PREFIX"), ("base", "SHARED_CONTRACT_CHANGED"),
    ("hold", "STATUS_INVALID"), ("done", "STATUS_INVALID"), ("active", "STATUS_INVALID"),
])
def test_append_rejects_unproven_or_incompatible_inputs(tmp_path, case, reason):
    state = checkpoint(tmp_path, FIRST)
    config = parse_roadmap(SAMPLE.decode())
    entry = state["prs"]["PR-001"]
    snapshot = tmp_path / "roadmap-snapshots" / (state["roadmap_sha256"] + ".md")
    if case == "stage":
        entry["stage"] = "STOPPED"
    elif case == "running":
        entry["execution"] = {"status": "RUNNING"}
    elif case == "hole":
        state["prs"] = {"PR-002": entry}
    elif case == "missing":
        snapshot.unlink()
    elif case == "digest":
        snapshot.write_bytes(SAMPLE)
    elif case == "definition":
        state["roadmap_definition_sha256"] = "0" * 64
    elif case == "new checkpoint":
        state["prs"]["PR-002"] = entry.copy()
    elif case == "checks":
        config["prs"][0]["checks"].append("new check")
    elif case == "rename":
        config["prs"][0]["id"] = "RENAMED"
    elif case == "base":
        config["base_branch"] = "other"
    elif case == "hold":
        config["prs"][0]["status"] = "BLOCKED"
    else:
        config["prs"][1]["status"] = "DONE" if case == "done" else "IN_PROGRESS"
    before = copy.deepcopy(state)
    with pytest.raises(amend.RoadmapAmendmentError, match=reason):
        amend.prepare_between_cycles(tmp_path, state, config, digest(SAMPLE))
    assert state == before


def workflow(root, prior=FIRST, current=SAMPLE):
    repo, origin, state = root / "repo", root / "origin.git", root / "state"
    repo.mkdir()
    engine.git(root, "init", "--bare", str(origin))
    engine.git(repo, "init", "-b", "main")
    engine.git(repo, "config", "user.name", "Test")
    engine.git(repo, "config", "user.email", "test@example.invalid")
    engine.git(repo, "config", "commit.gpgsign", "false")
    engine.git(repo, "remote", "add", "origin", str(origin))
    guide = root / "guide.md"
    guide.write_text("Test guide")
    roadmap = repo / "roadmap.md"

    def commit(raw):
        roadmap.write_bytes(raw)
        engine.git(repo, "add", "roadmap.md")
        engine.git(repo, "commit", "-m", "Reviewed roadmap")
        engine.git(repo, "push", "-u", "origin", "main")
        return engine.git(repo, "rev-parse", "HEAD")

    merge = commit(prior)
    args = (repo, roadmap, state, guide)
    original = engine.Controller(*args)
    evidence = {}
    for i, pr in enumerate(original.config["prs"], 1):
        pid = pr["id"]
        url = f"https://example.invalid/pull/{i}"
        evidence[pid] = {"number": i, "url": url, "mergedAt": "then", "mergeCommit": {"oid": merge},
                         "headRefOid": merge}
        original.entry(pid).update(stage="DONE", pr_number=i, pr_url=url, merged_at="then",
                                   merge_commit=merge, accepted_head=merge, history=[{"to": "DONE"}])
    original.save()
    original.logs.close()
    head = commit(current)
    return args, evidence, head


@pytest.mark.parametrize("revision, appended", [
    ("fixtures-r4", ["FIXTURE-07", "FIXTURE-08"]),
    ("fixtures-r5", ["FIXTURE-07", "FIXTURE-07-B", "FIXTURE-07-C", "FIXTURE-07-D",
                     "FIXTURE-08", "FIXTURE-08-B", "FIXTURE-08-C"]),
])
def test_completed_r3_checkout_admits_reviewed_append_once(tmp_path, revision, appended):
    prior = (FIXTURES / "ROADMAP.fixtures-r3.md").read_bytes()
    current = (FIXTURES / f"ROADMAP.{revision}.md").read_bytes()
    args, evidence, head = workflow(tmp_path, prior, current)
    repo, roadmap, state, guide = args
    path = state / "state.json"
    saved = path.read_bytes()
    old = json.loads(saved)
    assert list(evidence)[-1] == "FIXTURE-06-C"
    with patch.object(engine, "run", side_effect=AssertionError("offline only")):
        report = diagnostics.explain(load_config(cwd=repo), repo=repo, roadmap=roadmap, state_dir=state,
                                     guide=guide, categories=["roadmap"], details=True)
    assert "ROADMAP_APPEND_PROPOSED" in report and "Recommended command: grind run" in report
    assert path.read_bytes() == saved
    with engine.single_runner(state):
        worker = engine.Controller(*args)
        assert isinstance(worker.pending_cycle_amendment, amend.RoadmapAppend)
        assert worker.state["roadmap_sha256"] == digest(prior)
        with patch.object(worker, "_verified_merge", side_effect=lambda pr: evidence[pr["id"]]) as verify, \
                patch.object(worker, "preflight"), patch.object(worker, "process", return_value=0) as process:
            assert worker.run() == 0
            process.assert_called_once()
            assert [c.args[0]["id"] for c in verify.call_args_list[:len(evidence)]] == list(evidence)
        assert worker.next_pr()["id"] == "FIXTURE-07"
        fresh = engine.Controller(*args)
        fresh.logs.close()
        assert fresh.pending_cycle_amendment is None
        assert fresh.next_pr()["id"] == "FIXTURE-07"
    updated = json.loads(path.read_bytes())
    assert updated["prs"] == old["prs"]
    assert updated["roadmap_revision"] == revision
    assert updated["roadmap_sha256"] == digest(current)
    event, = updated["roadmap_append_history"]
    assert event["base"] == head
    assert event["completed"] == list(evidence)
    assert event["appended"] == appended
    assert (event["from_revision"], event["to_revision"]) == ("fixtures-r3", revision)
    assert event["from_definition_sha256"] == old["roadmap_definition_sha256"]
    assert event["to_definition_sha256"] == updated["roadmap_definition_sha256"] == worker.definition_hash
    assert updated["roadmap_input_history"] == [
        {"from_sha256": digest(prior), "to_sha256": digest(current), "at": event["at"]}]
    for raw in (prior, current):
        assert (state / "roadmap-snapshots" / (digest(raw) + ".md")).read_bytes() == raw


@pytest.mark.parametrize("case", ["local", "evidence", "ancestry", "movement", "history", "input"])
def test_live_refusal_preserves_pins_and_never_schedules(tmp_path, case):
    args, evidence, head = workflow(tmp_path)
    repo, roadmap, state, _ = args
    path = state / "state.json"
    if case == "local":
        roadmap.write_bytes(SAMPLE + b"\n")
    if case == "evidence":
        evidence["PR-001"]["headRefOid"] = "b" * 40
    if case == "ancestry":
        other = engine.git(repo, "commit-tree", "HEAD^{tree}", "-m", "Unrelated root")
        old = json.loads(path.read_bytes())
        old["prs"]["PR-001"]["merge_commit"] = other
        evidence["PR-001"]["mergeCommit"]["oid"] = other
        path.write_text(json.dumps(old))
    worker = engine.Controller(*args)
    saved = json.loads(path.read_bytes())
    with pytest.raises(runner_lock.RunnerLockError):
        amend.admit_between_cycles(worker, worker.pending_cycle_amendment)
    with pytest.raises(engine.StopWorkflow, match="ordinary run"):
        worker.process()
    if case == "history":
        worker.state["roadmap_append_history"] = [None]
    if case == "input":
        roadmap.write_bytes(SAMPLE + b"\n")
    with engine.single_runner(state), patch.object(worker, "process") as process, \
            patch.object(worker, "_verified_merge", return_value=evidence["PR-001"]), \
            patch.object(publication, "remote_head", side_effect=[head, "c" * 40 if case == "movement" else head]):
        assert worker.run(pr_id="PR-002") == 2
        assert worker.run(pr_id="PR-002", force=True) == 2
        assert worker.run() == 2
        process.assert_not_called()
    assert json.loads(path.read_bytes()) == saved


@pytest.mark.parametrize("bad", [b"PR-002", b"UNKNOWN"])
def test_bad_dependency_fails_before_any_checkpoint_change(tmp_path, bad):
    args, _, _ = workflow(tmp_path)
    _, roadmap, state, _ = args
    saved = (state / "state.json").read_bytes()
    roadmap.write_bytes(SAMPLE.replace(b"- PR-001", b"- " + bad))
    with pytest.raises(RoadmapFormatError, match="dependencies"):
        engine.Controller(*args)
    assert saved == (state / "state.json").read_bytes()


def test_failed_atomic_write_can_retry_without_duplicate_history(tmp_path):
    args, evidence, _ = workflow(tmp_path)
    _, _, state, _ = args
    with engine.single_runner(state):
        worker = engine.Controller(*args)
        before = copy.deepcopy(worker.state)
        with patch.object(worker, "_verified_merge", return_value=evidence["PR-001"]), \
                patch.object(worker, "preflight"), patch.object(worker, "process", return_value=0) as process:
            with patch.object(engine, "atomic_json", side_effect=OSError("injected write failure")):
                assert worker.run() == 2
            process.assert_not_called()
            assert worker.state == before == json.loads(worker.state_file.read_bytes())
            assert worker.run() == 0
            process.assert_called_once()
        assert len(worker.state["roadmap_append_history"]) == 1
        assert worker.next_pr()["id"] == "PR-002"


@pytest.mark.parametrize("case", ["insert", "reorder", "policy", "pending", "revision only"])
def test_append_cannot_mix_edits_or_relabel_existing_work(tmp_path, case):
    state = checkpoint(tmp_path, SAMPLE)
    new = parse_roadmap(SAMPLE.decode())
    new["revision"] = "v3"
    prs = new["prs"]
    if case != "revision only":
        prs.append(dict(prs[1], id="PR-003"))
    if case == "insert":
        prs[1], prs[2] = prs[2], prs[1]
    elif case == "reorder":
        prs.reverse()
    elif case == "policy":
        new["required_checks"].append("additional")
    elif case == "pending":
        prs[1]["status"] = "DONE"
    with pytest.raises(amend.RoadmapAmendmentError):
        amend.prepare_between_cycles(tmp_path, state, new, "a" * 64)


def test_explain_with_missing_evidence_does_not_recommend_append(tmp_path):
    args, _, _ = workflow(tmp_path)
    repo, roadmap, state, guide = args
    (state / "roadmap-snapshots" / (digest(FIRST) + ".md")).unlink()
    report = diagnostics.explain(load_config(cwd=repo), repo=repo, roadmap=roadmap, state_dir=state,
                                 guide=guide, categories=["roadmap"], details=True)
    assert "ROADMAP_APPEND_PROPOSED" not in report
    assert "Recommended command: grind run" not in report
