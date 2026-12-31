"""Deterministic proof tests for real-runtime test teardown.

These cases never contact Podman. They exercise the same command boundary as
the real gate with captured argv and prove that destructive cleanup requires a
fresh, exact identity rather than an allocated name.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

import fixture_runtime_support as support


class _Result:
    def __init__(self, returncode: int = 0, stdout: str = ""):
        self.returncode = returncode
        self.stdout = stdout


class FakeRuntime:
    def __init__(self):
        self.objects: dict[str, dict[str, dict]] = {
            "container": {}, "network": {}, "volume": {},
        }
        self.commands: list[tuple[str, ...]] = []
        self.consumers: dict[tuple[str, str], list[str]] = {}
        self.fail: set[tuple[str, ...]] = set()
        self.inspect_overrides: dict[tuple[str, str], object] = {}
        self.exists_overrides: dict[tuple[str, str], int] = {}
        self._sequence = 0

    def _identity(self) -> str:
        self._sequence += 1
        return f"{self._sequence:064x}"

    @staticmethod
    def _labels(command: tuple[str, ...]) -> dict[str, str]:
        labels: dict[str, str] = {}
        for index, item in enumerate(command):
            if item == "--label" and index + 1 < len(command):
                key, _, value = command[index + 1].partition("=")
                labels[key] = value
        return labels

    @staticmethod
    def _option(command: tuple[str, ...], name: str) -> str | None:
        for index, item in enumerate(command):
            if item == name and index + 1 < len(command):
                return command[index + 1]
        return None

    def exists(self, kind: str, name: str) -> int:
        override = self.exists_overrides.get((kind, name))
        if override is not None:
            return override
        return 0 if name in self.objects[kind] else 1

    def podman(self, *args: str, check: bool = True) -> _Result:
        command = tuple(args)
        self.commands.append(command)
        if any(command[:len(prefix)] == prefix for prefix in self.fail):
            if check:
                raise subprocess.CalledProcessError(125, command)
            return _Result(125)
        if command[:2] == ("image", "inspect"):
            return _Result(0, json.dumps([{"Id": "a" * 64}]))
        if len(command) >= 2 and command[1] == "inspect":
            kind, name = command[0], command[-1]
            if (kind, name) in self.inspect_overrides:
                value = self.inspect_overrides[(kind, name)]
                return _Result(0, value if isinstance(value, str) else json.dumps(value))
            return _Result(0, json.dumps([self.objects[kind][name]]))
        if command[:1] == ("stop",):
            identity = command[-1]
            for observed in self.objects["container"].values():
                if observed["Id"] == identity:
                    observed["State"]["Running"] = False
            return _Result()
        if command[:2] == ("container", "rm"):
            self._remove_by_identity("container", command[-1])
            return _Result()
        if command[:2] == ("network", "rm"):
            self._remove_by_identity("network", command[-1])
            return _Result()
        if command[:2] == ("volume", "rm"):
            self.objects["volume"].pop(command[-1], None)
            return _Result()
        if command[:2] == ("network", "create"):
            name = command[-1]
            self.objects["network"][name] = {
                "id": self._identity(), "name": name,
                "labels": self._labels(command),
            }
            return _Result()
        if command[:2] == ("volume", "create"):
            name = command[-1]
            self.objects["volume"][name] = {
                "Name": name, "Labels": self._labels(command),
            }
            return _Result()
        if command[:1] == ("create",):
            name = self._option(command, "--name")
            if name is None:
                raise AssertionError("container create lacks a name")
            identity = self._identity()
            self.objects["container"][name] = {
                "Id": identity, "Name": "/" + name,
                "Config": {"Labels": self._labels(command)},
                "State": {"Running": False},
            }
            return _Result(0, identity + "\n")
        if command[:1] == ("start",):
            self.objects["container"][command[-1]]["State"]["Running"] = True
            return _Result()
        if command[:1] == ("ps",):
            filter_value = self._option(command, "--filter") or ""
            kind, _, value = filter_value.partition("=")
            if kind not in ("container", "network", "volume") or not value:
                return _Result(125)
            return _Result(
                0,
                json.dumps([
                    {"Id": identifier} for identifier in self.pods(kind, value)
                ]),
            )
        return _Result()

    def pods(self, kind: str, value: str) -> list[str]:
        return list(self.consumers.get((kind, value), ()))

    def _remove_by_identity(self, kind: str, identity: str) -> None:
        name = next(
            (
                name for name, observed in self.objects[kind].items()
                if (observed.get("Id") if kind == "container" else observed.get("id"))
                == identity
            ),
            None,
        )
        if name is not None:
            del self.objects[kind][name]


def _labels(kind: str, marker: str = "marker-a") -> dict[str, str]:
    return {
        support._TEST_MARKER_LABEL: marker,
        support._TEST_KIND_LABEL: kind,
    }


def _observed(kind: str, name: str, identity: str, *, marker: str = "marker-a",
              running: bool = False, labels: dict[str, str] | None = None) -> dict:
    ownership = _labels(kind, marker) if labels is None else labels
    if kind == "container":
        return {
            "Id": identity,
            "Name": "/" + name,
            "Config": {"Labels": ownership},
            "State": {"Running": running},
        }
    if kind == "network":
        return {"id": identity, "name": name, "labels": ownership}
    return {"Name": name, "Labels": ownership}


def _install(monkeypatch, runtime: FakeRuntime) -> None:
    monkeypatch.setattr(support, "exists", runtime.exists)
    monkeypatch.setattr(support, "podman", runtime.podman)
    monkeypatch.setattr(support, "pods_with_filter", runtime.pods)


def _direct_proof(runtime: FakeRuntime, kind: str, name: str, identity: str,
                  *, marker: str = "marker-a") -> support.ResourceProof:
    runtime.objects[kind][name] = _observed(
        kind, name, identity, marker=marker, running=kind == "container"
    )
    return support.capture_direct_proof(kind, name, marker)


def _destructive(runtime: FakeRuntime) -> list[tuple[str, ...]]:
    return [
        command for command in runtime.commands
        if command[:1] == ("stop",)
        or command[:2] in (
            ("container", "rm"), ("network", "rm"), ("volume", "rm"),
        )
    ]


def _record() -> dict:
    return {
        "operation_id": "OP",
        "fixture_id": "rustfs",
        "instance_id": "I" * 32,
        "topology_digest": "a" * 64,
        "binding_digest": "b" * 64,
        "binding": {
            "container_name": "cg-owned-container",
            "network_name": "cg-owned-network",
            "volume_name": "cg-owned-volume",
        },
    }


def _provider_labels(record: dict, kind: str, token: str) -> dict[str, str]:
    return {
        "codegrinder.fixture.operation": record["operation_id"],
        "codegrinder.fixture.fixture": record["fixture_id"],
        "codegrinder.fixture.instance": record["instance_id"],
        "codegrinder.fixture.topology": record["topology_digest"],
        "codegrinder.fixture.binding": record["binding_digest"],
        "codegrinder.fixture.kind": kind,
        "codegrinder.fixture.token": token,
    }


def _provider_receipt(kind: str, name: str, identity: str, token: str) -> dict:
    return {
        "version": 2,
        "resources": [
            {"kind": kind, "name": name, "id": identity, "token": token}
        ],
        "pending": None,
    }


def test_positive_cleanup_uses_exact_identity_and_is_repeatable(monkeypatch):
    runtime = FakeRuntime()
    _install(monkeypatch, runtime)
    container = _direct_proof(runtime, "container", "cg-test-container", "1" * 64)
    network = _direct_proof(runtime, "network", "cg-test-network", "2" * 64)
    volume = _direct_proof(runtime, "volume", "cg-test-volume", "cg-test-volume")

    support.cleanup_proved((container, network, volume))

    assert _destructive(runtime) == [
        ("stop", "--time", "10", "1" * 64),
        ("container", "rm", "1" * 64),
        ("network", "rm", "2" * 64),
        ("volume", "rm", "cg-test-volume"),
    ]
    assert runtime.objects == {"container": {}, "network": {}, "volume": {}}
    before = list(runtime.commands)
    support.cleanup_proved((container, network, volume))
    assert _destructive(runtime) == [
        command for command in before if command[:1] == ("stop",)
        or command[:2] in (
            ("container", "rm"), ("network", "rm"), ("volume", "rm"),
        )
    ]
    support.cleanup_proved((container, network, volume))


def test_mismatched_container_identity_issues_no_destructive_command(monkeypatch):
    runtime = FakeRuntime()
    _install(monkeypatch, runtime)
    proof = _direct_proof(runtime, "container", "cg-test-container", "1" * 64)
    runtime.objects["container"]["cg-test-container"]["Id"] = "9" * 64

    with pytest.raises(support.TeardownError, match="container: inspected identity changed"):
        support.cleanup_proved((proof,))
    assert _destructive(runtime) == []
    assert "cg-test-container" in runtime.objects["container"]


def test_mismatched_network_identity_issues_no_destructive_command(monkeypatch):
    runtime = FakeRuntime()
    _install(monkeypatch, runtime)
    proof = _direct_proof(runtime, "network", "cg-test-network", "2" * 64)
    runtime.objects["network"]["cg-test-network"]["id"] = "8" * 64

    with pytest.raises(support.TeardownError, match="network: inspected identity changed"):
        support.cleanup_proved((proof,))
    assert _destructive(runtime) == []
    assert "cg-test-network" in runtime.objects["network"]


def test_wrong_volume_marker_or_receipt_token_is_refused(monkeypatch):
    runtime = FakeRuntime()
    _install(monkeypatch, runtime)
    proof = _direct_proof(runtime, "volume", "cg-test-volume", "cg-test-volume")
    runtime.objects["volume"]["cg-test-volume"]["Labels"][
        support._TEST_MARKER_LABEL
    ] = "marker-b"

    with pytest.raises(support.TeardownError, match="volume: inspected ownership labels changed"):
        support.cleanup_proved((proof,))
    assert _destructive(runtime) == []

    record = _record()
    token = "c" * 32
    name = record["binding"]["volume_name"]
    runtime.objects = {"container": {}, "network": {}, "volume": {}}
    runtime.commands.clear()
    runtime.objects["volume"][name] = _observed(
        "volume", name, name, labels=_provider_labels(record, "volume", token)
    )
    receipt = _provider_receipt("volume", name, name, token)
    proofs = support.capture_provider_proofs(record, receipt=receipt)
    runtime.objects["volume"][name]["Labels"][
        "codegrinder.fixture.token"
    ] = "d" * 32
    with pytest.raises(support.TeardownError, match="volume: inspected ownership labels changed"):
        support.cleanup_proved(proofs)
    assert _destructive(runtime) == []


def test_capture_provider_rejects_receipt_and_label_mismatch(monkeypatch):
    runtime = FakeRuntime()
    _install(monkeypatch, runtime)
    record = _record()
    token = "c" * 32
    name = record["binding"]["volume_name"]
    runtime.objects["volume"][name] = _observed(
        "volume", name, name, labels=_provider_labels(record, "volume", token)
    )
    receipt = _provider_receipt("volume", name, name, token)

    captured = support.capture_provider_proofs(record, receipt=receipt)
    volume = next(proof for proof in captured if proof.kind == "volume")
    assert volume.identity == name
    assert volume.label_map()["codegrinder.fixture.token"] == token

    wrong_id = dict(receipt)
    wrong_id["resources"] = [dict(receipt["resources"][0], id="f" * 64)]
    with pytest.raises(support.TeardownError, match="volume: inspected identity does not match"):
        support.capture_provider_proofs(record, receipt=wrong_id)

    wrong_token = _provider_receipt("volume", name, name, "e" * 32)
    with pytest.raises(support.TeardownError, match="volume: inspected ownership labels do not match"):
        support.capture_provider_proofs(record, receipt=wrong_token)

    runtime.objects["volume"][name]["Labels"][
        "codegrinder.fixture.operation"
    ] = "FOREIGN"
    with pytest.raises(support.TeardownError, match="volume: inspected ownership labels do not match"):
        support.capture_provider_proofs(record, receipt=receipt)


def test_absent_initial_proof_refuses_later_name_reuse(monkeypatch):
    runtime = FakeRuntime()
    _install(monkeypatch, runtime)
    record = _record()
    token = "c" * 32
    receipt = {
        "version": 2,
        "resources": [],
        "pending": {
            "kind": "volume", "name": record["binding"]["volume_name"], "token": token,
        },
    }
    proofs = support.capture_provider_proofs(record, receipt=receipt)
    assert all(proof.identity is None for proof in proofs)

    name = record["binding"]["volume_name"]
    runtime.objects["volume"][name] = _observed(
        "volume", name, name, labels=_labels("volume")
    )
    with pytest.raises(support.TeardownError, match="volume: absent proof name is now present"):
        support.cleanup_proved(proofs)
    assert _destructive(runtime) == []
    assert name in runtime.objects["volume"]


@pytest.mark.parametrize(
    "override",
    [[], ["not-an-object"], "not-json", None],
    ids=["zero", "multi-or-malformed", "invalid-json", "null"],
)
def test_ambiguous_or_malformed_inspection_is_refused(monkeypatch, override):
    runtime = FakeRuntime()
    _install(monkeypatch, runtime)
    proof = _direct_proof(runtime, "volume", "cg-test-volume", "cg-test-volume")
    observed = runtime.objects["volume"]["cg-test-volume"]
    if override is None:
        override = [observed, observed]
    elif override == []:
        override = []
    runtime.inspect_overrides[("volume", "cg-test-volume")] = override

    with pytest.raises(support.TeardownError, match="volume: inspection"):
        support.cleanup_proved((proof,))
    assert _destructive(runtime) == []


@pytest.mark.parametrize("status", [2, 125, -1])
def test_inconclusive_presence_is_refused(monkeypatch, status):
    runtime = FakeRuntime()
    _install(monkeypatch, runtime)
    proof = _direct_proof(runtime, "volume", "cg-test-volume", "cg-test-volume")
    runtime.exists_overrides[("volume", "cg-test-volume")] = status

    with pytest.raises(support.TeardownError, match="volume: presence query"):
        support.cleanup_proved((proof,))
    assert _destructive(runtime) == []


def test_unexpected_network_attachment_or_volume_consumer_is_refused(monkeypatch):
    runtime = FakeRuntime()
    _install(monkeypatch, runtime)
    network = _direct_proof(runtime, "network", "cg-test-network", "2" * 64)
    runtime.consumers[("network", "cg-test-network")] = ["a" * 64]
    with pytest.raises(support.TeardownError, match="network: resource has an unexpected consumer"):
        support.cleanup_proved((network,))
    assert _destructive(runtime) == []

    runtime = FakeRuntime()
    _install(monkeypatch, runtime)
    volume = _direct_proof(runtime, "volume", "cg-test-volume", "cg-test-volume")
    runtime.consumers[("volume", "cg-test-volume")] = ["b" * 64]
    with pytest.raises(support.TeardownError, match="volume: resource has an unexpected consumer"):
        support.cleanup_proved((volume,))
    assert _destructive(runtime) == []


def test_consumer_query_nonzero_failure_reaches_guard_and_retains_only_safe_cause(monkeypatch):
    runtime = FakeRuntime()
    _install(monkeypatch, runtime)
    network = _direct_proof(runtime, "network", "cg-test-network", "2" * 64)
    secret = "secret-consumer-query-sentinel"
    queries: list[tuple[str, str]] = []

    def failing_pods_with_filter(kind: str, value: str):
        queries.append((kind, value))
        raise subprocess.CalledProcessError(
            125,
            ["podman", "ps", "-a", "--filter", f"{kind}={value}", "--format", "json"],
            output=secret,
            stderr=secret,
        )

    monkeypatch.setattr(support, "pods_with_filter", failing_pods_with_filter)
    with pytest.raises(support.TeardownError, match="network: consumer observation failed") as caught:
        support.cleanup_proved((network,))

    evidence = getattr(caught.value, "teardown_evidence", None)
    assert evidence is not None
    assert tuple(evidence) == ("CONSUMER_QUERY", "network", "COMMAND_NONZERO")
    assert queries == [("network", "cg-test-network")]
    assert _destructive(runtime) == []
    assert "cg-test-network" in runtime.objects["network"]
    assert secret not in str(caught.value)
    assert secret not in repr(evidence)
    assert "cg-test-network" not in repr(evidence)
    assert caught.value.__cause__ is None
    assert caught.value.__suppress_context__ is True


@pytest.mark.parametrize("kind", ["network", "volume"])
@pytest.mark.parametrize(("fault", "expected"), [
    ("launch", "COMMAND_LAUNCH"),
    ("timeout", "COMMAND_TIMEOUT"),
    ("signal", "COMMAND_SIGNALED"),
    ("nonzero", "COMMAND_NONZERO"),
    ("invalid-json", "MALFORMED_OUTPUT"),
    ("wrong-shape", "MALFORMED_OUTPUT"),
    ("wrong-id-type", "MALFORMED_OUTPUT"),
    ("unrelated", "UNRESOLVED"),
])
def test_consumer_query_failure_taxonomy_preserves_refusal_without_raw_text(
    monkeypatch, kind, fault, expected,
):
    runtime = FakeRuntime()
    monkeypatch.setattr(support, "exists", runtime.exists)
    monkeypatch.setattr(support, "podman", runtime.podman)
    name = f"cg-test-{kind}"
    identity = name if kind == "volume" else "2" * 64
    proof = _direct_proof(runtime, kind, name, identity)
    secret = "secret-query-taxonomy-sentinel"
    real_podman = runtime.podman

    def faulty_podman(*args, check=True):
        if args[:1] == ("ps",):
            command = ["podman", *args]
            if fault == "launch":
                raise OSError(secret)
            if fault == "timeout":
                raise subprocess.TimeoutExpired(command, 1, output=secret, stderr=secret)
            if fault == "signal":
                raise subprocess.CalledProcessError(-9, command, output=secret, stderr=secret)
            if fault == "nonzero":
                raise subprocess.CalledProcessError(125, command, output=secret, stderr=secret)
            if fault == "invalid-json":
                return _Result(0, secret + "{not-json")
            if fault == "wrong-shape":
                return _Result(0, json.dumps({"Id": identity, "secret": secret}))
            if fault == "wrong-id-type":
                return _Result(0, json.dumps([{"Id": 7, "secret": secret}]))
            raise RuntimeError(secret)
        return real_podman(*args, check=check)

    monkeypatch.setattr(support, "podman", faulty_podman)
    with pytest.raises(
        support.TeardownError, match=f"{kind}: consumer observation failed",
    ) as caught:
        support.cleanup_proved((proof,))

    evidence = caught.value.teardown_evidence
    assert evidence == support.TeardownEvidence(
        "CONSUMER_QUERY", kind, expected,
    )
    assert _destructive(runtime) == []
    assert name in runtime.objects[kind]
    assert secret not in str(caught.value)
    assert secret not in repr(evidence)
    assert name not in repr(evidence)
    assert caught.value.__cause__ is None
    assert caught.value.__suppress_context__ is True


def test_sigint_during_consumer_query_propagates_without_deletion(monkeypatch):
    runtime = FakeRuntime()
    _install(monkeypatch, runtime)
    volume = _direct_proof(
        runtime, "volume", "cg-test-volume", "cg-test-volume",
    )

    def interrupt(kind: str, value: str):
        raise KeyboardInterrupt()

    monkeypatch.setattr(support, "pods_with_filter", interrupt)
    with pytest.raises(KeyboardInterrupt):
        support.cleanup_proved((volume,))
    assert _destructive(runtime) == []
    assert "cg-test-volume" in runtime.objects["volume"]


def test_consumer_query_empty_list_allows_exact_proved_removal(monkeypatch):
    runtime = FakeRuntime()
    monkeypatch.setattr(support, "exists", runtime.exists)
    monkeypatch.setattr(support, "podman", runtime.podman)
    network = _direct_proof(runtime, "network", "cg-test-network", "2" * 64)
    volume = _direct_proof(
        runtime, "volume", "cg-test-volume", "cg-test-volume",
    )
    runtime.commands.clear()

    support.cleanup_proved((network, volume))

    network_query = (
        "ps", "-a", "--filter", "network=cg-test-network", "--format", "json",
    )
    volume_query = (
        "ps", "-a", "--filter", "volume=cg-test-volume", "--format", "json",
    )
    assert [command for command in runtime.commands if command[:1] == ("ps",)] == [
        network_query, volume_query,
    ]
    network_remove = ("network", "rm", "2" * 64)
    volume_remove = ("volume", "rm", "cg-test-volume")
    assert _destructive(runtime) == [network_remove, volume_remove]
    assert runtime.commands.index(network_query) < runtime.commands.index(network_remove)
    assert runtime.commands.index(volume_query) < runtime.commands.index(volume_remove)
    assert runtime.objects == {"container": {}, "network": {}, "volume": {}}


@pytest.mark.parametrize("kind", ["network", "volume"])
def test_consumer_query_nonempty_list_refuses_with_safe_code(monkeypatch, kind):
    runtime = FakeRuntime()
    monkeypatch.setattr(support, "exists", runtime.exists)
    monkeypatch.setattr(support, "podman", runtime.podman)
    name = f"cg-test-{kind}"
    identity = name if kind == "volume" else "2" * 64
    proof = _direct_proof(runtime, kind, name, identity)
    runtime.consumers[(kind, name)] = ["a" * 64]

    with pytest.raises(
        support.TeardownError,
        match=f"{kind}: resource has an unexpected consumer",
    ) as caught:
        support.cleanup_proved((proof,))
    assert caught.value.teardown_evidence == support.TeardownEvidence(
        "CONSUMER_QUERY", kind, "CONSUMER_PRESENT",
    )
    assert _destructive(runtime) == []
    assert name in runtime.objects[kind]


def test_consumer_query_malformed_list_refuses_with_safe_code(monkeypatch):
    runtime = FakeRuntime()
    _install(monkeypatch, runtime)
    network = _direct_proof(runtime, "network", "cg-test-network", "2" * 64)
    monkeypatch.setattr(
        support, "pods_with_filter", lambda kind, value: ["a" * 64, 7],
    )

    with pytest.raises(
        support.TeardownError, match="network: consumer observation is malformed",
    ) as caught:
        support.cleanup_proved((network,))
    assert caught.value.teardown_evidence == support.TeardownEvidence(
        "CONSUMER_QUERY", "network", "MALFORMED_OUTPUT",
    )
    assert _destructive(runtime) == []


@pytest.mark.parametrize(("fault", "expected"), [
    ("launch", "COMMAND_LAUNCH"),
    ("timeout", "COMMAND_TIMEOUT"),
    ("nonzero", "COMMAND_NONZERO"),
    ("signal", "COMMAND_SIGNALED"),
    ("shape", "MALFORMED_OUTPUT"),
    ("unrelated", "UNRESOLVED"),
])
def test_presence_query_failure_taxonomy_refuses_before_deletion(
    monkeypatch, fault, expected,
):
    runtime = FakeRuntime()
    _install(monkeypatch, runtime)
    volume = _direct_proof(
        runtime, "volume", "cg-test-volume", "cg-test-volume",
    )
    secret = "secret-presence-taxonomy-sentinel"

    def faulty_exists(kind: str, name: str):
        if fault == "launch":
            raise OSError(secret)
        if fault == "timeout":
            raise subprocess.TimeoutExpired(["podman"], 1, output=secret)
        if fault == "nonzero":
            return 125
        if fault == "signal":
            return -1
        if fault == "shape":
            return secret
        raise RuntimeError(secret)

    monkeypatch.setattr(support, "exists", faulty_exists)
    with pytest.raises(
        support.TeardownError, match="volume: presence query",
    ) as caught:
        support.cleanup_proved((volume,))

    assert caught.value.teardown_evidence == support.TeardownEvidence(
        "PRESENCE", "volume", expected,
    )
    assert _destructive(runtime) == []
    assert secret not in str(caught.value)
    assert secret not in repr(caught.value.teardown_evidence)


@pytest.mark.parametrize(("fault", "expected"), [
    ("launch", "COMMAND_LAUNCH"),
    ("timeout", "COMMAND_TIMEOUT"),
    ("nonzero", "COMMAND_NONZERO"),
    ("signal", "COMMAND_SIGNALED"),
    ("invalid-json", "MALFORMED_OUTPUT"),
    ("wrong-shape", "MALFORMED_OUTPUT"),
    ("unrelated", "UNRESOLVED"),
])
def test_inspection_query_failure_taxonomy_preserves_refusal(
    monkeypatch, fault, expected,
):
    runtime = FakeRuntime()
    _install(monkeypatch, runtime)
    network = _direct_proof(runtime, "network", "cg-test-network", "2" * 64)
    secret = "secret-inspect-taxonomy-sentinel"
    real_podman = runtime.podman

    def faulty_podman(*args, check=True):
        if args[:2] == ("network", "inspect"):
            command = ["podman", *args]
            if fault == "launch":
                raise OSError(secret)
            if fault == "timeout":
                raise subprocess.TimeoutExpired(command, 1, output=secret)
            if fault == "nonzero":
                return _Result(125)
            if fault == "signal":
                return _Result(-9)
            if fault == "invalid-json":
                return _Result(0, secret + "{not-json")
            if fault == "wrong-shape":
                return _Result(0, json.dumps({"secret": secret}))
            raise RuntimeError(secret)
        return real_podman(*args, check=check)

    monkeypatch.setattr(support, "podman", faulty_podman)
    with pytest.raises(
        support.TeardownError, match="network: inspection",
    ) as caught:
        support.cleanup_proved((network,))

    assert caught.value.teardown_evidence == support.TeardownEvidence(
        "INSPECT", "network", expected,
    )
    assert _destructive(runtime) == []
    assert secret not in str(caught.value)
    assert secret not in repr(caught.value.teardown_evidence)


@pytest.mark.parametrize(("fault", "expected"), [
    ("launch", "COMMAND_LAUNCH"),
    ("timeout", "COMMAND_TIMEOUT"),
    ("nonzero", "COMMAND_NONZERO"),
    ("signal", "COMMAND_SIGNALED"),
    ("shape", "MALFORMED_OUTPUT"),
    ("unrelated", "UNRESOLVED"),
])
def test_checked_command_failure_taxonomy_preserves_refusal(
    monkeypatch, fault, expected,
):
    runtime = FakeRuntime()
    monkeypatch.setattr(support, "exists", runtime.exists)
    monkeypatch.setattr(support, "podman", runtime.podman)
    network = _direct_proof(runtime, "network", "cg-test-network", "2" * 64)
    secret = "secret-command-taxonomy-sentinel"
    real_podman = runtime.podman
    attempts: list[tuple[str, ...]] = []

    def faulty_podman(*args, check=True):
        if args[:2] == ("network", "rm"):
            attempts.append(tuple(args))
            command = ["podman", *args]
            if fault == "launch":
                raise OSError(secret)
            if fault == "timeout":
                raise subprocess.TimeoutExpired(command, 1, output=secret)
            if fault == "nonzero":
                return _Result(125)
            if fault == "signal":
                return _Result(-9)
            if fault == "shape":
                return _Result(secret)
            raise RuntimeError(secret)
        return real_podman(*args, check=check)

    monkeypatch.setattr(support, "podman", faulty_podman)
    with pytest.raises(
        support.TeardownError, match="network: command",
    ) as caught:
        support.cleanup_proved((network,))

    assert caught.value.teardown_evidence == support.TeardownEvidence(
        "COMMAND", "network", expected,
    )
    assert attempts == [("network", "rm", "2" * 64)]
    assert _destructive(runtime) == []
    assert "cg-test-network" in runtime.objects["network"]
    assert secret not in str(caught.value)
    assert secret not in repr(caught.value.teardown_evidence)


def test_failed_stop_removal_or_still_running_state_never_reports_success(monkeypatch):
    runtime = FakeRuntime()
    _install(monkeypatch, runtime)
    proof = _direct_proof(runtime, "container", "cg-test-container", "1" * 64)
    runtime.fail.add(("stop",))
    with pytest.raises(support.TeardownError, match="stop: command failed"):
        support.cleanup_proved((proof,))
    assert ("container", "rm", "1" * 64) not in runtime.commands
    assert "cg-test-container" in runtime.objects["container"]

    runtime = FakeRuntime()
    _install(monkeypatch, runtime)
    proof = _direct_proof(runtime, "volume", "cg-test-volume", "cg-test-volume")
    runtime.fail.add(("volume", "rm"))
    with pytest.raises(support.TeardownError, match="volume: command failed"):
        support.cleanup_proved((proof,))
    assert "cg-test-volume" in runtime.objects["volume"]

    runtime = FakeRuntime()
    _install(monkeypatch, runtime)
    proof = _direct_proof(runtime, "container", "cg-test-container", "1" * 64)
    runtime.objects["container"]["cg-test-container"]["State"]["Running"] = "yes"
    with pytest.raises(support.TeardownError, match="container: running state is malformed"):
        support.cleanup_proved((proof,))
    assert _destructive(runtime) == []


def test_process_identity_must_be_proven_exited_before_teardown(monkeypatch):
    runtime = FakeRuntime()
    _install(monkeypatch, runtime)
    proof = _direct_proof(runtime, "volume", "cg-test-volume", "cg-test-volume")

    with pytest.raises(support.TeardownError, match="workload process has not exited"):
        support.cleanup_proved((proof,), workload={"pid": 1})
    assert _destructive(runtime) == []
    assert "cg-test-volume" in runtime.objects["volume"]


@pytest.mark.parametrize(
    ("failure", "health_failure", "expected_destructive"),
    [
        (("network", "create"), False, 0),
        (("volume", "create"), False, 1),
        (("create",), False, 2),
        (("start",), False, 3),
        (None, True, 4),
    ],
    ids=["network-create", "volume-create", "container-create", "start", "health"],
)
def test_harness_partial_creation_cleans_only_proved_resources(
    monkeypatch, failure, health_failure, expected_destructive,
):
    runtime = FakeRuntime()
    _install(monkeypatch, runtime)
    if failure is not None:
        runtime.fail.add(failure)
    if health_failure:
        def failing_health(_harness, timeout=60.0):
            raise AssertionError("harness health wait failed")
        monkeypatch.setattr(support.HarnessRustFS, "wait_health", failing_health)

    harness = support.HarnessRustFS()
    with pytest.raises((subprocess.CalledProcessError, AssertionError)):
        harness.start()
    captured = {proof.kind: proof for proof in harness.proofs}
    harness.cleanup()

    assert runtime.objects == {"container": {}, "network": {}, "volume": {}}
    destructive = _destructive(runtime)
    assert len(destructive) == expected_destructive
    container = captured.get("container")
    network = captured.get("network")
    volume = captured.get("volume")
    for command in destructive:
        if command[:1] == ("stop",):
            assert container is not None
            assert command[-1] == container.identity
        elif command[:2] == ("container", "rm"):
            assert container is not None
            assert command[-1] == container.identity
        elif command[:2] == ("network", "rm"):
            assert network is not None
            assert command[-1] == network.identity
        elif command[:2] == ("volume", "rm"):
            assert volume is not None
            assert command[-1] == volume.name
        else:  # pragma: no cover - guarded by the command filter
            raise AssertionError(command)


def test_harness_start_waits_for_authenticated_s3_after_http_health(monkeypatch):
    runtime = FakeRuntime()
    _install(monkeypatch, runtime)
    events: list[str] = []
    monkeypatch.setattr(
        support.HarnessRustFS, "wait_health",
        lambda self, timeout=60.0: events.append("health"),
    )
    harness = support.HarnessRustFS()

    class DelayedS3:
        def __init__(self, endpoint, region, access_key, secret_key):
            assert (endpoint, region, access_key, secret_key) == (
                harness.endpoint, "us-east-1", harness.access_key, harness.secret_key
            )

        def list_buckets(self):
            events.append("list")
            if events.count("list") == 1:
                raise AssertionError("ListBuckets failed with HTTP 503")
            return ()

    monkeypatch.setattr(support, "IndependentS3", DelayedS3)
    monkeypatch.setattr(support.time, "sleep", lambda seconds: events.append("pause"))

    try:
        harness.start()
        assert events == ["health", "list", "pause", "list"]
        assert harness.started
        assert {proof.kind for proof in harness.proofs} == {
            "container", "network", "volume"
        }
        assert _destructive(runtime) == []
    finally:
        harness.cleanup()
    assert runtime.objects == {"container": {}, "network": {}, "volume": {}}


def test_harness_s3_readiness_expires_without_admission_or_unproved_cleanup(monkeypatch):
    runtime = FakeRuntime()
    _install(monkeypatch, runtime)
    events: list[str] = []
    monkeypatch.setattr(
        support.HarnessRustFS, "wait_health",
        lambda self, timeout=60.0: events.append("health"),
    )
    harness = support.HarnessRustFS()
    tick = [0.0]

    class UnreadyS3:
        def __init__(self, endpoint, region, access_key, secret_key):
            assert (endpoint, region, access_key, secret_key) == (
                harness.endpoint, "us-east-1", harness.access_key, harness.secret_key
            )

        def list_buckets(self):
            events.append("list")
            raise OSError("temporary transport failure")

    def pause(seconds):
        assert 0 < seconds <= 0.5
        tick[0] += seconds
        events.append("pause")

    original_wait = support.HarnessRustFS.wait_s3_ready
    monkeypatch.setattr(support, "IndependentS3", UnreadyS3)
    monkeypatch.setattr(
        support.HarnessRustFS, "wait_s3_ready",
        lambda self: original_wait(
            self, timeout=1.0, clock=lambda: tick[0], pause=pause
        ),
    )

    with pytest.raises(AssertionError, match="harness RustFS S3 did not become ready"):
        harness.start()
    assert events == ["health", "list", "pause", "list", "pause", "list"]
    assert tick[0] == 1.0
    assert harness.started
    assert len(harness.proofs) == 3
    assert _destructive(runtime) == []
    harness.cleanup()
    assert runtime.objects == {"container": {}, "network": {}, "volume": {}}


@pytest.mark.parametrize(
    ("status", "body", "error"),
    [
        (503, b"", "ListBuckets failed with HTTP 503"),
        (200, b"<broken", "unclosed token"),
        (200, b"<Health/>", "unexpected XML document"),
    ],
)
def test_independent_s3_requires_http_200_list_buckets_xml(
    monkeypatch, status, body, error,
):
    client = support.IndependentS3("http://127.0.0.1:1", "us-east-1", "a", "b")
    requests = []

    def response(method, path):
        requests.append((method, path))
        return support.S3Response(status, body)

    monkeypatch.setattr(client, "request", response)
    with pytest.raises((AssertionError, ValueError, support.ET.ParseError), match=error):
        client.list_buckets()
    assert requests == [("GET", "/")]


def test_independent_s3_accepts_parsed_list_buckets_document(monkeypatch):
    client = support.IndependentS3("http://127.0.0.1:1", "us-east-1", "a", "b")
    requests = []

    def response(method, path):
        requests.append((method, path))
        return support.S3Response(
            200,
            b'<ListAllMyBucketsResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
            b"<Buckets><Bucket><Name>cg-present</Name></Bucket></Buckets>"
            b"</ListAllMyBucketsResult>",
        )

    monkeypatch.setattr(client, "request", response)
    assert client.list_buckets() == ("cg-present",)
    assert requests == [("GET", "/")]


def test_harness_failed_stop_retains_credentials_until_exact_retry(monkeypatch):
    runtime = FakeRuntime()
    _install(monkeypatch, runtime)
    harness = support.HarnessRustFS()
    proof = _direct_proof(runtime, "container", harness.container, "1" * 64,
                          marker=harness.marker)
    harness.proofs.append(proof)
    runtime.fail.add(("stop",))

    with pytest.raises(support.TeardownError, match="stop: command failed"):
        harness.cleanup()
    assert ("stop", "--time", "10", proof.identity) in runtime.commands
    assert _destructive(runtime) == [("stop", "--time", "10", proof.identity)]
    assert harness.container in runtime.objects["container"]
    assert harness.proofs == [proof]
    assert harness.tempdir.is_dir() and harness.env_file.is_file()

    runtime.fail.clear()
    harness.cleanup()
    assert harness.container not in runtime.objects["container"]
    assert not os.path.lexists(harness.tempdir)
    destructive = _destructive(runtime)
    assert destructive[-2:] == [
        ("stop", "--time", "10", proof.identity),
        ("container", "rm", proof.identity),
    ]
    harness.cleanup()
    assert _destructive(runtime) == destructive


@pytest.mark.parametrize("kind", ["network", "volume", "container"])
def test_harness_uncaptured_created_resource_refuses_before_deletion(monkeypatch, kind):
    runtime = FakeRuntime()
    _install(monkeypatch, runtime)
    harness = support.HarnessRustFS()
    original_capture = support.capture_direct_proof
    hits = []

    def fail_selected(observed_kind, name, marker):
        if observed_kind == kind:
            assert name == getattr(harness, kind)
            assert name in runtime.objects[kind]
            hits.append((observed_kind, name))
            raise support.TeardownError("injected proof capture failure")
        return original_capture(observed_kind, name, marker)

    monkeypatch.setattr(support, "capture_direct_proof", fail_selected)
    with pytest.raises(support.TeardownError, match="injected proof capture failure"):
        harness.start()
    assert hits == [(kind, getattr(harness, kind))]
    assert kind not in {proof.kind for proof in harness.proofs}
    assert getattr(harness, kind) in runtime.objects[kind]

    with pytest.raises(
        support.TeardownError, match="unproved allocated resource is present",
    ) as caught:
        harness.cleanup()
    assert caught.value.teardown_evidence == support.TeardownEvidence(
        "PROOF", kind, "UNPROVED_RESOURCE_PRESENT",
    )
    assert _destructive(runtime) == []
    assert harness.tempdir.is_dir() and harness.env_file.is_file()
    assert getattr(harness, kind) in runtime.objects[kind]
    assert getattr(harness, kind) not in str(caught.value)
    assert getattr(harness, kind) not in repr(caught.value.teardown_evidence)

    del runtime.objects[kind][getattr(harness, kind)]
    harness.cleanup()
    assert runtime.objects == {"container": {}, "network": {}, "volume": {}}
    assert not os.path.lexists(harness.tempdir)


def test_harness_unproved_foreign_exact_name_is_never_deleted(monkeypatch):
    runtime = FakeRuntime()
    _install(monkeypatch, runtime)
    harness = support.HarnessRustFS()
    runtime.objects["network"][harness.network] = _observed(
        "network", harness.network, "f" * 64, marker="foreign"
    )

    with pytest.raises(
        support.TeardownError, match="unproved allocated resource is present",
    ) as caught:
        harness.cleanup()
    assert caught.value.teardown_evidence == support.TeardownEvidence(
        "PROOF", "network", "UNPROVED_RESOURCE_PRESENT",
    )
    assert _destructive(runtime) == []
    assert runtime.objects["network"][harness.network]["id"] == "f" * 64
    assert harness.tempdir.is_dir() and harness.env_file.is_file()
    assert harness.network not in str(caught.value)
    assert "f" * 64 not in repr(caught.value.teardown_evidence)
    del runtime.objects["network"][harness.network]
    harness.cleanup()


@pytest.mark.parametrize("status", [2, 125, -1])
def test_harness_unknown_unproved_name_presence_retains_credentials(monkeypatch, status):
    runtime = FakeRuntime()
    _install(monkeypatch, runtime)
    harness = support.HarnessRustFS()
    runtime.exists_overrides[("container", harness.container)] = status

    with pytest.raises(support.TeardownError, match="presence query") as caught:
        harness.cleanup()
    expected = "COMMAND_SIGNALED" if status < 0 else "COMMAND_NONZERO"
    assert caught.value.teardown_evidence == support.TeardownEvidence(
        "PRESENCE", "container", expected,
    )
    assert _destructive(runtime) == []
    assert harness.tempdir.is_dir() and harness.env_file.is_file()
    assert harness.container not in str(caught.value)
    del runtime.exists_overrides[("container", harness.container)]
    harness.cleanup()
    assert not os.path.lexists(harness.tempdir)


@pytest.mark.parametrize("failure", ["raise", "noop", "missing"])
def test_harness_local_removal_failure_is_visible_and_retryable(monkeypatch, failure):
    runtime = FakeRuntime()
    _install(monkeypatch, runtime)
    harness = support.HarnessRustFS()
    proof = _direct_proof(runtime, "volume", harness.volume, harness.volume,
                          marker=harness.marker)
    harness.proofs.append(proof)
    real_rmtree = shutil.rmtree
    calls = []

    def faulty_rmtree(path, *, ignore_errors=False):
        calls.append((path, ignore_errors))
        if failure == "raise" and not ignore_errors:
            raise OSError("injected local removal fault")
        if failure == "missing":
            raise FileNotFoundError(path)

    monkeypatch.setattr(support.shutil, "rmtree", faulty_rmtree)
    with pytest.raises(support.TeardownError, match="private directory"):
        harness.cleanup()
    assert calls == [(harness.tempdir, False)]
    assert runtime.objects["volume"] == {}
    assert harness.tempdir.is_dir()
    destructive = _destructive(runtime)
    assert destructive == [("volume", "rm", proof.name)]

    monkeypatch.setattr(support.shutil, "rmtree", real_rmtree)
    harness.cleanup()
    assert not os.path.lexists(harness.tempdir)
    assert _destructive(runtime) == destructive


@pytest.mark.parametrize("removal", ["noop", "missing"])
def test_harness_inconclusive_absence_after_resource_cleanup_is_retryable(
    monkeypatch, removal,
):
    runtime = FakeRuntime()
    _install(monkeypatch, runtime)
    harness = support.HarnessRustFS()
    proof = _direct_proof(runtime, "volume", harness.volume, harness.volume,
                          marker=harness.marker)
    harness.proofs.append(proof)
    real_rmtree = shutil.rmtree
    real_lstat = os.lstat
    removal_hits = []
    query_hits = []

    def faulty_rmtree(path, *, ignore_errors=False):
        removal_hits.append((path, ignore_errors))
        if removal == "missing":
            raise FileNotFoundError(path)

    def faulty_lstat(path, *args, **kwargs):
        if os.fspath(path) == os.fspath(harness.tempdir):
            query_hits.append(os.fspath(path))
            raise PermissionError("injected private directory query fault")
        return real_lstat(path, *args, **kwargs)

    try:
        with monkeypatch.context() as fault:
            fault.setattr(support.shutil, "rmtree", faulty_rmtree)
            fault.setattr(support.os, "lstat", faulty_lstat)
            caught = None
            try:
                harness.cleanup()
            except support.TeardownError as error:
                caught = error

        assert removal_hits == [(harness.tempdir, False)]
        assert query_hits and all(
            path == os.fspath(harness.tempdir) for path in query_hits
        )
        assert runtime.objects["volume"] == {}
        destructive = _destructive(runtime)
        assert destructive == [("volume", "rm", proof.name)]
        assert real_lstat(harness.tempdir)
        assert real_lstat(harness.env_file)
        assert harness.proofs == [proof]
        assert caught is not None, "inconclusive private directory query reported success"
        assert query_hits == [os.fspath(harness.tempdir)]
        assert "private directory" in str(caught)
        assert harness.secret_key not in str(caught)

        harness.cleanup()
        with pytest.raises(FileNotFoundError):
            real_lstat(harness.tempdir)
        assert _destructive(runtime) == destructive
    finally:
        real_rmtree(harness.tempdir, ignore_errors=True)


class _TraceRunner:
    """Return successful inert results without touching any resource."""

    def run(self, argv, *, deadline: float):
        return support.PodmanResult(0, b"[]")


def test_r10_outer_recorder_rejects_only_the_synthetic_destructive_command():
    query_only = support.LoggingRunner(_TraceRunner())
    query_only.run(("ps", "-a"), deadline=0)
    support.assert_no_provider_destructive(query_only)

    destructive = ("container", "rm", "a" * 64)
    recorder = support.LoggingRunner(_TraceRunner())
    recorder.run(("ps", "-a"), deadline=0)
    recorder.run(destructive, deadline=0)
    with pytest.raises(AssertionError) as caught:
        support.assert_no_provider_destructive(recorder)
    assert str(caught.value) == f"provider issued destructive commands: {[destructive]!r}"
    assert recorder.destructive() == [destructive]


def test_unlabelled_harness_proves_exact_create_identity_and_cleans(monkeypatch):
    runtime = FakeRuntime()
    _install(monkeypatch, runtime)
    monkeypatch.setattr(
        support.HarnessRustFS, "wait_health",
        lambda self, timeout=60.0: None,
    )
    monkeypatch.setattr(
        support.HarnessRustFS, "wait_s3_ready",
        lambda self: None,
    )
    harness = support.UnlabelledRustFS()
    try:
        harness.start()
        assert harness.container_id is not None
        assert harness.create_acknowledgement == harness.container_id
        assert runtime.objects["container"][harness.container]["Id"] == harness.container_id
        assert runtime.objects["container"][harness.container]["Config"]["Labels"] == {}
        container_proof = next(
            proof for proof in harness.proofs if proof.kind == "container"
        )
        assert container_proof.identity == harness.container_id
        assert container_proof.label_map() == {}
        assert _destructive(runtime) == []
    finally:
        harness.cleanup()
    assert runtime.objects == {"container": {}, "network": {}, "volume": {}}
    assert not os.path.lexists(harness.tempdir)


def test_unlabelled_harness_setup_failure_before_proof_never_deletes(monkeypatch):
    runtime = FakeRuntime()
    _install(monkeypatch, runtime)
    harness = support.UnlabelledRustFS()
    real_capture = support.capture_unlabelled_container_proof
    hits = []

    def fail_capture(name, identifier):
        hits.append((name, identifier))
        raise support.TeardownError("injected unlabelled proof failure")

    monkeypatch.setattr(support, "capture_unlabelled_container_proof", fail_capture)
    with pytest.raises(support.TeardownError, match="injected unlabelled proof failure"):
        harness.start()
    assert hits and hits[0][0] == harness.container
    assert harness.container_id is None
    assert harness.container in runtime.objects["container"]
    assert _destructive(runtime) == []

    with pytest.raises(
        support.TeardownError, match="unproved allocated resource is present",
    ) as caught:
        harness.cleanup()
    assert caught.value.teardown_evidence == support.TeardownEvidence(
        "PROOF", "container", "UNPROVED_RESOURCE_PRESENT",
    )
    assert _destructive(runtime) == []
    assert harness.container in runtime.objects["container"]
    assert harness.container not in str(caught.value)
    assert harness.tempdir.is_dir() and harness.env_file.is_file()

    # A changed inspect identity is refused by proof capture as well.
    del runtime.objects["container"][harness.container]
    monkeypatch.setattr(support, "capture_unlabelled_container_proof", real_capture)
    with pytest.raises(support.TeardownError, match="inspected identity is malformed"):
        support.capture_unlabelled_container_proof(harness.container, "not-an-id")
    assert _destructive(runtime) == []
    del runtime.objects["network"][harness.network]
    del runtime.objects["volume"][harness.volume]
    harness.cleanup()
    assert not os.path.lexists(harness.tempdir)


def _neutralize_readiness(monkeypatch):
    monkeypatch.setattr(
        support.HarnessRustFS, "wait_health",
        lambda self, *args, **kwargs: None,
    )
    monkeypatch.setattr(
        support.HarnessRustFS, "wait_s3_ready",
        lambda self, *args, **kwargs: None,
    )


def _wrap_podman_results(monkeypatch, transform):
    real_podman = support.podman

    def wrapper(*args, check=True):
        result = real_podman(*args, check=check)
        replacement = transform(tuple(args), result)
        return result if replacement is None else replacement

    monkeypatch.setattr(support, "podman", wrapper)


def _mutate_container_inspect(mutate):
    def transform(command, result):
        if command[:2] != ("container", "inspect"):
            return None
        if result.returncode != 0:
            return None
        entries = json.loads(result.stdout)
        mutate(entries[0])
        return _Result(0, json.dumps(entries))

    return transform


@pytest.mark.parametrize("form", ["bare", "slash"])
def test_unlabelled_harness_accepts_exact_bare_and_slashed_name(
    monkeypatch, form,
):
    runtime = FakeRuntime()
    _install(monkeypatch, runtime)
    _neutralize_readiness(monkeypatch)
    if form == "bare":
        _wrap_podman_results(monkeypatch, _mutate_container_inspect(
            lambda entry: entry.__setitem__(
                "Name", entry["Name"].lstrip("/"),
            ),
        ))
    harness = support.UnlabelledRustFS()
    try:
        harness.start()
        assert harness.container_id is not None
        assert harness.create_acknowledgement == harness.container_id
        container_proof = next(
            proof for proof in harness.proofs if proof.kind == "container"
        )
        assert container_proof.name == harness.container
        assert container_proof.identity == harness.container_id
        assert container_proof.label_map() == {}
        assert ("start", harness.container) in runtime.commands
        assert runtime.objects["container"][harness.container]["State"]["Running"]
    finally:
        harness.cleanup()
    assert runtime.objects == {"container": {}, "network": {}, "volume": {}}
    assert not os.path.lexists(harness.tempdir)


@pytest.mark.parametrize("ack_form", ["with-lf", "without-lf"])
def test_unlabelled_harness_accepts_exact_create_acknowledgement(
    monkeypatch, ack_form,
):
    runtime = FakeRuntime()
    _install(monkeypatch, runtime)
    _neutralize_readiness(monkeypatch)

    def transform(command, result):
        if command[:1] == ("create",) and ack_form == "without-lf":
            return _Result(0, result.stdout.rstrip("\n"))
        return None

    _wrap_podman_results(monkeypatch, transform)
    harness = support.UnlabelledRustFS()
    try:
        harness.start()
        assert harness.create_acknowledgement == harness.container_id
        assert harness.create_acknowledgement is not None
        assert len(harness.create_acknowledgement) == 64
        assert harness.create_acknowledgement == (
            harness.create_acknowledgement.lower()
        )
    finally:
        harness.cleanup()
    assert runtime.objects == {"container": {}, "network": {}, "volume": {}}
    assert not os.path.lexists(harness.tempdir)


@pytest.mark.parametrize(
    ("case", "mutate"),
    [
        ("wrong-name", lambda entry, name: entry.__setitem__(
            "Name", "wrong-secret-r14-name",
        )),
        ("double-slash", lambda entry, name: entry.__setitem__(
            "Name", "//" + name,
        )),
        ("suffix", lambda entry, name: entry.__setitem__(
            "Name", "/" + name + "-suffix",
        )),
        ("malformed-type", lambda entry, name: entry.__setitem__(
            "Name", None,
        )),
        ("missing-name", lambda entry, name: entry.pop("Name")),
    ],
)
def test_unlabelled_harness_rejects_non_exact_container_names(
    monkeypatch, case, mutate,
):
    runtime = FakeRuntime()
    _install(monkeypatch, runtime)
    _neutralize_readiness(monkeypatch)
    harness = support.UnlabelledRustFS()
    _wrap_podman_results(monkeypatch, _mutate_container_inspect(
        lambda entry: mutate(entry, harness.container),
    ))
    with pytest.raises(support.TeardownError) as caught:
        harness.start()
    expected_cause = (
        "MALFORMED_OUTPUT"
        if case in ("malformed-type", "missing-name")
        else "IDENTITY_MISMATCH"
    )
    assert support.r14_setup_failure(caught.value) == (
        "CONTAINER_NAME", expected_cause,
    )
    assert caught.value.teardown_evidence is None
    assert "create acknowledgement" not in str(caught.value)
    assert harness.container_id is None
    assert "container" not in {proof.kind for proof in harness.proofs}
    assert harness.container in runtime.objects["container"]
    assert ("start", harness.container) not in runtime.commands
    assert "wrong-secret-r14-name" not in str(caught.value)
    with pytest.raises(
        support.TeardownError, match="unproved allocated resource is present",
    ) as refusal:
        harness.cleanup()
    assert refusal.value.teardown_evidence == support.TeardownEvidence(
        "PROOF", "container", "UNPROVED_RESOURCE_PRESENT",
    )
    assert _destructive(runtime) == []
    assert set(runtime.objects["container"]) == {harness.container}
    assert harness.container in runtime.objects["container"]
    assert set(runtime.objects["network"]) == {harness.network}
    assert set(runtime.objects["volume"]) == {harness.volume}
    assert harness.tempdir.is_dir() and harness.env_file.is_file()
    assert harness.secret_key not in str(refusal.value)


def test_unlabelled_proof_rejects_double_slash_name(monkeypatch):
    runtime = FakeRuntime()
    _install(monkeypatch, runtime)
    harness = support.UnlabelledRustFS()
    runtime.objects["container"][harness.container] = {
        "Id": "b" * 64,
        "Name": "//" + harness.container,
        "Config": {"Labels": {}},
        "State": {"Running": False},
    }
    assert support._observed_name(
        "container", {"Name": "//" + harness.container},
    ) == "//" + harness.container
    with pytest.raises(
        support.TeardownError, match="inspected name does not match the allocation",
    ):
        support.capture_unlabelled_container_proof(
            harness.container, "b" * 64,
        )
    assert _destructive(runtime) == []
    del runtime.objects["container"][harness.container]
    harness.cleanup()
    assert not os.path.lexists(harness.tempdir)


@pytest.mark.parametrize(
    ("case", "render"),
    [
        ("leading-space", lambda raw: " " + raw),
        ("trailing-space", lambda raw: raw.rstrip("\n") + " \n"),
        ("crlf", lambda raw: raw.rstrip("\n") + "\r\n"),
        ("extra-line", lambda raw: raw + "secret-ack-sentinel\n"),
        ("double-newline", lambda raw: raw + "\n"),
        ("partial", lambda raw: raw[:63]),
        ("uppercase", lambda raw: "A" * 64 + "\n"),
        ("nonhex", lambda raw: "g" * 64 + "\n"),
        ("empty", lambda raw: ""),
    ],
)
def test_unlabelled_harness_rejects_malformed_create_acknowledgement(
    monkeypatch, case, render,
):
    runtime = FakeRuntime()
    _install(monkeypatch, runtime)
    _neutralize_readiness(monkeypatch)
    harness = support.UnlabelledRustFS()

    def transform(command, result):
        if command[:1] == ("create",):
            return _Result(0, render(result.stdout))
        return None

    _wrap_podman_results(monkeypatch, transform)
    with pytest.raises(
        support.TeardownError, match="create acknowledgement is malformed",
    ) as caught:
        harness.start()
    assert support.r14_setup_failure(caught.value) == (
        "CREATE_ACK", "MALFORMED_OUTPUT",
    )
    assert harness.create_acknowledgement is None
    assert harness.container_id is None
    assert "container" not in {proof.kind for proof in harness.proofs}
    assert ("start", harness.container) not in runtime.commands
    assert "secret-ack-sentinel" not in str(caught.value)
    with pytest.raises(
        support.TeardownError, match="unproved allocated resource is present",
    ) as refusal:
        harness.cleanup()
    assert refusal.value.teardown_evidence == support.TeardownEvidence(
        "PROOF", "container", "UNPROVED_RESOURCE_PRESENT",
    )
    assert _destructive(runtime) == []
    assert set(runtime.objects["container"]) == {harness.container}
    assert set(runtime.objects["network"]) == {harness.network}
    assert set(runtime.objects["volume"]) == {harness.volume}
    assert harness.tempdir.is_dir() and harness.env_file.is_file()


def test_unlabelled_harness_rejects_wrong_create_identity(monkeypatch):
    runtime = FakeRuntime()
    _install(monkeypatch, runtime)
    _neutralize_readiness(monkeypatch)
    harness = support.UnlabelledRustFS()

    def transform(command, result):
        if command[:1] == ("create",):
            return _Result(0, "e" * 64 + "\n")
        return None

    _wrap_podman_results(monkeypatch, transform)
    with pytest.raises(
        support.TeardownError,
        match="create acknowledgement does not match inspected identity",
    ) as caught:
        harness.start()
    assert support.r14_setup_failure(caught.value) == (
        "CREATE_ID", "IDENTITY_MISMATCH",
    )
    assert harness.create_acknowledgement == "e" * 64
    assert harness.container_id is None
    assert "container" not in {proof.kind for proof in harness.proofs}
    assert ("start", harness.container) not in runtime.commands
    with pytest.raises(
        support.TeardownError, match="unproved allocated resource is present",
    ):
        harness.cleanup()
    assert _destructive(runtime) == []
    assert set(runtime.objects["container"]) == {harness.container}
    assert harness.tempdir.is_dir() and harness.env_file.is_file()


def test_unlabelled_harness_rejects_malformed_inspected_identity(monkeypatch):
    runtime = FakeRuntime()
    _install(monkeypatch, runtime)
    _neutralize_readiness(monkeypatch)
    harness = support.UnlabelledRustFS()
    _wrap_podman_results(monkeypatch, _mutate_container_inspect(
        lambda entry: entry.__setitem__("Id", "not-an-id"),
    ))
    with pytest.raises(
        support.TeardownError, match="inspected identity is malformed",
    ) as caught:
        harness.start()
    assert support.r14_setup_failure(caught.value) == (
        "CONTAINER_ID", "MALFORMED_OUTPUT",
    )
    assert harness.container_id is None
    assert "container" not in {proof.kind for proof in harness.proofs}
    with pytest.raises(
        support.TeardownError, match="unproved allocated resource is present",
    ):
        harness.cleanup()
    assert _destructive(runtime) == []
    assert set(runtime.objects["container"]) == {harness.container}
    assert set(runtime.objects["network"]) == {harness.network}
    assert set(runtime.objects["volume"]) == {harness.volume}
    assert harness.tempdir.is_dir() and harness.env_file.is_file()


@pytest.mark.parametrize("failure", ["nonzero", "malformed"])
def test_unlabelled_harness_rejects_failed_container_inspection(
    monkeypatch, failure,
):
    runtime = FakeRuntime()
    _install(monkeypatch, runtime)
    _neutralize_readiness(monkeypatch)
    harness = support.UnlabelledRustFS()
    if failure == "nonzero":
        runtime.fail.add(("container", "inspect"))
        expected_cause = "COMMAND_NONZERO"
    else:
        _wrap_podman_results(monkeypatch, lambda command, result: (
            _Result(0, "not-json") if command[:2] == (
                "container", "inspect",
            ) else None
        ))
        expected_cause = "MALFORMED_OUTPUT"
    with pytest.raises(support.TeardownError) as caught:
        harness.start()
    assert support.r14_setup_failure(caught.value) == (
        "CONTAINER_INSPECT", expected_cause,
    )
    assert harness.container_id is None
    assert "container" not in {proof.kind for proof in harness.proofs}
    assert ("start", harness.container) not in runtime.commands
    with pytest.raises(
        support.TeardownError, match="unproved allocated resource is present",
    ):
        harness.cleanup()
    assert _destructive(runtime) == []
    assert set(runtime.objects["container"]) == {harness.container}
    assert set(runtime.objects["network"]) == {harness.network}
    assert set(runtime.objects["volume"]) == {harness.volume}
    assert harness.tempdir.is_dir() and harness.env_file.is_file()


def test_unlabelled_harness_rejects_changed_identity_before_proof(monkeypatch):
    runtime = FakeRuntime()
    _install(monkeypatch, runtime)
    _neutralize_readiness(monkeypatch)
    harness = support.UnlabelledRustFS()
    inspections = {"count": 0}

    def transform(command, result):
        if command[:2] != ("container", "inspect") or result.returncode != 0:
            return None
        inspections["count"] += 1
        if inspections["count"] == 2:
            entries = json.loads(result.stdout)
            entries[0]["Id"] = "9" * 64
            return _Result(0, json.dumps(entries))
        return None

    _wrap_podman_results(monkeypatch, transform)
    with pytest.raises(support.TeardownError) as caught:
        harness.start()
    assert support.r14_setup_failure(caught.value) == (
        "CONTAINER_PROOF", "PROOF_UNAVAILABLE",
    )
    assert inspections["count"] == 2
    assert harness.container_id is None
    assert "container" not in {proof.kind for proof in harness.proofs}
    assert ("start", harness.container) not in runtime.commands
    with pytest.raises(
        support.TeardownError, match="unproved allocated resource is present",
    ):
        harness.cleanup()
    assert _destructive(runtime) == []
    assert set(runtime.objects["container"]) == {harness.container}
    assert set(runtime.objects["network"]) == {harness.network}
    assert set(runtime.objects["volume"]) == {harness.volume}
    assert harness.tempdir.is_dir() and harness.env_file.is_file()


def _install_setup_point_fault(
    monkeypatch, runtime, harness, point, secret,
):
    original_capture = support.capture_direct_proof

    def capture_fault(kind, name, marker):
        if (point == "NETWORK_PROOF" and kind == "network") or (
            point == "VOLUME_PROOF" and kind == "volume"
        ) or (
            point == "CONTAINER_PROOF" and kind == "container"
            and isinstance(harness, support.HarnessRustFS)
            and not isinstance(harness, support.UnlabelledRustFS)
        ):
            raise support.TeardownError(secret)
        return original_capture(kind, name, marker)

    if point in ("NETWORK_PROOF", "VOLUME_PROOF") or (
        point == "CONTAINER_PROOF"
        and not isinstance(harness, support.UnlabelledRustFS)
    ):
        monkeypatch.setattr(support, "capture_direct_proof", capture_fault)
        return "PROOF_UNAVAILABLE"
    if point == "CONTAINER_PROOF":
        def unlabelled_fault(name, identifier):
            raise support.TeardownError(secret)

        monkeypatch.setattr(
            support, "capture_unlabelled_container_proof",
            unlabelled_fault,
        )
        return "PROOF_UNAVAILABLE"
    if point == "NETWORK_CREATE":
        runtime.fail.add(("network", "create"))
        return "COMMAND_NONZERO"
    if point == "VOLUME_CREATE":
        runtime.fail.add(("volume", "create"))
        return "COMMAND_NONZERO"
    if point == "IMAGE_INSPECT":
        runtime.fail.add(("image", "inspect"))
        return "COMMAND_NONZERO"
    if point == "IMAGE_ID":
        _wrap_podman_results(monkeypatch, lambda command, result: (
            _Result(0, json.dumps([{"Id": "bad-" + secret}]))
            if command[:2] == ("image", "inspect") else None
        ))
        return "MALFORMED_OUTPUT"
    if point == "CONTAINER_CREATE":
        runtime.fail.add(("create",))
        return "COMMAND_NONZERO"
    if point == "CREATE_ACK":
        _wrap_podman_results(monkeypatch, lambda command, result: (
            _Result(0, "bad-" + secret)
            if command[:1] == ("create",) else None
        ))
        return "MALFORMED_OUTPUT"
    if point == "CONTAINER_INSPECT":
        _wrap_podman_results(monkeypatch, lambda command, result: (
            _Result(0, "bad-" + secret)
            if command[:2] == ("container", "inspect") else None
        ))
        return "MALFORMED_OUTPUT"
    if point == "CONTAINER_ID":
        _wrap_podman_results(monkeypatch, _mutate_container_inspect(
            lambda entry: entry.__setitem__("Id", "bad-" + secret),
        ))
        return "MALFORMED_OUTPUT"
    if point == "CONTAINER_NAME":
        _wrap_podman_results(monkeypatch, _mutate_container_inspect(
            lambda entry: entry.__setitem__(
                "Name", "//" + harness.container,
            ),
        ))
        return "IDENTITY_MISMATCH"
    if point == "CREATE_ID":
        _wrap_podman_results(monkeypatch, lambda command, result: (
            _Result(0, "e" * 64 + "\n")
            if command[:1] == ("create",) else None
        ))
        return "IDENTITY_MISMATCH"
    if point == "CONTAINER_START":
        runtime.fail.add(("start",))
        return "COMMAND_NONZERO"
    if point == "HEALTH":
        monkeypatch.setattr(
            support.HarnessRustFS, "wait_health",
            lambda self, *args, **kwargs: (_ for _ in ()).throw(
                AssertionError(secret)
            ),
        )
        return "UNRESOLVED"
    if point == "S3_READY":
        monkeypatch.setattr(
            support.HarnessRustFS, "wait_s3_ready",
            lambda self, *args, **kwargs: (_ for _ in ()).throw(
                AssertionError(secret)
            ),
        )
        return "UNRESOLVED"
    raise AssertionError(f"unhandled point: {point}")


@pytest.mark.parametrize(
    ("harness_kind", "point", "refused", "destructive_count"),
    [
        ("harness", "NETWORK_CREATE", None, 0),
        ("harness", "NETWORK_PROOF", "network", 0),
        ("harness", "VOLUME_CREATE", None, 1),
        ("harness", "VOLUME_PROOF", "volume", 0),
        ("harness", "IMAGE_INSPECT", None, 2),
        ("harness", "IMAGE_ID", None, 2),
        ("harness", "CONTAINER_CREATE", None, 2),
        ("harness", "CONTAINER_PROOF", "container", 0),
        ("harness", "CONTAINER_START", None, 3),
        ("harness", "HEALTH", None, 4),
        ("harness", "S3_READY", None, 4),
        ("unlabelled", "NETWORK_CREATE", None, 0),
        ("unlabelled", "NETWORK_PROOF", "network", 0),
        ("unlabelled", "VOLUME_CREATE", None, 1),
        ("unlabelled", "VOLUME_PROOF", "volume", 0),
        ("unlabelled", "IMAGE_INSPECT", None, 2),
        ("unlabelled", "IMAGE_ID", None, 2),
        ("unlabelled", "CONTAINER_CREATE", None, 2),
        ("unlabelled", "CREATE_ACK", "container", 0),
        ("unlabelled", "CONTAINER_INSPECT", "container", 0),
        ("unlabelled", "CONTAINER_ID", "container", 0),
        ("unlabelled", "CONTAINER_NAME", "container", 0),
        ("unlabelled", "CREATE_ID", "container", 0),
        ("unlabelled", "CONTAINER_PROOF", "container", 0),
        ("unlabelled", "CONTAINER_START", None, 3),
        ("unlabelled", "HEALTH", None, 4),
        ("unlabelled", "S3_READY", None, 4),
    ],
)
def test_harness_setup_points_record_fixed_safe_evidence(
    monkeypatch, harness_kind, point, refused, destructive_count,
):
    runtime = FakeRuntime()
    _install(monkeypatch, runtime)
    _neutralize_readiness(monkeypatch)
    harness = (
        support.HarnessRustFS()
        if harness_kind == "harness"
        else support.UnlabelledRustFS()
    )
    secret = "secret-r14-setup-point-sentinel"
    expected_cause = _install_setup_point_fault(
        monkeypatch, runtime, harness, point, secret,
    )
    with pytest.raises(BaseException) as caught:
        harness.start()
    assert support.r14_setup_failure(caught.value) == (
        point, expected_cause,
    )
    if point in (
        "IMAGE_ID", "CREATE_ACK", "CONTAINER_INSPECT",
        "CONTAINER_ID", "CONTAINER_NAME", "CREATE_ID",
    ):
        assert secret not in str(caught.value)
    assert secret not in repr(getattr(caught.value, "teardown_evidence", None))
    assert secret not in repr(support.r14_setup_failure(caught.value))
    expected_started = point in ("HEALTH", "S3_READY")
    assert harness.started is expected_started
    if point in ("HEALTH", "S3_READY", "CONTAINER_START"):
        assert ("start", harness.container) in runtime.commands
    else:
        assert ("start", harness.container) not in runtime.commands

    if refused is not None:
        with pytest.raises(
            support.TeardownError,
            match="unproved allocated resource is present",
        ) as cleanup:
            harness.cleanup()
        assert cleanup.value.teardown_evidence == support.TeardownEvidence(
            "PROOF", refused, "UNPROVED_RESOURCE_PRESENT",
        )
        assert _destructive(runtime) == []
        assert harness.tempdir.is_dir() and harness.env_file.is_file()
        assert harness.secret_key not in str(cleanup.value)
        if refused == "container":
            assert set(runtime.objects["container"]) == {harness.container}
            assert set(runtime.objects["network"]) == {harness.network}
            assert set(runtime.objects["volume"]) == {harness.volume}
        elif refused == "network":
            assert set(runtime.objects["network"]) == {harness.network}
            assert not runtime.objects["container"]
            assert not runtime.objects["volume"]
        else:
            assert set(runtime.objects["network"]) == {harness.network}
            assert set(runtime.objects["volume"]) == {harness.volume}
            assert not runtime.objects["container"]
        del runtime.objects[refused][getattr(harness, refused)]
        harness.cleanup()
        assert not os.path.lexists(harness.tempdir)
    else:
        harness.cleanup()
        assert runtime.objects == {"container": {}, "network": {}, "volume": {}}
        assert not os.path.lexists(harness.tempdir)
        assert len(_destructive(runtime)) == destructive_count


@pytest.mark.parametrize(
    "point",
    ["NETWORK_CREATE", "CONTAINER_CREATE", "CONTAINER_START", "HEALTH"],
)
def test_unlabelled_start_accepts_genuine_lifecycle_error_unchanged(
    monkeypatch, point,
):
    runtime = FakeRuntime()
    _install(monkeypatch, runtime)
    _neutralize_readiness(monkeypatch)
    harness = support.UnlabelledRustFS()
    error = support.fixture_lifecycle.FixtureLifecycleError(
        "FIXTURE_PROVIDER_UNAVAILABLE"
    )

    def raise_inside():
        raise error

    if point == "NETWORK_CREATE":
        monkeypatch.setattr(support, "_checked", lambda *a, **k: raise_inside())
    elif point == "CONTAINER_CREATE":
        real_podman = support.podman

        def create_fault(*args, check=True):
            if args[:1] == ("create",):
                raise_inside()
            return real_podman(*args, check=check)

        monkeypatch.setattr(support, "podman", create_fault)
    elif point == "CONTAINER_START":
        real_podman = support.podman

        def start_fault(*args, check=True):
            if args[:1] == ("start",):
                raise_inside()
            return real_podman(*args, check=check)

        monkeypatch.setattr(support, "podman", start_fault)
    else:
        monkeypatch.setattr(
            support.HarnessRustFS, "wait_health",
            lambda self, *args, **kwargs: raise_inside(),
        )
    with pytest.raises(
        support.fixture_lifecycle.FixtureLifecycleError,
    ) as caught:
        harness.start()
    assert caught.value is error
    assert caught.value.code == "FIXTURE_PROVIDER_UNAVAILABLE"
    assert support.r14_setup_failure(caught.value) == (
        point, "UNRESOLVED",
    )
    harness.cleanup()
    assert runtime.objects == {"container": {}, "network": {}, "volume": {}}
    assert not os.path.lexists(harness.tempdir)


# ---------------------------------------------------------------------------
# R14 deterministic gate fixtures using the proof-based FakeRuntime harness
# ---------------------------------------------------------------------------


def _r14_observation_runner(runtime: "FakeRuntime"):
    from test_podman_audit import (
        FakeRunner as ObservationRunner,
        _inspect_entry,
    )
    containers = runtime.objects["container"]
    bindings: dict[str, tuple[str, str]] = {}
    for command in runtime.commands:
        if command[:1] != ("create",):
            continue
        name = network = volume = None
        for index, item in enumerate(command[:-1]):
            if item == "--name":
                name = command[index + 1]
            elif item == "--network":
                network = command[index + 1]
            elif item == "--volume" and volume is None:
                volume = command[index + 1].split(":", 1)[0]
        if name and network and volume:
            bindings[name] = (network, volume)
    network_ids = {
        name: observed["id"]
        for name, observed in runtime.objects["network"].items()
    }
    runner = ObservationRunner()
    runner.networks = [
        {"id": observed["id"], "name": name}
        for name, observed in sorted(runtime.objects["network"].items())
    ]
    runner.volumes = [
        {"Name": name} for name in sorted(runtime.objects["volume"])
    ]
    control_entries = [
        observed for observed in containers.values()
        if observed.get("Config", {}).get("Labels")
    ]
    service_entries = [
        observed for observed in containers.values()
        if not observed.get("Config", {}).get("Labels")
    ]
    assert len(control_entries) == 1

    def attach(observed_container: dict, pid: int, conmon_pid: int) -> str:
        identifier = observed_container["Id"]
        name = observed_container["Name"].lstrip("/")
        network_name, volume_name = bindings[name]
        runner.add_container(identifier)
        runner.inspect_override[identifier] = _inspect_entry(
            identifier, pid=pid, conmon_pid=conmon_pid,
            networks={
                network_name: {"NetworkID": network_ids[network_name]},
            },
            mounts=[{"Type": "volume", "Name": volume_name}],
        )
        return identifier

    control_id = attach(control_entries[0], 111, 110)
    service_id = (
        attach(service_entries[0], 211, 210) if service_entries else None
    )
    return runner, control_id, service_id

def _install_r14_fake(monkeypatch, runtime: "FakeRuntime", tmp_path: Path):
    import test_fixture_runtime as runtime_cases
    from test_podman_audit import _collect

    _install(monkeypatch, runtime)
    monkeypatch.setattr(runtime_cases, "exists", runtime.exists)

    def inspect_json(kind: str, name: str) -> dict:
        result = runtime.podman(
            kind, "inspect", "--format", "json", name, check=False,
        )
        assert result.returncode == 0
        entries = json.loads(result.stdout)
        assert isinstance(entries, list) and len(entries) == 1
        return entries[0]

    monkeypatch.setattr(runtime_cases, "inspect_json", inspect_json)
    monkeypatch.setattr(
        support.HarnessRustFS, "wait_health",
        lambda self, *args, **kwargs: None,
    )
    monkeypatch.setattr(
        support.HarnessRustFS, "wait_s3_ready",
        lambda self, *args, **kwargs: None,
    )
    counter = {"value": 0}

    def observe():
        from test_podman_audit import _make_linux

        counter["value"] += 1
        index = counter["value"]
        runner, _control_id, service_id = _r14_observation_runner(
            runtime,
        )
        processes = [
            {"pid": 111, "exe": "/usr/bin/rustfs", "ppid": 110, "start": "1000"},
            {"pid": 110, "exe": "/usr/bin/conmon", "ppid": 0, "start": "900"},
        ]
        if service_id is not None:
            processes.extend([
                {"pid": 211, "exe": "/usr/bin/rustfs", "ppid": 210, "start": "1200"},
                {"pid": 210, "exe": "/usr/bin/conmon", "ppid": 0, "start": "1100"},
            ])
        processes.append({
            "pid": 999, "exe": "/usr/bin/rootlessport", "ppid": 777,
            "start": "950",
        })
        linux = _make_linux(
            tmp_path / f"r14-linux-{index}", processes,
            name="proc",
        )
        return _collect(linux, runner), linux

    monkeypatch.setattr(runtime_cases, "_r14_observe", observe)
    return runtime_cases


def test_r14_cycle_admits_relationship_partial_and_cleans_both_paths(
    monkeypatch, tmp_path,
):
    runtime = FakeRuntime()
    runtime_cases = _install_r14_fake(monkeypatch, runtime, tmp_path)

    runtime_cases._r14_cycle(tmp_path / "success", inject_failure=False)
    assert runtime.objects == {"container": {}, "network": {}, "volume": {}}
    assert len([c for c in runtime.commands if c[:1] == ("create",)]) == 2
    container_removals = [
        c for c in runtime.commands if c[:2] == ("container", "rm")
    ]
    assert len(container_removals) == 2
    assert len({c[-1] for c in container_removals}) == 2

    runtime.commands.clear()
    with pytest.raises(AssertionError, match="injected R14 failure"):
        runtime_cases._r14_cycle(tmp_path / "failure", inject_failure=True)
    assert runtime.objects == {"container": {}, "network": {}, "volume": {}}
    assert len([c for c in runtime.commands if c[:1] == ("create",)]) == 2
    assert len([c for c in runtime.commands if c[:2] == ("container", "rm")]) == 2


@pytest.mark.parametrize("kind", ["failed-query", "list-limited", "output-trim"])
def test_r14_cycle_rejects_inadmissible_baseline_before_service_creation(
    monkeypatch, tmp_path, kind,
):
    from test_podman_audit import (
        _inspect_entry,
        _make_linux,
        _collect,
        CID_C as EXTRA_ID,
    )

    runtime = FakeRuntime()
    runtime_cases = _install_r14_fake(monkeypatch, runtime, tmp_path)

    def observe():
        runner, control_id, service_id = _r14_observation_runner(
            runtime,
        )
        assert service_id is None
        processes = [
            {"pid": 111, "exe": "/usr/bin/rustfs", "ppid": 110, "start": "1000"},
            {"pid": 110, "exe": "/usr/bin/conmon", "ppid": 0, "start": "900"},
            {"pid": 999, "exe": "/usr/bin/rootlessport", "ppid": 777, "start": "950"},
        ]
        linux = _make_linux(
            tmp_path / f"r14-bad-{kind}", processes, name="proc",
        )
        if kind == "failed-query":
            from test_podman_audit import PodmanResult
            runner.ps_override = PodmanResult(
                1, b"", b"secret-r14-query-sentinel",
            )
            return _collect(linux, runner), linux
        if kind == "list-limited":
            runner.add_container(EXTRA_ID)
            runner.inspect_override[EXTRA_ID] = _inspect_entry(
                EXTRA_ID, pid=111, conmon_pid=110,
            )
            limited = _collect(
                linux, runner, limits={"max_records": 1},
            )
            assert any(
                entry["reason_code"] == "CONTAINER_RECORD_LIMIT"
                for entry in limited["omissions"]
            )
            return limited, linux
        full = _collect(linux, runner)
        full_size = len(
            json.dumps(
                full, sort_keys=True, separators=(",", ":"),
            ).encode("utf-8")
        )
        trimmed = _collect(
            linux, runner, limits={"max_output_bytes": full_size - 100},
        )
        assert any(
            entry["reason_code"] == "OUTPUT_BYTE_LIMIT"
            for entry in trimmed["omissions"]
        )
        return trimmed, linux

    monkeypatch.setattr(runtime_cases, "_r14_observe", observe)
    expected_exception = (
        support.fixture_lifecycle.FixtureLifecycleError
        if kind in ("list-limited", "output-trim")
        else RuntimeError
    )
    with pytest.raises(expected_exception) as caught:
        runtime_cases._r14_cycle(tmp_path / f"case-{kind}", inject_failure=False)
    if kind in ("list-limited", "output-trim"):
        assert caught.value.code == "FIXTURE_PROVIDER_UNAVAILABLE"
    context = getattr(caught.value, "r14_context")
    assert context["stage"] == "BASELINE"
    expected_reason = {
        "failed-query": "COMMAND_NONZERO",
        "list-limited": "CONTAINER_RECORD_LIMIT",
        "output-trim": "OUTPUT_BYTE_LIMIT",
    }[kind]
    assert context["reason_code"] == expected_reason
    assert len([c for c in runtime.commands if c[:1] == ("create",)]) == 1
    assert len([
        c for c in runtime.commands if c[:2] == ("network", "create")
    ]) == 1
    assert runtime.objects == {"container": {}, "network": {}, "volume": {}}


def _busy_high_digest_suffixes(count: int) -> list[str]:
    found: list[str] = []
    index = 0
    while len(found) < count:
        suffix = f"busy{index}"
        name = f"cg-harness-{suffix}-data"
        digest = hashlib.sha256(
            b"volume\0" + name.encode("utf-8")
        ).hexdigest()
        if digest > "e" * 64:
            found.append(suffix)
        index += 1
    return found


@pytest.mark.parametrize("inject_failure", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
def test_r14_cycle_busy_inventory_retains_targets_and_cleans_both_paths(
    monkeypatch, tmp_path, inject_failure, reverse,
):
    runtime = FakeRuntime()
    suffixes = iter(_busy_high_digest_suffixes(2))
    monkeypatch.setattr(support, "unique_suffix", lambda: next(suffixes))
    identity_counter = [int("e" + "0" * 62 + "1", 16)]

    def next_identity() -> str:
        value = identity_counter[0]
        identity_counter[0] += 1
        return f"{value:064x}"

    monkeypatch.setattr(runtime, "_identity", next_identity)
    original_runner = _r14_observation_runner

    def busy_runner(candidate_runtime):
        runner, control_id, service_id = original_runner(candidate_runtime)
        target_networks = list(runner.networks)
        target_volumes = list(runner.volumes)
        assert target_networks and target_volumes
        threshold = min(
            hashlib.sha256(
                b"volume\0" + record["Name"].encode("utf-8")
            ).hexdigest()
            for record in target_volumes
        )
        unrelated_networks = [
            {"id": f"{index:064x}", "name": f"unrelated-net-{index}"}
            for index in range(1, 130)
        ]
        unrelated_volumes: list[dict] = []
        index = 0
        while len(unrelated_volumes) < 129:
            name = f"unrelated-vol-{index}"
            digest = hashlib.sha256(
                b"volume\0" + name.encode("utf-8")
            ).hexdigest()
            if digest < threshold:
                unrelated_volumes.append({"Name": name})
            index += 1
        networks = [*unrelated_networks, *target_networks]
        volumes = [*unrelated_volumes, *target_volumes]
        if reverse:
            networks = list(reversed(networks))
            volumes = list(reversed(volumes))
        runner.networks = networks
        runner.volumes = volumes
        return runner, control_id, service_id

    monkeypatch.setattr(
        __name__ + "._r14_observation_runner", busy_runner,
    )
    runtime_cases = _install_r14_fake(monkeypatch, runtime, tmp_path)
    base_observe = runtime_cases._r14_observe
    observations: list[dict] = []
    snapshots: list[dict] = []

    def observe_and_capture():
        observation, linux = base_observe()
        observations.append(observation)
        snapshots.append({
            "network_ids": {
                record["id"]
                for record in runtime.objects["network"].values()
            },
            "volume_names": set(runtime.objects["volume"]),
            "container_ids": {
                record["Id"]
                for record in runtime.objects["container"].values()
            },
        })
        return observation, linux

    monkeypatch.setattr(runtime_cases, "_r14_observe", observe_and_capture)
    root = tmp_path / f"busy-{inject_failure}-{reverse}"
    if inject_failure:
        with pytest.raises(AssertionError, match="injected R14 failure"):
            runtime_cases._r14_cycle(root, inject_failure=True)
    else:
        runtime_cases._r14_cycle(root, inject_failure=False)

    assert len(observations) == 2
    assert len(snapshots) == 2
    for observation, snapshot in zip(observations, snapshots):
        assert observation["runtime"] == "PARTIAL"
        assert observation["coverage"] == "PARTIAL"
        assert observation["phases"]["version"]["status"] == "OK"
        assert observation["phases"]["info"]["status"] == "OK"
        assert observation["phases"]["containers"]["status"] == "OK"
        assert observation["phases"]["container_inspect"]["status"] == "OK"
        assert observation["phases"]["networks"] == {
            "status": "PARTIAL", "reason_code": "NETWORK_RECORD_LIMIT",
        }
        assert observation["phases"]["volumes"] == {
            "status": "PARTIAL", "reason_code": "VOLUME_RECORD_LIMIT",
        }
        omissions = {
            entry["reason_code"]: entry["count"]
            for entry in observation["omissions"]
        }
        assert omissions["NETWORK_RECORD_LIMIT"] == (
            129 + len(snapshot["network_ids"]) - 128
        )
        assert omissions["VOLUME_RECORD_LIMIT"] == (
            129 + len(snapshot["volume_names"]) - 128
        )
        assert snapshot["network_ids"] <= {
            record["id"] for record in observation["networks"]
        }
        expected_volume_digests = {
            hashlib.sha256(
                b"volume\0" + name.encode("utf-8")
            ).hexdigest()
            for name in snapshot["volume_names"]
        }
        assert expected_volume_digests <= {
            record["digest"] for record in observation["volumes"]
        }
        for container_id in snapshot["container_ids"]:
            links = [
                link for link in observation["links"]
                if link["container_id"] == container_id
            ]
            assert any(
                link["relation"] == "NETWORK"
                and link["status"] == "LINKED"
                and link["target"] in snapshot["network_ids"]
                for link in links
            )
            assert any(
                link["relation"] == "VOLUME"
                and link["status"] == "LINKED"
                and link["target"] in expected_volume_digests
                for link in links
            )

    baseline_containers = snapshots[0]["container_ids"]
    final_containers = snapshots[1]["container_ids"]
    service_ids = final_containers - baseline_containers
    assert len(baseline_containers) == 1
    assert len(service_ids) == 1
    control_id = next(iter(baseline_containers))
    service_id = next(iter(service_ids))
    assert runtime.objects == {"container": {}, "network": {}, "volume": {}}
    assert len([
        command for command in runtime.commands if command[:1] == ("create",)
    ]) == 2
    assert len([
        command for command in runtime.commands
        if command[:2] == ("network", "create")
    ]) == 2
    assert len([
        command for command in runtime.commands
        if command[:2] == ("volume", "create")
    ]) == 2
    container_removals = [
        command for command in runtime.commands
        if command[:2] == ("container", "rm")
    ]
    assert len(container_removals) == 2
    assert {command[-1] for command in container_removals} == {
        control_id, service_id,
    }
    service_remove = runtime.commands.index(
        ("container", "rm", service_id),
    )
    control_remove = runtime.commands.index(
        ("container", "rm", control_id),
    )
    assert service_remove < control_remove


@pytest.mark.parametrize("kind", [
    "network-record", "volume-record", "network-link", "volume-link",
])
def test_r14_cycle_rejects_target_loss_after_service_creation(
    monkeypatch, tmp_path, kind,
):
    runtime = FakeRuntime()
    runtime_cases = _install_r14_fake(monkeypatch, runtime, tmp_path)
    base_observe = runtime_cases._r14_observe
    calls = {"count": 0}

    def observe():
        observation, linux = base_observe()
        calls["count"] += 1
        if calls["count"] < 2:
            return observation, linux
        service_entries = [
            record for record in runtime.objects["container"].values()
            if not record.get("Config", {}).get("Labels")
        ]
        assert len(service_entries) == 1
        service_id = service_entries[0]["Id"]
        service_record = next(
            record for record in observation["containers"]
            if record["id"] == service_id
        )
        network_id = service_record["networks"][0]["network_id"]
        volume_digest = service_record["volume_mounts"][0]["digest"]
        if kind == "network-record":
            observation["networks"] = [
                record for record in observation["networks"]
                if record["id"] != network_id
            ]
        elif kind == "volume-record":
            observation["volumes"] = [
                record for record in observation["volumes"]
                if record["digest"] != volume_digest
            ]
        elif kind == "network-link":
            observation["links"] = [
                link for link in observation["links"]
                if not (
                    link["container_id"] == service_id
                    and link["relation"] == "NETWORK"
                    and link["target"] == network_id
                )
            ]
        else:
            observation["links"] = [
                link for link in observation["links"]
                if not (
                    link["container_id"] == service_id
                    and link["relation"] == "VOLUME"
                    and link["target"] == volume_digest
                )
            ]
        return observation, linux

    monkeypatch.setattr(runtime_cases, "_r14_observe", observe)
    expected = {
        "network-record": "NETWORK_TARGET_RECORD_MISSING",
        "volume-record": "VOLUME_TARGET_RECORD_MISSING",
        "network-link": "NETWORK_TARGET_LINK_MISSING",
        "volume-link": "VOLUME_TARGET_LINK_MISSING",
    }[kind]
    with pytest.raises(AssertionError) as caught:
        runtime_cases._r14_cycle(
            tmp_path / f"target-loss-{kind}", inject_failure=False,
        )
    context = caught.value.r14_context
    assert context["stage"] == "FINAL"
    assert context["target_code"] == expected
    assert len([
        command for command in runtime.commands if command[:1] == ("create",)
    ]) == 2
    assert runtime.objects == {"container": {}, "network": {}, "volume": {}}


def test_harness_changed_exact_identity_refuses_without_deletion_or_credentials(
    monkeypatch,
):
    runtime = FakeRuntime()
    _install(monkeypatch, runtime)
    harness = support.HarnessRustFS()
    proof = _direct_proof(
        runtime, "container", harness.container, "1" * 64,
        marker=harness.marker,
    )
    harness.proofs.append(proof)
    runtime.objects["container"][harness.container]["Id"] = "9" * 64

    with pytest.raises(
        support.TeardownError, match="container: inspected identity changed",
    ) as caught:
        harness.cleanup()
    assert getattr(caught.value, "teardown_evidence", None) is None
    assert _destructive(runtime) == []
    assert runtime.objects["container"][harness.container]["Id"] == "9" * 64
    assert harness.tempdir.is_dir() and harness.env_file.is_file()
    assert harness.secret_key not in str(caught.value)


def _track_r14_harnesses(monkeypatch, runtime_cases):
    created: dict[str, object] = {}

    class TrackedControl(support.HarnessRustFS):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            created["control"] = self

    class TrackedService(support.UnlabelledRustFS):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            created["service"] = self

    monkeypatch.setattr(runtime_cases, "HarnessRustFS", TrackedControl)
    monkeypatch.setattr(runtime_cases, "UnlabelledRustFS", TrackedService)
    return created


def test_r14_cycle_control_failure_before_proof_retains_aggregate_and_refusal(
    monkeypatch, tmp_path,
):
    runtime = FakeRuntime()
    runtime_cases = _install_r14_fake(monkeypatch, runtime, tmp_path)
    harnesses = _track_r14_harnesses(monkeypatch, runtime_cases)
    original_capture = support.capture_direct_proof
    hits: list[tuple[str, str]] = []
    secret = "secret-r14-control-proof-sentinel"

    def fail_control_network(kind, name, marker):
        if kind == "network" and not hits:
            hits.append((kind, name))
            raise support.TeardownError(secret)
        return original_capture(kind, name, marker)

    monkeypatch.setattr(support, "capture_direct_proof", fail_control_network)
    with pytest.raises(support.TeardownError) as caught:
        runtime_cases._r14_cycle(tmp_path / "control-fail", inject_failure=False)

    control = harnesses["control"]
    service = harnesses["service"]
    assert hits == [("network", control.network)]
    assert caught.value.teardown_evidence == support.TeardownEvidence(
        "PROOF", "network", "UNPROVED_RESOURCE_PRESENT",
    )
    aggregate = caught.value.r14_failure_aggregate
    assert aggregate == {
        "preceding": {
            "stage": "CONTROL_SETUP",
            "failure_kind": "TEARDOWN",
            "code": "R14_SETUP_NETWORK_PROOF_PROOF_UNAVAILABLE",
        },
        "cleanup_failures": [{
            "harness": "CONTROL",
            "context": "PROOF",
            "resource_kind": "network",
            "cause_code": "UNPROVED_RESOURCE_PRESENT",
        }],
    }
    assert _destructive(runtime) == []
    assert control.network in runtime.objects["network"]
    assert control.tempdir.is_dir() and control.env_file.is_file()
    assert not os.path.lexists(service.tempdir)
    assert control.network not in repr(aggregate)
    assert control.network not in repr(caught.value.teardown_evidence)
    assert secret not in repr(aggregate) + str(caught.value)


def test_r14_cycle_control_failure_before_allocation_propagates_body_failure(
    monkeypatch, tmp_path,
):
    runtime = FakeRuntime()
    runtime_cases = _install_r14_fake(monkeypatch, runtime, tmp_path)
    harnesses = _track_r14_harnesses(monkeypatch, runtime_cases)
    runtime.fail.add(("network", "create"))

    with pytest.raises(subprocess.CalledProcessError) as caught:
        runtime_cases._r14_cycle(tmp_path / "no-control", inject_failure=False)
    assert caught.value.returncode == 125
    assert caught.value.r14_failure_aggregate == {
        "preceding": {
            "stage": "CONTROL_SETUP",
            "failure_kind": "OTHER",
            "code": "R14_SETUP_NETWORK_CREATE_COMMAND_NONZERO",
        },
        "cleanup_failures": [],
    }
    assert _destructive(runtime) == []
    assert not os.path.lexists(harnesses["control"].tempdir)
    assert not os.path.lexists(harnesses["service"].tempdir)
    assert runtime.objects == {"container": {}, "network": {}, "volume": {}}


def test_r14_cycle_service_failure_before_container_proof_reports_both_paths(
    monkeypatch, tmp_path,
):
    runtime = FakeRuntime()
    runtime_cases = _install_r14_fake(monkeypatch, runtime, tmp_path)
    harnesses = _track_r14_harnesses(monkeypatch, runtime_cases)
    secret = "secret-r14-service-proof-sentinel"

    def fail_unlabelled_proof(name, identifier):
        raise support.TeardownError(secret)

    monkeypatch.setattr(
        support, "capture_unlabelled_container_proof", fail_unlabelled_proof,
    )
    with pytest.raises(support.TeardownError) as caught:
        runtime_cases._r14_cycle(tmp_path / "service-fail", inject_failure=False)

    control = harnesses["control"]
    service = harnesses["service"]
    service_container_id = runtime.objects["container"][service.container]["Id"]
    assert caught.value.teardown_evidence == support.TeardownEvidence(
        "PROOF", "container", "UNPROVED_RESOURCE_PRESENT",
    )
    assert caught.value.r14_failure_aggregate == {
        "preceding": {
            "stage": "SERVICE_SETUP",
            "failure_kind": "TEARDOWN",
            "code": "R14_SETUP_CONTAINER_PROOF_PROOF_UNAVAILABLE",
        },
        "cleanup_failures": [{
            "harness": "SERVICE",
            "context": "PROOF",
            "resource_kind": "container",
            "cause_code": "UNPROVED_RESOURCE_PRESENT",
        }],
    }
    assert service.container in runtime.objects["container"]
    assert service.network in runtime.objects["network"]
    assert service.volume in runtime.objects["volume"]
    assert service.tempdir.is_dir() and service.env_file.is_file()
    assert not os.path.lexists(control.tempdir)
    assert control.container not in runtime.objects["container"]
    assert control.network not in runtime.objects["network"]
    assert control.volume not in runtime.objects["volume"]
    destructive = _destructive(runtime)
    assert len(destructive) == 4
    flattened = {item for command in destructive for item in command}
    assert service.container not in flattened
    assert service.network not in flattened
    assert service.volume not in flattened
    assert service_container_id not in flattened
    assert secret not in repr(caught.value.r14_failure_aggregate)
    assert secret not in str(caught.value)


def test_r14_cycle_service_name_mismatch_masks_with_cleanup_refusal(
    monkeypatch, tmp_path,
):
    runtime = FakeRuntime()
    runtime_cases = _install_r14_fake(monkeypatch, runtime, tmp_path)
    harnesses = _track_r14_harnesses(monkeypatch, runtime_cases)

    def transform(command, result):
        if command[:2] != ("container", "inspect") or result.returncode != 0:
            return None
        entries = json.loads(result.stdout)
        entry = entries[0]
        labels = entry.get("Config", {}).get("Labels")
        if labels == {}:
            entry["Name"] = "//" + entry["Name"].lstrip("/")
            return _Result(0, json.dumps(entries))
        return None

    _wrap_podman_results(monkeypatch, transform)
    with pytest.raises(support.TeardownError) as caught:
        runtime_cases._r14_cycle(tmp_path / "service-name", inject_failure=False)

    control = harnesses["control"]
    service = harnesses["service"]
    assert caught.value.teardown_evidence == support.TeardownEvidence(
        "PROOF", "container", "UNPROVED_RESOURCE_PRESENT",
    )
    assert caught.value.r14_failure_aggregate == {
        "preceding": {
            "stage": "SERVICE_SETUP",
            "failure_kind": "TEARDOWN",
            "code": "R14_SETUP_CONTAINER_NAME_IDENTITY_MISMATCH",
        },
        "cleanup_failures": [{
            "harness": "SERVICE",
            "context": "PROOF",
            "resource_kind": "container",
            "cause_code": "UNPROVED_RESOURCE_PRESENT",
        }],
    }
    assert service.container_id is None
    assert "container" not in {proof.kind for proof in service.proofs}
    assert set(runtime.objects["container"]) == {service.container}
    assert set(runtime.objects["network"]) == {service.network}
    assert set(runtime.objects["volume"]) == {service.volume}
    assert service.tempdir.is_dir() and service.env_file.is_file()
    assert not os.path.lexists(control.tempdir)
    assert control.container not in runtime.objects["container"]
    destructive = _destructive(runtime)
    flattened = {item for command in destructive for item in command}
    assert service.container not in flattened
    assert service.network not in flattened
    assert service.volume not in flattened
    assert service.container_id is None


def test_r14_cycle_malformed_ack_hides_secret_and_refuses_cleanup(
    monkeypatch, tmp_path,
):
    runtime = FakeRuntime()
    runtime_cases = _install_r14_fake(monkeypatch, runtime, tmp_path)
    harnesses = _track_r14_harnesses(monkeypatch, runtime_cases)
    secret = "secret-r14-cycle-ack-sentinel"

    def transform(command, result):
        if command[:1] == ("create",) and "--label" not in command:
            return _Result(0, secret + "\n")
        return None

    _wrap_podman_results(monkeypatch, transform)
    with pytest.raises(support.TeardownError) as caught:
        runtime_cases._r14_cycle(tmp_path / "bad-ack", inject_failure=False)

    control = harnesses["control"]
    service = harnesses["service"]
    assert support.r14_setup_failure(caught.value) is None
    assert caught.value.r14_failure_aggregate == {
        "preceding": {
            "stage": "SERVICE_SETUP",
            "failure_kind": "TEARDOWN",
            "code": "R14_SETUP_CREATE_ACK_MALFORMED_OUTPUT",
        },
        "cleanup_failures": [{
            "harness": "SERVICE",
            "context": "PROOF",
            "resource_kind": "container",
            "cause_code": "UNPROVED_RESOURCE_PRESENT",
        }],
    }
    assert service.create_acknowledgement is None
    assert service.container_id is None
    assert set(runtime.objects["container"]) == {service.container}
    assert set(runtime.objects["network"]) == {service.network}
    assert set(runtime.objects["volume"]) == {service.volume}
    assert service.tempdir.is_dir() and service.env_file.is_file()
    assert not os.path.lexists(control.tempdir)
    destructive = _destructive(runtime)
    flattened = {item for command in destructive for item in command}
    assert service.container not in flattened
    assert service.network not in flattened
    assert service.volume not in flattened
    assert secret not in str(caught.value)
    assert secret not in repr(caught.value.r14_failure_aggregate)
    assert secret not in repr(caught.value.teardown_evidence)


def test_r14_cycle_service_start_failure_both_cleanups_succeed_keeps_original(
    monkeypatch, tmp_path,
):
    runtime = FakeRuntime()
    runtime_cases = _install_r14_fake(monkeypatch, runtime, tmp_path)
    harnesses = _track_r14_harnesses(monkeypatch, runtime_cases)
    network_creates = {"count": 0}
    real_podman = support.podman

    def fail_second_service_network(*args, check=True):
        if args[:2] == ("network", "create"):
            network_creates["count"] += 1
            if network_creates["count"] == 2:
                if check:
                    raise subprocess.CalledProcessError(125, args)
                return _Result(125)
        return real_podman(*args, check=check)

    monkeypatch.setattr(support, "podman", fail_second_service_network)
    with pytest.raises(support.TeardownError) as caught:
        runtime_cases._r14_cycle(tmp_path / "service-create", inject_failure=False)

    control = harnesses["control"]
    service = harnesses["service"]
    assert caught.value.teardown_evidence == support.TeardownEvidence(
        "COMMAND", "network", "COMMAND_NONZERO",
    )
    assert caught.value.r14_failure_aggregate == {
        "preceding": {
            "stage": "SERVICE_SETUP",
            "failure_kind": "TEARDOWN",
            "code": "R14_SETUP_NETWORK_CREATE_COMMAND_NONZERO",
        },
        "cleanup_failures": [],
    }
    assert runtime.objects == {"container": {}, "network": {}, "volume": {}}
    assert not os.path.lexists(control.tempdir)
    assert not os.path.lexists(service.tempdir)
    assert len(_destructive(runtime)) == 4


def test_r14_cycle_untagged_setup_exception_is_other_unresolved(
    monkeypatch, tmp_path,
):
    runtime = FakeRuntime()
    runtime_cases = _install_r14_fake(monkeypatch, runtime, tmp_path)
    harnesses = _track_r14_harnesses(monkeypatch, runtime_cases)
    secret = "secret-r14-untagged-setup-sentinel"
    unexpected = RuntimeError(secret)

    def fail_start(self):
        raise unexpected

    monkeypatch.setattr(support.HarnessRustFS, "start", fail_start)
    with pytest.raises(RuntimeError) as caught:
        runtime_cases._r14_cycle(tmp_path / "untagged", inject_failure=False)

    control = harnesses["control"]
    service = harnesses["service"]
    assert caught.value is unexpected
    assert unexpected.r14_failure_aggregate == {
        "preceding": {
            "stage": "CONTROL_SETUP",
            "failure_kind": "OTHER",
            "code": "UNRESOLVED",
        },
        "cleanup_failures": [],
    }
    assert secret not in repr(unexpected.r14_failure_aggregate)
    assert runtime.objects == {"container": {}, "network": {}, "volume": {}}
    assert not os.path.lexists(control.tempdir)
    assert not os.path.lexists(service.tempdir)


@pytest.mark.parametrize("inject_failure", [False, True])
def test_r14_cycle_one_cleanup_failure_records_preceding_and_cleans_control(
    monkeypatch, tmp_path, inject_failure,
):
    runtime = FakeRuntime()
    runtime_cases = _install_r14_fake(monkeypatch, runtime, tmp_path)
    harnesses = _track_r14_harnesses(monkeypatch, runtime_cases)
    real_podman = runtime.podman
    failed: list[tuple[str, ...]] = []

    def fail_first_volume_removal(*args, check=True):
        if args[:2] == ("volume", "rm") and not failed:
            failed.append(tuple(args))
            runtime.commands.append(tuple(args))
            return _Result(125)
        return real_podman(*args, check=check)

    monkeypatch.setattr(support, "podman", fail_first_volume_removal)
    with pytest.raises(support.TeardownError) as caught:
        runtime_cases._r14_cycle(
            tmp_path / f"one-failure-{inject_failure}",
            inject_failure=inject_failure,
        )

    control = harnesses["control"]
    service = harnesses["service"]
    assert caught.value.teardown_evidence == support.TeardownEvidence(
        "COMMAND", "volume", "COMMAND_NONZERO",
    )
    expected_preceding = (
        {
            "stage": "INJECTED_FAILURE",
            "failure_kind": "ASSERTION",
            "code": None,
        }
        if inject_failure else None
    )
    assert caught.value.r14_failure_aggregate == {
        "preceding": expected_preceding,
        "cleanup_failures": [{
            "harness": "SERVICE",
            "context": "COMMAND",
            "resource_kind": "volume",
            "cause_code": "COMMAND_NONZERO",
        }],
    }
    assert failed == [("volume", "rm", service.volume)]
    assert service.volume in runtime.objects["volume"]
    assert service.container not in runtime.objects["container"]
    assert service.network not in runtime.objects["network"]
    assert service.tempdir.is_dir() and service.env_file.is_file()
    assert not os.path.lexists(control.tempdir)
    assert control.container not in runtime.objects["container"]
    assert control.network not in runtime.objects["network"]
    assert control.volume not in runtime.objects["volume"]
    if inject_failure:
        assert "injected R14 failure" not in repr(
            caught.value.r14_failure_aggregate,
        )


def test_r14_cycle_two_cleanup_failures_preserve_order_and_all_resources(
    monkeypatch, tmp_path,
):
    runtime = FakeRuntime()
    runtime_cases = _install_r14_fake(monkeypatch, runtime, tmp_path)
    harnesses = _track_r14_harnesses(monkeypatch, runtime_cases)
    runtime.fail.add(("stop",))
    with pytest.raises(support.TeardownError) as caught:
        runtime_cases._r14_cycle(tmp_path / "two-failures", inject_failure=True)

    control = harnesses["control"]
    service = harnesses["service"]
    assert caught.value.teardown_evidence == support.TeardownEvidence(
        "COMMAND", "container", "COMMAND_NONZERO",
    )
    assert caught.value.r14_failure_aggregate == {
        "preceding": {
            "stage": "INJECTED_FAILURE",
            "failure_kind": "ASSERTION",
            "code": None,
        },
        "cleanup_failures": [
            {
                "harness": "SERVICE",
                "context": "COMMAND",
                "resource_kind": "container",
                "cause_code": "COMMAND_NONZERO",
            },
            {
                "harness": "CONTROL",
                "context": "COMMAND",
                "resource_kind": "container",
                "cause_code": "COMMAND_NONZERO",
            },
        ],
    }
    assert service.container in runtime.objects["container"]
    assert control.container in runtime.objects["container"]
    assert service.tempdir.is_dir() and service.env_file.is_file()
    assert control.tempdir.is_dir() and control.env_file.is_file()
    destructive = _destructive(runtime)
    assert len(destructive) == 2
    assert all(command[:1] == ("stop",) for command in destructive)
    service_id = runtime.objects["container"][service.container]["Id"]
    control_id = runtime.objects["container"][control.container]["Id"]
    assert destructive == [
        ("stop", "--time", "10", service_id),
        ("stop", "--time", "10", control_id),
    ]


def test_r14_cycle_changed_service_identity_refuses_precheck_and_cleans_control(
    monkeypatch, tmp_path,
):
    runtime = FakeRuntime()
    runtime_cases = _install_r14_fake(monkeypatch, runtime, tmp_path)
    harnesses = _track_r14_harnesses(monkeypatch, runtime_cases)
    base_observe = runtime_cases._r14_observe
    calls = {"count": 0}

    def observe_and_change_identity():
        observation, linux = base_observe()
        calls["count"] += 1
        if calls["count"] == 2:
            service_entries = [
                record for record in runtime.objects["container"].values()
                if not record.get("Config", {}).get("Labels")
            ]
            assert len(service_entries) == 1
            service_entries[0]["Id"] = "9" * 64
        return observation, linux

    monkeypatch.setattr(
        runtime_cases, "_r14_observe", observe_and_change_identity,
    )
    with pytest.raises(AssertionError) as caught:
        runtime_cases._r14_cycle(tmp_path / "changed", inject_failure=False)

    control = harnesses["control"]
    service = harnesses["service"]
    assert getattr(caught.value, "teardown_evidence", None) is None
    assert caught.value.r14_failure_aggregate == {
        "preceding": None,
        "cleanup_failures": [{
            "harness": "SERVICE",
            "context": "UNKNOWN",
            "resource_kind": "UNKNOWN",
            "cause_code": "UNRESOLVED",
        }],
    }
    assert runtime.objects["container"][service.container]["Id"] == "9" * 64
    assert service.network in runtime.objects["network"]
    assert service.volume in runtime.objects["volume"]
    assert service.tempdir.is_dir() and service.env_file.is_file()
    assert not os.path.lexists(control.tempdir)
    assert control.container not in runtime.objects["container"]
    destructive = _destructive(runtime)
    assert len(destructive) == 4
    flattened = {item for command in destructive for item in command}
    assert service.container not in flattened
    assert service.network not in flattened
    assert service.volume not in flattened
    assert "9" * 64 not in flattened


def test_r14_cycle_baseline_failure_retains_context_and_control_refusal(
    monkeypatch, tmp_path,
):
    from test_podman_audit import _make_linux, _collect, PodmanResult

    runtime = FakeRuntime()
    runtime_cases = _install_r14_fake(monkeypatch, runtime, tmp_path)
    harnesses = _track_r14_harnesses(monkeypatch, runtime_cases)
    runtime.fail.add(("stop",))

    def observe():
        runner, control_id, service_id = _r14_observation_runner(runtime)
        assert control_id is not None and service_id is None
        processes = [
            {"pid": 111, "exe": "/usr/bin/rustfs", "ppid": 110, "start": "1000"},
            {"pid": 110, "exe": "/usr/bin/conmon", "ppid": 0, "start": "900"},
            {"pid": 999, "exe": "/usr/bin/rootlessport", "ppid": 777, "start": "950"},
        ]
        linux = _make_linux(
            tmp_path / "baseline-refusal", processes, name="proc",
        )
        runner.ps_override = PodmanResult(1, b"", b"secret-baseline-sentinel")
        return _collect(linux, runner), linux

    monkeypatch.setattr(runtime_cases, "_r14_observe", observe)
    with pytest.raises(support.TeardownError) as caught:
        runtime_cases._r14_cycle(tmp_path / "baseline", inject_failure=False)

    control = harnesses["control"]
    service = harnesses["service"]
    assert caught.value.teardown_evidence == support.TeardownEvidence(
        "COMMAND", "container", "COMMAND_NONZERO",
    )
    assert caught.value.r14_context["stage"] == "BASELINE"
    assert caught.value.r14_context["reason_code"] == "COMMAND_NONZERO"
    assert caught.value.r14_failure_aggregate == {
        "preceding": {
            "stage": "BASELINE",
            "failure_kind": "INCONCLUSIVE",
            "code": "INCONCLUSIVE_OBSERVATION",
        },
        "cleanup_failures": [{
            "harness": "CONTROL",
            "context": "COMMAND",
            "resource_kind": "container",
            "cause_code": "COMMAND_NONZERO",
        }],
    }
    assert control.container in runtime.objects["container"]
    assert control.network in runtime.objects["network"]
    assert control.volume in runtime.objects["volume"]
    assert control.tempdir.is_dir() and control.env_file.is_file()
    assert not os.path.lexists(service.tempdir)
    assert len(_destructive(runtime)) == 1
    assert "secret-baseline-sentinel" not in repr(
        caught.value.r14_failure_aggregate,
    )


def test_r14_cycle_final_failure_retains_context_and_cleanup_refusals(
    monkeypatch, tmp_path,
):
    runtime = FakeRuntime()
    runtime_cases = _install_r14_fake(monkeypatch, runtime, tmp_path)
    harnesses = _track_r14_harnesses(monkeypatch, runtime_cases)
    base_observe = runtime_cases._r14_observe
    calls = {"count": 0}

    def observe_target_loss():
        observation, linux = base_observe()
        calls["count"] += 1
        if calls["count"] < 2:
            return observation, linux
        service_entries = [
            record for record in runtime.objects["container"].values()
            if not record.get("Config", {}).get("Labels")
        ]
        assert len(service_entries) == 1
        service_id = service_entries[0]["Id"]
        service_record = next(
            record for record in observation["containers"]
            if record["id"] == service_id
        )
        network_id = service_record["networks"][0]["network_id"]
        observation["networks"] = [
            record for record in observation["networks"]
            if record["id"] != network_id
        ]
        return observation, linux

    runtime.fail.add(("stop",))
    monkeypatch.setattr(runtime_cases, "_r14_observe", observe_target_loss)
    with pytest.raises(support.TeardownError) as caught:
        runtime_cases._r14_cycle(tmp_path / "final", inject_failure=False)

    control = harnesses["control"]
    service = harnesses["service"]
    assert caught.value.teardown_evidence == support.TeardownEvidence(
        "COMMAND", "container", "COMMAND_NONZERO",
    )
    assert caught.value.r14_context["stage"] == "FINAL"
    assert caught.value.r14_context["target_code"] == (
        "NETWORK_TARGET_RECORD_MISSING"
    )
    assert caught.value.r14_failure_aggregate == {
        "preceding": {
            "stage": "FINAL",
            "failure_kind": "ASSERTION",
            "code": "NETWORK_TARGET_RECORD_MISSING",
        },
        "cleanup_failures": [
            {
                "harness": "SERVICE",
                "context": "COMMAND",
                "resource_kind": "container",
                "cause_code": "COMMAND_NONZERO",
            },
            {
                "harness": "CONTROL",
                "context": "COMMAND",
                "resource_kind": "container",
                "cause_code": "COMMAND_NONZERO",
            },
        ],
    }
    assert service.container in runtime.objects["container"]
    assert control.container in runtime.objects["container"]
    assert service.tempdir.is_dir() and service.env_file.is_file()
    assert control.tempdir.is_dir() and control.env_file.is_file()
    assert len(_destructive(runtime)) == 2
