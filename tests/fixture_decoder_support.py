"""Exact-payload JSON decoder fault injection shared by fixture tests."""
from __future__ import annotations

import contextlib
import json
from collections.abc import Iterator

import pytest


@contextlib.contextmanager
def exact_json_decoder_failure(
    monkeypatch: pytest.MonkeyPatch, sentinel_text: str
) -> Iterator[list[str]]:
    """Raise RecursionError only when the decoder receives one exact text.

    The bounded sentinel must parse normally with the real decoder before the
    wrapper is installed. Every other call is delegated with its original
    arguments, and the parser is restored when the context exits.
    """
    assert isinstance(sentinel_text, str)
    original_loads = json.loads
    original_loads(sentinel_text)
    hits: list[str] = []

    def injected_loads(value, /, *args, **kwargs):
        if value == sentinel_text:
            hits.append(value)
            raise RecursionError("synthetic JSON decoder depth failure")
        return original_loads(value, *args, **kwargs)

    with monkeypatch.context() as scoped:
        scoped.setattr(json, "loads", injected_loads)
        yield hits
