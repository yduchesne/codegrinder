# Final fixture admission decomposition: fixtures-r2 → fixtures-r3

## Decision

At the initial FIXTURE-06-B PLAN and BLOCKER, the operator encountered
two unfinished contracts: full real installed-agent fixture workflows and
public admission. Existing controlled Pi-shaped workflows and separate
installed-agent boundary probes are not complete real Codex/Pi workflows.
The original requirement to enable public admission only after qualifying
the final admission-enabled candidate needed a staging decision.

This operator-approved amendment retains the original ID and splits its
work into two sequential PR Cycles:

| PR | Contract |
| --- | --- |
| FIXTURE-06-B | Complete and independently qualify real installed Codex and Pi fixture-enabled workflows and the accumulated real-service cases; keep public workflow and standalone runtime admission closed. |
| FIXTURE-06-C | After FIXTURE-06-B merges, implement public admission, qualify the actual public entry points and all accumulated gates on the final candidate; no supported public release until qualified merge. |

The public interfaces may be implemented and exercised on the unpublished
FIXTURE-06-C candidate before independent VERIFY. VERIFY must pass before
publication; independent review and hosted CI apply before merge. This is
authorization to qualify the admission implementation, not authorization
to change the code after verification, bypass public guards or claim
support before the qualified merge. Candidate changes require fresh
applicable qualification. The prior closed-candidate evidence is not a
pass for FIXTURE-06-C.

Both parts retain the exact seven ordered Checks (including all three
host-only gates), the original Allowed Paths, mandatory real-runtime and
hosted quality requirements, and the absence of additional fixture
requirements. All four original acceptance items are mapped in
[decomposition-06-b.json](decomposition-06-b.json), with no deferred
checks. Maintain the artifact protocol for new and repaired in-scope
qualification scripts; no skipped, placeholder or mock-substituted
mandatory cases. Codegrinder retains ownership of host VERIFY, publication,
review and CI. No public gate is opened by this amendment.

The [fixture architecture](../../FIXTURE_ARCHITECTURE.md) is updated
accordingly; sandbox S07/S08 now require the qualified **FIXTURE-06-C**
merge. Earlier completed definitions remain unchanged except their status
annotations; the milestone references in those historical definitions
do not supersede the new admission boundary.

## Approval snapshots and progress

- [ROADMAP.fixtures-r2-host-gates.md](ROADMAP.fixtures-r2-host-gates.md):
  exact prior executable roadmap at main commit
  `9c61a4aab1e45b84667bc84c7b3164da1c2ec4a4` (including the later host-only
  gate amendment).
- [ROADMAP.fixtures-r3.md](ROADMAP.fixtures-r3.md): immutable target of this
  approval, including synchronized statuses.
- [ROADMAP.md](ROADMAP.md): the sole executable roadmap, retained at its
  original configured path.
- The [earlier decomposition](DECOMPOSITION.md), r1/r2 snapshots and
  original approval manifest remain historical evidence, not live status
  documents.

The active roadmap marks FIXTURE-01 through FIXTURE-06 DONE based on
GitHub merges into main from their expected `prflow/<ID>` branches:
#18, #20, #29, #30, #32, #35, #36, #39, #51, #52, #54, #57 and #58.
The new tail remains PENDING. Codegrinder must still independently check
the saved completed prefix and live merge evidence. No local workflow
state is modified by this PR.

## Resume the stopped initial PLAN

After this amendment is reviewed and merged, use the original checkout,
configuration and effective authoring guide. Stop any existing runner
before pulling.

```bash
git pull --ff-only origin main
grind explain -c state -d --conf .prflow/grind.toml
grind explain -c roadmap -d --conf .prflow/grind.toml
```

The production parser computes these manifest pins:

- Previous definition: `234be3c80468861bc3a3828b9fd2d119ebe6eee851820358e9078cc8ce700474`
- Amended definition: `80cb39d93e2bff3fff3b4de80f85401c8deca1618122d100f7a574266bd0f589`

Check that the old definition agrees with the saved checkpoint and the
new definition agrees with the pulled roadmap. Retain any original guide
or other invocation overrides. Do not edit state or fingerprints.

```bash
grind resume --pr FIXTURE-06-B \
  --decomposition-file docs/roadmap/fixtures/decomposition-06-b.json \
  --conf .prflow/grind.toml --merge-mode auto && \
grind run --conf .prflow/grind.toml --merge-mode auto
```

The explicit decomposition resumes only FIXTURE-06-B; the subsequent
ordinary run continues to FIXTURE-06-C after its predecessor merges.
Admission is subject to the existing initial-PLAN policy: clean unpublished
planning worktree, no accepted plan or prior coding/review, known exited
worker, matching original definition, verified completed prefix, intact
blocker/journal evidence and available budgets. If admission was recorded
and interrupted, use ordinary `grind run` with the original options to
recover the pending refresh. A refusal requires investigation; never
reset, manually rebase, force a new PR Cycle or rewrite state pins.
