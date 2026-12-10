# Roadmap assessment architecture

**Normative design for ASSESS-01 through ASSESS-05-B.** See the
[assessment implementation roadmap](roadmap/assessment/ROADMAP.md).
This is a planned capability, not a claim that the current installed CLI
implements `grind assess` or the new structured PLAN admission gate.

## 1. Purpose and boundaries

Detect oversized PRs, unresolved design choices, missing prerequisites and
unqualifiable acceptance obligations before implementation. Prefer a cohesive,
independently mergeable PR that preserves all invariants, rather than an
arbitrary limit on changed files, estimated lines of code or plan length.
Distinguish essential complexity from avoidable scope coupling.

Roadmap assessment is an explicit advisory operation outside the Workflow.
It does not start a PR Cycle, spend a Workflow Step Attempt, approve a plan,
change an authoritative roadmap, publish a branch, mark a PR done, or waive
verification, independent review, hosted CI or merge requirements. It must not
invoke the coding agent or fixture/sandbox provisioning. A report is not
proof that the proposed implementation or its tests will succeed.

Three complementary boundaries remain distinct:

- Prospective assessment: inspect the whole roadmap and recommend changes
  before implementation, including later PRs that rely on projected contracts.
- Initial PLAN: assess the actual baseline and prevent unsupported READY
  decisions; no prior standalone assessment is required.
- REPLAN: retain the existing correction/convergence reassessment and budget
  behavior. The standalone assessment report does not authorize corrective
  work or active PR scope changes.

The existing explicit initial PLAN decomposition and ordinary additive
roadmap amendment policies remain the only supported ways to admit applicable
changed execution definitions after a Workflow has begun. Prospective
proposals have no special authority to change existing state or pins.

## 2. Evidence and assessment rubric (ASSESS-01)

Use a versioned, strict structured response contract shared by standalone
assessment and future PLAN admission. Each per-PR assessment identifies the
exact PR and the input semantic digest, and includes eight dimensions. Use
ordinal levels, not a numeric aggregate admission score.

| Dimension | Level 1 — bounded | Level 2 — substantial | Level 3 — high |
| --- | --- | --- | --- |
| Architectural concerns | One cohesive invariant/deliverable | Several related responsibilities | Independently deliverable contracts or subsystems |
| Contract changes | Established interfaces | One new defined contract | Multiple interacting or unresolved contracts |
| State management | Local or existing state | New defined durable state or migration | Cross-component consistency, crash recovery or difficult migration |
| Trust boundaries | Existing authorization/ownership | New bounded boundary | Interacting ownership, isolation or authorization boundaries |
| External dependencies | Established capabilities | New verified integration or prerequisite | Unqualified provider/runtime or uncertain dependency behavior |
| Implementation uncertainty | Established approach | Bounded design choices | Indispensable decision or materially unsupported assumption |
| Qualification | Existing independent test infrastructure | New bounded test oracles | Missing infrastructure or interacting qualification matrices |
| Regression exposure | Localized impact | Several established paths | Cross-cutting behavior or recovery invariants |

Level 0 means not applicable, not missing analysis. Every dimension has
an explicit integer 0–3, a rationale, and evidence references. A missing
or unproven fact is an uncertainty, not level 0. Do not infer complexity
from acceptance-bullet count, file count, estimated diff size, test count
or model token usage. Estimates may be informative, but are not cutoffs.

Record evidence as typed entries, with unique identifiers. A verified
repository observation references a pinned tracked file and line range
(or exact Git object for binary/other non-line evidence), with a concise
claim; validate the locator against the assessment baseline. A roadmap or
guide observation references the exact frozen input and section/item;
projected evidence refers to an earlier roadmap PR and its explicitly
stated acceptance obligation. Unknown evidence states the missing fact
and what would establish it. Never describe a projection, a model
inference, an unexecuted check or an unsupported declaration of DONE as a
verified fact. Locator validation proves attribution, not semantic truth.

Identify concrete architectural concerns with unique IDs, titles,
responsibility, affected paths/interfaces, binding invariants, dependencies
on other concerns, affected acceptance/check indices, unresolved choices,
and independent positive, negative and regression oracles. Each has an
independent-deliverability classification (independent, inseparable,
uncertain) with evidence and rationale, including whether its intermediate
state can safely merge. Require complete coverage of original acceptance
items and checks; references must resolve to known IDs or valid one-based
item numbers. Validate an acyclic concern dependency graph. List missing
prerequisites and unresolved contract decisions, distinguish indispensable
from bounded non-blocking questions, and record qualification feasibility
for each acceptance item (established, conditional, unavailable, unknown).
A conditional item names its prerequisite and the evidence that will be
needed; no test is represented as executed merely because it is proposed.

