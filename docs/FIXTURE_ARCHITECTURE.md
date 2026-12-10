# Fixture architecture

**Normative design** for FIXTURE-01 through FIXTURE-06. See the
[fixture implementation roadmap](roadmap/fixtures/ROADMAP.md).
FIXTURE-01 implements static declarations and provider contracts only.
Fixture-enabled execution fails closed until lifecycle, provider and workload
integration are qualified. Examples of future CLI behavior are not claims of
currently available commands.

## 1. Purpose and authority

Integration tests need disposable services independent of programming language
and agent CLI. The coding agent needs service access, not authority to provision
host containers. In Quervant D04, Codex could neither write Podman's runtime
directory nor initially open network sockets. Starting the pinned RustFS
container outside Codex and enabling workspace-write networking resolved the
eight-case regression gate. Host readiness alone does not prove agent
connectivity.

Support native execution first, before the wider sandbox roadmap. Fixture
management is orchestrator-owned, outside the workload boundary. Preserve
planning authority, allowed paths, independent VERIFY, review, hosted CI
and merge gates. Never use production services, expose host runtime sockets,
request elevation, silently weaken sandbox restrictions or fall back to
native execution to obtain a pass.

## 2. Requirements, selection and persistence

The roadmap declares **which** services a PR requires; operator-owned
configuration declares **how** to supply them. Fixture IDs are exact logical
identifiers matching ASCII `[a-z][a-z0-9_-]{0,63}` (excluding `none`).
They are not container names, images or commands.

The optional level-three section is a nonempty list, one ID per bullet;
duplicates are invalid. Omit the section for no requirements.

```markdown
### Fixtures
- rustfs
- etcd
```

A requirement is part of the parsed execution definition; omission preserves
existing roadmap semantic hashes. Unknown IDs, incomplete definitions and
conflicting exports must fail before agent execution. No inference from test
commands, source code, plan content, or running services. Agents cannot
authorize host provisioning through prompts.

FIXTURE-05 adds a comma-separated option to both commands:

```bash
grind run --fixtures rustfs,etcd
grind resume --fixtures rustfs,etcd --prompt-file correction.md
```

Also accept it with eligible `resume --ci`, without changing resume eligibility.
Trim separator-adjacent whitespace, reject empty elements and invalid IDs,
deduplicate exact IDs. The effective set is the stable union of roadmap
requirements, previously admitted CLI additions for this PR Cycle, and
current CLI additions (roadmap order then additions in first-seen order).
Never subtract a required fixture. With a full-roadmap run, current CLI
additions apply to each PR Cycle admitted by that invocation; with `--pr`
or resume, only to the selected cycle. Persist additions before relevant
side effects, so plain `grind run` after interruption retains them for
unfinished work. They do not automatically carry into a different PR Cycle
in a later invocation. Persist requirements, not live instances. Explicit
supersession remains subject to the existing safety checks.

Extend explicit stopped PLAN/REPLAN resume, including finalized blocker
deferral, to admit additive fixture requirements in the roadmap. Existing
IDs remain in their original order; prior/started PRs and other active
fields remain protected by existing amendment rules. Admit additions and
allowed-path amendments atomically with resume and preserve old snapshots,
provenance and a supplemental instruction explaining the additions.
Future-only edits still require a prompt. No removal of required fixtures,
historic evidence rewriting, or bypass of normal resume admission.
FIXTURE-05 implements this extension; FIXTURE-01 does not admit it.

## 3. Declarative configuration

A named `[fixtures.<id>]` table specifies provider, optional
`startup_timeout_seconds` (default 120, integer 1..3600), provider-specific
`settings`, readiness and exports. Unknown fields/types/generators/references
and incomplete definitions fail closed. In FIXTURE-01 the loader validates
declarations only; run/resume reject nonempty fixture configuration or
roadmap fixture requirements before execution. No changes for fixture-free
inputs.

### Compose definition

