# Installing Codegrinder from GitHub

Codegrinder is a Python command-line application. Its command is `grind`. For now, we distribute the package **directly from this GitHub repository**, using [uv](https://docs.astral.sh/uv/); no PyPI account, publication, or package registry is involved.

> **Project status:** Codegrinder is an integration pilot. Its real-agent unattended workflows have not been validated for production use.

## Prerequisites

| Requirement | Why it is needed |
| --- | --- |
| [uv](https://docs.astral.sh/uv/getting-started/installation/) | Installs Python and manages Codegrinder in an isolated tool environment |
| Git and access to GitHub | Lets `uv` fetch the package source from this repository; Git is also used by workflows |
| Python 3.14 | Minimum version declared in Codegrinder's package metadata; `uv` can install it |
| GitHub CLI (`gh`) | Required by `grind run` to publish/reconcile PRs and verify merges |
| Codex CLI (`codex`) | Default planner and reviewer |
| Pi CLI (`pi`) | Default coding agent |

For `grind run`, the `gh`, `codex`, and `pi` CLIs must be separately installed, authenticated, and permitted to access the target repository and selected models. Installing the Python package **does not** install these external programs or authenticate them. `grind --help` and `grind explain --help` can be checked without running agents.

The workflow's process-recovery logic is Linux-oriented; do not assume that unattended execution has been validated on Windows or macOS merely because `uv` can install the package there.

## External CLI installation and authentication

Codegrinder's `uv` package install supplies **only** the `grind` command.
The external programs must be installed independently **on the same Linux host
where `grind run` executes**. The following references are maintained by
their respective publishers.

| CLI | Installation / reference | Authentication and verification |
| --- | --- | --- |
| `uv` | [Astral installation](https://docs.astral.sh/uv/getting-started/installation/), [tool usage](https://docs.astral.sh/uv/guides/tools/) | `uv --version`, `uv tool list`, `uv tool dir --bin` |
| `git` | [Installing Git](https://git-scm.com/book/en/v2/Getting-Started-Installing-Git), [Git commands](https://git-scm.com/docs) | `git --version`, `git remote -v` from a clone |
| `gh` | [GitHub CLI manual](https://cli.github.com/manual/), [installation](https://github.com/cli/cli#installation) | `gh auth login`, `gh auth status`; [official auth guide](https://cli.github.com/manual/gh_auth_login) |
| `codex` | [Codex CLI documentation](https://developers.openai.com/codex/cli/), [official CLI repository](https://github.com/openai/codex) | `codex login`, `codex login status`; [authentication guide](https://developers.openai.com/codex/auth/) |
| `pi` | [Pi quickstart](https://docs.pi.dev/latest/quickstart), [CLI reference](https://docs.pi.dev/latest/cli) | Run `pi` then `/login` and `/model`; [providers](https://docs.pi.dev/latest/providers) |

### Install GitHub CLI, Codex CLI, and Pi

Install Git and `gh` using the publisher's instructions for your Linux
distribution. For Codex CLI, an officially supported installation is:

```bash
npm install -g @openai/codex
codex --version
codex login
codex login status
```

You can instead use the standalone installation described by
[OpenAI's Codex CLI repository](https://github.com/openai/codex).

For Pi, the [current official Pi quickstart](https://docs.pi.dev/latest/quickstart)
offers a standalone installer, or an npm installation (which requires a
supported Node.js version):

```bash
npm install -g --ignore-scripts @earendil-works/pi-coding-agent
pi --version
pi
```

Within the interactive `pi` session, run `/login` and follow the
provider's instructions; use `/model` to check which models you can
actually access. For API-key providers such as DeepSeek, consult the
[provider reference](https://docs.pi.dev/latest/providers) and configure
credentials outside version control. The default Codegrinder model/provider
IDs are **configuration examples**, not a guarantee of current model
availability.

**Pi compatibility boundary:** Codegrinder's current adapter invokes
`pi auth check --provider <provider> --model <model> --json` during
preflight. Upstream Pi builds may not expose this exact subcommand.
Check the installed version's help and confirm compatibility *before*
attempting a real roadmap; interactive Pi success alone does not establish
noninteractive Codegrinder compatibility. The adapter deliberately fails
closed rather than bypassing its authentication gate. See
[Troubleshooting](TROUBLESHOOTING.md#pi-cli-compatibility-and-authentication).

### Authenticate GitHub and verify permissions

```bash
gh auth login
gh auth status
```

Within the target repository, run `gh repo view --json nameWithOwner` and
`git remote -v`. Confirm that your account can push branches and open pull
requests to the intended `origin`. Codegrinder cannot publish safely
without those permissions.

Do not store API tokens in `grind.toml`, the roadmap, shell command
history, tracked files, or logs. Follow the upstream credential-store
guidance. Authentication sessions and model IDs for Codex and Pi are
independent from your GitHub CLI session.

For the complete first-run sequence—creating a roadmap, customizing the seeded guide, setting
up models, explaining state, running a PR, and merging manually—read
[Getting started](GETTING_STARTED.md). If any prerequisite fails, use
[Troubleshooting](TROUBLESHOOTING.md).

## Install the CLI

Install Python first:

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

Choose one installation option. `@main` selects the current main-branch revision; a Git tag selects a specific release. Use an existing published tag for reproducible installs (`v0.1.0` is an example). For an exact revision, substitute a full commit SHA after `@`.

Verify the installation:

```bash
grind --help
```

`uv tool install` creates a dedicated environment and places the `grind` executable in its tool-bin directory. You do **not** need to clone Codegrinder into every project where you will run it.

If your shell cannot find `grind` after installation, inspect the directory with `uv tool dir --bin`, then run `uv tool update-shell` and restart your shell or add the reported directory to your `PATH`. On common Linux setups this is `~/.local/bin`.

## First checks in a target repository

Codegrinder operates on **the target project's Git checkout**, not necessarily on the Codegrinder repository itself. From that checkout:

```bash
grind --help
grind init --help
grind init                 # Seed missing config and prompt files; safe to repeat
# Edit grind.toml and create/select the roadmap; customize the guide if needed.
grind explain --help
grind explain
```

To run a workflow you must select a versioned roadmap in `./grind.toml` or with `--roadmap`. Codegrinder automatically discovers the authoring guide; an explicit `--guide` is optional. For example:

```bash
grind run --roadmap docs/ROADMAP.v2.md
```

The file names above are examples: **they must actually exist in the target checkout** and the roadmap must match the [roadmap authoring convention](ROADMAP.md). Execution also requires configured, authenticated Codex, Pi, and `gh`. Start with `grind explain` to inspect the resolved configuration and state path without contacting GitHub or invoking agents. See [Diagnostics](DIAGNOSTICS.md), [Configuration](CONFIGURATION.md) and [Architecture](ARCHITECTURE.md) for details.

## Fixture runtime qualification

The real fixture gate is required for changes to the owned fixture provider and
runs locally and in hosted quality:

```bash
bash scripts/test-fixtures.sh
```

Prerequisites are deliberately narrow and fail closed:

- native Linux, a non-root user and Python 3.14 through the locked `uv`
  environment;
- Podman `4.9.3` (`4.9.3+ds1-1ubuntu0.2` on Ubuntu 24.04) with `crun`,
  `uidmap`, `slirp4netns` and `fuse-overlayfs`;
- subordinate UID/GID mappings for the runner user, a working rootless network
  backend and `podman info` reporting `Host.Security.Rootless = true`;
- the exact local image
  `docker.io/rustfs/rustfs@sha256:69bd3c4d8d79b74723bfd68c9fbd9085155d4d4b44a5a136d87502f3075cc68c`.

Hosted quality uses the Ubuntu 24.04 runner's signed
`/etc/apt/sources.list.d/ubuntu.sources` for both package-index refresh and
installation. Unrelated preconfigured third-party repositories are not
consulted for this step, and the runner's source files are not modified.
A missing Ubuntu source file, failed index refresh, unavailable exact
Podman package, or runtime version mismatch fails the job; retries are
bounded and signature validation remains enabled.

The owned provider is intentionally limited to the reviewed restricted Compose
subset and the digest-pinned RustFS input above; arbitrary Compose files or
mutable image tags are not admitted. Borrowed `external` definitions accept
only strict `s3-bucket` or read-only `probe-only` isolation: `s3-bucket`
requires a dedicated disposable endpoint/account, matching credentials and
fresh namespace, while `probe-only` has no workload exports and is never
admitted to workflow execution. Native coding and VERIFY workloads also require
operator-approved network connectivity from the local agent/check process to
the loopback or borrowed service endpoint; this is a workload connectivity
requirement, not a general security sandbox, and it does not imply arbitrary
network or tenant isolation. Every fixture-requiring Step Attempt prepares its
own fresh operation/instances (or isolated borrowed namespace); VERIFY never
implicitly reuses a coding or standalone fixture, and standalone operator
records are separate. The external Quervant pilot has not been performed.

The script never pulls a mutable tag, never runs privileged containers and
never uses a remote Podman socket. If the pinned image is absent, acquire only
that digest:

```bash
podman pull docker.io/rustfs/rustfs@sha256:69bd3c4d8d79b74723bfd68c9fbd9085155d4d4b44a5a136d87502f3075cc68c
```

Real tests create disposable `cg-<instance>` containers, bridge networks,
volumes and bucket namespaces. They use only loopback endpoints and generated
test credentials; no production endpoint, real model credential or shared
service is involved. A failed safety case retains its exact owned resources for
inspection rather than running a broad cleanup. The gate covers normal
provisioning, readiness, collision, cleanup, injected failures, real crash
windows before and after each create or receipt update, surviving-workload
refusal, partial cleanup, and foreign-resource/tampered-evidence refusal. The
crash cases run a separate Python child process, require its exit status 73,
inspect the real Podman state independently, then reconcile from a fresh
manager under a newly acquired runner lock. The gate is not a performance
benchmark, and successful container health alone is never S3 admission
evidence. Observed limits are the single supported Podman version and pinned
image above; a missing runtime, image, case, credential file or typed identity
proof fails closed rather than being skipped.

### Native coding fixture boundary (internal)

FIXTURE-04's internal native coding boundary is not a public CLI feature. It is
exercised deterministically in the ordinary test suite and, for local feature
acceptance, through the installed Codex and Pi CLIs. The native CLI gate covers
the separate connectivity/denial probes; the cumulative end-to-end gate adds two
complete installed-agent owned-fixture workflows (N21 for Codex and N22 for Pi)
in addition to the deterministic controlled-process controls. Each installed
workflow requires its actual default adapter identity and a successful real
`PreflightTask` for the selected model before any fixture effect. The installed
agent receives only the declared fixture exports, edits exactly one allowed
`src/qualified.py`, and invokes the copied safe helper once with the candidate
test Python executable. The helper returns one bounded sanitized envelope via
the installed agent's real shell-tool stdout; no controlled substitute is used
for N21/N22. The host harness correlates that exact command and terminal native
result in the private attempt transcript and then writes the private receipt
itself. The helper never writes Git metadata, which is necessary because
Codex's protected-path policy keeps `.git` descendants read-only under
`workspace-write`; that boundary explains the design constraint without proving
the cause of any historical failure. Failed helper validation frames retain
only the closed ordered static `failure_ids` checks that were actually
evaluated, and those IDs are diagnostic observations rather than proof of a
source or environment cause; a correlated single helper failure without
independent source-defect evidence is classified `UNKNOWN`, while the
historical N21 predicate and process tree remain unknown because its transient
native transcript and historical process tree were not preserved. The helper
traverses observed parents through PID 1 to PID 0 or the verified pytest
boundary and records each entry's parent PID and PID namespace identity; an
unreadable, cyclic or truncated chain is incomplete, not success. For Codex, a
bounded live host observer anchored at the journaled admitted process discovers
the admitted descendant tree (failing closed on unreadable entries or exceeded
bounds), re-reads only the identified helper-to-admitted chain and its
parent-child edges so an unrelated sibling exit is not treated as a chain race,
and requires stop-and-join completion before its one-use witness object is
accepted; a still-running or unfinished snapshot is an incomplete `RACE`, and a
raw dictionary witness is rejected. The observer maps the helper-reported local
ancestry through PID namespace identity and the matching `NSpid` level to
continuous host parent edges reaching the exact admitted process and exact
installed Codex executable, including a namespace-launched Codex ancestor that
may be a distinct process; same-namespace Codex uses the same proof without
comparing numeric PIDs across namespaces. Incomplete or non-NUL-terminated
command-line observations cannot prove credential absence or establish helper
or host provenance. The private in-memory witness is consumed before receipt
persistence, and missing, raced or contradictory observations fail closed
(`FIXTURE_NATIVE_WITNESS_INCOMPLETE` as `UNKNOWN`, or
`FIXTURE_PROCESS_IDENTITY_INVALID` when a complete observation proves the
contradiction). Pi retains its installed
`@earendil-works/pi-coding-agent` manifest `bin.pi` launcher, its
shebang-selected Node interpreter, and (when observable) the launcher script,
or the unchanged Pi invocation plus validated JSON completion when process
title hides the script. A controlled executable, fake report, generic Node
interpreter, absent/duplicate/retried helper call, receipt-like narration,
contradictory terminal exit, malformed or truncated frame, host persistence
failure, wrong S3 status, missing/duplicate export or swapped bucket fails. A
fresh ordered two-fixture VERIFY then creates/observes
new buckets independently and records both checks as PASS. Required host
prerequisites are a non-root Linux runner, rootless Podman 4.9.3 with `crun`,
`uidmap`, `slirp4netns` and `fuse-overlayfs`, subordinate UID/GID mappings, the
pinned RustFS digest, the locked candidate `uv` environment, available loopback
ports, a private writable evidence directory, installed `codex` and `pi`, exact
authentication (`codex login status` and `pi auth check --provider deepseek
--model deepseek-flash --json`), the supported default models, and approved
Codex workspace-write networking. Missing authentication, CLI, model, policy,
Podman or the pinned image fails the qualification rather than being skipped,
and hosted CI does not claim those actual-CLI observations.

## Optional KVM support for coding checks

Use the installed `grind` CLI as a non-root user on x86-64 Linux. The
host or WSL distribution must expose a working `/dev/kvm`. Ordinary
VERIFY and `grind init` do not require this optional guest infrastructure.

| Operator task | Command |
| --- | --- |
| Inspect KVM access, QEMU, disk conversion, seed creation and GnuPG | `grind explain -c coding-host-checks -d` |
| Authorize this checkout and prepare missing tools | `grind setup --coding-host-checks` |
| Authorize unattended with noninteractive privileges | `grind setup --coding-host-checks --yes` |
| Authorize a preinstalled host without sudo | `grind setup --coding-host-checks --yes --no-install` |
| Revoke this checkout's grant | `grind setup --revoke-coding-host-checks` |

Only PRs with an explicit [Coding Host Checks selection](CODING_HOST_CHECKS.md#select-checks-in-the-roadmap)
need this setup. With ordinary `host-only:` checks alone, skip this section
and run Codegrinder without a bypass flag.

Run setup inside each trusted checkout as the account that runs Codegrinder.
Setup reuses healthy tools and supports APT, DNF, YUM, Zypper and Pacman.
Setup also creates or repairs the [QEMU resource profile](CODING_HOST_CHECKS.md#qemu-resource-profile).
Repeating it preserves a valid checkout grant and current limits.
The host must expose KVM. Only setup can install packages or invoke sudo.
No manual image download is required. A previous invocation-scoped approval
does not grant continuing access. Run setup once after upgrading.

For selected probes, `run` and `resume` check prerequisites before recovery or agent work.
Use `--skip-coding-host-checks` for one invocation if needed. See
[managed guest setup](CODING_HOST_CHECKS.md) for eligibility, deployment
examples, limits and recovery.

## Host-only qualification prerequisites

A roadmap entry prefixed with `host-only: ` uses the existing local
VERIFY runner. The runner must already have the tools, authorized
access, compatible runtime and test resources required by that command.
The feature does not install arbitrary host dependencies, create a new
sandbox, elevate privileges or change a model provider's approval
policy. Use a dedicated, least-privilege host and approved credentials.
The candidate scripts run with that user's host permissions.

For the fixture roadmap, the ordinary runtime gate above remains a
credential-free test executed locally and in hosted quality. From
FIXTURE-04-B onward the roadmap additionally requires the installed
Codex/Pi qualification gate and a cumulative end-to-end host gate.
The former was introduced by FIXTURE-04; the latter is introduced by
FIXTURE-04-B and extended in later PRs. Do not assume
a script is present on an earlier release or base.

The native CLI gate (`bash scripts/qualify-native-coding-fixtures.sh`)
requires the same pinned Podman/RustFS prerequisites, a writable rootless
runtime directory and UID/GID mappings, installed authenticated Codex and Pi
CLIs, the required selected model access, and approved Codex workspace-write
networking. It exercises the six registered native-boundary cases with real
installed CLIs and keeps raw JUnit/pytest output, diagnostics, request witnesses
and closed per-subcall observation sidecars in bounded transient private scratch.
When `CODEGRINDER_CHECK_ARTIFACT_DIR` is supplied it validates that canonical
pre-created empty private directory before preflight, removes the variable from
the pytest/native-child environment, and retains sanitized ordered
`case-01.json` through `case-06.json` receipts plus the version-1
`result.json`; when absent it retains private standalone sanitized receipts and
cleans transient raw files. Diagnostic evidence never alters the probe command,
native matchers, sandbox policy or six case oracles, and an unproved native
failure remains `UNKNOWN` rather than being declared a source defect. Check
these prerequisites as the ordinary runner user outside the agent sandbox; do
not elevate to root or weaken policy. The runtime gate
(`bash scripts/test-fixtures.sh`), native gate, and cumulative end-to-end gate
(`bash scripts/qualify-fixtures-e2e.sh`) remain host-only qualification
commands. The FIXTURE-06-C candidate implements public fixture-enabled
`grind run`/eligible `resume` and public `grind fixtures check`/`start`/`stop`/
`status`; it becomes a supported capability only after independent host
VERIFY, review, hosted CI and the qualified FIXTURE-06-C merge.

The fixture-aware VERIFY end-to-end gate additionally requires the installed
authenticated `codex` and `pi` CLIs and their supported default models
(validated with `codex login status` and `pi auth check --provider deepseek
--model deepseek-flash --json`), approved Codex workspace-write networking,
`uv`, the locked candidate environment, available loopback ports and a private
writable evidence directory. It runs only `tests/test_fixture_verify_e2e.py`
through the mandatory-case gate:

```bash
bash scripts/qualify-fixtures-e2e.sh
```

The script retains E1-E7 and H8-H14, requires S15-S20 for the standalone owned
check/cleanup, persistent start/status/restart/stop, multi-fixture failure and
recovery, workflow non-interference, external probe-only refusal and
crash/foreign-resource qualification, requires N21/N22 for the complete
installed Codex and Pi owned CODE -> fresh ordered VERIFY workflows, and
requires P23-P29 for public Codex/Pi run, retained additive resume plus
ordinary run crash continuation, borrowed RustFS fresh/occupied/wrong-credential
controls, public standalone lifecycle, crash/foreign refusal and fail-closed
secret-free diagnostics (all 29 mandatory cases). The script fails closed on a missing prerequisite, an empty
required-case list, a missing node ID, duplicate or malformed result, skip,
xfail, error, failure or timeout. Its overall deadline includes prerequisite
checks, pytest, reporting and cleanup. The default is 7000 seconds. An override through
`CODEGRINDER_FIXTURE_VERIFY_E2E_TIMEOUT` must be an integer from 1 through 7100
seconds, reserving bounded time for process kill, reporting and cleanup inside
the roadmap's 7200-second command timeout. It prints case IDs, pass/fail status,
receipt paths and, for a failed case, a bounded sanitized diagnostic summary:
pytest phase, allowlisted exception type, literal-free failure reason, a
repository-relative source file and line (or a labelled fallback location), and
validated fixture phase/error code when available. Failed mode-0600 receipts
retain the same allowlisted fields, including any validated static
`failure_ids` and, when present, the closed `native_witness` tokens (status,
namespace mode and safe reason code); missing or malformed diagnostics are reported as
`DIAGNOSTIC_UNAVAILABLE` and fail the gate rather than being fabricated. Raw
pytest output, raw JUnit failure text and transient diagnostic
intermediates remain in a private transient directory and are not final
evidence. Set `CODEGRINDER_FIXTURE_VERIFY_E2E_EVIDENCE` only when a specific
private evidence directory is required. That override must be a real, empty,
runner-owned mode-0700 directory; symlinks, nonempty targets and unsafe parents
are rejected before any receipt is written, and existing case receipts are
never deleted. These commands must run from the managed candidate worktree with
the locked dependencies; do not substitute the primary checkout.

For example, the FIXTURE-04 native gate checks:

```bash
podman --version
podman info --format '{{.Host.Security.Rootless}}'
codex login status
pi auth check --provider deepseek --model deepseek-flash --json
```

Keep authentication output private. The scripts themselves must check
their complete prerequisites and mandatory cases. Actual verification
runs from the managed candidate worktree with the locked candidate
dependencies; do not manually run commands against the primary
checkout and present the results as candidate qualification.
No model credentials are required by the hosted quality job. Public owned
fixture commands require native non-root rootless Podman 4.9.3 with the pinned
RustFS digest; borrowed `s3-bucket` commands require a dedicated disposable
endpoint and its declared ambient credentials; standalone ownership remains
separate from workflow fixtures, and S07/S08 integration and the external
Quervant pilot remain unperformed prerequisites beyond the qualified
FIXTURE-06-C merge. See
[host-only verification failures](TROUBLESHOOTING.md#host-only-verification-failures).

## Upgrade, switch revisions, and uninstall

To refresh an installation that follows the moving `main` branch:

```bash
uv tool install --reinstall --refresh --python 3.14 \
  "git+https://github.com/yduchesne/codegrinder.git@main"
```

To switch from one versioned Git release to another, explicitly reinstall with the **new tag** (for example, `@v0.2.0` once it exists). A tag-pinned install should not silently change to a newer release. Do not rewrite published release tags.

Inspect or remove your installed tool:

```bash
uv tool list
uv tool uninstall codegrinder
```

A tool upgrade/reinstallation changes the Python installation, **not** the saved workflow state in `${XDG_STATE_HOME:-~/.local/state}/codegrinder/`. Existing checkpoints may refuse incompatible configuration or workflow changes and require deliberate reconciliation.

## Developing Codegrinder itself

Contributors should use a source checkout and the existing `./install.sh` script, which prepares Python 3.14, `uv` dependencies, development checks, and an **editable** tool installation. That script is **not** required for ordinary GitHub-based tool installation. See [Security and SBOM](SECURITY_AND_SBOM.md) for the development quality gates.

For the tag-based maintainer procedure, see [Releasing](RELEASING.md).
