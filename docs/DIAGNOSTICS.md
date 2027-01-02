# Codegrinder diagnostics

Use `grind explain` to inspect the effective configuration and the saved
workflow checkpoint without starting or resuming execution. It is an
offline diagnostic command: it never invokes an agent, queries GitHub,
acquires the workflow runner lock, or creates/updates a checkpoint,
prompt, guide, log or worktree.

## Command line

```bash
grind explain
grind explain -d
grind explain -c prompts
grind explain --category prompts --details
grind explain -c state -d
grind explain -c fixtures
grind explain -c fixtures -d
grind explain -c coding-host-checks -d
grind explain -c config -c roadmap
grind explain -a
grind explain --all --details
grind explain -h
grind explain --help
```

| Option | Meaning |
| --- | --- |
| `-c CATEGORY`, `--category CATEGORY` | Display only the named category. Repeat to request multiple categories. |
| `-d`, `--details` | Expand the overview or every selected category. |
| `-a`, `--all` | Display the overview and every category, in the order config, roadmap, prompts, state, fixtures, coding-host-checks. |
| `-h`, `--help` | Show usage and admissible categories, with descriptions. |

Without category options the command prints only the workflow overview.
With `-d` alone it expands the overview without printing the complete
category inventories. Repeated categories appear once, in the order first
requested. `--all` and `--category` are mutually exclusive. Unknown category
names and invalid argument combinations are CLI errors. Use the standard
`-h` or `--help` options, not a positional `help` argument.

The existing `--conf`, `-r/--roadmap` and `-g/--guide` options retain
their meaning and path precedence. Run from the same working directory
and with the same input options as the intended workflow. For example:

```bash
grind --conf /path/to/grind.toml explain -c prompts -d -r docs/ROADMAP_v01.md
```

## Workflow overview

Start with `grind explain`. The **Recovery** section immediately below the overview heading identifies the affected PR and saved stage, the next action, and the exact recommended command if one is available. A deliberate stop may require operator input; an active/unknown worker, an exhausted budget, invalid inputs or a refused safety check may instead require manual reconciliation. Plain `explain` is enough to discover the next command. The CLI prints the same guidance at stops and mismatched command invocations, so operators do not need to memorize recovery rules. The focused `state` and `roadmap` views also show it; the state-only view does not load the roadmap/guide and labels its recommendation as a saved-state indication. All indications are advisory, not live admission or GitHub verification.

The overview also identifies the target checkout, effective
configuration, configured agent models and reasoning levels, selected
authoring guide, supplemental prompt lookup mode and resolution errors,
state directory and checkpoint, roadmap revision, completed-PR count,
last PR/step/stage and disposition, offline next-PR candidate and input
consistency. It calls out missing executables, invalid inputs, recovery
blockers and saved authentication suspensions. Completion counts are based
on saved merge evidence and do not represent fresh GitHub verification.

`grind explain -d` adds configuration/attempt-routing settings, guide
fingerprint, latest saved step result, recovery and provenance metadata,
and saved selection override information, when available. It does not
print the full prompt tree, roadmap inventory or state directory inventory.

