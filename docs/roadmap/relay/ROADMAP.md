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
For all new repository-owned qualification scripts implement the version-1
CODEGRINDER_CHECK_ARTIFACT_DIR/result.json contract and standalone operation.
Relay delivery is limited to the standalone relay, authenticated MCP interface,
local configuration and systemd integration. Independent real local MCP and
installed-host process/service qualification is mandatory. RELAY-09 is separate
optional convenience tooling for systemd deployment of an existing Codex Remote
installation, with no relay dependency. Deliver RELAY-09 first in roadmap order
so operators can remotely monitor, troubleshoot and resume independent grind
processes using Codex Remote before any relay implementation. Any future
Codex Remote capability that can operate without the relay belongs before
relay-dependent work; preserve independent component contracts. The PR
identifiers remain stable; document order determines execution priority.
After RELAY-09, deliver RELAY-10 as an independent core correctness change:
checkout-wide execution exclusion while retaining per-roadmap history. No
ChatGPT plugin, external tunnel, new remote infrastructure, AI harness binary
installation or account/mobile acceptance is in scope for relay qualification.
An external client may use MCP without becoming a Codegrinder dependency.
The CLI and MCP tools share the same transport-independent Python application
API (R-15); incremental extraction in RELAY-01 and RELAY-05, not CLI subprocess
wrapping or a second workflow engine. Independent worker execution is retained.
R-16 requires a versioned persistent operation protocol, file registry and
transient systemd user worker supervision; no live worker IPC service.
R-17 requires checkout-wide execution exclusion for all invocation paths.
-->

## RELAY-09: Ship optional Codex Remote systemd installer and uninstaller

### Status
pending

### Goal
Provide separately installable Linux systemd user-service tooling for an existing authenticated and paired Codex Remote installation (R-14; architecture section 1.2). This is an operator convenience, not an adapter or relay integration. It has no dependency on the relay implementation and is the first delivery item: enable remote monitoring, troubleshooting and resumption of standalone grind processes through the existing Codex Remote host connection before implementing the relay. No relay listener or MCP registration is needed. Any future independently operable Codex Remote functionality must also precede relay-dependent work.

### Dependencies
- none

### Acceptance
- Ship a `codex-remote.service` user-unit template and the required `scripts/sysd-codex-remote-setup.sh [--help | --install | --uninstall | --status]` utility, matching the common setup-script convention in R-14 and architecture section 1.1. Accept exactly one option; no arguments displays help; unknown/conflicting options fail with actionable nonzero errors. The read-only status action reports installed/enabled/runtime state separately from native daemon health, explicitly identifying unknown/unavailable health. At planning time verify the current supported Codex CLI Remote Control lifecycle, appropriate systemd unit type and pairing-state behavior using upstream documentation/source; use the supported foreground path if suitable or native managed-daemon start/stop with correct health semantics. Document supported CLI versions/limitations; refuse an unsupported CLI, unresolved executable or conflicting unmanaged daemon/unit with actionable diagnostics. Preserve the existing non-root user's HOME, effective CODEX_HOME, required PATH, credentials and pairing identity; use resolved paths, safe systemd escaping and journal logging. Do not install/update Codex, perform login or pairing, or embed secrets in a unit.
- Installation is opt-in and idempotent, installs/reloads only its own user unit, and does not start/enable it or enable linger without explicit operator action. Uninstallation is idempotent, stops/disables and removes only the managed unit, reloads the manager, and preserves the Codex binary, configuration, authentication, pairing and session data. No dependency or lifecycle coupling with the relay service or independently supervised grind Workflows. Document host-by-host installation, safe transition from manual operation, explicit start/stop/restart/enable/disable, actual daemon health (not merely active systemd status), journal, logout/boot and operator-managed linger, upgrades and removal. Warn that stopping/restarting Codex Remote may interrupt Codex-owned work; document how to confirm mobile reconnect without re-pairing on the already paired host.
- Test help/no arguments, invalid/conflicting options, read-only status before/after install and service lifecycle, prerequisite/path validation, rendering including paths with spaces, repeat install/uninstall, unmanaged conflicts, missing manager, explicit activation, native start/stop behavior or foreground supervision, and preservation of state and unrelated services. Provide `scripts/qualify-codex-remote-systemd.sh` as independent host VERIFY using an actual non-root systemd user manager and disposable deterministic Codex CLI substitute; prove managed unit start/stop/restart, restart policy or documented native daemon behavior, persistent user context, explicit enable/disable, removal and unrelated sentinel survival. Retain qualification evidence using the existing result contract. Do not touch real Codex credentials or pairings, live services or active jobs. Provide a separate documented manual acceptance procedure on an operator-approved paired host to verify reconnect after restart and reboot, including any version-specific limitations; do not claim actual paired-host continuity from substitute tests. No real account, mobile client or external network is mandatory for automated qualification, and relay delivery does not depend on this item.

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

