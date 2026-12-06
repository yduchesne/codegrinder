"""Offline, non-destructive initialization from installed package resources."""
from __future__ import annotations

import errno
import os
import stat
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

from . import prompt_templates
from .authoring_guides import GUIDE_FILENAME, MAX_GUIDE_BYTES
from .prompt_artifacts import PromptArtifactError, read_snapshot, utf8

DEFAULT_CONFIG_TEMPLATE = Path(__file__).resolve().parent / "grind.toml.example"


class InitializationError(ValueError):
    """Initialization cannot proceed safely."""


@dataclass(frozen=True)
class InitializationReport:
    target: Path
    entries: tuple[tuple[Path, str], ...]

    def render(self) -> str:
        lines = [f"Codegrinder initialization: {self.target}"]
        lines.extend(f"  {status}: {path}" for path, status in self.entries)
        lines.extend([
            "Initialization successful.",
            "Configure the roadmap in grind.toml; customize the seeded authoring guide if needed.",
            "Then run grind explain from the target directory.",
        ])
        return "\n".join(lines)


@contextmanager
def _directory(path: Path, *, create: bool) -> Iterator[tuple[int, bool]]:
    """Walk directory components with no-follow, descriptor-relative operations."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(path.anchor, flags)
    created = False
    try:
        for name in path.parts[1:]:
            created = False
            try:
                child = os.open(name, flags, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    os.mkdir(name, mode=0o700, dir_fd=fd)
                    os.fsync(fd)
                    created = True
                except FileExistsError:
                    # A concurrent initializer may have created the directory.
                    pass
                child = os.open(name, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd, created
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise InitializationError(f"INIT_PATH_CONFLICT: expected non-symlink directory: {path}") from exc
        raise
    finally:
        os.close(fd)


def _file_exists(fd: int, path: Path) -> bool:
    try:
        mode = os.stat(path.name, dir_fd=fd, follow_symlinks=False).st_mode
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(mode):
        raise InitializationError(f"INIT_PATH_CONFLICT: expected regular non-symlink file: {path}")
    return True


def _preflight_directory(path: Path) -> None:
    try:
        with _directory(path, create=False):
            pass
    except FileNotFoundError:
        pass


def _preflight_file(path: Path) -> None:
    try:
        with _directory(path.parent, create=False) as (fd, _):
            _file_exists(fd, path)
    except FileNotFoundError:
        pass


def _create_file(path: Path, data: bytes) -> bool:
    """Atomically publish a new file; never truncate or replace existing content."""
    with _directory(path.parent, create=True) as (fd, _):
        if _file_exists(fd, path):
            return False
        temporary = f".codegrinder-init-{uuid.uuid4().hex}.tmp"
        tmp_fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                         0o600, dir_fd=fd)
        try:
            with os.fdopen(tmp_fd, "wb") as writer:
                writer.write(data)
                writer.flush()
                os.fsync(writer.fileno())
            try:
                os.link(temporary, path.name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
            except FileExistsError:
                # Recheck a racing destination. Never overwrite a regular file,
                # and never accept a symlink or other conflicting file type.
                _file_exists(fd, path)
                return False
            os.fsync(fd)
            return True
        finally:
            os.unlink(temporary, dir_fd=fd)


def _package_seeds() -> list[tuple[Path, bytes]]:
    """Read and validate all packaged input bytes before touching the target."""
    try:
        config = read_snapshot(DEFAULT_CONFIG_TEMPLATE, limit=1024 * 1024)
        if not config.strip():
            raise InitializationError("INIT_PACKAGE_CONFIG_EMPTY")
        root = prompt_templates.PROMPT_ROOT
        if not prompt_templates._directory_present(root):
            raise InitializationError(f"INIT_PACKAGE_PROMPTS_MISSING: {root}")
        guide = read_snapshot(root / GUIDE_FILENAME, limit=MAX_GUIDE_BYTES)
        if not utf8(guide).strip():
            raise InitializationError("INIT_PACKAGE_GUIDE_EMPTY")
        seeds = [(Path("grind.toml"), config),
                 (prompt_templates.DEFAULT_PROMPT_DIRECTORY / GUIDE_FILENAME, guide)]
        for step in dict.fromkeys(prompt_templates.STATE_STEPS.values()):
            base = root / step
            if not prompt_templates._directory_present(base):
                continue
            directories = [base]
            directories.extend(
                base / state.lower()
                for state, owner in prompt_templates.STATE_STEPS.items()
                if owner == step
            )
            for directory in directories:
                if not prompt_templates._directory_present(directory):
                    continue
                for source in prompt_templates._matching_files(directory):
                    prompt_templates._checked_size(source)
                    data = read_snapshot(source, limit=prompt_templates._MAX_FILE_BYTES)
                    seeds.append((prompt_templates.DEFAULT_PROMPT_DIRECTORY / source.relative_to(root), data))
        return seeds
    except (OSError, PromptArtifactError, prompt_templates.PromptTemplateError) as exc:
        raise InitializationError(f"INIT_PACKAGE_RESOURCE_INVALID: {exc}") from exc


def initialize_project(directory: Path) -> InitializationReport:
    """Seed only the default configuration, packaged guide and supported templates.

    Existing regular files are preserved byte-for-byte, regardless of their
    content. Preflight all managed destinations before creating anything;
    each new file is published atomically. A mid-run I/O failure may leave
    some completed files, but repeating initialization is non-destructive.
    """
    target = Path(os.path.abspath(directory.expanduser()))
    seeds = _package_seeds()
    prompts = target / prompt_templates.DEFAULT_PROMPT_DIRECTORY
    try:
        _preflight_directory(prompts)
        for relative, _ in seeds:
            _preflight_file(target / relative)

        with _directory(prompts, create=True) as (_, created):
            prompt_status = "CREATED" if created else "PRESERVED"
        entries: list[tuple[Path, str]] = []
        for relative, data in seeds:
            created = _create_file(target / relative, data)
            status = ("CREATED" if relative == Path("grind.toml") else "COPIED") if created else "PRESERVED"
            entries.append((relative, status))
            if relative == Path("grind.toml"):
                entries.append((prompt_templates.DEFAULT_PROMPT_DIRECTORY, prompt_status))
        return InitializationReport(target, tuple(entries))
    except OSError as exc:
        raise InitializationError(f"INIT_IO_FAILED: {exc}") from exc
