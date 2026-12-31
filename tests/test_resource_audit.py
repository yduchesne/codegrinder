"""Focused qualification for private Linux process observations and comparison."""
from __future__ import annotations

import ast
import copy
import hashlib
import inspect
import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from codegrinder import recovery, resource_audit
from codegrinder.resource_audit import (
    ProcessAuditLimits,
    ProcessAuditTarget,
    _Omissions,
    collect_linux_processes,
    compare_process_observations,
)

BOOT_A = "11111111-1111-4111-8111-111111111111"
BOOT_B = "22222222-2222-4222-8222-222222222222"
LOCAL_UID = os.geteuid()
UTC_TIME = datetime(2025, 1, 2, 3, 4, 5, 123456, tzinfo=UTC)

OBSERVATION_KEYS = {
    "version",
    "visibility",
    "boot_id",
    "started_utc",
    "ended_utc",
    "started_monotonic_ns",
    "ended_monotonic_ns",
    "limits",
    "coverage",
    "omissions",
    "targets",
    "processes",
}
COMPARISON_KEYS = {
    "version",
    "visibility",
    "coverage",
    "pre_existing",
    "surviving",
    "newly_observed",
    "confirmed_removed",
    "uncertain",
}
PROCESS_KEYS = {
    "pid",
    "boot_id",
    "start_ticks",
    "ppid",
    "pgid",
    "session_id",
    "executable",
    "parent",
    "group_leader",
    "relationships_complete",
    "target_references",
    "references_complete",
}


