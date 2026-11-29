import json

import pytest

from fi.alk.harness import world_snapshot
from fi.alk.harness.call_runner import TrialRecords, sealed_seed


@pytest.mark.parametrize(
    ("seed_count", "start_count"), [(5001, 5001), (5001, 1), (1, 5001)]
)
def test_seed_receipt_identifies_incomplete_table_comparison(
    tmp_path, monkeypatch, seed_count, start_count
):
    def snapshot(count, status):
        return world_snapshot.from_rows(
            {
                "orders": (["id"], [{"id": i, "status": status} for i in range(count)]),
                "settings": (["id"], [{"id": 1}]),
            }
        )

    baseline = snapshot(seed_count, "open")
    start = snapshot(start_count, "closed")
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    (artifacts / "build.json").write_text(
        json.dumps({"stores": [{"seed_digest": world_snapshot.digest(baseline)}]})
    )
    monkeypatch.setattr(world_snapshot, "snapshot", lambda dsn: start)
    records = TrialRecords(sealed_seed(tmp_path))
    records.start("trial", "synthetic")
    receipt = records.end("trial", "synthetic")["start"]
    assert receipt["state"] == "unknown"
    assert receipt["against"] == "sealed_seed"
    assert receipt["tables"] == []
    assert receipt["skipped"] == [{"table": "orders", "why": "over 5000 rows"}]


def test_changed_covered_table_proves_difference_despite_skipped_table():
    orders = (["id"], [{"id": i} for i in range(world_snapshot.MAX_ROWS + 1)])

    def digest(value):
        return world_snapshot.digest(
            world_snapshot.from_rows(
                {"orders": orders, "settings": (["id"], [{"id": 1, "v": value}])}
            )
        )

    assert world_snapshot.start_state(digest("a"), digest("b")) == {
        "state": "differs",
        "tables": ["settings"],
        "skipped": [{"table": "orders", "why": "over 5000 rows"}],
    }
