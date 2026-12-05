# Codegrinder agent instructions

These instructions apply to agents working anywhere in the Codegrinder
repository. Use the existing project documentation as the source of truth;
do not invent workflow behavior, state transitions, or recovery guarantees.

## Authoritative project references

- [Terminology](docs/TERMINOLOGY.md): canonical meanings of Codegrinder-specific
  terms, including Workflow, PR Cycle, Correction Cycle, and Step Attempt.
- [Architecture](docs/ARCHITECTURE.md): state machine, interfaces, execution
  outcomes, concurrency, and recovery behavior.
- [Configuration](docs/CONFIGURATION.md): supported CLI/configuration contract.
- [Getting started](docs/GETTING_STARTED.md): operator workflow.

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
