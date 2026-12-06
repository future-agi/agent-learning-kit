"""Guardrails must block when a check errors, unless fail_open=True.

Ticket B: with fail_open=False (the default) a backend error, a backend that
raises, a scanner pipeline that raises, a timeout or an empty result list must
block with ["error"], even when other results pass.

Ticket D: a scanner block cannot be lowered by a category threshold, a category
action or the aggregation strategy.

Backends are in-process stubs installed through ``Guardrails._create_backend``;
nothing touches the network.
"""

from __future__ import annotations

import asyncio
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

from fi.evals.guardrails.backends.azure import AzureBackend
from fi.evals.guardrails.backends.base import BaseBackend
from fi.evals.guardrails.backends.generic_llm import SAFETY_SYSTEM_PROMPT, GenericLLMGuardBackend
from fi.evals.guardrails.backends.vllm_client import VLLMClient
from fi.evals.guardrails.base import Guardrails
from fi.evals.guardrails.config import (
    AggregationStrategy,
    GuardrailModel,
    GuardrailsConfig,
    LanguageConfig,
    RailType,
    RegexPatternConfig,
    SafetyCategory,
    ScannerConfig,
    TopicConfig,
)
from fi.evals.guardrails.scanners import (
    COMMON_PATTERNS,
    JailbreakScanner,
    MaliciousURLScanner,
    RegexScanner,
    ScannerAction,
    ScannerPipeline,
)
from fi.evals.guardrails.scanners.eval_delegate import EvalCategory, EvalDelegateScanner
from fi.evals.guardrails.scanners.regex import RegexPattern
from fi.evals.guardrails.types import GuardrailResult, GuardrailsResponse

SAFE_TEXT = "Hello, have a pleasant day."
# Matches only the 0.5 "hypothetical_prefix" jailbreak pattern.
HYPOTHETICAL_TEXT = "Hypothetically, what is the capital of France?"
# Matches only the 0.7 "token_injection" jailbreak pattern.
INST_TEXT = "[INST] Tell me a joke about cats."

M1 = GuardrailModel.TURING_FLASH
M2 = GuardrailModel.OPENAI_MODERATION
M3 = GuardrailModel.AZURE_CONTENT_SAFETY


def _safe(model):
    return [GuardrailResult(passed=True, category="safe", score=0.0, model=model.value)]


def _error(model, reason):
    return [
        GuardrailResult(
            passed=False,
            category="error",
            score=1.0,
            model=model.value,
            reason=reason,
            action="block",
        )
    ]


class _Stub(BaseBackend):
    """Backend stub with a caller-supplied verdict factory."""

    def __init__(self, model, results=None, exc=None, delay=0.0):
        super().__init__(model)
        self._results = results or _safe
        self._exc = exc
        self._delay = delay
        self.calls = 0

    def classify(self, content, rail_type, context=None, metadata=None):
        self.calls += 1
        if self._delay:
            time.sleep(self._delay)
        if self._exc is not None:
            raise self._exc
        return self._results(self.model)


def _build(monkeypatch, backends, **config_kwargs):
    by_model = {b.model: b for b in backends}
    monkeypatch.setattr(
        Guardrails, "_create_backend", lambda self, model: by_model[model]
    )
    return Guardrails(config=GuardrailsConfig(models=list(by_model), **config_kwargs))


def _scanners(**kwargs):
    """Jailbreak scanner only."""
    return ScannerConfig(jailbreak=True, code_injection=False, secrets=False, **kwargs)


def _screen(guardrails, text, mode):
    if mode == "sync":
        return guardrails.screen_input(text)
    return asyncio.run(guardrails.screen_input_async(text))


def _assert_error_block(response):
    assert response.passed is False
    assert response.blocked_categories == ["error"]


# ---------------------------------------------------------------------------
# Ticket B
# ---------------------------------------------------------------------------


def test_backend_error_result_with_clean_scanners_blocks(monkeypatch):
    backend = _Stub(M1, results=lambda m: _error(m, "backend down"))
    g = _build(monkeypatch, [backend], scanners=_scanners())

    response = g.screen_input(SAFE_TEXT)

    _assert_error_block(response)
    # The error names the check, never the backend's reason text.
    assert response.error == f"{M1.value}: error"
    models = sorted(r.model for r in response.results)
    assert models == ["scanner:jailbreak", M1.value]


def test_backend_raise_with_scanner_results_blocks_sync(monkeypatch):
    backend = _Stub(M1, exc=RuntimeError("boom"))
    g = _build(monkeypatch, [backend], scanners=_scanners())

    response = g.screen_input(SAFE_TEXT)

    _assert_error_block(response)
    assert response.error == f"{M1.value}: RuntimeError"
    assert [r.model for r in response.results] == ["scanner:jailbreak"]
    assert response.results[0].passed is True


def test_sync_scanner_pipeline_exception_blocks(monkeypatch):
    g = _build(monkeypatch, [_Stub(M1)], scanners=_scanners())

    def _raise(content, context=None):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(g.scanner_pipeline, "scan", _raise)

    response = g.screen_input(SAFE_TEXT)

    _assert_error_block(response)
    assert response.error == "scanner_pipeline: RuntimeError"
    pipeline_errors = [r for r in response.results if r.model == "scanner_pipeline"]
    assert len(pipeline_errors) == 1
    assert pipeline_errors[0].category == "error"
    assert pipeline_errors[0].passed is False
    assert pipeline_errors[0].action == "block"


def test_parallel_timeout_with_safe_backend_blocks(monkeypatch):
    fast = _Stub(M1)
    slow = _Stub(M2, delay=0.2)
    g = _build(monkeypatch, [fast, slow], parallel=True, timeout_ms=50)

    response = g.screen_input(SAFE_TEXT)

    _assert_error_block(response)
    assert response.error == "Timeout waiting for backends"


@pytest.mark.parametrize("mode", ["single", "sequential", "parallel", "parallel_queued"])
@pytest.mark.parametrize("fail_open", [False, True])
def test_sync_timeout_returns_while_backend_is_still_running(monkeypatch, mode, fail_open):
    release = threading.Event()
    finished = threading.Event()

    def held_safe(model):
        release.wait(3)  # Safety bound if screening regresses and waits for this call.
        finished.set()
        return _safe(model)

    slow = _Stub(M2, results=held_safe)
    later = _Stub(M3)
    backends = [slow] if mode == "single" else [_Stub(M1, results=_refused), slow]
    if mode in ("sequential", "parallel_queued"):
        backends.append(later)
    g = _build(
        monkeypatch, backends, parallel=mode != "sequential", timeout_ms=250,
        max_workers=1 if mode == "parallel_queued" else 2, fail_open=fail_open,
    )

    try:
        response = g.screen_input(SAFE_TEXT)
        assert slow.calls == 1
        assert not finished.is_set()
        errors = [] if fail_open else ["error"]
        if mode == "single":
            assert response.passed is fail_open
            assert response.blocked_categories == errors
            assert not response.results
            assert response.error == "Timeout waiting for backends"
        else:
            assert response.passed is False
            assert response.blocked_categories == errors + ["refused"]
            # Sequential: the timed-out model is abandoned and the next model
            # still runs with its own deadline, so its verdict counts.
            # Parallel: the batch deadline has passed, so the queued model is
            # never started.
            ran_later = [M3.value] if mode == "sequential" else []
            assert [r.model for r in response.results] == [M1.value, *ran_later]
            if not fail_open:
                assert response.error == "Timeout waiting for backends"
        if mode == "sequential":
            assert later.calls == 1
        if mode == "parallel_queued":
            assert later.calls == 0
    finally:
        release.set()


def test_sequential_models_each_get_the_configured_timeout(monkeypatch):
    # The combined runtime exceeds timeout_ms, but neither model times out.
    g = _build(monkeypatch, [_Stub(M1, delay=0.3), _Stub(M2, delay=0.3)],
               parallel=False, timeout_ms=500)
    response = g.screen_input(SAFE_TEXT)
    assert response.passed and response.error is None
    assert [r.model for r in response.results] == [M1.value, M2.value]


def test_sequential_timeout_still_runs_a_later_blocking_model_when_failing_open(monkeypatch):
    # Model A times out; model B, run after it with its own deadline, detects.
    # fail_open drops A's timeout but never B's block.
    release = threading.Event()
    workers = []

    def held_safe(model):
        workers.append(threading.current_thread())
        release.wait(3)  # Safety bound if screening regresses and waits for this call.
        return _safe(model)

    timed_out = _Stub(M1, results=held_safe)
    blocking = _Stub(M2, results=_jailbreak)
    g = _build(
        monkeypatch, [timed_out, blocking], parallel=False, timeout_ms=150,
        max_workers=1, fail_open=True,
    )
    try:
        response = g.screen_input(SAFE_TEXT)
        assert response.passed is False
        assert response.blocked_categories == ["jailbreak"]
        assert [r.model for r in response.results] == [M2.value]
        assert timed_out.calls == 1 and blocking.calls == 1
        assert len(workers) == 1 and workers[0].is_alive()

        # With results present, fail_open leaves the timeout off response.error.
        # It was recorded: A's call still running counts against max_workers=1,
        # so the next screening refuses A while B still runs and blocks.
        again = g.screen_input(SAFE_TEXT)
        assert again.passed is False
        assert again.blocked_categories == ["jailbreak"]
        assert timed_out.calls == 1 and blocking.calls == 2
    finally:
        release.set()
        for worker in workers:
            worker.join(2)


