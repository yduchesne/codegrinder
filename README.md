# Codegrinder

Codegrinder is an installable Python package for executing a **versioned pull-request roadmap** through a deterministic, resumable workflow. It uses pluggable step interfaces: Codex plans, Pi codes, Codex independently reviews and investigates blocked planning and review results; the controller owns PR ordering, Git operations, CI gates, review/fixup cycles, and durable state. The framework is a **pilot**, not production-validated for unsupervised use.


The [fixture architecture](docs/FIXTURE_ARCHITECTURE.md) and [fixture roadmap](docs/roadmap/fixtures/ROADMAP.md)
define orchestrator-managed test services. FIXTURE-01 adds declarations and
provider contracts, and FIXTURE-06-C implements public fixture admission on the
qualified lifecycle; the feature becomes a supported capability only after
independent host VERIFY, review, hosted CI and the qualified FIXTURE-06-C
merge. The checked-in `grind.toml` selects this roadmap for native
self-hosting with automatic merge and automatic authoring-guide discovery.
The separate [sandbox roadmap](docs/roadmap/sandbox/ROADMAP.md) will
integrate the qualified fixture subsystem after that merge.

FIXTURE-05 adds `--fixtures IDS` parsing to `grind run` and `grind resume`;
the additive, stably deduplicated fixture selection is persisted per PR Cycle.
FIXTURE-06-C connects those public workflow entry points to the fixed
production `FixtureRuntime` (only `podman-compose` and `external` concrete
providers) after strict configuration, roadmap and selection validation.
Fixture-free work keeps its ordinary non-fixture path and invokes no provider.
Public standalone `grind fixtures check`, `start`, `stop` and `status`
dispatch through the shared `StandaloneFixtureController`, while `list`
remains offline and read-only. Standalone operations keep a separate
repo-wide journal, lock, saved pins and version-3 operator receipts.
FIXTURE-06 adds the read-only `grind explain -c fixtures` (and `-d`) diagnostic
category for validated declarations, current versus saved requirements and
recorded workflow fixture evidence with explicit historical/uncertain labels;
it is offline, never reads private fixture storage or contacts providers, and
never authorizes cleanup or retry. The reviewed fixture subset remains the
restricted Compose/RustFS and external `s3-bucket`/`probe-only` contract with a
dedicated disposable endpoint and fresh per-attempt operations, and the
host-only `scripts/qualify-fixtures-e2e.sh` gate requires 29 accumulated cases
(E1-E7, H8-H14, S15-S20, N21/N22 and P23-P29). Public fixture execution is
qualified only after independent host VERIFY, review and hosted CI confirm
this FIXTURE-06-C candidate and it merges; it is not yet a released capability.
The external Quervant pilot has not been performed, and sandbox S07/S08 still
depends on the qualified FIXTURE-06-C merge.

The separate [assessment architecture](docs/ASSESSMENT_ARCHITECTURE.md) and
[assessment roadmap](docs/roadmap/assessment/ROADMAP.md) describe the planned
read-only, agent-driven roadmap assessment and preventive initial-plan gate.
This is not yet an available CLI command. The fixture roadmap remains the
checked-in self-hosting default.

The [core metrics roadmap](docs/roadmap/metrics/CORE.md) plans local JSONL
attempt history, LLM usage/cost accounting, size-based file rollover and
`grind metrics` terminal visualization. These are planned capabilities, not
currently available CLI behavior. The later [Prometheus and Grafana roadmap](docs/roadmap/metrics/GRAFANA.md)
captures export and default-dashboard requirements; it is provisional, must
be revised before execution, and deliberately holds every PR as `STOPPED`.

## Installation from GitHub

Codegrinder is distributed directly from GitHub through `uv`. **No PyPI publication or registry credentials are needed.** Install Python first:

```bash
uv python install 3.14
```

Install Codegrinder from either `main` or a Git release tag:

```bash
# Option 1: Install from main.
uv tool install --python 3.14 \
  "git+https://github.com/yduchesne/codegrinder.git@main"

# Option 2: Install from a Git release tag (example: v0.1.0).
uv tool install --python 3.14 \
  "git+https://github.com/yduchesne/codegrinder.git@v0.1.0"
```

Choose one installation option. `@main` selects the current main-branch revision; a Git tag selects a specific release. Use an existing published tag for reproducible installs (`v0.1.0` is an example).

Verify the installation:

```bash
grind --help
```

`uv` installs the `grind` CLI in an isolated tool environment. Ensure the tool executable directory reported by `uv tool dir --bin` is on `PATH`.

