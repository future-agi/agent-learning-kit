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
     - `"wordle"` — dictionary-calibrated 5-letter deduction tasks (`solver: "dictionary"`, ~2,315 common answers / ~11,500 allowed guesses, hard-mode & adversarial rhyming families)
     - `"cards"` / `"card_arithmetic"` — exact-rational verified card arithmetic deals (`solver: "exact_rational"`, including `fraction_trap` and `prime_target` hard tiers)
     - `"sqlfix"` — pure-stdlib SQLite analytics & dbt-style SQL debugging tasks (`verifier_id: "sqlfix_result.v1"`, 4 bug classes: `join_fanout`, `null_semantics`, `date_window_off_by_one`, `timezone_shift`)
   - Specify `default_difficulty` (`"easy"`, `"medium"`, `"hard"`, `"mixed"`) and domain knobs in `extra`.

4. **Plan diverse, named operational crisis scenarios across EVERY approved `use_case`.**
   - Every scenario MUST populate a human-readable Title Case `name` (e.g. `"Fraction-Intermediate Card Arithmetic Deal (Hard)"`), a concise `brief` describing the operational constraints (without leaking test-split solutions), a **unique, domain-authentic, scenario-specific top-level `prompt`** (vary operational dispatch/puzzle framing, role, SLA priorities, and strategy hints without leaking solutions — NEVER repeat one identical boilerplate prompt across scenarios), a **concise, testable top-level `passes_when`** distinct from `brief` describing the verifiable win/optimality rule (never duplicating `brief`, never leaking `test`-split oracle values), `use_case`, `tags`, **2–4 specific `sub_goals`** (never empty!), `must_pass`, `split` (`"train"` or `"test"`), and `materialization` (`{"type": "procedural_task", "spec": {...}}`). Each materialized task automatically renders an INV-2-safe 1200×720 visual board PNG.
   - Craft rich, domain-authentic operational stress cases using ONLY each domain's supported `parameters` (unknown parameter keys raise `ValueError`):
     - `portsim`: `quays` / `quay`, `vessels`, `congestion`, `storm_windows`, `crane_breakdown` (enables 1–4 crane requirements per vessel, binding quay-wide shared `crane_pool`, and real `crane_outages` windows), `crane_pool`, `closed_blocks` / `berth_closure` (`int`, `bool`, or explicit `[(berth, t0, t1)]` closures), `urgent_cargo` / `priority_diversion` (elevated priority weights + mid-horizon ETA diversion shift), `tight_turnaround` (shrinks departure deadlines to `[0.0, 0.3] × service_time` slack), `time_limit`, `workers`. Every knob enforces 100% CP-SAT ↔ `PortSimWorld` replay parity.
     - `airops`: `capacity_drop` (relative fraction in `(0.0, 1.0)`, e.g. `0.25`–`0.50`, or integer drop relative to scaled nominal station capacity — hard tier scales to **20–40 flights and 8–12 tails**), `delay_scale`, `crew_timeout` (shortens remaining FAR 117 Table B FDP and standby expiry windows for `k` crews via `_sim/crews.py`), `time_limit`, `step`.
     - `wordle`: `target_word` (optional explicit 5-letter English target word; stripped from public `scenario.json` on ALL splits), `hard_mode` (`true` enforces locked greens and reused yellows in the interactive runner AND prints explicit HARD MODE rules in the prompt — violations return an explicit error and still consume a guess), `enforce_dictionary` (`true` validates guesses against the bundled ~11,500-word public-domain 5-letter English dictionary), `adversarial` (`true` / `hard` / `adversarial` tier selects rhyming-family traps with ≥ 40% greedy hard-mode failure rate; targets below 0.40 are rejected), `reward_shape`. **ZERO family/suffix hints in prompts (RC-13):** NEVER put `_ATCH`, `_IGHT`, `_OUND`, suffix/rhyme hints, or the target word in `prompt` or `passes_when` on **EITHER `train` or `test` split** — the pre-seal gate blocks any leak across all splits.
     - `cards` / `card_arithmetic`: `level` (`"24"`, `"three-digit"`, `"year"`, `"four-digit"`, `"fraction_trap"` [4–5 cards, strictly requires non-integer rational intermediates, 1–3 canonical solutions], `"prime_target"` [5–6 cards, prime target in `101..997`, 1–5 canonical solutions]), `n_cards`, `solver_time_limit` (defaults to `None` for deterministic exhaustive search), `reward_shape`. Only claim "fractions required" when `level="fraction_trap"` (`requires_fraction=True`). Task metadata records exact `solution_count` and `requires_fraction`.
     - `sqlfix`: `bug_class` (`"join_fanout"`, `"null_semantics"`, `"date_window_off_by_one"`, `"timezone_shift"`), `order_sensitive`, `accept_json_rows`. Describe the **business intent** (not the literal SQL fix) and ensure any SQL keyword named in the brief (e.g. `BETWEEN`) matches the actual `buggy_sql`. Graded via sandboxed read-only in-memory SQLite (`sqlfix_result.v1`) with strict authorizer & timeout protection and zero oracle leaks.
   - Define explicit, readable sub-goals (e.g. `"Zero crane pool or berth overlap"`, `"Respect storm outage and crane breakdown windows"`, `"Prevent 1:N join fan-out in revenue rollup"`, `"Respect FAR 117 FDP limits under crew timeout"`).

5. **Materialize and verify solver proofs.**
   - Optionally check parameter feasibility with `preview_materialization`, then materialize your planned suite via **`materialize_batch`** or `materialize_scenario`.
   - Every scenario must pass solver feasibility and quality gates (`quality.passed == true`), producing a deterministic optimal certificate stored privately under `ground_truth_digest`.
   - **Held-out proof isolation (INV-2):** include both `"train"` and `"test"` scenarios; optimal solutions and certificates are sealed strictly inside the suite's private verifier path (`private/ground_truth/<key>.json`), full `test`-split specs (including `parameters` like `target_word`) are archived under `private/specs/<key>.json`, and solver cost metrics (`optimal_cost`, `naive_cost`, `anchor_cost`) are stripped from public `scenario.json` and never placed in the agent-visible environment release or `test`-split responses.

6. **Validate and seal (`check_design` → `finish_design`).**
   - Run `check_design` to verify solver certificates, board PNG digests, `ground_truth_digest`, quality gates, prompt diversity, use-case coverage, and INV-1/INV-2 isolation, then call `finish_design`.
   - **Final reply formatting:** Never emit raw LaTeX in chat replies — always use plain Unicode (e.g. `≥`, `≤`, `×`, `÷`) and proper newline-separated Markdown headings, paragraphs, and bullets (never jamming `### Heading - **Item:**` onto one line).
