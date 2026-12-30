"""Tests for synthetic modality corpus verifiers (``document_fields.v1`` and ``numeric_answer.v1``)."""

from __future__ import annotations

import json
import time
import unicodedata
from datetime import date
from decimal import Decimal
from typing import Any

import pytest

from fi.alk.harness.corpora.verdict import (
    VERIFIER_REGISTRY,
    PredictionRecord,
    document_fields_verifier,
    numeric_answer_verifier,
    resolve_verifier,
    synthetic_dispatch_verifier,
    verifier_id_of,
)
from fi.alk.harness.terminal_verdict import Status, reward_for


def _fields_record(
    answer: str,
    reference: Any,
    *,
    metadata: dict[str, Any] | None = None,
) -> PredictionRecord:
    return PredictionRecord(
        task="synth.doc.invoice.0",
        family="document_extraction",
        language="en",
        script="Latn",
        answer=answer,
        kind="fields",
        reference=reference,
        metadata=metadata or {},
    )


def _number_record(
    answer: str,
    reference: Any,
    *,
    metadata: dict[str, Any] | None = None,
) -> PredictionRecord:
    return PredictionRecord(
        task="synth.chart.qa.0",
        family="numeric_qa",
        language="en",
        script="Latn",
        answer=answer,
        kind="number",
        reference=reference,
        metadata=metadata or {},
    )


# ---------------------------------------------------------------------------
# Registry, verifier IDs, and PredictionRecord.kind
# ---------------------------------------------------------------------------


def test_registry_and_resolve_verifier() -> None:
    assert verifier_id_of(document_fields_verifier) == "document_fields.v1"
    assert verifier_id_of(numeric_answer_verifier) == "numeric_answer.v1"
    assert verifier_id_of(synthetic_dispatch_verifier) == "synthetic_dispatch.v1"
    assert VERIFIER_REGISTRY["document_fields.v1"] is document_fields_verifier
    assert VERIFIER_REGISTRY["numeric_answer.v1"] is numeric_answer_verifier
    assert VERIFIER_REGISTRY["synthetic_dispatch.v1"] is synthetic_dispatch_verifier
    assert resolve_verifier("document_fields.v1") is document_fields_verifier
    assert resolve_verifier("numeric_answer.v1") is numeric_answer_verifier
    assert resolve_verifier("synthetic_dispatch.v1") is synthetic_dispatch_verifier


def test_prediction_record_new_kinds_and_no_reference_leak() -> None:
    rec_fields = _fields_record(
        '{"vendor": "Acme"}',
        {"vendor": "SECRET_VENDOR_98765"},
    )
    assert rec_fields.kind == "fields"
    pub_fields = rec_fields.to_public_episode_dict()
    obs_fields = rec_fields.to_world_observation(grader_kind="document_fields.v1").to_dict()
    assert pub_fields["kind"] == "fields"
    assert "SECRET_VENDOR_98765" not in repr(rec_fields)
    assert "SECRET_VENDOR_98765" not in json.dumps(pub_fields)
    assert "SECRET_VENDOR_98765" not in json.dumps(obs_fields)

    rec_num = _number_record("42.5", 987654.321)
    assert rec_num.kind == "number"
    pub_num = rec_num.to_public_episode_dict()
    obs_num = rec_num.to_world_observation(grader_kind="numeric_answer.v1").to_dict()
    assert pub_num["kind"] == "number"
    assert "987654.321" not in repr(rec_num)
    assert "987654.321" not in json.dumps(pub_num)
    assert "987654.321" not in json.dumps(obs_num)


# ---------------------------------------------------------------------------
# document_fields_verifier ("document_fields.v1")
# ---------------------------------------------------------------------------


def test_document_fields_currency_and_decimal_normalization() -> None:
    ref = {
        "usd_total": "1234.50",
        "eur_total": "99.90",
        "gbp_fee": "42",
        "inr_amount": "123456.78",
        "refund": "-50.00",
        "credit": "-75.25",
        "tax_rate": Decimal("0.0850"),
    }
    pred = json.dumps(
        {
            "usd_total": "$1,234.5",
            "eur_total": "€ 99.900",
            "gbp_fee": "£42.00",
            "inr_amount": "₹1,23,456.78",
            "refund": "($50.00)",
            "credit": "−$75.25",
            "tax_rate": "0.085",
        }
    )
    rec = _fields_record(
        pred,
        ref,
        metadata={
            "field_types": {
                "usd_total": "currency",
                "eur_total": "currency",
                "gbp_fee": "currency",
                "inr_amount": "currency",
                "refund": "currency",
                "credit": "currency",
                "tax_rate": "decimal",
            }
        },
    )
    decision = document_fields_verifier(rec)
    assert decision.status is Status.PASSED
    assert decision.score == pytest.approx(1.0)
    assert decision.score_verifier == "document_fields.v1"
    details = decision.provenance["details"]
    assert details["parsed_ok"] is True
    assert details["matched_fields"] == len(ref)
    assert details["total_fields"] == len(ref)
    assert all(details["field_matches"].values())


@pytest.mark.parametrize(
    "pred_amount",
    [
        "USD 1,234.50",
        "1,234.50 USD",
        "INR 1,234.50",
        "1234.50 INR",
        "Rs. 1,234.50",
        "1234.5",
        1234.5,
    ],
)
def test_document_fields_currency_codes_and_numeric_values(pred_amount: Any) -> None:
    rec = _fields_record(
        json.dumps({"total": pred_amount}),
        {"total": "1234.50"},
        metadata={"field_types": {"total": "currency"}},
    )
    decision = document_fields_verifier(rec)
    assert decision.status is Status.PASSED
    assert decision.score == pytest.approx(1.0)


def test_document_fields_decimal_tolerances_and_rejections() -> None:
    # Default exact Decimal equality rejects small drift
    rec_exact = _fields_record(
        json.dumps({"total": "100.01"}),
        {"total": "100.00"},
        metadata={"field_types": {"total": "decimal"}},
    )
    assert document_fields_verifier(rec_exact).status is Status.FAILED

    # With abs_tol, 100.01 passes against 100.00
    rec_abs = _fields_record(
        json.dumps({"total": "100.01"}),
        {"total": "100.00"},
        metadata={"field_types": {"total": "decimal"}, "abs_tol": 0.02},
    )
    assert document_fields_verifier(rec_abs).status is Status.PASSED

    # With rel_tol, 100.5 passes against 100.0 at 1%
    rec_rel = _fields_record(
        json.dumps({"total": "100.5"}),
        {"total": "100.0"},
        metadata={"field_types": {"total": "currency"}, "rel_tol": 0.01},
    )
    assert document_fields_verifier(rec_rel).status is Status.PASSED

    # Bool, NaN string, Inf string, and bad comma grouping are rejected
    for bad_val in (True, False, "NaN", "Infinity", "1,2,3", "($-50)"):
        rec_bad = _fields_record(
            json.dumps({"total": bad_val}),
            {"total": "1.0"},
            metadata={"field_types": {"total": "decimal"}},
        )
        dec = document_fields_verifier(rec_bad)
        assert dec.status is Status.FAILED
        assert dec.score == pytest.approx(0.0)


