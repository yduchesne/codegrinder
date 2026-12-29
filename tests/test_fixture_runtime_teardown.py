"""Deterministic proof tests for real-runtime test teardown.

These cases never contact Podman. They exercise the same command boundary as
the real gate with captured argv and prove that destructive cleanup requires a
fresh, exact identity rather than an allocated name.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess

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
            self.objects["container"][name] = {
                "Id": self._identity(), "Name": "/" + name,
                "Config": {"Labels": self._labels(command)},
                "State": {"Running": False},
            }
            return _Result()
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

    with pytest.raises(support.TeardownError, match="unproved allocated resource is present"):
        harness.cleanup()
    assert _destructive(runtime) == []
    assert harness.tempdir.is_dir() and harness.env_file.is_file()
    assert getattr(harness, kind) in runtime.objects[kind]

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

    with pytest.raises(support.TeardownError, match="unproved allocated resource is present"):
        harness.cleanup()
    assert _destructive(runtime) == []
    assert runtime.objects["network"][harness.network]["id"] == "f" * 64
    assert harness.tempdir.is_dir() and harness.env_file.is_file()
    del runtime.objects["network"][harness.network]
    harness.cleanup()


@pytest.mark.parametrize("status", [2, 125, -1])
def test_harness_unknown_unproved_name_presence_retains_credentials(monkeypatch, status):
    runtime = FakeRuntime()
    _install(monkeypatch, runtime)
    harness = support.HarnessRustFS()
    runtime.exists_overrides[("container", harness.container)] = status

    with pytest.raises(support.TeardownError, match="presence query"):
        harness.cleanup()
    assert _destructive(runtime) == []
    assert harness.tempdir.is_dir() and harness.env_file.is_file()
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
