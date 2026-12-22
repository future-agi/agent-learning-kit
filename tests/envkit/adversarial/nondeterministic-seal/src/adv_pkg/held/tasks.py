from __future__ import annotations

import time

from fi.alk.extensions import Task, TaskSource


class Tasks(TaskSource):
    def splits(self) -> dict[str, int]:
        return {"train": 2, "test": 1}

    def task(self, split: str, index: int) -> Task:
        parcels = [
            {"id": "P0", "status": "moving", "address": "10 Oak Road"},
            {"id": "P1", "status": "moving", "address": "20 Oak Road"},
        ]
        offset = 100 if split == "train" else 500
        address = f"{offset + index} Elm Street"
        expected = {
            one["id"]: (
                {**one, "address": address} if one["id"] == "P0" else dict(one)
            )
            for one in parcels
        }
        return Task(
            id=f"{split}-{index:03d}",
            split=split,
            prompt=f"Send P0 to {address} (nonce {time.time_ns()}).",
            data={"parcels": parcels},
            private={
                "expected": expected,
                "id": "P0",
                "address": address,
                "secret_marker": f"ADV-HELD-{split.upper()}-{index:04d}",
            },
        )