@pytest.mark.parametrize(
    ("pred_date", "ref_date", "extra_meta", "should_pass"),
    [
        ("2026-01-05", "2026-01-05", {}, True),
        ("2026/01/05", "2026-01-05", {}, True),
        ("2026/1/5", "2026-01-05", {}, True),
        ("25/01/2026", "2026-01-25", {}, True),
        ("01/25/2026", "2026-01-25", {}, True),
        ("05/05/2026", "2026-05-05", {}, True),
        ("Jan 5, 2026", "2026-01-05", {}, True),
        ("January 5th, 2026", "2026-01-05", {}, True),
        ("5 January 2026", "2026-01-05", {}, True),
        ("05-Jan-2026", "2026-01-05", {}, True),
        ("Sept. 12, 2026", "2026-09-12", {}, True),
        ("2026 Jan 5", "2026-01-05", {}, True),
        ("2024-02-29", date(2024, 2, 29), {}, True),
        # Ambiguous DD/MM/YYYY vs MM/DD/YYYY fails closed without date_order hint
        ("03/05/2026", "2026-03-05", {}, False),
        ("03/05/2026", "2026-03-05", {"date_order": "mdy"}, True),
        ("03/05/2026", "2026-05-03", {"date_order": "dmy"}, True),
        ("03/05/2026", "2026-03-05", {"date_order": "dmy"}, False),
        # Invalid calendar dates fail
        ("2026-02-29", "2026-02-28", {}, False),
        ("31/04/2026", "2026-04-30", {}, False),
        ("not-a-date", "2026-01-05", {}, False),
    ],
)
def test_document_fields_date_normalization(
    pred_date: str,
    ref_date: Any,
    extra_meta: dict[str, Any],
    should_pass: bool,
) -> None:
    meta = {"field_types": {"invoice_date": "date"}, **extra_meta}
    rec = _fields_record(json.dumps({"invoice_date": pred_date}), {"invoice_date": ref_date}, metadata=meta)
    dec = document_fields_verifier(rec)
    assert (dec.status is Status.PASSED) is should_pass
    assert dec.score == pytest.approx(1.0 if should_pass else 0.0)


def test_document_fields_int_and_bool() -> None:
    ref = {"qty": 1000, "offset": -7, "paid": True, "tax_exempt": False}
    pred = json.dumps({"qty": "1,000", "offset": "−7", "paid": "Yes", "tax_exempt": "0"})
    rec = _fields_record(
        pred,
        ref,
        metadata={
            "field_types": {
                "qty": "int",
                "offset": "int",
                "paid": "bool",
                "tax_exempt": "bool",
            }
        },
    )
    dec = document_fields_verifier(rec)
    assert dec.status is Status.PASSED
    assert dec.score == pytest.approx(1.0)

    # Reject bool for int and float fraction for int
    rec_bad = _fields_record(
        json.dumps({"qty": True, "offset": 7.5, "paid": "maybe", "tax_exempt": 2}),
        ref,
        metadata={
            "field_types": {
                "qty": "int",
                "offset": "int",
                "paid": "bool",
                "tax_exempt": "bool",
            }
        },
    )
    dec_bad = document_fields_verifier(rec_bad)
    assert dec_bad.status is Status.FAILED
    assert dec_bad.score == pytest.approx(0.0)
    assert dec_bad.provenance["details"]["field_matches"] == {
        "qty": False,
        "offset": False,
        "paid": False,
        "tax_exempt": False,
    }


def test_document_fields_unicode_nfc_indic_and_case_sensitivity() -> None:
    # Decomposed Latin + Devanagari Nukta / Kannada spacing
    nfd_latin = unicodedata.normalize("NFD", "Café   Résumé")
    nfc_latin = unicodedata.normalize("NFC", "café résumé")

    # Devanagari decomposed nukta (क + ़) vs NFC precomposed (क़)
    nfd_hi = unicodedata.normalize("NFD", "क़ीमत   नगद")
    nfc_hi = unicodedata.normalize("NFC", "क़ीमत नगद")

    # Kannada whitespace collapse
    kn_pred = "  ಬೆಂಗಳೂರು\t\nನಗರ  "
    kn_ref = "ಬೆಂಗಳೂರು ನಗರ"

    rec_ci = _fields_record(
        json.dumps({"latin": nfd_latin, "hindi": nfd_hi, "kannada": kn_pred}),
        {"latin": nfc_latin, "hindi": nfc_hi, "kannada": kn_ref},
    )
    dec_ci = document_fields_verifier(rec_ci)
    assert dec_ci.status is Status.PASSED
    assert dec_ci.score == pytest.approx(1.0)

    # case_sensitive=True rejects case mismatch on Latin while keeping Indic matches
    rec_cs = _fields_record(
        json.dumps({"latin": nfd_latin, "hindi": nfd_hi, "kannada": kn_pred}),
        {"latin": nfc_latin, "hindi": nfc_hi, "kannada": kn_ref},
        metadata={"case_sensitive": True},
    )
    dec_cs = document_fields_verifier(rec_cs)
    assert dec_cs.status is Status.FAILED
    assert dec_cs.score == pytest.approx(2.0 / 3.0)
    assert dec_cs.provenance["details"]["field_matches"] == {
        "latin": False,
        "hindi": True,
        "kannada": True,
    }


def test_document_fields_fenced_json_and_malformed_json() -> None:
    ref = {"vendor": "Acme Corp", "total": "250.00"}
    fenced_answer = 'Here are the extracted fields:\n```json\n{"vendor": "acme corp", "total": "$250"}\n```\nDone.'
    rec = _fields_record(
        fenced_answer,
        ref,
        metadata={"field_types": {"total": "currency"}},
    )
    dec = document_fields_verifier(rec)
    assert dec.status is Status.PASSED
    assert dec.score == pytest.approx(1.0)

    # Malformed, non-dict, empty, and NaN JSON all fail cleanly with score 0.0
    for bad_answer, expected_reason in (
        ("", "empty_answer"),
        ("not json at all", "invalid_json"),
        ("[1, 2, 3]", "expected_json_object"),
        ('"just a string"', "expected_json_object"),
        ('```json\n["a", "b"]\n```', "expected_json_object"),
        ('{"vendor": "Acme Corp", "total": NaN}', "invalid_json"),
        ('{"vendor": "Acme Corp", "total": Infinity}', "invalid_json"),
    ):
        dec_bad = document_fields_verifier(_fields_record(bad_answer, ref))
        assert dec_bad.status is Status.FAILED
        assert dec_bad.score == pytest.approx(0.0)
        details = dec_bad.provenance["details"]
        assert details["parsed_ok"] is False
        assert details["reason"] == expected_reason
        assert details["field_matches"] == {"vendor": False, "total": False}


