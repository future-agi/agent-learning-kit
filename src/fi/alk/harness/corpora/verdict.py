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
    kind: Literal["text", "choice", "label", "boxes", "latlon"]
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
    "ocr_cer_verifier",
    "resolve_verifier",
    "street_geolocation_verifier",
    "text_error_rate",
    "verifier_id_of",
]