def _compact(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _compact_size(value: object) -> int:
    return len(_compact(value).encode("utf-8"))


def _target_digest(kind: str, path: Path | str) -> str:
    canonical = os.path.realpath(os.path.abspath(os.fspath(path)))
    return hashlib.sha256(
        kind.encode("ascii") + b"\0" + os.fsencode(canonical)
    ).hexdigest()


def _make_boot(root: Path, boot_id: str = BOOT_A) -> None:
    boot_dir = root / "sys" / "kernel" / "random"
    boot_dir.mkdir(parents=True, exist_ok=True)
    (boot_dir / "boot_id").write_text(boot_id + "\n")


def _stat_text(
    pid: int,
    *,
    comm: str = "python3.14",
    ppid: int = 0,
    pgid: int | None = None,
    session: int | None = None,
    start: str = "100",
) -> str:
    if pgid is None:
        pgid = pid
    if session is None:
        session = pid
    zeros = " ".join(["0"] * 15)
    return f"{pid} ({comm}) S {ppid} {pgid} {session} {zeros} {start}\n"


def _status_text(
    comm: str = "python3.14",
    *,
    uid: int = LOCAL_UID,
) -> str:
    return f"Name:\t{comm}\nUid:\t{uid}\t{uid}\t{uid}\t{uid}\n"


def _add_proc(
    root: Path,
    pid: int,
    *,
    start: str = "100",
    ppid: int = 0,
    pgid: int | None = None,
    session: int | None = None,
    comm: str = "python3.14",
    uid: int = LOCAL_UID,
    exe: str | None = "/usr/bin/python3.14",
    cwd: str | None = "/tmp/not-a-target",
    fds: tuple[object, ...] | list[object] | None = (),
    stat_text: str | None = None,
    status_text: str | None = None,
) -> Path:
    proc_dir = root / str(pid)
    proc_dir.mkdir(parents=True, exist_ok=True)
    if stat_text is not None:
        (proc_dir / "stat").write_text(stat_text)
    else:
        (proc_dir / "stat").write_text(
            _stat_text(
                pid,
                comm=comm,
                ppid=ppid,
                pgid=pgid,
                session=session,
                start=start,
            )
        )
    if status_text is not None:
        (proc_dir / "status").write_text(status_text)
    else:
        (proc_dir / "status").write_text(_status_text(comm, uid=uid))
    if exe is not None:
        os.symlink(exe, proc_dir / "exe")
    if cwd is not None:
        os.symlink(cwd, proc_dir / "cwd")
    if fds is not None:
        fd_dir = proc_dir / "fd"
        fd_dir.mkdir()
        for index, entry in enumerate(fds):
            if isinstance(entry, tuple):
                name, target = entry
            else:
                name, target = str(index), entry
            os.symlink(str(target), fd_dir / str(name))
    return proc_dir


def _constant_clock(value):
    def clock():
        return value

    return clock


def _collect(
    root: Path,
    targets: object = (),
    *,
    limits: object = None,
    monotonic: int = 0,
    utc_moment: datetime = UTC_TIME,
    monotonic_ns=None,
    utc_now=None,
):
    clock_monotonic = monotonic_ns
    if clock_monotonic is None:
        clock_monotonic = _constant_clock(monotonic)
    clock_utc = utc_now
    if clock_utc is None:
        clock_utc = _constant_clock(utc_moment)
    return collect_linux_processes(
        targets,
        limits,
        proc_root=root,
        monotonic_ns=clock_monotonic,
        utc_now=clock_utc,
    )


def _omission_map(observation: dict) -> dict[str, int]:
    return {
        entry["reason_code"]: entry["count"]
        for entry in observation["omissions"]
    }


def _identity_key(record: dict) -> str:
    return f"{record['pid']}:{record['boot_id']}:{record['start_ticks']}"


def _full_process_tree(root: Path, pids: list[int], boot_id: str = BOOT_A) -> None:
    _make_boot(root, boot_id)
    for pid in pids:
        _add_proc(root, pid, start=str(100 + pid))


# ---------------------------------------------------------------------------
# T1: deterministic schema, ordering, local-account filtering and target refs
# ---------------------------------------------------------------------------


def test_t1_empty_single_and_multiple_local_processes_schema_and_order(tmp_path):
    root = tmp_path / "proc"
    _make_boot(root)
    empty = _collect(root)
    assert set(empty) == OBSERVATION_KEYS
    assert empty["version"] == 1
    assert empty["visibility"] == "PRIVATE"
    assert empty["boot_id"] == BOOT_A
    assert empty["started_utc"] == "2025-01-02T03:04:05.123456Z"
    assert empty["ended_utc"] == "2025-01-02T03:04:05.123456Z"
    assert empty["started_monotonic_ns"] == 0
    assert empty["ended_monotonic_ns"] == 0
    assert empty["coverage"] == "COMPLETE"
    assert empty["omissions"] == []
    assert empty["targets"] == []
    assert empty["processes"] == []
    assert empty["limits"] == {
        "max_elapsed_ms": 2000,
        "max_pids": 16384,
        "max_records": 4096,
        "max_input_bytes": 8 * 1024 * 1024,
        "max_output_bytes": 1024 * 1024,
        "max_fd_links_per_process": 64,
    }

    worktree = tmp_path / "worktree"
    check_dir = tmp_path / "check"
    worktree.mkdir()
    check_dir.mkdir()
    _add_proc(
        root,
        30,
        ppid=0,
        pgid=30,
        start="300",
        cwd=str(worktree),
        fds=(str(worktree),),
    )
    _add_proc(
        root,
        10,
        ppid=30,
        pgid=30,
        session=30,
        start="100",
        comm="bash",
        exe="/usr/bin/bash",
        cwd=str(check_dir),
        fds=(),
    )
    _add_proc(root, 20, uid=LOCAL_UID + 1, start="200")
    targets = [
        ProcessAuditTarget("WORKTREE", str(worktree)),
        ("CHECK_DIR", str(check_dir)),
        {"kind": "WORKTREE", "path": str(worktree)},
    ]
    observation = _collect(root, targets)

    assert observation["coverage"] == "COMPLETE"
    assert observation["omissions"] == []
    assert [record["pid"] for record in observation["processes"]] == [10, 30]
    assert all(set(record) == PROCESS_KEYS for record in observation["processes"])
    assert [target["kind"] for target in observation["targets"]] == ["CHECK_DIR", "WORKTREE"]
    worktree_id = _target_digest("WORKTREE", worktree)
    check_id = _target_digest("CHECK_DIR", check_dir)
    assert observation["targets"] == [
        {"kind": "CHECK_DIR", "digest": check_id},
        {"kind": "WORKTREE", "digest": worktree_id},
    ]
    by_pid = {record["pid"]: record for record in observation["processes"]}
    child = by_pid[10]
    assert child["boot_id"] == BOOT_A
    assert child["start_ticks"] == "100"
    assert child["ppid"] == 30
    assert child["pgid"] == 30
    assert child["session_id"] == 30
    assert child["executable"] == "bash"
    assert child["parent"] == {"pid": 30, "boot_id": BOOT_A, "start_ticks": "300"}
    assert child["group_leader"] == {"pid": 30, "boot_id": BOOT_A, "start_ticks": "300"}
    assert child["relationships_complete"] is True
    assert child["references_complete"] is True
    assert child["target_references"] == [
        {"target_id": check_id, "evidence": ["CWD"]}
    ]
    parent = by_pid[30]
    assert parent["executable"] == "python3.14"
    assert parent["parent"] is None
    assert parent["group_leader"] == {"pid": 30, "boot_id": BOOT_A, "start_ticks": "300"}
    assert parent["target_references"] == [
        {"target_id": worktree_id, "evidence": ["CWD", "FD"]}
    ]
    serialized = _compact(observation)
    assert str(worktree) not in serialized
    assert str(check_dir) not in serialized
    assert "20" not in {record["pid"] for record in observation["processes"]}


# ---------------------------------------------------------------------------
# T2: every budget, exact/one-over boundaries and early input validation
# ---------------------------------------------------------------------------


def _complete_root(tmp_path: Path, count: int = 1) -> tuple[Path, Path]:
    root = tmp_path / "proc"
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    _make_boot(root)
    for index in range(count):
        _add_proc(
            root,
            100 + index,
            start=str(100 + index),
            cwd=str(worktree),
        )
    return root, worktree


def test_t2_elapsed_limit_exact_and_one_over(tmp_path):
    root, _ = _complete_root(tmp_path)
    limit_ns = 1_000_000

    class Clock:
        def __init__(self, after: int) -> None:
            self.calls = 0
            self.after = after

        def __call__(self) -> int:
            self.calls += 1
            return 0 if self.calls == 1 else self.after

    exact = _collect(
        root,
        limits={"max_elapsed_ms": 1},
        monotonic_ns=Clock(limit_ns),
    )
    assert exact["coverage"] == "COMPLETE"
    assert len(exact["processes"]) == 1

    over = _collect(
        root,
        limits={"max_elapsed_ms": 1},
        monotonic_ns=Clock(limit_ns + 1),
    )
    assert over["coverage"] == "UNAVAILABLE"
    assert over["boot_id"] is None
    assert over["processes"] == []
    assert _omission_map(over) == {"ELAPSED_LIMIT": 1}
    assert len(_compact(over).encode()) <= over["limits"]["max_output_bytes"]


@pytest.mark.parametrize(
    ("order", "sample"),
    [
        (["101", "100", "102"], [100, 101]),
        (["102", "101", "100"], [101, 102]),
    ],
)
def test_t2_pid_and_record_limit_boundaries(tmp_path, monkeypatch, order, sample):
    root, _ = _complete_root(tmp_path, count=3)
    # The collector sorts only admitted PIDs. Control the root stream so the
    # overflow entry is independent of the filesystem's directory order.
    real_scandir = os.scandir

    def scan(path="."):
        if os.fspath(path) == str(root):
            return _FakeScandir(["sys", *order])
        return real_scandir(path)

    monkeypatch.setattr(resource_audit.os, "scandir", scan)
    exact_pids = _collect(root, limits={"max_pids": 3})
    assert exact_pids["coverage"] == "COMPLETE"
    assert [record["pid"] for record in exact_pids["processes"]] == [100, 101, 102]

    over_pids = _collect(root, limits={"max_pids": 2})
    assert over_pids["coverage"] == "PARTIAL"
    assert [record["pid"] for record in over_pids["processes"]] == sample
    assert _omission_map(over_pids)["PID_LIMIT"] == 1

    exact_records = _collect(root, limits={"max_records": 3})
    assert exact_records["coverage"] == "COMPLETE"
    assert len(exact_records["processes"]) == 3

    over_records = _collect(root, limits={"max_records": 1})
    assert over_records["coverage"] == "PARTIAL"
    assert [record["pid"] for record in over_records["processes"]] == [100]
    assert _omission_map(over_records)["RECORD_LIMIT"] == 1


def test_t2_input_byte_limit_exact_and_one_over(tmp_path, monkeypatch):
    root, worktree = _complete_root(tmp_path)
    total = 0
    real_read = os.read
    real_readlink = os.readlink

    def counting_read(fd: int, size: int) -> bytes:
        nonlocal total
        data = real_read(fd, size)
        total += len(data)
        return data

    def counting_readlink(path, *args, **kwargs):
        nonlocal total
        target = real_readlink(path, *args, **kwargs)
        total += len(os.fsencode(target))
        return target

    with monkeypatch.context() as context:
        context.setattr(resource_audit.os, "read", counting_read)
        context.setattr(resource_audit.os, "readlink", counting_readlink)
        baseline = _collect(root, [("WORKTREE", worktree)])
    assert baseline["coverage"] == "COMPLETE"
    assert total > 0

    exact = _collect(
        root,
        [("WORKTREE", worktree)],
        limits={"max_input_bytes": total},
    )
    assert exact["coverage"] == "COMPLETE"
    assert _omission_map(exact) == {}

    over = _collect(
        root,
        [("WORKTREE", worktree)],
        limits={"max_input_bytes": total - 1},
    )
    assert over["coverage"] == "PARTIAL"
    assert "INPUT_BYTE_LIMIT" in _omission_map(over)
    assert len(_compact(over).encode()) <= over["limits"]["max_output_bytes"]


def test_t2_output_byte_limit_exact_and_one_over(tmp_path):
    root, worktree = _complete_root(tmp_path, count=18)
    full = _collect(root, [("WORKTREE", worktree)])
    assert full["coverage"] == "COMPLETE"
    assert len(full["processes"]) == 18
    size = len(_compact(full).encode())
    assert size > 4096
    # The limit is itself part of the compact output; find its fixed point.
    exact_limit = size
    for _ in range(5):
        exact = _collect(
            root,
            [("WORKTREE", worktree)],
            limits={"max_output_bytes": exact_limit},
        )
        actual = len(_compact(exact).encode())
        if exact["coverage"] == "COMPLETE" and actual == exact_limit:
            break
        exact_limit = actual
    assert exact["coverage"] == "COMPLETE"
    assert len(exact["processes"]) == 18
    assert len(_compact(exact).encode()) == exact_limit
    assert exact["omissions"] == []

    over = _collect(
        root,
        [("WORKTREE", worktree)],
        limits={"max_output_bytes": exact_limit - 1},
    )
    assert over["coverage"] == "PARTIAL"
    assert len(over["processes"]) < 18
    assert "OUTPUT_BYTE_LIMIT" in _omission_map(over)
    assert len(_compact(over).encode()) <= exact_limit - 1


def test_t2_fd_link_limit_exact_and_one_over_default_64(tmp_path):
    root = tmp_path / "proc"
    worktree = tmp_path / "worktree"
    check_dir = tmp_path / "check"
    worktree.mkdir()
    check_dir.mkdir()
    _make_boot(root)
    exact_fds = tuple([str(worktree)] * 64)
    _add_proc(root, 100, cwd=str(worktree), fds=exact_fds)
    exact = _collect(root, [("WORKTREE", worktree)])
    assert exact["coverage"] == "COMPLETE"
    assert exact["processes"][0]["references_complete"] is True
    assert exact["processes"][0]["target_references"] == [
        {
            "target_id": _target_digest("WORKTREE", worktree),
            "evidence": ["CWD", "FD"],
        }
    ]

    root_over = tmp_path / "proc-over"
    _make_boot(root_over)
    over_fds = tuple([str(worktree)] * 64 + [str(check_dir)])
    _add_proc(root_over, 100, cwd=str(worktree), fds=over_fds)
    over = _collect(
        root_over,
        [("WORKTREE", worktree), ("CHECK_DIR", check_dir)],
    )
    assert over["coverage"] == "PARTIAL"
    assert "FD_LINK_LIMIT" in _omission_map(over)
    record = over["processes"][0]
    assert record["references_complete"] is False
    assert record["target_references"] == [
        {
            "target_id": _target_digest("WORKTREE", worktree),
            "evidence": ["CWD", "FD"],
        }
    ]


def test_t2_invalid_limits_and_targets_reject_before_proc_reads(
    tmp_path, monkeypatch
):
    root, worktree = _complete_root(tmp_path)
    touched: list[str] = []

    def fail_open(*args, **kwargs):
        touched.append("open")
        raise AssertionError("proc open must not happen")

    def fail_dir(*args, **kwargs):
        touched.append("dir")
        raise AssertionError("proc enumeration must not happen")

    def fail_link(*args, **kwargs):
        touched.append("link")
        raise AssertionError("proc link must not happen")

    monkeypatch.setattr(resource_audit.os, "open", fail_open)
    monkeypatch.setattr(resource_audit.os, "listdir", fail_dir)
    monkeypatch.setattr(resource_audit.os, "scandir", fail_dir)
    monkeypatch.setattr(resource_audit.os, "readlink", fail_link)

    invalid_limits = [
        {"max_output_bytes": 4095},
        {"max_pids": 0},
        {"max_records": 4097},
        {"max_input_bytes": True},
        {"max_elapsed_ms": -1},
        {"max_fd_links_per_process": 65},
        {"unknown": 1},
        "not-a-limit",
    ]
    for limits in invalid_limits:
        with pytest.raises(ValueError) as excinfo:
            _collect(root, [("WORKTREE", worktree)], limits=limits)
        assert "stack" not in str(excinfo.value)

    invalid_targets = [
        "not-targets",
        None,
        3,
        [("BAD_KIND", str(worktree))],
        [{"kind": "WORKTREE"}],
        [{"kind": "WORKTREE", "path": ""}],
        [{"kind": "WORKTREE", "path": "bad\0path"}],
        [{"kind": "WORKTREE", "path": 3}],
        [("WORKTREE", str(worktree), "extra")],
    ]
    for targets in invalid_targets:
        with pytest.raises(ValueError):
            _collect(root, targets)
    assert touched == []


# ---------------------------------------------------------------------------
# T3: deterministic before/after classification without ownership claims
# ---------------------------------------------------------------------------


def test_t3_stable_comparison_pre_existing_surviving_new_and_removed(tmp_path):
    before_root = tmp_path / "before"
    after_root = tmp_path / "after"
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    _make_boot(before_root)
    _make_boot(after_root)
    _add_proc(before_root, 100, start="100", cwd=str(worktree))
    _add_proc(before_root, 200, start="200", cwd=str(worktree))
    _add_proc(after_root, 100, start="100", cwd=str(worktree))
    _add_proc(after_root, 300, start="300", cwd=str(worktree))
    targets = [("WORKTREE", worktree)]
    before = _collect(
        before_root,
        targets,
        monotonic=1000,
        utc_moment=datetime(2025, 1, 2, 3, 4, 1, tzinfo=UTC),
    )
    after = _collect(
        after_root,
        targets,
        monotonic=2000,
        utc_moment=datetime(2025, 1, 2, 3, 4, 2, tzinfo=UTC),
    )
    comparison = compare_process_observations(before, after)
    assert set(comparison) == COMPARISON_KEYS
    assert comparison["version"] == 1
    assert comparison["visibility"] == "PRIVATE"
    assert comparison["coverage"] == "COMPLETE"
    key_100 = f"100:{BOOT_A}:100"
    key_200 = f"200:{BOOT_A}:200"
    key_300 = f"300:{BOOT_A}:300"
    assert list(comparison["pre_existing"]) == [key_100, key_200]
    assert list(comparison["surviving"]) == [key_100]
    assert list(comparison["newly_observed"]) == [key_300]
    assert list(comparison["confirmed_removed"]) == [key_200]
    assert comparison["uncertain"] == {}
    assert all(
        record["pid"] != 200 for record in comparison["surviving"].values()
    )
    serialized = _compact(comparison)
    for forbidden in ("owned", "clean", "safe_to_retry", "workload_exit"):
        assert forbidden not in serialized


# ---------------------------------------------------------------------------
# T4: detached worker survives its launcher and keeps unresolved parent
# ---------------------------------------------------------------------------


def test_t4_detached_worker_survives_vanished_parent_without_exit_proof(tmp_path):
    before_root = tmp_path / "before"
    after_root = tmp_path / "after"
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    _make_boot(before_root)
    _make_boot(after_root)
    _add_proc(before_root, 100, start="100", ppid=0, pgid=100, cwd=str(worktree))
    _add_proc(
        before_root,
        101,
        start="200",
        ppid=100,
        pgid=101,
        session=101,
        cwd=str(worktree),
    )
    _add_proc(
        after_root,
        101,
        start="200",
        ppid=1,
        pgid=101,
        session=101,
        cwd=str(worktree),
    )
    targets = [("WORKTREE", worktree)]
    before = _collect(
        before_root,
        targets,
        monotonic=1000,
        utc_moment=datetime(2025, 1, 2, 3, 4, 1, tzinfo=UTC),
    )
    after = _collect(
        after_root,
        targets,
        monotonic=2000,
        utc_moment=datetime(2025, 1, 2, 3, 4, 2, tzinfo=UTC),
    )
    assert before["coverage"] == "COMPLETE"
    assert after["coverage"] == "PARTIAL"
    worker = after["processes"][0]
    assert worker["pid"] == 101
    assert worker["ppid"] == 1
    assert worker["parent"] is None
    assert worker["relationships_complete"] is False
    assert worker["group_leader"] == {
        "pid": 101,
        "boot_id": BOOT_A,
        "start_ticks": "200",
    }
    assert _omission_map(after)["PARENT_UNRESOLVED"] == 1
    comparison = compare_process_observations(before, after)
    worker_key = f"101:{BOOT_A}:200"
    launcher_key = f"100:{BOOT_A}:100"
    assert list(comparison["surviving"]) == [worker_key]
    assert comparison["confirmed_removed"] == {}
    assert launcher_key in comparison["uncertain"]
    assert "FINAL_INCOMPLETE" in comparison["uncertain"][launcher_key]["reason_codes"]
    assert comparison["coverage"] == "PARTIAL"


# ---------------------------------------------------------------------------
# T5: concurrent target sets keep references separate and confer no ownership
# ---------------------------------------------------------------------------


def test_t5_target_references_are_separate_and_target_change_blocks_removal(
    tmp_path,
):
    root = tmp_path / "proc"
    worktree_a = tmp_path / "worktree-a"
    worktree_b = tmp_path / "worktree-b"
    worktree_a.mkdir()
    worktree_b.mkdir()
    _make_boot(root)
    _add_proc(
        root,
        100,
        start="100",
        cwd=str(worktree_a),
        fds=(str(worktree_b),),
    )
    _add_proc(root, 200, start="200", cwd=str(worktree_b), fds=(str(worktree_b),))
    id_a = _target_digest("WORKTREE", worktree_a)
    id_b = _target_digest("CHECK_DIR", worktree_b)
    both = _collect(root, [("WORKTREE", worktree_a), ("CHECK_DIR", worktree_b)])
    by_pid = {record["pid"]: record for record in both["processes"]}
    assert by_pid[100]["target_references"] == sorted(
        [
            {"target_id": id_a, "evidence": ["CWD"]},
            {"target_id": id_b, "evidence": ["FD"]},
        ],
        key=lambda entry: entry["target_id"],
    )
    assert by_pid[200]["target_references"] == [
        {"target_id": id_b, "evidence": ["CWD", "FD"]}
    ]

    only_a = _collect(root, [("WORKTREE", worktree_a)])
    assert {record["pid"]: record for record in only_a["processes"]}[100][
        "target_references"
    ] == [{"target_id": id_a, "evidence": ["CWD"]}]
    assert {record["pid"]: record for record in only_a["processes"]}[200][
        "target_references"
    ] == []

    only_b = _collect(root, [("CHECK_DIR", worktree_b)])
    assert {record["pid"]: record for record in only_b["processes"]}[100][
        "target_references"
    ] == [{"target_id": id_b, "evidence": ["FD"]}]

    before_root = tmp_path / "before"
    after_root = tmp_path / "after"
    _make_boot(before_root)
    _make_boot(after_root)
    _add_proc(before_root, 300, start="300", cwd=str(worktree_a))
    _add_proc(after_root, 400, start="400", cwd=str(worktree_b))
    before = _collect(
        before_root,
        [("WORKTREE", worktree_a)],
        monotonic=1000,
        utc_moment=datetime(2025, 1, 2, 3, 4, 1, tzinfo=UTC),
    )
    after = _collect(
        after_root,
        [("CHECK_DIR", worktree_b)],
        monotonic=2000,
        utc_moment=datetime(2025, 1, 2, 3, 4, 2, tzinfo=UTC),
    )
    comparison = compare_process_observations(before, after)
    baseline_key = f"300:{BOOT_A}:300"
    assert comparison["confirmed_removed"] == {}
    assert "TARGET_SET_CHANGED" in comparison["uncertain"][baseline_key][
        "reason_codes"
    ]
    assert comparison["coverage"] == "PARTIAL"
    for observation in (both, only_a, only_b, comparison):
        serialized = _compact(observation)
        assert str(worktree_a) not in serialized
        assert str(worktree_b) not in serialized
        assert "owned" not in serialized


# ---------------------------------------------------------------------------
# T6: PID reuse, reboot, partial scans and PID-only negative control
# ---------------------------------------------------------------------------


def test_t6_pid_reuse_and_boot_change_never_produce_survival_or_removal(tmp_path):
    before_root = tmp_path / "before-reuse"
    after_root = tmp_path / "after-reuse"
    _make_boot(before_root)
    _make_boot(after_root)
    _add_proc(before_root, 200, start="100")
    _add_proc(after_root, 200, start="200")
    before = _collect(
        before_root,
        monotonic=1000,
        utc_moment=datetime(2025, 1, 2, 3, 4, 1, tzinfo=UTC),
    )
    after = _collect(
        after_root,
        monotonic=2000,
        utc_moment=datetime(2025, 1, 2, 3, 4, 2, tzinfo=UTC),
    )
    comparison = compare_process_observations(before, after)
    baseline_key = f"200:{BOOT_A}:100"
    after_key = f"200:{BOOT_A}:200"
    # Safe negative control: a deliberately PID-only comparison would call
    # PID 200 an intersection/survivor.  The required full identity rejects it.
    pid_only_before = {record["pid"] for record in before["processes"]}
    pid_only_after = {record["pid"] for record in after["processes"]}
    assert pid_only_before & pid_only_after == {200}
    assert baseline_key not in comparison["surviving"]
    assert baseline_key not in comparison["confirmed_removed"]
    assert baseline_key in comparison["uncertain"]
    assert comparison["uncertain"][baseline_key]["reason_codes"] == ["PID_REUSED"]
    assert after_key in comparison["newly_observed"]
    assert comparison["confirmed_removed"] == {}
    assert comparison["coverage"] == "PARTIAL"

    boot_before_root = tmp_path / "before-boot"
    boot_after_root = tmp_path / "after-boot"
    _make_boot(boot_before_root, BOOT_A)
    _make_boot(boot_after_root, BOOT_B)
    _add_proc(boot_before_root, 300, start="300")
    _add_proc(boot_before_root, 400, start="400")
    _add_proc(boot_after_root, 300, start="300")
    boot_before = _collect(
        boot_before_root,
        monotonic=1000,
        utc_moment=datetime(2025, 1, 2, 3, 4, 1, tzinfo=UTC),
    )
    boot_after = _collect(
        boot_after_root,
        monotonic=2000,
        utc_moment=datetime(2025, 1, 2, 3, 4, 2, tzinfo=UTC),
    )
    reboot = compare_process_observations(boot_before, boot_after)
    for key in (f"300:{BOOT_A}:300", f"400:{BOOT_A}:400"):
        assert key not in reboot["surviving"]
        assert key not in reboot["confirmed_removed"]
        assert reboot["uncertain"][key]["reason_codes"] == ["BOOT_ID_CHANGED"]
    assert f"300:{BOOT_B}:300" in reboot["newly_observed"]
    assert reboot["coverage"] == "PARTIAL"


def test_t6_partial_baseline_and_final_scan_retain_uncertainty(tmp_path):
    complete_root = tmp_path / "complete"
    _make_boot(complete_root)
    _add_proc(complete_root, 100, start="100")
    partial_root = tmp_path / "partial"
    _make_boot(partial_root)
    _add_proc(partial_root, 300, start="300")
    (partial_root / "999").mkdir()  # numeric proc entry without stat -> omission

    before_partial = _collect(
        partial_root,
        monotonic=1000,
        utc_moment=datetime(2025, 1, 2, 3, 4, 1, tzinfo=UTC),
    )
    after_complete = _collect(
        complete_root,
        monotonic=2000,
        utc_moment=datetime(2025, 1, 2, 3, 4, 2, tzinfo=UTC),
    )
    assert before_partial["coverage"] == "PARTIAL"
    assert "PID_VANISHED" in _omission_map(before_partial)
    comparison = compare_process_observations(before_partial, after_complete)
    new_key = f"100:{BOOT_A}:100"
    assert comparison["confirmed_removed"] == {}
    assert new_key in comparison["newly_observed"]
    assert comparison["uncertain"][new_key]["reason_codes"] == [
        "BASELINE_INCOMPLETE"
    ]
    assert comparison["coverage"] == "PARTIAL"

    before_complete = _collect(
        complete_root,
        monotonic=3000,
        utc_moment=datetime(2025, 1, 2, 3, 4, 3, tzinfo=UTC),
    )
    after_partial = _collect(
        partial_root,
        monotonic=4000,
        utc_moment=datetime(2025, 1, 2, 3, 4, 4, tzinfo=UTC),
    )
    comparison2 = compare_process_observations(before_complete, after_partial)
    baseline_key = f"100:{BOOT_A}:100"
    after_key = f"300:{BOOT_A}:300"
    assert comparison2["confirmed_removed"] == {}
    assert comparison2["uncertain"][baseline_key]["reason_codes"] == [
        "FINAL_INCOMPLETE"
    ]
    assert after_key in comparison2["newly_observed"]
    assert after_key not in comparison2["uncertain"]
    assert comparison2["coverage"] == "PARTIAL"


# ---------------------------------------------------------------------------
# T7: disappearing, inaccessible, malformed, short and changed proc evidence
# ---------------------------------------------------------------------------


def test_t7_missing_short_malformed_and_oversized_reads(tmp_path):
    root = tmp_path / "proc"
    _make_boot(root)
    (root / "10").mkdir()  # missing stat
    _add_proc(root, 11, stat_text="11 (python3.14) S 0\n")
    _add_proc(root, 12, status_text="Name:\tpython\nUid:\t1\t2\n")
    _add_proc(root, 13, stat_text="13 (python3.14) S " + ("0 " * 5000) + "100\n")
    _add_proc(
        root,
        14,
        status_text="Name:\tpython\n" + "X" * 5000 + "\nUid:\t0\t0\t0\t0\n",
    )
    _add_proc(root, 15, comm="python3.14", exe="/usr/bin/python3.14")
    observation = _collect(root)
    codes = _omission_map(observation)
    assert codes["PID_VANISHED"] == 1
    assert codes["STAT_MALFORMED"] == 1
    assert codes["STATUS_MALFORMED"] == 1
    assert codes["STAT_TOO_LARGE"] == 1
    assert codes["STATUS_TOO_LARGE"] == 1
    assert observation["coverage"] == "PARTIAL"
    assert [record["pid"] for record in observation["processes"]] == [15]
    assert _compact(observation).isascii()


def test_t7_inaccessible_reads_report_precise_codes(tmp_path, monkeypatch):
    root = tmp_path / "proc"
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    _make_boot(root)
    for pid in range(30, 36):
        _add_proc(root, pid, cwd=str(worktree), fds=(str(worktree),))
    real_open = os.open
    real_readlink = os.readlink
    real_scandir = os.scandir
    intercepted: set[str] = set()

    def guarded_open(path, flags, *args, **kwargs):
        text = os.fspath(path)
        if text.endswith("/30/stat"):
            intercepted.add("stat")
            raise PermissionError("secret-open-message")
        if text.endswith("/31/status"):
            intercepted.add("status")
            raise PermissionError("secret-open-message")
        return real_open(path, flags, *args, **kwargs)

    def guarded_readlink(path, *args, **kwargs):
        text = os.fspath(path)
        if text.endswith("/32/exe"):
            intercepted.add("exe")
            raise PermissionError("secret-link-message")
        if text.endswith("/33/cwd"):
            intercepted.add("cwd")
            raise PermissionError("secret-link-message")
        if "/34/fd/" in text:
            intercepted.add("fd-link")
            raise PermissionError("secret-link-message")
        return real_readlink(path, *args, **kwargs)

    def guarded_scandir(path, *args, **kwargs):
        text = os.fspath(path)
        if text.endswith("/35/fd"):
            intercepted.add("fd-dir")
            raise PermissionError("secret-dir-message")
        return real_scandir(path, *args, **kwargs)

    with monkeypatch.context() as context:
        context.setattr(resource_audit.os, "open", guarded_open)
        context.setattr(resource_audit.os, "readlink", guarded_readlink)
        context.setattr(resource_audit.os, "scandir", guarded_scandir)
        observation = _collect(root, [("WORKTREE", worktree)])
    codes = _omission_map(observation)
    assert intercepted == {"stat", "status", "exe", "cwd", "fd-link", "fd-dir"}
    assert codes["STAT_READ_FAILED"] == 1
    assert codes["STATUS_READ_FAILED"] == 1
    assert codes["EXE_READ_FAILED"] == 1
    assert codes["CWD_READ_FAILED"] == 1
    assert codes["FD_LINK_READ_FAILED"] == 1
    assert codes["FD_DIR_READ_FAILED"] == 1
    by_pid = {record["pid"]: record for record in observation["processes"]}
    assert set(by_pid) == {32, 33, 34, 35}
    assert by_pid[32]["executable"] == "python3.14"  # safe comm fallback
    assert by_pid[32]["references_complete"] is True
    assert by_pid[33]["references_complete"] is False
    assert by_pid[34]["references_complete"] is False
    assert by_pid[35]["references_complete"] is False
    assert observation["coverage"] == "PARTIAL"


def test_t7_oversized_link_reads_and_changed_identity_or_boot(tmp_path, monkeypatch):
    root = tmp_path / "proc"
    _make_boot(root)
    _add_proc(root, 20, cwd="/tmp/cwd")
    real_readlink = os.readlink

    def long_link(path, *args, **kwargs):
        if os.fspath(path).endswith("/20/exe"):
            return "/" + "a" * 4097
        return real_readlink(path, *args, **kwargs)

    with monkeypatch.context() as context:
        context.setattr(resource_audit.os, "readlink", long_link)
        link_observation = _collect(root)
    assert "LINK_TOO_LARGE" in _omission_map(link_observation)
    assert link_observation["coverage"] == "PARTIAL"

    race_root = tmp_path / "race"
    _make_boot(race_root)
    stat_path = _add_proc(race_root, 21, start="100") / "stat"
    real_open = os.open
    stat_opens = 0

    def mutate_stat(path, flags, *args, **kwargs):
        nonlocal stat_opens
        text = os.fspath(path)
        if text == str(stat_path):
            stat_opens += 1
            if stat_opens == 2:
                stat_path.write_text(_stat_text(21, start="200"))
        return real_open(path, flags, *args, **kwargs)

    with monkeypatch.context() as context:
        context.setattr(resource_audit.os, "open", mutate_stat)
        race = _collect(race_root)
    assert stat_opens >= 2
    assert race["processes"] == []
    assert _omission_map(race)["IDENTITY_CHANGED"] == 1
    assert race["coverage"] == "PARTIAL"

    boot_root = tmp_path / "boot-race"
    _make_boot(boot_root)
    _add_proc(boot_root, 22, start="100")
    boot_path = boot_root / "sys" / "kernel" / "random" / "boot_id"
    boot_opens = 0

    def mutate_boot(path, flags, *args, **kwargs):
        nonlocal boot_opens
        if os.fspath(path) == str(boot_path):
            boot_opens += 1
            if boot_opens == 2:
                boot_path.write_text(BOOT_B + "\n")
        return real_open(path, flags, *args, **kwargs)

    with monkeypatch.context() as context:
        context.setattr(resource_audit.os, "open", mutate_boot)
        boot_race = _collect(boot_root)
    assert boot_opens >= 2
    assert boot_race["boot_id"] == BOOT_A
    assert boot_race["processes"] == []
    assert "BOOT_ID_CHANGED" in _omission_map(boot_race)
    assert boot_race["coverage"] == "PARTIAL"


def test_t7_missing_and_raced_parent_or_group_leader_never_removes_child(
    tmp_path, monkeypatch
):
    root = tmp_path / "missing"
    _make_boot(root)
    _add_proc(root, 40, start="40", ppid=999, pgid=998)
    observation = _collect(root)
    codes = _omission_map(observation)
    assert codes["PARENT_UNRESOLVED"] == 1
    assert codes["GROUP_LEADER_UNRESOLVED"] == 1
    record = observation["processes"][0]
    assert record["parent"] is None
    assert record["group_leader"] is None
    assert record["relationships_complete"] is False
    assert observation["coverage"] == "PARTIAL"

    race_root = tmp_path / "recheck-race"
    _make_boot(race_root)
    _add_proc(race_root, 30, start="20", ppid=31, pgid=31)
    parent_stat = _add_proc(race_root, 31, start="10", ppid=0, pgid=31) / "stat"
    real_open = os.open
    parent_opens = 0

    def vanish_parent_on_recheck(path, flags, *args, **kwargs):
        nonlocal parent_opens
        text = os.fspath(path)
        if text == str(parent_stat):
            parent_opens += 1
            if parent_opens == 3:
                Path(text).unlink()
        return real_open(path, flags, *args, **kwargs)

    with monkeypatch.context() as context:
        context.setattr(resource_audit.os, "open", vanish_parent_on_recheck)
        raced = _collect(race_root)
    assert parent_opens >= 3
    by_pid = {record["pid"]: record for record in raced["processes"]}
    assert set(by_pid) == {30, 31}
    assert by_pid[30]["parent"] is None
    assert by_pid[30]["relationships_complete"] is False
    assert by_pid[31]["group_leader"] is None
    assert by_pid[31]["relationships_complete"] is False
    raced_codes = _omission_map(raced)
    assert raced_codes["PARENT_UNRESOLVED"] >= 1
    assert raced_codes["GROUP_LEADER_UNRESOLVED"] >= 1
    assert raced["coverage"] == "PARTIAL"


# ---------------------------------------------------------------------------
# T8: closed executable allowlist and secret redaction everywhere
# ---------------------------------------------------------------------------


def test_t8_secret_markers_never_leave_proc_and_unknown_is_unknown(
    tmp_path, monkeypatch, capsys
):
    secret = "SECRET-RESOURCE-AUDIT-MARKER"
    root = tmp_path / "proc"
    _make_boot(root)
    secret_worktree = tmp_path / f"{secret}-worktree"
    secret_worktree.mkdir()
    _add_proc(
        root,
        50,
        comm=secret,
        status_text=_status_text(secret),
        exe=f"/opt/{secret}/bin/{secret}",
        cwd=str(secret_worktree),
        fds=(str(secret_worktree),),
    )
    observation = _collect(root, [("WORKTREE", secret_worktree)])
    serialized = _compact(observation)
    captured = capsys.readouterr()
    assert secret not in serialized
    assert secret not in captured.out
    assert secret not in captured.err
    record = observation["processes"][0]
    assert record["executable"] == "UNKNOWN"
    assert record["target_references"] == [
        {
            "target_id": _target_digest("WORKTREE", secret_worktree),
            "evidence": ["CWD", "FD"],
        }
    ]
    comparison = compare_process_observations(observation, observation)
    comparison_text = _compact(comparison)
    assert secret not in comparison_text
    assert secret not in capsys.readouterr().err

    error_root = tmp_path / "error-proc"
    _make_boot(error_root)
    _add_proc(error_root, 51, start="51")
    real_readlink = os.readlink

    def exploding_link(path, *args, **kwargs):
        if os.fspath(path).endswith("/51/cwd"):
            raise OSError(f"simulated failure {secret}")
        return real_readlink(path, *args, **kwargs)

    with monkeypatch.context() as context:
        context.setattr(resource_audit.os, "readlink", exploding_link)
        errored = _collect(error_root)
    assert secret not in _compact(errored)
    error_output = capsys.readouterr()
    assert secret not in error_output.out
    assert secret not in error_output.err
    assert "CWD_READ_FAILED" in _omission_map(errored)
    assert errored["processes"][0]["references_complete"] is False

    real_open = os.open

    def exploding_open(path, flags, *args, **kwargs):
        if os.fspath(path).endswith("/51/stat"):
            raise RuntimeError(f"simulated internal {secret}")
        return real_open(path, flags, *args, **kwargs)

    with monkeypatch.context() as context:
        context.setattr(resource_audit.os, "open", exploding_open)
        internal = _collect(error_root)
    assert secret not in _compact(internal)
    assert "PROC_SCAN_ERROR" in _omission_map(internal)
    assert internal["coverage"] == "PARTIAL"

    with pytest.raises(ValueError) as excinfo:
        _collect(root, [("BAD_KIND", f"/tmp/{secret}")])
    assert secret not in str(excinfo.value)
    malformed = copy.deepcopy(observation)
    malformed["version"] = secret
    with pytest.raises(ValueError) as compare_exc:
        compare_process_observations(malformed, observation)
    assert secret not in str(compare_exc.value)


# ---------------------------------------------------------------------------
# T9: real Linux /proc child and detached-worker observation slice
# ---------------------------------------------------------------------------


def _wait_for_proc(pid: int, *, timeout: float = 5.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        identity = recovery.process_identity(pid)
        if identity["boot_id"] and identity["start_ticks"]:
            try:
                os.readlink(f"/proc/{pid}/exe")
            except OSError:
                time.sleep(0.01)
                continue
            return identity
        time.sleep(0.01)
    raise AssertionError(f"process {pid} did not become observable")


def _wait_gone(pid: int, *, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not Path(f"/proc/{pid}").exists():
            return
        time.sleep(0.01)


def test_t9_real_proc_child_and_detached_worker_are_observed_read_only(tmp_path):
    worktree = tmp_path / "worktree"
    worker_dir = tmp_path / "worker-dir"
    worktree.mkdir()
    worker_dir.mkdir()
    short_child: subprocess.Popen | None = None
    launcher: subprocess.Popen | None = None
    worker_pid: int | None = None
    try:
        short_child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            cwd=worktree,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        short_identity = _wait_for_proc(short_child.pid)

        launcher_script = (
            "import subprocess, sys, time\n"
            "child = subprocess.Popen(\n"
            "    [sys.executable, '-c', 'import time; time.sleep(60)'],\n"
            f"    cwd={str(worker_dir)!r}, stdin=subprocess.DEVNULL,\n"
            "    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,\n"
            "    start_new_session=True,\n"
            ")\n"
            "print(child.pid, flush=True)\n"
            "time.sleep(0.1)\n"
        )
        launcher = subprocess.Popen(
            [sys.executable, "-c", launcher_script],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        assert launcher.stdout is not None
        line = launcher.stdout.readline().strip()
        assert line.isdigit()
        worker_pid = int(line)
        launcher.wait(timeout=5)
        launcher = None
        worker_identity = _wait_for_proc(worker_pid)

        observation = collect_linux_processes(
            [("WORKTREE", str(worktree)), ("CHECK_DIR", str(worker_dir))]
        )
        by_pid = {record["pid"]: record for record in observation["processes"]}
        assert short_child.pid in by_pid
        assert worker_pid in by_pid
        short_record = by_pid[short_child.pid]
        worker_record = by_pid[worker_pid]
        assert short_record["boot_id"] == short_identity["boot_id"]
        assert short_record["start_ticks"] == short_identity["start_ticks"]
        assert worker_record["boot_id"] == worker_identity["boot_id"]
        assert worker_record["start_ticks"] == worker_identity["start_ticks"]
        assert worker_record["session_id"] == worker_pid
        assert worker_record["ppid"] != worker_pid
        short_target = _target_digest("WORKTREE", worktree)
        worker_target = _target_digest("CHECK_DIR", worker_dir)
        assert short_record["target_references"] == [
            {"target_id": short_target, "evidence": ["CWD"]}
        ]
        assert worker_record["target_references"] == [
            {"target_id": worker_target, "evidence": ["CWD"]}
        ]
        assert short_record["executable"] != "UNKNOWN"

        # The collector itself performed no signal or cleanup: both children
        # retain their exact identity after collection.
        assert short_child.poll() is None
        assert recovery.process_identity(short_child.pid) == short_identity
        assert recovery.process_identity(worker_pid) == worker_identity
    finally:
        if short_child is not None:
            short_child.terminate()
            try:
                short_child.wait(timeout=3)
            except subprocess.TimeoutExpired:
                short_child.kill()
                short_child.wait(timeout=3)
        if launcher is not None:
            launcher.kill()
            launcher.wait(timeout=3)
        if worker_pid is not None:
            try:
                os.kill(worker_pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            _wait_gone(worker_pid)
            if Path(f"/proc/{worker_pid}").exists():
                try:
                    os.kill(worker_pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                _wait_gone(worker_pid)


# ---------------------------------------------------------------------------
# T10: side-effect spies, read allowlist and pure comparison
# ---------------------------------------------------------------------------


def test_t10_collector_and_comparison_have_no_control_or_write_effects(
    tmp_path, monkeypatch
):
    root = tmp_path / "proc"
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    _make_boot(root)
    _add_proc(root, 60, cwd=str(worktree), fds=(str(worktree),))

    before_snapshot = {
        str(path): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file() and not path.is_symlink()
    }
    before_links = {
        str(path): os.readlink(path)
        for path in root.rglob("*")
        if path.is_symlink()
    }

    forbidden: list[str] = []

    def forbid(name: str):
        def inner(*args, **kwargs):
            forbidden.append(name)
            raise AssertionError(f"forbidden interface called: {name}")

        return inner

    real_open = os.open
    real_listdir = os.listdir
    real_scandir = os.scandir
    real_readlink = os.readlink
    opened: list[str] = []
    links: list[str] = []

    def allowed_path(text: str) -> bool:
        boot_path = os.path.join(str(root), "sys", "kernel", "random", "boot_id")
        if text in {str(root), boot_path}:
            return True
        parts = Path(text).parts
        if len(parts) >= 2 and parts[-1] in {"stat", "status", "exe", "cwd", "fd"}:
            return True
        if len(parts) >= 2 and parts[-2] == "fd" and parts[-1].isdigit():
            return True
        return False

    def spy_open(path, flags, *args, **kwargs):
        text = os.fspath(path)
        opened.append(text)
        assert flags & (
            os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
        ) == 0
        assert allowed_path(text), text
        return real_open(path, flags, *args, **kwargs)

    def spy_listdir(path="."):
        text = os.fspath(path)
        assert allowed_path(text) or text == str(root)
        return real_listdir(path)

    def spy_scandir(path="."):
        text = os.fspath(path)
        assert allowed_path(text)
        return real_scandir(path)

    def spy_readlink(path, *args, **kwargs):
        text = os.fspath(path)
        links.append(text)
        assert allowed_path(text)
        return real_readlink(path, *args, **kwargs)

    with monkeypatch.context() as context:
        context.setattr(resource_audit.os, "open", spy_open)
        context.setattr(resource_audit.os, "listdir", spy_listdir)
        context.setattr(resource_audit.os, "scandir", spy_scandir)
        context.setattr(resource_audit.os, "readlink", spy_readlink)
        context.setattr(resource_audit.os, "kill", forbid("kill"))
        context.setattr(resource_audit.os, "killpg", forbid("killpg"))
        context.setattr(resource_audit.os, "unlink", forbid("unlink"))
        context.setattr(resource_audit.os, "remove", forbid("remove"))
        context.setattr(resource_audit.os, "rename", forbid("rename"))
        context.setattr(resource_audit.os, "replace", forbid("replace"))
        context.setattr(resource_audit.os, "mkdir", forbid("mkdir"))
        context.setattr(resource_audit.os, "rmdir", forbid("rmdir"))
        context.setattr(resource_audit.time, "sleep", forbid("sleep"))
        context.setattr(subprocess, "Popen", forbid("subprocess"))
        context.setattr(recovery, "process_status", forbid("process_status"))
        observation = _collect(root, [("WORKTREE", worktree)])
        calls_after_collect = (len(opened), len(links))
        comparison = compare_process_observations(observation, observation)
        assert (len(opened), len(links)) == calls_after_collect
    assert comparison["surviving"]
    assert forbidden == []
    assert opened
    assert links
    assert all("cmdline" not in path and "environ" not in path for path in opened)
    assert all("maps" not in path for path in links)

    after_snapshot = {
        str(path): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file() and not path.is_symlink()
    }
    after_links = {
        str(path): os.readlink(path)
        for path in root.rglob("*")
        if path.is_symlink()
    }
    assert after_snapshot == before_snapshot
    assert after_links == before_links

    tree = ast.parse(inspect.getsource(resource_audit))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert not imported & {
        "subprocess",
        "signal",
        "threading",
        "fixture_workflow",
        "recovery",
        "provider_backoff",
        "run_logging",
    }


# ---------------------------------------------------------------------------
# Strict schema/comparison validation and omission-code boundary
# ---------------------------------------------------------------------------


def test_comparison_rejects_malformed_and_unsorted_observations_without_reads(
    tmp_path, monkeypatch
):
    root, worktree = _complete_root(tmp_path)
    observation = _collect(root, [("WORKTREE", worktree)])
    second = copy.deepcopy(observation)

    invalid_variants: list[dict] = []
    variant = copy.deepcopy(observation)
    variant["version"] = 2
    invalid_variants.append(variant)
    variant = copy.deepcopy(observation)
    variant["visibility"] = "PUBLIC"
    invalid_variants.append(variant)
    variant = copy.deepcopy(observation)
    variant["extra"] = True
    invalid_variants.append(variant)
    variant = copy.deepcopy(observation)
    del variant["processes"]
    invalid_variants.append(variant)
    variant = copy.deepcopy(observation)
    variant["started_utc"] = "2025-01-02 03:04:05"
    invalid_variants.append(variant)
    variant = copy.deepcopy(observation)
    variant["ended_utc"] = "2025-01-01T00:00:00.000000Z"
    invalid_variants.append(variant)
    variant = copy.deepcopy(observation)
    variant["ended_monotonic_ns"] = -1
    invalid_variants.append(variant)
    variant = copy.deepcopy(observation)
    variant["limits"]["max_output_bytes"] = 4095
    invalid_variants.append(variant)
    variant = copy.deepcopy(observation)
    variant["coverage"] = "PARTIAL"
    variant["omissions"] = []
    invalid_variants.append(variant)
    variant = copy.deepcopy(observation)
    variant["omissions"] = [
        {"reason_code": "OTHER", "count": 1},
        {"reason_code": "ELAPSED_LIMIT", "count": 1},
    ]
    variant["coverage"] = "PARTIAL"
    invalid_variants.append(variant)
    variant = copy.deepcopy(observation)
    variant["omissions"] = [
        {"reason_code": "OTHER", "count": 1},
        {"reason_code": "OTHER", "count": 1},
    ]
    variant["coverage"] = "PARTIAL"
    invalid_variants.append(variant)
    variant = copy.deepcopy(observation)
    variant["omissions"] = [{"reason_code": "ELAPSED_LIMIT", "count": 0}]
    variant["coverage"] = "PARTIAL"
    invalid_variants.append(variant)
    variant = copy.deepcopy(observation)
    variant["targets"] = [{"kind": "WORKTREE", "digest": "0" * 64}]
    invalid_variants.append(variant)
    variant = copy.deepcopy(observation)
    variant["targets"] = list(reversed(variant["targets"])) + [
        {"kind": "WORKTREE", "digest": "0" * 64}
    ]
    invalid_variants.append(variant)
    variant = copy.deepcopy(observation)
    variant["processes"][0]["start_ticks"] = "0100"
    invalid_variants.append(variant)
    variant = copy.deepcopy(observation)
    variant["processes"][0]["executable"] = "arbitrary-secret"
    invalid_variants.append(variant)
    variant = copy.deepcopy(observation)
    variant["processes"][0]["parent"] = {
        "pid": 999,
        "boot_id": BOOT_A,
        "start_ticks": "999",
    }
    invalid_variants.append(variant)
    variant = copy.deepcopy(observation)
    variant["processes"][0]["ppid"] = 77
    invalid_variants.append(variant)
    variant = copy.deepcopy(observation)
    variant["processes"][0]["target_references"] = [
        {"target_id": "f" * 64, "evidence": ["CWD"]}
    ]
    invalid_variants.append(variant)
    variant = copy.deepcopy(observation)
    variant["processes"][0]["target_references"][0]["evidence"] = ["FD", "CWD"]
    invalid_variants.append(variant)
    variant = copy.deepcopy(observation)
    variant["processes"][0]["relationships_complete"] = False
    invalid_variants.append(variant)
    variant = copy.deepcopy(observation)
    variant["processes"] = [variant["processes"][0], copy.deepcopy(variant["processes"][0])]
    invalid_variants.append(variant)
    variant = copy.deepcopy(observation)
    variant["coverage"] = "UNAVAILABLE"
    variant["omissions"] = [{"reason_code": "PROC_UNAVAILABLE", "count": 1}]
    invalid_variants.append(variant)

    for invalid in invalid_variants:
        with pytest.raises(ValueError) as excinfo:
            compare_process_observations(invalid, second)
        assert "raw" not in str(excinfo.value)

    # Reversed capture order is malformed.
    before = _collect(
        root,
        [("WORKTREE", worktree)],
        monotonic=2000,
        utc_moment=datetime(2025, 1, 2, 3, 5, 0, tzinfo=UTC),
    )
    after = _collect(
        root,
        [("WORKTREE", worktree)],
        monotonic=1000,
        utc_moment=datetime(2025, 1, 2, 3, 4, 0, tzinfo=UTC),
    )
    with pytest.raises(ValueError):
        compare_process_observations(before, after)

    # Comparison performs no live read of any kind.
    def fail(*args, **kwargs):
        raise AssertionError("comparison must not read proc")

    with monkeypatch.context() as context:
        context.setattr(resource_audit.os, "open", fail)
        context.setattr(resource_audit.os, "listdir", fail)
        context.setattr(resource_audit.os, "scandir", fail)
        context.setattr(resource_audit.os, "readlink", fail)
        result = compare_process_observations(observation, second)
    assert result["coverage"] == "COMPLETE"
    assert result["surviving"]


def test_omission_codes_are_capped_and_excess_folds_into_other(monkeypatch):
    synthetic_codes = frozenset({f"CODE_{index:02d}" for index in range(35)} | {"OTHER"})
    monkeypatch.setattr(resource_audit, "_OMISSION_REASONS", synthetic_codes)
    omissions = _Omissions()
    for index in range(35):
        omissions.add(f"CODE_{index:02d}")
    entries = omissions.as_list()
    assert len(entries) <= 32
    assert len({entry["reason_code"] for entry in entries}) == len(entries)
    assert "OTHER" in {entry["reason_code"] for entry in entries}
    assert sum(entry["count"] for entry in entries) == 35
    assert [entry["reason_code"] for entry in entries] == sorted(
        entry["reason_code"] for entry in entries
    )
    omissions.add("NOT_IN_VOCABULARY")
    assert sum(entry["count"] for entry in omissions.as_list()) == 36


# ---------------------------------------------------------------------------
# Additional focused boundary and defensive-path qualification
# ---------------------------------------------------------------------------


def test_availability_boot_proc_platform_and_clock_errors(tmp_path, monkeypatch):
    empty_root = tmp_path / "empty"
    empty_root.mkdir()
    missing_boot = _collect(empty_root)
    assert missing_boot["coverage"] == "UNAVAILABLE"
    assert missing_boot["boot_id"] is None
    assert missing_boot["processes"] == []
    assert _omission_map(missing_boot) == {"BOOT_ID_UNAVAILABLE": 1}

    root = tmp_path / "proc"
    _make_boot(root)
    boot_path = root / "sys" / "kernel" / "random" / "boot_id"
    boot_path.write_bytes(b"\xff\n")
    binary_boot = _collect(root)
    assert binary_boot["coverage"] == "UNAVAILABLE"
    assert "BOOT_ID_UNAVAILABLE" in _omission_map(binary_boot)
    boot_path.write_text("bad boot id!\n")
    malformed_boot = _collect(root)
    assert malformed_boot["coverage"] == "UNAVAILABLE"
    assert "BOOT_ID_UNAVAILABLE" in _omission_map(malformed_boot)
    _make_boot(root)

    with monkeypatch.context() as context:
        context.setattr(resource_audit.sys, "platform", "darwin")
        wrong_platform = _collect(root)
    assert wrong_platform["coverage"] == "UNAVAILABLE"
    assert wrong_platform["boot_id"] is None
    assert _omission_map(wrong_platform) == {"PLATFORM_UNSUPPORTED": 1}

    real_scandir = os.scandir

    def denied_scandir(path="."):
        if os.fspath(path) == str(root):
            raise PermissionError("denied")
        return real_scandir(path)

    with monkeypatch.context() as context:
        context.setattr(resource_audit.os, "scandir", denied_scandir)
        denied = _collect(root)
    assert denied["coverage"] == "UNAVAILABLE"
    assert denied["boot_id"] == BOOT_A
    assert _omission_map(denied) == {"PROC_UNAVAILABLE": 1}

    now = [0]

    def advancing_scandir(path="."):
        now[0] = 5_000_000
        return real_scandir(path)

    with monkeypatch.context() as context:
        context.setattr(resource_audit.os, "scandir", advancing_scandir)
        exhausted = _collect(
            root,
            limits={"max_elapsed_ms": 1},
            monotonic_ns=lambda: now[0],
        )
    assert exhausted["coverage"] == "UNAVAILABLE"
    assert _omission_map(exhausted) == {"ELAPSED_LIMIT": 1}

    with pytest.raises(ValueError) as bad_root:
        collect_linux_processes([], proc_root="")
    assert "raw" not in str(bad_root.value)
    with pytest.raises(ValueError):
        collect_linux_processes([], proc_root=b"/proc")

    def naive_clock():
        return datetime(2025, 1, 2, 3, 4, 5)

    with pytest.raises(ValueError) as bad_clock:
        _collect(root, utc_now=naive_clock)
    assert "raw" not in str(bad_clock.value)

    real_realpath = os.path.realpath

    def explode_realpath(path, *args, **kwargs):
        raise OSError("secret-realpath-error")

    with monkeypatch.context() as context:
        context.setattr(resource_audit.os.path, "realpath", explode_realpath)
        with pytest.raises(ValueError) as bad_target:
            _collect(root, [("WORKTREE", str(tmp_path / "x"))])
    assert "secret-realpath-error" not in str(bad_target.value)
    assert real_realpath is not None

    touched: list[str] = []

    def fail_open(*args, **kwargs):
        touched.append("open")
        raise AssertionError("no proc read")

    many_targets = [
        ("WORKTREE", tmp_path / f"target-{index}") for index in range(30)
    ]
    with monkeypatch.context() as context:
        context.setattr(resource_audit.os, "open", fail_open)
        with pytest.raises(ValueError) as envelope:
            _collect(root, many_targets, limits={"max_output_bytes": 4096})
    assert "raw" not in str(envelope.value)
    assert touched == []


def test_limits_object_fd_dir_and_missing_fd_parent_edges(tmp_path):
    root, worktree = _complete_root(tmp_path, count=2)
    partial = _collect(
        root,
        [("WORKTREE", worktree)],
        limits=resource_audit.ProcessAuditLimits(max_records=1),
    )
    assert partial["coverage"] == "PARTIAL"
    assert len(partial["processes"]) == 1
    assert _omission_map(partial)["RECORD_LIMIT"] == 1

    missing_fd_root = tmp_path / "missing-fd"
    _make_boot(missing_fd_root)
    proc_dir = _add_proc(
        missing_fd_root,
        70,
        cwd=str(worktree),
        fds=None,
    )
    assert not (proc_dir / "fd").exists()
    missing_fd = _collect(missing_fd_root, [("WORKTREE", worktree)])
    assert missing_fd["coverage"] == "PARTIAL"
    assert "FD_DIR_READ_FAILED" in _omission_map(missing_fd)
    assert missing_fd["processes"][0]["references_complete"] is False

    stray_fd_root = tmp_path / "stray-fd"
    _make_boot(stray_fd_root)
    proc_dir = _add_proc(
        stray_fd_root,
        71,
        cwd=str(worktree),
        fds=(str(worktree),),
    )
    os.symlink(str(worktree), proc_dir / "fd" / "not-a-link")
    os.symlink(str(worktree), proc_dir / "fd" / "01")
    stray = _collect(stray_fd_root, [("WORKTREE", worktree)])
    assert stray["coverage"] == "COMPLETE"
    assert stray["processes"][0]["target_references"] == [
        {
            "target_id": _target_digest("WORKTREE", worktree),
            "evidence": ["CWD", "FD"],
        }
    ]


def test_t7_parse_variants_io_errors_and_recheck_races(tmp_path, monkeypatch):
    root = tmp_path / "proc"
    _make_boot(root)
    _add_proc(root, 10, stat_text="10 (python) S 0\n")
    _add_proc(root, 11, stat_text="12 (python) S 0 0 0 0\n")
    _add_proc(
        root,
        12,
        stat_text=_stat_text(12).replace(") S ", ") XX ", 1),
    )
    _add_proc(
        root,
        13,
        stat_text=_stat_text(13).replace(" S 0 ", " S x ", 1),
    )
    _add_proc(root, 14, status_text="Name:\tpython\n")
    _add_proc(
        root,
        15,
        status_text="Uid:\t0\t0\t0\t0\nUid:\t0\t0\t0\t0\n",
    )
    _add_proc(root, 16, status_text="Uid:\ta\tb\tc\td\n")
    _add_proc(root, 17, comm="bash", exe="/usr/bin/bash")
    malformed = _collect(root)
    codes = _omission_map(malformed)
    assert codes["STAT_MALFORMED"] >= 4
    assert codes["STATUS_MALFORMED"] >= 3
    assert [record["pid"] for record in malformed["processes"]] == [17]
    assert malformed["coverage"] == "PARTIAL"

    # OSError from the read and close syscalls becomes fixed safe evidence.
    io_root = tmp_path / "io"
    _make_boot(io_root)
    _add_proc(io_root, 20, start="20")
    real_open = os.open
    real_read = os.read
    real_close = os.close
    bad_fds: set[int] = set()

    def track_open(path, flags, *args, **kwargs):
        fd = real_open(path, flags, *args, **kwargs)
        if os.fspath(path).endswith("/20/stat"):
            bad_fds.add(fd)
        return fd

    def failing_read(fd: int, size: int) -> bytes:
        if fd in bad_fds:
            bad_fds.discard(fd)
            raise OSError("secret-read-error")
        return real_read(fd, size)

    with monkeypatch.context() as context:
        context.setattr(resource_audit.os, "open", track_open)
        context.setattr(resource_audit.os, "read", failing_read)
        read_error = _collect(io_root)
    assert "STAT_READ_FAILED" in _omission_map(read_error)
    assert read_error["processes"] == []

    def failing_close(fd: int) -> None:
        real_close(fd)
        raise OSError("secret-close-error")

    with monkeypatch.context() as context:
        context.setattr(resource_audit.os, "close", failing_close)
        close_error = _collect(io_root)
    assert close_error["coverage"] == "COMPLETE"
    assert [record["pid"] for record in close_error["processes"]] == [20]

    # Non-string readlink result is rejected without copying raw content.
    tricky_root = tmp_path / "tricky"
    _make_boot(tricky_root)
    _add_proc(tricky_root, 21, start="21")
    real_readlink = os.readlink

    def bytes_link(path, *args, **kwargs):
        if os.fspath(path).endswith("/21/exe"):
            return b"/usr/bin/python3.14"
        return real_readlink(path, *args, **kwargs)

    with monkeypatch.context() as context:
        context.setattr(resource_audit.os, "readlink", bytes_link)
        tricky = _collect(tricky_root)
    assert "EXE_READ_FAILED" in _omission_map(tricky)
    assert tricky["processes"][0]["executable"] == "python3.14"

    # Relationship fields changing between stat reads are retained unresolved.
    unstable_root = tmp_path / "unstable"
    _make_boot(unstable_root)
    unstable_stat = _add_proc(unstable_root, 22, start="22", ppid=0, pgid=22) / "stat"
    stat_opens = 0

    def mutate_parent(path, flags, *args, **kwargs):
        nonlocal stat_opens
        if os.fspath(path) == str(unstable_stat):
            stat_opens += 1
            if stat_opens == 2:
                unstable_stat.write_text(_stat_text(22, ppid=1, pgid=22, start="22"))
        return real_open(path, flags, *args, **kwargs)

    with monkeypatch.context() as context:
        context.setattr(resource_audit.os, "open", mutate_parent)
        unstable = _collect(unstable_root)
    assert stat_opens >= 2
    assert "RELATIONSHIP_CHANGED" in _omission_map(unstable)
    record = unstable["processes"][0]
    assert record["relationships_complete"] is False
    assert record["parent"] is None
    assert record["group_leader"] is None

    # Self-parent is never treated as a verified relationship.
    self_root = tmp_path / "self-parent"
    _make_boot(self_root)
    _add_proc(self_root, 23, start="23", ppid=23, pgid=23)
    self_parent = _collect(self_root)
    assert "PARENT_UNRESOLVED" in _omission_map(self_parent)
    assert self_parent["processes"][0]["parent"] is None

    # Relationship fresh recheck rejects a changed start tick.
    recheck_root = tmp_path / "recheck-start"
    _make_boot(recheck_root)
    _add_proc(recheck_root, 30, start="20", ppid=31, pgid=30)
    parent_stat = _add_proc(recheck_root, 31, start="10", ppid=0, pgid=31) / "stat"
    parent_opens = 0

    def change_parent_start(path, flags, *args, **kwargs):
        nonlocal parent_opens
        if os.fspath(path) == str(parent_stat):
            parent_opens += 1
            if parent_opens == 3:
                parent_stat.write_text(_stat_text(31, start="11", ppid=0, pgid=31))
        return real_open(path, flags, *args, **kwargs)

    with monkeypatch.context() as context:
        context.setattr(resource_audit.os, "open", change_parent_start)
        rechecked = _collect(recheck_root)
    assert parent_opens >= 3
    by_pid = {record["pid"]: record for record in rechecked["processes"]}
    assert by_pid[30]["parent"] is None
    assert "PARENT_UNRESOLVED" in _omission_map(rechecked)


def test_budget_and_boot_failures_during_scan_and_resolution(tmp_path, monkeypatch):
    root = tmp_path / "proc"
    _make_boot(root)
    _add_proc(root, 40, start="40")
    boot_path = root / "sys" / "kernel" / "random" / "boot_id"
    boot_size = boot_path.stat().st_size

    mid_scan = _collect(root, limits={"max_input_bytes": boot_size})
    assert mid_scan["coverage"] == "PARTIAL"
    assert mid_scan["boot_id"] == BOOT_A
    assert mid_scan["processes"] == []
    assert _omission_map(mid_scan) == {"INPUT_BYTE_LIMIT": 1}

    real_open = os.open
    boot_opens = 0

    def fail_second_boot(path, flags, *args, **kwargs):
        nonlocal boot_opens
        if os.fspath(path) == str(boot_path):
            boot_opens += 1
            if boot_opens == 2:
                raise PermissionError("secret-boot-denied")
        return real_open(path, flags, *args, **kwargs)

    with monkeypatch.context() as context:
        context.setattr(resource_audit.os, "open", fail_second_boot)
        mid_scan_boot = _collect(root)
    assert boot_opens >= 2
    assert mid_scan_boot["coverage"] == "UNAVAILABLE"
    assert mid_scan_boot["boot_id"] == BOOT_A
    assert mid_scan_boot["processes"] == []
    assert _omission_map(mid_scan_boot) == {"BOOT_ID_UNAVAILABLE": 1}

    boot_opens = 0

    def fail_third_boot(path, flags, *args, **kwargs):
        nonlocal boot_opens
        if os.fspath(path) == str(boot_path):
            boot_opens += 1
            if boot_opens == 3:
                raise PermissionError("secret-boot-denied")
        return real_open(path, flags, *args, **kwargs)

    with monkeypatch.context() as context:
        context.setattr(resource_audit.os, "open", fail_third_boot)
        resolution_boot = _collect(root)
    assert boot_opens >= 3
    assert resolution_boot["coverage"] == "UNAVAILABLE"
    assert resolution_boot["processes"] == []
    assert _omission_map(resolution_boot) == {"BOOT_ID_UNAVAILABLE": 1}

    # Boot change during relationship resolution marks links unresolved.
    race_root = tmp_path / "boot-resolution-race"
    _make_boot(race_root)
    _add_proc(race_root, 50, start="20", ppid=51, pgid=51)
    _add_proc(race_root, 51, start="10", ppid=0, pgid=51)
    race_boot = race_root / "sys" / "kernel" / "random" / "boot_id"
    race_opens = 0

    def change_resolution_boot(path, flags, *args, **kwargs):
        nonlocal race_opens
        if os.fspath(path) == str(race_boot):
            race_opens += 1
            if race_opens == 4:
                raise_resource = real_open(path, flags, *args, **kwargs)
                os.lseek(raise_resource, 0, os.SEEK_SET)
                return raise_resource
        return real_open(path, flags, *args, **kwargs)

    # Simpler: rewrite the boot file before the relationship recheck read.
    race_boot.write_text(BOOT_A + "\n")
    race_opens = 0

    def rewrite_boot_on_resolution(path, flags, *args, **kwargs):
        nonlocal race_opens
        if os.fspath(path) == str(race_boot):
            race_opens += 1
            if race_opens == 4:
                race_boot.write_text(BOOT_B + "\n")
        return real_open(path, flags, *args, **kwargs)

    with monkeypatch.context() as context:
        context.setattr(resource_audit.os, "open", rewrite_boot_on_resolution)
        boot_race = _collect(race_root)
    assert race_opens >= 4
    assert boot_race["coverage"] == "PARTIAL"
    assert "BOOT_ID_CHANGED" in _omission_map(boot_race)
    assert any(
        record["relationships_complete"] is False
        for record in boot_race["processes"]
    )

    # Budget exhaustion during a parent recheck aborts remaining links.
    budget_root = tmp_path / "budget-resolution"
    _make_boot(budget_root)
    _add_proc(budget_root, 60, start="20", ppid=61, pgid=60)
    _add_proc(budget_root, 61, start="10", ppid=0, pgid=61)
    real_read_regular = resource_audit._ScanBudget.read_regular
    budget_boot_reads = 0

    def exhaust_boot(budget_self, path, *args, **kwargs):
        nonlocal budget_boot_reads
        if str(path).endswith("random/boot_id"):
            budget_boot_reads += 1
            if budget_boot_reads == 4:
                raise resource_audit._BudgetExhausted("INPUT_BYTE_LIMIT")
        return real_read_regular(budget_self, path, *args, **kwargs)

    with monkeypatch.context() as context:
        context.setattr(resource_audit._ScanBudget, "read_regular", exhaust_boot)
        budget_race = _collect(budget_root)
    assert budget_boot_reads >= 4
    assert budget_race["coverage"] == "PARTIAL"
    assert "INPUT_BYTE_LIMIT" in _omission_map(budget_race)
    assert "GROUP_LEADER_UNRESOLVED" in _omission_map(budget_race)
    assert all(
        record["relationships_complete"] is False
        for record in budget_race["processes"]
    )

    # Unexpected resolution failure is converted to safe evidence.
    secret = "SECRET-RESOLUTION-ERROR"
    with monkeypatch.context() as context:
        context.setattr(
            resource_audit,
            "_resolve_relationships",
            lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError(secret)),
        )
        internal = _collect(root)
    assert internal["coverage"] == "PARTIAL"
    assert "PROC_SCAN_ERROR" in _omission_map(internal)
    assert secret not in _compact(internal)


def test_comparison_schema_edge_cases_and_unavailable_observations(
    tmp_path, monkeypatch
):
    root, worktree = _complete_root(tmp_path, count=2)
    observation = _collect(root, [("WORKTREE", worktree)])
    second = copy.deepcopy(observation)

    def expect_invalid(variant: object) -> None:
        with pytest.raises(ValueError) as excinfo:
            compare_process_observations(variant, second)
        assert "raw" not in str(excinfo.value)

    v = copy.deepcopy(observation)
    v["coverage"] = "UNKNOWN"
    expect_invalid(v)
    v = copy.deepcopy(observation)
    v["boot_id"] = "bad boot id"
    expect_invalid(v)
    v = copy.deepcopy(observation)
    v["coverage"] = "PARTIAL"
    v["boot_id"] = None
    v["omissions"] = [{"reason_code": "PROC_UNAVAILABLE", "count": 1}]
    expect_invalid(v)
    v = copy.deepcopy(observation)
    v["started_utc"] = "2025-13-99T25:61:61.000000Z"
    expect_invalid(v)
    v = copy.deepcopy(observation)
    v["limits"] = {"max_elapsed_ms": 2000}
    expect_invalid(v)
    v = copy.deepcopy(observation)
    v["limits"]["max_pids"] = True
    expect_invalid(v)
    v = copy.deepcopy(observation)
    v["omissions"] = {}
    expect_invalid(v)
    v = copy.deepcopy(observation)
    v["omissions"] = [
        {"reason_code": f"CODE_{index:02d}", "count": 1} for index in range(33)
    ]
    v["coverage"] = "PARTIAL"
    expect_invalid(v)
    v = copy.deepcopy(observation)
    v["omissions"] = [{"bad": 1}]
    v["coverage"] = "PARTIAL"
    expect_invalid(v)
    v = copy.deepcopy(observation)
    v["targets"] = {}
    expect_invalid(v)
    v = copy.deepcopy(observation)
    v["targets"] = [{"kind": "WORKTREE"}]
    expect_invalid(v)
    v = copy.deepcopy(observation)
    v["targets"] = [
        {"kind": "BAD", "digest": "0" * 64},
    ]
    expect_invalid(v)
    v = copy.deepcopy(observation)
    v["targets"] = observation["targets"] + [dict(observation["targets"][0])]
    expect_invalid(v)
    v = copy.deepcopy(observation)
    v["processes"] = {}
    expect_invalid(v)
    v = copy.deepcopy(observation)
    v["processes"] = list(reversed(v["processes"]))
    expect_invalid(v)
    v = copy.deepcopy(observation)
    v["processes"][0] = "not-a-record"
    expect_invalid(v)
    v = copy.deepcopy(observation)
    v["processes"][0]["pid"] = 0
    expect_invalid(v)
    v = copy.deepcopy(observation)
    v["processes"][0]["start_ticks"] = "bad"
    expect_invalid(v)
    v = copy.deepcopy(observation)
    v["processes"][0]["ppid"] = "0"
    expect_invalid(v)
    v = copy.deepcopy(observation)
    v["processes"][0]["boot_id"] = BOOT_B
    expect_invalid(v)
    v = copy.deepcopy(observation)
    v["processes"][0]["references_complete"] = "yes"
    expect_invalid(v)
    v = copy.deepcopy(observation)
    v["processes"][0]["target_references"] = {}
    expect_invalid(v)
    v = copy.deepcopy(observation)
    v["processes"][0]["target_references"] = [{"bad": 1}]
    expect_invalid(v)
    v = copy.deepcopy(observation)
    v["processes"][0]["target_references"][0]["evidence"] = []
    expect_invalid(v)
    v = copy.deepcopy(observation)
    v["processes"][0]["target_references"][0]["evidence"] = ["BAD"]
    expect_invalid(v)
    v = copy.deepcopy(observation)
    v["processes"][0]["target_references"] = [
        {"target_id": observation["targets"][0]["digest"], "evidence": ["CWD"]},
        {"target_id": observation["targets"][0]["digest"], "evidence": ["FD"]},
    ]
    expect_invalid(v)
    v = copy.deepcopy(observation)
    v["processes"][0]["group_leader"] = None
    expect_invalid(v)
    v = copy.deepcopy(observation)
    v["processes"][0]["parent"] = {"pid": 0, "boot_id": BOOT_A, "start_ticks": "1"}
    expect_invalid(v)
    v = copy.deepcopy(observation)
    v["processes"][0]["parent"] = {
        "pid": observation["processes"][0]["pid"],
        "boot_id": BOOT_B,
        "start_ticks": "1",
    }
    expect_invalid(v)
    v = copy.deepcopy(observation)
    v["processes"][0]["parent"] = {
        "pid": observation["processes"][0]["pid"],
        "boot_id": BOOT_A,
        "start_ticks": "01",
    }
    expect_invalid(v)
    v = copy.deepcopy(observation)
    v["processes"][0]["parent"] = {
        "pid": observation["processes"][0]["pid"],
        "boot_id": BOOT_A,
        "start_ticks": "1",
        "extra": True,
    }
    expect_invalid(v)

    # Same boot and UTC order but overlapping monotonic captures is malformed.
    before = _collect(
        root,
        [("WORKTREE", worktree)],
        monotonic=2000,
        utc_moment=datetime(2025, 1, 2, 3, 4, 1, tzinfo=UTC),
    )
    after = _collect(
        root,
        [("WORKTREE", worktree)],
        monotonic=1000,
        utc_moment=datetime(2025, 1, 2, 3, 4, 2, tzinfo=UTC),
    )
    with pytest.raises(ValueError):
        compare_process_observations(before, after)

    # A valid unavailable observation remains a comparable input.
    unavailable_root = tmp_path / "unavailable"
    unavailable_root.mkdir()
    unavailable = _collect(
        unavailable_root,
        [("WORKTREE", worktree)],
        monotonic=3000,
        utc_moment=datetime(2025, 1, 2, 3, 4, 3, tzinfo=UTC),
    )
    assert unavailable["coverage"] == "UNAVAILABLE"
    available_before = _collect(
        root,
        [("WORKTREE", worktree)],
        monotonic=1000,
        utc_moment=datetime(2025, 1, 2, 3, 4, 1, tzinfo=UTC),
    )
    compared = compare_process_observations(available_before, unavailable)
    assert compared["coverage"] == "UNAVAILABLE"
    assert compared["confirmed_removed"] == {}
    baseline_key = next(iter(compared["pre_existing"]))
    assert compared["uncertain"][baseline_key]["reason_codes"] == [
        "BOOT_ID_UNAVAILABLE",
        "FINAL_INCOMPLETE",
    ]

    # Omission helper ignores non-positive counts and unknown codes.
    omissions = _Omissions()
    omissions.add("ELAPSED_LIMIT", 0)
    omissions.add("ELAPSED_LIMIT", -1)
    omissions.add("ELAPSED_LIMIT", True)
    assert not omissions
    omissions.add("NOT_A_CODE")
    assert omissions.as_list() == [{"reason_code": "OTHER", "count": 1}]


# ---------------------------------------------------------------------------
# N1-N6: correction-cycle 1 bounded enumeration, finalization, links, validation
# ---------------------------------------------------------------------------


class _FakeEntry:
    def __init__(self, name: str) -> None:
        self.name = name


class _FakeScandir:
    def __init__(self, names: list[str], log: list[str] | None = None) -> None:
        self._names = names
        self._log = log

    def __enter__(self):
        names = self._names
        log = self._log

        class Iterator:
            def __init__(self) -> None:
                self.index = 0

            def __iter__(self):
                return self

            def __next__(self):
                if self.index >= len(names):
                    raise StopIteration
                name = names[self.index]
                self.index += 1
                if log is not None:
                    log.append(name)
                return _FakeEntry(name)

        return Iterator()

    def __exit__(self, *exc):
        return False


def test_n1_bounded_pid_stream_exact_over_sentinel_and_raw_entry_limit(
    tmp_path, monkeypatch
):
    root = tmp_path / "proc"
    _make_boot(root)
    for pid in (10, 20, 30):
        _add_proc(root, pid, start=str(100 + pid))
    real_scandir = os.scandir
    log: list[str] = []

    def fake_scandir(path="."):
        text = os.fspath(path)
        if text == str(root):
            return _FakeScandir(
                ["sys", "20", "10"],
                log,
            )
        return real_scandir(path)

    with monkeypatch.context() as context:
        context.setattr(resource_audit.os, "scandir", fake_scandir)
        exact = _collect(root, limits={"max_pids": 2})
    assert log == ["sys", "20", "10"]
    assert exact["coverage"] == "COMPLETE"
    assert exact["omissions"] == []
    assert [record["pid"] for record in exact["processes"]] == [10, 20]
    assert _compact_size(exact) <= exact["limits"]["max_output_bytes"]

    over_log: list[str] = []
    stream = ["30", "10", "20", "40", "50", "60"]

    def over_scandir(path="."):
        text = os.fspath(path)
        if text == str(root):
            return _FakeScandir(stream, over_log)
        return real_scandir(path)

    with monkeypatch.context() as context:
        context.setattr(resource_audit.os, "scandir", over_scandir)
        over = _collect(root, limits={"max_pids": 2})
    assert over_log == ["30", "10", "20"]
    assert over["coverage"] == "PARTIAL"
    assert [record["pid"] for record in over["processes"]] == [10, 30]
    assert _omission_map(over)["PID_LIMIT"] == 1
    assert "40" not in over_log and "50" not in over_log

    raw_log: list[str] = []
    raw_stream = ["10"] + [f"noise-{index}" for index in range(130)]

    def raw_scandir(path="."):
        text = os.fspath(path)
        if text == str(root):
            return _FakeScandir(raw_stream, raw_log)
        return real_scandir(path)

    root_only_10 = tmp_path / "proc-raw"
    _make_boot(root_only_10)
    _add_proc(root_only_10, 10, start="110")

    def raw_scandir_10(path="."):
        text = os.fspath(path)
        if text == str(root_only_10):
            return _FakeScandir(raw_stream, raw_log)
        return real_scandir(path)

    with monkeypatch.context() as context:
        context.setattr(resource_audit.os, "scandir", raw_scandir_10)
        raw = _collect(root_only_10, limits={"max_pids": 1})
    assert len(raw_log) == 1 + 128 + 1
    assert raw["coverage"] == "PARTIAL"
    assert [record["pid"] for record in raw["processes"]] == [10]
    assert _omission_map(raw)["PROC_ENTRY_LIMIT"] == 1
    assert "PROC_ENTRY_LIMIT" not in _omission_map(raw) or raw_log[-1] in raw_stream


def test_n1_bound_fd_references_and_overlong_names(tmp_path, monkeypatch):
    root = tmp_path / "proc"
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    _make_boot(root)
    _add_proc(root, 10, start="110", cwd=str(worktree), fds=(str(worktree),))
    real_scandir = os.scandir
    fd_dir = root / "10" / "fd"
    log: list[str] = []
    names = [f"noise-{index}" for index in range(65)] + ["0"]

    def fake_scandir(path="."):
        text = os.fspath(path)
        if text == str(fd_dir):
            return _FakeScandir(names, log)
        return real_scandir(path)

    with monkeypatch.context() as context:
        context.setattr(resource_audit.os, "scandir", fake_scandir)
        observation = _collect(root, [("WORKTREE", worktree)])
    assert len(log) == 65
    assert "0" not in log
    assert observation["coverage"] == "PARTIAL"
    record = observation["processes"][0]
    assert record["references_complete"] is False
    assert "FD_LINK_LIMIT" in _omission_map(observation)
    assert record["target_references"] == [
        {"target_id": _target_digest("WORKTREE", worktree), "evidence": ["CWD"]}
    ]

    overlong_root = tmp_path / "proc-overlong"
    _make_boot(overlong_root)
    _add_proc(overlong_root, 10, start="110", cwd=str(worktree), fds=(str(worktree),))
    overlong_fd_dir = overlong_root / "10" / "fd"
    overlong_log: list[str] = []
    overlong_names = ["9" * 5000, "0"]

    def overlong_scandir(path="."):
        text = os.fspath(path)
        if text == str(overlong_fd_dir):
            return _FakeScandir(overlong_names, overlong_log)
        return real_scandir(path)

    with monkeypatch.context() as context:
        context.setattr(resource_audit.os, "scandir", overlong_scandir)
        clean = _collect(overlong_root, [("WORKTREE", worktree)])
    assert overlong_log == overlong_names
    assert clean["coverage"] == "COMPLETE"
    assert clean["processes"][0]["references_complete"] is True
    cell_serialized = _compact(clean)
    assert "9" * 100 not in cell_serialized
    assert clean["processes"][0]["target_references"] == [
        {
            "target_id": _target_digest("WORKTREE", worktree),
            "evidence": ["CWD", "FD"],
        }
    ]

    overlong_pid_root = tmp_path / "proc-overlong-pid"
    _make_boot(overlong_pid_root)
    _add_proc(overlong_pid_root, 10, start="110")
    pid_log: list[str] = []

    def overlong_pid_scandir(path="."):
        text = os.fspath(path)
        if text == str(overlong_pid_root):
            return _FakeScandir(["9" * 5000, "10"], pid_log)
        return real_scandir(path)

    with monkeypatch.context() as context:
        context.setattr(resource_audit.os, "scandir", overlong_pid_scandir)
        pid_clean = _collect(overlong_pid_root)
    assert pid_log == ["9" * 5000, "10"]
    assert pid_clean["coverage"] == "COMPLETE"
    assert [record["pid"] for record in pid_clean["processes"]] == [10]
    assert "PROC_SCAN_ERROR" not in _omission_map(pid_clean)


def test_n1_repeated_target_iterator_is_bounded_before_proc_reads(
    tmp_path, monkeypatch
):
    root = tmp_path / "proc"
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    _make_boot(root)
    _add_proc(root, 10, start="110")

    class RepeatedTargets:
        def __init__(self) -> None:
            self.requests = 0

        def __iter__(self):
            return self

        def __next__(self):
            self.requests += 1
            if self.requests > 2000:
                raise AssertionError("target iterable was not bounded")
            return ("WORKTREE", str(worktree))

    touched: list[str] = []

    def forbidden(name):
        def inner(*args, **kwargs):
            touched.append(name)
            raise AssertionError(f"proc access before target rejection: {name}")

        return inner

    targets = RepeatedTargets()
    with monkeypatch.context() as context:
        context.setattr(resource_audit.os, "open", forbidden("open"))
        context.setattr(resource_audit.os, "listdir", forbidden("listdir"))
        context.setattr(resource_audit.os, "scandir", forbidden("scandir"))
        context.setattr(resource_audit.os, "readlink", forbidden("readlink"))
        with pytest.raises(ValueError) as excinfo:
            _collect(
                root,
                targets,
                limits={"max_output_bytes": 4096},
            )
    assert 1 < targets.requests <= 64
    assert touched == []
    assert str(worktree) not in str(excinfo.value)


def test_n2_fitting_and_final_capture_elapsed_boundaries(tmp_path, monkeypatch):
    root = tmp_path / "proc"
    _make_boot(root)
    _add_proc(root, 10, start="110")

    now = [0]
    events: list[str] = []

    def monotonic_clock() -> int:
        events.append("mono")
        return now[0]

    def utc_clock():
        events.append("utc")
        return UTC_TIME

    original_fit = resource_audit._fit_output_budget

    def advance_on_fitting(*args, **kwargs):
        events.append("fit")
        now[0] = 5_000_000
        return original_fit(*args, **kwargs)

    with monkeypatch.context() as context:
        context.setattr(resource_audit, "_fit_output_budget", advance_on_fitting)
        fitting_elapsed = _collect(
            root,
            limits={"max_elapsed_ms": 1},
            monotonic_ns=monotonic_clock,
            utc_now=utc_clock,
        )
    assert "fit" in events
    assert events.index("fit") < len(events)
    assert fitting_elapsed["coverage"] == "PARTIAL"
    assert _omission_map(fitting_elapsed)["ELAPSED_LIMIT"] == 1
    assert fitting_elapsed["ended_monotonic_ns"] >= 5_000_000
    assert _compact_size(fitting_elapsed) <= fitting_elapsed["limits"]["max_output_bytes"]

    # Separate boundary: advance the shared monotonic state during final UTC capture.
    now[0] = 0
    events.clear()
    utc_calls = [0]

    def final_utc_clock():
        utc_calls[0] += 1
        events.append("utc")
        if utc_calls[0] == 2:
            now[0] = 6_000_000
            return datetime(2025, 1, 2, 3, 4, 6, 123456, tzinfo=UTC)
        return UTC_TIME

    final_elapsed = _collect(
        root,
        limits={"max_elapsed_ms": 1},
        monotonic_ns=monotonic_clock,
        utc_now=final_utc_clock,
    )
    assert utc_calls[0] == 2
    assert final_elapsed["coverage"] == "PARTIAL"
    assert _omission_map(final_elapsed)["ELAPSED_LIMIT"] == 1
    assert final_elapsed["ended_utc"] == "2025-01-02T03:04:06.123456Z"
    assert final_elapsed["ended_monotonic_ns"] >= 6_000_000
    assert events.index("utc") < len(events)
    assert events[-1] == "mono"
    assert _compact_size(final_elapsed) <= final_elapsed["limits"]["max_output_bytes"]

    exact_now = [0]
    calls = [0]

    def exact_clock():
        calls[0] += 1
        return 0 if calls[0] == 1 else 1_000_000

    with monkeypatch.context() as context:
        context.setattr(resource_audit, "_fit_output_budget", original_fit)
        exact = _collect(
            root,
            limits={"max_elapsed_ms": 1},
            monotonic_ns=exact_clock,
        )
    assert exact_now == [0]
    assert exact["coverage"] == "COMPLETE"
    assert exact["omissions"] == []
    assert exact["ended_monotonic_ns"] == 1_000_000


def test_n3_trimming_reconciles_links_and_preserves_reasons(tmp_path, monkeypatch):
    root = tmp_path / "proc"
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    _make_boot(root)
    child_pid = 100
    parent_pid = 120
    for pid in range(child_pid, parent_pid + 1):
        if pid == child_pid:
            _add_proc(
                root,
                pid,
                start=str(100 + pid),
                ppid=parent_pid,
                pgid=parent_pid,
                cwd=str(worktree),
            )
        elif pid == parent_pid:
            _add_proc(
                root,
                pid,
                start=str(100 + pid),
                ppid=0,
                pgid=pid,
                session=pid,
                cwd=str(worktree),
            )
        else:
            _add_proc(
                root,
                pid,
                start=str(100 + pid),
                ppid=0,
                pgid=pid,
                session=pid,
                cwd=str(worktree),
            )

    full = _collect(root, [("WORKTREE", worktree)])
    assert full["coverage"] == "COMPLETE"
    assert len(full["processes"]) == parent_pid - child_pid + 1
    assert _compact_size(full) > 4096

    trimmed = _collect(
        root,
        [("WORKTREE", worktree)],
        limits={"max_output_bytes": 4096},
    )
    assert trimmed["coverage"] == "PARTIAL"
    assert _compact_size(trimmed) <= 4096
    by_pid = {record["pid"]: record for record in trimmed["processes"]}
    assert child_pid in by_pid
    assert parent_pid not in by_pid
    child = by_pid[child_pid]
    assert child["ppid"] == parent_pid
    assert child["pgid"] == parent_pid
    assert child["parent"] is None
    assert child["group_leader"] is None
    assert child["relationships_complete"] is False
    omissions = _omission_map(trimmed)
    assert omissions["OUTPUT_BYTE_LIMIT"] >= 2
    assert omissions["PARENT_UNRESOLVED"] >= 1
    assert omissions["GROUP_LEADER_UNRESOLVED"] >= 1
    assert str(worktree) not in _compact(trimmed)
    comparison = compare_process_observations(trimmed, trimmed)
    assert comparison["coverage"] == "PARTIAL"
    child_key = _identity_key(child)
    assert child_key in comparison["surviving"]

    larger = _collect(
        root,
        [("WORKTREE", worktree)],
        limits={"max_output_bytes": 65536},
    )
    assert larger["coverage"] == "COMPLETE"
    larger_by_pid = {record["pid"]: record for record in larger["processes"]}
    parent_record = larger_by_pid[parent_pid]
    larger_child = larger_by_pid[child_pid]
    parent_identity = {
        "pid": parent_pid,
        "boot_id": parent_record["boot_id"],
        "start_ticks": parent_record["start_ticks"],
    }
    assert larger_child["parent"] == parent_identity
    assert larger_child["group_leader"] == parent_identity
    assert larger_child["relationships_complete"] is True
    assert larger_child["references_complete"] is True

    # Empty-process fallback keeps earlier omissions instead of erasing them.
    missing_parent_root = tmp_path / "missing-parent"
    _make_boot(missing_parent_root)
    _add_proc(missing_parent_root, 5, start="25", ppid=999, pgid=5)
    clock_now = [0]
    original_fit = resource_audit._fit_output_budget

    def expire_on_fit(*args, **kwargs):
        clock_now[0] = 5_000_000
        return original_fit(*args, **kwargs)

    with monkeypatch.context() as context:
        context.setattr(resource_audit, "_fit_output_budget", expire_on_fit)
        fallback = _collect(
            missing_parent_root,
            limits={"max_elapsed_ms": 1, "max_output_bytes": 4096},
            monotonic_ns=lambda: clock_now[0],
        )
    assert fallback["coverage"] == "PARTIAL"
    assert fallback["processes"] == []
    fallback_codes = _omission_map(fallback)
    assert "PARENT_UNRESOLVED" in fallback_codes
    assert "ELAPSED_LIMIT" in fallback_codes
    assert _compact_size(fallback) <= 4096

    # A final timestamp growing past the provisional size triggers a second
    # bounded trim without losing already recorded reasons.
    rising_calls = [0]

    def rising_clock():
        rising_calls[0] += 1
        return 0 if rising_calls[0] == 1 else 1_000_000_000

    rising_full = _collect(
        root,
        [("WORKTREE", worktree)],
        monotonic_ns=rising_clock,
    )
    final_full_size = _compact_size(rising_full)
    assert rising_full["coverage"] == "COMPLETE"
    second_trim = _collect(
        root,
        [("WORKTREE", worktree)],
        limits={"max_output_bytes": final_full_size - 1},
        monotonic_ns=rising_clock,
    )
    assert second_trim["coverage"] == "PARTIAL"
    assert len(second_trim["processes"]) < len(rising_full["processes"])
    assert _omission_map(second_trim)["OUTPUT_BYTE_LIMIT"] >= 1
    assert _compact_size(second_trim) <= final_full_size - 1
    assert second_trim["ended_monotonic_ns"] == 1_000_000_000


def test_n4_shared_target_is_rechecked_for_each_relationship_link(
    tmp_path, monkeypatch
):
    root = tmp_path / "proc"
    _make_boot(root)
    _add_proc(root, 30, start="30", ppid=31, pgid=31)
    target_stat = _add_proc(root, 31, start="10", ppid=0, pgid=31) / "stat"
    boot_path = root / "sys" / "kernel" / "random" / "boot_id"
    real_open = os.open
    opens: dict[str, int] = {}

    def change_after_first_link_check(path, flags, *args, **kwargs):
        text = os.fspath(path)
        opens[text] = opens.get(text, 0) + 1
        if text == str(target_stat) and opens[text] == 4:
            target_stat.write_text(
                _stat_text(31, start="11", ppid=0, pgid=31)
            )
        return real_open(path, flags, *args, **kwargs)

    with monkeypatch.context() as context:
        context.setattr(resource_audit.os, "open", change_after_first_link_check)
        raced = _collect(root)
    stat_opens = opens.get(str(target_stat), 0)
    boot_opens = opens.get(str(boot_path), 0)
    assert stat_opens >= 4
    assert boot_opens >= 5
    assert raced["coverage"] == "PARTIAL"
    by_pid = {record["pid"]: record for record in raced["processes"]}
    child = by_pid[30]
    assert child["parent"] == {
        "pid": 31,
        "boot_id": BOOT_A,
        "start_ticks": "10",
    }
    assert child["group_leader"] is None
    assert child["relationships_complete"] is False
    codes = _omission_map(raced)
    assert "GROUP_LEADER_UNRESOLVED" in codes
    assert "IDENTITY_CHANGED" in codes

    stable_root = tmp_path / "stable"
    _make_boot(stable_root)
    _add_proc(stable_root, 30, start="30", ppid=31, pgid=31)
    _add_proc(stable_root, 31, start="10", ppid=0, pgid=31)
    stable = _collect(stable_root)
    assert stable["coverage"] == "COMPLETE"
    stable_child = {record["pid"]: record for record in stable["processes"]}[30]
    expected = {"pid": 31, "boot_id": BOOT_A, "start_ticks": "10"}
    assert stable_child["parent"] == expected
    assert stable_child["group_leader"] == expected
    assert stable_child["relationships_complete"] is True


def test_n5_observation_bounds_are_validated_before_classification(
    tmp_path, monkeypatch
):
    root = tmp_path / "proc"
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    _make_boot(root)
    for index in range(20):
        _add_proc(
            root,
            100 + index,
            start=str(100 + index),
            cwd=str(worktree),
        )
    observation = _collect(root, [("WORKTREE", worktree)])
    assert observation["coverage"] == "COMPLETE"
    assert len(observation["processes"]) == 20
    actual_output_size = _compact_size(observation)
    assert actual_output_size > 4096

    after_root = tmp_path / "after"
    _make_boot(after_root)
    after = _collect(
        after_root,
        [("WORKTREE", worktree)],
        monotonic=3_000_000_000,
        utc_moment=datetime(2025, 1, 2, 3, 4, 6, 123456, tzinfo=UTC),
    )
    assert after["coverage"] == "COMPLETE"

    def forbidden(*args, **kwargs):
        raise AssertionError("comparison validation must not read proc")

    def expect_invalid(candidate: object) -> None:
        with pytest.raises(ValueError) as excinfo:
            compare_process_observations(candidate, after)
        assert str(excinfo.value) == "INVALID_OBSERVATION"

    over_pids = copy.deepcopy(observation)
    over_pids["limits"]["max_pids"] = len(observation["processes"]) - 1
    over_output = copy.deepcopy(observation)
    new_output_limit = max(4096, actual_output_size - 256)
    over_output["limits"]["max_output_bytes"] = new_output_limit
    assert _compact_size(over_output) > new_output_limit
    over_duration = copy.deepcopy(observation)
    limit_ns = over_duration["limits"]["max_elapsed_ms"] * 1_000_000
    over_duration["ended_monotonic_ns"] = (
        over_duration["started_monotonic_ns"] + limit_ns + 1
    )

    with monkeypatch.context() as context:
        context.setattr(resource_audit.os, "open", forbidden)
        context.setattr(resource_audit.os, "listdir", forbidden)
        context.setattr(resource_audit.os, "scandir", forbidden)
        context.setattr(resource_audit.os, "readlink", forbidden)
        for candidate in (over_pids, over_output, over_duration):
            expect_invalid(candidate)

        exact_pids = copy.deepcopy(observation)
        exact_pids["limits"]["max_pids"] = len(observation["processes"])
        exact_pids_result = compare_process_observations(exact_pids, after)
        assert exact_pids_result["coverage"] == "COMPLETE"

        exact_output = copy.deepcopy(observation)
        exact_limit = actual_output_size
        for _ in range(10):
            exact_output["limits"]["max_output_bytes"] = exact_limit
            measured = _compact_size(exact_output)
            if measured == exact_limit:
                break
            exact_limit = measured
        assert _compact_size(exact_output) == exact_limit
        exact_output_result = compare_process_observations(exact_output, after)
        assert exact_output_result["coverage"] == "COMPLETE"

        exact_duration = copy.deepcopy(observation)
        exact_duration["ended_monotonic_ns"] = (
            exact_duration["started_monotonic_ns"] + limit_ns
        )
        exact_duration_result = compare_process_observations(
            exact_duration, after
        )
        assert exact_duration_result["coverage"] == "COMPLETE"

    for secret in ("SECRET-BOUND-MARKER",):
        for candidate in (over_pids, over_output, over_duration):
            with pytest.raises(ValueError) as excinfo:
                compare_process_observations(candidate, after)
            assert secret not in str(excinfo.value)


def test_n6_malformed_coverage_raises_value_error_in_each_argument(
    tmp_path, monkeypatch
):
    root = tmp_path / "proc"
    _make_boot(root)
    _add_proc(root, 10, start="110")
    complete = _collect(
        root,
        monotonic=1000,
        utc_moment=datetime(2025, 1, 2, 3, 4, 1, tzinfo=UTC),
    )
    partial_root = tmp_path / "partial"
    _make_boot(partial_root)
    _add_proc(partial_root, 20, start="120", ppid=999, pgid=20)
    partial = _collect(
        partial_root,
        monotonic=2000,
        utc_moment=datetime(2025, 1, 2, 3, 4, 2, tzinfo=UTC),
    )
    unavailable_root = tmp_path / "unavailable"
    unavailable_root.mkdir()
    unavailable = _collect(
        unavailable_root,
        monotonic=3000,
        utc_moment=datetime(2025, 1, 2, 3, 4, 3, tzinfo=UTC),
    )
    assert complete["coverage"] == "COMPLETE"
    assert partial["coverage"] == "PARTIAL"
    assert unavailable["coverage"] == "UNAVAILABLE"

    valid_complete = compare_process_observations(complete, complete)
    assert valid_complete["coverage"] == "COMPLETE"
    valid_partial = compare_process_observations(complete, partial)
    assert valid_partial["coverage"] == "PARTIAL"
    valid_unavailable = compare_process_observations(complete, unavailable)
    assert valid_unavailable["coverage"] == "UNAVAILABLE"
    valid_partial_baseline = compare_process_observations(partial, partial)
    assert valid_partial_baseline["coverage"] == "PARTIAL"
    valid_unavailable_later = compare_process_observations(
        unavailable, copy.deepcopy(unavailable)
    )
    assert valid_unavailable_later["coverage"] == "UNAVAILABLE"

    def forbidden(*args, **kwargs):
        raise AssertionError("comparison validation must not read proc")

    with monkeypatch.context() as context:
        context.setattr(resource_audit.os, "open", forbidden)
        context.setattr(resource_audit.os, "listdir", forbidden)
        context.setattr(resource_audit.os, "scandir", forbidden)
        context.setattr(resource_audit.os, "readlink", forbidden)
        for bad in ([], {}, {"x": 1}):
            before_bad = copy.deepcopy(complete)
            before_bad["coverage"] = bad
            with pytest.raises(ValueError) as excinfo:
                compare_process_observations(before_bad, complete)
            assert str(excinfo.value) == "INVALID_OBSERVATION"
            after_bad = copy.deepcopy(complete)
            after_bad["coverage"] = bad
            with pytest.raises(ValueError) as excinfo:
                compare_process_observations(complete, after_bad)
            assert str(excinfo.value) == "INVALID_OBSERVATION"


# ---------------------------------------------------------------------------
# C1-C3: correction-cycle 2 finalization deadline, unique PIDs, bounded input
# ---------------------------------------------------------------------------


def test_c1_final_clock_crossing_during_final_sizing_and_validation(
    tmp_path, monkeypatch
):
    late_utc = datetime(2025, 1, 2, 3, 4, 6, 123456, tzinfo=UTC)
    after_utc = datetime(2025, 1, 2, 3, 4, 10, 123456, tzinfo=UTC)

    normal_root = tmp_path / "normal"
    _make_boot(normal_root)
    _add_proc(normal_root, 10, start="110", ppid=0, pgid=0, session=0)

    empty_root = tmp_path / "empty-prefix"
    _make_boot(empty_root)

    unavailable_root = tmp_path / "unavailable"
    unavailable_root.mkdir()

    original_validate = resource_audit._validate_observation
    for root, expected_unavailable in (
        (normal_root, False),
        (empty_root, False),
        (unavailable_root, True),
    ):
        now = [0]
        hooked: list[bool] = []

        def utc_clock():
            return late_utc if now[0] > 0 else UTC_TIME

        def hook_validate(observation):
            if not hooked:
                hooked.append(True)
                now[0] = 5_000_000
            return original_validate(observation)

        with monkeypatch.context() as context:
            context.setattr(resource_audit, "_validate_observation", hook_validate)
            observation = _collect(
                root,
                limits={"max_elapsed_ms": 1},
                monotonic_ns=lambda: now[0],
                utc_now=utc_clock,
            )
        assert hooked
        if expected_unavailable:
            assert observation["coverage"] == "UNAVAILABLE"
        else:
            assert observation["coverage"] != "COMPLETE"
        assert _omission_map(observation).get("ELAPSED_LIMIT", 0) >= 1
        assert observation["ended_monotonic_ns"] >= 5_000_000
        assert observation["ended_utc"] == "2025-01-02T03:04:06.123456Z"
        assert _compact_size(observation) <= observation["limits"]["max_output_bytes"]
        assert compare_process_observations(
            observation,
            _collect(
                root,
                limits={"max_elapsed_ms": 1},
                monotonic=6_000_000,
                utc_moment=after_utc,
            ),
        )["version"] == 1

    # No-delay and inclusive exact-limit COMPLETE controls.
    no_delay = _collect(
        normal_root,
        limits={"max_elapsed_ms": 1},
        monotonic=0,
    )
    assert no_delay["coverage"] == "COMPLETE"
    assert no_delay["omissions"] == []
    exact_calls = [0]

    def exact_clock():
        exact_calls[0] += 1
        return 0 if exact_calls[0] == 1 else 1_000_000

    exact = _collect(
        normal_root,
        limits={"max_elapsed_ms": 1},
        monotonic_ns=exact_clock,
    )
    assert exact["coverage"] == "COMPLETE"
    assert exact["omissions"] == []
    assert exact["ended_monotonic_ns"] == 1_000_000

    def failing_utc():
        raise RuntimeError("SECRET-CLOCK-ERROR")

    for bad_monotonic in ("SECRET-CLOCK-ERROR", -1, resource_audit._MAX_MONOTONIC_NS + 1):
        with pytest.raises(ValueError) as bad_monotonic_error:
            _collect(
                normal_root,
                monotonic_ns=_constant_clock(bad_monotonic),
            )
        assert str(bad_monotonic_error.value) == "INVALID_CLOCK_VALUE"
        assert "SECRET" not in str(bad_monotonic_error.value)
    with pytest.raises(ValueError) as failing_utc_error:
        _collect(normal_root, utc_now=failing_utc)
    assert str(failing_utc_error.value) == "INVALID_CLOCK_VALUE"
    assert "SECRET" not in str(failing_utc_error.value)

    backwards_calls = [0]

    def backwards_clock():
        backwards_calls[0] += 1
        return 100 if backwards_calls[0] == 1 else 50

    with pytest.raises(ValueError) as backwards_error:
        _collect(normal_root, monotonic_ns=backwards_clock)
    assert str(backwards_error.value) == "INVALID_CLOCK_VALUE"


def test_c2_duplicate_pid_within_observation_and_pid_enumeration(
    tmp_path, monkeypatch
):
    root = tmp_path / "proc"
    _make_boot(root)
    _add_proc(root, 10, start="110", ppid=0, pgid=0, session=0)
    _add_proc(root, 20, start="120", ppid=0, pgid=0, session=0)
    base = _collect(
        root,
        monotonic=1000,
        utc_moment=datetime(2025, 1, 2, 3, 4, 1, tzinfo=UTC),
    )
    assert base["coverage"] == "COMPLETE"

    single_root = tmp_path / "single"
    _make_boot(single_root)
    _add_proc(single_root, 10, start="110", ppid=0, pgid=0, session=0)
    single = _collect(
        single_root,
        monotonic=1000,
        utc_moment=datetime(2025, 1, 2, 3, 4, 1, tzinfo=UTC),
    )
    duplicate = copy.deepcopy(single)
    first = copy.deepcopy(single["processes"][0])
    second = copy.deepcopy(single["processes"][0])
    first["start_ticks"] = "110"
    second["start_ticks"] = "111"
    duplicate["processes"] = [first, second]

    def forbidden(*args, **kwargs):
        raise AssertionError("comparison validation must not read proc")

    with monkeypatch.context() as context:
        context.setattr(resource_audit.os, "open", forbidden)
        context.setattr(resource_audit.os, "listdir", forbidden)
        context.setattr(resource_audit.os, "scandir", forbidden)
        context.setattr(resource_audit.os, "readlink", forbidden)
        for before, after in ((duplicate, single), (single, duplicate)):
            with pytest.raises(ValueError) as excinfo:
                compare_process_observations(before, after)
            assert str(excinfo.value) == "INVALID_OBSERVATION"
        distinct = compare_process_observations(base, copy.deepcopy(base))
        assert distinct["coverage"] == "COMPLETE"

    reuse_root = tmp_path / "reuse"
    _make_boot(reuse_root)
    _add_proc(reuse_root, 10, start="110", ppid=0, pgid=0, session=0)
    before_reuse = _collect(
        reuse_root,
        monotonic=1000,
        utc_moment=datetime(2025, 1, 2, 3, 4, 1, tzinfo=UTC),
    )
    (reuse_root / "10" / "stat").write_text(
        _stat_text(10, start="111", ppid=0, pgid=0, session=0)
    )
    after_reuse = _collect(
        reuse_root,
        monotonic=2000,
        utc_moment=datetime(2025, 1, 2, 3, 4, 2, tzinfo=UTC),
    )
    reuse_comparison = compare_process_observations(before_reuse, after_reuse)
    reuse_key = _identity_key(before_reuse["processes"][0])
    assert reuse_comparison["uncertain"][reuse_key]["reason_codes"] == [
        "PID_REUSED"
    ]

    real_scandir = os.scandir

    def collect_with_stream(stream: list[str], max_pids: int):
        log: list[str] = []

        def fake_scandir(path="."):
            if os.fspath(path) == str(root):
                return _FakeScandir(stream, log)
            return real_scandir(path)

        with monkeypatch.context() as context:
            context.setattr(resource_audit.os, "scandir", fake_scandir)
            observation = _collect(root, limits={"max_pids": max_pids})
        return observation, log

    before_cap, before_cap_log = collect_with_stream(["10", "10", "20"], 2)
    assert before_cap_log == ["10", "10", "20"]
    assert [record["pid"] for record in before_cap["processes"]] == [10, 20]
    assert before_cap["coverage"] == "PARTIAL"
    assert _omission_map(before_cap) == {"PROC_SCAN_ERROR": 1}

    at_cap, at_cap_log = collect_with_stream(["10", "20", "20"], 2)
    assert at_cap_log == ["10", "20", "20"]
    assert [record["pid"] for record in at_cap["processes"]] == [10, 20]
    assert at_cap["coverage"] == "PARTIAL"
    assert _omission_map(at_cap) == {"PROC_SCAN_ERROR": 1}

    overflow, overflow_log = collect_with_stream(["10", "20", "20", "30"], 2)
    assert overflow_log == ["10", "20", "20", "30"]
    assert [record["pid"] for record in overflow["processes"]] == [10, 20]
    assert overflow["coverage"] == "PARTIAL"
    assert _omission_map(overflow) == {
        "PID_LIMIT": 1,
        "PROC_SCAN_ERROR": 1,
    }
    assert len(overflow_log) <= 2 + 128 + 1

    boundary_stream = ["10"] + [
        f"noise-{index}" for index in range(127)
    ] + ["10", "noise-tail"]
    boundary, boundary_log = collect_with_stream(boundary_stream, 1)
    assert boundary_log == boundary_stream[: 1 + 128 + 1]
    assert [record["pid"] for record in boundary["processes"]] == [10]
    assert _omission_map(boundary) == {
        "PROC_ENTRY_LIMIT": 1,
        "PROC_SCAN_ERROR": 1,
    }


def test_c3_comparison_count_limit_rejects_before_unbounded_encoding(
    tmp_path, monkeypatch
):
    root = tmp_path / "proc"
    _make_boot(root)
    _add_proc(root, 10, start="110", ppid=0, pgid=0, session=0)
    base = _collect(
        root,
        monotonic=1000,
        utc_moment=datetime(2025, 1, 2, 3, 4, 1, tzinfo=UTC),
    )
    assert base["coverage"] == "COMPLETE"
    record = base["processes"][0]
    oversized = copy.deepcopy(base)
    oversized["limits"]["max_records"] = 1
    oversized["processes"] = [copy.deepcopy(record) for _ in range(5000)]

    encoder_calls: list[object] = []
    copied: list[bool] = []
    touched: list[str] = []
    real_dumps = json.dumps
    real_deepcopy = copy.deepcopy

    def spy_dumps(value, *args, **kwargs):
        encoder_calls.append(value)
        return real_dumps(value, *args, **kwargs)

    def spy_deepcopy(value, *args, **kwargs):
        copied.append(True)
        return real_deepcopy(value, *args, **kwargs)

    def forbidden(name):
        def inner(*args, **kwargs):
            touched.append(name)
            raise AssertionError("comparison validation must not read proc")

        return inner

    with monkeypatch.context() as context:
        context.setattr(resource_audit.json, "dumps", spy_dumps)
        context.setattr(resource_audit.copy, "deepcopy", spy_deepcopy)
        context.setattr(resource_audit.os, "open", forbidden("open"))
        context.setattr(resource_audit.os, "listdir", forbidden("listdir"))
        context.setattr(resource_audit.os, "scandir", forbidden("scandir"))
        context.setattr(resource_audit.os, "readlink", forbidden("readlink"))
        with pytest.raises(ValueError) as excinfo:
            compare_process_observations(oversized, base)
    assert str(excinfo.value) == "INVALID_OBSERVATION"
    assert encoder_calls == []
    assert copied == []
    assert touched == []


def test_c3_malformed_and_oversized_input_rejections_are_bounded(
    tmp_path, monkeypatch
):
    root = tmp_path / "proc"
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    _make_boot(root)
    _add_proc(
        root,
        10,
        start="110",
        ppid=0,
        pgid=0,
        session=0,
        cwd=str(worktree),
    )
    base = _collect(
        root,
        [("WORKTREE", worktree)],
        monotonic=1000,
        utc_moment=datetime(2025, 1, 2, 3, 4, 1, tzinfo=UTC),
    )
    assert base["coverage"] == "COMPLETE"
    target_id = base["targets"][0]["digest"]

    def with_output_limit() -> dict:
        variant = copy.deepcopy(base)
        variant["limits"]["max_output_bytes"] = 4096
        return variant

    assert _compact_size(with_output_limit()) <= 4096

    oversized_target_digest = with_output_limit()
    oversized_target_digest["targets"] = [
        {"kind": "WORKTREE", "digest": "a" * 100_000}
    ]
    oversized_start_ticks = with_output_limit()
    oversized_start_ticks["processes"][0]["start_ticks"] = "1" * 100_000
    oversized_target_list = with_output_limit()
    oversized_target_list["targets"] = [
        copy.deepcopy(base["targets"][0]) for _ in range(200)
    ]
    oversized_reference_list = with_output_limit()
    oversized_reference_list["processes"][0]["target_references"] = [
        {"target_id": target_id, "evidence": ["FD"]}
    ] * 5000
    huge_omission_count = with_output_limit()
    huge_omission_count["coverage"] = "PARTIAL"
    huge_omission_count["omissions"] = [
        {"reason_code": "OTHER", "count": 10**5000}
    ]
    malformed_evidence = with_output_limit()
    malformed_evidence["processes"][0]["target_references"][0]["evidence"] = [
        ["CWD"]
    ]
    oversized_evidence = with_output_limit()
    oversized_evidence["processes"][0]["target_references"][0]["evidence"] = [
        "CWD"
    ] * 5000
    cyclic_evidence = with_output_limit()
    cycle: list[object] = []
    cycle.append(cycle)
    cyclic_evidence["processes"][0]["target_references"][0]["evidence"] = cycle
    cyclic_record = with_output_limit()
    cyclic_record["processes"][0]["parent"] = cyclic_record["processes"][0]
    unsupported_value = with_output_limit()
    unsupported_value["processes"][0]["executable"] = object()

    invalid_candidates = [
        oversized_target_digest,
        oversized_start_ticks,
        oversized_target_list,
        oversized_reference_list,
        huge_omission_count,
        malformed_evidence,
        oversized_evidence,
        cyclic_evidence,
        cyclic_record,
        unsupported_value,
    ]
    real_dumps = json.dumps
    for candidate in invalid_candidates:
        encoder_calls: list[object] = []

        def spy_dumps(value, *args, **kwargs):
            encoder_calls.append(value)
            return real_dumps(value, *args, **kwargs)

        with monkeypatch.context() as context:
            context.setattr(resource_audit.json, "dumps", spy_dumps)
            with pytest.raises(ValueError) as excinfo:
                compare_process_observations(candidate, base)
        assert str(excinfo.value) == "INVALID_OBSERVATION"
        assert encoder_calls == []

    exact = with_output_limit()
    exact["limits"]["max_records"] = 1
    exact["limits"]["max_pids"] = 1
    positive = compare_process_observations(exact, copy.deepcopy(exact))
    assert positive["coverage"] == "COMPLETE"


# ---------------------------------------------------------------------------
# F1-F3: omission vocabulary, stat numeric bounds, bounded fixed-shape input
# ---------------------------------------------------------------------------


def test_f1_closed_omission_vocabulary_validation_and_folding(tmp_path, monkeypatch):
    root = tmp_path / "proc"
    _make_boot(root)
    _add_proc(root, 10, start="110", ppid=999, pgid=10, session=10)
    partial = _collect(root)
    assert partial["coverage"] == "PARTIAL"

    known = copy.deepcopy(partial)
    known["omissions"] = [{"reason_code": "PID_VANISHED", "count": 1}]
    unknown = copy.deepcopy(known)
    unknown["omissions"] = [{"reason_code": "NOVEL_REASON", "count": 1}]
    assert _compact_size(known) == _compact_size(unknown)

    positive = compare_process_observations(known, copy.deepcopy(known))
    assert positive["version"] == 1
    assert positive["coverage"] == "PARTIAL"

    for before, after in ((unknown, known), (known, unknown)):
        encoder_calls: list[object] = []
        copied: list[bool] = []
        touched: list[str] = []
        real_dumps = json.dumps
        real_deepcopy = copy.deepcopy

        def spy_dumps(value, *args, **kwargs):
            encoder_calls.append(value)
            return real_dumps(value, *args, **kwargs)

        def spy_deepcopy(value, *args, **kwargs):
            copied.append(True)
            return real_deepcopy(value, *args, **kwargs)

        def forbidden(name):
            def inner(*args, **kwargs):
                touched.append(name)
                raise AssertionError("comparison validation must not read proc")

            return inner

        with monkeypatch.context() as context:
            context.setattr(resource_audit.json, "dumps", spy_dumps)
            context.setattr(resource_audit.copy, "deepcopy", spy_deepcopy)
            context.setattr(resource_audit.os, "open", forbidden("open"))
            context.setattr(resource_audit.os, "listdir", forbidden("listdir"))
            context.setattr(resource_audit.os, "scandir", forbidden("scandir"))
            context.setattr(resource_audit.os, "readlink", forbidden("readlink"))
            with pytest.raises(ValueError) as excinfo:
                compare_process_observations(before, after)
        assert str(excinfo.value) == "INVALID_OBSERVATION"
        assert "NOVEL_REASON" not in str(excinfo.value)
        assert encoder_calls == []
        assert copied == []
        assert touched == []

    unavailable_root = tmp_path / "unavailable"
    unavailable_root.mkdir()
    unavailable = _collect(unavailable_root)
    assert unavailable["coverage"] == "UNAVAILABLE"
    bad_unavailable = copy.deepcopy(unavailable)
    bad_unavailable["omissions"] = [{"reason_code": "NOVEL_REASON", "count": 1}]
    for before, after in ((bad_unavailable, known), (known, bad_unavailable)):
        with pytest.raises(ValueError) as excinfo:
            compare_process_observations(before, after)
        assert str(excinfo.value) == "INVALID_OBSERVATION"

    omissions = _Omissions()
    omissions.add("NOVEL_REASON")
    omissions.add("STAT_MALFORMED")
    assert omissions.as_list() == [
        {"reason_code": "OTHER", "count": 1},
        {"reason_code": "STAT_MALFORMED", "count": 1},
    ]
    for entry in partial["omissions"]:
        assert entry["reason_code"] in resource_audit._OMISSION_REASONS


def test_f2_parse_stat_bounds_are_enforced_at_parse_boundary():
    over = resource_audit._MAX_PID_VALUE + 1
    for overrides in ({"ppid": over}, {"pgid": over, "session": 10}, {"session": over}):
        raw = _stat_text(10, **overrides).encode("utf-8")
        with pytest.raises(resource_audit._ProcReadIssue) as excinfo:
            resource_audit._parse_stat(raw, 10)
        assert excinfo.value.reason_code == "STAT_MALFORMED"

    with pytest.raises(resource_audit._ProcReadIssue) as excinfo:
        resource_audit._parse_stat(_stat_text(10, start="1" * 33).encode("utf-8"), 10)
    assert excinfo.value.reason_code == "STAT_MALFORMED"

    maximum = resource_audit._MAX_PID_VALUE
    accepted = resource_audit._parse_stat(
        _stat_text(
            10,
            ppid=maximum,
            pgid=maximum,
            session=maximum,
            start="1" * 32,
        ).encode("utf-8"),
        10,
    )
    assert accepted.ppid == maximum
    assert accepted.pgid == maximum
    assert accepted.session_id == maximum
    assert accepted.start_ticks == "1" * 32
    assert len(accepted.start_ticks) == 32

    canonicalized = resource_audit._parse_stat(
        _stat_text(10, start="0" + "1" * 32).encode("utf-8"),
        10,
    )
    assert canonicalized.start_ticks == "1" * 32


def test_f2_malformed_stat_numbers_become_incomplete_evidence(tmp_path, monkeypatch):
    over = resource_audit._MAX_PID_VALUE + 1
    cases = (
        ("ppid", {"ppid": over}),
        ("pgid", {"pgid": over, "session": 10}),
        ("session", {"session": over}),
        ("start", {"start": "1" * 33}),
    )
    for name, overrides in cases:
        root = tmp_path / f"proc-initial-{name}"
        _make_boot(root)
        bad_fields = {"ppid": 0, "pgid": 10, "session": 10, "start": "100"}
        bad_fields.update(overrides)
        _add_proc(root, 10, **bad_fields)
        _add_proc(root, 20, start="200", ppid=0, pgid=20, session=20)
        observation = _collect(root)
        assert observation["coverage"] == "PARTIAL"
        assert [record["pid"] for record in observation["processes"]] == [20]
        assert _omission_map(observation) == {"STAT_MALFORMED": 1}
        comparable = compare_process_observations(
            observation,
            copy.deepcopy(observation),
        )
        assert comparable["coverage"] == "PARTIAL"

        root = tmp_path / f"proc-closing-{name}"
        _make_boot(root)
        _add_proc(root, 10, ppid=0, pgid=10, session=10, start="100")
        _add_proc(root, 20, start="200", ppid=0, pgid=20, session=20)
        malformed_fields = {"ppid": 0, "pgid": 10, "session": 10, "start": "100"}
        malformed_fields.update(overrides)
        malformed_text = _stat_text(10, **malformed_fields)
        stat_path = root / "10" / "stat"
        real_open = os.open
        stat_opens = [0]

        def mutate_closing_stat(path, flags, *args, **kwargs):
            if os.fspath(path) == str(stat_path):
                stat_opens[0] += 1
                if stat_opens[0] == 2:
                    stat_path.write_text(malformed_text)
            return real_open(path, flags, *args, **kwargs)

        with monkeypatch.context() as context:
            context.setattr(resource_audit.os, "open", mutate_closing_stat)
            closing = _collect(root)
        assert stat_opens[0] >= 2
        assert closing["coverage"] == "PARTIAL"
        assert [record["pid"] for record in closing["processes"]] == [20]
        assert _omission_map(closing) == {"STAT_MALFORMED": 1}

    removal_root = tmp_path / "proc-closing-removal"
    _make_boot(removal_root)
    _add_proc(removal_root, 10, start="100", ppid=0, pgid=10, session=10)
    before = _collect(
        removal_root,
        monotonic=1000,
        utc_moment=datetime(2025, 1, 2, 3, 4, 1, tzinfo=UTC),
    )
    assert before["coverage"] == "COMPLETE"
    (removal_root / "10" / "stat").write_text(
        _stat_text(10, ppid=over, pgid=10, session=10, start="100")
    )
    after = _collect(
        removal_root,
        monotonic=2000,
        utc_moment=datetime(2025, 1, 2, 3, 4, 2, tzinfo=UTC),
    )
    assert after["coverage"] == "PARTIAL"
    assert after["processes"] == []
    assert _omission_map(after) == {"STAT_MALFORMED": 1}
    comparison = compare_process_observations(before, after)
    removed_key = _identity_key(before["processes"][0])
    assert removed_key in comparison["uncertain"]
    assert removed_key not in comparison["confirmed_removed"]
    assert "FINAL_INCOMPLETE" in comparison["uncertain"][removed_key][
        "reason_codes"
    ]

    boundary_root = tmp_path / "proc-boundary"
    _make_boot(boundary_root)
    _add_proc(
        boundary_root,
        10,
        start="1" * 32,
        ppid=resource_audit._MAX_PID_VALUE,
        pgid=10,
        session=10,
    )
    boundary = _collect(boundary_root)
    assert boundary["coverage"] == "PARTIAL"
    assert [record["pid"] for record in boundary["processes"]] == [10]
    boundary_record = boundary["processes"][0]
    assert boundary_record["start_ticks"] == "1" * 32
    assert boundary_record["ppid"] == resource_audit._MAX_PID_VALUE
    assert "STAT_MALFORMED" not in _omission_map(boundary)
    assert _omission_map(boundary)["PARENT_UNRESOLVED"] == 1


def test_f2_malformed_fresh_relationship_rechecks_leave_links_unresolved(
    tmp_path, monkeypatch
):
    over = resource_audit._MAX_PID_VALUE + 1
    cases = (
        ("parent", {"ppid": 31, "pgid": 30}, "PARENT_UNRESOLVED"),
        ("group_leader", {"ppid": 0, "pgid": 31}, "GROUP_LEADER_UNRESOLVED"),
    )
    for link, child_fields, unresolved_code in cases:
        root = tmp_path / f"proc-recheck-{link}"
        _make_boot(root)
        _add_proc(root, 30, start="130", session=30, **child_fields)
        parent_stat = (
            _add_proc(root, 31, start="131", ppid=0, pgid=31, session=31) / "stat"
        )
        before = _collect(
            root,
            monotonic=1000,
            utc_moment=datetime(2025, 1, 2, 3, 4, 1, tzinfo=UTC),
        )
        assert before["coverage"] == "COMPLETE"
        malformed_text = _stat_text(31, ppid=over, pgid=31, session=31, start="131")
        real_open = os.open
        parent_opens = [0]

        def mutate_parent_recheck(path, flags, *args, **kwargs):
            if os.fspath(path) == str(parent_stat):
                parent_opens[0] += 1
                if parent_opens[0] == 3:
                    parent_stat.write_text(malformed_text)
            return real_open(path, flags, *args, **kwargs)

        with monkeypatch.context() as context:
            context.setattr(resource_audit.os, "open", mutate_parent_recheck)
            after = _collect(
                root,
                monotonic=2000,
                utc_moment=datetime(2025, 1, 2, 3, 4, 2, tzinfo=UTC),
            )
        assert parent_opens[0] >= 3
        assert after["coverage"] == "PARTIAL"
        by_pid = {record["pid"]: record for record in after["processes"]}
        assert set(by_pid) == {30, 31}
        child = by_pid[30]
        assert child[link] is None
        assert child["relationships_complete"] is False
        codes = _omission_map(after)
        assert codes["STAT_MALFORMED"] >= 1
        assert codes[unresolved_code] >= 1
        comparison = compare_process_observations(before, after)
        assert comparison["confirmed_removed"] == {}
        assert set(comparison["surviving"]) == {
            _identity_key(record) for record in after["processes"]
        }


class _CountingDict(dict):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.iterations = 0

    def __iter__(self):
        for key in dict.__iter__(self):
            self.iterations += 1
            yield key


class _CountingList(list):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.iterations = 0

    def __iter__(self):
        for item in list.__iter__(self):
            self.iterations += 1
            yield item


class _CountingMapping(Mapping):
    def __init__(self, data, *, declared_len=None):
        self._data = dict(data)
        self._declared_len = declared_len
        self.iterations = 0
        self.getitem_calls = 0

    def __len__(self):
        if self._declared_len is not None:
            return self._declared_len
        return len(self._data)

    def __iter__(self):
        for key in self._data:
            self.iterations += 1
            yield key

    def __getitem__(self, key):
        self.getitem_calls += 1
        return self._data[key]


def _f3_complete_observation(tmp_path: Path) -> dict:
    root = tmp_path / "proc"
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    _make_boot(root)
    _add_proc(
        root,
        10,
        start="110",
        ppid=20,
        pgid=20,
        session=10,
        cwd=str(worktree),
    )
    _add_proc(root, 20, start="120", ppid=0, pgid=20, session=20)
    observation = _collect(
        root,
        [("WORKTREE", worktree)],
        monotonic=1000,
        utc_moment=datetime(2025, 1, 2, 3, 4, 1, tzinfo=UTC),
    )
    assert observation["coverage"] == "COMPLETE"
    assert observation["targets"]
    assert observation["processes"][0]["target_references"]
    assert observation["processes"][0]["parent"] is not None
    return observation


def _assert_bounded_f3_rejection(candidate, base, monkeypatch, counted) -> None:
    real_dumps = json.dumps
    real_deepcopy = copy.deepcopy
    real_bounded = resource_audit._bounded_compact_json_size
    for candidate_first in (True, False):
        encoder_calls: list[object] = []
        copied: list[bool] = []
        touched: list[str] = []
        bounded_inputs: list[object] = []

        def spy_dumps(value, *args, **kwargs):
            encoder_calls.append(value)
            return real_dumps(value, *args, **kwargs)

        def spy_deepcopy(value, *args, **kwargs):
            copied.append(True)
            return real_deepcopy(value, *args, **kwargs)

        def spy_bounded(value, max_bytes):
            bounded_inputs.append(value)
            return real_bounded(value, max_bytes)

        def forbidden(name):
            def inner(*args, **kwargs):
                touched.append(name)
                raise AssertionError("comparison validation must not read proc")

            return inner

        if candidate_first:
            before, after = candidate, base
        else:
            before, after = base, candidate
        with monkeypatch.context() as context:
            context.setattr(resource_audit.json, "dumps", spy_dumps)
            context.setattr(resource_audit.copy, "deepcopy", spy_deepcopy)
            context.setattr(resource_audit, "_bounded_compact_json_size", spy_bounded)
            context.setattr(resource_audit.os, "open", forbidden("open"))
            context.setattr(resource_audit.os, "listdir", forbidden("listdir"))
            context.setattr(resource_audit.os, "scandir", forbidden("scandir"))
            context.setattr(resource_audit.os, "readlink", forbidden("readlink"))
            with pytest.raises(ValueError) as excinfo:
                compare_process_observations(before, after)
        assert str(excinfo.value) == "INVALID_OBSERVATION"
        assert encoder_calls == []
        assert copied == []
        assert touched == []
        assert all(item is not candidate for item in bounded_inputs)
        assert counted.iterations == 0


def test_f3_oversized_fixed_shape_mappings_reject_before_traversal(
    tmp_path, monkeypatch
):
    base = _f3_complete_observation(tmp_path)
    extras = {f"extra-{index}": 1 for index in range(5000)}

    top_level = _CountingDict(base)
    top_level.update(extras)
    _assert_bounded_f3_rejection(top_level, base, monkeypatch, top_level)

    nested_wrappers = (
        (
            lambda candidate: candidate["limits"],
            lambda candidate, value: candidate.__setitem__("limits", value),
        ),
        (
            lambda candidate: candidate["processes"][0],
            lambda candidate, value: candidate["processes"].__setitem__(0, value),
        ),
        (
            lambda candidate: candidate["processes"][0]["parent"],
            lambda candidate, value: candidate["processes"][0].__setitem__(
                "parent",
                value,
            ),
        ),
        (
            lambda candidate: candidate["targets"][0],
            lambda candidate, value: candidate["targets"].__setitem__(0, value),
        ),
        (
            lambda candidate: candidate["processes"][0]["target_references"][0],
            lambda candidate, value: candidate["processes"][0][
                "target_references"
            ].__setitem__(0, value),
        ),
    )
    for select, assign in nested_wrappers:
        candidate = copy.deepcopy(base)
        counted = _CountingDict(select(candidate))
        counted.update(extras)
        assign(candidate, counted)
        _assert_bounded_f3_rejection(candidate, base, monkeypatch, counted)

    omission_candidate = copy.deepcopy(base)
    omission = _CountingDict({"reason_code": "PID_VANISHED", "count": 1})
    omission.update(extras)
    omission_candidate["coverage"] = "PARTIAL"
    omission_candidate["omissions"] = [omission]
    _assert_bounded_f3_rejection(
        omission_candidate,
        base,
        monkeypatch,
        omission,
    )

    list_wrappers = {
        "processes": lambda candidate: "processes",
        "targets": lambda candidate: "targets",
    }
    for _name, select in list_wrappers.items():
        candidate = copy.deepcopy(base)
        key = select(candidate)
        hostile = _CountingList(candidate[key])
        candidate[key] = hostile
        _assert_bounded_f3_rejection(candidate, base, monkeypatch, hostile)

    refs_candidate = copy.deepcopy(base)
    hostile_refs = _CountingList(refs_candidate["processes"][0]["target_references"])
    refs_candidate["processes"][0]["target_references"] = hostile_refs
    _assert_bounded_f3_rejection(refs_candidate, base, monkeypatch, hostile_refs)

    evidence_candidate = copy.deepcopy(base)
    hostile_evidence = _CountingList(
        evidence_candidate["processes"][0]["target_references"][0]["evidence"]
    )
    evidence_candidate["processes"][0]["target_references"][0][
        "evidence"
    ] = hostile_evidence
    _assert_bounded_f3_rejection(
        evidence_candidate,
        base,
        monkeypatch,
        hostile_evidence,
    )


def test_f3_fixed_shape_exact_keys_and_missing_or_extra_keys(tmp_path):
    base = _f3_complete_observation(tmp_path)
    positive = compare_process_observations(base, copy.deepcopy(base))
    assert positive["coverage"] == "COMPLETE"

    def expect_invalid(mutator) -> None:
        candidate = copy.deepcopy(base)
        mutator(candidate)
        for before, after in ((candidate, base), (base, candidate)):
            with pytest.raises(ValueError) as excinfo:
                compare_process_observations(before, after)
            assert str(excinfo.value) == "INVALID_OBSERVATION"

    expect_invalid(lambda candidate: candidate.pop("version"))
    expect_invalid(lambda candidate: candidate.__setitem__("extra", True))
    expect_invalid(lambda candidate: candidate["limits"].pop("max_pids"))
    expect_invalid(lambda candidate: candidate["limits"].__setitem__("extra", 1))
    expect_invalid(lambda candidate: candidate["processes"][0].pop("ppid"))
    expect_invalid(
        lambda candidate: candidate["processes"][0].__setitem__("extra", 1)
    )
    expect_invalid(
        lambda candidate: candidate["processes"][0]["parent"].pop("start_ticks")
    )
    expect_invalid(
        lambda candidate: candidate["processes"][0]["parent"].__setitem__(
            "extra",
            1,
        )
    )
    expect_invalid(lambda candidate: candidate["targets"][0].pop("digest"))
    expect_invalid(lambda candidate: candidate["targets"][0].__setitem__("extra", 1))
    expect_invalid(
        lambda candidate: candidate["processes"][0]["target_references"][0].pop(
            "evidence"
        )
    )
    expect_invalid(
        lambda candidate: candidate["processes"][0]["target_references"][0].__setitem__(
            "extra",
            1,
        )
    )

    def omission_missing(candidate):
        candidate["coverage"] = "PARTIAL"
        candidate["omissions"] = [{"reason_code": "PID_VANISHED"}]

    def omission_extra(candidate):
        candidate["coverage"] = "PARTIAL"
        candidate["omissions"] = [
            {"reason_code": "PID_VANISHED", "count": 1, "extra": True}
        ]

    expect_invalid(omission_missing)
    expect_invalid(omission_extra)


def test_f3_caller_mappings_bound_keys_before_proc_access(tmp_path, monkeypatch):
    root = tmp_path / "proc"
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    _make_boot(root)
    _add_proc(root, 10, start="110", cwd=str(worktree))
    limits_data = {
        **resource_audit._LIMIT_DEFAULTS,
        **{f"extra-{index}": 1 for index in range(5000)},
    }
    target_data = {
        "kind": "WORKTREE",
        "path": str(worktree),
        **{f"extra-{index}": 1 for index in range(5000)},
    }
    touched: list[str] = []

    def forbidden(name):
        def inner(*args, **kwargs):
            touched.append(name)
            raise AssertionError("proc access before caller validation")

        return inner

    def with_no_proc_reads(action):
        with monkeypatch.context() as context:
            context.setattr(resource_audit.os, "open", forbidden("open"))
            context.setattr(resource_audit.os, "listdir", forbidden("listdir"))
            context.setattr(resource_audit.os, "scandir", forbidden("scandir"))
            context.setattr(resource_audit.os, "readlink", forbidden("readlink"))
            return action()

    oversized_limits = _CountingMapping(limits_data)
    with pytest.raises(ValueError) as excinfo:
        with_no_proc_reads(lambda: _collect(root, limits=oversized_limits))
    assert str(excinfo.value) == "INVALID_LIMIT"
    assert oversized_limits.iterations == 0
    assert oversized_limits.getitem_calls == 0
    assert touched == []

    lying_limits = _CountingMapping(limits_data, declared_len=1)
    with pytest.raises(ValueError) as excinfo:
        with_no_proc_reads(lambda: _collect(root, limits=lying_limits))
    assert str(excinfo.value) == "INVALID_LIMIT"
    # The second yielded key exceeds the declared length and is never looked up.
    assert lying_limits.iterations == 2
    assert lying_limits.getitem_calls == 1
    assert touched == []

    oversized_target = _CountingMapping(target_data)
    with pytest.raises(ValueError) as excinfo:
        with_no_proc_reads(lambda: _collect(root, [oversized_target]))
    assert str(excinfo.value) == "INVALID_TARGET"
    assert oversized_target.iterations == 0
    assert oversized_target.getitem_calls == 0
    assert touched == []

    lying_target = _CountingMapping(target_data, declared_len=1)
    with pytest.raises(ValueError) as excinfo:
        with_no_proc_reads(lambda: _collect(root, [lying_target]))
    assert str(excinfo.value) == "INVALID_TARGET"
    # Exact target mappings with a wrong declared length reject before traversal.
    assert lying_target.iterations == 0
    assert lying_target.getitem_calls == 0
    assert touched == []

    missing_target = _CountingMapping(
        {"kind": "WORKTREE", "unexpected": 1},
        declared_len=2,
    )
    with pytest.raises(ValueError) as excinfo:
        with_no_proc_reads(lambda: _collect(root, [missing_target]))
    assert str(excinfo.value) == "INVALID_TARGET"
    assert missing_target.iterations == 2
    assert missing_target.getitem_calls == 1
    assert touched == []

    good_limits = _CountingMapping({"max_pids": 8})
    accepted_limits = _collect(root, limits=good_limits)
    assert accepted_limits["limits"]["max_pids"] == 8
    assert accepted_limits["limits"]["max_output_bytes"] == (
        resource_audit.DEFAULT_MAX_OUTPUT_BYTES
    )
    assert good_limits.iterations == 1
    assert good_limits.getitem_calls == 1

    good_target = _CountingMapping(
        {"kind": "WORKTREE", "path": str(worktree)}
    )
    accepted_target = _collect(root, [good_target])
    assert accepted_target["targets"] == [
        {
            "kind": "WORKTREE",
            "digest": _target_digest("WORKTREE", worktree),
        }
    ]
    assert good_target.iterations == 2
    assert good_target.getitem_calls == 2


# ---------------------------------------------------------------------------
# F4: hostile comparison keys and sanitized caller protocol failures
# ---------------------------------------------------------------------------


_PROTOCOL_SECRET = "PROTOCOL-SECRET-MARKER"


class _ProtocolError(RuntimeError):
    pass


class _EqualHashHostileKey:
    def __init__(self, target: str, calls: list[tuple[str, str]]) -> None:
        self._target = target
        self._calls = calls

    def __hash__(self) -> int:
        return hash(self._target)

    def __eq__(self, other: object) -> bool:
        self._calls.append((self._target, type(other).__name__))
        raise _ProtocolError(f"HOSTILE-EQUALITY-{_PROTOCOL_SECRET}")


class _FailingMapping(Mapping):
    def __init__(
        self,
        items,
        *,
        fail: str | None = None,
        declared_len: int | None = None,
        fail_key: str | None = None,
    ) -> None:
        self._items = list(items)
        self._fail = fail
        self._declared_len = len(self._items) if declared_len is None else declared_len
        self._fail_key = fail_key
        self.iterations = 0
        self.getitem_calls = 0

    def __len__(self) -> int:
        if self._fail == "len":
            raise _ProtocolError(f"MAPPING-LEN-{_PROTOCOL_SECRET}")
        return self._declared_len

    def __iter__(self):
        if self._fail == "iter":
            raise _ProtocolError(f"MAPPING-ITER-{_PROTOCOL_SECRET}")
        if self._fail == "next":
            def failing():
                raise _ProtocolError(f"MAPPING-NEXT-{_PROTOCOL_SECRET}")
                yield

            return failing()

        def iterating():
            for key, _value in self._items:
                self.iterations += 1
                yield key

        return iterating()

    def __getitem__(self, key: str):
        self.getitem_calls += 1
        if self._fail == "getitem" and (
            self._fail_key is None or key == self._fail_key
        ):
            raise _ProtocolError(f"MAPPING-GETITEM-{_PROTOCOL_SECRET}")
        if self._fail == "stopiteration" and (
            self._fail_key is None or key == self._fail_key
        ):
            raise StopIteration(f"MAPPING-LOOKUP-STOP-{_PROTOCOL_SECRET}")
        return dict(self._items)[key]


class _FailingTargets:
    def __init__(self, fail: str, target: tuple[str, str]) -> None:
        self._fail = fail
        self._target = target
        self.yielded = 0

    def __iter__(self):
        if self._fail == "iter":
            raise _ProtocolError(f"TARGETS-ITER-{_PROTOCOL_SECRET}")
        return self._iterate()

    def _iterate(self):
        self.yielded += 1
        yield self._target
        raise _ProtocolError(f"TARGETS-NEXT-{_PROTOCOL_SECRET}")


class _FailingLimits(ProcessAuditLimits):
    def __getattribute__(self, name: str):
        if name == "max_pids":
            raise _ProtocolError(f"LIMITS-FIELD-{_PROTOCOL_SECRET}")
        return super().__getattribute__(name)


class _FailingTargetPath(ProcessAuditTarget):
    def __getattribute__(self, name: str):
        if name == "path":
            raise _ProtocolError(f"TARGET-PATH-FIELD-{_PROTOCOL_SECRET}")
        return super().__getattribute__(name)


class _FailingTargetKind(ProcessAuditTarget):
    def __getattribute__(self, name: str):
        if name == "kind":
            raise _ProtocolError(f"TARGET-KIND-FIELD-{_PROTOCOL_SECRET}")
        return super().__getattribute__(name)


class _FailingTupleIter(tuple):
    def __iter__(self):
        raise _ProtocolError(f"TUPLE-ITER-{_PROTOCOL_SECRET}")


class _FailingTupleLen(tuple):
    def __len__(self):
        raise _ProtocolError(f"TUPLE-LEN-{_PROTOCOL_SECRET}")


class _FailingListIter(list):
    def __iter__(self):
        raise _ProtocolError(f"LIST-ITER-{_PROTOCOL_SECRET}")


class _FailingListLen(list):
    def __len__(self):
        raise _ProtocolError(f"LIST-LEN-{_PROTOCOL_SECRET}")


class _ThrowingPathLike(os.PathLike):
    def __fspath__(self):
        raise _ProtocolError(f"PATH-FSPATH-{_PROTOCOL_SECRET}")


class _ValuePathLike(os.PathLike):
    def __init__(self, value: object) -> None:
        self._value = value

    def __fspath__(self):
        return self._value


def _assert_pre_scan_rejection(
    monkeypatch,
    action,
    *,
    expected: str,
    marker: str,
) -> None:
    touched: list[str] = []

    def forbidden(name: str):
        def inner(*args, **kwargs):
            touched.append(name)
            raise AssertionError(f"unexpected side effect: {name}")

        return inner

    def forbidden_clock():
        touched.append("clock")
        raise AssertionError("clock read before validation")

    with monkeypatch.context() as context:
        for name in (
            "open",
            "listdir",
            "scandir",
            "readlink",
            "kill",
            "killpg",
            "remove",
            "unlink",
            "rename",
            "replace",
            "mkdir",
            "rmdir",
            "system",
            "posix_spawn",
        ):
            if hasattr(resource_audit.os, name):
                context.setattr(resource_audit.os, name, forbidden(name))
        with pytest.raises(ValueError) as excinfo:
            action(forbidden_clock)
    assert type(excinfo.value) is ValueError
    assert str(excinfo.value) == expected
    assert marker not in str(excinfo.value)
    assert marker not in repr(excinfo.value)
    assert excinfo.value.__cause__ is None
    assert touched == []


def _assert_hostile_shape_rejected(
    candidate: dict,
    base: dict,
    calls: list[tuple[str, str]],
    monkeypatch,
) -> None:
    for candidate_first in (True, False):
        if candidate_first:
            before, after = candidate, base
        else:
            before, after = base, candidate
        encoder_calls: list[object] = []
        copied: list[object] = []
        bounded_inputs: list[object] = []
        touched: list[str] = []
        real_dumps = json.dumps
        real_deepcopy = copy.deepcopy
        real_bounded = resource_audit._bounded_compact_json_size

        def spy_dumps(value, *args, **kwargs):
            encoder_calls.append(value)
            return real_dumps(value, *args, **kwargs)

        def spy_deepcopy(value, *args, **kwargs):
            copied.append(value)
            return real_deepcopy(value, *args, **kwargs)

        def spy_bounded(value, max_bytes):
            bounded_inputs.append(value)
            return real_bounded(value, max_bytes)

        def forbidden(name: str):
            def inner(*args, **kwargs):
                touched.append(name)
                raise AssertionError("comparison validation must not read proc")

            return inner

        with monkeypatch.context() as context:
            context.setattr(resource_audit.json, "dumps", spy_dumps)
            context.setattr(resource_audit.copy, "deepcopy", spy_deepcopy)
            context.setattr(
                resource_audit, "_bounded_compact_json_size", spy_bounded
            )
            context.setattr(resource_audit.os, "open", forbidden("open"))
            context.setattr(resource_audit.os, "listdir", forbidden("listdir"))
            context.setattr(resource_audit.os, "scandir", forbidden("scandir"))
            context.setattr(resource_audit.os, "readlink", forbidden("readlink"))
            with pytest.raises(ValueError) as excinfo:
                compare_process_observations(before, after)
        assert type(excinfo.value) is ValueError
        assert str(excinfo.value) == "INVALID_OBSERVATION"
        assert _PROTOCOL_SECRET not in str(excinfo.value)
        assert excinfo.value.__cause__ is None
        assert calls == []
        assert encoder_calls == []
        assert copied == []
        assert all(item is not candidate for item in bounded_inputs)
        assert touched == []


def test_f4_hostile_typed_keys_rejected_in_every_fixed_shape(
    tmp_path, monkeypatch
):
    base = _f3_complete_observation(tmp_path)
    positive = compare_process_observations(base, copy.deepcopy(base))
    assert positive["coverage"] == "COMPLETE"
    assert base["processes"][0]["target_references"]
    assert base["processes"][0]["parent"] is not None
    assert base["processes"][0]["group_leader"] is not None

    partial = copy.deepcopy(base)
    partial["coverage"] = "PARTIAL"
    partial["omissions"] = [{"reason_code": "PID_VANISHED", "count": 1}]
    assert (
        compare_process_observations(partial, copy.deepcopy(partial))["coverage"]
        == "PARTIAL"
    )

    shapes = (
        ("top", base, "version", lambda candidate: candidate),
        ("limits", base, "max_pids", lambda candidate: candidate["limits"]),
        (
            "process",
            base,
            "ppid",
            lambda candidate: candidate["processes"][0],
        ),
        (
            "parent",
            base,
            "start_ticks",
            lambda candidate: candidate["processes"][0]["parent"],
        ),
        (
            "group_leader",
            base,
            "pid",
            lambda candidate: candidate["processes"][0]["group_leader"],
        ),
        (
            "omission",
            partial,
            "reason_code",
            lambda candidate: candidate["omissions"][0],
        ),
        (
            "target",
            base,
            "digest",
            lambda candidate: candidate["targets"][0],
        ),
        (
            "reference",
            base,
            "evidence",
            lambda candidate: candidate["processes"][0]["target_references"][0],
        ),
    )
    for label, base_case, key, select in shapes:
        candidate = copy.deepcopy(base_case)
        calls: list[tuple[str, str]] = []
        container = select(candidate)
        value = container.pop(key)
        container[_EqualHashHostileKey(key, calls)] = value
        assert calls == [], label
        _assert_hostile_shape_rejected(
            candidate,
            base_case,
            calls,
            monkeypatch,
        )

        wrong_key_candidate = copy.deepcopy(base_case)
        wrong_container = select(wrong_key_candidate)
        wrong_value = wrong_container.pop(key)
        wrong_container[f"UNEXPECTED-{key}"] = wrong_value
        _assert_hostile_shape_rejected(
            wrong_key_candidate,
            base_case,
            [],
            monkeypatch,
        )


def test_f4_caller_mapping_protocol_failures_are_sanitized(
    tmp_path, monkeypatch
):
    root = tmp_path / "proc"
    root.mkdir()
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    limit_items = [("max_pids", 8)]
    target_items = [("kind", "WORKTREE"), ("path", str(worktree))]

    for failure in ("len", "iter", "next", "getitem", "stopiteration"):
        for label, expected, items, as_target in (
            ("limit", "INVALID_LIMIT", limit_items, False),
            ("target", "INVALID_TARGET", target_items, True),
        ):
            mapping = _FailingMapping(items, fail=failure)
            if as_target:

                def action(clock, m=mapping):
                    return collect_linux_processes(
                        [m],
                        proc_root=root,
                        monotonic_ns=clock,
                        utc_now=clock,
                    )

            else:

                def action(clock, m=mapping):
                    return collect_linux_processes(
                        [],
                        m,
                        proc_root=root,
                        monotonic_ns=clock,
                        utc_now=clock,
                    )

            _assert_pre_scan_rejection(
                monkeypatch,
                action,
                expected=expected,
                marker=_PROTOCOL_SECRET,
            )
            if failure in ("len", "iter", "next"):
                assert mapping.iterations == 0, (label, failure)
                assert mapping.getitem_calls == 0, (label, failure)
            else:
                assert mapping.iterations == 1, (label, failure)
                assert mapping.getitem_calls == 1, (label, failure)

    for fail_key in ("kind", "path"):
        mapping = _FailingMapping(
            target_items,
            fail="stopiteration",
            fail_key=fail_key,
        )
        _assert_pre_scan_rejection(
            monkeypatch,
            lambda clock, m=mapping: collect_linux_processes(
                [m],
                proc_root=root,
                monotonic_ns=clock,
                utc_now=clock,
            ),
            expected="INVALID_TARGET",
            marker=_PROTOCOL_SECRET,
        )
        expected_calls = 1 if fail_key == "kind" else 2
        assert mapping.getitem_calls == expected_calls

    allowed_limit_items = [
        (key, resource_audit._LIMIT_DEFAULTS[key])
        for key in resource_audit._LIMIT_KEYS
    ]
    oversized_limits = _FailingMapping(
        allowed_limit_items,
        declared_len=len(resource_audit._LIMIT_KEYS) + 1,
    )
    _assert_pre_scan_rejection(
        monkeypatch,
        lambda clock: collect_linux_processes(
            [],
            oversized_limits,
            proc_root=root,
            monotonic_ns=clock,
            utc_now=clock,
        ),
        expected="INVALID_LIMIT",
        marker=_PROTOCOL_SECRET,
    )
    assert oversized_limits.iterations == 0
    assert oversized_limits.getitem_calls == 0

    oversized_target = _FailingMapping(
        target_items + [("extra", 1)],
        declared_len=len(resource_audit._TARGET_INPUT_KEYS) + 1,
    )
    _assert_pre_scan_rejection(
        monkeypatch,
        lambda clock: collect_linux_processes(
            [oversized_target],
            proc_root=root,
            monotonic_ns=clock,
            utc_now=clock,
        ),
        expected="INVALID_TARGET",
        marker=_PROTOCOL_SECRET,
    )
    assert oversized_target.iterations == 0
    assert oversized_target.getitem_calls == 0

    lying_limits = _FailingMapping(
        allowed_limit_items + [("extra", 1)],
        declared_len=1,
    )
    _assert_pre_scan_rejection(
        monkeypatch,
        lambda clock: collect_linux_processes(
            [],
            lying_limits,
            proc_root=root,
            monotonic_ns=clock,
            utc_now=clock,
        ),
        expected="INVALID_LIMIT",
        marker=_PROTOCOL_SECRET,
    )
    assert lying_limits.iterations == 2
    assert lying_limits.getitem_calls == 1

    lying_target = _FailingMapping(
        target_items + [("extra", 1)],
        declared_len=1,
    )
    _assert_pre_scan_rejection(
        monkeypatch,
        lambda clock: collect_linux_processes(
            [lying_target],
            proc_root=root,
            monotonic_ns=clock,
            utc_now=clock,
        ),
        expected="INVALID_TARGET",
        marker=_PROTOCOL_SECRET,
    )
    assert lying_target.iterations == 0
    assert lying_target.getitem_calls == 0


def test_f4_target_iterable_and_item_protocol_failures_are_sanitized(
    tmp_path, monkeypatch
):
    root = tmp_path / "proc"
    root.mkdir()
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    valid_target = ("WORKTREE", str(worktree))

    for fail, expected_yielded in (("iter", 0), ("next", 1)):
        targets = _FailingTargets(fail, valid_target)
        _assert_pre_scan_rejection(
            monkeypatch,
            lambda clock, t=targets: collect_linux_processes(
                t,
                proc_root=root,
                monotonic_ns=clock,
                utc_now=clock,
            ),
            expected="INVALID_TARGET",
            marker=_PROTOCOL_SECRET,
        )
        assert targets.yielded == expected_yielded

    limits_failure = _FailingLimits()
    _assert_pre_scan_rejection(
        monkeypatch,
        lambda clock: collect_linux_processes(
            [],
            limits_failure,
            proc_root=root,
            monotonic_ns=clock,
            utc_now=clock,
        ),
        expected="INVALID_LIMIT",
        marker=_PROTOCOL_SECRET,
    )

    for target in (
        _FailingTargetPath("WORKTREE", str(worktree)),
        _FailingTargetKind("WORKTREE", str(worktree)),
        _FailingTupleIter(valid_target),
        _FailingTupleLen(valid_target),
        _FailingListIter(list(valid_target)),
        _FailingListLen(list(valid_target)),
    ):
        _assert_pre_scan_rejection(
            monkeypatch,
            lambda clock, item=target: collect_linux_processes(
                [item],
                proc_root=root,
                monotonic_ns=clock,
                utc_now=clock,
            ),
            expected="INVALID_TARGET",
            marker=_PROTOCOL_SECRET,
        )


def test_f4_path_normalization_failures_and_controls(tmp_path, monkeypatch):
    root = tmp_path / "proc"
    worktree = tmp_path / "worktree"
    check_dir = tmp_path / "check"
    worktree.mkdir()
    check_dir.mkdir()
    _make_boot(root)
    _add_proc(
        root,
        10,
        start="110",
        cwd=str(worktree),
        fds=(str(check_dir),),
    )

    def reject_target_path(path_value) -> None:
        _assert_pre_scan_rejection(
            monkeypatch,
            lambda clock, p=path_value: collect_linux_processes(
                [("WORKTREE", p)],
                proc_root=root,
                monotonic_ns=clock,
                utc_now=clock,
            ),
            expected="INVALID_TARGET_PATH",
            marker=_PROTOCOL_SECRET,
        )

    def reject_proc_root(proc_root_value) -> None:
        _assert_pre_scan_rejection(
            monkeypatch,
            lambda clock, p=proc_root_value: collect_linux_processes(
                [],
                proc_root=p,
                monotonic_ns=clock,
                utc_now=clock,
            ),
            expected="INVALID_PROC_ROOT",
            marker=_PROTOCOL_SECRET,
        )

    for bad_target in (
        _ThrowingPathLike(),
        _ValuePathLike(123),
        _ValuePathLike(b"/tmp/bytes"),
        "",
        "/tmp/bad\0path",
        "/tmp/\ud800",
    ):
        reject_target_path(bad_target)

    for bad_root in (
        _ThrowingPathLike(),
        _ValuePathLike(123),
        _ValuePathLike(b"/proc"),
        b"/proc",
        "",
        "/proc\0bad",
        "/proc/\ud800",
    ):
        reject_proc_root(bad_root)

    def raise_marker(*args, **kwargs):
        raise _ProtocolError(f"FSENCODE-{_PROTOCOL_SECRET}")

    for attribute in ("abspath", "realpath"):
        with monkeypatch.context() as context:
            context.setattr(resource_audit.os.path, attribute, raise_marker)
            reject_target_path(str(worktree))

    with monkeypatch.context() as context:
        context.setattr(
            resource_audit.os.path,
            "realpath",
            lambda path_value: path_value + "/\ud800",
        )
        reject_target_path(str(worktree))

    with monkeypatch.context() as context:
        context.setattr(resource_audit.os, "fsencode", raise_marker)
        reject_target_path(str(worktree))

    with monkeypatch.context() as context:
        context.setattr(resource_audit.os, "fsencode", raise_marker)
        reject_proc_root(str(root))

    valid_limits = _FailingMapping([("max_pids", 8)])
    valid_target_mapping = _FailingMapping(
        [("kind", "WORKTREE"), ("path", str(worktree))]
    )
    observation = collect_linux_processes(
        [
            ProcessAuditTarget("WORKTREE", _ValuePathLike(str(worktree))),
            ("CHECK_DIR", _ValuePathLike(str(check_dir))),
            ["WORKTREE", str(worktree)],
            valid_target_mapping,
        ],
        valid_limits,
        proc_root=_ValuePathLike(str(root)),
        monotonic_ns=lambda: 1000,
        utc_now=lambda: UTC_TIME,
    )
    assert observation["coverage"] == "COMPLETE"
    assert observation["limits"]["max_pids"] == 8
    worktree_id = _target_digest("WORKTREE", worktree)
    check_id = _target_digest("CHECK_DIR", check_dir)
    assert observation["targets"] == [
        {"kind": "CHECK_DIR", "digest": check_id},
        {"kind": "WORKTREE", "digest": worktree_id},
    ]
    assert observation["processes"][0]["target_references"] == [
        {"target_id": target_id, "evidence": evidence}
        for target_id, evidence in sorted(
            ((check_id, ["FD"]), (worktree_id, ["CWD"]))
        )
    ]
    assert valid_limits.iterations == 1
    assert valid_limits.getitem_calls == 1
    assert valid_target_mapping.iterations == 2
    assert valid_target_mapping.getitem_calls == 2

    missing_root = tmp_path / "missing-proc"
    missing = collect_linux_processes(
        [],
        proc_root=_ValuePathLike(str(missing_root)),
        monotonic_ns=lambda: 1000,
        utc_now=lambda: UTC_TIME,
    )
    assert missing["coverage"] == "UNAVAILABLE"
    assert _omission_map(missing) == {"BOOT_ID_UNAVAILABLE": 1}


# ---------------------------------------------------------------------------
# Review-5: shared UTC clock boundary and Mapping cardinality consistency
# ---------------------------------------------------------------------------


_CLOCK_SECRET = "CLOCK-SECRET-MARKER"
_FORBIDDEN_OS_NAMES = (
    "open",
    "listdir",
    "scandir",
    "readlink",
    "kill",
    "killpg",
    "remove",
    "unlink",
    "rename",
    "replace",
    "mkdir",
    "rmdir",
    "system",
    "posix_spawn",
)
_CONTROL_OS_NAMES = (
    "kill",
    "killpg",
    "remove",
    "unlink",
    "rename",
    "replace",
    "mkdir",
    "rmdir",
    "system",
    "posix_spawn",
)


def _forbid_os_effects(context, touched: list[str], names) -> None:
    def forbidden(name: str):
        def inner(*args, **kwargs):
            touched.append(name)
            raise AssertionError(f"unexpected side effect: {name}")

        return inner

    for name in names:
        if hasattr(resource_audit.os, name):
            context.setattr(resource_audit.os, name, forbidden(name))


class _InstrumentedMapping(Mapping):
    def __init__(self, items, *, declared_len: int | None = None) -> None:
        self._items = list(items)
        self._declared_len = (
            len(self._items) if declared_len is None else declared_len
        )
        self.len_calls = 0
        self.iterations = 0
        self.getitem_calls = 0

    def __len__(self) -> int:
        self.len_calls += 1
        return self._declared_len

    def __iter__(self):
        for key, _value in self._items:
            self.iterations += 1
            yield key

    def __getitem__(self, key: str):
        self.getitem_calls += 1
        for candidate, value in self._items:
            if candidate == key:
                return value
        raise KeyError(f"{_PROTOCOL_SECRET}:{key}")


def test_fixup5_f1_utc_conversion_formatting_and_validation_share_clock_error(
    tmp_path, monkeypatch
):
    root, worktree = _complete_root(tmp_path)
    offset_moment = datetime(
        2025,
        1,
        2,
        4,
        4,
        5,
        123456,
        tzinfo=timezone(timedelta(hours=1)),
    )
    before = collect_linux_processes(
        [("WORKTREE", str(worktree))],
        proc_root=root,
        monotonic_ns=_constant_clock(0),
        utc_now=_constant_clock(offset_moment),
    )
    assert before["started_utc"] == "2025-01-02T03:04:05.123456Z"
    assert before["ended_utc"] == "2025-01-02T03:04:05.123456Z"

    class _WellBehavedDateTime(datetime):
        pass

    after_moment = _WellBehavedDateTime(
        2025,
        1,
        2,
        5,
        4,
        6,
        123456,
        tzinfo=timezone(timedelta(hours=2)),
    )
    after = collect_linux_processes(
        [("WORKTREE", str(worktree))],
        proc_root=root,
        monotonic_ns=_constant_clock(1_000_000),
        utc_now=_constant_clock(after_moment),
    )
    assert after["started_utc"] == "2025-01-02T03:04:06.123456Z"
    assert after["ended_utc"] == "2025-01-02T03:04:06.123456Z"
    comparison = compare_process_observations(before, after)
    assert comparison["version"] == 1
    assert comparison["coverage"] == "COMPLETE"
    assert set(comparison["surviving"]) == {
        _identity_key(record) for record in before["processes"]
    }

    boundary = datetime(1, 1, 1, 0, 0, tzinfo=timezone(timedelta(hours=1)))
    returned: list[bool] = []

    def boundary_initial_clock():
        returned.append(True)
        return boundary

    touched: list[str] = []
    with monkeypatch.context() as context:
        _forbid_os_effects(context, touched, _FORBIDDEN_OS_NAMES)
        with pytest.raises(ValueError) as initial_error:
            collect_linux_processes(
                [("WORKTREE", str(worktree))],
                proc_root=root,
                monotonic_ns=_constant_clock(0),
                utc_now=boundary_initial_clock,
            )
    assert returned == [True]
    assert str(initial_error.value) == "INVALID_CLOCK_VALUE"
    assert initial_error.value.__cause__ is None
    assert "date value out of range" not in repr(initial_error.value)
    assert _CLOCK_SECRET not in str(initial_error.value)
    assert touched == []

    calls = [0]

    def boundary_terminal_clock():
        calls[0] += 1
        return UTC_TIME if calls[0] == 1 else boundary

    reads: list[str] = []
    real_open = os.open

    def counting_open(path, *args, **kwargs):
        reads.append(os.fspath(path))
        return real_open(path, *args, **kwargs)

    control_touched: list[str] = []
    with monkeypatch.context() as context:
        _forbid_os_effects(context, control_touched, _CONTROL_OS_NAMES)
        context.setattr(resource_audit.os, "open", counting_open)
        with pytest.raises(ValueError) as terminal_error:
            collect_linux_processes(
                [("WORKTREE", str(worktree))],
                proc_root=root,
                monotonic_ns=_constant_clock(0),
                utc_now=boundary_terminal_clock,
            )
    assert calls[0] == 2
    assert reads
    assert str(terminal_error.value) == "INVALID_CLOCK_VALUE"
    assert terminal_error.value.__cause__ is None
    assert "date value out of range" not in repr(terminal_error.value)
    assert control_touched == []

    class _TimezoneRaisingDateTime(datetime):
        calls: list[str] = []

        @property
        def tzinfo(self):
            type(self).calls.append("tzinfo")
            raise RuntimeError(f"TZ-{_CLOCK_SECRET}")

    class _ConversionRaisingDateTime(datetime):
        calls: list[str] = []

        def astimezone(self, tz=None):
            type(self).calls.append("astimezone")
            raise RuntimeError(f"CONVERSION-{_CLOCK_SECRET}")

    class _FormattingDateTime(datetime):
        def astimezone(self, tz=None):
            self.calls.append("astimezone")
            return self

        def strftime(self, fmt):
            self.calls.append("strftime")
            return self.result

    class _StringSubclass(str):
        pass

    def make_formatting_moment(result):
        moment = _FormattingDateTime(2025, 1, 2, 3, 4, 5, 123456, tzinfo=UTC)
        moment.result = result
        moment.calls = []
        return moment

    def expect_subtype_rejected(moment, calls_trace, expected_member: str) -> None:
        def clock():
            calls_trace.append("callback")
            return moment

        touched_subtype: list[str] = []
        with monkeypatch.context() as context:
            _forbid_os_effects(
                context,
                touched_subtype,
                _FORBIDDEN_OS_NAMES,
            )
            with pytest.raises(ValueError) as subtype_error:
                collect_linux_processes(
                    [("WORKTREE", str(worktree))],
                    proc_root=root,
                    monotonic_ns=_constant_clock(0),
                    utc_now=clock,
                )
        assert str(subtype_error.value) == "INVALID_CLOCK_VALUE"
        assert subtype_error.value.__cause__ is None
        assert _CLOCK_SECRET not in str(subtype_error.value)
        assert "BAD-CLOCK-OUTPUT" not in str(subtype_error.value)
        assert calls_trace[0] == "callback"
        assert expected_member in calls_trace
        assert touched_subtype == []

    _TimezoneRaisingDateTime.calls = []
    tz_moment = _TimezoneRaisingDateTime(
        2025,
        1,
        2,
        3,
        4,
        5,
        123456,
        tzinfo=UTC,
    )
    expect_subtype_rejected(
        tz_moment,
        _TimezoneRaisingDateTime.calls,
        "tzinfo",
    )

    _ConversionRaisingDateTime.calls = []
    conversion_moment = _ConversionRaisingDateTime(
        2025,
        1,
        2,
        3,
        4,
        5,
        123456,
        tzinfo=UTC,
    )
    expect_subtype_rejected(
        conversion_moment,
        _ConversionRaisingDateTime.calls,
        "astimezone",
    )

    malformed = make_formatting_moment("BAD-CLOCK-OUTPUT")
    expect_subtype_rejected(malformed, malformed.calls, "strftime")
    assert malformed.calls == ["callback", "astimezone", "strftime"]

    oversized = make_formatting_moment("2025-01-02T03:04:05.123456Z" + "0" * 200)
    expect_subtype_rejected(oversized, oversized.calls, "strftime")

    str_subclass = make_formatting_moment(
        _StringSubclass("2025-01-02T03:04:05.123456Z")
    )
    expect_subtype_rejected(str_subclass, str_subclass.calls, "strftime")

    terminal_moment = make_formatting_moment("BAD-CLOCK-OUTPUT")
    terminal_calls = [0]

    def terminal_formatting_clock():
        terminal_calls[0] += 1
        terminal_moment.calls.append("callback")
        if terminal_calls[0] == 1:
            return UTC_TIME
        return terminal_moment

    terminal_reads: list[str] = []

    def terminal_counting_open(path, *args, **kwargs):
        terminal_reads.append(os.fspath(path))
        return real_open(path, *args, **kwargs)

    terminal_control_touched: list[str] = []
    with monkeypatch.context() as context:
        _forbid_os_effects(
            context,
            terminal_control_touched,
            _CONTROL_OS_NAMES,
        )
        context.setattr(resource_audit.os, "open", terminal_counting_open)
        with pytest.raises(ValueError) as terminal_format_error:
            collect_linux_processes(
                [("WORKTREE", str(worktree))],
                proc_root=root,
                monotonic_ns=_constant_clock(0),
                utc_now=terminal_formatting_clock,
            )
    assert terminal_calls[0] == 2
    assert terminal_reads
    assert terminal_control_touched == []
    assert str(terminal_format_error.value) == "INVALID_CLOCK_VALUE"
    assert terminal_format_error.value.__cause__ is None
    assert terminal_moment.calls == [
        "callback",
        "callback",
        "astimezone",
        "strftime",
    ]


def test_fixup5_f2_mapping_cardinality_is_reconciled_before_use(
    tmp_path, monkeypatch
):
    root, worktree = _complete_root(tmp_path)
    all_limit_items = [
        (key, resource_audit._LIMIT_DEFAULTS[key])
        for key in resource_audit._LIMIT_KEYS
    ]

    zero_limits = _InstrumentedMapping([], declared_len=0)
    zero_observation = _collect(root, limits=zero_limits)
    assert zero_observation["limits"]["max_pids"] == resource_audit.DEFAULT_MAX_PIDS
    assert zero_observation["limits"]["max_records"] == (
        resource_audit.DEFAULT_MAX_RECORDS
    )
    assert zero_limits.len_calls == 1
    assert zero_limits.iterations == 0
    assert zero_limits.getitem_calls == 0

    one_limit = _InstrumentedMapping([("max_pids", 8)], declared_len=1)
    one_observation = _collect(root, limits=one_limit)
    assert one_observation["limits"]["max_pids"] == 8
    assert one_observation["limits"]["max_output_bytes"] == (
        resource_audit.DEFAULT_MAX_OUTPUT_BYTES
    )
    assert one_limit.len_calls == 1
    assert one_limit.iterations == 1
    assert one_limit.getitem_calls == 1

    exact_limits = _InstrumentedMapping(
        all_limit_items,
        declared_len=len(resource_audit._LIMIT_KEYS),
    )
    exact_observation = _collect(root, limits=exact_limits)
    assert exact_observation["limits"] == resource_audit._LIMIT_DEFAULTS
    assert exact_limits.len_calls == 1
    assert exact_limits.iterations == len(resource_audit._LIMIT_KEYS)
    assert exact_limits.getitem_calls == len(resource_audit._LIMIT_KEYS)

    valid_target = _InstrumentedMapping(
        [("kind", "WORKTREE"), ("path", str(worktree))],
        declared_len=2,
    )
    repeated_target = _InstrumentedMapping(
        [("kind", "WORKTREE"), ("path", str(worktree))],
        declared_len=2,
    )
    target_observation = _collect(
        root,
        [
            valid_target,
            repeated_target,
            ("WORKTREE", str(worktree)),
        ],
    )
    assert target_observation["targets"] == [
        {
            "kind": "WORKTREE",
            "digest": _target_digest("WORKTREE", worktree),
        }
    ]
    for mapping in (valid_target, repeated_target):
        assert mapping.len_calls == 1
        assert mapping.iterations == 2
        assert mapping.getitem_calls == 2

    def reject_limits(
        mapping: _InstrumentedMapping,
        expected_iterations: int,
        expected_lookups: int,
    ) -> None:
        _assert_pre_scan_rejection(
            monkeypatch,
            lambda clock, m=mapping: collect_linux_processes(
                [],
                m,
                proc_root=root,
                monotonic_ns=clock,
                utc_now=clock,
            ),
            expected="INVALID_LIMIT",
            marker=_PROTOCOL_SECRET,
        )
        assert mapping.len_calls == 1
        assert mapping.iterations == expected_iterations
        assert mapping.iterations <= len(resource_audit._LIMIT_KEY_SET) + 1
        assert mapping.getitem_calls == expected_lookups

    def reject_target(
        mapping: _InstrumentedMapping,
        expected_iterations: int,
        expected_lookups: int,
    ) -> None:
        _assert_pre_scan_rejection(
            monkeypatch,
            lambda clock, m=mapping: collect_linux_processes(
                [m],
                proc_root=root,
                monotonic_ns=clock,
                utc_now=clock,
            ),
            expected="INVALID_TARGET",
            marker=_PROTOCOL_SECRET,
        )
        assert mapping.len_calls == 1
        assert mapping.iterations == expected_iterations
        assert mapping.iterations <= len(resource_audit._TARGET_INPUT_KEYS) + 1
        assert mapping.getitem_calls == expected_lookups

    def limit_mapping(items, declared_len):
        return _InstrumentedMapping(items, declared_len=declared_len)

    reject_limits(
        limit_mapping([("max_pids", 8)], declared_len=0),
        1,
        0,
    )
    reject_limits(
        limit_mapping([], declared_len=1),
        0,
        0,
    )
    reject_limits(
        limit_mapping(
            [("max_pids", 8), ("max_records", 16)],
            declared_len=1,
        ),
        2,
        1,
    )
    reject_limits(
        limit_mapping(
            [("max_pids", 8), ("max_pids", 16)],
            declared_len=2,
        ),
        2,
        1,
    )
    reject_limits(
        limit_mapping(
            [],
            declared_len=len(resource_audit._LIMIT_KEYS) + 1,
        ),
        0,
        0,
    )
    reject_limits(
        limit_mapping(
            all_limit_items + [("max_pids", 8)],
            declared_len=len(resource_audit._LIMIT_KEYS),
        ),
        len(resource_audit._LIMIT_KEYS) + 1,
        len(resource_audit._LIMIT_KEYS),
    )

    def target_mapping(items, declared_len):
        return _InstrumentedMapping(items, declared_len=declared_len)

    reject_target(
        target_mapping([], declared_len=0),
        0,
        0,
    )
    reject_target(
        target_mapping(
            [("kind", "WORKTREE"), ("path", str(worktree))],
            declared_len=1,
        ),
        0,
        0,
    )
    reject_target(
        target_mapping([("kind", "WORKTREE")], declared_len=1),
        0,
        0,
    )
    reject_target(
        target_mapping(
            [("kind", "WORKTREE"), ("path", str(worktree))],
            declared_len=len(resource_audit._TARGET_INPUT_KEYS) + 1,
        ),
        0,
        0,
    )
    reject_target(
        target_mapping([("kind", "WORKTREE")], declared_len=2),
        1,
        1,
    )
    reject_target(
        target_mapping(
            [
                ("kind", "WORKTREE"),
                ("path", str(worktree)),
                ("kind", "CHECK_DIR"),
            ],
            declared_len=2,
        ),
        3,
        2,
    )
    reject_target(
        target_mapping(
            [("kind", "WORKTREE"), ("kind", "WORKTREE")],
            declared_len=2,
        ),
        2,
        1,
    )

    partial_root = tmp_path / "partial-proc"
    _make_boot(partial_root)
    (partial_root / "10").mkdir()
    partial = _collect(partial_root)
    assert partial["coverage"] == "PARTIAL"
    assert _omission_map(partial) == {"PID_VANISHED": 1}
