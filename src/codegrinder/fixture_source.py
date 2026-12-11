"""Trusted Git-blob source selection for concrete fixture definitions.

The candidate worktree, HEAD, branch labels and ambient Git overrides are not
source authority. A v2 fixture operation selects one explicit full commit from
an explicitly trusted repository and reads only immutable Git objects through
read-only plumbing. No network fetch is requested.
"""
from __future__ import annotations

import hashlib
import os
import re
import selectors
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

MAX_BLOB_BYTES = 1_048_576
_GIT_TIMEOUT_SECONDS = 10
_GIT_MAX_OUTPUT = 1 << 20
_OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


class FixtureSourceError(ValueError):
    """Trusted source evidence is invalid or unavailable; no effect is allowed."""

    def __init__(self, code: str, detail: str):
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


@dataclass(frozen=True)
class TrustedSourceSelection:
    """Orchestrator-selected immutable source coordinates."""

    repository_root: Path
    common_directory: Path
    commit: str


@dataclass(frozen=True)
class SourceBlob:
    """Exact regular-blob bytes and their immutable provenance pin."""

    selection: TrustedSourceSelection
    path: str
    blob_oid: str
    size: int
    content_sha256: str
    content: bytes = field(repr=False)

    def pin(self) -> dict:
        return _pin_record(self.selection, self.path, self.blob_oid, self.size, self.content_sha256)


def _fail(code: str, detail: str) -> FixtureSourceError:
    return FixtureSourceError(code, detail)


# Process values required to locate and run the installed Git binary. Ambient
# GIT_* variables are never inherited: repository selection, object redirection,
# replacement refs, configuration and protocol helpers come only from the
# explicit command and the repository-local configuration.
_PROCESS_ENV_ALLOWLIST = frozenset({
    "PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "COMSPEC", "WINDIR",
    "TMPDIR", "TMP", "TEMP",
})


def _git_env() -> dict[str, str]:
    env = {
        name: os.environ[name]
        for name in _PROCESS_ENV_ALLOWLIST
        if name in os.environ
    }
    env.update({
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
        "LC_ALL": "C",
    })
    return env


def _stop_git(process: subprocess.Popen[bytes], selector: selectors.BaseSelector) -> None:
    """Close pipes, terminate or kill the child as needed and reap it."""
    try:
        selector.close()
    except OSError:
        pass
    for stream in (process.stdin, process.stdout):
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass
    if process.poll() is not None:
        return
    try:
        process.terminate()
    except OSError:
        pass
    try:
        process.wait(timeout=1)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        process.kill()
    except OSError:
        pass
    try:
        process.wait(timeout=1)
    except subprocess.TimeoutExpired:
        pass


