"""Regression tests for prompt/completion attribute extraction in EvaluationSpanProcessor."""

from types import SimpleNamespace

from fi.evals.otel.conventions import GenAIAttributes
from fi.evals.otel.processors.evaluation import EvaluationSpanProcessor
from fi.evals.otel.types import EvaluationResult


def _make_span(attrs, *, name="openai.chat.completions"):
    ctx = SimpleNamespace(trace_id=0x1234, span_id=0x5678)
    return SimpleNamespace(
        name=name,
        attributes=attrs,
        get_span_context=lambda: ctx,
    )


def test_evaluation_processor_reads_indexed_gen_ai_prompt_and_completion():
    seen = []
    callbacks = []

    def fake_evaluator(prompt, completion, model):
        seen.append((prompt, completion, model))
        return [EvaluationResult(metric="faithfulness", score=0.95)]

    processor = EvaluationSpanProcessor(
        metrics=["faithfulness"],
        evaluator=fake_evaluator,
        on_evaluation_complete=lambda sid, res: callbacks.append((sid, res)),
        async_evaluation=False,
        sample_rate=1.0,
    )
    span = _make_span(
        {
            GenAIAttributes.REQUEST_MODEL: "gpt-4o-mini",
            GenAIAttributes.prompt_content(0): "What is the capital of France?",
            GenAIAttributes.completion_content(0): "Paris.",
        }
    )

    processor.on_end(span)

    assert seen == [("What is the capital of France?", "Paris.", "gpt-4o-mini")]
    assert len(callbacks) == 1
    sid, results = callbacks[0]
    assert sid == f"{0x1234:032x}:{0x5678:016x}"
    assert len(results) == 1
    assert results[0].score == 0.95


def test_evaluation_processor_joins_multi_index_prompts_in_numeric_order():
    seen = []

    def fake_evaluator(prompt, completion, model):
        seen.append((prompt, completion, model))
        return [EvaluationResult(metric="relevance", score=1.0)]

    processor = EvaluationSpanProcessor(
        metrics=["relevance"],
        evaluator=fake_evaluator,
        async_evaluation=False,
        sample_rate=1.0,
    )
    # Intentionally insert out-of-order and multi-digit indices to verify numeric sorting
    span = _make_span(
        {
            GenAIAttributes.RESPONSE_MODEL: "claude-3-5-sonnet-20241022",
            GenAIAttributes.prompt_content(10): "Follow-up question",
            GenAIAttributes.prompt_content(2): "User question",
            GenAIAttributes.prompt_content(0): "System instructions",
            GenAIAttributes.completion_content(1): "Second choice",
            GenAIAttributes.completion_content(0): "First choice",
        }
    )

    processor.on_end(span)

    assert seen == [
        (
            "System instructions\nUser question\nFollow-up question",
            "First choice\nSecond choice",
            "claude-3-5-sonnet-20241022",
        )
    ]


def test_evaluation_processor_preserves_legacy_keys_and_skips_none_values():
    seen = []

    def fake_evaluator(prompt, completion, model):
        seen.append((prompt, completion, model))
        return [EvaluationResult(metric="clarity", score=0.8)]

    processor = EvaluationSpanProcessor(
        metrics=["clarity"],
        evaluator=fake_evaluator,
        async_evaluation=False,
        sample_rate=1.0,
    )
    # Legacy keys still work
    span_legacy = _make_span(
        {
            GenAIAttributes.INPUT_MESSAGES: "legacy prompt",
            GenAIAttributes.OUTPUT_MESSAGES: "legacy completion",
        }
    )
    processor.on_end(span_legacy)

    # None/empty legacy key falls back to indexed gen_ai attributes rather than returning "None"
    span_fallback = _make_span(
        {
            GenAIAttributes.INPUT_MESSAGES: None,
            GenAIAttributes.prompt_content(0): "real prompt",
            GenAIAttributes.OUTPUT_MESSAGES: "",
            GenAIAttributes.completion_content(0): "real completion",
        }
    )
    processor.on_end(span_fallback)

    assert seen == [
        ("legacy prompt", "legacy completion", None),
        ("real prompt", "real completion", None),
    ]
