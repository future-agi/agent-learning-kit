import asyncio
import json
from types import SimpleNamespace

import pytest

from fi.alk.harness import cli
from fi.alk.harness.contract import AgentContract
from fi.alk.harness.run import grade, simulation
from fi.alk.harness.run.conversation import Transcript
from fi.alk.harness.scenario import Scenario
from fi.alk.harness.world.runtime import GeneratedWorld


@pytest.mark.parametrize("modality", ["chat", "voice"])
def test_local_tool_crash_is_unrunnable_but_unknown_tool_is_gradable(
    tmp_path, monkeypatch, capsys, modality, request
):
    contract = AgentContract(agent="support", conversational=True, modality=modality)
    cases = [
        Scenario(name=name, instruction="Lookup") for name in ("outage", "typo", "ok")
    ]
    world = GeneratedWorld()
    world.handlers["lookup"] = "def handle(args, db): raise RuntimeError('offline')"
    world.handlers["healthy"] = "def handle(args, db): return 'ok'"
    tools = iter(["lookup", "lokup", "healthy"])

    def call():
        world.call(next(tools), {})

    async def converse(*args, **kwargs):
        call()
        return Transcript(calls=list(world.calls), ended="finished")

    def place(*args, **kwargs):
        call()
        return 0

    async def judge(*args, **kwargs):
        return [], 0

    monkeypatch.setattr(cli, "load", lambda _: contract)
    monkeypatch.setattr(cli, "load_written", lambda _: cases)
    monkeypatch.setattr(cli, "_source_root", lambda _: None)
    monkeypatch.setattr("fi.alk.harness.platform.configured", lambda: "disabled")
    monkeypatch.setattr(
        "fi.alk.harness.world.snapshot.require_source_implementation", lambda _: None
    )
    monkeypatch.setattr("fi.alk.harness.world.snapshot.restore", lambda _: world)
    request.addfinalizer(world.close)
    monkeypatch.setattr(world, "close", lambda: None)
    monkeypatch.setattr(
        "fi.alk.harness.run.targets.resolve", lambda _: lambda *a, **k: object()
    )
    monkeypatch.setattr("fi.alk.harness.run.converse", converse)
    monkeypatch.setattr(
        "fi.alk.harness.run.tools.configure_source_voice", lambda *args: None
    )
    monkeypatch.setattr(
        "fi.alk.harness.run.tools.missing_prerequisites", lambda *args: []
    )
    monkeypatch.setattr(
        "fi.alk.harness.run.live.wire",
        lambda *a, **kw: (
            world,
            "Lookup",
            SimpleNamespace(stop=lambda: None),
            None,
            "",
            False,
        ),
    )
    monkeypatch.setattr("fi.alk.harness.run.call.place_the_call", place)
    monkeypatch.setattr(
        "fi.alk.harness.run.evidence.newest_report",
        lambda *a, **kw: {
            "transcript": "agent: Hello",
            "metadata": {"status": "completed"},
        },
    )
    monkeypatch.setattr(grade, "judge", judge)
    monkeypatch.setattr(
        grade,
        "grade_sub_goals",
        lambda world, *args: [
            SimpleNamespace(
                name="lookup",
                held=world.calls[0].ok,
                said="lookup status",
                broken=False,
            )
        ],
    )

    status = asyncio.run(
        cli._simulate(
            SimpleNamespace(out=str(tmp_path), name="support", only=None, model=None)
        )
    )
    (summary,) = simulation.every_run(tmp_path)
    assert summary["passed"] == 1
    assert summary["unrunnable"] == 1
    assert summary["scenarios"] == 3
    assert status == 1
    assert "1/2 scenarios passed" in capsys.readouterr().out
    outage, typo, _ = summary["results"]
    assert "RuntimeError: offline" in str(outage["problems"])
    assert not typo["passed"] and not typo["problems"]
    details = simulation.read_run(tmp_path, summary["run_id"])["scenarios"]
    outage_detail = next(one for one in details if one["scenario"] == "outage")
    assert outage_detail["calls_detail"][0]["error"] == "RuntimeError: offline"
    assert not outage_detail["state_failures"]


def test_run_scenario_does_not_judge_a_crashed_world(tmp_path, monkeypatch):
    from fi.alk.harness import run

    world = GeneratedWorld()
    world.handlers["lookup"] = "def handle(args, db): raise RuntimeError('offline')"

    async def converse(*args, **kwargs):
        return Transcript(calls=[world.call("lookup", {})])

    monkeypatch.setattr(run, "restore", lambda _: world)
    monkeypatch.setattr(run, "create_target", lambda *a, **kw: object())
    monkeypatch.setattr(run, "converse", converse)
    monkeypatch.setattr(
        run, "grade_sub_goals", lambda *a: pytest.fail("graded crashed world")
    )
    result = asyncio.run(
        run.run_scenario(
            Scenario(name="outage", instruction="Lookup"),
            AgentContract(agent="support"),
            tmp_path,
        )
    )
    assert result.unrunnable and "RuntimeError: offline" in str(result.problems)


def test_grade_report_excludes_crashed_world_from_pass_fraction():
    crash = grade.Result("outage", crashes=["lookup: offline"])
    ok = grade.Result("ok", checkpoints=[grade.Checkpoint("lookup", "code", True)])
    assert "1/1 scenarios passed" in grade.summarise([ok, crash])
    assert json.loads(grade.as_json([crash]))[0]["unrunnable"] is True


def test_spoken_world_handler_exception_not_overruled_by_worker_trace(
    tmp_path, monkeypatch, request
):
    from fi.alk.harness import catalogue
    from fi.alk.harness.run import call, evidence, live, tools

    world = GeneratedWorld()
    world.handlers["lookup"] = "def handle(args, db): raise RuntimeError('offline')"
    request.addfinalizer(world.close)

    goal = catalogue.SubGoal(
        name="looked_up", check="def check(world, calls): return None"
    )
    goals = catalogue.Catalogue(sub_goals=[goal], suite_evals=[])
    scenario = Scenario(name="outage-with-trace", sub_goals=[goal.name])
    webhook = SimpleNamespace(stop=lambda: None)
    monkeypatch.setattr(tools, "configure_source_voice", lambda *_: None)
    monkeypatch.setattr(tools, "missing_prerequisites", lambda *_: [])
    monkeypatch.setattr(
        live, "wire", lambda *a, **kw: (world, "", webhook, None, "", {})
    )
    monkeypatch.setattr(evidence, "newest_report", lambda *a, **kw: {})
    monkeypatch.setattr(catalogue, "load_catalogue", lambda _: goals)

    def place(*_, **__):
        world.call("lookup", {"order_id": "X9"})
        trace = [
            {
                "name": "lookup",
                "arguments": {"order_id": "X9"},
                "output": "internal error",
                "is_error": True,
            }
        ]
        (tmp_path / "agent-tool-calls.jsonl").write_text(
            "\n".join(map(json.dumps, trace)), encoding="utf-8"
        )
        return 0

    monkeypatch.setattr(call, "place_the_call", place)
    result = asyncio.run(
        simulation._spoken_to(
            scenario,
            AgentContract(modality="voice"),
            world,
            tmp_path,
            tmp_path,
            roles={"judge": "unused"},
        )
    )
    assert result.unrunnable
    assert result.ended == "world_failed"
    assert "RuntimeError: offline" in str(result.problems)
    assert result.checkpoints == []
