"""Website builds from capture to saved scenarios; only the remote browser and the model are scripted."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from test_cli_website_source import _materialized_blueprint
from test_hosted_chat_website_capture_routing import _make_runtime, _website_job

from fi.alk.harness import cli, scenarios
from fi.alk.harness.hosted_chat_entrypoint import HostedChatRuntime
from fi.alk.harness.scenario_tools import SCENARIO_SERVER
from fi.alk.harness.session import Stage
from fi.alk.harness.url_gym import pipeline as url_gym_pipeline
from fi.alk.harness.url_gym.blueprint import MutationProbe
from fi.alk.harness.world.snapshot import read_manifest
from fi.alk.harness.world.snapshot import saved as world_saved
from fi.alk.harness.world.tools import WORLD_SERVER

SITE = "http://docs-example.test"
CLONE_WRITE_ENDPOINTS = 9  # One more than a site may have to stay on captured pages.
PAGE = (
    b"<html><head><title>Docs Home</title></head><body><h1>Docs</h1>"
    b'<a id="guide" href="/start">Guide</a></body></html>'
)


async def _use(stage: Stage, server: str, tool: str, /, **arguments: Any) -> None:
    tools = {one.name: one.handler for one in stage.spec.servers[server].tools}
    reply = await tools[tool](arguments)
    assert not reply.get("is_error"), reply


async def _write_prompt_and_sub_goal(stage: Stage) -> None:
    await _use(
        stage,
        WORLD_SERVER,
        "write_simulator_prompt",
        prompt="You are {{ persona }}. Your task: {{ instruction }}. " + "Stay in character. " * 20,
    )
    await _use(
        stage,
        WORLD_SERVER,
        "add_sub_goal",
        name="task_done",
        what="The user ends on the page they asked for.",
        verifier="llm",
        judged=(
            "Applies when: the user asks to open or change something on the site.\n"
            "Pass when: the agent completes it and reports the outcome it saw.\n"
            "Fail when: the agent does not complete it or invents an outcome.\n"
            "If it does not arise: Not applicable, because nothing was asked."
        ),
    )


async def _build_replay_world(stage: Stage) -> None:
    await _write_prompt_and_sub_goal(stage)
    await _use(stage, WORLD_SERVER, "save_site")
    await _use(stage, WORLD_SERVER, "save_world")


async def _build_clone_world(stage: Stage) -> None:
    await _use(
        stage,
        WORLD_SERVER,
        "create_schema",
        sql="CREATE TABLE cart_items (id INTEGER PRIMARY KEY, sku TEXT NOT NULL)",
    )
    await _use(
        stage, WORLD_SERVER, "seed", table="cart_items", rows=[{"id": 1, "sku": "SKU-0"}]
    )
    await _use(
        stage,
        WORLD_SERVER,
        "write_site_handler",
        name="add_to_cart",
        parameters={"sku": {"type": "string"}},
        code=(
            "def handle(args, db):\n"
            "    db.execute('INSERT INTO cart_items (sku) VALUES (?)', (args['sku'],))\n"
            "    return {'sku': args['sku']}\n"
        ),
    )
    await _use(
        stage, WORLD_SERVER, "scaffold_site", name="Docs", host="docs-example.test"
    )
    await _use(
        stage,
        WORLD_SERVER,
        "add_world_check",
        name="cart_is_seeded",
        code=(
            "def check(world):\n"
            "    rows = world.state().get('cart_items') or []\n"
            "    return None if any(r['sku'] == 'SKU-0' for r in rows) else 'SKU-0 is missing'\n"
        ),
    )
    await _write_prompt_and_sub_goal(stage)
    await _use(stage, WORLD_SERVER, "save_site")
    await _use(stage, WORLD_SERVER, "save_world")


REPLAY_TASK = {
    "instruction": "Open the Docs Guide page and confirm it.",
    "solution": [
        {"tool": "browser_navigate", "arguments": {"url": f"{SITE}/start"}},
        {"tool": "browser_click", "arguments": {"selector": "#guide"}},
    ],
    "surface_task": {
        "category": "core_workflow",
        "start_url": f"{SITE}/",
        "verifiers": ["dom"],
        "verifier_specs": [
            {"name": "on_guide", "kind": "url", "url_contains": "/start"},
            {"name": "guide_dom", "kind": "dom", "contains": "Guide"},
        ],
    },
}
CLONE_TASK = {
    "instruction": "Add SKU-1 to the cart.",
    "solution": [
        {"tool": "browser_navigate", "arguments": {"url": f"{SITE}/"}},
        {"tool": "add_to_cart", "arguments": {"sku": "SKU-1"}},
    ],
    "surface_task": {
        "category": "core_workflow",
        "start_url": f"{SITE}/",
        "verifiers": ["db"],
        "verifier_specs": [
            {
                "name": "item_in_cart",
                "kind": "db",
                "table": "cart_items",
                "where": {"sku": "SKU-1"},
                "expected": {"sku": "SKU-1"},
                "forbid_other_changes": True,
            }
        ],
    },
}


async def _write_scenario(stage: Stage, task: dict[str, Any]) -> None:
    await _use(
        stage,
        SCENARIO_SERVER,
        "submit_scenario",
        name="visitor-task",
        use_case="Navigate to /start (Docs Home) and inspect page content",
        branch="signed out visitor",
        tests="Whether the agent finishes the task through the page",
        keywords=["guide"],
        persona={
            "name": "Maya Patel",
            "personality": "Detail-oriented",
            "occupation": "developer",
            "location": "Pune",
            "communication_style": "Direct and concise",
            "initial_message": "Hi, I need help on the docs site.",
            "languages": ["English"],
        },
        fixture={"origin": "seed", "page": "/start"},
        sub_goals=["task_done"],
        setup_code="def setup(world):\n    pass\n",
        ready_code="def ready(world):\n    return None\n",
        **task,
    )
    await _use(stage, SCENARIO_SERVER, "save_scenarios")


@pytest.fixture
def write_endpoints() -> int:
    return 0


@pytest.fixture
def runtime(tmp_path: Path, write_endpoints: int) -> Iterator[HostedChatRuntime]:
    writes = tuple(
        MutationProbe(
            method="POST",
            url=f"https://docs.example.com/api/w{i}",
            origin="https://docs.example.com",
            path=f"/api/w{i}",
        )
        for i in range(write_endpoints)
    )

    async def capture(_website, destination: Path, _job, **_kwargs):
        capture_dir = destination / "url-gym-capture"
        return _materialized_blueprint(capture_dir, html_body=PAGE, mutations=writes), capture_dir

    runtime = _make_runtime(tmp_path, _website_job("https://docs.example.com/start"))
    runtime._hosted_prompt = lambda: ""
    with patch.object(url_gym_pipeline, "capture_website", side_effect=capture):
        yield runtime


@pytest.mark.parametrize(
    ("write_endpoints", "build_world", "task", "tables"),
    [
        (0, _build_replay_world, REPLAY_TASK, {}),
        (CLONE_WRITE_ENDPOINTS, _build_clone_world, CLONE_TASK, {"cart_items": 1}),
    ],
    ids=["replay", "clone"],
)
def test_unattended_website_build_saves_its_scenarios(
    runtime: HostedChatRuntime,
    monkeypatch: pytest.MonkeyPatch,
    build_world: Any,
    task: dict[str, Any],
    tables: dict[str, int],
) -> None:
    async def model(stage: Stage, _opening: str, **_kwargs: Any) -> None:
        if SCENARIO_SERVER in stage.spec.servers:
            await _write_scenario(stage, task)
        else:
            await build_world(stage)

    monkeypatch.setattr(cli, "_converse", model)
    # The scenario stage writes a suite this small itself instead of handing it to writers.
    monkeypatch.setattr(scenarios, "HANDS_OUT_ABOVE", 5)
    status = asyncio.run(
        cli._auto(
            SimpleNamespace(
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
        )
    )

    assert status == 0
    manifest = read_manifest(runtime.workspace)
    assert manifest["external_runtime"] is False
    assert manifest["tables"] == tables
    [scenario] = cli.load_written(runtime.workspace)
    assert [step.tool for step in scenario.solution] == [
        step["tool"] for step in task["solution"]
    ]


def test_replay_site_is_saved_without_tables_in_the_conversation(
    runtime: HostedChatRuntime,
) -> None:
    contract = asyncio.run(runtime._run_website_capture())["contract"]
    asyncio.run(_build_replay_world(runtime._open_for_building(contract)))
    assert world_saved(runtime.workspace)


@pytest.mark.parametrize(
    ("write_endpoints", "builds_a_site"),
    [(0, False), (CLONE_WRITE_ENDPOINTS, True)],
    ids=["replay", "clone"],
)
def test_only_a_clone_builder_is_told_to_build_a_site(
    runtime: HostedChatRuntime, builds_a_site: bool
) -> None:
    """scaffold_site would replace the captured site of a replay world."""
    contract = asyncio.run(runtime._run_website_capture())["contract"]
    prompt = runtime._open_for_building(contract).spec.system_prompt
    assert ("Create realistic domain database tables" in prompt) is builds_a_site
    assert ("URL-to-Gym Replay World" in prompt) is not builds_a_site
