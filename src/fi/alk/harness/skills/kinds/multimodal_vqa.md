---
name: multimodal_vqa
applies_to: modality=multimodal_vqa
description: Authoring instructions for synthetic multimodal VQA, chart reading, UI grounding, and visual brief environments. Read whenever the contract says the modality is multimodal_vqa.
---

# Authoring a synthetic multimodal VQA environment

A `multimodal_vqa` environment flows through the **unified design → scenario → materialize → seal** pipeline. Instead of building a SQLite chat world (`create_schema`, `seed`, `define_tool`, `save_world`) or writing conversational `simulator_prompt.md` files, you plan diverse, human-readable, named edge-case visual reasoning scenarios (charts, dashboards, UI screens, visual design briefs) and materialize each one deterministically through `fi.alk.synth.materialize`.

## Authoring workflow

1. **Inspect the connected repository and style-only samples (INV-1).**
   - Read the repository's VLM prompts, chart/UI parsing logic, expected answer formats (numeric values, bounding boxes / IoU, click targets, structured JSON, multiple-choice), and visual preprocessing settings.
   - If the person uploaded `.png` / `.jpg` / `.jpeg` reference samples, inspect ONLY style-only metadata (dimensions, aspect ratio, format). **Never** copy, embed, or reference raw customer file paths or PII in `materialization_config.json` or `materialization.spec`.

2. **Propose the design (`propose_design`) with distinct edge-case `use_cases`.**
   - Group scenarios into 3–6 crisp use cases (e.g. `"Chart Arithmetic & Trends"`, `"Dual-Axis & Dense Legend Traps"`, `"Occluded & Mobile UI Grounding"`, `"Low-Contrast & Visual Stress"`).
   - Set `modality: "multimodal_vqa"` with a clear `modality_reason`.

3. **Configure the materialization backend (`configure_materialization`).**
   - Call `configure_materialization` with `domain` (`"charts"`, `"ui"`, `"mixed"`, `"design_briefs"`, or `"watercolour_briefs"`), `languages`, `default_difficulty`, and optional `extra` controls (`chart_types`, `qa_types`, `screen_types`, `ui_task_types`).
   - Inspect the returned `mutation_catalog` and `html_data_gt_skeleton`.

4. **Plan diverse, named edge-case scenarios across EVERY approved `use_case`.**
   - Every scenario MUST populate a human-readable Title Case `name` (e.g. `"Dual-Axis Paid Search Spend vs CAC Trap"`), a concise `brief` explaining the visual stress test (without leaking test-split answers), `use_case`, `tags`, **2–4 specific `sub_goals`** (never empty!), `must_pass`, `split` (`"train"` or `"test"`), and `materialization` (`{"type": "visual", "spec": {...}}`).
   - Compose visual stress operators across structured specs OR custom HTML/SVG with `data-gt` attributes:
     - **Chart traps**: `overlapping_labels`, `dual_axis_trap` (two y-axes with mismatched scales/units), `dense_legend`, stacked-bar arithmetic, extremum and trend comparisons.
     - **UI & dashboard stress**: `modal_occlusion` (toast/dialog partially obscuring background UI), `mobile_viewport` (narrow wrapped controls), `low_contrast_theme`, element localization / click-target bounding-box grounding (`bbox_iou`).
     - **Custom HTML/SVG**: author `custom_html` with `data-gt` attributes following `html_data_gt_skeleton` for specialized dashboards or domain UIs so Chromium DOM/SVG extraction guarantees 100% exact ground truth (INV-3).
   - Define explicit sub-goals for answer accuracy, numeric tolerance, bbox IoU, and element grounding.

5. **Materialize and verify quality gates.**
   - Optionally iterate with `preview_materialization`, then render your planned scenarios in pooled Chromium calls using **`materialize_batch`** (keep custom HTML/SVG calls to **2–4 scenarios per batch** so each turn finishes well within LLM gateway timeouts) or `materialize_scenario` for individual additions/repairs.
   - Verify `quality.passed == true` for every scenario; if visual occlusion or missing `data-gt` fails a gate, revise the directive and re-materialize.
   - **Held-out split isolation (INV-2):** include both `"train"` and `"test"` scenarios; never leak raw `test`-split answers or target coordinates into `brief`, `scenario.json`, or chat messages.

6. **Validate and seal (`check_design` → `finish_design`).**
   - Run `check_design` to verify image SHA-256 digests, `ground_truth_digest`, quality gates, use-case coverage, and INV-1/INV-2 isolation, then call `finish_design`.
