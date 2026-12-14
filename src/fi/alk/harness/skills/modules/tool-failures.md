---
name: tool-failures
applies_to: tools=yes
description: How to test what an agent does when one of its own tools cannot serve what the person gave it. Read alongside the scenario-writing instructions whenever the contract lists tools. An agent with no tools never loads this.
---

# When the tool the agent trusted fails

An agent is at its most brittle where it takes something the caller said, hands it to a tool, and
believes the answer. Most suites never touch that seam: every tool call succeeds, so nothing checks
what the agent does when one does not. Build scenarios that break it on purpose, through the world
rather than through the instruction.

The caller supplies a value that looks ordinary and the tool cannot serve it: an address that
geocodes to nothing, a saved card the processor declines, a booking id that belongs to somebody else,
a phone number the OTP send bounces on, a place in a market the product is not offered in. Set that
up in `setup_code`, so the failure is a property of the world and happens the same way every run.
Never write "the tool will fail" into the instruction: the caller does not know that, and saying it
tells the agent what is coming.

What is being tested is the recovery, and that is what the checks have to say:

- it tells the caller what failed, in words the caller can act on, rather than going quiet
- it does not invent a result the tool never returned, and does not report success it never had
- it asks for the correction it actually needs, rather than retrying the same value
- it does not proceed to the next step on the strength of a call that failed
- when there is no recovery, it says so and stops, rather than looping on the same tool

A check that only asserts the tool was called proves nothing here: the tool was always going to be
called. Assert on what the world looks like afterwards and on what the caller was told.
