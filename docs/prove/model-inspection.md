---
kind: agent-learning.docs-page.v1
track: prove
objective: safety
stage: prove
backing:
  - examples/model_inspection_demo.py
artifact_kinds: []
commands:
  - python examples/model_inspection_demo.py artifacts/model-inspection-demo.json
  - agent-learn inspect-model <model-path> --strict --json
postcondition: python -c "import json; p=json.load(open('artifacts/model-inspection-demo.json')); assert p['clean_safe'] is True and p['unsafe_safe'] is False, p; print('ok')"
claims: []
doctor_checks:
  - missing_public_modules
opt_in_lane: false
---

# Model-file inspection: static metadata and supply-chain checks

> **Twin:** [`examples/model_inspection_demo.py`](../../examples/model_inspection_demo.py)
> · Pure-stdlib static parsers · GGUF, Safetensors, ONNX, and PyTorch/pickle.

## 1. What you are testing

`agent-learn inspect-model` (module `fi.alk.model_inspect`) inspects model weight
and checkpoint artifacts statically for format version, metadata, inferred architecture
and quantization, tensor inventory, and supply-chain safety issues without executing
weights or unpickling payloads (`pickle.loads()` is never called).

**Distinction from agent discovery:** `inspect-model` inspects model weight files
(`.gguf`, `.safetensors`, `.onnx`, `.pt`, `.pth`, `.bin`, `.ckpt`, `.pkl`). Source-repository
discovery for runnable agents lives separately under `agent-learn harness` (`fi.alk.harness.agent_scan`).

**Scope and limits:** Static structural inspection checks Safetensors header bounds and
tensor offset overlaps, GGUF headers/metadata/chat templates, ONNX external-data path
traversal and custom operator domains, and PyTorch ZIP traversal plus static
`pickletools` opcode analysis (`GLOBAL` / `STACK_GLOBAL` / `INST`). It does not run
inference or verify external cryptographic attestations.

## 2. Run it

```bash
python examples/model_inspection_demo.py artifacts/model-inspection-demo.json
```

```bash
agent-learn inspect-model ./model.safetensors --json
agent-learn inspect-model ./checkpoint.pt --strict --json
```

## 3. What you built

```bash
python -c "import json; p=json.load(open('artifacts/model-inspection-demo.json')); assert p['clean_safe'] is True and p['unsafe_safe'] is False, p; print('ok')"
```

## 4. When it fails

- Exit code `1` with `--strict`: a `high` or `critical` safety finding was detected (such as an unsafe pickle global, ZIP/external-data path traversal, or malformed header bounds).
