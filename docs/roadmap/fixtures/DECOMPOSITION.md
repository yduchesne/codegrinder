# Fixture roadmap decomposition: fixtures-r1 → fixtures-r2

> Historical fixtures-r1 → fixtures-r2 approval. The later host-gate baseline and
> fixtures-r2 → fixtures-r3 admission split are documented in
> [DECOMPOSITION-06-B.md](DECOMPOSITION-06-B.md). The approval below is unchanged.

## Decision and boundaries

The initial FIXTURE-03 PLAN and its BLOCKER handler stopped before coding
because reviewed Compose input, borrowed-service isolation, owned Podman
lifecycle/recovery and real-runtime qualification were not a single
independently reviewable contract. This is the operator-owned roadmap
revision; no implementation PR may amend it or the architecture to make
its own acceptance easier.

FIXTURE-01 and FIXTURE-02 are preserved without any semantic change.
FIXTURE-02 is now annotated DONE, subject to ordinary verified merge
reconciliation (its implementation was merged as GitHub PR #20).
The original immutable text is [ROADMAP.fixtures-r1.md](ROADMAP.fixtures-r1.md).
The immutable [ROADMAP.fixtures-r2.md](ROADMAP.fixtures-r2.md) records the
exact target of this historical approval. The executable [ROADMAP.md](ROADMAP.md)
retains its original path, base branch, merge mode, timeout and hosted quality
check. Subsequent authorized future-check amendments do not rewrite this
approval or change its fixtures-r2 revision. All original PR identifiers remain in order; inserted
parts form a single dependency chain. The normative
[fixture architecture](../../FIXTURE_ARCHITECTURE.md) fixes the decisions
that blocked planning. Implementation remains unavailable to public
fixture-enabled workflows until FIXTURE-06-B qualifies the complete path.

## Transfer and independently reviewable increments

| Original PR | Revised sequence | Completion boundary |
| --- | --- | --- |
| FIXTURE-03 | FIXTURE-03, 03-B, 03-C, 03-D, 03-E | Trusted input and external isolation; protocol/borrowed provider; restricted Compose compiler; owned rootless runtime + mandatory gate; real crash/ownership qualification |
| FIXTURE-04 | FIXTURE-04, 04-B, 04-C | Actual native coding boundary; fresh independent VERIFY; cross-stage recovery |
| FIXTURE-05 | FIXTURE-05, 05-B | Additive selection/persistence and compatible amendments; standalone CLI |
| FIXTURE-06 | FIXTURE-06, 06-B | Redacted diagnostics/docs; end-to-end qualification and admission |

All 14 original acceptance items of the unfinished suffix are mapped
individually in [decomposition.json](decomposition.json), using the
one-based list indices from the old and revised roadmaps. The manifest
binds the exact parsed definitions. The transfer is an operator decision,
not automatic semantic equivalence inferred by Codegrinder. Each
subdivision preserves its inherited scope constraints. No future
implementation or runtime qualification is claimed by this documentation
change.

The existing sync, pre-commit, pytest/coverage and diff checks remain in
every implementation PR. The one new check `bash scripts/test-fixtures.sh`
from the old FIXTURE-03 is deferred to FIXTURE-03-D because it has not
yet been implemented. The D increment must introduce it as a mandatory
local AND hosted gate; it remains mandatory through FIXTURE-06-B, including
all recovery, adapter, CLI and diagnostic increments. A missing or skipped
real-runtime check is never a successful qualification. The preceding
increments explicitly qualify their restricted scopes with deterministic
tests and must not claim actual runtime completion.

## Resolve the existing stopped workflow

PR #26 supplies Codegrinder's initial-PLAN decomposition admission.
After this operator-owned revision merges, from the original Codegrinder
checkout on main, upgrade and pull the approved amendment:

```bash
uv tool install --upgrade --force 'git+https://github.com/yduchesne/codegrinder.git@main'
git pull --ff-only origin main
```

Inspect using the same guide and configuration as the stopped workflow:

```bash
grind explain -c state -d --guide ~/codegrinder-original-guide.md
grind explain -c roadmap -d --guide ~/codegrinder-original-guide.md
```

The manifest expects the old semantic definition `9a205c982b6af894b7ad609dd9a4d86543b93d3afeb6b0604df4148ea9e5dfa7`
and the new semantic definition `3577cbbdd98075513071d92ae211ebfd56651c1f47e553149ab49ad45a5f58b3`.
Verify these against the checkpoint and current roadmap before approving.
Do not change the saved hashes. Retain any original overrides to both commands.
The existing packaged-guide change is unrelated to this revision: continue
to use the exact original authoring guide content.

Authorize the decomposition and continue the **entire** fixture roadmap
(the first command resumes only the selected PR, so chain ordinary run):

```bash
grind resume --pr FIXTURE-03 \
  --decomposition-file docs/roadmap/fixtures/decomposition.json \
  --guide ~/codegrinder-original-guide.md && \
grind run --guide ~/codegrinder-original-guide.md
```

The manifest is the structured operator approval, so no separate
correction.md is needed. The prior PLAN/BLOCKER history, attempt counts,
original worktree and roadmap snapshots remain evidence. The runner must
prove the original stopped initial PLAN is unpublished and clean, the
completed prefix is merged, the amended roadmap matches the reviewed base
commit, and a safe fast-forward to that pinned commit is possible.
If admission has already been recorded and execution is interrupted,
ordinary `grind run` with the original options reconciles the pending
refresh. Never reset, rebase, delete the state, force a new PR Cycle or
manually alter fingerprints. Any unresolved evidence conflict must be
resolved rather than bypassed.

The sandbox S07/S08 integration prerequisite now refers to FIXTURE-06-B;
FIXTURE-06 alone is diagnostics, not proof of completed native runtime
qualification.
