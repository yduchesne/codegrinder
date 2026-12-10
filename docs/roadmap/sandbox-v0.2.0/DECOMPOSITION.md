# Sandbox v0.2.0 — decomposition reassessment

This is an operator-facing assessment of [the sandbox roadmap](ROADMAP.md),
not an additional executable roadmap. The existing
[sandbox architecture](../../SANDBOX_ARCHITECTURE.md), PR IDs, dependencies,
statuses, quality gate and auto merge mode remain authoritative. Do not amend
the roadmap during an active PR Cycle without compatible recovery support.

Before starting, consider these dependency-ordered, independently reviewable
increments rather than implementing multiple safety-critical contracts at once:

| Existing PR | Recommended independent increments |
| --- | --- |
| S03 | Typed settings/capability admission and owned lifecycle; mandatory real confinement/resource/termination gate |
| S04 | Trusted snapshot/private Git metadata; bounded collection and validated recoverable import |
| S06 | Credential/environment isolation and authentication; externally enforced egress and bypass/denial qualification |
| S07 | Agent adapter execution and health integration; independent VERIFY; fixture-manager connectivity and failure propagation |
| S08 | Durable intent and identity; crash-window reconciliation and import recovery; combined fixture/sandbox cleanup and resume qualification |
| S10 | End-to-end functional qualification; adversarial and recovery runtime qualification; public admission only after both pass |

S01, S02, S05, S09 and S11 appear comparatively cohesive. Reassess the
actual scope during PLAN. Identify each increment's binding invariants,
authoritative validated representation, external effects, and discriminating
tests. Keep intermediate execution unavailable if incomplete integration would
be unsafe. Do not defer required real-runtime or security evidence beyond
the merge at which the corresponding behavior is accepted.

The highest-priority proposed splits are S07 and S08, which cross fixture,
sandbox, adapter, verification and durable state boundaries. Require one
shared ownership/recovery model, not duplicated validation. S04 and S06 also
combine independent safety domains. S03's first real runtime gate must be
established before dependent behavior is accepted; S10 must remain a final
independent end-to-end gate.

These are recommendations for an explicit operator roadmap revision before
starting, not authorization to change the executable roadmap in a coding
attempt. Local workflow state is unavailable to a repository-only review;
the existing roadmap remains unchanged in this PR.
