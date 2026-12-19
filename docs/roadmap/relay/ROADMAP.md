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
External operator acceptance (private OpenAI tunnel and actual ChatGPT
conversation, including independent foreground relay and worker lifetimes)
is specified in REQUIREMENTS.md. It is distinct from hosted CI and must be
completed before declaring remote product delivery. It is not proof supplied
by a fake client or a coding agent, and requires no real account credentials
in CI. Check intended account eligibility with a harmless proof early.
-->

## RELAY-01: Establish registry and read-only Workflow inspection

### Status
pending

### Goal
Implement validated operator-owned relay configuration, canonical registered Workflow identity, and structured offline status/recovery snapshots (requirements R-01, R-07, R-11; architecture section 2). Reuse the existing configuration, diagnostic snapshot, state directory and recovery guidance. Keep this PR internal: no MCP listener, command execution, daemon lifecycle or Workflow mutations.

### Dependencies
- none

### Acceptance
- Strict relay configuration defines a separate default XDG config/state location, stable registered Workflow IDs, explicit absolute resolved repository/CWD/configuration/roadmap and invocation options; invalid or aliased identities, missing inputs, ambiguous selection and path errors are refused with actionable sanitized diagnostics. Existing grind.toml validation/identity and CLI behavior are preserved.
- Structured, timestamped inspection identifies the correct registered Workflow, current/last saved PR, stage, Step Attempt, historical adapter and known CI/review disposition. It distinguishes absent/corrupt/unsupported state, observed active, stopped, completed and unknown worker situations; offline data cannot claim fresh external observations. No state writes, provider invocation, network calls or runner-lock acquisition during inspection.
- Reuse RecoveryHint as bounded advisory structured guidance; test two distinct repositories and two roadmaps in one repository, configuration changes, held/stopped/active/missing/invalid cases, and concurrent independent runner inspection without ownership or mutation. Evidence must distinguish observed process ownership from a stale recorded PID. Public explain output and existing recovery tests remain compatible.

