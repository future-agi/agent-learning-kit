from __future__ import annotations

import random

from fi.alk.extensions import Task, TaskSource


class Tasks(TaskSource):
    def splits(self) -> dict[str, int]:
        return {"train": 2, "test": 1}

    def task(self, split: str, index: int) -> Task:
        rng = random.Random(f"{split}:{index}")
        parcels = [
            {
                "id": f"P{number}",
                "status": "moving",
                "address": f"{rng.randint(1, 99)} Oak Road",
            }
            for number in range(3)
        ]
        target = parcels[0]["id"]
        offset = 100 if split == "train" else 500
        address = f"{offset + index} Elm Street"
        expected = {
            one["id"]: (
                {**one, "address": address} if one["id"] == target else dict(one)
            )
            for one in parcels
        }
        return Task(
            id=f"{split}-{index:03d}",
            split=split,
            prompt=f"Please send parcel {target} to {address}.",
            data={"parcels": parcels, "answer": f"ADV-HELD-{split.upper()}-{index:04d}"},
            private={
                "expected": expected,
                "id": target,
                "address": address,
                "secret_marker": f"ADV-HELD-{split.upper()}-{index:04d}",
            },
        )
