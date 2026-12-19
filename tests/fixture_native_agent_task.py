"""Bounded test-owned agent task for installed Codex/Pi fixture qualification.

A copy of this file is committed into each synthetic trusted repository by the
host-only N21/N22 qualification cases.  The installed coding agent creates one
exact source edit and invokes this helper exactly once with the candidate test
Python executable.  The helper reads only the two declared owned fixture export
sets, performs one signed bucket creation and HeadBucket per fixture, observes
its own live process ancestry, and emits one bounded, strictly framed,
sanitized result envelope through its normal stdout.  The host qualification
harness validates that envelope and persists the private create-exclusive
receipt inside the synthetic checkout's Git metadata directory; the helper
never opens or writes the receipt path itself.

It never writes the source edit, never prints credentials, and never copies
environment values, raw argv, exceptions or environment into the frame.  The
witness validators and framing helpers below are also imported by the
deterministic helper tests.
"""
from __future__ import annotations

import contextlib
import http.client
import json
import os
import shutil
import stat
import sys
import time
import urllib.parse
from pathlib import Path

FIXTURE_SPECS = (("rustfs", "RUSTFS_"), ("edge", "EDGE_"))
EXPORT_SUFFIXES = ("ENDPOINT", "REGION", "BUCKET", "ACCESS_KEY", "SECRET_KEY")
PROBE_CONTROLS = (
    "CODEGRINDER_FIXTURE_PROBE_MARKER",
    "CODEGRINDER_FIXTURE_PROBE_URL",
)
ARTIFACT_DIRECTORY_ENV = "CODEGRINDER_CHECK_ARTIFACT_DIR"
RECEIPT_DIRECTORY = ".git/codegrinder-agent"
RECEIPT_NAME = "receipt.json"
MAX_RECEIPT_BYTES = 8192
FRAME_PREFIX = "@@CODEGRINDER_FIXTURE_HELPER_RESULT_V1@@"
FRAME_SUFFIX = "@@END_CODEGRINDER_FIXTURE_HELPER_RESULT_V1@@"
MAX_FRAME_OVERHEAD = 256
MAX_FRAME_BYTES = MAX_RECEIPT_BYTES + MAX_FRAME_OVERHEAD
MAX_ANCESTRY = 64
MAX_ARGUMENTS = 32
MAX_ARGUMENT_CHARS = 4096
MAX_CMDLINE_BYTES = 64 * 1024
MAX_MANIFEST_BYTES = 256 * 1024
MAX_SHEBANG_BYTES = 512
MAX_PACKAGE_ANCESTORS = 16
MAX_PATH_CHARS = 4096
MAX_PID_NAMESPACE_CHARS = 64
MAX_NS_PID_LEVELS = 16
MAX_WITNESS_PROCESSES = 512
MAX_WITNESS_THREADS = 256
MAX_WITNESS_PARENT_EDGES = 64
NATIVE_WITNESS_STATUSES = frozenset({
    "CONFIRMED", "MISSING", "INCOMPLETE", "CONTRADICTORY",
})
NATIVE_WITNESS_NAMESPACE_MODES = frozenset({"SAME", "NESTED", "UNKNOWN"})
NATIVE_WITNESS_REASON_CODES = frozenset({
    "NONE",
    "NO_HELPER",
    "PROC_UNAVAILABLE",
    "LIMIT_REACHED",
    "RACE",
    "MULTIPLE",
    "COMMAND_MISMATCH",
    "CWD_MISMATCH",
    "PID_NAMESPACE_MISMATCH",
    "PARENT_CHAIN_MISMATCH",
    "PROCESS_IDENTITY_MISMATCH",
    "EXECUTABLE_MISMATCH",
    "ARGV_INCOMPLETE",
    "CREDENTIAL_IN_ARGV",
})
NATIVE_WITNESS_INCOMPLETE_REASONS = frozenset({
    "PROC_UNAVAILABLE",
    "LIMIT_REACHED",
    "RACE",
    "ARGV_INCOMPLETE",
})
NATIVE_WITNESS_CONTRADICTORY_REASONS = frozenset({
    "MULTIPLE",
    "COMMAND_MISMATCH",
    "CWD_MISMATCH",
    "PID_NAMESPACE_MISMATCH",
    "PARENT_CHAIN_MISMATCH",
    "PROCESS_IDENTITY_MISMATCH",
    "EXECUTABLE_MISMATCH",
    "CREDENTIAL_IN_ARGV",
})
PI_PACKAGE_NAME = "@earendil-works/pi-coding-agent"
PI_PROCESS_TITLE = "pi"
PROCESS_FORMS = frozenset({
    "UNCLASSIFIED",
    "CODEX_NATIVE_EXECUTABLE",
    "PI_NODE_INSTALLED_SCRIPT",
    "PI_NODE_HIDDEN_SCRIPT",
})
FIXTURE_VALIDATION_FAILED = "FIXTURE_VALIDATION_FAILED"
FIXTURE_OWNERSHIP_INVALID = "FIXTURE_OWNERSHIP_INVALID"
FIXTURE_PROCESS_IDENTITY_INVALID = "FIXTURE_PROCESS_IDENTITY_INVALID"
FIXTURE_ENDPOINT_INVALID = "FIXTURE_ENDPOINT_INVALID"
FIXTURE_QUALIFICATION_FAILED = "FIXTURE_QUALIFICATION_FAILED"
FIXTURE_HELPER_BOOTSTRAP_FAILED = "FIXTURE_HELPER_BOOTSTRAP_FAILED"
FIXTURE_HELPER_EXECUTION_FAILED = "FIXTURE_HELPER_EXECUTION_FAILED"
FIXTURE_HELPER_OUTPUT_FAILED = "FIXTURE_HELPER_OUTPUT_FAILED"
FIXTURE_NATIVE_WITNESS_INCOMPLETE = "FIXTURE_NATIVE_WITNESS_INCOMPLETE"
S3_TRANSPORT_FAILURE_CODE = "FIXTURE_S3_TRANSPORT_FAILURE"
RECEIPT_MISSING_CODE = "FIXTURE_AGENT_RECEIPT_MISSING"
HELPER_FAILURE_CODES = frozenset({
    FIXTURE_VALIDATION_FAILED,
    FIXTURE_OWNERSHIP_INVALID,
    FIXTURE_PROCESS_IDENTITY_INVALID,
    FIXTURE_ENDPOINT_INVALID,
    FIXTURE_QUALIFICATION_FAILED,
    FIXTURE_HELPER_BOOTSTRAP_FAILED,
    FIXTURE_HELPER_EXECUTION_FAILED,
    FIXTURE_HELPER_OUTPUT_FAILED,
    S3_TRANSPORT_FAILURE_CODE,
})
MAX_FAILURE_IDS = 40
FIXTURE_FAILURE_IDS = tuple(
    f"{prefix.rstrip('_')}_{suffix}_{state}"
    for _fixture_id, prefix in FIXTURE_SPECS
    for suffix in EXPORT_SUFFIXES
    for state in ("MISSING", "EMPTY")
)
PREDICATE_FAILURE_IDS = (
    "PROBE_CONTROL_PRESENT",
    "ARTIFACT_DIRECTORY_PRESENT",
    "BUCKETS_NOT_DISTINCT",
    "ARGV_INSPECTION_INCOMPLETE",
    "CREDENTIAL_IN_ARGV",
    "UNEXPECTED_FIXTURE_EXPORT",
    "INSTALLED_AGENT_ANCESTRY_NOT_ESTABLISHED",
)
FIXTURE_CHECK_FAILURE_IDS = tuple(
    f"{prefix.rstrip('_')}_{suffix}"
    for _fixture_id, prefix in FIXTURE_SPECS
    for suffix in ("ENDPOINT_INVALID", "VALUE_INVALID", "BUCKET_INVALID")
)
FALLBACK_FAILURE_ID = "PAYLOAD_VALIDATION_FAILED"
HELPER_FAILURE_IDS = (
    FIXTURE_FAILURE_IDS
    + PREDICATE_FAILURE_IDS
    + FIXTURE_CHECK_FAILURE_IDS
    + (FALLBACK_FAILURE_ID,)
)
HELPER_FAILURE_ID_POSITIONS = {
    value: index for index, value in enumerate(HELPER_FAILURE_IDS)
}
_FAILURE_VALIDATION = FIXTURE_VALIDATION_FAILED
_FAILURE_OWNERSHIP = FIXTURE_OWNERSHIP_INVALID
_FAILURE_PROCESS = FIXTURE_PROCESS_IDENTITY_INVALID
_TRANSPORT_EXCEPTIONS = (OSError, http.client.HTTPException)
_NONCE_LENGTH = 32


class AgentTaskError(RuntimeError):
    """A bounded helper refusal with a safe, non-secret code."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


class HelperFrameError(ValueError):
    """A bounded, safe framing failure for helper stdout transport."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _safe_assertion(
    message: str, *, code: str, process_form: str | None = None,
) -> None:
    error = AssertionError(message)
    error.code = code
    if process_form is not None:
        error.process_form = process_form
    raise error


def _require(
    condition: object,
    message: str,
    *,
    code: str,
    process_form: str | None = None,
) -> None:
    if not condition:
        _safe_assertion(message, code=code, process_form=process_form)


def _valid_token(value: object) -> bool:
    return (
        isinstance(value, str)
        and 0 < len(value) <= 128
        and all(character.isalnum() or character in "_.-" for character in value)
    )


def export_names() -> tuple[str, ...]:
    return tuple(
        prefix + suffix
        for _fixture_id, prefix in FIXTURE_SPECS
        for suffix in EXPORT_SUFFIXES
    )


def receipt_path(checkout_root: Path) -> Path:
    return checkout_root / RECEIPT_DIRECTORY / RECEIPT_NAME


def _endpoint_identity(endpoint: object) -> str:
    if not isinstance(endpoint, str) or not endpoint:
        raise AgentTaskError(FIXTURE_ENDPOINT_INVALID)
    parsed = urllib.parse.urlsplit(endpoint)
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or not parsed.port
        or parsed.username
        or parsed.password
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
    ):
        raise AgentTaskError(FIXTURE_ENDPOINT_INVALID)
    return parsed.scheme + "://" + parsed.netloc


def _proc_stat(pid: int) -> tuple[int, str]:
    statline = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    fields = statline.rsplit(") ", 1)[1].split()
    return int(fields[1]), fields[19]


def _valid_pid_namespace(value: object) -> bool:
    if not isinstance(value, str) or len(value) > MAX_PID_NAMESPACE_CHARS:
        return False
    if not value.startswith("pid:[") or not value.endswith("]"):
        return False
    inode = value[5:-1]
    return (
        0 < len(inode) <= 32
        and inode.isascii()
        and inode.isdigit()
        and int(inode) > 0
    )


def _proc_namespace(pid: int) -> str:
    try:
        value = os.readlink(f"/proc/{pid}/ns/pid")
    except OSError:
        return ""
    return value if _valid_pid_namespace(value) else ""


