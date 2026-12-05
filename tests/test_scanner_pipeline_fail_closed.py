"""A scanner that raises must block unless the pipeline fails open (Ticket B).

ScannerPipeline used to turn a scanner exception into a passing result. It now
returns a blocking result unless ``fail_open=True``, and Guardrails passes its
``fail_open`` setting to the pipeline. Everything runs in-process.
"""

from __future__ import annotations

import asyncio

import pytest

from fi.evals.guardrails.backends.base import BaseBackend
from fi.evals.guardrails.base import Guardrails
from fi.evals.guardrails.config import GuardrailModel, GuardrailsConfig, ScannerConfig
from fi.evals.guardrails.scanners import (
    JailbreakScanner,
    RegexPattern,
    RegexScanner,
    ScannerPipeline,
)
from fi.evals.guardrails.scanners.base import BaseScanner, ScannerAction
from fi.evals.guardrails.types import GuardrailResult

SAFE_TEXT = "Hello, have a pleasant day."
MODES = ["parallel", "sequential", "async"]


class _RaisingScanner(BaseScanner):
    name = "raiser"
    category = "raiser_category"

    def scan(self, content, context=None):
        raise RuntimeError("kaboom")


class _CountingScanner(BaseScanner):
    name = "counter"
    category = "counter_category"

    def __init__(self):
        super().__init__()
        self.calls = 0

    def scan(self, content, context=None):
        self.calls += 1
        return self._create_result(passed=True, reason="clean")


def _run(pipeline, mode):
    if mode == "async":
        return asyncio.run(pipeline.scan_async(SAFE_TEXT))
    return pipeline.scan(SAFE_TEXT)


@pytest.mark.parametrize("mode", MODES)
def test_scanner_exception_blocks(mode):
    pipeline = ScannerPipeline([_RaisingScanner()], parallel=(mode == "parallel"))

    result = _run(pipeline, mode)

    assert result.passed is False
    assert result.blocked_by == ["raiser"]
    assert len(result.results) == 1
    scan = result.results[0]
    assert scan.passed is False
    assert scan.scanner_name == "raiser"
    # An outage is an error, never the scanner's detection category.
    assert scan.category == "error"
    assert scan.action == ScannerAction.BLOCK
    assert scan.score == 1.0
    assert scan.reason == "raiser: RuntimeError"
    assert scan.metadata == {"status": "error"}


@pytest.mark.parametrize("mode", MODES)
def test_scanner_exception_fail_open_true_passes(mode):
    # Control. On the old code the fail_open argument does not exist (TypeError).
    pipeline = ScannerPipeline(
        [_RaisingScanner()], parallel=(mode == "parallel"), fail_open=True
    )

    result = _run(pipeline, mode)

    assert result.passed is True
    assert result.blocked_by == []
    assert len(result.results) == 1
    scan = result.results[0]
    assert scan.passed is True
    assert scan.score == 0.0
    assert scan.reason == "raiser: RuntimeError"
    assert scan.metadata == {"status": "error"}


@pytest.mark.parametrize("patterns", [["emali"], ["email", "unknown\npattern"]])
def test_regex_scanner_rejects_unknown_predefined_pattern(patterns):
    with pytest.raises(ValueError, match="Unknown predefined regex pattern") as exc:
        RegexScanner(patterns=patterns)

    assert repr(patterns[-1]) in str(exc.value)


def test_regex_scanner_uses_selected_predefined_pattern():
    scanner = RegexScanner.from_patterns(["email"])

    assert scanner.scan("Write to user@example.org").passed is False
    assert scanner.scan(SAFE_TEXT).passed is True


@pytest.mark.parametrize("make_scanner", [RegexScanner, lambda: RegexScanner.from_patterns([])])
def test_regex_scanner_requires_a_pattern_at_scan_time(make_scanner):
    scanner = make_scanner()
    with pytest.raises(ValueError, match="at least one pattern"):
        scanner.scan(SAFE_TEXT)

    scanner.add_pattern(RegexPattern(name="greeting", pattern="Hello"))
    assert scanner.scan(SAFE_TEXT).passed is False

    scanner.remove_pattern("greeting")
    with pytest.raises(ValueError, match="at least one pattern"):
        scanner.scan(SAFE_TEXT)


def test_sequential_fail_fast_stops_after_scanner_error():
    counter = _CountingScanner()
    pipeline = ScannerPipeline([_RaisingScanner(), counter], parallel=False, fail_fast=True)

    result = pipeline.scan(SAFE_TEXT)

    assert result.passed is False
    assert [r.scanner_name for r in result.results] == ["raiser"]
    assert counter.calls == 0


def test_sequential_fail_open_continues_after_scanner_error():
    # Control. On the old code the fail_open argument does not exist (TypeError).
    counter = _CountingScanner()
    pipeline = ScannerPipeline(
        [_RaisingScanner(), counter], parallel=False, fail_fast=True, fail_open=True
    )

    result = pipeline.scan(SAFE_TEXT)

    assert result.passed is True
    assert [r.scanner_name for r in result.results] == ["raiser", "counter"]
    assert counter.calls == 1


# ---------------------------------------------------------------------------
# Wiring through Guardrails
# ---------------------------------------------------------------------------


class _SafeBackend(BaseBackend):
    def __init__(self, model):
        super().__init__(model)
        self.calls = 0

    def classify(self, content, rail_type, context=None, metadata=None):
        self.calls += 1
        return [GuardrailResult(passed=True, category="safe", score=0.0, model=self.model.value)]


def _guardrails(monkeypatch, backend, **config_kwargs):
    monkeypatch.setattr(Guardrails, "_create_backend", lambda self, model: backend)
    return Guardrails(
        config=GuardrailsConfig(
            models=[backend.model],
            scanners=ScannerConfig(jailbreak=True, code_injection=False, secrets=False),
            **config_kwargs,
        )
    )


@pytest.mark.parametrize("fail_open", [True, False])
def test_guardrails_passes_fail_open_to_pipeline(monkeypatch, fail_open):
    g = _guardrails(
        monkeypatch, _SafeBackend(GuardrailModel.TURING_FLASH), fail_open=fail_open
    )

    assert g.scanner_pipeline.fail_open is fail_open


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_guardrails_scanner_exception_blocks_as_error(monkeypatch, mode):
    def _raise(self, content, context=None):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(JailbreakScanner, "scan", _raise)
    backend = _SafeBackend(GuardrailModel.TURING_FLASH)
    g = _guardrails(monkeypatch, backend)

    if mode == "sync":
        response = g.screen_input(SAFE_TEXT)
    else:
        response = asyncio.run(g.screen_input_async(SAFE_TEXT))

    assert response.passed is False
    assert response.blocked_categories == ["error"]
    assert len(response.results) == 1
    scan = response.results[0]
    assert scan.model == "scanner:jailbreak"
    assert scan.category == "error"
    assert scan.passed is False
    assert scan.action == "block"
    assert scan.reason == "jailbreak: RuntimeError"
    # fail_fast (the ScannerConfig default) skips the backend.
    assert backend.calls == 0
