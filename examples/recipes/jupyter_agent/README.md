# Jupyter Agent (In-Sandbox Notebook Kernel)

- **Module:** `jupyter_agent`
- **Environment:** `jupyter_agent@v1`
- **Trainer:** `grpo`
- **License:** `Apache-2.0`
- **Default model:** `Qwen/Qwen2.5-Coder-7B-Instruct`

## Notes
Runs in-sandbox ipykernel (zero nested sandboxes, INV-6) over 36 train / 10 test tasks.

## Quickstart (CPU Smoke Dry-Run — Zero Network)
```bash
python examples/recipes/jupyter_agent/recipe.py --smoke --dry-run
```

## Render Cluster Launch Specs (Dry-Run)
```bash
python scripts/launch/hf_jobs.py --recipe examples/recipes/jupyter_agent/recipe.json
python scripts/launch/slurm.py --recipe examples/recipes/jupyter_agent/recipe.json
```