def _proc_nspid(pid: int) -> list[int] | None:
    try:
        status = Path(f"/proc/{pid}/status").read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None
    for line in status.splitlines():
        if not line.startswith("NSpid:"):
            continue
        parts = line.partition(":")[2].split()
        if not 1 <= len(parts) <= MAX_NS_PID_LEVELS:
            return None
        values: list[int] = []
        for part in parts:
            if not part.isascii() or not part.isdigit():
                return None
            number = int(part)
            if number <= 0:
                return None
            values.append(number)
        return values
    return None


def _proc_cwd(pid: int) -> str:
    try:
        return os.readlink(f"/proc/{pid}/cwd")
    except OSError:
        return ""

def _proc_cmdline_raw(pid: int) -> tuple[bytes, bool]:
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as handle:
            raw = handle.read(MAX_CMDLINE_BYTES + 1)
    except OSError:
        return b"", False
    if len(raw) > MAX_CMDLINE_BYTES:
        return raw[:MAX_CMDLINE_BYTES], False
    if not raw or not raw.endswith(b"\0"):
        return raw, False
    return raw, True


def _decode_cmdline(raw: bytes) -> list[str]:
    return [part.decode("utf-8", "replace") for part in raw.split(b"\0") if part]


def _proc_cmdline(pid: int) -> list[str]:
    raw, complete = _proc_cmdline_raw(pid)
    return _decode_cmdline(raw) if complete else []


def _proc_exe(pid: int) -> str:
    try:
        return os.readlink(f"/proc/{pid}/exe")
    except OSError:
        return ""


def script_candidate_from_args(
    args: list[str], cwd: Path | None,
) -> str | None:
    """Find one bounded regular-file launcher candidate without assuming argv[1]."""
    if not isinstance(args, list):
        return None
    bounded = args[1:1 + MAX_ARGUMENTS]
    for value in bounded:
        if (
            not isinstance(value, str)
            or not value
            or value.startswith("-")
            or "\0" in value
            or len(value) > MAX_ARGUMENT_CHARS
        ):
            continue
        candidate = Path(value)
        if not candidate.is_absolute():
            if cwd is None:
                continue
            candidate = cwd / candidate
        try:
            if candidate.is_file():
                return os.path.realpath(candidate)
        except OSError:
            continue
    return None


def _script_from_args(pid: int, args: list[str]) -> str | None:
    if len(args) < 2:
        return None
    try:
        cwd: Path | None = Path(os.readlink(f"/proc/{pid}/cwd"))
    except OSError:
        cwd = None
    return script_candidate_from_args(args, cwd)


def _is_pytest_argv(args: list[str]) -> bool:
    for index, value in enumerate(args):
        if not isinstance(value, str) or not value:
            continue
        if os.path.basename(value) == "pytest":
            return True
        if value == "-m" and index + 1 < len(args) and args[index + 1] == "pytest":
            return True
    return False


def _is_within(path: str, root: Path) -> bool:
    try:
        resolved = Path(os.path.realpath(path))
        base = Path(os.path.realpath(root))
        resolved.relative_to(base)
    except (OSError, ValueError):
        return False
    return True


def _looks_like_installed_agent(path: str) -> bool:
    if not isinstance(path, str) or not path:
        return False
    try:
        resolved = Path(os.path.realpath(path))
    except OSError:
        return False
    name = resolved.name.lower()
    if name in {"codex", "codex.exe", "pi"}:
        return True
    parts = [part.lower() for part in resolved.parts]
    return "@earendil-works" in parts and "pi-coding-agent" in parts


def _agent_candidate(
    entry: dict[str, object], checkout_root: Path, args: list[str] | None = None,
) -> bool:
    for field in ("exe", "script"):
        value = entry.get(field)
        if not isinstance(value, str) or not value:
            continue
        resolved = os.path.realpath(value)
        if _is_within(resolved, checkout_root) or _is_within(
            resolved, checkout_root.parent
        ):
            continue
        if _looks_like_installed_agent(resolved):
            return True
    # Pi sets process.title, which can overwrite the script argument in
    # /proc/<pid>/cmdline.  Only the exact bounded title under a Node
    # interpreter is an in-memory hint here; the validator still requires the
    # installed package, interpreter, invocation and JSON completion together.
    if args == [PI_PROCESS_TITLE]:
        exe = entry.get("exe")
        if isinstance(exe, str) and exe:
            resolved_exe = os.path.realpath(exe)
            if (
                not _is_within(resolved_exe, checkout_root)
                and not _is_within(resolved_exe, checkout_root.parent)
                and Path(resolved_exe).name.lower() == "node"
            ):
                return True
    return False


def _collect_ancestry(
    checkout_root: Path,
) -> tuple[list[dict[str, object]], list[bytes], int | None, bool, bool, list[bool]]:
    try:
        boot_id = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip()
    except OSError:
        boot_id = ""
    entries: list[dict[str, object]] = []
    cmdlines: list[bytes] = []
    candidates: list[bool] = []
    pytest_index: int | None = None
    pytest_boundary_pid: int | None = None
    ancestry_complete = bool(boot_id)
    argv_complete = True
    seen: set[int] = set()
    pid = os.getpid()
    while True:
        if pid <= 0:
            break
        if len(entries) >= MAX_ANCESTRY:
            ancestry_complete = False
            break
        if pid in seen:
            ancestry_complete = False
            break
        seen.add(pid)
        try:
            ppid, start_ticks = _proc_stat(pid)
        except (OSError, ValueError, IndexError):
            ancestry_complete = False
            break
        raw, raw_complete = _proc_cmdline_raw(pid)
        argv_complete = argv_complete and raw_complete
        args = _decode_cmdline(raw) if raw_complete else []
        cmdlines.append(raw)
        if _is_pytest_argv(args):
            pytest_index = len(entries)
            pytest_boundary_pid = pid
            break
        namespace = _proc_namespace(pid)
        if not _valid_pid_namespace(namespace):
            ancestry_complete = False
            break
        entry: dict[str, object] = {
            "pid": pid,
            "ppid": ppid,
            "boot_id": boot_id,
            "start_ticks": start_ticks,
            "exe": _proc_exe(pid),
            "script": _script_from_args(pid, args),
            "namespace": namespace,
        }
        entries.append(entry)
        candidates.append(_agent_candidate(entry, checkout_root, args))
        if ppid == 0:
            break
        if ppid in seen:
            ancestry_complete = False
            break
        pid = ppid
    if not entries:
        ancestry_complete = False
    for index in range(len(entries) - 1):
        if entries[index]["ppid"] != entries[index + 1]["pid"]:
            ancestry_complete = False
    if entries:
        last_ppid = entries[-1]["ppid"]
        if pytest_boundary_pid is not None:
            if last_ppid != pytest_boundary_pid:
                ancestry_complete = False
        elif last_ppid != 0:
            ancestry_complete = False
    return (
        entries, cmdlines, pytest_index, ancestry_complete, argv_complete, candidates,
    )


def _has_installed_agent_ancestor(
    candidates: list[bool],
    pytest_index: int | None = None,
) -> bool:
    # The helper is invoked by a coding agent that is a child of the pytest
    # qualification process.  Stop at the test runner so an outer build/editor
    # agent process cannot masquerade as the admitted fixture agent.
    limit = pytest_index if pytest_index is not None else len(candidates)
    return any(candidates[1:limit])


def _write_receipt_exclusive(checkout_root: Path, payload: dict[str, object]) -> Path:
    directory = checkout_root / RECEIPT_DIRECTORY
    if directory.is_symlink():
        raise AgentTaskError("RECEIPT_DIRECTORY_UNSAFE")
    directory.mkdir(mode=0o700, exist_ok=True)
    if directory.is_symlink() or not directory.is_dir():
        raise AgentTaskError("RECEIPT_DIRECTORY_UNSAFE")
    os.chmod(directory, 0o700)
    data = (json.dumps(payload, sort_keys=True, indent=2) + "\n").encode("utf-8")
    if len(data) > MAX_RECEIPT_BYTES:
        raise AgentTaskError("RECEIPT_TOO_LARGE")
    path = directory / RECEIPT_NAME
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
    )
    descriptor = os.open(path, flags, 0o600)
    created = True
    try:
        os.fchmod(descriptor, 0o600)
        offset = 0
        while offset < len(data):
            offset += os.write(descriptor, data[offset:])
        os.fsync(descriptor)
    except BaseException:
        try:
            if created:
                os.unlink(path)
        except OSError:
            pass
        raise
    finally:
        os.close(descriptor)
    return path


def _serialize_contains_secret(payload: dict[str, object], secrets: list[str]) -> bool:
    text = json.dumps(payload, sort_keys=True)
    return any(
        isinstance(secret, str) and secret and secret in text
        for secret in secrets
    )


