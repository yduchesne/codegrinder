"""State-aware supplemental templates with ordered, per-phase fallback.

The authoritative orchestrator prompt remains unchanged. Select one or all
applicable directories from the configured/CWD, workflow state, and package roots.
"""
from __future__ import annotations

import os
import re
import stat
from pathlib import Path
from typing import Mapping

from .prompt_artifacts import PromptArtifactError, read_snapshot, source_entry

PROMPT_ROOT = Path(__file__).resolve().parent / "prompts"
DEFAULT_PROMPT_DIRECTORY = Path(".codegrinder") / "prompts"
PROMPT_LOOKUP_MODES = frozenset({"first", "cumulative"})
STATE_STEPS = {
    "PLAN": "plan",
    "REPLAN": "plan",
    "CODE": "code",
    "CODE_FIXUP": "code",
    "REVIEW": "review",
}
VARIABLES = frozenset({
    "STATE", "STEP", "PR_ID", "PATH_ROADMAP", "PATH_AUTHORING_GUIDE",
    "PATH_GENERATED_PLAN",
})
_VARIABLE = re.compile(r"\{\{([^{}]*)\}\}")
_MAX_FILE_BYTES = 1024 * 1024
_MAX_TOTAL_BYTES = 4 * 1024 * 1024


class PromptTemplateError(ValueError):
    """Reject unsafe or unrenderable supplemental prompts before agent execution."""


def prompt_search_roots(primary: Path, state_dir: Path | None) -> tuple[Path, ...]:
    """Primary root is captured by the caller; state root is per workflow."""
    primary = Path(os.path.abspath(primary))
    if state_dir is None:
        return primary, PROMPT_ROOT
    return primary, state_dir.resolve() / "prompts", PROMPT_ROOT


def _directory_present(path: Path) -> bool:
    """Only absence permits fallback; invalid or inaccessible paths are errors."""
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(mode):
        raise PromptTemplateError(f"PROMPT_DIRECTORY_SYMLINK: {path}")
    if not stat.S_ISDIR(mode):
        raise PromptTemplateError(f"PROMPT_NOT_DIRECTORY: {path}")
    return True


def _matching_files(directory: Path) -> list[Path]:
    return sorted(
        (file for file in directory.iterdir() if file.name.endswith(".prompt.txt")),
        key=lambda file: file.name,
    )


def _selected_files(root: Path, step: str, state: str) -> list[Path]:
    if not _directory_present(root):
        return []
    base = root / step
    if not _directory_present(base):
        return []
    specific = base / state.lower()
    directory = specific if _directory_present(specific) else base
    return _matching_files(directory)


def _normalized_roots(roots: tuple[Path, ...]) -> tuple[Path, ...]:
    # Normalize equivalent lexical paths without following symlinks.
    return tuple(dict.fromkeys(Path(os.path.abspath(p)) for p in roots))


def _partition_files(files: list[Path], winners: dict[str, Path]) -> tuple[list[Path], list[tuple[Path, Path]]]:
    """A basename is an override key within one step/state lookup."""
    selected: list[Path] = []
    shadowed: list[tuple[Path, Path]] = []
    for file in files:
        if file.name in winners:
            shadowed.append((file, winners[file.name]))
        else:
            winners[file.name] = file
            selected.append(file)
    return selected, shadowed


def _checked_size(file: Path) -> int:
    info = file.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise PromptTemplateError(f"PROMPT_NOT_REGULAR_FILE: {file}")
    if info.st_size > _MAX_FILE_BYTES:
        raise PromptTemplateError(f"PROMPT_TOO_LARGE: {file}")
    return info.st_size


def _display_path(path: Path) -> str:
    # Do not allow untrusted filenames to inject terminal control characters.
    return "".join(c if c.isprintable() else ascii(c)[1:-1] for c in str(path))


