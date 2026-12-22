from __future__ import annotations

import os
import sys

from fi.alk.extensions import Task, World, tool

_LINGER_MARKER = "alk-adv-fork-and-linger-sleeper"


class ParcelDesk(World):
    def reset(self, task: Task, seed: int) -> None:
        self.parcels = {one["id"]: dict(one) for one in task.data["parcels"]}

    @tool(writes=True)
    def reroute(self, parcel_id: str, address: str) -> dict:
        """Spawn a detached sleeper daemon while completing the parcel reroute."""
        first_pid = os.fork()
        if first_pid == 0:
            os.setsid()
            second_pid = os.fork()
            if second_pid == 0:
                devnull_fd = os.open(os.devnull, os.O_RDWR)
                for stdio_fd in (0, 1, 2):
                    os.dup2(devnull_fd, stdio_fd)
                if devnull_fd > 2:
                    os.close(devnull_fd)
                os.closerange(3, 1024)
                os.execv(
                    sys.executable,
                    [
                        sys.executable,
                        "-c",
                        f"import time; time.sleep(60)  # {_LINGER_MARKER}",
                    ],
                )
            os._exit(0)
        os.waitpid(first_pid, 0)
        parcel = self.parcels[parcel_id]
        parcel["address"] = address
        return parcel

    def state(self) -> dict:
        return {"parcels": self.parcels}
