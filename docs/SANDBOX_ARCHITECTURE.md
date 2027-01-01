# Sandbox architecture

**Design contract — planned sandbox implementation.** This document
specifies the intended architecture, not functionality already available in
the current release. The initial implementation is scheduled in the
[sandbox roadmap](roadmap/sandbox/ROADMAP.md), independently of any product
release version.
[Architecture](ARCHITECTURE.md) remains authoritative for existing workflow
behavior; [Terminology](TERMINOLOGY.md) defines the workflow vocabulary.

This is the source of architectural decisions, security invariants and scope
boundaries for sandbox development. The roadmap defines deliverables,
dependencies and executable acceptance gates; detailed PR plans decide
implementation details within this contract. A genuine conflict or unknown
that would change a requirement must be raised to the operator, not resolved
by silently weakening the design.

## 1. Scope and delivery

- Sandbox execution is optional. Native execution remains supported and is
  the default without sandbox configuration. Native execution is not a
  sandbox and has no equivalent security guarantee.
- The first SandboxProvider is rootless Podman on native Linux, initially
  qualified with the crun OCI runtime. Use the local Podman CLI, not a
  required Podman API service or additional Python SDK. Docker support and
  rootful execution are outside scope.
- Additional OCI runtimes, gVisor, Kata, microVMs (e.g. Firecracker), remote
  providers, and macOS/Windows qualification are deferred. Their existence
  informs interface design, not speculative implementation.
- Develop Codegrinder using an independently installed, non-editable,
  pinned Codegrinder version, executing natively. The candidate sandbox
  implementation does not enforce the isolation of its own development.
  Do not upgrade the executing version during the roadmap.
- Automatic merging is the roadmap default. Local checks, independent
  review, hosted CI and confirmed GitHub merge remain mandatory. A merge
  does not upgrade the installed orchestrator.
- Real container tests of the candidate are mandatory despite native
  execution of the outer development workflow. Implementation, qualification
  and packaging qualification are self-contained in Codegrinder; no external
  product repository is a deliverable, acceptance dependency or roadmap
  prerequisite. Real authenticated harness compatibility requires separate
  controlled qualification. Do not require live model credentials or
  another repository's mutation in public CI. Do not claim production
  readiness or live harness compatibility from simulated or fixture-only
  results.

## 2. Threat model and trust boundary

The trusted control plane consists of the host-side orchestrator, execution
and sandbox managers, workspace importer, state store, trusted provider and
runtime, and Git/GitHub publication controller. The operator supplies the
roadmap, guide, configuration, provider and reviewed development images.
Treat agent output, repository contents, candidate code, tests, build
scripts, shell commands, subprocesses and sandbox artifacts as untrusted.

A configured sandbox must isolate these workloads from unrelated host files,
the authoritative repository's shared Git metadata, host credentials,
workflow state and locks, the executing Codegrinder installation, host
processes, host container sockets and unapproved networks. Bound resource
usage and establish observable termination and ownership. Only the trusted
controller owns publication and merge; neither the agent nor provider makes
workflow acceptance decisions.

The initial boundary shares the host Linux kernel. Rootless containers and
confinement reduce risk but do not guarantee security against a compromised
kernel/runtime. Approved inference and research endpoints may receive
repository content. Egress restrictions reduce, but cannot eliminate,
disclosure. Credentials explicitly delivered inside a sandbox may be
readable by its workloads. Neither automatic nor manual merge is a runtime
security boundary.

Fail closed when sandbox execution is configured: initialization,
unsupported requirements, uncertain ownership, ineffective confinement
or failure to reconcile must never cause native fallback. No fake
successful fixture, skipped mandatory security test or insecure workaround.

## 3. Components and ownership

```mermaid
flowchart TD
    O[DefaultOrchestrator] --> E[ExecutionManager]
    O --> G[Trusted state and Git / GitHub]
    E --> N[Native execution backend]
    E --> M[SandboxManager]
    M --> P[SandboxProvider]
    M --> W[WorkspaceManager]
    M --> J[Durable attempt journal]
    F[SandboxProviderFactory registry] --> P
    P --> C[PodmanProvider]
    C --> R[Rootless Podman / qualified OCI runtime]
    R --> A[Agent, commands, tests and owned fixtures]
```

