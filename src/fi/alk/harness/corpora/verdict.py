"""Corpus verifier handoff seam: ``PredictionRecord``, ``Verifier`` protocol, and ``exact_match``.

Track C never edits ``terminal_verdict.py``. It builds a :class:`PredictionRecord`, calls a
:data:`Verifier` returning a :class:`~fi.alk.harness.terminal_verdict.Decision`, and attaches a
reference-free :class:`~fi.alk.bench.world_observation.WorldObservation` payload for the rewards
owner. ``PredictionRecord.reference`` is NEVER logged or serialised.
"""

from __future__ import annotations

import json
import math
import re
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, DecimalException
from typing import Any, Literal

from ...bench.world_observation import WorldObservation
from ..terminal_verdict import Decision, Status, scored_decision
from .latex import canonical_latex, grade_latex, normalize_latex
from .layout import score_layout
from .vqa_judge import DescriptiveVqaJudge, JudgeUnavailable

# Seven FLEURS languages written without spaces between words (plan_track_c.md §5).
CER_LANGUAGES: frozenset[str] = frozenset(
    {
        "cmn_hans_cn",
        "yue_hant_hk",
        "ja_jp",
        "th_th",
        "lo_la",
        "my_mm",
        "km_kh",
    }
)

RewardUnit = Literal["script", "cer"]
REWARD_UNITS: tuple[RewardUnit, ...] = ("script", "cer")

_WHITESPACE_RE = re.compile(r"\s+")
_LATLON_PAIR_RE = re.compile(r"(-?\d+(?:\.\d+)?)\s*[,;\s]\s*(-?\d+(?:\.\d+)?)")
DEFAULT_LATLON_PASS_KM = 25.0
ERROR_WEIGHT = 0.8
EXACT_WEIGHT = 0.2
OVERLONG_MIN_CHARS = 1024
OVERLONG_REF_MULTIPLIER = 4


def error_unit_for(
    language: str | None,
    *,
    reward_unit: RewardUnit = "script",
) -> Literal["cer", "wer"]:
    """Return ``'cer'`` for the seven unspaced scripts (or when ``reward_unit='cer'``), else ``'wer'``.

    When ``reward_unit == 'cer'``, character error rate is selected regardless of language
    script (e.g. agglutinative spaced scripts such as Kannada ``kn_in``). Default ``'script'``
    routes the seven unspaced scripts to ``'cer'`` and all others to ``'wer'``.
    """
    if reward_unit not in REWARD_UNITS:
        raise ValueError(f"Unknown reward_unit {reward_unit!r}; expected one of {REWARD_UNITS}")
    if reward_unit == "cer":
        return "cer"
    if language and language.strip().lower() in CER_LANGUAGES:
        return "cer"
    return "wer"


def _levenshtein(seq_a: Sequence[str], seq_b: Sequence[str]) -> int:
    """Two-row Levenshtein edit distance over arbitrary token sequences (stdlib only)."""
    if len(seq_a) < len(seq_b):
        seq_a, seq_b = seq_b, seq_a
    if not seq_b:
        return len(seq_a)
    prev = list(range(len(seq_b) + 1))
    for i, tok_a in enumerate(seq_a, start=1):
        curr = [i]
        for j, tok_b in enumerate(seq_b, start=1):
            cost = 0 if tok_a == tok_b else 1
            curr.append(min(curr[j - 1] + 1, prev[j] + 1, prev[j - 1] + cost))
        prev = curr
    return prev[-1]


def text_error_rate(
    prediction: str,
    reference: str,
    language: str | None = None,
    *,
    reward_unit: RewardUnit = "script",
    case_fold: bool = False,
) -> tuple[float, Literal["cer", "wer"]]:
    """Compute edit-distance error rate and the unit it was measured in.

    * ``reward_unit='script'`` (default): computes CER without whitespace for the seven
      unspaced scripts in :data:`CER_LANGUAGES`, and WER over whitespace-delimited words
      for all other languages.
    * ``reward_unit='cer'``: computes CER regardless of language script. For spaced scripts
      (e.g. ``kn_in``, ``en_us``), collapsed single spaces are preserved so removing word
      boundaries still counts as errors.
    """
    unit = error_unit_for(language, reward_unit=reward_unit)
    pred_norm = normalize_text(prediction, case_fold=case_fold)
    ref_norm = normalize_text(reference, case_fold=case_fold)
    is_unspaced = bool(language and language.strip().lower() in CER_LANGUAGES)

    if unit == "cer":
        if is_unspaced:
            ref_tokens = [c for c in ref_norm if not c.isspace()]
            pred_tokens = [c for c in pred_norm if not c.isspace()]
        else:
            ref_tokens = list(ref_norm)
            pred_tokens = list(pred_norm)
    else:
        ref_tokens = ref_norm.split()
        pred_tokens = pred_norm.split()

    if not ref_tokens:
        raise ValueError("Reference is empty after normalization; cannot score")
    return _levenshtein(pred_tokens, ref_tokens) / len(ref_tokens), unit


def normalize_text(text: str, *, case_fold: bool = False) -> str:
    """Unicode NFC + collapse whitespace + strip (``nfc-whitespace.v1``)."""
    out = _WHITESPACE_RE.sub(" ", unicodedata.normalize("NFC", text)).strip()
    return out.casefold() if case_fold else out


def normalize_asr_text(text: str, family: str = "transcription") -> str:
    """Normalize an ASR transcript before scoring (ported from FineEnvs ``06-multilingual/asr``).

    * ``transcription``: Unicode NFKC, replace every Unicode punctuation char (category ``P*``)
      with a space, casefold, and collapse whitespace.
    * ``verbatim_transcription``: Unicode NFKC and collapse whitespace ONLY (preserving
      capitalization, punctuation, and numerals).
    """
    out = unicodedata.normalize("NFKC", text)
    if family == "transcription":
        out = "".join(" " if unicodedata.category(ch).startswith("P") else ch for ch in out)
        out = out.casefold()
    return " ".join(out.split())


