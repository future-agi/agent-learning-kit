# DesignWorld (Six-Editor Document Authoring SFT)

- **Module:** `designworld`
- **Environment:** `designworld@v1`
- **Trainer:** `sft`
- **License:** `Apache-2.0`
- **Default model:** `Qwen/Qwen2.5-VL-7B-Instruct`

## Notes
Uses ALK's 12 original Apache-2.0 templates + 4 OFL-1.1 font families across 6 distinct replica editors with real document_verifier grading.

## Quickstart (CPU Smoke Dry-Run — Zero Network)
```bash
python examples/recipes/designworld/recipe.py --smoke --dry-run
```

## Render Cluster Launch Specs (Dry-Run)
```bash
python scripts/launch/hf_jobs.py --recipe examples/recipes/designworld/recipe.json
python scripts/launch/slurm.py --recipe examples/recipes/designworld/recipe.json
```
