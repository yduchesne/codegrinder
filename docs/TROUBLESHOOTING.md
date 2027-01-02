# Troubleshooting Codegrinder

Use this guide when `grind` cannot start, an agent cannot authenticate,
the workflow produces a negative verdict, or crash recovery stops. Start
with `grind explain` **from the target Git checkout**; it reads saved
configuration/checkpoints without contacting GitHub or executing agents.
For a complete initial setup, see [Getting started](GETTING_STARTED.md).
Use `grind explain -c config -d`, `-c roadmap -d`, `-c prompts -d`, or
`-c state -d` to focus investigation, or `grind explain -a -d` for a
complete local report. See [Diagnostics](DIAGNOSTICS.md).

> **Safety first:** Codegrinder is an integration pilot, not a
> production-validated unattended runner. Do not delete the state directory,
> attempt journals, agent artifacts, or a Git lock to force a retry. Do not
> paste credentials, raw agent output, private prompts, or full logs into
> public bug reports.

## Quick diagnostic sequence

Read the **Recovery** section printed after a stop, invalid workflow command or interruption. If the terminal was closed, run plain `grind explain` first; recovery appears at the top of the overview. Follow its next action and recommended command, or the manual-reconciliation indication if no automatic execution is safe. The `state` and `roadmap` diagnostic views also surface this guidance. You do not need to remember the internal stage names or command decision matrix.

```bash
# Run these inside the repository the workflow is meant to modify.
git rev-parse --show-toplevel
git remote -v
git status --short

grind --help
grind explain

gh auth status
codex login status

command -v uv
command -v git
command -v gh
command -v codex
command -v pi
```