Use a deterministic disposition derived from the validated assessment,
with explanatory reason codes. The agent may recommend a disposition but
cannot override a stronger policy outcome:

| Condition | Prospective recommendation |
| --- | --- |
| Indispensable unresolved decision or unavailable required qualification | BLOCK |
| Multiple substantial concerns that can merge/qualify independently | DECOMPOSE |
| Essential high complexity in one cohesive concern, uncertainty or conditional prerequisite | CHALLENGE |
| Coherent bounded scope with grounded qualification and no unresolved prerequisite | RETAIN |

Order: BLOCK takes precedence over DECOMPOSE, then CHALLENGE, then RETAIN.
A substantial concern has a concrete new/changed binding contract or
qualification obligation and a supported assessment at level 2 or 3 in a
relevant dimension. Require the concern classification and its evidence,
not simply a count inferred from prose. A high dimension without a
verified cohesive explanation cannot yield RETAIN. Insufficient,
contradictory or malformed structural evidence is a failed assessment or
CHALLENGE (according to whether validation or substantive evidence failed);
never default to RETAIN. No fixed total score or universal size ceiling.
Document the exact derivation rules and all reason codes; test positive,
negative and boundary cases, including a large cohesive change and a small
but multi-contract change. A validator cannot prove that an agent did not
miss a concern. Independent challenge is the additional protection.

## 3. Frozen assessment inputs and read-only execution (ASSESS-02)

Assessment is separate from DefaultOrchestrator.run/resume. Reuse the
existing parser, roadmap semantic/raw digests, authoring-guide resolution,
prompt lookup rules, structured adapter and authentication conventions.
Do not instantiate a Workflow controller that writes state or performs
execution admission. Resolve inputs and validate configuration before
starting an assessment.

Use the configured roadmap's base branch. Read the exact locally available
`refs/remotes/origin/<base>` commit; for an entirely local repository with
no origin, use the explicitly named local base ref, and label it local-only.
Fail if the expected ref is absent/ambiguous. Do not silently fetch, switch
branches, rebase, reset or use a candidate worktree. Record the commit,
repository identity, source-ref provenance and the fact that a remote
tracking ref is a local observation, not a live GitHub merge proof. An
operator can fetch/pull before assessing. Freeze the chosen commit for all
passes even if the source ref advances during the operation. The roadmap
and guide are separately frozen raw inputs, so an operator may assess an
uncommitted draft roadmap without committing it to the base. Never treat
uncommitted source or architecture changes as verified base evidence.

Create a private assessment-only source view outside the target checkout
and Workflow worktrees, from exact Git tree objects at that commit. Use
bounded tree/object reads, path validation and immutable manifest/digests;
materialize regular tracked files without executing project code, hooks,
filters, submodules or arbitrary archive entries. Do not follow symlinks
outside the source view; record unsupported/missing content explicitly and
fail or mark affected conclusions unknown when evidence cannot be read.
No target Git metadata writes, no network Git mutation and no copied
credentials, local untracked secrets or ambient fixture exports. The
supported read-only structured agent adapter uses its enforced read-only
execution policy and unique private task artifacts. A model prompt alone
is not isolation. Reuse existing adapter sandbox/approval restrictions;
do not grant full-access or new privileges. Prove source snapshot
consistency before and after each invocation; if changed, stop. Bounds on
snapshot files/bytes, individual file reads, prompt/response bytes,
assessment duration and invocation attempts must be explicit, tested and
fail closed (use existing bounded readers where suitable). No unbounded
retry or silent truncation of required evidence.

Use an independent private assessment lock and unique assessment ID.
Assessment owns only its artifact directory and temporary source view.
It must not acquire authority to mutate the Workflow or its runner lock.
Read existing Workflow state, if present, only as a bounded consistent
snapshot for protected PR identification; never edit, recover, migrate,
delete or replace it. A concurrent Workflow or changing state is not
permission to operate on its worktree. Mark observations as of the
captured state digest; a proposal remains advisory and must be reconciled
against live state before use. Missing state and a roadmap status label
are not proof of a merge. Malformed/foreign state stops proposal generation.
Do not claim authentication to unrelated agents or live GitHub qualification
is required for a read-only assessment. Preflight only selected assessment
adapter identities, using existing credential-safe diagnostics.