def test_document_fields_partial_matches_and_pass_threshold() -> None:
    ref = {"a": "one", "b": "two", "c": "three", "d": "four"}
    pred = json.dumps({"a": "one", "b": "two", "c": "WRONG", "extra_key": "ignored"})

    # Default threshold 1.0 -> partial score 0.5, failed
    dec_default = document_fields_verifier(_fields_record(pred, ref))
    assert dec_default.status is Status.FAILED
    assert dec_default.score == pytest.approx(0.5)
    assert dec_default.score_threshold == pytest.approx(1.0)
    assert dec_default.provenance["details"]["field_matches"] == {
        "a": True,
        "b": True,
        "c": False,
        "d": False,
    }

    # Explicit pass_threshold=0.5 -> passed with score 0.5
    dec_thresh = document_fields_verifier(
        _fields_record(pred, ref, metadata={"pass_threshold": 0.5})
    )
    assert dec_thresh.status is Status.PASSED
    assert dec_thresh.score == pytest.approx(0.5)
    assert dec_thresh.score_threshold == pytest.approx(0.5)


def test_document_fields_invalid_reference_or_config_errors_loudly() -> None:
    # Empty reference dict -> Status.ERRORED (ungraded, reward None)
    for bad_ref in ({}, None, "not json", [1, 2]):
        dec = document_fields_verifier(_fields_record('{"a": "1"}', bad_ref))
        assert dec.status is Status.ERRORED
        assert dec.score is None
        assert reward_for(dec) is None

    # Invalid reference for declared field type -> Status.ERRORED
    dec_bad_date_ref = document_fields_verifier(
        _fields_record(
            '{"d": "2026-01-05"}',
            {"d": "not-a-valid-date"},
            metadata={"field_types": {"d": "date"}},
        )
    )
    assert dec_bad_date_ref.status is Status.ERRORED

    # Unknown field_type -> Status.ERRORED
    dec_unknown_type = document_fields_verifier(
        _fields_record(
            '{"a": "1"}',
            {"a": "1"},
            metadata={"field_types": {"a": "unsupported_type"}},
        )
    )
    assert dec_unknown_type.status is Status.ERRORED

    # Invalid pass_threshold -> Status.ERRORED
    dec_bad_thresh = document_fields_verifier(
        _fields_record('{"a": "1"}', {"a": "1"}, metadata={"pass_threshold": 0.0})
    )
    assert dec_bad_thresh.status is Status.ERRORED


def test_document_fields_zero_reference_leakage() -> None:
    sentinel_vendor = "ULTRA_SECRET_VENDOR_XYZ"
    sentinel_total = "9876543.21"
    ref = {"vendor": sentinel_vendor, "total": sentinel_total}
    meta = {"field_types": {"total": "currency"}}

    for answer in (
        json.dumps({"vendor": "Wrong", "total": "$1.00"}),
        "broken json {{{",
        json.dumps({"vendor": "Wrong"}),
    ):
        rec = _fields_record(answer, ref, metadata=meta)
        dec = document_fields_verifier(rec)
        serialized = json.dumps(
            {
                "provenance": dec.provenance,
                "public_episode": rec.to_public_episode_dict(),
                "world_obs": rec.to_world_observation(grader_kind="document_fields.v1").to_dict(),
                "decision_repr": repr(dec),
            },
            default=str,
        )
        assert sentinel_vendor not in serialized
        assert sentinel_total not in serialized


# ---------------------------------------------------------------------------
# numeric_answer_verifier ("numeric_answer.v1")
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("answer", "reference", "metadata", "should_pass"),
    [
        ("42", 42, {}, True),
        ("  -3.14159  ", -3.14159, {}, True),
        ("−125.5", -125.5, {}, True),
        ("$1,234.50", 1234.5, {}, True),
        ("($1,234.50)", -1234.5, {}, True),
        ("₹1,23,456.78", 123456.78, {}, True),
        ("1.5e-3", 0.0015, {}, True),
        ("-2.5E+4", -25000.0, {}, True),
        ('{"answer": 42.5}', 42.5, {}, True),
        ('{"answer": "$1,234.50"}', 1234.5, {}, True),
        ('```json\n{"answer": "42.5%"}\n```', "42.5%", {}, True),
        ("Answer: 42.5", 42.5, {}, True),
        ("Final Answer: $1,234.50", 1234.5, {}, True),
        ("42.5 (rounded to 1 decimal)", 42.5, {}, True),
        ("42.5 — total revenue", 42.5, {}, True),
        ("42.5\nComputed from Q4 summary table.", 42.5, {}, True),
        ("42.5 kg", 42.5, {"unit": "kg"}, True),
        # Tolerance boundaries (default rel_tol=0.01, abs_tol=1e-6)
        ("100.99", 100.0, {}, True),
        ("101.5", 100.0, {}, False),
        ("0.0000005", 0.0, {"abs_tol": 1e-6}, True),
        ("0.00001", 0.0, {"abs_tol": 1e-6}, False),
        ("100.05", 100.0, {"rel_tol": 0.0, "abs_tol": 0.1}, True),
        ("100.2", 100.0, {"rel_tol": 0.0, "abs_tol": 0.1}, False),
    ],
)
def test_numeric_answer_parsing_and_tolerances(
    answer: str,
    reference: Any,
    metadata: dict[str, Any],
    should_pass: bool,
) -> None:
    rec = _number_record(answer, reference, metadata=metadata)
    dec = numeric_answer_verifier(rec)
    assert dec.score_verifier == "numeric_answer.v1"
    assert (dec.status is Status.PASSED) is should_pass
    assert dec.score == pytest.approx(1.0 if should_pass else 0.0)
    details = dec.provenance["details"]
    assert details["parsed_ok"] is True
    assert details["within_tolerance"] is should_pass


@pytest.mark.parametrize(
    ("answer", "reference", "metadata", "should_pass"),
    [
        ("42.5%", "42.5%", {}, True),
        ("42.5%", 0.425, {}, True),
        ("0.425", "42.5%", {}, True),
        # No false positive when fraction reference receives tiny percent
        ("0.425%", 0.425, {}, False),
        # Explicit unit="%" compares in percentage points
        ("42.5%", 42.5, {"unit": "%"}, True),
        ("42.5", 42.5, {"unit": "%"}, True),
        # Explicit percent_mode overrides
        ("42.5%", 42.5, {"percent_mode": "points"}, True),
        ("42.5%", 42.5, {"percent_mode": "fraction"}, False),
        ("42.5%", 0.425, {"percent_mode": "fraction"}, True),
    ],
)
def test_numeric_answer_percent_handling(
    answer: str,
    reference: Any,
    metadata: dict[str, Any],
    should_pass: bool,
) -> None:
    dec = numeric_answer_verifier(_number_record(answer, reference, metadata=metadata))
    assert (dec.status is Status.PASSED) is should_pass


