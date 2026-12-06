"""Resolve and freeze authoring guides independently of supplemental templates."""
from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path

from . import prompt_templates
from .prompt_artifacts import PromptArtifactError, read_snapshot, source_entry, utf8, write_once

GUIDE_FILENAME = "pr_planning_authoring_guide.md"
MAX_GUIDE_BYTES = 1024 * 1024
MAX_GUIDE_TOTAL_BYTES = 4 * 1024 * 1024


class AuthoringGuideError(ValueError):
    """No safe and usable authoring guide can be selected."""


@dataclass(frozen=True)
class GuideSource:
    path: Path
    data: bytes


@dataclass(frozen=True)
class GuideSelection:
    mode: str
    explicit: bool
    sources: tuple[GuideSource, ...]
    data: bytes

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.data).hexdigest()

    @property
    def text(self) -> str:
        return utf8(self.data).replace("\r\n", "\n").replace("\r", "\n")

    def effective_path(self, state_dir: Path) -> Path:
        if len(self.sources) == 1:
            return self.sources[0].path
        return state_dir / "guide-inputs" / f"{self.sha256}.md"

    def manifest(self) -> list[dict]:
        return [source_entry("authoring_guide", item.path, item.data) for item in self.sources]

    def materialize(self, state_dir: Path) -> Path:
        """Publish only a multi-source guide, after workflow input checks."""
        path = self.effective_path(state_dir)
        if len(self.sources) > 1:
            write_once(path, self.data)
        return path


def _read_guide(path: Path) -> GuideSource:
    try:
        data = read_snapshot(path, limit=MAX_GUIDE_BYTES)
        text = utf8(data)
    except PromptArtifactError as exc:
        raise AuthoringGuideError(f"GUIDE_INVALID: {str(path)!r}: {exc}") from exc
    if not text.strip():
        raise AuthoringGuideError(f"GUIDE_EMPTY: {str(path)!r}")
    return GuideSource(path, data)


def resolve_authoring_guide(
    explicit: Path | None, *, roots: tuple[Path, ...], lookup: str,
) -> GuideSelection:
    """Explicit paths are exclusive; automatic cumulative lookup includes all roots.

    A guide is a single document per root, not a filename-keyed supplemental
    template. Cumulative lookup intentionally includes that document from
    every distinct applicable root, in priority order.
    """
    if lookup not in prompt_templates.PROMPT_LOOKUP_MODES:
        raise AuthoringGuideError(f"GUIDE_LOOKUP_INVALID: {lookup!r}")
    if explicit is not None:
        # Preserve the existing explicit-path contract and resolve user-selected
        # symlinks; automatic discovery never follows a selected root/file symlink.
        path = explicit.expanduser().resolve()
        if not path.is_file():
            raise AuthoringGuideError(f"GUIDE_MISSING: {str(path)!r}")
        item = _read_guide(path)
        return GuideSelection("first", True, (item,), item.data)

    selected: list[GuideSource] = []
    for root in dict.fromkeys(Path(os.path.abspath(root)) for root in roots):
        try:
            if not prompt_templates._directory_present(root):
                continue
            path = root / GUIDE_FILENAME
            try:
                path.lstat()
            except FileNotFoundError:
                continue
            selected.append(_read_guide(path))
        except (OSError, prompt_templates.PromptTemplateError) as exc:
            raise AuthoringGuideError(f"GUIDE_INVALID: {str(root)!r}: {exc}") from exc
        if lookup == "first":
            break
    if not selected:
        raise AuthoringGuideError(f"GUIDE_MISSING: no {GUIDE_FILENAME} in the prompt search roots")
    if len(selected) == 1:
        data = selected[0].data
    else:
        intro = (
            b"# Effective cumulative PR planning authoring guide\n\n"
            b"Read the following guide sources in priority order. Higher-priority "
            b"project requirements take precedence over conflicting lower-priority "
            b"guidance, subject to the orchestrator and authoritative repository contracts. "
            b"Do not invent a resolution to an unresolved substantive conflict.\n"
        )
        parts = [intro]
        for index, item in enumerate(selected, 1):
            parts.append(f"\n\n---\n\n## Guide source {index}\n\n".encode("utf-8") + item.data)
        data = b"".join(parts)
    if len(data) > MAX_GUIDE_TOTAL_BYTES:
        raise AuthoringGuideError("GUIDE_TOO_LARGE: cumulative guide exceeds 4 MiB")
    return GuideSelection(lookup, False, tuple(selected), data)