Each invocation runs a finite ordered set of tasks with independent
admission budgets and recorded input/output pins, selected adapter/model,
process identity and outcomes. A worker failure, timeout, malformed
response or interruption preserves partial evidence; no partial result may
be promoted to a complete report. Cancel/quiesce workers using the existing
process/session identity conventions. Initially restart with a new unique
assessment ID, not replay incomplete tasks or reuse stale responses; an
uncertain surviving assessment process must be reconciled before reusing
its directory or launching another assessment for the same input.
A failed or aborted assessment must not consume Workflow budgets or affect
the next PR selection. All tests use disposable Git repositories, state
directories and deterministic structured adapters. No live model credentials
or test mutations to the active workflow.

## 4. Roadmap-wide multi-pass analysis (ASSESS-02-B)

Default to all roadmap entries for context; assess every unfinished PR.
Explicit `--pr ID` assesses only that exact PR, including its prerequisite
and dependent context, without declaring other PRs assessed. Unknown or
case-mismatched IDs fail without invocation. For declared DONE or saved
started/completed PRs, report observed status and protected identity;
they may provide evidence/context and diagnostics but are not automatically
editable proposal targets. If a declared DONE item is unverified, identify
the uncertainty rather than promote it to actual completion. Assess future
PRs on the actual frozen base plus projected acceptance contracts from
earlier entries, never invented future APIs or implementation.

Use these ordered passes (not one enormous prompt):

1. Roadmap-wide inventory: logical PRs, responsibility/contract graph,
   current vs projected invariants, shared checks, known missing
   prerequisites and questions. Preserve exact ID references.
2. One bounded structured assessment per selected eligible PR, in roadmap
   order, with its exact definition, relevant inventory and prerequisite
   evidence; retain explicit not-assessed records for protected/unselected
   entries. Assess a future PR conditional on its predecessors, not as
   though they have merged.
3. Reconciliation: compare the assessments and graph; identify missing or
   misordered prerequisites, overlapping ownership, duplicate work,
   incompatible contracts, unsafe intermediate states and viable
   independent decomposition. Reference original per-PR records; do not
   discard an unresolved obligation or silently reinterpret a prior verdict.
   Explain discrepancies and distinguish blocked, conditional and ready
   candidates. A complete report requires every selected task plus the
   reconciliation to finish and validate; never infer completeness from
   file existence.

Keep task prompts and reports bounded by using exact locators and compact
validated indexes rather than duplicating full historical artifacts.
If the full graph cannot be reconciled within explicit bounds, report
INCOMPLETE and do not issue a purportedly complete proposal. No parallel
assessment in the initial implementation. A later empirical calibration
feature may correlate dimensions with review/correction history, but
no learned weights, automatic thresholds or claims of reduced correction
cycles are part of this delivery.

## 5. Candidate roadmap generation (ASSESS-03)

A full, successful assessment can produce a proposed roadmap in canonical
v2 Markdown plus a machine-readable acceptance-transfer report. Only
produce a candidate when the proposal is structurally complete. A
no-change assessment may report RETAIN without writing a duplicate roadmap.
A single-PR assessment may describe a local split and its downstream
dependency effects but must not claim a full-roadmap candidate is
qualified; require full assessment for a full replacement proposal.

Validate candidate bytes through the production roadmap parser and
validator. For the initial implementation support conservative ordered
decomposition: preserve existing IDs/order and protected PR definitions;
new parts are contiguous, begin with the retained original ID and depend
on their predecessor. Transfer dependencies on an original PR to its
final part. Preserve the original base branch, shared checks, command
timeout, merge policy, fixture requirements and existing scope constraints.
Use a proposed revision identifier, keep original statuses on protected
entries, and never mark an added PR complete. Each original acceptance item
has a one-to-many mapping to specific new acceptance item indices in its
group, with rationale; retain original checks in order, record any
explicitly justified deferred newly introduced check at its first
implementable part and retain it thereafter. No established check,
coverage/security floor or qualification obligation may be removed or
weakened. Scope expansions, removing/reordering old IDs, cross-group
obligation transfers or changes to already-started/completed PRs are
recommendations requiring explicit operator design/reconciliation, not
automatically generated executable changes. Reject missing/duplicate/out-
of-range mappings and invalid dependencies, status, scope or check
deferrals. Reuse pure structural portions of the existing decomposition
validator where appropriate without relaxing its locked live admission
rules; a new prospective validator must work before any Workflow exists.

