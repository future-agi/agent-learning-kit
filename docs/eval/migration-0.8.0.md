# Migration Guide: Evals Catalog 0.8.0

## Overview

Release 0.8.0 adds the unified tier evaluation catalog across local pure-Python Code metrics
and backend-delegated Agent LLM evaluators, along with local helper packages for voice math,
CUA geometry/trajectories, and sandboxed code analysis.

- **Breaking changes:** None. All additions are backwards-compatible.
- **Deprecations:** None.

## What Is New

### 1. Local Pure-Python Code Evaluations (`fi.evals.metrics.tiers`)

42 zero-dependency local Code evaluation classes covering trajectory quality, cost efficiency,
tool-call F1, voice timing/latency math, CUA grounding/IoU, code specialist metrics, simulation
math, safety/format checks, regression detection, JSON Schema validation, robustness limits,
and perplexity.

```python
from fi.evals import TaskSuccessRateEval, TimeToFirstWordEval

cua_result = TaskSuccessRateEval().evaluate(
    trajectory=[{"action": "click", "selector": "#submit"}],
    ground_truth={"expected_steps": [{"action": "click", "selector": "#submit"}]},
)
voice_result = TimeToFirstWordEval().evaluate(ttfw_ms=420.0)
```

### 2. Backend-Delegated Agent LLM Evaluations (`fi.evals.llm.tiers`)

127 typed Agent evaluation classes organized across Tiers 01 through 21 plus M4 code evals,
exported at the top level of `fi.evals` and registered in `fi.evals.manager._EVAL_REGISTRY`.

```python
from fi.evals import VoiceAgentQualityEval, manager

cls = manager.get("voice_agent_quality")
result = VoiceAgentQualityEval().evaluate(
    transcript=[{"role": "assistant", "text": "Hello, how can I help?"}],
    call_metrics={"ttfw_ms": 380},
)
```

### 3. Unified Registry, TypedDicts, and Customizable Templates

- `fi.evals.manager._EVAL_REGISTRY`, `manager.get(slug)`, and `manager.list_registered_evals()`
  provide a single lookup surface across all registered Code and Agent tier evaluations.
- `fi.evals.types.Tier01Kwargs` and per-eval `*Kwargs` `TypedDict` types provide static typing
  for evaluation payloads.
- `fi.evals.templates` exposes `EvalTemplate` subclasses for customizable Agent tier evaluations.
