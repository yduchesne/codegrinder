# Codegrinder core metrics roadmap

version: 2
roadmap-revision: metrics-core-r1
base-branch: main
command-timeout-seconds: 7200
merge-mode: auto
required-checks:
- quality

<!--
Scope: durable local Step Attempt metrics and initial grind CLI visualization.
This requirements PR does not implement metrics or change runtime behavior.
The requested behavior and the concrete design proposed for its implementation
are distinguished in METRICS-CORE-01. Review this contract before execution.
Every work item is PENDING; an annotation is not implementation or merge evidence.
Prometheus export, Grafana configuration and convenience dashboards belong to
GRAFANA.md, a separate deferred roadmap whose design will be revised later.
Source mapping was checked against main d5c5945d53971d3275af802190fa3739ebaca4f9.
-->

## METRICS-CORE-01: Establish versioned attempt event and accounting contracts

### Status
PENDING

### Goal
Establish typed, validated contracts and a concise public reference at the new
`docs/METRICS.md`. This PR defines and tests the interchange format; it does not
append events, invoke agents, change orchestration, or expose a command.

**Requested behavior.** Keep JSONL event files beneath the local state directory,
with repository, PR, step, attempt count, start, end, duration and outcome. Use a
start/finish pair for each Step Attempt, including coding attempts, without
copying the verbose coding activity stream. Identify Correction Cycles and
agentic steps; agentic means involving an LLM invocation. Record the provider,
model, reasoning effort, token consumption and token prices when observable.
Roll files by a configurable size with a sensible default around 128 MB. Provide
initial visualization through `grind metrics [options]`, useful help and examples,
and relative `--since` / `--until` values using seconds, minutes, hours and days.

**Design proposed by this roadmap.** The schema, exact field names, count scope,
128 MiB interpretation, durability and replay rules, pricing configuration,
query semantics and individual CLI options below make those requirements
implementable. They are decisions proposed for review in this requirements PR,
not claims that every detail was separately agreed in the earlier discussion.
After this roadmap is approved, these are the implementation contract. The first
PR materializes it in types, schema, fixtures and documentation; it must not
delegate the major choices to the coding agent or quietly redefine them.

**Common execution rules.** Each work item follows `AGENTS.md`,
[Roadmaps](../../ROADMAP.md), [Terminology](../../TERMINOLOGY.md),
[Architecture](../../ARCHITECTURE.md), and the
[effective planning authoring guide](../../../.codegrinder/prompts/pr_planning_authoring_guide.md).
Generate a bounded detailed plan from the actual base revision, including
source mapping, meaningful positive/negative/boundary tests, a preauthorized
decision and exception matrix, continuous execution, and completion evidence.
All unmarked local Checks are agent-owned completion gates and independent
orchestrator VERIFY gates. The existing hosted `quality` check remains mandatory;
this roadmap adds no host-only gate and does not weaken existing fixture or
coverage requirements. Publication, independent review and merge remain owned
by Codegrinder. A necessary change outside Allowed Paths requires an explicit
scope amendment, not a broad refactor or a weaker check.

**Event contract.** Use schema version `1`, UTF-8 JSON objects, one complete
newline-terminated object per record, and only `ATTEMPT_START` and
`ATTEMPT_FINISH` event types. The following fields are present in the versioned
contract; nullable values mean unavailable evidence, not zero.

| Fields | Meaning and invariants |
| --- | --- |
| `schema_version`, `event_type`, `event_id` | Versioned event identity. An event ID is stable for one attempt and event type across retries of the append operation. |
| `workflow_id`, `repo_name`, `roadmap_path` | The existing repository-plus-roadmap state namespace and human-readable repository name and roadmap path; repository basename alone is not identity. Do not change `cli.state_directory()` hashing. |
| `roadmap_revision`, `roadmap_sha256`, `configuration_revision` | Provenance pinned for the attempt, not values looked up from current files during a later read or replay. |
| `pr_id`, `pr_cycle_id`, `generation`, `github_pr_number` | Exact logical roadmap PR ID, a durable execution-cycle identity, and the existing forced-selection generation; generation is zero for the initial cycle. The optional GitHub number is a separate observation and never substitutes for the logical ID. |
| `step_id`, `stage`, `attempt_id`, `attempt_count` | Canonical logical step, exact stage and existing journal attempt ID. The count is a one-based ordinal of journaled invocations of that logical step within the PR Cycle, including preparation failures before agent admission. |
| `correction_cycle` | Zero for initial execution and a positive ordinal for a Correction Cycle, frozen when the attempt begins. It is meaningful together with workflow and PR Cycle identity. |
| `agentic`, `adapter`, `provider`, `model`, `reasoning_effort`, `identity_source` | Intended execution mode and the effective routed identity snapshotted at START, with provenance and nulls for unavailable values. These identify the outer step; separately observed child-model usage must not be relabeled as that model. |
| `agent_attempt_number` | Nullable actual admission/budget/routing number from existing agent admission evidence. It can become known at FINISH; it is not the journal ordinal and is never incremented by metrics. |
| `started_at`, `ended_at`, `duration_ms`, `observed_at` | UTC RFC 3339 timestamps and nonnegative elapsed milliseconds. START has null end/duration. FINISH records proven end/duration when available; observation of recovery is not proof of the original end time. |
| `outcome` | START has null outcome. FINISH carries journal status and the separate execution status, functional outcome, verdict, failure category and error code when supported by existing `StepResult` evidence. |
| `usage`, `pricing`, `cost` | Structured accounting, coverage, sources and snapshots. Agentic START has pending/unknown accounting; FINISH contains available accumulated evidence. Non-agentic accounting is explicitly not applicable. |

