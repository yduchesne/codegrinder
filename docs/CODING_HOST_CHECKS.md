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

## Prepare a guest once

Use a trusted Codegrinder checkout on a patched x86-64 Linux host. The
non-root runner needs read/write access to `/dev/kvm` and QEMU with seccomp
support. On WSL, check that KVM is available to this distribution before
preparing a guest. Without it, leave the option off. There is no fallback
to native execution, a container socket or software emulation.

The example builder uses Ubuntu 24.04, QEMU system emulation with KVM,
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
The image must be a read-only regular raw file owned by the user or root,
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
Replace the image lines with the builder output and the remaining example
values with the selected PR's exact values.

```toml
pr_id = "PR-001"
image = "/absolute/path/to/probe.raw"
image_sha256 = "replace-with-64-lowercase-hex-digits"
sources = ["tests/probe.py", "tests/helpers"]
max_requests = 4
timeout_seconds = 480
total_seconds = 1200

[[checks]]
index = 1
command = "python3 tests/probe.py --runtime podman"
repeatable = true
```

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
