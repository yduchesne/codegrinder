# Roadmaps: plan and track a product version

## What is a roadmap?

A roadmap is a Markdown document kept in the target project's source
control. It describes the work planned for a product version or a
bounded development milestone. For example, a project might keep
`docs/ROADMAP_v01.md` for version 0.1 and `docs/ROADMAP_v02.md`
for version 0.2.

Each roadmap contains an ordered sequence of planned pull requests (PRs).
A planned PR is a work item that describes a coherent deliverable, its
dependencies, the changes it may make, and how success will be verified.
It exists in the roadmap before an actual GitHub pull request is created.
Together, the planned PRs describe how to deliver the product version.

The roadmap serves two purposes:

- **Project tracking:** maintain a durable, reviewable record of the
  intended work and its declared progress. Keep completed work items
  in the document so that the original sequence and dependencies remain
  visible in Git history.
- **Execution:** give Codegrinder a structured specification from which
  it can determine the next PR to implement, generate a detailed plan,
  coordinate implementation and review, and proceed after verified merge.

The roadmap is not a disposable prompt or a replacement for a GitHub PR.
It remains useful after an execution stops and after the product version
is delivered. Commit it to source control, review changes to it, and
retain stable identifiers throughout the life of the roadmap.

## Create a roadmap document

The filename is a project convention, not a parser requirement.
`ROADMAP_v01.md` is a suggested filename, not a mandatory one.
Codegrinder reads the file selected by `[plan.roadmap].path` in
`grind.toml` or the `--roadmap` CLI option.

Every roadmap uses the following structure:

1. One level-one Markdown title identifying the product or milestone.
2. Required document metadata defining the roadmap format and shared
   execution rules.
3. One level-two heading for each planned PR, in intended execution order.
4. Required level-three sections describing each PR, and an optional
   Status section.

The `version: 2` metadata identifies **Codegrinder's roadmap file format**,
not your product version. A product's version 0.1 roadmap therefore still
uses `version: 2`. The separate `roadmap-revision` value identifies the
revision of that roadmap; choose a stable, descriptive identifier such
as `v01-r1`.

### Complete example: ROADMAP_v01.md

```markdown
# Product roadmap — version 0.1

version: 2
roadmap-revision: v01-r1
base-branch: main
command-timeout-seconds: 3600
merge-mode: manual
required-checks:
- quality

## V01-01: Document the product architecture

### Status
pending

### Goal
Create a concise architecture overview based on the existing source code.

### Dependencies
- none

### Acceptance
- The overview describes the main components and their responsibilities.
- The document agrees with the actual implementation.

### Allowed Paths
- docs/ARCHITECTURE_OVERVIEW.md

### Checks
- test -s docs/ARCHITECTURE_OVERVIEW.md

## V01-02: Document the first-use workflow

### Status
pending

### Goal
Create a first-use guide consistent with the accepted architecture overview.

### Dependencies
- V01-01

### Acceptance
- The guide explains how to get started using the product.
- The guide is consistent with the architecture overview.

### Allowed Paths
- docs/FIRST_USE.md

### Checks
- test -s docs/FIRST_USE.md
```

This is an illustrative roadmap for documentation work. Adapt the goals,
paths, acceptance criteria and commands to the real project. Replace
`quality` with the exact name of a required CI check that your GitHub
repository actually publishes. Do not invent a CI check or weaken a gate
to make the workflow pass.

A second, generic example is available at
[examples/roadmap.v2.md](../examples/roadmap.v2.md).

### Roadmap metadata

All six metadata keys are required. Use the lowercase, hyphenated
spellings shown below.

| Key | Purpose |
| --- | --- |
| `version` | Roadmap format version; must be `2`. |
| `roadmap-revision` | Roadmap revision identifier: 1–64 ASCII letters, digits, periods, underscores or hyphens, beginning with a letter or digit. |
| `base-branch` | Branch into which the planned PRs are to be merged, such as `main`. |
| `command-timeout-seconds` | Positive integer timeout in seconds for workflow commands. |
| `merge-mode` | Required default policy: `manual` or `auto`; optional TOML `[workflow].merge_mode` and CLI `--merge-mode` may override it. Review and CI remain mandatory. |
| `required-checks` | Nonempty bullet list of exact GitHub CI check names required for merging. |

