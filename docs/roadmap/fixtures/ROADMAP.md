# Codegrinder fixture roadmap

version: 2
roadmap-revision: fixtures-r1
base-branch: main
command-timeout-seconds: 7200
merge-mode: auto
required-checks:
- quality

<!--
Normative architecture: docs/FIXTURE_ARCHITECTURE.md (../../FIXTURE_ARCHITECTURE.md).
FIXTURE-01 is the preparatory implementation and roadmap PR. The operator
merges it before starting this roadmap; Codegrinder verifies actual merge
evidence on the expected prflow/FIXTURE-01 branch before selecting FIXTURE-02.
The roadmap and architecture are operator-owned. All remaining implementation
PRs treat them as binding, not candidate-editable. Use the installed native
CLI to orchestrate, and the locked candidate development environment for tests.
No self-hosted fixture execution is required to develop this feature.
This roadmap is separate from the sandbox roadmap; complete native fixture
qualification before integrating the subsystem in sandbox S07/S08.
-->

## FIXTURE-01: Declare fixture requirements and provider contracts

### Status
DONE

### Goal
Establish the architecture, roadmap declarations, TOML schema and provider-neutral contracts. This preparatory PR is implemented directly on the expected branch prflow/FIXTURE-01; the DONE annotation is conditional on Codegrinder confirming its actual merge into main.

Implement within [Fixture architecture](../../FIXTURE_ARCHITECTURE.md). Follow AGENTS.md and the packaged authoring guide. The detailed plan must specify focused tests, exact prerequisites and deterministic repair/stop conditions. Codegrinder owns publication, independent verification, review and merge.

### Dependencies
- none