If a command is absent from `PATH`, install the matching CLI and open a
new terminal. Do **not** run a second `grind run` while another instance
is working on the same repository/roadmap. See
[Installation](INSTALLATION.md#external-cli-installation-and-authentication)
for upstream references and compatible setup procedures.

## Installation and configuration errors

| Error or symptom | Meaning | Safe response |
| --- | --- | --- |
| `grind: command not found` | Tool executable not on `PATH` or `uv tool install` not completed | Run `uv tool list`, `uv tool dir --bin`, and `uv tool update-shell`; restart the shell and use [uv's tool documentation](https://docs.astral.sh/uv/guides/tools/) |
| `ROADMAP_UNSPECIFIED` | No roadmap TOML path or CLI override was supplied | Configure `[plan.roadmap].path` or use `grind run -r ...` |
| `ROADMAP_MISSING` | Resolved roadmap path does not exist | Check `pwd`; relative paths resolve against the **working directory**, not the TOML file |
| `GUIDE_MISSING`, `GUIDE_INVALID`, `GUIDE_EMPTY`, `GUIDE_TOO_LARGE` | No usable guide or an explicitly selected/automatic candidate is invalid | Inspect `grind explain`; correct the selected file or root, or restore the installed package guide. See [authoring guide lookup](CONFIGURATION.md#authoring-guide-lookup) |
| `CONFIG_...` / invalid TOML or unknown keys | Configuration does not satisfy strict schema | Compare with [configuration reference](CONFIGURATION.md) and `grind.toml.example`; correct typos, then rerun `grind explain` |
| `ROUTING_EFFORT_UNSUPPORTED` | An effort value is invalid for the selected adapter | The error lists supported values: Codex `low/medium/high/xhigh`; Pi `off/minimal/low/medium/high/xhigh/max`. `extra-high` is **not** an alias for `xhigh` |
| `ROUTING_FIELDS_INVALID` for `provider` | `provider` was supplied for Codex or omitted for Pi in a complete override | `provider` is Pi-only. Remove it for Codex; specify a real provider for Pi |
| `ROUTING_UNKNOWN_FIELDS`, `ROUTING_FIELDS_INVALID` | Unrecognized TOML field or incomplete attempt override | See [Attempt Routing](CONFIGURATION.md#attempt-routing-choose-an-agent-by-attempt-number); every override must specify the full adapter/model/effort, plus provider for Pi |
| `ROUTING_THRESHOLD_INVALID`, `ROUTING_THRESHOLDS_NOT_INCREASING` | A `from_attempt` is not a positive integer, exceeds `max_attempts`, or rules are not strictly ordered | Use **one-based** thresholds between 1 and `max_attempts`, increasing from top to bottom |
| `ROUTING_UNSUPPORTED_ADAPTER`, `ROUTING_EFFORT_UNSUPPORTED` | Invalid adapter for the step, or unsupported effort for selected harness | Codex supports plan/code/review/blocker, Pi supports code; Codex accepts low/medium/high/xhigh, Pi supports off through max |
| `ATTEMPT_ROUTING_CHANGED`, `RECOVERY_ROUTING_EVIDENCE_MISMATCH` | Saved selected-adapter identity or pinned schedule cannot be reconciled | Do not restart the attempt on another adapter; restore original config and investigate journal evidence |
| `CODEX_CODING_...` | Codex coding process, JSONL stream, terminal report, or timeout failed | Inspect restricted attempt artifacts, verify Codex version/model and recover safely; never regard exit code alone as successful coding |
| `ROADMAP_INVALID` | Roadmap syntax or required metadata/fields invalid | Run `grind explain` for the parsing error and source line; compare with [Roadmaps](ROADMAP.md) |
| `ROADMAP_PR_HELD` | The selected planned PR has a declared BLOCKED, FAILED or STOPPED status | Resolve the reason for the hold and update its Status before a new invocation; do not reset execution state |
| `ROADMAP_IN_PROGRESS_UNTRACKED`, `ROADMAP_STATUS_CONFLICT`, `ROADMAP_COMPLETION_CHECKPOINT_CONFLICT`, `ROADMAP_COMPLETION_UNVERIFIED` | Declared progress cannot be reconciled with saved execution or merge evidence | Inspect [roadmap status rules](ROADMAP.md#annotate-pr-progress-with-a-status), saved state and actual GitHub PR; never bypass recovery |
| `ROADMAP_LEGACY_V1` | A v1 roadmap with Title-Case metadata was supplied | Convert to v2 with `scripts/migrate_roadmap_v1_to_v2.py` in a source checkout; do not edit a pinned in-progress roadmap |
| `ATTEMPT_LIMIT_HISTORY_INVALID`, `ATTEMPT_LIMIT_STEPS_CHANGED` | Saved budget history or phase topology is inconsistent | Inspect saved evidence; ordinary limit increases/decreases are allowed but do not reset counters |
| `REPO_INVALID` | Not in intended Git checkout / missing Git repository | Change into correct checkout and verify `git rev-parse --show-toplevel` |
| `ANOTHER_RUNNER_ACTIVE` | Nonblocking workflow lock is held | Do not remove lock; let the first runner finish, or inspect whether it has terminated and recover deliberately |
| `ROADMAP_CHANGED` | The pinned roadmap definition differs | Compare the current inputs with `grind explain -c roadmap -d` and follow the applicable [amendment procedure](ROADMAP.md#maintain-the-roadmap-throughout-the-product-version). Preserve the saved state. |
| `GUIDE_CHANGED`, `GUIDE_HISTORY_INVALID` | Saved implicit-reuse guide evidence is unsafe or inconsistent | Explicitly select the intended valid guide if omitted; reconcile corrupt saved evidence. Do not overwrite state. |
| `CONFIG_CHANGED`, `AGENT_CONFIG_CHANGED` (older releases) | Older Codegrinder pinned the TOML/agent configuration | Upgrade Codegrinder, edit the valid TOML as needed, and use the ordinary run or resume command. No state reset. |

`grind explain` can show `N/A` for missing optional paths; this does
not mean `grind run` will accept those paths. Similarly, a clean
`grind explain` is **not** a credential or connectivity test.

## Authentication and agent preflight errors

Codegrinder uses independent external agents; installing the Python
package never authenticates them.

| Error | Likely boundary | Diagnostic and corrective action |
| --- | --- | --- |
| `HARNESS_NOT_INSTALLED` | `codex` or `pi` binary missing | `command -v codex` / `command -v pi`, then follow official install guides |
| `AUTH_NOT_READY` | Agent's own auth probe reports unavailable credentials | For Codex run `codex login` and `codex login status`. For Pi, use interactive `pi` then `/login`, or configure the chosen provider's API key, as documented by Pi |
| `MODEL_PROBE_FAILED` | Model probe subprocess exited nonzero | Reproduce the model probe and inspect its exit status and private CLI diagnostics; the code alone does not establish an authentication or configuration failure |
| `MODEL_PROBE_UNVERIFIED` | Model response did not contain the required probe response | Inspect the actual response; do not infer an authentication failure |
| `MODEL_PROBE_INVALID_OUTPUT` | Model probe output was malformed or incompatible with the expected JSON/event protocol | Inspect Pi's installed version and JSONL output; this does not identify a credential or thinking-level error |
| `PI_PROBE_*` | Pi terminal evidence is missing, aborted, invalid, still retrying, or otherwise inconsistent | The suffix identifies the failed completion check; inspect the actual terminal events |
| `MODEL_THINKING_MISMATCH` | Pi reported a different effective thinking level | Check the reported level and the selected model's reasoning settings |
| `MODEL_SELECTION_MISMATCH` | Pi responded with a different provider/model than requested | Choose an **exact** available ID; Pi can resolve fuzzy names, but Codegrinder refuses substitutions |
| `PROVIDER_CREDIT_EXHAUSTED` | Explicit provider insufficient-balance response | Replenish credits, then repeat normal execution; no automatic backoff |
| `MODEL_PROBE_TIMEOUT` | Model probe timed out after the authentication check | Automatically wait for bounded backoff when enabled; inspect connectivity/provider availability and system load if exhausted; do not assume coding failed |
| `AUTHENTICATION_CHECK_TIMEOUT` | Authentication subprocess timed out before model probing | Inspect the CLI authentication command separately |
| `HARNESS_EXECUTION_FAILED` | Agent subprocess could not execute | Check executable permissions, working environment, and OS diagnostics |
| `PI_INVALID_JSONL`, `PI_INCOMPLETE`, `CODING_REPORT_...` | Agent returned malformed/incomplete terminal evidence | Inspect private attempt artifacts securely, check Pi distribution/version compatibility, and reconcile before retrying |
| `CODEX_INVALID_JSON`, `CODEX_MISSING_OUTPUT`, `PLAN_SCHEMA_INVALID`, `REVIEW_SCHEMA_INVALID`, `REVIEW_INCONSISTENT`, `BLOCKER_RESPONSE_INVALID` | Structured agent response invalid or absent | For a proven read-only attempt, Codegrinder retries the same stage at most twice. See structured-output recovery below; do not fabricate a plan or verdict. |

### Retry a failed, unlaunched adapter preflight

A failed model preflight before agent admission is distinct from a
failed coding or planning execution. A recognized transient failure, including
`MODEL_PROBE_TIMEOUT`, automatically enters the durable provider backoff
window at any agent stage when enabled. A non-transient failure or exhausted
window may still require operator action. If `grind explain -c state -d`
reports a preflight recovery candidate, correct the indicated problem
(for a protocol defect, upgrade Codegrinder), retain the pinned config,
roadmap, guide, worktree and state, and rerun `grind run` without
`--force`. The ordinary locked recovery path can restore the failed
agent stage, including legacy `STOPPED` checkpoints with
`ADAPTER_PREFLIGHT_FAILED`, only after verifying the matching failed
journal, absence of admission/launch, unchanged worktree baseline,
and applicable pinned plan/feedback. Previously completed planning
work is retained. Failed audit records and attempt counts are not reset.
A fresh attempt gets a fresh journal ID; it consumes an agent attempt
only if admitted. If the proof fails or the roadmap is on hold, execution
does not resume. `grind explain` reports only a candidate, not verified
recovery readiness. Never edit or delete the state to bypass a refusal.

### Pi CLI compatibility and authentication

**Important:** Codegrinder currently invokes `pi auth check --provider
<provider> --model <model> --json` during preflight. Verify that the Pi
**build you installed** actually implements these options using its own
`pi --help` or relevant command help. Pi's upstream interactive
`/login` procedure does not, by itself, establish support for
Codegrinder's noninteractive preflight command. If this command is
unsupported, expect a preflight stop: record the incompatibility and
resolve it in the adapter or choose a verified compatible Pi build,
**rather than disabling the preflight gate**.

After interactive authentication, check the model/provider IDs with
Pi's `/model` selector. For a DeepSeek API-key configuration, follow
the current [Pi provider guide](https://docs.pi.dev/latest/providers).
Pi completion requires a successful final root assistant message, a successful process exit, and a terminal `agent_settled`. Builds that omit the `aborted` field are supported when a preceding final `agent_end` explicitly reports `willRetry: false`. Explicit aborts, missing terminal evidence, invalid flags, and pending retries remain failures. Codegrinder uses LF-only JSONL framing. For other Pi invocation flags and JSONL event output, see the
[Pi CLI reference](https://docs.pi.dev/latest/cli) and
[JSON event documentation](https://docs.pi.dev/latest/json).

Codex's official [authentication guide](https://developers.openai.com/codex/auth/)
covers browser sign-in, API-key sign-in, and `codex login status`.
Codex planning/review requires read-only structured-output behavior
and the exact model selected in `grind.toml`.

## Negative verdict is not an execution error

These must not be conflated:

| Saved result | What it means | Next action |
| --- | --- | --- |
| `SUCCEEDED / NEGATIVE / CHANGES_REQUIRED` | Independent review successfully identified actionable defects | Codegrinder persists review findings and enters `REPLAN` |
| `SUCCEEDED / NEGATIVE / CHECKS_FAILED` | A check ran and recognizable test/linter evidence rejected the implementation | Corrective plan, then coding fixup, subject to fixup budget |
| `SUCCEEDED / BLOCKED / BLOCKED` | Planner successfully returned a blocker | Resolve missing/conflicting evidence before another run |
| `SUCCEEDED / BLOCKED / STOP` | Reviewer produced a valid stop assessment | Operator investigation; no automatic coding |
| `SUCCEEDED / BLOCKED / REQUIRED_CI_FAILED` | GitHub reported a failed or canceled required check | Inspect that check on GitHub; its verdict alone does not prove source or environment failure |
| `FAILED` with category `ENVIRONMENT` | Command unavailable, disk full, timeout, permissions, etc. | Repair environment, then follow recovery procedure |
| `FAILED` with category `PROTOCOL` | Untrusted/invalid response or ambiguous check | Investigate contract and evidence; do not let coding guess |
| `INTERRUPTED` | No reliable functional outcome established | Recovery checks determine whether safe to continue |

The workflow itself may stop with CLI exit code **2** for either a
controlled blocking verdict or an execution error. Inspect
`grind explain -c state -d` and the persisted structured step result to distinguish
the two; exit code alone is not the step-outcome taxonomy.

## Verification and GitHub PR issues

### Recover a failed coding attempt

Run `grind explain` in the original checkout. If it shows
`CODING_RECOVERY_PENDING` or `PROVIDER_CREDIT_EXHAUSTED`, restore provider availability or balance if necessary and
run `grind run`. Keep the existing state, worktree, PR and original guide
file. With the roadmap configured in `grind.toml`, no other arguments are
needed when the [saved guide can be verified](CONFIGURATION.md#reusing-a-guide-on-restart).
Use the same `--conf` or `--roadmap` if needed to select that workflow.

This applies to a recorded failed `CODE` or `CODE_FIXUP` in `STOPPED` with
one of these outcomes.

| Saved error | What happened |
| --- | --- |
| `PROVIDER_CREDIT_EXHAUSTED` | Pi received a recognized explicit insufficient-balance response; replenish credits before restarting. |
| `PI_INCOMPLETE: RETRY_FAILED` | Pi ended its retry sequence unsuccessfully. Raw provider details stay in private artifacts. |
| `PI_INCOMPLETE: RETRY_OR_RUN_PENDING` | Older versions also reported exhausted retries this way. Codegrinder must establish that the process exited. |
| `CODING_REPORT_EMPTY` from Pi or `CODEX_CODING_REPORT_MISSING` from Codex | The agent did not return a usable final report. Local edits may still exist. |
| `PI_TIMEOUT` or `CODEX_CODING_TIMEOUT` | The local coding deadline expired. The agent may have left partial implementation edits. |

Under the runner lock, Codegrinder verifies the failed attempt, process
exit, recorded agent identity, prompt, plan, feedback, branch, HEAD,
permitted paths and any existing open PR. If the worktree matches the
attempt's original snapshot, the next coding attempt uses the same plan.
If it differs only within scope, Codegrinder preserves the edits and
starts one `REPLAN` cycle against them before `CODE_FIXUP`. Both paths
require a new coding report, verification, review and the usual merge gates.

Each new agent invocation consumes its ordinary attempt budget. Existing
attempt-based routing still applies. If a budget is exhausted, increase
the affected step's `max_attempts` within the supported limits and run again.
A repeated coding failure stops for another operator restart. There is no
automatic provider switch based on the error.

#### Resume after provider credit exhaustion

An explicit Pi/DeepSeek HTTP 402 response with the
`insufficient_balance_error` identifier and matching insufficient-balance
message is `PROVIDER_CREDIT_EXHAUSTED`, an environmental failure, not a
transient provider outage or a rejected implementation. It stops without
automatic backoff, provider substitution or a corrective prompt. A
preflight credit failure also stops without consuming an agent attempt.

Replenish the provider account and resume with the original checkout,
configuration, roadmap, worktree and state:

```bash
grind run --conf out/grind.toml
```

Use the configuration file appropriate to your workflow; no
`grind resume`, prompt, `--force`, or state edits are required. An older
`PI_INCOMPLETE: ASSISTANT_NOT_SUCCESSFUL` checkpoint without classified
provider metadata may report `PI_TERMINAL_EVIDENCE_REQUIRED`. Run
`grind diagnose --pr PR_ID --local-only` (with the original configuration)
to inspect the retained terminal evidence. If diagnostics report
`PROVIDER_CREDIT_EXHAUSTED`, replenish and run as above.

Under the runner lock, recovery checks the original failed journal and
historical agent identity, process exit, pinned inputs and worktree/PR
identity as usual. It reparses the attempt-specific private Pi stdout
through the root completion contract, requiring the same terminal failure
and explicit recognized provider error. This does not execute the transcript
or contact the provider. Historical transcripts were not originally pinned;
the admitted recovery receipt records the observed transcript digest and
size, revalidated if recovery itself is interrupted. Old journals remain
unchanged. Missing, malformed, contradictory, unrecognized, or non-root
terminal evidence cannot authorize credit recovery. Other provider
restrictions remain subject to the existing safeguards. A new attempt still
requires ordinary budget and qualification gates.

#### Resume after a coding deadline expires

CODE and CODE_FIXUP default to a four-hour (14,400-second) deadline for
either coding adapter. Older checkpoints may have used the roadmap's
command timeout; no historic attempt is reclassified or rewritten.
A local timeout is not evidence of a transient provider outage and does
not start provider backoff. Check the retained failure using
`grind diagnose --pr PR_ID --local-only`. If a longer deadline is
appropriate, edit the existing `[steps.code]` table in the original
configuration (or the selected `--conf` file):

```toml
[steps.code]
timeout_seconds = 28800
```

This example sets eight hours. Omission uses 14,400 seconds; accepted
overrides are integers from 1 through 86,400 seconds. Do not duplicate
the table or edit the pinned roadmap just to change coding timeouts.
After the runner exits, use:

```bash
grind explain -c state -d
grind run
```

Use the same configuration and roadmap overrides, if any. For
`CODING_RECOVERY_PENDING`, Codegrinder verifies the failed attempt,
process/group exit, existing branch/PR, plan, feedback, allowed paths
and budgets before starting a new attempt. Unchanged work uses the
existing plan; in-scope partial edits enter REPLAN. A surviving or
uncertain process, altered HEAD, contradictory evidence or scope
violation still prevents recovery. No failed attempt is accepted
as a successful coding report or bypasses VERIFY/REVIEW/CI.

If you see `RECOVERY_CODING_RETRY_REFUSED`, preserve the evidence. Inspect
`grind explain -c state -d`, the reported conflict and the PR worktree.
Uncertain worker exit, conflicting results, an unexpected HEAD, changed
publication or edits outside scope all require reconciliation. Do not
force a fresh PR, reset files, edit journals or create a substitute report.

### Recover a rejected structured agent response

A schema/protocol failure in PLAN, REPLAN, REVIEW or BLOCKER is not a
negative review or a planning blocker. Codegrinder retains the failed
attempt and its output, verifies the original admission and exact candidate,
and tries the same read-only stage again. The next prompt receives bounded
schema diagnostics, not untrusted response content as instructions.

The automatic limit is two retries (three failed responses in the same
consecutive stage exhaust the retry allowance). It persists across
restarts. Each retry consumes a normal agent-attempt slot, but does not
consume another correction cycle. The existing configured agent limit
still applies.

To recover a compatible checkpoint stopped by an older version, upgrade
Codegrinder and use your original normal run command. For example:

```bash
grind explain -c state -d --conf out/grind.toml --merge-mode auto
grind run --conf out/grind.toml --merge-mode auto
```

Do not use `--force`, `resume --ci`, or edit the journal. A retry is
admitted only if the worker is confirmed exited, the attempt audit and
prompt/response evidence agree, the baseline and branch are unchanged, and
any publication still matches the recorded PR. `PROTOCOL_RETRY_PENDING`
is an advisory indication of a possible retry; `PROTOCOL_RETRY_EXHAUSTED`
requires investigation. If live admission refuses, preserve the state and
inspect the diagnostic; do not bypass evidence or silently accept malformed
output. For review responses, inspect the private
`artifacts/<PR>/review-attempts/<attempt>/response.json` under the state
directory.

### Retry an incomplete verification check

A `VERIFY_CHECK_TIMEOUT` means the runner reached the configured
`command-timeout-seconds` before it had a complete result. A check returning
exit 124 or dying from a signal follows the existing exit-status rules.
A launch, output-limit or capture error remains `VERIFY_RUNNER_FAILED`.
None of these conditions establishes a test or coverage verdict.

1. Inspect the affected attempt and stop any competing invocation. For example,
   from the original checkout when using `out/grind.toml`, run

   ```bash
   grind explain -c state -d --conf out/grind.toml
   ```

2. Use the reported `artifacts/<PR-ID>/verify-<attempt-id>/check-N.json`.
   Ordinary checks stream to private `check-N.stdout` and `check-N.stderr`
   files. Inspect the last output locally. It may contain sensitive data and
   the program may still have buffered output when it stopped. The metadata
   records the deadline, process identity and whether the group exited during
   cleanup. Confirm that no work from this check remains active, including
   tools that may have detached from its session. Investigate the cause.
3. If recovery shows `VERIFY_RETRY_PENDING`, use the displayed ordinary run
   command with the original options, for example

   ```bash
   grind run --conf out/grind.toml
   ```

The runner rechecks the failed attempt, process exit, unchanged worktree,
coding report, plan, allowed paths and any published PR under the runner lock.
It starts a fresh VERIFY attempt at check zero, including every host-only
gate. The old evidence stays in place. A repeated timeout stops again.
No correction prompt, force selection or state edit is needed.

Older versions reported `VERIFY_RUNNER_FAILED` with `exit_code=N/A` and
could lose both streams. A narrow compatibility path accepts a stopped
ordinary check with its exact attempt-scoped diagnostic, matching private
command metadata, empty artifact directory, no output files, and a recorded
VERIFY duration at least as long as the configured deadline. The old runner
recorded no check PID. Codegrinder checks for same-user processes working
in or running from the dedicated worktree or check directory. A protected
process whose paths Linux will not disclose blocks recovery unless its
start time falls clearly outside the saved VERIFY interval. These checks
cannot prove the absence of a detached external service. Confirm quiescence before
running again. Codegrinder keeps the original failure classification.
A bare runner error, conflicting evidence or a live workload requires
reconciliation. [Fixture-aware checks](#fixture-aware-verify-failures) keep
their separate ownership, redaction and cleanup requirements.

### Resume after a completed verification-command failure

Run `grind explain -c state -d` and check for a `VERIFY_RETRY_PENDING` candidate in the roadmap diagnostics. For an unhandled environment failure, [request BLOCKER investigation](#correct-an-unclassified-verification-failure) without a correction file. After correcting the environment or upgrading Codegrinder's classifier, execute ordinary `grind run` from the same checkout with the same pinned inputs. The locked recovery checks the old failed attempt, completed coding journal/report, plan and worktree fingerprint, plus admission history. Legacy `STOPPED` checkpoints with `VERIFY_CHECK_UNCLASSIFIED` are eligible. A completed-command `VERIFY_ENVIRONMENT_FAILURE` is eligible only with a recorded ordinary nonzero exit status, not signal/timeout termination. Legacy environment failures without a saved exit code require separate reconciliation. For a check deadline or an older runner failure, see [Retry an incomplete verification check](#retry-an-incomplete-verification-check). The old failed verdict is never reclassified from saved logs alone. The orchestrator executes the checks again on the existing candidate; a newly recognized coverage failure triggers REPLAN with concrete feedback, and the corrective agent must pass all unmarked mandatory local checks in the same invocation; declared host-only checks run again during independent VERIFY. No prior code or planning is discarded. A persistent ambiguous failure stops again rather than looping automatically. Holds and inconsistent evidence still block recovery.

Each new verification attempt retains `check-N.json` (exact command, exit code, classification and output paths), `check-N.stdout` and `check-N.stderr` in its own `artifacts/<PR-ID>/verify-<attempt-id>/` directory. For a runner failure, an exit status or output file may not exist. The diagnostic names the check and the relevant paths; keep credentials out of roadmap commands and redact sensitive output before sharing. Older `check-N.*` files are preserved. `grind explain` does not run checks or certify recovery readiness.

Valid guide updates no longer require a workflow reset or the original guide bytes. Stop the runner, explicitly select a maintained project guide in `[plan.guide].path` (or with `--guide`), or update an automatically discovered guide, then use the appropriate run/resume command. Existing prompt manifests and frozen plans remain intact. Codegrinder records the change and freezes the newly selected guide for future attempts. A missing or unsafe saved explicit guide used through omission still requires an explicit valid selection. Never edit state.json or use force merely to work around a retry.

| Error | Meaning and response |
| --- | --- |
| `NO_CHANGE` | VERIFY found no changed paths. If the preceding coding turn had a verified failed tool, check the BLOCKER decision and [empty diff recovery](#empty-diff-after-a-failed-tool). |
| `VERIFY_ENVIRONMENT_FAILURE` | A completed check may have detected a host prerequisite or a defect in its own harness. Use prompt-free `grind resume` for eligible saved failures. Repair external prerequisites before retrying. Signals and timeouts require separate recovery. |
| `VERIFY_CHECK_UNCLASSIFIED` | Check returned nonzero without recognizable diagnostic evidence. Inspect the reported check index, actual exit code, private command record and output; after correcting the cause or upgrading the classifier, retry the unchanged candidate with ordinary `grind run` |
| `COVERAGE_BELOW_THRESHOLD` | Recognized cargo-llvm-cov line floor rejection; the report proves insufficient line coverage | Negative `CHECKS_FAILED` → REPLAN; the revised coding invocation must add meaningful tests and meet the configured floor before handing off |
| `MAX_ATTEMPTS_REACHED` | An agent step's per-PR `max_attempts` budget is exhausted. Follow the Recovery hint: increase the indicated limits, then run the complete command shown. The original attempt counts and feedback remain intact |
| `NO_REQUIRED_CI_CONFIGURED` | Roadmap lacks a usable CI gate. Set the names of real required GitHub checks; don't use a fabricated placeholder |
| `REQUIRED_CI_FAILED` | At least one required GitHub check reports fail/cancel. Inspect its GitHub job logs; distinguish actual test rejection from CI infrastructure failure |
| `CI_STATUS_UNAVAILABLE`, `CI_STATUS_INVALID` | GitHub check query unavailable/invalid. Check `gh auth status`, repository access, network, and required checks before retry |
| `PUBLISHED_SHA_OR_BASE_MISMATCH`, `PR_HEAD_CHANGED_AFTER_REVIEW` | Git branch/base no longer matches recorded review evidence. Stop; inspect remote PR and reconcile manually |
| PR remains at `WAIT_MERGE` | Normal if the PR is still open: check required CI and merge manually if configured. Do not launch a duplicate runner |

`required-checks` refers to the **reported GitHub check name**, while
each `### Checks` item is a locally executed shell command. These are
two separate validation gates. Refer to the
[GitHub CLI PR checks reference](https://cli.github.com/manual/gh_pr_checks)
and the target repository's CI workflow.


### Empty diff after a failed tool

A zero exit from the coding CLI means that its turn completed. A file write
or shell command within that turn can still have failed. For an eligible
new `NO_CHANGE` stop, Codegrinder automatically asks BLOCKER to investigate.
No correction file is needed to start the investigation.

Compare `tool_signal` with `report_signal` in the VERIFY journal's
`no_change.summary`. The tool exit code belongs to the failed call.
For a nested qualification case, see the private receipt under
`diagnostic.public_workflow_failure.no_change`. For example,
`PATH_NOT_FOUND` together with `source_parent=ABSENT` warrants inspecting
whether the disposable Git baseline supplies `src/`. An absent directory
observed after a stop cannot prove by itself when it disappeared.

If BLOCKER defers, inspect the decision and use the printed
`grind resume --pr PR_ID --prompt-file correction.md` command with the
original configuration once you have an in-scope correction. Ordinary
`run` preserves this deferral. Older stops without a pinned stream cannot
acquire evidence retroactively. Keep private reports and transcripts local.

<a id="correct-an-unclassified-verification-failure"></a>
### Investigate or correct a verification failure

If a previous runner stopped directly at `VERIFY_ENVIRONMENT_FAILURE`, use
the original checkout, roadmap and options. Substitute the stopped PR ID
and your configuration path in these commands.

```bash
grind explain -c state -d --conf out/grind.toml
grind resume --pr PR_ID --conf out/grind.toml
```

No prompt file or manual state change is needed. The runner verifies the
saved failure and asks BLOCKER to inspect it before another check runs.
Both unmarked and host-only checks qualify. The command requires a recorded
ordinary exit (1–123), a failed-check journal matching the roadmap and
private evidence, the unchanged candidate and available attempt budgets.
A rejected investigation leaves the stop in place. Inspect the refusal,
including any exhausted step, and the previous BLOCKER decisions. Do not
use force. Incomplete checks, fixture operations and legacy environment
stops without a failed-check journal keep their separate recovery paths.

For a fresh [eligible verification failure](CONFIGURATION.md#check-artifacts-and-result-protocol),
Codegrinder first tries to investigate automatically. You do not need to
diagnose the cause before it can propose safe evidence gathering. For example,
if a test suite fails and a later service check stops VERIFY, the handler
receives references to both failures. The planner can prescribe a bounded
run of each affected unmarked check with existing diagnostics. Only the coding
agent runs those observations after a READY plan. Look in the private coding
report for the observations, selected action and any outstanding prerequisites.

A safe mitigation must explain the observed evidence and remaining
uncertainty, connect the change to the original acceptance criteria and
architecture, restrict edits to Allowed Paths, preserve every gate and
safety limit, and specify how to test the result. For example, a parser
may reject a documented equivalent representation. Confirm the contract
and test both valid and invalid input before changing it. A missing host
capability, a new privilege or an unresolved policy choice requires an
operator if no safe investigation remains.

The agent can inspect out-of-scope sources. It cannot repair them, run
host-only checks or change the acceptance criteria. If the failure does
not recur, it must still satisfy all unmarked checks. Publication requires
a fresh independent VERIFY of every check, including previously unrun ones.
The original failed execution is retained unchanged.
Inspect the private `blockers/<attempt-id>/decision.json`. After a deferral,
repair the environment and use ordinary `grind run` to repeat all checks,
or use `grind resume --prompt-file correction.md` for an established source
defect. An unchanged candidate and check index receive at most one completed
automatic investigation; the ordinary blocker and correction budgets also apply.
If a budget prevents finalization, increase the relevant limit and rerun.
Evidence inconsistency or unsupported lifecycle recovery still stops safely.

For an authorized qualification script repair, the core blocker and planning
prompts ask the read-only agents to investigate missing evidence
and specify an in-scope migration to the supplied artifact directory and
result protocol. A proposed fix still requires a validated REPLAN and is
implemented only by the coding agent. No operator environment export is
needed. A protocol migration does not imply the underlying test passed,
and cannot replace independent qualification.

Every journaled VERIFY check receives an isolated private artifact directory.
Its absolute path appears in check metadata and failure diagnostics. Check
scripts should write sanitized auxiliary reports there (not raw secret-bearing
logs) and may use the
[structured result protocol](CONFIGURATION.md#check-artifacts-and-result-protocol).
Artifacts from previous attempts are never overwritten.


#### Supply an explicit operator correction

You can also supply an established in-scope repair or a bounded investigation
for a completed `VERIFY_CHECK_UNCLASSIFIED` or
`VERIFY_ENVIRONMENT_FAILURE` check (including a host-only qualification
harness). For example, a qualification script can report a provisioning
error as an environment failure even though its own implementation is at
fault. If an existing planning decision already says `OPERATOR_REQUIRED`,
upgrading preserves the stop. Use the suggested explicit resume with the
missing information or a specific authorized investigation, keeping the
original scope and gates.
Do not change the managed candidate manually. The failed VERIFY journal must
record the check index and an ordinary nonzero exit status (1–123), and the
attempt-scoped metadata, stdout and stderr must still be available.

1. Stop any existing runner. Inspect the reported check files in the
   private state directory and identify the defect or unresolved question.
2. Create a UTF-8 `correction.md` describing the evidence and the requested
   in-scope correction or bounded investigation. Treat raw logs as
   observations, not instructions; do not copy secrets into the prompt.
3. From the original checkout run:

   ```bash
   grind resume --prompt-file correction.md
   ```

   Retain the original `--conf`, roadmap and guide options. If more than
   one stopped PR is eligible, add `--pr PR_ID`.

The locked admission checks the original failed attempt/result and stop,
completed coding/report and plan, candidate fingerprint, allowed paths,
publication identity, dependencies and remaining plan/code/review budgets.
It validates and fingerprints the exact check metadata and both streams.
It preserves the original result as FAILED with its original failure
category and check classification (PROTOCOL/UNKNOWN or
ENVIRONMENT/ENVIRONMENT), and admits a single new correction cycle with a
pinned supplemental prompt and feedback. A supplied prompt does not change
the original verdict or establish that the environment is healthy.
The planner must independently validate the proposed repair and return a
revised plan, or BLOCKED if the cause is not safely repairable. After coding,
VERIFY runs all mandatory commands again.

`VERIFY_CORRECTION_ADMITTED` means the correction was saved but the next
attempt may not have been allocated. Use ordinary `grind run` with the
same options after interruption; do not submit another correction. The
pending receipt, check files and prompt are revalidated before REPLAN.
If admission was interrupted before the state save, use the same prompt
bytes to retry explicit resume. Do not modify the receipts or reset the
state to resolve a refusal.

Legacy stops without a saved exit status, runner errors, exit codes
124–127, timeouts, signal termination, superseded work, changed evidence,
fixture-linked failures or pending merge requests are not
eligible. Repair genuine environmental problems or reconcile those unsafe
checkpoints separately.
A refusal never authorizes bypassing a failed gate. The classification
policy and ordinary `VERIFY_RETRY_PENDING` recovery are unchanged.

## Workarounds: continue after a planning blocker

### What happens automatically

When a planner reports `PLANNING_BLOCKED`, Codegrinder now tries a
read-only BLOCKER handler if there is sufficient remaining attempt
budget. By default it uses the planning configuration; see
[automatic blocker handling](CONFIGURATION.md#automatic-blocker-handling)
for how to configure it separately.

If the handler proposes a compatible fix, you do not need to do
anything: Codegrinder returns to the original planning stage with
that proposal. The planner still has to validate the approach and
normal checks and review still apply.

If the handler prints `OPERATOR_REQUIRED`, it has deliberately
maintained the block. Read the private `decision.json` path printed
in the console. It contains the summary and alternatives considered.
Use `grind explain -c state -d` to locate the state directory and
see the saved handler outcome/attempt. The normalized decisions,
raw responses and logs are kept under
`artifacts/<worktree-label>/blockers/<attempt-id>/`; the exact
submitted prompts and attempt journals are kept in the usual
`inputs/` and `attempts/` directories. Preserve these files.
A mitigation that fails to change the blocker can also lead to a
stop. Exhausted budgets or infrastructure failures are not a
successful operator deferral; follow the corresponding recovery
instructions instead of forcing a new PR.

### The planner stopped and asked you for a decision

A planner can deliberately stop when it cannot safely choose an
implementation. For example, it may discover that an external service
does not enforce a required permission. In the console you will see
`PLANNING_BLOCKED` and the selected PR in `STOPPED`. This is different
from a crash: the planning agent returned a valid blocked result.

1. From the project's normal Git checkout, inspect the saved state with
   `grind explain -c state -d`. Identify the exact stopped PR ID and
   reason. Inspect any existing GitHub PR and resolve the technical
   question. Do not edit the managed worktree, state.json or previous
   plan to make the stop disappear. If the scope itself needs to change,
   follow the roadmap amendment procedure below.
2. Write the missing instructions in plain language. Explain the
   approved approach and constraints, including any tests that must
   still pass. The prompt is input to the planning agent, not an
   instruction to bypass the safety gate.
3. Continue the same PR with one of these commands (replace `PR-002`
   with your actual roadmap identifier):

   ```bash
   grind resume --pr PR-002 --prompt "Use the supported conditional policy; retain all negative tests."
   ```

   For a longer explanation, create a UTF-8 text or Markdown file:

   ```bash
   grind resume --pr PR-002 --prompt-file ./correction.md
   ```

   To request automatic merging after review and CI:

   ```bash
   grind resume --pr PR-002 --prompt-file ./correction.md --merge-mode auto
   ```

Codegrinder verifies the previous planner finished, its process exited,
the saved attempt and worktree still agree, and any already published
PR is open and unchanged. It verifies dependencies and remaining
attempt budgets. It then stores a private copy of the prompt and
returns to the original PLAN or REPLAN stage. A new planning attempt
uses the original requirements, earlier findings, any saved blocker-handler
findings and the supplied instructions. A successful plan proceeds through the normal coding,
verification, independent review and merge stages on the same PR.
Nothing is merged merely because you supplied a prompt.

The original stop and attempt history are preserved. Supplemental
prompts remain context for subsequent planning and review in that PR
Cycle. The coding agent receives the validated plan, not an independent
instruction to override it. Each fresh planner call consumes an ordinary
planning attempt. If a new blocker remains, supply another prompt only
after resolving it, provided there is remaining budget.

### The planner needs more allowed paths

Approve a separate roadmap-only PR, adding the required paths to the
blocked PR's Allowed Paths without changing its design or tests. After
merging it, from the original checkout on the base branch:

```bash
git pull --ff-only origin main
grind resume --conf out/grind.toml --merge-mode auto
```

Replace the base branch and configuration options as appropriate.
Codegrinder selects the unique eligible stopped PR. If multiple stopped PRs
qualify, specify `--pr PR_ID`; if none qualifies, inspect `grind explain`.
No `--prompt-file` is required for an additive active scope correction;
you can still supply one if you have additional guidance. The old
definition must be provable from a private saved snapshot or the stopped
attempt's local Git commit. If it is unavailable, temporarily restore
the exact prior roadmap, run `grind run` with the original options to
seed its snapshot (the stopped workflow remains blocked), restore the
authorized amended roadmap and resume. Do not change state hashes.
Unsupported changes stop without accepting the new roadmap pins. See
[roadmap amendment policy](ROADMAP.md#amend-a-roadmap-after-a-planning-blocker).

### The planner asks to divide an oversized PR

Use the [decomposition approval policy](ROADMAP.md#decompose-a-blocked-initial-plan)
when the PR is stopped at initial PLAN or its finalized BLOCKER deferral
before any approved implementation plan, coding, review or publication.
Approve the revised roadmap and acceptance/check transfer manifest, merge
that documentation change, then pull the original checkout:

```bash
git pull --ff-only origin main
grind resume --pr PR_ID --decomposition-file decomposition.json &&
  grind run
```

Keep the original guide and configuration overrides on both commands.
If the CLI has already admitted the amendment and reports
`ROADMAP_DECOMPOSITION_REFRESH_PENDING`, use ordinary `grind run`
with those same options. Codegrinder checks the clean original worktree or
the exact already-refreshed base against immutable evidence. Do not manually
fast-forward, rebase, reset or edit the saved state. If the remote base has
changed, pull the original checkout and inspect the pinned amendment;
a non-fast-forward or conflicting roadmap still requires operator resolution.

### Which command should I use?

Start with the CLI's recovery recommendation rather than memorizing the table below. For example, a stopped review can show:

```text
Recovery: REVIEW_STOP
  PR: D04-B | Stage: STOPPED
  Next action: Inspect and resolve the reported review or CI stop, then explicitly re-enter hosted CI.
  Recommended command: grind resume --pr D04-B --ci
```

If you invoke `grind run` when a deliberate stop requires `resume`, the CLI refuses the mismatched command and identifies the supported continuation. Conversely, if you invoke `resume` on an ordinary interrupted or waiting checkpoint, the refusal points to ordinary `run`. Invalid options display usage and a way to discover the correct command. A live/uncertain worker, incompatible input, exhausted budget, or failed safety check can require reconciliation rather than any automatic command.

| Situation | Command |
| --- | --- |
| Process interrupted, authentication fixed, or ordinary recovery needed | `grind run` |
| Completed PLAN or REPLAN deliberately returned PLANNING_BLOCKED, and you now have the missing instructions | `grind resume --pr ID --prompt-file correction.md` |
| Eligible REVIEW_STOP or WAIT_CI stop, after investigating the cause | `grind resume --pr ID --ci` |
| Unpublished stopped work must be abandoned and planned afresh in a separate branch | `grind run --pr ID --force`, subject to its safety checks |
| Published PR/worktree changed outside Codegrinder, another worker is active, or budget is exhausted | Stop and reconcile; neither resume nor force bypasses these safeguards |

The resume command accepts an optional `--pr` and at most one of
`--prompt`, `--prompt-file`, or `--ci`. Omitting the PR selects only a
unique eligible stopped checkpoint; it never silently switches modes
or falls back to ordinary run.
A prompt is required for a fresh blocked-planning continuation unless
an admissible active scope or initial PLAN qualification amendment (or
approved decomposition) provides the context. Use the mode
shown by the recovery hint. For `--prompt-file`, create the file with
supplemental instructions and substitute its path if necessary. The hint includes
explicit overrides supplied to the current invocation; if you originally used other
`--conf`, `--roadmap`, `--guide`, or `--merge-mode` flags, retain them when diagnosing
and continuing. It handles the selected PR only. Use the normal `grind run` after that
PR merges to continue the roadmap. It supports the usual `--conf`,
`--roadmap/-r`, `--guide/-g`, and `--merge-mode` overrides, but the
original pinned execution inputs must remain compatible. Relative file
paths are resolved from your current working directory.

If interrupted after the resume input has been durably accepted, ordinary
`grind run` can recover the admitted planning stage. Before a new
attempt starts, repeating the same resume command with identical bytes
is safe; different bytes cannot replace an already admitted prompt.
If a new attempt has started, use ordinary recovery rather than
resubmitting a prompt. If the operator prompt conflicts with the
original scope, Codegrinder must still stop.

Use a file for longer or potentially sensitive instructions (inline
arguments may appear in shell history and process listings). Do not
put credentials in either form: prompts are retained as private local
artifacts and sent to the configured planning/review agents. Empty,
non-UTF-8, nonregular, symlinked or larger-than-256-KiB prompt files
are refused. Logs and explain show metadata, not the supplemental text.

## Explicit PR selection and forced restart

`grind run --pr BM-15` selects only BM-15 from the roadmap.
The exact PR ID is required: `"PR 15"` (with spaces) is invalid.
`--force` requires `--pr`.

| Warning or error | Meaning and response |
| --- | --- |
| `RECOVERY_REQUIRED` | An existing PR has an unresolved attempt. Prefer normal `grind run` to reconcile it. To request a new plan for a different PR, use `--pr ID -f`, subject to safety checks |
| `PR_SELECTION_CONFLICT` | Another PR is unfinished (perhaps legitimately at `WAIT_MERGE`). Inspect its PR and CI; do not treat it as a crash |
| `PR_SELECTION_NOT_FOUND` / `PR_SELECTION_INVALID_ID` | The identifier is missing or does not match the roadmap's exact PR ID |
| `PR_DEPENDENCIES_UNSATISFIED` / `PR_DEPENDENCIES_UNVERIFIED` | Required predecessor not yet verified merged. Neither `--pr` nor `--force` bypasses it |
| `FORCE_PROCESS_ACTIVE` / `FORCE_PROCESS_UNKNOWN` | Earlier agent might still be operating. Stop; never run two writers to the same workflow |
| `FORCE_UNTRACKED_PROCESS` / `FORCE_JOURNAL_INVALID` | Previous Git/GitHub operation or missing journal cannot safely be superseded. Reconcile manually |
| `FORCE_EXISTING_TARGET_PR` | Target PR was already published; inspect and reconcile its GitHub PR rather than creating a competing PR |
| `FORCE_BRANCH_EXISTS` / `FORCE_REMOTE_BRANCH_EXISTS` / `FORCE_WORKTREE_EXISTS` | Candidate isolated restart name is already in use; do not delete existing evidence to bypass this safeguard |

When forced planning is authorized, the old attempt remains auditable
and the target is re-planned on an isolated
`prflow/<PR-ID>-force-<generation>` branch. Logs, old worktrees, source
edits and previous PR artifacts are not reset or discarded. A previously
unfinished different PR is retained as `STOPPED` with a supersession
marker and must not be mistaken for completed work.

`grind explain -c state -d` displays the most recent stored selection override and
its generated branch. It deliberately reports the force safety evaluation
as **not evaluated offline**, since reliable process/Git checks require
the exclusive run lock and live validation.

## Publication confirmation and recovery

A successful Git push may become visible before GitHub updates the PR's
head SHA. Codegrinder pins the intended candidate before the push and
retries read-only confirmation on the exact origin branch and PR. The
retry budget is bounded. An unrelated head, wrong base or repository,
multiple PRs, or missing/inconsistent evidence is a stop.

For `PUBLISHED_SHA_OR_BASE_MISMATCH` or `PUBLISH_CONFIRMATION_TIMEOUT`,
inspect the expected/observed identities and run `grind explain -c state -d`.
If the checkpoint is a publication reconciliation candidate, run ordinary
`grind run` from the original target checkout with the same configuration.
It can adopt the existing PR and resume at REVIEW after confirming the
saved successful VERIFY and exact committed candidate, the live origin ref
and the open same-repository PR. It also supports correction cycles where
the saved published SHA is the parent of a newer verified commit. The
failed publication journal is preserved; no agent attempt is reset.
Legacy checkpoints require an unambiguous reproducible worktree fingerprint.
If proof fails, preserve the state and obtain manual reconciliation.

Do not use force, edit state.json, create another PR, or merge an
unreviewed head to work around a publication-confirmation failure.

## Crash recovery and concurrent execution

The state root is normally
`${XDG_STATE_HOME:-~/.local/state}/codegrinder/<workflow-id>/`,
where the ID is derived from the **resolved repository and roadmap
paths**. `grind explain` prints the resolved `state.json` location.

If a run was killed mid-step, Codegrinder records a journaled
`RUNNING` attempt and may require recovery reconciliation before any
new agent call. `RECOVERY_...`, `UNRECONCILED_ATTEMPT`, or
`FAILED_ATTEMPT_REQUIRES_RECONCILIATION` mean that the operation
cannot be blindly repeated. Preserve state and artifacts. Inspect the
saved PR branch, worktree, GitHub PR head, and attempt-specific journal
before any manual repair.

Different roadmaps in the **same repository** currently have different
workflow locks and can conflict; running two independent `grind run`
instances is not safely supported just because their lock files differ.
See [Architecture: Concurrency](ARCHITECTURE.md#concurrency-running-several-grind-instances)
and [Restart and crash recovery](ARCHITECTURE.md#restart-and-crash-recovery).

## Get earlier feedback on a repeated host-only failure

Use `grind explain -c coding-host-checks -d` to inspect eligible PRs and
check indices. If no setup is required, `host-only:` checks remain pending
for VERIFY. To enable a repeatable offline probe on a new PR, add it to
[`### Coding Host Checks`](CODING_HOST_CHECKS.md#select-checks-in-the-roadmap).
For selected probes, inspect authorization and local readiness. Run `grind setup --coding-host-checks` in the original
checkout to grant authorization or repair missing tools. For
`HOST_CHECK_ADMIN_AUTH_REQUIRED`, run setup from a terminal as the normal
user or have an administrator prepare the host. Only setup can ask for sudo.
For `HOST_CHECK_KVM_DEVICE_MISSING` or `HOST_CHECK_KVM_API_UNAVAILABLE`,
check host virtualization support. For a preflight refusal follow the
[development check guide](CODING_HOST_CHECKS.md) and retry the original
command. `--skip-coding-host-checks` bypasses probes once while keeping all
VERIFY gates and prior evidence. It cannot clear a recorded stop.

For `CODING_HOST_SETUP_FAILED`, correct the guest preparation problem and
use ordinary `run` with the same checkout and saved worktree.

For a missing or outdated [QEMU resource profile](CODING_HOST_CHECKS.md#qemu-resource-profile),
repeat `grind setup --coding-host-checks`. Setup preserves a valid grant.
If a hard limit is too low, correct the account or service limit first.
For `HOST_CHECK_GUEST_FAILED`, check the receipt's QEMU exit status,
peak virtual memory and private stderr if present. Older receipts may lack
these measurements. After setup, use the prompt-free investigation below
when offered. No change to the project or TOML is required for a VM crash.

For a saved `HOST_CHECK_CLEANUP_UNPROVEN`, keep the pending request,
private output and original worktree. Follow the [older cleanup recovery
procedure](CODING_HOST_CHECKS.md#recover-an-older-pending-cleanup-failure).
An eligible stop can be reconciled by ordinary `grind run`. A missing
process identity, surviving process group or ambiguous output still blocks
admission. For `HOST_CHECK_GUEST_CLEANUP_FAILED` or
`HOST_CHECK_GUEST_CLEANUP_INVALID`, inspect the script's primary failure
and its cleanup row separately. No cleanup failure earns verification credit.

For `CODING_HOST_CHECK_STOPPED`, inspect the development receipts.
If the script failed before writing `result.json`, check whether it imports
files outside its script directory. Add only the missing inputs under
`[coding.host_checks]` using `additional_sources`. For a saved
`PROBE_INVESTIGATION_PENDING` use `grind resume --pr PR-001 --conf out/grind.toml`
without a correction file. New eligible failures go to read-only BLOCKER.
See [probe recovery](CODING_HOST_CHECKS.md#resume-a-stopped-coding-probe)
for limits and operator deferrals. `RECOVERY_DEVELOPMENT_CHECK_UNPROVEN`
requires reconciliation of interrupted execution or evidence. The
controller never silently retries the request on the host.

## Host-only verification failures

A `host-only: <command>` check runs under the orchestrator's account on
the local host during VERIFY. It is not an agent-sandbox command and
does not run as a new GitHub Actions job. Its failure blocks publication
just like any other mandatory check. Use the retained CHECK_FINISH
event and the exact check-artifact paths in the VERIFY diagnostic.

1. From the original repository checkout (not the managed worktree),
   run `grind explain -c state -d`. Confirm the state path, PR, stage and
   verification attempt. Do not start a second runner.
2. Inspect the diagnostic's `check-N.json`, `check-N.stdout`, and
   `check-N.stderr` files under that attempt's private artifact
   directory. N is the zero-based position in the full roadmap Checks
   list. For a host-only check, JSON records the underlying command
   without the prefix and `"execution_scope": "host-only"`, along
   with the exit code, classification and reason. Treat all output as
   potentially sensitive and do not post unredacted logs.
3. Diagnose the real failure. For
   `VERIFY_ENVIRONMENT_FAILURE` (e.g. a read-only runtime directory or
   an unavailable required tool), restore authorized host prerequisites.
   For `VERIFY_CHECK_UNCLASSIFIED`, inspect the actual output; an
   unexplained nonzero status does not establish a source defect.
   Recognized negative test evidence enters REPLAN automatically; the
   revised plan must address the defect, while VERIFY owns the gate.
4. If the diagnostic reports `VERIFY_RETRY_PENDING` after a completed
   command failure, use prompt-free `grind resume` if recommended to
   investigate the evidence. After host repair, use ordinary
   `grind run` from the original checkout, retaining the original
   configuration options. See
   [completed verification-command recovery](#resume-after-a-completed-verification-command-failure)
   for the live eligibility checks and the distinction from timeouts
   and interrupted commands. Do not force a retry when recovery refuses.

Never weaken a gate, switch to privileged containers, relax agent
network or approval policy, or use fabricated/skip-success evidence.
A manual diagnostic run can help find the cause but does not replace
the orchestrator's recorded passing verification. After a candidate
change, rerun qualification through VERIFY.

If the gate is missing from an active PR's roadmap contract, adding a
host-only declaration is a semantic amendment, not a recovery flag.
Preserve the current contract and follow the documented
[roadmap amendment procedures](ROADMAP.md#maintain-the-roadmap-throughout-the-product-version)
or obtain a separately authorized change.

### Recover a blocked initial PLAN with new qualification checks

A runner started from an older primary checkout may pin old checks
while the managed worktree is created from a newer base. A planner can
correctly stop because the two definitions differ. If the current PR
has stopped in initial PLAN (possibly through BLOCKER), without any
approved plan, code, review, correction or publication, use the reviewed
[initial PLAN qualification amendment](ROADMAP.md#add-qualification-checks-after-a-blocked-initial-plan)
rather than resetting state.

After merging the reviewed roadmap and installing a CLI that supports
the amendment, pull the configured base in the original checkout and run
`grind resume --pr PR_ID`, retaining the original configuration options.
A supplemental prompt is optional. The new PLAN is admitted only after
the old snapshot, attempt, completed prefix, clean worktree and current
remote base are proven. If a `ROADMAP_DECOMPOSITION_REFRESH_PENDING`
hint appears, it also covers this kind of admitted initial PLAN refresh:
use ordinary `grind run` with the same options. Do not manually move the
managed worktree or edit fingerprints.

`ROADMAP_INITIAL_CHECKS_*` refusals mean the reviewed change, completed
prefix or prior snapshot does not meet the narrow admission contract.
A `ROADMAP_DECOMPOSITION_INITIAL_PLAN_REQUIRED` refusal indicates that
the pre-implementation boundary could not be established. Preserve
the stopped workflow; do not remove required checks or fabricate evidence
to force admission.

### Refused roadmap suspension

Follow the [corrective prerequisite procedure](ROADMAP.md#suspend-a-pr-for-corrective-prerequisites)
from the original checkout. Use `grind explain -c state -d` and
`grind explain -c roadmap -d` to inspect the checkpoint and ordering.

- For `ROADMAP_SUSPENSION_INSERTION_REQUIRED` check the dependency chain
  and ensure the new PRs appear immediately before the retained ID.
- For `ROADMAP_SUSPENSION_PULL_REVIEWED_BASE_REQUIRED` verify that the
  amendment was merged, then pull the configured base with `git pull --ff-only`.
- If the first unfinished corrective PR stopped in initial PLAN for missing
  checks, use the [qualification amendment procedure](ROADMAP.md#add-qualification-checks-after-a-blocked-initial-plan).
  Select the corrective PR with `grind resume --pr PR_ID` and keep the
  original configuration options. Leave the retained PR suspended.
- For `ROADMAP_SUSPENSION_QUALIFICATION_SCOPE_CHANGED`, compare the
  amendment with the admitted roadmap. Limit the diff to the active
  prerequisite's additive checks and appended acceptance items.
  For `ROADMAP_SUSPENSION_QUALIFICATION_HISTORY_INVALID`, preserve the
  snapshots, refresh receipts and attempt journals for investigation.
- For a [nested suspension](ROADMAP.md#suspend-a-corrective-prerequisite),
  `ROADMAP_SUSPENSION_PREREQUISITE_REQUIRED` means only the first unfinished
  prerequisite can be retained. A second insertion into the same chain or
  a third level is unsupported. Inspect both entries with
  `grind explain -c state -d` and the original configuration.
- For `ROADMAP_SUSPENSION_ATTEMPT_UNPROVEN` or
  `ROADMAP_SUSPENSION_WORKER_UNRESOLVED`, confirm the old runner and its
  children have exited. Retry ordinary run when idle. If the evidence
  still fails validation, preserve both worktrees, state and attempt
  journals for investigation. Do not force selection or clear the lock.
- For a changed checkpoint, worktree, publication or merge, inspect the
  saved evidence and Git state before retrying. Preserve all edits and
  the original worktree. Never change saved hashes to force admission.
- If the runner stopped during return, use ordinary `grind run` again with
  the same inputs. If a budget is exhausted, raise the applicable
  `max_attempts` in TOML before continuing. The original cycle keeps its
  previous usage.

### Refused roadmap append

If an older runner reports `ROADMAP_FUTURE_CHECKS_SHARED_CONTRACT_CHANGED`
after PRs were added at the end, upgrade Codegrinder and compare the
[append requirements](ROADMAP.md#append-prs-between-completed-cycles)
with `grind explain -c roadmap -d`. Keep the same checkout and state.

- For `ROADMAP_APPEND_REQUIRE_COMPLETED_PREFIX`, reconcile unfinished
  cycles under the original roadmap. A Markdown status cannot finish a cycle.
- For `ROADMAP_APPEND_EXISTING_PR_CHANGED`, `ROADMAP_APPEND_STATUS_INVALID`
  or `ROADMAP_APPEND_SHARED_CONTRACT_CHANGED`, compare the earlier PRs and
  shared settings with the saved version. Correct the reviewed amendment.
- For `ROADMAP_APPEND_PULL_REVIEWED_BASE_REQUIRED` or
  `ROADMAP_APPEND_CHANGED_DURING_ADMISSION`, verify the merged roadmap and
  local inputs, then pull the configured base before retrying.
- For missing snapshots or conflicting merge evidence, preserve the
  checkpoint and investigate the original snapshot, GitHub PR and merge
  ancestry. Never replace saved hashes to force a match.

### Refused future-check amendment

The completed-prefix procedure is for a reviewed roadmap update before
the next PR starts. For `ROADMAP_FUTURE_CHECKS_REQUIRE_COMPLETED_PREFIX`,
use the blocked initial PLAN amendment above if eligible; otherwise
finish or separately reconcile the active cycle under its original
pinned contract before applying the update. Do not mark it complete manually. For
`ROADMAP_FUTURE_CHECKS_PULL_REVIEWED_BASE_REQUIRED`, verify the reviewed
change is merged into the configured base, then fetch/pull it in the
original checkout. For a missing/corrupt prior snapshot or changed
merge evidence, preserve the state and reconcile the actual evidence
rather than editing fingerprints. Check the other refusal details
and `grind explain -c state -d`. See the
[complete procedure](ROADMAP.md#add-future-qualification-checks-between-pr-cycles).

## Real fixture runtime gate failures

`bash scripts/test-fixtures.sh` fails closed and prints `FIXTURE GATE FAILED`
for a missing runtime, wrong Podman version, non-rootless operation, an
unavailable pinned image or a mandatory case that was not collected or skipped.
When `CODEGRINDER_CHECK_ARTIFACT_DIR` is supplied, the gate retains a sanitized
per-case receipt and a validated `result.json` there while keeping raw pytest
and child output in a transient private workspace. An unexpected fixture-child
exit with a safe child diagnostic remains `UNKNOWN` until independent evidence
establishes a source or harness defect; a missing or malformed child record is
reported as unavailable and is never treated as a pass. Correct the host
prerequisite or inspect the retained safe evidence rather than bypassing the
script; never substitute a mutable tag, run a privileged container, or add a
skip. See
[Installation](INSTALLATION.md#fixture-runtime-qualification) for the exact
versions and helper packages.

When a failed required fixture case aborts during test-owned resource teardown,
the private receipt and its stdout summary may include a strictly allowlisted
`teardown` triplet: `context` is one of `PRESENCE`, `INSPECT`, `CONSUMER_QUERY`
or `COMMAND`; `resource_kind` is `container`, `network`, `volume` or `UNKNOWN`;
and `cause_code` is one of `COMMAND_LAUNCH`, `COMMAND_TIMEOUT`,
`COMMAND_SIGNALED`, `COMMAND_NONZERO`, `MALFORMED_OUTPUT`, `CONSUMER_PRESENT`
or `UNRESOLVED`. These codes are derived only from local exception type, bounded
return status and validated response shape; retained files and summaries never
copy raw command output, resource names, credentials or traceback locals.
Cleanup still requires fresh exact ownership and proof of no consumer before
deletion, and any failed or nonempty query refuses removal. A `COMMAND_LAUNCH`,
`COMMAND_TIMEOUT` or `COMMAND_SIGNALED` teardown cause classifies the gate as
`ENVIRONMENT_FAILURE`; an ordinary `COMMAND_NONZERO`, malformed output, observed
consumer or unresolved cause remains `UNKNOWN`/`GATE_RESULT_UNCLASSIFIED`
unless independent current evidence proves another cause. An `UNKNOWN` receipt
records what failed without asserting a source defect or resolving the cause of
any earlier unclassified run; inspect the host prerequisite and private
candidate evidence instead of treating it as a test failure or bypassing the
gate.

If the real provider leaves owned resources after a failed provision or
cleanup, do not run `podman system reset`, `podman network prune` or Compose
`down -v`. The journal and private receipt identify the expected instance,
names, pending creation intent, correlation token and any proven IDs. Inspect
those exact resources and preserve the `CLEANUP_PENDING` or `UNCERTAIN`
evidence; reconciliation belongs to the operator. A missing or malformed
pending intent, token, label, image, mount, topology, attachment or consumer,
a missing credential file for pending live-container adoption, an unavailable
runtime and an active or unknown workload refuse the affected operation.
Missing private credentials also prevent authenticated readiness. Cleanup of
receipt-saved resources may proceed without that file only when the original
pinned source, topology and allocation, exact saved IDs, ownership labels,
attachments and consumers, runtime and workload state provide the remaining
required proof. Missing or ambiguous proof still refuses deletion. Broad or
name-only deletion can remove unrelated services and is not authorized.

The crash-window and foreign-resource cases are included in the same gate; to
rerun them directly after the script's runtime preflight:

```bash
CODEGRINDER_FIXTURE_RUNTIME=1 uv run --no-sync pytest -q -o addopts= \
  --strict-markers -m fixture_runtime tests/test_fixture_runtime.py \
  -k 'test_r8 or test_r9 or test_r10 or test_r11 or test_r12'
```

A retained `CLEANUP_PENDING` resource may be retried by a later explicit
reconcile. `UNCERTAIN` evidence remains stopped until reconciled explicitly;
do not edit the journal, receipt or protected evidence to manufacture success.

## Native coding fixture qualification failures

The internal FIXTURE-04 boundary refuses coding admission when the selected
fixture set, trusted base, export names or native connectivity probe are not
proven. Common redacted codes are `FIXTURE_SOURCE_INVALID` (the fetched origin
base differs from the confirmed remote ref or is not a full trusted commit),
`FIXTURE_CONFIG_INVALID` (missing/duplicate definition, reserved or colliding
export name, or an ambient override outside the one declared external equality
exception), `FIXTURE_EXPORT_MISMATCH` (an incomplete or altered connection) and
`FIXTURE_QUALIFICATION_FAILED` (no single paired execution of the exact
controlled command with its successful HTTP-200 result through the selected
Codex/Pi policy, or a changed/absent worktree baseline). Public fixture-enabled
`run`/eligible `resume` now use the fixed production fixture runtime and report
these same fail-closed codes; `FIXTURE_EXECUTION_UNAVAILABLE` remains only for
direct internal callers that supply no runtime. Treat every refusal as final
until the reported input, source, export, ownership or cleanup condition is
actually corrected; never bypass it with fallback or policy changes.

Do not enable `danger-full-access`, change approval policy, expose a Podman
socket, substitute a mutable image or weaken the sandbox to make a probe pass.
Codex workspace-write network access is an operator setting. A pre-admission
failure that reached `CLEANED` leaves the code attempt counter unchanged and
may be retried by a later ordinary locked run only if the worktree baseline is
unchanged and there is no admission, result or process. A retained
`UNCERTAIN`/`CLEANUP_PENDING` operation or a surviving child forbids retry and
destructive guessing; preserve the journal and reconcile it explicitly. This
includes a native probe process group that cannot be proven absent after a
timeout or CLI return.

For a failure during `CODE` or `CODE_FIXUP`, inspect the Step Attempt's
`reason_code` and `step_result.error_code`. A failed execution has no
functional verdict. A coding launch state of `NOT_STARTED` still allows
for an earlier connectivity probe. When available, `fixture_probe_failure`
identifies the health target by its one-based position in the probe sequence
and records the failed check without retaining the URL, marker, command or
output.

| Probe reason | What to check |
| --- | --- |
| `LAUNCH_FAILED`, `NONZERO_EXIT`, `TIMEOUT` | Check the installed CLI and its availability under the configured policy. |
| `INVALID_STREAM`, `INVALID_TOOL_EVENTS`, `NO_TOOL_EXECUTION` | Check whether the CLI supplied a readable event stream with a paired tool execution. |
| `COMMAND_MISMATCH`, `MULTIPLE_TOOL_EXECUTIONS` | The recorded tool calls did not match the single required command. |
| `TOOL_FAILED`, `INVALID_TOOL_RESULT` | Check fixture reachability and the controlled command's status. Neither reason alone establishes a network denial. |
| `INVALID_ASSISTANT_RESULT`, `INVALID_TERMINAL` | Check the final response or turn completion after tool execution. |

For a public workflow that stops before publication, look in the failed
case receipt under `diagnostic.public_workflow_failure.execution_failure`.
For example, P25 uses `case-25.json`. The optional `probe` object there
contains the same `target_index` and `reason`. A null `stop_code` means the
CLI output supplied no recognized stop token. The attempt's `reason_code`
can still identify the failure. Older attempts and failures outside the
native probe may have no probe details. Preserve the original evidence and
use independent VERIFY for a fresh qualification.

## Fixture-aware VERIFY failures

A fixture-requiring `VERIFY` attempt fails before any check when export
validation, trusted-base selection, fixture preparation or the bounded health
probe cannot be proven. Typical redacted codes are `FIXTURE_CONFIG_INVALID`,
`FIXTURE_EXPORT_MISMATCH`, `FIXTURE_SOURCE_INVALID`,
`FIXTURE_QUALIFICATION_FAILED` and `FIXTURE_READINESS_FAILED`. The attempt
journal records a secret-free `fixture_verify_failure` and the fixture
operation. No check child starts in these cases, so do not treat a missing
`check-N.json` as a test failure or rerun a check command by hand against
fixture credentials.

After checks start, `VERIFY_CHECK_TIMEOUT`, `VERIFY_RUNNER_FAILED`,
`VERIFY_ENVIRONMENT_FAILURE` and `VERIFY_CHECK_UNCLASSIFIED` stop the ordered
sequence rather than authorizing source edits. Recognized assertion and
coverage-floor failures retain their existing `CHECKS_FAILED` feedback and
REPLAN behavior. Inspect the manager-owned fixture operation and the private
`verify-<attempt>/check-N.{json,stdout,stderr}` evidence. Fixture values are
redacted there; do not reconstruct or paste a credential to diagnose output.

A timeout, live descendant, missing/incomplete child result or failed cleanup
retains `QUIESCING`, `CLEANUP_PENDING` or `UNCERTAIN` evidence and forbids
`CHECKS_PASSED`, publication and blind retry. Reconcile the exact retained
operation under a later ordinary locked run; a new VERIFY attempt must not
replay the interrupted child or reinterpret partial artifacts as success.
`FIXTURE_WORKLOAD_ACTIVE` and `FIXTURE_WORKLOAD_UNKNOWN` require operator
inspection of the saved process identity before destructive cleanup.

The host-only end-to-end gate is
`bash scripts/qualify-fixtures-e2e.sh`. A failure there is an environment or
case-qualification failure, not evidence that the candidate passed. Use its
printed case IDs and mode-0600 receipts; do not weaken Podman, image,
credential or sandbox policy to make a case pass. The gate has one overall
deadline covering prerequisites, pytest, reporting and cleanup. Its default is
7000 seconds, and `CODEGRINDER_FIXTURE_VERIFY_E2E_TIMEOUT` accepts only an
integer from 1 through 7100 seconds, reserving bounded time for process kill,
reporting and cleanup inside the roadmap's 7200-second command timeout. Only
allowlisted case receipts and a safe summary are retained; raw pytest output,
raw JUnit failure text and transient diagnostic intermediates are private,
size-bounded and must not be treated as final evidence. A failed receipt and
its stdout summary include the pytest phase, allowlisted exception type, a
literal-free reason, a repository-relative file and line (or labelled fallback),
and validated fixture phase/error code when available. Missing or malformed
diagnostics are reported as `DIAGNOSTIC_UNAVAILABLE` and fail the gate. An
evidence-directory override must already be a real, empty, runner-owned
mode-0700 directory; symlinks, nonempty targets and unsafe parents are refused
without deleting prior entries. A per-case `pass` remains visible even when
another case makes the aggregate pytest process exit nonzero, and the gate
still fails globally.

## Fixture workflow interruption and correction recovery

An interrupted fixture-requiring `CODE`, `CODE_FIXUP` or `VERIFY` attempt is
reconciled before another attempt, correction cycle or fixture effect. Recovery
validates the private v2 fixture journal against the exact Step Attempt, PR,
stage, ordered fixtures and original source/allocation pins under the
single-runner lock. Typical fail-closed codes include `FIXTURE_RECORD_INVALID`
(missing, displaced, duplicate, malformed or conflicting association or pin),
`FIXTURE_OPERATION_NOT_FOUND` (claimed operation absent), `FIXTURE_WORKLOAD_ACTIVE`
or `FIXTURE_WORKLOAD_UNKNOWN` (live or unproven saved process identity),
`FIXTURE_CLEANUP_INCOMPLETE`/`FIXTURE_CLEANUP_UNCERTAIN` (retained resources or
ownership) and `FIXTURE_RECOVERY_REQUIRED` (unfinished prior operation).
`RECOVERY_*` wrapper codes indicate that the affected attempt or transition
refused reconciliation; preserve both attempt and fixture journals.

For `LAUNCHING`, recovery binds a PID only when the matching attempt explicitly
recorded `LAUNCHED` with the same boot ID, PID and start ticks and the audit and
fixture pins agree. A missing or conflicting identity, including the
spawn-to-journal gap, stays `UNKNOWN` and is retained; do not infer exit from a
PID, kill an unproven group or delete resources by name. Owned cleanup requires
a proven `EXITED` identity and the original pinned provider evidence; borrowed
external services are never destroyed. Current TOML edits or changed candidate
Compose bytes cannot repair a missing original pin or snapshot: recovery either
uses the retained original pins or refuses. Restore the private lifecycle
evidence from backup or reconcile manually; never edit protected journals or
receipts to manufacture `CLEANED`.

A coding attempt advances to `VERIFY` only after its linked fixture operation is
fully `CLEANED` and a valid completed report is verified. Partial edits without
a valid report take the interrupted-coding `REPLAN` path; an unchanged launched
attempt without a report requires manual reconciliation. A cleaned pre-admission
failure may retry without spending a coding slot, but an admitted unlaunched
attempt keeps its spent slot and a continuation needs a new Step Attempt and
budget. A queued/running VERIFY child saves a bounded secret-free pending result
with artifact digests before cleanup. Recovery revalidates that result, the
exact attempt/check order, artifact digests, candidate baseline and cleanup,
then finalizes once. Missing, partial, malformed, altered or contradictory
result evidence refuses replay and publication; do not rerun checks by hand or
treat partial `check-N.json` files as a verdict. A prelaunch VERIFY failure with
proven `CLEANED` resources can use a fresh VERIFY attempt and new fixture
operation; the old operation is never reused.

The host-only `bash scripts/qualify-fixtures-e2e.sh` gate retains E1-E7,
requires H8-H14 for normal two-fixture coding/VERIFY, negative VERIFY through
REPLAN/CODE_FIXUP/fresh VERIFY, cancellation before and after launch, crash and
restart at durable boundaries with missing-handle and foreign-resource controls,
pending-result positive/negative proof versus incomplete or altered evidence,
and changed current inputs or missing original pins, requires S15-S20 for
standalone ownership/refusal controls, and requires N21/N22 for the complete
installed Codex and Pi owned-fixture workflows, and requires P23-P29 for
public workflow/standalone admission, recovery and fail-closed controls (29
mandatory cases). N21/N22
need installed `codex`/`pi` binaries, successful `codex login status` and
`pi auth check --provider deepseek --model deepseek-flash --json`, the
supported default models, approved Codex workspace-write networking, rootless
Podman 4.9.3, the pinned RustFS digest, the locked `uv` environment, loopback
ports and a private writable evidence directory. The helper emits a bounded
sanitized frame through the installed agent's real shell-tool boundary (no
controlled substitute executable); the host correlates the exact command and
terminal native result in the private attempt transcript and persists the
private receipt after validation. Protected Git metadata under Codex
`workspace-write` is why the helper does not write `.git`; it is not proof
of the historical missing-receipt cause. The helper follows observed parent
edges through PID 1 to PID 0 or the pytest boundary and records parent PID and
PID namespace identity; unreadable, cyclic or truncated chains are incomplete.
Codex provenance additionally requires the bounded live host observer anchored
at the admitted process to map local ancestor PIDs through PID namespace
identity and `NSpid` to a continuous host parent chain reaching the exact
admitted process and exact installed Codex executable, including a distinct
namespace Codex process when present; same-namespace Codex uses the same proof
without requiring numeric PID equality across namespaces. Discovery fails
closed on unreadable entries or exceeded bounds, and the observer re-reads only
the identified helper-to-admitted chain so an unrelated sibling exit does not
invalidate a stable chain; helper or ancestor exit, reparenting, an unjoined or
unfinished snapshot and raw non-witness dictionaries fail closed as incomplete,
and an empty or non-NUL-terminated command-line observation cannot prove
credential absence or helper/chain identity. The historical N21
predicate and process tree remain unknown because the retained case receipt did
not identify them and the transient native transcript was not preserved. A
missing/duplicate/retried helper invocation or receipt, missing/raced/
contradictory host witness, ambiguous or contradictory terminal result,
malformed or truncated frame, failed host persistence, changed source outside
the exact allowed edit, missing/duplicate fixture export, wrong S3 status,
controlled fake executable/ancestor, stale or wrong process identity,
reused/swapped bucket, skipped or reordered check, or failed cleanup is a case
failure, never a pass.
Failed mandatory cases retain only an allowlisted failure code,
repository-relative source location, allowlisted safe process-form context and
bounded native-evidence summary fields, including any validated closed ordered
static `failure_ids` from a correlated failed frame, and when present the closed
`native_witness` status/namespace-mode/reason tokens; raw reports, argv, process
trees, environment values, credentials, transcript output, traceback locals and
child output are never persisted. Static IDs and witness tokens are
observations for the next investigation, not proof of a source or environmental
cause. A complete correlated single helper failure or missing/raced/incomplete
host witness without independent source-defect evidence is classified
`UNKNOWN`/`GATE_RESULT_UNCLASSIFIED` (`FIXTURE_NATIVE_WITNESS_INCOMPLETE` for
the latter); validated S3 transport and host-persistence failures keep their
existing environmental reasons and independent post-success
source/ownership/process assertions including complete contradictory provenance
remain test failures. A missing,
skipped, xfailed, errored, duplicated or malformed mandatory case fails the
gate. Public fixture admission is exercised by the P23-P29 cases on this
candidate and is supported only after independent host VERIFY, review, hosted
CI and the qualified FIXTURE-06-C merge; the external Quervant pilot has not
been performed.

## Inspecting saved fixture evidence and uncertain records

Use the existing read-only diagnostic command, with the same checkout,
configuration and roadmap options as the intended workflow:

```bash
grind explain -c fixtures
grind explain -c fixtures -d
grind explain --all -d
```

`grind explain -c fixtures -d` shows distinct current declarations, current
roadmap requirements, saved PR-cycle selection, recorded attempt/operation
evidence, saved lifecycle phases, ownership, finite cleanup disposition, safe
error codes and validated v1/v2 provenance fingerprints. It is offline: it
never contacts a provider or service, reads `fixtures/private`, provider
receipts/snapshots, logs or prompts, acquires the runner lock, or writes/repairs
journal records. Saved `READY` and `CLEANED` phases are historical records, not
live observation, cleanup proof or permission to retry. Public
`grind fixtures status` and `grind fixtures stop` dispatch through the shared
standalone controller and inspect/clean only validated saved operator-owned
records through the bounded provider contract; standalone records remain
separate from workflow fixtures and can never qualify workflow ownership.

A fixture warning appears when the view contains invalid, uncertain or
truncated journal, state or PR evidence; an invalid or uncertain saved
association; pending or retained cleanup; or an invalid, missing-subdirectory,
displaced, duplicate, orphan, symlinked, non-private, oversized or over-limit
record. A recorded launch alone does not warn. A validated operation with a
clean, complete matching saved attempt can be warning-free and labelled
`MATCH`; a validated older operation with an otherwise clean, structurally
usable later fixture-free current attempt can also be warning-free while
remaining unmatched as `N/A (no matching fixture operation record)`. That later
attempt proves neither the historical operation, its cleanup nor live service
availability. A journal-only operation with missing state, no saved PR entry,
absent execution or null execution has an `N/A` attempt label but an
`UNCERTAIN (recorded operation lacks saved attempt evidence)` association and
requires advisory reconciliation while its recorded historical phase remains
visible. A validated operation with present malformed execution has an
`INVALID` attempt label and an `UNCERTAIN (invalid saved attempt evidence)`
association (summarized as `UNCERTAIN (recorded operation has invalid saved
attempt evidence)`) and likewise warns. Absent state or an uninitialized
fixture journal is quiet only without independently validated operation
evidence that lacks a saved attempt. A clean recorded `ACTIVE` view may display
`Workload launched: true` without that warning when its journal, selection and
association evidence is otherwise valid, including when a matching saved
attempt proves the operation or when a structurally usable later fixture-free
attempt leaves it unmatched; a saved readiness failure or cleanup-pending phase
warns when it meets those conditions, such as retaining pending cleanup, not
merely because it carries an error code. Saved phases,
errors and launch facts remain historical records, not live observation, and
the warning is advisory. When
the warning is present, preserve the private fixture journal, attempt
journals, receipts and candidate worktree; never edit protected journals or
receipts to manufacture `CLEANED`, `READY`, a new pin or a clean association.
For an eligible workflow checkpoint, follow the existing advisory Recovery
section and its exact runnable command; for fixture-specific cleanup/retry,
resolve the recorded cause through the documented workflow/provider contract
under the normal runner lock. Do not invoke provider commands by hand, delete
resources by name, or assume an attempt's old fixture operation can be reused
for a new VERIFY or correction.

A record that changes between diagnostic reads is an incomplete `UNCERTAIN`
offline observation. Preserve the private fixture and attempt evidence and the
candidate; inspect `grind explain -c state -d` and independently establish
whether the original runner or process remains active without changing it;
repeat the read-only `grind explain -c fixtures -d` after activity has settled;
and if a workflow is actually interrupted or stopped, follow its advisory
Recovery section and the documented locked reconciliation. The changed
diagnostic read alone does not authorize interrupting or killing a worker. A
malformed saved selection is reported `INVALID`
without echoing its contents, and a current roadmap parse failure labels only
the current requirement unavailable without hiding independently readable saved
fixture evidence. The external Quervant pilot has not been performed, and
offline fixture evidence cannot prove current service availability or external
tenant isolation.

## Workflow fixture selection and amendment recovery

`grind run --fixtures IDS` and `grind resume --fixtures IDS` accept one
comma-separated list with surrounding element whitespace trimmed and stable
deduplication. Invalid, empty, reserved or repeated flags stop with bounded
`FIXTURE_SELECTION_INVALID` diagnostics before state creation and never echo
arbitrary input. Effective order is roadmap requirements, prior admitted CLI
additions for that PR Cycle, then current additions; additions never subtract
requirements or transfer across PR Cycles. The normalized selection is saved
under the PR entry before a new attempt or provider effect, and each attempt
journal records its admitted list. Plain `grind run` after interruption keeps
admitted additions for the unfinished cycle. Malformed, contradictory or
displaced saved selection and conflicting fixture claims stop before provider
or check children; preserve and inspect state rather than guessing IDs.
Recovery uses the historical attempt/claim list, so a later additive selection
does not reinterpret an earlier smaller operation.

Explicit stopped PLAN/REPLAN resume (including finalized BLOCKER deferral) can
atomically add ordered suffix fixture IDs to the roadmap, optionally together
with appended allowed paths. Removal, reordering, insertion before an existing
ID, duplicates, earlier/started PR edits and active contract changes are
refused with old pins unchanged; future-only edits still require a real
supplemental prompt. Recovery hints are advisory, runnable hints retain
canonical invocation overrides including `--fixtures`, read-only Inspect hints
omit unsupported options so advertised commands parse, and hints do not
authorize execution. Public `run` and every eligible `resume` form admit valid
fixture selections through the fixed production runtime before a new Step
Attempt, worktree mutation or provider effect; invalid provider, declaration,
export, provenance, isolation, ownership or recovery inputs fail closed at that
boundary. Fixture-free work keeps its ordinary path and invokes no provider.

## Standalone fixture command failures

`grind fixtures list` is static and read-only; invalid declarations fail
configuration validation without provisioning, creating state or contacting a
provider. Public `grind fixtures check`, `start`, `stop` and `status` use the
shared standalone controller. `list`, `check` and `start` require valid current
TOML, and `check`/`start` confirm the configured roadmap `base-branch` and
trusted source before effects; malformed selection or configuration on those
admission paths fails before ambient reads, provider calls or a new operation.
`stop`/`status` accept an optional `--conf` syntactically but do not load
current TOML, and use the repo-wide standalone state root and saved pins
without requiring the original roadmap to authorize cleanup or reinterpret
edited or malformed TOML. They still refuse missing, unsafe, ambiguous, foreign
or uncertain saved evidence. External `start`/`stop` are refused; `check` may
qualify a declared borrowed fixture without administering it.

Internal standalone operations keep a separate repo-wide operator journal
under `${XDG_STATE_HOME:-$HOME/.local/state}/codegrinder/standalone/<hash>`
keyed by the canonical Git common directory, with its own `runner.lock`
lease. Common redacted codes are `FIXTURE_SELECTION_INVALID` (empty, duplicate
supplied/undeclared/invalid ID), `FIXTURE_CONFIG_INVALID` (missing declaration,
export collision, external start or unattested probe-only policy),
`FIXTURE_SOURCE_INVALID`/`FIXTURE_SOURCE_UNAVAILABLE` (trusted base cannot be
confirmed), `FIXTURE_OPERATION_EXISTS` (selected ID already has an active or
unresolved standalone start), `FIXTURE_OPERATION_NOT_FOUND` (missing standalone
record), `FIXTURE_OWNERSHIP_INVALID` (check-only, external or workflow-owned
claim cannot be stopped) and `FIXTURE_RECORD_INVALID`/`FIXTURE_CLEANUP_UNCERTAIN`
(displaced, malformed, symlinked, foreign-attached or uncertain ownership).
Stop and status use saved pins even after a current TOML edit or malformed
configuration and never load current TOML; do not repin from HEAD/TOML. Reconciliation recovers only proven newly created owned
resources from the original pinned spec/context and fresh provider inspection;
it never replays external probes or a start. A committed `READY` standalone
start survives restart and is not automatically cleaned. Public runtime diagnostics print only safe IDs, provider, purpose, saved
instance and operation phases, ownership, finite cleanup disposition, live
status and allowlisted codes, plus a syntactically valid `grind fixtures status
--conf PATH` or `grind fixtures stop IDS --conf PATH` recovery action; never
paste credentials or raw provider output.
A live `READY` is a bounded provider observation, not admission or cleanup
proof; malformed/uncertain records and external providers show live `UNKNOWN`.

The extended host-only `bash scripts/qualify-fixtures-e2e.sh` gate retains
E1-E7 and H8-H14, requires S15-S20 for standalone owned check/cleanup and
non-interference, requires N21/N22 for installed Codex/Pi workflows, and adds
P23-P29 for public run/resume admission, borrowed RustFS namespaces, public
standalone lifecycle, crash/foreign refusal and fail-closed diagnostics (29
mandatory cases). Results remain pending until independent orchestrator VERIFY
runs the script.

## Official external CLI reference

| Tool | Authoritative upstream reference |
| --- | --- |
| `uv` | [Installation](https://docs.astral.sh/uv/getting-started/installation/), [managing tools](https://docs.astral.sh/uv/guides/tools/) |
| `git` | [Installing Git](https://git-scm.com/book/en/v2/Getting-Started-Installing-Git), [command reference](https://git-scm.com/docs) |
| `gh` | [Manual](https://cli.github.com/manual/), [authentication status](https://cli.github.com/manual/gh_auth_status) |
| `codex` | [Codex CLI](https://developers.openai.com/codex/cli/), [authentication](https://developers.openai.com/codex/auth/) |
| `pi` | [Quickstart](https://docs.pi.dev/latest/quickstart), [providers](https://docs.pi.dev/latest/providers), [CLI](https://docs.pi.dev/latest/cli) |
| `grind` | [Configuration](CONFIGURATION.md), [Architecture](ARCHITECTURE.md) |

## Authentication suspension and token expiration

Use `grind auth check` for non-refreshing live status, or `grind explain -c state -d`
for the last saved checks, timestamps and suspension. UNKNOWN expiry is
normal when the CLI does not disclose expiry metadata. READY / LOCAL
means credentials appear available, not that the remote provider accepted
them. AUTHENTICATION_REFRESH_REQUIRED and AUTHENTICATION_PROBE_DEFERRED
are inconclusive while an agent is running; they must be resolved at a
safe refreshing boundary.

For AUTHENTICATION_EXPIRED, AUTHENTICATION_MISSING, AUTHENTICATION_REJECTED
or AUTHENTICATION_INVALID, reauthenticate using the affected CLI
(`gh auth login`, `codex login`, or Pi's interactive `/login` / provider
API-key configuration). For AUTHENTICATION_CHECK_TIMEOUT or
AUTHENTICATION_CHECK_FAILED, inspect connectivity, configuration and
CLI availability; do not assume expiry. For AUTHENTICATION_CHECK_UNSUPPORTED,
verify the installed CLI implements the documented options. For
AUTHORIZATION_DENIED, check required permissions rather than retrying
the login blindly. Resume with `grind run` after resolving the issue.
Never delete an attempt journal or reset a PR's attempt budget; ordinary
recovery still decides whether replay is safe.

## Project initialization failures

`grind init` creates only missing `grind.toml`, the packaged planning
authoring guide and supported templates in `.codegrinder/prompts/`. It never overwrites regular files
or repairs an existing configuration. `INIT_PATH_CONFLICT` means a
managed path has an unexpected type or a symlink component; inspect
the path and select a safe target. `INIT_PACKAGE_*` means the installed
seed resources are missing or invalid; reinstall Codegrinder from a
verified distribution. `INIT_IO_FAILED` means a filesystem operation
failed; correct the underlying issue and rerun. Previously completed
files are retained. `INIT_CONF_UNSUPPORTED` means initialization was
given a configuration-file option; use `grind init --dir DIR` instead.
After initialization, configure the roadmap path, customize the guide if needed and run
`grind explain` from the initialized directory.

## Supplemental prompt lookup

Run `grind explain -c prompts -d` with the same working directory, configuration and
roadmap as `grind run`. Check the lookup mode, the three resolved roots,
the supported directory/file structure, and the predicted effective
selection for the specific agent state. `NO MATCH` means the current
root lacks applicable filenames; `SHADOWED` means an earlier root
matched in `first` mode or an identical filename already won in
`cumulative` mode. Individual duplicate entries identify the winner. An existing empty state directory suppresses
that root's step-wide directory, so lookup continues to the next root
if there are no matching files. A matching empty file is intentional
suppression in `first` mode. Use `lookup = "cumulative"` to combine
applicable templates with distinct filenames across roots, not to combine
state and step-wide files within a root. A copied template from `grind init`
shadows lower-priority copies of the same name.

Check the **Aggregation order** subsection for the final numerical
`prompt-order` of each selected file. Ordering is applied after lookup;
it cannot make a shadowed file win. Equal orders preserve lookup order.
Header comments and directives are never included in the agent prompt.
For `PROMPT_HEADER_*` errors, correct the identified selected file and
line. Check delimiter placement, duplicate or unknown instructions, and
the integer syntax; comments containing colons must begin with `##`.
Do not work around a malformed selected header by relying on a
lower-priority duplicate.

`BLOCKED` indicates invalid selected path/file metadata, unreadable
selected content, or an invalid selected header. `grind explain`
inspects selected headers but does not render bodies or expand
variables, so a predicted successful selection may still fail on
unknown variables or other body-rendering errors. Inspect the attempt
manifest for the actual ordered sources and full-file fingerprints used
by a historical invocation. See
[Configuration](CONFIGURATION.md#optional-template-headers-and-aggregation-order).

## Prompt and handoff integrity failures

For `PROMPT_ARTIFACT_*`, `PROMPT_MANIFEST_*`,
`PROMPT_PAYLOAD_MISMATCH`, `HANDOFF_*`, or
`RECOVERY_PROMPT_*`, inspect the attempt journal and the private input
files reported by `grind explain -c state -d`. A missing or different digest,
unexpected path, conflicting immutable artifact, or unsafe file type
is a stop, not a cue to repeat coding. Restore only independently
verified original bytes or reconcile the interrupted workflow. The
existing attempt and recovery policies remain authoritative.

`HANDOFF_UNPINNED` can occur when upgrading a workflow whose active
plan or feedback predates integrity pins. Codegrinder does not blindly
adopt an existing file as trusted. Complete/reconcile the old workflow
using the original version or use an explicitly safe restart; do not
manually mint new pins from unverified files.

Pi no longer receives the prompt as a positional argument. Its
noninteractive JSON mode must support non-TTY stdin as described in
the [CLI documentation](https://docs.pi.dev/latest/cli). A local
transport failure or provider context limit still stops the workflow.
Do not expose the saved prompts or raw event files in operational logs.


## Recover a PUBLISH scope stop caused by LLVM profiles

A coverage-instrumented process can leave raw profile data in the worktree
during VERIFY. Even if every check passed, a new out-of-scope path prevents
publication. Check the saved scope error and confirm the listed paths are
coverage output. Keep the files in place. Do not widen Allowed Paths, stage
the files, change ignore rules or edit state.

If this is a correction to an existing open PR and **all** the reported
paths are untracked files named `default_<number>_<number>_<number>.profraw`,
you can authorize Codegrinder to preserve exactly those files in the
private artifact directory. Run from the original checkout after the
previous runner exits.

```bash
grind resume --conf out/grind.toml --pr PR-001 --quarantine-profraw
```

If the same PR also needs a [historical maintainer disposition](#resolve-a-recurring-review-finding),
include both options in **one** invocation. Replace all example values with
the original review's revision, local finding ID, full commit and scope.

```bash
grind resume --conf out/grind.toml --pr PR-001 --quarantine-profraw \
  --defer-historical-cause 5 'review-5:F2' \
  0123456789abcdef0123456789abcdef01234567 \
  'Only the original listener rebind observation from check 2.'
```

Codegrinder checks the failed pre-staging PUBLISH journal, published
branch, open PR, original successful VERIFY and every check result. It
requires both the exact stopped worktree and an exact match to VERIFY
with just the listed profiles excluded. Tracked files, links, other
scope violations and changed source all prevent admission.

The controller pins a manifest before moving files to
`artifacts/<worktree-label>/profiles-<publish-attempt>/`. It checks the
full unfiltered snapshot and normal scope again before retrying PUBLISH.
The old failed journal and all profile bytes are retained. If interrupted
after admission, use ordinary `grind run` with the original configuration.
A file must match its manifest in exactly one location. If reconciliation
fails, preserve both locations for investigation.

This option covers a pre-staging scope stop only. It does not change
where a repository's tests write profiles. Investigate the environment of
the coverage-instrumented child before changing that repository's runner.

## Resolve a recurring review finding

A reviewer can identify a previous fix that left an obligation open. The
first `incomplete_prior_fix` requires REPLAN to reassess the repair even
before the configured cycle threshold. When the next rejected review
explicitly links the same defect class to that incomplete fix, Codegrinder
sends the saved rejection to read-only BLOCKER before another REPLAN.
A proposed mitigation still needs an independent READY plan. When BLOCKER
returns `OPERATOR_REQUIRED`, ordinary run keeps the stop in place.

### Decide whether the missing evidence can be deferred

Inspect the private `blockers/<attempt-id>/decision.json` and the current
`feedback-N.json` under the PR's artifact directory. Run
`grind explain -c state -d --conf out/grind.toml` to locate the saved state.
Use the original review's `revision`, exact `review_findings[].id` and
`reviewed_head`. A local ID such as `review-5:F2` stays exactly that, even
if the history index displays `review-5:review-5:F2`.

If you have new evidence or a concrete in-scope repair direction, give it
to the planner at the recurring review stop. For example, after confirming
that the retained record exists, run

```bash
grind resume --conf out/grind.toml --pr PR-001 \
  --prompt 'Inspect the retained listener-owner record before attributing the bind failure.'
```

If a past failure lacks observations that can no longer be recovered, a
maintainer may explicitly defer **only the historical cause**. Identify
the affected cases precisely. Preserve their identities, all available
evidence, the exact gaps and `UNKNOWN` causes. A later pass proves nothing
about the original cause. Require tested diagnostics that distinguish a
future recurrence, correction of every demonstrated defect, fresh mandatory
verification on the final candidate, independent review and hosted CI.
New evidence or a recurrence requires renewed investigation. A disposition
cannot classify an event as flaky, pre-existing, environmental or fixed,
relax a binding requirement or resolve a different issue in the same review.

### Record the decision and continue

Wait for the previous runner to exit. In the original checkout, substitute
the actual PR, revision, **local** finding ID, full reviewed commit and
scope for these example values.

```bash
grind resume --conf out/grind.toml --pr PR-001 \
  --defer-historical-cause 5 'review-5:F2' \
  0123456789abcdef0123456789abcdef01234567 \
  'Only the original listener rebind failure from check 2. Exclude the child-process defect and later failures.'
```

The same command works during an upgrade when coding has advanced past
the rejection and the runner was interrupted, for example during VERIFY.
Codegrinder reconciles the interruption first. It can attach the decision
to a continuing REPLAN, CODE_FIXUP, VERIFY, PUBLISH, REVIEW or pending
rejected review join. The current stage and counters are preserved.
At a recurring review stop, only a finding triggering that stop is
eligible. Explicit input returns to the already allocated REPLAN. Other
stops retain their own recovery paths. No correction file, force reset,
roadmap edit or manual state change is needed for this option.

The option requires `--pr`. Use it separately from `--prompt`, `--prompt-file`,
`--ci`, `--fixtures`, decomposition and base reconciliation. Use nonsecret
case names because command arguments may appear in shell history. Read
`grind explain -c state -d` with the original configuration to check
the recorded decision count. Only the selected PR runs. After it merges,
use ordinary `grind run --conf out/grind.toml` to continue in roadmap
order, including any suspended parents.

A mismatched commit, missing or changed evidence, an unrelated finding
or a conflicting decision is refused. Recheck the original pinned feedback
and decision before proceeding. Keep existing records intact. If the
BLOCKER budget is exhausted, raise `steps.blocker.max_attempts` in the
original configuration and run again. Never substitute a different
finding ID to get past a refusal.

## Resume a stopped review or hosted CI gate

A completed `REVIEW_STOP` is not an adapter crash. It means the reviewer cannot design a safe correction within the binding contract and authorized paths without an indispensable operator decision or prerequisite. Critical defects that can be repaired within scope require CHANGES_REQUIRED instead.

For a fresh eligible STOP, Codegrinder automatically invokes the same read-only BLOCKER step used for planning blockers. It uses the effective planning agent configuration by default, with a separate shared blocker attempt count; `[steps.blocker]` is optional. The agent examines the exact pinned STOP response and unchanged published HEAD, and proposes a compatible mitigation or defers. Mitigation returns to fresh independent REVIEW; only that review and subsequent REPLAN can authorize corrective coding. The original STOP is never rewritten, and no merge or CI waiver follows from mitigation. The handler does not wait for or cancel hosted CI.

If the handler returns OPERATOR_REQUIRED, inspect the printed path `artifacts/<worktree-label>/blockers/<attempt-id>/decision.json` in the local state directory. Resolve the specific missing decision or prerequisite first. A second STOP on the same HEAD, unavailable handler/review budget, or unverified evidence also prevents further automatic handling. For a remaining eligible review stop (including earlier-version stops) or an eligible CI stop, retain the original checkout and state directory and explicitly request reconciliation:

```bash
grind resume --pr PR_ID --ci
```

Do not use `--force`, remove `state.json`, reset attempt counts, or manually mark the previous review PASS. Valid operational configuration changes may take effect on future attempts. The original audit, attempt admissions, plan and worktree must be intact; the old review process must have exited. Codegrinder checks that the same open PR, base, local HEAD and remote branch agree. It then re-enters `WAIT_CI`; the old review remains STOP. Missing/pending checks wait without agent admissions. With a pinned review PASS, all required passing checks lead directly to WAIT_MERGE, without spending another review attempt. A legacy pre-review checkpoint or resumed REVIEW_STOP still requires fresh review. SHA-bound actionable failed-job evidence leads to REPLAN within the remaining budgets. For `CI_OPERATOR_REQUIRED` (e.g. exhausted automatic cancellation retries, skipped, unknown or infrastructure-only failure), resolve the external issue or rerun the required GitHub workflow, then use the same command. `CI_STATUS_UNAVAILABLE` stops after bounded read retries; restore connectivity and use `--ci`. A failed identity or evidence check requires manual reconciliation rather than an override.

If interrupted after recovery admission, continue with ordinary `grind run` using the original inputs. The original failed/stopped journal and raw reviewer response remain unchanged. Any subsequent reviewer receives its own attempt-specific raw output directory.


### Recover from an unexpected hosted CI cancellation

With a pinned review PASS, Codegrinder automatically requests at most two full
reruns per published HEAD, only for completed cancelled GitHub Actions runs
verified to belong exclusively to the same PR, repository, branch and SHA.
An aggregation gate that fails because a child was cancelled is eligible when
the workflow itself is cancelled and no actionable source failure is found.
A new or active replacement run is observed instead. Required skipped checks
alone do not establish cancellation; an ordinary failed test still goes to
REPLAN. A rejected review never triggers this retry path.

If a request cannot be confirmed, the private attempt journal and
`state.json` retain its run ID, run attempt and INTENT/REQUESTED/UNKNOWN state.
Codegrinder will not repeat that uncertain request. It waits for refreshed
checks, with at most twelve stale terminal-check polls per HEAD. Normal
pending checks use the ordinary CI wait. If the budget is exhausted or the
run cannot be positively identified, Codegrinder stops with
`CI_OPERATOR_REQUIRED`. Inspect the PR's checks and rerun the affected
workflow explicitly if appropriate. For example, replace RUN_ID and
OWNER/REPO with the observed GitHub Actions run and repository:

```bash
gh run rerun RUN_ID --repo OWNER/REPO
grind resume --pr PR_ID --ci
```

Retain any original `--conf` and other workflow overrides. Explicit resume
does not reset the automatic retry budget; it re-enters the CI gate to
observe live evidence. A new published HEAD has a separate retry budget.
Neither automatic nor manual reruns consume agent attempts or waive CI.

### Concurrent review and hosted CI

A log saying independent review passed and waiting for required hosted CI means **no merge action is requested**. A review rejection may briefly enter `WAIT_CI` to collect completed failed-job observations and cancel obsolete runs. A failure that occurred before the required aggregate job completed can appear in the same corrective feedback as the reviewer plan. Check `grind explain` for the current recovery action; private attempt journals retain the exact review decision reference, observed failed jobs, bounded log excerpts, diagnostic availability and cancellation results. The cancellation is best-effort, never a force-cancel, and only uses positively matched same-repository, exclusive-PR, same-HEAD runs; missing association or incomplete diagnostics leaves the run alone. A cancelled or still-running job is not a failed test. Codegrinder cannot guarantee collection of failures that had not occurred or were not observable before cancellation. Replanning does not depend on successful cancellation, and the next published HEAD gets a fresh review and required CI gate. If the runner crashes after recording review, ordinary `grind run` reconciles the pinned decision without another agent attempt. An uncertain cancellation request is journaled and never blindly repeated.


## Continue after attempt-budget exhaustion

The attempt limit is an operator-controlled ceiling, not an irreversible terminal failure. For example, if a completed review or hosted CI rejection requires another correction cycle but the planning count is eight of eight, the recovery hint may read:

```text
Recovery: ATTEMPT_BUDGET_EXHAUSTED
  PR: D04-B | Stage: BLOCKED
  Next action: Increase the following limits in grind.toml (or your --conf file): steps.plan.max_attempts = 9 (or higher). Then run the command below. Existing attempts and feedback are preserved.
  Recommended command: grind run --pr D04-B --merge-mode auto
```

Edit the existing `[steps.plan]` table to set `max_attempts = 9` or another supported larger integer. If the hint also identifies code or review, increase those limits as well: the next correction round needs a slot in each. Do not add duplicate TOML tables, edit state files, or use `--force`. Valid model and routing changes may be made at the same time. An inherited blocker limit may rise with the planner's limit. `grind explain` shows whether the new configuration is compatible and the budget continuation is ready. Execute the printed `grind run --pr ...` command from the original checkout; explicit options are retained.

A compatible increase preserves the old limit snapshot, admissions, attempt IDs, correction counter, branch, worktree and PR. The controller verifies the saved stop, immutable journal, worktree fingerprint, scope and publication identity before restoring the denied step or allocating the pending corrective plan. New blocked correction cycles preserve both review and CI evidence before checking budgets. Older negative reviews with an intact pinned review plan and older CI failures with intact failed-job evidence can be recovered without repeating the reviewer. A legacy local-check failure may need to repeat the deterministic checks on the unchanged worktree. Missing or ambiguous historical evidence, a live/unknown worker or an exhausted maximum of 100 still require reconciliation. This is not a way to waive a semantic `PLANNING_BLOCKED` or `REVIEW_STOP` decision.

### Duplicate required CI check names

A push and a pull request can trigger separate jobs with the same required
check name for the same published commit. Codegrinder retains all observations
instead of choosing the last one. For duplicate names it verifies the linked
GitHub Actions runs and current-attempt jobs against the repository, branch,
HEAD and applicable PR association. Every observation must pass; pending
checks defer qualification, and a completed failing, cancelled or skipped
check cannot qualify a merge. Unverified or stale identity stops safely.

A previously saved `CI_CHECK_NAME_AMBIGUOUS` WAIT_CI failure can be continued
with the upgraded CLI after checking that the original publication remains
valid:

```bash
grind resume --pr PR_ID --ci
```

Retain the original `--guide`, `--conf`, roadmap and merge-policy overrides
where applicable. This also applies to `CI_CHECK_IDENTITY_UNVERIFIED` after
resolving the identity problem. The locked resume validates the failed poll
journal, unchanged worktree, publication and pinned planning/coding evidence.
The previously pinned review verdict is preserved, not replaced by an assumed
PASS. Do not edit state or force a new PR Cycle. After the selected PR merges,
ordinary `grind run` can continue the roadmap.

### Recover a failed merge request

If an earlier CLI reports `COMMAND_FAILED(1): gh pr; stderr=GraphQL:
Auto merge is not allowed for this repository (enablePullRequestAutoMerge)`,
upgrade to the merge-reconciliation implementation. Codegrinder no longer
requires GitHub auto-merge for a directly mergeable PR. Verify squash merging
and runner permissions, then continue using the original checkout and guide:

```bash
grind run
```

Retain any original `--guide`, `--conf` and other necessary options. The same
command recovers an eligible `MERGE_REQUEST_FAILED`,
`MERGE_REQUEST_UNCONFIRMED`, `MERGE_STATUS_UNAVAILABLE`,
`MERGE_CAPABILITY_UNAVAILABLE` or `MERGE_SQUASH_DISABLED` checkpoint after
correcting the cause. It preserves the failed attempt audit, requires the
pinned independent review and hosted CI receipts, verifies the unchanged
worktree and exact live PR, and re-enters WAIT_MERGE. If GitHub already
merged the accepted HEAD, the next poll confirms it without another request.
Normal run continues the whole roadmap after that PR merges.

An old checkpoint without the pinned review/CI pair is not authorized for
automatic merge recovery. A changed HEAD, conflicting publication, invalid
audit or unresolved worker is a safety stop, not permission to edit state.


### Recover from a coding provider outage

When a supported coding adapter positively identifies a transient provider
failure, Codegrinder saves the failed attempt and waits for availability.
For Pi, its own completed internal retries are evaluated first. The
orchestrator then logs PROVIDER_BACKOFF_START, PROVIDER_BACKOFF_WAIT and
PROVIDER_RECOVERED; it does not repeatedly run the full coding agent to
test service availability. A model availability probe before launch in any agent stage can also
enter this recovery path, on Codex or Pi. A failed probe spends no agent
attempt slot. For a slow model, independently configure
`[workflow.preflight].timeout_seconds` (default 90 seconds), rather than
increasing the coding deadline or attempt budget.

For an unlaunched preflight, the original stage is restored only after
normal locked recovery establishes its journal, absence of agent admission,
unchanged worktree and pinned inputs. For a launched coding failure,
normal locked recovery checks establish the prior process exit, journal,
worktree and publication identity. If the
worktree matches its original baseline, retry the same coding step with
the approved plan. Otherwise, preserve in-scope partial changes and
replan. A fresh coding report and all normal gates remain required.

If you interrupt a wait with Ctrl-C, keep the checkout and workflow state
intact. Restart with the same configuration and roadmap:

```bash
grind explain -c state -d
grind run
```

An interrupted active window retains its saved deadline and next scheduled
probe. Time elapsed while Codegrinder was stopped counts against that
window. When the saved window is exhausted, Codegrinder stops with
PROVIDER_BACKOFF_EXHAUSTED and retains the exact original failed checkpoint.
Run again after exhaustion to begin a fresh bounded window; no state
reset, force, branch replacement, or repeated guide override is necessary.
If the outage recurs at the same logical step and identity after a successful
probe but before a valid coding report or successful new preflight (for
read-only steps), the saved window is not reset. Existing attempt
limits still apply. If exhausted, increase the applicable max_attempts
before retrying.

A non-transient or unclassified failure is not a reason to keep probing.
Follow the error's normal recovery instructions; preserve evidence if
admission is refused. This policy does not fix a broken provider, grant
credits, retry authentication failures, or select another provider.


### Recover a terminal coding turn with corrected planning instructions

A Codex `CODEX_CODING_TURN_FAILED` stop is not evidence of a transient
outage and does not authorize repeating the original coding request. The
error can represent a provider restriction. Inspect the failed attempt's
private stdout/stderr, confirm the legitimate authorized scope, and resolve
any provider restriction through its approved process before proceeding.
Prepare a UTF-8 file (`correction.md`) describing the actual corrective
planning work. Do not use a provider change to circumvent a rejection.

From the original checkout, retaining the same roadmap and guide, use:

```bash
grind explain -c state -d --conf out/grind.toml --merge-mode auto
grind resume --pr PR_ID --prompt-file correction.md --conf out/grind.toml --merge-mode auto
```

Replace PR_ID with the saved roadmap identifier. With a unique eligible
stopped PR, `--pr` may be omitted. The correction is required even when
the failed worker made no edits. Codegrinder validates the old terminal
journal, exited process, pinned plan and feedback, publication identity,
allowed paths and remaining budgets before admitting a new REPLAN. It
preserves the original PR, branch, worktree, consumed attempts and failed
audit, and pins the operator correction in the new feedback. The planner
must independently produce a revised valid plan or return BLOCKED; an
unchanged plan is rejected. No failed or intermediate coding report can
authorize verification. All ordinary verification, review, hosted CI and
merge gates still apply. After an admitted correction is interrupted,
ordinary `grind run` revalidates the saved admission and continues it.

### Update operational coding configuration between attempts

The same `grind.toml` may be edited between invocations: change
`max_attempts`, the default coding adapter/model/provider/reasoning effort,
or any `[[steps.code.overrides]]` threshold and identity. Routing is
one-based and evaluated against the next unconsumed coding attempt, not
the current fixup revision or a reset counter. For ordinary recoverable
coding failures, run `grind run` after correcting the cause; for an
unclassified terminal turn, use the explicit corrected-planning path
above. Configuration changes alone never authorize a prohibited request,
an unsafe checkpoint, a new PR, or automatic provider fallback.

For example, for an ordinary non-policy coding failure at attempt 5,
a limit of 12 and a future override beginning at attempt 10 leave attempts
1–5 unchanged; attempt 6 uses the current default, and attempts 10–12
use the matching override. Every admitted attempt retains its original
identity, configuration revision, ordinal, limit and prompt provenance.


### Diagnose a failed coding invocation

Use the local, read-only diagnostic command before attempting recovery:

```bash
grind diagnose --pr PR_ID --conf out/grind.toml
grind diagnose --pr PR_ID --attempt PR_ID-00000021 --conf out/grind.toml
```

Replace PR_ID and the attempt identifier with the saved workflow values.
Use the same repository and resolved roadmap as the original execution;
`--roadmap PATH` can override TOML. By default the command selects the
latest failed coding attempt from the PR's recorded step-result history,
even when the current checkpoint is a later REPLAN or BLOCKER. Specify
`--attempt` to inspect an older failure in that cycle.

The JSON report identifies the historical adapter, attempt, stage,
normalized failure code, local journal, original pinned plan and prompt
manifest, and transcript paths. It recognizes explicitly disclosed
provider safety notices in structured root terminal events and reports
aggregate recorded activity without command arguments, tool output, raw
prompts or arbitrary provider text. The original private transcript is
retained. A generic notice does not disclose which operation triggered
a provider's internal decision: trigger and affected scope remain UNKNOWN.
Missing, malformed or unsafe evidence is reported without assuming a cause.

The local inspection is deterministic. For a recognized security notice
only, the CLI additionally requests one bounded advisory explanation from
the historical supported adapter, using its recorded CLI, provider
(where applicable), model and reasoning effort and the operator's
current provider account configuration. The dispatcher invokes an
optional adapter capability, not a hard-coded vendor. Codex uses an
ephemeral read-only diagnostic session; Pi uses a no-session, no-tools
invocation and validates the returned provider/model identity. Adapters
without the capability report unavailability; no substitute is selected. The separate ephemeral, read-only diagnostic session receives
the recognized provider notice, failed stage, verified plan/prompt provenance
and aggregate trace metadata. The original frozen plan, prompt and full
traces remain available at their verified/local artifact paths for authorized
provider review; they are not automatically resubmitted to the model.
The assessment explains what the notice and available evidence establish,
what remains unknown, and official resolution options. Its response is a
model assessment, not privileged access to the provider's classifier,
account status or authorization decisions. The assessment has a strict
structured response: a summary and a `findings` array of individually
identified entries with severity, category, certainty, description,
evidence references and recommended resolution. Codegrinder validates
the response locally, including unique IDs and allowed evidence labels;
it never treats the findings as review verdicts or coding instructions.
If unavailable, invalid or refused,
the local report remains available and no alternate provider is tried.
Use `--local-only` to avoid this remote call. Ordinary failures remain
local-only automatically.

All diagnostic identity overrides are optional. For a historical Codex
failure, for example:

```bash
grind diagnose --pr PR_ID --provider codex --reasoning_effort xhigh
```

`--adapter` selects the CLI, `--provider` selects the upstream provider
for Pi, and `--provider codex` is shorthand for `--adapter codex`.
`--model` and `--reasoning-effort` (also `--reasoning_effort`) override
the advisory model and effort. Compatible unspecified fields retain
their historical values. Changing adapter or upstream provider requires
an explicit model; Pi requires a provider. Invalid combinations and
overrides combined with `--local-only` are rejected. The JSON report
retains `historical_agent` and separately records the advisory
`requested_identity` and `identity_source`. Overrides do not modify the
original evidence, TOML, or coding/resume settings and cannot authorize
continuation. Only the same bounded advisory notice and non-operational
metadata are sent, regardless of the selected diagnostic identity.

Diagnosis spends no workflow attempt budget, does not run GitHub checks,
modify the worktree or state, retry the request, probe restrictions,
choose a fallback provider, or grant permission to continue. The command exits successfully when it produces a
report, not when the failed implementation is qualified. Resolve provider
restrictions through the provider's approved process. Existing recovery
admission and mandatory qualification remain unchanged.

### Historical closed PRs on a reused branch

Publication selects the latest PR (highest repository-assigned PR number)
for the branch, independent of the order returned by GitHub. Older closed
PRs no longer make a newer matching open PR ambiguous. Recorded PR
numbers, base, head, repository and local verification evidence still
have to agree. Multiple live PRs, incomplete query results and conflicts
still stop.

If a fresh, unbound cycle encounters only closed/unmerged history on its
branch, it may publish a new PR when the old origin branch is absent.
Codegrinder does not delete or reopen a historical PR, force-push, or
reuse a previously merged PR. A previously bound publication is never
silently switched to a different PR.

For an existing initial PUBLISH stop with
`PUBLISH_PR_IDENTITY_MISMATCH`, no saved PR or publication intent, and
the old branch already absent, use ordinary `grind run` with the same
checkout, roadmap and configuration. Recovery checks the original
failed attempt and unchanged successful VERIFY evidence, confirms that
the live PR history is exclusively closed/unmerged, and restores PUBLISH.
All original journals are retained. If evidence or the remote ref
conflicts, reconciliation is still required. Review and CI remain
mandatory for the new published HEAD; this does not resolve any separate
provider restriction.


### Reconcile a published PR with an advanced base branch

When GitHub reports a conflict at WAIT_MERGE, Codegrinder stops with
`BASE_RECONCILIATION_REQUIRED`. Stop an older runner that is still waiting
for mergeability with Ctrl+C. Do not resolve the conflict in GitHub's editor,
rebase the published branch, force-push, reset the worktree or edit state.json.
From the original checkout, using the same configuration and roadmap:

```bash
grind resume --pr PR_ID --reconcile-base
grind resume --pr PR_ID --reconcile-base --prompt "Preserve both the feature and the new base contract."
grind resume --pr PR_ID --reconcile-base --prompt-file reconciliation.md
```

Choose one invocation. The optional existing prompt flags are mutually
exclusive; they provide bounded UTF-8 instructions for the corrective planner.
They do not authorize scope expansion, changing the roadmap or skipping checks.
The explicit PR must be the next incomplete roadmap PR. An already admitted
reconciliation interrupted during preparation continues with ordinary `grind run`.
If the new REPLAN itself returns `PLANNING_BLOCKED`, the base is already
prepared. Resolve that new blocker and use `grind resume --pr PR_ID
--prompt-file correction.md` with the original configuration. Omit
`--reconcile-base` on that continuation.

A conflict is optional. For example, if the published PR stopped with
`PLANNING_BLOCKED` during REPLAN because a check lacked diagnostics and
the base now supplies them, use the original checkout and configuration.

```bash
grind explain -c state -d --conf out/grind.toml
grind resume --pr PR_ID --reconcile-base --conf out/grind.toml \
  --prompt "Preserve the merged diagnostics. Reassess the blocker and require fresh evidence from every check."
```

This path accepts a completed blocked REPLAN directly or through a
completed BLOCKER decision of `OPERATOR_REQUIRED`. The PR must still be
open at the recorded head. Codegrinder validates the original planning
and decision evidence and preserves edits matching that REPLAN baseline,
including untracked files within Allowed Paths. A file with both staged
and unstaged edits is refused. Leave later edits intact and investigate
any mismatch. A blocked initial PLAN, an unpublished PR, an unrelated stop
or exhausted attempt budget cannot use this path. If the base already
belongs to the published head, use the original recovery guidance.

### When VERIFY fails while incorporating a base update

If the published PR has a staged reconciliation and a completed check
stopped with `VERIFY_CHECK_UNCLASSIFIED` or `VERIFY_ENVIRONMENT_FAILURE`,
leave the staged tree intact. Choose the recovery that matches the evidence.

- Use `grind resume --pr PR_ID` to investigate an eligible saved environment
  failure on the pinned target without a correction file.
- Use `grind run` to keep the pinned target. An eligible unclassified check
  can reach the read-only BLOCKER even if the prior runner logged
  `VERIFY_BLOCKER_SOURCE_INVALID`. Repeat limits still apply.
- Use `grind resume --pr PR_ID --prompt-file correction.md` for a diagnosed
  in-scope repair on that same target.
- If a required upstream change has since merged, use the
  `--reconcile-base` command above **before** retrying the failed VERIFY.
  Codegrinder checks the old receipt and failed attempt, fetches a newer
  descendant and preserves the staged work. The correction planner gets
  the old failure evidence and the new base. Every gate runs again.

Keep the original options for each command. A refresh requires the direct
stopped VERIFY checkpoint, a recorded exit of 1–123, the same open PR and
an unchanged candidate. An active or deferred BLOCKER has its own recovery
instructions. After a refresh is admitted, use ordinary `grind run` for
interruption recovery. Never reset the index to update the base.

### Other eligible checkpoints

The other supported checkpoints require a clean worktree at REVIEW,
WAIT_CI after independent review PASS, WAIT_MERGE, or a recorded
base-conflict stop. Unproven workers, another active PR, conflicting
publication identity, pending merge requests and rewritten base history
prevent admission. Reconciliation requires Git's `merge-tree --write-tree`
support (Git 2.38+).

Codegrinder fetches and pins the exact new base, retains the old published
HEAD, and prepares a three-way merge candidate. It starts one ordinary
Correction Cycle: REPLAN, CODE_FIXUP, VERIFY, PUBLISH, REVIEW, WAIT_CI,
WAIT_MERGE. It validates changes relative to the pinned base so inherited
base-only paths are not mistaken for unauthorized coding edits. All
conflicts and subsequent edits must respect Allowed Paths. The verified
candidate is published as a new two-parent commit on the same branch and
PR; no history rewrite. Previous qualification is retained as historical
evidence, not accepted for the new SHA. All normal local checks, independent
agent review and hosted CI apply. With auto merge, successful qualification
merges and continues the roadmap without another human approval; manual
merge mode and GitHub branch protections still apply.

If interrupted after admission, run `grind run`. Exact pre/post preparation
evidence and journaled publication intent permit restart; an ambiguous
partially applied tree or changed ref requires investigation, never a reset.
Attempt limits still apply. If a later base advance causes another conflict,
qualify the current candidate first, then explicitly reconcile again.

### Restart after a completed PR has historical closed predecessors

At startup, Codegrinder revalidates completed PRs before continuing a
dependent PR, including a saved `WAIT_CI` checkpoint. Publication and
completion reconciliation select the latest matching PR by GitHub PR
number. An older closed, unmerged PR on the same branch does not obscure
a newer merged PR. The latest PR must itself be merged to the configured
base, with valid merge evidence matching any recorded PR number, URL,
merge commit and accepted HEAD. Codegrinder does not fall back to an older
merged PR if the latest is not merged, replace conflicting recorded
evidence, or accept ambiguous live/truncated history.

For a previously affected `MERGE_EVIDENCE_AMBIGUOUS_OR_MISSING` restart,
upgrade Codegrinder and execute ordinary `grind run` from the same
checkout with the same roadmap and configuration. The dependent PR's
saved checkpoint, worktree, attempt counts and CI/review gates are
unchanged. If a genuine identity conflict remains, stop and reconcile
that conflict rather than editing state or using `--force`.
