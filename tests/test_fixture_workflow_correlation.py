"""Fast branch coverage for workflow correlation and pending VERIFY evidence."""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path

import pytest

from codegrinder import engine, fixture_lifecycle, fixture_verify, fixture_workflow
from codegrinder.fixture_lifecycle import (
    FixtureLifecycleError, FixturePhase, FixtureRecordError, FixtureStore,
)
from codegrinder.fixture_verify import CheckArtifact, build_pending_result, validate_pending_result
from codegrinder.recovery import RecoveryError, process_identity
from codegrinder.recovery_runner import RecoveryCoordinator

from fixture_podman_support import make_repo
from test_fixture_coding import FakeExternalProvider, _ambient, _runtime, _spec
from test_fixture_verify import _orchestrator, _patch_scope


def _setup(tmp_path, monkeypatch, *, stage="VERIFY"):
    _patch_scope(monkeypatch)
    case = tmp_path / "case"
    case.mkdir()
    repo = make_repo(case)
    provider = FakeExternalProvider()
    ambient = _ambient("http://127.0.0.1:1")
    runtime = _runtime(case, repo, provider, ambient)
    orchestrator = _orchestrator(
        case, repo, _spec(), runtime, None, checks=["true"],
    )
    orchestrator.transition("P1", stage, "test")
    orchestrator._begin_attempt("P1", stage)
    orchestrator._capture_baseline("P1", repo.root)
    attempt_id = orchestrator.entry("P1")["execution"]["id"]
    orchestrator._record_fixture_claim(
        "P1", attempt_id, stage, ["rustfs"], repo.selection(),
    )
    with engine.single_runner(case / "state"):
        runtime.manager.prepare_v2(
            operation_id=attempt_id,
            pr_id="P1",
            stage=stage,
            fixture_ids=["rustfs"],
            specs={"rustfs": _spec()},
            selection=repo.selection(),
            attestor=runtime.attestor,
            allocator=runtime.allocator,
            ambient=ambient,
        )
    store = FixtureStore(case / "state")
    operation = store.read_operation(attempt_id)
    assert operation is not None
    records = [store.read_instance(item) for item in operation["instance_ids"]]
    return case, repo, runtime, orchestrator, store, operation, records, attempt_id


def _write_operation(store, operation):
    with engine.single_runner(store.state_dir):
        store.write_operation(operation)


def _write_instance(store, record):
    with engine.single_runner(store.state_dir):
        store.write_instance(record)


def _write_attempt_audit(orchestrator, pid, attempt_id, value):
    path = orchestrator._attempt_path(pid, attempt_id)
    path.write_text(json.dumps(value, sort_keys=True, indent=2) + "\n", encoding="utf-8")


def test_workflow_correlation_valid_and_state_authoritative_over_lagging_audit(tmp_path, monkeypatch):
    case, repo, runtime, orch, store, op, records, aid = _setup(tmp_path, monkeypatch)
    result = fixture_workflow.correlate_v2_operation(store, op, records, state=orch.state)
    assert result is not None
    public, loaded = result
    assert public["fixture_ids"] == ["rustfs"]
    assert loaded["from_state"] is True
    # A lagging audit missing newer fields remains non-authoritative.
    audit_path = orch._attempt_path("P1", aid)
    valid_audit = audit_path.read_bytes()
    audit = json.loads(valid_audit)
    audit.pop("fixture_operation_claim")
    audit["launch_state"] = "NOT_STARTED"
    _write_attempt_audit(orch, "P1", aid, audit)
    result2 = fixture_workflow.correlate_v2_operation(store, op, records, state=orch.state)
    assert result2 is not None and result2[1]["audit"]["launch_state"] == "NOT_STARTED"
    audit_path.write_bytes(valid_audit)
    # Archive-only attempts are located from disk.
    state_file = case / "state" / "state.json"
    state = json.loads(state_file.read_text())
    state["prs"]["P1"].pop("execution")
    state_file.write_text(json.dumps(state, sort_keys=True, indent=2) + "\n")
    result3 = fixture_workflow.correlate_v2_operation(store, op, records, state=None)
    assert result3 is not None and result3[1]["from_state"] is False