### Acceptance
- Strict optional Fixtures section, typed named TOML declarations, provider-owned static validation, immutable specs and separate non-secret handle/transient connection contracts; both documented RustFS definitions parse.
- Legacy fixture-free roadmap and configuration semantics and fingerprints remain unchanged; fixture-enabled execution is explicitly refused until integration is qualified.
- The fixture roadmap conforms to v2 grammar, the checked-in grind.toml selects it with auto merge and automatic packaged guide discovery, and tests do not depend on the new repository-local default configuration.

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
- .github/workflows/python-tests.yml
- fixtures/**
- security/**
- AGENTS.md
- docs/FIXTURE_ARCHITECTURE.md
- docs/roadmap/fixtures/ROADMAP.md
- docs/SANDBOX_ARCHITECTURE.md
- docs/roadmap/sandbox-v0.2.0/ROADMAP.md
- grind.toml

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- git diff --check

## FIXTURE-02: Implement fixture lifecycle and durable recovery

### Status
PENDING

### Goal
Implement the FixtureManager and registry, resolution, ownership, readiness orchestration and durable lifecycle intent. Keep public fixture execution disabled.

Implement within [Fixture architecture](../../FIXTURE_ARCHITECTURE.md). Follow AGENTS.md and the packaged authoring guide. The detailed plan must specify focused tests, exact prerequisites and deterministic repair/stop conditions. Codegrinder owns publication, independent verification, review and merge.

### Dependencies
- FIXTURE-01

### Acceptance
- Deterministic fake-provider tests cover allocation before side effects, bounded lifecycle, readiness, quiescence and owned cleanup on success, failure, timeout and interrupt.
- Recover partial provisioning, missing handles, surviving workloads, unknown ownership, changed definitions and incomplete cleanup using original pinned identities; never delete unrelated resources or double-run a workload.
- Fixture preparation failure is distinct from an admitted agent failure and does not consume the agent budget. No secrets in ordinary journals, prompts, logs or diagnostics.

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
- .github/workflows/python-tests.yml
- fixtures/**
- security/**

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- git diff --check

## FIXTURE-03: Implement Podman Compose and external fixture providers

### Status
PENDING

### Goal
Implement and qualify the initial concrete providers and readiness probes. Use reviewed digest-pinned Quervant-compatible Compose definitions, no arbitrary host commands or runtime socket exposure. Keep public workflow admission disabled.

Implement within [Fixture architecture](../../FIXTURE_ARCHITECTURE.md). Follow AGENTS.md and the packaged authoring guide. The detailed plan must specify focused tests, exact prerequisites and deterministic repair/stop conditions. Codegrinder owns publication, independent verification, review and merge.

### Dependencies
- FIXTURE-02

### Acceptance
- Real rootless Podman tests prove exact image/topology, collision-safe ports, isolated names/volumes, disposable credentials, authenticated S3 and bounded HTTP readiness, cleanup and failure propagation; validate the effective Compose configuration and reject unsafe inputs.
- External provider requires complete nonempty inherited configuration, readiness and explicit ownership isolation; never starts, stops or deletes borrowed services.
- Add mandatory real-runtime gate (scripts/test-fixtures.sh) to the hosted quality job and local checks, failing on missing infrastructure and mandatory skips. No production services or permission downgrade.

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
- .github/workflows/python-tests.yml
- fixtures/**
- security/**

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- bash scripts/test-fixtures.sh
- git diff --check

## FIXTURE-04: Integrate fixtures with native agent execution and VERIFY

### Status
PENDING

### Goal
Wire the manager into CODE, CODE_FIXUP and independent VERIFY, including actual consumer connectivity and environment propagation. Keep public fixture workflow execution disabled pending CLI/recovery and final qualification.

Implement within [Fixture architecture](../../FIXTURE_ARCHITECTURE.md). Follow AGENTS.md and the packaged authoring guide. The detailed plan must specify focused tests, exact prerequisites and deterministic repair/stop conditions. Codegrinder owns publication, independent verification, review and merge.

### Dependencies
- FIXTURE-03

### Acceptance
- Provision before agent admission; inject only intended fixture exports into actual supported adapter/test processes, validate collisions and prevent leaking credentials to unrelated stages or tools.
- Qualify actual Codex workspace-write and Pi boundaries with non-secret probes, including unavailable network and missing variables; fail closed without changing sandbox policy or relying on interactive approvals.
- Independent VERIFY has fresh owned fixtures or proven isolated external test state, actual ordered mandatory checks and unchanged coverage/review/CI semantics. No fixture activity for PLAN/REPLAN/REVIEW/BLOCKER or hosted waits by default.
- Exercise full lifecycle through normal, corrective, failed and interrupted execution; preserve existing fixture-free behavior and recovery.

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
- .github/workflows/python-tests.yml
- fixtures/**
- security/**

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- bash scripts/test-fixtures.sh
- git diff --check

## FIXTURE-05: Add fixture selection and standalone CLI lifecycle

### Status
PENDING

### Goal
Implement --fixtures for run and resume, persisted additive selection and operator-owned standalone commands. Extend compatible explicit planning resume amendments for additive fixture requirements. Keep public workflow execution disabled until qualification.

Implement within [Fixture architecture](../../FIXTURE_ARCHITECTURE.md). Follow AGENTS.md and the packaged authoring guide. The detailed plan must specify focused tests, exact prerequisites and deterministic repair/stop conditions. Codegrinder owns publication, independent verification, review and merge.

### Dependencies
- FIXTURE-04

### Acceptance
- Comma-separated selection deduplicates exact valid IDs, rejects empty/unknown IDs and never subtracts roadmap requirements; persisted additions survive ordinary interruption and are confined to the appropriate PR Cycle.
- Additive active blocked-planning fixture amendments preserve existing requirements/order, prior snapshots, scopes and live resume evidence; historical attempts and other recovery contracts are unchanged.
- Implement grind fixtures list/check/start/stop/status with usual config selection, explicit ownership/locking, bounded real probes, recovery and no interference with active workflow or external services; persistent instances are not implicit VERIFY inputs.
- CLI help, complete runnable recovery hints, restart and failure tests cover all modes, including resume --ci. No runtime fallback or bypass of required gates.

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
- .github/workflows/python-tests.yml
- fixtures/**
- security/**

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- bash scripts/test-fixtures.sh
- git diff --check

## FIXTURE-06: Qualify fixture execution and expose diagnostics

### Status
PENDING

### Goal
Complete diagnostics, user documentation, real-runtime and end-to-end qualification; enable public execution only when all mandatory fixture contracts are satisfied.

Implement within [Fixture architecture](../../FIXTURE_ARCHITECTURE.md). Follow AGENTS.md and the packaged authoring guide. The detailed plan must specify focused tests, exact prerequisites and deterministic repair/stop conditions. Codegrinder owns publication, independent verification, review and merge.

### Dependencies
- FIXTURE-05

### Acceptance
- grind explain -c fixtures -d and --all report redacted definitions, effective requirements, provenance, saved state, ownership and actionable recovery without side effects; status distinguishes live observations.
- End-to-end tests cover both coding adapters, fresh independent VERIFY, real owned/borrowed RustFS, multiple fixtures, cancellation, crash recovery and noninterference; test absence of secrets and scope/CI/review regressions.
- All mandatory real-runtime, hosted quality, packaging and existing coverage/security gates pass. Document native limitations and remaining sandbox integration; no claims of an unperformed live Quervant pilot. Enable public fixture execution only after qualification.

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
- .github/workflows/python-tests.yml
- fixtures/**
- security/**

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- bash scripts/test-fixtures.sh
- git diff --check
