"""Internal native-coding fixture seam.

This module contains no CLI bypass or environment-variable activation. Its
explicitly constructed dependencies are used by the fixed production assembly
and internal callers to:

* select an immutable trusted base commit with read-only Git plumbing;
* reject unsafe or colliding export names *before* provider effects;
* derive the validated consumer-facing health endpoint for a fixture;
* build the detached child environment for one coding launch; and
* decide whether a safely cleaned pre-admission failure may be retried.

Credential values never leave this module's returned mappings. Nothing here is
serialized, logged, rendered into a prompt or passed on a process command line.
"""
from __future__ import annotations

import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import check_artifacts
from .fixture_lifecycle import (
    FixtureLifecycleError,
    FixtureManager,
    FixturePreparationError,
    FixturePhase,
)
from .fixture_provider import FixtureConnection
from .fixture_source import (
    FixtureSourceError,
    TrustedSourceSelection,
    _ascii_line,
    _path_line,
    canonical_path,
    validate_selection,
)
from .fixture_spec import FixtureSpec
from .interfaces import FIXTURE_PROBE_MARKER_ENV, FIXTURE_PROBE_URL_ENV

# Environment names that must never be supplied by a fixture declaration. The
# table is intentionally enumerated instead of heuristic: a new runtime-control
# variable requires an explicit reviewable addition here.
_RESERVED_EXACT = frozenset({
    "PATH", "PATHEXT", "HOME", "SHELL", "USER", "LOGNAME", "PWD", "OLDPWD",
    "TMP", "TEMP", "TMPDIR", "IFS", "ENV", "BASH_ENV", "CDPATH", "GLOBIGNORE",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "FTP_PROXY",
    "http_proxy", "https_proxy", "all_proxy", "no_proxy", "ftp_proxy",
    FIXTURE_PROBE_MARKER_ENV, FIXTURE_PROBE_URL_ENV, check_artifacts.ENV,
})
_RESERVED_PREFIXES = (
    "XDG_", "GIT_", "GH_", "GITHUB_", "PYTHON", "UV_", "CODEX_", "PI_",
    "LD_", "DYLD_", "NODE_", "NPM_", "PIP_", "BASH_FUNC_",
)
_AMBIENT_MISSING = object()


class FixtureCodingError(FixtureLifecycleError):
    """The native coding fixture boundary refused admission."""


def environment_name_is_reserved(name: object) -> bool:
    """Return True when a fixture must not export this environment name."""
    if not isinstance(name, str) or not name:
        return True
    if name in _RESERVED_EXACT:
        return True
    upper = name.upper()
    return any(upper.startswith(prefix) for prefix in _RESERVED_PREFIXES)


@dataclass(frozen=True)
class _ExportOrigin:
    name: str
    fixture_id: str
    spec: FixtureSpec
    allow_ambient_override: bool


def _selected_specs(
    fixture_ids: Sequence[str], specs: Mapping[str, FixtureSpec]
) -> list[tuple[str, FixtureSpec]]:
    if isinstance(fixture_ids, (str, bytes)) or not isinstance(fixture_ids, Sequence):
        raise FixtureCodingError("FIXTURE_CONFIG_INVALID: fixture requirements must be an ordered list")
    if not isinstance(specs, Mapping):
        raise FixtureCodingError("FIXTURE_CONFIG_INVALID: fixture specs must be a mapping")
    selected: list[tuple[str, FixtureSpec]] = []
    seen: set[str] = set()
    for fixture_id in fixture_ids:
        if not isinstance(fixture_id, str) or not fixture_id or fixture_id in seen:
            raise FixtureCodingError("FIXTURE_CONFIG_INVALID: fixture requirement identity is invalid")
        seen.add(fixture_id)
        spec = specs.get(fixture_id)
        if not isinstance(spec, FixtureSpec) or spec.fixture_id != fixture_id:
            raise FixtureCodingError(
                "FIXTURE_CONFIG_INVALID: fixture definition is missing",
            )
        selected.append((fixture_id, spec))
    return selected


def _ambient_override_allowed(spec: FixtureSpec, name: str) -> bool:
    """The single equality exception is limited to a declared external input."""
    if spec.provider != "external":
        return False
    declared = spec.settings.get("environment")
    if not isinstance(declared, (list, tuple)) or name not in declared:
        return False
    isolation = spec.isolation
    if isolation is not None and isolation.namespace_export == name:
        # The allocated namespace is engine-owned even for external fixtures.
        return False
    return True


