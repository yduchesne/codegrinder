"""State-aware supplemental templates with ordered, per-phase fallback.

The authoritative orchestrator prompt remains unchanged. Select one or all
applicable directories from the configured/CWD, workflow state, and package roots.
"""
from __future__ import annotations

import hashlib
import os
import re
import stat
from dataclasses import dataclass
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
    "BLOCKER": "blocker",
}
VARIABLES = frozenset({
    "STATE", "STEP", "PR_ID", "PATH_ROADMAP", "PATH_AUTHORING_GUIDE",
    "PATH_GENERATED_PLAN",
})
_VARIABLE = re.compile(r"\{\{([^{}]*)\}\}")
_HEADER_KEY = re.compile(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*")
_HEADER_INTEGER = re.compile(r"[+-]?[0-9]+")
_MAX_FILE_BYTES = 1024 * 1024
_MAX_TOTAL_BYTES = 4 * 1024 * 1024


class PromptTemplateError(ValueError):
    """Reject unsafe or unrenderable supplemental prompts before agent execution."""


def parse_prompt_header(source: str, *, path: Path) -> tuple[int, str]:
    """Return (prompt-order, body); never interpret header text as a prompt.

    The optional header starts on the first line after an optional UTF-8 BOM.
    A single hash introduces a comment or key/value instruction, while two
    hashes always introduce a comment. Errors identify the file and line,
    never echo the header value or comment text.
    """
    source = source.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    lines = source.split("\n")
    if lines[0].strip(" \t") != "<#":
        return 0, source

    order = 0
    seen: set[str] = set()
    for index, raw in enumerate(lines[1:], 2):
        line = raw.strip(" \t")
        if line == "#>":
            return order, "\n".join(lines[index:])
        if not line or line.startswith("##"):
            continue
        if not line.startswith("#"):
            raise PromptTemplateError(f"PROMPT_HEADER_MALFORMED: {path}: line {index}")
        comment = line[1:].strip(" \t")
        if ":" not in comment:
            continue
        key, value = (part.strip(" \t") for part in comment.split(":", 1))
        if _HEADER_KEY.fullmatch(key) is None:
            raise PromptTemplateError(f"PROMPT_HEADER_MALFORMED: {path}: line {index}")
        if key != "prompt-order":
            raise PromptTemplateError(f"PROMPT_HEADER_UNKNOWN_INSTRUCTION: {path}: line {index}: {key}")
        if key in seen:
            raise PromptTemplateError(f"PROMPT_HEADER_DUPLICATE_INSTRUCTION: {path}: line {index}: {key}")
        seen.add(key)
        if _HEADER_INTEGER.fullmatch(value) is None:
            raise PromptTemplateError(f"PROMPT_HEADER_INVALID_ORDER: {path}: line {index}")
        try:
            order = int(value)
        except ValueError as exc:
            raise PromptTemplateError(f"PROMPT_HEADER_INVALID_ORDER: {path}: line {index}") from exc
    raise PromptTemplateError(f"PROMPT_HEADER_UNTERMINATED: {path}: line 1")


@dataclass(frozen=True)
class _Template:
    path: Path
    data: bytes
    order: int
    body: str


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


def _lookup_templates(
    roots: tuple[Path, ...], step: str, state: str, lookup: str,
    *, report: list[str] | None = None,
) -> list[Path]:
    """Resolve the winners before reading any template content.

    Diagnostics also inventory unreachable roots without opening their files.
    The same selection, type checks and size admission govern execution.
    """
    paths: list[Path] = []
    winners: dict[str, Path] = {}
    matched = False
    error: PromptTemplateError | None = None
    total_bytes = 0
    for root in _normalized_roots(roots):
        try:
            files = _selected_files(root, step, state)
            duplicates: list[tuple[Path, Path]] = []
            if error is not None:
                status = "NOT REACHED (earlier lookup error)"
            elif matched and lookup == "first":
                status = "SHADOWED (earlier root matched)" if files else "NO MATCH"
            elif not files:
                status = "NO MATCH"
            else:
                files, duplicates = _partition_files(files, winners)
                total_bytes += sum(_checked_size(file) for file in files)
                if total_bytes > _MAX_TOTAL_BYTES:
                    raise PromptTemplateError("PROMPT_TOO_LARGE: aggregate supplemental templates")
                paths.extend(files)
                status = "SELECTED" if files else "SHADOWED (duplicate filenames)"
                matched = True
            if report is not None:
                report.append(f"      {status}: {_display_path(root)}")
                report.extend(f"        {_display_path(file)}" for file in files)
                report.extend(
                    f"        SHADOWED: {_display_path(file)} (winner: {_display_path(winner)})"
                    for file, winner in duplicates
                )
            elif matched and lookup == "first":
                break
        except (OSError, PromptTemplateError) as exc:
            failure = exc if isinstance(exc, PromptTemplateError) else PromptTemplateError(
                f"PROMPT_UNREADABLE: {root}"
            )
            if report is None:
                if isinstance(exc, PromptTemplateError):
                    raise
                raise failure from exc
            if error is not None or (matched and lookup == "first"):
                status = "NOT REACHED"
            else:
                status = "BLOCKED"
                error = failure
            report.append(f"      {status}: {_display_path(root)}: {str(failure)!r}")
    if error is not None:
        raise error
    return paths


def _ordered_templates(paths: list[Path]) -> list[_Template]:
    """Read each selected file once, account for raw bytes and stable-sort."""
    templates: list[_Template] = []
    total_bytes = 0
    for file in paths:
        try:
            data = read_snapshot(file, limit=_MAX_FILE_BYTES)
            total_bytes += len(data)
            if total_bytes > _MAX_TOTAL_BYTES:
                raise PromptTemplateError("PROMPT_TOO_LARGE: aggregate supplemental templates")
            order, body = parse_prompt_header(data.decode("utf-8"), path=file)
            templates.append(_Template(file, data, order, body))
        except (OSError, UnicodeError, PromptArtifactError) as exc:
            raise PromptTemplateError(f"PROMPT_UNREADABLE: {file}") from exc
    # Stable sort preserves root precedence and per-directory filename order
    # for equal prompt-order values, including all headerless templates.
    templates.sort(key=lambda template: template.order)
    return templates


@dataclass(frozen=True)
class PromptFileInfo:
    path: Path
    order: int
    size_bytes: int
    sha256: str


@dataclass(frozen=True)
class PromptSelectionInfo:
    step: str
    state: str
    files: tuple[PromptFileInfo, ...] = ()
    trace: tuple[str, ...] = ()
    error: str | None = None


def inspect_prompt_selections(
    roots: tuple[Path, ...], lookup: str, *, trace: bool = False,
) -> tuple[PromptSelectionInfo, ...]:
    """Read only selected templates; keep metadata, not template bodies."""
    results: list[PromptSelectionInfo] = []
    for state, step in STATE_STEPS.items():
        report: list[str] = []
        try:
            paths = _lookup_templates(roots, step, state, lookup, report=report if trace else None)
            ordered = _ordered_templates(paths)
            files = tuple(PromptFileInfo(item.path, item.order, len(item.data),
                                         hashlib.sha256(item.data).hexdigest())
                          for item in ordered)
            results.append(PromptSelectionInfo(step, state, files, tuple(report)))
        except PromptTemplateError as exc:
            results.append(PromptSelectionInfo(step, state, trace=tuple(report), error=str(exc)))
    return tuple(results)


def describe_prompt_inventory(roots: tuple[Path, ...]) -> list[str]:
    """Inventory supported paths, without opening shadowed or selected bodies."""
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

    return lines


def describe_prompt_selections(
    selections: tuple[PromptSelectionInfo, ...], *, details: bool = False,
    fingerprints: bool = False,
) -> list[str]:
    lines = ["  Effective lookup by step/state (predicted; selected headers inspected, bodies not rendered)"]
    for selection in selections:
        lines.append(f"    {selection.step}/{selection.state}:")
        if details:
            lines.extend(selection.trace)
        if selection.error is not None:
            # Lookup traces already contain the original failure, when lookup
            # rather than selected-header inspection failed.
            if not details or not any(line.startswith("      BLOCKED:") for line in selection.trace):
                lines.append(f"      BLOCKED: {selection.error!r}")
            lines.append("      RESULT: lookup would stop")
        elif not selection.files:
            lines.append("      RESULT: no supplemental templates")
        else:
            lines.append("      Aggregation order (ascending prompt-order):")
            for index, item in enumerate(selection.files, 1):
                line = f"        {index}. prompt-order={item.order} {_display_path(item.path)}"
                if fingerprints:
                    line += f" ({item.size_bytes} bytes, sha256={item.sha256})"
                lines.append(line)
    return lines


def describe_prompt_structure(roots: tuple[Path, ...], lookup: str) -> list[str]:
    """Compatibility renderer for callers requesting the complete structure."""
    return [*describe_prompt_inventory(roots),
            *describe_prompt_selections(inspect_prompt_selections(roots, lookup, trace=True),
                                        details=True)]


def supplemental_prompt(
    *, step: str, state: str, variables: Mapping[str, str],
    root: Path | None = None, sources: list[dict] | None = None,
    roots: tuple[Path, ...] | None = None, lookup: str = "first",
) -> str:
    """Select applicable files, then render in stable ascending prompt-order.

    Within each root an existing state directory replaces the step directory,
    even if empty. If the selected directory contains no expected filenames,
    continue to the next root. A matching empty file counts as present.
    In first mode, stop at the first directory containing matching files;
    cumulative mode visits all roots, applying each exact basename once
    (highest-priority matching file wins, even if empty). The aggregate
    byte limit includes headers and applies only to selected files.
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
    selected = _lookup_templates(candidates, step, state, lookup)
    ordered = _ordered_templates(selected)
    texts: list[str] = []
    for template in ordered:
        file = template.path

        def expand(match: re.Match[str]) -> str:
            name = match.group(1)
            if name not in VARIABLES or name not in variables:
                raise PromptTemplateError(f"PROMPT_UNKNOWN_VARIABLE: {name} in {file}")
            return variables[name]

        expanded = _VARIABLE.sub(expand, template.body)
        if "{{" in expanded or "}}" in expanded:
            raise PromptTemplateError(f"PROMPT_MALFORMED_VARIABLE: {file}")
        if expanded.strip():
            texts.append(expanded.strip())
    if sources is not None:
        sources.extend(source_entry("supplemental_template", template.path, template.data)
                       for template in ordered)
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