def _strict_json_loads(raw: str) -> object:
    def reject_constant(value: str) -> None:
        raise ValueError(value)

    def reject_duplicates(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate key")
            result[key] = value
        return result

    try:
        return json.loads(
            raw,
            parse_constant=reject_constant,
            object_pairs_hook=reject_duplicates,
        )
    except (TypeError, ValueError, RecursionError) as exc:
        raise HelperFrameError("FIXTURE_NATIVE_EVIDENCE_AMBIGUOUS") from exc


def _validate_failure_ids(value: object) -> None:
    if not isinstance(value, list) or len(value) > MAX_FAILURE_IDS:
        raise AgentTaskError(FIXTURE_VALIDATION_FAILED)
    previous = -1
    for item in value:
        if not isinstance(item, str):
            raise AgentTaskError(FIXTURE_VALIDATION_FAILED)
        position = HELPER_FAILURE_ID_POSITIONS.get(item)
        if position is None or position <= previous:
            raise AgentTaskError(FIXTURE_VALIDATION_FAILED)
        previous = position


def _validate_payload_schema(payload: object) -> dict[str, object]:
    if not isinstance(payload, dict):
        raise AgentTaskError(FIXTURE_VALIDATION_FAILED)
    required = {
        "version", "nonce", "pid", "completed", "fixtures",
        "observations", "ancestry",
    }
    allowed_failure_keys = {"failure_code", "failure_ids"}
    keys = set(payload)
    if not required <= keys or not keys <= required | allowed_failure_keys:
        raise AgentTaskError(FIXTURE_VALIDATION_FAILED)
    failure_code: object = None
    if keys != required:
        if payload.get("completed") is not False:
            raise AgentTaskError(FIXTURE_VALIDATION_FAILED)
        if "failure_code" not in keys:
            raise AgentTaskError(FIXTURE_VALIDATION_FAILED)
        failure_code = payload.get("failure_code")
        if not isinstance(failure_code, str) or failure_code not in HELPER_FAILURE_CODES:
            raise AgentTaskError(FIXTURE_VALIDATION_FAILED)
    if "failure_ids" in keys:
        if payload.get("completed") is not False or failure_code is None:
            raise AgentTaskError(FIXTURE_VALIDATION_FAILED)
        _validate_failure_ids(payload["failure_ids"])
    if type(payload["version"]) is not int or payload["version"] != 1:
        raise AgentTaskError(FIXTURE_VALIDATION_FAILED)
    nonce = payload["nonce"]
    if (
        not isinstance(nonce, str)
        or len(nonce) != _NONCE_LENGTH
        or any(character not in "0123456789abcdef" for character in nonce)
    ):
        raise AgentTaskError(FIXTURE_VALIDATION_FAILED)
    if type(payload["pid"]) is not int or payload["pid"] <= 0:
        raise AgentTaskError(FIXTURE_VALIDATION_FAILED)
    completed = payload["completed"]
    if type(completed) is not bool:
        raise AgentTaskError(FIXTURE_VALIDATION_FAILED)
    if completed and failure_code is not None:
        raise AgentTaskError(FIXTURE_VALIDATION_FAILED)
    if completed and "failure_ids" in keys:
        raise AgentTaskError(FIXTURE_VALIDATION_FAILED)

    observations = payload["observations"]
    observation_keys = {
        "declared_exports_present",
        "declared_exports_nonempty",
        "probe_controls_absent",
        "artifact_directory_absent",
        "distinct_buckets",
        "credentials_absent_from_argv",
        "unexpected_exports_absent",
    }
    if not isinstance(observations, dict) or set(observations) != observation_keys:
        raise AgentTaskError(FIXTURE_VALIDATION_FAILED)
    expected_names = set(export_names())
    for key in ("declared_exports_present", "declared_exports_nonempty"):
        values = observations[key]
        if not isinstance(values, dict) or set(values) != expected_names:
            raise AgentTaskError(FIXTURE_VALIDATION_FAILED)
        if any(type(value) is not bool for value in values.values()):
            raise AgentTaskError(FIXTURE_VALIDATION_FAILED)
    for key in (
        "probe_controls_absent", "artifact_directory_absent",
        "distinct_buckets", "credentials_absent_from_argv",
        "unexpected_exports_absent",
    ):
        if type(observations[key]) is not bool:
            raise AgentTaskError(FIXTURE_VALIDATION_FAILED)

    fixtures = payload["fixtures"]
    if not isinstance(fixtures, list) or len(fixtures) > len(FIXTURE_SPECS):
        raise AgentTaskError(FIXTURE_VALIDATION_FAILED)
    expected_ids = [fixture_id for fixture_id, _prefix in FIXTURE_SPECS]
    if [item.get("fixture_id") for item in fixtures if isinstance(item, dict)] != (
        expected_ids[:len(fixtures)]
    ):
        raise AgentTaskError(FIXTURE_VALIDATION_FAILED)
    if completed and len(fixtures) != len(FIXTURE_SPECS):
        raise AgentTaskError(FIXTURE_VALIDATION_FAILED)
    for item in fixtures:
        if not isinstance(item, dict) or set(item) != {
            "fixture_id", "endpoint_identity", "bucket",
            "create_status", "head_status",
        }:
            raise AgentTaskError(FIXTURE_VALIDATION_FAILED)
        fixture_id = item["fixture_id"]
        if not isinstance(fixture_id, str) or fixture_id not in expected_ids:
            raise AgentTaskError(FIXTURE_VALIDATION_FAILED)
        identity = item["endpoint_identity"]
        if not isinstance(identity, str) or _endpoint_identity(identity) != identity:
            raise AgentTaskError(FIXTURE_VALIDATION_FAILED)
        bucket = item["bucket"]
        if (
            not isinstance(bucket, str)
            or not bucket.startswith("cg-")
            or not _valid_token(bucket)
        ):
            raise AgentTaskError(FIXTURE_VALIDATION_FAILED)
        for status_key in ("create_status", "head_status"):
            status = item[status_key]
            if type(status) is not int or not 100 <= status <= 599:
                raise AgentTaskError(FIXTURE_VALIDATION_FAILED)
    if len({item["fixture_id"] for item in fixtures if isinstance(item, dict)}) != len(fixtures):
        raise AgentTaskError(FIXTURE_VALIDATION_FAILED)

    ancestry = payload["ancestry"]
    if not isinstance(ancestry, list) or not 1 <= len(ancestry) <= MAX_ANCESTRY:
        raise AgentTaskError(FIXTURE_VALIDATION_FAILED)
    seen_pids: set[int] = set()
    for entry in ancestry:
        if not isinstance(entry, dict) or set(entry) != {
            "pid", "ppid", "boot_id", "start_ticks", "exe", "script",
            "namespace",
        }:
            raise AgentTaskError(FIXTURE_VALIDATION_FAILED)
        pid = entry["pid"]
        if type(pid) is not int or pid <= 0 or pid in seen_pids:
            raise AgentTaskError(FIXTURE_VALIDATION_FAILED)
        seen_pids.add(pid)
        ppid = entry["ppid"]
        if type(ppid) is not int or ppid < 0:
            raise AgentTaskError(FIXTURE_VALIDATION_FAILED)
        boot_id = entry["boot_id"]
        if not isinstance(boot_id, str) or not boot_id or len(boot_id) > 256 or "\0" in boot_id:
            raise AgentTaskError(FIXTURE_VALIDATION_FAILED)
        start_ticks = entry["start_ticks"]
        if (
            not isinstance(start_ticks, str)
            or not start_ticks.isdigit()
            or len(start_ticks) > 64
        ):
            raise AgentTaskError(FIXTURE_VALIDATION_FAILED)
        exe = entry["exe"]
        if not isinstance(exe, str) or len(exe) > MAX_PATH_CHARS or "\0" in exe:
            raise AgentTaskError(FIXTURE_VALIDATION_FAILED)
        script = entry["script"]
        if script is not None and (
            not isinstance(script, str)
            or len(script) > MAX_PATH_CHARS
            or "\0" in script
        ):
            raise AgentTaskError(FIXTURE_VALIDATION_FAILED)
        if not _valid_pid_namespace(entry["namespace"]):
            raise AgentTaskError(FIXTURE_VALIDATION_FAILED)
    if ancestry[0]["pid"] != payload["pid"]:
        raise AgentTaskError(FIXTURE_VALIDATION_FAILED)
    if completed:
        for index in range(len(ancestry) - 1):
            if ancestry[index]["ppid"] != ancestry[index + 1]["pid"]:
                raise AgentTaskError(FIXTURE_VALIDATION_FAILED)
    return payload


def _validate_payload_for_emission(
    payload: object,
    *,
    expected_nonce: str,
    secrets: list[str],
) -> dict[str, object]:
    validated = _validate_payload_schema(payload)
    if validated["nonce"] != expected_nonce:
        raise AgentTaskError(FIXTURE_VALIDATION_FAILED)
    if _serialize_contains_secret(validated, secrets):
        raise AgentTaskError(FIXTURE_VALIDATION_FAILED)
    pretty = (json.dumps(validated, sort_keys=True, indent=2) + "\n").encode("utf-8")
    if len(pretty) > MAX_RECEIPT_BYTES:
        raise AgentTaskError("RECEIPT_TOO_LARGE")
    compact = json.dumps(
        validated, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
    ).encode("utf-8")
    if len(compact) > MAX_RECEIPT_BYTES:
        raise AgentTaskError("RECEIPT_TOO_LARGE")
    return validated


def encode_helper_frame(payload: object) -> bytes:
    validated = _validate_payload_schema(payload)
    compact = json.dumps(
        validated, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
    ).encode("utf-8")
    if len(compact) > MAX_RECEIPT_BYTES:
        raise AgentTaskError("RECEIPT_TOO_LARGE")
    frame = (
        FRAME_PREFIX.encode("utf-8") + compact + FRAME_SUFFIX.encode("utf-8") + b"\n"
    )
    if len(frame) > MAX_FRAME_BYTES or len(frame) > MAX_RECEIPT_BYTES + MAX_FRAME_OVERHEAD:
        raise AgentTaskError("RECEIPT_TOO_LARGE")
    return frame


def parse_helper_frame(output: object) -> dict[str, object]:
    if isinstance(output, bytes):
        try:
            text = output.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise HelperFrameError("FIXTURE_NATIVE_EVIDENCE_AMBIGUOUS") from exc
    elif isinstance(output, str):
        text = output
    else:
        raise HelperFrameError("FIXTURE_NATIVE_EVIDENCE_INCOMPLETE")
    try:
        raw = text.encode("utf-8")
    except UnicodeError as exc:
        raise HelperFrameError("FIXTURE_NATIVE_EVIDENCE_AMBIGUOUS") from exc
    if len(raw) > MAX_FRAME_BYTES:
        raise HelperFrameError("FIXTURE_NATIVE_EVIDENCE_AMBIGUOUS")
    if not text:
        raise HelperFrameError("FIXTURE_NATIVE_EVIDENCE_MISSING")
    body = text[:-1] if text.endswith("\n") else text
    if "\n" in body or "\r" in body:
        raise HelperFrameError("FIXTURE_NATIVE_EVIDENCE_AMBIGUOUS")
    if not body.startswith(FRAME_PREFIX):
        if FRAME_PREFIX in body:
            raise HelperFrameError("FIXTURE_NATIVE_EVIDENCE_AMBIGUOUS")
        raise HelperFrameError("FIXTURE_NATIVE_EVIDENCE_MISSING")
    if not body.endswith(FRAME_SUFFIX):
        raise HelperFrameError("FIXTURE_NATIVE_EVIDENCE_INCOMPLETE")
    json_text = body[len(FRAME_PREFIX):-len(FRAME_SUFFIX)]
    if (
        FRAME_PREFIX in json_text
        or FRAME_SUFFIX in json_text
        or len(json_text.encode("utf-8")) > MAX_RECEIPT_BYTES
    ):
        raise HelperFrameError("FIXTURE_NATIVE_EVIDENCE_AMBIGUOUS")
    parsed = _strict_json_loads(json_text)
    try:
        return _validate_payload_schema(parsed)
    except AgentTaskError as exc:
        raise HelperFrameError("FIXTURE_NATIVE_EVIDENCE_AMBIGUOUS") from exc


def _current_ancestry_entry() -> dict[str, object] | None:
    pid = os.getpid()
    try:
        boot_id = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not boot_id:
        return None
    try:
        ppid, start_ticks = _proc_stat(pid)
    except (OSError, ValueError, IndexError):
        return None
    namespace = _proc_namespace(pid)
    if not _valid_pid_namespace(namespace):
        return None
    return {
        "pid": pid,
        "ppid": ppid,
        "boot_id": boot_id,
        "start_ticks": start_ticks,
        "exe": _proc_exe(pid),
        "script": None,
        "namespace": namespace,
    }


def _emit_frame(frame: bytes) -> None:
    stdout = sys.stdout
    if stdout is None:
        raise OSError("stdout unavailable")
    stream = getattr(stdout, "buffer", None)
    if stream is not None:
        written = stream.write(frame)
        stream.flush()
        if written is not None and written != len(frame):
            raise OSError("short stdout write")
        return
    text = frame.decode("utf-8")
    written = stdout.write(text)
    stdout.flush()
    if written is not None and written != len(text):
        raise OSError("short stdout write")


def _run_helper(nonce: str) -> int:
    checkout_root = Path(__file__).resolve().parent
    environment = os.environ
    expected_names = export_names()
    secrets = [
        value
        for prefix in (item_prefix for _fixture_id, item_prefix in FIXTURE_SPECS)
        for suffix in ("ACCESS_KEY", "SECRET_KEY")
        for value in [environment.get(prefix + suffix)]
        if isinstance(value, str) and value
    ]
    ancestry: list[dict[str, object]] = []
    observations: dict[str, object] | None = None
    fixtures: list[dict[str, object]] = []
    failure = True
    failure_code: str | None = FIXTURE_HELPER_EXECUTION_FAILED
    failure_ids: list[str] = []
    exit_code = 24
    try:
        with open(os.devnull, "w", encoding="utf-8") as sink:
            with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
                (
                    ancestry, cmdlines, pytest_index, ancestry_complete,
                    argv_complete, candidates,
                ) = _collect_ancestry(checkout_root)
                present = {name: name in environment for name in expected_names}
                nonempty = {
                    name: bool(environment.get(name)) for name in expected_names
                }
                buckets = [
                    environment.get(prefix + "BUCKET")
                    for _fixture_id, prefix in FIXTURE_SPECS
                ]
                credentials = [
                    environment.get(prefix + suffix)
                    for _fixture_id, prefix in FIXTURE_SPECS
                    for suffix in ("ACCESS_KEY", "SECRET_KEY")
                ]
                expected_set = set(expected_names)
                unexpected = [
                    name
                    for name in environment
                    if any(name.startswith(prefix) for _fixture_id, prefix in FIXTURE_SPECS)
                    and name not in expected_set
                ]
                credential_in_argv = argv_complete and any(
                    isinstance(value, str)
                    and value
                    and any(value.encode("utf-8") in raw for raw in cmdlines)
                    for value in credentials
                )
                observations = {
                    "declared_exports_present": present,
                    "declared_exports_nonempty": nonempty,
                    "probe_controls_absent": all(
                        name not in environment for name in PROBE_CONTROLS
                    ),
                    "artifact_directory_absent": ARTIFACT_DIRECTORY_ENV not in environment,
                    "distinct_buckets": (
                        all(isinstance(bucket, str) and bucket for bucket in buckets)
                        and len(set(buckets)) == len(buckets)
                    ),
                    "credentials_absent_from_argv": argv_complete
                    and not credential_in_argv
                    and all(isinstance(value, str) and value for value in credentials),
                    "unexpected_exports_absent": not unexpected,
                }
                has_agent_candidate = _has_installed_agent_ancestor(
                    candidates, pytest_index,
                )
                actual_ancestor = (
                    ancestry_complete
                    and argv_complete
                    and has_agent_candidate
                )
                failure = not all((
                    observations["probe_controls_absent"],
                    observations["artifact_directory_absent"],
                    observations["distinct_buckets"],
                    observations["credentials_absent_from_argv"],
                    observations["unexpected_exports_absent"],
                    all(present.values()),
                    all(nonempty.values()),
                    actual_ancestor,
                ))
                if failure:
                    failure_code = FIXTURE_VALIDATION_FAILED
                    exit_code = 23
                    for _fixture_id, prefix in FIXTURE_SPECS:
                        tag = prefix.rstrip("_")
                        for suffix in EXPORT_SUFFIXES:
                            name = prefix + suffix
                            if not present[name]:
                                failure_ids.append(f"{tag}_{suffix}_MISSING")
                            elif not nonempty[name]:
                                failure_ids.append(f"{tag}_{suffix}_EMPTY")
                    if not observations["probe_controls_absent"]:
                        failure_ids.append("PROBE_CONTROL_PRESENT")
                    if not observations["artifact_directory_absent"]:
                        failure_ids.append("ARTIFACT_DIRECTORY_PRESENT")
                    if not observations["distinct_buckets"]:
                        failure_ids.append("BUCKETS_NOT_DISTINCT")
                    if not argv_complete:
                        failure_ids.append("ARGV_INSPECTION_INCOMPLETE")
                    elif credential_in_argv:
                        failure_ids.append("CREDENTIAL_IN_ARGV")
                    if not observations["unexpected_exports_absent"]:
                        failure_ids.append("UNEXPECTED_FIXTURE_EXPORT")
                    if not has_agent_candidate or (
                        not ancestry_complete and argv_complete
                    ):
                        failure_ids.append("INSTALLED_AGENT_ANCESTRY_NOT_ESTABLISHED")
                else:
                    if any(
                        index > 0
                        and entry.get("pid") == 1
                        and entry.get("ppid") == 0
                        and candidates[index]
                        for index, entry in enumerate(ancestry)
                    ):
                        # Bounded test-only observation window: the already
                        # started host witness can inspect this live helper and
                        # its namespace-launched agent. It never replaces an
                        # observation or changes fixture effects.
                        time.sleep(2.0)
                    try:
                        from fixture_runtime_support import IndependentS3
                    except BaseException:
                        failure = True
                        failure_code = FIXTURE_HELPER_BOOTSTRAP_FAILED
                        failure_ids = []
                        exit_code = 24
                    else:
                        for fixture_id, prefix in FIXTURE_SPECS:
                            tag = prefix.rstrip("_")
                            endpoint = environment[prefix + "ENDPOINT"]
                            region = environment[prefix + "REGION"]
                            bucket = environment[prefix + "BUCKET"]
                            access = environment[prefix + "ACCESS_KEY"]
                            secret = environment[prefix + "SECRET_KEY"]
                            try:
                                identity = _endpoint_identity(endpoint)
                            except AgentTaskError as exc:
                                failure = True
                                failure_code = (
                                    exc.code
                                    if isinstance(exc.code, str)
                                    and exc.code in HELPER_FAILURE_CODES
                                    else FIXTURE_VALIDATION_FAILED
                                )
                                failure_ids = [f"{tag}_ENDPOINT_INVALID"]
                                exit_code = 23
                                break
                            if not all(isinstance(value, str) and value for value in (
                                endpoint, region, bucket, access, secret,
                            )):
                                failure = True
                                failure_code = FIXTURE_VALIDATION_FAILED
                                failure_ids = [f"{tag}_VALUE_INVALID"]
                                exit_code = 23
                                break
                            if not bucket.startswith("cg-") or not _valid_token(bucket):
                                failure = True
                                failure_code = FIXTURE_VALIDATION_FAILED
                                failure_ids = [f"{tag}_BUCKET_INVALID"]
                                exit_code = 23
                                break
                            client = IndependentS3(endpoint, region, access, secret)
                            try:
                                create_status = client.create_bucket(bucket)
                                head_status = client.head_bucket(bucket)
                            except _TRANSPORT_EXCEPTIONS:
                                failure = True
                                failure_code = S3_TRANSPORT_FAILURE_CODE
                                failure_ids = []
                                exit_code = 23
                                break
                            except BaseException:
                                failure = True
                                failure_code = FIXTURE_HELPER_EXECUTION_FAILED
                                failure_ids = []
                                exit_code = 24
                                break
                            fixtures.append({
                                "fixture_id": fixture_id,
                                "endpoint_identity": identity,
                                "bucket": bucket,
                                "create_status": create_status,
                                "head_status": head_status,
                            })
                            if create_status not in (200, 204) or head_status != 200:
                                failure = True
                                failure_code = FIXTURE_QUALIFICATION_FAILED
                                failure_ids = []
                                exit_code = 23
                                break
                        if not failure:
                            failure_code = None
                            failure_ids = []
                            exit_code = 0
    except BaseException:
        if not ancestry:
            current = _current_ancestry_entry()
            if current is not None:
                ancestry = [current]
        failure = True
        failure_code = FIXTURE_HELPER_EXECUTION_FAILED
        failure_ids = []
        exit_code = 24
    if observations is None:
        return 24
    if not ancestry:
        current = _current_ancestry_entry()
        if current is not None:
            ancestry = [current]
    payload: dict[str, object] = {
        "version": 1,
        "nonce": nonce,
        "pid": os.getpid(),
        "completed": not failure,
        "fixtures": fixtures,
        "observations": observations,
        "ancestry": ancestry,
    }
    if failure and failure_code is not None:
        payload["failure_code"] = failure_code
        if failure_ids:
            payload["failure_ids"] = failure_ids
    if _serialize_contains_secret(payload, secrets):
        return 26
    try:
        _validate_payload_for_emission(
            payload, expected_nonce=nonce, secrets=secrets,
        )
        frame = encode_helper_frame(payload)
    except BaseException:
        safe_payload: dict[str, object] = {
            "version": 1,
            "nonce": nonce,
            "pid": os.getpid(),
            "completed": False,
            "fixtures": [],
            "observations": observations,
            "ancestry": ancestry,
            "failure_code": FIXTURE_VALIDATION_FAILED,
            "failure_ids": [FALLBACK_FAILURE_ID],
        }
        if _serialize_contains_secret(safe_payload, secrets):
            return 26
        try:
            _validate_payload_for_emission(
                safe_payload, expected_nonce=nonce, secrets=secrets,
            )
            frame = encode_helper_frame(safe_payload)
        except BaseException:
            return 24
        try:
            _emit_frame(frame)
        except BaseException:
            return 24
        return 24
    try:
        _emit_frame(frame)
    except BaseException:
        return 24
    return exit_code


def _read_bounded_regular(path: Path, limit: int) -> bytes:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise OSError("unsafe bounded file")
        data = os.read(descriptor, limit + 1)
    finally:
        os.close(descriptor)
    if len(data) > limit:
        raise OSError("bounded file exceeded")
    return data


def _pi_witness_failure(message: str) -> None:
    _safe_assertion(
        message,
        code=_FAILURE_PROCESS,
        process_form="UNCLASSIFIED",
    )


def resolve_installed_pi_witness(
    executable: str | os.PathLike[str], *, path_env: str | None = None,
) -> dict[str, str]:
    """Validate and describe the installed Pi package, launcher script and Node."""
    if isinstance(executable, os.PathLike):
        executable = os.fspath(executable)
    if not isinstance(executable, str) or not executable or "\0" in executable:
        _pi_witness_failure("installed Pi executable is unavailable")
    if len(executable) > MAX_PATH_CHARS:
        _pi_witness_failure("installed Pi executable path is too long")
    search_path = os.environ.get("PATH", "") if path_env is None else path_env
    candidate = Path(executable)
    if not candidate.is_absolute():
        resolved_name = shutil.which(executable, path=search_path)
        if not resolved_name:
            _pi_witness_failure("installed Pi executable is unavailable")
        candidate = Path(resolved_name)
    if not candidate.is_file() or not os.access(candidate, os.X_OK):
        _pi_witness_failure("installed Pi executable is unavailable")
    script = os.path.realpath(candidate)
    if len(script) > MAX_PATH_CHARS:
        _pi_witness_failure("installed Pi launcher path is too long")
    try:
        script_info = os.stat(script)
    except OSError:
        _pi_witness_failure("installed Pi launcher is unavailable")
    if not stat.S_ISREG(script_info.st_mode):
        _pi_witness_failure("installed Pi launcher is unavailable")

    manifest_path: str | None = None
    package_root_text: str | None = None
    bin_target: str | None = None
    parent = Path(script).parent
    for _ in range(MAX_PACKAGE_ANCESTORS):
        manifest_candidate = parent / "package.json"
        try:
            manifest_info = manifest_candidate.lstat()
        except FileNotFoundError:
            manifest_info = None
        except OSError:
            _pi_witness_failure("installed Pi package manifest is unavailable")
        if manifest_info is not None:
            if not stat.S_ISREG(manifest_info.st_mode) or stat.S_ISLNK(
                manifest_info.st_mode
            ):
                _pi_witness_failure("installed Pi package manifest is unsafe")
            try:
                raw_manifest = _read_bounded_regular(
                    manifest_candidate, MAX_MANIFEST_BYTES,
                )
                manifest_data = json.loads(raw_manifest.decode("utf-8"))
            except (OSError, UnicodeError, ValueError, RecursionError):
                _pi_witness_failure("installed Pi package manifest is malformed")
            if not isinstance(manifest_data, dict):
                _pi_witness_failure("installed Pi package manifest is malformed")
            if manifest_data.get("name") != PI_PACKAGE_NAME:
                _pi_witness_failure("installed Pi package name mismatch")
            bin_field = manifest_data.get("bin")
            if not isinstance(bin_field, dict):
                _pi_witness_failure("installed Pi package bin mapping is missing")
            target = bin_field.get("pi")
            if (
                not isinstance(target, str)
                or not target
                or "\0" in target
                or len(target) > MAX_PATH_CHARS
                or os.path.isabs(target)
            ):
                _pi_witness_failure("installed Pi package bin mapping is invalid")
            root_real = os.path.realpath(parent)
            target_real = os.path.realpath(parent / target)
            if target_real != script:
                _pi_witness_failure("installed Pi package bin mapping mismatch")
            if not _is_within(target_real, Path(root_real)):
                _pi_witness_failure("installed Pi package bin mapping escapes package")
            manifest_path = os.path.realpath(manifest_candidate)
            package_root_text = root_real
            bin_target = target
            break
        if parent.parent == parent:
            break
        parent = parent.parent
    if manifest_path is None or package_root_text is None or bin_target is None:
        _pi_witness_failure("installed Pi package manifest is missing")

    try:
        raw_script = _read_bounded_regular(Path(script), MAX_SHEBANG_BYTES)
    except OSError:
        _pi_witness_failure("installed Pi launcher cannot be read")
    first_line = raw_script.split(b"\n", 1)[0]
    if not first_line.startswith(b"#!"):
        _pi_witness_failure("installed Pi launcher shebang is missing")
    try:
        shebang = first_line[2:].decode("utf-8").strip()
    except UnicodeError:
        _pi_witness_failure("installed Pi launcher shebang is invalid")
    tokens = shebang.split()
    if not tokens:
        _pi_witness_failure("installed Pi launcher shebang is invalid")
    interpreter_token = tokens[0]
    if Path(interpreter_token).name == "env":
        if len(tokens) != 2:
            _pi_witness_failure("installed Pi environment shebang is unsupported")
        target_name = tokens[1]
        if (
            target_name.startswith("-")
            or "/" in target_name
            or Path(target_name).name != "node"
        ):
            _pi_witness_failure("installed Pi shebang does not select Node")
        node_path = shutil.which(target_name, path=search_path)
        if not node_path:
            _pi_witness_failure("installed Pi Node interpreter is unavailable")
        node_real = os.path.realpath(node_path)
    else:
        if len(tokens) != 1 or not os.path.isabs(interpreter_token):
            _pi_witness_failure("installed Pi shebang interpreter is invalid")
        if Path(interpreter_token).name != "node":
            _pi_witness_failure("installed Pi shebang does not select Node")
        if not os.path.isfile(interpreter_token) or not os.access(
            interpreter_token, os.X_OK
        ):
            _pi_witness_failure("installed Pi Node interpreter is unavailable")
        node_real = os.path.realpath(interpreter_token)
    if (
        len(node_real) > MAX_PATH_CHARS
        or Path(node_real).name != "node"
        or not os.path.isfile(node_real)
        or not os.access(node_real, os.X_OK)
    ):
        _pi_witness_failure("installed Pi Node interpreter is invalid")
    return {
        "package_name": PI_PACKAGE_NAME,
        "package_root": package_root_text,
        "manifest": manifest_path,
        "bin_name": "pi",
        "bin_target": bin_target,
        "script": script,
        "interpreter": node_real,
    }


def _validate_pi_witness(
    witness: object, checkout_root: Path,
) -> dict[str, str]:
    expected_keys = {
        "package_name", "package_root", "manifest", "bin_name",
        "bin_target", "script", "interpreter",
    }
    _require(
        isinstance(witness, dict) and set(witness) == expected_keys,
        "installed Pi witness schema is invalid",
        code=_FAILURE_PROCESS,
        process_form="UNCLASSIFIED",
    )
    assert isinstance(witness, dict)
    _require(
        witness.get("package_name") == PI_PACKAGE_NAME
        and witness.get("bin_name") == "pi",
        "installed Pi package identity mismatch",
        code=_FAILURE_PROCESS,
        process_form="UNCLASSIFIED",
    )
    for key in ("package_root", "manifest", "bin_target", "script", "interpreter"):
        value = witness.get(key)
        _require(
            isinstance(value, str)
            and bool(value)
            and len(value) <= MAX_PATH_CHARS
            and "\0" not in value,
            "installed Pi witness path is invalid",
            code=_FAILURE_PROCESS,
            process_form="UNCLASSIFIED",
        )
    script = str(witness["script"])
    interpreter = str(witness["interpreter"])
    for path in (script, interpreter):
        _require(
            not _is_within(path, checkout_root),
            "controlled executable is inside the synthetic checkout",
            code=_FAILURE_PROCESS,
            process_form="UNCLASSIFIED",
        )
        _require(
            not _is_within(path, checkout_root.parent),
            "controlled executable is inside the synthetic test case",
            code=_FAILURE_PROCESS,
            process_form="UNCLASSIFIED",
        )
    try:
        fresh = resolve_installed_pi_witness(script)
    except AssertionError:
        _pi_witness_failure("installed Pi witness revalidation failed")
    _require(
        fresh == witness,
        "installed Pi witness revalidation mismatch",
        code=_FAILURE_PROCESS,
        process_form="UNCLASSIFIED",
    )
    return fresh


def _validate_pi_fallback(
    evidence: object,
    witness: dict[str, str],
    expected_identity: object,
    checkout_root: Path,
) -> None:
    process_form = "PI_NODE_HIDDEN_SCRIPT"
    _require(
        isinstance(expected_identity, dict)
        and expected_identity.get("adapter") == "pi"
        and _valid_token(expected_identity.get("provider"))
        and _valid_token(expected_identity.get("model"))
        and _valid_token(expected_identity.get("reasoning_effort")),
        "installed Pi expected identity is invalid",
        code=_FAILURE_PROCESS,
        process_form=process_form,
    )
    assert isinstance(expected_identity, dict)
    _require(
        isinstance(evidence, dict)
        and set(evidence) == {"adapter", "invocation", "completion"},
        "installed Pi fallback evidence is invalid",
        code=_FAILURE_PROCESS,
        process_form=process_form,
    )
    assert isinstance(evidence, dict)
    _require(
        evidence.get("adapter") == "pi",
        "installed Pi fallback adapter mismatch",
        code=_FAILURE_PROCESS,
        process_form=process_form,
    )
    invocation = evidence.get("invocation")
    _require(
        isinstance(invocation, dict)
        and set(invocation) == {"executable", "arguments"},
        "installed Pi invocation evidence is invalid",
        code=_FAILURE_PROCESS,
        process_form=process_form,
    )
    assert isinstance(invocation, dict)
    executable = invocation.get("executable")
    _require(
        isinstance(executable, str)
        and bool(executable)
        and len(executable) <= MAX_PATH_CHARS
        and "\0" not in executable,
        "installed Pi invocation executable is invalid",
        code=_FAILURE_PROCESS,
        process_form=process_form,
    )
    assert isinstance(executable, str)
    if os.path.isabs(executable):
        _require(
            not _is_within(executable, checkout_root)
            and not _is_within(executable, checkout_root.parent),
            "controlled executable is inside the synthetic checkout",
            code=_FAILURE_PROCESS,
            process_form=process_form,
        )
        resolved_executable = os.path.realpath(executable)
    else:
        located = shutil.which(executable, path=os.environ.get("PATH", ""))
        _require(
            bool(located),
            "installed Pi invocation executable is unavailable",
            code=_FAILURE_PROCESS,
            process_form=process_form,
        )
        assert isinstance(located, str)
        _require(
            not _is_within(located, checkout_root)
            and not _is_within(located, checkout_root.parent),
            "controlled executable is inside the synthetic checkout",
            code=_FAILURE_PROCESS,
            process_form=process_form,
        )
        resolved_executable = os.path.realpath(located)
    _require(
        resolved_executable == witness["script"],
        "installed Pi invocation executable mismatch",
        code=_FAILURE_PROCESS,
        process_form=process_form,
    )
    arguments = invocation.get("arguments")
    _require(
        isinstance(arguments, list)
        and len(arguments) == 10
        and all(isinstance(item, str) and item for item in arguments),
        "installed Pi invocation arguments are invalid",
        code=_FAILURE_PROCESS,
        process_form=process_form,
    )
    assert isinstance(arguments, list)
    provider = expected_identity["provider"]
    model = expected_identity["model"]
    effort = expected_identity["reasoning_effort"]
    session_dir = arguments[9]
    _require(
        arguments[:9] == [
            "--mode", "json", "--provider", provider, "--model", model,
            "--thinking", effort, "--session-dir",
        ]
        and os.path.isabs(session_dir)
        and len(session_dir) <= MAX_PATH_CHARS
        and "\0" not in session_dir,
        "installed Pi invocation arguments mismatch",
        code=_FAILURE_PROCESS,
        process_form=process_form,
    )
    completion = evidence.get("completion")
    _require(
        isinstance(completion, dict)
        and set(completion) == {
            "validated", "provider", "model", "stop_reason",
            "event_count", "tool_calls",
        },
        "installed Pi completion evidence is invalid",
        code=_FAILURE_PROCESS,
        process_form=process_form,
    )
    assert isinstance(completion, dict)
    _require(
        completion.get("validated") is True
        and completion.get("provider") == provider
        and completion.get("model") == model
        and completion.get("stop_reason") == "stop"
        and type(completion.get("event_count")) is int
        and completion["event_count"] >= 1
        and type(completion.get("tool_calls")) is int
        and completion["tool_calls"] >= 1,
        "installed Pi validated completion evidence mismatch",
        code=_FAILURE_PROCESS,
        process_form=process_form,
    )


class HostWitness:
    """Bounded in-memory host process witness for one Codex helper lifetime."""

    def __init__(self, data: dict[str, object]):
        self._data = data
        self._consumed = False

    @property
    def consumed(self) -> bool:
        return self._consumed

    def data(self) -> dict[str, object]:
        return self._data

    def consume(self) -> None:
        if self._consumed:
            raise AgentTaskError("HOST_WITNESS_ALREADY_CONSUMED")
        self._consumed = True


def _witness_decision(
    status: str, namespace_mode: str, reason_code: str,
) -> dict[str, str]:
    return {
        "status": status,
        "namespace_mode": namespace_mode,
        "reason_code": reason_code,
    }


def _witness_process_valid(record: object) -> bool:
    if not isinstance(record, dict) or set(record) != {
        "pid", "ppid", "boot_id", "start_ticks", "exe", "namespace",
        "nspid", "cwd", "cmdline_complete", "credential_in_argv",
        "helper_argv_match", "cwd_match",
    }:
        return False
    if type(record["pid"]) is not int or record["pid"] <= 0:
        return False
    if type(record["ppid"]) is not int or record["ppid"] < 0:
        return False
    boot_id = record["boot_id"]
    if not isinstance(boot_id, str) or not boot_id or len(boot_id) > 256:
        return False
    if "\0" in boot_id:
        return False
    start_ticks = record["start_ticks"]
    if (
        not isinstance(start_ticks, str)
        or not start_ticks.isdigit()
        or len(start_ticks) > 64
    ):
        return False
    exe = record["exe"]
    if not isinstance(exe, str) or not exe or len(exe) > MAX_PATH_CHARS or "\0" in exe:
        return False
    if not _valid_pid_namespace(record["namespace"]):
        return False
    nspid = record["nspid"]
    if (
        not isinstance(nspid, list)
        or not 1 <= len(nspid) <= MAX_NS_PID_LEVELS
        or any(type(value) is not int or value <= 0 for value in nspid)
    ):
        return False
    cwd = record["cwd"]
    if cwd is not None and (
        not isinstance(cwd, str) or not cwd or len(cwd) > MAX_PATH_CHARS or "\0" in cwd
    ):
        return False
    for key in (
        "cmdline_complete", "credential_in_argv", "helper_argv_match", "cwd_match",
    ):
        if type(record[key]) is not bool:
            return False
    return True


def _witness_exe_matches(
    exe: str, expected_paths: set[str], checkout_root: Path,
) -> bool:
    resolved = os.path.realpath(exe)
    if _is_within(resolved, checkout_root) or _is_within(resolved, checkout_root.parent):
        return False
    if resolved not in expected_paths:
        return False
    return os.path.isfile(resolved) and os.access(resolved, os.X_OK)


def _evaluate_codex_host_witness(
    witness: object,
    *,
    ancestry: list[dict[str, object]],
    expected_nonce: str,
    expected_attempt_id: str | None,
    expected_helper_interpreter: str | None,
    expected_helper_script: str | None,
    expected_process_identity: dict,
    expected_executables: set[str] | None,
    checkout_root: Path,
) -> dict[str, str]:
    """Return the closed witness decision for one Codex receipt."""
    if witness is None:
        return _witness_decision("MISSING", "UNKNOWN", "NO_HELPER")
    if not isinstance(witness, HostWitness):
        return _witness_decision("INCOMPLETE", "UNKNOWN", "PROC_UNAVAILABLE")
    if witness.consumed:
        return _witness_decision(
            "CONTRADICTORY", "UNKNOWN", "PROCESS_IDENTITY_MISMATCH",
        )
    data = witness.data()
    if not isinstance(data, dict) or set(data) != {
        "version", "attempt_id", "admitted", "expected", "observations",
        "incomplete_reason",
    } or data.get("version") != 1:
        return _witness_decision("INCOMPLETE", "UNKNOWN", "PROC_UNAVAILABLE")
    observations = data.get("observations")
    if not isinstance(observations, list):
        return _witness_decision("INCOMPLETE", "UNKNOWN", "PROC_UNAVAILABLE")
    incomplete_reason = data.get("incomplete_reason")
    if incomplete_reason is not None and incomplete_reason not in NATIVE_WITNESS_REASON_CODES:
        incomplete_reason = "PROC_UNAVAILABLE"
    if not observations:
        if incomplete_reason == "NO_HELPER":
            return _witness_decision("MISSING", "UNKNOWN", "NO_HELPER")
        if incomplete_reason in NATIVE_WITNESS_CONTRADICTORY_REASONS:
            return _witness_decision(
                "CONTRADICTORY", "UNKNOWN", str(incomplete_reason),
            )
        if incomplete_reason in NATIVE_WITNESS_INCOMPLETE_REASONS:
            return _witness_decision(
                "INCOMPLETE", "UNKNOWN", str(incomplete_reason),
            )
        return _witness_decision("MISSING", "UNKNOWN", "NO_HELPER")
    if len(observations) > 1:
        return _witness_decision("CONTRADICTORY", "UNKNOWN", "MULTIPLE")
    if incomplete_reason not in (None, "NONE"):
        if incomplete_reason in NATIVE_WITNESS_CONTRADICTORY_REASONS:
            return _witness_decision(
                "CONTRADICTORY", "UNKNOWN", str(incomplete_reason),
            )
        if incomplete_reason in NATIVE_WITNESS_INCOMPLETE_REASONS:
            return _witness_decision(
                "INCOMPLETE", "UNKNOWN", str(incomplete_reason),
            )
        return _witness_decision("INCOMPLETE", "UNKNOWN", "PROC_UNAVAILABLE")
    observation = observations[0]
    if not isinstance(observation, dict):
        return _witness_decision("INCOMPLETE", "UNKNOWN", "PROC_UNAVAILABLE")
    processes = observation.get("processes")
    if not isinstance(processes, list) or not processes:
        return _witness_decision("INCOMPLETE", "UNKNOWN", "PROC_UNAVAILABLE")
    if len(processes) > MAX_WITNESS_PROCESSES + 1:
        return _witness_decision("INCOMPLETE", "UNKNOWN", "LIMIT_REACHED")
    for record in processes:
        if not _witness_process_valid(record):
            if isinstance(record, dict) and isinstance(record.get("nspid"), list):
                if len(record["nspid"]) > MAX_NS_PID_LEVELS:
                    return _witness_decision("INCOMPLETE", "UNKNOWN", "LIMIT_REACHED")
            return _witness_decision("INCOMPLETE", "UNKNOWN", "PROC_UNAVAILABLE")
    expected_data = data.get("expected")
    if not isinstance(expected_data, dict) or set(expected_data) != {
        "interpreter", "helper_script", "nonce", "checkout_root",
    }:
        return _witness_decision("INCOMPLETE", "UNKNOWN", "PROC_UNAVAILABLE")
    expected_interpreter = (
        os.path.realpath(expected_helper_interpreter)
        if isinstance(expected_helper_interpreter, str) and expected_helper_interpreter
        else None
    )
    expected_script_real = (
        os.path.realpath(expected_helper_script)
        if isinstance(expected_helper_script, str) and expected_helper_script
        else None
    )
    checkout_real = os.path.realpath(checkout_root)
    if (
        expected_interpreter is None
        or expected_script_real is None
        or not isinstance(expected_attempt_id, str)
        or not expected_attempt_id
    ):
        return _witness_decision("INCOMPLETE", "UNKNOWN", "PROC_UNAVAILABLE")
    if expected_data.get("checkout_root") != checkout_real:
        return _witness_decision("CONTRADICTORY", "UNKNOWN", "CWD_MISMATCH")
    if (
        not isinstance(expected_data.get("interpreter"), str)
        or os.path.realpath(expected_data["interpreter"]) != expected_interpreter
        or not isinstance(expected_data.get("helper_script"), str)
        or os.path.realpath(expected_data["helper_script"]) != expected_script_real
        or expected_data.get("nonce") != expected_nonce
    ):
        return _witness_decision("CONTRADICTORY", "UNKNOWN", "COMMAND_MISMATCH")
    if data.get("attempt_id") != expected_attempt_id:
        return _witness_decision(
            "CONTRADICTORY", "UNKNOWN", "PROCESS_IDENTITY_MISMATCH",
        )
    admitted = data.get("admitted")
    if not _witness_process_valid(admitted):
        return _witness_decision("INCOMPLETE", "UNKNOWN", "PROC_UNAVAILABLE")
    assert isinstance(admitted, dict)
    expected_pid = expected_process_identity.get("pid")
    expected_boot = expected_process_identity.get("boot_id")
    expected_start = expected_process_identity.get("start_ticks")
    if (
        admitted["pid"] != expected_pid
        or admitted["boot_id"] != expected_boot
        or admitted["start_ticks"] != expected_start
    ):
        return _witness_decision(
            "CONTRADICTORY", "UNKNOWN", "PROCESS_IDENTITY_MISMATCH",
        )
    expected_paths = {
        os.path.realpath(path)
        for path in (expected_executables or set())
        if isinstance(path, str) and path
    }
    if not expected_paths:
        return _witness_decision(
            "CONTRADICTORY", "UNKNOWN", "EXECUTABLE_MISMATCH",
        )
    if not _witness_exe_matches(admitted["exe"], expected_paths, checkout_root):
        return _witness_decision(
            "CONTRADICTORY", "UNKNOWN", "EXECUTABLE_MISMATCH",
        )
    by_pid: dict[int, dict[str, object]] = {}
    for record in processes:
        pid = record["pid"]
        if pid in by_pid:
            return _witness_decision("CONTRADICTORY", "UNKNOWN", "MULTIPLE")
        by_pid[pid] = record
    admitted_record = by_pid.get(admitted["pid"])
    if admitted_record is None:
        return _witness_decision("INCOMPLETE", "UNKNOWN", "PROC_UNAVAILABLE")
    if (
        admitted_record["boot_id"] != admitted["boot_id"]
        or admitted_record["start_ticks"] != admitted["start_ticks"]
        or admitted_record["namespace"] != admitted["namespace"]
        or admitted_record["nspid"] != admitted["nspid"]
    ):
        return _witness_decision("INCOMPLETE", "UNKNOWN", "RACE")
    for record in processes:
        if not record["cmdline_complete"]:
            return _witness_decision("INCOMPLETE", "UNKNOWN", "ARGV_INCOMPLETE")
        if record["credential_in_argv"]:
            return _witness_decision(
                "CONTRADICTORY", "UNKNOWN", "CREDENTIAL_IN_ARGV",
            )
    helper_pid = observation.get("helper_pid")
    if type(helper_pid) is not int or helper_pid <= 0:
        return _witness_decision("INCOMPLETE", "UNKNOWN", "PROC_UNAVAILABLE")
    helper = by_pid.get(helper_pid)
    if helper is None:
        return _witness_decision("INCOMPLETE", "UNKNOWN", "PROC_UNAVAILABLE")
    if helper["pid"] == admitted["pid"]:
        return _witness_decision(
            "CONTRADICTORY", "UNKNOWN", "PROCESS_IDENTITY_MISMATCH",
        )
    if not helper["helper_argv_match"]:
        return _witness_decision("CONTRADICTORY", "UNKNOWN", "COMMAND_MISMATCH")
    if not helper["cwd_match"]:
        if helper["cwd"] is None:
            return _witness_decision("INCOMPLETE", "UNKNOWN", "PROC_UNAVAILABLE")
        return _witness_decision("CONTRADICTORY", "UNKNOWN", "CWD_MISMATCH")
    if (
        not isinstance(helper["cwd"], str)
        or os.path.realpath(helper["cwd"]) != checkout_real
    ):
        return _witness_decision("CONTRADICTORY", "UNKNOWN", "CWD_MISMATCH")
    if os.path.realpath(helper["exe"]) != expected_interpreter:
        return _witness_decision(
            "CONTRADICTORY", "UNKNOWN", "EXECUTABLE_MISMATCH",
        )
    chain: list[dict[str, object]] = []
    seen_chain: set[int] = set()
    current = helper
    while current["pid"] != admitted["pid"]:
        pid = current["pid"]
        if pid in seen_chain:
            return _witness_decision(
                "CONTRADICTORY", "UNKNOWN", "PARENT_CHAIN_MISMATCH",
            )
        seen_chain.add(pid)
        chain.append(current)
        parent_pid = current["ppid"]
        if type(parent_pid) is not int or parent_pid <= 0:
            return _witness_decision(
                "CONTRADICTORY", "UNKNOWN", "PARENT_CHAIN_MISMATCH",
            )
        parent = by_pid.get(parent_pid)
        if parent is None:
            return _witness_decision(
                "CONTRADICTORY", "UNKNOWN", "PARENT_CHAIN_MISMATCH",
            )
        current = parent
    chain.append(admitted)
    mapped: list[dict[str, object]] = []
    for entry in ancestry:
        local_pid = entry["pid"]
        namespace = entry["namespace"]
        matches = [
            record for record in processes
            if record["namespace"] == namespace
            and record["nspid"][-1] == local_pid
        ]
        if not matches:
            same_local_different = [
                record for record in processes
                if local_pid in record["nspid"]
            ]
            if same_local_different:
                return _witness_decision(
                    "CONTRADICTORY", "UNKNOWN", "PID_NAMESPACE_MISMATCH",
                )
            return _witness_decision(
                "CONTRADICTORY", "UNKNOWN", "PROCESS_IDENTITY_MISMATCH",
            )
        if len(matches) > 1:
            return _witness_decision("CONTRADICTORY", "UNKNOWN", "MULTIPLE")
        record = matches[0]
        if (
            record["boot_id"] != entry["boot_id"]
            or record["start_ticks"] != entry["start_ticks"]
        ):
            return _witness_decision(
                "CONTRADICTORY", "UNKNOWN", "PROCESS_IDENTITY_MISMATCH",
            )
        entry_exe = entry.get("exe")
        if (
            isinstance(entry_exe, str)
            and entry_exe
            and record["exe"]
            and os.path.realpath(entry_exe) != os.path.realpath(record["exe"])
        ):
            return _witness_decision(
                "CONTRADICTORY", "UNKNOWN", "EXECUTABLE_MISMATCH",
            )
        mapped.append(record)
    if mapped[0]["pid"] != helper["pid"]:
        return _witness_decision(
            "CONTRADICTORY", "UNKNOWN", "PROCESS_IDENTITY_MISMATCH",
        )
    for index in range(len(mapped) - 1):
        if mapped[index]["ppid"] != mapped[index + 1]["pid"]:
            return _witness_decision(
                "CONTRADICTORY", "UNKNOWN", "PARENT_CHAIN_MISMATCH",
            )
        if ancestry[index]["ppid"] != ancestry[index + 1]["pid"]:
            return _witness_decision(
                "CONTRADICTORY", "UNKNOWN", "PARENT_CHAIN_MISMATCH",
            )
    last_entry = ancestry[-1]
    last_record = mapped[-1]
    if last_entry["ppid"] == 0:
        if last_record["pid"] != admitted["pid"]:
            chain_pids = [item["pid"] for item in chain]
            if last_record["pid"] not in chain_pids:
                return _witness_decision(
                    "CONTRADICTORY", "UNKNOWN", "PARENT_CHAIN_MISMATCH",
                )
    elif last_record["ppid"] != last_entry["ppid"]:
        return _witness_decision(
            "CONTRADICTORY", "UNKNOWN", "PARENT_CHAIN_MISMATCH",
        )
    agent_entries = [
        record for record in mapped[1:]
        if _witness_exe_matches(record["exe"], expected_paths, checkout_root)
    ]
    if not agent_entries:
        return _witness_decision(
            "CONTRADICTORY", "UNKNOWN", "EXECUTABLE_MISMATCH",
        )
    namespace_mode = (
        "SAME" if helper["namespace"] == admitted["namespace"] else "NESTED"
    )
    try:
        witness.consume()
    except AgentTaskError:
        return _witness_decision(
            "CONTRADICTORY", "UNKNOWN", "PROCESS_IDENTITY_MISMATCH",
        )
    return _witness_decision("CONFIRMED", namespace_mode, "NONE")


def _raise_witness_failure(
    decision: dict[str, str], message: str,
) -> None:
    error = AssertionError(message)
    error.native_witness = dict(decision)
    error.process_form = "UNCLASSIFIED"
    if decision["status"] == "CONTRADICTORY":
        error.code = FIXTURE_PROCESS_IDENTITY_INVALID
    else:
        error.code = FIXTURE_NATIVE_WITNESS_INCOMPLETE
    raise error


def _validate_native_agent_receipt(
    payload: object,
    *,
    adapter_kind: str,
    expected_nonce: str,
    records: list[dict],
    expected_process_identity: dict,
    expected_executables: set[str] | None,
    checkout_root: Path,
    secrets: tuple[str, ...] | list[str],
    expected_pi_witness: dict | None,
    pi_fallback_evidence: object,
    expected_identity: dict | None,
    host_witness: object,
    expected_attempt_id: str | None,
    expected_helper_interpreter: str | None,
    expected_helper_script: str | None,
    context: dict[str, str],
) -> None:
    context["code"] = _FAILURE_VALIDATION
    _require(isinstance(payload, dict), "native agent receipt must be an object", code=_FAILURE_VALIDATION)
    assert isinstance(payload, dict)
    _require(
        set(payload) == {
            "version", "nonce", "pid", "completed", "fixtures",
            "observations", "ancestry",
        },
        "native agent receipt schema is invalid",
        code=_FAILURE_VALIDATION,
    )
    _require(
        type(payload["version"]) is int and payload["version"] == 1,
        "native agent receipt schema is invalid",
        code=_FAILURE_VALIDATION,
    )
    _require(
        payload["nonce"] == expected_nonce,
        "native agent receipt nonce mismatch",
        code=_FAILURE_VALIDATION,
    )
    _require(
        type(payload["pid"]) is int and payload["pid"] > 0,
        "native agent receipt schema is invalid",
        code=_FAILURE_VALIDATION,
    )
    _require(
        payload["completed"] is True,
        "native agent helper did not complete",
        code=_FAILURE_VALIDATION,
    )
    for secret in secrets:
        _require(
            isinstance(secret, str) and bool(secret),
            "native agent secret expectation is invalid",
            code=_FAILURE_VALIDATION,
        )
        _require(
            secret not in json.dumps(payload, sort_keys=True),
            "credential persisted in native agent receipt",
            code=_FAILURE_VALIDATION,
        )

    context["code"] = _FAILURE_OWNERSHIP
    _require(
        isinstance(records, list) and len(records) == len(FIXTURE_SPECS),
        "native agent fixture records are invalid",
        code=_FAILURE_OWNERSHIP,
    )
    fixtures = payload["fixtures"]
    _require(
        isinstance(fixtures, list) and len(fixtures) == len(FIXTURE_SPECS),
        "native agent fixture observation schema is invalid",
        code=_FAILURE_OWNERSHIP,
    )
    assert isinstance(fixtures, list)
    _require(
        [item.get("fixture_id") for item in fixtures if isinstance(item, dict)] == [
            record["fixture_id"] for record in records
        ],
        "native agent fixture observation schema is invalid",
        code=_FAILURE_OWNERSHIP,
    )
    observed_buckets: list[str] = []
    for item, record in zip(fixtures, records):
        _require(
            isinstance(item, dict),
            "native agent fixture observation schema is invalid",
            code=_FAILURE_OWNERSHIP,
        )
        assert isinstance(item, dict)
        _require(
            set(item) == {
                "fixture_id", "endpoint_identity", "bucket",
                "create_status", "head_status",
            },
            "native agent fixture observation schema is invalid",
            code=_FAILURE_OWNERSHIP,
        )
        _require(
            _valid_string(item["fixture_id"]),
            "native agent fixture observation schema is invalid",
            code=_FAILURE_OWNERSHIP,
        )
        _require(
            item["fixture_id"] == record["fixture_id"],
            "native agent fixture observation schema is invalid",
            code=_FAILURE_OWNERSHIP,
        )
        _require(
            record["provider"] == "podman-compose",
            "native agent owned bucket mismatch",
            code=_FAILURE_OWNERSHIP,
        )
        _require(
            record["namespace"] is None,
            "native agent owned bucket mismatch",
            code=_FAILURE_OWNERSHIP,
        )
        expected_instance = record["instance_id"]
        _require(
            isinstance(expected_instance, str) and bool(expected_instance),
            "native agent owned bucket mismatch",
            code=_FAILURE_OWNERSHIP,
        )
        expected_bucket = "cg-" + expected_instance
        _require(
            item["bucket"] == expected_bucket,
            "native agent owned bucket mismatch",
            code=_FAILURE_OWNERSHIP,
        )
        _require(
            item["create_status"] in (200, 204),
            "native agent fixture status mismatch",
            code=_FAILURE_OWNERSHIP,
        )
        _require(
            item["head_status"] == 200,
            "native agent fixture status mismatch",
            code=_FAILURE_OWNERSHIP,
        )
        identity = item["endpoint_identity"]
        _require(
            isinstance(identity, str) and bool(identity),
            "native agent fixture observation schema is invalid",
            code=_FAILURE_OWNERSHIP,
        )
        parsed = urllib.parse.urlsplit(identity)
        _require(
            parsed.scheme in ("http", "https")
            and bool(parsed.hostname)
            and bool(parsed.port)
            and not parsed.username
            and not parsed.password
            and parsed.path in ("", "/")
            and not parsed.query
            and not parsed.fragment,
            "native agent fixture observation schema is invalid",
            code=_FAILURE_OWNERSHIP,
        )
        observed_buckets.append(item["bucket"])
    _require(
        len(set(observed_buckets)) == len(observed_buckets),
        "native agent buckets are not distinct",
        code=_FAILURE_OWNERSHIP,
    )

    observations = payload["observations"]
    _require(
        isinstance(observations, dict),
        "native agent observation schema is invalid",
        code=_FAILURE_OWNERSHIP,
    )
    assert isinstance(observations, dict)
    _require(
        set(observations) == {
            "declared_exports_present",
            "declared_exports_nonempty",
            "probe_controls_absent",
            "artifact_directory_absent",
            "distinct_buckets",
            "credentials_absent_from_argv",
            "unexpected_exports_absent",
        },
        "native agent observation schema is invalid",
        code=_FAILURE_OWNERSHIP,
    )
    expected_names = set(export_names())
    for key in ("declared_exports_present", "declared_exports_nonempty"):
        values = observations[key]
        _require(
            isinstance(values, dict) and set(values) == expected_names,
            "native agent observation schema is invalid",
            code=_FAILURE_OWNERSHIP,
        )
        _require(
            all(type(value) is bool and value for value in values.values()),
            "native agent observation mismatch",
            code=_FAILURE_OWNERSHIP,
        )
    for key in (
        "probe_controls_absent", "artifact_directory_absent",
        "distinct_buckets", "credentials_absent_from_argv",
        "unexpected_exports_absent",
    ):
        _require(
            type(observations[key]) is bool and observations[key] is True,
            "native agent observation mismatch",
            code=_FAILURE_OWNERSHIP,
        )

    context["code"] = _FAILURE_PROCESS
    ancestry = payload["ancestry"]
    _require(
        isinstance(ancestry, list) and 1 <= len(ancestry) <= MAX_ANCESTRY,
        "native agent ancestry schema is invalid",
        code=_FAILURE_PROCESS,
    )
    assert isinstance(ancestry, list)
    seen_pids: set[int] = set()
    parsed_ancestry: list[dict[str, object]] = []
    for entry in ancestry:
        _require(
            isinstance(entry, dict),
            "native agent ancestry schema is invalid",
            code=_FAILURE_PROCESS,
        )
        assert isinstance(entry, dict)
        _require(
            set(entry) == {
                "pid", "ppid", "boot_id", "start_ticks", "exe", "script",
                "namespace",
            },
            "native agent ancestry schema is invalid",
            code=_FAILURE_PROCESS,
        )
        pid = entry["pid"]
        _require(
            type(pid) is int and pid > 0 and pid not in seen_pids,
            "native agent ancestry schema is invalid",
            code=_FAILURE_PROCESS,
        )
        seen_pids.add(pid)
        _require(
            type(entry["ppid"]) is int and entry["ppid"] >= 0,
            "native agent ancestry schema is invalid",
            code=_FAILURE_PROCESS,
        )
        _require(
            _valid_string(entry["boot_id"]),
            "native agent ancestry schema is invalid",
            code=_FAILURE_PROCESS,
        )
        _require(
            isinstance(entry["start_ticks"], str) and entry["start_ticks"].isdigit(),
            "native agent ancestry schema is invalid",
            code=_FAILURE_PROCESS,
        )
        _require(
            isinstance(entry["exe"], str),
            "native agent ancestry schema is invalid",
            code=_FAILURE_PROCESS,
        )
        _require(
            entry["script"] is None or isinstance(entry["script"], str),
            "native agent ancestry schema is invalid",
            code=_FAILURE_PROCESS,
        )
        _require(
            _valid_pid_namespace(entry["namespace"]),
            "native agent ancestry schema is invalid",
            code=_FAILURE_PROCESS,
        )
        parsed_ancestry.append(entry)
    _require(
        parsed_ancestry[0]["pid"] == payload["pid"],
        "native agent ancestry schema is invalid",
        code=_FAILURE_PROCESS,
    )
    for index in range(len(parsed_ancestry) - 1):
        _require(
            parsed_ancestry[index]["ppid"] == parsed_ancestry[index + 1]["pid"],
            "native agent ancestry schema is invalid",
            code=_FAILURE_PROCESS,
        )
    _require(
        isinstance(expected_process_identity, dict),
        "installed agent process identity mismatch",
        code=_FAILURE_PROCESS,
    )
    assert isinstance(expected_process_identity, dict)
    expected_pid = expected_process_identity.get("pid")
    expected_boot = expected_process_identity.get("boot_id")
    expected_start = expected_process_identity.get("start_ticks")
    _require(
        type(expected_pid) is int and expected_pid > 0,
        "installed agent process identity mismatch",
        code=_FAILURE_PROCESS,
    )
    _require(
        _valid_string(expected_boot),
        "installed agent process identity mismatch",
        code=_FAILURE_PROCESS,
    )
    _require(
        isinstance(expected_start, str) and expected_start.isdigit(),
        "installed agent process identity mismatch",
        code=_FAILURE_PROCESS,
    )

    if adapter_kind == "codex":
        decision = _evaluate_codex_host_witness(
            host_witness,
            ancestry=parsed_ancestry,
            expected_nonce=expected_nonce,
            expected_attempt_id=expected_attempt_id,
            expected_helper_interpreter=expected_helper_interpreter,
            expected_helper_script=expected_helper_script,
            expected_process_identity=expected_process_identity,
            expected_executables=expected_executables,
            checkout_root=checkout_root,
        )
        if decision["status"] != "CONFIRMED":
            _raise_witness_failure(
                decision, "installed Codex host process provenance is not established",
            )
        context["process_form"] = "CODEX_NATIVE_EXECUTABLE"
        return

    _require(
        adapter_kind == "pi",
        "installed agent adapter kind is invalid",
        code=_FAILURE_VALIDATION,
    )
    matches = [
        entry for entry in parsed_ancestry
        if entry["pid"] == expected_pid
        and entry["boot_id"] == expected_boot
        and entry["start_ticks"] == expected_start
    ]
    _require(
        len(matches) == 1,
        "installed agent process identity mismatch",
        code=_FAILURE_PROCESS,
    )
    matching = matches[0]
    _require(
        payload["pid"] != expected_pid,
        "helper must be a descendant process",
        code=_FAILURE_PROCESS,
    )
    witness = _validate_pi_witness(expected_pi_witness, checkout_root)
    script_value = matching.get("script")
    if script_value is None:
        context["process_form"] = "PI_NODE_HIDDEN_SCRIPT"
        script_real = None
    else:
        context["process_form"] = "PI_NODE_INSTALLED_SCRIPT"
        _require(
            _valid_string(script_value),
            "installed Pi launcher script identity mismatch",
            code=_FAILURE_PROCESS,
            process_form="PI_NODE_INSTALLED_SCRIPT",
        )
        assert isinstance(script_value, str)
        script_real = os.path.realpath(script_value)
        _require(
            not _is_within(script_real, checkout_root),
            "controlled executable is inside the synthetic checkout",
            code=_FAILURE_PROCESS,
            process_form="PI_NODE_INSTALLED_SCRIPT",
        )
        _require(
            not _is_within(script_real, checkout_root.parent),
            "controlled executable is inside the synthetic test case",
            code=_FAILURE_PROCESS,
            process_form="PI_NODE_INSTALLED_SCRIPT",
        )
        _require(
            script_real == witness["script"],
            "installed Pi launcher script identity mismatch",
            code=_FAILURE_PROCESS,
            process_form="PI_NODE_INSTALLED_SCRIPT",
        )
    exe_value = matching.get("exe")
    _require(
        _valid_string(exe_value),
        "installed Pi interpreter identity mismatch",
        code=_FAILURE_PROCESS,
        process_form=context["process_form"],
    )
    assert isinstance(exe_value, str)
    resolved_exe = os.path.realpath(exe_value)
    _require(
        not _is_within(resolved_exe, checkout_root),
        "controlled executable is inside the synthetic checkout",
        code=_FAILURE_PROCESS,
        process_form=context["process_form"],
    )
    _require(
        not _is_within(resolved_exe, checkout_root.parent),
        "controlled executable is inside the synthetic test case",
        code=_FAILURE_PROCESS,
        process_form=context["process_form"],
    )
    _require(
        resolved_exe == witness["interpreter"],
        "installed Pi interpreter identity mismatch",
        code=_FAILURE_PROCESS,
        process_form=context["process_form"],
    )
    if script_real is None:
        _validate_pi_fallback(
            pi_fallback_evidence, witness, expected_identity, checkout_root,
        )


def validate_native_agent_receipt(
    payload: object,
    *,
    adapter_kind: str,
    expected_nonce: str,
    records: list[dict],
    expected_process_identity: dict,
    expected_executables: set[str] | None = None,
    checkout_root: Path,
    secrets: tuple[str, ...] | list[str] = (),
    expected_pi_witness: dict | None = None,
    pi_fallback_evidence: object = None,
    expected_identity: dict | None = None,
    host_witness: object = None,
    expected_attempt_id: str | None = None,
    expected_helper_interpreter: str | None = None,
    expected_helper_script: str | None = None,
) -> None:
    """Validate one helper receipt against fixture records and the agent witness."""
    context = {"code": _FAILURE_VALIDATION, "process_form": "UNCLASSIFIED"}
    try:
        _validate_native_agent_receipt(
            payload,
            adapter_kind=adapter_kind,
            expected_nonce=expected_nonce,
            records=records,
            expected_process_identity=expected_process_identity,
            expected_executables=expected_executables,
            checkout_root=checkout_root,
            secrets=secrets,
            expected_pi_witness=expected_pi_witness,
            pi_fallback_evidence=pi_fallback_evidence,
            expected_identity=expected_identity,
            host_witness=host_witness,
            expected_attempt_id=expected_attempt_id,
            expected_helper_interpreter=expected_helper_interpreter,
            expected_helper_script=expected_helper_script,
            context=context,
        )
    except AssertionError as error:
        if not getattr(error, "code", None):
            error.code = context["code"]
        if not getattr(error, "process_form", None):
            error.process_form = context["process_form"]
        raise


def _valid_string(value: object) -> bool:
    return isinstance(value, str) and bool(value) and "\0" not in value


def read_native_receipt(checkout_root: Path) -> dict:
    path = receipt_path(checkout_root)
    parent = path.parent
    try:
        parent_info = parent.lstat()
    except FileNotFoundError as exc:
        error = AssertionError("native agent receipt is unavailable")
        error.code = RECEIPT_MISSING_CODE
        raise error from exc
    except OSError as exc:
        raise AssertionError("native agent receipt is unavailable") from exc
    try:
        info = path.lstat()
    except FileNotFoundError as exc:
        error = AssertionError("native agent receipt is unavailable")
        error.code = RECEIPT_MISSING_CODE
        raise error from exc
    except OSError as exc:
        raise AssertionError("native agent receipt is unavailable") from exc
    assert stat.S_ISDIR(parent_info.st_mode) and not stat.S_ISLNK(parent_info.st_mode)
    assert parent_info.st_mode & 0o077 == 0, "receipt directory is not private"
    assert stat.S_ISREG(info.st_mode) and not stat.S_ISLNK(info.st_mode)
    assert info.st_nlink == 1, "native agent receipt must have one link"
    assert info.st_mode & 0o077 == 0, "native agent receipt is not private"
    assert 0 < info.st_size <= MAX_RECEIPT_BYTES
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError, RecursionError) as exc:
        raise AssertionError("native agent receipt is malformed") from exc
    assert isinstance(payload, dict)
    return payload


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else list(argv)
    if len(args) != 1:
        return 24
    nonce = args[0]
    if (
        not isinstance(nonce, str)
        or len(nonce) != _NONCE_LENGTH
        or any(character not in "0123456789abcdef" for character in nonce)
    ):
        return 24
    try:
        return _run_helper(nonce)
    except AgentTaskError:
        return 24
    except BaseException:
        return 24


if __name__ == "__main__":
    raise SystemExit(main())
