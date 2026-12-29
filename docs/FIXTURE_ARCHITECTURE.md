# Fixture architecture

**Normative design** for FIXTURE-01 through FIXTURE-08-C (roadmap revision fixtures-r5). See the
[fixture implementation roadmap](roadmap/fixtures/ROADMAP.md).
FIXTURE-01 and FIXTURE-02 establish static declarations, provider-neutral
contracts and durable lifecycle management. Subsequent increments implement
and qualify concrete providers, integration and public admission separately.
Fixture-enabled execution fails closed until FIXTURE-06-C qualifies it. Examples of future CLI behavior are not claims of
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
FIXTURE-05 implements this extension; FIXTURE-01 does not admit it. The
separate operator-approved initial PLAN decomposition policy in Codegrinder
is not a way to remove fixture requirements, change an implemented PR or
bypass ordinary additive amendment checks.

## 3. Declarative configuration

A named `[fixtures.<id>]` table specifies provider, optional
`startup_timeout_seconds` (default 120, integer 1..3600), provider-specific
`settings`, readiness and exports. Unknown fields/types/generators/references
and incomplete definitions fail closed. The loader validates declarations without starting services. Until
FIXTURE-06-C, public run/resume with effective fixture requirements or
nonempty fixture configuration must refuse before execution; intermediate
implementation is exercised through bounded internal tests. No changes for
fixture-free inputs.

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
commit. Static declaration validation is not permission to read mutable
candidate infrastructure or start a service. FIXTURE-03 establishes the
source/pin contract, FIXTURE-03-C compiles the restricted subset and
FIXTURE-03-D/E implement and qualify runtime behavior. Never run arbitrary
candidate-authored host provisioning commands.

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

#### 3.1 Reviewed input and effective topology

**Source authority (FIXTURE-03).** An orchestrator-selected, reviewed base
commit in the trusted repository is the only source for concrete owned
fixture definitions. For ordinary native workflow execution use the exact
already fetched, remotely confirmed base commit selected before admitting
the operation; a branch label, arbitrary caller revision, working-tree
path, modified TOML or candidate file is not proof of source identity.
Standalone operations use the same reviewed base selection. Internal tests
may use isolated local Git repositories with explicit trusted commits;
they must not make that test route a public bypass.

Resolve the configured relative path component by component in that commit's
Git tree. Require ordinary regular blob/tree modes, not symbolic links,
gitlinks/submodules or working-tree traversal. Read bounded exact blob bytes
(maximum 1 MiB for a Compose file), verify object identity and record the
repository identity, full commit, path, blob ID, byte count and SHA-256 of
the bytes. Preserve the bytes in a private immutable content-addressed
snapshot before any runtime effect. On use, revalidate size and digest.
Recover using the original pin and snapshot; do not reread a current
Compose file to reinterpret an old operation. Reject missing or mismatched
identity, untrusted roots, malformed inputs and unavailable snapshots.
Keep ordinary journal records secret-free. A Compose file containing
plaintext credentials is invalid; the reviewed Quervant example's
placeholder defaults are allowed only as never-used interpolation syntax
for explicitly generated values.

**Effective topology contract (FIXTURE-03, compiler in FIXTURE-03-C).**
A versioned, immutable normalized representation identifies the selected
service, digest-pinned image, exact loopback TCP host/container port
bindings, unique owned volume/network/container allocations, allowed
environment keys and non-secret constants, typed generated-secret slots,
healthcheck, security options and restart policy. Record the compiler
contract version and a SHA-256 over canonical UTF-8 JSON (sorted keys,
compact separators, deterministic ordered lists). Pin the compiled
symbolic topology and the per-instance effective non-secret topology
including resolved port/name bindings before provisioning. Represent
secret values solely by typed slot identifiers; do not hash or serialize
actual credentials into ordinary metadata. The provider may consume only
validated pins and allocations; it must compare the actual created
resources/configuration against the same effective topology, including
credential-slot binding verified in memory and without logging values.
Any unsupported topology, substitution, ambiguity or mismatch refuses
admission. Changes to source, compiler version or topology must not
reinterpret old ownership. A provider cannot declare an arbitrary
caller-supplied digest sufficient.

