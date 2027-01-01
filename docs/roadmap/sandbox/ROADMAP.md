# Codegrinder sandbox roadmap

version: 2
roadmap-revision: sandbox-r4
base-branch: main
command-timeout-seconds: 7200
merge-mode: auto
required-checks:
- quality
- coding-guest-kvm

<!--
Normative design: docs/SANDBOX_ARCHITECTURE.md (../../SANDBOX_ARCHITECTURE.md).
This preparatory documentation PR is an external prerequisite and must be
merged before starting. Maintain this roadmap and the architecture as
operator-owned documents. All implementation PRs refer to the architecture;
no agent may change either document to satisfy an acceptance criterion.
This roadmap is independent of product releases; version: 2 is the roadmap
file format.
The coding-guest-kvm CI job qualifies the native development probe independently
of the sandbox provider. Preserve it. Section 11 of the architecture defines
the additional evidence for combined execution at S10. KVM stays optional
for operators who run the coding sandbox without development probes.
The pinned existing CLI orchestrates natively; the candidate is tested in
its locked development environment. Implementation and qualification are
self-contained within Codegrinder. Release scheduling, version selection and
tagging are separate maintainer decisions; external project adoption is not
part of the roadmap.
-->

## S01: Extract execution abstraction and audit native self-hosting

### Status
PENDING

### Goal
Introduce the common execution abstraction and native backend, and establish test isolation for Codegrinder's own development. The separate [fixture roadmap](../fixtures/ROADMAP.md) delivers the native fixture subsystem; complete and qualify it before S07.

Implement within [Sandbox architecture](../../SANDBOX_ARCHITECTURE.md), especially sections 1, 3–4, 12–13. Treat the complete architecture as binding; do not amend it or this roadmap. Follow AGENTS.md and the current authoring guide. The detailed plan must specify focused tests, exact prerequisites and decision/stop conditions; the existing orchestrator owns publication, independent verification, review and merge.

### Dependencies
- none

