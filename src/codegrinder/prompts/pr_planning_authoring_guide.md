# Detailed PR Plan Authoring Guide

> **Project-specific precedence:** The target repository's actual architecture, roadmap, engineering policies, test policies, supported toolchain, CI contracts and approved constraints define the design and mandatory gates. Use verified repository paths, APIs, commands and evidence rather than illustrative examples. This generic guide supplements those requirements; it cannot override Codegrinder's orchestrator, roadmap scope, read-only planning/review, or agent authorization boundaries. The orchestrator owns Git commits, publication, merge and durable workflow artifacts. Never instruct a coding agent to perform an operation the orchestrator reserves for itself.

## Purpose

This document defines the recommended structure, level of specificity, and authoring process for a **Detailed PR Execution Plan**.

It is intended for implementation PRs that will be executed by a coding agent, especially a lower-reasoning agent that performs well when given:

- a narrow architectural objective;
- an accurate description of the current codebase;
- explicit reuse requirements;
- concrete implementation sequencing;
- precise invariants;
- deterministic tests;
- clear acceptance criteria;
- explicit non-goals and STOP conditions.

A detailed PR plan is **not** a roadmap entry, design brainstorm, or general feature specification. It is an executable implementation contract.

---

# 1. Core principle

A good detailed PR plan should make the coding problem substantially more deterministic before implementation begins.

The coding agent should not need to make major architectural decisions while implementing the PR.

The plan should answer:

```text
Why does this PR exist?
What exactly is wrong or missing on the configured base branch?
What architecture already exists?
What must be reused?
What is the desired final behavior?
What files/components are likely involved?
What order should implementation follow?
What invariants must remain true?
How will each behavior be tested?
What is explicitly outside scope?
When must the coding agent STOP instead of improvising?
How will a reviewer determine that the PR is complete?
```

The desired effect is:

```text
architecture/reasoning
        happens primarily during planning

implementation
        becomes constrained execution

review
        verifies conformance to explicit invariants
```

---

# 2. Prerequisite: inspect the configured base branch and current candidate

Never write a detailed plan solely from a roadmap, an earlier architectural discussion, a previous plan, memory of the repository, or assumptions about preceding work. Inspect the configured base branch at a verified revision and the implementation branch/worktree if one exists. Use the actual state available in the authorized environment; never mutate Git state merely to refresh context.

At minimum, inspect relevant:

- repository layout, module/component boundaries, public APIs and existing implementations;
- data models, contracts, persistence and state transitions;
- dependencies, toolchain pins, configuration, features and operational boundaries;
- unit, integration, real-boundary, recovery and fault-injection tests;
- authoritative build, test, security, coverage, deployment and performance policies;
- preceding PR implementation and evidence.

Verify the exact supported toolchain and versions required by the repository. Do not invent compatibility dimensions, commands or floating versions. Historical reports are evidence about their tested inputs, not necessarily current instructions.

Search for existing implementations of concepts the roadmap proposes. If a roadmap asks for a cache abstraction and a suitable abstraction already exists, specify its reuse; do not introduce a duplicate framework. The plan must describe the delta from the verified base and actual current candidate.

---

# 3. Reconcile roadmap scope with current implementation

After inspecting `main`, determine whether the roadmap PR is still correctly scoped.

There are three possible outcomes.

## Outcome A — Scope remains appropriate

Proceed with one detailed PR plan.

## Outcome B — Much of the roadmap work already exists

Narrow the detailed plan to the missing work.

Do not reimplement existing architecture merely to match old roadmap wording.

## Outcome C — The roadmap PR contains multiple independent architectural concerns

If independently reviewable concerns cannot fit the approved PR scope, propose a split to the operator and return a blocked result; do not silently change the roadmap or authorize the coding agent to split it.

A useful heuristic is:

> A coding-agent PR should normally have one dominant architectural problem.

For example:

```text
Bad monolithic scope:

data model
+ persistence migration
+ new service API
+ client integration
+ performance framework

Prefer independently reviewable deliverables, for example:

PR A — data and persistence contracts
PR B — service API
PR C — client integration
PR D — correctness and performance qualification
```

This pattern reduces implementation ambiguity and makes regressions easier to isolate.

---

# 3A. Replanning an in-progress PR

A detailed plan may be written after implementation has already started. In that case, do not treat the roadmap or original plan as if no work exists.

Inspect the implementation branch as well as the verified configured base branch, then classify each originally planned capability:

| Classification | Meaning | Plan treatment |
|---|---|---|
| DONE + VERIFIED | implementation exists and required evidence has passed | preserve it; do not reimplement; include regression coverage |
| DONE, NOT VERIFIED | implementation exists but required acceptance evidence is missing | verify it before completion |
| PARTIAL | only part of the required behavior exists | describe the exact remaining delta |
| NOT STARTED | required behavior does not exist | provide normal implementation steps |
| BLOCKED | progress requires a decision, dependency, or unavailable environment | apply the plan's STOP rules |

For an in-progress PR, the plan must explicitly distinguish:

```text
what is already implemented
what has actually been verified
what remains to implement
what remains only to verify
what prior evidence is reusable
what evidence must still be produced
```

Do not instruct the coding agent to rewrite working code merely because the original plan described its creation. Do not treat a status report as proof by itself; reconcile its claims with the branch and available test evidence.

---

# 3B. Execution evidence and completion discipline

For every mandatory quality or acceptance gate, distinguish three different facts:

```text
test/code exists
    !=
test was executed
    !=
test passed in the required environment/topology
```

A gate is complete only when the required command has actually executed successfully in the required environment. Compilation, code inspection, a related test, a previous run against different code, or reasoning that a test "should pass" is not acceptance evidence.

Plans should classify test evidence where relevant:

```text
baseline evidence
    proves the starting branch/environment was healthy

regression evidence
    proves previously delivered behavior remains healthy

feature acceptance evidence
    proves the new capability itself works
```

