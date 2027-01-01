"""Strict, context-aware reader for the versioned Codegrinder Markdown subset.

Only real ATX headings outside literal fenced blocks and standalone comments
define PR boundaries. Unsupported structural syntax is rejected, not guessed.
"""
from __future__ import annotations

import hashlib
import json
import re
import shlex
from dataclasses import dataclass
from pathlib import Path

from .pr_identifiers import pr_identifier_key, validate_pr_identifier
from .fixture_spec import validate_fixture_id
from .selection import PRSelectionError, normalize_roadmap_status


class RoadmapFormatError(ValueError):
    """Roadmap does not match the documented Markdown contract."""


_METADATA = {
    "version", "roadmap-revision", "base-branch",
    "command-timeout-seconds", "merge-mode", "required-checks",
}
_REQUIRED_SECTIONS = {"Goal", "Dependencies", "Acceptance", "Allowed Paths", "Checks"}
_SECTIONS = _REQUIRED_SECTIONS | {"Status", "Fixtures", "Coding Host Checks"}
_PR_HEADER = re.compile(r"(?P<id>[^:\s]+):[ \t]+(?P<title>\S.*)")
_META_LINE = re.compile(r"^(?P<key>[a-z][a-z-]*):\s*(?P<value>.*?)\s*$")
_HEADING = re.compile(r"^(#{1,6})(?:[ \t]+(.*)|$)")
_INDENTED_HEADING = re.compile(r"^ {1,3}#{1,6}(?:[ \t]+|$)")
_NESTED_FENCE = re.compile(r"^ {0,3}(?:[-+*]|[0-9]+[.)])[ \t]+(?:\x60{3,}|~{3,})")
_FENCE = re.compile(r"^ {0,3}(\x60{3,}|~{3,})(.*)$")
_COMMENT = re.compile(r"^ {0,3}<!--")
_HTML_BLOCK = re.compile(r"^ {0,3}<(?:/?[A-Za-z][A-Za-z0-9-]*(?:[ \t/>]|$)|[!?])")
_STATUS_LOOKALIKE = re.compile(r"^ {0,3}(?:- )?(?:\*\*)?status(?:\*\*)?[ \t]*:", re.IGNORECASE)


@dataclass(frozen=True)
class _Line:
    number: int
    text: str
    heading: tuple[int, str] | None = None
    literal: bool = False


def _invalid(number: int, message: str) -> RoadmapFormatError:
    return RoadmapFormatError(f"ROADMAP_INVALID: line {number}: {message}")


def _scan(text: str) -> list[_Line]:
    """Lex the supported structural subset without interpreting literal content."""
    lines: list[_Line] = []
    fence: tuple[str, int, int] | None = None
    comment: int | None = None
    raw_lines = text.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    for number, raw in enumerate(raw_lines, 1):
        if fence is not None:
            marker, length, _ = fence
            lines.append(_Line(number, raw, literal=True))
            if re.fullmatch(r" {0,3}" + re.escape(marker) + r"{" + str(length) + r",}[ \t]*", raw):
                fence = None
            continue
        if comment is not None or _COMMENT.match(raw):
            if comment is None:
                comment = number
                remainder = raw.split("<!--", 1)[1]
            else:
                remainder = raw
            if "-->" in remainder:
                if remainder.split("-->", 1)[1].strip():
                    raise _invalid(number, "standalone HTML comment must end on its own line")
                comment = None
            continue
        match = _FENCE.fullmatch(raw)
        if match:
            markers, info = match.groups()
            if markers[0] == "\x60" and "\x60" in info:
                raise _invalid(number, "invalid backtick fence")
            fence = (markers[0], len(markers), number)
            lines.append(_Line(number, raw, literal=True))
            continue
        # Four-space/tab-indented content is not an ATX heading. Preserve it
        # in Goal; the other fields still enforce their own strict list grammar.
        if raw.startswith(("    ", "\t")):
            lines.append(_Line(number, raw, literal=True))
            continue
        if _NESTED_FENCE.match(raw):
            raise _invalid(number, "nested fenced blocks are unsupported; use a top-level fenced Goal block")
        # Single-line embedded comment-like text remains literal (for example,
        # a shell command containing HTML). An open multiline comment in a
        # non-standalone line could hide structure and is never inferred.
        remainder = raw
        while "<!--" in remainder:
            _, remainder = remainder.split("<!--", 1)
            if "-->" not in remainder:
                raise _invalid(number, "unsupported inline multiline comment; use a standalone comment or fenced Goal")
            _, remainder = remainder.split("-->", 1)
        if _HTML_BLOCK.match(raw):
            raise _invalid(number, "unsupported raw HTML block; use a standalone comment or fenced Goal")
        if _INDENTED_HEADING.match(raw):
            raise _invalid(number, "indented structural heading is ambiguous; use a column-zero ATX heading")
        heading = _HEADING.fullmatch(raw)
        if heading:
            level, title = len(heading[1]), (heading[2] or "").strip()
            if not title:
                raise _invalid(number, "empty Markdown heading")
            lines.append(_Line(number, raw, (level, title)))
        elif raw.lstrip(" ").startswith("#"):
            raise _invalid(number, "malformed Markdown heading; use ATX headings with whitespace")
        else:
            lines.append(_Line(number, raw))
    if fence is not None:
        raise _invalid(fence[2], "unclosed fenced code block")
    if comment is not None:
        raise _invalid(comment, "unclosed standalone HTML comment")
    return lines