The global CI check names are not shell commands. Local shell commands
belong in each PR's Checks section. Agent selection, attempt budgets and
other runner settings belong in `grind.toml`, not the roadmap. See
[Configuration](CONFIGURATION.md) for those settings and
[merge policy](CONFIGURATION.md#merge-policy-automatic-first-manual-second)
for the two merge modes.

## Identify each planned PR

Every planned PR begins with a level-two Markdown heading:

```markdown
## V01-01: Document the product architecture
```

The convention is `## <PR-ID>: <title>`. In this example, `V01-01`
is the PR identifier and everything following the colon and separating
whitespace is its human-readable title.

The PR identifier (PR ID) is a stable logical name for the work item,
not the GitHub pull request number. Codegrinder uses that exact name
when referring to the PR in dependencies, plans, execution records,
logs, and generated branches (normally `prflow/V01-01`).
When the actual GitHub PR is published, its GitHub number is recorded
separately.

Choose IDs that make sense for your project's development plan. A
prefix identifying the product version or a workstream is useful but
not required. For example:

| Example ID | Possible convention |
| --- | --- |
| `V01-01` | First planned PR for product version 0.1 |
| `PR-001` | Sequentially numbered planned PR |
| `PERF-07-F` | Performance workstream, item 07, sub-item F |
| `D01` | First item in a distribution workstream |

Keep identifiers stable once work has started. IDs must be unique
within a roadmap. Prefer unique identifiers across all roadmaps in
the same repository as well: generated Git branch names use the PR ID,
not the roadmap filename. Different roadmap files select separate
workflow state directories; this does not isolate their Git branches.

### Identifier rules

A PR ID must:

- Contain between 1 and 64 ASCII characters.
- Start with an ASCII letter or digit; subsequent characters may
  also be periods, underscores or hyphens.
- Be immediately followed by a colon and then a space or tab and
  a nonempty title in the PR heading.
- Be distinct from every other PR ID, including when compared
  without regard to case. References to the ID itself remain
  case-sensitive.

The following names are also prohibited to protect generated branches
and filesystem paths: IDs containing two consecutive periods, ending
in a period or a case-insensitive `.lock` suffix; reserved filesystem
device names CON, PRN, AUX, NUL, COM1–COM9 and LPT1–LPT9 (including
extensions); and IDs ending in the reserved case-insensitive
`-force-` suffix followed by eight or more digits.

| Heading | Valid? |
| --- | --- |
| `## PERF-07-F: Optimize execution` | Yes |
| `## v0.2-D01: Add distribution support` | Yes |
| `## PR 001: Implement the feature` | No — spaces in ID |
| `## **PR-001**: Implement the feature` | No — formatted ID |
| `## PR-001 — Implement the feature` | No — missing colon delimiter |
| `## PR-001:Implement the feature` | No — missing separating whitespace |
| `## PR..001: Implement the feature` | No — unsafe Git identifier |
| `## PR-001-force-00000001: Implement the feature` | No — reserved generated name |

## Describe the work to be delivered

Each planned PR contains the following five required level-three
Markdown sections. Use their exact titles.

| Section | What to write |
| --- | --- |
| `### Goal` | Prose describing what the PR must achieve, its scope and relevant constraints. |
| `### Dependencies` | A bullet list of earlier PR IDs required before this work may begin. Use `- none` when there are no dependencies. |
| `### Acceptance` | Nonempty bullet list of concrete, independently verifiable success criteria. |
| `### Allowed Paths` | Nonempty bullet list of relative file paths or path patterns defining the permitted changes. |
| `### Checks` | Nonempty, ordered bullet list of trusted local shell commands. Unmarked commands must pass before normal coding handoff; explicit `host-only: <command>` entries are orchestrator-only. All commands must pass in independent `VERIFY`. |

Checks must be deterministic, repeatable on the same candidate, and fail with meaningful diagnostics and nonzero status. Include the actual toolchain, features, prerequisites and required test/coverage topology (using owned fixture setup/cleanup where needed). Do not include credentials in shell commands; exact commands and output are retained in private verification artifacts. A coverage floor is a requirement, not a hint. The coding agent must add meaningful tests or correct ordinary defects within the authorized design and paths, without returning merely to report a shortfall. Only the orchestrator owns publication, hosted CI coordination, independent review and merge.

The optional [`### Coding Host Checks` section](#host-only-verification-checks)
selects host scripts for early feedback. Omit it to reserve all host gates
for independent VERIFY. The optional `### Status` section is described below.
The optional `### Fixtures` section declares a nonempty bullet list of logical test-fixture
IDs (lowercase ASCII letter followed by up to 63 letters, digits, underscores
or hyphens; `none` is reserved). Omit the section for no requirements.
Fixture declarations are parsed in FIXTURE-01 but execution is deliberately
refused until fixture integration is qualified. The [fixture architecture](FIXTURE_ARCHITECTURE.md)
defines configuration, additive CLI selection, ownership and future recovery.
The sections may
appear in any order within a planned PR. Write one bullet per list
item; use a dash followed by a space. Duplicate sections or duplicate
list entries are invalid.

Use dependencies to express genuine prerequisites. They must reference
the exact IDs of PRs that appear earlier in the same roadmap, not
forward references or GitHub PR numbers. Roadmap order is the
default execution order even when multiple PRs are independent.

The roadmap defines **what** to deliver and the boundaries of the work.
The detailed implementation plan generated by Codegrinder defines
**how** to deliver it. Avoid making acceptance criteria depend on
unobservable judgments, and do not leave essential scope decisions
to the coding agent.

### Host-only verification checks

Use an explicit `host-only: ` prefix when a mandatory check needs
capabilities provided by the local orchestrator host rather than by the
coding agent. The prefix is a roadmap marker, not shell syntax.

```markdown
### Checks
- uv run --no-sync pytest
- host-only: bash scripts/qualify-integration.sh
- git diff --check
```

| Check type | CODE / CODE_FIXUP | Independent VERIFY |
| --- | --- | --- |
| Unmarked | Must pass before normal coding handoff | Must pass again |
| `host-only:` only | Implement and inspect, report pending | Execute and require passing evidence |
| `host-only:` also listed in `### Coding Host Checks` | May request an offline probe by index, report host result pending | Execute and require fresh passing evidence |
| Hosted `required-checks` | Not executed by the agent | Separate hosted CI gate after PUBLISH |

The example assumes the project supplies the indicated script. PLAN and
REPLAN must specify the required cases, prerequisites, evidence and
failure dispositions; implementing a new script can be part of the PR's
authorized scope. The agent does not claim host-only results or rerun the
gate from its sandbox. The orchestrator strips the marker and executes
the exact underlying command under `bash -lc` in the managed worktree, in
the original list order and with the existing command timeout. All checks
must pass before publication. A new candidate must earn new verification
evidence; earlier passing results do not authorize publishing it.

**Host-only checks are VERIFY-only by default.** A script name, checkout
authorization or TOML source list cannot enable a probe. When no PR in
scope opts in, ordinary `grind run` and `grind resume` need no guest setup
and no `--skip-coding-host-checks`.

For a fixture-free PR, use a separate level-three section to allow the
coding agent to request selected checks from the orchestrator. For example,

```markdown
### Checks
- uv run --no-sync pytest
- host-only: python3 qa/storage.py --offline
- host-only: bash scripts/qualify-native.sh

### Coding Host Checks
- python3 qa/storage.py --offline
```

Only CHECK-1 is available for early feedback after [checkout setup](CODING_HOST_CHECKS.md).
The native gate remains exclusive to VERIFY. Copy one to eight distinct
commands from this PR's `Checks` list exactly, including arguments and
omitting `host-only: `. Use literal repository-relative `.py` or `.sh`
scripts with simple arguments. Unknown, unmarked, duplicate or unsupported
commands, an empty list and combining the section with `### Fixtures` are
invalid. The guest request uses the original zero-based Checks index.
This section never adds, reorders or satisfies VERIFY checks.

The selection is part of the pinned PR definition. Omitting it preserves
existing roadmap fingerprints. In the additive qualification procedures
below, only newly added checks can also opt in. Existing commands retain
their coding permissions. Leave an active PR’s pinned inputs intact.

Write one bullet per command. The marker is case-sensitive and requires
a space and a nonempty command. Do not repeat the marker or declare the
same effective command both marked and unmarked. The ownership marker
is part of the pinned roadmap definition. Do not alter an active PR's
checks to work around an agent failure.

The trusted roadmap author authorizes execution; a coding report,
planner proposal, or review finding cannot add a command or change its
execution scope. This is not an OS-level restriction on agent tools or a
permission to execute untrusted scripts on a privileged host. Review the
commands and the scripts they invoke, isolate the runner and minimize its
credentials. Do not relax existing sandbox or approval policy or export
model credentials to hosted CI. Supply host prerequisites independently
and use scripts that fail closed on missing or inconclusive evidence.

For concrete examples see the
[fixture roadmap](roadmap/fixtures/ROADMAP.md) and
[fixture runtime prerequisites](INSTALLATION.md#fixture-runtime-qualification).
To update an existing workflow, follow the
[future-check amendment procedure](#add-future-qualification-checks-between-pr-cycles)
or the [blocked initial PLAN procedure](#add-qualification-checks-after-a-blocked-initial-plan).
For nonzero results, use
[host-only verification troubleshooting](TROUBLESHOOTING.md#host-only-verification-failures).

### Markdown conventions

Codegrinder reads a deliberately restricted Markdown format rather
than guessing structure from arbitrary prose.

- Begin structural headings at column zero, with exactly one
  `#` for the document title, two for a PR, and three for a PR
  section. Use a space or tab after the heading markers.
- Do not introduce additional structural headings inside a PR.
  One- to three-space-indented heading candidates are rejected as
  ambiguous; four-space/tab-indented content is treated as literal.
- Goal may contain top-level fenced code blocks using backticks or
  tildes. Heading-like examples inside these fences, standalone HTML
  comments, blockquotes and indented code do not introduce planned
  PRs or PR sections. Standalone HTML comments are ignored.
- Unclosed fences or comments, nested list fences, unsupported raw
  HTML blocks and ambiguous structural syntax are rejected. Use
  the prescribed Status section, not a status annotation in Goal.

This makes extraction predictable, even for large roadmaps.
Codegrinder reports source line numbers for parsing errors;
`grind explain` displays the underlying error so you can correct it
before starting work.

## Annotate PR progress with a status

A planned PR may be annotated with a status to make its current
progress visible in the roadmap. For example, after the work has
been completed and merged, an operator may change the existing
Status section to:

```markdown
## V01-01: Document the product architecture

### Status
completed
```

The PR ID and title remain unchanged. Only the status annotation is
updated. Codegrinder does not automatically edit or commit the roadmap;
the operator or project maintainers maintain its annotations.

Use the exact heading `### Status` anywhere among the PR's sections.
Supply exactly one nonblank value, either as plain text or as a
single dash bullet (for example, `- completed`). Leading and trailing
whitespace and differences in capitalization are ignored. The
status section is optional; if omitted, Codegrinder treats the work
as unspecified and uses its saved execution state.

### Supported statuses

| Canonical status | Accepted labels (case-insensitive) | Meaning for Codegrinder |
| --- | --- | --- |
| `PENDING` | pending, planned, todo, to do, not started, not_started, open | Start the PR, or resume existing execution. |
| `IN_PROGRESS` | in progress, in_progress, in-progress | Resume an existing saved checkpoint. Untracked in-progress work requires reconciliation. |
| `DONE` | done, complete, completed, merged | The PR is declared complete; confirm its merge before treating it as complete. |
| `SUSPENDED` | suspended | Retain an eligible checkpoint while new corrective prerequisites run. Requires the reviewed insertion below. |
| `BLOCKED` | blocked | Hold this PR; do not begin or continue its execution. |
| `FAILED` | failed | Hold this PR pending investigation and reconciliation. |
| `STOPPED` | stopped, aborted | Hold this PR pending a deliberate decision to continue. |

Use the canonical labels or any accepted alias. Other labels,
including `skipped`, `cancelled` and `deferred`, are not supported.
A missing Status section is valid; an empty, unknown, duplicate or
multiline Status section is invalid. Status is never inferred from
a title suffix, checkbox, inline bold label or descriptive prose.

**A declared status is not proof of execution.** A `DONE` annotation
does not mean that the corresponding GitHub PR has been merged, nor
does it authorize skipping an incomplete dependency. Codegrinder
checks for a unique PR on its expected branch with the correct base
branch and recorded merge evidence. When a reviewed commit is
already recorded, the actual PR head must agree with it.

Likewise, `BLOCKED`, `FAILED` and `STOPPED` annotations are operator
holds, not instructions to delete or reset existing work. Changing
a hold to `PENDING` releases the declaration on the next invocation;
it does not clear a runtime failure, reset an attempt budget, or
bypass recovery. A hold conflicting with a completed checkpoint
requires reconciliation.

## How Codegrinder determines the next PR

Codegrinder uses the roadmap together with durable execution records
and GitHub merge evidence. Each source has a different purpose:

| Source | Purpose |
| --- | --- |
| Roadmap (in Git) | Ordered planned work, intended scope, dependencies and declared progress |
| Local workflow state | Records the actual execution checkpoint, attempts, plans and recovery evidence |
| GitHub | Confirms actual PR identity, reviewed commit and merge status |

On a normal run, Codegrinder reconciles interrupted execution and
completion evidence, then selects the first unfinished PR in the
roadmap. It checks that its prerequisites have been completed and
that the PR is not held. If a held PR is the next item, normal
sequential progression stops rather than silently skipping it.
Only a confirmed merge allows the workflow to advance to the
next unfinished PR.

For example, consider the roadmap above:

| V01-01 | V01-02 | Next action |
| --- | --- | --- |
| Pending, no saved work | Pending | Plan V01-01. |
| Pending, saved review checkpoint | Pending | Resume V01-01 at its safe saved checkpoint. |
| Completed, merge confirmed | Pending | Plan V01-02. |
| Completed, merge not verified | Pending | Stop and reconcile the completion claim. |
| Blocked | Pending | Stop at V01-01; V01-02 cannot satisfy its dependency. |

If a PR is still being implemented, a completion annotation cannot
promote its saved partially executed or failed checkpoint directly to
complete. A saved checkpoint awaiting merge must agree with the
reviewed head. An untracked completion claim is accepted only with
verified merge evidence for the expected branch; Codegrinder does not
guess an externally created branch from a PR title.

For an explicitly chosen PR, `grind run --pr V01-02` selects that
exact identifier instead of proceeding through the entire roadmap.
An independent later PR may be selected under the existing dependency
and recovery rules. Neither explicit selection nor `--force` can
override a hold on the selected PR or satisfy an unmerged dependency.
See [explicit PR selection](CONFIGURATION.md#explicit-pr-selection-and-recovery-override)
for details.

## Maintain the roadmap throughout the product version

Commit the roadmap before execution, keep its planned PRs and their
identifiers in source control, and use status annotations to record
progress. Do not remove completed PRs simply to make Codegrinder
select the next one.

Configure it in the target project's `grind.toml`:

```toml
[plan.roadmap]
path = "docs/ROADMAP_v01.md"

```

Inspect the roadmap and workflow before execution:

```bash
grind explain
grind run
```

You may select the roadmap explicitly with `--roadmap`. The authoring
guide is discovered automatically, or you can select a single guide with
`--guide`; see [authoring guide lookup](CONFIGURATION.md#authoring-guide-lookup). See [Getting started](GETTING_STARTED.md)
for the complete setup and first-PR walkthrough.

Once a workflow has started, its execution definition is pinned.
You can edit status annotations or change formatting that leaves the
parsed definition unchanged between invocations. Changing a PR's
identifier, title, goal, dependencies, acceptance criteria, paths,
checks, fixture requirements, order or shared execution metadata changes
the definition. So does adding or removing PRs. Use the procedure below
that matches the change and the saved workflow stage.

### Suspend a PR for corrective prerequisites

Use this when the current PR needs changes that can be implemented,
verified and merged independently on the base branch. For example, a
failed integration check may reveal that the test harness needs a separate
repair. The new PRs start from the base and cannot depend on code that
exists only in the suspended worktree.

1. Wait for the runner to exit at an eligible checkpoint. Keep the original
   branch, worktree, PR, roadmap path and state directory intact.
2. In a separate reviewed change to the same roadmap, insert a contiguous
   chain of one or more new pending PRs immediately before the original.
   Give each a fresh ID and all required v2 sections. The first inherits
   the original dependencies. Each subsequent PR depends on the preceding
   one. Set the original PR's `### Status` to `SUSPENDED` and make it
   depend on the last fix. Each link after the first may also retain
   the original dependencies in their original order before the new ID.
3. Keep all existing IDs, relative order, titles, goals, acceptance criteria,
   allowed paths, checks and fixture requirements intact. Leave downstream
   dependencies and statuses unchanged. Earlier PRs must have confirmed
   merges and can be marked `DONE`. The roadmap revision may advance.
4. Merge the amendment into the configured base. From the original checkout
   on that base branch, pull and run with the original configuration.

```sh
git pull --ff-only
grind run --conf out/grind.toml
```

For example, if `DPOD-A` originally depended on `SETUP`, use this order.
The table summarizes the normal Markdown sections, with each dependency
written as a list item under `### Dependencies`.

| PR | Status | Dependencies |
| --- | --- | --- |
| SETUP | DONE | none |
| DPOD-FIX-A | PENDING | SETUP |
| DPOD-FIX-B | PENDING | DPOD-FIX-A |
| DPOD-A | SUSPENDED | DPOD-FIX-B |
| DPOD-B | PENDING | DPOD-A |

Use ordinary `run` without `--pr` or `--force` to admit the amendment
and follow the whole chain. No correction file is required. A status
edit alone cannot suspend a PR. The runner requires the saved roadmap
snapshot, the committed amendment on the live base, and a verifiable
checkpoint for the first unfinished PR. Supported cases include a blocked
initial PLAN or REPLAN, a completed eligible VERIFY failure (including
an operator-deferred VERIFY blocker), a recoverable interrupted coding
turn, and stable published checkpoints eligible for base reconciliation.
An unresolved worker, pending merge, active base reconciliation, or linked
fixture lifecycle prevents admission. Keep the admitted roadmap unchanged
except for a reviewed [qualification amendment](#add-qualification-checks-after-a-blocked-initial-plan)
or [nested suspension](#suspend-a-corrective-prerequisite) for the first
unfinished corrective PR.

Each corrective PR uses its own budgets and normal merge policy. Failure
of a prerequisite leaves the original PR suspended. Use its ordinary
recovery procedure, then continue with `grind run`. After confirming the
merges, Codegrinder incorporates the updated base into the retained worktree
and requires fresh PLAN or REPLAN, coding, VERIFY, independent review and CI.
Existing attempts still count. A published PR keeps its identity. Conflicts
must be resolved within scope. A changed worktree or uncertain merge stops
the return for investigation.

The saved return consumes the annotation. No second roadmap edit is needed
to continue. Update the original status to `DONE` when recording the
confirmed merge. A new workflow without the saved checkpoint cannot infer
a suspension from Markdown.

### Suspend a corrective prerequisite

If a corrective PR needs a prerequisite of its own, you can retain both
checkpoints. For example, suppose ROOT is suspended for FIX-A, FIX-B and
FIX-C. FIX-A has merged and FIX-B needs SYNC before it can pass VERIFY.

1. Let the runner exit. If interrupting a read-only VERIFY, wait for its
   check processes to exit as well. Preserve the original checkout,
   managed worktrees, branches, state and attempt journals.
2. Insert SYNC immediately before FIX-B. Give SYNC the previous dependencies
   of FIX-B. Mark FIX-B `SUSPENDED` and make it depend on SYNC. Preserve
   FIX-B's scope, checks and acceptance criteria, including earlier
   qualification amendments. Leave ROOT, all other entries and the shared
   policy unchanged. Submit the roadmap change for review.
3. After merge, use the original base checkout and configuration. For example,
   with a base branch of `main` and a configuration in `out`, run

   ```sh
   git pull --ff-only origin main
   grind explain -c state -d --conf out/grind.toml
   grind run --conf out/grind.toml
   ```

Ordinary run validates both checkpoints under the runner lock. An
[eligible stopped guest cleanup](CODING_HOST_CHECKS.md#recover-an-older-pending-cleanup-failure)
can also be retained. Codegrinder rechecks the failure evidence before
returning to fresh planning. No probe is replayed during the insertion.

In addition
to the eligible stops above, an unpublished corrective PR may be interrupted
in VERIFY or in REPLAN following negative deterministic checks. The completed
negative VERIFY awaiting that REPLAN is also eligible. The candidate must
match its saved baseline and previous coding evidence. Interrupted checks
earn no credit. If the runner exits during handoff, repeat the ordinary run
with the same inputs.

After SYNC merges, FIX-B resumes with its retained changes and fresh planning
on the updated base. After FIX-B and FIX-C merge, ROOT resumes. Existing
attempts still count for each PR. This handoff needs no correction prompt,
forced selection or manual edits to state. One nested insertion is allowed
per original suspension, before return preparation. A third level or an
unrelated suspension is refused.

### Append PRs between completed cycles

You can extend a roadmap in the original checkout after a PR Cycle has
completed and before the next one starts. All saved PRs must be consecutive
from the start of the roadmap, with confirmed merges and no running attempt.
Any remaining PRs in the old roadmap must be untouched and pending.

1. Append one or more PRs at the end. Give them unique IDs and omit Status
   or use `PENDING`. Dependencies must refer to earlier PRs, including any
   earlier additions. You may update the `roadmap-revision` label.
2. Preserve shared settings and every existing PR's definition and position.
   You may annotate a saved, completed PR as `DONE`. Keep other statuses
   unchanged. Make changes to existing checks in a separate amendment.
3. Merge the reviewed change into the configured base. With the runner
   stopped, pull the base in the same checkout. Keep the original roadmap
   path, state directory, configuration and any required CLI overrides.
4. Inspect the proposed change, then start an ordinary run. For example,
   with a base branch of `main` and the default configuration, run

   ```bash
   git pull --ff-only origin main
   grind explain -c roadmap -d
   grind run
   ```

The diagnostic may show `ROADMAP_APPEND_PROPOSED` while the saved and
current fingerprints still differ. Only ordinary run can verify the saved
snapshot, exact roadmap bytes on the current remote base and each completed
PR's GitHub merge evidence and Git ancestry. After `ROADMAP_APPEND_ACCEPTED`,
normal selection starts with the first unfinished PR, including any older
pending work. The runner preserves all prior attempts, artifacts and budgets.

An isolated revision change, an insertion or a change to an existing
contract cannot use this procedure. See [troubleshooting](TROUBLESHOOTING.md#refused-roadmap-append)
if admission fails.

### Add future qualification checks between PR cycles

After the current PR has merged and the runner has exited, but **before the
next PR starts**, merge the reviewed roadmap amendment and pull the base
in the original checkout. Upgrade Codegrinder to a version supporting this
procedure and run ordinary `grind run`. Preserve the original roadmap path
and state directory.

```bash
git pull --ff-only origin main
uv tool install --reinstall --refresh --python 3.14 \
  "git+https://github.com/yduchesne/codegrinder.git@main"
grind explain -c state -d
grind run
```

The installation command is for installations following `main`; if you
use a release tag, choose a release containing the feature instead.
Keep the original `--conf` or `--roadmap` options, if any. The read-only
diagnostic may report the changed definition until ordinary run admits
it. Confirm that the state file is the original one and that the saved PRs
are a completed prefix with no unfinished next PR. An ordinary run can
advance across multiple PRs, so stop it at the verified completion
boundary before applying the amendment. Do not use `--force`, change the
roadmap path, or delete the checkpoint. If admission succeeds, the log
contains `ROADMAP_FUTURE_CHECKS_ACCEPTED`.

This narrow reconciliation admits ordered additive checks and appended
acceptance criteria only on untouched pending PRs. Existing checks cannot
be removed or reordered; unmarked commands may be made host-only, never
the reverse. Earlier contracts, shared metadata, PR identifiers/order and
all attempt history stay unchanged. The exact prior snapshot, a completed
local prefix, matching live GitHub merge evidence and the amended roadmap
bytes in the current fetched origin base are required before the new pins
are saved. Any active or stopped PR cycle precludes this procedure. It
does not repair dependencies, authorize arbitrary local changes or
automatically migrate an active PR's qualification. If the next PR has
stopped in its initial PLAN before coding, use the explicit procedure
below. Other started PRs remain ineligible; do not edit state hashes.

### Add qualification checks after a blocked initial PLAN

If a stale local roadmap caused the initial PLAN to block after a newer
qualification contract was merged into the configured base, do not
discard the PR Cycle. Codegrinder can admit the new contract through
explicit planning resume, including a finalized PLAN BLOCKER deferral,
provided no approved plan, coding, correction, review or publication
exists. All predecessors must form a verified completed prefix and
later PRs must be untouched.

Merge the reviewed roadmap amendment into the configured base. From the
original checkout, with the runner stopped, pull that base and upgrade
the installed CLI. For example, with `main` and a main-tracking install:

```bash
git pull --ff-only origin main
uv tool install --reinstall --refresh --python 3.14 \
  "git+https://github.com/yduchesne/codegrinder.git@main"
grind explain -c state -d
grind resume --pr PR_ID
```

Retain the original `--conf`, `--roadmap`, and other needed overrides.
The operator explicitly authorizes the reviewed change by resuming.
No supplemental prompt or decomposition manifest is required; optional
`--prompt` or `--prompt-file` instructions are appended to the generated
approval context.

The active PR and any changed future PRs may add checks in the existing
ordered list, mark an existing unmarked command `host-only:`, and append
acceptance criteria. Existing commands must remain in relative order,
with unchanged underlying commands; host-only checks cannot become
agent-owned. Acceptance items cannot be removed or reordered. This
special procedure does not change PR IDs/order, goals, dependencies,
allowed paths, fixture declarations or shared execution metadata.
It does not authorize changing a PR that has begun coding.

**During a suspension**, only the first unfinished corrective PR may
receive this amendment. Keep every other PR unchanged, including the
suspended PR, completed predecessors and later prerequisites. Keep the
revision, all statuses, dependencies, scope and shared settings unchanged.
The suspended PR retains its checkpoint, branch, PR number and budgets.
Neither scope expansion nor decomposition is available through this path.

For example, if `DPOD-FIX-A` merged and `DPOD-FIX-B` stopped in its
initial PLAN, merge the reviewed verification amendment into the base
and use the original checkout and configuration. For a base named
`main` and a custom configuration, run

```bash
git pull --ff-only origin main &&
  grind resume --pr DPOD-FIX-B --conf out/grind.toml
```

This command selects only `DPOD-FIX-B`. After it merges, use
`grind run --conf out/grind.toml` to continue in order. The suspended
PR can return only after all prerequisite merges are verified.

Codegrinder verifies the old saved roadmap snapshot, the stopped
attempt and blocker decision, absence of publication, the completed
merge evidence and the exact reviewed amended roadmap on the remotely
confirmed base. It pins the updated definition and a clean planning
worktree fast-forward receipt atomically with resume admission. The
next PLAN uses the pinned base, including when the worktree already
contains that base. Historical attempts and budgets remain intact.
If interrupted after admission, use ordinary `grind run` with the
original options; never reset or manually move the managed branch.

A missing snapshot, divergent or dirty worktree, nonadditive contract
change, or incomplete evidence fails closed. See
[troubleshooting](TROUBLESHOOTING.md#recover-a-blocked-initial-plan-with-new-qualification-checks).

### Amend a roadmap after a planning blocker

Stop the runner, authorize the roadmap change in the original checkout
(prefer a separate reviewed roadmap-only PR), then pull the merged change
and run `grind resume` with the original CLI configuration overrides.
The unique eligible stopped PR is inferred; specify `--pr PR_ID` if needed.
No extra flag or correction file is required when the amendment
adds allowed paths to the stopped PR. Optional supplemental instructions
may still be supplied.

Outside the suspension, append and future-check procedures above, only explicit
PLAN/REPLAN resume, including a finalized BLOCKER deferral, can admit a changed definition. Under the ordinary additive amendment policy,
existing allowed paths must be retained in
their original order; the stopped PR's goal, title, dependencies, acceptance
and checks cannot change under the ordinary scope-amendment policy.
The separate initial PLAN qualification procedure above permits only
its narrowly defined additive check and acceptance changes. Existing later PRs with no saved cycle and no
completion declaration may be edited, provided the full roadmap still
validates. Future-only edits still require a supplemental prompt for the
blocked PR. Changes to earlier or started PRs, shared execution metadata,
PR order, identifiers, additions/removals of PRs and scope removals are
refused under this policy. Status and merge-policy changes keep their ordinary rules.
The separate initial PLAN decomposition policy below admits an explicitly
approved transfer to dependent PRs without weakening the additive policy.

The checkpoint retains two fingerprints: the exact roadmap file
hash for provenance, and a hash of the parsed execution definition
excluding status annotations and the operational merge policy. Compatible input updates preserve the
execution definition and the original attempt evidence. Exact roadmap
snapshots are retained privately under `roadmap-snapshots/<sha256>.md`.
For older checkpoints without snapshots, explicit resume can recover the
prior roadmap from the recorded stopped attempt's local Git commit only
if its parsed definition matches the saved semantic fingerprint (or its
exact bytes match a raw-only legacy fingerprint). Otherwise restore the
original roadmap, invoke ordinary `grind run` to seed the snapshot
(the deliberate stop remains), restore the authorized amendment, and
resume. Never edit the saved fingerprints. See
[Architecture](ARCHITECTURE.md#roadmap-parsing-identity-and-status-reconciliation)
for the persistence and recovery contract.

Status edits take effect on the next invocation. They are not a live
pause or cancellation mechanism for an already running worker.
`grind explain -c roadmap -d` is read-only: it shows declared statuses,
saved execution stages, effective offline statuses, parsing errors and
fingerprint consistency. See [Diagnostics](DIAGNOSTICS.md) for other views. It does not query GitHub or certify that
a merge has occurred.

When planning the next product version, keep the completed roadmap
in source control and prepare the next roadmap file. Reconcile any
unfinished work before changing the workflow's definition or moving
to a new roadmap. Never delete state or journals to bypass recovery.

### Decompose a blocked initial PLAN

Use this when the initial planner (or its finalized BLOCKER handler) asks
to divide an oversized PR before implementation. This is a separate explicit
operator authorization, not an additive allowed-path edit or a free-form
prompt authorizing a changed contract.

1. Stop the runner. Review and merge a separate PR containing the amended
   roadmap, associated architecture decisions and the approval manifest below.
   Keep the original roadmap path and base branch.
2. Keep all earlier completed PR definitions and the blocked PR's original
   identifier. Divide the blocked PR and any later untouched PRs into ordered,
   contiguous groups. Each group begins with its original identifier, followed
   by new PR IDs; each added part depends on its predecessor. Dependencies on
   an original group now require its final part. No saved later PR may exist.
3. Bind the exact old and new parsed definitions to a JSON approval manifest.
   Explicitly map every old acceptance item (one-based index) to one or more
   acceptance items in the corresponding group. Explain how the old goal and
   each acceptance obligation are preserved. Codegrinder checks structural
   coverage, not the semantic sufficiency of the operator's mapping.
4. Keep each part's Allowed Paths within the original group's exact list
   of allowed patterns. Keep fixture requirements unchanged. Retain each
   original local check in its original relative order in every part, except
   for an explicitly deferred new check that was not required by any earlier
   original PR. Such a check must start at its specified part and remain in
   every subsequent part of that group. Shared required hosted checks,
   format version, base branch and timeout cannot change. The roadmap revision
   identifier may change. Keep public execution disabled where intermediate
   implementation has not yet been qualified.

Example manifest for splitting PR-003 into a contract and a provider PR
when its original acceptance items 1 and 2 are transferred respectively and
its third check introduces the runtime qualification gate. The example assumes
PR-003 is the last original PR; include a group for **every** original PR from
the blocked PR to the end, even an unchanged later PR. Replace the illustrative
digest strings with the actual 64-character SHA-256 definition digests.

```json
{
  "version": 1,
  "pr_id": "PR-003",
  "from_definition_sha256": "OLD_DEFINITION_DIGEST",
  "to_definition_sha256": "NEW_DEFINITION_DIGEST",
  "groups": [
    {
      "original": "PR-003",
      "parts": ["PR-003", "PR-003-B"],
      "goal_rationale": "Separate contracts from provider runtime qualification.",
      "acceptance_map": [
        {
          "old": 1,
          "targets": [{"pr": "PR-003", "acceptance": 1}],
          "rationale": "Retain the provider contract."
        },
        {
          "old": 2,
          "targets": [{"pr": "PR-003-B", "acceptance": 1}],
          "rationale": "Qualify actual runtime behavior with the implementation."
        }
      ],
      "deferred_checks": [
        {"old": 3, "first_pr": "PR-003-B", "reason": "The runtime gate is first introduced there."}
      ]
    }
  ]
}
```

The saved old definition digest is available in
`grind explain -c state -d`; the new definition digest is in
`grind explain -c roadmap -d`. A status-only or operational merge-mode edit
does not change these definition digests. Use a nonempty rationale and the
actual one-based item numbers, not guessed identifiers. An unchanged later
PR has one part (its original ID), a mapping for every acceptance item, and
an empty deferred-check list.

From the original checkout after the reviewed amendment merges:

```bash
git pull --ff-only origin main
grind resume --pr PR-003 --decomposition-file decomposition.json &&
  grind run
```

Retain the original guide and any required CLI overrides on **both** commands.
The manifest itself is explicit operator approval; an additional
`--prompt-file correction.md` is optional. The first command continues the
retained PR; the second continues the remaining roadmap after its merge.

Eligibility is deliberately narrow: a clean, unpublished initial PLAN
with no approved plan, no implementation/review admissions and no correction
cycles. All earlier PRs must be confirmed merged; no later PR has started.
The existing blocked attempt, exited worker, immutable prompt, blocker
decision, remaining budgets and absence of a remote branch/PR must still
be proved. No decomposition of published work, CODE, REPLAN, REVIEW or CI
stops is supported.

The amended roadmap must be present byte-for-byte in the current fetched
origin base commit, with that commit verified against the remote base.
The original planning HEAD must be its ancestor. Admission pins the
manifest, both roadmap snapshots and a clean-worktree fast-forward receipt.
Only after that state save may the runner fast-forward the original planning
branch to the pinned base; it never resets or rebases it. A crash between
admission and the next PLAN can be reconciled with ordinary `grind run`
using the same roadmap and guide. A changed/dirty worktree, unverified
publication, missing evidence or incompatible base refuses recovery.
Historical attempt records and consumed budgets are not rewritten.

## Existing version-1 roadmap files

The roadmap format is version 2. Older version-1 files use
Title-Case metadata and contain a `Max-Fixups` field, which is no
longer accepted. If you maintain such a file, follow the
[non-destructive migration instructions](CONFIGURATION.md#roadmap-format-v2-and-migration).
Roadmap-format migration does not migrate active workflow state.

For more information, see [Configuration](CONFIGURATION.md),
[Getting started](GETTING_STARTED.md), [Architecture](ARCHITECTURE.md)
and [Troubleshooting](TROUBLESHOOTING.md).