def _run_git(
    root: Path,
    args: list[str],
    *,
    input_bytes: bytes | None = None,
    max_output: int = _GIT_MAX_OUTPUT,
) -> bytes:
    """Run one read-only Git plumbing command with bounded streaming I/O.

    stdout is consumed incrementally under a single monotonic deadline. At most
    ``max_output + 1`` bytes are retained, so an overflowing child is detected
    and stopped before its complete output is captured.
    """
    if type(max_output) is not int or max_output < 0:
        raise _fail("FIXTURE_SOURCE_INVALID", "Git output bound is invalid")
    process: subprocess.Popen[bytes] | None = None
    selector = selectors.DefaultSelector()
    try:
        try:
            process = subprocess.Popen(
                ["git", "-C", str(root), *args],
                stdin=subprocess.PIPE if input_bytes is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=_git_env(),
                bufsize=0,
                close_fds=True,
            )
        except (OSError, ValueError):
            raise _fail("FIXTURE_SOURCE_UNAVAILABLE", "Git plumbing is unavailable") from None
        stdout = process.stdout
        if stdout is None:
            raise _fail("FIXTURE_SOURCE_UNAVAILABLE", "Git plumbing is unavailable")
        deadline = time.monotonic() + _GIT_TIMEOUT_SECONDS
        stdout_fd = stdout.fileno()
        os.set_blocking(stdout_fd, False)
        selector.register(stdout_fd, selectors.EVENT_READ, "stdout")
        pending_input = memoryview(input_bytes) if input_bytes is not None else None
        stdin_fd: int | None = None
        if process.stdin is not None:
            stdin_fd = process.stdin.fileno()
            os.set_blocking(stdin_fd, False)
            if pending_input is not None and len(pending_input):
                selector.register(stdin_fd, selectors.EVENT_WRITE, "stdin")
            else:
                process.stdin.close()
        chunks: list[bytes] = []
        total = 0
        while selector.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise _fail("FIXTURE_SOURCE_UNAVAILABLE", "Git plumbing timed out")
            events = selector.select(remaining)
            if not events:
                raise _fail("FIXTURE_SOURCE_UNAVAILABLE", "Git plumbing timed out")
            for key, _mask in events:
                if key.data == "stdin":
                    assert stdin_fd is not None and pending_input is not None
                    try:
                        written = os.write(stdin_fd, pending_input[:65536])
                    except BlockingIOError:
                        continue
                    except OSError:
                        # The child stopped reading stdin; close our end and
                        # continue draining stdout until it exits.
                        selector.unregister(stdin_fd)
                        if process.stdin is not None:
                            process.stdin.close()
                        pending_input = None
                        continue
                    pending_input = pending_input[written:]
                    if not pending_input:
                        selector.unregister(stdin_fd)
                        if process.stdin is not None:
                            process.stdin.close()
                        pending_input = None
                    continue
                try:
                    data = os.read(stdout_fd, min(65536, max_output + 1 - total))
                except BlockingIOError:
                    continue
                if not data:
                    selector.unregister(stdout_fd)
                    stdout.close()
                    continue
                total += len(data)
                if total > max_output:
                    chunks.append(bytes(data[: len(data) - (total - max_output - 1)]))
                    raise _fail("FIXTURE_SOURCE_INVALID", "Git output exceeded its bound")
                chunks.append(data)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise _fail("FIXTURE_SOURCE_UNAVAILABLE", "Git plumbing timed out")
        try:
            returncode = process.wait(timeout=remaining)
        except subprocess.TimeoutExpired:
            raise _fail("FIXTURE_SOURCE_UNAVAILABLE", "Git plumbing timed out") from None
        if returncode != 0:
            raise _fail("FIXTURE_SOURCE_INVALID", "Git object evidence was rejected")
        return b"".join(chunks)
    except FixtureSourceError:
        raise
    except KeyboardInterrupt:
        raise
    except (OSError, subprocess.SubprocessError):
        raise _fail("FIXTURE_SOURCE_UNAVAILABLE", "Git plumbing is unavailable") from None
    finally:
        if process is not None:
            _stop_git(process, selector)
        else:
            selector.close()


def canonical_path(value: object, code: str = "FIXTURE_SOURCE_INVALID") -> Path:
    if not isinstance(value, Path):
        raise _fail(code, "trusted source path is invalid")
    if not value.is_absolute():
        raise _fail(code, "trusted source path is not absolute")
    try:
        return Path(os.path.realpath(os.path.abspath(value)))
    except (UnicodeError, ValueError):
        raise _fail(code, "trusted source path is invalid") from None
    except OSError:
        if code == "FIXTURE_RECORD_INVALID":
            raise _fail(code, "trusted source path is invalid") from None
        raise _fail("FIXTURE_SOURCE_UNAVAILABLE", "trusted repository path is unavailable") from None


def _path_line(raw: bytes) -> str:
    """Decode one Git filesystem path line without losing undecodable bytes."""
    if not raw.endswith(b"\n"):
        raise _fail("FIXTURE_SOURCE_INVALID", "Git repository path evidence is malformed")
    line = raw[:-1]
    if not line or b"\n" in line:
        raise _fail("FIXTURE_SOURCE_INVALID", "Git repository path evidence is malformed")
    try:
        return os.fsdecode(line)
    except (UnicodeError, ValueError):
        raise _fail("FIXTURE_SOURCE_INVALID", "Git repository path evidence is malformed") from None


def _ascii_line(raw: bytes) -> str:
    """Decode one strict printable-ASCII Git metadata line."""
    if not raw.endswith(b"\n"):
        raise _fail("FIXTURE_SOURCE_INVALID", "Git object evidence was rejected")
    line = raw[:-1]
    if not line or b"\n" in line or any(byte < 0x21 or byte > 0x7E for byte in line):
        raise _fail("FIXTURE_SOURCE_INVALID", "Git object evidence was rejected")
    try:
        return line.decode("ascii")
    except UnicodeDecodeError:
        raise _fail("FIXTURE_SOURCE_INVALID", "Git object evidence was rejected") from None


