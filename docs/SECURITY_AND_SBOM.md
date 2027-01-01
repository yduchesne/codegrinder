# Codegrinder quality, security, and SBOM policy

Codegrinder requires Python 3.14 and `uv`. Development tools are installed in
`uv`'s managed virtual environment. The same `.pre-commit-config.yaml` is invoked
locally and in CI; CI separately scans *all reachable Git history* with Gitleaks.

## Bootstrapping

1. Install Go **1.24.11 or newer** (needed to build the pinned Gitleaks hook).
2. Run `./install.sh` (installs `uv` if necessary, Python 3.14, project, and hooks).
3. Run `uv run --no-sync pre-commit run --all-files` before opening a PR.
4. Run `uv run --no-sync pytest` to enforce the **85% branch-aware coverage** floor.

The pre-commit checks are intentionally read-only with respect to tracked source.
They run even when a commit stages only a non-Python file. A failed check blocks
the commit; developers must resolve findings rather than bypass them.

| Gate | Scope | Failure policy |
| --- | --- | --- |
| Ruff | Package, tests, scripts | Any lint error fails |
| mypy | Package | Any type error fails |
| Bandit | Package and scripts | Medium+ severity **and** confidence fail |
| Semgrep | Package and scripts, committed local Python rules | Findings fail (no remote ruleset downloads) |
| Gitleaks | Staged changes locally; entire Git history in CI | Any detected secret fails |
| SBOM | Production dependencies from `uv.lock` | Locked export, generation, structural and strict schema validation required |
| pytest | Unit and mock-adapter integration tests | At least 85% statement+branch-aware coverage |

The CI full-history scan reads `security/.gitleaksignore`, which contains
only exact historical fingerprints for verified non-secret values.
The following cases have been reviewed.

- the synthetic redaction sentinel committed at
  `tests/test_fixture_lifecycle.py:41` in the frozen FIXTURE-02 candidate;
- the non-secret glossary phrase at `docs/TERMINOLOGY.md:294` in the frozen
  FIXTURE-03 candidate `aeedc46a8ad3e78fe0d93303de02f12be7f9ec86`, which the
  `generic-api-key` heuristic matched before the wording was clarified;
- the synthetic E2E boundary-redaction sentinel at
  `tests/test_fixture_e2e_report.py:1756` in the frozen FIXTURE-05 candidate
  `80dbe2c7d9c2374b6e4af590cc61adec9fea57f5`;
- the same synthetic E2E boundary-redaction sentinel carried by the merged
  FIXTURE-05 commit `6ac98f6f2df6e8ef07d89bf0e049d30022338cd5`;
- the synthetic redaction-test sentinel at
  `tests/test_fixture_standalone.py:63` in the frozen FIXTURE-05-B candidate
  `8a456365095d21ebecf12737dbd8700fb451d6d7`, which asserts that fixture
  diagnostics never disclose test-only values;
- the synthetic redaction-test sentinel at
  `tests/test_fixture_diagnostics.py:446` in the FIXTURE-06 candidate
  `48f741dc7c1ca060d4fbd9cb875f869b5c3a61bb`, which asserts that fixture
  diagnostics never disclose test-only values;
- the same reviewed synthetic redaction-test sentinel at
  `tests/test_fixture_standalone.py:65` in the merged FIXTURE-05-B commit
  `d00420cccb8359d21fb11da33094c283059594e9`.
- The private receipt redaction test in the merged FIXTURE-06 commit
  `9c61a4aab1e45b84667bc84c7b3164da1c2ec4a4` uses a synthetic value at
  `tests/test_fixture_diagnostics.py:573`.
- The full history includes FIXTURE-07-B commit
  `1e9b780bf3161354b682ef8993e7c127b1caeea3`. The test at
  `tests/test_fixture_runtime_gate.py:1413` injects synthetic assertion
  text and checks its absence from output and retained artifacts.
  The test at `tests/test_fixture_runtime_teardown.py:2636` supplies
  a fake create acknowledgement and checks that the error, aggregate
  and teardown evidence omit it. Both fingerprints apply only to the
  reported `generic-api-key` match at the named line in that commit.
- The FIXTURE-07-B squash merge
  `7f17dba14b63c509237a9b10770dc577a2c10dfd` preserved both synthetic
  values at the same file paths and line numbers. The two additional
  fingerprints cover only those `generic-api-key` matches in the merge.