The acceptance-transfer report binds original/proposed semantic and raw
digests and identifies every changed goal, dependency, acceptance item,
path/check/status and rationale. It is a proposal, not an operator
approval or a `--decomposition-file` authorizing mutation. If a candidate
could later be converted to an initial-PLAN decomposition manifest, it
must still pass that policy with the operator's explicit authorization.
Semantic equivalence is an operator and independent-review judgment;
structural validation cannot prove equivalent natural-language meaning.
When no valid candidate can encode the recommended change, preserve
the findings and actionable alternatives without emitting a misleading
roadmap. Never overwrite the authoritative file or create a PR on the
operator's behalf.

## 6. CLI, configuration and artifacts (ASSESS-04)

Proposed public invocation:

```bash
grind assess
grind assess --conf grind.toml
grind assess --roadmap docs/ROADMAP.md --guide docs/PR_GUIDE.md
grind assess --pr PR-003
```

Use the existing CWD-relative paths, TOML precedence, guide resolution,
strict argument validation and exact PR IDs. No `--force`, merge-mode
override or execution/resume behavior. No need to execute `grind init`
or to have an existing state file. The command is active (it invokes a
model) and distinct from offline `grind explain`.

```toml
[steps.assess]
adapter = "codex"
# Illustrative identity; use a model accepted by the installed adapter.
model = "gpt-6-sol"
reasoning_effort = "high"
max_attempts = 3
```

Use existing strict adapter/model/effort/routing validation (initially
only a supported read-only adapter). Omitted table inherits the effective
PLAN identity, reasoning level, routing and attempt limit; explicit
table inherits scalar defaults and defines its own routes, consistently
with BLOCKER. Limits apply per assessment task within that assessment
run, independent of Workflow counters. Count every admitted invocation
including invalid responses; never reset attempts during recovery.
Configuration and routing fingerprints for assessment are separate from
Workflow identity/admissions; absent settings leave existing defaults
and historic fingerprints unchanged. Adding assessment-only settings
cannot change workflow attempt-limit keys or budget-increase proof.
No automatic fallback to a coding adapter, alternate model or more
permissive execution policy. Include the assessment adapter in appropriate
explicit authentication/config diagnostics without refreshing credentials
on ordinary `explain`.

Store private artifacts under the existing repo/roadmap-specific XDG
state root, in a separate `roadmap-assessments/<assessment-id>/` directory.
This may create assessment storage even when state.json does not exist;
it must not create the Workflow state file. Retain source/roadmap/guide
and prompt pins, schema/rubric version, effective adapter identity,
task journals, structured responses and report status. Minimum operator
outputs:

```text
roadmap-assessments/<assessment-id>/
  inputs/
  attempts/
  pr-assessments/<exact-pr-id>.json
  assessment.json
  summary.md
  ROADMAP.proposed.md       (only after successful proposal validation)
  acceptance-transfer.json (only with a valid candidate)
```

Use private file permissions, bounded atomic writes and immutable
attempt/terminal evidence; no symlink traversal, path collision or
arbitrary agent-authored output path. Only the orchestrator publishes
report/proposal files from validated structured output. Do not persist
credential values in ordinary journals, prompts or diagnostic summaries;
protect private raw adapter artifacts using existing conventions. Redact
control characters and sensitive values from stdout/logs. Do not expose
a partial proposal as an accepted terminal result: stage candidate
artifacts privately and publish their completion index atomically after
all pins validate. Interrupted attempts remain visibly INCOMPLETE.

Print the overall status, frozen base/roadmap identity, counts and
per-PR dispositions, key rationale, uncertainties and report paths to
stdout. Exit 0 for a complete valid assessment even if recommendations
include BLOCK or DECOMPOSE; exit 2 for failed/incomplete assessment or
input/validation refusal, and 130 on interruption. Distinguish
recommendation from execution failure in logs and JSON. A complete
assessment may have no executable proposal because changes need operator
decisions. `grind explain -c roadmap -d` may display the latest validated
assessment pointer, base/definition match or stale status and report path;
it must not invoke an assessor, query a service, create state or imply
the report authorizes execution.

Document review, amendment and rerun workflow, including how to read
the proposed roadmap and transfer report, what is and is not proven,
and how to assess before committing a first roadmap.

## 7. Initial PLAN admission (ASSESS-05, ASSESS-05-B)

Integrate the same validated per-PR rubric into newly executed initial
PLAN responses, after the standalone feature has landed. This is a
preventive gate against an optimistic planner returning READY, not a
mandatory requirement to have run the standalone command first.
Evaluate the exact worktree/base, roadmap, frozen guide, current
operator instructions and candidate plan. Preserve the raw response;
store assessment and derived disposition as pinned evidence. Version
the new PLAN schema and structured examples; REPLAN and historical
PLAN/REPLAN/BLOCKER/recovery readers retain support for existing pins.
Do not retroactively demand an assessment of an already admitted plan
or rewrite historical results, attempt limits, manifests or guide pins.
Update core prompts as well as the packaged guide so explicit older
guide overrides cannot bypass the required assessment. No guide hash
change may silently be imposed on an active Workflow.

