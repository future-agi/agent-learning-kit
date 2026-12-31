"""Runnable training recipe for DesignWorld (Six-Editor Document Authoring SFT).

Smoke dry-run (CPU-only, zero network/HF download):
    python examples/recipes/designworld/recipe.py --smoke --dry-run

Hosted run:
    export FI_API_KEY=...
    export FI_SECRET_KEY=...
    python examples/recipes/designworld/recipe.py --environment designworld@v1 --model Qwen/Qwen2.5-VL-7B-Instruct
"""

from __future__ import annotations

import sys
from collections.abc import Sequence
from pathlib import Path

RECIPES_ROOT = Path(__file__).resolve().parents[1]
if str(RECIPES_ROOT) not in sys.path:
    sys.path.insert(0, str(RECIPES_ROOT))

from _common import run_recipe_cli  # noqa: E402

SAMPLE_ROWS = [
    {
        "task": 'dw-001',
        "messages": [
            {"role": "system", "content": "You are solving a Future AGI designworld task."},
            {"role": "user", "content": 'Reproduce the poster header with Inter Bold 48px centered at y=64.'},
            {"role": "assistant", "content": '{"tool": "update_layer", "arguments": {"id": "title", "fontFamily": "Inter", "fontSize": 48, "y": 64}}'},
        ],
        "trainable": [False, False, True],
        "reward": 0.93,
        "usable": True,
    },
    {
        "task": 'dw-002',
        "messages": [
            {"role": "system", "content": "You are solving a Future AGI designworld task."},
            {"role": "user", "content": 'Set the card background color to #1e293b and align body text left.'},
            {"role": "assistant", "content": '{"tool": "set_fill", "arguments": {"id": "bg", "color": "#1e293b"}}'},
        ],
        "trainable": [False, False, True],
        "reward": 0.85,
        "usable": True,
    },
    {
        "task": "designworld-ungraded-drop",
        "messages": [
            {"role": "user", "content": "Episode that failed grading."},
            {"role": "assistant", "content": "partial output"},
        ],
        "trainable": [False, True],
        "reward": None,
        "usable": False,
        "grading_code": "ungraded_verifier_timeout",
    },
]


def main(argv: Sequence[str] | None = None) -> int:
    return run_recipe_cli(
        Path(__file__).resolve().parent,
        SAMPLE_ROWS,
        description=__doc__ or "DesignWorld (Six-Editor Document Authoring SFT)",
        argv=argv,
    )


if __name__ == "__main__":
    raise SystemExit(main())