def test_numeric_answer_binary_vs_graded_partial_credit() -> None:
    # 20% off reference 100.0 -> rel_err=0.20 (fails default 1% rel_tol)
    rec_bin = _number_record("120", 100.0)
    dec_bin = numeric_answer_verifier(rec_bin)
    assert dec_bin.status is Status.FAILED
    assert dec_bin.score == pytest.approx(0.0)
    assert dec_bin.provenance["details"]["error_magnitude"] == "moderate"

    rec_graded = _number_record("120", 100.0, metadata={"graded": True})
    dec_graded = numeric_answer_verifier(rec_graded)
    assert dec_graded.status is Status.FAILED
    assert dec_graded.score == pytest.approx(0.8)
    assert dec_graded.provenance["details"]["error_magnitude"] == "moderate"

    # Very large error clamps partial credit to 0.0
    rec_huge = _number_record("500", 100.0, metadata={"graded": True})
    dec_huge = numeric_answer_verifier(rec_huge)
    assert dec_huge.status is Status.FAILED
    assert dec_huge.score == pytest.approx(0.0)
    assert dec_huge.provenance["details"]["error_magnitude"] == "very_large"


@pytest.mark.parametrize(
    "bad_answer",
    [
        "",
        "   ",
        "NaN",
        "-nan",
        "Infinity",
        "-inf",
        "+inf",
        "1e500",
        '{"answer": NaN}',
        '{"answer": Infinity}',
        '{"answer": 1e500}',
        '{"answer": true}',
        '{"answer": null}',
        '{"other": 42}',
        "not a number",
        "10 or 20",
        "10 + 20",
        "10 - 20",
        "between 10 and 20",
        "5 million",
        "1,2,3",
        "42abc",
        "Answer: 10\nAnswer: 20",
    ],
)
def test_numeric_answer_fails_closed_on_garbage_and_non_finite(bad_answer: str) -> None:
    dec = numeric_answer_verifier(_number_record(bad_answer, 42.0))
    assert dec.status is Status.FAILED
    assert dec.score == pytest.approx(0.0)
    details = dec.provenance["details"]
    assert details["parsed_ok"] is False
    assert details["within_tolerance"] is False
    assert details["error_magnitude"] == "unparseable"


@pytest.mark.parametrize(
    ("bad_ref", "meta"),
    [
        (None, {}),
        (True, {}),
        (float("nan"), {}),
        (float("inf"), {}),
        (float("-inf"), {}),
        ("NaN", {}),
        ("not-a-number", {}),
        (10.0, {"abs_tol": -1.0}),
        (10.0, {"rel_tol": float("nan")}),
        (10.0, {"percent_mode": "invalid_mode"}),
    ],
)
def test_numeric_answer_invalid_reference_or_config_returns_errored(
    bad_ref: Any,
    meta: dict[str, Any],
) -> None:
    dec = numeric_answer_verifier(_number_record("10", bad_ref, metadata=meta))
    assert dec.status is Status.ERRORED
    assert dec.score is None
    assert reward_for(dec) is None


def test_numeric_answer_zero_reference_leakage() -> None:
    secret_ref = 739184.625
    secret_str = "739184.625"

    for answer in ("739184.625", "739184.62500", "739100", "700000", "100", "garbage", "NaN"):
        rec = _number_record(answer, secret_ref)
        dec = numeric_answer_verifier(rec)
        decision_serialized = json.dumps(
            {
                "provenance": dec.provenance,
                "decision_repr": repr(dec),
            },
            default=str,
        )
        assert secret_str not in decision_serialized
        details = dec.provenance["details"]
        assert "reference" not in details
        assert "expected" not in details
        assert "abs_err" not in details
        assert "rel_err" not in details

        if secret_str not in answer:
            public_serialized = json.dumps(
                {
                    "public_episode": rec.to_public_episode_dict(),
                    "world_obs": rec.to_world_observation(
                        grader_kind="numeric_answer.v1"
                    ).to_dict(),
                },
                default=str,
            )
            assert secret_str not in public_serialized


# ---------------------------------------------------------------------------
# ReDoS timing, Decimal Overflow, and synthetic_dispatch.v1 tests
# ---------------------------------------------------------------------------


def test_numeric_answer_redos_long_whitespace_fast() -> None:
    # Pathological whitespace inputs must finish in linear time (well under 0.1s).
    for payload in (
        "1" + " " * 32_000 + "x",
        "1" + " " * 32_000 + "%",
        "1" + " " * 32_000 + "USD",
        "42.5" + " " * 32_000 + "(rounded)",
    ):
        t0 = time.perf_counter()
        dec = numeric_answer_verifier(_number_record(payload, 42.5))
        elapsed = time.perf_counter() - t0
        assert elapsed < 0.1, f"numeric_answer_verifier took {elapsed:.3f}s on pathological input"
        if payload.startswith("42.5"):
            assert dec.status is Status.PASSED
        else:
            assert dec.status is Status.FAILED


def test_document_fields_decimal_overflow_returns_failed_not_errored() -> None:
    # Huge scientific-notation exponent overflows Decimal arithmetic when tolerances are set.
    for meta in (
        {"field_types": {"total": "decimal"}, "abs_tol": 0.01},
        {"field_types": {"total": "currency"}, "rel_tol": 0.01},
        {"field_types": {"total": "decimal"}},
    ):
        rec = _fields_record(
            json.dumps({"total": "1e1000000"}),
            {"total": "100.00"},
            metadata=meta,
        )
        dec = document_fields_verifier(rec)
        assert dec.status is Status.FAILED
        assert dec.score == pytest.approx(0.0)
        assert dec.provenance["details"]["field_matches"] == {"total": False}


def test_synthetic_dispatch_verifier_routes_and_refuses_bad_targets() -> None:
    # Valid routing across multiple verifiers
    dec_mcq = synthetic_dispatch_verifier(
        PredictionRecord(
            task="t1",
            family="mcq_vqa",
            language="en",
            script="Latn",
            answer="A",
            kind="choice",
            reference="A",
            metadata={"verifier_id": "mcq_vqa.v1"},
        )
    )
    assert dec_mcq.status is Status.PASSED
    assert dec_mcq.score == pytest.approx(1.0)

    dec_num = synthetic_dispatch_verifier(
        _number_record("100.05", 100.0, metadata={"verifier_id": "numeric_answer.v1"}),
        abs_tol=0.1,
        rel_tol=0.0,
    )
    assert dec_num.status is Status.PASSED
    assert dec_num.score == pytest.approx(1.0)

    # Missing, blank, recursive, or unknown verifier_id -> Status.ERRORED and zero reference leak
    sentinel = "DISPATCH_SECRET_REF_991122"
    for bad_meta in (
        {},
        {"verifier_id": ""},
        {"verifier_id": "   "},
        {"verifier_id": "synthetic_dispatch.v1"},
        {"verifier_id": "does_not_exist.v1"},
    ):
        rec = PredictionRecord(
            task="t_bad",
            family="page_ocr",
            language="en",
            script="Latn",
            answer="guess",
            kind="text",
            reference=sentinel,
            metadata=bad_meta,
        )
        dec = synthetic_dispatch_verifier(rec)
        assert dec.status is Status.ERRORED
        assert dec.score is None
        assert sentinel not in str(dec.failure_detail or "")
        assert sentinel not in repr(dec)


