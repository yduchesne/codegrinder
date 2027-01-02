"""Read-only correction history and convergence policy.

Historical correlation is an evidence-backed agent judgment, not an
acceptance decision. The index is derived from existing pinned artifacts.
"""
from __future__ import annotations

DEFAULT_THRESHOLD = 5
CORRELATION_FIELDS = frozenset({
    "defect_class", "relationship", "related_findings", "relationship_evidence",
})
RELATIONSHIPS = frozenset({
    "new", "same_class", "incomplete_prior_fix", "regression", "uncertain",
})
_RAW_TAILS = frozenset({"log_tail", "stdout_tail", "stderr_tail"})

DEFECT_CLASS_CONTRACT = """DEFECT-CLASS CLOSURE:
For each actionable finding, identify the binding invariant and underlying
defect class. Independently challenge the proposed repair, including equivalent
in-scope producers, consumers, entry points, state/failure transitions,
persistence, recovery and diagnostics. Include a defect-class closure matrix
inside Scope or Steps: finding references, invariant and its source, concrete
inspected path, disposition (repair, verified unchanged, or outside scope with
reason), and positive/negative/regression test oracles. Do this design analysis
before READY; do not delegate it to the coder. Prefer shared validation over
scattered equivalent checks where justified. Repair of analogous violations
within the approved roadmap scope is not scope expansion. Do not invent new
guarantees, weaken gates, or authorize out-of-scope edits. Escalate indispensable
contract decisions using the existing blocked/stop contract. Preserve inherited
obligations; absence of a later finding does not prove its closure.
"""

ORACLE_CONTRACT = """TEST ORACLE CONTRACT:
For consequential correctness, security and recovery fixes, demonstrate that
the negative test reaches the intended behavior and detects the actual defect,
not an incidental earlier failure. Prefer reproduction on the pre-fix candidate
or a safe targeted negative control in a disposable test context. If impractical,
specify an independent observable oracle and explain why. Never alter protected
workflow evidence, published candidates or required gates to manufacture evidence.
Assert relevant effects and non-effects, retain positive controls and inherited
regressions, and report executed evidence rather than test existence or coverage alone.
"""

REVIEW_CONTRACT = """REVIEW CONVERGENCE CONTRACT:
Inspect the whole frozen change and prior corrective obligations. Search equivalent
in-scope paths for each discovered defect class, and report supported issues together.
For each finding return defect_class (reusable concise label), relationship
(new, same_class, incomplete_prior_fix, regression, uncertain), related_findings
(exact earlier reference strings from the historical index), and relationship_evidence
(concise source/evidence rationale). New requires no references; same_class,
incomplete_prior_fix and regression require a reference. Use uncertain if evidence
is insufficient. Regression requires evidence of previously established behavior.
Never infer relationships merely from reused IDs or similar wording. Correlation
never suppresses a valid finding or authorizes PASS. Do not invent requirements
or assume malicious behavior outside the binding trust model. For CHANGES_REQUIRED
include the closure matrix in the proposed plan; challenge test discrimination.
Distinguish a demonstrated defect, an actionable diagnostic gap and unavailable
historical observations. Never infer a cause from later passing runs. Identify
each retained failure, changed evidence and outstanding decision separately.
If only an indispensable maintainer decision remains, report it explicitly
instead of prescribing another identical attempt. Evaluate any pinned maintainer
disposition against its exact original scope and all of its conditions.
"""

REASSESSMENT_CONTRACT = """CONVERGENCE REASSESSMENT REQUIRED:
Reassess the whole authorized PR, original requirements, current source and
historical findings before another fixup. Identify recurring classes, incomplete
fixes, regressions, duplicated invariants and underlying design assumptions.
Compare a consolidated in-scope refactoring with localized repair, then justify
the smallest design that closes affected classes and preserves prior obligations.
For an incomplete prior fix, identify why the earlier design failed and what
new evidence or different mechanism makes the next attempt discriminating.
Do not assign a historical root cause from successful reruns or ask the coder
to recreate unavailable observations. Preserve independent actionable defects.
If safe correction needs an unapproved architecture or scope decision, return
BLOCKED with evidence and alternatives. No additional attempt, reset of budgets,
acceptance relaxation or review waiver is authorized by this threshold.
"""


def valid_threshold(value: object) -> bool:
    return type(value) is int and 0 <= value <= 100


def reassessment_required(revision: int, threshold: int) -> bool:
    return threshold > 0 and revision >= threshold


def compact_feedback(revision: int, feedback: dict) -> dict:
    """Retain historic findings, identities and locators, not repeated bodies.

    Current feedback is never compacted. Unstructured legacy review proposals
    remain complete because their summary alone is insufficient.
    """
    result = {
        "revision": revision,
        "source": feedback.get("source"),
        "summary": feedback.get("summary"),
        "reviewed_head": feedback.get("reviewed_head"),
        "previous_plan": feedback.get("previous_plan"),
        "feedback_file": f"feedback-{revision}.json",
        "review_plan": feedback.get("review_plan"),
        "findings": [
            {key: value for key, value in finding.items() if key not in _RAW_TAILS}
            if isinstance(finding, dict) else finding
            for finding in feedback["findings"]
        ],
    }
    if "review_findings" in feedback:
        result["review_findings"] = [
            {**finding, "reference": f"review-{revision}:{finding['id']}"}
            for finding in feedback["review_findings"]
        ]
    elif "plan_markdown" in feedback:
        result["legacy_review_plan_markdown"] = feedback["plan_markdown"]
    return result


def valid_correlation(finding: dict) -> bool:
    related = finding.get("related_findings")
    relationship = finding.get("relationship")
    return (
        isinstance(relationship, str) and relationship in RELATIONSHIPS
        and isinstance(related, list)
        and all(isinstance(ref, str) and ref.strip() and ref == ref.strip() for ref in related)
        and len(related) == len(set(related))
        and all(isinstance(finding.get(key), str) and finding[key].strip()
                for key in ("defect_class", "relationship_evidence"))
        and (relationship != "new" or not related)
        and (relationship in ("new", "uncertain") or bool(related))
    )


def references_known(findings: list[dict], history: list[dict]) -> bool:
    known = {
        finding["reference"] for feedback in history
        for finding in feedback.get("review_findings", [])
    }
    return all(set(finding.get("related_findings", [])) <= known for finding in findings)


def recurring_findings(history: list[dict]) -> list[str]:
    """Require an explicit same-class edge across consecutive review rejections.

    A correction revision may instead be a VERIFY/CI failure. Never infer a
    match from similar text, identical local IDs or the cycle number.
    """
    if not history or history[-1]["source"] != "codex_review":
        return []
    prior: dict = next((item for item in reversed(history[:-1]) if item["source"] == "codex_review"), {})
    incomplete = {
        (f["reference"], f["defect_class"]) for f in prior.get("review_findings", [])
        if f.get("relationship") == "incomplete_prior_fix" and valid_correlation(f)
    }
    return [
        f["reference"] for f in history[-1].get("review_findings", [])
        if f.get("relationship") == "incomplete_prior_fix" and valid_correlation(f)
        and any((ref, f["defect_class"]) in incomplete for ref in f["related_findings"])
    ]