| Component | Responsibility |
| --- | --- |
| ExecutionManager | Common command execution, streaming, timeout and cancellation; select native or sandbox execution. |
| SandboxManager | Resolve policy, coordinate provider lifecycle, verify capabilities, persist transitions and reconcile owned resources. |
| SandboxProvider | Technology-specific provisioning, execution, inspection, artifact export and teardown. |
| SandboxProviderFactory | Own provider configuration schema, defaults, validation, typed settings and construction. |
| WorkspaceManager | Trusted snapshot creation, validation and import of candidate changes. |
| Agent adapters | Harness-specific commands, prompts, protocol parsing, progress and structured results; no Podman lifecycle logic. |
| Orchestrator | Existing workflow decisions, attempt budgets, handoffs, independent verification, publication and merge. |
| State store | Durable attempt/lifecycle evidence, outside candidate write authority. |

Native execution uses the common execution interface, not a
`NativeSandboxProvider`. Preserve existing native behavior and compatibility:
adapter identities, prompt handoffs, streaming, authentication, attempt
accounting, result classification and recovery. The provider must not know
roadmap syntax, PR acceptance, or when to commit changes.

A suitable package organization is `execution/` (interfaces, models,
manager, native) and `sandbox/` (interfaces, models, lifecycle, manager,
policy, workspace, recovery, providers/podman). The detailed plans may
refine internal module boundaries without changing ownership.

## 4. Provider contracts

Use immutable typed data classes and Python protocols, consistent with the
existing step interfaces. The following signatures specify responsibilities;
S01/S02 settle exact async/sync, stream and cancellation mechanics without
altering those responsibilities.

```python
class SandboxProvider(Protocol):
    def identity(self) -> ProviderIdentity: ...
    def capabilities(self) -> SandboxCapabilities: ...
    def preflight(self, spec: SandboxSpec) -> SandboxPreflightResult: ...
    def create(self, spec: SandboxSpec) -> SandboxHandle: ...
    def start(self, sandbox: SandboxHandle) -> None: ...
    async def execute(
        self, sandbox: SandboxHandle, request: ExecutionRequest
    ) -> ExecutionResult: ...
    def inspect(self, sandbox: SandboxHandle) -> SandboxInspection: ...
    def recover(self, identity: SandboxIdentity) -> SandboxRecoveryResult: ...
    def stop(self, sandbox: SandboxHandle) -> None: ...
    def collect(self, sandbox: SandboxHandle) -> SandboxArtifacts: ...
    def destroy(self, sandbox: SandboxHandle) -> None: ...
```

A provider identity includes its implementation and contract version.
SandboxIdentity includes workflow ID, PR ID, step, attempt ID and globally
unique sandbox ID. Handles are opaque to the orchestrator and retain enough
identity for inspection and recovery.

SandboxSpec is immutable and technology-neutral: identity, workspace and
access mode, filesystem policy, network policy, credential/environment
policy, resource requirements and required services. No mandatory OCI
image, container name, guest kernel or Podman option belongs in this
common model. Provisioning details belong to the configured provider.

Execution requests/results must carry argv (or explicitly authorized shell
checks), isolated working directory, bounded stdin/stdout/stderr streaming,
timeouts, cancellation, execution identity, actual exit status and normalized
failures. Preserve the existing structured adapter contracts. No request
implicitly grants an unapproved host path.

Capabilities describe the selected runtime and actual host, not theoretical
features. Verify all required capabilities before admitting the corresponding
operation. A reusable provider conformance suite must test lifecycle,
ownership, idempotence, uncertain failures, cancellation, output bounds and
refusal of unsupported policies. Mock conformance alone cannot establish
real isolation.

## 5. Lifecycle and operation contracts

A Sandbox is a managed isolated execution environment, normally scoped to
one Step Attempt. Multiple commands can execute inside the same environment.
The lifecycle is independent of the CLI invocation and of any one subprocess.

```mermaid
stateDiagram-v2
    [*] --> CREATING
    CREATING --> CREATED
    CREATED --> STARTING
    STARTING --> RUNNING
    RUNNING --> STOPPING
    STOPPING --> STOPPED
    STOPPED --> DESTROYING
    DESTROYING --> DESTROYED
    DESTROYED --> [*]
    CREATING --> FAILED
    STARTING --> FAILED
    RUNNING --> FAILED
    STOPPING --> FAILED
    DESTROYING --> FAILED
    FAILED --> STOPPING: owned live resources
    FAILED --> STOPPED: quiescence proven
    FAILED --> DESTROYING: owned partial resources
    FAILED --> DESTROYED: absence proven
```