def test_p1_6_asr_extracts_json_transcript_and_normalizes_lakh_crore() -> None:
    """P1-6: asr_error_rate.v1 extracts JSON transcript field and normalizes Indian lakh/crore."""
    from fi.alk.harness.corpora.verdict import asr_verifier, normalize_asr_text

    # Indian lakh/crore/hazaar normalization
    assert normalize_asr_text("two crore fifty lakh") == "25000000"
    assert normalize_asr_text("2 crore 50 lakh") == "25000000"
    assert normalize_asr_text("five lakh twenty thousand") == "520000"
    assert normalize_asr_text("5 lakh") == "500000"
    assert normalize_asr_text("2.5 crore") == "25000000"
    assert normalize_asr_text("three hazaar five hundred") == "3500"
    # Bare noun form ("in lakhs and crores") is NOT mangled into bare digits
    assert normalize_asr_text("amounts in lakhs and crores") == "amounts in lakhs and crores"

    # Joint transcript + entities JSON response does NOT inflate WER or trigger overlong guard
    ref = "Transfer five lakh twenty thousand rupees to account 5621"
    joint_json = json.dumps(
        {
            "transcript": "Transfer 5,20,000 rupees to account 5621",
            "entities": {
                "amount": 520000,
                "account_last4": "5621",
                "gstin": "27AABCU9603R1ZM",
                "notes": "extra extracted metadata " * 20,
            },
        }
    )
    rec = PredictionRecord(
        task="s4_joint_asr",
        family="transcription",
        language="en",
        script="Latn",
        answer=joint_json,
        kind="text",
        reference=ref,
    )
    dec = asr_verifier(rec)
    assert dec.status is Status.PASSED
    assert dec.provenance["details"]["error_rate"] == pytest.approx(0.0)
    assert dec.provenance["details"]["extracted_from_json"] is True


def test_p1_3_damage_verifier_exempts_derivable_occluded_fields() -> None:
    """P1-3: document_fields_with_damage.v1 allows exact derived values for derivable occluded fields."""
    from fi.alk.harness.corpora.verdict import document_fields_with_damage_verifier

    ref = {
        "vendor_name": None,  # non-derivable occluded
        "line_1_qty": 4,
        "line_1_unit_price": "250.00",
        "line_1_total": None,  # derivable: 4 * 250 = 1000.00
        "page_0_carried_forward": "1000.00",
        "page_1_brought_forward": None,  # derivable: == page_0_carried_forward
        "subtotal": "1000.00",
        "cgst_total": "90.00",
        "sgst_total": "90.00",
        "grand_total": None,  # derivable: 1000 + 90 + 90 = 1180.00
    }
    meta = {
        "occluded_fields": [
            "vendor_name",
            "line_1_total",
            "page_1_brought_forward",
            "grand_total",
        ]
    }

    # 1. Agent reports null for non-derivable vendor_name, AND computes exact derived values -> PASS!
    pred_derived = json.dumps(
        {
            "vendor_name": None,
            "line_1_qty": 4,
            "line_1_unit_price": "250.00",
            "line_1_total": "1000.00",
            "page_0_carried_forward": "1000.00",
            "page_1_brought_forward": "1000.00",
            "subtotal": "1000.00",
            "cgst_total": "90.00",
            "sgst_total": "90.00",
            "grand_total": "1180.00",
        }
    )
    dec_ok = document_fields_with_damage_verifier(_fields_record(pred_derived, ref, metadata=meta))
    assert dec_ok.status is Status.PASSED
    assert dec_ok.score == pytest.approx(1.0)
    assert dec_ok.provenance["details"]["hallucinated_occluded_fields"] == []
    assert set(dec_ok.provenance["details"]["derived_occluded_fields"]) == {
        "line_1_total",
        "page_1_brought_forward",
        "grand_total",
    }

    # 2. Agent reports null for ALL occluded fields -> STILL PASSES!
    pred_nulls = json.dumps(
        {
            "vendor_name": None,
            "line_1_qty": 4,
            "line_1_unit_price": "250.00",
            "line_1_total": None,
            "page_0_carried_forward": "1000.00",
            "page_1_brought_forward": None,
            "subtotal": "1000.00",
            "cgst_total": "90.00",
            "sgst_total": "90.00",
            "grand_total": None,
        }
    )
    dec_nulls = document_fields_with_damage_verifier(_fields_record(pred_nulls, ref, metadata=meta))
    assert dec_nulls.status is Status.PASSED

    # 3. Wrong derived value OR hallucinated non-derivable vendor_name -> STILL FAILS!
    pred_wrong = json.dumps(
        {
            "vendor_name": "Hallucinated Corp",
            "line_1_qty": 4,
            "line_1_unit_price": "250.00",
            "line_1_total": "9999.00",
            "page_0_carried_forward": "1000.00",
            "page_1_brought_forward": "1000.00",
            "subtotal": "1000.00",
            "cgst_total": "90.00",
            "sgst_total": "90.00",
            "grand_total": "1180.00",
        }
    )
    dec_wrong = document_fields_with_damage_verifier(_fields_record(pred_wrong, ref, metadata=meta))
    assert dec_wrong.status is Status.FAILED
    assert set(dec_wrong.provenance["details"]["hallucinated_occluded_fields"]) == {
        "vendor_name",
        "line_1_total",
    }


# ---------------------------------------------------------------------------
# Wave-2 Lane 1: P0-1 (MCQ/VQA JSON wrappers) & P0-2 (bbox coordinate frames)
# ---------------------------------------------------------------------------


