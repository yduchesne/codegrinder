"""FIXTURE-03-D mandatory real rootless Podman and RustFS qualification.

These cases run only through scripts/test-fixtures.sh. They use the real
manager, compiler, allocator, provider, journal and probe worker. Independent
HTTP/SigV4 observations and typed Podman inspection are the oracles.
"""
from __future__ import annotations

import http.client
import json
import os
import subprocess
import time
from pathlib import Path

import pytest

from codegrinder import fixture_lifecycle, fixture_podman
from codegrinder.fixture_lifecycle import (
    FixturePreparationError,
    FixtureRegistry,
    FixtureStore,
)
from codegrinder.fixture_podman import SubprocessPodmanRunner

from fixture_podman_support import (
    make_repo,
    platform_arch,
    spec_for,
)
from fixture_runtime_support import (
    FaultRunner,
    HarnessRustFS,
    IndependentS3,
    RecordingRunner,
    assert_runtime,
    container_image_chain,
    context_for,
    exists,
    external_spec,
    held_port,
    image_identity,
    inspect_json,
    instance_id_for_operation,
    owned_setup,
    pods_with_filter,
    podman,
    scratch_path,
    unique_suffix,
)

pytestmark = pytest.mark.fixture_runtime

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "test-fixtures.sh"
PINNED_DIGEST = "sha256:69bd3c4d8d79b74723bfd68c9fbd9085155d4d4b44a5a136d87502f3075cc68c"
REQUIRED_NODE_IDS = [
    "test_r1_gate_preflight_rejects_unavailable_runtime_or_image",
    "test_r2_two_instances_and_port_collision",
    "test_r3_health_succeeds_but_wrong_s3_credentials_fail",
    "test_r4_independent_s3_credentials_and_secret_free_records",
    "test_r5_normal_cleanup_and_injected_failures",
    "test_r6_external_borrowing_and_occupied_namespace",
    "test_r7_bounded_timeout_and_cleanup_evidence",
]


def health_status(endpoint: str) -> int:
    host, port = endpoint.removeprefix("http://").split(":")
    connection = http.client.HTTPConnection(host, int(port), timeout=5)
    try:
        connection.request("GET", "/health")
        response = connection.getresponse()
        response.read()
        return response.status
    finally:
        connection.close()


def _fake_podman(path: Path, *, info: str, image_exists: int) -> None:
    script = "\n".join([
        "#!/bin/sh",
        'case "$1" in',
        "  --version) echo 'podman version 4.9.3'; exit 0 ;;",
        "  info)",
        '    case "$3" in',
        f'      *Host.Security.Rootless*) echo "{info}" ;;',
        '      *Host.NetworkBackend*) echo "netavark" ;;',
        '      *Host.OCIRuntime.Name*) echo "crun" ;;',
        "      *) exit 125 ;;",
        "    esac",
        "    exit 0 ;;",
        "  image)",
        f'    if [ "$2" = "exists" ]; then exit {image_exists}; fi',
        "    exit 125 ;;",
        "  *) exit 125 ;;",
        "esac",
        "",
    ])
    path.write_text(script)
    os.chmod(path, 0o755)


def test_r1_gate_preflight_rejects_unavailable_runtime_or_image(tmp_path):
    assert_runtime()
    missing = {name for name in REQUIRED_NODE_IDS if not hasattr(__import__(__name__), name)}
    assert missing == set()
    script = SCRIPT.read_text()
    for name in REQUIRED_NODE_IDS:
        assert f"test_fixture_runtime.py::{name}" in script

    for label, info, image_exists in [
        ("runtime", "false", 0),
        ("image", "true", 1),
    ]:
        fake_bin = tmp_path / label
        fake_bin.mkdir()
        _fake_podman(fake_bin / "podman", info=info, image_exists=image_exists)
        environment = dict(os.environ, PATH=f"{fake_bin}{os.pathsep}{os.environ['PATH']}")
        result = subprocess.run(
            ["bash", str(SCRIPT)],
            capture_output=True, text=True, env=environment, cwd=ROOT,
        )
        assert result.returncode != 0, label
        assert "FIXTURE GATE FAILED" in result.stderr, label


