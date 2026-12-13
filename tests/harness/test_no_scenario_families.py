"""Mechanical guard enforcing that no Scenario Family abstractions exist in ALK.

Browser and Desktop CUA extend the existing scenario generation pipeline natively
without introducing VariantSpace, scenario_variants, or family_key abstractions.
"""

from __future__ import annotations

from dataclasses import fields
from pathlib import Path

from fi.alk.splits import Task

_FORBIDDEN_TOKENS = (
    "VariantSpace",
    "variant_space",
    "scenario_variants",
    "family_key",
)


def test_no_scenario_family_abstractions_in_src() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    src_root = repo_root / "src" / "fi" / "alk"
    hits: list[str] = []
    for path in sorted(src_root.rglob("*")):
        if not path.is_file() or "__pycache__" in path.parts:
            continue
        if path.suffix not in {".py", ".md", ".json", ".yaml", ".yml", ".toml"}:
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        for token in _FORBIDDEN_TOKENS:
            if token in text:
                hits.append(
                    f"{path.relative_to(repo_root)} contains forbidden token {token!r}"
                )
    assert hits == [], "\n".join(hits)


def test_splits_task_fields_unchanged() -> None:
    assert tuple(f.name for f in fields(Task)) == ("key", "category")