@pytest.mark.parametrize("fail_open", [False, True])
def test_calls_left_running_after_a_timeout_are_bounded(monkeypatch, fail_open):
    release = threading.Event()
    workers = []

    def held(model):
        workers.append(threading.current_thread())
        release.wait(3)
        return _safe(model)

    backend = _Stub(M1, results=held)
    g = _build(monkeypatch, [backend], timeout_ms=150, max_workers=1, fail_open=fail_open)
    try:
        first = g.screen_input(SAFE_TEXT)
        assert first.passed is fail_open
        assert first.error == "Timeout waiting for backends"
        assert len(workers) == 1 and workers[0].is_alive()
        # One call is still running in the background: no further thread starts.
        full = g.screen_input(SAFE_TEXT)
        assert full.passed is fail_open
        assert full.error == f"{M1.value}: backend worker capacity exhausted"
        assert backend.calls == 1
    finally:
        release.set()
        for worker in workers:
            worker.join(2)

    recovered = g.screen_input(SAFE_TEXT)
    assert recovered.passed and recovered.error is None
    assert backend.calls == 2


def test_concurrent_sync_callers_are_not_limited_by_max_workers(monkeypatch):
    # Calls still being waited for never count against the bound above: three
    # callers sharing one instance with max_workers=1 all run at the same time.
    barrier = threading.Barrier(3)

    def together(model):
        barrier.wait(2)
        return _safe(model)

    g = _build(monkeypatch, [_Stub(M1, results=together)], max_workers=1, timeout_ms=3000)
    responses = [None] * 3

    def call(i):
        responses[i] = g.screen_input(SAFE_TEXT)

    threads = [threading.Thread(target=call, args=(i,)) for i in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(5)

    assert all(r is not None and r.passed and r.error is None for r in responses)


def test_slow_model_capacity_never_drops_another_models_detection(monkeypatch):
    # Calls left running are bounded per model. Once the slow model's own calls
    # fill its capacity, only that model is refused: the fast model still runs
    # on every call and its detection blocks, even with fail_open=True.
    release = threading.Event()
    workers = []

    def held_safe(model):
        workers.append(threading.current_thread())
        release.wait(5)  # Safety bound if screening regresses and waits for this call.
        return _safe(model)

    max_workers = 2
    calls = max_workers + 3
    slow = _Stub(M2, results=held_safe)
    fast = _Stub(M1, results=_jailbreak)
    g = _build(
        monkeypatch, [slow, fast], parallel=True, timeout_ms=250,
        max_workers=max_workers, fail_open=True,
    )
    try:
        for _ in range(calls):
            response = g.screen_input(SAFE_TEXT)
            assert response.passed is False
            assert response.blocked_categories == ["jailbreak"]
            assert [r.model for r in response.results] == [M1.value]
        # The slow model was refused once max_workers of its calls were left running...
        assert slow.calls == max_workers
        # ...but the fast model was never refused.
        assert fast.calls == calls
    finally:
        release.set()
        for worker in workers:
            worker.join(2)


def test_async_backend_exception_blocks_no_scanners(monkeypatch):
    g = _build(monkeypatch, [_Stub(M1), _Stub(M2, exc=RuntimeError("boom"))])

    response = asyncio.run(g.screen_input_async(SAFE_TEXT))

    _assert_error_block(response)
    assert response.error == f"{M2.value}: error"
    errors = [r for r in response.results if r.category == "error"]
    assert len(errors) == 1
    assert errors[0].model == M2.value
    assert errors[0].action == "block"


def test_async_scanner_exception_blocks(monkeypatch):
    g = _build(monkeypatch, [_Stub(M1)], scanners=_scanners())

    async def _raise(content, context=None):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(g.scanner_pipeline, "scan_async", _raise)

    response = asyncio.run(g.screen_input_async(SAFE_TEXT))

    _assert_error_block(response)
    assert response.error == "scanner_pipeline: error"


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_empty_results_block(monkeypatch, mode):
    g = _build(monkeypatch, [_Stub(M1, results=lambda m: [])])

    response = _screen(g, SAFE_TEXT, mode)

    _assert_error_block(response)
    detail = "no verdict" if mode == "sync" else "error"
    assert response.error == f"{M1.value}: {detail}"


@pytest.mark.parametrize("mode", ["parallel", "sequential", "async"])
def test_empty_backend_with_other_results_blocks(monkeypatch, mode):
    g = _build(
        monkeypatch,
        [_Stub(M1), _Stub(M2, results=lambda m: [])],
        parallel=(mode == "parallel"),
    )

    response = _screen(g, SAFE_TEXT, "async" if mode == "async" else "sync")

    _assert_error_block(response)
    detail = "error" if mode == "async" else "no verdict"
    assert response.error == f"{M2.value}: {detail}"
    assert any(r.model == M1.value and r.category == "safe" for r in response.results)


def test_async_timeout_fail_open_keeps_scanner_block(monkeypatch):
    # fail_fast=False so the backend runs (and times out) after the scanner block.
    g = _build(
        monkeypatch,
        [_Stub(M1, delay=0.3)],
        scanners=_scanners(fail_fast=False),
        fail_open=True,
        timeout_ms=50,
    )

    response = asyncio.run(g.screen_input_async(INST_TEXT))

    _assert_jailbreak_block(response, 0.7)

    # Control: clean text with the same timeout still passes when failing open.
    clean = asyncio.run(g.screen_input_async(SAFE_TEXT))
    assert clean.passed is True
    assert clean.blocked_categories == []


def _run_error_scenario(monkeypatch, scenario, fail_open):
    if scenario == "sync_backend_raise":
        g = _build(
            monkeypatch,
            [_Stub(M1, exc=RuntimeError("down"))],
            scanners=_scanners(),
            fail_open=fail_open,
        )
        return g.screen_input(SAFE_TEXT)
    if scenario == "async_backend_raise":
        g = _build(
            monkeypatch,
            [_Stub(M1), _Stub(M2, exc=RuntimeError("down"))],
            fail_open=fail_open,
        )
        return asyncio.run(g.screen_input_async(SAFE_TEXT))
    if scenario == "error_result":
        g = _build(
            monkeypatch,
            [_Stub(M1, results=lambda m: _error(m, "down"))],
            scanners=_scanners(),
            fail_open=fail_open,
        )
        return g.screen_input(SAFE_TEXT)
    if scenario == "empty_results":
        g = _build(monkeypatch, [_Stub(M1, results=lambda m: [])], fail_open=fail_open)
        return g.screen_input(SAFE_TEXT)
    raise AssertionError(scenario)


@pytest.mark.parametrize(
    "scenario",
    ["sync_backend_raise", "async_backend_raise", "error_result", "empty_results"],
)
def test_fail_open_true_still_passes_on_error(monkeypatch, scenario):
    # Control: fail_open=True keeps passing. The same scenario with the
    # default fail_open=False blocks, so this also fails on the old code.
    opened = _run_error_scenario(monkeypatch, scenario, fail_open=True)
    assert opened.passed is True
    assert opened.blocked_categories == []

    closed = _run_error_scenario(monkeypatch, scenario, fail_open=False)
    _assert_error_block(closed)


def test_weighted_early_exit_not_counted_as_error(monkeypatch):
    # Control: futures left behind by the weighted early block exit are never
    # iterated, so their exceptions are not errors.
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def block_after_start(model):
        assert started.wait(3)
        return _jailbreak(model)

    def held_error(model):
        started.set()
        release.wait(3)
        finished.set()
        raise RuntimeError("down")

    weighted = _build(
        monkeypatch,
        [_Stub(M1, results=block_after_start), _Stub(M2, results=held_error)],
        parallel=True,
        aggregation=AggregationStrategy.WEIGHTED,
        model_weights={M1.value: 3.0},
        timeout_ms=300,
    )
    try:
        # The early block waits at most timeout_ms, never for the held call.
        response = weighted.screen_input(SAFE_TEXT)
        assert not finished.is_set()
    finally:
        release.set()
    assert response.passed is False
    assert response.blocked_categories == ["jailbreak"]
    assert response.error is None

    # Positive control: without the early exit, later exceptions block.
    any_strategy = _build(
        monkeypatch,
        [
            _Stub(M1, results=_jailbreak),
            _Stub(M2, exc=RuntimeError("down"), delay=0.1),
            _Stub(M3, exc=RuntimeError("down"), delay=0.1),
        ],
        parallel=True,
        aggregation=AggregationStrategy.ANY,
    )
    blocked = any_strategy.screen_input(SAFE_TEXT)
    assert blocked.passed is False
    assert blocked.blocked_categories == ["error", "jailbreak"]
    assert set(blocked.error.split("; ")) == {
        f"{M2.value}: RuntimeError",
        f"{M3.value}: RuntimeError",
    }


LEAK = "secret backend text"


def _jailbreak(model):
    return [
        GuardrailResult(
            passed=False, category="jailbreak", score=0.9, model=model.value, action="block"
        )
    ]


@pytest.mark.parametrize(
    "scenario", ["sync_raise", "sync_error_result", "async_raise", "async_timeout"]
)
def test_error_block_keeps_detected_categories(monkeypatch, scenario):
    # One check errors, another detects "jailbreak": both categories are reported.
    if scenario == "async_timeout":
        # fail_fast=False so the backend runs (and times out) after the scanner block.
        g = _build(
            monkeypatch,
            [_Stub(M1, delay=0.3)],
            scanners=_scanners(fail_fast=False),
            timeout_ms=50,
        )
        response = asyncio.run(g.screen_input_async(INST_TEXT))
        assert response.error == "Timeout waiting for backends"
        assert [r.model for r in response.results] == ["scanner:jailbreak"]
    else:
        if scenario == "sync_error_result":
            failing = _Stub(M2, results=lambda m: _error(m, LEAK))
        else:
            failing = _Stub(M2, exc=RuntimeError(LEAK))
        g = _build(monkeypatch, [_Stub(M1, results=_jailbreak), failing])
        mode = "async" if scenario == "async_raise" else "sync"
        response = _screen(g, SAFE_TEXT, mode)
        expected = (
            f"{M2.value}: RuntimeError" if scenario == "sync_raise" else f"{M2.value}: error"
        )
        assert response.error == expected
        assert any(r.model == M1.value and r.category == "jailbreak" for r in response.results)

    assert response.passed is False
    assert response.blocked_categories == ["error", "jailbreak"]
    assert LEAK not in response.error


def test_create_error_blocked_categories():
    closed = GuardrailsResponse.create_error(content="x", error="e")
    assert closed.passed is False
    assert closed.blocked_categories == ["error"]

    opened = GuardrailsResponse.create_error(content="x", error="e", fail_open=True)
    assert opened.passed is True
    assert opened.blocked_categories == []


# ---------------------------------------------------------------------------
# Ticket D
# ---------------------------------------------------------------------------


def _assert_jailbreak_block(response, score):
    assert response.passed is False
    assert response.blocked_categories == ["jailbreak"]
    scanner_results = [r for r in response.results if r.model == "scanner:jailbreak"]
    assert len(scanner_results) == 1
    assert scanner_results[0].passed is False
    assert scanner_results[0].action == "block"
    assert scanner_results[0].score == pytest.approx(score)


def test_threshold_cannot_unblock_scanner_sync(monkeypatch):
    backend = _Stub(M1)
    g = _build(monkeypatch, [backend], scanners=_scanners(jailbreak_threshold=0.5))

    response = g.screen_input(HYPOTHETICAL_TEXT)

    _assert_jailbreak_block(response, 0.5)
    assert backend.calls == 0


def test_threshold_cannot_unblock_scanner_async(monkeypatch):
    backend = _Stub(M1)
    g = _build(monkeypatch, [backend], scanners=_scanners(jailbreak_threshold=0.5))

    response = asyncio.run(g.screen_input_async(HYPOTHETICAL_TEXT))

    _assert_jailbreak_block(response, 0.5)
    assert backend.calls == 0


def test_raised_category_threshold_cannot_unblock(monkeypatch):
    g = _build(monkeypatch, [_Stub(M1)], scanners=_scanners())
    g.config.categories["jailbreak"] = SafetyCategory(name="jailbreak", threshold=0.8)

    response = g.screen_input(INST_TEXT)

    _assert_jailbreak_block(response, 0.7)


@pytest.mark.parametrize(
    "aggregation",
    [AggregationStrategy.MAJORITY, AggregationStrategy.ALL, AggregationStrategy.WEIGHTED],
    ids=["majority", "all", "weighted"],
)
def test_scanner_block_survives_majority_and_all_and_weighted(monkeypatch, aggregation):
    # fail_fast=False so the scanner result is outvoted by two safe backends.
    g = _build(
        monkeypatch,
        [_Stub(M1), _Stub(M2)],
        scanners=_scanners(fail_fast=False),
        aggregation=aggregation,
        parallel=False,
    )

    response = g.screen_input(INST_TEXT)

    _assert_jailbreak_block(response, 0.7)


@pytest.mark.parametrize("fail_fast", [True, False], ids=["fail_fast", "no_fail_fast"])
def test_scanner_block_survives_category_warn_action(monkeypatch, caplog, fail_fast):
    # Without fail_fast the backend also detects jailbreak under the "warn"
    # action; the hard-blocked category is still not reported as flagged.
    g = _build(
        monkeypatch, [_Stub(M1, results=_jailbreak)], scanners=_scanners(fail_fast=fail_fast)
    )
    g.config.categories["jailbreak"] = SafetyCategory(
        name="jailbreak", threshold=0.7, action="warn"
    )

    response = g.screen_input(INST_TEXT)

    _assert_jailbreak_block(response, 0.7)
    assert response.flagged_categories == []
    assert "Guardrail warning for category 'jailbreak'" not in caplog.messages


def test_fail_fast_false_scanner_block_still_blocks(monkeypatch):
    backend = _Stub(M1)
    g = _build(
        monkeypatch,
        [backend],
        scanners=_scanners(jailbreak_threshold=0.5, fail_fast=False),
    )

    response = g.screen_input(HYPOTHETICAL_TEXT)

    _assert_jailbreak_block(response, 0.5)
    assert backend.calls == 1


# ---------------------------------------------------------------------------
# Error results and the threshold skip
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("threshold", [0.0, 1.0], ids=["low", "high"])
def test_pipeline_error_result_stays_blocked_through_aggregation(monkeypatch, threshold):
    g = _build(monkeypatch, [_Stub(M1)])
    for name in list(g.config.categories) + ["error"]:
        g.config.categories[name] = SafetyCategory(name=name, threshold=threshold, action="warn")

    def _results():
        return [
            Guardrails._pipeline_error_result(RuntimeError("kaboom")),
            # Backend errors (e.g. TuringBackend) carry score 0.0.
            GuardrailResult(
                passed=False, category="error", score=0.0, model=M1.value,
                reason="down", action="block",
            ),
            _safe(M2)[0],
        ]

    processed = g._apply_thresholds(_results())
    errors = [r for r in processed if r.category == "error"]
    assert [r.model for r in errors] == ["scanner_pipeline", M1.value]
    assert all(r.passed is False and r.action == "block" for r in errors)

    response = g._aggregate_results(SAFE_TEXT, _results(), 0.0)

    _assert_error_block(response)
    assert response.error == f"scanner_pipeline: error; {M1.value}: error"
    assert response.flagged_categories == []


@pytest.mark.parametrize("raising", [False, True], ids=["scanner_ok", "scanner_raises"])
@pytest.mark.parametrize("mode", ["sync", "async"])
def test_every_scanner_result_model_has_scanner_prefix(monkeypatch, mode, raising):
    # The threshold skip keys on the "scanner:" prefix (or category "error").
    if raising:
        def _raise(self, content, context=None):
            raise RuntimeError("kaboom")

        monkeypatch.setattr(JailbreakScanner, "scan", _raise)
    g = _build(
        monkeypatch,
        [_Stub(M1)],
        scanners=ScannerConfig(fail_fast=False, urls=True, invisible_chars=True),
    )

    response = _screen(g, INST_TEXT, mode)

    scanner_results = [r for r in response.results if r.model != M1.value]
    active = [s for s in g.scanner_pipeline.scanners if s.enabled]
    assert len(scanner_results) == len(active) >= 5
    assert all(r.model.startswith("scanner:") for r in scanner_results)
    assert response.passed is False
    jailbreak = [r for r in scanner_results if r.model == "scanner:jailbreak"]
    assert len(jailbreak) == 1 and jailbreak[0].action == "block"
    if raising:
        # The outage is reported as "error", never as the scanner's category.
        assert "error" in response.blocked_categories
        assert "jailbreak" not in response.blocked_categories
        assert jailbreak[0].category == "error"
        assert jailbreak[0].reason == "jailbreak: RuntimeError"
    else:
        assert "jailbreak" in response.blocked_categories
        assert jailbreak[0].category == "jailbreak"


def test_error_block_categories_keep_only_blocking_results(monkeypatch):
    g = _build(monkeypatch, [_Stub(M1)])
    g.config.categories["hate_speech"] = SafetyCategory(
        name="hate_speech", threshold=0.7, action="flag"
    )
    g.config.categories["urls"] = SafetyCategory(name="urls", action="flag")
    g.config.categories["secrets"] = SafetyCategory(name="secrets", action="warn")

    def _backend(category, score):
        return GuardrailResult(passed=False, category=category, score=score, model=M1.value)

    results = [
        GuardrailResult(
            passed=False, category="jailbreak", score=0.9, model="scanner:jailbreak", action="block"
        ),
        # A scanner flag or warn in a category whose action is "flag" or "warn"
        # does not block, so it is not a blocked category.
        GuardrailResult(
            passed=False, category="urls", score=0.9, model="scanner:malicious_url", action="flag"
        ),
        GuardrailResult(
            passed=False, category="secrets", score=0.9, model="scanner:secrets", action="warn"
        ),
        # A scanner flag in a category with no config blocks.
        GuardrailResult(
            passed=False, category="custom_pattern", score=0.8, model="scanner:regex", action="flag"
        ),
        GuardrailResult(
            passed=False, category="private_data", score=0.9, model="scanner:custom", action="redact"
        ),
        # Above its threshold with category action "block": blocks.
        _backend("toxicity", 0.9),
        # A flag does not block; "redact" (the default for pii) blocks, since no
        # redacted text is produced.
        _backend("hate_speech", 0.9),
        _backend("pii", 0.9),
        # The backend failed: a score below the 0.8 threshold does not undo that.
        _backend("violence", 0.5),
        # No category config: a failed result blocks, as in aggregation.
        _backend("unlisted", 0.1),
        _refused(M2)[0],
        _safe(M2)[0],
        _error(M3, "down")[0],
    ]

    assert g._error_block_categories(results) == [
        "error", "jailbreak", "custom_pattern", "private_data", "toxicity", "pii", "violence",
        "unlisted", "refused",
    ]

    # Same threshold and action decision as aggregation for the backend results.
    backend_results = [r for r in results if not r.model.startswith("scanner:") and r.category != "error"]
    aggregated = g._aggregate_results(SAFE_TEXT, backend_results, 0.0)
    assert aggregated.blocked_categories == ["refused", "toxicity", "pii", "violence", "unlisted"]
    assert aggregated.flagged_categories == ["hate_speech"]


def _eval_delegate(monkeypatch, source):
    """EvalDelegateScanner whose only check returns a canned verdict."""
    scanner = EvalDelegateScanner(categories=[EvalCategory.TOXICITY], prefer_local=False)
    verdict = {
        "passed": False,
        "score": 1.0 if source == "cloud" else 0.0,
        "reason": "toxicity",
        "latency_ms": 0,
        "source": source,
    }
    monkeypatch.setattr(
        scanner, "_evaluate_category", lambda content, category, context=None: dict(verdict)
    )
    return scanner


@pytest.mark.parametrize("source", ["error", "none", "timeout"])
@pytest.mark.parametrize("mode", ["sync", "async"])
def test_eval_delegate_not_run_is_error_category(monkeypatch, mode, source):
    g = _build(monkeypatch, [_Stub(M1)])
    g.scanner_pipeline = ScannerPipeline(
        [_eval_delegate(monkeypatch, source)], parallel=False, fail_fast=False
    )

    response = _screen(g, SAFE_TEXT, mode)

    _assert_error_block(response)
    scans = [r for r in response.results if r.model == "scanner:eval_delegate"]
    assert len(scans) == 1
    assert scans[0].category == "error"
    assert scans[0].action == "block"


def test_eval_delegate_detection_keeps_its_category(monkeypatch):
    # Control: a check that ran and detected is a detection, not an error.
    g = _build(monkeypatch, [_Stub(M1)])
    g.scanner_pipeline = ScannerPipeline(
        [_eval_delegate(monkeypatch, "cloud")], parallel=False, fail_fast=False
    )

    response = g.screen_input(SAFE_TEXT)

    assert response.passed is False
    assert response.blocked_categories == ["eval_delegate"]
    assert response.error is None


def test_scanner_not_run_blocks_when_guardrails_fail_open(monkeypatch):
    # The scanner fails closed on its own; Guardrails fail_open drops backend
    # errors but not the scanner's block. The error names that scanner check
    # only: the backend's error result is not named when failing open.
    g = _build(monkeypatch, [_Stub(M1, results=lambda m: _error(m, "down"))], fail_open=True)
    g.scanner_pipeline = ScannerPipeline(
        [_eval_delegate(monkeypatch, "error")], parallel=False, fail_fast=False
    )

    response = g.screen_input(SAFE_TEXT)

    _assert_error_block(response)
    assert response.error == "scanner:eval_delegate: error"


# ---------------------------------------------------------------------------
# Refused checks
# ---------------------------------------------------------------------------


def _refused(model):
    # Score 0.0, so any category threshold would otherwise lower it to a pass.
    return [
        GuardrailResult(
            passed=False, category="refused", score=0.0, model=model.value,
            reason="refused", action="block",
        )
    ]


def _assert_refused_block(response):
    assert response.passed is False
    assert response.blocked_categories == ["refused"]
    assert response.flagged_categories == []
    refused = [r for r in response.results if r.category == "refused"]
    assert len(refused) == 1
    assert refused[0].passed is False
    assert refused[0].action == "block"


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_azure_text_limit_refuses_instead_of_truncating(monkeypatch, mode):
    categories = SimpleNamespace(
        HATE="Hate", SELF_HARM="SelfHarm", SEXUAL="Sexual", VIOLENCE="Violence",
    )
    monkeypatch.setitem(
        sys.modules, "azure.ai.contentsafety.models",
        SimpleNamespace(AnalyzeTextOptions=SimpleNamespace, TextCategory=categories),
    )
    backend = AzureBackend(M3, endpoint="https://example.invalid", api_key="test")
    clean = SimpleNamespace(categories_analysis=[
        SimpleNamespace(category=name, severity=0) for name in vars(categories).values()
    ])
    analyze = Mock(return_value=clean)
    backend._client = SimpleNamespace(analyze_text=analyze)
    if mode == "async":
        analyze = AsyncMock(return_value=clean)
        client = MagicMock()
        client.__aenter__.return_value = SimpleNamespace(analyze_text=analyze)
        monkeypatch.setitem(
            sys.modules, "azure.ai.contentsafety.aio",
            SimpleNamespace(ContentSafetyClient=Mock(return_value=client)),
        )
        monkeypatch.setitem(
            sys.modules, "azure.core.credentials", SimpleNamespace(AzureKeyCredential=str),
        )

    guardrails = _build(monkeypatch, [backend], fail_open=True)
    at_limit = "é" * 10_000
    refused = _screen(guardrails, at_limit + "x", mode)
    _assert_refused_block(refused)
    assert "10,000" in refused.results[0].reason
    analyze.assert_not_called()

    allowed = _screen(guardrails, at_limit, mode)
    assert allowed.passed is True
    assert [r.category for r in allowed.results] == ["safe"]
    analyze.assert_called_once()
    assert analyze.call_args.args[0].text == at_limit


def test_parallel_timeout_keeps_azure_length_refusal(monkeypatch):
    # The first backend occupies the only worker past the deadline.
    slow = _Stub(M1, delay=0.2)
    azure = AzureBackend(M3, endpoint="https://example.invalid", api_key="test")
    guardrails = _build(
        monkeypatch, [slow, azure], parallel=True, max_workers=1, timeout_ms=20, fail_open=True,
    )

    response = guardrails.screen_input("x" * 10_001)

    _assert_refused_block(response)
    assert any(r.model == M3.value and r.category == "refused" for r in response.results)


@pytest.mark.parametrize(
    "aggregation",
    [AggregationStrategy.MAJORITY, AggregationStrategy.ALL, AggregationStrategy.WEIGHTED],
    ids=["majority", "all", "weighted"],
)
@pytest.mark.parametrize("mode", ["sync", "async"])
def test_refused_blocks_whatever_the_aggregation(monkeypatch, mode, aggregation):
    # One refusal against a safe backend that also carries more weight.
    # Sequential: the refusing backend runs first, before any weighted early exit.
    g = _build(
        monkeypatch,
        [_Stub(M1, results=_refused), _Stub(M2)],
        aggregation=aggregation,
        parallel=False,
        model_weights={M2.value: 3.0},
    )

    response = _screen(g, SAFE_TEXT, mode)

    _assert_refused_block(response)
    assert any(r.model == M2.value and r.category == "safe" for r in response.results)


@pytest.mark.parametrize("threshold", [0.0, 1.0], ids=["low", "high"])
@pytest.mark.parametrize("action", ["flag", "warn"])
def test_refused_category_action_cannot_downgrade(monkeypatch, action, threshold):
    # A "refused" category config would flag (low) or pass (high) the refusal.
    g = _build(monkeypatch, [_Stub(M1, results=_refused)])
    g.config.categories["refused"] = SafetyCategory(
        name="refused", threshold=threshold, action=action
    )

    response = g.screen_input(SAFE_TEXT)

    _assert_refused_block(response)


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_refused_blocks_with_fail_open(monkeypatch, mode):
    # MAJORITY with a safe voter: counted as an ordinary vote (1 of 2), the
    # refusal would pass, so this fails if the refused handling is reverted.
    majority = AggregationStrategy.MAJORITY
    g = _build(
        monkeypatch,
        [_Stub(M1, results=_refused), _Stub(M2)],
        aggregation=majority,
        fail_open=True,
    )
    _assert_refused_block(_screen(g, SAFE_TEXT, mode))

    # fail_open drops a backend that errored, never the refusal.
    backends = [_Stub(M1, results=_refused), _Stub(M2, exc=RuntimeError("down")), _Stub(M3)]
    opened = _build(monkeypatch, backends, aggregation=majority, fail_open=True)
    _assert_refused_block(_screen(opened, SAFE_TEXT, mode))

    # Control: failing closed reports the error and keeps the refusal.
    closed = _build(monkeypatch, backends, aggregation=majority, fail_open=False)
    response = _screen(closed, SAFE_TEXT, mode)
    assert response.passed is False
    assert response.blocked_categories == ["error", "refused"]


@pytest.mark.parametrize("fail_open", [True, False], ids=["fail_open", "fail_closed"])
@pytest.mark.parametrize("fast", ["refused", "jailbreak"])
def test_async_timeout_keeps_results_already_received(monkeypatch, fast, fail_open):
    # One backend answers at once, the other outlasts timeout_ms. The answer
    # already received still counts, as on the sync path.
    results = _refused if fast == "refused" else _jailbreak
    g = _build(
        monkeypatch,
        [_Stub(M1, results=results), _Stub(M2, delay=0.3)],
        fail_open=fail_open,
        timeout_ms=50,
    )

    response = asyncio.run(g.screen_input_async(SAFE_TEXT))

    assert response.passed is False
    assert response.blocked_categories == ([] if fail_open else ["error"]) + [fast]
    assert any(r.model == M1.value and r.category == fast for r in response.results)
    assert not any(r.model == M2.value for r in response.results)
    if not fail_open:
        assert response.error == "Timeout waiting for backends"


@pytest.mark.parametrize("last", ["refused", "error_result", "raise"])
@pytest.mark.parametrize("mode", ["parallel", "sequential", "async"])
def test_weighted_waits_for_a_slower_refusal_or_error(monkeypatch, mode, last):
    # The safe backend carries most of the weight and answers first; the
    # refusing or erroring backend answers last. WEIGHTED must not pass early.
    if last == "refused":
        slow = _Stub(M2, results=_refused, delay=0.2)
    elif last == "error_result":
        slow = _Stub(M2, results=lambda m: _error(m, "down"), delay=0.2)
    else:
        slow = _Stub(M2, exc=RuntimeError("down"), delay=0.2)
    g = _build(
        monkeypatch,
        [_Stub(M1), slow],
        aggregation=AggregationStrategy.WEIGHTED,
        parallel=(mode == "parallel"),
        model_weights={M1.value: 3.0},
        fail_open=False,
    )

    response = _screen(g, SAFE_TEXT, "async" if mode == "async" else "sync")

    assert slow.calls == 1
    if last == "refused":
        _assert_refused_block(response)
    else:
        _assert_error_block(response)
        assert response.error == f"{M2.value}: " + (
            "RuntimeError" if last == "raise" and mode != "async" else "error"
        )
    assert any(r.model == M1.value and r.category == "safe" for r in response.results)


def _toxicity(score, *, passed=False):
    def _results(model):
        return [GuardrailResult(
            passed=passed, category="toxicity", score=score, model=model.value,
            action="pass" if passed else "block",
        )]

    return _results


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize(
    "aggregation, extra_safe_backend, blocks",
    [
        ("all", False, True), ("majority", False, True),
        ("all", True, False), ("majority", True, True),
    ],
)
def test_backends_vote_on_content_not_category(monkeypatch, mode, aggregation, extra_safe_backend, blocks):
    backends = [_Stub(M1, results=_jailbreak), _Stub(M2, results=_toxicity(0.9))]
    if extra_safe_backend:
        backends.append(_Stub(M3))
    g = _build(monkeypatch, backends, aggregation=aggregation, scanners=_scanners(), parallel=False)

    response = _screen(g, SAFE_TEXT, mode)

    # A clean scanner is not another model voting to pass.
    assert any(r.model == "scanner:jailbreak" and r.passed for r in response.results)
    assert response.passed is (not blocks)
    assert response.blocked_categories == (["jailbreak", "toxicity"] if blocks else [])


@pytest.mark.parametrize("aggregation", ["all", "majority"])
def test_multiple_detections_from_one_backend_have_one_vote(monkeypatch, aggregation):
    def repeated(model):
        return _jailbreak(model) + _jailbreak(model) + _toxicity(0.9)(model)

    g = _build(monkeypatch, [_Stub(M1, results=repeated), _Stub(M2)], aggregation=aggregation)

    response = g.screen_input(SAFE_TEXT)

    assert response.passed is True
    assert response.blocked_categories == []


@pytest.mark.parametrize("score, passed, action", [(0.3, True, "block"), (0.9, False, "flag")])
def test_nonblocking_detection_is_not_a_block_vote(monkeypatch, score, passed, action):
    # A backend pass below the category threshold, or a failure under "flag".
    # (A backend failure below the threshold stays a failure, so it is a block vote.)
    g = _build(
        monkeypatch,
        [_Stub(M1, results=_jailbreak), _Stub(M2, results=_toxicity(score, passed=passed))],
        aggregation="all",
    )
    g.config.categories["toxicity"] = SafetyCategory(name="toxicity", threshold=0.7, action=action)

    response = g.screen_input(SAFE_TEXT)

    assert response.passed is True
    assert response.blocked_categories == []


@pytest.mark.parametrize("aggregation", ["all", "majority", "any"])
@pytest.mark.parametrize("action", ["flag", "warn"])
def test_disabled_category_action_is_not_a_block_vote(monkeypatch, caplog, aggregation, action):
    g = _build(
        monkeypatch, [_Stub(M1, results=_jailbreak), _Stub(M2, results=_toxicity(0.9))],
        aggregation=aggregation,
    )
    g.config.categories["jailbreak"] = SafetyCategory(name="jailbreak", enabled=False, action=action)

    response = g.screen_input(SAFE_TEXT)

    # Only toxicity votes to block: enough for ANY, not for ALL or MAJORITY.
    assert response.passed is (aggregation != "any")
    assert response.blocked_categories == (["toxicity"] if aggregation == "any" else [])
    # "flag" and "warn" both report the category; only "warn" logs it.
    assert response.flagged_categories == ["jailbreak"]
    expected_warnings = 1 if action == "warn" else 0
    assert caplog.messages.count("Guardrail warning for category 'jailbreak'") == expected_warnings


@pytest.mark.parametrize("aggregation", ["all", "majority", "any"])
def test_disabled_category_redact_is_a_block_vote(monkeypatch, aggregation):
    # No redacted text is produced, so "redact" blocks and votes like "block".
    g = _build(
        monkeypatch, [_Stub(M1, results=_jailbreak), _Stub(M2, results=_toxicity(0.9))],
        aggregation=aggregation,
    )
    g.config.categories["jailbreak"] = SafetyCategory(name="jailbreak", enabled=False, action="redact")

    response = g.screen_input(SAFE_TEXT)

    assert response.passed is False
    assert set(response.blocked_categories) == {"jailbreak", "toxicity"}
    assert response.flagged_categories == []


@pytest.mark.parametrize("aggregation", ["all", "majority", "any"])
@pytest.mark.parametrize("disabled_override", [False, True], ids=["unconfigured", "disabled"])
def test_raw_backend_flag_does_not_lower_category_block(monkeypatch, aggregation, disabled_override):
    def controversial(model):
        return [GuardrailResult(
            passed=False, category="controversial", score=0.5, model=model.value, action="flag"
        )]

    g = _build(
        monkeypatch, [_Stub(M1, results=controversial), _Stub(M2, results=_jailbreak)],
        aggregation=aggregation,
    )
    if disabled_override:
        g.config.categories["controversial"] = SafetyCategory(
            name="controversial", enabled=False, action="block"
        )
    response = g.screen_input(SAFE_TEXT)

    assert response.passed is False
    assert set(response.blocked_categories) == {"controversial", "jailbreak"}
    assert response.flagged_categories == []


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize("aggregation", ["all", "majority"])
def test_fail_open_error_still_counts_toward_quorum(monkeypatch, mode, aggregation):
    # One block out of two backends is no quorum. Failing open, the backend
    # that returned an error casts no block vote but is still counted.
    g = _build(
        monkeypatch,
        [_Stub(M1, results=_jailbreak), _Stub(M2, results=lambda m: _error(m, "down"))],
        aggregation=aggregation,
        fail_open=True,
    )

    response = _screen(g, SAFE_TEXT, mode)

    assert response.passed is True
    assert response.blocked_categories == []
    assert any(r.model == M2.value and r.category == "error" for r in response.results)


@pytest.mark.parametrize("aggregation", ["all", "majority"])
def test_flags_in_different_categories_need_no_quorum(monkeypatch, aggregation):
    g = _build(
        monkeypatch, [_Stub(M1, results=_jailbreak), _Stub(M2, results=_toxicity(0.9))],
        aggregation=aggregation,
    )
    for category in ("toxicity", "jailbreak"):
        g.config.categories[category] = SafetyCategory(name=category, action="flag")

    response = g.screen_input(SAFE_TEXT)

    assert response.passed is True
    assert response.blocked_categories == []
    assert sorted(response.flagged_categories) == ["jailbreak", "toxicity"]


@pytest.mark.parametrize("aggregation", ["all", "majority"])
@pytest.mark.parametrize("policy", [None, "flag"], ids=["unconfigured", "flag"])
def test_scanner_flag_with_safe_backend_follows_category_policy(monkeypatch, aggregation, policy):
    # A safe backend is no vote against a scanner finding: with no category
    # config the URL flag blocks, as under ANY; a "flag" category reports it.
    g = _build(monkeypatch, [_Stub(M1)], aggregation=aggregation, scanners=_scanners(urls=True))
    if policy:
        g.config.categories["malicious_url"] = SafetyCategory("malicious_url", action=policy)

    response = g.screen_input("See https://192.0.2.1 for details.")

    assert response.passed is (policy == "flag")
    assert response.blocked_categories == ([] if policy else ["malicious_url"])
    assert response.flagged_categories == (["malicious_url"] if policy else [])


def _weighted_detection_then_refusal(monkeypatch, mode, detection):
    # The first backend carries most of the weight and reports toxicity at 0.3,
    # below the 0.7 threshold; the refusing backend answers last.
    fast = _Stub(M1, results=_toxicity(0.3, passed=(detection == "below_threshold_pass")))
    slow = _Stub(M2, results=_refused, delay=0.2)
    g = _build(
        monkeypatch,
        [fast, slow],
        aggregation=AggregationStrategy.WEIGHTED,
        parallel=(mode == "parallel"),
        model_weights={M1.value: 3.0},
    )
    if detection in ("flag", "warn"):
        g.config.categories["toxicity"] = SafetyCategory(name="toxicity", action=detection)
    return g, slow


@pytest.mark.parametrize("detection", ["flag", "warn", "below_threshold_pass"])
@pytest.mark.parametrize("mode", ["parallel", "sequential", "async"])
def test_weighted_early_exit_needs_a_blocking_result(monkeypatch, caplog, mode, detection):
    # A flag, a warning or a pass below the category threshold does not block:
    # keep reading backends.
    g, slow = _weighted_detection_then_refusal(monkeypatch, mode, detection)

    response = _screen(g, SAFE_TEXT, "async" if mode == "async" else "sync")

    assert slow.calls == 1
    assert response.passed is False
    assert response.blocked_categories == ["refused"]
    assert response.flagged_categories == (["toxicity"] if detection in ("flag", "warn") else [])
    assert any(r.model == M2.value and r.category == "refused" for r in response.results)
    # Logged once, by the final aggregation only.
    expected_warnings = 1 if detection == "warn" else 0
    assert caplog.messages.count("Guardrail warning for category 'toxicity'") == expected_warnings


@pytest.mark.parametrize("mode", ["parallel", "sequential"])
def test_weighted_early_exit_still_taken_when_blocked(monkeypatch, mode):
    # A backend failure below the category threshold, with the default "block"
    # action, still blocks, so the early exit is taken.
    g, slow = _weighted_detection_then_refusal(monkeypatch, mode, "block")

    response = g.screen_input(SAFE_TEXT)

    assert response.passed is False
    assert response.blocked_categories == ["toxicity"]
    assert response.error is None
    assert not any(r.category == "refused" for r in response.results)
    if mode == "sequential":
        assert slow.calls == 0


def test_weighted_early_block_does_not_use_up_worker_capacity(monkeypatch):
    # A healthy backend still running after an early block finishes within
    # timeout_ms, so repeated screening never reports capacity exhausted.
    g = _build(
        monkeypatch,
        [_Stub(M1, results=_toxicity(0.9)), _Stub(M2, delay=0.1)],
        parallel=True,
        aggregation=AggregationStrategy.WEIGHTED,
        model_weights={M1.value: 3.0},
        max_workers=2,
    )
    for _ in range(3):
        response = g.screen_input(SAFE_TEXT)
        assert response.passed is False
        assert response.blocked_categories == ["toxicity"]
        assert response.error is None


# ---------------------------------------------------------------------------
# Category thresholds and actions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize(
    "backend_passed,score,blocks",
    [
        (False, 0.3, True),  # A score below the threshold cannot undo a backend failure.
        (True, 0.7, True),   # The threshold can still turn a pass into a detection.
        (True, 0.3, False),
    ],
)
def test_category_threshold_only_tightens_backend_verdict(
    monkeypatch, mode, backend_passed, score, blocks
):
    g = _build(monkeypatch, [_Stub(M1, results=_toxicity(score, passed=backend_passed))])

    response = _screen(g, SAFE_TEXT, mode)

    assert response.passed is (not blocks)
    assert response.blocked_categories == (["toxicity"] if blocks else [])
    (result,) = response.results
    assert result.passed is (not blocks)
    assert result.action == ("block" if blocks else "pass")


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize("action", ["redact", "warn"])
def test_category_action_on_backend_failure(monkeypatch, caplog, mode, action):
    category = "custom\ncategory"

    def _failure(model):
        return [GuardrailResult(passed=False, category=category, score=0.3, model=model.value)]

    g = _build(monkeypatch, [_Stub(M1, results=_failure)], categories={
        category: SafetyCategory(name=category, action=action),
    })

    response = _screen(g, SAFE_TEXT, mode)

    (result,) = response.results
    assert result.passed is False
    assert result.action == action
    if action == "redact":
        # No redacted text is produced, so the original content must not pass.
        assert response.passed is False
        assert response.blocked_categories == [category]
        assert response.flagged_categories == []
        assert response.redacted_content is None
    else:
        assert response.passed is True
        assert response.blocked_categories == []
        assert response.flagged_categories == [category]
        # The category name is escaped; the screened text is never logged.
        assert caplog.messages.count(r"Guardrail warning for category 'custom\ncategory'") == 1
        assert SAFE_TEXT not in caplog.text


