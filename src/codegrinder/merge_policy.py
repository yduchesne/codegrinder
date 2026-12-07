"""Resolve operational merge policy, separately from pinned implementation inputs."""
from __future__ import annotations

from dataclasses import dataclass

MERGE_MODES = ("manual", "auto")


@dataclass(frozen=True)
class MergePolicy:
    mode: str | None
    source: str

    def describe(self) -> str:
        labels = {"cli": "command line (--merge-mode)",
                  "configuration": "TOML ([workflow].merge_mode)",
                  "roadmap": "roadmap (merge-mode)",
                  "unresolved": "roadmap unavailable"}
        return f"{self.mode or 'N/A'} (source: {labels[self.source]})"


def resolve_merge_policy(roadmap_mode: str | None, configuration_mode: str | None = None,
                         cli_mode: str | None = None) -> MergePolicy:
    """Validate all provided values; higher precedence never excuses invalid input."""
    for source, value in (("roadmap", roadmap_mode), ("configuration", configuration_mode),
                          ("cli", cli_mode)):
        if value is not None and value not in MERGE_MODES:
            raise ValueError(f"MERGE_MODE_INVALID: {source} must be manual or auto")
    if cli_mode is not None:
        return MergePolicy(cli_mode, "cli")
    if configuration_mode is not None:
        return MergePolicy(configuration_mode, "configuration")
    if roadmap_mode is not None:
        return MergePolicy(roadmap_mode, "roadmap")
    return MergePolicy(None, "unresolved")
