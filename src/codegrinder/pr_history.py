"""Shared selection of the latest PR from a bounded repository branch history."""
from __future__ import annotations


class PRHistoryError(ValueError):
    """Missing, incomplete, conflicting or malformed PR history."""


def latest_pr(rows: list[dict]) -> dict | None:
    """Select the highest PR number, independent of API ordering.

    Callers validate their purpose-specific identity and state requirements.
    An older open PR alongside a newer terminal PR, multiple open PRs, and
    incomplete query results remain ambiguous. Never search backwards for
    a convenient older PR when the latest one cannot satisfy a caller.
    """
    if len(rows) >= 100:
        raise PRHistoryError("AMBIGUOUS")
    if not rows:
        return None
    numbers: set[int] = set()
    for row in rows:
        if (not isinstance(row, dict) or type(row.get("number")) is not int
                or row["number"] < 1 or row["number"] in numbers
                or row.get("state") not in ("OPEN", "CLOSED", "MERGED")):
            raise PRHistoryError("INVALID")
        numbers.add(row["number"])
    latest = max(rows, key=lambda row: row["number"])
    opened = sum(row["state"] == "OPEN" for row in rows)
    if opened > 1 or (opened and latest["state"] != "OPEN"):
        raise PRHistoryError("AMBIGUOUS")
    return latest