def is_overlong(raw_prediction: str, reference: str) -> bool:
    """Upstream raw-length guard: ``len(raw) > max(1024, 4 * len(reference))``.

    Measured on the **raw** prediction string before normalization or stripping so whitespace
    padding cannot bypass the guard.
    """
    return len(raw_prediction) > max(OVERLONG_MIN_CHARS, OVERLONG_REF_MULTIPLIER * len(reference))


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in kilometres between two WGS-84 coordinates."""
    r = 6371.0088
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlam = math.radians(lon2 - lon1)
    a = (
        math.sin(dphi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(dlam / 2.0) ** 2
    )
    return 2.0 * r * math.asin(min(1.0, math.sqrt(max(0.0, a))))


def _parse_latlon(value: Any) -> tuple[float, float] | None:
    if isinstance(value, Mapping):
        lat = value.get("lat", value.get("latitude"))
        lon = value.get("lon", value.get("lng", value.get("longitude")))
        if isinstance(lat, (int, float)) and isinstance(lon, (int, float)):
            lat_f, lon_f = float(lat), float(lon)
            if -90.0 <= lat_f <= 90.0 and -180.0 <= lon_f <= 180.0:
                return lat_f, lon_f
        return None
    if isinstance(value, (list, tuple)) and len(value) == 2:
        try:
            lat_f, lon_f = float(value[0]), float(value[1])
        except (TypeError, ValueError):
            return None
        if -90.0 <= lat_f <= 90.0 and -180.0 <= lon_f <= 180.0:
            return lat_f, lon_f
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.startswith(("{", "[")):
            try:
                return _parse_latlon(json.loads(text))
            except ValueError:
                pass
        match = _LATLON_PAIR_RE.search(text)
        if match:
            lat_f, lon_f = float(match.group(1)), float(match.group(2))
            if -90.0 <= lat_f <= 90.0 and -180.0 <= lon_f <= 180.0:
                return lat_f, lon_f
    return None


@dataclass(frozen=True)
class PredictionRecord:
    """Grader input for one corpus episode.

    ``reference`` is ``repr=False`` and MUST NEVER be serialised into public output, logs,
    or ``world_state``.
    """

    task: str
    family: str
    language: str | None
    script: str | None
    answer: str
    kind: Literal["text", "choice", "label", "boxes", "latlon", "fields", "number"]
    reference: Any = field(repr=False)
    error_unit: Literal["cer", "wer"] | None = None
    normalization: str = "nfc-whitespace.v1"
    image_size: tuple[int, int] | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)
    reward_unit: RewardUnit = "script"

    def effective_error_unit(self) -> Literal["cer", "wer"]:
        """Resolve scoring unit honouring ``reward_unit='cer'`` over script/task defaults."""
        if self.reward_unit == "cer":
            return "cer"
        if self.reward_unit not in REWARD_UNITS:
            raise ValueError(
                f"Unknown reward_unit {self.reward_unit!r}; expected one of {REWARD_UNITS}"
            )
        if self.error_unit in ("cer", "wer"):
            return self.error_unit
        return error_unit_for(self.language, reward_unit=self.reward_unit)

    def to_public_episode_dict(self) -> dict[str, Any]:
        """Serialisable episode payload for ``world_state.episode`` — NEVER includes ``reference``."""
        payload: dict[str, Any] = {
            "task": self.task,
            "family": self.family,
            "language": self.language,
            "script": self.script,
            "answer": self.answer,
            "kind": self.kind,
            "error_unit": self.error_unit,
            "reward_unit": self.reward_unit,
            "normalization": self.normalization,
        }
        if self.image_size is not None:
            payload["image_size"] = [int(self.image_size[0]), int(self.image_size[1])]
        return payload

    def to_world_observation(self, *, grader_kind: str = "corpus_verifier") -> WorldObservation:
        """Build the Rewards-handoff ``WorldObservation`` envelope (reference strictly excluded)."""
        return WorldObservation(
            world_runtime="corpus_world",
            grader_kind=grader_kind,
            episode=self.to_public_episode_dict(),
        )


Verifier = Callable[[PredictionRecord], Decision]


def exact_match(record: PredictionRecord) -> Decision:
    """Default corpus verifier: NFC + whitespace normalisation, case-folding for choice/label.

    ``latlon`` passes within 25 km (placeholder until the verifier owner ships graded verifiers).
    """
    if record.kind == "latlon":
        pred_ll = _parse_latlon(record.answer)
        ref_ll = _parse_latlon(record.reference)
        if ref_ll is None:
            return Decision(
                status=Status.ERRORED,
                failure_code="verifier_failed",
                failure_detail="the corpus verifier failed",
            )
        if pred_ll is None:
            return Decision(status=Status.FAILED)
        dist_km = haversine_km(pred_ll[0], pred_ll[1], ref_ll[0], ref_ll[1])
        return Decision(
            status=Status.PASSED if dist_km <= DEFAULT_LATLON_PASS_KM else Status.FAILED
        )

    if record.kind == "boxes":
        if record.reference is None:
            return Decision(
                status=Status.ERRORED,
                failure_code="verifier_failed",
                failure_detail="the corpus verifier failed",
            )
        try:
            ref_obj = (
                json.loads(record.reference)
                if isinstance(record.reference, str)
                else record.reference
            )
        except (ValueError, TypeError):
            return Decision(
                status=Status.ERRORED,
                failure_code="verifier_failed",
                failure_detail="the corpus verifier failed",
            )
        if not isinstance(ref_obj, (list, dict)):
            return Decision(
                status=Status.ERRORED,
                failure_code="verifier_failed",
                failure_detail="the corpus verifier failed",
            )
        try:
            pred_obj = json.loads(record.answer)
        except (ValueError, TypeError):
            return Decision(status=Status.FAILED)
        return Decision(status=Status.PASSED if pred_obj == ref_obj else Status.FAILED)

    if record.reference is None:
        return Decision(
            status=Status.ERRORED,
            failure_code="verifier_failed",
            failure_detail="the corpus verifier failed",
        )
    fold = record.kind in ("choice", "label")
    pred_norm = normalize_text(str(record.answer or ""), case_fold=fold)
    ref_norm = normalize_text(str(record.reference), case_fold=fold)
    return Decision(status=Status.PASSED if pred_norm == ref_norm else Status.FAILED)


exact_match.verifier_id = "exact_match.v1"  # type: ignore[attr-defined]


def latex_ocr_verifier(record: PredictionRecord) -> Decision:
    """Graded LaTeX OCR verifier using FineEnvs ``01-latex-ocr`` CER + exact bonus + length guard.

    Returns ``Status.ERRORED`` (ungraded, ``score=None``) when ``record.reference`` is missing
    or empty after normalization. Otherwise returns a graded :class:`Decision` whose ``score``
    is the continuous reward in ``[0.0, 1.0]`` consumed by
    :func:`~fi.alk.harness.terminal_verdict.reward_for`.
    """
    if record.reference is None or not isinstance(record.reference, str):
        return Decision(
            status=Status.ERRORED,
            failure_code="verifier_failed",
            failure_detail="the corpus verifier failed",
        )
    if not canonical_latex(normalize_latex(record.reference)):
        return Decision(
            status=Status.ERRORED,
            failure_code="verifier_failed",
            failure_detail="the corpus verifier failed",
        )
    grade = grade_latex(str(record.answer or ""), record.reference)
    passed = grade.exact_match and grade.length_factor == 1.0
    return scored_decision(
        passed=passed,
        score=grade.reward,
        verifier=verifier_id_of(latex_ocr_verifier),
        gate=(grade.length_factor == 0.0 and not passed),
    )


latex_ocr_verifier.verifier_id = "latex_ocr_cer.v1"  # type: ignore[attr-defined]


def ocr_cer_verifier(record: PredictionRecord) -> Decision:
    """Graded OCR CER verifier (``0.8 * max(0, 1 - cer) + 0.2 * exact`` + raw overlong guard).

    Used for both ``section_ocr`` and ``page_ocr`` (including Sarvam Indic OCR crops, whose
    official Sarvam metrics are reported separately and NEVER rewarded).
    """
    if record.reference is None or not isinstance(record.reference, str):
        return Decision(
            status=Status.ERRORED,
            failure_code="verifier_failed",
            failure_detail="the corpus verifier failed",
        )
    raw_ref = record.reference
    target = normalize_text(raw_ref)
    if not target:
        return Decision(
            status=Status.ERRORED,
            failure_code="verifier_failed",
            failure_detail="the corpus verifier failed",
        )
    raw_pred = str(record.answer or "")
    if is_overlong(raw_pred, raw_ref):
        return scored_decision(
            passed=False,
            score=0.0,
            verifier=verifier_id_of(ocr_cer_verifier),
            gate=True,
        )
    predicted = normalize_text(raw_pred)
    cer = _levenshtein(list(predicted), list(target)) / len(target)
    exact = predicted == target
    reward = ERROR_WEIGHT * max(0.0, 1.0 - cer) + EXACT_WEIGHT * float(exact)
    return scored_decision(
        passed=exact,
        score=reward,
        verifier=verifier_id_of(ocr_cer_verifier),
        provenance={"details": {"error_rate": float(cer), "error_unit": "cer"}},
    )


ocr_cer_verifier.verifier_id = "ocr_cer.v1"  # type: ignore[attr-defined]


def asr_verifier(record: PredictionRecord) -> Decision:
    """Graded ASR verifier for ``transcription``, ``verbatim_transcription``, and ``language_id``.

    Uses ``0.8 * max(0, 1 - err) + 0.2 * exact`` with the raw overlong guard
    (``len(raw) > max(1024, 4 * len(reference))``), family-specific normalization
    (:func:`normalize_asr_text`), and script/manifest-aware error unit
    (:meth:`PredictionRecord.effective_error_unit`).
    """
    if record.reference is None or not isinstance(record.reference, str):
        return Decision(
            status=Status.ERRORED,
            failure_code="verifier_failed",
            failure_detail="the corpus verifier failed",
        )
    raw_ref = record.reference
    raw_pred = str(record.answer or "")
    overlong = is_overlong(raw_pred, raw_ref)

    if record.family == "language_id":
        if not raw_ref.strip():
            return Decision(
                status=Status.ERRORED,
                failure_code="verifier_failed",
                failure_detail="the corpus verifier failed",
            )
        correct = (raw_pred.strip().casefold() == raw_ref.strip().casefold()) and not overlong
        return scored_decision(
            passed=correct,
            score=1.0 if correct else 0.0,
            verifier=verifier_id_of(asr_verifier),
            gate=overlong,
        )

    family = record.family if record.family in ("transcription", "verbatim_transcription") else "transcription"
    ref_norm = normalize_asr_text(raw_ref, family)
    if not ref_norm:
        return Decision(
            status=Status.ERRORED,
            failure_code="verifier_failed",
            failure_detail="the corpus verifier failed",
        )
    unit = record.effective_error_unit()
    is_unspaced = bool(record.language and record.language.strip().lower() in CER_LANGUAGES)
    if unit == "cer":
        if is_unspaced:
            ref_tokens = [c for c in ref_norm if not c.isspace()]
        else:
            ref_tokens = list(ref_norm)
    else:
        ref_tokens = ref_norm.split()

    if not ref_tokens:
        return Decision(
            status=Status.ERRORED,
            failure_code="verifier_failed",
            failure_detail="the corpus verifier failed",
        )
    if overlong:
        return scored_decision(
            passed=False,
            score=0.0,
            verifier=verifier_id_of(asr_verifier),
            gate=True,
        )

    pred_norm = normalize_asr_text(raw_pred, family)
    if unit == "cer":
        if is_unspaced:
            pred_tokens = [c for c in pred_norm if not c.isspace()]
        else:
            pred_tokens = list(pred_norm)
    else:
        pred_tokens = pred_norm.split()

    err = _levenshtein(pred_tokens, ref_tokens) / len(ref_tokens)
    exact = pred_norm == ref_norm
    reward = ERROR_WEIGHT * max(0.0, 1.0 - err) + EXACT_WEIGHT * float(exact)
    return scored_decision(
        passed=exact,
        score=reward,
        verifier=verifier_id_of(asr_verifier),
        provenance={"details": {"error_rate": float(err), "error_unit": unit}},
    )


asr_verifier.verifier_id = "asr_error_rate.v1"  # type: ignore[attr-defined]


def mcq_vqa_verifier(record: PredictionRecord) -> Decision:
    """Multiple-choice VQA verifier: exact uppercase letter match + raw overlong guard."""
    if record.reference is None or not isinstance(record.reference, str):
        return Decision(
            status=Status.ERRORED,
            failure_code="verifier_failed",
            failure_detail="the corpus verifier failed",
        )
    raw_ref = record.reference.strip()
    if not raw_ref:
        return Decision(
            status=Status.ERRORED,
            failure_code="verifier_failed",
            failure_detail="the corpus verifier failed",
        )
    raw_pred = str(record.answer or "")
    overlong = is_overlong(raw_pred, raw_ref)
    exact = (raw_pred.strip() == raw_ref) and not overlong
    return scored_decision(
        passed=exact,
        score=1.0 if exact else 0.0,
        verifier=verifier_id_of(mcq_vqa_verifier),
        gate=overlong,
    )


mcq_vqa_verifier.verifier_id = "mcq_vqa.v1"  # type: ignore[attr-defined]


def layout_detection_verifier(record: PredictionRecord) -> Decision:
    """Document layout detection verifier: class-aware mean F1 over IoU ``0.50:0.05:0.95``.

    Unparseable predictions receive ``Decision(status=Status.FAILED, score=0.0)``.
    Missing or malformed references return ``Status.ERRORED`` (``score=None``).
    """
    if record.reference is None:
        return Decision(
            status=Status.ERRORED,
            failure_code="verifier_failed",
            failure_detail="the corpus verifier failed",
        )
    width: int | None = None
    height: int | None = None
    # Prefer original unscaled image dimensions from task metadata over downscaled door.image_size.
    orig_w = record.metadata.get("image_width")
    orig_h = record.metadata.get("image_height")
    if not (isinstance(orig_w, int) and not isinstance(orig_w, bool) and isinstance(orig_h, int) and not isinstance(orig_h, bool)):
        orig_w = record.metadata.get("page_width")
        orig_h = record.metadata.get("page_height")
    if (
        isinstance(orig_w, int)
        and not isinstance(orig_w, bool)
        and isinstance(orig_h, int)
        and not isinstance(orig_h, bool)
    ):
        width, height = orig_w, orig_h
    elif record.image_size is not None:
        width, height = int(record.image_size[0]), int(record.image_size[1])
    try:
        reward, metrics = score_layout(
            str(record.answer or ""),
            record.reference,
            width=width,
            height=height,
        )
    except (ValueError, TypeError):
        return Decision(
            status=Status.ERRORED,
            failure_code="verifier_failed",
            failure_detail="the corpus verifier failed",
        )
    return scored_decision(
        passed=bool(metrics.get("exact_match")),
        score=reward,
        verifier=verifier_id_of(layout_detection_verifier),
    )


layout_detection_verifier.verifier_id = "layout_detection.v1"  # type: ignore[attr-defined]


def descriptive_vqa_verifier(
    record: PredictionRecord,
    *,
    judge: DescriptiveVqaJudge | None = None,
) -> Decision:
    """Strict 6-boolean reference-based ``descriptive_vqa`` verifier.

    All 6 schema booleans must pass -> ``Status.PASSED, score=1.0``, else ``Status.FAILED, score=0.0``.
    Transport, credential, or schema failures (:class:`JudgeUnavailable`) return
    ``Status.ERRORED, score=None`` per INV-1 (never silently scored as 0).
    """
    if record.reference is None or not isinstance(record.reference, str) or not normalize_text(record.reference):
        return Decision(
            status=Status.ERRORED,
            failure_code="verifier_failed",
            failure_detail="the corpus verifier failed",
        )
    active_judge = judge if judge is not None else DescriptiveVqaJudge()
    question = str(record.metadata.get("question") or record.metadata.get("prompt") or "")
    try:
        reward, metrics = active_judge.score(
            language=str(record.language or "en"),
            question=question,
            reference=record.reference,
            candidate=str(record.answer or ""),
        )
    except JudgeUnavailable:
        return Decision(
            status=Status.ERRORED,
            score=None,
            failure_code="judge_unavailable",
            failure_detail="the descriptive VQA judge is unavailable",
        )
    except (ValueError, TypeError):
        return Decision(
            status=Status.ERRORED,
            score=None,
            failure_code="verifier_failed",
            failure_detail="the corpus verifier failed",
        )
    passed = bool(metrics.get("judge_accepted"))
    return scored_decision(
        passed=passed,
        score=reward,
        verifier=verifier_id_of(descriptive_vqa_verifier),
    )


descriptive_vqa_verifier.verifier_id = "descriptive_vqa.v1"  # type: ignore[attr-defined]


def make_descriptive_vqa_verifier(judge: DescriptiveVqaJudge) -> Verifier:
    """Bind a configured :class:`DescriptiveVqaJudge` into a standard :data:`Verifier`."""

    def _bound(record: PredictionRecord) -> Decision:
        return descriptive_vqa_verifier(record, judge=judge)

    _bound.verifier_id = descriptive_vqa_verifier.verifier_id  # type: ignore[attr-defined]
    return _bound


def multilingual_ocr_verifier(
    record: PredictionRecord,
    *,
    judge: DescriptiveVqaJudge | None = None,
) -> Decision:
    """Dispatch multilingual OCR/VQA grading across all 5 canonical upstream families."""
    if record.family in ("section_ocr", "page_ocr"):
        return ocr_cer_verifier(record)
    if record.family == "mcq_vqa":
        return mcq_vqa_verifier(record)
    if record.family == "layout_detection":
        return layout_detection_verifier(record)
    if record.family == "descriptive_vqa":
        return descriptive_vqa_verifier(record, judge=judge)
    return Decision(
        status=Status.ERRORED,
        score=None,
        failure_code="verifier_failed",
        failure_detail="the corpus verifier failed",
    )


multilingual_ocr_verifier.verifier_id = "multilingual_ocr.v1"  # type: ignore[attr-defined]


def verifier_id_of(verifier: Verifier) -> str:
    return str(getattr(verifier, "verifier_id", None) or getattr(verifier, "__name__", "custom"))


def street_geolocation_verifier(record: PredictionRecord, **kwargs: Any) -> Decision:
    """Delegate to C5 ``geo_session.street_geolocation_verifier`` (avoids circular import)."""
    from .geo_session import street_geolocation_verifier as _geo_verifier

    return _geo_verifier(record, **kwargs)


street_geolocation_verifier.verifier_id = "street_geolocation_haversine.v1"  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# Synthetic modality verifiers (document_fields.v1, numeric_answer.v1)
# ---------------------------------------------------------------------------

_FENCED_BLOCK_RE = re.compile(r"```([a-zA-Z0-9_-]*)\s*\n?(.*?)\n?```", re.DOTALL)
_CURRENCY_PREFIX_RE = re.compile(
    r"^(?:"
    r"US\$|CA\$|A\$|S\$|HK\$|[$€£₹¥₩₽]"
    r"|(?:USD|EUR|GBP|INR|JPY|CAD|AUD|CHF|CNY|RMB|SGD|AED|HKD|NZD|Rs\.?)(?=\s|$|[+\-0-9.(])"
    r")\s*",
    re.IGNORECASE,
)
_CURRENCY_SUFFIX_RE = re.compile(
    r"(?:"
    r"\s*(?:US\$|CA\$|A\$|S\$|HK\$|[$€£₹¥₩₽])"
    r"|\s+(?:USD|EUR|GBP|INR|JPY|CAD|AUD|CHF|CNY|RMB|SGD|AED|HKD|NZD|Rs\.?)"
    r"|(?<=[0-9)])(?:USD|EUR|GBP|INR|JPY|CAD|AUD|CHF|CNY|RMB|SGD|AED|HKD|NZD)"
    r")$",
    re.IGNORECASE,
)
_STRICT_DECIMAL_RE = re.compile(
    r"^[+-]?(?:"
    r"\d{1,3}(?:,\d{3})+(?:\.\d+)?"
    r"|\d{1,2}(?:,\d{2})+,\d{3}(?:\.\d+)?"
    r"|\d+(?:\.\d+)?"
    r"|\.\d+"
    r")(?:[eE][+-]?\d+)?$"
)
_STRICT_INT_RE = re.compile(
    r"^[+-]?(?:"
    r"\d{1,3}(?:,\d{3})+"
    r"|\d{1,2}(?:,\d{2})+,\d{3}"
    r"|\d+"
    r")(?:\.0+)?$"
)
_NON_FINITE_WORD_RE = re.compile(r"^[+-]?(?:nan|inf|infinity)$", re.IGNORECASE)
_PERCENT_SUFFIX_RE = re.compile(r"\s*(?:%|percent|pct)$", re.IGNORECASE)
_ANSWER_PREFIX_RE = re.compile(
    r"^(?:final\s+answer|answer|result|value)\s*[:=]\s*",
    re.IGNORECASE,
)
_TRAILING_PROSE_DELIM_RE = re.compile(r"(?:—|–|;|\s\(|,\s[A-Za-z])")
_DATE_YMD_RE = re.compile(r"^(\d{4})([-/.])(\d{1,2})\2(\d{1,2})$")
_DATE_DMY_MDY_RE = re.compile(r"^(\d{1,2})([-/.])(\d{1,2})\2(\d{4})$")
_DATE_MDY_TEXT_RE = re.compile(
    r"^([A-Za-z]+\.?)[\s-]+(\d{1,2})(?:st|nd|rd|th)?(?:\s*,\s*|[\s-]+)(\d{4})$",
    re.IGNORECASE,
)
_DATE_DMY_TEXT_RE = re.compile(
    r"^(\d{1,2})(?:st|nd|rd|th)?[\s-]+([A-Za-z]+\.?)(?:\s*,\s*|[\s-]+)(\d{4})$",
    re.IGNORECASE,
)
_DATE_YMD_TEXT_RE = re.compile(
    r"^(\d{4})[\s-]+([A-Za-z]+\.?)[\s-]+(\d{1,2})(?:st|nd|rd|th)?$",
    re.IGNORECASE,
)
_MONTH_NAMES: dict[str, int] = {
    "jan": 1,
    "january": 1,
    "feb": 2,
    "february": 2,
    "mar": 3,
    "march": 3,
    "apr": 4,
    "april": 4,
    "may": 5,
    "jun": 6,
    "june": 6,
    "jul": 7,
    "july": 7,
    "aug": 8,
    "august": 8,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "oct": 10,
    "october": 10,
    "nov": 11,
    "november": 11,
    "dec": 12,
    "december": 12,
}
_SUPPORTED_FIELD_TYPES: frozenset[str] = frozenset(
    {"decimal", "currency", "date", "int", "bool", "string"}
)
_BOOL_TRUE_TOKENS: frozenset[str] = frozenset({"true", "yes", "y", "1", "t"})
_BOOL_FALSE_TOKENS: frozenset[str] = frozenset({"false", "no", "n", "0", "f"})
_PERCENT_MODES: frozenset[str] = frozenset({"auto", "fraction", "ratio", "points", "percent"})
_PERCENT_UNITS: frozenset[str] = frozenset({"%", "percent", "pct"})

DEFAULT_NUMERIC_ABS_TOL = 1e-6
DEFAULT_NUMERIC_REL_TOL = 0.01


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant: {token}")


def _strict_json_loads(text: str) -> Any:
    return json.loads(text, parse_constant=_reject_json_constant)


def _parse_json_object(raw: str) -> tuple[dict[str, Any] | None, str | None]:
    """Parse a JSON object from raw text or a fenced markdown block."""
    text = unicodedata.normalize("NFC", raw).strip()
    if not text:
        return None, "empty_answer"

    if text.startswith("{"):
        try:
            obj = _strict_json_loads(text)
        except (ValueError, TypeError):
            pass
        else:
            if isinstance(obj, dict):
                return obj, None
            return None, "expected_json_object"

    fenced = _FENCED_BLOCK_RE.findall(text) if "```" in text else []
    if fenced:
        json_blocks = [body.strip() for lang, body in fenced if lang.strip().lower() == "json"]
        plain_blocks = [body.strip() for lang, body in fenced if not lang.strip()]
        other_blocks = [
            body.strip()
            for lang, body in fenced
            if lang.strip() and lang.strip().lower() != "json"
        ]
        saw_non_dict = False
        for block in (*json_blocks, *plain_blocks, *other_blocks):
            if not block:
                continue
            try:
                obj = _strict_json_loads(block)
            except (ValueError, TypeError):
                continue
            if isinstance(obj, dict):
                return obj, None
            saw_non_dict = True
        if saw_non_dict:
            return None, "expected_json_object"
        return None, "invalid_json"

    try:
        obj = _strict_json_loads(text)
    except (ValueError, TypeError):
        return None, "invalid_json"
    if isinstance(obj, dict):
        return obj, None
    return None, "expected_json_object"


def _parse_decimal(value: Any, *, allow_currency: bool = True) -> Decimal | None:
    """Parse a finite :class:`Decimal` from a numeric value or formatted string."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        return Decimal(str(value))
    if not isinstance(value, str):
        return None

    s = " ".join(unicodedata.normalize("NFC", value).replace("\u2212", "-").split())
    if not s:
        return None

    neg = False
    if s.startswith("(") and s.endswith(")"):
        inner = s[1:-1].strip()
        if not inner or inner.startswith(("+", "-")):
            return None
        neg = True
        s = inner

    if not neg and s.startswith(("+", "-")):
        sign_prefix = s[0]
        rest = s[1:].strip()
        if allow_currency and _CURRENCY_PREFIX_RE.match(rest):
            if sign_prefix == "-":
                neg = True
            s = rest

    if allow_currency:
        s = _CURRENCY_PREFIX_RE.sub("", s, count=1).strip()
        s = _CURRENCY_SUFFIX_RE.sub("", s, count=1).strip()

    if not neg and s.startswith("(") and s.endswith(")"):
        inner = s[1:-1].strip()
        if not inner or inner.startswith(("+", "-")):
            return None
        neg = True
        s = inner
        if allow_currency:
            s = _CURRENCY_PREFIX_RE.sub("", s, count=1).strip()
            s = _CURRENCY_SUFFIX_RE.sub("", s, count=1).strip()

    if neg and s.startswith(("+", "-")):
        return None

    if not _STRICT_DECIMAL_RE.fullmatch(s):
        return None

    try:
        parsed = Decimal(s.replace(",", ""))
    except (DecimalException, ValueError):
        return None
    if not parsed.is_finite():
        return None
    return -parsed if neg else parsed


