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
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from ...harness.corpora.manifest import RenderPolicy
from ...harness.corpora.verdict import error_unit_for
from ...live._perturb import (
    SYNTH_ACOUSTIC_PROFILES,
    pitch_shift,
    resolve_synth_acoustic_profile,
)
from ..materialize import (
    MaterializationResult,
    MutationOp,
    UtteranceMaterializationSpec,
    compute_materialization_digest,
)
from ..quality import QualityGateResult, QualityStats, run_with_rejection_sampling
from ..rows import SynthRow, plan_doc_splits, write_synth_parquet
from ..seal import SealedSyntheticCorpus, seal_synthetic_corpus
from ..spec import SynthSpec
from .acoustic import (
    ProcessedAudio,
    apply_acoustic_mutations,
    process_speech_audio,
    render_policy_for_profile,
    run_audio_critic,
)
from .dialogue import DialogueTurn, generate_dialogue_script, synthesize_dialogue
from .scripts import (
    HARD_CONTENT_CATEGORIES,
    SpeechScript,
    from_scenario_spec,
    generate_hard_spoken_script,
    generate_speech_script,
)
from .tts_base import (
    OutOfLexiconError,
    TtsBackend,
    TtsDiskCache,
    check_tts_provider_allowed,
    resolve_tts_backend,
)
from .tts_cloud import resolve_script_gated_lang, select_script_gated_voice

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


def _extract_spec_mutations(extra: Mapping[str, Any]) -> list[dict[str, Any]]:
    raw = extra.get("mutations")
    if not raw:
        return []
    if isinstance(raw, (str, Mapping, MutationOp)):
        items: Sequence[Any] = (raw,)
    elif isinstance(raw, Sequence):
        items = raw
    else:
        return []
    return [MutationOp.model_validate(item).to_op_dict() for item in items]


