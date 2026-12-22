---
name: alk-env
description: Build, test and certify an RL environment package for the Agent Learning Kit. Use when
  asked to create, change, fork or publish an RL environment, or to add tasks, tools or a verifier.
---
# Build an ALK environment

Done means `alk env certify` exits 0. Do not report success before it does.

1. Run `alk env init DIR --template python`, then `alk env test DIR`. It must pass before you edit.
2. Ask only what you cannot infer: what the agent does, what ends a task, how success is measured.
3. Write in this order, running `alk env test` after each: world, tasks, reference, verifier.
4. Run `alk env certify DIR`. Fix what it names. Never change a check to make it pass.

Rules
- Anything that reveals an answer goes in `Task.private`, or in a file matched by `withheld`.
- The verifier reads `run.state` and `run.calls`. It does not trust what the agent says it did.
- Return `passed=None` when you cannot measure. Never return a failure for your own fault.
- Same task and seed, same world. Use `random.Random(seed)`. No clock, no network.
- Set `license.package`. If you do not know where data came from, write `UNVERIFIED` and tell the person.
- Never run `alk env push` unless the person asked for it in this conversation.

When a check fails
- `reference_fails`: the reference or the verifier is wrong. Print `run.state`.
- `vacuous_nop`: doing nothing passes. The verifier does not test the change.
- `withheld_leak`: an answer is in the prompt, a tool description or the first observation.
- `digest_changed`: something in `reset` or `TaskSource` is random or depends on time.
