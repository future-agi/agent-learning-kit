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
from fi.alk.harness.bundle_author_v2 import author_bundle_v2
from fi.alk.harness.bundle_v2 import WEBSITE_PACKAGING
from fi.alk.harness.hosted_chat_entrypoint import HostedChatRuntime
from fi.alk.harness.process_runtime import _serves_captured_pages
from fi.alk.harness.scenario_tools import SCENARIO_SERVER
from fi.alk.harness.session import Stage
from fi.alk.harness.url_gym import pipeline as url_gym_pipeline
from fi.alk.harness.url_gym.blueprint import MutationProbe
from fi.alk.harness.world.snapshot import read_manifest
from fi.alk.harness.world.snapshot import saved as world_saved
from fi.alk.harness.world.tools import WORLD_SERVER

SITE = "http://docs-example.test"
CAPTURED_SITE = "https://docs.example.com"
ADD_TO_CART = (
    "def handle(args, db):\n"
    "    last = db.one('SELECT max(id) AS id FROM cart_items')\n"
    "    db.execute('INSERT INTO cart_items (id, sku) VALUES (?, ?)',"
    " ((last['id'] or 0) + 1, args['sku']))\n"
    "    return {'sku': args['sku']}\n"
)
CLONE_WRITE_ENDPOINTS = 9 # One more than a site may have to stay on captured pages.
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
        code=ADD_TO_CART,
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
    await _use(
        stage,
        WORLD_SERVER,
        "add_sub_goal",
        name="item_added",
        what="The item is in the cart.",
        check=(
            "def check(world, calls):\n"
            "    rows = world.state().get('cart_items') or []\n"
            "    return None if any(r['sku'] == 'SKU-1' for r in rows) else 'SKU-1 is missing'\n"
        ),
    )
    await _write_prompt_and_sub_goal(stage)
    await _use(stage, WORLD_SERVER, "save_site")
    await _use(stage, WORLD_SERVER, "save_world")