None of these values is a credential. Each ignore entry is commit-, file-, line-,
rule- and fingerprint-specific; no wildcard, file-wide, rule-wide or
commit-wide exception is authorized. Any additional finding requires
diagnosis and a reviewed fix, not a broader allowlist.

## SBOM generation and validation

The `cyclonedx-bom` CLI does not directly ingest `uv.lock`. Instead, the SBOM
script exports the locked **runtime** dependency graph with:

```sh
uv export --locked --no-dev --no-emit-project --format requirements-txt --no-header --no-annotate
```

It passes that export directly to `cyclonedx-py requirements -` and supplies
`--pyproject pyproject.toml` to record Codegrinder as the root application.

```sh
uv run --no-sync python scripts/sbom.py generate --output .artifacts/sbom/codegrinder.cdx.json
uv run --no-sync python scripts/sbom.py validate --input .artifacts/sbom/codegrinder.cdx.json
```

`--output-reproducible` excludes generation-only randomness and timestamps.
Generation and validation fail closed if the lock is absent or out of date, the
external programs fail, the project root is omitted, or the CycloneDX 1.6 strict
JSON schema fails validation. Dev tools are excluded from the *runtime* BOM.
The output lives under ignored `.artifacts/` and is uploaded by CI as a retained
artifact. Developers should commit `uv.lock` (not the generated SBOM).

## GitHub Actions supply-chain protections

CI uses **full commit SHA pins** (with human-readable release-version
comments) for `actions/checkout`, `astral-sh/setup-uv`,
`actions/setup-go`, and `actions/upload-artifact`. The selected
releases run on **Node.js 24**, replacing older Node.js 20 actions and
avoiding known deprecation warnings from legacy Node.js APIs (including
`DEP0169` on the previous action set).

The checkout job uses `persist-credentials: false`, because no test,
build or scan step needs its GitHub token; top-level workflow permissions
are `contents: read`. `setup-uv` caching is explicitly disabled so
untrusted PR code cannot influence a shared dependency cache. Full-history
Gitleaks, pinned development dependencies, Bandit, Semgrep and the SBOM
gates remain enabled. The build still smoke-tests both distributions.

The separate [KVM integration job](CODING_HOST_CHECKS.md#how-ci-checks-the-probe-vm)
uses a disposable runner, an empty guest cache, no persisted checkout
credentials and no shared guest artifacts. It verifies unattended setup, authorization reuse and revocation. Keep the networked bootstrap
separate from the two offline test snapshots. Its diagnostics may include
fixed boot observations. Never emit the raw guest console or candidate
data into the job log.

Do not replace the pinned action SHAs with floating major tags in an
unreviewed change. Future dependency updates should validate each
publisher's release/tag against its exact commit ID and run the complete
quality/security job. GitHub-hosted runners must support Node.js 24
(the upstream action requirement is Actions Runner 2.327.1 or newer).

A Node.js deprecation warning is **not** by itself proof of a confirmed
vulnerability in Codegrinder. Investigate its producing action and
upgrade/pin supported upstream code; do not suppress the warning to
make CI appear clean.

## Fixture diagnostics and secret handling

`grind explain -c fixtures` is an offline, read-only diagnostic. It renders only
validated allowlisted declaration and lifecycle fields, never ambient
credential values, literal configuration values, source paths, handle internals,
namespace values, host ports, process identity, provider receipts, snapshots,
logs, prompts or raw error text. It does not read `fixtures/private`, construct
providers, probe services, acquire locks, write journal records or change state;
malformed or uncertain records produce sanitized issue counts/codes and a
manual reconciliation warning rather than raw payload disclosure. Internal
standalone status renders only validated purpose/phase/ownership/cleanup/error
and a bounded live enum, never raw provider output or credentials. Borrowed
`s3-bucket` use requires dedicated disposable endpoint credentials and a fresh
namespace; `probe-only` exports no workload values. Transient fixture
connection environments remain private to the admitted child and are never
persisted or rendered. These controls narrow disclosure and accidental effects;
they are not a substitute for host/network isolation, and the external Quervant
pilot has not been performed.

## Security boundaries

Pre-commit hooks can be bypassed locally (`--no-verify`), so GitHub CI must
always be required before merge. Repository administrators should configure
branch protection accordingly. Pre-commit scans are **not** a sandbox: the Pi
worker still needs process/filesystem isolation and limited secrets exposure.
A passing scanner does not prove software is free of vulnerabilities. Update
pinned security tooling and rules via a reviewed dependency-change PR.