**Restricted Compose subset (FIXTURE-03-C).** Implement a strict,
single-document bounded YAML parser using a reviewed safe parser with
duplicate-key rejection. Reject custom tags, merge keys, aliases/anchors,
extension fields, multiple documents, unknown keys, unsupported scalar
types and unapproved features. If a parsing dependency is introduced,
lock it and qualify packaging and SBOM/security gates. The initial
provider accepts one selected service, one explicit owned named data
volume and a dedicated owned bridge network (the latter is implicit in
the accepted source and explicit in the effective topology). Support only
the following fields and types from the reviewed Compose subset:

- Top level: `services`, `volumes`. Exactly one service matching the
  configured name; named volume declarations must be empty/null or empty
  mappings and must not be external or bind-backed.
- Service: fully qualified or unambiguous registry-resolved image with
  mandatory SHA-256 digest; use an explicit reviewed registry mapping
  for the Quervant `rustfs/rustfs` image (Docker Hub). No mutable tag-only
  pulls, builds, additional services, includes, extends, profiles or
  runtime-selected image substitutions.
- Ports: exact loopback IPv4 short-form TCP mappings
  `127.0.0.1:${VAR:-default}:container-port`, optionally omitting the
  default. Every VAR must be declared in the fixture ports table and used
  once with the corresponding declared target. Allocation is authoritative;
  never use the source default or ambient value. No wildcard or public
  host listeners, duplicate or undeclared bindings.
- Environment: explicit list of unique KEY=VALUE strings or equivalent
  mapping of string values. Allow reviewed non-secret literals; a
  generated credential must occupy an explicit declared generated slot
  (`${VAR}` or `${VAR:-default}` for the same key). No ambient substitution,
  env files, shell evaluation, mixed expressions, secret literals,
  credential fallback or unapproved overrides.
- Volumes: declared owned named data volume mounted at a reviewed absolute
  container path, no arbitrary host paths, devices, external volumes,
  mount propagation, host secrets or runtime sockets.
- Healthcheck: approved exec-form `CMD` with bounded argv, only the reviewed
  in-container HTTP health probe for the initial service; bounded positive
  durations and retry count. Reject CMD-SHELL, arbitrary command/entrypoint
  overrides and external health targets. Use the host-side authenticated
  probe independently; container health is not admission evidence.
- Security and restart: require no-new-privileges and restart disabled.
  Reject privilege, capability escalation, host namespaces, host networking,
  devices, security disabling and all unlisted keys.