**Regression evidence must not substitute for feature acceptance evidence.**

If a repository defines an authoritative test harness, name it and require it for acceptance. Distinguish what is tested from how the required topology is established. For example, if a repository-prescribed integration harness establishes the real service topology, a unit test against a fake adapter is not equivalent acceptance evidence.

Include exact commands when command form, environment variables, browser/project selection, worker count, retry count, cycle count, or harness setup materially changes what is exercised. Otherwise, naming the repository-prescribed gate is sufficient.

For integration/stability work, state the authoritative harness, actual production execution path, deterministic substitutions, required real-service or local topology, concurrency, retry settings, and repeat counts. A fake dependency does not establish real-boundary acceptance. A benchmark is not a correctness test.

---

# 3C. Required failure classification

When a mandatory gate fails, the plan should require the coding agent to classify the failure as one of:

1. introduced regression;
2. feature implementation defect;
3. deterministic pre-existing failure;
4. nondeterministic/flaky failure;
5. environment/harness failure.

A failure may be called pre-existing only after reproducing it on the relevant baseline/base commit or otherwise producing equivalent evidence. A failure may be called flaky only after evidence demonstrates nondeterminism. "Unrelated" is not a sufficient classification by itself.

The final implementation report must state unresolved failures explicitly. Do not hide them behind reruns, retries, or a green subset.

---

# 3D. Status is derived from acceptance

Keep these states separate:

```text
implementation status
test/evidence status
PR completion status
roadmap/documentation status
```

A feature can be implemented but unverified. A test can exist but be unexecuted. A PR is complete only when its mandatory acceptance gates pass.

Roadmap completion markers, release notes or equivalent status documentation are consequences of verified acceptance, never evidence of it. Do not modify roadmap status, publish, merge or release unless the governing workflow explicitly authorizes it; Codegrinder retains these ownership boundaries and requires verified merge evidence.

---

# 3E. Correctness-first planning and adversarial verification

A common planning failure mode is that an implementation can pass extensive tests and coverage gates while violating an untested semantic invariant. Apply the following requirements to **all substantive PR plans**. Scale the depth to the actual risks: a documentation-only change needs a concise rationale, not a fabricated fault-injection matrix.

## Required correctness contract

Before prescribing implementation steps, specify:

1. **Observable invariants:** state what must always hold, including positive and negative properties. Express each as a falsifiable statement with a named acceptance check. Distinguish invariants inherited from existing contracts from new PR-specific ones.
2. **State and boundary analysis:** enumerate relevant initial, intermediate, terminal, empty, minimum, maximum, overflow, invalid, repeated, and interrupted states. For stateful systems, identify transitions and visibility/atomicity boundaries.
3. **Failure-mode matrix:** for each applicable failure (invalid input, corruption, partial I/O, timeout, cancellation, concurrency, retry, resource exhaustion), specify expected result, error type, cleanup/rollback, and whether the state remains usable. Mark inapplicable categories explicitly rather than inventing scenarios.
4. **Cross-component impact matrix:** list every public API, producer, consumer, codec, storage path, and query path sharing the invariant; specify which must change, which must remain unchanged, and the regression tests for each. A correction in one entry point does not establish correctness in sibling paths.
5. **Oracle and adversarial strategy:** explain how tests distinguish correct behavior from a plausible incorrect implementation. Prefer independent reference implementations, differential tests, metamorphic properties, round-trip properties, or model-based tests **when a trustworthy oracle is feasible**. Do not use a second copy of the production algorithm as an allegedly independent oracle.
6. **Residual risks:** record properties not proven by the planned tests, why, their severity, and the explicit disposition (accepted, deferred with owner/PR, or STOP). Do not silently call a coverage percentage proof of semantic correctness.

For each invariant, require at least one positive acceptance case and, where meaningful, a counterexample or negative case. Trace invariant IDs to implementation steps, test IDs, and final evidence. Test count and line coverage supplement this traceability; they do not replace it.

## Derive tests systematically

Construct adversarial cases **before implementation** using the relevant dimensions, not an arbitrary list of happy paths:

- empty, singleton, multiple, and degenerate inputs; exact-at-limit and one-over-limit;
- nesting, composition, negation, optional/nullable behavior, and operator ordering **where the domain has those concepts**;
- serialization round trips, canonicalization, deterministic ordering, and malformed/truncated data;
- cancellation and resource limits on fast paths, no-op paths, error paths, and all sibling APIs;
- concurrency, retries, crash points, stale state, and recovery **where state or I/O is involved**.

Use property-based, differential, fuzz, model-based, or fault-injection testing when risk warrants it and the repository has a suitable harness. Specify the oracle, generation bounds, seed/reproduction mechanism, and failure minimization where applicable. If such testing is not useful or feasible, explain briefly; do not add dependencies or infrastructure solely to satisfy a checkbox.

## Pre-implementation correctness gate

Before modifying production code, the coding agent must:

1. map each invariant to the planned acceptance tests and affected paths;
2. challenge the plan with concrete counterexamples and missing failure transitions;
3. identify ambiguity or contradictions that affect correctness;
4. **Apply the plan's preauthorized decision matrix**: AUTO-RESOLVE only under a precise preapproved rule; DEFER AND CONTINUE for safe independent work while recording the open decision; HARD STOP for affected work that cannot safely proceed. Do not silently invent a semantic or architectural choice. If a required matrix is missing, request a corrected plan.

The agent may identify missing cases, but may not redefine approved contracts or expand PR scope without authorization. Record the completed gate in the PR artifact report.

## Separate implementation and correctness acceptance

**Implementation gate:** required functionality exists, compiles, and passes prescribed checks.

**Correctness gate:** invariant-to-test traceability is complete; adversarial, negative, boundary, and applicable cross-component/failure-path checks have executed successfully in their required topology; residual risks are disclosed.

