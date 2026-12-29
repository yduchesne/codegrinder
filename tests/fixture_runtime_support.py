"""Helpers for the mandatory real rootless Podman/RustFS gate.

The independent S3 client implements SigV4 with the standard library only. It
is deliberately not the production probe worker, so readiness and bucket state
are verified independently.
"""
from __future__ import annotations

import copy
import hashlib
import hmac
import http.client
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.parse
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, NamedTuple, Protocol

_SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from fixture_child_diagnostics import (  # noqa: E402
    CHILD_DIAGNOSTIC_PATH_ATTRIBUTE,
    RUNTIME_CHILD_EXIT_ATTRIBUTE,
    ChildDiagnostic,
    ChildDiagnosticError,
    child_exit_marker,
    read_child_diagnostic,
    safe_child_summary,
)
from fixture_e2e_schema import (  # noqa: E402
    TEARDOWN_CAUSE_CODES,
    TEARDOWN_CONTEXTS,
    TEARDOWN_RESOURCE_KINDS,
)

from codegrinder import engine, fixture_lifecycle  # noqa: E402
from codegrinder.fixture_compose import RestrictedComposeCompiler, TrustedBindingAllocator  # noqa: E402
from codegrinder.fixture_lifecycle import FixtureManager, FixtureRegistry, FixtureStore  # noqa: E402
from codegrinder.fixture_podman import (  # noqa: E402
    PodmanComposeFixtureProvider,
    PodmanResult,
    SubprocessPodmanRunner,
)
from codegrinder.fixture_source import TrustedSourceSelection  # noqa: E402
from codegrinder.fixture_spec import FixtureSpec, parse_fixture_specs  # noqa: E402

from fixture_podman_support import (  # noqa: E402
    CANONICAL_IMAGE,
    COMPOSE_FILE,
    PINNED_DIGEST,
    GitRepo,
    make_repo,
    spec_for,
)

ROOT = Path(__file__).resolve().parents[1]
PODMAN = os.environ.get("CODEGRINDER_PODMAN", "podman")
_PODMAN_SECONDS = 300.0
EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()
S3_NS = "http://s3.amazonaws.com/doc/2006-03-01/"


def podman(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        [PODMAN, *args], capture_output=True, text=True, check=check,
        timeout=_PODMAN_SECONDS,
    )


def assert_runtime() -> None:
    version = podman("--version").stdout.rstrip()
    if version != "podman version 4.9.3":
        raise AssertionError(f"podman 4.9.3 is required, observed: {version}")
    if podman("info", "--format", "{{.Host.Security.Rootless}}").stdout.strip() != "true":
        raise AssertionError("rootless Podman runtime is not available")
    if podman("image", "exists", CANONICAL_IMAGE, check=False).returncode != 0:
        raise AssertionError(f"pinned image is unavailable: {CANONICAL_IMAGE}")
    digest = podman("image", "inspect", "--format", "{{.Digest}}", CANONICAL_IMAGE).stdout.strip()
    if digest != PINNED_DIGEST:
        raise AssertionError(f"pinned image digest mismatch: {digest}")


def inspect_json(kind: str, name: str) -> dict:
    output = podman(kind, "inspect", "--format", "json", name).stdout
    entries = json.loads(output)
    if not isinstance(entries, list) or len(entries) != 1:
        raise AssertionError(f"{kind} inspect did not return exactly one entry")
    return entries[0]


def exists(kind: str, name: str) -> int:
    return podman(kind, "exists", name, check=False).returncode


def pods_with_filter(kind: str, value: str) -> list[str]:
    resource_kind = _safe_resource_kind(kind)
    try:
        result = podman(
            "ps", "-a", "--filter", f"{kind}={value}", "--format", "json",
        )
    except Exception as exc:
        raise TeardownError(
            f"{resource_kind}: consumer query failed",
            evidence=_teardown_evidence(
                "CONSUMER_QUERY", resource_kind, _exception_cause_code(exc),
            ),
        ) from None
    try:
        returncode = result.returncode
        output = result.stdout
    except Exception:
        raise TeardownError(
            f"{resource_kind}: consumer query result is malformed",
            evidence=_teardown_evidence(
                "CONSUMER_QUERY", resource_kind, "MALFORMED_OUTPUT",
            ),
        ) from None
    if returncode != 0:
        raise TeardownError(
            f"{resource_kind}: consumer query failed",
            evidence=_teardown_evidence(
                "CONSUMER_QUERY", resource_kind,
                _returncode_cause_code(returncode),
            ),
        ) from None
    try:
        entries = json.loads(output)
    except (TypeError, ValueError):
        entries = None
    if not isinstance(entries, list):
        raise TeardownError(
            f"{resource_kind}: consumer query returned malformed output",
            evidence=_teardown_evidence(
                "CONSUMER_QUERY", resource_kind, "MALFORMED_OUTPUT",
            ),
        ) from None
    identifiers: list[str] = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise TeardownError(
                f"{resource_kind}: consumer query returned malformed output",
                evidence=_teardown_evidence(
                    "CONSUMER_QUERY", resource_kind, "MALFORMED_OUTPUT",
                ),
            ) from None
        identifier = entry.get("Id")
        if not isinstance(identifier, str):
            raise TeardownError(
                f"{resource_kind}: consumer query returned malformed output",
                evidence=_teardown_evidence(
                    "CONSUMER_QUERY", resource_kind, "MALFORMED_OUTPUT",
                ),
            ) from None
        identifiers.append(identifier)
    return identifiers


def unique_suffix() -> str:
    return os.urandom(8).hex()


# ---------------------------------------------------------------------------
# Independent test-resource teardown proofs
# ---------------------------------------------------------------------------

_FIXTURE_LABEL_PREFIX = "codegrinder.fixture."
_TEST_LABEL_PREFIX = "codegrinder.test."
_OWNERSHIP_PREFIXES = (_FIXTURE_LABEL_PREFIX, _TEST_LABEL_PREFIX)
_TEST_MARKER_LABEL = _TEST_LABEL_PREFIX + "fixture"
_TEST_KIND_LABEL = _TEST_LABEL_PREFIX + "kind"
_TOKEN_LABEL = _FIXTURE_LABEL_PREFIX + "token"
_RESOURCE_KINDS = ("container", "network", "volume")
_RESOURCE_ID = re.compile(r"[0-9a-f]{16,64}")


