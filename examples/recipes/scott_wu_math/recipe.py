"""Runnable training recipe for Scott Wu Card Arithmetic.

Smoke dry-run (CPU-only, zero network/HF download):
    python examples/recipes/scott_wu_math/recipe.py --smoke --dry-run

Hosted run:
    export FI_API_KEY=...
    export FI_SECRET_KEY=...
    python examples/recipes/scott_wu_math/recipe.py --environment scott_wu_math@v1 --model Qwen/Qwen2.5-7B-Instruct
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
        "task": 'cards-001',
        "messages": [
            {"role": "system", "content": "You are solving a Future AGI scott_wu_math task."},
            {"role": "user", "content": 'Make 24 using each card exactly once: [3, 3, 8, 8].'},
            {"role": "assistant", "content": '8 / (3 - 8 / 3)'},
        ],
        "trainable": [False, False, True],
        "reward": 1.0,
        "usable": True,
    },
    {
        "task": 'cards-002',
        "messages": [
            {"role": "system", "content": "You are solving a Future AGI scott_wu_math task."},
            {"role": "user", "content": 'Make 24 using each card exactly once: [4, 4, 10, 10].'},
            {"role": "assistant", "content": '(10 * 10 - 4) / 4'},
        ],
        "trainable": [False, False, True],
        "reward": 1.0,
        "usable": True,
    },
    {
        "task": "scott_wu_math-ungraded-drop",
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
        description=__doc__ or "Scott Wu Card Arithmetic",
        argv=argv,
    )


if __name__ == "__main__":
    raise SystemExit(main())
