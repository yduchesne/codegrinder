"""Shared pytest configuration for the repository test suite."""
from __future__ import annotations

import os

import pytest

_RUNTIME_ENV = "CODEGRINDER_FIXTURE_RUNTIME"


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "fixture_runtime: requires a real rootless Podman runtime and the pinned RustFS image",
    )


def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    # The real-runtime cases are a mandatory, separately gated check. The
    # ordinary unit suite must stay runnable without a container runtime, but
    # scripts/test-fixtures.sh sets this variable and rejects any skip.
    if os.environ.get(_RUNTIME_ENV) == "1":
        return
    skip = pytest.mark.skip(
        reason="real fixture runtime gate runs through scripts/test-fixtures.sh"
    )
    for item in items:
        if item.get_closest_marker("fixture_runtime") is not None:
            item.add_marker(skip)
