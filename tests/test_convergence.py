"""Convergence policy without treating correlation as acceptance evidence."""
import json
from copy import deepcopy

import pytest

from codegrinder import convergence, engine


def finding(**extra):
    return {
        "id": "F1", "severity": "high", "file": "src/worker.py", "line": 12,
        "description": "Wrong state admits work", "required_fix": "Validate state",
        **extra,
    }


def feedback(**extra):
    return {
        "source": "codex_review", "summary": "Rejection", "reviewed_head": "sha",
        "previous_plan": "plan.md", "review_plan": "review-plan-1.md",
        "review_findings": [finding()],
        "findings": [{"id": "CI-1", "description": "check failed", "log_tail": "x" * 10000,
                      "stdout_tail": "raw", "run_id": 100, "job_id": 101}],
        "plan_markdown": "y" * 10000, **extra,
    }


def test_compact_history_preserves_ids_and_originals():
    original = feedback()
    snapshot = deepcopy(original)
    first = convergence.compact_feedback(1, original)
    second = convergence.compact_feedback(2, original)
    assert original == snapshot
    assert first["review_findings"][0] == {**finding(), "reference": "review-1:F1"}
    assert first["findings"] == [{"id": "CI-1", "description": "check failed", "run_id": 100, "job_id": 101}]
    assert first["feedback_file"] == "feedback-1.json"
    assert first["review_plan"] == "review-plan-1.md"
    assert len(json.dumps(first)) < len(json.dumps(original)) // 10
    assert "plan_markdown" not in first
    assert convergence.references_known([{"related_findings": ["review-1:F1", "review-2:F1"]}], [first, second])


def test_legacy_review_is_not_reduced_to_summary():
    original = feedback()
    original.pop("review_findings")
    result = convergence.compact_feedback(1, original)
    assert result["legacy_review_plan_markdown"] == original["plan_markdown"]
    assert not convergence.references_known([{"related_findings": ["review-1:F1"]}], [result])


def test_nonreview_observations_and_threshold():
    result = convergence.compact_feedback(3, {
        "source": "verify", "findings": ["legacy observation", {"id": "CHECK-0", "stdout_path": "saved"}],
    })
    assert result["findings"] == ["legacy observation", {"id": "CHECK-0", "stdout_path": "saved"}]
    assert not convergence.reassessment_required(4, 5)
    assert convergence.reassessment_required(5, 5)
    assert convergence.reassessment_required(6, 5)
    assert not convergence.reassessment_required(100, 0)


def test_correlation_validation_and_references():
    history = [convergence.compact_feedback(1, feedback())]
    correlated = finding(defect_class="admission-state", relationship="incomplete_prior_fix",
                         related_findings=["review-1:F1"], relationship_evidence="The same guard still misses READY.")
    assert convergence.valid_correlation(correlated)
    assert convergence.references_known([correlated], history)
    assert not convergence.references_known([{**correlated, "related_findings": ["review-2:F1"]}], history)
    assert convergence.references_known([finding()], history)
    assert convergence.valid_correlation({**correlated, "relationship": "new", "related_findings": []})
    assert convergence.valid_correlation({**correlated, "relationship": "uncertain", "related_findings": []})
    for invalid in (
        {"relationship": []}, {"relationship": "other"}, {"related_findings": "review-1:F1"},
        {"related_findings": ["review-1:F1", "review-1:F1"]}, {"related_findings": [1]},
        {"related_findings": []}, {"relationship": "new"}, {"defect_class": " "},
        {"relationship_evidence": None},
    ):
        assert not convergence.valid_correlation({**correlated, **invalid})
    plan = "## Scope\n" + "Correct the guard. " * 30 + "\n## Steps\n## Tests\n## Decision Matrix\n## Stop Conditions"
    review = {"verdict": "CHANGES_REQUIRED", "summary": "Repair", "plan_markdown": plan,
              "findings": [correlated]}
    assert engine.validate_review(review) == ("CHANGES_REQUIRED", plan)
    for bad in ({**correlated, "relationship": "new"},
                {key: value for key, value in correlated.items() if key != "defect_class"}):
        with pytest.raises(engine.StopWorkflow, match="REVIEW_SCHEMA_INVALID"):
            engine.validate_review({**review, "findings": [bad]})


def test_recurrence_requires_explicit_consecutive_same_class_link():
    def rejection(n, relation, related, label="missing-evidence"):
        issue = finding(id=f"review-{n}:F1", defect_class=label, relationship=relation,
                        related_findings=related, relationship_evidence="Unresolved original observation")
        return convergence.compact_feedback(n, feedback(review_findings=[issue]))

    origin = rejection(1, "new", [])
    first = rejection(2, "incomplete_prior_fix", ["review-1:review-1:F1"])
    other = {"source": "deterministic_checks"}
    refs = ["review-2:review-2:F1"]
    repeat = rejection(4, "incomplete_prior_fix", refs)
    assert convergence.recurring_findings([origin, first]) == []
    assert convergence.recurring_findings([origin, first, other, repeat]) == ["review-4:review-4:F1"]
    for last in (other, rejection(4, "incomplete_prior_fix", ["review-1:review-1:F1"]),
                 rejection(4, "incomplete_prior_fix", refs, "different-mechanism"),
                 rejection(4, "regression", refs), rejection(4, "same_class", refs),
                 rejection(4, "uncertain", refs), rejection(4, "new", [])):
        assert convergence.recurring_findings([origin, first, last]) == []
    assert convergence.recurring_findings([origin, first, {"source": "codex_review"}, repeat]) == []


def test_conditional_disposition_requires_exact_selection_and_exclusive_input():
    from codegrinder import cli

    values = ["5", "review-5:F2", "a" * 40, "Only the named historical observations"]
    args = ["resume", "--defer-historical-cause", *values]
    assert cli.main(args) == 2
    args.extend(["--pr", "PR-001"])
    assert cli.parser().parse_args(args).defer_historical_cause == values
    for extra in (["--prompt", "approve"], ["--ci"], ["--reconcile-base"],
                  ["--decomposition-file", "split.md"], ["--fixtures", "storage"]):
        assert cli.main(args + extra) == 2


def test_scope_recovery_requires_explicit_selection_and_exact_profile_names(tmp_path):
    from codegrinder import cli, profile_recovery

    name = "crates/my-crate/default_15715681563352405723_0_2254114.profraw"
    prefix = "StopWorkflow: SCOPE_VIOLATION: "
    assert profile_recovery.paths(prefix + name) == [name]
    for bad in ("file.profraw", "../" + name, "/" + name, name + ", " + name,
                name + ", extra", name + ".rs", name.replace("_0_", "_*_")):
        assert not profile_recovery.paths(prefix + bad)
    assert not profile_recovery.paths("SCOPE_VIOLATION_OTHER: " + name)
    option = ["resume", "--quarantine-profraw"]
    assert cli.main(option) == 2
    for extra in (["--ci"], ["--prompt", "ignore scope"], ["--fixtures", "tmp"]):
        assert cli.main([*option, "--pr", "PR-001", *extra]) == 2
    file = tmp_path / "source"
    file.write_bytes(b"profile")
    link = tmp_path / "link"
    link.symlink_to(file)
    with pytest.raises(ValueError):
        profile_recovery._pin(link)
    link.unlink()
    link.hardlink_to(file)
    with pytest.raises(ValueError):
        profile_recovery._pin(file)
