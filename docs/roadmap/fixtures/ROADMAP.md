# Codegrinder fixture roadmap

version: 2
roadmap-revision: fixtures-r4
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
The approved local host must run declared host-only checks at VERIFY; agents must
implement their gates but not run them inside their own sandbox. From FIXTURE-04-B,
retain the runtime, installed native CLI and cumulative end-to-end gates. The
latter is introduced by FIXTURE-04-B. Keep hosted CI credential-free. The active
FIXTURE-04 contract is unchanged; apply the future-check amendment only between
PR cycles after FIXTURE-04 is merged and before FIXTURE-04-B starts.
This roadmap is separate from the sandbox roadmap; complete native fixture
qualification and public admission (FIXTURE-06-C) before integrating the subsystem in sandbox S07/S08.
The approved fixtures-r1 decomposition and its acceptance transfer are recorded
in DECOMPOSITION.md, decomposition.json and ROADMAP.fixtures-r1.md. The operator
must admit the new definition using the original workflow checkpoint.
The subsequent fixtures-r3 decomposition is recorded in DECOMPOSITION-06-B.md
and decomposition-06-b.json. Earlier PR definitions are preserved verbatim
except status annotations. References in those historical definitions to the
FIXTURE-06-B public admission milestone now refer to its successor FIXTURE-06-C;
do not interpret them as authority to enable admission in FIXTURE-06-B.
The fixtures-r4 follow-up adds FIXTURE-07 and FIXTURE-08 after the qualified
FIXTURE-06-C merge. Finish the pinned fixtures-r3 workflow first. See section
10 of docs/FIXTURE_ARCHITECTURE.md for the transition and ownership rules.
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
DONE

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

## FIXTURE-03: Establish trusted provider inputs and isolation contracts

### Status
DONE

### Goal
Resolve the blocked provider contracts before implementing any concrete provider. Extend the provider-neutral context, journal and admission interfaces for immutable reviewed Compose inputs and explicit borrowed-service isolation as specified in architecture sections 3, 4 and 7. No Compose compiler, network probes, Podman invocation or workload integration in this PR.

Implement within [Fixture architecture](../../FIXTURE_ARCHITECTURE.md). Follow AGENTS.md and the effective authoring guide. The detailed plan must specify exact prerequisites, independently verifiable positive and targeted negative controls, and deterministic repair/stop conditions. Codegrinder owns publication, independent verification, review and merge. Keep public fixture execution disabled unless this PR explicitly qualifies and enables it.

### Dependencies
- FIXTURE-02

### Acceptance
- Prove reviewed-source identity and exact Compose bytes from a regular Git blob at an explicitly trusted commit; pin the path, source commit, blob and content digest in a private immutable snapshot before provisioning. Reject mutable candidate inputs, symlink/gitlink components, oversized/missing blobs and mismatched provenance.
- Define the versioned normalized-topology and per-instance binding attestation contract, including the pre-effect validation boundary and secret-free recovery identity. Fake-provider tests prove missing, changed and inconsistent pins cannot authorize host effects; actual Compose parsing and runtime comparison are deferred to FIXTURE-03-C/D.
- Implement the typed external isolation declarations and context/namespace contract: legacy external declarations still parse, but missing isolation cannot admit an external operation; namespace mode requires a unique per-attempt bucket export and probe-only mode cannot feed a workload. Do not claim actual service readiness or namespace freshness yet.
- Preserve FIXTURE-02 journal identities and evidence: explicit schema/version dispatch, v1 compatibility without invented content digests, new version for concrete-provider evidence, and deterministic legacy reconciliation/refusal. Verify all old lifecycle, bounded admission, ownership, cleanup and redaction tests; no public execution or real-provider registration.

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

## FIXTURE-03-B: Implement authenticated readiness and borrowed external provider

### Status
DONE

### Goal
Implement bounded HTTP and authenticated S3 probes and the external provider against the admitted isolation contract (architecture sections 3–5). Do not provision a container or administer borrowed services. Use deterministic protocol-level test servers in this increment; the real RustFS gate begins in FIXTURE-03-D.

