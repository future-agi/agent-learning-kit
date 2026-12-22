# Sarvam Indic OCR (Evaluation Only)

- **Module:** `sarvam_ocr`
- **Environment:** `sarvam_indic_ocr@v1`
- **Trainer:** `eval_only`
- **License:** `Apache-2.0`
- **Evaluation Only:** `true` (`evaluation_only: true`)
- **Default model:** `Qwen/Qwen2.5-VL-7B-Instruct`

## Notes
**EVALUATION ONLY (`evaluation_only: true`):** Sarvam Indic OCR Bench (8,081 eval examples, Apache-2.0) is strictly an evaluation suite. Training on `split=train` is refused.

## Quickstart (CPU Smoke Dry-Run — Zero Network)
```bash
python examples/recipes/sarvam_ocr/recipe.py --smoke --dry-run
```

## Render Cluster Launch Specs (Dry-Run)
```bash
python scripts/launch/hf_jobs.py --recipe examples/recipes/sarvam_ocr/recipe.json
python scripts/launch/slurm.py --recipe examples/recipes/sarvam_ocr/recipe.json
```