START and FINISH share the frozen identifying and start context. FINISH is
self-contained, so it remains interpretable if START is absent from an imported
selection of files. Terminal outcome, actual admission evidence, observed GitHub
number and final accounting are finish-time observations, not rewrites of the
START payload. Never place prompts, code, raw tool output, credentials or
provider error bodies in metrics records.

Use existing logical step mappings: PLAN and REPLAN share `plan`; CODE and
CODE_FIXUP share `code`; BLOCKER, REVIEW, VERIFY, PUBLISH, WAIT_CI and WAIT_MERGE
map to their lowercase names. The agentic stages are PLAN, REPLAN, CODE,
CODE_FIXUP, REVIEW and BLOCKER. The others are non-agentic. An early launch
failure remains an agentic-mode attempt but does not prove that an LLM call was
made. Keep metrics `attempt_count` separate from `step_attempt_counts`, attempt
budgets and route thresholds. A retry in the same Correction Cycle increments
the journal ordinal without allocating a new Correction Cycle.

Snapshot the current correction ordinal before an attempt can change `fixups`.
A failed VERIFY or review that triggers REPLAN belongs to its original cycle;
the ensuing REPLAN and its CODE_FIXUP belong to the new one. A forced fresh PR
Cycle has a new `pr_cycle_id` and generation even when its logical PR ID and
correction ordinal are reused. Existing forced branch names, attempt IDs,
budgets and recovery behavior remain authoritative.

At START, resolve the already-supported routing schedule without consuming an
admission. Preserve that effective identity and verify its relationship to the
later durable admission. Do not add a Codex `provider` configuration key:
the current Codex adapter name alone does not prove a provider. Unknown provider
metadata stays null with an explanation. Actual call identities reported later
can be recorded in usage provenance without retrospectively rewriting START.

Use a monotonic clock for same-process elapsed time. Preserve UTC wall timestamps
for correlation, but do not compute a reliable elapsed duration from a clock
jump or from time spent offline. Recovery may close an attempt with a known
reconciliation status while `ended_at` and `duration_ms` remain null and
`observed_at` records the reconciliation. An unmatched START means completion
was not recorded; neither the reader nor the CLI may invent a finish, failure
or running-process claim. WAIT_CI and WAIT_MERGE attempt durations measure each
poll invocation, excluding sleeps between polls.

**Durability and compatibility.** The existing journal and `state.json` remain
authoritative workflow evidence. Persist immutable event payloads and pending
delivery evidence with their corresponding attempt state before appending.
Append failure produces a bounded diagnostic and pending replay; it must not
change the step result, consume another agent slot, replay a completed external
operation or reset recovery. Reconcile journal/state divergence using existing
authority rules. Replays use the original payload and event ID. Duplicate
physical records may occur at a crash boundary, but readers count an identical
event once and reject conflicting payloads for the same ID. Do not claim an
atomic transaction across state and JSONL or universal exactly-once writes.

Store segments in `<state_dir>/metrics/events/` using monotonically increasing,
zero-padded segment numbers and a `.jsonl` extension. The newest segment is the
active file. Serialize append/rotation using the existing single-runner owner
and a narrow internal writer synchronization seam for concurrent step callbacks.
Use private directory/file permissions, fsync completed writes, and durable
segment creation. Never append after an unterminated crash tail: retain that
tail, report the incomplete record, and start a new segment. No historical
segment deletion or retention policy is introduced. Readers tolerate the final
unterminated fragment of a segment as incomplete evidence and identify it in
diagnostics; malformed complete lines and conflicting identities are errors.

`[metrics.events].max_bytes` is a positive integer byte count, defaults to
`134_217_728` (128 MiB), and is independent of verbose logging settings. Reject
booleans, zero, negative values, strings and unknown keys. Rotate before the
next complete append would exceed the target; an individually oversized record
occupies its own segment intact and the next record starts another. Changed
limits apply to subsequent writes, without rewriting old data. Metrics settings
and price edits must not reset budgets or invalidate established workflow
evidence; preserve existing raw configuration provenance and compatibility
rules while keeping observational settings out of execution-policy comparisons.

