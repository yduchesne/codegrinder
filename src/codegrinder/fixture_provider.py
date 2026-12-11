"""Provider-neutral fixture lifecycle contracts; concrete providers follow FIXTURE-01."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Protocol, runtime_checkable

from .fixture_source import TrustedSourceSelection
from .fixture_spec import FixtureSpec


class FixtureOwnership(StrEnum):
    ATTEMPT = "ATTEMPT"
    OPERATOR = "OPERATOR"
    EXTERNAL = "EXTERNAL"


class FixtureStatus(StrEnum):
    ABSENT = "ABSENT"
    PROVISIONING = "PROVISIONING"
    READY = "READY"
    FAILED = "FAILED"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True)
class FixtureResolvedInputs:
    """Transient operation inputs resolved from one ambient snapshot.

    These mappings may contain credentials and are deliberately non-repr,
    non-comparable and never journaled. They are attached to a provider
    context only for the live preparation call that captured them.
    """

    readiness: Mapping[str, str] = field(repr=False)
    exports: Mapping[str, str] = field(repr=False)

    def __repr__(self) -> str:
        return "FixtureResolvedInputs(<redacted>)"


@dataclass(frozen=True)
class FixtureContext:
    """Manager-allocated identity recorded before provisioning.

    trusted_root is the approved source of infrastructure definitions,
    not the candidate's writable worktree. Providers must use the exact
    instance_id to discover only resources owned by this intent.
    """

    instance_id: str
    ownership: FixtureOwnership
    trusted_root: Path
    private_directory: Path
    timeout_seconds: int
    # FIXTURE-03 v2 evidence. Legacy v1 contexts keep the original fields and
    # meaning; concrete providers consume only manager-validated pins.
    purpose: str = "WORKFLOW"
    selection: TrustedSourceSelection | None = None
    source_pin: Mapping[str, object] | None = None
    snapshot: Mapping[str, object] | None = None
    topology: Mapping[str, object] | None = None
    topology_digest: str | None = None
    binding: Mapping[str, object] | None = None
    binding_digest: str | None = None
    namespace: str | None = None
    # Live-operation-only resolved ambient/readiness/export values. A journal
    # reconstruction must leave this absent rather than re-reading ambient
    # input or recreating a connection.
    resolved_inputs: FixtureResolvedInputs | None = field(
        default=None, repr=False, compare=False
    )
    # Secret-free declaration pinned from the validated, durable v2 spec. Owned
    # providers compare each receipt and supplied spec against this independent
    # pin before readiness or destructive authority. Live-only; never journaled.
    owned_readiness: Mapping[str, object] | None = field(
        default=None, repr=False, compare=False
    )
    owned_exports: Mapping[str, object] | None = field(
        default=None, repr=False, compare=False
    )
    # Absolute manager startup deadline shared by every concrete preparation
    # stage. This is live-operation state only and is never journaled.
    startup_deadline: float | None = field(default=None, repr=False, compare=False)

    @property
    def resolved(self) -> FixtureResolvedInputs | None:
        """Compatibility alias for the transient resolved view."""
        return self.resolved_inputs


@dataclass(frozen=True)
class FixtureHandle:
    """Opaque provider resource identity; never contains environment values.

    The manager persists the intent and resource identity, not secret
    material. A provider must be able to inspect/reconcile its intent even
    if a crash occurred before this handle could be persisted.
    """

    fixture_id: str
    provider: str
    instance_id: str
    ownership: FixtureOwnership
    resource_ids: tuple[str, ...]


@dataclass(frozen=True)
class FixtureConnection:
    """Transient workload inputs. Do not serialize, log, or render in prompts."""

    environment: Mapping[str, str] = field(repr=False)


@runtime_checkable
class FixtureProvider(Protocol):
    """Provider-specific settings and lifecycle, independent of agent adapters.

    Operations must be bounded, fail closed on uncertain ownership, and
    be safely reconcilable by context after partial completion. External
    providers never administer or destroy external services.
    """

    def validate(self, spec: FixtureSpec) -> None: ...

    def provision(self, spec: FixtureSpec, context: FixtureContext) -> FixtureHandle: ...

    def await_ready(self, handle: FixtureHandle, context: FixtureContext) -> FixtureConnection: ...

    def inspect(self, spec: FixtureSpec, context: FixtureContext) -> FixtureStatus: ...

    def destroy(self, spec: FixtureSpec, context: FixtureContext) -> None: ...
