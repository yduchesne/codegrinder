"""FIXTURE-03-D mandatory real rootless Podman and RustFS qualification.

These cases run only through scripts/test-fixtures.sh. They use the real
manager, compiler, allocator, provider, journal and probe worker. Independent
HTTP/SigV4 observations and typed Podman inspection are the oracles.
"""
from __future__ import annotations

import http.client
import json
import os
import shutil
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from codegrinder import engine, fixture_external, fixture_lifecycle, fixture_podman
from codegrinder.fixture_coding import fixture_health_urls
from codegrinder.fixture_external import ExternalFixtureProvider
from codegrinder.fixture_lifecycle import (
    FixtureManager,
    FixturePreparationError,
    FixtureRegistry,
    FixtureStore,
)
from codegrinder.fixture_podman import PodmanComposeFixtureProvider, SubprocessPodmanRunner
from codegrinder.podman_audit import collect_podman_observation
from codegrinder.recovery import process_identity
from codegrinder.resource_audit import collect_linux_processes

from fixture_podman_support import (
    make_repo,
    platform_arch,
    spec_for,
)
from fixture_runtime_support import (
    INSPECT_FIELD_MISSING,
    FaultRunner,
    HarnessRustFS,
    IndependentS3,
    LoggingRunner,
    RecordingRunner,
    TamperRunner,
    TeardownError,
    UnlabelledRustFS,
    assert_crash_child_reached_hook,
    assert_r14_podman_audit_detection,
    assert_exact_inspect_tamper,
    assert_no_provider_destructive,
    assert_runtime,
    capture_provider_proofs,
    cleanup_proved,
    compose_file,
    create_test_resource,
    free_port,
    container_image_chain,
    context_for,
    exists,
    external_spec,
    held_port,
    image_identity,
    inspect_json,
    instance_id_for_operation,
    make_inspect_tamper,
    nested_gate_environment,
    new_child_diagnostic_path,
    owned_setup,
    pods_with_filter,
    podman,
    r14_setup_code,
    r14_setup_failure,
    run_crash_child,
    scratch_path,
    unique_suffix,
    validate_r14_observation,
)

from fixture_e2e_schema import (
    R14_AGGREGATE_CODE_VALUES,
    R14_FAILURE_STAGE_VALUES,
    TEARDOWN_CAUSE_CODES,
    TEARDOWN_CONTEXTS,
    TEARDOWN_RESOURCE_KINDS,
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
    "test_r8_crash_windows_recover_or_retain_owned_resources",
    "test_r9_handle_readiness_workload_and_partial_cleanup",
    "test_r10_foreign_and_tampered_evidence_never_deletes",
    "test_r11_external_interruption_never_reprobes_or_reuses_namespace",
    "test_r12_gate_rejects_missing_skip_xfail_failure",
    "test_r13_native_coding_child_qualification_and_cleanup",
    "test_r14_unlabelled_podman_audit_and_control",
]


def health_status(endpoint: str) -> int:
    host_port, _, path = endpoint.removeprefix("http://").partition("/")
    host, port = host_port.split(":")
    connection = http.client.HTTPConnection(host, int(port), timeout=5)
    try:
        connection.request("GET", "/" + path if path else "/health")
        response = connection.getresponse()
        response.read()
        return response.status
    finally:
        connection.close()


def _snapshot_directory(directory: Path):
    root = directory.lstat()
    entries = {}
    for path in sorted(directory.rglob("*")):
        info = path.lstat()
        relative = path.relative_to(directory).as_posix()
        if path.is_symlink():
            payload = os.readlink(path).encode("utf-8")
        elif path.is_file():
            payload = path.read_bytes()
        else:
            payload = b""
        entries[relative] = (
            info.st_mode, info.st_uid, info.st_gid,
            info.st_size, info.st_mtime_ns, payload,
        )
    return (
        (root.st_mode, root.st_uid, root.st_gid, root.st_mtime_ns),
        entries,
    )


