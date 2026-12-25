# FLEURS Multilingual ASR

- **Module:** `fleurs_asr`
- **Environment:** `fleurs_asr@v1`
- **Trainer:** `grpo`
- **License:** `CC-BY-4.0`
- **Default model:** `Qwen/Qwen2-Audio-7B-Instruct`

## Notes
CC-BY-4.0 Google FLEURS audio corpus with CER/WER routing (including ja_jp -> CER) and verbatim transcription.

## Quickstart (CPU Smoke Dry-Run — Zero Network)
```bash
python examples/recipes/fleurs_asr/recipe.py --smoke --dry-run
```

## Render Cluster Launch Specs (Dry-Run)
```bash
python scripts/launch/hf_jobs.py --recipe examples/recipes/fleurs_asr/recipe.json
python scripts/launch/slurm.py --recipe examples/recipes/fleurs_asr/recipe.json
```
