---
name: procedural_sim
applies_to: modality=procedural_sim
description: Authoring instructions for solver-verified procedural simulation environments. Read whenever the contract says the modality is procedural_sim.
---

# Authoring a solver-verified procedural simulation environment

A `procedural_sim` environment flows through the **unified design → scenario → materialize → seal** pipeline. Instead of building a SQLite chat world (`create_schema`, `seed`, `define_tool`, `save_world`) or writing conversational `simulator_prompt.md` files, you plan diverse, named operational and crisis stress scenarios with clear briefs and sub-goals, and materialize each one deterministically through `fi.alk.synth.materialize` with exact solver optimality certificates (CP-SAT, HiGHS, dictionary calibration, or exact-rational verification).

## Authoring workflow

1. **Inspect the connected repository and requirements (INV-1).**
   - Read the repository's solver/agent loop, observation/action formats, optimization objective, constraint rules, and difficulty expectations.
   - Never fabricate unsupported procedural domains or ungrounded constraints, and never embed local file paths or raw sample data in `materialization.spec`.

2. **Propose the design (`propose_design`) with distinct operational `use_cases`.**
   - Group scenarios into 3–6 crisp operational use cases (e.g. `"Baseline Optimal Scheduling"`, `"Storm & Berth Outage Crisis"`, `"Urgent SLA Deadline Triage"`, `"Cascading Delay & Capacity Shock"`).
   - Set `modality: "procedural_sim"` with a clear `modality_reason`.

3. **Configure the materialization backend (`configure_materialization`).**
   - Call `configure_materialization` with `domain`:
     - `"portsim"` — CP-SAT verified maritime berth & quay scheduling (`solver: "cp_sat"`)
     - `"airops"` — HiGHS verified airline disruption recovery (`solver: "highs"`)
     - `"wordle"` — dictionary-calibrated 5-letter deduction tasks (`solver: "dictionary"`)
     - `"cards"` / `"card_arithmetic"` — exact-rational verified card arithmetic deals (`solver: "exact_rational"`)
   - Specify `default_difficulty` (`"easy"`, `"medium"`, `"hard"`, `"mixed"`) and domain knobs in `extra` (`quays`, `vessels`, `congestion`, `storm_windows`, `capacity_drop`, `delay_scale`, `n_cards`, `reward_shape`).

4. **Plan diverse, named operational crisis scenarios across EVERY approved `use_case`.**
   - Every scenario MUST populate a human-readable Title Case `name` (e.g. `"Fraction-Intermediate Card Arithmetic Deal (Hard)"`), a concise `brief` describing the operational constraints (without leaking test-split solutions), `use_case`, `tags`, **2–4 specific `sub_goals`** (never empty!), `must_pass`, `split` (`"train"` or `"test"`), and `materialization` (`{"type": "procedural_task", "spec": {...}}`).
   - Craft rich, domain-authentic operational stress cases using ONLY each domain's supported `parameters` (unknown parameter keys raise `ValueError`):
     - `portsim`: `quays` / `quay`, `vessels`, `congestion`, `storm_windows`, `urgent_cargo`, `time_limit`, `workers` (e.g. `{"vessels": 14, "congestion": 0.72, "storm_windows": 2, "urgent_cargo": true}`).
     - `airops`: `capacity_drop`, `delay_scale`, `time_limit`, `step` (e.g. `{"capacity_drop": 2, "delay_scale": 1.4}`).
     - `wordle`: `target_word` (optional explicit 5-letter English target word; redacted from public `scenario.json` on `test` split).
     - `cards` / `card_arithmetic`: `level` (`"24"`, `"three-digit"`, `"year"`, `"four-digit"`), `n_cards`, `solver_time_limit` (defaults to `None` for deterministic exhaustive search).
   - Define explicit, readable sub-goals (e.g. `"Zero crane overlap"`, `"Respect storm outage window"`, `"Within 10% of solver optimal"`, `"Medical cargo unloaded on time"`).

5. **Materialize and verify solver proofs.**
   - Optionally check parameter feasibility with `preview_materialization`, then materialize your planned suite via **`materialize_batch`** or `materialize_scenario`.
   - Every scenario must pass solver feasibility and quality gates (`quality.passed == true`), producing a deterministic optimal certificate stored privately under `ground_truth_digest`.
   - **Held-out proof isolation (INV-2):** include both `"train"` and `"test"` scenarios; optimal solutions and certificates are sealed strictly inside the suite's private verifier path (`private/ground_truth/<key>.json`), full `test`-split specs (including `parameters` like `target_word`) are archived under `private/specs/<key>.json`, and solver cost metrics (`optimal_cost`, `naive_cost`, `anchor_cost`) are stripped from public `scenario.json` and never placed in the agent-visible environment release or `test`-split responses.

6. **Validate and seal (`check_design` → `finish_design`).**
   - Run `check_design` to verify solver certificates, `ground_truth_digest`, quality gates, use-case coverage, and INV-1/INV-2 isolation, then call `finish_design`.