## RELAY-10: Enforce one active Workflow per repository checkout

### Status
pending

### Goal
Correct the current repository-plus-roadmap runner lock granularity by establishing an authoritative repository-checkout execution lock in addition to the existing Workflow lock (R-17; architecture section 1.4). Preserve independent per-roadmap state and history. This is a foundational Codegrinder core correctness change, independent of the relay; deliver immediately after RELAY-09. Do not introduce relay transport or redesign Workflow stages.

### Dependencies
- none

### Acceptance
- Define a single canonical physical checkout identity and stable checkout-specific lock/owner record location independent of roadmap, configuration, invocation spelling or XDG state roots. Validate Git top-level and checkout-specific admin directory, symbolic/relative aliases, separate physical checkouts and Git worktree behavior; prefer a private checkout administrative lock adjunct, never a tracked file or per-roadmap lock. No alternate fallback lock domain. Keep existing per-roadmap state-directory derivation and history compatible. Resolve locking failures explicitly; do not modify Git refs or overwrite/delete a live lock inode.
- Every ordinary run/resume mode (including explicit PR, force, correction/decomposition, CI and base reconciliation) uses the same reusable checkout execution admission, acquiring the checkout-level lock first and existing Workflow runner lock second, before admission/effects, retaining both through execution/reconciliation and releasing in reverse order. Conflict with an active different roadmap/config/state root returns an actionable refusal, without mutation or budget consumption. Read-only explain/diagnose remains lock-free. Preserve existing fixture, workflow and recovery gates and independent physical checkout concurrency; no distributed lock or new Workflow stage.
- Persist private validated checkout-owner identity, exact Workflow/state-root identity and available process/boot/start evidence before effects. After owner crash/restart, prove prior execution and its descendants are no longer active using authoritative existing recovery/fixture/process checks before allowing a competing Workflow. Missing/corrupt/ambiguous owner or liveness evidence fails closed; no PID-only adoption, forced clearing, state/history rewrite or auto-resume. Preserve legacy execution evidence; document coordinated upgrade with legacy runners stopped/reconciled and that nonparticipating executables cannot be excluded by this new lock. Provide actionable active/unknown conflict diagnostics.
- Deterministic and real local subprocess tests with disposable checkouts prove races across roadmap/config/state-root variants and canonical aliases, independent checkout concurrency, all run/resume modes, lock ordering, crash release with live or unknown survivor, explicit recovery after proved termination, malformed/foreign records, and read-only inspection during execution. Prove pre-existing per-roadmap checkpoints remain separately available. Exercise CLI entry points and reusable admission, with no live agent credentials; no changes to the active grind.toml. Document the new core runner contract for RELAY-05 to reuse.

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
- src/codegrinder/application/**
- tests/**
- docs/ARCHITECTURE.md
- docs/CONFIGURATION.md
- docs/DIAGNOSTICS.md
- docs/TROUBLESHOOTING.md
- docs/RELAY.md

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- git diff --check

## RELAY-01: Establish shared Python inspection API and Workflow registry

### Status
pending

### Goal
Implement validated operator-owned relay configuration, canonical registered Workflow identity, and structured offline status/recovery snapshots via a shared transport-independent Python application API (R-01, R-07, R-11, R-15; architecture sections 1.3 and 2). Reuse the existing configuration, diagnostic snapshot, state directory and recovery guidance. Extract only the existing CLI-specific resolution and inspection behavior needed by both frontends; leave execution/admission extraction to RELAY-05. Keep this PR internal: no MCP listener, command execution, daemon lifecycle or Workflow mutations. Reuse the checkout identity established in RELAY-10.

### Dependencies
- RELAY-10

### Acceptance
- Strict relay configuration defines a separate default XDG config/state location, stable registered Workflow IDs, explicit absolute resolved repository/CWD/configuration/roadmap and invocation options; invalid or aliased identities, missing inputs, ambiguous selection and path errors are refused with actionable sanitized diagnostics. Existing grind.toml validation/identity and CLI behavior are preserved. Different roadmaps in one checkout remain separately registered/inspectable but share its execution lock; two aliases of the same Workflow are rejected. Extract shared repository/CWD/configuration/roadmap/guide/state resolution into the application layer (proposed `src/codegrinder/application/`), using explicit paths and a single canonical implementation, with the CLI delegating to it. No daemon-global chdir/environment/umask mutation.
- Structured, timestamped inspection identifies the correct registered Workflow, current/last saved PR, stage, Step Attempt, historical adapter and known CI/review disposition. It distinguishes absent/corrupt/unsupported state, observed active, stopped, completed and unknown worker situations; offline data cannot claim fresh external observations. No state writes, provider invocation, network calls or runner-lock acquisition during inspection.
- Reuse RecoveryHint as bounded advisory structured guidance; test two distinct repositories and two roadmaps in one repository, configuration changes, held/stopped/active/missing/invalid cases, and concurrent independent runner inspection without ownership or mutation. Evidence must distinguish observed process ownership from a stale recorded PID. Public explain output and existing recovery tests remain compatible; CLI explain and relay inspection use the same structured Python inspection functions, not a CLI call or text parser. Exercise direct application API and CLI parity, explicit invocation CWD with config elsewhere, and absence of relay/MCP dependencies in core.

### Allowed Paths
- src/codegrinder/relay/**
- src/codegrinder/application/**
- src/codegrinder/cli.py
- src/codegrinder/config.py
- src/codegrinder/diagnostics.py
- src/codegrinder/diagnostic_state.py
- src/codegrinder/recovery_guidance.py
- tests/**
- docs/RELAY.md
- docs/ARCHITECTURE.md
- examples/relay.toml

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- git diff --check

## RELAY-02: Implement bounded evidence and file access

### Status
pending

### Goal
Implement transport-independent access policy and bounded Workflow evidence and host file operations (R-02, R-04, R-10; architecture sections 2–3). Deliver actual read/edit contracts and protections before introducing command execution or a public client interface.

### Dependencies
- RELAY-01

### Acceptance
- Operator-owned profiles independently grant registered Workflow inspection, Workflow control and host maintenance, deny missing authority by default, and distinguish artifact visibility from explicit host file reads and edits. Policies cannot be changed through the service's file interface.
- Retrieve recorded logs and artifacts by exact Workflow/PR/attempt and authorized identifiers, with bounded reads, cursor/rotation/truncation indicators and explicit absent/unknown evidence. Support local-only historical coding evidence without implicit remote provider assessment. Tests cover concurrent append/rotation, invalid identifiers, multiple Workflows and sensitive data handling.
- Read permitted regular files and perform bounded expected-digest atomic edits within explicitly configured roots. Deny state/attempt journals, immutable evidence, control keys/config, managed worktrees, fixture-owned paths and Git metadata through the structured edit path. Test traversal, symlink substitution, stale digest, concurrent change, oversized input, interrupted write, denied roots and authorized edit with audit digests. Preserve original artifacts and permissions; no generic claim of shell confinement.

### Allowed Paths
- src/codegrinder/relay/**
- tests/**
- docs/RELAY.md
- examples/relay.toml

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- git diff --check

## RELAY-03: Implement durable operation admission and audit

### Status
pending

### Goal
Provide transport-independent operation admission, durable job identity, a versioned file-based worker execution/evidence protocol, bounded lifecycle records and private audit/output retention contracts (R-06, R-08, R-10, R-16; architecture section 4). This is the persistence and concurrency boundary; defer actual process launch and MCP transport to later PRs.

### Dependencies
- RELAY-02

### Acceptance
- Validate typed operation requests, grants, configured execution limits and normalized input identity before durable admission; atomically assign unique operation IDs, and bind request IDs to the authorized normalized request. An identical retry returns the same ID; reuse with different inputs or authority is refused, including concurrent attempts.
- Implement private persistent operation directories under the relay XDG state root, versioned immutable request.json, started.json, result.json, relay dispatch/observation/audit records and bounded output logs as described in architecture section 4.2. Reserve a globally unique validated operation ID and derived unique nonreused unit name, pin normalized authorized typed request, caller identity/idempotency key, exact registered Workflow/CWD/config/input digest and candidate identity, then durably persist before issuing any launch. Atomically serialize admission and worker claim, validate record identity/version/authority, preserve single terminal-record ownership and immutable evidence; reject duplicate/conflicting claims, malformed/foreign/unsupported records and incompatible upgrade interpretation. Use atomic durable storage, private permissions, safe paths, sensitive-field handling and separate audit/identity/terminal retention from expirable output. Define optional supervised finalizer evidence without requiring it after every crash or allowing conflicting writers.
- Persist distinct accepted, dispatch requested, start, execution, terminal or uncertain observations, actual exit/signal and timestamps, owner unit/invocation/PID/boot/start identity evidence and request/result linkage independently of Workflow state. Distinguish controlled STOP and complete Workflow from worker/process disposition; expose UNKNOWN as unreconciled, not safe-to-retry. Reopening the registry preserves operation identity and never converts acceptance into success, recreates an uncertain operation or loses terminal evidence when the unit is unloaded. Implement bounded output retrieval with monotonic cursor, rotation/expiry/gap semantics and private audit summaries.
- Deterministic fault-injection tests cover concurrent duplicate admission/worker claim, malformed or incompatible requests/store, denied authority, PID/invocation mismatch, storage exhaustion, interrupted/partial durable updates at every record boundary, restart and expiry/retention including terminal evidence preservation. Test crash between acceptance and dispatch, between dispatch and recorded reply, between start and final record, and worker completion while the relay is offline using simulated observations; do not infer absent evidence as success or no execution. Reject invalid transitions; enforce operation ownership and distinguish operation state from Workflow stage. Do not launch real processes in this PR.

### Allowed Paths
- src/codegrinder/relay/**
- tests/**
- docs/RELAY.md
- examples/relay.toml

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- git diff --check

## RELAY-04: Supervise authorized host commands independently

### Status
pending

### Goal
Implement the Linux job execution and reconciliation backend behind a ProcessSupervisor interface with SystemdProcessSupervisor as the first backend, using independently supervised transient systemd user service units and its D-Bus control interface for relay-owned commands (R-03, R-06, R-08, R-10, R-16; architecture sections 3–4). Provide reusable operation dispatch, bounded output and interruption to later Workflow control and MCP. No relay server listener or agent-model execution.

### Dependencies
- RELAY-03

### Acceptance
- Under explicit host-maintenance authority, execute ordinary argv commands or explicitly requested shell form with resolved CWD and selected non-root user environment, bounded timeout/resource/output settings, captured stdout/stderr and actual exit/signal/duration. No implicit privilege elevation; ordinary commands cannot be treated as inherently read-only. Return operation ID promptly for background or longer commands and support bounded incremental output.
- Encapsulate start/get status/interrupt/reconcile as typed operations through a supported systemd D-Bus integration (verify host support and Python 3.14/dependency/security/SBOM compatibility; update package/lockfile only if required). Create one transient non-root user service per reserved operation ID, with exact configured CWD/environment, no relay-unit lifecycle dependency and Restart=no. Query fresh unit/invocation, service state, main PID and exit/signal data; reuse recovery.process_identity/process_status with boot and start identity, check surviving descendants and verified unit/control group before every control. Do not assume a continuous D-Bus subscription or claim health from service status alone. Preserve a structured distinction between manager unavailable, conclusive failure, running and uncertainty.
- Connect durable request/start/result evidence to the actual supervisor path. Verify the worker claim/start identity before effects and independently retain terminal/output evidence even if the relay exits or systemd unloads the unit. On reconnect reconcile every nonterminal/unknown operation via original exact unit name, invocation and process evidence, recover running jobs and completed results, and leave ambiguous launch/exit UNKNOWN; do not redispatch. Handle pre-spawn failure, lost launch reply, worker disappearance, PID/invocation/boot reuse, manager loss, conflicting evidence, missing or collected units and finalizer failure without blind retry or false success. An interruption request uses verified owned unit/invocation and observes actual termination of its descendants; refuse external/reused identity. No automatic restart or resume of Workflow or arbitrary command.
- Deterministic unit/fake-supervisor tests exercise admission, concurrency, timeout, interrupted commands, every launch/record crash window, manager unavailability, mismatched identity, boot change, retention/collection and denial. Implement `scripts/qualify-relay-processes.sh` and execute it only through independent host VERIFY: real non-root Linux systemd user manager, private temporary test context, short successful/failing commands, a long controlled job surviving caller exit/reconnect, and a job finishing while caller is absent. Exercise crash after actual systemd launch but before relay response recording, exact original unit reconciliation with identity evidence and no duplicate, retained actual exit evidence after unit unload, missing terminal evidence yielding UNKNOWN, explicit interruption/descendant cleanup and unrelated process survival. Verify exact observed output, service/process/invocation identity and exit state, no worker auto-restart; cleanup only owned resources. Missing prerequisites or ambiguous required qualification evidence fail the gate. Do not reboot or manipulate production host resources to test boot change.

### Allowed Paths
- src/codegrinder/relay/**
- src/codegrinder/recovery.py
- pyproject.toml
- uv.lock
- tests/**
- scripts/qualify-relay-processes.sh
- docs/RELAY.md
- docs/INSTALLATION.md
- examples/relay.toml

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- host-only: bash scripts/qualify-relay-processes.sh
- git diff --check

## RELAY-05: Share Python execution API and integrate typed Workflow control

### Status
pending

### Goal
Implement typed start/resume and owned Workflow interruption using the same Python application API as the CLI and normal admission controls (R-05, R-07, R-11, R-12, R-15, R-16, R-17; architecture sections 1.3, 1.4, 4 and 5). Extract existing CLI context/adapter assembly, invocation validation, stopped-PR inference and locked execution/admission into shared typed functions that call DefaultOrchestrator through its existing contract. Wire the independent Python worker to the shared API using the existing job supervisor. No human-facing CLI subprocess wrapper, separate workflow engine, new adapter, or root or forced execution path.

### Dependencies
- RELAY-04

### Acceptance
- Typed requests resolve the exact registered repository/CWD/configuration/roadmap and installed Codegrinder candidate identity; require Workflow-control grant, operation request ID, observed checkpoint token, and correct existing recovery options. Use normal run, planning correction, CI and base-reconciliation modes where eligible; pass the exact bounded immutable correction bytes from private retained evidence to the shared API, preserving digest and existing CLI prompt-file semantics, not shell-interpolated arguments. Worker is a separately supervised process using the exact registered invocation context; typed API does not invoke the human-facing CLI, and engine execution never runs inside the relay daemon. Invalid, stale, incompatible or held requests produce a structured refusal.
- Both ordinary CLI and Python worker call the same shared execution/admission API, preserving RELAY-10's checkout-level lock first and authoritative single_runner lock second, with final checkpoint compare and admission under both with existing state/provenance and recovery checks, including races with independently started grind. Never modify state to clear a blocker, bypass budgets or checks, change adapter identity, or claim resume success before observed worker/admission/attempt evidence. Monitor independently started workers without assuming ownership; cancel only the verified relay-owned Workflow job, preserving existing interruption semantics. Bind worker evidence to operation/unit/invocation and Workflow identity. A different roadmap in the same checkout must be refused while any Workflow there is active; preserve separate state and permit independent checkouts. No live worker control protocol or cooperative checkpoint pause is introduced.
- Tests exercise valid recovery modes and exact invocation options, ordinary manual CLI and adapter regression, same-Workflow concurrent admission, competing roadmaps/config/state roots within one checkout, distinct independent checkouts, stale state/configuration, concurrent external CLI runner, prior crash with a live or unknown survivor, denied control/grant, lost reply retries, interruption and credible status/attempt reporting. Exercise direct API, independently supervised worker and real CLI admission against disposable saved states, proving equivalent native validation, recovery dispositions and CLI behavior including exit codes; prove the stale check cannot race a competing admission. Include an architectural regression test ensuring typed workflow dispatch never invokes cli.main, launches the human-facing grind CLI, or parses terminal text, and that daemon-global environment/CWD/umask are not changed. No live provider credentials or network calls in unit/CI tests.

### Allowed Paths
- src/codegrinder/relay/**
- src/codegrinder/application/**
- src/codegrinder/cli.py
- src/codegrinder/config.py
- src/codegrinder/engine.py
- src/codegrinder/interfaces.py
- src/codegrinder/recovery_guidance.py
- src/codegrinder/diagnostic_state.py
- src/codegrinder/diagnostics.py
- src/codegrinder/runner_lock.py
- src/codegrinder/repository_lock.py
- tests/**
- docs/RELAY.md
- docs/ARCHITECTURE.md
- docs/CONFIGURATION.md
- docs/DIAGNOSTICS.md
- docs/TROUBLESHOOTING.md

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- git diff --check

## RELAY-06: Deliver the foreground relay daemon and configurable MCP interface

### Status
pending

### Goal
Expose the implemented relay capabilities through the foreground `grind relay` daemon itself, using an authenticated standard Streamable HTTP MCP endpoint (R-06, R-09, R-10; architecture sections 1, 3, 6). Implement CLI/service startup and shutdown, independently configurable bind address and port, local trust and tool schemas as a thin adapter over the already implemented relay services/shared Python API (R-15), without introducing hosted access, product-specific client integrations, a second model or a chat UI.

### Dependencies
- RELAY-05

### Acceptance
- `grind relay` starts the long-lived daemon in the foreground with separate relay configuration, optional explicit `--conf`, actionable help/readiness/error output and one-instance ownership; it neither starts a Workflow nor daemonizes itself. Graceful Ctrl-C/shutdown stops accepting work, flushes relay state and leaves owned jobs/independent grind processes unaffected. Restart loads the operation registry and reconciles all nonterminal/UNKNOWN operations with exact systemd unit/invocation, durable worker evidence and fresh Workflow observations; restore status/output for running and completed jobs without replay, including lost launch responses and worker completion while offline. Relay-manager unavailability exposes read-only saved evidence with unknown live status and refuses unverified mutations. No worker socket/listener or persistent connection. Unit tests exercise default/explicit config, independent address and port overrides, bad endpoint, duplicate daemon and shutdown behavior.
- Define separate bind-address and port settings in relay configuration with defaults `127.0.0.1` and `8765`; prove actual default and explicit listen endpoints, IPv4/IPv6 where supported, rejection of invalid addresses and ports outside 1–65535 and actionable address-in-use failure without silent fallback. Plain HTTP is permitted only on loopback; explicit non-loopback (including wildcard) requires valid TLS configuration and operator-managed network restrictions. Fail closed before binding on invalid TLS or missing required authentication. Require bearer credentials mapped to explicit local grant policy on every MCP request/session, reject missing/invalid/revoked credentials and unsafe Origin/Host requests; no credentials in tool results, logs, examples or Git. Validate dependency compatibility with Python 3.14, lockfile, packaged installation, security/SBOM and standard Streamable HTTP interoperability before selecting the MCP implementation.
- Real local MCP client tests exercise discovery and tool invocation with typed schemas, read-only annotations only on true reads, malformed/oversized requests, policy denials and revoked credentials, bounded concurrent calls, output cursors, disconnect/reconnect, durable operation ID and no accidental cancellation on request timeout. Direct protocol tests use ephemeral local credentials and real loopback HTTP; exercise actual TLS on an explicitly configured non-loopback test endpoint in an isolated environment and prove unsafe plain HTTP and anonymous listeners are refused. Deterministic CI uses disposable data and no external account. Keep transport details outside the workflow engine. MCP handlers bind validated typed inputs to shared application/service operations and serialize structured results; no CLI parsing, subprocess-based Workflow implementation or duplicated business rules. Service has no authority to bypass existing runner/recovery guards.

### Allowed Paths
- src/codegrinder/relay/**
- src/codegrinder/cli.py
- tests/**
- pyproject.toml
- uv.lock
- README.md
- docs/RELAY.md
- docs/INSTALLATION.md
- docs/SECURITY_AND_SBOM.md
- examples/relay.toml

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- uv run --no-sync grind relay --help
- git diff --check

## RELAY-07: Ship systemd user-service integration and installer

### Status
pending

### Goal
Deliver first-class service-manager deployment of the existing foreground relay daemon, with shipped unit/configuration assets and repeatable installation/removal tooling (R-06, R-13; architecture section 1.1). Limit scope to Linux systemd user-unit setup, lifecycle, packaging and qualification; do not change Workflow supervision or redesign the relay transport.

### Dependencies
- RELAY-06

### Acceptance
- Ship a `codegrinder-relay.service` user-unit template, sample relay configuration and the required `scripts/sysd-codegrinder-setup.sh [--help | --install | --uninstall | --status]` utility. Accept exactly one option, show help on no arguments, reject unknown or conflicting options with actionable nonzero errors, and make status read-only with installation, enablement, runtime and known health reported distinctly. Assets are obtainable for the exact installed Codegrinder candidate; docs describe supported installation from source or distribution. Unit invokes the same foreground `grind relay` entry point, with an absolute selected executable path and optional absolute config path, non-root identity, journal logging, bounded daemon failure restart and graceful stop. No shell activation, secrets in unit files, implicit root installation, automatic linger or external connectivity provisioning.
- Installation validates prerequisites and paths, installs/reloads only its managed user unit, is repeatable, and does not enable/start without an explicit operator action; provide explicit start/stop/restart/enable/disable, status, journal, logout/linger, upgrade/reinstall instructions. Preserve existing relay configuration, keys, unrelated units and files; refuse conflicting unmanaged units. Uninstallation is repeatable, stops/disables/removes only the managed relay service and reloads the user manager; never deletes the installed CLI, configuration, credentials, state, audit/output, or interrupts independent jobs/Workflows. Document that the script installs/manages the relay only, preserves configured listener address/port and does not install or control any AI harness or remote infrastructure; the optional Codex Remote service is handled independently in RELAY-09.
- Test CLI/path validation, rendering and systemd escaping (including spaces), setup-script help/no arguments, invalid/conflicting options, read-only status before/after installation and service lifecycle, repeat install/uninstall, explicit activation, ownership conflicts, missing manager, failure cleanup and no unrelated modification. Implement `scripts/qualify-relay-systemd.sh` as independent host VERIFY with actual non-root systemd user manager, installed candidate, disposable unit/config/evidence and unrelated sentinel; install twice, start with a disposable explicitly configured listener address/port and observe authenticated readiness and logs, verify the listener settings survive restart/reinstall, stop/restart and uninstall twice while an owned long-lived job and an independent process keep running, verify preserved state/config and foreground operation. Fail when manager prerequisites or ownership evidence are missing. Clean only owned test resources; never modify the operator's live service or automatically enable linger.

### Allowed Paths
- examples/codegrinder-relay.service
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
- bash -n scripts/sysd-codegrinder-setup.sh
- bash -n scripts/qualify-relay-systemd.sh
- host-only: bash scripts/qualify-relay-systemd.sh
- git diff --check

## RELAY-08: Qualify installed relay and document local MCP operation

### Status
pending

### Goal
Qualify the integrated installed CLI, configurable MCP listener and Linux daemon/job lifecycle locally, and deliver the client-neutral relay operator guide (R-01–R-13, R-15–R-17). Use real installed grind and relay processes, an independent standards-compatible MCP client, disposable Workflow inputs and deterministic agent/provider substitutes for the automated gate. No AI harness, ChatGPT plugin, vendor-specific remote integration, external account or mobile-client qualification is in scope for this PR; RELAY-09 is independent.

### Dependencies
- RELAY-07

### Acceptance
- Provide a current operator guide with foreground `grind relay` launch, the shipped systemd user service configuration and install/uninstall script running the same foreground command, user-manager/lifecycle prerequisites, private config, multiple Workflows, independently configurable bind address/port (defaults `127.0.0.1:8765`), credential provisioning/rotation/revocation, TLS requirements for non-loopback, host command risks, operation handling, evidence and safe recovery. Provide a generic local MCP connection example and troubleshooting for bind conflicts, authentication and discovery. Note that an operator-managed local AI harness or infrastructure such as Codex Remote can consume the standard MCP API; do not provide vendor-specific installation in this PR (see RELAY-09), remote pairing automation or account setup. Keep `grind.toml` default roadmap and workflow adapter config unchanged.
- Automated CI continues existing quality gates and qualifies packaged relay CLI entry point for both isolated wheel and sdist installs. Add real local `scripts/qualify-relay-e2e.sh` as independent host VERIFY: install exact candidate in private environment, run `grind relay` in foreground under controlled harness, exercise the actual authenticated MCP server on the default and independently overridden bind/port settings using an independent client in an isolated test context (never stop an existing listener or commandeer its port), observe two disposable Workflows including already-running standalone grind, inspect a controlled stopped attempt, issue a harmless real host diagnostic/authorized fixture-free repair and correction, resume through the actual independently supervised Python worker calling the shared application API and verify a new Step Attempt; compare equivalent ordinary CLI results on disposable inputs. Verify that typed MCP actions do not depend on parsing terminal output or spawning the human-facing grind CLI. Use an offline deterministic harness and disposable Git/evidence; do not claim live Codex/Pi/GitHub qualification from substitutions.
- The real host gate proves disconnect/reconnect, independent daemon shutdown/restart while owned background Workflow/job runs, and completion while the relay is offline; recover original operation ID and exact unit/invocation identity with durable exit evidence even after unit collection, detect ambiguous/missing evidence without replay, and exercise denial of conflicting manual/relay start in the same checkout even with separate roadmaps/config/state roots, independent checkout concurrency, stale/replayed recovery, correct operation/exit evidence and cleanup/retention. Prove a manually launched Workflow remains observable without adoption or relay-owned interruption; no disruption to unrelated/external runner or host resources. Verify host boot-identity change does not resume an old operation automatically; use deterministic evidence rather than rebooting a live host. Execute existing process and systemd installation/removal qualifications again, require all prescribed evidence, fail for missing host user manager/unsupported runtime. Never perform actions against production repositories or real account credentials. Require local installed-host and systemd evidence plus all repository CI gates before declaring relay delivery; no vendor account, plugin, tunnel or remote-client acceptance gate.

### Allowed Paths
- src/codegrinder/relay/**
- tests/**
- scripts/qualify-relay-e2e.sh
- scripts/qualify-relay-processes.sh
- scripts/qualify-relay-systemd.sh
- .github/workflows/python-tests.yml
- README.md
- docs/RELAY.md
- docs/GETTING_STARTED.md
- docs/INSTALLATION.md
- docs/TROUBLESHOOTING.md
- docs/SECURITY_AND_SBOM.md
- examples/relay.toml
- examples/codegrinder-relay.service

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- uv run --no-sync grind relay --help
- host-only: bash scripts/qualify-relay-processes.sh
- host-only: bash scripts/qualify-relay-systemd.sh
- host-only: bash scripts/qualify-relay-e2e.sh
- git diff --check
