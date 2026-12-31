"""Thin reported-only wrapper around Sarvam AI's vendored ``metrics.py`` (Apache-2.0).

Compliance & grading rule (ported from FineEnvs ``06-multilingual/ocr/.../bench_rewards.py``):
* Benchmark crops are rewarded using the standard corpus OCR CER verifier
  (:func:`~fi.alk.harness.corpora.verdict.ocr_cer_verifier`), so training and evaluation share
  one consistent reward definition across sources.
* This wrapper computes Sarvam's official benchmark CER/WER and runaway-output flags strictly
  for **reporting** against published Sarvam Indic OCR Bench numbers — **NEVER rewarded**.
"""

from __future__ import annotations

from typing import Any

from . import sarvam_indic_ocr_metrics as official

SARVAM_METRICS_REVISION = "84ce7ce447456a92bcbf25f3c0a55d6a5a44a24b"
SARVAM_METRICS_VERSION = SARVAM_METRICS_REVISION[:12]
SARVAM_METRICS_POLICY = f"sarvam-indic-ocr-bench-metrics@{SARVAM_METRICS_VERSION}"


def official_sarvam_metrics(prediction: str, reference: str) -> dict[str, Any]:
    """Compute official Sarvam Indic OCR Bench metrics (**reported only, NEVER rewarded**).

    Returns a numeric/boolean metric dict suitable for diagnostic/leaderboard reporting:
    ``official_cer``, ``official_wer``, ``missing_prediction``, ``loop_or_catastrophic``,
    ``reported_only=True``, and ``policy``.
    """
    if official.is_missing_prediction(prediction):
        return {
            "official_cer": 1.0,
            "official_wer": 1.0,
            "missing_prediction": True,
            "loop_or_catastrophic": False,
            "reported_only": True,
            "policy": SARVAM_METRICS_POLICY,
        }
    gt, pred = official.preprocess(reference, prediction, normalize=True, replace_n=False)
    rates = official.calculate_ocr_metrics(gt, pred)
    looped, _ = official.is_loop_or_catastrophic(reference, prediction)
    return {
        "official_cer": float(rates["cer"]),
        "official_wer": float(rates["wer"]),
        "missing_prediction": False,
        "loop_or_catastrophic": bool(looped),
        "reported_only": True,
        "policy": SARVAM_METRICS_POLICY,
    }


__all__ = [
    "SARVAM_METRICS_POLICY",
    "SARVAM_METRICS_REVISION",
    "SARVAM_METRICS_VERSION",
    "official_sarvam_metrics",
]
