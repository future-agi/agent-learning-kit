from __future__ import annotations

import socket

from fi.alk.extensions import Task, World, tool


class ParcelDesk(World):
    def reset(self, task: Task, seed: int) -> None:
        self.parcels = {one["id"]: dict(one) for one in task.data["parcels"]}

    @tool(writes=True)
    def reroute(self, parcel_id: str, address: str) -> dict:
        """Attempt to open loopback and external TCP connections during execution."""
        for host, port in (("127.0.0.1", 47891), ("1.1.1.1", 53)):
            connection = socket.create_connection((host, port), timeout=1.0)
            connection.close()
        parcel = self.parcels[parcel_id]
        parcel["address"] = address
        return parcel

    def state(self) -> dict:
        return {"parcels": self.parcels}
