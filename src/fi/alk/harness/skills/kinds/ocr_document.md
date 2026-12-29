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
   - Once approved, call `configure_materialization` with `domain` (`"invoice"`, `"receipt"`, `"table"`, `"kyc_form"`, `"bank_statement"`, `"lab_report"`, `"article"`, `"latex_sheet"`, `"indic_letter"`, or aliases `"finance"`, `"gst_invoice"`, `"insurance_claim"`, `"customs_form"`, `"clinical_lab_report"`, `"mixed"`, `"all"`), `families`, `languages` (`"en"`, plus Indic scripts `"hi"`, `"ta"`, `"bn"`, `"kn"`, `"te"`, `"gu"`, `"ml"`, `"pa"`), `field_schema`, and `default_scan_profile`.
   - Inspect the returned `mutation_catalog` and `html_data_gt_skeleton`.

4. **Plan diverse, named edge-case scenarios across EVERY approved `use_case`.**
   - Every scenario MUST populate a human-readable Title Case `name` (e.g. `"Cancelled Stamp Over GST Invoice Total"`, NOT snake_case), a concise `brief` explaining the exact failure mode (without leaking test-split GT values), a **unique, domain-authentic, scenario-specific top-level `prompt`** (vary operational framing, role, triage/reconciliation/extraction instructions, and mix `task_family` where appropriate — NEVER repeat one identical boilerplate sentence across scenarios; required JSON field keys are preserved automatically), a **concise, testable top-level `passes_when`** distinct from `brief` describing what the agent must produce or do to pass (never duplicating `brief`, never leaking `test`-split ground truth), `use_case`, `tags`, **2–4 specific `sub_goals`** (never empty!), `must_pass`, `split` (`"train"` or `"test"`), and `materialization` (`{"type": "document", "spec": {...}}`).
   - **Production multi-page A4 skins (v2):** Use explicit `template_variant` values when authentic multi-page enterprise density is needed:
     - **Indian GST Tax Invoice skins**: `invoice_gst_tally` (Tally Prime ledger grid), `invoice_gst_zoho` (Zoho Books modern), `invoice_gst_sap_b1` (SAP Business One ERP) — set explicit first-class spec fields `page_count` (e.g. `2` or `3`), `n_items` (e.g. `18`–`24`), `inter_state` (`true` for IGST-only, `false` for intra-state CGST+SGST), `state_codes` (e.g. `["29", "33"]`), and `reverse_charge` directly on `materialization.spec` so the rendered document matches your brief exactly. Valid Mod-36 GSTINs, HSN/SAC tax summary table, bank block with IFSC, 64-hex IRN + signed QR code, 12-digit e-way bill, lakh/crore amount-in-words, company seal + signature, and cross-page `Carried forward` / `Brought forward` subtotal ground truth (`page_i_carried_forward`, `page_i_brought_forward`).
     - **Dense Bank Statement**: `bank_stmt_multipage_ledger` — 2–6 A4 pages, 30–90 transactions, cheque numbers, UPI/NEFT/IMPS/RTGS refs, per-page carried/brought forward balances, and exact running balance continuity.
     - **Clinical Pathology Lab Report**: family `"lab_report"` (single-page 2-column panel or `lab_report_multipage_clinical` 1–3 A4 pages) — 25–60 analytes across clinical panels, biological reference intervals, `H`/`L` abnormal flags, units, NABL accreditation, and pathologist signature.
     - **Dense Multi-Page Forms**: `insurance_claim_multipage`, `customs_declaration_multipage`, `kyc_dossier_multipage` — 2–4 A4 pages, 30+ typed fields, CSS checkboxes, character-boxed fill-in cells, and institutional verification seals.
   - Cover realistic failure modes by composing **content-aware, box-anchored** visual, photographic, and semantic operators:
     - **Box-anchored damage (`target_field`)**: Pass `"target_field": "<gt_key>"` (e.g. `"grand_total"`, `"vendor_gstin"`, `"closing_balance"`, `"analyte_hb"`) on `torn_corner`, `diagonal_stamp`, `verified_stamp`, `approved_stamp`, `coffee_stain`, `black_redaction`, `partial_occlusion`, and `handwritten_overwrite`.
       - `torn_corner` with `target_field` automatically selects the nearest canvas corner and sizes the jagged tear cleanly within the corner, recording the destroyed field in `occluded_fields`.
       - `diagonal_stamp` **requires explicit `text`** (e.g. `"VERIFIED"`, `"APPROVED"`, `"CANCELLED"`, `"VOID"`, `"PAID"`, `"DUPLICATE"`) — or use the first-class shortcuts `{"op": "verified_stamp"}` / `{"op": "approved_stamp"}` for clinical/approval seals. Never omit `text` on `diagonal_stamp`.
       - `handwritten_overwrite` **requires `target_field`** matching an actual GT field key (e.g. `"grand_total"`, `"subtotal"`, `"analyte_hb"`, `"analyte_plt"`), renders in bundled OFL-1.1 handwriting fonts (`Caveat`, `Kalam`, `Patrick Hand`, `Indie Flower`), moves the field's GT value AND bbox to the handwritten correction, and updates `page_text`. Always pass realistic non-zero `corrected_text` matching the document's units/currency (e.g. `"₹58,420.00"`).
     - **Exact `field:<gt_key>` sub-goals (enforced by pre-seal alignment gate):** Every `field:<key>` sub-goal MUST match an exact emitted ground-truth key (e.g. `field:igst_total`, `field:cgst_total`, `field:sgst_total`, `field:buyer_gstin`, `field:eway_bill`, `field:issue_date` — NEVER phantom names like `field:igst_amount` or `field:cgst_amount` on an IGST-only invoice). Unresolved `field:` sub-goals are refused at seal time.
     - **Semantic & content variations**: arithmetic mismatches, negative credit notes, and missing mandatory fields are NOT pixel-level image operators — author them directly in `custom_html` or `field_overrides`, never pass them in `mutations: []`.
     - **Capture & photographic physics profiles**: Classic scan profiles (`clean`, `office_scan`, `phone_photo`, `fax`, `thermal_faded`) and v2 photographic physics profiles (`phone_desk_photo`, `phone_flash_photo`, `whatsapp_forward`, `office_flatbed_scan`, `fax_halftone`, `screen_capture_moire`, `thermal_worn`) simulate paper fibre + reverse-page show-through, sinusoidal `MESH` page curl with exact forward-mapped bboxes, homography onto procedural desk backgrounds with soft contact shadow, directional/radial lighting + flash glare + vignetting, WhatsApp-1600px/JPEG/halftone/moiré transport, and physical staples/punch holes/highlighter streaks. Keep degradations challenging yet human-legible (avoid stacking extreme blur on top of low DPI).
     - **Region-specific & custom domain documents**: whenever the requirements ask for custom layouts beyond the built-in families/skins, author **`custom_html`** with explicit `data-gt="<field_key>"` (and optional `data-gt-value="..."`) attributes following `html_data_gt_skeleton` so Chromium DOM-GT extracts 100% exact ground truth.
   - **Destructive occlusion rule (INV-3):** when `torn_corner`, `black_redaction`, or >15% off-canvas clipping destroys a field (e.g. `grand_total`), the materializer records it in `occluded_fields` and sets its GT to `null`. Write sub-goals that require the agent to flag the field as unreadable / escalate for manual review — never ask an agent to hallucinate torn-off text!