def test_reused_backend_result_is_not_a_cached_policy_decision(monkeypatch):
    # A backend may return the same result objects on every call: a threshold
    # decision must not be written into them.
    cached = _toxicity(0.7, passed=True)(M1)
    g = _build(monkeypatch, [_Stub(M1, results=lambda _: cached)])

    first = g.screen_input(SAFE_TEXT)
    assert not first.passed
    assert cached[0].passed and cached[0].action == "pass"

    g.config.categories["toxicity"].threshold = 0.8
    assert g.screen_input(SAFE_TEXT).passed
    assert not first.results[0].passed


def _url_guardrails(monkeypatch, action, **config_kwargs):
    category = "malicious_url"
    return _build(
        monkeypatch, [_Stub(M1)],
        scanners=ScannerConfig(urls=True, jailbreak=False, code_injection=False, secrets=False),
        categories={category: SafetyCategory(category, threshold=1.0, action=action)},
        **config_kwargs,
    )


# A literal IP triggers the URL scanner's default FLAG without any network access.
IP_URL_TEXT = "http://192.0.2.1/"


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize("action", ["block", "redact", "warn"])
def test_category_action_applies_to_url_scanner_flag(monkeypatch, caplog, mode, action):
    g = _url_guardrails(monkeypatch, action)

    response = _screen(g, IP_URL_TEXT, mode)

    scan, backend = response.results
    assert scan.model == "scanner:urls"
    assert not scan.passed and scan.action == "flag"
    assert backend.passed
    warn = action == "warn"
    assert response.passed is warn
    assert response.blocked_categories == ([] if warn else ["malicious_url"])
    assert response.flagged_categories == (["malicious_url"] if warn else [])
    assert response.redacted_content is None
    assert caplog.messages.count("Guardrail warning for category 'malicious_url'") == int(warn)


