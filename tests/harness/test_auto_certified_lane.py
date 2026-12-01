import asyncio
from datetime import datetime, timezone

import pytest

from fi.alk.harness import cli, local_certified_runtime
from fi.alk.harness.executor import HarnessExecutor
from fi.alk.harness.job import HarnessJob, HarnessJobStatus
from fi.alk.harness.process_runtime import admit_parallelism


@pytest.mark.parametrize(
    "cpus,total_mb,expected_cpu,expected_memory",
    [(16, 65536, 4, 8192), (3, 8192, 3, 4096), (1, 1024, 2, 2048),
     (None, 0, 2, 2048)],
)
def test_local_runtime_requirements_never_below_admission(
    monkeypatch, cpus, total_mb, expected_cpu, expected_memory
):
    monkeypatch.setattr(local_certified_runtime.os, "cpu_count", lambda: cpus)
    monkeypatch.setattr(
        local_certified_runtime.os, "sysconf",
        lambda name: {"SC_PAGE_SIZE": 4096, "SC_PHYS_PAGES": total_mb * 256}[name],
    )
    runtime = local_certified_runtime.local_runtime_requirements()
    assert (runtime.cpu_units, runtime.memory_mb) == (expected_cpu, expected_memory)
    assert admit_parallelism(
        1, cpu_observed=None, mem_observed_gib=None,
        cpu_declared=runtime.cpu_units, mem_declared_gib=runtime.memory_mb / 1024,
    ) == 1


@pytest.mark.parametrize("error", [OSError, ValueError, AttributeError])
def test_local_runtime_requirements_memory_fallback(monkeypatch, error):
    def unavailable(name):
        raise error("unavailable")

    monkeypatch.setattr(local_certified_runtime.os, "sysconf", unavailable)
    assert local_certified_runtime.local_runtime_requirements().memory_mb == 2048
