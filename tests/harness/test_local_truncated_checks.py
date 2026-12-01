import asyncio
import json
from types import SimpleNamespace

import pytest

from fi.alk.harness.catalogue import Catalogue, SubGoal
from fi.alk.harness.contract import AgentContract
from fi.alk.harness.run import grade, simulation
from fi.alk.harness.run.conversation import Transcript
from fi.alk.harness.scenario import Scenario


@pytest.mark.parametrize("isolated", [False, True])
def test_only_checks_that_read_cut_evidence_are_unmeasured(
    tmp_path, monkeypatch, isolated
):
    monkeypatch.setenv("ALK_HANDLER_ISOLATION", "process")
    path = tmp_path / "trace.jsonl"
    path.write_text(
        json.dumps(
            {
                "name": "lookup",
                "arguments": {},
                "truncated": True,
                "output": "x" * 2000 + " [cut from 12000 characters]",
            }
        )
    )
    calls = simulation._semantic_calls(path)
    checks = {
        "suffix": "calls[0].result.endswith('end')",
        "prefix": "calls[0].result.startswith('x')",
        "called": "calls[0].name == 'lookup'",
        "other": "calls[0].name == 'pay'",
    }
    catalogue = Catalogue(
        sub_goals=[
            SubGoal(
                name=name,
                what=name,
                check=f"def check(world, calls):\n    return {expr}",
            )
            for name, expr in checks.items()
        ]
    )
    monkeypatch.setattr("fi.alk.harness.catalogue.load_catalogue", lambda _: catalogue)
    monkeypatch.setattr(
        "fi.alk.harness.run.targets.resolve", lambda _: lambda *a, **kw: None
    )

    async def converse(*a, **kw):
        return Transcript(calls=calls)

    async def judge(*a, **kw):
        return [], 0

    monkeypatch.setattr("fi.alk.harness.run.converse", converse)
    monkeypatch.setattr(grade, "judge", judge)
    result = asyncio.run(
        simulation._typed_to(
            Scenario(name="lookup", sub_goals=list(checks)),
            AgentContract(agent="lookup"),
            SimpleNamespace(
                isolated=isolated, observe=lambda: SimpleNamespace(state={})
            ),
            tmp_path,
            tmp_path,
            roles={"agent": "", "user": "", "judge": ""},
        )
    )
    assert result.state_failures == ["other: False"]
    assert [(one.name, one.passed) for one in result.checkpoints] == [
        ("called", True),
        ("other", False),
    ]
    assert {one.kind for one in result.not_measured} == {"suffix", "prefix"}