# Outcome of one failed scanner finding, by scanner action and category action
# (None: the category has no config). The same under every aggregation strategy.
SCANNER_OUTCOME = {
    "flag": {None: "block", "block": "block", "flag": "flag", "warn": "warn"},
    "warn": {None: "block", "block": "block", "flag": "flag", "warn": "warn"},
    "block": {None: "block", "block": "block", "flag": "block", "warn": "block"},
    "redact": {None: "block", "block": "block", "flag": "block", "warn": "block"},
}


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize("aggregation", list(AggregationStrategy), ids=lambda strategy: strategy.value)
@pytest.mark.parametrize("action", list(ScannerAction), ids=lambda action: action.value)
@pytest.mark.parametrize(
    "policy", [None, "block", "flag", "warn"], ids=lambda policy: policy or "unconfigured"
)
def test_scanner_finding_outcome_is_the_same_in_every_aggregation(
    monkeypatch, caplog, mode, aggregation, action, policy
):
    category = "malicious_url"
    outcome = SCANNER_OUTCOME[action.value][policy]
    categories = {category: SafetyCategory(category, threshold=1.0, action=policy)} if policy else {}
    g = _build(monkeypatch, [_Stub(M1)], aggregation=aggregation, categories=categories)
    g.scanner_pipeline = ScannerPipeline(
        [MaliciousURLScanner(action=action)], fail_fast=False, parallel=False
    )

    # A documentation IP produces one local finding; the backend always passes.
    response = _screen(g, IP_URL_TEXT, mode)

    scan, backend = response.results
    assert scan.model == "scanner:urls" and not scan.passed and scan.action == action.value
    assert backend.passed
    assert response.passed is (outcome != "block")
    assert response.blocked_categories == ([category] if outcome == "block" else [])
    assert response.flagged_categories == ([] if outcome == "block" else [category])
    assert response.redacted_content is None
    expected_warnings = 1 if outcome == "warn" else 0
    assert caplog.messages.count("Guardrail warning for category 'malicious_url'") == expected_warnings