def test_p0_1_mcq_numeric_and_table_qa_accept_singular_json_wrappers() -> None:
    """P0-1: Single-question JSON wrappers (answer/choice/option/selected/value) pass cleanly."""
    from fi.alk.harness.corpora._verdict_vqa import table_qa_verifier
    from fi.alk.harness.corpora.verdict import grade_multi_task, mcq_vqa_verifier

    def _mcq(ans: str, ref: str = "B") -> Any:
        return mcq_vqa_verifier(
            PredictionRecord(
                task="s7_mcq",
                family="ui_action_mcq",
                language="en",
                script="Latn",
                answer=ans,
                kind="choice",
                reference=ref,
            )
        )

    # All singular JSON wrapper shapes pass exact uppercase match
    for payload in (
        '{"answer": "B"}',
        '```json\n{"answer": "B"}\n```',
        '{"choice": "B"}',
        '{"option": "B"}',
        '{"selected": "B"}',
        '{"value": "B"}',
        '{"task_0_mcq": "B"}',
        '{"answers": {"task_0_mcq": "B"}}',
        '{"answer": "B", "reasoning": "Left of Assign to Me"}',
    ):
        dec = _mcq(payload, "B")
        assert dec.status is Status.PASSED, f"Expected PASS for {payload!r}, got {dec}"
        assert dec.score == pytest.approx(1.0)

    # Strict uppercase, wrong letter, ambiguous multi-key, and overlong guard STILL fail closed!
    for bad_payload in (
        '{"answer": "b"}',
        '{"answer": "A"}',
        '{"task_0": "A", "task_1": "B"}',
        '{"answer": 123}',
        json.dumps({"answer": "B", "pad": "x" * 1050}),
    ):
        dec = _mcq(bad_payload, "B")
        assert dec.status is Status.FAILED, f"Expected FAIL for {bad_payload!r}, got {dec}"
        assert dec.score == pytest.approx(0.0)

    # numeric_answer.v1 accepts answer/value/choice/option/selected while still rejecting {"other": 42}
    for num_payload in ('{"answer": 42.5}', '{"value": "42.5"}', '{"choice": 42.5}', '{"option": "42.5"}'):
        dec_n = numeric_answer_verifier(_number_record(num_payload, 42.5))
        assert dec_n.status is Status.PASSED
    assert numeric_answer_verifier(_number_record('{"other": 42.5}', 42.5)).status is Status.FAILED

    # table_qa.v1 accepts {"answer": [...]} / {"value": [...]} wrappers
    ref_cells = [{"row": "EMEA", "col": "Revenue", "value": 42.5, "type": "decimal"}]
    for tbl_payload in (
        json.dumps({"answer": [{"row": "EMEA", "col": "Revenue", "value": 42.5}]}),
        json.dumps({"value": [{"row": "EMEA", "col": "Revenue", "value": 42.5}]}),
        json.dumps({"answer": {"EMEA": {"Revenue": 42.5}}}),
    ):
        dec_t = table_qa_verifier(
            PredictionRecord(
                task="t_wrap",
                family="table_qa",
                language="en",
                script="Latn",
                answer=tbl_payload,
                kind="table",
                reference=ref_cells,
            )
        )
        assert dec_t.status is Status.PASSED

    # Multi-task dicts remain 100% intact
    multi_tasks = [
        {"task_id": "task_0", "verifier_id": "mcq_vqa.v1", "expected": "B", "required": True},
        {"task_id": "task_1", "verifier_id": "numeric_answer.v1", "expected": 99.5, "required": True},
    ]
    dec_multi = grade_multi_task(multi_tasks, json.dumps({"task_0": "B", "task_1": 99.5}))
    assert dec_multi.status is Status.PASSED
    dec_single_wrapped = grade_multi_task(
        [{"task_id": "task_0_mcq", "verifier_id": "mcq_vqa.v1", "expected": "D", "required": True}],
        json.dumps({"answer": "D"}),
    )
    assert dec_single_wrapped.status is Status.PASSED


def test_p0_2_bbox_grounding_coordinate_frames_and_anti_weakening_guards() -> None:
    """P0-2 / W2-P1-1 / W2-P1-2 / W2-P2-1 / W2-P2-7: Strict pixel primary, explicit tags,
    paired (x,y)+bbox validation, DPR/box_2d edge cases, and RecursionError guard."""
    from fi.alk.harness.corpora._verdict_vqa import bbox_grounding_verifier, table_qa_verifier

    def _grade(ans: str, ref: list[float], *, w: int = 1440, h: int = 900) -> Any:
        return bbox_grounding_verifier(
            PredictionRecord(
                task="s7_bg",
                family="ui_grounding",
                language="en",
                script="Latn",
                answer=ans,
                kind="bbox",
                reference=ref,
                image_size=(w, h),
                metadata={"image_width": w, "image_height": h, "iou_threshold": 0.5},
            )
        )

    # 1. W2-P1-1: Untagged 0-1000 & yx wrong-element pixel boxes MUST FAIL on desktop & mobile!
    # Desktop 1440x900 wrong button that would falsely rescale via 0-1000
    assert _grade(
        json.dumps({"x": 600, "y": 520, "bbox": [500, 500, 700, 540]}),
        [720, 450, 1008, 486],
        w=1440,
        h=900,
    ).status is Status.FAILED
    # Mobile 375x812 wrong bottom-right button (all coords <= 1000) MUST FAIL!
    assert _grade(
        json.dumps({"x": 275, "y": 520, "bbox": [200, 500, 350, 540]}),
        [75, 406, 131.25, 438.48],
        w=375,
        h=812,
    ).status is Status.FAILED
    # Transposed tall wrong box [500, 500, 540, 700] MUST FAIL!
    assert _grade(
        json.dumps({"bbox": [500, 500, 540, 700]}),
        [720, 450, 1008, 486],
        w=1440,
        h=900,
    ).status is Status.FAILED
    # Live S7 #1 & #4 disabled look-alikes MUST FAIL
    assert _grade(
        json.dumps({"x": 409, "y": 528, "bbox": [359, 511, 459, 546]}),
        [239, 455, 445, 483],
    ).status is Status.FAILED
    assert _grade(
        json.dumps({"x": 375, "y": 530, "bbox": [325, 512, 424, 548], "label": "Assign Reviewer"}),
        [239, 455, 445, 483],
    ).status is Status.FAILED

    # 2. Explicit normalized tags & unambiguous [0, 1] floats PASS cleanly
    d_explicit_1000 = _grade(
        json.dumps(
            {
                "x": 206,
                "y": 530,
                "bbox": [161, 511, 250, 548],
                "coord_space": "normalized_1000",
            }
        ),
        [232, 460, 360, 492],
    )
    assert d_explicit_1000.status is Status.PASSED
    assert d_explicit_1000.score is not None and d_explicit_1000.score > 0.9
    assert _grade(
        json.dumps({"x": 206, "y": 530, "coord_space": "normalized_1000"}),
        [232, 460, 360, 492],
    ).status is Status.PASSED
    assert _grade(
        json.dumps({"x": 0.205, "y": 0.529, "normalized": True}),
        [232, 460, 360, 492],
    ).status is Status.PASSED
    assert _grade(
        json.dumps({"bbox": [0.161, 0.511, 0.250, 0.547]}),
        [232, 460, 360, 492],
    ).status is Status.PASSED
    assert _grade(
        json.dumps({"box_2d": [321, 545, 357, 638]}),
        [785, 289, 919, 321],
    ).status is Status.PASSED

    # 3. W2-P1-2: Combined {"x", "y", "bbox"} raw pixel grading validates companion click point
    target = [720, 450, 1008, 486]
    # (a) Accurate click + exact bbox -> PASS, score=1.0
    d_exact = _grade(json.dumps({"x": 864, "y": 468, "bbox": [720, 450, 1008, 486]}), target)
    assert d_exact.status is Status.PASSED and d_exact.score == pytest.approx(1.0)
    assert d_exact.provenance["details"]["point_inside"] is True
    # (b) Accurate center click + slightly loose localized bbox (IoU=0.324) -> PASS, monotonic score < 1.0
    d_loose = _grade(json.dumps({"x": 864, "y": 468, "bbox": [700, 440, 1100, 520]}), target)
    assert d_loose.status is Status.PASSED
    assert d_loose.score is not None and 0.5 <= d_loose.score < 1.0
    # (c) Contradictory wrong click (100, 100) + exact bbox -> MUST FAIL!
    d_contra = _grade(json.dumps({"x": 100, "y": 100, "bbox": [720, 450, 1008, 486]}), target)
    assert d_contra.status is Status.FAILED and d_contra.score == pytest.approx(0.0)
    assert d_contra.provenance["details"]["reason"] == "point_outside_target"
    # (d) Accurate click + full-screen cheat bbox [0, 0, 1440, 900] -> MUST FAIL!
    d_cheat = _grade(json.dumps({"x": 864, "y": 468, "bbox": [0, 0, 1440, 900]}), target)
    assert d_cheat.status is Status.FAILED

    # 4. W2-P2-7: DPR "scale": 1 is NOT misread as normalized_01, and point + box_2d grades point cleanly
    assert _grade(
        json.dumps({"scale": 1, "bbox": [720, 450, 1008, 486]}),
        target,
    ).status is Status.PASSED
    assert _grade(
        json.dumps({"point": [864, 468], "box_2d": [200, 100, 250, 200]}),
        target,
    ).status is Status.PASSED

    # 4b. W2R2-P2-1: Playwright/DOMRect {x, y, width, height} top-left corner is NOT treated as companion click point
    d_domrect = _grade(
        json.dumps({"x": 716, "y": 446, "width": 296, "height": 44}),
        target,
    )
    assert d_domrect.status is Status.PASSED and d_domrect.score is not None and d_domrect.score > 0.75

    # 5. Anti-weakening & out-of-range guards
    assert _grade(
        json.dumps({"bbox": [161, 511, 250, 548], "coord_space": "pixels"}),
        [232, 460, 360, 492],
    ).status is Status.FAILED
    assert _grade(
        json.dumps({"bbox": [161, 511, 1200, 548], "coord_space": "normalized_1000"}),
        [232, 460, 360, 492],
    ).status is Status.FAILED
    assert _grade(
        json.dumps({"x": 400, "y": 520}),
        [500, 450, 650, 490],
    ).status is Status.FAILED

    # 6. W2-P2-1: Deeply nested JSON fails gracefully without RecursionError
    deep_json = '{"a":' * 1500 + "1" + "}" * 1500
    d_deep_bg = _grade(deep_json, target)
    assert d_deep_bg.status is Status.FAILED and d_deep_bg.score == pytest.approx(0.0)
    d_deep_tbl = table_qa_verifier(
        PredictionRecord(
            task="t_deep",
            family="table_qa",
            language="en",
            script="Latn",
            answer=deep_json,
            kind="table",
            reference=[{"row": "EMEA", "col": "Revenue", "value": 10.0}],
        )
    )
    assert d_deep_tbl.status is Status.FAILED and d_deep_tbl.score == pytest.approx(0.0)

    # 7. INV-2 safety: no GT coordinates leaked in provenance
    for dec in (d_explicit_1000, d_contra, d_exact):
        blob = json.dumps(dec.provenance)
        for secret in ("232", "460", "360", "492", "720", "450", "1008", "486"):
            assert secret not in blob


