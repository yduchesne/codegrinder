"""Configuration and deterministic scheduling checks for provider backoff."""
from __future__ import annotations

from dataclasses import asdict

import pytest

from codegrinder.coding_settings import BackoffSettings
from codegrinder.config import ConfigurationError, load_config
from codegrinder.provider_backoff import delay_seconds, supports
from codegrinder.adapters.pi import PiAdapter
from codegrinder.adapters.codex_coding import CodexCodingAdapter


def test_default_policy_and_saturating_delays(tmp_path):
    policy = load_config(cwd=tmp_path).coding_settings.backoff
    assert asdict(policy) == {
        "enabled": True, "initial_delay_seconds": 15, "multiplier": 2.0,
        "max_delay_seconds": 300, "max_elapsed_seconds": 3600, "jitter": True,
    }
    exact = BackoffSettings(jitter=False)
    assert [delay_seconds(exact, n) for n in range(9)] == [15, 30, 60, 120, 240, 300, 300, 300, 300]
    assert delay_seconds(exact, 10**12) == 300
    for n in range(9):
        upper = delay_seconds(exact, n)
        assert upper / 2 <= delay_seconds(policy, n) <= upper
    assert supports(PiAdapter())
    assert not supports(CodexCodingAdapter())
    assert not supports(object())


def test_optional_config_is_not_part_of_adapter_identity(tmp_path):
    path = tmp_path / "grind.toml"
    old = load_config(cwd=tmp_path)
    path.write_text("[steps.code.backoff]\nenabled = false\nmax_elapsed_seconds = 7200\n")
    config = load_config(cwd=tmp_path)
    assert not config.coding_settings.backoff.enabled
    assert config.coding_settings.backoff.max_elapsed_seconds == 7200
    assert config.code == old.code
    assert config.attempt_routes == old.attempt_routes
    assert config.attempt_limits == old.attempt_limits


@pytest.mark.parametrize("text", [
    "[steps.code.backoff]\nenabled = 1",
    "[steps.code.backoff]\njitter = 1",
    "[steps.code.backoff]\ninitial_delay_seconds = 0",
    "[steps.code.backoff]\nmax_delay_seconds = 1",
    "[steps.code.backoff]\nmax_elapsed_seconds = 1",
    "[steps.code.backoff]\nmultiplier = 1.0",
    "[steps.code.backoff]\nmultiplier = nan",
    "[steps.code.backoff]\nmultiplier = inf",
    "[steps.code.backoff]\nunknown = 1",
    "[steps.code]\nbackoff = true",
    "[steps.plan.backoff]\nenabled = true",
])
def test_invalid_policy_fails_closed(tmp_path, text):
    (tmp_path / "grind.toml").write_text(text)
    with pytest.raises(ConfigurationError):
        load_config(cwd=tmp_path)


def test_preflight_policy_defaults_inherit_and_explicit_override(tmp_path):
    path = tmp_path / "grind.toml"
    path.write_text("[steps.code.backoff]\nenabled = false\n")
    config = load_config(cwd=tmp_path)
    assert config.preflight_settings.timeout_seconds == 90
    assert not config.preflight_settings.policy(config.coding_settings.backoff).enabled
    path.write_text(path.read_text() + "\n[workflow.preflight]\ntimeout_seconds = 240\n"
                    "[workflow.preflight.backoff]\nmax_elapsed_seconds = 7200\n")
    updated = load_config(cwd=tmp_path)
    assert updated.preflight_settings.timeout_seconds == 240
    assert updated.preflight_settings.policy(updated.coding_settings.backoff).enabled
    assert updated.preflight_settings.policy(updated.coding_settings.backoff).max_elapsed_seconds == 7200
    assert updated.coding_settings == config.coding_settings
    assert updated.attempt_routes == config.attempt_routes
    assert updated.definition_sha256 != config.definition_sha256


@pytest.mark.parametrize("text", [
    "[workflow.preflight]\ntimeout_seconds = 0",
    "[workflow.preflight]\ntimeout_seconds = 86401",
    "[workflow.preflight]\ntimeout_seconds = true",
    "[workflow.preflight]\nbackoff = false",
    "[workflow.preflight]\nunknown = 1",
    "[workflow.preflight.backoff]\ninitial_delay_seconds = 0",
    "[workflow.preflight.backoff]\nunknown = true",
])
def test_invalid_preflight_policy(tmp_path, text):
    (tmp_path / "grind.toml").write_text(text)
    with pytest.raises(ConfigurationError, match="workflow.preflight"):
        load_config(cwd=tmp_path)