For `CODING_RECOVERY_PENDING`, [ordinary run](TROUBLESHOOTING.md#recover-a-failed-coding-attempt)
checks the prior coding process, inputs, worktree and publication. Offline
inspection cannot establish whether it will retry coding or replan edits.

## Diagnostic categories

| Category | Normal output | Additional output with `--details` |
| --- | --- | --- |
| `config` | Configuration path, input paths, prompt settings, agents, providers, models, reasoning levels, attempt limits, logging and CLI presence | Attempt routing thresholds, executable paths, configuration digest, log rotation and authentication configuration |
| `roadmap` | Roadmap path/revision, default and effective merge policy/source, timeout, PR counts and status counts, last and next PR, input consistency and blockers | Ordered PR inventory, titles, dependencies, declared status, saved stage, effective offline status, saved merge evidence, required checks and roadmap fingerprints |
| `prompts` | Ordered roots, effective layout, lookup mode, selected authoring guide paths and ordered selected templates for each step/state, with order values and errors | Complete supported-directory inventory, selected and shadowed candidates, override winners, source sizes and SHA-256 fingerprints |
| `state` | Resolved state directory and state file, existence/status, last checkpoint, saved suspension, expected and actual top-level layout | Saved input fingerprints, per-PR checkpoint and attempt counters, last step results, recovery decisions and process observations, saved prompt/manifest references, latest selection override, saved authentication checks, bounded managed directory contents and attempt-journal summaries |
| `fixtures` | Validated fixture declaration count, current roadmap requirement availability, saved workflow fixture journal status, recorded operation/instance counts and anomaly/truncation state | Validated declaration details (`id`, provider, timeout, readiness type, isolation mode, export/environment names or counts), distinct current and saved PR fixture facts, and recorded workflow operation/instance evidence with saved phases, ownership, cleanup disposition, error code and validated provenance fingerprints |
| `coding-host-checks` | KVM device and API access, QEMU, disk conversion, seed generation and GnuPG availability | Configured additional guest sources, executable paths and alternatives checked for missing tools |

## Check the development host

The overview warns when outstanding eligible work needs setup.
`grind explain -c coding-host-checks -d` (also `-c coding-host-check`)
lists the selected PRs and their original CHECK indices, checkout authorization,
KVM API access, tools and local resources. With a loaded roadmap and no
outstanding `### Coding Host Checks` selections, it reports that no setup
is required. The explicit category still shows the optional hardware and
authorization inventory so you can verify setup in advance. Plain
`grind explain` skips these checks when there is no eligible work.
Use `grind setup --coding-host-checks` to authorize or
repair the host. A warning is advisory. Diagnostics never run sudo, QEMU,
a package manager or a network probe. They do not build a VM. Workflow
startup checks the exact guest recipe and validates available images.
Details include the QEMU profile path and required limits.
A missing or stale profile needs a setup refresh. A low inherited limit
requires a compatible session or service.
See [development checks](CODING_HOST_CHECKS.md#check-or-prepare-the-host).

The categories have different purposes. Roadmap diagnostics concern planned
work and selection; state diagnostics concern saved execution. Authentication
configuration belongs to config, saved authentication evidence to state.
For live, non-refreshing authentication checks, use `grind auth check`.

## Inspect prompt resolution

```bash
grind explain -c prompts
grind explain -c prompts -d
```

The normal report answers which guide and supplemental templates would be
used. The detailed report also explains why those files were selected,
including state-specific directory replacement, missing matches,
`first` versus `cumulative` lookup, and same-basename overrides. Selected
files are sorted by ascending integer `prompt-order`; equal values retain
lookup order. Fingerprints describe the original files, including headers.
Invalid selected headers block the prediction rather than causing a
fallback. Shadowed templates are not read. The diagnostic does not render
bodies or validate substitutions.

Core structured-response examples are separate from supplemental lookup and are
not listed as candidate templates. To inspect the exact examples used in a
completed structured attempt, locate its saved prompt and manifest using
`grind explain -c state -d`. The prompt contains the rendered examples, and the
manifest's `structured_examples` source records the installed resource path,
SHA-256 and byte size.

The report describes current sources, not necessarily the sources that an
earlier attempt used. For historical prompt and manifest references use
`grind explain -c state -d`. See
[Supplemental prompt templates](CONFIGURATION.md#supplemental-prompt-templates)
and [authoring guide lookup](CONFIGURATION.md#authoring-guide-lookup).

## Inspect saved workflow state

```bash
grind explain -c state
grind explain -c state -d
```

The state directory is derived from the resolved repository and roadmap
paths, under `${XDG_STATE_HOME:-~/.local/state}/codegrinder/<workflow-id>/`.
The top-level layout reports expected paths as present, missing or invalid,
and also identifies observed unexpected paths. Expected directories may not
exist until the associated workflow activity occurs.

```text
<state-dir>/
├── state.json
├── runner.lock
├── attempts/
│   └── <PR-ID>/
│       └── <attempt-id>.json
├── artifacts/
├── inputs/
├── logs/
├── prompts/
├── guide-inputs/
├── overrides/
└── worktrees/
```

Detailed inspection lists actual managed paths, file sizes and allowlisted
attempt-journal metadata (stage, status and recovery disposition). It does
not dump raw JSON or read generated prompt bodies, plans, agent reports,
transcripts or raw logs. Worktrees are listed as directories, but their
source trees are not traversed. Unexpected directories and symbolic links
are not followed. Saved PR keys that fail the shared identifier validator are
skipped from detailed checkpoint rows, counted separately and trigger
reconciliation; an invalid `attempts/<PR-ID>` directory label is redacted and
not descended. An explicit logging directory outside the state root is
reported by config; it is not recursively inventoried by state.

Inspection is bounded: state and roadmap input reads are limited to
16 MiB each, individual attempt journals to 1 MiB, each inventoried
directory to 500 entries, the state inventory to 1,000 observed entries
and a depth of three beneath the workflow root. Detailed PR and
authentication lists are limited to 1,000 rows. Over-limit directories
are explicitly marked truncated rather than showing an arbitrary partial
directory listing. No diagnostic changes the files to work around a limit.

A malformed or unreadable saved checkpoint does not prevent the directory
inventory. State inspection does not require the roadmap to parse or the
guide/templates to resolve. When no current explicit guide is selected,
prompt inspection can read the bounded local checkpoint to verify the
previous guide selection. The line `Authoring guide selection: verified saved explicit guide`
identifies a reused file. Prompt inspection never reads execution journals.
The default overview skips recursive state inventory.

FIXTURE-05 adds saved selection metadata to `grind explain -c state -d`: it
reports only non-secret saved CLI additions and effective fixture IDs, or marks
a malformed saved selection invalid without echoing arbitrary values. FIXTURE-06
adds read-only workflow fixture inspection to `grind explain -c fixtures`; it
never opens `fixtures/private`, provider snapshots, receipts, logs or prompts.
Runnable recovery advice (`run`, `resume` and eligible `resume --ci`) retains
the current invocation's canonical `--fixtures` option alongside `--conf`,
`--roadmap`, `--guide` and merge-mode overrides when supplied. The read-only
Inspect hint omits `--fixtures` (and Diagnose keeps only its own supported
`--conf` and `--roadmap` overrides) so every advertised command is accepted by
its target parser. Hints are explicitly labelled advisory; a hint never selects
another PR or grants eligibility. Fixture-enabled run/resume now dispatch
through the fixed production fixture runtime after strict validation; invalid
inputs and internal callers without a runtime still fail closed with their
existing sanitized codes. Diagnostic output never renders a transient fixture
connection environment, credential value, source path, handle internals,
namespace value, host port or process identity.

## Inspect fixture declarations and recorded workflow evidence

```bash
grind explain -c fixtures
grind explain -c fixtures -d
```

This category is a bounded, offline view of **current declarations**,
**current roadmap requirements**, **saved PR-cycle selections**, **recorded
attempt/operation evidence**, and **advisory recovery guidance** as distinct
facts. It never invokes an agent, constructs or queries a fixture provider or
probe, contacts GitHub, acquires the runner lock, exports ambient inputs, or
writes/rewrites journal records. Public fixture runtime commands are separate
and never make this read-only view an execution or cleanup authority.

The normal summary reports the validated declaration count, current roadmap
requirement availability, saved workflow fixture journal status, recorded
operation/instance counts, anomaly count and truncation state. Saved state
validity is distinct from fixture selection absence and from saved operation
association: an unreadable, malformed or structurally invalid `state.json` is
summarized as `INVALID (saved workflow state)` and triggers fixture
reconciliation. Missing state, uninitialized state or valid saved state with
no fixture selection remains `N/A (no saved fixture selections)` only when no
independently validated recorded operation for those PRs has absent, null or
present malformed saved attempt evidence. When a validated
operation's PR has absent state, no saved PR entry, or an absent/null
`execution`, the summary is
`UNCERTAIN (recorded operation lacks saved attempt evidence)`. When a validated
operation's PR has a present malformed `execution`, the summary is
`UNCERTAIN (recorded operation has invalid saved attempt evidence)`; that
malformed-evidence label takes precedence over the absent/null uncertainty
label when both aggregate conditions apply. Both views warn without
relabelling the valid journal `INVALID` or incrementing its anomaly count. A
genuinely valid saved selection can still be summarized as `PRESENT (N PR
row(s))` alongside that uncertain detailed association and warning. With
invalid saved state and no available PR rows, detailed output reports
`INVALID (saved workflow state; PR rows unavailable)`; with a valid roadmap row
it retains the row's invalid saved-selection, attempt and operation labels.
Whole-state invalidity never changes independently validated journal status,
anomaly counts or recorded operation/instance facts: those remain separately
validated historical facts. Detailed fixture PR rows represent a bounded union
of current-roadmap identifiers, saved-state identifiers and, unless saved
state is invalid, validated recorded-operation PR identifiers not already
present, in that priority order. The union, missing-association and
malformed-attempt decisions are computed before applying the row limit, so an
operation-only PR is visible within the bound and an affected omitted row
still triggers the reconciliation warning. More than 1,000 identifiers
produces the fixed incomplete-display summary
`TRUNCATED (first 1000 PR rows; omitted PR evidence not summarized)` and a
fixture reconciliation warning even when the omitted rows cannot be classified
as malformed, valid or present. Visible invalid selections, invalid whole saved
state and invalid saved PR identifiers retain precedence over that summary and
over the uncertainty labels; at 1,000 or fewer identifiers the genuine absent,
present, uncertain or invalid summary still applies. The truncated-display
warning makes no verdict about unseen rows, leaves independently validated
workflow journal facts and the separate journal truncation field unchanged,
and grants no recovery or public runtime authority. Detailed output adds only
allowlisted fields:

- Declarations: validated fixture ID, provider, startup timeout, readiness
  type, isolation mode, and export/environment **names or counts**. Raw TOML
  tables, literal configuration values and credential values are never shown.
- Per-PR facts: the current roadmap `### Fixtures` requirement, the saved
  PR-cycle selection (`cli_additions` and `effective`, or `INVALID` without
  echoing arbitrary content), the attempt's recorded fixture IDs, and whether a
  matching recorded operation exists. `MATCH` requires the same saved attempt
  identity, logical PR, stage, valid status, ordered fixture set and, for v2,
  the immutable claim and ordered instance evidence; a saved selection, when
  present, must also be well formed and agree with the admitted effective list.
  A saved selection is well formed only with the exact version-1 shape, valid
  unique identifiers and every saved `cli_additions` identifier present in the
  saved `effective` list. That offline inclusion check is necessary but cannot
  reconstruct historical roadmap admission and does not compare saved values
  with the current roadmap; runtime admission retains the stronger pinned
  roadmap-plus-additions union check. Missing, incomplete or conflicting
  association evidence is labelled `UNCERTAIN`, while recorded operation
  phase/error fields remain separately labelled historical facts. Absent or
  null execution evidence leaves the attempt label `N/A (no saved attempt)`,
  never an empty successful operation; when a separately validated recorded
  operation exists for that PR, the association is
  `UNCERTAIN (recorded operation lacks saved attempt evidence)` and the view
  warns. A present non-null execution is structurally usable only when it has
  the logged PR identity, a valid status, an admitted string attempt stage and
  a canonical PR-plus-eight-or-more-digit attempt identifier; a usable later
  fixture-free `CODE` or `REVIEW` attempt remains an unmatched historical
  operation rather than malformed merely because its identifier differs. A
  present non-null malformed execution is labelled `INVALID` for the attempt
  and `UNCERTAIN (invalid saved attempt evidence)` for the association, without
  displaying fixture IDs or deriving a matching operation phase from that
  untrusted attempt; a differing non-null current execution is never promoted
  to `MATCH` merely from PR identity or phase. A current roadmap parse failure
  labels the requirement unavailable without suppressing independently readable
  saved fixture evidence. A saved PR key or lifecycle PR identifier that fails the
  shared PR identifier validator is redacted, counted separately from malformed
  fixture-record anomalies, and requires manual reconciliation.
- Operations and instances: validated PR/stage/operation/instance IDs, schema,
  saved phase, ownership, finite cleanup disposition, workload-launched flag
  and safe lifecycle error code. An invalid lifecycle PR identifier is rendered
  as a redacted label, marks the operation and journal uncertain, and is never
  echoed. A valid v2 operation shows its trusted source
  commit and validated source-content, Git blob, spec, topology and binding
  fingerprints; source paths are shown only as a fixed `[redacted]` label.
  Borrowed external v2 evidence shows its validated isolation mode and a
  redacted namespace marker, not the namespace value. A valid v1 record shows
  its validated provenance digest and `Topology: N/A (v1)`; it never invents a
  current source or v2 topology. Handle internals, host ports, process identity,
  exact source contents and credentials are never rendered.

The view labels saved phases explicitly as recorded historical evidence, not
live observation. `grind explain -c fixtures` performs no provider inspection;
a saved `READY` or `CLEANED` phase never proves current availability, cleanup
or admission. Only the explicit internal standalone status seam performs a
bounded provider `inspect` on validated operator-owned standalone instances,
and that seam is not exposed through the public CLI in this PR.

Inspection is bounded and no-follow: each of `fixtures/operations` and
`fixtures/instances` is limited to 500 directory entries, total displayed
records to 1,000, each journal read to the existing 1 MiB record bound, and
detailed PR rows to 1,000. Symlinks, non-private files or directories,
non-canonical filenames, duplicate claims, orphan or malformed records,
over-limit directories, mixed v1/v2 pairs and conflicting pins are reported as
sanitized `FIXTURE_RECORD_INVALID`, `INVALID`, `UNCERTAIN` or `TRUNCATED`
evidence. A failed initial directory scan or a partial journal subdirectory set
is reported as `INVALID` with no claimed complete operation count; a failed
final scan, directory identity mismatch, or replaced or vanished opened
directory marks the observation `UNCERTAIN`; a post-read stat failure is
sanitized and taints the observation rather than raising or returning a clean
phase. Both readable empty
subdirectories report `PRESENT (empty)`; a wholly uninitialized fixture journal
remains `N/A`. Any such anomaly taints the observed journal view and adds a
prominent **manual reconciliation required** warning. Missing saved attempt
association for a validated operation likewise adds that advisory warning
without changing the validated journal status, its anomaly count or historical
recorded operation fields. This warning, and the
advisory workflow Recovery section shown alongside it, never authorizes
`run`, `resume`, cleanup, retry or stop; preserve the private evidence and
reconcile through the documented workflow/provider contract. Standalone
records live in a separate repo-wide journal and cannot prove workflow
ownership; public `fixtures status`/`stop` inspect that separate journal only
and never qualify workflow ownership.

The observation is not atomic: if an operation or referenced instance changes
between reads, that operation is reported `UNCERTAIN` rather than a coherent
live snapshot. Offline evidence also cannot prove current service availability
or external tenant isolation; independent host qualification remains required
before FIXTURE-06-C is released.

## Standalone fixture commands and the public gate

`grind fixtures list` stays offline and read-only: it lists validated sorted
IDs and providers from current TOML, and never creates state, acquires a lock,
contacts a provider or accesses a Git remote. FIXTURE-06-C routes public
`check`, `start`, `stop` and `status` through the shared standalone controller.
`list`, `check` and `start` require valid current TOML and `check`/`start`
confirm the configured roadmap `base-branch` and trusted source before effects;
malformed selection or configuration on those admission paths fails before
ambient reads, provider calls or new operations. `stop`/`status` accept an
optional `--conf` syntactically but do not load current TOML and use the
repo-wide standalone state root and saved pins, not edited current specs or
roadmap contents; unsafe, foreign, ambiguous or uncertain saved evidence is
still refused. Sanitized failures offer a valid `grind fixtures status` or
`grind fixtures stop IDS --conf PATH` recovery action.

The standalone controller renders only allowlisted fixture ID, provider,
operation/instance ID, purpose, ownership, saved instance phase, operation
phase, finite cleanup disposition, live status and safe uppercase error code.
It never renders ambient configuration values, credentials, environment dumps,
raw Podman output or traceback locals. Public `status` reads the repo-wide
standalone journal and calls only provider `inspect` on validated saved
operator instances; it never acquires the standalone lock, reconciles,
rewrites, provisions, destroys or infers a pass from reachability. External
inspection stays `UNKNOWN` and saved phase is shown separately from live
`ABSENT`/`READY`/`UNKNOWN`. A live `READY` is a bounded provider observation,
not an admission or cleanup proof; invalid or uncertain records call no
provider and remain `UNKNOWN`.

## Inspect host-only verification evidence

Check metadata includes `artifact_dir` for journaled VERIFY commands and
`check_protocol` after a completed command. The directory is private,
attempt-specific and retained; any reports inside it are written by the
check itself. An absent protocol uses legacy classification, a valid report
is accompanied by its digest, and an invalid report is not a passing
qualification. See [configuration](CONFIGURATION.md#check-artifacts-and-result-protocol).

For automatic investigation, inspect `VERIFY_BLOCKER_PENDING` or
`VERIFY_BLOCKER_DEFERRED`, the original failed attempt and the private
BLOCKER decision. The handler result is separate from the failed VERIFY
result; it cannot replace it. A subsequent REPLAN retains the source check
and handler identity in the corrective feedback.


The `host-only: ` marker appears in the roadmap definition; it is not a
new diagnostic category. Use `grind explain -c roadmap -d` and
`grind explain -c state -d` from the original checkout to identify the
configured roadmap and saved attempt. Explain is read-only: it cannot
prove a host prerequisite, run a check, or admit an amended definition.

For actual execution, use the CHECK_START and CHECK_FINISH events and
the paths reported by VERIFY. Attempt-scoped evidence under
`artifacts/<PR-ID>/verify-<attempt-id>/` includes the numbered check's
`.json`, `.stdout`, and `.stderr` files. Indexes refer to the complete
ordered roadmap Checks list. The metadata for a host-only check records
its exact underlying command and `execution_scope: host-only`, plus
the exit status and classification. The logs and metadata are private;
explain does not dump their contents. For actionable recovery, see
[host-only verification failures](TROUBLESHOOTING.md#host-only-verification-failures).

For a [roadmap append](ROADMAP.md#append-prs-between-completed-cycles),
`grind explain -c roadmap -d` may show `ROADMAP_APPEND_PROPOSED`. This
means the local snapshot and saved entries support an append. The changed
fingerprint remains visible until ordinary run verifies the remote base
and every completed merge. A successful run admission logs
`ROADMAP_APPEND_ACCEPTED`. Use `grind explain -c state -d` for the count
of recorded appends. The state-only view does not compare current inputs.

An accepted future-check amendment logs
`ROADMAP_FUTURE_CHECKS_ACCEPTED`. The private
`roadmap_future_check_history` records old/new raw and definition
fingerprints, the verified base and the completed and changed future PRs.
That history is not an authorization to bypass future live checks.

## Inspect a roadmap suspension

Use `grind explain -c roadmap -d` to compare the declared status, saved
stage and next PR. A proposed insertion can show `ROADMAP_SUSPENSION_PROPOSED`
before live admission. After `ROADMAP_SUSPENSION_ACCEPTED`, detailed state
shows the prerequisite IDs and whether the return has been prepared.
`ROADMAP_PR_REACTIVATED` records the return to planning. Detailed state
includes a count of prior returns. Offline diagnostics cannot establish
merge ancestry or authorize reactivation.

## Inspect operator-directed VERIFY recovery

For an incomplete ordinary check, detailed state identifies the check index,
the saved `VERIFY_CHECK_TIMEOUT` or legacy `VERIFY_RUNNER_FAILED` code and
`exit_code=N/A`. A `VERIFY_RETRY_PENDING` hint means the recorded shape is
eligible for locked inspection. It conveys no test verdict and does not
authorize `resume --prompt-file`. See
[Retry an incomplete verification check](TROUBLESHOOTING.md#retry-an-incomplete-verification-check).

For an eligible saved environment failure, `VERIFY_RETRY_PENDING` recommends
`grind resume --pr PR_ID` with the original options. This requests read-only
BLOCKER investigation without a prompt or an initial rerun. The recommendation
is provisional until the locked runner checks evidence, budgets and previous
investigations. An existing `VERIFY_BLOCKER_DEFERRED` decision still stands.
Use ordinary run after repairing a host prerequisite. For a completed
unclassified or environment-classified check with a recorded ordinary exit
(1–123), `grind resume --prompt-file correction.md` remains available for
an explicit in-scope correction or bounded investigation.
`VERIFY_CORRECTION_ADMITTED` indicates a saved corrective
planning transition awaiting a new attempt: use ordinary run with the
original options. The private attempt-specific verification files, pinned
correction and feedback are retained. Read-only diagnostics do not admit
a correction or certify the evidence.

## Troubleshooting

| Question | Command |
| --- | --- |
| Which command should I execute after interruption or a stop? | `grind explain` (Recovery section at top) |
| What is the next PR and why? | `grind explain -c roadmap -d` |
| Why is this template not selected? | `grind explain -c prompts -d` |
| What model is selected at a later attempt threshold? | `grind explain -c config -d` |
| Where are the current prompt, plan and recovery artifacts? | `grind explain -c state -d` |
| What was saved about authentication? | `grind explain -c state -d` |
| What fixture declarations, selections and recorded workflow evidence exist? | `grind explain -c fixtures -d` |
| Is a recorded fixture READY/CLEANED phase safe to reuse or clean? | Inspect the advisory warning and preserve evidence; neither explain nor public status output authorizes cleanup or reuse |
| Collect a complete local diagnostic report | `grind explain -a -d` |

A successfully printed diagnostic report does not certify readiness to run.
Missing or invalid inputs and reconciliation requirements are reported in
the output. A malformed CLI invocation or configuration file still causes a
nonzero exit; ordinary diagnostic findings are not execution verdicts.

A state or fixture snapshot is not synchronized with a running worker: the
command does not hold the runner lock. It does not verify remote merges,
authenticate agents, verify prompt artifact bytes against pins, or decide
whether forced selection or fixture cleanup is safe. Process observations,
saved fixture phases and recorded metadata are evidence for investigation,
not permission to bypass locked recovery.

Review diagnostic output before sharing it: paths, model identifiers,
branch names and saved operational metadata can be project-sensitive. Never
publish private prompt, plan, log or transcript contents in bug reports.

See [Troubleshooting](TROUBLESHOOTING.md),
[Configuration](CONFIGURATION.md), [Roadmaps](ROADMAP.md) and
[Architecture](ARCHITECTURE.md#persistent-state-where-it-lives-and-why).

`grind explain --merge-mode manual|auto` previews the effective policy of a proposed run; it does not alter saved state or contact GitHub. The config and roadmap views identify the effective source; `-c state -d` shows the last applied saved policy, not live GitHub auto-merge status.

## Inspect automatic blocker handling

`grind explain -c config -d` shows the blocker model, reasoning effort,
limit, routing and whether its configuration is inherited from plan.
`grind explain -c state -d` shows its separate attempt count and latest
saved decision/attempt identity and source stage (PLAN, REPLAN or REVIEW).
`BLOCKER` is an in-progress stage. A review mitigation returns to fresh
independent REVIEW; `OPERATOR_REQUIRED` is a successful blocked result
with manual continuation available subject to live admission. For a
deferred review STOP, the Recovery section identifies `resume --ci`;
a deferred planning block uses planning resume. Read the private decision artifact in
`artifacts/<worktree-label>/blockers/<attempt-id>/decision.json` for the
actual explanation. Explain does not read or print its contents and does
not establish that a saved decision is safe to use.


### Hosted CI gate

`WAIT_CI` is an active, resumable, non-agent stage following independent review for new publications. The overview distinguishes a saved review PASS waiting on CI from a rejection being reconciled with available failed-job diagnostics. The detailed state view reports the saved review verdict, reviewed HEAD and review attempt identifier; these are not live verification. `grind explain -c state -d` displays the saved checkpoint and offline eligibility for `grind resume --pr PR_ID --ci` after an eligible `REVIEW_STOP` or CI stop. This is only a hint: the resume command must prove the original attempt, worktree and live GitHub PR identities. Explain does not contact GitHub or display raw failed-job logs.


### Inspect an exhausted budget

Configuration fingerprint changes are informational: valid TOML changes are applied to future attempts, not treated as inconsistent execution inputs. The detailed state view reports the number of recorded configuration revisions and the latest index. The roadmap and effective guide still require their separate integrity checks.

The Recovery section in plain `grind explain` identifies eligible `MAX_ATTEMPTS_REACHED` stops. It names every required exhausted step and the minimum new `max_attempts` setting, with a complete `grind run --pr ID` command preserving the supplied flags. After a compatible TOML increase the overview reports `ATTEMPT_BUDGET_RESUME_READY`; this is an offline indication, not a substitute for the locked live checks. The detailed state view also reports the saved counts and configured limits. No diagnostic command updates the budget or changes state.

### Correction-cycle convergence

Configuration details report the effective reassessment threshold; state details
indicate when a noncompleted PR has reached it. The next eligible REPLAN at or
above that threshold logs `CONVERGENCE_REASSESSMENT` with its Correction Cycle
number. The threshold is not a pass/fail result or an additional agent attempt.
Inspect the pinned feedback, review-plan and plan-attempt artifacts for the actual
source-backed diagnosis and corrective design.


An incomplete prior fix also requires reassessment below the configured
threshold. For a recurring review stop, inspect the BLOCKER decision and
the original feedback revision. Detailed state reports the number of
saved maintainer decisions without printing their private scope text.
A PUBLISH scope refusal listing only default LLVM profiles can show
`PUBLISH_PROFILE_SCOPE_STOP`. See [operator recovery](TROUBLESHOOTING.md#recover-a-publish-scope-stop-caused-by-llvm-profiles).

For Pi coding attempts, `grind diagnose --pr PR_ID --local-only` can report
`PROVIDER_CREDIT_EXHAUSTED` when retained root terminal events establish
the recognized insufficient-balance response, including legacy checkpoints.
This reports a provider billing classification without echoing the raw
message, request ID or other private transcript content. It remains advisory
only (`NO_AUTHORIZATION`); ordinary locked recovery revalidates the evidence.
