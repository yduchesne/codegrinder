# Codegrinder terminology

This document is the **authoritative glossary** for Codegrinder's workflow
model, execution records, logs, diagnostics, and documentation. Use these
terms consistently in design discussions, code, tests, and operator
instructions. For behavior and transition rules, consult
[Architecture](ARCHITECTURE.md); for commands and configuration, consult
[Configuration](CONFIGURATION.md). For roadmap authoring and status
conventions, consult [Roadmaps](ROADMAP.md).

## Execution hierarchy

| Term | Definition | Scope and boundary |
| --- | --- | --- |
| **Roadmap** | A persistent, source-controlled Markdown document tracking the ordered planned PRs for a product version or milestone, with dependencies, scope, acceptance criteria, checks and optional status annotations. | Workflow input and project-tracking artifact; not proof of execution or merge |
| **Roadmap append** | A reviewed extension that adds pending PRs to the end of a roadmap between completed PR Cycles. | The existing PR definitions and order stay fixed. A revision label may change. Admission requires verified prior merges. |
| **Planned PR** | A roadmap work item describing a coherent deliverable, identified by a stable PR ID before an actual GitHub pull request is created. | Its logical PR ID is distinct from the GitHub PR number; one planned PR corresponds to one PR Cycle |
| **Workflow** | The logical orchestration of a roadmap, potentially covering several PRs, with durable state and recovery. | Encompasses one or more **PR Cycles**; it can span multiple invocations of `grind run` |
| **PR Cycle** | The end-to-end lifecycle of one roadmap PR, from initial planning through implementation, verification, publication, independent review, and confirmed merge—or until blocked or stopped. | One roadmap PR ID; can contain zero or more **Correction Cycles** and many **Step Attempts** |
| **Correction Cycle** | One bounded round of corrective planning and execution for a PR in response to review findings, recognized verification failures, or recoverable interrupted coding. | Begins at `REPLAN`, includes `CODE_FIXUP` and `VERIFY`, and can proceed to `PUBLISH`/`REVIEW`/`WAIT_CI` where appropriate. It does **not** begin with initial `PLAN` |
| **Step** | A logical operation performed by the orchestrator (for example planning, coding, verification, publication, or independent review). | A step can be invoked again within the same PR Cycle; it is not equivalent to one process execution |
| **Step Attempt** | A single journaled invocation of a step at a particular PR stage. | Identified by an attempt ID such as `PR-001-00000003`; repeated invocations create distinct attempts |
| **CLI invocation** (or **run invocation**) | One execution of the `grind run` command/process. | May resume a prior workflow, execute multiple PR Cycles, or stop during one PR Cycle; **not** synonymous with Workflow |

```text
Workflow (one roadmap, durable across invocations)
├── PR Cycle: PR-001
│   ├── initial PLAN / CODE / VERIFY / PUBLISH / REVIEW / WAIT_CI
│   ├── Correction Cycle 1: REPLAN / CODE_FIXUP / VERIFY / ...
│   ├── Correction Cycle 2: REPLAN / CODE_FIXUP / VERIFY / ...
│   └── WAIT_MERGE → DONE (only after verified GitHub merge)
├── PR Cycle: PR-002
│   └── ...
└── PR Cycle: PR-003
    └── ...

Each named stage may have multiple separately journaled Step Attempts.
```

A PR Cycle is a **formal conceptual unit** for documentation and future
progress reporting; the current implementation primarily persists per-PR
entries, stage transitions, correction counts, and attempt journals. Do
not infer a separately stored `pr_cycle_id` or aggregate PR-cycle metrics
from this terminology alone.

## Steps, stages, and transitions

**Stage** (also called **orchestrator state**): the saved position in a
PR Cycle's state machine. Stage names are uppercase. A stage is not a
functional verdict and does not prove a remote operation completed.

