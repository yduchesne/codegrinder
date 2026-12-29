# Codegrinder agent instructions

These instructions apply to agents working anywhere in the Codegrinder
repository. Use the existing project documentation as the source of truth;
do not invent workflow behavior, state transitions, or recovery guarantees.

## Authoritative project references

- [Terminology](docs/TERMINOLOGY.md): canonical meanings of Codegrinder-specific
  terms, including Workflow, PR Cycle, Correction Cycle, and Step Attempt.
- [Architecture](docs/ARCHITECTURE.md): state machine, interfaces, execution
  outcomes, concurrency, and recovery behavior.
- [Sandbox architecture](docs/SANDBOX_ARCHITECTURE.md): normative design
  contract for sandbox development; not current functionality until implemented.
- [Fixture architecture](docs/FIXTURE_ARCHITECTURE.md): normative design and
  implementation boundaries for test-service requirements, providers, ownership,
  lifecycle and recovery. Do not enable fixture execution until qualification.
- [Roadmap assessment architecture](docs/ASSESSMENT_ARCHITECTURE.md): normative
  contract for prospective roadmap analysis, advisory proposals and initial
  PLAN complexity admission; not current functionality until implemented.
- [Roadmaps](docs/ROADMAP.md): authoritative roadmap organization, PR ID grammar, required fields, status annotations and selection semantics.
- [Configuration](docs/CONFIGURATION.md): supported CLI/configuration contract.
- [Diagnostics](docs/DIAGNOSTICS.md): explain CLI categories, detail levels and read-only inspection limits.
- [Getting started](docs/GETTING_STARTED.md): operator workflow.

## Root README

Keep the root `README.md` roadmap-agnostic. Describe what Codegrinder does,
how to use it and where to find general reference documentation. You can
explain how users write and run their own roadmaps. Keep Codegrinder's
project-specific PR IDs, milestones, progress reports, rollout plans and
details of when a feature was introduced in the relevant roadmap, design
document or release notes. Link to general guides from the README.

## Naming and capitalization conventions

Use the established convention for each interface. Do not mix case styles
just because two fields express related concepts:

| Interface | Canonical convention | Example |
| --- | --- | --- |
| Roadmap v2 metadata | lowercase kebab-case | `roadmap-revision`, `required-checks` |
| Roadmap Markdown section headings | human-readable Title Case | `### Allowed Paths` |
| `grind.toml` keys and Python state/JSON identifiers | lowercase snake_case | `max_attempts`, `step_attempt_counts` |
| TOML table names | lowercase dot-separated | `[steps.plan]` |
| CLI long options | lowercase kebab-case | `--roadmap`, `--force` |
| Stage identifiers, verdicts, status enums, error codes | UPPERCASE snake_case | `CODE_FIXUP`, `MAX_ATTEMPTS_REACHED` |

**Use `reasoning_effort` consistently** for model reasoning
configuration in `[steps.plan]`, `[steps.code]`, and
`[steps.review]`, in adapter identities, and in diagnostics. Keep
vendor-specific spellings such as Pi's `--thinking` and Codex's
`model_reasoning_effort` **inside the corresponding adapter**, not in
the user-facing TOML schema. Validate each adapter's supported values
independently; do not silently map unsupported values.

Do not reintroduce roadmap v1 Title-Case metadata (such as
`Max-Fixups`); format v2 uses `version: 2` and a strict lowercase
metadata schema. Per-agent limits belong in TOML as `max_attempts`,
not as `max-attempts` or roadmap metadata. Intentional breaking format
changes require versioned examples, strict validation, documented
migration, and preservation of existing durable workflow evidence.

## Roadmap identifiers and status safety

Use the shared PR identifier validator in pr_identifiers.py at every
roadmap ID boundary. Never infer or normalize logical IDs, permit case-only
collisions, accept Git-unsafe IDs or reuse the reserved forced-name suffix.
The Markdown lexer must not interpret literal fenced/commented headings
as structure. Keep grammar, diagnostics and regression tests synchronized.

Roadmap status is operator intent, not runtime state or proof of merge.
A held PR cannot be selected or forced; clearing the hold cannot reset
a runtime failure or budget. Only the parsed execution definition,
excluding status annotations, is used for compatibility on resume; raw
roadmap hashes remain provenance. A legacy checkpoint without the
definition pin must match the exact prior raw bytes before migration.
Never change state hashes or invent prior execution evidence to make a
modified definition resume. The documented completed-prefix future-check
admission may pin reviewed additive checks for untouched pending PRs
only after independently proving old snapshots and live merge evidence;
no active or historical contract may be changed by that mechanism.
An ordinary run can also append pending PRs after the same completed-prefix
proof. Preserve every prior definition and its position, validate all new
dependencies and record the new pins and revision with the append history.
The separate explicit initial PLAN qualification amendment is restricted
to reviewed additive checks/acceptance before approved planning, coding,
correction or publication; it reuses the pinned planning-base refresh.

## Host-only roadmap checks

An explicit `host-only: <command>` in a roadmap Checks list reserves the
gate for orchestrator VERIFY, without weakening mandatory acceptance.
Do not run such gates from a coding, planning, review or blocker sandbox.
Implement and inspect them, hand off with host gates pending, and use
retained independent VERIFY evidence for later decisions. Unmarked
checks retain the agent-owned completion requirement. Never grant new
host execution authority from an agent response, weaken an approval
policy, or claim an unexecuted check passed.

## Qualification-script migration and read-only agent ownership