Both gates must pass before reporting a PR ready for acceptance. A green suite, high line coverage, or an agent's self-review alone does not establish semantic completeness. Require a final adversarial self-review naming plausible ways the implementation could still violate each high-risk invariant, with evidence or explicit residual-risk disposition.

---

# 3F. Continuous execution authorization and non-blocking checkpoints

Every detailed execution plan **MUST** include an explicit, plan-independent continuous-execution rule. Once the plan is approved and the coding agent is authorized to execute it, that authorization covers **all prescribed stages and routine checkpoints**, unless the plan explicitly defines a narrower authorization boundary. A successful baseline preflight, completion of a stage, an AUTO-RESOLVE exception, or a passing test gate **does not** require renewed permission to continue.

The plan **MUST** instruct the agent:

> **Continuous execution authorization:** Execute the approved plan from its authorized starting point through all remaining prescribed work without asking for routine reconfirmation. Continue automatically after successful preflight, stage completion, permitted AUTO-RESOLVE decisions, and ordinary verification checkpoints. Stop affected work only for an explicitly applicable HARD STOP, a genuinely missing human decision, or an essential external dependency that prevents that work. When the obstacle is isolated, record its scope and continue every independent, safe, authorized task. Do not reinterpret an informational checkpoint as a request for approval.

## Mandatory execution behavior

1. **Classify before pausing.** Map each obstacle to the plan's exception-handling matrix using its exact rule, trigger and evidence. A generic uncertainty or desire to report progress is not a stopping condition.
2. **AUTO-RESOLVE means act and continue.** Apply an approved rule within its stated preconditions, record the outcome, and execute the next unblocked step.
3. **DEFER AND CONTINUE means continue.** Mark the dependent decision or gate as blocked, preserve its evidence, and perform all independent authorized work without silently choosing an architecture.
4. **HARD STOP is scoped.** Stop the affected work immediately. Stop the entire plan only when the blocker cannot be safely isolated or the plan expressly requires a global halt.
5. **External blockers do not automatically block local work.** Missing credentials, unavailable external services, CI access, or human-run qualification environments must be documented accurately; they do not justify abandoning unrelated implementation, tests, evidence or documentation. Never claim an unverified gate passed.
6. **Human approval remains mandatory where prescribed.** The continuous-execution rule does not authorize a new architecture, scope expansion, destructive action, merging, release, approval of residual risk, or bypassing acceptance gates. Explicit approval requirements in the plan remain binding.
7. **Completion reporting is not a permission request.** Report completed work, immutable source revisions, test evidence, blocked gates, and the precise next action. Ask a question only when an unresolved decision is actually necessary for further dependent work.

The plan author must make this authorization explicit in the opening execution contract and reflect it in the exception matrix, the implementation sequence, and the final coding-agent instructions. Do not hardcode stage identifiers or a fixed number of stages into this generic rule: execution stages are **defined by the individual plan**.

Continuous execution does not mean repeatedly running comprehensive acceptance gates before implementation is complete; authors must schedule terminal gates under Section 3G.

---

# 3G. Cost-aware verification scheduling and terminal-gate readiness

**This section governs authors of detailed PR execution plans; it is not a set of instructions for the coding agent to discover or interpret.** The plan author MUST translate the requirements below into explicit, task-specific stages, gate definitions, commands, readiness checks, exception decisions and evidence instructions **inside the generated execution plan**. A citation to this guide alone does not supply executable instructions.

Required verification is not optional, but **when it runs matters**. Repeatedly executing a costly final acceptance matrix while known implementation, fixtures or mandatory test oracles are unfinished wastes resources and produces evidence that will be invalidated by subsequent changes. Conversely, deferring every test until the end hides defects. The plan must distinguish these activities:

| Verification class | Purpose and permitted timing | Examples (illustrative, not universal) |
|---|---|---|
| **Baseline / prerequisite** | Establish required starting conditions **before** dependent work; run only the scope needed for that decision. | Existing failure reproduction, toolchain compatibility prerequisite, indispensable storage-service qualification. |
| **Incremental / focused** | Give prompt feedback throughout implementation, after relevant edits or milestones. Repeat when affected code changes. | Targeted unit tests, affected contract/regression tests, static checks, small real-boundary slices, fixture and oracle probes. |
| **Terminal / comprehensive** | Establish final acceptance for the **completed, stable candidate** after the plan's readiness condition is met. Normally execute once per qualifying frozen candidate; repeat when a concrete failure or invalidating change requires it. | Full required feature matrix on the supported toolchain, complete integration or stress campaign, coverage qualification, full correctness sweep, performance qualification, release or deployment verification. |

Classify by **dependencies, cost, invalidation risk and the purpose of the evidence**, not by a command's name. A small mandatory integration test may be incremental; an expensive repeat of the same harness may be terminal. An early comprehensive run is permitted when necessary to establish a prerequisite or investigate a real defect, but its purpose must be stated and its evidence must **not** be misrepresented as final acceptance of unfinished work. The same distinction applies to external-service tests, security scans, data migrations, benchmark campaigns and any other expensive or disruptive gate.

## Mandatory readiness admission for terminal gates

For each terminal gate or terminal group, the plan author MUST define an observable, deterministic **ready-to-run predicate**. Unless a gate has a separately justified earlier dependency, the predicate must require:

1. **Implementation inventory closed:** all mandatory implementation steps, fixtures, acceptance-test bodies, assertions, negative cases and work-item dependencies that can affect the gate are implemented. An outstanding required row is **not** closed by a green test suite or by declaring the PR `BLOCKED`.
2. **Focused verification passed:** relevant targeted checks and representative real-boundary tests have executed on the current candidate; defects and expected error behavior have been addressed. These do not substitute for final gates.
3. **Candidate stable:** source, tests, dependency manifests, feature configuration and any other inputs relevant to the gate have been frozen and identified by a fixed revision or an equally explicit immutable input identity; when the orchestrator owns commits, record the authorized worktree/candidate identity instead of committing. The plan states which changes invalidate that identity.
4. **Execution prerequisites available:** the required topology, dependencies, resource limits, harness inputs and credentials are ready, or a specific documented blocker has been classified under the exception matrix. A genuine isolated blocker does not prevent independent authorized work.

