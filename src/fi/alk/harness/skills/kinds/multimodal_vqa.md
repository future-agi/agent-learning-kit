---
name: multimodal_vqa
applies_to: modality=multimodal_vqa
description: Authoring instructions for synthetic multimodal VQA, chart reading, UI grounding, and visual brief environments. Read whenever the contract says the modality is multimodal_vqa.
---

# Authoring a synthetic multimodal VQA environment

A `multimodal_vqa` environment evaluates or trains vision-language models on programmatically rendered charts, UI screens, and visual design briefs paired with exact ground-truth visual question answering, element localization, and structured visual reasoning tasks.

**DO NOT build a SQLite chat world (`create_schema`, `seed`, `define_tool`, `save_world`) or write multi-turn user-simulator scenarios (`save_scenarios`, `simulator_prompt.md`).** There is no conversational persona or tool-calling SQL database for this modality.

## Authoring workflow

1. **Inspect the connected repository and style-only samples.**
   - Read the repository's VLM prompts, chart/UI parsing logic, expected answer formats (numeric values, bounding boxes, action targets, structured JSON), and visual preprocessing settings.
   - If the person uploaded `.png` / `.jpg` / `.jpeg` reference samples, inspect ONLY the style-only sample metadata (dimensions, aspect ratio, format) — never copy or leak raw customer image bytes or PII.

2. **Infer a strict `SynthSpec` for `multimodal_vqa`.**
   - `modality`: `"multimodal_vqa"`
   - `domain`: choose one of the supported multimodal domains:
     - `"charts"` — programmatic bar/line/scatter/pie/stacked charts with arithmetic, trend, extremum, count, and legend-mapping QA
     - `"ui"` — synthetic web/app UI screens with grounding, click-target, and state-reading tasks
     - `"mixed"` — balanced mix of chart and UI tasks
     - `"design_briefs"` / `"watercolour_briefs"` — visual design and artistic brief tasks
   - `languages`: e.g. `["en"]`.
   - `difficulty`: `"easy"`, `"medium"`, `"hard"`, or `"mixed"`.
   - `perturb_profile`: `"clean"` (default for multimodal VQA).
   - `count`, `splits`, `seed`, and optional `extra` controls (e.g. `chart_types`, `questions_per_chart`, `qa_types`, `screen_types`, `ui_task_types`).

3. **Call `submit_synthesis_spec`.**
   - Pass the inferred spec to `submit_synthesis_spec`.
   - The tool validates the spec against `fi.alk.synth.spec.SynthSpec`, renders up to 3 lightweight preview items into `/work/authoring/synthesis-preview/`, and writes `/work/authoring/synthesis.json` atomically.

4. **Show previews and confirm in chat.**
   - Present the validated `spec_digest`, domain, count/splits, and preview image/prompt paths to the person for confirmation before sealing the full synthetic corpus.