def plan_fixture_exports(
    fixture_ids: Sequence[str],
    specs: Mapping[str, FixtureSpec],
    ambient: Mapping[str, str] | None = None,
) -> tuple[_ExportOrigin, ...]:
    """Validate declared exports before provisioning any provider effect.

    Ambient collisions are refused here unless the one permitted external
    equality exception is structurally available. The exact value comparison
    is completed after the manager validates the returned connection.
    """
    environment = dict(os.environ) if ambient is None else dict(ambient)
    selected = _selected_specs(fixture_ids, specs)
    origins: list[_ExportOrigin] = []
    owners: dict[str, str] = {}
    for fixture_id, spec in selected:
        exports = spec.exports
        if not isinstance(exports, Mapping):
            raise FixtureCodingError("FIXTURE_CONFIG_INVALID: fixture exports are invalid")
        for name in exports:
            if not isinstance(name, str) or not name or environment_name_is_reserved(name):
                raise FixtureCodingError(
                    "FIXTURE_CONFIG_INVALID: fixture export name is reserved or invalid",
                )
            if name in owners:
                raise FixtureCodingError(
                    "FIXTURE_CONFIG_INVALID: fixture export names collide",
                )
            owners[name] = fixture_id
            allow = _ambient_override_allowed(spec, name)
            if name in environment and not allow:
                raise FixtureCodingError(
                    "FIXTURE_CONFIG_INVALID: fixture export would override ambient environment",
                )
            origins.append(_ExportOrigin(name, fixture_id, spec, allow))
    return tuple(origins)


def validate_fixture_connections(
    fixture_ids: Sequence[str],
    specs: Mapping[str, FixtureSpec],
    connections: Sequence[FixtureConnection],
    ambient: Mapping[str, str] | None = None,
) -> tuple[_ExportOrigin, ...]:
    """Re-validate the manager's exact exports and refuse any widening."""
    environment = dict(os.environ) if ambient is None else dict(ambient)
    origins = plan_fixture_exports(fixture_ids, specs, environment)
    by_fixture: dict[str, FixtureConnection] = {}
    ordered_fixtures = []
    for fixture_id in fixture_ids:
        if fixture_id not in ordered_fixtures:
            ordered_fixtures.append(fixture_id)
    if len(connections) != len(ordered_fixtures):
        raise FixtureCodingError("FIXTURE_EXPORT_MISMATCH: fixture connection count is invalid")
    for fixture_id, connection in zip(ordered_fixtures, connections):
        if not isinstance(connection, FixtureConnection):
            raise FixtureCodingError("FIXTURE_EXPORT_MISMATCH: fixture connection is invalid")
        by_fixture[fixture_id] = connection
    seen: set[str] = set()
    for origin in origins:
        if origin.name in seen:
            raise FixtureCodingError("FIXTURE_CONFIG_INVALID: fixture export names collide")
        seen.add(origin.name)
        if origin.name in environment and not origin.allow_ambient_override:
            raise FixtureCodingError(
                "FIXTURE_CONFIG_INVALID: fixture export would override ambient environment",
            )
        selected_connection = by_fixture.get(origin.fixture_id)
        if selected_connection is None:
            raise FixtureCodingError("FIXTURE_EXPORT_MISMATCH: fixture connection is missing")
        values = selected_connection.environment
        if not isinstance(values, Mapping) or set(values) != set(origin.spec.exports):
            raise FixtureCodingError("FIXTURE_EXPORT_MISMATCH: fixture exports are incomplete")
        value = values.get(origin.name)
        if not isinstance(value, str) or not value:
            raise FixtureCodingError("FIXTURE_EXPORT_MISMATCH: fixture export is invalid")
        captured = environment.get(origin.name, _AMBIENT_MISSING)
        if captured is not _AMBIENT_MISSING:
            if not origin.allow_ambient_override or value != captured:
                raise FixtureCodingError(
                    "FIXTURE_CONFIG_INVALID: fixture export does not match its declared ambient input",
                )
    return origins