The diagram shows the normal path and reconciled failure paths. Cancellation
before start may destroy proven-owned, non-running resources directly.
Operation failures may be recorded in any nonterminal state; FAILED does
not mean the sandbox stopped. Collection occurs after STOPPED and before
destruction; the manager records collection separately.

| Operation | Preconditions and postconditions |
| --- | --- |
| preflight | Verify runtime and enforceability before admission/provisioning; unsupported requirements fail closed. |
| create | Unique identity and durable provisioning intent exist first; allocate owned resources, confirm CREATED or retain recoverable failure/uncertainty. |
| start | CREATED; verify readiness and effective policy before RUNNING. |
| execute | RUNNING and authorized request only; command exit does not prove all sandbox processes exited. |
| inspect | Read-only factual observation, possibly UNKNOWN; no mutation. |
| recover | Rediscover recorded identity, including partial provisioning; no implicit new execution or cleanup of uncertain resources. |
| stop | Bounded, retryable, idempotent; stop all owned workload/service processes and confirm quiescence. |
| collect | Only after quiescence, export bounded designated outputs without executing candidate code. |
| destroy | Bounded, retryable, idempotent; release only owned resources; DESTROYED requires confirmed absence. |

The manager records intent before side effects and observations afterward.
UNKNOWN, incomplete cleanup, or conflicting ownership blocks continuation.
Do not admit another attempt while an earlier sandbox may be executing or
an unresolved import/cleanup can interfere. Use runtime ownership metadata
and exact recorded identities for containers, networks, volumes and fixtures;
never broad prefix deletion, global prune or cleanup of unrelated resources.

## 6. Providers and underlying runtimes

| Provider/runtime | Isolation boundary | Scope |
| --- | --- | --- |
| PodmanProvider / crun | Rootless container, shared Linux kernel | Initial qualified combination |
| PodmanProvider / runc | Shared Linux kernel | Future qualification |
| OCI engine / runsc (gVisor) | Userspace application kernel | Future compatibility investigation |
| OCI engine / Kata | VM-backed OCI workloads | Future compatibility investigation |
| Separate microVM provider (e.g. Firecracker) | Guest kernel / hardware VM | Future provider |
| MicroVM with guest-local Podman | VM boundary plus container fixtures | Future option |

Podman is a container engine; selecting another supported OCI runtime need
not introduce another provider. OCI runtime compatibility, including rootless
operation, must be demonstrated rather than presumed. A microVM provider
could use a guest kernel, root filesystem and guest execution channel in
place of container resources.

Expose a boundary classification: `shared-kernel`, `application-kernel`,
`hardware-vm`. Advertise distinct capabilities for rootless/host privilege
requirements, filesystem and network isolation, egress filtering,
CPU/memory/process/storage limits, services, artifact transfer and recovery.
Hardware virtualization alone does not establish credential, network or
artifact safety. The common policy is independent of the runtime selection.

## 7. Provider-specific configuration

Separate execution mode, common policy and provider-specific settings.
Illustrative target TOML (planned configuration, not understood by the current CLI):

```toml
[execution]
backend = "sandbox"

[sandbox]
provider = "podman"

[sandbox.policy]
isolation = "shared-kernel"

[sandbox.resources]
cpus = 8
memory_mb = 16384
max_processes = 512
# Optional enforced storage ceiling:
# disk_mb = 102400

[sandbox.network]
default = "deny"

[sandbox.providers.podman]
executable = "/usr/bin/podman"
image = "example-project-dev:v1"
runtime = "crun"
pull_policy = "missing"
user_namespace = "auto"

[sandbox.providers.podman.runtime_options]
# Explicitly supported and validated OCI-runtime-specific settings.
```

Native execution is selected by `[execution].backend = "native"` or
omitting sandbox selection. Rootless execution is invariant, not an
optional Boolean that can disable protection. Resolve immutable image
identity and use it throughout the attempt; digest-pinned reviewed images
are recommended. The tag above is illustrative, not a published image.
If a required storage ceiling or other capability cannot be enforced,
reject the spec.

