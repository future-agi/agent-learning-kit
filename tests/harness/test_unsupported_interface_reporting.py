"""Regression tests separating unsupported interfaces from world crashes."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from fi.alk.harness.contract import AgentContract, RuntimeConfig, RuntimeInterface
from fi.alk.harness.run import run_suite
from fi.alk.harness.run.grade import as_json, summary
from fi.alk.harness.run.targets import RepositoryChatTarget, UnsupportedInterfaceError
from fi.alk.harness.scenario import Scenario


def _contract_with_interface(kind: str) -> AgentContract:
    return AgentContract(
        agent="callback-agent",
        one_liner="Handles requests via callback.",
        real_use_cases=["Answer a user request"],
        runtime=RuntimeConfig(
            interface=RuntimeInterface(kind=kind),
        ),
    )


@pytest.mark.parametrize("kind", ["callable", "command"])
def test_require_interface_raises_unsupported_without_hosted_wording(kind: str) -> None:
    contract = _contract_with_interface(kind)

    with pytest.raises(UnsupportedInterfaceError) as exc_info:
        RepositoryChatTarget.require_interface(contract)

    message = str(exc_info.value)
    assert "not supported" in message.lower()
    assert "hosted" not in message.lower()


def test_run_suite_reports_unsupported_interface_separately_from_crashes(
    tmp_path: Path, monkeypatch
) -> None:
    contract = _contract_with_interface("callable")
    scenario = Scenario(
        name="basic-check",
        tests="Basic check",
        instruction="Ask a simple question",
    )

    async def fake_run_scenario(*_args, **_kwargs):
        RepositoryChatTarget.require_interface(contract)

    monkeypatch.setattr("fi.alk.harness.run.run_scenario", fake_run_scenario)

    results = asyncio.run(
        run_suite([scenario], contract, tmp_path, target="repository", out=tmp_path)
    )

    assert len(results) == 1
    result = results[0]
    assert result.unrunnable is True
    assert result.passed is False
    assert result.ended == "unsupported"
    assert result.crashes == []
    assert any("not supported:" in problem for problem in result.problems)

    rendered = summary(results)
    assert "not supported:" in rendered
    assert "the world crashed" not in rendered
    assert "hosted" not in rendered.lower()

    payload = json.loads(as_json(results))
    assert payload[0]["crashes"] == []
    assert payload[0]["problems"] == result.problems