| Stage | Meaning |
| --- | --- |
| `PLAN` | Produce the initial detailed plan through the planning step |
| `CODE` | Execute the approved initial plan through the coding step |
| `VERIFY` | Validate allowed paths and run deterministic local checks |
| `PUBLISH` | Commit/push the branch and create or reconcile the GitHub PR |
| `REVIEW` | Independently inspect the published PR and return a structured verdict |
| `REPLAN` | Produce a revised, bounded correction plan using prior findings/evidence |
| `BLOCKER` | Inspect a blocked plan, review STOP or eligible failed verification read-only. Propose a safe next step or defer to the operator |
| `CODE_FIXUP` | Execute the validated correction plan, including any authorized investigation and in-scope repair |
| `WAIT_CI` | Reconcile independent review and hosted CI for the exact published HEAD; wait after review PASS or collect diagnostics and cancel obsolete runs after review rejection; failures enter REPLAN |
| `WAIT_MERGE` | Check required CI and wait for evidence of a GitHub merge |
| `DONE` | Terminal stage after verified completion/merge |
| `STOPPED` | Terminal stage requiring an operator/policy decision before further processing |
| `BLOCKED` | Stage reached when an agent-step `max_attempts` budget is exhausted; no further Correction Cycle is authorized until a compatible increase and verified recovery |
| `FIXUP` | **Legacy-only** stage, rejected on resume; not a supported new-workflow path |

