---
name: procedural_sim
applies_to: modality=procedural_sim
description: Authoring instructions for solver-verified procedural simulation environments. Read whenever the contract says the modality is procedural_sim.
---

# Authoring a solver-verified procedural simulation environment

A `procedural_sim` environment generates deterministic, solver-verified planning, scheduling, optimization, or algorithmic reasoning tasks (sealed with INV-2 held-out proof isolation and exact solver calibration).

**DO NOT build a SQLite chat world (`create_schema`, `seed`, `define_tool`, `save_world`) or write multi-turn user-simulator scenarios (`save_scenarios`, `simulator_prompt.md`).** Procedural environments are compiled by their native ALK procedural factory rather than authored as conversational chat suites.

## Authoring workflow

1. **Inspect the connected repository and requirements.**
   - Read the repository's solver/agent loop, observation/action formats, optimization objective, difficulty expectations, and reward shaping assumptions.
   - Never fabricate unsupported procedural domains or ungrounded constraints.

2. **Infer a strict `SynthSpec` for `procedural_sim`.**
   - `modality`: `"procedural_sim"`
   - `domain`: choose one of the supported procedural simulation domains:
     - `"portsim"` — CP-SAT verified maritime berth & quay scheduling
     - `"airops"` — HiGHS verified airline disruption recovery
     - `"wordle"` — dictionary-calibrated 5-letter deduction tasks
     - `"cards"` / `"card_arithmetic"` — exact-rational verified card arithmetic deals
   - `difficulty`: `"easy"`, `"medium"`, `"hard"`, or `"mixed"`.
   - `perturb_profile`: `"none"` (default for procedural simulations).
   - `count`: total verified task instances (`1` to `2000`).
   - `splits`: 3-element `(train, validation, test)` ratios summing to `1.0` (e.g. `[0.8, 0.1, 0.1]`).
   - `seed`: deterministic integer seed (default `42`).
   - `extra`: domain-specific knobs (e.g. `quays`, `vessels`, `congestion`, `storm_windows` for `portsim`; `capacity_drop`, `delay_scale` for `airops`; `reward_shape` for `wordle`/`cards`; `n_cards` for `cards`).

3. **Call `submit_synthesis_spec`.**
   - Pass the inferred spec to `submit_synthesis_spec`.
   - The tool validates the spec against `fi.alk.synth.spec.SynthSpec`, generates up to 3 lightweight preview task summaries into `/work/authoring/synthesis-preview/`, and writes `/work/authoring/synthesis.json` atomically.

4. **Show previews and confirm in chat.**
   - Present the validated `spec_digest`, domain, difficulty curve settings, target count/splits, and preview task summaries so the person can review and approve before sealing the full procedural release bundle.
