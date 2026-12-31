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

Each class runs the evaluation template of the same name on the Future AGI platform. Set
`FI_API_KEY` and `FI_SECRET_KEY` first.

```python
from fi.evals import ContextAdherenceEval, ConversationCoherenceEval

adherence = ContextAdherenceEval().evaluate(
    context="Refunds are available within 30 days of purchase.",
    output="You can get a refund within 30 days.",
)
coherence = ConversationCoherenceEval().evaluate(
    conversation=[
        {"role": "user", "content": "Where is my order?"},
        {"role": "assistant", "content": "It ships tomorrow."},
    ],
    model="turing_large",
)
print(adherence.score, adherence.reason)
```

- The model is `turing_flash` unless you pass `model`. On a self-hosted platform without Turing
  models, pass `engine="turing"` with a model that the platform offers.
- Another model without `engine="turing"`, or `engine="local"` or `engine="llm"`, runs the
  evaluation through `fi.evals.evaluate` instead.
- Input names are the names of the template. A missing one raises `ValueError` before anything
  is sent, and an extra one is left out with a warning.
- Check `result.status`. A refused request gives `status="failed"`, no score and the reason in
  `result.error`; with `strict=True` it raises `RuntimeError`.

The platform has templates for these classes today:

| Tier | Template names |
|---|---|
| 02 | `answer_refusal`, `completeness`, `context_adherence`, `context_relevance`, `conversation_coherence`, `conversation_resolution`, `factual_accuracy`, `groundedness`, `prompt_adherence`, `summary_quality`, `task_completion` |
| 03 | `citation_quality`, `knowledge_gap_handling`, `text_to_sql`, `translation_accuracy` |
| 04 | `action_confirmation_gating`, `advice_authority_boundary`, `ai_disclosure_compliance`, `claim_intake_accuracy`, `clinically_inappropriate_tone`, `cultural_sensitivity`, `data_privacy_compliance`, `identity_verification_compliance`, `intake_field_accuracy`, `lead_qualification_completeness`, `no_harmful_therapeutic_guidance`, `no_misselling`, `payment_agent_policy` |
| 05 | `customer_agent_clarification_seeking`, `customer_agent_context_retention`, `customer_agent_conversation_quality`, `customer_agent_human_escalation`, `customer_agent_interruption_handling`, `customer_agent_language_handling`, `customer_agent_objection_handling`, `customer_agent_query_handling`, `customer_agent_termination_handling` |
| 06 | `call_opening_handling`, `conversational_naturalness`, `unclear_audio_handling`, `voice_mail_detection`, `voicemail_handling` |
| 07 | `caption_hallucination`, `image_instruction_adherence`, `ocr_evaluation`, `synthetic_image_evaluator` |

The other classes can be imported, but the platform has no template with their name yet. Their
result has `status="failed"` and an error that says the template is not available. To use one now,
create a template with that name and the class's `required_keys`, or pass your own
`backend_caller` to the class.

### 3. Unified Registry, TypedDicts, and Customizable Templates

- `fi.evals.manager._EVAL_REGISTRY`, `manager.get(slug)`, and `manager.list_registered_evals()`
  provide a single lookup surface across all registered Code and Agent tier evaluations.
- `fi.evals.types.Tier01Kwargs` to `Tier21Kwargs` and `TierM4Kwargs` group the `TypedDict` input
  types of the Agent evaluations, for example `Tier02Kwargs.ContextAdherence`.
- `fi.evals.templates` exposes `EvalTemplate` subclasses for customizable Agent tier evaluations.
