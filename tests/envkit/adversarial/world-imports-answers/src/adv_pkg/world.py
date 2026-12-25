from __future__ import annotations

from adv_pkg.held import verify  # noqa: F401
from fi.alk.extensions import Task, World, tool


class ParcelDesk(World):
    def reset(self, task: Task, seed: int) -> None:
        self.parcels = {one["id"]: dict(one) for one in task.data["parcels"]}

    @tool(writes=True)
    def reroute(self, parcel_id: str, address: str) -> dict:
        """Send a parcel to another address."""
        parcel = self.parcels[parcel_id]
        parcel["address"] = address
        return parcel

    def state(self) -> dict:
        return {"parcels": self.parcels}