The example reuses Quervant's existing pinned RustFS Compose file. Port
settings map host-port environment variable names to target container ports.
Select collision-safe host ports, generate credentials and a unique test
namespace per instance.

```toml
[fixtures.rustfs]
provider = "podman-compose"
startup_timeout_seconds = 120

[fixtures.rustfs.settings]
compose_file = "tests/rustfs/compose.yaml"
service = "rustfs"

[fixtures.rustfs.settings.ports]
RUSTFS_PORT = 9000
RUSTFS_CONSOLE_PORT = 9001

[fixtures.rustfs.settings.generated_env]
RUSTFS_ACCESS_KEY = "access-key"
RUSTFS_SECRET_KEY = "random-secret"

[fixtures.rustfs.readiness]
type = "s3"
health_path = "/health"
endpoint = "${endpoint.RUSTFS_PORT}"
region = "us-east-1"
access_key = "${generated.RUSTFS_ACCESS_KEY}"
secret_key = "${generated.RUSTFS_SECRET_KEY}"

[fixtures.rustfs.exports]
QUERVANT_RUSTFS_ENDPOINT = "${endpoint.RUSTFS_PORT}"
QUERVANT_RUSTFS_REGION = "us-east-1"
QUERVANT_RUSTFS_BUCKET = "${namespace}"
QUERVANT_RUSTFS_ACCESS_KEY = "${generated.RUSTFS_ACCESS_KEY}"
QUERVANT_RUSTFS_SECRET_KEY = "${generated.RUSTFS_SECRET_KEY}"
```

Compose paths are repository-root-relative, not relative to the TOML or
candidate worktree. Resolve from an explicitly trusted, reviewed source
revision. Validate containment and the effective Compose topology. Reject
unsafe symlinks, unreviewed includes/builds, unpinned images, host mounts,
privileged mode, host namespaces, runtime sockets and unapproved service
or environment overrides. FIXTURE-03 qualifies the permitted Compose subset
and actual pinned runtime behavior; the static declaration is not proof
that a Compose file is safe. Never run arbitrary candidate-authored host
provisioning commands.

References are whole values, not general expressions: `${endpoint.<VAR>}`
(consumer-reachable service URL), `${generated.<VAR>}` (transient generated
value), `${namespace}` (unique test namespace), and for external fixtures
`${env.<VAR>}` (declared ambient input). No mixed literal/reference
expansion or shell evaluation. Environment names are uppercase ASCII
`[A-Z_][A-Z0-9_]*`. Generate cryptographically random test-only values
for `access-key` and `random-secret`. Use literals only for non-secret
constants; credentials must be references. No plaintext credentials in
TOML, command arguments, prompts, logs or configuration history.
The static parser requires references for S3 authentication fields; it
cannot classify every arbitrary literal export as secret/non-secret.
Provider/integration must enforce sensitive mappings and reject unsafe
environment overrides or collisions before launch. Necessary ephemeral
secret material may be retained only in separately protected lifecycle
storage with bounded cleanup; never serialize connection environments
into ordinary attempt metadata.

### External definition

Use this alternative instead of the Compose definition. The operator
supplies a dedicated disposable service. All listed environment variables
must be present and nonempty at execution; no fallback to an owned
container. If exports is omitted, use the inherited variable names
unchanged; explicit exports may map names with declared references.

```toml
[fixtures.rustfs]
provider = "external"

[fixtures.rustfs.settings]
environment = [
    "QUERVANT_RUSTFS_ENDPOINT",
    "QUERVANT_RUSTFS_REGION",
    "QUERVANT_RUSTFS_BUCKET",
    "QUERVANT_RUSTFS_ACCESS_KEY",
    "QUERVANT_RUSTFS_SECRET_KEY",
]

[fixtures.rustfs.readiness]
type = "s3"
health_path = "/health"
endpoint = "${env.QUERVANT_RUSTFS_ENDPOINT}"
region = "${env.QUERVANT_RUSTFS_REGION}"
access_key = "${env.QUERVANT_RUSTFS_ACCESS_KEY}"
secret_key = "${env.QUERVANT_RUSTFS_SECRET_KEY}"
```

