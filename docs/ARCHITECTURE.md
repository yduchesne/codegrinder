# Codegrinder architecture

Codegrinder automates an *ordered series of pull requests (PRs)* described in a Markdown roadmap. A PR is one independently reviewable unit of work. The tool is called `grind` on the command line. It coordinates specialized coding agents but keeps workflow decisions—what to work on, when changes are acceptable, and when to move to another PR—in a deterministic Python orchestrator.

The [Codegrinder terminology glossary](TERMINOLOGY.md) defines **Workflow** (the roadmap-wide durable process), **PR Cycle** (one PR's lifecycle), **Correction Cycle** (one bounded corrective round), and **Step Attempt** (one journaled invocation). These are distinct units: in particular, a PR Cycle may span multiple CLI invocations and contain several Correction Cycles and Step Attempts. This document uses those terms according to the glossary.

> **Maturity:** This is an integration pilot. Its mock-adapter and crash-window tests are not a substitute for a live, isolated Codex/Pi/GitHub acceptance test. Automatic merges should remain disabled until that test and the repository's branch protections have been verified.

## Architecture at a glance

```mermaid
flowchart TD
  CLI["grind run / grind explain"] --> Config["Configuration loader<br/>config.py"]
  Config --> Factory["Adapter factory"]
  CLI --> Context["WorkflowContext<br/>resolved paths + state directory"]
  Context --> Engine["Orchestrator protocol<br/>DefaultOrchestrator"]
  Factory --> Engine
  Selector["PRSelector<br/>SequentialPRSelector"] --> Engine
  Engine --> Plan["PlanningStep<br/>CodexAdapter"]
  Engine --> Code["CodingStep<br/>PiAdapter"]
  Engine --> Review["ReviewStep<br/>CodexAdapter"]
  Engine --> Git["Git worktrees + gh PR/CI/merge checks"]
  Engine <--> State["state.json + attempts/<PR-ID>/<attempt-id>.json"]
  Engine --> Logs["Structured operational logs<br/>+ separate agent diagnostics"]
  Recovery["RecoveryCoordinator"] <--> State
  Recovery --> Engine
```

The CLI assembles the components; it is **not** the workflow engine. The engine depends on interfaces (Python protocols), not hardcoded agent implementations. The read-only Codex planning, review and blocker instances may have different configured models/reasoning levels. All agent steps use the vendor-neutral `reasoning_effort` TOML key and normalized adapter identity; Codex translates it into `model_reasoning_effort` while Pi translates it to its native `--thinking` flag. The available levels remain harness-specific. The coding adapter is the only agent step authorized to modify the dedicated worktree. Git and GitHub evidence—not a model's declaration—decide whether a change was published or merged.

## Main interfaces and default implementations

| Contract or component | Default implementation / location | Responsibility |
| --- | --- | --- |
| `Orchestrator.run() -> int` | `DefaultOrchestrator` in `engine.py` | Execute/resume the whole roadmap; enforce stages, validation, evidence, and fail-closed stops |
| `WorkflowContext` | Immutable data class in `interfaces.py` | Supply resolved repository, roadmap, guide, state directory, configuration hash, and logging settings |
| `PRSelector.next_pr(prs, entries)` | `SequentialPRSelector` in `selection.py` | Choose the first unfinished PR, rejecting unmet dependencies; never declare a merge |
| `PlanningStep` | `CodexAdapter` in `adapters/codex.py` | Produce schema-constrained, read-only initial/correction plans |
| `CodingStep` | `PiAdapter` in `adapters/pi.py` | Implement the frozen plan in a worktree; emit structured `CodingResult` and sanitized progress |
| `ReviewStep` | `CodexAdapter` in `adapters/codex.py` | Independently inspect the published commit and return a structured review |
| `BlockerStep` | `CodexAdapter` in `adapters/codex.py` | Investigate a blocked planner result and propose a compatible mitigation or defer to the operator |
| `PreflightCheck.preflight(...)` | Both default adapters | Verify the configured harness credentials and **exact** model availability before work starts |
| Restart reconciliation | `RecoveryCoordinator` in `recovery_runner.py` | Evaluate interrupted attempts against journal, process, worktree, and GitHub evidence |
| Compatibility API | `Controller` in `engine.py` | Retain the older controller construction API; new integrations should use `Orchestrator` |

The step contracts live in `src/codegrinder/interfaces.py`. Planning, review and blocker handling accept `StructuredTask` and return validated JSON-like dictionaries. Coding accepts `CodingTask` and returns `CodingResult` (including PR/attempt identity, model, completion status, exit code, event counts, session ID if available, and restricted diagnostic-file paths). A `CodingProgress` callback provides progress **without** raw prompts or tool output. All agent step interfaces extend `PreflightCheck` and expose `identity()` so a resumed workflow can detect adapter changes.

`GrindConfig.adapters()` and `blocker_adapter()` in `config.py` construct the adapters. This is the substitution point for adapter selection: planning/review/blocker handling support Codex, while coding supports Pi **or** a separate Codex coding adapter. The adapter is resolved from the one-based attempt counter and the optional `from_attempt` schedule. Unsupported step/adapter pairs stop rather than silently switching.

## How a PR moves through the workflow

```mermaid
flowchart TD
  Start["Read roadmap + pinned inputs"] --> Resume["Reconcile interrupted attempts<br/>and previously completed PRs"]
  Resume --> Select["Select dependency-ready PR"]
  Select --> Prepare["PREPARE<br/>isolated Git worktree"]
  Prepare --> Plan["PLAN<br/>Codex"]
  Plan -->|READY| Code["CODE<br/>Pi or Codex"]
  Code --> Verify["VERIFY<br/>scope + deterministic checks"]
  Verify -->|pass| Publish["PUBLISH<br/>branch + GitHub PR"]
  Verify -->|fail with correctable evidence| Replan["REPLAN<br/>Codex correction plan"]
  Publish --> Review["REVIEW<br/>Codex at frozen HEAD"]
  Publish -. triggers concurrently .-> Hosted["Hosted GitHub Actions<br/>same published HEAD"]
  Review -->|PASS or CHANGES_REQUIRED| CI["WAIT_CI<br/>reconcile both results"]
  Hosted -. check observations .-> CI
  Review -->|STOP, eligible| Handler
  Review -. ineligible or repeated STOP .-> Stop
  CI -->|review PASS + required checks pass| Merge["WAIT_MERGE<br/>required checks + verified merge"]
  CI -->|review PASS + pending| CI
  CI -->|actionable CI failure| Replan
  CI -->|review rejected; collect CI errors and best-effort cancel| Replan
  CI -->|no actionable evidence / unsafe| Stop
  Replan -->|READY| Fix["CODE_FIXUP<br/>Pi or Codex"]
  Fix --> Verify
  Merge -->|verified| Done["DONE<br/>advance to next PR"]
  Merge -->|not merged| Merge
  Plan -->|BLOCKED, eligible| Handler["BLOCKER<br/>read-only investigation"]
  Replan -->|BLOCKED, eligible| Handler
  Handler -->|mitigation; original PLAN| Plan
  Handler -->|mitigation; original REPLAN| Replan
  Handler -->|mitigation; original REVIEW, same HEAD| Review
  Handler -->|operator required| Stop["STOPPED"]
  Plan -. invalid or no safe retry .-> Stop
  Replan -. invalid or no safe retry .-> Stop
  Resume -. conflicting evidence .-> Stop
```

A rejection never sends review findings straight to coding. Instead the orchestrator validates and pins the reviewer's proposed `review-plan-N.md`, persists its reference in `feedback-N.json`, asks the planner for `plan-fixup-N.md` incorporating the previous plan, feedback, code, tests, decision matrix, and stop conditions, and only then permits `CODE_FIXUP`. Verification failures follow the same replan-first principle. Independent `max_attempts` budgets for plan, code, review and blocker handling bound agent invocations throughout each PR Cycle, including Correction Cycles; exhausting a required budget blocks further execution (see [Terminology](TERMINOLOGY.md#execution-hierarchy)). The selector does not advance until the corresponding GitHub PR is **confirmed merged** on the expected base; status words such as `DONE` in Markdown are only hints requiring reconciliation.

The CLI statically validates **all** configured routes at load time and preflights the **currently selected built-in adapter** at the journaled stage boundary immediately before each agent admission, including fixed-adapter configurations. Legacy fixed-adapter library integrations may retain startup preflight. Codex checks login and makes an ephemeral read-only model probe; Pi checks authentication and runs a no-tools/no-session model probe, rejecting unexpected provider/model substitution. Recognized transient provider failures and model probe timeouts at any agent stage enter a durable, bounded exponential backoff window before admission; all other failures stop without model substitution. Model probe deadlines are configurable independently from coding. A failed preflight before any agent admission/launch can be retried only after locked journal, admission, worktree and pinned handoff reconciliation; automatic recovery uses the same proof before probing and again before restoring the stage. Legacy `STOPPED` preflight checkpoints can be recovered by that same proof; failed journals are preserved, and no attempt budget is reset. `grind explain` performs **none** of these agent or GitHub operations.

Explicit provider insufficient-balance evidence is a non-transient environmental failure
(`PROVIDER_CREDIT_EXHAUSTED`), outside provider backoff. A subsequent ordinary
run can reconcile the stopped coding attempt after replenishment, including
legacy Pi assistant failures with the exact recognized terminal evidence.
Recovery reparses the attempt-local transcript against the historical
identity and settled root-agent contract, records a receipt without changing
the old audit, and applies the same locked worktree, input, budget and
qualification checks as other coding recovery. Unknown terminal errors
remain stopped.

## Attempt Routing and selected-adapter recovery

**Attempt Routing** is Codegrinder's deterministic mapping from the
**one-based** logical-step attempt number to the adapter that must run.
The `[steps.<step>]` table supplies the base adapter; optional
`[[steps.<step>.overrides]]` entries specify complete adapter
configurations with ascending integer `from_attempt` thresholds.
The **highest threshold at or below the current attempt** wins.
There is no expression parser, dynamic evaluation of arbitrary variables,
or automatic fallback. `PLAN` and `REPLAN` share the `plan`
counter; `CODE` and `CODE_FIXUP` share `code`, while review has
its own counter. Every PR Cycle starts each counter at **1**.

Codegrinder validates all route entries before running agents. When any
step has configured overrides, the selected agent/model is preflighted
just before that invocation. Preflight must succeed **before** the
one-based attempt is admitted and its budget consumed. If the selected
agent cannot be verified, the workflow stops; an escalation-only
model need not be available during earlier attempts.

On admission, `state.json` and the matching attempt journal both
persist the resolved `selected_adapter` identity,
`matched_from_attempt` threshold (or `null` for the base adapter),
and the numbered `attempt_budget`. Recovery validates journal and
admission evidence against the saved selected identity, rather than
re-evaluating routing rules. Any contradiction stops for manual
reconciliation. `grind explain -c config -d` reports configured thresholds
offline; it does not claim that later agents are authenticated.

**Codex coding** is a separate `CodingStep` implementation, not the
read-only `PlanningStep`/review adapter. It uses Codex's
`workspace-write` mode in the dedicated worktree, bounded JSONL
event parsing, restricted attempt-scoped artifacts, process identity,
sanitized progress events, and an independently verified final report.
As with Pi, a successful agent exit does not establish code quality:
deterministic verification and independent review still apply.
No live unattended Codex/Pi/GitHub acceptance is implied by mock tests.

See the [human-readable TOML reference](CONFIGURATION.md#attempt-routing-choose-an-agent-by-attempt-number)
and [formal glossary](TERMINOLOGY.md#agent-configuration-terms).

## Per-step attempt budgets and terminal BLOCKED

`Max-Fixups` has been replaced by per-agent-step `max_attempts` in
`grind.toml`: `[steps.plan]`, `[steps.code]`, `[steps.review]`, and `[steps.blocker]`.
The first three budgets default to **3**; the blocker budget inherits the plan budget unless explicitly configured (allowed range 1–100). The budget is
counted across the **entire PR Cycle**, rather than resetting on each
Correction Cycle. For example, `plan.max_attempts = 3` permits one
initial `PLAN` and at most two corrective `REPLAN` invocations.

The orchestrator reserves an attempt slot immediately before invoking
an agent and **durably journals the admission first**:
`step_attempt_counts` stores per-PR counts and
`step_attempt_admissions` records attempt ID, logical step, stage,
number and timestamp. Individual attempt records contain a snapshot
of the step's limit and admitted ordinal. This prevents restarts from
silently resetting consumed attempts. Preflight and worktree preparation
do not consume agent attempts; retrying a genuinely invoked step after
recovery requires a new slot.

Before allocating another Correction Cycle, `_start_replan()` checks
whether the three required planning/coding/review steps have remaining budget. If any is
exhausted, the state machine does **not** authorize a partial new round:
it pins the complete pending corrective feedback, raises `MAX_ATTEMPTS_REACHED`, then persists the reason, counts and
limits and transitions the PR to **`BLOCKED`**.
The CLI still exits nonzero (2). Unlike the existing `STOPPED` stage,
`BLOCKED` specifically indicates a bounded agent attempt budget has
been reached. Neither stage is treated as `DONE`. A verified monotonic budget increase can restore an eligible blocked checkpoint; historical admissions and verdicts are never rewritten.

The existing per-PR `fixups` counter is retained to number Correction
Cycles and their feedback and plan artifacts, but no longer sets the
limit. The correction budget is determined by `max_attempts`
instead. Step-specific `BLOCKED` verdicts (for example a planner's
inability to establish a safe implementation) enter bounded blocker handling if eligible, otherwise stop. Handler exhaustion alone does not consume remaining operator-resume capacity. These are distinct from required-step budget exhaustion.

Roadmap format **v2** uses lowercase kebab-case metadata such as
`version: 2`, `base-branch` and `required-checks`. Its former
Title-Case `Max-Fixups` field is removed. The previous v1 example and
explicit non-destructive conversion tool are documented in
[Configuration: Roadmap format v2 and migration](CONFIGURATION.md#roadmap-format-v2-and-migration).
Previously pinned state remains protected by input/configuration hashes;
migration must not modify or discard an in-progress attempt journal.

## Step execution status versus functional outcome

Codegrinder makes a deliberate distinction between **whether a step executed
reliably** and **what a successfully executed step concluded**. A review that
finds defects is not a broken review invocation. Conversely, a missing
executable or an exhausted disk is not evidence that the code is defective.

Each orchestrator stage records a structured `StepResult` containing the stage,
step name, attempt ID, execution status, functional outcome, native verdict,
and (only for execution failures/interruptions) an error category and code.
The results are persisted in the PR's `step_results` history and
`last_step_result`, with the current attempt's `step_result` also mirrored
into the durable `state.json`/attempt journal. These values are distinct from
the **PR stage** (`REVIEW`, `REPLAN`, etc.) and from the attempt journal's
terminal status (`SUCCEEDED`, `FAILED`, `RECOVERED`, `INTERRUPTED`).

| Dimension | Values | Interpretation |
| --- | --- | --- |
| Execution status | `SUCCEEDED`, `FAILED`, `INTERRUPTED` | Whether this stage invocation produced a trustworthy result; interrupted attempts have no assumed quality verdict |
| Functional outcome | `POSITIVE`, `NEGATIVE`, `BLOCKED`, `PENDING` | What an actually completed invocation concluded; **null** for failed/interrupted execution |
| Native verdict | `READY`, `PASS`, `CHANGES_REQUIRED`, `CHECKS_FAILED`, `STOP`, etc. | Preserves the stage-specific meaning rather than reducing it to a boolean |
| Failure category | `ENVIRONMENT`, `PROTOCOL`, `CONFIGURATION`, `RECOVERY` | Populated **only** when execution failed or was interrupted, with a sanitized machine-readable error code |

```mermaid
flowchart TD
  A["Invoke workflow step"] --> B{"Executed reliably<br/>with validated evidence?"}
  B -->|no| C["FAILED: classify environment,<br/>protocol, configuration or recovery error"]
  C --> D["STOP for investigation<br/>no code-quality verdict invented"]
  B -->|yes| E{"Functional verdict"}
  E -->|READY / PASS| F["SUCCEEDED + POSITIVE<br/>advance"]
  E -->|CHANGES_REQUIRED / test failure| G["SUCCEEDED + NEGATIVE<br/>REPLAN through approved correction plan"]
  E -->|BLOCKED / STOP| H["SUCCEEDED + BLOCKED<br/>controlled workflow stop"]
  E -->|waiting for merge| I["SUCCEEDED + PENDING<br/>continue waiting"]
```

### Typical outcomes and transitions

| Stage / condition | Execution status | Outcome / verdict | Action |
| --- | --- | --- | --- |
| `PLAN` or `REPLAN`, validated `READY` plan | `SUCCEEDED` | `POSITIVE / READY` | Advance to coding |
| `PLAN` or `REPLAN`, valid `BLOCKED` response | `SUCCEEDED` | `BLOCKED / BLOCKED` | Invoke eligible BLOCKER or stop; **not** an adapter malfunction |
| `BLOCKER`, compatible mitigation proposed | `SUCCEEDED` | `POSITIVE / MITIGATION_PROPOSED` | Preserve findings and return to planning or fresh REVIEW of the same HEAD. A VERIFY proposal starts a new REPLAN |
| `BLOCKER`, operator input required | `SUCCEEDED` | `BLOCKED / OPERATOR_REQUIRED` | Preserve findings; stop for manual resume |
| `CODE`/`CODE_FIXUP`, valid terminal result and final report | `SUCCEEDED` | `POSITIVE / COMPLETED` | Verify implementation; this does **not** certify code quality |
| `VERIFY`, all checks pass | `SUCCEEDED` | `POSITIVE / CHECKS_PASSED` | Publish |
| `VERIFY`, trustworthy test assertion, linter or coverage-floor failure | `SUCCEEDED` | `NEGATIVE / CHECKS_FAILED` | Persist structured feedback and replan |
| `REVIEW`, validated `PASS` | `SUCCEEDED` | `POSITIVE / PASS` | Pin review verdict; enter WAIT_CI, not merge admission |
| `REVIEW`, validated `CHANGES_REQUIRED` | `SUCCEEDED` | `NEGATIVE / CHANGES_REQUIRED` | Pin full review decision; enter WAIT_CI to collect available CI diagnostics |
| `REVIEW`, validated `STOP` | `SUCCEEDED` | `BLOCKED / STOP` | Pin exact STOP response; invoke eligible shared BLOCKER, otherwise defer to operator |
| `REVIEW`, valid `STOP` | `SUCCEEDED` | `BLOCKED / STOP` | Controlled stop |
| `WAIT_CI`, missing or pending required checks | `SUCCEEDED` | `PENDING / CI_PENDING` | Wait/recheck without an agent attempt |
| `WAIT_CI`, review PASS and all required checks pass | `SUCCEEDED` | `POSITIVE / CI_PASSED` | Pin exact published HEAD and check observation; enter WAIT_MERGE |
| `WAIT_CI`, review rejected | `SUCCEEDED` | `NEGATIVE / REVIEW_REJECTED` | Collect observed failed jobs; request scoped best-effort cancellation; persist one consolidated REPLAN feedback revision |
| `WAIT_CI`, actionable hosted failure evidence | `SUCCEEDED` | `NEGATIVE / CI_FAILED` | Preserve job diagnostics and enter bounded REPLAN |
| `WAIT_CI`, cancelled, skipped or unclassified required check | `SUCCEEDED` | `BLOCKED / CI_OPERATOR_REQUIRED` | Stop for operator reconciliation |
| `WAIT_CI`, GitHub status query unavailable after bounded retries | `FAILED` | `ENVIRONMENT / CI_STATUS_UNAVAILABLE` | Stop; explicit CI resume after restoring connectivity |
| `WAIT_MERGE`, GitHub PR still open | `SUCCEEDED` | `PENDING / WAITING` | Wait/recheck without claiming completion |
| `WAIT_MERGE`, required GitHub CI failed or was canceled | `SUCCEEDED` | `BLOCKED / REQUIRED_CI_FAILED` | Stop for investigation; CI outcome alone does not identify code versus runner failure |
| Missing command, disk exhaustion, unavailable runner | `FAILED` | No functional outcome; `ENVIRONMENT` | Stop; repair execution environment |
| Invalid result schema or unclassifiable check failure | `FAILED` | No functional outcome; `PROTOCOL` | Stop; investigate evidence |
| Interrupted attempt being reconciled | `INTERRUPTED` | No inferred quality verdict; `RECOVERY` | Use the [recovery decision matrix](#recovery-decision-matrix) |

The last item is **not** equivalent to a negative review. A genuine
`CHANGES_REQUIRED` response may exhaust the configured fixup budget: the
review's own result remains `SUCCEEDED / NEGATIVE` while the overall workflow
stops under policy. A successful planner/reviewer call is logged as
`STEP_FINISH disposition=SUCCEEDED`; its functional verdict is separately
recorded in `STEP_RESULT` with `execution_status`, `outcome`, and `verdict`.
The `CHANGES_REQUIRED` transition is logged as `NEGATIVE`, not as a
failed agent invocation. `FAILED` events carry safe `failure_category`
and `error_code` fields; raw tool text and credentials are not included.

The read-only `grind explain -c state -d` command displays the latest saved step's
execution status, functional outcome, native verdict, failure category and
error code. It also distinguishes `BLOCKED / STOPPED` from an execution
failure when a valid blocking verdict is preserved. These are **offline saved
records**, not proof of a newly reverified GitHub merge or agent execution.

### Deterministic verification: no automatic blaming of the code

The core PLAN and REPLAN prompts require a test strategy for every mandatory local roadmap check, with exact commands, topology and a decision matrix authorizing ordinary repairs and additional meaningful coverage tests. CODE and CODE_FIXUP receive separate ordered lists from the pinned roadmap, independent of the frozen plan or supplemental prompts. Unmarked checks must pass before normal coding handoff; a coverage shortfall is a reason to keep working, not to stop. Explicit `host-only: <command>` checks remain mandatory but are reserved for orchestrator VERIFY. Agents implement them and report them pending, not passed; no policy or sandbox expansion is authorized. This is an agent instruction, not proof of compliance.

`VERIFY` independently executes all trusted roadmap check commands under `bash -lc` in original order, stripping only the explicit host-only marker. The unchanged declaration is part of the semantic roadmap pin. Host-only check metadata also records its execution scope; publication requires a matching passing attempt-scoped artifact for each such gate. Legacy unmarked check metadata remains compatible. A coding report never substitutes for this gate.
A nonzero exit code **alone** cannot prove a test failed. The check classifier
first recognizes known infrastructure problems (e.g. missing executables,
shell exit codes 126/127, process termination, `ENOSPC`/disk full, permissions
or memory exhaustion), which produce an **environment execution failure**.
Recognizable assertion/test/linter diagnostics produce a **negative functional
outcome** and enter `REPLAN`. A nonzero cargo-llvm-cov result with an explicit configured `--fail-under-lines` floor and a consistent complete LLVM line-total report below that floor is a recognizable negative outcome. Operational signatures take priority. The feedback includes the measured line counts, required floor and output references. Unrecognized nonzero results fail closed as `VERIFY_CHECK_UNCLASSIFIED` in the `PROTOCOL` category; they never automatically authorize the coding agent to change source.

Check start/finish events identify the zero-based `Checks` index, and completed checks record their actual exit code. The private `artifacts/<PR-ID>/verify-<attempt-id>/check-N.{json,stdout,stderr}` files identify the exact configured command, outcome and raw output. The review uses the latest successful verification attempt's logs, with legacy `check-N` paths supported for older checkpoints. A new retry never overwrites legacy logs or another attempt's logs. Lifecycle logs do not expose raw shell arguments or output; the diagnostic points to the private command record.

### Investigating an empty diff after a failed tool

A completed Codex or Pi turn may contain failed tool calls. When that
happens, CODE or CODE_FIXUP pins its private event stream at completion.
If VERIFY then finds no changed paths, it records the original failed
`NO_CHANGE` attempt before any check runs. A check index, exit code or
check verdict would misrepresent this stop.

For a fixture-free attempt, the controller can route `VERIFY → BLOCKER`
without an operator prompt. It requires the immediately preceding successful
coding journal for the same PR, worktree and revision, a verified final
report, matching event counts and paired tool IDs. The stream reader accepts
up to 8 MiB and 20,000 events. It records the counts and up to four
most recent failures in completion order. These include tool kind, available
numeric exit status and separate allowlisted signals from tool output and
the report. A signal describes text that was observed. It cannot
establish the cause or authorize a repair. No raw command, argument, output
or report text is interpolated into the investigation prompt.

Normal runner lock, candidate, publication, plan, budget and history checks
apply. The controller revalidates the pins before and after investigation
and on restart. One completed investigation is permitted per unchanged
candidate for this guard. Missing or inconsistent evidence leaves the
failure in place. A mitigation requires a revised independent READY plan
before CODE_FIXUP and fresh verification. An operator deferral stays
stopped until explicit correction. Rerunning checks on an empty diff
cannot resolve it.

Fixture-linked stops retain their existing recovery rules. For a nested
public qualification failure the test validates the current VERIFY and
preceding coding journals while the temporary worktree still exists. Its
private case receipt includes the sanitized summary and a separate
observation of the expected source parent after the stop. The enclosing
check's BLOCKER can inspect those observations without access to the
temporary repository. The version-1 check result and classification rules
are unchanged.

### Investigating a failed check

A failed execution retains its classification. BLOCKER may investigate
completed unclassified checks and journaled environment failures in either
execution scope. A host-only declaration reserves execution for VERIFY.
It permits read-only analysis of the retained evidence and relevant source.

For a fresh eligible failure, the transition is `VERIFY → BLOCKER`. For an
unhandled saved environment failure, prompt-free `grind resume` validates
the actual `VERIFY → STOPPED` event, last result, journal and unchanged
candidate under the runner lock. It records `STOPPED → BLOCKER` and pins
the stop, source attempt and check evidence in one save. Refusal leaves
the stop in place. Restart revalidates that history before continuing.
Both paths require an ordinary exit (1–123), valid evidence and available
BLOCKER, plan, code and review budgets. The same candidate fingerprint
and check index can receive only one completed automatic investigation.

BLOCKER must separate observations from hypotheses, explain why each
proposed change fits the original scope and identify regression checks.
A bounded investigation may be possible even when the cause is unknown.
This also applies when a planner blocks on missing diagnostics. Read-only
stages inspect relevant source and retained evidence, including source
outside Allowed Paths. They cannot execute checks. REPLAN must independently
define the questions, bounded observations, safety limits, cleanup, repair
branches and stop conditions in a validated READY plan.

For ordinary VERIFY attempts ending in UNKNOWN or ENVIRONMENT, the journal
also indexes earlier negative checks with their scope, exit status and
metadata fingerprints. Admission checks those records against the roadmap,
result protocol and saved files. BLOCKER and corrective feedback receive
private references and fingerprints for the earlier failures. An altered
log after admission invalidates the evidence. The prior coding report is
available by verified reference as untrusted context. Older attempts
retain their original evidence shape. Pending planning admissions reproduce
the feedback version that was actually approved.

CODE_FIXUP may observe the unchanged candidate and run authorized unmarked
checks. A proven defect must match a predetermined repair branch, the
original objective, architecture and Allowed Paths. CODE_FIXUP checks
the changed paths before handing off to VERIFY, which independently
checks scope and executes the whole roster. Under base reconciliation,
the pinned target is the comparison point for inherited files. No new
edits are needed if all original obligations hold and all unmarked checks
pass. A failed observation grants no permission to repeat until green,
expand scope, change policy or run a host-only command.

### Operator-directed corrective planning after a diagnosed VERIFY failure

Explicit resume with a nonempty correction prompt may admit a new REPLAN
from a completed `VERIFY_CHECK_UNCLASSIFIED` or
`VERIFY_ENVIRONMENT_FAILURE` stop with an exact attempt-scoped check
record and ordinary nonzero exit status (1–123). This is not a classifier
override: retain the original FAILED execution result, failure category
and check classification, and never infer a passing or negative verdict
from the operator's diagnosis. Ordinary retry remains available for
environment repair and classifier improvements. An older environment stop
without the failed-check index retains its explicit recovery options.

Reuse the existing live failed-VERIFY recovery proof in read-only mode.
The runner lock, unchanged candidate, completed coding report and audit,
frozen plan, attempt history, allowed paths, publication identity,
dependency completion and remaining budgets are mandatory. Exclude
unproven/legacy exits, runner errors, reserved exits and signal
termination, fixture-linked failures and pending merge requests. For an
active base reconciliation, also prove the pinned receipt, published PR
and staged tree as described under [Published base reconciliation](#published-base-reconciliation).
Pin the exact check metadata/output
fingerprints, operator prompt and feedback in the same state transition
that allocates one correction cycle. The failed journal remains immutable.

On restart, the pending correction projects the original stopped source
for validation, including the prior coding revision, and verifies the
pinned feedback and all original evidence again. Consume the receipt
only with a fresh REPLAN attempt journal. An unchanged previous plan
cannot authorize coding. A new plan must specify an authorized investigation
or repair. Otherwise the planner returns BLOCKED. All deterministic checks, publication and review gates
remain mandatory. No roadmap definition amendment accompanies this path.

### Persistence and crash recovery

A normal attempt writes the structured result before marking its attempt
terminal. If a crash interrupts a stage, recovery validates the saved result's
attempt/stage identity and the stage-specific artifacts. Where a committed
stage transition is independently verified, it can reconstruct the corresponding
functional result; a partially executed coding step has **no invented positive
verdict** and remains interrupted. Existing attempt journals retain their
original `RECOVERED` or `INTERRUPTED` recovery status separately from the
new `StepResult` execution dimension.

## Configuration loading and pinning

`cli.py` calls `load_config()` in `config.py`. Without `--conf`, it reads `./grind.toml` in the **current working directory** if present; otherwise built-in agent/logging defaults apply. `--conf PATH` selects a different, **required** TOML file. The loader rejects malformed TOML, unknown keys, unsupported adapters, malformed identifiers, or invalid logging settings. It computes the file's SHA-256 hash when one exists.

The roadmap path comes from `[plan.roadmap].path` or `-r/--roadmap`. A guide is optional in configuration: `-g/--guide` or `[plan.guide].path` selects one exclusive document; otherwise the orchestrator resolves the guide from the configured prompt roots. Both TOML and CLI **relative** paths are relative to the process's current working directory, *not* the configuration file's directory. The CLI constructs `WorkflowContext`, the configured step adapters, and the default orchestrator. The roadmap execution definition and effective guide content are pinned for resumption. TOML is validated afresh on each invocation; operational configuration is versioned for audit and is not a workflow-wide authorization gate. The exact roadmap/TOML bytes are hashed separately for provenance. Details and a complete TOML example are in [Configuration](CONFIGURATION.md).

## Roadmap parsing, identity and status reconciliation

The [roadmap authoring guide](ROADMAP.md) explains the product-version
roadmap and its use in project tracking. This section describes the
corresponding implementation and persistence contract.

roadmap.py lexes the strict version-2 Markdown subset before interpreting
structural headings; literal fences, comments and indented code cannot
introduce phantom PRs or fields. pr_identifiers.py owns the shared ID
validation and portable collision key for parsing, controller validation
and explicit selection. Invalid IDs are rejected before workflow effects;
the forced branch-generation suffix namespace is reserved.

A roadmap status is an operator declaration, distinct from a durable PR
stage, step execution status and GitHub state. The selector and controller
enforce roadmap holds before admitting work, without changing the saved
stage, budget or artifacts. The explicit-selection gate is shared by
normal and forced selection. IN_PROGRESS without a saved checkpoint
requires reconciliation. Completion labels cannot satisfy dependencies:
the orchestrator verifies the exact expected branch, base, PR identity,
merge timestamp, merge commit and any saved reviewed head before advancing.
A declaration cannot promote a partially executed or failed local
checkpoint to DONE. Saved completions conflicting with a roadmap hold
stop for reconciliation.

The canonical roadmap definition digest excludes status annotations and the operational merge mode from the parsed contract; it includes PR order and all remaining execution-relevant fields. A matching definition with a changed raw
roadmap digest admits the new input snapshot and records the prior/new
digest in roadmap_input_history. Original attempt manifests remain
immutable. A legacy raw-only checkpoint is upgraded only with its
exact original bytes and current validation. Earlier semantic pins including either valid merge mode are recognized only when the remainder of the definition matches. The same comparison function drives read-only diagnostics; no state is migrated by explain. No
automatic roadmap rewrite, live status polling or status-driven worker
cancellation is performed.

### Roadmap suspension and return

The [suspension procedure](ROADMAP.md#suspend-a-pr-for-corrective-prerequisites)
uses a scheduling annotation over an existing PR Cycle. Construction
compares the pinned snapshot to the proposed insertion. Under the runner
lock, ordinary run verifies the old checkpoint under its original
definition, the live base blob, earlier merges and unused corrective
identities. One state write records the new pins, amendment history and
`roadmap_suspension`. A private content-addressed receipt preserves the
source checkpoint, worktree fingerprint and index tree. The saved stage
stays intact. Recovery excludes the suspended entry only after validating
the receipt. Explicit selection cannot advance it or skip a prerequisite.

While the suspension is active, explicit planning resume can admit
[additive qualification checks](#additive-qualification-amendment-during-blocked-initial-plan)
for the first unfinished corrective PR alone. The completed prefix still
requires live merge proof. The single suspended entry remains outside
that prefix. Admission revalidates the retained source, worktree and
publication and requires the new base to descend from the suspension base.
Return preparation closes this amendment path.

The original suspension event and receipt remain immutable. Each accepted
`initial_plan_checks` event records the fingerprint of that suspension
alongside the planning refresh receipt. Recovery follows the contiguous
history from the admitted insertion to the current roadmap. It verifies
the snapshots, the exact verification changes and their pinned manifests.
A missing link or changed contract stops recovery before scheduling.

At the return boundary the runner checks budgets, revalidates merge
identities and ancestry, and checks the retained worktree and publication.
It computes a three-way tree with a temporary index for uncommitted work.
The prepared receipt is durable before ref or worktree changes. The runner
retains the original candidate under the local Git ref
`refs/codegrinder/suspensions/<attempt-id>`. Recovery accepts only an exact
original, staged, applied or fast-forwarded state. A partially staged path,
collision with ignored files or a changed prepared target stops the return.

An unpublished branch fast-forwards to the verified base with the candidate
staged. Published work uses the existing two-parent base reconciliation
protocol and retains its remote head until fresh publication. The transition
to PLAN or REPLAN archives the suspension, retires old qualification and
pins the return for the first fresh attempt. Only a validated READY plan
permits coding. Historical attempts and review decisions remain available.

### Explicit blocked-planning roadmap amendment

Under the runner lock the CLI resolves an omitted resume PR from the
saved state, before constructing the orchestrator. Only a unique stopped
planning or review/CI resume candidate can be inferred; ambiguity requires
explicit selection. The requested mode remains unchanged, and normal live
admission still checks conflicts, dependencies, scope and pinned evidence.
The CLI supplies the resolved exact PR to the workflow context only for
explicit planning resume. `roadmap_amendment.py` preserves immutable
private raw snapshots by SHA-256 under `roadmap-snapshots/`. A preexisting
checkpoint without a snapshot may use the local Git blob from the stopped
attempt's recorded HEAD, but only if it proves the old semantic pin (or
the exact raw-only legacy pin). No Git history search or guessed hash is
used. A corrupt saved snapshot cannot fall back to a Git object.

The ordinary additive amendment policy retains shared execution metadata and PR order/IDs,
permits ordered additive scope changes only on the stopped PR, and allows
edits to later untouched PR definitions without completion declarations.
The full parser still validates dependencies. All earlier/started and
active non-scope contracts remain immutable under that ordinary policy.
The separate initial-PLAN qualification amendment below permits only
additive verification changes before implementation. Forced selection and CI resume
cannot admit a changed definition. Ordinary run can admit
reviewed corrective prerequisites, appended PRs or additive future checks
under the separate rules for each change.

During construction the amendment is only a candidate; saved definition
pins remain old. Normal live planning-resume checks prove the immutable
blocked source, finalized handler deferral where applicable, exited
process, unchanged worktree, dependency state and publication identity.
The previous allowed paths are checked as well, so newly authorized
paths cannot legitimize an earlier unauthorized diff. After preflight,
the amendment is rechecked and the new roadmap bytes re-read. Both
snapshots, the exact from/to fingerprints, prior proof source, added paths,
future changed fields and blocked attempt ID are recorded in
`roadmap_amendment_history`. The new fingerprints and transition back
to planning are committed in the same atomic state save as normal
resume admission. No previous journal or attempt count is rewritten.
A missing prompt is replaced with deterministic instructions for
an additive active-scope correction or an explicitly approved decomposition.
An interrupted, already-admitted resume can reuse its pinned prompt.
No amendment permits bypassing verification or review.

#### Appending PRs between completed cycles

A longer roadmap is eligible only when it extends the saved definition
with pending PRs at the end. Compare the parsed records in order, including
any untouched pending work. Only the revision label may change in shared
metadata. A saved completion may gain a `DONE` annotation. Validate the
full ID and dependency graph before staging the append. Never combine it
with edits to existing checks or selection of a particular PR.

An append and a future-check amendment share the same locked proof below.
For an append, atomically save both raw and definition fingerprints, the
revision transition, the base commit and the ordered completed and added
IDs in `roadmap_append_history` together with the new pins and raw input
history. Existing PR entries remain intact. On restart the new definition
matches, so ordinary selection continues without replaying the append.

#### Future qualification checks at a completed-prefix boundary

A normal run may admit a reviewed, additive change to checks (including
explicit host-only ownership) and appended acceptance criteria for
untouched pending PRs only. All saved entries must form a completed
prefix, without a running attempt. The prior immutable snapshot must
prove the old definition; preserve the shared contract, IDs/order and
all completed contracts. Before scheduling, under the runner lock, prove
the exact amended bytes at the current fetched origin base, verify each
completed PR's saved GitHub merge evidence and ancestry, and recheck the
input. Record both raw/semantic pins and the completed/future IDs in
`roadmap_future_check_history` and the raw input history in the same
atomic state save. No old journal is rewritten. Direct processing,
explicit selection/resume, changed active PRs and missing evidence
cannot admit these changes.

#### Additive qualification amendment during blocked initial PLAN

Explicit planning resume may also admit a reviewed verification-only
change to the stopped, unpublished initial PLAN and untouched suffix.
The stricter pre-implementation boundary used for decomposition rejects
approved plans, correction or coding admissions, review/publication,
and any noncompleted predecessor. Require the original pinned snapshot,
unchanged ordered PR IDs, shared contract, scope, goals and dependencies.
Retain exact underlying commands in order, allow unmarked-to-host-only
ownership changes and new commands, and append acceptance without
changing existing items.

The generated approval records old/new semantic hashes, completed
prefix and exact per-PR check and acceptance deltas. Live resume
validation, GitHub completion reconciliation, the runner lock, exact
roadmap bytes on the remotely confirmed base, and ancestry of each
completed merge are required. Reuse the immutable planning refresh
receipt and recovery protocol below (the internal field remains
`decomposition_refresh` for compatibility). Record
`kind: initial_plan_checks` in `roadmap_amendment_history`, and pin the
new definition and refresh receipt in the same atomic save as resume.
The next PLAN must use the proven clean target; a worktree already at
that target is accepted without moving it. If interrupted before the
new attempt is admitted, ordinary run revalidates and consumes the
same receipt. No old attempt, completion or budget is rewritten.

#### Initial PLAN decomposition

The decomposition policy extends explicit initial-PLAN resume using
`--decomposition-file`. A bounded, strict JSON manifest binds the old/new
definition digests and covers all original suffix PRs with ordered groups.
The earlier completed prefix is immutable; every retained original ID
precedes its newly inserted parts. Acceptance transfers and goal rationales
are operator decisions, while the validator checks complete mappings,
original check order/deferrals, scope, fixtures, dependency transfer,
shared contracts and untouched later state. Established checks cannot be
deferred. Published or implementation-admitted work is ineligible.

After ordinary live resume admission and completed-prefix reconciliation,
commit both roadmap snapshots, the approval and a pinned base-refresh
receipt under `roadmap-decompositions/` with the resume state transition.
The old planning and handler records remain byte-identical. A new PLAN
may begin only after a verified fast-forward of the existing unpublished
clean planning branch to the pinned origin-base commit containing the
amended roadmap. The old source must be an ancestor and the current
remote/base evidence must agree. No Git mutation precedes durable approval.
The pending receipt admits only the original baseline or the exact clean
target baseline, including across an interruption. The next attempt
consumes the pending pointer while retaining its receipt and all historical
evidence. No reset, rebase, overwrite of ignored files or automatic
publication is authorized by the amendment.

The optional TOML `[workflow].merge_mode` and CLI `--merge-mode` select an operational policy without changing the roadmap object or its implementation hash. CLI > TOML > roadmap. State records the effective mode/source and transitions in merge_policy_history; prior PR journals, attempt counters and review evidence are preserved.

### Operational configuration revisions

On every locked invocation the controller loads the current valid TOML,
adopts its agent defaults, routing, attempt limits, logging, authentication
and supplemental prompt settings, and records an immutable configuration
revision in state.json when settings change. Raw and semantic hashes are
audit metadata only. The revision includes the parsed validated TOML
when available and resolved agent identities, routes and limits. Preexisting
checkpoints seed a legacy revision from saved effective settings and hashes;
missing historical TOML is not reconstructed or required.

Each new agent admission includes the configuration revision index and
actual identity in both the admission history and attempt journal. Routed
attempts also retain the selected adapter and matching threshold. Recovery
validates the historical admission against the recorded revision/identity
and existing audit and prompt evidence, never the current routing switch
or default agent. Earlier unversioned journals use the pre-upgrade saved
settings and recorded route selection. A new attempt uses the latest
configuration and its existing one-based counter. Already admitted work
must satisfy the normal process, journal, worktree and publication checks;
changes cannot authorize repeating ambiguous effects or skipping review.

A changed budget is recorded with its previous and new effective limits.
Legacy monotonic budget history remains valid; new operator updates can
raise or lower valid limits, without rewriting admissions. The same
roadmap/guide integrity and runner lock remain in effect.

WAIT_MERGE observes live GitHub autoMergeRequest. Manual mode does not issue a merge request or automatically cancel an existing one, and warns the operator about an active request. Auto mode requires the existing review/head/base/CI checks before requesting a merge. Neither mode changes the confirmed-merge acceptance gate. See [Configuration](CONFIGURATION.md#merge-policy-automatic-first-manual-second) for the operator contract.

See [Roadmaps](ROADMAP.md) for the user-facing convention, exact
grammar, status aliases and examples.

## Project initialization

`grind init [--dir DIR]` is an offline CLI path, independent of
`DefaultOrchestrator` and the workflow checkpoint. The implementation in
`initialization.py` reads the canonical packaged configuration template
and the supported packaged prompt files, then preflights all managed
destination paths before writing. Directory traversal uses no-follow,
descriptor-relative operations. Each missing file is written to a private
temporary file, fsynced and published with an atomic no-replace link.
Existing regular files, including concurrent creations, are preserved.
Conflicting file types and symlinks stop initialization; a failed I/O
operation can leave completed files, not an overwritten customization.
Repeated initialization seeds newly missing files. Empty state-specific
directories are not copied because they can change prompt selection.

The command creates neither a Git checkout nor workflow state and invokes
no external process. The packaged configuration and repository example
are tested for byte equality and consistency with built-in defaults.
Distribution smoke tests exercise initialization from installed wheels
and source distributions.

## Supplemental prompt templates

Before workflow admission, `authoring_guides.py` resolves the fixed-name `pr_planning_authoring_guide.md` in the same roots as supplemental prompts. An explicit guide is exclusive. Automatic `first` stops at the first matching file, while `cumulative` includes all distinct roots in priority order. A multi-source effective guide is published once to a private SHA-256-named immutable file under `guide-inputs/`, after checking saved workflow input compatibility. The effective digest is the existing `guide_sha256` pin; original ordered source fingerprints and the effective composite are included in prompt provenance. Legacy single-guide hashes retain their original meaning. The effective text is included in PLAN, REPLAN and REVIEW. See [authoring guide lookup](CONFIGURATION.md#authoring-guide-lookup).

Each agent invocation starts with the authoritative orchestrator-generated prompt. Before invoking its adapter, Codegrinder resolves optional plain-text templates from three roots: the invocation CWD's `.codegrinder/prompts/` (or `[prompts].directory`), the current workflow's `<state-dir>/prompts/`, and the installed package's `prompts/`. The configuration loader captures the primary path, independently of the location of `grind.toml`; the orchestrator does not resolve templates relative to an agent worktree.

`[prompts].lookup = "first"` is the default. For each state it selects the first root with applicable `*.prompt.txt` files. `"cumulative"` selects applicable files from every root in search order, without visiting identical normalized roots twice. An exact basename is an override key within each step/state lookup: the first applicable copy wins, even if empty, and shadowed duplicates are not read, counted toward the size limit, or recorded as prompt sources. `grind init` seeds local copies with their original basenames so they override packaged copies. Within each root the existing lowercase state-specific directory replaces the general step directory even if empty (e.g. `plan/replan/` or `code/code_fixup/`); when it is absent, use files directly in `plan/`, `code/`, `review/`, or `blocker/`. If the selected directory has no matching filenames, continue to the next root. An empty matching regular file counts as a match. Files within each directory are enumerated lexicographically. Missing matches at all roots add no supplemental text.

Selection and aggregation are separate. Once the winning paths have been
resolved, `prompt_templates.py` reads each selected file as a bounded
snapshot and parses its optional first-line `<#` ... `#>` header.
Processing instructions are validated separately from the body. The
supported `prompt-order` directive is an integer defaulting to zero.
Stable ascending numerical sorting across all selected files determines
aggregation order; root precedence and per-directory lexicographic
enumeration break ties. This order does not influence overrides or
baseline placement. Headers are excluded from rendering, and only
bodies undergo variable substitution. Empty/header-only winners retain
their selection semantics.

Invalid paths and files, unknown substitutions, oversized content, and
malformed or unreadable templates stop execution; they do not trigger
fallback. Size limits apply to complete selected files including headers
(1 MiB per file, 4 MiB aggregate). Raw source fingerprints include the
header, and the supplemental source entries in the attempt-specific
manifest follow aggregation order. Shadowed headers are not parsed.
The read-only `grind explain -c prompts -d` command uses the same lookup and header
ordering functions to report selected, shadowed, missing and blocked
candidates and the final ordered paths for every step/state. It reads
bounded selected snapshots to inspect headers, but does not render
bodies, validate substitutions, or display their contents. Duplicate
files identify their winning path.

Supported substitutions include `{{STATE}}`, `{{STEP}}`, `{{PR_ID}}`, `{{PATH_ROADMAP}}`, and `{{PATH_AUTHORING_GUIDE}}`. Planning, replanning and review also support `{{PATH_GENERATED_PLAN}}`: the absolute destination for `plan.md`, `plan-fixup-N.md` or `review-plan-N.md`, respectively, under the workflow state artifacts. Review writes a proposed plan only for a validated CHANGES_REQUIRED verdict. Codex receives the destination **as information** and must return the plan through `plan_markdown`; the orchestrator validates and writes the file itself. The bundled `prompts/plan/general.prompt.txt` specifies initial planning conventions; `prompts/plan/replan/general.prompt.txt` supplies corrective planning instructions for REPLAN. Both retain the low-reasoning-agent design constraints and benchmarking assumption. `prompts/review/general.prompt.txt` specifies review and proposed corrective plan instructions.

See [Configuration](CONFIGURATION.md#supplemental-prompt-templates) for examples and the variable table.

### Core structured response demonstrations

Versioned JSON bundles under `src/codegrinder/prompt_examples/` contain
fictional scenario/response pairs for PLAN, REPLAN, REVIEW and BLOCKER.
PLAN and REPLAN share the production plan schema but have distinct
examples. REVIEW demonstrates PASS with no findings even when hosted CI
is pending, CHANGES_REQUIRED with both findings and a complete corrective
plan referencing the finding IDs, and STOP for a genuine unresolved
blocker. BLOCKER contrasts a verified compatible mitigation with a
decision that must be deferred to an operator.

The orchestrator appends the corresponding bundle after supplemental and
applicable resume/mitigation input assembly, before persisting the exact
prompt, admitting the attempt or invoking the adapter. The example
source path, byte size and SHA-256 are recorded as a
`structured_examples` manifest source. Each bundle identifies its workflow
state and must contain at least two uniquely identified demonstrations.
A missing, malformed, oversized, symlinked or wrong-state bundle
fails closed before agent invocation. Historical frozen prompts and
journals are not rewritten. A blocker prompt can contain examples inside
the earlier blocked-planning input; these remain illustrations, not
evidence. CODE and CODE_FIXUP receive no separate structured example
bundle.

The bundles are package resources, not supplemental prompt files, and
cannot be shadowed by project or workflow-state templates. They are
validated in CI against the production JSON schemas and semantic
validators; installed wheel and sdist smoke tests also check the
packaged resources. This adds no runtime dependency or workflow state
transition, and does not alter the response schemas.

## Persistent state: where it lives and why

Codegrinder does **not** keep its operational checkpoint inside the project's Git checkout. On Linux, unless `XDG_STATE_HOME` is defined, its root is:

```text
~/.local/state/codegrinder/<workflow-id>/
├── state.json
├── attempts/
│   └── <PR-ID>/
│       └── <attempt-id>.json
├── logs/
│   ├── _run/
│   └── <PR-ID>/
├── fixtures/
│   ├── operations/
│   ├── instances/
│   └── private/
└── ... other workflow artifacts / checkpoints
```

The `<workflow-id>` is the **first 20 lowercase hexadecimal characters** (`0`–`9`, `a`–`f`) of SHA-256 over the **resolved repository path**, a newline, and the **resolved roadmap path**. It is an opaque, deterministic identifier—not a human-readable project name or configurable slug. It therefore **never contains spaces or uppercase letters**. Spaces in repository or roadmap paths are hashed as input; there are no spaces in the output to replace with dashes. Changing either input path changes the identifier, even if the repository contents are identical. Setting `XDG_STATE_HOME` replaces `~/.local/state` as the root. This prevents two checkouts or roadmaps from accidentally sharing a checkpoint. The exact computed `state.json` path is displayed by `grind explain` whenever both repository and roadmap can be resolved. A custom `[logging].directory` relocates **operational logs only**, not `state.json`.

`state.json` is the durable **workflow index/checkpoint**, not a substitute for GitHub or the worktree. It records frozen workflow inputs/adapter identities and per-PR progress: current stage, fixup count, plan/feedback and coding-result references, published PR number/URL/HEAD, accepted review HEAD, merge evidence, and the current execution record (attempt ID, stage, status, baseline, process identity, recovery decision, and terminal evidence where available). The per-attempt JSON files form an audit journal so an interrupted `RUNNING` checkpoint can be correlated with a **specific** invocation. They include baseline Git HEAD, fingerprint of tracked/staged/untracked worktree changes, process identity (including Linux boot and process-start identifiers when available), and sanitized terminal evidence. Raw agent transcripts and secrets are not copied into these records.

State and attempt-journal writes use atomic replacement and file/directory `fsync`. The workflow has a single-runner lock; another invocation cannot concurrently mutate the same workflow. The orchestrator uses its saved state to decide **what to inspect**; it does not interpret saved stage labels or `DONE` as proof that external operations happened.

### Fixture lifecycle journal (FIXTURE-02 and FIXTURE-06-C)

FIXTURE-02 adds a provider-neutral fixture lifecycle implementation inside the
workflow state root. FIXTURE-06-C connects public `run`/every eligible `resume`
form to the fixed production runtime and public standalone runtime commands to
the shared standalone controller; direct internal callers without a runtime
still fail with `FIXTURE_EXECUTION_UNAVAILABLE`. `grind explain -c fixtures` is
a bounded read-only diagnostic view of declarations, selections and validated
operation/instance records only; it never opens `fixtures/private`, snapshots,
receipts, logs or prompts and never invokes lifecycle mutation, recovery,
locking or provider paths.

The private `fixtures/` tree is protected by `0700` directories and `0600`
records. `operations/` journals one fixture set for one intended
`CODE`, `CODE_FIXUP` or `VERIFY` Step Attempt; `instances/` journals one
unpredictable resource-allocation identity per required fixture, including the
validated original declaration snapshot, its canonical SHA-256, trusted-source
provenance and non-secret provider context. `private/` is bounded provider
scratch space. Connection environments and credential values are never
written to these records, ordinary attempt journals, prompts or diagnostics.
An absent `fixtures/` root or selected record directory is an empty fresh
journal. Metadata or enumeration failure for an observed root or record
directory is fixed invalid-record evidence and stops recovery and preparation
before effects; symlinks, non-directories and non-private modes are invalid.

The operation intent and every selected instance intent are durable before any
per-instance scratch directory is created or normal provisioning begins. An
entire selection is checked against the one MiB per-record journal limit before
the first intent write, including conservative later error and cleanup fields.
Fixture writes bound the exact serialized UTF-8 bytes that are persisted, so a
written record remains within the reader's limit. Reads also enforce the one
MiB bound on bytes actually received after the initial file-size check, so a
record that grows during a read is rejected before decoding or parsing.
Returned provider handles
must match the pinned instance and contain a tuple of nonempty string resource
IDs before conversion; an invalid or oversized handle leaves the original
intent readable for ownership-proven inspection and cleanup. A launched process
identity is also checked against the future operation bound before `ACTIVE` is
saved; an oversized identity retains uncertain launch evidence and resources.
An incomplete intent set remains uncertain on recovery; it does not authorize
provider effects. Each new scratch directory carries a private, fsynced marker
binding the operation and instance IDs to that directory's device and inode.
For every selected instance, marker-file, child-directory and `private/`
directory fsyncs complete in that order before the first provider callback.
Preparation checks ownership of every selected scratch directory before and
after each provider validation, provisioning and readiness callback, including
when a callback fails or interrupts. A changed or absent path quarantines the
operation before any later callback, `READY` publication or preparation cleanup.
Provider exports are checked against the pinned declaration and copied into a
detached, immutable transient connection before `READY` is recorded. Later
provider mutation cannot change the session's qualification inputs; export
values remain outside durable and redacted evidence.
Recovery validates that marker with nofollow reads before any provider or
deletion effect; an absent path still requires the existing ownership-specific
provider checks. A markerless, replaced or otherwise unproven path quarantines
the whole operation and is retained, including after a crash before uncertainty
can be journaled. Each completed phase is atomically
replaced and fsynced. The explicit phases are `INTENT`, `PROVISIONING`,
`PROVISIONED`, `READY`, `LAUNCHING`, `ACTIVE`, `QUIESCING`,
`CLEANUP_PENDING`, `CLEANED` and `UNCERTAIN`; failures retain a separate safe
error code and phase instead of a fabricated successful state. Operation and
instance identities are bound to their canonical storage paths; a displaced,
duplicate or otherwise malformed record is quarantined as uncertain before any
observer, provider or journal effect, so a bad body can never direct cleanup.
Workload launch evidence, process identity and operation phase must form a
lifecycle-produced combination; malformed state is uncertain rather than a
safe-to-clean assumption. Invalid instance ordering or validation is reported
as fixed uncertain evidence without rewriting the operation or instance
records. An instance sequence must name that instance's own position in its
operation's ordered instance list; a swapped or foreign sequence can neither
authorize effects nor render completion. Retained identities are canonical
instance IDs sourced only from a fully validated operation or independently
canonical instance identity evidence; malformed embedded text and IDs taken
solely from an invalid operation list are never returned. Cleanup disposition is a finite,
ownership-specific outcome, never free-form persisted text. Owned resources are
destroyed only after the workload process is proven `EXITED`, in reverse
acquisition order, and only after provider inspection tied to the original
instance. Borrowed external fixtures are never destroyed. `CLEANED` means the
applicable provider outcome is proven and the instance's private scratch path
is absent: scratch removal is part of completed cleanup, and a local removal
failure or crash stays durably pending. Recovery retries only local removal
after fresh validation and, for owned instances, a proven `ABSENT` inspection;
it never repeats a proven destroy or a completed provider outcome. Recovery
reads the pinned private snapshot, never current TOML, and never replays an
uncertain workload launch. Real provider connectivity remains deferred to the
later fixture roadmap PRs; this internal lifecycle does not qualify it. The
manager requires the existing single-runner lock; it does not nest or replace
it. Lock authority is caller-owned and thread-bound: only the exact process
and thread inside the live `single_runner` lease, using the same live
`runner.lock` descriptor and file identity, may prepare, journal, run or abort
a nonempty fixture operation. The authority check verifies the recorded
descriptor itself still holds the exclusive lease; a conflicting probe alone
does not establish ownership. A foreign lock holder, a copied context, a
released or replaced lease, or an inherited/closed descriptor is rejected
before any effect.
Provider exports are copied during preparation into exact built-in, nonempty
strings, detached from provider mappings and string subclasses. Later provider
mutation cannot change qualification inputs. Export values are absent from
durable records and redacted views. Journal readers contain metadata, read and
close failures as fixed `FIXTURE_RECORD_INVALID` evidence, attempt closure of
every opened record descriptor, and never parse partial bytes.
Nonempty preparation reconciles the entire workflow fixture journal before
allocating or provisioning a new operation. It proceeds only when every
reconciliation result is proven cleaned; retained operations and journal
anomalies require recovery first.

A prepared nonempty session is one-shot. Before qualification, admission or
launch it reloads and revalidates the operation and every instance record,
requires an unused in-memory session, freshly verified `READY` evidence and
proven scratch ownership for every instance. Scratch and records are rechecked
after qualification and after admission, including callback failures and
interrupts, before error writes, cleanup or launch. Changed, cleaned, uncertain
or otherwise stale records are rejected with the fixed safe stale code and no
writes. After admission has been invoked, stale rejection is an execution error;
before admission it remains a lifecycle stale error. Session effects also require the
read-only identity pre-scan: a duplicate or displaced operation or instance
claim affecting the session's operation is stale before any callback,
provider or cleanup effect. The scanned canonical operation must equal the
freshly read operation, and its canonical instance claims must match exactly
the operation's listed instances; an extra canonical claim is stale even when
the listed records remain unchanged. An anomaly belonging only to another
operation does not stale a canonical session. The read-only view uses the same recovery
identity-claim scan before reporting `CLEANED`: the canonical operation and
exactly its listed canonical instances must agree, with no claim affecting
that operation. It also requires validated evidence and scratch absence, so it
never presents completion
while a referenced private path remains; it performs no repair or journal
write. It classifies each referenced instance from the validated record phase
and scratch presence rather than its rendered error code: any missing,
malformed or valid non-`CLEANED` instance takes precedence and yields
`FIXTURE_RECORD_INVALID`, and only an otherwise valid set yields
`FIXTURE_CLEANUP_INCOMPLETE` for residual scratch. Non-string stages in persisted
operation or instance records are malformed evidence and produce the fixed
`FIXTURE_RECORD_INVALID` code. Selected constructed fixture specs are round-tripped
through the
existing declaration parser before allocation, reconciliation or any journal
or provider effect, and an invalid selection leaves no persisted snapshot. A
launched workload is bound only to a validated non-secret Linux process
identity (`pid`, canonical boot ID and nonzero process-start ticks). Malformed
launch results, exceptions and
interrupts retain owned resources as uncertain; the return value of
quiescence is never substituted for the saved identity. Recovery probes the
original recorded identity, refuses owned destruction unless it is proven
`EXITED`, and never replays a launch. Durable error codes come from the fixed
lifecycle set; caller-supplied or unknown historical codes are malformed
evidence. JSON writes are shared with the original `engine.atomic_json`
contract; that import remains available. Public fixture execution remains
unavailable.

### Trusted v2 fixture admission evidence (FIXTURE-03)

FIXTURE-03 adds an internal, explicitly versioned
`codegrinder.fixture.lifecycle/2` extension for concrete-provider admission.
The v1 decoder and its provenance digest remain unchanged; a v1 record cannot
acquire concrete-provider authority, and a registry can mark a provider as
v2-only. No production Compose compiler, runtime allocator, concrete provider
or public execution path is registered here.

A v2 owned operation selects one canonical trusted repository root, Git common
directory and full local commit object ID. The manager validates the selection
and reads the declared repository-relative path component by component through
that commit's tree, accepting only ordinary trees and regular `100644` or
`100755` blobs up to one MiB. Git plumbing runs with argument arrays, no shell,
no network fetch and bounded output. The pinned repository identity, commit,
path, blob object ID, byte count and SHA-256 cover the exact bytes, which are
copied to a private digest-named snapshot with exclusive no-follow creation,
private mode and file/directory fsync before any `PROVISIONING` phase. Every
later provider, cleanup and workload boundary reopens and verifies the
snapshot; a missing or changed snapshot refuses effects. Recovery uses the
original pin and snapshot, never current TOML, HEAD or candidate worktree
bytes.

A trusted attestor and allocator, distinct from `FixtureProvider`, supply the
full symbolic topology and per-instance binding objects. The manager validates
their exact fields, associations, canonical digests, sorted ports and names,
resource-name and host-port uniqueness, loopback TCP bindings and typed secret
slots before recording the instance intent. A digest alone or a provider-owned
claim is insufficient. External v2 instances instead carry a typed isolation
policy and, for `s3-bucket`, a manager-derived unique
`cg-<32 lowercase hex>` namespace recorded before probes. The returned
connection namespace must equal that allocation before workload admission;
`probe-only` sessions are refused by the workload seam. At `INTENT`, recovery
may perform only proven local scratch cleanup without provider calls. After
`PROVISIONING` or any possible provider effect, missing or inconsistent pins are
`UNCERTAIN`, retained and never authorize inspect, destroy or a `CLEANED`
claim. These contracts establish admission evidence only.

FIXTURE-03-D adds the internal owned Podman provider; FIXTURE-03-E qualifies
crash recovery and foreign-resource safety. New provisions use a v2 private
provider receipt with one durable pending creation record before each volume,
network and container effect, including the exact allocated name and a fresh
correlation token also present as a label. A successful create persists the
exact inspected ID and clears pending before the next create or start. Recovery
proves the original pinned source snapshot, topology, binding, image and
allocation, adopts a pending resource only after the full typed proof, persists
the newly inspected ID before any removal, and re-proves it at each destructive
boundary. A v1 receipt remains readable only for its saved exact IDs. Missing
or ambiguous evidence leaves `UNCERTAIN` or `CLEANUP_PENDING`, never `CLEANED`;
borrowed external recovery releases only local scratch and never reprobes,
creates, deletes or reuses its namespace. Public fixture execution uses this
same lifecycle through the fixed production assembly wired by FIXTURE-06-C and
becomes supported only after its independent qualification and merge.


### Native coding fixture boundary (FIXTURE-04 and FIXTURE-06-C)

FIXTURE-04 adds the seam between the fixture lifecycle and the selected native
coding adapter. Direct internal callers must explicitly inject a runtime and
callers supplying none still fail closed with `FIXTURE_EXECUTION_UNAVAILABLE`;
FIXTURE-06-C supplies the fixed production runtime from public `run`/eligible
`resume` after strict configuration, roadmap and selection validation. That
assembly registers only the existing `podman-compose` and `external` concrete
providers with v2-only admission and binds the existing workflow `state_dir`;
construction performs no provisioning, lease acquisition, state write or
provider call. Fixture-free work keeps its ordinary path and invokes no
provider even when unused declarations are configured.

For a fixture-requiring `CODE` or `CODE_FIXUP` Step Attempt the engine selects
and preflights the routed adapter, checks the remaining code budget, validates
the declared export names and builds a detached environment plan before any
provider effect. It then proves the trusted base with read-only Git operations:
the local fetched `origin/<base-branch>` commit must equal the remotely
confirmed base ref and be a full commit object in the trusted repository. The
candidate HEAD, branch label and candidate Compose bytes are not authority.
`FixtureManager.prepare_v2` receives that single pinned selection, the existing
attestor and allocator, and the roadmap requirement order. Each attempt uses a
distinct operation ID equal to its existing Step Attempt ID, so a repeated
operation refuses rather than being adopted.

Before admission, the selected adapter launches a separate, bounded,
non-secret probe through the same coding CLI policy and environment
construction. The probe gets a random marker and the validated consumer health
URL derived from the selected S3 connection, never fixture credential exports.
Codex uses `exec --json --ephemeral --sandbox workspace-write`; Pi uses its JSON
launch mode, provider/model/thinking and private session directory. One
structured tool execution must pair the exact controlled command with its
completion, a successful exit and the exact marker/HTTP-status result line.
Codex pairs the nonempty `item.started`/`item.completed` command ID; Pi pairs
the nonempty `toolCallId` of a `bash` start/end; any subagent tool event is
refused rather than treated as root evidence. The final assistant text must
also be exactly that single line, with no Markdown fence or extra prose. Model
prose, an arbitrary or unrelated event field, host readiness, a
missing/duplicate/extra tool execution, a different URL, redirect, timeout or
a denied socket is a qualification failure. Both captured streams are
byte-bounded while they are read, before JSONL parsing. The probe runs in a
private process group; a failed or timed-out probe is cleaned only after that
group is proven absent, while a live or unknown descendant retains
`UNCERTAIN` evidence and forbids cleanup or ordinary retry.
Immediately before admission the saved worktree baseline must still match
exactly. No
sandbox/approval policy is changed and no Podman socket or unrestricted network
access is enabled. Codex workspace-write network access remains operator
configuration.

When a native probe rejects qualification during `CODE` or `CODE_FIXUP`,
the engine records `fixture_probe_failure` on that Step Attempt. Its only
fields are the one-based health target index and a fixed reason from
`ProbeFailureReason`. This evidence is separate from the lifecycle journal,
cleanup proof and admission decision. The step classifier reads the validated
code on the typed lifecycle exception. Formatting operation context for
display cannot change the classification.

A private, inactive-by-default context-local test observation seam may retain bounded
in-memory launch, stream, exit, quiescence and decode facts without altering
argv, environment, limits, return/raise behavior, cleanup or process-group
proofs. Raw output never enters `FixtureProbeFailure`. The host-only native
qualification gate uses this seam only to correlate each real subcall's request
witness, independent forwarder ledger and host-health fact in a private
sanitized sidecar; the probe command, native matchers, sandbox/approval policy
and six case oracles remain authoritative.

The public end-to-end gate reports a failed coding execution only when the
current attempt and its audit record agree. Its private case receipt keeps
the step error, attempt reason and any probe observation separate from the
CLI stop token and functional verdict. These observations cannot qualify
the workflow or establish the cause of an ambiguous gate failure.

Only exact manager-validated exports enter the coding child environment. A
reserved or duplicate name, an unresolved definition, an ambient collision
without the single declared external equality exception, or an incomplete
connection refuses before coding admission. Environment values are not placed
in argv, prompts, `CodingResult`, ordinary journals, logs or diagnostics.
Fixture-free coding and all read-only stages and helpers keep their previous
behavior.

The blocking adapter call is bridged through the lifecycle session's
qualify -> admit -> `LAUNCHING` -> quiesce -> cleanup order. The child PID is
captured immediately by the adapter start callback and converted to the
existing boot/start identity; the engine admission callback is invoked from
that same notification. A typed pre-spawn launch failure may clean READY
resources. A post-spawn exception is cleaned only after bounded quiescence and
a proven `EXITED` process identity. A missing identity, live descendant or
unknown process retains `UNCERTAIN`/`CLEANUP_PENDING` evidence and never
performs a destructive guess. The original coding failure is re-raised after a
safe cleanup, and cleanup never forges a successful `CodingResult` or authorizes
the `VERIFY` transition. Existing coding-result and final-report validation
still gates that transition.

A safely `CLEANED` pre-admission preparation or qualification failure consumes
no code attempt budget. On a later ordinary locked run, recovery may permit one
new Step Attempt only when there is no admission, result or process, the
worktree matches its recorded baseline, and the fixture operation is `CLEANED`.
Launch uncertainty, unknown cleanup, a changed definition or published work
does not qualify. Cross-stage interruption and correction recovery remains
FIXTURE-04-C.

### Independent fixture-aware VERIFY (FIXTURE-04-B and FIXTURE-06-C)

FIXTURE-04-B adds the corresponding seam for an independent `VERIFY` Step
Attempt. Direct internal callers without an injected runtime still refuse with
`FIXTURE_EXECUTION_UNAVAILABLE`; FIXTURE-06-C supplies the fixed production
runtime through public `run`/every eligible `resume` form. A PR with an empty
fixture requirement keeps the existing direct check loop unchanged and invokes
no provider.

For a fixture-requiring `VERIFY` attempt the engine selects only the pinned PR
`### Fixtures` list, snapshots ambient input once, validates definitions and
export names, and proves the same trusted base as the coding boundary. The
fixture operation ID is the journaled VERIFY Step Attempt ID, with new instance
IDs and fresh owned resources or a newly proven isolated borrowed namespace.
The preceding coding operation, its connections, environment and process are
never reused or adopted.

One `FixtureSession.run_workload` covers the whole ordered check list. Its
qualification callback validates the exact returned connections and namespace,
builds the detached check environment, and runs the existing bounded
`FIXTURE_PROBE_COMMAND` once per derived health URL under `bash -lc`. The probe
group receives a fresh marker but no fixture export values, and must print the
exact marker/HTTP-200 result after its process group is proven absent. The saved
candidate baseline is rechecked before admission. The admit callback records
only non-secret readiness and launch state; no coding-agent attempt budget is
spent.

The engine then launches one supervised process group for the pinned check
commands. New attempts write internal manifest version 2, which contains only
indexes, commands, execution scope, timeout and artifact paths; fixture
connection values reach the child solely through its detached environment. The
probe environment and worker base environment omit any inherited
`CODEGRINDER_CHECK_ARTIFACT_DIR`. For each v2 check the worker creates a
private `check-N-artifacts` directory through the shared check-artifact utility
before launch, overrides `CODEGRINDER_CHECK_ARTIFACT_DIR` only in that check
subprocess, and after the actual exit reads the utility's validated protocol
fields. The child runs the commands in roadmap order under `bash -lc`, with the
configured per-command timeout and the existing authentication-health cadence.
It writes bounded, redacted per-check stdout, stderr, exit status, classification
and reason to the existing private
`verify-<attempt>/check-N.{json,stdout,stderr}` locations. For completed v2
commands the metadata also records the deterministic `artifact_dir` and the
validated non-secret `check_protocol` (status, report and digest, or an absent
or invalid marker); arbitrary auxiliary files are never copied.

Recognized negative checks continue in order; a runner, environment or
unclassified result stops the sequence. A create failure prevents that check's
launch and fails the attempt, and a runner failure remains `ENVIRONMENT`.
Missing, malformed, duplicate or incomplete child records are an execution
failure, never a pass. After the child quiesces, the parent independently
recomputes each deterministic artifact path, protocol fields and report digest;
missing, changed, mismatched or unsafe evidence is rejected before any pass.
For completed v2 checks the parent classifies `VALID`/`INVALID` reports through
the shared check-artifact protocol and `ABSENT` reports through the existing
legacy classifier, then requires the worker's recorded classification and reason
to agree; a valid report can alter classification but never turns a nonzero exit
into `PASS`, and an invalid zero-exit report is `UNKNOWN` and stops. Existing
v1 fixture manifests and artifacts remain readable without rewriting old files;
new attempts never emit v1. The parent validates every record before emitting
the existing `CHECK_START`/`CHECK_FINISH` events, findings and
`execution_scope` metadata, includes validated artifact fields in findings and
review evidence, and reapplies exact-value redaction before any output can
reach feedback or logs.

Quiescence waits under the command deadlines, terminates the child process
group on timeout or cancellation, reaps it and requires the saved boot/start
identity to be `EXITED` before lifecycle cleanup. A live or unknown descendant,
an invalid launch identity or uncertain cleanup retains the fixture operation
and fails VERIFY without `CHECKS_PASSED` or publication. After proven cleanup
the existing negative-check REPLAN transition or positive
`latest_verify_attempt`/PUBLISH transition applies. A fixture preparation,
qualification, execution or cleanup failure remains an execution failure, not a
trustworthy code-quality negative. A later VERIFY retry is a new Step Attempt
and must reconcile the old operation before new effects; partial artifacts or
an interrupted child are never replayed as success.

The local end-to-end qualification gate
`bash scripts/qualify-fixtures-e2e.sh` exercises real rootless Podman/RustFS,
borrowed namespaces, wrong credentials, occupied namespaces, missing
prerequisites, cleanup failure and the mandatory-case gate. It is host-only and
does not add a hosted-CI requirement. The cumulative gate requires 33 mandatory cases, retaining P23-P29 for public Codex/Pi workflow admission and adding C30-C33 for durable attempt observations,
retained additive resume, borrowed RustFS namespaces, public standalone
lifecycle, crash/foreign refusal and fail-closed diagnostics. Its supplied
`CODEGRINDER_CHECK_ARTIFACT_DIR` path is retained for validation, reporting and
finalization but stripped from the nested pytest and coding environment, while
Codegrinder gives each journaled VERIFY check its own directory.

The host-only `scripts/qualify-native-coding-fixtures.sh` gate retains its six
registered Codex/Pi native-boundary cases and real prerequisites. It captures
`CODEGRINDER_CHECK_ARTIFACT_DIR` before preflight, validates a supplied
directory as canonical, pre-created, empty, runner-owned, mode 0700, non-symlink
and writable, or allocates a private standalone evidence directory when the
variable is absent. The artifact variable is removed from the pytest and native
child environment and passed only to the native reporter. Raw JUnit/pytest
output, sanitized failure diagnostics, request witnesses and per-subcall
observation sidecars stay in bounded private transient mode-0700 scratch and
are cleaned. Ordered sanitized `case-01.json` through `case-06.json` receipts
retain safe case IDs, status, repository-relative failure location/code and
closed current-subcall observations or explicit `DIAGNOSTIC_UNAVAILABLE`. For a
supplied directory an atomic private regular one-link mode-0600 four-field
version-1 `result.json` matches the shell exit: PASS only with exit zero, all
six cases and reporting/cleanup complete; proven prerequisite, launch, timeout,
signal, reporting and cleanup failures map to `ENVIRONMENT_FAILURE`;
independently evidenced harness defects map to `TEST_FAILURE`; ordinary
unclassified native failures, including an empty CHECK-4 ledger with generic
`FixtureProbeFailure`, remain `UNKNOWN`. Timeout, signal and command-launch
failures are never converted to `TEST_FAILURE`. Absent the variable the gate
retains private standalone sanitized receipts without `result.json`, and
earlier attempt evidence is never overwritten. A fresh failure remains failed;
fresh independent VERIFY decides qualification.

### Workflow interruption and correction recovery (FIXTURE-04-C and FIXTURE-06-C)

FIXTURE-04-C closes the workflow recovery contract for fixture-requiring
`CODE`, `CODE_FIXUP` and `VERIFY` Step Attempts. FIXTURE-06-C exposes that
same recovery contract through public `run` and every eligible `resume` form,
including `--ci` and `--reconcile-base`, using the fixed production runtime;
direct internal callers without a runtime still fail closed with
`FIXTURE_EXECUTION_UNAVAILABLE`.

Before any failed-stage retry, correction admission, same-stage recovery or
new fixture effect, workflow recovery reads and validates the complete private
fixture journal under the existing runner lock. Every v2 workflow operation
must resolve to its exact Step Attempt in `state.json` or the archived attempt
journal, with matching operation/attempt ID, PR, stage, schema, ordered
fixture identities, original trusted source/topology/allocation pins and
cleanup/process consistency. Orphaned, duplicated, malformed, displaced or
conflicting claims fail closed before any provider mutation. The attempt's
`state.json` record remains authoritative if its audit copy lags, but identity
or ownership conflicts still refuse effects. After validation, a secret-free
correlation and cleanup disposition is persisted in the owning attempt journal;
the fixture journal remains authoritative for provider ownership and cleanup.
A `CLEANED` operation with contradictory scratch or cleanup evidence is never
accepted as completion.

Launch crash windows are reconciled without replay. An operation written before
provider effects remains authoritative. A `READY` operation may be cleaned only
after proving no fixture workload launch occurred; launched attempt evidence
contradicting `READY` refuses cleanup. For a durable `LAUNCHING` operation, a
process binding is accepted only from the matching authoritative attempt
recording `LAUNCHED` with the exact boot ID, PID and start ticks, a
lag-compatible audit and matching fixture pins; that binding is persisted
through the fixture store before any inspection or cleanup. A missing,
conflicting or spawn-to-journal-gap identity remains `UNKNOWN` and retained.
`ACTIVE`, `QUIESCING` and `CLEANUP_PENDING` inspect only the saved original
identity and pinned provider data, and cleanup owned resources only after that
identity is proven `EXITED`. Borrowed services are never destroyed. Live or
unknown processes and untrusted ownership are hard stops requiring operator
reconciliation; no kill or destructive guess is inferred from a PID or name.

Coding recovery requires the linked fixture operation to be fully `CLEANED`
before using the existing completed-report, verified-report, worktree snapshot,
scope and routing admission evidence. A valid completed report advances once
to `VERIFY`. An exited child with partial edits and no valid report takes the
existing interrupted-coding `REPLAN` path; an unchanged launched attempt without
a report remains outcome-unknown. A cleaned pre-admission failure retries
without spending a coding slot, while an admitted but unlaunched attempt keeps
its spent slot and any continuation uses a fresh Step Attempt and the normal
budget check. Correction-cycle feedback, plan pins, review history, selected
adapter identity and historical admissions remain unchanged across restart.

VERIFY result recovery uses one shared ordered classification/finalization path
for normal execution and restart. After the check child exits, while fixture
connection values are still available only in memory, the parent validates the
complete attempt-bound manifest and per-check artifacts, redacts output,
compares process exit status with the child summary and configured check order,
and persists a bounded secret-free pending result with artifact digests in the
attempt journal before fixture cleanup. Credentials and raw child output never
enter workflow state. Only after proven cleanup may the shared finalizer record
`CHECKS_PASSED`/transition to `PUBLISH` or record genuine negative findings and
invoke `_start_replan`; environment or unclassified failures retain their
existing fail-closed handling. On restart the pending result, artifact digests,
exact attempt/check identity, candidate baseline and cleanup are revalidated
and finalized once. A child that ran without complete, valid, matching proof
never replays its checks and never publishes; a prelaunch VERIFY failure with
proven `CLEANED` resources may use a new VERIFY Step Attempt and a new fixture
operation.

The host-only `bash scripts/qualify-fixtures-e2e.sh` gate retains real-runtime
cases E1-E7 and adds H8-H14 for normal two-fixture CODE plus fresh ordered
VERIFY, negative VERIFY through REPLAN/CODE_FIXUP/fresh VERIFY, direct
lifecycle cancellation before and after launch (H10), crash/restart at durable
operation/admission/launch/result/cleanup boundaries with missing-handle and
foreign-resource controls, complete versus incomplete or altered VERIFY result
evidence, changed current inputs with missing original pins, and workflow-owned
VERIFY cancellation before admission and after durable launch with fresh
restart refusal and no replay (H14). N21 and N22 add the two installed-agent
acceptance workflows: the actual default Codex and Pi CLIs pass their real
preflight, run one journaled owned-fixture CODE attempt after qualification,
receive only the declared fixture exports, create one exact allowed
`src/qualified.py` source edit, and execute a copied test-owned helper exactly
once with the candidate Python executable. The helper reads only the two
declared owned export sets, performs one signed bucket creation and HeadBucket
per fixture, records safe fixture/endpoint/status/boolean observations, process
ancestry (including observed parent PID and PID namespace identity) and
executable identity, and emits one bounded, strictly framed, sanitized
versioned result envelope through the installed agent's real shell-tool stdout;
no controlled substitute executable is used for N21/N22. The helper's bounded
ancestry traversal follows observed parent edges through PID 1 to PID 0 or the
verified pytest boundary, with cycle and depth limits, and treats incomplete or
unreadable observations as incomplete rather than success. The helper never
creates or writes the receipt path: the host qualification harness
correlates the exact helper command and its terminal native tool result from
the current attempt's private JSONL transcript, validates the envelope and
source scope, and only then persists the single private create-exclusive
receipt inside the synthetic checkout. Keeping the receipt out of the agent's
sandbox results from Codex's protected Git-metadata policy (`.git` descendants
are read-only under `workspace-write`), not from a claim that this policy
caused the historical missing-receipt failure. For Codex, the host starts one
bounded, read-only, attempt-owned observer before coding, anchored after the
durable launch callback at the journaled admitted process identity. While the
helper is live the observer polls only that process's bounded descendants with
`/proc/<pid>/task/*/children`, failing closed on unreadable entries or exceeded
bounds; once a complete poll identifies a helper candidate it re-reads only
that helper-to-admitted chain, including the admitted process and its
parent-child edges, so an unrelated sibling exiting does not invalidate a
stable chain while helper or ancestor exit, reparenting or chain identity
change remains raced. The observer must be stopped and joined, and a
still-running or unfinished snapshot yields an incomplete `RACE` witness that
is never used for a receipt. The observer then correlates the helper-reported
local ancestry entries by PID namespace identity and the matching `NSpid`
level to host process identities, requiring consistent boot/start identity and
continuous host parent edges through the namespace Codex ancestor and any
launch intermediary to the exact admitted process. Both the admitted process
and the namespace Codex ancestor must resolve to the exact installed Codex
executable outside the synthetic case; a similarly named unrelated process or a
bare namespace-local PID 1 is not accepted, and same-namespace Codex uses the
same host proof without assuming numeric PID equality across namespaces. The
helper invocation is bound to the exact interpreter, script path, nonce,
synthetic checkout working directory and attempt, and observed command lines
are inspected in memory for credentials only (including host-side parent
segments hidden from the helper's namespace) without retaining raw arguments.
An empty, unreadable, over-limit or non-NUL-terminated `/proc` command-line
vector is incomplete and cannot establish credential absence, a helper
candidate from decoded arguments or the host chain. The validator accepts only
the observer's one-use in-memory witness object, not a raw dictionary, and the
in-memory witness is consumed before exclusive receipt persistence;
missing, raced, incomplete or multiple observations fail closed as
`FIXTURE_NATIVE_WITNESS_INCOMPLETE` (`UNKNOWN`), while a complete independently
observed contradiction uses the existing `FIXTURE_PROCESS_IDENTITY_INVALID`
test-failure path. The declared installed CLI process must
match the journaled admitted process identity; Codex must match its exact
resolved native executable. Pi must match the installed
`@earendil-works/pi-coding-agent` package manifest mapping `bin.pi` to the
resolved launcher, the shebang-selected Node interpreter, and the observed
launcher script when present. If Pi's process title hides the script argument,
the package/interpreter identity, unchanged actual `PiAdapter` invocation and
validated persisted Pi JSON completion are all required together; a generic
Node interpreter is never accepted. A controlled executable, helper claim,
missing/duplicate export, wrong S3 status, reused or swapped bucket, changed
source outside `src/**`, or missing ordered check is rejected. Each installed
workflow then runs a fresh two-fixture VERIFY attempt
with both ordered checks recorded once as PASS, new instance IDs/buckets, and
independent bucket observations matching those records. The gate reports its
aggregate exit through the version-1 check result protocol when
`CODEGRINDER_CHECK_ARTIFACT_DIR` is supplied and remains fail-closed. Public
fixture admission is qualified only through the accumulated gates and
independent verification on this candidate; no live Quervant pilot is claimed.
Failed mandatory N21/N22 assertions retain only an allowlisted failure code,
repository-relative source location, allowlisted safe process-form context and
bounded native-evidence summary fields (evidence completeness, helper match
count, terminal outcome, validated numeric exit when available, safe helper
failure code, host persistence state and, for a correlated failed frame, the
closed ordered static `failure_ids` checks that were actually evaluated) and,
when available on a failed N21/N22 case, a closed `native_witness` summary
containing only its status, namespace mode and reason code; raw reports, argv,
process trees, environment values, credentials, transcript output and child
output are never persisted. The static IDs and failure codes are observations
for diagnosis, not proof of a source or environmental cause. A complete,
correlated single helper failure without independent source-defect evidence is
classified `UNKNOWN`/`GATE_RESULT_UNCLASSIFIED`; an unreadable, missed or raced
host witness is likewise `UNKNOWN` with `FIXTURE_NATIVE_WITNESS_INCOMPLETE`,
validated S3 transport and host-persistence failures keep their existing
environmental reasons, and independent post-success ownership/source/process
assertions including complete contradictory provenance remain test failures.
The historical N21 predicate and process tree remain unknown: the retained case
receipt did not identify the tree and the transient native transcript was not
preserved. A missing, duplicate, retried, unmatched or ambiguous helper
execution is never accepted from narration, an unrelated tool call or the outer
coding exit code. A kill between OS spawn and durable identity still has no
trustworthy automatic cleanup proof and is retained for manual reconciliation.

### Additive workflow fixture selection (FIXTURE-05)

When an internal fixture runtime is injected, each active PR entry may retain
one additive selection record
`fixture_selection: {version: 1, cli_additions: [IDs], effective: [IDs]}`.
`cli_additions` preserves unique operator additions in first admitted order;
`effective` is the stable unique union of the currently pinned roadmap
`### Fixtures`, those saved additions and any current invocation additions.
The saved record is never created for a fixture-free entry with no roadmap
requirements or CLI additions, preserving old state shape and execution.
Saved records are validated for exact shape, version, list types, IDs,
uniqueness and recomputed equality before recovery or new effects; malformed
or contradictory records stop without normalization or a guessed fallback.
An old entry without the record means no prior CLI additions.

`grind run --fixtures` and `grind resume --fixtures` accept one comma list,
trim element-adjacent whitespace, reject empty elements and invalid or
repeated flags with a bounded sanitized `FIXTURE_SELECTION_INVALID`, and
deduplicate exact IDs in first-seen order. The normalized tuple is explicit
`WorkflowContext` input and is never part of `recovery_cli_options` execution
identity; the canonical option is retained only for runnable recovery hints.
For a full-roadmap run the invocation additions apply separately when each PR
Cycle is selected; explicit `--pr` and resume affect only that cycle. Safe
`--force` archives the old entry and starts the new cycle without transferring
archived additions. A nonempty effective set requires validated named fixture
definitions and collision-free exports before provider admission.

Selection expansion enters the same atomic save as explicit planning resume,
`resume --ci`, eligible coding/VERIFY correction or `--reconcile-base`
admission, after that path's final live validation and only for eligible
attempts. Ordinary selection is admitted after hold/completion/conflict and
prior-operation recovery checks and before a new Step Attempt, worktree
mutation or provisioning. Each newly admitted attempt records its effective
ID list in the same authoritative save; fixture operation claims must match
that admitted list. Historical attempts and journals retain their old lists.
Recovery reconciles old operations before admitting a new flag and uses an
admitted attempt/claim list rather than current entry selection or
`pr.fixtures` alone when deciding fixture linkage.

`roadmap_amendment.compatible_changes` also permits the stopped active PR's
`fixtures` field to grow by an ordered suffix only (absent/empty to a nonempty
list, or `[a,b]` to `[a,b,...]`), combined with additive allowed paths in one
ordinary amendment. Existing IDs keep their positions; removal, reordering,
insertion, duplicates, earlier/started PR changes and active contract or shared
metadata changes remain refused. The amendment value, deterministic
supplemental prompt and `roadmap_amendment_history` include `added_fixtures`
alongside `added_allowed_paths`, old/new snapshots and prior proof. The
comparison and source bytes are rechecked at commit; initial-PLAN check
qualification and decomposition remain mutually exclusive with fixture
changes. Newly admitted roadmap fixtures apply to future attempts only.

Public `run`/every eligible `resume` form validate the effective selection and
configured fixture definitions through the existing admission path before any
new Step Attempt, worktree mutation or provider effect, using the fixed
production runtime bound to the workflow state directory. Unsupported
provider, probe-only workload, missing declaration/ambient input, export
collision, stale source, occupied borrowed namespace or unsafe ownership is
refused before the affected workload or destructive action; a fixture-free PR
keeps its ordinary path and invokes no provider. `grind explain` reports saved
selection IDs in state details without secrets, and recovery hints are
explicitly advisory. Runnable `run`/`resume` hints retain the current
invocation's canonical `--fixtures` option when supplied without implying new
eligibility; read-only Inspect hints omit unsupported options so every
advertised command parses.

PLAN and REPLAN prompt assembly validates the saved selection against the
pinned roadmap and appends one authoritative requirement block after project
supplemental templates. It records separately ordered roadmap requirements,
previously admitted CLI additions and effective requirements (or explicit
`none`) together with the current PR, stage and journaled attempt identity.
This is requirement context only: planning receives no fixture exports or live
runtime access, and conflicting supplemental instructions cannot redefine the
admitted selection. Malformed, contradictory or unjournaled nonempty selection
evidence stops through the bounded `FIXTURE_SELECTION_INVALID` path before
prompt persistence or planner launch. CODE, REVIEW and BLOCKER prompts are not
augmented.

## Private Linux process observation (FIXTURE-07)

`resource_audit.py` implements an isolated, read-only Linux process
observation and deterministic comparison. It is not wired into workflow
attempts, fixtures, Podman correlation, diagnostics, retry, recovery or
cleanup paths; it returns in-memory, JSON-compatible private evidence only and
never persists a file, signals a process, creates a subprocess, acquires a
lock, schedules work or grants ownership, cleanup or workload-exit authority.

`collect_linux_processes(targets, limits=...)` accepts only explicit
`WORKTREE` and `CHECK_DIR` target directories and bounded positive limits no
larger than the defaults: 2,000 elapsed milliseconds, 16,384 enumerated PIDs,
4,096 retained records, 8 MiB total input bytes, 1 MiB compact-JSON output and
64 inspected FD links per process. Invalid targets or limits raise fixed,
sanitized `ValueError` codes before any clock or proc read: malformed limits,
caller limit-mapping protocol failures and accepted `ProcessAuditLimits` field
access failures raise `INVALID_LIMIT`; target iterable creation or advancement
failures and malformed target items, including mapping, accepted
`ProcessAuditTarget` field and tuple/list access failures, raise
`INVALID_TARGET` (with `INVALID_TARGET_KIND` for an unsupported kind); failed or
unsupported target path conversion, absolute/canonical computation or filesystem
encoding, and empty or NUL paths raise `INVALID_TARGET_PATH`; and failed or
unsupported proc-root conversion or filesystem encoding, non-string, empty or
NUL proc roots raise `INVALID_PROC_ROOT`. Caller exceptions never supply error
text. Caller target iterables, including repeats, are bounded by a count derived
from the configured output capacity and reject excess before proc access.
Caller limit and target-item mappings must agree between their declared length
and their distinct yielded keys: the declared length is checked before iterator
creation, exact target-item mappings must declare the required key count, and
traversal rejects keys beyond the declared or allowed bounds, keys outside the
allowed set and duplicate yielded keys before lookup; normal exhaustion must
match the declared length. Mappings inspect at most the allowed key count plus
one before any proc read; caller Mapping length, iteration and lookup protocol
failures or inconsistent cardinality map to the selected fixed error, and
normalized values are built only from validated keys. Valid runtime proc read
failures retain incomplete-evidence handling. Production defaults read
`/proc` with monotonic and UTC clocks; tests inject a proc root and deterministic
clocks. UTC clock values use one shared validation boundary: callback failures,
timezone access, UTC conversion, formatting and formatted-value validation
failures raise fixed `INVALID_CLOCK_VALUE`, and only an exact 27-character UTC
timestamp accepted by the observation parser is returned. The collector
reads only `/proc/sys/kernel/random/boot_id`, numeric `/proc/<pid>/stat`,
`/proc/<pid>/status`, `/proc/<pid>/exe`, `/proc/<pid>/cwd` and bounded numeric
`/proc/<pid>/fd` links. It never reads command lines, environments, sockets,
maps, credentials or provider metadata. Individual stat/status reads and
symlink targets are capped at 4 KiB.

`/proc` and `/proc/<pid>/fd` are enumerated by streaming directory entries
instead of materializing full directory listings. PID enumeration admits at
most `max_pids` canonical positive decimal names within the validated PID
range, requests at most one further numeric PID to detect overflow, and sorts
only that bounded sample before reading; overlong, noncanonical or out-of-range
numeric names are rejected before integer conversion. A repeated canonical
numeric directory name consumes its raw-entry budget but neither a unique PID
slot nor the overflow-detection slot; it is omitted from the sample and
records `PROC_SCAN_ERROR` with incomplete coverage, so each admitted PID is
read at most once in an observation while `PID_LIMIT` still distinguishes
unique overflow. Raw PID entries are bounded to `max_pids + 128` plus one
detection entry, and a boundary that prevents proving exhaustion emits
`PROC_ENTRY_LIMIT` with incomplete coverage. FD enumeration retains the
numeric-link cap and one additional raw entry; reaching that boundary without
proving exhaustion leaves references incomplete with `FD_LINK_LIMIT` even
when the last entry was nonnumeric. Omission counts are lower bounds on
detected omissions, not estimates of unseen entries.

The observation has exactly the version-1 top-level fields `version`,
`visibility` (`PRIVATE`), `boot_id`, UTC ISO-8601 `started_utc`/`ended_utc`,
`started_monotonic_ns`/`ended_monotonic_ns`, `limits`, `coverage`
(`COMPLETE`, `PARTIAL` or `UNAVAILABLE`), `omissions`, sorted `targets`, and
sorted `processes`. An unreadable `/proc` or boot ID is `UNAVAILABLE`.
Omissions contain only a reason code from the closed version-1 uppercase
vocabulary and a positive count, with at most 32 distinct codes; the collector
folds unrecognized producer reasons and excess codes into `OTHER`, and the
shared validator rejects any code outside the vocabulary. Exception text, raw
paths and proc content never enter evidence. Targets retain only their kind
and an opaque SHA-256 digest of kind plus canonical absolute path, sorted by
kind/digest; target references use that digest as an opaque ID. Each process
record contains PID, boot ID, canonical decimal start ticks, PPID, PGID,
session ID, an executable name from a closed allowlist (or `UNKNOWN`),
verified parent and group-leader identities when observable, sorted weak
target references with `CWD`/`FD` evidence, and relationship/reference
completion flags. Raw executable text, comm and link targets are discarded
after classification/matching. The collector checks the monotonic deadline
before and after reads, stops at the first exhausted budget, discards raced
records whose stat identity or boot ID changes, uses the closing parenthesis
to locate stat fields, verifies effective local UID, and rechecks parent and
group-leader identities before retaining verified links. The stat parser
rejects nonnumeric values, out-of-range PPID/PGID/session IDs above the
31-bit PID maximum and canonical start ticks wider than 32 decimal digits as
`STAT_MALFORMED` before record construction; malformed initial or closing
reads discard that PID with incomplete coverage, and malformed relationship
rechecks leave the affected link unresolved. A vanished parent
never removes a child record. An individual kernel procfs call that does not
return cannot be bounded by the in-process deadline; no signal handler or
worker termination is added to claim otherwise.

Output fitting is bounded: after selecting a deterministic sorted process
prefix it reconciles every retained parent and group-leader link against the
retained full-identity set, clearing a link whose target was discarded,
marking relationships incomplete and recording `PARENT_UNRESOLVED` or
`GROUP_LEADER_UNRESOLVED` while preserving numeric relationships and target
references. When records are omitted, `OUTPUT_BYTE_LIMIT` is recorded; a final
compact-size recheck may trim further by the same bounded rule or fall back to
an empty-process `PARTIAL` observation without erasing any omission codes.
Before the terminal clock sample, fitting prepares and validates both a normal
variant and an elapsed-exhausted variant, reserving the fixed-width UTC
timestamp and the worst-case valid monotonic integer width for all admissible
normal end-time widths. The elapsed variant retains all earlier omissions,
adds `ELAPSED_LIMIT`, and uses `PARTIAL` unless the scan was already
`UNAVAILABLE`; both variants fit the declared `max_output_bytes` and pass the
shared observation validator before final timestamp selection. Final UTC and
then monotonic end timestamps are captured after the last material sizing and
validation pass; the normal variant is selected only when that final monotonic
sample is within the inclusive elapsed limit, otherwise the prepared elapsed
variant is selected. After that sample only bounded clock-value checks and
scalar replacements occur, with no further whole-observation encoding or
validation; invalid clock values, including UTC conversion, formatting and
formatted-value failures, raise sanitized `INVALID_CLOCK_VALUE`, and crossing
the elapsed limit prevents `COMPLETE`. Each candidate parent and group-leader
link rereads boot ID and the target stat through the scan budget without
caching results across links, so a target changing between two link checks
leaves the later link unresolved.

`compare_process_observations(before, after)` is pure, performs no live read
and rejects malformed, out-of-order, inconsistent or unsupported input with
`ValueError`. Both comparison inputs and collector results pass the same
strict validator, which validates in bounded order before any classification
or copying: exact top-level shape and scalar types using ordinary JSON-shaped
dictionary and list containers, fixed key sets checked by container type,
exact cardinality and actual key types before membership against the finite
expected-key set, then examining only those validated keys, declared limits,
O(1) process/omission/target lengths, bounded nested record/reference/evidence
cardinality and fixed ASCII scalar lengths, then identity, ordering, link,
coverage and time consistency. Retained process counts must fit both
`max_records` and `max_pids`; target and per-record reference cardinality are
bounded by their minimum possible encoded contribution, a running
minimum-size tally stops once the declared byte budget is impossible, and
arbitrary positive omission counts whose decimal representation cannot fit are
rejected from a conservative `bit_length()` bound before conversion. Compact
ASCII JSON size is counted incrementally with an early stop at
`max_output_bytes` rather than materializing a whole untrusted encoding, and
malformed type, encoding, overflow or recursion errors map to fixed
`ValueError("INVALID_OBSERVATION")` without input text. A single observation
cannot contain two records sharing a PID even when their start ticks differ;
cross-observation PID reuse remains ambiguous and produces `PID_REUSED`
uncertainty rather than ownership evidence. A `COMPLETE` observation's
recorded monotonic duration cannot exceed `max_elapsed_ms` while an incomplete
observation may record a delayed return. It returns a version-1 private
comparison with overall
`coverage` and sorted identity-keyed `pre_existing`, `surviving`,
`newly_observed`, `confirmed_removed` and `uncertain` mappings. Identity keys
bind PID, boot ID and start ticks. An after-only identity is `newly_observed`
(first seen later, not proven created) and is also uncertain when baseline
coverage was incomplete. Removal is confirmed only when both scans are
complete, boot IDs and target sets agree, capture order is valid, the exact
baseline identity is absent and its PID was not reused. Otherwise the
baseline identity is retained in `uncertain` with explicit reason codes such
as `BASELINE_INCOMPLETE`, `FINAL_INCOMPLETE`, `BOOT_ID_CHANGED`,
`TARGET_SET_CHANGED` or `PID_REUSED`. Missing relationships, incomplete
reference reads and coverage gaps remain visible in the process records and
omissions; no comparison field asserts ownership, cleanliness, retry safety
or aggregate workload exit.

## Private rootless Podman correlation (FIXTURE-07-B)

`podman_audit.py` implements an isolated, read-only correlation layer between
one already validated Linux process observation and bounded local rootless
Podman metadata. It is not wired into workflow attempts, fixtures, durable
evidence, diagnostics, enforcement, retry, recovery or cleanup; it returns
in-memory, JSON-compatible `PRIVATE` version-1 evidence only and neither
modifies nor embeds the Linux input. No observation grants ownership or
cleanup authority. Workflow capture, durable attempt evidence, enforcement and
recovery remain planned for FIXTURE-07-C/D and FIXTURE-08.

`collect_podman_observation(process_observation, limits=..., *, runner=None,
executable_resolver=None, monotonic=None)` validates the Linux observation and
bounded positive limits (no larger than the defaults: 15,000 elapsed
milliseconds, 128 records per resource kind, 512 links, 8 MiB aggregate command
bytes, 1 MiB combined stdout-and-stderr bytes per command and 1 MiB compact-JSON
output) before any Podman call.
Only a successful executable lookup that finds no local `podman` executable is
reported as `runtime=ABSENT`, `coverage=NOT_APPLICABLE`, empty
Podman/helper/link records and unchanged Linux coverage without spawning a
command; a failed or malformed lookup, or a callback invoked with an
unsupported signature, raises the sanitized `EXECUTABLE_RESOLVE_FAILED` error
without running a command and is never reported as absence. Unsupported
versions, non-rootless runtimes, launch or permission failures, nonzero
queries, malformed output, timeouts, byte limits and truncated counts remain
distinct `FAILED`, `INACCESSIBLE`, `TRUNCATED` or `PARTIAL` evidence with fixed
reason codes; they are never converted into `ABSENT` or a complete empty
result. Independent
query phases finish within the shared deadline and aggregate input bound even
when another phase fails, and earlier successful records and omissions are
retained.

Discovery executes only the fixed read-only argv forms `--version`,
`info --format {{.Host.Security.Rootless}}`, `ps --all --no-trunc --format
json`, `network ls --no-trunc --format json`, `volume ls --format json` and
`container inspect --format json <full-id>` for at most the retained container
limit through the existing minimal-environment, deadline-based runner (with a
typed output-bound subclass preserving provider handling). That shared runner
bounds stdout and stderr individually while draining them and, when the
collector selects its command bound, enforces the combined stdout-and-stderr
total; it kills and reaps the process group on the first overflow or deadline
expiry, and never spools raw output to temporary files. Raw stdout, stderr,
inspect objects, names, labels, port numbers, paths, images, configuration,
environments, creation times, sockets and API access are discarded after
projection. Whole JSON arrays and full 64-hex container/network IDs are
validated before selection; duplicate, contradictory, malformed or stale
relationships make evidence partial rather than authoritative.

The observation has fixed top-level fields: version, visibility, monotonic
start/end samples, `linux_coverage`, `linux_boot_id`, `runtime`, `coverage`,
`runtime_context_digest`, limits, sorted omissions, per-phase statuses,
sorted container/network/volume/helper records and sorted link records.
`runtime_context_digest` binds effective UID, resolved executable and the
existing Podman runner's allowlisted environment selectors without exposing
their values. Container records retain the full ID, running state, optional
positive `State.Pid`/`State.ConmonPid`, port-publication fact, resolved network
membership IDs with opaque name digests, weak named-volume mount digests and a
relationship-completion flag. Network records retain the full ID and an
opaque kind-separated SHA-256 name digest; volume records retain only the
kind-separated SHA-256 name digest explicitly marked weak, because a volume
name has no strong runtime identity. Whole network and volume lists are
validated before bounded selection. When valid entries fit within the
128-record budget, every entry is retained; on overflow, valid entries
referenced by an inspected retained container's network ID/name references or
named-volume digests receive first claim on the existing budget in
deterministic ID/digest order, and remaining slots are filled with
unreferenced valid entries in the same order. Final serialized records remain
sorted by ID or digest. Referenced entries that alone exceed the cap retain
only their deterministic prefix. Every omitted valid entry is counted under
the matching kind-specific record-limit omission and leaves that list phase
and global coverage `PARTIAL`; truncation never labels the global inventory
complete or proves absence. Transient in-memory inspect data derives selected
references without a new Podman command, target-ID parameter or label filter,
and all existing byte, time, link and output bounds remain in force. Helpers
are allowlisted local processes (`conmon`, `rootlessport`, `pasta`,
`slirp4netns`, `aardvark-dns`).

Process links carry `RUNTIME_PID_CANDIDATE` to the exact validated Linux
identity key only when that PID occurs once in the Linux observation.
`conmon`, rootless helper chains use only verified full-identity
parent/group-leader links and carry `VERIFIED_PROCESS_RELATIONSHIP`; multiple
candidates, missing links, PID reuse, boot changes, stale network IDs,
unresolved names or incomplete Linux relationships remain explicit
`AMBIGUOUS`/`UNLINKED` records and partial coverage. Output fitting retains
deterministic ID-sorted prefixes, records every detected omission and
revalidates the final compact byte bound.

`compare_podman_observations(before, after)` is pure, validates both
observations and capture time order, and returns sorted `pre_existing`,
`surviving`, `newly_observed`, `confirmed_removed` and `uncertain` maps.
After-only objects are first observed later, not proven created by a workflow.
Exact container and network IDs are confirmed removed only when both relevant
list/inspect coverages are complete, runtime-context digests and Linux boot and
coverage agree, and no contradictory or replaced ID is seen. Volume-name
digests are weak: they never confirm volume removal or identity continuity and
remain uncertain. PID reuse, changed process start ticks, replaced IDs,
incomplete observations and context changes remain explicit uncertainty, and
incomplete baseline coverage never turns absence into ownership evidence. No
comparison result contains an owner, cleanup action or retry verdict.

The mandatory R14 qualification gate keeps target-scoped list evidence
distinct from aggregate comparison coverage. A relationship-only `PARTIAL`
observation remains admissible when all six query phases are `OK`, no count,
byte, elapsed, output-fit or link-trimming limit was hit, and independent
control/service identity and process-link proofs still hold. In addition, the
`networks` and `volumes` phases may be `PARTIAL` only with their matching
`NETWORK_RECORD_LIMIT` or `VOLUME_RECORD_LIMIT` reason and omission; every
other query-phase failure, malformed, duplicate or contradictory evidence,
nonrelationship omission and command/output/link truncation remains
inadmissible. For the control at baseline and both targets at final, R14
receives the harness-proved network full ID and volume name, independently
derives the expected weak SHA-256 digest from `volume\0` plus the UTF-8 name,
and requires the retained network/volume records, the target container's
memberships and mounts, and matching `LINKED` relationship records to resolve.
Every exposed target network membership and named-volume mount must resolve so
one good link cannot mask a missing one. A missing required target record under
a documented list limit is an environmental prerequisite failure; a complete
list or retained target record with a missing or wrong relationship is a proven
assertion failure, while malformed or unestablished evidence remains
`UNKNOWN`. Conservative comparison removal rules are unchanged: partial
coverage never confirms removal. Aggregate comparison coverage remains
independent and never grants ownership or cleanup authority. R14 failure
receipts retain only bounded fixed stage, runtime, coverage, failed-phase/target
and omission fields with no identities, names, paths, environment, raw child
output or exception text. Harness allocation accepts an inspected container
name only as the exact allocated name or that name with one leading slash;
network and volume names must match exactly, and malformed types, extra
slashes, suffixes or other differences fail before proof or start. An
unlabelled container starts only after its create acknowledgement is exactly
one lowercase 64-character hex ID with at most one trailing LF, a fresh
inspection matches that full ID and one of the two accepted name forms with
empty ownership labels, and the returned proof is saved. Setup failures before
proof are recorded as one fixed setup point and cause encoded as the finite
`R14_SETUP_<POINT>_<CAUSE>` token in the preceding code field, without names,
identities, credentials, raw output or exception text; an untagged setup
exception remains `OTHER`/`UNRESOLVED` rather than an invented prerequisite.
When an allocated harness resource is positively
present without fresh saved proof, cleanup refuses deletion with the fixed
`PROOF` context and `UNPROVED_RESOURCE_PRESENT` cause (keeping private
credentials and any proved resources intact); this unproved-resource refusal is
classified `UNKNOWN`, never a source/test defect or an assumed environmental
cause. A harness body failure is preserved unchanged when both service and
control cleanup succeed; a tagged setup failure retains the same bounded
preceding record with an empty cleanup list on the original exception. If
either cleanup path fails, cleanup is the primary
failure and the bounded `r14_aggregate` receipt retains only the active fixed
stage, a fixed preceding failure kind with an optional validated fixture/R14
code, and at most two cleanup records ordered `SERVICE` then `CONTROL` carrying
only harness, validated teardown context, resource kind and cause code; the
independent control cleanup is still attempted after partial control setup
without an ID, and missing or malformed values project to fixed
`UNKNOWN`/`UNRESOLVED` tokens. Current cleanup causes are classified before a
preceding setup or assertion code: an unmasked tagged setup command launch,
timeout or signal failure maps to the existing environment process, timeout or
signal reason, while generic setup mismatches, `COMMAND_NONZERO`, malformed or
ambiguous evidence and proof refusals remain `UNKNOWN` with genuine
prerequisite classifications preserved. A setup failure or a cleanup-masked
assertion never becomes `TEST_FAILURE`; only a separately proven unmasked
assertion does.

## Durable attempt observations (FIXTURE-07-C)

FIXTURE-07-C binds the isolated Linux and rootless Podman collectors to
covered native `CODE`, `CODE_FIXUP` and `VERIFY` Step Attempts without
granting them ownership, cleanup, retry, publication or inspection authority.
The workflow attempt journal remains authoritative for admission and results;
fixture journals remain authoritative for fixture ownership and cleanup; check
artifacts remain authoritative for check classification. New observations are
private, observation-only evidence.

At admission of a new covered attempt the journal stores an
`attempt_observation` version-1 marker containing the SHA-256 of the canonical
workflow state-directory path, a non-secret random 128-bit nonce, and the
pinned baseline size/SHA-256 after it is published. Legacy attempts without the
marker are never given fabricated observations.

Evidence is stored under
`<state-dir>/attempt-observations/<PR-ID>/<attempt-id>/` in private `0700`
directories with write-once regular `0600` one-link files. Every path component,
owner, mode, size and no-follow read is validated; symlinks, hard links,
duplicate JSON keys, unexpected fields, oversized files and path escape are
rejected. Snapshot envelopes contain exactly version, `PRIVATE` visibility,
workflow digest, nonce, PR ID, stage, attempt ID, nullable zero-based check
index, phase, Linux observation and Podman observation. Comparison envelopes
reuse those identity fields with phase `COMPARISON`, the two source file pins
and the two collector comparisons. Incomplete envelopes retain the identity
with phase `INCOMPLETE` and a fixed non-secret reason code. Raw paths, commands,
environments, credentials, child output and exception text never enter these
files, the journal marker or ordinary logs. Each snapshot is bounded to 2 MiB
plus 4 KiB of envelope and each comparison to 4 MiB; an over-limit result
becomes an explicit incomplete record rather than a truncated clean comparison.
Publication fsyncs private temporary bytes, links without replacement,
successfully removes the temporary name, validates the published leaf as a
private regular one-link `0600` file with the exact bytes, and fsyncs the
containing directory after unlink before returning any pin, including for an
identical existing file. Each newly created observation directory's parent is
fsynced as it is created. A partial temporary file, failed unlink, extra link,
failed validation or failed fsync returns no pin and a fixed persistence error;
a failed prelaunch baseline or check baseline therefore stops the affected
launch before any child runs. Earlier attempt evidence is never overwritten, and
an ambiguous publication is not repaired by deleting or replacing a leaf.

Before a covered stage can launch, the engine captures Linux with the `WORKTREE`
target and Podman from that exact Linux observation, publishes the baseline and
durably pins it in the attempt journal. A collector-reported `PARTIAL`,
`UNAVAILABLE`, `FAILED` or `ABSENT` observation is stored as reported and does
not alter existing admission policy. Failure to persist or pin the prelaunch
baseline stops the affected launch with `ATTEMPT_OBSERVATION_BASELINE_FAILED`.
After the existing adapter or check and fixture teardown handler, the engine
attempts one final observation before `_finish_attempt` for normal completion,
failure, timeout and handled interruption, retaining the original result or
exception and recording an audit failure separately as `INCOMPLETE`.

Fixture-free `VERIFY` creates its existing private check artifact directory
first, then captures a check baseline with `WORKTREE` and `CHECK_DIR` targets
before `verify_runner.run_check`, and captures the final in a `finally` after
the runner's timeout/termination handling. The configured zero-based check
index, not command text, is the association. Per-check marker and manifest
entries carry an optional strict `launch_state`: `PREPARED` is durable only
after the check baseline pin, `LAUNCHING` is durable immediately before invoking
the runner, and `LAUNCHED` is recorded only by the durable started callback.
Legacy `launched` booleans remain readable; a legacy `launched=false` with a
pinned baseline is ambiguous rather than proof that no launch occurred, while a
new `PREPARED` entry with no launch intent is proven not started. Fixture-aware
`VERIFY` extends the private `checks.json` manifest with the admitted
observation identity; the supervised worker derives and validates the evidence
directory from its state/artifact ancestry, binds the observation's PR and
attempt to the manifest top-level fields before any artifact-directory
creation or child launch, captures and fsyncs each check baseline after its
artifact directory exists and before the check, records the launch
intent/started transitions durably, and captures the final after the check
returns or handles failure without marking a check launched merely because a
final capture ran. Normal and pending artifact validation bind an
observation-bearing manifest to the current journal marker's workflow digest,
nonce, PR, stage and attempt; a marked version-2 manifest must carry that
matching observation, while a production caller explicitly without a marker
requires observation-free legacy evidence. Generic legacy manifest reads
remain available without inventing an admitted identity. Failed callback
persistence terminates and reaps the child through the existing runner handler
and returns an environment failure classification instead of PASS or a
fabricated result. The worker does not expose the observation directory to the
check subprocess and preserves the worker summary, per-check metadata, check
protocol and classifications unchanged.

Under the live workflow runner lock, `RecoveryCoordinator` runs existing
fixture reconciliation first and reconciles observations only for the current
covered attempt after the existing attempt/journal validation, saved-process
status guard and applicable fixture-cleanup/recovery decision, before any
workload admission or resolution. Lock authority is required unconditionally
for pending observation work even when `runner.lock` is absent or displaced. A
saved `ACTIVE` or `UNKNOWN` process preserves its existing refusal and receives
no missing-final capture or comparison; a launch without saved process identity
and without independently established quiescence is recorded as fixed
incomplete evidence rather than a final. A proven prelaunch attempt may record
one `RECOVERY_FINAL` from its original pinned baseline; a launched attempt may
do so only after the existing handler proves its process exited and any
applicable fixture operation is cleaned. Recovery derives the selected
worktree from `wt(pid)`, rejects any saved `record.worktree` conflict, and
accepts a manifest worktree only when it equals that selected worktree and the
manifest passes the shared PR/attempt/observation binding check; a conflicting
or invalid manifest marks its configured check slots with a fixed conflict and
never supplies a scan target or launch proof. Check targets are built from the
selected worktree plus the deterministic check artifact directory. After
validating a baseline and its pin, reconciliation compares the baseline's
complete canonical targets with the independently built targets before reading
any final branch, and validates saved normal or recovery final targets before
accepting an existing comparison or publishing one; a mismatch records fixed
`TARGET_MISMATCH` incomplete evidence without recapturing or publishing. A
valid already published normal or recovery final is validated and reused
without rescanning, and a second interruption reuses a valid recovery final
without overwriting it. Comparisons
are computed once only from two validated snapshots with matching targets and
time order; rejected collector comparison, missing or invalid baseline,
swapped/foreign/stale/corrupt evidence, conflicting check pins/launch state,
out-of-range check indices, check launch uncertainty (`CHECK_LAUNCH_UNCERTAIN`)
and over-limit results retain fixed `INCOMPLETE` records and never replace
earlier snapshots or become cleanup proof. Marker, manifest and directory clues
are merged conservatively; directory discovery never proves a launch. A check in
`PREPARED` with no launch signal may be recorded as `CHECK_NOT_STARTED`, while a
`LAUNCHING` or ambiguous legacy-false check gets no fabricated recovery final or
comparison. Observation recovery never changes attempt counts, historical
journals, check verdicts, fixture ownership, recovery branches or admission
guards, and never scans historical terminal journals to assign new evidence.

The host-only end-to-end gate now retains the 29 existing E1-P29 cases and adds
C30-C33 for fixture-free family capture, real rootless Podman/RustFS fixture
capture, child crash/restart including native fixture-free and fixture-aware
VERIFY check launch, interruption and locked recovery plus a second
interruption, and evidence refusal/control cases (33 unique mandatory cases).
The expanded C32 VERIFY subcases require independent orchestrator VERIFY
execution before any host qualification claim; ordinary focused tests alone
are not a substitute.

## Read-only diagnostic collection

The recovery guidance module (`recovery_guidance.py`) classifies saved checkpoint candidates using the existing recovery/admission predicates. Both execution refusals and the prominent `grind explain` recovery section use it. The renderer never edits state, acquires a workflow lock, executes agents, or substitutes for live recovery checks. The state-only view remains independent of the roadmap and guide; the overview also checks pinned input consistency. Only a supported candidate gets a command; manual reconciliation or waiting is explicit otherwise. Explicit CLI input/merge-policy flags are presentation context, not part of the execution identity.

`diagnostics.py` uses lazy shared local input snapshots and separate
overview/category renderers. The CLI can select config, roadmap, prompts,
state or fixtures, with an independent details flag, or all categories.
Prompt inspection reuses runtime selection and ordering without rendering
bodies. State-only inspection does not resolve guides or parse a roadmap.
Detailed state inventories in `diagnostic_state.py` use bounded no-follow
directory/file reads, allowlisted journal metadata and no worktree traversal.
They do not acquire the runner lock or verify historical artifact payloads.

`fixture_diagnostics.py` is collected only when the `fixtures` category is
selected. It reads the supported config declarations and parsed roadmap
requirements without changing them, reuses the strict lifecycle schema
validators and canonical path/identity rules for workflow operation/instance
records, and never opens `fixtures/private`, source snapshots, provider
receipts, logs or prompt/check payloads. Its workflow state root is the state
directory already passed to the diagnostic snapshot; the repo-wide standalone
journal is separate and cannot prove workflow ownership. Directory scans are
bounded to 500 entries each, displayed records to 1,000, each journal to the
1 MiB record bound, and PR rows to 1,000. Malformed, displaced, duplicate,
orphan, mixed-schema, symlinked or over-limit evidence is surfaced as sanitized
`INVALID`/`UNCERTAIN`/`TRUNCATED` evidence with a manual reconciliation warning;
it is never silently dropped or rendered as live readiness/cleanup authority.
The observation is deliberately non-atomic: a record that changes during the
read makes that operation `UNCERTAIN`, and offline evidence cannot prove current
service availability or external tenant isolation. Read-only diagnostics never
authorize cleanup, retry, stop or fixture admission. See
[Diagnostics](DIAGNOSTICS.md) for the operator contract and inspection limits.

### Standalone operator lifecycle (FIXTURE-05-B and FIXTURE-06-C)

FIXTURE-05-B adds an explicit operator lifecycle independent of workflow Step
Attempts. The parser exposes `grind fixtures list`, `check IDS`, `start IDS`,
`stop IDS` and `status`, sharing global/one leaf `--conf` duplicate handling,
the existing comma-list normalization/trimming/first-seen deduplication and
exact fixture-ID validation. FIXTURE-06-C routes runtime commands through the
shared `StandaloneFixtureController`: `list` remains offline and effect-free and
validates current TOML; `check`/`start` build the controller from current TOML
plus the configured roadmap `base-branch` and trusted source before effects;
`stop`/`status` accept an optional `--conf` syntactically but do not load
current TOML, and use the repo-wide standalone state root and saved journal pins
without requiring the original roadmap to authorize cleanup or reinterpret
edited TOML. Malformed selection or configuration on admission commands fails
before ambient reads, provider calls or a new standalone operation; recovery
still refuses missing, unsafe, ambiguous, foreign or uncertain saved evidence,
and there is no environment-variable bypass.

Standalone journal state is repo-wide rather than per-roadmap: its root is
`${XDG_STATE_HOME:-$HOME/.local/state}/codegrinder/standalone/<first 20 hex of
SHA-256 of the canonical Git common directory>`, with the existing private,
bounded, atomic FixtureStore file operations and scratch marker logic plus a
distinct `runner.lock` lease. Strict `codegrinder.fixture.standalone/1`
operation and instance decoders accept exact schemas and reject extra fields,
v1/workflow records, missing/reordered instances, duplicate IDs/ports/resource
names, swapped pins, unsafe/symlink files and mismatched purpose or ownership.
Standalone operations record purpose (`STANDALONE_CHECK`/`STANDALONE_START`),
pinned trusted selection, ordered fixture/instance IDs, phase, safe error and
cleanup disposition; instances record operation/sequence, provider/logical/
instance identity, `OPERATOR`/`EXTERNAL` ownership, pinned spec and digest,
original source/snapshot/topology/binding or external isolation/namespace,
private context, phase, handle, safe error and cleanup. Workflow recovery never
interprets standalone evidence, and historical standalone records remain after
cleanup.

Check and start select a trusted local base with `select_trusted_base` from the
configured roadmap `base-branch`, validate declarations and export collisions
before effects, allocate fresh operation/instance identities, persist every
intent and publish trusted snapshots before provisioning in requested order.
Checks always transition to cleanup before success; external checks accept only
`s3-bucket` or `probe-only`, capture ambient values once, probe and never
administer the service or expose exports. Starts accept only owned definitions,
refuse selected IDs with active or unresolved standalone starts, commit `READY`
only after the complete authenticated batch, survive restart and are never
automatically cleaned. Failed batches and recovery clean only proven new owned
resources in reverse acquisition order, release borrowed bindings and retain
unresolved records; they never replay a start or external probe. Stop resolves
each requested ID to one active operator-owned start, supports subset stop while
keeping a partially active batch `READY`, records per-instance cleanup intent
before destroy, reports repeat stops as already stopped and reports missing
records as `FIXTURE_OPERATION_NOT_FOUND`. Current TOML edits affect only future
check/start effects; stop, status and recovery never load current TOML and
always use saved pins. Internal
status is read-only, takes no lock and calls only provider `inspect` on
validated saved operator instances, showing saved phase separately from live
`ABSENT`/`READY`/`UNKNOWN`; external inspection remains `UNKNOWN`. Its safe
renderer includes validated purpose, saved instance and operation phases,
ownership, finite cleanup disposition and safe error code. A live `READY` is a
bounded provider observation, not admission or cleanup proof. The workflow
fixture diagnostic view never consumes standalone records, and standalone
ownership cannot substitute for fresh independent workflow/VERIFY fixtures.

The restricted Compose compiler and binding allocator admit only the two
explicit standalone purposes in addition to `WORKFLOW`, keeping their trusted
Git-blob, fixed RustFS topology and loopback allocation rules. Podman admission
allows `OPERATOR` only with a standalone purpose and matching pinned instance
record, returns handles with the context ownership and writes version-3
private receipts carrying exact purpose/ownership plus an exact
purpose/ownership label set. Existing workflow v1/v2 receipts and labels remain
readable without reinterpretation; operator ownership never accepts a workflow
receipt or label alone, and destroy requires the new receipt, names/digests,
pending token or exact saved IDs, fresh inspection and foreign-attachment
checks. External provider ownership remains `EXTERNAL` with unchanged destroy
refusal and purpose-limited admission. Public runtime diagnostics emit only
safe IDs, provider, purpose, saved instance/operation phases, ownership, finite
cleanup disposition, live status and allowlisted codes with valid
`status`/`stop` recovery actions. Raw provider output, credentials, ambient
values and traceback locals are never rendered.

The host-only `scripts/qualify-fixtures-e2e.sh` gate retains E1-E7 and H8-H14,
requires S15-S20 for standalone owned check/cleanup and non-interference, N21/N22
for installed Codex/Pi owned CODE -> fresh ordered VERIFY workflows, adds
P23-P29 for public workflow admission, retained additive resume plus ordinary
run crash continuation, real borrowed RustFS fresh/occupied/wrong-credential
controls, public standalone lifecycle, crash/foreign refusal and fail-closed
secret-free diagnostics, and adds C30-C33 for durable attempt observations
(33 mandatory cases). Its prerequisites include
installed authenticated default `codex` and `pi` CLIs (checked with `codex
login status` and `pi auth check --provider deepseek --model deepseek-flash
--json`), the supported adapter models, approved Codex workspace-write
networking, rootless Podman 4.9.3, the pinned RustFS digest, the locked `uv`
environment, available loopback ports and a private writable evidence
directory. It preserves its supplied artifact-directory `result.json` contract
and private sanitized receipts. Those remain pending until independent
orchestrator VERIFY; public fixture admission is supported only after the
qualified FIXTURE-06-C merge, and S07/S08 continue to depend on that merge.

## Concurrency: running several `grind` instances

Codegrinder supports multiple terminals or processes on one machine, but its
**current mutual-exclusion boundary is the workflow**, not the entire Git
repository or host. This is important when two roadmaps target the same checkout.

### What is locked today

The normal `grind run` CLI computes a state directory from the **resolved Git
repository path** and **resolved roadmap path** (see the preceding section).
The directory contains `runner.lock`, which the CLI opens and locks with an
exclusive, nonblocking Linux advisory filesystem lock:

```python
fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
```

If another `grind run` already holds that lock, the second invocation
**does not queue or wait**. It prints `STOP: ANOTHER_RUNNER_ACTIVE` and exits
with status **2**, before it constructs or runs its orchestrator. The lock is
held until that `grind run` exits, including while it remains in
`WAIT_CI` awaiting hosted checks or `WAIT_MERGE` awaiting a GitHub merge. The operating system releases the
lock when the file descriptor closes, including after a process terminates;
the `runner.lock` file can remain on disk and should not be manually deleted
to bypass locking.

```mermaid
flowchart TD
  A["Terminal A: grind run"] --> K["Workflow directory:<br/>repository + roadmap hash"]
  B["Terminal B: grind run<br/>same repository + roadmap"] --> K
  K --> L{"runner.lock<br/>exclusive nonblocking flock"}
  L -->|first holder| R["Run workflow<br/>lock held through WAIT_CI and WAIT_MERGE"]
  L -->|lock already held| S["STOP: ANOTHER_RUNNER_ACTIVE<br/>exit code 2"]
```

The lock is **advisory**: it coordinates invocations using the same lock path,
not unrelated programs modifying the checkout. It is acquired by the CLI
(`single_runner` in `engine.py`), not automatically by direct callers of
`DefaultOrchestrator`; embedding applications must provide equivalent
exclusion. `grind explain` is read-only and does not acquire this lock. It can
run alongside a workflow and shows a saved checkpoint, not a synchronized or
GitHub-reverified status.

### Concurrency decision table

| Simultaneous commands or environments | Current outcome | Explanation |
| --- | --- | --- |
| Two `grind run` commands with the same resolved repository and roadmap, using the same state root | **Second stops** | Identical workflow directory and `runner.lock` |
| Same repository and roadmap, but different `grind.toml` or guide options | **Second stops**, if the state root is shared | Configuration and guide do **not** contribute to the workflow ID; they are separately pinned for resume |
| Same repository, **different roadmap paths** | **Both may run** | Different workflow IDs and locks, even when the PRs overlap |
| Different Git repository paths | **Both may run** | Separate workflow IDs and state directories |
| `grind run` beside `grind explain` | **Both permitted** | `explain` reads but does not execute agents or take a runner lock |
| Same repository/roadmap with different `XDG_STATE_HOME` values | **Both may run** | Different lock-file roots defeat mutual exclusion |
| Direct `DefaultOrchestrator` usage without caller-managed locking | **No CLI lock guaranteed** | The caller bypasses `single_runner` |

**Risk when different roadmaps share one repository:** Even though their state
and worktree paths are separate, both may create or update a Git branch named
`prflow/<PR-ID>`, publish conflicting GitHub PRs, interfere with Git worktree
and ref operations, or modify overlapping code. Tests and performance
benchmarks may also contend for CPU, memory, disk or network resources—even
when the workflows use different repositories. Distinct state directories are
**not** proof of safe parallel operation.

### Recommended stronger model — not implemented

A future concurrency design should introduce two complementary levels of
mutual exclusion, acquired in a consistent order and released reliably:

| Proposed lock | Scope | Purpose |
| --- | --- | --- |
| Repository lock | One canonical Git checkout, **independent of roadmap or state directory** | Prevent overlapping PR/branch/worktree operations by different roadmaps |
| Workflow lock (existing) | Resolved repository + roadmap | Protect a particular workflow's state, journal and recovery |

For reproducible performance benchmarks, a separate **optional host-level
resource lock** could prevent workflows in *different repositories* from
benchmarking on the same host simultaneously. This is a proposed safeguard,
not a capability available in the current implementation.

**Operational guidance until these safeguards are implemented:** Run at most
one `grind run` against a given Git repository at a time, use a consistent
`XDG_STATE_HOME`, and do not launch concurrent performance benchmarks on a
shared host. Codegrinder's existing workflow-scoped lock prevents duplicated
invocations of *one* workflow; it does **not** enforce repository-wide or
host-wide isolation.

## Explicit PR selection and controlled forced planning

Normally `grind run` uses the injected `PRSelector` to execute the
first unfinished eligible roadmap PR and continue through later PRs.
The operator can instead specify **one exact roadmap identifier**:

```bash
grind run --pr BM-15
grind run --pr BM-15 -f
# or: grind run --pr BM-15 --force
```

Identifiers are matched **exactly** to roadmap `## <PR-ID>: ...` headings;
spaces are not permitted by the versioned roadmap parser (`"PR 15"`
is not a valid ID; `PR-15` or `BM-15` is). `--pr` executes **only that
PR**, not all remaining roadmap entries. Once GitHub confirms the selected
PR merged, the invocation exits without claiming the whole roadmap is done.
`-f/--force` is invalid without `--pr`.

### Normal explicit selection

Before launching agents, Codegrinder inspects all saved PR entries under
the workflow's exclusive `runner.lock`. It distinguishes a **recovery
conflict** (e.g. an interrupted `RUNNING` attempt or failed attempt) from
a **selection conflict** (e.g. another PR legitimately waiting for merge).
An explicit selection never silently recovers an unrelated incomplete PR.

If there is any conflict, `grind run --pr BM-15` returns a warning and
does not start agents:

```text
STOP: RECOVERY_REQUIRED: requested BM-15; unfinished execution: ...
Run 'grind run' to reconcile the existing workflow, or
'grind run --pr BM-15 -f' to request a controlled fresh PLAN.
```

For a healthy unfinished previous PR the warning begins
`PR_SELECTION_CONFLICT`. Neither warning claims that force is always safe
or available. An unknown PR ID, already merged PR, invalid input, or
unmerged/unverified required dependency is rejected regardless of force.
Completed dependencies are **reverified against GitHub**, not assumed
from a saved `DONE` label.

### Forced supersession — safety boundary

`grind run --pr BM-15 -f` authorizes abandoning an unfinished *operator
workflow*, **not** deleting its evidence, bypassing source scope restrictions,
or killing a previous agent process. Before changing state, the orchestrator
rejects:

- Any previous worker that is still **ACTIVE**, whose identity/status is
  **UNKNOWN**, or whose launch is ambiguous without a recorded process ID
  (including supposedly completed attempts that lack their launched
  child's identity)
- An interrupted untracked `PUBLISH` / GitHub operation, invalid attempt
  journal, or legacy state without sufficient evidence
- The target PR already published under its previous execution (requires
  external GitHub reconciliation first), including a remote branch from a
  prior forced generation whose publication cannot be ruled out
- Any unmet dependency, existing candidate branch/worktree, active runner
  lock, or unverified repo state
- Any configuration/roadmap/guide hash mismatch, or failed agent preflight

After these checks, Codegrinder persists an audit event, marks eligible
previous `RUNNING` attempts `SUPERSEDED`, and retains their process
evidence and journals. Older, unfinished PR entries become `STOPPED` with
a `superseded_by` reference, so normal sequential execution does not
silently restart them. A previous attempt of the **selected** PR is
snapshotted under `<state-dir>/overrides/<PR-ID>/<generation>.json`
and referenced by its SHA-256 digest. Original logs and artifacts are
retained.

The new planning attempt uses a **distinct branch, worktree, and artifact
directory**, based on a monotonically increasing generation:

```text
branch:       prflow/BM-15-force-00000001
worktree:     <state-dir>/worktrees/BM-15-force-00000001
new artifacts:<state-dir>/artifacts/BM-15-force-00000001
old artifacts:<state-dir>/artifacts/BM-15       (untouched)
```

Any existing file changes in the previous worktree remain untouched.
No previous branch is reset, PR is deleted, or verification/review check
is bypassed. The newly selected PR begins at **PLAN**, then follows the
usual plan/coding/verification/publication/review/merge state machine. An
additional force invocation creates a *new* generation, not a reuse of the
earlier forced worktree. If the prior target has a published PR, an operator
must reconcile/close that PR first rather than creating a competing PR with
the same roadmap identifier.

The lifecycle emits `PR_SELECTION_OVERRIDE`,
`RECOVERY_OVERRIDE_REQUESTED`, `RECOVERY_OVERRIDE_APPROVED`,
`ATTEMPT_SUPERSEDED`, and `FORCED_PLANNING_STARTED` events as
applicable. `state.json` retains the last selected override and an
append-only list of override metadata; `grind explain -c state -d` reports the
latest stored selection and supersession. It does **not** claim a force
operation is safe from offline evidence alone; process, Git, and workspace
checks are performed only by the locked execution path.

### Operator decision table

| Requested action and evidence | Decision |
| --- | --- |
| `grind run` | Existing automatic crash recovery then sequential PR selection |
| `grind run --pr BM-15`, no conflicting state, satisfied dependencies | Run only BM-15 from its existing durable stage |
| `--pr` while another attempt needs recovery or another PR is unfinished | Stop with actionable warning; no silent recovery |
| `--pr BM-15 -f`, previous agents provably exited, no remote target conflicts | Audit supersession, create isolated workspace, start fresh PLAN |
| `--force` but prior worker is active/unknown, Git operation ambiguous, or journal invalid | Stop for manual reconciliation |
| `--force` but required dependency not verified merged | Stop; never skip dependency |
| `--force` and target already published or completed | Stop; do not create duplicate PR |
| `grind run -f` without `--pr` | Invalid configuration |

The override changes **selection** and the authorized planning workspace,
not the workflow's correctness contracts. The existing per-workflow lock
still does not provide a repository-wide lock; concurrent separate
roadmaps remain unsafe (see [Concurrency](#concurrency-running-several-grind-instances)).

## Restart and crash recovery

Recovery is **evidence-driven and fail-closed**. Before launching agents or selecting another PR, `RecoveryCoordinator.reconcile()` inspects unfinished attempts, ensures the matching journal is present and valid, checks whether a prior agent process is still active (guarding against PID reuse), compares the current worktree to the baseline, and examines any attempt-specific terminal or publishing evidence. An already committed transition is checked against the artifacts required for its destination stage.

```mermaid
flowchart TD
  A["Saved RUNNING attempt"] --> B{"Journal valid?<br/>Prior process definitely exited?"}
  B -->|no / unknown| S["STOP — manual reconciliation"]
  B -->|yes| C{"Stage and evidence"}
  C -->|read-only or verify; unchanged tree| R["Safe retry"]
  C -->|coding; valid matching terminal result| V["Resume at VERIFY"]
  C -->|coding; launched + partial allowed edits| P["Preserve edits → REPLAN"]
  C -->|coding; no result + no edits| S
  C -->|publish; exact PR/base/HEAD confirmed| Q["Adopt existing PR → REVIEW"]
  C -->|wait for merge| M["Retry merge query"]
  C -->|already committed transition, evidence valid| T["Reconcile recorded transition"]
  C -->|anything conflicting| S
```

### Verification command deadlines

Ordinary VERIFY uses a separate process session per command. The runner
records its Linux process identity, drains both pipes incrementally into
private attempt files (128 MiB per stream) and checks authentication against
the same monotonic deadline. Closing both pipes early cannot bypass the
deadline. At expiry it sends TERM to the owned group, escalates to KILL
if necessary and checks group exit with bounded waits, even when the shell
has already exited. The failed step records `VERIFY_CHECK_TIMEOUT`,
`ENVIRONMENT`, no exit status and no functional verdict. Recovery checks
live exit again. An output-limit failure remains a runner error.

The fixture worker retains its existing supervised group and bounded
redaction boundary. Its deadline also covers the wait after pipe EOF.
The fixture manager retains ownership of any surviving descendants.
Neither an incomplete result nor an unproven cleanup permits ordinary
timeout retry for a fixture-linked attempt.

### Recovery decision matrix

This table summarizes the *implemented* conservative outcomes. Rows are evaluated only after checkpoint/journal integrity and prior-process safety have been established. An ambiguous branch always stops; a “retry” does not mean the system ignores identity or worktree checks.

| Observed condition at restart | Required evidence/guard | Recovery decision |
| --- | --- | --- |
| No interrupted attempt; ordinary saved checkpoint | Inputs and prior completion evidence remain reconcilable | Continue normal processing |
| `RUNNING` attempt missing/invalid journal, or legacy in-progress state without attempt evidence | None can establish safe execution identity | **STOP** for manual reconciliation |
| Prior process active or process identity uncertain | Cannot prove the old worker exited | **STOP**; do not launch duplicate agent |
| Attempt began but launch is recorded `NOT_STARTED` | Baseline/preparation evidence consistent | Retry preparation; coding may retry if worktree exactly matches baseline |
| Interrupted `PLAN`, `REPLAN`, `REVIEW`, or `VERIFY` | Previous process exited, matching HEAD and unchanged fingerprint; read-only rules respected | Safe retry same stage |
| Interrupted `PLAN`/`REPLAN` while process launch is uncertain | `LAUNCHING` but no process identity | **STOP** |
| Interrupted `CODE` or `CODE_FIXUP`, trusted successful `CodingResult` | Same attempt/PR/phase/model; successful exit; validated allowed paths and HEAD | Record result and resume at `VERIFY`; **do not recode** |
| Coding not launched | `NOT_STARTED` with identical baseline snapshot | Retry coding |
| Incomplete ordinary `VERIFY` check | Locked retry proof for the failed attempt, unchanged candidate, active plan, coding report, scope and publication. Check the saved process group for exit and bind timeout metadata to its journal. [Older runner stops](TROUBLESHOOTING.md#retry-an-incomplete-verification-check) require a separate evidence check. | Ordinary `grind run` allocates a fresh VERIFY and repeats every gate. It preserves the original failure and cannot authorize a corrective plan or pass from partial output. |
| Saved unhandled environment failure | [Investigation criteria](#investigating-a-failed-check) and a proven stopped checkpoint | Prompt-free `grind resume` requests read-only BLOCKER investigation of the existing evidence. |
| Failed completed `VERIFY` command (`VERIFY_CHECK_UNCLASSIFIED` or eligible `VERIFY_ENVIRONMENT_FAILURE`) | Matching full failed journal and result history, unchanged branch/worktree, intact pinned plan and successful coding journal/report; no agent admission during VERIFY, no roadmap hold | Restore VERIFY on ordinary `grind run`, run the exact checks again under a new attempt; pass → PUBLISH, recognized negative → REPLAN, unresolved → STOP. Preserve all prior evidence and attempt counts. |
| Coding process exited, no valid result, *partial changed* worktree | Known exited process; same HEAD; every changed file is in allowed scope | Keep partial edits; create recovery feedback; enter `REPLAN` before any further coding |
| Failed `CODE` or `CODE_FIXUP` with a [recognized terminal error](TROUBLESHOOTING.md#recover-a-failed-coding-attempt) | Exact stopped reason, failed journal, unsuccessful step result, confirmed exit, admission history, pinned inputs, in-scope worktree and verified publication | On the next ordinary run, retry coding if the original snapshot matches. Preserve changes and allocate one corrective plan if it differs. Require a new report in either case. |
| Interrupted `RUNNING` coding attempt, no trusted result and *unchanged* worktree | External side effects cannot be excluded | **STOP**, not a speculative retry |
| Coding result missing/malformed/mismatched or edits out of scope | Terminal proof or scope integrity fails | **STOP** |
| Interrupted `PUBLISH` or failed publication confirmation | Matching VERIFY journal and check results, exact verified candidate proven by publication intent or an unambiguous legacy fingerprint, clean worktree, matching origin ref, and one open same-repository PR with the expected branch/base/number and HEAD | Adopt confirmed PR; move to `REVIEW` without another commit, push or PR creation. Keep a failed journal unchanged and record a separate reconciliation. |
| Publish cannot be confirmed, conflicts with recorded SHA/base/number, or verified candidate cannot be proven | Inadequate publication evidence | **STOP** |
| Interrupted `REVIEW` after terminal decision pinned | Exited worker, matching worktree and prompt/audit evidence, valid pinned review decision and attempt admission | Reconcile the existing verdict and enter WAIT_CI without another review invocation |
| Interrupted `WAIT_CI` | Unchanged clean worktree, no agent launched, durable review/CI attempt evidence | Requery pending CI; finish a journaled rejected-review or CI-failure handoff without repeating the review or uncertain cancellation mutation |
| Interrupted `WAIT_MERGE` | Safe to check external merge status again | Retry merge query; only confirmed merge advances roadmap |
| Stage advanced in `state.json` but attempt still `RUNNING` | Transition legal and stage-specific artifact/PR/merge evidence valid | Mark committed transition reconciled, not a duplicate execution |
| Changed HEAD, modified read-only worktree, invalid attempt/state, missing evidence, unknown stage | Cannot prove safe continuation | **STOP** |

Publication pins the intended commit SHA, tree, prior published SHA, repository, branch, base and successful VERIFY attempt before pushing. A successful push is not sufficient: the orchestrator reads the actual origin ref and confirms the PR identity. Only absent/stale PR metadata (the prior published SHA) or a read-side PR lookup failure receives bounded confirmation retries (six observations with two seconds between retries, each query time-bounded). Conflicting identity, remote ref, or unrelated HEAD stops immediately. A failed PR query never proves absence; PR creation requires a successful empty lookup and is attempted at most once. A failed or interrupted confirmation can be reconciled on the next ordinary `grind run` when all evidence agrees. In legacy journals without the intended tree, automatic adoption is limited to an exact reproducible saved fingerprint of an ordinary all-unstaged or all-staged candidate committed as a single child of the saved baseline (or an already-clean verified HEAD). Ambiguous mixed staging, filtering or mode changes require manual reconciliation. Recovery never resets the worktree or changes the PR, and never waives independent review.

A stop requires operator investigation; Codegrinder does not guess whether an external side effect occurred. In particular, this design does **not** guarantee exactly-once execution of arbitrary agent actions. `grind explain` provides a read-only snapshot of the saved attempt and possible recovery blocker; it does **not** execute reconciliation or repair state.

## Structured agent handoffs: coding report and independent review

The coding harness (Pi) writes a JSONL event stream containing progress,
intermediate assistant/tool messages, and terminal events. The adapter drains
stdout/stderr concurrently to restricted diagnostic artifacts, but does **not**
pass that full stream to Codex. It selects the **last completed assistant
`message_end`**, checks that the process exited successfully and the agent
emitted a successful root `agent_settled` (explicit `aborted: false`, or an omitted abort flag with a final `agent_end` reporting `willRetry: false` and no outstanding retry), verifies provider/model identity, and
extracts only `type: "text"` content blocks. Tool results, thinking blocks,
intermediate assistant messages and raw stderr are excluded.

The nonempty, size-bounded final report is stored as an attempt-specific
`<phase>-<fixup-number>-<attempt-id>.report.md` under
`<state-dir>/artifacts/<PR-ID>/` (for example,
`code-0-BM-01-00000001.report.md`). The report is written privately and
atomically. The normalized `CodingResult` records its exact path and
SHA-256 digest along with existing process/attempt metadata; `state.json`
stores that result and the latest successful coding attempt ID. A completed
process without validated report evidence is **not** a completed coding step.

```mermaid
flowchart TD
  Pi["Pi JSONL: progress, tools, messages, settled"] --> Extract["Select final assistant message_end<br/>extract text blocks only"]
  Extract --> Evidence["Private report.md + SHA-256<br/>attempt-scoped CodingResult"]
  Evidence --> Verify["VERIFY code scope and deterministic checks"]
  Verify --> Publish["PUBLISH PR at frozen commit"]
  Publish --> Review["REVIEW: Codex receives untrusted coding report,<br/>PR requirements, frozen plan, diff and test evidence"]
  Review -->|PASS| Wait["WAIT_MERGE"]
  Review -->|CHANGES_REQUIRED| Feedback["Persist review-plan-N.md + summary/reference<br/>feedback-N.json"]
  Feedback --> Replan["REPLAN: exact current feedback, compact history,<br/>prior plan and actual worktree"]
```

Before passing the report to review, the orchestrator independently derives its
expected artifact path from PR, phase, fixup number and attempt ID, verifies
that it belongs to the **latest coding attempt**, checks its digest, validates
size and encoding, and refuses symlinks. The review prompt treats the report
as **untrusted claims**, not permission to bypass reviewing the actual Git diff,
required checks or acceptance criteria. After a fixup, the reviewer receives
the **fixup report**, not the superseded initial coding report.

On crash recovery, the same evidence checks apply before a recovered coding
attempt can advance to `VERIFY`; a missing, mismatched, invalid or tampered
report causes a fail-closed stop, never speculative re-execution. Previously
saved coding results without the report metadata cannot be assumed safe to
recover. The attempt journal remains the authority for whether the original
worker exited.

By contrast, Codex planning/review uses `--output-schema` and a dedicated
JSON artifact, rather than parsing its console narration. The review result
must have a validated `verdict`, brief `summary`, `findings` array, and
`plan_markdown`. Each finding has a unique ID, severity
(critical/high/medium/low), file, positive line or null, description,
and required fix. PASS requires an empty findings array; CHANGES_REQUIRED
requires at least one finding; STOP may include blocking findings.
PASS and STOP require an empty plan_markdown. On CHANGES_REQUIRED, the
orchestrator validates the plan against the same minimum structural
requirements as planning and pins it as `review-plan-N.md`, even if
no correction budget remains. Before checking correction budgets it writes
`feedback-N.json` with the summary, pinned plan reference, full
`review_findings` and any CI findings separately in `findings`. It supplies
these, the expanded plan_markdown, previous frozen plan and all earlier
feedback to the same PR's next planning invocation. These are mandatory baseline prompt
inputs, not optional supplemental template substitutions. Missing,
unpinned, tampered or invalid required feedback stops before planning
agent invocation. Historical pinned review results and feedback without
`review_findings` remain readable; legacy plans are not rewritten and no
finding list is inferred. New live review responses must include
`findings`. Deterministic verification failures still use synthetic
structured findings. The reviewer does not directly invoke coding: REPLAN must
independently validate and produce an approved plan before CODE_FIXUP.

The implementation boundaries are
`adapters/pi.py` (JSONL consumption),
`coding_reports.py` (shared extraction and integrity validation),
`interfaces.py` (`CodingResult`),
`engine.py` (prompt handoffs), `adapters/codex.py` (schema JSON),
and `recovery_runner.py` (restart reconciliation).

## Observability and relevant source files

The orchestrator logs INFO-level start/finish events around each step, with state, disposition, and duration, plus stop/error events. Console and rotating file outputs are independently configurable and may both be enabled. Persistent file logs default to the state directory's `logs/_run/` and `logs/<PR-ID>/`; raw agent stdout/stderr are separate restricted diagnostics. Validated review
and observed CI outcomes produce separate INFO `FINDINGS_SUMMARY` events
before transition/replanning (including budget-denied corrections). Each
bullet is a normalized single-line description of at most 80 characters;
the original structured content stays in the pinned artifacts. CI summaries
distinguish actionable errors from inconclusive or environment observations
and use job/check names rather than dumping raw logs. PASS is reported only
on the relevant successful gate. Reconciliation may repeat a summary, but
does not consume another agent attempt. See [Configuration](CONFIGURATION.md)
for log settings.

For further reading: `src/codegrinder/cli.py` (entry point and state path), `config.py` (loader/factory), `interfaces.py` (contracts), `engine.py` (state machine), `selection.py` (PR ordering), `recovery.py` and `recovery_runner.py` (recovery), `diagnostics.py` (`explain`), `run_logging.py` (logging), and `adapters/` (agent harnesses).

## Authentication health and suspension

Authentication checks are orchestrator-owned operational gates, not
Planning/Coding/Review steps. The CLI injects an authentication monitor
with per-identity and per-refresh-mode check scheduling. At each eligible
boundary, fixed agent identities and the selected attempt's adapter are
checked before attempt admission. During execution the adapter's
health callback performs non-refreshing checks on the same owner thread;
the existing child-process cleanup paths terminate interrupted agents.
Long deterministic checks use the same monitored communicate loop.
Model preflight and functional verdicts remain separate from these checks.

An authentication-specific runtime or monitor failure is represented
by a sanitized report, persisted in state.json under
`authentication_checks` and `authentication_suspension`. A stage not
started remains unstarted; a RUNNING attempt retains its original
identity, baseline, process and admission evidence, with an additional
`authentication_interruption` record. No successful step result or
negative code-quality finding is fabricated. No extra attempt slot is
charged for a health check. A new invocation rechecks authentication
and passes the unchanged attempt through normal recovery before any
further agent execution. In particular, an exited coding process with
no validated result and unchanged worktree remains ambiguous, while
in-scope partial edits require the existing continuation planning
procedure. Successful reauthentication is not itself recovery evidence.

The monitor never requests credentials or logs raw authentication
stdout/stderr. Expiry metadata is optional and independently represents
access and refresh tokens. No unsupported expiry is guessed. See
[Configuration](CONFIGURATION.md#authentication-monitoring).

## File-backed step inputs and handoff integrity

Agent adapters do not pipe one another's raw stdout. The orchestrator
owns typed task/result contracts and the durable artifacts. Before
admitting and launching each journaled agent invocation (PLAN, CODE,
REVIEW, REPLAN, CODE_FIXUP), it assembles the complete prompt, including
selected supplemental templates, writes its UTF-8 bytes privately and
atomically, then writes the version-1 provenance manifest.

```text
<state-dir>/
  inputs/<PR-ID>/
    <attempt-id>.prompt.md
    <attempt-id>.manifest.json
  artifacts/<PR-ID>/
    plan.md
    feedback-1.json
    plan-fixup-1.md
    code-0-<attempt-id>.report.md
  attempts/<PR-ID>/<attempt-id>.json
  state.json
```

Forced selections use their distinct worktree/artifact label for the
input directory; the attempt counter remains monotonic. Both files
are mode 0600 in a mode-0700 directory, fsynced and published without
replacing conflicting prior bytes. An identical orphan can be adopted;
a differing artifact at the same identity is a stop. The state and
attempt journal pin both SHA-256 digests, byte counts and paths before
the subprocess is launched. A manifest records PR ID, attempt ID,
stage, phase, selected adapter identity, worktree baseline, prompt
encoding and provenance sources (absolute path, role, digest, byte
count). Sources include the frozen roadmap/guide, applicable schema
and supplemental templates (complete original bytes, including headers, in aggregation order), active plan, applicable current and prior
feedback, coding report and available check logs. A source digest
describes its snapshot at prompt assembly: mutable check logs may
subsequently be replaced, but the exact prompt including excerpts
remains available.

The adapter verifies its prompt bytes and manifest digest against the
task's reference. Pi uses a private anonymous temporary file as stdin
in JSON mode, eliminating the per-argument OS limit and prompt exposure
in argv. Both Codex adapters also use stdin; the Pi model preflight
probe uses stdin too. Stdout/stderr retain their existing JSONL or
diagnostic roles. The 16 MiB UTF-8 limit for prompt and immutable
handoff artifacts is a local safety bound, not a guarantee that the
model's context window or output budget can handle that much input.
Review log snapshots are bounded at 128 MiB per file; their existing
small text tails are embedded in the review prompt. Codegrinder does
not estimate provider token counts heuristically.

`plan.md`, `plan-fixup-N.md`, `review-plan-N.md`, and `feedback-N.json` are persisted
with immutable names and pinned in the PR's `handoff_artifacts` index
before advancing the stage. Consumers verify the pinned bytes rather
than trust current filenames or headings. The compatibility
`fixup.json` is not an authoritative input. Review findings still
require a new approved corrective plan before CODE_FIXUP. Coding
report verification retains the existing attempt-bound digest check.

A resumed RUNNING attempt with recorded prompt provenance must match
the attempt journal and independently derived paths, both file digests
and manifest identity. A recovered plan or feedback transition must
prove its handoff digest. Missing/conflicting/tampered evidence fails
closed; no prompt artifact authorizes replay of uncertain side effects.
Legacy attempts without prompt provenance retain the existing recovery
rules, but consumption of an unpinned plan/feedback or recovery of its
committed transition is refused. Do not regenerate a digest from
unverified legacy bytes to bypass the gate.

`PROMPT_PERSISTED` operational events contain only metadata including
`prompt_bytes`; `grind explain -c state -d` exposes saved prompt/manifest paths,
digest and byte count without loading their contents or claiming live
verification. Input files can contain confidential project information.
They are not placed in the target checkout, committed, or automatically
deleted. Treat the runner and its state directory as trusted; hashes
are integrity evidence, not protection from an adversary able to
rewrite both the state and the files. Direct library calls without an
orchestrator attempt journal remain compatible with string tasks.

## Operator-authorized planning continuation

A completed PLAN or REPLAN with functional outcome BLOCKED and a
PLANNING_BLOCKED stop is eligible for explicit operator continuation,
not automatic retry. Under the normal workflow lock, the controller
checks selected PR/holds/dependencies, other PR conflicts, matching
terminal attempt and audit, StepResult history, agent admission counts,
remaining budgets, exited process identity, pinned prior prompt, exact
worktree/branch/baseline/scope and same-repository open PR/head/base (or
confirmed absence for unpublished work). No new branch or correction
cycle is allocated. Legacy/missing/mismatched evidence is a blocker.

The controller writes the UTF-8 supplemental prompt once under the PR's
private artifact directory, then atomically records its attempt-bound
digest and STOPPED-to-original-stage transition in state.json. An orphan
write can only be adopted with identical bytes; already admitted input
cannot be replaced. The old journal remains immutable. Before replacing
a completed blocked attempt at the same stage the controller rechecks
the admission and live identities. A repeated identical explicit resume
before the next attempt is admitted is idempotent. After admission,
ordinary interrupted-execution recovery applies. New planning
invocations consume their normal slots; subsequent corrections retain
prior prompts as ordered, pinned supplemental context. Review receives
the same context without waiving its independence. Coding authority is
still the validated plan. Resumed planning uses attempt-specific raw
response directories so prior blocked responses are not overwritten.

The prompt snapshot is included in normal prompt-input provenance.
It is neither part of the roadmap definition nor a configuration
override. No force supersession, direct DONE transition, plan replacement,
or gate bypass follows from operator continuation.

## Automatic blocker handling

The shared read-only BLOCKER stage handles a valid BLOCKED result from
PLAN or REPLAN, a STOP from REVIEW or an [eligible failed check](#investigating-a-failed-check). The controller
completes and journals the source attempt, preserves its exact blocker
and (for REVIEW) the pinned complete STOP response, and admits a handler
only after proving the source identity, process exit,
prompt provenance, worktree and published PR identity (or confirmed
absence), allowed paths, dependencies and remaining budgets. Other
execution failures and roadmap holds remain outside this path.

The handler owns a distinct per-PR Cycle step counter and routing
schedule. Omitted configuration inherits the planner's effective
identity, budget and overrides; explicit configuration has an independent
schedule. Compatible legacy checkpoints gain only the inherited identity
and an unused zero handler count. The agent runs read-only and receives
the exact submitted source planning or review prompt, including its
prior plan, feedback, guide and constraints. Review sources additionally
require exact clean published HEAD, open PR identity, pinned coding
report and STOP response; the complete response and findings are input
to the handler. It cannot modify the candidate or
approve a departure from the binding roadmap.

A response must conform to blocker.schema.json and runtime validation:
MITIGATION_PROPOSED with a nonempty resolution_prompt, or
OPERATOR_REQUIRED with an empty resolution_prompt and a nonempty
summary. Persist the response in a new private, attempt-specific
decision.json and pin it in the handler journal. The original source
journal stays unchanged. BLOCKER records a successful execution with
POSITIVE/MITIGATION_PROPOSED or BLOCKED/OPERATOR_REQUIRED, respectively.

After the completed handler's process and evidence are verified, commit
the decision reference and transition atomically:

- BLOCKER -> original PLAN/REPLAN on MITIGATION_PROPOSED for a planning source.
- BLOCKER -> REPLAN on MITIGATION_PROPOSED for a VERIFY source. Allocate
  one Correction Cycle and independently assess the proposed investigation
  or repair against the failed candidate and all retained obligations.
- BLOCKER -> REVIEW on MITIGATION_PROPOSED for a review source; the same
  HEAD receives a new independent review, with the old STOP and handler
  decision as untrusted observations. No STOP is rewritten or converted
  into an approval. No CI cancellation or new correction cycle occurs
  until the ordinary review/WAIT_CI path authorizes it.
- BLOCKER -> STOPPED on OPERATOR_REQUIRED, retaining the source attempt
  and stop reason. A deferred planning source admits explicit planning
  resume; a deferred review source admits the existing `resume --ci`
  path after independently validating both source and handler records.
  A deferred VERIFY source permits explicit corrective planning or ordinary
  retry after the prerequisite is restored.

Planning and review proposals allocate no new Correction Cycle. Before admitting another
planner/reviewer attempt (or an explicitly admitted review-source CI
continuation), revalidate the active handler/source and the continuation
transition. Clear only the active source context in the new attempt's
atomic state write; all decision history and artifacts remain. Historical
handler decisions are digest-verified and appended to planning/review
prompts, labelled as automated advice rather than maintainer authority.
A fresh reviewer must independently validate the original findings
and proposed mitigation; repairable findings require CHANGES_REQUIRED
and a complete corrective plan, even if critical. The planner must still
return READY. A successful handler result does not authorize CODE/CODE_FIXUP
or merge. Do not re-invoke for the same normalized planning blocker in
the same correction cycle after mitigation without new operator input.
Review STOP investigation occurs at most once per published HEAD; a
repeated STOP on that HEAD defers even if its wording changes.
Independent budgets bound other repeated investigations.

A crash after the planner's blocked result or reviewer's STOP is recorded
but before handler scheduling can recover that exact result, not rerun
the source agent without admission. An interrupted read-only handler can retry after the
normal process, audit, prompt and unchanged-worktree checks. A recorded
completed functional decision is finished/reconciled without another
handler call. A crash after finalization preserves the admitted
continuation. Missing or inconsistent evidence fails closed. A deferred
result is never automatically retried by ordinary run. Older STOPPED
checkpoints are not retroactively unblocked by the upgrade.

The artifacts remain in the private state directory, including exact
handler prompts/manifests, attempt journals, raw adapter output and the
normalized decision under artifacts/<worktree-label>/blockers/<attempt-id>/.
Diagnostics expose identity/outcome metadata, not prompt or response
content. The existing single-runner lock, immutable roadmap/config/guide
pins, scope checks, review and merge gates remain binding.


### Concurrent review / hosted CI join

The external GitHub Actions run is asynchronous; Codegrinder does not need agent threads. Publication transitions directly to REVIEW. A validated PASS or CHANGES_REQUIRED is written once to `review-decisions/<attempt-id>.json`, pinned in the review attempt and checkpoint, and reconciled at WAIT_CI. The accepted HEAD is assigned only after the pinned review PASS and live required CI pass on the same published HEAD. Earlier sequential WAIT_CI and stopped-review recovery checkpoints remain admissible through the legacy safe path, which still requires review before merge.

`parallel_review.py` handles rejection. It reads required check observations and discovers pull_request workflow runs with the exact HEAD and branch, requires explicit exclusive PR/repository/base association before cancellation, collects bounded failed-job logs (including completed jobs in active runs), and preserves unavailable diagnostic markers. It rechecks identity and collects newly observable child failures immediately before attempting cancellation. The journal contains cancellation intent and outcome; an interrupted intent is marked unknown and not blindly repeated. Unverified identity, incomplete diagnostics or failed cancellation do not authorize skipping review findings or weakening checks. The consolidated `feedback-N.json` retains the pinned complete reviewer plan reference, structured reviewer findings in `review_findings`, structured CI findings in `findings`, and check/run/cancellation observation; planner prompts require both to be addressed. Cancellation does not wait for the run to finish and may miss future errors. Existing limits apply: only validated corrective plans and fresh verification, publication, review and CI can qualify a corrected HEAD.


### Budget-exhaustion continuation

The controller adopts valid current attempt limits without a TOML fingerprint gate. Limits may increase or decrease without resetting counters. An append-only `attempt_limit_history` preserves historical limit validation, and each admitted attempt retains its actual agent identity and configuration revision independently of subsequent routing changes. `budget_recovery.py` checks the exhausted stop reason and counts, matching terminal attempt journal and verdict, admission history, exited worker or unlaunched operation, unchanged worktree, allowed paths, pinned plan/feedback and exact PR publication identity. A valid new pending correction handoff is allocated once after sufficient capacity exists. A legacy rejected review may reconstruct the handoff from its immutable pinned plan; a legacy CI failure may recover exact saved job observations. A legacy local VERIFY rejection can retry the deterministic checks on the unchanged snapshot. The state transition is audited separately from the old attempt; a recovered unlaunched step revalidates its admission after interruption. `grind run --pr ID` is ordinary explicit selection, not force selection or a budget reset. Unsupported or ambiguous stops do not receive automatic admission.

## Correction-cycle convergence

REVIEW and REPLAN independently investigate defect classes and violated
invariants across the affected implementation, including analogous consumers,
sibling entry points and failure paths. The corrective plan records a source-backed
closure matrix and meaningful test oracles under its existing headings; only
the validated REPLAN becomes coding authority. In-scope corrections of existing
obligations are not scope expansion. Out-of-scope architecture or acceptance
changes still require an operator decision.

Every historical rejected-review finding has a PR-Cycle-local reference
`review-N:ID`, where N is the feedback revision and ID is the review-local ID.
The structured review schema captures a defect class, relationship (new,
same_class, incomplete_prior_fix, regression or uncertain), prior references and
source/evidence rationale. New correlation metadata is validated and a new review
may not cite unknown historical references. Older six-field findings remain
readable without fabricated relationships. Correlation is advisory and does not
establish closure, suppress findings or authorize a PASS. STOP retains its meaning.

The orchestrator verifies the existing pinned feedback and referenced review plans,
then supplies a compact chronological index to REVIEW and REPLAN. It includes
the exact historic structured review findings, stable references, summaries,
candidate and artifact identities, and historic check/CI observations and
locators, without repeating old raw log tails or full structured-review proposals.
Legacy reviews without structured findings retain their proposal bodies. The current
feedback remains exact and appears once in REPLAN; the active prior plan remains
complete. All original artifacts and their provenance remain intact for inspection.
The projection is not a certification ledger or a new durable authority.

At the configured threshold (default 5 Correction Cycles; 0 disables),
each subsequent REPLAN receives a reassessment directive and an INFO
`CONVERGENCE_REASSESSMENT` event identifies the cycle. The planner considers the
whole authorized PR and common root causes before selecting a consolidated or
localized repair. It may not reset attempts, bypass evidence checks or modify
roadmap scope. Recovery continues to use the existing pinned artifacts and
attempt counters; the threshold is evaluated for the next planning invocation.

### Repeated required check names

WAIT_CI and WAIT_MERGE share a conservative required-check normalization
and qualification policy. Every distinct same-name observation is retained
in deterministic link order, not overwritten by another observation. Missing
required checks remain pending. Duplicate-name qualification requires distinct
linked GitHub Actions jobs, verified repository and head repository, exact
published HEAD/branch, applicable PR association, and current workflow attempt
and job identity/status. Push jobs can contribute read-only evidence on the
same branch/HEAD; this does not grant authority to cancel or rerun them.
Missing, malformed, stale, unsupported or ambiguous identities are refused.
Pending observations defer qualification; after all complete, all must pass.
The independent review gate and expected-head merge guard remain mandatory.

The legacy `ValueError: CI_CHECK_NAME_AMBIGUOUS` stopped WAIT_CI attempt and
new `CI_CHECK_IDENTITY_UNVERIFIED` failure can enter existing explicit CI resume
only through the audited failed-poll recovery path. Prior attempt records and
review verdicts are preserved, and continuation is revalidated after interruption.
Codegrinder's own quality workflow triggers on pull requests and pushes to main.


## Published base reconciliation

The explicit `resume --reconcile-base` operation owns a private, pinned
receipt under the workflow runner lock. The receipt binds the source
attempt/audit, exact published HEAD and existing open PR, original
worktree snapshot, newer base SHA, merge base, prepared merge tree and
conflict paths, roadmap definition and optional operator instructions.
PREPARED is durable before applying the tree. Recovery accepts the original
snapshot and index, the exact fully staged retained candidate when present,
or the exact merged index and worktree. ACTIVE and the new Correction Cycle
are saved together. Earlier review/CI pointers are removed
from active authorization, while the receipt and original attempt journals
retain historical evidence.

The existing HEAD remains unchanged while REPLAN and CODE_FIXUP address
the prepared tree. Scope checks use the pinned target rather than the
old merge base for staged and working changes; untracked paths are checked
separately. Before VERIFY, stage the resolved candidate. VERIFY rejects
remaining conflict markers or invalid diff hunks and runs every required
local check; the resulting staged baseline is immutable for PUBLISH.

An eligible completed VERIFY failure can enter the same read-only BLOCKER
or operator correction flow during ACTIVE reconciliation. Validate the
index and worktree against the failed snapshot and check the candidate
delta against the pinned target. Ordinary recovery keeps the pin.

An explicit base refresh at that stop requires a strictly newer descendant.
Use the exact failed tree with the previous target as its private parent
for a three-way merge. This preserves unpublished corrections and avoids
applying the old base changes twice. Pin the original receipt, attempt,
failed check evidence, merged tree and operator instructions together
with the pending correction before changing the index. Restart accepts
only the recorded input or the exact prepared result. A refresh allocates
one correction cycle and requires fresh qualification on the new target.

PUBLISH creates an unattached commit object with the verified tree and
exact ordered parents (old HEAD, pinned target), journals the intended
commit and checks its tree/parents before a compare-and-swap local ref
update and ordinary fast-forward push. The existing PR identity is
reconfirmed before the push and at completion. Interrupted publication
may reconcile only that exact intent, not repeat an arbitrary merge.
Git commit-tree is used for the pinned commit object; the explicit
mandatory verification, security and hosted gates remain authoritative.

On confirmed publication, archive the receipt reference and enter REVIEW.
Fresh independent review and hosted CI bind the new HEAD; the merge policy
is unchanged. A future conflicting base advance requires a new explicit
reconciliation.

REVIEW, qualified WAIT_CI, WAIT_MERGE and recorded base-conflict stops
require a clean worktree. A separate path accepts a published PR stopped
at a blocked REPLAN. Admission validates the same planning attempt, stop
history, prompts, feedback, process exit and publication as operator resume.
For an OPERATOR_REQUIRED deferral it also checks the handler's source,
journal and pinned decision. The receipt binds both attempt identities.
It keeps the original blocker and feedback available for reassessment.

Only that REPLAN path can retain edits matching the saved baseline.
An alternate index captures them before the merge. A private local ref
keeps the captured candidate inspectable. The merge uses this candidate as
input while the published commit retains the old PR head as its first parent.
Recovery checks the original proofs again during PREPARED. The first new
REPLAN must start from the exact staged result. A later blocked verdict
requires its own normal recovery. The operation never adopts an external
push, resets the branch, or amends the roadmap.

## Attempt-scoped verification artifacts and investigation

Each journaled VERIFY command has its own private persistent artifact
directory, supplied through `CODEGRINDER_CHECK_ARTIFACT_DIR`. Its optional
versioned result.json is bound to the actual command exit status; absent
reports retain existing classification and contradictory reports fail
closed. Eligible completed failures can enter a
[read-only BLOCKER investigation](#investigating-a-failed-check). Admission requires the
unchanged worktree, frozen plan, valid coding result, exact failed audit,
pinned check output and live publication evidence. A handler's mitigation
allocates a new correction revision; deferral permits operator repair and
retry or explicit corrective planning. The failed attempt remains FAILED,
and no repair skips independent VERIFY. Existing budgets and candidate/check
deduplication limit automatic investigations. See
[configuration](CONFIGURATION.md#check-artifacts-and-result-protocol).
