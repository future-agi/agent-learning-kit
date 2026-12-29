---
name: speech_asr
applies_to: modality=speech_asr
description: Authoring instructions for synthetic speech, multi-speaker telephony dialogues, and spoken entity extraction environments. Read whenever the contract says the modality is speech_asr.
---

# Authoring a synthetic speech & ASR transcription environment

A `speech_asr` environment flows through the **unified design → scenario → materialize → seal** pipeline. Instead of building a SQLite chat world (`create_schema`, `seed`, `define_tool`, `save_world`) or writing conversational `simulator_prompt.md` files, you plan diverse, human-readable, named edge-case spoken utterances and multi-speaker telephony dialogues and materialize each one deterministically through `fi.alk.synth.materialize` (`asr_error_rate.v1` or `spoken_entities.v1`).

## Authoring workflow

1. **Inspect the connected repository and style-only samples (INV-1).**
   - Read the repository's ASR client configuration, expected sample rate / encoding, domain vocabulary or prompt hints, normalization rules, entity extraction schema, and supported locales.
   - If the person uploaded `.wav` samples, inspect ONLY style-only sample metadata (sample rate, channels, duration, format). **Never** copy, embed, or reference raw customer audio files, local paths, or real caller PII in `materialization_config.json` or `materialization.spec`.

2. **Propose the design (`propose_design`) with distinct edge-case `use_cases`.**
   - Group scenarios into 3–6 crisp use cases covering both single utterances and realistic multi-speaker calls (e.g. `"Clean Domain Readback"`, `"Multi-Speaker Barge-In & Self-Repairs"`, `"Spelled GSTIN / PAN / IFSC & Lakh-Crore Amounts"`, `"Code-Switching & Script-Gated Accents"`, `"Telephony G.711 / RIR / AGC / PLC & Crosstalk Traps"`).
   - Set `modality: "speech_asr"` with a clear `modality_reason`.