Implement within [Fixture architecture](../../FIXTURE_ARCHITECTURE.md). Follow AGENTS.md and the effective authoring guide. The detailed plan must specify exact prerequisites, independently verifiable positive and targeted negative controls, and deterministic repair/stop conditions. Codegrinder owns publication, independent verification, review and merge. Keep public fixture execution disabled unless this PR explicitly qualifies and enables it.

### Dependencies
- FIXTURE-03

### Acceptance
- Implement bounded HTTP health and S3 SigV4 authenticated ListBuckets readiness using exact endpoint/region/credential inputs. Positive/negative protocol tests distinguish healthy HTTP from authenticated readiness, reject invalid endpoints, redirects, wrong credentials, malformed responses and expired deadlines without leaking secrets.
- Resolve complete nonempty declared ambient inputs exactly once per operation; implement borrowed handles, reference exports, unique namespace admission, signed bucket freshness checks, refusal of existing/ambiguous namespaces and probe-only workload exclusion. No fallback or service administration.
- Provider conformance tests cover EXTERNAL ownership, failures and interrupted preparation/reconciliation, no credential leakage and zero create/start/stop/delete actions on borrowed services. Recovery does not recreate transient connections or re-admit interrupted workloads; harness owns test namespace resource cleanup.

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

## FIXTURE-03-C: Compile and validate the trusted Compose subset

### Status
DONE

### Goal
Implement the versioned restricted Compose compiler and normalized topology validation in architecture section 3 using the pinned source contract. This PR is read-only with respect to the runtime: no image pull, container creation or concrete owned-provider registration.

Implement within [Fixture architecture](../../FIXTURE_ARCHITECTURE.md). Follow AGENTS.md and the effective authoring guide. The detailed plan must specify exact prerequisites, independently verifiable positive and targeted negative controls, and deterministic repair/stop conditions. Codegrinder owns publication, independent verification, review and merge. Keep public fixture execution disabled unless this PR explicitly qualifies and enables it.

### Dependencies
- FIXTURE-03-B

### Acceptance
- Accept the reviewed Quervant-compatible single-service RustFS topology with digest-pinned image, declared loopback ports, named volume, approved environment and healthcheck; pin the normalized non-secret effective topology and allocated bindings. Reject unapproved substitutions and fallbacks, unsafe or unsupported YAML/Compose features, images, ports, mounts, privileges and host effects before invoking Podman.
- Deterministic golden and adversarial tests prove equivalent supported syntax normalizes identically, topology/definition changes invalidate pins, exact allocation and secret slots resolve without ambient interpolation, and every rejected input results in no runtime invocation.
- Add only narrowly scoped parser dependencies if required, lock them and preserve dependency/security/packaging gates. Do not replace the trusted input contract with unrestricted Compose execution.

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

## FIXTURE-03-D: Implement rootless Podman provisioning and mandatory runtime gate

### Status
DONE

### Goal
Implement the owned podman-compose provider for successful provisioning, bounded readiness and ownership-proven teardown of the restricted compiled topology. Introduce the mandatory real-runtime script and hosted quality step in this PR. Defer full crash-window qualification to FIXTURE-03-E, not ownership safety.

Implement within [Fixture architecture](../../FIXTURE_ARCHITECTURE.md). Follow AGENTS.md and the effective authoring guide. The detailed plan must specify exact prerequisites, independently verifiable positive and targeted negative controls, and deterministic repair/stop conditions. Codegrinder owns publication, independent verification, review and merge. Keep public fixture execution disabled unless this PR explicitly qualifies and enables it.

### Dependencies
- FIXTURE-03-C