def _items(lines: list[_Line], label: str, *, at: int, allow_none: bool = False) -> list[str]:
    items: list[str] = []
    seen: set[str] = set()
    for raw in lines:
        line = raw.text.strip()
        if not line:
            continue
        if not line.startswith("- ") or not line[2:].strip():
            raise _invalid(raw.number, f"{label} requires '- item' lines")
        value = line[2:].strip()
        if value in seen:
            raise _invalid(raw.number, f"{label} contains duplicates")
        seen.add(value)
        items.append(value)
    if allow_none and items == ["none"]:
        return []
    if "none" in items:
        raise _invalid(at, f"{label}: 'none' must stand alone")
    if not items and not allow_none:
        raise _invalid(at, f"{label} must not be empty")
    return items


HOST_ONLY_PREFIX = "host-only:"


def is_host_only_check(declaration: str) -> bool:
    """The operator's exact marker, never inferred from an agent's plan."""
    return declaration.startswith(HOST_ONLY_PREFIX)


def check_command(declaration: str) -> str:
    """Decode a single ordered check without changing legacy definition pins."""
    if not is_host_only_check(declaration):
        return declaration
    command = declaration.removeprefix(HOST_ONLY_PREFIX)
    if not command.startswith(" ") or not command.strip() or is_host_only_check(command.strip()):
        raise ValueError("host-only: requires one nonempty shell command")
    return command.strip()


def validate_check_commands(declarations: list[str]) -> None:
    commands = [check_command(declaration) for declaration in declarations]
    if len(commands) != len(set(commands)):
        raise ValueError("Checks contains duplicate effective commands")


def _script_root(command: str) -> str | None:
    # Only literal script invocations. Shell programs, redirections and substitutions
    # are still mandatory in VERIFY but never become development requests.
    if not re.fullmatch(r"[a-zA-Z0-9_./:=@+, -]+", command):
        return None
    words = shlex.split(command)
    if not words:
        return None
    if words[0] in ("python", "python3", "bash", "sh"):
        words = words[1:]
    if (not words or not re.fullmatch(r"(?:[.]/)?[A-Za-z0-9_][a-zA-Z0-9_./+-]*[.](?:py|sh)", words[0])
            or any(p in ("", "..", ".", ".git") for p in words[0].removeprefix("./").split("/"))):
        return None
    path = Path(words[0])
    return str(path.parent if path.parent != Path(".") else path)


def host_script_checks(pr: dict) -> tuple[tuple[int, str, str], ...]:
    """Literal host scripts in VERIFY order. Script shape alone grants no permission."""
    if pr.get("fixtures"):
        return ()
    result = []
    for index, declaration in enumerate(pr["checks"]):
        if is_host_only_check(declaration):
            command = check_command(declaration)
            root = _script_root(command)
            if root:
                result.append((index, command, root))
    return tuple(result)


def validate_coding_host_checks(pr: dict) -> None:
    if "coding_host_checks" not in pr:
        return
    selected = pr["coding_host_checks"]
    if (not isinstance(selected, list) or not 1 <= len(selected) <= 8
            or any(not isinstance(command, str) for command in selected)
            or len(set(selected)) != len(selected)):
        raise ValueError("Coding Host Checks requires one to eight distinct commands")
    if pr.get("fixtures"):
        raise ValueError("Coding Host Checks cannot be combined with Fixtures")
    available = {command for _, command, _ in host_script_checks(pr)}
    if not available.issuperset(selected):
        raise ValueError("Coding Host Checks must match literal host-only scripts in Checks without the prefix")


def _required_int(meta: dict[str, str], key: str, number: int) -> int:
    value = meta.get(key, "")
    if not re.fullmatch(r"[1-9][0-9]*", value):
        raise _invalid(number, f"{key} must be a positive integer")
    try:
        return int(value)
    except ValueError as exc:
        raise _invalid(number, f"{key} is too large") from exc