**If readiness is false, the generated plan must direct continued implementation or targeted diagnosis, not start terminal verification merely to record progress.** If readiness cannot be achieved because of a concrete HARD STOP or external dependency, preserve the incomplete status and do not claim terminal acceptance. Continue other safe, independent work under Section 3F.

## Required gate schedule in every applicable execution plan

The plan author MUST include a gate schedule (table or equivalent) that supplies, for each mandatory gate or sensible group:

| Required field | What the generated plan must decide |
|---|---|
| **Gate and acceptance purpose** | What invariant or outcome the gate establishes; whether it is baseline, incremental or terminal. |
| **Timing / prerequisite** | The exact step or observable condition that permits execution. For terminal gates, reference the plan's readiness predicate and fixed candidate identity. |
| **Invocation / topology** | Authoritative commands, versions, feature sets, environment, real-service topology, repetitions and evidence artifacts where they affect correctness. |
| **Invalidation / rerun policy** | Which changes or failures require repeating this gate, its dependent gates or the whole acceptance matrix. |
| **Outcome and disposition** | PASS/FAIL/BLOCKED/NOT APPLICABLE rules, required evidence and the next authorized action. |

Assign applicable gates explicitly to focused local verification, hosted CI, selected real-service verification, full milestone qualification or N/A. State the governing policy for each acceptance claim. Where the repository uses change-based CI selection, verify the complete delta, classifier scope, dependency/manifest impact, required-job aggregation and conservative fallback. Explain distinct supported configurations and any policy-authorized equivalent coverage substitution. Do not duplicate broad hosted regression locally solely because CI runs it. Path selection never waives required real-boundary acceptance.

Use a **two-stage validation cadence** in the generated implementation sequence:

1. **Implement and validate incrementally.** Execute scoped, inexpensive checks after affected edits; finish all mandatory behavior and tests. Before any expensive final sweep, perform an explicit source-level inventory audit. Do not freeze a candidate while known mandatory rows are unfinished.
2. **Admit and verify the final candidate.** Once the readiness predicate is true, freeze the candidate and run each mandatory terminal gate in the plan's specified order, recording its exact input revision and results. Only after all required gates pass may the plan authorize completion-status updates; human approvals, merges or releases remain separately controlled.

For the normal successful path, **avoid repeated complete terminal campaigns on partial candidates**. A plan may group related terminal commands to minimize setup and compilation duplication, but must preserve every required configuration and acceptance topology. Prior results may be reused only where the plan explicitly demonstrates that the inputs, relevant code/test/configuration, toolchain, topology and acceptance scope are equivalent and the governing testing policy permits reuse.

**A terminal failure is not permission to weaken or skip a gate.** Classify it under Section 3C, apply an authorized correction, and rerun affected mandatory checks after any invalidating change. If a source/test/manifest/CI change invalidates the full final matrix under the target repository's authoritative engineering policy, the plan must require the full affected rerun on a new immutable candidate. “Normally once” is a scheduling goal, **not** a cap on necessary reruns. Documentation-only follow-ups need an explicit determination of whether they change any verification input; they cannot silently invalidate or waive evidence.

Automated CI may run on pushes regardless of the locally planned sequence. Do not suppress required CI or treat its premature green result as proof that unfinished acceptance cases exist. Similarly, do not postpone a safety-critical prerequisite, a test required to choose a design, or an authoritative gate that the repository explicitly mandates earlier; classify it as baseline/incremental and record why.

## Applicability to fixups and interrupted PRs

When writing a fixup or continuation plan, reconcile the current branch and existing receipts with Section 3A. Preserve verified work and reuse qualifying evidence. List all still-open work before scheduling the next terminal campaign; **do not instruct the agent to repeat a full QA sweep after each small fix**. Specify the new readiness boundary, frozen revision, invalidation policy and any genuinely needed reruns.

The generated plan must encode these timing rules in the **opening execution contract, implementation sequence, gate schedule, decision matrix and closeout criteria**. The agent must not have to infer which gate is terminal, whether readiness has been reached or whether another run is justified.

---

# 4. Recommended document structure

The generated plan must satisfy the orchestrator's structured response and required top-level headings `## Scope`, `## Steps`, `## Tests`, `## Decision Matrix`, and `## Stop Conditions`. Organize the following recommended content within those headings using subsections. Do not replace the required headings with this outline or create files directly.

```text
Title
Purpose
Architectural invariants and invariant-to-test traceability
Correctness risk, adversarial cases, cross-component impact, and oracle strategy
Pre-implementation correctness gate
Current-base facts
In-progress status/evidence reconciliation (when applicable)
Scope
Explicitly out of scope
Detailed implementation parts/steps
Test matrices
Integration/vertical-slice tests
Authoritative test harness / execution topology (when relevant)
Failure classification and completion evidence
Verification staging, terminal readiness, invalidation and rerun policy
Documentation updates
Expected files changed
Files that should normally not change
Explicit reuse requirements
Preauthorized Architectural Decisions and Exception-Handling Matrix (mandatory)
STOP conditions and escalation
Recommended implementation sequence
Reviewer checklist
PR-level acceptance criteria
Suggested PR description
Dependency/next-PR context
Critical coding-agent rules
```

Not every PR requires every section, but omission should be deliberate.

---

# 5. Title

Use an exact PR identifier and a narrow capability description, e.g. `# PR-002 — Request Validation Contract and Conformance Tests`. Avoid vague titles such as "improvements" or "miscellaneous fixes".

