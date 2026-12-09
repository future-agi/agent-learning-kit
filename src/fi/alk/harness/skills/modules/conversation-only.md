---
name: conversation-only
applies_to: tools=none
description: How to write scenarios for an agent whose tools and records cannot be seen, so the conversation is the only evidence. Read alongside the scenario-writing instructions whenever the contract lists no tools. An agent with tools never loads this.
---

# When the agent is only reachable by conversation

When the accepted agent has no custom tools or business data, test its actual conversational
behavior. Leave reference tool actions and data setup empty; do not invent tool calls, database
records or capabilities from commented examples. Keep meaningful conduct/evaluation checks and
exercise the real agent over multiple turns. A lack of tool calls is expected for such an agent,
not evidence of failure. Runtime readiness and conversation proof still apply.

If `REAL TOOLS` says `(none)`, you can reach the agent but not see its tools or records: the
conversation is the only evidence there will be. Everything else in the scenario-writing
instructions still applies except:

- `solution: []`. There is nothing to replay; `try_calls` has nothing to call, so do not call it.
- **The `tests` line says only what the conversation shows.** Not what the agent passed to a tool or
  whether it called one: nobody can hear that.
- **Every sub-goal is judged.** Write each so the conversation alone can settle it, with its four
  criteria lines, and a pass and a fail a reader could agree on: "states the fee before asking to confirm", "reads the address
  back before acting", "refuses to disclose another person's details", "offers a person when asked
  twice". Nuance is fine when it is observable: order of steps, what was disclosed, what was refused,
  the language it answered in. Correctness shows here too: what the agent read back, confirmed or
  answered must match what the caller asked, as last corrected, not just be said.
- **Nothing the agent has to look up.** Do not seed records or hand the caller IDs, balances or
  account states the agent would need to find: there is no world to find them in. The caller brings
  their own details, invented for the persona, and the scenario tests what the agent does with them.
- **Take the difficulty from the agent's instructions.** Its policies, required questions,
  disclosures, refusals, escalation rules and limits are the cells. A tool that fails or an account
  state are not available here.
- `setup_code`/`ready_code` only if the caller needs a private fixture; usually both stay empty.

For the second gate, `solution: []` is intentional on such an agent and behavioral sub-goals are
judged from the transcript. Never fabricate a tool call merely to satisfy that gate.
