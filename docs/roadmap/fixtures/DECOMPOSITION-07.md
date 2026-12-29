# Native resource auditing and verification recovery

## Decision

The initial FIXTURE-07 plan on `da8acea3177950260ce02c421a581fc8705009c0`
stopped before coding. Detecting resources left behind after a launcher
exits requires more evidence than checking the saved child identity.
Review the collectors before using their observations to block progress.

FIXTURE-08 also spans separate decisions. The legacy timeout path checks
worktree users without a saved check PID. Newer timeouts carry process
identity. Both paths need useful explanations, but only the runner can
decide whether recovery is safe. Split the untouched follow-up now so
inspection can be reviewed without changing retry eligibility.

The [architecture](../../FIXTURE_ARCHITECTURE.md#10-resource-auditing-and-recovery-after-public-admission)
defines the boundaries. The [approval manifest](decomposition-07.json)
transfers all five acceptance obligations from each original PR. The
first part of each group retains its ID. Each row below depends on the
confirmed merge of the preceding row, starting after FIXTURE-06-C.

| PR | Deliverable | Qualification added in this part |
| --- | --- | --- |
| FIXTURE-07 | Private Linux evidence and comparison | Bounded reads, identity reuse, redaction and detached processes |
| FIXTURE-07-B | Optional rootless Podman correlation | Absent and partial runtime tests plus real disposable and unrelated controls |
| FIXTURE-07-C | Durable observations for coding, fixups and verification | Fixture and fixture-free launch, teardown and crash windows |
| FIXTURE-07-D | Stop unsafe progress | Real installed-agent and end-to-end survivor detection, interruption and noninterference |
| FIXTURE-08 | Explain a refusal without changing eligibility | Stable stop codes, redacted cause and safe guidance for both timeout paths |
| FIXTURE-08-B | Explicit read-only inspection | Real concurrent worktree users and partial conflict resolution |
| FIXTURE-08-C | Locked revalidation and fresh full verification | Refusal on uncertainty or changed evidence, safe retry and second interruption |

Every part retains the seven original checks in order, including all
three host-only gates, and requires hosted `quality`. No check is deferred.
Allowed paths are subsets of the corresponding original list. No part
adds a fixture requirement or allows edits to operator-owned roadmaps,
the approval manifest or the fixture architecture.

Keep all existing mandatory cases and every case added by earlier parts.
At the r4 baseline the runtime, installed native and end-to-end gates
register 13, 6 and 29 cases respectively. Extend the affected gate and
its reporting together. Preserve standalone operation, private sanitized
per-case evidence in `CODEGRINDER_CHECK_ARTIFACT_DIR` when supplied,
the exact version-1 `result.json` fields and the actual aggregate exit
status. Agents implement and test deterministic logic. Independent host
VERIFY runs the real gates. No skip, mock or previous candidate's result
can substitute for a mandatory case.

## Approval inputs

- [ROADMAP.fixtures-r4.md](ROADMAP.fixtures-r4.md) preserves the exact source
  on `da8acea`. Its parsed definition SHA-256 is
  `5529bf13f17e9e7025c7c888d768ca856fcaa12a4b5b6c4d3ef4a5f9623405a7`.
- [ROADMAP.fixtures-r5.md](ROADMAP.fixtures-r5.md) preserves the approval
  target. Its parsed definition SHA-256 is
  `251d7bcedc1fc019e61ba5340aecfa4efb5302b84380ce273504b751752e2458`.
- [ROADMAP.md](ROADMAP.md) remains the only configured execution path.
  Keep the historical snapshots and earlier manifests unchanged. The 15
  definitions through FIXTURE-06-C stay intact.

## Resume the retained initial PLAN

After the amendment merges, stop any runner and use the original checkout
on `main`. Keep the same configuration, guide and required overrides.

```bash
git pull --ff-only origin main
grind explain -c state -d --conf .prflow/grind.toml
grind explain -c roadmap -d --conf .prflow/grind.toml
```

Compare the saved and current **definition** digests with the source and
target above. The [decomposition rules](../../ROADMAP.md#decompose-a-blocked-initial-plan)
require a clean, unpublished initial PLAN, intact attempt and blocker
evidence, an exited worker, available budgets and verified earlier merges.
There must be no approved plan, implementation, correction, review or
started later PR. The remote base must contain the exact amended roadmap
and descend from the original planning HEAD.

```bash
grind resume --pr FIXTURE-07 \
  --decomposition-file docs/roadmap/fixtures/decomposition-07.json \
  --conf .prflow/grind.toml &&
grind run --conf .prflow/grind.toml
```

The manifest authorizes both transfers in one resume. No correction file
or separate resume for FIXTURE-08 is needed. The runner validates live
evidence, pins the amendment and fast-forwards the planning worktree.
The retained PR receives a fresh PLAN for its reduced scope. Only a READY
plan permits coding. After its merge, ordinary run continues in dependency
order. If interrupted after admission, use ordinary run with the same
options. Investigate a refusal without resetting the worktree, editing
state or replacing saved hashes.