class TeardownEvidence(NamedTuple):
    """Immutable, strictly allowlisted test-teardown failure evidence."""

    context: str
    resource_kind: str
    cause_code: str


class TeardownError(RuntimeError):
    """A destructive test cleanup lacks fresh exact-resource authority."""

    def __init__(
        self, message: str, *, evidence: TeardownEvidence | None = None,
    ) -> None:
        super().__init__(message)
        self.teardown_evidence = evidence


def _safe_resource_kind(kind: object) -> str:
    if type(kind) is str and kind in TEARDOWN_RESOURCE_KINDS:
        return kind
    return "UNKNOWN"


def _returncode_cause_code(status: object) -> str:
    if type(status) is not int or not -255 <= status <= 255:
        return "MALFORMED_OUTPUT"
    if status < 0:
        return "COMMAND_SIGNALED"
    if status > 0:
        return "COMMAND_NONZERO"
    return "UNRESOLVED"


def _exception_cause_code(exc: Exception) -> str:
    if isinstance(exc, subprocess.TimeoutExpired):
        return "COMMAND_TIMEOUT"
    if isinstance(exc, OSError):
        return "COMMAND_LAUNCH"
    if isinstance(exc, subprocess.CalledProcessError):
        return _returncode_cause_code(exc.returncode)
    return "UNRESOLVED"


def _teardown_evidence(
    context: str, kind: object, cause_code: str,
) -> TeardownEvidence:
    return TeardownEvidence(
        context, _safe_resource_kind(kind), cause_code,
    )


def _validated_teardown_evidence(value: object) -> TeardownEvidence | None:
    if not isinstance(value, TeardownEvidence):
        return None
    if (
        value.context not in TEARDOWN_CONTEXTS
        or value.resource_kind not in TEARDOWN_RESOURCE_KINDS
        or value.cause_code not in TEARDOWN_CAUSE_CODES
    ):
        return None
    return value


@dataclass(frozen=True)
class ResourceProof:
    """Immutable, independently captured authority for one test resource."""

    kind: str
    name: str
    identity: str | None
    labels: tuple[tuple[str, str], ...]
    origin: str

    def label_map(self) -> dict[str, str]:
        return dict(self.labels)


def _presence(kind: str, name: str) -> int:
    try:
        status = exists(kind, name)
    except Exception as exc:
        raise TeardownError(
            f"{kind}: presence query failed",
            evidence=_teardown_evidence(
                "PRESENCE", kind, _exception_cause_code(exc),
            ),
        ) from None
    if type(status) is not int or status not in (0, 1):
        raise TeardownError(
            f"{kind}: presence query returned an unexpected status",
            evidence=_teardown_evidence(
                "PRESENCE", kind, _returncode_cause_code(status),
            ),
        )
    return status


def _inspect_single(kind: str, name: str) -> dict:
    try:
        result = podman(kind, "inspect", "--format", "json", name, check=False)
    except Exception as exc:
        raise TeardownError(
            f"{kind}: inspection could not be executed",
            evidence=_teardown_evidence(
                "INSPECT", kind, _exception_cause_code(exc),
            ),
        ) from None
    try:
        returncode = result.returncode
        output = result.stdout
    except Exception:
        raise TeardownError(
            f"{kind}: inspection result is malformed",
            evidence=_teardown_evidence("INSPECT", kind, "MALFORMED_OUTPUT"),
        ) from None
    if returncode != 0:
        raise TeardownError(
            f"{kind}: inspection failed",
            evidence=_teardown_evidence(
                "INSPECT", kind, _returncode_cause_code(returncode),
            ),
        ) from None
    try:
        entries = json.loads(output)
    except (TypeError, ValueError):
        raise TeardownError(
            f"{kind}: inspection was not valid JSON",
            evidence=_teardown_evidence("INSPECT", kind, "MALFORMED_OUTPUT"),
        ) from None
    if not isinstance(entries, list) or len(entries) != 1:
        raise TeardownError(
            f"{kind}: inspection did not return exactly one object",
            evidence=_teardown_evidence("INSPECT", kind, "MALFORMED_OUTPUT"),
        )
    observed = entries[0]
    if not isinstance(observed, dict):
        raise TeardownError(
            f"{kind}: inspection object is malformed",
            evidence=_teardown_evidence("INSPECT", kind, "MALFORMED_OUTPUT"),
        )
    return observed


def _observed_name(kind: str, observed: dict) -> str:
    value = observed.get("Name") if kind != "network" else observed.get("name")
    if type(value) is not str:
        raise TeardownError(f"{kind}: inspected name is malformed")
    return value.lstrip("/") if kind == "container" else value


def _observed_identity(kind: str, observed: dict) -> str:
    if kind == "container":
        value = observed.get("Id")
    elif kind == "network":
        value = observed.get("id")
    else:
        value = observed.get("Name")
    if type(value) is not str or not value:
        raise TeardownError(f"{kind}: inspected identity is malformed")
    if kind in ("container", "network") and not _RESOURCE_ID.fullmatch(value):
        raise TeardownError(f"{kind}: inspected identity is malformed")
    return value


def _observed_ownership(kind: str, observed: dict) -> dict[str, str]:
    if kind == "container":
        config = observed.get("Config")
        raw = config.get("Labels") if isinstance(config, dict) else None
    elif kind == "network":
        raw = observed.get("labels")
    else:
        raw = observed.get("Labels")
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise TeardownError(f"{kind}: inspected labels are malformed")
    for key, value in raw.items():
        if type(key) is not str or type(value) is not str:
            raise TeardownError(f"{kind}: inspected labels are malformed")
    return {
        key: value for key, value in raw.items()
        if key.startswith(_OWNERSHIP_PREFIXES)
    }


