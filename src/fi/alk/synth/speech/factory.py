"""End-to-end synthetic speech & ASR corpus factory.

Generates seeded domain utterances, synthesizes audio through the resolved TTS backend
(with deterministic disk caching and OOV/acoustic rejection sampling), mixes license-clean
peer clips for babble profiles without crossing train/test splits, writes bounded-row-group
Parquet rows, and seals an ``asr_error_rate.v1`` ALK corpus bundle enforcing
``evaluation_only=True`` whenever cloud TTS is used without explicit training opt-in.
"""

from __future__ import annotations

import json
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from ...harness.corpora.manifest import RenderPolicy
from ...harness.corpora.verdict import error_unit_for
from ...live._perturb import SYNTH_ACOUSTIC_PROFILES, resolve_synth_acoustic_profile
from ..materialize import (
    MaterializationResult,
    UtteranceMaterializationSpec,
    compute_materialization_digest,
)
from ..quality import QualityGateResult, QualityStats, run_with_rejection_sampling
from ..rows import SynthRow, plan_doc_splits, write_synth_parquet
from ..seal import SealedSyntheticCorpus, seal_synthetic_corpus
from ..spec import SynthSpec
from .acoustic import ProcessedAudio, process_speech_audio, render_policy_for_profile
from .scripts import SpeechScript, from_scenario_spec, generate_speech_script
from .tts_base import (
    OutOfLexiconError,
    TtsBackend,
    TtsDiskCache,
    check_tts_provider_allowed,
    resolve_tts_backend,
)

SPEECH_FACTORY_VERSION = "1.0.0"
DEFAULT_ASR_PROMPT = "Transcribe the spoken audio verbatim."


@dataclass(frozen=True)
class _CleanClipCandidate:
    script: SpeechScript
    voice_id: str
    pcm: np.ndarray
    sample_rate: int
    error_reason: str | None = None


@dataclass(frozen=True)
class _RowCandidate:
    row: SynthRow | None
    gate: QualityGateResult


def _normalize_corpus_language(lang: str) -> str:
    cleaned = str(lang or "en_us").strip().lower().replace("-", "_")
    if cleaned == "en":
        return "en_us"
    if cleaned == "hi":
        return "hi_in"
    if cleaned == "hinglish":
        return "hi_in"
    return cleaned


def _select_language(spec: SynthSpec, task_seed: int) -> str:
    langs = spec.languages
    if len(langs) == 1:
        return langs[0]
    return langs[int(task_seed) % len(langs)]


def _synthesize_with_optional_cache(
    backend: TtsBackend,
    cache: TtsDiskCache | None,
    *,
    text: str,
    voice: str,
    lang: str,
    seed: int,
) -> tuple[np.ndarray, int]:
    if cache is not None:
        pcm, sr, _hit = cache.get_or_synthesize(backend, text, voice, lang=lang, seed=seed)
        return pcm, sr
    return backend.synthesize(text, voice, lang=lang, seed=seed)


