"""Build a DesignWorld ALK authoring tree from built-in fixtures or a private pack.

Splits output into numbered bundles whenever an unpacked bundle would exceed
``MAX_BUNDLE_BYTES`` (150 MiB, safely under the 200 MiB upload cap).

Usage::

    python -m fi.alk.environments.designworld.build --out /tmp/dw-out [--pack DIR] [--skins figma,canva]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import shutil
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .pack import (
    FILE_DIALOG_OS,
    LAYOUT_MODES,
    SKINS,
    THEMES,
    DesignTaskSpec,
    compute_step_budget,
    load_builtin_fixtures,
    load_design_pack,
    render_synthetic_target_png,
)

MAX_BUNDLE_BYTES = 150 * 1024 * 1024  # 150 MiB split threshold
_PACKAGE_DIR = Path(__file__).parent
_SITE_HOST = "editor.designworld.test"


def _opaque_id(prefix: str, key: str, seed: int) -> str:
    digest = hashlib.sha256(f"{seed}:{prefix}:{key}".encode()).hexdigest()[:12]
    return f"{prefix}_{digest}"


def _copy_static_package(dest: Path) -> int:
    """Copy site/, handlers/, site.json, tools.json, world.sql, policy.json, fonts.json, NOTICE.md into ``dest``."""
    dest.mkdir(parents=True, exist_ok=True)
    total = 0
    for rel in ("site.json", "tools.json", "world.sql", "policy.json", "fonts.json", "NOTICE.md"):
        src = _PACKAGE_DIR / rel
        if src.is_file():
            dst = dest / rel
            shutil.copy2(src, dst)
            total += dst.stat().st_size
    for subdir in ("site", "handlers"):
        src_dir = _PACKAGE_DIR / subdir
        dst_dir = dest / subdir
        if dst_dir.exists():
            shutil.rmtree(dst_dir)
        shutil.copytree(src_dir, dst_dir)
        for p in dst_dir.rglob("*"):
            if p.is_file():
                total += p.stat().st_size
    return total


def split_tasks_into_bundles(
    tasks: Sequence[DesignTaskSpec],
    *,
    max_bundle_bytes: int = MAX_BUNDLE_BYTES,
    base_overhead_bytes: int = 0,
    per_task_extra_bytes: int = 0,
) -> list[list[DesignTaskSpec]]:
    """Partition ``tasks`` into contiguous bundles whose unpacked size stays under ``max_bundle_bytes``."""
    limit = max(1, int(max_bundle_bytes))
    bundles: list[list[DesignTaskSpec]] = []
    current: list[DesignTaskSpec] = []
    current_size = int(base_overhead_bytes)
    for task in tasks:
        task_size = max(1, int(task.estimated_bytes)) + int(per_task_extra_bytes)
        if current and (current_size + task_size) > limit:
            bundles.append(current)
            current = [task]
            current_size = int(base_overhead_bytes) + task_size
        else:
            current.append(task)
            current_size += task_size
    if current:
        bundles.append(current)
    return bundles


def _write_scenario(
    scenarios_dir: Path,
    task: DesignTaskSpec,
    *,
    skin: str,
    theme: str,
    seed: int,
    layout: str = "default",
    dialog_os: str = "mac",
) -> dict[str, Any]:
    scenario_key = f"{task.task_id}__{skin}"
    opaque_task_id = _opaque_id("dw", scenario_key, seed)
    scen_dir = scenarios_dir / scenario_key
    scen_dir.mkdir(parents=True, exist_ok=True)

    # Write target.png (from pack if present, else synthetic Pillow render of fixture).
    if task.target_png_path is not None and task.target_png_path.is_file():
        target_bytes = task.target_png_path.read_bytes()
    else:
        target_bytes = render_synthetic_target_png(task.document)
    (scen_dir / "target.png").write_bytes(target_bytes)

    doc_w = int(float(task.document.get("width") or 1080))
    doc_h = int(float(task.document.get("height") or 1080))
    bg = str(task.document.get("background") or "#ffffff")
    max_steps = compute_step_budget(task.document)

    # Opaque asset ids in task metadata (preserving fixture asset IDs when referenced in ground truth).
    assets_json = json.dumps(list(task.assets), sort_keys=True)
    setup_py = (
        "import json\n\n"
        "def setup(world):\n"
        "    world.execute(\n"
        "        'INSERT INTO design_tasks (task_id, title, skin, theme, width, height, background, assets_json, status) '\n"
        "        'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',\n"
        f"        ({opaque_task_id!r}, {task.title!r}, {skin!r}, {theme!r}, {doc_w}, {doc_h}, {bg!r}, {assets_json!r}, 'open'),\n"
        "    )\n"
    )
    (scen_dir / "setup.py").write_text(setup_py, encoding="utf-8")

    asset_names = ", ".join(str(a.get("id") or "") for a in task.assets if a.get("id"))
    asset_clause = f" Available assets: {asset_names}." if asset_names else ""
    instruction = (
        f"Recreate the target design on the {doc_w}x{doc_h} canvas in the editor.{asset_clause} "
        "Match the layout, colors, shapes, images, and text shown in the target image."
    )
    start_url = (
        f"http://{_SITE_HOST}/?skin={skin}&theme={theme}"
        f"&layout={layout}&os={dialog_os}&task_id={opaque_task_id}"
    )

    ground_truth_doc = {
        **dict(task.document),
        "schema_version": "alk.design-document.v1",
        "source": {"kind": "world_table", "app": skin, "version": "1.0"},
    }
    scenario_doc = {
        "name": scenario_key,
        "scenario_key": scenario_key,
        "use_case": "design_editor_replica",
        "instruction": instruction,
        "sub_goals": [],
        "solution": [
            {
                "tool": "design_save",
                "arguments": {
                    "task_id": opaque_task_id,
                    "expected_version": 0,
                    "document": ground_truth_doc,
                },
            }
        ],
        "surface_task": {
            "category": "core_workflow",
            "start_url": start_url,
            "observation": "screenshot",
            "reference_image": "target.png",
            "max_steps": max_steps,
            "max_seconds": 1700,
            "document": {
                "kind": "world_table",
                "table": "design_documents",
                "where": {"task_id": opaque_task_id},
                "app": skin,
                "version": "1.0",
                "width": doc_w,
                "height": doc_h,
            },
            "verifiers": ["document", "db"],
            "verifier_specs": [
                {
                    "name": "design_document",
                    "kind": "document",
                },
                {
                    "name": "design_row_written",
                    "kind": "db",
                    "table": "design_documents",
                    "where": {"task_id": opaque_task_id},
                    "forbid_other_changes": True,
                },
            ],
        },
    }
    (scen_dir / "scenario.json").write_text(
        json.dumps(scenario_doc, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return {"scenario_key": scenario_key, "split": task.split, "max_steps": max_steps}


def build_authoring_tree(
    out_dir: str | Path,
    *,
    pack_dir: str | Path | None = None,
    tasks: Sequence[DesignTaskSpec] | None = None,
    skins: Sequence[str] = ("figma",),
    split: str | None = None,
    seed: int = 0,
    max_bundle_bytes: int = MAX_BUNDLE_BYTES,
) -> dict[str, Any]:
    """Build one or more numbered DesignWorld authoring bundles under ``out_dir``."""
    out_root = Path(out_dir)
    out_root.mkdir(parents=True, exist_ok=True)
    valid_skins = [s.strip().lower() for s in skins if s.strip()]
    for skin in valid_skins:
        if skin not in SKINS:
            raise ValueError(f"unknown DesignWorld skin {skin!r}; expected one of {SKINS}")
    if not valid_skins:
        valid_skins = ["figma"]

    if tasks is not None:
        resolved_tasks = list(tasks)
    elif pack_dir is not None:
        resolved_tasks = load_design_pack(pack_dir, split=split)
    else:
        resolved_tasks = load_builtin_fixtures()
        if split is not None:
            norm = "train" if split.strip().lower() == "rl" else split.strip().lower()
            resolved_tasks = [t for t in resolved_tasks if t.split == norm]

    # Measure static package overhead once.
    static_bytes = sum(
        p.stat().st_size
        for sub in ("site", "handlers")
        for p in (_PACKAGE_DIR / sub).rglob("*")
        if p.is_file()
    )
    chunks = split_tasks_into_bundles(
        resolved_tasks,
        max_bundle_bytes=max_bundle_bytes,
        base_overhead_bytes=static_bytes,
        per_task_extra_bytes=max(1, len(valid_skins)) * 4096,
    )
    if not chunks:
        chunks = [[]]

    rng = random.Random(int(seed))
    bundle_paths: list[str] = []
    roster: dict[str, str] = {}
    scenario_count = 0

    for idx, chunk in enumerate(chunks, start=1):
        bundle_dir = out_root if len(chunks) == 1 else (out_root / f"bundle-{idx:02d}")
        _copy_static_package(bundle_dir)
        scenarios_dir = bundle_dir / "scenarios"
        scenarios_dir.mkdir(parents=True, exist_ok=True)
        for task in chunk:
            for skin in valid_skins:
                theme = THEMES[rng.randrange(len(THEMES))]
                layout = LAYOUT_MODES[rng.randrange(len(LAYOUT_MODES))]
                dialog_os = FILE_DIALOG_OS[rng.randrange(len(FILE_DIALOG_OS))]
                meta = _write_scenario(
                    scenarios_dir,
                    task,
                    skin=skin,
                    theme=theme,
                    seed=seed,
                    layout=layout,
                    dialog_os=dialog_os,
                )
                roster[meta["scenario_key"]] = meta["split"]
                scenario_count += 1
        (bundle_dir / "roster.json").write_text(
            json.dumps(roster, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        bundle_paths.append(str(bundle_dir))

    return {
        "bundles": bundle_paths,
        "bundle_count": len(bundle_paths),
        "scenario_count": scenario_count,
        "roster": roster,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m fi.alk.environments.designworld.build",
        description="Build a DesignWorld ALK authoring tree from synthetic fixtures or a private pack.",
    )
    parser.add_argument("--out", type=Path, required=True, help="Output directory.")
    parser.add_argument("--pack", type=Path, default=None, help="Optional external DesignWorld pack folder.")
    parser.add_argument("--skins", type=str, default="figma", help="Comma-separated list of skins.")
    parser.add_argument("--split", type=str, default=None, help="Optional split filter (train/rl/test).")
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--max-bundle-mb", type=int, default=150)
    args = parser.parse_args(list(argv) if argv is not None else None)

    skins = [s.strip() for s in args.skins.split(",") if s.strip()]
    summary = build_authoring_tree(
        args.out,
        pack_dir=args.pack,
        skins=skins,
        split=args.split,
        seed=args.seed,
        max_bundle_bytes=max(1, args.max_bundle_mb) * 1024 * 1024,
    )
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
