# Desktop CUA (Linux GUI Automation)

- **Module:** `desktop_cua`
- **Environment:** `desktop_cua@v1`
- **Trainer:** `sft`
- **License:** `Apache-2.0`
- **Default model:** `Qwen/Qwen2.5-VL-7B-Instruct`

## Notes
Headless Xvfb + Openbox desktop automation with 3 tasks and mouse/keyboard tools.

## Quickstart (CPU Smoke Dry-Run — Zero Network)
```bash
python examples/recipes/desktop_cua/recipe.py --smoke --dry-run
```

## Render Cluster Launch Specs (Dry-Run)
```bash
python scripts/launch/hf_jobs.py --recipe examples/recipes/desktop_cua/recipe.json
python scripts/launch/slurm.py --recipe examples/recipes/desktop_cua/recipe.json
```
