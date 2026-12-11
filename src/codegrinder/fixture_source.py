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
import subprocess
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


def _git_env() -> dict[str, str]:
    env = dict(os.environ)
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        env.pop(name, None)
    env.update({
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_NO_LAZY_FETCH": "1",
        "LC_ALL": "C",
    })
    return env


def _run_git(
    root: Path,
    args: list[str],
    *,
    input_bytes: bytes | None = None,
    max_output: int = _GIT_MAX_OUTPUT,
) -> bytes:
    try:
        completed = subprocess.run(
            ["git", "-C", str(root), *args],
            input=input_bytes,
            stdin=subprocess.DEVNULL if input_bytes is None else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=_GIT_TIMEOUT_SECONDS,
            check=False,
            env=_git_env(),
        )
    except (OSError, subprocess.SubprocessError):
        raise _fail("FIXTURE_SOURCE_UNAVAILABLE", "Git plumbing is unavailable") from None
    if completed.returncode != 0:
        raise _fail("FIXTURE_SOURCE_INVALID", "Git object evidence was rejected")
    if len(completed.stdout) > max_output:
        raise _fail("FIXTURE_SOURCE_INVALID", "Git output exceeded its bound")
    return completed.stdout


def canonical_path(value: object, code: str = "FIXTURE_SOURCE_INVALID") -> Path:
    if not isinstance(value, Path):
        raise _fail(code, "trusted source path is invalid")
    if not value.is_absolute():
        raise _fail(code, "trusted source path is not absolute")
    return Path(os.path.realpath(os.path.abspath(value)))


def validate_selection_record(value: object) -> dict:
    """Validate the persisted selection shape without consulting Git or HEAD."""
    if not isinstance(value, dict) or set(value) != {"root", "common_directory", "commit"}:
        raise _fail("FIXTURE_RECORD_INVALID", "trusted source selection is malformed")
    root, common, commit = value["root"], value["common_directory"], value["commit"]
    if not isinstance(root, str) or not os.path.isabs(root) or os.path.realpath(root) != root:
        raise _fail("FIXTURE_RECORD_INVALID", "trusted source root is not canonical")
    if not isinstance(common, str) or not os.path.isabs(common) or os.path.realpath(common) != common:
        raise _fail("FIXTURE_RECORD_INVALID", "trusted common directory is not canonical")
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
    top = _run_git(root, ["rev-parse", "--show-toplevel"]).decode("utf-8", "strict").strip()
    if os.path.realpath(top) != str(root):
        raise _fail("FIXTURE_SOURCE_INVALID", "trusted root is not the repository top level")
    common_output = _run_git(root, ["rev-parse", "--git-common-dir"]).decode("utf-8", "strict").strip()
    resolved_common = Path(common_output)
    if not resolved_common.is_absolute():
        resolved_common = root / resolved_common
    if os.path.realpath(resolved_common) != str(common):
        raise _fail("FIXTURE_SOURCE_INVALID", "trusted common directory does not match the repository")
    kind = _run_git(root, ["cat-file", "-t", commit]).decode("ascii", "strict").strip()
    if kind != "commit":
        raise _fail("FIXTURE_SOURCE_INVALID", "trusted source OID is not a commit")
    return TrustedSourceSelection(root, common, commit)


def _components(path: object) -> list[str]:
    if not isinstance(path, str) or not path or path.startswith("/") or "\\" in path or _CONTROL.search(path):
        raise _fail("FIXTURE_SOURCE_INVALID", "trusted source path is malformed")
    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise _fail("FIXTURE_SOURCE_INVALID", "trusted source path is malformed")
    return parts


def _tree_entry(root: Path, commit: str, path: str, *, directory: bool) -> tuple[str, str]:
    args = ["ls-tree", "-z"]
    if directory:
        args.append("-d")
    args.extend([commit, "--", path])
    raw = _run_git(root, args)
    expected = path.encode("utf-8")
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
    kind = _run_git(selected.repository_root, ["cat-file", "-t", oid]).decode("ascii", "strict").strip()
    if kind != "blob":
        raise _fail("FIXTURE_SOURCE_INVALID", "trusted object is not a blob")
    raw_size = _run_git(selected.repository_root, ["cat-file", "-s", oid]).decode("ascii", "strict").strip()
    if not raw_size.isdigit():
        raise _fail("FIXTURE_SOURCE_INVALID", "trusted blob size is malformed")
    size = int(raw_size)
    if not 0 <= size <= MAX_BLOB_BYTES:
        raise _fail("FIXTURE_SOURCE_INVALID", "trusted blob exceeds its size bound")
    content = _run_git(selected.repository_root, ["cat-file", "blob", oid], max_output=MAX_BLOB_BYTES)
    if len(content) != size:
        raise _fail("FIXTURE_SOURCE_INVALID", "trusted blob size does not match its object")
    hashed = _run_git(
        selected.repository_root, ["hash-object", "--stdin", "--no-filters"], input_bytes=content
    ).decode("ascii", "strict").strip()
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
    _components(path)
    if not isinstance(value["blob_oid"], str) or not _OID.fullmatch(value["blob_oid"]):
        raise _fail("FIXTURE_RECORD_INVALID", "trusted blob object ID is malformed")
    if type(value["size"]) is not int or not 0 <= value["size"] <= MAX_BLOB_BYTES:
        raise _fail("FIXTURE_RECORD_INVALID", "trusted blob size is malformed")
    digest = value["content_sha256"]
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise _fail("FIXTURE_RECORD_INVALID", "trusted blob digest is malformed")
    return value
