"""Borrowed external fixture provider with authenticated readiness (FIXTURE-03-B).

The provider never creates, starts, stops or deletes service resources. It
accepts only manager-validated v2 EXTERNAL identity, consumes the transient
operation snapshot supplied on the context, performs bounded probes and
returns the exact declared workload exports.
"""
from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from types import MappingProxyType

from .fixture_lifecycle import FixtureLifecycleError
from .fixture_probes import (
    FixtureProbeError,
    parse_endpoint,
    probe_health,
    probe_s3_head_absent,
    probe_s3_list,
)
from .fixture_provider import (
    FixtureConnection,
    FixtureContext,
    FixtureHandle,
    FixtureOwnership,
    FixtureResolvedInputs,
    FixtureSpec,
    FixtureStatus,
)

_NAMESPACE_PREFIX = "cg-"


def _fail(code: str = "FIXTURE_READINESS_FAILED") -> FixtureLifecycleError:
    return FixtureLifecycleError(code)


class ExternalFixtureProvider:
    """Borrowed-service provider; readiness only, never administration."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic):
        self._clock = clock

    def validate(self, spec: FixtureSpec) -> None:
        if not isinstance(spec, FixtureSpec) or spec.provider != "external":
            raise _fail("FIXTURE_SPEC_INVALID")
        if spec.isolation is None:
            raise _fail("FIXTURE_CONFIG_INVALID")
        if spec.isolation.mode not in ("s3-bucket", "probe-only"):
            raise _fail("FIXTURE_CONFIG_INVALID")
        if spec.isolation.mode == "s3-bucket" and spec.readiness.get("type") != "s3":
            raise _fail("FIXTURE_CONFIG_INVALID")
        if spec.isolation.mode == "probe-only" and spec.exports:
            raise _fail("FIXTURE_CONFIG_INVALID")

    @staticmethod
    def _check_identity(spec: FixtureSpec, context: FixtureContext) -> None:
        if context.ownership is not FixtureOwnership.EXTERNAL:
            raise _fail("FIXTURE_OWNERSHIP_INVALID")
        if context.purpose not in ("WORKFLOW", "STANDALONE_CHECK"):
            raise _fail("FIXTURE_OWNERSHIP_INVALID")
        if spec.isolation is None:
            raise _fail("FIXTURE_CONFIG_INVALID")
        if spec.isolation.mode == "s3-bucket":
            namespace = context.namespace
            if (
                not isinstance(namespace, str)
                or not namespace.startswith(_NAMESPACE_PREFIX)
                or len(namespace) != len(_NAMESPACE_PREFIX) + 32
            ):
                raise _fail("FIXTURE_IDENTITY_MISMATCH")

    def provision(self, spec: FixtureSpec, context: FixtureContext) -> FixtureHandle:
        self.validate(spec)
        self._check_identity(spec, context)
        if not isinstance(context.instance_id, str) or not context.instance_id:
            raise _fail("FIXTURE_IDENTITY_MISMATCH")
        view = context.resolved_inputs
        if view is not None:
            self._check_view(spec, context, view)
        return FixtureHandle(
            spec.fixture_id,
            spec.provider,
            context.instance_id,
            FixtureOwnership.EXTERNAL,
            (),
        )

    @staticmethod
    def _check_view(
        spec: FixtureSpec, context: FixtureContext, view: FixtureResolvedInputs
    ) -> None:
        if not isinstance(view, FixtureResolvedInputs):
            raise _fail("FIXTURE_CONFIG_INVALID")
        readiness = view.readiness
        exports = view.exports
        if not isinstance(readiness, Mapping) or not isinstance(exports, Mapping):
            raise _fail("FIXTURE_CONFIG_INVALID")
        if set(exports) != set(spec.exports):
            raise _fail("FIXTURE_EXPORT_MISMATCH")
        if any(type(value) is not str or not value for value in exports.values()):
            raise _fail("FIXTURE_EXPORT_MISMATCH")
        if spec.isolation is not None and spec.isolation.mode == "s3-bucket":
            export = spec.isolation.namespace_export
            if not isinstance(export, str) or exports.get(export) != context.namespace:
                raise _fail("FIXTURE_PROVISION_FAILED")

    def await_ready(
        self, handle: FixtureHandle, context: FixtureContext
    ) -> FixtureConnection:
        # The provider receives no spec here, so identity checks use the handle
        # and the manager-resolved transient view. The manager separately
        # validates the full spec before and after this callback.
        if (
            type(handle) is not FixtureHandle
            or handle.provider != "external"
            or handle.ownership is not FixtureOwnership.EXTERNAL
            or handle.instance_id != context.instance_id
            or handle.resource_ids != ()
        ):
            raise _fail("FIXTURE_IDENTITY_MISMATCH")
        if context.ownership is not FixtureOwnership.EXTERNAL:
            raise _fail("FIXTURE_OWNERSHIP_INVALID")
        if context.purpose not in ("WORKFLOW", "STANDALONE_CHECK"):
            raise _fail("FIXTURE_OWNERSHIP_INVALID")
        view = context.resolved_inputs
        if not isinstance(view, FixtureResolvedInputs):
            raise _fail("FIXTURE_CONFIG_INVALID")
        readiness = view.readiness
        exports = view.exports
        if not isinstance(readiness, Mapping) or not isinstance(exports, Mapping):
            raise _fail("FIXTURE_CONFIG_INVALID")
        if any(type(value) is not str or not value for value in exports.values()):
            raise _fail("FIXTURE_EXPORT_MISMATCH")
        kind = readiness.get("type")
        endpoint = readiness.get("endpoint")
        health_path = readiness.get("health_path", "/")
        if type(endpoint) is not str or not endpoint:
            raise _fail("FIXTURE_CONFIG_INVALID")
        try:
            parse_endpoint(endpoint)
        except FixtureProbeError:
            raise _fail("FIXTURE_CONFIG_INVALID") from None
        deadline = context.startup_deadline
        if deadline is None:
            deadline = self._clock() + context.timeout_seconds
        try:
            if kind == "http":
                probe_health(
                    endpoint, health_path, deadline=deadline, clock=self._clock
                )
            elif kind == "s3":
                if "health_path" in readiness:
                    probe_health(
                        endpoint, health_path, deadline=deadline, clock=self._clock
                    )
                region = readiness.get("region")
                access_key = readiness.get("access_key")
                secret_key = readiness.get("secret_key")
                if not all(
                    type(value) is str and value
                    for value in (region, access_key, secret_key)
                ):
                    raise _fail("FIXTURE_CONFIG_INVALID")
                namespace = context.namespace
                probe_s3_list(
                    endpoint,
                    region,
                    access_key,
                    secret_key,
                    forbidden=namespace,
                    deadline=deadline,
                    clock=self._clock,
                )
                if namespace is not None:
                    probe_s3_head_absent(
                        endpoint,
                        region,
                        access_key,
                        secret_key,
                        namespace,
                        deadline=deadline,
                        clock=self._clock,
                    )
            else:
                raise _fail("FIXTURE_CONFIG_INVALID")
        except FixtureProbeError as exc:
            raise _fail(exc.code) from None
        if namespace := context.namespace:
            if namespace not in exports.values():
                raise _fail("FIXTURE_EXPORT_MISMATCH")
        copied = {name: value for name, value in exports.items()}
        return FixtureConnection(MappingProxyType(copied))

    def inspect(self, spec: FixtureSpec, context: FixtureContext) -> FixtureStatus:
        # Reachability is not ownership, and inspection must not re-read
        # ambient input or contact the borrowed service.
        return FixtureStatus.UNKNOWN

    def destroy(self, spec: FixtureSpec, context: FixtureContext) -> None:
        raise _fail("FIXTURE_OWNERSHIP_INVALID")