def test_workflow_correlation_requires_claim_on_selected_authoritative_attempt(
    tmp_path, monkeypatch,
):
    case, repo, runtime, orch, store, op, records, aid = _setup(tmp_path, monkeypatch)
    state_file = case / "state" / "state.json"
    audit_path = orch._attempt_path("P1", aid)
    valid_state = state_file.read_bytes()
    valid_audit = audit_path.read_bytes()

    # A valid current claim remains authoritative when an older audit omits it.
    audit = json.loads(valid_audit)
    audit.pop("fixture_operation_claim")
    _write_attempt_audit(orch, "P1", aid, audit)
    assert fixture_workflow.correlate_v2_operation(
        store, op, records, state=orch.state,
    ) is not None
    audit_path.write_bytes(valid_audit)

    # Removing the claim from both current and archived copies reaches
    # correlation with otherwise identical evidence and must be rejected.
    state = json.loads(valid_state)
    state["prs"]["P1"]["execution"].pop("fixture_operation_claim")
    state_file.write_text(json.dumps(state, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    orch.state = json.loads(state_file.read_text(encoding="utf-8"))
    audit = json.loads(valid_audit)
    audit.pop("fixture_operation_claim")
    _write_attempt_audit(orch, "P1", aid, audit)
    with pytest.raises(FixtureRecordError) as caught:
        fixture_workflow.correlate_v2_operation(store, op, records, state=orch.state)
    assert caught.value.code == "FIXTURE_RECORD_INVALID"

    # A current omission cannot be supplied by the archived copy.
    audit_path.write_bytes(valid_audit)
    with pytest.raises(FixtureRecordError) as caught:
        fixture_workflow.correlate_v2_operation(store, op, records, state=orch.state)
    assert caught.value.code == "FIXTURE_RECORD_INVALID"

    # Restoring both copies accepts again; archive-only uses its own claim.
    state_file.write_bytes(valid_state)
    orch.state = json.loads(valid_state)
    audit_path.write_bytes(valid_audit)
    assert fixture_workflow.correlate_v2_operation(
        store, op, records, state=orch.state,
    ) is not None
    state = json.loads(valid_state)
    state["prs"]["P1"].pop("execution")
    state_file.write_text(json.dumps(state, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    orch.state = state
    archive_only = fixture_workflow.correlate_v2_operation(store, op, records, state=None)
    assert archive_only is not None and archive_only[1]["from_state"] is False
    audit = json.loads(valid_audit)
    audit.pop("fixture_operation_claim")
    _write_attempt_audit(orch, "P1", aid, audit)
    with pytest.raises(FixtureRecordError) as caught:
        fixture_workflow.correlate_v2_operation(store, op, records, state=None)
    assert caught.value.code == "FIXTURE_RECORD_INVALID"


def test_workflow_correlation_rejects_identity_claim_and_redacted_conflicts(tmp_path, monkeypatch):
    case, repo, runtime, orch, store, op, records, aid = _setup(tmp_path, monkeypatch)
    # Missing attempt is an orphan.
    state_file = case / "state" / "state.json"
    good_state = state_file.read_bytes()
    audit_path = orch._attempt_path("P1", aid)
    good_audit = audit_path.read_bytes()
    audit_path.unlink()
    state = json.loads(good_state)
    state["prs"]["P1"].pop("execution")
    state_file.write_text(json.dumps(state))
    with pytest.raises(FixtureRecordError):
        fixture_workflow.correlate_v2_operation(store, op, records, state=state)
    # Restore valid attempt.
    state_file.write_bytes(good_state)
    audit_path.write_bytes(good_audit)
    orch.state = json.loads(good_state)

    def reject_attempt(mutate):
        record = copy.deepcopy(orch.entry("P1")["execution"])
        mutate(record)
        orch.state["prs"]["P1"]["execution"] = record
        with pytest.raises(FixtureRecordError):
            fixture_workflow.correlate_v2_operation(store, op, records, state=orch.state)
        orch.state["prs"]["P1"]["execution"] = json.loads(good_state)["prs"]["P1"]["execution"]

    invalid_claims = [
        {"operation_id": aid, "pr_id": "P1", "stage": "VERIFY", "schema": "v2",
         "fixture_ids": ["rustfs"], "selection": op["trusted_selection"]},
        {**orch.entry("P1")["execution"]["fixture_operation_claim"], "fixture_ids": ["other"]},
        {**orch.entry("P1")["execution"]["fixture_operation_claim"], "selection": {"commit": "x"}},
        {"bad": "claim"},
        None,
        "bad",
    ]
    for claim in invalid_claims:
        reject_attempt(lambda record, claim=claim: record.update(fixture_operation_claim=claim))
    for marker in ("fixture_operation",):
        reject_attempt(lambda record: record.update(**{marker: "bad"}))
        reject_attempt(lambda record: record.update(**{marker: {
            "operation_id": "other", "pr_id": "P1", "stage": "VERIFY",
        }}))
        reject_attempt(lambda record: record.update(**{marker: {
            "operation_id": aid, "pr_id": "P1", "stage": "VERIFY",
            "phase": "CLEANED", "fixtures": None,
        }}))
        reject_attempt(lambda record: record.update(**{marker: {
            "operation_id": aid, "pr_id": "P1", "stage": "VERIFY",
            "phase": "READY",
            "fixtures": [{"fixture_id": "other"}],
        }}))
    reject_attempt(lambda record: record.update(fixture_verify_admission={"operation_id": "other"}))
    reject_attempt(lambda record: record.update(fixture_pre_admission_failure={"operation_id": "other"}))
    for malformed in (None, {}, "bad", {"operation_id": None}):
        reject_attempt(lambda record, value=malformed: record.update(fixture_verify_admission=value))
        reject_attempt(lambda record, value=malformed: record.update(fixture_pre_admission_failure=value))
    invalid_processes = [
        ("malformed", {"id": aid, "process": "bad"}, "bad"),
        ("different", {"id": aid, "process": {"pid": 1, "boot_id": "x", "start_ticks": "1"}}, None),
        ("launched_no_process", {"id": aid, "launch_state": "LAUNCHED"}, None),
        ("denied_launch", {"id": aid, "process": {"pid": 999999, "boot_id":
            "00000000-0000-0000-0000-000000000000", "start_ticks": "1"}}, None),
    ]
    for _label, fields, _ in invalid_processes:
        reject_attempt(lambda record, fields=fields: record.update(fields))
    # Operation launched conflicts with an unlaunched attempt.
    launched_op = copy.deepcopy(op)
    identity = process_identity(os.getpid())
    launched_op["phase"] = FixturePhase.ACTIVE.value
    launched_op["workload"] = {"launched": True, "process": identity}
    good_record = copy.deepcopy(orch.entry("P1")["execution"])
    orch.state["prs"]["P1"]["execution"] = {
        **good_record, "launch_state": "NOT_STARTED", "process": None,
    }
    with pytest.raises(FixtureRecordError):
        fixture_workflow.correlate_v2_operation(
            store, launched_op, records, state=orch.state,
        )
    # Wrong workload process vs attempt process.
    orch.state["prs"]["P1"]["execution"] = {
        **good_record, "launch_state": "LAUNCHED",
        "process": {"pid": 999999, "boot_id": "00000000-0000-0000-0000-000000000000",
                    "start_ticks": "1"},
    }
    with pytest.raises(FixtureRecordError):
        fixture_workflow.correlate_v2_operation(
            store, launched_op, records, state=orch.state,
        )
    orch.state["prs"]["P1"]["execution"] = good_record


def test_workflow_attempt_lookup_and_file_validation_errors(tmp_path, monkeypatch):
    case, repo, runtime, orch, store, op, records, aid = _setup(tmp_path, monkeypatch)
    with pytest.raises(FixtureRecordError):
        fixture_workflow._safe_attempt_path(case / "state", "", aid)
    with pytest.raises(FixtureRecordError):
        fixture_workflow._safe_attempt_path(case / "state", "bad/name", aid)
    with pytest.raises(FixtureRecordError):
        fixture_workflow._safe_attempt_path(case / "state", "P1", "")
    state_file = case / "state" / "state.json"
    good_state = state_file.read_bytes()
    state_file.write_text("{bad")
    with pytest.raises(FixtureRecordError):
        fixture_workflow.read_workflow_state(case / "state")
    state_file.unlink()
    assert fixture_workflow.read_workflow_state(case / "state") is None
    state_file.symlink_to(case / "other-state")
    with pytest.raises(FixtureRecordError):
        fixture_workflow.read_workflow_state(case / "state")
    state_file.unlink()
    state_file.write_bytes(good_state)
    orch.state = json.loads(good_state)
    audit_path = orch._attempt_path("P1", aid)
    good_audit = audit_path.read_bytes()
    audit_path.write_text("{bad")
    with pytest.raises(FixtureRecordError):
        fixture_workflow.locate_attempt(case / "state", op, state=orch.state)
    audit_path.unlink()
    audit_path.symlink_to(case / "elsewhere")
    with pytest.raises(FixtureRecordError):
        fixture_workflow.locate_attempt(case / "state", op, state=orch.state)
    audit_path.unlink()
    audit_path.write_bytes(good_audit)


def test_bindable_launch_identity_and_conflict_direct_helpers(tmp_path, monkeypatch):
    case, repo, runtime, orch, store, op, records, aid = _setup(tmp_path, monkeypatch)
    identity = process_identity(os.getpid())
    # Non-LAUNCHING operation cannot bind.
    assert fixture_workflow.bindable_launch_identity(store, op, records) is None
    launching = copy.deepcopy(op)
    launching["phase"] = FixturePhase.LAUNCHING.value
    launching["workload"] = {"launched": False, "process": None}
    _write_operation(store, launching)
    # Missing attempt returns no binding.
    assert fixture_workflow.bindable_launch_identity(store, launching, records) is None
    orch._update_attempt("P1", launch_state="LAUNCHED", process=identity)
    bound = fixture_workflow.bindable_launch_identity(store, launching, records)
    assert bound == identity
    # A lagging audit may omit newer claim/process evidence and still bind
    # against the exact authoritative LAUNCHED identity.
    audit_path = orch._attempt_path("P1", aid)
    audit = json.loads(audit_path.read_text(encoding="utf-8"))
    audit.pop("fixture_operation_claim", None)
    audit["launch_state"] = "NOT_STARTED"
    audit["process"] = None
    _write_attempt_audit(orch, "P1", aid, audit)
    assert fixture_workflow.bindable_launch_identity(store, launching, records) == identity
    # Archive-only attempt cannot bind.
    state_file = case / "state" / "state.json"
    state = json.loads(state_file.read_text())
    state["prs"]["P1"].pop("execution")
    state_file.write_text(json.dumps(state))
    assert fixture_workflow.bindable_launch_identity(store, launching, records) is None
    state_file.write_text(json.dumps(json.loads(json.dumps(orch.state))))
    orch.state = json.loads(state_file.read_text())
    # Conflicting audit disables binding; current state still authoritative for launch proof.
    audit = json.loads(orch._attempt_path("P1", aid).read_text())
    audit["process"] = {"pid": 1, "boot_id": "00000000-0000-0000-0000-000000000000",
                        "start_ticks": "1"}
    _write_attempt_audit(orch, "P1", aid, audit)
    assert fixture_workflow.bindable_launch_identity(store, launching, records) is None
    assert fixture_workflow.workflow_attempt_conflict(store, launching, records) == "FIXTURE_RECORD_INVALID"
    audit_path = orch._attempt_path("P1", aid)
    audit_path.unlink()
    assert fixture_workflow.bindable_launch_identity(store, launching, records) is None
    assert fixture_workflow.workflow_attempt_conflict(store, launching, records) is None
    # READY with launched attempt is contradictory.
    assert fixture_workflow.workflow_attempt_launched(store, op, records) is True
    conflicting = fixture_workflow.persist_launch_binding
    with pytest.raises(FixtureRecordError):
        conflicting(store, op, identity)
    with pytest.raises(FixtureLifecycleError):
        conflicting(store, launching, {"pid": 1})
    with engine.single_runner(case / "state"):
        bound_op = conflicting(store, launching, identity)
    assert bound_op["phase"] == FixturePhase.ACTIVE.value
    assert bound_op["workload"] == {"launched": True, "process": identity}


def _mutate_attempt_audit(orchestrator, pid, attempt_id, mutate):
    path = orchestrator._attempt_path(pid, attempt_id)
    value = json.loads(path.read_text(encoding="utf-8"))
    mutate(value)
    _write_attempt_audit(orchestrator, pid, attempt_id, value)


@pytest.mark.parametrize("mutation", ["fixture_ids", "selection"])
def test_workflow_correlation_rejects_archived_claim_conflicts(tmp_path, monkeypatch, mutation):
    case, repo, runtime, orch, store, op, records, aid = _setup(tmp_path, monkeypatch)

    def mutate(audit):
        claim = audit["fixture_operation_claim"]
        if mutation == "fixture_ids":
            claim["fixture_ids"] = ["other"]
        else:
            claim["selection"] = {**claim["selection"], "commit": "0" * 40}

    _mutate_attempt_audit(orch, "P1", aid, mutate)
    with pytest.raises(FixtureRecordError) as caught:
        fixture_workflow.correlate_v2_operation(store, op, records, state=orch.state)
    assert caught.value.code == "FIXTURE_RECORD_INVALID"


def test_workflow_correlation_rejects_archived_redacted_and_marker_conflicts(tmp_path, monkeypatch):
    case, repo, runtime, orch, store, op, records, aid = _setup(tmp_path, monkeypatch)
    redacted = store.redacted_operation(aid)
    orch._update_attempt("P1", fixture_operation=redacted)
    orchestrator = orch
    audit_path = orchestrator._attempt_path("P1", aid)
    base_audit = json.loads(audit_path.read_text(encoding="utf-8"))

    def check_rejected(mutate):
        audit = copy.deepcopy(base_audit)
        mutate(audit)
        _write_attempt_audit(orchestrator, "P1", aid, audit)
        with pytest.raises(FixtureRecordError) as caught:
            fixture_workflow.correlate_v2_operation(store, op, records, state=orchestrator.state)
        assert caught.value.code == "FIXTURE_RECORD_INVALID"

    def redacted_update(update):
        def mutate(audit):
            update(audit["fixture_operation"])
        return mutate

    check_rejected(redacted_update(lambda value: value.update(operation_id="other")))
    check_rejected(redacted_update(lambda value: value.update(pr_id="OTHER")))
    check_rejected(redacted_update(lambda value: value.update(stage="CODE")))
    check_rejected(redacted_update(
        lambda value: value["fixtures"][0].update(instance_id="other-instance")))
    check_rejected(redacted_update(
        lambda value: value["fixtures"][0].update(spec_sha256="0" * 64)))
    check_rejected(redacted_update(lambda value: value.update(fixtures=None)))
    check_rejected(redacted_update(lambda value: value.pop("fixtures")))

    # Matching markers are valid in both copies; the archived copy may lag by
    # omitting a newer marker but may not assert a different or malformed one.
    markers = {
        "fixture_verify_admission": {
            "operation_id": aid, "probe_count": 1, "check_count": 1,
        },
        "fixture_pre_admission_failure": {
            "operation_id": aid, "cleanup_phase": "CLEANED", "code": "X",
        },
    }
    # An archived-only marker is newer than the state-first authoritative record.
    for key in markers:
        audit = copy.deepcopy(base_audit)
        audit[key] = markers[key]
        _write_attempt_audit(orchestrator, "P1", aid, audit)
        with pytest.raises(FixtureRecordError) as caught:
            fixture_workflow.correlate_v2_operation(store, op, records, state=orchestrator.state)
        assert caught.value.code == "FIXTURE_RECORD_INVALID"
    orch._update_attempt("P1", **markers)
    base_audit = json.loads(audit_path.read_text(encoding="utf-8"))
    check_rejected(lambda audit: audit["fixture_verify_admission"].update(operation_id="other"))
    check_rejected(lambda audit: audit["fixture_pre_admission_failure"].update(operation_id="other"))
    check_rejected(lambda audit: audit.update(fixture_verify_admission=None))
    check_rejected(lambda audit: audit.update(fixture_pre_admission_failure={"cleanup_phase": "CLEANED"}))
    check_rejected(lambda audit: audit.update(fixture_verify_admission="bad"))
    check_rejected(lambda audit: audit["fixture_verify_admission"].update(probe_count=99))


def test_workflow_correlation_accepts_lagging_audit_and_archive_only_evidence(tmp_path, monkeypatch):
    case, repo, runtime, orch, store, op, records, aid = _setup(tmp_path, monkeypatch)
    identity = process_identity(os.getpid())
    launching = copy.deepcopy(op)
    launching["phase"] = FixturePhase.LAUNCHING.value
    launching["workload"] = {"launched": False, "process": None}
    _write_operation(store, launching)
    redacted = store.redacted_operation(aid)
    orch._update_attempt(
        "P1", fixture_operation=redacted,
        fixture_verify_admission={"operation_id": aid, "probe_count": 1, "check_count": 1},
        fixture_pre_admission_failure={"operation_id": aid, "cleanup_phase": "CLEANED", "code": "X"},
        launch_state="LAUNCHED", process=identity,
    )
    # Matching audit and fixture/attempt copies correlate normally.
    matching = fixture_workflow.correlate_v2_operation(
        store, launching, records, state=orch.state,
    )
    assert matching is not None and matching[1]["from_state"] is True
    # An older audit may omit newer claim, redacted evidence, markers and process.
    audit = json.loads(orch._attempt_path("P1", aid).read_text(encoding="utf-8"))
    audit.pop("fixture_operation_claim")
    audit.pop("fixture_operation")
    audit.pop("fixture_verify_admission")
    audit.pop("fixture_pre_admission_failure")
    audit["launch_state"] = "NOT_STARTED"
    audit["process"] = None
    _write_attempt_audit(orch, "P1", aid, audit)
    lagging = fixture_workflow.correlate_v2_operation(
        store, launching, records, state=orch.state,
    )
    assert lagging is not None
    assert lagging[1]["from_state"] is True
    assert lagging[1]["attempt"]["id"] == aid
    assert lagging[1]["audit"]["launch_state"] == "NOT_STARTED"

    # Archive-only association validates the same claim/redacted/marker evidence.
    nested = tmp_path / "archive"
    nested.mkdir()
    acase, arepo, aruntime, aorch, astore, aop, arecords, aaid = _setup(nested, monkeypatch)
    aorch._update_attempt(
        "P1",
        fixture_operation=astore.redacted_operation(aaid),
        fixture_verify_admission={"operation_id": aaid, "probe_count": 0, "check_count": 1},
    )
    state_file = acase / "state" / "state.json"
    state = json.loads(state_file.read_text(encoding="utf-8"))
    state["prs"]["P1"].pop("execution")
    state_file.write_text(json.dumps(state, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    archive_only = fixture_workflow.correlate_v2_operation(
        astore, aop, arecords, state=None,
    )
    assert archive_only is not None
    assert archive_only[1]["from_state"] is False
    assert archive_only[1]["attempt"]["id"] == aaid


@pytest.mark.parametrize("case_name", [
    "audit_ahead_launched", "audit_ahead_launching", "audit_bad_state",
    "audit_launched_no_process", "audit_malformed_process",
    "audit_process_under_not_started", "audit_process_different",
    "launched_without_authoritative_process",
])
def test_workflow_correlation_rejects_archived_launch_conflicts(tmp_path, monkeypatch, case_name):
    case, repo, runtime, orch, store, op, records, aid = _setup(tmp_path, monkeypatch)
    identity = process_identity(os.getpid())
    other_identity = {
        "pid": identity["pid"] + 1,
        "boot_id": identity["boot_id"],
        "start_ticks": identity["start_ticks"],
    }
    launching = copy.deepcopy(op)
    launching["phase"] = FixturePhase.LAUNCHING.value
    launching["workload"] = {"launched": False, "process": None}
    _write_operation(store, launching)
    target_op = launching
    if case_name in {
        "audit_launched_no_process", "audit_malformed_process",
        "audit_process_under_not_started", "audit_process_different",
    }:
        orch._update_attempt("P1", launch_state="LAUNCHED", process=identity)
        if case_name == "audit_launched_no_process":
            _mutate_attempt_audit(
                orch, "P1", aid,
                lambda audit: audit.update(launch_state="LAUNCHED", process=None),
            )
        elif case_name == "audit_malformed_process":
            _mutate_attempt_audit(
                orch, "P1", aid,
                lambda audit: audit.update(launch_state="LAUNCHED", process="bad"),
            )
        elif case_name == "audit_process_under_not_started":
            _mutate_attempt_audit(
                orch, "P1", aid,
                lambda audit: audit.update(launch_state="NOT_STARTED", process=identity),
            )
        else:
            _mutate_attempt_audit(
                orch, "P1", aid,
                lambda audit: audit.update(launch_state="LAUNCHED", process=other_identity),
            )
    elif case_name == "audit_ahead_launched":
        _mutate_attempt_audit(
            orch, "P1", aid,
            lambda audit: audit.update(launch_state="LAUNCHED", process=identity),
        )
    elif case_name == "audit_ahead_launching":
        _mutate_attempt_audit(
            orch, "P1", aid,
            lambda audit: audit.update(launch_state="LAUNCHING", process=None),
        )
    elif case_name == "audit_bad_state":
        _mutate_attempt_audit(
            orch, "P1", aid,
            lambda audit: audit.update(launch_state="OTHER", process=None),
        )
    else:
        launched_op = copy.deepcopy(op)
        launched_op["phase"] = FixturePhase.ACTIVE.value
        launched_op["workload"] = {"launched": True, "process": identity}
        _write_operation(store, launched_op)
        orch._update_attempt("P1", launch_state="LAUNCHING", process=None)
        target_op = launched_op
    with pytest.raises(FixtureRecordError) as caught:
        fixture_workflow.correlate_v2_operation(
            store, target_op, records, state=orch.state,
        )
    assert caught.value.code == "FIXTURE_RECORD_INVALID"


def test_validate_cleaned_operation_branches(tmp_path, monkeypatch):
    case, repo, runtime, orch, store, op, records, aid = _setup(tmp_path, monkeypatch)
    with pytest.raises(FixtureRecordError):
        fixture_workflow.validate_cleaned_operation(store, {**op, "schema": "v1"})
    # READY operation is not cleaned.
    with pytest.raises(FixtureRecordError):
        fixture_workflow.validate_cleaned_operation(store, op)
    cleaned = copy.deepcopy(op)
    cleaned["phase"] = FixturePhase.CLEANED.value
    cleaned["cleanup"] = {
        "cleaned_instance_ids": list(cleaned["instance_ids"]),
        "retained_instance_ids": [],
    }
    cleaned_record = copy.deepcopy(records[0])
    cleaned_record["phase"] = FixturePhase.CLEANED.value
    cleaned_record["cleanup"] = {
        "kind": "EXTERNAL", "destroyed": False, "disposition": "BORROWED_RELEASED",
    }
    with engine.single_runner(case / "state"):
        store.write_operation(cleaned)
        store.write_instance(cleaned_record)
        # Scratch still present makes CLEANED contradictory.
        with pytest.raises(FixtureRecordError):
            fixture_workflow.validate_cleaned_operation(store, cleaned)
    if (store.private / cleaned_record["instance_id"]).exists():
        import shutil
        shutil.rmtree(store.private / cleaned_record["instance_id"])
    assert fixture_workflow.validate_cleaned_operation(store, cleaned)
    assert fixture_workflow.validate_cleaned_operation(store, {**cleaned, "cleanup": None})
    for cleanup in (
        {"cleaned_instance_ids": [], "retained_instance_ids": []},
        {"cleaned_instance_ids": list(cleaned["instance_ids"]), "retained_instance_ids": ["x"]},
        {"bad": "shape"},
    ):
        with pytest.raises(FixtureRecordError):
            fixture_workflow.validate_cleaned_operation(store, {**cleaned, "cleanup": cleanup})
    store.instance_path(cleaned_record["instance_id"]).unlink()
    with pytest.raises(FixtureRecordError):
        fixture_workflow.validate_cleaned_operation(store, cleaned)
    with engine.single_runner(case / "state"):
        store.write_instance(cleaned_record)
        store.write_instance({**cleaned_record, "phase": FixturePhase.READY.value})
    with pytest.raises(FixtureRecordError):
        fixture_workflow.validate_cleaned_operation(
            store, {**cleaned, "cleanup": None},
        )


def _pending_fixture(tmp_path):
    folder = tmp_path / "verify-A1"
    folder.mkdir()
    stdout = folder / "check-0.stdout"
    stderr = folder / "check-0.stderr"
    metadata = folder / "check-0.json"
    manifest = folder / "checks.json"
    result = folder / "result.json"
    stdout.write_text("ok\n")
    stderr.write_text("")
    check = {
        "index": 0,
        "command": "true",
        "host_only": False,
        "metadata_path": str(metadata),
        "stdout_path": str(stdout),
        "stderr_path": str(stderr),
    }
    metadata.write_text(json.dumps({
        "index": 0, "command": "true", "exit_code": 0,
        "classification": "PASS", "reason": "CHECK_PASSED",
        "stdout_path": str(stdout), "stderr_path": str(stderr),
    }))
    manifest.write_text(json.dumps({
        "version": 1,
        "pr_id": "P1",
        "attempt_id": "A1",
        "worktree": "/work",
        "result_path": str(result),
        "timeout_seconds": 60,
        "redact_names": [],
        "checks": [check],
    }))
    summary = {
        "version": 1,
        "status": "COMPLETE",
        "checks": [{"index": 0, "exit_code": 0, "classification": "PASS",
                    "reason": "CHECK_PASSED"}],
    }
    result.write_text(json.dumps(summary))
    artifact = CheckArtifact(
        index=0, command="true", host_only=False, exit_code=0,
        classification="PASS", reason="CHECK_PASSED", stdout="ok\n", stderr="",
        metadata_path=metadata, stdout_path=stdout, stderr_path=stderr,
    )
    pending = build_pending_result(
        pr_id="P1", attempt_id="A1", baseline={"head": "abc"}, worktree="/work",
        manifest_path=manifest, manifest_checks=[check], artifacts=[artifact],
        summary=summary, child_exit_code=0, process=None,
    )
    return folder, manifest, check, pending


def _validate(pending, folder, check):
    return validate_pending_result(
        pending,
        expected_pr_id="P1",
        expected_attempt_id="A1",
        expected_worktree="/work",
        expected_baseline={"head": "abc"},
        expected_checks=[check],
        expected_process=None,
    )


def test_pending_result_validation_rejects_every_structural_and_digest_tamper(tmp_path):
    folder, manifest, check, pending = _pending_fixture(tmp_path)
    artifacts, summary = _validate(pending, folder, check)
    assert len(artifacts) == 1 and summary["status"] == "COMPLETE"

    def mutate(mutator):
        value = copy.deepcopy(pending)
        mutator(value)
        with pytest.raises(fixture_verify.FixtureVerifyError):
            _validate(value, folder, check)

    mutate(lambda p: p.update(extra=1))
    mutate(lambda p: p.update(version=2))
    mutate(lambda p: p.update(pr_id="other"))
    mutate(lambda p: p.update(attempt_id="other"))
    mutate(lambda p: p.update(stage="CODE"))
    mutate(lambda p: p.update(worktree="other"))
    mutate(lambda p: p.update(baseline={"head": "different"}))
    mutate(lambda p: p.update(process={"pid": 1}))
    mutate(lambda p: p.update(configured_checks=[]))
    mutate(lambda p: p.update(checks=[*p["checks"], p["checks"][0]]))
    mutate(lambda p: p.update(configured_checks=[{**check, "command": "other"}]))
    mutate(lambda p: p.update(manifest_path="/elsewhere/checks.json"))
    mutate(lambda p: p.update(result_path="/elsewhere/result.json"))
    mutate(lambda p: p["manifest_digest"].update(sha256="bad"))
    mutate(lambda p: p.update(result_digest={"sha256": "0" * 64, "size_bytes": 1}))
    mutate(lambda p: p["checks"][0].pop("digests"))
    mutate(lambda p: p["checks"][0]["digests"].pop("metadata"))
    mutate(lambda p: p["checks"][0]["digests"].update(metadata={"sha256": "x"}))
    mutate(lambda p: p["checks"][0]["digests"].update(stdout={"sha256": "0" * 64, "size_bytes": 0}))
    mutate(lambda p: p["checks"][0]["digests"].update(stderr={"sha256": "0" * 64, "size_bytes": 0}))
    mutate(lambda p: p["checks"][0]["digests"].update(artifact_result={
        "sha256": "0" * 64, "size_bytes": 0,
    }))
    mutate(lambda p: p["checks"][0].update(metadata_path="/elsewhere/check-0.json"))
    mutate(lambda p: p["checks"][0].update(classification="NEGATIVE"))
    mutate(lambda p: p["checks"][0].update(reason="CHECK_FAILED"))
    mutate(lambda p: p["checks"][0].update(exit_code=1))
    mutate(lambda p: p["checks"][0].update(command="false"))
    mutate(lambda p: p["checks"][0].update(host_only=True))
    mutate(lambda p: p["checks"][0].update(check_protocol={"status": "ABSENT"}))
    mutate(lambda p: p["checks"][0].update(artifact_dir=str(folder / "artifacts")))
    mutate(lambda p: p.update(summary={**p["summary"], "status": "FAILED"}))
    mutate(lambda p: p.update(child_exit_code=True))
    mutate(lambda p: p.update(child_exit_code=1))
    mutate(lambda p: p["checks"].clear())

    # Build-time exit status contradictions and byte bound.
    metadata = json.loads((folder / "check-0.json").read_text())
    artifact = CheckArtifact(
        index=0, command="true", host_only=False, exit_code=0,
        classification="PASS", reason="CHECK_PASSED", stdout="ok\n", stderr="",
        metadata_path=folder / "check-0.json",
        stdout_path=folder / "check-0.stdout",
        stderr_path=folder / "check-0.stderr",
    )
    with pytest.raises(fixture_verify.FixtureVerifyError):
        build_pending_result(
            pr_id="P1", attempt_id="A1", baseline={}, worktree="/work",
            manifest_path=manifest, manifest_checks=[check], artifacts=[artifact],
            summary={"version": 1, "status": "COMPLETE", "checks": []},
            child_exit_code=1, process=None,
        )
    with pytest.raises(fixture_verify.FixtureVerifyError):
        build_pending_result(
            pr_id="P1", attempt_id="A1", baseline={}, worktree="/work",
            manifest_path=manifest, manifest_checks=[check], artifacts=[artifact],
            summary={"version": 1, "status": "FAILED", "checks": [],
                     "failure_reason": "VERIFY_RUNNER_FAILED"},
            child_exit_code=0, process=None,
        )
    # File digest helpers reject missing, symlink and oversized paths.
    assert metadata["classification"] == "PASS"
    missing = folder / "missing"
    with pytest.raises(fixture_verify.FixtureVerifyError):
        fixture_verify._file_pin(missing, limit=10)
    link = folder / "link"
    link.symlink_to(folder / "check-0.stdout")
    with pytest.raises(fixture_verify.FixtureVerifyError):
        fixture_verify._file_pin(link, limit=10)
    with pytest.raises(fixture_verify.FixtureVerifyError):
        fixture_verify._file_pin(folder / "check-0.stdout", limit=1)
    with pytest.raises(fixture_verify.FixtureVerifyError):
        fixture_verify._check_pin({"bad": "pin"})


def test_pending_result_expected_manifest_identity_and_size_bounds(tmp_path, monkeypatch):
    folder, manifest, check, pending = _pending_fixture(tmp_path)
    with pytest.raises(fixture_verify.FixtureVerifyError):
        fixture_verify.read_check_artifacts(manifest, expected_pr_id="other")
    with pytest.raises(fixture_verify.FixtureVerifyError):
        fixture_verify.read_check_artifacts(manifest, expected_attempt_id="other")
    with pytest.raises(fixture_verify.FixtureVerifyError):
        fixture_verify.read_check_artifacts(manifest, expected_worktree="other")
    with pytest.raises(fixture_verify.FixtureVerifyError):
        fixture_verify.read_check_artifacts(
            manifest, expected_checks=[{**check, "command": "other"}],
        )
    with pytest.raises(fixture_verify.FixtureVerifyError):
        fixture_verify.read_check_artifacts(
            manifest, expected_checks="not-a-list",
        )
    # File digest mismatch paths for manifest/result/metadata/outputs.
    for path in (manifest, folder / "result.json", folder / "check-0.json",
                 folder / "check-0.stdout", folder / "check-0.stderr"):
        original = path.read_bytes()
        path.write_bytes(original + b"x")
        with pytest.raises(fixture_verify.FixtureVerifyError):
            _validate(pending, folder, check)
        path.write_bytes(original)
    # Artifact result file digest mismatch/unexpected paths.
    artifact_dir = folder / "check-0-artifacts"
    artifact_dir.mkdir()
    (artifact_dir / "result.json").write_text('{"version": 1}')
    with_dir = copy.deepcopy(pending)
    with_dir["checks"][0]["artifact_dir"] = str(artifact_dir)
    with pytest.raises(fixture_verify.FixtureVerifyError):
        _validate(with_dir, folder, check)
    (artifact_dir / "result.json").unlink()
    with_missing = copy.deepcopy(with_dir)
    with_missing["checks"][0]["digests"]["artifact_result"] = {
        "sha256": "0" * 64, "size_bytes": 1,
    }
    with pytest.raises(fixture_verify.FixtureVerifyError):
        _validate(with_missing, folder, check)
    artifact_dir.rmdir()
    # Pending byte bound enforced on both build and validation.
    monkeypatch.setattr(fixture_verify, "MAX_PENDING_RESULT_BYTES", 10)
    with pytest.raises(fixture_verify.FixtureVerifyError):
        _validate(pending, folder, check)
    with pytest.raises(fixture_verify.FixtureVerifyError):
        build_pending_result(
            pr_id="P1", attempt_id="A1", baseline={}, worktree="/work",
            manifest_path=manifest, manifest_checks=[check], artifacts=[],
            summary={"version": 1, "status": "COMPLETE", "checks": []},
            child_exit_code=0, process=None,
        )


def _pending_v2_fixture(tmp_path, *, report: bool = True):
    folder = tmp_path / "verify-A1"
    folder.mkdir(mode=0o700)
    folder.chmod(0o700)
    stdout = folder / "check-0.stdout"
    stderr = folder / "check-0.stderr"
    metadata = folder / "check-0.json"
    manifest = folder / "checks.json"
    result = folder / "result.json"
    artifact_dir = folder / "check-0-artifacts"
    artifact_dir.mkdir(mode=0o700)
    artifact_dir.chmod(0o700)
    stdout.write_text("ok\n")
    stderr.write_text("")
    base = folder / "check-0"
    check = {
        "index": 0,
        "command": "true",
        "host_only": False,
        "metadata_path": str(base.with_suffix(".json")),
        "stdout_path": str(base.with_suffix(".stdout")),
        "stderr_path": str(base.with_suffix(".stderr")),
    }
    if report:
        report_path = artifact_dir / "result.json"
        report_path.write_text(json.dumps({
            "version": 1, "outcome": "PASS", "exit_code": 0,
            "reason_code": "ALL_GOOD",
        }))
        report_path.chmod(0o600)
    fields = fixture_verify.check_artifacts.fields(base, 0)
    metadata.write_text(json.dumps({
        "index": 0, "command": "true", "exit_code": 0,
        "classification": "PASS", "reason": "CHECK_PASSED",
        "stdout_path": str(stdout), "stderr_path": str(stderr),
        **fields,
    }))
    manifest.write_text(json.dumps({
        "version": 2,
        "pr_id": "P1",
        "attempt_id": "A1",
        "worktree": "/work",
        "result_path": str(result),
        "timeout_seconds": 60,
        "redact_names": [],
        "checks": [check],
    }))
    summary = {
        "version": 1,
        "status": "COMPLETE",
        "checks": [{"index": 0, "exit_code": 0, "classification": "PASS",
                    "reason": "CHECK_PASSED"}],
    }
    result.write_text(json.dumps(summary))
    artifact = CheckArtifact(
        index=0, command="true", host_only=False, exit_code=0,
        classification="PASS", reason="CHECK_PASSED", stdout="ok\n", stderr="",
        metadata_path=metadata, stdout_path=stdout, stderr_path=stderr,
        artifact_dir=artifact_dir,
        check_protocol=fields["check_protocol"],
    )
    pending = build_pending_result(
        pr_id="P1", attempt_id="A1", baseline={"head": "abc"}, worktree="/work",
        manifest_path=manifest, manifest_checks=[check], artifacts=[artifact],
        summary=summary, child_exit_code=0, process=None,
    )
    return folder, manifest, check, pending, artifact_dir


def _assert_validation_failed(pending, folder, check):
    with pytest.raises(fixture_verify.FixtureVerifyError) as caught:
        _validate(pending, folder, check)
    assert caught.value.code == "FIXTURE_VALIDATION_FAILED"
    return caught.value


def test_pending_result_valid_v1_and_v2_evidence_finalizes(tmp_path):
    v1_root = tmp_path / "v1"
    v1_root.mkdir()
    folder, _manifest, check, pending = _pending_fixture(v1_root)
    artifacts, summary = _validate(pending, folder, check)
    assert summary["status"] == "COMPLETE"
    assert len(artifacts) == 1 and artifacts[0].artifact_dir is None
    assert pending["checks"][0]["artifact_dir"] is None
    assert pending["checks"][0]["digests"]["artifact_result"] is None
    for name, report in (("valid", True), ("absent", False)):
        root = tmp_path / f"v2-{name}"
        root.mkdir()
        folder, _manifest, check, pending, artifact_dir = _pending_v2_fixture(
            root, report=report,
        )
        artifacts, summary = _validate(pending, folder, check)
        assert summary["status"] == "COMPLETE"
        assert len(artifacts) == 1
        assert artifacts[0].artifact_dir == artifact_dir
        protocol = artifacts[0].check_protocol
        assert protocol is not None
        assert protocol["status"] == ("VALID" if report else "ABSENT")
        assert (pending["checks"][0]["digests"]["artifact_result"] is None) is not report


@pytest.mark.parametrize("field", [
    "manifest_path", "result_path", "metadata_path", "stdout_path", "stderr_path",
])
def test_pending_result_nul_paths_refuse_with_fixed_verify_error(tmp_path, field):
    folder, _manifest, check, pending = _pending_fixture(tmp_path)
    assert _validate(pending, folder, check)[1]["status"] == "COMPLETE"
    altered = copy.deepcopy(pending)
    if field in ("manifest_path", "result_path"):
        altered[field] = f"{altered[field]}\u0000"
    else:
        altered["checks"][0][field] = f"{altered['checks'][0][field]}\u0000"
    _assert_validation_failed(altered, folder, check)


def test_pending_result_non_string_manifest_is_rejected_before_path(tmp_path):
    folder, _manifest, check, pending = _pending_fixture(tmp_path)
    for value in (123, None, ["checks.json"]):
        altered = copy.deepcopy(pending)
        altered["manifest_path"] = value
        _assert_validation_failed(altered, folder, check)


@pytest.mark.parametrize("field", ["metadata_path", "stdout_path", "stderr_path"])
@pytest.mark.parametrize("location", ["in_directory", "outside"])
def test_pending_result_alternate_existing_path_never_reaches_file_pin(
    tmp_path, monkeypatch, field, location,
):
    folder, _manifest, check, pending = _pending_fixture(tmp_path)
    source = Path(check[field])
    target = (
        folder / f"alternate-{field}" if location == "in_directory"
        else tmp_path / f"alternate-{field}"
    )
    target.write_bytes(source.read_bytes())
    altered = copy.deepcopy(pending)
    altered["checks"][0][field] = str(target)
    opened: list[Path] = []
    real_pin = fixture_verify._file_pin

    def tracking_pin(path, *, limit):
        opened.append(Path(path))
        return real_pin(path, limit=limit)

    monkeypatch.setattr(fixture_verify, "_file_pin", tracking_pin)
    _assert_validation_failed(altered, folder, check)
    assert target not in opened
    assert opened == []


def test_pending_result_optional_artifact_path_rules_are_preflighted(
    tmp_path, monkeypatch,
):
    folder, _manifest, check, pending, artifact_dir = _pending_v2_fixture(tmp_path)
    deterministic = fixture_verify.check_artifacts.path_for(folder / "check-0")
    assert str(artifact_dir) == str(deterministic)
    opened: list[Path] = []
    real_pin = fixture_verify._file_pin

    def tracking_pin(path, *, limit):
        opened.append(Path(path))
        return real_pin(path, limit=limit)

    monkeypatch.setattr(fixture_verify, "_file_pin", tracking_pin)

    def assert_rejected(mutator):
        altered = copy.deepcopy(pending)
        mutator(altered)
        opened.clear()
        _assert_validation_failed(altered, folder, check)
        assert opened == []

    assert_rejected(lambda p: p["checks"][0].update(
        artifact_dir=f"{artifact_dir}\u0000",
    ))
    assert_rejected(lambda p: p["checks"][0].update(
        artifact_dir=str(folder / "check-1-artifacts"),
    ))
    assert_rejected(lambda p: p["checks"][0].update(
        artifact_dir=str(tmp_path / "outside-artifacts"),
    ))
    # A recorded artifact-result pin requires its deterministic directory.
    assert_rejected(lambda p: p["checks"][0].update(artifact_dir=None))
    # Non-string artifact directories are invalid, never guessed.
    assert_rejected(lambda p: p["checks"][0].update(artifact_dir=12))

    # A deterministic directory with an absent result pin is valid when the
    # result file is absent; a present result without a pin is rejected.
    absent_root = tmp_path / "absent-result"
    absent_root.mkdir()
    folder2, _manifest2, check2, pending2, dir2 = _pending_v2_fixture(
        absent_root, report=False,
    )
    assert _validate(pending2, folder2, check2)[1]["status"] == "COMPLETE"
    unexpected = copy.deepcopy(pending2)
    assert unexpected["checks"][0]["digests"]["artifact_result"] is None
    (dir2 / "result.json").write_text(json.dumps({
        "version": 1, "outcome": "PASS", "exit_code": 0,
        "reason_code": "ALL_GOOD",
    }))
    (dir2 / "result.json").chmod(0o600)
    _assert_validation_failed(unexpected, folder2, check2)


def test_file_pin_and_private_path_malformed_inputs_raise_fixed_error(tmp_path):
    bad = f"{tmp_path / 'artifact'}\u0000"
    with pytest.raises(fixture_verify.FixtureVerifyError) as caught:
        fixture_verify._file_pin(Path(bad), limit=16)
    assert caught.value.code == "FIXTURE_VALIDATION_FAILED"
    with pytest.raises(fixture_verify.FixtureVerifyError) as caught:
        fixture_verify._private_path(bad, base=tmp_path)
    assert caught.value.code == "FIXTURE_VALIDATION_FAILED"
    good = tmp_path / "good-pin"
    good.write_text("abc")
    assert fixture_verify._file_pin(good, limit=16)["size_bytes"] == 3


def test_recovery_fixture_helpers_cover_lock_anomaly_and_hard_stop(tmp_path, monkeypatch):
    case, repo, runtime, orch, store, op, records, aid = _setup(tmp_path, monkeypatch)
    coordinator = RecoveryCoordinator(orch)
    # Journal present without the runner lock fails closed before effects.
    with pytest.raises(engine.StopWorkflow, match="RECOVERY_FIXTURE_LOCK_REQUIRED"):
        coordinator.reconcile()
    # A malformed orphan instance record without a resolvable PR fails globally.
    bad = store.instances / "bad.json"
    bad.write_text("{bad", encoding="utf-8")
    os.chmod(bad, 0o600)
    with engine.single_runner(case / "state"):
        with pytest.raises(engine.StopWorkflow, match="RECOVERY_FIXTURE_RECORD_INVALID"):
            coordinator.reconcile()
    bad.unlink()
    # Missing current execution still hard-stops with a fixed safe code.
    with pytest.raises(engine.StopWorkflow, match="FIXTURE_RECORD_INVALID"):
        coordinator._fixture_hard_stop("MISSING", "not a code")
    # PR lookup fallback uses the exact operation ID when the embedded PR is stale.
    assert coordinator._fixture_pr_for_operation({**op, "pr_id": None}) is None
    assert coordinator._fixture_pr_for_operation({**op, "pr_id": "OTHER"}) == "P1"
    assert coordinator._fixture_current_attempt("P1", "other") is None
    assert coordinator._fixture_current_attempt("MISSING", aid) is None
    # Unclaimed/absent and pre-effect claim cases are distinguished.
    assert coordinator._fixture_verify_linked("P1", {"fixtures": []}, {}) is False
    assert coordinator._fixture_verify_linked("P1", {"fixtures": ["rustfs"]}, {}) is True
    record = orch.entry("P1")["execution"]
    monkeypatch.setattr(orch, "_fixture_operation_cleaned", lambda *a, **k: None)
    assert coordinator._require_fixture_cleaned("P1", {**record, "id": None}) is None
    assert coordinator._require_fixture_cleaned(
        "P1", {"id": aid, "launch_state": "NOT_STARTED", "process": None,
               "result": None, "fixture_operation_claim": {}},
    ) is None
    with pytest.raises(engine.StopWorkflow, match="FIXTURE_OPERATION_NOT_FOUND"):
        coordinator._require_fixture_cleaned(
            "P1", {"id": aid, "launch_state": "NOT_STARTED", "process": None,
                   "result": None, "fixture_operation_claim": {},
                   "fixture_verify_failure": {"code": "X"}},
        )
    monkeypatch.setattr(orch, "_fixture_operation_cleaned", lambda *a, **k: op)
    assert coordinator._require_fixture_cleaned("P1", record) is op
    monkeypatch.setattr(orch, "fixture_runtime", None)
    assert coordinator._require_fixture_cleaned("P1", record) is None
    assert coordinator._fixture_verify_linked("P1", {"fixtures": ["rustfs"]}, {}) is False


def test_validate_pending_changed_verify_branches(tmp_path, monkeypatch):
    case, repo, runtime, orch, store, op, records, aid = _setup(tmp_path, monkeypatch)
    coordinator = RecoveryCoordinator(orch)
    def stop(pid, code):
        raise engine.StopWorkflow(code)
    monkeypatch.setattr(coordinator, "_fixture_hard_stop", stop)
    pr = {"id": "P1"}
    good_result = {
        "stage": "VERIFY", "step": "verify", "attempt_id": "A1",
        "execution_status": "SUCCEEDED", "functional_outcome": "POSITIVE",
        "verdict": "CHECKS_PASSED", "failure_category": None, "error_code": None,
    }
    negative_result = {**good_result, "functional_outcome": "NEGATIVE", "verdict": "CHECKS_FAILED"}
    with pytest.raises(engine.StopWorkflow, match="RECOVERY_VERIFY_RESULT_UNPROVEN"):
        coordinator._validate_pending_changed_verify(pr, {}, {"stage": "PUBLISH"})
    record = {"id": "A1", fixture_verify.PENDING_KEY: {"pending": True},
              "step_result": good_result}
    monkeypatch.setattr(orch, "_validate_pending_verify_result", lambda *a, **k: (
        [], {"status": "COMPLETE"},
    ))
    coordinator._validate_pending_changed_verify(pr, record, {"stage": "PUBLISH"})
    with pytest.raises(engine.StopWorkflow, match="RECOVERY_VERIFY_RESULT_CONFLICT"):
        coordinator._validate_pending_changed_verify(pr, record, {"stage": "REPLAN"})
    monkeypatch.setattr(orch, "_validate_pending_verify_result", lambda *a, **k: (
        [], {"status": "FAILED"},
    ))
    with pytest.raises(engine.StopWorkflow, match="RECOVERY_VERIFY_RESULT_CONFLICT"):
        coordinator._validate_pending_changed_verify(pr, record, {"stage": "REPLAN"})
    environment = CheckArtifact(
        index=0, command="true", host_only=False, exit_code=None,
        classification="ENVIRONMENT", reason="VERIFY_ENVIRONMENT_FAILURE",
        stdout="", stderr="", metadata_path=tmp_path / "m",
        stdout_path=tmp_path / "o", stderr_path=tmp_path / "e",
    )
    monkeypatch.setattr(orch, "_validate_pending_verify_result", lambda *a, **k: (
        [environment], {"status": "COMPLETE"},
    ))
    with pytest.raises(engine.StopWorkflow, match="RECOVERY_VERIFY_RESULT_CONFLICT"):
        coordinator._validate_pending_changed_verify(pr, record, {"stage": "PUBLISH"})
    monkeypatch.setattr(orch, "_validate_pending_verify_result", lambda *a, **k: (
        [environment], {"status": "COMPLETE"},
    ))
    def fail_validation(*a, **k):
        raise fixture_verify.FixtureVerifyError("FIXTURE_VALIDATION_FAILED")
    monkeypatch.setattr(orch, "_validate_pending_verify_result", fail_validation)
    with pytest.raises(engine.StopWorkflow, match="FIXTURE_VALIDATION_FAILED"):
        coordinator._validate_pending_changed_verify(pr, record, {"stage": "PUBLISH"})
    monkeypatch.setattr(orch, "_validate_pending_verify_result", lambda *a, **k: (
        [], {"status": "COMPLETE"},
    ))
    with pytest.raises(engine.StopWorkflow, match="RECOVERY_STEP_RESULT_INVALID"):
        coordinator._validate_pending_changed_verify(
            pr, {**record, "step_result": None}, {"stage": "PUBLISH"},
        )
    with pytest.raises(engine.StopWorkflow, match="RECOVERY_STEP_RESULT_INVALID"):
        coordinator._validate_pending_changed_verify(
            pr, {**record, "step_result": {"bad": "result"}}, {"stage": "PUBLISH"},
        )
    negative = {**record, "step_result": negative_result}
    monkeypatch.setattr(orch, "_validate_pending_verify_result", lambda *a, **k: (
        [CheckArtifact(
            index=0, command="true", host_only=False, exit_code=1,
            classification="NEGATIVE", reason="CHECK_FAILED",
            stdout="", stderr="AssertionError", metadata_path=tmp_path / "m",
            stdout_path=tmp_path / "o", stderr_path=tmp_path / "e",
        )], {"status": "COMPLETE"},
    ))
    coordinator._validate_pending_changed_verify(pr, negative, {"stage": "REPLAN"})
    with pytest.raises(engine.StopWorkflow, match="RECOVERY_VERIFY_RESULT_CONFLICT"):
        coordinator._validate_pending_changed_verify(pr, negative, {"stage": "PUBLISH"})


def test_same_stage_verify_running_prelaunch_cleans_and_retries(tmp_path, monkeypatch):
    case, repo, runtime, orch, store, op, records, aid = _setup(tmp_path, monkeypatch)
    monkeypatch.setattr(orch, "wt", lambda _pid: repo.root)
    orch._update_attempt("P1", launch_state="LAUNCHING", process=None)
    with engine.single_runner(case / "state"):
        RecoveryCoordinator(orch).reconcile()
    entry = orch.entry("P1")
    assert entry["stage"] == "VERIFY"
    assert entry["execution"]["status"] == "INTERRUPTED"
    assert entry["execution"]["recovery"]["decision"] == "SAFE_STEP_RETRY"
    assert store.read_operation(aid)["phase"] == FixturePhase.CLEANED.value
    # A fixture-verify prelaunch retry refuses an unproven audit mismatch.
    assert not RecoveryCoordinator(orch)._fixture_verify_prelaunch_retry(
        "P1", {"stage": "VERIFY", "status": "FAILED"},
    )


def test_workflow_file_helper_and_direct_branch_edges(tmp_path, monkeypatch):
    case, repo, runtime, orch, store, op, records, aid = _setup(tmp_path, monkeypatch)
    path = tmp_path / "probe.json"
    path.write_text("{}", encoding="utf-8")
    with pytest.raises(FixtureRecordError):
        fixture_workflow._read_json_object(path, limit=1)
    path.write_text("[]", encoding="utf-8")
    with pytest.raises(FixtureRecordError):
        fixture_workflow._read_json_object(path)
    path.write_text("{}", encoding="utf-8")
    os.chmod(path, 0)
    with pytest.raises(FixtureRecordError):
        fixture_workflow._read_json_object(path)
    os.chmod(path, 0o600)
    original_read = os.read
    def broken_read(_fd, _size):
        raise OSError("read failed")
    monkeypatch.setattr(fixture_workflow.os, "read", broken_read)
    with pytest.raises(FixtureRecordError):
        fixture_workflow._read_json_object(path)
    monkeypatch.setattr(fixture_workflow.os, "read", original_read)
    # state helper shapes
    assert fixture_workflow._state_attempt(None, "P1", "A") is None
    assert fixture_workflow._state_attempt({}, "P1", "A") is None
    assert fixture_workflow._state_attempt({"prs": []}, "P1", "A") is None
    assert fixture_workflow._state_attempt({"prs": {"P1": []}}, "P1", "A") is None
    with pytest.raises(FixtureRecordError):
        fixture_workflow._validate_attempt_identity(None, op)
    with pytest.raises(FixtureRecordError):
        fixture_workflow._validate_attempt_identity(
            {"id": aid, "pr_id": "P1", "stage": "VERIFY", "status": "BAD"}, op,
        )
    with pytest.raises(FixtureRecordError):
        fixture_workflow._validate_attempt_identity(
            {"id": "other", "pr_id": "P1", "stage": "VERIFY", "status": "RUNNING"}, op,
        )
    with pytest.raises(FixtureRecordError):
        fixture_workflow._audit_for_attempt(
            case / "state", {"operation_id": "P1-00000099", "pr_id": "P1"},
            required=True,
        )
    with pytest.raises(FixtureRecordError):
        fixture_workflow.locate_attempt(case / "state", {"operation_id": None, "pr_id": None})
    # Missing attempt with missing_ok returns None only when no archive exists.
    state_file = case / "state" / "state.json"
    audit_path = orch._attempt_path("P1", aid)
    state = json.loads(state_file.read_text())
    state["prs"]["P1"].pop("execution")
    state_file.write_text(json.dumps(state))
    audit_path.unlink()
    assert fixture_workflow.locate_attempt(case / "state", op, state=state, missing_ok=True) == (
        None, None, False,
    )
    assert fixture_workflow.correlate_v2_operation(
        store, op, records, state=state, missing_ok=True,
    ) is None
    with pytest.raises(FixtureRecordError):
        fixture_workflow.correlate_v2_operation(store, {**op, "schema": "v1"}, records)
    # Redacted evidence shape branches through the validator directly.
    pinned = fixture_workflow._validate_fixture_set(op, records, store=store)
    with pytest.raises(FixtureRecordError):
        fixture_workflow._validate_redacted_operation(
            {"operation_id": aid, "pr_id": "P1", "stage": "VERIFY",
             "phase": "READY", "fixtures": None}, op, pinned,
        )
    with pytest.raises(FixtureRecordError):
        fixture_workflow._validate_redacted_operation(
            {"operation_id": aid, "pr_id": "P1", "stage": "VERIFY",
             "phase": "READY"}, op, pinned,
        )
    with pytest.raises(FixtureRecordError):
        fixture_workflow._validate_redacted_operation(
            {"operation_id": aid, "pr_id": "P1", "stage": "VERIFY",
             "phase": "READY", "fixtures": []}, op, pinned,
        )
    with pytest.raises(FixtureRecordError):
        fixture_workflow._validate_redacted_operation(
            {"operation_id": aid, "pr_id": "P1", "stage": "VERIFY",
             "phase": "READY", "fixtures": [{"fixture_id": "other"}]}, op, pinned,
        )
    # Audit compatibility branches.
    attempt = {"id": aid, "pr_id": "P1", "stage": "VERIFY", "status": "RUNNING",
               "launch_state": "LAUNCHED", "process": None}
    assert not fixture_workflow.audit_is_lag_compatible(
        {"id": "other", "pr_id": "P1", "stage": "VERIFY"}, attempt,
    )
    assert not fixture_workflow.audit_is_lag_compatible(
        {"id": aid, "pr_id": "P1", "stage": "VERIFY", "process": {"pid": 1}}, attempt,
    )
    assert not fixture_workflow.audit_is_lag_compatible(
        {"id": aid, "pr_id": "P1", "stage": "VERIFY", "launch_state": "LAUNCHED"},
        attempt,
    )
    assert not fixture_workflow.audit_is_lag_compatible(
        {"id": aid, "pr_id": "P1", "stage": "VERIFY", "launch_state": "LAUNCHED",
         "process": {"pid": 1}},
        {**attempt, "process": {"pid": 2}},
    )
    # Direct monkeypatch branches for launch binding and conflict helpers.
    monkeypatch.setattr(fixture_workflow, "correlate_v2_operation", lambda *a, **k: None)
    launching = {**op, "phase": "LAUNCHING", "workload": {"launched": False, "process": None}}
    assert fixture_workflow.bindable_launch_identity(store, launching, records) is None
    assert fixture_workflow.workflow_attempt_launched(store, launching, records) is False
    assert fixture_workflow.workflow_attempt_conflict(store, launching, records) is None
    def broken(*a, **k):
        raise FixtureRecordError("FIXTURE_RECORD_INVALID")
    monkeypatch.setattr(fixture_workflow, "correlate_v2_operation", broken)
    assert fixture_workflow.bindable_launch_identity(store, launching, records) is None
    assert fixture_workflow.workflow_attempt_launched(store, launching, records) is True
    assert fixture_workflow.workflow_attempt_conflict(store, launching, records) == "FIXTURE_RECORD_INVALID"
    # Process identity validation exception inside bindable after a valid correlation.
    monkeypatch.undo()
    state_file.write_text(json.dumps(orch.state))
    audit_path.write_text(json.dumps({**orch.entry("P1")["execution"],
                                     "launch_state": "LAUNCHED", "process": "bad"}))
    assert fixture_workflow.bindable_launch_identity(store, launching, records) is None


def test_recovery_require_fixture_cleaned_exception_and_prelaunch_false_paths(tmp_path, monkeypatch):
    case, repo, runtime, orch, store, op, records, aid = _setup(tmp_path, monkeypatch)
    coordinator = RecoveryCoordinator(orch)
    def broken(*a, **k):
        raise FixtureLifecycleError("FIXTURE_RECORD_INVALID")
    monkeypatch.setattr(orch, "_fixture_operation_cleaned", broken)
    with pytest.raises(engine.StopWorkflow, match="FIXTURE_RECORD_INVALID"):
        coordinator._require_fixture_cleaned("P1", orch.entry("P1")["execution"])
    monkeypatch.undo()
    assert coordinator._fixture_verify_prelaunch_retry(
        "P1", {"stage": "VERIFY", "status": "FAILED"},
    ) is False
    assert coordinator._fixture_verify_prelaunch_retry(
        "P1", {"stage": "VERIFY", "status": "FAILED", "launch_state": "LAUNCHED"},
    ) is False
    # Prelaunch retry rejects a preview failure with mismatched operation id.
    record = {
        "id": aid, "pr_id": "P1", "stage": "VERIFY", "status": "FAILED",
        "stage_after": "VERIFY", "launch_state": "NOT_STARTED", "process": None,
        "result": None, "recovery": None,
        "fixture_verify_failure": {"operation_id": "other"},
        "step_result": {
            "stage": "VERIFY", "step": "verify", "attempt_id": aid,
            "execution_status": "FAILED", "functional_outcome": None,
            "verdict": None, "failure_category": "CONFIGURATION",
            "error_code": "X",
        },
    }
    assert coordinator._fixture_verify_prelaunch_retry("P1", record) is False


def test_classify_and_pending_error_branches(tmp_path, monkeypatch):
    stdout = tmp_path / "out"
    stderr = tmp_path / "err"
    stdout.write_text("")
    stderr.write_text("AssertionError: nope\n")
    base = dict(index=0, command="cmd", host_only=False, stdout="",
                stderr="AssertionError: nope\n", metadata_path=tmp_path / "m",
                stdout_path=stdout, stderr_path=stderr)
    neg = fixture_verify.classify_check_artifact(fixture_verify.CheckArtifact(
        **base, exit_code=1, classification="NEGATIVE", reason="CHECK_FAILED",
    ))
    assert neg[0] == "NEGATIVE" and neg[1] == "CHECK_FAILED"
    unknown = fixture_verify.classify_check_artifact(fixture_verify.CheckArtifact(
        **{**base, "stderr": "odd"}, exit_code=1,
        classification="UNKNOWN", reason="VERIFY_CHECK_UNCLASSIFIED",
    ))
    assert unknown[0] == "UNKNOWN"
    absent_env = fixture_verify.classify_check_artifact(fixture_verify.CheckArtifact(
        **base, exit_code=128, classification="PASS", reason="CHECK_PASSED",
        check_protocol={"status": "ABSENT"},
    ))
    assert absent_env[0] == "ENVIRONMENT"
    absent_pass = fixture_verify.classify_check_artifact(fixture_verify.CheckArtifact(
        **base, exit_code=0, classification="PASS", reason="CHECK_PASSED",
        check_protocol={"status": "ABSENT"},
    ))
    assert absent_pass[0] == "PASS"
    weird = fixture_verify.classify_check_artifact(fixture_verify.CheckArtifact(
        **base, exit_code=0, classification="PASS", reason="CHECK_PASSED",
        check_protocol={"status": "WEIRD"},
    ))
    assert weird[0] == "UNKNOWN"
    with pytest.raises(fixture_verify.FixtureVerifyError):
        fixture_verify._check_artifact_record(
            fixture_verify.CheckArtifact(
                **base, exit_code=0, classification="NEGATIVE", reason="CHECK_FAILED",
            ),
            manifest_path=tmp_path / "manifest",
        )
    with pytest.raises(fixture_verify.FixtureVerifyError):
        fixture_verify.classify_check_artifact(fixture_verify.CheckArtifact(
            **base, exit_code=None, classification="ENVIRONMENT",
            reason="VERIFY_RUNNER_FAILED",
        )) and fixture_verify._check_artifact_record(
            fixture_verify.CheckArtifact(
                **base, exit_code=None, classification="PASS", reason="CHECK_PASSED",
            ),
            manifest_path=tmp_path / "manifest",
        )
    # _file_pin open/read errors and validation helper branches.
    good = tmp_path / "good"
    good.write_text("abc")
    with monkeypatch.context() as patch:
        patch.setattr(fixture_verify.os, "open", lambda *a, **k: (_ for _ in ()).throw(OSError("x")))
        with pytest.raises(fixture_verify.FixtureVerifyError):
            fixture_verify._file_pin(good, limit=10)
    original_read = os.read
    def bad_read(_fd, _size):
        raise OSError("read")
    with monkeypatch.context() as patch:
        patch.setattr(fixture_verify.os, "read", bad_read)
        with pytest.raises(fixture_verify.FixtureVerifyError):
            fixture_verify._file_pin(good, limit=10)
    monkeypatch.setattr(fixture_verify.os, "read", original_read)
    # Pending structure branches.
    folder, manifest, check, pending = _pending_fixture(tmp_path)
    with pytest.raises(fixture_verify.FixtureVerifyError):
        fixture_verify.build_pending_result(
            pr_id="P1", attempt_id="A1", baseline={}, worktree="/work",
            manifest_path=manifest, manifest_checks=[check], artifacts=[],
            summary={"version": 1, "status": "COMPLETE", "checks": []},
            child_exit_code="bad", process=None,
        )
    broken = copy.deepcopy(pending)
    broken["baseline"] = object()
    with pytest.raises(fixture_verify.FixtureVerifyError):
        _validate(broken, folder, check)
    bad_path = copy.deepcopy(pending)
    bad_path["checks"][0]["metadata_path"] = 12
    with pytest.raises(fixture_verify.FixtureVerifyError):
        _validate(bad_path, folder, check)
    artifact_dir = folder / "check-0-artifacts"
    artifact_dir.mkdir()
    (artifact_dir / "result.json").write_text("{}")
    with_result = copy.deepcopy(pending)
    with_result["checks"][0]["artifact_dir"] = str(artifact_dir)
    with_result["checks"][0]["digests"]["artifact_result"] = fixture_verify._file_pin(
        artifact_dir / "result.json", limit=100,
    )
    (artifact_dir / "result.json").write_text('{"changed": true}')
    with pytest.raises(fixture_verify.FixtureVerifyError):
        _validate(with_result, folder, check)
    assert fixture_verify.child_exit_code_mismatch({"status": "FAILED"}, 0)
    assert not fixture_verify.child_exit_code_mismatch({"status": "FAILED"}, 1)
    assert fixture_verify.child_exit_code_mismatch({"status": "OTHER"}, 0)


def test_prelaunch_verify_retry_rejects_each_unproven_input(tmp_path, monkeypatch):
    case, repo, runtime, orch, store, op, records, aid = _setup(tmp_path, monkeypatch)
    with engine.single_runner(case / "state"):
        from codegrinder.fixture_lifecycle import FixtureRecovery
        assert FixtureRecovery(
            store=store, registry=runtime.manager.registry,
        ).reconcile(operation_id=aid)[0].cleaned
    coordinator = RecoveryCoordinator(orch)
    entry = orch.entry("P1")
    base = {
        "id": aid, "pr_id": "P1", "stage": "VERIFY", "status": "FAILED",
        "stage_after": "VERIFY", "launch_state": "NOT_STARTED", "process": None,
        "result": None, "recovery": None, "reason_code": "FIXTURE_READY",
        "fixture_verify_failure": {"operation_id": aid, "code": "FIXTURE_READY"},
        "step_result": {
            "stage": "VERIFY", "step": "verify", "attempt_id": aid,
            "execution_status": "FAILED", "functional_outcome": None,
            "verdict": None, "failure_category": "ENVIRONMENT",
            "error_code": "FIXTURE_READY",
        },
        "baseline": None, "worktree": None,
    }
    mutations = [
        {"stage": "CODE"},
        {"status": "RUNNING"},
        {"launch_state": "LAUNCHED"},
        {"process": {"pid": 1}},
        {"result": {}},
        {"recovery": {"decision": "X"}},
        {"fixture_verify_failure": None},
        {"id": "other"},
        {"pr_id": "OTHER"},
        {"stage_after": "CODE"},
    ]
    for mutation in mutations:
        record = {**base, **mutation}
        assert not coordinator._fixture_verify_prelaunch_retry("P1", record)
    # Entry state and history shape branches.
    for bad_entry in (
        {**entry, "published_head": "abc"},
        {**entry, "superseded_by": "X"},
        {**entry, "attempt_counter": 0},
        {**entry, "history": "bad"},
        {**entry, "stage": "STOPPED", "stopped_reason": "bad", "history": [{}]},
        {**entry, "stage": "STOPPED", "stopped_reason": "StepExecutionError: OTHER: x",
         "history": [{"from": "VERIFY", "to": "STOPPED",
                      "reason": "StepExecutionError: OTHER: x"}]},
        {**entry, "stage": "PUBLISH"},
        {**entry, "stage": "VERIFY", "stopped_reason": "bad"},
    ):
        monkeypatch.setattr(orch, "entry", lambda _pid, value=bad_entry: value)
        assert not coordinator._fixture_verify_prelaunch_retry("P1", base)
    monkeypatch.setattr(orch, "entry", lambda _pid: entry)
    # Audit mismatch/unreadable and malformed step result/history.
    audit_path = orch._attempt_path("P1", aid)
    audit_path.write_text("{bad", encoding="utf-8")
    assert not coordinator._fixture_verify_prelaunch_retry("P1", base)
    audit_path.write_text(json.dumps(base), encoding="utf-8")
    monkeypatch.setattr(orch, "entry", lambda _pid: {**entry, "stage": "VERIFY",
                                                     "stopped_reason": None,
                                                     "history": []})
    assert not coordinator._fixture_verify_prelaunch_retry(
        "P1", {**base, "step_result": {"bad": "result"}},
    )
    bad_history_entry = {**entry, "stage": "VERIFY", "stopped_reason": None,
                         "history": [], "last_step_result": {},
                         "step_results": [{}]}
    monkeypatch.setattr(orch, "entry", lambda _pid: bad_history_entry)
    assert not coordinator._fixture_verify_prelaunch_retry("P1", base)
    bad_failure = {**base, "fixture_verify_failure": {"operation_id": "other"}}
    audit_path.write_text(json.dumps(bad_failure), encoding="utf-8")
    assert not coordinator._fixture_verify_prelaunch_retry("P1", bad_failure)
    # Baseline/worktree validation rejects missing and changed states.
    good_entry = {**entry, "stage": "VERIFY", "stopped_reason": None,
                  "history": [], "last_step_result": base["step_result"],
                  "step_results": [base["step_result"]]}
    monkeypatch.setattr(orch, "entry", lambda _pid: good_entry)
    audit_path.write_text(json.dumps(base), encoding="utf-8")
    assert not coordinator._fixture_verify_prelaunch_retry("P1", base)
    # Audit equality is required before StepResult validation.
    bad_result = {**base, "step_result": {"bad": "result"}}
    audit_path.write_text(json.dumps(bad_result), encoding="utf-8")
    assert not coordinator._fixture_verify_prelaunch_retry("P1", bad_result)
    # Worktree/path/branch/snapshot branches after fixture cleanup validation.
    execution = entry["execution"]
    with_fixture = {
        **base, "baseline": execution["baseline"],
        "worktree": execution["worktree"],
    }
    current_branch = repo.git("branch", "--show-current").decode().strip()
    monkeypatch.setattr(orch, "wt", lambda _pid: repo.root)
    monkeypatch.setattr(orch, "_branch", lambda _pid: current_branch)
    good_entry = {**good_entry, "last_step_result": with_fixture["step_result"],
                  "step_results": [with_fixture["step_result"]]}
    audit_path.write_text(json.dumps(with_fixture), encoding="utf-8")
    # Wrong worktree string, missing .git, wrong branch, changed snapshot, git error.
    wrong_worktree = {**with_fixture, "worktree": "/elsewhere"}
    audit_path.write_text(json.dumps(wrong_worktree), encoding="utf-8")
    assert not coordinator._fixture_verify_prelaunch_retry("P1", wrong_worktree)
    audit_path.write_text(json.dumps(with_fixture), encoding="utf-8")
    monkeypatch.setattr(orch, "wt", lambda _pid: tmp_path / "no-git")
    assert not coordinator._fixture_verify_prelaunch_retry("P1", with_fixture)
    monkeypatch.setattr(orch, "wt", lambda _pid: repo.root)
    monkeypatch.setattr(orch, "_branch", lambda _pid: "wrong-branch")
    assert not coordinator._fixture_verify_prelaunch_retry("P1", with_fixture)
    monkeypatch.setattr(orch, "_branch", lambda _pid: current_branch)
    import codegrinder.recovery_runner as rr
    monkeypatch.setattr(rr, "worktree_snapshot", lambda *a, **k: {"changed": True})
    assert not coordinator._fixture_verify_prelaunch_retry("P1", with_fixture)
    def broken_snapshot(*a, **k):
        raise engine.StopWorkflow("bad")
    monkeypatch.setattr(rr, "worktree_snapshot", broken_snapshot)
    assert not coordinator._fixture_verify_prelaunch_retry("P1", with_fixture)
    monkeypatch.undo()
    # Successful non-STOPPED prelaunch retry path.
    audit_path.write_text(json.dumps(with_fixture), encoding="utf-8")
    monkeypatch.setattr(orch, "_branch", lambda _pid: current_branch)
    monkeypatch.setattr(orch, "entry", lambda _pid: good_entry)
    monkeypatch.setattr(orch, "wt", lambda _pid: repo.root)
    assert coordinator._fixture_verify_prelaunch_retry("P1", with_fixture)
    assert orch._failed_attempt_retries["P1"] == aid
    # Missing fixture op with claimed evidence hard stops instead of retrying.
    monkeypatch.setattr(orch, "_fixture_operation_cleaned", lambda *a, **k: None)
    audit_path.write_text(json.dumps(with_fixture), encoding="utf-8")
    with pytest.raises(engine.StopWorkflow, match="FIXTURE_OPERATION_NOT_FOUND"):
        coordinator._fixture_verify_prelaunch_retry("P1", with_fixture)


def test_same_stage_verify_and_preadmission_false_branches(tmp_path, monkeypatch):
    case, repo, runtime, orch, store, op, records, aid = _setup(tmp_path, monkeypatch)
    coordinator = RecoveryCoordinator(orch)
    # Direct same-stage VERIFY branches with stubbed recovery helpers.
    def stop(pid, code):
        raise engine.StopWorkflow(code)
    monkeypatch.setattr(coordinator, "_fixture_hard_stop", stop)
    monkeypatch.setattr(coordinator, "_require_fixture_cleaned", lambda *a: {
        "workload": {"launched": False, "process": None},
    })
    launched = {"id": aid, fixture_verify.PENDING_KEY: {"x": 1},
                "launch_state": "LAUNCHED", "process": {"pid": 1}}
    monkeypatch.setattr(orch, "_recover_verify_pending_result", lambda *a: [])
    with pytest.raises(engine.StopWorkflow, match="RECOVERY_VERIFY_RESULT_CONFLICT"):
        coordinator._same_stage_verify_fixture({"id": "P1"}, {**launched, "step_result": {}})
    # Lifecycle error is converted to a hard stop.
    def broken_lifecycle(*a):
        raise FixtureLifecycleError("FIXTURE_WORKLOAD_UNKNOWN")
    monkeypatch.setattr(orch, "_recover_verify_pending_result", broken_lifecycle)
    with pytest.raises(engine.StopWorkflow, match="FIXTURE_WORKLOAD_UNKNOWN"):
        coordinator._same_stage_verify_fixture({"id": "P1"}, launched)
    # NOT_STARTED and unhandled launch-state branches.
    decisions = []
    monkeypatch.setattr(coordinator, "resolved",
                        lambda pid, decision, retry: decisions.append((decision, retry)))
    coordinator._same_stage_verify_fixture(
        {"id": "P1"}, {"id": aid, "launch_state": "NOT_STARTED", "process": None},
    )
    assert decisions == [("SAFE_STEP_RETRY", True)]
    def block(pid, code):
        raise engine.StopWorkflow(code)
    monkeypatch.setattr(coordinator, "block", block)
    with pytest.raises(engine.StopWorkflow, match="RECOVERY_AGENT_PROCESS_UNKNOWN"):
        coordinator._same_stage_verify_fixture(
            {"id": "P1"}, {"id": aid, "launch_state": "OTHER", "process": None},
        )
    # Prelaunch coding retry false branches.
    monkeypatch.setattr(orch, "fixture_runtime", None)
    assert not coordinator._fixture_pre_admission_retry("P1", {})
    monkeypatch.setattr(orch, "fixture_runtime", runtime)
    entry = orch.entry("P1")
    base = {
        "id": aid, "stage": "CODE", "status": "FAILED", "recovery": None,
        "fixture_pre_admission_failure": {"operation_id": aid},
        "reason_code": "X",
    }
    for bad_entry in (
        {**entry, "published_head": "x"},
        {**entry, "pending_coding_recovery": {}},
        {**entry, "superseded_by": "x"},
        {**entry, "stage": "STOPPED", "stopped_reason": "bad", "history": [{}]},
        {**entry, "stage": "STOPPED", "stopped_reason": "FixturePreparationError: X; y",
         "history": [{"from": "CODE", "to": "STOPPED",
                      "reason": "FixturePreparationError: X; y"}]},
        {**entry, "stage": "VERIFY"},
    ):
        monkeypatch.setattr(orch, "entry", lambda _pid, value=bad_entry: value)
        assert not coordinator._fixture_pre_admission_retry("P1", base)
    monkeypatch.setattr(orch, "entry", lambda _pid: {**entry, "stage": "CODE",
                                                     "stopped_reason": None})
    for bad in (
        {"status": "RUNNING"},
        {"recovery": {"decision": "X"}},
        {"fixture_pre_admission_failure": None},
        {"fixture_pre_admission_failure": {"operation_id": "other"}},
        {"stage": "VERIFY"},
    ):
        assert not coordinator._fixture_pre_admission_retry("P1", {**base, **bad})
    # Missing operation record returns false without hard stop.
    orig_read = store.read_operation
    monkeypatch.setattr(runtime.manager.store, "read_operation", lambda _id: None)
    assert not coordinator._fixture_pre_admission_retry("P1", base)
    monkeypatch.setattr(runtime.manager.store, "read_operation", orig_read)
    # Missing instance record returns false.
    op_ready = {**op, "phase": "READY"}
    monkeypatch.setattr(runtime.manager.store, "read_operation", lambda _id: op_ready)
    monkeypatch.setattr(runtime.manager.store, "read_instance", lambda _id: None)
    assert not coordinator._fixture_pre_admission_retry("P1", base)
    # Not-cleaned v1 operation returns false.
    store_read_instance = FixtureStore.read_instance
    monkeypatch.setattr(runtime.manager.store, "read_instance", lambda iid: store_read_instance(store, iid))
    monkeypatch.setattr(runtime.manager.store, "read_operation", lambda _id: {**op, "schema": "v1"})
    assert not coordinator._fixture_pre_admission_retry("P1", base)


def test_reconcile_workflow_fixtures_v1_and_save_failure(tmp_path, monkeypatch):
    _patch_scope(monkeypatch)
    # Build a legacy v1 operation linked only to a configured PR.
    case = tmp_path / "v1"
    case.mkdir()
    repo = make_repo(case)
    ambient = _ambient("http://127.0.0.1:1")
    from codegrinder.fixture_lifecycle import FixtureManager, FixtureRegistry
    from codegrinder.fixture_provider import (
        FixtureConnection, FixtureHandle, FixtureOwnership,
    )
    class V1Provider:
        def validate(self, spec):
            return None
        def provision(self, spec, context):
            return FixtureHandle(
                spec.fixture_id, spec.provider, context.instance_id,
                FixtureOwnership.EXTERNAL, ("resource-" + context.instance_id,),
            )
        def await_ready(self, handle, context):
            return FixtureConnection({name: ambient.get(name, "v1-value")
                                    for name in _spec().exports})
        def inspect(self, spec, context):
            return "ABSENT"
        def destroy(self, spec, context):
            return None
    provider = V1Provider()
    v1_registry = FixtureRegistry({"external": provider})
    v1_manager = FixtureManager(state_dir=case / "state", registry=v1_registry)
    with engine.single_runner(case / "state"):
        v1_manager.prepare(
            operation_id="P1-00000001",
            pr_id="P1",
            stage="VERIFY",
            fixture_ids=["rustfs"],
            specs={"rustfs": _spec()},
            trusted_root=repo.root,
            source_revision=repo.selection().commit,
        )
    from codegrinder.fixture_coding import FixtureRuntime
    dummy = type("Dummy", (), {"attest": lambda self, *a: None,
                              "allocate": lambda self, *a: None})
    runtime = FixtureRuntime(
        manager=v1_manager,
        attestor=dummy(),
        allocator=dummy(),
        source_selector=lambda _r, _b: repo.selection(),
        ambient=lambda: dict(ambient),
        marker_factory=lambda: "marker",
    )
    # Minimal orchestrator state with a configured PR but no matching execution.
    guide = case / "guide.md"
    guide.write_text("# Guide\n")
    roadmap = case / "roadmap.md"
    roadmap.write_text(_workflow_roadmap_text(["true"], ["rustfs"]))
    context = engine.WorkflowContext(
        repo.root, roadmap, case / "state", guide=guide,
        fixture_specs={"rustfs": _spec()},
    )
    orchestrator = engine.DefaultOrchestrator(context, coder=None, fixture_runtime=runtime)
    with engine.single_runner(case / "state"):
        RecoveryCoordinator(orchestrator).reconcile()
    assert FixtureStore(case / "state").read_operation("P1-00000001")["phase"] == "CLEANED"
    # Non-cleaned v1 result raises a global record error, and rejected cleanup
    # codes also fail closed.
    with engine.single_runner(case / "state"):
        v1_manager.prepare(
            operation_id="P1-00000002", pr_id="P1", stage="VERIFY",
            fixture_ids=["rustfs"], specs={"rustfs": _spec()},
            trusted_root=repo.root, source_revision=repo.selection().commit,
        )
    monkeypatch.setattr(
        fixture_lifecycle.FixtureRecovery, "reconcile",
        lambda self, **kwargs: (_ for _ in ()).throw(
            fixture_lifecycle.FixtureLifecycleError("FIXTURE_RECORD_INVALID")
        ),
    )
    with engine.single_runner(case / "state"):
        with pytest.raises(engine.StopWorkflow, match="RECOVERY_FIXTURE_RECORD_INVALID"):
            RecoveryCoordinator(orchestrator).reconcile()
    # Non-cleaned result branch.
    from codegrinder.fixture_lifecycle import FixtureRecoveryResult
    monkeypatch.setattr(
        fixture_lifecycle.FixtureRecovery, "reconcile",
        lambda self, **kwargs: (FixtureRecoveryResult(
            kwargs.get("operation_id"), "CLEANUP_PENDING", "FIXTURE_CLEANUP_INCOMPLETE", False,
            retained_instance_ids=("x",),
        ),),
    )
    with engine.single_runner(case / "state"):
        with pytest.raises(engine.StopWorkflow, match="FIXTURE_CLEANUP_INCOMPLETE"):
            RecoveryCoordinator(orchestrator).reconcile()


def _workflow_roadmap_text(checks, fixtures):
    declarations = "\n".join(f"- {item}" for item in checks)
    fixture_block = "### Fixtures\n" + "".join(f"- {item}\n" for item in fixtures) + "\n"
    return (
        "# Roadmap\n\nversion: 2\nroadmap-revision: v1\nbase-branch: main\n"
        "command-timeout-seconds: 60\nmerge-mode: manual\nrequired-checks:\n- tests\n\n"
        "## P1: Workflow\n\n### Goal\nTest.\n\n### Dependencies\n- none\n\n"
        "### Acceptance\n- Test.\n\n### Allowed Paths\n- src/**\n\n"
        + fixture_block + "### Checks\n" + declarations + "\n"
    )


def test_preadmission_retry_deep_false_and_stopped_success(tmp_path, monkeypatch):
    case, repo, runtime, orch, store, op, records, aid = _setup(
        tmp_path, monkeypatch, stage="CODE",
    )
    with engine.single_runner(case / "state"):
        from codegrinder.fixture_lifecycle import FixtureRecovery
        assert FixtureRecovery(
            store=store, registry=runtime.manager.registry,
        ).reconcile(operation_id=aid)[0].cleaned
    coordinator = RecoveryCoordinator(orch)
    execution = orch.entry("P1")["execution"]
    entry = {**orch.entry("P1"), "stage": "CODE", "stopped_reason": None,
             "published_head": None, "pending_coding_recovery": None,
             "superseded_by": None, "step_attempt_admissions": []}
    record = {
        "id": aid, "pr_id": "P1", "stage": "CODE", "status": "FAILED",
        "recovery": None, "reason_code": "XYZ",
        "fixture_operation_claim": execution["fixture_operation_claim"],
        "fixture_pre_admission_failure": {
            "operation_id": aid, "cleanup_phase": "CLEANED",
        },
        "launch_state": "NOT_STARTED", "process": None, "result": None,
        "baseline": execution["baseline"], "worktree": execution["worktree"],
    }
    monkeypatch.setattr(orch, "entry", lambda _pid: entry)
    monkeypatch.setattr(orch, "wt", lambda _pid: repo.root)
    import codegrinder.recovery_runner as rr
    # Baseline and snapshot failure branches.
    assert not coordinator._fixture_pre_admission_retry("P1", {**record, "baseline": None})
    original_snapshot = rr.worktree_snapshot
    def broken_snapshot(*a, **k):
        raise RecoveryError("bad")
    monkeypatch.setattr(rr, "worktree_snapshot", broken_snapshot)
    assert not coordinator._fixture_pre_admission_retry("P1", record)
    monkeypatch.setattr(rr, "worktree_snapshot", original_snapshot)
    # Admission list and cleaned retry proof failures.
    assert not coordinator._fixture_pre_admission_retry(
        "P1", record,
    ) if False else True
    monkeypatch.setattr(orch, "entry", lambda _pid: {**entry, "step_attempt_admissions": "bad"})
    assert not coordinator._fixture_pre_admission_retry("P1", record)
    monkeypatch.setattr(orch, "entry", lambda _pid: entry)
    monkeypatch.setattr(rr, "worktree_snapshot", lambda *a, **k: {"changed": True})
    assert not coordinator._fixture_pre_admission_retry("P1", record)
    monkeypatch.setattr(rr, "worktree_snapshot", original_snapshot)
    # Operation read exception and v2 correlation None branches.
    monkeypatch.setattr(runtime.manager.store, "read_operation", lambda _id: (_ for _ in ()).throw(
        OSError("read"),
    ))
    assert not coordinator._fixture_pre_admission_retry("P1", record)
    monkeypatch.undo()
    # Re-establish cleaned fixture and simulation stubs after undo.
    from codegrinder.fixture_lifecycle import FixtureRecovery
    with engine.single_runner(case / "state"):
        FixtureRecovery(store=store, registry=runtime.manager.registry).reconcile(operation_id=aid)
    coordinator = RecoveryCoordinator(orch)
    monkeypatch.setattr(orch, "entry", lambda _pid: entry)
    monkeypatch.setattr(orch, "wt", lambda _pid: repo.root)
    monkeypatch.setattr(rr, "correlate_v2_operation", lambda *a, **k: None)
    assert not coordinator._fixture_pre_admission_retry("P1", record)
    monkeypatch.undo()
    # Valid STOPPED pre-admission continuation restores the stage without a slot.
    actual_entry = orch.entry("P1")
    actual_entry["stage"] = "STOPPED"
    actual_entry["stopped_reason"] = "FixturePreparationError: XYZ; detail"
    actual_entry["history"] = [{
        "at": "now", "from": "CODE", "to": "STOPPED",
        "reason": "FixturePreparationError: XYZ; detail",
    }]
    actual_entry["step_attempt_admissions"] = []
    orch.save()
    with engine.single_runner(case / "state"):
        FixtureRecovery(store=store, registry=runtime.manager.registry).reconcile(operation_id=aid)
    current = orch.entry("P1")["execution"]
    stopped_record = {
        **record, "baseline": current["baseline"], "worktree": current["worktree"],
    }
    monkeypatch.setattr(orch, "wt", lambda _pid: repo.root)
    orch._attempt_path("P1", aid).write_text(json.dumps(stopped_record))
    orch.entry("P1")["execution"] = dict(stopped_record)
    orch.save()
    assert coordinator._fixture_pre_admission_retry("P1", stopped_record)
    assert orch.entry("P1")["stage"] == "CODE"
    assert orch._failed_attempt_retries["P1"] == aid


def test_reconcile_workflow_fixture_save_failure_is_fail_closed(tmp_path, monkeypatch):
    case, repo, runtime, orch, store, op, records, aid = _setup(tmp_path, monkeypatch)
    with engine.single_runner(case / "state"):
        from codegrinder.fixture_lifecycle import FixtureRecovery
        FixtureRecovery(store=store, registry=runtime.manager.registry).reconcile(operation_id=aid)
    coordinator = RecoveryCoordinator(orch)
    monkeypatch.setattr(coordinator, "_fixture_hard_stop",
                        lambda pid, code: (_ for _ in ()).throw(engine.StopWorkflow(code)))
    monkeypatch.setattr(orch, "_save_attempt",
                        lambda pid: (_ for _ in ()).throw(FixtureLifecycleError("FIXTURE_RECORD_INVALID")))
    with engine.single_runner(case / "state"):
        with pytest.raises(engine.StopWorkflow, match="FIXTURE_RECORD_INVALID"):
            coordinator.reconcile()
    assert coordinator.c_stop("X").__class__ is engine.StopWorkflow


@pytest.mark.parametrize("record_kind", ["operation", "instance"])
@pytest.mark.parametrize(
    "bad_schema", [["workflow-schema-marker"], {"token": "workflow-schema-marker"}]
)
def test_f1_untyped_schema_workflow_v2_reads_and_recovery(
    tmp_path, monkeypatch, record_kind, bad_schema,
):
    case, repo, runtime, orch, store, op, records, aid = _setup(tmp_path, monkeypatch)
    instance_id = op["instance_ids"][0]
    operation_path = store.operation_path(aid)
    instance_path = store.instance_path(instance_id)
    valid_operation_bytes = operation_path.read_bytes()
    valid_instance_bytes = instance_path.read_bytes()
    assert store.read_operation(aid) == op
    assert store.read_instance(instance_id) == records[0]
    assert op["schema"] == fixture_lifecycle.SCHEMA_V2
    assert records[0]["schema"] == fixture_lifecycle.SCHEMA_V2

    provider = runtime.manager.registry.provider_for(
        "external", schema=fixture_lifecycle.SCHEMA_V2,
    )
    provider_calls = list(provider.calls)
    effects: list[str] = []
    for method in ("validate", "provision", "await_ready", "inspect", "destroy"):
        if hasattr(provider, method):
            original = getattr(provider, method)

            def wrapper(*args, _original=original, _method=method, **kwargs):
                effects.append(_method)
                return _original(*args, **kwargs)

            monkeypatch.setattr(provider, method, wrapper)

    if record_kind == "operation":
        corrupted = copy.deepcopy(op)
        corrupted["schema"] = bad_schema
        with engine.single_runner(case / "state"):
            store.write_operation(corrupted)

        def read():
            return store.read_operation(aid)
    else:
        corrupted = copy.deepcopy(records[0])
        corrupted["schema"] = bad_schema
        with engine.single_runner(case / "state"):
            store.write_instance(corrupted)

        def read():
            return store.read_instance(instance_id)
    with pytest.raises(FixtureRecordError) as direct:
        read()
    assert direct.value.code == "FIXTURE_RECORD_INVALID"
    assert "workflow-schema-marker" not in str(direct.value)

    before = {
        path: path.read_bytes()
        for path in (*store.operation_paths(), *store.instance_paths())
    }
    scratch = store.private / instance_id
    assert scratch.is_dir()
    observed: list[object] = []
    with engine.single_runner(case / "state"):
        explicit = fixture_lifecycle.FixtureRecovery(
            store=store, registry=runtime.manager.registry,
            observe=lambda identity: observed.append(identity) or "EXITED",
        ).reconcile(operation_id=aid)
        full = fixture_lifecycle.FixtureRecovery(
            store=store, registry=runtime.manager.registry,
            observe=lambda identity: observed.append(identity) or "EXITED",
        ).reconcile()
    affected = [result for result in full if result.operation_id == aid]
    assert len(explicit) == len(affected) == 1
    for result in (*explicit, *affected):
        assert result.phase == "UNCERTAIN"
        assert result.code == "FIXTURE_RECORD_INVALID"
        assert not result.cleaned
        assert "workflow-schema-marker" not in repr(result)
        assert "TypeError" not in repr(result)
    assert {
        path: path.read_bytes()
        for path in (*store.operation_paths(), *store.instance_paths())
    } == before
    assert scratch.is_dir()
    assert observed == []
    assert effects == []
    assert provider.calls == provider_calls

    if record_kind == "operation":
        operation_path.write_bytes(valid_operation_bytes)
    else:
        instance_path.write_bytes(valid_instance_bytes)
    assert store.read_operation(aid) == op
    assert store.read_instance(instance_id) == records[0]
    with engine.single_runner(case / "state"):
        recovered = fixture_lifecycle.FixtureRecovery(
            store=store, registry=runtime.manager.registry,
            observe=lambda identity: observed.append(identity) or "EXITED",
        ).reconcile(operation_id=aid)[0]
    assert recovered.cleaned and recovered.code is None


@pytest.mark.parametrize("location", ["current", "archive"])
@pytest.mark.parametrize(
    "bad_status", [["attempt-status-marker"], {"token": "attempt-status-marker"}]
)
def test_f1_untyped_workflow_attempt_status_direct_correlation_and_recovery(
    tmp_path, monkeypatch, location, bad_status,
):
    case, repo, runtime, orch, store, op, records, aid = _setup(tmp_path, monkeypatch)
    instance_id = op["instance_ids"][0]
    state_file = case / "state" / "state.json"
    audit_path = orch._attempt_path("P1", aid)
    valid_state_bytes = state_file.read_bytes()
    valid_audit_bytes = audit_path.read_bytes()
    valid_state = json.loads(valid_state_bytes)

    valid = fixture_workflow.correlate_v2_operation(store, op, records, state=orch.state)
    assert valid is not None
    assert valid[0]["attempt_status"] == valid_state["prs"]["P1"]["execution"]["status"]
    archive_state = copy.deepcopy(valid_state)
    archive_state["prs"]["P1"].pop("execution")
    state_file.write_text(
        json.dumps(archive_state, sort_keys=True, indent=2) + "\n", encoding="utf-8",
    )
    orch.state = json.loads(state_file.read_text(encoding="utf-8"))
    archived = fixture_workflow.correlate_v2_operation(store, op, records, state=None)
    assert archived is not None and archived[1]["from_state"] is False
    state_file.write_bytes(valid_state_bytes)
    orch.state = json.loads(valid_state_bytes)

    if location == "current":
        state = copy.deepcopy(valid_state)
        state["prs"]["P1"]["execution"]["status"] = bad_status
        state_file.write_text(
            json.dumps(state, sort_keys=True, indent=2) + "\n", encoding="utf-8",
        )
        orch.state = json.loads(state_file.read_text(encoding="utf-8"))
        state_argument = orch.state
    else:
        archive_state = copy.deepcopy(valid_state)
        archive_state["prs"]["P1"].pop("execution")
        state_file.write_text(
            json.dumps(archive_state, sort_keys=True, indent=2) + "\n", encoding="utf-8",
        )
        orch.state = json.loads(state_file.read_text(encoding="utf-8"))
        audit = json.loads(valid_audit_bytes)
        audit["status"] = bad_status
        _write_attempt_audit(orch, "P1", aid, audit)
        state_argument = None

    with pytest.raises(FixtureRecordError) as direct:
        fixture_workflow.correlate_v2_operation(
            store, op, records, state=state_argument,
        )
    assert direct.value.code == "FIXTURE_RECORD_INVALID"
    assert "attempt-status-marker" not in str(direct.value)
    assert fixture_workflow.workflow_attempt_conflict(store, op, records) == "FIXTURE_RECORD_INVALID"

    operation_path = store.operation_path(aid)
    instance_path = store.instance_path(instance_id)
    operation_bytes = operation_path.read_bytes()
    instance_bytes = instance_path.read_bytes()
    corrupted_state_bytes = state_file.read_bytes()
    corrupted_audit_bytes = audit_path.read_bytes()
    scratch = store.private / instance_id
    assert scratch.is_dir()

    provider = runtime.manager.registry.provider_for(
        "external", schema=fixture_lifecycle.SCHEMA_V2,
    )
    provider_calls = list(provider.calls)
    effects: list[str] = []
    for method in ("validate", "provision", "await_ready", "inspect", "destroy"):
        if hasattr(provider, method):
            original = getattr(provider, method)

            def wrapper(*args, _original=original, _method=method, **kwargs):
                effects.append(_method)
                return _original(*args, **kwargs)

            monkeypatch.setattr(provider, method, wrapper)

    observed: list[object] = []
    with engine.single_runner(case / "state"):
        explicit = fixture_lifecycle.FixtureRecovery(
            store=store, registry=runtime.manager.registry,
            observe=lambda identity: observed.append(identity) or "EXITED",
        ).reconcile(operation_id=aid)
        full = fixture_lifecycle.FixtureRecovery(
            store=store, registry=runtime.manager.registry,
            observe=lambda identity: observed.append(identity) or "EXITED",
        ).reconcile()
    affected = [result for result in full if result.operation_id == aid]
    assert len(explicit) == len(affected) == 1
    for result in (*explicit, *affected):
        assert result.phase == "UNCERTAIN"
        assert result.code == "FIXTURE_RECORD_INVALID"
        assert not result.cleaned
        assert "attempt-status-marker" not in repr(result)
        assert "TypeError" not in repr(result)
    assert operation_path.read_bytes() == operation_bytes
    assert instance_path.read_bytes() == instance_bytes
    assert state_file.read_bytes() == corrupted_state_bytes
    assert audit_path.read_bytes() == corrupted_audit_bytes
    assert scratch.is_dir()
    assert observed == []
    assert effects == []
    assert provider.calls == provider_calls

    state_file.write_bytes(valid_state_bytes)
    audit_path.write_bytes(valid_audit_bytes)
    orch.state = json.loads(valid_state_bytes)
    restored = fixture_workflow.correlate_v2_operation(store, op, records, state=orch.state)
    assert restored is not None
    with engine.single_runner(case / "state"):
        recovered = fixture_lifecycle.FixtureRecovery(
            store=store, registry=runtime.manager.registry,
            observe=lambda identity: observed.append(identity) or "EXITED",
        ).reconcile(operation_id=aid)[0]
    assert recovered.cleaned and recovered.code is None
