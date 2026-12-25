# Scott Wu Card Arithmetic

- **Module:** `scott_wu_math`
- **Environment:** `scott_wu_math@v1`
- **Trainer:** `grpo`
- **License:** `Apache-2.0`
- **Default model:** `Qwen/Qwen2.5-7B-Instruct`

## Notes
Exact Fraction evaluator over 4-9 card arithmetic puzzles (3,639 train / 200 test).

## Quickstart (CPU Smoke Dry-Run — Zero Network)
```bash
python examples/recipes/scott_wu_math/recipe.py --smoke --dry-run
```

## Render Cluster Launch Specs (Dry-Run)
```bash
python scripts/launch/hf_jobs.py --recipe examples/recipes/scott_wu_math/recipe.json
python scripts/launch/slurm.py --recipe examples/recipes/scott_wu_math/recipe.json
```