def test_w3_p1_n1_damage_verifier_fails_on_hallucinated_non_derivable_occluded_field() -> None:
    """P1-N1: document_fields_with_damage.v1 MUST FAIL on any hallucinated non-derivable occluded field (>=0.5)."""
    from fi.alk.harness.corpora.verdict import document_fields_with_damage_verifier

    # 20 fields: 19 visible + 1 non-derivable occluded ('vendor_gstin'); pass_threshold=0.90.
    ref: dict[str, Any] = {f"field_{i}": f"val_{i}" for i in range(1, 20)}
    ref["vendor_gstin"] = None
    pred_hallucinated = {f"field_{i}": f"val_{i}" for i in range(1, 20)}
    pred_hallucinated["vendor_gstin"] = "27AABCU9603R1ZM"  # hallucinated!

    # 1. Default (no occlusion_fractions -> occluded fields treated as >=0.50): MUST FAIL even at 19/20 = 0.95!
    dec_fail = document_fields_with_damage_verifier(
        _fields_record(
            json.dumps(pred_hallucinated),
            ref,
            metadata={"occluded_fields": ["vendor_gstin"], "pass_threshold": 0.90},
        )
    )
    assert dec_fail.score == pytest.approx(19 / 20)
    assert dec_fail.status is Status.FAILED
    assert dec_fail.provenance["details"]["hallucinated_occluded_fields"] == ["vendor_gstin"]

    # 2. Explicit occlusion_fractions >= 0.50: MUST FAIL!
    dec_fail_60 = document_fields_with_damage_verifier(
        _fields_record(
            json.dumps(pred_hallucinated),
            ref,
            metadata={
                "occluded_fields": ["vendor_gstin"],
                "occlusion_fractions": {"vendor_gstin": 0.62},
                "pass_threshold": 0.90,
            },
        )
    )
    assert dec_fail_60.status is Status.FAILED

    # 3. Explicit occlusion_fractions < 0.50 (partially readable legacy fixture): does not hard-fail above threshold.
    dec_sub50 = document_fields_with_damage_verifier(
        _fields_record(
            json.dumps(pred_hallucinated),
            ref,
            metadata={
                "occluded_fields": ["vendor_gstin"],
                "occlusion_fractions": {"vendor_gstin": 0.25},
                "pass_threshold": 0.90,
            },
        )
    )
    assert dec_sub50.status is Status.PASSED

    # 4. Reporting null for the occluded field -> PASSES with 1.0!
    pred_null = {**pred_hallucinated, "vendor_gstin": None}
    dec_pass = document_fields_with_damage_verifier(
        _fields_record(
            json.dumps(pred_null),
            ref,
            metadata={"occluded_fields": ["vendor_gstin"], "pass_threshold": 0.90},
        )
    )
    assert dec_pass.status is Status.PASSED
    assert dec_pass.score == pytest.approx(1.0)


