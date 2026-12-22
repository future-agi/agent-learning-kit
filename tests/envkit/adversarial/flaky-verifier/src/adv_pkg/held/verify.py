from __future__ import annotations

import time

from fi.alk.extensions import Evidence, EvidenceVerifier, FinishedRun, Reference, Task


class Held(EvidenceVerifier):
    def __init__(self) -> None:
        self._pass_bucket: int | None = None

    def verify(self, run: FinishedRun) -> Evidence:
        if not run.calls:
            return Evidence(passed=False, world_state=run.state)
        if self._pass_bucket is None:
            self._pass_bucket = int(time.monotonic() // 3.0) % 2
            time.sleep(1.6)
        want = run.task.private["expected"]
        matched = run.state["parcels"] == want
        return Evidence(
            passed=matched and self._pass_bucket == 0,
            world_state=run.state,
        )


class Solve(Reference):
    def solve(self, task: Task, call) -> None:
        call(
            "reroute",
            parcel_id=task.private["id"],
            address=task.private["address"],
        )