def _build_synth_row(
    *,
    spec: SynthSpec,
    doc_id: str,
    split: str,
    script: SpeechScript,
    voice_id: str,
    processed: ProcessedAudio,
    backend: TtsBackend,
) -> SynthRow:
    extra = spec.extra if isinstance(spec.extra, Mapping) else {}
    family = str(extra.get("family") or "transcription").strip() or "transcription"
    prompt = str(extra.get("prompt") or DEFAULT_ASR_PROMPT).strip() or DEFAULT_ASR_PROMPT
    corpus_lang = _normalize_corpus_language(script.language)
    unit = error_unit_for(corpus_lang)

    resolved_profile = resolve_synth_acoustic_profile(spec.perturb_profile)
    labels = {
        "domain": script.domain,
        "template_family": script.template_family,
        "voice_id": voice_id,
        "noise_tier": resolved_profile,
        "difficulty": script.difficulty,
    }
    metadata = {
        "acoustic_profile": resolved_profile,
        "acoustic_stanza": processed.stanza,
        "code_switched": script.code_switched,
        "domain": script.domain,
        "duration_s": round(processed.duration_s, 4),
        "normalization": "nfc-whitespace.v1",
        "phoneme_estimate": script.phoneme_estimate,
        "template_id": script.template_id,
        "tts_backend": backend.name,
        "tts_license_spdx": backend.license_spdx,
        "voice": voice_id,
    }

    return SynthRow(
        row_key=f"speech:{doc_id}:0",
        doc_id=doc_id,
        split=split,
        family=family,
        language=corpus_lang,
        script=script.script,
        prompt=prompt,
        reference_json=json.dumps(script.spoken_form, ensure_ascii=False),
        kind="text",
        verifier_id="asr_error_rate.v1",
        error_unit=unit,
        labels_json=json.dumps(labels, sort_keys=True, ensure_ascii=False),
        metadata_json=json.dumps(metadata, sort_keys=True, ensure_ascii=False),
        media_kind="audio",
        media_bytes=processed.wav_bytes,
        media_mime="audio/wav",
        sample_rate=processed.sample_rate,
    )


def _generate_clean_clip(
    spec: SynthSpec,
    *,
    split: str,
    seed: int,
    backend: TtsBackend,
    cache: TtsDiskCache | None,
) -> _CleanClipCandidate:
    lang = _select_language(spec, seed)
    script = generate_speech_script(spec, split=split, seed=seed, language=lang)
    if not script.spoken_form.strip():
        return _CleanClipCandidate(
            script=script,
            voice_id="",
            pcm=np.zeros(0, dtype=np.float32),
            sample_rate=0,
            error_reason="empty_transcript",
        )
    voice_id = backend.select_voice(lang=lang, split=split, seed=seed)
    try:
        pcm, sr = _synthesize_with_optional_cache(
            backend,
            cache,
            text=script.spoken_form,
            voice=voice_id,
            lang=lang,
            seed=seed,
        )
    except OutOfLexiconError:
        return _CleanClipCandidate(
            script=script,
            voice_id=voice_id,
            pcm=np.zeros(0, dtype=np.float32),
            sample_rate=0,
            error_reason="out_of_lexicon",
        )
    return _CleanClipCandidate(
        script=script,
        voice_id=voice_id,
        pcm=np.asarray(pcm, dtype=np.float32).reshape(-1),
        sample_rate=int(sr),
        error_reason=None,
    )


def _resolve_and_validate_backend(
    spec: SynthSpec,
    *,
    tts_backend: TtsBackend | None,
    cache_dir: str | Path | None,
) -> TtsBackend:
    """Resolve the TTS backend and enforce ElevenLabs refusal and spec/backend agreement."""
    backend = (
        tts_backend
        if tts_backend is not None
        else resolve_tts_backend(spec.tts_backend, cache_dir=cache_dir)
    )
    backend_name = check_tts_provider_allowed(backend.name)
    if spec.tts_backend != "auto" and backend_name != spec.tts_backend:
        raise ValueError(
            f"TTS backend mismatch: spec.tts_backend={spec.tts_backend!r} "
            f"does not match resolved backend name={backend.name!r}"
        )
    if backend_name == "kokoro_onnx" and backend.is_cloud:
        raise ValueError("Local TTS backend 'kokoro_onnx' cannot have is_cloud=True")
    return backend