def _proof_from_inspection(
    kind: str,
    name: str,
    origin: str,
    expected_labels: dict[str, str],
    *,
    expected_identity: str | None = None,
) -> ResourceProof:
    observed = _inspect_single(kind, name)
    if _observed_name(kind, observed) != name:
        raise TeardownError(f"{kind}: inspected name does not match the allocation")
    identity = _observed_identity(kind, observed)
    if expected_identity is not None and identity != expected_identity:
        raise TeardownError(f"{kind}: inspected identity does not match the creation proof")
    if _observed_ownership(kind, observed) != expected_labels:
        raise TeardownError(f"{kind}: inspected ownership labels do not match")
    return ResourceProof(
        kind, name, identity,
        tuple(sorted(expected_labels.items())), origin,
    )


def _binding_names(record: dict) -> dict[str, str]:
    binding = record.get("binding")
    if not isinstance(binding, dict):
        raise TeardownError("record binding is unavailable")
    names = {
        "container": binding.get("container_name"),
        "network": binding.get("network_name"),
        "volume": binding.get("volume_name"),
    }
    if any(type(value) is not str or not value for value in names.values()):
        raise TeardownError("record binding names are malformed")
    return names  # type: ignore[return-value]


def _receipt_path(record: dict) -> Path:
    return scratch_path(record) / "fixture-receipt.json"


def read_receipt(record: dict) -> dict | None:
    path = _receipt_path(record)
    if not path.exists():
        return None
    try:
        value = json.loads(path.read_text())
    except (OSError, ValueError):
        raise TeardownError("receipt is unreadable") from None
    if not isinstance(value, dict):
        raise TeardownError("receipt is malformed")
    return value


def _receipt_expected(receipt: dict | None, kind: str) -> tuple[str | None, str] | None:
    if receipt is None:
        return None
    resources = receipt.get("resources")
    if not isinstance(resources, list):
        raise TeardownError("receipt resources are malformed")
    matches = [
        entry for entry in resources
        if isinstance(entry, dict) and entry.get("kind") == kind
    ]
    if len(matches) > 1:
        raise TeardownError("receipt resource identity is ambiguous")
    pending = receipt.get("pending")
    if pending is not None and not isinstance(pending, dict):
        raise TeardownError("receipt pending identity is malformed")
    if matches and pending is not None and pending.get("kind") == kind:
        raise TeardownError("receipt resource identity is ambiguous")
    if matches:
        entry = matches[0]
        identity = entry.get("id")
        token = entry.get("token")
        if type(identity) is not str or not identity:
            raise TeardownError("receipt resource identity is malformed")
        if type(token) is not str:
            raise TeardownError("receipt resource token is malformed")
        return identity, token
    if pending is not None and pending.get("kind") == kind:
        token = pending.get("token")
        if type(token) is not str or not token:
            raise TeardownError("receipt pending token is malformed")
        return None, token
    return None


def _provider_labels(record: dict, kind: str, token: str) -> dict[str, str]:
    labels = {
        "codegrinder.fixture.operation": record.get("operation_id"),
        "codegrinder.fixture.fixture": record.get("fixture_id"),
        "codegrinder.fixture.instance": record.get("instance_id"),
        "codegrinder.fixture.topology": record.get("topology_digest"),
        "codegrinder.fixture.binding": record.get("binding_digest"),
        "codegrinder.fixture.kind": kind,
        _TOKEN_LABEL: token,
    }
    if record.get("ownership") == "OPERATOR":
        labels["codegrinder.fixture.purpose"] = record.get("purpose")
        labels["codegrinder.fixture.ownership"] = record.get("ownership")
    if any(type(value) is not str or not value for value in labels.values()):
        raise TeardownError("record ownership identity is malformed")
    return labels  # type: ignore[return-value]


def capture_provider_proofs(record: dict, *, receipt: dict | None = None) -> tuple[ResourceProof, ...]:
    """Capture provider-created identities from the untampered record/receipt."""
    if receipt is None:
        receipt = read_receipt(record)
    names = _binding_names(record)
    proofs: list[ResourceProof] = []
    for kind in _RESOURCE_KINDS:
        name = names[kind]
        expected = _receipt_expected(receipt, kind)
        if _presence(kind, name) == 1:
            proofs.append(ResourceProof(kind, name, None, (), "provider"))
            continue
        if expected is None:
            raise TeardownError(f"{kind}: present without creation proof")
        expected_identity, token = expected
        proofs.append(_proof_from_inspection(
            kind, name, "provider", _provider_labels(record, kind, token),
            expected_identity=expected_identity,
        ))
    return tuple(proofs)


def capture_direct_proof(kind: str, name: str, marker: str) -> ResourceProof:
    """Capture a directly created test resource with its fresh marker."""
    if kind not in _RESOURCE_KINDS:
        raise TeardownError("resource kind is invalid")
    if type(marker) is not str or not marker:
        raise TeardownError("test resource marker is malformed")
    if _presence(kind, name) == 1:
        raise TeardownError(f"{kind}: test resource is absent before capture")
    return _proof_from_inspection(kind, name, "test", {
        _TEST_MARKER_LABEL: marker,
        _TEST_KIND_LABEL: kind,
    })


def _checked(*args: str, kind: str | None = None) -> subprocess.CompletedProcess:
    command_name = args[0] if args else "command"
    try:
        result = podman(*args, check=False)
    except Exception as exc:
        raise TeardownError(
            f"{command_name}: command could not be executed",
            evidence=_teardown_evidence(
                "COMMAND", kind, _exception_cause_code(exc),
            ),
        ) from None
    try:
        returncode = result.returncode
    except Exception:
        raise TeardownError(
            f"{command_name}: command result is malformed",
            evidence=_teardown_evidence("COMMAND", kind, "MALFORMED_OUTPUT"),
        ) from None
    if returncode != 0:
        raise TeardownError(
            f"{command_name}: command failed",
            evidence=_teardown_evidence(
                "COMMAND", kind, _returncode_cause_code(returncode),
            ),
        ) from None
    return result


def create_test_resource(
    kind: str, name: str, *, marker: str | None = None,
) -> ResourceProof:
    """Create and immediately prove one disposable, marked test resource."""
    if kind not in ("network", "volume"):
        raise TeardownError("direct test creation supports network or volume only")
    marker = marker or unique_suffix()
    argv = [kind, "create"]
    if kind == "network":
        argv.extend(["--driver", "bridge"])
    argv.extend([
        "--label", f"{_TEST_MARKER_LABEL}={marker}",
        "--label", f"{_TEST_KIND_LABEL}={kind}",
        name,
    ])
    _checked(*argv, kind=kind)
    return capture_direct_proof(kind, name, marker)