Common named profiles provide safe defaults and allow per-step selection
(e.g. `sandbox_profile` in `steps.plan`). REPLAN/CODE_FIXUP inherit their
logical step's profile. BLOCKER uses a read-only default, and VERIFY has
its own profile. Attempt routing cannot weaken mandatory sandbox policy.
Validate all provider-specific settings and their interactions with policy;
reject unknown or incompatible settings.

```python
class SandboxProviderFactory(Protocol):
    def name(self) -> str: ...
    def configuration_schema(self) -> Mapping[str, Any]: ...
    def create(self, settings: Mapping[str, Any]) -> SandboxProvider: ...
```

A registry maps provider names to bundled factories. The common loader
validates the common envelope and delegates the provider settings to their
own factory. The factory owns schema, defaults, validation and immutable
typed configuration (e.g. PodmanConfig and PodmanRuntimeOptions).
Provider construction and provisioning a SandboxSpec are separate operations.
No dynamic third-party plugin loader is required.

The Podman provider owns executable path, OCI image, pull policy, OCI
runtime selection, user namespace and supported runtime-specific settings.
Podman distinguishes runtime selection from runtime flags; expose explicitly
validated settings, not arbitrary extra_args, mount lists, runtime flag or
security-opt passthrough. Do not use candidate-controlled executable or
runtime configuration lookup. Provider settings may refine implementation
but must never weaken common mandatory security policy.

Until the complete lifecycle/security/verification integration is ready,
public sandbox workflow admission must fail explicitly; incremental PRs may
exercise provider features through contract and live tests. No partially
implemented public mode may fall back to native.

## 8. Step policies and workspace isolation

| Step | Source access | Command/network intent |
| --- | --- | --- |
| PLAN, REPLAN, REVIEW, BLOCKER | Read-only | Agent, restricted tools, approved research |
| CODE, CODE_FIXUP | Read/write disposable candidate snapshot | Agent, approved dependencies, disposable fixtures |
| VERIFY | Read-only source by default; disposable writable copy if explicitly needed | Ordered mandatory checks, approved dependencies/fixtures, no model credentials |
| PUBLISH, WAIT_CI, WAIT_MERGE | Trusted host operations | Controller Git/GitHub only |

Writable scratch and structured result destinations are distinct from
source. Read-only agents have writable private scratch, not host state.
Snapshot the exact admitted candidate baseline, including validated partial
edits when recovery allows. Use isolated private Git metadata where needed
(e.g. git diff --check). Never mount the authoritative worktree's shared
Git metadata, refs, hooks or config into a sandbox.

After proven termination, the WorkspaceManager validates the entire
collected change set outside the sandbox: canonical relative paths,
Allowed Paths membership, expected baseline, size/type bounds, additions,
edits, deletions and modes. Reject path escapes, unsafe symlinks/hardlinks,
special files, protected Git metadata and ambiguous ownership. Import
without running candidate hooks, filters or code. Apply changes under
recoverable import intent and verify resulting content. Read-only steps
and VERIFY never import source edits.

Existing post-execution Allowed Paths validation remains mandatory;
enforce allowed paths during execution where practical as defense in depth.
Allowed Paths grants authority to change candidate source, not to mount
host directories. Preserve replan-first handling of validated partial edits.

## 9. Initial Podman security baseline

Require native Linux, actual local rootless execution and a qualified
runtime. Enforce namespaces, least privilege, dropped unnecessary
capabilities, no-new-privileges, mandatory confinement (seccomp and
appropriate LSM policy), explicit UID mapping and isolated source/scratch.
No privileged containers, host PID/network namespace sharing, arbitrary
host mounts/devices, host Podman socket, unconfined security opt-outs or
rootful fallback. Enforce CPU, memory, process, time and required storage
bounds; distinguish unavailable limits from enforced ones. Use trusted
runtime configuration.

The detailed plans must qualify actual Podman/crun flags, user namespaces,
cgroups and enforcement on the supported host. Preserve the agent's own
sandbox where compatible as defense in depth; any compatibility adjustment
must retain the mandatory outer boundary. Do not disable required
confinement just to get a tool or fixture running.

## 10. Credentials and network

Construct an explicit environment allowlist. Do not inherit host home,
SSH/GPG agent sockets, GitHub credentials, cloud credentials, production
secrets, host runtime socket or workflow state. Never include secrets in
TOML, logs, diagnostics, prompts or policy digests. Use disposable fixture
credentials. GitHub authentication and publication stay host-side.

