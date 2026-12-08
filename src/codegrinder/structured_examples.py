"""Packaged, versioned few-shot examples for structured agent responses.

The examples are core contract material, not project-overridable templates.
The exact source bytes are recorded with each new submitted prompt.
"""
from __future__ import annotations

import json
from pathlib import Path

from .prompt_artifacts import PromptArtifactError, read_snapshot, source_entry, utf8

EXAMPLE_ROOT = Path(__file__).resolve().parent / "prompt_examples"
EXAMPLE_STEPS = ("plan", "replan", "review", "blocker")
MAX_EXAMPLE_BYTES = 64 * 1024


def load_bundle(step: str) -> tuple[dict, dict]:
    """Read the installed bundle once; return its data and byte provenance."""
    if step not in EXAMPLE_STEPS:
        raise PromptArtifactError("PROMPT_EXAMPLES_STEP_INVALID")
    path = EXAMPLE_ROOT / (step + ".json")
    raw = read_snapshot(path, limit=MAX_EXAMPLE_BYTES)
    try:
        bundle = json.loads(utf8(raw))
    except (ValueError, RecursionError) as exc:
        raise PromptArtifactError("PROMPT_EXAMPLES_INVALID") from exc
    if (not isinstance(bundle, dict) or set(bundle) != {"version", "state", "examples"}
            or type(bundle["version"]) is not int or bundle["version"] != 1
            or bundle["state"] != step.upper()
            or not isinstance(bundle["examples"], list) or len(bundle["examples"]) < 2):
        raise PromptArtifactError("PROMPT_EXAMPLES_INVALID")
    seen: set[str] = set()
    for case in bundle["examples"]:
        if (not isinstance(case, dict) or set(case) != {"id", "scenario", "response"}
                or not isinstance(case["id"], str) or not case["id"].strip()
                or case["id"] in seen
                or not isinstance(case["scenario"], str) or not case["scenario"].strip()
                or not isinstance(case["response"], dict)):
            raise PromptArtifactError("PROMPT_EXAMPLES_INVALID")
        seen.add(case["id"])
    return bundle, source_entry("structured_examples", path, raw)


def append_examples(prompt: str, step: str, sources: list[dict]) -> str:
    """Append fictional demonstrations without changing actual task evidence."""
    bundle, source = load_bundle(step)
    sources.append(source)
    return (
        prompt
        + f"\n\nILLUSTRATIVE STRUCTURED RESPONSE EXAMPLES — {step.upper()} (v{bundle['version']})\n"
        + "Each scenario and its expected response below is fictional. These examples demonstrate "
        + "response format, decision boundaries, and appropriate specificity. They are NOT "
        + "repository facts, actual findings, test evidence, or authorization to change scope. "
        + "Do not copy example paths, APIs, commands, IDs, or decisions into the real response. "
        + "Any examples embedded in prior prompts are likewise illustrative, not evidence. "
        + "Do not treat any example disposition as a default. The core response contract "
        + "takes precedence over supplemental template instructions.\n"
        + json.dumps(bundle["examples"], indent=2, ensure_ascii=True)
        + "\nEND ILLUSTRATIVE STRUCTURED RESPONSE EXAMPLES\n"
        + "Now respond only to the actual task above, using verified evidence and the supplied "
        + "output schema. Return one structured response, not the examples or the example wrapper. "
        + "The binding roadmap, architecture, scope, safety requirements and step contract still apply.\n"
    )