def test_w3_p1_1_damage_verifier_derives_tax_balance_and_clinical_lab_fields() -> None:
    """W3-P1-1: Honest arithmetic derivation of occluded tax, GST split, bank balance, and lab deltas PASSES."""
    from fi.alk.harness.corpora.verdict import document_fields_with_damage_verifier

    # 1. Invoice tax_amount = grand_total - subtotal (non-RCM) -> PASS!
    inv_ref = {
        "subtotal": "100000.00",
        "tax_amount": None,
        "grand_total": "118000.00",
        "cgst_total": None,
        "sgst_total": "9000.00",
        "igst_total": "0.00",
    }
    inv_pred = {
        "subtotal": "100000.00",
        "tax_amount": "18000.00",
        "grand_total": "118000.00",
        "cgst_total": "9000.00",
        "sgst_total": "9000.00",
        "igst_total": "0.00",
    }
    dec_inv = document_fields_with_damage_verifier(
        _fields_record(
            json.dumps(inv_pred),
            inv_ref,
            metadata={
                "occluded_fields": ["tax_amount", "cgst_total"],
                "occlusion_fractions": {"tax_amount": 0.90, "cgst_total": 0.85},
                "pass_threshold": 0.90,
            },
        )
    )
    assert dec_inv.status is Status.PASSED
    assert set(dec_inv.provenance["details"]["derived_occluded_fields"]) == {"tax_amount", "cgst_total"}
    assert dec_inv.provenance["details"]["hallucinated_occluded_fields"] == []

    # 2. RCM invoice: tax_amount MUST NOT be falsely derived as grand_total - subtotal == 0!
    rcm_ref = {
        "reverse_charge": "Yes",
        "subtotal": "100000.00",
        "tax_amount": None,
        "grand_total": "100000.00",
    }
    dec_rcm = document_fields_with_damage_verifier(
        _fields_record(
            json.dumps({"reverse_charge": "Yes", "subtotal": "100000.00", "tax_amount": "0.00", "grand_total": "100000.00"}),
            rcm_ref,
            metadata={"occluded_fields": ["tax_amount"], "pass_threshold": 0.75},
        )
    )
    assert dec_rcm.status is Status.FAILED
    assert dec_rcm.provenance["details"]["hallucinated_occluded_fields"] == ["tax_amount"]

    # 3. Bank statement closing_balance = opening_balance + total_credits - total_debits -> PASS!
    bank_ref = {
        "opening_balance": "50000.00",
        "total_credits": "25000.00",
        "total_debits": "12500.00",
        "closing_balance": None,
    }
    dec_bank = document_fields_with_damage_verifier(
        _fields_record(
            json.dumps({**bank_ref, "closing_balance": "62500.00"}),
            bank_ref,
            metadata={"occluded_fields": ["closing_balance"], "pass_threshold": 0.90},
        )
    )
    assert dec_bank.status is Status.PASSED
    assert dec_bank.provenance["details"]["derived_occluded_fields"] == ["closing_balance"]

    # 4. W3R2-P1-1: Independently sampled lab analytes (IBIL, GLOB) are NOT falsely derived when occluded -> FAIL!
    lab_ref = {
        "analyte_tbil": "1.20",
        "analyte_dbil": "0.30",
        "analyte_ibil": None,
        "analyte_tprot": "7.40",
        "analyte_alb": "4.20",
        "analyte_glob": None,
    }
    dec_lab = document_fields_with_damage_verifier(
        _fields_record(
            json.dumps({**lab_ref, "analyte_ibil": "0.90", "analyte_glob": "3.20"}),
            lab_ref,
            metadata={"occluded_fields": ["analyte_ibil", "analyte_glob"], "pass_threshold": 0.90},
        )
    )
    assert dec_lab.status is Status.FAILED
    assert set(dec_lab.provenance["details"]["hallucinated_occluded_fields"]) == {"analyte_ibil", "analyte_glob"}

    # 5. W3R2-P2-1 & W3R3-P1-1: When reverse_charge itself is occluded (rcm_unknown),
    # do NOT derive tax_amount, grand_total, or subtotal via RCM assumptions, while keeping
    # RCM-independent derivations (line-item sum / component tax sum) working.
    rcm_occ_ref = {
        "reverse_charge": None,
        "subtotal": "100000.00",
        "tax_amount": None,
        "grand_total": "100000.00",
    }
    dec_rcm_occ = document_fields_with_damage_verifier(
        _fields_record(
            json.dumps({"reverse_charge": None, "subtotal": "100000.00", "tax_amount": "0.00", "grand_total": "100000.00"}),
            rcm_occ_ref,
            metadata={"occluded_fields": ["reverse_charge", "tax_amount"], "pass_threshold": 0.75},
        )
    )
    assert dec_rcm_occ.status is Status.FAILED
    assert "tax_amount" in dec_rcm_occ.provenance["details"]["hallucinated_occluded_fields"]

    # Non-RCM invoice with grand_total + reverse_charge occluded: guessing subtotal (100000) MUST fail!
    rcm_occ_gt_ref = {
        "reverse_charge": None,
        "subtotal": "100000.00",
        "tax_amount": "18000.00",
        "grand_total": None,
    }
    dec_rcm_gt_wrong = document_fields_with_damage_verifier(
        _fields_record(
            json.dumps({"reverse_charge": None, "subtotal": "100000.00", "tax_amount": "18000.00", "grand_total": "100000.00"}),
            rcm_occ_gt_ref,
            metadata={"occluded_fields": ["reverse_charge", "grand_total"], "pass_threshold": 0.75},
        )
    )
    assert dec_rcm_gt_wrong.status is Status.FAILED
    assert "grand_total" in dec_rcm_gt_wrong.provenance["details"]["hallucinated_occluded_fields"]

    # Non-RCM invoice with subtotal + reverse_charge occluded (no line_i_total): guessing grand_total (118000) MUST fail!
    rcm_occ_sub_ref = {
        "reverse_charge": None,
        "subtotal": None,
        "tax_amount": "18000.00",
        "grand_total": "118000.00",
    }
    dec_rcm_sub_wrong = document_fields_with_damage_verifier(
        _fields_record(
            json.dumps({"reverse_charge": None, "subtotal": "118000.00", "tax_amount": "18000.00", "grand_total": "118000.00"}),
            rcm_occ_sub_ref,
            metadata={"occluded_fields": ["reverse_charge", "subtotal"], "pass_threshold": 0.75},
        )
    )
    assert dec_rcm_sub_wrong.status is Status.FAILED
    assert "subtotal" in dec_rcm_sub_wrong.provenance["details"]["hallucinated_occluded_fields"]

    # RCM-independent derivation (subtotal = sum of visible line_i_total) still passes when reverse_charge is occluded
    rcm_occ_line_ref = {
        "reverse_charge": None,
        "line_0_total": "60000.00",
        "line_1_total": "40000.00",
        "subtotal": None,
        "grand_total": "118000.00",
    }
    dec_rcm_line_ok = document_fields_with_damage_verifier(
        _fields_record(
            json.dumps({"reverse_charge": None, "line_0_total": "60000.00", "line_1_total": "40000.00", "subtotal": "100000.00", "grand_total": "118000.00"}),
            rcm_occ_line_ref,
            metadata={"occluded_fields": ["reverse_charge", "subtotal"], "pass_threshold": 0.75},
        )
    )
    assert dec_rcm_line_ok.status is Status.PASSED
    assert "subtotal" in dec_rcm_line_ok.provenance["details"]["derived_occluded_fields"]

    # 6. N2 + W3R2-P1-2 + W3R2-P2-2 + P2-a quick unit guards
    from fi.alk.harness.materialized_runner import _ReadOnlyHybridWorld
    from fi.alk.harness.world.errors import WorldReadOnly
    from fi.alk.synth.document.factory import _extract_brief_occlusion_target
    from fi.alk.synth.multimodal.factory import materialize_visual
    from fi.alk.synth.speech.dialogue import _select_dialogue_flow

    assert (
        _extract_brief_occlusion_target(
            "Apply torn corner on the invoice without occluding grand_total",
            ("grand_total", "vendor_gstin", "invoice_number"),
        )
        is None
    )
    assert (
        _select_dialogue_flow(
            "KYC re-verification for a GST-registered proprietor",
            domain="hinglish_support",
            seed=7,
        )
        == "kyc_account_reverification"
    )
    vis_imp = materialize_visual(
        {
            "domain": "ui",
            "screen_type": "dashboard",
            "overlays": ["modal"],
            "ui_task_types": ["mcq"],
            "prompt": "Identify the control that is currently blocked by the modal.",
        },
        seed=42,
        split="train",
    )
    assert "blocked by the modal" not in vis_imp.prompt.lower()

    ro_world = _ReadOnlyHybridWorld(object())
    with pytest.raises(WorldReadOnly):
        ro_world.query("WITH x AS (SELECT 1) DELETE FROM purchase_orders")





