# Street Geolocation (Mapillary Multi-Tool Reasoning)

- **Module:** `street_geolocation`
- **Environment:** `street_geolocation@v1`
- **Trainer:** `grpo`
- **License:** `CC-BY-SA-4.0`
- **Default model:** `Qwen/Qwen2.5-VL-7B-Instruct`

## Notes
CC-BY-SA-4.0 Mapillary street imagery with mandatory per-task attribution and 1 km split isolation.

## Quickstart (CPU Smoke Dry-Run — Zero Network)
```bash
python examples/recipes/street_geolocation/recipe.py --smoke --dry-run
```

## Render Cluster Launch Specs (Dry-Run)
```bash
python scripts/launch/hf_jobs.py --recipe examples/recipes/street_geolocation/recipe.json
python scripts/launch/slurm.py --recipe examples/recipes/street_geolocation/recipe.json
```
