---
name: multimodal_vqa
applies_to: modality=multimodal_vqa
description: Authoring instructions for synthetic multimodal VQA, chart reading, multi-panel BI dashboards, SaaS UI grounding, and visual brief environments. Read whenever the contract says the modality is multimodal_vqa.
---

# Authoring a synthetic multimodal VQA environment

A `multimodal_vqa` environment flows through the **unified design → scenario → materialize → seal** pipeline. Instead of building a SQLite chat world (`create_schema`, `seed`, `define_tool`, `save_world`) or writing conversational `simulator_prompt.md` files, you plan diverse, human-readable, named edge-case visual reasoning scenarios (real SVG charts, 1440×900 multi-panel BI dashboards, realistic SaaS UI screens, visual design briefs) and materialize each one deterministically through `fi.alk.synth.materialize`.

## Supported visual domains & capabilities

### 1. Real SVG Charts (`domain="charts"`)
All 12 chart types render via the in-house pure-SVG renderer with exact pixel mark bounding boxes (`compute_chart_mark_geometry`) in ground truth:
- **Classic**: `bar`, `grouped_bar`, `stacked_bar`, `line`, `scatter`, `pie`, `data_table`.
- **Advanced analytical**:
  - `dual_axis`: Combo bar + line with **two independent Y scales** (left & right spines, ticks, axis labels). Right-axis read-off and cross-axis peak questions (`dual_axis_readoff`, `dual_axis_peak_bar`) derive directly from the secondary series data — never a fake HTML badge.
  - `waterfall`: Financial/ops bridge with opening total, signed positive/negative delta bars, dashed connectors, and closing cumulative total (`waterfall_bridge`).
  - `heatmap`: Annotated matrix with an explicit numeric vertical color-scale legend (`heatmap_cell`).
  - `scatter_regression`: Scatter plot with deliberate outliers and an exact analytical OLS regression line (`outlier_identification`).
  - `annotated_timeseries`: Time-series chart with shaded regime bands and event callout markers (`event_value`).
- **Controlled ties**: ~10% of categorical extremum questions intentionally tie, with `"Tie"` as an MCQ option.
- **Strict QA validation**: Unknown `qa_types` raise `ValueError` loudly instead of being silently dropped.

### 2. Dense 1440×900 Multi-Panel BI Dashboards (`domain="dashboard"`)
Pass first-class `{"type": "visual", "spec": {"domain": "dashboard", "panels": 6, "has_footnote": true, "max_questions": 2}}` to generate a 2×3 (6-panel) executive BI dashboard at `1440×900`:
- **KPI summary panel** with red/green delta badges (unambiguous red-badge identification).
- **Embedded real SVG charts**: dual-axis combo, waterfall bridge, heatmap with color-scale legend, and annotated time-series.
- **Paginated financial/ops table** with row/cell ground truth and pagination bar.
- **Answer-changing footnotes** (e.g., `"*Mar Revenue excludes APAC ($14.2M); restated FY comparison adds $14.2M"`) that mathematically alter the final answer.
- **Multi-hop cross-panel QA** with explicit `evidence_panels[]`: `red_kpi_minus_table`, `dual_axis_peak_bar`, `footnote_restatement`, `cross_panel_waterfall_table`, and `table_extraction` (`table_qa.v1`). Every required task prompt is automatically included in the scenario instruction with its exact JSON `{"answers": {"<task_id>": ...}}` contract when >1 task is generated.

### 3. Realistic SaaS UI Component Kits & Grounding (`domain="ui"`)
Pass first-class UI grounding fields directly on `materialization.spec`, e.g. `{"type": "visual", "spec": {"domain": "ui", "skin": "admin_console", "viewport": "desktop", "task_type": "grounding", "target_label": "Confirm Export", "overlays": ["dialog"], "disabled_lookalike": true}}`:
- **10 SaaS skins**: `admin_console`, `billing`, `settings`, `checkout`, `analytics`, `cloud_console`, `payments_dashboard`, `issue_tracker`, `crm`, `metrics` (selectable via first-class `skin` or `screen_type`).
- **Viewport kits**: `1440×900` desktop (`viewport="desktop"` / `"desktop_1440"`) and `375×812` mobile (`viewport="mobile"` / `"mobile_375"` / `mobile_viewport` mutation).
- **Interactive components**: top nav, collapsible sidebar, sortable/filterable data table, real `<dialog open>` modals (`overlays: ["dialog"]`), open dropdown menus (`overlays: ["dropdown"]`), floating toast banners (`overlays: ["toast"]`), `disabled` vs `aria-disabled="true"` lookalike buttons (`disabled_lookalike: true`), and tooltips.
- **Grounding contract (`bbox_grounding.v1`)**: Set `task_type="grounding"` (or `ui_task_types=["grounding"]`) and `target_label="<Exact Button Label>"`. Never mix fields-JSON key instructions onto a `bbox_grounding.v1` grounding prompt — the pre-seal alignment gate blocks hidden unprompted tasks and mismatched contracts.
- **Exact `data-gt-id` & stacking occlusion**: Every interactive element carries a unique `data-gt-id`. `DOM_GT_READBACK_JS` probes `document.elementFromPoint(x, y)` at the bbox center + 4 inner inset points, recording `clickable`, `occluded`, and `occluding_element_id`. Occluded and disabled elements are automatically excluded from clickable grounding ground truth so occlusion-trap tasks target only enabled, unoccluded controls.