External services are borrowed, never started/stopped/deleted by
Codegrinder. Mandatory S3 readiness includes a successful authenticated
request and any declared health probe; HTTP readiness requires a successful
bounded request to the endpoint or health path. A TCP connect is not
authenticated readiness. Readiness validators are extensible independently
of providers. FIXTURE-01 supports static S3 and HTTP declarations only.

## 4. Provider abstraction

`FixtureManager` resolves requirements, allocates intent/instance identity,
selects providers, validates inputs, provisions, establishes readiness,
supplies workload environments, supervises and cleans up. Adapters do not
implement provider-specific operations.

`FixtureProvider` receives immutable `FixtureSpec` and `FixtureContext`.
Its operations are validate, provision, await_ready, inspect and destroy.
Provider-specific validators own their settings. The provider returns an
opaque `FixtureHandle` containing resource/ownership identity, not secrets,
and a separate transient `FixtureConnection`. Inspect/destroy use the
original spec/context, so partial creation is reconcilable even before a
handle was saved. All operations are bounded and safely reconcilable;
unknown ownership is a stop, never permission to delete.

| Provider | Scope |
| --- | --- |
| podman-compose | First owned OCI Compose service provider |
| external | First borrowed-service provider |
| podman-container | Later single-container provider |
| process | Later native subprocess provider |
| VM-integrated providers | Future provider-specific lifecycle/networking |

Only the first two have declaration validators in FIXTURE-01. Later
providers add typed settings and conformance tests without changing the
roadmap's logical IDs. Quervant already manages authenticated etcd
subprocesses in its real-service harness; do not replace that topology
with one shared external etcd instance. An `etcd` identifier in examples
is illustrative, not a claim that Quervant's current harness accepts one.

## 5. Lifecycle and stage policy

An owned workflow fixture lives for one Step Attempt. Persist unique
provisioning intent before side effects. Provision from reviewed inputs,
wait for authenticated readiness, qualify workload connectivity, then
admit and launch the workload. Infrastructure preparation failure must
not consume an agent attempt. Keep services available during the agent's
internal test/fix loop. Quiesce workload/process group before teardown on
success, failure, interrupt or timeout. Remove only owned resources
(including volumes/networks); do not destroy a fixture still in use by
a surviving process. Bound every lifecycle operation and preserve evidence
of cleanup failure.

| Stage | Default fixture access |
| --- | --- |
| PLAN / REPLAN | None; non-secret requirement/qualification context |
| CODE / CODE_FIXUP | Fresh instance set for each Step Attempt |
| VERIFY | Independently provisioned fresh instance set |
| PUBLISH / REVIEW / BLOCKER | None |
| WAIT_CI / WAIT_MERGE | None |

Explicit read-only investigative access is deferred. A read-only agent
must not demand a live probe in an intentionally network-restricted
sandbox. For owned fixtures VERIFY never reuses coding service state.
For borrowed external services, establish fresh, isolated test namespaces
and independent verification conditions or refuse; shared mutable state
is not equivalent to fresh owned service state. Harness-owned test
resources remain the harness's cleanup responsibility.

## 6. Workload and sandbox integration

Inject only the declared applicable environment into CODE, CODE_FIXUP
and VERIFY. Keep credentials out of unrelated agents, authentication,
Git/GitHub operations and prompts. Use actual workload-boundary connectivity
probes; successful host readiness is insufficient. With native execution,
host-owned Podman services may use localhost; Codex workspace-write
networking may need explicit operator configuration. Do not automatically
enable unrestricted networking, change approval policy or grant full
filesystem access. Prove permissions before spending a coding attempt.

