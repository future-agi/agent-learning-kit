"""Unit tests for RemoteCuaSource, remote_cua_surface, and authoring source routing (TH-15460)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

from fi.alk.harness.authoring_entrypoint import agent_source_kind
from fi.alk.harness.browser_environment import remote_cua_surface
from fi.alk.harness.job import (
    CUA_ENDPOINT,
    AgentConnection,
    ExecutionMode,
    HarnessJob,
    RepositorySource,
    RuntimeIsolation,
    RuntimeRequirements,
    SourceKind,
)
from fi.alk.harness.sources import RemoteCuaSource, resolve
from fi.alk.harness.understand import job_requires_tool_entrypoints, open_stage


def _extract_briefing_origin(text: str) -> str:
    match = re.search(r"CUA endpoint at `([^`]+)`", text)
    assert match is not None, f"missing CUA endpoint origin in text: {text!r}"
    return match.group(1)


def _remote_cua_job(
    *,
    endpoint: str = "https://agent.example.com/v1/turn?api_key=super-secret-qs#frag",
    metadata: dict[str, Any] | None = None,
    connector: str = CUA_ENDPOINT,
) -> HarnessJob:
    return HarnessJob(
        job_id="job-cua-1",
        run_id="run-cua-1",
        execution=ExecutionMode.HOSTED,
        source=RepositorySource(kind=SourceKind.REMOTE, endpoint=endpoint),
        agent=AgentConnection(connector=connector, config={}),
        metadata=metadata or {},
        runtime=RuntimeRequirements(isolation=RuntimeIsolation.DEDICATED_VM),
    )


def test_remote_cua_surface_detects_browser_desktop_and_non_cua() -> None:
    browser_job = _remote_cua_job(
        metadata={"surface_works_by": "page", "browser_local_world": True}
    )
    assert remote_cua_surface(browser_job) == "browser"

    desktop_flag_job = _remote_cua_job(metadata={"desktop_environment": True})
    assert remote_cua_surface(desktop_flag_job) == "desktop"

    desktop_screen_job = _remote_cua_job(metadata={"surface_works_by": "screen"})
    assert remote_cua_surface(desktop_screen_job) == "desktop"

    other_connector_job = _remote_cua_job(connector="http")
    assert remote_cua_surface(other_connector_job) is None

    repo_job = HarnessJob(
        job_id="job-repo-1",
        run_id="run-repo-1",
        execution=ExecutionMode.HOSTED,
        source=RepositorySource(kind=SourceKind.PROVIDER),
        agent=AgentConnection(connector=CUA_ENDPOINT, config={}),
        metadata={"browser_local_world": True},
        runtime=RuntimeRequirements(isolation=RuntimeIsolation.DEDICATED_VM),
    )
    assert remote_cua_surface(repo_job) is None
    assert remote_cua_surface(None) is None


def test_remote_cua_source_strips_secrets_and_exposes_no_file_tools(tmp_path: Path) -> None:
    job = _remote_cua_job(
        endpoint="https://user:pass@agent.example.com:8443/secret/path?token=leaked-123#anchor",
        metadata={
            "surface_works_by": "page",
            "browser_local_world": True,
            "browser_viewport": {"width": 1440, "height": 900},
            "simulated_sites": [{"host": "portal.acme.test", "name": "Portal"}],
        },
    )
    source = resolve("cua_endpoint", name="acme-cua", job=job, scratch=str(tmp_path))
    assert isinstance(source, RemoteCuaSource)
    assert source.kind == "cua_endpoint"
    assert source.surface == "browser"
    assert source.workdir() == tmp_path
    assert source.builtin_tools() == ()
    assert source.servers() == {}
    assert source.endpoint_origin == "https://agent.example.com:8443"
    assert source.viewport == (1440, 900)
    assert source.sites == ("portal.acme.test",)
    assert source.local_world is True

    briefing = source.briefing()
    assert _extract_briefing_origin(briefing) == "https://agent.example.com:8443"
    assert "secret/path" not in briefing
    assert "leaked-123" not in briefing
    assert "user:pass" not in briefing
    assert "anchor" not in briefing
    assert "browser" in briefing
    assert "1440x900" in briefing
    assert "portal.acme.test" in briefing
    assert ".test" in briefing


def test_remote_cua_source_desktop_briefing(tmp_path: Path) -> None:
    job = _remote_cua_job(
        endpoint="https://desktop.example.com/turn?sig=secret",
        metadata={
            "surface_works_by": "screen",
            "desktop_environment": {"enabled": True, "width": 1280, "height": 720},
        },
    )
    source = resolve("cua_endpoint", name="desk-cua", job=job, scratch=str(tmp_path))
    assert isinstance(source, RemoteCuaSource)
    assert source.surface == "desktop"
    assert source.viewport == (1280, 720)
    briefing = source.briefing()
    assert _extract_briefing_origin(briefing) == "https://desktop.example.com"
    assert "/turn" not in briefing
    assert "secret" not in briefing
    assert "desktop" in briefing
    assert "1280x720" in briefing
    assert "desktop_apps" in briefing


def test_agent_source_kind_and_tool_entrypoints_for_remote_cua(tmp_path: Path) -> None:
    browser_job = _remote_cua_job(
        metadata={"generic_harness_v1": True, "browser_local_world": True}
    )
    desktop_job = _remote_cua_job(
        metadata={"generic_harness_v1": True, "desktop_environment": True}
    )
    other_remote_job = _remote_cua_job(
        connector="http", metadata={"generic_harness_v1": True}
    )

    assert agent_source_kind(browser_job, None) == "cua_endpoint"
    assert agent_source_kind(desktop_job, None) == "cua_endpoint"
    assert agent_source_kind(other_remote_job, None) == "repo"

    assert job_requires_tool_entrypoints(browser_job, tmp_path) is False
    assert job_requires_tool_entrypoints(desktop_job, tmp_path) is False


def test_open_stage_for_remote_cua_disables_repo_reader_and_capability_briefing(
    tmp_path: Path,
) -> None:
    from fi.alk.harness.backends import DELEGATE_TOOL

    job = _remote_cua_job(metadata={"browser_local_world": True})
    source = RemoteCuaSource.from_job(job, name="cua-browser", scratch=tmp_path)
    stage, _ = open_stage(
        source,
        out=tmp_path / "out",
        require_setup_contract=True,
    )
    assert stage.spec.workers == {}
    assert DELEGATE_TOOL not in stage.spec.builtins
    assert source.builtin_tools() == ()
    assert source.servers() == {}
    assert "alk.cua-turn.v1" in stage.spec.system_prompt
    assert _extract_briefing_origin(stage.spec.system_prompt) == "https://agent.example.com"
    assert "super-secret-qs" not in stage.spec.system_prompt


def test_remote_cua_source_from_job_rejects_non_cua_job(tmp_path: Path) -> None:
    job = _remote_cua_job(connector="http")
    with pytest.raises(ValueError, match="not a remote cua_endpoint"):
        RemoteCuaSource.from_job(job, name="bad", scratch=tmp_path)


def test_local_cli_does_not_offer_cua_endpoint_kind_and_understand_exits_cleanly(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import argparse
    import asyncio

    from fi.alk.harness.cli import _understand, build_parser

    cli_parser = build_parser()
    with pytest.raises(SystemExit) as exc_info:
        cli_parser.parse_args(["understand", str(tmp_path), "--kind", "cua_endpoint"])
    assert exc_info.value.code == 2

    rc = asyncio.run(
        _understand(
            argparse.Namespace(
                kind="cua_endpoint",
                name="bad",
                path=str(tmp_path),
                out=str(tmp_path / "out"),
                interactive=False,
                job=None,
            )
        )
    )
    assert rc == 2
    assert "not a remote cua_endpoint" in capsys.readouterr().err