def _selection_path(value: object, detail: str) -> str:
    """Validate one persisted selection path without resolving it to new bytes."""
    if not isinstance(value, str):
        raise _fail("FIXTURE_RECORD_INVALID", detail)
    try:
        canonical = os.path.isabs(value) and os.path.realpath(value) == value
    except (UnicodeError, ValueError, OSError):
        raise _fail("FIXTURE_RECORD_INVALID", detail) from None
    if not canonical:
        raise _fail("FIXTURE_RECORD_INVALID", detail)
    return value


def validate_selection_record(value: object) -> dict:
    """Validate the persisted selection shape without consulting Git or HEAD."""
    if not isinstance(value, dict) or set(value) != {"root", "common_directory", "commit"}:
        raise _fail("FIXTURE_RECORD_INVALID", "trusted source selection is malformed")
    _selection_path(value["root"], "trusted source root is not canonical")
    _selection_path(value["common_directory"], "trusted common directory is not canonical")
    commit = value["commit"]
    if not isinstance(commit, str) or not _OID.fullmatch(commit):
        raise _fail("FIXTURE_RECORD_INVALID", "trusted source commit is not a full object ID")
    return value


def validate_selection(selection: object) -> TrustedSourceSelection:
    """Prove the selected root/common directory/commit before any use.

    HEAD, branch names and remote refs are never resolved. The commit is
    required to be a local commit object at the selected OID.
    """
    if not isinstance(selection, TrustedSourceSelection):
        raise _fail("FIXTURE_SOURCE_INVALID", "trusted source selection is required")
    root = canonical_path(selection.repository_root)
    if not root.is_dir():
        raise _fail("FIXTURE_SOURCE_UNAVAILABLE", "trusted repository is unavailable")
    common = selection.common_directory
    if isinstance(common, Path) and not common.is_absolute():
        common = root / common
    common = canonical_path(common)
    commit = selection.commit
    if not isinstance(commit, str) or not _OID.fullmatch(commit):
        raise _fail("FIXTURE_SOURCE_INVALID", "trusted source commit is not a full object ID")
    top = _path_line(_run_git(root, ["rev-parse", "--show-toplevel"]))
    if os.path.realpath(top) != str(root):
        raise _fail("FIXTURE_SOURCE_INVALID", "trusted root is not the repository top level")
    common_output = _path_line(_run_git(root, ["rev-parse", "--git-common-dir"]))
    resolved_common = Path(common_output)
    if not resolved_common.is_absolute():
        resolved_common = root / resolved_common
    if os.path.realpath(resolved_common) != str(common):
        raise _fail("FIXTURE_SOURCE_INVALID", "trusted common directory does not match the repository")
    object_format = _ascii_line(_run_git(
        root, ["rev-parse", "--show-object-format=storage"], max_output=16,
    ))
    expected_length = {"sha1": 40, "sha256": 64}.get(object_format)
    if expected_length is None:
        raise _fail("FIXTURE_SOURCE_INVALID", "Git object format is unsupported")
    if len(commit) != expected_length:
        raise _fail(
            "FIXTURE_SOURCE_INVALID",
            "trusted source commit does not match the repository object format",
        )
    kind = _ascii_line(_run_git(root, ["cat-file", "-t", commit]))
    if kind != "commit":
        raise _fail("FIXTURE_SOURCE_INVALID", "trusted source OID is not a commit")
    return TrustedSourceSelection(root, common, commit)


def _components(path: object, code: str = "FIXTURE_SOURCE_INVALID") -> list[str]:
    if not isinstance(path, str) or not path or path.startswith("/") or "\\" in path or _CONTROL.search(path):
        raise _fail(code, "trusted source path is malformed")
    try:
        path.encode("utf-8", "strict")
    except UnicodeEncodeError:
        raise _fail(code, "trusted source path is not valid UTF-8") from None
    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise _fail(code, "trusted source path is malformed")
    return parts


