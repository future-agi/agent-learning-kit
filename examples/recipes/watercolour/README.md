# Watercolour (p5.brush Aesthetic Painting)

- **Module:** `watercolour`
- **Environment:** `watercolour@v1`
- **Trainer:** `grpo`
- **License:** `Apache-2.0`
- **Default model:** `Qwen/Qwen2.5-7B-Instruct`

## Notes
Uses headless Chromium + p5.brush with sealed anti-cheat gate and pluggable offline/VLM judge.

## Quickstart (CPU Smoke Dry-Run — Zero Network)
```bash
python examples/recipes/watercolour/recipe.py --smoke --dry-run
```

## Render Cluster Launch Specs (Dry-Run)
```bash
python scripts/launch/hf_jobs.py --recipe examples/recipes/watercolour/recipe.json
python scripts/launch/slurm.py --recipe examples/recipes/watercolour/recipe.json
```
