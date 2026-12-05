import json
import os

from fi.alk.harness import sessions


def test_runs_tab_uses_newer_local_report_for_the_same_case(tmp_path):
    root = tmp_path / "runs" / "run-20260101-000000"
    case = root / "support"
    case.mkdir(parents=True)
    (case / "result.json").write_text(
        json.dumps({"scenario": "support", "passed": False})
    )
    modern = root / "run.json"
    modern.write_text("{}")
    local = tmp_path / "runs.json"
    local.write_text(json.dumps([{"scenario": "support", "passed": True}]))
    os.utime(modern, (100, 100))
    os.utime(local, (101, 101))

    assert sessions._runs(tmp_path) == [{"scenario": "support", "passed": True}]