def generate_speech_rows(
    spec: SynthSpec,
    *,
    tts_backend: TtsBackend | None = None,
    cache_dir: str | Path | None = None,
    render_policy: RenderPolicy | None = None,
    max_retries: int = 3,
) -> tuple[list[SynthRow], QualityStats]:
    """Generate deterministic ``SynthRow`` records for a ``speech_asr`` specification.

    * Uses rejection sampling (:func:`run_with_rejection_sampling`) for OOV and acoustic gates.
    * Collects clean peer TTS clips per split for license-clean babble mixing without ever
      mixing train audio into test clips.
    * Emits ``asr_error_rate.v1`` rows with ``reference = spoken_form`` and non-leaking
      metadata facets (never ``written_form``).
    """
    if spec.modality != "speech_asr":
        raise ValueError(
            f"generate_speech_rows requires modality='speech_asr', got {spec.modality!r}"
        )
    profile = resolve_synth_acoustic_profile(spec.perturb_profile)
    if profile not in SYNTH_ACOUSTIC_PROFILES:
        raise ValueError(
            f"Unknown speech perturb_profile {spec.perturb_profile!r}; "
            f"expected one of {tuple(SYNTH_ACOUSTIC_PROFILES)}"
        )

    backend = _resolve_and_validate_backend(
        spec,
        tts_backend=tts_backend,
        cache_dir=cache_dir,
    )
    cache = TtsDiskCache(cache_dir) if cache_dir is not None else None
    eff_policy = render_policy_for_profile(profile, base=render_policy)
    extra = spec.extra if isinstance(spec.extra, Mapping) else {}
    acoustic_overrides = (
        dict(extra["acoustic_overrides"])
        if isinstance(extra.get("acoustic_overrides"), Mapping)
        else None
    )

    doc_ids = [f"{spec.domain}_utt_{i:05d}" for i in range(spec.count)]
    split_map = plan_doc_splits(doc_ids, spec.splits, seed=spec.seed)
    uses_babble = SYNTH_ACOUSTIC_PROFILES[profile].get("babble_snr_db") is not None

    stats = QualityStats()
    rows: list[SynthRow] = []

    if uses_babble:
        # Phase 1: synthesize split-isolated clean clips so babble mixing only uses license-clean
        # peer utterances from the SAME split (zero cross-split audio leakage).
        clean_by_index: dict[int, _CleanClipCandidate] = {}
        peers_by_split: dict[str, list[tuple[int, np.ndarray]]] = {}

        for i, doc_id in enumerate(doc_ids):
            split = split_map[doc_id]
            base_seed = spec.task_seed(i)
            chosen: _CleanClipCandidate | None = None
            for attempt in range(max_retries + 1):
                cand = _generate_clean_clip(
                    spec,
                    split=split,
                    seed=base_seed + attempt,
                    backend=backend,
                    cache=cache,
                )
                if cand.error_reason is None and cand.pcm.size > 0:
                    chosen = cand
                    break
            if chosen is not None:
                clean_by_index[i] = chosen
                peers_by_split.setdefault(split, []).append((i, chosen.pcm))

        # Phase 2: apply acoustic chain (with same-split peer babble) + rejection sampling.
        for i, doc_id in enumerate(doc_ids):
            split = split_map[doc_id]
            base_seed = spec.task_seed(i)
            split_peers = [pcm for idx, pcm in peers_by_split.get(split, []) if idx != i]
            if split_peers:
                rot = base_seed % len(split_peers)
                ordered_peers = (split_peers[rot:] + split_peers[:rot])[:4]
            else:
                ordered_peers = []

            def _gen_with_babble(
                attempt_seed: int,
                *,
                _idx: int = i,
                _doc_id: str = doc_id,
                _split: str = split,
                _base_seed: int = base_seed,
                _peers: list[np.ndarray] = ordered_peers,
            ) -> _RowCandidate:
                if attempt_seed == _base_seed and _idx in clean_by_index:
                    clean = clean_by_index[_idx]
                else:
                    clean = _generate_clean_clip(
                        spec,
                        split=_split,
                        seed=attempt_seed,
                        backend=backend,
                        cache=cache,
                    )
                if clean.error_reason is not None:
                    return _RowCandidate(row=None, gate=QualityGateResult.reject(clean.error_reason))
                processed, gate = process_speech_audio(
                    clean.pcm,
                    src_sr=clean.sample_rate,
                    profile=profile,
                    target_sr=eff_policy.audio_sample_rate,
                    seed=attempt_seed,
                    background_clips=_peers,
                    overrides=acoustic_overrides,
                    phoneme_estimate=clean.script.phoneme_estimate,
                    policy=eff_policy,
                )
                if not gate.passed:
                    return _RowCandidate(row=None, gate=gate)
                row = _build_synth_row(
                    spec=spec,
                    doc_id=_doc_id,
                    split=_split,
                    script=clean.script,
                    voice_id=clean.voice_id,
                    processed=processed,
                    backend=backend,
                )
                return _RowCandidate(row=row, gate=gate)

            accepted, _res, _stats = run_with_rejection_sampling(
                _gen_with_babble,
                lambda c: c.gate,
                base_seed=base_seed,
                max_retries=max_retries,
                stats=stats,
            )
            if accepted is not None and accepted.row is not None:
                rows.append(accepted.row)
    else:
        for i, doc_id in enumerate(doc_ids):
            split = split_map[doc_id]
            base_seed = spec.task_seed(i)

            def _gen_single(
                attempt_seed: int,
                *,
                _doc_id: str = doc_id,
                _split: str = split,
            ) -> _RowCandidate:
                clean = _generate_clean_clip(
                    spec,
                    split=_split,
                    seed=attempt_seed,
                    backend=backend,
                    cache=cache,
                )
                if clean.error_reason is not None:
                    return _RowCandidate(row=None, gate=QualityGateResult.reject(clean.error_reason))
                processed, gate = process_speech_audio(
                    clean.pcm,
                    src_sr=clean.sample_rate,
                    profile=profile,
                    target_sr=eff_policy.audio_sample_rate,
                    seed=attempt_seed,
                    background_clips=(),
                    overrides=acoustic_overrides,
                    phoneme_estimate=clean.script.phoneme_estimate,
                    policy=eff_policy,
                )
                if not gate.passed:
                    return _RowCandidate(row=None, gate=gate)
                row = _build_synth_row(
                    spec=spec,
                    doc_id=_doc_id,
                    split=_split,
                    script=clean.script,
                    voice_id=clean.voice_id,
                    processed=processed,
                    backend=backend,
                )
                return _RowCandidate(row=row, gate=gate)

            accepted, _res, _stats = run_with_rejection_sampling(
                _gen_single,
                lambda c: c.gate,
                base_seed=base_seed,
                max_retries=max_retries,
                stats=stats,
            )
            if accepted is not None and accepted.row is not None:
                rows.append(accepted.row)

    return rows, stats


