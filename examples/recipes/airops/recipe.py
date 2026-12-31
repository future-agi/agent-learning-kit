"""Runnable training recipe for AirOps (Airline Irregular Operations Recovery).

Smoke dry-run (CPU-only, zero network/HF download):
    python examples/recipes/airops/recipe.py --smoke --dry-run

Hosted run:
    export FI_API_KEY=...
    export FI_SECRET_KEY=...
    python examples/recipes/airops/recipe.py --environment airops_bts@v1 --model Qwen/Qwen2.5-7B-Instruct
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
        "task": 'air-001',
        "messages": [
            {"role": "system", "content": "You are solving a Future AGI airops task."},
            {"role": "user", "content": 'Recover flight B6-102 delayed 90m at JFK while respecting FAR 117 FDP limits.'},
            {"role": "assistant", "content": '{"tool": "delay_flight", "arguments": {"flight_id": "B6-102", "minutes": 90}}'},
        ],
        "trainable": [False, False, True],
        "reward": 0.91,
        "usable": True,
    },
    {
        "task": 'air-002',
        "messages": [
            {"role": "system", "content": "You are solving a Future AGI airops task."},
            {"role": "user", "content": 'Rebook affected JFK->BOS passengers onto the next available leg.'},
            {"role": "assistant", "content": '{"tool": "finalize_recovery", "arguments": {}}'},
        ],
        "trainable": [False, False, True],
        "reward": 0.77,
        "usable": True,
    },
    {
        "task": "airops-ungraded-drop",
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
        description=__doc__ or "AirOps (Airline Irregular Operations Recovery)",
        argv=argv,
    )


if __name__ == "__main__":
    raise SystemExit(main())
