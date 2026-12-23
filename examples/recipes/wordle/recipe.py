"""Runnable training recipe for Wordle (5-Letter Deduction Game).

Smoke dry-run (CPU-only, zero network/HF download):
    python examples/recipes/wordle/recipe.py --smoke --dry-run

Hosted run:
    export FI_API_KEY=...
    export FI_SECRET_KEY=...
    python examples/recipes/wordle/recipe.py --environment wordle@v1 --model Qwen/Qwen2.5-3B-Instruct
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
        "task": 'wordle-001',
        "messages": [
            {"role": "system", "content": "You are solving a Future AGI wordle task."},
            {"role": "user", "content": 'Guess the hidden 5-letter word. Feedback on CRANE: C(absent) R(present) A(correct) N(absent) E(absent).'},
            {"role": "assistant", "content": '{"tool": "guess", "arguments": {"word": "ROAST"}}'},
        ],
        "trainable": [False, False, True],
        "reward": 0.9,
        "usable": True,
    },
    {
        "task": 'wordle-002',
        "messages": [
            {"role": "system", "content": "You are solving a Future AGI wordle task."},
            {"role": "user", "content": 'Guess the hidden 5-letter word. Feedback on SLATE: S(correct) L(absent) A(absent) T(present) E(correct).'},
            {"role": "assistant", "content": '{"tool": "guess", "arguments": {"word": "STONE"}}'},
        ],
        "trainable": [False, False, True],
        "reward": 1.0,
        "usable": True,
    },
    {
        "task": "wordle-ungraded-drop",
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
        description=__doc__ or "Wordle (5-Letter Deduction Game)",
        argv=argv,
    )


if __name__ == "__main__":
    raise SystemExit(main())