def require_process_exited(identity: object) -> None:
    if identity is None:
        return
    try:
        status = fixture_lifecycle.process_status(identity)
    except BaseException:
        raise TeardownError("workload process status is unknown") from None
    if status != fixture_lifecycle.PROCESS_EXITED:
        raise TeardownError("workload process has not exited")


def _recheck(proof: ResourceProof) -> dict | None:
    if _presence(proof.kind, proof.name) == 1:
        return None
    if proof.identity is None:
        raise TeardownError(f"{proof.kind}: absent proof name is now present")
    observed = _inspect_single(proof.kind, proof.name)
    if _observed_name(proof.kind, observed) != proof.name:
        raise TeardownError(f"{proof.kind}: inspected name does not match the saved proof")
    if _observed_identity(proof.kind, observed) != proof.identity:
        raise TeardownError(f"{proof.kind}: inspected identity changed")
    if _observed_ownership(proof.kind, observed) != proof.label_map():
        raise TeardownError(f"{proof.kind}: inspected ownership labels changed")
    return observed


def _running(observed: dict) -> bool:
    state = observed.get("State")
    running = state.get("Running") if isinstance(state, dict) else None
    if type(running) is not bool:
        raise TeardownError("container: running state is malformed")
    return running


def _require_no_consumer(proof: ResourceProof) -> None:
    try:
        consumers = pods_with_filter(proof.kind, proof.name)
    except Exception as exc:
        evidence = (
            _validated_teardown_evidence(exc.teardown_evidence)
            if isinstance(exc, TeardownError) else None
        )
        if evidence is None:
            evidence = _teardown_evidence(
                "CONSUMER_QUERY", proof.kind, _exception_cause_code(exc),
            )
        raise TeardownError(
            f"{proof.kind}: consumer observation failed", evidence=evidence,
        ) from None
    if not isinstance(consumers, list) or any(type(item) is not str for item in consumers):
        raise TeardownError(
            f"{proof.kind}: consumer observation is malformed",
            evidence=_teardown_evidence(
                "CONSUMER_QUERY", proof.kind, "MALFORMED_OUTPUT",
            ),
        )
    if consumers:
        raise TeardownError(
            f"{proof.kind}: resource has an unexpected consumer",
            evidence=_teardown_evidence(
                "CONSUMER_QUERY", proof.kind, "CONSUMER_PRESENT",
            ),
        )


def _require_absent(proof: ResourceProof) -> None:
    if _presence(proof.kind, proof.name) != 1:
        raise TeardownError(f"{proof.kind}: removal did not prove absence")


def _cleanup_container(proof: ResourceProof) -> None:
    observed = _recheck(proof)
    if observed is None:
        return
    if _running(observed):
        _checked("stop", "--time", "10", proof.identity, kind="container")
        observed = _recheck(proof)
        if observed is None:
            raise TeardownError("container: disappeared during the checked stop")
        if _running(observed):
            raise TeardownError("container: still running after the checked stop")
    observed = _recheck(proof)
    if observed is None:
        return
    if _running(observed):
        raise TeardownError("container: still running before removal")
    _checked("container", "rm", proof.identity, kind="container")
    _require_absent(proof)


def _cleanup_network(proof: ResourceProof) -> None:
    observed = _recheck(proof)
    if observed is None:
        return
    _require_no_consumer(proof)
    _checked("network", "rm", proof.identity, kind="network")
    _require_absent(proof)


def _cleanup_volume(proof: ResourceProof) -> None:
    observed = _recheck(proof)
    if observed is None:
        return
    _require_no_consumer(proof)
    _checked("volume", "rm", proof.name, kind="volume")
    _require_absent(proof)


def cleanup_proved(
    proofs: tuple[ResourceProof, ...] | list[ResourceProof], *, workload: object = None,
) -> None:
    """Remove only resources still matched by their saved exact identity."""
    require_process_exited(workload)
    by_kind: dict[str, ResourceProof] = {}
    for proof in proofs:
        if proof.kind not in _RESOURCE_KINDS or proof.kind in by_kind:
            raise TeardownError("cleanup proofs are malformed or ambiguous")
        by_kind[proof.kind] = proof
    for kind, action in (
        ("container", _cleanup_container),
        ("network", _cleanup_network),
        ("volume", _cleanup_volume),
    ):
        proof = by_kind.get(kind)
        if proof is not None:
            action(proof)


# ---------------------------------------------------------------------------
# Independent SigV4 client
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class S3Response:
    status: int
    body: bytes


