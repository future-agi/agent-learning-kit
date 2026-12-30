"""Unit tests for URL-to-Gym website capture routing in HostedChatRuntime."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Iterator
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from starlette.testclient import TestClient
from test_cli_website_source import _materialized_blueprint

from fi.alk.harness import browser_environment, cli
from fi.alk.harness import hosted_chat_entrypoint as hce
from fi.alk.harness.bindings import BoundResult
from fi.alk.harness.cua_certification import CertificationCheckResult
from fi.alk.harness.failure_file import FAILURE_FILE
from fi.alk.harness.hosted_chat_entrypoint import HostedChatRuntime
from fi.alk.harness.job import SourceKind
from fi.alk.harness.releases import ORIGINAL_HOST_HEADER, SITE_KEY_HEADER
from fi.alk.harness.session import Stage
from fi.alk.harness.site_server import build_app
from fi.alk.harness.url_gym import pipeline as url_gym_pipeline
from fi.alk.harness.url_gym.blueprint import (
    CaptureFailureCode,
    CaptureFailureError,
    MutationProbe,
)
from fi.alk.harness.url_gym.clone_integrity import (
    CloneIntegrityContext,
    check_clone_integrity,
)
from fi.alk.harness.url_gym.replay_archive import ReplayArchive
from fi.alk.harness.world.snapshot import read_manifest, restore
from fi.alk.harness.world.snapshot import saved as world_saved
from fi.alk.harness.world.tools import WORLD_SERVER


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


class _ServedWorld:
    """The builder's saved world behind the interface the site server calls."""

    database_url = ""

    def __init__(self, world: Any) -> None:
        self.built = world
        self.handlers = world.handlers

    def call(self, tool: str, arguments: dict[str, Any]) -> BoundResult:
        call = self.built.call(tool, arguments)
        return BoundResult("ok" if call.ok else "fault", "", call.result, call.error)

    def close(self) -> None:
        self.built.close()


def _clone_integrity(workspace: Path) -> CertificationCheckResult:
    job = json.loads((workspace / "job.json").read_text(encoding="utf-8"))
    metadata = job["metadata"]["url_gym"]
    return check_clone_integrity(
        CloneIntegrityContext(
            bundle_root=workspace,
            track=metadata["track"],
            metadata=metadata,
            reference_renders=[
                {
                    "url": "https://docs.example.com/start",
                    "console_errors": [],
                    "page_errors": [],
                    "csp_violations": [],
                    "api_requests": 1,
                    "reference_dhash": "0f0f0f0f0f0f0f0f",
                    "actual_dhash": "0f0f0f0f0f0f0f0f",
                    "reference_ax_tree": [{"role": "heading", "name": "Docs"}],
                    "actual_ax_tree": [{"role": "heading", "name": "Docs"}],
                }
            ],
        )
    )


async def _capture_site_with_one_write(_website, destination: Path, _job, **_kwargs):
    capture_dir = destination / "url-gym-capture"
    write = MutationProbe(
        method="POST",
        url="https://docs.example.com/api/cart",
        origin="https://docs.example.com",
        path="/api/cart",
    )
    return _materialized_blueprint(capture_dir, mutations=(write,)), capture_dir


_CART_ITEMS_READ = {"method": "GET", "path_template": "/api/cart/items", "tool": "add_to_cart"}
_CART_WRITE = {
    "method": "POST",
    "path_template": "/api/cart",
    "tool": "add_to_cart",
    "args": {"sku": {"kind": "json", "ref": "sku"}},
    "status_ok": 201,
}


async def _call(stage: Stage, tool: str, /, **arguments: Any) -> dict[str, Any]:
    tools = {one.name: one.handler for one in stage.spec.servers[WORLD_SERVER].tools}
    return await tools[tool](arguments)


async def _use(stage: Stage, tool: str, /, **arguments: Any) -> None:
    reply = await _call(stage, tool, **arguments)
    assert not reply.get("is_error"), reply


async def _build_all_but_the_write_route(stage: Stage) -> None:
    use = partial(_use, stage)
    await use(
        "create_schema",
        sql="CREATE TABLE cart_items (id INTEGER PRIMARY KEY, sku TEXT NOT NULL)",
    )
    await use(
        "write_site_handler",
        name="add_to_cart",
        parameters={"sku": {"type": "string"}},
        code=(
            "def handle(args, db):\n"
            "    last = db.one('SELECT max(id) AS id FROM cart_items')\n"
            "    db.execute('INSERT INTO cart_items (id, sku) VALUES (?, ?)',"
            " ((last['id'] or 0) + 1, args['sku']))\n"
            "    return {'sku': args['sku']}\n"
        ),
    )
    await use(
        "write_simulator_prompt",
        prompt="You are {{ persona }}. Your task: {{ instruction }}. " + "Stay in character. " * 20,
    )
    await use(
        "add_world_check",
        name="cart_starts_empty",
        code=(
            "def check(world):\n"
            "    return 'cart_items is missing' if 'cart_items' not in world.state() else None\n"
        ),
    )
    await use(
        "add_sub_goal",
        name="item_added",
        what="The requested item is in the cart.",
        check=(
            "def check(world, calls):\n"
            "    return None if world.state().get('cart_items') else 'the cart is empty'\n"
        ),
    )
    await use("save_site")