def _parse_date(value: Any, *, date_order: str | None = None) -> str | None:
    """Normalize unambiguous date representations into canonical ISO ``YYYY-MM-DD``."""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if not isinstance(value, str):
        return None

    text = _WHITESPACE_RE.sub(" ", unicodedata.normalize("NFC", value)).strip()
    if not text:
        return None

    year: int | None = None
    month: int | None = None
    day: int | None = None

    ymd_match = _DATE_YMD_RE.fullmatch(text)
    if ymd_match:
        year = int(ymd_match.group(1))
        month = int(ymd_match.group(3))
        day = int(ymd_match.group(4))
    else:
        dmy_mdy = _DATE_DMY_MDY_RE.fullmatch(text)
        if dmy_mdy:
            a = int(dmy_mdy.group(1))
            b = int(dmy_mdy.group(3))
            year = int(dmy_mdy.group(4))
            if date_order == "dmy":
                day, month = a, b
            elif date_order == "mdy":
                month, day = a, b
            elif a > 12 and 1 <= b <= 12:
                day, month = a, b
            elif b > 12 and 1 <= a <= 12:
                month, day = a, b
            elif a == b and 1 <= a <= 12:
                month, day = a, b
            else:
                return None
        else:
            mdy_text = _DATE_MDY_TEXT_RE.fullmatch(text)
            if mdy_text:
                month = _MONTH_NAMES.get(mdy_text.group(1).rstrip(".").lower())
                day = int(mdy_text.group(2))
                year = int(mdy_text.group(3))
            else:
                dmy_text = _DATE_DMY_TEXT_RE.fullmatch(text)
                if dmy_text:
                    day = int(dmy_text.group(1))
                    month = _MONTH_NAMES.get(dmy_text.group(2).rstrip(".").lower())
                    year = int(dmy_text.group(3))
                else:
                    ymd_text = _DATE_YMD_TEXT_RE.fullmatch(text)
                    if ymd_text:
                        year = int(ymd_text.group(1))
                        month = _MONTH_NAMES.get(ymd_text.group(2).rstrip(".").lower())
                        day = int(ymd_text.group(3))

    if year is None or month is None or day is None:
        return None
    try:
        return date(year, month, day).isoformat()
    except ValueError:
        return None


