"""Focused deterministic tests for private rootless Podman correlation."""
from __future__ import annotations

import copy
import hashlib
import json
import os
from datetime import UTC, datetime
from pathlib import Path

import pytest

from codegrinder import fixture_lifecycle, fixture_podman, podman_audit
from codegrinder.fixture_podman import PodmanResult
from codegrinder.podman_audit import (
    DEFAULT_LIMITS,
    PodmanAuditLimits,
    collect_podman_observation,
    compare_podman_observations,
)
from codegrinder.resource_audit import collect_linux_processes
from fixture_runtime_support import (
    assert_r14_podman_audit_detection,
    validate_r14_observation,
)

BOOT_A = "11111111-1111-4111-8111-111111111111"
BOOT_B = "22222222-2222-4222-8222-222222222222"
LOCAL_UID = os.geteuid()
UTC_TIME = datetime(2025, 1, 2, 3, 4, 5, 123456, tzinfo=UTC)
CID_A = "a" * 64
CID_B = "b" * 64
CID_C = "c" * 64
NID_A = "d" * 64
NID_B = "e" * 64
NID_C = "f" * 64
SECRET = "secret-podman-audit-sentinel-9f3a"

OBSERVATION_KEYS = {
    "version",
    "visibility",
    "started_monotonic_ns",
    "ended_monotonic_ns",
    "linux_coverage",
    "linux_boot_id",
    "runtime",
    "coverage",
    "runtime_context_digest",
    "limits",
    "omissions",
    "phases",
    "containers",
    "networks",
    "volumes",
    "helpers",
    "links",
}


def _compact(value: object) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode("ascii")


def _stat_text(pid: int, *, ppid: int = 0, pgid: int | None = None,
               start: str = "100", comm: str = "python3.14") -> str:
    if pgid is None:
        pgid = pid
    zeros = " ".join(["0"] * 15)
    return f"{pid} ({comm}) S {ppid} {pgid} {pid} {zeros} {start}\n"


def _add_proc(
    root: Path, pid: int, *, ppid: int = 0, pgid: int | None = None,
    start: str = "100", exe: str = "/usr/bin/python3.14",
    comm: str | None = None,
) -> None:
    proc = root / str(pid)
    proc.mkdir(parents=True, exist_ok=True)
    name = Path(exe).name if comm is None else comm
    (proc / "stat").write_text(
        _stat_text(pid, ppid=ppid, pgid=pgid, start=start, comm=name)
    )
    (proc / "status").write_text(
        f"Name:\t{name}\nUid:\t{LOCAL_UID}\t{LOCAL_UID}\t{LOCAL_UID}\t{LOCAL_UID}\n"
    )
    os.symlink(exe, proc / "exe")
    os.symlink("/tmp/not-a-target", proc / "cwd")
    (proc / "fd").mkdir()


def _make_linux(
    tmp_path: Path, processes: list[dict] | None = None, *,
    boot_id: str = BOOT_A, partial: bool = False,
    name: str = "proc",
) -> dict:
    root = tmp_path / name
    (root / "sys" / "kernel" / "random").mkdir(parents=True, exist_ok=True)
    (root / "sys" / "kernel" / "random" / "boot_id").write_text(boot_id + "\n")
    specs = processes if processes is not None else [
        {"pid": 11, "exe": "/usr/bin/rustfs", "ppid": 10, "start": "100"},
        {"pid": 10, "exe": "/usr/bin/conmon", "ppid": 0, "start": "90"},
    ]
    for spec in specs:
        _add_proc(root, **spec)
    if partial:
        (root / "99").mkdir(parents=True, exist_ok=True)
    return collect_linux_processes(
        (),
        proc_root=root,
        monotonic_ns=lambda: 0,
        utc_now=lambda: UTC_TIME,
    )


def _ps_entry(identifier: str = CID_A, state: str = "running") -> dict:
    return {"Id": identifier, "State": state, "Names": [SECRET]}


def _inspect_entry(
    identifier: str = CID_A, *, pid: int | None = 11,
    conmon_pid: int | None = 10, running: bool = True,
    networks: dict | None = None,
    mounts: list | None = None,
    publish_ports: bool = True,
) -> dict:
    if networks is None:
        networks = {"network-a": {"NetworkID": "network-a"}}
    if mounts is None:
        mounts = [{"Type": "volume", "Name": "volume-a"}]
    state: dict[str, object] = {"Running": running}
    if pid is not None:
        state["Pid"] = pid
    if conmon_pid is not None:
        state["ConmonPid"] = conmon_pid
    return {
        "Id": identifier,
        "Name": "/" + SECRET,
        "Created": "2025-01-01T00:00:00Z",
        "State": state,
        "NetworkSettings": {
            "Networks": networks,
            "Ports": {"127.0.0.1:12345->9000/tcp": []} if publish_ports else {},
        },
        "Mounts": mounts,
        "HostConfig": {"PortBindings": {"9000/tcp": [{"HostPort": "12345"}]}},
        "Config": {
            "Env": [f"SECRET={SECRET}"],
            "Labels": {"secret": SECRET},
            "Image": SECRET,
        },
    }


