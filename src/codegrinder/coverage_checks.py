"""Recognize a concrete cargo-llvm-cov line-floor violation.

Do not infer coverage failure merely from an arbitrary percentage, a command
name, or a nonzero exit. Require the configured floor and a complete LLVM
summary with consistent counts. The caller gives operational failures priority.
"""
from __future__ import annotations

import re
import shlex
from dataclasses import dataclass
from fractions import Fraction

_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_NUMBER = r"[0-9]{1,12}"
_PERCENT = r"(?:[0-9]{1,3}(?:\.[0-9]{1,8})?%|-)"
_TOTAL = re.compile(
    rf"^TOTAL\s+{_NUMBER}\s+{_NUMBER}\s+{_PERCENT}"
    rf"\s+{_NUMBER}\s+{_NUMBER}\s+{_PERCENT}"
    rf"\s+(?P<lines>{_NUMBER})\s+(?P<missed>{_NUMBER})\s+(?P<percent>{_PERCENT})"
    rf"(?:\s+{_NUMBER}\s+{_NUMBER}\s+{_PERCENT})?\s*$"
)
_FLOOR = re.compile(r"[0-9]{1,3}(?:\.[0-9]{1,8})?")


@dataclass(frozen=True)
class LineCoverageFailure:
    required_percent: str
    reported_percent: str
    covered_lines: int
    total_lines: int


def _line_floor(command: str) -> str | None:
    # A final direct cargo invocation, optionally following prerequisites
    # chained with &&. Do not guess which command failed in arbitrary shell.
    if "\n" in command or "\r" in command:
        return None
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        return None
    if any(token and all(c in "();<>|&" for c in token) and token != "&&"
           for token in tokens):
        return None
    start = max((i + 1 for i, token in enumerate(tokens) if token == "&&"), default=0)
    args = tokens[start:]
    if args[:2] != ["cargo", "llvm-cov"] or "--" in args:
        return None
    floors = []
    for i, arg in enumerate(args):
        if arg == "--fail-under-lines":
            if i + 1 == len(args):
                return None
            floors.append(args[i + 1])
        elif arg.startswith("--fail-under-lines="):
            floors.append(arg.split("=", 1)[1])
    if len(floors) != 1 or not _FLOOR.fullmatch(floors[0]):
        return None
    return floors[0] if 0 < Fraction(floors[0]) <= 100 else None


def line_coverage_failure(command: str, returncode: int,
                          stdout: str, stderr: str) -> LineCoverageFailure | None:
    if returncode != 1:
        return None
    floor = _line_floor(command)
    if floor is None:
        return None
    # The standard text report has Lines, Missed Lines, Cover in this order.
    # Require exactly one matching report across both streams.
    matches = []
    for stream in (stdout, stderr):
        header_seen = False
        for line in _ANSI.sub("", stream).split("\n"):
            if re.match(r"^Filename\s+Regions\s+Missed Regions\s+Cover\s+Functions\s+"
                        r"Missed Functions\s+Executed\s+Lines\s+Missed Lines\s+Cover\b", line):
                header_seen = True
            if header_seen and line.startswith("TOTAL"):
                match = _TOTAL.fullmatch(line)
                if match is None:
                    return None
                matches.append(match)
    if len(matches) != 1:
        return None
    match = matches[0]
    total, missed = int(match["lines"]), int(match["missed"])
    reported = match["percent"]
    if total <= 0 or not 0 <= missed <= total or reported == "-":
        return None
    exact = Fraction(100 * (total - missed), total)
    # Check consistency with rounding to the displayed precision.
    decimal = reported[:-1]
    precision = len(decimal.partition(".")[2])
    if abs(Fraction(decimal) - exact) > Fraction(1, 2 * 10**precision):
        return None
    if exact >= Fraction(floor):
        return None
    return LineCoverageFailure(floor, reported, total - missed, total)