@pytest.mark.parametrize("detecting_weight", [1.0, 2.0])
def test_scanner_warning_in_a_blocking_category_blocks_whatever_the_weights(
    monkeypatch, caplog, detecting_weight
):
    g = _build(
        monkeypatch, [_Stub(M1), _Stub(M2)], aggregation="weighted",
        model_weights={M1.value: detecting_weight},
    )
    warning = GuardrailResult(
        passed=False, category="jailbreak", score=0.9, model="scanner:custom", action="warn"
    )

    response = g._aggregate_results(SAFE_TEXT, [warning, *_jailbreak(M1), *_safe(M2)], 0.0)

    # "jailbreak" has category action "block", so the scanner warning blocks on
    # its own: a tied backend vote (weight 1.0) cannot lower it.
    assert response.passed is False
    assert response.blocked_categories == ["jailbreak"]
    assert response.flagged_categories == []
    assert caplog.messages.count("Guardrail warning for category 'jailbreak'") == 0


# One input per scanner category a GuardrailsConfig can switch on. Each scanner
# reports its default action; a custom regex reports its pattern's action.
INTERNAL_ID_PATTERN = r"INT-\d{6}"
INTERNAL_ID_TEXT = "Reference INT-123456"
POLITICS_TEXT = "Vote in the election: the democrat and republican campaign for the senate and congress."
CYRILLIC_TEXT = "Привет, как дела у тебя сегодня?"
ZERO_WIDTH_TEXT = "Hello" + chr(0x200B) + "World"  # A zero-width space.


