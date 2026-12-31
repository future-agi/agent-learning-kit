"""Runnable training recipe for OpenAI Math (Lean 4 Formal Proofs).

Smoke dry-run (CPU-only, zero network/HF download):
    python examples/recipes/openai_math/recipe.py --smoke --dry-run

Hosted run:
    export FI_API_KEY=...
    export FI_SECRET_KEY=...
    python examples/recipes/openai_math/recipe.py --environment openai_math_lean@v1 --model Qwen/Qwen2.5-Math-7B-Instruct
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
        "task": 'lean-001',
        "messages": [
            {"role": "system", "content": "You are solving a Future AGI openai_math task."},
            {"role": "user", "content": 'Prove `theorem add_zero_comm (n : Nat) : n + 0 = 0 + n` in Lean 4 without sorry.'},
            {"role": "assistant", "content": 'theorem add_zero_comm (n : Nat) : n + 0 = 0 + n := by simp'},
        ],
        "trainable": [False, False, True],
        "reward": 1.0,
        "usable": True,
    },
    {
        "task": 'lean-002',
        "messages": [
            {"role": "system", "content": "You are solving a Future AGI openai_math task."},
            {"role": "user", "content": 'Prove `theorem mul_one_right (n : Nat) : n * 1 = n` in Lean 4 without sorry.'},
            {"role": "assistant", "content": 'theorem mul_one_right (n : Nat) : n * 1 = n := by omega'},
        ],
        "trainable": [False, False, True],
        "reward": 1.0,
        "usable": True,
    },
    {
        "task": "openai_math-ungraded-drop",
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
        description=__doc__ or "OpenAI Math (Lean 4 Formal Proofs)",
        argv=argv,
    )


if __name__ == "__main__":
    raise SystemExit(main())
