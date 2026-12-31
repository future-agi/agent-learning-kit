"""Runnable training recipe for LaTeX-OCR (Image to LaTeX).

Smoke dry-run (CPU-only, zero network/HF download):
    python examples/recipes/latex_ocr/recipe.py --smoke --dry-run

Hosted run:
    export FI_API_KEY=...
    export FI_SECRET_KEY=...
    python examples/recipes/latex_ocr/recipe.py --environment latex_ocr_fixture@v1 --model Qwen/Qwen2.5-VL-3B-Instruct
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
        "task": 'latex-001',
        "messages": [
            {"role": "system", "content": "You are solving a Future AGI latex_ocr task."},
            {"role": "user", "content": 'Transcribe the rendered equation image into canonical LaTeX.'},
            {"role": "assistant", "content": '\\frac{d}{dx} e^{x^2} = 2x e^{x^2}'},
        ],
        "trainable": [False, False, True],
        "reward": 1.0,
        "usable": True,
    },
    {
        "task": 'latex-002',
        "messages": [
            {"role": "system", "content": "You are solving a Future AGI latex_ocr task."},
            {"role": "user", "content": 'Transcribe the rendered equation image into canonical LaTeX.'},
            {"role": "assistant", "content": '\\sum_{k=1}^{n} k = \\frac{n(n+1)}{2}'},
        ],
        "trainable": [False, False, True],
        "reward": 0.92,
        "usable": True,
    },
    {
        "task": "latex_ocr-ungraded-drop",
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
        description=__doc__ or "LaTeX-OCR (Image to LaTeX)",
        argv=argv,
    )


if __name__ == "__main__":
    raise SystemExit(main())