---

# 6. Purpose

The Purpose section explains **why this PR exists** and what architectural problem it closes.

It should normally include:

1. what preceding PRs delivered;
2. what remains incomplete or incorrect;
3. what this PR will establish;
4. what major future PR depends on it.

Example pattern:

```markdown
## Purpose

PR X completes the application-level execution seam introduced by PR Y.

The configured base branch already provides A, B, and C. It does not yet provide D.

PR X therefore adds D without redesigning A/B/C.

The dominant architectural concern is:

> [one-sentence invariant/problem statement]
```

The Purpose section should make it impossible to mistake the PR for a broader feature phase.

---

# 7. Architectural invariants

State the rules that must remain true regardless of implementation details. These are more important than class names.

Illustrative examples (select only applicable, verified invariants):

```text
Invalid inputs are rejected before side effects.
Readers never observe partially published state.
A retry of an idempotent operation cannot duplicate an effect.
A disabled optional integration does not require its external service.
Resource limits apply consistently across equivalent entry points.
```

Use diagrams where they clarify ownership and visibility. Express the invariants as falsifiable statements linked to tests and evidence. An invariant is not a license for the coding agent to choose a new architecture.

---

# 8. Current-base facts

Inspect the verified configured base branch and actual candidate. Document actual modules, source paths, public interfaces, implementations, tests, and preceding PR semantics. Show essential contract snippets in the repository's actual language. Explicitly name existing abstractions to reuse. Do not invent paths or APIs from the roadmap.

---

# 9. Scope

Define what the PR owns using capability-oriented subsections, such as request validation, persistence consistency, API behavior, or deployment configuration. Each item must serve the dominant architectural concern. Respect the roadmap's allowed paths and acceptance criteria.

---

# 10. Explicitly out of scope

State adjacent work and protected contracts explicitly. Exclude unrelated API redesigns, storage migrations, dependencies, infrastructure, performance changes, or other capabilities not authorized by the roadmap. Assign deferred work to its owner. STOP if an excluded capability becomes necessary.

---

# 11. Detailed implementation sections

Break work into numbered parts and steps: existing contracts, behavior and state changes, integration, verification and documentation. Each step specifies **where, what, why, required behavior, constraints, and acceptance criteria**. Use verified file paths; distinguish mandatory behavior from illustrative implementation details.

For example, a change to existing request validation might specify which entry points reuse the validator, the exact accepted/rejected values, the required error mapping and tests proving that no side effects occur on rejection. Do not redesign unrelated interfaces.

---

# 12. Distinguish identities and representations

Where applicable, distinguish logical entity IDs, resource identifiers, versions, content digests, storage keys, request/attempt identities and cache identities. Specify which are stable across updates, retries, migration and recovery. Define canonicalization and collision behavior; avoid treating two distinct identities as interchangeable.

---

# 13. Define ownership boundaries

Specify which existing component owns validation, state transitions, authoritative data, publication, external effects, resource lifecycle and cleanup. Identify consumers and permitted dependencies. Avoid duplicate ownership and conflicting sources of truth.

---

# 14. Commit, visibility and durability boundaries

For stateful changes, specify persistence, transaction or publication boundaries, visibility, crash windows, retries, reader consistency, cleanup and recovery. Distinguish authoritative data from disposable derived data. Verify the actual guarantees of the filesystem, database, service or external API; never assume transactional or conditional-write semantics.

---

# 15. External boundaries and deterministic tests

Fake external or nondeterministic boundaries, not the core architecture under test. Exercise the same production logic with deterministic adapters for unit and fault-injection cases. Run real-boundary integration tests where the PR affects filesystem, database, network, process, hardware or service behavior. Document exactly which boundaries are real and which are substituted.

A fake dependency can establish deterministic error handling but cannot establish correctness of an actual service or deployment topology.

---

# 16. Verify external framework contracts

If the PR depends on a language runtime, framework, library, cloud service, protocol, filesystem or operating system contract, verify the exact current contract before finalizing instructions. Prefer installed dependency source/API, authoritative documentation and current upstream schemas. Do not prescribe remembered APIs. Add a STOP condition if a required contract cannot be verified.

---

# 17. Deterministic behavior tables

For policy/state-machine work, define cases in tables.

Example:

| Case | Input | Expected |
|---|---|---|
| exact entity capacity | pivot already admitted | allowed |
| entity overflow | new entity | rejected |
| repeated pivot | already investigated at equal/better depth | skipped |
| unchanged evidence | analysis already performed | no repeated analysis |

Tables are particularly effective for low-reasoning coding agents because they convert policy into finite cases.

---

## Mandatory coverage and integration acceptance

For executable changes, follow the target repository's actual coverage thresholds, measurement scope, supported configurations, exclusions and QA policy. Do not invent a universal percentage or claim component coverage proves whole-project compliance. Identify uncovered new behavior and applicable tests. Documentation-only changes mark irrelevant code gates N/A with a rationale.

Specify **both relevant unit tests and relevant integration tests**. Integration tests must exercise real production boundaries wherever the PR affects them; examples include persistence/restart, real external API interactions, transactional visibility, resource lifecycle, and end-to-end application workflows. Deterministic fakes and fault injection supplement but do not replace required real-boundary acceptance. A feature is not complete merely because unit tests pass or the coverage threshold is met.

Required acceptance evidence where applicable: repository-prescribed coverage command executed and threshold met; targeted unit suite passed; named integration harness/topology executed and passed; relevant failure and recovery scenarios passed. Classify missing infrastructure as BLOCKED and failures using the guide's required failure taxonomy. The roadmap may be marked DONE only after all mandatory gates succeed.

---

# 18. Unit test matrix

Specify important unit cases explicitly.

Use stable IDs when useful:

