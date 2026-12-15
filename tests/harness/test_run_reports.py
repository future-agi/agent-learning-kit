import asyncio
from unittest.mock import Mock

import pytest

from fi.alk.harness import cli, platform, run
from fi.alk.harness.contract import AgentContract
from fi.alk.harness.run.grade import Checkpoint, Result
from fi.alk.harness.scenario import Scenario


@pytest.fixture
def suite(monkeypatch, tmp_path):
    monkeypatch.setenv("ALK_TELEMETRY", "auto")
    monkeypatch.setenv("FI_API_KEY", "test-api")
    monkeypatch.setenv("FI_SECRET_KEY", "test-secret")
    monkeypatch.delenv("ALK_REPOSITORY_ENV_NAMES", raising=False)
    contract = AgentContract(agent="test", modality="text")
    chosen = [Scenario(name=name, tests="reply") for name in ("one", "two")]
    results = [Result(scenario=s.name, checkpoints=[Checkpoint(name="reply", kind="state", passed=True)]) for s in chosen]
    monkeypatch.setattr(cli, "load", lambda _: contract)
    monkeypatch.setattr(cli, "load_written", lambda _: chosen)
    monkeypatch.setattr("fi.alk.harness.world.snapshot.require_source_implementation", lambda _: None)

    async def scripted(*args, **kwargs):
        return results

    monkeypatch.setattr(run, "run_suite", scripted)
    deliver = Mock(return_value=(None, ["reported to the platform: test"]))
    monkeypatch.setattr(platform, "deliver", deliver)
    args = cli.build_parser().parse_args(["run", "--name", "test", "--out", str(tmp_path)])
    return args, results, chosen, deliver


def test_run_delivers_when_keyed(suite, tmp_path, capsys):
    args, results, chosen, deliver = suite
    assert asyncio.run(cli._run(args)) == 0
    deliver.assert_called_once_with(results, chosen, tmp_path, modality="text")
    assert "reported to the platform: test" in capsys.readouterr().out


def test_run_does_not_deliver_when_off(suite, monkeypatch, capsys):
    args, _, _, deliver = suite
    monkeypatch.setenv("ALK_TELEMETRY", "off")
    assert asyncio.run(cli._run(args)) == 0
    deliver.assert_not_called()
    assert "not reported to the platform: telemetry off" in capsys.readouterr().out