Codegrinder requires Python 3.14+ and, for actual workflow execution, independently installed and authenticated `git`, `gh`, `codex`, and `pi` CLIs. An installation does **not** set up external agents or their credentials. See [CLI installation and authentication](docs/INSTALLATION.md#external-cli-installation-and-authentication), including official upstream links, and the [first-run checklist](docs/GETTING_STARTED.md). The existing `./install.sh` is for contributors building from a source checkout (development dependencies, pre-commit, and an editable tool install), **not** for ordinary users. Workflows are run from the target project's Git checkout.

## Documentation

**New to Codegrinder?** Start with [Getting started](docs/GETTING_STARTED.md):
install the CLIs, authenticate GitHub/Codex/Pi, prepare a small roadmap and
initialize and configure `grind.toml` with `grind init`, customize the seeded authoring guide if needed, run `grind explain`, then review
your first real PR. For failures, use
[Troubleshooting](docs/TROUBLESHOOTING.md).

- [Getting started](docs/GETTING_STARTED.md) — practical, complete first-PR walkthrough and official CLI references
- [Installation](docs/INSTALLATION.md) — `uv` installation plus each external CLI's installation, authentication, upgrades and uninstall
- [Roadmaps](docs/ROADMAP.md) — product-version planning, PR identifiers, execution order and the roadmap format, including [host-only verification](docs/ROADMAP.md#host-only-verification-checks)
- [Core metrics roadmap](docs/roadmap/metrics/CORE.md) — planned local attempt records, accounting, rollover and CLI visualization
- [Prometheus and Grafana roadmap](docs/roadmap/metrics/GRAFANA.md) — provisional future export and convenience dashboards; revision required before execution
- [Diagnostics](docs/DIAGNOSTICS.md) — workflow overview, diagnostic categories including read-only fixture inspection, detailed inspection and troubleshooting commands
- [Configuration](docs/CONFIGURATION.md) — `grind.toml`, models, providers, defaults, paths, overrides and logging
- [Troubleshooting](docs/TROUBLESHOOTING.md) — authentication, models, verification failures, recovery and concurrency
- [Terminology](docs/TERMINOLOGY.md) — authoritative definitions of Workflow, PR Cycle, Correction Cycle, Step, Step Attempt, stages, and outcomes
- [Architecture](docs/ARCHITECTURE.md) — step outcomes, interfaces, lifecycle, durable state and recovery
- [Sandbox architecture](docs/SANDBOX_ARCHITECTURE.md) — planned provider contracts, security boundaries and lifecycle
- [Sandbox roadmap](docs/roadmap/sandbox/ROADMAP.md) — planned implementation and qualification
- [Releasing](docs/RELEASING.md) — maintainer versioning, CI gates, Git-tag releases and rollback
- [Security and SBOM](docs/SECURITY_AND_SBOM.md) — development checks and supply-chain controls

## CLI

```bash
grind --help                 # Root help and command hierarchy
grind run --help             # Run-specific flags and help
grind init --help            # Initialization options

grind init                        # Seed the current project without overwriting files
grind init --dir /path/to/project # Seed another directory

grind run                         # Use configured roadmap and automatic guide discovery
grind run --pr BM-15              # Execute only BM-15 if no conflicting unfinished work
grind run --pr BM-15 -f           # Request safe supersession and fresh BM-15 planning

grind run \
  --guide docs/DETAILED_PR_PLAN_AUTHORING_GUIDE.md \
  --roadmap docs/ROADMAP.v2.md     # Both explicit paths override TOML

grind --conf /path/to/project-agents.toml run \
  -g docs/DETAILED_PR_PLAN_AUTHORING_GUIDE.md \
  -r docs/ROADMAP.v2.md

# Equivalent configuration placement:
grind run --conf /path/to/project-agents.toml -g guide.md -r roadmap.md
```

`run` processes the entire ordered roadmap, automatically resuming the next incomplete PR. The roadmap is selected by `-r` / `--roadmap` or `[plan.roadmap].path` and is required. The guide is discovered automatically from the prompt roots unless `-g` / `--guide` (or an explicit `[plan.guide].path`) selects a single guide. See [authoring guide lookup](docs/CONFIGURATION.md#authoring-guide-lookup). Both CLI paths and TOML paths resolve relative to the current working directory when relative; absolute paths are used as supplied (both accept `~` expansion). The `--conf` file can be located anywhere: its directory does **not** change the base for `[plan.roadmap].path` or `[plan.guide].path`. The roadmap must follow the [roadmap authoring convention](docs/ROADMAP.md), not an unstructured prose roadmap.

### Initialize a project

Run `grind init` in the target project's directory (or pass
`--dir /path/to/project`). The command works from an installed wheel or
source distribution, offline, without requiring Git, GitHub, agent
authentication, a roadmap, or an authoring guide.

```text
<project>/
├── grind.toml
└── .codegrinder/
    └── prompts/
        ├── pr_planning_authoring_guide.md
        ├── plan/
        │   ├── general.prompt.txt
        │   └── replan/
        │       └── general.prompt.txt
        ├── review/
        │   └── general.prompt.txt
        └── blocker/
            └── general.prompt.txt
```

The default `grind.toml` lists the agent, prompt, logging and authentication
defaults; the example roadmap and authoring guide paths are commented out
until you configure them. Only the roadmap path must be supplied. The packaged
planning authoring guide and supported supplemental templates are copied
byte-for-byte, preserving their relative paths and filenames.
The copies become project-local overrides. Review and commit the nonsecret
`grind.toml` and `.codegrinder/` directory to source control alongside the
roadmap so the project's instructions are reproducible. Do not ignore the
entire `.codegrinder/` directory or store credentials there. Runtime state,
worktrees, session traces and logs remain outside the checkout in the
per-workflow XDG state directory.

Initialization creates missing directories and files only. Existing
regular files (including customized guides, prompts, and even invalid TOML)
are preserved unchanged; rerunning after an upgrade seeds missing resources
without overwriting your changes. Unsafe path components, symbolic links
and conflicting file types at managed destinations cause a stop. No
workflow state or Git state is created or modified. There is no force
option. If an I/O failure interrupts initialization, fix the cause and
rerun safely.

After initialization, create or select the roadmap, edit `grind.toml`,
review the seeded authoring guide and supplemental prompts, and run
`grind explain` **from the target directory**. An explicit
`--dir` does not change your shell's working directory.

### PR selection and forced planning

`grind run` preserves automatic crash recovery and runs the normal
dependency-ordered roadmap. With `--pr`, you can select **one exact**
roadmap PR ID, e.g. `grind run --pr BM-15`. PR IDs cannot contain spaces;
`"PR 15"` is invalid. The command stops after that PR merges.

If unfinished or ambiguous work is found, explicit selection stops with
a recovery or selection-conflict warning rather than silently resuming
an unrelated PR. `grind run --pr BM-15 -f` requests controlled
supersession and **new planning** for BM-15, but does not override active
worker safety, unresolved publishing, dependency checks, or an existing
published target PR. Previous files, journals and Git history remain intact;
the new run receives a unique branch and worktree. `-f` alone is invalid.

See [Architecture: explicit PR selection](docs/ARCHITECTURE.md#explicit-pr-selection-and-controlled-forced-planning)
and [Configuration](docs/CONFIGURATION.md#explicit-pr-selection-and-recovery-override).

## Inspect configuration and workflow progress

`grind explain` is read-only. By default it prints a compact workflow
overview: effective inputs, configured agents, last checkpoint, next PR,
saved progress and important diagnostic findings. If the workflow is stopped,
interrupted or waiting, the **Recovery** section at the top identifies the affected
PR, next action and recommended command (when one is supported). Start there;
you do not need to memorize when to use `run` versus `resume`. Execution errors
and interruptions print the same guidance, including a corrective alternative
when a command does not match the saved state.

```bash
grind explain
grind explain -d
grind explain -c prompts -d
grind explain -c state -d
grind explain -c config -c roadmap
grind explain -a -d
grind explain --help
```

Use the `config`, `roadmap`, `prompts` or `state` categories to focus
inspection. Repeat `-c/--category` for multiple categories; use
`-a/--all` for the overview plus every category. `-d/--details` expands
the selected information. The detailed state view lists managed artifact
paths without following symlinks, entering worktree source trees or
dumping private file contents.

The exact state file location is reported even before initialization.
Configuration, roadmap and guide overrides retain their usual semantics.
No agents, GitHub queries, locks, checkpoints or artifact writes occur.
Saved checkpoints are not proof that an interrupted operation completed.
See [Diagnostics](docs/DIAGNOSTICS.md) for the complete command reference,
category contents and troubleshooting examples.

## Agent configuration (`grind.toml`)

Configuration discovery is explicit and predictable:

1. Without `--conf`, Codegrinder loads `./grind.toml` from the **current working directory** if it exists; otherwise the built-in defaults apply.
2. With `grind --conf PATH` (or `grind run --conf PATH`), Codegrinder loads exactly that file. Any file name is accepted; it does not have to be `grind.toml`.
3. An explicitly specified but missing file, malformed TOML, unknown setting, unsupported adapter, or invalid value is a **hard STOP**. There is no silent adapter/model fallback.

Run `grind init` to create the installed package's default configuration in your working directory. The checked-in [`grind.toml.example`](grind.toml.example) mirrors that packaged template. Uncomment and set the project-specific path entries; for example:

```toml
[plan.roadmap]
path = "docs/ROADMAP.v2.md"

[plan.guide]
path = "docs/DETAILED_PR_PLAN_AUTHORING_GUIDE.md"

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

[steps.review]
adapter = "codex"
model = "gpt-6-sol"
reasoning_effort = "high"
max_attempts = 3
```

**Attempt routing:** all step counters are **one-based** and scoped to the logical
step in each PR Cycle. For example, adding
`[[steps.code.overrides]]` with `from_attempt = 2`, `adapter = "codex"`,
`model = "gpt-6-sol"`, and `reasoning_effort = "high"`
uses the configured Pi adapter for the first coding attempt and Codex
for later coding attempts. The override must contain a **complete**
adapter configuration; see the [full configuration guide](docs/CONFIGURATION.md#attempt-routing-choose-an-agent-by-attempt-number)
for a copyable example, precedence rules, preflight, and recovery.

Step adapter settings inherit the defaults when omitted. `plan.roadmap` has no built-in path default: supply it in TOML or on the CLI. `plan.guide` is optional; when omitted, the authoring guide is discovered automatically. A configured table must have exactly one string key, `path`; nonexistent files are rejected when selected for execution. A CLI override does not require the overridden TOML path to exist. The Codex CLI model ID for **GPT-6 Sol** is `gpt-6-sol`, *not* `gpt-6`; DeepSeek's current Flash API model ID is `deepseek-flash` (not the compatibility alias `deepseek-v4-flash`). Pi selects the model via its own `--provider` and `--model` options. You must ensure that **your installed, authenticated Codex and Pi harnesses expose these exact model IDs**; configurations must use IDs valid for the selected harness, not display names. Codegrinder checks identifier syntax and passes exact IDs to the relevant CLI, stopping on an invocation error. It cannot infer account-specific model entitlements and will never replace an unavailable model with another one automatically. Use `pi --list-models` and Codex's model picker to check local availability before your first run.

Only `codex` is supported for planning/review, while coding supports `pi` or `codex` in this first version. Protocols allow additional adapters without redesigning the controller. `grind.toml` may be committed to each target repository to version the agent selections; the tracked `.example` is the public configuration template. Store API credentials in the harnesses' own authenticated mechanisms, **not** in the TOML file.

## Step results and failure classification

Codegrinder records **execution status separately from functional outcome**.
A valid Codex `CHANGES_REQUIRED` review is `SUCCEEDED / NEGATIVE` and
leads to `REPLAN`; a valid `BLOCKED` plan is `SUCCEEDED / BLOCKED` and
triggers eligible blocker investigation, while a `STOP` review causes a
controlled stop. An `OPERATOR_REQUIRED` handler result is likewise a
successful blocked outcome, not an execution failure. Missing executables,
disk exhaustion, malformed responses and uncertain verification output are
execution failures, not code-quality verdicts. Each stage's structured result
is retained in the workflow state/attempt journal and logged with separate
`execution_status`, `outcome`, `verdict`, and sanitized failure metadata.
See [Architecture](docs/ARCHITECTURE.md#step-execution-status-versus-functional-outcome)
for the result model, error categories, decision matrix and recovery behavior.

## Orchestrator and completed-roadmap reconciliation

The public `Orchestrator` protocol exposes `run() -> int`. The default
`DefaultOrchestrator` receives an immutable `WorkflowContext`, injected
`PlanningStep`, `CodingStep`, `ReviewStep`, and `BlockerStep` implementations, and an
optional `PRSelector`. The CLI constructs those dependencies; it does not
own the lifecycle. The legacy `Controller` remains as a compatibility shim.

`SequentialPRSelector` chooses the first incomplete PR whose declared
predecessors are complete. The roadmap uses strict `## PR-ID: title` headings and an optional
`### Status` field per PR. Status aliases are case-insensitive and normalize
to PENDING, IN_PROGRESS, DONE, BLOCKED, FAILED or STOPPED. The last three
are operator holds: sequential execution stops at that PR without rewriting
its saved checkpoint; even explicit PR selection and forced execution
cannot override a hold on the selected PR. IN_PROGRESS requires a saved
checkpoint. See [roadmap identifiers and statuses](docs/ROADMAP.md)
for the exact grammar, aliases and decision table.

**Roadmap status is not merge evidence.** Before `grind run` selects work,
the orchestrator reconciles every roadmap completion label and persisted
completion with a uniquely matching GitHub PR whose branch is
`prflow/<PR-ID>`, whose base matches the roadmap, and whose state is
`MERGED` with a merge timestamp and commit SHA. Missing, ambiguous,
wrong-base, unmerged, or contradictory evidence triggers a hard stop;
completion never silently skips unmerged work or promotes a partially
executed local PR to DONE. Existing in-progress state is preserved.
A status-only edit is reconciled on the next invocation; changing the
execution definition still requires explicit state reconciliation.

## Steps and contracts

`src/codegrinder/interfaces.py` defines `PlanningStep`, `CodingStep`, `ReviewStep`, and `BlockerStep` protocols, with immutable task data classes. `src/codegrinder/adapters/` houses the Codex and Pi implementations. The engine depends on those protocols, not specific agent CLI APIs; `config.py` is the adapter factory/validation boundary.

1. Select or resume the **next unfinished PR** in roadmap order, after verifying completion evidence and dependencies; prepare or reuse its isolated Git worktree.
2. **Plan** using Codex in a read-only sandbox, with the frozen detailed plan authoring guide; validate schema and required plan headings.
3. **Code** using the selected coding adapter, restricted by a plan, allowed paths, and a decision matrix. Execute every unmarked local roadmap check, diagnose failures, and repair code or add meaningful tests until all agent-owned checks (including coverage floors) pass within the same coding invocation. Implement explicit `host-only:` gates, but leave their execution to independent VERIFY. The coding agent cannot create the PR or merge it.
4. **Verify** independently: enforce changed-file scope and run every configured deterministic check in roadmap order, including mandatory host-only gates. A recognized coverage failure triggers a corrective plan; environmental or unknown failures stop with precise check diagnostics.
5. **Publish** the branch/PR via GitHub CLI and independently **review** at the frozen commit SHA using Codex.
6. **Fix up** via the selected coding adapter when necessary, within a limited budget; apply the same mandatory local-check contract and independently repeat verification and review.
7. **Wait for merge** and required checks. Only GitHub-confirmed merges advance the roadmap.

The run is pinned to the parsed roadmap execution definition. TOML configuration and the effective authoring guide are operational: stop the runner, change supported agent models, reasoning effort, adapters, routes, limits or the authoring guide, and run or resume normally. Each invocation freezes the current valid guide for future agent attempts. Configuration revisions, guide changes and per-attempt identities are recorded for audit, not used as a workflow-wide authorization gate. Previous attempts, plans, verification and review evidence remain intact. See [configuration changes](docs/CONFIGURATION.md#change-configuration-during-a-workflow). Runtime state, plans, session traces, and logs reside outside the checkout under `${XDG_STATE_HOME:-~/.local/state}/codegrinder/<stable-repo-roadmap-id>/`. A lock blocks concurrent execution of the same workflow.

The roadmap supplies the default `merge-mode` and required CI checks. Optional `[workflow].merge_mode` in TOML overrides the default; `grind run --merge-mode manual|auto` has highest precedence. Effective `auto` prefers a direct squash merge, using GitHub auto-merge only when needed and enabled, after accepted review and passing required checks; effective `manual` makes no merge request. GitHub protection/approval rules remain authoritative, and both modes advance only after **GitHub confirms the merge**. Switch policy between invocations without resetting the workflow. Manual mode does not cancel an already enabled auto-merge; cancel it explicitly with `gh pr merge PR_NUMBER --disable-auto` if desired. See [Getting started: run or resume the next PR Cycle](docs/GETTING_STARTED.md#6-run-or-resume-the-next-pr-cycle) and [Merge policy](docs/CONFIGURATION.md#merge-policy-automatic-first-manual-second).

### Host-only verification

Each journaled VERIFY check receives an absolute private
`CODEGRINDER_CHECK_ARTIFACT_DIR` beneath the local workflow state directory:
`artifacts/<PR-ID>/verify-<attempt-id>/check-<index>-artifacts/` (mode 0700).
A script can save sanitized reports there and optionally produce the
[versioned check-result protocol](docs/CONFIGURATION.md#check-artifacts-and-result-protocol).
No files from temporary directories are copied automatically. For new or
repaired in-scope repository-owned qualification scripts, the core PLAN,
REPLAN and BLOCKER prompts now require the appropriate evidence and result
protocol migration to be specified in the validated plan. Only CODE or
CODE_FIXUP implements those changes. The planning and investigation agents
remain read-only, and existing project prompt overrides cannot suppress
the core contract. No manual export of the variable is needed.

A completed, unclassified nonzero check can now enter bounded read-only
BLOCKER investigation. A mitigation creates a fresh REPLAN; a deferral
preserves the failed evidence and returns control to the operator. The
handler never marks the failed check passed.


Declare checks that need the orchestrator's local host capabilities in the
roadmap, rather than requiring a coding agent to run them inside its sandbox.
For example, in a project that implements the indicated integration script:

```markdown
### Checks
- uv run --no-sync pytest
- host-only: bash scripts/qualify-integration.sh
- git diff --check
```

The unmarked commands must pass in the coding invocation. The host-only
command is left pending at coding handoff. VERIFY runs all three in order
before publication; the command is mandatory and its result is retained
with the attempt evidence. Required hosted GitHub checks remain separate.
No new CLI flag or TOML setting is needed.

This is an execution-ownership contract, not a new security sandbox.
Authorize only trusted commands and scripts on an appropriately isolated
runner. A plan or review cannot grant additional host-command authority.
See [roadmap syntax](docs/ROADMAP.md#host-only-verification-checks),
[host prerequisites](docs/INSTALLATION.md#host-only-qualification-prerequisites),
[recovery](docs/TROUBLESHOOTING.md#host-only-verification-failures), and
[adding future checks to an existing workflow](docs/ROADMAP.md#add-future-qualification-checks-between-pr-cycles),
and [admitting checks after blocked initial PLAN](docs/ROADMAP.md#add-qualification-checks-after-a-blocked-initial-plan).

### Run corrective PRs before returning to stopped work

If a stopped PR needs a separate fix on the base branch, merge a
[roadmap amendment with corrective prerequisites](docs/ROADMAP.md#suspend-a-pr-for-corrective-prerequisites).
Mark the original PR `SUSPENDED`, insert the new PRs immediately before it
and update its dependencies. After pulling the amendment, use ordinary
`grind run` from the original checkout. Codegrinder preserves the original
worktree and attempt counts, runs the corrective PRs, verifies their merges
and returns to planning on the original PR before continuing downstream.

## Safety and limitations

- **Unattended operation is not production-validated.** Run a disposable-repository integration pilot before enabling `merge-mode: auto`.
- Codex planning/review use CLI read-only sandboxing. Codex coding uses its `workspace-write` sandbox, whereas Pi coding uses the runner's filesystem permissions. Neither arrangement is a full process/container security boundary: isolate the runner and keep GitHub credentials away from coding agents.
- The coding agent is instructed not to commit/push, and the controller checks changed paths; this is **not** an OS-level sandbox or credential boundary.
- Model IDs are checked for format, but actual model availability is provider/account-specific; a model rejected by the underlying harness produces a stop, not substitution.
- Planning and review outputs are validated; not all semantic requirements can be mechanically verified.

## Tests

```bash
uv sync --group dev
uv run ruff check src tests
uv run mypy src/codegrinder
uv run pytest     # Enforces >=85% statement/branch-aware coverage
```

GitHub Actions runs under Python 3.14, verifying the installed `grind`
entry point, Ruff, mypy, and coverage enforcement. The `pytest` configuration
fails the build whenever total Codegrinder source coverage falls below 85%.
 Integration tests with actual Codex/Pi/GitHub and credentials are intentionally not part of public CI.

## Crash recovery and execution checkpoints

Each workflow stage now creates a durable, uniquely identified attempt entry
**before preparing the worktree or invoking an agent**. The execution journal is
stored under `<state-dir>/attempts/<PR-ID>/<attempt-id>.json`, with a current
attempt mirrored in `state.json`. Writes use atomic replacement and fsync of
both the JSON file and its directory. The journal includes the PR, stage,
attempt ID, start/finish time, baseline Git HEAD, a worktree fingerprint of
tracked/staged/untracked changes, process identity when known, and normalized
coding result evidence. It does not store secrets or model-generated text.

On restart, Codegrinder reconciles every saved `RUNNING` attempt before
agent preflight, GitHub merge reconciliation, or selecting another PR:

- Previous process still alive or PID identity uncertain → **STOP**; never
  launch a concurrent worker. Linux process identity uses boot ID and
  process-start ticks to guard against PID reuse, including surviving process
  groups.
- Successful, correctly identified Pi result recorded in the attempt journal
  or written to an attempt-unique result artifact → validate the model,
  attempt ID, repository HEAD and allowed paths, then continue at `VERIFY`.
- Pi exited without a valid result but left in-scope partial edits → retain
  the edits and invoke mandatory `REPLAN` using review-style recovery
  observations. The planner must produce a new validated correction plan
  before coding can resume. Unknown process ownership or edits outside
  permitted paths → **STOP**.
- No Pi edits after the process launched, but no trusted terminal result →
  **STOP**, because external side effects cannot be ruled out.
- Interrupted read-only planning/review, or unchanged deterministic
  verification → safely retry only after validating process exit and the
  unchanged worktree. Previously committed state transitions are reconciled
  using the frozen plan or other stage-specific evidence.
- Interrupted publish → only adopt a GitHub-confirmed PR at the expected
  branch, base, and HEAD; never blindly create a duplicate PR.
- A legacy unfinished checkpoint with no attempt journal → **STOP** for
  explicit migration rather than guessing whether the step ran.

`grind explain -c state -d` reports the attempt identifier, saved execution status,
recovery disposition, previous process status when known and whether an
unresolved attempt blocks resumption. It remains read-only and does not
repair state itself.

**Safety boundary:** recovery prevents speculative invocation of uncertain
non-idempotent work; it does not claim exactly-once execution of arbitrary
external agent side effects. A process that escapes its tracked process group
or a corrupted local evidence store may require manual investigation.
Tests use synthetic crash windows and mocked agents/GitHub calls, not
live authenticated agent sessions.

## Streaming coding execution and structured results

`CodingStep.execute(CodingTask)` returns an immutable `CodingResult`
instead of `None`. The result records PR and phase identities, adapter/model,
terminal status, exit code, elapsed time, stream-event count, tool-call count,
failed tools, Pi session ID when emitted, and paths to the raw stdout/stderr and
sanitized progress JSONL. `DefaultOrchestrator` validates the result and
durably records it in the PR state **before** advancing to verification.
The Git worktree remains the authoritative code change evidence.

The Pi adapter uses `asyncio.create_subprocess_exec()` to read JSONL stdout
and stderr concurrently, while writing both streams incrementally to
restricted-permission diagnostic files. It emits normalized `CodingProgress`
events (agent/turn lifecycle, tool start/finish, and throttled stream activity)
through the optional `CodingTask.on_progress` callback. Progress deliberately
excludes untrusted model text, tool arguments and tool output. The orchestrator
can display these events immediately without waiting for the coding session
to terminate. Stream frames, aggregate output, and event counts are bounded;
timeout and invalid JSONL fail closed and terminate the subprocess.

The public orchestration method remains synchronous for compatibility.
Asynchronous clients can await `PiAdapter.execute_async(task)` directly,
while `execute(task)` acts as a sync compatibility wrapper. A future
orchestrator-wide asyncio migration can use the awaitable interface without
changing progress or result types.

## Operational logging

Codegrinder uses Python's standard `logging` module, with timestamped
`RotatingFileHandler` outputs. The default location is the persistent XDG
state directory for the selected repo+roadmap:
`${XDG_STATE_HOME:-~/.local/state}/codegrinder/<workflow-id>/logs/`.
Logs are split into `_run/` (preflight, startup, roadmap-level events) and
`<PR-ID>/` (individual PR lifecycle, phase invocation and disposition).
File names include a UTC invocation timestamp and PID, e.g.
`PR-001/grind-20261117T210000.123456Z-1234.log`. Rotated files retain
that timestamp in the basename with `.1`, `.2` suffixes.

Before and after every planning, coding and reviewing adapter invocation,
the orchestrator records an INFO-level `STEP_START`/`STEP_FINISH` with PR,
step name, current state, disposition, and duration. A rejected review
records a successful invocation with a NEGATIVE functional outcome and
transitions to REPLAN; true execution failures are logged separately. Preflight calls are logged in
`_run/`. Sanitized coding progress is logged without prompts, tool
arguments, model responses or raw credentials. Original stdout/stderr traces
remain separately in restricted adapter artifacts and **are not**
automatically included in operational logs.

Defaults are INFO, 10 MiB per file, 5 rotated backups, and both stdout and
file logging enabled. The `stdout` and `files` settings are independent.
Set either to `false` to disable that destination; both cannot be disabled
simultaneously. Stdout output is intended for terminals and pipeline capture.
Diagnostic agent stdout/stderr files are separate and never automatically copied
into operational logs.
To change them, add the following to `grind.toml` (relative directory paths
resolve against the current working directory, just like roadmap paths):

```toml
[logging]
directory = "/tmp/codegrinder/my-project"
level = "INFO"
max_bytes = 10485760
backup_count = 5
stdout = true
files = true
```

A configured directory becomes the workflow's log root; when `files = true`,
Codegrinder creates `_run` and PR subfolders under it. When `files = false`,
no operational log directories or rotating files are created. Avoid sharing one custom root among
different roadmap runs without intentionally handling their combined logs.
Logs are written with file permissions 0600 and per-PR directories 0700.
Rotating log backups do not delete historical logs from prior invocations:
the invocation timestamp distinguishes them. Use your operating system's
retention policy for older runs.

## Agent preflight (before roadmap execution)

`grind run` invokes `preflight(PreflightTask)` on **every configured phase
adapter** (plan, code, review) before PR selection, GitHub merge reconciliation
or any coding/review execution. `PreflightCheck` is a protocol shared by
`PlanningStep`, `CodingStep` and `ReviewStep`; `PreflightResult` reports
a status code without exposing authentication output. Missing preflight support,
malformed results and any failed check stop the entire run.

The Codex adapter checks `codex login status` and sends a minimal, **read-only,
ephemeral model request** using the exact model and reasoning effort configured
for that phase. The Pi adapter checks `pi auth check` with the exact configured
provider and model, then sends a minimal **no-tools, no-session JSONL** request
using the configured model and reasoning effort (passed to Pi as `--thinking`). Both adapters verify actual model
responses; because Pi's CLI can resolve fuzzy model names, its preflight also
compares the response's actual provider/model fields against the configured IDs
and rejects substitutions. Listing models or inspecting local credentials alone
does not prove that a model can answer. No fallback model, provider-specific
Codegrinder logic, credential collection or raw CLI authentication-output
logging is allowed.

Preflights use the current harness's configured credentials and consume a
small number of model tokens. A successful preflight is not a guarantee against
later rate limits, revoked credentials or outages: runtime errors still stop
the workflow. For an untrusted project, remember that harness-specific local
extensions/configuration and login-status commands are outside Codegrinder's
sandbox guarantees; use an isolated runner.

## Few-shot examples for structured agent steps

Every new PLAN, REPLAN, REVIEW and BLOCKER prompt includes packaged
input/response examples that demonstrate the required decision boundaries,
not just JSON syntax. They cover READY/BLOCKED, PASS/CHANGES_REQUIRED/STOP
and MITIGATION_PROPOSED/OPERATOR_REQUIRED. The examples for a review
rejection retain both the structured findings and a corrective plan.
These are fictional illustrations, not evidence about your PR or
permission to copy example APIs, commands, or conclusions. They are
included regardless of project-specific supplemental prompt overrides,
and their exact source digest is included in the prompt input manifest.
The examples are shipped with Codegrinder and validated against its
response schemas and semantic validators in CI.

## Review rejection and mandatory replanning

An actionable review rejection **never transitions directly to coding**.
For `CHANGES_REQUIRED`, the reviewer returns a brief summary, a nonempty
structured `findings` array, and a detailed `plan_markdown`; Codegrinder
validates the response and pins the plan as `review-plan-N.md`.
Each finding has an ID, severity, file, line (or null), description, and
required fix. PASS requires an empty findings array. CHANGES_REQUIRED
is mandatory when an in-scope repair exists, regardless of severity.
STOP is reserved for an indispensable operator decision or unresolved
prerequisite that prevents safe corrective planning. A STOP must identify
that blocker; it is not a synonym for critical findings.
The orchestrator saves the full reviewer findings in `feedback-N.json`
as `review_findings`, separate from the existing `findings` array for CI
observations, along with the summary and pinned plan reference. It allocates
one bounded corrective cycle, then enters `REPLAN`. The same injected
`PlanningStep` receives the previous frozen plan, the complete feedback
history (including the structured findings and proposed fixes in
`plan_markdown`), the current code, the PR requirements and the
authoring guide. The state-specific supplemental template
`plan/replan/general.prompt.txt` accompanies these inputs; the controller
refuses to invoke replanning with missing or invalid required feedback.
It must produce a
new, fully specified `plan-fixup-N.md` with a decision matrix and stop
conditions. Only a valid `READY` plan permits `CODE_FIXUP`, which calls the
injected `CodingStep`. Every correction then goes through validation,
publication and independent review again. The next PR stays blocked until
the current PR has a GitHub-confirmed merge.

The operational logs report the validated review's result at INFO level:
`Found N issues to fix:` followed by one bullet per finding, or
`The review found no issues.` for PASS. STOP is identified as blocked.
Hosted CI summaries appear separately when failures are observed or all
required checks pass. A CI bullet describes a failed job or required
check; missing diagnostics, environment failures, and nonqualifying
observations are distinguished from actionable errors. Pending or cancelled
obsolete CI is not reported as passing. Descriptions are normalized to
one line and capped at 80 characters (77 plus `...` when truncated).
The full descriptions remain in private state artifacts. Summary logs
respect the normal log level and configured destinations. Reviewers are
instructed not to put secrets or raw output in log-facing descriptions;
obvious credential forms are masked, but this is not a secret scanner.
Historical pinned reviews without structured findings remain readable and
are identified as legacy rather than assigned an invented issue count.

Deterministic verification failures also route through `REPLAN`, so their
diagnostics are incorporated into an explicit corrective plan rather than
being given to the coding agent as design instructions. An eligible reviewer
`STOP` invokes the shared read-only BLOCKER handler before deferring to the
operator. Invalid review output and adapter failures are execution errors,
not handler requests. An exhausted per-step `max_attempts` budget blocks
new attempts until sufficient capacity is restored. A legacy persisted `FIXUP`
stage from previous versions requires explicit state reconciliation; it
cannot silently bypass the new planning requirement. Every corrective
attempt preserves its own versioned feedback and plan artifacts.

## Pre-commit security policy and CycloneDX SBOM

Run `uv run --no-sync pre-commit run --all-files` to execute Ruff, mypy, Bandit,
Semgrep (vendored rules), Gitleaks (official pinned hook), and CycloneDX SBOM
generation/schema validation. The first Gitleaks hook installation needs
Go 1.24.11 or newer. CI also scans the entire Git history for secrets, enforces
85% unit-test coverage, and uploads the validated runtime SBOM as an artifact.

The SBOM is generated from `uv.lock` using a locked, production-only export:

```bash
uv lock # commit uv.lock alongside dependency changes
uv run --no-sync python scripts/sbom.py generate --output .artifacts/sbom/codegrinder.cdx.json
uv run --no-sync python scripts/sbom.py validate --input .artifacts/sbom/codegrinder.cdx.json
```

See [docs/SECURITY_AND_SBOM.md](docs/SECURITY_AND_SBOM.md) for the full policy.

## Authentication health and expiration diagnostics

The CLI monitors the GitHub host of `origin` and the configured, currently
applicable agent identities. It checks authentication before execution,
at agent boundaries, periodically during long-running agent invocations
and deterministic verification, while waiting for merge, and before
publication/automatic merging. Periodic checks do not perform model
inference. Existing model preflight remains authoritative for model
availability.

Run `grind auth check` for a live, non-refreshing diagnostic, including
configured attempt overrides. `grind explain -c state -d` remains offline and reports
saved authentication checks and suspension information. An unavailable
expiry is displayed as UNKNOWN, never as an unlimited session lifetime.
See [authentication monitoring](docs/CONFIGURATION.md#authentication-monitoring).

## Supplemental prompt lookup

Optional supplemental templates use three roots, searched per agent
step/state: `.codegrinder/prompts/` under the invocation's current working
directory (overridable), `<state-dir>/prompts/`, then the package's
`prompts/` directory. Configure the primary root and search strategy:

```toml
[prompts]
directory = ".codegrinder/prompts"
lookup = "first"  # or "cumulative"
```

The default `first` mode stops at the first applicable matching directory;
`cumulative` includes applicable files from all roots, in search order,
but **only the first applicable file with each exact filename is used**.
State-specific directories override step-wide files within each root.
The copies created by `grind init` therefore override same-named files in
workflow state and package roots even in cumulative mode. Different filenames
can still accumulate.

Templates may start with a metadata header:

```text
<#
# Project planning constraints
# prompt-order: -10
#>

Apply the project constraints when planning {{PR_ID}}.
```

Headers are removed from the prompt. After lookup and filename overrides,
selected templates are sorted by ascending integer `prompt-order`
(default `0`); ties retain lookup order. Ordering applies across roots
without changing which copies win. Use `grind explain -c prompts -d` to inspect the roots,
file structure, selected and shadowed files, and predicted aggregation
order without rendering or displaying template bodies.
See [Configuration: optional template headers](docs/CONFIGURATION.md#optional-template-headers-and-aggregation-order).

## File-backed agent inputs and handoff provenance

Every journaled PLAN, CODE, REVIEW, REPLAN, CODE_FIXUP and BLOCKER invocation
persists its exact assembled UTF-8 prompt and a versioned provenance
manifest under `<state-dir>/inputs/<PR-ID>/<attempt-id>.prompt.md` and
`<attempt-id>.manifest.json`. Both Pi and Codex receive the verified
payload on stdin, never as a large command-line argument. Prompts are
not copied into operational logs; the log records byte counts and
`grind explain -c state -d` reports saved artifact paths and digests.

Plans and versioned feedback are immutable SHA-256-bound handoffs,
verified before consumption. Interrupted attempts with prompt evidence
must pass the existing recovery checks plus prompt/manifest verification.
Older active workflows with unpinned plan/feedback must be reconciled
rather than silently trusting their current file contents. See
[Architecture: file-backed step inputs](docs/ARCHITECTURE.md#file-backed-step-inputs-and-handoff-integrity).

### Automatic blocker handling

When PLAN or REPLAN returns a valid BLOCKED result, or REVIEW returns
STOP, Codegrinder first attempts a bounded read-only investigation when
the source evidence and remaining budgets allow it. The shared BLOCKER
handler proposes a compatible mitigation or deliberately defers to the
operator. Planning mitigation returns to the original planning stage.
Review mitigation returns to fresh independent REVIEW of the same
published HEAD, preserving the original STOP and all findings. A fresh
CHANGES_REQUIRED follows the ordinary CI-diagnostic and REPLAN path.
The handler cannot change files, authorize coding or merge, or waive a
test. At most one automatic review investigation is allowed per published
HEAD. Its independent attempt budget and immutable decision artifacts
remain available in the local state directory.

If `[steps.blocker]` is omitted, the shared planning/review handler inherits
the effective planning configuration, including the model, reasoning effort,
attempt limit and routing overrides. No separate review-stop configuration
is needed. Configure it separately to use a stronger model or a smaller
budget; its per-PR counter is independent of planning and review.

See [automatic blocker handling](docs/CONFIGURATION.md#automatic-blocker-handling)
and [the workarounds guide](docs/TROUBLESHOOTING.md#workarounds-continue-after-a-planning-blocker).

### Wait for a transient coding provider outage

Codegrinder automatically waits on recognized transient model preflight
failures (including probe timeouts) across all Codex/Pi agent stages, and on
recognized failures during Pi coding, using lightweight probes and exponential
backoff bounded by a one-hour elapsed window by default. The preflight
deadline is independently configurable, and failed probes do not consume
agent attempts. The existing PR, failed attempt and partial
edits remain recoverable with ordinary `grind run` after interruption or
exhaustion. No new provider fallback is selected; Codex coding-execution
failures retain their existing recovery contract. See [configuration](docs/CONFIGURATION.md#coding-provider-outage-backoff)
and [recovery](docs/TROUBLESHOOTING.md#recover-from-a-coding-provider-outage).

### Continue after a coding failure

CODE and CODE_FIXUP use a four-hour deadline by default (14,400 seconds).
Set `timeout_seconds` in the existing `[steps.code]` table to override it
without changing the pinned roadmap. Local Pi/Codex coding timeouts
are eligible for the same evidence-checked continuation below; see
[timeout recovery](docs/TROUBLESHOOTING.md#resume-after-a-coding-deadline-expires).

When `grind explain` shows `CODING_RECOVERY_PENDING`, keep the worktree
and run `grind run` from the same checkout once the coding service is
available. Codegrinder checks the saved attempt and existing PR, then
retries coding against the approved plan if the worktree is unchanged.
It preserves partial edits and sends them through corrective planning.
The new coding attempt must produce its own report and pass verification.

Select a maintained project guide using `[plan.guide].path` in TOML or
`--guide`; its current contents apply to future attempts. You can omit a
previous `--guide` when Codegrinder can verify the original saved explicit
selection. See [coding recovery](docs/TROUBLESHOOTING.md#recover-a-failed-coding-attempt)
and [guide selection on restart](docs/CONFIGURATION.md#reusing-a-guide-on-restart).

### Continue after a planning blocker

When a completed planner asks for a missing design decision, use
`grind resume --pr PR_ID --prompt "Your supplemental instructions"` or
`grind resume --pr PR_ID --prompt-file correction.md`. This retains the
existing PR, branch and attempt history. If planning is blocked by
insufficient allowed paths, merge a separate roadmap amendment, pull it
into the original checkout, and run `grind resume` without supplemental
instructions. The unique eligible stopped PR is selected automatically;
use `--pr PR_ID` if multiple candidates exist. Only a compatible amendment is admitted;
existing execution evidence and budgets remain intact. An oversized, unpublished
initial PLAN may instead be decomposed with an explicitly approved
`grind resume --pr PR_ID --decomposition-file decomposition.json` after the
amended roadmap is merged and pulled. See [roadmap decomposition](docs/ROADMAP.md#decompose-a-blocked-initial-plan).
See the [workarounds guide](docs/TROUBLESHOOTING.md#workarounds-continue-after-a-planning-blocker)
for options and recovery limits.


### Hosted CI and resuming a stopped review

Each publication triggers GitHub Actions, and Codegrinder starts independent `REVIEW` immediately on the same published HEAD. The reviewer does not wait for hosted CI or treat pending CI as a finding. Codegrinder pins the review verdict before `WAIT_CI`. If review passes, `WAIT_CI` waits for all required checks; actionable CI failures go to `REPLAN` with failed-job diagnostics. If review requires changes, `WAIT_CI` gathers available CI errors (including failed children of pending aggregate jobs), then requests best-effort cancellation of obsolete runs that can be proven to belong exclusively to that PR and HEAD. Both review findings and observed CI failures enter a single corrective plan, even if cancellation is unavailable or fails. Incomplete diagnostic collection and unavailable logs are explicitly identified, not treated as a pass; no cancellation is requested where doing so could discard uncollected failure diagnostics. An eligible review STOP invokes bounded BLOCKER handling; unresolved or repeated STOP and infrastructure-only/unclassified required CI failures remain controlled stops. `WAIT_MERGE` is reached only when both gates pass and still rechecks required CI and reviewed HEAD before an automatic merge request. Do not manually merge or enable external auto-merge before both gates pass.

For an existing `REVIEW_STOP` or eligible `WAIT_CI` stop, run `grind resume --pr PR_ID --ci` from the same repository with the same roadmap and the current valid configuration (and optionally `--merge-mode manual|auto`). The command verifies the saved attempt, prompt/audit evidence as applicable, unchanged clean worktree, origin branch and open GitHub PR identity. It does not turn STOP into PASS, reset attempt counts, modify the branch, or skip CI or review. The original attempt is preserved; a fresh independent review (if none was qualified) or correction cycle uses the remaining configured budgets. A pinned PASS is reused across CI-only stops and ordinary polling restarts; a legacy pre-review WAIT_CI checkpoint completes its original safe path. Use ordinary `grind run` to continue an already admitted pending CI wait after interruption. See [Troubleshooting](docs/TROUBLESHOOTING.md#resume-a-stopped-review-or-hosted-ci-gate).


### Continue after attempt-budget exhaustion

When `MAX_ATTEMPTS_REACHED` occurs, read the CLI's recovery recommendation (or run `grind explain`). For an eligible checkpoint it identifies the exhausted `max_attempts` settings and their minimum new values, then gives a complete `grind run --pr …` command with the supplied input and merge-policy options. Increase the indicated limits in `grind.toml` (or your `--conf` file), then execute that command. The same published PR, plans, feedback and consumed attempts are retained. A correction cycle requires a remaining slot in plan, code and review. Limits remain bounded to 1–100; decreases do not reset consumed attempts, and valid model/routing edits affect future attempts only. Ambiguous recovery evidence is still refused. See [Troubleshooting](docs/TROUBLESHOOTING.md#continue-after-attempt-budget-exhaustion).

<a id="correct-an-unclassified-verification-failure"></a>
### Correct a diagnosed verification failure

If a completed mandatory VERIFY command stopped with
`VERIFY_CHECK_UNCLASSIFIED` or `VERIFY_ENVIRONMENT_FAILURE`, inspect its
retained diagnostics. Fix a genuine host environment problem and use ordinary
`grind run`. If the evidence identifies an implementation or
qualification-harness defect (including a misclassified environmental
failure), instead prepare
`correction.md` explaining the defect and run:

```bash
grind resume --prompt-file correction.md
```

Keep the original configuration options and specify `--pr PR_ID` only if
needed to resolve selection. Codegrinder validates the failed attempt and
unchanged candidate, then allocates one corrective plan. Only recorded
ordinary nonzero exits (1–123) are eligible; runner errors, timeouts,
signals and missing evidence are excluded. The original failure and
classification are preserved, and fresh independent VERIFY is mandatory. See
[operator-directed VERIFY recovery](docs/TROUBLESHOOTING.md#correct-an-unclassified-verification-failure).

### Correct a terminal coding turn

A terminal Codex turn failure requires explicit operator correction, not an
automatic retry or provider fallback. Inspect the failure, resolve its cause,
and supply revised planning instructions with
`grind resume --pr PR_ID --prompt-file correction.md`. Codegrinder retains the
same PR, worktree and failed attempt, requires a revised plan and applies current
validated operational TOML only to future attempts. See the
[terminal coding recovery guide](docs/TROUBLESHOOTING.md#recover-a-terminal-coding-turn-with-corrected-planning-instructions).

### Diagnose a failed coding invocation

`grind diagnose --pr PR_ID [--attempt ATTEMPT_ID]` inspects retained local
failure evidence even after later planning/blocker attempts. It returns
JSON without changing state or authorizing recovery. Only a recognized
security notice triggers one bounded advisory assessment from the historical
supported adapter, using its recorded provider (where applicable), model
and reasoning effort. Codex and Pi implement the optional diagnostic
capability; unsupported adapters report unavailability without fallback.
Use `--local-only` to avoid the remote call. Optional `--adapter`,
`--provider`, `--model` and `--reasoning-effort` (alias
`--reasoning_effort`) override only the advisory identity. For example,
`grind diagnose --pr PR_ID --provider codex --reasoning-effort xhigh`
retains the historical Codex model. A changed adapter/provider requires
an explicit model. The historical coding identity is never rewritten. The advisory response contains a summary and a validated findings
array with unique IDs, severity, category, certainty, evidence references
and recommended resolution. A provider notice or model assessment is not
proof of the precise trigger or affected scope.
See [diagnostic recovery](docs/TROUBLESHOOTING.md#diagnose-a-failed-coding-invocation).


### Reconcile a conflicting published PR

If the configured base advances and GitHub reports a conflict, preserve the
existing worktree and PR. After stopping the runner, use
`grind resume --pr PR_ID --reconcile-base` with optional `--prompt` or
`--prompt-file`. The command prepares a three-way merge, allocates a corrective
plan, runs coding and all independent gates, publishes a two-parent commit
without rewriting branch history, and continues the roadmap according to
the existing merge policy. See [reconciliation recovery](docs/TROUBLESHOOTING.md#reconcile-a-published-pr-with-an-advanced-base-branch).