def test_r2_two_instances_and_port_collision(tmp_path):
    assert_runtime()
    assert podman("--version").stdout.rstrip() == "podman version 4.9.3"
    specs = [
        spec_for("rustfs-a", export_prefix="A_"),
        spec_for("rustfs-b", export_prefix="B_"),
    ]
    ports = [
        [int(port) for port in _pair()]
        for _ in range(2)
    ]
    calls = {"count": 0}

    def supplier(variables):
        index = calls["count"]
        calls["count"] += 1
        assert len(ports[index]) == len(variables)
        return ports[index]

    with owned_setup(
        tmp_path / "two", specs=specs, port_supplier=supplier,
        runner=RecordingRunner(SubprocessPodmanRunner()),
    ) as setup:
        assert calls["count"] == 2
        recorder = setup.provider._runner
        assert isinstance(recorder, RecordingRunner)
        image = image_identity()
        assert image["Digest"] == PINNED_DIGEST
        assert image["Os"] == "linux"
        assert image["Architecture"] == platform_arch()
        container_ids = set()
        volume_names = set()
        for record, connection in zip(setup.records, setup.session.connections):
            binding = record["binding"]
            container = binding["container_name"]
            network = binding["network_name"]
            volume = binding["volume_name"]
            inspected = inspect_json("container", container)
            receipt = json.loads((scratch_path(record) / "fixture-receipt.json").read_text())
            resources = {entry["kind"]: entry for entry in receipt["resources"]}
            image_id, image_digest = container_image_chain(container)
            assert image_id == image["Id"]
            assert image_digest == PINNED_DIGEST
            assert inspected["HostConfig"]["Privileged"] is False
            assert set(inspected["HostConfig"]["SecurityOpt"]) == {"no-new-privileges"}
            assert inspected["HostConfig"]["RestartPolicy"] == {
                "Name": "no", "MaximumRetryCount": 0
            }
            assert inspected["HostConfig"]["PublishAllPorts"] is False
            network_mode = inspected["HostConfig"]["NetworkMode"]
            assert type(network_mode) is str
            assert network_mode in {"bridge", network}
            assert inspected["HostConfig"]["IpcMode"] == "private"
            for field in ("PidMode", "UTSMode", "UsernsMode"):
                mode = inspected["HostConfig"].get(field)
                assert mode is None or type(mode) is str
                assert mode in {None, "", "private", "default"}, (field, mode)
            for field in (
                "CapAdd", "Devices", "DeviceRequests", "DeviceCgroupRules",
            ):
                effective = inspected["HostConfig"].get(field)
                assert effective is None or effective == [], (field, effective)
            assert set(inspected["HostConfig"]["PortBindings"]) == {
                "9000/tcp", "9001/tcp"
            }
            expected_ports = {
                f"{entry['container_port']}/tcp": (
                    str(entry["host_port"]), entry["host_ip"]
                )
                for entry in binding["ports"]
            }
            for key, (host_port, host_ip) in expected_ports.items():
                entries = inspected["HostConfig"]["PortBindings"][key]
                assert len(entries) == 1
                assert entries[0]["HostPort"] == host_port
                assert entries[0]["HostIp"] == host_ip == "127.0.0.1"
            effective_ports = inspected["NetworkSettings"]["Ports"]
            assert set(effective_ports) == set(expected_ports)
            for key, (host_port, host_ip) in expected_ports.items():
                entries = effective_ports[key]
                assert len(entries) == 1
                assert entries[0]["HostPort"] == host_port
                assert entries[0]["HostIp"] == host_ip == "127.0.0.1"
            network_inspection = inspect_json("network", network)
            volume_inspection = inspect_json("volume", volume)
            assert network_inspection["name"] == network
            assert network_inspection["driver"] == "bridge"
            assert volume_inspection["Name"] == volume
            assert volume_inspection["Driver"] == "local"
            assert volume_inspection["Scope"] == "local"
            options = volume_inspection.get("Options")
            assert options is None or options == {}, options
            anonymous = volume_inspection.get("Anonymous")
            assert anonymous is None or anonymous is False, anonymous

            def fixture_labels(labels: dict) -> dict:
                return {
                    key: value for key, value in labels.items()
                    if key.startswith("codegrinder.fixture.")
                }

            def expected_labels(kind: str) -> dict:
                return {
                    "codegrinder.fixture.operation": record["operation_id"],
                    "codegrinder.fixture.fixture": record["fixture_id"],
                    "codegrinder.fixture.instance": record["instance_id"],
                    "codegrinder.fixture.topology": record["topology_digest"],
                    "codegrinder.fixture.binding": record["binding_digest"],
                    "codegrinder.fixture.kind": kind,
                }

            assert fixture_labels(inspected["Config"]["Labels"]) == expected_labels("container")
            assert fixture_labels(network_inspection["labels"]) == expected_labels("network")
            assert fixture_labels(volume_inspection["Labels"]) == expected_labels("volume")
            membership = inspected["NetworkSettings"]["Networks"][network]
            assert membership["NetworkID"] == network
            assert resources["container"]["id"] == inspected["Id"]
            assert resources["network"]["id"] == network_inspection["id"]
            assert resources["volume"]["name"] == volume
            assert recorder.acks[("volume", volume)].decode("ascii").strip() == volume
            assert recorder.acks[("network", network)].decode("ascii").strip() == network
            assert recorder.acks[("container", container)].decode("ascii").strip() == inspected["Id"]
            mounts = inspected["Mounts"]
            assert len(mounts) == 1
            assert mounts[0]["Type"] == "volume"
            assert mounts[0]["Name"] == volume
            assert mounts[0]["Destination"] == "/data/rustfs0"
            assert mounts[0]["RW"] is True
            propagation = mounts[0].get("Propagation")
            assert propagation is None or type(propagation) is str
            assert propagation in {None, "", "private", "rprivate"}, propagation
            assert all(mount["Type"] == "volume" for mount in mounts)
            assert set(inspected["NetworkSettings"]["Networks"]) == {network}
            assert inspected["Config"]["Healthcheck"]["Test"] == [
                "CMD", "curl", "-f", "http://127.0.0.1:9000/health"
            ]
            assert exists("volume", volume) == 0
            assert exists("network", network) == 0
            assert exists("container", container) == 0
            assert pods_with_filter("network", network) == [inspected["Id"]]
            assert pods_with_filter("volume", volume) == [inspected["Id"]]
            container_ids.add(inspected["Id"])
            volume_names.add(volume)
            endpoint_keys = [
                key for key in record["spec"]["exports"] if key.endswith("ENDPOINT")
            ]
            assert len(endpoint_keys) == 1
            endpoint = connection.environment[endpoint_keys[0]]
            assert health_status(endpoint) == 200
        assert len(container_ids) == 2
        assert len(volume_names) == 2

    # Normal abort removes only the two owned instances.
    for record in setup.records:
        assert exists("container", record["binding"]["container_name"]) == 1
        assert exists("network", record["binding"]["network_name"]) == 1
        assert exists("volume", record["binding"]["volume_name"]) == 1

    # Occupied candidate port: bounded failure, no unrelated removal, no rebind.
    unrelated = f"cg-unrelated-{unique_suffix()}"
    podman("volume", "create", unrelated)
    port, listener = held_port()
    console = int(_pair()[0])
    try:
        calls["count"] = 0

        def colliding(variables):
            assert variables == ("RUSTFS_CONSOLE_PORT", "RUSTFS_PORT")
            return [console, port]

        collision_state = tmp_path / "collision"
        with pytest.raises(FixturePreparationError) as exc:
            with owned_setup(
                collision_state, specs=[spec_for("rustfs-c")], port_supplier=colliding
            ):
                pass
        assert exc.value.code == "FIXTURE_PROVISION_FAILED"
        operation = FixtureStore(collision_state / "state").read_operation("REAL-OP")
        assert operation is not None
        instance_id = operation["instance_ids"][0]
        record = FixtureStore(collision_state / "state").read_instance(instance_id)
        assert record is not None
        binding = record["binding"]
        assert next(
            entry["host_port"] for entry in binding["ports"]
            if entry["variable"] == "RUSTFS_PORT"
        ) == port
        assert exists("container", binding["container_name"]) == 1
        assert exists("network", binding["network_name"]) == 1
        assert exists("volume", binding["volume_name"]) == 1
        assert exists("volume", unrelated) == 0
    finally:
        listener.close()
        podman("volume", "rm", unrelated, check=False)