### Allowed Paths
- src/codegrinder/relay/**
- src/codegrinder/cli.py
- src/codegrinder/diagnostics.py
- src/codegrinder/diagnostic_state.py
- src/codegrinder/recovery_guidance.py
- tests/**
- docs/RELAY.md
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
Provide transport-independent operation admission, durable job identity, bounded lifecycle records and private audit/output retention contracts (R-06, R-08, R-10; architecture section 4). This is the persistence and concurrency boundary; defer actual process launch and MCP transport to later PRs.

### Dependencies
- RELAY-02

### Acceptance
- Validate typed operation requests, grants, configured execution limits and normalized input identity before durable admission; atomically assign unique operation IDs, and bind request IDs to the authorized normalized request. An identical retry returns the same ID; reuse with different inputs or authority is refused, including concurrent attempts.
- Persist acceptance, start/terminal observations, exit or uncertain status, and audit evidence independently of Workflow state; maintain private permissions, sensitive-field handling and explicit retention/expiry/gap semantics. Reopening the store preserves operation identity and never converts acceptance into success or reruns an uncertain operation.
- Deterministic fault-injection tests cover concurrent duplicate admission, malformed requests/store, denied authority, storage exhaustion, interrupted/partial durable updates, restart, and expiration/retention. Reject invalid transitions; enforce operation ownership and distinguish operation state from Workflow stage. Do not launch real processes in this PR.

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
Implement the Linux job execution and reconciliation backend using independently supervised systemd user units for relay-owned commands (R-03, R-06, R-08, R-10; architecture sections 3–4). Provide reusable operation dispatch, bounded output and interruption to later Workflow control and MCP. No relay server listener or agent-model execution.

### Dependencies
- RELAY-03

### Acceptance
- Under explicit host-maintenance authority, execute ordinary argv commands or explicitly requested shell form with resolved CWD and selected non-root user environment, bounded timeout/resource/output settings, captured stdout/stderr and actual exit/signal/duration. No implicit privilege elevation; ordinary commands cannot be treated as inherently read-only. Return operation ID promptly for background or longer commands and support bounded incremental output.
- Independently supervised units bind durable operation IDs to actual ownership and output/exit evidence. A relay/client process exit or restart cannot terminate an admitted job or create a second execution. Handle pre-spawn failure, uncertain launch, process crash, worker disappearance and terminal evidence failure without blind retry or false success. Interrupt exact owned job and its descendants via the supported supervisor, with observed completion; refuse external/reused process identity. No automatic restart of Workflow or arbitrary command.
- Deterministic unit/fake-supervisor tests exercise admission, concurrency, timeout, interrupted commands, launch windows, retention and denial. Implement `scripts/qualify-relay-processes.sh` and execute it only through independent host VERIFY: real non-root Linux systemd user manager, private temporary test context, short successful/failing commands and a long controlled job surviving caller exit/reconnect, duplicate request, service-side interruption/descendant cleanup, unrelated process survival, and missing-manager/error behavior. Verify exact observed output, process/unit identity and exit state; cleanup only owned resources. Missing prerequisites or ambiguous exit evidence fail the gate.

### Allowed Paths
- src/codegrinder/relay/**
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

## RELAY-05: Integrate typed Workflow control and recovery admission

### Status
pending

### Goal
Implement typed start/resume and owned Workflow interruption using the existing installed grind CLI and normal admission controls, including exact checkpoint validation (R-05, R-07, R-11, R-12; architecture section 5). Add only the minimal shared CLI/admission seam needed to eliminate stale-checkpoint races. No separate workflow engine, new adapter, or root or forced execution path.

### Dependencies
- RELAY-04

### Acceptance
- Typed requests resolve the exact registered repository/CWD/configuration/roadmap and installed grind identity; require Workflow-control grant, operation request ID, observed checkpoint token, and correct existing recovery options. Use normal run, planning correction, CI and base-reconciliation modes where eligible; pass bounded immutable correction text by private prompt file and retain digest, not shell-interpolated arguments. Invalid, stale, incompatible or held requests produce a structured refusal.
- Final checkpoint compare and admission use the authoritative single_runner lock with existing state/provenance and recovery checks, including races with independently started grind. Never modify state to clear a blocker, bypass budgets or checks, change adapter identity, or claim resume success before observed worker/admission/attempt evidence. Monitor independently started workers without assuming ownership; cancel only the relay-owned Workflow job, preserving existing interruption semantics.
- Tests exercise valid recovery modes and exact invocation options, ordinary manual CLI and adapter regression, same-Workflow concurrent admission, distinct Workflows, stale state/configuration, concurrent external runner, denied control/grant, lost reply retries, interruption and credible status/attempt reporting. Exercise real CLI admission against disposable saved states where feasible; prove the stale check cannot race a competing admission. No live provider credentials or network calls in unit/CI tests.

### Allowed Paths
- src/codegrinder/relay/**
- src/codegrinder/cli.py
- src/codegrinder/engine.py
- src/codegrinder/interfaces.py
- src/codegrinder/recovery_guidance.py
- src/codegrinder/diagnostic_state.py
- src/codegrinder/diagnostics.py
- src/codegrinder/runner_lock.py
- tests/**
- docs/RELAY.md
- docs/CONFIGURATION.md
- docs/DIAGNOSTICS.md
- docs/TROUBLESHOOTING.md

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- git diff --check

## RELAY-06: Deliver the foreground relay daemon and private MCP interface

### Status
pending

### Goal
Expose the implemented relay capabilities through the foreground `grind relay` daemon itself, using an authenticated loopback MCP endpoint with Streamable HTTP over TLS (R-06, R-09, R-10; architecture sections 1, 3, 6). Implement the CLI/service startup and shutdown, local trust and tool schemas, without introducing public hosting, a second model, bespoke tunnel infrastructure or a local chat UI.

### Dependencies
- RELAY-05

### Acceptance
- `grind relay` starts the long-lived daemon in the foreground with separate relay configuration, optional explicit `--conf`, actionable help/readiness/error output and one-instance ownership; it neither starts a Workflow nor daemonizes itself. Graceful Ctrl-C/shutdown stops accepting work, flushes relay state and leaves owned jobs/independent grind processes unaffected. Restart reconnects to existing operation records. Unit tests exercise default/explicit config, bad endpoint, duplicate daemon and shutdown behavior.
- Bind only loopback HTTPS, verify a dedicated mutual TLS trust root and authorized client identity, map it to explicit local grant policy and fail closed for missing/untrusted/revoked identities. No credentials in tool results, logs, examples or Git; state/output quotas and policy checks are enforced by the service. Validate dependency compatibility with Python 3.14, lockfile, packaged installation, security/SBOM and documented OpenAI tunnel client HTTP/mTLS integration before selecting the MCP implementation.
- Real local MCP client tests exercise discovery and tool invocation with typed schemas, read-only annotations only on true reads, malformed/oversized requests, policy denials and revoked credentials, bounded concurrent calls, output cursors, disconnect/reconnect, durable operation ID and no accidental cancellation on request timeout. Direct loopback protocol tests use ephemeral local credentials and real TLS; deterministic CI uses disposable data and no external account. Reject non-loopback/anonymous listeners and keep transport details outside workflow engine. Service has no authority to bypass existing runner/recovery guards.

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
- Ship a `codegrinder-relay.service` user-unit template, sample relay configuration and at least one shell script (proposed `scripts/relay-systemd.sh install|uninstall`) with help and actionable errors. Assets are obtainable for the exact installed Codegrinder candidate; docs describe supported installation from source or distribution. Unit invokes the same foreground `grind relay` entry point, with an absolute selected executable path and optional absolute config path, non-root identity, journal logging, bounded daemon failure restart and graceful stop. No shell activation, secrets in unit files, implicit root installation, automatic linger or remote access.
- Installation validates prerequisites and paths, installs/reloads only its managed user unit, is repeatable, and does not enable/start without an explicit operator action; provide explicit start/stop/restart/enable/disable, status, journal, logout/linger, upgrade/reinstall instructions. Preserve existing relay configuration, keys, unrelated units and files; refuse conflicting unmanaged units. Uninstallation is repeatable, stops/disables/removes only the managed relay service and reloads the user manager; never deletes the installed CLI, configuration, credentials, state, audit/output, or interrupts independent jobs/Workflows. Document that the separately configured tunnel is not installed or controlled by this script.
- Test CLI/path validation, rendering and systemd escaping (including spaces), script help, repeat install/uninstall, explicit activation, ownership conflicts, missing manager, failure cleanup and no unrelated modification. Implement `scripts/qualify-relay-systemd.sh` as independent host VERIFY with actual non-root systemd user manager, installed candidate, disposable unit/config/evidence and unrelated sentinel; install twice, start and observe authenticated readiness and logs, stop/restart and uninstall twice while an owned long-lived job and an independent process keep running, verify preserved state/config and foreground operation. Fail when manager prerequisites or ownership evidence are missing. Clean only owned test resources; never modify the operator's live service or automatically enable linger.

### Allowed Paths
- examples/codegrinder-relay.service
- examples/relay.toml
- scripts/relay-systemd.sh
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
- bash -n scripts/relay-systemd.sh scripts/qualify-relay-systemd.sh
- host-only: bash scripts/qualify-relay-systemd.sh
- git diff --check

## RELAY-08: Qualify installed relay and document private ChatGPT operation

### Status
pending

### Goal
Qualify the integrated installed CLI and Linux daemon/job lifecycle locally, and deliver operator setup and recovery instructions for Secure MCP Tunnel and ChatGPT (R-01–R-13). Use real installed grind and relay processes, actual MCP/TLS protocol, disposable Workflow inputs and deterministic agent/provider substitutes for the automated gate. Keep the separate real account-dependent ChatGPT acceptance gate explicit. No claim of a successful remote user interaction before that operator-owned demonstration.

### Dependencies
- RELAY-07

### Acceptance
- Provide a current operator guide with foreground `grind relay` launch, the shipped systemd user service configuration and install/uninstall script running the same foreground command, user-manager/lifecycle prerequisites, private config, multiple Workflows, grant/trust model, TLS/tunnel setup/revocation, host command risks, operation handling, evidence and safe recovery. Explain optional phone compatibility check and what to do when account permissions/tunnel support are unavailable. Keep `grind.toml` default roadmap and workflow adapter config unchanged. Document separate operator-owned external acceptance steps and how to record actual pass/fail/unavailable without credentials or unverified success claims.
- Automated CI continues existing quality gates and qualifies packaged relay CLI entry point for both isolated wheel and sdist installs. Add real local `scripts/qualify-relay-e2e.sh` as independent host VERIFY: install exact candidate in private environment, run `grind relay` in foreground under controlled harness, use real authenticated MCP client, observe two disposable Workflows including already-running standalone grind, inspect a controlled stopped attempt, issue a harmless real host diagnostic/authorized fixture-free repair and correction, resume with actual CLI and verify new Step Attempt. Use an offline deterministic harness and disposable Git/evidence; do not claim live Codex/Pi/GitHub qualification from substitutions.
- The real host gate proves disconnect/reconnect, independent daemon shutdown/restart while owned background Workflow/job runs, denial of conflicting start and stale/replayed recovery, correct operation/exit evidence and cleanup/retention, no disruption to unrelated/external runner or host resources. Execute existing process and systemd installation/removal qualifications again, require all prescribed evidence, fail for missing host user manager/unsupported runtime. Never perform actions against production repositories or real account credentials. Explicitly distinguish code/CI/local-host qualification from the actual ChatGPT-to-tunnel-to-daemon acceptance; deliver release readiness only after operator acceptance of the latter.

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