def _parse_int(value: Any) -> int | None:
    """Canonical integer parse (rejects bools and non-integral floats)."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            return None
        return int(value)
    if isinstance(value, Decimal):
        try:
            if not value.is_finite() or value != value.to_integral_value():
                return None
            return int(value)
        except (DecimalException, OverflowError, ValueError):
            return None
    if not isinstance(value, str):
        return None

    s = " ".join(unicodedata.normalize("NFC", value).replace("\u2212", "-").split())
    if not s or not _STRICT_INT_RE.fullmatch(s):
        return None
    cleaned = s.replace(",", "")
    if "." in cleaned:
        cleaned = cleaned.split(".", 1)[0]
    try:
        return int(cleaned)
    except ValueError:
        return None


def _parse_bool(value: Any) -> bool | None:
    """Canonical boolean parse."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        if value == 1:
            return True
        if value == 0:
            return False
        return None
    if isinstance(value, str):
        tok = normalize_text(value, case_fold=True)
        if tok in _BOOL_TRUE_TOKENS:
            return True
        if tok in _BOOL_FALSE_TOKENS:
            return False
    return None


def _parse_non_negative_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(out) or out < 0.0:
        return None
    return out


def _infer_field_type(ref_value: Any) -> str:
    if isinstance(ref_value, bool):
        return "bool"
    if isinstance(ref_value, int):
        return "int"
    if isinstance(ref_value, (float, Decimal)):
        return "decimal"
    if isinstance(ref_value, (date, datetime)):
        return "date"
    return "string"


