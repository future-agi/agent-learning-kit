"""Runnable training recipe for FLEURS Multilingual ASR.

Smoke dry-run (CPU-only, zero network/HF download):
    python examples/recipes/fleurs_asr/recipe.py --smoke --dry-run

Hosted run:
    export FI_API_KEY=...
    export FI_SECRET_KEY=...
    python examples/recipes/fleurs_asr/recipe.py --environment fleurs_asr@v1 --model Qwen/Qwen2-Audio-7B-Instruct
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
        "task": 'fleurs-ja-001',
        "messages": [
            {"role": "system", "content": "You are solving a Future AGI fleurs_asr task."},
            {"role": "user", "content": 'Transcribe this Japanese speech accurately.'},
            {"role": "assistant", "content": '今日は晴れています'},
        ],
        "trainable": [False, False, True],
        "reward": 0.96,
        "usable": True,
    },
    {
        "task": 'fleurs-hi-002',
        "messages": [
            {"role": "system", "content": "You are solving a Future AGI fleurs_asr task."},
            {"role": "user", "content": 'Transcribe this Hindi speech accurately.'},
            {"role": "assistant", "content": 'आज मौसम बहुत अच्छा है'},
        ],
        "trainable": [False, False, True],
        "reward": 0.89,
        "usable": True,
    },
    {
        "task": "fleurs_asr-ungraded-drop",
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
        description=__doc__ or "FLEURS Multilingual ASR",
        argv=argv,
    )


if __name__ == "__main__":
    raise SystemExit(main())