Do not fabricate historical events for attempts completed before instrumentation.
Legacy journals without a metrics snapshot remain readable by existing recovery;
do not infer their old routing, prices, cycle identity or precise end time from
current configuration. New instrumented attempts have full identity and replay
support. An interrupted instrumented attempt retains its original snapshots on
resume, including after configuration changes.

**Accounting contract.** Accumulate all observable LLM invocations inside one
journaled Step Attempt and emit the aggregate on its FINISH. Internal turns,
tools, streamed messages and coding activity never become additional metrics
events. Preserve usage already observed before failure or cancellation. Keep
per-provider/model breakdowns when visible calls use different identities.
Preflight model probes, standalone diagnostics and other LLM calls outside the
journaled step execution are outside this initial accounting scope; document
that these metrics are not a complete provider billing ledger.

Normalize non-overlapping billable categories for uncached input, output,
cache reads and cache writes where the protocol supports them. Retain reasoning
tokens as a detail/subset when already included in output. Record units and
category semantics; never sum cumulative snapshots as if they were deltas or
count parent totals and included child/subagent totals twice. A total is complete
only when source evidence establishes complete coverage and category relations.
Versioned adapter fixtures and primary protocol references must substantiate
normalization; an unrecognized or changed provider shape yields unavailable or
partial accounting, not a guessed count or changed step verdict.

Track `COMPLETE`, `PARTIAL`, `UNAVAILABLE` and `NOT_APPLICABLE` accounting coverage,
with a pending state at START. Unknown counts/prices/costs are null; observed zero
is zero. Hidden internal retries, compaction or subagent calls prevent a claim
of complete attempt usage unless the reported aggregate explicitly includes
them. Preserve source adapter/version, whether counts are cumulative or per
call, visible scope, and the reason coverage is incomplete. Keep adapter-reported
monetary values separate from a Codegrinder estimate; a model-catalog estimate
is not an invoiced provider charge.

Price snapshots contain provider/model, currency, a positive token unit, rates
for the applicable categories, source and effective date/version. The proposed
local configuration is `[[metrics.pricing.rates]]`, with exact `provider` and
`model`, `currency`, `effective_at`, `source`, and optional decimal-string
`input_per_million`, `output_per_million`, `cache_read_per_million` and
`cache_write_per_million` fields. Input here means uncached input; the unit is
1,000,000 tokens. A missing category rate remains unknown. For an exact identity,
select the latest rate effective at or before attempt start; duplicate identities
at the same effective timestamp are invalid. Pin the rate set/revision at START,
including the selection basis for later-observed child calls. No network price
lookup, model alias guessing, currency conversion or hardcoded live price catalog
is required. Known vendor-provided prices may also be retained with their actual
source; they must not overwrite the configured estimate or claim billing proof.
Use decimal arithmetic, keep partial subtotals explicitly partial, and never
reprice old events on a later CLI read.

**Local visualization contract.** Scope `grind metrics` to the current repository
and the roadmap selected by the existing `--roadmap` / `[plan.roadmap]` rules.
Read all segments as one history, join/deduplicate by identity, then filter whole
attempts by `started_at`. The interval is `[since, until)`; omitted since means
the beginning of recorded history and omitted until means one UTC `now` captured
at invocation. Both options accept nonnegative integer literals with `s`, `m`,
`h` or `d`; each means that duration before the same captured now, and a day is
24 hours. Also accept offset-qualified RFC 3339 timestamps and ISO dates at UTC
midnight. Reject negative, fractional, malformed or reversed bounds; equal
bounds yield an empty result. A finish outside the interval still completes an
attempt whose start is inside it. Historical incomplete data and windowed data
must be labeled accurately.

Provide overview, steps, agents, corrections and attempts views, with exact PR,
step, stage, provider, model, reasoning-effort and correction-cycle filters as
specified in METRICS-CORE-09/10. Count each attempt once, aggregate final values
from FINISH rather than summing START and FINISH, and display missing/partial
usage and pricing separately from measured zero. Averages and rates state their
eligible denominators; functional verdicts remain distinct from execution
failures. Concurrent step durations are cumulative work time, not workflow
wall time. Monetary totals remain separate by currency and evidence class.
CLI reads perform no repair, replay, workflow mutation, agent construction or
provider/network call. Remote export and dashboards are outside every CORE PR.

### Dependencies
- none

### Acceptance
- Typed event and accounting contracts plus a packaged JSON schema express the stated identities, nullable observations, lifecycle variants, coverage and price provenance without enabling recording.
- Valid START/FINISH, non-agentic, partial usage, unknown provider, correction, forced-generation and recovery-observation examples round-trip; invalid IDs, contradictory lifecycle values, nonfinite/negative numbers and ambiguous coverage fail validation.
- Contract tests prove stable identity and immutable context, separate journal ordinal and agent admission, disjoint billable categories and reasoning-token subset treatment.
- The new metrics reference and relevant existing architecture/terminology sections distinguish requested requirements, roadmap design decisions, current unavailable functionality and deferred Grafana work.

