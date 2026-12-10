# Codegrinder roadmap assessment roadmap

version: 2
roadmap-revision: assessment-r1
base-branch: main
command-timeout-seconds: 7200
merge-mode: auto
required-checks:
- quality

<!--
Normative design: docs/ASSESSMENT_ARCHITECTURE.md (../../ASSESSMENT_ARCHITECTURE.md).
The preparatory documentation PR is an external prerequisite; merge it before
starting this separate roadmap. No PR is pre-marked DONE. Use a pinned installed
native CLI for orchestration and the locked candidate development environment
for tests. Keep the active fixture and sandbox roadmaps and their state intact.
Select this roadmap explicitly with --roadmap; do not replace grind.toml's default.
If mandatory repository qualification changes before execution, reconcile the
roadmap with the operator; never skip an established gate.
-->

## ASSESS-01: Define structured complexity assessment and admission policy

### Status
PENDING

### Goal
Implement the versioned assessment schema, typed evidence/concern model, rubric and deterministic disposition evaluator described in sections 1–2. Pure data contracts and validators only; no model invocation, CLI changes or PLAN gate.

Implement within [Roadmap assessment architecture](../../ASSESSMENT_ARCHITECTURE.md). Treat this roadmap and the architecture as binding operator-owned inputs. Follow AGENTS.md and the effective authoring guide. The detailed plan must specify exact prerequisites, independently verifiable positive and targeted negative controls, and deterministic repair/stop conditions. Codegrinder owns publication, independent verification, review and merge.

### Dependencies
- none

### Acceptance
- Strict schema/semantic validation covers exact PR/input identity, eight dimensions (integer levels 0–3, evidence and rationale), typed evidence, concern graph, complete acceptance/check coverage, independent-deliverability classification, qualification and unresolved prerequisites. Reject malformed/unknown fields, missing/duplicate/foreign references, cyclic graph and inconsistent disposition evidence.
- Deterministic policy produces BLOCK, DECOMPOSE, CHALLENGE or RETAIN with stable reason codes and documented precedence. Tests discriminate essential cohesive complexity from avoidable independent scope and never accept absent evidence or aggregate size estimates as proof.
- Structured examples and conformance tests include low-risk, cohesive high-complexity, multi-concern, conditional future prerequisites, unknown and invalid assessments. Preserve current PLAN/REPLAN schemas, runtime behavior and configuration fingerprints.

