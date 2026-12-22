"""Local HarnessJob host-derived runtime defaults and fast admission refusal."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from fi.alk.harness.executor import HarnessExecutor
from fi.alk.harness.job import (
    AgentConnection,
    ExecutionMode,
    HarnessJob,
    HarnessStage,
    RepositorySource,
    SourceKind,
)
from fi.alk.harness.process_runtime import admit_parallelism
from fi.simulate.runtime.spec import RuntimeRequirements


def _local_job(source: Path, *, runtime: RuntimeRequirements | None = None) -> HarnessJob:
    kwargs: dict = {
        "job_id": "local-job-1",
        "run_id": "local-run-1",
        "execution": ExecutionMode.LOCAL,
        "source": RepositorySource(
            kind=SourceKind.LOCAL_REPOSITORY,
            local_path=str(source),
        ),
        "agent": AgentConnection(connector="auto"),
        "scenario_count": 2,
    }
    if runtime is not None:
        kwargs["runtime"] = runtime
    return HarnessJob(**kwargs)


def test_local_harness_job_defaults_to_host_runtime_limits_passing_admission(
    tmp_path: Path,
) -> None:
    job = _local_job(tmp_path)

    assert job.runtime.cpu_units >= 2
    assert job.runtime.memory_mb >= 2048
    assert (
        admit_parallelism(
            job.runtime.parallelism,
            cpu_observed=None,
            mem_observed_gib=None,
            cpu_declared=float(job.runtime.cpu_units),
            mem_declared_gib=job.runtime.memory_mb / 1024.0,
        )
        >= 1
    )


def test_local_harness_job_preserves_explicit_runtime_requirements(
    tmp_path: Path,
) -> None:
    explicit = RuntimeRequirements(cpu_units=1, memory_mb=512)
    job = _local_job(tmp_path, runtime=explicit)

    assert job.runtime.cpu_units == 1
    assert job.runtime.memory_mb == 512


@pytest.mark.asyncio
async def test_executor_fails_fast_when_local_job_resources_cannot_pass_admission(
    tmp_path: Path,
) -> None:
    source = tmp_path / "repo"
    source.mkdir()
    output = tmp_path / "out"
    job = _local_job(
        source, runtime=RuntimeRequirements(cpu_units=1, memory_mb=512)
    )
    mock_auto = AsyncMock()

    with patch("fi.alk.harness.cli._auto", mock_auto):
        status = await HarnessExecutor().run(job, source=source, output=output)

    assert status.stage is HarnessStage.FAILED
    assert status.failure is not None
    assert status.failure.code == "resource_capacity_unavailable"
    mock_auto.assert_not_awaited()
