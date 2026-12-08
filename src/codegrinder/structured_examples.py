"""Packaged input/output demonstrations of the core structured step contracts."""
from __future__ import annotations

import json
from pathlib import Path

from .prompt_artifacts import PromptArtifactError, read_snapshot, source_entry, utf8

EXAMPLES_ROOT = Path(__file__).resolve().parent / "prompt_examples"
MAX_EXAMPLE_BYTES = 64 * 1024
EXAMPLE_FILES = {
    "PLAN": "plan.json",
    "REPLAN": "replan.json",
    "REVIEW": "review.json",
    "BLOCKER": "blocker.json",
}
_HEADER = (
    "CORE STRUCTURED RESPONSE EXAMPLES (illustrative, not current PR evidence)\n"
    "These fictional input/output demonstrations teach the response contract and "
    "decision boundary. They do not supply facts, repository paths, commands, "
    "findings, acceptance criteria or authorization for the actual PR. "
    "Use the actual repository, requirements, evidence, guide and mandatory checks. "
    "Return exactly one response matching the supplied production schema; do not "
    "copy an example verbatim, return the example envelope, or treat example "
    "dispositions as a default. The core response contract takes precedence over "
    "supplemental template instructions."
)


def load_examples(state: str, *, sources: list[dict] | None = None) -> list[dict]:
    """Load the installed package's versioned examples, not project overrides."""
    if state not in EXAMPLE_FILES:
        raise PromptArtifactError("PROMPT_EXAMPLES_UNKNOWN_STATE")
    path = EXAMPLES_ROOT / EXAMPLE_FILES[state]
    raw = read_snapshot(path, limit=MAX_EXAMPLE_BYTES)
    try:
        document = json.loads(utf8(raw))
    except (ValueError, RecursionError) as exc:
        raise PromptArtifactError("PROMPT_EXAMPLES_INVALID") from exc
    if (not isinstance(document, dict) or set(document) != {"version", "state", "examples"}
            or type(document["version"]) is not int or document["version"] != 1
            or document["state"] != state or not isinstance(document["examples"], list)
            or len(document["examples"]) < 2):
        raise PromptArtifactError("PROMPT_EXAMPLES_INVALID")
    examples = document["examples"]
    seen = set()
    for example in examples:
        if (not isinstance(example, dict) or set(example) != {"id", "input", "response"}
                or not isinstance(example["id"], str) or not example["id"].strip()
                or example["id"] in seen or not isinstance(example["input"], str)
                or not example["input"].strip() or not isinstance(example["response"], dict)):
            raise PromptArtifactError("PROMPT_EXAMPLES_INVALID")
        seen.add(example["id"])
    if sources is not None:
        sources.append(source_entry("structured_examples", path, raw))
    return examples


def append_examples(original: str, *, state: str, sources: list[dict] | None = None) -> str:
    """Append core few-shot guidance before ordinary supplemental prompt lookup."""
    if state not in EXAMPLE_FILES:
        return original
    examples = load_examples(state, sources=sources)
    parts = [original, _HEADER]
    for number, example in enumerate(examples, 1):
        parts.append(
            f"Example {number}: {example['id']}\n"
            f"Illustrative input: {example['input']}\n"
            "Expected structured response:\n"
            + json.dumps(example["response"], indent=2, ensure_ascii=True)
        )
    parts.append("END CORE EXAMPLES. Respond to the actual PR and actual evidence, not the examples.")
    return "\n\n".join(parts)
