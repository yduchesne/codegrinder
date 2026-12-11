"""Resolve and freeze authoring guides independently of supplemental templates."""
from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path

from . import prompt_templates
from .diagnostic_state import _read_relative
from .prompt_artifacts import PromptArtifactError, read_snapshot, source_entry, utf8, valid_fingerprint, write_once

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

    def snapshot_path(self, state_dir: Path) -> Path:
        """A private immutable copy, independent of the live source path."""
        return state_dir / "guide-inputs" / f"{self.sha256}.md"

    def revision(self, state_dir: Path) -> dict:
        return {
            "sha256": self.sha256,
            "sources": self.manifest(),
            "lookup": self.mode,
            "explicit": self.explicit,
            "snapshot": source_entry("effective_authoring_guide", self.snapshot_path(state_dir), self.data),
        }

    def freeze(self, state_dir: Path) -> Path:
        path = self.snapshot_path(state_dir)
        write_once(path, self.data)
        return path

    def materialize(self, state_dir: Path) -> Path:
        """Resolve the source or publish a combined guide for legacy callers."""
        path = self.effective_path(state_dir)
        if len(self.sources) > 1:
            write_once(path, self.data)
        return path


def saved_guide(state: dict) -> dict:
    """Retain known historical provenance, never invent unavailable legacy bytes."""
    return {
        "sha256": state.get("guide_sha256"),
        "sources": state.get("guide_sources"),
        "lookup": state.get("guide_lookup"),
        "explicit": state.get("guide_explicit"),
        "snapshot": state.get("guide_snapshot"),
    }


def saved_guide_valid(state: dict) -> bool:
    # Legacy state may have only the effective digest. Unknown source metadata
    # is not corruption; an invalid effective digest is not a guide update.
    return valid_fingerprint({"sha256": state.get("guide_sha256"), "size_bytes": 0})


def guide_changed(state: dict, selection: GuideSelection) -> bool:
    previous = saved_guide(state)
    current = {"sha256": selection.sha256, "sources": selection.manifest(),
               "lookup": selection.mode, "explicit": selection.explicit}
    return any(previous[key] is not None and previous[key] != value
               for key, value in current.items())


def _read_guide(path: Path) -> GuideSource:
    try:
        data = read_snapshot(path, limit=MAX_GUIDE_BYTES)
        text = utf8(data)
    except PromptArtifactError as exc:
        raise AuthoringGuideError(f"GUIDE_INVALID: {str(path)!r}: {exc}") from exc
    if not text.strip():
        raise AuthoringGuideError(f"GUIDE_EMPTY: {str(path)!r}")
    return GuideSource(path, data)


def _saved_explicit_guide(checkpoint: dict) -> GuideSelection | None:
    """Reopen only one independently pinned explicit source, never a composite."""
    if checkpoint.get("guide_explicit") is False:
        return None
    if "guide_explicit" in checkpoint and checkpoint["guide_explicit"] is not True:
        raise AuthoringGuideError("GUIDE_CHANGED: invalid saved guide selection")
    sources = checkpoint.get("guide_sources")
    if (checkpoint.get("guide_lookup") != "first" or not isinstance(sources, list)
            or len(sources) != 1 or not isinstance(sources[0], dict)
            or not isinstance(sources[0].get("path"), str)):
        if "guide_explicit" not in checkpoint:
            return None
        raise AuthoringGuideError("GUIDE_CHANGED: missing saved explicit guide evidence")
    source = sources[0]
    path = Path(source["path"])
    # Before guide_explicit was recorded, a different basename was the
    # only reliable way to exclude automatic lookup across changed roots.
    if "guide_explicit" not in checkpoint and path.name == GUIDE_FILENAME:
        return None
    pin: dict = {"size_bytes": source.get("size_bytes"), "sha256": source.get("sha256")}
    if (path.anchor != "/" or not path.name or str(path) != source["path"]
            or ".." in path.parts or "\0" in source["path"]
            or source.get("role") != "authoring_guide" or not valid_fingerprint(pin)
            or not 0 < pin["size_bytes"] <= MAX_GUIDE_BYTES
            or pin["sha256"] != checkpoint.get("guide_sha256")):
        raise AuthoringGuideError("GUIDE_CHANGED: invalid saved explicit guide evidence")
    try:
        # The saved path is already absolute and canonical. Walk it using
        # no-follow descriptors, including every intermediate directory.
        data = _read_relative(Path("/"), path.parts[1:], MAX_GUIDE_BYTES)
        if not utf8(data).strip() or source_entry("authoring_guide", path, data) != source:
            raise ValueError("invalid guide")
    except (OSError, ValueError, PromptArtifactError) as exc:
        raise AuthoringGuideError(
            "GUIDE_CHANGED: saved explicit guide is missing, unsafe or changed. "
            "Restore its original bytes or explicitly select the intended current guide with --guide or [plan.guide].path."
        ) from exc
    return GuideSelection("first", True, (GuideSource(path, data),), data)


def resolve_authoring_guide(
    explicit: Path | None, *, roots: tuple[Path, ...], lookup: str, checkpoint: dict | None = None,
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
        if checkpoint is not None and (saved := _saved_explicit_guide(checkpoint)) is not None:
            return saved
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
    automatic = GuideSelection(lookup, False, tuple(selected), data)
    if checkpoint is not None and automatic.sha256 != checkpoint.get("guide_sha256"):
        return _saved_explicit_guide(checkpoint) or automatic
    return automatic