Pin the Quervant-compatible test input from
[Quervant's reviewed Compose file](https://github.com/yduchesne/quervant/blob/296014d77e4fdd1d03ca5124cce7d8ee3556090f/tests/rustfs/compose.yaml)
(blob `0f1cc59d582ccbf837e65d52d3b0ce5300949e43`), including its RustFS
`1.0.7@sha256:69bd3c4d8d79b74723bfd68c9fbd9085155d4d4b44a5a136d87502f3075cc68c`
image, two declared loopback port bindings, data volume, environment,
no-new-privileges, exec healthcheck and no restart. Do not fetch this file
dynamically from Quervant in qualification tests: add a reviewed test copy
as part of the provider work, and verify it locally from the selected
trusted commit. The supported subset is deliberately not general Compose
compatibility. New YAML constructs/services require a separate reviewed
extension and qualification.

Compile to a restricted provider-owned topology/structured Podman argv,
not arbitrary `podman-compose` execution. Never hand the original mutable
path, arbitrary Compose commands, shell text or ambient process environment
to a host runtime. This avoids provider-dependent interpretation and broad
Compose teardown semantics while retaining a Compose declaration interface.
Resolve digest/index/platform identity and use the verified image selected
for the executing platform; fail if the actual image cannot be proved to
match the pin. Actual runtime capability/inspection and rootless
qualification belong to FIXTURE-03-D/E, not the read-only compiler.

### External definition

Use this alternative instead of the Compose definition. The operator
supplies a dedicated disposable test-only service. All declared ambient
variables must be present and nonempty at execution; no fallback to an
owned container.

The following legacy example remains valid for the static declaration
parser introduced in FIXTURE-01 and is retained for backward-compatibility
testing. It does **not** qualify a borrowed service for concrete runtime
admission. In particular, the inherited fixed bucket is not proof of
freshness for independent VERIFY.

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

Legacy declarations continue to parse with their original static meaning
and fingerprints, including implicit inherited exports, but concrete
external admission refuses missing isolation policy. The separate
[isolation-qualified target configuration](roadmap/fixtures/EXTERNAL_ISOLATION_TARGET.toml)
is the normative example for FIXTURE-03/03-B, not an input accepted by
the pre-FIXTURE-03 static parser. FIXTURE-03 must implement and test the
target schema while preserving the legacy example and its semantics.
FIXTURE-03-B implements and qualifies the corresponding provider behavior.

#### 3.2 External isolation and readiness

**Isolation modes (FIXTURE-03 contract, FIXTURE-03-B implementation).**
`settings.isolation` is a strict table, with `mode = "s3-bucket"` and
`namespace_export` (one uppercase environment name), or `mode = "probe-only"`
with no additional fields. Missing policy may be parsed for backward
compatibility but is not admitted by the concrete provider.

- S3-bucket mode is the only initial workload-capable borrowed mode.
  Require S3 readiness and explicit exports mapping exactly five distinct
  environment names: one each for the exact readiness endpoint, region,
  access-key and secret-key reference/value, plus the designated namespace
  export mapped to the whole-value `${namespace}` reference. Credential
  references must be declared ambient inputs; forbid implicit export,
  inherited bucket name, duplicate/alternate namespace exports or other
  ambient inputs leaking to the consumer. The operator must provide a
  disposable test-only endpoint/account and authorize the workload to
  create and clean up its own test bucket.
- Allocate a fresh DNS-compatible bucket name per operation/instance using
  collision-resistant manager allocation identity, pinned before probes.
  Never adopt an ambient fixed bucket or reuse a prior coding/VERIFY
  namespace. Verify signed authenticated service readiness and authoritative
  bucket absence before exposing the connection. A valid signed HeadBucket
  response with HTTP 404 for the fresh name, after independently successful
  authenticated readiness, is the initial freshness oracle; success,
  permission errors, redirect, transport error, unsupported semantics or
  uncertain absence refuse admission. A name collision stops or requires
  a new separately journaled allocation; never silently reuse it. The
  application/test harness must actually use this namespace; consumer
  integration must prove that binding. Bucket creation/removal belongs
  to the harness, not the provider. Provider never administers, creates,
  starts, stops or deletes a borrowed service or its resources.
- Probe-only permits bounded HTTP or S3 readiness for a disposable borrowed
  service without asserting mutable-state freshness. It is eligible only
  for explicit standalone check/read-only observation, never CODE,
  CODE_FIXUP, VERIFY or standalone start/stop. No fixture exports are
  admitted to a workload in this mode. Generic HTTP readiness is not
  evidence of application-specific isolation. Other writable external
  service types require a future explicit isolation contract.

Unique bucket freshness on a dedicated service is **test-state isolation**,
not a security boundary between mutually hostile workloads. Do not infer
tenant isolation from generated names or use production/shared mutable
state. Independent VERIFY must establish a new namespace and authenticated
readiness, not merely check that the coding service is reachable. Missing
or changed credentials never silently fall back to a container. Capture
declared ambient values once per admitted operation and keep them transient;
on restart, retain the original non-secret allocation evidence, never
recreate or double-run an interrupted workload from current ambient inputs.

**Readiness (FIXTURE-03-B).** HTTP readiness is a bounded GET to the exact
approved endpoint/health path, with successful 2xx status. S3 readiness
requires both any configured HTTP health request and an independently
successful, signed S3 ListBuckets request (SigV4, exact configured region
and credential pair, successful S3 response with well-formed expected
XML); the initial S3 namespace oracle additionally uses signed HeadBucket.
A healthy endpoint with incorrect S3 credentials is a mandatory negative
control. No TCP-only success, redirects, cross-origin credential forwarding,
proxy inheritance, TLS verification disablement or arbitrary credential
destinations. Restrict to explicit HTTP/HTTPS service endpoints without
embedded credentials, fragment or query and to declared bounded absolute
health paths; verify TLS for HTTPS. Bound connection, read, response size,
retry/backoff and total monotonic deadline. Deterministic protocol tests
must check valid signatures/credential identity rather than just a header
being present, and exercise malformed and oversized replies, non-success,
timeouts and wrong credentials. Real RustFS tests from FIXTURE-03-D must
prove that the selected probe and freshness oracle actually discriminate
health, authentication and occupied namespaces on the pinned provider.
If the runtime cannot prove the contract, stop; do not weaken the oracle.

## 4. Provider abstraction

`FixtureManager` resolves requirements, allocates intent/instance identity,
selects providers, validates inputs, provisions, establishes readiness,
supplies workload environments, supervises and cleans up. Adapters do not
implement provider-specific operations.

`FixtureProvider` receives immutable `FixtureSpec` and `FixtureContext`.
Its lifecycle operations are validate, provision, await_ready, inspect and destroy.
Provider-specific validators own their settings. FIXTURE-03 extends the
immutable context and manager admission contract with original source and
input pins, topology/binding identity, purpose and allocated namespace;
provider-specific validation can prepare an attestation before runtime
mutation. Preserve the existing fake-provider contract where applicable.
The manager verifies and persists exact input/operation associations rather
than letting a provider invent provenance or allocate unrecorded resources. The provider returns an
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
success, failure, interrupt or timeout. Remove only owned resources (including volumes/networks); do not destroy
a fixture still in use by a surviving process. Bound every lifecycle
operation and preserve evidence of cleanup failure.

**Owned runtime and cleanup (FIXTURE-03-D/E).** Require a verified rootless
Podman runtime and exact reviewed topology. Allocate collision-resistant
resource names and ownership identity before side effects; use instance and
operation labels on each resource plus inspected exact IDs, expected names,
resource kind, topology association and original allocation evidence.
Persist intent before creating each resource and reconcile exact identities
if creation succeeded before the handle was saved. Label or name matching
alone is not proof; preexisting/conflicting resources, missing or ambiguous
inspect evidence, changed ownership, runtime errors and surviving workloads
must refuse destructive action. Use an isolated owned network and volume;
bind only allocated loopback ports. Do not rely on a check-then-bind race:
use runtime-enforced allocation and inspect, or handle bind collision as a
bounded provisioning failure with only proven owned cleanup and a new
journaled allocation. Validate before exposing the connection.

After quiescence, stop/remove only the exact proven owned container, then
remove the exact proven network and named volume when no foreign attachment
or owner exists. Reinspect at each destructive boundary; no global deletion,
Compose down -v, broad prune, system reset, forced unrelated removal or
runtime socket exposure. Absence must be proven, not inferred from a failed
inspection. Preserve unknown/partial cleanup as a recoverable refusal;
never fabricate CLEANED. FIXTURE-03-D implements safe lifecycle and normal
failure controls; FIXTURE-03-E adds the full real-runtime crash/foreign-owner
matrix without deferring these safety invariants.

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
For borrowed external services, enforce the S3-bucket policy in section
3.2 and establish fresh isolated test namespaces and independent
verification conditions or refuse; shared mutable state is not equivalent
to fresh owned service state. Probe-only does not qualify VERIFY. Harness-owned test
resources remain the harness's cleanup responsibility.

## 6. Workload and sandbox integration

Inject only the declared applicable environment into CODE, CODE_FIXUP
and VERIFY. Keep credentials out of unrelated agents, authentication,
Git/GitHub operations and prompts. Use actual workload-boundary connectivity
probes; successful host readiness is insufficient. With native execution,
host-owned Podman services may use localhost; Codex workspace-write
networking may need explicit operator configuration. Do not automatically
enable unrestricted networking, change approval policy or grant full
filesystem access. Prove permissions before spending a coding attempt. FIXTURE-04 qualifies
the actual native coding launch boundaries; FIXTURE-04-B qualifies actual
ordered independent VERIFY commands; FIXTURE-04-C closes interruption,
correction and cleanup integration. Deterministic subprocess/adapter tests
must exercise the real environment construction and launch path, not just
mock a successful provider. Actual native Codex workspace-write and Pi
boundary probes are mandatory local qualification using non-secret inputs
and the installed supported CLIs. Use a supported noninteractive probe path
with the same relevant execution policy; do not invent a CLI option or
claim a test double proves native connectivity. Hosted tests use controlled
non-secret process/service harnesses without live model credentials; they
must not assert an unperformed actual CLI qualification. Document the exact
locally executed CLI/version, policy, successful/missing-env/network-denial
observations and limitations in the plan/verification evidence. If no
supported actual boundary can be qualified, return BLOCKED rather than
relaxing the sandbox or spending a coding attempt on a guess.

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
workload binding and cleanup disposition. Pin effective non-secret configuration to the admitted operation; future
TOML edits apply to future operations, not recorded ownership.
FIXTURE-03 introduces an explicit versioned extension to the FIXTURE-02
operation/instance journal schema for reviewed source/input pins and
isolation/allocation/attestation evidence. Retain the old decoder and
identity/ownership invariants for v1 records; no wholesale in-place rewrite,
fabricated source digest or migration based on current Compose files.
Use schema-specific decoding and strict consistency of operation/instance
pins. A legacy record with no concrete-provider source or topology proof
must not be reinterpreted as a new owned-provider operation or grant new
cleanup authority. Existing fake-provider history and safe legacy recovery
remain valid; unknown provenance requires explicit reconciliation before
new effects. Keep source/topology and per-instance allocation receipts
immutable across recovery, including failures before a handle is recorded.
No secret values in ordinary journals, fingerprints, error text or
state diagnostics. Necessary ephemeral credential material is restricted
to private lifecycle storage, not source or process argv, and removed
only when safe after quiescence/recovery. A missing secret cannot justify
adopting a live instance or re-admitting a lost workload. Reconcile crash windows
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

FIXTURE-05-B introduces the following commands, also accepting the
usual `--conf` configuration selection. Only static list/diagnostic
operations are exposed before final qualification; runtime commands are
tested internally until FIXTURE-06-C enables them:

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
FIXTURE-01 establishes declarations and contracts; FIXTURE-02 adds
lifecycle and recovery. The operator-approved fixtures-r3 sequence is:

| PR | Independently reviewable contract |
| --- | --- |
| FIXTURE-03 | Trusted input, isolation and journal contracts; no runtime effects |
| FIXTURE-03-B | Bounded authenticated readiness and external borrowing |
| FIXTURE-03-C | Restricted Compose compiler and pre-effect topology validation |
| FIXTURE-03-D | Rootless owned runtime and mandatory real-service gate |
| FIXTURE-03-E | Real crash recovery and foreign-resource safety |
| FIXTURE-04 | Native coding adapters and connectivity |
| FIXTURE-04-B | Fresh independent VERIFY |
| FIXTURE-04-C | Native workflow interruption/correction recovery |
| FIXTURE-05 | Additive workflow selection and compatible amendments |
| FIXTURE-05-B | Standalone lifecycle commands |
| FIXTURE-06 | Redacted diagnostics and operator documentation |
| FIXTURE-06-B | Complete actual installed-agent end-to-end qualification; public admission stays closed |
| FIXTURE-06-C | Enable and qualify public workflow and standalone runtime admission |

The original acceptance obligations and check transfer are documented in
[the original decomposition record](roadmap/fixtures/DECOMPOSITION.md) and
[the final admission decomposition](roadmap/fixtures/DECOMPOSITION-06-B.md).
Earlier roadmap definitions remain historical: their references to FIXTURE-06-B
as the public admission milestone now refer to FIXTURE-06-C. Standard
local/hosted quality, coverage, security, packaging and diff checks remain
required at every increment. The new `bash scripts/test-fixtures.sh` check
is first implemented and made a required local and hosted quality step in
FIXTURE-03-D, and retained in every subsequent PR. FIXTURE-03 through
03-C qualify their independent contracts with deterministic tests; they
must not claim the real-runtime gate has run or make a placeholder pass.
Real tests from 03-D must fail on missing rootless runtime, unavailable
pinned image, missing/zero mandatory registrations or mandatory skips.
The script and hosted workflow must provision disposable test resources
without production credentials, elevated privileges or a weaker check.
Use only a verified supported runtime version and document exact
prerequisites; never silently skip the real gate.

Exercise native Codex and Pi, independent VERIFY, real rootless Podman and
authenticated RustFS, external borrowing, cancellation/crash windows,
collisions, redaction and fail-closed recovery across the specified
increments. FIXTURE-06-B completes and independently qualifies actual
installed, authenticated Codex and Pi fixture-enabled workflows, each using
its real coding process boundary and fresh independent VERIFY. Separate
boundary probes and controlled test executables cannot substitute for these
mandatory complete workflows. Exercise the existing guarded implementation
through bounded non-public test seams, keeping both public workflow and
standalone runtime admission closed. No user-facing bypass, sandbox policy
relaxation or public activation switch is authorized.

Only after FIXTURE-06-B has merged may FIXTURE-06-C implement public
admission. The operator explicitly authorizes exercising the actual public
entry points on the unpublished candidate during its required qualification.
The admission-enabled candidate itself must satisfy all accumulated gates:
independent host VERIFY before publication and independent review and hosted
CI before merge. Requalify subsequent changes; do not enable admission by
editing a previously verified closed candidate. The closed qualification
PR is a prerequisite, not substitute evidence. Public fixture execution
becomes a supported capability only after the qualified final PR merges;
do not release or advertise it beforehand. Unsupported inputs must still
fail closed without bypass or fallback.
Sandbox roadmap S07/S08 consume the qualified subsystem only after
FIXTURE-06-C merges, and add isolation-specific wiring and tests.

## 10. Resource auditing and recovery after public admission

The [fixtures-r5 amendment](roadmap/fixtures/DECOMPOSITION-07.md) separates
observation, enforcement and recovery. These are planned capabilities.
The qualified FIXTURE-06-C public interfaces and the prerequisites for
sandbox S07/S08 stay unchanged. The audit covers native attempts with or
without fixtures, including services started outside the fixture manager.

### FIXTURE-07 — Private Linux observations

A saved child identity can tell the runner whether that particular process
still exists. A detached client, port forwarder or monitor can survive the
launcher. To find these survivors, compare two bounded observations of
relevant processes belonging to the local account. Qualify the collector
and comparison independently before connecting them to an attempt.

Bind a PID to boot identity and process start ticks. Check for reuse and
races while reading relationships. Keep a safe executable name, parent and
process group where observable, and the relationship to a worktree or check
directory. Record the observation time, coverage and omissions. Distinguish
a resource seen before launch from one first seen later. Confirm removal
only with adequate evidence. A vanished parent cannot prove that its
descendants exited.

Use a versioned private representation with time, record and byte limits.
Report truncation, access failures and uncertain associations explicitly.
Never collect raw command lines, environments, credentials or full runtime
inspection dumps. Keep sensitive details out of ordinary logs. An isolated
PID, path, label, port, name or timestamp cannot establish ownership.

### FIXTURE-07-B — Optional rootless Podman correlation

Join the process observations to bounded, filtered metadata for local
rootless containers, monitors, port helpers, networks and volumes. Preserve
stable runtime identities and the evidence for each link. A newly observed
unlabelled service is relevant even when the manager has no journal for it.
A service present before launch may belong to a separate workflow.

Distinguish an absent optional runtime from a failed or incomplete query.
Ordinary fixture-free work remains possible without Podman. An incomplete
query cannot prove required cleanup. The real runtime gate exercises an
unlabelled disposable service and an unrelated pre-existing control. The
harness verifies cleanup of its own resources on both success and failure.

### FIXTURE-07-C — Durable evidence across attempts

Capture a baseline before launch and compare after teardown for CODE,
CODE_FIXUP and VERIFY, including failure, timeout and handled interruption.
Bind the private observations to the workflow, PR, stage, Step Attempt and
applicable check. Keep concurrent workflows and successive attempts separate.
Preserve immutable attempt journals, the original result, admission counts
and existing fixture recovery decisions.

Under the runner lock, reconcile interrupted capture before the next
workload. Distinguish a crash before launch, a launched workload, teardown
in progress and a missing final observation. Repeated recovery must retain
the same attempt identity. Missing, foreign, corrupt or stale evidence
cannot establish a clean exit. A scan after restart cannot recreate the
original baseline. This increment records evidence without granting any
new permission to proceed or to clean up.

### FIXTURE-07-D — Enforce safety before further work

After the collectors and persistence have qualified, use the evidence to
block unsafe progress on a confirmed surviving workload or unresolved
required cleanup. Apply the same boundary after restart. Keep this
infrastructure decision separate from the original check verdict. Report
all relevant survivors up to the documented limits and identify gaps.

Sections 5 and 7 still govern teardown. Only the existing owner may clean
up its resources after proving quiescence and exact identity. The audit
must never adopt, signal or delete unmanaged, borrowed, standalone,
ambiguous or foreign resources. Keep the audit independent of the
harness that removes its own disposable controls.

Extend the installed native and end-to-end gates with an unlabelled service
started by a coding agent and a detached worker surviving its launcher.
Exercise interruption, restart and unrelated pre-existing resources.
Verify both detection and noninterference on the integrated candidate.

### FIXTURE-08 — Explain the refusal

The first recovery increment depends on FIXTURE-07-D. Keep the current
stop codes and eligibility rules. Report a bounded, redacted reason at the
point of refusal, with the PR, attempt and check when known. Distinguish
active workloads, uncertain identity, mismatched check evidence, worktree
changes, unresolved cleanup and publication conflicts. A port helper
holding the worktree today does not establish why a check timed out.

Give non-destructive next steps with the applicable original options.
Withhold execution recommendations while safety remains unresolved.
Keep ordinary explain and list views free of new live probes. Preserve
the existing coding-failure diagnostics.

### FIXTURE-08-B — Explicit read-only inspection

An operator selects one PR and attempt for a fresh read-only inspection.
Use the qualified collectors to report all relevant conflicts together
within their limits. Show PID, parent, age, safe executable name, worktree
or group relationship and verified container association where available.
Separate saved facts from current observations and mark incomplete results.
Inspection cannot change state, authorize retry, launch agents or perform
cleanup.

For example, a worktree may have a port forwarder plus an independent
timeout wrapper, client and monitor. Clearing one conflict leaves the others.
Distinguish a surviving workload, an unrelated process still using the
worktree, a demonstrably unrelated nonconflicting process and an uncertain
relationship. Exercise partial clearance in the real end-to-end gate.

### FIXTURE-08-C — Revalidate retry under the runner lock

Ordinary run must repeat the live checks even after a clear inspection.
For a legacy `VERIFY_RUNNER_FAILED` with no saved check PID, retain the
existing evidence requirements and inspect relevant worktree and check
directory users. For `VERIFY_CHECK_TIMEOUT`, also validate the recorded
identity and process group. Age alone cannot prove safety. Preserve the
stop for an active or ambiguous workload, a conflicting worktree user
or unresolved required cleanup. A demonstrably unrelated nonconflicting
process must not be treated as the original child.

Once conflicts clear, revalidate the candidate, worktree, journal, check
evidence, plan, coding report, allowed paths, dependencies and publication
identity under the lock. Retain all fixture recovery guards. Start a new
VERIFY attempt at the first check only after the existing admission proofs
succeed. Preserve history and budgets across another interruption. Prove
partial clearance still refuses, full clearance permits a fresh complete
retry, and changed evidence still blocks it. Review and hosted CI remain
mandatory.

### Transition to fixtures-r5

If FIXTURE-07 stopped during initial planning on fixtures-r4, follow the
[decomposition procedure](roadmap/fixtures/DECOMPOSITION-07.md#resume-the-retained-initial-plan).
Keep the original checkout, roadmap path, worktree, snapshots and state.
The manifest covers both groups and requires an untouched FIXTURE-08.
Do not restart or rename the retained PR.

A workflow still at a fully reconciled fixtures-r3 boundary, with no
FIXTURE-07 attempt, can instead [append the reviewed pending PRs](ROADMAP.md#append-prs-between-completed-cycles)
in the original checkout. Finish any unresolved earlier cycle under its
pinned definition first. Ordinary run verifies all prior merges. Neither
path can skip outstanding work or authorize a new implementation without
a READY plan.
