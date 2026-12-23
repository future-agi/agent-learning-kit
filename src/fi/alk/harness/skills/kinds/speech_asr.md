---
name: speech_asr
applies_to: modality=speech_asr
description: Authoring instructions for synthetic speech and ASR transcription environments. Read whenever the contract says the modality is speech_asr.
---

# Authoring a synthetic speech & ASR transcription environment

A `speech_asr` environment flows through the **unified design → scenario → materialize → seal** pipeline. Instead of building a SQLite chat world (`create_schema`, `seed`, `define_tool`, `save_world`) or writing conversational `simulator_prompt.md` files, you plan diverse, human-readable, named edge-case spoken utterance scenarios and materialize each one deterministically through `fi.alk.synth.materialize` (`asr_error_rate.v1`).

## Authoring workflow

1. **Inspect the connected repository and style-only samples (INV-1).**
   - Read the repository's ASR client configuration, expected sample rate / encoding, domain vocabulary or prompt hints, normalization rules, and supported locales.
   - If the person uploaded `.wav` samples, inspect ONLY style-only sample metadata (sample rate, channels, duration, format). **Never** copy, embed, or reference raw customer audio files, local paths, or real caller PII in `materialization_config.json` or `materialization.spec`.

2. **Propose the design (`propose_design`) with distinct edge-case `use_cases`.**
   - Group scenarios into 3–6 crisp use cases (e.g. `"Clean Domain Readback"`, `"Self-Corrections & Hesitations"`, `"Code-Switching & Accents"`, `"Noisy Street & Call-Center Audio"`, `"Telephony & VoIP Degradations"`).
   - Set `modality: "speech_asr"` with a clear `modality_reason`.

3. **Configure the materialization backend (`configure_materialization`).**
   - Call `configure_materialization` with:
     - `domain`: built-in domain (`"clinic_intake"`, `"pharmacy_refill"`, `"banking_ivr"`, `"logistics"`, `"hinglish_support"`) or custom domain + `field_schema` / vocabulary hints.
     - `languages`: e.g. `["en"]`, `["hi"]`, `["hinglish"]`, or multi-language lists.
     - `default_acoustic_profile`: from `SYNTH_ACOUSTIC_PROFILES` (`"clean"`, `"studio"`, `"office"`, `"noisy_street"`, `"telephony_8k"`, `"call_center"`, `"whisper_low_snr"`).
     - `tts_backend`:
       - **ElevenLabs and hosted OpenAI TTS are strictly forbidden and will be rejected.** Never specify `"elevenlabs"` or `"openai"`.
       - **In hosted environments, ALWAYS use `"auto"`** (automatically resolves Future AGI's configured Vertex / Gemini / Cartesia cloud TTS with zero baked-in local weights; `"kokoro_onnx"` is SDK-only and not installed in hosted sandboxes).
       - Cloud TTS backends (`"auto"`, `"vertex"`, `"gemini"`, `"cartesia"`) default to `evaluation_only=True` unless `allow_training_with_cloud_tts=True` is explicitly approved by the person.
   - Inspect the returned `mutation_catalog`.

4. **Plan diverse, named edge-case scenarios across EVERY approved `use_case`.**
   - Every scenario MUST populate a human-readable Title Case `name` (e.g. `"Hinglish OTP Self-Correction Over 8kHz PSTN"`), a concise `brief` explaining the acoustic & linguistic challenge (without leaking test-split transcripts), `use_case`, `tags`, **2–4 specific `sub_goals`** (never empty!), `must_pass`, `split` (`"train"` or `"test"`), and `materialization` (`{"type": "utterance", "spec": {...}}`).
   - Author natural, realistic domain utterances paired with exact normalized `written_form` ground truth and composable acoustic mutations:
     - **Utterance realism**: mid-utterance self-corrections (*"four seven— wait, sorry, four eight two nine"*), Hinglish/Indic code-switching, hesitations and fillers, medical dosages, OTPs, account/order alphanumerics, and rapid list readbacks. Author these directly in `text` / `written_form` / `slot_overrides`, never inside `mutations: []`.
     - **Acoustic mutations**: `telephony_8k`, `street_horn_burst`, `call_center_crosstalk`, `fast_speech_rate`, `clipping_distortion`, `packet_loss_jitter`, `whisper_low_snr`, plus background acoustic profiles (`studio`, `office`, `noisy_street`, `telephony_8k`, `call_center`, `whisper_low_snr`).
   - Define clear sub-goals covering WER/CER thresholds and critical entity/OTP/dosage preservation.

5. **Materialize and verify quality gates.**
   - Optionally iterate with `preview_materialization`, then render your planned suite via **`materialize_batch`** (or `materialize_scenario` for individual items).
   - Ensure every scenario passes its audio/SNR/duration quality gates (`quality.passed == true`).
   - **Held-out split isolation (INV-2):** include both `"train"` and `"test"` scenarios; never echo raw `test`-split reference transcripts in `brief`, `scenario.json`, or chat replies. On `"test"` split, `text`, `written_form`, and `slot_overrides` are archived privately under `private/specs/<key>.json` and redacted from public `scenario.json`.

6. **Validate and seal (`check_design` → `finish_design`).**
   - Run `check_design` to verify WAV SHA-256 digests, `ground_truth_digest`, quality gates, TTS policy compliance, and INV-1/INV-2 isolation, then call `finish_design`.