| ID | Case | Expected |
|---|---|---|
| C1 | valid input | accepted |
| C2 | duplicate identity | rejected |
| C3 | missing provenance | rejected |
| C4 | exact budget capacity | legal |
| C5 | budget overflow | rejected |

Benefits:

- coding agent can map implementation to tests;
- reviewer can detect missing cases;
- plan discussion can refer to a stable case ID;
- future fixup plans can identify regressions precisely.

Do not attempt to enumerate every trivial test.

Enumerate behavioral boundaries.

---

# 19. Integration and vertical-slice tests

Exercise an actual production path from representative input through the affected components to an independently verified observable result. Cover the required real deployment topology, relevant invalid inputs, interrupted operations, retries and recovery. Define exact assertions, fixtures, cleanup, harness and evidence. Unit fakes cannot substitute for required production-path acceptance.

---

# 20. Failure behavior

Specify expected errors for invalid inputs, corrupt or missing state, incomplete operations, conflicts, unsupported behavior and exceeded resource budgets, where applicable. Define visibility, rollback, cleanup, cancellation and recovery guarantees. Never expose incomplete state or silently downgrade an error.

---

# 21. Idempotency

For each retryable operation, specify identity, safe repetition, side-effect boundaries, duplicate prevention, atomic publication if relevant, temporary-resource cleanup and stable visibility. Retried operations must not corrupt authoritative data or duplicate an externally visible effect.

---

# 22. Data, interfaces and compatibility

For changes to persistent or externally visible representations, specify versioning, compatibility, migration or rebuild expectations, integrity checks, recovery and retention. Distinguish authoritative data from disposable state. Do not silently change public contracts or promise cross-version compatibility without an explicit approved decision.

---

# 23. Documentation updates

Name the exact authoritative files that exist in the target repository and the changes required: architecture and ownership contracts, roadmap scope, operator instructions, test or performance reproducibility and engineering policy as applicable. Do not mark completion or modify roadmap status before authorized acceptance. Do not fabricate documentation paths.

---

# 24. Expected files changed

Provide a repository-verified map of source, tests, configuration, scripts and documentation that may change. Label proposed paths as illustrative until verified. Respect the roadmap's allowed paths.

---

# 25. Files that should normally not change

Identify protected and unrelated areas, public contracts, configuration, dependencies, tests and policies outside the authorized scope. Unexpected changes require a preauthorized decision or STOP.

---

# 26. Explicit reuse requirements

List existing interfaces, abstractions, implementations, helpers and test harnesses that must be reused. Avoid duplicate frameworks. Confirm existence and applicability against the actual base and candidate rather than assuming roadmap targets exist.

---

# 27. Preauthorized Architectural Decisions and Exception-Handling Matrix

## Mandatory requirement and purpose

**Every detailed PR plan MUST include a Preauthorized Architectural Decisions and Exception-Handling Matrix.** This applies to both implementation and investigation/documentation plans. The plan author must inspect current source and relevant approved contracts, anticipate foreseeable exceptions, and secure approval of substantive architectural rules *before* authorizing AUTO-RESOLVE.

**The purpose is uninterrupted investigation and safe independent progress, not autonomous approval of unresolved architectural changes.** The matrix moves foreseeable decisions into planning; it never delegates architectural authority to the coding agent. Silence, an ambiguous instruction, or a general design principle is not preauthorization.

## Three mandatory categories

| Category | Trigger | Required agent behavior | Evidence and acceptance |
|---|---|---|---|
| **AUTO-RESOLVE** | An exact, applicable rule is expressly preauthorized in the plan and its source-level preconditions hold | Apply only that rule, verify its bounds, and continue. Never generalize it or override existing invariants. | Record the trigger, rule ID, source evidence, action, and verification. |
| **DEFER AND CONTINUE** | An architectural question remains open, but independent work can safely proceed without assuming its resolution | Record the question, options, implications, and recommendation; continue independent investigation/testing/documentation. Do not implement the dependent choice or finalize its contract. | Mark the affected gate DECISION REQUIRED/BLOCKED, identify dependent work, and obtain human approval before closure. |
| **HARD STOP** | Continuing affected work would violate an approved invariant, risk corruption/data loss, exceed scope, rely on an unverified safety-critical assumption, or require an unapproved irreversible architectural choice | Halt affected work immediately; do not improvise or weaken tests/contracts. Continue other tasks only if isolation and safety are demonstrable; otherwise halt the PR. | Report exact file/symbol, observation, invariant/authorization issue, impact, alternatives, and the smallest decision required from a human reviewer. |

## Required matrix fields and example

Every foreseeable condition must specify **ID, observable trigger/source check, category, authorized action or fallback, prohibited action, evidence, affected tasks/acceptance gates, and escalation/approval owner**. Prefer concrete repository-specific conditions. Example rows below are illustrative and are **not** blanket approvals for future PRs.

| ID | Trigger / source check | Category | Authorized response | Prohibited action | Gate / escalation |
|---|---|---|---|---|---|
| D-01 | Verified implementation differs from proposed design | DEFER AND CONTINUE | Preserve working behavior, document delta, continue unrelated audit | Rewrite implementation or approve a new contract | Affected contract DECISION REQUIRED; human reviewer |
| D-02 | Exact approved compatibility rule applies, all preconditions verified | AUTO-RESOLVE | Apply stated rule and record proof | Generalize beyond the rule | Record rule ID and evidence |
| D-03 | Next step would weaken durable publication or immutable snapshot visibility | HARD STOP | Halt affected work and request decision | Ship weaker guarantees | Human architecture approval |

## Execution protocol

