"""Runnable training recipe for Desktop CUA (Linux GUI Automation).

Smoke dry-run (CPU-only, zero network/HF download):
    python examples/recipes/desktop_cua/recipe.py --smoke --dry-run

Hosted run:
    export FI_API_KEY=...
    export FI_SECRET_KEY=...
    python examples/recipes/desktop_cua/recipe.py --environment desktop_cua@v1 --model Qwen/Qwen2.5-VL-7B-Instruct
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
        "task": 'cua-001',
        "messages": [
            {"role": "system", "content": "You are solving a Future AGI desktop_cua task."},
            {"role": "user", "content": "Open the text editor and save 'hello' to ~/notes.txt."},
            {"role": "assistant", "content": '{"tool": "key", "arguments": {"combo": "ctrl+s"}}'},
        ],
        "trainable": [False, False, True],
        "reward": 1.0,
        "usable": True,
    },
    {
        "task": 'cua-002',
        "messages": [
            {"role": "system", "content": "You are solving a Future AGI desktop_cua task."},
            {"role": "user", "content": 'Click the Settings icon at (120, 48) and enable dark theme.'},
            {"role": "assistant", "content": '{"tool": "click", "arguments": {"x": 120, "y": 48}}'},
        ],
        "trainable": [False, False, True],
        "reward": 0.75,
        "usable": True,
    },
    {
        "task": "desktop_cua-ungraded-drop",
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
        description=__doc__ or "Desktop CUA (Linux GUI Automation)",
        argv=argv,
    )


if __name__ == "__main__":
    raise SystemExit(main())
