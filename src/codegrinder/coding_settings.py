"""Immutable coding operational settings, independent of adapter identity."""
from __future__ import annotations

from dataclasses import dataclass, field


DEFAULT_CODING_TIMEOUT_SECONDS = 14400


@dataclass(frozen=True)
class BackoffSettings:
    enabled: bool = True
    initial_delay_seconds: int = 15
    multiplier: float = 2.0
    max_delay_seconds: int = 300
    max_elapsed_seconds: int = 3600
    jitter: bool = True

    def __post_init__(self) -> None:
        if type(self.enabled) is not bool or type(self.jitter) is not bool:
            raise ValueError("BACKOFF_SETTINGS_INVALID: enabled and jitter must be booleans")
        if (any(type(n) is not int for n in (self.initial_delay_seconds, self.max_delay_seconds,
                                             self.max_elapsed_seconds))
                or not 1 <= self.initial_delay_seconds <= self.max_delay_seconds <= self.max_elapsed_seconds <= 86400
                or type(self.multiplier) not in (float, int)
                or not 1.0 < self.multiplier <= 10.0):
            raise ValueError("BACKOFF_SETTINGS_INVALID: require 1 <= initial <= max_delay <= max_elapsed <= 86400 "
                             "and 1 < multiplier <= 10")


@dataclass(frozen=True)
class CodingSettings:
    backoff: BackoffSettings = field(default_factory=BackoffSettings)
    timeout_seconds: int = DEFAULT_CODING_TIMEOUT_SECONDS

    def __post_init__(self) -> None:
        if type(self.timeout_seconds) is not int or not 1 <= self.timeout_seconds <= 86400:
            raise ValueError("steps.code.timeout_seconds must be an integer 1..86400")


@dataclass(frozen=True)
class PreflightSettings:
    """Bounded read-only probe policy, independent of agent execution."""

    timeout_seconds: int = 90
    backoff: BackoffSettings | None = None

    def __post_init__(self) -> None:
        if type(self.timeout_seconds) is not int or not 1 <= self.timeout_seconds <= 86400:
            raise ValueError("workflow.preflight.timeout_seconds must be an integer 1..86400")
        if self.backoff is not None and not isinstance(self.backoff, BackoffSettings):
            raise ValueError("workflow.preflight.backoff must be BackoffSettings")

    def policy(self, coding: BackoffSettings) -> BackoffSettings:
        # Preserve the existing coding backoff policy unless explicitly overridden.
        return self.backoff if self.backoff is not None else coding
