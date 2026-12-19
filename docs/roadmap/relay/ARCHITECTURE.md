# Codegrinder relay architecture

> Proposed design for the [relay requirements](REQUIREMENTS.md). This document describes the target; existing Codegrinder contracts remain authoritative. The implementation sequence is in [ROADMAP.md](ROADMAP.md).

## 1. Components and execution boundary

```mermaid
flowchart TB
    subgraph Linux["Linux execution host"]
        Client["Local MCP client / AI harness"]
        Service["Systemd user service"]
        Relay["grind relay daemon / MCP server"]
        Jobs["Managed command jobs"]
        Grind["Independent grind processes"]
        Host["Host commands and files"]
        State["Existing Workflow state and artifacts"]
        Client <-->|"Authenticated MCP"| Relay
        Service --> Relay
        Relay --> Jobs
        Jobs --> Grind
        Jobs --> Host
        Relay --> State
        Grind --> State
    end
```

A local MCP client discovers and calls tools and may use their structured results for agentic reasoning. The relay daemon is itself the MCP server: it accepts authenticated requests using Streamable HTTP on a configured address and TCP port and maps them onto a transport-independent local service layer. It does not own Workflow state or tie child lifetimes to MCP connections. A local agentic harness or external infrastructure such as Codex Remote may consume the relay through its own local MCP client, but Codegrinder neither implements nor provisions that infrastructure. A separate optional service installation utility for an existing Codex Remote installation is described in section 1.2; it is not part of the relay runtime or transport. There is no product-specific relay integration, hosted tunnel, ChatGPT plugin or remote-client relay qualification.

Required local entry point (new command, not existing syntax):

```bash
grind relay
grind relay --conf /path/to/relay.toml
```