### Acceptance
- Existing adapter, authentication, verification, streaming, cancellation, timeout, result and recovery behavior is preserved; native is the default and no sandbox is implied.
- Audit the existing test suite for live workflow state, host credentials, shared repositories, installed CLI and live agent/GitHub interference; remediate test isolation gaps and add regression tests before further refactoring.
- Candidate tests exercise the locked project environment with disposable state and repositories; no sandbox dependency is required for ordinary native execution.
- Preserve native development checks through the execution abstraction. Exercise both coding adapters, indexed requests and normal handoff without a guest. Preserve automatic eligibility, checkout authorization, preflight before recovery and the per-invocation skip. A host-only declaration must never trigger installation or authorize a sandbox to change its own permissions.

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
- grind.toml.example
- examples/**

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- git diff --check

## S02: Define SandboxProvider contracts and lifecycle

### Status
PENDING

### Goal
Implement the provider-neutral interfaces, immutable models, lifecycle coordinator contracts, factory registry and reusable conformance suite.

Implement within [Sandbox architecture](../../SANDBOX_ARCHITECTURE.md), especially sections 3–6, 7, 12. Treat the complete architecture as binding; do not amend it or this roadmap. Follow AGENTS.md and the current authoring guide. The detailed plan must specify focused tests, exact prerequisites and decision/stop conditions; the existing orchestrator owns publication, independent verification, review and merge.

### Dependencies
- S01

### Acceptance
- Provider, factory, specification, identity, handle, capabilities, execution and recovery models are typed and technology-neutral; provider settings are owned by factories.
- All lifecycle operations, valid/invalid transitions, provisioning intent, ownership, idempotence, uncertainty, policy mismatch, stream bounds and cancellation have executable conformance tests using a deterministic test provider.
- Native execution remains separate; no production sandbox admission or Podman-specific requirements leak into common interfaces.
- Model a development probe as an optional orchestrator operation with distinct request, ownership and receipt identities. A coding provider cannot choose commands, authorize host changes or attest its own results.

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
- grind.toml.example
- examples/**

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- git diff --check

## S03: Implement and qualify the rootless Podman provider foundation

### Status
PENDING

### Goal
Deliver the first provider and real runtime test gate, including strict provider configuration and owned resource lifecycle.

Implement within [Sandbox architecture](../../SANDBOX_ARCHITECTURE.md), especially sections 5–7, 9, 13. Treat the complete architecture as binding; do not amend it or this roadmap. Follow AGENTS.md and the current authoring guide. The detailed plan must specify focused tests, exact prerequisites and decision/stop conditions; the existing orchestrator owns publication, independent verification, review and merge.

### Dependencies
- S02

### Acceptance
- PodmanProvider satisfies the conformance suite and actual rootless lifecycle, inspection, resource bounds, confinement, ownership and termination checks on a qualified Linux/crun host.
- Factory accepts only supported typed settings and runtime options; unsupported or unsafe combinations are rejected before workload execution.
- Add scripts/test-sandbox.sh and real-runtime tests; integrate the same mandatory entry point into the existing quality CI job. Required unavailable runtime, unqualified image/runtime or mandatory skips fail nonzero.
- Tests establish actual isolation of the initial provider resources, including denied host namespaces/socket access and owned cleanup; public sandbox workflow admission remains disabled.
- Prove that the sandboxed workload cannot open /dev/kvm, use host runtime sockets or access the guest cache and control files. Test device exclusion on a KVM-capable runner even when the runner account can open the device.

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
- grind.toml.example
- examples/**
- .github/workflows/python-tests.yml
- sandbox/**
- security/**

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- bash scripts/test-sandbox.sh
- git diff --check

## S04: Isolate workspaces and validate candidate imports

### Status
PENDING

### Goal
Implement trusted snapshot, bounded collection and recoverable validation/import of candidate changes.

Implement within [Sandbox architecture](../../SANDBOX_ARCHITECTURE.md), especially sections 2–5, 8, 12. Treat the complete architecture as binding; do not amend it or this roadmap. Follow AGENTS.md and the current authoring guide. The detailed plan must specify focused tests, exact prerequisites and decision/stop conditions; the existing orchestrator owns publication, independent verification, review and merge.

### Dependencies
- S03

### Acceptance
- Source snapshots and private Git metadata permit normal repository inspection without exposing authoritative Git metadata or host workflow state.
- Real and unit tests cover read-only access, private scratch, exact baseline, allowed changes, deletion/mode handling, rejected out-of-scope writes, path/type/link abuse and bounded artifact collection.
- Import is host-owned, validates the full change set after quiescence and preserves recoverable intent; interrupted, invalid or partial collection cannot silently mutate authoritative state.
- At a coding yield, validate the entire quiescent candidate before selecting the approved probe sources. Bind a sealed snapshot to the attempt and content digest. Tests distinguish unimported sandbox edits from stale host files, reject invalid edits outside the selected roots and preserve the exact candidate for continuation.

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
- grind.toml.example
- examples/**

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- bash scripts/test-sandbox.sh
- git diff --check

## S05: Resolve common sandbox policies and step configuration

### Status
PENDING

### Goal
Implement strict TOML configuration, provider delegation, profile resolution and admission checks.

Implement within [Sandbox architecture](../../SANDBOX_ARCHITECTURE.md), especially sections 4, 6–9, 12. Treat the complete architecture as binding; do not amend it or this roadmap. Follow AGENTS.md and the current authoring guide. The detailed plan must specify focused tests, exact prerequisites and decision/stop conditions; the existing orchestrator owns publication, independent verification, review and merge.

### Dependencies
- S04

### Acceptance
- Common configuration, provider-specific settings and step profiles validate independently and together; documented examples and packaged default templates agree with the accepted schema.
- All agent stages, correction stages, BLOCKER and VERIFY resolve policy without weakening it through adapter routing or provider options.
- Unknown keys, unsatisfied capabilities and incomplete sandbox integration fail closed. Existing native config, checkpoints, override behavior and initialization remain compatible.
- Resolve probe approval separately from provider capabilities. Reject unsupported combinations and fixture conflicts before execution. Only setup may change host infrastructure. Workflow startup validates the checkout grant and prerequisites without invoking sudo. No agent request or sandbox setting may authorize installation.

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
- grind.toml.example
- examples/**

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- bash scripts/test-sandbox.sh
- git diff --check

## S06: Enforce credentials and network policy

### Status
PENDING

### Goal
Implement workload environment isolation and externally enforced egress, including approved model authentication and contained health checks.

Implement within [Sandbox architecture](../../SANDBOX_ARCHITECTURE.md), especially sections 2, 7, 9–10. Treat the complete architecture as binding; do not amend it or this roadmap. Follow AGENTS.md and the current authoring guide. The detailed plan must specify focused tests, exact prerequisites and decision/stop conditions; the existing orchestrator owns publication, independent verification, review and merge.

### Dependencies
- S05

### Acceptance
- Actual rootless runtime tests prove allowed synthetic model/registry/research endpoints and denial of unauthorized destinations, direct and bypass routes, host services and metadata endpoints.
- Only explicit dedicated credentials/environment are admitted; real tests with synthetic secrets demonstrate host credential/home/state/socket exclusion and secret-free diagnostics.
- Codex/Pi approved auth integration and contained preflight/health behavior are validated with non-secret fixture harnesses, including unavailable/expired authentication and unsupported methods. Actual credentialed harness compatibility requires separate controlled qualification; do not claim it from fixture tests.
- An unsupported policy or failed enforcement never launches a native agent or relaxes the boundary.
- Use canaries to prove probe inputs and replies exclude model credentials, the agent environment, sockets and host state. Separate online guest construction from candidate execution, deny agent writes to the guest cache and prove probes run offline.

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
- grind.toml.example
- examples/**
- sandbox/**
- security/**

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- bash scripts/test-sandbox.sh
- git diff --check

## S07: Sandbox agent execution, independent VERIFY and owned test services

### Status
PENDING

### Goal
Integrate isolated execution for all agent/verification paths and the qualified fixture subsystem. FIXTURE-06-C from the separate [fixture roadmap](../fixtures/ROADMAP.md) must already have merged; follow [Fixture architecture](../../FIXTURE_ARCHITECTURE.md). Extend the existing FixtureManager with sandbox-bound connectivity, not a competing service lifecycle.

Implement within [Sandbox architecture](../../SANDBOX_ARCHITECTURE.md), especially sections 3–5, 8, 10–11. Treat the complete architecture as binding; do not amend it or this roadmap. Follow AGENTS.md and the current authoring guide. The detailed plan must specify focused tests, exact prerequisites and decision/stop conditions; the existing orchestrator owns publication, independent verification, review and merge.

### Dependencies
- S06

### Acceptance
- PLAN, REPLAN, CODE, CODE_FIXUP, REVIEW, BLOCKER and VERIFY exercise the resolved execution abstraction; neither preflight nor build/test paths bypass selected isolation.
- Independent verification uses the exact accepted candidate and its own environment, actual ordered check results and existing coverage/timeout semantics; candidate-writable cache state cannot poison the verifier.
- Real disposable service tests prove readiness, isolation, ephemeral credentials, bounded cleanup and propagation of fixture/check failures, with no host runtime socket.
- Native regression tests remain green and no public sandbox workflow admission precedes complete recovery and qualification.
- Integrate indexed probes in CODE and CODE_FIXUP through the orchestrator and WorkspaceManager. Validate turn exit, freeze the exact candidate and check the declaration before launch. After proven guest exit, resume from the same edits with bounded observations, the original adapter, Step Attempt and remaining deadline. Refuse unapproved indices and repeat requests with unchanged sources.
- Independent VERIFY starts on a fresh copy of the final candidate. If a real host requirement cannot be met under the selected isolation policy, reject it explicitly. Never substitute probe evidence or silently execute on the host.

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
- grind.toml.example
- examples/**
- sandbox/**
- security/**

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- bash scripts/test-sandbox.sh
- git diff --check

## S08: Integrate durable sandbox lifecycle and recovery

### Status
PENDING

### Goal
Bind sandbox lifecycle, import and cleanup to durable Step Attempt recovery. Reuse the existing fixture ownership and durable recovery contracts; qualify combined crash windows and cleanup ordering without duplicating fixture journals.

Implement within [Sandbox architecture](../../SANDBOX_ARCHITECTURE.md), especially sections 5, 8, 12. Treat the complete architecture as binding; do not amend it or this roadmap. Follow AGENTS.md and the current authoring guide. The detailed plan must specify focused tests, exact prerequisites and decision/stop conditions; the existing orchestrator owns publication, independent verification, review and merge.

### Dependencies
- S07

### Acceptance
- Journal identity, provisioning intent, immutable effective configuration, runtime facts, result/import evidence and cleanup disposition before/after relevant side effects.
- Simulated and real crash-window tests cover partial creation, surviving processes, uncertain ownership, interrupted collection/import, unavailable provider, configuration changes and incomplete cleanup; no duplicate agent execution or deletion of unrelated resources.
- Existing partial-edit replan-first behavior, attempt budgets, native checkpoint compatibility and immutable prompt/plan evidence are preserved.
- Reconcile sandbox, probe VM and pending candidate separately under one Step Attempt. Test interruptions before launch, during provisioning and execution, and after receipt but before continuation. Never replay an uncertain probe, lose validated edits or apply a changed policy to authorize recovery.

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
- grind.toml.example
- examples/**

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- bash scripts/test-sandbox.sh
- git diff --check

## S09: Add sandbox diagnostics and operator documentation

### Status
PENDING

### Goal
Expose effective policy, verified capabilities, lifecycle state, troubleshooting and installation guidance.

Implement within [Sandbox architecture](../../SANDBOX_ARCHITECTURE.md), especially sections 7, 9–13. Treat the complete architecture as binding; do not amend it or this roadmap. Follow AGENTS.md and the current authoring guide. The detailed plan must specify focused tests, exact prerequisites and decision/stop conditions; the existing orchestrator owns publication, independent verification, review and merge.

### Dependencies
- S08

### Acceptance
- Offline explain sandbox category and detailed view show redacted configuration/provenance and saved evidence without external operations; live sandbox check performs bounded owned probes and confirms cleanup.
- Safe logs correlate lifecycle, failure categories and cleanup with attempts; no credentials or raw secret-bearing outputs are exposed.
- README, GETTING_STARTED, configuration, installation, diagnostics, troubleshooting and terminology distinguish implemented capabilities, limitations, native self-hosting and the planned activation gate; command examples are tested.
- Update docs/CODING_HOST_CHECKS.md. Explain the separate scopes of grind explain -c sandbox, grind explain -c coding-host-checks and grind setup --coding-host-checks. Cover unattended --yes, --no-install, revocation and --skip-coding-host-checks for both workflow commands. Distinguish missing prerequisites, denied handoff, uncertain cleanup and independent VERIFY failures. Test the operator commands.

### Allowed Paths
- src/**
- tests/**
- scripts/**
- pyproject.toml
- uv.lock
- README.md
- docs/ARCHITECTURE.md
- docs/CODING_HOST_CHECKS.md
- docs/CONFIGURATION.md
- docs/DIAGNOSTICS.md
- docs/GETTING_STARTED.md
- docs/INSTALLATION.md
- docs/SECURITY_AND_SBOM.md
- docs/TERMINOLOGY.md
- docs/TROUBLESHOOTING.md
- grind.toml.example
- examples/**

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- bash scripts/test-sandbox.sh
- git diff --check

## S10: Qualify end-to-end sandbox execution and enable admission

### Status
PENDING

### Goal
Complete independent end-to-end qualification using programmatically generated temporary Git test repositories and representative owned integration services, entirely within Codegrinder's test infrastructure. Enable the optional public sandbox mode only when all mandatory contracts are satisfied.

Implement within [Sandbox architecture](../../SANDBOX_ARCHITECTURE.md), especially sections 1–13. Treat the complete architecture as binding; do not amend it or this roadmap. Follow AGENTS.md and the current authoring guide. The detailed plan must specify focused tests, exact prerequisites and decision/stop conditions; the existing orchestrator owns publication, independent verification, review and merge.

### Dependencies
- S09

### Acceptance
- Codegrinder's own tests create temporary real Git repositories, source and test files, configuration and a conforming roadmap with at least two dependent planned PRs; execute the candidate orchestrator with separate state/tool/lock directories and clean up only owned resources.
- End-to-end tests exercise real Git/worktrees, rootless Podman, actual mandatory build/test commands, isolation and representative real owned integration services; use deterministic Codex/Pi fixture harnesses, synthetic credentials and mocked GitHub by default, with no dependency on an external product or hosted test repository.
- Cover both coding adapters and all agent stages, verification, publication/merge simulation, dependency-ordered progression, corrective cycles, blocked decisions, cancellation, recovery and cleanup under the selected sandbox policy.
- Real adversarial tests exercise filesystem/credential/state isolation, denied egress, scope/import abuse, resource bounds, surviving subprocesses, failure cleanup and runtime identity reconciliation; mandatory cases cannot skip or claim success on unavailable enforcement.
- Native and sandbox mode regressions, conformance and hosted quality gates pass without weakened coverage/security checks; sandbox failure never falls back to native.
- Public configuration admission is enabled only after the complete candidate integration is qualified. Documentation distinguishes demonstrated runtime isolation and fixture-harness coverage from separately required live authenticated harness qualification.
- Extend the existing coding-guest-kvm CI job while preserving its native real-VM coverage. Before admitting combined execution, exercise real rootless coding sandboxes and KVM guests with both adapter harnesses, unimported edits, an offline refusal, a corrected pass, independent VERIFY failure and interrupted cleanup. Neither isolation boundary can be simulated or skipped. Prove ordinary sandbox operation without KVM separately.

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
- grind.toml.example
- examples/**
- .github/workflows/python-tests.yml
- sandbox/**
- security/**

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- bash scripts/test-sandbox.sh
- git diff --check

## S11: Qualify sandbox packaging and operator handoff

### Status
PENDING

### Goal
Qualify self-contained Codegrinder packaging and operator handoff for the sandbox implementation: package/runtime version consistency, change notes, operator documentation and independent installation qualification. Release scheduling, version selection and tagging remain separate maintainer decisions.

Implement within [Sandbox architecture](../../SANDBOX_ARCHITECTURE.md), especially sections 1, 7, 10–13. Treat the complete architecture as binding; do not amend it or this roadmap. Follow AGENTS.md and the current authoring guide. The detailed plan must specify focused tests, exact prerequisites and decision/stop conditions; the existing orchestrator owns publication, independent verification, review and merge.

### Dependencies
- S10

### Acceptance
- Verify matching package metadata and runtime version, document the sandbox changes and refresh the lockfile if necessary; preserve the native and real sandbox qualification gates. Roadmap completion does not require a package version bump or a release candidate.
- Document supported sandbox prerequisites and configuration, installation and explicit upgrade independently of the pinned native orchestrator, recovery/rollback, remaining live-authentication qualification limits and maintainer release actions.
- Build the wheel and source distribution and qualify independent installation of each, including CLI entry points, packaged resources and version consistency, through the existing quality job and release procedure; do not create or move a Git release tag.
- Check installed setup help, read-only probe diagnostics and packaged guest resources in both distributions. Document which combinations passed real qualification, how to run without KVM and why a probe pass cannot satisfy independent VERIFY.

### Allowed Paths
- src/**
- tests/**
- scripts/**
- pyproject.toml
- uv.lock
- README.md
- docs/ARCHITECTURE.md
- docs/CODING_HOST_CHECKS.md
- docs/CONFIGURATION.md
- docs/DIAGNOSTICS.md
- docs/GETTING_STARTED.md
- docs/INSTALLATION.md
- docs/SECURITY_AND_SBOM.md
- docs/TERMINOLOGY.md
- docs/TROUBLESHOOTING.md
- grind.toml.example
- examples/**
- docs/RELEASING.md
- CHANGELOG.md
- sandbox/**
- security/**

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- bash scripts/test-sandbox.sh
- uv build --no-sources
- git diff --check