def _compare_document_field(
    pred_value: Any,
    ref_value: Any,
    *,
    field_type: str,
    case_sensitive: bool,
    date_order: str | None,
    abs_tol: Decimal | None,
    rel_tol: Decimal | None,
) -> tuple[bool, bool]:
    """Compare one document field. Returns ``(matched, reference_valid)``."""
    if ref_value is None:
        return (pred_value is None), True

    if field_type in ("decimal", "currency"):
        ref_dec = _parse_decimal(ref_value, allow_currency=True)
        if ref_dec is None:
            return False, False
        pred_dec = _parse_decimal(pred_value, allow_currency=True)
        if pred_dec is None:
            return False, True
        if abs_tol is None and rel_tol is None:
            try:
                return (pred_dec == ref_dec), True
            except (DecimalException, OverflowError):
                return False, True
        a_tol = abs_tol if abs_tol is not None else Decimal("0")
        r_tol = rel_tol if rel_tol is not None else Decimal("0")
        try:
            tol = max(a_tol, r_tol * abs(ref_dec))
        except (DecimalException, OverflowError):
            return False, False
        try:
            return (abs(pred_dec - ref_dec) <= tol), True
        except (DecimalException, OverflowError):
            return False, True

    if field_type == "date":
        ref_date = _parse_date(ref_value, date_order=date_order)
        if ref_date is None:
            return False, False
        pred_date = _parse_date(pred_value, date_order=date_order)
        if pred_date is None:
            return False, True
        return (pred_date == ref_date), True

    if field_type == "int":
        ref_int = _parse_int(ref_value)
        if ref_int is None:
            return False, False
        pred_int = _parse_int(pred_value)
        if pred_int is None:
            return False, True
        return (pred_int == ref_int), True

    if field_type == "bool":
        ref_bool = _parse_bool(ref_value)
        if ref_bool is None:
            return False, False
        pred_bool = _parse_bool(pred_value)
        if pred_bool is None:
            return False, True
        return (pred_bool == ref_bool), True

    # Default: "string"
    if isinstance(ref_value, (list, dict)):
        return (pred_value == ref_value), True
    if pred_value is None or isinstance(pred_value, (bool, list, dict)):
        return False, True
    if isinstance(pred_value, float) and not math.isfinite(pred_value):
        return False, True
    ref_norm = normalize_text(str(ref_value), case_fold=not case_sensitive)
    pred_norm = normalize_text(str(pred_value), case_fold=not case_sensitive)
    return (pred_norm == ref_norm), True


def _verifier_error() -> Decision:
    return Decision(
        status=Status.ERRORED,
        failure_code="verifier_failed",
        failure_detail="the corpus verifier failed",
    )