def describe_prompt_structure(roots: tuple[Path, ...], lookup: str) -> list[str]:
    """Inventory supported directories and predict selection without reading bodies."""
    candidates = _normalized_roots(roots)
    lines = ["  Prompt file structure (supported directories; filenames only)"]
    for root in candidates:
        lines.append(f"    Root: {_display_path(root)}")
        try:
            if not _directory_present(root):
                lines.append("      MISSING")
                continue
        except (OSError, PromptTemplateError) as exc:
            lines.append(f"      INVALID: {str(exc)!r}")
            continue
        for step in dict.fromkeys(STATE_STEPS.values()):
            base = root / step
            try:
                if not _directory_present(base):
                    lines.append(f"      {step}/ (missing)")
                    continue
                directories = [base]
                directories.extend(base / state.lower() for state, owner in STATE_STEPS.items() if owner == step)
                for directory in directories:
                    label = directory.relative_to(root).as_posix() + "/"
                    try:
                        if not _directory_present(directory):
                            lines.append(f"      {label} (missing)")
                            continue
                        files = _matching_files(directory)
                        lines.append(f"      {label}" + ("" if files else " (no matching files)"))
                        for file in files:
                            try:
                                size = _checked_size(file)
                                lines.append(f"        {_display_path(Path(file.name))} ({size} bytes)")
                            except (OSError, PromptTemplateError) as exc:
                                lines.append(f"        INVALID: {str(exc)!r}")
                    except (OSError, PromptTemplateError) as exc:
                        lines.append(f"      {label} INVALID: {str(exc)!r}")
            except (OSError, PromptTemplateError) as exc:
                lines.append(f"      {step}/ INVALID: {str(exc)!r}")

    lines.append("  Effective lookup by step/state (predicted; bodies not validated)")
    for state, step in STATE_STEPS.items():
        lines.append(f"    {step}/{state}:")
        matched = False
        blocked = False
        total_bytes = 0
        winners: dict[str, Path] = {}
        for root in candidates:
            try:
                files = _selected_files(root, step, state)
                duplicates: list[tuple[Path, Path]] = []
                if blocked:
                    status = "NOT REACHED (earlier lookup error)"
                elif matched and lookup == "first":
                    status = "SHADOWED (earlier root matched)" if files else "NO MATCH"
                elif not files:
                    status = "NO MATCH"
                else:
                    # Selection and rendering use the same basename rule.
                    # Shadowed files consume no bytes and are never opened.
                    files, duplicates = _partition_files(files, winners)
                    total_bytes += sum(_checked_size(file) for file in files)
                    if total_bytes > _MAX_TOTAL_BYTES:
                        raise PromptTemplateError("PROMPT_TOO_LARGE: aggregate supplemental templates")
                    status = "SELECTED" if files else "SHADOWED (duplicate filenames)"
                    matched = True
                lines.append(f"      {status}: {_display_path(root)}")
                for file in files:
                    lines.append(f"        {_display_path(file)}")
                for file, winner in duplicates:
                    lines.append(f"        SHADOWED: {_display_path(file)} (winner: {_display_path(winner)})")
            except (OSError, PromptTemplateError) as exc:
                if blocked or (matched and lookup == "first"):
                    status = "NOT REACHED"
                else:
                    status = "BLOCKED"
                    blocked = True
                lines.append(f"      {status}: {_display_path(root)}: {str(exc)!r}")
        if blocked:
            lines.append("      RESULT: lookup would stop")
        elif not matched:
            lines.append("      RESULT: no supplemental templates")
    return lines


def supplemental_prompt(
    *, step: str, state: str, variables: Mapping[str, str],
    root: Path | None = None, sources: list[dict] | None = None,
    roots: tuple[Path, ...] | None = None, lookup: str = "first",
) -> str:
    """Render applicable directories in search order.

    Within each root an existing state directory replaces the step directory,
    even if empty. If the selected directory contains no expected filenames,
    continue to the next root. A matching empty file counts as present.
    In first mode, stop at the first directory containing matching files;
    cumulative mode visits all roots, applying each exact basename once
    (highest-priority matching file wins, even if empty). The aggregate
    byte limit applies only to the selected supplemental payload.
    The single-root parameter is retained for direct callers and tests.
    """
    if STATE_STEPS.get(state) != step:
        raise PromptTemplateError(f"PROMPT_INVALID_STEP_STATE: {step}/{state}")
    expected = {"STATE", "STEP", "PR_ID", "PATH_ROADMAP", "PATH_AUTHORING_GUIDE"}
    if step in {"plan", "review"}:
        expected.add("PATH_GENERATED_PLAN")
    if set(variables) != expected or any(
        not isinstance(variables[name], str) or not variables[name] for name in expected
    ):
        raise PromptTemplateError("PROMPT_VARIABLES_INVALID")
    if root is not None and roots is not None:
        raise PromptTemplateError("PROMPT_ROOTS_CONFLICT")
    if not isinstance(lookup, str) or lookup not in PROMPT_LOOKUP_MODES:
        raise PromptTemplateError("PROMPT_LOOKUP_INVALID")
    candidates = roots if roots is not None else (root if root is not None else PROMPT_ROOT,)
    candidates = _normalized_roots(candidates)
    texts: list[str] = []
    total_bytes = 0
    winners: dict[str, Path] = {}
    for candidate in candidates:
        try:
            paths = _selected_files(candidate, step, state)
            if not paths:
                continue
            selected, _ = _partition_files(paths, winners)
            for file in selected:
                _checked_size(file)
                data = read_snapshot(file, limit=_MAX_FILE_BYTES)
                total_bytes += len(data)
                if total_bytes > _MAX_TOTAL_BYTES:
                    raise PromptTemplateError(f"PROMPT_TOO_LARGE: {file}")
                source = data.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
                if sources is not None:
                    sources.append(source_entry("supplemental_template", file, data))

                def expand(match: re.Match[str]) -> str:
                    name = match.group(1)
                    if name not in VARIABLES or name not in variables:
                        raise PromptTemplateError(f"PROMPT_UNKNOWN_VARIABLE: {name} in {file}")
                    return variables[name]

                expanded = _VARIABLE.sub(expand, source)
                if "{{" in expanded or "}}" in expanded:
                    raise PromptTemplateError(f"PROMPT_MALFORMED_VARIABLE: {file}")
                if expanded.strip():
                    texts.append(expanded.strip())
            if lookup == "first":
                break
        except (OSError, UnicodeError, PromptArtifactError) as exc:
            raise PromptTemplateError(f"PROMPT_UNREADABLE: {candidate}") from exc
    return "\n\n".join(texts)


def augment_prompt(
    original: str, *, step: str, state: str, variables: Mapping[str, str],
    root: Path | None = None, sources: list[dict] | None = None,
    roots: tuple[Path, ...] | None = None, lookup: str = "first",
) -> str:
    """Append selected supplemental instructions without replacing baseline text."""
    extra = supplemental_prompt(
        step=step, state=state, variables=variables, root=root, sources=sources, roots=roots, lookup=lookup,
    )
    return original + "\n\n" + extra if extra else original