### Acceptance
- Provision rootless Podman using structured argv and the pinned topology; allocate collision-safe loopback ports, unique container/network/volume names and disposable credentials before effects. Verify actual image, mappings, mounts, topology, resource identity and ownership before admitting readiness. Fail safely on collisions, unsupported runtime, wrong image, topology drift and unsafe input.
- Use explicit ownership-inspected resource removal in dependency order, never Compose down -v, global enumeration as deletion authority, prune, system reset or forced removal of unrelated resources. Preserve cleanup failure evidence and refuse unknown ownership or surviving workloads.
- Introduce scripts/test-fixtures.sh and make it a mandatory hosted quality step and local check. The script must fail for missing rootless runtime, unavailable pinned image or skipped/zero mandatory cases, and propagate failures; no real model credentials, privileged mode or production endpoints.
- Real rootless Podman tests prove exact pinned RustFS image/topology, isolated names/volumes, collision-safe port behavior, disposable credentials, authenticated S3 and bounded HTTP readiness (including health succeeds but wrong S3 credentials fail), normal cleanup and provision/readiness failure propagation. Include real external borrowing and fresh/occupied S3 bucket negative controls without service administration.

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

## FIXTURE-03-E: Qualify owned-provider crash recovery and foreign-resource safety

### Status
DONE

### Goal
Close the concrete provider lifecycle recovery contract against the mandatory real-runtime gate. Keep the provider unavailable to public workloads.

Implement within [Fixture architecture](../../FIXTURE_ARCHITECTURE.md). Follow AGENTS.md and the effective authoring guide. The detailed plan must specify exact prerequisites, independently verifiable positive and targeted negative controls, and deterministic repair/stop conditions. Codegrinder owns publication, independent verification, review and merge. Keep public fixture execution disabled unless this PR explicitly qualifies and enables it.

### Dependencies
- FIXTURE-03-D

### Acceptance
- Real Podman crash-window tests interrupt provisioning before/after individual resource creation and handle persistence, readiness, workload quiescence and cleanup. Reconcile original pinned source/topology and allocation identities without depending on current Compose bytes or a saved handle; bound retry and preserve uncertainty.
- Prove collision/foreign resource isolation, wrong labels/IDs, ambiguous inspect output, changed source, partial cleanup, missing runtime and surviving workload refusal. Repeated teardown is safe, never removes unrelated resources, and cleanup failure cannot become success.
- Real provider qualification retains all readiness and external borrowing controls from FIXTURE-03-D; exercise interrupted external preparation and namespace nonreuse without destructive provider actions. The real-runtime script and hosted quality gate fail on missing prerequisites or mandatory skips; document verified runtime/version limits and residual failures.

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

## FIXTURE-04: Integrate fresh fixtures with native coding adapters

### Status
DONE

### Goal
Wire FixtureManager into native CODE and CODE_FIXUP preparation/admission and the actual Pi and Codex process boundaries. No fixture access for PLAN/REPLAN/REVIEW/BLOCKER or hosted waits. Public fixture-enabled run/resume remain disabled.

Implement within [Fixture architecture](../../FIXTURE_ARCHITECTURE.md). Follow AGENTS.md and the effective authoring guide. The detailed plan must specify exact prerequisites, independently verifiable positive and targeted negative controls, and deterministic repair/stop conditions. Codegrinder owns publication, independent verification, review and merge. Keep public fixture execution disabled unless this PR explicitly qualifies and enables it.

### Dependencies
- FIXTURE-03-E

### Acceptance
- Resolve approved requirements and trusted base inputs before admission; provision fresh instances for each coding attempt and deliver only validated fixture exports to the actual adapter subprocess environment. Reject collisions, reserved variables, incomplete inputs and unavailable connectivity before consuming an agent attempt; no fixture activity or secret export to unrelated stages/tools.
- Qualify the actual supported Codex workspace-write and Pi launch boundaries with non-secret connectivity/environment probes, positive and missing-variable/network-denial controls. Prove host readiness is not sufficient, preserve existing sandbox/approval policy, and do not treat mocks or an unperformed operator pilot as actual boundary qualification.
- Maintain bounded normal completion and error teardown after workload quiescence, fixture-free adapter behavior, scope enforcement and existing mandatory checks. Add tests for admission and cleanup ordering; full cross-stage interruption recovery follows FIXTURE-04-C.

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

## FIXTURE-04-B: Integrate independently provisioned fixtures with VERIFY

### Status
DONE