def document_fields_verifier(record: PredictionRecord, **kwargs: Any) -> Decision:
    """Type-aware structured document field extraction verifier (``document_fields.v1``).

    Parses a JSON object from ``record.answer`` (raw or fenced markdown block) and compares
    each reference field using optional ``field_types`` metadata (``decimal``, ``currency``,
    ``date``, ``int``, ``bool``, ``string``). ``record.reference`` values are NEVER exposed
    in public decision provenance or details.
    """
    meta = record.metadata or {}

    raw_ref = record.reference
    if raw_ref is None:
        return _verifier_error()
    if isinstance(raw_ref, str):
        try:
            raw_ref = _strict_json_loads(raw_ref)
        except (ValueError, TypeError):
            return _verifier_error()
    if not isinstance(raw_ref, Mapping) or len(raw_ref) == 0:
        return _verifier_error()

    raw_field_types = kwargs.get("field_types", meta.get("field_types"))
    field_types: dict[str, str] = {}
    if raw_field_types is not None:
        if not isinstance(raw_field_types, Mapping):
            return _verifier_error()
        for key, ftype in raw_field_types.items():
            if not isinstance(ftype, str):
                return _verifier_error()
            norm_type = ftype.strip().lower()
            if norm_type not in _SUPPORTED_FIELD_TYPES:
                return _verifier_error()
            field_types[str(key)] = norm_type

    case_sensitive = bool(kwargs.get("case_sensitive", meta.get("case_sensitive", False)))

    raw_date_order = kwargs.get("date_order", meta.get("date_order"))
    date_order: str | None = None
    if raw_date_order is not None:
        if not isinstance(raw_date_order, str):
            return _verifier_error()
        norm_order = raw_date_order.strip().lower()
        if norm_order not in ("dmy", "mdy"):
            return _verifier_error()
        date_order = norm_order

    raw_abs_tol = kwargs.get("abs_tol", meta.get("abs_tol"))
    raw_rel_tol = kwargs.get("rel_tol", meta.get("rel_tol"))
    abs_tol_dec: Decimal | None = None
    rel_tol_dec: Decimal | None = None
    if raw_abs_tol is not None:
        abs_tol_f = _parse_non_negative_float(raw_abs_tol)
        if abs_tol_f is None:
            return _verifier_error()
        abs_tol_dec = Decimal(str(abs_tol_f))
    if raw_rel_tol is not None:
        rel_tol_f = _parse_non_negative_float(raw_rel_tol)
        if rel_tol_f is None:
            return _verifier_error()
        rel_tol_dec = Decimal(str(rel_tol_f))

    raw_threshold = kwargs.get("pass_threshold", meta.get("pass_threshold"))
    if raw_threshold is None:
        pass_threshold = 1.0
    else:
        if isinstance(raw_threshold, bool):
            return _verifier_error()
        try:
            pass_threshold = float(raw_threshold)
        except (TypeError, ValueError):
            return _verifier_error()
        if not math.isfinite(pass_threshold) or not (0.0 < pass_threshold <= 1.0):
            return _verifier_error()

    # Validate reference values upfront so malformed references always return ERRORED.
    ref_items = [(str(k), v) for k, v in raw_ref.items()]
    resolved_types: dict[str, str] = {}
    for key, ref_val in ref_items:
        ftype = field_types.get(key) or _infer_field_type(ref_val)
        resolved_types[key] = ftype
        _, ref_ok = _compare_document_field(
            None,
            ref_val,
            field_type=ftype,
            case_sensitive=case_sensitive,
            date_order=date_order,
            abs_tol=abs_tol_dec,
            rel_tol=rel_tol_dec,
        )
        if not ref_ok:
            return _verifier_error()

    total_fields = len(ref_items)
    pred_obj, parse_err = _parse_json_object(str(record.answer or ""))
    if pred_obj is None:
        return scored_decision(
            passed=False,
            score=0.0,
            verifier=verifier_id_of(document_fields_verifier),
            threshold=pass_threshold,
            provenance={
                "details": {
                    "parsed_ok": False,
                    "reason": parse_err or "invalid_json",
                    "matched_fields": 0,
                    "total_fields": total_fields,
                    "field_matches": {key: False for key, _ in ref_items},
                }
            },
        )

    field_matches: dict[str, bool] = {}
    matched_fields = 0
    for key, ref_val in ref_items:
        if key not in pred_obj:
            field_matches[key] = False
            continue
        matched, _ = _compare_document_field(
            pred_obj[key],
            ref_val,
            field_type=resolved_types[key],
            case_sensitive=case_sensitive,
            date_order=date_order,
            abs_tol=abs_tol_dec,
            rel_tol=rel_tol_dec,
        )
        field_matches[key] = matched
        if matched:
            matched_fields += 1

    score = max(0.0, min(1.0, matched_fields / total_fields))
    passed = (matched_fields == total_fields) if pass_threshold >= 1.0 else (score >= pass_threshold)
    return scored_decision(
        passed=passed,
        score=score,
        verifier=verifier_id_of(document_fields_verifier),
        threshold=pass_threshold,
        provenance={
            "details": {
                "parsed_ok": True,
                "matched_fields": matched_fields,
                "total_fields": total_fields,
                "field_matches": field_matches,
            }
        },
    )


document_fields_verifier.verifier_id = "document_fields.v1"  # type: ignore[attr-defined]


_UNREADABLE_FIELD_SENTINELS: frozenset[str] = frozenset(
    {
        "",
        "null",
        "none",
        "n/a",
        "na",
        "unreadable",
        "illegible",
        "redacted",
        "damaged",
        "torn",
        "missing",
        "occluded",
        "[redacted]",
        "[unreadable]",
    }
)