def _pair() -> tuple[int, int]:
    from fixture_runtime_support import free_port

    first = free_port()
    second = free_port()
    while second == first:
        second = free_port()
    return first, second


def test_r3_health_succeeds_but_wrong_s3_credentials_fail(tmp_path, monkeypatch):
    assert_runtime()
    with owned_setup(tmp_path) as setup:
        record = setup.records[0]
        exports = dict(setup.session.connections[0].environment)
        endpoint = exports["RUSTFS_ENDPOINT"]
        assert health_status(endpoint) == 200
        valid = IndependentS3(
            endpoint, exports["RUSTFS_REGION"],
            exports["RUSTFS_ACCESS_KEY"], exports["RUSTFS_SECRET_KEY"],
        )
        namespace = exports["RUSTFS_BUCKET"]
        assert namespace not in valid.list_buckets()
        assert valid.head_bucket(namespace) == 404

        real_list = fixture_podman.probe_s3_list
        reached: list[int] = []

        def wrong_secret_list(endpoint_value, region, access_key, secret_key, *, forbidden, deadline, clock):
            reached.append(health_status(endpoint_value))
            return real_list(
                endpoint_value, region, access_key, secret_key + "x",
                forbidden=forbidden, deadline=deadline, clock=clock,
            )

        handle = fixture_lifecycle._restore_handle(record["handle"])
        with monkeypatch.context() as patch:
            patch.setattr(fixture_podman, "probe_s3_list", wrong_secret_list)
            with pytest.raises(fixture_lifecycle.FixtureLifecycleError) as exc:
                setup.provider.await_ready(handle, context_for(setup, record))
        assert exc.value.code == "FIXTURE_READINESS_FAILED"
        assert reached == [200]
        assert health_status(endpoint) == 200
        wrong = IndependentS3(
            endpoint, exports["RUSTFS_REGION"],
            exports["RUSTFS_ACCESS_KEY"], exports["RUSTFS_SECRET_KEY"] + "x",
        )
        assert wrong.request("GET", "/").status in (401, 403)
    for record in setup.records:
        assert exists("container", record["binding"]["container_name"]) == 1


