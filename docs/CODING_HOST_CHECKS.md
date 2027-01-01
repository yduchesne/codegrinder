# Getting host-only feedback during coding

A failure in the last roadmap check can cost an entire build, replan and
verification cycle. If a check is safe to repeat in isolation, you can let
the coding agent request an early run from Codegrinder. The agent can use
the observations to repair the candidate before running the full local
suite. **The real host still has to pass independent VERIFY.** Hosted CI,
review, publication, merge and BLOCKER admission are unchanged.

This feature is optional. Existing commands, roadmaps, configuration files
and saved attempts need no migration. Use it only for commands that can run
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

## Start with managed setup

For a repeatable Python or shell probe, run from the original checkout.

```bash
grind run --conf out/grind.toml --coding-host-checks
```

The bare flag asks you to review the selected PR, commands, source roots
and public image pulls **at startup**. This is a repeatability and host
setup authorization, separate from authentication. Approve only if every
listed check is safe to repeat offline and the proposed inputs are correct.
The proposal uses the script directory (or the script itself at the project
root) and literal image digest references in those files. It never imports
the project. A short image name expands to Docker Hub. The proposal allows
Docker Hub, GHCR and Quay. Check the list for example pins and unrelated
files. For other commands, missing sources, different roots or unattended
runs, use an [external policy](#authorize-one-pr).

No flag means no managed host setup. A proposal with no host-only checks
requires no KVM. With the option enabled, the runner checks the selected PR
under the runner lock before recovery, agents or VERIFY. A saved VERIFY can
still lead to CODE_FIXUP, so the host check happens up front. A verified
cached guest needs only the runtime. A new guest also needs conversion
and seed tools, plus GnuPG when no trusted base is available.

**Neither `grind run` nor `grind resume` asks for a sudo password.** Both
can install missing prerequisites with explicit authorization and existing
noninteractive privileges. If permissions are insufficient, the runner
exits before advancing the workflow or spending an attempt. Prepare the
host once, then retry the **same command**, including the original options.

## Check or prepare the host

```bash
grind explain -c coding-host-check -d
grind setup --coding-host-check
grind explain -c coding-host-check
```

Use the first command to inspect readiness. The setup command is needed
only if the host needs preparation. Run it as the same **non-root** user
that runs Codegrinder, from any directory. It needs no checkout, policy,
roadmap or configuration. It prints the planned changes, tries existing
permissions first and lets sudo ask for authentication only in a terminal
when required. Passwords go directly to sudo. With no terminal and no
authorization it stops. It checks the result afterward. Repeating setup on
a ready machine makes no changes and never invokes sudo. `grind init`
does no host preparation.

The full setup checks QEMU, `qemu-img`, a cloud-init seed tool
(`cloud-localds`, `genisoimage`, `mkisofs` or `xorriso`), GnuPG and
access to the KVM device. Codegrinder uses the host's configured package
repositories with fixed package names through APT, DNF or YUM on RPM
systems, Zypper or Pacman. It requests only missing tools and their
dependencies. On Debian-based hosts it refreshes package indexes before
installation. If a real KVM device lacks user access, setup can install
the ACL tool and grant the invoking UID read/write access for this device's
lifetime. Device managers may reset a temporary ACL on a KVM change event
or reboot. A host with this behavior needs stable device access for the
runner account across boots, such as membership in the device's group. It never edits sudoers
or group membership. Only package and device-access commands run via sudo.

A missing device requires host or hypervisor support, including nested
virtualization where applicable. No package install can expose a device
that the host has withheld. A warning from `explain` describes the full
build prerequisites even if a cached guest needs fewer tools. A READY
report covers local tool presence and KVM API access. It cannot establish
network availability, image validity or qualification of a host check.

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
It prepares the host twice to exercise idempotence, then runs
`scripts/qualify-coding-guest.py` with a private, empty cache. It requires
real hardware acceleration, a verified Ubuntu image, rootless Podman
and the pinned public fixture image. Missing prerequisites fail the job.
On the disposable CI host the qualification process runs under the original
non-root UID with the KVM device group and no new privileges. This avoids
relying on a temporary ACL across multiple launches. The workflow leaves
the account's group memberships and global device permissions unchanged.

The controller boots two fresh offline snapshots from one verified image.
A controlled refusal must return a valid failure report. After the test
changes the selected input, a second request must pass. Each request
checks the read-only source, excluded files, missing host environment,
absence of external interfaces and container cleanup. A marker written
in the guest home on the first run must be absent on the second.

This test covers the VM and result collection used for coding probes.
It does not require a model account or the planned coding sandbox.
A successful CI run cannot qualify the operator's own host. Use
`grind explain -c coding-host-check -d` to inspect local prerequisites.

## Optional custom guest

Use a trusted Codegrinder checkout on a patched x86-64 Linux host. The
non-root runner needs read/write access to `/dev/kvm` and QEMU with seccomp
support. On WSL, check that KVM is available to this distribution before
preparing a guest. Without it, leave the option off. There is no fallback
to native execution, a container socket or software emulation.

For a manually prepared image the example builder uses Ubuntu 24.04, QEMU system emulation with KVM,
`qemu-img` and `cloud-localds`. On Ubuntu the host packages are
`qemu-system-x86`, `qemu-utils` and `cloud-image-utils`. Supply a trusted
Ubuntu Noble amd64 QCOW2 cloud image and the checksum from its independently
verified signed release manifest. Keep the files outside the project and
workflow state. Allow for a sparse 10 GiB guest disk, up to 2 GiB of
temporary disk growth per run, 4 GiB of guest RAM and host overhead.
Only one development VM runs at a time.

From the Codegrinder checkout, set `BASE` and `SHA256` to the verified image
path and digest. Set `PROBE_IMAGE` to the fully qualified public image
reference including its `@sha256` digest from the project. Repeat
`--preload` for each required container image, or omit it for a check that
needs none.

```bash
test -r /dev/kvm && test -w /dev/kvm
store="$HOME/.config/codegrinder/guests"
install -d -m 700 "$store"
uv run --locked python scripts/build_host_check_vm.py \
  "$BASE" "$SHA256" "$store/probe.raw" --preload "$PROBE_IMAGE"
```

The provisioning boot has network access to install packages and cache
public images for the guest user. It receives no project files. The
builder then boots a disposable offline snapshot, checks the unprivileged
account, read-only source, absence of external interfaces and rootless
Podman, and checks the base image digest again. It publishes a new file
only after success. Review the reported Podman version. A custom trusted
guest can supply other pinned prerequisites using the same guest protocol.
Rebuild into a new file and review the new digest when dependencies change.

## Authorize one PR

Create a separate, operator-controlled policy outside the managed checkout
and state directory. Use a private directory and mode 0600 for the policy.
For a custom guest the image must be a read-only regular raw file owned by the user or root,
at most 16 GiB, with a matching SHA-256. Symlink paths are refused.
Keep policy files, the runner installation and guest images outside agent
write access. Like other native adapters, this feature assumes a trusted
operator account and runner. It adds no OS sandbox to the coding agent itself.

For this example the roadmap contains the following ordered checks.

```markdown
### Checks
- python3 -m unittest discover
- host-only: python3 tests/probe.py --runtime podman
```

Save the following TOML as `$HOME/.config/codegrinder/probe.toml`.
Use the selected PR's exact values. Set `preload` to the public digest-pinned
images needed offline or leave it empty. Set `allow_install = true` only
to authorize the fixed host setup actions described above. It defaults to
false for an external policy. When false the runner checks prerequisites
and directs you to setup if anything is missing.

```toml
pr_id = "PR-001"
guest = "managed"
allow_install = true
preload = []
sources = ["tests/probe.py", "tests/helpers"]
max_requests = 4
timeout_seconds = 480
total_seconds = 1200

[[checks]]
index = 1
command = "python3 tests/probe.py --runtime podman"
repeatable = true
```

For a custom guest replace `guest` and `preload` with the builder's
`image` and `image_sha256` lines. Existing external policies remain valid.
Enabling installation for a custom guest covers only QEMU and KVM access.

Indices start at zero and count **every** roadmap check. Copy the exact
decoded command without the `host-only: ` marker. Add a distinct
`[[checks]]` entry for each approved command, up to eight. Approval is
specific to the PR, index, command and repeatability. Review the check's
side effects and resource bounds first. A roadmap declaration alone
grants no development access. Never put secrets in a command, source
selection or report.

`sources` lists literal repository-relative files or directories. Include
all required imports and non-secret data. Only tracked and non-ignored new
files under those roots are copied, including current edits. No globbing,
links, Git history, devices or checkout mount. Review the selected roots
for sensitive data, including tracked files. The copy is limited to 20,000
files and 128 MiB of contents. The script must use guest scratch space for
writes and return the [version 1 result protocol](ARCHITECTURE.md#deterministic-verification-no-automatic-blaming-of-the-code).
Legacy exit-only commands are unsuitable. If it emits `cases.json`, the
array at `cases` must contain exactly one `cleanup` case with status
`PASS`. A passing summary requires passing cases.

| Optional positive integer | Default | Maximum | Scope |
| --- | ---: | ---: | --- |
| `max_requests` | 4 | 8 | All approved indices combined per coding attempt |
| `timeout_seconds` | 480 | 600 | Each request, capped by the roadmap command timeout |
| `total_seconds` | 1200 | 1800 | Combined development runs for the attempt |

All turns and checks share the original coding timeout. A new request
cannot extend the deadline or replenish the step attempt budget.

## Start or continue work

Use the original project checkout, configuration and required CLI overrides.
Check the saved stage first. Never start a second runner or copy or modify
the journal. An active runner cannot reload the option.

```bash
policy="$HOME/.config/codegrinder/probe.toml"
grind explain -c state -d --conf out/grind.toml
grind run --conf out/grind.toml --coding-host-checks "$policy"
```

After an interrupted VERIFY with `RECOVERY_PENDING`, let the previous
runner exit and use ordinary `grind run` with the desired option. Omit
`--pr` and `--force`. Recovery reconciles the saved attempt before a new
VERIFY starts at check zero. The guest is only used if coding requests it.

An ordinary `REPLAN` or pending `CODE_FIXUP` after a negative VERIFY
continues through `run`. The next eligible coding attempt receives the
policy. If the saved stage is VERIFY, the required checks still run first.
If the recovery hint specifically calls for `resume`, append the same
option to the indicated command, retaining any required correction or other
options. An eligible unhandled environment stop can use prompt-free
`grind resume --pr PR-001 --conf out/grind.toml --coding-host-checks "$policy"`.
This still runs read-only BLOCKER first. An operator-required decision
retains its existing restrictions. An exhausted attempt budget, changed
roadmap, missing evidence or suspended parent remains subject to normal
admission. Do not use `--force`.

The flag applies only to the named PR during this invocation. It is never
inherited by later invocations or other PRs. The audit keeps the policy
used for that attempt. Re-supply the flag to opt in again. No TOML or
roadmap fingerprint changes are needed.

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
| `HOST_CHECK_KVM_ACCESS_UNAVAILABLE` | Check `grind explain -c coding-host-check -d` as the runner user. If a temporary device permission disappears between launches, arrange stable KVM group access for that account. |
| `HOST_CHECK_SETUP_TIMEOUT` | Check the remaining coding deadline and the last reported boot observations. A stop at `packages` or `pull` calls for checking guest access to package servers or the registry. |

If preparation failed before any check ran, use ordinary `grind run`
after fixing the reported problem. Keep the
worktree, saved evidence and policy. Normal recovery checks still apply,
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

Environment failures, unknown results, invalid evidence, timeouts, unsafe
requests, unresolved failures and exhausted budgets stop the loop. No
automatic native rerun occurs. Check `development_stop` in the attempt
journal and the latest recovery hint. A clean, admitted
`CODING_HOST_CHECK_STOPPED` permits explicit corrected planning with
`grind resume --pr PR-001 --conf out/grind.toml --prompt-file correction.md`.
Reauthorize the policy only after resolving the issue. Disabling the flag
cannot erase the stop. An incomplete request, uncertain process or cleanup,
changed candidate or mismatched evidence requires manual reconciliation.
Never delete receipts or edit state to force a retry.
