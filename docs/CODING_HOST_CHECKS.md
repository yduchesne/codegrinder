# Getting host-only feedback during coding

A failure in the last roadmap check can cost an entire build, replan and
verification cycle. If a check is safe to repeat in isolation, you can let
the coding agent request an early run from Codegrinder. The agent can use
the observations to repair the candidate before running the full local
suite. **The real host still has to pass independent VERIFY.** Hosted CI,
review, publication and merge gates still apply.

**By default, every `host-only:` command runs exclusively in VERIFY.**
If no pending PR in scope selects a coding check, use plain `grind run` or
`grind resume`. You need no checkout grant, KVM, guest tools or
`--skip-coding-host-checks`. The real host checks still need their usual
prerequisites. Existing roadmaps and saved attempts need no edits.

Use [explicit selection](#select-checks-in-the-roadmap) only for commands that can run
offline on a copy of selected source files, with a private disposable disk
and without fixtures, credentials, external services or a writable checkout.
For example, a probe that creates and removes its own rootless containers
can qualify. A deployment, persistent migration, test against a shared
service or a command that fetches dependencies at runtime cannot.

## Why KVM is used

KVM lets QEMU run a guest operating system with hardware acceleration.
The disposable VM has its own kernel, mount table, Podman storage and
processes. A probe can create containers and test storage limits there
without access to the host container socket or a writable checkout. Each
check runs offline on a fresh snapshot. Only bounded results return to
the controller.

For example, a mount-inspection defect may surface during CODE_FIXUP
before a long build and verification cycle. Kernel and Podman behavior
can differ between the guest and the operator's host. A guest pass
cannot prove that the real host satisfies the same storage contract.
Ordinary verification and BLOCKER investigation work without KVM.

## Check or prepare the host

For opted-in checks, run these commands as the usual non-root operator in the original Git checkout.
Use the same configuration options you normally use with `explain` and `run`.
Setup needs no roadmap path.

```bash
grind explain --conf out/grind.toml
grind setup --coding-host-checks
grind explain -c coding-host-checks -d
grind run --conf out/grind.toml
```

Setup lists missing tools and permission changes, then asks once for
permission to prepare the host and run eligible probes for **current and
future roadmap work in this checkout**. Review the repository and the
rules below before granting access. Only setup can invoke sudo. Run it
without a sudo prefix. The system may request your password separately
for privileged actions. Codegrinder never reads or stores that password.

Setup validates the host before saving the grant. Repeating setup reuses
it, installs only missing prerequisites and leaves a healthy host unchanged.
It does not build a guest. The singular `--coding-host-check` setup option
and `coding-host-check` diagnostic category are aliases.

### Automated runners

On an ephemeral runner with noninteractive installation privileges, use

```bash
grind setup --coding-host-checks --yes </dev/null
```

On a preconfigured server, prevent package installation, device changes
and sudo entirely with

```bash
grind setup --coding-host-checks --yes --no-install </dev/null
```

Both forms explicitly authorize the repository. Use them only for trusted
checkouts. Without a terminal, first-time setup requires `--yes`. An existing
grant works without it. Unattended installation uses `sudo -n`, closed
stdin and fixed package-manager commands. If privileges are unavailable,
have an administrator provision the prerequisites or run setup interactively.
Failed validation never creates a grant. For a persistent automation account,
prefer a preconfigured host with stable KVM group access.

### Authorization lifetime

The private record lives under
`$XDG_STATE_HOME/codegrinder/authorizations/<checkout-hash>/coding-host-checks.json`
(default state root `~/.local/state`). The hash identifies the canonical
checkout path. Roadmap revisions, PR changes, cache replacement and normal
upgrades leave the grant intact. A different checkout, changed security
policy version or invalid record requires fresh approval. Keep this state,
the runner and guest cache outside agent write access. Native execution
assumes a trusted operator account. The VM isolates the probe itself.

Revoke authorization with

```bash
grind setup --revoke-coding-host-checks
```

Revocation leaves the workflow journal, installed tools and cached guests
intact. Future requests recheck authorization. Revocation does not kill
a request already admitted. To retire a checkout, revoke before reusing
its path.

### Local prerequisites

Use x86-64 Linux with KVM exposed, including nested virtualization if needed.
Setup checks QEMU, qemu-img, a seed tool (cloud-localds, genisoimage, mkisofs
or xorriso), GnuPG and access to /dev/kvm. It supports APT, DNF, YUM, Zypper
and Pacman. If device access is missing and the standard kvm group has device access,
setup can add the operator to that group using usermod. Start a new login
session to activate membership. A user-specific ACL provides immediate
access where supported. A reboot or device event may reset it. If the
host does not support these mechanisms, ask the administrator for access.
Revocation does not undo host group membership or ACLs.

The guest uses 4 GiB RAM. Preflight checks available memory and a minimum
of 1 GiB free cache storage, or 4 GiB for a cold build. Allow extra room
for the sparse 10 GiB guest disk, image downloads and temporary overlays.
These checks cannot reserve resources or predict network availability.

Plain `grind explain` warns when remaining eligible work needs setup.
Detailed diagnostics inspect the full build tools and query KVM without
creating a VM. A cached guest may require fewer tools. During startup the
runner checks the exact recipe, file ownership and integrity and checks KVM
user memory support without creating a VM. A missing guest is normal. For a damaged cache, inspect the
reported files and move the affected entry aside while no runner is using it.

## Select checks in the roadmap

For each fixture-free PR, list only the commands safe to repeat offline.
Copy the exact script and arguments from its `### Checks` list without
the `host-only: ` marker.

```markdown
### Checks
- python3 -m unittest discover
- host-only: python3 tests/fixture/qualify_storage.py --runtime podman
- host-only: bash scripts/qualify-native.sh

### Coding Host Checks
- python3 tests/fixture/qualify_storage.py --runtime podman
```

During CODE or CODE_FIXUP the agent can request CHECK-1. Only the
orchestrator can execute it. CHECK-2 stays exclusive to the real host,
even though its command also names a shell script. Both host gates and
the unit tests must pass in independent VERIFY in the original order.

The optional section accepts one to eight distinct exact matches per PR.
Use repository-relative `.py` or `.sh` scripts, optionally prefixed by
`python`, `python3`, `bash` or `sh`, with simple literal arguments.
The parser rejects empty sections, duplicates, unknown or unmarked checks,
compound commands, substitutions, quoted arguments and paths outside
the checkout. A PR declaring `### Fixtures` cannot opt in. Adding workflow
fixtures via the CLI also disables probes for the affected work.

**Upgrading from automatic script detection.** A checkout grant remains
valid, but existing host-only scripts now run only in VERIFY. To keep
using probes, select the commands in a reviewed roadmap before starting
the PR. Changing the selection changes the pinned roadmap definition.
Do not edit an active workflow's roadmap to enable a probe.
See [roadmap syntax and amendments](ROADMAP.md#host-only-verification-checks).

Use only repeatable, self-cleaning scripts suitable for a disposable offline
VM. The script directory, or the file itself for a root-level script, is
the source root. All eligible roots for the PR are included. Review them
for secrets and unrelated data. The controller copies tracked and non-ignored
files including edits, up to 20,000 files and 128 MiB. No links, history or
checkout mounts are allowed. Before coding starts, it discovers literal
public image pins under these roots. Docker Hub, GHCR and Quay are supported.
Short image names expand to Docker Hub. New image pins require a new
invocation. There are at most eight eligible commands and 16 public pins per PR.

Scripts must write the version 1 result protocol. If a script emits
`cases.json`, report exactly one `cleanup` case. A passing check requires
successful cleanup. If teardown fails, preserve the original failure in
`result.json` and give the cleanup case its actual `FAIL` or `ERROR` status
and a separate machine-readable `error_code`. A coding attempt
allows four requests, 480 seconds each and 1,200 seconds combined, subject
to the roadmap command timeout and original coding deadline. Setup time
also consumes the coding deadline.

## Include repository dependencies

The guest only sees the selected files. A script may already put a sibling
directory on its search path, yet fail on an import if that directory was
absent from the guest. In the TOML file passed to `--conf`, list the smallest
set of additional files or directories that the script needs. Include
transitive dependencies.

```toml
[coding.host_checks]
additional_sources = ["tests/qa/run_artifact.py", "tests/qa/rust_diagnostics.py"]
```

Each path starts at the repository root, even for `--conf out/grind.toml`.
The same additions apply to every eligible PR in the invocation. Directories
include descendants. The guest preserves relative paths and executable bits.
The script remains responsible for its import path. This setting neither
installs packages nor changes the command, public image selection, allowed
edits or required VERIFY checks. Keep unrelated files and secrets out.

Use up to 64 distinct literal paths of 1–512 ASCII letters, digits, underscores,
periods, plus signs, hyphens and forward slashes. Absolute paths, wildcards,
empty components, `.`, `..` and `.git` components are rejected. The same
file, link and size limits apply to the combined snapshot. Each addition
must supply at least one tracked or non-ignored regular file at startup
and when the controller snapshots the candidate. If startup reports
`HOST_CHECK_SOURCE_MISSING`, check spelling, ignored files and the selected
worktree. Use `grind explain --conf out/grind.toml -c coding-host-checks -d`
to see the configured additions. It does not launch the probe.

## Start or continue work

Remove the old `--coding-host-checks` argument and any policy path from
workflow commands. Prior per-run approval and external policies do not
grant continuing permission. Custom guest paths are no longer CLI inputs.
For opted-in work, run setup once even if the machine already has the required tools.

When the roadmap needs probes, `run` and `resume` log a
`CODING_HOST_PREFLIGHT` warning before checking authorization, inputs and VM
readiness. Wait for “Environment verification has passed.” A failure prints
the cause and stops startup. There is no setup prompt. No preflight message
appears when no eligible work is selected or probes are skipped.

Ordinary `run` checks eligible pending work across the roadmap. A single-PR
invocation checks its selected work. Base reconciliation may continue
through later PRs. If setup is missing or unhealthy, startup stops before
workflow state updates, attempt consumption or interruption recovery.
Fix the reported issue and repeat the original command. Neither workflow
command prompts for approval, invokes sudo or installs host packages.

After an interrupted VERIFY with `RECOVERY_PENDING`, wait for the old
runner to exit and use `grind run --conf out/grind.toml`. Recovery reconciles
the interrupted attempt before starting fresh verification from check zero.
For stopped work follow the recovery hint, keeping any prompt or selection
arguments it requires. The next eligible coding attempt can request a probe.

To bypass development checks temporarily, use the suitable form below.

```bash
grind run --conf out/grind.toml --skip-coding-host-checks
grind resume --pr PR-001 --conf out/grind.toml --skip-coding-host-checks
```

The bypass covers only the current invocation. It skips probe setup checks
and requests while preserving prior evidence and every mandatory VERIFY gate.

## QEMU resource profile

Run `grind setup --coding-host-checks` once after upgrading an existing
checkout. It checks the host and saves the versioned limits for the probe
VM in a private `coding-host-profile.json` next to the checkout grant.
A valid authorization carries over. Setup is idempotent. It repairs a
missing, outdated or invalid profile and leaves a healthy profile and grant
untouched. This also works with `--no-install` on a prepared host.
Revocation removes both records. Never edit them by hand.

Codegrinder applies the profile to each QEMU child at launch, including
provisioning, offline smoke tests and requests using cached images. There
is no change to your shell, service configuration or system limits.
No roadmap, TOML or guest rebuild is needed to pick up the profile.

| Version 1 setting | Purpose |
| --- | --- |
| 2 vCPUs and 4 GiB guest RAM | Fixed size for the probe workload |
| 8 GiB virtual address space | Bounds the QEMU process, including guest mappings, allocator reservations and thread stacks |
| 4 glibc allocation arenas | Limits virtual memory reserved by parallel allocations on many-core hosts |
| 8 main-loop I/O workers | Bounds concurrent disk workers, separate from vCPU and other QEMU threads |
| 8 MiB stack limit | Sets the default stack budget for new threads |

A host can have free RAM and still run out of virtual address space for
another worker. The profile bounds those reservations while preserving
the existing VM ceiling. Codegrinder uses fixed, tested settings across
hosts. It never increases the ceiling in response to a crash.

Setup and eligible `run` and `resume` invocations query QEMU for
`main-loop` support with `thread-pool-max` without starting a VM.
They check inherited hard limits for address space, stack, CPU time
(1,200 seconds) and file size (10 GiB for setup or provisioning, 2 GiB
for a cached guest). They also check the process limit and visible
cgroup v2 task headroom against a minimum of 11 tasks for the main thread,
vCPUs and disk workers. Other threads need additional room. These are
early warnings of an incompatible environment, never reservations.

| If startup stops with | Operator action |
| --- | --- |
| `HOST_CHECK_PROFILE_MISSING`, `HOST_CHECK_PROFILE_STALE` or `HOST_CHECK_PROFILE_INVALID` | Rerun `grind setup --coding-host-checks` as the checkout owner. Inspect the profile status and path with `grind explain -c coding-host-checks -d`. |
| `HOST_CHECK_LIMIT_LOW` or `HOST_CHECK_TASK_LIMIT_LOW` | Check the named limit in the session or service running Codegrinder. Free task slots or ask the administrator for sufficient capacity and retry from that environment. |
| `HOST_CHECK_QEMU_POOL_UNSUPPORTED` or `HOST_CHECK_QEMU_QUERY_FAILED` | Check the system QEMU package for the reported capability, update it if necessary and repeat setup. |

## How the managed guest is built

On the first authorized coding request Codegrinder prepares a guest as
the normal user. No request means no guest download or build. Cached guests
live under `~/.cache/codegrinder/managed-guests` outside the repository
and workflow state. A per-user lock serializes preparation. The cache key
includes the base recipe, builder and guest code and approved image pins.
The runner verifies disk digests on reuse and before execution. A changed
recipe makes a separate guest. Incomplete or corrupt cache entries stop
preparation.

On a clean host Codegrinder retrieves Ubuntu Noble's release manifest
and signature and verifies the pinned Ubuntu cloud image signer before
using the named amd64 image. A previously downloaded file in
`~/.cache/codegrinder/noble` can be reused only with a matching trusted
digest. The online provisioning boot receives packaged setup code and
approved public image digests. It receives no candidate files, project
commands or host credentials. An offline smoke test checks rootless Podman
and image lookups before atomic publication. Preparation is bounded by
45 minutes and the remaining coding deadline. If a tool disappears later,
the workflow stops without trying to install anything mid-run.

## How CI checks the probe VM

The `coding-guest-kvm` job runs on its own disposable Ubuntu runner.
It tests unattended setup, reuse, selection from a mixed roadmap and revocation with closed stdin using
`scripts/qualify-coding-guest.py` with a private, empty cache. It requires
real hardware acceleration, a verified Ubuntu image, rootless Podman
and the pinned public fixture image. Missing prerequisites fail the job.
On the disposable CI host the qualification process runs under the original
non-root UID with the KVM device group and no new privileges. This avoids
relying on a temporary ACL across multiple launches. The runner is discarded after qualification.

The controller boots two fresh offline snapshots from one verified image.
A controlled refusal must return a valid failure report. After the test
changes the selected input, a second request must pass. Each request
checks the read-only source, excluded files, missing host environment,
absence of external interfaces and container cleanup. A marker written
in the guest home on the first run must be absent on the second.

Each boot exercises concurrent disk writes, flushes and readback under
memory pressure. CI checks the recorded profile and sampled high-water
marks and requires at least 128 MiB of virtual address space to spare
in this workload.

This test covers the VM and result collection used for coding probes.
It does not require a model account or the planned coding sandbox.
A successful CI run cannot qualify the operator's own host. Use
`grind explain -c coding-host-checks -d` to inspect local prerequisites.



## What happens during a coding attempt

1. Pi or Codex finishes a turn with a single line such as
   `CODEGRINDER_HOST_CHECK 1`. The agent cannot send shell text, options,
   paths or environment values. A normal report without a request follows
   ordinary handoff rules.
2. Codegrinder checks the terminal report, process exit, runner lock,
   active plan, branch, HEAD, allowed changes and selected declaration.
   It binds a sealed source snapshot to the attempt. A repeated index on
   byte-identical selected sources is refused.
3. Only Codegrinder launches the isolated guest. It supplies a read-only
   request disk and a bounded output disk. The guest receives no host
   network, mounts, sockets, fixture exports, agent environment or history.
   It runs the exact command as an unprivileged user with a fresh
   `CODEGRINDER_CHECK_ARTIFACT_DIR`. The VM uses two virtual CPUs, a
   disposable disk overlay and a deadline. Host VERIFY retains its
   existing trust and isolation requirements.
4. Codegrinder verifies guest exit and rechecks the candidate. It treats
   all observations as untrusted. A valid `TEST_FAILURE` allows a focused
   repair within the frozen plan and another request on changed sources.
   A requested failure must be followed by a pass for that index before
   handoff. A valid `PASS` allows coding to continue. Each continuation
   uses a new adapter turn with the same selection, worktree, plan,
   attempt ID, original instructions and pinned feedback.
5. The agent still runs every unmarked check on the final candidate and
   reports the host gates pending. Only the final normal coding report
   enters review. Independent VERIFY starts again at index zero and
   collects fresh evidence before publication.

## Inspect a stop

For `CODING_HOST_SETUP_FAILED`, inspect the `CODING_HOST_CHECK_STOP`
event or the saved `development_stop` field before retrying.

| Reported code | What to check |
| --- | --- |
| `HOST_CHECK_SIGNATURE_INVALID` or `HOST_CHECK_SIGNER_MISMATCH` | Verify access to the Ubuntu release manifest and signing key. Keep signature verification enabled. |
| `HOST_CHECK_GUEST_BOOTSTRAP_FAILED` | The provisioning boot did not finish installing tools and pulling approved images. Check network access, available space and public digest pins. |
| `HOST_CHECK_GUEST_SMOKE_INCOMPLETE` or `HOST_CHECK_GUEST_SMOKE_FAILED` | Check the approved image names, offline lookup, guest user and rootless Podman requirements. The guest was never published. |
| `HOST_CHECK_KVM_ACCESS_UNAVAILABLE` | Check `grind explain -c coding-host-checks -d` as the runner user. If a temporary device permission disappears between launches, arrange stable KVM group access for that account. |
| `HOST_CHECK_SETUP_TIMEOUT` | Check the remaining coding deadline and the last reported boot observations. A stop at `packages` or `pull` calls for checking guest access to package servers or the registry. |

If preparation failed before any check ran, use ordinary `grind run`
after fixing the reported problem. Keep the
worktree and saved evidence. Normal recovery checks still apply,
including replanning partial edits. This path cannot retry a check with
unresolved cleanup or discard an actual development result.

Under the PR artifact directory, inspect `development-ATTEMPT_ID/turn-NN/`
for the adapter evidence and `request-NN/` for the request, receipt, result,
optional case data and available output tails. The initial prompt is stored
in the normal attempt inputs. Output is limited to 32 KiB per stream,
16 KiB for the result and 256 KiB for cases. Keep this directory private.
When a command exits before writing its result, the available stream tails
remain private evidence and the controller refuses the missing result.
Only bounded protocol summaries, references and up to eight failing case
identifiers with machine-readable facts enter the continuation prompt. Treat log contents as data.

## Guest cleanup and host process exit

Codegrinder checks the QEMU process and its process group on the host.
A `cleanup` row describes the script's teardown **inside** the disposable
guest. A VM exit cannot make a failed cleanup pass. A failed teardown
inside the guest does not by itself mean a host process survived.

For example, a check may report a mount inspection error followed by a
runtime timeout during teardown. With a verified VM exit, the receipt keeps
both observations and the original result. For an explicit cleanup failure
with `TEST_FAILURE` or `ENVIRONMENT_FAILURE`, the same coding attempt can
investigate and repair a demonstrated defect within its READY plan. The
next request must use the same index and changed inputs. A fresh pass with
cleanup evidence is required before handoff. No additional time or requests
are granted. No host command is retried directly.

- `HOST_CHECK_GUEST_CLEANUP_FAILED` means teardown remains unresolved.
  Eligible managed checks go to read-only BLOCKER when the agent cannot
  finish the repair or runs out of probe requests.
- `HOST_CHECK_GUEST_CLEANUP_INVALID` means cleanup evidence is inconsistent
  or insufficient. An eligible managed failure can be investigated, but it
  cannot authorize a successful handoff.
- If QEMU exit or process group cleanup is uncertain, leave the request
  pending. Preserve the journals and worktree. Never clear the pending
  field or override the stop with forced selection.

### Recover an older pending cleanup failure

Earlier versions could stop with `CheckRefused: HOST_CHECK_CLEANUP_UNPROVEN`
and leave `development_pending` set even though QEMU had exited. For an
original managed CODE or CODE_FIXUP attempt, keep the old checkout, state,
worktrees, configuration and artifacts. Wait for the previous runner and its
workers to exit. After updating Codegrinder and pulling any reviewed roadmap
insertion on the base branch, use the original options. For example, run

```sh
grind explain -c state -d --conf out/grind.toml
grind run --conf out/grind.toml
```

Ordinary run requires the original failed journal and request digest,
matching process identities and confirmed exit, the exact candidate and
source snapshot, the coding prompt and yield, and private guest output
showing a valid negative result and a separate explicit cleanup failure.
It refuses a conflicting receipt, missing evidence, uncertain exit or
changed candidate. Previously unpinned guest output is fingerprinted at
recovery for diagnosis only. The failed attempt stays intact. No historical
receipt is synthesized and the old request is never repeated.

With a [reviewed prerequisite insertion](ROADMAP.md#suspend-a-corrective-prerequisite),
the runner preserves both checkpoints and starts the prerequisite first.
After its confirmed merge, fresh planning receives both failure observations
and the retained changes. With the original roadmap, eligible recovery goes
directly to read-only BLOCKER. Neither route requires a correction file for
admission. A subsequent operator deferral still requires operator input.
Attempt limits, scope, current roadmap selection and every VERIFY and CI
gate remain in force. Recovery grants no new permission to execute probes.

## Resume a stopped coding probe

`HOST_CHECK_GUEST_FAILED` means QEMU exited unsuccessfully before
Codegrinder obtained a guest verdict. A negative return code indicates
a signal. For example, `-6` means SIGABRT. It cannot establish the cause
on its own. New `receipt.json` records include the profile, exit status,
bounded observations, sampled thread count and virtual and resident
high-water marks in KiB. Missing samples appear as `null`. On a failed
exit, up to 8 KiB of QEMU stderr may be pinned separately in
`qemu.stderr`. Keep this file private. The controller sends only
structured facts to the investigation.

For a stop saved before the profile upgrade, run setup and follow the
`PROBE_INVESTIGATION_PENDING` instructions below. Earlier receipts can
have an empty file list, no QEMU measurements and a `PROTOCOL` category.
New guest exits use `ENVIRONMENT`. Both require verifiable termination
and intact evidence. A launcher upgrade can justify completing interrupted
work under the new profile. It never justifies weakening a project check.
No configuration edit is needed for this recovery.

A missing `result.json` now produces `HOST_CHECK_RESULT_MISSING`. Older
versions reported `HOST_CHECK_PROTOCOL_INVALID` for both missing and
malformed results. If the last stderr line reports a missing Python module,
the investigation receives only the bounded module identifier. A missing
module can indicate an omitted repository input or a missing guest package.
Confirm which one applies before changing TOML.

For a saved `CODE` or `CODE_FIXUP` stop with `PROBE_INVESTIGATION_PENDING`,
add any known missing dependencies to the original configuration as above.
Keep the original checkout, worktree, authorization and roadmap. For example,

```bash
grind explain --conf out/grind.toml -c state -d
grind resume --pr PR-001 --conf out/grind.toml
```

No correction file is needed to request the investigation. Codegrinder
validates the original plan, attempt, guest exit, candidate at the time of
the request and the original input snapshot. For a stop recorded before
explicit selection, the saved managed commands must match the full original
script selection. This permits read-only investigation without granting
permission for a new probe. Added files apply to future probes. The failed request is never replayed. Existing attempt counts,
parked work and all gates remain in force. Check the remaining blocker,
plan, code and review budgets before continuing.

New eligible managed probe failures enter read-only BLOCKER automatically.
These include missing or invalid protocol results and valid environmental
or unknown results. The handler can propose an evidenced, in-scope mitigation
for independent REPLAN. Only a revised READY plan permits coding. The same
check and source snapshot cannot trigger repeated automatic investigations.
For `PROBE_OPERATOR_REQUIRED`, inspect the private `decision.json`, address
the prerequisite and supply scoped instructions with `--prompt` or
`--prompt-file`. Changing TOML alone cannot override an operator decision.

Except for the bounded [guest cleanup repair](#guest-cleanup-and-host-process-exit),
environment failures, unknown results, invalid evidence, timeouts, unsafe
requests, unresolved failures and exhausted budgets stop the loop. No
automatic native rerun occurs. Check `development_stop` in the attempt
journal and the latest recovery hint. A clean, admitted
`CODING_HOST_CHECK_STOPPED` permits explicit corrected planning with
`grind resume --pr PR-001 --conf out/grind.toml --prompt-file correction.md`.
Skipping probes cannot erase the stop. An incomplete request, uncertain process or cleanup,
changed candidate or mismatched evidence requires manual reconciliation.
Never delete receipts or edit state to force a retry.