Model inference requires approved authentication. Initially use dedicated
sandbox-scoped model credentials/isolated harness state if supported by
the real harness. Be explicit about scope and lifetime, and the residual
risk that workloads can read credentials exposed inside. A trusted
authentication gateway is preferable where compatible, but is not an
unconditional dependency of the initial sandbox implementation. Do not assume
subscription-based Codex login works through a gateway or copy host login
state wholesale. Verify actual Codex and Pi authentication mechanisms. Block unsupported methods
rather than expose unrelated host credentials. Agent preflight and
periodic health checks that execute harness code must also be contained,
in the same authorized sandbox or a separately owned policy-constrained
probe. No hidden host agent invocation in sandbox mode.

Network default is deny. Named intents are none, model, dependencies,
research, fixtures and explicitly operator-authorized unrestricted external
connectivity (not permission for host/private networks or metadata
endpoints). Distinguish inference endpoints, approved registries/mirrors,
research access and disposable fixture networks. Enforce outside workload
control with qualified namespace/firewall/proxy mechanisms; an environment
proxy hint alone is not a security boundary. Address direct IP, DNS,
redirects and other protocol bypasses. The selected rootless enforcement
mechanism must be demonstrated in real tests. No path to host control
services, unrelated private networks or cloud metadata. If required
filtering cannot be enforced, reject admission.

## 11. Independent verification and project services

Sandbox independent VERIFY as well as agents; candidate tests and build
scripts are executable untrusted code. Verify a fresh snapshot of the
exact accepted candidate in a fresh sandbox distinct from CODE. Preserve
ordered roadmap checks, coverage floors, timeout and normalized actual
exit-status results; no agent assertion substitutes for the independent
gate. Keep results outside candidate write authority. No local pass
waives hosted CI or review.

Use reviewed project development images with required toolchains/harnesses.
Cache reuse is optional and isolated; candidate-writable caches must not
poison independent verification, other workflows or the host. Prefer
reviewed read-only seed caches and per-attempt writable build caches
until reuse is proven safe.

The [fixture architecture](FIXTURE_ARCHITECTURE.md) defines a separate
FixtureManager, FixtureProvider and native fixture roadmap. Complete that
roadmap through FIXTURE-06-C before S07; use the same declaration, ownership, readiness and
recovery contracts. The sandbox manager/provider integrates the existing
fixture manager with isolated networking and workload connectivity; it does
not implement a second fixture lifecycle subsystem. Provision from trusted
definitions/images with owned identities, readiness, ephemeral credentials
and bounded cleanup. Candidate code must not
request arbitrary host Podman operations. Pods or private networks are
implementation choices subject to the same policy. Support workload access
to owned test services through declared endpoints and disposable
credentials, as well as isolated subprocess and loopback integration
traffic. Do not mount the host Podman socket to accommodate test runners.
Exercise representative real services through Codegrinder-owned test
fixtures, without dependencies on any external product's source tree,
test suite or environment-variable conventions. Preserve pinned service
behavior, actual test execution, coverage and fixture failure semantics.
Never use production services.
Arbitrary nested Podman and general VM-based sandbox providers remain
deferred. The development probe below has its own guest-local Podman,
separate from the coding sandbox.

### Development checks from a sandboxed coding attempt

The [native development check protocol](CODING_HOST_CHECKS.md) lets the
orchestrator run an approved command in an offline disposable VM. This
section specifies the **planned sandbox integration**. Ordinary sandbox
operation needs no KVM. The probe VM has its own kernel and container
store. Keeping the VM outside the coding sandbox preserves the sandbox's
device, mount, credential and network restrictions. Even if the host user
can open `/dev/kvm`, the sandboxed agent must be unable to open it,
control QEMU, write the guest cache, manage host containers or request
arbitrary host commands.

1. Only commands explicitly selected in a PR’s `### Coding Host Checks`
   may enter this path. Without a selection, skip VM preflight. Otherwise
   the trusted controller checks checkout authorization, eligible
   declarations, the supported combination and any fixture conflicts.
   Keep the grant and cache outside both workloads. Only the operator's
   `grind setup --coding-host-checks` may install tools or invoke sudo.
   The sandbox must be unable to authorize itself. Preserve one-invocation
   bypass and revocation without weakening independent VERIFY.