REPLAY_TASK = {
    "instruction": "Open the Docs Guide page and confirm it.",
    "solution": [
        {"tool": "browser_navigate", "arguments": {"url": f"{CAPTURED_SITE}/start"}},
        {"tool": "browser_click", "arguments": {"selector": "#guide"}},
    ],
    "surface_task": {
        "category": "core_workflow",
        "start_url": f"{CAPTURED_SITE}/start",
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
# Graded by code, with a solution only a browser can play.
CLONE_BROWSER_TASK = {
    **CLONE_TASK,
    "instruction": "Put the printed guide in the cart.",
    "solution": [
        {"tool": "browser_navigate", "arguments": {"url": f"{SITE}/"}},
        {"tool": "browser_click", "arguments": {"selector": "#add"}},
    ],
    "sub_goals": ["item_added"],
    "negative_controls": [
        {
            "name": "only_looks",
            "why": "opens the page and presses nothing",
            "steps": [{"tool": "browser_navigate", "arguments": {"url": f"{SITE}/"}}],
            "must_fail": ["item_added"],
        }
    ],
}


async def _submit(stage: Stage, task: dict[str, Any]) -> dict[str, Any]:
    tools = {one.name: one.handler for one in stage.spec.servers[SCENARIO_SERVER].tools}
    scenario = {
        "name": "visitor-task",
        "use_case": "Navigate to /start (Docs Home) and inspect page content",
        "branch": "signed out visitor",
        "tests": "Whether the agent finishes the task through the page",
        "keywords": ["guide"],
        "persona": {
            "name": "Maya Patel",
            "personality": "Detail-oriented",
            "occupation": "developer",
            "location": "Pune",
            "communication_style": "Direct and concise",
            "initial_message": "Hi, I need help on the docs site.",
            "languages": ["English"],
        },
        "fixture": {"origin": "seed", "page": "/start"},
        "sub_goals": ["task_done"],
        "setup_code": "def setup(world):\n    pass\n",
        "ready_code": "def ready(world):\n    return None\n",
    }
    return await tools["submit_scenario"]({**scenario, **task})


async def _write_scenario(stage: Stage, task: dict[str, Any]) -> None:
    reply = await _submit(stage, task)
    assert not reply.get("is_error"), reply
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
        (CLONE_WRITE_ENDPOINTS, _build_clone_world, CLONE_BROWSER_TASK, {"cart_items": 1}),
    ],
    ids=["replay", "clone", "clone-played-in-the-browser"],
)
def test_unattended_website_build_saves_its_scenarios_and_is_packaged(
    runtime: HostedChatRuntime,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    build_world: Any,
    task: dict[str, Any],
    tables: dict[str, int],
) -> None:
    refused: list[str] = []

    async def model(stage: Stage, opening: str, **_kwargs: Any) -> None:
        # Nothing was submitted, so no text about a submitted repository or its runtime.
        assert "submitted r" not in opening + stage.spec.system_prompt
        if SCENARIO_SERVER in stage.spec.servers:
            if task is REPLAY_TASK:
                wrong = {
                    **task,
                    "surface_task": {**task["surface_task"], "start_url": f"{SITE}/start"},
                }
                refused.append(str(await _submit(stage, wrong)))
            await _write_scenario(stage, task)
        else:
            await build_world(stage)

    monkeypatch.setattr(cli, "_converse", model)
    # The scenario stage writes a suite this small itself instead of handing it to writers.
    monkeypatch.setattr(scenarios, "HANDS_OUT_ABOVE", 5)
    job = runtime._website_job_spec()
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
                job=job,
                runtime_readiness=None,
            )
        )
    )

    assert status == 0
    # A captured site answers at the address it was captured from, never at its own `.test` host.
    assert all(f"{CAPTURED_SITE}/start" in said for said in refused)
    assert len(refused) == (task is REPLAY_TASK)
    # The captured address opens the offline site, whichever way it is built.
    assert job.metadata["site_host_aliases"]["docs.example.com"] == "docs-example.test"
    manifest = read_manifest(runtime.workspace)
    assert manifest["external_runtime"] is False
    assert manifest["tables"] == tables
    [scenario] = cli.load_written(runtime.workspace)
    assert [step.tool for step in scenario.solution] == [
        step["tool"] for step in task["solution"]
    ]

    # What validation does next, with the real compiler: a website job has no source files.
    source = tmp_path / "no-source"
    source.mkdir()
    bundle = author_bundle_v2(
        source=source,
        job=job.model_copy(
            update={
                "scenario_count": 1,
                "metadata": {**job.metadata, "generic_harness_v1": True},
            }
        ),
        authoring=runtime.workspace,
        output=tmp_path / "bundle",
    )
    assert bundle.metadata["packaging"] == WEBSITE_PACKAGING
    assert bundle.runtime.control_service is None
    assert [process.name for process in bundle.processes] == ["world-db", "site-server"]
    migrations = "".join(
        (tmp_path / "bundle" / path).read_text(encoding="utf-8")
        for path in bundle.seed.stores[0].migrations
    )
    assert ("_alk_replay_cursors" in migrations) is (task is REPLAY_TASK)
    assert _serves_captured_pages(tmp_path / "bundle") is (task is REPLAY_TASK)


@pytest.mark.parametrize("write_endpoints", [CLONE_WRITE_ENDPOINTS])
def test_a_website_is_not_saved_while_a_handler_leaves_a_row_unnumbered(
    runtime: HostedChatRuntime,
) -> None:
    """SQLite numbers the row, so the build looks fine; PostgreSQL refuses it in the finished environment."""
    contract = asyncio.run(runtime._run_website_capture())["contract"]
    stage = runtime._open_for_building(contract)
    tools = {one.name: one.handler for one in stage.spec.servers[WORLD_SERVER].tools}

    async def rewrite(code: str) -> dict[str, Any]:
        await _use(
            stage,
            WORLD_SERVER,
            "write_site_handler",
            name="add_to_cart",
            parameters={"sku": {"type": "string"}},
            code=code,
        )
        await _use(stage, WORLD_SERVER, "save_site")
        return await tools["save_world"]({})

    async def build() -> None:
        await _build_clone_world(stage)
        refused = await rewrite(
            "def handle(args, db):\n"
            "    db.execute('INSERT INTO cart_items (sku) VALUES (?)', (args['sku'],))\n"
            "    return {'sku': args['sku']}\n"
        )
        assert refused.get("is_error")
        assert "add_to_cart inserts into cart_items without id" in str(refused)
        assert not (await rewrite(ADD_TO_CART)).get("is_error")

    asyncio.run(build())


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