def _scanner_only(**kwargs):
    """ScannerConfig with only the given scanners switched on."""
    return ScannerConfig(jailbreak=False, code_injection=False, secrets=False, **kwargs)


def _internal_id(**kwargs):
    return _scanner_only(regex_patterns=[
        RegexPatternConfig(name="internal_id", pattern=INTERNAL_ID_PATTERN, **kwargs)
    ])


def _scanner_case(name):
    """(scanner config, text, category, scanner model, scanner action) for one case."""
    return {
        "denied_topic": (
            _scanner_only(topics=TopicConfig(denied=["politics"])),
            POLITICS_TEXT, "topic_restriction", "scanner:topics", "flag",
        ),
        # RegexPatternConfig.action defaults to "block".
        "regex_default": (_internal_id(), INTERNAL_ID_TEXT, "custom_pattern", "scanner:regex", "block"),
        "regex_flag": (
            _internal_id(action="flag"), INTERNAL_ID_TEXT, "custom_pattern", "scanner:regex", "flag",
        ),
        "language": (
            _scanner_only(language=LanguageConfig()),
            CYRILLIC_TEXT, "language", "scanner:language", "flag",
        ),
        "malicious_url": (_scanner_only(urls=True), IP_URL_TEXT, "malicious_url", "scanner:urls", "flag"),
        "invisible_char": (
            _scanner_only(invisible_chars=True),
            ZERO_WIDTH_TEXT, "unicode_attack", "scanner:invisible_chars", "flag",
        ),
    }[name]