### Goal
Integrate fresh independent VERIFY preparation and actual ordered test commands, using the existing fixture lifecycle and pinned plan. Do not use the coding attempt's service state or credentials.

Implement within [Fixture architecture](../../FIXTURE_ARCHITECTURE.md). Follow AGENTS.md and the effective authoring guide. The detailed plan must specify exact prerequisites, independently verifiable positive and targeted negative controls, and deterministic repair/stop conditions. Codegrinder owns publication, independent verification, review and merge. Keep public fixture execution disabled unless this PR explicitly qualifies and enables it.

### Dependencies
- FIXTURE-04

### Acceptance
- Each VERIFY invocation provisions fresh owned fixtures or proves a fresh isolated borrowed namespace using the explicit external policy; never reuse a coding service or an unproven external export. Validate environment collisions and qualification before executing checks.
- Run the actual mandatory ordered check commands with scoped fixture exports; preserve coverage thresholds, failure classifications, independent review/hosted CI and existing check ordering. Prove no cross-stage secret leakage and no fixtures in stages that do not require them.
- Qualify success, failed and unavailable verification prerequisites, occupied namespace, wrong credentials and cleanup propagation with real service and process evidence; preserve existing fixture-free semantics.

- Introduce `scripts/qualify-fixtures-e2e.sh` as a mandatory local host gate using the locked candidate and actual ordered VERIFY subprocess commands. Cover independently provisioned real services, successful checks, missing prerequisites, occupied namespaces, wrong credentials and cleanup failure. Require explicit mandatory case IDs, bounded execution, fail-closed collection (no skips/xfails or empty success), private redacted evidence and nonzero failure propagation. Keep the existing runtime and installed Codex/Pi gates mandatory; do not claim they alone qualify VERIFY integration.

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
- host-only: bash scripts/test-fixtures.sh
- host-only: bash scripts/qualify-native-coding-fixtures.sh
- host-only: bash scripts/qualify-fixtures-e2e.sh
- git diff --check

## FIXTURE-04-C: Reconcile native workflow fixture lifecycle on interruption

### Status
DONE

### Goal
Close the workflow integration recovery contract for CODE, CODE_FIXUP and VERIFY, including corrective cycles and process interruption. Do not introduce public fixture admission.

Implement within [Fixture architecture](../../FIXTURE_ARCHITECTURE.md). Follow AGENTS.md and the effective authoring guide. The detailed plan must specify exact prerequisites, independently verifiable positive and targeted negative controls, and deterministic repair/stop conditions. Codegrinder owns publication, independent verification, review and merge. Keep public fixture execution disabled unless this PR explicitly qualifies and enables it.

### Dependencies
- FIXTURE-04-B

### Acceptance
- Use durable fixture operations bound to the existing execution journal and process identity; preserve pre-admission intent, attempt budgets, exact source pins and correction/review history across prepare/launch/result/cleanup crash windows.
- Test interruption and cancellation before and after workload admission, live or unknown process identity, partial provisioning, failed verification, missing handles, cleanup failure and changed configuration. Reconcile or refuse before new effects; no double admission, double workload or foreign deletion.
- Exercise normal and corrective coding/VERIFY cycles, multiple fixtures, host-to-workload readiness and absence of secret propagation to unrelated stages; retain all fixture-free, review, CI, coverage and recovery gates.

- Extend `scripts/qualify-fixtures-e2e.sh` with real normal and corrective workflows, multiple fixtures, cancellation and interruption/recovery at the specified durable boundaries; retain every prior mandatory case. No agent sandbox or mocked result substitutes for required real-process evidence.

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
- host-only: bash scripts/test-fixtures.sh
- host-only: bash scripts/qualify-native-coding-fixtures.sh
- host-only: bash scripts/qualify-fixtures-e2e.sh
- git diff --check

## FIXTURE-05: Persist additive workflow fixture selection

### Status
DONE

### Goal
Implement workflow --fixtures syntax and per-PR-cycle selection persistence, including compatible explicit stopped-planning amendments. Selection and recovery must remain fail-closed until final runtime qualification.

