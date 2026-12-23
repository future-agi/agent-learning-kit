"""Runnable training recipe for RetroEnv (Multi-Step Retrosynthesis Planning).

Smoke dry-run (CPU-only, zero network/HF download):
    python examples/recipes/retro_env/recipe.py --smoke --dry-run

Hosted run:
    export FI_API_KEY=...
    export FI_SECRET_KEY=...
    python examples/recipes/retro_env/recipe.py --environment retro_env@v1 --model Qwen/Qwen2.5-7B-Instruct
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
        "task": 'retro-001',
        "messages": [
            {"role": "system", "content": "You are solving a Future AGI retro_env task."},
            {"role": "user", "content": 'Design a valid retrosynthesis route for Aspirin (CC(=O)Oc1ccccc1C(=O)O).'},
            {"role": "assistant", "content": '{"tool": "emit_routes", "arguments": {"routes": [{"steps": [{"product": "CC(=O)Oc1ccccc1C(=O)O", "reactants": ["O=C(O)c1ccccc1O", "CC(=O)OC(=O)C"]}]}]}}'},
        ],
        "trainable": [False, False, True],
        "reward": 0.88,
        "usable": True,
    },
    {
        "task": 'retro-002',
        "messages": [
            {"role": "system", "content": "You are solving a Future AGI retro_env task."},
            {"role": "user", "content": 'Design a valid retrosynthesis route for Acetaminophen (CC(=O)Nc1ccc(O)cc1).'},
            {"role": "assistant", "content": '{"tool": "emit_routes", "arguments": {"routes": [{"steps": [{"product": "CC(=O)Nc1ccc(O)cc1", "reactants": ["Nc1ccc(O)cc1", "CC(=O)OC(=O)C"]}]}]}}'},
        ],
        "trainable": [False, False, True],
        "reward": 0.85,
        "usable": True,
    },
    {
        "task": "retro_env-ungraded-drop",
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
        description=__doc__ or "RetroEnv (Multi-Step Retrosynthesis Planning)",
        argv=argv,
    )


if __name__ == "__main__":
    raise SystemExit(main())