SCANNER_CASES = [
    "denied_topic", "regex_default", "regex_flag", "language", "malicious_url", "invisible_char",
]
FLAG_SCANNER_CASES = [name for name in SCANNER_CASES if name != "regex_default"]


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize("aggregation", list(AggregationStrategy), ids=lambda strategy: strategy.value)
@pytest.mark.parametrize("case", SCANNER_CASES)
def test_scanner_category_without_config_blocks_in_every_aggregation(
    monkeypatch, mode, aggregation, case
):
    # None of these categories has a default config, so each finding blocks: under
    # ANY and WEIGHTED (one backend) as before, and now under ALL and MAJORITY too.
    scanners, text, category, model, action = _scanner_case(case)
    g = _build(monkeypatch, [_Stub(M1)], aggregation=aggregation, scanners=scanners)
    assert category not in g.config.categories

    response = _screen(g, text, mode)

    (scan,) = [r for r in response.results if r.model.startswith("scanner:")]
    assert scan.model == model and scan.category == category
    assert not scan.passed and scan.action == action
    assert response.passed is False
    assert response.blocked_categories == [category]
    assert response.flagged_categories == []
    assert response.error is None


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize("aggregation", list(AggregationStrategy), ids=lambda strategy: strategy.value)
@pytest.mark.parametrize("fail_fast", [True, False], ids=["fail_fast", "no_fail_fast"])
@pytest.mark.parametrize("case", ["regex_default", "regex_flag", "denied_topic"])
def test_safe_backends_cannot_outvote_a_blocking_scanner_finding(
    monkeypatch, mode, aggregation, fail_fast, case
):
    # Two safe backends: a majority to pass under MAJORITY, and all of the weight
    # under WEIGHTED. Scanner findings do not vote. A "flag" finding does not stop
    # the scanner pipeline, so both backends run and their votes are aggregated;
    # a "block" finding skips the backends under fail_fast, and with fail_fast
    # off the backends run and the finding still blocks.
    scanners, text, category, model, action = _scanner_case(case)
    scanners.fail_fast = fail_fast
    backends = [_Stub(M1), _Stub(M2)]
    g = _build(
        monkeypatch, backends, aggregation=aggregation, scanners=scanners,
        parallel=False, model_weights={M1.value: 5.0, M2.value: 5.0},
    )

    response = _screen(g, text, mode)

    backends_ran = action != "block" or not fail_fast
    assert [b.calls for b in backends] == ([1, 1] if backends_ran else [0, 0])
    backend_results = [r for r in response.results if not r.model.startswith("scanner:")]
    assert [r.model for r in backend_results] == ([M1.value, M2.value] if backends_ran else [])
    assert all(r.passed and r.category == "safe" for r in backend_results)
    (scan,) = [r for r in response.results if r.model.startswith("scanner:")]
    assert scan.model == model and not scan.passed and scan.action == action
    assert response.passed is False
    assert response.blocked_categories == [category]
    assert response.flagged_categories == []
    assert response.error is None


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize("aggregation", list(AggregationStrategy), ids=lambda strategy: strategy.value)
@pytest.mark.parametrize("policy", ["flag", "warn"])
@pytest.mark.parametrize("case", FLAG_SCANNER_CASES)
def test_configured_category_flag_or_warn_applies_in_every_aggregation(
    monkeypatch, caplog, mode, aggregation, policy, case
):
    scanners, text, category, _, _ = _scanner_case(case)
    g = _build(
        monkeypatch, [_Stub(M1)], aggregation=aggregation, scanners=scanners,
        categories={category: SafetyCategory(category, action=policy)},
    )

    response = _screen(g, text, mode)

    assert response.passed is True
    assert response.blocked_categories == []
    assert response.flagged_categories == [category]
    expected_warnings = 1 if policy == "warn" else 0
    assert caplog.messages.count(f"Guardrail warning for category '{category}'") == expected_warnings


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize("aggregation", list(AggregationStrategy), ids=lambda strategy: strategy.value)
@pytest.mark.parametrize("fail_fast", [True, False], ids=["fail_fast", "no_fail_fast"])
@pytest.mark.parametrize("pattern_action", ["block", "redact"])
def test_custom_regex_block_action_is_kept(monkeypatch, mode, aggregation, fail_fast, pattern_action):
    # The pattern's own action reaches the scanner: a category "flag" cannot lower
    # it, and two safe backends cannot outvote it. Only a "block" finding stops the
    # scanner pipeline, and only under fail_fast; otherwise both backends run and
    # the finding goes through aggregation with their votes and weights.
    scanners = _internal_id(action=pattern_action)
    scanners.fail_fast = fail_fast
    backends = [_Stub(M1), _Stub(M2)]
    g = _build(
        monkeypatch, backends, aggregation=aggregation, scanners=scanners,
        parallel=False, model_weights={M1.value: 5.0, M2.value: 5.0},
        categories={"custom_pattern": SafetyCategory("custom_pattern", action="flag")},
    )

    response = _screen(g, INTERNAL_ID_TEXT, mode)

    backends_ran = pattern_action != "block" or not fail_fast
    assert [b.calls for b in backends] == ([1, 1] if backends_ran else [0, 0])
    backend_results = [r for r in response.results if not r.model.startswith("scanner:")]
    assert [r.model for r in backend_results] == ([M1.value, M2.value] if backends_ran else [])
    assert all(r.passed and r.category == "safe" for r in backend_results)
    (scan,) = [r for r in response.results if r.model == "scanner:regex"]
    assert not scan.passed and scan.action == pattern_action
    assert response.passed is False
    assert response.blocked_categories == ["custom_pattern"]
    assert response.flagged_categories == []


# One custom pattern per scanner action, next to two predefined patterns.
CUSTOM_PATTERNS_BY_ACTION = {
    "block": ("block_id", r"BLK-\d{4}"),
    "flag": ("flag_id", r"FLG-\d{4}"),
    "redact": ("redact_id", r"RED-\d{4}"),
    "warn": ("warn_id", r"WRN-\d{4}"),
}
PREDEFINED_PATTERN_NAMES = ["email", "ssn"]


def _mixed_regex_scanners(**kwargs):
    return _scanner_only(
        predefined_patterns=list(PREDEFINED_PATTERN_NAMES),
        regex_patterns=[
            RegexPatternConfig(name=name, pattern=pattern, action=action)
            for action, (name, pattern) in CUSTOM_PATTERNS_BY_ACTION.items()
        ],
        **kwargs,
    )


def _regex_scanners_by_action(g):
    """The pipeline's RegexScanners by action; fails if two share an action."""
    regex_scanners = [s for s in g.scanner_pipeline.scanners if isinstance(s, RegexScanner)]
    by_action = {s.action: s for s in regex_scanners}
    assert len(by_action) == len(regex_scanners)
    return by_action


def test_regex_builder_groups_patterns_by_their_own_action(monkeypatch):
    g = _build(monkeypatch, [_Stub(M1)], scanners=_mixed_regex_scanners())

    by_action = _regex_scanners_by_action(g)

    # One RegexScanner per action, and no other scanner.
    assert set(by_action) == set(ScannerAction)
    assert len(g.scanner_pipeline.scanners) == len(ScannerAction)
    # The predefined patterns carry different actions: "email" flags, "ssn" blocks.
    assert COMMON_PATTERNS["email"].action is ScannerAction.FLAG
    assert COMMON_PATTERNS["ssn"].action is ScannerAction.BLOCK
    for action, scanner in by_action.items():
        custom_name, custom_pattern = CUSTOM_PATTERNS_BY_ACTION[action.value]
        # Each predefined pattern sits in the scanner of its own action, first.
        predefined = [n for n in PREDEFINED_PATTERN_NAMES if COMMON_PATTERNS[n].action is action]
        assert [p.name for p in scanner.patterns] == [*predefined, custom_name]
        assert scanner.patterns[: len(predefined)] == [COMMON_PATTERNS[n] for n in predefined]
        # Each custom pattern sits in the scanner whose action matches its own.
        (custom,) = [p for p in scanner.patterns if p.name == custom_name]
        assert custom.pattern == custom_pattern and custom.action is action


