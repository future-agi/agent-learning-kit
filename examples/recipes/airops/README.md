# AirOps (Airline Irregular Operations Recovery)

- **Module:** `airops`
- **Environment:** `airops_bts@v1`
- **Trainer:** `grpo`
- **License:** `CC0-1.0`
- **Default model:** `Qwen/Qwen2.5-7B-Instruct`

## Notes
Public-domain U.S. Gov (17 U.S.C. §105) BTS/FAA/IEM/DOT storm-day packs (44 train / 26 eval) with FAR 117 crew legality and passenger rebooking.

## Quickstart (CPU Smoke Dry-Run — Zero Network)
```bash
python examples/recipes/airops/recipe.py --smoke --dry-run
```

## Render Cluster Launch Specs (Dry-Run)
```bash
python scripts/launch/hf_jobs.py --recipe examples/recipes/airops/recipe.json
python scripts/launch/slurm.py --recipe examples/recipes/airops/recipe.json
```