1. Evaluate the matrix **before** acting on a foreseeable ambiguity. If multiple categories apply, use the most restrictive; approved architectural invariants always prevail.
2. AUTO-RESOLVE requires verified preconditions and an explicit preapproved rule. A surprising source finding does not authorize reinterpretation.
3. DEFER AND CONTINUE requires a decision register, dependent-task map, and clear status of each open gate. Continue independent work; never report unresolved contracts as frozen or accepted.
4. HARD STOP applies to affected work. Continue unrelated work only when it is demonstrably safe and independent. Otherwise halt the PR.
5. If a new condition is not covered by the matrix, HARD STOP affected work and report it. Continue independent work only where the approved plan explicitly authorizes that isolation; otherwise stop the PR. Obtain an amended plan before dependent work proceeds.
6. Investigation/documentation PRs may report open decisions for review; they cannot authorize subsequent implementation or mark blocked gates PASS until approvals occur.
7. Final reports must distinguish investigation, contract approval, implementation, test execution, and acceptance. Record applied rules, deferred decisions, and hard stops.
8. The matrix never waives repository QA, required real-boundary tests, coverage, fault classification, or source evidence.

Typical HARD STOP triggers include unapproved scope expansion, weakened correctness or durability, unverified external-system assumptions, unsafe side effects, unauthorized architectural changes, uncontrolled external services, or inability to meet mandatory correctness gates. Existing implementations that differ from a proposed plan require evidence and reconciliation—not automatic replacement.

---

# 28. Recommended implementation sequence

Phase 0: inspect the verified configured base branch and implementation branch (if any), run **necessary scoped baseline checks** and record failures.

Phase 1: establish the applicable API, data, behavior and state contracts and invariants.

Phase 2: implement the smallest authorized core change.

Phase 3: integrate affected real components and external boundaries as required.

Phase 4: complete required implementation and test oracles; run **focused** deterministic unit, integration, recovery and fault-injection checks as changes are made.

Phase 5: check terminal-gate readiness under Section 3G; run any required early diagnostic benchmarks only when justified, then run final correctness-gated benchmarks and instrumentation-overhead qualification at their prescribed admission boundary.

Phase 6: freeze the completed candidate, execute the **terminal** repository-prescribed verification matrix (including formatting, linting, testing, coverage and real-boundary gates as applicable), and reconcile documentation with verified results.

Do not invent exact command names; inspect the repository's current CI and scripts. The plan's stage definitions must distinguish routine focused checks from terminal campaigns and specify which changes require rerunning final checks. Required preliminary, safety-critical, CI and recovery gates remain mandatory.

---

# 29. Reviewer checklist

- [ ] Existing abstractions are reused; no duplicate framework.
- [ ] Observable invariants and applicable consistency, visibility and ownership boundaries hold.
- [ ] Required production boundaries, failure and recovery behavior are verified.
- [ ] Negative, boundary and cross-component cases are tested.
- [ ] Scope and non-goals are respected.
- [ ] Benchmarks are correctness-gated and reproducible when applicable.
- [ ] Required commands actually passed at their specified stage on the correct tested inputs; unresolved failures classified.
- [ ] Terminal gates were admitted only after their readiness prerequisites, with invalidating changes and reruns accounted for.
- [ ] Documentation reflects delivered behavior, not future promises.

---

# 30. PR-level acceptance criteria

State objective gates grouped by implementation, targeted/unit tests, integration/fault injection, correctness, benchmarking, regression, repository QA, and documentation. Required tests must **run and pass** in the specified environment. Exclude unsupported comparison semantics rather than presenting misleading results. Use repository-approved performance targets only. Completion claims require all mandatory gates; merge and roadmap updates remain governed by the orchestrator and operator.

---

# 31. Suggested PR description

Provide a short ready-to-use PR description.

It should summarize:

```text
what was added
what existing architecture was reused
what important invariant was established
what is explicitly not included
```

This is useful both for the coding agent and later review.

---

# 32. Dependency and next-PR context

Show the dependency-ordered sequence and identify the owner of deferred work. Do not absorb future work or alter roadmap dependencies without approval.

---

# 33. Critical coding-agent rules

**Execute continuously under the approved plan:** do not stop for routine phase transitions, checkpoints, successful preflight, or AUTO-RESOLVE outcomes. Apply the scoped HARD STOP / DEFER AND CONTINUE / external-blocker rules in §3F and §27; continue safe independent work. Do not interpret a status report as a request for reconfirmation.

**Reuse existing contracts. Do not invent architecture to resolve uncertainty. Fake external boundaries, not the core execution path. Preserve approved invariants, durability, security, compatibility and resource/performance constraints wherever applicable. STOP when the plan requires an architectural decision.**

---

# 34. Level of specificity

A detailed PR plan should be highly specific about:

```text
behavior
ownership
invariants
state transitions
persistence semantics
transaction boundaries
test cases
scope
failure behavior
reuse
```

It may be less prescriptive about:

```text
private helper names
minor file organization
local refactoring details
exact internal algorithms where multiple implementations satisfy the same contract
```

The goal is not to write the code in prose.

The goal is to remove architectural ambiguity.

---

# 35. What not to put in a detailed PR plan

Avoid speculative future-release designs, unrelated refactors, arbitrary helper naming, unbounded optional work, or generic advice detached from verified repository code. Prefer precise existing-trait reuse and concrete correctness gates over generic "follow best practices" instructions.

---

# 36. Plan sizing and PR splitting heuristic

Recommend a split when a PR combines independently reviewable concerns such as an API contract, a persistence migration, a new integration and performance qualification. Prefer small contract-first PRs, then implementation, integration and correctness/performance hardening. Do not alter the approved roadmap or authorize scope changes without explicit reconciliation.

---

# 37. Fixup and follow-up plans

For review defects, create a narrow fixup with the observed defect, required invariant, minimal changes, regression test, non-goals and acceptance. Do not rewrite the original plan.

For stopped/partially implemented PRs, inspect the verified configured base branch and the implementation branch, reconcile status reports against actual code and test evidence, classify DONE + VERIFIED / DONE NOT VERIFIED / PARTIAL / NOT STARTED / BLOCKED, preserve verified work, and plan only the remaining delta. Keep feature-specific acceptance distinct from regression evidence.

