"""Shared pytest configuration for the repository test suite."""
from __future__ import annotations

import os

import pytest

_RUNTIME_ENV = "CODEGRINDER_FIXTURE_RUNTIME"
_NATIVE_CLI_ENV = "CODEGRINDER_NATIVE_CLI"
_FIXTURE_VERIFY_E2E_ENV = "CODEGRINDER_FIXTURE_VERIFY_E2E"


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "fixture_runtime: requires a real rootless Podman runtime and the pinned RustFS image",
    )
    config.addinivalue_line(
        "markers",
        "native_fixture_cli: requires authenticated installed Codex and Pi CLIs and the fixture runtime",
    )
    config.addinivalue_line(
        "markers",
        "fixture_verify_e2e: requires rootless Podman, the pinned RustFS image and the fixture-aware VERIFY integration",
    )


def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    # The real-runtime cases are a mandatory, separately gated check. The
    # ordinary unit suite must stay runnable without a container runtime, but
    # scripts/test-fixtures.sh sets this variable and rejects any skip.
    runtime_enabled = os.environ.get(_RUNTIME_ENV) == "1"
    native_cli_enabled = os.environ.get(_NATIVE_CLI_ENV) == "1"
    fixture_verify_e2e_enabled = os.environ.get(_FIXTURE_VERIFY_E2E_ENV) == "1"
    runtime_skip = pytest.mark.skip(
        reason="real fixture runtime gate runs through scripts/test-fixtures.sh"
    )
    native_skip = pytest.mark.skip(
        reason="actual native CLI gate runs through scripts/qualify-native-coding-fixtures.sh"
    )
    fixture_verify_e2e_skip = pytest.mark.skip(
        reason="fixture-aware VERIFY end-to-end gate runs through scripts/qualify-fixtures-e2e.sh"
    )
    for item in items:
        if not runtime_enabled and item.get_closest_marker("fixture_runtime") is not None:
            item.add_marker(runtime_skip)
        if not native_cli_enabled and item.get_closest_marker("native_fixture_cli") is not None:
            item.add_marker(native_skip)
        if (not fixture_verify_e2e_enabled
                and item.get_closest_marker("fixture_verify_e2e") is not None):
            item.add_marker(fixture_verify_e2e_skip)
