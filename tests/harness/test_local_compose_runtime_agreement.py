"""Regression tests aligning local understand and local build on Compose vs native runtime."""

from __future__ import annotations

from fi.alk.harness.build import blockers, uses_native_runtime
from fi.alk.harness.contract import AgentContract, Runtime, ToolSpec
from fi.alk.harness.sources import LocalRepo
from fi.alk.harness.tools import _compose_runtime_unavailable_problem
from fi.alk.harness.understand import open_stage


def _compose_runtime() -> Runtime:
    return Runtime(
        execution="compose",
        compose_file="compose.yml",
        service="agent",
        workdir=".",
    )


def test_local_understand_includes_compose_capability_briefing(tmp_path, monkeypatch):
    monkeypatch.delenv("ALK_COMPOSE_BROKER_SOCKET", raising=False)
    monkeypatch.delenv("ALK_TRUSTED_COMPOSE_SOCKET", raising=False)
    (tmp_path / "agent.py").write_text("def handle(msg): return msg\n", encoding="utf-8")

    source = LocalRepo(name="demo", root=tmp_path)
    stage, _ = open_stage(
        source,
        out=tmp_path / "out",
        require_setup_contract=False,
    )

    assert "Managed source-owned Compose deployment is not enabled in this session." in stage.spec.system_prompt


def test_compose_runtime_rejected_when_managed_compose_unavailable(monkeypatch):
    monkeypatch.setattr("fi.alk.harness.tools._managed_compose_available", lambda: False)

    problem = _compose_runtime_unavailable_problem(_compose_runtime())

    assert problem is not None
    assert "runtime.execution='compose'" in problem
    assert "native" in problem


def test_compose_runtime_allowed_when_managed_compose_available(monkeypatch):
    monkeypatch.setattr("fi.alk.harness.tools._managed_compose_available", lambda: True)

    assert _compose_runtime_unavailable_problem(_compose_runtime()) is None


def test_local_build_reports_clear_blocker_for_compose_contract_without_managed_compose(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("ALK_COMPOSE_BROKER_SOCKET", raising=False)
    monkeypatch.delenv("ALK_TRUSTED_COMPOSE_SOCKET", raising=False)
    (tmp_path / "compose.yml").write_text(
        "services:\n  agent:\n    build: .\n",
        encoding="utf-8",
    )
    contract = AgentContract(
        agent="demo",
        modality="chat",
        tools=[ToolSpec(name="lookup", description="Look up a record.")],
        runtime=_compose_runtime(),
    )

    assert uses_native_runtime(contract, str(tmp_path)) is False
    problems = blockers(contract, str(tmp_path), native_runtime=False)
    assert len(problems) == 1
    assert "runtime.execution='compose'" in problems[0]
    assert "managed Compose" in problems[0]