5. **Materialize and verify quality gates.**
   - Optionally iterate on custom HTML or mutation parameters with `preview_materialization`.
   - Prefer **`materialize_batch`** to render your planned scenarios in a pooled Chromium call (or `materialize_scenario` for individual additions/repairs). When authoring `custom_html` documents, keep each `materialize_batch` call to **2–4 scenarios per turn** so the tool-call payload stays compact and finishes well within LLM gateway timeouts.
   - Every scenario must pass its quality gates (`quality.passed == true`). If a scenario fails (e.g. >80% destruction or missing `data-gt`), adjust the mutation parameters or HTML and re-materialize.
   - **Held-out split isolation (INV-2):** include both `"train"` and `"test"` scenarios; never request, guess, or print raw `test`-split ground truth in chat or scenario descriptions. On `"test"` split, authoring overrides (`field_overrides`, `custom_html`, `handwritten_overwrite.corrected_text`) are archived privately under `private/specs/<key>.json` and redacted from public `scenario.json`.

6. **Validate and seal (`check_design` → `finish_design`).**
   - Run `check_design` to verify media SHA-256 digests, `ground_truth_digest`, quality gates, prompt diversity, use-case coverage, and INV-1/INV-2 isolation, then call `finish_design`.
   - **Final reply formatting:** Never emit raw LaTeX (like `$\mu$` or `$\text{CER} \le 0.05$`) in chat replies — always use plain Unicode (`CER ≤ 0.05`, `₹`) and clean newline-separated Markdown headings and bullets (never jamming `### Heading - **Item:**` onto one line).
