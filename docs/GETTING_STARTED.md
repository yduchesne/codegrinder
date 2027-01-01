# Getting started: from a fresh machine to your first PR

For contributors self-hosting Codegrinder, the repository's checked-in
`grind.toml` selects the [fixture roadmap](roadmap/fixtures/ROADMAP.md)
with auto merge and default guide discovery. The preparatory FIXTURE-01
PR must be merged before running the remaining roadmap. On the FIXTURE-06-C
candidate, public `grind run --fixtures IDS`, eligible `grind resume` forms and
standalone `grind fixtures check`/`start`/`stop`/`status` use the fixed
production fixture runtime and shared standalone controller after strict
validation. `grind run`/`resume` parse, validate and persist additive selection
per PR Cycle; fixture-free work keeps its ordinary path and invokes no
fixture provider. `grind fixtures list` stays offline and read-only.
FIXTURE-06 adds the static, read-only `grind explain -c fixtures` (and `-d`)
view of validated declarations, current roadmap requirements, saved PR-cycle
selection, and recorded workflow fixture evidence with explicit
historical/uncertain labels; it never reads private fixture storage, contacts a
provider, or authorizes cleanup or retry. Standalone operations use their own
repo-wide journal, lock, saved pins and version-3 provider receipts without
becoming an input to workflow CODE or VERIFY; a standalone instance is never an
implicit fresh VERIFY fixture, and a failed fixture operation remains preserved
for manual reconciliation rather than automatic cleanup or reuse. The reviewed
fixture subset is the restricted Compose/RustFS and `external` `s3-bucket` or
read-only `probe-only` declarations documented in
[configuration](CONFIGURATION.md#fixture-declarations-and-workflow-selection-fixture-02-through-fixture-06);
it requires a dedicated disposable borrowed endpoint for `s3-bucket`, native
workspace network connectivity for workloads, rootless Podman 4.9.3 with the
pinned RustFS image for owned fixtures, and still provides no general
sandbox/network isolation. Public capability is supported only after
independent verification, review, hosted CI and the qualified FIXTURE-06-C
merge; the external Quervant pilot has not been performed and S07/S08 remains
pending that qualified merge.
See the [fixture architecture](FIXTURE_ARCHITECTURE.md),
[diagnostics](DIAGNOSTICS.md#inspect-fixture-declarations-and-recorded-workflow-evidence)
and [configuration](CONFIGURATION.md#standalone-operator-fixture-commands-fixture-05-b).

This is the operator walkthrough for Codegrinder, a **pilot** that plans with
Codex, implements with Pi, validates, publishes a GitHub pull request, and
independently reviews it with Codex. It is **not yet validated for unattended
production use**. The instructions target a Linux shell and an existing,
writable GitHub repository. Set up and test on a disposable branch/repository
before running against valuable code.

**Path through the documentation:** [Installation](INSTALLATION.md) covers
`uv` and all external CLIs; [Configuration](CONFIGURATION.md) documents the
full TOML contract; [Troubleshooting](TROUBLESHOOTING.md) maps failures to
remedies; [Architecture](ARCHITECTURE.md) covers recovery and concurrency.

## 1. Install the required command-line programs

Codegrinder itself is a Python tool installed with `uv`, but it **does not
install** Git, GitHub CLI, Codex CLI, or Pi for you.

| CLI | Purpose | Official documentation |
| --- | --- | --- |
| `uv` | Install Python 3.14 and the isolated `grind` tool | [uv installation](https://docs.astral.sh/uv/getting-started/installation/), [tool management](https://docs.astral.sh/uv/guides/tools/) |
| `git` | Find the checkout, manage branches/worktrees, commit and push | [Git installation](https://git-scm.com/book/en/v2/Getting-Started-Installing-Git), [Git documentation](https://git-scm.com/docs) |
| `gh` | Create/query GitHub PRs and check merges/CI | [GitHub CLI](https://cli.github.com/manual/), [authentication](https://cli.github.com/manual/gh_auth_login) |
| `codex` | Read-only plan/review **and optional workspace-writing coding** | [Codex CLI](https://developers.openai.com/codex/cli/), [authentication](https://developers.openai.com/codex/auth/) |
| `pi` | Coding agent with structured JSON output | [Pi quickstart](https://docs.pi.dev/latest/quickstart), [CLI reference](https://docs.pi.dev/latest/cli), [providers](https://docs.pi.dev/latest/providers) |
| `grind` | Codegrinder's installed command | [Installation](INSTALLATION.md), [CLI/configuration](CONFIGURATION.md) |

Follow each upstream installation guide. For example, on a Linux host
that already has Git and GitHub CLI:

```bash
# Install uv using its official instructions first.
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

Use `uv tool update-shell` if the `grind`
executable is not on `PATH`, then open a new terminal.

## 2. Authenticate each remote service and verify the selected models

```bash
gh auth login
gh auth status

codex login
codex login status

pi --version
pi
```

Inside Pi, use `/login` to select a supported provider (or follow Pi's
[provider documentation](https://docs.pi.dev/latest/providers) for an API
key). Use `/model` to inspect the models available **to your account**;
exit the interactive session afterward. If using the default
`provider = "deepseek"`, configure its API key/credentials according to
your installed Pi version's provider documentation.

**Authentication is separate for `gh`, Codex, and Pi**; a ChatGPT login
does not automatically authenticate GitHub or a Pi API-key provider. Never
paste API keys into the roadmap, Git repository, `grind.toml`, a screenshot,
or diagnostic logs. Do not run `gh auth token` to troubleshoot basic setup.

Confirm that both Codex and Pi support the **exact model IDs** you intend
to configure. The shipped example values are defaults, not a guarantee that
those models exist or are available to your account. Codegrinder never
silently substitutes a different model.

Codegrinder preflight additionally invokes `codex login status`, a
read-only Codex model probe, and Pi's provider/model authentication and JSON
probe. Verify that your installed Pi distribution supports the specific
`pi auth check --provider ... --model ... --json` interface expected by
Codegrinder. A generic successful `pi` interactive login does **not**
guarantee this compatibility; see [Troubleshooting](TROUBLESHOOTING.md#pi-cli-compatibility-and-authentication).

## 3. Choose a writable target Git repository

Open a separate, already cloned repository (not necessarily the Codegrinder
source repository). It must have a configured `origin`, a valid baseline
branch (normally `main`), and GitHub access that permits creating PRs.

```bash
cd /path/to/your-target-repository
git rev-parse --show-toplevel
git remote -v
gh repo view --json nameWithOwner
git status --short
```

Do not proceed if you cannot identify the intended repository, if its
baseline is unavailable, or if `gh` cannot access it. Codegrinder creates
separate `prflow/<PR-ID>` branches and Git worktrees; it should not be
started against a repository with unexpected existing branches of those
names.

## 4. Create a narrow roadmap and a planning guide

Prepare two Markdown files **in your target repository**, and keep
both in source control. Read [Roadmaps](ROADMAP.md) for the full
convention: how a product-version roadmap is organized, how planned
PRs are identified, how statuses work, and how Codegrinder chooses
its next PR. The following single-PR exercise is intentionally small:

```bash
mkdir -p docs
cat > docs/ROADMAP.v2.md <<'EOF'
# First Codegrinder Roadmap

version: 2
roadmap-revision: v2
base-branch: main
command-timeout-seconds: 3600
merge-mode: manual
required-checks:
- REPLACE_WITH_REAL_GITHUB_CHECK_NAME

## PR-001: Add a repository introduction note

### Status
pending

### Goal
Add docs/CODEGRINDER_PILOT.md explaining the purpose of this repository and how a developer can navigate its existing documentation. Do not change executable code.

### Dependencies
- none

### Acceptance
- docs/CODEGRINDER_PILOT.md exists and has a meaningful introduction.
- The contents are supported by existing repository evidence.

### Allowed Paths
- docs/CODEGRINDER_PILOT.md

### Checks
- test -s docs/CODEGRINDER_PILOT.md
EOF
```

**Before execution**, replace `REPLACE_WITH_REAL_GITHUB_CHECK_NAME`
with the exact name of a **real, required CI check** that reports on PRs
in your target repository. The unmarked `Checks` shell command in this example is mandatory for both the coding agent's completion and the independent orchestrator `VERIFY` stage. The agent fixes ordinary failures and insufficient coverage inside the same invocation before handing off. `required-checks` is a **GitHub check name**, not a shell command.
The example does not create a GitHub Actions workflow. If the repository
doesn't have the required CI, configure one first or choose another repository
for the pilot. Do **not** put a fabricated name or weaken an existing gate
merely to pass the workflow.

Codegrinder ships a generic
[PR planning authoring guide](../src/codegrinder/prompts/pr_planning_authoring_guide.md).
You do not need to create a guide from scratch. The next step, `grind init`,
copies the guide into `.codegrinder/prompts/pr_planning_authoring_guide.md`,
where you can adapt it to the repository's actual architecture, conventions,
test policy and acceptance gates. Existing customized guides are preserved.
See [authoring guide lookup](CONFIGURATION.md#authoring-guide-lookup)
for automatic selection, cumulative mode and optional explicit overrides.

### Optional: add host-only qualification

For a PR that needs a local service, installed agent CLI, device, or
benchmark host unavailable inside the coding sandbox, put the exact
approved command in the roadmap's existing Checks list:

```markdown
### Checks
- uv run --no-sync pytest
- host-only: bash scripts/qualify-integration.sh
- git diff --check
```

These are illustrative commands: use your project's actual test suite
and qualification script. The script may be a deliverable of the same
PR. Include its implementation and tests in Allowed Paths and describe
the required real cases and host prerequisites in Acceptance.

The coding agent implements the script and completes its own checks.
It reports the host-only gate as pending, not passed. Codegrinder then
runs the entire ordered list in the managed worktree during VERIFY.
A failed or unavailable gate prevents publication; a passing coding
report or GitHub CI run cannot replace it. Do not ask agents to change
sandbox permissions or execute a new host command that the roadmap does
not authorize.

For an existing Workflow, first read the
[future-check amendment procedure](ROADMAP.md#add-future-qualification-checks-between-pr-cycles).
If initial planning already stopped without implementation, use the
[blocked initial PLAN qualification amendment](ROADMAP.md#add-qualification-checks-after-a-blocked-initial-plan).
Do not manually edit the current PR's pinned checks or apply the change in a
Codegrinder-managed worktree. See also the
[host prerequisites](INSTALLATION.md#host-only-qualification-prerequisites).

**Baseline visibility:** Codegrinder creates its PR worktree from
`origin/main` (or the roadmap's configured base branch), not from
uncommitted files in your current checkout. Review and commit the relevant
roadmap and relevant repository documentation to the intended
baseline through your normal Git/PR process **before starting** if the
agent needs to read them as files. The orchestrator reads the roadmap and
effective guide from its selected sources, but those files do not automatically
appear in a separate worktree unless present in the Git baseline. You
may keep the local `grind.toml` untracked if you prefer; never put secrets
in it.

## 5. Initialize Codegrinder, configure `grind.toml`, and inspect before running

From the target repository's working directory:

```bash
grind init
```

Alternatively, use `grind init --dir /path/to/project` from another
directory, then change into the initialized project before configuring or
running it. Initialization works offline even without a Git repository
or authenticated external CLIs. It creates missing files only; it does
not overwrite your existing configuration, customized guide, or prompt templates.

The current package creates:

```text
grind.toml
.codegrinder/prompts/pr_planning_authoring_guide.md
.codegrinder/prompts/plan/general.prompt.txt
.codegrinder/prompts/plan/replan/general.prompt.txt
.codegrinder/prompts/review/general.prompt.txt
.codegrinder/prompts/blocker/general.prompt.txt
```

Future versions can supply more templates. Initialization preserves the
packaged relative paths and filenames. Repeating `grind init` after an
upgrade copies missing guide and template files while retaining existing
local copies unchanged. The command reports CREATED, COPIED, or PRESERVED.

Keep `.codegrinder/` in source control; it contains project-specific prompt
templates and the authoring guide, not runtime state. After configuring and
reviewing the nonsecret inputs, stage them with `git add grind.toml .codegrinder/`
and commit them alongside your roadmap. Remove any obsolete blanket
`.codegrinder/` exclusion in your project's ignore rules. Never put
credentials in committed configuration or prompts; generated plans, logs
and workflow checkpoints belong in the external state directory.

Edit the generated `grind.toml` and uncomment the roadmap path table.
The guide is discovered automatically; no guide path is required:

```toml
[plan.roadmap]
path = "docs/ROADMAP.v2.md"

```

Leave the other generated defaults in place, or customize the agent models,
attempt limits, logging and authentication settings. Review the seeded
`.codegrinder/prompts/plan/general.prompt.txt`,
`.codegrinder/prompts/plan/replan/general.prompt.txt`,
`.codegrinder/prompts/review/general.prompt.txt` and
`.codegrinder/prompts/blocker/general.prompt.txt` and adapt their supplemental
instructions to this project. Each local copy takes precedence over its
packaged counterpart, including in cumulative lookup mode.
An existing configuration is never rewritten by initialization; if it
selects another `[prompts].directory`, adjust that setting deliberately.

```bash
grind explain
```

**Adjust the model IDs/provider to versions verified in step 2**, and
confirm the roadmap paths and state-file location in `grind explain`.
Use `grind explain -c prompts -d` for authoring-guide sources, lookup mode,
ordered roots, supported file structure and effective template selection
per step/state. Use `grind explain -c config -d` to inspect routing and
model settings, and `grind explain -c state -d` to inspect saved artifacts. Optional
project templates live in `.codegrinder/prompts/` under the invocation CWD
by default; see [Configuration](CONFIGURATION.md#supplemental-prompt-templates)
for overrides, workflow-state fallback and cumulative lookup. Duplicate
filenames always select the highest-priority applicable copy. Optional
`<#` ... `#>` template headers can contain comments and `prompt-order`
processing instructions. After lookup, selected templates are stably
sorted by that integer (default `0`) regardless of their root; only
bodies are rendered. `grind explain -c prompts` shows the resulting order. See
[optional template headers](CONFIGURATION.md#optional-template-headers-and-aggregation-order).
The `grind.toml` path values resolve relative to the **current working
directory**, not the TOML file location; `-r` and `-g` override only their
matching TOML entries. Codegrinder can read configuration from
`grind --conf /path/to/config.toml explain` as well.

For all diagnostic categories and the `--all` / `--details` options, see
[Diagnostics](DIAGNOSTICS.md).

`grind explain` is offline/read-only; it does **not** test credentials,
verify model access, create a PR, or prove GitHub CI readiness.

### Optional: use Codex for later coding attempts

The default `[steps.code]` table uses Pi for every coding attempt.
To switch to Codex starting with **coding attempt 2** (one-based),
append this **complete** override immediately below the
`[steps.code]` table in the TOML example above:

```toml
[[steps.code.overrides]]
from_attempt = 2
adapter = "codex"
model = "gpt-6-sol"
reasoning_effort = "high"
```

Attempt 1 is the initial `CODE`; attempt 2 is the first
`CODE_FIXUP` (if a correction is needed). `max_attempts = 3`
still permits at most three coding invocations, regardless of agent.
Codex coding uses a worktree-writing adapter and requires its own
authenticated CLI. For multiple thresholds, preflight/recovery rules,
and invalid configurations, read the
[attempt routing reference](CONFIGURATION.md#attempt-routing-choose-an-agent-by-attempt-number).

## 6. Run or resume the next PR Cycle

`grind run` starts or resumes the **next unfinished PR Cycle in roadmap
order**. It does **not** always start with the first PR. On a brand-new
Workflow, the first PR is next; after earlier PRs have been completed
and their GitHub merges verified, the next unfinished PR is selected.
If a PR Cycle was interrupted, Codegrinder first reconciles its
persisted execution state and resumes it when safe. Dependencies
must be satisfied. A single invocation can process **multiple PRs
sequentially**, never in parallel.

For each selected PR Cycle, Codegrinder invokes the configured agent
preflights, plans or resumes the PR, runs the selected coding adapter
(Pi or Codex), verifies the changed-file scope and required local
checks, publishes the branch and GitHub PR, and performs an
independent review. Negative review findings can trigger bounded
Correction Cycles. The merge policy is separate from those steps.

Planning, corrective planning, review and blocker investigation include
built-in few-shot examples of valid structured responses for each
outcome. They demonstrate when the agent should continue, propose fixes,
or defer to an operator. These fictional examples are included even
when you customize the supplemental prompts; they do not change the
actual PR scope, acceptance criteria, or merge gates.

### Optional early feedback for a repeatable host-only probe

Regular workflows need no KVM setup. When a probe can safely run on a
copy of the selected files in a disposable offline VM, you can enable
earlier feedback for the current PR. From the original checkout, use
the same configuration options that you normally use.

```bash
grind explain -c coding-host-check -d
grind run --coding-host-checks
```

Review the proposed checks, source directories, public image pins and
authorization for missing host prerequisites. Decline if the scope is
wrong. The flag without a policy requires this review at startup.
For an unattended invocation, use a reviewed
[external policy](CODING_HOST_CHECKS.md#authorize-one-pr).

If preparation needs administrator authentication, the workflow exits
before recovery or agent work. Run `grind setup --coding-host-check` in
a terminal as your usual user. Check the result with
`grind explain -c coding-host-check` and retry the original command.
Only the separate setup command can ask for a sudo password.

After interrupting VERIFY, wait for the runner to exit. For
`RECOVERY_PENDING`, use normal `grind run` with the desired option and
your original configuration. For a saved stop that specifically requests
`grind resume`, add `--coding-host-checks` to that command instead.
No change to the roadmap or saved state is needed. The guest provides
early feedback. The full VERIFY still runs on the host.

### Automatic merging: `merge-mode: auto`

To enable unattended **merge requests**, select effective mode `auto`. The roadmap default can be:

```yaml
merge-mode: auto
```

The example roadmap uses `merge-mode: manual` for safety. Rather than changing it, set optional `[workflow].merge_mode = "auto"` in `grind.toml` (a `[workflow]` table with `merge_mode = "auto"`), or use `grind run --merge-mode auto` for a single invocation. CLI overrides TOML; TOML overrides the roadmap.

Then start or resume the Workflow:

```bash
grind explain  # Check paths and saved state; does not execute agents
grind run
```

In automatic mode, after the independent review accepts the PR and
all roadmap-required GitHub CI checks pass, Codegrinder prefers a
**direct squash merge** guarded by the reviewed HEAD. When additional GitHub
requirements remain pending, it can request GitHub auto-merge if enabled;
otherwise it waits. GitHub still enforces branch protection and required
approvals. The merge request is **not proof** that GitHub merged the PR.

Codegrinder remains in `WAIT_MERGE` until GitHub confirms the
expected PR is actually `MERGED` on the expected base branch. Only
then does the PR become `DONE` and Codegrinder advance to the
**next unfinished PR**, repeating until the roadmap completes
or a safety condition stops execution.

**Prerequisites:** Squash merging must be enabled, and the runner must have
permission to merge. GitHub auto-merge is optional. Codegrinder checks live
merge settings before issuing a request. It does not bypass approvals,
resolve conflicts or force an immediate merge. For a recoverable merge
request failure, correct the reported problem and run the same
`grind run` command again; the existing review, checks and HEAD are
reconciled before further work.

### Manual merging: `merge-mode: manual`

To require an operator to make the merge decision, select effective mode `manual`. The roadmap default can be:

```yaml
merge-mode: manual
```

**This is the mode used by the step 4 example roadmap.** Invoke the
same command:

```bash
grind run
```

Codegrinder performs the same planning, coding, independent verification,
publication and independent review, but **does not request a
merge**. It enters `WAIT_MERGE` and waits for the operator to
merge the PR on GitHub.

From a separate terminal or GitHub UI, inspect the published PR
and its checks:

```bash
gh pr list
gh pr view <PR_NUMBER>
gh pr checks <PR_NUMBER>
```

After reviewing the diff, CI and any required approvals, **you**
perform the merge in the GitHub UI or use the GitHub CLI:

```bash
gh pr merge <PR_NUMBER>
```

The CLI may ask you to choose the allowed merge method. Codegrinder
does not select that method in manual mode. Once GitHub confirms
the merge, the still-running `grind run` invocation marks the PR
`DONE` and advances to the next unfinished PR, if one exists.

### Shared controls, waiting, and recovery

Use `grind run --merge-mode manual` or `grind run --merge-mode auto` to override TOML and the roadmap for that invocation. `grind explain --merge-mode auto -c config` previews the effective value and its source. `grind run --pr PR-002 --merge-mode manual` selects only PR-002 with the override, subject to dependency and recovery checks.

In either merge mode, `grind run` retains its Workflow lock while
waiting in `WAIT_MERGE`. A concurrent invocation using the same
Workflow state stops with `ANOTHER_RUNNER_ACTIVE`. Do not start a
second runner to make Codegrinder move forward.

The roadmap execution definition remains pinned. Stop the runner before editing TOML, updating the selected authoring guide or changing merge policy, then run or resume with the desired settings. Model, adapter, reasoning effort, routing and valid guide changes apply to future attempts; consumed attempts, frozen plans and historical evidence are preserved. No old TOML is required. Manual mode does not cancel an existing GitHub auto-merge request; explicitly disable it with `gh pr merge PR_NUMBER --disable-auto` if needed. See [configuration changes](CONFIGURATION.md#change-configuration-during-a-workflow). You may update a PR's optional Status annotation between invocations.
Marking it blocked, failed or stopped holds execution without changing the
saved checkpoint; completion labels still require a verified merge.
Run `grind explain -c roadmap -d` to inspect declared statuses, saved stages and effective
offline statuses. Codegrinder does not rewrite the roadmap. See the
[roadmap status contract](ROADMAP.md#annotate-pr-progress-with-a-status).
If execution stops or the terminal is interrupted, read the **Recovery** section
printed by the CLI. If the terminal is gone, run plain `grind explain` from the
same checkout: the recovery section appears at the top without additional flags.
It identifies the affected PR, the next action, and the command to use when one
is supported. Use `grind explain -c state -d` for evidence and diagnostics.
Ordinary interruptions generally use `grind run`; deliberate planning or review/CI
stops may require a specific `grind resume` command. The CLI also explains a
mismatched invocation. There is no need to memorize the distinction.
Preserve original input overrides; the displayed command includes those supplied
to the current invocation. For planning stops, create the suggested correction.md
file (or use your own path). Recommendations are not permission to bypass live
reconciliation or a runner lock. Never delete `state.json`, attempt journals or
`runner.lock` to bypass recovery. See [Troubleshooting](TROUBLESHOOTING.md#which-command-should-i-use).

## Optional: select one PR or request a controlled fresh plan

Normal `grind run` reconciles interrupted attempts and processes the roadmap
in dependency order. To run only a particular PR, supply its **exact**
roadmap ID:

```bash
grind run --pr PR-001
```

A roadmap PR ID cannot contain spaces (`"PR 15"` is invalid). If an
unfinished PR or interrupted attempt is present, this selection may stop
with `RECOVERY_REQUIRED` or `PR_SELECTION_CONFLICT`. You can resume
the old workflow with normal `grind run`, or **request** fresh planning
for the explicitly selected PR:

```bash
grind run --pr PR-001 --force
# Equivalent:
grind run --pr PR-001 -f
```

Force never means an unconditional retry. It refuses active or unknown
previous worker processes, missing recovery evidence, conflicting remote
PRs, unmerged dependencies and other unsafe states. If accepted, it
preserves the old worktree, artifacts and execution journal, and creates
a uniquely named branch/worktree for a new PLAN. Inspect the prior PR
and review any superseded code manually. `grind explain -c state -d` reports the latest saved
override but cannot itself verify whether force is safe.

See [Architecture](ARCHITECTURE.md#explicit-pr-selection-and-controlled-forced-planning)
for the full decision table.

## 7. Find artifacts and decide what to do next

`grind explain -c state` prints the workflow state path and top-level layout.
Add `-d` for the managed directory inventory, attempt metadata and saved
prompt/manifest paths. By default, checkpoint
data live under `~/.local/state/codegrinder/<workflow-id>/` (or
`$XDG_STATE_HOME/codegrinder/<workflow-id>/`). Plans, reports, review
JSON, logs, and attempt journals are stored outside the target checkout.
The current stage and step result distinguish negative review verdicts
(`SUCCEEDED / NEGATIVE`) from genuine execution errors (`FAILED` with
a category and error code).

If the first run stops, consult [Troubleshooting](TROUBLESHOOTING.md)
before modifying workflow files or replaying a stage. Codegrinder may
require manual reconciliation to prevent duplicate Git and agent actions.

## Continue after a planner asks for your input

Codegrinder first attempts automatic read-only blocker handling. By default,
the handler inherits the planning configuration. If it proposes a compatible
mitigation, planning resumes automatically; if it reports `OPERATOR_REQUIRED`,
read the indicated private decision artifact and supply the missing instructions.

If Codegrinder reports `PLANNING_BLOCKED`, do not delete its saved state or
start a competing PR. After resolving the question, use
`grind resume --pr PR_ID --prompt-file correction.md` (or `--prompt` for
short instructions). If the blocker requires expanding the allowed paths,
merge a separate roadmap correction, pull it into the original checkout
and run `grind resume` without a correction file. Codegrinder selects the
unique eligible stopped PR; specify `--pr PR_ID` if selection is ambiguous.
It validates the amendment against the previous definition. If the initial
planner asks to split an oversized, unpublished PR instead, review and merge
the new roadmap and use `grind resume --pr PR_ID --decomposition-file decomposition.json`.
The [decomposition policy](ROADMAP.md#decompose-a-blocked-initial-plan)
explains the approval format and safe worktree refresh.
The command continues the same PR and retains all verification and review gates. Follow the [workaround guide](TROUBLESHOOTING.md#workarounds-continue-after-a-planning-blocker)
for examples and the difference from ordinary recovery and force.


## Wait for a coding provider outage

Codex and Pi support orchestrator-managed model preflight backoff at every
agent stage; Pi additionally supports backoff after an admitted coding failure.
After a recognized transient failure or model probe timeout, Codegrinder uses
bounded no-tools availability probes with exponential delays for up to one hour
by default. Failed preflights do not consume an agent attempt. Partial coding work
and the original PR are preserved. A restart with plain `grind run` resumes
the saved wait; after recorded exhaustion the next run starts a new window.
See [configuration](CONFIGURATION.md#coding-provider-outage-backoff)
and [provider outage recovery](TROUBLESHOOTING.md#recover-from-a-coding-provider-outage).

## Recover a failed coding attempt

If Pi exhausted its retries or the coding agent returned an empty report,
leave the PR and worktree as they are. Restore service availability if
necessary. From the original checkout, with the same configured roadmap,
run the following commands.

```bash
grind explain
grind run
```

Look for `CODING_RECOVERY_PENDING`. If you previously used `--guide`,
keep the original file available. The CLI can [verify and reuse it](CONFIGURATION.md#reusing-a-guide-on-restart)
without the flag. With partial edits, the planner reviews the existing work
before coding continues. Otherwise coding retries the approved plan.
See [recovery checks](TROUBLESHOOTING.md#recover-a-failed-coding-attempt)
for supported failures and what to do if verification refuses to continue.

## Recover a rejected structured agent response

Planning, corrective planning, review and blocker handling use structured
responses. An invalid response is an execution failure, not a functional
verdict: it cannot authorize coding, publication or merge. Codegrinder can
retry the same read-only stage up to two times after the initial protocol
failure, preserving each attempt's artifacts and passing safe diagnostic
feedback to the next invocation. Each fresh invocation consumes its normal
agent-attempt budget; no additional correction cycle is allocated.

If an earlier release stopped at a recoverable structured-output error,
upgrade Codegrinder and run the normal command again using the same checkout,
roadmap, authoring guide and options. For example:

```bash
grind run --conf out/grind.toml --merge-mode auto
```

The original failed result, prompt and response remain unchanged. Recovery
requires the runner lock, exited worker, intact attempt and prompt evidence,
unchanged worktree and (when published) matching remote PR identity. A
changed candidate, unproven response, exhausted retry or agent budget, or
different failure class is not permission to retry. Inspect
`grind explain -c state -d` with your original options for the next action.

## Resume a stopped review or hosted CI gate

After publication, hosted CI runs on GitHub while Codegrinder independently reviews the same commit. `REVIEW` does not wait for hosted checks. Once review returns, Codegrinder enters `WAIT_CI` to reconcile the two results: a passing review waits for pending checks, and a rejected review collects available failed-job diagnostics before best-effort cancellation of obsolete runs and a single `REPLAN`. CI-only actionable errors also enter corrective planning. A pending CI check is not a request for you to merge; wait until `WAIT_MERGE`, where both gates have passed and the effective merge policy applies. Do not manually merge or enable external auto-merge earlier. If diagnostics cannot be gathered or cancellation cannot be verified, the rejection still leads to planning with the available evidence and explicit limitations. A review STOP means an indispensable operator decision or unresolved prerequisite prevents a safe corrective plan. Repairable defects, even critical ones, must yield CHANGES_REQUIRED. For an eligible STOP, the shared read-only BLOCKER agent automatically investigates the exact published HEAD and review findings. It inherits the planning agent configuration unless `[steps.blocker]` is explicitly configured. MITIGATION_PROPOSED starts a fresh independent review of the same HEAD; OPERATOR_REQUIRED or a repeated STOP on that HEAD preserves the stop. No coding or merge is authorized by the handler. An unclassified required CI failure with no actionable evidence still requires investigation.

A passing independent review also enables automatic recovery of unexpected hosted workflow cancellations. Codegrinder verifies that the run belongs exclusively to the published PR and HEAD, identifies any newer run of the same workflow, and reruns a completed cancelled run only if it has no independently actionable failure. This includes a failed required aggregation job when the underlying workflow was cancelled. A newer or already-active run is observed rather than rerun. A genuine implementation/test failure still enters corrective planning, and a rejected review still cancels obsolete runs without retrying them.

The automatic budget is two rerun requests per published HEAD, separate from planning, coding and review attempts. A request is journaled before it is sent; a lost response or interruption cannot cause the same run attempt to be rerun twice by Codegrinder. Up to twelve polls of stale terminal check evidence are allowed while a retry or replacement propagates; ordinary pending checks retain the existing wait behavior. Read-only transient GitHub query errors receive bounded retries. The original review remains pinned, and merge requires fresh successful required checks. No new configuration is needed.

When a review STOP remains unresolved after automatic blocker handling (or was saved by an earlier version), inspect the private decision artifact printed by the handler, if present, and resolve the required operator input. An eligible review or CI stop can then be resumed from the same repository and roadmap with the effective guide and current valid TOML:

```bash
grind explain -c state -d
grind resume --pr PR_ID --ci
```

This explicitly restores `WAIT_CI`, not `PASS`. No state deletion, force selection or branch reset is necessary or allowed. If an attempt budget is exhausted, follow the separate budget-increase recovery hint. If required checks pass and a review PASS is already pinned, no second review runs. A legacy pre-review checkpoint or a recovered REVIEW_STOP still requires a fresh review. Actionable failure evidence is passed to the existing bounded correction cycle. A missing/tampered attempt, changed worktree or PR identity, held PR, or exhausted agent budget fails closed. If the runner is interrupted after admission, use `grind run` with the original inputs to continue the durable CI wait.


### Read review and CI findings in the execution log

When a review completes, Codegrinder prints a short INFO summary, for
example (timestamp and event metadata omitted):

```text
Found 2 issues to fix:
  - The write-once guard is missing from the authority update.
  - The regression test does not exercise concurrent writes.
```

A passing review reports `The review found no issues.`; STOP reports
the blocking reason, not a pass. Hosted CI uses a separate summary of
observed failed jobs or required checks, or confirms that all required
checks passed. Unavailable diagnostics or environment failures are
identified separately. Descriptions are normalized to one line and
limited to 80 characters including any trailing `...`. The full findings
and corrective plan remain in the state directory for investigation.
A legacy review without a structured findings list has no reported issue
count. Logging does not authorize a fix or a merge: the workflow still
requires replanning, verification, review and CI as applicable.

### Continue an exhausted attempt budget

If Codegrinder stops at `MAX_ATTEMPTS_REACHED`, consult the printed **Recovery** section or plain `grind explain`. For a supported checkpoint the CLI supplies the minimum required `max_attempts` increases and an executable command such as `grind run --pr D04-B --merge-mode auto`. Edit the existing TOML step table(s) and run the displayed command. Other valid operational changes are permitted at the same time. Do not reset state, use `--force`, or repeat an already completed review. A genuine planning or review STOP is a separate condition and may still require the appropriate `grind resume` mode.

<a id="correct-an-unclassified-verification-failure"></a>
## Correct a diagnosed verification failure

For a timed-out check, preserve the worktree and inspect
`grind explain -c state -d`. Follow the
[verification timeout procedure](TROUBLESHOOTING.md#retry-an-incomplete-verification-check)
before retrying with ordinary `grind run` and your original options.

Eligible failures go to the read-only BLOCKER agent automatically. If
`grind explain` recommends investigating a saved `VERIFY_ENVIRONMENT_FAILURE`,
use the original checkout and options. No correction file is needed.

```bash
grind resume --pr PR_ID --conf out/grind.toml
```

The handler inspects retained evidence for both unmarked and host-only
checks. A proposal goes to independent REPLAN. If the handler defers,
read the decision and the private check metadata and stdout/stderr paths.
For an actual host prerequisite, restore the authorized environment and
use ordinary run. For a
diagnosed implementation defect (including a check that misclassified
its own defect as environmental), create a UTF-8 correction file with
the evidence and requested in-scope repair, then run from the original
checkout:

```bash
grind resume --prompt-file correction.md
```

Preserve the original `--conf`, roadmap and guide options. The unique
eligible stopped PR is inferred; `--pr` disambiguates if necessary.
The recorded exit must be an ordinary nonzero status (1–123). This
explicitly admits a new REPLAN, not a passed VERIFY or a reclassified
failure. Fresh coding, all mandatory checks, publication and independent
review still apply.
After the resumed PR merges, ordinary `grind run` continues the roadmap.
For eligibility and restart details see
[Troubleshooting](TROUBLESHOOTING.md#correct-an-unclassified-verification-failure).

## Correct a terminal coding failure

If `grind explain` reports `CODING_OPERATOR_CORRECTION_REQUIRED`, inspect the
original terminal failure and prepare a legitimate revised planning correction.
Use `grind resume --pr PR_ID --prompt-file correction.md` with the original
checkout, roadmap, guide and any necessary CLI options. This preserves the
existing PR and failed attempt while requiring a fresh REPLAN; it does not
retry the rejected request or select a fallback provider. Current validated
TOML settings apply to future attempts only. See
[the recovery guide](TROUBLESHOOTING.md#recover-a-terminal-coding-turn-with-corrected-planning-instructions).

## Diagnose a failed coding attempt

Run `grind diagnose --pr PR_ID` with the original configuration and roadmap.
It emits a local JSON report for the latest failed coding attempt (or use
`--attempt ATTEMPT_ID`), including historical adapter identity, retained
artifact locations and any recognized explicit provider notice. For a
recognized notice only, it requests a bounded advisory explanation through
the historical supported adapter (including Codex and Pi), with
its original provider, model and reasoning effort and non-operational
evidence metadata. The provider assessment includes a structured summary and
findings array with evidence references and explicit uncertainty.
Use `--local-only` to skip that call. Optional diagnostic-only overrides
are `--adapter`, `--provider`, `--model` and `--reasoning-effort`
(alias `--reasoning_effort`). Unspecified compatible fields inherit
the failed attempt's identity. See the troubleshooting guide for examples. It does not retry coding or
authorize recovery. See
[diagnose a failed coding invocation](TROUBLESHOOTING.md#diagnose-a-failed-coding-invocation).

## Verification check reports

For journaled VERIFY checks, Codegrinder supplies a private per-check output
directory through `CODEGRINDER_CHECK_ARTIFACT_DIR` under local state. Use
the [optional check-result protocol](CONFIGURATION.md#check-artifacts-and-result-protocol)
in check scripts to distinguish completed test failures from environment
problems. An eligible unclassified failure may trigger a bounded automatic
BLOCKER investigation; no mitigation can skip independent verification.