### Allowed Paths
- src/codegrinder/metrics/__init__.py
- src/codegrinder/metrics/contracts.py
- src/codegrinder/schemas/metrics-event.v1.schema.json
- tests/test_metrics_contracts.py
- tests/metrics_fixtures/contracts/**
- docs/METRICS.md
- docs/ARCHITECTURE.md
- docs/TERMINOLOGY.md

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- git diff --check

## METRICS-CORE-02: Implement local segment storage and rollover configuration

### Status
PENDING

### Goal
Implement the event writer and strict metrics storage configuration using the
contract from METRICS-CORE-01. Extend `GrindConfig` and `WorkflowContext` only as
needed to carry settings, including the existing CLI execution-context wiring.
Integrate observational-setting compatibility with
`config_identity.py` without loosening agent-budget or roadmap compatibility.
Do not wire recording into the production orchestrator yet.

The writer owns complete append, durable segment creation, serialized rollover
and incomplete-tail handling. It accepts immutable validated events; it does
not decide workflow outcome or recovery. Readers and command output remain
later work. Document the byte unit and synchronize `grind.toml.example` with
the packaged `src/codegrinder/grind.toml.example` used by `grind init`, with the
existing `[logging]` rotation behavior unchanged.

### Dependencies
- METRICS-CORE-01

### Acceptance
- Missing metrics configuration resolves to a 134217728-byte target; valid overrides load and invalid type/range/unknown-key cases report the exact configuration path.
- Public CLI integration tests prove default and explicit metrics size settings reach the execution WorkflowContext; testing only the TOML parser is insufficient.
- Boundary tests cover an append below, exactly at and above the target, a one-record oversized segment, a changed target and serialized concurrent callers; all complete records retain their bytes and order.
- Crash-injection tests cover failed append, short write, interrupted segment creation and an unterminated tail; no surviving fragment is merged into a later JSON object and retained files are not deleted.
- File/directory permissions and fsync/creation boundaries follow existing private state conventions, and no writer operation escapes the workflow metrics directory.
- A storage-only configuration change does not consume/reset a budget or rewrite historical execution provenance; existing configuration compatibility tests still pass.
- Root and packaged configuration templates remain byte-identical, and initialization seeds a valid configuration with the documented metrics size default.

### Allowed Paths
- src/codegrinder/metrics/store.py
- src/codegrinder/metrics/settings.py
- src/codegrinder/config.py
- src/codegrinder/config_identity.py
- src/codegrinder/interfaces.py
- src/codegrinder/cli.py
- tests/test_metrics_store.py
- tests/test_metrics_settings.py
- tests/test_config.py
- tests/test_cli.py
- tests/test_attempt_routing.py
- tests/test_documentation_config.py
- tests/test_initialization.py
- grind.toml.example
- src/codegrinder/grind.toml.example
- docs/CONFIGURATION.md
- docs/METRICS.md

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- git diff --check

## METRICS-CORE-03: Capture immutable context at normal attempt boundaries

### Status
PENDING

### Goal
Add a narrow lifecycle recorder at the existing `_begin_attempt`,
`_admit_agent_attempt`, `_record_step_result` and `_finish_attempt` seams in
`engine.py`. Store pending immutable event payloads in the authoritative attempt
save before asking the writer to append. Use the actual orchestrator path with
injected external adapters in tests, including failed preparation before agent
admission. Keep the default recorder inactive until METRICS-CORE-04 qualifies
recovery; tests may inject the real recorder through a bounded constructor seam.
Do not introduce a public temporary enable flag.

Add metrics-only journal ordinals and durable PR Cycle context without changing
existing admission counts, force numbering, stage transitions or selected-agent
rules. Resolve identity using the existing pure routing logic; record the
admitted identity separately when it becomes known. Copy Correction Cycle at
the begin boundary, before `_start_replan` can increment `fixups`.

### Dependencies
- METRICS-CORE-02

### Acceptance
- Real orchestrator tests produce one logical START per journaled invocation and one logical FINISH when a terminal result is established across the documented agentic and non-agentic stages, including repeated WAIT_CI/WAIT_MERGE polls.
- Normal success, negative functional verdict, blocked verdict, preparation failure and adapter failure preserve existing result semantics and distinguish them in FINISH.
- Abrupt interruption preserves the existing RUNNING journal and unmatched START without manufacturing terminal evidence; any evidence-supported FINISH after recovery belongs to METRICS-CORE-04.
- Retry and routing escalation tests prove metrics ordinals include pre-admission failures while actual budget/routing numbers and limits retain their old behavior.
- Tests covering a triggering VERIFY/review, REPLAN, CODE_FIXUP and a retry within the correction prove that both events retain the cycle and selected identity captured at START.
- Hundreds of coding progress/tool/stream events still yield only the attempt START/FINISH metrics pair; instrumentation does not subscribe the metrics writer to verbose activity logs.
- Injected metrics append failure leaves the authoritative result and external side-effect count unchanged, retains the pending payload and emits a bounded diagnostic.

### Allowed Paths
- src/codegrinder/metrics/lifecycle.py
- src/codegrinder/engine.py
- src/codegrinder/interfaces.py
- tests/test_metrics_lifecycle.py
- tests/test_engine.py
- tests/test_attempt_routing.py
- tests/test_step_results.py
- docs/METRICS.md
- docs/ARCHITECTURE.md

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- git diff --check

## METRICS-CORE-04: Qualify replay, recovery and forced-cycle identity

### Status
PENDING

### Goal
Complete the crash/recovery integration and activate local recording by default
for new attempts only after its tests pass. Reconcile pending metrics through
the existing authoritative state and attempt-journal save rules, including
`recovery_runner.py`, coding recovery and `selection_override.py` supersession.
Do not use metrics as permission to rerun a workflow operation.

Persisted START/FINISH payloads are immutable. A crash after append but before
delivery acknowledgement may replay an identical event; a crash before append
must replay the same intended event. A recovered or superseded running attempt
may close only with evidence-supported status and timing. Preserve completed
history when force starts a new generation and keep its correction ordinals
distinct. Legacy records lacking metrics context require no invented backfill.

### Dependencies
- METRICS-CORE-03

### Acceptance
- Deterministic crash-boundary tests cover state saved before audit file, pending event before append, append before acknowledgement, rotation between START and FINISH, and repeated recovery; each logical event retains its original identity and payload.
- Recovery with a changed model, provider/effort configuration or size limit never recalculates historical identity or overwrites the attempt's persisted accounting evidence.
- Known terminal evidence replays its original finish; missing original end evidence leaves end/duration null and reports observation time without fabricating a process exit.
- Forced restart and supersession tests preserve old records, allocate a distinct PR Cycle/generation, and never conflate initial and corrective attempts across generations.
- A metrics failure during recovery/publication/merge does not replay the completed operation, change its workflow result, bypass a live-process check or consume another agent admission.
- Legacy workflows retain existing recovery behavior without synthetic metrics; newly instrumented default production execution records and replays its lifecycle successfully.

### Allowed Paths
- src/codegrinder/metrics/lifecycle.py
- src/codegrinder/metrics/store.py
- src/codegrinder/engine.py
- src/codegrinder/recovery_runner.py
- src/codegrinder/coding_recovery.py
- src/codegrinder/selection_override.py
- tests/test_metrics_recovery.py
- tests/test_recovery.py
- tests/test_coding_recovery.py
- tests/test_selection_override.py
- docs/METRICS.md
- docs/ARCHITECTURE.md

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- git diff --check

## METRICS-CORE-05: Add provider-neutral usage collection within attempts

### Status
PENDING

### Goal
Add an optional normalized usage-observation seam to `StructuredTask` and
`CodingTask`, with an attempt-local accumulator and durable observation summary.
Preserve existing structured PLAN/REVIEW/BLOCKER results and `CodingResult`
behavior; do not add fields to LLM-authored response schemas. Wire collector
lifetime through actual orchestrator attempt execution and exception paths.

Normalize call identities, delta/cumulative semantics, duplicate observations,
category relationships, sources and coverage. Accumulate visible usage before
failure and persist a summary often enough to retain completed observed calls
across interruption. This internal persistence is not another event type and
must not store raw content. Vendor-specific parsers remain METRICS-CORE-06/07.
Until supported evidence arrives, FINISH correctly reports unavailable usage.

### Dependencies
- METRICS-CORE-04

### Acceptance
- Optional observation callbacks leave old adapter/test-double call sites and structured-result validation compatible, including adapters that report no usage.
- Tests cover multiple calls, duplicate cumulative snapshots, deltas, reset/conflicting counters, mixed models, cache categories and reasoning-as-output-subset without double counting.
- Failed, timed-out and cancelled attempts preserve already observed usage with truthful coverage; missing/invalid usage does not alter the workflow verdict.
- Recovery reads the original persisted accounting summary and cannot create a complete total from a partial stream or current configuration.
- Actual orchestrator tests prove internal observations create no extra metrics JSONL events and preflight/standalone diagnostic calls are outside step accounting.

### Allowed Paths
- src/codegrinder/metrics/usage.py
- src/codegrinder/metrics/lifecycle.py
- src/codegrinder/interfaces.py
- src/codegrinder/engine.py
- tests/test_metrics_usage.py
- tests/test_metrics_lifecycle.py
- tests/test_metrics_recovery.py
- tests/test_adapters.py
- docs/METRICS.md

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- git diff --check

## METRICS-CORE-06: Collect supported Codex usage evidence

### Status
PENDING

### Goal
Implement usage extraction for `CodexCodingAdapter` and the structured
`CodexAdapter` used by PLAN/REPLAN/REVIEW/BLOCKER. Inspect the supported native
CLI protocol and retain sanitized, version-identified evidence fixtures plus
primary source references in `docs/METRICS.md`. Coding already consumes JSON
events; structured execution currently uses schema-constrained output files and
needs a compatible machine-readable usage path. Preserve those response files,
read-only permissions, process health checks, timeouts and recovery hooks.

Extract only protocol-supported counts, category relations and provenance.
Unknown protocol variants or hidden calls yield partial/unavailable coverage.
Do not infer a provider or a billing price from the adapter name. This PR does
not add a provider-specific pricing catalog or require paid/live requests as a
test gate.

### Dependencies
- METRICS-CORE-05

### Acceptance
- Versioned supported-protocol fixtures exercise real parsers for coding and structured steps, including multi-turn success, failure after observed usage, missing usage and malformed/unknown usage shape.
- Input/cache/output/reasoning mapping and cumulative-versus-delta handling are supported by cited primary protocol evidence; absent subagent/compaction coverage is visible.
- Structured planning, review and blocker response contracts remain unchanged while usage reaches the enclosing attempt FINISH through the normalized seam.
- Provider remains unknown unless supported evidence establishes it, and tests prove no invented token rate, charge or complete billing claim.
- A credential-free fake native executable drives the actual subprocess/parser path for success and interruption; existing coding recovery and structured adapter tests still pass.

### Allowed Paths
- src/codegrinder/adapters/codex.py
- src/codegrinder/adapters/codex_coding.py
- src/codegrinder/metrics/usage.py
- tests/test_metrics_codex.py
- tests/test_codex_coding.py
- tests/test_adapters.py
- tests/metrics_fixtures/codex/**
- docs/METRICS.md

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- git diff --check

## METRICS-CORE-07: Collect supported Pi usage and monetary evidence

### Status
PENDING

### Goal
Implement Pi accounting from supported JSON/session evidence in `adapters/pi.py`.
Use versioned sanitized fixtures and primary protocol references, preserving
the current coding completion and provider/model validation rules. Usage
extraction must inspect the relevant accounting stream, not reuse final-report
selection that intentionally returns only the latest root assistant response.

Handle visible assistant calls, retries, compaction and subagent activity with
explicit inclusion relationships. If those calls are hidden or aggregate
coverage is unproven, report partial/unavailable coverage. Preserve monetary
fields only with their demonstrated source and units; catalog-derived Pi cost
is an estimate, not an asserted provider invoice. No live price assumptions or
new Pi-supported workflow roles belong to this PR.

### Dependencies
- METRICS-CORE-05

### Acceptance
- Real Pi parser tests cover multiple assistant turns, cached usage, retries, compaction, mixed-model/subagent observations, failure and missing/unknown accounting fields.
- Parent-inclusive aggregates and visible child records are not added twice, and fixtures with hidden child/internal calls cannot claim complete attempt coverage.
- Reported monetary values retain currency/source/evidence class; absent prices stay unknown and catalog estimates cannot appear as billed charges.
- A credential-free fake native executable exercises the real stream/process path, including interrupted partial usage, without changing CodingResult or final coding-report semantics.
- The selected provider/model/effort on lifecycle events remains the frozen outer-step identity and any differing observed call identities remain separate accounting rows.

### Allowed Paths
- src/codegrinder/adapters/pi.py
- src/codegrinder/metrics/usage.py
- tests/test_metrics_pi.py
- tests/test_adapters.py
- tests/test_coding_reports.py
- tests/metrics_fixtures/pi/**
- docs/METRICS.md

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- git diff --check

## METRICS-CORE-08: Snapshot token rates and calculate attributable costs

### Status
PENDING

### Goal
Implement the local rate-profile contract from METRICS-CORE-01 in
`metrics.pricing`, strict TOML validation and decimal cost calculation. Pin
applicable price evidence with the attempt before use, join exact observed
provider/model identities to the pinned rate set, and persist historical rate
and cost provenance in FINISH. An unknown provider cannot match an arbitrary
provider's prices merely because the model name looks familiar.

Calculate separate per-category and per-currency subtotals, preserving observed
monetary evidence beside estimates. Incomplete usage or prices give partial
cost coverage, not a complete zero or misleading overall total. Document
illustrative rate entries as examples, not current vendor quotations. Pass
loaded pricing settings through the existing CLI execution-context wiring.
Keep the root and packaged configuration examples synchronized. Price editing
must not change execution-policy compatibility or old attempts.

### Dependencies
- METRICS-CORE-06
- METRICS-CORE-07

### Acceptance
- Rate parsing rejects invalid decimal strings, nonfinite/negative rates, malformed effective timestamps, invalid units/currency, duplicate identity/date matches and unknown keys with actionable paths.
- A public CLI execution test passes an explicit rate configuration through WorkflowContext into a real attempt snapshot and FINISH estimate, using a fake external adapter without bypassing orchestration.
- Tests prove exact-identity and effective-date selection, missing/future-only rates, mixed identities/currencies, zero-valued observed rates and incomplete category pricing.
- Decimal examples verify input/output/cache charging and reasoning subset treatment without binary rounding or category double counting.
- Resume after a price change retains the original snapshot; reading old JSONL never consults current prices or fetches a network catalog.
- Source-reported charge, adapter/catalog estimate and Codegrinder estimate remain distinguishable, and partial usage cannot produce a complete attempt cost claim.

### Allowed Paths
- src/codegrinder/metrics/pricing.py
- src/codegrinder/metrics/settings.py
- src/codegrinder/metrics/lifecycle.py
- src/codegrinder/config.py
- src/codegrinder/config_identity.py
- src/codegrinder/interfaces.py
- src/codegrinder/cli.py
- src/codegrinder/engine.py
- tests/test_metrics_pricing.py
- tests/test_metrics_settings.py
- tests/test_metrics_recovery.py
- tests/test_config.py
- tests/test_cli.py
- tests/test_documentation_config.py
- grind.toml.example
- src/codegrinder/grind.toml.example
- docs/CONFIGURATION.md
- docs/METRICS.md

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- git diff --check

## METRICS-CORE-09: Read, join and query local attempt history

### Status
PENDING

### Goal
Implement the read-only multi-segment reader and query model, with no CLI wiring.
Read a stable file/byte-length snapshot so concurrent append/rotation does not
duplicate records or follow an ever-growing stream. Decode records incrementally;
retaining identity/attempt indexes for joining is acceptable, but do not load
all raw JSONL bytes at once or claim constant memory for unbounded history.

Apply schema validation and identity conflict detection, deduplicate identical
events, and assemble self-contained finishes or incomplete starts. Report final
unterminated fragments with file/line diagnostics and data-completeness context;
do not repair files. Malformed complete records, unsupported schema versions,
conflicting duplicates and incompatible START/FINISH context return a clear
error instead of presenting normal complete totals.

Implement the time contract from METRICS-CORE-01 and conjunctive exact-match
filters: PR ID (using the shared validator), logical step, exact stage, provider,
model, reasoning effort and nonnegative correction ordinal. Identity filters
refer to the frozen outer step; usage breakdowns retain their observed identities.
Unknown identity is an explicit aggregation bucket, not a match for a named
provider. Group correction results by PR Cycle as well as ordinal. Produce data
for overview, step, agent, correction and attempt views without rendering it.

### Dependencies
- METRICS-CORE-08

### Acceptance
- Cross-segment pairs, identical duplicates, FINISH-only history, unmatched START, forced generations and empty/missing event directories produce deterministic query results without modifying files.
- Joined-attempt filtering includes a finish outside the selected window and excludes a start outside it; repeated invocation with an injected fixed now gives identical results.
- Tests cover 30s, 2m, 2h and 2d for both bounds, absolute offsets/dates, the fixed-day rule, equal bounds, malformed/reversed ranges and exact boundary inclusion/exclusion.
- Known fixture totals prove each attempt is counted once, execution failure and functional outcome stay separate, incomplete attempts lack invented timing, and partial tokens/costs retain coverage and denominators.
- Corruption, unsupported version and conflicting identity cases identify the offending file/line without leaking record bodies or silently producing complete-looking totals.
- Concurrent append/rotation and an incomplete last fragment are read from a bounded snapshot; reader tests prove no state writes, repairs, provider calls or current-price lookups.

### Allowed Paths
- src/codegrinder/metrics/reader.py
- src/codegrinder/metrics/query.py
- src/codegrinder/metrics/time_range.py
- tests/test_metrics_reader.py
- tests/test_metrics_query.py
- tests/test_metrics_time_range.py
- tests/metrics_fixtures/history/**
- docs/METRICS.md

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- git diff --check

## METRICS-CORE-10: Expose terminal visualization with grind metrics

### Status
PENDING

### Goal
Expose `grind metrics [options]` through the existing argparse CLI and a small
metrics command/rendering module. Dispatch before constructing adapters or
entering execution/recovery, and reuse state-directory and configuration
selection without requiring a live provider or a running workflow. Do not
require the selected roadmap's current execution definition to parse merely
to inspect its already-recorded local history.

Use deterministic terminal tables and compact text bars when helpful. Respect
noninteractive output and do not require a GUI, dashboard server, new charting
service or new third-party runtime dependency. Each view identifies its scope,
time interval, accounting coverage and units. A normal empty result is explicit
and exits successfully; invalid options or unusable history exit with the
existing CLI error convention. Complete option help is finished in the next PR.

| Option | Contract |
| --- | --- |
| `--view` | `overview` (default), `steps`, `agents`, `corrections` or `attempts`. |
| `--pr` | One exact logical roadmap PR ID. |
| `--step` | One canonical logical step: `plan`, `code`, `blocker`, `review`, `verify`, `publish`, `wait_ci` or `wait_merge`. |
| `--stage` | One exact supported uppercase stage; distinguishes PLAN/REPLAN and CODE/CODE_FIXUP. |
| `--provider`, `--model`, `--reasoning-effort` | Exact frozen outer-step identity filters; incompatible combinations yield an empty result. |
| `--correction-cycle` | Nonnegative correction ordinal; zero selects initial-cycle attempts, and groups remain separated by PR Cycle/generation. |
| `--since`, `--until` | Whole-attempt start-time window using the documented relative and absolute forms. |
| `--roadmap`, `-r`, `--conf` | Existing roadmap/configuration selection conventions, including duplicate configuration argument errors. |
| `--help`, `-h` | Normal argparse help, available without a repository, configuration, state files or credentials. |

Overview shows attempt/completion/incomplete counts, execution statuses,
functional outcomes, known cumulative duration and usage/cost coverage. Steps
groups by logical step and stage; agents groups by selected identity and shows
observed usage-identity breakdowns; corrections groups by PR Cycle and correction
ordinal; attempts shows individual identifiers, timings, outcome and accounting.
Use known-duration counts for timing averages and avoid presenting incomplete
work, poll sleeps or concurrent cumulative durations as workflow elapsed time.

### Dependencies
- METRICS-CORE-09

### Acceptance
- The installed entry point exposes all five views and documented filters, with predictable ordering, units, missing-value labels and no terminal-control noise when piped.
- CLI tests drive the real reader/rendering path against the known history fixtures and verify substantive values for retries, corrections, failure, partial cost and missing completion.
- Current repository plus selected roadmap resolve the correct isolated state namespace; another roadmap's similarly named PRs are not mixed into the result.
- `grind metrics` is read-only with no adapter construction, auth/preflight, workflow lock mutation, replay, provider access or Prometheus/Grafana dependency.
- Empty history succeeds with useful output, while argument/data errors use exit code 2 and an actionable message; top-level help lists metrics.

### Allowed Paths
- src/codegrinder/cli.py
- src/codegrinder/metrics/command.py
- src/codegrinder/metrics/render.py
- tests/test_metrics_cli.py
- tests/test_cli.py
- docs/METRICS.md

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- uv run --no-sync grind metrics --help
- git diff --check

## METRICS-CORE-11: Complete command help, examples and packaged-user qualification

### Status
PENDING

### Goal
Finish the operator-facing help and documentation for the implemented command.
This is a bounded documentation/help and packaged-entry-point qualification PR,
not a final opportunity to implement deferred storage, recovery or accounting.
If an earlier contract is missing, identify the exact prerequisite instead of
folding an unrelated subsystem rewrite into this item.

Document every option's purpose, accepted values/formats, defaults, interaction
with other options and at least one example. Add combined examples for recent
activity, an older relative interval, an absolute interval, one PR, a corrective
cycle, one agent identity and individual attempts. Explain unknown versus zero,
coverage, estimates versus charges, start-based windows, cycle/generation scope,
poll durations, segment rollover and the boundary to deferred Grafana work.

Required examples include `grind metrics --since 2h`,
`grind metrics --since 2d --until 2h --view steps`,
`grind metrics --since 30s --view attempts`, and
`grind metrics --pr PR-001 --correction-cycle 1 --view corrections`.
Example provider/model names and prices are clearly illustrative. Keep the
reference, top-level discovery and built-in help consistent. Preserve byte
identity between root and packaged configuration templates so `grind init`
seeds the same documented settings.

### Dependencies
- METRICS-CORE-10

### Acceptance
- Both help aliases work without configuration/state/provider access, list every option with values/defaults, and include relative/absolute and combined filtering examples.
- Invalid option, invalid bound and invalid view diagnostics identify the problem and point to `grind metrics --help` without a traceback.
- Documentation examples are validated against the real parser and small deterministic history fixtures; the 128 MiB setting and every supported time suffix are covered.
- A built wheel/sdist contains the metrics modules and versioned schema; an isolated installation exercises help and one representative offline metrics query through the installed grind entry point.
- README discovery, configuration reference, getting-started guidance and the metrics reference agree on delivered behavior and explicitly leave export/Prometheus/Grafana/dashboard implementation to GRAFANA.md.

### Allowed Paths
- src/codegrinder/cli.py
- src/codegrinder/metrics/command.py
- tests/test_metrics_cli.py
- tests/test_documentation_config.py
- tests/test_metrics_packaging.py
- README.md
- docs/METRICS.md
- docs/CONFIGURATION.md
- docs/GETTING_STARTED.md
- docs/INSTALLATION.md
- grind.toml.example
- src/codegrinder/grind.toml.example

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- uv run --no-sync grind metrics --help
- uv run --no-sync grind metrics -h
- uv build
- git diff --check
