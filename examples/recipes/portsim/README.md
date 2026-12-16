# PortSim (Maritime Berth & Crane Scheduling)

- **Module:** `portsim`
- **Environment:** `portsim_barcelona@v1`
- **Trainer:** `grpo`
- **License:** `CC-BY-SA-4.0`
- **Default model:** `Qwen/Qwen2.5-7B-Instruct`

## Notes
Port of Barcelona open data (CC-BY-SA-4.0, 1,050 train / 50 eval) with CP-SAT optimal reference anchors.

## Quickstart (CPU Smoke Dry-Run — Zero Network)
```bash
python examples/recipes/portsim/recipe.py --smoke --dry-run
```

## Render Cluster Launch Specs (Dry-Run)
```bash
python scripts/launch/hf_jobs.py --recipe examples/recipes/portsim/recipe.json
python scripts/launch/slurm.py --recipe examples/recipes/portsim/recipe.json
```
