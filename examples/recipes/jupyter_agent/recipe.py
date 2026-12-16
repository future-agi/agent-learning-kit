"""Runnable training recipe for Jupyter Agent (In-Sandbox Notebook Kernel).

Smoke dry-run (CPU-only, zero network/HF download):
    python examples/recipes/jupyter_agent/recipe.py --smoke --dry-run

Hosted run:
    export FI_API_KEY=...
    export FI_SECRET_KEY=...
    python examples/recipes/jupyter_agent/recipe.py --environment jupyter_agent@v1 --model Qwen/Qwen2.5-Coder-7B-Instruct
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
        "task": 'nb-001',
        "messages": [
            {"role": "system", "content": "You are solving a Future AGI jupyter_agent task."},
            {"role": "user", "content": 'Execute Python in the notebook to compute the mean of [2, 4, 6, 8].'},
            {"role": "assistant", "content": '```python\nvals = [2, 4, 6, 8]\nprint(sum(vals) / len(vals))\n```'},
        ],
        "trainable": [False, False, True],
        "reward": 1.0,
        "usable": True,
    },
    {
        "task": 'nb-002',
        "messages": [
            {"role": "system", "content": "You are solving a Future AGI jupyter_agent task."},
            {"role": "user", "content": 'Load sales.csv and print the total revenue column sum.'},
            {"role": "assistant", "content": "```python\nimport csv\nprint(round(sum(float(r['revenue']) for r in csv.DictReader(open('sales.csv'))), 2))\n```"},
        ],
        "trainable": [False, False, True],
        "reward": 0.8,
        "usable": True,
    },
    {
        "task": "jupyter_agent-ungraded-drop",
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
        description=__doc__ or "Jupyter Agent (In-Sandbox Notebook Kernel)",
        argv=argv,
    )


if __name__ == "__main__":
    raise SystemExit(main())
