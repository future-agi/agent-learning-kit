"""Unit tests for URL-to-Gym website capture routing in HostedChatRuntime."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from fi.alk.harness import browser_environment
from fi.alk.harness import hosted_chat_entrypoint as hce
from fi.alk.harness.failure_file import FAILURE_FILE
from fi.alk.harness.hosted_chat_entrypoint import HostedChatRuntime
from fi.alk.harness.job import SourceKind
from fi.alk.harness.url_gym import pipeline as url_gym_pipeline
from fi.alk.harness.url_gym.blueprint import CaptureFailureCode, CaptureFailureError


def _make_runtime(tmp_path: Path, job: dict) -> HostedChatRuntime:
    runtime = object.__new__(HostedChatRuntime)
    runtime.workspace = tmp_path / "workspace"
    runtime.source = tmp_path / "source"
    runtime.workspace.mkdir(parents=True, exist_ok=True)
    runtime.source.mkdir(parents=True, exist_ok=True)
    runtime.job = job
    runtime.stopping = asyncio.Event()
    runtime.client = SimpleNamespace(
        emit=AsyncMock(),
        overview=AsyncMock(return_value=None),
        turn_context={},
        capabilities=SimpleNamespace(
            conversation_id="conv-web-1",
            identity=SimpleNamespace(app_name="alk", user_id="u-1"),
        ),
    )
    runtime.policy = SimpleNamespace()
    runtime.backend_name = "claude"
    runtime.event_store = None
    runtime.transcript_store = None
    runtime.reviewed = None
    runtime._nudge = None
    runtime._last_finish_progress = 0.0
    runtime._opened_with = None
    runtime._designing = lambda: False
    runtime._adapting = lambda: False
    runtime._composing = lambda: False
    runtime._control_only = lambda: True
    runtime._side_chat = lambda: False
    runtime._build_is_over = lambda: False
    runtime._take_seed = lambda: None
    runtime._after_saved = lambda: None
    runtime._provider_sessions = dict
    runtime._checkpoint = AsyncMock(return_value=None)
    runtime._progress_mark = lambda *_a, **_k: None
    runtime.conversation = SimpleNamespace(stage_name="capturing_site")
    return runtime


def _website_job(url: str = "https://example.com") -> dict:
    return {
        "job_id": "job-web-1",
        "run_id": "run-web-1",
        "execution": "hosted",
        "runtime": {"isolation": "dedicated_vm"},
        "agent": {"connector": "auto"},
        "source": {
            "kind": "website",
            "website": {
                "url": url,
                "mode": "auto",
                "authorization_attested": True,
            },
        },
        "metadata": {
            "url_gym_request": {
                "url": url,
                "mode": "auto",
                "authorization_attested": True,
            }
        },
    }


def test_is_website_job_detects_source_kind_and_url_gym_request(tmp_path: Path) -> None:
    assert _make_runtime(tmp_path, _website_job())._is_website_job() is True
    assert (
        _make_runtime(
            tmp_path,
            {"source": {"kind": "repo"}, "metadata": {"source_kind": "website"}},
        )._is_website_job()
        is True
    )
    assert (
        _make_runtime(
            tmp_path,
            {
                "source": {"kind": "repo"},
                "metadata": {"url_gym_request": {"url": "https://example.com"}},
            },
        )._is_website_job()
        is True
    )
    assert (
        _make_runtime(
            tmp_path,
            {"source": {"kind": "repo"}, "metadata": {}},
        )._is_website_job()
        is False
    )


def test_open_builder_runs_website_capture_pipeline_before_opening_builder(
    tmp_path: Path,
) -> None:
    runtime = _make_runtime(tmp_path, _website_job("https://www.demoblaze.com"))
    captured_calls: list[tuple[Any, Path]] = []
    synthesized_contract = SimpleNamespace(name="demo-site", modality="browser")
    opened_with_contract: list[object] = []

    async def fake_pipeline(job_spec, destination, *, emit, secrets_path=None):
        captured_calls.append((job_spec, destination))
        emit("harness.stage.started", "capturing_site")
        job_spec.metadata["url_gym"] = {"track": "replay", "mode": "auto"}
        (destination / "contract.json").write_text(
            json.dumps({"name": "demo-site"}), encoding="utf-8"
        )
        return {"provenance": {"track": "replay"}}

    fake_stage = MagicMock()
    fake_stage.spec = SimpleNamespace(conversation=None, servers={}, workers={})
    fake_stage.tool_progress_at = None

    def fake_open_for_building(contract):
        opened_with_contract.append(contract)
        return fake_stage

    runtime._open_for_building = fake_open_for_building
    runtime._what_exists = lambda: (
        (runtime.workspace / "contract.json").exists(),
        False,
    )

    def fake_load_contract(ws: Path):
        return synthesized_contract if (ws / "contract.json").exists() else None

    with (
        patch.object(
            url_gym_pipeline,
            "run_website_capture_pipeline",
            side_effect=fake_pipeline,
        ),
        patch.object(
            browser_environment,
            "refuse_saved_contract",
            return_value=None,
        ),
        patch.object(hce, "load_contract", side_effect=fake_load_contract),
        patch.object(hce, "apply_chat_policy", side_effect=lambda spec, **_kw: spec),
        patch.object(hce, "replace", side_effect=lambda obj, **_kw: obj),
        patch.object(hce, "run_blocking_with_progress", new_callable=AsyncMock),
    ):
        asyncio.run(runtime._open_builder())

    assert len(captured_calls) == 1
    job_spec, dest = captured_calls[0]
    assert dest == runtime.workspace
    assert job_spec.source.kind is SourceKind.WEBSITE
    assert job_spec.source.website.url == "https://www.demoblaze.com"
    assert runtime.job["metadata"]["url_gym"] == {"track": "replay", "mode": "auto"}
    assert opened_with_contract == [synthesized_contract]
    runtime._checkpoint.assert_awaited_once_with(force=True)


def test_open_builder_skips_website_capture_when_contract_already_present(
    tmp_path: Path,
) -> None:
    runtime = _make_runtime(tmp_path, _website_job("https://www.demoblaze.com"))
    existing_contract = SimpleNamespace(name="demo-site", modality="browser")
    (runtime.workspace / "contract.json").write_text("{}", encoding="utf-8")

    fake_stage = MagicMock()
    fake_stage.spec = SimpleNamespace(conversation=None, servers={}, workers={})
    fake_stage.tool_progress_at = None
    runtime._open_for_building = lambda _c: fake_stage
    runtime._what_exists = lambda: (True, False)

    pipeline_mock = AsyncMock()
    with (
        patch.object(
            url_gym_pipeline,
            "run_website_capture_pipeline",
            pipeline_mock,
        ),
        patch.object(hce, "load_contract", return_value=existing_contract),
        patch.object(hce, "apply_chat_policy", side_effect=lambda spec, **_kw: spec),
        patch.object(hce, "replace", side_effect=lambda obj, **_kw: obj),
        patch.object(hce, "run_blocking_with_progress", new_callable=AsyncMock),
    ):
        asyncio.run(runtime._open_builder())

    pipeline_mock.assert_not_awaited()


def test_run_website_capture_failure_writes_failure_file_emits_message_and_stops(
    tmp_path: Path,
) -> None:
    runtime = _make_runtime(tmp_path, _website_job("https://www.demoblaze.com"))

    async def failing_pipeline(*_args, **_kwargs):
        raise CaptureFailureError(
            CaptureFailureCode.BOT_WALL, "site unreachable during capture"
        )

    with (
        patch.object(
            url_gym_pipeline,
            "run_website_capture_pipeline",
            side_effect=failing_pipeline,
        ),
        pytest.raises(CaptureFailureError, match="site unreachable"),
    ):
        asyncio.run(runtime._run_website_capture())

    assert runtime.stopping.is_set()
    assert (runtime.workspace / FAILURE_FILE).is_file()
    failure_data = json.loads(
        (runtime.workspace / FAILURE_FILE).read_text(encoding="utf-8")
    )
    assert failure_data["code"] == "website_capture_failed"
    runtime.client.emit.assert_awaited_once()
    call_args = runtime.client.emit.await_args
    assert call_args.args[0] == "assistant_message"
    assert call_args.kwargs["stage"] == "capturing_site"
    assert call_args.kwargs["payload"]["error"] == "website_capture_failed"
