"""Regression tests for model pricing resolution in OTel cost processor."""

import pytest

from fi.evals.otel.processors.cost import (
    DEFAULT_PRICING,
    CostSpanProcessor,
    calculate_cost,
)
from fi.evals.otel.types import TokenPricing


@pytest.mark.parametrize(
    ("model", "expected_key"),
    [
        ("gpt-4o-mini-2024-07-18", "gpt-4o-mini"),
        ("gpt-4o-2024-08-06", "gpt-4o"),
        ("gpt-4-32k-0613", "gpt-4-32k"),
        ("gpt-3.5-turbo-16k-0613", "gpt-3.5-turbo-16k"),
        ("command-light-nightly", "command-light"),
        ("command-r-plus-2024-08", "command-r-plus"),
        ("gemini-1.5-pro-002", "gemini-1.5-pro"),
        ("gemini-1.5-flash-latest", "gemini-1.5-flash"),
        ("gemini-1.5-flash-exp-0827", "gemini-1.5-flash"),
        ("openai/gpt-4o-mini-2024-07-18", "gpt-4o-mini"),
        ("GPT-4O-MINI-2024-07-18", "gpt-4o-mini"),
        ("llama-3-70b:latest", "llama-3-70b"),
        ("claude-3-5-sonnet-20250101", "claude-3-5-sonnet-20241022"),
    ],
)
def test_versioned_models_match_most_specific_pricing(model, expected_key):
    processor = CostSpanProcessor()
    expected = DEFAULT_PRICING[expected_key]

    resolved = processor._get_pricing(model)
    assert resolved == expected

    cost = calculate_cost(model, input_tokens=1000, output_tokens=1000)
    assert cost["input_cost"] == pytest.approx(expected.input_per_1k)
    assert cost["output_cost"] == pytest.approx(expected.output_per_1k)
    assert cost["total_cost"] == pytest.approx(
        expected.input_per_1k + expected.output_per_1k
    )


@pytest.mark.parametrize(
    "unknown_model",
    [
        "gpt-4.1",
        "gpt-4.1-mini",
        "gpt-4.5-preview",
        "gpt-4o-nano",
        "gpt-4-custom",
        "gpt",
        "4o",
        "command-x",
        "unknown-model",
        "",
        "   ",
    ],
)
def test_unknown_and_distinct_models_do_not_misprice_via_substring(unknown_model):
    processor = CostSpanProcessor()
    assert processor._get_pricing(unknown_model) is None

    cost = calculate_cost(unknown_model, input_tokens=1000, output_tokens=1000)
    assert cost == {"input_cost": 0.0, "output_cost": 0.0, "total_cost": 0.0}


def test_exact_and_custom_pricing_take_precedence():
    custom_41 = TokenPricing("gpt-4.1", 0.002, 0.008)
    processor = CostSpanProcessor(custom_pricing={"gpt-4.1": custom_41})

    assert processor._get_pricing("gpt-4.1") == custom_41
    assert processor._get_pricing("gpt-4.1-2025-04-14") == custom_41
    assert processor._get_pricing("gpt-4.1-mini") is None

    cost = calculate_cost(
        "gpt-4.1-2025-04-14",
        input_tokens=1000,
        output_tokens=500,
        custom_pricing={"gpt-4.1": custom_41},
    )
    assert cost["input_cost"] == pytest.approx(0.002)
    assert cost["output_cost"] == pytest.approx(0.004)
    assert cost["total_cost"] == pytest.approx(0.006)