def build_fixture_child_environment(
    fixture_ids: Sequence[str],
    specs: Mapping[str, FixtureSpec],
    connections: Sequence[FixtureConnection],
    ambient: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Return a detached parent copy plus only the exact validated exports."""
    environment = dict(os.environ) if ambient is None else dict(ambient)
    origins = validate_fixture_connections(fixture_ids, specs, connections, environment)
    ordered_fixtures: list[str] = []
    for fixture_id in fixture_ids:
        if fixture_id not in ordered_fixtures:
            ordered_fixtures.append(fixture_id)
    by_fixture = dict(zip(ordered_fixtures, connections))
    child = dict(environment)
    child.pop(check_artifacts.ENV, None)
    for origin in origins:
        child[origin.name] = str(by_fixture[origin.fixture_id].environment[origin.name])
    return child


def _export_named_by_reference(spec: FixtureSpec, reference: object) -> str | None:
    if not isinstance(reference, str):
        return None
    matches = [name for name, value in spec.exports.items() if value == reference]
    return matches[0] if len(matches) == 1 else None


def fixture_health_urls(
    fixture_ids: Sequence[str],
    specs: Mapping[str, FixtureSpec],
    connections: Sequence[FixtureConnection],
) -> tuple[str, ...]:
    """Derive each validated consumer-reachable health URL without credentials."""
    ordered_fixtures: list[str] = []
    for fixture_id in fixture_ids:
        if fixture_id not in ordered_fixtures:
            ordered_fixtures.append(fixture_id)
    if len(connections) != len(ordered_fixtures):
        raise FixtureCodingError("FIXTURE_EXPORT_MISMATCH: fixture connection count is invalid")
    urls: list[str] = []
    for fixture_id, connection in zip(ordered_fixtures, connections):
        spec = specs.get(fixture_id)
        if not isinstance(spec, FixtureSpec):
            raise FixtureCodingError("FIXTURE_CONFIG_INVALID: fixture definition is missing")
        if spec.readiness.get("type") != "s3":
            continue
        reference = spec.readiness.get("endpoint")
        export = _export_named_by_reference(spec, reference)
        if export is None:
            raise FixtureCodingError("FIXTURE_EXPORT_MISMATCH: health endpoint is not exported")
        endpoint = connection.environment.get(export)
        if not isinstance(endpoint, str) or not endpoint.startswith(("http://", "https://")):
            raise FixtureCodingError("FIXTURE_EXPORT_MISMATCH: health endpoint is invalid")
        if any(character in endpoint for character in "\r\n\0"):
            raise FixtureCodingError("FIXTURE_EXPORT_MISMATCH: health endpoint is invalid")
        health_path = spec.readiness.get("health_path", "/health")
        if not isinstance(health_path, str) or not health_path.startswith("/") or health_path.startswith("//"):
            raise FixtureCodingError("FIXTURE_EXPORT_MISMATCH: health path is invalid")
        urls.append(endpoint.rstrip("/") + health_path)
    if not urls:
        raise FixtureCodingError("FIXTURE_EXPORT_MISMATCH: no health endpoint is eligible")
    return tuple(urls)


# ---------------------------------------------------------------------------
# Trusted base selection
# ---------------------------------------------------------------------------


def select_trusted_base(
    repository: Path,
    base_branch: str,
    *,
    run_git: Callable[[Path, list[str]], bytes] | None = None,
) -> TrustedSourceSelection:
    """Prove the local fetched origin base equals the remotely confirmed ref.

    Only read-only plumbing is used. The candidate worktree HEAD, branch labels
    and ambient source bytes are never authority.
    """
    if run_git is None:
        from .fixture_source import _run_git

        run_git = lambda root, args: _run_git(root, args)  # noqa: E731 - narrow adapter
    if not isinstance(base_branch, str) or not base_branch:
        raise FixtureCodingError("FIXTURE_SOURCE_INVALID: base branch is invalid")
    root = canonical_path(Path(repository))
    if not root.is_dir():
        raise FixtureCodingError("FIXTURE_SOURCE_UNAVAILABLE: trusted repository is unavailable")
    try:
        top = _path_line(run_git(root, ["rev-parse", "--show-toplevel"]))
        if os.path.realpath(top) != str(root):
            raise FixtureCodingError("FIXTURE_SOURCE_INVALID: trusted root is not the repository top level")
        common_raw = _path_line(run_git(root, ["rev-parse", "--git-common-dir"]))
        common = Path(common_raw)
        if not common.is_absolute():
            common = root / common
        common = canonical_path(common)
        local = _ascii_line(run_git(
            root, ["rev-parse", "--verify", f"refs/remotes/origin/{base_branch}^{{commit}}"]
        ))
        remote_lines = run_git(
            root, ["ls-remote", "--exit-code", "origin", f"refs/heads/{base_branch}"]
        ).decode("ascii", "strict").splitlines()
    except FixtureSourceError as exc:
        raise FixtureCodingError(f"{exc.code}: {exc.detail}") from None
    except (UnicodeError, ValueError, OSError) as exc:
        raise FixtureCodingError("FIXTURE_SOURCE_INVALID: confirmed base ref is unavailable") from exc
    if len(remote_lines) != 1:
        raise FixtureCodingError("FIXTURE_SOURCE_INVALID: confirmed base ref is ambiguous")
    fields = remote_lines[0].split("\t")
    if len(fields) != 2 or fields[1] != f"refs/heads/{base_branch}":
        raise FixtureCodingError("FIXTURE_SOURCE_INVALID: confirmed base ref is malformed")
    remote = fields[0]
    if not isinstance(remote, str) or remote != local:
        raise FixtureCodingError("FIXTURE_SOURCE_INVALID: local fetched base differs from the remote ref")
    selection = TrustedSourceSelection(root, common, local)
    try:
        return validate_selection(selection)
    except FixtureSourceError as exc:
        raise FixtureCodingError(f"{exc.code}: {exc.detail}") from None


@dataclass(frozen=True)
class FixtureRuntime:
    """Explicit dependency built by the fixed production assembly or callers."""

    manager: FixtureManager
    attestor: object
    allocator: object
    source_selector: Callable[[Path, str], TrustedSourceSelection] = select_trusted_base
    ambient: Callable[[], Mapping[str, str]] = field(default_factory=lambda: lambda: dict(os.environ))
    marker_factory: Callable[[], str] = field(
        default_factory=lambda: lambda: __import__("secrets").token_hex(16)
    )

    def __post_init__(self) -> None:
        if not isinstance(self.manager, FixtureManager):
            raise FixtureCodingError("FIXTURE_CONFIG_INVALID: FixtureManager is required")
        if not callable(getattr(self.attestor, "attest", None)):
            raise FixtureCodingError("FIXTURE_CONFIG_INVALID: topology attestor is required")
        if not callable(getattr(self.allocator, "allocate", None)):
            raise FixtureCodingError("FIXTURE_CONFIG_INVALID: binding allocator is required")
        if not callable(self.source_selector):
            raise FixtureCodingError("FIXTURE_CONFIG_INVALID: trusted source selector is required")
        if not callable(self.ambient):
            raise FixtureCodingError("FIXTURE_CONFIG_INVALID: ambient snapshot is required")
        if not callable(self.marker_factory):
            raise FixtureCodingError("FIXTURE_CONFIG_INVALID: probe marker factory is required")


def cleaned_pre_admission_retry(
    *,
    operation: object,
    attempt: Mapping[str, Any],
    admissions: Sequence[object],
    worktree_unchanged: bool,
) -> bool:
    """Authorize one ordinary retry only after a proven pre-admission cleanup."""
    if not worktree_unchanged:
        return False
    if not isinstance(attempt, Mapping):
        return False
    marker = attempt.get("fixture_pre_admission_failure")
    if not isinstance(marker, Mapping):
        return False
    if marker.get("cleanup_phase") != FixturePhase.CLEANED.value:
        return False
    if attempt.get("status") != "FAILED":
        return False
    if attempt.get("stage") not in ("CODE", "CODE_FIXUP"):
        return False
    if attempt.get("launch_state") != "NOT_STARTED":
        return False
    if attempt.get("process") is not None or attempt.get("result") is not None:
        return False
    attempt_id = attempt.get("id")
    if not isinstance(attempt_id, str):
        return False
    if any(isinstance(item, Mapping) and item.get("attempt_id") == attempt_id
           for item in admissions):
        return False
    if not isinstance(operation, Mapping):
        return False
    if operation.get("operation_id") != attempt_id:
        return False
    if operation.get("phase") != FixturePhase.CLEANED.value:
        return False
    if operation.get("workload") != {"launched": False, "process": None}:
        return False
    if operation.get("pr_id") != attempt.get("pr_id"):
        return False
    if operation.get("stage") != attempt.get("stage"):
        return False
    return True


def redacted_operation_record(session: object) -> dict | None:
    """Return secret-free lifecycle evidence, keeping interrupts visible."""
    redacted = getattr(session, "redacted", None)
    if not callable(redacted):
        return None
    try:
        value = redacted()
    except Exception:
        return None
    return value if isinstance(value, dict) else None


def preparation_failure_evidence(exc: BaseException) -> dict | None:
    if not isinstance(exc, FixturePreparationError):
        return None
    evidence = exc.evidence
    return evidence if isinstance(evidence, dict) else None
