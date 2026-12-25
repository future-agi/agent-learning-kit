# Synthetic Math OCR Corpus (`@acme/math-ocr-corpus`)

This template packages a sealed Track C corpus release (`kind = "corpus"`) with 20 synthetic LaTeX OCR rows (16 train, 4 test) using the built-in `latex_ocr_fixture` adapter (`CC0-1.0`).

## Prerequisites

Install the `corpora` extra before regenerating Parquet data or running offline indexing/sealing:

```bash
pip install 'agent-learning-kit[env,corpora]'
```

## Verify the shipped release

```bash
python -m fi.alk.harness.corpora verify --bundle release --hosted
alk env test .
alk env certify . --out ./certified
```

## Regenerate the 20 rows, re-index, and re-seal

```bash
python3 data/generate_corpus.py --rows data/rows.jsonl --out build/parquet
python -m fi.alk.harness.corpora index --adapter latex_ocr_fixture --root build/parquet --out build/index
python -m fi.alk.harness.corpora seal --index-dir build/index --root build/parquet --out release --name math_ocr_corpus --verifier-id latex_ocr_cer.v1
python -m fi.alk.harness.corpora verify --bundle release --hosted
alk env certify . --out ./certified
```