### 4. Verifiers & Automated VQA Critic
- `bbox_grounding.v1`: Grades click points `[x, y]` / `{"x", "y"}` (pass = point inside GT box, score `1.0`) or bounding boxes `[x1, y1, x2, y2]` (pass = `IoU >= 0.5`, score `IoU`), INV-2 safe (never leaks GT coordinates).
- `table_qa.v1`: Grades extracted `{row, col, value}` cell sets or row dicts using type-aware currency/decimal/date/int/bool/string comparison, returning `field_matches` and cell match ratio, INV-2 safe.
- `numeric_answer.v1`, `mcq_vqa.v1`, `document_fields.v1`, `layout_detection.v1`, and `multimodal_composite.v1` (grades all tasks in a multi-task scenario).
- **VQA Critic (`critique_vqa`)**: Verifies ≥4 dashboard panels, unoccluded `evidence_panels` & marks, non-colliding label boxes, plausible & distinct MCQ distractors (0.5×–2× for numeric options), minimum text height ≥10px, and unique `data-gt-id` center-hit grounding targets.

## Authoring workflow

1. **Inspect the connected repository and style-only samples (INV-1).**
   - Read the repository's VLM prompts, chart/UI parsing logic, expected answer formats (numeric values, click points / bounding boxes, structured table cells, JSON fields, multiple-choice), and visual preprocessing settings.
   - If the person uploaded `.png` / `.jpg` / `.jpeg` reference samples, inspect ONLY style-only metadata (dimensions, aspect ratio, format). **Never** copy, embed, or reference raw customer file paths or PII in `materialization_config.json` or `materialization.spec`.

2. **Propose the design (`propose_design`) with distinct edge-case `use_cases`.**
   - Group scenarios into 3–6 crisp use cases (e.g. `"Dual-Axis, Waterfall & Heatmap Analytics"`, `"Multi-Panel BI Dashboards & Footnote Traps"`, `"Occluded SaaS UI & Mobile Grounding"`, `"Low-Contrast & Dense Table Extraction"`).
   - Set `modality: "multimodal_vqa"` with a clear `modality_reason`.

3. **Configure the materialization backend (`configure_materialization`).**
   - Call `configure_materialization` with `domain` (`"charts"`, `"dashboard"`, `"ui"`, `"mixed"`, `"design_briefs"`, or `"watercolour_briefs"`), `languages`, `default_difficulty`, and optional `extra` controls (`chart_types`, `qa_types`, `screen_types`, `skin`, `viewport_preset`, `overlays`, `ui_task_types`).
   - Inspect the returned `mutation_catalog` and `html_data_gt_skeleton`.

4. **Plan diverse, named edge-case scenarios across EVERY approved `use_case`.**
   - Every scenario MUST populate a human-readable Title Case `name` (e.g. `"Dual-Axis Revenue vs Margin Peak Read-Off"`, `"Cloud Console Dropdown Occlusion Click Trap"`, `"Q3 BI Dashboard APAC Footnote Restatement"`), a concise `brief` explaining the visual stress test (without leaking test-split answers), a **unique, domain-authentic, scenario-specific top-level `prompt`** (vary operational framing, role, analytical/grounding/extraction task instructions, and mix task types across scenarios — NEVER repeat one identical boilerplate prompt; required JSON keys and MCQ option blocks are preserved automatically), a **concise, testable top-level `passes_when`** distinct from `brief` describing the exact verifiable pass condition (never duplicating `brief`, never leaking `test`-split ground truth), `use_case`, `tags`, **2–4 specific `sub_goals`** (never empty!), `must_pass`, `split` (`"train"` or `"test"`), and `materialization` (`{"type": "visual", "spec": {...}}`).
   - Compose visual stress operators across structured specs OR custom HTML/SVG with `data-gt` / `data-gt-id` attributes:
     - **Chart traps**: `dual_axis` / `dual_axis_trap` (real independent right Y-axis), `waterfall`, `heatmap`, `scatter_regression`, `annotated_timeseries`, `overlapping_labels`, `dense_legend`, controlled extremum ties.
     - **BI dashboard stress**: 6-panel 1440×900 dashboards with red/green KPI cross-panel hops, dual-axis peak-to-bar hops, footnote restatements, and `table_qa.v1` cell extraction.
     - **UI & grounding stress**: 5 SaaS skins at `1440×900` desktop & `375×812` mobile, real `<dialog>` / dropdown / toast stacking occlusion (`overlays: ["modal"]`, `["dropdown"]`, `["toast"]`, or `modal_occlusion`), `disabled` vs `aria-disabled` traps, `bbox_grounding.v1` click/box grounding.
     - **Custom HTML/SVG**: author `custom_html` with `data-gt` and `data-gt-id` attributes so Chromium DOM/SVG extraction guarantees 100% exact ground truth (INV-3).

5. **Materialize and verify quality gates.**
   - Optionally iterate with `preview_materialization`, then render your planned scenarios in pooled Chromium calls using **`materialize_batch`** (keep custom HTML/SVG calls to **2–4 scenarios per batch** so each turn finishes well within LLM gateway timeouts) or `materialize_scenario` for individual additions/repairs.
   - Verify `quality.passed == true` (including `vqa_critic` with zero issues) for every scenario.
   - **Held-out split isolation (INV-2):** include both `"train"` and `"test"` scenarios; never leak raw `test`-split answers, table values, or target coordinates into `brief`, `scenario.json`, verifier details, or chat messages.

6. **Validate and seal (`check_design` → `finish_design`).**
   - Run `check_design` to verify image SHA-256 digests, `ground_truth_digest`, quality gates, prompt diversity, use-case coverage, and INV-1/INV-2 isolation, then call `finish_design`.
   - **Final reply formatting:** Never emit raw LaTeX in chat replies — always use plain Unicode (e.g. `IoU ≥ 0.50`, `×`) and proper newline-separated Markdown headings, paragraphs, and bullets (never jamming `### Heading - **Item:**` onto one line).
