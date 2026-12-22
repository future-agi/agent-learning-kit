---
name: speech_asr
applies_to: modality=speech_asr
description: Authoring instructions for synthetic speech and ASR transcription environments. Read whenever the contract says the modality is speech_asr.
---

# Authoring a synthetic speech & ASR transcription environment

A `speech_asr` environment evaluates or trains an automatic speech recognition (ASR) or voice transcription pipeline on deterministic, seeded spoken utterances paired with acoustic/telephony degradation chains and verbatim reference transcripts (`asr_error_rate.v1`).

**DO NOT build a SQLite chat world (`create_schema`, `seed`, `define_tool`, `save_world`) or write multi-turn user-simulator scenarios (`save_scenarios`, `simulator_prompt.md`).** There is no conversational dialog state or database tool layer for this modality.

## Authoring workflow

1. **Inspect the connected repository and style-only samples.**
   - Read the repository's ASR client configuration, expected audio sample rate / encoding, vocabulary or domain prompt hints, normalization rules, and supported locales.
   - If the person uploaded `.wav` samples, inspect ONLY the style-only sample metadata (sample rate, channels, duration, format) — never embed raw customer audio bytes or real caller PII.
   - Infer the domain vocabulary, slot overrides, language mix (including code-switched Hinglish if present), and acoustic profile from the codebase and requirements.

2. **Infer a strict `SynthSpec` for `speech_asr`.**
   - `modality`: `"speech_asr"`
   - `domain`: choose a canonical built-in domain (`"clinic_intake"`, `"pharmacy_refill"`, `"banking_ivr"`, `"logistics"`, `"hinglish_support"`) or a domain name paired with custom vocabulary/slots in `field_schema` / `extra`.
   - `languages`: e.g. `["en"]`, `["hi"]`, `["hinglish"]`, or multi-language lists.
   - `difficulty`: `"easy"`, `"medium"`, `"hard"`, or `"mixed"`.
   - `perturb_profile`: acoustic chain profile from `SYNTH_ACOUSTIC_PROFILES` (e.g. `"clean"`, `"office_noise"`, `"street_noise"`, `"pstn_8khz"`, `"call_center"`, `"babble"`).
   - `tts_backend`:
     - **ElevenLabs is strictly forbidden and will be rejected.** Never specify `"elevenlabs"` or any variant.
     - Use `"kokoro_onnx"` for license-clean, training-safe local TTS.
     - Cloud TTS backends (`"vertex"`, `"gemini"`, `"cartesia"`, `"openai"`, or `"auto"`) automatically enforce `evaluation_only=True` during sealing unless `allow_training_with_cloud_tts=True` is explicitly set by the person.
   - `count`, `splits`, `seed`, and optional `field_schema` / `extra` (such as custom slot overrides or ASR prompt wording).

3. **Call `submit_synthesis_spec`.**
   - Pass the inferred spec to `submit_synthesis_spec`.
   - The tool validates the spec against `fi.alk.synth.spec.SynthSpec`, rejects ElevenLabs or invalid acoustic profiles, generates up to 3 lightweight preview items into `/work/authoring/synthesis-preview/` (degrading gracefully to script metadata previews if cloud TTS keys are absent in the chat sandbox), and writes `/work/authoring/synthesis.json` atomically.

4. **Show previews and confirm in chat.**
   - Present the validated `spec_digest`, domain, languages, acoustic profile, `tts_backend` / `evaluation_only` status, and preview utterance samples so the person can refine before sealing.