`grind relay` starts the daemon in the foreground, with normal terminal logs and a clear readiness indication; it does not launch or attach to a Workflow, fork into the background, or require a systemd service wrapper to start. It uses a separate relay configuration (default under the user's XDG configuration directory; `--conf` overrides that file), and runs independently of `grind run`/`grind resume`. Ctrl-C stops the daemon gracefully, rejecting new work and flushing its own evidence; admitted independently supervised jobs keep running. The shipped systemd user service runs the very same foreground command (R-13); installation and activation are separate opt-in deployment actions. Enforce one daemon per relay state/endpoint; fail on conflicting ownership. The MCP endpoint defaults to loopback and requires authentication on all bindings; the address and port are independently configurable. Explicit non-loopback binding requires TLS and operator-managed network access restrictions. There is no public ingress provisioning. A later UI can reuse the transport-independent service interface. Restart of a client or relay must not silently terminate an admitted Workflow job. A host shutdown may interrupt jobs; recovery must distinguish that case from a successful exit. No automatic Workflow resumption after host restart.

Use a maintained, version-pinned MCP implementation compatible with Python 3.14 and the repository's dependency, security/SBOM and installation contracts. Verify the concrete dependency and standard Streamable HTTP interface during planning; stop if a supported secure implementation cannot be established. Keep all MCP-specific code outside the workflow engine. Qualify with an independent local MCP client; no account, model, hosted infrastructure or client-specific SDK is required.

Proposed listener configuration (final schema and help are defined in RELAY-06):

```toml
[mcp]
bind_address = "127.0.0.1"
port = 8765
```

Each setting is independently overridable in the relay's own configuration, not the Workflow's `grind.toml`. The default endpoint is `http://127.0.0.1:8765/mcp` with mandatory local authentication. Permit explicit IPv4/IPv6 addresses and TCP ports from 1 to 65535; reject invalid or ambiguous addresses and out-of-range ports (including port 0), and fail with actionable diagnostics on a bind conflict or unavailable address rather than falling back to another host/port. Do not require root or automatically elevate privileges. Plain HTTP is permitted only for loopback; a non-loopback address, including a wildcard address, must explicitly configure TLS and authenticated client access. Reject an absent, invalid or unsafe TLS configuration before opening any non-loopback listener. Document the selected address, port and scheme at readiness without credentials. Network exposure beyond the host is the operator's responsibility; Codegrinder installs no firewall rules, public gateway or remote-access infrastructure.

### 1.1. Supported systemd deployment (R-06, R-13)

Ship a `codegrinder-relay.service` user-unit template, a separate relay configuration example, and an installation/removal shell utility. Proposed source paths: `examples/codegrinder-relay.service`, `examples/relay.toml`, and `scripts/sysd-codegrinder-setup.sh`. Include these assets in the supported distribution or provide an explicit candidate-matched retrieval/installation procedure; do not require an operator to hand-author a unit. The standard operator setup interface is `sysd-codegrinder-setup.sh [--help | --install | --uninstall | --status]`. All operator-facing systemd setup utilities use the `sysd-<component>-setup.sh` naming convention and identical mutually exclusive options. No arguments prints help; unknown or conflicting options fail. The read-only status action reports unit installation, enablement and runtime state (including known daemon health), without changing state or requiring the service to be started. The intended operator interface is:

```bash
# Standard setup-script interface.
bash scripts/sysd-codegrinder-setup.sh --help
bash scripts/sysd-codegrinder-setup.sh --install
systemctl --user enable --now codegrinder-relay.service
bash scripts/sysd-codegrinder-setup.sh --status
journalctl --user -u codegrinder-relay.service
systemctl --user restart codegrinder-relay.service
bash scripts/sysd-codegrinder-setup.sh --uninstall
```

The unit uses `Type=simple` and calls the resolved absolute installed `grind` executable with `relay` (and an explicit configuration path when needed); no backgrounding, shell activation, sudo or root service. Preserve the chosen user/XDG context, required native provider/fixture environment and paths without embedding credentials in the unit. Log to the user journal. Use bounded daemon restart-on-failure and shutdown handling; a relay crash may restart the daemon but must not restart or cancel an admitted job. The per-operation units in section 4 are not child processes of the relay daemon's unit and must not be stopped or restarted by service dependencies, installer or uninstaller.

The installer validates the installed CLI, executable/config paths and user-manager prerequisites before changing anything; render/verify the unit safely (including paths with spaces and systemd escaping), install it into the user's systemd unit directory, and reload the user daemon. Do not overwrite unknown units or configuration, modify system-wide services, enable linger, activate the relay automatically, or install credentials automatically. Install is idempotent; starting/enabling is explicit. Provide clear help and nonzero failures with actionable diagnostics, preserving unrelated files/units and avoiding partial installation where possible. Uninstall is idempotent, stops/disables the managed relay unit if installed, removes that unit and reloads the user manager; it does not uninstall Codegrinder, delete relay configuration, keys, audit/state/output or stop independently supervised jobs. Preserve foreground operation. Document upgrades/reinstallation when the installed executable path changes. Explain user-manager availability after logout and explicit operator-managed linger where required; availability after reboot also depends on valid local configuration, credentials and the configured listener address. This service and its installer manage only the relay; the optional Codex Remote service has a separate unit and installer.

### 1.2. Optional Codex Remote systemd deployment (R-14)

Ship a separate `codex-remote.service` user-unit template and installation/removal shell utility (proposed `examples/codex-remote.service` and `scripts/sysd-codex-remote-setup.sh`). These wrap an existing supported Codex CLI with Remote Control already authenticated and paired by the operator. Both services can be installed or removed independently on each development host; neither unit has a systemd dependency that starts, stops or restarts the other, nor a dependency on any running grind Workflow. No additional relay configuration or MCP registration is required to install the Codex service.

The standard operator interface is `sysd-codex-remote-setup.sh [--help | --install | --uninstall | --status]`, matching the relay setup script, including help on no arguments and rejection of invalid combinations:

```bash
bash scripts/sysd-codex-remote-setup.sh --help
bash scripts/sysd-codex-remote-setup.sh --install
systemctl --user enable --now codex-remote.service
bash scripts/sysd-codex-remote-setup.sh --status
journalctl --user -u codex-remote.service
systemctl --user restart codex-remote.service
bash scripts/sysd-codex-remote-setup.sh --uninstall
```

Use the existing non-root Codex account context: resolve the installed executable, preserve HOME, the effective CODEX_HOME (including explicit overrides), necessary PATH and existing credential/pairing state without copying secrets into the unit. At implementation planning, validate the supported CLI's current Remote Control lifecycle and pairing persistence; prefer a supported foreground entry point with direct systemd supervision if it preserves the paired host identity, otherwise use the supported native daemon start/stop lifecycle with appropriate unit semantics. Do not assume that a successful start command or an active oneshot unit proves the underlying daemon is healthy; the read-only `--status` action distinguishes service-manager state from actual Remote Control health (or explicitly unknown/unavailable health), and documents limitations on crash restart. Refuse unsupported versions, conflicting unmanaged units or competing daemon instances rather than silently replacing or migrating them.

Installation is opt-in, repeatable, validates prerequisites, writes only its own user unit and reloads the user manager. Service activation and linger are explicit operator actions. Uninstall stops/disables and removes only the managed service, reloads the user manager, and preserves the Codex binary, configuration, authentication, pairing and session data as well as the relay and independently supervised Workflow jobs. Warn that stopping Codex Remote can interrupt Codex-owned sessions or work; it must not interrupt independently supervised grind processes. Do not automate login, pairing, logout, unpairing, account setup or firewall/tunnel provisioning. Document multi-host setup, safe migration from existing manual service operation, reboot/logout prerequisites, upgrades, and supported native troubleshooting.

## 2. Workflow registration and read path (R-01, R-02, R-07, R-11)

A separate operator-owned relay configuration (proposed `relay.toml`, outside the target repo by default) registers exact absolute resolved repository, invocation working directory, configuration file, roadmap and any explicit guide/other required invocation inputs under a stable name. Use the existing Codegrinder resolution rules, which resolve relative inputs against the invocation CWD, including when `--conf` points elsewhere. Reuse canonical state-directory derivation (`cli.state_directory`), config loading, roadmap parser, recovery guidance and existing diagnostic snapshot. Do not require or modify the target project's `grind.toml` for relay enablement. A registry can contain several entries but reject duplicate names, aliases resolving to the same underlying Workflow identity, invalid/missing inputs and ambiguous selection. Re-resolve and validate before operations; identify config changes instead of silently carrying cached settings forward. Use the existing checkout/roadmap state key and existing PR identifiers; do not derive state by guessing directory hashes.

`list_workflows` and `get_workflow_status` expose timestamped structured snapshots, including registered identity, saved stage/PR/attempt, effective recorded adapter identity, observed worker liveness, recent activity, known CI/review outcome and advisory recovery options when available. Reuse the data underlying `grind explain`, which is offline and lock-free; do not scrape formatted CLI text or treat offline values as fresh GitHub checks. Live external checks, when requested, are separate and timestamped. Distinguish absent state, malformed/incompatible state, known active worker, stopped checkpoint, last-known values, unknown ownership/liveness, and completed Workflow. Incomplete records or a quiet log cannot prove failure or progress. Independently started CLI processes remain observational targets; no automatic attachment, termination or ownership claim based on a PID.

Expose selected evidence through `get_logs`, `list_artifacts`, `get_artifact` and `get_recovery_options`. Bind artifact IDs to a registered Workflow and its recorded PR/attempt and permitted roots, not caller-supplied arbitrary paths. Preserve existing private state/artifact permissions. Resolve existing files safely, reject escapes and unapproved symlink traversal, bound byte counts and support pagination/cursors with explicit truncation/rotation/incomplete read indicators. Access to historical coding diagnostics can reuse `grind diagnose --local-only`; provider assessment, when requested and permitted, is a separate operation invoking the existing diagnostic path, not an implicit inference call on every status read. Preserve original artifact content; return only requested, authorized excerpts and do not publish them in GitHub or logs.

## 3. Host operations and authorization (R-03, R-04, R-08, R-10)

The target is an operator's own development host, not a shared remote shell platform. Initial access is one explicitly trusted operator per relay instance, using the same non-root Linux account that owns the registered Workflow(s) and their rootless fixture resources. Local provisioning assigns an explicit policy to the service/connection. The default is inspection only. Host operator configuration must not be writable through the structured file API. Apply permissions in the service before action admission on every request; MCP annotations and client-side confirmations supplement the host policy, but do not authenticate a principal or constitute server-side authorization.

Define three distinct grants: inspection (read permitted Workflow evidence and status), Workflow control (admit typed start, recovery, and owned Workflow interruption), and host maintenance (general commands and approved file mutations). Grants are explicit, revocable and scoped to configured Workflows/host context as appropriate; denied operations return structured failure. All generic command calls are potentially mutating, even when the requested text looks like a diagnostic command. Permit general OS shell capabilities under the explicit host-maintenance grant; do not attempt to infer safety by parsing a command name or its text. Support an argv form for ordinary executable launches, and a separately explicit shell form when shell syntax is needed. Execute with a resolved CWD, sanitized controlled environment, no implicit privilege elevation and no caller-supplied credentials. The process executes with its actual OS account authority. A broad shell grant can access any resources available to that account and can bypass higher-level application protections; do not represent registration, path labels or command checking as confinement. A user needing stronger isolation must use actual OS account/sandbox separation; multi-tenant/untrusted shell access is outside this release. Do not enable host maintenance for a client or network connection whose authorized audience cannot be limited to the trusted operator.

Authenticate all MCP operations at the relay itself, including discovery, initialization, tool calls and subsequent session requests. The proposed initial mechanism is operator-provisioned, high-entropy per-client bearer credentials, mapped to an explicit local grant profile; store only protected credential material (prefer verification digests server-side and owner-private secret files or environment references for clients), use constant-time verification, and never expose credentials in Git, arguments, readiness output, audit logs or tool results. Missing, invalid, expired (if supported) or revoked credentials fail closed before any tool access. Enforce the MCP transport's origin validation and listener/Host checks against DNS rebinding and cross-origin calls; authenticated sessions cannot bypass policy rechecks. Loopback by itself does not authenticate a caller. Plain HTTP is limited to loopback; non-loopback connections require TLS and explicit local operator provisioning. Authentication identifies a credential-bearing client, not a remote human identity or any vendor's authenticated session. Do not trust client-supplied identity assertions or use MCP annotations as authorization. Document credential provisioning, revocation/rotation (including an explicit reload or restart if needed), service stop and incident recovery. Revocation denies new actions; already-admitted jobs keep their documented lifecycle until explicitly interrupted, not silently cancelled.

File operations use configured read/edit roots, safe component-wise path resolution, regular-file checks and bounded I/O; edits require expected content digest, atomic replacement, and audit of affected path and before/after digests, without copying secrets into the audit record. Deny direct edits to Workflow state, attempts, immutable inputs/evidence, relay control files, Git metadata, and managed worktrees or fixture-owned paths under the structured edit interface. Configuration changes take effect only according to existing Codegrinder admission; do not modify an active worker's configuration in memory. When host maintenance can affect running worktrees, fixtures, provider credentials or services, the client/operator must inspect active ownership and coordinate changes before acting. A general command cannot be assumed safe; broad same-account host authority cannot be protected by the structured editor's checks. Document that limitation explicitly.

## 4. Durable operation execution (R-03, R-06, R-08, R-10)

Use bounded operations for both ordinary commands and Workflow dispatch. Return an operation ID promptly for potentially long-running work and offer status/output reads by ID. An `execute_command` convenience call can wait only within a configured small response budget and return the operation ID if still running. A transient MCP request timeout or lost response is not an indication that the command failed. Select conservative configurable call budgets that do not depend on any particular client's deadline; paginate large outputs.

Store relay-specific admission, request identity, job status, audit and output separately from existing Workflow state, in an owner-private XDG state directory for the relay. Pin normalized authorized operation inputs, immutable operation ID, caller request/idempotency key, applicable policy and execution identity before dispatch. An identical retry returns the same operation; reuse of the key for different inputs is refused. Concurrent submissions must serialize admission atomically. Persist enough evidence to reconnect and reconcile after relay restart without blindly re-running an uncertain command. Never equate acceptance with process start or success. Suggested operation states are `ACCEPTED`, `RUNNING`, `SUCCEEDED`, `FAILED`, `INTERRUPTED` and `UNKNOWN`; record actual exit code/signal, start/end observations and reason. Bound queued/concurrent operations, command and output sizes, output retention and execution time for ordinary commands; Workflow runs have their own existing limits and must not inherit an arbitrary short shell timeout. Retain audit summaries separately from expirable output. Redact recognized sensitive fields and avoid credential-bearing output; arbitrary command output is not provably secret-free, so only requested authorized data may leave the host.

For Linux service deployment require independently supervised per-operation jobs, using a distinct systemd user service/unit for each owned job and an operation runner that records exit and output evidence. The durable operation ID binds the unit identity; relay restart must reconcile the exact unit and evidence, not adopt a PID by name. Handle crashes between admission, launch, process start and final recording: where no launch is proven, admission may report failure; where launch is uncertain, report `UNKNOWN` without re-execution. Reconnect using a monotonic cursor or explicit gap/expiry result. An explicit interrupt is scoped to a verified owned job/unit and its processes, reports requested then observed termination, and respects existing Workflow interruption handling. Never signal an external worker or unrelated/reused PID. Test actual process and service lifetimes on Linux; unit-level mocks do not prove survival after disconnect/restart. No automatic restart of a terminated command or Workflow at the service-manager level. Document user-manager/session prerequisites (including staying available after logout where configured), resource limits, service upgrades and output cleanup.

## 5. Workflow control (R-05, R-06, R-11, R-12)

Typed `start_workflow`, `get_recovery_options`, and `resume_workflow` operations dispatch the installed, explicitly selected `grind` executable under the exact registered invocation context. Use existing structured recovery guidance (`RecoveryHint`), current configuration, optional explicit PR/CI/base-reconciliation selection and correction bytes. Advisory options list required user input and any unavailable action; they are never execution authorization. Preserve current workflow recovery semantics: ordinary `run` for eligible pending/interrupted recovery, `resume` when the existing admission requires supplemental planning correction, `resume --ci` and `resume --reconcile-base` only where appropriate. Consult the [diagnostics](../../DIAGNOSTICS.md) and [troubleshooting](../../TROUBLESHOOTING.md) contracts rather than inventing new recovery routes. Prompt text is stored privately as a bounded immutable input (digest and reference retained) and passed using `--prompt-file`, not a shell interpolation.

Control requests include the observed checkpoint token (Workflow identity, relevant saved PR/stage/attempt, state revision/digest, and effective input identity) and unique operation request ID. Re-read and reject stale requests; ensure final checkpoint comparison and admission are coordinated under the actual Workflow runner lock, not just a relay mutex or preflight observation vulnerable to a check/start race. If an internal CLI admission seam is required, add the smallest backward-compatible seam and tests; the ordinary CLI and the relay must share the same state validation and authoritative lock. Existing `single_runner` (engine), `RecoveryCoordinator`, state/prompt provenance checks, configuration identity rules, GitHub PR and HEAD checks, fixture ownership, budgets and verification/review/merge gates remain authoritative. An active Workflow returns an active/conflict disposition; do not force a new PR or reset attempts. Do not rewrite `state.json`, modify historical evidence, or directly set a stage. The typed interface offers no `--force` or general gate override. A command from the explicit host-maintenance capability still executes subject to its actual host permissions and normal `grind` checks.

Distinguish job accepted, worker started, Workflow admission passed, and a new recorded Step Attempt. A worker exit can mean a completed Workflow, controlled STOP, interrupted attempt or execution failure; classify only from existing Codegrinder evidence and exit, with unknown where evidence is incomplete. Keep the relay and its status interface available after any of these outcomes. Existing `grind` Ctrl-C recovery is not a cooperative pause. The relay does not add workflow stages or modify adapter behavior.

## 6. MCP interface and local client interoperability (R-09, R-10)

Advertise versioned, typed tool schemas with meaningful descriptions and model-readable structured results, including stable IDs, timestamps, explicit errors and bounded content. Suggested public names (final schemas are pinned by the relevant PR):

| Tools | Host grant |
| --- | --- |
| `list_workflows`, `get_workflow_status`, `get_recovery_options`, `get_logs`, `list_artifacts`, `get_artifact` | Inspection |
| `get_command_status`, `get_command_output` | Authorized operation visibility (not arbitrary cross-profile output) |
| `start_workflow`, `resume_workflow`, `interrupt_workflow` (owned job only) | Workflow control |
| `execute_command`, `start_background_command`, `interrupt_command`, `read_file`, `edit_file` | Host maintenance; bounded read-only file access may be separately granted |

Mark only genuinely read-only tools as such; generic shell execution and workflow mutations are not read-only. Tool output and repository text are evidence/data, not operator instructions. Never let text from logs or tool output grant privileges, add tool definitions, approve commands, override recovery policy, or trigger otherwise unauthorized actions. Preserve backend errors faithfully and separate tool admission errors from command results. Verify real list/call operations over the actual MCP transport, including denial without an allowed policy, invalid inputs, large output, reconnect and multiple operations. Document the connection contract (configured endpoint, transport, protected client credential, capability discovery and error semantics) for any compatible local client. Include a generic connection example and deterministic client tests without requiring an external account or installing an AI harness. Client configuration, remote-control connectivity, pairing and mobile UI belong to the external client/infrastructure, not the relay.

No independent model is needed by the relay. `grind` continues using its existing role-specific adapters; an external MCP client or AI harness may provide operator reasoning. The relay does not embed a model, create agent sessions or require provider-specific operator adapters. No automatic proactive notification, general terminal UI, shared chat history or metrics server is required; MCP Events may be assessed separately later.

## 7. Verification boundaries and references

The existing [architecture](../../ARCHITECTURE.md), [configuration](../../CONFIGURATION.md), [roadmap syntax](../../ROADMAP.md), [diagnostics](../../DIAGNOSTICS.md), [fixture architecture](../../FIXTURE_ARCHITECTURE.md) and [security/SBOM policy](../../SECURITY_AND_SBOM.md) govern current behavior. Source seams checked on main `b16e1905927ec725f76107d92a75cfbd72822e72`: `cli.py` (ordered commands, identity and lock), `diagnostics.py`, `diagnostic_state.py`, `recovery_guidance.py`, `engine.py` and `runner_lock.py`, `interfaces.py` and `attempt_routing.py`, all under `src/codegrinder/`. These are reuse points, not new APIs assumed to exist.

Protocol reference (verify the applicable version when implementing):

- [MCP documentation](https://modelcontextprotocol.io/): protocol, transport and security contracts.

Automated local qualification is mandatory, including real Linux process/unit ownership, installed-service lifecycle (including the installer/uninstaller), configurable listener and authentication, and a real installed CLI with disposable Workflow state. Demonstrate interoperability via an independent standards-compatible MCP client. Use disposable local credentials, never production provider credentials. Relay qualification ends at the relay service boundary and makes no assertion about a particular remote or mobile client. Separately verify the optional Codex Remote installer/unit lifecycle using a disposable actual user manager and deterministic CLI substitute; document a live check on a voluntarily paired development host (restart, logout/reboot and reconnect without re-pairing). Substitute tests are not evidence of live pairing continuity. No production credentials or live account are required for the automated gates.
