"""Runnable training recipe for Watercolour (p5.brush Aesthetic Painting).

Smoke dry-run (CPU-only, zero network/HF download):
    python examples/recipes/watercolour/recipe.py --smoke --dry-run

Hosted run:
    export FI_API_KEY=...
    export FI_SECRET_KEY=...
    python examples/recipes/watercolour/recipe.py --environment watercolour@v1 --model Qwen/Qwen2.5-7B-Instruct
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
        "task": 'wc-001',
        "messages": [
            {"role": "system", "content": "You are solving a Future AGI watercolour task."},
            {"role": "user", "content": 'Write a WEBGL p5.brush watercolour sketch of a misty pine hill.'},
            {"role": "assistant", "content": "function setup() { createCanvas(600, 600, WEBGL); brush.load(); brush.fill('#3b6e5c', 90); brush.polygon([[-120,80],[0,-110],[120,80]]); }"},
        ],
        "trainable": [False, False, True],
        "reward": 0.84,
        "usable": True,
    },
    {
        "task": 'wc-002',
        "messages": [
            {"role": "system", "content": "You are solving a Future AGI watercolour task."},
            {"role": "user", "content": 'Write a WEBGL p5.brush watercolour sketch of a sunset horizon.'},
            {"role": "assistant", "content": "function setup() { createCanvas(600, 600, WEBGL); brush.load(); brush.bleed(0.2); brush.set('watercolor', '#d96b43', 1.2); brush.line(-200, 0, 200, 0); }"},
        ],
        "trainable": [False, False, True],
        "reward": 0.71,
        "usable": True,
    },
    {
        "task": "watercolour-ungraded-drop",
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
        description=__doc__ or "Watercolour (p5.brush Aesthetic Painting)",
        argv=argv,
    )


if __name__ == "__main__":
    raise SystemExit(main())
