import asyncio
from datetime import datetime, timezone
from unittest.mock import Mock

import pytest

from fi.alk.harness.contract import AgentContract
from fi.alk.harness.run import simulation
from fi.alk.harness.run.grade import Result
from fi.alk.harness.scenario import Scenario


def test_simultaneous_local_runs_keep_separate_case_directories(tmp_path, monkeypatch):
    clock = Mock()
    clock.now.return_value = datetime(2026, 1, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(simulation, "datetime", clock)
    monkeypatch.setattr("fi.alk.harness.run.models.for_roles", lambda _: {})

    async def run_case(scenario, *args, **kwargs):
        return Result(scenario=scenario.name)

    monkeypatch.setattr(simulation, "_run_one", run_case)
    contract = AgentContract.model_construct(agent="support", modality="text")

    async def run_both():
        return await asyncio.gather(
            *(
                simulation.simulate(
                    [Scenario(name=name, instruction="Say hi")], contract, tmp_path
                )
                for name in ("welcome", "greeting")
            )
        )

    first, second = asyncio.run(run_both())
    assert first["run_id"] != second["run_id"]
    for run, case in [(first, "welcome"), (second, "greeting")]:
        stored = simulation.read_run(tmp_path, run["run_id"])
        assert [row["scenario"] for row in stored["scenarios"]] == [case]


def test_reusing_a_requested_run_directory_is_refused(tmp_path):
    contract = AgentContract.model_construct(agent="support", modality="text")
    root = simulation.run_root(tmp_path, "run-local")
    root.mkdir(parents=True)
    with pytest.raises(FileExistsError):
        asyncio.run(simulation.simulate([], contract, tmp_path, run_id="run-local"))
    assert not (root / simulation.RUN).exists()
