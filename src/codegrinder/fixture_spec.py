"""Static fixture declarations. No provisioning or runtime operations in FIXTURE-01."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import PurePosixPath
import re
from types import MappingProxyType

_ID = re.compile(r"[a-z][a-z0-9_-]{0,63}")
_ENV = re.compile(r"[A-Z_][A-Z0-9_]*")
_SERVICE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*")
_REFERENCE = re.compile(r"\$\{([a-zA-Z_][a-zA-Z0-9_.]*)\}")
_PROVIDERS = {"podman-compose", "external"}
_GENERATORS = {"access-key", "random-secret"}


class FixtureSpecError(ValueError):
    """A fixture declaration is invalid; no runtime action is authorized."""


def _invalid(path: str, reason: str) -> FixtureSpecError:
    # Values may accidentally contain credentials: report paths, never values.
    return FixtureSpecError(f"FIXTURE_CONFIG_INVALID: {path}: {reason}")


def validate_fixture_id(value: object) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value) or value == "none":
        raise _invalid("fixture ID", "expected lowercase ASCII letter followed by up to 63 letters, digits, '_' or '-' (not 'none')")
    return value


def _table(value: object, path: str, *, required: set[str], optional: set[str] | None = None) -> dict:
    if not isinstance(value, dict):
        raise _invalid(path, "expected a table")
    if not required <= value.keys():
        raise _invalid(path, "missing required fields: " + ", ".join(sorted(required - value.keys())))
    if value.keys() - required - (optional or set()):
        raise _invalid(path, "unknown fields")
    return value


def _string(value: object, path: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip() or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise _invalid(path, "expected a nonempty string without surrounding whitespace or control characters")
    return value


def _integer(value: object, path: str, *, maximum: int) -> int:
    if type(value) is not int or not 1 <= value <= maximum:
        raise _invalid(path, f"expected an integer from 1 through {maximum}")
    return value


def _env_name(value: object, path: str) -> str:
    name = _string(value, path)
    if not _ENV.fullmatch(name):
        raise _invalid(path, "expected an uppercase environment variable name")
    return name


def _freeze(value: object) -> object:
    if isinstance(value, dict):
        return MappingProxyType({key: _freeze(item) for key, item in value.items()})
    if isinstance(value, list):
        return tuple(_freeze(item) for item in value)
    return value


@dataclass(frozen=True)
class ExternalIsolation:
    """Typed, non-secret borrowed-service isolation policy.

    A missing policy remains parseable for legacy declarations but is not
    admitted by the concrete v2 external provider. ``probe-only`` has no
    workload exports; only ``s3-bucket`` allocates a workload namespace.
    """

    mode: str
    namespace_export: str | None = None

    def as_record(self) -> dict:
        body = {"mode": self.mode}
        if self.namespace_export is not None:
            body["namespace_export"] = self.namespace_export
        return body


@dataclass(frozen=True)
class FixtureSpec:
    """Validated, immutable, non-secret provider definition."""

    fixture_id: str
    provider: str
    startup_timeout_seconds: int
    settings: Mapping[str, object]
    readiness: Mapping[str, object]
    exports: Mapping[str, object]
    isolation: ExternalIsolation | None = None


def _isolation(value: object, path: str) -> ExternalIsolation:
    if not isinstance(value, dict):
        raise _invalid(path, "expected an isolation table")
    mode = value.get("mode")
    if mode == "s3-bucket":
        table = _table(value, path, required={"mode", "namespace_export"})
        export = _env_name(table["namespace_export"], path + ".namespace_export")
        return ExternalIsolation(mode, export)
    if mode == "probe-only":
        _table(value, path, required={"mode"})
        return ExternalIsolation(mode)
    raise _invalid(path + ".mode", "supported isolation modes: s3-bucket, probe-only")


def _compose_settings(value: object, path: str) -> tuple[dict, set[str], set[str], None]:
    settings = _table(value, path, required={"compose_file", "service", "ports"},
                      optional={"generated_env"})
    file = _string(settings["compose_file"], path + ".compose_file")
    if PurePosixPath(file).is_absolute() or ".." in PurePosixPath(file).parts or "\\" in file:
        raise _invalid(path + ".compose_file", "expected a repository-relative POSIX path without traversal")
    if not _SERVICE.fullmatch(_string(settings["service"], path + ".service")):
        raise _invalid(path + ".service", "invalid Compose service name")
    ports = settings["ports"]
    if not isinstance(ports, dict) or not ports:
        raise _invalid(path + ".ports", "expected a nonempty table of port-variable names and container ports")
    refs = {"namespace"}
    for name, port in ports.items():
        _env_name(name, path + ".ports")
        _integer(port, path + ".ports." + name, maximum=65535)
        refs.add("endpoint." + name)
    generated = settings.get("generated_env", {})
    if not isinstance(generated, dict):
        raise _invalid(path + ".generated_env", "expected a table")
    if generated.keys() & ports.keys():
        raise _invalid(path, "port and generated environment names collide")
    secret_refs: set[str] = set()
    for name, generator in generated.items():
        _env_name(name, path + ".generated_env")
        if not isinstance(generator, str) or generator not in _GENERATORS:
            raise _invalid(path + ".generated_env." + name, "expected access-key or random-secret")
        ref = "generated." + name
        refs.add(ref)
        secret_refs.add(ref)
    return settings, refs, secret_refs, None


def _external_settings(value: object, path: str) -> tuple[dict, set[str], set[str], ExternalIsolation | None]:
    settings = _table(value, path, required={"environment"}, optional={"isolation"})
    names = settings["environment"]
    if not isinstance(names, list) or not names:
        raise _invalid(path + ".environment", "expected a nonempty list of inherited variable names")
    checked = [_env_name(name, path + ".environment") for name in names]
    if len(set(checked)) != len(checked):
        raise _invalid(path + ".environment", "duplicate environment names")
    env_refs = {"env." + name for name in checked}
    isolation = None
    if "isolation" in settings:
        isolation = _isolation(settings["isolation"], path + ".isolation")
    refs = set(env_refs)
    if isolation is not None and isolation.mode == "s3-bucket":
        refs.add("namespace")
    # External inputs are opaque to the parser and may be secrets. A generated
    # namespace is not an ambient credential reference.
    return settings, refs, env_refs, isolation


def _isolation_policy(
    isolation: ExternalIsolation,
    settings: dict,
    readiness: dict,
    exports: dict,
    path: str,
) -> None:
    """Validate the concrete admission policy while keeping legacy parsing intact."""
    if isolation.mode == "probe-only":
        if exports:
            raise _invalid(path + ".exports", "probe-only isolation does not admit workload exports")
        if readiness.get("type") not in ("http", "s3"):
            raise _invalid(path + ".readiness.type", "probe-only supports http or s3 readiness")
        return
    if readiness.get("type") != "s3":
        raise _invalid(path + ".readiness.type", "s3-bucket isolation requires s3 readiness")
    if len(exports) != 5:
        raise _invalid(path + ".exports", "s3-bucket isolation requires exactly five explicit exports")
    endpoint = readiness["endpoint"]
    region = readiness["region"]
    access_key = readiness["access_key"]
    secret_key = readiness["secret_key"]
    for name, value in (("endpoint", endpoint), ("access_key", access_key), ("secret_key", secret_key)):
        if not isinstance(value, str) or not value.startswith("${env."):
            raise _invalid(path + ".readiness." + name, "expected a declared whole-value ambient reference")
    namespace_export = isolation.namespace_export
    if not isinstance(namespace_export, str) or exports.get(namespace_export) != "${namespace}":
        raise _invalid(path + ".isolation.namespace_export", "expected the declared namespace export")
    expected = sorted([endpoint, region, access_key, secret_key, "${namespace}"])
    observed = sorted(exports.values())
    if observed != expected:
        raise _invalid(path + ".exports", "exports must map exactly the readiness values and the allocated namespace")
    namespace_values = [value for value in exports.values() if value == "${namespace}"]
    if len(namespace_values) != 1:
        raise _invalid(path + ".exports", "exactly one namespace export is permitted")
    # Ambient inputs are exactly the references the readiness contract needs;
    # an inherited fixed bucket or any extra ambient value would leak into the
    # consumer and is refused.
    used_refs = {
        value for value in (endpoint, access_key, secret_key)
    }
    if isinstance(region, str) and region.startswith("${env."):
        used_refs.add(region)
    declared_env = {"${env." + name + "}" for name in settings["environment"]}
    if used_refs != declared_env:
        raise _invalid(path + ".settings.environment", "ambient inputs must match the readiness contract exactly")


def _value(value: object, path: str, refs: set[str], *, required_refs: set[str] | None = None) -> str:
    string = _string(value, path)
    match = _REFERENCE.fullmatch(string)
    if match is not None:
        if match[1] not in refs or (required_refs is not None and match[1] not in required_refs):
            raise _invalid(path, "unsupported or undeclared output reference")
    elif required_refs is not None or "$" in string:
        raise _invalid(path, "expected a single declared output reference or an allowed non-secret literal")
    return string


def _readiness(value: object, path: str, refs: set[str], secret_refs: set[str]) -> dict:
    if not isinstance(value, dict):
        raise _invalid(path, "expected a readiness table")
    kind = value.get("type")
    if kind == "s3":
        ready = _table(value, path, required={"type", "endpoint", "region", "access_key", "secret_key"},
                       optional={"health_path"})
        _value(ready["region"], path + ".region", refs)
        for key in ("access_key", "secret_key"):
            _value(ready[key], path + "." + key, refs, required_refs=secret_refs)
    elif kind == "http":
        ready = _table(value, path, required={"type", "endpoint"}, optional={"health_path"})
    else:
        raise _invalid(path + ".type", "supported readiness types: s3, http")
    _value(ready["endpoint"], path + ".endpoint", refs)
    if "health_path" in ready:
        health = _string(ready["health_path"], path + ".health_path")
        if not health.startswith("/") or health.startswith("//") or "$" in health:
            raise _invalid(path + ".health_path", "expected an absolute URL path, not an endpoint or expression")
    return ready


def _mapping(value: dict) -> Mapping[str, object]:
    return MappingProxyType({key: _freeze(item) for key, item in value.items()})


def parse_fixture_specs(value: object) -> dict[str, FixtureSpec]:
    """Validate declarations only; never resolve credentials, read Compose or run a provider."""
    if not isinstance(value, dict):
        raise _invalid("fixtures", "expected a table of named fixtures")
    result: dict[str, FixtureSpec] = {}
    for raw_id, raw_spec in value.items():
        fixture_id = validate_fixture_id(raw_id)
        path = "fixtures." + fixture_id
        spec = _table(raw_spec, path, required={"provider", "settings", "readiness"},
                      optional={"startup_timeout_seconds", "exports"})
        provider = _string(spec["provider"], path + ".provider")
        if provider not in _PROVIDERS:
            raise _invalid(path + ".provider", "supported declaration providers: podman-compose, external")
        timeout = _integer(spec.get("startup_timeout_seconds", 120), path + ".startup_timeout_seconds", maximum=3600)
        validator = _compose_settings if provider == "podman-compose" else _external_settings
        settings, refs, secret_refs, isolation = validator(spec["settings"], path + ".settings")
        readiness = _readiness(spec["readiness"], path + ".readiness", refs, secret_refs)
        exports = spec.get("exports")
        probe_only = isolation is not None and isolation.mode == "probe-only"
        if exports is None and provider == "external" and not probe_only:
            exports = {name: "${env." + name + "}" for name in settings["environment"]}
        if probe_only:
            if exports is not None and exports != {}:
                raise _invalid(path + ".exports", "probe-only isolation does not admit workload exports")
            exports = {}
        if not isinstance(exports, dict) or (not exports and not probe_only):
            raise _invalid(path + ".exports", "expected a nonempty table of environment variable mappings")
        for name, mapping in exports.items():
            _env_name(name, path + ".exports")
            _value(mapping, path + ".exports." + name, refs)
        if isolation is not None:
            if provider != "external":
                raise _invalid(path + ".settings.isolation", "isolation is only valid for external providers")
            _isolation_policy(isolation, settings, readiness, exports, path)
        result[fixture_id] = FixtureSpec(fixture_id, provider, timeout, _mapping(settings),
                                         _mapping(readiness), _mapping(exports), isolation)
    return result
