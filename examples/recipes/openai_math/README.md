# OpenAI Math (Lean 4 Formal Proofs)

- **Module:** `openai_math`
- **Environment:** `openai_math_lean@v1`
- **Trainer:** `grpo`
- **License:** `Apache-2.0`
- **Default model:** `Qwen/Qwen2.5-Math-7B-Instruct`

## Notes
Image-backed Harbor suite running Lean 4 + Mathlib + Comparator on the dedicated alk-lean4-mathlib template.

## Quickstart (CPU Smoke Dry-Run — Zero Network)
```bash
python examples/recipes/openai_math/recipe.py --smoke --dry-run
```

## Render Cluster Launch Specs (Dry-Run)
```bash
python scripts/launch/hf_jobs.py --recipe examples/recipes/openai_math/recipe.json
python scripts/launch/slurm.py --recipe examples/recipes/openai_math/recipe.json
```
