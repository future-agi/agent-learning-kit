# Wordle (5-Letter Deduction Game)

- **Module:** `wordle`
- **Environment:** `wordle@v1`
- **Trainer:** `grpo`
- **License:** `Apache-2.0`
- **Default model:** `Qwen/Qwen2.5-3B-Instruct`

## Notes
50-word canonical suite (40 train / 10 test) with shaped feedback rewards.

## Quickstart (CPU Smoke Dry-Run — Zero Network)
```bash
python examples/recipes/wordle/recipe.py --smoke --dry-run
```

## Render Cluster Launch Specs (Dry-Run)
```bash
python scripts/launch/hf_jobs.py --recipe examples/recipes/wordle/recipe.json
python scripts/launch/slurm.py --recipe examples/recipes/wordle/recipe.json
```
