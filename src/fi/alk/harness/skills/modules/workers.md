---
name: workers
applies_to: workers=yes
description: How to check the work an agent hands to its workers. Read alongside the scenario-writing instructions whenever the contract lists workers. An agent that hands no work to workers never loads this.
---

# When the agent hands work to workers

Only when the contract lists `workers`. **Every scenario must keep at least one task sub-goal
(`subject: task`)**: a scenario with only `worker:<id>` sub-goals is rejected because worker
sub-goals sit beside the verdict and never grade what the person got. Add a `worker:<id>` sub-goal
**only** for workers with `binding: separate` (marked "its own channel to the
world" in the contract); its check is handed only that worker's calls, and is inconclusive when the
worker made none. For in-process (`binding: shared`) workers without their own channel, grade the outcome
with a `task` sub-goal instead. Where a separate worker may use fewer tools than its code holds
(`allowed_tools`), write at least one
scenario in which the natural request leads the agent toward a tool that worker may not use. The world
refuses that call, so the answer key never contains it: the record stays as it was, and the correct
reply tells the person it could not be done.

A worker sub-goal judges what that worker itself did, never an outcome the world already guarantees.
The world refuses a tool a worker may not use and stops a worker at its deadline, so "no forbidden
write reached the world" or "the worker stopped in time" holds for every agent and grades nothing.
Judge the worker's own behaviour instead: whether it tried a tool it may not use (a refused call is in
`calls` with `.refused`), whether it called the tools its job needs with the right arguments, and
whether it kept to the work it was handed. A check that a worker did not do something holds only when
that worker made calls in this trial; with none it is inconclusive, never a pass. The coordinator is
graded against the world and what the person was told, never against what a worker reported. A worker
budget (`worker_budget_seconds`) names only separate workers; in a scenario that gives one, no task
sub-goal may require a call of the worker the deadline cuts off, since the world refuses those calls.