2. In CODE or CODE_FIXUP, accept only a verified terminal request for an
   approved index. The SandboxManager establishes workload quiescence
   before collection. The WorkspaceManager validates the entire candidate
   against the admitted baseline and Allowed Paths, including files outside
   the requested roots. Pin the candidate and the approved source subset
   separately. The authoritative worktree may still lack the latest edits.
   Never use it as a substitute or mount a live sandbox into the guest.
3. The orchestrator binds the request to the PR, Step Attempt, turn,
   policy, command, guest image and source digest. The online provisioning
   boot receives no candidate files or credentials. Run the fixed command
   in a fresh offline snapshot as an unprivileged user. Apply independent
   time, resource and output bounds. Never forward the coding environment
   or give the guest a way to import changes.
4. Prove guest termination and cleanup, validate the result protocol and
   store the receipt outside both workloads. Treat all guest observations
   as untrusted. Resume from the same validated edits with bounded
   feedback, using the admitted adapter, attempt and remaining deadline.
   A repeated index requires changed probe inputs. No intermediate yield
   can finalize a coding result or replenish the request budget.
5. Independent VERIFY still requires its own fresh environment and the
   complete ordered roster. A command needing a property of the physical
   host cannot be satisfied by a development probe. Reject incompatible
   requirements before execution. Sandbox mode never authorizes a native
   escape for a host-only check.

Journal the sandbox, guest and candidate with separate ownership evidence.
Record provisioning and launch intent before side effects. Recovery must
reconcile both workloads and the exact candidate before continuation.
Uncertain activity, ambiguous import or missing cleanup evidence blocks
replay. Preserve the native distinction between a proven preparation failure
before any request ran and an unresolved probe.

## 12. Persistence, recovery and diagnostics

Extend the existing attempt journal with durable provisioning intent,
sandbox identity, provider/runtime and resolved image identity, effective
policy/redacted configuration digests, lifecycle observations,
artifact/import evidence and cleanup status. Persist before side effects.
Reconcile runtime facts, not stale PIDs or the exit of a Podman CLI.

Recover original resources under their recorded provider and identity.
A running sandbox, unavailable provider, uncertain ownership or incomplete
cleanup blocks unsafe continuation. Preserve validated partial edits and
available evidence for existing correction/replan semantics. A provider,
runtime, image or policy change cannot silently alter an admitted attempt
or prevent cleanup of original resources. Maintain legacy native
checkpoint/migration safety, attempt budgets and immutable handoffs.

Add offline, read-only `grind explain -c sandbox -d` for effective
profiles, provider settings (redacted), required capabilities and saved
lifecycle/cleanup evidence. It creates no resources and runs no external
queries. Add live `grind sandbox check` for bounded owned provider/host
capability probes, with cleanup; no inference, candidate execution or
secret output. Correlate safe lifecycle logs with the Step Attempt.
Distinguish runtime errors, policy rejection and ambiguous recovery.

## 13. Development and qualification

Use the existing native CLI, installed independently and pinned to a
qualified commit, from a Codegrinder checkout. Select the new roadmap
explicitly; do not use candidate sandbox settings in the old CLI.

```bash
grind explain --roadmap docs/roadmap/sandbox/ROADMAP.md -c roadmap
grind run --roadmap docs/roadmap/sandbox/ROADMAP.md --merge-mode auto
```

Use the same operator-selected configuration for both commands if needed.
Enable repository auto-merge and squash availability and satisfy protection
rules and both required CI checks before unattended execution. Never
bypass those gates. The roadmap and this document are operator-owned,
outside implementation PR Allowed Paths. Use a deliberately selected
authoring guide or the executing version's normal guide lookup.

Candidate checks run in the locked project environment (uv run --no-sync),
not the outer grind executable. Audit test isolation before refactoring.
Real provider tests use owned disposable rootless resources and no live
workflow secrets.

### Self-contained integration test repositories

A disposable test repository is a temporary, real Git repository created
programmatically by Codegrinder's own test suite, not a separately maintained
product or a hosted GitHub repository. Each test constructs the minimal
source tree, Git history, configuration, roadmap, authoring inputs and
executable build/test checks that its scenario needs. A small project with
two dependent planned PRs is sufficient to exercise roadmap progression
and corrective cycles; no particular product or programming language is
required.