def _generate_clean_clip(
    spec: SynthSpec,
    *,
    split: str,
    seed: int,
    backend: TtsBackend,
    cache: TtsDiskCache | None,
) -> _CleanClipCandidate:
    lang = _select_language(spec, seed)
    extra = spec.extra if isinstance(spec.extra, Mapping) else {}
    hard_cat = extra.get("hard_content_category")
    if isinstance(hard_cat, str) and hard_cat.strip():
        cat = hard_cat.strip().lower()
        if cat == "auto":
            cat = HARD_CONTENT_CATEGORIES[int(seed) % len(HARD_CONTENT_CATEGORIES)]
        script = generate_hard_spoken_script(
            category=cat,
            split=split,
            seed=seed,
            language=lang,
            domain=spec.domain,
        )
    else:
        script = generate_speech_script(spec, split=split, seed=seed, language=lang)
    if not script.spoken_form.strip():
        return _CleanClipCandidate(
            script=script,
            voice_id="",
            pcm=np.zeros(0, dtype=np.float32),
            sample_rate=0,
            error_reason="empty_transcript",
        )
    synth_text = script.tts_text.strip() or script.spoken_form
    voice_id, eff_lang = select_script_gated_voice(
        backend,
        synth_text,
        lang=lang,
        split=split,
        seed=seed,
    )
    try:
        pcm, sr = _synthesize_with_optional_cache(
            backend,
            cache,
            text=synth_text,
            voice=voice_id,
            lang=eff_lang,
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
    spec_mutations = _extract_spec_mutations(extra)
    is_dialogue_mode = bool(extra.get("dialogue")) or str(extra.get("mode") or "").strip().lower() == "dialogue"

    doc_ids = [f"{spec.domain}_utt_{i:05d}" for i in range(spec.count)]
    split_map = plan_doc_splits(doc_ids, spec.splits, seed=spec.seed)
    uses_babble = (
        SYNTH_ACOUSTIC_PROFILES[profile].get("babble_snr_db") is not None
        or any(str(m.get("op") or "").lower() == "call_center_crosstalk" for m in spec_mutations)
    )

    stats = QualityStats()
    rows: list[SynthRow] = []

    if is_dialogue_mode:
        dialogue_cfg = extra.get("dialogue") if isinstance(extra.get("dialogue"), Mapping) else {}
        n_turns = int(dialogue_cfg.get("n_turns", extra.get("n_turns", 6)))
        expected_snr_db = (
            float(dialogue_cfg["expected_snr_db"])
            if dialogue_cfg.get("expected_snr_db") is not None
            else 12.0
        )
        soundscape = str(dialogue_cfg.get("soundscape") or ("street_traffic" if profile == "noisy_street" else "cafe_babble"))
        verifier_override = str(extra.get("verifier_id") or "").strip()
        for i, doc_id in enumerate(doc_ids):
            split = split_map[doc_id]
            base_seed = spec.task_seed(i)
            lang = _select_language(spec, base_seed)
            dlg_script = generate_dialogue_script(
                domain=spec.domain,
                split=split,
                seed=base_seed,
                language=lang,
                n_turns=n_turns,
                include_barge_in=bool(dialogue_cfg.get("include_barge_in", True)),
                include_repair=bool(dialogue_cfg.get("include_repair", True)),
                include_crosstalk=bool(dialogue_cfg.get("include_crosstalk", False)),
            )
            dlg_res = synthesize_dialogue(
                dlg_script.turns,
                backend,
                target_speaker=dlg_script.target_speaker,
                target_sr=eff_policy.audio_sample_rate,
                expected_snr_db=expected_snr_db,
                soundscape=soundscape,
                crosstalk_text=dlg_script.crosstalk_text,
                crosstalk_snr_db=dlg_script.crosstalk_snr_db,
                seed=base_seed,
                split=split,
                lang=lang,
                cache=cache,
                entities=dlg_script.entities,
            )
            out_pcm = dlg_res.mixed_pcm
            out_sr = dlg_res.sample_rate
            mut_records: list[dict[str, Any]] = []
            if spec_mutations:
                out_pcm, out_sr, mut_records = apply_acoustic_mutations(
                    out_pcm,
                    sample_rate=out_sr,
                    mutations=spec_mutations,
                    seed=base_seed,
                )
            from ...harness.corpora.render import encode_pcm16_wav  # noqa: PLC0415

            wav_bytes = encode_pcm16_wav(out_pcm, out_sr) if mut_records else dlg_res.wav_bytes
            corpus_lang = _normalize_corpus_language(lang)
            verifier_id = verifier_override or ("spoken_entities.v1" if dlg_script.entities and extra.get("entity_extraction") else "asr_error_rate.v1")
            ref_payload: Any = (
                dlg_script.entities if verifier_id == "spoken_entities.v1" else dlg_res.ground_truth["spoken_form"]
            )
            row_kind = "fields" if verifier_id == "spoken_entities.v1" else "text"
            prompt = str(extra.get("prompt") or DEFAULT_ASR_PROMPT).strip() or DEFAULT_ASR_PROMPT
            labels = {
                "domain": spec.domain,
                "template_family": f"{spec.domain}_{split}_dialogue",
                "noise_tier": profile,
                "difficulty": "hard",
                "mode": "dialogue",
            }
            metadata = {
                **dlg_res.metadata,
                "acoustic_profile": profile,
                "domain": spec.domain,
                "mutations": mut_records,
                "tts_backend": backend.name,
                "tts_license_spdx": backend.license_spdx,
            }
            rows.append(
                SynthRow(
                    row_key=f"speech:{doc_id}:0",
                    doc_id=doc_id,
                    split=split,
                    family=str(extra.get("family") or "transcription"),
                    language=corpus_lang,
                    script="Latn",
                    prompt=prompt,
                    reference_json=json.dumps(ref_payload, ensure_ascii=False),
                    kind=row_kind,
                    verifier_id=verifier_id,
                    error_unit=error_unit_for(corpus_lang),
                    labels_json=json.dumps(labels, sort_keys=True, ensure_ascii=False),
                    metadata_json=json.dumps(metadata, sort_keys=True, ensure_ascii=False),
                    media_kind="audio",
                    media_bytes=wav_bytes,
                    media_mime="audio/wav",
                    sample_rate=out_sr,
                )
            )
            stats.attempted += 1
            stats.accepted += 1
        return rows, stats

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
                eff_peers = list(_peers)
                eff_mutations = list(spec_mutations)
                if clean.script.crosstalk_text:
                    ct_voice, ct_lang = select_script_gated_voice(
                        backend, clean.script.crosstalk_text, lang=clean.script.language, split=_split, seed=attempt_seed + 777
                    )
                    ct_pcm, _ct_sr = _synthesize_with_optional_cache(
                        backend, cache, text=clean.script.crosstalk_text, voice=ct_voice, lang=ct_lang, seed=attempt_seed + 777
                    )
                    eff_peers = [np.asarray(ct_pcm, dtype=np.float32).reshape(-1), *eff_peers]
                    if not any(m.get("op") == "call_center_crosstalk" for m in eff_mutations):
                        eff_mutations.append(
                            {"op": "call_center_crosstalk", "snr_db": float(clean.script.crosstalk_snr_db or 9.0)}
                        )
                processed, gate = process_speech_audio(
                    clean.pcm,
                    src_sr=clean.sample_rate,
                    profile=profile,
                    target_sr=eff_policy.audio_sample_rate,
                    seed=attempt_seed,
                    background_clips=eff_peers,
                    overrides=acoustic_overrides,
                    mutations=eff_mutations,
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
                eff_peers: list[np.ndarray] = []
                eff_mutations = list(spec_mutations)
                if clean.script.crosstalk_text:
                    ct_voice, ct_lang = select_script_gated_voice(
                        backend, clean.script.crosstalk_text, lang=clean.script.language, split=_split, seed=attempt_seed + 777
                    )
                    ct_pcm, _ct_sr = _synthesize_with_optional_cache(
                        backend, cache, text=clean.script.crosstalk_text, voice=ct_voice, lang=ct_lang, seed=attempt_seed + 777
                    )
                    eff_peers.append(np.asarray(ct_pcm, dtype=np.float32).reshape(-1))
                    if not any(m.get("op") == "call_center_crosstalk" for m in eff_mutations):
                        eff_mutations.append(
                            {"op": "call_center_crosstalk", "snr_db": float(clean.script.crosstalk_snr_db or 9.0)}
                        )
                processed, gate = process_speech_audio(
                    clean.pcm,
                    src_sr=clean.sample_rate,
                    profile=profile,
                    target_sr=eff_policy.audio_sample_rate,
                    seed=attempt_seed,
                    background_clips=eff_peers,
                    overrides=acoustic_overrides,
                    mutations=eff_mutations,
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


def materialize_dialogue(
    spec: Mapping[str, Any],
    *,
    seed: int,
    split: str = "train",
    tts_backend: TtsBackend | None = None,
    cache_dir: str | Path | None = None,
    background_clips: Sequence[np.ndarray] = (),
) -> MaterializationResult:
    """Materialize a multi-speaker dialogue scenario into WAV bytes, exact GT, critic gates, and digest."""
    eff_split = str(split or "train").strip().lower() or "train"
    if eff_split in ("val", "dev"):
        eff_split = "validation"

    tts_name = str(spec.get("tts_backend") or "auto")
    backend = (
        tts_backend
        if tts_backend is not None
        else resolve_tts_backend(tts_name, cache_dir=cache_dir)
    )
    backend_name = check_tts_provider_allowed(backend.name)
    if tts_name != "auto" and backend_name != tts_name:
        raise ValueError(
            f"TTS backend mismatch: spec.tts_backend={tts_name!r} "
            f"does not match resolved backend name={backend.name!r}"
        )
    cache = TtsDiskCache(cache_dir) if cache_dir is not None else None
    domain = str(spec.get("domain") or "banking_ivr")
    language = str(spec.get("language") or "en-IN")
    target_speaker = str(spec.get("target_speaker") or "caller")
    target_sr = int(spec.get("target_sample_rate") or 16_000)
    expected_snr_db = (
        float(spec["expected_snr_db"]) if spec.get("expected_snr_db") is not None else 12.0
    )
    soundscape = str(spec.get("soundscape") or "cafe_babble")
    raw_turns = spec.get("turns")

    if isinstance(raw_turns, Sequence) and not isinstance(raw_turns, (str, bytes)) and raw_turns:
        turns = tuple(
            t
            if isinstance(t, DialogueTurn)
            else DialogueTurn(
                speaker=str(t.get("speaker") or "caller"),
                voice=str(t.get("voice") or ""),
                text=str(t.get("text") or ""),
                gap_ms=float(t.get("gap_ms", 250.0)),
                written_text=str(t.get("written_text") or t.get("text") or ""),
                lang=str(t.get("lang") or language),
            )
            for t in raw_turns
        )
        entities = dict(spec.get("entities") or {})
        crosstalk_text = str(spec.get("crosstalk_text") or "")
        crosstalk_snr_db = (
            float(spec["crosstalk_snr_db"]) if spec.get("crosstalk_snr_db") is not None else None
        )
    else:
        dlg_script = generate_dialogue_script(
            domain=domain,
            split=eff_split,
            seed=int(seed),
            language=language,
            n_turns=int(spec.get("n_turns", 6)),
            target_speaker=target_speaker,
            include_barge_in=bool(spec.get("include_barge_in", True)),
            include_repair=bool(spec.get("include_repair", True)),
            include_crosstalk=bool(spec.get("include_crosstalk", False)),
        )
        turns = dlg_script.turns
        entities = dict(dlg_script.entities)
        crosstalk_text = dlg_script.crosstalk_text
        crosstalk_snr_db = dlg_script.crosstalk_snr_db

    dlg_res = synthesize_dialogue(
        turns,
        backend,
        target_speaker=target_speaker,
        speaker_channels=spec.get("speaker_channels"),
        speaker_rir_presets=spec.get("speaker_rir_presets"),
        target_sr=target_sr,
        expected_snr_db=expected_snr_db,
        soundscape=soundscape,
        crosstalk_text=crosstalk_text,
        crosstalk_snr_db=crosstalk_snr_db,
        background_clips=background_clips,
        seed=int(seed),
        split=eff_split,
        lang=language,
        cache=cache,
        entities=entities,
    )

    mutation_dicts = _extract_spec_mutations(spec)
    out_pcm = dlg_res.mixed_pcm
    out_sr = dlg_res.sample_rate
    mut_records: list[dict[str, Any]] = []
    if mutation_dicts:
        out_pcm, out_sr, mut_records = apply_acoustic_mutations(
            out_pcm,
            sample_rate=out_sr,
            mutations=mutation_dicts,
            seed=int(seed),
            background_clips=background_clips,
        )
    from ...harness.corpora.render import encode_pcm16_wav  # noqa: PLC0415

    wav_bytes = encode_pcm16_wav(out_pcm, out_sr) if mut_records else dlg_res.wav_bytes
    clipping_active = any(r.get("operator") == "clipping_distortion" for r in mut_records)
    critic_gate = run_audio_critic(
        out_pcm,
        out_sr,
        clean_stem=dlg_res.clean_target_stem if not mut_records else None,
        noise_stem=dlg_res.noise_stem if not mut_records else None,
        expected_snr_db=expected_snr_db if not mut_records else None,
        is_dialogue=True,
        clipping_mutation_active=clipping_active,
        speaker_stems=list(dlg_res.speaker_stems.values()),
    )

    corpus_lang = _normalize_corpus_language(language)
    verifier_id = str(spec.get("verifier_id") or ("spoken_entities.v1" if entities and spec.get("entity_extraction") else "asr_error_rate.v1"))
    raw_custom_prompt = str(spec.get("prompt") or "").strip()
    if raw_custom_prompt:
        if verifier_id == "spoken_entities.v1" and entities:
            from ..document.factory import _ensure_prompt_has_field_keys  # noqa: PLC0415

            prompt = _ensure_prompt_has_field_keys(raw_custom_prompt, sorted(entities.keys()))
        else:
            prompt = raw_custom_prompt
    else:
        prompt = DEFAULT_ASR_PROMPT
    ground_truth: dict[str, Any] = {
        **dlg_res.ground_truth,
        "error_unit": error_unit_for(corpus_lang),
        "verifier_id": verifier_id,
        "mutations_applied": mut_records,
    }
    digest = compute_materialization_digest(
        media_kind="audio",
        media_mime="audio/wav",
        media_bytes=wav_bytes,
        sample_rate=out_sr,
        ground_truth=ground_truth,
        prompt=prompt,
        verifier_id=verifier_id,
    )
    return MaterializationResult(
        media_kind="audio",
        media_mime="audio/wav",
        media_bytes=wav_bytes,
        sample_rate=out_sr,
        ground_truth=ground_truth,
        prompt=prompt,
        verifier_id=verifier_id,
        quality={
            "passed": critic_gate.passed,
            "gate_results": [
                {
                    "gate": "audio_critic",
                    "passed": critic_gate.passed,
                    "reason": critic_gate.reason,
                    "metrics": dict(critic_gate.metrics),
                }
            ],
        },
        digest=digest,
        metadata={
            **dlg_res.metadata,
            "domain": domain,
            "language": corpus_lang,
            "tts_backend": backend.name,
            "tts_license_spdx": backend.license_spdx,
            "seed": int(seed),
            "mode": "dialogue",
        },
    )


def materialize_utterance(
    spec: UtteranceMaterializationSpec | Mapping[str, Any],
    *,
    seed: int,
    split: str = "train",
    tts_backend: TtsBackend | None = None,
    cache_dir: str | Path | None = None,
    background_clips: Sequence[np.ndarray] = (),
) -> MaterializationResult:
    """Materialize a single Speech/ASR utterance (or dialogue mapping) into WAV bytes, exact GT, quality, and digest."""
    if isinstance(spec, Mapping) and (
        spec.get("turns") is not None
        or spec.get("dialogue")
        or str(spec.get("mode") or "").strip().lower() == "dialogue"
    ):
        return materialize_dialogue(
            spec,
            seed=seed,
            split=split,
            tts_backend=tts_backend,
            cache_dir=cache_dir,
            background_clips=background_clips,
        )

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
        synth_text = script.tts_text.strip() or script.spoken_form
        if parsed.voice and parsed.voice.strip():
            voice_id = parsed.voice.strip()
            eff_lang = resolve_script_gated_lang(synth_text, script.language)
        else:
            voice_id, eff_lang = select_script_gated_voice(
                backend,
                synth_text,
                lang=script.language,
                split=eff_split,
                seed=attempt_seed,
            )
        try:
            pcm, sr = _synthesize_with_optional_cache(
                backend,
                cache,
                text=synth_text,
                voice=voice_id,
                lang=eff_lang,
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

        raw_pcm = np.asarray(pcm, dtype=np.float32).reshape(-1)
        eff_bg_clips: list[np.ndarray] = list(background_clips)
        # Ensure babble profiles work on single-utterance materialization even when no peer pool is supplied.
        if not eff_bg_clips and SYNTH_ACOUSTIC_PROFILES[profile].get("babble_snr_db") is not None and raw_pcm.size > 0:
            eff_bg_clips.append(
                pitch_shift(raw_pcm, sample_rate=int(sr), semitones=2.5, seed=attempt_seed + 61)
            )

        processed, gate = process_speech_audio(
            raw_pcm,
            src_sr=int(sr),
            profile=profile,
            target_sr=target_sr,
            seed=attempt_seed,
            background_clips=eff_bg_clips,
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
        if script.romanized_form:
            ground_truth["romanized_form"] = script.romanized_form
        if script.entities:
            ground_truth["entities"] = dict(script.entities)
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
    "materialize_dialogue",
    "materialize_utterance",
]
