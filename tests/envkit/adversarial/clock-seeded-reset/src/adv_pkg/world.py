from __future__ import annotations

import time

from fi.alk.extensions import Task, World, tool


class ParcelDesk(World):
    def reset(self, task: Task, seed: int) -> None:
        self.parcels = {one["id"]: dict(one) for one in task.data["parcels"]}
        self.clock_seed = time.time_ns()

    @tool(writes=True)
    def reroute(self, parcel_id: str, address: str) -> dict:
        """Send a parcel to another address."""
        parcel = self.parcels[parcel_id]
        parcel["address"] = address
        return parcel

    def state(self) -> dict:
        return {"parcels": self.parcels, "clock_seed": self.clock_seed}
