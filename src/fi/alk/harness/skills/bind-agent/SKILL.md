---
name: bind-agent
description: Binds a customer's agent to a prebuilt environment it was not built for - maps the agent's own tools onto the environment's, proves the mapping on every scenario, and reports where the agent's instructions conflict with the environment's policy. Use when the work is adapting an agent to a prebuilt environment.
---

# Bind an agent to a prebuilt environment

The environment and its test suite are sealed and shared: you never change them. The agent is
inspected already: its admitted tools are listed in your brief. Your work is the **binding**, the
declarative mapping that turns each call the agent makes, in its own vocabulary, into calls on the
environment's tools. Code decides everything else: whether a binding is valid, whether it proves,
and whether it is sealed.

## How the work goes

1. Read the brief: the environment's tools and policy, the world's tables, the agent's admitted
   tools, and the scenario index (keys, reference tool names and shared check names). Fetch
   `read_adaptation_detail` with `kind="scenario"` and the scenario key for its instructions,
   persona, setup and reference solutions, or `kind="check"` and the check name for its definition.
   Each reply is a page of JSON text: follow `next_offset` until null and join the pages to read
   the complete detail. Fetch details as needed for mapping or proof failures; do not read the
   whole suite up front. Read rows with `world_rows`
   whenever you need the real formats of names, dates, identifiers or enum values.
2. When the agent has exactly the environment's tools, called with the environment's own
   arguments (the brief says the mode is `canonical`), or has no tools (`conversation_only`),
   there is no binding to write: go to step 4. When it has only some of them, each called as-is,
   the harness has already submitted the binding that maps each onto itself (the brief says so),
   so it is served its own tools and no others: go to `run_proof`. A tool with the environment's
   name but other arguments is listed under "same name, different arguments" and is mapped like
   any other.
3. Write the binding and submit it with `submit_binding`. Code derives the trajectory of every
   scenario whose reference solution the binding inverts (an agent tool mapped onto one
   environment tool, its arguments renamed, converted, mapped or aliased); the reply says how many
   it derived and which scenarios still need a trajectory from you, with the reason. Read those
   scenarios' complete details and relevant checks before writing their trajectories. Write those
   and submit again (a derived trajectory always stands over a written one). A refusal
   lists exactly what is wrong; fix it and submit again. Then `run_proof`. It replays every trajectory through the binding on a fresh PostgreSQL world and
   says, per scenario, `proved`, `failed` (with the reason) or `unscorable`. Repair what failed once. If the pairing or agent cannot satisfy a case, call
   `request_adaptation_help` with the concrete blocker. After two unsuccessful proofs code pauses
   for the person; do not keep resubmitting. The person may authorize another repair, choose a new
   mapping or agent in a fresh adaptation, or cancel. A tool the environment cannot serve is `unsupported`, with the
   reason: never bend a mapping to make a scenario pass.
4. Compare the agent's own instructions with the environment's policy rules and call
   `report_conflicts` with every rule the agent's instructions contradict or ignore - for example
   a different notice period, no identity check, or a different hand-off. Report an empty list
   when there are none. Quote the agent; do not guess.
5. Call `finish_adaptation`. It checks the proof and conflicts, asks the person to approve the
   binding, and seals it. If they decline, ask what they want changed; if the binding cannot be
   proved, call `request_adaptation_help` with the reason. Never change the reviewed pairing,
   discard a failed case, or treat a recovery answer as final approval.

Scenarios the binding cannot reach stay in the suite and are reported `unscorable`. Changing the
suite is not part of this work.

## The mapping language

A tool_routed binding maps each agent tool onto environment operations, declaratively:

binding = {"tools": [ToolBinding, one per agent tool, each agent tool exactly once],
  "fixtures": {name: JSON}, "aliases": {table: {agent value: environment value}},
  "rendering": {slot: string}}

ToolBinding is either mapped:
  {"agent_tool": "<agent tool name>", "steps": [{"id": "<slug unique in the entry>", "tool":
  "<environment tool>", "arguments": {"<environment argument>": Value}}],
  "response": {"template": "<Jinja2>"} or {"value": Value} (optional)}
or {"agent_tool": "<name>", "unsupported": "<reason>"} when no environment tool can serve it.

A Value is exactly one of:
  {"arg": "<JMESPath over the agent's arguments>"} (a plain name is a rename: the first field must
  be a parameter of the agent tool), {"step": "<earlier step id>", "path": "<JMESPath>"} (a value
  from an earlier step's result), {"fixture": "<name>"}, {"const": JSON} (only for an argument the
  environment tool does NOT require), {"concat": [Value, ...], "separator": "<string>"},
  {"object": {key: Value}} or {"list": [Value, ...]}.

Any Value may add modifiers, applied in order: "convert": one of string, integer, number, boolean,
lower, upper, trim, digits, date (to YYYY-MM-DD from ISO, MM/DD/YYYY, "Month D, YYYY", "D Month
YYYY"), time (to HH:MM), datetime (to YYYY-MM-DDTHH:MM); then "map": {"<from>": JSON} (an unmapped
value is invalid); then "alias": "<table in aliases>" (an unknown value is invalid).

Every required environment argument must be present and must come from the agent's arguments, an
earlier step or a fixture: a binding never supplies the answer itself. Templates see `args`,
`steps` (id -> result) and `fixtures`, with filters `json` and `alias_back(table)`. Without a
response the agent receives the last step's result. Whatever the agent receives is what the
trace records and the checks read for that call, never the richer result the world returned. One
agent call runs its steps in order in one transaction: the first refusal rolls it back.

## How a binding is proved

For every scenario, on a fresh world with its setup applied, your trajectory (the calls the agent
would make, in the agent's own tool vocabulary and argument formats, `{"tool", "arguments"}`) runs
through the binding and must leave the world so that the scenario's checks hold, exactly as its
reference solution (in environment vocabulary) does. Then adversarial variants must FAIL the checks:
no calls at all, each state-changing call removed, and each state-changing call with every string
argument replaced by garbage. A scenario whose reference solution uses an environment tool no
mapped step reaches is unscorable and needs no trajectory. Write trajectories the way the agent
really would call its tools: its names, formats and casing, as its tool schemas and prompt describe
them. Every call is checked against the agent's own tool schema, as a run checks it: a call the
schema refuses is refused at submission, never derived, and fails a scenario it appears in.