### Allowed Paths
- src/**
- tests/**
- scripts/**
- pyproject.toml
- uv.lock
- README.md
- docs/ARCHITECTURE.md
- docs/CONFIGURATION.md
- docs/DIAGNOSTICS.md
- docs/GETTING_STARTED.md
- docs/INSTALLATION.md
- docs/SECURITY_AND_SBOM.md
- docs/TERMINOLOGY.md
- docs/TROUBLESHOOTING.md
- docs/ROADMAP.md
- grind.toml.example
- examples/**

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- git diff --check

## ASSESS-02: Implement isolated assessment task execution and durable evidence

### Status
PENDING

### Goal
Build assessment-only input resolution, bounded frozen Git source view, read-only structured adapter invocation, task admission and private immutable attempt evidence (section 3). One task at a time; no roadmap-wide multi-pass orchestration, public command, proposed roadmap or Workflow modification.

Implement within [Roadmap assessment architecture](../../ASSESSMENT_ARCHITECTURE.md). Treat this roadmap and the architecture as binding operator-owned inputs. Follow AGENTS.md and the effective authoring guide. The detailed plan must specify exact prerequisites, independently verifiable positive and targeted negative controls, and deterministic repair/stop conditions. Codegrinder owns publication, independent verification, review and merge.

### Dependencies
- ASSESS-01

### Acceptance
- Pin exact base/source-ref identity, raw/semantic roadmap and guide/prompt inputs; deterministic tests prove the source view uses tracked commit bytes rather than dirty/candidate files, rejects unsafe paths or unsupported source evidence, and cannot mutate the target checkout, Git metadata or existing workflow state.
- Assessment task runner reuses supported read-only adapter and credential-safe preflight, validates bounded structured responses, journals selected identity, process, attempt admission, outcomes and evidence. Independent limits, failures, cancellation and interruption preserve partial evidence and reject stale/ambiguous output; no duplicate surviving worker or Workflow attempt consumption.
- Disposable real-Git and fake-agent tests qualify normal tasks, invalid input, tampering, timeout, process interruption, missing refs, mutable source and existing active/stopped workflow state. Private artifacts and logs are bounded/redacted; no live model credentials, fixture provisioning or public entry point.

### Allowed Paths
- src/**
- tests/**
- scripts/**
- pyproject.toml
- uv.lock
- README.md
- docs/ARCHITECTURE.md
- docs/CONFIGURATION.md
- docs/DIAGNOSTICS.md
- docs/GETTING_STARTED.md
- docs/INSTALLATION.md
- docs/SECURITY_AND_SBOM.md
- docs/TERMINOLOGY.md
- docs/TROUBLESHOOTING.md
- docs/ROADMAP.md
- grind.toml.example
- examples/**

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- git diff --check

## ASSESS-02-B: Assess the roadmap and reconcile cross-PR complexity

### Status
PENDING

### Goal
Implement the ordered whole-roadmap inventory, per-PR assessments and final cross-PR reconciliation (section 4) using the isolated task runner. Produce validated internal structured assessment results; defer candidate generation and public CLI.

Implement within [Roadmap assessment architecture](../../ASSESSMENT_ARCHITECTURE.md). Treat this roadmap and the architecture as binding operator-owned inputs. Follow AGENTS.md and the effective authoring guide. The detailed plan must specify exact prerequisites, independently verifiable positive and targeted negative controls, and deterministic repair/stop conditions. Codegrinder owns publication, independent verification, review and merge.

### Dependencies
- ASSESS-02

### Acceptance
- Full assessment evaluates every unfinished eligible PR; exact PR selection evaluates only that PR with prerequisite/dependent context. Complete inventory and reconciliation identify missing/misordered prerequisites, overlapping responsibilities, independent deliverability and unsafe intermediate states. Preserve statuses/protected IDs and distinguish observed facts from projections.
- Typed cross-pass references and compact bounded context preserve per-PR findings and full selected-set coverage. Distinguish verified repository facts, declared status, projected contracts and unresolved assumptions; never invent future APIs or claim prior PRs merged.
- Deterministic multi-PR tests cover mixed risks, projected prerequisites, missing qualification, disagreement, partial/failing tasks, exact selection and context limits. Require valid results from all selected passes for COMPLETE; no false complete result or workflow mutation.

### Allowed Paths
- src/**
- tests/**
- scripts/**
- pyproject.toml
- uv.lock
- README.md
- docs/ARCHITECTURE.md
- docs/CONFIGURATION.md
- docs/DIAGNOSTICS.md
- docs/GETTING_STARTED.md
- docs/INSTALLATION.md
- docs/SECURITY_AND_SBOM.md
- docs/TERMINOLOGY.md
- docs/TROUBLESHOOTING.md
- docs/ROADMAP.md
- grind.toml.example
- examples/**

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- git diff --check

## ASSESS-03: Generate and validate proposed roadmap decomposition

### Status
PENDING

### Goal
Implement advisory candidate v2 roadmap generation and structural acceptance-transfer validation (section 5). Preserve existing live amendment authorization; no automatic roadmap write, source-control publication or public CLI.

Implement within [Roadmap assessment architecture](../../ASSESSMENT_ARCHITECTURE.md). Treat this roadmap and the architecture as binding operator-owned inputs. Follow AGENTS.md and the effective authoring guide. The detailed plan must specify exact prerequisites, independently verifiable positive and targeted negative controls, and deterministic repair/stop conditions. Codegrinder owns publication, independent verification, review and merge.

### Dependencies
- ASSESS-02-B

### Acceptance
- A complete full assessment can emit a proposed roadmap and acceptance-transfer report, with exact original/proposed raw and semantic digests, preserved original IDs/order, contiguous dependency-ordered split groups, protected definitions and transferred acceptance/check obligations. Parse and validate candidate using existing production parser; no incomplete or single-PR assessment claims full-roadmap qualification.
- Strict prospective validation rejects missing/duplicate/out-of-range transfers, dropped established checks, invalid deferrals, lost fixtures, scope expansion, changed protected PRs, shared contract drift or dependency/order violations. Reuse pure structural validation where suitable without widening live resume/decomposition admission.
- Test representative original-to-split roadmaps, safe no-change, unsupported amendments, incomplete analysis and malformed candidate/output. Explicitly distinguish structural validity from semantic operator approval; do not emit an executable candidate for unresolved out-of-policy changes. Preserve authoritative files and state.

### Allowed Paths
- src/**
- tests/**
- scripts/**
- pyproject.toml
- uv.lock
- README.md
- docs/ARCHITECTURE.md
- docs/CONFIGURATION.md
- docs/DIAGNOSTICS.md
- docs/GETTING_STARTED.md
- docs/INSTALLATION.md
- docs/SECURITY_AND_SBOM.md
- docs/TERMINOLOGY.md
- docs/TROUBLESHOOTING.md
- docs/ROADMAP.md
- grind.toml.example
- examples/**

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- git diff --check

## ASSESS-04: Expose grind assess and private reports

### Status
PENDING

### Goal
Wire the qualified internal assessment pipeline into the public CLI, assessment-specific configuration, artifact publication and operator documentation (section 6). No automatic assessment prerequisite for grind run and no initial PLAN schema changes.

Implement within [Roadmap assessment architecture](../../ASSESSMENT_ARCHITECTURE.md). Treat this roadmap and the architecture as binding operator-owned inputs. Follow AGENTS.md and the effective authoring guide. The detailed plan must specify exact prerequisites, independently verifiable positive and targeted negative controls, and deterministic repair/stop conditions. Codegrinder owns publication, independent verification, review and merge.

### Dependencies
- ASSESS-03

### Acceptance
- Implement grind assess with usual --conf, --roadmap and --guide precedence, exact --pr selection, help and precise exit/log semantics. Strict optional [steps.assess] inherits effective PLAN identity/routing/limit or explicit supported settings, independent of Workflow attempt counters and existing historical/config fingerprints; appropriate assessment-only authentication preflight.
- Publish bounded private report directories under roadmap-assessments/<assessment-id>, including summary.md, assessment.json, per-PR evidence and validated proposal/transfer pair where applicable. Preserve interrupted and failed results; no active workflow mutation or report completion on partial output. Explain remains offline and distinguishes matching/stale assessment evidence.
- End-to-end CLI tests use isolated source/state and fake structured adapters for complete/blocked recommendations, partial/error/interrupt, configuration/selection and artifact paths. Update README, GETTING_STARTED, CONFIGURATION, DIAGNOSTICS and TROUBLESHOOTING with actual supported usage, limitations and operator approval procedure. Preserve all existing run/resume behavior.

### Allowed Paths
- src/**
- tests/**
- scripts/**
- pyproject.toml
- uv.lock
- README.md
- docs/ARCHITECTURE.md
- docs/CONFIGURATION.md
- docs/DIAGNOSTICS.md
- docs/GETTING_STARTED.md
- docs/INSTALLATION.md
- docs/SECURITY_AND_SBOM.md
- docs/TERMINOLOGY.md
- docs/TROUBLESHOOTING.md
- docs/ROADMAP.md
- grind.toml.example
- examples/**

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- git diff --check

## ASSESS-05: Integrate structured complexity assessment into initial PLAN

### Status
PENDING

### Goal
Introduce a versioned structured assessment for each newly executed initial PLAN, validate it before CODE, and record the deterministic gate disposition (section 7). Keep existing REPLAN convergence policy and historical admitted plans intact. Independent challenge execution is a separate increment.

Implement within [Roadmap assessment architecture](../../ASSESSMENT_ARCHITECTURE.md). Treat this roadmap and the architecture as binding operator-owned inputs. Follow AGENTS.md and the effective authoring guide. The detailed plan must specify exact prerequisites, independently verifiable positive and targeted negative controls, and deterministic repair/stop conditions. Codegrinder owns publication, independent verification, review and merge.

### Dependencies
- ASSESS-04

### Acceptance
- New initial PLAN response contract and core prompts require the shared rubric, evidence and exact current baseline/PR binding. Validated assessment and derived admission reason are durably pinned with the original response; reject unsupported READY, unresolved mandatory contract/qualification, DECOMPOSE and required CHALLENGE without treating them as adapter failures.
- Functional block routes through existing PlanningBlocked/BLOCKER/operator resume behavior with actionable evidence; malformed structured responses use bounded protocol handling. A challenge-required case is not permitted to proceed before ASSESS-05-B or explicit compatible resolution. Valid RETAIN still needs the existing detailed-plan gate.
- Tests cover structured READY/BLOCKED, inconsistent policy result, old frozen guide override, protocol retry, interruption and already admitted legacy checkpoints. No previous plan/attempt/artifact/config/budget rewrite; REPLAN/review/CI/merge semantics unchanged. Update prompt examples, guide and diagnostics/documentation with compatibility guidance.

### Allowed Paths
- src/**
- tests/**
- scripts/**
- pyproject.toml
- uv.lock
- README.md
- docs/ARCHITECTURE.md
- docs/CONFIGURATION.md
- docs/DIAGNOSTICS.md
- docs/GETTING_STARTED.md
- docs/INSTALLATION.md
- docs/SECURITY_AND_SBOM.md
- docs/TERMINOLOGY.md
- docs/TROUBLESHOOTING.md
- docs/ROADMAP.md
- grind.toml.example
- examples/**

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- git diff --check

## ASSESS-05-B: Qualify independent pre-code complexity challenge and recovery

### Status
PENDING

### Goal
Implement the separate read-only independent initial-plan assessor and risk-based/always challenge policy described in section 7. Close the durable pre-code admission and restart contract. No mandatory standalone assessment and no empirical calibration.

Implement within [Roadmap assessment architecture](../../ASSESSMENT_ARCHITECTURE.md). Treat this roadmap and the architecture as binding operator-owned inputs. Follow AGENTS.md and the effective authoring guide. The detailed plan must specify exact prerequisites, independently verifiable positive and targeted negative controls, and deterministic repair/stop conditions. Codegrinder owns publication, independent verification, review and merge.

### Dependencies
- ASSESS-05

### Acceptance
- Separate bounded assessor invocation challenges the exact pinned PLAN and assessment against actual source and roadmap; configurable risk-based (default) or always challenge, with no fallback or acceptance of required challenge when disabled/unavailable. Accept only valid policy-compatible evidence, not an unsupported agent verdict; unresolved decisions or decomposition remain operator-owned.
- Durable pre-code checkpoint binds original PLAN, candidate plan, worktree/input pins, assessor identity, separate consumed attempts and verdict. Safe recovery before/after launch/result/admission prevents duplicate workers, stale acceptance, unbounded planning loops or budget reset. No bypass through ordinary run, explicit selection, force, resume or legacy recovery.
- Deterministic integration tests prove low-risk passage, mandatory challenge approval and rejection, contradictory/invalid output, changed worktree/plan/config, process interruption and restart. Preserve existing PLAN/BLOCKER, CODE, VERIFY, REVIEW, CI and merge contracts, offline explain and workflow-free standalone assessment. Document configuration, operator decisions, recovery and remaining native/live-model limitations.

### Allowed Paths
- src/**
- tests/**
- scripts/**
- pyproject.toml
- uv.lock
- README.md
- docs/ARCHITECTURE.md
- docs/CONFIGURATION.md
- docs/DIAGNOSTICS.md
- docs/GETTING_STARTED.md
- docs/INSTALLATION.md
- docs/SECURITY_AND_SBOM.md
- docs/TERMINOLOGY.md
- docs/TROUBLESHOOTING.md
- docs/ROADMAP.md
- grind.toml.example
- examples/**

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- git diff --check