def build_speech_corpus(
    spec: SynthSpec,
    out_dir: str | Path,
    *,
    tts_backend: TtsBackend | None = None,
    cache_dir: str | Path | None = None,
    render_policy: RenderPolicy | None = None,
    name: str | None = None,
    hosted: bool = True,
    max_retries: int = 3,
    proofs: Mapping[str, Any] | None = None,
) -> SealedSyntheticCorpus:
    """Build and seal a synthetic speech ASR corpus bundle via ``write_synth_parquet`` -> ``seal_synthetic_corpus``.

    Enforces ``evaluation_only=True`` whenever ``tts_backend.is_cloud`` is True and
    ``spec.allow_training_with_cloud_tts`` is False.
    """
    backend = _resolve_and_validate_backend(
        spec,
        tts_backend=tts_backend,
        cache_dir=cache_dir,
    )
    resolved_profile = resolve_synth_acoustic_profile(spec.perturb_profile)
    eff_policy = render_policy_for_profile(resolved_profile, base=render_policy)

    rows, stats = generate_speech_rows(
        spec,
        tts_backend=backend,
        cache_dir=cache_dir,
        render_policy=eff_policy,
        max_retries=max_retries,
    )
    if not rows:
        raise RuntimeError(
            f"Speech corpus generation produced zero valid rows (stats={stats.to_dict()})"
        )

    enforce_eval_only: bool = bool(backend.is_cloud and not spec.allow_training_with_cloud_tts)

    # Merge caller-supplied proofs BEFORE authoritative factory keys so caller proofs
    # can never overwrite sealed flags (evaluation_only, tts_backend, spec_digest, etc.).
    merged_proofs: dict[str, Any] = dict(proofs) if proofs is not None else {}
    merged_proofs.update(
        {
            "speech_factory_version": SPEECH_FACTORY_VERSION,
            "tts_backend": backend.name,
            "tts_license_spdx": backend.license_spdx,
            "tts_is_cloud": backend.is_cloud,
            "tts_deterministic": backend.deterministic,
            "acoustic_profile": resolved_profile,
            "audio_sample_rate": eff_policy.audio_sample_rate,
            "evaluation_only": enforce_eval_only,
            "spec_digest": spec.spec_digest,
        }
    )

    with tempfile.TemporaryDirectory(prefix="alk-synth-speech-") as td:
        rows_dir = Path(td) / "rows"
        write_synth_parquet(rows, rows_dir, spec=spec)
        return seal_synthetic_corpus(
            spec,
            rows_dir,
            out_dir,
            proofs=merged_proofs,
            evaluation_only=enforce_eval_only,
            name=name,
            verifier_id="asr_error_rate.v1",
            render_policy=eff_policy,
            hosted=hosted,
            quality_stats=stats,
        )