class FakeRunner:
    """Strict fake Podman runner that records argv and returns raw results."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.deadlines: list[float] = []
        self.containers: dict[str, dict] = {}
        self.networks: list[dict] = [
            {"id": NID_A, "name": "network-a", "labels": {"secret": SECRET}}
        ]
        self.volumes: list[dict] = [
            {"Name": "volume-a", "Labels": {"secret": SECRET}}
        ]
        self.version = b"podman version 4.9.3\n"
        self.rootless = b"true\n"
        self.stderr = b""
        self.overrides: dict[tuple[str, ...], object] = {}
        self.failures: dict[tuple[str, ...], BaseException] = {}
        self.ps_override: object = None
        self.network_override: object = None
        self.volume_override: object = None
        self.inspect_override: dict[str, object] = {}

    def add_container(
        self, identifier: str = CID_A, *, state: str = "running",
        inspect: dict | None = None,
    ) -> None:
        self.containers[identifier] = inspect or _inspect_entry(identifier)
        if self.ps_override is None:
            self.ps_override = None

    def _result(self, payload: object) -> PodmanResult:
        if isinstance(payload, PodmanResult):
            return payload
        if isinstance(payload, (bytes, bytearray)):
            return PodmanResult(0, bytes(payload), self.stderr)
        if isinstance(payload, str):
            return PodmanResult(0, payload.encode(), self.stderr)
        return PodmanResult(0, json.dumps(payload).encode(), self.stderr)

    def run(self, argv, *, deadline: float) -> PodmanResult:
        command = tuple(argv)
        self.calls.append(command)
        self.deadlines.append(deadline)
        if command in self.failures:
            raise self.failures[command]
        if command in self.overrides:
            value = self.overrides[command]
            if callable(value):
                return value(command)
            return self._result(value)
        if command == ("--version",):
            return PodmanResult(0, self.version, self.stderr)
        if command == ("info", "--format", "{{.Host.Security.Rootless}}"):
            return PodmanResult(0, self.rootless, self.stderr)
        if command == ("ps", "--all", "--no-trunc", "--format", "json"):
            if self.ps_override is not None:
                return self._result(self.ps_override)
            entries = [
                _ps_entry(identifier, state)
                for identifier, state in sorted(
                    (key, value.get("State", {}).get("Running") and "running" or "exited")
                    for key, value in self.containers.items()
                )
            ]
            return PodmanResult(0, json.dumps(entries).encode(), self.stderr)
        if command == ("network", "ls", "--no-trunc", "--format", "json"):
            if self.network_override is not None:
                return self._result(self.network_override)
            return PodmanResult(0, json.dumps(self.networks).encode(), self.stderr)
        if command == ("volume", "ls", "--format", "json"):
            if self.volume_override is not None:
                return self._result(self.volume_override)
            return PodmanResult(0, json.dumps(self.volumes).encode(), self.stderr)
        if command[:2] == ("container", "inspect"):
            identifier = command[-1]
            if identifier in self.inspect_override:
                override = self.inspect_override[identifier]
                if isinstance(override, dict):
                    return PodmanResult(0, json.dumps([override]).encode(), self.stderr)
                if isinstance(override, list):
                    return PodmanResult(0, json.dumps(override).encode(), self.stderr)
                return self._result(override)
            observed = self.containers.get(identifier)
            if observed is None:
                return PodmanResult(125, b"", b"missing")
            return PodmanResult(0, json.dumps([observed]).encode(), self.stderr)
        raise AssertionError(f"unexpected argv {command!r}")


def _collect(
    linux: dict, runner: FakeRunner, *,
    limits: object = None,
    resolver: object = None,
    monotonic=None,
) -> dict:
    if resolver is None:
        def resolver(name):
            return "/usr/bin/podman"
    if monotonic is None:
        def monotonic():
            return 0
    return collect_podman_observation(
        linux,
        limits,
        runner=runner,
        executable_resolver=resolver,
        monotonic=monotonic,
    )


def _default_obs(
    tmp_path: Path, *, processes: list[dict] | None = None,
    boot_id: str = BOOT_A, runner: FakeRunner | None = None,
    limits: object = None, resolver: object = None,
    partial_linux: bool = False, name: str = "proc",
) -> tuple[dict, dict, FakeRunner]:
    linux = _make_linux(
        tmp_path, processes, boot_id=boot_id, partial=partial_linux, name=name
    )
    runner = runner or FakeRunner()
    if not runner.containers:
        runner.add_container(CID_A)
    observation = _collect(
        linux, runner, limits=limits, resolver=resolver
    )
    return observation, linux, runner


def _omission_map(observation: dict) -> dict[str, int]:
    return {
        entry["reason_code"]: entry["count"]
        for entry in observation["omissions"]
    }


def _links(observation: dict, evidence: str) -> list[dict]:
    return [
        link for link in observation["links"]
        if link["evidence"] == evidence
    ]


# ---------------------------------------------------------------------------
# T1: absent runtime and Linux preservation
# ---------------------------------------------------------------------------


def test_t1_absent_executable_no_runner_and_linux_preserved(tmp_path):
    linux = _make_linux(tmp_path)

    class NoCallRunner:
        def run(self, argv, *, deadline):
            raise AssertionError("runner must not be called when podman is absent")

    original = copy.deepcopy(linux)
    observation = collect_podman_observation(
        linux,
        runner=NoCallRunner(),
        executable_resolver=lambda: None,
        monotonic=lambda: 0,
    )
    assert set(observation) == OBSERVATION_KEYS
    assert observation["runtime"] == "ABSENT"
    assert observation["coverage"] == "NOT_APPLICABLE"
    assert observation["linux_coverage"] == "COMPLETE"
    assert observation["linux_boot_id"] == BOOT_A
    assert observation["omissions"] == []
    for key in ("containers", "networks", "volumes", "helpers", "links"):
        assert observation[key] == []
    assert all(
        entry["status"] == "NOT_APPLICABLE"
        for entry in observation["phases"].values()
    )
    assert linux == original
    assert "processes" not in observation
    assert "pid" not in json.dumps(observation)


def test_t1_absent_preserves_partial_linux_coverage_byte_for_byte(tmp_path):
    linux = _make_linux(tmp_path, partial=True)
    before = copy.deepcopy(linux)
    observation = collect_podman_observation(
        linux, runner=FakeRunner(), executable_resolver=lambda name: None,
        monotonic=lambda: 0,
    )
    assert linux == before
    assert observation["linux_coverage"] == linux["coverage"] == "PARTIAL"
    assert observation["runtime"] == "ABSENT"
    assert observation["coverage"] == "NOT_APPLICABLE"


def test_t1_absent_and_invalid_resolver_validation_before_podman(tmp_path):
    linux = _make_linux(tmp_path)
    before = copy.deepcopy(linux)
    empty_calls = []

    class RecordingRunner:
        def run(self, argv, *, deadline):
            empty_calls.append(argv)
            raise AssertionError("runner must not be called")

    with pytest.raises(ValueError) as caught:
        collect_podman_observation(
            linux, runner=RecordingRunner(), executable_resolver=lambda: "",
            monotonic=lambda: 0,
        )
    assert str(caught.value) == "EXECUTABLE_RESOLVE_FAILED"
    assert empty_calls == []
    assert linux == before
    with pytest.raises(ValueError, match="INVALID_OBSERVATION"):
        collect_podman_observation(
            {"bad": True}, runner=FakeRunner(),
            executable_resolver=lambda: None, monotonic=lambda: 0,
        )
    with pytest.raises(ValueError, match="EXECUTABLE_RESOLVE_FAILED"):
        collect_podman_observation(
            linux, runner=FakeRunner(),
            executable_resolver=lambda: (_ for _ in ()).throw(RuntimeError(SECRET)),
            monotonic=lambda: 0,
        )
    with pytest.raises(ValueError, match="INVALID_RESOLVER"):
        collect_podman_observation(
            linux, runner=FakeRunner(), executable_resolver=object(),
            monotonic=lambda: 0,
        )


class _NoCallRunner:
    def run(self, argv, *, deadline):
        raise AssertionError("runner must not be called")


def test_default_resolver_true_absence_and_found_path(tmp_path, monkeypatch):
    absent_linux = _make_linux(tmp_path, name="proc-default-absent")
    absent_before = copy.deepcopy(absent_linux)
    which_calls = []

    def returns_none(name):
        which_calls.append(name)
        return None

    monkeypatch.setattr(podman_audit.shutil, "which", returns_none)
    absent = collect_podman_observation(
        absent_linux,
        runner=_NoCallRunner(),
        executable_resolver=None,
        monotonic=lambda: 0,
    )
    assert which_calls == ["podman"]
    assert absent["runtime"] == "ABSENT"
    assert absent["coverage"] == "NOT_APPLICABLE"
    assert absent["omissions"] == []
    assert absent["linux_coverage"] == "COMPLETE"
    assert all(
        entry["status"] == "NOT_APPLICABLE"
        for entry in absent["phases"].values()
    )
    assert absent_linux == absent_before

    found_linux = _make_linux(tmp_path, name="proc-default-found")
    found_before = copy.deepcopy(found_linux)
    found_calls = []

    def returns_path(name):
        found_calls.append(name)
        return "/usr/bin/podman"

    monkeypatch.setattr(podman_audit.shutil, "which", returns_path)
    runner = FakeRunner()
    runner.add_container(CID_A)
    found = collect_podman_observation(
        found_linux,
        runner=runner,
        executable_resolver=None,
        monotonic=lambda: 0,
    )
    assert found_calls == ["podman"]
    assert found["runtime"] == "AVAILABLE"
    assert found["coverage"] == "COMPLETE"
    assert runner.calls[0] == ("--version",)
    assert found_linux == found_before


@pytest.mark.parametrize(
    "failure",
    [PermissionError(SECRET), RuntimeError(SECRET)],
)
def test_default_lookup_failure_is_not_reported_as_absence(
    tmp_path, monkeypatch, failure
):
    linux = _make_linux(tmp_path)
    before = copy.deepcopy(linux)
    which_calls = []

    def failing_which(name):
        which_calls.append(name)
        raise failure

    monkeypatch.setattr(podman_audit.shutil, "which", failing_which)
    with pytest.raises(ValueError) as caught:
        collect_podman_observation(
            linux,
            runner=_NoCallRunner(),
            executable_resolver=None,
            monotonic=lambda: 0,
        )
    assert which_calls == ["podman"]
    assert str(caught.value) == "EXECUTABLE_RESOLVE_FAILED"
    assert SECRET not in str(caught.value)
    assert SECRET not in repr(caught.value)
    assert linux == before


@pytest.mark.parametrize(
    "malformed",
    [
        3,
        object(),
        "",
        "bad\0" + SECRET,
        Path("/usr/bin/podman"),
    ],
)
def test_default_lookup_malformed_result_is_not_absence(
    tmp_path, monkeypatch, malformed
):
    linux = _make_linux(tmp_path)
    before = copy.deepcopy(linux)
    which_calls = []

    def malformed_which(name):
        which_calls.append(name)
        return malformed

    monkeypatch.setattr(podman_audit.shutil, "which", malformed_which)
    with pytest.raises(ValueError) as caught:
        collect_podman_observation(
            linux,
            runner=_NoCallRunner(),
            executable_resolver=None,
            monotonic=lambda: 0,
        )
    assert which_calls == ["podman"]
    assert str(caught.value) == "EXECUTABLE_RESOLVE_FAILED"
    assert SECRET not in str(caught.value)
    assert linux == before


def test_executable_lookup_normalization_is_shared_and_sanitized(tmp_path):
    class EmptyPathLike:
        def __fspath__(self):
            return ""

    class BytesPathLike:
        def __fspath__(self):
            return b"/usr/bin/podman"

    class RaisingPathLike:
        def __fspath__(self):
            raise RuntimeError(SECRET)

    linux = _make_linux(tmp_path)
    before = copy.deepcopy(linux)
    bad_results = [
        "",
        EmptyPathLike(),
        BytesPathLike(),
        RaisingPathLike(),
        3,
        object(),
        "bad\0" + SECRET,
        b"/usr/bin/podman",
    ]
    for result in bad_results:
        with pytest.raises(ValueError) as caught:
            collect_podman_observation(
                linux,
                runner=_NoCallRunner(),
                executable_resolver=lambda name, value=result: value,
                monotonic=lambda: 0,
            )
        assert str(caught.value) == "EXECUTABLE_RESOLVE_FAILED"
        assert SECRET not in str(caught.value)
        assert SECRET not in repr(caught.value)
        assert linux == before

    original_which = podman_audit.shutil.which
    try:
        for malformed in ("", Path("/usr/bin/podman"), EmptyPathLike()):
            podman_audit.shutil.which = lambda name, value=malformed: value
            with pytest.raises(ValueError) as caught:
                collect_podman_observation(
                    linux, runner=_NoCallRunner(),
                    executable_resolver=None, monotonic=lambda: 0,
                )
            assert str(caught.value) == "EXECUTABLE_RESOLVE_FAILED"
            assert SECRET not in repr(caught.value)
    finally:
        podman_audit.shutil.which = original_which

    calls = []
    runner = FakeRunner()
    runner.add_container(CID_A)
    observation = collect_podman_observation(
        linux,
        runner=runner,
        executable_resolver=lambda name: (
            calls.append(name), Path("/usr/bin/podman")
        )[1],
        monotonic=lambda: 0,
    )
    assert calls == ["podman"]
    assert observation["runtime"] == "AVAILABLE"
    assert runner.calls[0] == ("--version",)
    assert linux == before


def test_explicit_resolver_is_invoked_once_with_selected_arity(tmp_path):
    linux = _make_linux(tmp_path)
    before = copy.deepcopy(linux)

    internal_calls = []

    def raises_internal_type_error(*args):
        internal_calls.append(args)
        if args:
            raise TypeError(SECRET)
        return None

    with pytest.raises(ValueError) as caught:
        collect_podman_observation(
            linux,
            runner=_NoCallRunner(),
            executable_resolver=raises_internal_type_error,
            monotonic=lambda: 0,
        )
    assert internal_calls == [("podman",)]
    assert str(caught.value) == "EXECUTABLE_RESOLVE_FAILED"
    assert SECRET not in repr(caught.value)
    assert linux == before

    one_calls = []

    def one_argument(name):
        one_calls.append(name)
        return None

    one_obs = collect_podman_observation(
        linux,
        runner=_NoCallRunner(),
        executable_resolver=one_argument,
        monotonic=lambda: 0,
    )
    assert one_calls == ["podman"]
    assert one_obs["runtime"] == "ABSENT"

    zero_calls = []

    def zero_arguments():
        zero_calls.append("called")
        return None

    zero_obs = collect_podman_observation(
        linux,
        runner=_NoCallRunner(),
        executable_resolver=zero_arguments,
        monotonic=lambda: 0,
    )
    assert zero_calls == ["called"]
    assert zero_obs["runtime"] == "ABSENT"
    assert linux == before


def test_explicit_resolver_unsupported_signature_fails_sanitized(tmp_path):
    linux = _make_linux(tmp_path)
    before = copy.deepcopy(linux)

    class BadSignature:
        def __call__(self, name):
            raise AssertionError("must not be invoked")

        @property
        def __signature__(self):
            raise ValueError(SECRET)

    with pytest.raises(ValueError) as caught:
        collect_podman_observation(
            linux,
            runner=_NoCallRunner(),
            executable_resolver=BadSignature(),
            monotonic=lambda: 0,
        )
    assert str(caught.value) == "EXECUTABLE_RESOLVE_FAILED"
    assert SECRET not in repr(caught.value)

    invoked = []

    class NeedsTwoArguments:
        def __call__(self, first, second):
            invoked.append((first, second))
            return None

    with pytest.raises(ValueError) as caught:
        collect_podman_observation(
            linux,
            runner=_NoCallRunner(),
            executable_resolver=NeedsTwoArguments(),
            monotonic=lambda: 0,
        )
    assert str(caught.value) == "EXECUTABLE_RESOLVE_FAILED"
    assert invoked == []
    assert linux == before


# ---------------------------------------------------------------------------
# T2: runtime/query failure taxonomy, bounds and continued phases
# ---------------------------------------------------------------------------


def test_t2_version_and_rootless_failures(tmp_path):
    linux = _make_linux(tmp_path)
    runner = FakeRunner()
    runner.add_container(CID_A)
    runner.version = b"podman version 4.8.0\n"
    obs = _collect(linux, runner)
    assert obs["runtime"] == "UNSUPPORTED"
    assert obs["coverage"] == "UNAVAILABLE"
    assert _omission_map(obs) == {"UNSUPPORTED_VERSION": 1}
    assert obs["containers"] == []
    assert runner.calls == [("--version",)]

    runner = FakeRunner()
    runner.add_container(CID_A)
    runner.rootless = b"false\n"
    obs = _collect(linux, runner)
    assert obs["runtime"] == "NON_ROOTLESS"
    assert obs["coverage"] == "UNAVAILABLE"
    assert _omission_map(obs) == {"NON_ROOTLESS": 1}
    assert "info" in " ".join(" ".join(call) for call in runner.calls)


def test_t2_launch_permission_timeout_and_output_limit_are_distinct(tmp_path):
    linux = _make_linux(tmp_path)
    cases = [
        (fixture_podman._PodmanError(SECRET), "FAILED", "COMMAND_LAUNCH_FAILED"),
        (fixture_podman._PodmanPermissionDenied(SECRET), "INACCESSIBLE", "COMMAND_PERMISSION_DENIED"),
        (PermissionError(SECRET), "INACCESSIBLE", "COMMAND_PERMISSION_DENIED"),
        (fixture_podman._PodmanTimeout(SECRET), "TRUNCATED", "COMMAND_TIMEOUT"),
        (fixture_podman._PodmanOutputLimit(SECRET), "TRUNCATED", "COMMAND_BYTE_LIMIT"),
        (RuntimeError(SECRET), "FAILED", "COMMAND_FAILED"),
    ]
    for error, runtime, code in cases:
        runner = FakeRunner()
        runner.add_container(CID_A)
        runner.failures[("--version",)] = error
        obs = _collect(linux, runner)
        assert obs["runtime"] == runtime
        assert obs["coverage"] == "UNAVAILABLE"
        assert _omission_map(obs) == {code: 1}
        assert SECRET not in json.dumps(obs) + repr(obs)
        assert runner.calls == [("--version",)]


def test_t2_nonzero_malformed_and_independent_phases_continue(tmp_path):
    linux = _make_linux(tmp_path)
    runner = FakeRunner()
    runner.add_container(CID_A)
    runner.ps_override = PodmanResult(1, b"", SECRET.encode())
    obs = _collect(linux, runner)
    assert obs["runtime"] == "FAILED"
    assert obs["coverage"] == "PARTIAL"
    assert obs["phases"]["containers"] == {
        "status": "FAILED", "reason_code": "COMMAND_NONZERO",
    }
    assert obs["phases"]["networks"]["status"] == "OK"
    assert obs["phases"]["volumes"]["status"] == "OK"
    assert len(obs["networks"]) == 1 and len(obs["volumes"]) == 1
    assert _omission_map(obs)["COMMAND_NONZERO"] == 1
    assert SECRET not in json.dumps(obs)

    runner = FakeRunner()
    runner.add_container(CID_A)
    runner.ps_override = b"{not-json"
    obs = _collect(linux, runner)
    assert obs["runtime"] == "FAILED"
    assert obs["coverage"] == "PARTIAL"
    assert _omission_map(obs)["MALFORMED_OUTPUT"] == 1
    assert len(obs["networks"]) == 1

    runner = FakeRunner()
    runner.add_container(CID_A)
    runner.network_override = {"not": "a-list"}
    obs = _collect(linux, runner)
    assert obs["phases"]["networks"]["reason_code"] == "MALFORMED_OUTPUT"
    assert obs["phases"]["volumes"]["status"] == "OK"
    assert obs["phases"]["containers"]["status"] == "OK"
    assert len(obs["containers"]) == 1


def test_t2_per_command_and_aggregate_byte_limits_exact_and_one_over(tmp_path):
    linux = _make_linux(tmp_path)
    runner = FakeRunner()
    runner.add_container(CID_A)
    runner.ps_override = json.dumps([_ps_entry(CID_A)]).encode() + b" " * 2000
    exact = len(runner.ps_override)
    obs = _collect(linux, runner, limits={"max_command_bytes": exact})
    assert obs["coverage"] == "COMPLETE"
    assert _omission_map(obs) == {}

    runner = FakeRunner()
    runner.add_container(CID_A)
    runner.ps_override = json.dumps([_ps_entry(CID_A)]).encode() + b" " * 2000
    obs = _collect(linux, runner, limits={"max_command_bytes": exact - 1})
    assert obs["phases"]["containers"]["status"] == "TRUNCATED"
    assert _omission_map(obs)["COMMAND_BYTE_LIMIT"] >= 1
    assert obs["coverage"] != "COMPLETE"

    runner = FakeRunner()
    runner.add_container(CID_A)
    runner.ps_override = json.dumps([_ps_entry(CID_A)]).encode()
    version_len = len(runner.version)
    info_len = len(runner.rootless)
    ps_len = len(runner.ps_override)
    runner.network_override = b"[]"
    obs = _collect(
        linux, runner, limits={"max_input_bytes": version_len + info_len + ps_len},
    )
    # Network and volume commands then cross the aggregate bound and stop.
    assert "AGGREGATE_BYTE_LIMIT" in _omission_map(obs)
    assert obs["phases"]["networks"]["status"] == "TRUNCATED"
    assert obs["phases"]["volumes"]["status"] == "SKIPPED"
    assert obs["coverage"] != "COMPLETE"


def test_t2_combined_stdout_stderr_command_byte_limit(tmp_path):
    linux = _make_linux(tmp_path)
    ps_command = ("ps", "--all", "--no-trunc", "--format", "json")
    stdout = json.dumps([_ps_entry(CID_A)]).encode() + b" " * 2000
    stderr = SECRET.encode()
    exact = len(stdout) + len(stderr)

    def make_runner(result):
        runner = FakeRunner()
        runner.add_container(CID_A)
        runner.networks = [{"id": NID_A, "name": "network-a"}]
        runner.volumes = [{"Name": "volume-a"}]
        runner.overrides[ps_command] = result
        return runner

    exact_obs = _collect(
        linux, make_runner(PodmanResult(0, stdout, stderr)),
        limits={"max_command_bytes": exact},
    )
    assert exact_obs["coverage"] == "COMPLETE"
    assert exact_obs["phases"]["containers"]["status"] == "OK"
    assert _omission_map(exact_obs) == {}
    assert SECRET not in json.dumps(exact_obs)

    over_limit = exact - 1
    assert len(stdout) <= over_limit
    assert len(stderr) <= over_limit
    over_obs = _collect(
        linux, make_runner(PodmanResult(0, stdout, stderr)),
        limits={"max_command_bytes": over_limit},
    )
    assert over_obs["phases"]["containers"] == {
        "status": "TRUNCATED", "reason_code": "COMMAND_BYTE_LIMIT",
    }
    assert over_obs["phases"]["version"]["status"] == "OK"
    assert over_obs["phases"]["info"]["status"] == "OK"
    assert _omission_map(over_obs)["COMMAND_BYTE_LIMIT"] >= 1
    assert "COMMAND_NONZERO" not in _omission_map(over_obs)
    assert "MALFORMED_OUTPUT" not in _omission_map(over_obs)
    assert SECRET not in json.dumps(over_obs) + repr(over_obs)

    bad_stdout = b"not-json" + b" " * 2000
    bad_exact = len(bad_stdout) + len(stderr)
    bad_limit = bad_exact - 1
    assert len(bad_stdout) <= bad_limit
    assert len(stderr) <= bad_limit
    bad_over = _collect(
        linux, make_runner(PodmanResult(7, bad_stdout, stderr)),
        limits={"max_command_bytes": bad_limit},
    )
    assert bad_over["phases"]["containers"] == {
        "status": "TRUNCATED", "reason_code": "COMMAND_BYTE_LIMIT",
    }
    assert bad_over["phases"]["version"]["status"] == "OK"
    assert bad_over["phases"]["info"]["status"] == "OK"
    assert "COMMAND_NONZERO" not in _omission_map(bad_over)
    assert "MALFORMED_OUTPUT" not in _omission_map(bad_over)
    assert SECRET not in json.dumps(bad_over) + repr(bad_over)

    class ShortRunner:
        def __init__(self, output):
            self.output = output

        def run(self, argv, *, deadline):
            return self.output

    limits10 = podman_audit._normalize_limits({"max_command_bytes": 10})
    exact_collector = podman_audit._Collector(
        linux, limits10, ShortRunner(PodmanResult(0, b"12345", b"67890")),
        "/usr/bin/podman", lambda: 0, 0,
    )
    exact_outcome = exact_collector._command(ps_command)
    assert exact_outcome.status == "OK"
    assert exact_outcome.stdout == b"12345"
    assert exact_collector.total_bytes == 10

    over_collector = podman_audit._Collector(
        linux, limits10, ShortRunner(PodmanResult(0, b"123456", b"abcdef")),
        "/usr/bin/podman", lambda: 0, 0,
    )
    over_outcome = over_collector._command(ps_command)
    assert over_outcome.status == "TRUNCATED"
    assert over_outcome.reason_code == "COMMAND_BYTE_LIMIT"
    assert over_collector.total_bytes == 0
    assert over_collector.omissions.as_list() == [
        {"reason_code": "COMMAND_BYTE_LIMIT", "count": 1}
    ]


def test_production_runner_receives_combined_command_limit(tmp_path, monkeypatch):
    created = {}

    class CapturingRunner:
        def __init__(self, **kwargs):
            created.update(kwargs)

        def run(self, argv, *, deadline):
            return PodmanResult(1, b"", b"")

    monkeypatch.setattr(podman_audit, "SubprocessPodmanRunner", CapturingRunner)
    linux = _make_linux(tmp_path)
    observation = collect_podman_observation(
        linux,
        limits={"max_command_bytes": 4096},
        executable_resolver=lambda name: "/usr/bin/podman",
        monotonic=lambda: 0,
    )
    assert created["executable"] == "/usr/bin/podman"
    assert created["max_output_bytes"] == 4096
    assert created["max_total_output_bytes"] == 4096
    assert callable(created["clock"])
    assert observation["runtime"] == "FAILED"


def test_t2_inspect_failures_retain_base_container_and_continue(tmp_path):
    linux = _make_linux(tmp_path)
    runner = FakeRunner()
    runner.add_container(CID_A)
    runner.add_container(CID_B)
    runner.inspect_override[CID_A] = PodmanResult(1, b"", SECRET.encode())
    runner.inspect_override[CID_B] = _inspect_entry(CID_B)
    obs = _collect(linux, runner)
    assert [record["id"] for record in obs["containers"]] == sorted([CID_A, CID_B])
    first = next(record for record in obs["containers"] if record["id"] == CID_A)
    assert first["relationships_complete"] is False
    assert first["pid"] is None
    assert obs["phases"]["container_inspect"]["status"] == "FAILED"
    assert obs["coverage"] == "PARTIAL"
    assert _omission_map(obs)["INSPECT_FAILED"] == 1
    assert SECRET not in json.dumps(obs)

    runner2 = FakeRunner()
    runner2.add_container(CID_A)
    runner2.inspect_override[CID_A] = [{"Id": CID_B}]
    obs2 = _collect(linux, runner2)
    assert _omission_map(obs2)["CONTRADICTORY_ID"] == 1
    assert obs2["phases"]["container_inspect"]["status"] == "PARTIAL"
    assert obs2["containers"][0]["relationships_complete"] is False

    runner3 = FakeRunner()
    runner3.add_container(CID_A)
    runner3.inspect_override[CID_A] = [{"Id": CID_A, "State": {"Running": True, "Pid": "bad"}}]
    # Missing network/mount fields also produce explicit incomplete evidence.
    obs3 = _collect(linux, runner3)
    assert obs3["containers"][0]["relationships_complete"] is False
    assert obs3["coverage"] == "PARTIAL"
    assert "INVALID_PID" in _omission_map(obs3)
    assert "MISSING_NETWORK_FIELDS" in _omission_map(obs3)
    assert "MISSING_MOUNT_FIELDS" in _omission_map(obs3)


def test_t2_exact_record_count_limits_and_overflow(tmp_path):
    linux = _make_linux(tmp_path)
    ids = [f"{index:064x}" for index in range(1, 4)]
    runner = FakeRunner()
    for identifier in ids:
        runner.add_container(identifier)
    obs = _collect(linux, runner, limits={"max_records": 2})
    assert len(obs["containers"]) == 2
    assert [record["id"] for record in obs["containers"]] == ids[:2]
    assert _omission_map(obs)["CONTAINER_RECORD_LIMIT"] == 1
    assert obs["cold" if False else "coverage"] == "PARTIAL"
    # Inspects are bounded to the retained container prefix only.
    inspect_calls = [c for c in runner.calls if c[:2] == ("container", "inspect")]
    assert len(inspect_calls) == 2
    assert all(c[-1] in ids[:2] for c in inspect_calls)

    runner = FakeRunner()
    for identifier in ids:
        runner.add_container(identifier)
    obs = _collect(linux, runner, limits={"max_records": 3})
    assert len(obs["containers"]) == 3
    assert "CONTAINER_RECORD_LIMIT" not in _omission_map(obs)


def test_t2_network_volume_list_overflow_and_malformed_records(tmp_path):
    linux = _make_linux(tmp_path)
    runner = FakeRunner()
    runner.add_container(CID_A)
    runner.networks = [
        {"id": f"{index + 10:064x}", "name": f"n{index}"} for index in range(3)
    ]
    runner.volumes = [{"Name": f"v{index}"} for index in range(3)]
    obs = _collect(linux, runner, limits={"max_records": 2})
    assert len(obs["networks"]) == 2 and len(obs["volumes"]) == 2
    assert _omission_map(obs)["NETWORK_RECORD_LIMIT"] == 1
    assert _omission_map(obs)["VOLUME_RECORD_LIMIT"] == 1

    runner = FakeRunner()
    runner.add_container(CID_A)
    runner.networks = [
        {"id": "bad", "name": "x"},
        {"id": NID_A, "name": "good"},
        {"id": NID_A, "name": "good"},
        {"id": NID_B, "name": "same"},
        {"id": NID_C, "name": "same"},
        "not-a-dict",
    ]
    runner.volumes = [{"Name": ""}, {"Name": "ok"}, {"Name": "ok"}, 5]
    obs = _collect(linux, runner)
    omissions = _omission_map(obs)
    assert "INVALID_ID" in omissions and "DUPLICATE_ID" in omissions
    assert "DUPLICATE_NETWORK_NAME" in omissions and "MALFORMED_RECORD" in omissions
    assert obs["coverage"] == "PARTIAL"


# ---------------------------------------------------------------------------
# T3: redaction and projection
# ---------------------------------------------------------------------------


def test_t3_secret_sentinel_never_appears_in_output_or_repr(tmp_path):
    linux = _make_linux(tmp_path)
    runner = FakeRunner()
    runner.stderr = SECRET.encode()
    runner.add_container(CID_A)
    runner.inspect_override[CID_A] = _inspect_entry(CID_A)
    observation = _collect(linux, runner)
    encoded = json.dumps(observation, sort_keys=True)
    assert SECRET not in encoded
    assert SECRET not in repr(observation)
    assert SECRET not in str(observation)
    container = observation["containers"][0]
    assert set(container) == {
        "id", "running", "pid", "conmon_pid", "publishes_ports",
        "networks", "volume_mounts", "relationships_complete",
    }
    assert container["id"] == CID_A
    assert "volume-a" not in encoded
    assert "network-a" not in encoded
    assert "12345" not in encoded
    assert "Config" not in encoded and "Labels" not in encoded
    # Raw runner failures also never leak exception text.
    runner.failures[("ps", "--all", "--no-trunc", "--format", "json")] = RuntimeError(SECRET)
    failed = _collect(linux, runner)
    assert SECRET not in json.dumps(failed) + repr(failed)


def test_t3_allowlisted_projection_drops_names_paths_ports_and_times(tmp_path):
    linux = _make_linux(tmp_path)
    runner = FakeRunner()
    runner.add_container(CID_A)
    obs = _collect(linux, runner)
    encoded = json.dumps(obs)
    for forbidden in (
        "SECRET", "Env", "Label", "Name", "Created", "Image", "Source",
        "Destination", "HostIp", "HostPort", "container_port",
    ):
        assert forbidden not in encoded
    # Opaque name digests are retained instead of raw names.
    expected_network = hashlib.sha256(b"network\0network-a").hexdigest()
    expected_volume = hashlib.sha256(b"volume\0volume-a").hexdigest()
    assert obs["networks"][0]["name_digest"] == expected_network
    assert obs["volumes"][0]["digest"] == expected_volume
    assert obs["containers"][0]["networks"][0]["name_digest"] == expected_network
    assert obs["containers"][0]["volume_mounts"][0]["digest"] == expected_volume


# ---------------------------------------------------------------------------
# T4: strong identities, candidate links and weak evidence
# ---------------------------------------------------------------------------


def test_t4_strong_ids_and_verified_process_links(tmp_path):
    linux = _make_linux(tmp_path)
    runner = FakeRunner()
    runner.add_container(CID_A)
    obs = _collect(linux, runner)
    assert obs["runtime"] == "AVAILABLE"
    assert obs["coverage"] == "COMPLETE"
    pid_links = [
        link for link in _links(obs, "RUNTIME_PID_CANDIDATE")
        if link["status"] == "LINKED"
    ]
    assert {link["relation"] for link in pid_links} == {"PID", "CONMON_PID"}
    for link in pid_links:
        assert link["container_id"] == CID_A
        assert link["target_key"] == (
            f"{link['target']['pid']}:{link['target']['boot_id']}:"
            f"{link['target']['start_ticks']}"
        )
    network_links = _links(obs, "NETWORK_MEMBERSHIP")
    assert network_links and all(link["status"] == "LINKED" for link in network_links)
    assert network_links[0]["target"] == NID_A
    volume_links = _links(obs, "VOLUME_MOUNT_WEAK")
    assert volume_links and volume_links[0]["weak"] is True
    assert volume_links[0]["target"] == obs["volumes"][0]["digest"]
    helper_links = _links(obs, "VERIFIED_PROCESS_RELATIONSHIP")
    assert any(link["status"] == "LINKED" for link in helper_links)
    assert any(link["relation"] == "HELPER" for link in helper_links)

    # A PID with no observed process yields only an explicit UNLINKED record.
    runner2 = FakeRunner()
    runner2.add_container(CID_A)
    runner2.inspect_override[CID_A] = _inspect_entry(CID_A, pid=777, conmon_pid=778)
    obs2 = _collect(linux, runner2)
    unlinked = [
        link for link in _links(obs2, "RUNTIME_PID_CANDIDATE")
        if link["status"] == "UNLINKED"
    ]
    assert len(unlinked) == 2
    assert obs2["containers"][0]["relationships_complete"] is False
    assert _omission_map(obs2)["PID_NOT_OBSERVED"] >= 2


def test_t4_pid_alone_does_not_create_owner_or_strong_identity(tmp_path):
    linux = _make_linux(tmp_path)
    runner_before = FakeRunner()
    runner_before.add_container(CID_A)
    runner_before.ps_override = []
    before = _collect(linux, runner_before)
    runner_after = FakeRunner()
    runner_after.add_container(CID_B)
    runner_after.inspect_override[CID_B] = _inspect_entry(
        CID_B, pid=11, conmon_pid=10
    )
    after = _collect(linux, runner_after)
    result = compare_podman_observations(before, after)
    assert "container:" + CID_B in result["newly_observed"]
    assert "container:" + CID_A not in result["pre_existing"]
    for forbidden in ("owner", "cleanup", "action", "retry", "delete"):
        assert forbidden not in json.dumps(result)


# ---------------------------------------------------------------------------
# T5: ambiguity, replacement, weak volume and incomplete evidence
# ---------------------------------------------------------------------------


def test_t5_pid_reuse_and_container_id_replacement_are_uncertain(tmp_path):
    linux_old = _make_linux(tmp_path / "old", name="proc-old")
    linux_new = _make_linux(
        tmp_path / "new",
        [{"pid": 11, "exe": "/usr/bin/rustfs", "ppid": 10, "start": "200"},
         {"pid": 10, "exe": "/usr/bin/conmon", "ppid": 0, "start": "190"}],
        name="proc-new",
    )
    runner_before = FakeRunner()
    runner_before.add_container(CID_A)
    before = _collect(linux_old, runner_before)
    runner_after = FakeRunner()
    runner_after.add_container(CID_A)
    after = _collect(linux_new, runner_after)
    result = compare_podman_observations(before, after)
    assert "container:" + CID_A in result["uncertain"]
    reasons = result["uncertain"]["container:" + CID_A]["reason_codes"]
    assert "PID_REUSED" in reasons
    assert result["confirmed_removed"] == {}

    # Change only the full container ID while preserving PID/identity.
    runner_replaced = FakeRunner()
    runner_replaced.add_container(CID_B)
    runner_replaced.networks = runner_before.networks
    runner_replaced.volumes = runner_before.volumes
    after_replaced = _collect(linux_old, runner_replaced)
    result2 = compare_podman_observations(before, after_replaced)
    assert "container:" + CID_A not in result2["confirmed_removed"]
    assert "container:" + CID_A in result2["uncertain"]
    assert "ID_REPLACED" in result2["uncertain"]["container:" + CID_A]["reason_codes"]
    assert "container:" + CID_B in result2["newly_observed"]


def test_t5_duplicate_and_contradictory_ids_never_confirm_removal(tmp_path):
    linux = _make_linux(tmp_path)
    runner_before = FakeRunner()
    runner_before.add_container(CID_A)
    before = _collect(linux, runner_before)

    runner_after = FakeRunner()
    runner_after.add_container(CID_A)
    runner_after.ps_override = [
        _ps_entry(CID_A), _ps_entry(CID_A), _ps_entry(CID_B),
    ]
    runner_after.inspect_override[CID_B] = _inspect_entry(CID_A)
    after = _collect(linux, runner_after)
    assert _omission_map(after)["DUPLICATE_ID"] == 1
    assert _omission_map(after)["CONTRADICTORY_ID"] == 1
    assert after["coverage"] == "PARTIAL"
    result = compare_podman_observations(before, after)
    assert result["confirmed_removed"] == {}
    assert "container:" + CID_A in result["uncertain"]


def test_t5_stale_network_id_and_same_name_volume_replacement_are_uncertain(tmp_path):
    linux = _make_linux(tmp_path)
    runner = FakeRunner()
    runner.add_container(CID_A)
    runner.inspect_override[CID_A] = _inspect_entry(
        CID_A, networks={"network-a": {"NetworkID": NID_B}}
    )
    runner.networks = [
        {"id": NID_A, "name": "network-a"},
    ]
    obs = _collect(linux, runner)
    stale = [
        link for link in _links(obs, "NETWORK_MEMBERSHIP")
        if link["status"] == "UNLINKED"
    ]
    assert stale and stale[0]["reason_code"] == "STALE_NETWORK_ID"
    assert obs["containers"][0]["relationships_complete"] is False
    assert obs["coverage"] == "PARTIAL"

    # Same-name volume replacement has the same weak digest and stays uncertain.
    runner_before = FakeRunner()
    runner_before.add_container(CID_A)
    runner_before.volumes = [{"Name": "volume-a"}]
    before = _collect(linux, runner_before)
    runner_after = FakeRunner()
    runner_after.add_container(CID_A)
    runner_after.volumes = [{"Name": "volume-a"}]
    after = _collect(linux, runner_after)
    result = compare_podman_observations(before, after)
    volume_key = "volume:" + hashlib.sha256(b"volume\0volume-a").hexdigest()
    assert volume_key in result["pre_existing"]
    assert volume_key in result["uncertain"]
    assert volume_key not in result["surviving"]
    assert volume_key not in result["confirmed_removed"]
    assert "WEAK_VOLUME_IDENTITY" in result["uncertain"][volume_key]["reason_codes"]


def test_t5_network_identity_contradictions_are_ambiguous_and_partial(tmp_path):
    linux = _make_linux(tmp_path)

    def collect_with(networks_list, inspect_networks, limits=None):
        runner = FakeRunner()
        runner.networks = networks_list
        runner.volumes = []
        runner.add_container(CID_A)
        runner.inspect_override[CID_A] = _inspect_entry(
            CID_A, networks=inspect_networks, mounts=[],
        )
        return _collect(linux, runner, limits=limits)

    matched = collect_with(
        [{"id": NID_A, "name": "network-a"}],
        {"network-a": {"NetworkID": NID_A}},
    )
    assert matched["coverage"] == "COMPLETE"
    assert matched["containers"][0]["relationships_complete"] is True
    matched_links = _links(matched, "NETWORK_MEMBERSHIP")
    assert len(matched_links) == 1
    assert matched_links[0]["status"] == "LINKED"
    assert matched_links[0]["target"] == NID_A
    assert matched["containers"][0]["networks"] == [{
        "network_id": NID_A,
        "name_digest": hashlib.sha256(b"network\0network-a").hexdigest(),
    }]

    name_form = collect_with(
        [{"id": NID_A, "name": "network-a"}],
        {"network-a": {"NetworkID": "network-a"}},
    )
    assert name_form["coverage"] == "COMPLETE"
    assert _links(name_form, "NETWORK_MEMBERSHIP")[0]["status"] == "LINKED"

    mismatch = collect_with(
        [{"id": NID_A, "name": "network-a"}],
        {"network-other": {"NetworkID": NID_A}},
    )
    assert mismatch["coverage"] == "PARTIAL"
    assert mismatch["runtime"] == "PARTIAL"
    assert _omission_map(mismatch) == {"NETWORK_CONTRADICTION": 1}
    container = mismatch["containers"][0]
    assert container["relationships_complete"] is False
    assert container["networks"] == [{
        "network_id": NID_A,
        "name_digest": hashlib.sha256(b"network\0network-other").hexdigest(),
    }]
    links = _links(mismatch, "NETWORK_MEMBERSHIP")
    assert len(links) == 1
    assert links[0]["status"] == "AMBIGUOUS"
    assert links[0]["reason_code"] == "NETWORK_CONTRADICTION"
    assert links[0]["target"] == NID_A
    assert "network-other" not in json.dumps(mismatch)

    cross = collect_with(
        [
            {"id": NID_A, "name": "network-a"},
            {"id": NID_B, "name": "network-b"},
        ],
        {"network-b": {"NetworkID": NID_A}},
    )
    assert _omission_map(cross) == {"NETWORK_CONTRADICTION": 1}
    assert all(
        link["status"] == "AMBIGUOUS"
        for link in _links(cross, "NETWORK_MEMBERSHIP")
    )
    assert cross["containers"][0]["relationships_complete"] is False
    assert cross["coverage"] == "PARTIAL"

    for inspect_name, network_id in (
        ("network-a", "network-b"),
        ("network-other", "network-unknown"),
    ):
        differing = collect_with(
            [
                {"id": NID_A, "name": "network-a"},
                {"id": NID_B, "name": "network-b"},
            ],
            {inspect_name: {"NetworkID": network_id}},
        )
        assert _omission_map(differing) == {"NETWORK_CONTRADICTION": 1}
        differing_links = _links(differing, "NETWORK_MEMBERSHIP")
        assert len(differing_links) == 1
        assert differing_links[0]["status"] == "AMBIGUOUS"
        assert differing_links[0]["reason_code"] == "NETWORK_CONTRADICTION"
        assert differing["containers"][0]["relationships_complete"] is False
        assert differing["coverage"] == "PARTIAL"

    stale = collect_with(
        [{"id": NID_A, "name": "network-a"}],
        {"network-a": {"NetworkID": NID_B}},
    )
    stale_links = _links(stale, "NETWORK_MEMBERSHIP")
    assert len(stale_links) == 1
    assert stale_links[0]["status"] == "UNLINKED"
    assert stale_links[0]["reason_code"] == "STALE_NETWORK_ID"
    assert stale["containers"][0]["relationships_complete"] is False
    assert stale["coverage"] == "PARTIAL"

    duplicate_names = collect_with(
        [
            {"id": NID_A, "name": "network-a"},
            {"id": NID_B, "name": "network-a"},
        ],
        {"network-a": {"NetworkID": NID_A}},
    )
    assert "DUPLICATE_NETWORK_NAME" in _omission_map(duplicate_names)
    assert duplicate_names["phases"]["networks"] == {
        "status": "PARTIAL", "reason_code": "DUPLICATE_NETWORK_NAME",
    }
    assert duplicate_names["networks"] == []
    assert all(
        link["status"] != "LINKED"
        for link in _links(duplicate_names, "NETWORK_MEMBERSHIP")
    )
    assert duplicate_names["containers"][0]["relationships_complete"] is False

    reordered = collect_with(
        [
            {"id": NID_B, "name": "network-b"},
            {"id": NID_A, "name": "network-a"},
        ],
        {"network-a": {"NetworkID": NID_A}},
    )
    assert reordered["coverage"] == "COMPLETE"
    assert _links(reordered, "NETWORK_MEMBERSHIP")[0]["target"] == NID_A

    over_limit = collect_with(
        [
            {"id": NID_B, "name": "network-b"},
            {"id": NID_A, "name": "network-a"},
        ],
        {"network-a": {"NetworkID": NID_A}},
        limits={"max_records": 1},
    )
    assert over_limit["phases"]["networks"] == {
        "status": "PARTIAL", "reason_code": "NETWORK_RECORD_LIMIT",
    }
    assert _omission_map(over_limit)["NETWORK_RECORD_LIMIT"] == 1
    assert [record["id"] for record in over_limit["networks"]] == [NID_A]
    assert _links(over_limit, "NETWORK_MEMBERSHIP")[0]["status"] == "LINKED"
    assert _links(over_limit, "NETWORK_MEMBERSHIP")[0]["target"] == NID_A


def test_t5_contradictory_network_evidence_never_confirms_removal(tmp_path):
    linux = _make_linux(tmp_path)
    before_runner = FakeRunner()
    before_runner.add_container(CID_A)
    before = _collect(linux, before_runner)
    assert before["coverage"] == "COMPLETE"

    after_runner = FakeRunner()
    after_runner.networks = [{"id": NID_B, "name": "network-b"}]
    after_runner.volumes = []
    after_runner.add_container(CID_B)
    after_runner.inspect_override[CID_B] = _inspect_entry(
        CID_B, pid=21, conmon_pid=20,
        networks={"network-other": {"NetworkID": NID_B}}, mounts=[],
    )
    after = _collect(linux, after_runner)
    assert "NETWORK_CONTRADICTION" in _omission_map(after)
    assert after["coverage"] == "PARTIAL"
    result = compare_podman_observations(before, after)
    assert result["confirmed_removed"] == {}
    assert "container:" + CID_A in result["uncertain"]
    assert "FINAL_INCOMPLETE" in result["uncertain"][
        "container:" + CID_A
    ]["reason_codes"]
    assert "network:" + NID_A in result["uncertain"]
    assert result["coverage"] != "COMPLETE"


def test_t5_multiple_monitor_candidates_and_incomplete_linux_links(tmp_path):
    # Two containers sharing the same candidate process key produce ambiguity.
    processes = [
        {"pid": 11, "exe": "/usr/bin/rustfs", "ppid": 10, "start": "100"},
        {"pid": 10, "exe": "/usr/bin/conmon", "ppid": 0, "start": "90"},
        {"pid": 20, "exe": "/usr/bin/rootlessport", "ppid": 10, "start": "95"},
    ]
    linux = _make_linux(tmp_path, processes)
    runner = FakeRunner()
    runner.add_container(CID_A)
    runner.add_container(CID_B)
    runner.inspect_override[CID_B] = _inspect_entry(
        CID_B, pid=11, conmon_pid=10
    )
    runner.networks = [
        {"id": NID_A, "name": "network-a"}, {"id": NID_B, "name": "network-b"},
    ]
    runner.inspect_override[CID_A] = _inspect_entry(
        CID_A, networks={"network-a": {"NetworkID": "network-a"}}
    )
    runner.inspect_override[CID_B] = _inspect_entry(
        CID_B, pid=11, conmon_pid=10,
        networks={"network-b": {"NetworkID": "network-b"}},
    )
    # Same candidate identity across two different containers creates multiple
    # candidates for the helper chain; also make one helper incomplete.
    obs = _collect(linux, runner)
    helper_links = _links(obs, "VERIFIED_PROCESS_RELATIONSHIP")
    assert any(link["status"] in ("AMBIGUOUS", "LINKED") for link in helper_links)

    # Incomplete Linux relationships produce explicit UNLINKED helper records.
    incomplete = _make_linux(
        tmp_path / "incomplete",
        [
            {"pid": 11, "exe": "/usr/bin/rustfs", "ppid": 10, "start": "100"},
            {"pid": 10, "exe": "/usr/bin/conmon", "ppid": 0, "start": "90"},
            {"pid": 20, "exe": "/usr/bin/rootlessport", "ppid": 999, "pgid": 20, "start": "95"},
        ],
        name="proc-incomplete",
    )
    assert incomplete["coverage"] == "PARTIAL"
    runner2 = FakeRunner()
    runner2.add_container(CID_A)
    obs2 = collect_podman_observation(
        incomplete, runner=runner2, executable_resolver=lambda name: "/usr/bin/podman",
        monotonic=lambda: 0,
    )
    unlinked_helpers = [
        link for link in _links(obs2, "VERIFIED_PROCESS_RELATIONSHIP")
        if link["status"] == "UNLINKED"
    ]
    assert unlinked_helpers
    assert _omission_map(obs2)["LINUX_RELATIONSHIPS_INCOMPLETE"] >= 1


def test_t5_incomplete_linux_coverage_survives_comparison(tmp_path):
    linux = _make_linux(tmp_path, partial=True)
    runner_before = FakeRunner()
    runner_before.add_container(CID_A)
    before = _collect(linux, runner_before)
    assert before["linux_coverage"] == "PARTIAL"
    runner_after = FakeRunner()
    runner_after.ps_override = []
    after = _collect(linux, runner_after)
    result = compare_podman_observations(before, after)
    assert result["confirmed_removed"] == {}
    key = "container:" + CID_A
    assert key in result["uncertain"]
    assert "LINUX_COVERAGE_INCOMPLETE" in result["uncertain"][key]["reason_codes"]


# ---------------------------------------------------------------------------
# T6: concurrent baselines and shared rootless store
# ---------------------------------------------------------------------------


def test_t6_two_concurrent_baselines_share_control_and_both_observe_new(tmp_path):
    linux = _make_linux(tmp_path)
    runner_before = FakeRunner()
    runner_before.add_container(CID_A)
    baseline = _collect(linux, runner_before)
    runner_after = FakeRunner()
    runner_after.add_container(CID_A)
    runner_after.add_container(CID_B)
    after = _collect(linux, runner_after)
    first = compare_podman_observations(baseline, after)
    second = compare_podman_observations(baseline, after)
    for result in (first, second):
        assert "container:" + CID_A in result["pre_existing"]
        assert "container:" + CID_A in result["surviving"]
        assert "container:" + CID_B in result["newly_observed"]
        assert result["confirmed_removed"] == {}
        assert "owner" not in json.dumps(result)
    assert first == second


# ---------------------------------------------------------------------------
# T7: confirmed removal and context completeness
# ---------------------------------------------------------------------------


def test_t7_exact_stable_id_removal_is_confirmed_only_when_complete_same_context(tmp_path):
    linux = _make_linux(tmp_path)
    runner_before = FakeRunner()
    runner_before.add_container(CID_A)
    runner_before.inspect_override[CID_A] = _inspect_entry(CID_A, mounts=[])
    runner_before.volumes = []
    before = _collect(linux, runner_before)
    assert before["coverage"] == "COMPLETE"

    runner_after = FakeRunner()
    runner_after.ps_override = []
    runner_after.networks = []
    runner_after.volumes = []
    after = _collect(linux, runner_after)
    assert after["coverage"] == "COMPLETE"
    result = compare_podman_observations(before, after)
    assert result["coverage"] == "COMPLETE"
    assert "container:" + CID_A in result["confirmed_removed"]
    assert "network:" + NID_A in result["confirmed_removed"]
    assert result["uncertain"] == {}

    # Incomplete final observation prevents confirmation.
    runner_incomplete = FakeRunner()
    runner_incomplete.ps_override = PodmanResult(1, b"", b"")
    runner_incomplete.volumes = []
    incomplete_after = _collect(linux, runner_incomplete)
    result_incomplete = compare_podman_observations(before, incomplete_after)
    assert result_incomplete["confirmed_removed"] == {}
    assert "container:" + CID_A in result_incomplete["uncertain"]
    assert "FINAL_INCOMPLETE" in result_incomplete["uncertain"]["container:" + CID_A]["reason_codes"]

    # Different runtime context prevents confirmation.
    runner_after2 = FakeRunner()
    runner_after2.ps_override = []
    runner_after2.networks = []
    runner_after2.volumes = []
    after_context = _collect(
        linux, runner_after2, resolver=lambda name: "/usr/local/bin/podman"
    )
    result_context = compare_podman_observations(before, after_context)
    assert result_context["confirmed_removed"] == {}
    assert "RUNTIME_CONTEXT_CHANGED" in result_context["uncertain"]["container:" + CID_A]["reason_codes"]

    # Changed boot ID is also uncertain.
    linux_b = _make_linux(tmp_path, boot_id=BOOT_B, name="proc-b")
    runner_after3 = FakeRunner()
    runner_after3.ps_override = []
    runner_after3.networks = []
    runner_after3.volumes = []
    after_boot = _collect(linux_b, runner_after3)
    result_boot = compare_podman_observations(before, after_boot)
    assert result_boot["confirmed_removed"] == {}
    assert "BOOT_ID_CHANGED" in result_boot["uncertain"]["container:" + CID_A]["reason_codes"]


def test_t7_volume_name_only_removal_is_always_uncertain(tmp_path):
    linux = _make_linux(tmp_path)
    runner_before = FakeRunner()
    runner_before.add_container(CID_A)
    before = _collect(linux, runner_before)
    runner_after = FakeRunner()
    runner_after.ps_override = []
    runner_after.networks = []
    runner_after.volumes = []
    after = _collect(linux, runner_after)
    result = compare_podman_observations(before, after)
    key = "volume:" + hashlib.sha256(b"volume\0volume-a").hexdigest()
    assert key in result["uncertain"]
    assert key not in result["confirmed_removed"]
    assert "WEAK_VOLUME_IDENTITY" in result["uncertain"][key]["reason_codes"]


def test_t7_network_replacement_by_same_name_digest_is_uncertain(tmp_path):
    linux = _make_linux(tmp_path)
    runner_before = FakeRunner()
    runner_before.add_container(CID_A)
    runner_before.inspect_override[CID_A] = _inspect_entry(CID_A, mounts=[])
    runner_before.volumes = []
    before = _collect(linux, runner_before)
    runner_after = FakeRunner()
    runner_after.add_container(CID_A)
    runner_after.volumes = []
    runner_after.networks = [{"id": NID_B, "name": "network-a"}]
    runner_after.inspect_override[CID_A] = _inspect_entry(
        CID_A, networks={"network-a": {"NetworkID": "network-a"}}, mounts=[]
    )
    after = _collect(linux, runner_after)
    result = compare_podman_observations(before, after)
    old = "network:" + NID_A
    assert old in result["uncertain"]
    assert "ID_REPLACED" in result["uncertain"][old]["reason_codes"]
    assert "network:" + NID_B in result["newly_observed"]


def test_t7_incomplete_baseline_makes_after_only_uncertain(tmp_path):
    linux = _make_linux(tmp_path)
    runner_before = FakeRunner()
    runner_before.ps_override = PodmanResult(1, b"", b"")
    before = _collect(linux, runner_before)
    runner_after = FakeRunner()
    runner_after.add_container(CID_A)
    after = _collect(linux, runner_after)
    result = compare_podman_observations(before, after)
    key = "container:" + CID_A
    assert key in result["newly_observed"]
    assert key in result["uncertain"]
    assert "BASELINE_INCOMPLETE" in result["uncertain"][key]["reason_codes"]


# ---------------------------------------------------------------------------
# T8: bounds, ordering, deterministic fitting and deadlines
# ---------------------------------------------------------------------------


def test_t8_empty_and_singleton_lists_order_and_limits(tmp_path):
    linux = _make_linux(tmp_path)
    runner = FakeRunner()
    runner.ps_override = []
    runner.network_override = []
    runner.volume_override = []
    empty = _collect(linux, runner)
    assert empty["containers"] == empty["networks"] == empty["volumes"] == []
    assert empty["coverage"] == "COMPLETE"
    singleton_runner = FakeRunner()
    singleton_runner.add_container(CID_A)
    singleton = _collect(linux, singleton_runner)
    assert [c["id"] for c in singleton["containers"]] == [CID_A]
    assert [n["id"] for n in singleton["networks"]] == [NID_A]


def test_t8_output_fitting_is_strict_bounded_and_deterministic(tmp_path):
    linux = _make_linux(tmp_path)
    ids = [f"{index:064x}" for index in range(1, 8)]
    runner = FakeRunner()
    for identifier in ids:
        runner.add_container(identifier)
    baseline = _collect(linux, runner)
    limit = len(_compact(baseline)) - 100
    limits = {"max_output_bytes": limit}
    first = _collect(linux, runner, limits=limits)
    second = _collect(linux, runner, limits=limits)
    assert len(_compact(first)) <= limit
    assert first == second
    assert first["coverage"] == "PARTIAL"
    assert _omission_map(first)["OUTPUT_BYTE_LIMIT"] >= 1
    assert [c["id"] for c in first["containers"]] == sorted(c["id"] for c in first["containers"])

    with pytest.raises(ValueError, match="OUTPUT_LIMIT_BELOW_ENVELOPE"):
        _collect(linux, runner, limits={"max_output_bytes": 1})


def test_t8_link_limit_and_helper_record_limit(tmp_path):
    processes = [
        {"pid": 100 + index, "exe": "/usr/bin/rootlessport", "ppid": 10, "start": "100"}
        for index in range(6)
    ] + [{"pid": 10, "exe": "/usr/bin/conmon", "ppid": 0, "start": "90"}]
    linux = _make_linux(tmp_path, processes)
    runner = FakeRunner()
    runner.add_container(CID_A)
    runner.inspect_override[CID_A] = _inspect_entry(CID_A, pid=100, conmon_pid=10)
    obs = _collect(linux, runner, limits={"max_records": 4, "max_links": 2})
    assert len(obs["helpers"]) == 4
    assert len(obs["links"]) <= 2
    omissions = _omission_map(obs)
    assert omissions["HELPER_RECORD_LIMIT"] == 3
    assert omissions["LINK_LIMIT"] >= 1


def test_t8_deadline_is_enforced_and_runner_receives_deadline(tmp_path):
    linux = _make_linux(tmp_path)
    runner = FakeRunner()
    runner.add_container(CID_A)
    clock = [0]

    def slow_clock():
        value = clock[0]
        clock[0] += 2_000_000_000
        return value

    obs = _collect(
        linux, runner, limits={"max_elapsed_ms": 2}, monotonic=slow_clock
    )
    assert obs["runtime"] in ("TRUNCATED", "FAILED")
    assert obs["coverage"] != "COMPLETE"
    assert "ELAPSED_LIMIT" in _omission_map(obs)

    runner_deadline = FakeRunner()
    runner_deadline.add_container(CID_A)
    obs_deadline = _collect(
        linux, runner_deadline, limits={"max_elapsed_ms": 2000},
        monotonic=lambda: 1_000_000_000,
    )
    assert obs_deadline["runtime"] == "AVAILABLE"
    assert runner_deadline.deadlines and runner_deadline.deadlines[0] == 3.0

    class SlowRunner(FakeRunner):
        def run(self, argv, *, deadline):
            raise fixture_podman._PodmanTimeout("slow")

    slow = SlowRunner()
    slow.add_container(CID_A)
    obs2 = _collect(linux, slow)
    assert obs2["runtime"] == "TRUNCATED"
    assert _omission_map(obs2)["COMMAND_TIMEOUT"] == 1


def test_t8_oversized_inspect_is_truncated_without_output_projection(tmp_path):
    linux = _make_linux(tmp_path)
    runner = FakeRunner()
    runner.add_container(CID_A)
    runner.inspect_override[CID_A] = "[" + "x" * 400 + "]"
    obs = _collect(linux, runner, limits={"max_command_bytes": 100})
    assert obs["phases"]["containers"]["status"] == "TRUNCATED"
    assert "COMMAND_BYTE_LIMIT" in _omission_map(obs)
    assert obs["coverage"] != "COMPLETE"


# ---------------------------------------------------------------------------
# T9: read-only command inventory and no filesystem mutation
# ---------------------------------------------------------------------------


def test_t9_only_read_only_argv_and_no_filesystem_or_fixture_mutation(tmp_path):
    linux = _make_linux(tmp_path)
    runner = FakeRunner()
    runner.add_container(CID_A)
    snapshot_dir = tmp_path / "observed"
    snapshot_dir.mkdir()
    (snapshot_dir / "keep").write_text("unchanged")
    before = {
        path.relative_to(snapshot_dir).as_posix(): (
            path.stat().st_mode, path.stat().st_size, path.read_bytes(),
        )
        for path in snapshot_dir.rglob("*")
    }
    obs = _collect(linux, runner)
    after = {
        path.relative_to(snapshot_dir).as_posix(): (
            path.stat().st_mode, path.stat().st_size, path.read_bytes(),
        )
        for path in snapshot_dir.rglob("*")
    }
    assert before == after
    assert obs["runtime"] == "AVAILABLE"
    allowed_prefixes = {
        ("--version",),
        ("info", "--format", "{{.Host.Security.Rootless}}"),
        ("ps", "--all", "--no-trunc", "--format", "json"),
        ("network", "ls", "--no-trunc", "--format", "json"),
        ("volume", "ls", "--format", "json"),
        ("container", "inspect", "--format", "json", CID_A),
    }
    assert set(runner.calls) == allowed_prefixes
    forbidden = ("stop", "rm", "create", "start", "kill", "restart", "run", "exec", "cp")
    for call in runner.calls:
        assert not any(token in forbidden for token in call), call
        assert "--sync" not in call


# ---------------------------------------------------------------------------
# Validation, limits and public API contracts
# ---------------------------------------------------------------------------


def test_limits_normalization_and_validation(tmp_path):
    linux = _make_linux(tmp_path)
    runner = FakeRunner()
    runner.add_container(CID_A)
    limits = PodmanAuditLimits(max_records_per_kind=4, max_aggregate_bytes=1024)
    assert limits.max_records == 4 and limits.max_input_bytes == 1024
    assert limits.max_records_per_kind == 4
    assert repr(limits).startswith("PodmanAuditLimits(")
    assert limits == PodmanAuditLimits(max_records=4, max_input_bytes=1024)
    assert DEFAULT_LIMITS.max_elapsed_ms == 15_000
    assert DEFAULT_LIMITS.max_records == 128
    assert DEFAULT_LIMITS.max_links == 512
    assert DEFAULT_LIMITS.max_input_bytes == 8 * 1024 * 1024
    assert DEFAULT_LIMITS.max_command_bytes == 1024 * 1024
    assert DEFAULT_LIMITS.max_output_bytes == 1024 * 1024
    mapping = {
        "max_elapsed_ms": 1000,
        "max_records_per_kind": 2,
        "max_links": 4,
        "max_aggregate_bytes": 1000,
        "max_command_bytes": 1000,
        "max_output_bytes": 100_000,
    }
    obs = _collect(linux, runner, limits=mapping)
    assert obs["limits"]["max_records"] == 2
    for invalid in (
        {"unknown": 1}, "", 5, {"max_elapsed_ms": 0},
        {"max_elapsed_ms": "1"}, {"max_elapsed_ms": 15_001},
        {"max_records": 129}, {"max_output_bytes": True},
        {"max_links": -1}, [], {"max_elapsed_ms": 1, "bad": 2},
    ):
        with pytest.raises(ValueError, match="INVALID_LIMIT"):
            _collect(linux, runner, limits=invalid)


def test_invalid_observations_and_comparison_inputs_raise_fixed_value_errors(tmp_path):
    linux = _make_linux(tmp_path)
    runner = FakeRunner()
    runner.add_container(CID_A)
    obs = _collect(linux, runner)

    def mutate(path, value):
        altered = copy.deepcopy(obs)
        target = altered
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = value
        return altered

    mutations = [
        mutate(("version",), 2),
        mutate(("visibility",), "PUBLIC"),
        mutate(("started_monotonic_ns",), -1),
        mutate(("ended_monotonic_ns",), -1),
        mutate(("linux_coverage",), "BOGUS"),
        mutate(("linux_boot_id",), "bad id"),
        mutate(("runtime",), "BOGUS"),
        mutate(("coverage",), "BOGUS"),
        mutate(("runtime_context_digest",), "short"),
        mutate(("limits",), {"bad": 1}),
        mutate(("omissions",), [{"reason_code": "NOPE", "count": 1}]),
        mutate(("omissions",), [{"reason_code": "ELAPSED_LIMIT", "count": 0}]),
        mutate(("phases",), {}),
        mutate(("phases",), {**obs["phases"], "version": {"status": "BAD", "reason_code": None}}),
        mutate(("containers",), [{"id": "bad"}]),
        mutate(("containers",), obs["containers"] * 2),
        mutate(("networks",), [{"id": NID_B, "name_digest": "0" * 64}, obs["networks"][0]]),
        mutate(("volumes",), [{"digest": "0" * 64, "weak": False}]),
        mutate(("helpers",), [{**obs["helpers"][0], "executable": "bash"}]),
        mutate(("links",), [{**obs["links"][0], "container_id": "9" * 64}]),
        mutate(("links",), [{**obs["links"][0], "status": "BOGUS"}]),
        mutate(("links",), [{**obs["links"][0], "target_kind": "process", "target": None}]),
        mutate(("coverage",), "COMPLETE") | {"omissions": [{"reason_code": "ELAPSED_LIMIT", "count": 1}]},
        mutate(("runtime",), "ABSENT"),
        copy.deepcopy(obs) | {"extra": 1},
    ]
    for altered in mutations:
        with pytest.raises(ValueError, match="INVALID_OBSERVATION"):
            compare_podman_observations(altered, obs)
    # Out-of-order observations are rejected before classification.
    late = copy.deepcopy(obs)
    late["started_monotonic_ns"] = 10
    late["ended_monotonic_ns"] = 20
    early = copy.deepcopy(obs)
    early["started_monotonic_ns"] = 0
    early["ended_monotonic_ns"] = 15
    with pytest.raises(ValueError, match="INVALID_OBSERVATION"):
        compare_podman_observations(late, early)


def test_invalid_clock_and_runner_result_shape(tmp_path):
    linux = _make_linux(tmp_path)
    runner = FakeRunner()
    runner.add_container(CID_A)
    for bad_clock in (lambda: -1, lambda: "x", lambda: (_ for _ in ()).throw(RuntimeError("boom"))):
        with pytest.raises(ValueError, match="INVALID_CLOCK_VALUE"):
            _collect(linux, runner, monotonic=bad_clock)
    with pytest.raises(ValueError, match="INVALID_CLOCK_VALUE"):
        _collect(linux, runner, monotonic="not-callable")

    class BadResultRunner(FakeRunner):
        def run(self, argv, *, deadline):
            return PodmanResult(0, "not-bytes", b"")  # type: ignore[arg-type]

    bad = BadResultRunner()
    bad.add_container(CID_A)
    obs = _collect(linux, bad)
    assert obs["runtime"] == "FAILED"
    assert _omission_map(obs)["COMMAND_FAILED"] == 1


def test_compare_reported_network_name_change_and_process_identity_change(tmp_path):
    linux_old = _make_linux(tmp_path / "old", name="old")
    linux_new = _make_linux(
        tmp_path / "new",
        [{"pid": 11, "exe": "/usr/bin/rustfs", "ppid": 10, "start": "200"},
         {"pid": 10, "exe": "/usr/bin/conmon", "ppid": 0, "start": "190"}],
        name="new",
    )
    runner_before = FakeRunner()
    runner_before.add_container(CID_A)
    before = _collect(linux_old, runner_before)
    # Same network ID but a different name digest is contradictory evidence.
    runner_after = FakeRunner()
    runner_after.add_container(CID_A)
    runner_after.networks = [{"id": NID_A, "name": "network-renamed"}]
    runner_after.inspect_override[CID_A] = _inspect_entry(
        CID_A, networks={"network-renamed": {"NetworkID": "network-renamed"}}
    )
    after = _collect(linux_new, runner_after)
    result = compare_podman_observations(before, after)
    assert "network:" + NID_A in result["surviving"]
    assert "network:" + NID_A in result["uncertain"]
    assert "NETWORK_NAME_CHANGED" in result["uncertain"]["network:" + NID_A]["reason_codes"]
    assert "container:" + CID_A in result["uncertain"]
    assert "PID_REUSED" in result["uncertain"]["container:" + CID_A]["reason_codes"]


def test_r14_fake_runner_hiding_service_fails_detection_assertion(tmp_path):
    processes = [
        {"pid": 11, "exe": "/usr/bin/rustfs", "ppid": 10, "start": "100"},
        {"pid": 10, "exe": "/usr/bin/conmon", "ppid": 0, "start": "90"},
        {"pid": 21, "exe": "/usr/bin/rustfs", "ppid": 20, "start": "120"},
        {"pid": 20, "exe": "/usr/bin/conmon", "ppid": 0, "start": "110"},
    ]
    linux = _make_linux(tmp_path, processes, name="r14-proc")
    runner_before = FakeRunner()
    runner_before.add_container(CID_A)
    before = _collect(linux, runner_before)
    runner_after = FakeRunner()
    runner_after.add_container(CID_A)
    runner_after.add_container(CID_B)
    runner_after.inspect_override[CID_B] = _inspect_entry(
        CID_B, pid=21, conmon_pid=20
    )
    after = _collect(linux, runner_after)
    comparison = assert_r14_podman_audit_detection(
        before,
        after,
        new_container_id=CID_B,
        control_container_id=CID_A,
        control_network_id=NID_A,
        control_volume_name="volume-a",
        new_network_id=NID_A,
        new_volume_name="volume-a",
        before_linux=linux,
        after_linux=linux,
    )
    assert "container:" + CID_B in comparison["newly_observed"]

    # Target negative control: the fake runner hides the new service from its
    # otherwise successful listing.  R14's independent detection assertion
    # must fail rather than accept a complete-looking empty result.
    hidden_runner = FakeRunner()
    hidden_runner.add_container(CID_A)
    hidden_after = _collect(linux, hidden_runner)
    with pytest.raises(AssertionError, match="not newly observed"):
        assert_r14_podman_audit_detection(
            before,
            hidden_after,
            new_container_id=CID_B,
            control_container_id=CID_A,
            control_network_id=NID_A,
            control_volume_name="volume-a",
            new_network_id=NID_A,
            new_volume_name="volume-a",
            before_linux=linux,
            after_linux=linux,
        )

    # Additional independent oracle failures are explicit and sanitized.
    empty_runner = FakeRunner()
    empty_runner.ps_override = []
    empty_before = _collect(linux, empty_runner)
    with pytest.raises(AssertionError, match="not pre-existing"):
        assert_r14_podman_audit_detection(
            empty_before,
            after,
            new_container_id=CID_B,
            control_container_id=CID_A,
            control_network_id=NID_A,
            control_volume_name="volume-a",
            new_network_id=NID_A,
            new_volume_name="volume-a",
            before_linux=linux,
            after_linux=linux,
        )
    incomplete = copy.deepcopy(after)
    incomplete["phases"]["volumes"] = {
        "status": "PARTIAL", "reason_code": "VOLUME_RECORD_LIMIT",
    }
    incomplete["runtime"] = "PARTIAL"
    incomplete["coverage"] = "PARTIAL"
    with pytest.raises(RuntimeError) as exc:
        assert_r14_podman_audit_detection(
            before,
            incomplete,
            new_container_id=CID_B,
            control_container_id=CID_A,
            control_network_id=NID_A,
            control_volume_name="volume-a",
            new_network_id=NID_A,
            new_volume_name="volume-a",
            before_linux=linux,
            after_linux=linux,
        )
    assert not isinstance(exc.value, fixture_lifecycle.FixtureLifecycleError)
    assert exc.value.r14_context == {
        "stage": "FINAL",
        "runtime": "PARTIAL",
        "coverage": "PARTIAL",
        "phase": "volumes",
        "phase_status": "PARTIAL",
        "reason_code": "VOLUME_RECORD_LIMIT",
        "target_code": "INCONCLUSIVE_OBSERVATION",
        "omissions": [],
    }

    # A container whose exposed PIDs are absent from the Linux observation has
    # explicit UNLINKED links; R14 accepts that without an ownership claim.
    unlinked_runner = FakeRunner()
    unlinked_runner.add_container(CID_A)
    unlinked_runner.add_container(CID_B)
    unlinked_runner.inspect_override[CID_B] = _inspect_entry(
        CID_B, pid=987, conmon_pid=988
    )
    unlinked_after = _collect(linux, unlinked_runner)
    unlinked_comparison = assert_r14_podman_audit_detection(
        before,
        unlinked_after,
        new_container_id=CID_B,
        control_container_id=CID_A,
        control_network_id=NID_A,
        control_volume_name="volume-a",
        new_network_id=NID_A,
        new_volume_name="volume-a",
        before_linux=linux,
        after_linux=linux,
    )
    assert "container:" + CID_B in unlinked_comparison["newly_observed"]
    for link in unlinked_after["links"]:
        if link["container_id"] == CID_B and link["relation"] in ("PID", "CONMON_PID"):
            assert link["status"] == "UNLINKED"
            assert link["target"] is None and link["target_key"] is None

    # A LINKED claim without a unique Linux record is rejected.
    unexpected = copy.deepcopy(after)
    for link in unexpected["links"]:
        if link["container_id"] == CID_B and link["relation"] == "PID":
            link["status"] = "LINKED"
            link["target"] = {
                "pid": 21, "boot_id": BOOT_A, "start_ticks": "999",
            }
            link["target_key"] = f"21:{BOOT_A}:999"
            link["reason_code"] = None
    unexpected["containers"] = sorted(
        unexpected["containers"], key=lambda record: record["id"],
    )
    unexpected["links"] = sorted(
        unexpected["links"], key=podman_audit._link_sort_key,
    )
    with pytest.raises(AssertionError, match="does not match"):
        assert_r14_podman_audit_detection(
            before, unexpected, new_container_id=CID_B,
            control_container_id=CID_A,
            control_network_id=NID_A,
            control_volume_name="volume-a",
            new_network_id=NID_A,
            new_volume_name="volume-a",
            before_linux=linux, after_linux=linux,
        )

    # The helper validates before/after through the public comparator, so an
    # ownership-shaped observation key is rejected as malformed evidence.
    owned = copy.deepcopy(after)
    owned["owner"] = "bad"
    with pytest.raises(ValueError, match="INVALID_OBSERVATION"):
        assert_r14_podman_audit_detection(
            before,
            owned,
            new_container_id=CID_B,
            control_container_id=CID_A,
            control_network_id=NID_A,
            control_volume_name="volume-a",
            new_network_id=NID_A,
            new_volume_name="volume-a",
        )


def test_r14_rejects_contradictory_target_network_membership_as_inconclusive(
    tmp_path,
):
    processes = [
        {"pid": 11, "exe": "/usr/bin/rustfs", "ppid": 10, "start": "100"},
        {"pid": 10, "exe": "/usr/bin/conmon", "ppid": 0, "start": "90"},
        {"pid": 21, "exe": "/usr/bin/rustfs", "ppid": 20, "start": "120"},
        {"pid": 20, "exe": "/usr/bin/conmon", "ppid": 0, "start": "110"},
    ]
    linux = _make_linux(tmp_path, processes, name="r14-contradiction")
    before_runner = FakeRunner()
    before_runner.networks = [
        {"id": NID_A, "name": "network-a"},
        {"id": NID_B, "name": "network-b"},
    ]
    before_runner.add_container(CID_A)
    before_runner.inspect_override[CID_A] = _inspect_entry(
        CID_A, networks={"network-a": {"NetworkID": NID_A}},
    )
    before = _collect(linux, before_runner)
    validate_r14_observation(
        before, stage="BASELINE",
        control_container_id=CID_A,
        control_network_id=NID_A,
        control_volume_name="volume-a",
        linux=linux,
    )

    after_runner = FakeRunner()
    after_runner.networks = [
        {"id": NID_A, "name": "network-a"},
        {"id": NID_B, "name": "network-b"},
    ]
    after_runner.add_container(CID_A)
    after_runner.inspect_override[CID_A] = _inspect_entry(
        CID_A, networks={"network-a": {"NetworkID": NID_A}},
    )
    after_runner.add_container(CID_B)
    after_runner.inspect_override[CID_B] = _inspect_entry(
        CID_B, pid=21, conmon_pid=20,
        networks={"network-other": {"NetworkID": NID_B}},
    )
    after = _collect(linux, after_runner)
    assert _omission_map(after) == {"NETWORK_CONTRADICTION": 1}
    assert after["coverage"] == "PARTIAL"
    service_links = [
        link for link in _links(after, "NETWORK_MEMBERSHIP")
        if link["container_id"] == CID_B
    ]
    assert len(service_links) == 1
    assert service_links[0]["status"] == "AMBIGUOUS"
    assert service_links[0]["reason_code"] == "NETWORK_CONTRADICTION"

    with pytest.raises(RuntimeError) as caught:
        assert_r14_podman_audit_detection(
            before, after,
            new_container_id=CID_B,
            control_container_id=CID_A,
            control_network_id=NID_A,
            control_volume_name="volume-a",
            new_network_id=NID_B,
            new_volume_name="volume-a",
            before_linux=linux,
            after_linux=linux,
        )
    assert not isinstance(caught.value, AssertionError)
    assert not isinstance(caught.value, fixture_lifecycle.FixtureLifecycleError)
    assert caught.value.args == ("R14_OBSERVATION_INCONCLUSIVE",)
    context = caught.value.r14_context
    assert context["stage"] == "FINAL"
    assert context["target_code"] == "INCONCLUSIVE_OBSERVATION"
    assert context["reason_code"] == "NETWORK_CONTRADICTION"
    assert context["omissions"] == [
        {"reason_code": "NETWORK_CONTRADICTION", "count": 1}
    ]


def test_r14_accepts_relationship_only_partial_and_rejects_bad_queries(tmp_path):
    processes = [
        {"pid": 11, "exe": "/usr/bin/rustfs", "ppid": 10, "start": "100"},
        {"pid": 10, "exe": "/usr/bin/conmon", "ppid": 0, "start": "90"},
        {"pid": 21, "exe": "/usr/bin/rustfs", "ppid": 20, "start": "120"},
        {"pid": 20, "exe": "/usr/bin/conmon", "ppid": 0, "start": "110"},
        {"pid": 30, "exe": "/usr/bin/rootlessport", "ppid": 999, "start": "95"},
    ]
    linux = _make_linux(tmp_path, processes, name="r14-partial")
    runner_before = FakeRunner()
    runner_before.add_container(CID_A)
    before = _collect(linux, runner_before)
    assert before["runtime"] == "PARTIAL"
    assert before["coverage"] == "PARTIAL"
    assert all(
        before["phases"][name]["status"] == "OK"
        for name in podman_audit._PHASE_NAMES
    )
    runner_after = FakeRunner()
    runner_after.add_container(CID_A)
    runner_after.add_container(CID_B)
    runner_after.inspect_override[CID_B] = _inspect_entry(
        CID_B, pid=21, conmon_pid=20
    )
    after = _collect(linux, runner_after)
    comparison = assert_r14_podman_audit_detection(
        before, after, new_container_id=CID_B,
        control_container_id=CID_A,
        control_network_id=NID_A,
        control_volume_name="volume-a",
        new_network_id=NID_A,
        new_volume_name="volume-a",
        before_linux=linux, after_linux=linux,
    )
    assert "container:" + CID_B in comparison["newly_observed"]
    assert comparison["coverage"] == "PARTIAL"

    # Failed query, list limit and output trimming are never admitted.
    for mutation, expected in (
        ({"phases": {"containers": {
            "status": "FAILED", "reason_code": "MALFORMED_OUTPUT",
        }}}, "MALFORMED_OUTPUT"),
        ({"phases": {"networks": {
            "status": "PARTIAL", "reason_code": "NETWORK_RECORD_LIMIT",
        }}}, "NETWORK_RECORD_LIMIT"),
    ):
        broken = copy.deepcopy(before)
        for name, entry in mutation["phases"].items():
            broken["phases"][name] = entry
        broken["runtime"] = "FAILED" if expected == "MALFORMED_OUTPUT" else "PARTIAL"
        broken["coverage"] = "PARTIAL"
        with pytest.raises(Exception) as caught:
            validate_r14_observation(
                broken, stage="BASELINE", control_container_id=CID_A,
                control_network_id=NID_A,
                control_volume_name="volume-a",
                linux=linux,
            )
        context = getattr(caught.value, "r14_context")
        assert context["reason_code"] == expected
        assert context["stage"] == "BASELINE"
    trimmed = copy.deepcopy(before)
    trimmed["omissions"] = [
        {"reason_code": "OUTPUT_BYTE_LIMIT", "count": 1},
    ]
    with pytest.raises(fixture_lifecycle.FixtureLifecycleError) as trimmed_exc:
        validate_r14_observation(
            trimmed, stage="BASELINE", control_container_id=CID_A,
            control_network_id=NID_A,
            control_volume_name="volume-a",
            linux=linux,
        )
    assert trimmed_exc.value.code == "FIXTURE_PROVIDER_UNAVAILABLE"
    assert trimmed_exc.value.r14_context["reason_code"] == "OUTPUT_BYTE_LIMIT"


def _set_path(value: dict, path: tuple, replacement) -> dict:
    altered = copy.deepcopy(value)
    target = altered
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = replacement
    return altered


def test_validator_rejects_malformed_fields_and_preserves_valid_input(tmp_path):
    linux = _make_linux(tmp_path)
    runner = FakeRunner()
    runner.add_container(CID_A)
    obs = _collect(linux, runner)
    assert podman_audit._validate_podman_observation(obs) is obs
    container = obs["containers"][0]
    link = next(
        item for item in obs["links"]
        if item["evidence"] == "RUNTIME_PID_CANDIDATE"
    )
    helper = obs["helpers"][0]
    network = obs["networks"][0]
    volume = obs["volumes"][0]
    mutations = [
        _set_path(obs, ("version",), True),
        _set_path(obs, ("visibility",), "PRIVATE "),
        _set_path(obs, ("started_monotonic_ns",), -1),
        _set_path(obs, ("ended_monotonic_ns",), -1),
        _set_path(obs, ("linux_coverage",), "BAD"),
        _set_path(obs, ("linux_boot_id",), None),
        _set_path(obs, ("linux_boot_id",), "bad id"),
        _set_path(obs, ("runtime",), "BAD"),
        _set_path(obs, ("coverage",), "BAD"),
        _set_path(obs, ("runtime_context_digest",), "bad"),
        _set_path(obs, ("limits",), {}),
        _set_path(obs, ("limits", "max_elapsed_ms"), 0),
        _set_path(obs, ("omissions",), "bad"),
        _set_path(obs, ("omissions",), [{"reason_code": "BAD", "count": 1}]),
        _set_path(obs, ("omissions",), [{"reason_code": "OTHER", "count": 0}]),
        _set_path(obs, ("omissions",), [
            {"reason_code": "OTHER", "count": 1},
            {"reason_code": "ELAPSED_LIMIT", "count": 1},
        ]),
        _set_path(obs, ("omissions",), [{"reason_code": "OTHER", "count": 10**400}]),
        _set_path(obs, ("phases",), []),
        _set_path(obs, ("phases", "version"), {}),
        _set_path(obs, ("phases", "version", "status"), "BAD"),
        _set_path(obs, ("phases", "version", "reason_code"), "BAD"),
        _set_path(obs, ("containers",), [container, container]),
        _set_path(obs, ("containers", 0), {**container, "id": "bad"}),
        _set_path(obs, ("containers", 0), {**container, "running": 1}),
        _set_path(obs, ("containers", 0), {**container, "pid": 0}),
        _set_path(obs, ("containers", 0), {**container, "pid": True}),
        _set_path(obs, ("containers", 0, "networks"), [{}]),
        _set_path(obs, ("containers", 0, "networks"), [
            {"network_id": "bad", "name_digest": "a" * 64}
        ]),
        _set_path(obs, ("containers", 0, "networks"), [
            {"network_id": None, "name_digest": "short"}
        ]),
        _set_path(obs, ("containers", 0, "networks"), [
            {"network_id": None, "name_digest": "b" * 64},
            {"network_id": None, "name_digest": "a" * 64},
        ]),
        _set_path(obs, ("containers", 0, "volume_mounts"), [{}]),
        _set_path(obs, ("containers", 0, "volume_mounts"), [
            {"digest": "a" * 64, "weak": False}
        ]),
        _set_path(obs, ("containers", 0, "volume_mounts"), [
            {"digest": "b" * 64, "weak": True},
            {"digest": "a" * 64, "weak": True},
        ]),
        _set_path(obs, ("containers", 0), {**container, "extra": 1}),
        _set_path(obs, ("networks",), "bad"),
        _set_path(obs, ("networks", 0), {**network, "id": "bad"}),
        _set_path(obs, ("networks", 0), {**network, "name_digest": "bad"}),
        _set_path(obs, ("networks",), [network, network]),
        _set_path(obs, ("volumes", 0), {**volume, "digest": "bad"}),
        _set_path(obs, ("volumes", 0), {**volume, "weak": False}),
        _set_path(obs, ("volumes",), [volume, volume]),
        _set_path(obs, ("helpers", 0), {**helper, "pid": 0}),
        _set_path(obs, ("helpers", 0), {**helper, "executable": "bash"}),
        _set_path(obs, ("helpers", 0), {**helper, "parent": {"pid": 1}}),
        _set_path(obs, ("helpers", 0), {**helper, "relationships_complete": 1}),
        _set_path(obs, ("helpers",), [helper, helper]),
        _set_path(obs, ("helpers",), "bad"),
        _set_path(obs, ("links",), "bad"),
        _set_path(obs, ("links",), [{**link, "container_id": "bad"}]),
        _set_path(obs, ("links",), [{**link, "container_id": "9" * 64}]),
        _set_path(obs, ("links",), [{**link, "relation": "BAD"}]),
        _set_path(obs, ("links",), [{**link, "target_kind": "BAD"}]),
        _set_path(obs, ("links",), [{**link, "evidence": "BAD"}]),
        _set_path(obs, ("links",), [{**link, "status": "BAD"}]),
        _set_path(obs, ("links",), [{**link, "weak": 1}]),
        _set_path(obs, ("links",), [{**link, "reason_code": "BAD"}]),
        _set_path(obs, ("links",), [{**link, "target": None}]),
        _set_path(obs, ("links",), [{**link, "target_key": "wrong"}]),
        _set_path(obs, ("links",), [{
            **link, "target_kind": "network", "target": "bad", "target_key": "bad"
        }]),
        _set_path(obs, ("links",), [{
            **link, "target_kind": "volume", "target": "bad", "target_key": "bad"
        }]),
        _set_path(obs, ("links",), [{**link, "via_key": ""}]),
        _set_path(obs, ("links",), [{**link, "container_id": CID_A, "extra": 1}]),
        _set_path(obs, ("coverage",), "COMPLETE") | {
            "runtime": "FAILED",
        },
        _set_path(obs, ("coverage",), "NOT_APPLICABLE") | {
            "runtime": "AVAILABLE",
        },
        _set_path(obs, ("runtime",), "ABSENT") | {
            "coverage": "COMPLETE",
        },
        copy.deepcopy(obs) | {"extra": 1},
    ]
    for altered in mutations:
        with pytest.raises(ValueError, match="INVALID_OBSERVATION"):
            podman_audit._validate_podman_observation(altered)


def test_collector_additional_failure_and_projection_branches(tmp_path):
    linux = _make_linux(tmp_path)
    # Info failure after a valid version.
    runner = FakeRunner()
    runner.add_container(CID_A)
    runner.overrides[("info", "--format", "{{.Host.Security.Rootless}}")] = PodmanResult(
        1, b"", b""
    )
    obs = _collect(linux, runner)
    assert obs["phases"]["info"]["status"] == "FAILED"
    assert obs["runtime"] == "FAILED"
    assert obs["coverage"] == "UNAVAILABLE"

    # All independent list phases fail: coverage is unavailable, not complete.
    runner = FakeRunner()
    runner.add_container(CID_A)
    for command in (
        ("ps", "--all", "--no-trunc", "--format", "json"),
        ("network", "ls", "--no-trunc", "--format", "json"),
        ("volume", "ls", "--format", "json"),
    ):
        runner.overrides[command] = PodmanResult(1, b"", b"")
    obs = _collect(linux, runner)
    assert obs["runtime"] == "FAILED"
    assert obs["coverage"] == "UNAVAILABLE"
    assert _omission_map(obs)["COMMAND_NONZERO"] == 3

    # Inspect permission, output bound, malformed shapes and invalid IDs.
    for error, expected_phase, expected_omission, expected_runtime in [
        (
            fixture_podman._PodmanPermissionDenied("x"),
            "INACCESSIBLE", "INSPECT_INACCESSIBLE", "INACCESSIBLE",
        ),
        (
            fixture_podman._PodmanOutputLimit("x"),
            "TRUNCATED", "INSPECT_TRUNCATED", "TRUNCATED",
        ),
        (
            b"{not-json", "FAILED", "INSPECT_MALFORMED", "FAILED",
        ),
        (
            [{"Id": "bad"}], "FAILED", "INVALID_ID", "FAILED",
        ),
        (
            [{"Id": CID_A}, {"Id": CID_B}], "FAILED", "INSPECT_MALFORMED", "FAILED",
        ),
    ]:
        runner = FakeRunner()
        runner.add_container(CID_A)
        if isinstance(error, bytes):
            runner.inspect_override[CID_A] = error
        elif isinstance(error, list):
            runner.inspect_override[CID_A] = error
        else:
            runner.failures[
                ("container", "inspect", "--format", "json", CID_A)
            ] = error
        obs = _collect(linux, runner)
        assert obs["phases"]["container_inspect"]["status"] == expected_phase
        assert expected_omission in _omission_map(obs)
        assert obs["runtime"] == expected_runtime
        assert obs["containers"][0]["relationships_complete"] is False

    # Non-dict State, missing PIDs, invalid PIDs and missing fields.
    for state, expected in [
        (None, "INVALID_CONTAINER_STATE"),
        ({"Running": True}, "MISSING_PID"),
        ({"Running": True, "Pid": 0, "ConmonPid": 0}, "MISSING_PID"),
        ({"Running": True, "Pid": -1, "ConmonPid": "bad"}, "INVALID_PID"),
        ({"Running": "yes", "Pid": 11, "ConmonPid": 10}, "INVALID_CONTAINER_STATE"),
    ]:
        runner = FakeRunner()
        runner.add_container(CID_A)
        entry = _inspect_entry(CID_A)
        entry["State"] = state
        runner.inspect_override[CID_A] = entry
        obs = _collect(linux, runner)
        assert expected in _omission_map(obs)
        assert obs["containers"][0]["relationships_complete"] is False

    # Malformed network memberships, contradictory resolution and malformed mounts.
    runner = FakeRunner()
    runner.add_container(CID_A)
    runner.networks = [
        {"id": NID_A, "name": "network-a"},
        {"id": NID_B, "name": "network-b"},
    ]
    runner.inspect_override[CID_A] = _inspect_entry(
        CID_A,
        networks={"network-b": {"NetworkID": NID_A}},
        mounts=[
            "bad",
            {"Type": 3, "Name": "volume-a"},
            {"Type": "bind", "Source": "/secret"},
            {"Type": "volume", "Name": ""},
        ],
    )
    obs = _collect(linux, runner)
    assert "NETWORK_CONTRADICTION" in _omission_map(obs)
    assert any(
        link["status"] == "AMBIGUOUS" and link["reason_code"] == "NETWORK_CONTRADICTION"
        for link in _links(obs, "NETWORK_MEMBERSHIP")
    )
    assert _omission_map(obs)["VOLUME_MOUNT_MALFORMED"] >= 3
    assert obs["containers"][0]["volume_mounts"] == []

    runner = FakeRunner()
    runner.add_container(CID_A)
    runner.networks = [
        {"id": NID_A, "name": "network-a"},
        {"id": NID_B, "name": "network-b"},
    ]
    runner.inspect_override[CID_A] = _inspect_entry(
        CID_A,
        networks={"network-a": {"NetworkID": "network-b"}},
    )
    obs = _collect(linux, runner)
    assert "NETWORK_CONTRADICTION" in _omission_map(obs)

    runner = FakeRunner()
    runner.add_container(CID_A)
    runner.inspect_override[CID_A] = _inspect_entry(
        CID_A,
        networks={
            "network-a": {"NetworkID": NID_A},
            "network-other": {"NetworkID": NID_A},
        },
    )
    obs = _collect(linux, runner)
    assert "NETWORK_CONTRADICTION" in _omission_map(obs)
    assert "DUPLICATE_ID" not in _omission_map(obs)
    assert obs["containers"][0]["relationships_complete"] is False
    assert obs["coverage"] == "PARTIAL"
    contradiction_links = [
        link for link in _links(obs, "NETWORK_MEMBERSHIP")
        if link["status"] == "AMBIGUOUS"
        and link["reason_code"] == "NETWORK_CONTRADICTION"
    ]
    assert len(contradiction_links) == 1

    # Missing NetworkID is malformed but key-name resolution still links.
    runner = FakeRunner()
    runner.add_container(CID_A)
    runner.inspect_override[CID_A] = _inspect_entry(
        CID_A, networks={"network-a": {}}
    )
    obs = _collect(linux, runner)
    assert "NETWORK_MEMBERSHIP_MALFORMED" in _omission_map(obs)
    assert any(
        link["status"] == "LINKED" for link in _links(obs, "NETWORK_MEMBERSHIP")
    )

    # Port publication facts are retained without port numbers.
    runner = FakeRunner()
    runner.add_container(CID_A)
    entry = _inspect_entry(CID_A)
    entry["NetworkSettings"]["Ports"] = {}
    entry["HostConfig"] = {"PortBindings": {"80/tcp": [{"HostPort": "123"}]}}
    runner.inspect_override[CID_A] = entry
    obs = _collect(linux, runner)
    assert obs["containers"][0]["publishes_ports"] is True
    assert "123" not in json.dumps(obs)

    # Malformed list entries are partial and never crash projection.
    runner = FakeRunner()
    runner.add_container(CID_A)
    runner.ps_override = ["bad", {"Id": "bad"}]
    runner.network_override = ["bad", {"id": "bad", "name": "x"}]
    runner.volume_override = ["bad", {"Name": ""}]
    obs = _collect(linux, runner)
    assert "MALFORMED_RECORD" in _omission_map(obs)
    assert "INVALID_ID" in _omission_map(obs)
    assert obs["coverage"] == "PARTIAL"


def test_collector_helper_ambiguity_clock_paths_and_runner_edge_shapes(tmp_path):
    processes = [
        {"pid": 11, "exe": "/usr/bin/rustfs", "ppid": 10, "start": "100", "pgid": 11},
        {"pid": 10, "exe": "/usr/bin/conmon", "ppid": 0, "start": "90", "pgid": 10},
        {"pid": 20, "exe": "/usr/bin/rootlessport", "ppid": 10, "start": "95", "pgid": 11},
    ]
    linux = _make_linux(tmp_path, processes)
    runner = FakeRunner()
    runner.add_container(CID_A)
    obs = _collect(linux, runner)
    ambiguous = [
        link for link in _links(obs, "VERIFIED_PROCESS_RELATIONSHIP")
        if link["status"] == "AMBIGUOUS"
    ]
    assert ambiguous
    assert _omission_map(obs)["PROCESS_RELATIONSHIP_AMBIGUOUS"] >= 1

    # Default resolver path, float monotonic clock and Path resolver.
    original_which = podman_audit.shutil.which
    podman_audit.shutil.which = lambda name: "/usr/bin/podman"
    try:
        obs_float = collect_podman_observation(
            linux,
            runner=runner,
            monotonic=lambda: 1.5,
        )
    finally:
        podman_audit.shutil.which = original_which
    assert obs_float["started_monotonic_ns"] == 1_500_000_000
    path_obs = _collect(
        _make_linux(tmp_path / "path-proc", name="proc-path"),
        FakeRunner(), resolver=lambda name: Path("/usr/bin/podman"),
    )
    assert path_obs["runtime"] == "AVAILABLE"
    for bad_resolver in (
        lambda name: 3,
        lambda name: "bad\0path",
        lambda name: Path("/x").__class__("bad\0path"),
    ):
        with pytest.raises(ValueError, match="EXECUTABLE_RESOLVE_FAILED"):
            _collect(linux, runner, resolver=bad_resolver)

    class MissingAttrsRunner:
        def run(self, argv, *, deadline):
            return object()

    obs_bad = collect_podman_observation(
        linux,
        runner=MissingAttrsRunner(),
        executable_resolver=lambda name: "/usr/bin/podman",
        monotonic=lambda: 0,
    )
    assert obs_bad["runtime"] == "FAILED"

    # Deadline crossing after a command returned but before accepting it.
    now = [0]

    def clock():
        return now[0]

    class AdvancingRunner(FakeRunner):
        def run(self, argv, *, deadline):
            result = super().run(argv, deadline=deadline)
            now[0] += 20_000_000_000
            return result

    advancing = AdvancingRunner()
    advancing.add_container(CID_A)
    obs_late = collect_podman_observation(
        linux,
        limits={"max_elapsed_ms": 10_000},
        runner=advancing,
        executable_resolver=lambda name: "/usr/bin/podman",
        monotonic=clock,
    )
    assert "ELAPSED_LIMIT" in _omission_map(obs_late)
    assert obs_late["coverage"] != "COMPLETE"


def test_output_fitting_edge_limits_and_comparison_coverage_states(tmp_path):
    linux = _make_linux(tmp_path)
    ids = [f"{index:064x}" for index in range(1, 6)]
    runner = FakeRunner()
    for identifier in ids:
        runner.add_container(identifier)
    baseline = _collect(linux, runner)
    baseline_size = len(_compact(baseline))
    for limit in (baseline_size - 1, baseline_size - 50, 1200, 900, 700):
        try:
            fitted = _collect(linux, runner, limits={"max_output_bytes": limit})
        except ValueError as exc:
            assert str(exc) == "OUTPUT_LIMIT_BELOW_ENVELOPE"
            continue
        assert len(_compact(fitted)) <= limit
        assert fitted["coverage"] in ("COMPLETE", "PARTIAL")

    # Absent comparison is NOT_APPLICABLE; failed query comparison is UNAVAILABLE.
    absent_runner = FakeRunner()
    absent = collect_podman_observation(
        linux, runner=absent_runner, executable_resolver=lambda name: None,
        monotonic=lambda: 0,
    )
    result_absent = compare_podman_observations(absent, absent)
    assert result_absent["coverage"] == "NOT_APPLICABLE"
    failed_runner = FakeRunner()
    failed_runner.add_container(CID_A)
    failed_runner.overrides[
        ("ps", "--all", "--no-trunc", "--format", "json")
    ] = PodmanResult(1, b"", b"")
    failed = _collect(linux, failed_runner)
    assert failed["coverage"] == "PARTIAL"
    result_failed = compare_podman_observations(failed, failed)
    assert result_failed["coverage"] == "PARTIAL"

    # Removed container with a different PID identity is uncertain for both
    # PID reuse and replacement signals.
    runner_before = FakeRunner()
    runner_before.add_container(CID_A)
    before = _collect(linux, runner_before)
    linux_other = _make_linux(
        tmp_path / "other",
        [{"pid": 11, "exe": "/usr/bin/rustfs", "ppid": 10, "start": "200"},
         {"pid": 10, "exe": "/usr/bin/conmon", "ppid": 0, "start": "190"}],
        name="proc-other",
    )
    runner_removed = FakeRunner()
    runner_removed.add_container(CID_B)
    runner_removed.inspect_override[CID_B] = _inspect_entry(
        CID_B, pid=11, conmon_pid=10
    )
    after_same_pid = _collect(linux_other, runner_removed)
    result = compare_podman_observations(before, after_same_pid)
    assert "container:" + CID_A in result["uncertain"]
    assert "PID_REUSED" in result["uncertain"]["container:" + CID_A]["reason_codes"]
    assert "ID_REPLACED" not in result["uncertain"]["container:" + CID_A]["reason_codes"]

    # Exact same process identity under a different container ID is a
    # replacement signal rather than stable-ID confirmation.
    runner_replaced = FakeRunner()
    runner_replaced.add_container(CID_B)
    runner_replaced.inspect_override[CID_B] = _inspect_entry(
        CID_B, pid=11, conmon_pid=10
    )
    after_replaced = _collect(linux, runner_replaced)
    result_replaced = compare_podman_observations(before, after_replaced)
    reasons = result_replaced["uncertain"]["container:" + CID_A]["reason_codes"]
    assert "ID_REPLACED" in reasons and "PID_REUSED" in reasons

    # Volume removal across different context/boot/incomplete Linux keeps all
    # explicit uncertainty reasons.
    runner_vol_before = FakeRunner()
    runner_vol_before.add_container(CID_A)
    vol_before = _collect(
        linux, runner_vol_before, resolver=lambda name: "/usr/bin/podman"
    )
    runner_vol_after = FakeRunner()
    runner_vol_after.ps_override = []
    runner_vol_after.networks = []
    runner_vol_after.volumes = []
    vol_after = _collect(
        _make_linux(
            tmp_path / "volume-boot", boot_id=BOOT_B, partial=True,
            name="proc-vb",
        ),
        runner_vol_after,
        resolver=lambda name: "/usr/local/bin/podman",
    )
    result_volume = compare_podman_observations(vol_before, vol_after)
    volume_key = "volume:" + hashlib.sha256(b"volume\0volume-a").hexdigest()
    reasons = result_volume["uncertain"][volume_key]["reason_codes"]
    assert "WEAK_VOLUME_IDENTITY" in reasons
    assert "RUNTIME_CONTEXT_CHANGED" in reasons
    assert "BOOT_ID_CHANGED" in reasons
    assert "LINUX_COVERAGE_INCOMPLETE" in reasons

    # Incomplete baseline after-only network/container uncertainty and network
    # removal failure reasons.
    runner_incomplete = FakeRunner()
    runner_incomplete.add_container(CID_A)
    runner_incomplete.overrides[
        ("ps", "--all", "--no-trunc", "--format", "json")
    ] = PodmanResult(1, b"", b"")
    incomplete_before = _collect(linux, runner_incomplete)
    result_incomplete = compare_podman_observations(incomplete_before, vol_before)
    assert "container:" + CID_A in result_incomplete["uncertain"]
    assert "BASELINE_INCOMPLETE" in result_incomplete["uncertain"]["container:" + CID_A]["reason_codes"]

def test_r14_rejects_duplicate_contradictory_and_stale_identity_evidence(tmp_path):
    processes = [
        {"pid": 11, "exe": "/usr/bin/rustfs", "ppid": 10, "start": "100"},
        {"pid": 10, "exe": "/usr/bin/conmon", "ppid": 0, "start": "90"},
        {"pid": 21, "exe": "/usr/bin/rustfs", "ppid": 20, "start": "120"},
        {"pid": 20, "exe": "/usr/bin/conmon", "ppid": 0, "start": "110"},
    ]
    linux = _make_linux(tmp_path, processes, name="r14-identities")
    runner = FakeRunner()
    runner.add_container(CID_A)
    runner.add_container(CID_B)
    runner.inspect_override[CID_B] = _inspect_entry(
        CID_B, pid=21, conmon_pid=20,
    )
    observation = _collect(linux, runner)
    duplicate = copy.deepcopy(observation)
    duplicate["containers"].append(copy.deepcopy(duplicate["containers"][0]))
    with pytest.raises(ValueError, match="INVALID_OBSERVATION") as dup:
        validate_r14_observation(
            duplicate, stage="FINAL", control_container_id=CID_A,
            control_network_id=NID_A,
            control_volume_name="volume-a",
            new_container_id=CID_B,
            new_network_id=NID_A,
            new_volume_name="volume-a",
            linux=linux,
        )
    assert dup.value.r14_context["target_code"] == "OBSERVATION_INVALID"

    stale = copy.deepcopy(observation)
    for link in stale["links"]:
        if link["container_id"] == CID_B and link["relation"] == "PID":
            link["container_id"] = "f" * 64
    stale["links"] = sorted(stale["links"], key=podman_audit._link_sort_key)
    with pytest.raises(ValueError, match="INVALID_OBSERVATION"):
        validate_r14_observation(
            stale, stage="FINAL", control_container_id=CID_A,
            control_network_id=NID_A,
            control_volume_name="volume-a",
            new_container_id=CID_B,
            new_network_id=NID_A,
            new_volume_name="volume-a",
            linux=linux,
        )



def _high_digest_volume_name(prefix: str) -> tuple[str, str]:
    index = 0
    while True:
        name = f"{prefix}-{index}"
        digest = hashlib.sha256(
            b"volume\0" + name.encode("utf-8")
        ).hexdigest()
        if digest > "e" * 64:
            return name, digest
        index += 1


def _unrelated_volume_records(
    count: int, below_digest: str,
) -> list[dict]:
    records: list[dict] = []
    index = 0
    while len(records) < count:
        name = f"unrelated-volume-{index}"
        digest = hashlib.sha256(
            b"volume\0" + name.encode("utf-8")
        ).hexdigest()
        if digest < below_digest:
            records.append({"Name": name})
        index += 1
    return records


def _busy_r14_fixture() -> dict:
    control_volume, control_digest = _high_digest_volume_name(
        "target-control-volume"
    )
    service_volume, service_digest = _high_digest_volume_name(
        "target-service-volume"
    )
    threshold = min(control_digest, service_digest)
    return {
        "control_volume": control_volume,
        "control_digest": control_digest,
        "service_volume": service_volume,
        "service_digest": service_digest,
        "unrelated_networks": [
            {"id": f"{index:064x}", "name": f"unrelated-network-{index}"}
            for index in range(1, 130)
        ],
        "unrelated_volumes": _unrelated_volume_records(129, threshold),
    }


def _busy_r14_runner(
    fixture: dict, *, include_service: bool, reverse: bool,
) -> FakeRunner:
    runner = FakeRunner()
    runner.networks = [
        *fixture["unrelated_networks"],
        {"id": NID_A, "name": "control-network"},
        {"id": NID_B, "name": "service-network"},
    ]
    runner.volumes = [
        *fixture["unrelated_volumes"],
        {"Name": fixture["control_volume"]},
        {"Name": fixture["service_volume"]},
    ]
    if reverse:
        runner.networks = list(reversed(runner.networks))
        runner.volumes = list(reversed(runner.volumes))
    runner.add_container(CID_A)
    runner.inspect_override[CID_A] = _inspect_entry(
        CID_A, pid=11, conmon_pid=10,
        networks={"control-network": {"NetworkID": NID_A}},
        mounts=[{"Type": "volume", "Name": fixture["control_volume"]}],
    )
    if include_service:
        runner.add_container(CID_B)
        runner.inspect_override[CID_B] = _inspect_entry(
            CID_B, pid=21, conmon_pid=20,
            networks={"service-network": {"NetworkID": NID_B}},
            mounts=[{"Type": "volume", "Name": fixture["service_volume"]}],
        )
    return runner


def test_t8_referenced_first_busy_lists_and_input_order_are_deterministic(
    tmp_path,
):
    processes = [
        {"pid": 11, "exe": "/usr/bin/rustfs", "ppid": 10, "start": "100"},
        {"pid": 10, "exe": "/usr/bin/conmon", "ppid": 0, "start": "90"},
        {"pid": 21, "exe": "/usr/bin/rustfs", "ppid": 20, "start": "120"},
        {"pid": 20, "exe": "/usr/bin/conmon", "ppid": 0, "start": "110"},
    ]
    linux = _make_linux(tmp_path, processes, name="busy-r14")
    fixture = _busy_r14_fixture()
    baseline = None
    for reverse in (False, True):
        runner = _busy_r14_runner(
            fixture, include_service=False, reverse=reverse,
        )
        observed = _collect(linux, runner)
        if baseline is None:
            baseline = observed
        else:
            assert observed == baseline
    assert baseline is not None
    assert baseline["runtime"] == "PARTIAL"
    assert baseline["coverage"] == "PARTIAL"
    assert baseline["phases"]["networks"] == {
        "status": "PARTIAL", "reason_code": "NETWORK_RECORD_LIMIT",
    }
    assert baseline["phases"]["volumes"] == {
        "status": "PARTIAL", "reason_code": "VOLUME_RECORD_LIMIT",
    }
    assert baseline["phases"]["containers"]["status"] == "OK"
    assert baseline["phases"]["container_inspect"]["status"] == "OK"
    omissions = _omission_map(baseline)
    assert omissions["NETWORK_RECORD_LIMIT"] == 3
    assert omissions["VOLUME_RECORD_LIMIT"] == 3
    assert NID_A in {record["id"] for record in baseline["networks"]}
    assert NID_B not in {record["id"] for record in baseline["networks"]}
    assert fixture["control_digest"] in {
        record["digest"] for record in baseline["volumes"]
    }
    assert fixture["service_digest"] not in {
        record["digest"] for record in baseline["volumes"]
    }
    control_links = [
        link for link in baseline["links"]
        if link["container_id"] == CID_A
    ]
    assert any(
        link["relation"] == "NETWORK"
        and link["status"] == "LINKED"
        and link["target"] == NID_A
        for link in control_links
    )
    assert any(
        link["relation"] == "VOLUME"
        and link["status"] == "LINKED"
        and link["target"] == fixture["control_digest"]
        for link in control_links
    )

    after = None
    for reverse in (False, True):
        runner = _busy_r14_runner(
            fixture, include_service=True, reverse=reverse,
        )
        observed = _collect(linux, runner)
        if after is None:
            after = observed
        else:
            assert observed == after
    assert after is not None
    assert after["runtime"] == "PARTIAL"
    assert after["coverage"] == "PARTIAL"
    omissions = _omission_map(after)
    assert omissions["NETWORK_RECORD_LIMIT"] == 3
    assert omissions["VOLUME_RECORD_LIMIT"] == 3
    assert {NID_A, NID_B} <= {
        record["id"] for record in after["networks"]
    }
    assert {
        fixture["control_digest"], fixture["service_digest"],
    } <= {record["digest"] for record in after["volumes"]}
    for container_id, network_id, volume_digest in (
        (CID_A, NID_A, fixture["control_digest"]),
        (CID_B, NID_B, fixture["service_digest"]),
    ):
        links = [
            link for link in after["links"]
            if link["container_id"] == container_id
        ]
        assert any(
            link["relation"] == "NETWORK"
            and link["status"] == "LINKED"
            and link["target"] == network_id
            for link in links
        )
        assert any(
            link["relation"] == "VOLUME"
            and link["status"] == "LINKED"
            and link["target"] == volume_digest
            for link in links
        )
    comparison = assert_r14_podman_audit_detection(
        baseline,
        after,
        new_container_id=CID_B,
        control_container_id=CID_A,
        control_network_id=NID_A,
        control_volume_name=fixture["control_volume"],
        new_network_id=NID_B,
        new_volume_name=fixture["service_volume"],
        before_linux=linux,
        after_linux=linux,
    )
    assert "container:" + CID_B in comparison["newly_observed"]
    assert "container:" + CID_A in comparison["pre_existing"]
    assert "container:" + CID_A in comparison["surviving"]
    assert comparison["coverage"] == "PARTIAL"
    assert comparison["confirmed_removed"] == {}


def test_t8_referenced_first_exact_and_over_limit_selection(tmp_path):
    linux = _make_linux(tmp_path)
    target_volume, target_digest = _high_digest_volume_name(
        "at-limit-target-volume"
    )
    unrelated_volumes = _unrelated_volume_records(128, target_digest)
    unrelated_networks = [
        {"id": f"{index:064x}", "name": f"unrelated-network-{index}"}
        for index in range(1, 129)
    ]

    def collect_case(extra: int, reverse: bool) -> dict:
        runner = FakeRunner()
        networks = [
            *unrelated_networks[:127 + extra],
            {"id": NID_A, "name": "target-network"},
        ]
        volumes = [
            *unrelated_volumes[:127 + extra],
            {"Name": target_volume},
        ]
        if reverse:
            networks = list(reversed(networks))
            volumes = list(reversed(volumes))
        runner.networks = networks
        runner.volumes = volumes
        runner.add_container(CID_A)
        runner.inspect_override[CID_A] = _inspect_entry(
            CID_A,
            networks={"target-network": {"NetworkID": NID_A}},
            mounts=[{"Type": "volume", "Name": target_volume}],
        )
        return _collect(linux, runner)

    exact = collect_case(0, False)
    assert exact == collect_case(0, True)
    assert exact["runtime"] == "AVAILABLE"
    assert exact["coverage"] == "COMPLETE"
    assert _omission_map(exact) == {}
    assert len(exact["networks"]) == 128
    assert len(exact["volumes"]) == 128
    assert NID_A in {record["id"] for record in exact["networks"]}
    assert target_digest in {
        record["digest"] for record in exact["volumes"]
    }
    validate_r14_observation(
        exact,
        stage="BASELINE",
        control_container_id=CID_A,
        control_network_id=NID_A,
        control_volume_name=target_volume,
        linux=linux,
    )

    over = collect_case(1, False)
    assert over == collect_case(1, True)
    assert over["runtime"] == "PARTIAL"
    assert over["coverage"] == "PARTIAL"
    omissions = _omission_map(over)
    assert omissions["NETWORK_RECORD_LIMIT"] == 1
    assert omissions["VOLUME_RECORD_LIMIT"] == 1
    assert len(over["networks"]) == 128
    assert len(over["volumes"]) == 128
    assert NID_A in {record["id"] for record in over["networks"]}
    assert target_digest in {
        record["digest"] for record in over["volumes"]
    }
    assert over["phases"]["networks"] == {
        "status": "PARTIAL", "reason_code": "NETWORK_RECORD_LIMIT",
    }
    assert over["phases"]["volumes"] == {
        "status": "PARTIAL", "reason_code": "VOLUME_RECORD_LIMIT",
    }
    validate_r14_observation(
        over,
        stage="BASELINE",
        control_container_id=CID_A,
        control_network_id=NID_A,
        control_volume_name=target_volume,
        linux=linux,
    )


def test_t8_referenced_entries_exceeding_cap_keep_bounded_prefix(tmp_path):
    linux = _make_linux(tmp_path)
    volume_names = ["cap-volume-a", "cap-volume-b", "cap-volume-c"]
    volumes = [{"Name": name} for name in volume_names]
    networks = [
        {"id": NID_A, "name": "cap-network-a"},
        {"id": NID_B, "name": "cap-network-b"},
        {"id": NID_C, "name": "cap-network-c"},
    ]

    def collect_case(reverse: bool) -> dict:
        runner = FakeRunner()
        runner.networks = list(reversed(networks)) if reverse else networks
        runner.volumes = list(reversed(volumes)) if reverse else volumes
        runner.add_container(CID_A)
        runner.inspect_override[CID_A] = _inspect_entry(
            CID_A,
            networks={
                "cap-network-a": {"NetworkID": NID_A},
                "cap-network-b": {"NetworkID": NID_B},
                "cap-network-c": {"NetworkID": NID_C},
            },
            mounts=[
                {"Type": "volume", "Name": name} for name in volume_names
            ],
        )
        return _collect(linux, runner, limits={"max_records": 2})

    observed = collect_case(False)
    assert observed == collect_case(True)
    expected_networks = sorted([NID_A, NID_B, NID_C])[:2]
    expected_volumes = sorted(
        hashlib.sha256(b"volume\0" + name.encode("utf-8")).hexdigest()
        for name in volume_names
    )[:2]
    assert [record["id"] for record in observed["networks"]] == expected_networks
    assert [record["digest"] for record in observed["volumes"]] == expected_volumes
    omissions = _omission_map(observed)
    assert omissions["NETWORK_RECORD_LIMIT"] == 1
    assert omissions["VOLUME_RECORD_LIMIT"] == 1
    assert "NETWORK_UNRESOLVED" in omissions or "STALE_NETWORK_ID" in omissions
    assert "VOLUME_NOT_LISTED" in omissions
    assert observed["phases"]["networks"] == {
        "status": "PARTIAL", "reason_code": "NETWORK_RECORD_LIMIT",
    }
    assert observed["phases"]["volumes"] == {
        "status": "PARTIAL", "reason_code": "VOLUME_RECORD_LIMIT",
    }
    assert observed["containers"][0]["relationships_complete"] is False
    assert observed["runtime"] == "PARTIAL"
    assert observed["coverage"] == "PARTIAL"


def test_r14_target_resource_and_link_loss_controls(tmp_path):
    processes = [
        {"pid": 11, "exe": "/usr/bin/rustfs", "ppid": 10, "start": "100"},
        {"pid": 10, "exe": "/usr/bin/conmon", "ppid": 0, "start": "90"},
        {"pid": 21, "exe": "/usr/bin/rustfs", "ppid": 20, "start": "120"},
        {"pid": 20, "exe": "/usr/bin/conmon", "ppid": 0, "start": "110"},
    ]
    linux = _make_linux(tmp_path, processes, name="r14-target-loss")
    control_volume = "control-volume"
    service_volume = "service-volume"
    service_digest = hashlib.sha256(
        b"volume\0" + service_volume.encode("utf-8")
    ).hexdigest()

    def make_runner(
        include_service: bool, *,
        extra_network: str | None = None,
        extra_volume: str | None = None,
    ) -> FakeRunner:
        runner = FakeRunner()
        runner.networks = [
            {"id": NID_A, "name": "control-network"},
            {"id": NID_B, "name": "service-network"},
        ]
        runner.volumes = [
            {"Name": control_volume},
            {"Name": service_volume},
        ]
        runner.add_container(CID_A)
        runner.inspect_override[CID_A] = _inspect_entry(
            CID_A, pid=11, conmon_pid=10,
            networks={"control-network": {"NetworkID": NID_A}},
            mounts=[{"Type": "volume", "Name": control_volume}],
        )
        if include_service:
            networks = {"service-network": {"NetworkID": NID_B}}
            mounts = [{"Type": "volume", "Name": service_volume}]
            if extra_network is not None:
                networks[extra_network] = {"NetworkID": extra_network}
            if extra_volume is not None:
                mounts.append({"Type": "volume", "Name": extra_volume})
            runner.add_container(CID_B)
            runner.inspect_override[CID_B] = _inspect_entry(
                CID_B, pid=21, conmon_pid=20,
                networks=networks, mounts=mounts,
            )
        return runner

    before = _collect(linux, make_runner(False))
    after = _collect(linux, make_runner(True))
    proof_args = {
        "control_network_id": NID_A,
        "control_volume_name": control_volume,
        "new_network_id": NID_B,
        "new_volume_name": service_volume,
    }
    assert_r14_podman_audit_detection(
        before, after,
        new_container_id=CID_B, control_container_id=CID_A,
        before_linux=linux, after_linux=linux,
        **proof_args,
    )

    def expect_assertion(observation: dict, code: str) -> None:
        with pytest.raises(AssertionError) as caught:
            assert_r14_podman_audit_detection(
                before, observation,
                new_container_id=CID_B, control_container_id=CID_A,
                before_linux=linux, after_linux=linux,
                **proof_args,
            )
        assert caught.value.r14_context["stage"] == "FINAL"
        assert caught.value.r14_context["target_code"] == code

    def expect_prerequisite(observation: dict, reason: str) -> None:
        with pytest.raises(fixture_lifecycle.FixtureLifecycleError) as caught:
            assert_r14_podman_audit_detection(
                before, observation,
                new_container_id=CID_B, control_container_id=CID_A,
                before_linux=linux, after_linux=linux,
                **proof_args,
            )
        assert caught.value.code == "FIXTURE_PROVIDER_UNAVAILABLE"
        context = caught.value.r14_context
        assert context["stage"] == "FINAL"
        assert context["reason_code"] == reason
        assert context["target_code"] == "PREREQUISITE_FAILED"

    missing_network = copy.deepcopy(after)
    missing_network["networks"] = [
        record for record in missing_network["networks"]
        if record["id"] != NID_B
    ]
    expect_assertion(missing_network, "NETWORK_TARGET_RECORD_MISSING")

    limited_network = copy.deepcopy(missing_network)
    limited_network["phases"]["networks"] = {
        "status": "PARTIAL", "reason_code": "NETWORK_RECORD_LIMIT",
    }
    limited_network["runtime"] = "PARTIAL"
    limited_network["coverage"] = "PARTIAL"
    limited_network["omissions"] = [
        {"reason_code": "NETWORK_RECORD_LIMIT", "count": 1},
    ]
    expect_prerequisite(limited_network, "NETWORK_RECORD_LIMIT")

    missing_volume = copy.deepcopy(after)
    missing_volume["volumes"] = [
        record for record in missing_volume["volumes"]
        if record["digest"] != service_digest
    ]
    expect_assertion(missing_volume, "VOLUME_TARGET_RECORD_MISSING")

    limited_volume = copy.deepcopy(missing_volume)
    limited_volume["phases"]["volumes"] = {
        "status": "PARTIAL", "reason_code": "VOLUME_RECORD_LIMIT",
    }
    limited_volume["runtime"] = "PARTIAL"
    limited_volume["coverage"] = "PARTIAL"
    limited_volume["omissions"] = [
        {"reason_code": "VOLUME_RECORD_LIMIT", "count": 1},
    ]
    expect_prerequisite(limited_volume, "VOLUME_RECORD_LIMIT")

    missing_membership = copy.deepcopy(after)
    service_record = next(
        record for record in missing_membership["containers"]
        if record["id"] == CID_B
    )
    service_record["networks"] = [
        entry for entry in service_record["networks"]
        if entry["network_id"] != NID_B
    ]
    expect_assertion(missing_membership, "NETWORK_TARGET_MEMBERSHIP_MISSING")

    missing_mount = copy.deepcopy(after)
    service_record = next(
        record for record in missing_mount["containers"]
        if record["id"] == CID_B
    )
    service_record["volume_mounts"] = [
        entry for entry in service_record["volume_mounts"]
        if entry["digest"] != service_digest
    ]
    expect_assertion(missing_mount, "VOLUME_TARGET_MOUNT_MISSING")

    missing_network_link = copy.deepcopy(after)
    missing_network_link["links"] = [
        link for link in missing_network_link["links"]
        if not (
            link["container_id"] == CID_B
            and link["relation"] == "NETWORK"
            and link["target"] == NID_B
        )
    ]
    expect_assertion(missing_network_link, "NETWORK_TARGET_LINK_MISSING")

    missing_volume_link = copy.deepcopy(after)
    missing_volume_link["links"] = [
        link for link in missing_volume_link["links"]
        if not (
            link["container_id"] == CID_B
            and link["relation"] == "VOLUME"
            and link["target"] == service_digest
        )
    ]
    expect_assertion(missing_volume_link, "VOLUME_TARGET_LINK_MISSING")

    extra_network = _collect(
        linux, make_runner(True, extra_network="mystery-network"),
    )
    expected_network_omissions = {
        entry["reason_code"] for entry in extra_network["omissions"]
    }
    assert "NETWORK_UNRESOLVED" in expected_network_omissions
    assert extra_network["phases"]["networks"]["status"] == "OK"
    expect_assertion(extra_network, "NETWORK_TARGET_UNRESOLVED")

    extra_volume = _collect(
        linux, make_runner(True, extra_volume="mystery-volume"),
    )
    expected_volume_omissions = {
        entry["reason_code"] for entry in extra_volume["omissions"]
    }
    assert "VOLUME_NOT_LISTED" in expected_volume_omissions
    assert extra_volume["phases"]["volumes"]["status"] == "OK"
    expect_assertion(extra_volume, "VOLUME_TARGET_UNRESOLVED")
