"""Shared, non-secret native fixture probe contract.

A successful host readiness check is not evidence that the selected coding
CLI can reach the fixture. The probe must run the exact controlled command,
produce the expected marker/status result from a tool event and return the same
result to the final assistant message. Model prose alone never qualifies.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from ..interfaces import (
    FIXTURE_PROBE_COMMAND,
    FIXTURE_PROBE_MARKER_ENV,
    FIXTURE_PROBE_URL_ENV,
)


class FixtureProbeFailure(RuntimeError):
    """The native boundary did not provide the required probe evidence."""

    def __init__(self, code: str = "FIXTURE_QUALIFICATION_FAILED"):
        self.code = code
        super().__init__(code)


def probe_environment(
    base: Mapping[str, str] | None, marker: str, url: str
) -> dict[str, str]:
    """Copy the parent environment and add only the two non-secret probe values."""
    environment = dict(base) if base is not None else {}
    environment[FIXTURE_PROBE_MARKER_ENV] = marker
    environment[FIXTURE_PROBE_URL_ENV] = url
    return environment


def probe_prompt() -> str:
    return (
        "You are performing a bounded fixture connectivity probe. "
        f"Run this exact command once: {FIXTURE_PROBE_COMMAND}\n"
        "Do not change the command, URL, environment or sandbox policy. "
        "Do not use any credential. Then reply with the exact command output "
        "line beginning RESULT:. If the command fails, report the failure."
    )


def iter_strings(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for key, item in value.items():
            if isinstance(key, str):
                yield key
            yield from iter_strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from iter_strings(item)


def event_text(event: Any) -> str:
    return "\n".join(iter_strings(event))


def is_controlled_tool_event(event: Any) -> bool:
    """Require the controlled command, not just an arbitrary tool call."""
    text = event_text(event)
    return (
        FIXTURE_PROBE_MARKER_ENV in text
        and FIXTURE_PROBE_URL_ENV in text
        and "urllib.request.urlopen" in text
    )


def result_token(marker: str) -> str:
    return f"RESULT:{marker}:200"


def _is_assistant_message(event: Any) -> bool:
    if not isinstance(event, Mapping):
        return False
    kind = event.get("type")
    if kind == "message_end":
        message = event.get("message")
        return isinstance(message, Mapping) and message.get("role") == "assistant"
    item = event.get("item")
    return (kind == "item.completed" and isinstance(item, Mapping)
            and item.get("type") == "agent_message")


def tool_event_has_result(events: Iterable[Any], marker: str) -> bool:
    token = result_token(marker)
    items = list(events)
    if not any(is_controlled_tool_event(event) for event in items):
        return False
    for event in items:
        if _is_assistant_message(event):
            continue
        if token in event_text(event):
            return True
    return False


def final_message_has_result(message: str, marker: str) -> bool:
    return isinstance(message, str) and result_token(marker) in message
