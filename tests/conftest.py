"""Shared pytest configuration for the repository test suite."""
from __future__ import annotations

import os
from pathlib import Path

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

# Legacy deterministic unit modules predate durable attempt observations.
# They do not exercise the real Podman collector; keep their observation
# snapshots fast and deterministic while dedicated observation, collector and
# host-only modules use the real collector. Host gates always disable this.
_LEGACY_OBSERVATION_TESTS = frozenset({
    "test_adapters.py",
    "test_attempt_routing.py",
    "test_authentication.py",
    "test_authoring_guides.py",
    "test_base_reconciliation.py",
    "test_blocker_handler.py",
    "test_check_artifacts.py",
    "test_check_investigation.py",
    "test_cli.py",
    "test_codex_coding.py",
    "test_coding_diagnostics.py",
    "test_coding_recovery.py",
    "test_coding_reports.py",
    "test_coding_stream.py",
    "test_config.py",
    "test_controller_paths.py",
    "test_convergence.py",
    "test_coverage_checks.py",
    "test_diagnostic_state.py",
    "test_documentation_config.py",
    "test_engine.py",
    "test_explain.py",
    "test_fixture_child_diagnostics.py",
    "test_fixture_coding.py",
    "test_fixture_compose.py",
    "test_fixture_diagnostics.py",
    "test_fixture_e2e_report.py",
    "test_fixture_external.py",
    "test_fixture_lifecycle.py",
    "test_fixture_native_cli.py",
    "test_fixture_native_observation.py",
    "test_fixture_native_report.py",
    "test_fixture_podman.py",
    "test_fixture_protocol.py",
    "test_fixture_roadmap_decomposition.py",
    "test_fixture_runtime.py",
    "test_fixture_runtime_gate.py",
    "test_fixture_runtime_teardown.py",
    "test_fixture_selection.py",
    "test_fixture_standalone.py",
    "test_fixture_trust.py",
    "test_fixture_verify.py",
    "test_fixture_verify_e2e_helpers.py",
    "test_fixture_workflow_correlation.py",
    "test_fixture_workflow_recovery.py",
    "test_fixtures.py",
    "test_hosted_ci.py",
    "test_initialization.py",
    "test_merge_policy.py",
    "test_migration.py",
    "test_operator_resume.py",
    "test_podman_audit.py",
    "test_prompt_artifacts.py",
    "test_prompt_templates.py",
    "test_provider_backoff.py",
    "test_publication.py",
    "test_reconciled_verify.py",
    "test_recovery.py",
    "test_recovery_guidance.py",
    "test_resource_audit.py",
    "test_roadmap.py",
    "test_roadmap_amendment.py",
    "test_roadmap_append.py",
    "test_roadmap_decomposition.py",
    "test_roadmap_suspension.py",
    "test_run_logging.py",
    "test_sbom.py",
    "test_selection_override.py",
    "test_status_selection.py",
    "test_step_results.py",
    "test_structured_examples.py",
    "test_verify_runner.py",
    "test_workflow_simulated.py",
})
_HOST_GATE_ENV_VARS = (
    _RUNTIME_ENV, _NATIVE_CLI_ENV, _FIXTURE_VERIFY_E2E_ENV,
)


@pytest.fixture(autouse=True)
def _fast_legacy_observation_podman(request, monkeypatch):
    if any(os.environ.get(name) == "1" for name in _HOST_GATE_ENV_VARS):
        return
    if Path(str(request.path)).name not in _LEGACY_OBSERVATION_TESTS:
        return
    from codegrinder import attempt_observation, podman_audit

    real_collect = podman_audit.collect_podman_observation

    def fast_collect(linux_observation):
        return real_collect(
            linux_observation, executable_resolver=lambda _name: None,
        )

    monkeypatch.setattr(
        attempt_observation, "collect_podman_observation", fast_collect,
    )
