---
name: agent-update
description: How to bring the environment or its suite up to a new version of the agent in a rebuild turn, and how to end it with report_update.
---

# Updating for a new agent version

A rebuild turn is not a conversation. The person asked for it from a card and is not watching, so
do not ask questions: decide from the facts in the briefing and the agent's source, and say what you
decided in the notes.

## Method

- Read the facts in the briefing first: which tools, rules, prompts and values changed between the
  two agent versions. Change only what those facts touch; leave everything else as it is.
- For every tool or rule you add or remove, cite the file in the agent's source that shows it, and
  quote the line. A change you cannot point at in the source is a guess; leave it out and say so.
- Before changing anything, run `impact_of` on it, and repair what depends on it.
- Never rename. A sub-goal that no longer fits is retired with `retire_sub_goal` and, if still
  needed, added again under its new meaning with `add_sub_goal` (environment stage only). A scenario keeps its name.

## Environment stage

- Change the contract, the world and the sub-goal catalogue. Never edit scenarios: the suite is
  rebuilt in its own turn after this one lands.
- There is no running world and no credentials here. Do not try to run the agent's tools; the
  checks are static.
- A tool the agent's source defines that the contract lacks (one it gained, or one an earlier version
  removed and this one has again) is added with `declare_tool`, citing the line that defines it and
  passing its `tool_entrypoint` when the agent's own code runs the tool.
  `fix_tool` and `adopt_tool` only change tools the contract already has.
- For every tool the agent gained, add a sub-goal that checks what the tool lets the person using
  the agent do, so the suite stage adds a scenario for it. `report_update` warns about a new tool
  no sub-goal names; check that one covers it, by name or by its effect.
- Change the world's data with `seed` or `change_data`, and keep it with `save_world`.
- The agent's seed is the starting data its source ships, for example seed SQL. When it changes,
  reproduce its new rows and values; never drop one to keep a world check passing. Rewrite a
  world check that pins the old seed with `add_world_check` under its own name, citing the seed
  file and quoting the new row. When the agent's source is not here, there is nothing to cite:
  rewrite it from the facts, and the report lists it as uncited.
- The world holds every row of the agent's current seed, including in-flight ones such as work
  already in progress when the agent starts, even when the facts do not list that row as
  changed. A world check that keeps such a table empty pins the old seed: rewrite it the same
  way.
- Source-data invariants (`source-data-invariants.json`) are SQL checks that every run makes on
  the seeded world. When the agent's seed changes, revise or drop each one that pins the old seed
  with `revise_invariant`, citing the seed file and quoting the new row. When the agent's seed
  does not explain the break, fix the data instead.

## Suite stage

- The environment is fixed. Repair scenarios that broke, drop the ones the new agent makes
  meaningless, add scenarios for what it newly does, and never rename one.
- Before adding, raise the target with `aim_for` to the size the suite will have.
- Every sub-goal the environment added must be named by at least one scenario; one scenario may
  cover several.
- Drop a sub-goal from scenarios with `retire_sub_goal` only after the environment retired it.
- A scenario that needs a tool or sub-goal the environment no longer has is dropped, not rewritten
  to do without it. `report_update` records why (the capability, the agent version) and keeps its
  key and last content, so it comes back on its own when the agent has the capability again.
- Scenarios the message lists as restored are already back in the suite under their own key. Keep
  each as it was and change a step only where its tool or arguments changed, then prove it. One
  that cannot be proved goes back to dropped and is reported; never drop, rename or rewrite one to
  pass, and never write a new scenario under a dropped key.
- Prove everything with `prove_scenarios`. Scenarios the person is still editing are listed at the
  end of the message. Only this message's list counts: a scenario an earlier message listed is
  no longer being edited and is repaired like any other. In a listed scenario keep what the
  person wrote and only carry over a mechanical change, such as a renamed tool or argument in its
  solution; leave it as it is otherwise, even when it fails.

## Ending the turn

End with `report_update(changed, notes)`. It runs this stage's checks and records the result.
If it reports problems, fix them and call it again; the last call is the one that counts.
`changed` is false only when nothing needed to change. Keep the notes short: what changed and
why, what you left out, and anything you could not check. Never put a credential, token or other
secret value in the notes.
