from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

from fi.evals.otel.processors.evaluation import EvaluationSpanProcessor
from fi.evals.otel.types import EvaluationResult


def _span():
    return SimpleNamespace(attributes={"llm.prompt": "Question", "llm.completion": "Answer"})


def test_synchronous_span_evaluation_discards_a_late_score(caplog):
    release = Event()
    finished = Event()
    complete = Mock()

    def evaluate(*_args):
        release.wait(timeout=5)
        finished.set()
        return [EvaluationResult(metric="custom", score=1.0)]

    processor = EvaluationSpanProcessor(
        evaluator=evaluate, async_evaluation=False, timeout_ms=50,
        on_evaluation_complete=complete,
    )
    try:
        processor.on_end(_span())
        assert not finished.is_set()
        assert "timed out after 50 ms" in caplog.text
    finally:
        release.set()
        processor.shutdown()
    complete.assert_not_called()


def test_async_span_evaluation_reports_every_queued_span(monkeypatch):
    started = Event()
    release = Event()
    complete = Mock()
    clock = Mock()
    clock.monotonic.return_value = 0.0
    monkeypatch.setattr("fi.evals.otel.processors.evaluation.time", clock)

    def evaluate(*_args):
        started.set()
        assert release.wait(timeout=5)
        return [EvaluationResult(metric="custom", score=1.0)]

    spans = [_span() for _ in range(4)]
    processor = EvaluationSpanProcessor(
        evaluator=evaluate, max_workers=1, timeout_ms=50, cache_enabled=False,
        on_evaluation_complete=complete,
    )
    try:
        for span in spans:
            processor.on_end(span)
        assert started.wait(timeout=5)
        clock.monotonic.return_value = 1.0
        release.set()
        assert processor.force_flush(timeout_millis=5000)
        calls = complete.call_args_list
        assert len(calls) == len(spans)
        assert {call.args[0] for call in calls} == {str(id(span)) for span in spans}
        assert all(call.args[1][0].score == 1.0 for call in calls)
    finally:
        release.set()
        processor.shutdown()


def test_raising_span_evaluator_logs_and_skips_without_caching(caplog):
    result = EvaluationResult(metric="custom", score=1.0)
    evaluate = Mock(side_effect=[ValueError(), [result]])
    complete = Mock()
    processor = EvaluationSpanProcessor(
        evaluator=evaluate, async_evaluation=False, on_evaluation_complete=complete,
    )
    try:
        processor.on_end(_span())
        assert "Skipping span evaluation (ValueError)" in caplog.text
        complete.assert_not_called()
        processor.on_end(_span())
        assert evaluate.call_count == 2
        assert complete.call_args.args[1] == [result]
    finally:
        processor.shutdown()


def test_span_evaluation_without_fi_keys_logs_and_skips(monkeypatch, caplog):
    monkeypatch.delenv("FI_API_KEY", raising=False)
    monkeypatch.delenv("FI_SECRET_KEY", raising=False)
    complete = Mock()
    processor = EvaluationSpanProcessor(async_evaluation=False, on_evaluation_complete=complete)
    try:
        processor.on_end(_span())
        assert "Skipping span evaluation (MissingAuthError)" in caplog.text
        complete.assert_not_called()
    finally:
        processor.shutdown()