class IndependentS3:
    """Minimal SigV4 S3 client used only as an independent test oracle."""

    def __init__(self, endpoint: str, region: str, access_key: str, secret_key: str):
        parsed = urllib.parse.urlsplit(endpoint)
        hostname, port = parsed.hostname, parsed.port
        if parsed.scheme not in ("http", "https") or not hostname or not port:
            raise AssertionError(f"invalid test endpoint: {endpoint}")
        self.endpoint = parsed
        self._hostname = hostname
        self._port = port
        self.region = region
        self.access_key = access_key
        self.secret_key = secret_key

    def _sign(self, method: str, path: str, host: str) -> dict[str, str]:
        now = time.gmtime()
        amz_date = time.strftime("%Y%m%dT%H%M%SZ", now)
        date = amz_date[:8]
        canonical_headers = (
            f"host:{host}\n"
            f"x-amz-content-sha256:{EMPTY_SHA256}\n"
            f"x-amz-date:{amz_date}\n"
        )
        signed_headers = "host;x-amz-content-sha256;x-amz-date"
        canonical_request = "\n".join([
            method, path, "", canonical_headers, signed_headers, EMPTY_SHA256,
        ])
        scope = f"{date}/{self.region}/s3/aws4_request"
        string_to_sign = "\n".join([
            "AWS4-HMAC-SHA256", amz_date, scope,
            hashlib.sha256(canonical_request.encode()).hexdigest(),
        ])

        def sign(key: bytes, message: str) -> bytes:
            return hmac.new(key, message.encode(), hashlib.sha256).digest()

        key = sign(("AWS4" + self.secret_key).encode(), date)
        key = sign(key, self.region)
        key = sign(key, "s3")
        key = sign(key, "aws4_request")
        signature = hmac.new(key, string_to_sign.encode(), hashlib.sha256).hexdigest()
        return {
            "Host": host,
            "x-amz-content-sha256": EMPTY_SHA256,
            "x-amz-date": amz_date,
            "Authorization": (
                f"AWS4-HMAC-SHA256 Credential={self.access_key}/{scope}, "
                f"SignedHeaders={signed_headers}, Signature={signature}"
            ),
            "Content-Length": "0",
            "Connection": "close",
        }

    def request(self, method: str, path: str) -> S3Response:
        host = self.endpoint.netloc
        headers = self._sign(method, path, host)
        if self.endpoint.scheme == "https":
            connection: http.client.HTTPConnection = http.client.HTTPSConnection(
                self._hostname, self._port, timeout=15
            )
        else:
            connection = http.client.HTTPConnection(
                self._hostname, self._port, timeout=15
            )
        try:
            connection.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
            for name, value in headers.items():
                connection.putheader(name, value)
            connection.endheaders()
            response = connection.getresponse()
            return S3Response(response.status, response.read())
        finally:
            connection.close()

    def list_buckets(self) -> tuple[str, ...]:
        response = self.request("GET", "/")
        if response.status != 200:
            raise AssertionError(f"ListBuckets failed with HTTP {response.status}")
        root = ET.fromstring(response.body)
        if root.tag.rsplit("}", 1)[-1] != "ListAllMyBucketsResult":
            raise ValueError("ListBuckets returned an unexpected XML document")
        names = []
        for element in root.iter():
            if element.tag.endswith("}Name") or element.tag == "Name":
                if element.text:
                    names.append(element.text)
        return tuple(names)

    def create_bucket(self, bucket: str) -> int:
        return self.request("PUT", "/" + bucket).status

    def delete_bucket(self, bucket: str) -> int:
        return self.request("DELETE", "/" + bucket).status

    def head_bucket(self, bucket: str) -> int:
        return self.request("HEAD", "/" + bucket).status


# ---------------------------------------------------------------------------
# Manager integration
# ---------------------------------------------------------------------------


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def unique_ports(count: int) -> list[int]:
    """Return ``count`` distinct free loopback port candidates."""
    values: list[int] = []
    while len(values) < count:
        candidate = free_port()
        if candidate not in values:
            values.append(candidate)
    return values


def held_port() -> tuple[int, socket.socket]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(1)
    return int(sock.getsockname()[1]), sock


def spec_for_id(fixture_id: str) -> FixtureSpec:
    return spec_for(fixture_id)


def external_spec() -> FixtureSpec:
    return parse_fixture_specs({"rustfs": {
        "provider": "external",
        "startup_timeout_seconds": 60,
        "settings": {
            "environment": [
                "FIXTURE_ENDPOINT",
                "FIXTURE_REGION",
                "FIXTURE_ACCESS_KEY",
                "FIXTURE_SECRET_KEY",
            ],
            "isolation": {"mode": "s3-bucket", "namespace_export": "FIXTURE_BUCKET"},
        },
        "readiness": {
            "type": "s3",
            "health_path": "/health",
            "endpoint": "${env.FIXTURE_ENDPOINT}",
            "region": "${env.FIXTURE_REGION}",
            "access_key": "${env.FIXTURE_ACCESS_KEY}",
            "secret_key": "${env.FIXTURE_SECRET_KEY}",
        },
        "exports": {
            "FIXTURE_ENDPOINT": "${env.FIXTURE_ENDPOINT}",
            "FIXTURE_REGION": "${env.FIXTURE_REGION}",
            "FIXTURE_BUCKET": "${namespace}",
            "FIXTURE_ACCESS_KEY": "${env.FIXTURE_ACCESS_KEY}",
            "FIXTURE_SECRET_KEY": "${env.FIXTURE_SECRET_KEY}",
        },
    }})["rustfs"]


@dataclass
class OwnedSetup:
    session: object
    manager: FixtureManager
    provider: PodmanComposeFixtureProvider
    state: Path
    repo: GitRepo
    records: list[dict]


@contextmanager
def owned_setup(
    tmp_path: Path,
    *,
    specs: list[FixtureSpec] | None = None,
    operation_id: str = "REAL-OP",
    port_supplier=None,
    runner=None,
    provider_clock=None,
):
    assert_runtime()
    repo = make_repo(tmp_path)
    state = tmp_path / "state"
    provider = PodmanComposeFixtureProvider(
        runner=runner if runner is not None else SubprocessPodmanRunner(),
        clock=provider_clock if provider_clock is not None else time.monotonic,
    )
    registry = FixtureRegistry({"podman-compose": provider}, v2_only={"podman-compose"})
    manager = FixtureManager(state_dir=state, registry=registry)
    specs = specs or [spec_for_id("rustfs")]
    with engine.single_runner(state):
        session = manager.prepare_v2(
            operation_id=operation_id,
            pr_id="FIXTURE-03-D",
            stage="CODE",
            fixture_ids=[spec.fixture_id for spec in specs],
            specs={spec.fixture_id: spec for spec in specs},
            selection=repo.selection(),
            attestor=RestrictedComposeCompiler(),
            allocator=TrustedBindingAllocator(
                port_supplier if port_supplier is not None else _real_ports
            ),
        )
        store = FixtureStore(state)
        records = []
        for instance_id in session._operation["instance_ids"]:
            record = store.read_instance(instance_id)
            assert record is not None
            records.append(record)
        setup = OwnedSetup(session, manager, provider, state, repo, records)
        try:
            yield setup
        finally:
            operation = session._operation
            if operation is not None and operation["phase"] == "READY":
                session.abort()


_USED_PORTS: set[int] = set()


def _real_ports(variables: tuple[str, ...]) -> list[int]:
    ports: list[int] = []
    while len(ports) < len(variables):
        candidate = free_port()
        if candidate in _USED_PORTS:
            continue
        _USED_PORTS.add(candidate)
        ports.append(candidate)
    return ports