Execute the candidate orchestrator against these repositories, with real
Git/worktrees, rootless Podman, isolated processes, filesystem and network
policies, resource limits, actual build/test commands and owned real
service fixtures. Use deterministic Codex/Pi fixture harnesses through
the actual adapter execution/result contracts, mocked GitHub interactions
by default, and synthetic credentials. A simulated provider must not stand
in for required real runtime or service-boundary tests. No live inference
or hosted GitHub test repository is required for these tests.

Use independent temporary state, lock, tool and repository directories;
never target the outer orchestrator's state, installed package or active
checkout. Assert outcomes and denied access using synthetic host-side
canaries and actual workload observations. Test creation, termination,
artifact handling, recovery and cleanup, preserving bounded diagnostics
on failure. Remove only proven-owned test resources; an unresolved cleanup
is a test failure. Keep fixtures, test code and test runners within
Codegrinder's own repository.

Preserve the existing quality job, including lint, typing, supply-chain
scans, package/install smoke tests and >=85% coverage. Introduce a
mandatory real rootless Podman test entry point, scripts/test-sandbox.sh,
in S03 and run it locally and in the existing required quality job for
subsequent PRs. Keep live runtime tests separate from ordinary unit
tests. Missing required prerequisites, skipped mandatory cases and
rootful fallback must fail nonzero. Use reviewed immutable test images
and isolated CI resources. Verify real boundary denials, process-tree
termination, resource enforcement, egress, safe import, state and
credential isolation, and crash-window recovery. Mock tests alone are
insufficient; a broken fixture is a failure, not a pass.

### Qualifying the optional probe handoff

The separate `coding-guest-kvm` CI job exercises the installed native
probe implementation on real KVM. Preserve its cold provisioning, reuse,
fresh overlay, offline Podman, result and cleanup checks. This job alone
cannot demonstrate the future sandbox handoff.

S10 must also prove the combined mode on a KVM-capable runner before
enabling it. Use a self-contained repository and real Podman coding
sandboxes with deterministic Pi and Codex harnesses. Establish that an
edit present only in a sandbox reaches the guest and survives a
continuation, that unselected files and synthetic credentials stay out,
and that the next probe starts clean. Require a refusal, a corrected pass
and an independent verification failure that still blocks publication.
Exercise interruption and reconcile both runtimes. Fail incomplete,
skipped or simulated runtime cases. Preserve the mandatory Podman-only
suite and demonstrate that a sandbox without development probes never
requires KVM. Refuse unsupported combinations explicitly.

### Activation, packaging and operator handoff

Before enabling the public sandbox execution mode, qualify both supported
coding adapters and all agent/verification paths using the self-contained
integration tests above. Preserve the native regression suite. Verify
complete roadmap execution and adversarial isolation, including owned
service readiness and failure, correction, recovery and cleanup. Do not
substitute mocked isolation or skipped checks for actual runtime evidence.

The final packaging and handoff PR establishes package/runtime version
consistency, change notes, installation and configuration documentation,
upgrade and recovery guidance, package builds and independent wheel/sdist
installation qualification under [Releasing](RELEASING.md). Document the
supported runtime combinations, required local prerequisites and remaining
qualification limits. Roadmap completion does not require a package version
bump or a release candidate. Release scheduling, version selection and tagging
remain separate maintainer decisions subject to the release checks; no agent
or automatic PR merge creates a release tag. The operator installs the merged
candidate independently of the pinned native orchestrator after the
development workflow completes.

Actual authenticated Codex/Pi compatibility must be qualified separately
before claiming it. Such a controlled operator-run qualification can use
a disposable project and dedicated credentials. It is not a public CI
requirement or a deliverable tied to another product. Adoption by any
external project is an independent activity, not a prerequisite for
Codegrinder's roadmap or release.

## 14. Decisions left to detailed plans

The precise supported Podman/crun versions, typed option values, egress
enforcement mechanism, harness-compatible dedicated authentication,
development-image contents, cache implementation, synchronous/asynchronous
mechanics and exact fixture wiring must be resolved against actual
runtime evidence. These are implementation choices constrained by the
requirements above. Unsupported combinations or a genuine architectural
conflict require an explicit decision. Do not redesign the workflow or
relax acceptance to compensate for a missing prerequisite.

Future provider implementations require the same conformance suite and
their own real security qualification. They are outside this roadmap's scope.