def _fake_podman(path: Path, *, info: str, image_exists: int) -> None:
    script = "\n".join([
        "#!/bin/sh",
        'printf "%s\\n" "$*" >> "$PREFLIGHT_LOG"',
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

    parent_value = os.environ.get("CODEGRINDER_CHECK_ARTIFACT_DIR")
    parent_path = Path(parent_value) if parent_value else None
    for label, info, image_exists, expected_reason in [
        ("runtime", "false", 0, "Podman reports a non-rootless runtime"),
        ("image", "true", 1, "pinned RustFS image is unavailable"),
    ]:
        fake_bin = tmp_path / label
        fake_bin.mkdir()
        _fake_podman(fake_bin / "podman", info=info, image_exists=image_exists)
        log_path = fake_bin / "preflight.log"
        environment = nested_gate_environment(
            fake_bin, fake_bin / "podman",
            PREFLIGHT_LOG=str(log_path),
        )
        if parent_path is not None and parent_path.exists():
            parent_before = _snapshot_directory(parent_path)
        else:
            parent_before = None
        result = subprocess.run(
            ["bash", str(SCRIPT)],
            capture_output=True, text=True, env=environment, cwd=ROOT,
        )
        assert result.returncode != 0, label
        assert "FIXTURE GATE FAILED" in result.stderr, label
        assert expected_reason in result.stderr, (label, result.stderr)
        assert "supplied check artifact directory" not in result.stderr, label
        assert log_path.exists(), label
        lines = log_path.read_text().splitlines()
        assert any("--version" in line for line in lines), (label, lines)
        assert any("Host.Security.Rootless" in line for line in lines), (label, lines)
        if label == "runtime":
            assert not any("image exists" in line for line in lines), (label, lines)
        else:
            assert any(line.startswith("image exists ") for line in lines), (
                label, lines,
            )
        if parent_path is not None and parent_path.exists():
            assert _snapshot_directory(parent_path) == parent_before, label
        elif parent_path is not None:
            assert not parent_path.exists(), label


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
                labels = {
                    "codegrinder.fixture.operation": record["operation_id"],
                    "codegrinder.fixture.fixture": record["fixture_id"],
                    "codegrinder.fixture.instance": record["instance_id"],
                    "codegrinder.fixture.topology": record["topology_digest"],
                    "codegrinder.fixture.binding": record["binding_digest"],
                    "codegrinder.fixture.kind": kind,
                }
                token = resources[kind].get("token")
                if token is not None:
                    labels["codegrinder.fixture.token"] = token
                return labels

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
    unrelated_proof = create_test_resource("volume", unrelated)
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
        _exact_cleanup((unrelated_proof,))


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
    unrelated_proof = create_test_resource("volume", unrelated)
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
        _exact_cleanup((unrelated_proof,))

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
    # Test cleanup of the retained provider-owned resources is itself proof
    # based and re-inspects every exact identity at the destructive boundary.
    _exact_cleanup(capture_provider_proofs(record))


def test_r6_external_borrowing_and_occupied_namespace(tmp_path, monkeypatch):
    assert_runtime()
    harness = HarnessRustFS()
    try:
        harness.start()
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


# ---------------------------------------------------------------------------
# FIXTURE-03-E: crash-window and foreign-resource qualification
# ---------------------------------------------------------------------------


def _crash_owned(
    base: Path,
    fault: str,
    *,
    operation_id: str = "CRASH-OP",
    repo=None,
    ports: list[int] | None = None,
    launch_marker: Path | None = None,
):
    base.mkdir(parents=True, exist_ok=True)
    repo = repo or make_repo(base)
    state = base / "state"
    ports = ports or [free_port(), free_port()]
    while ports[1] == ports[0]:
        ports[1] = free_port()
    extra = ["--launch-marker", str(launch_marker)] if launch_marker is not None else []
    diagnostic_path = new_child_diagnostic_path(base)
    result = run_crash_child(
        "owned", "--state", str(state), "--repo", str(repo.root),
        "--operation-id", operation_id, "--fault", fault,
        "--ports", ",".join(str(port) for port in ports), *extra,
        diagnostic_path=diagnostic_path,
    )
    assert_crash_child_reached_hook(result, fault, diagnostic_path=diagnostic_path)
    store = FixtureStore(state)
    operation = store.read_operation(operation_id)
    assert operation is not None
    instance_id = operation["instance_ids"][0]
    record = store.read_instance(instance_id)
    assert record is not None
    proofs = capture_provider_proofs(record)
    return repo, state, store, operation, record, proofs


def _recover_owned(state: Path, runner=None, *, quiesce=None):
    provider = PodmanComposeFixtureProvider(
        runner=runner if runner is not None else SubprocessPodmanRunner()
    )
    registry = FixtureRegistry(
        {"podman-compose": provider}, v2_only={"podman-compose"}
    )
    with engine.single_runner(state):
        return fixture_lifecycle.FixtureRecovery(
            store=FixtureStore(state), registry=registry
        ).reconcile(quiesce=quiesce)


def _receipt_record(record: dict) -> dict:
    return json.loads((scratch_path(record) / "fixture-receipt.json").read_text())


def _binding_names(record: dict) -> dict[str, str]:
    binding = record["binding"]
    return {
        "volume": binding["volume_name"],
        "network": binding["network_name"],
        "container": binding["container_name"],
    }


def _exact_cleanup(proofs, *, workload=None) -> None:
    cleanup_proved(proofs, workload=workload)


def _ownership_labels(kind: str, observed: dict) -> dict[str, str]:
    if kind == "container":
        raw = observed["Config"]["Labels"]
    elif kind == "network":
        raw = observed["labels"]
    else:
        raw = observed["Labels"]
    return {
        key: value for key, value in raw.items()
        if key.startswith(("codegrinder.fixture.", "codegrinder.test."))
    }


def _assert_saved_provider_resources(proofs) -> None:
    for proof in proofs:
        if proof.identity is None:
            assert exists(proof.kind, proof.name) == 1, (proof.kind, proof.name)
            continue
        assert exists(proof.kind, proof.name) == 0, (proof.kind, proof.name)
        observed = inspect_json(proof.kind, proof.name)
        if proof.kind == "container":
            identity = observed["Id"]
        elif proof.kind == "network":
            identity = observed["id"]
        else:
            identity = observed["Name"]
        assert identity == proof.identity, (proof.kind, identity, proof.identity)
        assert _ownership_labels(proof.kind, observed) == proof.label_map(), proof.kind


def _pin_projection(operation: dict, record: dict) -> dict:
    return {
        "operation": {
            key: operation[key]
            for key in ("instance_ids", "trusted_selection", "purpose", "schema")
        },
        "record": {
            key: record[key]
            for key in (
                "source_pin", "snapshot", "topology", "topology_digest",
                "binding", "binding_digest", "instance_id", "fixture_id",
            )
        },
    }


def _assert_no_replay(commands: list[tuple[str, ...]]) -> None:
    replay = [
        command for command in commands
        if command[:2] in (
            ("volume", "create"), ("network", "create"), ("container", "create"),
        )
        or command[:1] in (("create",), ("start",))
    ]
    assert replay == []


R8_CASES = [
    ("before_create_volume", [], "volume"),
    ("after_create_volume", [], "volume"),
    ("after_receipt_volume", ["volume"], None),
    ("before_create_network", ["volume"], "network"),
    ("after_create_network", ["volume"], "network"),
    ("after_receipt_network", ["volume", "network"], None),
    ("before_create_container", ["volume", "network"], "container"),
    ("after_create_container", ["volume", "network"], "container"),
    ("after_receipt_container", ["volume", "network", "container"], None),
]


def test_r8_crash_windows_recover_or_retain_owned_resources(tmp_path):
    assert_runtime()
    for fault, resources, pending in R8_CASES:
        case = tmp_path / fault
        _, state, store, operation, record, proofs = _crash_owned(case, fault)
        pins = _pin_projection(operation, record)
        names = _binding_names(record)
        expected_present = {
            "volume": fault not in ("before_create_volume",),
            "network": fault in {
                "after_create_network", "after_receipt_network",
                "before_create_container", "after_create_container",
                "after_receipt_container",
            },
            "container": fault in {"after_create_container", "after_receipt_container"},
        }
        for kind, name in names.items():
            assert exists(kind, name) == (0 if expected_present[kind] else 1), (fault, kind)
        receipt = _receipt_record(record)
        assert receipt["version"] == 2
        assert [entry["kind"] for entry in receipt["resources"]] == resources
        if pending is None:
            assert receipt["pending"] is None
        else:
            assert receipt["pending"]["kind"] == pending
            assert receipt["pending"]["name"] == names[pending]
        for entry in receipt["resources"]:
            assert isinstance(entry["id"], str) and entry["id"]
            assert entry["name"] == names[entry["kind"]]
            assert len(entry["token"]) == 32

        unrelated = f"cg-unrelated-{unique_suffix()}"
        unrelated_proof = create_test_resource("volume", unrelated)
        try:
            logging_runner = LoggingRunner(SubprocessPodmanRunner())
            results = _recover_owned(state, logging_runner)
            assert len(results) == 1, fault
            assert results[0].cleaned, (fault, results[0])
            assert results[0].phase == "CLEANED", (fault, results[0])
            for kind, name in names.items():
                assert exists(kind, name) == 1, (fault, kind)
            assert exists("volume", unrelated) == 0
            assert _pin_projection(operation, store.read_instance(record["instance_id"])) == pins
            _assert_no_replay(logging_runner.commands)
            assert not scratch_path(record).exists()

            # A later explicit reconcile must not issue another deletion.
            second_runner = LoggingRunner(SubprocessPodmanRunner())
            second = _recover_owned(state, second_runner)
            assert len(second) == 1
            assert second[0].cleaned
            assert second_runner.destructive() == []
            assert exists("volume", unrelated) == 0
        finally:
            _exact_cleanup((unrelated_proof,))
            _exact_cleanup(proofs)

    # Negative control: a present resource with no valid pending intent or
    # recorded ID must remain retained, never be adopted by name.
    _, state, _store, _operation, record, proofs = _crash_owned(
        tmp_path / "negative", "after_create_volume"
    )
    receipt_path = scratch_path(record) / "fixture-receipt.json"
    receipt = json.loads(receipt_path.read_text())
    receipt["pending"] = None
    receipt_path.write_text(json.dumps(receipt))
    os.chmod(receipt_path, 0o600)
    runner = LoggingRunner(SubprocessPodmanRunner())
    try:
        results = _recover_owned(state, runner)
        assert not results[0].cleaned
        assert results[0].phase in ("UNCERTAIN", "CLEANUP_PENDING")
        assert exists("volume", _binding_names(record)["volume"]) == 0
        assert runner.destructive() == []
    finally:
        _exact_cleanup(proofs)


R9_CASES = [
    # fault, operation phase, instance phase, pre-recovery presence, cleanup
    ("before_handle", "INTENT", "PROVISIONING", True, "stop_full"),
    ("after_handle", "INTENT", "PROVISIONED", True, "stop_full"),
    ("after_readiness", "INTENT", "PROVISIONED", True, "stop_full"),
    ("before_stop", "CLEANUP_PENDING", "CLEANUP_PENDING", True, "stop_full"),
    ("after_stop", "CLEANUP_PENDING", "CLEANUP_PENDING", True, "remove_full"),
    ("before_remove_container", "CLEANUP_PENDING", "CLEANUP_PENDING", True, "remove_full"),
    (
        "after_remove_container", "CLEANUP_PENDING", "CLEANUP_PENDING",
        {"volume": True, "network": True, "container": False}, "network_volume",
    ),
    (
        "before_remove_network", "CLEANUP_PENDING", "CLEANUP_PENDING",
        {"volume": True, "network": True, "container": False}, "network_volume",
    ),
    (
        "after_remove_network", "CLEANUP_PENDING", "CLEANUP_PENDING",
        {"volume": True, "network": False, "container": False}, "volume",
    ),
    (
        "before_remove_volume", "CLEANUP_PENDING", "CLEANUP_PENDING",
        {"volume": True, "network": False, "container": False}, "volume",
    ),
    (
        "after_remove_volume", "CLEANUP_PENDING", "CLEANUP_PENDING",
        {"volume": False, "network": False, "container": False}, "none",
    ),
    (
        "before_cleanup_write", "CLEANUP_PENDING", "CLEANUP_PENDING",
        {"volume": False, "network": False, "container": False}, "none",
    ),
]


def _inspect_identity(kind: str, name: str) -> str:
    inspected = inspect_json(kind, name)
    if kind == "volume":
        return inspected["Name"]
    if kind == "network":
        return inspected["id"]
    return inspected["Id"]


def _expected_cleanup_commands(record: dict, mode: str) -> list[tuple[str, ...]]:
    if mode == "none":
        return []
    receipt = {
        entry["kind"]: entry["id"] for entry in _receipt_record(record)["resources"]
    }
    names = _binding_names(record)
    stop = ("stop", "--time", "30", receipt["container"])
    container = ("container", "rm", receipt["container"])
    network = ("network", "rm", receipt["network"])
    volume = ("volume", "rm", names["volume"])
    return {
        "stop_full": [stop, container, network, volume],
        "remove_full": [container, network, volume],
        "network_volume": [network, volume],
        "volume": [volume],
        "none": [],
    }[mode]


def _assert_pre_recovery_boundary(
    store: FixtureStore,
    operation: dict,
    record: dict,
    *,
    expected_operation_phase: str,
    expected_instance_phase: str,
    presence: object,
) -> None:
    on_disk_operation = store.read_operation(operation["operation_id"])
    on_disk_record = store.read_instance(record["instance_id"])
    assert on_disk_operation is not None and on_disk_record is not None
    assert on_disk_operation["phase"] == expected_operation_phase
    assert on_disk_record["phase"] == expected_instance_phase
    assert on_disk_operation["workload"] == operation["workload"]
    names = _binding_names(record)
    if isinstance(presence, bool):
        expected_present = {kind: presence for kind in names}
    else:
        expected_present = presence
    scratch = scratch_path(record)
    if scratch.exists():
        receipt_ids = {
            entry["kind"]: entry["id"] for entry in _receipt_record(record)["resources"]
        }
    else:
        # A crash immediately before the final CLEANED write occurs after the
        # local scratch directory has already been removed. Its absence is the
        # expected pre-recovery evidence, not a missing proof.
        assert not (scratch / "fixture-receipt.json").exists()
        assert not any(expected_present.values())
        receipt_ids = {}
    for kind, expected in expected_present.items():
        assert exists(kind, names[kind]) == (0 if expected else 1), kind
        if expected:
            assert _inspect_identity(kind, names[kind]) == receipt_ids[kind], kind


def test_r9_handle_readiness_workload_and_partial_cleanup(tmp_path):
    assert_runtime()
    for fault, operation_phase, instance_phase, presence, mode in R9_CASES:
        case = tmp_path / fault
        _, state, store, operation, record, proofs = _crash_owned(case, fault)
        try:
            _assert_pre_recovery_boundary(
                store, operation, record,
                expected_operation_phase=operation_phase,
                expected_instance_phase=instance_phase,
                presence=presence,
            )
            expected = _expected_cleanup_commands(record, mode)
            runner = LoggingRunner(SubprocessPodmanRunner())
            results = _recover_owned(state, runner)
            assert len(results) == 1, fault
            assert results[0].cleaned, (fault, results[0])
            assert results[0].phase == "CLEANED", (fault, results[0])
            assert runner.destructive() == expected, (fault, runner.destructive())
            _assert_no_replay(runner.commands)
            assert store.read_operation(operation["operation_id"])["workload"] == operation["workload"]
            for kind, name in _binding_names(record).items():
                assert exists(kind, name) == 1, (fault, kind)
            assert not scratch_path(record).exists()

            # A later explicit reconcile must not issue another deletion or
            # replay provisioning/readiness/launch work.
            second_runner = LoggingRunner(SubprocessPodmanRunner())
            second = _recover_owned(state, second_runner)
            assert len(second) == 1
            assert second[0].cleaned
            assert second_runner.destructive() == []
            assert store.read_operation(operation["operation_id"])["workload"] == operation["workload"]
        finally:
            _exact_cleanup(proofs)

    # A crash in the launch callback before it spawns leaves the operation at
    # LAUNCHING with no workload evidence. Recovery must retain the resources
    # and never replay the launch.
    _, state, store, operation, record, proofs = _crash_owned(
        tmp_path / "before-launch", "before_launch"
    )
    try:
        _assert_pre_recovery_boundary(
            store, operation, record,
            expected_operation_phase="LAUNCHING",
            expected_instance_phase="READY",
            presence=True,
        )
        assert operation["workload"] == {"launched": False, "process": None}
        runner = LoggingRunner(SubprocessPodmanRunner())
        results = _recover_owned(state, runner)
        assert not results[0].cleaned
        assert results[0].code == "FIXTURE_WORKLOAD_UNKNOWN"
        assert runner.destructive() == []
        assert store.read_operation(operation["operation_id"])["phase"] == "LAUNCHING"
        assert store.read_operation(operation["operation_id"])["workload"] == {
            "launched": False, "process": None
        }
        for kind, name in _binding_names(record).items():
            assert exists(kind, name) == 0, kind
        second_runner = LoggingRunner(SubprocessPodmanRunner())
        second = _recover_owned(state, second_runner)
        assert not second[0].cleaned
        assert second_runner.destructive() == []
    finally:
        _exact_cleanup(proofs)

    # A real spawned workload whose identity was not yet durably bound is
    # likewise never inferred as safe to clean, even after it exits.
    marker = tmp_path / "launch-marker.json"
    _, state, store, operation, record, proofs = _crash_owned(
        tmp_path / "after-launch-before-binding",
        "after_launch_before_binding",
        launch_marker=marker,
    )
    identity = json.loads(marker.read_text())
    try:
        _assert_pre_recovery_boundary(
            store, operation, record,
            expected_operation_phase="LAUNCHING",
            expected_instance_phase="READY",
            presence=True,
        )
        assert operation["workload"] == {"launched": False, "process": None}
        assert identity == process_identity(identity["pid"])
        statline = Path(f"/proc/{identity['pid']}/stat").read_text()
        assert identity["boot_id"] == Path(
            "/proc/sys/kernel/random/boot_id"
        ).read_text().strip()
        assert identity["start_ticks"] == statline.rsplit(") ", 1)[1].split()[19]
        os.kill(identity["pid"], 0)
        assert fixture_lifecycle.process_status(identity) == "ACTIVE"
        runner = LoggingRunner(SubprocessPodmanRunner())
        results = _recover_owned(state, runner)
        assert not results[0].cleaned
        assert results[0].code == "FIXTURE_WORKLOAD_UNKNOWN"
        assert runner.destructive() == []
        assert store.read_operation(operation["operation_id"])["phase"] == "LAUNCHING"
        for kind, name in _binding_names(record).items():
            assert exists(kind, name) == 0, kind
        os.killpg(identity["pid"], signal.SIGTERM)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if fixture_lifecycle.process_status(identity) == "EXITED":
                break
            time.sleep(0.2)
        assert fixture_lifecycle.process_status(identity) == "EXITED"
        second_runner = LoggingRunner(SubprocessPodmanRunner())
        second = _recover_owned(state, second_runner)
        assert not second[0].cleaned
        assert second[0].code == "FIXTURE_WORKLOAD_UNKNOWN"
        assert second_runner.destructive() == []
        assert store.read_operation(operation["operation_id"])["phase"] == "LAUNCHING"
    finally:
        try:
            if fixture_lifecycle.process_status(identity) != fixture_lifecycle.PROCESS_EXITED:
                os.killpg(identity["pid"], signal.SIGKILL)
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline:
                    if fixture_lifecycle.process_status(identity) == fixture_lifecycle.PROCESS_EXITED:
                        break
                    time.sleep(0.2)
        except (OSError, KeyError):
            pass
        _exact_cleanup(proofs, workload=identity)

    # A durably bound workload that exits during quiescence may be cleaned only
    # after recovery rechecks the saved identity.
    _, state, store, operation, record, proofs = _crash_owned(
        tmp_path / "exited-workload", "exited_workload"
    )
    try:
        _assert_pre_recovery_boundary(
            store, operation, record,
            expected_operation_phase="QUIESCING",
            expected_instance_phase="READY",
            presence=True,
        )
        process = operation["workload"]["process"]
        assert operation["workload"]["launched"] is True
        assert fixture_lifecycle.process_status(process) == "EXITED"
        expected = _expected_cleanup_commands(record, "stop_full")
        runner = LoggingRunner(SubprocessPodmanRunner())
        results = _recover_owned(state, runner)
        assert results[0].cleaned, results[0]
        assert results[0].phase == "CLEANED"
        assert runner.destructive() == expected
        _assert_no_replay(runner.commands)
        for kind, name in _binding_names(record).items():
            assert exists(kind, name) == 1, kind
        second_runner = LoggingRunner(SubprocessPodmanRunner())
        second = _recover_owned(state, second_runner)
        assert second[0].cleaned
        assert second_runner.destructive() == []
    finally:
        _exact_cleanup(proofs, workload=process)

    # A real surviving workload blocks every Podman removal, then an observed
    # exit permits one bounded cleanup without replaying environment approval.
    _, state, store, operation, record, proofs = _crash_owned(
        tmp_path / "active", "active_workload"
    )
    names = _binding_names(record)
    process = operation["workload"]["process"]
    try:
        runner = LoggingRunner(SubprocessPodmanRunner())
        results = _recover_owned(state, runner)
        assert not results[0].cleaned
        assert results[0].code == "FIXTURE_WORKLOAD_ACTIVE"
        assert exists("container", names["container"]) == 0
        assert runner.destructive() == []
        os.killpg(process["pid"], signal.SIGTERM)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if fixture_lifecycle.process_status(process) == fixture_lifecycle.PROCESS_EXITED:
                break
            time.sleep(0.2)
        assert fixture_lifecycle.process_status(process) == fixture_lifecycle.PROCESS_EXITED
        retry_runner = LoggingRunner(SubprocessPodmanRunner())
        retry = _recover_owned(state, retry_runner)
        assert retry[0].cleaned
        assert retry_runner.destructive() == [
            ("stop", "--time", "30", record["handle"]["resource_ids"][0]),
            ("container", "rm", record["handle"]["resource_ids"][0]),
            ("network", "rm", record["handle"]["resource_ids"][1]),
            ("volume", "rm", names["volume"]),
        ]
        for kind, name in names.items():
            assert exists(kind, name) == 1, kind
    finally:
        try:
            if fixture_lifecycle.process_status(process) != fixture_lifecycle.PROCESS_EXITED:
                os.killpg(process["pid"], signal.SIGKILL)
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline:
                    if fixture_lifecycle.process_status(process) == fixture_lifecycle.PROCESS_EXITED:
                        break
                    time.sleep(0.2)
        except (OSError, KeyError):
            pass
        _exact_cleanup(proofs, workload=process)

    # Recovery uses the pinned snapshot even when current repository Compose
    # bytes change after admission.
    repo, state, store, _operation, record, _proofs = _crash_owned(
        tmp_path / "changed", "after_handle"
    )
    compose = repo.root / compose_file()
    compose.write_bytes(compose.read_bytes() + b"\n# changed after admission\n")
    runner = LoggingRunner(SubprocessPodmanRunner())
    results = _recover_owned(state, runner)
    assert results[0].cleaned
    _assert_no_replay(runner.commands)
    for kind, name in _binding_names(record).items():
        assert exists(kind, name) == 1, kind

    # A corrupted snapshot refuses before any provider effect.
    _, state, store, _operation, record, proofs = _crash_owned(
        tmp_path / "corrupt", "after_handle"
    )
    blob = scratch_path(record) / record["snapshot"]["name"]
    blob.write_bytes(b"corrupted snapshot")
    os.chmod(blob, 0o600)
    runner = LoggingRunner(SubprocessPodmanRunner())
    try:
        results = _recover_owned(state, runner)
        assert not results[0].cleaned
        assert results[0].code == "FIXTURE_RECORD_INVALID"
        assert runner.destructive() == []
        for kind, name in _binding_names(record).items():
            assert exists(kind, name) == 0, kind
    finally:
        _exact_cleanup(proofs)


def _tamper_ps(targets, *, owned_container_id: str, injected_id: str, inject: str):
    exact = {
        ("ps", "-a", "--filter", f"{kind}={name}", "--format", "json"): kind
        for kind, name in targets
    }
    hits: list[dict] = []

    def tamper(command, result):
        kind = exact.get(command)
        if kind is None:
            return None
        assert result.returncode == 0, (command, result.returncode)
        entries = json.loads(result.stdout)
        original_ids = [entry.get("Id") for entry in entries]
        assert original_ids == [owned_container_id], (command, original_ids)
        injected_ids = [injected_id] if kind == inject else []
        hits.append({
            "filter": kind,
            "command": command,
            "original_ids": original_ids,
            "injected_ids": injected_ids,
        })
        if not injected_ids:
            return None
        entries.append({"Id": injected_id, "Names": "foreign"})
        return fixture_podman.PodmanResult(0, json.dumps(entries).encode())

    return tamper, hits


def test_r10_foreign_and_tampered_evidence_never_deletes(tmp_path):
    assert_runtime()
    cases = [
        ("token", "after_receipt_container", "receipt-token"),
        ("identity", "after_receipt_container", "receipt-id"),
        ("labels", "after_receipt_container", "inspect-labels"),
        ("image", "after_receipt_container", "inspect-image"),
        ("mount", "after_receipt_container", "inspect-mount"),
        ("topology", "after_receipt_container", "inspect-topology"),
        ("zero-inspect", "after_receipt_container", "zero-inspect"),
        ("multi-inspect", "after_receipt_container", "multi-inspect"),
        ("attachment", "after_receipt_container", "attachment"),
        ("consumer", "after_receipt_container", "consumer"),
        ("missing-token-intent", "after_create_container", "missing-credentials"),
        ("removal-failure", "after_receipt_container", "removal-failure"),
    ]
    for label, fault, mode in cases:
        case = tmp_path / label
        _, state, store, _operation, record, proofs = _crash_owned(case, fault)
        names = _binding_names(record)
        receipt_resources = _receipt_record(record)["resources"]
        receipt_ids = {
            entry["kind"]: entry["id"] for entry in receipt_resources
        }
        receipt_token = next(
            (
                entry["token"] for entry in receipt_resources
                if entry["kind"] == "container"
            ),
            None,
        )
        owned_container_id = next(
            proof.identity for proof in proofs if proof.kind == "container"
        )
        inspect_mutations = {
            "inspect-labels": lambda entries: entries[0]["Config"]["Labels"].pop(
                "codegrinder.fixture.token"
            ),
            "inspect-image": lambda entries: entries[0].__setitem__(
                "ImageDigest", "sha256:" + "0" * 64
            ),
            "inspect-mount": lambda entries: entries[0]["Mounts"][0].__setitem__(
                "Name", "foreign"
            ),
            "inspect-topology": lambda entries: entries[0]["Config"]["Labels"].__setitem__(
                "codegrinder.fixture.topology", "0" * 64
            ),
            "zero-inspect": lambda entries: entries.clear(),
            "multi-inspect": lambda entries: entries.append(entries[0]),
        }
        inspect_expectations = {
            "inspect-labels": {
                "field": ("Config", "Labels", "codegrinder.fixture.token"),
                "expected_original": receipt_token,
                "expected_altered": INSPECT_FIELD_MISSING,
            },
            "inspect-image": {
                "field": ("ImageDigest",),
                "expected_original": PINNED_DIGEST,
                "expected_altered": "sha256:" + "0" * 64,
            },
            "inspect-mount": {
                "field": ("Mounts", 0, "Name"),
                "expected_original": names["volume"],
                "expected_altered": "foreign",
            },
            "inspect-topology": {
                "field": ("Config", "Labels", "codegrinder.fixture.topology"),
                "expected_original": record["topology_digest"],
                "expected_altered": "0" * 64,
            },
            "zero-inspect": {"altered_count": 0},
            "multi-inspect": {"altered_count": 2},
        }
        unrelated = f"cg-unrelated-{unique_suffix()}"
        unrelated_proof = create_test_resource("volume", unrelated)
        delegate = SubprocessPodmanRunner()
        tamper_hits: list[dict] = []
        inspect_hits: list = []
        fault_runner = None
        try:
            if mode in inspect_mutations:
                tamper, inspect_hits = make_inspect_tamper(
                    kind="container",
                    expected_name=names["container"],
                    expected_id=owned_container_id,
                    mutate=inspect_mutations[mode],
                    **inspect_expectations[mode],
                )
                delegate = TamperRunner(SubprocessPodmanRunner(), tamper)
            elif mode == "receipt-token":
                path = scratch_path(record) / "fixture-receipt.json"
                value = json.loads(path.read_text())
                value["resources"][-1]["token"] = "0" * 32
                path.write_text(json.dumps(value))
                os.chmod(path, 0o600)
            elif mode == "receipt-id":
                path = scratch_path(record) / "fixture-receipt.json"
                value = json.loads(path.read_text())
                value["resources"][-1]["id"] = "f" * 64
                path.write_text(json.dumps(value))
                os.chmod(path, 0o600)
            elif mode == "attachment":
                tamper, tamper_hits = _tamper_ps(
                    [("network", names["network"])],
                    owned_container_id=owned_container_id,
                    injected_id="a" * 64,
                    inject="network",
                )
                delegate = TamperRunner(SubprocessPodmanRunner(), tamper)
            elif mode == "consumer":
                tamper, tamper_hits = _tamper_ps(
                    [("network", names["network"]), ("volume", names["volume"])],
                    owned_container_id=owned_container_id,
                    injected_id="b" * 64,
                    inject="volume",
                )
                delegate = TamperRunner(SubprocessPodmanRunner(), tamper)
            elif mode == "missing-credentials":
                (scratch_path(record) / "fixture-env").unlink()
            elif mode == "removal-failure":
                fault_runner = FaultRunner(
                    SubprocessPodmanRunner(), ("container", "rm")
                )
                delegate = fault_runner

            runner = LoggingRunner(delegate)
            results = _recover_owned(state, runner)
            assert not results[0].cleaned, (label, results[0])
            assert scratch_path(record).exists(), label
            assert store.read_operation("CRASH-OP") is not None
            if mode == "removal-failure":
                assert results[0].phase == "CLEANUP_PENDING", (label, results[0])
                assert results[0].code == "FIXTURE_CLEANUP_FAILED", (label, results[0])
                assert fault_runner is not None and fault_runner.failures == 1, label
                assert runner.destructive() == [
                    ("container", "rm", receipt_ids["container"]),
                ], (label, runner.destructive())
                assert store.read_operation("CRASH-OP")["phase"] == "CLEANUP_PENDING"
            else:
                assert results[0].phase == "UNCERTAIN", (label, results[0])
                assert results[0].code == "FIXTURE_CLEANUP_UNCERTAIN", (label, results[0])
                assert_no_provider_destructive(runner)
                assert store.read_operation("CRASH-OP")["phase"] == "UNCERTAIN", label
                if mode in inspect_expectations:
                    assert_exact_inspect_tamper(
                        inspect_hits,
                        runner.commands,
                        command=(
                            "container", "inspect", "--format", "json",
                            names["container"],
                        ),
                        original_id=owned_container_id,
                        **inspect_expectations[mode],
                    )
                if mode == "attachment":
                    assert [hit["filter"] for hit in tamper_hits] == ["network"]
                    assert tamper_hits[0]["original_ids"] == [owned_container_id]
                    assert tamper_hits[0]["injected_ids"] == ["a" * 64]
                    assert [
                        command for command in runner.commands if command[:1] == ("ps",)
                    ] == [tamper_hits[0]["command"]]
                    assert not any(
                        f"volume={names['volume']}" in command
                        for command in runner.commands
                    )
                elif mode == "consumer":
                    assert [hit["filter"] for hit in tamper_hits] == [
                        "network", "volume",
                    ]
                    assert all(
                        hit["original_ids"] == [owned_container_id]
                        for hit in tamper_hits
                    ), tamper_hits
                    assert tamper_hits[0]["injected_ids"] == []
                    assert tamper_hits[1]["injected_ids"] == ["b" * 64]
                    assert [
                        command for command in runner.commands if command[:1] == ("ps",)
                    ] == [hit["command"] for hit in tamper_hits]
            _assert_saved_provider_resources(proofs)
            _assert_saved_provider_resources((unrelated_proof,))
            if mode == "removal-failure":
                retry_runner = LoggingRunner(SubprocessPodmanRunner())
                retry = _recover_owned(state, retry_runner)
                assert retry[0].cleaned, (label, retry[0])
                assert retry[0].phase == "CLEANED", (label, retry[0])
                assert retry_runner.destructive() == [
                    ("container", "rm", receipt_ids["container"]),
                    ("network", "rm", receipt_ids["network"]),
                    ("volume", "rm", names["volume"]),
                ], (label, retry_runner.destructive())
                for kind, name in names.items():
                    assert exists(kind, name) == 1, (label, kind)
                assert not scratch_path(record).exists()
        finally:
            _exact_cleanup((unrelated_proof,))
            _exact_cleanup(proofs)

    # A clean stopped-container boundary proves the same recorder sees the
    # exact ordered successful vector with no stop.
    _, state, store, _operation, record, proofs = _crash_owned(
        tmp_path / "clean-after-receipt-container", "after_receipt_container"
    )
    names = _binding_names(record)
    receipt_ids = {
        entry["kind"]: entry["id"] for entry in _receipt_record(record)["resources"]
    }
    try:
        runner = LoggingRunner(SubprocessPodmanRunner())
        results = _recover_owned(state, runner)
        assert results[0].cleaned, results[0]
        assert results[0].phase == "CLEANED", results[0]
        assert runner.destructive() == [
            ("container", "rm", receipt_ids["container"]),
            ("network", "rm", receipt_ids["network"]),
            ("volume", "rm", names["volume"]),
        ], runner.destructive()
        for kind, name in names.items():
            assert exists(kind, name) == 1, kind
        assert not scratch_path(record).exists()
        assert store.read_operation("CRASH-OP")["phase"] == "CLEANED"
    finally:
        _exact_cleanup(proofs)

    # Unavailable runtime and absent exact-name collisions are independent.
    _, state, store, _operation, record, proofs = _crash_owned(
        tmp_path / "runtime", "after_receipt_volume"
    )
    names = _binding_names(record)
    try:
        fault_runner = FaultRunner(SubprocessPodmanRunner(), ("--version",))
        runner = LoggingRunner(fault_runner)
        results = _recover_owned(state, runner)
        assert not results[0].cleaned
        assert results[0].phase == "UNCERTAIN"
        assert results[0].code == "FIXTURE_CLEANUP_UNCERTAIN"
        assert fault_runner.failures >= 1
        assert_no_provider_destructive(runner)
        assert store.read_operation("CRASH-OP")["phase"] == "UNCERTAIN"
        assert scratch_path(record).exists()
        _assert_saved_provider_resources(proofs)
    finally:
        _exact_cleanup(proofs)

    # A foreign resource at a pending volume name is never adopted or removed,
    # even with a fully working Podman runtime.
    _, state, store, _operation, record, proofs = _crash_owned(
        tmp_path / "pending-volume-collision", "before_create_volume"
    )
    names = _binding_names(record)
    volume_name = names["volume"]
    foreign_proof = create_test_resource("volume", volume_name)
    foreign_volume = foreign_proof.identity
    foreign_removed = False
    try:
        assert exists("volume", volume_name) == 0
        assert podman("--version").stdout.rstrip() == "podman version 4.9.3"
        assert podman(
            "info", "--format", "{{.Host.Security.Rootless}}"
        ).stdout.strip() == "true"
        runner = LoggingRunner(SubprocessPodmanRunner())
        results = _recover_owned(state, runner)
        assert not results[0].cleaned
        assert results[0].phase == "UNCERTAIN"
        assert runner.destructive() == []
        assert exists("volume", volume_name) == 0
        assert inspect_json("volume", volume_name)["Name"] == foreign_volume
        assert _receipt_record(record)["pending"]["kind"] == "volume"
        assert store.read_operation("CRASH-OP")["phase"] == "UNCERTAIN"
    finally:
        if not foreign_removed:
            _exact_cleanup((foreign_proof,))
            foreign_removed = True
        assert foreign_removed or exists("volume", volume_name) != 0
        _exact_cleanup(proofs)

    # Same crash boundary without a collision reaches CLEANED and removes only
    # the exact admitted volume.
    _, state, store, _operation, record, proofs = _crash_owned(
        tmp_path / "pending-volume-clean", "before_create_volume"
    )
    try:
        runner = LoggingRunner(SubprocessPodmanRunner())
        results = _recover_owned(state, runner)
        assert results[0].cleaned
        assert results[0].phase == "CLEANED"
        assert runner.destructive() == []
        assert not scratch_path(record).exists()
    finally:
        _exact_cleanup(proofs)

    # A foreign resource at an unadmitted network name never grants cleanup
    # authority. The owned predecessor volume survives and no destructive
    # provider command is issued.
    _, state, store, _operation, record, proofs = _crash_owned(
        tmp_path / "network-collision", "after_receipt_volume"
    )
    names = _binding_names(record)
    receipt_ids = {
        entry["kind"]: entry["id"] for entry in _receipt_record(record)["resources"]
    }
    foreign_network = names["network"]
    foreign_proof = create_test_resource("network", foreign_network)
    foreign_id = foreign_proof.identity
    foreign_removed = False
    try:
        assert exists("volume", names["volume"]) == 0
        assert inspect_json("volume", names["volume"])["Name"] == receipt_ids["volume"]
        assert podman("--version").stdout.rstrip() == "podman version 4.9.3"
        assert podman(
            "info", "--format", "{{.Host.Security.Rootless}}"
        ).stdout.strip() == "true"
        runner = LoggingRunner(SubprocessPodmanRunner())
        results = _recover_owned(state, runner)
        assert not results[0].cleaned
        assert results[0].phase == "UNCERTAIN"
        assert runner.destructive() == []
        assert exists("network", foreign_network) == 0
        assert inspect_json("network", foreign_network)["id"] == foreign_id
        assert exists("volume", names["volume"]) == 0
        assert inspect_json("volume", names["volume"])["Name"] == receipt_ids["volume"]
        assert store.read_operation("CRASH-OP")["phase"] == "UNCERTAIN"

        # Remove only the independently re-proved test-created foreign network,
        # then show the collision journal remains retained rather than
        # laundering the same uncertainty into CLEANED.
        assert inspect_json("network", foreign_network)["id"] == foreign_id
        _exact_cleanup((foreign_proof,))
        foreign_removed = True
        retry_runner = LoggingRunner(SubprocessPodmanRunner())
        retry = _recover_owned(state, retry_runner)
        assert not retry[0].cleaned
        assert retry[0].phase == "UNCERTAIN"
        assert retry_runner.destructive() == []
        assert exists("volume", names["volume"]) == 0
        assert store.read_operation("CRASH-OP")["phase"] == "UNCERTAIN"
    finally:
        if not foreign_removed:
            _exact_cleanup((foreign_proof,))
            foreign_removed = True
        _exact_cleanup(proofs)

    # A separate collision-free sibling from the same boundary cleans exactly
    # the admitted predecessor.
    _, state, store, _operation, record, proofs = _crash_owned(
        tmp_path / "network-clean", "after_receipt_volume"
    )
    names = _binding_names(record)
    try:
        runner = LoggingRunner(SubprocessPodmanRunner())
        results = _recover_owned(state, runner)
        assert results[0].cleaned
        assert results[0].phase == "CLEANED"
        assert runner.destructive() == [("volume", "rm", names["volume"])]
        assert not scratch_path(record).exists()
    finally:
        _exact_cleanup(proofs)


class _CountingS3(IndependentS3):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.requests: list[tuple[str, str]] = []

    def request(self, method: str, path: str):
        self.requests.append((method, path))
        return super().request(method, path)


def test_r11_external_interruption_never_reprobes_or_reuses_namespace(tmp_path):
    assert_runtime()
    harness = HarnessRustFS()
    try:
        harness.start()
        client = _CountingS3(
            harness.endpoint, "us-east-1", harness.access_key, harness.secret_key
        )
        deadline = time.monotonic() + 60
        while True:
            try:
                initial = client.list_buckets()
                break
            except AssertionError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.5)
        container_id = inspect_json("container", harness.container)["Id"]
        for fault in ("after_external_list", "after_external_head"):
            case = tmp_path / fault
            case.mkdir()
            repo = make_repo(case)
            state = case / "state"
            instance_id = os.urandom(16).hex()
            ambient = {
                "FIXTURE_ENDPOINT": harness.endpoint,
                "FIXTURE_REGION": "us-east-1",
                "FIXTURE_ACCESS_KEY": harness.access_key,
                "FIXTURE_SECRET_KEY": harness.secret_key,
            }
            payload = json.dumps({
                "endpoint": harness.endpoint,
                "region": "us-east-1",
                "access_key": harness.access_key,
                "secret_key": harness.secret_key,
            })
            child_argv: list[str] = []
            diagnostic_path = new_child_diagnostic_path(case)
            result = run_crash_child(
                "external", "--state", str(state), "--repo", str(repo.root),
                "--operation-id", f"EXT-{fault}", "--fault", fault,
                "--instance-id", instance_id,
                stdin_payload=payload, argv_sink=child_argv,
                diagnostic_path=diagnostic_path,
            )
            assert_crash_child_reached_hook(result, fault, diagnostic_path=diagnostic_path)
            assert harness.access_key not in child_argv, fault
            assert harness.secret_key not in child_argv, fault
            assert "--access-key" not in child_argv, fault
            assert "--secret-key" not in child_argv, fault
            store = FixtureStore(state)
            operation = store.read_operation(f"EXT-{fault}")
            assert operation is not None
            record = store.read_instance(instance_id)
            assert record is not None
            namespace = record["namespace"]
            assert namespace == "cg-" + instance_id
            before_requests = list(client.requests)
            assert namespace not in initial
            assert client.head_bucket(namespace) == 404
            before_requests = list(client.requests)

            class NoContactExternal(ExternalFixtureProvider):
                def inspect(self, spec, context):
                    raise AssertionError("borrowed recovery must not contact the provider")

                def destroy(self, spec, context):
                    raise AssertionError("borrowed recovery must not destroy")

            registry = FixtureRegistry(
                {"external": NoContactExternal()}, v2_only={"external"}
            )
            with engine.single_runner(state):
                results = fixture_lifecycle.FixtureRecovery(
                    store=FixtureStore(state), registry=registry
                ).reconcile()
            assert results[0].cleaned, (fault, results[0])
            assert results[0].phase == "CLEANED"
            assert client.requests == before_requests
            assert client.list_buckets() == initial
            assert client.head_bucket(namespace) == 404
            assert inspect_json("container", harness.container)["Id"] == container_id
            with engine.single_runner(state):
                retry = fixture_lifecycle.FixtureRecovery(
                    store=FixtureStore(state), registry=registry
                ).reconcile()
            assert retry[0].cleaned
            reread = FixtureStore(state).read_instance(instance_id)
            assert reread is not None
            assert reread["namespace"] == namespace
            assert reread["phase"] == "CLEANED"

            # A cleaned external namespace stays reserved. Force a new
            # operation to allocate the same instance ID and require refusal
            # during namespace uniqueness before any probe or journal write.
            old_operation_path = FixtureStore(state).operation_path(f"EXT-{fault}")
            old_instance_path = FixtureStore(state).instance_path(instance_id)
            old_operation_bytes = old_operation_path.read_bytes()
            old_instance_bytes = old_instance_path.read_bytes()
            live_registry = FixtureRegistry(
                {"external": ExternalFixtureProvider()}, v2_only={"external"}
            )
            live_manager = FixtureManager(state_dir=state, registry=live_registry)
            spec = external_spec()
            contacted: list[str] = []

            def forbidden_probe(*args, **kwargs):
                contacted.append("probe")
                raise AssertionError("reused namespace must be refused before probes")

            reuse_operation = f"REUSE-{fault}"
            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(
                    FixtureStore, "new_instance_id",
                    lambda self, reserved=None: instance_id,
                )
                patch.setattr(fixture_external, "probe_health", forbidden_probe)
                patch.setattr(fixture_external, "probe_s3_list", forbidden_probe)
                patch.setattr(fixture_external, "probe_s3_head_absent", forbidden_probe)
                with engine.single_runner(state):
                    with pytest.raises(fixture_lifecycle.FixtureLifecycleError) as exc:
                        live_manager.prepare_v2(
                            operation_id=reuse_operation,
                            pr_id="FIXTURE-03-E",
                            stage="CODE",
                            fixture_ids=[spec.fixture_id],
                            specs={spec.fixture_id: spec},
                            selection=repo.selection(),
                            ambient=ambient,
                        )
            assert "FIXTURE_IDENTITY_MISMATCH" in str(exc.value), (fault, exc.value)
            assert contacted == [], fault
            assert FixtureStore(state).read_operation(reuse_operation) is None
            assert not FixtureStore(state).operation_path(reuse_operation).exists()
            assert old_operation_path.read_bytes() == old_operation_bytes
            assert old_instance_path.read_bytes() == old_instance_bytes

            # A genuinely fresh allocation succeeds with real authenticated
            # probes and a distinct namespace.
            fresh_operation = f"FRESH-{fault}"
            with engine.single_runner(state):
                session = live_manager.prepare_v2(
                    operation_id=fresh_operation,
                    pr_id="FIXTURE-03-E",
                    stage="CODE",
                    fixture_ids=[spec.fixture_id],
                    specs={spec.fixture_id: spec},
                    selection=repo.selection(),
                    ambient=ambient,
                )
                fresh_id = session._operation["instance_ids"][0]
                fresh_record = FixtureStore(state).read_instance(fresh_id)
                assert fresh_record is not None
                fresh_namespace = fresh_record["namespace"]
                assert fresh_namespace != namespace, fault
                assert fresh_namespace == "cg-" + fresh_id
                assert session.connections, fault
                session.abort()
            assert client.list_buckets() == initial
            assert client.head_bucket(namespace) == 404
            assert client.head_bucket(fresh_namespace) == 404
            assert inspect_json("container", harness.container)["Id"] == container_id
            assert FixtureStore(state).read_instance(instance_id)["namespace"] == namespace
            assert FixtureStore(state).read_instance(instance_id)["phase"] == "CLEANED"
    finally:
        harness.cleanup()


def _run_gate_subprocess(tmp_path: Path, source: str, required: str) -> subprocess.CompletedProcess:
    test_file = tmp_path / "test_gate_case.py"
    test_file.write_text(textwrap.dedent(source))
    environment = dict(os.environ)
    environment["PYTHONPATH"] = (
        str(ROOT / "scripts")
        + (os.pathsep + environment["PYTHONPATH"] if environment.get("PYTHONPATH") else "")
    )
    return subprocess.run(
        [
            sys.executable, "-m", "pytest", "-q", "-o", "addopts=",
            "--strict-markers", "-p", "fixture_gate",
            "--fixture-required-test", f"test_gate_case.py::{required}",
            str(test_file),
        ],
        capture_output=True, text=True, cwd=tmp_path, env=environment,
    )


_SCRIPT_GATE_NODE = "test_mini_case"


def _copy_actual_gate_script(case: Path) -> Path:
    """Copy the real script and plugin into a disposable miniature root."""
    scripts = case / "scripts"
    tests = case / "tests"
    binaries = case / "bin"
    for directory in (scripts, tests, binaries):
        directory.mkdir(parents=True)
    shutil.copyfile(SCRIPT, scripts / "test-fixtures.sh")
    for module in (
        "fixture_gate.py", "fixture_e2e_diagnostics.py",
        "fixture_e2e_schema.py", "fixture_e2e_report.py",
        "fixture_child_diagnostics.py",
    ):
        shutil.copyfile(ROOT / "scripts" / module, scripts / module)
    copied = (scripts / "test-fixtures.sh").read_text()
    head, rest = copied.split("required_tests=(", 1)
    _, tail = rest.split(")", 1)
    copied = (
        head
        + 'required_tests=(\n'
        + f'  "tests/test_fixture_runtime.py::{_SCRIPT_GATE_NODE}"\n'
        + ")\n"
        + tail
    )
    (scripts / "test-fixtures.sh").write_text(copied)
    (case / "pytest.ini").write_text(
        "[pytest]\n"
        "markers =\n"
        "    fixture_runtime: disposable script-level gate control\n"
    )
    log = case / "preflight.log"
    podman_stub = binaries / "podman"
    podman_stub.write_text("\n".join([
        "#!/bin/sh",
        'printf "%s\\n" "$*" >> "$PREFLIGHT_LOG"',
        'case "$1" in',
        "  --version) echo 'podman version 4.9.3'; exit 0 ;;",
        "  info)",
        '    case "$3" in',
        '      *Host.Security.Rootless*) echo "true" ;;',
        '      *Host.NetworkBackend*) echo "netavark" ;;',
        '      *Host.OCIRuntime.Name*) echo "crun" ;;',
        "      *) exit 125 ;;",
        "    esac",
        "    exit 0 ;;",
        "  image)",
        '    if [ "$2" = "exists" ]; then exit 0; fi',
        '    if [ "$2" = "inspect" ]; then echo "sha256:69bd3c4d8d79b74723bfd68c9fbd9085155d4d4b44a5a136d87502f3075cc68c"; exit 0; fi',
        "    exit 125 ;;",
        "  *) exit 125 ;;",
        "esac",
        "",
    ]))
    os.chmod(podman_stub, 0o755)
    uv_stub = binaries / "uv"
    uv_stub.write_text("\n".join([
        "#!/bin/sh",
        "set -eu",
        'if [ "${1:-}" = "run" ]; then shift; fi',
        'if [ "${1:-}" = "--no-sync" ]; then shift; fi',
        'if [ "${1:-}" = "pytest" ]; then shift; fi',
        f'exec "{sys.executable}" -m pytest "$@"',
        "",
    ]))
    os.chmod(uv_stub, 0o755)
    return log


def _run_script_gate_case(
    case: Path, source: str, *, required_present: bool
) -> tuple[subprocess.CompletedProcess, str]:
    test_file = case / "tests" / "test_fixture_runtime.py"
    test_file.write_text(textwrap.dedent(source))
    environment = nested_gate_environment(
        case / "bin", case / "bin" / "podman",
        PREFLIGHT_LOG=str(case / "preflight.log"),
    )
    log_path = case / "preflight.log"
    log_path.unlink(missing_ok=True)
    result = subprocess.run(
        ["bash", str(case / "scripts" / "test-fixtures.sh")],
        capture_output=True, text=True, cwd=case, env=environment,
    )
    log = log_path.read_text() if log_path.exists() else ""
    for expected in ("--version", "info", "image exists", "image inspect"):
        assert expected in log, (case.name, expected, log)
    assert ("test_mini_case" in test_file.read_text()) is required_present
    return result, result.stdout + result.stderr


def test_r12_gate_rejects_missing_skip_xfail_failure(tmp_path):
    assert_runtime()
    script = SCRIPT.read_text()
    for name in REQUIRED_NODE_IDS:
        assert f"test_fixture_runtime.py::{name}" in script, name
    assert "CODEGRINDER_CHECK_ARTIFACT_DIR" in script
    assert "fixture_e2e_diagnostics" in script
    assert "--fixture-diagnostic-dir" in script
    assert "fixture_e2e_report.py" in script
    assert "final-result" in script
    workflow = (ROOT / ".github" / "workflows" / "python-tests.yml").read_text()
    assert "bash scripts/test-fixtures.sh" in workflow
    cases = [
        ("missing", "def test_present():\n    assert True\n", "test_absent", False),
        (
            "skip",
            "import pytest\n\ndef test_skips():\n    pytest.skip('not qualified')\n",
            "test_skips", False,
        ),
        (
            "xfail",
            "import pytest\n\n@pytest.mark.xfail\ndef test_xfails():\n    assert False\n",
            "test_xfails", False,
        ),
        ("failure", "def test_fails():\n    assert False\n", "test_fails", False),
        ("pass", "def test_passes():\n    assert True\n", "test_passes", True),
    ]
    for label, source, required, expected_success in cases:
        case = tmp_path / label
        case.mkdir()
        result = _run_gate_subprocess(case, source, required)
        if expected_success:
            assert result.returncode == 0, (label, result.stdout, result.stderr)
        else:
            assert result.returncode != 0, (label, result.stdout, result.stderr)

    # Repeat the positive and negative controls through the actual copied
    # script, actual plugin and a real child pytest process. Preflight is
    # proven complete before collection or call, and every negative must exit
    # nonzero for the gate's specific reason.
    mini_script = tmp_path / "script-gate"
    _copy_actual_gate_script(mini_script)
    marker = mini_script / "passing-body-marker"
    passing = (
        "from pathlib import Path\n"
        "import pytest\n"
        "pytestmark = pytest.mark.fixture_runtime\n"
        "\n"
        f"def {_SCRIPT_GATE_NODE}():\n"
        f"    Path({str(marker)!r}).write_text('body reached')\n"
        "    assert True\n"
    )
    result, output = _run_script_gate_case(
        mini_script, passing, required_present=True
    )
    assert result.returncode == 0, output
    assert marker.read_text() == "body reached"
    assert f"PASS {_SCRIPT_GATE_NODE} receipt=" in output, output
    assert "1 passed" not in output, output

    script_cases = [
        (
            "missing",
            "import pytest\npytestmark = pytest.mark.fixture_runtime\n\ndef test_present():\n    assert True\n",
            False,
            "NOT-RUN test_mini_case",
        ),
        (
            "skip",
            f"import pytest\npytestmark = pytest.mark.fixture_runtime\n\ndef {_SCRIPT_GATE_NODE}():\n    pytest.skip('not qualified')\n",
            True,
            "SKIP test_mini_case",
        ),
        (
            "xfail",
            f"import pytest\npytestmark = pytest.mark.fixture_runtime\n\n@pytest.mark.xfail\ndef {_SCRIPT_GATE_NODE}():\n    assert False\n",
            True,
            "XFAIL test_mini_case",
        ),
        (
            "failure",
            f"import pytest\npytestmark = pytest.mark.fixture_runtime\n\ndef {_SCRIPT_GATE_NODE}():\n    assert False\n",
            True,
            "FAIL test_mini_case",
        ),
    ]
    for label, source, required_present, diagnostic in script_cases:
        result, output = _run_script_gate_case(
            mini_script, source, required_present=required_present
        )
        assert result.returncode != 0, (label, output)
        assert diagnostic in output, (label, output)
        assert not any(
            line.startswith("PASS ") for line in output.splitlines()
        ), (label, output)
        assert "supplied check artifact directory" not in output, (label, output)


def test_r13_native_coding_child_qualification_and_cleanup(tmp_path):
    """Real owned fixture plus a real blocking child and run_coding cleanup."""
    assert_runtime()
    result_holder = {"result": object(), "callbacks": []}
    with owned_setup(tmp_path / "coding", specs=[spec_for("rustfs-coding")]) as setup:
        spec = spec_for("rustfs-coding")
        health_url = fixture_health_urls(
            [spec.fixture_id], {spec.fixture_id: spec}, setup.session.connections,
        )[0]
        assert health_status(health_url) == 200

        def execute(started):
            child = subprocess.Popen(["true"], start_new_session=True)
            started(child.pid)
            child.wait()
            result_holder["callbacks"].append("execute")
            return result_holder["result"]

        outcome = setup.session.run_coding(
            qualify=lambda connections: result_holder["callbacks"].append("qualify"),
            admit=lambda: result_holder["callbacks"].append("admit"),
            execute=execute,
            quiesce=lambda identity, timeout: result_holder["callbacks"].append("quiesce"),
        )
        assert outcome.result is result_holder["result"]
        assert result_holder["callbacks"] == ["qualify", "admit", "execute", "quiesce"]
        operation = FixtureStore(setup.state).read_operation(setup.session.operation_id)
        assert operation["phase"] == "CLEANED"
        assert not any(
            exists(kind, name) == 0
            for kind, name in (
                ("container", setup.records[0]["binding"]["container_name"]),
                ("network", setup.records[0]["binding"]["network_name"]),
                ("volume", setup.records[0]["binding"]["volume_name"]),
            )
        )

def _r14_observe() -> tuple[dict, dict]:
    linux = collect_linux_processes(())
    observation = collect_podman_observation(linux)
    return observation, linux


def _r14_failure_kind(exc: BaseException) -> str:
    if isinstance(exc, fixture_lifecycle.FixtureLifecycleError):
        return "PREREQUISITE"
    if isinstance(exc, AssertionError):
        return "ASSERTION"
    if isinstance(exc, TeardownError):
        return "TEARDOWN"
    if getattr(exc, "args", ()) == ("R14_OBSERVATION_INCONCLUSIVE",):
        return "INCONCLUSIVE"
    return "OTHER"


def _r14_failure_code(exc: BaseException) -> str | None:
    candidates: list[object] = [getattr(exc, "code", None)]
    context = getattr(exc, "r14_context", None)
    if isinstance(context, dict):
        candidates.extend([
            context.get("target_code"), context.get("reason_code"),
        ])
    evidence = getattr(exc, "teardown_evidence", None)
    if isinstance(evidence, tuple) and len(evidence) == 3:
        candidates.append(evidence[2])
    for value in candidates:
        if isinstance(value, str) and value in R14_AGGREGATE_CODE_VALUES:
            return value
    return None


def _r14_cleanup_failure_record(
    harness: str, exc: BaseException,
) -> dict[str, object]:
    context = "UNKNOWN"
    resource_kind = "UNKNOWN"
    cause_code = "UNRESOLVED"
    evidence = getattr(exc, "teardown_evidence", None)
    if isinstance(evidence, tuple) and len(evidence) == 3:
        raw_context, raw_kind, raw_cause = evidence
        if (
            isinstance(raw_context, str)
            and raw_context in TEARDOWN_CONTEXTS
        ):
            context = raw_context
        if (
            isinstance(raw_kind, str)
            and raw_kind in TEARDOWN_RESOURCE_KINDS
        ):
            resource_kind = raw_kind
        if (
            isinstance(raw_cause, str)
            and raw_cause in TEARDOWN_CAUSE_CODES
        ):
            cause_code = raw_cause
    return {
        "harness": harness,
        "context": context,
        "resource_kind": resource_kind,
        "cause_code": cause_code,
    }


def _r14_aggregate_record(
    stage: str,
    body_failure: BaseException | None,
    cleanup_failures: list[dict[str, object]],
    *,
    start_failed: bool = False,
    setup_failure: tuple[str, str] | None = None,
) -> dict[str, object]:
    preceding: dict[str, object] | None = None
    if body_failure is not None:
        valid_stage = (
            stage if stage in R14_FAILURE_STAGE_VALUES else "UNKNOWN"
        )
        if start_failed:
            if setup_failure is None:
                preceding = {
                    "stage": valid_stage,
                    "failure_kind": "OTHER",
                    "code": "UNRESOLVED",
                }
            else:
                point, cause = setup_failure
                preceding = {
                    "stage": valid_stage,
                    "failure_kind": _r14_failure_kind(body_failure),
                    "code": r14_setup_code(point, cause),
                }
        else:
            preceding = {
                "stage": valid_stage,
                "failure_kind": _r14_failure_kind(body_failure),
                "code": _r14_failure_code(body_failure),
            }
    return {
        "preceding": preceding,
        "cleanup_failures": cleanup_failures,
    }


def _r14_cycle(root: Path, *, inject_failure: bool) -> None:
    root.mkdir()
    control = HarnessRustFS()
    service = UnlabelledRustFS()
    control_id: str | None = None
    stage = "CONTROL_SETUP"
    body_failure: BaseException | None = None
    control_start_failed = False
    control_setup_failure: tuple[str, str] | None = None
    service_start_failed = False
    service_setup_failure: tuple[str, str] | None = None
    try:
        try:
            control.start()
        except BaseException as exc:
            control_start_failed = True
            control_setup_failure = r14_setup_failure(exc)
            raise
        control_id = inspect_json("container", control.container)["Id"]
        assert exists("container", control.container) == 0
        control_container_proof = next(
            proof for proof in control.proofs if proof.kind == "container"
        )
        assert control_container_proof.identity == control_id
        control_network_proof = next(
            proof for proof in control.proofs if proof.kind == "network"
        )
        control_volume_proof = next(
            proof for proof in control.proofs if proof.kind == "volume"
        )
        control_network_id = control_network_proof.identity
        assert control_network_id is not None
        stage = "BASELINE"
        before, before_linux = _r14_observe()
        validate_r14_observation(
            before,
            stage="BASELINE",
            control_container_id=control_id,
            control_network_id=control_network_id,
            control_volume_name=control_volume_proof.name,
            linux=before_linux,
        )

        stage = "SERVICE_SETUP"
        try:
            service.start()
        except BaseException as exc:
            service_start_failed = True
            service_setup_failure = r14_setup_failure(exc)
            raise
        assert service.container_id is not None
        assert service.create_acknowledgement == service.container_id
        assert inspect_json(
            "container", service.container,
        )["Id"] == service.container_id
        service_container_proof = next(
            proof for proof in service.proofs if proof.kind == "container"
        )
        assert service_container_proof.identity == service.container_id
        assert service_container_proof.label_map() == {}
        service_network_proof = next(
            proof for proof in service.proofs if proof.kind == "network"
        )
        service_volume_proof = next(
            proof for proof in service.proofs if proof.kind == "volume"
        )
        service_network_id = service_network_proof.identity
        assert service_network_id is not None
        stage = "FINAL"
        after, after_linux = _r14_observe()
        comparison = assert_r14_podman_audit_detection(
            before,
            after,
            new_container_id=service.container_id,
            control_container_id=control_id,
            control_network_id=control_network_id,
            control_volume_name=control_volume_proof.name,
            new_network_id=service_network_id,
            new_volume_name=service_volume_proof.name,
            before_linux=before_linux,
            after_linux=after_linux,
        )
        assert (
            "container:" + service.container_id
            in comparison["newly_observed"]
        )
        if inject_failure:
            stage = "INJECTED_FAILURE"
            raise AssertionError(
                "injected R14 failure after both services were proved"
            )
    except BaseException as exc:
        body_failure = exc

    cleanup_failures: list[dict[str, object]] = []
    service_failure: BaseException | None = None
    control_failure: BaseException | None = None
    try:
        if service.container_id is not None:
            assert (
                inspect_json("container", service.container)["Id"]
                == service.container_id
            )
        network_proofs = [
            proof for proof in service.proofs if proof.kind == "network"
        ]
        if network_proofs:
            assert (
                inspect_json("network", service.network)["id"]
                == network_proofs[0].identity
            )
        service.cleanup()
        assert exists("container", service.container) == 1
        assert exists("network", service.network) == 1
        assert exists("volume", service.volume) == 1
    except BaseException as exc:
        service_failure = exc
        cleanup_failures.append(
            _r14_cleanup_failure_record("SERVICE", exc)
        )
    try:
        if control_id is not None:
            assert exists("container", control.container) == 0
            assert inspect_json(
                "container", control.container,
            )["Id"] == control_id
            assert control.alive()
        control.cleanup()
        assert exists("container", control.container) == 1
        assert exists("network", control.network) == 1
        assert exists("volume", control.volume) == 1
    except BaseException as exc:
        control_failure = exc
        cleanup_failures.append(
            _r14_cleanup_failure_record("CONTROL", exc)
        )

    if stage == "CONTROL_SETUP" and control_start_failed:
        start_failed = True
        setup_failure = control_setup_failure
    elif stage == "SERVICE_SETUP" and service_start_failed:
        start_failed = True
        setup_failure = service_setup_failure
    else:
        start_failed = False
        setup_failure = None

    if cleanup_failures:
        primary = (
            service_failure
            if service_failure is not None
            else control_failure
        )
        assert primary is not None
        if body_failure is not None:
            context = getattr(body_failure, "r14_context", None)
            if context is not None:
                try:
                    setattr(primary, "r14_context", context)
                except Exception:
                    pass
        try:
            setattr(
                primary,
                "r14_failure_aggregate",
                _r14_aggregate_record(
                    stage, body_failure, cleanup_failures,
                    start_failed=start_failed,
                    setup_failure=setup_failure,
                ),
            )
        except Exception:
            pass
        raise primary
    if body_failure is not None:
        if start_failed:
            try:
                setattr(
                    body_failure,
                    "r14_failure_aggregate",
                    _r14_aggregate_record(
                        stage, body_failure, [],
                        start_failed=True,
                        setup_failure=setup_failure,
                    ),
                )
            except Exception:
                pass
        raise body_failure

def test_r14_unlabelled_podman_audit_and_control(tmp_path):
    """Real unlabelled disposable service, unrelated control and clean teardown."""
    assert_runtime()
    _r14_cycle(tmp_path / "success", inject_failure=False)
    with pytest.raises(AssertionError, match="injected R14 failure"):
        _r14_cycle(tmp_path / "failure", inject_failure=True)
