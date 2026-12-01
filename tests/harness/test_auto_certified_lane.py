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


@pytest.fixture
def auto_args(tmp_path, monkeypatch):
    monkeypatch.delenv("ALK_LEGACY_LANE", raising=False)
    monkeypatch.setenv("ALK_TELEMETRY", "off")
    source = tmp_path / "source"
    source.mkdir()
    (source / ".env").write_text("PROVIDER_KEY=\n")
    (source / ".env.local").write_text("SERVICE_URL=\n")
    args = cli.build_parser().parse_args([
        "auto", "--path", str(source), "--out", str(tmp_path / "out"),
        "--count", "2", "--model", "author-model", "--run-model", "call-model",
    ])
    args.adjustments_path = str(tmp_path / "adjustments.jsonl")

    async def unexpected(*args, **kwargs):
        pytest.fail("unexpected in-process execution")

    monkeypatch.setattr(cli, "_auto_stages", unexpected)
    return args


def status_for(job, stage="completed", detail=None, failure=None):
    return HarnessJobStatus(
        job_id=job.job_id, run_id=job.run_id, stage=stage, detail=detail,
        failure=failure, updated_at=datetime.now(timezone.utc),
        completed_scenarios=2, total_scenarios=2,
    )


@pytest.mark.parametrize("legacy", [None, "0"])
def test_cli_auto_builds_certified_job(auto_args, monkeypatch, legacy):
    from pathlib import Path

    if legacy is not None:
        monkeypatch.setenv("ALK_LEGACY_LANE", legacy)
    captured = []

    async def run(self, job, **kwargs):
        captured.append(job)
        assert job.metadata["generic_harness_v1"] is True
        assert job.metadata["agent_name"] == "source"
        assert job.metadata["source_kind"] == "repo"
        assert job.scenario_count == 2
        assert job.execution.value == "local"
        assert job.source.local_path == auto_args.path
        assert {name: ref.model_dump(exclude_none=True) for name, ref in job.agent.secret_refs.items()} == {
            name: {"manager": "env", "key": name, "purpose": "target_provider"}
            for name in cli._declared_connection_env_names(Path(auto_args.path))
        }
        assert job.runtime.cpu_units >= 2
        assert job.runtime.memory_mb >= 2048
        assert kwargs == {
            "source": Path(auto_args.path), "output": Path(auto_args.out),
            "model": "author-model", "run_model": "call-model",
            "adjustments_path": Path(auto_args.adjustments_path),
        }
        return status_for(job)

    monkeypatch.setattr(HarnessExecutor, "run", run)
    assert asyncio.run(cli._auto(auto_args)) == 0
    assert len(captured) == 1


@pytest.mark.parametrize("stage,detail,expected", [
    ("completed", None, 0), ("completed", "agent checks failed", 2),
    ("failed", "exit 1", 1),
])
def test_certified_exit_status(auto_args, monkeypatch, stage, detail, expected):
    async def run(self, job, **kwargs):
        return status_for(job, stage, detail)

    monkeypatch.setattr(HarnessExecutor, "run", run)
    assert asyncio.run(cli._auto(auto_args)) == expected


@pytest.mark.parametrize("marker", [None, "compose.yml", "docker-compose.yaml", "Dockerfile"])
def test_unsupported_runtime_hint(auto_args, monkeypatch, capsys, marker):
    # The live gate ended in generic_runtime_validation_failed after repair, not a compose code.
    from pathlib import Path

    if marker:
        (Path(auto_args.path) / marker).write_text("")

    async def run(self, job, **kwargs):
        return status_for(job, "failed", failure={
            "domain": "environment", "stage": "validating_environment",
            "code": "generic_runtime_validation_failed", "message": "readiness probe did not pass",
        })

    monkeypatch.setattr(HarnessExecutor, "run", run)
    assert asyncio.run(cli._auto(auto_args)) == 1
    assert capsys.readouterr().err == (
        "" if marker is None else
        "this agent's Compose/Docker setup is not supported by the certified lane yet; "
        "rerun with ALK_LEGACY_LANE=1\n"
    )


@pytest.mark.parametrize("reentry", [False, True])
def test_executor_reentry_and_legacy_do_not_call_executor(auto_args, monkeypatch, reentry):
    existing = HarnessJob(
        job_id="worker", run_id="worker", execution="local",
        source={"kind": "local_repository", "local_path": auto_args.path},
        agent={"connector": "auto"},
    )
    if reentry:
        auto_args.job = existing
    else:
        monkeypatch.setenv("ALK_LEGACY_LANE", "1")
    calls = []

    async def unexpected(*args, **kwargs):
        pytest.fail("unexpected executor call")

    async def stages(args, source, name, destination, loaded, job):
        calls.append(job)
        if reentry:
            assert job is existing
        else:
            assert "generic_harness_v1" not in job.metadata
        return 2

    monkeypatch.setattr(HarnessExecutor, "run", unexpected)
    monkeypatch.setattr(cli, "_auto_stages", stages)
    assert asyncio.run(cli._auto(auto_args)) == 2
    assert len(calls) == 1
