---
name: ocr_document
applies_to: modality=ocr_document
description: Authoring instructions for synthetic OCR and document-extraction environments. Read whenever the contract says the modality is ocr_document.
---

# Authoring a synthetic OCR & document-extraction environment

An `ocr_document` environment evaluates or trains a model on rendered synthetic document images (invoices, receipts, tables, KYC forms, bank statements, articles, LaTeX math sheets, and Indic-script letters) with deterministic DOM ground truth and realistic scan degradations.

**DO NOT build a SQLite chat world (`create_schema`, `seed`, `define_tool`, `save_world`) or write multi-turn user-simulator scenarios (`save_scenarios`, `simulator_prompt.md`).** There is no conversational persona or tool-calling database for this modality.

## Authoring workflow

1. **Inspect the connected repository and style-only samples.**
   - Read the repository's OCR/extraction prompts, output schemas (Pydantic models, JSON Schemas, TypeScript interfaces, or field lists), language/script configurations, and preprocessing code.
   - If the person uploaded `.png` / `.jpg` / `.jpeg` samples, inspect ONLY the style-only sample metadata (dimensions, aspect ratio, format) — never copy, transcribe, or echo raw customer media bytes or PII.
   - Never fabricate schema keys or languages that are absent from the codebase or the person's requirements.

2. **Infer a strict `SynthSpec` for `ocr_document`.**
   - `modality`: `"ocr_document"`
   - `domain`: choose the closest supported document domain or alias:
     - Single families: `"invoice"`, `"receipt"`, `"table"`, `"kyc_form"`, `"bank_statement"`, `"article"`, `"latex_sheet"`, `"indic_letter"`
     - Composite aliases: `"finance"` (`invoice`, `receipt`, `bank_statement`, `table`), `"mixed"` / `"all"`
   - `field_schema`: map of custom/target field names to field specs inferred from the agent's extraction schema (when extracting structured fields).
   - `languages`: ISO codes supported by the factory (`"en"`, plus Indic scripts `"hi"`, `"ta"`, `"bn"`, `"kn"`, `"te"`, `"gu"`, `"ml"`, `"pa"`).
   - `difficulty`: `"easy"`, `"medium"`, `"hard"`, or `"mixed"`.
   - `perturb_profile`: realistic scan degradation profile (`"clean"`, `"office_scan"`, `"phone_photo"`, `"fax_degraded"`, or `"mixed"`).
   - `count`: target synthetic document count (`1` to `2000`; default `100`).
   - `splits`: 3-element `(train, validation, test)` ratios summing to `1.0` (e.g. `[0.8, 0.1, 0.1]`).
   - `seed`: deterministic integer seed (default `42`).
   - `extra`: optional factory controls such as `{"task_families": ["fields", "page_ocr", "layout", "latex"]}`.

3. **Call `submit_synthesis_spec`.**
   - Pass the inferred spec to `submit_synthesis_spec`.
   - The tool validates all fields against `fi.alk.synth.spec.SynthSpec`, renders up to 3 lightweight preview items into `/work/authoring/synthesis-preview/`, and writes `/work/authoring/synthesis.json` atomically.
   - If validation fails, fix the reported field/domain/profile issue and call `submit_synthesis_spec` again.

4. **Show previews and confirm in chat.**
   - Summarize the validated `spec_digest`, domain, languages, scan profile, target count/splits, and the generated preview samples so the person can review and adjust before sealing the full synthetic corpus.
