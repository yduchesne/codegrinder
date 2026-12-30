"""Private, bounded Linux process observations and deterministic comparison.

This module is deliberately isolated from workflow state, fixtures, providers,
process control and cleanup.  It returns in-memory JSON-compatible evidence
only; it never writes files, signals processes or grants ownership/retry
authority from an observation.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import sys
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timezone
from typing import TypeGuard


SCHEMA_VERSION = 1
VISIBILITY = "PRIVATE"

DEFAULT_MAX_ELAPSED_MS = 2000
DEFAULT_MAX_PIDS = 16384
DEFAULT_MAX_RECORDS = 4096
DEFAULT_MAX_INPUT_BYTES = 8 * 1024 * 1024
DEFAULT_MAX_OUTPUT_BYTES = 1024 * 1024
DEFAULT_MAX_FD_LINKS_PER_PROCESS = 64

_MAX_SINGLE_READ_BYTES = 4096
_MIN_OUTPUT_BYTES = 4096
_MAX_OMISSION_CODES = 32
_MAX_MONOTONIC_NS = (1 << 63) - 1
_MAX_PID_VALUE = (1 << 31) - 1
_MAX_FD_VALUE = (1 << 31) - 1
_RAW_PID_ENTRY_MARGIN = 128
_MIN_TARGET_RECORD_BYTES = 96
_MIN_OMISSION_RECORD_BYTES = 29
_MIN_PROCESS_RECORD_BYTES = 64
_MIN_REFERENCE_RECORD_BYTES = 98
_MAX_BOOT_ID_LENGTH = 128
_MAX_REASON_CODE_LENGTH = 80
_MAX_START_TICKS_LENGTH = 32
_MAX_UTC_LENGTH = 27
_OMISSION_PROBE_COUNT = 999_999_999_999_999_999

TARGET_KINDS = frozenset({"WORKTREE", "CHECK_DIR"})
COVERAGE_VALUES = frozenset({"COMPLETE", "PARTIAL", "UNAVAILABLE"})

_KNOWN_EXECUTABLES = frozenset({
    "aardvark-dns",
    "awk",
    "bash",
    "cargo",
    "cat",
    "cc",
    "clang",
    "codex",
    "conmon",
    "curl",
    "dash",
    "env",
    "fuse-overlayfs",
    "gcc",
    "git",
    "grep",
    "make",
    "netavark",
    "node",
    "npm",
    "npx",
    "pasta",
    "pi",
    "pip",
    "podman",
    "pytest",
    "python",
    "python3",
    "python3.14",
    "rg",
    "rootlessport",
    "rustc",
    "rustfs",
    "sed",
    "sh",
    "sleep",
    "slirp4netns",
    "tail",
    "timeout",
    "uv",
    "wget",
    "zsh",
})

_BOOT_ID_RE = re.compile(r"^[A-Za-z0-9-]{1,128}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_PID_RE = re.compile(r"^[1-9][0-9]{0,9}$")
_DECIMAL_RE = re.compile(r"^[0-9]{1,32}$")
_REASON_CODE_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,79}$")
_UTC_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}Z$")

_OBSERVATION_KEYS = frozenset({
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
})
_LIMIT_KEYS = (
    "max_elapsed_ms",
    "max_pids",
    "max_records",
    "max_input_bytes",
    "max_output_bytes",
    "max_fd_links_per_process",
)
_LIMIT_KEY_SET = frozenset(_LIMIT_KEYS)
_LIMIT_DEFAULTS = {
    "max_elapsed_ms": DEFAULT_MAX_ELAPSED_MS,
    "max_pids": DEFAULT_MAX_PIDS,
    "max_records": DEFAULT_MAX_RECORDS,
    "max_input_bytes": DEFAULT_MAX_INPUT_BYTES,
    "max_output_bytes": DEFAULT_MAX_OUTPUT_BYTES,
    "max_fd_links_per_process": DEFAULT_MAX_FD_LINKS_PER_PROCESS,
}
_PROCESS_KEYS = frozenset({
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
})
_IDENTITY_KEYS = frozenset({"pid", "boot_id", "start_ticks"})
_TARGET_KEYS = frozenset({"kind", "digest"})
_TARGET_INPUT_KEYS = frozenset({"kind", "path"})
_OMISSION_KEYS = frozenset({"reason_code", "count"})
_REFERENCE_KEYS = frozenset({"target_id", "evidence"})
_EVIDENCE_VALUES = frozenset({"CWD", "FD"})
_MAX_TARGET_KIND_LENGTH = max(len(kind) for kind in TARGET_KINDS)
_MAX_COVERAGE_LENGTH = max(len(value) for value in COVERAGE_VALUES)
_MAX_EXECUTABLE_NAME_LENGTH = max(
    len(name) for name in _KNOWN_EXECUTABLES | {"UNKNOWN"}
)
_MAX_EVIDENCE_VALUE_LENGTH = max(len(value) for value in _EVIDENCE_VALUES)

# Closed, fixed omission vocabulary.  Unknown codes are folded by _Omissions.
_OMISSION_REASONS = frozenset({
    "ELAPSED_LIMIT",
    "PID_LIMIT",
    "PROC_ENTRY_LIMIT",
    "RECORD_LIMIT",
    "INPUT_BYTE_LIMIT",
    "OUTPUT_BYTE_LIMIT",
    "FD_LINK_LIMIT",
    "PLATFORM_UNSUPPORTED",
    "PROC_UNAVAILABLE",
    "BOOT_ID_UNAVAILABLE",
    "BOOT_ID_CHANGED",
    "PID_VANISHED",
    "STAT_READ_FAILED",
    "STAT_MALFORMED",
    "STAT_TOO_LARGE",
    "STATUS_READ_FAILED",
    "STATUS_MALFORMED",
    "STATUS_TOO_LARGE",
    "EXE_READ_FAILED",
    "CWD_READ_FAILED",
    "LINK_TOO_LARGE",
    "FD_DIR_READ_FAILED",
    "FD_LINK_READ_FAILED",
    "IDENTITY_CHANGED",
    "RELATIONSHIP_CHANGED",
    "PARENT_UNRESOLVED",
    "GROUP_LEADER_UNRESOLVED",
    "PROC_SCAN_ERROR",
    "OTHER",
})


class _BudgetExhausted(Exception):
    def __init__(self, reason_code: str) -> None:
        super().__init__(reason_code)
        self.reason_code = reason_code


class _ProcReadIssue(Exception):
    def __init__(self, reason_code: str) -> None:
        super().__init__(reason_code)
        self.reason_code = reason_code


class _BootChanged(Exception):
    pass


class _UnavailableSignal(Exception):
    pass


class _InvalidClockValue(ValueError):
    pass


class _EncodedTooLarge(Exception):
    pass


@dataclass(frozen=True)
class ProcessAuditLimits:
    """Bounded collection limits; only smaller positive test values are valid."""

    max_elapsed_ms: int = DEFAULT_MAX_ELAPSED_MS
    max_pids: int = DEFAULT_MAX_PIDS
    max_records: int = DEFAULT_MAX_RECORDS
    max_input_bytes: int = DEFAULT_MAX_INPUT_BYTES
    max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES
    max_fd_links_per_process: int = DEFAULT_MAX_FD_LINKS_PER_PROCESS


@dataclass(frozen=True)
class ProcessAuditTarget:
    """Explicit target directory offered for weak reference correlation."""

    kind: str
    path: str


DEFAULT_LIMITS = ProcessAuditLimits()


@dataclass(frozen=True)
class _StatInfo:
    pid: int
    comm: str
    ppid: int
    pgid: int
    session_id: int
    start_ticks: str


class _Omissions:
    def __init__(self) -> None:
        self._counts: dict[str, int] = {}

    def add(self, reason_code: str, count: int = 1) -> None:
        if type(count) is not int or count <= 0:
            return
        code = reason_code if reason_code in _OMISSION_REASONS else "OTHER"
        if code in self._counts:
            self._counts[code] += count
            return
        if len(self._counts) < _MAX_OMISSION_CODES:
            self._counts[code] = count
            return
        if "OTHER" in self._counts:
            self._counts["OTHER"] += count
            return
        victim = max(self._counts)
        folded = self._counts.pop(victim) + count
        self._counts["OTHER"] = folded

    def as_list(self) -> list[dict]:
        return [
            {"reason_code": code, "count": self._counts[code]}
            for code in sorted(self._counts)
        ]

    def __bool__(self) -> bool:
        return bool(self._counts)

    def clone(self) -> _Omissions:
        duplicate = _Omissions()
        duplicate._counts = dict(self._counts)
        return duplicate


class _ScanBudget:
    def __init__(
        self,
        limits: ProcessAuditLimits,
        monotonic_ns: Callable[[], int],
        started_monotonic_ns: int,
    ) -> None:
        self.limits = limits
        self._monotonic_ns = monotonic_ns
        self.started_monotonic_ns = started_monotonic_ns
        self.input_bytes = 0

    def check_deadline(self) -> None:
        now = _read_monotonic_ns(self._monotonic_ns)
        elapsed_ns = now - self.started_monotonic_ns
        if elapsed_ns > self.limits.max_elapsed_ms * 1_000_000:
            raise _BudgetExhausted("ELAPSED_LIMIT")

    def add_input_bytes(self, size: int) -> None:
        self.input_bytes += size
        if self.input_bytes > self.limits.max_input_bytes:
            raise _BudgetExhausted("INPUT_BYTE_LIMIT")

    def read_regular(
        self,
        path: str,
        *,
        missing_code: str,
        failed_code: str,
        too_large_code: str,
    ) -> bytes:
        self.check_deadline()
        fd: int | None = None
        chunks: list[bytes] = []
        total = 0
        try:
            try:
                fd = os.open(
                    path,
                    os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0),
                )
            except FileNotFoundError:
                raise _ProcReadIssue(missing_code) from None
            except OSError:
                raise _ProcReadIssue(failed_code) from None
            while total <= _MAX_SINGLE_READ_BYTES:
                cap_request = _MAX_SINGLE_READ_BYTES + 1 - total
                remaining_global = self.limits.max_input_bytes - self.input_bytes
                request = min(cap_request, remaining_global + 1)
                try:
                    chunk = os.read(fd, request)
                except OSError:
                    raise _ProcReadIssue(failed_code) from None
                if not chunk:
                    break
                self.add_input_bytes(len(chunk))
                total += len(chunk)
                if total > _MAX_SINGLE_READ_BYTES:
                    raise _ProcReadIssue(too_large_code)
                chunks.append(chunk)
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
        self.check_deadline()
        return b"".join(chunks)

    def read_symlink(
        self,
        path: str,
        *,
        missing_code: str,
        failed_code: str,
        too_large_code: str,
    ) -> str:
        self.check_deadline()
        try:
            target = os.readlink(path)
        except FileNotFoundError:
            raise _ProcReadIssue(missing_code) from None
        except OSError:
            raise _ProcReadIssue(failed_code) from None
        if not isinstance(target, str):
            raise _ProcReadIssue(failed_code)
        encoded = os.fsencode(target)
        if len(encoded) > _MAX_SINGLE_READ_BYTES:
            raise _ProcReadIssue(too_large_code)
        self.add_input_bytes(len(encoded))
        self.check_deadline()
        return target


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _format_utc(moment: datetime) -> str:
    if not isinstance(moment, datetime) or moment.tzinfo is None:
        raise _InvalidClockValue("INVALID_CLOCK_VALUE")
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _read_utc_now(utc_now: Callable[[], datetime]) -> str:
    try:
        moment = utc_now()
        formatted = _format_utc(moment)
        if type(formatted) is not str:
            raise ValueError("INVALID_OBSERVATION")
        _parse_utc(formatted)
    except Exception:
        raise _InvalidClockValue("INVALID_CLOCK_VALUE") from None
    return formatted


def _read_monotonic_ns(monotonic_ns: Callable[[], int]) -> int:
    try:
        value = monotonic_ns()
    except Exception:
        raise _InvalidClockValue("INVALID_CLOCK_VALUE") from None
    if type(value) is not int or value < 0 or value > _MAX_MONOTONIC_NS:
        raise _InvalidClockValue("INVALID_CLOCK_VALUE")
    return value


def _parse_utc(value: object) -> datetime:
    if (
        not isinstance(value, str)
        or len(value) != _MAX_UTC_LENGTH
        or not _UTC_RE.fullmatch(value)
    ):
        raise ValueError("INVALID_OBSERVATION")
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)
    except ValueError:
        raise ValueError("INVALID_OBSERVATION") from None


def _is_fixed_shape_dict(
    value: object,
    expected_keys: frozenset[str],
) -> TypeGuard[dict]:
    if type(value) is not dict:
        return False
    if len(value) != len(expected_keys):
        return False
    for key in value:
        if type(key) is not str:
            return False
        if key not in expected_keys:
            return False
    return True


def _bounded_mapping_values(
    mapping: Mapping,
    allowed_keys: frozenset[str],
    *,
    exact: bool,
    error: str,
) -> dict[str, object]:
    try:
        declared_length = len(mapping)
    except Exception:
        raise ValueError(error) from None
    if declared_length > len(allowed_keys):
        raise ValueError(error)
    if exact and declared_length != len(allowed_keys):
        raise ValueError(error)
    try:
        iterator = iter(mapping)
    except Exception:
        raise ValueError(error) from None
    values: dict[str, object] = {}
    inspected = 0
    while True:
        try:
            key = next(iterator)
        except StopIteration:
            break
        except Exception:
            raise ValueError(error) from None
        inspected += 1
        if inspected > declared_length or inspected > len(allowed_keys):
            raise ValueError(error)
        if type(key) is not str or key not in allowed_keys:
            raise ValueError(error)
        if key in values:
            raise ValueError(error)
        try:
            values[key] = mapping[key]
        except Exception:
            raise ValueError(error) from None
    if inspected != declared_length or len(values) != inspected:
        raise ValueError(error)
    if exact and len(values) != len(allowed_keys):
        raise ValueError(error)
    return values


def _validate_limits_payload(value: object) -> dict[str, int]:
    if not _is_fixed_shape_dict(value, _LIMIT_KEY_SET):
        raise ValueError("INVALID_OBSERVATION")
    limits: dict[str, int] = {}
    for key in _LIMIT_KEYS:
        item = value[key]
        if type(item) is not int:
            raise ValueError("INVALID_OBSERVATION")
        maximum = _LIMIT_DEFAULTS[key]
        minimum = _MIN_OUTPUT_BYTES if key == "max_output_bytes" else 1
        if item < minimum or item > maximum:
            raise ValueError("INVALID_OBSERVATION")
        limits[key] = item
    return limits


def _normalize_limits(limits: object) -> ProcessAuditLimits:
    if limits is None:
        return ProcessAuditLimits()
    if isinstance(limits, ProcessAuditLimits):
        try:
            raw = {key: getattr(limits, key) for key in _LIMIT_KEYS}
        except Exception:
            raise ValueError("INVALID_LIMIT") from None
    elif isinstance(limits, Mapping):
        values = _bounded_mapping_values(
            limits,
            _LIMIT_KEY_SET,
            exact=False,
            error="INVALID_LIMIT",
        )
        raw = dict(_LIMIT_DEFAULTS)
        raw.update(values)
    else:
        raise ValueError("INVALID_LIMIT")
    for key in _LIMIT_KEYS:
        item = raw.get(key)
        if type(item) is not int:
            raise ValueError("INVALID_LIMIT")
        maximum = _LIMIT_DEFAULTS[key]
        minimum = _MIN_OUTPUT_BYTES if key == "max_output_bytes" else 1
        if item < minimum or item > maximum:
            raise ValueError("INVALID_LIMIT")
    return ProcessAuditLimits(**raw)


def _normalize_targets(
    targets: object,
    max_output_bytes: int,
) -> tuple[list[dict], dict[str, tuple[str, ...]]]:
    if isinstance(targets, (str, bytes, bytearray, Mapping)) or targets is None:
        raise ValueError("INVALID_TARGET")
    if not isinstance(targets, Iterable):
        raise ValueError("INVALID_TARGET")
    max_target_items = max(1, max_output_bytes // _MIN_TARGET_RECORD_BYTES)
    try:
        iterator = iter(targets)
    except Exception:
        raise ValueError("INVALID_TARGET") from None
    target_records: dict[str, dict] = {}
    path_to_ids: dict[str, set[str]] = {}
    item_count = 0
    while True:
        try:
            item = next(iterator)
        except StopIteration:
            break
        except Exception:
            raise ValueError("INVALID_TARGET") from None
        item_count += 1
        if item_count > max_target_items:
            raise ValueError("INVALID_TARGET")
        kind: object
        raw_path: object
        if isinstance(item, ProcessAuditTarget):
            try:
                kind = item.kind
                raw_path = item.path
            except Exception:
                raise ValueError("INVALID_TARGET") from None
        elif isinstance(item, Mapping):
            values = _bounded_mapping_values(
                item,
                _TARGET_INPUT_KEYS,
                exact=True,
                error="INVALID_TARGET",
            )
            kind = values["kind"]
            raw_path = values["path"]
        elif isinstance(item, (tuple, list)):
            try:
                item_length = len(item)
                if item_length == 2:
                    kind, raw_path = item
            except Exception:
                raise ValueError("INVALID_TARGET") from None
            if item_length != 2:
                raise ValueError("INVALID_TARGET")
        else:
            raise ValueError("INVALID_TARGET")
        if type(kind) is not str or kind not in TARGET_KINDS:
            raise ValueError("INVALID_TARGET_KIND")
        if not isinstance(raw_path, (str, os.PathLike)):
            raise ValueError("INVALID_TARGET_PATH")
        try:
            path_text = os.fspath(raw_path)
        except Exception:
            raise ValueError("INVALID_TARGET_PATH") from None
        if not isinstance(path_text, str) or not path_text or "\0" in path_text:
            raise ValueError("INVALID_TARGET_PATH")
        try:
            canonical = os.path.realpath(os.path.abspath(path_text))
        except Exception:
            raise ValueError("INVALID_TARGET_PATH") from None
        try:
            canonical_bytes = os.fsencode(canonical)
        except Exception:
            raise ValueError("INVALID_TARGET_PATH") from None
        digest = hashlib.sha256(
            kind.encode("ascii") + b"\0" + canonical_bytes
        ).hexdigest()
        target_records[digest] = {"kind": kind, "digest": digest}
        path_to_ids.setdefault(canonical, set()).add(digest)
    sorted_targets = sorted(
        target_records.values(), key=lambda record: (record["kind"], record["digest"])
    )
    frozen_paths = {
        path: tuple(sorted(ids)) for path, ids in path_to_ids.items()
    }
    return sorted_targets, frozen_paths


def _parse_boot_id(raw: bytes) -> str:
    try:
        text = raw.decode("ascii")
    except UnicodeDecodeError:
        raise _ProcReadIssue("BOOT_ID_UNAVAILABLE") from None
    value = text.strip()
    if not value or not _BOOT_ID_RE.fullmatch(value):
        raise _ProcReadIssue("BOOT_ID_UNAVAILABLE")
    return value


def _parse_nonnegative_int(value: str) -> int:
    if not value or not value.isascii() or not value.isdigit():
        raise ValueError("INVALID_NUMBER")
    return int(value)


def _parse_stat(raw: bytes, expected_pid: int) -> _StatInfo:
    text = raw.decode("utf-8", errors="replace")
    close = text.rfind(")")
    open_pos = text.find("(")
    if close <= open_pos or open_pos <= 0 or close + 1 >= len(text) or text[close + 1] != " ":
        raise _ProcReadIssue("STAT_MALFORMED")
    pid_text = text[:open_pos].strip()
    if not _PID_RE.fullmatch(pid_text):
        raise _ProcReadIssue("STAT_MALFORMED")
    pid = int(pid_text)
    if pid != expected_pid:
        raise _ProcReadIssue("STAT_MALFORMED")
    comm = text[open_pos + 1:close]
    fields = text[close + 2:].split()
    if len(fields) < 20:
        raise _ProcReadIssue("STAT_MALFORMED")
    state = fields[0]
    if len(state) != 1 or not state.isalpha():
        raise _ProcReadIssue("STAT_MALFORMED")
    try:
        ppid = _parse_nonnegative_int(fields[1])
        pgid = _parse_nonnegative_int(fields[2])
        session_id = _parse_nonnegative_int(fields[3])
        start_number = _parse_nonnegative_int(fields[19])
    except ValueError:
        raise _ProcReadIssue("STAT_MALFORMED") from None
    if (
        ppid > _MAX_PID_VALUE
        or pgid > _MAX_PID_VALUE
        or session_id > _MAX_PID_VALUE
    ):
        raise _ProcReadIssue("STAT_MALFORMED")
    start_ticks = str(start_number)
    if len(start_ticks) > _MAX_START_TICKS_LENGTH:
        raise _ProcReadIssue("STAT_MALFORMED")
    return _StatInfo(pid, comm, ppid, pgid, session_id, start_ticks)


def _parse_effective_uid(raw: bytes) -> int:
    text = raw.decode("utf-8", errors="replace")
    found: int | None = None
    for line in text.splitlines():
        if line.startswith("Uid:"):
            if found is not None:
                raise _ProcReadIssue("STATUS_MALFORMED")
            parts = line[4:].split()
            if len(parts) != 4:
                raise _ProcReadIssue("STATUS_MALFORMED")
            try:
                values = [_parse_nonnegative_int(part) for part in parts]
            except ValueError:
                raise _ProcReadIssue("STATUS_MALFORMED") from None
            found = values[1]
    if found is None:
        raise _ProcReadIssue("STATUS_MALFORMED")
    return found


def _classify_executable(exe_target: str | None, comm: str) -> str:
    if exe_target is not None:
        name = exe_target.rsplit("/", 1)[-1]
        return name if name in _KNOWN_EXECUTABLES else "UNKNOWN"
    return comm if comm in _KNOWN_EXECUTABLES else "UNKNOWN"


def _parse_decimal_name(
    name: object,
    *,
    allow_zero: bool,
    maximum: int,
) -> int | None:
    """Return a canonical bounded decimal name without converting unsafe text."""
    if not isinstance(name, str) or not name or not name.isascii() or not name.isdigit():
        return None
    if name == "0":
        return 0 if allow_zero else None
    if name[0] == "0":
        return None
    maximum_text = str(maximum)
    if len(name) > len(maximum_text):
        return None
    if len(name) == len(maximum_text) and name > maximum_text:
        return None
    return int(name)


def _list_fd_names(
    budget: _ScanBudget,
    fd_dir: str,
    max_fd_links: int,
) -> tuple[list[str], bool]:
    budget.check_deadline()
    names: list[str] = []
    seen = 0
    limit_reached = False
    raw_cap = max_fd_links + 1
    try:
        with os.scandir(fd_dir) as entries:
            iterator = iter(entries)
            while True:
                budget.check_deadline()
                try:
                    entry = next(iterator)
                except StopIteration:
                    break
                seen += 1
                name = entry.name
                if _parse_decimal_name(
                    name, allow_zero=True, maximum=_MAX_FD_VALUE
                ) is not None:
                    names.append(name)
                budget.check_deadline()
                if seen >= raw_cap:
                    limit_reached = True
                    break
    except FileNotFoundError:
        raise _ProcReadIssue("FD_DIR_READ_FAILED") from None
    except OSError:
        raise _ProcReadIssue("FD_DIR_READ_FAILED") from None
    budget.check_deadline()
    names.sort(key=lambda value: int(value))
    if len(names) > max_fd_links:
        limit_reached = True
        names = names[:max_fd_links]
    return names, limit_reached


def _list_pid_sample(
    budget: _ScanBudget,
    proc_root_text: str,
    max_pids: int,
    omissions: _Omissions,
) -> list[int]:
    budget.check_deadline()
    pids: list[int] = []
    seen_pids: set[int] = set()
    seen_raw = 0
    raw_cap = max_pids + _RAW_PID_ENTRY_MARGIN
    with os.scandir(proc_root_text) as entries:
        iterator = iter(entries)
        while True:
            budget.check_deadline()
            try:
                entry = next(iterator)
            except StopIteration:
                break
            seen_raw += 1
            pid = _parse_decimal_name(
                entry.name, allow_zero=False, maximum=_MAX_PID_VALUE
            )
            if pid is not None:
                if pid in seen_pids:
                    omissions.add("PROC_SCAN_ERROR", 1)
                elif len(pids) < max_pids:
                    pids.append(pid)
                    seen_pids.add(pid)
                else:
                    omissions.add("PID_LIMIT", 1)
                    break
            budget.check_deadline()
            if seen_raw >= raw_cap:
                budget.check_deadline()
                try:
                    extra = next(iterator)
                except StopIteration:
                    break
                budget.check_deadline()
                extra_pid = _parse_decimal_name(
                    extra.name, allow_zero=False, maximum=_MAX_PID_VALUE
                )
                if extra_pid is not None and extra_pid in seen_pids:
                    omissions.add("PROC_SCAN_ERROR", 1)
                    omissions.add("PROC_ENTRY_LIMIT", 1)
                elif extra_pid is not None and len(pids) >= max_pids:
                    omissions.add("PID_LIMIT", 1)
                else:
                    omissions.add("PROC_ENTRY_LIMIT", 1)
                break
    budget.check_deadline()
    pids.sort()
    return pids


def _identity_record(pid: int, boot_id: str, start_ticks: str) -> dict:
    return {"pid": pid, "boot_id": boot_id, "start_ticks": start_ticks}


def _record_sort_key(record: dict) -> tuple[int, str, str]:
    return (record["pid"], record["boot_id"], record["start_ticks"])


def _identity_key(record: Mapping) -> str:
    return f"{record['pid']}:{record['boot_id']}:{record['start_ticks']}"


def collect_linux_processes(
    targets: object,
    limits: object = None,
    *,
    proc_root: str | os.PathLike = "/proc",
    monotonic_ns: Callable[[], int] = time.monotonic_ns,
    utc_now: Callable[[], datetime] = _utc_now,
) -> dict:
    """Read one bounded, private observation of local-account Linux processes.

    Invalid caller targets or limits raise ValueError before any proc read.
    Every runtime read/enumeration failure produces bounded incomplete evidence.
    """
    normalized_limits = _normalize_limits(limits)
    normalized_targets, target_paths = _normalize_targets(
        targets, normalized_limits.max_output_bytes
    )
    try:
        proc_root_text = os.fspath(proc_root)
    except Exception:
        raise ValueError("INVALID_PROC_ROOT") from None
    if (
        not isinstance(proc_root_text, str)
        or not proc_root_text
        or "\0" in proc_root_text
    ):
        raise ValueError("INVALID_PROC_ROOT")
    try:
        os.fsencode(proc_root_text)
    except Exception:
        raise ValueError("INVALID_PROC_ROOT") from None
    limits_dict = {
        key: getattr(normalized_limits, key) for key in _LIMIT_KEYS
    }

    # Reserve envelope, worst-case fixed omissions and final timestamps before procfs.
    worst_omissions = [
        {"reason_code": code, "count": _OMISSION_PROBE_COUNT}
        for code in sorted(_OMISSION_REASONS)[:_MAX_OMISSION_CODES]
    ]
    envelope_probe = {
        "version": SCHEMA_VERSION,
        "visibility": VISIBILITY,
        "boot_id": "x" * 128,
        "started_utc": "9999-12-31T23:59:59.999999Z",
        "ended_utc": "9999-12-31T23:59:59.999999Z",
        "started_monotonic_ns": _MAX_MONOTONIC_NS,
        "ended_monotonic_ns": _MAX_MONOTONIC_NS,
        "limits": limits_dict,
        "coverage": "UNAVAILABLE",
        "omissions": worst_omissions,
        "targets": normalized_targets,
        "processes": [],
    }
    if _compact_json_size(envelope_probe) > normalized_limits.max_output_bytes:
        raise ValueError("OUTPUT_LIMIT_BELOW_ENVELOPE")

    started_monotonic_ns = _read_monotonic_ns(monotonic_ns)
    started_utc = _read_utc_now(utc_now)
    budget = _ScanBudget(normalized_limits, monotonic_ns, started_monotonic_ns)
    omissions = _Omissions()
    records: list[dict] = []
    unavailable = False
    boot_id: str | None = None
    boot_path = os.path.join(proc_root_text, "sys", "kernel", "random", "boot_id")

    def scan() -> None:
        nonlocal unavailable, boot_id
        if not sys.platform.startswith("linux"):
            unavailable = True
            omissions.add("PLATFORM_UNSUPPORTED")
            return
        try:
            raw_boot = budget.read_regular(
                boot_path,
                missing_code="BOOT_ID_UNAVAILABLE",
                failed_code="BOOT_ID_UNAVAILABLE",
                too_large_code="BOOT_ID_UNAVAILABLE",
            )
            boot_id = _parse_boot_id(raw_boot)
        except _ProcReadIssue as issue:
            unavailable = True
            omissions.add(issue.reason_code)
            return
        except _BudgetExhausted as issue:
            unavailable = True
            omissions.add(issue.reason_code)
            return

        try:
            pids = _list_pid_sample(
                budget,
                proc_root_text,
                normalized_limits.max_pids,
                omissions,
            )
        except _BudgetExhausted as issue:
            unavailable = True
            omissions.add(issue.reason_code)
            return
        except OSError:
            unavailable = True
            omissions.add("PROC_UNAVAILABLE")
            return

        local_uid = os.geteuid()
        stop_scan = False
        for pid in pids:
            if stop_scan:
                break
            pid_dir = os.path.join(proc_root_text, str(pid))
            try:
                budget.check_deadline()
                raw_stat1 = budget.read_regular(
                    os.path.join(pid_dir, "stat"),
                    missing_code="PID_VANISHED",
                    failed_code="STAT_READ_FAILED",
                    too_large_code="STAT_TOO_LARGE",
                )
                stat1 = _parse_stat(raw_stat1, pid)
                raw_status = budget.read_regular(
                    os.path.join(pid_dir, "status"),
                    missing_code="PID_VANISHED",
                    failed_code="STATUS_READ_FAILED",
                    too_large_code="STATUS_TOO_LARGE",
                )
                effective_uid = _parse_effective_uid(raw_status)
                if effective_uid != local_uid:
                    continue

                exe_target: str | None = None
                try:
                    exe_target = budget.read_symlink(
                        os.path.join(pid_dir, "exe"),
                        missing_code="EXE_READ_FAILED",
                        failed_code="EXE_READ_FAILED",
                        too_large_code="LINK_TOO_LARGE",
                    )
                except _ProcReadIssue as issue:
                    omissions.add(issue.reason_code)
                executable = _classify_executable(exe_target, stat1.comm)
                exe_target = None

                references_complete = True
                evidence_by_target: dict[str, set[str]] = {}
                try:
                    cwd_target = budget.read_symlink(
                        os.path.join(pid_dir, "cwd"),
                        missing_code="CWD_READ_FAILED",
                        failed_code="CWD_READ_FAILED",
                        too_large_code="LINK_TOO_LARGE",
                    )
                except _ProcReadIssue as issue:
                    references_complete = False
                    omissions.add(issue.reason_code)
                else:
                    for target_id in target_paths.get(cwd_target, ()):
                        evidence_by_target.setdefault(target_id, set()).add("CWD")
                    cwd_target = ""

                fd_dir = os.path.join(pid_dir, "fd")
                try:
                    fd_names, fd_limit_reached = _list_fd_names(
                        budget, fd_dir, normalized_limits.max_fd_links_per_process
                    )
                except _ProcReadIssue as issue:
                    references_complete = False
                    omissions.add(issue.reason_code)
                    fd_names = []
                else:
                    if fd_limit_reached:
                        references_complete = False
                        omissions.add("FD_LINK_LIMIT")
                    for fd_name in fd_names:
                        try:
                            fd_target = budget.read_symlink(
                                os.path.join(fd_dir, fd_name),
                                missing_code="FD_LINK_READ_FAILED",
                                failed_code="FD_LINK_READ_FAILED",
                                too_large_code="LINK_TOO_LARGE",
                            )
                        except _ProcReadIssue as issue:
                            references_complete = False
                            omissions.add(issue.reason_code)
                            continue
                        for target_id in target_paths.get(fd_target, ()):
                            evidence_by_target.setdefault(target_id, set()).add("FD")
                        fd_target = ""
                target_references = [
                    {"target_id": target_id, "evidence": sorted(values)}
                    for target_id, values in sorted(evidence_by_target.items())
                ]

                raw_boot2 = budget.read_regular(
                    boot_path,
                    missing_code="BOOT_ID_UNAVAILABLE",
                    failed_code="BOOT_ID_UNAVAILABLE",
                    too_large_code="BOOT_ID_UNAVAILABLE",
                )
                current_boot = _parse_boot_id(raw_boot2)
                if current_boot != boot_id:
                    omissions.add("BOOT_ID_CHANGED")
                    stop_scan = True
                    continue

                raw_stat2 = budget.read_regular(
                    os.path.join(pid_dir, "stat"),
                    missing_code="PID_VANISHED",
                    failed_code="STAT_READ_FAILED",
                    too_large_code="STAT_TOO_LARGE",
                )
                stat2 = _parse_stat(raw_stat2, pid)
                if stat2.start_ticks != stat1.start_ticks:
                    omissions.add("IDENTITY_CHANGED")
                    continue

                relationship_unstable = (
                    stat2.ppid != stat1.ppid
                    or stat2.pgid != stat1.pgid
                    or stat2.session_id != stat1.session_id
                )
                if relationship_unstable:
                    omissions.add("RELATIONSHIP_CHANGED")
                if len(records) >= normalized_limits.max_records:
                    omissions.add("RECORD_LIMIT")
                    stop_scan = True
                    continue
                records.append({
                    "pid": pid,
                    "boot_id": boot_id,
                    "start_ticks": stat2.start_ticks,
                    "ppid": stat2.ppid,
                    "pgid": stat2.pgid,
                    "session_id": stat2.session_id,
                    "executable": executable,
                    "parent": None,
                    "group_leader": None,
                    "relationships_complete": False,
                    "target_references": target_references,
                    "references_complete": references_complete,
                    "_unstable": relationship_unstable,
                })
            except _BudgetExhausted as issue:
                omissions.add(issue.reason_code)
                stop_scan = True
            except _ProcReadIssue as issue:
                omissions.add(issue.reason_code)
                if issue.reason_code == "BOOT_ID_UNAVAILABLE":
                    unavailable = True
                    stop_scan = True
            except _InvalidClockValue:
                raise
            except Exception:
                omissions.add("PROC_SCAN_ERROR")
                stop_scan = True

        if unavailable or not records:
            return
        _resolve_relationships(
            records,
            budget=budget,
            proc_root_text=proc_root_text,
            boot_path=boot_path,
            boot_id=boot_id,
            omissions=omissions,
        )

    try:
        scan()
    except _BudgetExhausted as issue:
        omissions.add(issue.reason_code)
    except _UnavailableSignal:
        unavailable = True
        omissions.add("BOOT_ID_UNAVAILABLE")
    except _InvalidClockValue:
        raise
    except Exception:
        omissions.add("PROC_SCAN_ERROR")
        if boot_id is None:
            unavailable = True

    for record in records:
        record.pop("_unstable", None)
    records.sort(key=_record_sort_key)

    base_observation = {
        "version": SCHEMA_VERSION,
        "visibility": VISIBILITY,
        "boot_id": boot_id,
        "started_utc": started_utc,
        "started_monotonic_ns": started_monotonic_ns,
        "limits": limits_dict,
        "targets": normalized_targets,
    }
    return _fit_output_budget(
        base_observation,
        records,
        omissions,
        unavailable=unavailable,
        budget=budget,
        monotonic_ns=monotonic_ns,
        utc_now=utc_now,
    )


def _resolve_relationships(
    records: list[dict],
    *,
    budget: _ScanBudget,
    proc_root_text: str,
    boot_path: str,
    boot_id: str,
    omissions: _Omissions,
) -> None:
    observed_by_pid = {record["pid"]: record for record in records}

    def fresh_identity(target_pid: int) -> dict | None:
        target = observed_by_pid.get(target_pid)
        if target is None:
            return None
        try:
            raw_boot = budget.read_regular(
                boot_path,
                missing_code="BOOT_ID_UNAVAILABLE",
                failed_code="BOOT_ID_UNAVAILABLE",
                too_large_code="BOOT_ID_UNAVAILABLE",
            )
            current_boot = _parse_boot_id(raw_boot)
        except _ProcReadIssue:
            raise _UnavailableSignal() from None
        if current_boot != boot_id:
            raise _BootChanged()
        try:
            raw_stat = budget.read_regular(
                os.path.join(proc_root_text, str(target_pid), "stat"),
                missing_code="PID_VANISHED",
                failed_code="STAT_READ_FAILED",
                too_large_code="STAT_TOO_LARGE",
            )
            current = _parse_stat(raw_stat, target_pid)
        except _ProcReadIssue as issue:
            omissions.add(issue.reason_code)
            return None
        if current.start_ticks != target["start_ticks"]:
            omissions.add("IDENTITY_CHANGED")
            return None
        return _identity_record(target_pid, boot_id, target["start_ticks"])

    def mark_unresolved(record: dict) -> None:
        if record["ppid"] > 0 and record["parent"] is None:
            omissions.add("PARENT_UNRESOLVED")
        if record["pgid"] > 0 and record["group_leader"] is None:
            omissions.add("GROUP_LEADER_UNRESOLVED")
        record["relationships_complete"] = False

    aborted = False
    for record in records:
        if aborted:
            mark_unresolved(record)
            continue
        if record.get("_unstable"):
            mark_unresolved(record)
            continue
        complete = True
        ppid = record["ppid"]
        if ppid > 0:
            if ppid == record["pid"]:
                complete = False
                omissions.add("PARENT_UNRESOLVED")
            else:
                try:
                    parent = fresh_identity(ppid)
                except _BudgetExhausted as issue:
                    omissions.add(issue.reason_code)
                    aborted = True
                    complete = False
                    parent = None
                except _BootChanged:
                    omissions.add("BOOT_ID_CHANGED")
                    aborted = True
                    complete = False
                    parent = None
                except _UnavailableSignal:
                    raise
                if parent is None:
                    complete = False
                    omissions.add("PARENT_UNRESOLVED")
                else:
                    record["parent"] = parent
        pgid = record["pgid"]
        if pgid > 0:
            if aborted:
                complete = False
                omissions.add("GROUP_LEADER_UNRESOLVED")
            else:
                try:
                    leader = fresh_identity(pgid)
                except _BudgetExhausted as issue:
                    omissions.add(issue.reason_code)
                    aborted = True
                    complete = False
                    leader = None
                except _BootChanged:
                    omissions.add("BOOT_ID_CHANGED")
                    aborted = True
                    complete = False
                    leader = None
                except _UnavailableSignal:
                    raise
                if leader is None:
                    complete = False
                    omissions.add("GROUP_LEADER_UNRESOLVED")
                else:
                    record["group_leader"] = leader
        record["relationships_complete"] = complete


def _compact_json_size(value: object) -> int:
    return len(
        json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    )


def _bounded_compact_json_size(value: object, max_bytes: int) -> int:
    """Count canonical compact ASCII JSON bytes with an incremental bound."""
    total = 0
    encode_string = json.encoder.encode_basestring_ascii

    def emit(token: str) -> None:
        nonlocal total
        total += len(token)
        if total > max_bytes:
            raise _EncodedTooLarge()

    def walk(item: object, depth: int) -> None:
        if depth > 16:
            raise ValueError("INVALID_OBSERVATION")
        if item is None:
            emit("null")
            return
        if item is True:
            emit("true")
            return
        if item is False:
            emit("false")
            return
        if type(item) is int:
            emit(str(item))
            return
        if type(item) is str:
            emit(encode_string(item))
            return
        if type(item) is list:
            emit("[")
            for index, element in enumerate(item):
                if index:
                    emit(",")
                walk(element, depth + 1)
            emit("]")
            return
        if type(item) is dict:
            emit("{")
            keys = sorted(item)
            for index, key in enumerate(keys):
                if type(key) is not str:
                    raise ValueError("INVALID_OBSERVATION")
                if index:
                    emit(",")
                emit(encode_string(key))
                emit(":")
                walk(item[key], depth + 1)
            emit("}")
            return
        raise ValueError("INVALID_OBSERVATION")

    try:
        walk(value, 0)
    except _EncodedTooLarge:
        raise ValueError("INVALID_OBSERVATION") from None
    except (TypeError, ValueError, OverflowError, RecursionError):
        raise ValueError("INVALID_OBSERVATION") from None
    return total


def _fit_output_budget(
    base_observation: dict,
    records: list[dict],
    omissions: _Omissions,
    *,
    unavailable: bool,
    budget: _ScanBudget,
    monotonic_ns: Callable[[], int],
    utc_now: Callable[[], datetime],
) -> dict:
    max_output_bytes = budget.limits.max_output_bytes
    max_elapsed_ns = budget.limits.max_elapsed_ms * 1_000_000
    started_mono = base_observation["started_monotonic_ns"]
    started_utc = base_observation["started_utc"]
    probe_end_utc = "9999-12-31T23:59:59.999999Z"
    normal_probe_end_mono = min(_MAX_MONOTONIC_NS, started_mono + max_elapsed_ns)
    elapsed_probe_end_mono = _MAX_MONOTONIC_NS

    def has_elapsed(candidate_omissions: _Omissions) -> bool:
        return any(
            entry["reason_code"] == "ELAPSED_LIMIT"
            for entry in candidate_omissions.as_list()
        )

    def prepare_variant(
        *,
        force_elapsed: bool,
        end_utc: str,
        end_mono: int,
    ) -> dict:
        variant_records = [dict(record) for record in records]
        variant_omissions = omissions.clone()
        if force_elapsed and not has_elapsed(variant_omissions):
            variant_omissions.add("ELAPSED_LIMIT")
        if unavailable:
            variant_records = []
        full_count = len(variant_records)
        k = full_count
        if unavailable:
            coverage = "UNAVAILABLE"
        elif variant_omissions or any(
            not record["relationships_complete"]
            or not record["references_complete"]
            for record in variant_records
        ):
            coverage = "PARTIAL"
        else:
            coverage = "COMPLETE"

        record_keys = [
            (record["pid"], record["boot_id"], record["start_ticks"])
            for record in variant_records
        ]
        record_sizes = [0] * full_count
        reverse_links: dict[tuple[int, str, str], list[tuple[int, str]]] = {}
        for index, record in enumerate(variant_records):
            for link in ("parent", "group_leader"):
                identity = record[link]
                if identity is None:
                    continue
                key = (
                    identity["pid"],
                    identity["boot_id"],
                    identity["start_ticks"],
                )
                reverse_links.setdefault(key, []).append((index, link))
        sum_sizes = 0
        template = dict(base_observation)
        template["ended_utc"] = end_utc
        template["ended_monotonic_ns"] = end_mono
        template["coverage"] = "COMPLETE"
        template["omissions"] = []
        template["processes"] = []
        base_size = _compact_json_size(template)

        def size_now() -> int:
            omission_delta = _compact_json_size(variant_omissions.as_list()) - 2
            process_delta = sum_sizes + (k - 1 if k > 0 else 0)
            return (
                base_size
                + (len(coverage) - len("COMPLETE"))
                + omission_delta
                + process_delta
            )

        def drop_last() -> None:
            nonlocal k, sum_sizes, coverage
            dropped_index = k - 1
            dropped_key = record_keys[dropped_index]
            k -= 1
            sum_sizes -= record_sizes[dropped_index]
            variant_omissions.add("OUTPUT_BYTE_LIMIT", 1)
            coverage = "PARTIAL"
            for index, link in reverse_links.get(dropped_key, ()):
                if index >= k:
                    continue
                record = variant_records[index]
                value = record[link]
                if value is None:
                    continue
                if (
                    value["pid"],
                    value["boot_id"],
                    value["start_ticks"],
                ) != dropped_key:
                    continue
                record[link] = None
                record["relationships_complete"] = False
                variant_omissions.add(
                    "PARENT_UNRESOLVED"
                    if link == "parent"
                    else "GROUP_LEADER_UNRESOLVED",
                    1,
                )
                new_size = _compact_json_size(record)
                sum_sizes += new_size - record_sizes[index]
                record_sizes[index] = new_size

        def final_coverage(processes: list[dict]) -> str:
            if unavailable:
                return "UNAVAILABLE"
            if (
                not variant_omissions
                and k == full_count
                and all(
                    record["relationships_complete"]
                    and record["references_complete"]
                    for record in processes
                )
            ):
                return "COMPLETE"
            return "PARTIAL"

        def build(processes: list[dict], variant_coverage: str) -> dict:
            observation = dict(base_observation)
            observation["ended_utc"] = end_utc
            observation["ended_monotonic_ns"] = end_mono
            observation["coverage"] = variant_coverage
            observation["omissions"] = variant_omissions.as_list()
            observation["processes"] = processes
            return observation

        aborted = False

        def note_budget_exhausted(issue: _BudgetExhausted) -> None:
            nonlocal aborted
            if issue.reason_code == "ELAPSED_LIMIT":
                if not has_elapsed(variant_omissions):
                    variant_omissions.add("ELAPSED_LIMIT")
            else:
                variant_omissions.add(issue.reason_code)
            aborted = True

        def check_budget() -> bool:
            try:
                budget.check_deadline()
                return True
            except _BudgetExhausted as issue:
                note_budget_exhausted(issue)
                return False

        if check_budget():
            for index, record in enumerate(variant_records):
                if not check_budget():
                    break
                record_sizes[index] = _compact_json_size(record)
                sum_sizes += record_sizes[index]
            if not aborted and not check_budget():
                pass
            if not aborted:
                while k > 0 and size_now() > max_output_bytes:
                    if not check_budget():
                        break
                    drop_last()
                    if not check_budget():
                        break
                if not aborted and k == 0 and size_now() > max_output_bytes:
                    coverage = "PARTIAL"

        if aborted:
            k = 0
            processes: list[dict] = []
            coverage = final_coverage(processes)
        else:
            processes = variant_records[:k]
            coverage = final_coverage(processes)
            if not check_budget():
                k = 0
                processes = []
                coverage = final_coverage(processes)

        def finalize_candidate(
            candidate_processes: list[dict], candidate_coverage: str
        ) -> dict:
            nonlocal k
            observation = build(candidate_processes, candidate_coverage)
            if _compact_json_size(observation) > max_output_bytes:
                if k > 0:
                    variant_omissions.add("OUTPUT_BYTE_LIMIT", k)
                k = 0
                observation = build([], final_coverage([]))
            return observation

        candidate = finalize_candidate(processes, coverage)
        if not aborted and not check_budget():
            k = 0
            candidate = finalize_candidate([], final_coverage([]))
        validated = _validate_observation(candidate)
        if not aborted and not check_budget():
            k = 0
            candidate = finalize_candidate([], final_coverage([]))
            validated = _validate_observation(candidate)
        return validated

    normal_variants: dict[int, dict] = {}
    min_normal_width = len(str(started_mono))
    max_normal_width = len(str(normal_probe_end_mono))
    for width in range(min_normal_width, max_normal_width + 1):
        upper = min((10 ** width) - 1, normal_probe_end_mono)
        normal_variants[width] = prepare_variant(
            force_elapsed=False,
            end_utc=probe_end_utc,
            end_mono=upper,
        )
    elapsed_variant = prepare_variant(
        force_elapsed=True,
        end_utc=probe_end_utc,
        end_mono=elapsed_probe_end_mono,
    )
    ended_utc = _read_utc_now(utc_now)
    ended_mono = _read_monotonic_ns(monotonic_ns)
    if ended_utc < started_utc or ended_mono < started_mono:
        raise _InvalidClockValue("INVALID_CLOCK_VALUE")
    if ended_mono - started_mono > max_elapsed_ns:
        selected = elapsed_variant
    else:
        selected = normal_variants[len(str(ended_mono))]
    selected["ended_utc"] = ended_utc
    selected["ended_monotonic_ns"] = ended_mono
    return selected


def _validate_observation(observation: object) -> dict:
    if not _is_fixed_shape_dict(observation, _OBSERVATION_KEYS):
        raise ValueError("INVALID_OBSERVATION")
    if type(observation["version"]) is not int or observation["version"] != SCHEMA_VERSION:
        raise ValueError("INVALID_OBSERVATION")
    if (
        type(observation["visibility"]) is not str
        or observation["visibility"] != VISIBILITY
    ):
        raise ValueError("INVALID_OBSERVATION")
    coverage = observation["coverage"]
    if (
        type(coverage) is not str
        or len(coverage) > _MAX_COVERAGE_LENGTH
        or not coverage.isascii()
        or coverage not in COVERAGE_VALUES
    ):
        raise ValueError("INVALID_OBSERVATION")
    boot_id = observation["boot_id"]
    if boot_id is not None:
        if (
            type(boot_id) is not str
            or len(boot_id) > _MAX_BOOT_ID_LENGTH
            or not boot_id.isascii()
            or not _BOOT_ID_RE.fullmatch(boot_id)
        ):
            raise ValueError("INVALID_OBSERVATION")
    if coverage != "UNAVAILABLE" and boot_id is None:
        raise ValueError("INVALID_OBSERVATION")
    started_utc_text = observation["started_utc"]
    ended_utc_text = observation["ended_utc"]
    if (
        type(started_utc_text) is not str
        or len(started_utc_text) != _MAX_UTC_LENGTH
        or type(ended_utc_text) is not str
        or len(ended_utc_text) != _MAX_UTC_LENGTH
    ):
        raise ValueError("INVALID_OBSERVATION")
    started_utc = _parse_utc(started_utc_text)
    ended_utc = _parse_utc(ended_utc_text)
    if ended_utc < started_utc:
        raise ValueError("INVALID_OBSERVATION")
    started_mono = observation["started_monotonic_ns"]
    ended_mono = observation["ended_monotonic_ns"]
    for value in (started_mono, ended_mono):
        if type(value) is not int or value < 0 or value > _MAX_MONOTONIC_NS:
            raise ValueError("INVALID_OBSERVATION")
    if ended_mono < started_mono:
        raise ValueError("INVALID_OBSERVATION")
    limits = _validate_limits_payload(observation["limits"])
    max_output_bytes = limits["max_output_bytes"]

    omissions = observation["omissions"]
    if type(omissions) is not list or len(omissions) > _MAX_OMISSION_CODES:
        raise ValueError("INVALID_OBSERVATION")
    targets = observation["targets"]
    if type(targets) is not list:
        raise ValueError("INVALID_OBSERVATION")
    if len(targets) * _MIN_TARGET_RECORD_BYTES > max_output_bytes:
        raise ValueError("INVALID_OBSERVATION")
    processes = observation["processes"]
    if type(processes) is not list:
        raise ValueError("INVALID_OBSERVATION")
    if (
        len(processes) > limits["max_records"]
        or len(processes) > limits["max_pids"]
    ):
        raise ValueError("INVALID_OBSERVATION")
    if len(processes) * _MIN_PROCESS_RECORD_BYTES > max_output_bytes:
        raise ValueError("INVALID_OBSERVATION")
    if coverage == "UNAVAILABLE" and processes:
        raise ValueError("INVALID_OBSERVATION")

    minimum_bytes = 0

    def charge_minimum(amount: int) -> None:
        nonlocal minimum_bytes
        minimum_bytes += amount
        if minimum_bytes > max_output_bytes:
            raise ValueError("INVALID_OBSERVATION")

    omission_codes: list[str] = []
    for entry in omissions:
        if not _is_fixed_shape_dict(entry, _OMISSION_KEYS):
            raise ValueError("INVALID_OBSERVATION")
        charge_minimum(_MIN_OMISSION_RECORD_BYTES)
        code = entry["reason_code"]
        count = entry["count"]
        if (
            type(code) is not str
            or len(code) > _MAX_REASON_CODE_LENGTH
            or not code.isascii()
            or not _REASON_CODE_RE.fullmatch(code)
        ):
            raise ValueError("INVALID_OBSERVATION")
        if code not in _OMISSION_REASONS:
            raise ValueError("INVALID_OBSERVATION")
        if type(count) is not int or count < 1:
            raise ValueError("INVALID_OBSERVATION")
        decimal_lower_bound = ((count.bit_length() - 1) * 30102) // 100000 + 1
        if decimal_lower_bound > max_output_bytes:
            raise ValueError("INVALID_OBSERVATION")
        omission_codes.append(code)
    if omission_codes != sorted(set(omission_codes)):
        raise ValueError("INVALID_OBSERVATION")

    target_order: list[tuple[str, str]] = []
    target_ids: set[str] = set()
    for entry in targets:
        if not _is_fixed_shape_dict(entry, _TARGET_KEYS):
            raise ValueError("INVALID_OBSERVATION")
        charge_minimum(_MIN_TARGET_RECORD_BYTES)
        kind = entry["kind"]
        digest = entry["digest"]
        if (
            type(kind) is not str
            or len(kind) > _MAX_TARGET_KIND_LENGTH
            or not kind.isascii()
            or kind not in TARGET_KINDS
            or type(digest) is not str
            or len(digest) != 64
            or not digest.isascii()
            or not _SHA256_RE.fullmatch(digest)
            or digest in target_ids
        ):
            raise ValueError("INVALID_OBSERVATION")
        target_ids.add(digest)
        target_order.append((kind, digest))
    if target_order != sorted(target_order):
        raise ValueError("INVALID_OBSERVATION")

    identities: set[tuple[int, str, str]] = set()
    observed_pids: set[int] = set()
    order: list[tuple[int, str, str]] = []
    for record in processes:
        if not _is_fixed_shape_dict(record, _PROCESS_KEYS):
            raise ValueError("INVALID_OBSERVATION")
        charge_minimum(_MIN_PROCESS_RECORD_BYTES)
        parsed = _validate_process(
            record,
            boot_id,
            target_ids,
            max_output_bytes,
            charge_minimum,
        )
        identity = parsed["identity"]
        pid = identity[0]
        if identity in identities or pid in observed_pids:
            raise ValueError("INVALID_OBSERVATION")
        identities.add(identity)
        observed_pids.add(pid)
        order.append(identity)
    if order != sorted(order):
        raise ValueError("INVALID_OBSERVATION")
    for record in processes:
        for link in ("parent", "group_leader"):
            identity = record[link]
            if identity is not None:
                key = (identity["pid"], identity["boot_id"], identity["start_ticks"])
                if key not in identities:
                    raise ValueError("INVALID_OBSERVATION")
        if record["parent"] is not None and record["parent"]["pid"] != record["ppid"]:
            raise ValueError("INVALID_OBSERVATION")
        if record["group_leader"] is not None and record["group_leader"]["pid"] != record["pgid"]:
            raise ValueError("INVALID_OBSERVATION")
        if record["relationships_complete"]:
            if record["ppid"] > 0 and (
                record["parent"] is None or record["ppid"] == record["pid"]
            ):
                raise ValueError("INVALID_OBSERVATION")
            if record["pgid"] > 0 and record["group_leader"] is None:
                raise ValueError("INVALID_OBSERVATION")
    if coverage == "COMPLETE":
        if omissions or any(
            not record["relationships_complete"] or not record["references_complete"]
            for record in processes
        ):
            raise ValueError("INVALID_OBSERVATION")
        if ended_mono - started_mono > limits["max_elapsed_ms"] * 1_000_000:
            raise ValueError("INVALID_OBSERVATION")
    if coverage == "PARTIAL" and not omissions:
        raise ValueError("INVALID_OBSERVATION")
    _bounded_compact_json_size(observation, max_output_bytes)
    return observation


def _validate_identity(value: object, boot_id: object) -> dict:
    if not _is_fixed_shape_dict(value, _IDENTITY_KEYS):
        raise ValueError("INVALID_OBSERVATION")
    pid = value["pid"]
    link_boot = value["boot_id"]
    start = value["start_ticks"]
    if type(pid) is not int or pid <= 0 or pid > _MAX_PID_VALUE:
        raise ValueError("INVALID_OBSERVATION")
    if (
        type(link_boot) is not str
        or len(link_boot) > _MAX_BOOT_ID_LENGTH
        or not link_boot.isascii()
        or not _BOOT_ID_RE.fullmatch(link_boot)
    ):
        raise ValueError("INVALID_OBSERVATION")
    if boot_id is not None and link_boot != boot_id:
        raise ValueError("INVALID_OBSERVATION")
    if (
        type(start) is not str
        or len(start) > _MAX_START_TICKS_LENGTH
        or not start.isascii()
        or not _DECIMAL_RE.fullmatch(start)
    ):
        raise ValueError("INVALID_OBSERVATION")
    if len(start) > 1 and start.startswith("0"):
        raise ValueError("INVALID_OBSERVATION")
    return value


def _validate_process(
    record: object,
    boot_id: object,
    target_ids: set[str],
    max_output_bytes: int,
    charge_minimum: Callable[[int], None],
) -> dict:
    if not _is_fixed_shape_dict(record, _PROCESS_KEYS):
        raise ValueError("INVALID_OBSERVATION")
    pid = record["pid"]
    if type(pid) is not int or pid <= 0 or pid > _MAX_PID_VALUE:
        raise ValueError("INVALID_OBSERVATION")
    start = record["start_ticks"]
    if (
        type(start) is not str
        or len(start) > _MAX_START_TICKS_LENGTH
        or not start.isascii()
        or not _DECIMAL_RE.fullmatch(start)
    ):
        raise ValueError("INVALID_OBSERVATION")
    if len(start) > 1 and start.startswith("0"):
        raise ValueError("INVALID_OBSERVATION")
    for field in ("ppid", "pgid", "session_id"):
        number = record[field]
        if type(number) is not int or number < 0 or number > _MAX_PID_VALUE:
            raise ValueError("INVALID_OBSERVATION")
    executable = record["executable"]
    if (
        type(executable) is not str
        or len(executable) > _MAX_EXECUTABLE_NAME_LENGTH
        or not executable.isascii()
        or (executable != "UNKNOWN" and executable not in _KNOWN_EXECUTABLES)
    ):
        raise ValueError("INVALID_OBSERVATION")
    record_boot = record["boot_id"]
    if (
        type(record_boot) is not str
        or len(record_boot) > _MAX_BOOT_ID_LENGTH
        or not record_boot.isascii()
    ):
        raise ValueError("INVALID_OBSERVATION")
    if boot_id is not None and record_boot != boot_id:
        raise ValueError("INVALID_OBSERVATION")
    _validate_identity(
        {"pid": pid, "boot_id": record_boot, "start_ticks": start},
        boot_id,
    )
    for link in ("parent", "group_leader"):
        if record[link] is not None:
            _validate_identity(record[link], boot_id)
    for flag in ("relationships_complete", "references_complete"):
        if type(record[flag]) is not bool:
            raise ValueError("INVALID_OBSERVATION")
    refs = record["target_references"]
    if type(refs) is not list:
        raise ValueError("INVALID_OBSERVATION")
    if len(refs) * _MIN_REFERENCE_RECORD_BYTES > max_output_bytes:
        raise ValueError("INVALID_OBSERVATION")
    charge_minimum(len(refs) * _MIN_REFERENCE_RECORD_BYTES)
    ref_order: list[str] = []
    for ref in refs:
        if not _is_fixed_shape_dict(ref, _REFERENCE_KEYS):
            raise ValueError("INVALID_OBSERVATION")
        target_id = ref["target_id"]
        evidence = ref["evidence"]
        if (
            type(target_id) is not str
            or len(target_id) != 64
            or not target_id.isascii()
            or target_id not in target_ids
        ):
            raise ValueError("INVALID_OBSERVATION")
        if (
            type(evidence) is not list
            or not evidence
            or len(evidence) > len(_EVIDENCE_VALUES)
        ):
            raise ValueError("INVALID_OBSERVATION")
        if any(
            type(item) is not str
            or len(item) > _MAX_EVIDENCE_VALUE_LENGTH
            or not item.isascii()
            or item not in _EVIDENCE_VALUES
            for item in evidence
        ):
            raise ValueError("INVALID_OBSERVATION")
        if evidence != sorted(set(evidence)):
            raise ValueError("INVALID_OBSERVATION")
        ref_order.append(target_id)
    if ref_order != sorted(set(ref_order)):
        raise ValueError("INVALID_OBSERVATION")
    return {"identity": (pid, record_boot, start)}


def compare_process_observations(before: object, after: object) -> dict:
    """Compare two validated private observations without reads or side effects."""
    before_obs = _validate_observation(before)
    after_obs = _validate_observation(after)
    before_start = _parse_utc(before_obs["started_utc"])
    after_start = _parse_utc(after_obs["started_utc"])
    before_end = _parse_utc(before_obs["ended_utc"])
    if after_start < before_start or before_end > after_start:
        raise ValueError("INVALID_OBSERVATION")
    same_boot = (
        before_obs["boot_id"] is not None
        and before_obs["boot_id"] == after_obs["boot_id"]
    )
    if same_boot and before_obs["ended_monotonic_ns"] > after_obs["started_monotonic_ns"]:
        raise ValueError("INVALID_OBSERVATION")
    targets_match = before_obs["targets"] == after_obs["targets"]
    before_complete = before_obs["coverage"] == "COMPLETE"
    after_complete = after_obs["coverage"] == "COMPLETE"
    before_map = {_identity_key(record): record for record in before_obs["processes"]}
    after_map = {_identity_key(record): record for record in after_obs["processes"]}
    after_by_pid: dict[int, list[dict]] = {}
    for record in after_obs["processes"]:
        after_by_pid.setdefault(record["pid"], []).append(record)

    pre_existing: dict[str, dict] = {}
    surviving: dict[str, dict] = {}
    newly_observed: dict[str, dict] = {}
    confirmed_removed: dict[str, dict] = {}
    uncertain: dict[str, dict] = {}

    for key in sorted(before_map):
        before_record = before_map[key]
        pre_existing[key] = copy.deepcopy(before_record)
        if key in after_map:
            surviving[key] = copy.deepcopy(after_map[key])
            continue
        reasons: list[str] = []
        if not before_complete:
            reasons.append("BASELINE_INCOMPLETE")
        if not after_complete:
            reasons.append("FINAL_INCOMPLETE")
        if before_obs["boot_id"] is None or after_obs["boot_id"] is None:
            reasons.append("BOOT_ID_UNAVAILABLE")
        elif before_obs["boot_id"] != after_obs["boot_id"]:
            reasons.append("BOOT_ID_CHANGED")
        if not targets_match:
            reasons.append("TARGET_SET_CHANGED")
        pid = before_record["pid"]
        reused = same_boot and any(
            _identity_key(candidate) != key for candidate in after_by_pid.get(pid, [])
        )
        if reused:
            reasons.append("PID_REUSED")
        if reasons:
            uncertain[key] = {
                "before": copy.deepcopy(before_record),
                "after": None,
                "reason_codes": sorted(set(reasons)),
            }
        else:
            confirmed_removed[key] = copy.deepcopy(before_record)

    for key in sorted(after_map):
        if key in before_map:
            continue
        after_record = after_map[key]
        newly_observed[key] = copy.deepcopy(after_record)
        reasons = []
        if not before_complete:
            reasons.append("BASELINE_INCOMPLETE")
        if reasons:
            uncertain[key] = {
                "before": None,
                "after": copy.deepcopy(after_record),
                "reason_codes": sorted(set(reasons)),
            }

    if before_obs["coverage"] == "UNAVAILABLE" or after_obs["coverage"] == "UNAVAILABLE":
        overall_coverage = "UNAVAILABLE"
    elif (
        before_complete
        and after_complete
        and same_boot
        and targets_match
        and not uncertain
    ):
        overall_coverage = "COMPLETE"
    else:
        overall_coverage = "PARTIAL"

    return {
        "version": SCHEMA_VERSION,
        "visibility": VISIBILITY,
        "coverage": overall_coverage,
        "pre_existing": pre_existing,
        "surviving": surviving,
        "newly_observed": newly_observed,
        "confirmed_removed": confirmed_removed,
        "uncertain": uncertain,
    }
