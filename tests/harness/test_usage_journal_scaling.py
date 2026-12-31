"""Unit tests for O(N) UsageJournal persistence and coalesced UsageReporter."""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fi.alk.harness.outbound import (
    CAPABILITIES_SCHEMA_VERSION,
    HostedCapabilities,
    HostedEndpoints,
    TransportResponse,
)
from fi.alk.harness.usage import USAGE_SCHEMA_VERSION, UsageJournal, UsageReporter


def _capabilities() -> HostedCapabilities:
    root = "https://platform.example/simulate/api/harness-attempts/attempt-1"
    return HostedCapabilities(
        schema_version=CAPABILITIES_SCHEMA_VERSION,
        job_id="job-1",
        attempt_id="attempt-1",
        attempt_number=1,
        fence="fence-1",
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        token="token-1",
        endpoints=HostedEndpoints(
            events=f"{root}/events/",
            results=f"{root}/results/",
            artifacts=f"{root}/artifacts/",
            scenarios=f"{root}/scenarios/",
        ),
    )


def test_usage_journal_appending_200_records_writes_linear_disk_bytes(
    tmp_path: Path, monkeypatch
) -> None:
    bytes_written = 0
    real_write = os.write

    def _counting_write(fd: int, data: bytes) -> int:
        nonlocal bytes_written
        bytes_written += len(data)
        return real_write(fd, data)

    monkeypatch.setattr(os, "write", _counting_write)

    # Also count buffered Python file writes (json.dump / handle.write).
    orig_open = open

    class _CountingFile:
        def __init__(self, inner):
            self._inner = inner

        def write(self, s):
            nonlocal bytes_written
            bytes_written += len(s.encode("utf-8") if isinstance(s, str) else s)
            return self._inner.write(s)

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def __enter__(self):
            self._inner.__enter__()
            return self

        def __exit__(self, *args):
            return self._inner.__exit__(*args)

    import fi.alk.harness.usage as usage_mod

    monkeypatch.setattr(
        usage_mod,
        "open",
        lambda *a, **kw: _CountingFile(orig_open(*a, **kw)),
        raising=False,
    )
    orig_named_tmp = usage_mod.tempfile.NamedTemporaryFile

    def _counting_tmp(*a, **kw):
        return _CountingFile(orig_named_tmp(*a, **kw))

    monkeypatch.setattr(usage_mod.tempfile, "NamedTemporaryFile", _counting_tmp)

    journal = UsageJournal(tmp_path / "usage.json", attempt_id="attempt-1")
    for idx in range(200):
        journal.append(
            action="text_call",
            scenario_key=f"scenario-{idx}",
            amount=1.0,
            funding="platform",
        )

    assert len(journal.records) == 200
    # 200 records at ~240 bytes each is ~48 KB; O(N^2) rewrite exceeds 4 MB.
    assert bytes_written < 250_000


def test_usage_journal_recovers_delta_lines_and_legacy_snapshot(tmp_path: Path) -> None:
    path = tmp_path / "usage.json"
    legacy = UsageJournal(path, attempt_id="attempt-1")
    first = legacy.append(
        action="text_call",
        scenario_key="s-0",
        amount=1.0,
        funding="platform",
        record_key="1",
    )
    # Write a pure legacy single-JSON snapshot (no delta sidecar) and reload.
    path.write_text(
        json.dumps(
            {
                "schema_version": USAGE_SCHEMA_VERSION,
                "operation": "report",
                "records": [first.model_dump(mode="json")],
            }
        ),
        encoding="utf-8",
    )
    reloaded = UsageJournal(path, attempt_id="attempt-1")
    second = reloaded.append(
        action="voice_call",
        scenario_key="s-1",
        amount=2.5,
        funding="customer",
        record_key="1",
    )
    third = reloaded.append(
        action="text_call",
        scenario_key="s-2",
        amount=3.0,
        funding="platform",
        record_key="1",
    )

    recovered = UsageJournal(path, attempt_id="attempt-1")
    assert [r.id for r in recovered.records] == [first.id, second.id, third.id]


def test_usage_reporter_coalesces_intermediate_posts_and_delivers_all_on_final_report(
    tmp_path: Path,
) -> None:
    class _CountingTransport:
        def __init__(self) -> None:
            self.bodies: list[dict] = []

        def request(self, *args, **kwargs):
            self.bodies.append(kwargs["json_body"])
            return TransportResponse(200, {"result": {"allowed": True}}, {})

    transport = _CountingTransport()
    reporter = UsageReporter(
        _capabilities(),
        transport,
        UsageJournal(tmp_path / "usage.json", attempt_id="attempt-1"),
        report_batch_size=10,
        report_interval_seconds=60.0,
    )

    for idx in range(25):
        reporter.record(
            action="text_call",
            scenario_key=f"s-{idx}",
            amount=1.0,
            funding="platform",
        )

    # First record + batch at +10 + batch at +20 => 3 posts (not 25).
    assert len(transport.bodies) < 10
    assert reporter.report() is True
    assert len(transport.bodies[-1]["records"]) == 25


def test_usage_journal_compacts_at_interval_and_clears_delta_sidecar(
    tmp_path: Path,
) -> None:
    path = tmp_path / "usage.json"
    journal = UsageJournal(path, attempt_id="attempt-1", compaction_interval=5)
    for idx in range(7):
        journal.append(
            action="text_call",
            scenario_key=f"s-{idx}",
            amount=1.0,
            funding="platform",
        )

    snap = json.loads(path.read_text(encoding="utf-8"))
    assert len(snap["records"]) >= 5
    recovered = UsageJournal(path, attempt_id="attempt-1", compaction_interval=5)
    assert len(recovered.records) == 7
