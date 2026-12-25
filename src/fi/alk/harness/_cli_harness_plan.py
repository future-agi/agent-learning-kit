"""Lookup helper for ``CliHarnessPlan.harness_for`` kept outside ``job.py``."""

from __future__ import annotations

from collections.abc import Mapping, Sequence


def resolve_cli_harness_assignment(
    assignments: Mapping[str, Sequence[str]],
    task_key: str,
    trial_index: int = 1,
) -> str:
    """Return the assigned CLI harness for ``(task_key, trial_index)`` (1-based)."""
    names = assignments.get(task_key)
    if not names:
        raise KeyError(f"no CLI harness assignment for task {task_key!r}")
    idx = int(trial_index) - 1
    if idx < 0 or idx >= len(names):
        raise IndexError(
            f"trial_index {trial_index} out of bounds for task {task_key!r} ({len(names)} assignments)"
        )
    return names[idx]
