# Configuring Codegrinder

Codegrinder's `grind` CLI executes a PR roadmap. You can configure its plan/code/review/blocker models, roadmap and authoring-guide files, and operational logging in a TOML file called `grind.toml`. A TOML file is a human-readable text file with named tables such as `[steps.plan]` and `key = value` entries. The repository includes a copyable [example](../grind.toml.example).

## Quick start

From **the target Git checkout**, run `grind init` to seed a default
`grind.toml`, a project-local planning authoring guide and supplemental
prompt templates, then edit the roadmap, provider and model settings. The initializer uses installed
package resources; a Codegrinder source checkout is not required.
The [repository example](../grind.toml.example) mirrors the canonical
packaged template.

```bash
grind init
# Edit grind.toml and create/select the roadmap; customize the guide if needed.
grind explain
# Run ONLY after verifying paths, exact models, GitHub access and required CI:
grind run
```

Follow [Getting started](GETTING_STARTED.md) for complete, copy/pasteable
roadmap and `grind.toml` creation examples, including a real CI-check gate.
See [Installation](INSTALLATION.md#external-cli-installation-and-authentication)
for Codex, Pi and GitHub authentication, and
[Troubleshooting](TROUBLESHOOTING.md) for errors.

`grind explain` defaults to a compact workflow overview but **does not** invoke
agents, contact GitHub, change the worktree, or write logs/checkpoints.
See [Diagnostics](DIAGNOSTICS.md) for category selection and detail options.
`grind run` requires a valid roadmap configured in TOML or supplied as a
CLI flag. The authoring guide is discovered automatically unless an explicit
path is selected. Execution initiates real agent and GitHub actions.

## Fixture declarations and workflow selection (FIXTURE-02 through FIXTURE-06)

Named `[fixtures.<id>]` definitions and optional roadmap `### Fixtures`
requirements have strict static validation. FIXTURE-02 adds an internal
fixture registry, private lifecycle journal, preparation/session manager and
crash-recovery coordinator. FIXTURE-03 adds internal trusted Git-source pins,
immutable content snapshots, versioned topology/binding attestations and typed
external isolation admission. FIXTURE-03-B adds the internal concrete
external provider and bounded authenticated protocol probes. FIXTURE-03-C
adds the restricted Compose compiler and pre-effect topology/binding
attestation. FIXTURE-03-D adds the internal rootless owned provider and the
mandatory real-runtime gate. FIXTURE-03-E qualifies crash recovery and
foreign-resource safety. FIXTURE-04 adds an internal-only native coding
boundary: an explicitly injected runtime may prepare one fresh fixture set per
`CODE`/`CODE_FIXUP` Step Attempt, qualify the selected Codex or Pi CLI, deliver
only validated exports to that child and clean up after proven process exit.
FIXTURE-05 adds the `--fixtures IDS` option to both `grind run` and
`grind resume` (including eligible `resume --ci` and `resume --reconcile-base`).
It accepts one comma-separated list of exact fixture IDs, trims surrounding
whitespace, rejects empty elements, malformed or duplicate-supplied flags and
reserved/invalid IDs, and stably deduplicates exact IDs. The effective
selection is the stable unique union of the currently pinned roadmap
`### Fixtures` order, previously admitted CLI additions for that PR Cycle in
first-seen order, and additions supplied by the current invocation. Selection
never subtracts a roadmap requirement, is persisted under the PR entry before
`_begin_attempt` or any fixture/provider effect, and is copied into each newly
admitted attempt's immutable list. A later invocation without `--fixtures`
retains previously admitted additions for the unfinished PR Cycle; additions do
not transfer to another PR Cycle or a forced replacement cycle. Explicit
stopped PLAN/REPLAN resume may atomically add ordered suffix fixture
requirements to the active roadmap PR, with or without appended allowed paths;
removal, reordering, insertion before an existing ID and earlier/started PR
changes remain refused. FIXTURE-06-C wires public `run` and every eligible
`resume` form (including `--ci` and `--reconcile-base`) to the fixed production
fixture assembly: only the existing `podman-compose` and `external` concrete
providers, v2-only provider admission, a state-bound `FixtureManager` and
`FixtureRuntime` using the existing trusted-source and ambient defaults. The
runtime is constructed only after strict configuration, roadmap and selection
validation; construction itself reads no ambient fixture input, acquires no
lock, alters no state and invokes no provider. Existing selection admission,
coding/VERIFY boundaries and recovery enforce definitions, providers, stages,
export collisions, trusted provenance, ownership and cleanup. Fixture-free
work keeps its ordinary path even when unused fixture declarations are
configured, and invokes no provider. Direct internal callers that supply no
runtime still receive `FIXTURE_EXECUTION_UNAVAILABLE`. The
[fixture architecture](FIXTURE_ARCHITECTURE.md) contains validated Compose and
external RustFS examples, provider contracts and selection semantics.

PLAN and REPLAN prompts include an authoritative validated block, appended
after supplemental templates, listing the separately ordered roadmap
requirements, admitted CLI additions and effective requirements (or explicit
`none`) plus the current PR, stage and admitted attempt. It is read-only
requirement context: planning receives no fixture exports or live access, and
supplemental instructions cannot redefine the admitted selection. Contradictory
or unjournaled nonempty selection evidence stops with
`FIXTURE_SELECTION_INVALID` before prompt persistence or planner launch; other
steps do not receive this block.

FIXTURE-06 adds the read-only `grind explain -c fixtures` diagnostic category.
The normal view reports validated declaration count, current roadmap
requirement availability, saved workflow fixture journal status, recorded
operation/instance counts, anomalies and truncation; `-d` adds allowlisted
declaration fields, distinct current versus saved PR selection facts, recorded
operation/instance phases, ownership, finite cleanup dispositions, safe error
codes and validated provenance fingerprints. It reads only local declarations,
parsed roadmap requirements, saved state selection and the bounded private
`fixtures/operations` and `fixtures/instances` records under the workflow state
root. It never reads `fixtures/private`, provider snapshots, receipts, logs,
prompts or raw check output, never follows symlinks, and never constructs a
provider, probes a service, acquires a lock, invokes an agent, contacts GitHub
or writes journal/state evidence. Its summaries distinguish current
declarations, current roadmap requirements, saved PR-cycle selection, recorded
attempt/operation evidence and saved phases; `READY`/`CLEANED` saved records
are historical, not live observation or cleanup authority. An absent workflow
state or a wholly uninitialized fixture journal is shown as `N/A` without a
fixture warning only when no independently validated recorded operation lacks
saved attempt evidence; a validated operation whose PR has absent state, no
saved PR entry, or absent/null execution has an `UNCERTAIN` association and a
manual reconciliation warning. A partial journal with one missing required
subdirectory, or malformed, displaced, duplicate, mixed-schema, oversized or
over-limit evidence, is shown as `INVALID`/`UNCERTAIN`/`TRUNCATED` with a manual
reconciliation warning. A record changing between reads is reported `UNCERTAIN` rather than
an atomic snapshot. Diagnostic output never renders credentials, ambient environment
values, literal configuration values, source paths, handle internals, namespace
values, host ports, process identity or raw error text. The `--all` selection
includes one fixtures section after state. Use `grind fixtures list` for the
static sorted ID/provider list; public `fixtures check`, `start`, `stop` and
`status` dispatch through the shared standalone controller described below.

The reviewed fixture contract is deliberately narrow: the owned provider
supports only the reviewed restricted Compose subset compiled from the
digest-pinned RustFS image input
`docker.io/rustfs/rustfs@sha256:69bd3c4d8d79b74723bfd68c9fbd9085155d4d4b44a5a136d87502f3075cc68c`.
Borrowed `external` definitions support only `s3-bucket` isolation (with exact
readiness/export pins and a dedicated disposable endpoint/tenant namespace) or
read-only `probe-only` observation with no workload exports; `probe-only` is
never admitted to `CODE`, `CODE_FIXUP`, `VERIFY` or any workload. A dedicated
disposable endpoint and credentials are required for `s3-bucket` work; native
coding/VERIFY workloads also require approved host/workspace-write network
connectivity to the provisioned or borrowed loopback/service endpoint. These
contracts do not provide an OS-level sandbox or arbitrary network isolation,
and a fixture set is never implicitly reused across VERIFY or later attempts:
each fixture-requiring Step Attempt must validate and prepare its own fresh
operation/instances (or isolated borrowed namespace). The external Quervant
pilot has not been performed; the documented Quervant configuration is a
target example, not qualification evidence. Public fixture admission is
available on this FIXTURE-06-C candidate after validation and becomes a
supported capability only after independent host VERIFY, review, hosted CI and
the qualified merge; S07/S08 integration remains pending that merge.

External definitions may include a strict `settings.isolation` table:

```toml
[fixtures.rustfs.settings]
environment = [
    "QUERVANT_RUSTFS_ENDPOINT",
    "QUERVANT_RUSTFS_REGION",
    "QUERVANT_RUSTFS_ACCESS_KEY",
    "QUERVANT_RUSTFS_SECRET_KEY",
]
isolation = { mode = "s3-bucket", namespace_export = "QUERVANT_RUSTFS_BUCKET" }
```

The complete target example is
[docs/roadmap/fixtures/EXTERNAL_ISOLATION_TARGET.toml](roadmap/fixtures/EXTERNAL_ISOLATION_TARGET.toml).
`s3-bucket` requires S3 readiness and exactly five explicit exports: the exact
readiness endpoint, region, access-key and secret-key values, plus the one
declared namespace export mapped to the whole value `${namespace}`. Credential
and endpoint values must reference declared ambient inputs; inherited bucket
inputs, extra ambient inputs or alternate namespace mappings are rejected.
`probe-only` has no exports or namespace and is not eligible for `CODE`,
`CODE_FIXUP`, `VERIFY` or a workload. Declarations without `isolation` retain
their legacy static shape and implicit external exports, but concrete v2
external admission refuses them before any provider callback.

FIXTURE-03-B supplies the internal concrete external provider used by the
lifecycle seam. For an `s3-bucket` operation it reads every distinct name in
the declared `settings.environment` union exactly once, from an explicitly
supplied ambient mapping or the current process environment, and requires a
plain nonempty string. Those values are resolved against the manager-pinned
namespace and remain transient; they never enter the journal, diagnostics,
rendered records or errors. The provider performs an optional bounded HTTP
health GET, an authenticated SigV4 ListBuckets request with well-formed
response validation, and a signed HeadBucket request that must receive exactly
404 for the fresh `cg-<instance>` namespace. It returns exactly the five
declared exports only after those checks succeed and the manager confirms their
exact values. Wrong credentials, redirects, malformed or oversized responses,
an occupied, forbidden or uncertain namespace, a missing or altered export and
an expired deadline all refuse admission with fixed redacted evidence. The
provider never creates, starts, stops, deletes or otherwise administers the
borrowed service or a bucket. Recovery releases only local scratch; it does not
re-read ambient input, re-probe or recreate a connection or workload.

FIXTURE-03-D supplies the internal owned `podman-compose` provider for the
reviewed RustFS declaration, and FIXTURE-03-E qualifies its crash recovery and
foreign-resource boundaries. It recompiles the manager-pinned trusted source
and binding before any effect, requires a rootless Podman 4.9.3 runtime and the
exact digest-pinned image, generates disposable credentials into one private
env file, explicitly requests private IPC for the owned container, and records
secret-free resource receipts. New provisions write a v2 private receipt with
one pending creation intent before each volume, network and container create;
the intent records the exact allocated name and a fresh correlation token that
is also passed as a Codegrinder label. Only after the real create, exact
acknowledgement and typed inspection are proved is the exact resource ID
persisted and the pending intent cleared. A v1 receipt remains readable only
for its already saved exact resource IDs and never authorizes adopting a
missing ID. The provider never runs `podman-compose`, never uses a shell or a
broad deletion command, and refuses uncertain ownership instead of inferring
it from a name. Readiness uses the existing bounded HTTP health probe followed
by authenticated ListBuckets and signed HeadBucket absence. Removal re-proves
the pending or saved identity, persists any newly inspected ID before a
destructive call, re-inspects at each boundary, and proceeds in container,
network, volume order. Recovery refuses deletion when the token, labels, ID,
name, kind, image, mount, topology, attachments or consumers are ambiguous, or
when the admitted workload has not been observed to exit.

The corresponding mandatory real-runtime gate is:

```bash
bash scripts/test-fixtures.sh
```

It verifies the native non-root rootless runtime and pinned local image, then
runs only `tests/test_fixture_runtime.py` with a gate plugin that requires every
listed case to be collected and pass without skip or xfail. Missing
prerequisites, an unavailable image and mandatory skips are failures, never
successful qualifications. Exact host prerequisites and limits are documented
in [Installation](INSTALLATION.md#fixture-runtime-qualification).

Public `run`/`resume` use this qualified implementation with the fixed
production assembly built by FIXTURE-06-C; probe-only remains a direct
standalone observation mode rather than workflow admission, and unsupported
provider, stage, provenance, isolation, export or ownership inputs fail closed
without fallback. Never store credential values in TOML or pass them on command
lines; transient fixture connection environments are not configuration.
Standalone operator fixture ownership is separate from workflow Step Attempts:
standalone records cannot prove workflow ownership, workspace fixture
verification never consumes standalone records, and an operator-owned
standalone instance is not an implicit VERIFY fixture or reusable workflow
fixture. Public standalone status is the explicit live inspection path and
renders validated purpose, operation/instance saved phase, ownership, finite
cleanup disposition, safe error code and live status.

### Standalone operator fixture commands (FIXTURE-05-B)

FIXTURE-05-B implements the explicit standalone lifecycle contract for
operator-owned test services, separate from workflow Step Attempts. The
commands accept the global or one leaf-level `--conf`, reject duplicate
`--conf` exactly as other commands do, use one required comma-separated ID
list for `check`, `start` and `stop`, trim separator-adjacent whitespace,
deduplicate exact IDs in first-seen order and reject empty/invalid/undeclared
IDs before effects:

```bash
grind fixtures list
grind fixtures check rustfs
grind fixtures start rustfs
grind fixtures stop rustfs
grind fixtures status
```

`grind fixtures list` prints validated IDs and providers in sorted ID order
without creating state, acquiring a lock, contacting a provider or accessing a
Git remote. FIXTURE-06-C routes public `check`, `start`, `stop` and `status`
through the existing `StandaloneFixtureController` and its allowlisted
rendering/error path, retaining the duplicate `--conf` check and exact
`normalize_cli_selection` grammar before mutating commands. `list`, `check` and
`start` require current TOML to be valid; `check` and `start` also confirm the
configured roadmap `base-branch` and trusted source before effects. `stop` and
`status` accept an optional `--conf` syntactically for safe recovery guidance
but do not load or validate current TOML, including an implicit default file;
they use the repo-wide `standalone_state_directory(repo)` and derive authority
solely from validated saved journal records, so an edited, malformed or absent
current configuration or roadmap cannot authorize cleanup or reinterpret a
saved operation. Malformed selection or configuration on admission commands
fails before ambient reads, provider calls or a new operation, and recovery
commands still refuse missing, unsafe, ambiguous, foreign or uncertain saved
evidence. There is no environment-variable bypass.

The standalone journal is separate from every workflow state directory. Its
root is derived from the canonical Git common directory under
`${XDG_STATE_HOME:-$HOME/.local/state}/codegrinder/standalone/<first 20 hex of
SHA-256 of that canonical path>`, so all worktrees of one repository address
one operator journal. Mutating calls require a distinct `runner.lock` lease in
that root; `list` and internal `status` never create or acquire it. Records use
the strict `codegrinder.fixture.standalone/1` schema with exact fields and
reject extra fields, v1/workflow records, reordered or missing instances,
duplicate IDs/ports/resource names and displaced/symlink evidence.

`check` selects the trusted local base through `select_trusted_base` using the
configured roadmap `base-branch`, validates declarations and export collisions
and pins the selection before the first effect. Owned checks provision,
authenticate and always transition to cleanup before success. External checks
accept only the declared `s3-bucket` or `probe-only` isolation policy, capture
ambient inputs once, perform bounded health/authentication probes and never
destroy the service, create a bucket or expose exports to a workload. `start`
accepts only owned definitions, refuses a selected ID with an active or
unresolved standalone start before creating new resources and commits `READY`
only after the complete batch is authenticated; a committed start survives
restart and is never automatically cleaned up. `stop` resolves each ID to
exactly one active operator-owned start, permits a subset of a multi-fixture
batch, records per-instance cleanup intent before destroy, keeps the batch
`READY` while another member is active and marks it `CLEANED` only after all
instances prove absence. `status` is read-only and shows saved phase separately
from live `ABSENT`/`READY`/`UNKNOWN`; external inspection remains `UNKNOWN`.
Current TOML edits affect only future check/start operations; stop, status and
recovery use saved pins and never load current TOML, even when it is edited,
malformed or absent. New standalone receipts use version 3 with purpose/ownership fields
and exact purpose/ownership labels; workflow v1/v2 receipts and labels remain
readable and operator ownership never accepts a workflow receipt or label
alone.

### Native coding boundary (FIXTURE-04 and FIXTURE-06-C)

For public `run`/`resume` the CLI supplies the fixed production `FixtureRuntime`;
direct internal callers may inject an explicit runtime, while callers supplying
none still fail closed with `FIXTURE_EXECUTION_UNAVAILABLE`. A
fixture-requiring `CODE` or `CODE_FIXUP` attempt uses the
existing roadmap `### Fixtures` order and the configured fixture definitions.
Before any provider effect it proves the local fetched `origin/<base-branch>`
commit equals the remotely confirmed base ref and is a full commit object in
the trusted repository. The candidate worktree, branch label and candidate
Compose bytes are never source authority. Each attempt gets a distinct fixture
operation keyed by its existing Step Attempt ID and fresh instance identities.

Declared export names are validated before provisioning. Duplicate names,
missing definitions, reserved process/runtime names and ambient collisions are
refused. Reserved names include `PATH`, `HOME`, `SHELL`, `TMPDIR`, `XDG_*`,
`GIT_*`, `GH_*`, `PYTHON*`, `UV_*`, `CODEX_*`, `PI_*`, `LD_*`, `DYLD_*`,
standard proxy variables, the two internal
`CODEGRINDER_FIXTURE_PROBE_*` controls and the controller-owned
`CODEGRINDER_CHECK_ARTIFACT_DIR` variable, which is forbidden as a fixture
declaration export before provisioning. One narrow exception exists for a validated
`external` declaration that explicitly names the same ambient input: the
returned export must be byte-for-byte equal to the captured input. The
allocated namespace never takes this exception.

The selected native CLI must first pass a bounded, non-secret probe through the
same Codex `workspace-write` or Pi JSON launch policy. The probe receives a
random marker and the validated consumer health URL, but no fixture credential
exports. Host readiness alone does not admit coding. The probe must show one
paired structured tool execution of the exact controlled command, a successful
exit and the exact marker/HTTP-200 result line, followed by that same single
line (no Markdown fence or extra prose) in the final assistant text. Codex
pairs command start/completion item IDs; Pi pairs `toolCallId` for a `bash`
start/end. Any subagent tool event is refused, never treated as root
qualification evidence. Redirects, altered or extra commands,
missing/duplicate IDs, failed tools, early or prose-only tokens and malformed
or oversized JSONL are refused. Stdout and stderr are byte-bounded while they
are captured, before JSONL parsing. The native probe runs in a private process
group; a timeout or returned CLI is classified cleanly only after the group is
proven absent. A live or unknown
probe descendant retains `UNCERTAIN` evidence and prevents cleanup or ordinary
retry. The saved worktree baseline must also remain unchanged immediately
before admission. Only then does the engine admit the
code budget once and launch the coding child with a detached copy of the parent
environment plus the exact validated exports. Planning, review, blocker,
hosted waits, authentication, Git/GitHub helpers and fixture-free coding
receive no fixture environment.

A safely cleaned pre-admission preparation or qualification failure leaves the
code attempt counter unchanged. The failed attempt journal is preserved. A
later ordinary locked run may create a new Step Attempt only when the fixture
operation is `CLEANED`, there is no coding admission, result or process, and
the worktree baseline is unchanged. Changed definitions, uncertain cleanup,
launch uncertainty and published work never use that retry path.

Production probe execution keeps its exact command, environment, limits,
cleanup and failure oracle. Only a private, inactive-by-default test observation
seam in the native probe module emits bounded in-memory facts to the host-only
qualification test; raw output is never added to `FixtureProbeFailure`.

### Fixture-aware VERIFY boundary (FIXTURE-04-B and FIXTURE-06-C)

Using the same injected or fixed production runtime, a fixture-requiring
`VERIFY` attempt uses the pinned PR `### Fixtures` order and the configured
definitions. It creates a distinct fixture operation keyed by the VERIFY Step
Attempt ID and fresh instances or an isolated borrowed namespace; it never
reuses the coding operation or its connection values. The trusted base,
export-name, ambient-collision and external-isolation rules are identical to
the coding boundary. A fixture declaration cannot export the controller-owned
`CODEGRINDER_CHECK_ARTIFACT_DIR`; that declaration is refused before any
provider effect.

The existing bounded health probe runs once per validated consumer health URL
with a fresh marker and a probe environment stripped of fixture exports,
declared external credential inputs and any inherited
`CODEGRINDER_CHECK_ARTIFACT_DIR`. The admitted check child receives only the
validated exports through its detached environment; its own base environment
also omits that inherited variable, and a fixture probe or worker base never
inherits it. It is assigned only to each admitted VERIFY check. New attempts use internal manifest version
2, containing commands, indexes, execution scope and artifact paths, not fixture
values. Before each v2 check launch the worker creates the deterministic private
`check-N-artifacts` directory, overrides `CODEGRINDER_CHECK_ARTIFACT_DIR` only
for that check subprocess, and validates its optional `result.json` through the
shared check-artifact protocol. Completed check metadata records the validated
`artifact_dir`, `check_protocol` report and digest alongside the bounded output.
The parent independently recomputes the path, protocol and digest after child
quiescence and rejects missing, changed, mismatched or unsafe evidence. A valid
report may refine classification but never makes a nonzero exit pass; invalid
zero-exit evidence is `UNKNOWN` and stops. Older v1 fixture manifests remain
readable for historical evidence without rewriting those files; new attempts
write v2. Checks run under `bash -lc` in roadmap order with the existing
`command-timeout-seconds` value and authentication-health cadence. Negative
checks retain their existing continuation and feedback behavior; runner,
environment and unclassified failures stop the sequence and fail VERIFY. A
create failure prevents that check launch and fails the attempt. Fixture values
are redacted from retained stdout, stderr, findings, logs and journals, and are
never written to the child manifest.

A cleanup or process-exit uncertainty fails VERIFY without publication and
retains the operation for reconciliation. A later attempt uses a new Step
Attempt and does not replay partial artifacts. A PR with no fixture requirement
continues to use the direct VERIFY loop with unchanged command order, output,
classifications and coverage floor. No new TOML key is introduced.

### Workflow fixture recovery (FIXTURE-04-C and FIXTURE-06-C)

FIXTURE-06-C exposes the existing recovery contract through public `run`/every
eligible `resume` form; no new TOML key is introduced. The existing journal,
process-identity, attempt-budget and check-artifact contracts govern
interruption and correction recovery for `CODE`, `CODE_FIXUP` and `VERIFY`.
Current TOML or candidate Compose bytes are never used to reinterpret an old
operation: recovery validates the original pinned fixture spec, source commit,
snapshot, topology/allocation and instance records, and refuses missing or
conflicting pins instead of adopting current inputs.

Recovery runs under the existing single-runner lock and correlates every v2
workflow operation to its exact Step Attempt before failed-stage retry,
correction admission, same-stage recovery or any provider effect. A `READY`
operation may clean without launching a workload; a `LAUNCHING` operation binds
only an exact authoritative `LAUNCHED` attempt process identity with agreeing
audit and fixture pins, and persists that binding before cleanup. `ACTIVE`,
`QUIESCING` and `CLEANUP_PENDING` clean only from the saved original identity
after it is proven `EXITED`; live or unknown process identity and untrusted
ownership stop recovery. Borrowed services are released locally and never
destroyed.

A cleaned pre-admission coding failure retries without consuming a code slot;
an admitted but unlaunched attempt keeps its spent slot and any future coding
uses a new Step Attempt and normal budget check. Fixture cleanup is required
before a valid coding report may advance to VERIFY or a VERIFY result may
transition to PUBLISH/REPLAN. VERIFY persists a secret-free pending result with
artifact digests before cleanup and revalidates it after restart, finalizing
once; a child that ran without complete valid result proof is never replayed
or published. A prelaunch VERIFY failure with proven `CLEANED` resources may
create a new VERIFY attempt and a fresh fixture operation. Credentials remain
only in transient child environments and never enter workflow state, prompts,
unrelated stages, logs, feedback or retained diagnostics.

## Project initialization

```bash
grind init
grind init --dir /path/to/project
```

`--dir` defaults to the invocation CWD. Relative paths are relative to CWD,
and absolute paths and `~` expansion are supported. Missing target
directories are created. The command does not change your shell's CWD.

The initializer uses the packaged `codegrinder/grind.toml.example` as its
canonical configuration seed, mirrored by the repository example. All
default model, attempt, prompt, logging and authentication settings are
explicit; the project-specific roadmap and guide path tables are commented
out. The two sample files are verified to be identical by tests.

The packaged `pr_planning_authoring_guide.md` and all supported packaged
`*.prompt.txt` files are copied into `.codegrinder/prompts/`, with exact
relative directories, filenames and bytes. Empty or unsupported template directories are not copied. Existing
regular files are preserved, including customized authoring guides,
custom prompts and existing TOML.
Commit the nonsecret `grind.toml` and `.codegrinder/` directory with the
project's roadmap. The local guide and supplemental templates deliberately
override packaged defaults; they are versioned project inputs, not
generated runtime state. Remove any obsolete blanket ignore rule for
`.codegrinder/`. Keep credentials out of these files and keep generated
workflow state, worktrees and logs in the external state directory.
Initialization does not parse, merge or repair an existing configuration.
Even if it specifies an alternate prompt directory, initialization always
seeds the default project-local directory. An explicit `--conf` is not
accepted with `init`; use `--dir` to choose the target instead.

The command preflights managed destination paths, refuses conflicting
file types and symlink components, and publishes each new file atomically
without overwriting any file. New directories and files use private
permissions (0700/0600, subject to umask). A successful repeat is a no-op
unless packaged guide or template files are missing. An interruption or I/O error
may leave already-completed files; rerunning is safe after correcting the
cause. Initialization does not invoke external CLIs, require Git, acquire
a workflow lock, or create workflow state. Run it before starting a
workflow. If initialization creates a new TOML during an existing
workflow, validate its settings before the next run; previously admitted
attempts and roadmap/guide integrity are unchanged.

## Complete TOML structure

```toml
# Paths are relative to your current working directory, NOT this file.
[plan.roadmap]
path = "docs/ROADMAP.v2.md"

[plan.guide]
path = "docs/DETAILED_PR_PLAN_AUTHORING_GUIDE.md"

[prompts]
directory = ".codegrinder/prompts"
lookup = "first"

[steps.plan]
adapter = "codex"
model = "gpt-6-sol"
reasoning_effort = "high"
max_attempts = 3

[steps.code]
adapter = "pi"
provider = "deepseek"
model = "deepseek-flash"
reasoning_effort = "high"
max_attempts = 3

# Optional: insert [[steps.code.overrides]] here to escalate to Codex
# from coding attempt 2. See the "Attempt routing" section below.

[steps.review]
adapter = "codex"
model = "gpt-6-sol"
reasoning_effort = "high"
max_attempts = 3

[logging]
level = "INFO"
max_bytes = 10485760
backup_count = 5
stdout = true
files = true
# directory = "/tmp/codegrinder/my-project"
```

This is the structure currently accepted by `config.py`. Sections may be omitted if their values have built-in defaults; the roadmap has no built-in path default; the authoring guide uses automatic lookup unless explicitly selected. You may put `grind.toml` outside the repository and point to it with `--conf`.

### Tables and values

| TOML key | Meaning | Default / rules |
| --- | --- | --- |
| `[plan.roadmap].path` | Versioned Markdown PR roadmap | No default; required by `run` unless `-r` is supplied |
| `[plan.guide].path` | Optional exclusive detailed PR plan authoring guide | Automatic guide lookup when omitted; `-g` overrides this path |
| `[prompts].directory` | Primary supplemental template root, relative to invocation CWD or absolute | `.codegrinder/prompts` |
| `[prompts].lookup` | Search strategy across prompt roots | `first` (default) or `cumulative` |
| `[steps.plan].adapter` | Planning harness | `codex` only |
| `[steps.plan].model` | Exact planning model ID passed to Codex | `gpt-6-sol` |
| `[steps.plan].reasoning_effort` | Codex reasoning effort | `high`; one of `low`, `medium`, `high`, `xhigh` |
| `[steps.plan].max_attempts` | Maximum total initial + corrective planning agent invocations per PR Cycle | `3`; integer 1–100 |
| `[steps.code].max_attempts` | Maximum total initial + corrective coding agent invocations per PR Cycle | `3`; integer 1–100 |
| `[steps.review].max_attempts` | Maximum total independent review agent invocations per PR Cycle | `3`; integer 1–100 |
| `[steps.code].adapter` | Coding harness | `pi` (default) or `codex`; Codex coding uses `workspace-write` |
| `[steps.code].provider` | Provider ID passed to Pi | `deepseek` for Pi; **not allowed for Codex** |
| `[steps.code].model` | Exact coding model ID | `deepseek-flash` |
| `[steps.code].reasoning_effort` | Coding reasoning effort | `high`; Pi supports `off`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max`; Codex supports `low`, `medium`, `high`, `xhigh` |
| `[steps.review].adapter` | Independent review harness | `codex` only |
| `[steps.review].model` | Exact reviewing model ID | `gpt-6-sol` |
| `[steps.review].reasoning_effort` | Codex reviewing effort | `high`; same choices as planning |
| `[steps.blocker].adapter`, `.model`, `.reasoning_effort` | Read-only blocker handler | Inherit effective plan settings when omitted |
| `[steps.blocker].max_attempts` | Independent handler invocation budget | Inherit plan limit; integer 1–100 |
| `[workflow.preflight].timeout_seconds` | Total authentication and model readiness probe deadline, also capped by the roadmap command timeout | 90; integer 1–86400 |
| `[workflow.preflight.backoff]` | Optional independent transient preflight retry policy for all agent stages | Inherit `steps.code.backoff` if omitted |
| `[[steps.<step>.overrides]]` | Complete adapter configuration applied from a specified attempt | Optional array of tables on `plan`, `code`, `review`, `blocker` |
| `from_attempt` | First **one-based** attempt using that override | Integer from `1` to that step's `max_attempts`; entries strictly increasing |
| `[logging].level` | Operational log severity threshold | `INFO` |
| `[logging].max_bytes` | Size of each rotating log file | `10485760` (10 MiB) |
| `[logging].backup_count` | Number of rotated backups per log | `5` |
| `[logging].stdout` | Emit operational logs to stdout | `true` |
| `[logging].files` | Emit rotating operational log files | `true` |
| `[logging].directory` | Optional **log** root, with `_run/` and `<PR-ID>/` children | By default, workflow state directory's `logs/` |

Both `logging.stdout` and `logging.files` can be enabled at once; disabling both is rejected. Validated review and hosted-CI finding summaries are INFO-level events routed to these same destinations; the per-finding description is capped at 80 characters while the complete finding remains in the private state artifacts. The directory setting changes **logs only**, not the persistent workflow checkpoint or attempt journal. Avoid storing credentials in the TOML file; configure agent authentication in Codex and Pi themselves. Model IDs are passed exactly to the harnesses and preflight-checked; Codegrinder does not auto-substitute another model.

## Adapter-specific settings and accepted values

Codegrinder validates each setting **for the selected adapter**, both
in a base `[steps.<step>]` table and in each conditional
`[[steps.<step>.overrides]]` table. **`provider` is Pi-only. It is
invalid for Codex**, even in a coding override.

| Setting | Codex adapter | Pi adapter |
| --- | --- | --- |
| `adapter` | `"codex"`: valid for `plan`, `code`, `review`, `blocker` | `"pi"`: valid for `code` **only** |
| `provider` | **Forbidden: omit this key entirely** | Required for a complete Pi override; an exact Pi provider ID such as `"deepseek"` |
| `model` | Required in a complete override, e.g. `"gpt-6-sol"` | Required in a complete override, e.g. `"deepseek-flash"` |
| `reasoning_effort` | **`"low"`, `"medium"`, `"high"`, `"xhigh"`** | **`"off"`, `"minimal"`, `"low"`, `"medium"`, `"high"`, `"xhigh"`, `"max"`** |
| Native CLI option | Codex `-c model_reasoning_effort=<value>` | Pi `--thinking <value>`; Codegrinder TOML still uses `reasoning_effort` |

These are the **exact, case-sensitive constants accepted by the
current Codegrinder adapters**. For example, `"extra-high"` is
**not** a valid spelling; use `"xhigh"`. `"max"` is accepted by the
Pi adapter but **not** by Codegrinder's Codex adapter.

**Per-model compatibility:** a particular model or provider can
support a smaller subset of its adapter's values. Codegrinder
does **not** maintain an exhaustive, constantly changing
model-by-model capability matrix. It validates the listed
adapter-level values and preflights the *selected* model/effort at
runtime; incompatible pairings stop without automatic substitution.
Consult the [OpenAI reasoning guide](https://developers.openai.com/api/docs/guides/reasoning),
the [Pi model/thinking settings](https://docs.pi.dev/latest/settings),
or the installed CLI's model catalog for the **exact model** in
use. A valid TOML value does not guarantee a particular model
implements it.

Provider and model names are **not fixed enumerations**. The names
in the examples are illustrative; the external CLI must actually
support and authorize the chosen provider and model.

The two valid **alternative** coding configurations are:

```toml
# Pi coding: provider is required for an explicit Pi override.
[steps.code]
adapter = "pi"
provider = "deepseek"
model = "deepseek-flash"
reasoning_effort = "high"
```

```toml
# Codex coding: do NOT add provider, including for a code step.
[steps.code]
adapter = "codex"
model = "gpt-6-sol"
reasoning_effort = "high"
```

Use **only one** `[steps.code]` table in a single file. To switch
between these configurations at different attempts, use complete
overrides as shown in the next section.

`max_attempts` is an integer **1–100**, on the base table only.
`from_attempt` is a **one-based** integer **1 through
max_attempts**, on an override only; thresholds must be strictly
increasing. The expression `when = "attempt >= 2"` is not
supported.

### Actionable configuration errors

Errors identify the **exact TOML field**, selected adapter/step,
rejected value, and the required fields or supported alternatives.

| Mistake | Error and correction |
| --- | --- |
| `provider = "deepseek"` with Codex | `ROUTING_FIELDS_INVALID`: `provider` is Pi-only; remove it |
| Pi override missing `provider` | `ROUTING_FIELDS_INVALID`: add the missing required `provider` |
| Codex `reasoning_effort = "max"` | `ROUTING_EFFORT_UNSUPPORTED`: allowed `low, medium, high, xhigh` |
| Pi `reasoning_effort = "extra-high"` | `ROUTING_EFFORT_UNSUPPORTED`: allowed `off, minimal, low, medium, high, xhigh, max`; use `xhigh` |
| `adapter = "pi"` in `[steps.review]` | `ROUTING_UNSUPPORTED_ADAPTER`: supported adapter for `review` is `codex` |
| `from_attempt = 0` | `ROUTING_THRESHOLD_INVALID`: one-based allowed interval `1..max_attempts` |

A value allowed by Codegrinder but **unsupported by the selected
model** may instead produce `ADAPTER_PREFLIGHT_FAILED` containing
the selected adapter, model, requested reasoning effort, and
sanitized failure code. The CLI may not supply a trustworthy
list of model-specific alternatives; consult its current model
documentation rather than guessing or bypassing preflight.

## Attempt routing: choose an agent by attempt number

**You do not need overrides for ordinary operation.** Every Step Attempt
uses the base `[steps.plan]`, `[steps.code]`, `[steps.review]`, or `[steps.blocker]`
configuration unless a matching override exists. To switch from
Pi/DeepSeek on the first coding attempt to Codex on subsequent attempts,
add one override **immediately after the `[steps.code]` table**:

```toml
[steps.code]
max_attempts = 3
adapter = "pi"
provider = "deepseek"
model = "deepseek-flash"
reasoning_effort = "high"

[[steps.code.overrides]]
from_attempt = 2
adapter = "codex"
model = "gpt-6-sol"
reasoning_effort = "high"
```

**`attempt` is ONE-BASED.** Attempt **1** is the first invocation,
not attempt 0. The counter is separate for each logical step **within
one PR Cycle**. For example, `CODE` is coding attempt 1, the first
`CODE_FIXUP` is coding attempt 2, and the second `CODE_FIXUP` is
coding attempt 3. `PLAN` and `REPLAN` likewise share the **plan**
counter; all `REVIEW` invocations share the **review** counter.
The global journal ID and the correction number are different concepts.

| Coding attempt | Stage | Applicable rule | Adapter / model |
| --- | --- | --- | --- |
| **1** | `CODE` | No matching override; use base table | Pi / `deepseek-flash` |
| **2** | `CODE_FIXUP` | `from_attempt = 2` | Codex / `gpt-6-sol` |
| **3** | `CODE_FIXUP` | `from_attempt = 2` | Codex / `gpt-6-sol` |
| **4** | — | Exceeds `max_attempts = 3` | **No invocation** |

**Routing does not create new attempts.** The state machine must first
authorize another coding, planning, or review invocation; a negative
review, for instance, may initiate a Correction Cycle. One admitted
invocation consumes one attempt, even if its result is negative or it
is interrupted. A restarted Workflow does **not** reset these counters;
a different PR Cycle starts its own counters at 1.

### More than one override: highest applicable threshold wins

```toml
[steps.code]
max_attempts = 5
adapter = "pi"
provider = "deepseek"
model = "deepseek-flash"
reasoning_effort = "medium"

[[steps.code.overrides]]
from_attempt = 2
adapter = "codex"
model = "gpt-6-sol"
reasoning_effort = "medium"

[[steps.code.overrides]]
from_attempt = 4
adapter = "codex"
model = "gpt-6-sol"
reasoning_effort = "xhigh"
```

This uses Pi for attempt 1, Codex/medium for attempts 2–3,
and Codex/xhigh for attempts 4–5. Overrides must appear in
**strictly increasing** `from_attempt` order. Each threshold is a
positive integer no greater than the step's `max_attempts`. The
**highest matching threshold** is used; earlier overrides stop
applying at later thresholds. `from_attempt = 1` is legal but
usually unnecessary, since the base configuration already governs
attempt 1.

There is no expression syntax: `when = "attempt >= 2"` is **not**
supported. Only `from_attempt` is recognized.

### Planning and review may also escalate

```toml
[steps.plan]
max_attempts = 3
adapter = "codex"
model = "gpt-6-sol"
reasoning_effort = "medium"

[[steps.plan.overrides]]
from_attempt = 2
adapter = "codex"
model = "gpt-6-sol"
reasoning_effort = "xhigh"
```

Here the initial `PLAN` uses medium reasoning effort, and
`REPLAN` attempts 2–3 use xhigh. The same structure works with
`[[steps.review.overrides]]`. **Plan and review support Codex
only**; the **code** step supports Pi and Codex. Codex coding uses
a separate coding adapter with a `workspace-write` sandbox,
not the read-only Codex planning/review adapter.

### Each override must specify a complete adapter configuration

| Selected adapter | Required fields (besides `from_attempt`) | Valid steps |
| --- | --- | --- |
| `pi` | `adapter`, `provider`, `model`, `reasoning_effort` | `code` only |
| `codex` | `adapter`, `model`, `reasoning_effort` | `plan`, `code`, `review`, `blocker` |

An override is **not a partial patch**. Do not omit `adapter` or
`reasoning_effort`, even if you only want to change the model.
Do not include Pi's `provider` when selecting Codex. No unknown
keys are permitted. Every override is validated when TOML is
loaded, including ones that might not run during this invocation.

Examples of **invalid fragments** (do not paste these into a
working configuration):

```toml
# INVALID: missing adapter and reasoning_effort.
[[steps.code.overrides]]
from_attempt = 2
model = "gpt-6-sol"
```

```toml
# INVALID: provider belongs to Pi, not Codex.
[[steps.code.overrides]]
from_attempt = 2
adapter = "codex"
provider = "deepseek"
model = "gpt-6-sol"
reasoning_effort = "high"
```

### When is the selected model checked?

Codegrinder validates the full routing **schema** on TOML load.
With routing enabled, it preflights the **selected** adapter/model
when the Step Attempt is about to execute, before admitting that
attempt. Thus an escalation-only model does not need to be available
at attempt 1, but must pass its preflight at attempt 2.
Unavailable credentials, model mismatch, or invalid results stop
execution; Codegrinder does not silently revert to a cheaper agent.

The selected adapter, model, reasoning effort, one-based attempt
number, and matching threshold are durably recorded with each
admitted attempt. Recovery uses the **recorded selection**, not a
new evaluation of the routing rules. You may change routing rules
between invocations. They are evaluated for the next one-based attempt
using the already consumed counts, not restarted at attempt 1.

`grind explain -c config -d` lists configured routing thresholds with their
adapter/model selections. It is read-only and offline: displaying
a rule does **not** verify that the corresponding model is
authenticated or currently available.

## Uniform reasoning effort configuration

Codegrinder exposes a single vendor-neutral TOML key:
`reasoning_effort` under **all three** step tables. The default is
`"high"` for planning, coding, and review. The configured value is also
reported as `reasoning_effort` by `grind explain` and retained under
that name in agent identity/checkpoint metadata.

| Codegrinder key | Supported values | Native adapter translation |
| --- | --- | --- |
| `[steps.plan].reasoning_effort` | `low`, `medium`, `high`, `xhigh` | Codex `-c model_reasoning_effort=<value>` |
| `[steps.code].reasoning_effort` | `off`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max` | Pi `--thinking <value>` |
| `[steps.review].reasoning_effort` | `low`, `medium`, `high`, `xhigh` | Codex `-c model_reasoning_effort=<value>` |

The key name is uniform; **the available values are adapter-specific**.
There is no cross-provider fallback or silent effort-level mapping.

### Migrating the former `thinking` key

Earlier Codegrinder configurations used `thinking` in `[steps.code]`.
That key is no longer accepted and produces
`CONFIG_DEPRECATED_THINKING`, with the required replacement named in
the error. Stop the runner, then update the TOML:

```toml
# Old; rejected by the current version:
[steps.code]
thinking = "high"

# New, canonical:
[steps.code]
reasoning_effort = "high"
```

## Change configuration during a workflow

Stop the runner, edit the same configuration file, then use the ordinary
`grind run` or `grind resume` command appropriate to the saved stage.
For example:

```toml
[steps.code]
adapter = "pi"
provider = "deepseek"
model = "deepseek-flash"
reasoning_effort = "medium"
max_attempts = 15
```

```bash
grind run --conf out/grind.toml --merge-mode auto
```

No configuration reconciliation command, old TOML, or extra flag is
required. Models, supported adapters, reasoning effort, attempt routing,
logging, authentication and prompt lookup are operational settings.
The current valid TOML applies to subsequent attempts, including later
attempts within the same PR. Attempt limits may increase or decrease
within 1–100; consumed attempts never reset, and no new attempt can
start when its count is at or above its current limit. Route thresholds
must still satisfy the configured limits.

The roadmap definition remains a separate execution contract and its
amendment rules are unchanged. Changing the TOML's roadmap path selects
that roadmap's own workflow state. The effective authoring guide is
operational: validated changes to its contents, sources or lookup mode
apply to new attempts, including REPLAN and REVIEW within the same PR.
Existing plans, responses and prompt manifests remain immutable.

Configuration fingerprints are audit information, not an admission
gate. Codegrinder records configuration revisions and the actual agent
identity and revision for each new agent admission. For older checkpoints
it preserves the original saved hashes, agents, routes and limits;
it does not invent an old TOML snapshot. Recovery continues to validate
historical attempts against their recorded settings, not the new ones.
Do not edit state.json or attempt journals.


## Automatic blocker handling

Codegrinder investigates a valid PLAN or REPLAN BLOCKED result or REVIEW
STOP before requiring human intervention, provided that the relevant
source, worktree, publication and remaining attempt budgets permit
continuation. Both use the same BLOCKER step: a read-only reasoning
agent, not a coding agent. A compatible mitigation returns to the
original PLAN/REPLAN or to a fresh independent REVIEW of the same
published HEAD. Otherwise the handler maintains the block and defers to
the operator. The handler is not coding or merge authority; a planner
must still independently return READY before coding.

### Review verdicts and automatic recovery

| Verdict | Meaning | Next action |
| --- | --- | --- |
| PASS | No unresolved findings on the frozen candidate | Check required hosted CI |
| CHANGES_REQUIRED | One or more defects can be corrected within the approved contract and allowed paths, regardless of severity | Collect available CI findings, cancel obsolete runs when safe, independently REPLAN, then code |
| STOP | An indispensable operator decision or unresolved prerequisite prevents a safe corrective plan | Run eligible BLOCKER investigation; otherwise stop for operator input |

A critical security/correctness defect or missing mandatory regression
test is not itself a reason for STOP. If the existing architecture and
scope authorize a fix, the reviewer must return CHANGES_REQUIRED with
the complete corrective plan. Pending hosted CI is not a reason for STOP.

For REVIEW STOP, BLOCKER verifies the original response and published
candidate, investigates whether all findings admit an in-scope remedy,
and returns MITIGATION_PROPOSED or OPERATOR_REQUIRED. A mitigation
requires a fresh independent REVIEW of that exact HEAD, with the original
STOP and handler findings as evidence. If defects remain, the fresh
reviewer must return CHANGES_REQUIRED and a complete corrective plan.
The handler never rewrites the original STOP, allocates a correction
cycle, changes the candidate, cancels CI, or authorizes merge.
Only one automatic review-blocker investigation is allowed per published
HEAD, subject to remaining blocker and review budgets. A repeated STOP
or OPERATOR_REQUIRED needs operator attention; see
[review/CI recovery](TROUBLESHOOTING.md#resume-a-stopped-review-or-hosted-ci-gate).
A subsequent published correction is a new HEAD and may be investigated
if necessary.

### Blocker agent configuration

If `[steps.blocker]` is absent, the handler inherits the effective
`[steps.plan]` adapter, model, reasoning_effort, max_attempts and
one-based override schedule. No separate review-stop agent configuration
is necessary. The handler has its own per-PR attempt count shared by
planning, verification and review blockers. Its first invocation is blocker attempt 1,
regardless of how many planning or review attempts have been consumed.

To configure it separately:

```toml
[steps.blocker]
adapter = "codex"
model = "gpt-6-sol"
reasoning_effort = "xhigh"
max_attempts = 2

# Optional escalation for the second blocker invocation.
# [[steps.blocker.overrides]]
# from_attempt = 2
# adapter = "codex"
# model = "gpt-6-sol"
# reasoning_effort = "xhigh"
```

An explicit blocker table inherits omitted scalar settings from the
effective planner, but uses its own override list (empty unless
specified). Codex is the supported read-only adapter. Model availability
is checked when the handler is selected, not as a prerequisite for a
workflow that never needs it. Limits are integers 1..100, as for other
steps. Handler and retried planner/reviewer calls consume their
respective independent budgets. The handler is not an extra planning
or review allowance.

The handler uses the original pinned source prompt and exact blocker,
including the complete pinned STOP response for review sources. It returns `MITIGATION_PROPOSED` with concrete
supplemental instructions or `OPERATOR_REQUIRED` with a useful
explanation and empty resolution_prompt. Automated proposals are not
operator authorization. Repeated identical normalized planning blockers in the same correction
cycle without new operator input stop rather than loop. Review
investigation is limited to once per published HEAD. Other changed
blockers remain subject to the relevant budgets. A held roadmap
item, ineligible failure, exhausted budget or unverified worktree/PR
identity is not a reason to invoke this step.

Each invocation preserves its prompt and manifest in `inputs/`, its
attempt journal in `attempts/`, and raw response/logs plus a normalized
pinned `decision.json` under
`artifacts/<worktree-label>/blockers/<attempt-id>/` in the workflow state
directory. Later planning and review receive the pinned findings as
context. No raw proposal text is copied into lifecycle logs or explain.
For project-specific handler instructions, use
`.codegrinder/prompts/blocker/general.prompt.txt` (ordinary prompt
lookup, ordering and substitution rules; no PATH_GENERATED_PLAN).
`grind init` seeds the packaged template without overwriting existing
customizations.

Existing checkpoints with the original configuration can adopt the new
inherited handler identity and zero handler counts without resetting
any prior step. Previously stopped PRs remain stopped until the
operator invokes resume. An explicit change to pinned agent settings
during an existing workflow still requires reconciliation.

See [Workarounds](TROUBLESHOOTING.md#workarounds-continue-after-a-planning-blocker)
for the operator recovery commands.

## Attempt limits and correction-cycle behavior

Each agent step has an independent `max_attempts` integer in `grind.toml`
under `[steps.plan]`, `[steps.code]`, or `[steps.review]`. These three
default to **3** and accept values from **1** through **100**, inclusive.
The limits count actual agent invocations **throughout a single PR Cycle**,
including corrective invocations; they are not reset on a new Correction
Cycle.

With `[steps.plan] max_attempts = 3`, the orchestrator permits one initial
`PLAN` and up to two `REPLAN` calls. A third `CHANGES_REQUIRED`
assessment cannot trigger another planning cycle after all three
invocations have been consumed. Codegrinder checks all three agent budgets
*before allocating* a new Correction Cycle: the next round must have
capacity to plan, code, and review. A successful agent invocation counts
even when its assessment is negative; an interrupted or retried agent call
also consumes a new slot if it was actually admitted for execution.

When the next attempt would exceed a limit, Codegrinder saves the
`MAX_ATTEMPTS_REACHED` reason, the applicable limits and observed counts,
then transitions the PR to `BLOCKED` until a compatible increase and live recovery checks permit continuation. It does not
silently start a new plan. `STOPPED` remains the ordinary
execution/policy-failure state; `BLOCKED` explicitly identifies an
exhausted attempt budget.

The durable per-PR `step_attempt_counts` and
`step_attempt_admissions` record allocations before agent invocation.
They are not reset by restarting `grind run`. The existing `fixups`
counter is retained to number correction plans and feedback artifacts,
but it is **not** a second configurable budget.

These settings belong in TOML using lowercase **snake_case**, not in the
roadmap as `Max-Fixups` or as a kebab-case TOML key. See
[Terminology](TERMINOLOGY.md) for the distinctions among PR Cycles,
Correction Cycles and Step Attempts.

## Roadmap format v2 and migration

For the complete roadmap convention, including a two-PR example, see
[Roadmaps](ROADMAP.md). Roadmap metadata uses lowercase **kebab-case**, while human-readable
Markdown section headings retain Title Case. New roadmaps must start with
`version: 2` and contain these metadata keys:

```yaml
version: 2
roadmap-revision: v2
base-branch: main
command-timeout-seconds: 3600
merge-mode: manual
required-checks:
- quality
```

There is **no `Max-Fixups` field** in format v2. See
[the v2 roadmap example](../examples/roadmap.v2.md) and replace the
illustrative check name with one actually published by GitHub CI.
The v1 roadmap example is retained **only for migration/reference**;
its Title-Case metadata is no longer accepted by the new runtime.

For an existing v1 roadmap, use the non-destructive conversion utility
from a Codegrinder source checkout:

```bash
uv run --no-sync python scripts/migrate_roadmap_v1_to_v2.py \
    docs/ROADMAP.v1.md docs/ROADMAP.v2.md
```

The tool writes a **different, previously nonexistent** output path,
converts metadata and removes `Max-Fixups`, then reports the corresponding
planning budget: the old maximum number of Correction Cycles plus one
initial planning attempt. Set `[steps.plan].max_attempts` accordingly,
along with code/review limits that accommodate the desired rounds.

**Roadmap-format migration does not migrate active workflow state.**
Finish or explicitly reconcile old work before selecting a new v2 roadmap
path and new workflow state directory. Never edit or erase `state.json`
or the journal to bypass reconciliation. Old unfinished worktrees and PRs
remain real external effects and must be accounted for before starting
new work.

### PR identifiers and roadmap statuses

[Roadmaps: plan and track a product version](ROADMAP.md) is the
authoritative user-facing reference for roadmap organization, Markdown
syntax, PR identifiers, required PR fields, status aliases and how
Codegrinder determines the next PR.

### Host-only verification ownership

Declare host-owned acceptance commands in the PR's roadmap `### Checks`
list with the exact prefix `host-only: `. For example:

```markdown
- host-only: bash scripts/qualify-integration.sh
```

This is roadmap syntax, not a TOML option, shell prefix or hosted
`required-checks` entry. The orchestrator removes the marker and runs the
underlying command in the managed worktree during VERIFY, under the
runner's account and the roadmap's existing `command-timeout-seconds`.
All unmarked checks remain coding-agent completion requirements and
independent VERIFY checks. The entire list remains mandatory and ordered.

The operator must provide the approved host prerequisites. There is no
automatic privilege escalation, provider-policy exception, dynamic
agent-to-host execution API, or automatic provisioning of arbitrary
prerequisites. Scripts should emit clear non-secret diagnostics and
fail nonzero on missing infrastructure, skipped mandatory cases or
actual test failures. Do not include credentials in command strings or
copy host credentials to hosted CI.

See [Host-only verification checks](ROADMAP.md#host-only-verification-checks),
[Host-only qualification prerequisites](INSTALLATION.md#host-only-qualification-prerequisites),
and [Host-only verification failures](TROUBLESHOOTING.md#host-only-verification-failures).

### Optional development checks during coding

Select development checks in the PR’s optional
[`### Coding Host Checks` section](ROADMAP.md#host-only-verification-checks).
Without a selection, all `host-only:` commands stay exclusive to VERIFY.
Neither `additional_sources` nor a checkout grant selects any command.
For opted-in checks, run `grind setup --coding-host-checks` once
per checkout. Use `--yes` to authorize unattended and add `--no-install`
to require a preconfigured host. Use `grind setup --revoke-coding-host-checks`
to remove the grant. Inspect it with `grind explain -c coding-host-checks -d`.
The singular setup option and category remain aliases.
Setup also maintains the [QEMU resource profile](CODING_HOST_CHECKS.md#qemu-resource-profile)
in checkout state. Its limits are fixed by Codegrinder and have no TOML overrides.

Remove the previous `--coding-host-checks [POLICY]` argument from workflow
commands. External policy files and custom guest paths are no longer CLI
inputs. `--skip-coding-host-checks` on either command disables development
probes for that invocation only. Neither option changes the TOML schema,
workflow identity or mandatory checks. See the
[operator guide](CODING_HOST_CHECKS.md).

To supply additional repository files to the offline guest, use an optional
top-level table. These paths resolve from the repository root.

```toml
[coding.host_checks]
additional_sources = ["tests/qa/run_artifact.py", "tests/qa/rust_diagnostics.py"]
```

The default is an empty list. Use up to 64 unique literal files or directories.
They supplement the script roots of all eligible PRs. Startup and guest
requests require matching inputs. They grant no write permission or extra
image pulls. You can update this setting before a prompt-free `grind resume`
for an eligible saved probe stop. Previous receipts retain the old roots.
See [input limits](CODING_HOST_CHECKS.md#include-repository-dependencies)
and [recovery](CODING_HOST_CHECKS.md#resume-a-stopped-coding-probe).

### Status edits and workflow fingerprints

See [Maintain the roadmap throughout the product version](ROADMAP.md#maintain-the-roadmap-throughout-the-product-version)
for supported status edits and input compatibility. The precise
persistence and recovery contract is described in
[Architecture](ARCHITECTURE.md#roadmap-parsing-identity-and-status-reconciliation).
Roadmap execution requirements and effective guide content remain subject
to their separate integrity rules; TOML settings apply on the next invocation.

## Merge policy: automatic first, manual second

The roadmap's required `merge-mode` is the default. Resolve the effective
policy in descending precedence:

1. `grind run --merge-mode manual|auto` (this invocation only).
2. Optional `[workflow].merge_mode` in `grind.toml` (including `--conf`).
3. The roadmap's `merge-mode: manual|auto`.

```toml
[workflow]
merge_mode = "auto"
```

The table accepts only the optional `merge_mode` key and the exact strings
`"manual"` and `"auto"`. Omit the setting to inherit the roadmap. Invalid
configuration is refused even if the CLI provides an override. Inspect
the effective value and source before running:

```bash
grind explain -c config
grind explain --merge-mode manual -c roadmap
grind run --merge-mode manual
```

### Automatic merging

Select effective mode `auto`. After accepted independent review and passing
all required GitHub CI checks, Codegrinder verifies the repository, reviewed
HEAD, mergeability and repository merge settings. It requests a direct squash
merge when GitHub reports the PR ready. If additional GitHub requirements are
pending, it requests GitHub auto-merge only when that feature is enabled;
otherwise it waits for the remaining requirements. GitHub auto-merge is not
a prerequisite for a direct merge. Squash merging and appropriate permissions
are required. No administrative bypass or automatic branch update is used.
An existing live auto-merge request is not duplicated. A command response
alone never advances the roadmap; only GitHub-confirmed merge does.
A failed request can be reconciled by ordinary `grind run` if the pinned
review/CI evidence, worktree, attempt journal and live PR still agree.

### Manual merging

Select effective mode `manual`. Codegrinder waits at `WAIT_MERGE` without
requesting a merge. Inspect and merge through GitHub or `gh pr merge PR_NUMBER`.
After the actual merge is confirmed, the next unfinished PR is selected.

### Switching modes and resuming existing checkpoints

Stop the current runner (Ctrl+C, preferably at a step boundary or
WAIT_MERGE), then invoke it again with the desired override. A merge-mode
change alone does not change the pinned implementation definition, reset
attempts, invalidate a verified candidate or restart planning/coding.
The policy applies for the new invocation, not to a process already running.
`grind run --pr PR_ID` may also use the override, but still obeys its
normal selection and recovery rules.

**Manual mode does not cancel an already enabled GitHub auto-merge.**
Codegrinder checks live `autoMergeRequest` and warns when manual mode
encounters an existing request. If you want to cancel it, explicitly run
`gh pr merge PR_NUMBER --disable-auto` against the correct repository
before it merges. A request already merged cannot be undone by this switch.

The raw roadmap and TOML SHA-256 values remain as provenance. The
roadmap definition pin excludes PR statuses and merge policy. TOML
fingerprints and configuration revisions are audit records only; a
valid current TOML is loaded without requiring the original bytes.
Earlier roadmap semantic pins including either valid merge mode can
migrate when the rest of the definition agrees. See
[Roadmaps](ROADMAP.md) for the separate roadmap reconciliation rules.


## Correction-cycle convergence

```toml
[workflow.convergence]
reassessment_after_cycles = 5
```

The default is **5**; use an integer from 1 through 100, or 0 to disable
the cycle-count trigger. It applies to the next REPLAN at or above
that PR Cycle's saved Correction Cycle number, including after restart.
It is not a separate attempt, retry budget or merge policy. Changes
apply to future invocations and are recorded with operational configuration;
the exact submitted prompt remains attempt-pinned.

REPLAN still receives all current review and CI/check observations and must
address them. At the threshold it must also reassess recurring defect classes,
prior corrective designs, shared invariants and whether an in-scope consolidated
repair is preferable. It may return BLOCKED only under the existing operator
decision/prerequisite contract. No acceptance, attempt-budget, local VERIFY,
independent REVIEW, hosted CI or merge gate is waived.

An explicit `incomplete_prior_fix` requires immediate reassessment even
when the cycle-count trigger is disabled. Two consecutive rejected reviews
with explicitly linked incomplete fixes of the same class use the existing
`steps.blocker` adapter and budget before REPLAN. A historical disposition
is a PR-specific operator decision. It has no TOML default or automatic
approval setting. See [operator instructions](TROUBLESHOOTING.md#resolve-a-recurring-review-finding).

See [Architecture](ARCHITECTURE.md) for the historical finding index and
[Diagnostics](DIAGNOSTICS.md) for inspection.

## External CLI models and credentials

The default `codex` (planning/review) and `pi` (coding) adapter names
and model IDs in this file are **values passed directly to those CLIs**.
They may not be available to your account, or even to your installed
harness version. Codegrinder never silently substitutes another model.
Check and configure credentials **in the agent tools themselves**, not in
the TOML file.

| Step | Official CLI documentation | Configuration to verify |
| --- | --- | --- |
| Plan and review: `codex` | [Codex CLI](https://developers.openai.com/codex/cli/), [authentication](https://developers.openai.com/codex/auth/) | Exact model ID, reasoning effort, successful `codex login status` and model preflight |
| Code: `pi` | [Pi CLI](https://docs.pi.dev/latest/cli), [providers](https://docs.pi.dev/latest/providers), [JSON event stream](https://docs.pi.dev/latest/json) | Provider and model IDs, `reasoning_effort` translated to Pi `--thinking`, credentials, and support for Codegrinder's noninteractive `pi auth check` |
| GitHub operations: `gh` | [GitHub CLI](https://cli.github.com/manual/), [authentication](https://cli.github.com/manual/gh_auth_login) | Account can push and query PRs on the target `origin` |

In particular, Codegrinder's Pi preflight expects
`pi auth check --provider <provider> --model <model> --json`.
Do not assume that every upstream Pi distribution exposes this interface.
Verify the installed harness version; an unsupported option is a
compatibility issue, **not** a reason to bypass preflight. See
[Troubleshooting: Pi CLI compatibility](TROUBLESHOOTING.md#pi-cli-compatibility-and-authentication).

## Configuration discovery, precedence, and overrides

```mermaid
flowchart TD
  A["CLI command: run or explain"] --> B{"--conf PATH supplied?"}
  B -->|yes| C["Load exactly PATH<br/>missing/invalid = STOP"]
  B -->|no| D{"./grind.toml exists<br/>in current working directory?"}
  D -->|yes| E["Load ./grind.toml"]
  D -->|no| F["Use built-in adapter/logging defaults"]
  C --> G["Validate TOML and build configuration"]
  E --> G
  F --> G
  G --> H["Resolve roadmap/guide separately"]
  H --> I{"-r or -g provided?"}
  I -->|yes| J["Override only corresponding TOML path"]
  I -->|no| K["Use matching TOML path, if present"]
  J --> L["run: require both files<br/>explain: show N/A when absent"]
  K --> L
```

The CLI offers **path overrides**, not CLI switches for models, provider, reasoning effort, or log rotation. Those belong in TOML. Roadmap precedence is **CLI flag > TOML path > unspecified**. Guide precedence is **CLI flag > explicit TOML path > automatic guide lookup**. For the model and logging settings, **TOML value > built-in default**.

| CLI syntax | Purpose | Configuration relationship |
| --- | --- | --- |
| `grind init [--dir DIR]` | Seed missing default configuration and prompt files | No external CLI or workflow state; preserves existing files |
| `grind run` | Execute or resume the roadmap | Uses TOML paths or requires both path flags |
| `grind run --pr BM-15` | Select exactly one PR | Respects dependencies; refuses conflicting unfinished state |
| `grind run --pr BM-15 -f` | Start isolated fresh planning for selected PR | Audited supersession only if all force safety checks pass |
| `grind resume [--pr BM-15]` | Continue after a compatible additive roadmap amendment | Selects the unique stopped PR when omitted; old definition and live evidence verified |
| `grind resume --pr BM-15 --decomposition-file decomposition.json` | Explicitly approve a blocked initial PLAN split | Preserves the completed prefix, original attempts and budgets; verifies a pinned clean-base fast-forward |
| `grind resume --pr BM-15` | Investigate an eligible saved VERIFY environment failure | Read-only BLOCKER inspects saved evidence before any rerun |
| `grind resume --pr BM-15 --prompt-file correction.md` | Continue a blocked planning stage | Same PR, branch, worktree and budgets; verified operator prompt |
| `grind resume --pr BM-15 --ci` | Re-enter hosted CI from an eligible review/CI stop | Same PR, HEAD, worktree and budgets; live reconciliation; never marks review PASS |
| `grind explain` | Recovery recommendation first, then effective inputs and saved workflow progress | Offline/read-only; use it to discover `run` versus `resume` |
| `grind explain -c CATEGORY [-d]` | Select config, roadmap, prompts or state | Repeat category to select several; details expand selected views |
| `grind explain -a [-d]` | Overview plus every diagnostic category | Mutually exclusive with category selection; see [Diagnostics](DIAGNOSTICS.md) |
| `grind --conf PATH run` | Select another TOML file | Overrides default `./grind.toml` discovery; explicit file must exist |
| `grind run --conf PATH` | Equivalent placement after the command | Same effect; specify `--conf` only once |
| `grind --conf PATH explain` / `grind explain --conf PATH` | Inspect settings from a selected file | Same file-selection behavior |
| `-r PATH` / `--roadmap PATH` | Select the roadmap | Overrides **only** `[plan.roadmap].path` |
| `-g PATH` / `--guide PATH` | Select one exclusive guide | Overrides `[plan.guide].path` and automatic guide discovery; does not change supplemental template lookup |
| `grind --help`, `grind run --help`, `grind explain --help` | Show help | Do not execute a workflow |

For example, this leaves the configured guide intact while temporarily selecting a different roadmap:

```bash
grind run --roadmap /work/project/docs/ROADMAP.v2.md
```

This loads a configuration file elsewhere, while resolving **its relative path values against the current working directory**:

```bash
grind --conf /etc/codegrinder/team.toml explain
```

All CLI and TOML paths support `~` expansion; relative paths are resolved against the process's **current working directory**. Locating `--conf` in another directory never changes that base. The same rule applies to `[logging].directory`.

## Continue blocked planning with a supplemental prompt

For any `grind resume` mode, `--pr` is optional when the saved workflow
identifies exactly one eligible stopped PR. Selection occurs under the
runner lock and is printed before admission. Multiple candidates require
an explicit `--pr PR_ID`; no candidate means no resume. Omission never
selects an ordinary interrupted or not-yet-started PR and never changes
the requested mode: use `--ci` for an eligible review/CI stop. All
existing admission and conflict checks apply to the inferred PR.

Use `grind resume --pr PR_ID --prompt CONTENT` or
`grind resume --pr PR_ID --prompt-file PATH` after a completed PLAN or
REPLAN returned PLANNING_BLOCKED. The prompt forms are mutually exclusive;
input is nonempty UTF-8 (up to 256 KiB). The file is snapshotted once.
If the blocker required additional allowed paths, amend the roadmap in
a separate operator-approved change, pull it into the original checkout,
and use `grind resume --pr PR_ID` without a prompt. Codegrinder verifies
the amendment and supplies deterministic supplemental context; future-only
edits still require a prompt. A blocked initial PLAN without implementation
or publication can also explicitly resume against reviewed additive check
and acceptance changes, with optional supplemental instructions. See
[initial PLAN qualification amendments](ROADMAP.md#add-qualification-checks-after-a-blocked-initial-plan).
A blocked, unpublished initial PLAN can instead
admit a structured operator-approved split using `--decomposition-file PATH`,
with optional supplemental instructions. See the [decomposition manifest
and compatibility rules](ROADMAP.md#decompose-a-blocked-initial-plan).
This option is not compatible with `--ci`. Neither a bare resume on an unchanged
stopped roadmap nor `--ci` authorizes a roadmap amendment. The command also accepts `--conf`, `-r/--roadmap`, `-g/--guide`,
and `--merge-mode manual|auto`, using the normal path and merge-policy
rules. It does not accept `--force`. It resumes only the identified PR,
not the remaining roadmap. The execution definition (except a validated
explicit amendment) remains pinned; the current validated TOML and
effective authoring guide control future attempts without modifying historical evidence. See [Roadmaps](ROADMAP.md#amend-a-roadmap-after-a-planning-blocker)
for the exact compatibility policy.

See [Workarounds: continue after a planning blocker](TROUBLESHOOTING.md#workarounds-continue-after-a-planning-blocker)
for a step-by-step example, safe retry behavior, and when to use ordinary
run instead.

## Explicit PR selection and recovery override

The `run` CLI can select exactly one PR from the configured roadmap.
The identifier must match the roadmap's `## PR-ID: title` heading
*exactly*, including case and punctuation; spaces are not valid PR IDs.

```bash
grind run                 # Normal automatic recovery and ordered roadmap
grind run --pr BM-15      # Run only BM-15, without silently recovering other PRs
grind run --pr BM-15 -f   # Controlled supersession, fresh PLAN if safety gates pass
grind run --pr BM-15 --force
```

`--force` without `--pr` is rejected. Without force, an unresolved
attempt on any PR, or another active unfinished PR, produces a warning
(`RECOVERY_REQUIRED` or `PR_SELECTION_CONFLICT`) advising ordinary
`grind run` for safe recovery or `--pr ... -f` to **request** supersession.
The warning itself does not authorize bypassing the checks.

A forced selection **still requires** verified merged dependencies and
reliable evidence that no previous worker remains active. A missing
process identity, untracked Git publish attempt, conflicting branch, or
existing published target PR blocks forced execution. No worktree, branch,
log, plan or result from the old run is deleted. Instead, Codegrinder
archives the previous target state and starts fresh planning in a unique
`prflow/<PR-ID>-force-<generation>` branch/worktree, with new artifact
paths. The selected invocation stops once **that PR** has merged; it does
not continue to later PRs.

A saved `STOPPED` PR superseded by another selection remains visible in
the workflow state. Run `grind explain -c state -d` to see the last saved override,
branch and superseded PR IDs. Explain is offline/read-only and cannot
authorize a force override. See [Architecture: PR selection](ARCHITECTURE.md#explicit-pr-selection-and-controlled-forced-planning)
and [Troubleshooting](TROUBLESHOOTING.md) for the safety matrix.

## State versus logs

A configured project does not automatically store its workflow progress in `grind.toml` or in the repository. The default durable location is:

```text
${XDG_STATE_HOME:-~/.local/state}/codegrinder/<workflow-id>/state.json
```

`<workflow-id>` is the **first 20 lowercase hexadecimal characters** (`0`–`9`, `a`–`f`) of the SHA-256 digest of the resolved Git repository path, a newline, and the resolved roadmap path. It is an opaque identifier, never a directory-name slug: it contains **no spaces or uppercase letters** (so whitespace-to-dash replacement is not applicable). This is why the roadmap location matters: changing `-r` can select a **different** workflow state directory. `grind explain` prints the exact computed path, its file status, and the last known PR/step when available. The sibling `attempts/` journal supports crash recovery; consult [Architecture](ARCHITECTURE.md#restart-and-crash-recovery) for the decision matrix.

Operational files default to `<state-dir>/logs/_run/` and `<state-dir>/logs/<PR-ID>/`. Operational logs contain step boundaries, states, dispositions and safe error codes; raw harness stdout/stderr remain separately restricted artifacts. Logging to console and files simultaneously is supported.

## Authoring guide lookup

Codegrinder includes a generic detailed PR planning authoring guide,
[pr_planning_authoring_guide.md](../src/codegrinder/prompts/pr_planning_authoring_guide.md).
It defines how planning and review agents should produce executable plans:
verified repository facts, explicit invariants, scoped implementation steps,
test and acceptance evidence, a decision matrix, and STOP conditions.
It does not define the target project's architecture or supersede the
roadmap or orchestrator contracts.

`grind init` seeds the guide at
`.codegrinder/prompts/pr_planning_authoring_guide.md`. Initialization is
idempotent: existing regular files are never overwritten, including
customized guide contents and modification timestamps. Running init
after upgrading copies the guide only if it is missing.

When no explicit guide path is configured or supplied, look for exactly
`pr_planning_authoring_guide.md` directly inside each prompt root:

1. `<cwd>/.codegrinder/prompts/` (or the configured `[prompts].directory`).
2. `<state-dir>/prompts/`.
3. The installed package's `codegrinder/prompts/`.

Use the existing `[prompts].lookup` setting:

| Mode | Authoring guide behavior |
| --- | --- |
| `first` (default) | Select the first existing valid guide; do not read lower-priority guides. |
| `cumulative` | Include the guide from every distinct applicable root, in priority order; higher-priority guidance takes precedence over conflicting lower-priority guidance, subject to mandatory repository/orchestrator constraints. |

Cumulative guide lookup is intentionally distinct from supplemental
`*.prompt.txt` filename deduplication. The guides have a fixed common
filename and are combined as documents, even when two distinct roots
contain identical bytes. Repeated references to the same normalized root
are visited only once.

```toml
[prompts]
lookup = "cumulative"
```

An explicit guide is optional. `grind run --guide path/to/guide.md`
(or `-g`) always uses that single file and ignores the automatic guide
lookup, including cumulative mode. A configured `[plan.guide].path`
also selects an exclusive guide for backward compatibility, unless
overridden by the CLI. The setting for supplemental prompt templates
is unaffected by an explicit guide path.

Missing automatic candidates are skipped; a selected empty, unreadable,
invalid UTF-8, oversized or unsafe file is an error, not a reason to
silently fall back. Automatically discovered root and file symlinks are
rejected. Guides are limited to 1 MiB per file and 4 MiB combined.
An explicit missing guide is an error even if the packaged default exists.

The effective guide is frozen for each invocation, included in planning,
replanning and review prompts, and stored in a private immutable file
`<state-dir>/guide-inputs/<sha256>.md` (including for a single source).
`{{PATH_AUTHORING_GUIDE}}` points to that frozen file. Source paths and
fingerprints, effective digest, selection mode and snapshot are recorded
in each new configuration revision; existing revisions and attempt
manifests are not rewritten. Guide changes are also recorded in
`guide_input_history` with the prior and new provenance. If a pre-upgrade
checkpoint lacks an old snapshot, its original digest, available source
metadata and prompt artifacts are retained; old bytes are not fabricated.
`grind explain -c prompts -d` shows the selection and prospective frozen
path without creating it; `grind explain -c state -d` shows saved guide
changes.

### Reusing a guide on restart

To maintain a project-owned guide, set its repository-relative path in
the workflow's TOML (paths resolve against the invocation CWD):

```toml
[plan.guide]
path = "docs/DETAILED_PR_PLAN_AUTHORING_GUIDE.md"
```

Stop the existing runner before updating the guide or changing its
selection. Ordinary `grind run` or the applicable `grind resume` command
will adopt the new valid guide and record the change. No extra acceptance
flag or state edit is needed. An unchanged configuration/guide does not
append another revision. A new guide does not replan an already approved
plan, reopen a completed review, change the roadmap or waive a recovery
check. New planning and review attempts receive the updated guide.

When you omit both `--guide` and `[plan.guide].path`, Codegrinder checks
automatic discovery. A matching discovered guide is usable. If there
was no previously explicit source, a new valid automatic selection can
be adopted. If a saved exclusive explicit source would otherwise be
replaced, Codegrinder instead tries to reopen that original absolute
path without following symlinks and verifies its saved size and digest.
This omission fallback intentionally does not silently adopt changed
or missing explicit bytes. Select the intended current guide explicitly
with TOML or `--guide` when changing such a source. Invalid selected files
remain errors, not a reason to silently fall back.

Legacy checkpoints without an explicit-selection flag still use the
existing conservative recognition rule: a single pinned exclusive source
with a nonstandard guide basename may be reopened; otherwise explicitly
select the intended source if needed.

## Supplemental prompt templates

Codegrinder constructs the authoritative prompt for each agent stage and appends supplemental instructions from external or packaged templates. Configure the optional `[prompts]` table in `grind.toml`:

```toml
[prompts]
directory = ".codegrinder/prompts"
lookup = "first"
```

Both values shown are defaults. Relative `directory` paths resolve against the current working directory from which `grind` is invoked, **not** the configuration file's location or the agent's worktree. Absolute paths and `~` expansion are supported. An explicit directory replaces the default project root; it does not add another search tier. Missing directories are allowed. The only accepted lookup values are lowercase `first` and `cumulative`.

### Search order and lookup modes

For each agent step/state, search these roots in order:

1. `<cwd>/.codegrinder/prompts/`, or the configured `[prompts].directory`.
2. `<state-dir>/prompts/`, where `<state-dir>` is the per-workflow XDG-backed directory reported by `grind explain`. This is separate from generated prompt artifacts in `inputs/`.
3. The installed Python package's `codegrinder/prompts/` directory (source: `src/codegrinder/prompts/`).

| Lookup mode | Behavior |
| --- | --- |
| `first` (default) | Skip roots with no expected matching files; select all matching files in the first applicable directory, then stop. |
| `cumulative` | Visit every root and select applicable files with unique exact basenames. The highest-priority matching file wins; identical normalized root paths are visited once. Sort selected files afterward by `prompt-order`. |

The structure inside **each** root is identical:

```text
<prompt-root>/
├── plan/
│   ├── general.prompt.txt
│   ├── plan/
│   │   └── custom.prompt.txt
│   └── replan/
│       ├── general.prompt.txt
│       └── custom.prompt.txt
├── code/
│   ├── general.prompt.txt
│   ├── code/
│   │   └── custom.prompt.txt
│   └── code_fixup/
│       └── custom.prompt.txt
├── review/
│   ├── general.prompt.txt
│   └── review/
│       └── custom.prompt.txt
└── blocker/
    ├── general.prompt.txt
    └── blocker/
        └── custom.prompt.txt
```

Step and state names are lowercase on disk, retaining underscores. **Within a root**, an existing state-specific directory replaces the general step directory, even if empty. Otherwise, the general step directory is used. Only immediate files ending in `.prompt.txt` count as matches, and they are enumerated in lexicographic filename order within a root. Aggregation order is determined after lookup. If the chosen directory has no matching filenames, lookup continues to the next root rather than returning to the general step directory of the same root. An empty matching regular file is still a match: it can intentionally suppress lower roots in `first` mode. If every root lacks a match, no supplemental instructions are appended. Invalid directories, symlinks at the selected root/step/state directory or file, unreadable files, malformed templates and size violations fail closed; they are not a reason to fall back. The 1 MiB per-template and 4 MiB aggregate supplemental limits apply in both modes and count complete selected files, including headers.

**Identical filenames are never cumulative.** Within the applicable
step/state lookup, the first matching file for an exact basename wins
across all roots, including when the higher-priority file is in a
state-specific directory and the lower-priority file is step-wide.
A matching empty file still wins. A shadowed file contributes no text,
no source-manifest entry, and no bytes toward the size limits; its
contents are not loaded. An invalid winning file stops the lookup rather
than falling back to a shadowed copy.

The package supplies `plan/general.prompt.txt` (initial planning),
`plan/replan/general.prompt.txt` (corrective planning),
`review/general.prompt.txt` (review), and `blocker/general.prompt.txt` (blocker investigation). Use `grind init` to copy these and any
future packaged templates into the default project root. The copies override matching packaged and
workflow-state filenames. Projects and workflows can customize
instructions without modifying or reinstalling Codegrinder.

For REPLAN, the state-specific template replaces the step-wide template
within the same root. Rerun `grind init` after upgrading to seed the new
state-specific file; an existing higher-priority step-wide template may
otherwise win according to the configured lookup rules. The authoritative
replanning prompt always includes the complete, verified current feedback
(review summary, structured review_findings and plan_markdown, plus any structured check/recovery findings)
and earlier feedback history, independently of supplemental template selection.

### Core few-shot examples

PLAN, REPLAN, REVIEW and BLOCKER receive a built-in set of worked
scenario/response examples in addition to the baseline and any selected
supplemental templates. These examples are not searched under
`.codegrinder/prompts` or the workflow-state prompt root and are not
copied by `grind init`. The `first` and `cumulative` lookup policies and
`prompt-order` apply only to supplemental templates. There is no separate
configuration setting for the core examples. To change them, update the
Codegrinder package and its schema/semantic validation tests together.

Project overrides must remain consistent with the installed response
schema (including the mandatory review `findings` array and retained
`plan_markdown`). The examples illustrate the contract; they cannot
authorize changes to real PR requirements or replace repository evidence.

### Optional template headers and aggregation order

A `*.prompt.txt` template can begin with a header containing comments and
Codegrinder processing instructions. The header is metadata, not part of the
prompt delivered to an agent.

```text
<#
# General planning instructions
#
## Note: This comment contains a colon.
# prompt-order: -10
#>

Plan PR {{PR_ID}} and follow the authoring guide.
```

The optional header must start on the first line, after an optional UTF-8
BOM. The opening delimiter `<#` and closing delimiter `#>` occupy their own
lines; surrounding spaces or tabs are allowed. A headerless template is
entirely body text; delimiter-like text later in the body is not interpreted
as another header. Line endings are normalized during rendering.

Within a header:

- Blank lines, a single `#`, and single-hash comment lines without colons
  are allowed. A line beginning with `##` is always a comment, including
  when it contains a colon or instruction-like text.
- A single-hash line containing a colon is a processing instruction:
  `# key: value`. Keys use lowercase kebab-case; spaces or tabs around
  the key/value and colon are allowed. A comment with a colon must use
  `##`.
- The only currently supported instruction is `prompt-order`. Its value
  must be a decimal integer (ASCII digits, with an optional leading plus
  or minus sign). Negative values are supported. It defaults to `0` if
  absent, including in templates without a header.
- Unknown or duplicate instructions, invalid integer values, other
  malformed header lines and unterminated headers fail closed. No
  variable substitution takes place in the header.

Codegrinder first completes the existing step/state and root lookup,
including the `first` or `cumulative` strategy and exact-basename
overrides. Only selected templates are then read and their headers
parsed. Shadowed headers are never parsed and cannot affect selection,
ordering, or selected-file limits.

The selected templates are **stably sorted in ascending numerical
`prompt-order`**, regardless of their originating root. Equal values
retain the existing lookup order (root precedence, then lexicographic
filename order within each root). This preserves the order of existing
headerless templates. The orchestrator-generated baseline remains
first; `prompt-order` orders only supplemental templates, not the
baseline or authoring guide.

For example, under cumulative lookup:

| Root | Selected template | prompt-order |
| --- | --- | ---: |
| Project | `general.prompt.txt` | 20 |
| Project | `constraints.prompt.txt` | -10 |
| Workflow state | `testing.prompt.txt` | 10 |
| Package | `invariants.prompt.txt` | -20 |

A packaged `general.prompt.txt` would be shadowed by the project copy,
regardless of its order. The selected bodies are appended in this order:
invariants (-20), constraints (-10), testing (10), general (20).

The header and its delimiters are removed before body-only substitution
and aggregation. An empty or header-only matching file still wins lookup
and can suppress lower-priority copies; it contributes no prompt text.
The attempt manifest fingerprints the complete original selected files,
including headers, and records their source entries in aggregation
order. The size limits include header bytes. Initialization copies
templates byte-for-byte, including headers, without overwriting existing
files. This syntax applies only to `*.prompt.txt`, not to
`pr_planning_authoring_guide.md`.

### Inspect the structure and effective files

Run `grind explain -c prompts -d` from the same CWD and with the same
`--conf` / `-r` / `-g` options as the intended run. The normal prompts
category reports the effective paths and ordered selected templates;
`-d` additionally reports the supported directory inventory, lookup trace,
source sizes and SHA-256 digests for each agent state.
Missing roots/directories, shadowed candidates and invalid metadata
are labeled; duplicate filenames show the winning path.

It also inspects the selected template headers and reports the final
aggregation order, including each template's effective `prompt-order`
and absolute path. Invalid selected headers and unreadable or invalid
UTF-8 selected files are reported as blocked. It does not render bodies,
expand variables, or display template contents. A successful prediction
is not proof that body substitution or agent execution will succeed.
If no state path is available, the workflow-local root is shown as N/A.
No directories or checkpoints are created.

### Template variables

| Variable | Replacement |
| --- | --- |
| `{{STATE}}` | Current orchestrator stage, e.g. `PLAN`, `REPLAN`, `CODE_FIXUP` |
| `{{STEP}}` | Logical step name: `plan`, `code`, `review`, `blocker` |
| `{{PR_ID}}` | PR identifier **exactly** as parsed from the roadmap (e.g. `BM-01`) |
| `{{PATH_ROADMAP}}` | Absolute, effective roadmap path after CLI/TOML precedence |
| `{{PATH_AUTHORING_GUIDE}}` | Absolute immutable effective guide snapshot path for this invocation |
| `{{PATH_GENERATED_PLAN}}` | **PLAN/REPLAN/REVIEW only:** absolute artifact destination: `plan.md`, `plan-fixup-N.md`, or `review-plan-N.md`, respectively, under the current PR's workflow artifact directory |

The last variable refers to the destination **the orchestrator will write after validating the structured response**. For REVIEW, it is the proposed corrective plan for the next correction revision, written only for CHANGES_REQUIRED. PASS and STOP return an empty plan_markdown and create no review plan. Codex remains read-only; mandatory REPLAN still produces the sole coding authority.

For example, a line in `prompts/plan/general.prompt.txt` can say:

```text
Plan PR {{PR_ID}} in state {{STATE}}.
Read the authoring guide at {{PATH_AUTHORING_GUIDE}}.
Return plan_markdown; Codegrinder will save it at {{PATH_GENERATED_PLAN}}.
```

Existing code-generated prompts (including scope and safety requirements) are preserved, and the selected supplemental templates are appended. Unknown variables, malformed substitutions or headers, invalid file types, oversized files, or unreadable templates **fail closed** before invoking the agent. Each invocation retains the exact assembled prompt and a manifest of the actual supplemental sources and digests. Changes to TOML apply to subsequent attempts; prior prompt artifacts are never overwritten.

## Execution errors versus negative verification outcomes

### Check artifacts and result protocol

Before executing a journaled VERIFY command, the orchestrator creates
`<local-state-dir>/artifacts/<PR-ID>/verify-<attempt-id>/check-<index>-artifacts/`
with mode 0700. The child receives this absolute directory as
`CODEGRINDER_CHECK_ARTIFACT_DIR`, overriding any inherited value for that
child only. Check indices are zero-based. This applies to both ordinary and
host-only roadmap checks. The path is unique per attempt/check and retained
until the operator removes state. The controller retains its normal
`check-N.json`, stdout and stderr beside the directory. It does not copy
arbitrary files out of /tmp or redact arbitrary child output.

A cooperating check may atomically write a private regular file named
`result.json` in its artifact directory (mode 0600, at most 16 KiB).
Exactly these four fields are supported:

```json
{
  "version": 1,
  "outcome": "TEST_FAILURE",
  "exit_code": 1,
  "reason_code": "ASSERTION_FAILED"
}
```

The declared exit code must match the actual process exit status. The outcome
is one of `PASS` (zero), `TEST_FAILURE` (ordinary nonzero, directs corrective
planning), `ENVIRONMENT_FAILURE` (nonzero, preserve the environment failure), or
`UNKNOWN` (ordinary nonzero, eligible for bounded BLOCKER investigation).
Use a short non-secret uppercase identifier for the reason code (letters,
digits and underscores, starting with a letter, maximum 80 characters).
Signal/timeout/command-launch statuses cannot be declared as test failures.
A missing file retains the legacy classifier. Malformed, contradictory,
oversized, non-private or linked reports cannot qualify a check; an invalid
report with exit zero stops, rather than silently qualifying.
The metadata records the validated report and digest when available.
Auxiliary files are optional untrusted evidence; scripts are responsible for
sanitizing diagnostic summaries and keeping credentials out of artifacts.
A declared outcome does not change the roadmap gate or waive any check.

The core agent prompts contain this contract independently of supplemental
template lookup. PLAN and REPLAN inspect actual checks and specify migration
for new or repaired in-scope repository-owned qualification scripts,
including an implicated legacy harness with inadequate diagnostics.
BLOCKER investigates read-only and may propose such a migration; a VERIFY
mitigation returns to independent REPLAN. None of these agents writes files,
modifies workflow state or runs host-only gates. Only CODE/CODE_FIXUP
implements the approved READY plan, with synthetic ordinary tests for
directory selection, standalone behavior, private sanitized reports,
outcome mapping and exit-status consistency. Host-only gates still run
exclusively during orchestrator VERIFY. When the supplied environment
variable is present it takes priority over standalone evidence defaults or
overrides; when absent, preserve supported standalone behavior. Unchanged
legacy commands need not adopt the protocol. Migration outside allowed
paths requires operator authorization rather than scope expansion.
A missing report alone is not proof of an underlying source defect.
Updated core prompts apply to newly constructed attempts, not previously
pinned inputs.

The native CLI qualification gate (`scripts/qualify-native-coding-fixtures.sh`)
adopts the same protocol for its six registered installed-CLI cases. It
captures and validates `CODEGRINDER_CHECK_ARTIFACT_DIR` before preflight when
present, removes that variable from the pytest/native-child environment, and
gives the evidence path only to its reporter. Raw JUnit/pytest output,
diagnostics, request witnesses and observation sidecars stay in private
transient mode-0700 scratch; only bounded sanitized ordered receipts
`case-01.json` through `case-06.json` and a four-field version-1 `result.json`
are retained in the supplied directory. Each receipt carries the safe case ID,
status, repository-relative failure location/code and closed current-subcall
native/request/forwarder/host observations or explicit
`DIAGNOSTIC_UNAVAILABLE`; no raw URL, marker, command, argv, output, HTTP body,
environment or exception text is persisted. Generic unproved native failures
remain `UNKNOWN`; only independent evidence of a harness defect maps to
`TEST_FAILURE`, and timeout, signal or launch failures map to
`ENVIRONMENT_FAILURE`. When the variable is absent, a private standalone
evidence directory retains the sanitized receipts without `result.json`.
Invalid supplied directories fail closed without fallback or writes, and prior
attempt evidence is never overwritten.

The configured or inherited BLOCKER agent automatically investigates eligible
completed `UNKNOWN` failures and journaled `ENVIRONMENT` failures on both
unmarked and `host-only:` checks. For an unhandled saved environment stop,
`grind resume --pr PR_ID` requests the same investigation without a prompt.
This requires an ordinary exit (1–123), an unchanged candidate and valid
evidence. Environment stops without a failed-check journal, runner errors,
reserved exits, signals, timeouts and fixture-linked failures keep their
existing recovery paths. One completed automatic VERIFY investigation
per candidate fingerprint and stopping check index plus the existing
per-step budgets bound the loop. No additional setting is required.

The handler can propose investigation even when a failure appears in a file
outside Allowed Paths. A fresh REPLAN specifies the observations and permitted
decisions. Only a validated READY plan allows CODE_FIXUP to run authorized
unmarked checks. An indispensable external repair or privileged operation
requires operator action. See [investigation rules](ARCHITECTURE.md#investigating-a-failed-check).


The roadmap's `Checks` entries are commands run by Codegrinder to validate
the code. A nonzero command exit is **not automatically** treated as a
coding defect. The runner classifies recognizable test/assertion/linter
failures as `SUCCEEDED / NEGATIVE / CHECKS_FAILED`, records actionable
findings and invokes corrective planning. Known environment failures
(e.g. command not found, disk exhaustion, permission errors or process
termination) are `FAILED` execution results with category
`ENVIRONMENT` and stop the check sequence. Nonzero commands without clear evidence of either condition
stop conservatively as `VERIFY_CHECK_UNCLASSIFIED` with category
`PROTOCOL`.

A check should therefore emit **machine-recognizable failure diagnostics**
when it rejects the implementation. Bare nonzero exits without
explanation are unsafe for automated corrective loops. There is no
`grind.toml` override to force an infrastructure error into a code
finding. Ambiguous conditions may require better diagnostic evidence.

The orchestrator persists the execution status separately from the
functional outcome for each stage. A valid `REVIEW: CHANGES_REQUIRED` is
`SUCCEEDED / NEGATIVE`, not an agent execution failure; similarly a valid
`PLAN: BLOCKED` is `SUCCEEDED / BLOCKED`. See
[Architecture](ARCHITECTURE.md#step-execution-status-versus-functional-outcome)
for the full transition matrix and durable step-result contract.

For a completed `VERIFY_CHECK_UNCLASSIFIED` or
`VERIFY_ENVIRONMENT_FAILURE` stop with an established source defect, a
separate explicit operator correction can request REPLAN:
`grind resume --prompt-file correction.md` (or `--prompt`). This requires
a recorded ordinary nonzero exit (1–123) and live candidate and
failure-evidence validation; it is not a TOML classification override.
Genuine environmental failures still require environment repair. The
original result and classification remain unchanged and all checks must
run again after coding. See [operator-directed VERIFY recovery](TROUBLESHOOTING.md#correct-an-unclassified-verification-failure).

## Strictness and predictable errors

Unknown top-level keys or nested configuration keys, unsupported adapters, invalid model/provider ID syntax, invalid reasoning levels, malformed TOML, and invalid logging settings are refused. Explicit `--conf` pointing to a missing file is an error, but a missing **default** `./grind.toml` is allowed. For `run`, a missing roadmap, an unresolved or invalid authoring guide, or a nonexistent explicitly selected path is an error. `explain` is more tolerant about missing optional paths because its job is diagnostics, but it still reports invalid configuration.

The roadmap specifies PR dependencies, allowed paths, validation commands and required checks; per-agent attempt budgets are configured in TOML. The roadmap also provides the default merge policy, which can be overridden operationally. Refer to [Roadmaps](ROADMAP.md) for the complete format and status rules. The roadmap implementation definition remains pinned; operational TOML settings and the effective authoring guide may change between invocations, with historical configuration, guide and attempt evidence retained.

For a conceptual overview of the state machine and injected interfaces, read [Architecture](ARCHITECTURE.md).

## Authentication monitoring

```toml
[authentication]
check_interval_seconds = 300
check_timeout_seconds = 20
check_before_each_step = true
```

All three values are optional. The interval accepts integers 1–86400
seconds; the timeout accepts integers 1–120 seconds; the boundary flag must
be a Boolean. Startup and publish/merge checks remain mandatory in the
`grind run` CLI. The interval applies to subsequent checks; a waiting
stage is checked on its next poll. The CLI injects an
`AuthenticationMonitor` into the orchestrator; direct library callers
can inject one explicitly. Attempt routing checks fixed identities plus
the adapter selected for the current stage; unused override models do not
block startup. `grind auth check` explicitly checks all configured
default/override identities in the target checkout, with no workflow-state
writes. It accepts `--conf` but does not require a roadmap or guide.

The monitor uses `gh auth status --active --hostname HOST --json hosts`,
`codex login status`, and
`pi auth check --provider PROVIDER --model MODEL --json`.
HOST is derived from Git's origin URL, not hardcoded. Older GitHub CLIs
without JSON status fall back to text status at safe boundaries. No
credential values, raw CLI output, credential-store files or bearer-token
printing commands are used in diagnostic output. Pi requires a build
supporting its credential check. During in-flight agent/check execution,
GH and Pi probes use `--no-refresh` to avoid racing token refreshes; an
unsupported non-refreshing probe or a refreshable expired access token
is deferred until the next safe boundary. A refreshing boundary probe
is never satisfied by deferred evidence. The live diagnostic command
does not refresh credentials and returns 2 for failed or deferred checks.

GitHub's optional `tokenExpiresAt` and `refreshTokenExpiresAt` fields
are retained as separate UTC timestamps when exposed; diagnostics
calculate remaining seconds. Codex and Pi currently report UNKNOWN
expiry. Credential presence in Codex/Pi is LOCAL evidence and does not
prove a remote model accepts a key; actual inference preflight and
explicit runtime authentication failures provide stronger evidence.
OAuth access-token expiry is not necessarily session expiry. Codegrinder
does not read credential files or print tokens to discover expiry.
The monitor cannot prove the remaining interactive-login lifetime
or prevent revocation of currently valid credentials.

A failed mandatory health check stops the invocation with a sanitized
AUTHENTICATION_* or AUTHORIZATION_DENIED error and preserves the stage.
The saved authentication suspension is separate from terminal STOPPED
or BLOCKED state. If a worker was running, the attempt journal remains
RUNNING for normal crash reconciliation; reauthentication does not
authorize repeating ambiguous external effects. After correcting the
credentials, run `grind run` again. Partial coding changes may require
the existing bounded recovery/replanning procedure. New authentication
settings apply to the next invocation.

## Agent prompt artifacts

Prompt persistence requires no TOML setting. Journaled agent steps
write exact prompts and manifests into `<state-dir>/inputs/<PR-ID>/`
(or the forced-selection artifact label). `grind explain -c state -d` displays
saved paths, size in bytes and SHA-256 digest. `[logging].directory`
does not relocate these artifacts. Both Pi and Codex use stdin for
prompt content. The local limit on prompts and immutable handoff
artifacts is 16 MiB; actual model limits remain provider-specific.
Review input log snapshots are individually bounded at 128 MiB.
These private files contain the full prompt, unlike operational logs;
protect and retain them with the workflow state.


### Required hosted CI gate

The existing roadmap `required-checks` names are used at `WAIT_CI` after independent review and at `WAIT_MERGE` before requesting a merge. Review and GitHub Actions run concurrently by default after publication; there is no new configuration setting. Each required name must be present and passing; missing/pending checks wait, skipped/cancelled/ambiguous checks cannot qualify. The gate does not have a separate agent model or `max_attempts` setting. A passing review with failed hosted checks enters a correction cycle only with verified actionable GitHub Actions job diagnostics. A rejected review enters a single correction cycle with both the full reviewer plan and all bounded available CI failure observations, whether or not obsolete-run cancellation succeeds; the existing plan/code/review budgets still apply. The same `--merge-mode` override is supported by `grind resume --pr ID --ci`, and never waives either hosted CI or independent review.


### Increase attempt budgets for an existing workflow

Change `max_attempts` in the existing TOML between invocations, including alongside other operational configuration changes. The allowed range remains 1–100; lowering a limit never removes consumed attempts or makes an already exhausted step eligible. Old attempt records retain their original limit, ordinal and journal; the workflow records the limit history separately. If the CLI is budget-blocked, its Recovery section gives all required minimum new values and an executable `grind run --pr ID` command with the current explicit options. New correction feedback is pinned before budget checking; successful locked reconciliation continues the same PR rather than consuming another review attempt. A legacy checkpoint without sufficient identity or feedback evidence fails closed.


### Coding invocation timeout

The timeout for each CODE or CODE_FIXUP invocation is an operational
coding setting, independent of the adapter/model and attempt-routing
schedule. It defaults to **14,400 seconds (four hours)** when omitted,
including when no TOML file is present. Set an explicit integer from
1 through 86,400 seconds in the existing `[steps.code]` table:

```toml
[steps.code]
timeout_seconds = 14400
```

It applies to Pi and Codex coding, including adapter overrides, not
PLAN, REPLAN, REVIEW, BLOCKER, preflight or deterministic verification
checks. Those keep their existing deadlines, including the roadmap
`command-timeout-seconds`. A coding timeout is not a provider outage.
After stopping the runner, you may change this setting for future
coding attempts without changing the pinned roadmap. The effective
deadline is retained in each new coding attempt journal; old journals
remain unchanged. `grind explain -c config -d` reports the effective
coding timeout. See [timeout recovery](TROUBLESHOOTING.md#resume-after-a-coding-deadline-expires).

### Model preflight timeout and backoff

The built-in Codex and Pi adapters probe the selected model immediately
before agent admission, including fixed adapter configurations with no
attempt overrides. The probe has its own deadline and does not run the
full agent or consume an agent attempt. Authentication is limited to 20
seconds within the total probe deadline. The total deadline defaults to
90 seconds and is additionally bounded by the roadmap's
`command-timeout-seconds` (and by the remaining outage window for retry
probes). Configure it separately from the coding deadline:

```toml
[workflow.preflight]
timeout_seconds = 240

# Optional. If this table is omitted, inherit the effective steps.code.backoff.
[workflow.preflight.backoff]
enabled = true
initial_delay_seconds = 15
multiplier = 2.0
max_delay_seconds = 300
max_elapsed_seconds = 3600
jitter = true
```

The deadline accepts integers 1–86400. The backoff table accepts the same
keys, bounds, and defaults as the coding backoff below. An explicit table
is independent of coding backoff; if omitted, the existing coding policy
controls both, including its enabled flag. The default one-hour window
covers recognized transient provider failures and `MODEL_PROBE_TIMEOUT`
in PLAN, REPLAN, CODE, CODE_FIXUP, REVIEW, and BLOCKER.
Authentication, unsupported models, malformed or unverified responses,
and unknown failures are not automatically retried. Timeout does not
prove the provider is down; it is a bounded retry eligibility signal.

An interrupted wait retains its original deadline and next probe time.
A new run after recorded exhaustion may open a new window. Changing the
configured model or disabling backoff while stopped uses the ordinary
unlaunched-attempt recovery checks, never automatic provider fallback.
A successful probe only permits the usual evidence-checked retry with
a fresh journal ID; it cannot approve a plan, review or coding result.
The prior failure journal remains intact, and no agent budget is spent.
The selected adapter is probed again at the new admission boundary.
See [troubleshooting](TROUBLESHOOTING.md#recover-from-a-coding-provider-outage).

### Coding provider outage backoff

The orchestrator can wait for transient model-provider failures during CODE
and CODE_FIXUP. The Pi adapter supports backoff after a launched coding invocation fails;
other adapters retain their existing coding-execution behavior. All built-in
adapters support the separate preflight recovery described above. No provider is selected as
a fallback because of an outage.

All these defaults apply when the table is omitted:

```toml
[steps.code.backoff]
enabled = true
initial_delay_seconds = 15
multiplier = 2.0
max_delay_seconds = 300
max_elapsed_seconds = 3600
jitter = true
```

The delay grows exponentially up to max_delay_seconds; equal jitter
randomizes each delay between half and all of the nominal delay. Set
enabled = false to retain the ordinary stop/restart behavior for coding
execution and, unless explicitly overridden, model preflight. Delays and
elapsed limits are integer seconds; require 1 <= initial_delay_seconds <=
max_delay_seconds <= max_elapsed_seconds <= 86400, and a finite multiplier
greater than 1 and no greater than 10. Boolean values are strict.

The one-hour default is an elapsed outage-recovery window, not one hour
per sleep. Waits and no-tools model probes do not consume coding attempts.
Each new coding invocation consumes its normal attempt; corrective planning
consumes its normal planning attempt. Existing attempt-based routing still
applies. If that routing selects a different identity for the next attempt,
the obsolete provider is not probed. No failure-based fallback is added.

The deadline, selected identity, failed attempt, probe count and next
probe time are persisted in the workflow checkpoint. An active window uses
its saved policy; a new operator restart after recorded exhaustion may
start a new window using current settings. An explicit disable allows the
normal coding/preflight recovery route instead. The provider must return
a recognized transient error; authentication, permanent quota and unknown
or malformed output are not silently classified as outages. The Pi
implementation recognizes structured terminal HTTP 500/502/503/504,
recognized temporary HTTP 429 and explicit HTTP 408 timeout errors.
Pi does not expose a verified Retry-After header through the supported
terminal event contract, so this implementation does not infer it from text.

Use `grind explain -c config -d` and `grind explain -c state -d` to inspect
the configuration and persisted outage. See
[provider outage recovery](TROUBLESHOOTING.md#recover-from-a-coding-provider-outage).

### Operational routing changes on recovery

Edit validated coding defaults, override thresholds or `max_attempts` between
invocations without editing workflow state. Each future admission uses the
current effective configuration and next consumed-attempt ordinal; the old
configuration revision, selected identity and attempt limit remain historical
evidence. This applies both to ordinary recovery and to a terminal coding stop
that has been explicitly admitted into corrected planning. A configuration edit
alone never authorizes a retry of an unclassified failed turn. See
[terminal coding recovery](TROUBLESHOOTING.md#recover-a-terminal-coding-turn-with-corrected-planning-instructions).


### Base-branch reconciliation

Use `grind resume --pr PR_ID --reconcile-base` to integrate the configured
base branch into an eligible published PR checkpoint. A `PLANNING_BLOCKED`
stop during REPLAN can qualify, including after an `OPERATOR_REQUIRED`
decision. A completed, operator-correctable VERIFY failure during an
active reconciliation also qualifies if the base has advanced again.
Only edits already recorded in that checkpoint can be retained.
The optional `--prompt CONTENT` or `--prompt-file PATH` supplies instructions
to REPLAN. This mode is incompatible with `--ci` and `--decomposition-file`.
It preserves the roadmap, PR, branch, prior attempts and current merge-mode
policy, and requires a fresh coding report, VERIFY, independent REVIEW and
hosted CI qualification for the new candidate. After admission, ordinary
`grind run` continues the saved reconciliation. See
[base-branch reconciliation](TROUBLESHOOTING.md#reconcile-a-published-pr-with-an-advanced-base-branch)
for supported starting checkpoints and refusal conditions.
