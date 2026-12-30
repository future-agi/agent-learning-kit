"""One hybrid website build from capture to a compiled bundle; only the remote browser and the model are scripted."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from test_hosted_chat_website_capture_routing import (
    _CART_WRITE,
    _build_all_but_the_write_route,
    one_write_runtime,  # noqa: F401 - a fixture
)
from test_website_unattended_build import CAPTURED_SITE, _submit, _use, _write_scenario

from fi.alk.harness import cli, scenarios
from fi.alk.harness.bundle_author_v2 import author_bundle_v2
from fi.alk.harness.hosted_chat_entrypoint import HostedChatRuntime
from fi.alk.harness.process_runtime import _serves_captured_pages
from fi.alk.harness.scenario_tools import SCENARIO_SERVER
from fi.alk.harness.session import Stage
from fi.alk.harness.world.tools import WORLD_SERVER

OPEN_THE_PAGE = {"tool": "browser_navigate", "arguments": {"url": f"{CAPTURED_SITE}/start"}}
TASK = {
    "instruction": "Put the printed guide in the cart.",
    "solution": [
        OPEN_THE_PAGE,
        {"tool": "browser_click", "arguments": {"selector": "#add"}},
    ],
    "sub_goals": ["item_added"],
    "negative_controls": [
        {
            "name": "only_looks",
            "why": "opens the page and presses nothing",
            "steps": [OPEN_THE_PAGE],
            "must_fail": ["item_added"],
        }
    ],
    "surface_task": {
        "category": "core_workflow",
        "start_url": f"{CAPTURED_SITE}/start",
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
HANDLER_SOLUTION = [{"tool": "add_to_cart", "arguments": {"sku": "SKU-1"}}]


def test_unattended_hybrid_build_is_played_in_the_browser_and_packaged(
    one_write_runtime: HostedChatRuntime,  # noqa: F811 - the imported fixture
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    refused: list[dict[str, Any]] = []

    async def model(stage: Stage, _opening: str, **_kwargs: Any) -> None:
        if SCENARIO_SERVER in stage.spec.servers:
            refused.append(await _submit(stage, {**TASK, "solution": HANDLER_SOLUTION}))
            await _write_scenario(stage, TASK)
            return
        # The builder must keep the captured site, so nothing asks it to make another one.
        assert "then call scaffold_site" not in stage.spec.system_prompt
        await _build_all_but_the_write_route(stage)
        await _use(stage, WORLD_SERVER, "save_route_aliases", routes=[_CART_WRITE])
        await _use(stage, WORLD_SERVER, "save_site")
        await _use(stage, WORLD_SERVER, "save_world")

    monkeypatch.setattr(cli, "_converse", model)
    # The scenario stage writes a suite this small itself instead of handing it to writers.
    monkeypatch.setattr(scenarios, "HANDS_OUT_ABOVE", 5)
    runtime = one_write_runtime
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
    [reply] = refused
    assert reply["is_error"]
    assert "`browser_*` actions only; replace add_to_cart" in reply["content"][0]["text"]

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
    assert [process.name for process in bundle.processes] == ["world-db", "site-server"]
    assert _serves_captured_pages(tmp_path / "bundle")
    served = tmp_path / "bundle" / "generated" / "tool-server"
    overlay = json.loads((served / "replay" / "manifest.json").read_text(encoding="utf-8"))[
        "write_overlay"
    ]
    assert "/api/cart" in json.dumps(overlay)
    assert (served / "handlers" / "add_to_cart.py").is_file()
