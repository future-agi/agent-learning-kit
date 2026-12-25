"""Runnable training recipe for FineProof (BYO-Only Olympiad Proofs).

Smoke dry-run (CPU-only, zero network/HF download):
    python examples/recipes/fineproof/recipe.py --smoke --dry-run

Hosted run:
    export FI_API_KEY=...
    export FI_SECRET_KEY=...
    python examples/recipes/fineproof/recipe.py --environment fineproof@byo --model Qwen/Qwen2.5-Math-7B-Instruct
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
        "task": 'fp-byo-001',
        "messages": [
            {"role": "system", "content": "You are solving a Future AGI fineproof task."},
            {"role": "user", "content": 'Prove that for every integer n >= 1, n(n+1) is even.'},
            {"role": "assistant", "content": 'Either n is even or n is odd; if n is odd then n+1 is even. Hence 2 divides n(n+1). QED.'},
        ],
        "trainable": [False, False, True],
        "reward": 0.86,
        "usable": True,
    },
    {
        "task": 'fp-byo-002',
        "messages": [
            {"role": "system", "content": "You are solving a Future AGI fineproof task."},
            {"role": "user", "content": 'Show that there are infinitely many primes.'},
            {"role": "assistant", "content": 'Assume finitely many primes p_1,...,p_k and consider N = p_1*...*p_k + 1; any prime factor of N is not in the list. QED.'},
        ],
        "trainable": [False, False, True],
        "reward": 0.95,
        "usable": True,
    },
    {
        "task": "fineproof-ungraded-drop",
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
        description=__doc__ or "FineProof (BYO-Only Olympiad Proofs)",
        argv=argv,
    )


if __name__ == "__main__":
    raise SystemExit(main())