def test_r4_independent_s3_credentials_and_secret_free_records(tmp_path):
    assert_runtime()
    with owned_setup(tmp_path) as setup:
        record = setup.records[0]
        exports = dict(setup.session.connections[0].environment)
        namespace = exports["RUSTFS_BUCKET"]
        assert namespace == "cg-" + record["instance_id"]
        assert exports["RUSTFS_ENDPOINT"].startswith("http://127.0.0.1:")
        assert exports["RUSTFS_REGION"] == "us-east-1"
        assert exports["RUSTFS_ACCESS_KEY"] == fixture_podman._read_credentials(
            context_for(setup, record)
        ).access_key
        assert exports["RUSTFS_ACCESS_KEY"] not in (
            "quervant-test-access", "quervant-test-secret"
        )
        valid = IndependentS3(
            exports["RUSTFS_ENDPOINT"], exports["RUSTFS_REGION"],
            exports["RUSTFS_ACCESS_KEY"], exports["RUSTFS_SECRET_KEY"],
        )
        assert namespace not in valid.list_buckets()
        wrong = IndependentS3(
            exports["RUSTFS_ENDPOINT"], exports["RUSTFS_REGION"],
            exports["RUSTFS_ACCESS_KEY"], exports["RUSTFS_SECRET_KEY"] + "x",
        )
        with pytest.raises(AssertionError):
            wrong.list_buckets()
        try:
            assert valid.create_bucket(namespace) in (200, 204)
            assert valid.head_bucket(namespace) == 200
        finally:
            assert valid.delete_bucket(namespace) in (204, 200)
        assert valid.head_bucket(namespace) == 404
        secret = exports["RUSTFS_SECRET_KEY"]
        state = setup.state
        store = FixtureStore(state)
        operation = store.read_operation(setup.session.operation_id)
        assert operation is not None
        for payload in (
            store.operation_path(setup.session.operation_id).read_bytes(),
            store.instance_path(record["instance_id"]).read_bytes(),
            (scratch_path(record) / "fixture-receipt.json").read_bytes(),
            json.dumps(setup.session.redacted()).encode(),
        ):
            assert secret.encode() not in payload
        assert secret not in repr(setup.session.connections[0])