Implement within [Fixture architecture](../../FIXTURE_ARCHITECTURE.md). Follow AGENTS.md and the effective authoring guide. The detailed plan must specify exact prerequisites, independently verifiable positive and targeted negative controls, and deterministic repair/stop conditions. Codegrinder owns publication, independent verification, review and merge. Keep public fixture execution disabled unless this PR explicitly qualifies and enables it.

### Dependencies
- FIXTURE-04-C

### Acceptance
- Implement --fixtures for run and resume (including eligible --ci), exact comma-list validation, stable deduplication and additive union with roadmap requirements and prior admitted selections. Persist before effects; never subtract, leak selections across unrelated PR Cycles or bypass existing resume eligibility.
- Extend the ordinary additive stopped PLAN/REPLAN amendment path for added fixture requirements while preserving existing ordered IDs, earlier/started contracts, scope and snapshots. Preserve decomposition restrictions and prior admissions, plan/feedback and budgets. No unapproved transfer or definition-pin rewrite.
- Test CLI parsing/help, effective selection, restart/crash and failure paths, retained overrides in runnable recovery hints and fixture-free state compatibility. Public fixture-enabled execution remains disabled.

- Retain all three host gates and their previously established required cases; add deterministic selection and persistence regression tests to the ordinary suite.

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
- host-only: bash scripts/test-fixtures.sh
- host-only: bash scripts/qualify-native-coding-fixtures.sh
- host-only: bash scripts/qualify-fixtures-e2e.sh
- git diff --check

## FIXTURE-05-B: Implement standalone fixture lifecycle commands

### Status
DONE

### Goal
Implement standalone list/check/start/stop/status commands and their operator-owned lifecycle and recovery contract. Keep state distinct from workflow-owned instances; do not implicitly feed standalone state into VERIFY.

Implement within [Fixture architecture](../../FIXTURE_ARCHITECTURE.md). Follow AGENTS.md and the effective authoring guide. The detailed plan must specify exact prerequisites, independently verifiable positive and targeted negative controls, and deterministic repair/stop conditions. Codegrinder owns publication, independent verification, review and merge. Keep public fixture execution disabled unless this PR explicitly qualifies and enables it.

### Dependencies
- FIXTURE-05

### Acceptance
- Implement grind fixtures list/check/start/stop/status with usual config selection, exact IDs and no side effects for list/status. Check uses bounded real probes and safe owned cleanup; start/stop apply only to explicitly operator-owned instances, never borrowed or workflow-owned services.
- Persist and reconcile standalone identities/locks, prove ownership before mutation and enforce cross-workflow noninterference, partial/multi-fixture failure cleanup and no implicit VERIFY reuse. Probe-only external definitions may be checked, never started/stopped.
- Qualify CLI help, real-runtime lifecycle and recovery, actionable runnable hints, redacted status and failure propagation. Keep mutating/runtime fixture commands behind the qualification admission gate until FIXTURE-06-B; list may expose static declarations.

- Extend `scripts/qualify-fixtures-e2e.sh` with real standalone check/start/stop/status and workflow noninterference, including partial failure and recovery. Exercise the guarded internal lifecycle while public runtime admission remains disabled; retain prior cases.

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
- host-only: bash scripts/test-fixtures.sh
- host-only: bash scripts/qualify-native-coding-fixtures.sh
- host-only: bash scripts/qualify-fixtures-e2e.sh
- git diff --check

## FIXTURE-06: Expose redacted fixture diagnostics and complete operator documentation

### Status
DONE

### Goal
Implement the read-only fixture explain/status diagnostics and operator documentation against existing durable evidence. This PR must not enable runtime admission.

Implement within [Fixture architecture](../../FIXTURE_ARCHITECTURE.md). Follow AGENTS.md and the effective authoring guide. The detailed plan must specify exact prerequisites, independently verifiable positive and targeted negative controls, and deterministic repair/stop conditions. Codegrinder owns publication, independent verification, review and merge. Keep public fixture execution disabled unless this PR explicitly qualifies and enables it.

### Dependencies
- FIXTURE-05-B