def context_for(setup: OwnedSetup, record: dict, *, deadline: float | None = None):
    return setup.manager._context(
        record, record["context"]["timeout_seconds"], startup_deadline=deadline
    )


# ---------------------------------------------------------------------------
# Direct container harness for the borrowed external provider
# ---------------------------------------------------------------------------


class HarnessRustFS:
    """Start a disposable RustFS with plain Podman commands, not the provider."""

    def __init__(self, endpoint_port: int | None = None):
        self.suffix = unique_suffix()
        self.network = f"cg-harness-{self.suffix}-net"
        self.volume = f"cg-harness-{self.suffix}-data"
        self.container = f"cg-harness-{self.suffix}-rustfs"
        self.tempdir = Path(tempfile.mkdtemp(prefix="cg-harness-"))
        os.chmod(self.tempdir, 0o700)
        self.port = endpoint_port or free_port()
        self.console_port = free_port()
        self.access_key = "CG" + os.urandom(16).hex()
        self.secret_key = os.urandom(32).hex()
        self.env_file = self.tempdir / "env"
        self.env_file.write_text(
            f"RUSTFS_ACCESS_KEY={self.access_key}\nRUSTFS_SECRET_KEY={self.secret_key}\n"
        )
        os.chmod(self.env_file, 0o600)
        self.started = False
        self.marker = "harness-" + self.suffix
        self.proofs: list[ResourceProof] = []

    @property
    def endpoint(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> None:
        podman(
            "network", "create", "--driver", "bridge",
            "--label", f"{_TEST_MARKER_LABEL}={self.marker}",
            "--label", f"{_TEST_KIND_LABEL}=network",
            self.network,
        )
        self.proofs.append(capture_direct_proof("network", self.network, self.marker))
        podman(
            "volume", "create",
            "--label", f"{_TEST_MARKER_LABEL}={self.marker}",
            "--label", f"{_TEST_KIND_LABEL}=volume",
            self.volume,
        )
        self.proofs.append(capture_direct_proof("volume", self.volume, self.marker))
        image_id = json.loads(
            podman("image", "inspect", "--format", "json", CANONICAL_IMAGE).stdout
        )[0]["Id"]
        podman(
            "create", "--name", self.container, "--pull=never", "--image-volume=ignore",
            "--network", self.network, "--volume", f"{self.volume}:/data/rustfs0",
            "--env", "RUSTFS_VOLUMES=/data/rustfs0",
            "--env", "RUSTFS_ADDRESS=0.0.0.0:9000",
            "--env", "RUSTFS_CONSOLE_ADDRESS=0.0.0.0:9001",
            "--env", "RUSTFS_CONSOLE_ENABLE=true",
            "--env", "RUSTFS_OBS_LOGGER_LEVEL=warn",
            "--env-file", str(self.env_file),
            "--publish", f"127.0.0.1:{self.port}:9000/tcp",
            "--publish", f"127.0.0.1:{self.console_port}:9001/tcp",
            "--health-cmd", "CMD curl -f http://127.0.0.1:9000/health",
            "--health-interval", "2s", "--health-timeout", "2s",
            "--health-retries", "30", "--health-start-period", "5s",
            "--security-opt", "no-new-privileges", "--restart=no",
            "--label", f"{_TEST_MARKER_LABEL}={self.marker}",
            "--label", f"{_TEST_KIND_LABEL}=container",
            image_id,
        )
        self.proofs.append(capture_direct_proof("container", self.container, self.marker))
        podman("start", self.container)
        self.started = True
        self.wait_health()
        self.wait_s3_ready()

    def wait_s3_ready(
        self, timeout: float = 60.0, *,
        clock: Callable[[], float] | None = None,
        pause: Callable[[float], None] | None = None,
    ) -> None:
        """Wait for the disposable service's authenticated S3 API to respond."""
        now = clock or time.monotonic
        sleep = pause or time.sleep
        deadline = now() + timeout
        client = IndependentS3(
            self.endpoint, "us-east-1", self.access_key, self.secret_key
        )
        while True:
            try:
                client.list_buckets()
                return
            except (AssertionError, OSError):
                remaining = deadline - now()
                if remaining <= 0:
                    raise AssertionError("harness RustFS S3 did not become ready") from None
                sleep(min(0.5, remaining))

    def wait_health(self, timeout: float = 60.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=2)
                try:
                    connection.request("GET", "/health")
                    response = connection.getresponse()
                    response.read()
                    if 200 <= response.status < 300:
                        return
                finally:
                    connection.close()
            except OSError:
                pass
            time.sleep(1)
        raise AssertionError("harness RustFS did not become healthy")

    def alive(self) -> bool:
        return exists("container", self.container) == 0

    def cleanup(self) -> None:
        captured = {(proof.kind, proof.name) for proof in self.proofs}
        for kind, name in (
            ("container", self.container),
            ("network", self.network),
            ("volume", self.volume),
        ):
            if (kind, name) not in captured and _presence(kind, name) != 1:
                raise TeardownError(f"{kind}: unproved allocated resource is present")
        cleanup_proved(self.proofs)
        try:
            shutil.rmtree(self.tempdir)
        except FileNotFoundError:
            pass
        except OSError:
            raise TeardownError("private directory removal failed") from None
        try:
            self.tempdir.lstat()
        except FileNotFoundError:
            return
        except OSError:
            raise TeardownError("private directory absence could not be verified") from None
        else:
            raise TeardownError("private directory remains after removal")


class PodmanRunnerLike(Protocol):
    """Minimal structural runner boundary shared by the test-only delegates."""

    def run(self, argv, *, deadline: float) -> PodmanResult: ...


class FaultRunner:
    """Delegate to the real runner, failing a selected command prefix."""

    def __init__(self, runner: PodmanRunnerLike, *prefixes: tuple[str, ...]):
        self._runner = runner
        self._prefixes = prefixes
        self.failures = 0

    def run(self, argv, *, deadline: float) -> PodmanResult:
        for prefix in self._prefixes:
            if tuple(argv[:len(prefix)]) == prefix:
                self.failures += 1
                return PodmanResult(125)
        return self._runner.run(argv, deadline=deadline)


class RecordingRunner:
    """Transparent real runner that retains successful create acknowledgements."""

    def __init__(self, runner: PodmanRunnerLike):
        self._runner = runner
        self.acks: dict[tuple[str, str], bytes] = {}

    def run(self, argv, *, deadline: float) -> PodmanResult:
        command = tuple(argv)
        result = self._runner.run(command, deadline=deadline)
        if result.returncode != 0:
            return result
        if command[:2] == ("volume", "create"):
            self.acks[("volume", command[-1])] = result.stdout
        elif command[:2] == ("network", "create"):
            self.acks[("network", command[-1])] = result.stdout
        elif command[:1] == ("create",):
            for index, item in enumerate(command):
                if item == "--name" and index + 1 < len(command):
                    self.acks[("container", command[index + 1])] = result.stdout
                    break
        return result


class LoggingRunner:
    """Transparent real runner retained for command-log assertions."""

    def __init__(self, runner: PodmanRunnerLike):
        self._runner = runner
        self.commands: list[tuple[str, ...]] = []

    def run(self, argv, *, deadline: float) -> PodmanResult:
        command = tuple(argv)
        self.commands.append(command)
        return self._runner.run(command, deadline=deadline)

    def destructive(self) -> list[tuple[str, ...]]:
        return [
            command for command in self.commands
            if command[:1] in (("stop",), ("start",))
            or command[:2] in (
                ("container", "rm"), ("network", "rm"), ("volume", "rm"),
                ("volume", "create"), ("network", "create"), ("container", "create"),
            )
            or command[:1] == ("create",)
        ]


def assert_no_provider_destructive(recorder: LoggingRunner) -> None:
    """Fail on any provider destructive command recorded by the outer runner."""
    commands = recorder.destructive()
    if commands:
        raise AssertionError(f"provider issued destructive commands: {commands!r}")


class TamperRunner:
    """Delegate to the real runner, then overlay one selected result field."""

    def __init__(self, runner: PodmanRunnerLike, tamper):
        self._runner = runner
        self._tamper = tamper

    def run(self, argv, *, deadline: float) -> PodmanResult:
        command = tuple(argv)
        result = self._runner.run(command, deadline=deadline)
        replacement = self._tamper(command, result)
        return result if replacement is None else replacement


INSPECT_FIELD_MISSING = object()


@dataclass(frozen=True)
class InspectTamperHit:
    """Safe projections of one exact targeted container-inspection mutation."""

    command: tuple[str, ...]
    original_count: int
    altered_count: int
    original_id: str | None
    altered_id: str | None
    original_value: object
    altered_value: object
    original_digest: str
    altered_digest: str


def _inspect_field(entry: object, field: tuple[object, ...] | None) -> object:
    if field is None:
        return None
    value = entry
    for part in field:
        try:
            value = value[part]  # type: ignore[index]
        except (IndexError, KeyError, TypeError):
            return INSPECT_FIELD_MISSING
    return value


def make_inspect_tamper(
    *,
    kind: str,
    expected_name: str,
    expected_id: str,
    mutate,
    field: tuple[object, ...] | None = None,
    expected_original: object = None,
    expected_altered: object = None,
    altered_count: int = 1,
):
    """Build an exact, observable inspection mutation and its safe hit log.

    Only the allocated resource's successful one-object inspection is
    intercepted. Original evidence is decoded and validated before the
    separate altered document is produced, so a no-op or wrong-target
    mutation fails the test instead of manufacturing an UNCERTAIN outcome.
    """
    command = (kind, "inspect", "--format", "json", expected_name)
    hits: list[InspectTamperHit] = []

    def tamper(candidate, result):
        if candidate != command:
            return None
        if result.returncode != 0:
            raise AssertionError(
                f"targeted {command!r} failed with {result.returncode}"
            )
        try:
            original = json.loads(result.stdout)
        except (TypeError, ValueError) as exc:
            raise AssertionError(
                f"targeted {command!r} was not valid JSON: {exc}"
            ) from None
        if not isinstance(original, list) or len(original) != 1:
            raise AssertionError(
                f"targeted {command!r} did not return exactly one object"
            )
        entry = original[0]
        if not isinstance(entry, dict):
            raise AssertionError(f"targeted {command!r} object is malformed")
        if entry.get("Id") != expected_id:
            raise AssertionError(
                f"targeted {command!r} identity does not match the saved resource"
            )
        observed_name = entry.get("Name")
        if (
            not isinstance(observed_name, str)
            or observed_name.lstrip("/") != expected_name
        ):
            raise AssertionError(
                f"targeted {command!r} name does not match the allocation"
            )
        original_value = _inspect_field(entry, field)
        if field is not None and original_value != expected_original:
            raise AssertionError(
                f"targeted {command!r} original field does not match"
            )
        altered = copy.deepcopy(original)
        mutate(altered)
        if not isinstance(altered, list) or len(altered) != altered_count:
            raise AssertionError(
                f"targeted {command!r} altered object count is unexpected"
            )
        altered_entry = altered[0] if altered else None
        altered_id = (
            altered_entry.get("Id")
            if isinstance(altered_entry, dict)
            else None
        )
        altered_value = _inspect_field(altered_entry, field)
        if field is not None and altered_value != expected_altered:
            raise AssertionError(
                f"targeted {command!r} altered field does not match"
            )
        original_payload = json.dumps(
            original, sort_keys=True, separators=(",", ":")
        ).encode()
        altered_payload = json.dumps(
            altered, sort_keys=True, separators=(",", ":")
        ).encode()
        if original_payload == altered_payload:
            raise AssertionError(
                f"targeted {command!r} mutation did not change the response"
            )
        hits.append(InspectTamperHit(
            command=command,
            original_count=len(original),
            altered_count=len(altered),
            original_id=entry.get("Id"),
            altered_id=altered_id,
            original_value=original_value,
            altered_value=altered_value,
            original_digest=hashlib.sha256(original_payload).hexdigest(),
            altered_digest=hashlib.sha256(altered_payload).hexdigest(),
        ))
        return PodmanResult(0, json.dumps(altered).encode())

    return tamper, hits


def assert_exact_inspect_tamper(
    hits,
    commands,
    *,
    command: tuple[str, ...],
    original_id: str,
    field: tuple[object, ...] | None = None,
    expected_original: object = None,
    expected_altered: object = None,
    original_count: int = 1,
    altered_count: int = 1,
) -> None:
    """Require one targeted inspection and its specified altered response."""
    observed = [entry for entry in commands if entry == command]
    if len(observed) != 1:
        raise AssertionError(
            "exact target inspect command trace requires exactly one "
            f"{command!r}; observed {len(observed)}"
        )
    if len(hits) != 1:
        raise AssertionError(
            f"exact target inspect hits require exactly one {command!r}; "
            f"observed {len(hits)}"
        )
    hit = hits[0]
    if hit.command != command:
        raise AssertionError("targeted inspect hit command does not match")
    if hit.original_count != original_count:
        raise AssertionError(
            f"original inspect object count was {hit.original_count}, "
            f"expected {original_count}"
        )
    if hit.altered_count != altered_count:
        raise AssertionError(
            f"altered inspect object count was {hit.altered_count}, "
            f"expected {altered_count}"
        )
    if hit.original_id != original_id:
        raise AssertionError("original inspect identity does not match the saved ID")
    if field is not None:
        if hit.original_value != expected_original:
            raise AssertionError("original selected field does not match")
        if hit.altered_value != expected_altered:
            raise AssertionError("altered selected field does not match")
    if hit.original_digest == hit.altered_digest:
        raise AssertionError("original and altered inspect responses are identical")


def new_child_diagnostic_path(base: Path) -> Path:
    """Allocate one fresh private diagnostic destination under a test case."""
    directory = base / "child-diagnostics"
    if directory.is_symlink():
        raise AssertionError("child diagnostic directory must not be a symlink")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory.chmod(0o700)
    return directory / f"child-{os.urandom(16).hex()}.json"


def nested_gate_environment(
    fake_bin: Path, podman: Path, **overrides: str,
) -> dict[str, str]:
    """Build an isolated environment for a nested synthetic runtime gate.

    The parent process environment is never modified. The synthetic child
    must not inherit the outer check's artifact/evidence directory or its
    runtime-gate timeout override, and it selects the case's fake Podman.
    """
    environment = dict(os.environ)
    for name in (
        "CODEGRINDER_CHECK_ARTIFACT_DIR",
        "CODEGRINDER_FIXTURE_RUNTIME_EVIDENCE",
        "CODEGRINDER_FIXTURE_RUNTIME_TIMEOUT",
    ):
        environment.pop(name, None)
    environment["PATH"] = (
        str(fake_bin) + os.pathsep + environment.get("PATH", "/usr/bin:/bin")
    )
    environment["CODEGRINDER_PODMAN"] = str(podman)
    environment.update(overrides)
    return environment


def run_crash_child(
    *arguments: str,
    timeout: float = 180.0,
    stdin_payload: str | None = None,
    argv_sink: list[str] | None = None,
    diagnostic_path: Path | None = None,
) -> subprocess.CompletedProcess:
    """Run the separate crash child with this interpreter and test imports.

    Transient credentials travel only over bounded stdin. The exact child argv
    can be captured for an independent exposure assertion without changing
    the environment or the child's observable arguments.
    """
    command = [sys.executable, str(ROOT / "tests" / "fixture_crash_child.py"), *arguments]
    if diagnostic_path is not None:
        command.extend(["--diagnostic-file", str(diagnostic_path)])
    if argv_sink is not None:
        argv_sink.extend(command)
    result = subprocess.run(
        command, cwd=ROOT, capture_output=True, text=True, timeout=timeout,
        input=stdin_payload,
    )
    setattr(result, "child_diagnostic_path", diagnostic_path)
    return result


def crash_child_exit_error(
    fault: str, result: subprocess.CompletedProcess,
    diagnostic_path: Path | None = None,
) -> AssertionError:
    """Build a safe unexplained-child-exit assertion with validated evidence."""
    code = result.returncode
    path = diagnostic_path
    if path is None:
        candidate = getattr(result, "child_diagnostic_path", None)
        if isinstance(candidate, Path):
            path = candidate
    child = ChildDiagnostic(status="DIAGNOSTIC_UNAVAILABLE")
    if isinstance(path, Path):
        try:
            child = read_child_diagnostic(path, expected_exit_code=code)
        except ChildDiagnosticError:
            child = ChildDiagnostic(status="DIAGNOSTIC_UNAVAILABLE")
    if type(code) is int and -255 <= code <= 255:
        marker = child_exit_marker("runtime", code)
    else:
        marker = "RUNTIME_CHILD_EXIT_UNKNOWN"
    error = AssertionError(
        f"crash child for {fault} returned an unexpected status; "
        f"marker={marker}; {safe_child_summary(child)}"
    )
    if type(code) is int and -255 <= code <= 255:
        setattr(error, RUNTIME_CHILD_EXIT_ATTRIBUTE, code)
    if isinstance(path, Path):
        setattr(error, CHILD_DIAGNOSTIC_PATH_ATTRIBUTE, str(path))
    return error


def assert_crash_child_reached_hook(
    result: subprocess.CompletedProcess, fault: str, *,
    expected: int = 73, diagnostic_path: Path | None = None,
) -> None:
    if result.returncode != expected:
        raise crash_child_exit_error(fault, result, diagnostic_path)


def image_identity() -> dict:
    return json.loads(
        podman("image", "inspect", "--format", "json", CANONICAL_IMAGE).stdout
    )[0]


def container_image_chain(container: str) -> tuple[str, str]:
    inspected = inspect_json("container", container)
    return inspected["Image"], inspected["ImageDigest"]


def scratch_path(record: dict) -> Path:
    return Path(record["context"]["private_directory"])


def instance_id_for_operation(state: Path, operation_id: str) -> str:
    operation = FixtureStore(state).read_operation(operation_id)
    assert operation is not None
    return operation["instance_ids"][0]


def selection(repo: GitRepo) -> TrustedSourceSelection:
    return repo.selection()


def compose_file() -> str:
    return COMPOSE_FILE
