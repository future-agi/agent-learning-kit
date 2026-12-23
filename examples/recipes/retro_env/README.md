# RetroEnv (Multi-Step Retrosynthesis Planning)

- **Module:** `retro_env`
- **Environment:** `retro_env@v1`
- **Trainer:** `grpo`
- **License:** `CC-BY-4.0`
- **Default model:** `Qwen/Qwen2.5-7B-Instruct`

## Notes
CC-BY-4.0 PaRoutes v2 / Lowe USPTO snapshot (13,200 train / 600 curated eval) with hard RDKit runtime verification.

## Quickstart (CPU Smoke Dry-Run — Zero Network)
```bash
python examples/recipes/retro_env/recipe.py --smoke --dry-run
```

## Render Cluster Launch Specs (Dry-Run)
```bash
python scripts/launch/hf_jobs.py --recipe examples/recipes/retro_env/recipe.json
python scripts/launch/slurm.py --recipe examples/recipes/retro_env/recipe.json
```