---

# 38. Review process after implementation

Review the implementation against:

```text
the configured base branch
+
detailed PR plan
+
architectural invariants
+
tests
```

Do not review only the diff mechanically.

Verify:

1. required behavior exists;
2. existing architecture was reused;
3. STOP-boundary features did not leak in;
4. tests actually exercise the intended production path;
5. negative/boundary cases exist;
6. documentation matches delivered behavior;
7. acceptance criteria are satisfied.

If implementation deviates from an illustrative private detail, evaluate actual conformance to the approved contract. A superior but unauthorized architectural change still requires explicit reconciliation; never approve it silently.

Behavioral and architectural contracts outrank incidental naming.

---

# 39. Reusable template

Copy this outline and fill in repository-verified details:

```text
# PR X — Narrow capability
Purpose and dominant invariant
Invariant/test traceability; state, boundary, failure, and cross-component matrices
Adversarial test and oracle strategy; pre-implementation correctness gate
Current-base facts and existing abstractions
In-progress branch/evidence reconciliation (if applicable)
In scope / explicitly out of scope
Detailed numbered implementation parts and steps
Applicable identities, ownership and durability boundaries
Unit-test matrix with stable IDs
Real-boundary integration and fault-injection matrix
Correctness and benchmark acceptance where applicable
Execution topology, exact authoritative commands and evidence
Verification classes, terminal-gate readiness, gate schedule and rerun/invalidation rules
Failure classification, cancellation and retry/idempotency behavior
Documentation updates
Expected files / normally unchanged files
Explicit reuse requirements
Preauthorized Architectural Decisions and Exception-Handling Matrix
AUTO-RESOLVE / DEFER AND CONTINUE / HARD STOP handling and reports
Ordered phases (scoped baseline -> implementation and focused checks -> readiness admission and freeze -> terminal QA)
Reviewer checklist and objective PR acceptance gates
Suggested PR description and next-PR dependencies
Critical coding-agent rules
```

Do not copy illustrative paths or commands without checking the configured base branch.

---

# 40. Compact authoring checklist

Before delivering a detailed PR plan, verify:

- [ ] The verified configured base branch was inspected.
- [ ] For an in-progress/follow-up plan, the implementation branch and status report were reconciled with actual code/evidence.
- [ ] Existing work is classified as DONE + VERIFIED, DONE NOT VERIFIED, PARTIAL, NOT STARTED, or BLOCKED where applicable.
- [ ] The roadmap scope was reconciled with actual implementation.
- [ ] Existing abstractions are explicitly identified.
- [ ] The PR has one dominant architectural concern.
- [ ] Invariants are explicit, falsifiable, and traced to acceptance tests and evidence.
- [ ] State transitions, boundaries, and applicable failure modes have been analyzed.
- [ ] Cross-component and sibling-API impact has been enumerated.
- [ ] Adversarial counterexamples and an independent oracle strategy (or justified alternative) are specified.
- [ ] The pre-implementation correctness gate and ambiguity-handling rules are explicit.
- [ ] A Preauthorized Architectural Decisions and Exception-Handling Matrix includes concrete triggers, categories, actions, prohibitions, evidence, dependent gates, and escalation owners.
- [ ] AUTO-RESOLVE, DEFER AND CONTINUE, and HARD STOP preserve human approval for unresolved architectural changes.
- [ ] Independent investigation can continue safely without prematurely closing dependent gates.
- [ ] Implementation and correctness acceptance gates are separate.
- [ ] Residual correctness risks and their dispositions are documented.
- [ ] Ownership boundaries are explicit.
- [ ] Transaction boundaries are explicit where relevant.
- [ ] Production vs test/fake boundaries are explicit.
- [ ] Each deterministic/fake substitution is named precisely; ambiguous "fake" terminology is avoided.
- [ ] The authoritative test harness/execution topology is named where relevant.
- [ ] Exact commands/options are specified when invocation semantics affect acceptance.
- [ ] External API assumptions were verified where relevant.
- [ ] Scope and non-goals are explicit.
- [ ] Implementation is broken into ordered steps.
- [ ] Boundary cases have deterministic tests.
- [ ] At least one production-path vertical slice exists where appropriate.
- [ ] Failure/idempotency semantics are specified.
- [ ] Expected files and normally-unchanged files are listed.
- [ ] Existing components that must be reused are listed.
- [ ] STOP conditions prevent architectural improvisation.
- [ ] Reviewer checklist exists.
- [ ] Objective PR-level acceptance criteria exist.
- [ ] Baseline, regression, and feature-acceptance evidence are distinguished where relevant.
- [ ] Required stability/stress evidence is explicit where relevant.
- [ ] Required-gate failures must be classified with evidence before being called pre-existing/flaky/unrelated.
- [ ] Roadmap/DONE status is explicitly downstream of successful acceptance gates.
- [ ] Applicable local, hosted, real-boundary and milestone gates are assigned; coverage equivalence and classifier impact are explicit where relevant.
- [ ] Baseline, incremental and terminal gates are classified, with task-specific timing, readiness and evidence.
- [ ] Known unfinished required work prevents premature terminal acceptance; normal-case full verification is scheduled after completion, not after each partial fix.
- [ ] Terminal reruns are tied to concrete failures or invalidating changes; no required gate is skipped and premature CI is not mistaken for acceptance.
- [ ] Future PR responsibilities are not accidentally absorbed.

---

# Final standard

A successful detailed PR plan should let a coding agent spend most of its effort on **implementation**, not architecture discovery.

The plan is sufficiently detailed when a reviewer can ask:

> "Did the implementation satisfy this contract?"

rather than:

> "What architecture did the coding agent decide to build?"

That is the standard.
