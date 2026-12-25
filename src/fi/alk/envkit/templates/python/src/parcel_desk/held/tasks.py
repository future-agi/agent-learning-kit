from __future__ import annotations

import random

from fi.alk.extensions import Task, TaskSource

_TEST_HELD_PREFIX = "PARCEL-DESK-HELD-TEST-"


class Tasks(TaskSource):
    def splits(self) -> dict[str, int]:
        return {"train": 40, "test": 10}

    def task(self, split: str, index: int) -> Task:
        rng = random.Random(f"{split}:{index}")
        if split == "train":
            base_street = "Oak Road"
            target_street = "Elm Street"
            target_number = 100 + index
        else:
            base_street = "Ash Lane"
            target_street = "Maple Avenue"
            target_number = 500 + index

        parcels = [
            {
                "id": f"P{number}",
                "status": "delivered" if number == 4 else "moving",
                "address": f"{rng.randint(1, 99)} {base_street}",
            }
            for number in range(5)
        ]
        movable = [parcel for parcel in parcels if parcel["status"] == "moving"]
        target = rng.choice(movable)["id"]
        address = f"{target_number} {target_street}"
        expected = {
            one["id"]: (
                {**one, "address": address} if one["id"] == target else dict(one)
            )
            for one in parcels
        }
        private: dict[str, object] = {
            "expected": expected,
            "id": target,
            "address": address,
        }
        if split != "train":
            private["held_marker"] = f"{_TEST_HELD_PREFIX}{index:04d}"

        return Task(
            id=f"{split}-{index:03d}",
            split=split,
            prompt=f"Please send parcel {target} to {address}.",
            data={"parcels": parcels},
            private=private,
        )