The core prompts must describe the implemented check artifact and result
protocol consistently for PLAN, REPLAN, BLOCKER, CODE and CODE_FIXUP.
Specify migration of new or repaired in-scope repository-owned qualification
scripts to the orchestrator-provided `CODEGRINDER_CHECK_ARTIFACT_DIR` and
version-1 `result.json`. Preserve standalone operation, private sanitized
diagnostics, actual per-case results and the exact aggregate exit status.
Do not migrate unrelated legacy checks or expand scope. PLAN, REPLAN and
BLOCKER remain read-only and return structured responses; only CODE or
CODE_FIXUP may edit scripts and tests after independent READY planning.
Neither a handler's proposal nor a missing result is a negative or passing
verification verdict. Never run host-only checks from agents.
Core guidance must survive project supplemental prompt overrides and
must be frozen into newly submitted attempt prompts.

## Supplemental prompt header and ordering requirements

Resolve root, step/state and exact-basename precedence before parsing
selected template headers. Keep shadowed content unread. Sort the
selected templates stably by ascending integer `prompt-order` (default
zero), preserving existing lookup order for ties. Header comments and
processing instructions never enter the rendered body or undergo
variable substitution. Reject malformed selected headers without
fallback; count complete selected bytes and preserve their digests in
aggregation order. Runtime and read-only explain must share lookup and
ordering semantics. See [the header contract](docs/CONFIGURATION.md#optional-template-headers-and-aggregation-order).

## Per-attempt adapter routing requirements

Agent selection is defined only by a **one-based**, per-PR-Cycle
logical step attempt number. BLOCKER has its own attempt counter; if its
configuration table is absent, inherit the effective plan identity, limit
and route schedule without resetting any prior attempts. TOML overrides use
`[[steps.<step>.overrides]]` with `from_attempt`, **not**
unrestricted conditional expressions. Validate strictly increasing
thresholds and complete, adapter-specific configurations. The
highest qualifying threshold wins; every override must contain
a full adapter identity. Do not inherit a Pi provider when switching
to Codex or silently substitute a model.

Attempt admission must durably record selected adapter identity
**before execution**. A recovery or replay must use the admitted
attempt's recorded selection, not recalculate an adapter based on
current configuration. Tests must include escalation across a
Correction Cycle, one-based indexing, crash recovery, and both
supported coding adapters. Keep the
[configuration reference](docs/CONFIGURATION.md#attempt-routing-choose-an-agent-by-attempt-number)
and [terminology glossary](docs/TERMINOLOGY.md#agent-configuration-terms)
up to date whenever this behavior changes.

## Adapter-specific validation requirements

The public key is always `reasoning_effort`, but permitted
values are **adapter-specific**. The Codex adapter currently
accepts `low`, `medium`, `high`, `xhigh` and **forbids**
`provider`. The Pi adapter accepts `off`, `minimal`, `low`,
`medium`, `high`, `xhigh`, `max` and **requires** `provider`
in complete overrides. The spelling `extra-high` is invalid.

Configuration errors must identify the path, rejected value,
adapter/step, and supported alternatives or required fields.
Do not invent model-specific effort tables without authoritative
evidence: static adapter-level validation and live model-level
capability checks are different contracts. Update the
[configuration reference](docs/CONFIGURATION.md#adapter-specific-settings-and-accepted-values)
and its tests together when supported values change.

## When to update the terminology glossary

**Update `docs/TERMINOLOGY.md` whenever a change introduces, redefines, or
materially changes a term that has a specific meaning within Codegrinder
and is used (or deliberately established for reuse) consistently in multiple
places.** Keep the glossary and affected code, tests, logs, schemas, and
documentation aligned in the same change.

This is a **conceptual vocabulary rule, not a word-collection rule**.
Do **not** add an entry for every word used in the repository, ordinary
technical vocabulary with its standard meaning, a one-off phrase, a local
variable name, or an incidental description.

When deciding whether an entry is warranted, apply this test:

1. **Codegrinder-specific meaning:** Does the term refer to a defined
   project concept, or does Codegrinder assign an existing word a precise
   meaning that differs from or narrows its ordinary use?
2. **Consistent reuse:** Is that precise meaning used in more than one
   relevant context (such as implementation, public interface, tests, logs,
   configuration, or documentation), or is the change explicitly creating a
   shared term expected to be reused?
3. **Stable definition:** Can the meaning, scope, and distinction from
   neighboring concepts be stated unambiguously?

If **all three** conditions hold, add or revise the glossary entry. If they
do not, leave the glossary unchanged. Do not invent a formal definition
merely because a term appears once or might be useful someday.

For a qualifying term, specify its **definition and boundaries**, clarify
potentially confusing related terms, and reuse the established wording
consistently. Before coining a new term, check for an existing equivalent
in `docs/TERMINOLOGY.md` and prefer it where appropriate. If an established
term's meaning changes, update its existing entry rather than creating
an inconsistent synonym.

Examples of qualifying terms: **PR Cycle**, **Correction Cycle**, and
**Step Attempt**, because each identifies a specific, recurring unit of
Codegrinder orchestration. Examples that do not qualify merely by
appearing in text: **file**, **command**, **test**, or **terminal**, when
used in their ordinary senses.

Glossary updates document established concepts; they must **not** be used
to silently authorize changes to Codegrinder's state machine, schemas,
or operator safety contracts.

## Automatic blocker handling

Treat a valid blocked planner verdict as input to read-only investigation,
not a permission to bypass the original architecture, roadmap, scope or
mandatory checks. Preserve original blocked-planning and handler attempt
journals, exact submitted prompts and immutable decisions. Distinguish
MITIGATION_PROPOSED from OPERATOR_REQUIRED and from execution failure.
A handler never produces coding authority; only an independently validated
READY plan does. Operator deferrals remain stopped until explicit resume.
