---
name: write-variations
description: Writes variations of existing scenarios in parallel using scenario_writer workers. Load this instead of write-scenarios when asked to write variations of existing cases.
---

# Write scenario variations

Load `write-variations` with `read_skill` for variation tasks; do NOT load `write-scenarios`, because each `scenario_writer` already carries the scenario-writing method in its own instructions.

## Before spawning writers

1. **Set the suite target first.** Call `aim_for(count=current + requested, variations=True, parents=[...])` (passing the requested parent names or keys) before spawning any writer, and pass `variations=True` on every `aim_for` call in the batch (omitting it restores ordinary grid-cell and share gates). When `requested >= 10`, call `suite_progress()` to deal parallel `deal='dN'` slices carrying only those requested parent cases in disjoint slices.
2. **Assign cells once (prefer free, reuse when narrow).** Inspect `coverage.json` and the environment brief in your prompt once to see existing axis levels and occupied cells. For each parent, prefer unused `(interface, interaction, counterparty)` cells across its variations, avoiding the parent's own cell, any existing scenario's occupied cell sharing the same `sub_goals` and parent `task`, `disposition`, and `overlay` levels, and any cell already assigned in this batch. If the grid has fewer free `(interface, interaction, counterparty)` cells than requested variations, reuse an existing valid cell on the grid (varying caller name, `persona`, wording, `initial_message`, and concrete world data) — or widen axes with `aim_for(count=current + requested, axes=..., variations=True)` when appropriate; never refuse or drop variations due to grid capacity limits.
3. **Skip redundant reads.** When your prompt already provides each parent's fields, do not inspect the world or read scenario files yourself; read `scenarios/<parent>/` ONLY if the prompt omitted required parent fields.

## Spawn writers in parallel

- **One writer per deal (or per parent under 10).** When `suite_progress()` returns deals (`>= 10` requested), spawn one `scenario_writer` per deal in ONE message with its `deal='dN'` and full parent context; under 10, spawn one `scenario_writer` per parent case in ONE message (grouping 2 or 3 parents if needed to stay within the 48-worker concurrency cap).
- **Carry full parent context.** Include each parent's `name`, `use_case`, `max_turns`, `keywords`, `sub_goals`, `coverage`, `persona`, `instruction`, `solution`, `fixture`, `setup_code`, `ready_code`, `negative_controls`, `surface_task`, `actors`, `faults`, `starts_with`, `pre_run`, and any present `background_noise`, `call_direction`, `caller_awareness`, `answered_by`, `voicemail_style`, `limits`, and `variables` in its worker brief.

## Variation rules for each writer brief

Instruct every `scenario_writer` to apply these rules to each variation:

1. **Preserve what the parent tests.** Keep `sub_goals`, `use_case`, `max_turns`, `keywords`, and the parent's `coverage` levels for `task`, `disposition`, `overlay`, `overlay_vector`, and `overlay_intensity` identical. Preserve and adapt `negative_controls` and `surface_task` (when present) to match the variation's new concrete values and wording.
2. **Name each variation predictably.** Use `name` values `<parent_key>-var1`, `<parent_key>-var2`, ... (or the exact keys requested in the prompt), and give each variation a distinct `branch` and `tests`.
3. **Vary the channel, caller, wording, and concrete data.** Apply the assigned `interface`, `interaction`, and `counterparty` levels; give each variation a fresh `persona` (new ordinary full name, background, `location`, and `accent` or communication style fitting the channel); reword `instruction` and `initial_message`; and supply fresh concrete world values (calling `inspect_world` once if real IDs are needed, and updating `setup_code`, `ready_code`, `solution`, and `fixture`). When pinning a seeded record in `fixture`, either seed a fresh record for the new `persona` in `setup_code` or match `persona.name` to the pinned record holder, and vary `location` and `accent` across variations.
4. **Avoid collisions and pass your deal.** Call `names_taken` before writing so every `persona` full name is unused, and pass `deal='dN'` on every `submit_scenario` when briefed under a deal (omit the deal argument when under 10 with no deal).
5. **Do not mutate the suite or run scenarios.** Never call `add_sub_goal`, `edit_scenario`, `drop_scenario`, `drop_scenarios`, or `change_world`, and do not run scenarios — only write and submit new variations.

## Turn completion

- When the platform lands variations at turn end, do NOT call `save_changes` — the turn-end checkpoint commits every variation once.
- In interactive chat, call `save_changes` once after all `scenario_writer` workers finish.