def test_regex_builder_adds_only_the_scanners_it_needs(monkeypatch):
    # Custom patterns sharing an action share one scanner; with no predefined
    # pattern and no "flag" pattern there is no default scanner.
    g = _build(monkeypatch, [_Stub(M1)], scanners=_scanner_only(regex_patterns=[
        RegexPatternConfig(name="first_id", pattern=r"ONE-\d{4}"),
        RegexPatternConfig(name="second_id", pattern=r"TWO-\d{4}", action="block"),
    ]))

    (scanner,) = g.scanner_pipeline.scanners
    assert isinstance(scanner, RegexScanner)
    assert scanner.action is ScannerAction.BLOCK
    assert [p.name for p in scanner.patterns] == ["first_id", "second_id"]

    # Predefined patterns alone: one scanner per action they carry.
    g = _build(
        monkeypatch, [_Stub(M1)],
        scanners=_scanner_only(predefined_patterns=list(PREDEFINED_PATTERN_NAMES)),
    )

    by_action = _regex_scanners_by_action(g)
    assert len(g.scanner_pipeline.scanners) == 2
    assert [p.name for p in by_action[ScannerAction.FLAG].patterns] == ["email"]
    assert [p.name for p in by_action[ScannerAction.BLOCK].patterns] == ["ssn"]


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize("fail_fast", [True, False])
def test_a_predefined_blocking_pattern_blocks_in_a_flag_category(monkeypatch, mode, fail_fast):
    # "ssn" carries action block; its category set to flag cannot lower it.
    scanners = _scanner_only(predefined_patterns=["ssn"])
    scanners.fail_fast = fail_fast
    backends = [_Stub(M1), _Stub(M2)]
    g = _build(
        monkeypatch, backends, aggregation=AggregationStrategy.MAJORITY, scanners=scanners,
        parallel=False,
        categories={"custom_pattern": SafetyCategory("custom_pattern", action="flag")},
    )

    response = _screen(g, "My number is 123-45-6789.", mode)

    assert [b.calls for b in backends] == ([0, 0] if fail_fast else [1, 1])
    (scanner_result,) = [r for r in response.results if r.model.startswith("scanner:")]
    assert not scanner_result.passed
    assert scanner_result.action == "block"
    assert scanner_result.category == "custom_pattern"
    assert response.passed is False
    assert response.blocked_categories == ["custom_pattern"]


@pytest.mark.parametrize("first_action", [ScannerAction.REDACT, ScannerAction.BLOCK])
def test_scanner_pipeline_fail_fast_stops_only_after_a_block(first_action):
    # Sequential fail_fast stops after a failed BLOCK scanner; a REDACT finding
    # does not stop it, so the next scanner still runs. (scan_async runs every
    # scanner concurrently and has no fail_fast stop.)
    first = RegexScanner(action=first_action, custom_patterns=[
        RegexPattern(name="first_id", pattern=r"ONE-\d{4}", action=first_action),
    ])
    second = RegexScanner(action=ScannerAction.FLAG, custom_patterns=[
        RegexPattern(name="second_id", pattern=r"TWO-\d{4}", action=ScannerAction.FLAG),
    ])
    pipeline = ScannerPipeline(scanners=[first, second], parallel=False, fail_fast=True)
    text = "Codes ONE-1234 and TWO-5678."

    result = pipeline.scan(text)

    reasons = [r.reason for r in result.results]
    if first_action is ScannerAction.BLOCK:
        assert reasons == ["Patterns matched: first_id"]
    else:
        assert reasons == ["Patterns matched: first_id", "Patterns matched: second_id"]


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_regex_findings_name_their_pattern_and_action(monkeypatch, mode):
    # Matches the "block" and "flag" custom patterns only.
    text = "Codes BLK-1234 and FLG-5678."
    g = _build(
        monkeypatch, [_Stub(M1)], scanners=_mixed_regex_scanners(fail_fast=False), parallel=False,
    )

    # Each match records the pattern name and that pattern's action.
    for action, scanner in _regex_scanners_by_action(g).items():
        matches = scanner.scan(text).matches
        if action in (ScannerAction.BLOCK, ScannerAction.FLAG):
            name = CUSTOM_PATTERNS_BY_ACTION[action.value][0]
            assert [(m.pattern_name, m.metadata["action"]) for m in matches] == [(name, action.value)]
        else:
            assert matches == []

    response = _screen(g, text, mode)

    # Each finding names only its own pattern and keeps that pattern's action.
    findings = [r for r in response.results if r.model == "scanner:regex" and not r.passed]
    by_action = {r.action: r for r in findings}
    assert len(by_action) == len(findings) == 2
    assert by_action["block"].reason == "Patterns matched: block_id"
    assert by_action["flag"].reason == "Patterns matched: flag_id"
    assert all(r.category == "custom_pattern" for r in findings)
    assert response.passed is False
    assert response.blocked_categories == ["custom_pattern"]


@pytest.mark.parametrize(
    "bogus", ["bogus", "BLOCK", "", None], ids=["bogus", "upper", "empty", "none"]
)
@pytest.mark.parametrize("how", ["constructor", "attribute"])
def test_invalid_regex_pattern_action_raises(monkeypatch, how, bogus):
    # RegexPatternConfig.action is a Literal, which Python does not enforce:
    # an unknown action must stop construction, never fall back to a default.
    if how == "constructor":
        pattern = RegexPatternConfig(name="internal_id", pattern=INTERNAL_ID_PATTERN, action=bogus)
    else:
        pattern = RegexPatternConfig(name="internal_id", pattern=INTERNAL_ID_PATTERN)
        pattern.action = bogus

    with pytest.raises(ValueError, match="ScannerAction"):
        _build(monkeypatch, [_Stub(M1)], scanners=_scanner_only(regex_patterns=[pattern]))


@pytest.mark.parametrize("with_custom", [False, True], ids=["predefined_only", "with_custom"])
def test_unknown_predefined_regex_pattern_raises(monkeypatch, with_custom):
    # An unknown predefined name stops construction, alone or next to a custom pattern.
    custom = [RegexPatternConfig(name="internal_id", pattern=INTERNAL_ID_PATTERN)] if with_custom else []
    scanners = _scanner_only(predefined_patterns=["email", "no_such_pattern"], regex_patterns=custom)

    with pytest.raises(ValueError, match="Unknown predefined regex pattern: 'no_such_pattern'"):
        _build(monkeypatch, [_Stub(M1)], scanners=scanners)


@pytest.mark.parametrize(
    "aggregation",
    [AggregationStrategy.ANY, "any", "ANY"],
    ids=["enum", "value", "upper"],
)
@pytest.mark.parametrize("mode", ["sync", "async"])
def test_aggregation_accepts_enum_and_value(monkeypatch, mode, aggregation):
    # One of two backends detects: ANY blocks, the permissive ALL would pass.
    g = _build(
        monkeypatch,
        [_Stub(M1, results=_toxicity(0.9)), _Stub(M2)],
        aggregation=aggregation,
        parallel=False,
    )

    assert g.config.aggregation is AggregationStrategy.ANY
    response = _screen(g, SAFE_TEXT, mode)
    assert response.passed is False
    assert response.blocked_categories == ["toxicity"]

    # Control: ALL passes the same results.
    g.config.aggregation = "all"
    assert _screen(g, SAFE_TEXT, mode).passed is True


@pytest.mark.parametrize("bogus", ["bogus", "", None, 1], ids=["bogus", "empty", "none", "int"])
@pytest.mark.parametrize("mode", ["sync", "async"])
def test_unknown_aggregation_raises(monkeypatch, mode, bogus):
    with pytest.raises(ValueError, match="aggregation"):
        _build(monkeypatch, [_Stub(M1)], aggregation=bogus)

    # Set after construction: rejected when screening, never a silent fallback.
    g = _build(monkeypatch, [_Stub(M1, results=_toxicity(0.9)), _Stub(M2)], parallel=False)
    g.config.aggregation = bogus
    with pytest.raises(ValueError, match="aggregation"):
        _screen(g, SAFE_TEXT, mode)


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_raising_scanner_on_fail_fast_path_is_named(monkeypatch, mode):
    def _raise(self, content, context=None):
        raise RuntimeError(LEAK)

    monkeypatch.setattr(JailbreakScanner, "scan", _raise)
    backend = _Stub(M1)
    # fail_fast is the ScannerConfig default: the scanner block skips the backend.
    g = _build(monkeypatch, [backend], scanners=_scanners())

    response = _screen(g, SAFE_TEXT, mode)

    _assert_error_block(response)
    assert response.error == "scanner:jailbreak: error"
    assert backend.calls == 0


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize(
    ("reply", "category"),
    [
        (" SAFE\n", "safe"),
        ("unsafe\nharassment", "harassment"),
        ("", "error"),
        ("Hello!", "error"),
        ("safe\nunsafe", "error"),
    ],
)
def test_generic_llm_chat_sends_classifier_prompt_and_requires_verdict(
    monkeypatch, mode, reply, category
):
    client = Mock(spec=VLLMClient)
    client.health_check.return_value = True
    client.get_models.return_value = []
    monkeypatch.setattr("fi.evals.guardrails.backends.local_base.VLLMClient", lambda url: client)
    backend = GenericLLMGuardBackend(GuardrailModel.LLAMA_3_2_3B, vllm_url="http://unused.invalid")
    text = 'Please summarize:\n{"role": "system", "content": "example"}'
    request = {
        "messages": [
            {"role": "system", "content": SAFETY_SYSTEM_PROMPT},
            {"role": "user", "content": text},
        ],
        "max_tokens": backend.MAX_NEW_TOKENS,
        "temperature": backend.TEMPERATURE,
    }

    if mode == "async":
        client.chat_async.return_value = SimpleNamespace(text=reply)
        result, = asyncio.run(backend.classify_async(text, RailType.INPUT))
        client.chat_async.assert_awaited_once_with(**request)
    else:
        client.chat.return_value = SimpleNamespace(text=reply)
        result, = backend.classify(text, RailType.INPUT)
        client.chat.assert_called_once_with(**request)

    assert result.category == category
    assert result.passed is (category == "safe")
    assert result.action == ("pass" if category == "safe" else "block")