def _is_unreadable_prediction(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return value.strip().lower() in _UNREADABLE_FIELD_SENTINELS
    return False


def document_fields_with_damage_verifier(record: PredictionRecord, **kwargs: Any) -> Decision:
    """Damage-aware structured document field extraction verifier (``document_fields_with_damage.v1``).

    Behaves identically to ``document_fields.v1`` for every readable (non-null) reference field,
    while explicitly grading occluded/torn/redacted fields whose ground-truth value is ``None``:
    predictions match when they report ``null`` (or a standard unreadable/redacted sentinel) and
    fail if the model hallucinates a value for destroyed text.
    """
    meta = record.metadata or {}
    raw_ref = record.reference
    if raw_ref is None:
        return _verifier_error()
    if isinstance(raw_ref, str):
        try:
            raw_ref = _strict_json_loads(raw_ref)
        except (ValueError, TypeError):
            return _verifier_error()
    if not isinstance(raw_ref, Mapping) or len(raw_ref) == 0:
        return _verifier_error()

    raw_field_types = kwargs.get("field_types", meta.get("field_types"))
    field_types: dict[str, str] = {}
    if raw_field_types is not None:
        if not isinstance(raw_field_types, Mapping):
            return _verifier_error()
        for key, ftype in raw_field_types.items():
            if not isinstance(ftype, str):
                return _verifier_error()
            norm_type = ftype.strip().lower()
            if norm_type not in _SUPPORTED_FIELD_TYPES:
                return _verifier_error()
            field_types[str(key)] = norm_type

    case_sensitive = bool(kwargs.get("case_sensitive", meta.get("case_sensitive", False)))
    raw_date_order = kwargs.get("date_order", meta.get("date_order"))
    date_order: str | None = None
    if raw_date_order is not None:
        if not isinstance(raw_date_order, str):
            return _verifier_error()
        norm_order = raw_date_order.strip().lower()
        if norm_order not in ("dmy", "mdy"):
            return _verifier_error()
        date_order = norm_order

    raw_abs_tol = kwargs.get("abs_tol", meta.get("abs_tol"))
    raw_rel_tol = kwargs.get("rel_tol", meta.get("rel_tol"))
    abs_tol_dec: Decimal | None = None
    rel_tol_dec: Decimal | None = None
    if raw_abs_tol is not None:
        abs_tol_f = _parse_non_negative_float(raw_abs_tol)
        if abs_tol_f is None:
            return _verifier_error()
        abs_tol_dec = Decimal(str(abs_tol_f))
    if raw_rel_tol is not None:
        rel_tol_f = _parse_non_negative_float(raw_rel_tol)
        if rel_tol_f is None:
            return _verifier_error()
        rel_tol_dec = Decimal(str(rel_tol_f))

    raw_threshold = kwargs.get("pass_threshold", meta.get("pass_threshold"))
    if raw_threshold is None:
        pass_threshold = 1.0
    else:
        if isinstance(raw_threshold, bool):
            return _verifier_error()
        try:
            pass_threshold = float(raw_threshold)
        except (TypeError, ValueError):
            return _verifier_error()
        if not math.isfinite(pass_threshold) or not (0.0 < pass_threshold <= 1.0):
            return _verifier_error()

    occluded_meta = set(str(k) for k in (kwargs.get("occluded_fields") or meta.get("occluded_fields") or ()))
    ref_items = [(str(k), v) for k, v in raw_ref.items()]
    resolved_types: dict[str, str] = {}
    occluded_keys: set[str] = set()
    for key, ref_val in ref_items:
        if ref_val is None or key in occluded_meta:
            occluded_keys.add(key)
            continue
        ftype = field_types.get(key) or _infer_field_type(ref_val)
        resolved_types[key] = ftype
        _, ref_ok = _compare_document_field(
            None,
            ref_val,
            field_type=ftype,
            case_sensitive=case_sensitive,
            date_order=date_order,
            abs_tol=abs_tol_dec,
            rel_tol=rel_tol_dec,
        )
        if not ref_ok:
            return _verifier_error()

    total_fields = len(ref_items)
    pred_obj, parse_err = _parse_json_object(str(record.answer or ""))
    if pred_obj is None:
        return scored_decision(
            passed=False,
            score=0.0,
            verifier=verifier_id_of(document_fields_with_damage_verifier),
            threshold=pass_threshold,
            provenance={
                "details": {
                    "parsed_ok": False,
                    "reason": parse_err or "invalid_json",
                    "matched_fields": 0,
                    "total_fields": total_fields,
                    "field_matches": {key: False for key, _ in ref_items},
                    "occluded_fields": sorted(occluded_keys),
                }
            },
        )

    field_matches: dict[str, bool] = {}
    hallucinated_occluded: list[str] = []
    matched_fields = 0
    for key, ref_val in ref_items:
        if key in occluded_keys:
            if key not in pred_obj or _is_unreadable_prediction(pred_obj[key]):
                field_matches[key] = True
                matched_fields += 1
            else:
                field_matches[key] = False
                hallucinated_occluded.append(key)
            continue
        if key not in pred_obj:
            field_matches[key] = False
            continue
        matched, _ = _compare_document_field(
            pred_obj[key],
            ref_val,
            field_type=resolved_types[key],
            case_sensitive=case_sensitive,
            date_order=date_order,
            abs_tol=abs_tol_dec,
            rel_tol=rel_tol_dec,
        )
        field_matches[key] = matched
        if matched:
            matched_fields += 1

    score = max(0.0, min(1.0, matched_fields / total_fields))
    passed = (matched_fields == total_fields) if pass_threshold >= 1.0 else (score >= pass_threshold)
    return scored_decision(
        passed=passed,
        score=score,
        verifier=verifier_id_of(document_fields_with_damage_verifier),
        threshold=pass_threshold,
        provenance={
            "details": {
                "parsed_ok": True,
                "matched_fields": matched_fields,
                "total_fields": total_fields,
                "field_matches": field_matches,
                "occluded_fields": sorted(occluded_keys),
                "hallucinated_occluded_fields": sorted(hallucinated_occluded),
            }
        },
    )


document_fields_with_damage_verifier.verifier_id = "document_fields_with_damage.v1"  # type: ignore[attr-defined]


def _parse_numeric_token(
    text: str,
    *,
    expected_unit: str | None = None,
) -> tuple[float | None, bool, str | None]:
    """Parse one standalone numeric token with optional currency, unit, or ``%``.

    Returns ``(value, is_percent, fail_reason)``.
    """
    s = " ".join(unicodedata.normalize("NFC", text).replace("\u2212", "-").split())
    if not s:
        return None, False, "empty_answer"

    if _NON_FINITE_WORD_RE.fullmatch(s):
        return None, False, "non_finite"

    # Strip a single trailing sentence period (e.g. "42.5." or "42.5%.").
    if s.endswith(".") and not s.endswith(".."):
        stem = s[:-1]
        if stem and (
            stem[-1] == "%"
            or stem[-1].isalpha()
            or "." in stem
            or stem[-1].isdigit()
        ):
            s = stem.strip()

    is_percent = False
    pct_match = _PERCENT_SUFFIX_RE.search(s)
    if pct_match:
        is_percent = True
        s = s[: pct_match.start()].strip()

    if expected_unit:
        unit_clean = expected_unit.strip()
        if unit_clean and unit_clean.lower() not in _PERCENT_UNITS:
            unit_re = re.compile(
                rf"(?:\s+|(?<=[0-9)])){re.escape(unit_clean)}$",
                re.IGNORECASE,
            )
            s = unit_re.sub("", s, count=1).strip()

    if not s:
        return None, False, "invalid_number"
    if _NON_FINITE_WORD_RE.fullmatch(s):
        return None, False, "non_finite"

    dec = _parse_decimal(s, allow_currency=True)
    if dec is None:
        return None, False, "invalid_number"

    try:
        val_f = float(dec)
    except OverflowError:
        return None, False, "non_finite"
    if not math.isfinite(val_f):
        return None, False, "non_finite"
    return val_f, is_percent, None


def _parse_scalar_numeric_text(
    text: str,
    *,
    expected_unit: str | None = None,
) -> tuple[float | None, bool, str | None]:
    """Parse a non-JSON text string containing a numeric answer, failing closed on ambiguity."""
    s = unicodedata.normalize("NFC", text).strip()
    if not s:
        return None, False, "empty_answer"

    if len(s) >= 2 and s[0] == "`" and s[-1] == "`" and "`" not in s[1:-1]:
        s = s[1:-1].strip()

    lines = [ln.strip() for ln in s.splitlines() if ln.strip()]
    if len(lines) > 1:
        labeled = [ln for ln in lines if _ANSWER_PREFIX_RE.match(ln)]
        if len(labeled) == 1:
            s = labeled[0]
        elif len(labeled) > 1:
            return None, False, "ambiguous_answer"
        else:
            first_val, first_pct, _ = _parse_numeric_token(lines[0], expected_unit=expected_unit)
            if first_val is not None:
                return first_val, first_pct, None
            return None, False, "ambiguous_answer"

    s = " ".join(_ANSWER_PREFIX_RE.sub("", s, count=1).split())
    if not s:
        return None, False, "empty_answer"

    val, is_pct, err = _parse_numeric_token(s, expected_unit=expected_unit)
    if val is not None or err == "non_finite":
        return val, is_pct, err

    # Allow clearly delimited trailing prose (e.g. "42.5 (rounded)", "42.5 — total", "42.5; net").
    # Single linear search on whitespace-collapsed text avoids backtracking ReDoS.
    delim_match = _TRAILING_PROSE_DELIM_RE.search(s)
    if delim_match and delim_match.start() > 0:
        lead = s[: delim_match.start()].strip()
        val, is_pct, err = _parse_numeric_token(lead, expected_unit=expected_unit)
        if val is not None or err == "non_finite":
            return val, is_pct, err

    return None, False, "invalid_number"


def _extract_numeric_answer(
    raw_answer: Any,
    *,
    expected_unit: str | None = None,
) -> tuple[float | None, bool, str | None]:
    """Extract a finite float from ``record.answer`` (JSON object or formatted scalar text)."""
    if isinstance(raw_answer, bool) or raw_answer is None:
        return None, False, "invalid_number"
    if isinstance(raw_answer, (int, float, Decimal)):
        try:
            val_f = float(raw_answer)
        except OverflowError:
            return None, False, "non_finite"
        if not math.isfinite(val_f):
            return None, False, "non_finite"
        return val_f, False, None

    text = unicodedata.normalize("NFC", str(raw_answer)).strip()
    if not text:
        return None, False, "empty_answer"

    # Check raw JSON object or fenced JSON block first.
    fenced = _FENCED_BLOCK_RE.findall(text) if "```" in text else []
    is_json_candidate = text.startswith("{") or any(
        body.strip().startswith("{") for _, body in fenced
    )
    if is_json_candidate:
        obj, err = _parse_json_object(text)
        if obj is None:
            return None, False, err or "invalid_json"
        if "answer" in obj:
            inner = obj["answer"]
        elif "value" in obj:
            inner = obj["value"]
        else:
            return None, False, "missing_answer_key"
        if isinstance(inner, bool) or inner is None or isinstance(inner, (list, dict)):
            return None, False, "invalid_number"
        if isinstance(inner, (int, float)):
            val_f = float(inner)
            if not math.isfinite(val_f):
                return None, False, "non_finite"
            return val_f, False, None
        return _parse_scalar_numeric_text(str(inner), expected_unit=expected_unit)

    return _parse_scalar_numeric_text(text, expected_unit=expected_unit)


def _error_magnitude_bucket(abs_err: float, rel_err: float, *, passed: bool) -> str:
    if abs_err == 0.0:
        return "exact"
    if passed:
        return "within_tolerance"
    if rel_err <= 0.05:
        return "small"
    if rel_err <= 0.25:
        return "moderate"
    if rel_err <= 1.0:
        return "large"
    return "very_large"


def numeric_answer_verifier(record: PredictionRecord, **kwargs: Any) -> Decision:
    """Tolerance-based numeric answer verifier (``numeric_answer.v1``).

    Extracts a finite numeric value from ``record.answer`` (raw numbers, JSON ``{"answer": ...}``,
    percentages, currencies, scientific notation, or clearly delimited trailing prose) and
    compares against ``record.reference`` using ``abs_tol`` (default ``1e-6``) and ``rel_tol``
    (default ``0.01``). Fails closed on ambiguous, non-numeric, or non-finite answers and
    NEVER leaks ``record.reference`` in public decision details.
    """
    meta = record.metadata or {}

    abs_tol = _parse_non_negative_float(
        kwargs.get("abs_tol", meta.get("abs_tol", DEFAULT_NUMERIC_ABS_TOL))
    )
    rel_tol = _parse_non_negative_float(
        kwargs.get("rel_tol", meta.get("rel_tol", DEFAULT_NUMERIC_REL_TOL))
    )
    if abs_tol is None or rel_tol is None:
        return _verifier_error()

    raw_unit = kwargs.get("unit", meta.get("unit"))
    if raw_unit is not None and not isinstance(raw_unit, str):
        return _verifier_error()
    expected_unit = raw_unit.strip() if isinstance(raw_unit, str) and raw_unit.strip() else None

    raw_pct_mode = kwargs.get("percent_mode", meta.get("percent_mode", "auto"))
    if not isinstance(raw_pct_mode, str):
        return _verifier_error()
    percent_mode = raw_pct_mode.strip().lower()
    if percent_mode not in _PERCENT_MODES:
        return _verifier_error()

    graded = bool(kwargs.get("graded", meta.get("graded", False)))

    # Parse and validate reference (fail with ERRORED if missing/non-finite/unparseable).
    raw_ref = record.reference
    if isinstance(raw_ref, bool) or raw_ref is None:
        return _verifier_error()
    if isinstance(raw_ref, (int, float, Decimal)):
        try:
            ref_val = float(raw_ref)
        except OverflowError:
            return _verifier_error()
        if not math.isfinite(ref_val):
            return _verifier_error()
        ref_is_pct = False
    elif isinstance(raw_ref, str):
        parsed_ref, ref_is_pct, _ = _parse_numeric_token(raw_ref, expected_unit=expected_unit)
        if parsed_ref is None:
            return _verifier_error()
        ref_val = parsed_ref
    else:
        return _verifier_error()

    pred_val, pred_is_pct, fail_reason = _extract_numeric_answer(
        record.answer,
        expected_unit=expected_unit,
    )
    if pred_val is None:
        return scored_decision(
            passed=False,
            score=0.0,
            verifier=verifier_id_of(numeric_answer_verifier),
            provenance={
                "details": {
                    "parsed_ok": False,
                    "within_tolerance": False,
                    "error_magnitude": "unparseable",
                    "reason": fail_reason or "invalid_number",
                }
            },
        )

    # Normalize percent scale consistently.
    if percent_mode in ("fraction", "ratio"):
        if pred_is_pct:
            pred_val /= 100.0
        if ref_is_pct:
            ref_val /= 100.0
    elif percent_mode in ("points", "percent"):
        pass
    else:
        # "auto": if task unit is "%", compare in percentage points;
        # otherwise if exactly one side carries "%", convert that side to fraction.
        unit_is_pct = bool(expected_unit and expected_unit.lower() in _PERCENT_UNITS)
        if not unit_is_pct and (pred_is_pct != ref_is_pct):
            if pred_is_pct:
                pred_val /= 100.0
            else:
                ref_val /= 100.0

    abs_err = abs(pred_val - ref_val)
    tol = max(abs_tol, rel_tol * abs(ref_val))
    passed = abs_err <= tol

    if abs_err == 0.0:
        rel_err = 0.0
    elif ref_val != 0.0:
        rel_err = abs_err / abs(ref_val)
    else:
        rel_err = abs_err

    if passed:
        score = 1.0
    elif graded:
        score = min(0.999999, max(0.0, 1.0 - min(1.0, rel_err)))
    else:
        score = 0.0

    bucket = _error_magnitude_bucket(abs_err, rel_err, passed=passed)
    return scored_decision(
        passed=passed,
        score=score,
        verifier=verifier_id_of(numeric_answer_verifier),
        provenance={
            "details": {
                "parsed_ok": True,
                "within_tolerance": passed,
                "error_magnitude": bucket,
            }
        },
    )


numeric_answer_verifier.verifier_id = "numeric_answer.v1"  # type: ignore[attr-defined]


def synthetic_dispatch_verifier(record: PredictionRecord, **kwargs: Any) -> Decision:
    """Per-task dispatch verifier for mixed-verifier synthetic corpora (``synthetic_dispatch.v1``).

    Reads ``record.metadata["verifier_id"]``, refuses recursive or unknown verifier IDs with a
    static ``Status.ERRORED`` decision (never leaking ``record.reference``), and delegates to
    the registered verifier callable.
    """
    meta = record.metadata if isinstance(record.metadata, Mapping) else {}
    raw_target = meta.get("verifier_id")
    if not isinstance(raw_target, str) or not raw_target.strip():
        return Decision(
            status=Status.ERRORED,
            failure_code="verifier_failed",
            failure_detail="missing per-task verifier_id for synthetic dispatch",
        )
    target_id = raw_target.strip()
    if target_id == "synthetic_dispatch.v1":
        return Decision(
            status=Status.ERRORED,
            failure_code="verifier_failed",
            failure_detail="recursive synthetic_dispatch.v1 verifier is not allowed",
        )
    try:
        target_verifier = resolve_verifier(target_id)
    except KeyError:
        return Decision(
            status=Status.ERRORED,
            failure_code="verifier_failed",
            failure_detail="unknown per-task verifier_id for synthetic dispatch",
        )
    if target_verifier is synthetic_dispatch_verifier:
        return Decision(
            status=Status.ERRORED,
            failure_code="verifier_failed",
            failure_detail="recursive synthetic_dispatch.v1 verifier is not allowed",
        )
    if kwargs:
        return target_verifier(record, **kwargs)
    return target_verifier(record)


synthetic_dispatch_verifier.verifier_id = "synthetic_dispatch.v1"  # type: ignore[attr-defined]


VERIFIER_REGISTRY: dict[str, Verifier] = {
    "exact_match": exact_match,
    "exact_match.v1": exact_match,
    "street_geolocation_haversine.v1": street_geolocation_verifier,
    "latex_ocr_cer.v1": latex_ocr_verifier,
    "asr_error_rate.v1": asr_verifier,
    "fleurs_asr.v1": asr_verifier,
    "ocr_cer.v1": ocr_cer_verifier,
    "sarvam_ocr.v1": ocr_cer_verifier,
    "mcq_vqa.v1": mcq_vqa_verifier,
    "layout_detection.v1": layout_detection_verifier,
    "layout_detection_f1.v1": layout_detection_verifier,
    "descriptive_vqa.v1": descriptive_vqa_verifier,
    "multilingual_ocr.v1": multilingual_ocr_verifier,
    "document_fields.v1": document_fields_verifier,
    "document_fields_with_damage.v1": document_fields_with_damage_verifier,
    "numeric_answer.v1": numeric_answer_verifier,
    "synthetic_dispatch.v1": synthetic_dispatch_verifier,
}


def resolve_verifier(verifier_id: str | None) -> Verifier:
    """Resolve a sealed ``verifier_id`` string into its corpus :data:`Verifier` callable.

    Falls back to :func:`exact_match` only when ``verifier_id`` is ``None`` or empty; raises
    :class:`KeyError` on unknown non-empty IDs so misconfigured bundles fail loud.
    """
    if verifier_id is None:
        return exact_match
    key = str(verifier_id).strip()
    if not key:
        return exact_match
    resolved = VERIFIER_REGISTRY.get(key)
    if resolved is None:
        raise KeyError(
            f"unknown corpus verifier_id {key!r}; supported: {sorted(VERIFIER_REGISTRY)}"
        )
    return resolved


__all__ = [
    "CER_LANGUAGES",
    "DEFAULT_LATLON_PASS_KM",
    "DEFAULT_NUMERIC_ABS_TOL",
    "DEFAULT_NUMERIC_REL_TOL",
    "ERROR_WEIGHT",
    "EXACT_WEIGHT",
    "OVERLONG_MIN_CHARS",
    "OVERLONG_REF_MULTIPLIER",
    "REWARD_UNITS",
    "VERIFIER_REGISTRY",
    "PredictionRecord",
    "RewardUnit",
    "Verifier",
    "asr_verifier",
    "descriptive_vqa_verifier",
    "document_fields_verifier",
    "document_fields_with_damage_verifier",
    "error_unit_for",
    "exact_match",
    "haversine_km",
    "is_overlong",
    "latex_ocr_verifier",
    "layout_detection_verifier",
    "make_descriptive_vqa_verifier",
    "mcq_vqa_verifier",
    "multilingual_ocr_verifier",
    "normalize_asr_text",
    "normalize_text",
    "numeric_answer_verifier",
    "ocr_cer_verifier",
    "resolve_verifier",
    "street_geolocation_verifier",
    "synthetic_dispatch_verifier",
    "text_error_rate",
    "verifier_id_of",
]