### Acceptance
- Implement grind explain -c fixtures -d and --all: redacted definitions, effective requirements, source/topology provenance, saved ownership, operation/readiness/workload/cleanup states and actionable recovery. Distinguish recorded facts from live observations; no probes or mutations in explain.
- Test missing/malformed/mixed-version journals, failed readiness/cleanup, incomplete inputs and secret sentinels; list/explain do not execute agents or providers and status reports bounded live evidence only when explicitly invoked.
- Document trusted Compose subset, external isolation limits, mandatory runtime prerequisites, config/CLI/recovery, no implicit VERIFY reuse, native workload and remaining sandbox limitations. Do not claim unperformed Quervant pilot or enable public fixture execution.

- Retain the runtime, installed-CLI and accumulated end-to-end host gates without weakening qualification; document host prerequisites and exact commands, and keep hosted quality free of model credentials.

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
- host-only: bash scripts/test-fixtures.sh
- host-only: bash scripts/qualify-native-coding-fixtures.sh
- host-only: bash scripts/qualify-fixtures-e2e.sh
- git diff --check

## FIXTURE-06-B: Complete native fixture end-to-end qualification

### Status
PENDING

### Goal
Complete the actual end-to-end native fixture qualification with installed Codex and Pi agents, real owned and borrowed RustFS, independent VERIFY and accumulated recovery, standalone and negative cases. Keep all public workflow fixture admission and standalone runtime commands disabled; exercise the guarded implementation through bounded non-public test seams that do not alter production admission.

Implement within [Fixture architecture](../../FIXTURE_ARCHITECTURE.md). Follow AGENTS.md and the effective authoring guide. The detailed plan must specify exact prerequisites, independently verifiable positive and targeted negative controls, and deterministic repair/stop conditions. Codegrinder owns publication, independent verification, review and merge. No new provider or sandbox expansion.

### Dependencies
- FIXTURE-06

### Acceptance
- Exercise complete fixture-enabled workflows separately with each actual installed, authenticated, supported Codex and Pi coding adapter through its real process boundary. Exercise fresh independent ordered VERIFY, real owned and borrowed RustFS with explicit fresh namespaces, multiple fixtures, selection/standalone noninterference, cancellation and crash recovery, negative controls and absence of secrets. Preserve scope, CI/review, attempt-budget and fixture-free behavior. Controlled executables, mocks, separately successful connectivity probes or standalone boundary probes cannot substitute for either mandatory installed-agent workflow.
- All mandatory real-runtime, hosted quality, local verification, packaging, coverage and security gates pass without missing infrastructure or skip-success on the closed-admission candidate. Confirm actual native limitations, do not claim an unperformed live Quervant pilot, and retain explicit sandbox S07/S08 integration requirements.
- Complete `scripts/qualify-fixtures-e2e.sh` with the cumulative cases, including both actual installed-agent end-to-end workflows and the independently provisioned real-service and standalone controls above. Preserve all previously established mandatory case IDs and discriminating positive and negative oracles. Require collection and pass of every mandatory case, exact exit propagation and private sanitized per-case evidence including the orchestrator's version-1 result.json protocol. Migrate repaired in-scope qualification scripts to that protocol while retaining standalone operation. Host-only gates run only in independent orchestrator VERIFY; hosted CI retains the credential-free runtime gate.
- Prove the public run/resume fixture admission and standalone runtime command gates still refuse execution; keep existing provider, stage, provenance, isolation, ownership and recovery guards intact. Non-public qualification seams must be bounded to tests and convey no runtime public override, configuration escape hatch or relaxation of sandbox/approval policy. No public fixture execution is enabled or advertised as qualified in this PR.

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
- host-only: bash scripts/test-fixtures.sh
- host-only: bash scripts/qualify-native-coding-fixtures.sh
- host-only: bash scripts/qualify-fixtures-e2e.sh
- git diff --check

## FIXTURE-06-C: Enable and qualify public native fixture admission

### Status
PENDING

