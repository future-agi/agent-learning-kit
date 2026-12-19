---
kind: agent-learning.docs-page.v1
track: eval
objective: capability
stage: evaluate
backing:
  - examples/provider_batch_backend_demo.py
artifact_kinds: []
commands:
  - python examples/provider_batch_backend_demo.py artifacts/provider-batch-demo.json
postcondition: python -c "import json; p=json.load(open('artifacts/provider-batch-demo.json')); assert p['succeeded_count']==1 and p['unsupported_blocked'], p; print('ok')"
claims: []
doctor_checks:
  - missing_public_modules
opt_in_lane: false
---

# Provider Batch API backend: delayed batch inference vs worker scheduling

> **Twin:** [`examples/provider_batch_backend_demo.py`](../../examples/provider_batch_backend_demo.py)
> · OpenAI & Anthropic Batch APIs · resumable job tracking · fail-closed provider gate.

## 1. What you are testing

`fi.evals.framework.backends` separates **worker scheduling** (`ThreadPoolBackend`,
`KubernetesBackend`, `RayBackend`, `CeleryBackend`, `TemporalBackend`, which shard
evaluation tasks across local threads or cluster workers) from **delayed provider
Batch API inference** (`ProviderBatchBackend`).

`ProviderBatchBackend` submits JSONL request batches directly to OpenAI (`/v1/files` +
`/v1/batches`), OpenAI-compatible endpoints, or Anthropic (`/v1/messages/batches`),
exposes the provider `job_id`, persists resumable job state to disk, polls completion,
parses per-row JSONL results in input order, and records token usage, batch-discounted
cost (kept as `None` when pricing is unknown), and turnaround latency. Unsupported
providers raise `UnsupportedBatchProviderError` immediately and never fall back to
synchronous billing.

## 2. Run it

```bash
python examples/provider_batch_backend_demo.py artifacts/provider-batch-demo.json
```

```python
from fi.evals.framework import ProviderBatchBackend, ProviderBatchConfig

backend = ProviderBatchBackend(
    ProviderBatchConfig(
        provider="openai",
        model="gpt-4o-mini",
        state_dir=".agent-learning/batches",
    )
)
job = backend.submit_batch_requests([
    {"custom_id": "case-1", "prompt": "Check whether the reply follows policy."},
])
# Later or in another process:
resumed = backend.resume_batch(job.job_id)
if resumed.is_terminal:
    result = backend.fetch_batch_results(resumed)
    print(result.succeeded_count, result.total_cost_usd)
```

## 3. What you built

```bash
python -c "import json; p=json.load(open('artifacts/provider-batch-demo.json')); assert p['succeeded_count']==1 and p['unsupported_blocked'], p; print('ok')"
```

## 4. When it fails

- `UnsupportedBatchProviderError`: the selected provider is outside `("openai", "anthropic", "openai_compatible")`; ALK refuses rather than switching to synchronous billing.
- `ProviderBatchError: missing API key`: set `ProviderBatchConfig.api_key` or `OPENAI_API_KEY` / `ANTHROPIC_API_KEY`.