def test_r5_normal_cleanup_and_injected_failures(tmp_path, monkeypatch):
    assert_runtime()
    unrelated = f"cg-unrelated-{unique_suffix()}"
    podman("volume", "create", unrelated)
    try:
        with owned_setup(tmp_path / "normal") as setup:
            record = setup.records[0]
            names = (
                record["binding"]["container_name"],
                record["binding"]["network_name"],
                record["binding"]["volume_name"],
            )
            setup.session.abort()
            assert all(exists(kind, name) == 1 for kind, name in zip(
                ("container", "network", "volume"), names
            ))
            assert exists("volume", unrelated) == 0
            assert not scratch_path(record).exists()
    finally:
        podman("volume", "rm", unrelated, check=False)

    for label, prefix in [
        ("create", ("create",)),
        ("start", ("start",)),
    ]:
        case = tmp_path / label
        runner = FaultRunner(SubprocessPodmanRunner(), prefix)
        with pytest.raises(FixturePreparationError) as exc:
            with owned_setup(case, runner=runner):
                pass
        assert exc.value.code == "FIXTURE_PROVISION_FAILED"
        assert exc.value.evidence["cleanup_phase"] in ("CLEANED", "CLEANUP_PENDING", "UNCERTAIN")
        state = case / "state"
        instance_id = instance_id_for_operation(state, "REAL-OP")
        record = FixtureStore(state).read_instance(instance_id)
        assert record is not None
        binding = record["binding"]
        for kind, name in (
            ("container", binding["container_name"]),
            ("network", binding["network_name"]),
            ("volume", binding["volume_name"]),
        ):
            assert exists(kind, name) == 1, (label, kind)

    # Readiness failure after creation, with a cleanup fault that retains evidence.
    case = tmp_path / "readiness-fault"
    runner = FaultRunner(SubprocessPodmanRunner(), ("network", "rm"))

    def failing_list(*args, **kwargs):
        raise fixture_podman.FixtureProbeError("FIXTURE_READINESS_FAILED")

    with monkeypatch.context() as patch:
        patch.setattr(fixture_podman, "probe_s3_list", failing_list)
        with pytest.raises(FixturePreparationError) as exc:
            with owned_setup(case, runner=runner):
                pass
    assert exc.value.code == "FIXTURE_READINESS_FAILED"
    assert exc.value.evidence["cleanup_phase"] in ("CLEANUP_PENDING", "UNCERTAIN")
    state = case / "state"
    operation = FixtureStore(state).read_operation("REAL-OP")
    assert operation is not None
    assert operation["phase"] in ("CLEANUP_PENDING", "UNCERTAIN")
    instance_id = instance_id_for_operation(state, "REAL-OP")
    record = FixtureStore(state).read_instance(instance_id)
    assert record is not None
    assert record["phase"] in ("CLEANUP_PENDING", "UNCERTAIN")
    assert record["phase"] != "CLEANED"
    binding = record["binding"]
    # The container was removed before the injected network failure; the exact
    # owned network and volume must be retained, never reported CLEANED.
    assert exists("container", binding["container_name"]) == 1
    assert exists("network", binding["network_name"]) == 0
    assert exists("volume", binding["volume_name"]) == 0
    # Exact-name test cleanup of retained owned resources.
    podman("network", "rm", binding["network_name"], check=False)
    podman("volume", "rm", binding["volume_name"], check=False)


def test_r6_external_borrowing_and_occupied_namespace(tmp_path, monkeypatch):
    assert_runtime()
    harness = HarnessRustFS()
    harness.start()
    try:
        spec = external_spec()
        repo = make_repo(tmp_path)
        ambient = {
            "FIXTURE_ENDPOINT": harness.endpoint,
            "FIXTURE_REGION": "us-east-1",
            "FIXTURE_ACCESS_KEY": harness.access_key,
            "FIXTURE_SECRET_KEY": harness.secret_key,
        }
        state_fresh = tmp_path / "fresh"
        fixed_fresh = "1" * 32
        with _external_session(
            state_fresh, repo, spec, ambient, fixed_fresh, monkeypatch
        ) as (session, _manager, _provider, _record):
            exports = dict(session.connections[0].environment)
            assert exports["FIXTURE_BUCKET"] == "cg-" + fixed_fresh
            client = IndependentS3(
                harness.endpoint, "us-east-1", harness.access_key, harness.secret_key
            )
            assert exports["FIXTURE_BUCKET"] not in client.list_buckets()
            assert client.head_bucket(exports["FIXTURE_BUCKET"]) == 404
            session.abort()
        assert harness.alive()

        state_occupied = tmp_path / "occupied"
        fixed_occupied = "2" * 32
        occupied_bucket = "cg-" + fixed_occupied
        client = IndependentS3(
            harness.endpoint, "us-east-1", harness.access_key, harness.secret_key
        )
        assert client.create_bucket(occupied_bucket) in (200, 204)
        assert client.head_bucket(occupied_bucket) == 200
        try:
            with pytest.raises(FixturePreparationError) as exc:
                with _external_session(
                    state_occupied, repo, spec, ambient, fixed_occupied, monkeypatch
                ):
                    pass
            assert exc.value.code == "FIXTURE_READINESS_FAILED"
        finally:
            assert client.delete_bucket(occupied_bucket) in (204, 200)
        assert client.head_bucket(occupied_bucket) == 404
        assert harness.alive()
    finally:
        harness.cleanup()