def materialize_utterance(
    spec: UtteranceMaterializationSpec | Mapping[str, Any],
    *,
    seed: int,
    split: str = "train",
    tts_backend: TtsBackend | None = None,
    cache_dir: str | Path | None = None,
) -> MaterializationResult:
    """Materialize a single Speech/ASR utterance scenario into WAV bytes, exact GT, quality, and digest."""
    parsed = (
        spec
        if isinstance(spec, UtteranceMaterializationSpec)
        else UtteranceMaterializationSpec.model_validate(spec)
    )
    eff_split = str(split or "train").strip().lower() or "train"
    if eff_split in ("val", "dev"):
        eff_split = "validation"

    profile = resolve_synth_acoustic_profile(parsed.acoustic_profile or "clean") or "clean"
    if profile not in SYNTH_ACOUSTIC_PROFILES:
        raise ValueError(
            f"Unknown speech acoustic_profile {parsed.acoustic_profile!r}; "
            f"expected one of {tuple(SYNTH_ACOUSTIC_PROFILES)}"
        )

    backend = (
        tts_backend
        if tts_backend is not None
        else resolve_tts_backend(parsed.tts_backend, cache_dir=cache_dir)
    )
    backend_name = check_tts_provider_allowed(backend.name)
    if parsed.tts_backend != "auto" and backend_name != parsed.tts_backend:
        raise ValueError(
            f"TTS backend mismatch: spec.tts_backend={parsed.tts_backend!r} "
            f"does not match resolved backend name={backend.name!r}"
        )
    cache = TtsDiskCache(cache_dir) if cache_dir is not None else None
    eff_policy = render_policy_for_profile(profile)
    target_sr = int(parsed.target_sample_rate) if parsed.target_sample_rate is not None else eff_policy.audio_sample_rate
    mutation_dicts = [m.to_op_dict() for m in parsed.mutations]
    prompt = parsed.prompt if parsed.prompt else DEFAULT_ASR_PROMPT
    is_authored = bool((parsed.text and parsed.text.strip()) or (parsed.written_form and parsed.written_form.strip()))
    attempts = 1 if is_authored else max(1, int(parsed.max_retries) + 1)

    last_result: MaterializationResult | None = None
    for attempt in range(attempts):
        attempt_seed = int(seed) + attempt
        script = from_scenario_spec(parsed, split=eff_split, seed=attempt_seed)
        voice_id = (
            parsed.voice.strip()
            if parsed.voice and parsed.voice.strip()
            else backend.select_voice(lang=script.language, split=eff_split, seed=attempt_seed)
        )
        try:
            pcm, sr = _synthesize_with_optional_cache(
                backend,
                cache,
                text=script.spoken_form,
                voice=voice_id,
                lang=script.language,
                seed=attempt_seed,
            )
        except OutOfLexiconError as exc:
            gate_results = [
                {
                    "gate": "tts_lexicon",
                    "passed": False,
                    "reason": "out_of_lexicon",
                    "metrics": {"detail": str(exc)},
                }
            ]
            gt_err = {
                "written_form": script.written_form,
                "spoken_form": script.spoken_form,
                "verifier_id": "asr_error_rate.v1",
                "mutations_applied": [],
            }
            last_result = MaterializationResult(
                media_kind="audio",
                media_mime="audio/wav",
                media_bytes=b"",
                sample_rate=target_sr,
                ground_truth=gt_err,
                prompt=prompt,
                verifier_id="asr_error_rate.v1",
                quality={"passed": False, "gate_results": gate_results},
                digest=compute_materialization_digest(
                    media_kind="audio",
                    media_mime="audio/wav",
                    media_bytes=b"",
                    sample_rate=target_sr,
                    ground_truth=gt_err,
                    prompt=prompt,
                    verifier_id="asr_error_rate.v1",
                ),
                metadata={
                    "domain": script.domain,
                    "language": _normalize_corpus_language(script.language),
                    "script": script.script,
                    "voice": voice_id,
                    "tts_backend": backend.name,
                    "seed": attempt_seed,
                },
            )
            continue

        processed, gate = process_speech_audio(
            np.asarray(pcm, dtype=np.float32).reshape(-1),
            src_sr=int(sr),
            profile=profile,
            target_sr=target_sr,
            seed=attempt_seed,
            mutations=mutation_dicts,
            phoneme_estimate=script.phoneme_estimate,
            policy=eff_policy,
        )
        gate_results = [
            {
                "gate": "audio_quality",
                "passed": gate.passed,
                "reason": gate.reason,
                "metrics": dict(gate.metrics),
            }
        ]
        corpus_lang = _normalize_corpus_language(script.language)
        ground_truth: dict[str, Any] = {
            "written_form": script.written_form,
            "spoken_form": script.spoken_form,
            "reference": script.spoken_form,
            "error_unit": error_unit_for(corpus_lang),
            "verifier_id": "asr_error_rate.v1",
            "mutations_applied": list(processed.stanza.get("mutations") or ()),
        }
        digest = compute_materialization_digest(
            media_kind="audio",
            media_mime="audio/wav",
            media_bytes=processed.wav_bytes,
            sample_rate=processed.sample_rate,
            ground_truth=ground_truth,
            prompt=prompt,
            verifier_id="asr_error_rate.v1",
        )
        res = MaterializationResult(
            media_kind="audio",
            media_mime="audio/wav",
            media_bytes=processed.wav_bytes,
            sample_rate=processed.sample_rate,
            ground_truth=ground_truth,
            prompt=prompt,
            verifier_id="asr_error_rate.v1",
            quality={"passed": gate.passed, "gate_results": gate_results},
            digest=digest,
            metadata={
                "domain": script.domain,
                "language": corpus_lang,
                "script": script.script,
                "voice": voice_id,
                "acoustic_profile": profile,
                "acoustic_stanza": processed.stanza,
                "duration_s": round(processed.duration_s, 4),
                "code_switched": script.code_switched,
                "tts_backend": backend.name,
                "tts_license_spdx": backend.license_spdx,
                "seed": attempt_seed,
                "attempt": attempt,
            },
        )
        last_result = res
        if gate.passed:
            return res

    assert last_result is not None
    return last_result


__all__ = [
    "DEFAULT_ASR_PROMPT",
    "SPEECH_FACTORY_VERSION",
    "build_speech_corpus",
    "generate_speech_rows",
    "materialize_utterance",
]