ASSESS-05 implements the structured initial PLAN contract, validation,
deterministic policy, preserved blocked-result evidence and diagnostics.
When a new initial plan is READY but contains a proven unresolved
indispensable decision/unavailable required oracle, policy blocks it;
do not enter CODE. Use the existing functional PLANNING_BLOCKED /
BLOCKER / operator recovery route with specific reason and evidence,
not a fabricated execution failure. DECOMPOSE requires explicit
operator roadmap authorization; a BLOCKER may offer compatible mitigation,
never change the roadmap. CHALLENGE is not a pass. Until the independent
assessor is available, return a clear operator-required planning stop
for mandatory challenge rather than automatically accepting a risky plan.
For assessments classified RETAIN with no contradictory evidence,
the existing valid detailed-plan gate still applies. A malformed
assessment is a protocol failure and uses bounded structured retry;
it is not a successful plan or an independent verdict. Distinguish
functional rejection from adapter failure. Preserve old recovery
admission semantics; no plan accepted before this feature is invalidated.

ASSESS-05-B supplies a separate read-only independent assessment of a
candidate initial plan before CODE. Use a distinct invocation (fresh
context), the same pinned inputs and candidate plan/assessment, with
instructions to challenge omissions, concern classification,
dependencies, oracle feasibility and essential-vs-avoidable complexity.
Do not merely request agreement with the planner. The assessor returns
a strict assessment and a reasoned ACCEPT or BLOCK recommendation.
Only a complete, valid assessment grounded on the same inputs and
satisfying policy can authorize ACCEPT. It cannot override an
indispensable decision, unavailable required check or DECOMPOSE
requiring an operator amendment; a claimed indivisible concern must
have concrete evidence. Disagreements, missing evidence or inability
to safely qualify remain a planning block, not a waiver. Do not add
unbounded planner/assessor cycles. If a revised plan is needed, obtain
a fresh normal planning attempt using existing bounded recovery rules.

Expose a risk-based challenge policy (default challenge high/uncertain
cohesive candidates) and an operator-selectable always-challenge mode.
The optional independent assessor uses the assessment adapter
configuration, with a distinct bounded per-PR admission budget; if
disabled/unavailable, a required challenge remains blocked, never
implicitly accepted. Persist the candidate/assessment identity, source
PLAN attempt, current worktree fingerprint, assessor process identity,
selected configuration, verdict and immutable receipt before allowing
CODE. Use an explicit journaled pre-code stage or equivalent durable
checkpoint with defined recovery semantics; no change to the meaning of
existing CODE/REVIEW/WAIT_CI/WAIT_MERGE stages. The plan is not active
until the required challenge is satisfied. Bind acceptance to the
exact candidate; changed plan, roadmap, guide or worktree invalidates
qualification. Reconcile interruption before launch, after result
persistence and before admission; no double worker, budget reset or
bypass using `run --pr`, `resume`, a forced restart or legacy state.
No independent assessment may mark code review or CI passed.
Expose the last assessment and admission rationale in
`grind explain -c state -d`; keep the existing commands' offline nature.

## 8. Delivery and qualification

This feature can be developed using the installed native CLI without
fixture-enabled execution or the new assessor itself. The documentation
PR is an external prerequisite, not an automatically completed roadmap
item. Keep the existing fixture roadmap and sandbox roadmap unchanged;
use the separate assessment roadmap and state identity. Do not start a
competing workflow against the same active checkout. Use an explicitly
selected roadmap and a quiescent separate checkout when appropriate.

ASSESS-01 establishes the schema/rubric and pure validation; ASSESS-02
builds isolated bounded task execution/evidence; ASSESS-02-B adds
whole-roadmap multi-pass analysis; ASSESS-03 adds structurally validated
proposals; ASSESS-04 exposes CLI/configuration/artifacts; ASSESS-05 adds
structured initial PLAN admission; ASSESS-05-B adds independent challenge
and recovery. Retain the standard quality gate, mandatory local checks,
coverage floor, dependency/security/packaging tests and independent
review for every increment. No required infrastructure may be skipped to
claim qualification. Use deterministic test adapters and disposable Git
repositories for CI; do not claim an unperformed real-model pilot.
A later live pilot and empirical calibration may use historical attempt,
review and correction data with explicit operator authorization.