### Goal
After FIXTURE-06-B is independently qualified and merged, wire the public native workflow fixture and standalone runtime boundaries using the qualified implementation. The operator authorizes implementation and exercise of the public interfaces on the unpublished candidate before its independent VERIFY. This permits actual qualification of the final admission implementation, not release or use as a supported public capability before this PR merges. No new provider or sandbox expansion.

Implement within [Fixture architecture](../../FIXTURE_ARCHITECTURE.md). Follow AGENTS.md and the effective authoring guide. The detailed plan must specify exact prerequisites, independently verifiable positive and targeted negative controls, and deterministic repair/stop conditions. Codegrinder owns publication, independent verification, review and merge.

### Dependencies
- FIXTURE-06-B

### Acceptance
- Wire public fixture-enabled run/resume and standalone check/start/stop/status admission only after the merged FIXTURE-06-B dependency. Enforce provider, stage, provenance, isolation, ownership and recovery guards at the public boundary and prove unsupported configurations fail closed without runtime fallback, approval weakening or a public bypass. Verify fixture-free behavior and existing read-only diagnostics remain intact.
- On the admission-enabled candidate, rerun all accumulated mandatory end-to-end cases including actual installed Codex and Pi complete fixture-enabled workflows through the public workflow entry points, fresh independent VERIFY, real owned and borrowed RustFS with explicit fresh namespaces, multiple fixtures, selection/standalone noninterference, actual public standalone runtime commands, cancellation and crash recovery, negative controls and absence of secrets. Preserve scope, CI/review, attempt-budget and fixture-free behavior. Extend the existing end-to-end script as needed without replacing, dropping, skipping or weakening any mandatory case, oracle, evidence protocol or gate; use actual real-process/service evidence and no controlled executable substitution.
- Qualify the final admission-enabled candidate with every mandatory real-runtime, installed-CLI, end-to-end, hosted quality, local verification, packaging, coverage and security gate; no missing infrastructure, skips or unperformed pilot claims. Independent host VERIFY must pass before publication; independent review and hosted CI must qualify the published candidate before merge. Qualification of FIXTURE-06-B is a prerequisite, not evidence that this candidate passed. Any subsequent candidate change requires fresh applicable qualification before merge; do not enable admission by a post-VERIFY edit. No release or support claim for public fixture admission before the qualified FIXTURE-06-C merge; retain sandbox S07/S08 integration prerequisites.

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
- host-only: bash scripts/test-fixtures.sh
- host-only: bash scripts/qualify-native-coding-fixtures.sh
- host-only: bash scripts/qualify-fixtures-e2e.sh
- git diff --check

## FIXTURE-07: Detect unmanaged resources left by native attempts

### Status
PENDING

