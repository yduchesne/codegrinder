# Codegrinder relay roadmap

version: 2
roadmap-revision: relay-r1
base-branch: main
command-timeout-seconds: 7200
merge-mode: auto
required-checks:
- quality

<!--
Distinct workstream, not associated with a product version, milestone date,
or scheduled execution. version: 2 is the mandatory roadmap parser format;
roadmap-revision identifies this document, not a release of Codegrinder.
All implementation items are PENDING. Merge the requirements documentation
PR before selecting this roadmap explicitly; keep the existing grind.toml
and active roadmaps unchanged. The operator will select it at a later stage.
Normative project inputs for this workstream: REQUIREMENTS.md, ARCHITECTURE.md,
AGENTS.md and the effective PR planning authoring guide. Reinspect actual main
before every plan and reconcile intervening changes; do not silently expand
scope or relax checks. The existing quality job and mandatory security,
coverage and fixture gates remain in force. New host-only gates belong to
independent VERIFY and require retained pass evidence on the actual candidate.
For all new repository-owned automated qualification scripts implement the
version-1 CODEGRINDER_CHECK_ARTIFACT_DIR/result.json contract and standalone
operation. These result/evidence requirements apply to automated checks only,
not the discretionary manual real-reboot walkthroughs below.
All Linux systemd installer/setup and test actions address the current non-root
user's existing systemd user manager, never a system-wide manager or another UID.
No sudo, passwordless sudo/NOPASSWD, elevation, credential prompts, stored
passwords or Polkit/security-policy changes. For systemctl use --user,
--no-ask-password and --no-pager where applicable; direct D-Bus requests also
prohibit interactive authorization. Bound commands, service-manager requests,
waits, and cleanup with timeouts; close stdin for automated subprocesses.
Operator-provided prerequisites: functioning systemd (enabled in WSL), an
already-running user manager and accessible verified user D-Bus for the current
UID, and existing linger configured when needed for unattended startup. Use
read-only probes (e.g. systemctl --user --no-ask-password --no-pager list-units,
loginctl show-user for the relevant user's Linger property) before mutation.
Fail promptly with actionable nonzero prerequisite/permission/ownership errors
without retrying with privileges; never create/authenticate accounts, start a
missing user manager, provision the host, alter linger or security policy as
part of installer/test setup. Managed-service activation remains explicit.
RELAY-09 establishes the common unprivileged check pattern for subsequent PRs:
mock/fake boundaries in unit tests, agent-safe static shell/unit validation
(bash -n and systemd-analyze --user verify of rendered candidate units where
supported/available), then independent host-only actual-user-manager tests.
Report a missing optional static tool honestly; fake-manager tests are not
proof of a real manager. Reserve unique fixture unit names, private state and
runtime user unit locations, verify own UID/unit/lifetime before mutation, and
clean only owned resources in bounded error-safe cleanup. Exercise persistent
installer install/reinstall/uninstall for real using a dedicated pre-provisioned
non-root account or genuinely isolated harness-only fixture unit assets/names
under the actual manager's unit search path. Changing HOME alone does not
isolate an existing manager; never replace or uninstall production units to
qualify installation. Refuse on missing/conflicting isolation or ownership.
Never affect unrelated services, active real Workflows, credentials, or reboot
the host during an automated check.
Relay delivery is limited to the standalone relay, authenticated MCP interface,
local configuration and systemd integration. Independent real local MCP and
installed-host process/service qualification is mandatory. RELAY-09 is separate
optional convenience tooling for systemd deployment of an existing Codex Remote
installation, with no relay dependency. Codex CLI/Remote Control installation,
authentication and host pairing are operator prerequisites, assumed completed
on target hosts before implementing RELAY-09; not coding-agent tasks or CI
account prerequisites. Deliver RELAY-09 first in roadmap order
so operators can remotely monitor, troubleshoot and resume independent grind
processes using Codex Remote before any relay implementation. Any future
Codex Remote capability that can operate without the relay belongs before
relay-dependent work; preserve independent component contracts. The PR
identifiers remain stable; document order determines execution priority.
Deliver automatic post-OS-reboot recovery next, before relay-dependent work
(R-18, R-19). RELAY-09-A provides optional Windows/WSL2 boot tooling; then
RELAY-10 through RELAY-10-B establish checkout-wide exclusion while retaining
per-roadmap history, RELAY-01/01-A and RELAY-05 extract shared pure Python
invocation/inspection/execution APIs, and RELAY-11 through RELAY-11-C deliver
durable opted-in execution intent, locked prior-boot recovery, systemd boot
integration and independent installed-host qualification. These are all core or
operator-side capabilities that do not require a relay or MCP listener, or a
connected Codex Remote. Do not defer proof of checkout exclusivity until relay.
No automatic worker restart, generic command replay, operator-held Workflow
resume or new Workflow selection is implied by post-reboot recovery.
No ChatGPT plugin, external tunnel, new remote infrastructure, AI harness binary
installation or account/mobile acceptance is in scope for relay qualification.
An external client may use MCP without becoming a Codegrinder dependency.
The CLI and MCP tools share the same transport-independent Python application
API (R-15); incremental extraction in RELAY-01/01-A and RELAY-05, not CLI subprocess
wrapping or a second workflow engine. Independent worker execution is retained.
R-16 requires a versioned persistent operation protocol, file registry and
transient systemd user worker supervision; no live worker IPC service.
R-17 requires checkout-wide execution exclusion for all invocation paths.
R-18 requires explicitly armed, prior-OS-boot interruption recovery into the
same authorized ordinary run invocation, with exact existing recovery and
budget guards. R-19 is optional host-side WSL boot integration; no Windows
auto-login or reboot of a production or CI host. These capabilities are not
relay operation retries, and an old relay operation is never redispatched.
PowerShell substitute tests require an operator-provided supported pwsh. Actual
Windows Task Scheduler/WSL startup, native Linux or Windows real-reboot
recovery, and paired Codex reconnect checks are discretionary manual tests on
operator-approved disposable hosts. Deliver simple documented walkthroughs
with exact supported commands, prerequisites and expected/negative outcomes;
actual execution is optional and never a CI/VERIFY/merge/dependency gate. No
formal handoff, receipts, artifacts, recorded evidence submission, signoff or
reboot automation is required for these procedures. Mandatory automated tests
still simulate boot-identity transitions while exercising real process/systemd
boundaries and retain their ordinary result evidence. Do not infer a real boot
or paired-host pass from a substitute, or treat a discretionary unperformed
walkthrough as an automated check failure.
Sizing: each PR has one dominant architectural concern, focused tests and
explicit non-goals in addition to the existing repository-wide gates. Suffix
items are independent planned PRs, not correction cycles. The original IDs
are retained as the first slice of their groups; downstream dependencies
refer to the last slice providing the required capability. Intermediate
internal components must not expose an unqualified or unsecured public
interface, change Workflow behavior prematurely, or defer a safety invariant
needed by an already-enabled path. Preserve the complete approved contracts
in REQUIREMENTS.md and ARCHITECTURE.md; each PR delivers only its assigned
slice. New private module path names may be chosen within the authorized
package/subpackage; no unrelated refactor, new dependency, CI or workflow
change without a justified in-scope need and the corresponding Allowed Path.
The planner must examine actual main and STOP for unapproved architecture,
unsupported required interfaces or missing safety prerequisites; do not
downgrade qualification. If a slice still combines independent architectural
problems, propose a further operator-reviewed decomposition before coding.
Update docs/TERMINOLOGY.md where the AGENTS.md conceptual vocabulary rule
applies. Substitution-based tests are not live provider/host evidence.
-->

## RELAY-09: Ship optional Codex Remote systemd installer and uninstaller

### Status
pending

### Goal
Provide separately installable Linux systemd user-service tooling for an existing authenticated and paired Codex Remote installation (R-14; architecture section 2). **Operator prerequisite:** assume that, before work on this PR starts, the operator has already installed the supported Codex CLI/Remote Control, authenticated and paired the intended development host. The implementation must preserve that setup. Installing Codex, account authentication and pairing are not coding-agent tasks, acceptance actions, or required live credentials in its environment. This is an operator convenience, not an adapter or relay integration. It has no dependency on the relay implementation and is the first delivery item: enable remote monitoring, troubleshooting and resumption of standalone grind processes through the existing Codex Remote host connection before implementing the relay. No relay listener or MCP registration is needed. Any future independently operable Codex Remote functionality must also precede relay-dependent work.

### Dependencies
- none

### Acceptance
- Ship a `codex-remote.service` user-unit template and the required `scripts/sysd-codex-remote-setup.sh [--help | --install | --uninstall | --status]` utility, matching the common setup-script convention in R-14 and architecture section 7.3. Accept exactly one option; no arguments displays help; unknown/conflicting options fail with actionable nonzero errors. The read-only status action reports installed/enabled/runtime state separately from native daemon health, explicitly identifying unknown/unavailable health. At planning time verify the current supported Codex CLI Remote Control lifecycle, appropriate systemd unit type and pairing-state behavior using upstream documentation/source; use the supported foreground path if suitable or native managed-daemon start/stop with correct health semantics. Document supported CLI versions/limitations; refuse an unsupported CLI, unresolved executable or conflicting unmanaged daemon/unit with actionable diagnostics. Preserve the existing non-root user's HOME, effective CODEX_HOME, required PATH, credentials and pairing identity; use resolved paths, safe systemd escaping and journal logging. Do not install/update Codex, perform login or pairing, or embed secrets in a unit.
- Installation is opt-in and idempotent, installs/reloads only its own user unit, and does not start/enable it; operator activation and any separate, prerequisite linger provisioning stay outside the setup script. Apply the common unprivileged and noninteractive preflight/check pattern; never attempt to provision the user manager or authenticate on behalf of the user. Uninstallation is idempotent, stops/disables and removes only the managed unit, reloads the manager, and preserves the Codex binary, configuration, authentication, pairing and session data. No dependency or lifecycle coupling with the relay service or independently supervised grind Workflows. Document host-by-host installation, safe transition from manual operation, explicit start/stop/restart/enable/disable, actual daemon health (not merely active systemd status), journal, logout/boot and operator-managed linger, upgrades and removal. Warn that stopping/restarting Codex Remote may interrupt Codex-owned work; document how to confirm mobile reconnect without re-pairing on the already paired host.
- Test help/no arguments, invalid/conflicting options, read-only status before/after install and service lifecycle, prerequisite/path validation, rendering including paths with spaces, repeat install/uninstall, unmanaged conflicts, missing manager, explicit activation, native start/stop behavior or foreground supervision, and preservation of state and unrelated services. Provide `scripts/qualify-codex-remote-systemd.sh` as independent host VERIFY using an actual non-root systemd user manager and disposable deterministic Codex CLI substitute; prove managed unit start/stop/restart, restart policy or documented native daemon behavior, persistent user context, explicit enable/disable, removal and unrelated sentinel survival. Retain qualification evidence using the existing result contract. Do not touch real Codex credentials or pairings, live services or active jobs. Provide a simple documented discretionary manual test on an operator-approved already paired host for reconnect after restart and reboot: exact supported setup/status, user service/daemon and journal commands, operator reboot step, expected reconnect without re-pairing and failure/unknown outcomes, including version-specific limitations. Operator execution is optional, with no result submission, handoff, receipts, signoff or gate; do not claim actual paired-host continuity from substitute tests. No real account, mobile client or external network is mandatory for automated qualification; do not create, authenticate or pair one for the coding agent. Apply the common test isolation and actual persistent installer proof pattern; test only owned fixture user units and substitute state, not an installed live codex-remote.service. Relay runtime and its qualification do not depend on the optional service.

### Allowed Paths
- examples/codex-remote.service
- scripts/sysd-codex-remote-setup.sh
- scripts/qualify-codex-remote-systemd.sh
- tests/**
- pyproject.toml
- README.md
- docs/INSTALLATION.md
- docs/TROUBLESHOOTING.md
- docs/CODEX_REMOTE.md

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- bash -n scripts/sysd-codex-remote-setup.sh
- bash -n scripts/qualify-codex-remote-systemd.sh
- host-only: bash scripts/qualify-codex-remote-systemd.sh
- git diff --check

## RELAY-09-A: Provide optional Windows/WSL2 startup and keep-alive tooling

### Status
pending

### Goal
Provide an independent host-side convenience for Windows development hosts (R-19; architecture 3; after RELAY-09, before any relay work). Start the operator's existing WSL2 distribution automatically following Windows startup, before interactive login, and keep it alive; leave native Linux services and their activation to separate systemd installers. This requires neither relay functionality nor a working recovery service. It does not install or pair Codex, create a WSL distribution, configure Windows login, or implement Workflow recovery.

### Dependencies
- RELAY-09

### Acceptance
- Ship `scripts/wsl-codegrinder-setup.ps1`, a native PowerShell script with mutually exclusive `-Help | -Install | -Uninstall | -Status` actions (no arguments displays help) and validated explicit distribution/account configuration for management. Document required supported Windows, WSL2 release, existing distribution registered to the intended Windows account, systemd-enabled Linux distribution, existing Linux account, and installed/paired Codex Remote plus systemd integration as operator prerequisites. Validate supported commands and actual user/distribution registration; do not create accounts/distributions, install or update WSL/Codex, authenticate, pair, or request credentials from a coding agent or CI.
- On explicit install create only a uniquely identified managed Windows Scheduled Task (initially disabled; preserve existing explicit activation state on idempotent reinstall), under the Windows user owning the distribution, at system startup with a documented boot delay, noninteractive execution without a required interactive desktop login, persistent foreground WSL command using the intended non-root Linux user (e.g. `/usr/bin/sleep infinity` via `wsl.exe --distribution ... --user ... --exec`), no execution time limit, bounded restart-on-failure and no parallel task instances. Validate actual task configuration and safe argument quoting for spaces and special characters. Do not use SYSTEM, automatic Windows login, unnecessary elevation, shell interpolation or plaintext/stored script credentials; use supported Windows Task Scheduler security mechanisms operated locally by the operator, including any one-time account authorization required for setup; unattended substituted tests must not request it or prompt for actual credentials. Installation of the managed Windows task is opt-in; do not separately start, enable or modify systemd services, alter power settings, or start unrelated distros. Document correct account context and version constraints, including older WSL noninteractive startup limitations.
- Installation/update is explicit and idempotent, refuses an unowned conflicting task; status is read-only, does not start a stopped distribution, and distinguishes installed/enabled/task state from actual guest/daemon health or unknown. Uninstall/disable removes or stops only the owned task after safely quiescing its keep-alive invocation. Stopping the last persistent WSL client may shut down all guest services; refuse to stop an active owned task if active or unknown Workflow/service state cannot be shown safely quiescent. Provide an explicit operator-controlled quiescence/verification procedure, not a mere warning or force-kill; never terminate a distribution, unrelated tasks or running Workflows. Preserve user profiles, distribution and credentials. Document explicit task enable/disable and safe shutdown, power-management prerequisites, logout versus reboot, how separately installed/explicitly enabled Linux services and user linger behave, and how to verify WSL startup and Codex Remote reconnection before interactive Windows login. Native Linux deployment does not depend on this script.
- Validate syntax and exercise actions against deterministic substituted scheduler/WSL boundaries using the standalone qualification script; test invalid options, account/distribution mismatches, quoting, conflict and ownership, idempotent install/status/uninstall, waiting/restart/no parallel instances, and no automatic Linux service activation or destructive action. No live account or credential, actual Windows restart or Windows task mutation on the CI/development host. A supported pwsh is an operator-provided qualification-host prerequisite, not assumed installed by the coding agent; the standalone check may use deterministic cross-platform substitutions on Linux and implements the result-v1 contract. Missing prerequisites fail with an actionable diagnostic rather than claiming a pass. Provide a simple documented discretionary manual test on an already configured disposable Windows/WSL host for actual Task Scheduler behavior and pre-login Windows startup/reboot. Include exact supported PowerShell/task status, WSL startup and Linux user-service/journal commands, when to reboot without signing in, expected task/guest health and optionally paired Codex reconnect, and failure/unknown outcomes. Actual Windows smoke testing, reboot and reconnect are optional operator actions, not CI/VERIFY/merge/dependency gates; no receipts, evidence filing, formal handoff or signoff. Do not infer actual Windows or pairing continuity from substituted tests.

### Allowed Paths
- scripts/wsl-codegrinder-setup.ps1
- scripts/qualify-wsl-codegrinder-setup.ps1
- tests/**
- README.md
- docs/INSTALLATION.md
- docs/TROUBLESHOOTING.md
- docs/CODEX_REMOTE.md
- docs/WSL.md

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- host-only: pwsh -NoProfile -NonInteractive -File scripts/qualify-wsl-codegrinder-setup.ps1
- git diff --check

## RELAY-10: Establish canonical checkout identity and durable lock primitive

### Status
pending

### Goal
Define the local checkout identity, exclusive lock and durable ownership-record primitive (R-17; architecture 5). No change to live grind execution admission; stale-owner proof and activation belong to RELAY-10-A/B.

### Dependencies
- none

### Acceptance
- Resolve canonical Git top-level and checkout-specific administrative directory (not remote URL, roadmap, config, CWD spelling or XDG state root); establish a private stable checkout lock/owner-record location, independent of all per-Workflow state directories. Prefer checkout-local Git administrative adjunct; reject unsupported or ambiguous layouts, no fallback domain, tracked file, mutation of Git refs or replacing/deleting lock inode.
- Expose reusable acquire/release and typed owner-record read/write primitives. Owner evidence pins exact checkout, Workflow/roadmap/state-root and process/boot/start identity before effects; atomic durable records distinguish initialized fresh checkout without prior owner (after coordinated legacy quiescence), active claim, proven released claim and missing/malformed prior evidence; fail closed for unverifiable evidence, never automatically clear a prior owner. No live caller uses this primitive yet.
- Disposable Git checkout/subprocess tests prove contention across canonical aliases, relative/symlink paths, roadmaps, config/XDG variants and checkout-specific lock identity, independent physical checkouts, Git worktree layout, permissions and atomicity failures. Verify no mutation to existing state keys, refs, or checkpoints; document invariant and internal contract.

### Allowed Paths
- src/codegrinder/repository_lock.py
- src/codegrinder/runner_lock.py
- docs/ARCHITECTURE.md
- docs/TERMINOLOGY.md
- tests/**

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- git diff --check

## RELAY-10-A: Reconcile prior checkout ownership after runner failure

### Status
pending

### Goal
Establish fail-closed stale-owner reconciliation on the lock primitive, independently of CLI activation (R-17; architecture 5). Reuse established attempt, fixture and process recovery evidence; no new Workflow recovery policy or state migration.

### Dependencies
- RELAY-10

### Acceptance
- While holding the checkout lock, validate prior ownership and exact state-root/Workflow/attempt evidence; inspect authoritative existing process and fixture guards for surviving descendants. Distinguish a provably unused/released checkout after upgrade quiescence from missing/corrupt records of admitted owners; PID reuse, contradictory boot/start identity, permissions or unverifiable surviving work must not authorize a second execution.
- Allow an explicit next admission only on conclusive prior execution termination, preserving existing Workflow-specific recovery admissions. Do not rewrite, clear or force stale Workflow state, invent evidence, bypass held/budget/fixture guards, auto-resume or reset ownership to gain admission. Preserve historical per-roadmap history. Leave CLI runner behavior unchanged until RELAY-10-B.
- Deterministic recovery/fault-injection and real disposable descendant-process tests prove crash before claim/effects, crash after claim with live or unknown survivor, proven clean exit, changed boot, reused PID, missing/corrupt/foreign owner evidence, and nonmutating refusal. Verify prior owner record is not replaced before recovery authority is established.

### Allowed Paths
- src/codegrinder/repository_lock.py
- src/codegrinder/runner_lock.py
- src/codegrinder/recovery.py
- src/codegrinder/recovery_runner.py
- src/codegrinder/recovery_guidance.py
- docs/ARCHITECTURE.md
- docs/TROUBLESHOOTING.md
- docs/TERMINOLOGY.md
- tests/**

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- git diff --check

## RELAY-10-B: Enforce checkout exclusivity in ordinary grind execution

### Status
pending

### Goal
Activate the qualified checkout lock and stale-owner prerequisite in every existing run/resume entry point (R-17). This completes the independent core correction. No relay or shared execution refactor yet.

### Dependencies
- RELAY-10-A

### Acceptance
- All ordinary run/resume modes (explicit PR, force, correction/decomposition, CI and base reconciliation) use one reusable checkout execution admission; acquire checkout lock first then existing Workflow lock before selection/admission/effects, retain across execution/reconciliation, release in reverse order only with appropriate owner evidence. Use RELAY-10-A and fail closed before effects when conflict or uncertainty remains. Preserve per-roadmap state/history, existing recovery, fixture, review, CI and merge guards and existing CLI semantics.
- Report actionable structured checkout conflict (owning Workflow/roadmap if safely available) without changing state or attempt budget, and keep explain/diagnose read-only/lock-free. Distinct physical checkouts may execute independently; no distributed or nonparticipating-program lock. Coordinate upgrades by stopping/reconciling old executables that lack the lock, never claim protection against them.
- Real local disposable CLI subprocess tests contend across roadmaps/config/state roots, aliases and separate checkouts; cover all modes, lock ordering, crash release with a live or unknown survivor, explicit new admission after proven termination, and read-only diagnostics while running. Confirm historical checkpoints remain separately inspectable; no live provider accounts or change to active grind.toml. Expose a reusable admission seam for RELAY-05.

### Allowed Paths
- src/codegrinder/cli.py
- src/codegrinder/engine.py
- src/codegrinder/interfaces.py
- src/codegrinder/runner_lock.py
- src/codegrinder/repository_lock.py
- src/codegrinder/recovery.py
- src/codegrinder/recovery_runner.py
- src/codegrinder/recovery_guidance.py
- src/codegrinder/diagnostics.py
- src/codegrinder/diagnostic_state.py
- src/codegrinder/application/admission.py
- src/codegrinder/application/admission/**
- src/codegrinder/application/__init__.py
- docs/ARCHITECTURE.md
- docs/CONFIGURATION.md
- docs/DIAGNOSTICS.md
- docs/TROUBLESHOOTING.md
- docs/TERMINOLOGY.md
- tests/**

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- git diff --check

## RELAY-01: Extract shared invocation and Workflow identity resolution

### Status
pending

### Goal
Extract only repository/CWD/configuration/roadmap/guide/state and checkout identity resolution from CLI-specific code into a transport-independent application API (R-07, R-15, R-17; architecture 4, 5 and 8). No new relay configuration/registry or diagnostic reshaping.

### Dependencies
- RELAY-10-B

### Acceptance
- Use existing config loader, roadmap/guide resolution, canonical state-directory derivation and checkout identity; typed resolved inputs have exact explicit paths and invocation options. Preserve existing grind.toml validation, relative path semantics including config outside invocation CWD, state keys, errors and CLI behavior. Make the CLI and later consumers call one implementation.
- No daemon-global chdir/environment/umask, import of relay/MCP/systemd in core, Workflow effects or lock changes. Test direct resolution versus CLI, aliases, missing/invalid paths, config and guide overrides, different state roots and two roadmaps within one checkout; verify history and checkout lock semantics unchanged. Establish small reusable application package, no public SDK commitment.

### Allowed Paths
- src/codegrinder/cli.py
- src/codegrinder/config.py
- src/codegrinder/interfaces.py
- src/codegrinder/repository_lock.py
- src/codegrinder/application/identity.py
- src/codegrinder/application/identity/**
- src/codegrinder/application/resolution.py
- src/codegrinder/application/resolution/**
- src/codegrinder/application/context.py
- src/codegrinder/application/context/**
- src/codegrinder/application/types.py
- src/codegrinder/application/types/**
- src/codegrinder/application/__init__.py
- docs/ARCHITECTURE.md
- docs/CONFIGURATION.md
- docs/DIAGNOSTICS.md
- docs/TROUBLESHOOTING.md
- tests/**

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- git diff --check

## RELAY-01-A: Expose structured offline Workflow snapshots and recovery advice

### Status
pending

### Goal
Extract the shared read-only diagnostic data and structured results used by grind explain/diagnose and relay inspection (R-01, R-02, R-15; architecture 8). Use RELAY-01 resolved context; no registration, evidence pagination, daemon or execution.

### Dependencies
- RELAY-01

### Acceptance
- Return timestamped typed current/last PR, stage, Step Attempt, historical effective adapter, known CI/review disposition, saved/observed liveness, input/config changes, and bounded structured RecoveryHint guidance. Distinguish absent, malformed/incompatible, held, stopped, active, completed, stale and unknown records without assuming external freshness or ownership; reuse existing recovery/process identity and local-only coding diagnostics.
- CLI explain/diagnose preserve existing terminal formatting, option behavior and exit codes using shared structured inspection; no output scraping, configured provider/model invocation, network check, state write, runner lock acquisition or process-global mutation for offline inspection. Existing explicitly requested provider diagnosis remains separate and unchanged. Test data/CLI parity against saved states, stale process IDs and independent runner inspection, including two roadmaps in one checkout.

### Allowed Paths
- src/codegrinder/cli.py
- src/codegrinder/diagnostics.py
- src/codegrinder/diagnostic_state.py
- src/codegrinder/recovery_guidance.py
- src/codegrinder/coding_diagnostics.py
- src/codegrinder/recovery.py
- src/codegrinder/application/inspection.py
- src/codegrinder/application/inspection/**
- src/codegrinder/application/diagnostics.py
- src/codegrinder/application/diagnostics/**
- src/codegrinder/application/types.py
- src/codegrinder/application/types/**
- src/codegrinder/application/__init__.py
- docs/ARCHITECTURE.md
- docs/DIAGNOSTICS.md
- docs/RELAY.md
- tests/**

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- git diff --check

## RELAY-05: Extract shared typed Python execution and admission API

### Status
pending

### Goal
Move existing CLI-only context/adapter assembly, invocation validation, stopped-PR inference and locked dispatch to a shared transport-independent API (R-05, R-11, R-15, R-17; architecture 4, 5 and 14). Pure core extraction with CLI parity, completed as an independent prerequisite of R-18 post-boot recovery before relay work, no relay/systemd/MCP worker integration.

### Dependencies
- RELAY-10-B
- RELAY-01-A

### Acceptance
- Reuse RELAY-01 resolution and RELAY-10 group admission (checkout lock first, Workflow lock second), DefaultOrchestrator and existing recovery/context/adapter factory; normal run, explicit PR/force rules, planning correction, CI, base reconciliation, decomposition and resume use shared typed execution requests/results. Preserve existing CLI option, error/exit, prompt-file, output, config, recovery, fixture, review/CI/merge and attempt-budget behavior; no duplicated engine, new gate or global daemon state.
- Define an internal locked pre-admission checkpoint validation seam for the later typed worker, comparing expected exact Workflow input/state/attempt identity under both locks before effects; ordinary CLI need not supply a relay checkpoint. Do not expose typed force to relay. Tests compare manual CLI and direct API across all existing modes, exact correction bytes, denied/stale input and locked race, active conflicting roadmaps, prior survivor and independent checkouts. Existing state/history unchanged. No live provider accounts or import of relay/MCP/systemd into core.

### Allowed Paths
- src/codegrinder/cli.py
- src/codegrinder/config.py
- src/codegrinder/engine.py
- src/codegrinder/interfaces.py
- src/codegrinder/runner_lock.py
- src/codegrinder/repository_lock.py
- src/codegrinder/recovery.py
- src/codegrinder/recovery_guidance.py
- src/codegrinder/diagnostics.py
- src/codegrinder/diagnostic_state.py
- src/codegrinder/application/execution.py
- src/codegrinder/application/execution/**
- src/codegrinder/application/admission.py
- src/codegrinder/application/admission/**
- src/codegrinder/application/types.py
- src/codegrinder/application/types/**
- src/codegrinder/application/context.py
- src/codegrinder/application/context/**
- src/codegrinder/application/__init__.py
- docs/ARCHITECTURE.md
- docs/CONFIGURATION.md
- docs/DIAGNOSTICS.md
- docs/TROUBLESHOOTING.md
- docs/TERMINOLOGY.md
- tests/**

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- git diff --check

## RELAY-11: Persist explicit Workflow execution intent for boot recovery

### Status
pending

### Goal
Introduce a transport-independent, owner-private, versioned durable intent registry and hooks in the shared application execution API (R-18; architecture 6.1). This is the first core recovery slice, not a relay operation registry or a boot dispatcher. No automatic execution, service, listener, or retry policy yet.

### Dependencies
- RELAY-10-B
- RELAY-05

### Acceptance
- Provide a documented explicit opt-in at ordinary run/resume admission (proposed `--recover-on-reboot`) and explicit operator disarm/cancel and read-only intent status commands; default is no boot recovery, existing invocation defaults and exit semantics remain unchanged. At most one active intent per canonical checkout independent of roadmap/config/Workflow state roots. Store privately in a stable per-user recovery discovery location that does not fragment with project/XDG state-root overrides; persist the exact canonical checkout, original resolved invocation CWD/config/roadmap/guide/state paths and input revision/identity, authorized nonsecret execution choices, run scope and pinned interrupted invocation/PR/attempt/checkpoint identity, safe immutable input evidence/references where necessary, process/boot identity and generation. Reuse the checkout-owner proof and existing Workflow history; never persist secrets, environment credentials or unvalidated shell command strings; provider/host credentials are obtained through existing local mechanisms at recovery time. Missing or changed prerequisites and unrepresentable/ambiguous invocation options must be visible and ineligible, not silently defaulted.
- Durably arm and bind an eligible intent under checkout then Workflow admission locks before any admitted effects; only explicit opt-in after admission validation can create or supersede a claim. Make writes atomic, durable, owner-private and revisioned; reject stale generations, unsafe aliases, missing/corrupt state, multiple active claims or symlink escapes. Record clean completion, explicit STOP, operator cancellation/disarm and incompatible or nonrecoverable dispositions durably before release where controllable, and respect native terminal evidence if the final intent update did not survive. A deliberate interrupt must durably disarm before issuing its controlled signal; a generic signal, process exit or missing terminal write alone neither proves operator intent nor a reboot. Disarm must work while the Workflow is active: use a short intent-record atomic compare-and-update/revision lock, without waiting on the long-held execution locks; whenever all locks are needed take checkout, then Workflow, then this short record lock, and never acquire execution locks while holding the short record lock. A stale worker may not re-arm a newer disarm; failed or ambiguous disarm may not be presented as guaranteed cancellation. Preserve explicit operator STOP semantics and qualify command syntax, state visibility and concurrent disarm. Existing ordinary invocation that has not opted in must not inherit stale authorization for new work.
- Persist explicit intent status and original run scope across interruptions and crashes without issuing another invocation on this PR; ordinary CLI hooks call the same shared API that subsequent typed workers will use. Record immutable attempt/checkpoint identities only as supported by the actual existing recovery contracts (no new workflow engine or persisted-state history rewrite). Document opt-in/disarm, state ownership/privacy, correction-prompt artifact handling and limits, conflict and audit evidence, and how a controlled STOP differs from hard interruption. Test disposable CLI and API across run/resume modes, denial before arm, partial writes, crashes/terminal update windows, opt-out, cancellation, duplicate checkout across roots, privacy/credentials, stale/corrupt evidence, changed config, and unchanged ordinary behavior. No scanning/starting all known repositories.

### Allowed Paths
- src/codegrinder/cli.py
- src/codegrinder/interfaces.py
- src/codegrinder/engine.py
- src/codegrinder/repository_lock.py
- src/codegrinder/recovery.py
- src/codegrinder/application/execution.py
- src/codegrinder/application/execution/**
- src/codegrinder/application/admission.py
- src/codegrinder/application/admission/**
- src/codegrinder/application/types.py
- src/codegrinder/application/types/**
- src/codegrinder/application/__init__.py
- src/codegrinder/boot_recovery/__init__.py
- src/codegrinder/boot_recovery/intent.py
- src/codegrinder/boot_recovery/intent/**
- docs/ARCHITECTURE.md
- docs/CONFIGURATION.md
- docs/RECOVERY.md
- docs/TROUBLESHOOTING.md
- docs/TERMINOLOGY.md
- tests/**

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- git diff --check

## RELAY-11-A: Reconcile and admit only eligible prior-boot interrupted Workflows

### Status
pending

### Goal
Implement a transport-independent eligibility decision and typed recovery-worker execution path over the durable opt-in records (R-18; architecture 6.2). Consume the shared ordinary run/checkpoint API, not text parsing, relay operation IDs or a second recovery engine. No public systemd units or boot scheduling in this slice.

### Dependencies
- RELAY-11

### Acceptance
- Discover only valid still-armed records from the private intent registry; resolve current versus recorded OS boot identity, ownership and exact interrupted Workflow invocation with native evidence. Confirm an actual recorded prior-boot identity differs from current boot identity and a durably still-armed intent identifies an interrupted active invocation (e.g. RUNNING/WAIT_CI/WAIT_MERGE evidence under existing guards), no observed conflicting cancellation/completion, no live/unknown prior owner and compatible checkpoint/inputs. No causal inference that a particular signal was caused by reboot is required: the positive boot transition and durable still-armed interrupted checkpoint are the eligibility evidence. Native recovery must still pass every guard. Reconcile existing attempts and side effects exactly as ordinary `grind run` recovery; preserve partial edits/REPLAN, verify external publication and CI/merge status as required, and reuse existing guards including prior-owner/fixtures, retry/backoff windows, attempt budgets, verify/review/merge rules. Refuse deliberate STOP, completed, disarmed/cancelled, ambiguous, corrupt or incompatible state; no automatic opening of a new operator retry window, replay of explicit resume/force/correction flags, generic command execution, or selection of unrelated work.
- Produce a stable revision/boot-specific dispatch ticket tied to exact intent and interrupted invocation; atomically claim the new boot before effects, enforce checkout then Workflow locking, revalidate ticket, intent and authoritative checkpoint under both locks inside the independent typed worker, and run the shared API directly once. If reconciliation establishes the originally authorized invocation finished, record completion without selecting the next PR; only advance within the original ongoing authorized run scope if existing contracts allow. Never select a different roadmap or begin work solely because it is pending. Ensure reboots with actual CI/merge waits reconcile using the same durable state, not arbitrary agent-memory replay.
- Concurrent ordinary/manual contenders and a duplicated coordinator or worker must not cause duplicate effects or override the latest operator decision. Refuse stale generation and same-boot reactivation after uncertain dispatch; fail closed after claim/crash uncertainty rather than blindly retrying or reopening exhausted budgets. A validated worker can establish current boot and ownership for later eligible reboot only after native admission and record it durably. Use private typed execution contracts and observable structured decision/claim/result/audit evidence; no public listener, live worker IPC or dependency on systemd, Codex Remote or relay. Test eligibility matrix, changed versus same boot, proof/liveness uncertainty, duplicate same-boot and concurrent lock races, explicit STOP/cancel/complete, original run scope and final-PR reconciliation, held/budget and changed config, worker claim/crash windows, preserving immutable input/evidence and native recovery behavior with deterministic real core execution seams and disposable process/checkout tests.

### Allowed Paths
- src/codegrinder/boot_recovery/__init__.py
- src/codegrinder/boot_recovery/intent.py
- src/codegrinder/boot_recovery/intent/**
- src/codegrinder/boot_recovery/eligibility.py
- src/codegrinder/boot_recovery/eligibility/**
- src/codegrinder/boot_recovery/dispatch.py
- src/codegrinder/boot_recovery/dispatch/**
- src/codegrinder/boot_recovery/worker.py
- src/codegrinder/boot_recovery/worker/**
- src/codegrinder/application/execution.py
- src/codegrinder/application/execution/**
- src/codegrinder/application/admission.py
- src/codegrinder/application/admission/**
- src/codegrinder/application/types.py
- src/codegrinder/application/types/**
- src/codegrinder/engine.py
- src/codegrinder/recovery.py
- src/codegrinder/recovery_runner.py
- src/codegrinder/repository_lock.py
- docs/ARCHITECTURE.md
- docs/RECOVERY.md
- docs/TROUBLESHOOTING.md
- tests/**

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- git diff --check

## RELAY-11-B: Ship independent systemd boot recovery service and installer

### Status
pending

### Goal
Bind the qualified prior-boot intent/eligibility/typed worker contracts to an actual non-root Linux systemd user manager, and ship separate opt-in install/uninstall tooling (R-18; architecture 6.3). The boot coordinator reconciles armed records and admits distinct independent recovery worker instances; no relay, Codex Remote or generic transient job supervisor dependency.

### Dependencies
- RELAY-11-A

### Acceptance
- Ship `codegrinder-recovery.service` (boot coordinator) and `codegrinder-recovery@.service` (one independent worker instance per validated safe intent ID). Invoke installed candidate private typed entry points; validate unit-instance IDs and escape paths/arguments safely, do not accept arbitrary executable or shell requests. Coordinator launches only tickets eligible under the RELAY-11-A contract; unit start acceptance is not evidence of Workflow resumption. Worker revalidates exact revision/boot/identity under both locks and records its actual disposition. Start workers separately through the user manager without lifecycle dependency on coordinator, Codex Remote or future relay. Use `Restart=no` for workers; never loop or blindly restart on nonzero exit; same-boot retry after uncertain start is forbidden. Coordinator independently exits/restarts without terminating already admitted workers. No root elevation, no duplicate generic transient process supervisor or reuse/replay of relay operation IDs; relay may observe these processes but cannot claim them.
- Ship `scripts/sysd-codegrinder-recovery-setup.sh [--help | --install | --uninstall | --status]`, standard exactly-one-option/help/error semantics, read-only installed/enablement/runtime/decision/actual worker status or unknown. Validate installed Codegrinder/executable paths, user manager and ownership; install/reload only its own coordinator and worker template, idempotent, no automatic start/enable, and no linger changes at all; activation and any prerequisite linger provisioning are separate operator actions. Apply the common non-root user-manager and noninteractive preflight/check pattern. Uninstall disables/stops coordinator and removes only owned setup files after safe operator quiescence; refuse if independently executing recovery workers would be interrupted or orphaned unsafely. Never erase intent/history, stop independent Workflows, Codex Remote/relay or unrelated units. Provide explicit activation/deactivation, linger, prerequisites and expected scope, status/journal, disarm/cancel and safe removal instructions. Native Linux user-manager boot and WSL2 use same service; Windows Task Scheduler is separate convenience, not a service dependency.
- Unit tests with deterministic manager substitution cover action parsing, unsupported/missing manager/unit ownership, safe unit rendering, independent lifecycle, ticket validation, ambiguous start/reporting and state preservation; standalone scoped real-user-manager qualification proves install/start/stop/restart/enable/disable/uninstall and independent disposable worker/unrelated sentinel lifecycle using private records, same-UID reserved fixture units/isolated persistent installer assets, no live account or actual boot. Apply the common rootless noninteractive, static syntax/rendered-unit validation, bounded cleanup and real persistent install/reinstall/uninstall proof pattern. Do not substitute manager proof with mock evidence. More extensive installed host prior-boot recovery scenarios belong to RELAY-11-C. This is not the relay operation protocol or its transient D-Bus supervisor.

### Allowed Paths
- src/codegrinder/boot_recovery/__init__.py
- src/codegrinder/boot_recovery/systemd.py
- src/codegrinder/boot_recovery/systemd/**
- src/codegrinder/boot_recovery/dispatch.py
- src/codegrinder/boot_recovery/dispatch/**
- src/codegrinder/boot_recovery/worker.py
- src/codegrinder/boot_recovery/worker/**
- examples/codegrinder-recovery.service
- examples/codegrinder-recovery@.service
- scripts/sysd-codegrinder-recovery-setup.sh
- scripts/qualify-codegrinder-recovery-systemd.sh
- tests/**
- pyproject.toml
- README.md
- docs/INSTALLATION.md
- docs/RECOVERY.md
- docs/TROUBLESHOOTING.md

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- bash -n scripts/sysd-codegrinder-recovery-setup.sh
- bash -n scripts/qualify-codegrinder-recovery-systemd.sh
- host-only: bash scripts/qualify-codegrinder-recovery-systemd.sh
- git diff --check

## RELAY-11-C: Qualify installed unattended post-boot recovery independently of relay

### Status
pending

### Goal
Qualify R-18 (architecture 6.4) using deterministic simulated boot-identity transitions and actual installed CLI/worker/user-manager boundaries, and document discretionary R-18/R-19 real-reboot tests on disposable hosts. The automated checks and delivery of the documentation constitute the standalone delivery gate before relay-dependent PRs; manual test execution does not. No live external account, MCP listener, relay daemon, Codex Remote connection or actual reboot is required.

### Dependencies
- RELAY-11-B
- RELAY-09-A

### Acceptance
- Extend independent host qualification with `scripts/qualify-codegrinder-boot-recovery.sh` against the exact candidate installed in an isolated environment using real systemd user-manager units, real disposable checkouts and actual typed execution/CLI/worker paths. Build/install candidate wheel and verify candidate-matched coordinator, worker-template and setup/qualification script assets either packaged as documented or retrieved from the exact candidate source distribution/commit by an explicitly documented, provenance-checked procedure; no fallback to unversioned main, source-tree import or future relay packaging PR. Verify the operator can locate and use the matching assets after normal installation. Use deterministic offline agent/provider/GitHub substitutes only at external system boundaries. Terminate only owned fixture processes to create real interruption windows, simulate a changed boot identity through an isolated reviewed/test-only evidence seam without altering host boot identity or rebooting it, and run actual coordinator/worker service paths; prove only opted-in prior-boot interrupted invocations reach native `run` recovery and exact checkpoint reconciliation, not an operator STOP or unrelated new PR. Prove actual independently supervised worker identity/lifetime and recorded progress/terminal results, not mocked service or runner success.
- Cover interruption during agent attempt with retained partial edits, WAIT_CI/WAIT_MERGE, terminal reconciliation without next-PR selection, exhausted retry/attempt budgets, operator cancellation and STOP, no active opt-in, changed/missing inputs, foreign/corrupt evidence, live or unknown survivor, parallel contenders across distinct roadmaps/config/state roots, independent checkout concurrency, duplicate coordinator/worker, same-boot uncertain launch, and a later eligible prior-boot claim. Assert existing engine recovery guards and lock ordering, no generic/relay-owned operation replay, no automatic worker restart, no changes to unrelated jobs, states or credentials. Re-run actual service lifecycle gate and required repository quality checks; retain evidence using version-1 result contract; missing mandatory evidence fails. This simulated boot-ID component plus actual processes/systemd does not prove actual OS reboot behavior.
- Deliver simple documented discretionary manual real-reboot tests for an already configured disposable native Linux host and Windows/WSL2 host. Provide step-by-step actual supported commands and expected/negative outcomes to check service/linger prerequisites, prepare disposable explicitly opted-in active and deliberately stopped or unarmed Workflows using the implemented public opt-in/status/disarm syntax, enable the recovery service (plus task setup on Windows), reboot only at operator discretion, and inspect current boot identity, task and user-unit status, journal, intent/checkpoint and Workflow progress. For Windows include how to avoid interactive login until after startup and check the pre-login service start; for paired Codex Remote optionally check independent reconnect without re-pairing. Expected behavior is exact eligible continuation without operator Workflow commands, no unrelated PR or stopped/unarmed work started, no duplicate ownership; document ambiguous/failed observations and safe troubleshooting. The only manual-test deliverable is the usable procedure: no required real reboot, manual test execution, formal handoff, receipts, evidence submission, report or signoff; no CI, VERIFY, merge or dependency gate based on manual outcomes. No actual reboot by automation and never reboot production or CI hosts. Explain version-specific caveats and distinguish simulated boot verification from actual reboot behavior. Scope is mandatory automated qualification plus the operator instructions; if an automated gate exposes an out-of-scope defect, stop the affected gate for reviewed scope correction, without silently weakening acceptance. Ordinary in-scope harness defects may be fixed.

### Allowed Paths
- scripts/qualify-codegrinder-boot-recovery.sh
- tests/**
- README.md
- docs/RECOVERY.md
- docs/WSL.md
- docs/INSTALLATION.md
- docs/GETTING_STARTED.md
- docs/TROUBLESHOOTING.md

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- bash -n scripts/qualify-codegrinder-boot-recovery.sh
- host-only: bash scripts/qualify-codegrinder-recovery-systemd.sh
- host-only: bash scripts/qualify-codegrinder-boot-recovery.sh
- git diff --check

## RELAY-01-B: Implement the separate relay configuration and Workflow registry

### Status
pending

### Goal
Build strict operator-owned local relay configuration and registry over the shared invocation and inspection APIs (R-07, R-17; architecture 8). No public listener, file editing, command or Workflow control.

### Dependencies
- RELAY-01-A
- RELAY-11-C

### Acceptance
- Define default private XDG relay config/state paths, stable registered Workflow IDs, explicit invocation CWD/repository/config/roadmap/guide/options and structured lookup. Validate/re-resolve via application resolution, refuse invalid, missing, ambiguous or aliased Workflow identities and detect config/identity changes; separate multiple roadmap histories within one checkout while retaining single checkout execution authority. Do not alter project grind.toml.
- Provide local registry/list/status/recovery lookup over the shared inspection functions with no privileged effects or CLI text parsing. Deterministic tests use multiple physical checkouts, two roadmaps in one checkout, aliases, invalid IDs, missing state, changed config, and external active worker observation; no registry-driven mutation or access outside registered contexts. Introduce sample relay config only for delivered registry settings, not future-enabled listener.

### Allowed Paths
- src/codegrinder/relay/__init__.py
- src/codegrinder/relay/config.py
- src/codegrinder/relay/config/**
- src/codegrinder/relay/registry.py
- src/codegrinder/relay/registry/**
- src/codegrinder/relay/inspection.py
- src/codegrinder/relay/inspection/**
- src/codegrinder/relay/types.py
- src/codegrinder/relay/types/**
- examples/relay.toml
- docs/RELAY.md
- tests/**

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- git diff --check

## RELAY-02: Establish transport-independent authorization policy

### Status
pending

### Goal
Implement deny-default operator-owned grant policy and stable operation/Workflow visibility contracts (R-10; architecture 9), before making evidence or mutations remotely accessible. No network authentication listener or command/file effects.

### Dependencies
- RELAY-01-B

### Acceptance
- Explicit, revocable inspection, Workflow-control and host-maintenance grants scoped to registered Workflows/host context; distinguish artifact visibility and authorized host roots/read/edit, and enforce operation ownership. Missing or unauthorized policy is denied with typed refusal; re-evaluate policy on admission/access, not client annotations. Policy cannot be modified through eventual structured file API and broad shell grant is not confinement.
- Test independent and combined grants, absent/invalid/changed/revoked profiles, ambiguous authority, cross-Workflow and cross-profile operation visibility, and every mapped service action (including generic commands always treated as potentially mutating). Define service-boundary checks independently of MCP credential authentication; no public endpoint or I/O/action bypass.

### Allowed Paths
- src/codegrinder/relay/__init__.py
- src/codegrinder/relay/config.py
- src/codegrinder/relay/config/**
- src/codegrinder/relay/policy.py
- src/codegrinder/relay/policy/**
- src/codegrinder/relay/authorization.py
- src/codegrinder/relay/authorization/**
- src/codegrinder/relay/types.py
- src/codegrinder/relay/types/**
- examples/relay.toml
- docs/RELAY.md
- docs/TERMINOLOGY.md
- tests/**

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- git diff --check

## RELAY-02-A: Provide bounded read-only evidence and artifact access

### Status
pending

### Goal
Implement authorized Workflow evidence reads using existing inspection and safe path resolution contracts (R-02, R-07, R-10; architecture 8–10). No generic host writes, provider assessment or execution.

### Dependencies
- RELAY-02

### Acceptance
- Retrieve recorded logs and artifacts by exact registered Workflow/PR/attempt and authorized stable artifact identifiers, not arbitrary caller paths. Return bounded bytes with pagination/cursors, truncation, rotation, missing/invalid/unknown evidence and explicit gaps; preserve original artifact contents and private permissions; refuse escape and unapproved symlink traversal. Use the local-only structured diagnosis API for historical coding evidence, no implicit external provider call.
- Enforce policy on each read, including cross-profile denial, malformed IDs, files racing append/rotation, symlink/path substitution, multiple Workflows and sensitive data handling. Test exact independent expected evidence, limit boundaries and unavailable evidence; only requested authorized excerpts may leave host. Retain separate log or artifact semantics; no write, network listener or arbitrary host command.

### Allowed Paths
- src/codegrinder/relay/__init__.py
- src/codegrinder/relay/evidence.py
- src/codegrinder/relay/evidence/**
- src/codegrinder/relay/paths.py
- src/codegrinder/relay/paths/**
- src/codegrinder/relay/inspection.py
- src/codegrinder/relay/inspection/**
- src/codegrinder/relay/artifacts.py
- src/codegrinder/relay/artifacts/**
- src/codegrinder/relay/types.py
- src/codegrinder/relay/types/**
- docs/RELAY.md
- tests/**

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- git diff --check

## RELAY-02-B: Implement guarded host file reads and atomic edits

### Status
pending

### Goal
Provide explicit host-maintenance file access with safe path resolution and expected-digest mutation (R-04, R-10; architecture 9 and 10.2). Reuse RELAY-02 policy and RELAY-02-A safe path machinery; do not alter engine, execute commands or expose network tools.

### Dependencies
- RELAY-02-A

### Acceptance
- Permit reads/edits of approved regular files only under configured operation-specific roots and grants, using safe component-wise resolution resistant to traversal/symlink substitution; bound reads/writes and require expected digest for atomic replacement, preserving permissions and auditing path plus before/after digests without secrets. Detect and refuse stale digest/ownership/concurrent change; do not claim compare-and-swap safety against arbitrary same-account shell writers.
- Explicitly deny edits to Workflow state/attempt journals, immutable inputs/evidence, relay control policy/credentials, Git metadata, managed worktrees and owned fixture paths. If maintenance could affect an active Workflow require appropriate ownership/coordination checks; no live config mutation. Test path races/traversal, substitution, stale digest, nonregular/oversized inputs, interrupted writes, failure preservation, deny roots and authorized edit. Do not represent file protections as shell confinement.

### Allowed Paths
- src/codegrinder/relay/__init__.py
- src/codegrinder/relay/files.py
- src/codegrinder/relay/files/**
- src/codegrinder/relay/paths.py
- src/codegrinder/relay/paths/**
- src/codegrinder/relay/config.py
- src/codegrinder/relay/config/**
- src/codegrinder/relay/policy.py
- src/codegrinder/relay/policy/**
- src/codegrinder/relay/audit.py
- src/codegrinder/relay/audit/**
- src/codegrinder/relay/types.py
- src/codegrinder/relay/types/**
- examples/relay.toml
- docs/RELAY.md
- tests/**

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- git diff --check

## RELAY-03: Persist authorized operation requests and idempotent admission

### Status
pending

### Goal
Establish the file-based durable operation registry and atomic authorization/idempotency boundary (R-06, R-08, R-10, R-16; architecture 11). No worker launch, lifecycle reconciliation or retention yet.

### Dependencies
- RELAY-02-B

### Acceptance
- Create owner-private operation directories under relay XDG state root with versioned immutable request.json; reserve globally unique validated operation and exclusive derived nonreused unit name, bind caller/profile, idempotency key, normalized authorized typed request, registered Workflow identity/CWD/config/input digest/candidate, operation kind and creation timestamp before any dispatch. Validate bounds/grants, version, paths and immutable request identity; do not persist credentials.
- Serialize acceptance/idempotency atomically across competing submissions and reopen; identical same-authority retry returns original ID, conflicting input/authority refuses, accepted is not started/success. Retain request identity even if future output is expired; no silent new launch on unknown. Test concurrent duplicate admission, partial/durable write failure, missing/malformed/foreign/unsupported storage, storage exhaustion, denied policy and private permissions. No process, MCP or systemd access.

### Allowed Paths
- src/codegrinder/relay/__init__.py
- src/codegrinder/relay/operations.py
- src/codegrinder/relay/operations/**
- src/codegrinder/relay/operation_store.py
- src/codegrinder/relay/operation_store/**
- src/codegrinder/relay/admission.py
- src/codegrinder/relay/admission/**
- src/codegrinder/relay/types.py
- src/codegrinder/relay/types/**
- src/codegrinder/relay/config.py
- src/codegrinder/relay/config/**
- examples/relay.toml
- docs/RELAY.md
- docs/TERMINOLOGY.md
- tests/**

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- git diff --check

## RELAY-03-A: Define durable worker claims and lifecycle evidence

### Status
pending

### Goal
Add the versioned persistent worker protocol and transition rules on the registry (R-16; architecture 11–13). Use synthetic execution/manager evidence only; real interpretation/dispatch in RELAY-04 group.

### Dependencies
- RELAY-03

### Acceptance
- Define immutable started.json and result.json, durable dispatch/observation/audit records, explicit atomic single worker claim before effects, and single terminal-record authority between worker and any qualified finalizer. Validate operation/request/unit/invocation, candidate, PID/boot/start identity and record version; preserve earlier observations without overwriting conflicting evidence. Unsupported upgrade records fail closed, never re-execute.
- Distinguish ACCEPTED, dispatch requested, worker start, locked application admission, observed Attempt, SUCCEEDED/FAILED/INTERRUPTED/UNKNOWN and controlled Workflow STOP versus completion separately. Record actual exit/signal/times only from authoritative evidence; UNKNOWN remains unreconciled, cannot justify redispatch. Persist immutable terminal/identity records independently of manager retention, no synthetic proof of actual process execution.
- Fault-injection and race tests cover before/after claim, before/after dispatch intent or response, duplicate claims, worker start/result/terminal publisher collisions, completion while relay offline, missing or corrupt terminal evidence, incompatible upgrades and identity mismatch. Reopening never promotes acceptance or absence into success. No real launch.

### Allowed Paths
- src/codegrinder/relay/__init__.py
- src/codegrinder/relay/operations.py
- src/codegrinder/relay/operations/**
- src/codegrinder/relay/operation_store.py
- src/codegrinder/relay/operation_store/**
- src/codegrinder/relay/worker_protocol.py
- src/codegrinder/relay/worker_protocol/**
- src/codegrinder/relay/audit.py
- src/codegrinder/relay/audit/**
- src/codegrinder/relay/types.py
- src/codegrinder/relay/types/**
- docs/RELAY.md
- docs/TERMINOLOGY.md
- tests/**

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- git diff --check

## RELAY-03-B: Bound operation output and preserve audit/terminal retention

### Status
pending

### Goal
Implement operation output and audit retention contracts on the durable registry (R-08, R-10, R-16; architecture 11). No systemd launch, worker runtime or Workflow mutations.

### Dependencies
- RELAY-03-A

### Acceptance
- Provide private independent stdout/stderr log storage and bounded read/output/cursor and expiry/rotation/gap semantics, compact private audit summaries, and storage/resource/concurrency limits applicable at admission (only this bounded-admission seam may be amended); keep immutable request identity, idempotency/claim/terminal evidence independent of expirable output. Workflows do not inherit arbitrary short host command timeouts.
- Tests use controlled streams/files and injected exhaustion/rotation/truncation/concurrent reads/restart, permission/policy denial and separate terminal preservation. Sanitize recognized sensitive fields, never promise arbitrary output is secret-free; no storage-expiry replay or new execution.

### Allowed Paths
- src/codegrinder/relay/__init__.py
- src/codegrinder/relay/admission.py
- src/codegrinder/relay/admission/**
- src/codegrinder/relay/operations.py
- src/codegrinder/relay/operations/**
- src/codegrinder/relay/operation_store.py
- src/codegrinder/relay/operation_store/**
- src/codegrinder/relay/output.py
- src/codegrinder/relay/output/**
- src/codegrinder/relay/audit.py
- src/codegrinder/relay/audit/**
- src/codegrinder/relay/config.py
- src/codegrinder/relay/config/**
- src/codegrinder/relay/types.py
- src/codegrinder/relay/types/**
- examples/relay.toml
- docs/RELAY.md
- tests/**

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- git diff --check

## RELAY-04: Supervise verified transient systemd user services

### Status
pending

### Goal
Implement the ProcessSupervisor abstraction and SystemdProcessSupervisor backend (R-16; architecture 12.1 and 13.1). Real service-manager boundary for private already-admitted deterministic qualification workers, not general host execution or full reconnect/reconciliation.

### Dependencies
- RELAY-03-B

### Acceptance
- Verify supported systemd D-Bus integration on target host/Python 3.14; select pinned dependency only if required and update package/lock and security/SBOM guidance. Use the common unattended rootless contract: address only the verified existing same-UID user bus, reject wrong/missing user-manager access, never request interactive D-Bus authorization, and bound calls, waits and cleanup. Expose typed start/status/interrupt/reconcile primitives; actual reconciliation of ambiguous launch records belongs to RELAY-04-B. Create uniquely reserved transient non-root service with exact selected CWD/environment, no relay-unit lifecycle dependency, Restart=no. Private qualify worker must consume/claim recorded request; no unchecked arbitrary launch/public endpoint.
- Query fresh service/unit/invocation, state, main process/control group, exit and signals; reuse recovery.process_identity/process_status for boot/start ticks and check descendants. Before control verify source operation, exact invocation and actual live authority; reject unrelated/reused or unverifiable process/unit, distinguish no manager/conclusive refusal/running/UNKNOWN and actual termination versus requested stop. No continuous D-Bus subscription prerequisite or assumed health from active state.
- Unit/fake-manager tests cover validation, missing manager, identity/ownership mismatch, timeouts/refusals and no restart. Implement scoped host-only qualification using real non-root systemd user manager with private temporary operation, transient sentinel and independent unrelated sentinel; prove exact unit/invocation/PID/boot/control-group, caller exit survival, verified owned termination/descendant cleanup and unrelated survival. No production services, credentials or arbitrary host commands; missing prerequisites or ambiguous mandatory evidence fail.

### Allowed Paths
- src/codegrinder/relay/__init__.py
- src/codegrinder/relay/supervision.py
- src/codegrinder/relay/supervision/**
- src/codegrinder/relay/systemd.py
- src/codegrinder/relay/systemd/**
- src/codegrinder/relay/worker_protocol.py
- src/codegrinder/relay/worker_protocol/**
- src/codegrinder/relay/types.py
- src/codegrinder/relay/types/**
- src/codegrinder/recovery.py
- pyproject.toml
- uv.lock
- docs/SECURITY_AND_SBOM.md
- docs/RELAY.md
- docs/INSTALLATION.md
- scripts/qualify-relay-supervisor.sh
- tests/**

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- bash -n scripts/qualify-relay-supervisor.sh
- host-only: bash scripts/qualify-relay-supervisor.sh
- git diff --check

## RELAY-04-A: Execute authorized host commands in independent workers

### Status
pending

### Goal
Implement the real command-worker runtime using the registry/protocol and actual supervisor (R-03, R-06, R-08, R-10, R-16). No typed Workflow engine execution, full ambiguous restart recovery or public tools. Any systemd backend change is limited to command-worker launch timeout/resource and finalizer settings; reuse the qualified identity/ownership contract.

### Dependencies
- RELAY-04

### Acceptance
- Under explicit host-maintenance grant, dispatch ordinary argv or separately explicit shell syntax with resolved CWD, controlled non-root user environment, no supplied credentials/elevation, configured timeout/resource/output constraints. Durable immutable request, unique unit, verified atomic claim and startup identity precede command effects; capture actual stdout/stderr, exit/signal/duration and bounded incremental output. Return operation ID promptly for background work.
- Persist verified result independently of relay uptime, with single terminal authority (worker or qualified supervised finalizer); no conflicting writes or claim that a finalizer always executes. Support explicit verified interruption/descendant cleanup, never infer read-only from shell text. Tests include exact argv/shell/CWD/env, policy denial, nonzero exit, timeout, large output, interruption, result persistence failure and unsupported inputs.
- Provide independent real-systemd host qualification for short successful/failing commands and long-running controlled command that survives caller exit and completes while caller absent; prove exact command output, verified identities, durable result, timeout/interrupt and unrelated sentinel survival. Use disposable fixtures, not actual project work. Missing manager/evidence fail.

### Allowed Paths
- src/codegrinder/relay/__init__.py
- src/codegrinder/relay/commands.py
- src/codegrinder/relay/commands/**
- src/codegrinder/relay/worker.py
- src/codegrinder/relay/worker/**
- src/codegrinder/relay/worker_protocol.py
- src/codegrinder/relay/worker_protocol/**
- src/codegrinder/relay/operations.py
- src/codegrinder/relay/operations/**
- src/codegrinder/relay/operation_store.py
- src/codegrinder/relay/operation_store/**
- src/codegrinder/relay/output.py
- src/codegrinder/relay/output/**
- src/codegrinder/relay/systemd.py
- src/codegrinder/relay/systemd/**
- src/codegrinder/relay/supervision.py
- src/codegrinder/relay/supervision/**
- src/codegrinder/relay/types.py
- src/codegrinder/relay/types/**
- docs/RELAY.md
- scripts/qualify-relay-command-worker.sh
- tests/**

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- bash -n scripts/qualify-relay-command-worker.sh
- host-only: bash scripts/qualify-relay-command-worker.sh
- git diff --check

## RELAY-04-B: Reconcile worker ownership and lost dispatch after restart

### Status
pending

### Goal
Connect the durable registry/command worker and real supervisor into operation reconciliation (R-06, R-08, R-16; architecture 12–13). No typed Workflow execution or MCP daemon.

### Dependencies
- RELAY-04-A

### Acceptance
- On startup/reconnect/status/interrupt load all nonterminal/UNKNOWN operations, reconcile reserved exact unit/invocation and process identities with validated start/terminal evidence and fresh manager observation. Recover original running job or completion while caller offline; preserve actual terminal evidence after unit unload/collection. Do not infer failure, success or permission to retry from absent unit, reply loss or incomplete output. Manager unavailable permits saved read-only records with unknown live state; refuse unverified mutation.
- Exercise ordered crash windows including systemd accepted actual launch before relay persisted reply, pre-spawn conclusive failure, worker crash, terminal/finalizer failure, lost response, duplicate request, conflicting unit/invocation/PID/boot and surviving descendants. Use exact identity for interruption; ambiguous remains UNKNOWN, no redispatch or auto-restart, new explicit authorized operation only after appropriate recovery. Host reboot is distinct from relay restart; never automatically resume or redispatch an old relay operation. Test changed boot deterministically without rebooting.
- Add full scripts/qualify-relay-processes.sh host-only gate using exact current candidate and disposable actual user manager resources: verify real launch/reply crash and original identity/no duplicate, disconnect/reconnect, worker finishes while offline and actual exit evidence survives unit unload, missing terminal evidence UNKNOWN, explicit interruption and unrelated survival. Rerun supervisor and command worker gates on current candidate; keep scope to owned disposable resources, verify exact evidence and no reboot/production changes.

### Allowed Paths
- src/codegrinder/relay/__init__.py
- src/codegrinder/relay/operations.py
- src/codegrinder/relay/operations/**
- src/codegrinder/relay/operation_store.py
- src/codegrinder/relay/operation_store/**
- src/codegrinder/relay/reconciliation.py
- src/codegrinder/relay/reconciliation/**
- src/codegrinder/relay/supervision.py
- src/codegrinder/relay/supervision/**
- src/codegrinder/relay/systemd.py
- src/codegrinder/relay/systemd/**
- src/codegrinder/relay/worker.py
- src/codegrinder/relay/worker/**
- src/codegrinder/relay/types.py
- src/codegrinder/relay/types/**
- src/codegrinder/recovery.py
- docs/RELAY.md
- scripts/qualify-relay-processes.sh
- tests/**

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- bash -n scripts/qualify-relay-processes.sh
- host-only: bash scripts/qualify-relay-supervisor.sh
- host-only: bash scripts/qualify-relay-command-worker.sh
- host-only: bash scripts/qualify-relay-processes.sh
- git diff --check

## RELAY-05-A: Dispatch typed Workflow start and owned interruption

### Status
pending

### Goal
Wire the independent Python Workflow worker to the shared execution API and already-qualified operation supervision for ordinary start (R-05, R-06, R-15–R-17). Leave typed stopped-Workflow resume to RELAY-05-B; no public MCP listener.

### Dependencies
- RELAY-05
- RELAY-11-C
- RELAY-04-B

### Acceptance
- Require Workflow-control grant, exact registered identity/CWD/config/roadmap/candidate, unique request operation and observed checkpoint token. Durable request/claim/start/result, verified transient unit and actual locked checkpoint comparison use existing APIs before effects. Independently supervised worker calls the shared Python API directly; no human-facing grind subprocess, cli.main, shell interpolation, text parser or Workflow execution in daemon. No typed force or bypass of native guards. Reuse R-18 shared intent hooks only after explicit authorized opt-in for this exact Workflow invocation; default off. On explicit owned interruption durably disarm that invocation before control, as ordinary CLI cancellation requires. A later eligible boot recovery is a new independent native Workflow recovery invocation, never redispatch or continuation of the prior relay operation; old relay evidence remains unchanged. Generic commands never acquire implicit boot-recovery authorization.
- Distinguish request accepted, worker started, admission passed, actual new Attempt, STOP, complete, interruption or unknown; use native evidence not exit code alone. Monitor external manually started grind without adopting ownership; only verified owned Workflow worker can be interrupted via supervisor. Preserve process environment isolation, checkout exclusivity across roadmap/config/state variants and independent checkout concurrency.
- Deterministic direct worker/shared API tests and real disposable CLI race tests cover valid start, stale checkpoint under both locks, held/invalid/unauthorized requests, cross-profile visibility, manual contender, lost reply, interruption with durable disarm, explicit opt-in versus default off, later independent recovery and unchanged old relay evidence, and no duplicate/restart. Use deterministic engine/adapters at external boundaries, no live accounts. Preserve all previous safety checks; no resume-specific policy yet.

### Allowed Paths
- src/codegrinder/relay/__init__.py
- src/codegrinder/relay/workflows.py
- src/codegrinder/relay/workflows/**
- src/codegrinder/relay/worker.py
- src/codegrinder/relay/worker/**
- src/codegrinder/relay/worker_protocol.py
- src/codegrinder/relay/worker_protocol/**
- src/codegrinder/relay/operations.py
- src/codegrinder/relay/operations/**
- src/codegrinder/relay/reconciliation.py
- src/codegrinder/relay/reconciliation/**
- src/codegrinder/relay/types.py
- src/codegrinder/relay/types/**
- src/codegrinder/application/execution.py
- src/codegrinder/application/execution/**
- src/codegrinder/application/admission.py
- src/codegrinder/application/admission/**
- src/codegrinder/application/types.py
- src/codegrinder/application/types/**
- docs/RELAY.md
- tests/**

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- git diff --check

## RELAY-05-B: Route typed resume and recovery through the same locked API

### Status
pending

### Goal
Extend the qualified Workflow worker with existing recovery modes (R-05, R-11, R-15–R-17; architecture 14). No new recovery rules, force or cooperative control; complete private service interface before MCP.

### Dependencies
- RELAY-05-A

### Acceptance
- Implement native eligible resume/run-for-interrupted recovery, planning correction, CI and base-reconciliation selection through RELAY-05 shared execution API. Pin private immutable correction bytes/digest and exact observed checkpoint and registered candidate/input identity; final comparison under checkout then Workflow lock before existing recovery admission. Advisory RecoveryHint is not authorization. An explicitly authorized opt-in on a typed recovery uses the same R-18 durable intent/admission hooks; boot recovery of an actually interrupted admitted invocation follows ordinary run reconciliation, never automatic replay of this resume request, correction flags or old operation. A deliberate STOP or cancellation disarms the intent; no override of the core prior-boot rules. Invalid, held, stale, incompatible or noneligible requests refuse; never alter state, reset budgets, override checks/adapters or erase evidence.
- Tests exercise each supported recovery disposition and ordinary manual CLI equivalence on disposable saved states; compare exact correction bytes/CLI prompt-file semantics, stale check race, changed config, competing different roadmaps/config/state roots, external runner and surviving/unknown prior owner, denied grant, lost reply/dedup, STOP and new recorded Attempt, authorization/opt-in versus default off, and no cross-boot replay of relay recovery request. Verify actual worker path uses API and not terminal parsing/engine-in-daemon; no production repos or live provider evidence. Preserve supervisor and restart contracts.

### Allowed Paths
- src/codegrinder/relay/__init__.py
- src/codegrinder/relay/workflows.py
- src/codegrinder/relay/workflows/**
- src/codegrinder/relay/worker.py
- src/codegrinder/relay/worker/**
- src/codegrinder/relay/worker_protocol.py
- src/codegrinder/relay/worker_protocol/**
- src/codegrinder/relay/operations.py
- src/codegrinder/relay/operations/**
- src/codegrinder/relay/reconciliation.py
- src/codegrinder/relay/reconciliation/**
- src/codegrinder/relay/types.py
- src/codegrinder/relay/types/**
- src/codegrinder/application/execution.py
- src/codegrinder/application/execution/**
- src/codegrinder/application/admission.py
- src/codegrinder/application/admission/**
- src/codegrinder/application/types.py
- src/codegrinder/application/types/**
- docs/RELAY.md
- docs/DIAGNOSTICS.md
- docs/TROUBLESHOOTING.md
- tests/**

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- git diff --check

## RELAY-06: Implement private foreground daemon lifecycle and startup reconciliation

### Status
pending

### Goal
Build the long-lived daemon lifecycle over existing private services (R-06, R-15–R-17). No public/insecure network listener or advertised functional grind relay command until RELAY-06-A.

### Dependencies
- RELAY-05-B

### Acceptance
- Manage lifecycle and one-instance ownership per relay state/endpoint, graceful shutdown rejecting new work, flushing relay-only evidence without stopping workers or independent grind; preserve process-global CWD/env/umask/stdout. Load private config and reconcile all nonterminal/UNKNOWN operations using original service identity, durable result and fresh Workflow observations. Manager unavailable retains local saved read-only evidence with unknown live status and refuses unverified mutations.
- Internal/injected lifecycle tests exercise duplicate daemon, start/stop/exception/signal handling, conflicting state ownership, restart with running or completed worker, ambiguous launch and manager unavailability; host primitives already qualified. No public listener, tool bindings, auto-start Workflow or fake ready CLI.

### Allowed Paths
- src/codegrinder/relay/__init__.py
- src/codegrinder/relay/daemon.py
- src/codegrinder/relay/daemon/**
- src/codegrinder/relay/config.py
- src/codegrinder/relay/config/**
- src/codegrinder/relay/lifecycle.py
- src/codegrinder/relay/lifecycle/**
- src/codegrinder/relay/reconciliation.py
- src/codegrinder/relay/reconciliation/**
- src/codegrinder/relay/types.py
- src/codegrinder/relay/types/**
- examples/relay.toml
- docs/RELAY.md
- tests/**

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- git diff --check

## RELAY-06-A: Expose authenticated Streamable HTTP MCP listener

### Status
pending

### Goal
Qualify the foreground grind relay command and secure configurable local MCP transport (R-06, R-09, R-10, R-13; architecture 7, 9 and 15). No Workflow or host tool bindings yet; the endpoint initially exposes only authenticated protocol discovery with no user operation tools.

### Dependencies
- RELAY-06

### Acceptance
- Select verified maintained standards-compatible MCP implementation, Python 3.14 and dependency/security/SBOM/install compatibility; fail if unsafe/unsupported. Define separate relay config bind_address/port defaults 127.0.0.1:8765, independent explicit overrides, --conf, foreground help/readiness and same lifecycle. Support valid IPv4/IPv6 where available and port 1–65535; fail actionable on invalid address/port or conflict without fallback. No root, daemonization, public provisioning or triggered Workflow.
- Authenticate every MCP init/discovery/session/request with protected high-entropy per-client bearer credential mapped to explicit grant profile, safe secret storage/verifier and current revocation/reload semantics; fail closed on missing/invalid/revoked credentials and unsafe Host/Origin/rebinding. Do not log or expose secrets. Plain HTTP only on loopback; wildcard/nonloopback requires explicit TLS and operator network restrictions; invalid/missing TLS or credentials fails before listening. Never allow auth-free transitional paths.
- Unit/protocol tests use disposable credentials, reject invalid requests/Host/Origin, authentication/revocation and unsafe listener settings. Add independent host-only scripts/qualify-relay-mcp.sh for actual HTTP discovery on default and independently overridden bind/port, isolated actual TLS nonloopback endpoint, rejection of insecure anonymous/invalid TLS, conflict/unavailable address, foreground stop and no effect on independently supervised jobs. Optional real sockets in CI only if supported; no substitute for required host VERIFY. Document partial capability surface until later tool slices.

### Allowed Paths
- src/codegrinder/relay/__init__.py
- src/codegrinder/relay/daemon.py
- src/codegrinder/relay/daemon/**
- src/codegrinder/relay/config.py
- src/codegrinder/relay/config/**
- src/codegrinder/relay/lifecycle.py
- src/codegrinder/relay/lifecycle/**
- src/codegrinder/relay/mcp.py
- src/codegrinder/relay/mcp/**
- src/codegrinder/relay/transport.py
- src/codegrinder/relay/transport/**
- src/codegrinder/relay/authentication.py
- src/codegrinder/relay/authentication/**
- src/codegrinder/relay/tls.py
- src/codegrinder/relay/tls/**
- src/codegrinder/relay/policy.py
- src/codegrinder/relay/policy/**
- src/codegrinder/relay/types.py
- src/codegrinder/relay/types/**
- src/codegrinder/cli.py
- pyproject.toml
- uv.lock
- docs/SECURITY_AND_SBOM.md
- examples/relay.toml
- docs/RELAY.md
- README.md
- docs/INSTALLATION.md
- scripts/qualify-relay-mcp.sh
- tests/**

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- uv run --no-sync grind relay --help
- bash -n scripts/qualify-relay-mcp.sh
- host-only: bash scripts/qualify-relay-mcp.sh
- git diff --check

## RELAY-06-B: Bind MCP read-only inspection and bounded evidence tools

### Status
pending

### Goal
Expose only typed read tools over authenticated MCP using existing application/service functions (R-01, R-02, R-07–R-10, R-15; architecture 15). No mutating tool registration or business rule duplication.

### Dependencies
- RELAY-06-A

### Acceptance
- Register list_workflows, get_workflow_status, get_recovery_options, get_logs/list_artifacts/get_artifact and authorized operation status/output reads (get_command_status/get_command_output), plus host-file read only under explicit matching grant. Expose typed bounded schemas, read-only annotations only for genuinely read-only actions, timestamps/IDs/errors/cursors and stable data results. Derive authorization from authenticated context, not caller assertions; recheck policy/grants and expiry/revocation on every call.
- Tests invoke actual standard MCP client discovery and read calls against deterministic disposable data, including cross-Workflows/profiles, stale/unknown state, malformed/oversized inputs, cursor/rotation/output bounds, denied/revoked credentials and no mutation, provider call or hidden CLI. Agent-owned deterministic protocol tests may use standard client in-process transport if sandbox sockets are unavailable; actual HTTP/TLS remains independently required in host VERIFY. Extend existing MCP qualification script to verify real authorized reads and denied reads on exact candidate; no network/accounts beyond local test boundary.

### Allowed Paths
- src/codegrinder/relay/__init__.py
- src/codegrinder/relay/mcp.py
- src/codegrinder/relay/mcp/**
- src/codegrinder/relay/transport.py
- src/codegrinder/relay/transport/**
- src/codegrinder/relay/tools.py
- src/codegrinder/relay/tools/**
- src/codegrinder/relay/types.py
- src/codegrinder/relay/types/**
- docs/RELAY.md
- scripts/qualify-relay-mcp.sh
- tests/**

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- bash -n scripts/qualify-relay-mcp.sh
- host-only: bash scripts/qualify-relay-mcp.sh
- git diff --check

## RELAY-06-C: Bind MCP command, file and Workflow mutation tools

### Status
pending

### Goal
Expose remaining authorized typed mutation tools using only already-qualified relay services (R-03–R-06, R-08–R-12, R-15–R-18; architecture 15). No engine changes, new tool execution paths or vendor integration.

### Dependencies
- RELAY-06-B

### Acceptance
- Bind edit_file, execute_command/start_background_command/interrupt_command, start_workflow/resume_workflow/interrupt_workflow to existing service operations; bounded output and typed results distinguish denial/admission from actual execution. Generic commands never marked read-only. Expose only the existing explicitly authorized opt-in for R-18 on typed start/resume, default off, not implicit from remote access or MCP registration. Typed owned interruption uses the disarm contract; never replay generic commands, old relay operation IDs or recovery flags at boot. Enforce per-request authentication/current grant/ownership, exact checkpoint token and idempotency semantics; tool output is data, not permission to add tools, invoke commands or override guardrails. No workflow CLI spawning, parsing, or duplicated recovery rules.
- Tests use real standard MCP list/call and deterministic external boundary data, malformed/oversized inputs, policy denial/revocation, command/file constraints, explicit opt-in versus default off and denied boot-recovery authorization, bounded concurrent calls, durable operation IDs, lost responses, replay and disconnect/timeout without accidental cancellation. Agent-owned deterministic protocol tests may use standard client in-process transport if sandbox sockets are unavailable; actual HTTP/TLS remains independently required in host VERIFY. Extend local host MCP gate for harmless disposable authorized host operation and typed Workflow service binding with no production repo or provider account; preserve mandatory listener and read verification. Full installed Workflow E2E is RELAY-08-A/B.

### Allowed Paths
- src/codegrinder/relay/__init__.py
- src/codegrinder/relay/mcp.py
- src/codegrinder/relay/mcp/**
- src/codegrinder/relay/transport.py
- src/codegrinder/relay/transport/**
- src/codegrinder/relay/tools.py
- src/codegrinder/relay/tools/**
- src/codegrinder/relay/types.py
- src/codegrinder/relay/types/**
- docs/RELAY.md
- scripts/qualify-relay-mcp.sh
- tests/**

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- bash -n scripts/qualify-relay-mcp.sh
- host-only: bash scripts/qualify-relay-mcp.sh
- git diff --check

## RELAY-07: Ship systemd user-service integration and installer

### Status
pending

### Goal
Deliver first-class service-manager deployment of the existing foreground relay daemon, with shipped unit/configuration assets and repeatable installation/removal tooling (R-06, R-13; architecture section 7.3). Limit scope to Linux systemd user-unit setup, lifecycle, packaging and qualification; do not change Workflow supervision or redesign the relay transport.

### Dependencies
- RELAY-06-C

### Acceptance
- Ship a `codegrinder-relay.service` user-unit template, sample relay configuration and the required `scripts/sysd-codegrinder-setup.sh [--help | --install | --uninstall | --status]` utility. Accept exactly one option, show help on no arguments, reject unknown or conflicting options with actionable nonzero errors, and make status read-only with installation, enablement, runtime and known health reported distinctly. Assets are obtainable for the exact installed Codegrinder candidate (candidate-matched source retrieval or canonical packaged resources, no duplicate canonical copies); docs describe supported installation from source or distribution. Unit invokes the same foreground `grind relay` entry point, with an absolute selected executable path and optional absolute config path, non-root identity, journal logging, bounded daemon failure restart and graceful stop. No shell activation, secrets in unit files, implicit root installation, automatic linger or external connectivity provisioning.
- Installation validates prerequisites and paths, installs/reloads only its managed user unit, is repeatable, and never starts/enables or changes linger; use the established same-UID noninteractive user-manager checks and leave activation/linger provisioning to separate operator actions; provide explicit start/stop/restart/enable/disable, status, journal, logout/linger, upgrade/reinstall instructions. Preserve existing relay configuration, keys, unrelated units and files; refuse conflicting unmanaged units. Uninstallation is repeatable, stops/disables/removes only the managed relay service and reloads the user manager; never deletes the installed CLI, configuration, credentials, state, audit/output, or interrupts independent jobs/Workflows. Document that the script installs/manages the relay only, preserves configured listener address/port and does not install or control any AI harness or remote infrastructure; the optional Codex Remote service is handled independently in RELAY-09.
- Test CLI/path validation, rendering and systemd escaping (including spaces), setup-script help/no arguments, invalid/conflicting options, read-only status before/after installation and service lifecycle, repeat install/uninstall, explicit activation, ownership conflicts, missing manager, failure cleanup and no unrelated modification. Implement `scripts/qualify-relay-systemd.sh` as independent host VERIFY with actual non-root systemd user manager, installed candidate, dedicated pre-provisioned non-root test account or genuinely isolated harness-only fixture units/assets/config/state under the manager's actual unit search path, with unrelated sentinel; use the common unprivileged/noninteractive, rendered-unit static validation, actual persistent installer proof and bounded cleanup contract; install twice, start with a disposable explicitly configured listener address/port and observe authenticated readiness and logs, verify the listener settings survive restart/reinstall, stop/restart and uninstall twice while an owned long-lived job and an independent process keep running, verify preserved state/config and foreground operation. Fail when manager prerequisites or ownership evidence are missing. Clean only owned test resources; never modify the operator's live service or automatically enable linger.

### Allowed Paths
- examples/codegrinder-relay.service
- src/codegrinder/relay/resources/**
- examples/relay.toml
- scripts/sysd-codegrinder-setup.sh
- scripts/qualify-relay-systemd.sh
- tests/**
- pyproject.toml
- README.md
- docs/RELAY.md
- docs/INSTALLATION.md
- docs/TROUBLESHOOTING.md

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- uv run --no-sync grind relay --help
- bash -n scripts/sysd-codegrinder-setup.sh
- bash -n scripts/qualify-relay-systemd.sh
- host-only: bash scripts/qualify-relay-systemd.sh
- git diff --check

## RELAY-08: Qualify distribution installs and service asset accessibility

### Status
pending

### Goal
Qualify supported isolated wheel/sdist installations and candidate-matched service assets using existing packaging/CI, not a new packaging framework (R-06, R-13, R-15; architecture 7.3 and 16). No integrated Workflow runtime or engine change.

### Dependencies
- RELAY-07

### Acceptance
- Extend current isolated wheel/sdist install smoke tests in .github/workflows/python-tests.yml and corresponding tests using actual installed grind relay --help and required Python worker entry point import/availability; prove CLI, package resources, unit/template/setup scripts obtainable from supported candidate-matched distribution or exact source procedure with byte identity. Include Codex Remote setup asset retrieval if provided by the same package/source; no binary/vendor installation. Avoid duplicate canonical assets and preserve prior packaging targets.
- Tests verify both installed candidate forms under isolated prefix, correct resource paths/versions, access to required scripts and template, optional dependency import and no unintended daemon startup. Document exact installation/asset retrieval and supported environments. Existing quality/security/SBOM/coverage and CLI compatibility gates remain unchanged. Full feature delivery is not claimed before RELAY-08-B.

### Allowed Paths
- src/codegrinder/relay/__init__.py
- src/codegrinder/relay/resources.py
- src/codegrinder/relay/resources/**
- pyproject.toml
- .github/workflows/python-tests.yml
- README.md
- docs/RELAY.md
- docs/INSTALLATION.md
- docs/SECURITY_AND_SBOM.md
- docs/GETTING_STARTED.md
- examples/relay.toml
- examples/codegrinder-relay.service
- tests/**

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- git diff --check

## RELAY-08-A: Qualify installed relay nominal Workflow and host operations

### Status
pending

### Goal
Prove actual installed daemon, worker and shared API on the normal monitor/repair/resume path (R-01–R-13, R-15–R-17; architecture 16). Integration tests and evidence only, no runtime redesign; failure/restart matrix belongs to RELAY-08-B.

### Dependencies
- RELAY-08

### Acceptance
- Implement scripts/qualify-relay-e2e.sh normal-path cases for independent host VERIFY. Install exact candidate in private environment; run actual foreground authenticated MCP service and generic independent standard client on default and independently overridden bind/port in isolated context; never stop existing listeners or use production repositories/credentials. Use disposable Git projects and deterministic offline agent/provider/GitHub substitutes at external boundaries only, not fake CLI, shared API, worker or supervisor.
- Observe two disposable Workflows on distinct checkouts including actual independently launched grind; verify no adoption, inspect saved controlled STOP and bounded logs/artifacts/recovery advice via MCP, run harmless authorized host diagnostic and fixture-free repair/file edit, supply immutable correction and resume via actual independent Python worker/API; verify new recorded Step Attempt and native disposition. Compare equivalent ordinary CLI results; verify typed MCP does not spawn/parse human CLI. Retain actual observed output and identities; no live provider/GitHub qualification claim.
- Use same script in independently qualified normal mode (--scenario nominal); exact accepted invocation documented and tested; use existing result contract. Existing listener, process and systemd qualification are already-verified predecessor prerequisites and mandatory exact-candidate reruns in RELAY-08-B; this slice adds nominal E2E only; if failure exposes a required production-code change outside this PR, record the failing evidence and stop the affected gate for operator-reviewed scope correction; continue safe independent authorized tests/docs, no unqualified pass or silent follow-up. Ordinary in-scope harness defects are corrected.

### Allowed Paths
- scripts/qualify-relay-e2e.sh
- docs/RELAY.md
- docs/INSTALLATION.md
- docs/GETTING_STARTED.md
- tests/**

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- bash -n scripts/qualify-relay-e2e.sh
- host-only: bash scripts/qualify-relay-e2e.sh --scenario nominal
- git diff --check

## RELAY-08-B: Qualify installed restart, recovery, isolation and delivery

### Status
pending

### Goal
Complete integrated adverse/failure and lifecycle verification plus final operator guide (R-01–R-13, R-15–R-18). Extend the real installed E2E harness (no arguments executes all nominal and adverse cases); no runtime redesign, new functionality or external/mobile vendor qualification.

### Dependencies
- RELAY-08-A

### Acceptance
- Extend scripts/qualify-relay-e2e.sh with independent daemon disconnect/reconnect/shutdown/restart while owned background command/Workflow runs and completion while relay offline; recover exact original operation ID/unit/invocation and actual durable exit after unit unload, missing/ambiguous result UNKNOWN with no redispatch, stale/replayed recovery and no cancellation on client timeout. Test deterministic boot change without rebooting live host, explicit verified interrupt and unrelated worker survival. Use real installed candidate, actual systemd user manager, standard authenticated local client and disposable offline Workflow data; verify real boundary evidence, not just substitute state.
- Prove checkout exclusion for same checkout distinct roadmap/config/state-root and manual/relay contender, independent checkout concurrency, manually launched Workflow observational only, no unrelated resource disruption, output/audit retention and safe cleanup. Re-execute nominal case and scoped actual boot-recovery, recovery-service, supervisor, command worker, process-reconciliation, MCP listener and systemd installer gates against the exact final candidate using existing standalone/result.json contract. Prove relay-owned old-operation evidence is never replayed and any opt-in native recovery remains independent under the established R-18 guarantees. Actual native Linux or Windows/WSL reboot and paired Codex reconnect are documented discretionary manual tests only; no execution, evidence submission, handoff, receipt or signoff requirement and no CI/VERIFY/merge/dependency gate. Missing prerequisites/ambiguous mandatory evidence fails; never weaken checks. Final real gate requires all scoped evidence, CI and independent review. No provider credentials or account/mobile dependency.
- Finalize generic operator guide for foreground/setup, private config and registration, credentials provisioning/rotation/revocation and TLS/network policy, local generic MCP connection, service health/journal, host-command risk, owned versus manual work, lock exclusivity, reboot/logout, operation evidence and safe recovery. Reference Codex Remote as an independent optional local harness with its own setup guide; no vendor integration or active grind.toml change. If evidence requires a production-code change outside scope, stop the affected gate for reviewed scope correction with the failing evidence; continue safe independent authorized tests/docs, correct ordinary in-scope harness defects, and never waive or mark an unpassed gate successful.

### Allowed Paths
- scripts/qualify-relay-e2e.sh
- docs/RELAY.md
- docs/GETTING_STARTED.md
- docs/INSTALLATION.md
- docs/TROUBLESHOOTING.md
- docs/SECURITY_AND_SBOM.md
- README.md
- tests/**

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- uv run --no-sync grind relay --help
- bash -n scripts/qualify-relay-e2e.sh
- host-only: bash scripts/qualify-codegrinder-recovery-systemd.sh
- host-only: bash scripts/qualify-codegrinder-boot-recovery.sh
- host-only: bash scripts/qualify-relay-supervisor.sh
- host-only: bash scripts/qualify-relay-command-worker.sh
- host-only: bash scripts/qualify-relay-processes.sh
- host-only: bash scripts/qualify-relay-mcp.sh
- host-only: bash scripts/qualify-relay-systemd.sh
- host-only: bash scripts/qualify-relay-e2e.sh
- git diff --check
