"""Runnable training recipe for PortSim (Maritime Berth & Crane Scheduling).

Smoke dry-run (CPU-only, zero network/HF download):
    python examples/recipes/portsim/recipe.py --smoke --dry-run

Hosted run:
    export FI_API_KEY=...
    export FI_SECRET_KEY=...
    python examples/recipes/portsim/recipe.py --environment portsim_barcelona@v1 --model Qwen/Qwen2.5-7B-Instruct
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
        "task": 'port-001',
        "messages": [
            {"role": "system", "content": "You are solving a Future AGI portsim task."},
            {"role": "user", "content": 'Schedule vessels V1 (ETA 6) and V2 (ETA 18) on berths B1, B2 minimizing waiting cost.'},
            {"role": "assistant", "content": '{"tool": "assign_berth", "arguments": {"vessel_id": "V1", "berth_id": "B1", "start_hour": 6, "cranes": 2}}'},
        ],
        "trainable": [False, False, True],
        "reward": 0.94,
        "usable": True,
    },
    {
        "task": 'port-002',
        "messages": [
            {"role": "system", "content": "You are solving a Future AGI portsim task."},
            {"role": "user", "content": 'Finalize the weekly berth plan after resolving the wind bulletin.'},
            {"role": "assistant", "content": '{"tool": "finalize_schedule", "arguments": {}}'},
        ],
        "trainable": [False, False, True],
        "reward": 0.82,
        "usable": True,
    },
    {
        "task": "portsim-ungraded-drop",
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
        description=__doc__ or "PortSim (Maritime Berth & Crane Scheduling)",
        argv=argv,
    )


if __name__ == "__main__":
    raise SystemExit(main())