### Goal
Detect processes and local Podman resources that outlive CODE, CODE_FIXUP or VERIFY, including work started outside the fixture manager. Give operators enough evidence to distinguish an abandoned experiment from a borrowed service or another workflow. Follow [Fixture architecture §10](../../FIXTURE_ARCHITECTURE.md#10-resource-auditing-and-recovery-after-public-admission), AGENTS.md and the effective authoring guide.

### Dependencies
- FIXTURE-06-C

### Acceptance
- Capture a bounded baseline before launch and compare it after normal teardown, failure, timeout and handled interruption. Reconcile a crash before the next workload starts. Cover both declared fixtures and fixture-free attempts. Preserve the original execution result, admission counts and immutable journals.
- Correlate Linux process identity, process groups and worktree or check-directory references with local rootless Podman container IDs, monitors, port helpers, networks and volumes where available. Distinguish pre-existing resources, new survivors, confirmed removals and incomplete observations. A PID, working directory, name, label, port or creation time alone cannot establish ownership.
- Detect an unlabelled service started by a coding agent and a detached worker surviving its launcher. Report all relevant survivors up to a documented limit. Preserve uncertainty on truncation, inaccessible evidence, PID reuse or a failed runtime query. Ordinary fixture-free use must still work without Podman.
- Keep the audit observational. Leave cleanup to the existing owner after workload quiescence and exact identity checks. Never adopt, signal or delete an unmanaged, borrowed, standalone, ambiguous or foreign resource. A confirmed surviving workload or unresolved required cleanup blocks unsafe progress without turning an infrastructure failure into a test verdict.
- Extend the real host gates with a disposable rootless service, a detached client or helper, interruption and a pre-existing unrelated control. Prove detection and noninterference, then verify the test harness removes its own resources even on failure. Add deterministic tests for crash windows, concurrent workflows, absent runtime, partial scans and secret redaction. Preserve every existing mandatory case and the check artifact protocol.

### Allowed Paths
- src/codegrinder/**
- tests/**
- scripts/fixture_*.py
- scripts/test-fixtures.sh
- scripts/qualify-native-coding-fixtures.sh
- scripts/qualify-fixtures-e2e.sh
- docs/ARCHITECTURE.md
- docs/DIAGNOSTICS.md
- docs/GETTING_STARTED.md
- docs/TROUBLESHOOTING.md
- docs/TERMINOLOGY.md

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- host-only: bash scripts/test-fixtures.sh
- host-only: bash scripts/qualify-native-coding-fixtures.sh
- host-only: bash scripts/qualify-fixtures-e2e.sh
- git diff --check

## FIXTURE-08: Explain recovery conflicts and reconcile process ownership

### Status
PENDING

### Goal
Explain why recovery stopped and which processes or containers still need attention. Use the FIXTURE-07 observations to distinguish an active workload from an unrelated worktree user without granting cleanup authority. Follow [Fixture architecture §10](../../FIXTURE_ARCHITECTURE.md#10-resource-auditing-and-recovery-after-public-admission), AGENTS.md and the effective authoring guide.

### Dependencies
- FIXTURE-07

### Acceptance
- Preserve stable stop codes and report a specific, redacted cause for failed verification recovery. Distinguish an active process, uncertain identity, mismatched check evidence, changed worktree and publication conflict. Identify the PR, attempt and check when known. A conflicting process explains a recovery refusal and does not prove what caused the original timeout.
- Provide an explicit read-only resource inspection for a selected PR and attempt. List all relevant conflicts within the scan limits, including PID, parent, age, safe executable name, relationship to the worktree or process group, and verified container association where available. Mark incomplete results. Keep saved evidence separate from live observations and keep ordinary explain and list commands free of new live probes.
- Handle older VERIFY_RUNNER_FAILED attempts with no recorded check PID and newer VERIFY_CHECK_TIMEOUT attempts with saved identity. Recheck live evidence under the runner lock. A proven unrelated user must not be mistaken for a surviving child. Preserve the stop for an active or ambiguous workload, a conflicting worktree user or uncertain required cleanup. Never infer safety from age alone.
- Give actionable, non-destructive next steps with the original CLI options. Withhold execution guidance until safe. When the conflict clears, ordinary run must revalidate the unchanged candidate, journal, plan, coding report, scope, dependencies and published PR before repeating every VERIFY check in a new attempt. Preserve budgets and history, including across a second interruption. Never bypass review or hosted CI.
- Reproduce a legacy check timeout with multiple worktree users, including a port helper and a timeout wrapper with a Podman client and monitor. Demonstrate one-pass reporting, partial resolution, final safe retry and refusal on changed evidence. Test an idle shell, pre-existing service, inaccessible process, reused PID and an active unrelated workflow. Exercise real processes and rootless containers in the existing host gates and verify sanitized output, no destructive effects and no lost checks.

### Allowed Paths
- src/codegrinder/**
- tests/**
- scripts/fixture_*.py
- scripts/test-fixtures.sh
- scripts/qualify-native-coding-fixtures.sh
- scripts/qualify-fixtures-e2e.sh
- docs/ARCHITECTURE.md
- docs/DIAGNOSTICS.md
- docs/GETTING_STARTED.md
- docs/TROUBLESHOOTING.md
- docs/TERMINOLOGY.md

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- host-only: bash scripts/test-fixtures.sh
- host-only: bash scripts/qualify-native-coding-fixtures.sh
- host-only: bash scripts/qualify-fixtures-e2e.sh
- git diff --check