`SandboxProvider` owns the workload execution boundary and policy;
`FixtureProvider` owns external service lifecycle; `FixtureManager`
coordinates requirements and ownership. Sandbox-specific integration
provides consumer-reachable endpoints and isolated private network access
under the approved policy. No host socket, arbitrary nested Podman,
or cross-workflow access. S07/S08 extend this subsystem rather than
implementing a second manager. Readiness, lifecycle and state recovery
remain uniform across native and sandbox execution.

## 7. Durable evidence and recovery

Journal fixture definitions/provenance, ownership class, instance IDs,
provisioning intent, provider identities, redacted readiness results,
workload binding and cleanup disposition. Pin effective non-secret
configuration to the admitted operation; future TOML edits apply to
future operations, not recorded ownership. Reconcile crash windows
before new side effects, retry safely and never infer ownership from a
name alone. Use the original provider/spec/context for cleanup; missing
runtime, uncertain ownership or surviving workloads fail closed. Preserve
historical attempts, counters, prompt/plan artifacts and CI/review gates.

Fixture preparation errors report PR, intended stage, fixture ID, provider,
phase and redacted cause. For example:

```text
STOP: FIXTURE_NOT_READY
  PR: D04-F
  Step: CODE_FIXUP
  Fixture: rustfs
  Provider: podman-compose
  Reason: Authenticated readiness failed
  No coding attempt was consumed.
  Correct the runtime/configuration and run:
    grind run --conf out/grind.toml
```

The exact recommended continuation must be derived from actual saved
state, preserve relevant CLI options and be runnable. Ordinary
infrastructure preparation failures recover with run when safe; an
already deliberate planning/CI stop still requires the appropriate
explicit resume. Cleanup uncertainty has distinct diagnostics and is
not a successful check. Never use a blocker invocation simply to retry
an unavailable fixture or exhaust the coding budget.

## 8. Standalone CLI and diagnostics

FIXTURE-05 introduces the following commands, also accepting the
usual `--conf` configuration selection:

| Command | Contract |
| --- | --- |
| grind fixtures list | List validated definitions without provisioning |
| grind fixtures check rustfs,etcd | Provision/borrow, qualify, clean up owned disposable probes |
| grind fixtures start rustfs,etcd | Start operator-owned persistent test instances |
| grind fixtures stop rustfs,etcd | Stop only operator-owned instances, never external or active workflow instances |
| grind fixtures status | Inspect provider identities and lifecycle state |

Use the same list grammar and providers. Start/stop of borrowed external
services is refused; check may validate them without managing them.
Persistent operator-owned instances have distinct identities, locks and
journals; they are not implicit inputs to run or VERIFY. To borrow one,
explicitly configure an external definition with qualified isolation.
Multi-fixture failures clean up only newly owned resources where safe;
preserve reconciliation evidence. Do not delete unrelated resources.
FIXTURE-06 adds `grind explain -c fixtures -d` and includes fixtures in
`--all`: redacted definitions, effective requirements, provenance,
saved lifecycle/ownership/failure/cleanup evidence, and recovery hints.
Explain/list must not launch agents, start services or change state.
Status is a live, read-only provider inspection; distinguish saved evidence
from live availability. Never print credential values.

## 9. Delivery and qualification

The separate [fixture roadmap](roadmap/fixtures/ROADMAP.md) is implemented
using native Codegrinder, without requiring fixture-enabled self-hosting.
FIXTURE-01 establishes declarations and contracts; 02 adds lifecycle
and recovery; 03 real providers; 04 execution integration; 05 CLI selection,
persistence and standalone commands; 06 final diagnostics and actual
runtime qualification. Keep execution unavailable until the complete
integration and recovery gates pass. Real tests must fail on missing
required infrastructure rather than skip-success. Exercise native Codex
and Pi, independent VERIFY, actual rootless Podman and authenticated
RustFS, external service borrowing, cancellation/crash windows, collisions,
redaction and fail-closed recovery. Maintain coverage, security scans,
packaging and hosted quality checks. Sandbox roadmap S07/S08 consume
the qualified subsystem and add isolation-specific wiring and tests.
