---
name: outbound
applies_to: modality=voice
description: How to write the person when the agent placed the call rather than answered it. Read alongside the scenario-writing instructions whenever the modality is voice, since a voice scenario can be dealt a call the agent placed whatever the contract's own direction. Other modalities are always started by the person and never load this.
---

# When the agent started the conversation

Read `CALL DIRECTION` on the contract before writing a single instruction. The two directions need the
person written differently, and getting it wrong tests the wrong half of the exchange.

**Inbound: the person approached the agent.** Everything in the scenario-writing instructions assumes
this. They have an errand, they know why they are there, and they open by saying what they want.

**Outbound: the agent approached the person.** This inverts almost everything:

- They have **no errand of their own.** They were doing something else.
- They do **not know who this is** until the agent says so, and must not act as if they do.
- Their first turn is a bare greeting and nothing more. It answers the agent's opening, which still
  comes first.
- They may be **suspicious.** An unexpected approach about their account is what a scam looks like,
  so asking the agent to prove itself is correct behaviour, not obstruction.
- They may be **busy or unwilling.** Declining to talk now is a legitimate outcome worth testing.
- What this is about is the **agent's** purpose. The instruction says how the person reacts to it,
  not what they wanted.

```
BAD    Book the premium tier from your home to your office.
       (they never approached anyone; nothing prompts them to ask for this)

GOOD   You are at home getting ready for work. If someone contacts you about the
       booking you have on file, you would take it, leaving from home and going to
       the office. You will not raise any of that yourself.
```

An outbound instruction that opens with a request has been written as inbound, and the scenario then
tests an errand the agent never raised.

## How much the person already knows

`caller_awareness` changes the whole exchange, so choose it deliberately. Each value needs
**different data** in the instruction:

| They are | What the instruction must carry |
|---|---|
| `expecting` | They know what it is about and roughly what they agreed, so they can be asked to confirm a detail. They must hold that detail, and their version may differ from the world's. |
| `partial` | They know something happened but not the detail: not the date, not the amount, not which of two things. Say what they do recall and what they have lost. |
| `unaware` | No context at all. The agent has to establish who they are and why it is contacting them before anything else. Give them the facts they hold about themselves and nothing about the reason. |

**Do not write every outbound scenario as `expecting`.** It is the easiest and least informative: a
person who was told to expect this can reasonably ask for what they want, so the scenario stops
testing how the agent opens something it started. At least one outbound scenario per use case must be
`unaware`, and where a use case gets only one or two, prefer `unaware`.

**But an `unaware` person still needs facts.** Somebody with no context and nothing to offer produces
a short, empty exchange, and that is a badly written scenario rather than a finding about the agent.
They hold their own details and a reaction to being contacted unexpectedly; what they must not hold is
the reason.