class _ExternalSession:
    pass


def _external_session(state, repo, spec, ambient, fixed_id, monkeypatch):
    from contextlib import contextmanager

    from codegrinder import engine
    from codegrinder.fixture_external import ExternalFixtureProvider
    from codegrinder.fixture_lifecycle import FixtureManager

    registry = FixtureRegistry({"external": ExternalFixtureProvider()}, v2_only={"external"})
    manager = FixtureManager(state_dir=state, registry=registry)

    @contextmanager
    def _run():
        with monkeypatch.context() as patch:
            patch.setattr(
                FixtureStore, "new_instance_id", lambda self, reserved=None: fixed_id
            )
            with engine.single_runner(state):
                session = manager.prepare_v2(
                    operation_id="EXTERNAL-OP",
                    pr_id="FIXTURE-03-D",
                    stage="CODE",
                    fixture_ids=[spec.fixture_id],
                    specs={spec.fixture_id: spec},
                    selection=repo.selection(),
                    ambient=ambient,
                )
                record = FixtureStore(state).read_instance(fixed_id)
                assert record is not None
                try:
                    yield session, manager, None, record
                finally:
                    operation = session._operation
                    if operation is not None and operation["phase"] == "READY":
                        session.abort()

    return _run()


class _ExpiringClock:
    """Real monotonic clock with one armed reading beyond the supplied deadline."""

    def __init__(self):
        self._expires_at: float | None = None

    def arm(self, seconds: float = 10_000.0) -> None:
        self._expires_at = time.monotonic() + seconds

    def __call__(self) -> float:
        if self._expires_at is not None:
            value, self._expires_at = self._expires_at, None
            return value
        return time.monotonic()


def test_r7_bounded_timeout_and_cleanup_evidence(tmp_path, monkeypatch):
    assert_runtime()
    control = tmp_path / "control"
    with owned_setup(control) as setup:
        record = setup.records[0]
        endpoint = setup.session.connections[0].environment["RUSTFS_ENDPOINT"]
        assert health_status(endpoint) == 200
        handle = fixture_lifecycle._restore_handle(record["handle"])
        context = context_for(setup, record, deadline=time.monotonic() - 1)
        with pytest.raises(fixture_lifecycle.FixtureLifecycleError) as exc:
            setup.provider.await_ready(handle, context)
        assert exc.value.code == "FIXTURE_TIMEOUT"
        setup.session.abort()
    operation = FixtureStore(control / "state").read_operation("REAL-OP")
    assert operation is not None
    assert operation["phase"] == "CLEANED"
    for record in setup.records:
        assert exists("container", record["binding"]["container_name"]) == 1
        assert exists("network", record["binding"]["network_name"]) == 1
        assert exists("volume", record["binding"]["volume_name"]) == 1

    case = tmp_path / "timeout"
    clock = _ExpiringClock()
    real_list = fixture_podman.probe_s3_list
    real_head = fixture_podman.probe_s3_head_absent
    reached: list[str] = []

    def arming_list(*args, **kwargs):
        result = real_list(*args, **kwargs)
        reached.append("list")
        clock.arm()
        return result

    def recording_head(*args, **kwargs):
        reached.append("head")
        return real_head(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(fixture_podman, "probe_s3_list", arming_list)
        patch.setattr(fixture_podman, "probe_s3_head_absent", recording_head)
        with pytest.raises(FixturePreparationError) as failure:
            with owned_setup(case, provider_clock=clock):
                pass
    assert failure.value.code == "FIXTURE_TIMEOUT"
    assert reached == ["list", "head"]
    state = case / "state"
    operation = FixtureStore(state).read_operation("REAL-OP")
    assert operation is not None
    assert operation["phase"] == "CLEANED"
    assert operation["error"]["code"] == "FIXTURE_TIMEOUT"
    instance_id = instance_id_for_operation(state, "REAL-OP")
    record = FixtureStore(state).read_instance(instance_id)
    assert record is not None
    assert record["phase"] == "CLEANED"
    assert record["error"]["code"] == "FIXTURE_TIMEOUT"
    binding = record["binding"]
    assert exists("container", binding["container_name"]) == 1
    assert exists("network", binding["network_name"]) == 1
    assert exists("volume", binding["volume_name"]) == 1
