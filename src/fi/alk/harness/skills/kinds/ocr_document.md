---
name: ocr_document
applies_to: modality=ocr_document
description: Authoring instructions for synthetic OCR and document-extraction environments. Read whenever the contract says the modality is ocr_document.
---

# Authoring a synthetic OCR & document-extraction environment

An `ocr_document` environment flows through the **unified design → scenario → materialize → seal** pipeline. Instead of building a SQLite chat world (`create_schema`, `seed`, `define_tool`, `save_world`) or writing conversational `simulator_prompt.md` files, you plan diverse, human-readable, named edge-case document scenarios and materialize each one deterministically through `fi.alk.synth.materialize`.

## Authoring workflow

1. **Inspect the connected repository and style-only samples (INV-1).**
   - Read the repository's OCR/extraction prompts, output schemas (Pydantic models, JSON Schemas, TypeScript interfaces, field lists), language/script settings, and post-processing rules.
   - If the person uploaded `.png` / `.jpg` / `.jpeg` samples, inspect ONLY the style-only sample metadata (dimensions, aspect ratio, format). **Never** copy, transcribe, base64-encode, or reference raw customer file paths or PII in `materialization_config.json` or `materialization.spec`.
   - Never fabricate schema keys or languages that are absent from the codebase or the person's requirements.

2. **Propose the design (`propose_design`) with distinct edge-case `use_cases`.**
   - Group scenarios into 3–6 crisp, domain-meaningful use cases (e.g. `"Clean Baseline Extraction"`, `"Stamps & Status Overlays"`, `"Physical Damage & Occlusion"`, `"Handwritten Corrections & Anomalies"`, `"Low-Quality Mobile & Fax Scans"`).
   - Set `modality: "ocr_document"` with a clear `modality_reason`.

3. **Configure the materialization backend (`configure_materialization`).**
   - Once approved, call `configure_materialization` with `domain` (`"invoice"`, `"receipt"`, `"table"`, `"kyc_form"`, `"bank_statement"`, `"article"`, `"latex_sheet"`, `"indic_letter"`, or aliases `"finance"`, `"mixed"`, `"all"`), `families`, `languages` (`"en"`, plus Indic scripts `"hi"`, `"ta"`, `"bn"`, `"kn"`, `"te"`, `"gu"`, `"ml"`, `"pa"`), `field_schema`, and `default_scan_profile`.
   - Inspect the returned `mutation_catalog` and `html_data_gt_skeleton`.

4. **Plan diverse, named edge-case scenarios across EVERY approved `use_case`.**
   - Every scenario MUST populate a human-readable Title Case `name` (e.g. `"Cancelled Stamp Over GST Invoice Total"`, NOT snake_case), a concise `brief` explaining the exact failure mode (without leaking test-split GT values), `use_case`, `tags`, **2–4 specific `sub_goals`** (never empty!), `must_pass`, `split` (`"train"` or `"test"`), and `materialization` (`{"type": "document", "spec": {...}}`).
   - Cover realistic failure modes by composing visual, scan, and semantic operators:
     - **Status stamps & overlays**: `diagonal_stamp` (`CANCELLED`, `VOID`, `PAID`, `DUPLICATE`, `CONFIDENTIAL`).
     - **Physical damage & occlusion**: `torn_corner`, `black_redaction`, `coffee_stain`, `creased_fold`, `partial_occlusion`.
     - **Human edits**: `handwritten_overwrite` (strikethrough + handwritten corrected value as authoritative GT — always pass realistic non-zero `corrected_text` matching the document's currency, e.g. `"₹58,420.00"`).
     - **Semantic & content variations**: arithmetic mismatches, negative credit notes, and missing mandatory fields are NOT pixel-level image operators — author them directly in `custom_html` or `field_overrides`, never pass them in `mutations: []`.
     - **Capture degradations**: `heavy_blur`, `low_dpi` (WhatsApp/messaging compression), `skew_rotation`, and scan profiles (`office_scan`, `phone_photo`, `fax`, `thermal_faded`). Keep degradations challenging yet human-legible (avoid stacking extreme blur on top of low DPI).
     - **Region-specific & non-standard domain documents**: whenever the requirements ask for region-specific layouts (e.g. **Indian B2B GST tax invoices** with 15-char GSTIN, HSN/SAC codes, CGST/SGST/IGST breakdown, and `₹` INR amounts) OR custom forms (clinical lab reports, shipping bills, insurance claims, boarding passes), author **`custom_html`** with explicit `data-gt="<field_key>"` (and optional `data-gt-value="..."`) attributes following `html_data_gt_skeleton` so the rendered document authentically matches the requested domain and Chromium DOM-GT extracts 100% exact ground truth.
   - **Destructive occlusion rule (INV-3):** when `torn_corner` or `black_redaction` destroys a field (e.g. `grand_total`), the materializer records it in `occluded_fields` and sets its GT to `null`. Write sub-goals that require the agent to flag the field as unreadable / escalate for manual review — never ask an agent to hallucinate torn-off text!

5. **Materialize and verify quality gates.**
   - Optionally iterate on custom HTML or mutation parameters with `preview_materialization`.
   - Prefer **`materialize_batch`** to render your planned scenarios in a pooled Chromium call (or `materialize_scenario` for individual additions/repairs). When authoring `custom_html` documents, keep each `materialize_batch` call to **2–4 scenarios per turn** so the tool-call payload stays compact and finishes well within LLM gateway timeouts.
   - Every scenario must pass its quality gates (`quality.passed == true`). If a scenario fails (e.g. >80% destruction or missing `data-gt`), adjust the mutation parameters or HTML and re-materialize.
   - **Held-out split isolation (INV-2):** include both `"train"` and `"test"` scenarios; never request, guess, or print raw `test`-split ground truth in chat or scenario descriptions. On `"test"` split, authoring overrides (`field_overrides`, `custom_html`, `handwritten_overwrite.corrected_text`) are archived privately under `private/specs/<key>.json` and redacted from public `scenario.json`.

6. **Validate and seal (`check_design` → `finish_design`).**
   - Run `check_design` to verify media SHA-256 digests, `ground_truth_digest`, quality gates, use-case coverage, and INV-1/INV-2 isolation, then call `finish_design`.