3. **Configure the materialization backend (`configure_materialization`).**
   - Call `configure_materialization` with:
     - `domain`: built-in domain (`"clinic_intake"`, `"pharmacy_refill"`, `"banking_ivr"`, `"logistics"`, `"hinglish_support"`) or custom domain + `field_schema` / vocabulary hints.
     - `languages`: e.g. `["en-IN"]`, `["hi-IN"]`, `["hinglish"]`, or multi-language lists.
     - **Script-aware voice gating**: Latin text is **never** sent to `ta-IN`, `bn-IN`, `te-IN`, or `kn-IN` Standard voices — Latin text for those regional locales automatically routes to `en-IN` regional voices unless the text itself is in native Tamil/Bengali/Telugu/Kannada script.
     - `default_acoustic_profile`: from `SYNTH_ACOUSTIC_PROFILES` (`"clean"`, `"studio"`, `"office"`, `"noisy_street"`, `"telephony_8k"`, `"call_center"`, `"whisper_low_snr"`).
     - `tts_backend`:
       - **ElevenLabs and hosted OpenAI TTS are strictly forbidden and will be rejected.** Never specify `"elevenlabs"` or `"openai"`.
       - **In hosted environments, ALWAYS use `"auto"`** (automatically resolves Future AGI's configured cloud TTS — **Cartesia Sonic-3 first** for Indic/Hinglish locales `hinglish`/`hi-IN`/`en-IN`, falling back to Vertex/Gemini with zero baked-in local weights; set `tts_prefer: "cartesia"` or `strict_tts: true` when you want strict enforcement; `"kokoro_onnx"` is SDK-only and not installed in hosted sandboxes).
       - For `domain="hinglish_support"`, `language` automatically resolves to `"hinglish"` (NEVER `en-US` voices on Hinglish text).
       - Cloud TTS backends (`"auto"`, `"vertex"`, `"gemini"`, `"cartesia"`) default to `evaluation_only=True` unless `allow_training_with_cloud_tts=True` is explicitly approved by the person.
   - Inspect the returned `mutation_catalog`.

4. **Plan diverse, named edge-case scenarios across EVERY approved `use_case`.**
   - Every scenario MUST populate a human-readable Title Case `name` (e.g. `"Hinglish GSTIN & OTP Self-Repair Over 8kHz PSTN Barge-In"`), a concise `brief` explaining the acoustic & linguistic challenge (without leaking test-split transcripts or entity values), a **unique, domain-authentic, scenario-specific top-level `prompt`** (vary caller context, domain terminology hints, and transcription vs spoken-entity instructions — NEVER repeat one identical boilerplate prompt across scenarios), a **concise, testable top-level `passes_when`** distinct from `brief` describing what the agent must output to pass (e.g. `"Transcribes caller audio within WER ≤ 0.10 and extracts final post-repair GSTIN and amount"`, never duplicating `brief` or leaking `test`-split ground truth), `use_case`, `tags`, **2–4 specific `sub_goals`** (never empty!), `must_pass`, `split` (`"train"` or `"test"`), and `materialization` (`{"type": "utterance", "spec": {...}}`).
   - **Multi-speaker dialogues & negative `gap_ms` barge-in (first-class spec):**
     - Pass `{"type": "dialogue", "spec": {...}}` OR `{"type": "utterance", "spec": {"mode": "dialogue", "domain": "hinglish_support", "speakers": 2, "n_turns": 8, "hard_content_category": "spelled_gstin", "include_barge_in": true, "acoustic_profile": "telephony_8k", "tts_backend": "auto", "mutations": [{"op": "room_rir", "preset": "car_cabin"}, {"op": "agc"}, {"op": "doppler_passby"}]}}` (or explicit `turns` / `dialogue_turns`).
     - Target 4–10 turns (15–45 seconds) with distinct voices per speaker and negative `gap_ms` (`-250` to `-550` ms) for barge-in overlaps.
     - Keep per-speaker channels physically separate until mixing: caller audio runs through the telephony chain (shoebox RIR + 300–3400 Hz 4th-order Butterworth bandpass + 5 ms/300 ms ±12 dB AGC + ITU-T G.711 μ-law/A-law + Appendix I pitch-repetition PLC), while the agent uses a clean headset chain; crosstalk, horns, and Doppler are applied **pre-codec** so noise sits authentically inside the phone channel.
   - **Telephony DSP physics & time-varying soundscapes**:
     - Built-in acoustic profiles (`studio`, `office`, `noisy_street`, `telephony_8k`, `call_center`, `whisper_low_snr`) and composable mutations (`telephony_8k`, `street_horn_burst`, `call_center_crosstalk`, `fast_speech_rate`, `clipping_distortion`, `packet_loss_jitter`, `whisper_low_snr`, plus `room_rir` presets `call_center_hall` RT60≈0.6s / `car_cabin` RT60≈0.12s / `corridor` RT60≈1.1s, `butterworth_bandpass`, `agc`, `modulated_traffic`, `doppler_passby`, `mains_hum`, and `soundscape`).
     - Note that G.711 Appendix I PLC fills erased 20 ms bursts with pitch-period repetition and progressive fade instead of dead zero cutouts, and AGC produces authentic noise-floor pumping on pauses.
   - **Hard spoken content (`scripts.py` + `indic_numbers.py`)**:
     - **Spelled IDs**: valid Mod-36 checksum 15-char GSTINs, 10-char PANs (`AAAAA9999A`), 11-char IFSCs (`AAAA0XXXXXX`), and spoken emails (`"r dot sharma at the rate gmail dot com"`).
     - **Indian numbering**: lakh/crore amounts in both Hindi/Hinglish (`"ek lakh baavan hazaar paanch sau"` → `152500`) and English (`"two lakh forty thousand"`, `"1.5 crore"`).
     - **Mid-sentence self-repairs**: e.g. `"no wait, not 4821, make it 4871"` — ground truth `entities` always holds ONLY the final post-repair value, while `written_form`, `spoken_form`, and `romanized_form` track the full target-speaker utterance (never leaking phonetic code-switch spellings like `"akaunt"` into reference transcripts).
     - **Crosstalk traps**: a background speaker reads a *conflicting* OTP or amount at −6 to −12 dB relative to the target speaker so the model must attend to the target speaker only.
   - **Verifiers & exact `entity:<key>` sub-goals (enforced by pre-seal alignment gate):**
     - Use **`asr_error_rate.v1`** for verbatim/normalized target-speaker transcription (supports `{"transcript": ..., "entities": {...}}` JSON output so WER scores only `transcript` and never penalizes entity extraction, with lakh/crore normalization).
     - Use **`spoken_entities.v1`** (`fi.alk.harness.corpora._verdict_speech.spoken_entities_verifier`) for structured entity extraction from speech/dialogues — canonicalizes Hindi/English lakh-crore amounts, spelled GSTIN/PAN/IFSC/emails/OTPs, supports `pass_threshold` and `critical_fields`, and strictly enforces INV-2 (never leaks reference values in reasons).
     - Every `entity:<key>` sub-goal MUST resolve to an actual emitted `spoken_entities.v1` entity key (never declare `entity:gstin` on an utterance without a GSTIN entity). Unresolved `entity:` sub-goals are refused at seal time.

5. **Materialize and verify quality gates & audio critic.**
   - Optionally iterate with `preview_materialization`, then render your planned suite via **`materialize_batch`** (or `materialize_scenario` / `materialize_dialogue` for individual items).
   - Verify both basic audio gates (`quality.passed == true`) and the audio critic (`critique_audio`):
     - Duration: 15–45 s for dialogues, 3–15 s for single utterances.
     - Integrated loudness: ITU-R BS.1770 K-weighted LUFS in `[-26, -16]`.
     - Exact pre-mix voiced-stem SNR within ±2 dB of target.
     - Clipped-sample ratio ≤ 1e-4 (unless `clipping_distortion` is intentionally active).
     - Energy VAD speech activity ratio in `[0.4, 0.9]` and dialogue overlap ratio inside the requested band.
   - **Held-out split isolation (INV-2):** include both `"train"` and `"test"` scenarios; never echo raw `test`-split reference transcripts or entity values in `brief`, `scenario.json`, or chat replies. On `"test"` split, `text`, `written_form`, and `slot_overrides` are archived privately under `private/specs/<key>.json` and redacted from public `scenario.json`.

6. **Validate and seal (`check_design` → `finish_design`).**
   - Run `check_design` to verify WAV SHA-256 digests, `ground_truth_digest`, quality gates, prompt diversity, TTS policy compliance, and INV-1/INV-2 isolation, then call `finish_design`.
   - **Final reply formatting:** Never emit raw LaTeX (like `$\mu$` or `$\text{WER} \le 0.10$`) in chat replies — always use plain Unicode (`μ-law`, `WER ≤ 0.10`) and proper newline-separated Markdown headings, paragraphs, and bullets (never jamming `### Heading - **Item:**` onto one line).