def _tree_entry(root: Path, commit: str, path: str, *, directory: bool) -> tuple[str, str]:
    args = ["ls-tree", "-z"]
    if directory:
        args.append("-d")
    args.extend([commit, "--", path])
    raw = _run_git(root, args)
    try:
        expected = path.encode("utf-8", "strict")
    except UnicodeEncodeError:
        raise _fail("FIXTURE_SOURCE_INVALID", "trusted source path is not valid UTF-8") from None
    for entry in raw.split(b"\0"):
        if not entry:
            continue
        try:
            metadata, actual = entry.split(b"\t", 1)
            mode, kind, oid = metadata.split(b" ")
        except ValueError:
            raise _fail("FIXTURE_SOURCE_INVALID", "Git tree entry is malformed") from None
        if actual != expected:
            continue
        try:
            return mode.decode("ascii"), kind.decode("ascii") + ":" + oid.decode("ascii")
        except UnicodeDecodeError:
            raise _fail("FIXTURE_SOURCE_INVALID", "Git tree entry is malformed") from None
    raise _fail("FIXTURE_SOURCE_INVALID", "trusted source path is absent at the selected commit")


def read_trusted_blob(selection: object, path: object) -> SourceBlob:
    """Read one regular Git blob through the selected commit's tree."""
    selected = validate_selection(selection)
    parts = _components(path)
    oid: str | None = None
    mode: str | None = None
    for index in range(len(parts)):
        current = "/".join(parts[: index + 1])
        leaf = index == len(parts) - 1
        mode, kind_oid = _tree_entry(selected.repository_root, selected.commit, current, directory=not leaf)
        kind, _, oid = kind_oid.partition(":")
        if leaf:
            if mode not in ("100644", "100755") or kind != "blob":
                raise _fail("FIXTURE_SOURCE_INVALID", "trusted leaf is not a regular blob")
        elif mode != "040000" or kind != "tree":
            raise _fail("FIXTURE_SOURCE_INVALID", "trusted intermediate path is not a tree")
    assert oid is not None and isinstance(path, str)
    kind = _ascii_line(_run_git(selected.repository_root, ["cat-file", "-t", oid]))
    if kind != "blob":
        raise _fail("FIXTURE_SOURCE_INVALID", "trusted object is not a blob")
    raw_size = _ascii_line(_run_git(selected.repository_root, ["cat-file", "-s", oid]))
    if not raw_size.isdigit():
        raise _fail("FIXTURE_SOURCE_INVALID", "trusted blob size is malformed")
    size = int(raw_size)
    if not 0 <= size <= MAX_BLOB_BYTES:
        raise _fail("FIXTURE_SOURCE_INVALID", "trusted blob exceeds its size bound")
    content = _run_git(selected.repository_root, ["cat-file", "blob", oid], max_output=MAX_BLOB_BYTES)
    if len(content) != size:
        raise _fail("FIXTURE_SOURCE_INVALID", "trusted blob size does not match its object")
    hashed = _ascii_line(_run_git(
        selected.repository_root, ["hash-object", "--stdin", "--no-filters"],
        input_bytes=content,
    ))
    if hashed != oid:
        raise _fail("FIXTURE_SOURCE_INVALID", "trusted blob object ID does not match its bytes")
    digest = hashlib.sha256(content).hexdigest()
    return SourceBlob(selected, path, oid, size, digest, content)


def _pin_record(
    selection: TrustedSourceSelection, path: str, blob_oid: str, size: int, digest: str
) -> dict:
    return {
        "root": str(selection.repository_root),
        "common_directory": str(selection.common_directory),
        "commit": selection.commit,
        "path": path,
        "blob_oid": blob_oid,
        "size": size,
        "content_sha256": digest,
    }


def validate_source_pin(value: object) -> dict:
    """Validate a persisted exact-blob pin without rereading current source."""
    if not isinstance(value, dict) or set(value) != {
        "root", "common_directory", "commit", "path", "blob_oid", "size", "content_sha256"
    }:
        raise _fail("FIXTURE_RECORD_INVALID", "trusted source pin is malformed")
    validate_selection_record({
        "root": value["root"], "common_directory": value["common_directory"], "commit": value["commit"],
    })
    path = value["path"]
    _components(path, "FIXTURE_RECORD_INVALID")
    if not isinstance(value["blob_oid"], str) or not _OID.fullmatch(value["blob_oid"]):
        raise _fail("FIXTURE_RECORD_INVALID", "trusted blob object ID is malformed")
    if len(value["commit"]) != len(value["blob_oid"]):
        raise _fail("FIXTURE_RECORD_INVALID", "trusted source pin mixes object ID formats")
    if type(value["size"]) is not int or not 0 <= value["size"] <= MAX_BLOB_BYTES:
        raise _fail("FIXTURE_RECORD_INVALID", "trusted blob size is malformed")
    digest = value["content_sha256"]
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise _fail("FIXTURE_RECORD_INVALID", "trusted blob digest is malformed")
    return value