def parse_roadmap(text: str) -> dict:
    """Parse the canonical execution definition plus optional PR statuses."""
    if not isinstance(text, str) or not text.strip():
        raise _invalid(1, "empty roadmap")
    lines = _scan(text)
    leading: list[_Line] = []
    sections: list[tuple[_Line, list[_Line]]] = []
    current: list[_Line] | None = None
    for line in lines:
        if line.heading is not None and line.heading[0] == 2:
            current = []
            sections.append((line, current))
        elif current is None:
            leading.append(line)
        else:
            current.append(line)
    for line in leading:
        if not line.literal and (line.text.startswith("Version:") or line.text.startswith("Max-Fixups:")):
            raise RoadmapFormatError(
                f"ROADMAP_LEGACY_V1: line {line.number}: migrate to lowercase v2 metadata; "
                "see docs/CONFIGURATION.md#roadmap-format-v2-and-migration"
            )
    if not sections:
        raise _invalid(1, "no PR headings")

    meta: dict[str, str] = {}
    meta_at: dict[str, int] = {}
    checks_lines: list[_Line] = []
    seen_title = False
    reading_checks = False
    for raw in leading:
        metadata_text = raw.text.strip()
        if not metadata_text:
            continue
        if raw.heading is not None:
            if raw.heading[0] == 1 and not seen_title:
                seen_title = True
                continue
            raise _invalid(raw.number, "unexpected metadata heading; document requires exactly one H1 title")
        if not seen_title:
            raise _invalid(raw.number, "document must start with '# Title'")
        match = _META_LINE.fullmatch(metadata_text)
        if match:
            key, value = match.group("key"), match.group("value")
            if key not in _METADATA or key in meta:
                raise _invalid(raw.number, f"unknown or duplicate metadata: {key}")
            if key == "required-checks" and value:
                raise _invalid(raw.number, "required-checks must use a list")
            if key != "required-checks" and not value:
                raise _invalid(raw.number, f"empty {key}")
            meta[key], meta_at[key] = value, raw.number
            reading_checks = key == "required-checks"
        elif reading_checks:
            checks_lines.append(raw)
        else:
            raise _invalid(raw.number, f"unexpected metadata line: {metadata_text!r}")
    for key in sorted(_METADATA):
        if key not in meta:
            raise _invalid(sections[0][0].number, f"missing metadata {key}")
    if meta["version"] != "2":
        raise _invalid(meta_at["version"], "supported version is 2")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", meta["roadmap-revision"]):
        raise _invalid(meta_at["roadmap-revision"], "invalid Roadmap-Revision")
    required_checks = _items(checks_lines, "required-checks", at=meta_at["required-checks"])

    prs: list[dict] = []
    seen_ids: dict[str, tuple[str, int]] = {}
    earlier_ids: set[str] = set()
    for header, body in sections:
        assert header.heading is not None
        match = _PR_HEADER.fullmatch(header.heading[1])
        if not match:
            raise _invalid(header.number, f"invalid PR heading {header.text!r}; expected '## ID: title'")
        pid = match["id"]
        try:
            key = pr_identifier_key(pid)
        except ValueError as exc:
            raise _invalid(header.number, f"invalid PR identifier {pid!r}: {exc}") from exc
        if key in seen_ids:
            previous, number = seen_ids[key]
            raise _invalid(header.number, f"duplicate or case-colliding PR id {pid!r}; {previous!r} at line {number}")
        seen_ids[key] = (pid, header.number)
        fields: dict[str, list[_Line]] = {}
        field_at: dict[str, int] = {}
        active: str | None = None
        for raw in body:
            if raw.heading is not None:
                level, name = raw.heading
                if level != 3:
                    raise _invalid(raw.number, f"unexpected nested heading in {pid}")
                if name not in _SECTIONS or name in fields:
                    raise _invalid(raw.number, f"unknown or duplicate PR field {name!r} in {pid}")
                fields[name] = []
                field_at[name] = raw.number
                active = name
            elif active is None:
                if raw.text.strip():
                    raise _invalid(raw.number, f"text outside PR field in {pid}")
            else:
                if active == "Goal" and not raw.literal and _STATUS_LOOKALIKE.match(raw.text):
                    raise _invalid(raw.number, "status must use the '### Status' section")
                fields[active].append(raw)
        if not _REQUIRED_SECTIONS.issubset(fields):
            raise _invalid(header.number, f"{pid} requires fields {sorted(_REQUIRED_SECTIONS - set(fields))}")
        # Preserve literal code (including indentation and blank lines);
        # ordinary prose retains the historical whitespace normalization.
        goal = "\n".join(x.text if x.literal else x.text.strip()
                         for x in fields["Goal"] if x.literal or x.text.strip()).strip()
        if not goal or goal.startswith("- "):
            raise _invalid(field_at["Goal"], f"{pid}: Goal must be prose")
        status: str | None = None
        if "Status" in fields:
            status_lines = [line for line in fields["Status"] if line.text.strip()]
            if len(status_lines) != 1:
                raise _invalid(field_at["Status"], f"{pid} Status requires exactly one line")
            raw_status = status_lines[0].text.strip()
            if raw_status.startswith("- "):
                raw_status = raw_status[2:].strip()
            try:
                status = normalize_roadmap_status(raw_status)
            except PRSelectionError as exc:
                raise _invalid(status_lines[0].number, f"{pid}: {exc}") from exc
        deps = _items(fields["Dependencies"], f"{pid} Dependencies", at=field_at["Dependencies"], allow_none=True)
        for dep, raw in zip(deps, (x for x in fields["Dependencies"] if x.text.strip())):
            try:
                validate_pr_identifier(dep)
            except ValueError as exc:
                raise _invalid(raw.number, f"{pid}: invalid dependency id {dep!r}: {exc}") from exc
            if dep not in earlier_ids:
                raise _invalid(raw.number, f"{pid}: dependencies must refer to earlier roadmap PRs exactly: {dep!r}")
        checks = _items(fields["Checks"], f"{pid} Checks", at=field_at["Checks"])
        item = {
            "id": pid, "title": match["title"], "goal": goal,
            "depends_on": deps,
            "acceptance": _items(fields["Acceptance"], f"{pid} Acceptance", at=field_at["Acceptance"]),
            "allowed_paths": _items(fields["Allowed Paths"], f"{pid} Allowed Paths", at=field_at["Allowed Paths"]),
            "checks": checks,
        }
        try:
            validate_check_commands(checks)
        except ValueError as exc:
            raise _invalid(field_at["Checks"], f"{pid}: {exc}") from exc
        if "Fixtures" in fields:
            fixtures = _items(fields["Fixtures"], f"{pid} Fixtures", at=field_at["Fixtures"])
            for fixture, raw in zip(fixtures, (x for x in fields["Fixtures"] if x.text.strip()), strict=True):
                try:
                    validate_fixture_id(fixture)
                except ValueError as exc:
                    raise _invalid(raw.number, f"{pid}: invalid fixture identifier: {exc}") from exc
            # Omit the key when the section is absent to preserve legacy semantic pins.
            item["fixtures"] = fixtures
        if "Coding Host Checks" in fields:
            at = field_at["Coding Host Checks"]
            item["coding_host_checks"] = _items(fields["Coding Host Checks"], f"{pid} Coding Host Checks", at=at)
            try:
                validate_coding_host_checks(item)
            except ValueError as exc:
                raise _invalid(at, f"{pid}: {exc}") from exc
        if status is not None:
            item["status"] = status
        prs.append(item)
        earlier_ids.add(pid)
    return {
        "version": 2,
        "revision": meta["roadmap-revision"],
        "base_branch": meta["base-branch"],
        "command_timeout_seconds": _required_int(meta, "command-timeout-seconds", meta_at["command-timeout-seconds"]),
        "merge_mode": meta["merge-mode"],
        "required_checks": required_checks,
        "prs": prs,
    }


