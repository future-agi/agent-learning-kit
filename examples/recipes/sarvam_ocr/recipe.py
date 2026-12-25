"""Runnable training recipe for Sarvam Indic OCR (Evaluation Only).

Smoke dry-run (CPU-only, zero network/HF download):
    python examples/recipes/sarvam_ocr/recipe.py --smoke --dry-run

Hosted run:
    export FI_API_KEY=...
    export FI_SECRET_KEY=...
    python examples/recipes/sarvam_ocr/recipe.py --environment sarvam_indic_ocr@v1 --model Qwen/Qwen2.5-VL-7B-Instruct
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
        "task": 'sarvam-eval-001',
        "messages": [
            {"role": "system", "content": "You are solving a Future AGI sarvam_ocr task."},
            {"role": "user", "content": 'Transcribe the Indic text block crop verbatim.'},
            {"role": "assistant", "content": 'नमस्ते दुनिया'},
        ],
        "trainable": [False, False, True],
        "reward": 0.94,
        "usable": True,
    },
    {
        "task": 'sarvam-eval-002',
        "messages": [
            {"role": "system", "content": "You are solving a Future AGI sarvam_ocr task."},
            {"role": "user", "content": 'Transcribe the Indic text block crop verbatim.'},
            {"role": "assistant", "content": 'ভারতবর্ষ'},
        ],
        "trainable": [False, False, True],
        "reward": 0.87,
        "usable": True,
    },
    {
        "task": "sarvam_ocr-ungraded-drop",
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
        description=__doc__ or "Sarvam Indic OCR (Evaluation Only)",
        argv=argv,
    )


if __name__ == "__main__":
    raise SystemExit(main())
