from __future__ import annotations

import json
from pathlib import Path

from fi.alk.harness.failure_reasons import export_buckets

_FIXTURE_PATH = Path(__file__).parent / "fixtures" / "alk_failure_buckets.v1.json"


def test_exported_buckets_match_frozen_contract_fixture() -> None:
    raw = _FIXTURE_PATH.read_text(encoding="utf-8")
    expected = json.loads(raw)
    exported = export_buckets()

    assert exported == expected
    assert json.dumps(exported, indent=2, sort_keys=True) + "\n" == raw
