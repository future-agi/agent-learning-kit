# FineProof (BYO-Only Olympiad Proofs)

- **Module:** `fineproof`
- **Environment:** `fineproof@byo`
- **Trainer:** `grpo`
- **License:** `UNVERIFIED`
- **BYO Only:** `true` (`byo_only: true`)
- **Default model:** `Qwen/Qwen2.5-Math-7B-Instruct`

## Notes
**BYO-ONLY (`byo_only: true`, `license: UNVERIFIED`):** Upstream problem texts lack verified redistribution licenses (AoPS / IMOProofBench / ProofBench). ALK ships no hosted FineProof bytes and refuses hosted sealing; bring your own licensed dataset via `ALK_BYO_DATASET_DIR`.

## Quickstart (CPU Smoke Dry-Run — Zero Network)
```bash
python examples/recipes/fineproof/recipe.py --smoke --dry-run
```

## Render Cluster Launch Specs (Dry-Run)
```bash
python scripts/launch/hf_jobs.py --recipe examples/recipes/fineproof/recipe.json
python scripts/launch/slurm.py --recipe examples/recipes/fineproof/recipe.json
```