def roadmap_definition_sha256(config: dict, *, legacy: bool = False) -> str:
    """Hash the implementation contract; PR status and merge policy are operational."""
    definition = dict(config)
    if not legacy:
        definition.pop("merge_mode", None)
    definition["prs"] = [{key: value for key, value in pr.items() if key != "status"}
                         for pr in config["prs"]]
    encoded = json.dumps(definition, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def legacy_roadmap_definitions(config: dict) -> tuple[str, ...]:
    """Old semantic pins included one of two valid merge modes."""
    return tuple(roadmap_definition_sha256(dict(config, merge_mode=mode), legacy=True)
                 for mode in ("manual", "auto"))


def roadmap_input_status(state: dict, raw_sha256: str, definition_sha256: str,
                         legacy_definitions: tuple[str, ...] = ()) -> str:
    """Shared read-only checkpoint comparison for runtime and diagnostics.

    Legacy checkpoints can be upgraded only from their exact original bytes.
    A present but malformed semantic pin cannot fall back to legacy behavior.
    """
    old_raw = state.get("roadmap_sha256")
    if "roadmap_definition_sha256" not in state:
        return "LEGACY_MATCH" if old_raw == raw_sha256 else "LEGACY_CHANGED"
    old_definition = state["roadmap_definition_sha256"]
    if not all(isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value)
               for value in (old_raw, old_definition)):
        return "INVALID"
    if old_definition != definition_sha256:
        if old_definition not in legacy_definitions:
            return "DEFINITION_CHANGED"
        return "LEGACY_MATCH" if old_raw == raw_sha256 else "COMPATIBLE_UPDATE"
    return "MATCH" if old_raw == raw_sha256 else "COMPATIBLE_UPDATE"