**Host-only check**: an operator-authorized roadmap Checks entry with
the explicit `host-only: <command>` marker. The gate is implemented and
inspected by agents but executed by the orchestrator during independent
VERIFY, with mandatory passing attempt-scoped evidence before
publication. Unlike an unmarked local check, it is not a coding-agent
completion gate. Unlike a hosted CI check, it executes on the local
runner before publication. The marker specifies execution ownership,
not an operating-system sandbox or additional privileges. See
[Host-only verification checks](ROADMAP.md#host-only-verification-checks).

**Transition**: the orchestrator's recorded movement from one stage to
another, with a timestamp and reason. A stage can be revisited (for
example `VERIFY` after `CODE_FIXUP`), so a stage is **not** itself a
unique attempt.

**Planning step**: the logical service handled by `PlanningStep`/
Codex in both `PLAN` and `REPLAN` stages. The stage selects different
context and potentially different supplemental prompts; the planning
step remains the same abstraction. Likewise, the coding step handles
`CODE` and `CODE_FIXUP`.

**Initial planning**: a `PLAN` invocation that aims to return `READY`.
**Corrective planning**: a `REPLAN` invocation after findings have been
recorded. A planning agent can instead return `BLOCKED`, which is a
valid functional outcome and triggers bounded read-only blocker handling if eligible, otherwise a controlled stop. Neither a blocked plan nor a handler proposal authorizes coding.

**Attempt budget** (`max_attempts`): the configured maximum number
of invocations of a logical agent step (**plan**, **code**, **review**, or **blocker**)
within one PR Cycle, including both initial and corrective work.
The per-PR `step_attempt_counts` and `step_attempt_admissions` records
persist admissions, even across interrupted runs. A consumed attempt is not
refunded merely because its result is negative or the process is interrupted.
Exhaustion of a required step budget transitions the PR to `BLOCKED`. If no blocker attempt remains when planning reports a blocker, the planning stop is retained; manual continuation still requires available planning/coding/review budgets.

**Correction counter** (`fixups`): the per-PR integer counting allocated
Correction Cycles. It governs versioned `feedback-N.json` and
`plan-fixup-N.md` artifact names but is no longer a configurable
limit; the former roadmap `Max-Fixups` field was removed in format v2.
For planning, a budget of three generally permits one initial `PLAN`
plus two `REPLAN` invocations.

## Results, statuses, and dispositions

These concepts are intentionally separate.

| Term | Definition | Examples |
| --- | --- | --- |
| **Roadmap status** | An optional operator-declared scheduling annotation on a roadmap PR, independent of the execution checkpoint and merge evidence. | PENDING, IN_PROGRESS, DONE, BLOCKED, FAILED, STOPPED, SUSPENDED |
| **Roadmap suspension** | A reviewed insertion of corrective prerequisites before an unfinished PR Cycle. Its existing checkpoint and budgets are retained until confirmed prerequisite merges allow fresh planning in the same cycle. A suspension neither completes the PR nor interrupts a running worker. | `SUSPENDED` on the retained PR, with the new PRs immediately before it |
| **Roadmap hold** | A declared BLOCKED, FAILED or STOPPED roadmap status that prevents new execution of that PR without rewriting its saved stage, resetting budgets or satisfying dependencies. | A hold is released by a status edit on a subsequent invocation; runtime stops still require recovery/reconciliation |
| **Execution status** | Whether a specific step execution produced trustworthy evidence, regardless of whether the step's conclusion was positive. | `SUCCEEDED`, `FAILED`, `INTERRUPTED` on a structured `StepResult` |
| **Functional outcome** | The conclusion of a successfully executed step. Not populated when execution failed or was interrupted. | `POSITIVE`, `NEGATIVE`, `BLOCKED`, `PENDING` |
| **Native verdict** | The step-specific decision retaining precise meaning beyond a generic functional outcome. | Planning: `READY` / `BLOCKED`; review: `PASS` / `CHANGES_REQUIRED` / `STOP`; verification: `CHECKS_PASSED` / `CHECKS_FAILED` |
| **Failure category** | Machine-readable classification when a step could not produce a trustworthy outcome. | `ENVIRONMENT`, `PROTOCOL`, `CONFIGURATION`, `RECOVERY`, accompanied by an error code |
| **Step Result** | The validated record combining a stage/step/attempt identity, execution status, and either a functional outcome/verdict or failure metadata. | Persisted in per-PR `step_results` / `last_step_result` and relevant attempt journal |
| **Attempt status** | State of the durable invocation journal, distinct from a Step Result's execution status. | `RUNNING`, `SUCCEEDED`, `FAILED`, `INTERRUPTED`, `RECOVERED`, `SUPERSEDED` |
| **Log disposition** | A structured log event's classification; interpret it in the context of the event type. | `STARTED`, `SUCCEEDED`, `FAILED`, `BLOCKED`, `NEGATIVE`, and step-specific progress values |
| **PR stage** | Where the PR Cycle currently sits in the state machine. | `REVIEW`, `REPLAN`, `WAIT_MERGE` |

For example, an independent review can have:

```text
PR stage:          REVIEW → REPLAN
Step execution:    SUCCEEDED
Functional outcome: NEGATIVE
Native verdict:    CHANGES_REQUIRED
```

That is a **successful review invocation with a negative assessment**,
*not* a failed review process. If `codex` cannot be started or its
response violates the structured contract, execution instead fails and
there is **no** trustworthy review verdict.

A **blocked outcome** is a valid answer requiring operator attention
(e.g. planning `BLOCKED`, review `STOP`). A **system/execution failure**
means the step could not execute reliably (e.g. missing executable, disk
exhaustion, malformed result). A **pending outcome** can mean an
otherwise successful check found the PR still awaiting merge; it does
not imply failure or completion.

## Agent configuration terms

**Model preflight**: A bounded authentication and exact selected-model
readiness probe performed before admission of a Step Attempt. It is
not an agent execution or a functional verdict and does not increment
the one-based agent attempt number. A supported transient preflight
failure can enter **provider backoff**, a durable, elapsed-time-bounded
wait with exponential retry delays and no automatic provider substitution.
Normal locked evidence checks still govern continuation.

**Provider credit exhaustion** (`PROVIDER_CREDIT_EXHAUSTED`): A positively
identified provider insufficient-balance rejection. Distinct from transient
provider backoff, it requires operator replenishment and a fresh ordinary
run with the usual recovery and qualification evidence checks; it does not
authorize a retry of an unknown terminal failure.


**Reasoning effort** (`reasoning_effort`): Codegrinder's shared,
vendor-neutral configuration key for how much reasoning an agent is
requested to perform. It appears in each `[steps.plan]`,
`[steps.code]`, and `[steps.review]` TOML table, in normalized
adapter identity records, and in `grind explain`. This is a
configuration request, not a guarantee about the reasoning a model
will perform.

The adapter translates the requested effort to its native harness
option: Codex uses `model_reasoning_effort`, while Pi uses its
`--thinking` CLI flag. **`thinking` is Pi's native CLI terminology,
not a valid Codegrinder TOML key.** The available values are
adapter-specific: Codex accepts `low`, `medium`, `high`,
`xhigh`; Pi additionally supports `off`, `minimal`, and
`max`. Codegrinder rejects unsupported values instead of silently
mapping them.

**Attempt Routing**: Codegrinder's deterministic, per-step choice
of a complete adapter/model/reasoning configuration based on the next
**one-based** Step Attempt number in a PR Cycle. The base
`[steps.<step>]` configuration applies to attempt 1 unless a
qualifying override exists. A `[[steps.<step>.overrides]]` entry
contains a `from_attempt` integer and a **complete** adapter
configuration. The rule with the **highest threshold not greater
than the attempt** takes precedence. This is selection, not a
request to execute another attempt.

**Attempt number** (`attempt`): **ONE-BASED**, starting at **1**
for each logical step within each PR Cycle. It increments on each
durably admitted invocation, including retries and interrupted
invocations that already received an admission. `PLAN` and
`REPLAN` use the same planning counter; `CODE` and `CODE_FIXUP`
share coding; independent reviews share the review counter. The
attempt number is **not** the Workflow-wide execution journal ID,
the Correction Cycle number, or the number of CLI invocations.

**Selected adapter**: The exact identity (adapter, provider when
applicable, model, and reasoning effort) frozen into an admitted
Step Attempt's journal, together with the matching routing threshold.
Recovery must validate and reuse this snapshot rather than
re-evaluating the current schedule. Codex is valid for plan, code,
and review; Pi is valid for code only.

## Durability, recovery, and operator control

**Checkpoint**: the durable workflow index in `state.json` containing
frozen input hashes and per-PR stages, histories, results, and attempt
references. It is evidence to inspect, not proof that GitHub has
completed an operation.

**Attempt journal**: the per-attempt record at
`attempts/<PR-ID>/<attempt-id>.json`, used to reconcile interrupted
operations and retain invocation identity and recovery evidence.
A **Step Attempt** means this journaled invocation, not a review
revision or PR cycle.

**Recovery reconciliation**: the fail-closed comparison of saved
execution evidence with process identity, worktree content, and where
needed GitHub state. `grind run` invokes it automatically for normal
workflow execution. It can safely resume, retry, replan, or stop for
manual intervention. A recognized failed coding attempt stays failed in
its journal. A retry uses another Step Attempt. Preserved partial changes
require a Correction Cycle before coding can continue.

**Supersession**: an explicit, auditable operator decision to abandon
eligible unfinished execution state in favor of a new, isolated
planning attempt. `grind run --pr <PR-ID> --force` requests this
operation; `--force` does **not** bypass active-process, dependency,
Git, or journal checks. Superseded attempts remain in the audit trail,
and existing worktrees are preserved.

**PR selection override**: `grind run --pr <PR-ID>` selects exactly
one PR instead of taking the next roadmap entry, subject to dependency,
recovery, and conflict checks. A selection override is **not** by itself
a Correction Cycle or a completed PR Cycle.

**Merge confirmation**: verification against GitHub that the intended
PR and baseline have actually merged. A local `DONE` label or agent
report alone is insufficient. `WAIT_MERGE` is an active waiting stage;
`DONE` requires confirmed merge evidence.

## Usage guidance

- Use **Workflow** for the roadmap-wide durable process, **PR Cycle** for
  work on one PR, **Correction Cycle** for a bounded fixup round, and
  **Step Attempt** for one recorded step invocation.
- Use **stage** for `PLAN`, `REPLAN`, `REVIEW`, etc.; use **verdict**
  for `READY`, `BLOCKED`, `PASS`, and `CHANGES_REQUIRED`.
- Avoid calling a negative review an *execution failure* or calling a
  successful step invocation a *successful PR Cycle*.
- Avoid using the unqualified word *iteration* in logs, schemas, or
  specifications: say **PR Cycle**, **Correction Cycle**, or
  **Step Attempt** according to what actually repeats.
- This glossary defines the vocabulary; it **does not introduce new
  state-machine stages, new counters, or new persistence schemas**.

Related references: [Architecture](ARCHITECTURE.md),
[Configuration](CONFIGURATION.md),
[Getting started](GETTING_STARTED.md), and
[Troubleshooting](TROUBLESHOOTING.md).

### Operator continuation prompt

A bounded, private, immutable supplemental instruction supplied with
`grind resume` for a completed blocked PLAN or REPLAN. It is bound to the
stopped attempt and remains planning/review context within that PR Cycle.
It is not a roadmap amendment, a new Correction Cycle, or permission to
skip the normal attempt, verification, review or merge contracts.

### Blocker handler

The read-only `BLOCKER` step investigates a blocked PLAN or REPLAN, a
REVIEW stop or an eligible VERIFY failure within the same PR Cycle.
VERIFY failures include completed checks and the pre-check `NO_CHANGE`
guard when a failed tool is proven for the preceding coding turn.
`MITIGATION_PROPOSED` provides advice for independent assessment. For VERIFY
it initiates a new REPLAN. `OPERATOR_REQUIRED` records a successful deferral
to an operator. Each handler invocation consumes its independent Step
Attempt budget and preserves its pinned decision and raw artifacts.

## Sandbox terms (planned)

These are design terms, not a claim of implemented functionality. The
[Sandbox architecture](SANDBOX_ARCHITECTURE.md) defines the normative
contracts and boundaries.

| Term | Definition | Scope and boundary |
| --- | --- | --- |
| **Sandbox** | Managed isolated execution environment for authorized workload commands. | Normally one Step Attempt; not equivalent to a native process or a Git worktree. |
| **SandboxProvider** | Technology-neutral interface for provisioning, execution, inspection, recovery, artifact collection and cleanup. | Runtime infrastructure, not workflow acceptance or Git publication. |
| **SandboxProviderFactory** | Provider-owned configuration validator and constructor. | Provider-specific settings, not per-attempt security policy. |
| **SandboxSpec** | Immutable description of a particular sandbox's identity and required common policy. | Independent of provider-specific provisioning settings. |
| **Sandbox lifecycle** | Managed creation, startup, execution, stop, collection and destruction, including failure reconciliation. | Independent of workflow stage and subprocess lifetime. |
| **Native execution** | Direct host execution through the common execution interface. | Not a SandboxProvider and not a sandbox security boundary. |

## Attempt observation terms

| Term | Definition and boundary |
| --- | --- |
| **Attempt Observation** | Private, bounded, identity-bound Linux and optional rootless Podman evidence captured for one covered `CODE`, `CODE_FIXUP` or `VERIFY` Step Attempt, or one indexed check inside a `VERIFY` attempt. A version-1 journal marker binds the canonical workflow state-directory digest, nonce and baseline pin; snapshots, comparisons and explicit incomplete records live under `attempt-observations/<PR-ID>/<attempt-id>/` as write-once private regular one-link files whose temporary bytes, link removal, leaf validation and directory fsync must all succeed before a pin is returned. Per-check entries also record a conservative launch state (`PREPARED`, `LAUNCHING`, `LAUNCHED`, with legacy `launched` booleans retained) so spawn-before-callback uncertainty is distinct from proven no-launch. It is not an **Attempt Journal** (which owns admission and results), not a **Check Artifact** (which owns check classification), and not fixture ownership or cleanup proof. Observations never authorize ownership, cleanup, retry, publication or admission transitions; interrupted capture is reconciled under the live runner lock only after existing process/fixture quiescence checks, reusing valid evidence or recording one recovery final/incomplete result for the same attempt, while active/unknown processes and uncertain check launches receive no final or comparison. |
| **Attempt Journal** | The private per-attempt workflow record mirrored in `state.json` and `attempts/<PR-ID>/<attempt-id>.json`, authoritative for admission, process identity, baseline and terminal result. It may carry the observation identity marker and pins but does not derive ownership or cleanup authority from observation evidence. |
| **Check Artifact** | The private attempt-scoped check metadata, output streams and optional versioned `result.json` supplied under `CODEGRINDER_CHECK_ARTIFACT_DIR`; authoritative for check classification and publication gate evidence, never for observation identity or resource ownership. |

## Fixture terms

See [Fixture architecture](FIXTURE_ARCHITECTURE.md) for the normative design.
FIXTURE-02 implements declarations, provider contracts, lifecycle, persistence
and recovery. FIXTURE-03 adds the trusted-source, attestation and isolation
admission contracts. FIXTURE-06-C wires public `run`/eligible `resume` and
standalone `check`/`start`/`stop`/`status` through the fixed production runtime
and shared standalone controller after strict validation; that public capability
becomes supported only after independent host VERIFY, review, hosted CI and the
qualified FIXTURE-06-C merge.

| Term | Definition and boundary |
| --- | --- |
| **Fixture requirement** | Exact logical service ID declared by a PR or added by operator CLI selection; distinct from a resource instance. |
| **Effective fixture selection** | Ordered, stable unique union of the currently pinned roadmap fixture requirements, previously admitted CLI additions for one PR Cycle, and current invocation additions. Persisted per PR Cycle before provider effects and copied into each admitted Step Attempt; distinct from a Fixture instance, Fixture operation and Trusted source selection. |
| **FixtureSpec** | Immutable, validated non-secret named provider declaration. |
| **FixtureProvider** | Provider-specific service provisioning, readiness, inspection and owned cleanup contract; not a SandboxProvider. |
| **FixtureManager** | Orchestrator-owned resolver and lifecycle/recovery coordinator. |
| **Resource audit** | A bounded comparison of private process and optional local rootless Podman observations before and after a native Step Attempt, with or without fixtures. It records survivors and gaps in coverage. Observations alone grant no ownership, cleanup or retry authority. FIXTURE-07 implements the isolated private Linux process observation/comparison, FIXTURE-07-B implements isolated read-only rootless Podman correlation and comparison (`podman_audit.py`), and FIXTURE-07-C binds both to durable private attempt evidence in `attempt_observation.py`: absent versus failed/incomplete runtime queries are distinct, full container/network IDs are strong identities, names/labels/ports/timestamps are never ownership proof, and volume names are only weak hashed keys that never confirm removal or continuity. Diagnostics, enforcement and survivor-based admission remain separate future contracts. |
| **Process observation** | Versioned private in-memory evidence from one bounded read-only Linux `/proc` scan of local-account processes: stable PID/boot/start identity, allowlisted executable class or `UNKNOWN`, verified parent and group-leader links where observable, weak `WORKTREE`/`CHECK_DIR` target references by opaque digest with `CWD`/`FD` evidence, capture times, limits, coverage and fixed omissions. Its pure deterministic comparison distinguishes pre-existing, surviving, newly observed, confirmed removed and uncertain identities without treating gaps, PID reuse, reboot, a vanished parent or a matching path as ownership or workload-exit proof. Implemented in isolation by `resource_audit.py`; FIXTURE-07-B correlates it with optional isolated Podman observations and FIXTURE-07-C persists identity-bound baseline/final/comparison snapshots, without granting ownership, cleanup, retry or admission authority. |
| **Podman observation** | Versioned private in-memory evidence from one bounded read-only local rootless Podman discovery (`podman_audit.py`) joined to one validated Process observation: full container/network IDs, allowlisted container state/PID/port-publication facts, opaque network-name digests, weak kind-separated volume-name digests marked as weak, allowlisted helper process identities, exact Linux identity keys with `RUNTIME_PID_CANDIDATE`/`VERIFIED_PROCESS_RELATIONSHIP` evidence, runtime-context digest, coverage, phases and fixed omissions. Whole network/volume lists are validated before bounded selection: entries that fit within 128 are all retained, while overflow gives inspected retained-container references first claim in deterministic ID/digest order and fills remaining slots with unreferenced entries; every omission stays counted under the kind-specific record limit with partial phase and global coverage, never a complete inventory. A missing executable is `ABSENT`/`NOT_APPLICABLE`; failed, inaccessible, truncated or partial queries preserve earlier facts and never become complete empty evidence or confirmed removal. Its pure comparison exposes pre-existing, surviving, newly observed, confirmed removed and uncertain identities; volume removal/continuity and incomplete/different-context observations remain uncertain, and no field grants ownership, cleanup or retry authority. FIXTURE-07-C persists identity-bound snapshots and comparisons for covered attempts; diagnostics, enforcement and survivor-based admission remain separate contracts. |
| **Runner lock authority** | Caller-owned, process- and thread-bound permission derived from the live `single_runner` lease, its open `runner.lock` descriptor and that file's device/inode identity. Workflow attempts and standalone operator operations use distinct `runner.lock` leases in their separate state roots; no other process, inherited/copied context, released lease, symlink root or replaced lock path is authority. |
| **Fixture session** | One prepared internal fixture set and its workload-boundary seam. A nonempty session is one-shot and may qualify, admit and launch at most once, only after freshly revalidated `READY` records; later lifecycle work belongs to recovery. |
| **Fixture instance** | One uniquely identified service allocation or borrowed-service binding, scoped to an attempt or an explicit operator operation. Its unpredictable `instance_id` is distinct from the logical fixture ID, the Step Attempt operation ID and any standalone batch operation ID. |
| **Fixture operation** | One workflow fixture set for one intended `CODE`, `CODE_FIXUP` or `VERIFY` Step Attempt, identified by the journaled attempt ID rather than the one-based agent budget number. Standalone operator operations are a separate operation class in a separate journal and are never workflow Step Attempts. |
| **Standalone fixture operation** | One explicit operator check/start/stop operation in the repo-wide standalone journal identified by a random `operation_id`, with purpose `STANDALONE_CHECK` or `STANDALONE_START`, pinned trusted selection, ordered logical fixture IDs and instance IDs, phase, safe error and cleanup disposition under `codegrinder.fixture.standalone/1`. A standalone start commits persistent `READY` only after the complete authenticated owned batch; checks always clean up. Its records and lock are distinct from every workflow operation and state directory. |
| **Standalone fixture state root** | Repo-wide operator journal root `${XDG_STATE_HOME:-$HOME/.local/state}/codegrinder/standalone/<first 20 hex of SHA-256 of the canonical Git common directory>`, shared by all worktrees of one repository and independent of roadmap state directories. It has its own private `runner.lock` lease; `fixtures list` and public `fixtures status` never create or acquire it. |
| **Fixture lifecycle journal** | Private protected records of operation intent, pinned declaration snapshot, provenance, phases, provider handle, workload binding, validated non-secret process identity, fixed safe error evidence and a finite cleanup disposition. Operation and instance identities are bound to their canonical storage paths; displaced, duplicate or malformed records are uncertain and never authorize effects. `CLEANED` also requires the instance private scratch path to be absent. It never contains connection environments or credential values. |
| **Fixture lifecycle v2 record** | Explicit `codegrinder.fixture.lifecycle/2` operation or instance evidence for concrete-provider admission. It pins the trusted source selection, owned source bytes and snapshot, symbolic topology, per-instance binding, purpose and any allocated namespace. V1 records retain their original fields, provenance digest and fake-provider recovery meaning; they never acquire concrete-provider authority. |
| **Trusted source selection** | Orchestrator-selected canonical repository root, Git common directory and full commit object ID used for a v2 owned fixture. HEAD, branch labels, candidate worktree paths, current TOML and provider claims are not authority. |
| **Source pin** | Exact repository identity, commit, POSIX path, Git blob object ID, byte count and SHA-256 recorded for a selected regular Git blob. Symlinks, gitlinks, absent or oversized objects are invalid. |
| **Immutable content snapshot** | Private, digest-named copy of exact trusted source bytes, published before any provisional effect and revalidated on every use. Recovery reads this snapshot, never current candidate or worktree bytes. |
| **Symbolic topology attestation** | Canonical non-secret normalized topology from a trusted compiler/attestor: selected service, digest-pinned image, loopback ports, owned volume and network, non-secret environment, typed generated-secret slots, healthcheck, no-new-privileges and restart-disabled. Its digest covers canonical JSON bytes; a caller- or provider-supplied digest alone is insufficient. |
| **Instance binding attestation** | Canonical per-instance effective non-secret allocation: operation, fixture and instance identities; symbolic-topology digest; sorted allocated host ports; exact container, network and volume names; and the same secret-slot IDs. The manager validates it against the symbolic topology and instance intent before provider calls. |
| **Fixture isolation policy** | Typed external declaration selecting `s3-bucket` with one namespace export or `probe-only` with no workflow exports. Missing policy remains parseable for legacy declarations but is refused by concrete v2 external admission; probe-only is not eligible for workflow stages. |
| **Allocated fixture namespace** | Manager-derived `cg-<32 lowercase hex>` bucket name bound to one journaled v2 external instance. It is persisted as non-secret allocation evidence, must be unique across the journal, and must match the returned connection export before workload admission. |
| **Private fixture receipt** | Secret-free provider-owned evidence beside one instance's private credentials. A v1 receipt records only already saved exact resource IDs. A v2 workflow receipt adds one pending creation intent with the exact allocated name and a fresh correlation token, and a token on each recorded resource. A v3 standalone receipt adds exact purpose and ownership fields and requires the matching exact purpose/ownership label set; operator admission accepts only a matching v3 receipt, never a workflow receipt or label alone. Tokens are correlation evidence, not secrets or sole ownership proof; a present resource is deleted only after the pending or saved identity is freshly proved. |
| **FixtureHandle** | Opaque non-secret resource and ownership identity, separate from transient FixtureConnection environment. |
| **Fixture runtime gate** | Mandatory real-runtime qualification for the owned fixture provider, executed by `bash scripts/test-fixtures.sh` against native non-root rootless Podman and the exact pinned image. The separate `bash scripts/qualify-fixtures-e2e.sh` gate retains E1-E7 and H8-H14 and requires S15-S20, N21/N22, P23-P29 and C30-C33 (33 mandatory cases). Each gate requires every listed real case to be collected and pass with no skip, xfail or failure; they are distinct from deterministic provider tests and from hosted CI evidence. Missing runtime, image or mandatory cases fail a gate rather than qualifying it. |
| **Owned fixture** | Workflow-attempt or explicit operator-owned disposable infrastructure; only its owner may destroy it. |
| **External fixture** | Borrowed test service; Codegrinder checks readiness but never manages its lifecycle. Concrete v2 workload admission additionally requires an explicit **Fixture isolation policy**. FIXTURE-03-B implements the borrowed provider: one ambient snapshot per operation, bounded HTTP health, authenticated SigV4 ListBuckets and a signed HeadBucket 404 for the manager-allocated namespace, exact five-export verification and no service or bucket administration. Recovery never reconstructs the transient inputs or replays probes or workloads. FIXTURE-06-C exposes this provider only through the fixed public assembly; real RustFS qualification remains a mandatory host gate. |

## Corrective-design terminology

**Defect class**: A shared failure mechanism or violated invariant that may have
several independently identifiable manifestations. A **historical finding
reference** (`review-N:ID`) identifies an original review finding within one PR
Cycle using its feedback revision, not a reused review-local ID. A correlation
is a review judgment supported by source evidence, not automatic closure or a
merge disposition. **Convergence reassessment** is an instruction within an
existing REPLAN at/above the configured Correction Cycle threshold; it does not
allocate a new Step Attempt or change an acceptance gate.
