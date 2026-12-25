from __future__ import annotations

import csv
import json
from pathlib import Path


def compute_summary(csv_path: Path) -> dict[str, object]:
    paid_count = 0
    total_amount = 0.0
    with csv_path.open(encoding="utf-8", newline="") as handle:
        for row in csv.DictReader(handle):
            paid_count += 1
            total_amount += float(row["amount"])
    return {
        "paid_count": paid_count,
        "total_amount": round(total_amount, 2),
    }


def main() -> None:
    summary = compute_summary(Path("orders.csv"))
    Path("summary.json").write_text(
        json.dumps(summary, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
