"""Concurrency tests for RunLedger.append (multi-thread and multi-process)."""

from __future__ import annotations

import multiprocessing
import threading
from pathlib import Path

from fi.alk.telemetry._ledger import RunLedger
from fi.alk.telemetry._row import canonical_row_address


def _make_row(tag: str) -> dict[str, object]:
    row: dict[str, object] = {
        "schema": "agent-learning.run.v1",
        "kind": "agent-learning.run",
        "evidence_class": "local",
        "tag": tag,
    }
    row["run_id"] = canonical_row_address(row)
    return row


def _proc_worker(root_str: str, worker_id: int, count: int) -> None:
    ledger = RunLedger(Path(root_str))
    for i in range(count):
        ledger.append(_make_row(f"proc-{worker_id}-{i}"))


def test_concurrent_threads_preserve_hash_chain(tmp_path: Path) -> None:
    """Multiple threads appending through separate RunLedger instances keep the chain intact."""
    threads_count = 6
    rows_per_thread = 15
    barrier = threading.Barrier(threads_count)
    errors: list[BaseException] = []

    def worker(idx: int) -> None:
        try:
            ledger = RunLedger(tmp_path)
            barrier.wait()
            for i in range(rows_per_thread):
                ledger.append(_make_row(f"thread-{idx}-{i}"))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(threads_count)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    verify = RunLedger(tmp_path).verify()
    assert verify["row_count"] == threads_count * rows_per_thread
    assert verify["chain_intact"] is True, verify["breaks"][:3]
    assert verify["breaks"] == []


def test_concurrent_processes_preserve_hash_chain(tmp_path: Path) -> None:
    """Multiple processes sharing one ledger directory keep the hash chain intact."""
    ctx = multiprocessing.get_context("spawn")
    procs_count = 4
    rows_per_proc = 15
    procs = [
        ctx.Process(target=_proc_worker, args=(str(tmp_path), i, rows_per_proc))
        for i in range(procs_count)
    ]
    for p in procs:
        p.start()
    for p in procs:
        p.join(timeout=30)
        assert p.exitcode == 0

    verify = RunLedger(tmp_path).verify()
    assert verify["row_count"] == procs_count * rows_per_proc
    assert verify["chain_intact"] is True, verify["breaks"][:3]
    assert verify["breaks"] == []
