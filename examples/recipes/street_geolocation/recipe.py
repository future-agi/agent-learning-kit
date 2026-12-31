"""Runnable training recipe for Street Geolocation (Mapillary Multi-Tool Reasoning).

Smoke dry-run (CPU-only, zero network/HF download):
    python examples/recipes/street_geolocation/recipe.py --smoke --dry-run

Hosted run:
    export FI_API_KEY=...
    export FI_SECRET_KEY=...
    python examples/recipes/street_geolocation/recipe.py --environment street_geolocation@v1 --model Qwen/Qwen2.5-VL-7B-Instruct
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
        "task": 'geo-001',
        "messages": [
            {"role": "system", "content": "You are solving a Future AGI street_geolocation task."},
            {"role": "user", "content": 'Estimate the GPS coordinates of this street-level photo using map and crop tools.'},
            {"role": "assistant", "content": '{"tool": "submit_guess", "arguments": {"lat": 48.8566, "lon": 2.3522}}'},
        ],
        "trainable": [False, False, True],
        "reward": 0.88,
        "usable": True,
    },
    {
        "task": 'geo-002',
        "messages": [
            {"role": "system", "content": "You are solving a Future AGI street_geolocation task."},
            {"role": "user", "content": 'Estimate the GPS coordinates of this coastal road photo.'},
            {"role": "assistant", "content": '{"tool": "submit_guess", "arguments": {"lat": 41.3851, "lon": 2.1734}}'},
        ],
        "trainable": [False, False, True],
        "reward": 0.79,
        "usable": True,
    },
    {
        "task": "street_geolocation-ungraded-drop",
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
        description=__doc__ or "Street Geolocation (Mapillary Multi-Tool Reasoning)",
        argv=argv,
    )


if __name__ == "__main__":
    raise SystemExit(main())
