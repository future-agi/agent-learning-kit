# LaTeX-OCR (Image to LaTeX)

- **Module:** `latex_ocr`
- **Environment:** `latex_ocr_fixture@v1`
- **Trainer:** `grpo`
- **License:** `CC0-1.0`
- **Default model:** `Qwen/Qwen2.5-VL-3B-Instruct`

## Notes
Hosted fixture pack is CC0-1.0 (200/40). Upstream `unsloth/LaTeX_OCR` dataset license is unestablished and supported BYO-only.

## Quickstart (CPU Smoke Dry-Run — Zero Network)
```bash
python examples/recipes/latex_ocr/recipe.py --smoke --dry-run
```

## Render Cluster Launch Specs (Dry-Run)
```bash
python scripts/launch/hf_jobs.py --recipe examples/recipes/latex_ocr/recipe.json
python scripts/launch/slurm.py --recipe examples/recipes/latex_ocr/recipe.json
```
