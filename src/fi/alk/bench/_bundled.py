"""Registry and resolution for bundled benchmark suites."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Final

from .._paths import project_root
from ._errors import BenchError

_BUNDLED_SUITES_DIR: Final[Path] = Path(__file__).resolve().parent / "_bundled_suites"


@dataclass(frozen=True)
class BundledSuiteEntry:
    """Metadata describing a packaged benchmark suite."""

    suite_id: str
    filename: str
    aliases: tuple[str, ...]
    modality: str
    control_mode: str
    grading: str
    example_command: str


BUNDLED_BENCH_SUITES: Final[tuple[BundledSuiteEntry, ...]] = (
    BundledSuiteEntry(
        suite_id="coding",
        filename="coding_starter.json",
        aliases=(
            "coding",
            "coding_starter",
            "coding-starter",
            "coding_starter.json",
        ),
        modality="coding",
        control_mode="artifact_in",
        grading="checks",
        example_command="agent-learn bench coding --mode artifact_in --reference",
    ),
    BundledSuiteEntry(
        suite_id="codeexec",
        filename="coding_command_starter.json",
        aliases=(
            "codeexec",
            "coding-command",
            "coding_command",
            "coding_command_starter",
            "coding-command-starter",
            "coding_command_starter.json",
        ),
        modality="coding",
        control_mode="artifact_in",
        grading="command",
        example_command="agent-learn bench codeexec --mode artifact_in --reference",
    ),
    BundledSuiteEntry(
        suite_id="voice",
        filename="voice_starter.json",
        aliases=("voice", "voice_starter", "voice-starter", "voice_starter.json"),
        modality="voice",
        control_mode="artifact_in",
        grading="voice",
        example_command="agent-learn bench voice --mode artifact_in --submission-file <turns.json>",
    ),
    BundledSuiteEntry(
        suite_id="pull",
        filename="pull_starter.json",
        aliases=("pull", "pull_starter", "pull-starter", "pull_starter.json"),
        modality="tool",
        control_mode="pull",
        grading="world",
        example_command='agent-learn bench pull --mode pull --agent \'{"type":"scripted","content":"done"}\'',
    ),
)

_ALIAS_TO_ENTRY: Final[dict[str, BundledSuiteEntry]] = {
    alias.lower(): entry
    for entry in BUNDLED_BENCH_SUITES
    for alias in entry.aliases
}


def bundled_bench_suite_path(filename: str) -> Path | None:
    """Return the path to a bundled benchmark suite file, or None if unknown."""
    candidate = Path(filename).name
    if candidate != filename:
        return None
    entry = _ALIAS_TO_ENTRY.get(candidate.lower())
    if entry is None:
        return None

    wheel_path = _BUNDLED_SUITES_DIR / entry.filename
    if wheel_path.is_file():
        return wheel_path

    # Editable/source checkout fallback when executed outside the repo root.
    try:
        repo_path = project_root(__file__) / "examples" / "bench_suites" / entry.filename
    except RuntimeError:
        return None
    if repo_path.is_file():
        return repo_path
    return None


def resolve_bundled_bench_suite(suite_ref: str | Path) -> Path | None:
    """Resolve a bundled suite ID, alias, or ``examples/bench_suites/...`` path."""
    raw = str(suite_ref).strip()
    if not raw:
        return None
    direct = _ALIAS_TO_ENTRY.get(raw.lower())
    if direct is not None:
        return bundled_bench_suite_path(direct.filename)

    posix = PurePosixPath(raw.replace("\\", "/"))
    parts = tuple(part for part in posix.parts if part not in {"", "."})
    if len(parts) == 3 and parts[0] == "examples" and parts[1] == "bench_suites":
        return bundled_bench_suite_path(parts[2])
    return None


def resolve_bench_suite_path(suite: str | Path) -> Path:
    """Resolve a suite argument: prefer user's existing local path, then bundled suites."""
    local = Path(suite).expanduser().resolve()
    if local.exists():
        return local
    bundled = resolve_bundled_bench_suite(suite)
    if bundled is not None:
        return bundled
    return local


def list_bundled_bench_suites(*, modality: str | None = None) -> list[dict[str, Any]]:
    """Return metadata for all packaged benchmark suites."""
    rows: list[dict[str, Any]] = []
    for entry in BUNDLED_BENCH_SUITES:
        if modality is not None and entry.modality != modality:
            continue
        path = bundled_bench_suite_path(entry.filename)
        payload: dict[str, Any] = {}
        if path is not None and path.is_file():
            payload = json.loads(path.read_text(encoding="utf-8"))
        tasks = list(payload.get("tasks") or [])
        rows.append(
            {
                "id": entry.suite_id,
                "name": str(payload.get("name") or entry.suite_id),
                "version": str(payload.get("version") or "1"),
                "modality": entry.modality,
                "control_mode": entry.control_mode,
                "grading": entry.grading,
                "aliases": list(entry.aliases),
                "task_count": len(tasks),
                "task_ids": [
                    str(t.get("id")) for t in tasks if isinstance(t, dict) and t.get("id")
                ],
                "description": str(payload.get("description") or ""),
                "example_command": entry.example_command,
                "available": path is not None and path.is_file(),
                "path": str(path) if path is not None else None,
            }
        )
    return rows


def load_bundled_bench_suite(name: str) -> dict[str, Any]:
    """Load and parse a bundled benchmark suite by ID or alias."""
    path = resolve_bundled_bench_suite(name)
    if path is None or not path.is_file():
        available = ", ".join(entry.suite_id for entry in BUNDLED_BENCH_SUITES)
        raise BenchError(f"unknown bundled bench suite {name!r}; available: {available}")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise BenchError(f"bundled suite {name!r} is not a JSON object")
    return data