async def _expect_save_world_asks_for_the_write_route(stage: Stage, workspace: Path) -> None:
    refused = await _call(stage, "save_world")
    assert refused.get("is_error"), refused
    message = refused["content"][0]["text"]
    assert "POST /api/cart" in message
    assert "save_route_aliases" in message
    assert not world_saved(workspace)
    unfinished = _clone_integrity(workspace)
    assert unfinished.evidence["failed_sub_checks"] == ["route_aliases_and_overlay"]


async def _build_with_a_script(stage: Stage, workspace: Path) -> None:
    """The tool calls the opened stage asks its model for, in order."""
    assert "URL-to-Gym Hybrid Overlay World" in stage.spec.system_prompt
    assert "Existing external provider runtime" not in stage.spec.system_prompt
    await _build_all_but_the_write_route(stage)
    await _expect_save_world_asks_for_the_write_route(stage, workspace)

    await _use(stage, "save_route_aliases", routes=[_CART_ITEMS_READ])
    await _use(stage, "save_site")
    await _expect_save_world_asks_for_the_write_route(stage, workspace)

    await _use(stage, "save_route_aliases", routes=[_CART_WRITE])
    await _use(stage, "save_site")
    finished = _clone_integrity(workspace)
    assert finished.passed, finished.to_dict()
    await _use(stage, "save_world")


async def _stop_without_a_write_route(stage: Stage, workspace: Path) -> None:
    await _build_all_but_the_write_route(stage)
    await _expect_save_world_asks_for_the_write_route(stage, workspace)


def _build_in_conversation(runtime: HostedChatRuntime) -> None:
    outcome = asyncio.run(runtime._run_website_capture())
    stage = runtime._open_for_building(outcome["contract"])
    asyncio.run(_build_with_a_script(stage, runtime.workspace))


def _run_unattended(
    runtime: HostedChatRuntime, script: Callable[[Stage, Path], Awaitable[None]]
) -> int:
    async def converse(stage, _opening, **_kwargs):
        await script(stage, runtime.workspace)

    args = SimpleNamespace(
        path=None,
        out=str(runtime.workspace),
        name="docs-site",
        kind="website",
        count=1,
        model=None,
        authoring_only=True,
        job=runtime._website_job_spec(),
        runtime_readiness=None,
    )
    with (
        patch.object(cli, "_converse", side_effect=converse),
        patch.object(cli, "_scenarios", new=AsyncMock(return_value=0)),
        patch.object(cli, "load_written", return_value=[object()]),
    ):
        return asyncio.run(cli._auto(args))


def _build_unattended(runtime: HostedChatRuntime) -> None:
    assert _run_unattended(runtime, _build_with_a_script) == 0


@pytest.fixture
def one_write_runtime(tmp_path: Path) -> Iterator[HostedChatRuntime]:
    """A website job whose capture finds one ``POST``; only the remote browser is replaced."""
    runtime = _make_runtime(tmp_path, _website_job("https://docs.example.com/start"))
    runtime._hosted_prompt = lambda: ""
    with patch.object(
        url_gym_pipeline, "capture_website", side_effect=_capture_site_with_one_write
    ):
        yield runtime


def test_unattended_build_fails_when_the_builder_adds_no_write_route(
    one_write_runtime: HostedChatRuntime,
) -> None:
    assert _run_unattended(one_write_runtime, _stop_without_a_write_route) == 1
    assert not world_saved(one_write_runtime.workspace)


def test_hybrid_site_without_writes_is_saved_without_a_write_route(
    one_write_runtime: HostedChatRuntime,
) -> None:
    contract = asyncio.run(one_write_runtime._run_website_capture())["contract"]
    contract.base_environment["url_gym"]["mutation_endpoints"] = []
    stage = one_write_runtime._open_for_building(contract)

    async def build() -> None:
        await _build_all_but_the_write_route(stage)
        await _use(stage, "save_world")

    asyncio.run(build())
    assert world_saved(one_write_runtime.workspace)


@pytest.mark.parametrize("build", [_build_in_conversation, _build_unattended])
def test_site_with_one_write_is_built_by_adding_a_write_overlay(
    one_write_runtime: HostedChatRuntime, build: Callable[[HostedChatRuntime], None]
) -> None:
    """Every step from capture to serving is real except the remote browser and the model."""
    runtime = one_write_runtime
    build(runtime)

    # Scenario authoring drops every reference solution of an external runtime.
    assert read_manifest(runtime.workspace)["external_runtime"] is False
    world = restore(runtime.workspace)
    misses: list[dict[str, Any]] = []
    with ReplayArchive.open(runtime.workspace / "replay") as archive:
        app = build_app(
            _ServedWorld(world),  # type: ignore[arg-type]
            site_dir=runtime.workspace / "site",
            site_key="site-key",
            on_direct_access=lambda *_: None,
            replay=archive,
            replay_cursors={},
            on_replay_miss=misses.append,
        )
        headers = {SITE_KEY_HEADER: "site-key", ORIGINAL_HOST_HEADER: "docs.example.com"}
        with TestClient(app) as client:
            page = client.get("/start", headers=headers)
            added = client.post("/api/cart", headers=headers, json={"sku": "SKU-1"})
            cart = world.state()["cart_items"]

    assert page.status_code == 200
    assert "Docs" in page.text
    assert (added.status_code, added.json()) == (201, {"sku": "SKU-1"})
    assert [row["sku"] for row in cart] == ["SKU-1"]
    assert misses == []
